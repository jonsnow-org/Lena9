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
  removeItem?(key: string): void;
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


export type ManualFinanceRequestMode = 'deposit' | 'payout';

export interface ManualFinanceRequestPayload {
  amount: number;
  method: string;
  referenceOrDestination: string;
}

interface StoredManualFinanceRequestKey {
  payloadHash: string;
  idempotencyKey: string;
}

interface StoredManualFinanceRequestKeys {
  entries: StoredManualFinanceRequestKey[];
}

/**
 * Hash the complete request in memory. We persist only this digest and the
 * idempotency key: never the user's transfer reference or payout destination.
 */
async function manualFinancePayloadHash(
  userId: string,
  mode: ManualFinanceRequestMode,
  payload: ManualFinanceRequestPayload
): Promise<string> {
  if (typeof crypto === 'undefined' || !crypto.subtle || typeof TextEncoder === 'undefined') {
    throw new Error('Secure request fingerprinting is unavailable.');
  }
  const canonical = JSON.stringify([
    'literium-manual-finance-v1',
    userId,
    mode,
    Math.round(Number(payload.amount) * 100) / 100,
    String(payload.method || '').trim(),
    String(payload.referenceOrDestination || '').trim()
  ]);
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(canonical));
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, '0')).join('');
}

function manualFinanceStorageKey(userId: string, mode: ManualFinanceRequestMode): string {
  return `${STORAGE_PREFIX}${encodeURIComponent(userId)}:manual:${mode}`;
}

function readManualFinanceRequestEntries(raw: string | null): StoredManualFinanceRequestKey[] {
  if (!raw) return [];
  try {
    const saved = JSON.parse(raw) as Partial<StoredManualFinanceRequestKeys & StoredManualFinanceRequestKey>;
    const candidates = Array.isArray(saved.entries)
      ? saved.entries
      : saved.payloadHash && saved.idempotencyKey ? [{ payloadHash: saved.payloadHash, idempotencyKey: saved.idempotencyKey }] : [];
    return candidates
      .filter((item): item is StoredManualFinanceRequestKey =>
        !!item &&
        typeof item.payloadHash === 'string' &&
        /^[a-f0-9]{64}$/.test(item.payloadHash) &&
        typeof item.idempotencyKey === 'string' &&
        KEY_PATTERN.test(item.idempotencyKey)
      )
      .slice(-10);
  } catch {
    return [];
  }
}

export async function getManualFinanceRequestKey(
  storage: WalletPaymentDraftStorage | null,
  userId: string,
  mode: ManualFinanceRequestMode,
  payload: ManualFinanceRequestPayload
): Promise<string> {
  const uid = String(userId || '').trim();
  if (!uid) throw new Error('يجب تسجيل الدخول أولاً.');
  const payloadHash = await manualFinancePayloadHash(uid, mode, payload);
  const keyName = manualFinanceStorageKey(uid, mode);
  const entries = storage ? (() => {
    try { return readManualFinanceRequestEntries(storage.getItem(keyName)); }
    catch { return []; }
  })() : [];

  const existing = entries.find((item) => item.payloadHash === payloadHash);
  if (existing) return existing.idempotencyKey;

  const idempotencyKey = createKey();
  if (storage) {
    try {
      const next: StoredManualFinanceRequestKeys = {
        entries: [...entries, { payloadHash, idempotencyKey }].slice(-10)
      };
      storage.setItem(keyName, JSON.stringify(next));
    } catch {
      // Session storage is an optional retry aid, never a finance authority.
    }
  }
  return idempotencyKey;
}

export async function clearManualFinanceRequestKey(
  storage: WalletPaymentDraftStorage | null,
  userId: string,
  mode: ManualFinanceRequestMode,
  payload: ManualFinanceRequestPayload,
  expectedKey: string
): Promise<void> {
  if (!storage || !userId) return;
  try {
    const keyName = manualFinanceStorageKey(userId, mode);
    const entries = readManualFinanceRequestEntries(storage.getItem(keyName));
    const payloadHash = await manualFinancePayloadHash(userId, mode, payload);
    const next = entries.filter((item) => !(item.payloadHash === payloadHash && item.idempotencyKey === expectedKey));
    if (next.length === entries.length) return;
    if (next.length) {
      storage.setItem(keyName, JSON.stringify({ entries: next } satisfies StoredManualFinanceRequestKeys));
    } else if (storage.removeItem) {
      storage.removeItem(keyName);
    } else {
      storage.setItem(keyName, JSON.stringify({ entries: [] } satisfies StoredManualFinanceRequestKeys));
    }
  } catch {
    // A cleanup failure must never turn a completed request into a retry with a new key.
  }
}

export async function getBrowserManualFinanceRequestKey(
  userId: string,
  mode: ManualFinanceRequestMode,
  payload: ManualFinanceRequestPayload
): Promise<string> {
  let storage: WalletPaymentDraftStorage | null = null;
  try {
    if (typeof window !== 'undefined') storage = window.sessionStorage;
  } catch {
    storage = null;
  }
  return getManualFinanceRequestKey(storage, userId, mode, payload);
}

export async function clearBrowserManualFinanceRequestKey(
  userId: string,
  mode: ManualFinanceRequestMode,
  payload: ManualFinanceRequestPayload,
  expectedKey: string
): Promise<void> {
  let storage: WalletPaymentDraftStorage | null = null;
  try {
    if (typeof window !== 'undefined') storage = window.sessionStorage;
  } catch {
    storage = null;
  }
  await clearManualFinanceRequestKey(storage, userId, mode, payload, expectedKey);
}
