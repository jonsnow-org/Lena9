package studio.ai.literium.literium_app.update

import android.app.Activity
import android.app.AlertDialog
import android.app.Application
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.provider.Settings
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import studio.ai.literium.literium_app.BuildConfig
import java.lang.ref.WeakReference
import java.util.concurrent.TimeUnit

/** يجلب التحديث ويثبّته حين لا يكون التطبيق أمام المستخدم، فلا ينغلق عليه أثناء الاستعمال. */
class UpdateWorker(context: Context, params: WorkerParameters) : CoroutineWorker(context, params) {
    override suspend fun doWork(): Result {
        val context = applicationContext
        if (AppUpdater.checkAndDownload(context) && !UpdateController.isForeground && AppUpdater.isSilent(context)) {
            AppUpdater.install(context)
        }
        return Result.success()
    }
}

object UpdateController : Application.ActivityLifecycleCallbacks {
    private const val IDLE_WORK = "literium-update-idle"
    private const val PERIODIC_WORK = "literium-update-periodic"
    private const val ASK_EVERY_MS = 24 * 60 * 60 * 1000L

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private var started = 0
    private var current = WeakReference<Activity>(null)
    private var pendingConfirmation: Intent? = null
    private var dialog: AlertDialog? = null

    val isForeground: Boolean get() = started > 0

    private val online = Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build()

    fun start(app: Application) {
        if (!AppUpdater.isEnabled(app)) return
        app.registerActivityLifecycleCallbacks(this)
        WorkManager.getInstance(app).enqueueUniquePeriodicWork(
            PERIODIC_WORK, ExistingPeriodicWorkPolicy.KEEP,
            PeriodicWorkRequestBuilder<UpdateWorker>(6, TimeUnit.HOURS).setConstraints(online).build()
        )
    }

    fun onConfirmationNeeded(context: Context, confirm: Intent) {
        confirm.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        if (isForeground) context.startActivity(confirm) else pendingConfirmation = confirm
    }

    override fun onActivityStarted(activity: Activity) {
        if (started++ == 0) WorkManager.getInstance(activity).cancelUniqueWork(IDLE_WORK)
    }

    override fun onActivityResumed(activity: Activity) {
        current = WeakReference(activity)
        pendingConfirmation?.let {
            pendingConfirmation = null
            activity.startActivity(it)
            return
        }
        scope.launch {
            if (!AppUpdater.checkAndDownload(activity.applicationContext)) return@launch
            val screen = current.get() ?: return@launch
            if (!AppUpdater.isSilent(screen)) ask(screen)
        }
    }

    /** يظهر فقط حين يوجد تحديث ولا يمكن تثبيته وحده، ومرة في اليوم على الأكثر. */
    private fun ask(activity: Activity) {
        if (activity.isFinishing || activity.isDestroyed || dialog?.isShowing == true) return
        val prefs = activity.getSharedPreferences("literium_update", Context.MODE_PRIVATE)
        if (System.currentTimeMillis() - prefs.getLong("asked", 0) < ASK_EVERY_MS) return
        prefs.edit().putLong("asked", System.currentTimeMillis()).apply()

        val allowed = AppUpdater.canInstall(activity)
        dialog = AlertDialog.Builder(activity)
            .setTitle("تحديث جديد لليتيريوم")
            .setMessage(
                if (allowed) "نسخة أحدث جاهزة. اضغط «تثبيت» ثم وافق، وافتح التطبيق من جديد."
                else "اضغط «متابعة» ثم فعّل خيار «السماح من هذا المصدر» وارجع للتطبيق. هذا مطلوب مرة واحدة فقط."
            )
            .setPositiveButton(if (allowed) "تثبيت" else "متابعة") { _, _ ->
                if (allowed) {
                    scope.launch { AppUpdater.install(activity.applicationContext) }
                } else {
                    prefs.edit().remove("asked").apply()
                    activity.startActivity(
                        Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:${activity.packageName}"))
                    )
                }
            }
            .setNegativeButton("لاحقاً", null)
            .show()
    }

    override fun onActivityStopped(activity: Activity) {
        if (--started == 0 && !activity.isChangingConfigurations) {
            WorkManager.getInstance(activity).enqueueUniqueWork(
                IDLE_WORK, ExistingWorkPolicy.REPLACE,
                OneTimeWorkRequestBuilder<UpdateWorker>()
                    .setInitialDelay(BuildConfig.UPDATE_IDLE_SECONDS.toLong(), TimeUnit.SECONDS)
                    .setConstraints(online)
                    .build()
            )
        }
    }

    override fun onActivityCreated(activity: Activity, savedInstanceState: Bundle?) = Unit
    override fun onActivityPaused(activity: Activity) = Unit
    override fun onActivitySaveInstanceState(activity: Activity, outState: Bundle) = Unit
    override fun onActivityDestroyed(activity: Activity) = Unit
}
