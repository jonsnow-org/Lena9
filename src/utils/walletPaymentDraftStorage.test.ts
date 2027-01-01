import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  loadWalletPaymentDraft,
  persistWalletPaymentDraft,
  rotateWalletPaymentDraftKey,
  updateWalletDepositAmount,
  updateWalletWithdrawAmount,
  type WalletPaymentDraftStorage
} from './walletPaymentDraftStorage';

class MemoryStorage implements WalletPaymentDraftStorage {
  private values = new Map<string, string>();
  getItem(key: string): string | null { return this.values.get(key) ?? null; }
  setItem(key: string, value: string): void { this.values.set(key, value); }
  removeItem(key: string): void { this.values.delete(key); }
}

test('restores the same user payment keys and draft amounts after a reload', () => {
  const storage = new MemoryStorage();
  const first = loadWalletPaymentDraft(storage, 'user-a', 20, 50);
  const changed = updateWalletDepositAmount(first, 125);
  const payoutChanged = updateWalletWithdrawAmount(changed, 240);
  persistWalletPaymentDraft(storage, payoutChanged);

  const restored = loadWalletPaymentDraft(storage, 'user-a', 20, 50);
  assert.equal(restored.depositAmount, 125);
  assert.equal(restored.withdrawAmount, 240);
  assert.equal(restored.stripeDepositKey, payoutChanged.stripeDepositKey);
  assert.equal(restored.cryptoInvoiceKey, payoutChanged.cryptoInvoiceKey);
  assert.equal(restored.cardBridgeKey, payoutChanged.cardBridgeKey);
  assert.equal(restored.automatedPayoutKey, payoutChanged.automatedPayoutKey);
});

test('keeps one user’s draft isolated from another user', () => {
  const storage = new MemoryStorage();
  const userA = loadWalletPaymentDraft(storage, 'user-a', 20, 50);
  const userB = loadWalletPaymentDraft(storage, 'user-b', 20, 50);
  assert.notEqual(userA.cryptoInvoiceKey, userB.cryptoInvoiceKey);
  assert.notEqual(userA.automatedPayoutKey, userB.automatedPayoutKey);

  const restoredA = loadWalletPaymentDraft(storage, 'user-a', 20, 50);
  assert.equal(restoredA.cryptoInvoiceKey, userA.cryptoInvoiceKey);
});

test('changing deposit amount rotates only deposit keys', () => {
  const storage = new MemoryStorage();
  const initial = loadWalletPaymentDraft(storage, 'user-a', 20, 50);
  const next = updateWalletDepositAmount(initial, 75);

  assert.equal(next.depositAmount, 75);
  assert.notEqual(next.stripeDepositKey, initial.stripeDepositKey);
  assert.notEqual(next.cryptoInvoiceKey, initial.cryptoInvoiceKey);
  assert.notEqual(next.cardBridgeKey, initial.cardBridgeKey);
  assert.equal(next.automatedPayoutKey, initial.automatedPayoutKey);
});

test('changing payout amount rotates only the payout key', () => {
  const storage = new MemoryStorage();
  const initial = loadWalletPaymentDraft(storage, 'user-a', 20, 50);
  const next = updateWalletWithdrawAmount(initial, 300);

  assert.equal(next.withdrawAmount, 300);
  assert.notEqual(next.automatedPayoutKey, initial.automatedPayoutKey);
  assert.equal(next.stripeDepositKey, initial.stripeDepositKey);
  assert.equal(next.cryptoInvoiceKey, initial.cryptoInvoiceKey);
  assert.equal(next.cardBridgeKey, initial.cardBridgeKey);
});

test('rotating a completed checkout key preserves other in-flight operations', () => {
  const storage = new MemoryStorage();
  const initial = loadWalletPaymentDraft(storage, 'user-a', 20, 50);
  const next = rotateWalletPaymentDraftKey(initial, 'cryptoInvoice');

  assert.notEqual(next.cryptoInvoiceKey, initial.cryptoInvoiceKey);
  assert.equal(next.stripeDepositKey, initial.stripeDepositKey);
  assert.equal(next.cardBridgeKey, initial.cardBridgeKey);
  assert.equal(next.automatedPayoutKey, initial.automatedPayoutKey);
});


test('manual finance request key survives reload for the exact same user and payload', async () => {
  const { getManualFinanceRequestKey } = await import('./walletPaymentDraftStorage');
  const storage = new MemoryStorage();
  const payload = { amount: 125, method: 'usdt_crypto', referenceOrDestination: 'tx-reference-001' };

  const first = await getManualFinanceRequestKey(storage, 'user-a', 'deposit', payload);
  const afterReload = await getManualFinanceRequestKey(storage, 'user-a', 'deposit', payload);
  assert.equal(afterReload, first);
});

test('manual request keys are isolated by user and request mode', async () => {
  const { getManualFinanceRequestKey } = await import('./walletPaymentDraftStorage');
  const storage = new MemoryStorage();
  const payload = { amount: 75, method: 'bank_transfer', referenceOrDestination: 'private-value' };

  const userA = await getManualFinanceRequestKey(storage, 'user-a', 'deposit', payload);
  const userB = await getManualFinanceRequestKey(storage, 'user-b', 'deposit', payload);
  const payout = await getManualFinanceRequestKey(storage, 'user-a', 'payout', payload);
  assert.notEqual(userA, userB);
  assert.notEqual(userA, payout);
});

test('changing amount, method or reference creates a different manual request key', async () => {
  const { getManualFinanceRequestKey } = await import('./walletPaymentDraftStorage');
  const storage = new MemoryStorage();
  const base = { amount: 100, method: 'bank_transfer', referenceOrDestination: 'ref-100' };
  const first = await getManualFinanceRequestKey(storage, 'user-a', 'deposit', base);
  const amountChanged = await getManualFinanceRequestKey(storage, 'user-a', 'deposit', { ...base, amount: 101 });
  const methodChanged = await getManualFinanceRequestKey(storage, 'user-a', 'deposit', { ...base, method: 'usdt_crypto' });
  const referenceChanged = await getManualFinanceRequestKey(storage, 'user-a', 'deposit', { ...base, referenceOrDestination: 'ref-101' });

  assert.notEqual(first, amountChanged);
  assert.notEqual(first, methodChanged);
  assert.notEqual(first, referenceChanged);
});

test('confirmed manual request cleanup permits a new later request with the same payload', async () => {
  const { getManualFinanceRequestKey, clearManualFinanceRequestKey } = await import('./walletPaymentDraftStorage');
  const storage = new MemoryStorage();
  const payload = { amount: 100, method: 'bank_transfer', referenceOrDestination: 'ref-later' };
  const first = await getManualFinanceRequestKey(storage, 'user-a', 'deposit', payload);
  await clearManualFinanceRequestKey(storage, 'user-a', 'deposit', payload, first);
  const next = await getManualFinanceRequestKey(storage, 'user-a', 'deposit', payload);

  assert.notEqual(next, first);
});

test('manual request storage contains no raw transfer reference or payout destination', async () => {
  const { getManualFinanceRequestKey } = await import('./walletPaymentDraftStorage');
  const storage = new MemoryStorage();
  const secretValue = 'TRX_PRIVATE_REFERENCE_987654321';
  await getManualFinanceRequestKey(
    storage,
    'user-a',
    'payout',
    { amount: 90, method: 'usdt_crypto', referenceOrDestination: secretValue }
  );
  const serialized = (storage as any).values as Map<string, string>;
  const values = Array.from(serialized.values()).join('\n');

  assert.equal(values.includes(secretValue), false);
  assert.match(values, /payloadHash/);
  assert.match(values, /idempotencyKey/);
});


test('keeps multiple unresolved manual payloads so switching forms does not discard a retry key', async () => {
  const { getManualFinanceRequestKey } = await import('./walletPaymentDraftStorage');
  const storage = new MemoryStorage();
  const firstPayload = { amount: 40, method: 'bank_transfer', referenceOrDestination: 'ref-a' };
  const secondPayload = { amount: 55, method: 'usdt_crypto', referenceOrDestination: 'tx-b' };

  const firstKey = await getManualFinanceRequestKey(storage, 'user-a', 'deposit', firstPayload);
  const secondKey = await getManualFinanceRequestKey(storage, 'user-a', 'deposit', secondPayload);
  const firstRetry = await getManualFinanceRequestKey(storage, 'user-a', 'deposit', firstPayload);

  assert.equal(firstRetry, firstKey);
  assert.notEqual(secondKey, firstKey);
});
