/**
 * Tells the owner's treasury (Sham, @Admen10bot) that a wallet top-up settled.
 * No shared secret: we only send a random reference; the treasury asks THIS server for the amount
 * (GET /api/public/payment-proof/:ref over HTTPS), so nobody else can put a number in his books.
 * Best effort: a failure here never affects the deposit.
 */
import { randomBytes } from 'crypto';

const TREASURY_URL = process.env.SHAM_TREASURY_URL || 'https://ttbik-gate.jonsnowx1r.workers.dev/api/integrations/literium/payment';
export const PROOF_COLLECTION = 'treasuryProofs';
export const isProofRef = (ref: unknown): ref is string => typeof ref === 'string' && /^[a-f0-9]{32}$/.test(ref);

export async function announceToTreasury(db: FirebaseFirestore.Firestore, amountUsd: number, method: string, at: string): Promise<void> {
  try {
    const ref = randomBytes(16).toString('hex');
    // amount, method and time only: nothing about the buyer leaves this server
    await db.collection(PROOF_COLLECTION).doc(ref).set({ amountUsd, method, at });
    await fetch(TREASURY_URL, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ ref }),
      signal: AbortSignal.timeout(5000)
    });
  } catch (err: any) {
    console.warn('treasury notice failed:', err?.message || err);
  }
}
