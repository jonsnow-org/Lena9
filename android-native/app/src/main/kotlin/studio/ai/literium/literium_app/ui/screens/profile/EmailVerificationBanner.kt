package studio.ai.literium.literium_app.ui.screens.profile

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.google.firebase.auth.FirebaseAuth
import kotlinx.coroutines.launch
import kotlinx.coroutines.tasks.await
import studio.ai.literium.literium_app.ui.theme.Tw
import studio.ai.literium.literium_app.ui.theme.isDark
import studio.ai.literium.literium_app.ui.theme.twClickable
import studio.ai.literium.literium_app.ui.theme.twText

/** شريط "لم يتم تأكيد بريدك" مع إعادة الإرسال وفحص الحالة. يختفي حين يكون البريد مؤكَّداً. */
@Composable
fun EmailVerificationBanner() {
    val user = FirebaseAuth.getInstance().currentUser ?: return
    if (user.isAnonymous || user.email.isNullOrBlank()) return
    var verified by remember { mutableStateOf(user.isEmailVerified) }
    var busy by remember { mutableStateOf(false) }
    var message by remember { mutableStateOf("لم يتم تأكيد بريدك الإلكتروني بعد.") }
    val scope = rememberCoroutineScope()
    val dark = isDark

    suspend fun refresh(): Boolean {
        runCatching { user.reload().await() }
        verified = FirebaseAuth.getInstance().currentUser?.isEmailVerified == true
        return verified
    }
    LaunchedEffect(user.uid) { if (!verified) refresh() }
    if (verified) return

    fun action(block: suspend () -> Unit) {
        if (busy) return
        busy = true
        scope.launch { block(); busy = false }
    }

    Column(
        Modifier.fillMaxWidth().clip(RoundedCornerShape(16.dp)).background(Tw.amber500.copy(alpha = 0.12f)).padding(14.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp)
    ) {
        val color = if (dark) Tw.amber500 else Tw.slate900
        Text(message, style = twText(12, FontWeight.Bold, 18), color = color)
        Row(horizontalArrangement = Arrangement.spacedBy(20.dp)) {
            Text("إعادة إرسال الرابط", Modifier.twClickable {
                action {
                    message = if (runCatching { user.sendEmailVerification().await() }.isSuccess)
                        "أرسلنا رابط تحقق جديداً. افتح بريدك واضغط عليه، ثم اضغط «فحص الحالة»."
                    else "تعذر الإرسال. انتظر دقيقة ثم حاول مجدداً."
                }
            }, style = twText(12, FontWeight.ExtraBold, 18), color = Tw.teal600)
            Text(if (busy) "جارٍ التنفيذ..." else "فحص الحالة", Modifier.twClickable {
                action { if (!refresh()) message = "لم يصل التأكيد بعد. اضغط على الرابط في بريدك أولاً." }
            }, style = twText(12, FontWeight.ExtraBold, 18), color = Tw.teal600)
        }
    }
}
