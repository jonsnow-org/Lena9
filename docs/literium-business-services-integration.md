# Literium ↔ Sham AI business-services integration

**Date:** 2027-01-01  
**Literium branch:** `kilo/ivory-engine-kc6`  
**Ttbik public landing route:** `/business-services`

## Product boundary

Literium remains the content, writing, research and learning product. Sham AI/Ttbik owns the public discovery and service-request marketplace. Jobs & Store owns the operational professional/tender flow inside Telegram.

The Literium integration is intentionally a **referral/navigation bridge**, not a second service marketplace:

- React article feed (web): show the business-services card in article/blog mode, linking to the public Sham AI hub.
- Kotlin native Article feed: show the equivalent card and open the same URL using the platform browser.
- Tweet mode remains unchanged.
- Do not duplicate Ttbik user identities, provider profiles, bids, escrow, Jobs balances, bot balances, or financial ledgers in Literium.
- Do not charge a user in Literium for a service whose delivery, provider, price, dispute handling and settlement are managed elsewhere.

## What the public hub offers

The hub describes service request categories routed through the existing Jobs & Store tender system:

- WhatsApp/Instagram store operations.
- Business data cleaning and workflow automation.
- Turkish supplier search.
- Import shipment coordination.
- Arabic–Turkish commercial contract/document translation.
- Practical skills training.
- Existing home-maintenance and professional categories.

These are request-for-proposal categories, not a claim of guaranteed provider availability. The hub separately identifies partner-gated services (vehicle inspections, clinic operating software, immigration assistance, used-equipment inspection) and deferred services (collective savings arrangements / warranty programme).

## Literium's role in delivery

Existing Literium functions can support the surrounding work:

- Article and premium-content workflows for written tutorials and course materials, provided an actual instructor and reviewed learning outcome exist.
- Writing/SEO tools for drafting store descriptions, product content and business materials.
- AI support as an assistant to a human specialist, not as a certification or legal/medical reviewer.
- Do not ingest personal customer databases, patient health information, identity documents, confidential contracts or merchant credentials into prompts or public articles.

## Monetisation and measurement boundary

Literium may measure outbound clicks to the Sham business-services hub using existing analytics that do not add unnecessary PII. Sham/Ttbik measures service request, tender, bid and award events. Reconcile high-level aggregate conversion only; do not link personal user or wallet identities across the projects.

No referral fee, platform commission, subscription or cross-project wallet transfer is implemented by this link. Such a model requires an agreement, verified completion evidence, refund/dispute rules, tax/accounting review and a single responsible collecting entity before any fee is activated.

## Future integration gate

A later API integration can be considered only after Ttbik has stable server-authenticated business-services APIs and a documented service/order contract. If built, use signed, scoped server-to-server calls, request IDs, idempotency, consented data fields, strict tenant/project boundaries and audit logs. It must not expose Telegram bot tokens or accept client-supplied owner IDs.

## Verification

Current code paths are navigation-only:
- `src/views/HomeFeedView.tsx` — web article/blog feed bridge.
- `android-native/app/src/main/kotlin/studio/ai/literium/literium_app/ui/screens/feed/FeedScreen.kt` — Kotlin article/blog feed bridge.
- Both point to the canonical Ttbik public path `https://ttbik-gate.jonsnowx1r.workers.dev/business-services`.

No direct DB, payment, tender, booking or provider integration is claimed.
