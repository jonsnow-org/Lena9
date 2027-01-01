import { createHash } from 'crypto';

export type NowPaymentsOperationKind = 'invoice' | 'direct_payment';

export interface NowPaymentsReservationIdentity {
  markerId: string;
  orderId: string;
  payloadHash: string;
}

/**
 * Read an idempotency key from the HTTP header first, with a JSON-body
 * fallback for older clients. Raw keys are never persisted.
 */
export function normalizeNowPaymentsIdempotencyKey(headerValue: unknown, bodyValue: unknown): string {
  const key = String(headerValue || bodyValue || '').trim();
  return /^[A-Za-z0-9_-]{16,128}$/.test(key) ? key : '';
}

/**
 * Stable, opaque provider order identity. The order reference remains short
 * enough for payment-provider order_id fields and never contains the user ID
 * or the client-supplied idempotency key.
 */
export function buildNowPaymentsReservationIdentity(
  uid: string,
  operation: NowPaymentsOperationKind,
  amount: number,
  idempotencyKey: string
): NowPaymentsReservationIdentity {
  const digest = createHash('sha256')
    .update(`${uid}:${operation}:${idempotencyKey}`)
    .digest('hex');
  return {
    markerId: digest,
    orderId: `lit_${digest.slice(0, 48)}`,
    payloadHash: createHash('sha256')
      .update(JSON.stringify({ uid, operation, amount }))
      .digest('hex')
  };
}
