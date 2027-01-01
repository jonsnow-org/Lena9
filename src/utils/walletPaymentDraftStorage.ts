export type WalletPaymentKeyKind =
  | 'stripeDeposit'
  | 'cryptoInvoice'
  | 'cardBridge'
  | 'automatedPayout';

export interface WalletPaymentDraft {
  userId: string;
  depositAmount: number;
  withdrawAmount: number;
  stripeDepositKey: string;
  cryptoInvoiceKey: string;
  cardBridgeKey: string;
  automatedPayoutKey: string;
}

export interface WalletPaymentDraftStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
}

const STORAGE_PREFIX = 'literium:wallet-payment-draft:v1:';
const KEY_PATTERN = /^[A-Za-z0-9_-]{16,128}$/;

function createKey(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  throw new Error('Secure random payment keys are not available in this browser.');
}

function validAmount(value: unknown, fallback: number): number {
  const amount = Number(value);
  return Number.isFinite(amount) && amount >= 0 && amount <= 50000 ? amount : fallback;
}

function validKey(value: unknown): string {
  const key = String(value || '');
  return KEY_PATTERN.test(key) ? key : createKey();
}

function storageKey(userId: string): string {
  return `${STORAGE_PREFIX}${encodeURIComponent(userId)}`;
}

export function createWalletPaymentDraft(
  userId: string | null | undefined,
  depositAmount: number,
  withdrawAmount: number
): WalletPaymentDraft {
  return {
    userId: String(userId || ''),
    depositAmount: validAmount(depositAmount, 20),
    withdrawAmount: validAmount(withdrawAmount, 50),
    stripeDepositKey: createKey(),
    cryptoInvoiceKey: createKey(),
    cardBridgeKey: createKey(),
    automatedPayoutKey: createKey()
  };
}

/**
 * Loads and normalizes the user's current-tab payment draft. The raw keys are
 * non-authorizing replay identifiers; Firebase authentication is still required
 * for every finance request. Storage failures degrade to fresh in-memory keys.
 */
export function loadWalletPaymentDraft(
  storage: WalletPaymentDraftStorage | null,
  userId: string | null | undefined,
  fallbackDepositAmount: number,
  fallbackWithdrawAmount: number
): WalletPaymentDraft {
  const uid = String(userId || '');
  const fallback = createWalletPaymentDraft(uid, fallbackDepositAmount, fallbackWithdrawAmount);
  if (!storage || !uid) return fallback;

  try {
    const raw = storage.getItem(storageKey(uid));
    if (raw) {
      const saved = JSON.parse(raw) as Partial<WalletPaymentDraft>;
      if (saved.userId === uid) {
        const normalized: WalletPaymentDraft = {
          userId: uid,
          depositAmount: validAmount(saved.depositAmount, fallback.depositAmount),
          withdrawAmount: validAmount(saved.withdrawAmount, fallback.withdrawAmount),
          stripeDepositKey: validKey(saved.stripeDepositKey),
          cryptoInvoiceKey: validKey(saved.cryptoInvoiceKey),
          cardBridgeKey: validKey(saved.cardBridgeKey),
          automatedPayoutKey: validKey(saved.automatedPayoutKey)
        };
        storage.setItem(storageKey(uid), JSON.stringify(normalized));
        return normalized;
      }
    }
  } catch {
    // Storage may be unavailable, full, or contain an invalid/old payload.
  }

  try {
    storage.setItem(storageKey(uid), JSON.stringify(fallback));
  } catch {
    // Keep the app usable with the in-memory draft when storage is blocked.
  }
  return fallback;
}

export function persistWalletPaymentDraft(
  storage: WalletPaymentDraftStorage | null,
  draft: WalletPaymentDraft
): void {
  if (!storage || !draft.userId) return;
  try {
    storage.setItem(storageKey(draft.userId), JSON.stringify(draft));
  } catch {
    // The finance server remains authoritative; this only improves safe retries.
  }
}

export function loadBrowserWalletPaymentDraft(
  userId: string | null | undefined,
  fallbackDepositAmount: number,
  fallbackWithdrawAmount: number
): WalletPaymentDraft {
  let storage: WalletPaymentDraftStorage | null = null;
  try {
    if (typeof window !== 'undefined') storage = window.sessionStorage;
  } catch {
    storage = null;
  }
  return loadWalletPaymentDraft(storage, userId, fallbackDepositAmount, fallbackWithdrawAmount);
}

export function persistBrowserWalletPaymentDraft(draft: WalletPaymentDraft): void {
  let storage: WalletPaymentDraftStorage | null = null;
  try {
    if (typeof window !== 'undefined') storage = window.sessionStorage;
  } catch {
    storage = null;
  }
  persistWalletPaymentDraft(storage, draft);
}

export function updateWalletDepositAmount(draft: WalletPaymentDraft, amount: number): WalletPaymentDraft {
  return {
    ...draft,
    depositAmount: validAmount(amount, draft.depositAmount),
    stripeDepositKey: createKey(),
    cryptoInvoiceKey: createKey(),
    cardBridgeKey: createKey()
  };
}

export function updateWalletWithdrawAmount(draft: WalletPaymentDraft, amount: number): WalletPaymentDraft {
  return {
    ...draft,
    withdrawAmount: validAmount(amount, draft.withdrawAmount),
    automatedPayoutKey: createKey()
  };
}

export function rotateWalletPaymentDraftKey(
  draft: WalletPaymentDraft,
  kind: WalletPaymentKeyKind
): WalletPaymentDraft {
  switch (kind) {
    case 'stripeDeposit':
      return { ...draft, stripeDepositKey: createKey() };
    case 'cryptoInvoice':
      return { ...draft, cryptoInvoiceKey: createKey() };
    case 'cardBridge':
      return { ...draft, cardBridgeKey: createKey() };
    case 'automatedPayout':
      return { ...draft, automatedPayoutKey: createKey() };
  }
}
