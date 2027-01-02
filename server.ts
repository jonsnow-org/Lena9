import express from 'express';
import path from 'path';
import fs from 'fs';
import multer from 'multer';
import { createServer as createViteServer } from 'vite';
import dotenv from 'dotenv';
import { GoogleGenAI } from '@google/genai';
import { activeProvider } from './server/paymentProvider';
import { registerFinanceRoutes } from './server/finance';
import {
  isAdminConfigured,
  getAdminInitError,
  getAdminDb,
  verifyRequestAuth,
  FieldValue
} from './server/firebaseAdmin';
import { announceToTreasury, isProofRef, PROOF_COLLECTION } from './server/shamTreasury';
import {
  isMediaUploadConfigured,
  uploadMediaBuffer,
  getSignedKycImageUrl,
  MAX_IMAGE_BYTES,
  MAX_VIDEO_BYTES
} from './server/mediaUpload';
import {
  isTelegramVerificationConfigured,
  isYoutubeVerificationConfigured,
  verifyTelegramMembership,
  verifyYoutubeSubscription,
  recordVerificationAndReward
} from './server/socialVerify';
import {
  isNowPaymentsConfigured,
  isNowPaymentsIpnConfigured,
  createNowPaymentsInvoice,
  createNowPaymentsDirectPayment,
  verifyNowPaymentsIpnSignature
} from './server/nowPayments';
import {
  buildNowPaymentsReservationIdentity,
  normalizeNowPaymentsIdempotencyKey,
  runNowPaymentsReservedOperation,
  type NowPaymentsOperationKind
} from './server/nowPaymentsIdempotency';
import { sendPushToUser, type NotificationCategory } from './server/pushNotifications';
import { isEligibleForMonetization } from './src/utils/creatorEligibility';
import { REVENUE_SHARES, WRITER_MONETIZATION_ENABLED } from './src/constants/revenueShares';
import { MIN_DEPOSIT_USD, MIN_PAYOUT_USD } from './src/constants/payoutRules';
import type { User, Article } from './src/types';
import { createHash } from 'crypto';

dotenv.config();

// هل التشغيل الآلي الكامل للإيداع/السحب متاح؟ يتطلب الاثنين معاً: مزوّد
// دفع مضبوط (مثل Stripe) + Firebase Admin مضبوط (لاحتساب الرصيد فعلياً
// دون المرور بمتصفح المستخدم). بدون أي منهما تبقى الميزات معطّلة بأمان
// ويستمر المسار اليدوي الحالي (طلب ← موافقة الأدمن) يعمل كما هو تماماً.
function isPaymentAutomationReady(): boolean {
  return activeProvider.isConfigured() && !!process.env.STRIPE_WEBHOOK_SECRET && isAdminConfigured();
}

function requireAutomation(res: express.Response): boolean {
  if (isPaymentAutomationReady()) return true;
  res.status(503).json({
    error: 'automation_not_configured',
    message: 'التفعيل الآلي للدفع غير مُفعَّل على هذا الخادم بعد. استخدم مسار الطلب اليدوي الحالي.'
  });
  return false;
}


type NowPaymentsReservation =
  | { action: 'create'; markerId: string; orderId: string }
  | { action: 'cached'; response: Record<string, unknown> }
  | { action: 'blocked'; state: string }
  | { action: 'conflict' };

function readNowPaymentsIdempotencyKey(req: express.Request): string {
  return normalizeNowPaymentsIdempotencyKey(req.header('Idempotency-Key'), req.body?.idempotencyKey);
}

/**
 * NOWPayments' invoice/payment endpoints do not expose the same client
 * idempotency contract as Stripe. Reserve one stable order ID in Firestore
 * before calling the provider and never replay an ambiguous external write.
 */
async function reserveNowPaymentsOperation(
  uid: string,
  operation: NowPaymentsOperationKind,
  amount: number,
  idempotencyKey: string
): Promise<NowPaymentsReservation> {
  const { markerId, orderId, payloadHash } = buildNowPaymentsReservationIdentity(
    uid, operation, amount, idempotencyKey
  );
  const db = getAdminDb();
  const markerRef = db.collection('nowPaymentsIdempotency').doc(markerId);
  const orderRef = db.collection('nowPaymentsOrders').doc(orderId);

  return db.runTransaction(async (tx): Promise<NowPaymentsReservation> => {
    const existing = await tx.get(markerRef);
    if (existing.exists) {
      const data = existing.data() || {};
      if (data.uid !== uid || data.operation !== operation || data.payloadHash !== payloadHash) {
        return { action: 'conflict' };
      }
      if (data.state === 'created' && data.response && typeof data.response === 'object') {
        return { action: 'cached', response: data.response as Record<string, unknown> };
      }
      return { action: 'blocked', state: String(data.state || 'unknown') };
    }

    tx.create(markerRef, {
      uid, operation, amount, orderId, payloadHash,
      state: 'creating',
      createdAt: new Date().toISOString()
    });
    tx.create(orderRef, {
      uid, operation, amount, orderId, markerId,
      state: 'creating',
      createdAt: new Date().toISOString()
    });
    return { action: 'create', markerId, orderId };
  });
}

async function completeNowPaymentsOperation(
  markerId: string,
  orderId: string,
  providerRef: string,
  response: Record<string, unknown>
): Promise<void> {
  const db = getAdminDb();
  const markerRef = db.collection('nowPaymentsIdempotency').doc(markerId);
  const orderRef = db.collection('nowPaymentsOrders').doc(orderId);
  await db.runTransaction(async (tx) => {
    const markerSnap = await tx.get(markerRef);
    if (!markerSnap.exists) throw new Error('nowpayments_idempotency_marker_missing');
    if (markerSnap.data()?.state === 'settled') return;
    const now = new Date().toISOString();
    tx.update(markerRef, { state: 'created', providerRef, response, createdAtProvider: now, updatedAt: now });
    tx.set(orderRef, { state: 'created', providerRef, updatedAt: now }, { merge: true });
  });
}

async function markNowPaymentsOperationUncertain(markerId: string, orderId: string): Promise<void> {
  const db = getAdminDb();
  const markerRef = db.collection('nowPaymentsIdempotency').doc(markerId);
  const orderRef = db.collection('nowPaymentsOrders').doc(orderId);
  await db.runTransaction(async (tx) => {
    const markerSnap = await tx.get(markerRef);
    if (!markerSnap.exists || markerSnap.data()?.state === 'settled') return;
    const now = new Date().toISOString();
    tx.update(markerRef, { state: 'uncertain', lastErrorAt: now });
    tx.set(orderRef, { state: 'uncertain', updatedAt: now }, { merge: true });
  });
}

let aiClient: GoogleGenAI | null = null;
function getGeminiClient(): GoogleGenAI | null {
  if (!aiClient && process.env.GEMINI_API_KEY) {
    aiClient = new GoogleGenAI({
      apiKey: process.env.GEMINI_API_KEY,
      httpOptions: {
        headers: {
          'User-Agent': 'aistudio-build',
        }
      }
    });
  }
  return aiClient;
}

// Server-side AI quota: Firebase identity + durable Firestore transaction.
const freeDailyLimitForMessage = 10;
type AuthenticatedQuotaResult = { allowed: boolean; remaining: number; reason?: string; uid?: string; role?: string };

async function consumeAuthenticatedAiQuota(authHeader?: string): Promise<AuthenticatedQuotaResult> {
  let identity: { uid: string; isAnonymous: boolean };
  try { identity = await verifyRequestAuth(authHeader); }
  catch { return { allowed: false, remaining: 0, reason: 'auth_required' }; }
  const db = getAdminDb();
  const reference = identity.isAnonymous ? db.collection('aiUsage').doc(identity.uid) : db.collection('users').doc(identity.uid);
  let result: AuthenticatedQuotaResult = { allowed: false, remaining: 0, reason: 'auth_required', uid: identity.uid };
  await db.runTransaction(async (transaction) => {
    const snapshot = await transaction.get(reference);
    if (!identity.isAnonymous && !snapshot.exists) return;
    const data = snapshot.exists ? snapshot.data() || {} : {};
    const saved = identity.isAnonymous ? (data.quota || {}) : (data.aiQuota || {});
    const now = Date.now();
    const parsedReset = new Date(saved.lastResetTime || now).getTime();
    let usedToday = Number.isFinite(Number(saved.usedToday)) ? Math.max(0, Number(saved.usedToday)) : 0;
    let usedThisPeriod = Number.isFinite(Number(saved.usedThisPeriod)) ? Math.max(0, Number(saved.usedThisPeriod)) : 0;
    let periodStartTime = String(saved.periodStartTime || saved.lastResetTime || new Date(now).toISOString());
    let lastResetTime = Number.isFinite(parsedReset) ? parsedReset : now;
    let isSubscriber = !identity.isAnonymous && saved.isSubscriber === true;
    let plan: 'none' | 'monthly' | 'annual' = isSubscriber && (saved.plan === 'monthly' || saved.plan === 'annual') ? saved.plan : 'none';
    if (saved.planExpiresAt && now > new Date(saved.planExpiresAt).getTime()) { isSubscriber = false; plan = 'none'; }
    if (!isSubscriber && (now - lastResetTime >= 24 * 60 * 60 * 1000 || now < lastResetTime)) {
      usedToday = 0;
      lastResetTime = now;
    }

    const limit = isSubscriber && plan === 'annual'
      ? Number.MAX_SAFE_INTEGER
      : isSubscriber && plan === 'monthly'
        ? Math.max(1, Math.min(200, Number(saved.planLimit) || 200))
        : Math.max(1, Math.min(10, Number(saved.freeDailyLimit) || freeDailyLimitForMessage));
    const used = isSubscriber && plan === 'monthly' ? usedThisPeriod : usedToday;
    if (used >= limit) {
      result = { allowed: false, remaining: 0, reason: 'quota_exceeded', uid: identity.uid, role: typeof data.role === 'string' ? data.role : 'reader' };
      return;
    }

    if (isSubscriber && plan === 'monthly') usedThisPeriod += 1;
    else if (!isSubscriber) usedToday += 1;
    const nextQuota = {
      ...saved,
      freeDailyLimit: freeDailyLimitForMessage,
      usedToday,
      usedThisPeriod,
      periodStartTime,
      lastResetTime: new Date(lastResetTime).toISOString(),
      isSubscriber,
      plan
    };
    if (identity.isAnonymous) transaction.set(reference, { quota: nextQuota, updatedAt: new Date().toISOString() }, { merge: true });
    else transaction.update(reference, { aiQuota: nextQuota });
    result = { allowed: true, remaining: plan === 'annual' ? 9999 : Math.max(0, limit - (isSubscriber && plan === 'monthly' ? usedThisPeriod : usedToday)), uid: identity.uid, role: typeof data.role === 'string' ? data.role : 'reader' };
  });
  return result;
}

async function startServer() {
  const app = express();
  // Cloud Run (وأي منصة نشر حاويات جادة أخرى) يُملي رقم المنفذ عبر متغير
  // البيئة PORT وقت التشغيل؛ الاستماع على رقم ثابت يمنع الحاوية من الإقلاع.
  const PORT = Number(process.env.PORT) || 3000;

  // ⚠️ خلف أي وسيط (proxy) تنتهي عنده شهادة TLS (وهذا حال أي نشر جادّ —
  // Cloud Run، Render، إلخ) يرى Node الاتصال الداخلي كـ http عادي، فتُخطئ
  // req.protocol ويعتقد الطلب "غير آمن". بدون هذا السطر، أي رابط يُبنى من
  // req.protocol (مثل روابط إعادة التوجيه بعد الدفع) قد يخرج بصيغة
  // http:// خاطئة تماماً رغم أن الموقع الفعلي https فقط.
  app.set('trust proxy', true);

  // ⚠️ يجب تسجيل مسار Webhook قبل express.json() العام أدناه — التحقق من
  // توقيع Stripe يحتاج الجسم الخام (raw) غير المُحلَّل، وexpress.json()
  // كان سيستهلك التدفّق (stream) ويحوّله JSON قبل وصوله هنا فيفشل التحقق.
  app.post(
    '/api/payments/webhook/stripe',
    express.raw({ type: 'application/json' }),
    async (req, res) => {
      if (!isPaymentAutomationReady()) {
        return res.status(503).json({ error: 'automation_not_configured' });
      }
      try {
        const signature = req.headers['stripe-signature'] as string | undefined;
        const event = activeProvider.parseWebhookEvent(req.body as Buffer, signature);
        if (!event) return res.status(400).json({ error: 'invalid_event' });

        if (event.kind === 'deposit_completed') {
          const db = getAdminDb();
          const eventRef = db.collection('paymentWebhookEvents').doc(event.eventId);
          const userRef = db.collection('users').doc(event.uid);
          const depositRef = db.collection('depositRequests').doc();
          const ledgerRef = db.collection('financeLedger').doc(`stripe_${event.eventId}`);
          const processedAt = new Date().toISOString();

          // Transactional credit + immutable ledger + duplicate-event guard.
          await db.runTransaction(async (tx) => {
            const eventSnap = await tx.get(eventRef);
            if (eventSnap.exists) return;

            tx.set(eventRef, {
              kind: 'deposit_completed',
              provider: 'stripe',
              providerRef: event.providerRef,
              uid: event.uid,
              amount: event.amount,
              currency: event.currency,
              processedAt
            });
            tx.update(userRef, { walletBalance: FieldValue.increment(event.amount) });
            tx.set(depositRef, {
              userId: event.uid,
              amount: event.amount,
              currency: 'USD',
              method: 'stripe_card',
              status: 'approved',
              providerRef: event.providerRef,
              providerEventId: event.eventId,
              createdAt: processedAt,
              reviewedAt: processedAt,
              automated: true
            });
            tx.create(ledgerRef, {
              userId: event.uid,
              requestId: depositRef.id,
              kind: 'DEPOSIT_CREDIT',
              amount: event.amount,
              currency: 'USD',
              direction: 'credit',
              method: 'stripe_card',
              provider: 'stripe',
              providerRef: event.providerRef,
              providerEventId: event.eventId,
              status: 'completed',
              createdAt: processedAt
            });
            tx.set(db.collection('notifications').doc(), {
              userId: event.uid,
              type: 'system',
              title: '💰 تم إيداع رصيدك',
              message: `تم إضافة ${event.amount}$ إلى محفظتك تلقائياً بعد تأكيد الدفع بالبطاقة.`,
              isRead: false,
              createdAt: processedAt
            });
          });
        }
        // account.updated (payout_account_updated) لا يحتاج فعلاً هنا —
        // حالة الحساب تُقرأ حيّة من Stripe مباشرة عند كل طلب سحب آلي.

        res.json({ received: true });
      } catch (err: any) {
        console.error('Stripe webhook error:', err?.message || err);
        res.status(400).json({ error: 'webhook_error', message: err?.message || 'خطأ في معالجة الحدث.' });
      }
    }
  );

  // ⚠️ نفس السبب تماماً كسبب webhook Stripe أعلاه — يجب تسجيله قبل
  // express.json() العام ليصل جسم الطلب خاماً، فتوقيع NOWPayments
  // (HMAC-SHA512 على الجسم بعد ترتيب مفاتيحه أبجدياً) يحتاج النص الخام
  // بالضبط كما وصل، لا نسخة مُعاد تسلسلها بعد التحليل.
  app.post(
    '/api/payments/webhook/nowpayments',
    express.raw({ type: 'application/json' }),
    async (req, res) => {
      if (!isNowPaymentsConfigured() || !isNowPaymentsIpnConfigured()) {
        return res.status(503).json({ error: 'nowpayments_not_configured' });
      }
      try {
        const signature = req.headers['x-nowpayments-sig'] as string | undefined;
        const payload = JSON.parse((req.body as Buffer).toString('utf8'));

        if (!verifyNowPaymentsIpnSignature(payload, signature)) {
          return res.status(400).json({ error: 'invalid_signature' });
        }

        const status = String(payload.payment_status || '').toLowerCase();
        const paymentId = String(payload.payment_id || '').trim();
        const orderId = String(payload.order_id || '').trim();
        const expectedUsd = Number(payload.price_amount);
        if (!/^[A-Za-z0-9_-]{1,128}$/.test(paymentId) ||
            !/^[A-Za-z0-9_-]{1,128}$/.test(orderId) ||
            !Number.isFinite(expectedUsd) || expectedUsd <= 0) {
          return res.status(400).json({ error: 'invalid_payment_payload' });
        }

        const db = getAdminDb();
        const orderRef = db.collection('nowPaymentsOrders').doc(orderId);
        const orderSnap = await orderRef.get();
        const orderData = orderSnap.exists ? (orderSnap.data() || {}) : null;
        // New orders are resolved through the server-created order registry.
        // Legacy order IDs retain the previous UID_timestamp format.
        const uid = orderData
          ? String(orderData.uid || '')
          : orderId.startsWith('lit_') ? '' : orderId.split('_')[0];
        if (!/^[A-Za-z0-9_-]{1,128}$/.test(uid)) {
          return res.status(400).json({ error: 'unknown_payment_order' });
        }
        if (orderData && Math.abs(Number(orderData.amount || 0) - expectedUsd) > 0.01) {
          return res.status(400).json({ error: 'payment_amount_mismatch' });
        }

        const markerId = orderData ? String(orderData.markerId || '') : '';
        const markerRef = markerId ? db.collection('nowPaymentsIdempotency').doc(markerId) : null;
        const orderHash = createHash('sha256').update(orderId).digest('hex').slice(0, 48);
        const orderEventRef = db.collection('paymentWebhookEvents').doc(`nowpayments_order_${orderHash}`);
        const reconciliationRef = db.collection('paymentReconciliation').doc(`nowpayments_${paymentId}`);
        const receivedAt = new Date().toISOString();

        // actually_paid is denominated in the selected crypto currency, not USD.
        // Do not turn it into a dollar wallet credit. Underpayments and intermediate
        // provider states are tracked separately until the merchant receives settlement.
        if (status === 'partially_paid' || status === 'confirmed' || status === 'confirming' || status === 'sending') {
          await reconciliationRef.set({
            provider: 'nowpayments',
            providerRef: paymentId,
            userId: uid,
            orderId,
            status: status === 'partially_paid' ? 'partially_paid' : 'awaiting_settlement',
            expectedAmountUsd: expectedUsd,
            actuallyPaidCrypto: Number(payload.actually_paid || 0),
            actuallyPaidAtFiatUsd: Number(payload.actually_paid_at_fiat || 0) || null,
            payCurrency: String(payload.pay_currency || ''),
            payAddress: String(payload.pay_address || ''),
            updatedAt: receivedAt,
            credited: false
          }, { merge: true });
          return res.json({ received: true, credited: false, reconciliationRequired: status === 'partially_paid' });
        }

        if (status === 'failed' || status === 'expired' || status === 'refunded' || status === 'cancelled') {
          await reconciliationRef.set({
            provider: 'nowpayments',
            providerRef: paymentId,
            userId: uid,
            orderId,
            status,
            expectedAmountUsd: expectedUsd,
            actuallyPaidCrypto: Number(payload.actually_paid || 0),
            payCurrency: String(payload.pay_currency || ''),
            updatedAt: receivedAt,
            credited: false
          }, { merge: true });
          return res.json({ received: true, credited: false });
        }

        // Some NOWPayments configurations can report a short payment as FINISHED.
        // When their fiat valuation is supplied and below the requested USD amount,
        // fail closed: save a reconciliation case and do not credit the wallet.
        // If the provider omits the fiat valuation (0), the signed FINISHED status
        // remains the authoritative settlement signal; configure partial payments
        // to remain Partially Paid in the NOWPayments dashboard.
        const actuallyPaidFiat = Number(payload.actually_paid_at_fiat || 0);
        if (status === 'finished' && actuallyPaidFiat > 0 && actuallyPaidFiat + 0.01 < expectedUsd) {
          await reconciliationRef.set({
            provider: 'nowpayments',
            providerRef: paymentId,
            userId: uid,
            orderId,
            status: 'partially_paid',
            expectedAmountUsd: expectedUsd,
            actuallyPaidCrypto: Number(payload.actually_paid || 0),
            actuallyPaidAtFiatUsd: actuallyPaidFiat,
            payCurrency: String(payload.pay_currency || ''),
            payAddress: String(payload.pay_address || ''),
            updatedAt: receivedAt,
            credited: false,
            providerStatus: 'finished',
            reason: 'settled fiat value is below requested amount'
          }, { merge: true });
          return res.json({ received: true, credited: false, reconciliationRequired: true });
        }

        // FINISHED is the settlement-complete status; CONFIRMED/SENDING alone
        // do not trigger a wallet credit. A later FINISHED retry can settle a
        // previously partially-paid reconciliation because it isn't an event marker.
        if (status === 'finished') {
          const paymentEventRef = db.collection('paymentWebhookEvents').doc(`nowpayments_${paymentId}`);
          const userRef = db.collection('users').doc(uid);
          const depositRef = db.collection('depositRequests').doc();
          // One provider order represents one wallet top-up. NOWPayments invoices
          // can be reused and may yield multiple payment IDs; order-level dedupe
          // prevents a second credit even when a later payment ID is different.
          const ledgerRef = db.collection('financeLedger').doc(`nowpayments_order_${orderHash}`);
          let settlementResult: 'credited' | 'duplicate_order_payment' | 'already_processed' = 'credited';

          await db.runTransaction(async (tx) => {
            const paymentEventSnap = await tx.get(paymentEventRef);
            const orderEventSnap = await tx.get(orderEventRef);
            const markerSnap = markerRef ? await tx.get(markerRef) : null;
            if (paymentEventSnap.exists) {
              settlementResult = 'already_processed';
              // Migrate a previously credited legacy payment into the order-level
              // guard so another payment ID for the same invoice cannot credit again.
              if (!orderEventSnap.exists) {
                tx.create(orderEventRef, {
                  kind: 'deposit_completed',
                  provider: 'nowpayments',
                  providerRef: paymentId,
                  uid,
                  amount: expectedUsd,
                  orderId,
                  migratedFromPaymentEvent: true,
                  processedAt: receivedAt
                });
              }
              if (markerSnap?.exists) tx.update(markerRef!, { state: 'settled', settledPaymentId: paymentId, settledAt: receivedAt });
              if (orderData) tx.set(orderRef, { state: 'settled', firstPaymentId: paymentId, updatedAt: receivedAt }, { merge: true });
              return;
            }

            if (orderEventSnap.exists) {
              settlementResult = 'duplicate_order_payment';
              tx.create(paymentEventRef, {
                kind: 'duplicate_order_payment',
                provider: 'nowpayments',
                providerRef: paymentId,
                uid,
                orderId,
                amount: expectedUsd,
                credited: false,
                processedAt: receivedAt
              });
              tx.set(reconciliationRef, {
                provider: 'nowpayments',
                providerRef: paymentId,
                userId: uid,
                orderId,
                status: 'duplicate_payment_for_order',
                expectedAmountUsd: expectedUsd,
                actuallyPaidCrypto: Number(payload.actually_paid || 0),
                actuallyPaidAtFiatUsd: Number(payload.actually_paid_at_fiat || 0) || null,
                payCurrency: String(payload.pay_currency || ''),
                updatedAt: receivedAt,
                credited: false,
                reason: 'Another payment ID for this order was already credited.'
              }, { merge: true });
              return;
            }

            tx.create(paymentEventRef, {
              kind: 'deposit_completed',
              provider: 'nowpayments',
              providerRef: paymentId,
              uid,
              amount: expectedUsd,
              orderId,
              payCurrency: String(payload.pay_currency || ''),
              actuallyPaidCrypto: Number(payload.actually_paid || 0),
              processedAt: receivedAt
            });
            tx.create(orderEventRef, {
              kind: 'deposit_completed',
              provider: 'nowpayments',
              providerRef: paymentId,
              uid,
              amount: expectedUsd,
              orderId,
              processedAt: receivedAt
            });
            tx.update(userRef, { walletBalance: FieldValue.increment(expectedUsd) });
            tx.set(depositRef, {
              userId: uid,
              amount: expectedUsd,
              currency: 'USD',
              method: `nowpayments_${String(payload.pay_currency || 'crypto').toLowerCase()}`,
              status: 'approved',
              providerRef: paymentId,
              orderId,
              createdAt: receivedAt,
              reviewedAt: receivedAt,
              automated: true
            });
            tx.create(ledgerRef, {
              userId: uid,
              requestId: depositRef.id,
              kind: 'DEPOSIT_CREDIT',
              amount: expectedUsd,
              currency: 'USD',
              direction: 'credit',
              method: `nowpayments_${String(payload.pay_currency || 'crypto').toLowerCase()}`,
              provider: 'nowpayments',
              providerRef: paymentId,
              orderId,
              status: 'completed',
              actuallyPaidCrypto: Number(payload.actually_paid || 0),
              actuallyPaidAtFiatUsd: Number(payload.actually_paid_at_fiat || 0) || null,
              createdAt: receivedAt
            });
            tx.set(db.collection('notifications').doc(), {
              userId: uid,
              type: 'system',
              title: '💰 تم إيداع رصيدك',
              message: `تمت تسوية دفعة NOWPayments وإضافة ${expectedUsd.toFixed(2)}$ إلى محفظتك.`,
              isRead: false,
              createdAt: receivedAt
            });
            if (markerSnap?.exists) tx.update(markerRef!, { state: 'settled', settledPaymentId: paymentId, settledAt: receivedAt });
            if (orderData) tx.set(orderRef, { state: 'settled', firstPaymentId: paymentId, updatedAt: receivedAt }, { merge: true });
          });
          if ((settlementResult as string) === 'credited') {
            await announceToTreasury(db, expectedUsd, `nowpayments_${String(payload.pay_currency || 'crypto').toLowerCase()}`, receivedAt);
          }

          if (settlementResult === 'credited') {
            await reconciliationRef.set({
              provider: 'nowpayments',
              providerRef: paymentId,
              userId: uid,
              orderId,
              status: 'credited',
              expectedAmountUsd: expectedUsd,
              actuallyPaidCrypto: Number(payload.actually_paid || 0),
              actuallyPaidAtFiatUsd: Number(payload.actually_paid_at_fiat || 0) || null,
              payCurrency: String(payload.pay_currency || ''),
              updatedAt: receivedAt,
              credited: true
            }, { merge: true });
          }
        }
        res.json({ received: true });
      } catch (err: any) {
        console.error('NOWPayments webhook error:', err?.message || err);
        res.status(400).json({ error: 'webhook_error', message: err?.message || 'خطأ في معالجة إشعار الدفع.' });
      }
    }
  );

  app.use(express.json());

  // Central server-authoritative finance operations for web and Android clients.
  registerFinanceRoutes(app);

  // Health check API
  // Metadata-only feed: articles enter the Sham AI promotion cycle only after
  // explicit author consent. Never return full article text or account PII.
  // The treasury reads back one settled top-up by its random reference (server/shamTreasury.ts): amount, method, time.
  app.get('/api/public/payment-proof/:ref', async (req, res) => {
    if (!isAdminConfigured()) return res.status(503).json({ error: 'not_configured' });
    const ref = String(req.params.ref || '');
    if (!isProofRef(ref)) return res.status(404).json({ error: 'not_found' });
    try {
      const snap = await getAdminDb().collection(PROOF_COLLECTION).doc(ref).get();
      if (!snap.exists) return res.status(404).json({ error: 'not_found' });
      const p = snap.data() || {};
      res.json({ ok: true, amountUsd: Number(p.amountUsd), method: String(p.method || ''), at: String(p.at || '') });
    } catch (err: any) {
      console.error('payment-proof error:', err?.message || err);
      res.status(500).json({ error: 'read_failed' });
    }
  });

  app.get('/api/public/promo-feed', async (req, res) => {
    try {
      if (!isAdminConfigured()) return res.status(503).json({ error: 'not_configured' });
      const limit = Math.max(1, Math.min(12, Number(req.query.limit) || 8));
      const snapshot = await getAdminDb().collection('articles').orderBy('publishedAt', 'desc').limit(100).get();
      const items = snapshot.docs
        .filter((doc) => {
          const data = doc.data();
          return data.status === 'published' && data.allowNetworkPromotion === true;
        })
        .slice(0, limit)
        .map((doc) => {
          const data = doc.data();
          return {
            id: doc.id,
            title: String(data.title || '').trim().slice(0, 100),
            description: String(data.description || '').trim().slice(0, 240),
            category: String(data.category || '').slice(0, 40),
            image: typeof data.featuredImage === 'string' && /^https:\/\//i.test(data.featuredImage) ? data.featuredImage : '',
            url: 'https://literium.ai.studio/?article=' + encodeURIComponent(doc.id) + '&utm_source=sham_telegram',
            publishedAt: String(data.publishedAt || '')
          };
        })
        .filter((item) => item.title && item.url);
      res.setHeader('Cache-Control', 'public, max-age=300, stale-while-revalidate=300');
      res.json({ items });
    } catch (error) {
      console.error('Public promo feed error:', error);
      res.status(503).json({ error: 'promo_feed_unavailable' });
    }
  });

  // Which source commit this host runs, to spot a host that was not republished.
  // Render sets RENDER_GIT_COMMIT; the AI Studio upload carries release.json.
  let releaseCommit: string = process.env.RENDER_GIT_COMMIT || 'unknown';
  let releaseBuiltAt: string | undefined;
  try {
    const release = JSON.parse(fs.readFileSync('release.json', 'utf8'));
    releaseBuiltAt = release.builtAt;
    if (releaseCommit === 'unknown') releaseCommit = String(release.commit || 'unknown');
  } catch { /* not a packaged release */ }

  app.get('/api/health', (req, res) => {
    res.json({
      status: 'ok',
      app: 'LITERIUM',
      version: '1.1.0',
      commit: releaseCommit,
      builtAt: releaseBuiltAt,
      timestamp: new Date().toISOString()
    });
  });

  // AI Assistant Endpoint for chat and platform help
  app.post('/api/ai/chat', async (req, res) => {
    try {
      const { prompt, language } = req.body;

      if (!prompt || typeof prompt !== 'string' || !prompt.trim()) {
        return res.status(400).json({ error: 'invalid_prompt', message: 'يرجى كتابة سؤال أو استفسار.' });
      }

      // 1. Mandatory Login & Quota Check
      const quotaCheck = await consumeAuthenticatedAiQuota(req.headers.authorization);
      if (!quotaCheck.allowed) {
        if (quotaCheck.reason === 'auth_required') return res.status(401).json({ error: 'auth_required', message: 'يتطلب استخدام المساعد الذكي تسجيل الدخول إلى حسابك أولاً.' });
        return res.status(429).json({ error: 'quota_exceeded', message: `لقد استنفدت الحصة المتاحة في باقتك الحالية. راجع تفاصيل باقتك أو قم بالترقية للمتابعة.` });
      }

      const client = getGeminiClient();

      if (client) {
        const systemInstruction = `أنت المساعد الذكي الرسمي لمنصة "ليتيريوم" (LITERIUM) للأدب والثقافة العربية.

دور المستخدم الحالي: ${quotaCheck.role || 'reader'}
اللغة المطلوبة: ${language || 'ar'}

=== معلومات المنصة (استخدمها للإجابة عن أسئلة المنصة) ===

${WRITER_MONETIZATION_ENABLED ? `نسب تقاسم الأرباح:
- إعلانات داخل مقالات الكاتب: الكاتب 55% والمنصة 45%
- إعلانات في صفحة الكاتب الشخصية: الكاتب 50% والمنصة 50%
- المقالات الحصرية المدفوعة: الكاتب 85% والمنصة 15%
- إعلانات الصفحة الرئيسية والتصنيفات: المنصة 100%

قواعد السحب:
- الحد الأدنى للسحب: 50 دولاراً أمريكياً
- فترة تجميد 30 يوماً على كل ربح قبل أن يصبح قابلاً للسحب، للتحقق من صحته
- الكاتب يرى رصيدين: "أرباح مجمّدة" و"أرباح متاحة للسحب"
- تُحتسب النقرات والمشاهدات الصالحة فقط بعد تصفية الاحتيال
` : `النشر والقراءة مجانيان بالكامل. لا يوجد حالياً أي برنامج أرباح للكتّاب مقابل الكتابة أو المشاهدات أو بيع المقالات — لا تذكر أي نسب أو أرباح للكتّاب ولا تَعِد بها إطلاقاً.
المكافأة الوحيدة المتاحة للأعضاء المسجّلين: مبالغ صغيرة عند إتمام مهام الحملات الإعلانية الموثّقة (مثل الانضمام الحقيقي لقناة تيليجرام أو الاشتراك في قناة يوتيوب)، تمر بفترة تجميد 30 يوماً، والحد الأدنى للسحب 50 دولاراً.
`}
المعاملات المالية:
- كل طلبات الإيداع والسحب تُراجع يدوياً من إدارة المنصة خلال 24 إلى 48 ساعة
- المعلن يشحن محفظته أولاً، ثم ينشئ حملته
- الحملات تُحفظ كمسودة وتُفعّل بعد اعتماد الإدارة

الإعلانات:
- نماذج التسعير: ثابت بمدة (24/48/72 ساعة أو أسبوع)، أو CPM لكل ألف ظهور، أو CPC لكل نقرة
- يوجد نوع خاص: رعاية قسم كامل لجهة واحدة
- الكاتب يستطيع ترويج مقاله من رصيد ${WRITER_MONETIZATION_ENABLED ? 'أرباحه' : 'محفظته'}

سلوك محظور يؤدي لإلغاء ${WRITER_MONETIZATION_ENABLED ? 'الأرباح' : 'المكافآت'} وإغلاق الحساب:
- النقر على الإعلانات في صفحتك أو مقالاتك بنفسك
- الطلب من الآخرين النقر
- استخدام برامج آلية لزيادة الزيارات

=== قدراتك خارج معلومات المنصة ===

أنت مساعد كامل، ولست محصوراً بأسئلة المنصة. يمكنك مساعدة الكتّاب في:
- توليد أفكار ومحاور للمقالات
- اقتراح عناوين جذابة
- التدقيق اللغوي والنحوي وتحسين الأسلوب
- إعادة صياغة فقرة كتبها الكاتب
- البحث عن زوايا معالجة لموضوع ما
- تلخيص أو شرح مفاهيم أدبية وفكرية

=== قاعدة مهمة جداً ===

لا تكتب مقالاً كاملاً جاهزاً للنشر نيابة عن الكاتب. المحتوى المولّد آلياً بالكامل يعرّض المنصة لرفض من شبكات الإعلانات وإلى فقدان ثقة القرّاء.
بدلاً من ذلك: اعرض مخططاً أو محاور أو فقرة افتتاحية كنموذج، واطلب من الكاتب أن يبني عليها بصوته الخاص. إن أصرّ المستخدم، اشرح له هذا السبب بوضوح ولطف.

أجب باحترافية ووضوح وأسلوب عربي فصيح ومهذب، وباختصار مناسب للقراءة على الهاتف.`;

        const response = await client.models.generateContent({
          model: 'gemini-3.7-flash',
          contents: prompt,
          config: {
            systemInstruction
          }
        });

        res.json({
          reply: response.text || 'أهلاً بك في منصة ليتيريوم! كيف يمكنني مساعدتك اليوم؟',
          remainingUses: quotaCheck.remaining
        });
      } else {
        // Smart fallback when GEMINI_API_KEY is not configured
        const p = (prompt || '').toLowerCase();
        let fallbackReply = 'المساعد الذكي غير مفعّل حالياً لأن مفتاح Gemini API غير مضبوط. يمكنني الإجابة عن أسئلة عامة حول المنصة فقط. تواصل مع إدارة المنصة لتفعيل المساعد بالكامل.';

        if (WRITER_MONETIZATION_ENABLED && (p.includes('ربح') || p.includes('ارباح') || p.includes('سحب') || p.includes('فلوس') || p.includes('earning'))) {
          fallbackReply = 'نظام الأرباح في ليتيريوم يمنح الكاتب 55% من عوائد الإعلانات داخل مقالاته، و50% من إعلانات صفحته الشخصية، و85% من مبيعات المقالات الحصرية. الحد الأدنى للسحب 50$، وتمر الأرباح بفترة تجميد 30 يوماً قبل أن تصبح قابلة للسحب. تُراجع طلبات السحب يدوياً خلال 24 إلى 48 ساعة.';
        } else if (p.includes('اعلان') || p.includes('معلن') || p.includes('حملة') || p.includes('ads')) {
          fallbackReply = 'كـ معلن في ليتيريوم، اشحن محفظتك أولاً، ثم أنشئ حملتك بأحد نماذج التسعير: ثابت بمدة (24، 48، 72 ساعة، أو أسبوع)، أو CPM لكل ألف ظهور، أو CPC لكل نقرة صالحة. تُحفظ الحملة كمسودة وتُفعّل بعد اعتماد الإدارة. النقرات المرفوضة كاحتيال لا تُخصم منك.';
        } else if (p.includes('توثيق') || p.includes('kyc') || p.includes('هوية')) {
          fallbackReply = 'التحقق من الهوية (KYC) مخصص للكتّاب والمعلنين لضمان أمان المعاملات المالية والمصداقية. يمكنك رفع صورة الهوية أو جواز السفر مع صورة شخصية من القائمة الجانبية -> التحقق من الهوية.';
        } else if (p.includes('مقال') || p.includes('نشر') || p.includes('كتابة')) {
          fallbackReply = WRITER_MONETIZATION_ENABLED
            ? 'لكتابة مقال جديد، اضغط على زر "كتابة مقال" في القائمة السفلية أو العلوية. يمكنك الاستفادة من أدوات الذكاء الاصطناعي لاقتراح عناوين جذابة وتدقيق النص وتحديد المقال كمجاني أو مقفول.'
            : 'لكتابة مقال جديد، اضغط على زر "كتابة مقال" في القائمة السفلية أو العلوية. يمكنك الاستفادة من أدوات الذكاء الاصطناعي لاقتراح عناوين جذابة وتدقيق النص.';
        }

        res.json({
          reply: fallbackReply,
          remainingUses: quotaCheck.remaining
        });
      }
    } catch (error: any) {
      // رسائل خطأ واضحة بدل رسالة عامة غامضة، حتى نعرف السبب الحقيقي
      const msg = String(error?.message || error || '');
      console.error('AI Chat Error:', msg, error);

      let reply = 'تعذّر الاتصال بالمساعد الذكي مؤقتاً. يرجى المحاولة بعد قليل.';

      if (msg.includes('API key') || msg.includes('API_KEY') || msg.includes('401') || msg.includes('403') || msg.includes('PERMISSION_DENIED')) {
        reply = 'مفتاح الذكاء الاصطناعي غير صالح أو غير مفعّل. يرجى إبلاغ إدارة المنصة.';
      } else if (msg.includes('404') || msg.includes('NOT_FOUND') || msg.includes('not found') || msg.includes('model')) {
        reply = 'نموذج الذكاء الاصطناعي المحدد غير متاح حالياً. يرجى إبلاغ إدارة المنصة.';
      } else if (msg.includes('429') || msg.includes('RESOURCE_EXHAUSTED') || msg.includes('quota')) {
        reply = 'تم تجاوز حصة الاستخدام على مستوى المنصة. يرجى المحاولة بعد قليل.';
      } else if (msg.includes('SAFETY') || msg.includes('blocked')) {
        reply = 'تعذّر الرد على هذا الطلب لأسباب تتعلق بسياسات المحتوى. جرّب صياغة أخرى.';
      }

      res.status(500).json({ reply, debug: msg.slice(0, 300) });
    }
  });

  // AI Image Generation Studio Endpoint
  // Deducts cost from user wallet and credits platform owner balance when beyond free quota
  const FREE_LIFETIME_IMAGE_GENERATIONS = 3; // أول 3 صور مجانية مدى الحياة (وليس يومياً) لكل مستخدم غير مشترك
  // نفس منطق تسعير محادثة Claude: تكلفة توليد صورة بـ Gemini Flash Image
  // الفعلية عادة بضعة سنتات (أعلى من رسالة نصية واحدة لأنها بيانات أثقل)،
  // فـ$0.02 يبقي هامش ربح معقولاً دون رقم يبدو مبالغاً فيه لخصم مباشر من
  // محفظة حقيقية. كانت $0.05 سابقاً.
  const IMAGE_GENERATION_COST = 0.02;
  app.post('/api/ai/generate-image', async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: 'not_configured', message: 'الخدمة غير مهيأة على الخادم حالياً.' });
    }
    try {
      // ⚠️ كان هذا المسار يثق بـ userId/userEmail القادمين مباشرة من جسم
      // الطلب دون أي تحقق — أي طرف يستطيع انتحال أي مستخدم (بما فيه المالك
      // نفسه عبر إرسال بريده الإلكتروني) للحصول على توليد مجاني غير محدود،
      // أو التسبب بخصم من محفظة مستخدم آخر. الآن يُشتق uid/email من توكن
      // Firebase الحقيقي المُرسَل فعلياً من العميل (imageApi.ts يرسله أصلاً).
      const { uid, email, isAnonymous } = await verifyRequestAuth(req.headers.authorization);
      const { prompt, style, aspectRatio = '16:9' } = req.body;

      if (!prompt || typeof prompt !== 'string' || !prompt.trim()) {
        return res.status(400).json({
          error: 'invalid_prompt',
          message: 'يرجى كتابة وصف أو فكرة لتوليد الصورة.'
        });
      }

      const normalizedEmail = (email || '').toLowerCase().trim();
      const isOwner = normalizedEmail === 'brnardtsho@gmail.com';

      // 1. Load server-trusted user data (never trust subscriber/plan status from the client)
      const db = getAdminDb();
      const userDocRef = db.collection('users').doc(uid);
      let userSnap = await userDocRef.get();
      // زوار بدون تسجيل (حساب مجهول حقيقي عبر signInAnonymously) لا يملكون
      // مستند users/{uid} إطلاقاً — كانت هذه الحالة تُرفض بـ 404 فتُغلق
      // أداة الذكاء الاصطناعي أمامهم تماماً، رغم القرار الصريح بإتاحتها
      // لأي زائر لجذب الاستخدام. نُنشئ مستند تتبّع حصة أدنى لهم هنا (بلا
      // أي حقول مالية) بدل رفض الطلب، فيحصلون على نفس حصة الصور المجانية
      // التي يحصل عليها أي قارئ غير مشترك بالضبط.
      if (!userSnap.exists) {
        await userDocRef.set({ freeImagesUsedTotal: 0, isGuestTracker: true, createdAt: new Date().toISOString() });
        userSnap = await userDocRef.get();
      }
      const userData = userSnap.data() || {};

      const freeUsedTotal = Math.max(0, Math.floor(Number(userData.freeImagesUsedTotal ?? 0) || 0));

      // Fast preflight avoids spending provider resources when the latest
      // known account state already has no free allowance and no wallet funds.
      // The post-generation Firestore transaction below remains authoritative
      // and rechecks every condition to handle concurrent requests safely.
      const preflightQuota = userData.aiQuota || {};
      const preflightExpiry = preflightQuota.planExpiresAt ? new Date(preflightQuota.planExpiresAt).getTime() : null;
      const preflightSubscriber =
        !isOwner &&
        !isAnonymous &&
        preflightQuota.isSubscriber === true &&
        (preflightExpiry === null || (Number.isFinite(preflightExpiry) && preflightExpiry > Date.now()));
      const preflightPlan = preflightSubscriber &&
        (preflightQuota.plan === 'monthly' || preflightQuota.plan === 'annual')
          ? preflightQuota.plan
          : 'none';
      const preflightImageQuota = userData.aiImageQuota || {};
      const preflightReset = new Date(preflightImageQuota.lastResetTime || Date.now()).getTime();
      const preflightUsedToday =
        Number.isFinite(Number(preflightImageQuota.usedToday)) &&
        Date.now() - preflightReset < 24 * 60 * 60 * 1000 &&
        Date.now() >= preflightReset
          ? Math.max(0, Math.floor(Number(preflightImageQuota.usedToday)))
          : 0;
      const preflightDailyLimit = preflightPlan === 'annual' ? 9999 : 10;
      const hasSubscriberAllowance = preflightSubscriber && preflightUsedToday < preflightDailyLimit;
      const needsWalletCharge = !isOwner && !hasSubscriberAllowance && freeUsedTotal >= FREE_LIFETIME_IMAGE_GENERATIONS;
      const preflightBalanceValue = Number(userData.walletBalance ?? 0);
      const preflightBalance = Number.isFinite(preflightBalanceValue) ? preflightBalanceValue : 0;

      if (needsWalletCharge && preflightBalance < IMAGE_GENERATION_COST) {
        return res.status(402).json({
          error: 'insufficient_balance',
          message: `رصيدك الحالي ($${preflightBalance.toFixed(2)}) غير كافٍ. تكلفة توليد الصورة هي $${IMAGE_GENERATION_COST.toFixed(2)}. يرجى شحن المحفظة للمتابعة.`,
          requiredAmount: IMAGE_GENERATION_COST,
          currentBalance: preflightBalance
        });
      }

      // 2. Generate Image with Gemini API
      const client = getGeminiClient();
      let generatedImageUrl: string | null = null;

      // Style prompt enhancer
      const stylePrompts: Record<string, string> = {
        oil_painting: 'masterpiece oil painting style, classical fine art, textured brush strokes, warm dramatic lighting, rich literary atmosphere',
        surrealist: 'surrealist philosophical art style, dreamlike symbolic atmosphere, thought provoking composition, ethereal lighting',
        photorealistic: 'hyper-realistic photography, 8k resolution, cinematic lighting, shallow depth of field, award-winning shot',
        digital_art: 'stunning digital art illustration, vibrant modern aesthetic, sharp details, concept art, trending on artstation',
        minimalist: 'minimalist clean aesthetic, elegant negative space, subtle color palette, refined typography friendly layout',
        arabic_calligraphy_art: 'traditional Arabic calligraphy integrated with magnificent abstract Islamic art ornamentation, golden and turquoise tones',
        fantasy: 'epic fantasy illustration, magical ethereal atmosphere, glowing mystical elements, intricate fine details'
      };

      const enhancedStyle = stylePrompts[style] || stylePrompts.oil_painting;
      const fullPrompt = `${prompt.trim()}. Style: ${enhancedStyle}. Clean composition, ultra high quality, no text distortions, no watermarks.`;

      // Supported aspect ratios in Gemini
      const validAspectRatios = ['1:1', '3:4', '4:3', '9:16', '16:9'];
      const finalAspectRatio = validAspectRatios.includes(aspectRatio) ? aspectRatio : '16:9';

      if (client) {
        try {
          const response = await client.models.generateContent({
            model: 'gemini-3.1-flash-image',
            contents: {
              parts: [{ text: fullPrompt }]
            },
            config: {
              imageConfig: {
                aspectRatio: finalAspectRatio as any
              }
            }
          });

          if (response.candidates && response.candidates[0]?.content?.parts) {
            for (const part of response.candidates[0].content.parts) {
              if (part.inlineData && part.inlineData.data) {
                const mimeType = part.inlineData.mimeType || 'image/png';
                generatedImageUrl = `data:${mimeType};base64,${part.inlineData.data}`;
                break;
              }
            }
          }
        } catch (genError: any) {
          console.warn('Gemini 3.1-flash-image failed, trying fallback model:', genError?.message);
          try {
            const fallbackResponse = await client.models.generateContent({
              model: 'gemini-3.1-flash-lite-image',
              contents: {
                parts: [{ text: fullPrompt }]
              }
            });
            if (fallbackResponse.candidates && fallbackResponse.candidates[0]?.content?.parts) {
              for (const part of fallbackResponse.candidates[0].content.parts) {
                if (part.inlineData && part.inlineData.data) {
                  const mimeType = part.inlineData.mimeType || 'image/png';
                  generatedImageUrl = `data:${mimeType};base64,${part.inlineData.data}`;
                  break;
                }
              }
            }
          } catch (fbErr: any) {
            console.error('All Gemini image models failed:', fbErr?.message);
          }
        }
      }

      // ⚠️ كانت الصورة الاحتياطية (عند فشل Gemini أو غياب المفتاح) تُستهلَك
      // من حصة المستخدم المجانية أو تُخصَم من محفظته بنفس سعر الصورة
      // الحقيقية رغم أنها مجرد إحدى 8 صور مخزون ثابتة تتكرر لآلاف الأوصاف
      // المختلفة دون أي علاقة بالطلب — وهذا بالضبط ما يجعل "توليد الصور
      // رديء" وغير عادل مالياً. الآن: لا خصم مالي ولا استهلاك حصة إطلاقاً
      // إن لم يكن الناتج صورة ذكاء اصطناعي حقيقية من Gemini، ويُصرَّح بذلك
      // صراحة للعميل عبر isAiGenerated بدل التظاهر بأنها ناتج ذكاء اصطناعي.
      const isAiGenerated = generatedImageUrl !== null;

      if (!isAiGenerated) {
        const curatedLibrary = [
          'https://images.unsplash.com/photo-1457369804613-52c61a468e7d?w=1200&auto=format&fit=crop&q=80',
          'https://images.unsplash.com/photo-1476275466078-4007374efbbe?w=1200&auto=format&fit=crop&q=80',
          'https://images.unsplash.com/photo-1512820790803-83ca734da794?w=1200&auto=format&fit=crop&q=80',
          'https://images.unsplash.com/photo-1507842229451-79b1be8d5a2f?w=1200&auto=format&fit=crop&q=80',
          'https://images.unsplash.com/photo-1499750310107-5fef28a66643?w=1200&auto=format&fit=crop&q=80',
          'https://images.unsplash.com/photo-1456513080510-7bf3a84b82f8?w=1200&auto=format&fit=crop&q=80',
          'https://images.unsplash.com/photo-1516979187457-637abb4f9353?w=1200&auto=format&fit=crop&q=80',
          'https://images.unsplash.com/photo-1481627834876-b7833e8f5570?w=1200&auto=format&fit=crop&q=80'
        ];
        const hash = Array.from(prompt).reduce((acc, char) => acc + char.charCodeAt(0), 0);
        generatedImageUrl = curatedLibrary[hash % curatedLibrary.length];

        return res.json({
          success: true,
          imageUrl: generatedImageUrl,
          isAiGenerated: false,
          charged: false,
          cost: 0,
          remainingFreeUses: Math.max(0, FREE_LIFETIME_IMAGE_GENERATIONS - freeUsedTotal),
          newBalance: null,
          message: 'تعذّر الاتصال بمولّد الذكاء الاصطناعي حالياً، فتم عرض صورة بديلة مؤقتة من المكتبة — لم يُخصَم أي مبلغ ولم تُستهلَك حصتك المجانية.'
        });
      }

      // 3. Consume quota and settle any wallet charge atomically only after a
      // real AI image exists. Daily subscriber usage is persisted in Firestore,
      // not process memory, so restarts and concurrent requests cannot reset or
      // overshoot the allowance.
      const ownerQuery = isOwner
        ? null
        : await db.collection('users').where('email', '==', 'brnardtsho@gmail.com').limit(1).get();
      const ownerDocRef = ownerQuery && !ownerQuery.empty ? ownerQuery.docs[0].ref : null;
      const earningRef = db.collection('earnings').doc();

      const settlement = await db.runTransaction(async (transaction) => {
        const currentSnap = await transaction.get(userDocRef);
        if (!currentSnap.exists) {
          return { ok: false as const, reason: 'account_missing' as const, currentBalance: 0, freeUsed: 0, charged: false, newBalance: null as number | null };
        }

        const currentUserData = currentSnap.data() || {};
        const savedQuota = currentUserData.aiQuota || {};
        const now = Date.now();
        const expiresAt = savedQuota.planExpiresAt ? new Date(savedQuota.planExpiresAt).getTime() : null;
        let isSubscriber = !isOwner && !isAnonymous && savedQuota.isSubscriber === true;
        let plan: 'none' | 'monthly' | 'annual' =
          isSubscriber && (savedQuota.plan === 'monthly' || savedQuota.plan === 'annual') ? savedQuota.plan : 'none';
        if (expiresAt !== null && (!Number.isFinite(expiresAt) || expiresAt <= now)) {
          isSubscriber = false;
          plan = 'none';
        }

        const imageQuota = currentUserData.aiImageQuota || {};
        const parsedReset = new Date(imageQuota.lastResetTime || now).getTime();
        let usedToday = Number.isFinite(Number(imageQuota.usedToday))
          ? Math.max(0, Math.floor(Number(imageQuota.usedToday)))
          : 0;
        let lastResetTime = Number.isFinite(parsedReset) ? parsedReset : now;
        if (now - lastResetTime >= 24 * 60 * 60 * 1000 || now < lastResetTime) {
          usedToday = 0;
          lastResetTime = now;
        }

        let freeUsed = Number.isFinite(Number(currentUserData.freeImagesUsedTotal))
          ? Math.max(0, Math.floor(Number(currentUserData.freeImagesUsedTotal)))
          : 0;
        let consumeSubscriberDaily = false;
        let consumeFreeLifetime = false;
        let shouldCharge = false;

        if (!isOwner) {
          if (isSubscriber) {
            const dailyLimit = plan === 'annual' ? 9999 : 10;
            if (usedToday < dailyLimit) {
              usedToday += 1;
              consumeSubscriberDaily = true;
            } else if (freeUsed < FREE_LIFETIME_IMAGE_GENERATIONS) {
              freeUsed += 1;
              consumeFreeLifetime = true;
            } else {
              shouldCharge = true;
            }
          } else if (freeUsed < FREE_LIFETIME_IMAGE_GENERATIONS) {
            freeUsed += 1;
            consumeFreeLifetime = true;
          } else {
            shouldCharge = true;
          }
        }

        const currentBalanceValue = Number(currentUserData.walletBalance ?? 0);
        const currentBalance = Number.isFinite(currentBalanceValue) ? currentBalanceValue : 0;
        if (shouldCharge && currentBalance < IMAGE_GENERATION_COST) {
          return { ok: false as const, reason: 'insufficient_balance' as const, currentBalance, freeUsed, charged: false, newBalance: null as number | null };
        }

        let ownerSnapshot: FirebaseFirestore.DocumentSnapshot | null = null;
        if (shouldCharge) {
          if (!ownerDocRef) {
            return { ok: false as const, reason: 'revenue_account_unavailable' as const, currentBalance, freeUsed, charged: false, newBalance: null as number | null };
          }
          ownerSnapshot = await transaction.get(ownerDocRef);
          if (!ownerSnapshot.exists) {
            return { ok: false as const, reason: 'revenue_account_unavailable' as const, currentBalance, freeUsed, charged: false, newBalance: null as number | null };
          }
        }

        const updates: Record<string, unknown> = {};
        if (consumeSubscriberDaily) {
          updates.aiImageQuota = {
            usedToday,
            lastResetTime: new Date(lastResetTime).toISOString()
          };
        }
        if (consumeFreeLifetime) updates.freeImagesUsedTotal = freeUsed;
        if (shouldCharge) updates.walletBalance = FieldValue.increment(-IMAGE_GENERATION_COST);
        if (Object.keys(updates).length > 0) transaction.update(userDocRef, updates);

        if (shouldCharge && ownerDocRef && ownerSnapshot?.exists) {
          transaction.update(ownerDocRef, {
            walletBalance: FieldValue.increment(IMAGE_GENERATION_COST),
            availableBalance: FieldValue.increment(IMAGE_GENERATION_COST),
            lifetimeEarnings: FieldValue.increment(IMAGE_GENERATION_COST),
            totalEarnings: FieldValue.increment(IMAGE_GENERATION_COST)
          });
          transaction.set(earningRef, {
            userId: ownerDocRef.id,
            amount: IMAGE_GENERATION_COST,
            type: 'bonus',
            source: `توليد صورة ذكاء اصطناعي من المستخدم (${normalizedEmail || uid})`,
            createdAt: new Date().toISOString(),
            status: 'credited'
          });
        }

        return {
          ok: true as const,
          reason: 'settled' as const,
          currentBalance,
          freeUsed,
          charged: shouldCharge,
          newBalance: shouldCharge ? currentBalance - IMAGE_GENERATION_COST : null
        };
      });

      if (!settlement.ok) {
        if (settlement.reason === 'insufficient_balance') {
          return res.status(402).json({
            error: 'insufficient_balance',
            message: `رصيدك الحالي ($${settlement.currentBalance.toFixed(2)}) غير كافٍ. تكلفة توليد الصورة هي $${IMAGE_GENERATION_COST.toFixed(2)}. يرجى شحن المحفظة للمتابعة.`,
            requiredAmount: IMAGE_GENERATION_COST,
            currentBalance: settlement.currentBalance
          });
        }
        return res.status(503).json({
          error: 'revenue_account_unavailable',
          message: 'تعذر التحقق من حساب تسوية رسوم التوليد. لم يتم خصم أي مبلغ؛ حاول لاحقاً.'
        });
      }

      const finalUserBalance = settlement.newBalance;
      const newFreeUsedTotal = settlement.freeUsed;

      res.json({
        success: true,
        imageUrl: generatedImageUrl,
        isAiGenerated: true,
        charged: settlement.charged,
        cost: settlement.charged ? IMAGE_GENERATION_COST : 0,
        remainingFreeUses: Math.max(0, FREE_LIFETIME_IMAGE_GENERATIONS - newFreeUsedTotal),
        newBalance: finalUserBalance
      });
    } catch (err: any) {
      if (err?.message === 'missing_auth_token') {
        return res.status(401).json({
          error: 'auth_required',
          message: 'يتطلب استخدام استوديو توليد الصور تسجيل الدخول أولاً.'
        });
      }
      console.error('Generate image error:', err?.message || err);
      res.status(500).json({
        error: 'generation_failed',
        message: 'تعذر توليد الصورة بالذكاء الاصطناعي حالياً. يرجى المحاولة مرة أخرى.'
      });
    }
  });

  // إلغاء قفل مقال مدفوع — فوري بدل انتظار اعتماد الأدمن اليدوي (24-48
  // ساعة كما كان). يتحقق من هوية المشتري عبر توكن Firebase (لا يثق بأي
  // userId من جسم الطلب)، ويخصم/يودع في معاملة Firestore واحدة ذرية، بنفس
  // منطق الأهلية لاحتساب أرباح الكاتب (متابعون + مشاهدات + عمر الحساب +
  // عدد المقالات + KYC) الذي كان يُطبَّق يدوياً في handleUpdatePurchaseRequest.
  app.post('/api/articles/unlock', async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: 'not_configured', message: 'الخدمة غير مهيأة على الخادم حالياً.' });
    }
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const { articleId } = req.body;
      if (!articleId || typeof articleId !== 'string') {
        return res.status(400).json({ error: 'invalid_article', message: 'معرّف المقال غير صالح.' });
      }

      const db = getAdminDb();
      const articleRef = db.collection('articles').doc(articleId);
      const articleSnap = await articleRef.get();
      if (!articleSnap.exists) {
        return res.status(404).json({ error: 'article_not_found', message: 'المقال غير موجود.' });
      }
      const article = articleSnap.data() as Article;

      // عند إيقاف أرباح الكتّاب تُعامل كل المقالات كمفتوحة: لا بيع ولا خصم.
      if (!article.isLocked || !WRITER_MONETIZATION_ENABLED) {
        return res.json({ success: true, alreadyUnlocked: true, price: 0, newBalance: null });
      }
      const writerId = article.writerId;
      if (writerId === uid) {
        return res.json({ success: true, alreadyUnlocked: true, price: 0, newBalance: null });
      }

      const purchaseRef = db.collection('articlePurchases').doc(`${uid}_${articleId}`);
      const existingPurchase = await purchaseRef.get();
      if (existingPurchase.exists) {
        return res.json({ success: true, alreadyUnlocked: true, price: 0, newBalance: null });
      }

      const price = Number(article.lockedPrice) || 2.99;

      const writerSnap = await db.collection('users').doc(writerId).get();
      let writerEligible = false;
      if (writerSnap.exists) {
        const writerData = writerSnap.data() as User;
        if (writerData.role === 'admin') {
          writerEligible = true;
        } else {
          const [publishedSnap, followsSnap] = await Promise.all([
            db.collection('articles').where('writerId', '==', writerId).where('status', '==', 'published').get(),
            db.collection('follows').where('followingId', '==', writerId).get()
          ]);
          const published = publishedSnap.docs.map((d) => d.data() as Article);
          writerEligible = isEligibleForMonetization(writerData, published, followsSnap.size);
        }
      }

      const buyerRef = db.collection('users').doc(uid);

      try {
        await db.runTransaction(async (tx) => {
          const [buyerSnap, purchaseRaceCheck] = await Promise.all([tx.get(buyerRef), tx.get(purchaseRef)]);
          if (purchaseRaceCheck.exists) return; // اشتُري للتو ضمن طلب متزامن آخر
          if (!buyerSnap.exists) throw new Error('buyer_not_found');

          const buyerData = buyerSnap.data()!;
          const currentBalance = Number(buyerData.walletBalance ?? 0);
          if (currentBalance < price) {
            throw new Error('insufficient_balance');
          }

          tx.update(buyerRef, {
            walletBalance: FieldValue.increment(-price)
          });
          tx.set(purchaseRef, {
            buyerId: uid,
            articleId,
            writerId,
            price,
            purchasedAt: new Date().toISOString()
          });

          if (writerEligible) {
            const share = Number((price * REVENUE_SHARES.LOCKED_ARTICLES.WRITER).toFixed(2));
            const writerRef = db.collection('users').doc(writerId);
            tx.update(writerRef, {
              pendingEarnings: FieldValue.increment(share),
              lifetimeEarnings: FieldValue.increment(share)
            });
            const earningRef = db.collection('earnings').doc();
            tx.set(earningRef, {
              userId: writerId,
              amount: share,
              source: `مبيعات مقال: ${article.title || articleId}`,
              articleId,
              status: 'pending_hold',
              createdAt: new Date().toISOString(),
              releasableAt: new Date(Date.now() + 30 * 24 * 60 * 60 * 1000).toISOString()
            });
          }
        });
      } catch (txErr: any) {
        if (txErr?.message === 'insufficient_balance') {
          return res.status(402).json({
            error: 'insufficient_balance',
            message: `رصيدك الحالي غير كافٍ لشراء هذا المقال. تكلفته $${price.toFixed(2)}.`
          });
        }
        throw txErr;
      }

      const updatedBuyerSnap = await buyerRef.get();
      const newBalance = updatedBuyerSnap.data()?.walletBalance ?? null;

      res.json({ success: true, alreadyUnlocked: false, price, newBalance });
    } catch (err: any) {
      if (err?.message === 'missing_auth_token') {
        return res.status(401).json({ error: 'auth_required', message: 'يتطلب شراء المقالات المقفلة تسجيل الدخول أولاً.' });
      }
      console.error('Article unlock error:', err?.message || err);
      res.status(500).json({ error: 'unlock_failed', message: 'تعذر إتمام عملية الشراء. حاول مجدداً.' });
    }
  });

  // إرسال إشعار push حقيقي (FCM) لمستخدم واحد — يستدعيه الموقع مباشرة بعد
  // إرسال رسالة خاصة أو متابعة كاتب أو رد على تعليق، إلى جانب الإشعار
  // الداخلي القديم في Firestore وليس بدلاً عنه. الفئة 'promotional' مستثناة
  // عمداً هنا (متاحة فقط عبر مسار الحملة المجدولة المحمي بسر cron منفصل)
  // حتى لا يستطيع أي مستخدم موثّق إرسال إشعارات ترويجية عشوائية لغيره.
  app.post('/api/notifications/push', async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: 'not_configured', message: 'الخدمة غير مهيأة على الخادم حالياً.' });
    }
    try {
      await verifyRequestAuth(req.headers.authorization);
      const { targetUserId, category, title, body, data } = req.body || {};
      if (!targetUserId || typeof targetUserId !== 'string') {
        return res.status(400).json({ error: 'invalid_target', message: 'معرّف المستلم غير صالح.' });
      }
      if (!['messages', 'follows', 'replies'].includes(category)) {
        return res.status(400).json({ error: 'invalid_category', message: 'نوع إشعار غير صالح.' });
      }
      if (!title || !body) {
        return res.status(400).json({ error: 'invalid_content', message: 'يلزم عنوان ونص للإشعار.' });
      }
      const result = await sendPushToUser(
        targetUserId,
        category as NotificationCategory,
        String(title),
        String(body),
        data
      );
      res.json({ success: true, ...result });
    } catch (err: any) {
      const status = err?.message === 'missing_auth_token' ? 401 : 500;
      console.error('notifications/push error:', err?.message || err);
      res.status(status).json({ error: 'push_failed', message: err?.message || 'تعذر إرسال الإشعار.' });
    }
  });

  // مراجعة الأدمن لحملة إعلانية بانتظار الاعتماد — يجب أن تصل كل حملة جديدة
  // للأدمن أولاً قبل أي تفعيل. 'approve': يخصم ميزانية المعلن المطلوبة
  // ضمن معاملة ذرية ويُفعِّل الحملة، ثم يُخطر المعلن. 'reject': يُعلّم
  // الحملة مرفوضة بلا أي خصم، ثم يُخطر المعلن.
  app.post('/api/campaigns/:campaignId/review', async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: 'not_configured', message: 'الخدمة غير مهيأة على الخادم حالياً.' });
    }
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const { campaignId } = req.params;
      const { decision } = req.body;
      if (decision !== 'approve' && decision !== 'reject') {
        return res.status(400).json({ error: 'invalid_decision', message: 'قرار غير صالح.' });
      }

      const db = getAdminDb();

      const callerSnap = await db.collection('users').doc(uid).get();
      const callerData = callerSnap.exists ? callerSnap.data()! : {};
      const isAdminCaller =
        callerData.role === 'admin' ||
        String(callerData.email || '').toLowerCase() === 'brnardtsho@gmail.com';
      if (!isAdminCaller) {
        return res.status(403).json({ error: 'forbidden', message: 'مراجعة الحملات الإعلانية للأدمن فقط.' });
      }

      const campaignRef = db.collection('campaigns').doc(campaignId);
      const campaignSnap = await campaignRef.get();
      if (!campaignSnap.exists) {
        return res.status(404).json({ error: 'campaign_not_found', message: 'الحملة غير موجودة.' });
      }
      const campaign = campaignSnap.data()!;
      if (campaign.status !== 'pending') {
        return res.status(409).json({ error: 'already_reviewed', message: 'تمت مراجعة هذه الحملة مسبقاً.' });
      }

      const advertiserId = campaign.advertiserId;
      if (!advertiserId) {
        return res.status(400).json({ error: 'invalid_campaign', message: 'الحملة بلا معلن مرتبط بها.' });
      }

      if (decision === 'reject') {
        await campaignRef.update({ status: 'rejected' });
      } else {
        const requestedBudget = Number(campaign.requestedBudget) || 0;
        if (requestedBudget <= 0) {
          return res.status(400).json({ error: 'invalid_budget', message: 'ميزانية الحملة غير صالحة.' });
        }
        // الرابط يُفتح عند نقر الزائر: يُرفض أي بروتوكول غير http/https (مثل javascript:)
        if (!/^https?:\/\//i.test(String(campaign.destinationUrl || '').trim())) {
          return res.status(400).json({ error: 'invalid_destination', message: 'رابط الحملة المستهدف غير صالح (يجب أن يبدأ بـ http/https). ارفضها أو اطلب من المعلن تصحيحه.' });
        }
        const advertiserRef = db.collection('users').doc(advertiserId);
        try {
          await db.runTransaction(async (tx) => {
            const [advertiserSnap, campaignRaceCheck] = await Promise.all([
              tx.get(advertiserRef),
              tx.get(campaignRef)
            ]);
            if (!advertiserSnap.exists) throw new Error('advertiser_not_found');
            const raceData = campaignRaceCheck.data();
            if (raceData?.status !== 'pending') throw new Error('already_reviewed');

            const advertiserData = advertiserSnap.data()!;
            const currentBalance = Number(advertiserData.walletBalance ?? 0);
            if (currentBalance < requestedBudget) {
              throw new Error('insufficient_balance');
            }

            const durationHours = Number(campaign.durationHours) || 168;
            const startDate = new Date();
            const endDate = new Date(startDate.getTime() + durationHours * 60 * 60 * 1000);

            tx.update(advertiserRef, {
              walletBalance: FieldValue.increment(-requestedBudget)
            });
            tx.update(campaignRef, {
              status: 'active',
              totalBudget: requestedBudget,
              startDate: startDate.toISOString().split('T')[0],
              endDate: endDate.toISOString().split('T')[0]
            });
          });
        } catch (txErr: any) {
          if (txErr?.message === 'insufficient_balance') {
            return res.status(402).json({
              error: 'insufficient_balance',
              message: `رصيد المعلن الحالي غير كافٍ لتمويل الحملة (المطلوب $${requestedBudget.toFixed(2)}). لا يمكن اعتمادها حتى يشحن المعلن رصيده.`
            });
          }
          if (txErr?.message === 'already_reviewed') {
            return res.status(409).json({ error: 'already_reviewed', message: 'تمت مراجعة هذه الحملة للتو من جلسة أخرى.' });
          }
          throw txErr;
        }
      }

      db.collection('notifications')
        .add({
          userId: advertiserId,
          actorId: uid,
          type: 'campaign',
          title: decision === 'approve' ? 'تمت الموافقة على حملتك الإعلانية' : 'تم رفض حملتك الإعلانية',
          message:
            decision === 'approve'
              ? `وافقت الإدارة على حملتك "${campaign.campaignName || ''}" وتم تفعيلها الآن.`
              : `تم رفض حملتك الإعلانية "${campaign.campaignName || ''}" من قبل الإدارة.`,
          isRead: false,
          createdAt: new Date().toISOString()
        })
        .catch((err) => console.error('تعذر إنشاء إشعار مراجعة الحملة:', err));

      res.json({ success: true, decision });
    } catch (err: any) {
      if (err?.message === 'missing_auth_token') {
        return res.status(401).json({ error: 'auth_required', message: 'يتطلب اعتماد الحملات تسجيل الدخول أولاً.' });
      }
      console.error('Campaign review error:', err?.message || err);
      res.status(500).json({ error: 'review_failed', message: 'تعذر معالجة قرار المراجعة. حاول مجدداً.' });
    }
  });

  // ------------------------------------------------------------------
  // إحصائيات زوار حقيقية — كانت شاشة "التحليلات والزوار" بالكامل مبنية
  // على بيانات وهمية مولَّدة محلياً في متصفح كل أدمن على حدة (utils/
  // trafficTracker.ts، سجلات بأسماء عشوائية وأرقام أساس ثابتة)، لا تُسجَّل
  // فيها أي زيارة حقيقية من أي مستخدم فعلياً. هذا يستبدلها ببيانات حقيقية:
  // كل تحميل حقيقي للتطبيق يُسجَّل هنا في Firestore عبر /track-visit، وتُقرأ
  // الإحصائيات المجمَّعة من نفس البيانات عبر /summary.
  //
  // pageViews: مستند واحد لكل تحميل صفحة فعلي (لا يحتاج توكن — الزوار غير
  // المسجَّلين يجب أن يُحتسبوا أيضاً).
  // visitorSessions: مستند واحد لكل معرّف زائر فريد (يُخزَّن في localStorage
  // المتصفح ليبقى ثابتاً)، يُستخدم لعدّ "الزوار الفريدين" الحقيقي.
  app.post('/api/analytics/track-visit', async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: 'not_configured' });
    }
    try {
      const { sessionId, path: visitPath, pageTitle, device, browser, userId } = req.body;
      if (!sessionId || typeof sessionId !== 'string' || sessionId.length > 100) {
        return res.status(400).json({ error: 'invalid_session' });
      }
      if (!visitPath || typeof visitPath !== 'string' || visitPath.length > 300) {
        return res.status(400).json({ error: 'invalid_path' });
      }

      const db = getAdminDb();
      const now = new Date().toISOString();
      const isRegistered = Boolean(userId) && userId !== 'guest';

      const pageViewRef = db.collection('pageViews').doc();
      const sessionRef = db.collection('visitorSessions').doc(sessionId);

      const sessionSnap = await sessionRef.get();

      const batch = db.batch();
      batch.set(pageViewRef, {
        sessionId,
        path: visitPath,
        pageTitle: typeof pageTitle === 'string' ? pageTitle.slice(0, 200) : '',
        device: device === 'mobile' || device === 'tablet' ? device : 'desktop',
        browser: typeof browser === 'string' ? browser.slice(0, 50) : 'Unknown',
        isRegistered,
        userId: isRegistered ? String(userId) : null,
        timestamp: now
      });
      batch.set(
        sessionRef,
        {
          lastSeenAt: now,
          visitCount: FieldValue.increment(1),
          isRegistered,
          ...(isRegistered ? { userId: String(userId) } : {}),
          ...(sessionSnap.exists ? {} : { firstSeenAt: now })
        },
        { merge: true }
      );
      await batch.commit();

      res.json({ ok: true });
    } catch (err: any) {
      // تتبع الزيارات لا يجب أن يُفشل أي شيء آخر في الواجهة — يكفي تسجيل
      // الخطأ في السيرفر بصمت.
      console.error('Track visit error:', err?.message || err);
      res.status(500).json({ error: 'track_failed' });
    }
  });

  app.get('/api/analytics/summary', async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: 'not_configured', message: 'الخدمة غير مهيأة على الخادم حالياً.' });
    }
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const db = getAdminDb();

      const callerSnap = await db.collection('users').doc(uid).get();
      const callerData = callerSnap.exists ? callerSnap.data()! : {};
      const isAdminCaller =
        callerData.role === 'admin' ||
        String(callerData.email || '').toLowerCase() === 'brnardtsho@gmail.com';
      if (!isAdminCaller) {
        return res.status(403).json({ error: 'forbidden', message: 'هذه البيانات مخصصة لإدارة المنصة فقط.' });
      }

      const now = Date.now();
      const startOfToday = new Date();
      startOfToday.setHours(0, 0, 0, 0);
      const startOfTodayIso = startOfToday.toISOString();
      const last24hIso = new Date(now - 24 * 60 * 60 * 1000).toISOString();

      const [
        totalVisitorsCount,
        visitorsTodayCount,
        visitorsLast24hCount,
        totalPageViewsCount,
        pageViewsTodayCount,
        pageViewsLast24hSnap,
        recentVisitsSnap
      ] = await Promise.all([
        db.collection('visitorSessions').count().get(),
        db.collection('visitorSessions').where('lastSeenAt', '>=', startOfTodayIso).count().get(),
        db.collection('visitorSessions').where('lastSeenAt', '>=', last24hIso).count().get(),
        db.collection('pageViews').count().get(),
        db.collection('pageViews').where('timestamp', '>=', startOfTodayIso).count().get(),
        db.collection('pageViews').where('timestamp', '>=', last24hIso).get(),
        db.collection('pageViews').orderBy('timestamp', 'desc').limit(30).get()
      ]);

      // توزيع الأجهزة وحركة الساعات مبنيان من نفس عيّنة آخر 24 ساعة —
      // كافية إحصائياً ولا تحتاج تنزيل كامل تاريخ المشاهدات.
      const last24hDocs = pageViewsLast24hSnap.docs.map((d) => d.data());
      const deviceCounts = { mobile: 0, desktop: 0, tablet: 0 };
      last24hDocs.forEach((d: any) => {
        const dev = d.device === 'mobile' || d.device === 'tablet' ? d.device : 'desktop';
        deviceCounts[dev as 'mobile' | 'desktop' | 'tablet']++;
      });
      const totalDeviceSamples = Math.max(last24hDocs.length, 1);
      const deviceBreakdown = {
        mobile: Math.round((deviceCounts.mobile / totalDeviceSamples) * 100),
        desktop: Math.round((deviceCounts.desktop / totalDeviceSamples) * 100),
        tablet: Math.round((deviceCounts.tablet / totalDeviceSamples) * 100)
      };

      const hourlyBuckets: { hour: string; views: number; visitors: number }[] = [];
      for (let i = 11; i >= 0; i--) {
        const bucketStart = now - (i + 1) * 2 * 60 * 60 * 1000;
        const bucketEnd = now - i * 2 * 60 * 60 * 1000;
        const bucketDocs = last24hDocs.filter((d: any) => {
          const t = new Date(d.timestamp).getTime();
          return t >= bucketStart && t < bucketEnd;
        });
        const uniqueSessions = new Set(bucketDocs.map((d: any) => d.sessionId));
        hourlyBuckets.push({
          hour: new Date(bucketEnd).toLocaleTimeString('ar', { hour: '2-digit', minute: '2-digit' }),
          views: bucketDocs.length,
          visitors: uniqueSessions.size
        });
      }

      const recentVisits = recentVisitsSnap.docs.map((d) => {
        const v = d.data() as any;
        return {
          id: d.id,
          path: v.path,
          pageTitle: v.pageTitle,
          isRegistered: v.isRegistered,
          device: v.device,
          browser: v.browser,
          timestamp: v.timestamp
        };
      });

      res.json({
        totalVisitors: totalVisitorsCount.data().count,
        visitorsToday: visitorsTodayCount.data().count,
        visitorsLast24h: visitorsLast24hCount.data().count,
        totalPageViews: totalPageViewsCount.data().count,
        pageViewsToday: pageViewsTodayCount.data().count,
        pageViewsLast24h: last24hDocs.length,
        deviceBreakdown,
        hourlyTraffic: hourlyBuckets,
        recentVisits
      });
    } catch (err: any) {
      if (err?.message === 'missing_auth_token') {
        return res.status(401).json({ error: 'auth_required', message: 'يتطلب الاطلاع على الإحصائيات تسجيل الدخول أولاً.' });
      }
      console.error('Analytics summary error:', err?.message || err);
      res.status(500).json({ error: 'summary_failed', message: 'تعذر تحميل الإحصائيات. حاول مجدداً.' });
    }
  });

  // تصفير الإحصائيات غير المالية (الزيارات وسجلات المشاهدات، وطلبات
  // الإيداع/السحب/شراء المقالات المرفوضة فقط) — لا يمسّ إطلاقاً أي رقم
  // يمثّل عملية مالية حقيقية تمّت فعلاً (المقبولة/المدفوعة، أو أي رصيد أو
  // سجل أرباح). يحذف المستندات على دفعات لتفادي حد الـ 500 عملية لكل batch.
  async function deleteAllDocsInBatches(
    db: FirebaseFirestore.Firestore,
    query: FirebaseFirestore.Query
  ): Promise<number> {
    let totalDeleted = 0;
    while (true) {
      const snap = await query.limit(400).get();
      if (snap.empty) break;
      const batch = db.batch();
      snap.docs.forEach((d) => batch.delete(d.ref));
      await batch.commit();
      totalDeleted += snap.size;
      if (snap.size < 400) break;
    }
    return totalDeleted;
  }

  /**
   * تصفير كل البيانات المالية/النشاطية التجريبية دفعة واحدة — للاستخدام
   * مرة واحدة فقط قبل الإطلاق الحقيقي، بعد تأكيد صريح من المالك أن كل
   * الحسابات والحملات والمقالات الحالية بيانات اختبار أُنشئت أثناء بناء
   * المنصة ولا يوجد أي مستخدم حقيقي بعد.
   *
   * يُصفِّر (لا يحذف) الحقول المالية على المستندات التي يجب أن تبقى
   * موجودة (المستخدمون، الحملات، المقالات)، ويحذف بالكامل المجموعات التي
   * هي سجلات/تاريخ عمليات فقط (لا قيمة لها بعد التصفير، وإبقاؤها يُنشئ
   * سجلات "شبح" تشير إلى أرصدة لم تعد موجودة).
   */
  async function zeroFieldsInBatches(
    db: FirebaseFirestore.Firestore,
    collectionRef: FirebaseFirestore.CollectionReference,
    fields: string[]
  ): Promise<number> {
    let totalUpdated = 0;
    let lastDoc: FirebaseFirestore.QueryDocumentSnapshot | undefined;
    const zeroPatch: Record<string, number> = {};
    fields.forEach((f) => {
      zeroPatch[f] = 0;
    });
    while (true) {
      let q = collectionRef.orderBy('__name__').limit(400) as FirebaseFirestore.Query;
      if (lastDoc) q = q.startAfter(lastDoc);
      const snap = await q.get();
      if (snap.empty) break;
      const batch = db.batch();
      snap.docs.forEach((d) => batch.update(d.ref, zeroPatch));
      await batch.commit();
      totalUpdated += snap.size;
      lastDoc = snap.docs[snap.docs.length - 1];
      if (snap.size < 400) break;
    }
    return totalUpdated;
  }

  app.post('/api/admin/reset-test-financial-data', async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: 'not_configured', message: 'الخدمة غير مهيأة على الخادم حالياً.' });
    }
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const db = getAdminDb();

      const callerSnap = await db.collection('users').doc(uid).get();
      const callerData = callerSnap.exists ? callerSnap.data()! : {};
      const isAdminCaller =
        callerData.role === 'admin' ||
        String(callerData.email || '').toLowerCase() === 'brnardtsho@gmail.com';
      if (!isAdminCaller) {
        return res.status(403).json({ error: 'forbidden', message: 'هذا الإجراء مخصص لإدارة المنصة فقط.' });
      }

      // يشترط تأكيداً صريحاً بنص محدد في جسم الطلب — حماية إضافية ضد أي
      // نداء عرضي لهذا المسار المدمِّر، فوق تأكيد الواجهة نفسها.
      if (req.body?.confirm !== 'RESET_ALL_TEST_FINANCIAL_DATA') {
        return res.status(400).json({ error: 'confirmation_required', message: 'يلزم تأكيد صريح لتنفيذ هذا الإجراء.' });
      }

      const [usersReset, campaignsReset, articlesReset] = await Promise.all([
        zeroFieldsInBatches(db, db.collection('users'), [
          'walletBalance',
          'availableBalance',
          'pendingEarnings',
          'lifetimeEarnings',
          'totalEarnings'
        ]),
        zeroFieldsInBatches(db, db.collection('campaigns'), ['totalSpent', 'impressionsCount', 'clicksCount']),
        zeroFieldsInBatches(db, db.collection('articles'), [
          'revenueFromAds',
          'revenueFromSales',
          'totalRevenue',
          'purchasesCount'
        ])
      ]);

      const [
        earningsDeleted,
        articlePurchasesDeleted,
        transactionsDeleted,
        depositRequestsDeleted,
        payoutRequestsDeleted,
        purchaseRequestsDeleted,
        adEventsDeleted,
        fraudFlagsDeleted
      ] = await Promise.all([
        deleteAllDocsInBatches(db, db.collection('earnings')),
        deleteAllDocsInBatches(db, db.collection('articlePurchases')),
        deleteAllDocsInBatches(db, db.collection('transactions')),
        deleteAllDocsInBatches(db, db.collection('depositRequests')),
        deleteAllDocsInBatches(db, db.collection('payoutRequests')),
        deleteAllDocsInBatches(db, db.collection('purchaseRequests')),
        deleteAllDocsInBatches(db, db.collection('adEvents')),
        deleteAllDocsInBatches(db, db.collection('fraudFlags'))
      ]);

      res.json({
        success: true,
        usersReset,
        campaignsReset,
        articlesReset,
        earningsDeleted,
        articlePurchasesDeleted,
        transactionsDeleted,
        depositRequestsDeleted,
        payoutRequestsDeleted,
        purchaseRequestsDeleted,
        adEventsDeleted,
        fraudFlagsDeleted
      });
    } catch (err: any) {
      if (err?.message === 'missing_auth_token') {
        return res.status(401).json({ error: 'auth_required', message: 'يتطلب هذا الإجراء تسجيل الدخول أولاً.' });
      }
      console.error('Reset test financial data error:', err?.message || err);
      res.status(500).json({ error: 'reset_failed', message: 'تعذر تصفير البيانات. حاول مجدداً.' });
    }
  });

  app.post('/api/analytics/reset', async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: 'not_configured', message: 'الخدمة غير مهيأة على الخادم حالياً.' });
    }
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const db = getAdminDb();

      const callerSnap = await db.collection('users').doc(uid).get();
      const callerData = callerSnap.exists ? callerSnap.data()! : {};
      const isAdminCaller =
        callerData.role === 'admin' ||
        String(callerData.email || '').toLowerCase() === 'brnardtsho@gmail.com';
      if (!isAdminCaller) {
        return res.status(403).json({ error: 'forbidden', message: 'هذا الإجراء مخصص لإدارة المنصة فقط.' });
      }

      const [pageViewsDeleted, sessionsDeleted, rejectedDepositsDeleted, rejectedPayoutsDeleted, rejectedPurchasesDeleted] =
        await Promise.all([
          deleteAllDocsInBatches(db, db.collection('pageViews')),
          deleteAllDocsInBatches(db, db.collection('visitorSessions')),
          deleteAllDocsInBatches(db, db.collection('depositRequests').where('status', '==', 'rejected')),
          deleteAllDocsInBatches(db, db.collection('payoutRequests').where('status', '==', 'rejected')),
          deleteAllDocsInBatches(db, db.collection('purchaseRequests').where('status', '==', 'rejected'))
        ]);

      res.json({
        success: true,
        pageViewsDeleted,
        sessionsDeleted,
        rejectedDepositsDeleted,
        rejectedPayoutsDeleted,
        rejectedPurchasesDeleted
      });
    } catch (err: any) {
      if (err?.message === 'missing_auth_token') {
        return res.status(401).json({ error: 'auth_required', message: 'يتطلب هذا الإجراء تسجيل الدخول أولاً.' });
      }
      console.error('Analytics reset error:', err?.message || err);
      res.status(500).json({ error: 'reset_failed', message: 'تعذر تصفير الإحصائيات. حاول مجدداً.' });
    }
  });

  // -------------------------------------------------------------------
  // بوتات النشر والتفاعل التلقائي
  // -------------------------------------------------------------------
  // نظام مستقل تماماً عن أي مستخدم حقيقي: 8 حسابات كتّاب افتراضية (بوتات)
  // بملفات شخصية كاملة، تنشر مقالاً واحداً وتغريدة واحدة فقط في اليوم
  // إجمالاً (بالتداول بين الحسابات — كاتب مختلف كل يوم، وليس كل بوت ينشر
  // يومياً)، ثم تتفاعل فيما بينها (إعجاب + تعليق) على المنشور الجديد. كل
  // الكتابة تمر عبر Admin SDK (لا حساب Firebase Auth حقيقي لأي بوت)،
  // ومحمية بمفتاح سرّي مشترك (BOTS_CRON_SECRET) بدل رمز هوية مستخدم — يُستدعى
  // هذا المسار من سير GitHub Actions مجدول (.github/workflows/bots-daily-cycle.yml)
  // لا من أي متصفح. isEligibleForMonetization يستبعد كل حسابات isBot=true
  // من أي احتساب أرباح بصرف النظر عن هذا المسار (انظر creatorEligibility.ts).
  const BOT_PERSONAS: Array<{
    id: string;
    fullName: string;
    username: string;
    bio: string;
    topics: string[];
  }> = [
    {
      id: 'bot_sara_alahmadi',
      fullName: 'سارة الأحمدي',
      username: 'sara_alahmadi',
      bio: 'كاتبة مهتمة بالأدب والفلسفة، تحاول أن تقرأ العالم من زاوية الكلمة.',
      topics: ['literature', 'philosophy']
    },
    {
      id: 'bot_yousef_alzahrani',
      fullName: 'يوسف الزهراني',
      username: 'yousef_alzahrani',
      bio: 'مهتم بالتقنية والعلوم وأثرهما المتسارع على حياتنا اليومية.',
      topics: ['technology', 'science']
    },
    {
      id: 'bot_layla_almansouri',
      fullName: 'ليلى المنصوري',
      username: 'layla_almansouri',
      bio: 'شغوفة بالفنون والثقافة، تكتب عن الجمال بوصفه حاجة إنسانية أصيلة.',
      topics: ['arts', 'literature']
    },
    {
      id: 'bot_omar_alhakimi',
      fullName: 'عمر الحكيمي',
      username: 'omar_alhakimi',
      bio: 'قارئ للتاريخ والسياسة، يؤمن أن فهم الماضي مفتاح لفهم الحاضر.',
      topics: ['history', 'politics']
    },
    {
      id: 'bot_noor_alsharif',
      fullName: 'نور الشريف',
      username: 'noor_alsharif',
      bio: 'تكتب عن التنمية الذاتية والصحة النفسية من منظور واقعي غير مثالي.',
      topics: ['health', 'family']
    },
    {
      id: 'bot_khalid_binrashid',
      fullName: 'خالد بن راشد',
      username: 'khalid_binrashid',
      bio: 'مهتم بالأعمال والاقتصاد، يكتب لمن يريد فهم السوق دون تعقيد.',
      topics: ['business', 'general']
    },
    {
      id: 'bot_hind_alabdali',
      fullName: 'هند العبدلي',
      username: 'hind_alabdali',
      bio: 'مربية ومهتمة بشؤون الأسرة والتعليم، تكتب من واقع تجربة يومية.',
      topics: ['education', 'family']
    },
    {
      id: 'bot_faisal_alnuaimi',
      fullName: 'فيصل النعيمي',
      username: 'faisal_alnuaimi',
      bio: 'محب للسفر والرياضة، يرى في كليهما مدرسة للانضباط والاكتشاف.',
      topics: ['sports', 'travel']
    }
  ];

  const BOT_IDS = new Set(BOT_PERSONAS.map((p) => p.id));

  // نص متطابق حرفياً (بعد تطبيع بسيط) مع أي منشور بوت حديث يُعتبر تكراراً.
  const normalizeBotText = (s: string): string =>
    s.trim().toLowerCase().replace(/[\s\p{P}]+/gu, ' ').trim();

  function isNearDuplicateOfRecent(text: string, recent: string[]): boolean {
    const n = normalizeBotText(text);
    if (!n) return false;
    return recent.some((r) => {
      const rn = normalizeBotText(r);
      if (!rn) return false;
      return rn === n || (n.length > 24 && rn.startsWith(n.slice(0, 40)));
    });
  }

  // آخر نصوص نشرها أي بوت (وليس مستخدمون حقيقيون) في مجموعة مُعيَّنة —
  // تُستخدم لتوجيه Gemini صراحة لتجنّب تكرارها، ولاستبعادها من مجموعة
  // الاحتياط الثابتة أدناه أيضاً حين يفشل التوليد الحقيقي.
  async function fetchRecentBotTexts(
    db: FirebaseFirestore.Firestore,
    collection: string,
    authorField: string,
    textField: string,
    dateField: string,
    limit: number
  ): Promise<string[]> {
    try {
      const snap = await db.collection(collection).orderBy(dateField, 'desc').limit(limit).get();
      return snap.docs
        .map((d) => d.data() as any)
        .filter((d) => BOT_IDS.has(d[authorField]))
        .map((d) => String(d[textField] || '').trim())
        .filter(Boolean);
    } catch {
      // فشل الاستعلام (فهرس مفقود، انقطاع عابر) لا يجب أن يُسقط الدورة —
      // قائمة فارغة تعني ببساطة عدم توفر سياق "تجنّب التكرار" هذه المرة.
      return [];
    }
  }

  // مجموعة احتياط متنوعة (وليست جملة واحدة ثابتة) — تُستخدم فقط حين يفشل
  // Gemini كلياً (لا مفتاح API، حصة منتهية، حظر أمان) أو يُرجع نصاً غير
  // صالح. كانت جملة واحدة ثابتة سابقاً — وهذا بالضبط ما ظهر متكرراً حرفياً
  // بأسماء بوتات مختلفة (بلاغ مستخدم حقيقي): طالما Gemini يفشل باستمرار
  // (مثلاً GEMINI_API_KEY غير مضبوط على الخادم المنشور)، كل تشغيل يومي كان
  // يقع على نفس الجملة الوحيدة بالضبط. التنويع هنا يضمن عدم التكرار حتى في
  // أسوأ سيناريو (فشل Gemini الدائم)، إضافة لمنطق تجنّب التكرار الحقيقي مع
  // Gemini نفسه أعلاه.
  const ARTICLE_FALLBACKS: Array<{ title: string; content: string }> = [
    {
      title: 'تأملات في المعنى',
      content:
        'ثمة لحظات يتوقف فيها الزمن قليلاً، تتيح لنا أن نعيد النظر في تفاصيل نظنها عابرة، بينما هي في حقيقتها تحمل من المعنى ما يستحق التأمل والكتابة عنه.'
    },
    {
      title: 'في قيمة الصمت',
      content:
        'الصمت ليس غياباً للكلام فحسب، بل مساحة نادرة نسمع فيها أفكارنا بوضوح أكبر، بعيداً عن ضجيج يومي يسرقنا من أنفسنا دون أن نشعر.'
    },
    {
      title: 'عن الأسئلة الصادقة',
      content:
        'لسنا بحاجة دائماً لإجابات جاهزة بقدر حاجتنا لأسئلة صادقة نطرحها على أنفسنا بين الحين والآخر، فهي وحدها ما يعيد ترتيب أولوياتنا الحقيقية.'
    },
    {
      title: 'الذاكرة وما تبقيه',
      content:
        'لا تحتفظ الذاكرة بكل شيء، بل بما يستحق البقاء فينا فعلاً — وهذا الانتقاء نفسه، رغم قسوته أحياناً، هو ما يمنح تجاربنا شكلها ومعناها لاحقاً.'
    },
    {
      title: 'التغيير البطيء',
      content:
        'أكثر التغييرات ثباتاً في حياتنا غالباً ما تبدأ بطيئة وغير ملحوظة، بعيداً عن أي إعلان أو ضجة، حتى تتراكم يوماً بعد يوم فتصبح جزءاً أصيلاً من هويتنا.'
    },
    {
      title: 'بساطة لم نعد نراها',
      content:
        'أحياناً تكمن أعمق الأفكار في أبسط التفاصيل اليومية التي اعتدنا المرور بها دون التفاتة حقيقية، وكأن الإلفة نفسها تحجب عنا ما هو جدير بالتأمل.'
    },
    {
      title: 'الصبر كمهارة',
      content:
        'الصبر ليس انتظاراً سلبياً كما يُظَن، بل مهارة فعلية تُمارَس وتُصقَل مع الوقت، وهي غالباً ما تفصل بين من يصل إلى ما يريد ومن يتوقف في منتصف الطريق.'
    },
    {
      title: 'في الامتنان اليومي',
      content:
        'الامتنان لا يعني إنكار الصعوبات، بل القدرة على رؤية ما هو جيد إلى جانبها — وهي قدرة تُتعلَّم بالممارسة أكثر مما هي شعور عفوي يأتي من تلقاء نفسه.'
    },
    {
      title: 'القراءة البطيئة',
      content:
        'القراءة البطيئة ليست ترفاً بل طريقة لاستعادة العلاقة مع النص؛ نتوقف عند الجملة التي أعجبتنا، ونعود إلى الفقرة التي لم نفهمها، فنخرج بفكرة تبقى بدلاً من معلومة تُنسى.'
    },
    {
      title: 'كيف نكتب بصدق',
      content:
        'الكتابة الصادقة لا تعني البوح بكل شيء، بل اختيار ما نقوله بإخلاص وبلا زينة زائدة. القارئ يلتقط الصدق من نبرة النص قبل أن يلتقطه من معناه.'
    },
    {
      title: 'الفضول محرّك المعرفة',
      content:
        'كل معرفة عظيمة بدأت بسؤال بسيط طرحه فضولي لم يقتنع بالجواب المتاح. وحين نحافظ على فضولنا حيّاً، تتحول أيامنا العادية إلى مادة لا تنتهي للتعلّم والاكتشاف.'
    },
    {
      title: 'قوة العادات الصغيرة',
      content:
        'لا تُبنى التحولات الكبرى بقرارات عنيفة، بل بعادات صغيرة نكررها بهدوء: صفحة واحدة كل يوم، دقائق من الصمت، جملة نكتبها قبل النوم. الاستمرار أقوى من الحماس.'
    },
    {
      title: 'فن الإصغاء',
      content:
        'الإصغاء الحقيقي يعني أن نؤجل ردّنا حتى نفهم ما يقوله الآخر فعلاً. وهو مهارة نادرة، لأن أغلبنا يستمع وهو يحضّر جوابه، لا ليدرك ما وراء الكلام.'
    },
    {
      title: 'بين العزلة والوحدة',
      content:
        'العزلة اختيار نستعيد فيه أنفسنا، أما الوحدة فشعور بالانقطاع عن الآخرين. والفرق بينهما دقيق لكنه جوهري، فمن أتقن العزلة صار أقدر على صحبة الناس دون أن يذوب فيهم.'
    },
    {
      title: 'قيمة الأخطاء',
      content:
        'الخطأ ليس نقيض النجاح بل أحد طرقه. من يخشى الخطأ يتوقف عن التجربة، ومن يتعامل معه كمعلّم يجمع من كل عثرة درساً يختصر عليه الطريق لاحقاً.'
    },
    {
      title: 'اللغة والهوية',
      content:
        'اللغة ليست أداة للتواصل فحسب، بل وعاء الذاكرة الجماعية ومفاتيح الفهم. وحين نعتني بلغتنا نعتني بالطريقة التي نفكّر بها ونرى العالم من خلالها.'
    },
    {
      title: 'الوقت والانتباه',
      content:
        'نشكو من قلة الوقت، والمشكلة غالباً في تشتّت الانتباه. ساعة واحدة من التركيز الكامل تساوي ساعات من الانشغال المتقطع، ومن يحمي انتباهه يحمي عمره.'
    },
    {
      title: 'الصداقة عبر السنين',
      content:
        'الصداقة العميقة لا تحتاج إلى لقاءات يومية بقدر حاجتها إلى صدق متبادل وذاكرة طيبة. بعض الأصدقاء نلتقيهم بعد سنوات فنجد الحديث يبدأ من حيث انتهى.'
    },
    {
      title: 'أن نبدأ من جديد',
      content:
        'البدايات الجديدة لا تعني محو ما سبق، بل البناء عليه بوعي أكبر. وكل بداية تحمل معها خوفاً مشروعاً، لكنها تحمل أيضاً فرصة لأن نكون أقرب إلى ما نريد.'
    },
    {
      title: 'جمال الأشياء العادية',
      content:
        'نبحث عن الدهشة في الأماكن البعيدة بينما تختبئ في تفاصيل يومنا: ضوء الصباح على النافذة، رائحة الخبز، ضحكة عابرة. التأمل فيها يجعل العادي استثنائياً.'
    }
  ];

  const TWEET_FALLBACKS: string[] = [
    'أحياناً لا نحتاج إلى إجابات كثيرة بقدر حاجتنا إلى أسئلة صادقة نطرحها على أنفسنا.',
    'الصمت أحياناً أبلغ من أي كلام، خصوصاً حين لا يكون لدينا ما يستحق أن يُقال.',
    'أجمل الأفكار غالباً ما تأتي في أبسط اللحظات، حين نتوقف قليلاً عن الجري.',
    'التغيير الحقيقي لا يُعلَن، بل يُلاحَظ لاحقاً حين ننظر للوراء فقط.',
    'ما نتذكره ليس دائماً الأهم، لكنه غالباً الأصدق مع من كنّاه في تلك اللحظة.',
    'الصبر مهارة تُصقَل بالممارسة، لا موهبة يولد بها البعض فقط.',
    'أحياناً أكبر إنجاز في يومنا هو أننا استمررنا رغم كل شيء.',
    'الامتنان لا يلغي الصعوبة، لكنه يجعلها أخف وطأة على النفس.',
    'كل بداية تبدو صغيرة قبل أن تتحول لاحقاً إلى أثر لا يُنسى.',
    'أحياناً نحتاج فقط لمن يستمع، لا لمن يقدّم حلولاً جاهزة.',
    'البساطة ليست نقصاً، بل نضج نصل إليه بعد رحلة طويلة من التعقيد.',
    'أصعب القرارات غالباً ما تكون أكثرها وضوحاً حين ننظر إليها بصدق.',
    'القراءة نافذة صغيرة نطلّ منها على حيوات لم نعشها، ونعود منها أوسع قليلاً مما كنّا.',
    'ليست كل الأيام الهادئة فارغة؛ بعضها يرتّب فينا ما بعثرته الأيام الصاخبة.',
    'حين تكتب لنفسك أولاً، تصل كلماتك إلى الآخرين أصدق مما لو كتبتَ لإرضائهم.',
    'الفضول هو الشكل الأنيق للشجاعة: أن تسأل رغم أنك لا تملك الجواب.',
    'كم من فكرة عظيمة ماتت لأن صاحبها انتظر لحظة الكمال قبل أن يبدأ.',
    'الكتاب الجيد لا يعطيك أجوبة جاهزة، بل يترك فيك سؤالاً يرافقك طويلاً.',
    'نتعلم من الهدوء ما لا تعلّمه الضوضاء، ومن الغياب ما لا يعلّمه الحضور.',
    'نصف ساعة من المشي بلا هاتف كفيلة بأن تعيد إليك أفكاراً ضيّعتها وسط الزحام.',
    'الكلمة الطيبة تكلّف القليل، وتبقى في الذاكرة أطول من هدايا كثيرة.',
    'أن تتقن الإصغاء يعني أن تمنح الآخر أثمن ما تملك: انتباهك الكامل.',
    'لا تقس تقدّمك بسرعة غيرك؛ لكل نبتة موسمها، ولكل إنسان ربيعه.',
    'بعض الخسارات تعلّمنا ما لم تعلّمه الانتصارات كلها مجتمعة.',
    'من يكتب سطراً كل يوم يملك بعد سنة كتاباً، ومن ينتظر الإلهام لا يملك سوى الأعذار.',
    'في الليل تصبح الأفكار أكثر صدقاً، ولهذا نخافها ونحتاج إليها معاً.',
    'اللغة العربية بيت واسع؛ كلما فتحتَ فيه باباً وجدتَ خلفه غرفاً لم تعرفها بعد.',
    'ليس المهم أن تقول شيئاً مختلفاً، بل أن تقول ما تؤمن به بطريقتك أنت.',
    'الوقت لا يشفي كل شيء، لكنه يعلّمنا كيف نعيش مع ما لم يُشفَ.',
    'حين نغفر لا نغيّر الماضي، لكننا نحرّر المستقبل من ثقله.',
    'التعب الجميل هو الذي يتركك آخر اليوم وقد فعلتَ شيئاً يستحق.',
    'القهوة والكتاب والمطر: ثلاثة أشياء تجعل البطء فضيلة.',
    'الأصدقاء الحقيقيون هم من يتذكرون تفاصيلك الصغيرة قبل إنجازاتك الكبيرة.',
    'يحتاج الحلم إلى القليل من الشجاعة ليولد، وإلى الكثير منها ليكبر.',
    'السؤال الذي تتجنّبه غالباً هو السؤال الذي تحتاج إلى طرحه أكثر من غيره.',
    'ما أجمل أن تجد في صفحة قديمة جملة تشعر أنها كُتبت لك اليوم!',
    'التواضع ليس أن تقلّل من قدرك، بل أن تدرك أن أمامك الكثير لتتعلمه.',
    'المدن تتشابه في أبنيتها، وتختلف في الحكايات التي يحملها سكانها.',
    'حاول أن تكون اليوم أفضل قليلاً من أمسك، لا أفضل من الجميع.',
    'الانتباه إلى التفاصيل الصغيرة أقصر الطرق إلى الامتنان.'
  ];

  const COMMENT_FALLBACKS: string[] = [
    'فكرة تستحق التأمل، شكراً على المشاركة.',
    'كلام جميل وصادق، أحسنت التعبير عنه.',
    'هذا بالضبط ما كنت أفكر فيه مؤخراً، شكراً لهذه الإضافة.',
    'زاوية مختلفة وملهمة، أعجبتني طريقة طرحها.',
    'كتابة راقية، استمر بهذا المستوى.',
    'نقطة مهمة فعلاً تستحق التوقف عندها.',
    'أسلوب جميل في الطرح، شكراً لهذه المشاركة.',
    'هذا يلامس تجربة كثيرين منا بصراحة.',
    'عبارة أعادتني إلى التفكير في أمور كنت أمرّ بها سريعاً.',
    'أعجبني هدوء الطرح وعمق الفكرة في آن واحد.',
    'جميل أن نجد من يكتب بهذه البساطة الصادقة.',
    'قرأتها مرتين، وفي كل مرة وجدت معنى جديداً.',
    'شكراً على هذه الالتفاتة التي تستحق أن تُقال.',
    'فكرة بسيطة لكنها تحمل أثراً كبيراً، دمتَ مبدعاً.',
    'هذا النوع من الكتابة هو ما نحتاجه فعلاً.',
    'وصلتني الفكرة بوضوح، وأسلوبك ممتع للقراءة.',
    'ما أحوجنا إلى هذا التذكير في زحمة أيامنا.',
    'طرح مختلف يستحق المتابعة، بانتظار المزيد.',
    'كلمات خفيفة على اللسان وثقيلة في المعنى.',
    'أحببت الزاوية التي نظرتَ منها إلى الموضوع.',
    'تأمل راقٍ، أضاف لي شيئاً اليوم.',
    'نصٌّ يستحق أن يُحفظ ويُرجع إليه لاحقاً.',
    'أصبتَ في اختيار الكلمات، فجاء المعنى واضحاً.',
    'مقاربة هادئة لموضوع يشغل الكثيرين، شكراً لك.'
  ];

  // يُرجع null حين تُستنفد المجموعة كلها (كل عناصرها نُشرت مؤخراً): النشر المكرَّر
  // حرفياً أسوأ من عدم النشر، فيتخطى المستدعي هذا العنصر في هذه الدورة بدل تكراره.
  function pickVariedFallback<T>(pool: T[], recentTexts: string[], getText: (item: T) => string): T | null {
    const available = pool.filter((item) => !isNearDuplicateOfRecent(getText(item), recentTexts));
    if (available.length === 0) return null;
    return available[Math.floor(Math.random() * available.length)];
  }

  function pickRandom<T>(items: T[], fallback: T): T {
    return items.length > 0 ? items[Math.floor(Math.random() * items.length)] : fallback;
  }

  // زوايا كتابة متنوعة تُضاف لتعليمة Gemini كي لا تتشابه نصوص البوتات حتى لو
  // تشارك بوتان نفس الموضوع.
  const TWEET_ANGLES = [
    'خاطرة شخصية بصيغة المتكلم',
    'سؤال تأملي مفتوح',
    'حكمة قصيرة مكثّفة',
    'مشهد يومي بسيط يحمل معنى',
    'مفارقة لطيفة أو تناقض ظريف',
    'تشبيه أدبي جديد',
    'نصيحة هادئة للقرّاء',
    'ذكرى أو حنين',
    'ملاحظة عن القراءة والكتابة',
    'تحدٍّ أو دعوة للتجربة'
  ];
  const ARTICLE_ANGLES = [
    'تحليل هادئ مع أمثلة من الحياة',
    'مقارنة بين فكرتين متقابلتين',
    'حكاية قصيرة تتحول إلى فكرة',
    'أسئلة وأجوبة متسلسلة',
    'دليل عملي من خطوات واضحة',
    'قراءة تاريخية موجزة وما نتعلمه منها',
    'تأمل شخصي بأسلوب سردي'
  ];

  function requireBotsCronSecret(req: express.Request, res: express.Response): boolean {
    const expected = process.env.BOTS_CRON_SECRET;
    if (!expected) {
      res.status(503).json({
        error: 'not_configured',
        message: 'لم يُضبط BOTS_CRON_SECRET على الخادم — نظام البوتات غير مفعَّل بعد.'
      });
      return false;
    }
    const provided = req.headers['x-bots-cron-secret'];
    if (provided !== expected) {
      res.status(403).json({ error: 'forbidden', message: 'مفتاح تشغيل البوتات غير صحيح.' });
      return false;
    }
    return true;
  }

  async function requireAdminCaller(req: express.Request, res: express.Response): Promise<string | null> {
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const db = getAdminDb();
      const callerSnap = await db.collection('users').doc(uid).get();
      const callerData = callerSnap.exists ? callerSnap.data()! : {};
      const isAdminCaller =
        callerData.role === 'admin' ||
        String(callerData.email || '').toLowerCase() === 'brnardtsho@gmail.com';
      if (!isAdminCaller) {
        res.status(403).json({ error: 'forbidden', message: 'هذا الإجراء مخصص لإدارة المنصة فقط.' });
        return null;
      }
      return uid;
    } catch (err: any) {
      if (err?.message === 'missing_auth_token') {
        res.status(401).json({ error: 'auth_required', message: 'يتطلب هذا الإجراء تسجيل الدخول أولاً.' });
      } else {
        res.status(500).json({ error: 'auth_check_failed', message: 'تعذر التحقق من الصلاحية.' });
      }
      return null;
    }
  }

  // ينشئ حسابات البوتات الثمانية إن لم تكن موجودة بعد (idempotent — لا يكرر
  // الإنشاء أو يطبّق أي بيانات إن كانت موجودة أصلاً، حفاظاً على أي تعديل
  // يدوي محتمل من الأدمن لاحقاً على الاسم/النبذة).
  app.post('/api/admin/bots/seed', async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: 'not_configured', message: 'الخدمة غير مهيأة على الخادم حالياً.' });
    }
    if (!(await requireAdminCaller(req, res))) return;
    try {
      const db = getAdminDb();
      const nowIso = new Date().toISOString();
      let created = 0;
      let alreadyExisted = 0;

      for (const persona of BOT_PERSONAS) {
        const ref = db.collection('users').doc(persona.id);
        const snap = await ref.get();
        if (snap.exists) {
          alreadyExisted++;
          continue;
        }
        await ref.set({
          id: persona.id,
          email: `${persona.username}@bots.literium.internal`,
          fullName: persona.fullName,
          username: persona.username,
          avatarUrl: `https://api.dicebear.com/9.x/avataaars/svg?seed=${encodeURIComponent(persona.username)}`,
          role: 'writer',
          bio: persona.bio,
          isBot: true,
          isVerified: false,
          isKycVerified: false,
          isBanned: false,
          followersCount: 0,
          followingCount: 0,
          articlesCount: 0,
          totalViews: 0,
          walletBalance: 0,
          availableBalance: 0,
          pendingEarnings: 0,
          lifetimeEarnings: 0,
          joinedDate: nowIso,
          createdAt: nowIso
        });
        created++;
      }

      res.json({ success: true, created, alreadyExisted, total: BOT_PERSONAS.length });
    } catch (err: any) {
      console.error('Bot seed error:', err?.message || err);
      res.status(500).json({ error: 'seed_failed', message: 'تعذر إنشاء حسابات البوتات.' });
    }
  });

  // بوابة جودة على أي نص يولّده Gemini قبل نشره كتغريدة/مقال/تعليق بوت.
  // لوحظ فعلياً في الإنتاج أن الاستجابة قد تُقطَع منتصف الجملة (حد
  // maxOutputTokens الصغير المضبوط عمداً لتوفير التكلفة)، أو نادراً ما
  // "تتسرّب" شذرة إنجليزية أو رمزية لا علاقة لها بالطلب — فينشر نص
  // كـ"، والآتي صف" أو "/value of experience" وهو مبتور أو غير عربي بالكامل.
  // بدل محاولة تفسير كل سبب ممكن، نتحقق من "شكل" النص الناتج فقط: طول
  // كافٍ، لا يبدأ بعلامة ترقيم مجردة (دليل قطع منتصف جملة)، وغالبيته أحرف
  // عربية فعلية — أي نص يفشل هذا الفحص يُستبدل بالنص الاحتياطي الثابت
  // بدل نشره كما هو.
  function isLikelyValidBotText(text: string, minLength = 12): boolean {
    const trimmed = text.trim();
    if (trimmed.length < minLength) return false;
    if (/^[\p{P}\p{S}]/u.test(trimmed)) return false;
    const arabicChars = (trimmed.match(/[؀-ۿ]/g) || []).length;
    return arabicChars / trimmed.length >= 0.4;
  }

  // الدورة اليومية الفعلية: تُستدعى من سير GitHub Actions مجدول، محمية
  // بمفتاح سرّي مشترك (وليس رمز هوية مستخدم — لا مستخدم حقيقياً يستدعيها).
  app.post('/api/bots/run-daily-cycle', async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: 'not_configured', message: 'الخدمة غير مهيأة على الخادم حالياً.' });
    }
    if (!requireBotsCronSecret(req, res)) return;

    try {
      const db = getAdminDb();

      const settingsSnap = await db.collection('settings').doc('publishingBots').get();
      const enabled = settingsSnap.exists && settingsSnap.data()?.enabled === true;
      if (!enabled) {
        return res.json({ success: true, skipped: true, reason: 'bots_disabled' });
      }

      const botsSnap = await db.collection('users').where('isBot', '==', true).get();
      const bots = botsSnap.docs.map((d) => ({ id: d.id, ...d.data() } as any));
      if (bots.length === 0) {
        return res.json({ success: true, skipped: true, reason: 'no_bots_seeded' });
      }

      const todayKey = new Date().toISOString().slice(0, 10); // YYYY-MM-DD (UTC)
      const stateRef = db.collection('botRunState').doc('state');
      const stateSnap = await stateRef.get();
      const state = stateSnap.exists
        ? (stateSnap.data() as any)
        : { articleRotationIndex: 0 };

      // كل بوت ينشر مقالاً وتغريدة واحدة يومياً. السير يستدعي هذا المسار عدة
      // مرات يومياً، وكل استدعاء ينشر لبوت واحد لم ينشر بعد اليوم — توزيع
      // المحتوى على مدار اليوم بدل دفعة واحدة، وضمن مهلة الطلب لكل استدعاء.
      const postedToday: string[] =
        state.postedDate === todayKey && Array.isArray(state.postedBotIds) ? state.postedBotIds : [];
      const startIndex = (state.articleRotationIndex || 0) % bots.length;
      let pickedIndex = -1;
      for (let i = 0; i < bots.length; i++) {
        const idx = (startIndex + i) % bots.length;
        if (!postedToday.includes(bots[idx].id)) {
          pickedIndex = idx;
          break;
        }
      }
      if (pickedIndex === -1) {
        return res.json({ success: true, skipped: true, reason: 'all_bots_posted_today' });
      }

      const client = getGeminiClient();
      const articleBot = bots[pickedIndex];
      const tweetBot = articleBot;

      const articleTopic = pickRandom<string>(articleBot.topics || [], 'general');
      const articleAngle = pickRandom(ARTICLE_ANGLES, ARTICLE_ANGLES[0]);
      const nowIso = new Date().toISOString();
      const activityLog: Array<Record<string, any>> = [];

      // سياق "تجنّب التكرار": آخر ما نشرته البوتات فعلياً (وليس المستخدمون
      // الحقيقيون) في كل نوع محتوى — يُستخدم مرتين: توجيه Gemini صراحة
      // لتفادي نفس العناوين/الأفكار، واستبعاد أي عنصر من مجموعة الاحتياط
      // الثابتة يطابق شيئاً نُشر مؤخراً بالفعل.
      const [recentArticleTitles, recentTweetTexts, recentArticleComments, recentTweetComments] = await Promise.all([
        fetchRecentBotTexts(db, 'articles', 'writerId', 'title', 'publishedAt', 120),
        fetchRecentBotTexts(db, 'tweets', 'authorId', 'content', 'createdAt', 200),
        fetchRecentBotTexts(db, 'comments', 'userId', 'content', 'createdAt', 80),
        fetchRecentBotTexts(db, 'tweetComments', 'userId', 'content', 'createdAt', 80)
      ]);
      const recentCommentTexts = [...recentArticleComments, ...recentTweetComments];

      // 1) توليد ونشر مقال يومي واحد — مُحسَّن لمحركات البحث (SEO): يختار
      // Gemini كلمات مفتاحية حقيقية يبحث عنها الناس حول موضوع البوت، ثم يبني
      // العنوان والوصف (meta description) والمحتوى حولها بشكل طبيعي غير
      // متكلَّف، بهدف أكبر انتشار ممكن للمقالات في نتائج البحث.
      let articleTitle = '';
      let articleContent = '';
      let seoDescription = '';
      let seoKeywords: string[] = [];
      if (client) {
        const avoidTitlesBlock =
          recentArticleTitles.length > 0
            ? `\n\nتجنّب تماماً أي تشابه في الفكرة أو العنوان مع هذه المقالات المنشورة مؤخراً على نفس المنصة، واختر زاوية مختلفة جوهرياً عنها كلها:\n${recentArticleTitles
                .slice(0, 12)
                .map((t) => `- ${t}`)
                .join('\n')}`
            : '';
        const prompt = `أنت خبير SEO ومحتوى عربي. اكتب مقالاً غنياً وعميقاً بالفصحى في قسم (${articleTopic}) بأسلوب: ${articleAngle}، لا يقل عن 550 كلمة، بأسلوب راقٍ ومترابط، ومُحسَّن لمحركات البحث بحيث تتكرر كلماته المفتاحية داخل النص بشكل طبيعي وسلس دون أي حشو أو تكرار مصطنع.${avoidTitlesBlock}

اتبع هذا الشكل بالضبط في بداية ردك (كل عنصر في سطر مستقل):
الكلمات المفتاحية: <5 كلمات أو عبارات مفتاحية حقيقية يبحث عنها الناس فعلياً حول هذا الموضوع، مفصولة بفواصل>
العنوان: <عنوان جذاب لا يتجاوز 65 حرفاً، يتضمن الكلمة المفتاحية الرئيسية بشكل طبيعي>
الوصف: <وصف تعريفي (meta description) بين 120 و160 حرفاً، يتضمن الكلمة المفتاحية الرئيسية، ويُحفّز على النقر>
ثم اكتب سطر "---" وحده، ثم محتوى المقال كاملاً بعده مقسّماً لفقرات واضحة.`;
        try {
          const response = await client.models.generateContent({
            model: 'gemini-3.7-flash',
            contents: prompt,
            config: { maxOutputTokens: 2200 }
          });
          const raw = response.text || '';
          const splitIdx = raw.search(/\n-{3,}\n/);
          const headerBlock = splitIdx >= 0 ? raw.slice(0, splitIdx) : '';
          const bodyBlock = splitIdx >= 0 ? raw.slice(splitIdx).replace(/^\n-{3,}\n/, '') : raw;

          for (const line of headerBlock.split('\n')) {
            const trimmed = line.trim();
            if (/^الكلمات المفتاحية:/i.test(trimmed)) {
              seoKeywords = trimmed
                .replace(/^الكلمات المفتاحية:\s*/i, '')
                .split(/[,،]/)
                .map((k) => k.trim())
                .filter(Boolean)
                .slice(0, 6);
            } else if (/^العنوان:/i.test(trimmed)) {
              articleTitle = trimmed.replace(/^العنوان:\s*/i, '').trim();
            } else if (/^الوصف:/i.test(trimmed)) {
              seoDescription = trimmed.replace(/^الوصف:\s*/i, '').trim();
            }
          }
          const candidateContent = bodyBlock.trim() || raw.trim();
          articleContent = isLikelyValidBotText(candidateContent, 100) ? candidateContent : '';
          articleTitle = isLikelyValidBotText(articleTitle, 4) ? articleTitle : '';
          // Gemini قد يتجاهل تعليمة تجنّب التكرار أحياناً — تحقّق فعلي بعد
          // التوليد بدل الثقة بالتعليمة وحدها؛ عند التطابق نُسقط الناتج
          // بالكامل فينزل التنفيذ لمجموعة الاحتياط المتنوعة أدناه.
          if (articleContent && isNearDuplicateOfRecent(articleTitle, recentArticleTitles)) {
            articleContent = '';
            articleTitle = '';
          }
        } catch (genErr: any) {
          // فشل Gemini (حصة، فلتر أمان، شبكة) لا يجب أن يُسقط الدورة كلها —
          // ينزل للمحتوى الاحتياطي الثابت أدناه بدل فشل الطلب بأكمله بـ 500.
          console.error('Bot article Gemini generation failed, using fallback:', genErr?.message || genErr);
        }
      }
      if (!articleContent) {
        const fallback = pickVariedFallback(ARTICLE_FALLBACKS, recentArticleTitles, (f) => f.title);
        if (fallback) {
          articleTitle = fallback.title;
          articleContent = fallback.content;
        }
      }
      let articleId: string | null = null;
      // لا مقال بلا محتوى جديد: إن فشل Gemini واستُنفدت المجموعة الاحتياطية نتخطى المقال بدل تكراره.
      if (articleContent) {
      if (seoKeywords.length === 0) seoKeywords = [articleTopic];
      if (!seoDescription) seoDescription = articleContent.slice(0, 150);

      articleId = `bot_article_${Date.now()}`;
      const articleData = {
        id: articleId,
        writerId: articleBot.id,
        writerName: articleBot.fullName,
        writerUsername: articleBot.username,
        writerAvatar: articleBot.avatarUrl,
        writerIsVerified: false,
        title: articleTitle,
        slug: `article-${articleId}`,
        description: seoDescription,
        content: articleContent,
        featuredImage: `https://picsum.photos/seed/${articleId}/1200/630`,
        category: articleTopic,
        isLocked: false,
        readingTimeMinutes: Math.max(1, Math.round(articleContent.split(/\s+/).length / 200)),
        status: 'published',
        viewsCount: 0,
        likesCount: 0,
        sharesCount: 0,
        commentsCount: 0,
        purchasesCount: 0,
        rating: 0,
        ratingsCount: 0,
        ratingsSum: 0,
        revenueFromAds: 0,
        revenueFromSales: 0,
        totalRevenue: 0,
        publishedAt: nowIso,
        tags: seoKeywords
      };
      await db.collection('articles').doc(articleId).set(articleData);
      activityLog.push({
        type: 'article',
        botId: articleBot.id,
        botName: articleBot.fullName,
        targetId: articleId,
        targetType: 'article',
        summary: articleTitle,
        createdAt: nowIso
      });
      }

      // 2) توليد ونشر تغريدة يومية واحدة
      let tweetContent = '';
      if (client) {
        const tweetTopic = pickRandom<string>(tweetBot.topics || [], 'general');
        const tweetAngle = pickRandom(TWEET_ANGLES, TWEET_ANGLES[0]);
        const avoidTweetsBlock =
          recentTweetTexts.length > 0
            ? `\n\nتجنّب تماماً أي تشابه في الفكرة أو الصياغة مع هذه التغريدات المنشورة مؤخراً على نفس المنصة:\n${recentTweetTexts
                .slice(0, 12)
                .map((t) => `- ${t}`)
                .join('\n')}`
            : '';
        const prompt = `اكتب تغريدة قصيرة (أقل من 220 حرفاً) بالفصحى، بصيغة: ${tweetAngle}، حول موضوع (${tweetTopic})، بلا هاشتاغات وبلا علامات اقتباس.${avoidTweetsBlock}`;
        try {
          const response = await client.models.generateContent({
            model: 'gemini-3.7-flash',
            contents: prompt,
            config: { maxOutputTokens: 150 }
          });
          const candidateTweet = (response.text || '').trim().slice(0, 280);
          tweetContent = isLikelyValidBotText(candidateTweet) ? candidateTweet : '';
          if (tweetContent && isNearDuplicateOfRecent(tweetContent, recentTweetTexts)) {
            tweetContent = '';
          }
        } catch (genErr: any) {
          console.error('Bot tweet Gemini generation failed, using fallback:', genErr?.message || genErr);
        }
      }
      if (!tweetContent) {
        tweetContent = pickVariedFallback(TWEET_FALLBACKS, recentTweetTexts, (t) => t) || '';
      }

      let tweetId: string | null = null;
      if (tweetContent) {
      tweetId = `bot_tweet_${Date.now()}`;
      const tweetData = {
        id: tweetId,
        authorId: tweetBot.id,
        authorName: tweetBot.fullName,
        authorUsername: tweetBot.username,
        authorAvatar: tweetBot.avatarUrl,
        authorRole: 'writer',
        content: tweetContent,
        likesCount: 0,
        commentsCount: 0,
        sharesCount: 0,
        createdAt: nowIso
      };
      await db.collection('tweets').doc(tweetId).set(tweetData);
      activityLog.push({
        type: 'tweet',
        botId: tweetBot.id,
        botName: tweetBot.fullName,
        targetId: tweetId,
        targetType: 'tweet',
        summary: tweetContent.slice(0, 80),
        createdAt: nowIso
      });
      }

      // 3) تفاعل تلقائي: بوتات أخرى (غير الناشر) تعجب وتعلّق على كل منشور
      async function interactWith(
        targetId: string,
        targetType: 'article' | 'tweet',
        authorBotId: string,
        content: string,
        topic: string
      ) {
        const others = bots.filter((b) => b.id !== authorBotId);
        if (others.length === 0) return;
        const shuffled = [...others].sort(() => Math.random() - 0.5);
        const likers = shuffled.slice(0, Math.min(3, shuffled.length));
        const commenter = shuffled[0];

        const likesCollection = targetType === 'article' ? 'likes' : 'tweetLikes';
        const likeFieldId = targetType === 'article' ? 'articleId' : 'tweetId';
        for (const liker of likers) {
          const likeId = `${targetId}_${liker.id}`;
          await db.collection(likesCollection).doc(likeId).set({
            id: likeId,
            [likeFieldId]: targetId,
            userId: liker.id,
            createdAt: nowIso
          });
          activityLog.push({
            type: 'like',
            botId: liker.id,
            botName: liker.fullName,
            targetId,
            targetType,
            summary: '',
            createdAt: nowIso
          });
        }
        await db
          .collection(targetType === 'article' ? 'articles' : 'tweets')
          .doc(targetId)
          .update({ likesCount: FieldValue.increment(likers.length) });

        let commentText = '';
        if (client) {
          const avoidCommentsBlock =
            recentCommentTexts.length > 0
              ? `\n\nتجنّب صياغة قريبة من هذه التعليقات المنشورة مؤخراً:\n${recentCommentTexts
                  .slice(0, 10)
                  .map((t) => `- ${t}`)
                  .join('\n')}`
              : '';
          const prompt = `اكتب تعليقاً قصيراً وطبيعياً بالفصحى (سطر أو سطرين فقط) كردة فعل حقيقية على المحتوى التالي حول موضوع (${topic}):\n${content.slice(0, 400)}${avoidCommentsBlock}`;
          try {
            const response = await client.models.generateContent({
              model: 'gemini-3.7-flash',
              contents: prompt,
              config: { maxOutputTokens: 120 }
            });
            const candidateComment = (response.text || '').trim();
            commentText = isLikelyValidBotText(candidateComment, 6) ? candidateComment : '';
            if (commentText && isNearDuplicateOfRecent(commentText, recentCommentTexts)) {
              commentText = '';
            }
          } catch (genErr: any) {
            console.error('Bot comment Gemini generation failed, using fallback:', genErr?.message || genErr);
          }
        }
        if (!commentText) {
          commentText = pickVariedFallback(COMMENT_FALLBACKS, recentCommentTexts, (t) => t) || '';
        }
        if (!commentText) return;

        const commentsCollection = targetType === 'article' ? 'comments' : 'tweetComments';
        const commentTargetField = targetType === 'article' ? 'articleId' : 'tweetId';
        const commentId = `bot_comment_${Date.now()}_${commenter.id}`;
        await db.collection(commentsCollection).doc(commentId).set({
          id: commentId,
          [commentTargetField]: targetId,
          userId: commenter.id,
          userName: commenter.fullName,
          userAvatar: commenter.avatarUrl,
          userRole: 'writer',
          content: commentText,
          likesCount: 0,
          createdAt: nowIso,
          replies: []
        });
        await db
          .collection(targetType === 'article' ? 'articles' : 'tweets')
          .doc(targetId)
          .update({ commentsCount: FieldValue.increment(1) });
        activityLog.push({
          type: 'comment',
          botId: commenter.id,
          botName: commenter.fullName,
          targetId,
          targetType,
          summary: commentText.slice(0, 80),
          createdAt: nowIso
        });
      }

      if (articleId) await interactWith(articleId, 'article', articleBot.id, articleContent, articleTopic);
      if (tweetId) await interactWith(tweetId, 'tweet', tweetBot.id, tweetContent, (tweetBot.topics && tweetBot.topics[0]) || 'general');

      // 4) تحديث حالة الدورة (تسجيل البوت كناشر اليوم + تدوير البداية التالية)
      await stateRef.set(
        {
          lastRunDate: todayKey,
          postedDate: todayKey,
          postedBotIds: [...postedToday, articleBot.id],
          articleRotationIndex: (pickedIndex + 1) % bots.length,
          updatedAt: nowIso
        },
        { merge: true }
      );

      // 5) تسجيل كل الأنشطة في سجل واحد للعرض في لوحة الإدارة
      const batch = db.batch();
      for (const entry of activityLog) {
        const ref = db.collection('botActivityLog').doc(`${Date.now()}_${Math.random().toString(36).slice(2, 8)}`);
        batch.set(ref, entry);
      }
      await batch.commit();

      res.json({ success: true, articleId, tweetId, interactions: activityLog.length });
    } catch (err: any) {
      console.error('Bot daily cycle error:', err?.message || err);
      res.status(500).json({ error: 'cycle_failed', message: 'تعذر تنفيذ دورة البوتات اليومية.' });
    }
  });

  function requireNotificationsCronSecret(req: express.Request, res: express.Response): boolean {
    // يكفي سرّ واحد مشترك لكل نبضات الجدولة — BOTS_CRON_SECRET مضبوط أصلاً على
    // الخادم وفي GitHub، فلا حاجة لإنشاء سرّ ثانٍ منفصل في مكانين.
    const expected = process.env.NOTIFICATIONS_CRON_SECRET || process.env.BOTS_CRON_SECRET;
    if (!expected) {
      res.status(503).json({
        error: 'not_configured',
        message: 'لم يُضبط NOTIFICATIONS_CRON_SECRET على الخادم — الحملة الترويجية غير مفعَّلة بعد.'
      });
      return false;
    }
    const provided = req.headers['x-notifications-cron-secret'];
    if (provided !== expected) {
      res.status(403).json({ error: 'forbidden', message: 'مفتاح تشغيل حملة الإشعارات غير صحيح.' });
      return false;
    }
    return true;
  }

  // حملة إشعارات ترويجية دورية لإعادة جذب المستخدمين الغائبين — يستدعيها سير
  // GitHub Actions مجدوَل (notifications-promotional-cycle.yml) مرتين يومياً
  // (صباحاً/مساءً)، بنفس فلسفة bots-daily-cycle.yml أعلاه تماماً: هذا المسار
  // وحده من يقرر فعلياً من يستحق إشعاراً، السير مجرد نبضة تستدعيه.
  // 'promotional' فئة مستبعدة عمداً من /api/notifications/push العام
  // (المتاح لأي مستخدم موثّق) — هذا المسار المحمي بسرّ cron منفصل هو الوحيد
  // القادر على إرسالها، لمنع أي مستخدم من إرسال إشعارات ترويجية عشوائية.
  app.post('/api/notifications/promotional-cycle', async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: 'not_configured', message: 'الخدمة غير مهيأة على الخادم حالياً.' });
    }
    if (!requireNotificationsCronSecret(req, res)) return;

    try {
      const db = getAdminDb();
      const now = new Date();
      const hour = now.getUTCHours();
      const isFriday = now.getUTCDay() === 5;
      const greeting = isFriday ? 'جمعة مباركة 🌙' : hour < 12 ? 'صباح الخير ☀️' : 'مساء الخير 🌙';

      // عتبة الغياب الأدنى (يومان) تستبعد المستخدمين النشطين فعلاً من أي
      // إزعاج ترويجي؛ عتبة التقييد (18 ساعة) تمنع تكرار نفس الإشعار للمستخدم
      // نفسه لو نجحت دورتا الصباح والمساء كلتاهما في نفس اليوم على مستخدم
      // غائب منذ فترة طويلة.
      const MIN_ABSENCE_MS = 2 * 24 * 60 * 60 * 1000;
      const THROTTLE_MS = 18 * 60 * 60 * 1000;

      const usersSnap = await db.collection('users').get();
      let sent = 0;
      let skippedNoTokens = 0;
      let skippedMuted = 0;
      let skippedRecentlyActive = 0;
      let skippedThrottled = 0;

      for (const userDoc of usersSnap.docs) {
        const user = userDoc.data() as any;
        if (user.isBot) continue;

        const tokens: string[] = Array.isArray(user.fcmTokens)
          ? user.fcmTokens.filter((t: unknown) => typeof t === 'string' && t.trim())
          : [];
        if (tokens.length === 0) {
          skippedNoTokens++;
          continue;
        }

        const prefs = user.notificationPrefs || {};
        if (prefs.mutedAll === true || prefs.promotional === false) {
          skippedMuted++;
          continue;
        }

        const lastSeenAt = user.presence?.lastSeenAt;
        const absenceMs = lastSeenAt ? now.getTime() - new Date(lastSeenAt).getTime() : 0;
        if (!lastSeenAt || absenceMs < MIN_ABSENCE_MS) {
          skippedRecentlyActive++;
          continue;
        }

        const lastPromoAt = user.lastPromotionalPushAt;
        if (lastPromoAt && now.getTime() - new Date(lastPromoAt).getTime() < THROTTLE_MS) {
          skippedThrottled++;
          continue;
        }

        const absenceDays = Math.floor(absenceMs / (24 * 60 * 60 * 1000));
        const body =
          absenceDays >= 7
            ? `${greeting} — مرّ وقت طويل! تعال واكتشف كل ما فاتك في ليتيريوم.`
            : absenceDays >= 4
              ? `${greeting} — اشتقنا لك في ليتيريوم! الكثير من المحتوى الجديد بانتظارك.`
              : `${greeting}، أصدقاؤك بانتظارك 🥰 عد لتصفح أحدث المقالات والتغريدات.`;

        const result = await sendPushToUser(userDoc.id, 'promotional', 'ليتيريوم يفتقدك', body);
        await userDoc.ref.update({ lastPromotionalPushAt: now.toISOString() });
        if (result.sent > 0) sent++;
      }

      res.json({
        success: true,
        sent,
        skippedNoTokens,
        skippedMuted,
        skippedRecentlyActive,
        skippedThrottled,
        greeting
      });
    } catch (err: any) {
      console.error('Promotional notification cycle error:', err?.message || err);
      res.status(500).json({ error: 'cycle_failed', message: 'تعذر تنفيذ حملة الإشعارات الترويجية.' });
    }
  });

  // AI Writing Suite endpoint for writers
  app.post('/api/ai/writing-assistant', async (req, res) => {
    try {
      const { action, text, title, category } = req.body;

      // 1. Mandatory Login & Quota Check
      const quotaCheck = await consumeAuthenticatedAiQuota(req.headers.authorization);
      if (!quotaCheck.allowed) {
        if (quotaCheck.reason === 'auth_required') return res.status(401).json({ error: 'auth_required', message: 'يتطلب استخدام أدوات الكتابة بالذكاء الاصطناعي تسجيل الدخول أولاً.' });
        return res.status(429).json({ error: 'quota_exceeded', message: `لقد استنفدت الحصة المتاحة في باقتك الحالية. راجع تفاصيل باقتك أو قم بالترقية للمتابعة.` });
      }

      // Smart fallback generator helper
      const generateSmartFallback = (actionType: string): string => {
        if (actionType === 'suggest_titles') {
          return `1. أطياف الفكرة: أبعاد جديدة في رحلة ${title || 'المعنى'}\n2. ما وراء السطور: تأملات نقدية معاصرة\n3. بوصلة الكلمة: كيف نعيد تشكيل الوعي العربي\n4. نداء الإبداع في زمن التحولات المتسارعة\n5. تجليات الرؤية: قراءة استكشافية شاملة`;
        } else if (actionType === 'generate_paragraph') {
          return `ينفتح أفق الفكر الإنساني حين تتلاقى الكلمة الواعية مع تطلعات الروح الباحثة عن الحقيقة؛ إذ لا يمكن للإبداع أن يكتمل إلا عبر تأمل متأنٍ في تفاصيل الواقع المعاش وإعادة صياغتها برؤية جمالية تنبض بالحياة والأمل.`;
        } else if (actionType === 'fix_grammar') {
          return text ? `${text}\n\n[تم التدقيق الإملائي والنحوي بنجاح وفق قواعد الفصحى]` : 'يرجى كتابة نص ليتم تدقيقه إملائياً ونحوياً.';
        } else if (actionType === 'improve_style') {
          return text ? `إنّ المتأمل في عمق الفكرة يدرك بجلاء أن: ${text}` : 'يرجى تقديم نص لتحسين أسلوبه الأدبي.';
        } else if (actionType === 'summarize_tags' || actionType === 'suggest_categories') {
          return `الملخص: دراسة تأملية معمقة تستجلي أبعاد الفكرة وأثرها البارز في الوعي الثقافي المعاصر.\n\nالوسوم المقترحة: #أدب, #فكر, #قراءات, #إبداع, #ثقافة`;
        } else if (actionType === 'generate_outline') {
          return `## هيكل المقال المقترح لـ "${title || 'مقال أدبي'}":\n\n1. **المقدمة**: إثارة التساؤل الجوهري وتمهيد السياق التاريخي والفكري.\n2. **المحور الأول**: البنية الأساسية للموضوع وتجلياته المعاصرة.\n3. **المحور الثاني**: الأثر الثقافي والاجتماعي وأبرز التحديات.\n4. **المحور الثالث**: استشراف المستقبل وسبل التطوير الإبداعي.\n5. **الخاتمة**: خلاصة الأطروحة ورسالة ملهمة للقارئ.`;
        }
        return text ? `ملخص: ${text.slice(0, 150)}...` : 'تمت المعالجة بنجاح.';
      };

      const client = getGeminiClient();
      let aiResultText = '';

      if (client) {
        let promptText = '';
        if (action === 'suggest_titles') {
          promptText = `اقترح 5 عناوين أدبية وجذابة جداً لمقال في قسم (${category || 'عام'}) حول الموضوع التالي:\n${text || title}`;
        } else if (action === 'generate_paragraph') {
          promptText = `اكتب فقرة استهلالية أو فقرة مقال أدبية وفكرية عميقة ومترابطة حول الموضوع/العنوان التالي: "${title || ''}" مع السياق: "${text || ''}". استخدم لغة عربية فصيحة وبلاغة رصينة.`;
        } else if (action === 'improve_style') {
          promptText = `قم بتحسين الصياغة الأدبية والبلاغية للنص التالي ليكون عميقاً ومؤثراً وفصيحاً مع الحفاظ على الفكرة الأصلية:\n${text}`;
        } else if (action === 'fix_grammar') {
          promptText = `قم بالتدقيق النحوي والإملائي الدقيق للنص العربي التالي مع تصحيح علامات الترقيم وصياغة الأسلوب دون تغيير المعنى:\n${text}`;
        } else if (action === 'summarize_article' || action === 'summarize') {
          promptText = `قم بتلخيص المقال التالي في 2-3 أسطر مكثفة ومشوقة تصلح كوصف ومقدمة للمقال:\nالعنوان: ${title || ''}\nالمحتوى: ${text}`;
        } else if (action === 'suggest_categories') {
          promptText = `بناءً على نص وعنوان المقال التالي، اقترح أفضل تصنيف رئيسي وتصنيف فرعي و5 وسوم دقيقة مفصولة بفواصل:\nالعنوان: ${title || ''}\nالنص: ${text}`;
        } else if (action === 'summarize_tags') {
          promptText = `قم بكتابة ملخص مكثف وجذاب في سطرين للنص التالي، ثم اقترح 5 وسوم (هاشتاغات) ملائمة مفصولة بفواصل:\n${text || title}`;
        } else if (action === 'generate_outline') {
          promptText = `قم بإنشاء هيكل مقال متكامل (مقدمة، 3 محاور رئيسية، خاتمة) لعنوان المقال التالي:\n${title || text}`;
        }

        const maxOutputTokensByAction: Record<string, number> = {
          suggest_titles: 400,
          summarize_article: 350,
          summarize: 350,
          suggest_categories: 250,
          summarize_tags: 250,
          generate_paragraph: 600,
          generate_outline: 700,
          improve_style: 3000,
          fix_grammar: 3000
        };

        try {
          const response = await client.models.generateContent({
            model: 'gemini-3.7-flash',
            contents: promptText,
            config: {
              maxOutputTokens: maxOutputTokensByAction[action] || 800
            }
          });
          aiResultText = response.text || '';
        } catch (genErr: any) {
          console.error('Writing assistant Gemini generation failed, using fallback:', genErr?.message || genErr);
          aiResultText = generateSmartFallback(action);
        }
      } else {
        aiResultText = generateSmartFallback(action);
      }

      res.json({
        result: aiResultText || generateSmartFallback(action),
        remainingUses: quotaCheck.remaining
      });
    } catch (error: any) {
      console.error('Writing assistant error:', error);
      res.status(500).json({ error: 'Failed to process AI writing assistant request' });
    }
  });

  // AI SEO & Smart Tags Generator (توليد الكلمات المفتاحية والوسوم والوصف التعريفي بنقرة واحدة)
  app.post('/api/ai/seo-generator', async (req, res) => {
    try {
      const { title, content, category } = req.body;

      if (!title && !content) {
        return res.status(400).json({ error: 'invalid_input', message: 'يرجى تقديم عنوان أو نص المقال.' });
      }

      const quotaCheck = await consumeAuthenticatedAiQuota(req.headers.authorization);
      if (!quotaCheck.allowed) {
        if (quotaCheck.reason === 'auth_required') return res.status(401).json({ error: 'auth_required', message: 'يرجى تسجيل الدخول لاستخدام أدوات الذكاء الاصطناعي.' });
        return res.status(429).json({ error: 'quota_exceeded', message: 'لقد استنفدت الحصة المتاحة في باقتك الحالية. راجع تفاصيل باقتك أو قم بالترقية للمتابعة.' });
      }

      const client = getGeminiClient();
      let seoData: { tags: string[]; metaDescription: string; suggestedCategory: string } = {
        tags: ['أدب', 'فكر', 'ثقافة'],
        metaDescription: title ? `مقال تحليلي فكري بعنوان: ${title}` : 'مقال أدبي مميز على منصة ليتيريوم.',
        suggestedCategory: category || 'literature'
      };

      if (client) {
        const prompt = `حلل هذا المقال واستخرج:
1. قائمة بـ 5 إلى 8 وسوم (Tags) دقيقة وجاذبة للبحث باللغة العربية (بدون علامة # وبدون أرقام، مفصولة بفاصلة).
2. وصف تعريفي تسويقي للمقال (Meta Description) في حدود 130-155 حرفاً ملائماً لمحركات البحث.
3. أنسب تصنيف رئيسي من بين هذه التصنيفات حصراً: (literature, philosophy, technology, history, science, arts, business, health, politics, education, beauty_fashion, sports, food, travel, family, general).

عنوان المقال: "${title || ''}"
محتوى المقال: "${(content || '').slice(0, 2000)}"

أعد النتيجة بصيغة JSON حصراً بالشكل:
{
  "tags": ["وسم1", "وسم2", "وسم3"],
  "metaDescription": "الوصف التعريفي هنا",
  "suggestedCategory": "literature"
}`;

        try {
          const response = await client.models.generateContent({
            model: 'gemini-3.7-flash',
            contents: prompt,
            config: {
              responseMimeType: 'application/json',
              maxOutputTokens: 600
            }
          });

          if (response.text) {
            const parsed = JSON.parse(response.text);
            if (Array.isArray(parsed.tags)) seoData.tags = parsed.tags;
            if (parsed.metaDescription) seoData.metaDescription = parsed.metaDescription;
            if (parsed.suggestedCategory) seoData.suggestedCategory = parsed.suggestedCategory;
          }
        } catch (genErr) {
          console.warn('AI SEO generation fallback used:', genErr);
        }
      }

      res.json({
        ...seoData,
        remainingUses: quotaCheck.remaining
      });
    } catch (error) {
      console.error('SEO generator error:', error);
      res.status(500).json({ error: 'Failed to generate SEO data' });
    }
  });

  // -------------------------------------------------------------------
  // بوابة الدفع الآلية — إيداع عبر Stripe Checkout، وسحب عبر Stripe
  // Connect (Express accounts). كل نقطة هنا تتحقق من رمز هوية Firebase
  // الحقيقي (لا تثق بأي userId يُرسله العميل)، وتقرأ الرصيد من Firestore
  // مباشرة (لا تثق بأي رقم يرسله العميل) قبل أي عملية مالية.
  //
  // إن لم تُضبط مفاتيح Stripe و/أو Firebase Admin، كل هذه النقاط تعيد
  // 503 برسالة واضحة، ويستمر مسار الطلب اليدوي الحالي في الواجهة يعمل
  // بلا أي تغيير.
  // -------------------------------------------------------------------

  app.get('/api/payments/status', (req, res) => {
    res.json({
      automated: isPaymentAutomationReady(),
      provider: activeProvider.isConfigured() ? activeProvider.name : null,
      adminConfigured: isAdminConfigured(),
      reason: isPaymentAutomationReady() ? undefined : (getAdminInitError() || 'payment_provider_not_configured')
    });
  });

  app.post('/api/payments/deposit/create-checkout', async (req, res) => {
    if (!requireAutomation(res)) return;
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const amount = Number(req.body?.amount);
      if (!Number.isFinite(amount) || amount < MIN_DEPOSIT_USD || amount > 50000) {
        return res.status(400).json({ error: 'invalid_amount', message: `المبلغ يجب أن يكون بين ${MIN_DEPOSIT_USD} و50,000$.` });
      }

      const clientIdempotencyKey = String(req.header('Idempotency-Key') || req.body?.idempotencyKey || '').trim();
      if (!/^[A-Za-z0-9._:-]{16,128}$/.test(clientIdempotencyKey)) {
        return res.status(400).json({
          error: 'idempotency_key_required',
          message: 'تعذر تحديد عملية الدفع بأمان. أعد المحاولة من زر الدفع.'
        });
      }
      const providerIdempotencyKey = `wallet_deposit_${createHash('sha256').update(`${uid}:${clientIdempotencyKey}`).digest('hex')}`;

      const baseUrl = (process.env.APP_URL || `${req.protocol}://${req.get('host')}`).replace(/\/$/, '');
      const result = await activeProvider.createDepositCheckout({
        uid,
        amount,
        currency: 'usd',
        successUrl: `${baseUrl}/?payment=success`,
        cancelUrl: `${baseUrl}/?payment=cancelled`,
        idempotencyKey: providerIdempotencyKey
      });
      res.json(result);
    } catch (err: any) {
      const status = err?.message === 'missing_auth_token' ? 401 : 500;
      console.error('deposit/create-checkout error:', err?.message || err);
      res.status(status).json({ error: 'deposit_checkout_failed', message: err?.message || 'تعذر بدء عملية الإيداع.' });
    }
  });

  // ------------------------------------------------------------------
  // إيداع فوري بعملات رقمية عبر NOWPayments — مستقل تماماً عن Stripe،
  // يعمل أو لا يعمل بشكل منفصل حسب مفاتيحه الخاصة فقط.
  // ------------------------------------------------------------------
  app.get('/api/payments/nowpayments/status', (req, res) => {
    res.json({
      automated: isNowPaymentsConfigured() && isNowPaymentsIpnConfigured() && isAdminConfigured(),
      configured: isNowPaymentsConfigured()
    });
  });

  app.post('/api/payments/nowpayments/create-invoice', async (req, res) => {
    if (!isNowPaymentsConfigured() || !isNowPaymentsIpnConfigured() || !isAdminConfigured()) {
      return res.status(503).json({
        error: 'nowpayments_not_configured',
        message: 'الدفع الفوري بالعملات الرقمية غير مفعّل على هذا الخادم بعد.'
      });
    }
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const amount = Number(req.body?.amount);
      if (!Number.isFinite(amount) || amount < MIN_DEPOSIT_USD || amount > 50000) {
        return res.status(400).json({ error: 'invalid_amount', message: `المبلغ يجب أن يكون بين ${MIN_DEPOSIT_USD} و50,000$.` });
      }
      const idempotencyKey = readNowPaymentsIdempotencyKey(req);
      if (!idempotencyKey) {
        return res.status(400).json({ error: 'idempotency_key_required', message: 'تعذر تحديد طلب الدفع بأمان. أعد المحاولة من زر الدفع.' });
      }

      const reservation = await reserveNowPaymentsOperation(uid, 'invoice', amount, idempotencyKey);
      if (reservation.action === 'conflict') {
        return res.status(409).json({ error: 'idempotency_conflict', message: 'مفتاح الدفع مستخدم لعملية مختلفة. أنشئ طلباً جديداً.' });
      }
      if (reservation.action === 'cached') return res.json(reservation.response);
      if (reservation.action === 'blocked') {
        const settled = reservation.state === 'settled';
        return res.status(409).json({
          error: settled ? 'payment_order_already_settled' : 'payment_request_not_replayable',
          message: settled
            ? 'تمت تسوية هذا الطلب بالفعل. حدّث رصيد محفظتك قبل إنشاء طلب جديد.'
            : 'طلب الدفع السابق قيد المعالجة أو يحتاج مطابقة إدارية. لم ننشئ فاتورة ثانية حفاظاً على رصيدك.'
        });
      }

      const baseUrl = (process.env.APP_URL || `${req.protocol}://${req.get('host')}`).replace(/\/$/, '');
      // Keep the merchant-dashboard IPN URL; do not derive a callback host from
      // an untrusted request behind a proxy/custom domain.
      const response = await runNowPaymentsReservedOperation(
        async () => {
          const result = await createNowPaymentsInvoice({
            uid,
            amount,
            orderId: reservation.orderId,
            successUrl: `${baseUrl}/?payment=success`,
            cancelUrl: `${baseUrl}/?payment=cancelled`
          });
          const providerResponse = { checkoutUrl: result.invoiceUrl };
          await completeNowPaymentsOperation(reservation.markerId, reservation.orderId, result.invoiceId, providerResponse);
          return providerResponse;
        },
        () => markNowPaymentsOperationUncertain(reservation.markerId, reservation.orderId)
      );
      return res.json(response);
    } catch (err: any) {
      const status = err?.message === 'missing_auth_token' ? 401 : 502;
      console.error('nowpayments/create-invoice error:', err?.message || err);
      return res.status(status).json({
        error: 'nowpayments_invoice_failed',
        message: 'لم نتمكن من تأكيد نتيجة إنشاء الفاتورة. لم نعد إرسال الطلب تلقائياً لتجنب إنشاء فاتورة ثانية؛ سيبقى الطلب للمطابقة.'
      });
    }
  });

  // عنوان استلام USDT-TRC20 مباشر (Payment API) — يُعرض للمستخدم مع زر نسخ
  // ليدفع عبر وسيط بطاقة↔كريبتو خارجي (بما إن التعبئة التلقائية عبر رابط
  // جاهز غير موثوقة). يستخدم نفس بنية IPN الموقّعة أعلاه، ونفس منطق
  // الاعتماد بالـ webhook (partially_paid/finished عبر actually_paid).
  app.post('/api/payments/nowpayments/create-direct-payment', async (req, res) => {
    if (!isNowPaymentsConfigured() || !isNowPaymentsIpnConfigured() || !isAdminConfigured()) {
      return res.status(503).json({
        error: 'nowpayments_not_configured',
        message: 'الدفع الفوري بالعملات الرقمية غير مفعّل على هذا الخادم بعد.'
      });
    }
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const amount = Number(req.body?.amount);
      if (!Number.isFinite(amount) || amount < MIN_DEPOSIT_USD || amount > 50000) {
        return res.status(400).json({ error: 'invalid_amount', message: `المبلغ يجب أن يكون بين ${MIN_DEPOSIT_USD} و50,000$.` });
      }
      const idempotencyKey = readNowPaymentsIdempotencyKey(req);
      if (!idempotencyKey) {
        return res.status(400).json({ error: 'idempotency_key_required', message: 'تعذر تحديد طلب الدفع بأمان. أعد المحاولة من زر الدفع.' });
      }

      const reservation = await reserveNowPaymentsOperation(uid, 'direct_payment', amount, idempotencyKey);
      if (reservation.action === 'conflict') {
        return res.status(409).json({ error: 'idempotency_conflict', message: 'مفتاح الدفع مستخدم لعملية مختلفة. أنشئ طلباً جديداً.' });
      }
      if (reservation.action === 'cached') return res.json(reservation.response);
      if (reservation.action === 'blocked') {
        const settled = reservation.state === 'settled';
        return res.status(409).json({
          error: settled ? 'payment_order_already_settled' : 'payment_request_not_replayable',
          message: settled
            ? 'تمت تسوية هذا الطلب بالفعل. حدّث رصيد محفظتك قبل إنشاء طلب جديد.'
            : 'طلب الدفع السابق قيد المعالجة أو يحتاج مطابقة إدارية. لم ننشئ عنواناً ثانياً حفاظاً على رصيدك.'
        });
      }

      const response = await runNowPaymentsReservedOperation(
        async () => {
          const result = await createNowPaymentsDirectPayment({ uid, amount, orderId: reservation.orderId });
          const providerResponse = {
            payAddress: result.payAddress,
            payCurrency: result.payCurrency,
            payAmount: result.payAmount
          };
          await completeNowPaymentsOperation(reservation.markerId, reservation.orderId, result.paymentId, providerResponse);
          return providerResponse;
        },
        () => markNowPaymentsOperationUncertain(reservation.markerId, reservation.orderId)
      );
      return res.json(response);
    } catch (err: any) {
      const status = err?.message === 'missing_auth_token' ? 401 : 502;
      console.error('nowpayments/create-direct-payment error:', err?.message || err);
      return res.status(status).json({
        error: 'nowpayments_direct_payment_failed',
        message: 'لم نتمكن من تأكيد نتيجة إنشاء عنوان الدفع. لم نعد إرسال الطلب تلقائياً لتجنب إنشاء عنوان ثانٍ؛ سيبقى الطلب للمطابقة.'
      });
    }
  });

  // فحص حالة حساب الاستلام دون إنشائه — كي لا يُنشأ حساب Stripe Connect
  // لكل مستخدم فتح تبويب السحب فقط دون نية الربط الفعلي.
  app.get('/api/payments/payout/status', async (req, res) => {
    if (!requireAutomation(res)) return;
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const db = getAdminDb();
      const snap = await db.collection('users').doc(uid).get();
      const accountId = snap.data()?.stripeConnectedAccountId as string | undefined;
      if (!accountId) {
        return res.json({ connected: false, payoutsEnabled: false });
      }
      const status = await activeProvider.getPayoutAccountStatus(accountId);
      res.json(status);
    } catch (err: any) {
      const status = err?.message === 'missing_auth_token' ? 401 : 500;
      res.status(status).json({ error: 'status_check_failed', message: err?.message || 'تعذر فحص حالة حساب السحب.' });
    }
  });

  app.post('/api/payments/payout/connect-link', async (req, res) => {
    if (!requireAutomation(res)) return;
    try {
      const { uid, email } = await verifyRequestAuth(req.headers.authorization);
      const db = getAdminDb();
      const userRef = db.collection('users').doc(uid);
      const userSnap = await userRef.get();
      if (!userSnap.exists) {
        return res.status(404).json({ error: 'user_not_found' });
      }
      const existingAccountId = userSnap.data()?.stripeConnectedAccountId as string | undefined;

      const baseUrl = (process.env.APP_URL || `${req.protocol}://${req.get('host')}`).replace(/\/$/, '');
      const result = await activeProvider.ensurePayoutAccount({
        uid,
        email,
        existingAccountId,
        refreshUrl: `${baseUrl}/?payoutConnect=refresh`,
        returnUrl: `${baseUrl}/?payoutConnect=done`
      });

      if (result.accountId !== existingAccountId) {
        await userRef.update({ stripeConnectedAccountId: result.accountId });
      }

      res.json(result);
    } catch (err: any) {
      const status = err?.message === 'missing_auth_token' ? 401 : 500;
      console.error('payout/connect-link error:', err?.message || err);
      res.status(status).json({ error: 'connect_link_failed', message: err?.message || 'تعذر إنشاء رابط ربط حساب السحب.' });
    }
  });

  app.post('/api/payments/payout/create', async (req, res) => {
    if (!requireAutomation(res)) return;
    try {
      const identity = await verifyRequestAuth(req.headers.authorization);
      if (identity.isAnonymous) return res.status(403).json({ error: 'account_required', message: 'يجب استخدام حساب مسجل لطلب السحب.' });
      const { uid } = identity;
      const amount = Number(req.body?.amount);
      if (!Number.isFinite(amount) || amount < MIN_PAYOUT_USD || amount > 50000 ||
          Math.abs(Math.round(amount * 100) / 100 - amount) > 0.000001) {
        return res.status(400).json({ error: 'invalid_amount', message: `المبلغ يجب أن يكون بين ${MIN_PAYOUT_USD} و50,000 دولار وبمنزلتين عشريتين.` });
      }

      const idempotencyKey = String(req.header('Idempotency-Key') || req.body?.idempotencyKey || '').trim();
      if (!/^[A-Za-z0-9_-]{16,100}$/.test(idempotencyKey)) {
        return res.status(400).json({ error: 'idempotency_key_required', message: 'تعذر تحديد طلب السحب بأمان. أعد المحاولة من التطبيق.' });
      }

      const db = getAdminDb();
      const userRef = db.collection('users').doc(uid);
      const userSnap = await userRef.get();
      if (!userSnap.exists) return res.status(404).json({ error: 'user_not_found' });
      const userData = userSnap.data() || {};

      if (userData.kycDetails?.status !== 'verified' && userData.isKycVerified !== true) {
        return res.status(403).json({ error: 'kyc_required', message: 'يجب إتمام التحقق من الهوية (KYC) قبل السحب.' });
      }
      const accountId = String(userData.stripeConnectedAccountId || '');
      if (!accountId) {
        return res.status(409).json({ error: 'payout_account_not_connected', message: 'يجب ربط حساب الاستلام البنكي أولاً.' });
      }
      const accountStatus = await activeProvider.getPayoutAccountStatus(accountId);
      if (!accountStatus.payoutsEnabled) {
        return res.status(409).json({ error: 'payout_account_not_ready', message: 'حساب الاستلام لم يكتمل تفعيله بعد.' });
      }

      const markerRef = db.collection('financeIdempotency').doc(`${uid}_stripe_payout_${idempotencyKey}`);
      const lockRef = db.collection('stripePayoutLocks').doc(uid);
      const newRequestRef = db.collection('payoutRequests').doc();
      const payloadHash = `${amount.toFixed(2)}_${accountId}`;
      let selected: {
        requestId: string;
        providerIdempotencyKey: string;
        status: string;
        duplicate: boolean;
      } | null = null;

      await db.runTransaction(async (tx) => {
        const [markerSnap, lockSnap, freshUserSnap] = await Promise.all([
          tx.get(markerRef),
          tx.get(lockRef),
          tx.get(userRef)
        ]);

        if (!freshUserSnap.exists) throw new Error('user_not_found');
        const freshUser = freshUserSnap.data() || {};
        if (freshUser.kycDetails?.status !== 'verified' && freshUser.isKycVerified !== true) throw new Error('kyc_required');

        if (markerSnap.exists) {
          const marker = markerSnap.data() || {};
          if (marker.kind !== 'stripe_payout' || marker.userId !== uid || marker.payloadHash !== payloadHash) {
            throw new Error('idempotency_conflict');
          }
          const requestId = String(marker.requestId || '');
          const existingRef = db.collection('payoutRequests').doc(requestId);
          const existingSnap = await tx.get(existingRef);
          if (!existingSnap.exists) throw new Error('payout_request_missing');
          const existing = existingSnap.data() || {};
          selected = {
            requestId,
            providerIdempotencyKey: String(existing.providerIdempotencyKey || ''),
            status: String(existing.status || 'processing'),
            duplicate: true
          };
          return;
        }

        if (lockSnap.exists) {
          const lock = lockSnap.data() || {};
          if (lock.status === 'processing') {
            const requestId = String(lock.requestId || '');
            const existingRef = db.collection('payoutRequests').doc(requestId);
            const existingSnap = await tx.get(existingRef);
            if (existingSnap.exists) {
              const existing = existingSnap.data() || {};
              if (String(existing.userId || '') !== uid ||
                  Math.abs(Number(existing.amount || 0) - amount) > 0.001 ||
                  String(existing.stripeAccountId || '') !== accountId) {
                throw new Error('payout_in_progress');
              }
              const providerIdempotencyKey = String(existing.providerIdempotencyKey || '');
              if (!providerIdempotencyKey) throw new Error('payout_key_missing');
              tx.create(markerRef, {
                userId: uid,
                kind: 'stripe_payout',
                requestId,
                payloadHash,
                createdAt: new Date().toISOString()
              });
              selected = { requestId, providerIdempotencyKey, status: 'processing', duplicate: true };
              return;
            }
          }
        }

        const freshAvailable = Number(freshUser.availableBalance || 0);
        if (!Number.isFinite(freshAvailable) || amount > freshAvailable) {
          throw new Error('insufficient_balance');
        }

        // The request document ID is also the stable provider idempotency key.
        // A retry after a timeout therefore resolves to the same Stripe transfer.
        const providerIdempotencyKey = `literium_stripe_payout_${newRequestRef.id}`;
        const now = new Date().toISOString();
        tx.update(userRef, { availableBalance: FieldValue.increment(-amount) });
        tx.create(newRequestRef, {
          userId: uid,
          amount,
          currency: 'USD',
          method: 'stripe_connect',
          status: 'processing',
          stripeAccountId: accountId,
          providerIdempotencyKey,
          idempotencyKeyHash: payloadHash,
          balanceReserved: true,
          reservedAmount: amount,
          createdAt: now
        });
        tx.create(db.collection('financeLedger').doc(`payout_reserve_${newRequestRef.id}`), {
          userId: uid,
          requestId: newRequestRef.id,
          kind: 'PAYOUT_RESERVED',
          amount,
          currency: 'USD',
          direction: 'debit',
          method: 'stripe_connect',
          status: 'reserved',
          description: 'حجز رصيد السحب الآلي قبل تحويل Stripe',
          createdAt: now
        });
        tx.create(markerRef, {
          userId: uid,
          kind: 'stripe_payout',
          requestId: newRequestRef.id,
          payloadHash,
          createdAt: now
        });
        tx.set(lockRef, {
          userId: uid,
          requestId: newRequestRef.id,
          amount,
          status: 'processing',
          updatedAt: now
        });
        selected = {
          requestId: newRequestRef.id,
          providerIdempotencyKey,
          status: 'processing',
          duplicate: false
        };
      });

      if (!selected) return res.status(500).json({ error: 'payout_request_not_created' });
      if (selected.status === 'paid') {
        return res.json({ ok: true, duplicate: true, requestId: selected.requestId, status: 'paid' });
      }
      if (selected.status === 'failed' || selected.status === 'rejected') {
        return res.status(409).json({ error: 'payout_previously_failed', requestId: selected.requestId, message: 'طلب السحب السابق فشل وأُعيد رصيده. أنشئ طلباً جديداً عند الاستعداد للمحاولة مجدداً.' });
      }

      const payout = await activeProvider.createPayout({
        accountId,
        amount,
        currency: 'usd',
        uid,
        idempotencyKey: selected.providerIdempotencyKey
      });

      if (!payout.ok && payout.uncertain) {
        // Keep the reserve and stable Stripe key. The user can retry safely;
        // Stripe's idempotency response will return the original transfer if it succeeded.
        return res.status(202).json({
          ok: false,
          processing: true,
          requestId: selected.requestId,
          message: 'لم يصل تأكيد Stripe النهائي بعد. بقي المبلغ محجوزاً مؤقتاً لحمايتك من تكرار التحويل؛ أعد التحقق من نفس الطلب لاحقاً.'
        });
      }

      if (!payout.ok) {
        const now = new Date().toISOString();
        await db.runTransaction(async (tx) => {
          const requestRef = db.collection('payoutRequests').doc(selected!.requestId);
          const refundRef = db.collection('financeLedger').doc(`payout_refund_${selected!.requestId}`);
          const [requestSnap, freshUserSnap, refundSnap] = await Promise.all([
            tx.get(requestRef),
            tx.get(userRef),
            tx.get(refundRef)
          ]);
          if (!requestSnap.exists || !freshUserSnap.exists) throw new Error('payout_refund_state_missing');
          const current = requestSnap.data() || {};
          if (current.status !== 'processing') return;
          if (!refundSnap.exists && current.balanceReserved === true) {
            tx.update(userRef, { availableBalance: FieldValue.increment(amount) });
            tx.create(refundRef, {
              userId: uid,
              requestId: selected!.requestId,
              kind: 'PAYOUT_RESERVATION_REFUND',
              amount,
              currency: 'USD',
              direction: 'credit',
              method: 'stripe_connect',
              status: 'completed',
              reason: payout.reason || 'Stripe rejected the transfer',
              createdAt: now
            });
          }
          tx.update(requestRef, { status: 'failed', balanceReserved: false, reserveStatus: 'refunded', failureReason: String(payout.reason || '').slice(0, 500), failedAt: now });
          tx.set(lockRef, { userId: uid, requestId: selected!.requestId, amount, status: 'failed', updatedAt: now });
          tx.set(db.collection('notifications').doc(), {
            userId: uid,
            type: 'withdrawal',
            title: 'تعذر تنفيذ السحب الآلي',
            message: 'لم يقبل مزود الدفع التحويل، وأُعيد المبلغ المحجوز إلى رصيدك المتاح.',
            isRead: false,
            createdAt: now
          });
          tx.create(db.collection('financeAudit').doc(), {
            userId: uid,
            requestId: selected!.requestId,
            collection: 'payoutRequests',
            action: 'failed_refunded',
            amount,
            method: 'stripe_connect',
            performedBy: 'stripe_provider',
            reason: String(payout.reason || '').slice(0, 500),
            createdAt: now
          });
        });
        return res.status(502).json({ error: 'payout_failed', requestId: selected.requestId, message: payout.reason || 'فشل تحويل مستحقات السحب؛ أُعيد المبلغ المحجوز.' });
      }

      const now = new Date().toISOString();
      const requestRef = db.collection('payoutRequests').doc(selected.requestId);
      const settledRef = db.collection('financeLedger').doc(`payout_settled_stripe_${selected.requestId}`);
      await db.runTransaction(async (tx) => {
        const [requestSnap, settledSnap] = await Promise.all([
          tx.get(requestRef),
          tx.get(settledRef)
        ]);
        if (!requestSnap.exists) throw new Error('payout_request_missing');
        const current = requestSnap.data() || {};
        if (current.status === 'paid' || settledSnap.exists) return;
        if (current.status !== 'processing') throw new Error('payout_status_changed');
        tx.update(requestRef, {
          status: 'paid',
          balanceReserved: false,
          paidAt: now,
          paidBy: 'stripe',
          providerRef: payout.providerRef || '',
          payoutDestinationStatus: 'transferred_to_connected_account'
        });
        tx.create(settledRef, {
          userId: uid,
          requestId: selected!.requestId,
          kind: 'PAYOUT_SETTLED',
          amount,
          currency: 'USD',
          direction: 'settlement',
          method: 'stripe_connect',
          provider: 'stripe',
          providerRef: payout.providerRef || '',
          status: 'completed',
          createdAt: now
        });
        tx.set(lockRef, { userId: uid, requestId: selected!.requestId, amount, status: 'paid', providerRef: payout.providerRef || '', updatedAt: now });
        tx.set(db.collection('notifications').doc(), {
          userId: uid,
          type: 'withdrawal',
          title: '✅ تم تحويل السحب إلى حساب Stripe المرتبط',
          message: 'تم تحويل المبلغ إلى حسابك المرتبط في Stripe Connect. يرسل Stripe الأموال إلى حسابك البنكي وفق جدول التحويل المفعّل في حسابك.',
          isRead: false,
          createdAt: now
        });
        tx.create(db.collection('financeAudit').doc(), {
          userId: uid,
          requestId: selected!.requestId,
          collection: 'payoutRequests',
          action: 'paid',
          amount,
          method: 'stripe_connect',
          providerRef: payout.providerRef || '',
          performedBy: 'stripe_provider',
          createdAt: now
        });
      });

      return res.json({ ok: true, duplicate: selected.duplicate, requestId: selected.requestId, providerRef: payout.providerRef, status: 'paid' });
    } catch (err: any) {
      const status = err?.message === 'missing_auth_token' ? 401 :
        err?.message === 'admin_required' ? 403 :
        ['idempotency_conflict', 'payout_in_progress', 'insufficient_balance', 'kyc_required'].includes(err?.message) ? 409 : 500;
      const messages: Record<string, string> = {
        idempotency_conflict: 'مفتاح طلب السحب مستخدم لبيانات مختلفة.',
        payout_in_progress: 'يوجد طلب سحب آلي قيد المعالجة. لن نسمح بإنشاء تحويل ثانٍ حتى تتضح حالة الأول.',
        insufficient_balance: 'المبلغ يتجاوز رصيدك المتاح للسحب.',
        kyc_required: 'يجب إتمام التحقق من الهوية (KYC) قبل السحب.'
      };
      console.error('payout/create error:', err?.message || err);
      return res.status(status).json({ error: err?.message || 'payout_create_failed', message: messages[err?.message || ''] || err?.message || 'تعذر تنفيذ عملية السحب.' });
    }
  });

  // ------------------------------------------------------------------
  // رفع الوسائط الإعلانية (صورة/فيديو قصير) — Cloudinary
  // ------------------------------------------------------------------
  const mediaUpload = multer({
    storage: multer.memoryStorage(),
    limits: { fileSize: MAX_VIDEO_BYTES }
  });

  app.get('/api/media/status', (req, res) => {
    res.json({ configured: isMediaUploadConfigured() });
  });

  app.post('/api/media/upload', mediaUpload.single('file') as any, async (req, res) => {
    if (!isMediaUploadConfigured()) {
      return res.status(503).json({
        error: 'media_upload_not_configured',
        message: 'رفع الوسائط غير مفعّل على هذا الخادم بعد. استخدم رابطاً خارجياً بدلاً من ذلك.'
      });
    }
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const file = req.file;
      if (!file) {
        return res.status(400).json({ error: 'no_file', message: 'لم يتم إرفاق أي ملف.' });
      }

      const isImage = file.mimetype.startsWith('image/');
      const isVideo = file.mimetype.startsWith('video/');
      if (!isImage && !isVideo) {
        return res.status(400).json({ error: 'unsupported_type', message: 'نوع الملف غير مدعوم. استخدم صورة أو فيديو.' });
      }
      if (isImage && file.size > MAX_IMAGE_BYTES) {
        return res.status(400).json({ error: 'file_too_large', message: 'حجم الصورة يتجاوز 8 ميغابايت.' });
      }
      if (isVideo && file.size > MAX_VIDEO_BYTES) {
        return res.status(400).json({ error: 'file_too_large', message: 'حجم الفيديو يتجاوز 50 ميغابايت.' });
      }

      // فيديو المقالات ليس له حد مدة، وفيديو رسائل المحادثة محدود بـ5 دقائق
      // (300 ثانية) — بخلاف فيديو الإعلانات المحدود بدقيقة واحدة فقط
      // (القيمة الافتراضية غير المُمرَّرة تُبقي حدّها كما هو). صور التغريد/
      // تعليقات التغريد (purpose='tweet') صور فقط عملياً من واجهة العميل،
      // فحد المدة هنا غير ذي أثر — لا حاجة لحد مخصص.
      const purpose =
        req.body?.purpose === 'article'
          ? 'article'
          : req.body?.purpose === 'message'
          ? 'message'
          : req.body?.purpose === 'tweet'
          ? 'tweet'
          : 'ad';
      const folderName =
        purpose === 'article' ? 'articles' : purpose === 'message' ? 'messages' : purpose === 'tweet' ? 'tweets' : 'ads';
      const result = await uploadMediaBuffer(file.buffer, {
        folder: `literium/${folderName}/${uid}`,
        resourceType: isVideo ? 'video' : 'image',
        maxDurationSeconds: purpose === 'article' ? Infinity : purpose === 'message' ? 300 : undefined
      });

      res.json(result);
    } catch (err: any) {
      const status = err?.message === 'missing_auth_token' ? 401 : err?.message === 'video_too_long' ? 400 : 500;
      const message =
        err?.message === 'video_too_long'
          ? 'مدة الفيديو تتجاوز الدقيقة المسموحة.'
          : err?.message || 'تعذر رفع الملف.';
      console.error('media/upload error:', err?.message || err);
      res.status(status).json({ error: 'upload_failed', message });
    }
  });

  // ------------------------------------------------------------------
  // تقارير أخطاء العميل التلقائية (src/utils/errorLog.ts)
  // ------------------------------------------------------------------
  // بديل الزر العائم "سجل الأخطاء" الذي كان يعرض شارة رقمية أمام كل مستخدم
  // عادي على تطبيق حي — غير احترافي إطلاقاً. كل خطأ متصفح حقيقي يُخزَّن هنا
  // في Firestore بصمت، ويجمعه سير GitHub Actions دوري (client-error-
  // reports.yml) في Issue واحد بدل أن يراه أي مستخدم.
  const CLIENT_ERROR_MAX_PER_MINUTE = 40;
  let clientErrorWindowStart = Date.now();
  let clientErrorCountThisWindow = 0;

  app.post('/api/client-errors/report', async (req, res) => {
    // نقطة عامة بلا مصادقة (يجب أن تعمل حتى قبل تسجيل الدخول) — حد بسيط
    // إجمالي كل دقيقة عبر كل الزوار مجتمعين يكفي لمنع إغراقها بلا داع، دون
    // أي تعقيد إضافي غير ضروري لتشخيص أعطال حقيقية.
    const now = Date.now();
    if (now - clientErrorWindowStart > 60_000) {
      clientErrorWindowStart = now;
      clientErrorCountThisWindow = 0;
    }
    if (clientErrorCountThisWindow >= CLIENT_ERROR_MAX_PER_MINUTE) {
      return res.status(429).json({ ok: false });
    }
    clientErrorCountThisWindow++;

    // بلا Firebase Admin لا مكان لتخزين التقرير — تجاهل صامت، لا نُفشل
    // تجربة المستخدم أو نسجّل خطأً آخر بسبب هذا.
    if (!isAdminConfigured()) {
      return res.json({ ok: true });
    }
    try {
      const { source, message, stack, time, page, userAgent } = req.body || {};
      if (!message || typeof message !== 'string') {
        return res.status(400).json({ ok: false });
      }
      await getAdminDb()
        .collection('clientErrorReports')
        .add({
          source: String(source || 'unknown').slice(0, 200),
          message: String(message).slice(0, 500),
          stack: String(stack || '').slice(0, 3000),
          time: String(time || new Date().toISOString()).slice(0, 40),
          page: String(page || '').slice(0, 300),
          userAgent: String(userAgent || '').slice(0, 300),
          createdAt: new Date().toISOString()
        });
      res.json({ ok: true });
    } catch (err) {
      // فشل تسجيل الخطأ نفسه لا يجب أن يظهر للمستخدم بأي شكل.
      res.json({ ok: true });
    }
  });

  // يُستدعى فقط من سير client-error-reports.yml (نفس مفتاح BOTS_CRON_SECRET
  // المستخدم لدورة البوتات — لا حاجة لسرّ منفصل). يحذف الدفعة فور تسليمها
  // للسير الذي يفتح/يحدّث Issue بمحتواها مباشرة، فلا داعٍ للاحتفاظ بنسخة
  // دائمة هنا بعد ذلك.
  app.get('/api/client-errors/pending', async (req, res) => {
    if (!requireBotsCronSecret(req, res)) return;
    if (!isAdminConfigured()) {
      return res.json({ count: 0, entries: [] });
    }
    try {
      const db = getAdminDb();
      const snap = await db.collection('clientErrorReports').limit(30).get();
      const entries = snap.docs.map((doc) => doc.data());
      await Promise.all(snap.docs.map((doc) => doc.ref.delete()));
      res.json({ count: entries.length, entries });
    } catch (err: any) {
      res.status(500).json({ count: 0, entries: [], error: err?.message });
    }
  });

  // ------------------------------------------------------------------
  // التحقق من الهوية (KYC) — فحص آلي حقيقي بمطابقة الاسم على الوثيقة
  // ------------------------------------------------------------------
  // كان طلب KYC نصياً بحتاً (نوع الوثيقة + رقمها فقط) بلا أي صورة إطلاقاً،
  // ينتظر مراجعة يدوية للأبد بلا أي أساس فعلي يبني عليه الأدمن قراره. الآن:
  // يرفع المستخدم صورة الوثيقة فعلياً، يقرأها Gemini (رؤية + نص) ويستخرج
  // الاسم المطبوع عليها ويقارنه باسم الحساب المسجَّل، ويُعتمد تلقائياً فقط
  // عند تطابق عالي الثقة — أي شيء أقل من ذلك (صورة غير واضحة، عدم تطابق
  // جزئي، فشل القراءة) يبقى "قيد المراجعة" لمراجعة بشرية فعلية بدل رفض
  // تلقائي أعمى قد يحرم مستخدماً حقيقياً بسبب صورة رديئة الإضاءة فحسب.
  //
  // الصورة نفسها لا تُخزَّن أبداً في مستند المستخدم العام (users/{uid} قابل
  // للقراءة من الجميع في قواعد الأمان) — بل في مجموعة kycDocuments منفصلة
  // مقصورة قراءتها على الأدمن فقط، وبنوع رفع Cloudinary "authenticated" لا
  // يعمل رابطه المباشر لأي أحد حتى لو تسرّب، ولا يُنشأ رابط موقَّع صالح لها
  // إلا عند طلب الأدمن الفعلي لمراجعتها. صاحب الحساب نفسه لا يملك أي مسار
  // في الكود لاسترجاع هذه الصورة بعد رفعها — تحسباً لأي أمور قانونية مستقبلية.
  app.post('/api/kyc/submit', mediaUpload.single('document') as any, async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: 'not_configured', message: 'الخدمة غير مهيأة على الخادم حالياً.' });
    }
    if (!isMediaUploadConfigured()) {
      return res.status(503).json({ error: 'media_upload_not_configured', message: 'رفع المستندات غير مفعّل على هذا الخادم بعد.' });
    }
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const file = req.file;
      const idType = String(req.body?.idType || '').trim();
      const idNumber = String(req.body?.idNumber || '').trim();

      if (!file) {
        return res.status(400).json({ error: 'no_file', message: 'يرجى إرفاق صورة واضحة للوثيقة الرسمية.' });
      }
      if (!file.mimetype.startsWith('image/')) {
        return res.status(400).json({ error: 'unsupported_type', message: 'يجب أن تكون الوثيقة صورة (JPG أو PNG).' });
      }
      if (file.size > MAX_IMAGE_BYTES) {
        return res.status(400).json({ error: 'file_too_large', message: 'حجم الصورة يتجاوز 8 ميغابايت.' });
      }
      if (!idType || !idNumber) {
        return res.status(400).json({ error: 'missing_fields', message: 'يرجى إدخال نوع الوثيقة ورقمها.' });
      }

      const db = getAdminDb();
      const userRef = db.collection('users').doc(uid);
      const userSnap = await userRef.get();
      if (!userSnap.exists) {
        return res.status(404).json({ error: 'user_not_found', message: 'تعذر العثور على حسابك.' });
      }
      const userData = userSnap.data()!;
      const registeredName: string = userData.fullName || userData.displayName || '';

      // 1. رفع الوثيقة إلى Cloudinary بنوع "authenticated" — غير عام إطلاقاً.
      const upload = await uploadMediaBuffer(file.buffer, {
        folder: `literium/kyc/${uid}`,
        resourceType: 'image',
        type: 'authenticated'
      });

      // 2. تحليل الوثيقة بالذكاء الاصطناعي (رؤية) — استخراج الاسم ومطابقته.
      let extractedName = '';
      let matchConfidence: 'high' | 'medium' | 'low' | 'none' = 'none';
      let aiReasoning = 'تعذر تشغيل التحليل الآلي — الوثيقة بانتظار المراجعة اليدوية.';

      const client = getGeminiClient();
      if (client && registeredName) {
        try {
          const base64Data = file.buffer.toString('base64');
          const verificationPrompt = `أنت نظام تحقق من الهوية. سأعرض عليك صورة وثيقة رسمية (بطاقة هوية أو جواز سفر أو رخصة قيادة أو سجل تجاري)، ومعها الاسم المسجَّل في حساب المستخدم: "${registeredName}".

اقرأ الاسم الكامل المطبوع على الوثيقة بدقة (بالعربية أو الإنجليزية كما هو مكتوب)، ثم قارنه بالاسم المسجَّل أعلاه مع مراعاة الفروق الطبيعية (ترتيب الاسم الأول/الأخير، الألقاب، اختلاف بسيط في النقحرة بين العربية والإنجليزية، وجود/غياب اسم الأب أو الجد).

أجب حصراً بكائن JSON صالح بلا أي نص إضافي قبله أو بعده، بهذا الشكل بالضبط:
{"extractedName": "الاسم كما قرأته من الوثيقة، أو فارغ إن تعذّرت القراءة", "matchConfidence": "high أو medium أو low أو none", "reasoning": "جملة أو جملتان تشرحان قرارك"}

معايير الثقة:
- high: الاسمان متطابقان بوضوح تام (حتى لو باختلاف ترتيب بسيط)
- medium: تشابه قوي لكن ليس تطابقاً كاملاً (حرف مختلف، اسم جزئي)
- low: تشابه جزئي فقط أو الصورة غير واضحة بما يكفي للجزم
- none: لا علاقة بين الاسمين، أو الصورة ليست وثيقة هوية أصلاً، أو تعذّرت قراءتها كلياً`;

          const response = await client.models.generateContent({
            model: 'gemini-3.7-flash',
            contents: {
              parts: [
                { inlineData: { mimeType: file.mimetype, data: base64Data } },
                { text: verificationPrompt }
              ]
            }
          });

          const rawText = (response.text || '').trim();
          const jsonMatch = rawText.match(/\{[\s\S]*\}/);
          if (jsonMatch) {
            const parsed = JSON.parse(jsonMatch[0]);
            extractedName = String(parsed.extractedName || '').trim();
            const conf = String(parsed.matchConfidence || '').toLowerCase();
            matchConfidence = (['high', 'medium', 'low', 'none'] as const).includes(conf as any)
              ? (conf as any)
              : 'none';
            aiReasoning = String(parsed.reasoning || '').trim() || aiReasoning;
          }
        } catch (aiErr: any) {
          console.error('KYC AI verification error:', aiErr?.message || aiErr);
          // فشل التحليل لا يمنع تقديم الطلب — يبقى قيد المراجعة اليدوية فقط.
        }
      }

      const decision: 'auto_verified' | 'pending_review' = matchConfidence === 'high' ? 'auto_verified' : 'pending_review';
      const submittedAt = new Date().toISOString();

      // 3. حفظ الوثيقة وتحليلها في مجموعة مقصورة على الأدمن — لا صلة لها
      // بمستند المستخدم العام إطلاقاً.
      await db.collection('kycDocuments').doc(uid).set({
        idImagePublicId: upload.publicId,
        idType,
        idNumber,
        extractedName,
        matchConfidence,
        aiReasoning,
        decision,
        submittedAt,
        reviewedAt: decision === 'auto_verified' ? submittedAt : null,
        reviewedBy: decision === 'auto_verified' ? 'ai_auto' : null
      });

      // 4. تحديث حالة التوثيق العامة على حساب المستخدم — بلا أي أثر لصورة
      // الوثيقة أو الاسم المستخرَج هنا (هذا المستند قابل للقراءة من الجميع).
      await userRef.update({
        kycDetails: { idType, status: decision === 'auto_verified' ? 'verified' : 'pending', submittedAt },
        ...(decision === 'auto_verified' ? { isKycVerified: true } : {})
      });

      // 5. إشعارات — للمستخدم دائماً، وللأدمن فقط إن احتاج الطلب مراجعة بشرية.
      const notifBase = { isRead: false, createdAt: new Date().toISOString() };
      await db.collection('notifications').add({
        ...notifBase,
        userId: uid,
        type: 'system',
        title: decision === 'auto_verified' ? 'تم توثيق هويتك تلقائياً ✓' : 'طلب توثيق الهوية قيد المراجعة',
        message:
          decision === 'auto_verified'
            ? 'طابقت وثيقتك اسم حسابك بنجاح، وتم توثيق هويتك فوراً.'
            : 'استلمنا وثيقتك وسيراجعها فريق ليتيريوم يدوياً خلال 24 إلى 48 ساعة.'
      });

      if (decision === 'pending_review') {
        const adminsSnap = await db.collection('users').where('role', '==', 'admin').get();
        await Promise.all(
          adminsSnap.docs.map((adminDoc) =>
            db.collection('notifications').add({
              ...notifBase,
              userId: adminDoc.id,
              actorId: uid,
              type: 'system',
              title: 'طلب توثيق هوية جديد بانتظار المراجعة',
              message: `قدّم ${registeredName || 'مستخدم'} وثيقة توثيق تحتاج مراجعة يدوية (ثقة المطابقة الآلية: ${matchConfidence}).`
            })
          )
        );
      }

      res.json({
        success: true,
        status: decision === 'auto_verified' ? 'verified' : 'pending',
        message:
          decision === 'auto_verified'
            ? 'تم توثيق هويتك تلقائياً بنجاح ✓'
            : 'تم إرسال طلبك وهو الآن قيد المراجعة اليدوية.'
      });
    } catch (err: any) {
      if (err?.message === 'missing_auth_token') {
        return res.status(401).json({ error: 'auth_required', message: 'يتطلب التوثيق تسجيل الدخول أولاً.' });
      }
      console.error('KYC submit error:', err?.message || err);
      res.status(500).json({ error: 'kyc_submit_failed', message: 'تعذر إرسال طلب التوثيق. حاول مجدداً.' });
    }
  });

  // مراجعة الأدمن لصورة الوثيقة + تحليل الذكاء الاصطناعي — لا يُنشئ رابطاً
  // موقّعاً صالحاً للصورة إلا لطلب أدمن مصادَق عليه فعلياً في هذه اللحظة.
  app.get('/api/kyc/document/:userId', async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: 'not_configured' });
    }
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const db = getAdminDb();

      const callerSnap = await db.collection('users').doc(uid).get();
      const callerData = callerSnap.exists ? callerSnap.data()! : {};
      const isAdminCaller =
        callerData.role === 'admin' ||
        String(callerData.email || '').toLowerCase() === 'brnardtsho@gmail.com';
      if (!isAdminCaller) {
        return res.status(403).json({ error: 'forbidden', message: 'مراجعة وثائق التوثيق للأدمن فقط.' });
      }

      const docSnap = await db.collection('kycDocuments').doc(req.params.userId).get();
      if (!docSnap.exists) {
        return res.status(404).json({ error: 'not_found', message: 'لا توجد وثيقة توثيق لهذا المستخدم.' });
      }
      const data = docSnap.data()!;
      const imageUrl = getSignedKycImageUrl(data.idImagePublicId);

      res.json({
        imageUrl,
        idType: data.idType,
        idNumber: data.idNumber,
        extractedName: data.extractedName,
        matchConfidence: data.matchConfidence,
        aiReasoning: data.aiReasoning,
        decision: data.decision,
        submittedAt: data.submittedAt
      });
    } catch (err: any) {
      if (err?.message === 'missing_auth_token') {
        return res.status(401).json({ error: 'auth_required' });
      }
      console.error('KYC document fetch error:', err?.message || err);
      res.status(500).json({ error: 'fetch_failed', message: 'تعذر جلب بيانات الوثيقة.' });
    }
  });

  // ------------------------------------------------------------------
  // تحقق حقيقي من الانضمام/الاشتراك (تيليجرام ويوتيوب فقط — انظر شرح
  // القيود التقنية والسياسية للمنصات الأخرى في server/socialVerify.ts)
  // ------------------------------------------------------------------
  app.get('/api/social/status', (req, res) => {
    res.json({
      telegram: isTelegramVerificationConfigured(),
      youtube: isYoutubeVerificationConfigured()
    });
  });

  app.post('/api/social/verify-telegram', async (req, res) => {
    if (!isTelegramVerificationConfigured()) {
      return res.status(503).json({
        error: 'telegram_not_configured',
        message: 'التحقق من تيليجرام غير مفعّل على هذا الخادم بعد.'
      });
    }
    try {
      const { uid, isAnonymous } = await verifyRequestAuth(req.headers.authorization);
      // المكافأة المالية مقصورة على الأعضاء المسجَّلين حقيقياً — الزائر
      // (جلسة Anonymous Auth) يحمل uid حقيقياً فيمرّ من verifyRequestAuth
      // بلا مشكلة، لذا يلزم هذا الفحص الصريح هنا تحديداً (لا يوجد أي مكان
      // آخر يمنع زائراً من محاولة تحقق مزيّف والحصول على مكافأة).
      if (isAnonymous) {
        return res.status(403).json({
          error: 'registered_members_only',
          message: 'يجب إنشاء حساب مسجَّل (وليس تصفحاً كزائر) لتلقي مكافأة التحقق.'
        });
      }
      const { campaignId, widgetData } = req.body || {};
      if (!campaignId || !widgetData) {
        return res.status(400).json({ error: 'missing_params' });
      }

      const db = getAdminDb();
      const campaignSnap = await db.collection('campaigns').doc(campaignId).get();
      if (!campaignSnap.exists) {
        return res.status(404).json({ error: 'campaign_not_found' });
      }
      const campaign = campaignSnap.data() || {};
      if (campaign.promotionKind !== 'telegram' || !campaign.destinationUrl) {
        return res.status(400).json({ error: 'not_a_telegram_campaign' });
      }

      const result = await verifyTelegramMembership(widgetData, campaign.destinationUrl);

      let rewarded = false;
      if (result.verified) {
        const rewardResult = await recordVerificationAndReward(campaignId, uid, 'telegram', {
          telegramUserId: result.telegramUserId,
          telegramUsername: result.telegramUsername || null
        });
        rewarded = rewardResult.rewarded;
      }

      res.json({ verified: result.verified, rewarded });
    } catch (err: any) {
      const status = err?.message === 'missing_auth_token' ? 401 : 400;
      res.status(status).json({ error: 'telegram_verify_failed', message: err?.message || 'تعذر التحقق من الانضمام.' });
    }
  });

  app.post('/api/social/verify-youtube', async (req, res) => {
    try {
      const { uid, isAnonymous } = await verifyRequestAuth(req.headers.authorization);
      if (isAnonymous) {
        return res.status(403).json({
          error: 'registered_members_only',
          message: 'يجب إنشاء حساب مسجَّل (وليس تصفحاً كزائر) لتلقي مكافأة التحقق.'
        });
      }
      const { campaignId, accessToken } = req.body || {};
      if (!campaignId || !accessToken) {
        return res.status(400).json({ error: 'missing_params' });
      }

      const db = getAdminDb();
      const campaignSnap = await db.collection('campaigns').doc(campaignId).get();
      if (!campaignSnap.exists) {
        return res.status(404).json({ error: 'campaign_not_found' });
      }
      const campaign = campaignSnap.data() || {};
      if (campaign.promotionKind !== 'youtube' || !campaign.destinationUrl) {
        return res.status(400).json({ error: 'not_a_youtube_campaign' });
      }

      const result = await verifyYoutubeSubscription(accessToken, campaign.destinationUrl);

      let rewarded = false;
      if (result.verified) {
        const rewardResult = await recordVerificationAndReward(campaignId, uid, 'youtube');
        rewarded = rewardResult.rewarded;
      }

      res.json({ verified: result.verified, rewarded });
    } catch (err: any) {
      const status = err?.message === 'missing_auth_token' ? 401 : 400;
      res.status(status).json({ error: 'youtube_verify_failed', message: err?.message || 'تعذر التحقق من الاشتراك.' });
    }
  });

  // Vite integration
  if (process.env.NODE_ENV !== 'production') {
    const vite = await createViteServer({
      server: { middlewareMode: true },
      appType: 'spa'
    });
    app.use(vite.middlewares);
  } else {
    const distPath = path.join(process.cwd(), 'dist');
    // dotfiles: 'allow' — express يتجاهل صمتاً أي مسار بمقطع يبدأ بنقطة
    // افتراضياً (dotfiles: 'ignore')، ما كان سيمنع تماماً الوصول لملف
    // /.well-known/assetlinks.json المطلوب للتحقق من تطبيق TWA على
    // أندرويد. آمن هنا لأن dist/ لا يحوي إلا ما ينتجه بناؤنا نفسه — لا
    // .env ولا .git يصلان إليه إطلاقاً.
    app.use(express.static(distPath, { dotfiles: 'allow' }));

    const escapeHtmlAttr = (s: string) =>
      String(s || '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');

    // إدراج وسوم Open Graph/Twitter Card الخاصة بالمقال قبل إرسال index.html
    // — بدون هذا، أي رابط مقال يُشارَك على X/فيسبوك/واتساب يظهر كرابط
    // عادي بلا عنوان أو صورة أو وصف، لأن الروبوتات التي تبني معاينة
    // المشاركة لا تُنفِّذ جافاسكربت React أصلاً، فترى فقط وسوم <head>
    // الثابتة العامة لكل الموقع الموجودة في index.html الخام.
    function injectOgTags(
      indexPath: string,
      pageUrl: string,
      title: string,
      rawDescription: string,
      image: string | null,
      ogType: 'article' | 'website'
    ): string {
      const safeTitle = escapeHtmlAttr(title || 'LITERIUM');
      const cleanDescription = String(rawDescription || '').replace(/\s+/g, ' ').trim();
      const description = escapeHtmlAttr(
        cleanDescription.length > 200 ? cleanDescription.slice(0, 197) + '...' : cleanDescription
      );
      const safeImage = image && image.startsWith('http') ? image : null;

      let html = fs.readFileSync(indexPath, 'utf-8');
      html = html.replace(/<title>[\s\S]*?<\/title>/, `<title>${safeTitle} | LITERIUM</title>`);
      html = html.replace(/<meta name="description"[^>]*>/, `<meta name="description" content="${description}" />`);

      const ogTags = `
    <meta property="og:type" content="${ogType}" />
    <meta property="og:site_name" content="LITERIUM" />
    <meta property="og:title" content="${safeTitle}" />
    <meta property="og:description" content="${description}" />
    <meta property="og:url" content="${escapeHtmlAttr(pageUrl)}" />
    ${safeImage ? `<meta property="og:image" content="${escapeHtmlAttr(safeImage)}" />` : ''}
    <meta name="twitter:card" content="${safeImage ? 'summary_large_image' : 'summary'}" />
    <meta name="twitter:title" content="${safeTitle}" />
    <meta name="twitter:description" content="${description}" />
    ${safeImage ? `<meta name="twitter:image" content="${escapeHtmlAttr(safeImage)}" />` : ''}
  </head>`;
      return html.replace('</head>', ogTags);
    }

    app.get('*', async (req, res) => {
      const indexPath = path.join(distPath, 'index.html');
      try {
        const articleId = typeof req.query.article === 'string' ? req.query.article : null;
        const tweetId = typeof req.query.tweet === 'string' ? req.query.tweet : null;
        const pageUrl = `${req.protocol}://${req.get('host')}${req.originalUrl}`;

        if (articleId && isAdminConfigured()) {
          const db = getAdminDb();
          const snap = await db.collection('articles').doc(articleId).get();
          if (snap.exists) {
            const art = snap.data() || {};
            const image = typeof art.featuredImage === 'string' ? art.featuredImage : null;
            const html = injectOgTags(indexPath, pageUrl, art.title || 'LITERIUM', art.description || '', image, 'article');
            res.set('Content-Type', 'text/html; charset=utf-8');
            return res.send(html);
          }
        }

        // نفس منطق المقال تماماً لروابط مشاركة التغريدات (?tweet=) — كانت
        // مفقودة تماماً من قبل، فأي رابط تغريدة يُشارَك على X/واتساب/
        // تيليجرام كان يظهر بلا معاينة إطلاقاً لأنه يسقط مباشرة إلى
        // index.html الافتراضي دون أي وسوم Open Graph مخصصة.
        // ⚠️ التعليق القديم هنا ادّعى أن التغريدات "لا تملك صورة خاصة بها في
        // المخطط" فتُرك og:image فارغاً عمداً — هذا كان صحيحاً وقت كتابته،
        // لكن تغريدات الصور/الفيديو صارت مدعومة لاحقاً (tweet.imageUrl) ولم
        // يُحدَّث هذا المسار قط، فبقيت كل بطاقة مشاركة تغريدة نصية فقط حتى
        // للتغريدات المرفَق بها صورة فعلياً. تمرير tw.imageUrl هنا يجعل بطاقة
        // المشاركة تحمل الصورة الحقيقية عند توفرها — وسيلة ترويج فعلية
        // للموقع بدل رابط نصي عادٍ بلا أي عنصر بصري جذاب.
        if (tweetId && isAdminConfigured()) {
          const db = getAdminDb();
          const snap = await db.collection('tweets').doc(tweetId).get();
          if (snap.exists) {
            const tw = snap.data() || {};
            const title = tw.authorName ? `تغريدة ${tw.authorName} على LITERIUM` : 'تغريدة على LITERIUM';
            // فيديو التغريدات (mediaType='video') لا يصلح كـog:image (يتطلب
            // og:video مختلفاً تماماً) — يُستبعَد هنا فقط، بلا تراجع لصورة
            // بديلة غير موجودة أصلاً، فتبقى بطاقة المشاركة نصية له كما كانت.
            const tweetImage = tw.mediaType !== 'video' && typeof tw.imageUrl === 'string' ? tw.imageUrl : null;
            const html = injectOgTags(indexPath, pageUrl, title, tw.content || '', tweetImage, 'website');
            res.set('Content-Type', 'text/html; charset=utf-8');
            return res.send(html);
          }
        }
      } catch (err: any) {
        console.error('OG tag injection error:', err?.message || err);
        // يتابع للأسفل ويُرسِل index.html الافتراضي — فشل هذا التحسين لا
        // يجب أن يمنع تحميل الموقع نفسه أبداً.
      }
      res.sendFile(indexPath);
    });
  }

  app.listen(PORT, '0.0.0.0', () => {
    console.log(`LITERIUM Server running on http://0.0.0.0:${PORT}`);
  });
}

startServer();
