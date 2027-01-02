package studio.ai.literium.literium_app.update

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInstaller
import android.util.Log
import studio.ai.literium.literium_app.AppErrorLog

/** نتيجة التثبيت من النظام. إن طلب أندرويد تأكيد المستخدم، تُعرَض نافذته حين يكون التطبيق ظاهراً. */
class InstallResultReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE)
        Log.i("LiteriumUpdate", "install status $status")
        when (status) {
            PackageInstaller.STATUS_PENDING_USER_ACTION -> {
                @Suppress("DEPRECATION")
                val confirm = intent.getParcelableExtra<Intent>(Intent.EXTRA_INTENT) ?: return
                UpdateController.onConfirmationNeeded(context, confirm)
            }
            PackageInstaller.STATUS_SUCCESS, PackageInstaller.STATUS_FAILURE_ABORTED -> Unit
            else -> AppErrorLog.record(
                context, "تثبيت التحديث",
                IllegalStateException("status=$status ${intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE)}")
            )
        }
    }
}
