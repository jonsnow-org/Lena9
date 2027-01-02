package studio.ai.literium.literium_app.ui.screens.imagestudio

import android.net.Uri
import android.util.Base64
import android.widget.Toast
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.platform.LocalContext
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.net.URL

/** يحفظ صورة (رابط https أو data:) في المكان الذي يختاره المستخدم، بلا أي إذن تخزين. */
@Composable
fun rememberImageSaver(): (String) -> Unit {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    var pending by remember { mutableStateOf<String?>(null) }
    val create = rememberLauncherForActivityResult(ActivityResultContracts.CreateDocument("image/png")) { target: Uri? ->
        val source = pending
        pending = null
        if (target == null || source == null) return@rememberLauncherForActivityResult
        scope.launch {
            val saved = withContext(Dispatchers.IO) {
                runCatching {
                    val bytes = if (source.startsWith("data:")) Base64.decode(source.substringAfter(','), Base64.DEFAULT)
                    else URL(source).readBytes()
                    context.contentResolver.openOutputStream(target)!!.use { it.write(bytes) }
                }.isSuccess
            }
            Toast.makeText(context, if (saved) "تم حفظ الصورة" else "تعذر حفظ الصورة", Toast.LENGTH_SHORT).show()
        }
    }
    return { source ->
        pending = source
        create.launch("literium-${System.currentTimeMillis()}.png")
    }
}
