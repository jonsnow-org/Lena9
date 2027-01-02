export interface LiteriumFinanceLedgerEntry {
  id: string;
  userId: string;
  requestId: string;
  kind: 'DEPOSIT_CREDIT' | 'PAYOUT_RESERVED' | 'PAYOUT_SETTLED' | 'PAYOUT_RESERVATION_REFUND' | 'PAYOUT_PAID_LEGACY_DEBIT' | 'SUBSCRIPTION_PURCHASE_DEBIT' | 'MANUAL_BALANCE_ADJUSTMENT' | 'EARNING_HOLD_RELEASED';
  amount: number;
  requestedAmount?: number;
  overpaymentAmount?: number;
  currency: 'USD';
  direction: 'credit' | 'debit' | 'settlement' | 'transfer';
  method: string;
  provider?: string;
  providerRef?: string;
  status: 'reserved' | 'completed' | 'pending';
  source?: 'user_verification' | 'admin_review' | 'stripe_webhook' | 'nowpayments_ipn';
  performedBy: string;
  verifiedByUserId?: string;
  createdAt: string;
}

export type LiteriumFinanceLedgerPreview = Pick<
  LiteriumFinanceLedgerEntry,
  | 'id'
  | 'userId'
  | 'requestId'
  | 'kind'
  | 'amount'
  | 'requestedAmount'
  | 'overpaymentAmount'
  | 'currency'
  | 'direction'
  | 'method'
  | 'providerRef'
  | 'status'
  | 'createdAt'
>;
