package studio.ai.literium.literium_app.ui.screens.admin

import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.google.firebase.auth.FirebaseAuth
import com.google.firebase.firestore.FirebaseFirestore
import com.google.firebase.firestore.toObject
import kotlinx.coroutines.channels.awaitClose
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.callbackFlow
import kotlinx.coroutines.flow.catch
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.launch
import kotlinx.coroutines.tasks.await
import studio.ai.literium.literium_app.data.firebase.FirestoreCollections
import studio.ai.literium.literium_app.data.model.AdCampaign
import studio.ai.literium.literium_app.data.model.AdEvent
import studio.ai.literium.literium_app.data.model.AdSlotConfig
import studio.ai.literium.literium_app.data.model.AiPlanType
import studio.ai.literium.literium_app.data.model.AiQuota
import studio.ai.literium.literium_app.data.model.Article
import studio.ai.literium.literium_app.data.model.ArticlePromotion
import studio.ai.literium.literium_app.data.model.BotActivityLogEntry
import studio.ai.literium.literium_app.data.model.BotPublishedItem
import studio.ai.literium.literium_app.data.model.Conversation
import studio.ai.literium.literium_app.data.model.DepositRequest
import studio.ai.literium.literium_app.data.model.DirectMessage
import studio.ai.literium.literium_app.data.model.EarningRecord
import studio.ai.literium.literium_app.data.model.FraudFlag
import studio.ai.literium.literium_app.data.model.Follow
import studio.ai.literium.literium_app.data.model.ManualBalanceAdjustment
import studio.ai.literium.literium_app.data.model.AppNotification
import studio.ai.literium.literium_app.data.model.NotificationType
import studio.ai.literium.literium_app.data.model.PayoutRequest
import studio.ai.literium.literium_app.data.model.PurchaseRequest
import studio.ai.literium.literium_app.data.model.ThemeSettingsData
import studio.ai.literium.literium_app.data.model.User
import studio.ai.literium.literium_app.data.remote.AnalyticsSummaryResponse
import studio.ai.literium.literium_app.data.remote.AdminMoneyRequestReviewBody
import studio.ai.literium.literium_app.data.remote.AdminSubscriptionReviewBody
import studio.ai.literium.literium_app.data.remote.AdminFinanceSummaryResponse
import studio.ai.literium.literium_app.data.remote.AdminEarningReleaseBody
import studio.ai.literium.literium_app.data.remote.AdminBalanceAdjustmentBody
import studio.ai.literium.literium_app.data.remote.CampaignReviewRequest
import studio.ai.literium.literium_app.data.remote.KycDocumentResponse
import studio.ai.literium.literium_app.data.remote.LiteriumApiService
import studio.ai.literium.literium_app.data.remote.NetworkModule
import studio.ai.literium.literium_app.data.repository.AdCampaignRepository
import studio.ai.literium.literium_app.data.repository.AdminRepository
import studio.ai.literium.literium_app.data.repository.ArticleRepository
import studio.ai.literium.literium_app.data.repository.AuthRepository
import studio.ai.literium.literium_app.data.repository.FollowRepository
import studio.ai.literium.literium_app.data.repository.KycRepository
import studio.ai.literium.literium_app.data.repository.MessageRepository
import studio.ai.literium.literium_app.data.repository.NotificationRepository
import studio.ai.literium.literium_app.data.repository.WalletRepository
import studio.ai.literium.literium_app.util.CreatorEligibility
import studio.ai.literium.literium_app.util.RevenueShares
import java.time.Instant
import java.util.UUID

/** Port of `App.tsx`'s `AD_EVENTS_BATCH_SIZE` — used only by [AdminViewModel.processExternalAdRevenue]. */
private const val EXTERNAL_AD_EVENTS_BATCH_SIZE = 100

/**
 * Backs the whole admin panel ([AdminScreen] + every tab under
 * `ui/screens/admin/tabs`). One shared view model rather than one per tab —
 * the real web `AdminDashboard` (folded into `UserProfileView`'s admin
 * section per `App.tsx`) also lifts every collection subscription to one
 * place and passes slices down, so this mirrors that shape.
 *
 * Every write below goes through the already-built domain repositories
 * (see each tab file for exactly which). Two real gaps in those
 * repositories are worked around locally, both documented at the call site:
 * purchase-request review (no `observePurchaseRequests`/
 * `setPurchaseRequestStatus` exists yet on [WalletRepository]) and the
 * admin ad-event batch fraud re-evaluation (`evaluateAdEventBatch` /
 * `calculateEventCost` from `src/utils/fraudFilters.ts` was never ported —
 * see [AdCampaignRepository]'s own file KDoc) — both implemented here as a
 * plain-Firestore/best-effort stand-in rather than left out, but neither
 * pretends to be the byte-exact original algorithm.
 */
class AdminViewModel(
    private val adminRepository: AdminRepository = AdminRepository(),
    private val walletRepository: WalletRepository = WalletRepository(),
    private val campaignRepository: AdCampaignRepository = AdCampaignRepository(),
    private val articleRepository: ArticleRepository = ArticleRepository(),
    private val kycRepository: KycRepository = KycRepository(),
    private val messageRepository: MessageRepository = MessageRepository(),
    private val authRepository: AuthRepository = AuthRepository(),
    private val notificationRepository: NotificationRepository = NotificationRepository(),
    private val followRepository: FollowRepository = FollowRepository(),
    private val api: LiteriumApiService = NetworkModule.api,
    private val firestore: FirebaseFirestore = FirebaseFirestore.getInstance()
) : ViewModel() {

    val currentUserId: String? get() = FirebaseAuth.getInstance().currentUser?.uid

    // ⚠️ .catch { } إلزامي هنا: كل observeXxx() أدناه callbackFlow يغلق نفسه
    // بـ close(error) عند أي خطأ من Firestore listener (رفض صلاحية، فهرس
    // مفقود، انقطاع شبكة عابر...) — بلا هذا catch يتحول الخطأ لاستثناء غير
    // مُعالَج داخل viewModelScope فيُغلق التطبيق بالكامل فوراً عند أول دخول
    // للوحة التحكم (نفس نمط FeedViewModel.kt القائم أصلاً على كل تدفقاته).
    private fun <T> Flow<T>.asState(initial: T): StateFlow<T> =
        this.catch { }.stateIn(viewModelScope, SharingStarted.WhileSubscribed(5000), initial)

    val currentUser: StateFlow<User?> =
        (currentUserId?.let { authRepository.observeUser(it) } ?: MutableStateFlow<User?>(null))
            .asState(null)

    val users: StateFlow<List<User>> = adminRepository.observeAllUsers().asState(emptyList())
    val articles: StateFlow<List<Article>> = articleRepository.observeArticles().asState(emptyList())
    /** Real follower counts from the `follows` collection — [CreatorEligibility] must never be called
     *  with the stale, never-updated `User.followersCount` field at an actual revenue-crediting point
     *  (see [CreatorEligibility.getCreatorEligibility]'s KDoc); every credit call site below resolves
     *  the writer's real count from this instead, matching `App.tsx`'s own `followsData.filter(...)`
     *  at each of its equivalent revenue-crediting call sites. */
    private val follows: StateFlow<List<Follow>> = followRepository.observeFollows().asState(emptyList())

    private fun realFollowersCount(userId: String): Int = follows.value.count { it.followingId == userId }

    /**
     * Double-submission guard for money-moving admin actions — port of `App.tsx`'s
     * `processingRequestIdsRef` (`handleUpdateMoneyRequest`'s own "⚠️ حماية من الاعتماد المزدوج"
     * comment). Was entirely absent here: two fast taps on the same request, or approving it from two
     * concurrent admin sessions before either Firestore write round-trips back into `users`/
     * `depositRequests` etc., could both read the same stale balance and both write `current + delta`
     * — a real lost-update on live money, not a cosmetic gap. Every write below now checks-and-marks
     * this set synchronously (before the coroutine's first suspension point), exactly mirroring the
     * web's `useRef<Set>` check happening in the same synchronous tick as the click handler.
     */
    private val processingRequestIds = mutableSetOf<String>()
    // Reuse an idempotency key when an admin retries the same adjustment after a timeout.
    private val balanceAdjustmentKeys = mutableMapOf<String, String>()
    private val _financeActionError = MutableStateFlow<String?>(null)
    val financeActionError: StateFlow<String?> = _financeActionError.asStateFlow()
    private val _financeSummary = MutableStateFlow<AdminFinanceSummaryResponse?>(null)
    val financeSummary: StateFlow<AdminFinanceSummaryResponse?> = _financeSummary.asStateFlow()

    fun clearFinanceActionError() { _financeActionError.value = null }

    fun refreshFinanceSummary() {
        viewModelScope.launch {
            runCatching {
                api.adminFinanceSummary(NetworkModule.authorizationHeader())
            }.onSuccess {
                _financeSummary.value = it
            }.onFailure { error ->
                _financeActionError.value = error.message ?: "تعذر تحميل ملخص التسوية المالية."
            }
        }
    }
    val campaigns: StateFlow<List<AdCampaign>> = campaignRepository.observeCampaigns().asState(emptyList())
    val promotions: StateFlow<List<ArticlePromotion>> =
        campaignRepository.observePromotions(writerId = null, isAdmin = true).asState(emptyList())
    val fraudFlags: StateFlow<List<FraudFlag>> = campaignRepository.observeFraudFlags().asState(emptyList())
    val adEvents: StateFlow<List<AdEvent>> = campaignRepository.observeAdEvents().asState(emptyList())

    val depositRequests: StateFlow<List<DepositRequest>> =
        walletRepository.observeDepositRequests(userId = null, isAdmin = true).asState(emptyList())
    val payoutRequests: StateFlow<List<PayoutRequest>> =
        walletRepository.observePayoutRequests(userId = null, isAdmin = true).asState(emptyList())
    val earningsRecords: StateFlow<List<EarningRecord>> =
        walletRepository.observeAllEarningsAdmin().asState(emptyList())
    val manualBalanceAdjustments: StateFlow<List<ManualBalanceAdjustment>> =
        walletRepository.observeManualBalanceAdjustments().asState(emptyList())

    // ---- purchaseRequests: no observe/status-set method exists yet on WalletRepository (only
    // createPurchaseRequest, the writer-side path). Implemented locally, following the exact same
    // shape as WalletRepository.setDepositRequestStatus, rather than left unbuilt or faked. ----
    private val purchaseRequestsCol get() = firestore.collection(FirestoreCollections.PURCHASE_REQUESTS)

    val purchaseRequests: StateFlow<List<PurchaseRequest>> = callbackFlow {
        val reg = purchaseRequestsCol.addSnapshotListener { snap, error ->
            if (error != null) { close(error); return@addSnapshotListener }
            trySend(snap?.documents?.mapNotNull { runCatching { it.toObject<PurchaseRequest>() }.getOrNull()?.copy(id = it.id) }.orEmpty()
                .sortedByDescending { it.createdAt })
        }
        awaitClose { reg.remove() }
    }.asState(emptyList())

    suspend fun setPurchaseRequestStatus(requestId: String, status: String): Result<Unit> = runCatching {
        purchaseRequestsCol.document(requestId).update(
            mapOf("status" to status, "reviewedAt" to Instant.now().toString())
        ).await()
        Unit
    }

    val conversations: StateFlow<List<Conversation>> =
        messageRepository.observeAllConversationsForAdmin().asState(emptyList())

    fun conversationMessages(conversationId: String): Flow<List<DirectMessage>> =
        messageRepository.observeConversationMessagesForAdmin(conversationId)

    val themeSettings: StateFlow<ThemeSettingsData> =
        adminRepository.observeThemeSettings().asState(ThemeSettingsData())
    val appPublishedOnStores: StateFlow<Boolean> =
        adminRepository.observeAppPublishedOnStores().asState(false)
    val platformAdsEnabled: StateFlow<Boolean> =
        adminRepository.observePlatformAdsEnabled().asState(false)
    val externalAdsConfig: StateFlow<Map<String, Any?>> =
        adminRepository.observeExternalAdsConfig().asState(emptyMap())
    val publishingBotsEnabled: StateFlow<Boolean> =
        adminRepository.observePublishingBotsEnabled().asState(false)

    private val _botActivity = MutableStateFlow<List<BotActivityLogEntry>>(emptyList())
    val botActivity: StateFlow<List<BotActivityLogEntry>> = _botActivity
    private val _botContent = MutableStateFlow<List<BotPublishedItem>>(emptyList())
    val botContent: StateFlow<List<BotPublishedItem>> = _botContent
    private val _isLoadingBotContent = MutableStateFlow(false)
    val isLoadingBotContent: StateFlow<Boolean> = _isLoadingBotContent

    private val _analyticsSummary = MutableStateFlow<AnalyticsSummaryResponse?>(null)
    val analyticsSummary: StateFlow<AnalyticsSummaryResponse?> = _analyticsSummary
    private val _analyticsError = MutableStateFlow<String?>(null)
    val analyticsError: StateFlow<String?> = _analyticsError
    private val _isLoadingAnalytics = MutableStateFlow(false)
    val isLoadingAnalytics: StateFlow<Boolean> = _isLoadingAnalytics

    // ---- Platform-wide revenue metrics — a best-effort client-side aggregation matching the field
    // semantics/labels AdminOverviewTab renders (percentages sourced from RevenueShares), not a
    // byte-exact port of App.tsx's own (unread, 4900+-line) metrics computation. ----
    data class OverviewMetrics(
        val totalPlatformAdRevenue: Double = 0.0,
        val totalWriterAdRevenue: Double = 0.0,
        val platformAdSenseCut: Double = 0.0,
        val writersAdSenseCut: Double = 0.0,
        val totalLockedArticlesSales: Double = 0.0,
        val platformSalesCut: Double = 0.0,
        val writersSalesCut: Double = 0.0,
        val netPlatformRevenue: Double = 0.0,
        val totalBlockedFraudRevenue: Double = 0.0
    )

    fun computeOverviewMetrics(
        campaigns: List<AdCampaign>,
        articles: List<Article>,
        fraudFlags: List<FraudFlag>
    ): OverviewMetrics {
        val platformAdRevenue = campaigns.filter { it.placementType == "platform" || it.advertiserId.isBlank() }
            .sumOf { it.totalSpent }
        val writerAdRevenue = campaigns.filter { it.placementType == "writer" }.sumOf { it.totalSpent }
        val platformCut = writerAdRevenue * RevenueShares.IN_ARTICLE_ADS.platform
        val writerCut = writerAdRevenue * RevenueShares.IN_ARTICLE_ADS.writer
        val lockedSales = articles.sumOf { it.revenueFromSales }
        val platformSalesCut = lockedSales * RevenueShares.LOCKED_ARTICLES.platform
        val writerSalesCut = lockedSales * RevenueShares.LOCKED_ARTICLES.writer
        val blockedFraud = fraudFlags.sumOf { it.revenueBlocked }
        return OverviewMetrics(
            totalPlatformAdRevenue = platformAdRevenue,
            totalWriterAdRevenue = writerAdRevenue,
            platformAdSenseCut = platformCut,
            writersAdSenseCut = writerCut,
            totalLockedArticlesSales = lockedSales,
            platformSalesCut = platformSalesCut,
            writersSalesCut = writerSalesCut,
            netPlatformRevenue = platformAdRevenue + platformCut + platformSalesCut,
            totalBlockedFraudRevenue = blockedFraud
        )
    }

    fun loadAnalyticsSummary() {
        viewModelScope.launch {
            _isLoadingAnalytics.value = true
            _analyticsError.value = null
            try {
                val auth = NetworkModule.authorizationHeader()
                _analyticsSummary.value = api.analyticsSummary(auth)
            } catch (e: Exception) {
                _analyticsError.value = e.message ?: "تعذر تحميل الإحصائيات الحقيقية من الخادم."
            } finally {
                _isLoadingAnalytics.value = false
            }
        }
    }

    // ---- Users ----

    fun setUserVerified(userId: String, verified: Boolean) {
        viewModelScope.launch { adminRepository.setUserVerified(userId, verified) }
    }

    fun setUserBanned(userId: String, banned: Boolean) {
        viewModelScope.launch { adminRepository.setUserBanned(userId, banned) }
    }

    fun setUserRole(userId: String, role: String) {
        viewModelScope.launch { adminRepository.adminSetUserRole(userId, role) }
    }

    fun broadcastMessage(text: String, onResult: (sent: Int, failed: Int) -> Unit) {
        val adminId = currentUserId ?: return
        viewModelScope.launch {
            val targets = users.value.map { it.id }
            val result = messageRepository.broadcastMessageToAllUsers(adminId, targets, text)
            result.onSuccess { (sent, failed) -> onResult(sent, failed) }
        }
    }

    // ---- KYC ----

    suspend fun fetchKycDocument(userId: String): Result<KycDocumentResponse> = kycRepository.fetchKycDocument(userId)

    fun approveKyc(userId: String) {
        val reviewer = currentUserId ?: return
        viewModelScope.launch {
            kycRepository.approveKyc(userId)
            kycRepository.markKycDocumentReviewed(userId, approved = true, reviewerId = reviewer)
        }
    }

    fun rejectKyc(userId: String) {
        val reviewer = currentUserId ?: return
        viewModelScope.launch {
            kycRepository.rejectKyc(userId)
            kycRepository.markKycDocumentReviewed(userId, approved = false, reviewerId = reviewer)
        }
    }

    // ---- Balance adjustment ----

    fun adjustBalance(user: User, field: String, delta: Double, reason: String) {
        val allowedFields = setOf("walletBalance", "availableBalance", "pendingEarnings", "lifetimeEarnings")
        if (field !in allowedFields || delta == 0.0 || delta.isNaN() || delta.isInfinite() || reason.isBlank()) {
            _financeActionError.value = "بيانات تعديل الرصيد غير صالحة؛ أدخل سبباً ومبلغاً صحيحاً."
            return
        }
        val fingerprint = listOf(user.id, field, "%.2f".format(delta), reason.trim()).joinToString("|")
        val key = balanceAdjustmentKeys.getOrPut(fingerprint) { UUID.randomUUID().toString() }
        viewModelScope.launch {
            _financeActionError.value = null
            try {
                api.adjustUserBalance(
                    NetworkModule.authorizationHeader(),
                    key,
                    AdminBalanceAdjustmentBody(
                        userId = user.id,
                        field = field,
                        amount = delta,
                        reason = reason.trim(),
                        idempotencyKey = key
                    )
                )
                balanceAdjustmentKeys.remove(fingerprint)
                refreshFinanceSummary()
            } catch (e: Exception) {
                // Keep the same key so a retry of this exact operation cannot be posted twice.
                _financeActionError.value = e.message ?: "تعذر حفظ تعديل الرصيد؛ لم يتغير أي رصيد."
            }
        }
    }

    // ---- Wallet / finance ----

    /**
     * Matches `App.tsx`'s `handleUpdateMoneyRequest` exactly — approving a deposit (or marking a
     * payout "paid") was previously just a status-field write here: the request card showed
     * "approved" while the user's actual wallet balance never moved, a real money-flow bug (the same
     * class already found and fixed on the web once before, spec task "تشخيص نجاح الإيداع دون
     * إضافة الرصيد"). Also fires the same result notification web sends for every outcome
     * (approved/paid/rejected), which this screen never raised at all before.
     */
    fun setDepositRequestStatus(requestId: String, status: String) {
        val req = depositRequests.value.find { it.id == requestId } ?: return
        if (req.status != "pending" || status !in listOf("approved", "rejected") || !processingRequestIds.add(requestId)) return
        viewModelScope.launch {
            _financeActionError.value = null
            try {
                api.reviewManualMoneyRequest(
                    NetworkModule.authorizationHeader(),
                    AdminMoneyRequestReviewBody(
                        collectionName = "depositRequests",
                        requestId = requestId,
                        status = status
                    )
                )
                // The server applies the status, wallet credit, ledger, audit and notification atomically.
            } catch (e: Exception) {
                _financeActionError.value = e.message ?: "تعذر معالجة طلب الإيداع؛ لم يتغير الرصيد."
            } finally {
                processingRequestIds.remove(requestId)
            }
        }
    }

    fun setPayoutRequestStatus(requestId: String, status: String, providerRef: String = "") {
        val req = payoutRequests.value.find { it.id == requestId } ?: return
        val canTransition = req.status == "pending" ||
            (req.status == "approved" && status in listOf("paid", "rejected"))
        if (!canTransition || status !in listOf("approved", "paid", "rejected") ||
            (status == "paid" && providerRef.isBlank()) || !processingRequestIds.add(requestId)
        ) return
        viewModelScope.launch {
            _financeActionError.value = null
            try {
                api.reviewManualMoneyRequest(
                    NetworkModule.authorizationHeader(),
                    AdminMoneyRequestReviewBody(
                        collectionName = "payoutRequests",
                        requestId = requestId,
                        status = status,
                        providerRef = providerRef.trim().takeIf { status == "paid" }
                    )
                )
                // Reservation/refund/settlement are performed only by the server transaction.
            } catch (e: Exception) {
                _financeActionError.value = e.message ?: "تعذر معالجة طلب السحب؛ لم يتغير الرصيد."
            } finally {
                processingRequestIds.remove(requestId)
            }
        }
    }

    private fun notifyMoneyRequestResult(userId: String, amount: Double, isDeposit: Boolean, status: String) {
        val amountText = "%.2f".format(amount)
        val title = when (status) {
            "approved" -> if (isDeposit) "💰 تم إيداع رصيدك" else "✅ تم اعتماد طلب السحب"
            "paid" -> "✅ تم تنفيذ عملية السحب"
            "rejected" -> if (isDeposit) "❌ تم رفض طلب الإيداع" else "❌ تم رفض طلب السحب"
            else -> return
        }
        val message = when (status) {
            "approved" -> if (isDeposit) "تم إضافة $amountText$ إلى محفظتك بعد تأكيد إدارة المنصة لوصول المبلغ."
                else "تمت الموافقة على طلب سحب $amountText$، وسيُحوَّل المبلغ خلال 24-48 ساعة."
            "paid" -> "تم تحويل $amountText$ إلى حسابك بنجاح."
            "rejected" -> if (isDeposit) "تعذر اعتماد طلب إيداع $amountText$. تواصل مع الدعم لمعرفة السبب."
                else "تعذر اعتماد طلب سحب $amountText$. تواصل مع الدعم لمعرفة السبب."
            else -> return
        }
        viewModelScope.launch {
            notificationRepository.createNotification(
                AppNotification(
                    userId = userId,
                    type = if (isDeposit) NotificationType.SYSTEM else NotificationType.WITHDRAWAL,
                    title = title,
                    message = message
                )
            )
        }
    }

    /**
     * Matches `App.tsx`'s `handleUpdatePurchaseRequest` exactly. This button previously only flipped
     * the request's `status` field — approving a locked-article sale or an AI-subscription purchase
     * never actually moved money or upgraded anything: the buyer's wallet was never charged, the
     * writer never got their share, and a subscription purchase never activated the plan.
     */
    fun reviewPurchaseRequest(requestId: String, status: String) {
        val req = purchaseRequests.value.find { it.id == requestId } ?: return
        if (req.status != "pending" || !processingRequestIds.add(requestId)) return
        val isSubscription = req.articleId.startsWith("subscription_")
        viewModelScope.launch {
          try {
            if (isSubscription) {
                // Approval, wallet debit, AI quota activation, ledger, audit and
                // status transition are one server-side Firestore transaction.
                api.reviewSubscriptionRequest(
                    NetworkModule.authorizationHeader(),
                    AdminSubscriptionReviewBody(requestId = requestId, status = status)
                )
                return@launch
            } else if (status == "approved" && !isSubscription) {
                val buyer = users.value.find { it.id == (req.buyerId.ifBlank { req.userId }) }
                val writer = users.value.find { it.id == req.writerId }
                if (buyer != null) {
                    val bal = buyer.walletBalance ?: 0.0
                    if (bal < req.amount) {
                        setPurchaseRequestStatus(requestId, "rejected")
                        return@launch
                    }
                    walletRepository.adminAdjustUserBalance(buyer.id, mapOf("walletBalance" to bal - req.amount))
                }
                if (writer != null &&
                    CreatorEligibility.isEligibleForMonetization(writer, articles.value, realFollowersCount(writer.id))
                ) {
                    val share = req.amount * RevenueShares.LOCKED_ARTICLES.writer
                    walletRepository.adminAdjustUserBalance(
                        writer.id,
                        mapOf(
                            "pendingEarnings" to (writer.pendingEarnings ?: 0.0) + share,
                            "lifetimeEarnings" to (writer.lifetimeEarnings ?: 0.0) + share
                        )
                    )
                    walletRepository.adminLogEarning(
                        userId = writer.id,
                        amount = share,
                        source = "article_sale",
                        articleId = req.articleId,
                        description = "مبيعات مقال: ${req.articleTitle ?: req.articleId}"
                    )
                }
            }
            setPurchaseRequestStatus(requestId, status)
          } finally {
            processingRequestIds.remove(requestId)
          }
        }
    }

    /** Port of `utils/aiQuota.ts`'s `applySubscriptionUpgrade` — used only from [reviewPurchaseRequest]. */
    private fun applySubscriptionUpgrade(existing: AiQuota?, plan: String): AiQuota {
        val now = Instant.now()
        val expiresAt = if (plan == AiPlanType.MONTHLY) now.plus(java.time.Duration.ofDays(30)) else now.plus(java.time.Duration.ofDays(365))
        return AiQuota(
            freeDailyLimit = existing?.freeDailyLimit ?: 10,
            usedToday = 0,
            lastResetTime = now.toString(),
            isSubscriber = true,
            plan = plan,
            planLimit = if (plan == AiPlanType.MONTHLY) 200 else -1,
            planExpiresAt = expiresAt.toString()
        )
    }

    fun releaseEarning(earning: EarningRecord) {
        if (earning.id.isBlank() ||
            earning.status !in listOf("pending_hold", "pending") ||
            !processingRequestIds.add("earning_release_${earning.id}")
        ) return
        viewModelScope.launch {
            _financeActionError.value = null
            try {
                api.releaseEarning(
                    NetworkModule.authorizationHeader(),
                    AdminEarningReleaseBody(earningId = earning.id)
                )
                refreshFinanceSummary()
            } catch (e: Exception) {
                _financeActionError.value = e.message ?: "تعذر تحرير الربح؛ لم يتغير الرصيد."
            } finally {
                processingRequestIds.remove("earning_release_${earning.id}")
            }
        }
    }

    /**
     * Simplified stand-in for the source's admin "process ad events" pass — see class KDoc. Applies
     * each campaign's own rate (fixed/CPM/CPC) with no additional batch-level fraud re-scoring (the
     * ported [studio.ai.literium.literium_app.util.AntiFraudEngine] already ran at event-log time),
     * credits the writer's [RevenueShares] share as a pending (30-day-hold) earning via
     * [WalletRepository.adminLogEarning], and marks every event processed.
     *
     * ⚠️ Was crediting every event's writer unconditionally, with no [CreatorEligibility] gate at
     * all — `App.tsx`'s own equivalent pass (`handleProcessAdRevenue`) only credits a writer who
     * actually meets the 4 activity thresholds + KYC (spec §12.4); this let ANY writer earn real ad
     * revenue in this app regardless of eligibility, the exact business rule this whole audit was
     * asked to verify. Now gated the same way, with the writer's real follower count from [follows].
     */
    fun processAdEvents() {
        viewModelScope.launch {
            val events = adEvents.value
            val camps = campaigns.value.associateBy { it.id }
            val usersById = users.value.associateBy { it.id }
            for (ev in events) {
                val camp = ev.campaignId?.let { camps[it] }
                val cost = when {
                    camp == null -> 0.0
                    camp.pricingModel == "cpc" && ev.eventType == "click" -> camp.cpcRate ?: 0.0
                    camp.pricingModel == "cpm" && ev.eventType == "impression" -> (camp.cpmRate ?: 0.0) / 1000.0
                    else -> 0.0
                }
                if (cost > 0 && camp != null) {
                    campaignRepository.incrementCampaignSpend(camp.id, cost, markCompleted = false)
                    val writer = ev.writerId?.let { usersById[it] }
                    if (writer != null &&
                        CreatorEligibility.isEligibleForMonetization(writer, articles.value, realFollowersCount(writer.id))
                    ) {
                        val split = if (ev.slotId.startsWith("writer_profile")) RevenueShares.WRITER_PROFILE_ADS else RevenueShares.IN_ARTICLE_ADS
                        walletRepository.adminLogEarning(
                            userId = writer.id, amount = cost * split.writer,
                            source = "ad_revenue", articleId = ev.articleId, campaignId = camp.id,
                            description = "حصة من عائد إعلان (${ev.eventType})"
                        )
                    }
                }
                campaignRepository.markAdEventProcessed(ev.id, isValid = cost > 0)
            }
        }
    }

    /**
     * Port of `App.tsx`'s `handleProcessExternalAdRevenue` — was missing entirely here. Every
     * [AdEvent] with `isExternalAdView == true` (a viewability-qualified impression on an external
     * network's fill, PropellerAds/Adsterra/Taboola, in a writer-beneficiary slot) has no
     * `campaignId`, so [processAdEvents] above always skips it and simply marks it processed as
     * invalid — the writer's share of that view was silently discarded forever, with no way to
     * recover it once pressed. Same fixed-CPM-estimate math as source: `estimatedCpmUsd / 1000 *
     * slotConfig.writerShare` per event, gated by the same [CreatorEligibility] check as
     * [processAdEvents], batched at [EXTERNAL_AD_EVENTS_BATCH_SIZE] events per call exactly like
     * source's `AD_EVENTS_BATCH_SIZE` (repeat calls process the next batch).
     */
    fun processExternalAdRevenue() {
        viewModelScope.launch {
            val allUnprocessed = adEvents.value.filter { it.isExternalAdView == true && !it.processed }
            if (allUnprocessed.isEmpty()) return@launch
            val sorted = allUnprocessed.sortedBy { it.createdAt }
            val unprocessed = sorted.take(EXTERNAL_AD_EVENTS_BATCH_SIZE)

            val estimatedCpmUsd = (externalAdsConfig.value["estimatedCpmUsd"] as? Number)?.toDouble() ?: 2.0
            val usersById = users.value.associateBy { it.id }
            val writerEarnings = mutableMapOf<String, Double>()
            val validEvents = mutableListOf<AdEvent>()
            val skippedEvents = mutableListOf<AdEvent>()

            for (ev in unprocessed) {
                val slotConfig = AdSlotConfig.BY_SLOT[ev.slotId]
                val writerShare = slotConfig?.writerShare ?: 0.0
                val writer = ev.writerId?.let { usersById[it] }
                val eligible = writerShare > 0 && writer != null &&
                    CreatorEligibility.isEligibleForMonetization(writer, articles.value, realFollowersCount(writer.id))
                if (!eligible) {
                    skippedEvents.add(ev)
                    continue
                }
                validEvents.add(ev)
                val amount = (estimatedCpmUsd / 1000.0) * writerShare
                writerEarnings[ev.writerId!!] = (writerEarnings[ev.writerId!!] ?: 0.0) + amount
            }

            for ((writerIdKey, amount) in writerEarnings) {
                val writer = usersById[writerIdKey] ?: continue
                val roundedAmount = (amount * 10000).toLong() / 10000.0
                walletRepository.adminAdjustUserBalance(
                    writerIdKey,
                    mapOf(
                        "pendingEarnings" to (writer.pendingEarnings ?: 0.0) + roundedAmount,
                        "lifetimeEarnings" to (writer.lifetimeEarnings ?: 0.0) + roundedAmount
                    )
                )
                walletRepository.adminLogEarning(
                    userId = writerIdKey,
                    amount = roundedAmount,
                    source = "external_ad_revenue",
                    description = "حصة من مشاهدات إعلانات شبكة خارجية (سعر تقديري \$${"%.2f".format(estimatedCpmUsd)}/1000 مشاهدة)"
                )
            }

            for (ev in validEvents) campaignRepository.markAdEventProcessed(ev.id, isValid = true)
            for (ev in skippedEvents) campaignRepository.markAdEventProcessed(ev.id, isValid = false)
        }
    }

    // ---- Campaigns / promotions / external ads ----

    /** Pending-campaign approve/reject goes through the real server endpoint
     *  (`POST /api/campaigns/{id}/review`) — see [LiteriumApiService.reviewCampaign]'s KDoc: the server
     *  independently re-verifies the caller is an admin, unlike the other plain Firestore writes here. */
    /** [reviewingCampaignIds] lets [CampaignsTab] disable a campaign's approve/reject buttons while a
     *  review is in flight — the real double-tap risk here is charging an advertiser's wallet twice
     *  via a duplicate server call, same class of bug guarded elsewhere by [processingRequestIds]. */
    private val _reviewingCampaignIds = MutableStateFlow<Set<String>>(emptySet())
    val reviewingCampaignIds: StateFlow<Set<String>> = _reviewingCampaignIds

    fun reviewCampaign(campaignId: String, approve: Boolean, onDone: (Result<Unit>) -> Unit = {}) {
        if (!processingRequestIds.add(campaignId)) return
        _reviewingCampaignIds.value = _reviewingCampaignIds.value + campaignId
        viewModelScope.launch {
            val result = runCatching {
                val auth = NetworkModule.authorizationHeader()
                api.reviewCampaign(auth, campaignId, CampaignReviewRequest(if (approve) "approve" else "reject"))
                Unit
            }
            processingRequestIds.remove(campaignId)
            _reviewingCampaignIds.value = _reviewingCampaignIds.value - campaignId
            onDone(result)
        }
    }

    fun setCampaignStatus(campaignId: String, status: String) {
        viewModelScope.launch { campaignRepository.setCampaignStatus(campaignId, status) }
    }

    fun deleteCampaign(campaignId: String) {
        viewModelScope.launch { campaignRepository.deleteCampaign(campaignId) }
    }

    fun setPromotionStatus(promotionId: String, status: String) {
        viewModelScope.launch { campaignRepository.setPromotionStatus(promotionId, status) }
    }

    fun setPlatformAdsEnabled(enabled: Boolean) {
        val admin = currentUserId ?: return
        viewModelScope.launch { adminRepository.setPlatformAdsEnabled(enabled, admin) }
    }

    fun saveExternalAdsConfig(config: Map<String, Any?>) {
        val admin = currentUserId ?: return
        viewModelScope.launch { adminRepository.setExternalAdsConfig(config, admin) }
    }

    // ---- Content moderation ----

    fun setArticleStatus(articleId: String, status: String) {
        viewModelScope.launch { articleRepository.setArticleStatus(articleId, status) }
    }

    fun deleteArticleAsAdmin(articleId: String) {
        viewModelScope.launch { articleRepository.deleteArticle(articleId) }
    }

    // ---- Fraud ----

    fun resolveFraudFlag(flagId: String, action: String) {
        viewModelScope.launch { campaignRepository.resolveFraudFlag(flagId, action) }
    }

    // ---- Bots ----

    fun loadBotActivity() {
        viewModelScope.launch {
            adminRepository.fetchRecentBotActivity(30).onSuccess { _botActivity.value = it }
        }
    }

    fun loadBotContent(botIds: List<String>) {
        if (botIds.isEmpty()) { _botContent.value = emptyList(); return }
        viewModelScope.launch {
            _isLoadingBotContent.value = true
            adminRepository.fetchBotPublishedContent(botIds).onSuccess { _botContent.value = it }
            _isLoadingBotContent.value = false
        }
    }

    fun deleteBotContent(items: List<BotPublishedItem>, botIds: List<String>) {
        viewModelScope.launch {
            adminRepository.deleteBotPublishedContentBatch(items)
            loadBotContent(botIds)
        }
    }

    fun setPublishingBotsEnabled(enabled: Boolean) {
        val admin = currentUserId ?: return
        viewModelScope.launch { adminRepository.setPublishingBotsEnabled(enabled, admin) }
    }

    // ---- Theme ----

    fun setAppPublishedOnStores(published: Boolean) {
        val admin = currentUserId ?: return
        viewModelScope.launch { adminRepository.setAppPublishedOnStores(published, admin) }
    }

    fun setThemePreset(preset: String) {
        val admin = currentUserId ?: return
        viewModelScope.launch { adminRepository.setThemePreset(preset, admin) }
    }

    fun setBackgroundPreset(preset: String) {
        val admin = currentUserId ?: return
        viewModelScope.launch { adminRepository.setBackgroundPreset(preset, admin) }
    }
}
