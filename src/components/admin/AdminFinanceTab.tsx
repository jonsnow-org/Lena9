import React, { useState, useMemo, useEffect, useCallback } from 'react';
import {
  DollarSign,
  ArrowDownToLine,
  ArrowUpFromLine,
  Clock,
  Lock,
  BadgePercent,
  CheckCircle2,
  XCircle,
  AlertTriangle,
  RefreshCw,
  Search,
  Filter,
  History
} from 'lucide-react';
import { User, AdCampaign } from '../../types';
import { evaluateAdEventBatch, calculateEventCost } from '../../utils/fraudFilters';
import { REVENUE_SHARES } from '../../constants/revenueShares';
import { SLOT_CONFIG, AdSlotId } from '../AdSlot';
import {
  fetchFinanceSummary,
  fetchPaymentMethods,
  type FinanceSummary,
  type PaymentMethodsResponse
} from '../../services/paymentsApi';

interface AdminFinanceTabProps {
  users: User[];
  campaigns: AdCampaign[];
  depositRequests?: any[];
  payoutRequests?: any[];
  purchaseRequests?: any[];
  adEvents?: any[];
  earningsRecords?: {
    id: string;
    userId: string;
    amount: number;
    source: string;
    status: string;
    createdAt: string;
    releasableAt: string;
    description?: string;
  }[];
  /** سجلّ تدقيق كل تعديل رصيد يدوي — يجيب على "من أين جاء هذا الرصيد؟". */
  manualBalanceAdjustments?: any[];
  initialSubTab?: 'payouts' | 'deposits' | 'releasable' | 'locked_sales' | 'ad_accounting' | 'audit_log';
  onUpdateMoneyRequest?: (
    collectionName: 'depositRequests' | 'payoutRequests',
    requestId: string,
    status: 'approved' | 'rejected' | 'paid'
  ) => void;
  onUpdatePurchaseRequest?: (requestId: string, status: 'approved' | 'rejected') => void;
  onReleaseEarning?: (earning: { id: string; userId: string; amount: number }) => void;
  onProcessAdEvents?: () => void;
  /** السعر التقديري (USD) لكل 1000 مشاهدة إعلان خارجي موثّقة في مواضع الكاتب */
  estimatedExternalCpmUsd?: number;
  onProcessExternalAdRevenue?: () => void;
  onOpenAdjustBalance?: (user: User) => void;
}

export const AdminFinanceTab: React.FC<AdminFinanceTabProps> = ({
  users,
  campaigns,
  depositRequests = [],
  payoutRequests = [],
  purchaseRequests = [],
  adEvents = [],
  earningsRecords = [],
  manualBalanceAdjustments = [],
  initialSubTab = 'payouts',
  onUpdateMoneyRequest,
  onUpdatePurchaseRequest,
  onReleaseEarning,
  onProcessAdEvents,
  estimatedExternalCpmUsd = 2,
  onProcessExternalAdRevenue,
  onOpenAdjustBalance
}) => {
  const [subTab, setSubTab] = useState<
    'payouts' | 'deposits' | 'releasable' | 'locked_sales' | 'ad_accounting' | 'audit_log'
  >(initialSubTab);

  const [statusFilter, setStatusFilter] = useState<'all' | 'pending' | 'approved' | 'paid' | 'rejected'>('all');
  const [searchQuery, setSearchQuery] = useState('');
  const [financeSummary, setFinanceSummary] = useState<FinanceSummary | null>(null);
  const [financeSummaryError, setFinanceSummaryError] = useState('');
  const [financeSummaryLoading, setFinanceSummaryLoading] = useState(false);
  const [paymentMethods, setPaymentMethods] = useState<PaymentMethodsResponse | null>(null);
  const [paymentMethodsError, setPaymentMethodsError] = useState('');
  const [paymentMethodsLoading, setPaymentMethodsLoading] = useState(false);

  const refreshFinanceSummary = useCallback(async () => {
    setFinanceSummaryLoading(true);
    setFinanceSummaryError('');
    try {
      setFinanceSummary(await fetchFinanceSummary());
    } catch (error: any) {
      setFinanceSummaryError(error?.message || 'تعذر تحميل دفتر العمليات المالية.');
    } finally {
      setFinanceSummaryLoading(false);
    }
  }, []);

  useEffect(() => {
    void refreshFinanceSummary();
  }, [refreshFinanceSummary]);

  const refreshPaymentMethods = useCallback(async () => {
    setPaymentMethodsLoading(true);
    setPaymentMethodsError('');
    try {
      setPaymentMethods(await fetchPaymentMethods());
    } catch (error: any) {
      setPaymentMethodsError(error?.message || 'تعذر تحميل إعدادات طرق الدفع.');
    } finally {
      setPaymentMethodsLoading(false);
    }
  }, []);

  useEffect(() => {
    void refreshPaymentMethods();
  }, [refreshPaymentMethods]);

  // Releasable calculations
  const now = Date.now();
  const releasableEarnings = useMemo(
    () =>
      earningsRecords.filter(
        (e) =>
          (e.status === 'pending_hold' || e.status === 'pending') &&
          new Date(e.releasableAt).getTime() <= now
      ),
    [earningsRecords, now]
  );

  // Ad accounting calculation
  const unprocessedEvents = useMemo(
    () => adEvents.filter((e: any) => !e.processed),
    [adEvents]
  );

  const advertiserByCampaign: Record<string, string> = useMemo(() => {
    const map: Record<string, string> = {};
    campaigns.forEach((c) => {
      if (c.id && c.advertiserId) map[c.id] = c.advertiserId;
    });
    return map;
  }, [campaigns]);

  const { validEvents, suspiciousEvents, totalValidCost, writerShares } = useMemo(() => {
    const { valid, suspicious } = evaluateAdEventBatch(
      unprocessedEvents as any,
      advertiserByCampaign
    );

    let totalCost = 0;
    const writerMap: Record<string, number> = {};

    valid.forEach((ev: any) => {
      const camp = campaigns.find((c) => c.id === ev.campaignId);
      if (!camp) return;
      const cost = calculateEventCost(ev, camp);
      if (cost <= 0) return;
      totalCost += cost;
      if (ev.writerId) {
        const share =
          ev.slotId && String(ev.slotId).startsWith('writer_profile')
            ? REVENUE_SHARES.WRITER_PROFILE_ADS.WRITER
            : REVENUE_SHARES.IN_ARTICLE_ADS.WRITER;
        writerMap[ev.writerId] = (writerMap[ev.writerId] || 0) + cost * share;
      }
    });

    return {
      validEvents: valid,
      suspiciousEvents: suspicious,
      totalValidCost: totalCost,
      writerShares: writerMap
    };
  }, [unprocessedEvents, advertiserByCampaign, campaigns]);

  // مشاهدات إعلانات الشبكات الخارجية الموثّقة في مواضع الكاتب — منفصلة
  // تماماً عن أحداث الحملات الداخلية أعلاه (لا campaignId لها إطلاقاً)،
  // وسعرها بالدولار تقديري ثابت يحدّده الأدمن، لا سعر حقيقي معروف لكل حدث.
  const { externalViewCount, externalWriterShares, externalTotalUsd } = useMemo(() => {
    const externalEvents = adEvents.filter((e: any) => e.isExternalAdView && !e.processed);
    const writerMap: Record<string, number> = {};
    let total = 0;
    externalEvents.forEach((ev: any) => {
      if (!ev.writerId) return;
      const slotConfig = SLOT_CONFIG[ev.slotId as AdSlotId];
      const writerShare = slotConfig?.writerShare ?? 0;
      if (writerShare <= 0) return;
      const amount = (estimatedExternalCpmUsd / 1000) * writerShare;
      writerMap[ev.writerId] = (writerMap[ev.writerId] || 0) + amount;
      total += amount;
    });
    return { externalViewCount: externalEvents.length, externalWriterShares: writerMap, externalTotalUsd: total };
  }, [adEvents, estimatedExternalCpmUsd]);

  const pendingPayoutsCount = payoutRequests.filter((r) => r.status === 'pending').length;
  const pendingDepositsCount = depositRequests.filter((r) => r.status === 'pending').length;
  const pendingPurchasesCount = purchaseRequests.filter((r) => r.status === 'pending').length;

  return (
    <div className="space-y-6">
      {/* Sub-tabs Header Bar */}
      <div className="p-4 rounded-2xl bg-slate-900/90 border border-slate-800 flex flex-col md:flex-row items-start md:items-center justify-between gap-4">
        <div>
          <h3 className="text-base font-bold text-white flex items-center gap-2">
            <DollarSign className="w-5 h-5 text-emerald-400" />
            المركز المالي وإدارة الحسابات
          </h3>
          <p className="text-xs text-slate-400 mt-0.5">
            متابعة طلبات السحب، تدقيق الإيداعات، تحرير أرباح الكُتّاب، واحتساب عوائد الإعلانات.
          </p>
        </div>

        {/* Sub-tab Pills */}
        <div className="flex items-center gap-1.5 flex-wrap bg-slate-950 p-1 rounded-xl border border-slate-800">
          {[
            {
              id: 'payouts',
              label: 'طلبات السحب',
              icon: ArrowUpFromLine,
              badge: pendingPayoutsCount
            },
            {
              id: 'deposits',
              label: 'طلبات الإيداع',
              icon: ArrowDownToLine,
              badge: pendingDepositsCount
            },
            {
              id: 'releasable',
              label: 'تحرير الأرباح (30 يوم)',
              icon: Clock,
              badge: releasableEarnings.length
            },
            {
              id: 'locked_sales',
              label: 'مبيعات المقالات',
              icon: Lock,
              badge: pendingPurchasesCount
            },
            {
              id: 'ad_accounting',
              label: 'احتساب عوائد الإعلانات',
              icon: BadgePercent,
              badge: unprocessedEvents.length
            },
            {
              id: 'audit_log',
              label: 'سجل تعديلات الرصيد',
              icon: History,
              badge: manualBalanceAdjustments.length
            }
          ].map((tab) => {
            const Icon = tab.icon;
            const isActive = subTab === tab.id;
            return (
              <button
                key={tab.id}
                onClick={() => setSubTab(tab.id as any)}
                className={`flex items-center gap-2 px-3 py-1.5 rounded-lg text-xs font-bold transition-all ${
                  isActive
                    ? 'bg-emerald-600 text-white shadow-md shadow-emerald-600/20'
                    : 'text-slate-400 hover:text-white hover:bg-slate-900'
                }`}
              >
                <Icon className="w-3.5 h-3.5" />
                <span>{tab.label}</span>
                {tab.badge > 0 && (
                  <span
                    className={`text-[10px] px-1.5 py-0.2 rounded-full font-mono font-bold ${
                      isActive ? 'bg-white/20 text-white' : 'bg-slate-800 text-emerald-300'
                    }`}
                  >
                    {tab.badge}
                  </span>
                )}
              </button>
            );
          })}
        </div>
      </div>

      {/* Safety Guideline Alert */}
      <div className="p-4 rounded-2xl bg-amber-500/10 border border-amber-500/30">
        <h4 className="font-bold text-amber-300 text-xs flex items-center gap-2">
          <AlertTriangle className="w-4 h-4 text-amber-400" />
          إرشادات الأمان المالي والتدقيق
        </h4>
        <ul className="text-[11px] text-amber-200/80 mt-1.5 space-y-1 pe-4">
          <li className="list-disc">لا تعتمد أي إيداع قبل التحقق من وصول الحوالة فعلياً لحسابك البنكي أو محفظة USDT.</li>
          <li className="list-disc">راجع سجل أرباح الكاتب ومعدل النقرات قبل تحويل أي مبلغ سحب خارجي.</li>
          <li className="list-disc">يتم تسجيل كل تعديل رصيد أو اعتماد مالي في سجل التدقيق الدائم.</li>
        </ul>
      </div>

      {/* Payment-method registry: exposes configured channels only, never provider credentials. */}
      <div className="rounded-2xl border border-slate-800 bg-slate-900 p-4 space-y-3">
        <div className="flex items-center justify-between gap-3">
          <div>
            <h4 className="text-sm font-black text-white">طرق الدفع المفعّلة فعلياً</h4>
            <p className="text-[11px] text-slate-400 mt-1">هذه القائمة مصدرها إعدادات الخادم؛ لا تظهر أي وسيلة غير مكتملة الإعداد.</p>
          </div>
          <button
            type="button"
            onClick={() => void refreshPaymentMethods()}
            disabled={paymentMethodsLoading}
            className="inline-flex items-center gap-1.5 rounded-xl border border-slate-700 px-3 py-2 text-xs font-bold text-slate-300 hover:bg-slate-800 disabled:opacity-50"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${paymentMethodsLoading ? 'animate-spin' : ''}`} />
            تحديث الطرق
          </button>
        </div>
        {paymentMethodsError && <p className="text-xs text-rose-300">{paymentMethodsError}</p>}
        {paymentMethods ? (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
            {([
              { title: 'الإيداع', group: paymentMethods.deposit },
              { title: 'السحب', group: paymentMethods.payout }
            ] as Array<{ title: string; group: PaymentMethodsResponse['deposit'] }>).map(({ title, group }) => (
              <div key={title} className="rounded-xl bg-slate-950 border border-slate-800 p-3 space-y-2">
                <div className="flex items-center justify-between">
                  <span className="text-xs font-black text-white">{title}</span>
                  <span className="text-[10px] text-slate-400">
                    الحد الأدنى: ${(title === 'الإيداع' ? paymentMethods.minimums.depositUsd : paymentMethods.minimums.payoutUsd).toFixed(2)}
                  </span>
                </div>
                {[...group.manual, ...group.automated].length === 0 ? (
                  <p className="text-[11px] text-slate-500">لا توجد وسيلة مفعّلة حالياً.</p>
                ) : (
                  <div className="space-y-2">
                    {group.manual.map((method) => (
                      <div key={`${title}-manual-${method.id}`} className="rounded-lg bg-slate-900 border border-slate-800 p-2">
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-[11px] font-bold text-slate-200">{method.label}</span>
                          <span className="text-[9px] rounded-full bg-amber-500/10 text-amber-300 px-2 py-0.5">مراجعة يدوية</span>
                        </div>
                        {method.network && <p className="text-[10px] text-slate-400 mt-1">الشبكة: {method.network}</p>}
                        {method.address && <p className="text-[10px] text-slate-300 font-mono mt-1 break-all">العنوان: {method.address}</p>}
                        {method.instructions && <p className="text-[10px] text-slate-400 mt-1 whitespace-pre-wrap break-words">{method.instructions}</p>}
                        {method.url && <a href={method.url} target="_blank" rel="noreferrer" className="text-[10px] text-sky-300 underline mt-1 inline-block">فتح رابط المزود</a>}
                      </div>
                    ))}
                    {group.automated.map((method) => (
                      <div key={`${title}-gateway-${method.id}`} className="rounded-lg bg-slate-900 border border-emerald-500/20 p-2 flex items-center justify-between gap-2">
                        <span className="text-[11px] font-bold text-slate-200">{method.label}</span>
                        <span className="text-[9px] rounded-full bg-emerald-500/10 text-emerald-300 px-2 py-0.5">بوابة آلية</span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            ))}
          </div>
        ) : (
          !paymentMethodsLoading && !paymentMethodsError && <p className="text-xs text-slate-500">لم يتم تحميل إعدادات طرق الدفع بعد.</p>
        )}
      </div>

      {/* Server-authoritative ledger and payment reconciliation */}
      <div className="rounded-2xl border border-slate-800 bg-slate-900 p-4 space-y-3">
        <div className="flex items-center justify-between gap-3">
          <div>
            <h4 className="text-sm font-black text-white">دفتر التسوية المالية</h4>
            <p className="text-[11px] text-slate-400 mt-1">حركات الإيداع والحجز والاسترداد والتسوية الموثقة من الخادم.</p>
          </div>
          <button
            type="button"
            onClick={() => void refreshFinanceSummary()}
            disabled={financeSummaryLoading}
            className="inline-flex items-center gap-1.5 rounded-xl border border-slate-700 px-3 py-2 text-xs font-bold text-slate-300 hover:bg-slate-800 disabled:opacity-50"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${financeSummaryLoading ? 'animate-spin' : ''}`} />
            تحديث
          </button>
        </div>
        {financeSummaryError && <p className="text-xs text-rose-300">{financeSummaryError}</p>}
        {financeSummary ? (
          <>
            <p className="rounded-lg border border-amber-700/40 bg-amber-950/30 px-3 py-2 text-[10px] leading-5 text-amber-200">
              تنبيه المطابقة: بطاقات المبالغ أدناه محسوبة من أحدث 500 قيد فقط، وعدادات الطلبات تعرض حتى 200 طلب من كل نوع، واستثناءات الدفع حتى 100 سجل. هذه عينة تشغيلية للمراجعة وليست إجمالي الخزينة التاريخي أو دليلاً على الرصيد الخارجي أو صافي الربح.
            </p>
            <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
              <div className="rounded-xl bg-slate-950 p-3">
                <p className="text-[10px] text-slate-400">إيداعات معتمدة</p>
                <p className="mt-1 font-black font-mono text-emerald-300">{Number(financeSummary.totals.depositCreditsUsd || 0).toFixed(2)}$</p>
              </div>
              <div className="rounded-xl bg-slate-950 p-3">
                <p className="text-[10px] text-slate-400">أرصدة محجوزة للسحب</p>
                <p className="mt-1 font-black font-mono text-amber-300">{Number(financeSummary.totals.payoutReservationsUsd || 0).toFixed(2)}$</p>
              </div>
              <div className="rounded-xl bg-slate-950 p-3">
                <p className="text-[10px] text-slate-400">مبالغ أعيدت للمستخدمين</p>
                <p className="mt-1 font-black font-mono text-sky-300">{Number(financeSummary.totals.payoutRefundsUsd || 0).toFixed(2)}$</p>
              </div>
              <div className="rounded-xl bg-slate-950 p-3">
                <p className="text-[10px] text-slate-400">حركات الدفتر</p>
                <p className="mt-1 font-black font-mono text-white">{financeSummary.ledgerEntries}</p>
              </div>
            </div>
            <div className="flex flex-wrap gap-2 text-[11px]">
              <span className="rounded-full bg-amber-500/10 px-3 py-1 text-amber-300">إيداعات معلّقة: {financeSummary.pendingDeposits}</span>
              <span className="rounded-full bg-amber-500/10 px-3 py-1 text-amber-300">سحوبات معلّقة: {financeSummary.pendingPayouts}</span>
              <span className={`rounded-full px-3 py-1 ${financeSummary.partialPaymentsAwaitingReview > 0 ? 'bg-rose-500/15 text-rose-300' : 'bg-slate-800 text-slate-300'}`}>حالات دفع تحتاج مراجعة: {financeSummary.partialPaymentsAwaitingReview}</span>
              <span className={`rounded-full px-3 py-1 ${(financeSummary.uncertainNowPaymentsAwaitingReview || 0) > 0 ? 'bg-amber-500/15 text-amber-300' : 'bg-slate-800 text-slate-300'}`}>طلبات NOWPayments غير محسومة: {financeSummary.uncertainNowPaymentsAwaitingReview || 0}</span>
            </div>
            {financeSummary.byMethod && Object.keys(financeSummary.byMethod).length > 0 && (
              <div className="border-t border-slate-800 pt-3">
                <p className="text-[10px] font-bold text-slate-400 mb-2">الحركات حسب وسيلة الدفع (آخر 500 حركة)</p>
                <div className="flex flex-wrap gap-2">
                  {(Object.entries(financeSummary.byMethod) as Array<[string, { count: number; amountUsd: number }]>).map(([method, summary]) => (
                    <span key={method} className="rounded-lg bg-slate-950 px-2.5 py-1.5 text-[10px] text-slate-300">
                      {method}: {summary.count} • {Number(summary.amountUsd || 0).toFixed(2)}$
                    </span>
                  ))}
                </div>
              </div>
            )}

            {!!financeSummary.partialPayments?.length && (
              <div className="border-t border-rose-500/30 pt-3 space-y-2">
                <p className="text-[11px] font-black text-rose-300">حالات دفع تحتاج مطابقة يدوية — لا تُضف قيمة هذه الحالة إلى المحفظة تلقائياً</p>
                <div className="space-y-2">
                  {financeSummary.partialPayments.map((item) => (
                    <div key={item.id} className="rounded-xl border border-rose-500/20 bg-rose-500/5 p-3 text-[10px] text-slate-300">
                      <div className="flex flex-wrap justify-between gap-2">
                        <span className="font-bold text-rose-200">{item.payCurrency || 'Crypto'} · {item.status}</span>
                        <span className="font-mono text-slate-400">{item.providerRef}</span>
                      </div>
                      <div className="mt-1">المطلوب: {Number(item.expectedAmountUsd || 0).toFixed(2)} USD · المدفوع حسب تقييم المزود: {Number(item.actuallyPaidAtFiatUsd || 0).toFixed(2)} USD</div>
                      <div className="mt-1 break-all">UID: {item.userId} · Order: {item.orderId}</div>
                      {item.reason && <div className="mt-1 text-rose-200">{item.reason}</div>}
                    </div>
                  ))}
                </div>
              </div>
            )}

            {!!financeSummary.uncertainNowPayments?.length && (
              <div className="border-t border-amber-500/30 pt-3 space-y-2">
                <div>
                  <p className="text-[11px] font-black text-amber-300">طلبات NOWPayments قيد الإنشاء أو غير محسومة</p>
                  <p className="mt-1 text-[10px] leading-5 text-amber-200/80">
                    قد يكون المزوّد أنشأ الفاتورة أو عنوان الدفع رغم عدم وصول تأكيد إلى الخادم. افحص Order ID في لوحة NOWPayments أولاً؛ لا تنشئ عملية بديلة ولا تعتبر هذه السجلات إيداعاً أو رصيداً مستحقاً.
                  </p>
                </div>
                <div className="space-y-2">
                  {financeSummary.uncertainNowPayments.map((item) => (
                    <div key={item.id} className="rounded-xl border border-amber-500/20 bg-amber-500/5 p-3 text-[10px] text-slate-300">
                      <div className="flex flex-wrap justify-between gap-2">
                        <span className="font-bold text-amber-200">
                          {item.operation === 'invoice' ? 'فاتورة عملات رقمية' : item.operation === 'direct_payment' ? 'عنوان USDT مباشر' : 'عملية NOWPayments'}
                          {' · '}
                          {item.state === 'creating' ? 'قيد الإنشاء' : 'غير محسومة'}
                        </span>
                        <span className="font-mono text-slate-400">{Number(item.amountUsd || 0).toFixed(2)} USD</span>
                      </div>
                      <div className="mt-1 break-all">Order ID: {item.orderId} · UID: {item.userId}</div>
                      <div className="mt-1 text-slate-400">بدأت: {item.createdAt || 'غير متاح'}{item.lastErrorAt ? ` · آخر خطأ: ${item.lastErrorAt}` : ''}</div>
                      <div className="mt-1 break-all text-slate-500">معرّف سجل المطابقة: {item.id}</div>
                    </div>
                  ))}
                </div>
              </div>
            )}

            {!!financeSummary.recentLedger?.length && (
              <div className="border-t border-slate-800 pt-3 space-y-2">
                <p className="text-[10px] font-bold text-slate-400">آخر الحركات المثبتة في دفتر الخزينة</p>
                <div className="overflow-x-auto">
                  <table className="w-full min-w-[620px] text-[10px] text-start">
                    <thead className="text-slate-500">
                      <tr>
                        <th className="px-2 py-1 text-start">النوع</th>
                        <th className="px-2 py-1 text-start">المستخدم</th>
                        <th className="px-2 py-1 text-start">المبلغ</th>
                        <th className="px-2 py-1 text-start">الوسيلة</th>
                        <th className="px-2 py-1 text-start">مرجع المزود</th>
                      </tr>
                    </thead>
                    <tbody>
                      {financeSummary.recentLedger.slice(0, 12).map((entry) => (
                        <tr key={entry.id} className="border-t border-slate-800 text-slate-300">
                          <td className="px-2 py-2 font-semibold">{entry.kind}</td>
                          <td className="px-2 py-2 font-mono">{entry.userId.slice(0, 12)}</td>
                          <td className="px-2 py-2 font-mono">{Number(entry.amount || 0).toFixed(2)} {entry.currency}</td>
                          <td className="px-2 py-2">{entry.method || '—'}</td>
                          <td className="px-2 py-2 font-mono">{entry.providerRef || '—'}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}
          </>
        ) : (
          !financeSummaryLoading && !financeSummaryError && <p className="text-xs text-slate-500">لا توجد بيانات تسوية متاحة بعد.</p>
        )}
      </div>

      {/* 1. PAYOUT REQUESTS */}
      {subTab === 'payouts' && (
        <div className="space-y-4">
          <div className="flex items-center justify-between">
            <h4 className="font-black text-white text-sm">
              طلبات سحب أرباح الكُتّاب ({payoutRequests.length} طلب إجمالي)
            </h4>
          </div>

          {payoutRequests.length === 0 ? (
            <div className="p-10 rounded-2xl bg-slate-900 border border-slate-800 text-center text-sm text-slate-400">
              لا توجد طلبات سحب حالياً.
            </div>
          ) : (
            <div className="space-y-3">
              {payoutRequests.map((req) => {
                const u = users.find((x) => x.id === req.userId);
                return (
                  <div
                    key={req.id}
                    className="p-4 rounded-2xl bg-slate-900 border border-slate-800 flex flex-col sm:flex-row sm:items-center gap-3 justify-between hover:border-slate-700 transition-colors"
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-2 flex-wrap mb-1">
                        <span
                          className={`text-[10px] font-bold px-2 py-0.5 rounded-full ${
                            req.status === 'pending'
                              ? 'bg-amber-500 text-slate-950 font-black'
                              : req.status === 'paid'
                              ? 'bg-emerald-500 text-slate-950 font-bold'
                              : req.status === 'approved'
                              ? 'bg-sky-500 text-slate-950 font-bold'
                              : 'bg-rose-500 text-white font-bold'
                          }`}
                        >
                          {req.status === 'pending'
                            ? 'بانتظار المراجعة والتحويل'
                            : req.status === 'approved'
                            ? 'معتمد — بانتظار إتمام الدفع'
                            : req.status === 'paid'
                            ? 'تم الدفع بنجاح ✓'
                            : 'مرفوض ✗'}
                        </span>
                        <span className="text-xs text-slate-400 font-semibold">{req.method}</span>
                      </div>
                      <div className="font-bold text-sm text-white truncate">
                        {u ? u.fullName : req.userId}
                        {u && <span className="text-slate-400 text-xs font-mono ms-2">(@{u.username})</span>}
                      </div>
                      {req.destination && (
                        <div className="text-xs text-brand-300 font-mono mt-1 break-all">
                          الوجهة / الحساب: {req.destination}
                        </div>
                      )}
                      {req.createdAt && (
                        <div className="text-[11px] text-slate-500 mt-0.5">
                          تاريخ الطلب: {new Date(req.createdAt).toLocaleDateString('ar-EG')}
                        </div>
                      )}
                    </div>

                    <div className="flex items-center gap-3 shrink-0">
                      <div className="text-end">
                        <div className="font-black text-emerald-400 font-mono text-base">
                          ${(req.amount || 0).toFixed(2)}
                        </div>
                        <div className="text-[10px] text-slate-400">مبلغ السحب</div>
                      </div>

                      {onUpdateMoneyRequest && req.status !== 'paid' && req.status !== 'rejected' && (
                        <div className="flex items-center gap-2">
                          <button
                            onClick={() => onUpdateMoneyRequest('payoutRequests', req.id, 'paid')}
                            className="px-3 py-1.5 rounded-xl bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-bold transition-all shadow-md shadow-emerald-600/20"
                          >
                            تأكيد الدفع
                          </button>
                          <button
                            onClick={() => onUpdateMoneyRequest('payoutRequests', req.id, 'rejected')}
                            className="px-3 py-1.5 rounded-xl bg-slate-800 hover:bg-rose-600 text-slate-300 hover:text-white text-xs font-bold transition-all"
                          >
                            رفض
                          </button>
                        </div>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}

      {/* 2. DEPOSIT REQUESTS */}
      {subTab === 'deposits' && (
        <div className="space-y-4">
          <div className="flex items-center justify-between">
            <h4 className="font-black text-white text-sm">
              طلبات إيداع وشحن المحفظة ({depositRequests.length} طلب إجمالي)
            </h4>
          </div>

          {depositRequests.length === 0 ? (
            <div className="p-10 rounded-2xl bg-slate-900 border border-slate-800 text-center text-sm text-slate-400">
              لا توجد طلبات إيداع حالياً.
            </div>
          ) : (
            <div className="space-y-3">
              {depositRequests.map((req) => {
                const u = users.find((x) => x.id === req.userId);
                return (
                  <div
                    key={req.id}
                    className="p-4 rounded-2xl bg-slate-900 border border-slate-800 flex flex-col sm:flex-row sm:items-center gap-3 justify-between hover:border-slate-700 transition-colors"
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-2 flex-wrap mb-1">
                        <span
                          className={`text-[10px] font-bold px-2 py-0.5 rounded-full ${
                            req.status === 'pending'
                              ? 'bg-amber-500 text-slate-950 font-black'
                              : req.status === 'approved'
                              ? 'bg-emerald-500 text-slate-950 font-bold'
                              : 'bg-rose-500 text-white font-bold'
                          }`}
                        >
                          {req.status === 'pending'
                            ? 'بانتظار التحقق من التحويل'
                            : req.status === 'approved'
                            ? 'معتمد وتم الشحن ✓'
                            : 'مرفوض ✗'}
                        </span>
                        <span className="text-xs text-slate-400 font-semibold">{req.method}</span>
                      </div>
                      <div className="font-bold text-sm text-white truncate">
                        {u ? u.fullName : req.userId}
                        {u && <span className="text-slate-400 text-xs font-mono ms-2">(@{u.username})</span>}
                      </div>
                      {req.reference && (
                        <div className="text-xs text-amber-300 font-mono mt-1">
                          رقم المرجع / الحوالة: {req.reference}
                        </div>
                      )}
                    </div>

                    <div className="flex items-center gap-3 shrink-0">
                      <div className="text-end">
                        <div className="font-black text-emerald-400 font-mono text-base">
                          ${(req.amount || 0).toFixed(2)}
                        </div>
                        <div className="text-[10px] text-slate-400">مبلغ الإيداع</div>
                      </div>

                      {req.status === 'pending' && onUpdateMoneyRequest && (
                        <div className="flex items-center gap-2">
                          <button
                            onClick={() => onUpdateMoneyRequest('depositRequests', req.id, 'approved')}
                            className="px-3 py-1.5 rounded-xl bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-bold transition-all shadow-md shadow-emerald-600/20"
                          >
                            تأكيد الاستلام والشحن
                          </button>
                          <button
                            onClick={() => onUpdateMoneyRequest('depositRequests', req.id, 'rejected')}
                            className="px-3 py-1.5 rounded-xl bg-slate-800 hover:bg-rose-600 text-slate-300 hover:text-white text-xs font-bold transition-all"
                          >
                            رفض
                          </button>
                        </div>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}

      {/* 3. RELEASABLE EARNINGS (30-day hold passed) */}
      {subTab === 'releasable' && (
        <div className="space-y-4">
          <div>
            <h4 className="font-black text-white text-sm">
              أرباح انقضت فترة تجميدها (30 يوماً) وجاهزة للتحرير للسحب ({releasableEarnings.length})
            </h4>
            <p className="text-xs text-slate-400 mt-0.5">
              هذه المبالغ استوفت فترة الضمان، والضغط على "تحرير المبلغ" ينقلها من الأرباح المجمّدة إلى الرصيد المتاح للسحب.
            </p>
          </div>

          {releasableEarnings.length === 0 ? (
            <div className="p-10 rounded-2xl bg-slate-900 border border-slate-800 text-center text-sm text-slate-400">
              لا توجد أرباح تجاوزت فترة التجميد (30 يوماً) في الوقت الحالي.
            </div>
          ) : (
            <div className="space-y-3">
              {releasableEarnings.map((earning) => {
                const u = users.find((x) => x.id === earning.userId);
                return (
                  <div
                    key={earning.id}
                    className="p-4 rounded-2xl bg-slate-900 border border-slate-800 flex flex-col sm:flex-row sm:items-center gap-3 justify-between hover:border-slate-700 transition-colors"
                  >
                    <div className="min-w-0">
                      <div className="font-bold text-sm text-white truncate">
                        {u ? u.fullName : earning.userId}
                      </div>
                      <div className="text-xs text-slate-400 mt-0.5">
                        {earning.description || earning.source} • جاهز منذ{' '}
                        {new Date(earning.releasableAt).toLocaleDateString('ar-EG')}
                      </div>
                    </div>

                    <div className="flex items-center gap-3 shrink-0">
                      <div className="font-black text-emerald-400 font-mono text-base">
                        ${earning.amount.toFixed(2)}
                      </div>
                      {onReleaseEarning && (
                        <button
                          onClick={() => onReleaseEarning(earning)}
                          className="px-3.5 py-1.5 rounded-xl bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-bold transition-all shadow-md shadow-emerald-600/20"
                        >
                          تحرير للسحب المباشر
                        </button>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}

      {/* 4. LOCKED ARTICLE SALES */}
      {subTab === 'locked_sales' && (
        <div className="space-y-4">
          <div className="flex items-center justify-between">
            <h4 className="font-black text-white text-sm">
              طلبات شراء المقالات واشتراكات الذكاء الاصطناعي ({purchaseRequests.length})
            </h4>
          </div>

          {purchaseRequests.length === 0 ? (
            <div className="p-10 rounded-2xl bg-slate-900 border border-slate-800 text-center text-sm text-slate-400">
              لا توجد طلبات شراء أو اشتراكات معلّقة حالياً.
            </div>
          ) : (
            <div className="space-y-3">
              {purchaseRequests.map((req) => {
                const buyer: any = users.find((x) => x.id === req.buyerId || x.id === req.userId);
                const writer: any = users.find((x) => x.id === req.writerId);
                const isSubscriptionRequest = typeof req.articleId === 'string' && req.articleId.startsWith('subscription_');
                const writerShare = isSubscriptionRequest ? 0 : (req.amount || 0) * REVENUE_SHARES.LOCKED_ARTICLES.WRITER;
                return (
                  <div
                    key={req.id}
                    className="p-4 rounded-2xl bg-slate-900 border border-slate-800 flex flex-col sm:flex-row sm:items-center gap-3 justify-between hover:border-slate-700 transition-colors"
                  >
                    <div className="min-w-0 flex-1">
                      <span
                        className={`text-[10px] font-bold px-2 py-0.5 rounded-full ${
                          req.status === 'pending'
                            ? 'bg-amber-500 text-slate-950 font-black'
                            : req.status === 'approved'
                            ? 'bg-emerald-500 text-slate-950 font-bold'
                            : 'bg-rose-500 text-white font-bold'
                        }`}
                      >
                        {req.status === 'pending'
                          ? 'بانتظار الاعتماد'
                          : req.status === 'approved'
                          ? 'معتمد ومفتوح للمشتري ✓'
                          : 'مرفوض ✗'}
                      </span>
                      <div className="font-bold text-sm text-white mt-1 truncate">
                        {req.articleTitle || req.articleId}
                      </div>
                      <div className="text-xs text-slate-400 mt-0.5">
                        المشتري: {buyer ? buyer.fullName : req.buyerId}
                        {isSubscriptionRequest ? ' • اشتراك الذكاء الاصطناعي' : <> • الكاتب: {writer ? writer.fullName : req.writerId}</>}
                      </div>
                      {typeof req.paymentReference === 'string' && req.paymentReference.trim() && (
                        <div className="mt-2 rounded-lg border border-slate-700 bg-slate-950/70 px-3 py-2 text-xs text-slate-300">
                          <span className="font-bold text-slate-400">مرجع الدفع:</span>{' '}
                          <code className="break-all select-all">{req.paymentReference}</code>
                        </div>
                      )}
                    </div>

                    <div className="flex items-center gap-3 shrink-0">
                      <div className="text-end">
                        <div className="font-black text-amber-400 font-mono text-base">
                          ${(req.amount || 0).toFixed(2)}
                        </div>
                        <div className="text-[10px] text-slate-400">
                          {isSubscriptionRequest ? 'اشتراك منصة — لا توجد حصة كاتب' : `حصة الكاتب 85%: ${writerShare.toFixed(2)}`}
                        </div>
                      </div>

                      {req.status === 'pending' && onUpdatePurchaseRequest && (
                        <div className="flex items-center gap-2">
                          <button
                            onClick={() => onUpdatePurchaseRequest(req.id, 'approved')}
                            className="px-3 py-1.5 rounded-xl bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-bold transition-all shadow-md shadow-emerald-600/20"
                          >
                            اعتماد
                          </button>
                          <button
                            onClick={() => onUpdatePurchaseRequest(req.id, 'rejected')}
                            className="px-3 py-1.5 rounded-xl bg-slate-800 hover:bg-rose-600 text-slate-300 hover:text-white text-xs font-bold transition-all"
                          >
                            رفض
                          </button>
                        </div>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}

      {/* 5. AD REVENUE ACCOUNTING */}
      {subTab === 'ad_accounting' && (
        <div className="space-y-5">
          <div className="p-4 rounded-2xl bg-slate-900 border border-slate-800">
            <h4 className="font-black text-white text-sm">احتساب أرباح إعلانات الكُتّاب وتصفية الأحداث</h4>
            <p className="text-xs text-slate-400 mt-1 leading-relaxed">
              يتم جمع أحداث المشاهدات والنقرات من القراء تلقائياً. يقوم النظام أدناه بفحص كل حدث، وعزل
              النقرات المشبوهة أو السريعة، ثم احتساب الحصص الصالحة وإيداعها في الأرباح المجمّدة للكتاب.
            </p>
          </div>

          <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
            <div className="p-4 rounded-2xl bg-slate-900 border border-slate-800">
              <div className="text-2xl font-black text-white font-mono">{unprocessedEvents.length}</div>
              <div className="text-xs text-slate-400 mt-1">أحداث غير معالجة</div>
            </div>
            <div className="p-4 rounded-2xl bg-slate-900 border border-emerald-500/30">
              <div className="text-2xl font-black text-emerald-400 font-mono">{validEvents.length}</div>
              <div className="text-xs text-slate-400 mt-1">أحداث صالحة للفوترة</div>
            </div>
            <div className="p-4 rounded-2xl bg-slate-900 border border-rose-500/30">
              <div className="text-2xl font-black text-rose-400 font-mono">{suspiciousEvents.length}</div>
              <div className="text-xs text-slate-400 mt-1">أحداث مشبوهة (محجوبة)</div>
            </div>
            <div className="p-4 rounded-2xl bg-slate-900 border border-amber-500/30">
              <div className="text-2xl font-black text-amber-400 font-mono">
                ${totalValidCost.toFixed(2)}
              </div>
              <div className="text-xs text-slate-400 mt-1">إجمالي المستحق</div>
            </div>
          </div>

          {Object.keys(writerShares).length > 0 && (
            <div className="p-4 rounded-2xl bg-slate-900 border border-slate-800 space-y-2">
              <h5 className="font-bold text-white text-xs mb-2">حصص الكُتّاب المستحقة من الدفعة الحالية:</h5>
              {Object.entries(writerShares).map(([wId, amt]) => {
                const w = users.find((u) => u.id === wId);
                const numericAmt = typeof amt === 'number' ? amt : Number(amt) || 0;
                return (
                  <div key={wId} className="flex items-center justify-between text-xs py-1 border-b border-slate-800/60 last:border-0">
                    <span className="text-slate-300 font-medium">{w ? w.fullName : wId}</span>
                    <span className="font-mono font-bold text-emerald-400">
                      ${numericAmt.toFixed(4)}
                    </span>
                  </div>
                );
              })}
            </div>
          )}

          {suspiciousEvents.length > 0 && (
            <div className="p-4 rounded-2xl bg-rose-500/10 border border-rose-500/30">
              <h5 className="font-bold text-rose-300 text-xs mb-2">
                أحداث مشبوهة رصدها درع الأمان — لن تُحتسب:
              </h5>
              <div className="space-y-2 max-h-56 overflow-y-auto">
                {suspiciousEvents.slice(0, 20).map((ev: any) => (
                  <div key={ev.id} className="p-2.5 rounded-xl bg-slate-900/80 text-xs">
                    <div className="flex items-center justify-between text-slate-300">
                      <span className="font-bold">
                        {ev.eventType === 'click' ? 'نقرة إعلان' : 'ظهور إعلان'}
                      </span>
                      <span className="text-slate-500 font-mono text-[10px]">{ev.slotId}</span>
                    </div>
                    <ul className="mt-1 space-y-0.5 pe-3 text-[11px] text-rose-300">
                      {ev.reasons?.map((r: string, idx: number) => (
                        <li key={idx} className="list-disc">{r}</li>
                      ))}
                    </ul>
                  </div>
                ))}
              </div>
            </div>
          )}

          {unprocessedEvents.length > 0 && onProcessAdEvents && (
            <button
              onClick={onProcessAdEvents}
              className="w-full py-3.5 rounded-2xl bg-emerald-600 hover:bg-emerald-500 text-white font-extrabold text-xs transition-all shadow-lg shadow-emerald-600/20"
            >
              احتساب الأحداث الصالحة وإيداع الأرباح للكتّاب الآن
            </button>
          )}

          {/* عائد الكاتب من مشاهدات الشبكات الخارجية (سعر تقديري ثابت) —
              منفصل تماماً عن الحملات الداخلية أعلاه. */}
          <div className="p-4 rounded-2xl bg-slate-900 border border-slate-800 space-y-3">
            <div>
              <h4 className="font-black text-white text-sm">عائد الكُتّاب من إعلانات الشبكات الخارجية</h4>
              <p className="text-xs text-slate-400 mt-1 leading-relaxed">
                مشاهدات موثّقة (نفس شرط الرؤية الحقيقية) لإعلانات الشبكة الخارجية داخل مقالات/ملفات الكُتّاب،
                محسوبة بسعر تقديري ثابت ${estimatedExternalCpmUsd.toFixed(2)} لكل 1000 مشاهدة (قابل للتعديل من
                قسم الشبكات الخارجية)، مستقلة تماماً عن أرباحك الحقيقية في لوحة الشبكة نفسها.
              </p>
            </div>
            <div className="grid grid-cols-2 gap-3">
              <div className="p-3 rounded-xl bg-slate-950 border border-slate-800">
                <div className="text-xl font-black text-white font-mono">{externalViewCount}</div>
                <div className="text-[11px] text-slate-400 mt-0.5">مشاهدة غير معالَجة</div>
              </div>
              <div className="p-3 rounded-xl bg-slate-950 border border-amber-500/30">
                <div className="text-xl font-black text-amber-400 font-mono">${externalTotalUsd.toFixed(2)}</div>
                <div className="text-[11px] text-slate-400 mt-0.5">إجمالي حصص الكُتّاب المستحقة</div>
              </div>
            </div>
            {Object.keys(externalWriterShares).length > 0 && (
              <div className="space-y-1.5 pt-1">
                {Object.entries(externalWriterShares).map(([wId, amt]) => {
                  const w = users.find((u) => u.id === wId);
                  const numericAmt = typeof amt === 'number' ? amt : Number(amt) || 0;
                  return (
                    <div key={wId} className="flex items-center justify-between text-xs py-1 border-b border-slate-800/60 last:border-0">
                      <span className="text-slate-300 font-medium">{w ? w.fullName : wId}</span>
                      <span className="font-mono font-bold text-emerald-400">${numericAmt.toFixed(4)}</span>
                    </div>
                  );
                })}
              </div>
            )}
            {externalViewCount > 0 && onProcessExternalAdRevenue && (
              <button
                onClick={onProcessExternalAdRevenue}
                className="w-full py-3 rounded-2xl bg-blue-600 hover:bg-blue-500 text-white font-extrabold text-xs transition-all shadow-lg shadow-blue-600/20"
              >
                احتساب عائد الإعلانات الخارجية وإيداعه للكُتّاب الآن
              </button>
            )}
          </div>
        </div>
      )}

      {/* 6. MANUAL BALANCE ADJUSTMENTS AUDIT LOG — يجيب صراحة على "من أين
          جاء هذا الرصيد؟" لأي حساب (بما فيه حساب المالك نفسه): كل رصيد لم
          يأتِ من إيداع أو ربح حقيقي مُسجَّل هنا كتعديل يدوي من أدمن محدَّد،
          بسبب مذكور، وتاريخ دقيق. */}
      {subTab === 'audit_log' && (
        <div className="space-y-4">
          <div className="p-4 rounded-2xl bg-slate-900 border border-slate-800">
            <h4 className="font-black text-white text-sm">سجل تعديلات الرصيد اليدوية ({manualBalanceAdjustments.length})</h4>
            <p className="text-xs text-slate-400 mt-1 leading-relaxed">
              أي رصيد في حساب مستخدم (بما فيه حساب المالك) لا يقابله إيداع حقيقي أو ربح فعلي من مبيعات/إعلانات، فمصدره على الأرجح أحد التعديلات المسجَّلة هنا — من عدّله، لمن، كم، ولماذا.
            </p>
          </div>

          {manualBalanceAdjustments.length === 0 ? (
            <div className="p-10 rounded-2xl bg-slate-900 border border-slate-800 text-center text-sm text-slate-400">
              لا توجد أي تعديلات رصيد يدوية مسجَّلة — كل الأرصدة الحالية جاءت من إيداعات أو أرباح حقيقية فقط.
            </div>
          ) : (
            <div className="space-y-2.5">
              {manualBalanceAdjustments.map((adj: any) => {
                const target = users.find((u) => u.id === adj.userId);
                const adjuster = users.find((u) => u.id === adj.adjustedBy);
                return (
                  <div
                    key={adj.id}
                    className="p-4 rounded-2xl bg-slate-900 border border-slate-800 flex flex-col sm:flex-row sm:items-center gap-3 justify-between hover:border-slate-700 transition-colors"
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-2 flex-wrap mb-1">
                        <span className="text-[10px] font-bold px-2 py-0.5 rounded-full bg-slate-800 text-slate-300 font-mono">
                          {adj.field === 'walletBalance'
                            ? 'رصيد المحفظة'
                            : adj.field === 'availableBalance'
                            ? 'الرصيد القابل للسحب'
                            : adj.field === 'pendingEarnings'
                            ? 'أرباح مجمَّدة'
                            : adj.field === 'lifetimeEarnings'
                            ? 'إجمالي الأرباح'
                            : adj.field}
                        </span>
                        {adj.createdAt && (
                          <span className="text-[11px] text-slate-500">
                            {new Date(adj.createdAt).toLocaleString('ar-EG')}
                          </span>
                        )}
                      </div>
                      <div className="font-bold text-sm text-white truncate">
                        الحساب: {target ? target.fullName : adj.userId}
                        {target && <span className="text-slate-400 text-xs font-mono ms-2">(@{target.username})</span>}
                      </div>
                      <div className="text-xs text-slate-400 mt-0.5">
                        عدَّله: {adjuster ? adjuster.fullName : adj.adjustedBy || 'غير معروف'}
                      </div>
                      {adj.reason && (
                        <div className="text-xs text-brand-300 mt-1">السبب: {adj.reason}</div>
                      )}
                    </div>

                    <div className="text-end shrink-0">
                      <div className={`font-black font-mono text-base ${adj.amount >= 0 ? 'text-emerald-400' : 'text-rose-400'}`}>
                        {adj.amount >= 0 ? '+' : ''}${Number(adj.amount || 0).toFixed(2)}
                      </div>
                      <div className="text-[10px] text-slate-400">
                        الرصيد الجديد: ${Number(adj.newValue || 0).toFixed(2)}
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}
    </div>
  );
};
