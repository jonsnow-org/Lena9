import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  buildNowPaymentsReservationIdentity,
  normalizeNowPaymentsIdempotencyKey
} from './nowPaymentsIdempotency';

test('accepts a UUID-style idempotency key and prefers the header', () => {
  const key = '8a2b1475-6f44-4c5a-a47d-a2c0107a9941';
  assert.equal(normalizeNowPaymentsIdempotencyKey(key, 'fallback-key-0123456'), key);
});

test('rejects short, whitespace-padded or unsupported-character keys', () => {
  assert.equal(normalizeNowPaymentsIdempotencyKey('', 'short'), '');
  assert.equal(normalizeNowPaymentsIdempotencyKey('key with spaces-123456', ''), '');
  assert.equal(normalizeNowPaymentsIdempotencyKey('contains:colon-123456', ''), '');
});

test('builds a deterministic opaque provider order identity', () => {
  const first = buildNowPaymentsReservationIdentity('firebase-user-1', 'invoice', 25, 'lit-request-key-123456');
  const retry = buildNowPaymentsReservationIdentity('firebase-user-1', 'invoice', 25, 'lit-request-key-123456');

  assert.deepEqual(retry, first);
  assert.match(first.orderId, /^lit_[a-f0-9]{48}$/);
  assert.equal(first.orderId.length, 52);
  assert.equal(first.markerId.length, 64);
  assert.equal(first.payloadHash.length, 64);
  assert.equal(first.orderId.includes('firebase-user-1'), false);
  assert.equal(first.orderId.includes('lit-request-key-123456'), false);
});

test('isolates users, payment operations and changed amounts', () => {
  const base = buildNowPaymentsReservationIdentity('firebase-user-1', 'invoice', 25, 'lit-request-key-123456');
  assert.notEqual(
    buildNowPaymentsReservationIdentity('firebase-user-2', 'invoice', 25, 'lit-request-key-123456').markerId,
    base.markerId
  );
  assert.notEqual(
    buildNowPaymentsReservationIdentity('firebase-user-1', 'direct_payment', 25, 'lit-request-key-123456').markerId,
    base.markerId
  );
  assert.notEqual(
    buildNowPaymentsReservationIdentity('firebase-user-1', 'invoice', 30, 'lit-request-key-123456').payloadHash,
    base.payloadHash
  );
});
