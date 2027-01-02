package studio.ai.literium.literium_app.ui.screens.notifications

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.navigation.NavController
import com.google.firebase.auth.FirebaseAuth
import com.google.firebase.firestore.FirebaseFirestore
import kotlinx.coroutines.launch
import kotlinx.coroutines.tasks.await
import studio.ai.literium.literium_app.data.firebase.FirestoreCollections
import studio.ai.literium.literium_app.ui.theme.Lu
import studio.ai.literium.literium_app.ui.theme.LuIcon
import studio.ai.literium.literium_app.ui.theme.Tw
import studio.ai.literium.literium_app.ui.theme.TwLoading
import studio.ai.literium.literium_app.ui.theme.TwPage
import studio.ai.literium.literium_app.ui.theme.brand
import studio.ai.literium.literium_app.ui.theme.isDark
import studio.ai.literium.literium_app.ui.theme.twClickable
import studio.ai.literium.literium_app.ui.theme.twText

/** إعدادات إشعارات الهاتف — NotificationSettingsModal.tsx. غياب المفتاح يعني مفعَّل، كما في الخادم. */
@Composable
fun NotificationSettingsScreen(navController: NavController) {
    val uid = FirebaseAuth.getInstance().currentUser?.uid
    val doc = remember(uid) { uid?.let { FirebaseFirestore.getInstance().collection(FirestoreCollections.USERS).document(it) } }
    var loading by remember { mutableStateOf(true) }
    var failed by remember { mutableStateOf(false) }
    var saving by remember { mutableStateOf(false) }
    var mutedAll by remember { mutableStateOf(false) }
    var messages by remember { mutableStateOf(true) }
    var follows by remember { mutableStateOf(true) }
    var replies by remember { mutableStateOf(true) }
    var promotional by remember { mutableStateOf(true) }
    val scope = rememberCoroutineScope()
    val dark = isDark

    LaunchedEffect(doc) {
        val prefs = runCatching { doc?.get()?.await()?.get("notificationPrefs") as? Map<*, *> }
        if (prefs.isFailure || doc == null) {
            failed = true
        } else {
            val map = prefs.getOrNull()
            mutedAll = map?.get("mutedAll") == true
            messages = map?.get("messages") != false
            follows = map?.get("follows") != false
            replies = map?.get("replies") != false
            promotional = map?.get("promotional") != false
        }
        loading = false
    }

    TwPage(title = "إعدادات الإشعارات", onClose = { navController.popBackStack() }, bodyPadding = 16) {
        if (loading) {
            TwLoading()
        } else {
            Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
                ToggleRow(if (mutedAll) Lu.BellOff else Lu.Bell, "كتم كل الإشعارات", "يوقف كل إشعارات الهاتف فوراً", mutedAll) { mutedAll = it }
                ToggleRow(Lu.MessageCircle, "الرسائل", "إشعار عند وصول رسالة خاصة جديدة", messages, !mutedAll) { messages = it }
                ToggleRow(Lu.UserPlus, "المتابعات", "إشعار عند حصولك على متابع جديد", follows, !mutedAll) { follows = it }
                ToggleRow(Lu.Reply, "الردود", "إشعار عند الرد على تعليقك في مقال أو تغريدة", replies, !mutedAll) { replies = it }
                ToggleRow(Lu.Megaphone, "إشعارات ترويجية", "تذكيرات بمحتوى جديد عند غيابك عن التطبيق", promotional, !mutedAll) { promotional = it }
                if (failed) Text(
                    "تعذر الاتصال. تحقق من الإنترنت ثم حاول مجدداً.",
                    Modifier.fillMaxWidth(), style = twText(12, FontWeight.Bold, 16).copy(textAlign = TextAlign.Center), color = Tw.rose500
                )
                Box(
                    Modifier.fillMaxWidth().clip(RoundedCornerShape(16.dp)).background(brand.s600)
                        .alpha(if (saving) 0.6f else 1f)
                        .twClickable(pressScale = 0.95f) {
                            if (saving || doc == null) return@twClickable
                            saving = true
                            failed = false
                            scope.launch {
                                val prefs = mapOf(
                                    "mutedAll" to mutedAll, "messages" to messages, "follows" to follows,
                                    "replies" to replies, "promotional" to promotional
                                )
                                if (runCatching { doc.update("notificationPrefs", prefs).await() }.isSuccess) navController.popBackStack()
                                else failed = true
                                saving = false
                            }
                        }.padding(vertical = 12.dp),
                    contentAlignment = Alignment.Center
                ) {
                    Text(if (saving) "جارٍ الحفظ…" else "حفظ الإعدادات", style = twText(12, FontWeight.ExtraBold, 16), color = Tw.white)
                }
            }
        }
    }
}

@Composable
private fun ToggleRow(
    icon: ImageVector,
    label: String,
    description: String,
    checked: Boolean,
    enabled: Boolean = true,
    onChange: (Boolean) -> Unit
) {
    val dark = isDark
    Row(
        Modifier.fillMaxWidth().alpha(if (enabled) 1f else 0.4f).clip(RoundedCornerShape(16.dp))
            .background(if (dark) Tw.slate800 else Tw.slate50)
            .twClickable { if (enabled) onChange(!checked) }.padding(14.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(12.dp)
    ) {
        LuIcon(icon, 18.dp, brand.s600)
        Column(Modifier.weight(1f)) {
            Text(label, style = twText(12, FontWeight.Bold, 16), color = if (dark) Tw.slate100 else Tw.slate800)
            Text(description, style = twText(11, FontWeight.Normal, 16), color = Tw.slate500)
        }
        Box(
            Modifier.size(40.dp, 24.dp).clip(CircleShape)
                .background(if (checked) brand.s600 else if (dark) Tw.slate700 else Tw.slate300)
        ) {
            Box(Modifier.offset(x = if (checked) 18.dp else 2.dp, y = 2.dp).size(20.dp).clip(CircleShape).background(Tw.white))
        }
    }
}
