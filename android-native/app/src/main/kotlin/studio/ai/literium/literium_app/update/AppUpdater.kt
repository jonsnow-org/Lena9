package studio.ai.literium.literium_app.update

import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInstaller
import android.os.Build
import android.util.Log
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import org.json.JSONObject
import studio.ai.literium.literium_app.AppErrorLog
import studio.ai.literium.literium_app.BuildConfig
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest

/**
 * التحديث الذاتي للنسخة المثبَّتة من الموقع (لا من متجر Google Play).
 *
 * CI يرفق مع كل إصدار ملف latest.json ‏(versionCode ورابط APK وبصمته). التطبيق يقارنه برقمه،
 * ينزّل الأحدث في الخلفية، يتحقق من بصمته، ثم يثبّته عبر PackageInstaller. من أندرويد 12 يتم
 * التثبيت بلا نافذة تأكيد لأن التطبيق يحدّث نفسه، بعد أن يسمح المستخدم بذلك مرة واحدة.
 * أندرويد نفسه يرفض أي حزمة بتوقيع مختلف.
 */
object AppUpdater {
    private const val TAG = "LiteriumUpdate"
    private val mutex = Mutex()

    private fun folder(context: Context) = File(context.cacheDir, "updates")

    /** النسخ المثبَّتة من متجر يحدّثها المتجر نفسه. */
    fun isEnabled(context: Context): Boolean {
        if (!BuildConfig.SELF_UPDATE) return false
        val installer = try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                context.packageManager.getInstallSourceInfo(context.packageName).installingPackageName
            } else {
                @Suppress("DEPRECATION")
                context.packageManager.getInstallerPackageName(context.packageName)
            }
        } catch (_: Exception) {
            null
        }
        return installer != "com.android.vending"
    }

    fun canInstall(context: Context) = context.packageManager.canRequestPackageInstalls()

    /** هل يستطيع أندرويد تثبيت التحديث دون سؤال المستخدم؟ */
    fun isSilent(context: Context) = Build.VERSION.SDK_INT >= Build.VERSION_CODES.S && canInstall(context)

    private fun versionOf(context: Context, apk: File): Long {
        val info = context.packageManager.getPackageArchiveInfo(apk.path, 0) ?: return -1
        if (info.packageName != context.packageName) return -1
        @Suppress("DEPRECATION")
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) info.longVersionCode else info.versionCode.toLong()
    }

    /** ملف تحديث منزَّل ومتحقَّق منه وأحدث من المثبَّت، ويحذف ما عداه. */
    fun readyApk(context: Context): File? {
        var ready: File? = null
        folder(context).listFiles()?.forEach { file ->
            if (file.name.endsWith(".apk") && versionOf(context, file) > BuildConfig.VERSION_CODE) ready = file
            else if (!file.name.endsWith(".part")) file.delete()
        }
        return ready
    }

    private fun open(url: String): HttpURLConnection =
        (URL(url).openConnection() as HttpURLConnection).apply {
            connectTimeout = 20_000
            readTimeout = 60_000
            useCaches = false
        }

    /** يفحص وينزّل. يعيد true إن كان هناك تحديث جاهز للتثبيت. لا يرمي استثناءً. */
    suspend fun checkAndDownload(context: Context): Boolean = withContext(Dispatchers.IO) {
        if (!isEnabled(context)) return@withContext false
        mutex.withLock {
            try {
                val connection = open(BuildConfig.UPDATE_MANIFEST_URL)
                if (connection.responseCode != 200) return@withLock readyApk(context) != null
                val manifest = JSONObject(connection.inputStream.bufferedReader().use { it.readText() })
                val version = manifest.getLong("versionCode")
                if (version <= BuildConfig.VERSION_CODE) return@withLock false
                readyApk(context)?.let { if (versionOf(context, it) >= version) return@withLock true }

                val dir = folder(context).apply { mkdirs() }
                val part = File(dir, "Literium-$version.part")
                val digest = MessageDigest.getInstance("SHA-256")
                open(manifest.getString("url")).inputStream.use { input ->
                    part.outputStream().use { output ->
                        val buffer = ByteArray(64 * 1024)
                        while (true) {
                            val read = input.read(buffer)
                            if (read < 0) break
                            digest.update(buffer, 0, read)
                            output.write(buffer, 0, read)
                        }
                    }
                }
                val hash = digest.digest().joinToString("") { "%02x".format(it) }
                if (!hash.equals(manifest.getString("sha256"), ignoreCase = true)) {
                    part.delete()
                    return@withLock false
                }
                dir.listFiles()?.filter { it.name.endsWith(".apk") }?.forEach { it.delete() }
                part.renameTo(File(dir, "Literium-$version.apk"))
                Log.i(TAG, "downloaded $version")
                readyApk(context) != null
            } catch (e: Exception) {
                Log.w(TAG, "update check failed", e)
                false
            }
        }
    }

    /** يسلّم الملف لمثبّت النظام؛ النتيجة تصل إلى [InstallResultReceiver]. */
    suspend fun install(context: Context) = withContext(Dispatchers.IO) {
        val apk = readyApk(context) ?: return@withContext
        if (!canInstall(context)) return@withContext
        try {
            val installer = context.packageManager.packageInstaller
            val params = PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL)
            params.setAppPackageName(context.packageName)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                params.setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED)
            }
            val id = installer.createSession(params)
            installer.openSession(id).use { session ->
                session.openWrite("literium.apk", 0, apk.length()).use { output ->
                    apk.inputStream().use { it.copyTo(output) }
                    session.fsync(output)
                }
                val flags = PendingIntent.FLAG_UPDATE_CURRENT or
                    (if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) PendingIntent.FLAG_MUTABLE else 0)
                val result = PendingIntent.getBroadcast(
                    context, id, Intent(context, InstallResultReceiver::class.java), flags
                )
                Log.i(TAG, "installing ${apk.name}")
                session.commit(result.intentSender)
            }
        } catch (e: Exception) {
            AppErrorLog.record(context, "تثبيت التحديث", e)
        }
    }
}
