package studio.ai.literium.literium_app.ui.screens.aiassistant

import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.google.firebase.auth.FirebaseAuth
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.launch
import studio.ai.literium.literium_app.data.model.AiQuota
import studio.ai.literium.literium_app.data.model.User
import studio.ai.literium.literium_app.data.remote.AiChatRequest
import studio.ai.literium.literium_app.data.remote.LiteriumApiService
import studio.ai.literium.literium_app.data.remote.NetworkModule
import studio.ai.literium.literium_app.data.repository.AuthRepository
import java.time.Instant
import java.time.temporal.ChronoUnit
import java.util.UUID
import retrofit2.HttpException

data class AiChatMessage(
    val id: String = UUID.randomUUID().toString(),
    val isUser: Boolean,
    val text: String,
    val timestamp: String
)

data class AiQuotaStats(
    val remaining: Int,
    val isUnlimited: Boolean,
    val usedToday: Int,
    val limit: Int,
    val plan: String,
    val isSubscriber: Boolean
)

private const val DEFAULT_FREE_DAILY_LIMIT = 10L

/**
 * Backs [AiAssistantScreen] — Compose port of `AiAssistantModal.tsx`.
 * The Firebase ID token is sent to the API; the server verifies identity,
 * enforces quota and persists usage atomically. This client never writes
 * AI quota fields to Firestore.
 */
class AiAssistantViewModel(
    private val authRepository: AuthRepository = AuthRepository(),
    private val api: LiteriumApiService = NetworkModule.api
) : ViewModel() {

    private val initialFirebaseUser = FirebaseAuth.getInstance().currentUser
    val currentUser: StateFlow<User?> =
        (initialFirebaseUser?.takeIf { !it.isAnonymous }?.uid?.let { authRepository.observeUser(it) }
            ?: MutableStateFlow<User?>(null))
            .stateIn(viewModelScope, SharingStarted.WhileSubscribed(5000), null)

    private val _messages = MutableStateFlow(
        listOf(
            AiChatMessage(
                isUser = false,
                text = "مرحباً بك! أنا المساعد الذكي لمنصة \"ليتيريوم\" (LITERIUM). يسعدني إرشادك في كل ما " +
                    "يتعلق بقراءة المقالات، كتابة ونشر المحتوى، تقاسم أرباح Google AdSense والمقالات المقفولة، " +
                    "وإطلاق الحملات الإعلانية. كيف أساعدك اليوم؟",
                timestamp = "الآن"
            )
        )
    )
    val messages: StateFlow<List<AiChatMessage>> = _messages

    private val _isLoading = MutableStateFlow(false)
    val isLoading: StateFlow<Boolean> = _isLoading

    /** Refreshed (24h rolling window applied) on every read — matches `checkAndRefreshQuota`. */
    fun quotaStats(user: User?): AiQuotaStats {
        val quota = refreshedQuota(user?.aiQuota)
        if (quota.isSubscriber && quota.plan == "annual") {
            return AiQuotaStats(remaining = 9999, isUnlimited = true, usedToday = quota.usedToday.toInt(), limit = 9999, plan = quota.plan, isSubscriber = true)
        }
        if (quota.isSubscriber && quota.plan == "monthly") {
            val limit = (quota.planLimit ?: 200L).coerceIn(1L, 200L)
            val used = quota.usedThisPeriod
            val remaining = maxOf(0L, limit - used)
            return AiQuotaStats(remaining.toInt(), false, used.toInt(), limit.toInt(), quota.plan, true)
        }
        val limit = if (quota.freeDailyLimit > 0) quota.freeDailyLimit else DEFAULT_FREE_DAILY_LIMIT
        val remaining = maxOf(0L, limit - quota.usedToday)
        return AiQuotaStats(remaining.toInt(), false, quota.usedToday.toInt(), limit.toInt(), quota.plan, false)
    }

    private fun refreshedQuota(existing: AiQuota?): AiQuota {
        val now = Instant.now()
        if (existing == null) {
            return AiQuota(freeDailyLimit = DEFAULT_FREE_DAILY_LIMIT, usedToday = 0, lastResetTime = now.toString(), isSubscriber = false, plan = "none")
        }
        var isSubscriber = existing.isSubscriber
        var plan = existing.plan
        existing.planExpiresAt?.let { expiresAt ->
            runCatching { Instant.parse(expiresAt) }.getOrNull()?.let { if (now.isAfter(it)) { isSubscriber = false; plan = "none" } }
        }
        if (isSubscriber && plan == "monthly") return existing.copy(isSubscriber = true, plan = plan)
        val lastReset = runCatching { Instant.parse(existing.lastResetTime) }.getOrDefault(now)
        val hoursPassed = ChronoUnit.MINUTES.between(lastReset, now) / 60.0
        return if (hoursPassed >= 24) existing.copy(isSubscriber = isSubscriber, plan = plan, usedToday = 0, lastResetTime = now.toString())
        else existing.copy(isSubscriber = isSubscriber, plan = plan)
    }

    fun sendMessage(prompt: String) {
        if (prompt.isBlank() || _isLoading.value) return
        val nowLabel = java.text.SimpleDateFormat("HH:mm").format(java.util.Date())
        _messages.value = _messages.value + AiChatMessage(isUser = true, text = prompt, timestamp = nowLabel)
        _isLoading.value = true

        viewModelScope.launch {
            val result = runCatching {
                // Preserve the web guest experience: obtain a Firebase anonymous
                // identity when no registered session exists, then let the server
                // enforce the visitor's independent daily quota.
                if (authRepository.currentFirebaseUser == null) {
                    authRepository.ensureGuestIdentity().getOrThrow()
                }
                api.aiChat(
                    authorization = NetworkModule.authorizationHeader(),
                    body = AiChatRequest(prompt = prompt, language = "ar")
                )
            }
            val failure = result.exceptionOrNull()
            val replyText = if (failure == null) {
                result.getOrNull()?.reply?.ifBlank { "شكراً لسؤالك! أنا دائماً هنا لمساعدتك." }
                    ?: "تعذر الحصول على رد من الخدمة الذكية."
            } else {
                when ((failure as? HttpException)?.code()) {
                    401 -> "انتهت جلسة تسجيل الدخول أو لم تعد صالحة. سجّل الدخول مجدداً ثم أعد المحاولة."
                    429 -> "استنفدت الحصة المتاحة في باقتك الحالية. راجع تفاصيل باقتك أو قم بالترقية للمتابعة."
                    else -> "تعذر الاتصال بخدمة الذكاء الاصطناعي حالياً. تحقق من الاتصال وحاول مجدداً."
                }
            }
            _messages.value = _messages.value + AiChatMessage(
                isUser = false, text = replyText,
                timestamp = java.text.SimpleDateFormat("HH:mm").format(java.util.Date())
            )
            _isLoading.value = false
        }
    }
}
