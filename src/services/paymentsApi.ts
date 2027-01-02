/**
 * عميل بوابة الدفع الآلية (اختيارية) — كل نقطة تتحقق أولاً من
 * /api/payments/status، وتُستخدَم فقط عندما تكون النتيجة automated=true
 * (أي أن المالك ضبط مفاتيح Stripe و Firebase Admin على الخادم). في غير
 * ذلك، الواجهة تعتمد كلياً على مسار الطلب اليدوي الحالي دون أي تغيير.
 */
import { auth } from '../firebase';
import type { LiteriumFinanceLedgerPreview } from '../types/finance';

export interface PaymentStatus {
  automated: boolean;
  provider: string | null;
  adminConfigured: boolean;
  reason?: string;
}

export interface ConfiguredPaymentMethod {
  id: string;
  label: string;
  kind: 'manual' | 'gateway';
  instructions?: string;
  address?: string;
  url?: string;
  network?: string;
}

export interface PaymentMethodsResponse {
  deposit: { manual: ConfiguredPaymentMethod[]; automated: ConfiguredPaymentMethod[] };
  payout: { manual: ConfiguredPaymentMethod[]; automated: ConfiguredPaymentMethod[] };
  minimums: { depositUsd: number; payoutUsd: number };
  currency: 'USD';
}

export interface FinanceSummary {
  pendingDeposits: number;
  pendingPayouts: number;
  partialPaymentsAwaitingReview: number;
  uncertainNowPaymentsAwaitingReview?: number;
  ledgerEntries: number;
  recentLedger?: LiteriumFinanceLedgerPreview[];
  partialPayments?: Array<{
    id: string;
    userId: string;
    providerRef: string;
    orderId: string;
    status: string;
    expectedAmountUsd: number;
    actuallyPaidAtFiatUsd: number;
    actuallyPaidCrypto: number;
    payCurrency: string;
    updatedAt: string;
    reason: string;
  }>;
  uncertainNowPayments?: Array<{
    id: string;
    userId: string;
    orderId: string;
    operation: string;
    state: string;
    amountUsd: number;
    createdAt: string;
    lastErrorAt: string;
  }>;
  totals: Record<string, number>;
  byMethod: Record<string, { count: number; amountUsd: number }>;
}

export interface PayoutAccountStatus {
  connected: boolean;
  payoutsEnabled: boolean;
  onboardingUrl?: string;
}

async function authHeaders(): Promise<Record<string, string>> {
  const user = auth.currentUser;
  if (!user) throw new Error('يجب تسجيل الدخول أولاً.');
  const token = await user.getIdToken();
  return { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' };
}

export async function fetchPaymentMethods(): Promise<PaymentMethodsResponse> {
  const res = await fetch('/api/payments/methods', { cache: 'no-store' });
  if (!res.ok) throw new Error('تعذر تحميل طرق الدفع المتاحة.');
  return res.json();
}

function newPaymentIdempotencyKey(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') return crypto.randomUUID();
  return `lit_${Date.now()}_${Math.random().toString(36).slice(2)}`;
}

export async function createManualDepositRequest(input: {
  amount: number; method: string; reference: string; idempotencyKey?: string;
}): Promise<{ requestId: string; duplicate: boolean; status: string }> {
  const headers = await authHeaders();
  const idempotencyKey = input.idempotencyKey || newPaymentIdempotencyKey();
  const res = await fetch('/api/payments/manual/deposit-request', {
    method: 'POST',
    headers: { ...headers, 'Idempotency-Key': idempotencyKey },
    body: JSON.stringify({ ...input, idempotencyKey })
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data?.message || 'تعذر تسجيل طلب الإيداع.');
  return data;
}

export async function createManualPayoutRequest(input: {
  amount: number; method: string; destination: string; idempotencyKey?: string;
}): Promise<{ requestId: string; duplicate: boolean; status: string }> {
  const headers = await authHeaders();
  const idempotencyKey = input.idempotencyKey || newPaymentIdempotencyKey();
  const res = await fetch('/api/payments/manual/payout-request', {
    method: 'POST',
    headers: { ...headers, 'Idempotency-Key': idempotencyKey },
    body: JSON.stringify({ ...input, idempotencyKey })
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data?.message || 'تعذر تسجيل طلب السحب.');
  return data;
}

export async function verifyManualUsdtDeposit(requestId: string): Promise<{ ok: boolean; status: string; duplicate?: boolean; message?: string }> {
  const headers = await authHeaders();
  const res = await fetch('/api/payments/manual/deposit/verify', {
    method: 'POST',
    headers,
    body: JSON.stringify({ requestId })
  });
  const data = await res.json();
  if (res.status === 202) return data;
  if (!res.ok) throw new Error(data?.message || 'تعذر التحقق من معاملة USDT.');
  return data;
}

export async function reviewManualMoneyRequest(input: {
  collectionName: 'depositRequests' | 'payoutRequests';
  requestId: string;
  status: 'approved' | 'rejected' | 'paid';
  adminNote?: string;
  providerRef?: string;
}): Promise<{ ok: boolean; duplicate?: boolean; status: string }> {
  const headers = await authHeaders();
  const res = await fetch('/api/admin/finance/money-requests/review', {
    method: 'POST',
    headers,
    body: JSON.stringify(input)
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data?.message || data?.error || 'تعذر معالجة الطلب المالي.');
  return data;
}

export async function reviewSubscriptionPurchaseRequest(input: {
  requestId: string;
  status: 'approved' | 'rejected';
  adminNote?: string;
}): Promise<{ ok: boolean; duplicate?: boolean; status: string }> {
  const headers = await authHeaders();
  const res = await fetch('/api/admin/finance/subscription-request/review', {
    method: 'POST',
    headers,
    body: JSON.stringify(input)
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data?.message || data?.error || 'تعذر مراجعة طلب الاشتراك.');
  return data;
}

export type AdminBalanceField =
  | 'walletBalance'
  | 'availableBalance'
  | 'pendingEarnings'
  | 'lifetimeEarnings';

export async function adjustUserBalance(input: {
  userId: string;
  field: AdminBalanceField;
  amount: number;
  reason: string;
  idempotencyKey?: string;
}): Promise<{ ok: boolean; duplicate: boolean; previousValue: number; newValue: number }> {
  const headers = await authHeaders();
  const idempotencyKey = input.idempotencyKey || newPaymentIdempotencyKey();
  const res = await fetch('/api/admin/finance/balance/adjust', {
    method: 'POST',
    headers: { ...headers, 'Idempotency-Key': idempotencyKey },
    body: JSON.stringify({ ...input, idempotencyKey })
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data?.message || data?.error || 'تعذر تنفيذ تعديل الرصيد.');
  return data;
}

export async function releaseEarning(earningId: string): Promise<{
  ok: boolean;
  duplicate: boolean;
  userId: string;
  amount: number;
  availableBalance: number;
}> {
  const headers = await authHeaders();
  const res = await fetch('/api/admin/finance/earnings/release', {
    method: 'POST',
    headers,
    body: JSON.stringify({ earningId })
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data?.message || data?.error || 'تعذر تحرير الربح.');
  return data;
}

export async function fetchFinanceSummary(): Promise<FinanceSummary> {
  const headers = await authHeaders();
  const res = await fetch('/api/admin/finance/summary', { headers, cache: 'no-store' });
  const data = await res.json();
  if (!res.ok) throw new Error(data?.message || 'تعذر تحميل ملخص الخزينة.');
  return data;
}

export async function fetchPaymentStatus(): Promise<PaymentStatus> {
  try {
    const res = await fetch('/api/payments/status');
    if (!res.ok) return { automated: false, provider: null, adminConfigured: false };
    return await res.json();
  } catch {
    // أي فشل في الوصول لنقطة الحالة نفسها يعني أن الأفضل الاعتماد على
    // المسار اليدوي المضمون بدل تعليق الواجهة.
    return { automated: false, provider: null, adminConfigured: false };
  }
}

export async function createDepositCheckout(amount: number, idempotencyKey: string): Promise<{ checkoutUrl: string }> {
  if (!/^[A-Za-z0-9._:-]{16,128}$/.test(idempotencyKey)) {
    throw new Error('مفتاح عملية الدفع غير صالح. أعد المحاولة.');
  }
  const headers = await authHeaders();
  const res = await fetch('/api/payments/deposit/create-checkout', {
    method: 'POST',
    headers: { ...headers, 'Idempotency-Key': idempotencyKey },
    body: JSON.stringify({ amount })
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data?.message || 'تعذر بدء عملية الإيداع.');
  return data;
}

/**
 * حالة الدفع الفوري بعملات رقمية عبر NOWPayments — مستقلة تماماً عن
 * حالة Stripe (fetchPaymentStatus أعلاه)، قد تعمل إحداهما دون الأخرى.
 */
export async function fetchNowPaymentsStatus(): Promise<{ automated: boolean }> {
  try {
    const res = await fetch('/api/payments/nowpayments/status');
    if (!res.ok) return { automated: false };
    return await res.json();
  } catch {
    return { automated: false };
  }
}

export async function createNowPaymentsInvoice(amount: number, idempotencyKey: string): Promise<{ checkoutUrl: string }> {
  if (!/^[A-Za-z0-9_-]{16,128}$/.test(idempotencyKey)) {
    throw new Error('مفتاح عملية الدفع غير صالح. أعد المحاولة.');
  }
  const headers = await authHeaders();
  const res = await fetch('/api/payments/nowpayments/create-invoice', {
    method: 'POST',
    headers: { ...headers, 'Idempotency-Key': idempotencyKey },
    body: JSON.stringify({ amount })
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data?.message || 'تعذر بدء عملية الدفع بالعملة الرقمية.');
  return data;
}

export interface NowPaymentsDirectPayment {
  payAddress: string;
  payCurrency: string;
  payAmount: number;
}

/**
 * عنوان استلام USDT-TRC20 مباشر — يُعرض للمستخدم مع زر نسخ ليدفع عبر وسيط
 * بطاقة↔كريبتو خارجي (Guardarian) يلصق فيها العنوان يدوياً. لا يوجد تعبئة
 * تلقائية موثوقة عبر رابط جاهز (اختُبر ولم يعمل مع أكثر من مزوّد).
 */
export async function createNowPaymentsDirectPayment(amount: number, idempotencyKey: string): Promise<NowPaymentsDirectPayment> {
  if (!/^[A-Za-z0-9_-]{16,128}$/.test(idempotencyKey)) {
    throw new Error('مفتاح عملية الدفع غير صالح. أعد المحاولة.');
  }
  const headers = await authHeaders();
  const res = await fetch('/api/payments/nowpayments/create-direct-payment', {
    method: 'POST',
    headers: { ...headers, 'Idempotency-Key': idempotencyKey },
    body: JSON.stringify({ amount })
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data?.message || 'تعذر إنشاء عنوان استلام الدفع.');
  return data;
}

export async function fetchPayoutAccountStatus(): Promise<PayoutAccountStatus> {
  const headers = await authHeaders();
  const res = await fetch('/api/payments/payout/status', { headers });
  const data = await res.json();
  if (!res.ok) throw new Error(data?.message || 'تعذر فحص حالة حساب السحب.');
  return data;
}

export async function createPayoutConnectLink(): Promise<{ accountId: string; status: PayoutAccountStatus }> {
  const headers = await authHeaders();
  const res = await fetch('/api/payments/payout/connect-link', { method: 'POST', headers });
  const data = await res.json();
  if (!res.ok) throw new Error(data?.message || 'تعذر إنشاء رابط ربط حساب السحب.');
  return data;
}

export async function createAutomatedPayout(
  amount: number,
  idempotencyKey: string
): Promise<{ ok: boolean; processing?: boolean; requestId?: string; status?: string; providerRef?: string; message?: string }> {
  const headers = await authHeaders();
  const res = await fetch('/api/payments/payout/create', {
    method: 'POST',
    headers: { ...headers, 'Idempotency-Key': idempotencyKey },
    body: JSON.stringify({ amount })
  });
  const data = await res.json();
  if (!res.ok) {
    const error: any = new Error(data?.message || 'تعذر تنفيذ عملية السحب.');
    error.code = data?.error;
    error.requestId = data?.requestId;
    throw error;
  }
  return data;
}

export interface UnlockArticleResult {
  success: boolean;
  alreadyUnlocked: boolean;
  price: number;
  newBalance: number | null;
}

/**
 * شراء/فتح مقال مقفول — فوري: يتحقق السيرفر من الرصيد ويخصمه مباشرة
 * (بدل إنشاء طلب pending ينتظر اعتماد المالك يدوياً).
 */
export async function unlockArticle(articleId: string): Promise<UnlockArticleResult> {
  const headers = await authHeaders();
  const res = await fetch('/api/articles/unlock', {
    method: 'POST',
    headers,
    body: JSON.stringify({ articleId })
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data?.message || 'تعذر إتمام عملية الشراء.');
  return data;
}

/**
 * قرار الأدمن على حملة إعلانية بانتظار المراجعة — اعتماد (يخصم ميزانية
 * المعلن ويُفعِّلها) أو رفض. للأدمن فقط (السيرفر يتحقق من الصلاحية).
 */
export async function reviewCampaign(
  campaignId: string,
  decision: 'approve' | 'reject'
): Promise<{ success: boolean; decision: 'approve' | 'reject' }> {
  const headers = await authHeaders();
  const res = await fetch(`/api/campaigns/${encodeURIComponent(campaignId)}/review`, {
    method: 'POST',
    headers,
    body: JSON.stringify({ decision })
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data?.message || 'تعذر معالجة قرار المراجعة.');
  return data;
}
