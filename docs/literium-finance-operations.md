# Literium — payment rails, wallet controls and finance operations

**Review date:** 2027-01-01  
**Working branch:** `kilo/ivory-engine-kc6`  
**Primary deployment:** Google AI Studio Build — `literium.ai.studio`  
**Backup deployment:** Render — `literium-wjct.onrender.com`

## 1. Operating rules

This document records the finance model now being aligned across the React web app and native Kotlin app.

1. The server is the sole authority for money movement. Browser/Android clients submit requests; they do not approve deposits, reserve payouts, credit balances or write financial ledger entries.
2. Firebase Auth identifies the user. Finance routes verify the Firebase ID token. Admin actions additionally require the Firestore `role=admin`, or an explicitly configured `LITERIUM_OWNER_EMAIL`.
3. Firestore is the shared ledger/data plane. Wallet balance mutations and their ledger/audit records happen in the same Admin SDK transaction.
4. Every client-created manual deposit/payout request includes an `Idempotency-Key` and a payload digest. Replaying the same request returns its existing request ID; trying to reuse the key for different request data is rejected.
5. Never copy wallet addresses, bank details, merchant credentials or webhook secrets from Ttbik, Sham, Admen or another project into Literium. Each Literium channel requires its own verified account, address, secret and configuration.
6. A payment channel is not shown as available unless its Literium-specific configuration is present and passes the server's checks.

## 2. Payment channels

### Automated deposits

- **Stripe card:** enabled only when Stripe credentials, Firebase Admin and the Stripe webhook signing secret are configured. The webhook verifies its signature and credits the wallet once per Stripe event ID.
- **NOWPayments crypto invoice:** enabled only when the NOWPayments API key, IPN secret and Firebase Admin are configured. A wallet credit is posted only after the provider reports a settled `finished` payment and the payment has not already been credited.
- **Card bridge through Guardarian → NOWPayments:** uses a NOWPayments direct-payment address. It is shown only when the same NOWPayments/IPN requirements are met. This is a user-assisted bridge, not a direct card-processor integration owned by Literium.

### Manual deposits

- **USDT on TRON / TRC20:** shown only when `LITERIUM_USDT_TRC20_ADDRESS` contains a syntactically valid TRON address. The request requires a 64-character transaction hash. The server queries TronGrid, checks a solidified successful receipt, the official USDT TRC20 contract, the Transfer event, the exact Literium destination, a sufficient token amount and the request time. A chain hash can be claimed by only one request.
- **Bank transfer:** shown only when `LITERIUM_BANK_TRANSFER_DETAILS` is set. It is manually reviewed and credited only after the owner verifies the incoming transfer.
- **PayPal / Payoneer:** shown as manual payment routes only when the matching HTTPS payment URL is configured. The provider reference is reviewed by the owner. They are not represented as automated wallet integrations.

### Automated payout

- **Stripe Connect:** appears only when Stripe is fully configured and the user's connected account is enabled for payouts. A payout request reserves the available balance before calling the provider; the server restores it if the provider rejects/fails the payout request.

### Manual payout

The following methods require explicit server flags and are disabled by default:
- USDT TRC20: `LITERIUM_MANUAL_USDT_PAYOUTS_ENABLED=true`
- Bank transfer: `LITERIUM_MANUAL_BANK_PAYOUTS_ENABLED=true`
- PayPal: `LITERIUM_MANUAL_PAYPAL_PAYOUTS_ENABLED=true`
- Payoneer: `LITERIUM_MANUAL_PAYONEER_PAYOUTS_ENABLED=true`

The payout destination is captured per request. USDT destinations are validated as TRON addresses. PayPal/Payoneer destinations and bank details are processed manually by the owner; enabling the flag does not itself send money or create a provider integration.

## 3. Literium-only configuration keys

Set these only in the server's protected environment / AI Studio Secrets / deployment secrets. Never put values in `VITE_*`, browser code, Firestore documents, Android resources, commits or this document.

| Setting | Purpose | Default / state |
|---|---|---|
| `STRIPE_SECRET_KEY` | Stripe API | Existing provider secret; owner supplied |
| `STRIPE_WEBHOOK_SECRET` | Verify Stripe IPN/webhook signature | Required before Stripe card/Connect is advertised |
| `NOWPAYMENTS_API_KEY` | Create crypto invoices/direct payments | Existing provider secret; owner supplied |
| `NOWPAYMENTS_IPN_SECRET` | Verify NOWPayments IPN | Required before NOWPayments routes are advertised |
| `FIREBASE_SERVICE_ACCOUNT_JSON` | Authoritative server-side Firestore writes | Existing Firebase Admin credential |
| `LITERIUM_USDT_TRC20_ADDRESS` | Literium deposit destination | Empty until owner enters a verified Literium address |
| `LITERIUM_BANK_TRANSFER_DETAILS` | Public bank transfer instructions | Empty until Literium bank destination is confirmed |
| `LITERIUM_PAYPAL_PAYMENT_URL` | Manual PayPal payment link | Empty until configured |
| `LITERIUM_PAYONEER_PAYMENT_URL` | Manual Payoneer payment link | Empty until configured |
| `LITERIUM_MANUAL_*_PAYOUTS_ENABLED` | Explicitly turn on the corresponding manual payout route | All false |
| `LITERIUM_OWNER_EMAIL` | Optional server-side admin fallback | Empty; a Firestore admin role is sufficient |

The independent Cloud Run deploy workflow passes the corresponding Literium settings through GitHub Actions secrets. AI Studio's primary server must be configured independently in its own protected Secrets panel. Do not assume a secret added to one host is present on the other.

## 4. User deposit flow

1. The user opens Wallet → Manual deposit.
2. The client calls `GET /api/payments/methods` and displays only configured manual routes.
3. The user submits amount, method and external reference / TRON transaction hash. The client sends an `Idempotency-Key`.
4. The server verifies user identity, method availability, minimum $20, maximum $50,000 and two-decimal precision, then creates the pending request and idempotency marker.
5. For TRC20, the client can request an immediate network verification. If the transaction is not solidified yet, the request stays pending and no wallet credit is made.
6. On successful TRC20 verification, or manual bank/PayPal/Payoneer review, the server credits `walletBalance` once and creates the immutable ledger and audit entries in one transaction.

Deposit requests have no client create/update/delete permission in `firestore.rules`. Only the finance API/Admin SDK creates and approves them.

## 5. User payout flow

1. The user must complete KYC and have at least $50 available.
2. The server validates the configured destination method and available balance.
3. In a single Firestore transaction it subtracts the requested amount from `availableBalance`, records `PAYOUT_RESERVED`, creates the pending payout request, idempotency marker and notification.
4. Admin may approve the request, then execute the transfer externally and mark it paid only after entering the actual provider TXID / bank reference.
5. When marked paid, the server records `PAYOUT_SETTLED` and the provider reference. When rejected, it restores the reserved amount and records `PAYOUT_RESERVATION_REFUND`.
6. Repeated approvals are idempotent. A request cannot be paid twice, and a legacy payout that was not reserved is debited once at the paid transition after a balance check.

Payout request status transitions, balance reservation/refund and ledger writes are server-only. Client SDKs can read only their own request; admins can read all.

## 6. NOWPayments reconciliation rules

NOWPayments' `actually_paid` is expressed in the selected crypto currency; it must not be treated as a USD wallet amount.

### Request idempotency and order ownership

- Each invoice and direct-payment request carries a client `Idempotency-Key`. The server hashes it together with the authenticated Literium UID and operation type; the original key is never stored.
- Before calling NOWPayments, the server reserves a stable `order_id` and creates server-only records in `nowPaymentsIdempotency` and `nowPaymentsOrders`.
- A repeat with the same key and same amount returns the stored invoice URL or payment address. Reusing that key for a different amount or operation is rejected.
- If the NOWPayments request times out or the server cannot confirm the provider response, the request is marked `uncertain`. The server must not repeat the external create request for that key. The owner must reconcile the original order in the provider dashboard before authorizing another payment operation.
- Admin Finance → reconciliation now shows both `creating` and `uncertain` reservation records (up to 100) with the stable Order ID, UID, operation, amount and timestamps. This is a read-only investigation queue: it does not retry, release, settle or credit anything. Verify the Order ID in NOWPayments before taking any separate, explicitly reviewed action.
- NOWPayments' public invoice/payment API contract is not assumed to implement Stripe-style request idempotency. This is an application-level reservation and duplicate-call guard, not a claim that NOWPayments itself guarantees idempotent POST requests.
- New webhook order IDs are resolved through the server-only `nowPaymentsOrders` registry, not by trusting a user ID parsed from provider input. Legacy `uid_timestamp` orders remain supported for already-issued invoices.
- A wallet top-up is credited once per stable `order_id`, in addition to per-payment-ID webhook deduplication. This prevents a reused invoice with multiple payment IDs from crediting the same order multiple times. Extra payment IDs for an already-credited order are recorded for reconciliation without increasing the wallet again.
- Once the order has been credited, its idempotency record becomes `settled`; replaying the old key returns a safe conflict rather than a fresh payment URL.

- An additional `finished` payment with a different provider payment ID for an already-credited order is stored with reconciliation status `duplicate_payment_for_order`. It is shown next to underpayments in the web and native owner finance panels, is not credited a second time, and must be reconciled against the merchant's actual receipt/refund status before any manual adjustment. The displayed reconciliation count includes both underpayments and duplicate-order receipts.



- `partially_paid`, `confirming`, `confirmed` and `sending` are stored in `paymentReconciliation` and do not credit the wallet.
- `failed`, `expired`, `refunded` and `cancelled` are recorded without a wallet credit.
- `finished` is the settlement-complete signal. If the provider supplies `actually_paid_at_fiat` and it is below the requested USD amount, the payment is held for review and no credit is made.
- Duplicate finished IPNs are ignored by the provider payment ID. The reconciliation record, event marker and finance ledger can therefore be examined without a second credit.
- For direct USDT-TRC20 deposits, the wallet is credited with the verified on-chain USDT amount (rounded to six decimals), not only the requested amount. Any excess is preserved for the user and recorded as `overpaymentAmount` alongside `requestedAmount` in the request and immutable ledger. A transaction hash is claimed only after all settlement preconditions pass, so a failed validation cannot strand a valid TXID.

**NOWPayments merchant-dashboard requirement:** leave underpaid transfers in the provider's Partially Paid state for review; do not configure the provider to force-complete or mark an underpayment as Finished. If the provider does not return a fiat valuation, the server cannot independently infer the USD value from a crypto-unit amount and therefore relies on the provider's final settled status. Review underpayment cases in Literium's Finance panel before granting any exception.

Underpayment and duplicate-order cases are displayed in the web and native finance dashboards with payment ID, order ID, user ID, expected USD, provider fiat valuation and crypto currency. They remain excluded from wallet balances until resolved. No automated credit or arbitrary conversion is applied.

## 7. AI subscriptions

AI subscriptions are purchased only from the already-funded Literium wallet. The external payment options were removed from the subscription dialog because the previous hard-coded TRC20/BEP20 values were not verified and had no chain verification path. Users must first top up the wallet through a configured payment channel.

Admin subscription approval now uses one server transaction:
- verifies that the request is a subscription and its price matches the server-side subscription catalogue;
- checks the buyer's wallet balance for wallet-funded requests;
- deducts the wallet once and creates `SUBSCRIPTION_PURCHASE_DEBIT`;
- updates the buyer's AI quota;
- updates request status, writes audit data and creates a notification.

Legacy external subscription requests are not treated as wallet-funded. They require a stored payment reference and explicit admin review. Repeated approval cannot deduct the wallet or activate the plan twice.

## 8. Finance routes

| Endpoint | Purpose |
|---|---|
| `GET /api/payments/methods` | Return currently configured payment methods |
| `POST /api/payments/manual/deposit-request` | Create manual deposit request |
| `POST /api/payments/manual/payout-request` | Reserve balance and create manual payout |
| `POST /api/payments/manual/deposit/verify` | Verify user's own USDT TRC20 deposit |
| `POST /api/admin/finance/money-requests/review` | Approve/reject deposit or approve/pay/reject payout |
| `POST /api/admin/finance/subscription-request/review` | Approve/reject an AI subscription request atomically |
| `GET /api/admin/finance/summary` | Ledger totals, outstanding payout reserves, pending items and partial-payment cases |

Existing provider APIs remain in place for Stripe checkout/Connect, NOWPayments invoice/direct payment and webhooks. The new finance routes centralize their configuration visibility, manual review and durable accounting.

## 8.1 Limits of the current finance summary view

The admin summary currently queries the latest 500 ledger entries, up to 200 pending deposit requests, up to 200 pending payout requests and up to 100 partially-paid reconciliation records. The displayed aggregate amounts are therefore **recent operational samples**, not lifetime totals, bank/provider balances or net platform profit. Reconcile full balances from the complete immutable ledger and provider/network statements before accounting close or any payout/treasury decision.

## 9. Shared ledger and audit collections

- `financeLedger`: immutable credits/debits, reservations, refunds and completed settlements.
- `financeAudit`: admin decision, actor, amount, method, provider reference and time.
- `paymentWebhookEvents`: provider event/payment idempotency markers.
- `paymentReconciliation`: incomplete/partial provider payments, no wallet credit until settled.
- `paymentHashClaims`: global unique claim for each credited TRON transaction hash.
- `financeIdempotency`: server-only manual finance request key/payload digest → existing request ID.
- `nowPaymentsIdempotency`: server-only invoice/direct-payment key, payload digest, cached response and uncertain/settled state; its `creating` / `uncertain` records are surfaced read-only in the admin reconciliation queue.
- `nowPaymentsOrders`: server-only stable order ID → authenticated Literium UID, operation and expected USD amount.

Client Firestore rules deny writes to ledger, audit, reconciliation, hash claims, idempotency markers, deposit requests and payout requests. Admin SDK transactions are the only write path.

The admin panels show recent ledger entries, payment method aggregates, outstanding payout reserve totals, pending requests and NOWPayments partial cases.

## 10. Rollout and verification checklist

Before switching/activating a channel on the primary AI Studio deployment:

- [ ] Set only Literium's own provider keys and webhook secrets in the protected AI Studio Secrets panel.
- [ ] Verify Stripe IPN signing secret against the configured webhook endpoint.
- [ ] Verify NOWPayments API/IPN keys and set the underpayment handling rule as described above.
- [ ] Confirm the Literium USDT-TRC20 address from the owner's controlled wallet; verify it on TRON and perform a small test deposit before making the channel available.
- [ ] Confirm bank/PayPal/Payoneer details belong to Literium and test with a small amount before public use.
- [ ] Enable manual payout flags only after the owner has confirmed the receiving/execution process for that channel.
- [ ] Verify Firebase Auth, Firestore Admin SDK credentials, and the correct project are shared by the primary and any standby.
- [ ] Test duplicate webhook delivery, repeated client request keys, duplicate TRON TxID, insufficient balance, KYC rejection, payout refund and payout settlement with non-production/test transactions.

The current repository contains no payment secret, bank destination, PayPal/Payoneer URL or USDT receiving address. All manual channel configuration fields remain blank/disabled until the owner provides Literium's own confirmed details. A code commit alone does not configure or publish the production AI Studio runtime; deploy the updated full-stack app and set its protected environment before enabling these routes.
