# Literium payment operations and cross-project alignment

**Date:** 2027-01-01  
**Branch:** `kilo/ivory-engine-kc6`

## Objective

Adopt the proven payment-operational controls used in the Ttbik/Sham ecosystem without copying unrelated product ledgers or mixing customer funds between projects. Literium remains its own financial domain: one Literium user wallet, one Literium ledger, its own subscription requests, ad campaigns, article purchases and creator earnings. Provider credentials and treasury balances are not shared by copying secrets or database records.

## Cross-project operating principles to reuse

The following controls are the reusable part of the existing Ttbik payment operations:

1. **Evidence before settlement.** A payment is not collected merely because an admin clicked “paid”, a user uploaded a screenshot, or an invoice was created. Store the provider/payment reference, verified amount, currency, network, final provider status and transaction hash where relevant. Manual approval must identify the reviewer and the evidence or reason.
2. **Idempotent credit.** A verified provider event or chain transaction may credit a user or campaign only once. Enforce uniqueness on provider event/payment ID and transaction hash in a Firestore transaction together with the balance update and immutable ledger write.
3. **Separate money from internal accounting.** Wallet balances, creator earnings, platform profit, advertiser spend, escrow and partner shares are separate liabilities/accounts. A computed owner-profit figure is not proof of money received on-chain or held by a provider.
4. **Keep per-product ledgers separate.** Ttbik bot ledgers, Telegram Stars, TON deposits and Literium's Firestore wallet must never be combined or treated as interchangeable balances.
5. **Treasury visibility is read-only by default.** An owner-only treasury view should show actual provider/network balances only when a trusted read-only source exists, alongside internal ledger totals, outstanding requests and reconciliation differences. It must never expose seed phrases, API keys, IPN secrets or signing material.
6. **Manual review remains a first-class path.** If a gateway is unavailable, a manual request can be queued. Approval/rejection must be audited; rejection returns any reserved balance exactly once.
7. **No automatic payout without a verified destination.** Keep manual admin-controlled crypto payouts until a dedicated, secure signing/payout integration has been independently tested. Do not store wallet seed phrases in app configuration or GitHub.
8. **No cross-provider retry of uncertain writes.** If a create-payment or payout call times out, reconcile the original provider reference/status before creating another invoice or sending another transfer.
9. **Distinct balances and reports.** Report collected cash, provider-held funds, confirmed on-chain funds, pending deposits, manual approvals, reserved withdrawals, completed payouts, internal wallet liabilities and platform net revenue separately.

## Payment methods: applicability to Literium

| Method | Status in Literium source | Alignment / guardrail |
|---|---|---|
| NOWPayments hosted crypto invoice | Implemented as optional invoice creation plus signed IPN | Keep provider-event deduplication and confirm final amount/status before credit. Standardize supported settlement currency/network only after confirming the Literium provider account's actual payout configuration. |
| NOWPayments direct USDT-TRC20 payment | Implemented as a distinct direct-payment flow | Keep the real payment ID/address/expected amount and signed IPN. Do not treat address display as payment confirmation. |
| Guardarian card-to-crypto bridge | Documented as a manual external card purchase bridge | Keep separate from direct card processing: user copies the generated USDT-TRC20 destination into Guardarian; credit only after the same verified provider/chain confirmation. Do not claim instant card checkout. |
| Stripe Checkout | Optional provider integration in `server/paymentProvider.ts` | Only expose when secret key, webhook secret and Firebase Admin are configured. Credit only after signature-verified completed event. |
| Stripe Connect | Optional automated payout rail | Keep KYC and connected-account readiness checks, request reservation, stable idempotency key, uncertain-state lock and exactly-once refund/settlement. No automatic payouts unless the account is fully enabled. |
| Manual deposit request | Existing wallet request flow | Admin approval must carry method, reference/evidence, reviewer, timestamps and reason. Never infer a completed deposit from a request alone. |
| Manual payout request | Existing wallet request flow | Reserve the available balance once when submitted; release only after confirmed rejection/cancellation, and record the refund once. |
| Subscription purchase request | Existing `purchaseRequests` review path | Keep separate from wallet deposits and creator earnings. Save external payment reference and actual Firestore request ID; activation follows admin verification, not the success screen. |
| Telegram Stars | Used in Ttbik Telegram bots, not a Literium wallet rail | Do not add as a generic Literium wallet option. Stars remain in Telegram's bot balance/Fragment withdrawal domain. |
| TON memo deposits | Used in Ttbik bot wallets, not implemented as a Literium wallet rail | Do not credit Literium from Ttbik TON ledgers. A separate TON integration would need unique memo assignment, chain verification and its own idempotent ledger. |
| Bank transfer | Environment placeholders exist in the Ttbik ecosystem; no verified live Literium bank rail | Do not display a bank option unless account details, reconciliation and secure manual verification are configured and tested. |

## Treasury and ledger model for Literium

Use the existing Literium Firestore collections; do not migrate or merge Ttbik database tables:

- `depositRequests`: user deposits and their verification/review lifecycle.
- `payoutRequests`: withdrawals, reservation, processing, paid/failed/rejected status and provider reference.
- `purchaseRequests`: subscription purchase review only.
- `financeLedger`: append-only financial events for provider deposits, payout reservations, payout settlements and refunds.
- `paymentWebhookEvents`: unique provider webhook-event markers.
- `financeIdempotency`: stable idempotency markers for payment/payout operations.
- `financeAudit`: who approved/rejected/adjusted what, when and why.
- `users.walletBalance`, `availableBalance`, `pendingEarnings`, `lifetimeEarnings`: separate user accounting fields with distinct semantics.

Never add subscription payments to a writer's revenue share. Never count ad campaign budget as platform net profit until actual spend and partner/writer shares have been reconciled. Never treat internal wallet transfers or `AD_PAYMENT` entries as external cash receipts.

## Administrative workflow

1. **Payment methods configuration:** show only methods actually configured and tested. Each method needs a stable ID, label, currency, network, deposit/payout capability, minimum amount, current status and admin-facing instructions. A missing secret means unavailable, not “temporarily successful”.
2. **Incoming payment queue:** group by provider and method; show created, awaiting payment, partially paid, confirmed, under review, expired, rejected and credited states. Display provider reference and evidence.
3. **Verification:** validate webhook signature; map provider payment ID/order ID to the original request; validate final status, expected/actual amount, currency and network; reject reused event IDs/transaction hashes.
4. **Atomic posting:** in one Firestore transaction, create the unique processed marker, append the immutable ledger entry, update the correct wallet/campaign/request and record notification/outcome.
5. **Outgoing payment queue:** display amount, destination/method, KYC state, reservation status, provider reference and whether outcome is confirmed or uncertain. An uncertain transfer remains reserved until reconciled.
5a. **NOWPayments create-operation queue:** show server reservations in `creating` / `uncertain` state to the owner with the stable Order ID, user ID, operation, expected USD and timestamps. This is read-only and never authorizes a retry, credit or release; inspect the original order in the provider dashboard before a separate reviewed action.
6. **Manual adjustment:** require an admin identity, reason and before/after values; append an audit record. Never silently edit balance fields.
7. **Reconciliation:** daily compare internal ledger totals with Stripe/NOWPayments statements and chain receipts. Keep platform revenue separate from provider-held funds and user/creator liabilities.
8. **Owner treasury:** read-only overview first. Any actual withdrawal or wallet sweep remains a separate, explicitly authorized operation with a confirmed destination and auditable transaction hash.

## Existing cross-project treasury constraints

- The approved USDT-TRC20 receiving address recorded in the Ttbik/Sham operational context is a treasury destination, not proof that Literium's NOWPayments Payout Wallet is configured to it. Verify the Literium provider account configuration before claiming the projects share a destination.
- Do not change NOWPayments API/IPN credentials, payout-wallet settings, or withdraw/transfer existing funds as part of this code alignment.
- Never copy Telegram Stars, TON, hot-wallet seed phrases, signing keys or other project secrets into Literium.
- Keep partner/admin revenue shares in their original project ledgers. Only transfer the platform's final net share when the source project has a verified, authorized payout path; do not sweep partner funds.

## Source audit findings / follow-up work

- `server/paymentProvider.ts` currently implements Stripe as the optional active provider; NOWPayments is a separate optional crypto integration, not a Stripe-compatible payout provider.
- NOWPayments crypto withdrawals remain manual; do not imply that invoice support means automatic withdrawals are available.
- The current server has signed Stripe and NOWPayments webhook handlers and a Firestore webhook marker/ledger transaction for deposits. Preserve these controls.
- The app's subscription purchase request flow is manual review and remains separate from wallet deposits.
- `MIN_DEPOSIT_USD = 20`, `MIN_PAYOUT_USD = 50`, and the 30-day earnings hold are centralized in `src/constants/payoutRules.ts`; Kotlin mirrors these constants. Change thresholds only in both implementations with CI verification.
- Writer monetization is currently disabled by `WRITER_MONETIZATION_ENABLED = false`; do not accrue writer shares while disabled. Existing split constants remain 55/45 for in-article ads, 50/50 for writer-profile ads, 85/15 for locked-article sales, and 100/0 for platform ads.
- The Literium source has payment client helpers for dynamic methods and finance summaries; verify every helper has a matching server route or intentional Firestore implementation before exposing it. Do not surface an API as operational solely because a UI helper exists.
- No new provider credentials or wallet destinations were added by this documentation change.

## Acceptance criteria before enabling a new rail

- Test/sandbox payment created and provider reference persisted.
- Valid signed webhook credits exactly once, including duplicate delivery test.
- Invalid signature, wrong amount, wrong currency/network, expired and partial payment do not over-credit.
- Same transaction hash cannot be reused for a second user/request.
- Manual approve/reject and reserve/refund are exactly-once and audited.
- Payout timeout leaves a visible uncertain state and does not trigger a second transfer.
- Web and Kotlin show identical method availability, thresholds and request status.
- Admin reports distinguish actual receipts, pending amounts, provider-held balances, user liabilities, platform net and completed payouts.
