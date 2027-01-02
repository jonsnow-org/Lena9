package studio.ai.literium.literium_app.util

import android.content.Context
import android.media.MediaMetadataRetriever
import android.net.Uri
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.MultipartBody
import okhttp3.RequestBody.Companion.toRequestBody
import studio.ai.literium.literium_app.data.remote.NetworkModule

/**
 * Shared `POST /api/media/upload` (purpose="tweet") call used from every tweet-image entry point —
 * the inline [studio.ai.literium.literium_app.ui.components.TweetComposerBar], the comment composer
 * inside [studio.ai.literium.literium_app.ui.components.TweetCard], and the standalone
 * [studio.ai.literium.literium_app.ui.screens.tweet.TweetComposerScreen] — instead of duplicating the
 * same multipart-building boilerplate three times (see e.g. ArticleEditorViewModel.uploadMedia for
 * the original pattern this mirrors).
 */
suspend fun uploadTweetImage(context: Context, uri: Uri): Result<String> = try {
    val resolver = context.contentResolver
    val mime = resolver.getType(uri) ?: "image/jpeg"
    val bytes = withContext(Dispatchers.IO) { resolver.openInputStream(uri)?.use { it.readBytes() } }
        ?: throw IllegalStateException("تعذّرت قراءة الصورة المحددة.")
    val isVideo = mime.startsWith("video/")
    if (isVideo) {
        if (bytes.size > 50 * 1024 * 1024) throw IllegalStateException("حجم الفيديو يتجاوز 50 ميغابايت.")
        val millis = withContext(Dispatchers.IO) {
            val retriever = MediaMetadataRetriever()
            try {
                retriever.setDataSource(context, uri)
                retriever.extractMetadata(MediaMetadataRetriever.METADATA_KEY_DURATION)?.toLongOrNull()
            } finally {
                retriever.release()
            }
        } ?: throw IllegalStateException("تعذر قراءة معلومات الفيديو.")
        if (millis > 61_000) throw IllegalStateException("مدة الفيديو تتجاوز الدقيقة المسموحة.")
    }
    val requestBody = bytes.toRequestBody(mime.toMediaTypeOrNull())
    val part = MultipartBody.Part.createFormData("file", if (isVideo) "tweet.mp4" else "tweet.jpg", requestBody)
    val purposePart = "tweet".toRequestBody("text/plain".toMediaTypeOrNull())
    val header = NetworkModule.authorizationHeader()
    val response = NetworkModule.api.uploadMedia(header, part, purposePart)
    Result.success(response.url)
} catch (e: Exception) {
    Result.failure(e)
}

/** نوع مرفق التغريدة من رابطه: روابط فيديو Cloudinary تحوي /video/upload/. */
fun tweetMediaType(url: String?): String? = when {
    url == null -> null
    url.contains("/video/upload/") || url.substringBefore('?').endsWith(".mp4", ignoreCase = true) -> "video"
    else -> "image"
}
