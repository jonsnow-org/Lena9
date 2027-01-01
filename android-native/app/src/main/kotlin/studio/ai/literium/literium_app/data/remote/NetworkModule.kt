package studio.ai.literium.literium_app.data.remote

import com.google.firebase.auth.FirebaseAuth
import kotlinx.coroutines.tasks.await
import kotlinx.serialization.json.Json
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.Interceptor
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.logging.HttpLoggingInterceptor
import retrofit2.Retrofit
import retrofit2.converter.kotlinx.serialization.asConverterFactory
import studio.ai.literium.literium_app.AppErrorLog
import studio.ai.literium.literium_app.LiteriumApplication
import java.io.IOException
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference

/**
 * Singleton Retrofit/OkHttp wiring for [LiteriumApiService].
 *
 * ترتيب الخوادم مطابق لإصدار الإنتاج:
 * 1) Google AI Studio Build — literium.ai.studio (خادم الويب الأصلي والأساسي).
 * 2) Render — نسخة احتياطية مستقلة من server.ts.
 *
 * يسمح التحويل التلقائي بإعادة المحاولة على الخادم الآخر لطلبات القراءة الآمنة
 * فقط (GET/HEAD/OPTIONS). لا نعيد إرسال POST أو أي طلب يغيّر البيانات لأن انقطاع
 * الاتصال قد يحدث بعد أن يكون الخادم قد نفّذ العملية بالفعل؛ إعادة الإرسال قد
 * تكرر دفعة أو استهلاك حصة أو رفع ملف. يبقى الخادم الاحتياطي نشطاً لبقية الجلسة
 * بعد نجاح طلب قراءة عليه، ويعود التطبيق إلى AI Studio عند إعادة تشغيله.
 */
object NetworkModule {

    private const val PRIMARY_BASE_URL = "https://literium.ai.studio/"
    private const val BACKUP_BASE_URL = "https://literium-wjct.onrender.com/"

    const val BASE_URL = PRIMARY_BASE_URL

    private val activeBaseUrl = AtomicReference(PRIMARY_BASE_URL)
    private val readOnlyMethods = setOf("GET", "HEAD", "OPTIONS")
    private val unavailableHttpCodes = setOf(500, 502, 503, 504)

    private fun alternateBaseUrl(current: String): String =
        if (current == PRIMARY_BASE_URL) BACKUP_BASE_URL else PRIMARY_BASE_URL

    private fun requestForBase(request: Request, baseUrl: String): Request {
        val target = baseUrl.toHttpUrl()
        val routedUrl = request.url.newBuilder()
            .scheme(target.scheme)
            .host(target.host)
            .port(target.port)
            .build()
        return request.newBuilder().url(routedUrl).build()
    }

    private fun retryReadOnAlternate(
        chain: Interceptor.Chain,
        request: Request,
        currentBaseUrl: String,
        originalFailure: IOException?
    ): okhttp3.Response {
        val alternate = alternateBaseUrl(currentBaseUrl)
        return try {
            val response = chain.proceed(requestForBase(request, alternate))
            if (response.code !in unavailableHttpCodes) activeBaseUrl.set(alternate)
            response
        } catch (fallbackFailure: IOException) {
            if (originalFailure != null) {
                originalFailure.addSuppressed(fallbackFailure)
                throw originalFailure
            }
            throw fallbackFailure
        }
    }

    /**
     * Safe read-only calls can fail over to the other origin. Writes are deliberately
     * sent once only; add durable Idempotency-Key enforcement before ever replaying them.
     */
    private val backendFailoverInterceptor = Interceptor { chain ->
        val original = chain.request()
        val currentBase = activeBaseUrl.get()
        if (original.method !in readOnlyMethods) {
            chain.proceed(requestForBase(original, currentBase))
        } else {
            val response = try {
                chain.proceed(requestForBase(original, currentBase))
            } catch (failure: IOException) {
                retryReadOnAlternate(chain, original, currentBase, failure)
            }

            if (response.code in unavailableHttpCodes) {
                response.close()
                retryReadOnAlternate(chain, original, currentBase, null)
            } else {
                response
            }
        }
    }

    private val json = Json {
        ignoreUnknownKeys = true
        encodeDefaults = true
        explicitNulls = false
    }

    private val loggingInterceptor = HttpLoggingInterceptor().apply {
        level = HttpLoggingInterceptor.Level.BASIC
    }

    /**
     * يسجّل كل فشل شبكة (انقطاع اتصال، مهلة، استجابة خطأ من الخادم) تلقائياً في
     * [AppErrorLog] — بلا حاجة لإضافة try/catch يدوي في كل مستودع يستدعي [api]. يمرّر
     * الاستثناء/الاستجابة كما وصلت دون أي تعديل على سلوك الاستدعاء الأصلي (تسجيل فقط).
     */
    private val errorLoggingInterceptor = okhttp3.Interceptor { chain ->
        val request = chain.request()
        try {
            val response = chain.proceed(request)
            if (!response.isSuccessful) {
                AppErrorLog.record(
                    LiteriumApplication.instance,
                    "شبكة (${request.method} ${request.url.encodedPath})",
                    "HTTP ${response.code}: ${response.message}"
                )
            }
            response
        } catch (e: IOException) {
            AppErrorLog.record(LiteriumApplication.instance, "شبكة (${request.method} ${request.url.encodedPath})", e)
            throw e
        }
    }

    private val okHttpClient: OkHttpClient by lazy {
        OkHttpClient.Builder()
            .connectTimeout(30, TimeUnit.SECONDS)
            .readTimeout(60, TimeUnit.SECONDS)
            .writeTimeout(60, TimeUnit.SECONDS)
            // Prevent OkHttp from silently replaying a write on another connection.
            .retryOnConnectionFailure(false)
            .addInterceptor(backendFailoverInterceptor)
            .addInterceptor(errorLoggingInterceptor)
            .addInterceptor(loggingInterceptor)
            .build()
    }

    private val retrofit: Retrofit by lazy {
        val contentType = "application/json".toMediaType()
        Retrofit.Builder()
            .baseUrl(BASE_URL)
            .client(okHttpClient)
            .addConverterFactory(json.asConverterFactory(contentType))
            .build()
    }

    val api: LiteriumApiService by lazy { retrofit.create(LiteriumApiService::class.java) }

    /**
     * Builds an `"Bearer <idToken>"` value for the currently-signed-in Firebase user, for repositories
     * to pass into any [LiteriumApiService] method whose KDoc says it requires one.
     *
     * @param forceRefresh pass true to force a fresh token from Firebase (e.g. after a 401), matching
     *   `getIdToken(true)` on the web side — otherwise a cached-but-still-valid token is reused.
     * @throws IllegalStateException if there is no signed-in Firebase user at all (including an
     *   anonymous/guest session, which does have a valid token — only a fully signed-out app state
     *   throws here).
     */
    suspend fun authorizationHeader(forceRefresh: Boolean = false): String {
        val user = FirebaseAuth.getInstance().currentUser
            ?: throw IllegalStateException("No signed-in Firebase user — cannot build an Authorization header.")
        val result = user.getIdToken(forceRefresh).await()
        val token = result.token
            ?: throw IllegalStateException("Firebase returned a null ID token for the current user.")
        return "Bearer $token"
    }
}
