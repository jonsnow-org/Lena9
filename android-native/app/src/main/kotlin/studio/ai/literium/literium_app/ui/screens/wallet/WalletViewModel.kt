package studio.ai.literium.literium_app.ui.screens.wallet

import android.app.Application
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import org.json.JSONObject
import com.google.firebase.auth.FirebaseAuth
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import java.util.UUID
import studio.ai.literium.literium_app.data.model.Transaction
import studio.ai.literium.literium_app.data.model.User
import studio.ai.literium.literium_app.data.remote.AmountRequest
import studio.ai.literium.literium_app.data.remote.ConfiguredPaymentMethod
import studio.ai.literium.literium_app.data.remote.ManualPayoutRequestBody
import studio.ai.literium.literium_app.data.remote.ConnectedAccountStatus
import studio.ai.literium.literium_app.data.remote.NetworkModule
import studio.ai.literium.literium_app.data.repository.AuthRepository
import studio.ai.literium.literium_app.data.repository.WalletRepository
import studio.ai.literium.literium_app.util.PayoutRules
import java.util.UUID

enum class WalletTab { OVERVIEW, DEPOSIT, WITHDRAW, HISTORY }

/** Withdrawals at or above this amount require an explicit second confirmation tap (matches `WalletModal.tsx`). */
const val LARGE_WITHDRAW_CONFIRM_THRESHOLD = 500.0

data class WalletUiState(
    val isLoading: Boolean = true,
    val user: User? = null,
    val activeTab: WalletTab = WalletTab.OVERVIEW,
    val transactions: List<Transaction> = emptyList(),

    // Automated-rail availability
    val stripeAutomated: Boolean = false,
    val cryptoAutomated: Boolean = false,
    val payoutAccountStatus: ConnectedAccountStatus? = null,

    // Deposit tab
    val depositAmount: Double = PayoutRules.MIN_DEPOSIT_USD,
    val stripeDepositIdempotencyKey: String = UUID.randomUUID().toString(),
    val cryptoDepositIdempotencyKey: String = UUID.randomUUID().toString(),
    val cardBridgeIdempotencyKey: String = UUID.randomUUID().toString(),
    val isStripeDepositBusy: Boolean = false,
    val stripeDepositError: String? = null,
    val isCryptoDepositBusy: Boolean = false,
    val cryptoDepositError: String? = null,
    val cardBridgeAddress: String = "",
    val isCardBridgeBusy: Boolean = false,
    val cardBridgeError: String? = null,

    // Withdraw tab
    val withdrawAmount: Double = PayoutRules.MIN_PAYOUT_USD,
    val withdrawMethod: String = "",
    val manualPayoutMethods: List<ConfiguredPaymentMethod> = emptyList(),
    val manualPayoutIdempotencyKey: String = UUID.randomUUID().toString(),
    val withdrawAccount: String = "",
    val withdrawError: String? = null,
    val withdrawSuccessMessage: String? = null,
    val pendingLargeWithdrawConfirm: Boolean = false,
    val isAutomatedWithdrawBusy: Boolean = false,
    val automatedPayoutIdempotencyKey: String = UUID.randomUUID().toString(),
    val isConnectPayoutBusy: Boolean = false,
    val isManualWithdrawSubmitting: Boolean = false,

    val urlToOpen: String? = null
)

/**
 * Backs [WalletScreen] — the financial hub (spec §4.8/§6). Reproduces `WalletModal.tsx`'s three deposit
 * paths (Stripe checkout, NOWPayments direct crypto, Guardarian card-bridge) and both withdrawal paths
 * (automated Stripe Connect payout, manual admin-reviewed request) faithfully, including the exact
 * $500 large-withdrawal confirmation gate and the mandatory-KYC block before ANY withdrawal.
 */
class WalletViewModel @JvmOverloads constructor(
    application: Application,
    private val authRepository: AuthRepository = AuthRepository(),
    private val walletRepository: WalletRepository = WalletRepository()
) : AndroidViewModel(application) {

    private val _state = MutableStateFlow(WalletUiState())
    val state: StateFlow<WalletUiState> = _state.asStateFlow()

    private val _openUrl = MutableSharedFlow<String>()
    val openUrl: SharedFlow<String> = _openUrl

    private val uid: String? = FirebaseAuth.getInstance().currentUser?.uid
    private val paymentDraftStore: WalletPaymentDraftStore? =
        uid?.let { runCatching { WalletPaymentDraftStore(application, it) }.getOrNull() }

    init {
        val initial = _state.value
        _state.value = initial.copy(
            stripeDepositIdempotencyKey = paymentDraftStore?.getAutomaticKey("stripe_deposit", initial.depositAmount)
                ?: initial.stripeDepositIdempotencyKey,
            cryptoDepositIdempotencyKey = paymentDraftStore?.getAutomaticKey("crypto_invoice", initial.depositAmount)
                ?: initial.cryptoDepositIdempotencyKey,
            cardBridgeIdempotencyKey = paymentDraftStore?.getAutomaticKey("card_bridge", initial.depositAmount)
                ?: initial.cardBridgeIdempotencyKey,
            automatedPayoutIdempotencyKey = paymentDraftStore?.getAutomaticKey("automated_payout", initial.withdrawAmount)
                ?: initial.automatedPayoutIdempotencyKey
        )
        val id = uid
        if (id == null) {
            _state.value = _state.value.copy(isLoading = false)
        } else {
            viewModelScope.launch {
                authRepository.observeUser(id).collect { user ->
                    _state.value = _state.value.copy(user = user, isLoading = false)
                }
            }
            viewModelScope.launch {
                walletRepository.observeEarnings(id).collect { txs ->
                    _state.value = _state.value.copy(transactions = txs)
                }
            }
            loadPaymentStatuses()
        }
    }

    private fun loadPaymentStatuses() {
        viewModelScope.launch {
            val stripe = runCatching { NetworkModule.api.paymentsStatus().automated }.getOrDefault(false)
            val crypto = runCatching { NetworkModule.api.nowPaymentsStatus().automated }.getOrDefault(false)
            val methods = runCatching { NetworkModule.api.paymentMethods().payout.manual }.getOrDefault(emptyList())
            _state.value = _state.value.copy(
                stripeAutomated = stripe,
                cryptoAutomated = crypto,
                manualPayoutMethods = methods,
                withdrawMethod = _state.value.withdrawMethod.takeIf { current -> methods.any { it.id == current } }
                    ?: methods.firstOrNull()?.id.orEmpty()
            )
        }
    }

    fun selectTab(tab: WalletTab) {
        _state.value = _state.value.copy(activeTab = tab, pendingLargeWithdrawConfirm = false)
        if (tab == WalletTab.WITHDRAW && _state.value.stripeAutomated) {
            loadPayoutAccountStatus()
        }
    }

    private fun loadPayoutAccountStatus() {
        viewModelScope.launch {
            val result = runCatching { NetworkModule.api.payoutAccountStatus(NetworkModule.authorizationHeader()) }
            _state.value = _state.value.copy(payoutAccountStatus = result.getOrNull())
        }
    }

    // ---- Deposit tab ----

    fun onDepositAmountChange(amount: Double) {
        _state.value = _state.value.copy(
            depositAmount = amount,
            stripeDepositIdempotencyKey = paymentDraftStore?.getAutomaticKey("stripe_deposit", amount)
                ?: UUID.randomUUID().toString(),
            cryptoDepositIdempotencyKey = paymentDraftStore?.getAutomaticKey("crypto_invoice", amount)
                ?: UUID.randomUUID().toString(),
            cardBridgeIdempotencyKey = paymentDraftStore?.getAutomaticKey("card_bridge", amount)
                ?: UUID.randomUUID().toString(),
            cardBridgeAddress = "",
            cardBridgeError = null
        )
    }

    fun automatedStripeDeposit() {
        val amount = _state.value.depositAmount
        val idempotencyKey = _state.value.stripeDepositIdempotencyKey
        if (amount < PayoutRules.MIN_DEPOSIT_USD) {
            _state.value = _state.value.copy(stripeDepositError = "الحد الأدنى للإيداع ${PayoutRules.MIN_DEPOSIT_USD.toInt()}$.")
            return
        }
        viewModelScope.launch {
            _state.value = _state.value.copy(isStripeDepositBusy = true, stripeDepositError = null)
            try {
                val result = NetworkModule.api.createDepositCheckout(
                    NetworkModule.authorizationHeader(),
                    idempotencyKey,
                    AmountRequest(amount)
                )
                if (_state.value.stripeDepositIdempotencyKey == idempotencyKey) {
                    paymentDraftStore?.rotateAutomaticKey("stripe_deposit", amount)
                    val currentAmount = _state.value.depositAmount
                    val nextKey = paymentDraftStore?.getAutomaticKey("stripe_deposit", currentAmount)
                        ?: UUID.randomUUID().toString()
                    _state.value = _state.value.copy(stripeDepositIdempotencyKey = nextKey)
                    _openUrl.emit(result.checkoutUrl)
                } else {
                    _state.value = _state.value.copy(stripeDepositError = "تغيّر مبلغ الإيداع أثناء إنشاء الفاتورة؛ لم نفتح رابط المبلغ السابق.")
                }
            } catch (e: Exception) {
                _state.value = _state.value.copy(stripeDepositError = e.message ?: "تعذر بدء عملية الدفع.")
            } finally {
                _state.value = _state.value.copy(isStripeDepositBusy = false)
            }
        }
    }

    fun automatedCryptoDeposit() {
        val amount = _state.value.depositAmount
        val idempotencyKey = _state.value.cryptoDepositIdempotencyKey
        if (amount < PayoutRules.MIN_DEPOSIT_USD) {
            _state.value = _state.value.copy(cryptoDepositError = "الحد الأدنى للإيداع ${PayoutRules.MIN_DEPOSIT_USD.toInt()}$.")
            return
        }
        viewModelScope.launch {
            _state.value = _state.value.copy(isCryptoDepositBusy = true, cryptoDepositError = null)
            try {
                val result = NetworkModule.api.createNowPaymentsInvoice(
                    NetworkModule.authorizationHeader(), idempotencyKey, AmountRequest(amount)
                )
                val url = result.checkoutUrl
                if (url != null && _state.value.cryptoDepositIdempotencyKey == idempotencyKey) {
                    paymentDraftStore?.rotateAutomaticKey("crypto_invoice", amount)
                    val currentAmount = _state.value.depositAmount
                    val nextKey = paymentDraftStore?.getAutomaticKey("crypto_invoice", currentAmount)
                        ?: UUID.randomUUID().toString()
                    _state.value = _state.value.copy(cryptoDepositIdempotencyKey = nextKey)
                    _openUrl.emit(url)
                } else if (url == null) {
                    throw IllegalStateException("لم يتم إنشاء رابط الدفع.")
                } else {
                    _state.value = _state.value.copy(cryptoDepositError = "تغيّر مبلغ الإيداع أثناء إنشاء الفاتورة؛ لم نفتح رابط المبلغ السابق.")
                }
            } catch (e: Exception) {
                _state.value = _state.value.copy(cryptoDepositError = e.message ?: "تعذر بدء عملية الدفع بالعملة الرقمية.")
            } finally {
                _state.value = _state.value.copy(isCryptoDepositBusy = false)
            }
        }
    }

    /** Generates the real USDT-TRC20 receiving address for the Guardarian card-bridge flow (spec §6.5). */
    fun generateCardBridgeAddress() {
        val amount = _state.value.depositAmount
        val idempotencyKey = _state.value.cardBridgeIdempotencyKey
        if (amount < PayoutRules.MIN_DEPOSIT_USD) {
            _state.value = _state.value.copy(cardBridgeError = "الحد الأدنى للإيداع ${PayoutRules.MIN_DEPOSIT_USD.toInt()}$.")
            return
        }
        viewModelScope.launch {
            _state.value = _state.value.copy(isCardBridgeBusy = true, cardBridgeError = null)
            try {
                val result = NetworkModule.api.createNowPaymentsDirectPayment(
                    NetworkModule.authorizationHeader(), idempotencyKey, AmountRequest(amount)
                )
                if (_state.value.cardBridgeIdempotencyKey == idempotencyKey) {
                    _state.value = _state.value.copy(cardBridgeAddress = result.payAddress)
                } else {
                    _state.value = _state.value.copy(cardBridgeError = "تغيّر مبلغ الإيداع أثناء إنشاء العنوان؛ لم نعرض عنوان المبلغ السابق.")
                }
            } catch (e: Exception) {
                _state.value = _state.value.copy(cardBridgeError = e.message ?: "تعذر إنشاء عنوان استلام الدفع.")
            } finally {
                _state.value = _state.value.copy(isCardBridgeBusy = false)
            }
        }
    }

    fun resetCardBridgeAddress() {
        _state.value = _state.value.copy(
            cardBridgeAddress = "",
            cardBridgeIdempotencyKey = paymentDraftStore?.rotateAutomaticKey("card_bridge", _state.value.depositAmount)
                ?: UUID.randomUUID().toString()
        )
    }

    fun openGuardarian() {
        viewModelScope.launch { _openUrl.emit("https://guardarian.com") }
    }

    // ---- Withdraw tab ----

    fun onWithdrawAmountChange(amount: Double) {
        _state.value = _state.value.copy(
            withdrawAmount = amount,
            pendingLargeWithdrawConfirm = false,
            automatedPayoutIdempotencyKey = paymentDraftStore?.getAutomaticKey("automated_payout", amount)
                ?: UUID.randomUUID().toString(),
            manualPayoutIdempotencyKey = UUID.randomUUID().toString(),
            withdrawError = null
        )
    }

    fun onWithdrawMethodChange(method: String) {
        _state.value = _state.value.copy(
            withdrawMethod = method,
            manualPayoutIdempotencyKey = UUID.randomUUID().toString(),
            withdrawError = null
        )
    }

    fun onWithdrawAccountChange(v: String) {
        _state.value = _state.value.copy(
            withdrawAccount = v,
            manualPayoutIdempotencyKey = UUID.randomUUID().toString(),
            withdrawError = null
        )
    }

    fun connectPayoutAccount() {
        viewModelScope.launch {
            _state.value = _state.value.copy(isConnectPayoutBusy = true, withdrawError = null)
            try {
                val result = NetworkModule.api.createPayoutConnectLink(NetworkModule.authorizationHeader())
                _state.value = _state.value.copy(payoutAccountStatus = result.status)
                result.status.onboardingUrl?.let { _openUrl.emit(it) }
            } catch (e: Exception) {
                _state.value = _state.value.copy(withdrawError = e.message ?: "تعذر بدء ربط حساب الاستلام.")
            } finally {
                _state.value = _state.value.copy(isConnectPayoutBusy = false)
            }
        }
    }

    fun automatedWithdraw() {
        val s = _state.value
        val user = s.user ?: return
        val availableBalance = user.availableBalance ?: 0.0
        if (user.isKycVerified != true && user.kycDetails?.status != "verified") {
            _state.value = s.copy(withdrawError = "يجب إتمام التحقق من الهوية (KYC) أولاً.")
            return
        }
        if (s.withdrawAmount < PayoutRules.MIN_PAYOUT_USD) {
            _state.value = s.copy(withdrawError = "الحد الأدنى للسحب هو ${PayoutRules.MIN_PAYOUT_USD.toInt()} دولاراً.")
            return
        }
        if (s.withdrawAmount > availableBalance) {
            _state.value = s.copy(withdrawError = "المبلغ يتجاوز رصيدك المتاح للسحب.")
            return
        }
        viewModelScope.launch {
            _state.value = _state.value.copy(isAutomatedWithdrawBusy = true, withdrawError = null)
            try {
                val response = NetworkModule.api.createPayout(
                    NetworkModule.authorizationHeader(),
                    s.automatedPayoutIdempotencyKey,
                    AmountRequest(s.withdrawAmount)
                )
                if (response.processing) {
                    _state.value = _state.value.copy(
                        withdrawError = response.message ?: "طلب السحب قيد تأكيد Stripe؛ بقي المبلغ محجوزاً لمنع تكرار التحويل. أعد التحقق لاحقاً."
                    )
                } else {
                    paymentDraftStore?.rotateAutomaticKey("automated_payout", s.withdrawAmount)
                    val currentAmount = _state.value.withdrawAmount
                    val nextKey = paymentDraftStore?.getAutomaticKey("automated_payout", currentAmount)
                        ?: UUID.randomUUID().toString()
                    _state.value = _state.value.copy(
                        withdrawSuccessMessage = "تم تحويل المبلغ إلى حساب Stripe المتصل.",
                        automatedPayoutIdempotencyKey = nextKey
                    )
                }
            } catch (e: Exception) {
                val responseError = (e as? retrofit2.HttpException)
                    ?.response()?.errorBody()?.string()
                    ?.let { body -> runCatching { JSONObject(body).optString("error") }.getOrNull() }
                // Rotate only when the server confirms the previous transfer failed
                // and the reserved balance was refunded. A generic 409 (notably an
                // in-progress payout) or ambiguous 5xx must keep the original key.
                val confirmedRefund = responseError in listOf("payout_failed", "payout_previously_failed")
                if (confirmedRefund) paymentDraftStore?.rotateAutomaticKey("automated_payout", s.withdrawAmount)
                val currentAmount = _state.value.withdrawAmount
                val nextKey = if (confirmedRefund) {
                    paymentDraftStore?.getAutomaticKey("automated_payout", currentAmount) ?: UUID.randomUUID().toString()
                } else s.automatedPayoutIdempotencyKey
                _state.value = _state.value.copy(
                    withdrawError = e.message ?: "تعذر تنفيذ عملية السحب.",
                    automatedPayoutIdempotencyKey = nextKey
                )
            } finally {
                _state.value = _state.value.copy(isAutomatedWithdrawBusy = false)
            }
        }
    }

    /** Manual withdrawal is submitted to the server finance API; it reserves and audits the balance atomically. */
    fun submitManualWithdraw() {
        val s = _state.value
        val user = s.user ?: return

        if (s.withdrawAmount < PayoutRules.MIN_PAYOUT_USD) {
            _state.value = s.copy(withdrawError = "الحد الأدنى لطلب السحب هو ${PayoutRules.MIN_PAYOUT_USD.toInt()} دولاراً.")
            return
        }
        if (s.withdrawAmount > (user.availableBalance ?: 0.0)) {
            _state.value = s.copy(withdrawError = "المبلغ المطلوب يتجاوز رصيدك المتاح حالياً.")
            return
        }
        if (s.manualPayoutMethods.none { it.id == s.withdrawMethod }) {
            _state.value = s.copy(withdrawError = "طريقة السحب المحددة غير مهيأة حالياً.")
            return
        }
        if (s.withdrawAccount.isBlank()) {
            _state.value = s.copy(withdrawError = "يرجى كتابة عنوان المحفظة أو الحساب البنكي.")
            return
        }
        if (user.isKycVerified != true && user.kycDetails?.status != "verified") {
            _state.value = s.copy(withdrawError = "يجب إتمام التحقق من الهوية (KYC) قبل طلب السحب.")
            return
        }
        if (s.withdrawAmount >= LARGE_WITHDRAW_CONFIRM_THRESHOLD && !s.pendingLargeWithdrawConfirm) {
            _state.value = s.copy(pendingLargeWithdrawConfirm = true)
            return
        }

        val requestKey = paymentDraftStore?.getManualRequestKey(
            "payout", s.withdrawAmount, s.withdrawMethod, s.withdrawAccount.trim()
        ) ?: s.manualPayoutIdempotencyKey
        _state.value = _state.value.copy(manualPayoutIdempotencyKey = requestKey)
        viewModelScope.launch {
            _state.value = _state.value.copy(isManualWithdrawSubmitting = true, withdrawError = null, pendingLargeWithdrawConfirm = false)
            try {
                NetworkModule.api.createManualPayoutRequest(
                    NetworkModule.authorizationHeader(),
                    requestKey,
                    ManualPayoutRequestBody(
                        amount = s.withdrawAmount,
                        method = s.withdrawMethod,
                        destination = s.withdrawAccount.trim(),
                        idempotencyKey = requestKey
                    )
                )
                paymentDraftStore?.clearManualRequestKey(
                    "payout", s.withdrawAmount, s.withdrawMethod, s.withdrawAccount.trim(), requestKey
                )
                _state.value = _state.value.copy(
                    isManualWithdrawSubmitting = false,
                    withdrawSuccessMessage = "تم حجز المبلغ من أرباحك المتاحة وتسجيل طلب السحب. سيُنفّذ التحويل بعد مراجعة الإدارة.",
                    withdrawAccount = "",
                    manualPayoutIdempotencyKey = UUID.randomUUID().toString()
                )
            } catch (e: Exception) {
                _state.value = _state.value.copy(withdrawError = e.message ?: "تعذر إرسال طلب السحب.")
            } finally {
                _state.value = _state.value.copy(isManualWithdrawSubmitting = false)
            }
        }
    }

    fun cancelLargeWithdrawConfirm() {
        _state.value = _state.value.copy(pendingLargeWithdrawConfirm = false)
    }

    fun dismissWithdrawSuccess() {
        _state.value = _state.value.copy(withdrawSuccessMessage = null, activeTab = WalletTab.OVERVIEW)
    }

    fun clearDepositErrors() {
        _state.value = _state.value.copy(stripeDepositError = null, cryptoDepositError = null, cardBridgeError = null)
    }

    fun clearWithdrawError() {
        _state.value = _state.value.copy(withdrawError = null)
    }
}
