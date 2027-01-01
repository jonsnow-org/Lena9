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
