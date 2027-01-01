package studio.ai.literium.literium_app.ui.screens.wallet

import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.google.firebase.auth.FirebaseAuth
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import java.util.UUID
import studio.ai.literium.literium_app.data.model.DepositRequest
import studio.ai.literium.literium_app.data.model.PayoutRequest
import studio.ai.literium.literium_app.data.model.User
import studio.ai.literium.literium_app.data.repository.AuthRepository
import studio.ai.literium.literium_app.data.repository.WalletRepository
import studio.ai.literium.literium_app.data.remote.NetworkModule
import studio.ai.literium.literium_app.data.remote.ManualDepositRequestBody
import studio.ai.literium.literium_app.data.remote.ManualPayoutRequestBody
import studio.ai.literium.literium_app.data.remote.VerifyManualDepositBody
import studio.ai.literium.literium_app.data.remote.ConfiguredPaymentMethod
import studio.ai.literium.literium_app.util.PayoutRules

data class MoneyRequestUiState(
    val isDeposit: Boolean = true,
    val user: User? = null,
    val amount: Double = PayoutRules.MIN_DEPOSIT_USD,
    val method: String = "",
    val reference: String = "",
    val destination: String = "",
    val availableMethods: List<ConfiguredPaymentMethod> = emptyList(),
    val idempotencyKey: String = UUID.randomUUID().toString(),
    val successMessage: String = "",
    val isSubmitting: Boolean = false,
    val error: String? = null,
    val isDone: Boolean = false,
    val depositRequests: List<DepositRequest> = emptyList(),
    val payoutRequests: List<PayoutRequest> = emptyList()
) {
    val minAmount: Double get() = if (isDeposit) PayoutRules.MIN_DEPOSIT_USD else PayoutRules.MIN_PAYOUT_USD
    val methods: List<ConfiguredPaymentMethod> get() = availableMethods
    val isKycVerified: Boolean get() = user?.isKycVerified == true || user?.kycDetails?.status == "verified"
    val availableBalance: Double get() = user?.availableBalance ?: 0.0
    val pendingEarnings: Double get() = user?.pendingEarnings ?: 0.0
    val walletBalance: Double get() = user?.walletBalance ?: 0.0
    val canSubmit: Boolean get() = amount >= minAmount &&
        availableMethods.any { it.id == method } &&
        (if (isDeposit) reference.isNotBlank() else destination.isNotBlank() && amount <= availableBalance && isKycVerified) &&
        !isSubmitting
}

/** Backs [MoneyRequestScreen] — parameterized by [Screen.MoneyRequest.of], one screen for both the
 *  deposit and withdrawal manual-request flow (spec §4.9), always available regardless of automated rails. */
class MoneyRequestViewModel(
    isDeposit: Boolean,
    private val authRepository: AuthRepository = AuthRepository(),
    private val walletRepository: WalletRepository = WalletRepository()
) : ViewModel() {

    private val _state = MutableStateFlow(
        MoneyRequestUiState(isDeposit = isDeposit, amount = if (isDeposit) PayoutRules.MIN_DEPOSIT_USD else PayoutRules.MIN_PAYOUT_USD)
    )
    val state: StateFlow<MoneyRequestUiState> = _state.asStateFlow()

    private val uid: String? = FirebaseAuth.getInstance().currentUser?.uid

    init {
        viewModelScope.launch {
            runCatching { NetworkModule.api.paymentMethods() }
                .onSuccess { config ->
                    val available = if (isDeposit) config.deposit.manual else config.payout.manual
                    _state.value = _state.value.copy(
                        availableMethods = available,
                        method = available.firstOrNull()?.id.orEmpty()
                    )
                }
                .onFailure { e ->
                    _state.value = _state.value.copy(error = e.message ?: "تعذر تحميل طرق الدفع المفعّلة.")
                }
        }
        val id = uid
        if (id != null) {
            viewModelScope.launch {
                authRepository.observeUser(id).collect { user -> _state.value = _state.value.copy(user = user) }
            }
            if (isDeposit) {
                viewModelScope.launch {
                    walletRepository.observeDepositRequests(id, isAdmin = false).collect { list ->
                        _state.value = _state.value.copy(depositRequests = list)
                    }
                }
            } else {
                viewModelScope.launch {
                    walletRepository.observePayoutRequests(id, isAdmin = false).collect { list ->
                        _state.value = _state.value.copy(payoutRequests = list)
                    }
                }
            }
        }
    }

    private fun changedPayload(update: MoneyRequestUiState.() -> MoneyRequestUiState) {
        _state.value = _state.value.update().copy(
            idempotencyKey = UUID.randomUUID().toString(),
            error = null
        )
    }

    fun onAmountChange(amount: Double) = changedPayload { copy(amount = amount) }
    fun onMethodChange(method: String) = changedPayload { copy(method = method) }
    fun onReferenceChange(v: String) = changedPayload { copy(reference = v) }
    fun onDestinationChange(v: String) = changedPayload { copy(destination = v) }

    fun submit() {
        val s = _state.value
        val id = uid ?: return
        if (!s.isDeposit && !s.isKycVerified) {
            _state.value = s.copy(error = "يجب إتمام التحقق من الهوية (KYC) قبل طلب السحب.")
            return
        }
        if (s.availableMethods.none { it.id == s.method }) {
            _state.value = s.copy(error = "طريقة الدفع المحددة غير متاحة حالياً. حدّث طرق الدفع ثم حاول مجدداً.")
            return
        }
        viewModelScope.launch {
            _state.value = _state.value.copy(isSubmitting = true, error = null)
            try {
                if (s.isDeposit) {
                    val created = NetworkModule.api.createManualDepositRequest(
                        NetworkModule.authorizationHeader(),
                        s.idempotencyKey,
                        ManualDepositRequestBody(s.amount, s.method, s.reference.trim(), s.idempotencyKey)
                    )
                    var message = "تم حفظ طلب الإيداع. لن يُضاف الرصيد قبل التحقق من وصول المبلغ."
                    if (s.method == "usdt_crypto") {
                        message = runCatching {
                            val verification = NetworkModule.api.verifyManualUsdtDeposit(
                                NetworkModule.authorizationHeader(),
                                VerifyManualDepositBody(created.requestId)
                            )
                            if (verification.status == "approved") {
                                "تم التحقق من تحويل USDT وإضافة الرصيد إلى محفظتك."
                            } else {
                                verification.message ?: "تم حفظ الطلب، ومعاملة USDT بانتظار التأكيد النهائي على الشبكة."
                            }
                        }.getOrElse {
                            "تم حفظ الطلب. تعذر فحص الشبكة الآن؛ سيبقى دون إضافة رصيد حتى يكتمل التحقق."
                        }
                    }
                    _state.value = _state.value.copy(isSubmitting = false, isDone = true, successMessage = message)
                } else {
                    NetworkModule.api.createManualPayoutRequest(
                        NetworkModule.authorizationHeader(),
                        s.idempotencyKey,
                        ManualPayoutRequestBody(s.amount, s.method, s.destination.trim(), s.idempotencyKey)
                    )
                    _state.value = _state.value.copy(
                        isSubmitting = false,
                        isDone = true,
                        successMessage = "تم حجز المبلغ من رصيدك المتاح وتسجيل طلب السحب. سيُرسل التحويل بعد مراجعته من الإدارة."
                    )
                }
            } catch (e: Exception) {
                _state.value = _state.value.copy(isSubmitting = false, error = e.message ?: "تعذر إرسال الطلب. أعد المحاولة دون تغيير بياناته.")
            }
        }
    }

    fun clearError() { _state.value = _state.value.copy(error = null) }
    fun reset() { _state.value = _state.value.copy(isDone = false, error = null, successMessage = "", idempotencyKey = UUID.randomUUID().toString()) }
}
