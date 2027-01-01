import type { Express, Request, Response } from 'express';
import type { DocumentReference } from 'firebase-admin/firestore';
import { createHash } from 'crypto';
import {
  FieldValue,
  getAdminDb,
  isAdminConfigured,
  verifyAdminRequest,
  verifyRequestAuth
} from './firebaseAdmin';
import { activeProvider } from './paymentProvider';
import { isNowPaymentsConfigured, isNowPaymentsIpnConfigured } from './nowPayments';
import { applySubscriptionUpgrade, SUBSCRIPTION_PLANS } from '../src/utils/aiQuota';
import { MIN_DEPOSIT_USD, MIN_PAYOUT_USD } from '../src/constants/payoutRules';

type FinanceMethod = {
  id: string;
  label: string;
  kind: 'manual' | 'gateway';
  instructions?: string;
  address?: string;
  url?: string;
  network?: string;
};

const TRON_ADDRESS = /^T[1-9A-HJ-NP-Za-km-z]{33}$/;
const TX_HASH = /^[0-9a-f]{64}$/i;
const USDT_TRC20_CONTRACT = 'a614f803b6fd780986a42c78ec9c7f77e6ded13c';
const TRANSFER_TOPIC = 'ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef';
const BASE58 = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz';

function isEnabled(name: string): boolean {
  return String(process.env[name] || '').trim().toLowerCase() === 'true';
}

function safeHttpsUrl(value: string | undefined): string {
  const raw = String(value || '').trim();
  try {
    const url = new URL(raw);
    return url.protocol === 'https:' ? url.toString() : '';
  } catch {
    return '';
  }
}

function roundedUsd(value: unknown): number | null {
  const n = Number(value);
  if (!Number.isFinite(n) || n <= 0 || n > 50000) return null;
  const rounded = Math.round(n * 100) / 100;
  return Math.abs(rounded - n) < 0.000001 ? rounded : null;
}

function idempotencyDocId(uid: string, key: string): string {
  const digest = createHash('sha256').update(key).digest('hex');
  return `${uid}_${digest}`;
}

function cleanIdempotencyKey(req: Request): string {
  const bodyKey = String(req.body?.idempotencyKey || '');
  const headerKey = String(req.header('Idempotency-Key') || '');
  const key = (headerKey || bodyKey).trim();
  return /^[A-Za-z0-9_-]{16,100}$/.test(key) ? key : '';
}

function decodeTronAddress(hex20: string): string {
  const clean = String(hex20 || '').replace(/^0x/i, '').replace(/^41(?=[0-9a-f]{40}$)/i, '').toLowerCase();
  if (!/^[0-9a-f]{40}$/.test(clean)) return '';
  const payload = Buffer.concat([Buffer.from([0x41]), Buffer.from(clean, 'hex')]);
  const sha = (value: Buffer) => createHash('sha256').update(value).digest();
  const checksum = sha(sha(payload)).subarray(0, 4);
  const bytes = Buffer.concat([payload, checksum]);
  let n = BigInt(`0x${bytes.toString('hex')}`);
  let out = '';
  while (n > 0n) {
    out = BASE58[Number(n % 58n)] + out;
    n /= 58n;
  }
  for (const byte of bytes) {
    if (byte === 0) out = '1' + out;
    else break;
  }
  return out;
}

type Trc20Verification =
  | { status: 'verified'; amount: number; blockTimeMs?: number; from: string }
  | { status: 'pending'; reason: string }
  | { status: 'invalid'; reason: string };

async function tronPost(path: string, body: unknown): Promise<any> {
  const response = await fetch(`https://api.trongrid.io${path}`, {
    method: 'POST',
    headers: { 'content-type': 'application/json', accept: 'application/json' },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(15000)
  });
  if (!response.ok) throw new Error(`TronGrid HTTP ${response.status}`);
  return response.json();
}

/**
 * Confirms the actual USDT-TRC20 Transfer event on TRON, not a user-supplied
 * explorer URL or screenshot. Only a solidified receipt can be credited.
 */
async function verifyUsdtTrc20(hashInput: string, recipient: string, expectedUsd: number, createdAt?: string): Promise<Trc20Verification> {
  const hash = String(hashInput || '').trim().toLowerCase().replace(/^0x/, '');
  if (!TX_HASH.test(hash)) return { status: 'invalid', reason: 'رقم معاملة TRON غير صالح؛ يجب أن يتكون من 64 خانة hex.' };
  if (!TRON_ADDRESS.test(recipient)) return { status: 'invalid', reason: 'عنوان استقبال USDT-TRC20 غير مضبوط على الخادم.' };

  const [solid, full] = await Promise.all([
    tronPost('/walletsolidity/gettransactioninfobyid', { value: hash }).catch(() => null),
    tronPost('/wallet/gettransactioninfobyid', { value: hash }).catch(() => null)
  ]);

  const info = solid && solid.id ? solid : full;
  if (!info || !info.id) return { status: 'pending', reason: 'لم تظهر المعاملة على الشبكة بعد؛ أعد التحقق لاحقاً.' };
  if (!solid || !solid.id) return { status: 'pending', reason: 'ظهرت المعاملة لكنها لم تصل بعد إلى تأكيد الشبكة النهائي.' };
  if (String(info.result || '').toUpperCase() === 'FAILED' || String(info.receipt?.result || '').toUpperCase() !== 'SUCCESS') {
    return { status: 'invalid', reason: 'فشلت معاملة التحويل على شبكة TRON.' };
  }

  const logs: any[] = Array.isArray(info.log) ? info.log : [];
  const transfers = logs.filter((log) =>
    String(log?.address || '').toLowerCase().replace(/^41/, '') === USDT_TRC20_CONTRACT &&
    Array.isArray(log?.topics) &&
    String(log.topics[0] || '').toLowerCase() === TRANSFER_TOPIC &&
    log.topics.length >= 3
  );

  const matching = transfers
    .map((log) => ({
      from: decodeTronAddress(String(log.topics[1] || '').slice(-40)),
      to: decodeTronAddress(String(log.topics[2] || '').slice(-40)),
      atomic: /^[0-9a-f]+$/i.test(String(log.data || '')) ? BigInt(`0x${String(log.data)}`) : 0n
    }))
    .filter((item) => item.to === recipient && item.atomic > 0n);

  if (matching.length === 0) return { status: 'invalid', reason: 'لم نعثر على تحويل USDT-TRC20 إلى عنوان ليتيريوم المحدد داخل هذه المعاملة.' };
  const atomic = matching.reduce((sum, item) => sum + item.atomic, 0n);
  const amount = Number(atomic) / 1_000_000;
  if (amount + 0.000001 < expectedUsd) {
    return { status: 'invalid', reason: `المبلغ الواصل ${amount.toFixed(6)} USDT أقل من المبلغ المطلوب ${expectedUsd.toFixed(2)} USDT.` };
  }

  const blockTimeMs = Number(info.blockTimeStamp || 0) || undefined;
  const requestTime = createdAt ? new Date(createdAt).getTime() : 0;
  if (requestTime > 0 && blockTimeMs && blockTimeMs < requestTime - 120000) {
    return { status: 'invalid', reason: 'المعاملة أقدم من طلب الإيداع الحالي.' };
  }

  return { status: 'verified', amount, blockTimeMs, from: matching[0].from };
}

function configuredDepositMethods(): FinanceMethod[] {
  const methods: FinanceMethod[] = [];
  const trc20Address = String(process.env.LITERIUM_USDT_TRC20_ADDRESS || '').trim();
  if (TRON_ADDRESS.test(trc20Address)) {
    methods.push({
      id: 'usdt_crypto',
      label: 'USDT — شبكة TRON (TRC20)',
      kind: 'manual',
      network: 'TRC20',
      address: trc20Address,
      instructions: 'أرسل USDT على شبكة TRON / TRC20 فقط إلى العنوان المعروض، ثم أدخل TxID. لا ترسل USDT على BEP20 أو ERC20 إلى هذا العنوان.'
    });
  }

  const bankDetails = String(process.env.LITERIUM_BANK_TRANSFER_DETAILS || '').trim();
  if (bankDetails) methods.push({ id: 'bank_wire', label: 'تحويل بنكي', kind: 'manual', instructions: bankDetails });

  const paypalUrl = safeHttpsUrl(process.env.LITERIUM_PAYPAL_PAYMENT_URL);
  if (paypalUrl) methods.push({ id: 'paypal', label: 'PayPal', kind: 'manual', url: paypalUrl, instructions: 'أكمل الدفع عبر رابط PayPal ثم أدخل رقم العملية أو مرجع الدفع.' });

  const payoneerUrl = safeHttpsUrl(process.env.LITERIUM_PAYONEER_PAYMENT_URL);
  if (payoneerUrl) methods.push({ id: 'payoneer', label: 'Payoneer', kind: 'manual', url: payoneerUrl, instructions: 'أكمل الدفع عبر رابط Payoneer ثم أدخل رقم العملية أو مرجع الدفع.' });
  return methods;
}

function configuredPayoutMethods(): FinanceMethod[] {
  const methods: FinanceMethod[] = [];
  if (isEnabled('LITERIUM_MANUAL_USDT_PAYOUTS_ENABLED')) {
    methods.push({ id: 'usdt_crypto', label: 'USDT — TRC20 (مراجعة وتحويل يدوي)', kind: 'manual', network: 'TRC20', instructions: 'أدخل عنوان TRON / TRC20 صحيحاً لاستلام USDT.' });
  }
  if (isEnabled('LITERIUM_MANUAL_BANK_PAYOUTS_ENABLED')) {
    methods.push({ id: 'bank_wire', label: 'تحويل بنكي', kind: 'manual', instructions: 'أدخل بيانات الحساب البنكي / IBAN لاستلام الحوالة.' });
  }
  if (isEnabled('LITERIUM_MANUAL_PAYPAL_PAYOUTS_ENABLED')) {
    methods.push({ id: 'paypal', label: 'PayPal', kind: 'manual', instructions: 'أدخل البريد أو معرّف حساب PayPal.' });
  }
  if (isEnabled('LITERIUM_MANUAL_PAYONEER_PAYOUTS_ENABLED')) {
    methods.push({ id: 'payoneer', label: 'Payoneer', kind: 'manual', instructions: 'أدخل البريد أو بيانات حساب Payoneer.' });
  }
  return methods;
}

export function getLiteriumPaymentMethods() {
  const stripeReady = activeProvider.isConfigured() && !!process.env.STRIPE_WEBHOOK_SECRET && isAdminConfigured();
  const cryptoReady = isNowPaymentsConfigured() && isNowPaymentsIpnConfigured() && isAdminConfigured();
  const deposits = configuredDepositMethods();
  const payouts = configuredPayoutMethods();

  return {
    deposit: {
      manual: deposits,
      automated: [
        ...(stripeReady ? [{ id: 'stripe_card', label: 'بطاقة بنكية عبر Stripe', kind: 'gateway' as const }] : []),
        ...(cryptoReady ? [{ id: 'nowpayments_crypto', label: 'عملات رقمية عبر NOWPayments', kind: 'gateway' as const }] : []),
        ...(cryptoReady ? [{ id: 'card_bridge', label: 'بطاقة عبر وسيط Guardarian إلى USDT-TRC20', kind: 'gateway' as const }] : [])
      ]
    },
    payout: {
      manual: payouts,
      automated: stripeReady ? [{ id: 'stripe_connect', label: 'سحب بنكي عبر Stripe Connect', kind: 'gateway' as const }] : []
    },
    minimums: { depositUsd: MIN_DEPOSIT_USD, payoutUsd: MIN_PAYOUT_USD },
    currency: 'USD'
  };
}

function sendAuthError(res: Response, error: unknown): boolean {
  const message = error instanceof Error ? error.message : String(error || '');
  if (message === 'missing_auth_token' || message === 'admin_auth_required') {
    res.status(401).json({ error: 'auth_required', message: 'يرجى تسجيل الدخول بحساب صالح.' });
    return true;
  }
  if (message === 'admin_required') {
    res.status(403).json({ error: 'admin_required', message: 'هذا الإجراء مخصص لإدارة المنصة.' });
    return true;
  }
  return false;
}

async function createMoneyRequest(req: Request, res: Response, kind: 'deposit' | 'payout') {
  if (!isAdminConfigured()) {
    return res.status(503).json({ error: 'finance_not_configured', message: 'الخدمة المالية غير مهيأة على الخادم.' });
  }
  try {
    const identity = await verifyRequestAuth(req.headers.authorization);
    if (identity.isAnonymous) return res.status(403).json({ error: 'account_required', message: 'يجب استخدام حساب مسجل لإجراء معاملة مالية.' });

    const amount = roundedUsd(req.body?.amount);
    const method = String(req.body?.method || '').trim();
    const idempotencyKey = cleanIdempotencyKey(req);
    if (!amount || amount < (kind === 'deposit' ? MIN_DEPOSIT_USD : MIN_PAYOUT_USD)) {
      return res.status(400).json({ error: 'invalid_amount', message: `الحد الأدنى ${kind === 'deposit' ? MIN_DEPOSIT_USD : MIN_PAYOUT_USD}$ والمبلغ بحد أقصى 50,000$ وبمنزلتين عشريتين.` });
    }
    if (!idempotencyKey) {
      return res.status(400).json({ error: 'idempotency_key_required', message: 'تعذر تحديد الطلب بشكل آمن. أعد المحاولة من التطبيق.' });
    }

    const methods = kind === 'deposit' ? configuredDepositMethods() : configuredPayoutMethods();
    if (!methods.some((item) => item.id === method)) {
      return res.status(409).json({ error: 'payment_method_unavailable', message: 'طريقة الدفع المحددة غير مفعّلة حالياً. حدّث الصفحة لاختيار الطرق المتاحة.' });
    }

    const reference = String(req.body?.reference || '').trim().slice(0, 200);
    const destination = String(req.body?.destination || '').trim().slice(0, 500);
    if (kind === 'deposit' && !reference) {
      return res.status(400).json({ error: 'payment_reference_required', message: 'أدخل رقم العملية أو مرجع التحويل بعد الدفع.' });
    }
    if (kind === 'deposit' && method === 'usdt_crypto' && !TX_HASH.test(reference.replace(/^0x/i, ''))) {
      return res.status(400).json({ error: 'invalid_txid', message: 'أدخل TxID صحيحاً لمعاملة TRON مكوّناً من 64 خانة hex.' });
    }
    if (kind === 'payout' && !destination) {
      return res.status(400).json({ error: 'payout_destination_required', message: 'أدخل عنوان المحفظة أو بيانات الاستلام.' });
    }
    if (kind === 'payout' && method === 'usdt_crypto' && !TRON_ADDRESS.test(destination)) {
      return res.status(400).json({ error: 'invalid_tron_address', message: 'أدخل عنوان TRON / TRC20 صحيحاً.' });
    }

    const db = getAdminDb();
    const requestCollection = kind === 'deposit' ? 'depositRequests' : 'payoutRequests';
    const requestRef = db.collection(requestCollection).doc();
    const markerRef = db.collection('financeIdempotency').doc(idempotencyDocId(identity.uid, idempotencyKey));
    const userRef = db.collection('users').doc(identity.uid);
    const createdAt = new Date().toISOString();
    const payloadHash = createHash('sha256').update(JSON.stringify({
      kind, amount, method, reference, destination
    })).digest('hex');
    const response = await db.runTransaction(async (tx): Promise<{ requestId: string; duplicate: boolean; status: string }> => {
      const markerSnap = await tx.get(markerRef);
      if (markerSnap.exists) {
        const marker = markerSnap.data() || {};
        if (marker.kind !== kind || marker.userId !== identity.uid ||
          (marker.payloadHash && marker.payloadHash !== payloadHash)
        ) throw new Error('idempotency_conflict');
        const existingRequestId = String(marker.requestId || '');
        if (!existingRequestId) throw new Error('idempotency_request_missing');
        const existingRef = db.collection(requestCollection).doc(existingRequestId);
        const existingSnap = await tx.get(existingRef);
        if (!existingSnap.exists) throw new Error('idempotency_request_missing');
        return {
          requestId: existingRequestId,
          duplicate: true,
          status: String(existingSnap.data()?.status || 'pending')
        };
      }

      const userSnap = await tx.get(userRef);
      if (!userSnap.exists) throw new Error('user_not_found');
      const userData = userSnap.data() || {};

      const requestData: Record<string, unknown> = {
        userId: identity.uid,
        amount,
        currency: 'USD',
        method,
        status: 'pending',
        createdAt,
        idempotencyKeyHash: createHash('sha256').update(idempotencyKey).digest('hex'),
        ...(kind === 'deposit' ? { reference } : { destination, reservedAmount: amount, balanceReserved: true })
      };

      if (kind === 'payout') {
        if (userData.kycDetails?.status !== 'verified' && userData.isKycVerified !== true) {
          throw new Error('kyc_required');
        }
        const available = Number(userData.availableBalance || 0);
        if (!Number.isFinite(available) || available < amount) throw new Error('insufficient_balance');
        tx.update(userRef, { availableBalance: FieldValue.increment(-amount) });
        tx.set(db.collection('financeLedger').doc(`payout_reserve_${requestRef.id}`), {
          userId: identity.uid, requestId: requestRef.id, kind: 'PAYOUT_RESERVED',
          amount, currency: 'USD', direction: 'debit', method, status: 'reserved',
          description: 'حجز مبلغ طلب السحب عند تقديم الطلب', createdAt
        });
      }

      tx.create(requestRef, requestData);
      tx.create(markerRef, { userId: identity.uid, kind, requestId: requestRef.id, payloadHash, createdAt });
      tx.set(db.collection('notifications').doc(), {
        userId: identity.uid,
        type: kind === 'deposit' ? 'system' : 'withdrawal',
        title: kind === 'deposit' ? '📥 تم استلام طلب الإيداع' : '📤 تم حجز مبلغ طلب السحب',
        message: kind === 'deposit'
          ? `استلمنا طلب إيداع ${amount.toFixed(2)}$ عبر ${method}. لن يُضاف الرصيد قبل التحقق من وصول الدفعة.`
          : `تم حجز ${amount.toFixed(2)}$ من أرباحك المتاحة لطلب السحب. سيظهر القرار في سجل العمليات.`,
        isRead: false,
        createdAt
      });
      return { requestId: requestRef.id, duplicate: false, status: 'pending' };
    });
    if (!response) return res.status(500).json({ error: 'request_failed' });
    return res.status(response.duplicate ? 200 : 201).json(response);
  } catch (error) {
    if (sendAuthError(res, error)) return;
    const message = error instanceof Error ? error.message : '';
    if (message === 'idempotency_conflict') return res.status(409).json({ error: message, message: 'مفتاح الطلب مستخدم لعملية مالية مختلفة.' });
    if (message === 'kyc_required') return res.status(403).json({ error: message, message: 'يجب إكمال التحقق من الهوية قبل السحب.' });
    if (message === 'insufficient_balance') return res.status(409).json({ error: message, message: 'الرصيد المتاح أقل من المبلغ المطلوب؛ لم يتم إنشاء طلب أو حجز مبلغ.' });
    if (message === 'user_not_found') return res.status(404).json({ error: message });
    console.error(`Manual ${kind} request failed:`, message);
    return res.status(500).json({ error: 'finance_request_failed', message: 'تعذر تسجيل الطلب المالي. لم يتم اعتماد أي مبلغ؛ حاول مجدداً بنفس الطلب.' });
  }
}

async function finalizeDeposit(
  requestId: string,
  verification: Trc20Verification | null,
  reviewedBy: string,
  source: 'user_verification' | 'admin_review'
): Promise<{ ok: boolean; duplicate?: boolean; reason?: string }> {
  const db = getAdminDb();
  const requestRef = db.collection('depositRequests').doc(requestId);
  const now = new Date().toISOString();
  const auditRef = db.collection('financeAudit').doc();
  const settlementActor = source === 'user_verification' ? 'system:trc20-verifier' : reviewedBy;
  let result: { ok: boolean; duplicate?: boolean; reason?: string } = { ok: false };
  let verifiedUsdtAmount: number | null = null;
  let verifiedUsdtBlockTimeMs: number | null = null;

  await db.runTransaction(async (tx) => {
    const requestSnap = await tx.get(requestRef);
    if (!requestSnap.exists) { result = { ok: false, reason: 'request_not_found' }; return; }
    const request = requestSnap.data() || {};
    if (request.status === 'approved') { result = { ok: true, duplicate: true }; return; }
    if (request.status !== 'pending') { result = { ok: false, reason: 'request_not_pending' }; return; }

    const userId = String(request.userId || '');
    const requestedAmount = Number(request.amount || 0);
    if (!userId || !Number.isFinite(requestedAmount) || requestedAmount <= 0) { result = { ok: false, reason: 'invalid_request' }; return; }
    const userRef = db.collection('users').doc(userId);
    const ledgerRef = db.collection('financeLedger').doc(`deposit_${requestId}`);
    const userSnap = await tx.get(userRef);
    const ledgerSnap = await tx.get(ledgerRef);

    let hashClaimRef: DocumentReference | null = null;
    let hashClaimExists = false;
    if (request.method === 'usdt_crypto') {
      const hash = String(request.reference || '').trim().toLowerCase().replace(/^0x/, '');
      if (!verification || verification.status !== 'verified' || !TX_HASH.test(hash)) {
        result = { ok: false, reason: 'chain_verification_required' }; return;
      }
      verifiedUsdtAmount = verification.amount;
      verifiedUsdtBlockTimeMs = verification.blockTimeMs || null;
      hashClaimRef = db.collection('paymentHashClaims').doc(hash);
      const claimSnap = await tx.get(hashClaimRef);
      hashClaimExists = claimSnap.exists;
      if (claimSnap.exists && String(claimSnap.data()?.requestId || '') !== requestId) {
        result = { ok: false, reason: 'transaction_hash_already_used' }; return;
      }
    }

    if (!userSnap.exists) { result = { ok: false, reason: 'user_not_found' }; return; }
    if (ledgerSnap.exists) { result = { ok: false, reason: 'ledger_conflict' }; return; }

    // For USDT-TRC20, credit the confirmed on-chain amount, not merely the
    // requested amount. This preserves any verified overpayment for the user
    // and records the requested/actual difference in the immutable ledger.
    const creditAmount = request.method === 'usdt_crypto' && verification?.status === 'verified'
      ? Math.round(verification.amount * 1_000_000) / 1_000_000
      : requestedAmount;
    if (!Number.isFinite(creditAmount) || creditAmount < requestedAmount) {
      result = { ok: false, reason: 'verified_amount_below_request' }; return;
    }

    // Do not claim a transaction hash until every other settlement precondition
    // has passed. Firestore commits writes even when the callback returns a
    // business-level failure result, so staging this earlier could strand a
    // valid TXID without crediting the user's wallet.
    if (hashClaimRef && !hashClaimExists) {
      tx.create(hashClaimRef, { requestId, userId, method: 'usdt_crypto', createdAt: now });
    }

    tx.update(userRef, { walletBalance: FieldValue.increment(creditAmount) });
    tx.update(requestRef, {
      status: 'approved',
      reviewedAt: now,
      reviewedBy: settlementActor,
      ...(source === 'user_verification' ? { verifiedByUserId: reviewedBy } : {}),
      ...(request.method === 'usdt_crypto' && verification ? {
        chainVerified: true,
        verifiedAmount: creditAmount,
        overpaymentAmount: Math.max(0, Number((creditAmount - requestedAmount).toFixed(6))),
        verifiedAt: now,
        providerRef: String(request.reference || '').trim().toLowerCase().replace(/^0x/, ''),
        chainBlockTimeMs: verifiedUsdtBlockTimeMs
      } : {})
    });
    tx.create(ledgerRef, {
      userId, requestId, kind: 'DEPOSIT_CREDIT', amount: creditAmount, requestedAmount, 
      overpaymentAmount: Math.max(0, Number((creditAmount - requestedAmount).toFixed(6))),
      currency: 'USD',
      direction: 'credit', method: String(request.method || ''), status: 'completed',
      providerRef: request.method === 'usdt_crypto' ? String(request.reference || '').trim() : String(request.reference || ''),
      source, performedBy: settlementActor,
      ...(source === 'user_verification' ? { verifiedByUserId: reviewedBy } : {}),
      createdAt: now
    });
    tx.create(auditRef, {
      userId, requestId, collection: 'depositRequests', action: 'approved',
      amount: creditAmount, requestedAmount, method: request.method,
      performedBy: settlementActor,
      ...(source === 'user_verification' ? { verifiedByUserId: reviewedBy } : {}),
      createdAt: now
    });
    tx.set(db.collection('notifications').doc(), {
      userId, type: 'system', title: '💰 تم اعتماد إيداعك وإضافة الرصيد',
      message: `تم التحقق من إيداع ${creditAmount.toFixed(2)}$ وإضافته إلى محفظتك.`,
      isRead: false, createdAt: now
    });
    result = { ok: true, duplicate: false };
  });
  return result;
}

async function reviewMoneyRequest(req: Request, res: Response) {
  if (!isAdminConfigured()) return res.status(503).json({ error: 'finance_not_configured' });
  try {
    const admin = await verifyAdminRequest(req.headers.authorization);
    const collectionName = String(req.body?.collectionName || '');
    const requestId = String(req.body?.requestId || '').trim();
    const status = String(req.body?.status || '');
    const adminNote = String(req.body?.adminNote || '').trim().slice(0, 500);
    const providerRef = String(req.body?.providerRef || '').trim().slice(0, 200);
    if (collectionName === 'payoutRequests' && status === 'paid' && !providerRef) {
      return res.status(400).json({ error: 'payout_reference_required', message: 'أدخل مرجع التحويل الفعلي قبل تسجيل السحب كمدفوع.' });
    }
    if (!['depositRequests', 'payoutRequests'].includes(collectionName) || !requestId || !['approved', 'rejected', 'paid'].includes(status)) {
      return res.status(400).json({ error: 'invalid_review_request' });
    }
    if (collectionName === 'depositRequests' && status === 'paid') return res.status(400).json({ error: 'invalid_deposit_transition' });

    const db = getAdminDb();
    const requestRef = db.collection(collectionName).doc(requestId);
    const existing = await requestRef.get();
    if (!existing.exists) return res.status(404).json({ error: 'request_not_found' });
    const requestData = existing.data() || {};

    if (collectionName === 'depositRequests' && status === 'approved') {
      let verification: Trc20Verification | null = null;
      if (requestData.method === 'usdt_crypto') {
        const address = String(process.env.LITERIUM_USDT_TRC20_ADDRESS || '').trim();
        try {
          verification = await verifyUsdtTrc20(String(requestData.reference || ''), address, Number(requestData.amount), String(requestData.createdAt || ''));
        } catch (e) {
          return res.status(503).json({ error: 'chain_verification_unavailable', message: 'تعذر الاتصال بشبكة TRON الآن. بقي الطلب معلّقاً ولم يتغير الرصيد.' });
        }
        if (verification.status !== 'verified') {
          return res.status(409).json({ error: 'chain_verification_not_complete', message: verification.reason });
        }
      }
      const result = await finalizeDeposit(requestId, verification, admin.uid, 'admin_review');
      if (!result.ok) return res.status(409).json({ error: result.reason || 'deposit_review_failed' });
      return res.json({ ok: true, duplicate: !!result.duplicate, status: 'approved' });
    }

    const auditRef = db.collection('financeAudit').doc();
    const now = new Date().toISOString();
    let result: { ok: boolean; duplicate?: boolean; reason?: string } = { ok: false };
    await db.runTransaction(async (tx) => {
      const requestSnap = await tx.get(requestRef);
      if (!requestSnap.exists) { result = { ok: false, reason: 'request_not_found' }; return; }
      const request = requestSnap.data() || {};
      const currentStatus = String(request.status || 'pending');
      if (currentStatus === status) { result = { ok: true, duplicate: true }; return; }

      if (collectionName === 'payoutRequests') {
        const allowed = status === 'approved'
          ? currentStatus === 'pending'
          : status === 'paid'
            ? currentStatus === 'pending' || currentStatus === 'approved'
            : (currentStatus === 'pending' || currentStatus === 'approved');
        if (!allowed) { result = { ok: false, reason: 'invalid_status_transition' }; return; }

        const userId = String(request.userId || '');
        const amount = Number(request.amount || 0);
        if (!userId || !Number.isFinite(amount) || amount <= 0) { result = { ok: false, reason: 'invalid_request' }; return; }
        const userRef = db.collection('users').doc(userId);
        const userSnap = await tx.get(userRef);
        if (!userSnap.exists) { result = { ok: false, reason: 'user_not_found' }; return; }
        const hadReservation = request.balanceReserved === true;
        const reservedAmount = Number(request.reservedAmount || 0);
        if (hadReservation && Math.abs(reservedAmount - amount) > 0.000001) {
          result = { ok: false, reason: 'reservation_amount_mismatch' }; return;
        }
        const reserved = hadReservation && Math.abs(reservedAmount - amount) <= 0.000001;

        if (status === 'paid' && !reserved) {
          const available = Number(userSnap.data()?.availableBalance || 0);
          if (available < amount) { result = { ok: false, reason: 'insufficient_balance_for_legacy_payout' }; return; }
          tx.update(userRef, { availableBalance: FieldValue.increment(-amount) });
          tx.create(db.collection('financeLedger').doc(`payout_legacy_paid_${requestId}`), {
            userId, requestId, kind: 'PAYOUT_PAID_LEGACY_DEBIT', amount, currency: 'USD',
            direction: 'debit', method: String(request.method || ''), status: 'completed',
            performedBy: admin.uid, createdAt: now
          });
        }

        if (status === 'rejected' && reserved) {
          tx.update(userRef, { availableBalance: FieldValue.increment(amount) });
          tx.create(db.collection('financeLedger').doc(`payout_refund_${requestId}`), {
            userId, requestId, kind: 'PAYOUT_RESERVATION_REFUND', amount, currency: 'USD',
            direction: 'credit', method: String(request.method || ''), status: 'completed',
            performedBy: admin.uid, createdAt: now
          });
        }

        tx.update(requestRef, {
          status,
          reviewedAt: now,
          reviewedBy: admin.uid,
          ...(adminNote ? { adminNote } : {}),
          ...(status === 'paid' ? { paidAt: now, paidBy: admin.uid, providerRef } : {}),
          ...(status === 'rejected' && reserved ? { balanceReserved: false, reserveStatus: 'refunded' } : {})
        });
        if (status === 'paid') {
          tx.create(db.collection('financeLedger').doc(`payout_settled_${requestId}`), {
            userId, requestId, kind: 'PAYOUT_SETTLED', amount, currency: 'USD',
            direction: 'settlement', method: String(request.method || ''), providerRef,
            status: 'completed', performedBy: admin.uid, createdAt: now
          });
        }
      } else {
        if (currentStatus !== 'pending' || !['approved', 'rejected'].includes(status)) {
          result = { ok: false, reason: 'invalid_status_transition' }; return;
        }
        if (status === 'rejected') {
          tx.update(requestRef, { status, reviewedAt: now, reviewedBy: admin.uid, ...(adminNote ? { adminNote } : {}) });
          const userId = String(request.userId || '');
          tx.set(db.collection('notifications').doc(), {
            userId, type: 'system', title: '❌ تم رفض طلب الإيداع',
            message: adminNote || 'تعذر اعتماد طلب الإيداع. تواصل مع الدعم عند الحاجة.',
            isRead: false, createdAt: now
          });
        } else {
          // Deposit approval is handled above because it must credit walletBalance exactly once.
          result = { ok: false, reason: 'deposit_approval_requires_credit_path' }; return;
        }
      }

      tx.create(auditRef, {
        userId: String(request.userId || ''), requestId, collection: collectionName,
        action: status, amount: Number(request.amount || 0), method: String(request.method || ''),
        adminNote, performedBy: admin.uid, createdAt: now
      });
      if (collectionName === 'payoutRequests') {
        tx.set(db.collection('notifications').doc(), {
          userId: String(request.userId || ''),
          type: 'withdrawal',
          title: status === 'approved' ? '✅ تمت الموافقة على طلب السحب' : status === 'paid' ? '💸 تم تنفيذ طلب السحب' : '❌ تم رفض طلب السحب',
          message: status === 'approved'
            ? 'تمت الموافقة على طلب السحب. ستصلك حالة التحويل بعد التنفيذ.'
            : status === 'paid'
              ? `تم تسجيل تحويل ${Number(request.amount || 0).toFixed(2)}$ كمدفوع. احتفظ بمرجع التحويل إن وُجد.`
              : adminNote || 'تم رفض طلب السحب وإرجاع المبلغ المحجوز إلى رصيدك المتاح.',
          isRead: false, createdAt: now
        });
      }
      result = { ok: true, duplicate: false };
    });
    if (!result.ok) return res.status(409).json({ error: result.reason || 'finance_review_failed' });
    return res.json({ ok: true, duplicate: !!result.duplicate, status });
  } catch (error) {
    if (sendAuthError(res, error)) return;
    console.error('Finance review failed:', error instanceof Error ? error.message : error);
    return res.status(500).json({ error: 'finance_review_failed', message: 'تعذر تحديث الطلب المالي. لم يُعتمد أي تحويل خارج الخادم.' });
  }
}

async function verifyUserUsdtDeposit(req: Request, res: Response) {
  if (!isAdminConfigured()) return res.status(503).json({ error: 'finance_not_configured' });
  try {
    const identity = await verifyRequestAuth(req.headers.authorization);
    if (identity.isAnonymous) return res.status(403).json({ error: 'account_required' });
    const requestId = String(req.body?.requestId || '').trim();
    if (!requestId) return res.status(400).json({ error: 'request_id_required' });
    const db = getAdminDb();
    const requestRef = db.collection('depositRequests').doc(requestId);
    const snap = await requestRef.get();
    if (!snap.exists) return res.status(404).json({ error: 'request_not_found' });
    const request = snap.data() || {};
    if (String(request.userId || '') !== identity.uid) return res.status(403).json({ error: 'forbidden' });
    if (request.method !== 'usdt_crypto') return res.status(400).json({ error: 'not_a_trc20_request' });
    if (request.status === 'approved') return res.json({ ok: true, duplicate: true, status: 'approved' });
    if (request.status !== 'pending') return res.status(409).json({ error: 'request_not_pending' });

    let verification: Trc20Verification;
    try {
      verification = await verifyUsdtTrc20(
        String(request.reference || ''),
        String(process.env.LITERIUM_USDT_TRC20_ADDRESS || '').trim(),
        Number(request.amount),
        String(request.createdAt || '')
      );
    } catch {
      return res.status(503).json({ error: 'chain_verification_unavailable', message: 'تعذر الاتصال بشبكة TRON الآن. أعد المحاولة لاحقاً؛ لم يُضف أي رصيد.' });
    }
    if (verification.status === 'pending') return res.status(202).json({ ok: false, status: 'pending', message: verification.reason });
    if (verification.status === 'invalid') return res.status(400).json({ error: 'chain_payment_invalid', message: verification.reason });

    const result = await finalizeDeposit(requestId, verification, identity.uid, 'user_verification');
    if (!result.ok) return res.status(409).json({ error: result.reason || 'deposit_credit_failed' });
    return res.json({ ok: true, duplicate: !!result.duplicate, status: 'approved' });
  } catch (error) {
    if (sendAuthError(res, error)) return;
    console.error('USDT deposit verification failed:', error instanceof Error ? error.message : error);
    return res.status(500).json({ error: 'deposit_verification_failed' });
  }
}

async function reviewSubscriptionRequest(req: Request, res: Response) {
  if (!isAdminConfigured()) return res.status(503).json({ error: 'finance_not_configured' });
  try {
    const admin = await verifyAdminRequest(req.headers.authorization);
    const requestId = String(req.body?.requestId || '').trim();
    const status = String(req.body?.status || '');
    const adminNote = String(req.body?.adminNote || '').trim().slice(0, 500);
    if (!requestId || !['approved', 'rejected'].includes(status)) {
      return res.status(400).json({ error: 'invalid_subscription_review' });
    }

    const db = getAdminDb();
    const requestRef = db.collection('purchaseRequests').doc(requestId);
    const now = new Date().toISOString();
    let result: { ok: boolean; duplicate?: boolean; reason?: string } = { ok: false };

    await db.runTransaction(async (tx) => {
      const requestSnap = await tx.get(requestRef);
      if (!requestSnap.exists) { result = { ok: false, reason: 'request_not_found' }; return; }
      const request = requestSnap.data() || {};
      const articleId = String(request.articleId || '');
      if (!articleId.startsWith('subscription_')) {
        result = { ok: false, reason: 'not_a_subscription_request' };
        return;
      }
      const currentStatus = String(request.status || 'pending');
      if (currentStatus === status) { result = { ok: true, duplicate: true }; return; }
      if (currentStatus !== 'pending') { result = { ok: false, reason: 'invalid_status_transition' }; return; }

      const planId = articleId.includes('_annual_') ? 'annual' : articleId.includes('_monthly_') ? 'monthly' : '';
      const plan = SUBSCRIPTION_PLANS.find((item) => item.id === planId);
      if (!plan) { result = { ok: false, reason: 'unknown_subscription_plan' }; return; }

      const buyerId = String(request.buyerId || request.userId || '');
      const amount = Number(request.amount || 0);
      if (!buyerId || !Number.isFinite(amount) || Math.abs(amount - plan.price) > 0.001) {
        result = { ok: false, reason: 'subscription_price_mismatch' };
        return;
      }
      const userRef = db.collection('users').doc(buyerId);
      const userSnap = await tx.get(userRef);
      if (!userSnap.exists) { result = { ok: false, reason: 'user_not_found' }; return; }
      const userData = userSnap.data() || {};
      const isWalletPayment = String(request.articleTitle || '').includes('محفظة');
      const paymentReference = String(request.paymentReference || '').trim().slice(0, 160);

      if (status === 'approved') {
        if (!isWalletPayment && !paymentReference) {
          result = { ok: false, reason: 'subscription_payment_proof_required' };
          return;
        }

        if (isWalletPayment) {
          const walletBalance = Number(userData.walletBalance || 0);
          if (!Number.isFinite(walletBalance) || walletBalance < amount) {
            result = { ok: false, reason: 'insufficient_wallet_balance' };
            return;
          }
          tx.update(userRef, { walletBalance: FieldValue.increment(-amount) });
          tx.create(db.collection('financeLedger').doc(`subscription_${requestId}`), {
            userId: buyerId,
            requestId,
            kind: 'SUBSCRIPTION_PURCHASE_DEBIT',
            amount,
            currency: 'USD',
            direction: 'debit',
            method: 'literium_wallet',
            status: 'completed',
            performedBy: admin.uid,
            createdAt: now
          });
        }

        const quota = applySubscriptionUpgrade(userData.aiQuota as any, planId as 'monthly' | 'annual');
        tx.update(userRef, { aiQuota: quota });
      }

      tx.update(requestRef, {
        status,
        reviewedAt: now,
        reviewedBy: admin.uid,
        ...(adminNote ? { adminNote } : {}),
        ...(status === 'approved' ? { paymentReviewed: true, paymentReviewedAt: now } : {})
      });
      tx.create(db.collection('financeAudit').doc(), {
        userId: buyerId,
        requestId,
        collection: 'purchaseRequests',
        action: status,
        amount,
        method: isWalletPayment ? 'literium_wallet' : String(request.articleTitle || 'external_manual'),
        paymentReference: paymentReference || null,
        performedBy: admin.uid,
        adminNote,
        createdAt: now
      });
      tx.set(db.collection('notifications').doc(), {
        userId: buyerId,
        type: 'system',
        title: status === 'approved' ? '👑 تم تفعيل اشتراك الذكاء الاصطناعي' : '❌ تم رفض طلب الاشتراك',
        message: status === 'approved'
          ? `تم اعتماد ${plan.name} وتحديث حصة الذكاء الاصطناعي. رقم الطلب: ${requestId}`
          : adminNote || 'تم رفض طلب الاشتراك بعد مراجعته من إدارة المنصة.',
        isRead: false,
        createdAt: now
      });
      result = { ok: true, duplicate: false };
    });

    if (!result.ok) {
      const statusCode = result.reason === 'request_not_found' ? 404 :
        result.reason === 'not_a_subscription_request' || result.reason === 'unknown_subscription_plan' ? 400 :
        result.reason === 'user_not_found' ? 404 : 409;
      const messages: Record<string, string> = {
        insufficient_wallet_balance: 'رصيد المحفظة غير كافٍ؛ لم يتم خصم أي مبلغ ولم يتم تفعيل الاشتراك.',
        subscription_payment_proof_required: 'لا يوجد إثبات دفع خارجي للطلب. لا يمكن اعتماده قبل تسجيل مرجع التحويل.',
        subscription_price_mismatch: 'سعر الطلب لا يطابق سعر الباقة المعتمد على الخادم.',
        invalid_status_transition: 'تمت معالجة هذا الطلب مسبقاً ولا يمكن تغيير حالته من هذا المسار.'
      };
      return res.status(statusCode).json({ error: result.reason || 'subscription_review_failed', message: messages[result.reason || ''] || 'تعذر مراجعة طلب الاشتراك.' });
    }

    return res.json({ ok: true, duplicate: !!result.duplicate, status });
  } catch (error) {
    if (sendAuthError(res, error)) return;
    console.error('Subscription finance review failed:', error instanceof Error ? error.message : error);
    return res.status(500).json({ error: 'subscription_review_failed', message: 'تعذر اعتماد الاشتراك؛ لم تُنفذ أي عملية مالية خارج المعاملة.' });
  }
}

async function financeSummary(_req: Request, res: Response) {
  if (!isAdminConfigured()) return res.status(503).json({ error: 'finance_not_configured' });
  try {
    await verifyAdminRequest(_req.headers.authorization);
    const db = getAdminDb();
    const [ledger, deposits, payouts, reconciliations, uncertainNowPayments] = await Promise.all([
      db.collection('financeLedger').orderBy('createdAt', 'desc').limit(500).get(),
      db.collection('depositRequests').where('status', '==', 'pending').limit(200).get(),
      db.collection('payoutRequests').where('status', 'in', ['pending', 'approved', 'processing']).limit(200).get(),
      db.collection('paymentReconciliation')
        .where('status', 'in', ['partially_paid', 'duplicate_payment_for_order'])
        .limit(100).get(),
      db.collection('nowPaymentsIdempotency')
        .where('state', 'in', ['creating', 'uncertain'])
        .limit(100).get()
    ]);
    const totals = { depositCreditsUsd: 0, payoutReservationsUsd: 0, payoutRefundsUsd: 0, payoutSettledUsd: 0, payoutLegacyDebitsUsd: 0 };
    const byMethod: Record<string, { count: number; amountUsd: number }> = {};
    for (const doc of ledger.docs) {
      const row = doc.data();
      const amount = Number(row.amount || 0);
      if (row.kind === 'DEPOSIT_CREDIT') totals.depositCreditsUsd += amount;
      if (row.kind === 'PAYOUT_RESERVED') totals.payoutReservationsUsd += amount;
      if (row.kind === 'PAYOUT_RESERVATION_REFUND') totals.payoutRefundsUsd += amount;
      if (row.kind === 'PAYOUT_SETTLED') totals.payoutSettledUsd += amount;
      if (row.kind === 'PAYOUT_PAID_LEGACY_DEBIT') totals.payoutLegacyDebitsUsd += amount;
      const method = String(row.method || 'unknown');
      byMethod[method] ||= { count: 0, amountUsd: 0 };
      byMethod[method].count += 1;
      byMethod[method].amountUsd += amount;
    }
    return res.json({
      pendingDeposits: deposits.size,
      pendingPayouts: payouts.size,
      partialPaymentsAwaitingReview: reconciliations.size,
      uncertainNowPaymentsAwaitingReview: uncertainNowPayments.size,
      ledgerEntries: ledger.size,
      recentLedger: ledger.docs.slice(0, 50).map((doc) => {
        const row = doc.data();
        return {
          id: doc.id,
          kind: String(row.kind || ''),
          userId: String(row.userId || ''),
          requestId: String(row.requestId || ''),
          amount: Number(row.amount || 0),
          requestedAmount: Number.isFinite(Number(row.requestedAmount)) ? Number(row.requestedAmount) : undefined,
          overpaymentAmount: Number.isFinite(Number(row.overpaymentAmount)) ? Number(row.overpaymentAmount) : undefined,
          currency: String(row.currency || 'USD'),
          direction: String(row.direction || 'credit'),
          method: String(row.method || ''),
          providerRef: String(row.providerRef || ''),
          status: String(row.status || ''),
          createdAt: String(row.createdAt || '')
        };
      }),
      partialPayments: reconciliations.docs.map((doc) => {
        const row = doc.data();
        return {
          id: doc.id,
          userId: String(row.userId || ''),
          providerRef: String(row.providerRef || ''),
          orderId: String(row.orderId || ''),
          status: String(row.status || ''),
          expectedAmountUsd: Number(row.expectedAmountUsd || 0),
          actuallyPaidAtFiatUsd: Number(row.actuallyPaidAtFiatUsd || 0),
          actuallyPaidCrypto: Number(row.actuallyPaidCrypto || 0),
          payCurrency: String(row.payCurrency || ''),
          updatedAt: String(row.updatedAt || ''),
          reason: String(row.reason || '')
        };
      }),
      uncertainNowPayments: uncertainNowPayments.docs.map((doc) => {
        const row = doc.data();
        return {
          id: doc.id,
          userId: String(row.uid || ''),
          orderId: String(row.orderId || ''),
          operation: String(row.operation || ''),
          state: String(row.state || ''),
          amountUsd: Number(row.amount || 0),
          createdAt: String(row.createdAt || ''),
          lastErrorAt: String(row.lastErrorAt || '')
        };
      }),
      totals: {
        ...Object.fromEntries(Object.entries(totals).map(([k, v]) => [k, Number(v.toFixed(2))])),
        payoutReservationsUsd: Number(Math.max(0, totals.payoutReservationsUsd - totals.payoutRefundsUsd - totals.payoutSettledUsd).toFixed(2))
      },
      byMethod
    });
  } catch (error) {
    if (sendAuthError(res, error)) return;
    return res.status(500).json({ error: 'finance_summary_failed' });
  }
}


type BalanceField = 'walletBalance' | 'availableBalance' | 'pendingEarnings' | 'lifetimeEarnings';

const BALANCE_FIELDS = new Set<BalanceField>([
  'walletBalance',
  'availableBalance',
  'pendingEarnings',
  'lifetimeEarnings'
]);

async function adjustUserBalance(req: Request, res: Response) {
  if (!isAdminConfigured()) return res.status(503).json({ error: 'finance_not_configured' });
  try {
    const admin = await verifyAdminRequest(req.headers.authorization);
    const userId = String(req.body?.userId || '').trim();
    const field = String(req.body?.field || '') as BalanceField;
    const rawDelta = Number(req.body?.amount);
    const delta = Math.round(rawDelta * 100) / 100;
    const reason = String(req.body?.reason || '').trim().slice(0, 500);
    const idempotencyKey = cleanIdempotencyKey(req);

    if (!userId || userId.length > 128 || !BALANCE_FIELDS.has(field)) {
      return res.status(400).json({ error: 'invalid_balance_adjustment' });
    }
    if (!Number.isFinite(rawDelta) || Math.abs(rawDelta - delta) > 0.000001 ||
      delta === 0 || Math.abs(delta) > 50000
    ) {
      return res.status(400).json({ error: 'invalid_adjustment_amount', message: 'يجب أن يكون التعديل بين -50,000 و50,000 دولار وبمنزلتين عشريتين، وألا يساوي صفراً.' });
    }
    if (!reason) {
      return res.status(400).json({ error: 'adjustment_reason_required', message: 'أدخل سبباً واضحاً للتعديل المالي.' });
    }
    if (!idempotencyKey) {
      return res.status(400).json({ error: 'idempotency_key_required', message: 'تعذر تحديد طلب التعديل بأمان. أعد المحاولة.' });
    }

    const db = getAdminDb();
    const digest = createHash('sha256').update(idempotencyKey).digest('hex');
    const markerRef = db.collection('financeIdempotency').doc(`admin_adjust_${admin.uid}_${digest}`);
    const userRef = db.collection('users').doc(userId);
    const recordId = createHash('sha256').update(`${admin.uid}_${idempotencyKey}`).digest('hex');
    const ledgerRef = db.collection('financeLedger').doc(`manual_adjustment_${recordId}`);
    const auditRef = db.collection('financeAudit').doc(`manual_adjustment_${recordId}`);
    const transactionRef = db.collection('transactions').doc(`manual_adjustment_${recordId}`);
    const payloadHash = createHash('sha256').update(JSON.stringify({ userId, field, delta, reason })).digest('hex');
    const now = new Date().toISOString();

    const result = await db.runTransaction(async (tx) => {
      const markerSnap = await tx.get(markerRef);
      if (markerSnap.exists) {
        const marker = markerSnap.data() || {};
        if (marker.payloadHash !== payloadHash || marker.adminId !== admin.uid) {
          throw new Error('idempotency_conflict');
        }
        return {
          duplicate: true,
          previousValue: Number(marker.previousValue || 0),
          newValue: Number(marker.newValue || 0)
        };
      }

      const userSnap = await tx.get(userRef);
      if (!userSnap.exists) throw new Error('user_not_found');
      const userData = userSnap.data() || {};
      const previousValue = Number(userData[field] || 0);
      if (!Number.isFinite(previousValue) || previousValue < 0) throw new Error('invalid_existing_balance');
      const newValue = Math.round((previousValue + delta) * 100) / 100;
      if (!Number.isFinite(newValue) || newValue < 0) throw new Error('balance_cannot_be_negative');

      tx.update(userRef, { [field]: newValue });
      tx.create(transactionRef, {
        userId,
        type: 'manual_adjustment',
        amount: delta,
        currency: 'USD',
        status: 'completed',
        paymentMethod: 'تعديل يدوي من الإدارة',
        referenceId: `ADJ-${recordId.slice(0, 16)}`,
        description: `تعديل يدوي (${field}): ${delta >= 0 ? '+' : ''}${delta.toFixed(2)}$ ← الرصيد الجديد ${newValue.toFixed(2)}$. السبب: ${reason}`,
        field,
        newValue,
        reason,
        adjustedBy: admin.uid,
        createdAt: now
      });
      tx.create(ledgerRef, {
        userId,
        requestId: recordId,
        kind: 'MANUAL_BALANCE_ADJUSTMENT',
        amount: delta,
        currency: 'USD',
        direction: delta > 0 ? 'credit' : 'debit',
        method: 'admin_manual_adjustment',
        status: 'completed',
        field,
        previousValue,
        newValue,
        reason,
        performedBy: admin.uid,
        createdAt: now
      });
      tx.create(auditRef, {
        userId,
        requestId: recordId,
        collection: 'users',
        action: 'balance_adjusted',
        field,
        amount: delta,
        previousValue,
        newValue,
        adminNote: reason,
        performedBy: admin.uid,
        createdAt: now
      });
      tx.create(markerRef, {
        adminId: admin.uid,
        userId,
        field,
        payloadHash,
        previousValue,
        newValue,
        createdAt: now
      });
      tx.set(db.collection('notifications').doc(), {
        userId,
        type: 'system',
        title: 'تم تحديث رصيد حسابك',
        message: `تم تعديل ${field} بمقدار ${delta >= 0 ? '+' : ''}${delta.toFixed(2)}$. السبب: ${reason}`,
        isRead: false,
        createdAt: now
      });
      return { duplicate: false, previousValue, newValue };
    });

    return res.status(result.duplicate ? 200 : 201).json({ ok: true, ...result });
  } catch (error) {
    if (sendAuthError(res, error)) return;
    const message = error instanceof Error ? error.message : '';
    const codes: Record<string, { status: number; message: string }> = {
      idempotency_conflict: { status: 409, message: 'مفتاح الطلب مستخدم لتعديل مالي مختلف.' },
      user_not_found: { status: 404, message: 'المستخدم غير موجود.' },
      invalid_existing_balance: { status: 409, message: 'قيمة الرصيد الحالية غير صالحة؛ أوقفنا التعديل للمراجعة.' },
      balance_cannot_be_negative: { status: 409, message: 'لا يمكن أن يصبح الرصيد سالباً.' }
    };
    if (codes[message]) {
      const code = codes[message];
      return res.status(code.status).json({ error: message, message: code.message });
    }
    console.error('Admin balance adjustment failed:', message);
    return res.status(500).json({ error: 'balance_adjustment_failed', message: 'تعذر حفظ التعديل المالي. لم يتم تغيير الرصيد.' });
  }
}

async function releaseEarning(req: Request, res: Response) {
  if (!isAdminConfigured()) return res.status(503).json({ error: 'finance_not_configured' });
  try {
    const admin = await verifyAdminRequest(req.headers.authorization);
    const earningId = String(req.body?.earningId || '').trim();
    if (!earningId || earningId.length > 200) return res.status(400).json({ error: 'earning_id_required' });

    const db = getAdminDb();
    const earningRef = db.collection('earnings').doc(earningId);
    const earningHash = createHash('sha256').update(earningId).digest('hex');
    const markerRef = db.collection('financeIdempotency').doc(`earning_release_${earningHash}`);
    const ledgerRef = db.collection('financeLedger').doc(`earning_release_${earningHash}`);
    const auditRef = db.collection('financeAudit').doc(`earning_release_${earningHash}`);
    const now = new Date().toISOString();

    const result = await db.runTransaction(async (tx) => {
      const markerSnap = await tx.get(markerRef);
      if (markerSnap.exists) {
        const marker = markerSnap.data() || {};
        return {
          duplicate: true,
          userId: String(marker.userId || ''),
          amount: Number(marker.amount || 0),
          availableBalance: Number(marker.availableBalance || 0)
        };
      }

      const earningSnap = await tx.get(earningRef);
      if (!earningSnap.exists) throw new Error('earning_not_found');
      const earning = earningSnap.data() || {};
      if (earning.status === 'released') {
        return {
          duplicate: true,
          userId: String(earning.userId || ''),
          amount: Number(earning.amount || 0),
          availableBalance: 0
        };
      }
      if (!['pending_hold', 'pending'].includes(String(earning.status || ''))) {
        throw new Error('earning_not_releasable');
      }

      const releasableAt = new Date(String(earning.releasableAt || '')).getTime();
      if (!Number.isFinite(releasableAt) || releasableAt > Date.now()) {
        throw new Error('earning_hold_active');
      }

      const userId = String(earning.userId || '');
      const amountRaw = Number(earning.amount || 0);
      const amount = Math.round(amountRaw * 100) / 100;
      if (!userId || !Number.isFinite(amountRaw) || amount <= 0 ||
        Math.abs(amountRaw - amount) > 0.000001
      ) throw new Error('invalid_earning_record');

      const userRef = db.collection('users').doc(userId);
      const userSnap = await tx.get(userRef);
      if (!userSnap.exists) throw new Error('earning_user_not_found');
      const userData = userSnap.data() || {};
      const pendingBefore = Number(userData.pendingEarnings || 0);
      const availableBefore = Number(userData.availableBalance || 0);
      if (!Number.isFinite(pendingBefore) || !Number.isFinite(availableBefore) ||
        pendingBefore + 0.000001 < amount
      ) throw new Error('pending_earnings_insufficient');

      const pendingAfter = Math.round((pendingBefore - amount) * 100) / 100;
      const availableAfter = Math.round((availableBefore + amount) * 100) / 100;

      tx.update(userRef, { pendingEarnings: pendingAfter, availableBalance: availableAfter });
      tx.update(earningRef, { status: 'released', releasedAt: now, releasedBy: admin.uid });
      tx.create(ledgerRef, {
        userId,
        requestId: earningId,
        kind: 'EARNING_HOLD_RELEASED',
        amount,
        currency: 'USD',
        direction: 'transfer',
        method: 'internal_wallet',
        status: 'completed',
        pendingBefore,
        pendingAfter,
        availableBefore,
        availableAfter,
        performedBy: admin.uid,
        createdAt: now
      });
      tx.create(auditRef, {
        userId,
        requestId: earningId,
        collection: 'earnings',
        action: 'released',
        amount,
        performedBy: admin.uid,
        createdAt: now
      });
      tx.create(markerRef, {
        userId,
        amount,
        availableBalance: availableAfter,
        performedBy: admin.uid,
        createdAt: now
      });
      tx.set(db.collection('notifications').doc(), {
        userId,
        type: 'withdrawal',
        title: 'أصبحت أرباحك متاحة للسحب',
        message: `تم تحرير ${amount.toFixed(2)}$ من الأرباح المجمدة وإضافتها إلى رصيدك المتاح للسحب.`,
        isRead: false,
        createdAt: now
      });
      return { duplicate: false, userId, amount, availableBalance: availableAfter };
    });

    return res.status(result.duplicate ? 200 : 201).json({ ok: true, ...result });
  } catch (error) {
    if (sendAuthError(res, error)) return;
    const message = error instanceof Error ? error.message : '';
    const codes: Record<string, { status: number; message: string }> = {
      earning_not_found: { status: 404, message: 'سجل الربح غير موجود.' },
      earning_not_releasable: { status: 409, message: 'سجل الربح ليس في حالة تسمح بالتحرير.' },
      earning_hold_active: { status: 409, message: 'لم تنتهِ فترة تجميد هذا الربح بعد.' },
      invalid_earning_record: { status: 409, message: 'بيانات سجل الربح غير صالحة.' },
      earning_user_not_found: { status: 404, message: 'صاحب الربح غير موجود.' },
      pending_earnings_insufficient: { status: 409, message: 'الأرباح المجمدة في حساب المستخدم أقل من هذا السجل؛ أوقفنا التحرير للمطابقة.' }
    };
    if (codes[message]) {
      const code = codes[message];
      return res.status(code.status).json({ error: message, message: code.message });
    }
    console.error('Earning release failed:', message);
    return res.status(500).json({ error: 'earning_release_failed', message: 'تعذر تحرير الربح. لم يتغير الرصيد.' });
  }
}

export function registerFinanceRoutes(app: Express): void {
  app.get('/api/payments/methods', (_req, res) => {
    res.setHeader('Cache-Control', 'no-store');
    res.json(getLiteriumPaymentMethods());
  });

  app.post('/api/payments/manual/deposit-request', (req, res) => createMoneyRequest(req, res, 'deposit'));
  app.post('/api/payments/manual/payout-request', (req, res) => createMoneyRequest(req, res, 'payout'));
  app.post('/api/payments/manual/deposit/verify', verifyUserUsdtDeposit);
  app.post('/api/admin/finance/money-requests/review', reviewMoneyRequest);
  app.post('/api/admin/finance/subscription-request/review', reviewSubscriptionRequest);
  app.post('/api/admin/finance/balance/adjust', adjustUserBalance);
  app.post('/api/admin/finance/earnings/release', releaseEarning);
  app.get('/api/admin/finance/summary', financeSummary);
}
