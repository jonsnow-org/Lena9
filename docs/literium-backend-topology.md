# Literium: hosting, separate clients and failover

**Review date:** 2027-01-01  
**Working branch:** `kilo/ivory-engine-kc6`

## Correct production order

1. **Primary web release and server:** Google AI Studio Build, `https://literium.ai.studio`.
2. **Secondary backup:** Render, `https://literium-wjct.onrender.com`.
3. **Third candidate copy:** independently managed Cloud Run service `literium-web` (not yet verified deployed).

The older version of this document incorrectly described AI Studio as static-only and Render as primary. That is corrected. AI Studio Build is a full-stack environment: frontend plus Node.js server runtime; its Publish flow provides a Cloud Run-backed deployment. The repository's `.env.example` also documents AI Studio injecting `GEMINI_API_KEY` and `APP_URL` into the server runtime. The archived Flutter client used `literium.ai.studio` for API calls.

## How an update reaches both hosts

Merge into `main`. Nothing else is needed.

- **Render** redeploys from `main` by itself.
- **AI Studio** cannot pull from GitHub. `publish-web-release.yml` builds `main` onto the `web-release` branch, and the published copy's `npm start` (`scripts/boot.mjs`) fetches it at start and checks for a newer one every 10 minutes.
- **Check:** `/api/health` on either host reports the running `commit`.
- **Do not** push from AI Studio to `main`: its file copy is older than the repository.
- Republish in AI Studio only if `scripts/boot.mjs` itself changes or secrets are changed.

## Keep web and Kotlin separate

| Layer | Current implementation | Purpose |
|---|---|---|
| Web client | `src/` React + Vite | Public website served at literium.ai.studio |
| Android client | `android-native/` Kotlin + Jetpack Compose | Independent native app and APK |
| Shared server | `server.ts` + `server/*.ts` | One backend/API contract used by web and Android |
| Shared durable data | Firebase project `literium` | Auth, Firestore, FCM |

The React site and Kotlin app are separate products with separate UI, navigation, components and release pipelines. Do not merge their interfaces or remove either implementation. The Android APK is a client, not a server process. It communicates with the same API contract that the website uses. Both clients also use the shared Firebase project subject to the existing Firestore security rules.

Features that directly use Firestore may continue when the custom API is down if rules permit. Gemini, payment provider integrations, Cloudinary uploads, verification and server automations require a live API server.

## Hosting roles

### AI Studio — primary

- `literium.ai.studio` is the original primary release.
- AI Studio Build includes the Node.js backend alongside the web frontend.
- Publish provisions the app on Google Cloud Run managed by AI Studio.
- The website and server use the same origin, including the `/api/*` endpoints.

### Render — later backup

- `literium-wjct.onrender.com` is the separate later deployment of the Node/Express application.
- Android WebView and Retrofit now prefer AI Studio and retain Render as fallback.
- Scheduled jobs must target only the active primary. Do not call both deployments for the same write/cron cycle.
- The manual `keep-render-awake.yml` action is kept for explicit backup warm-up only, not an automatic always-on loop.

### Independent Cloud Run — candidate additional backup

- The repository Dockerfile builds the React/Vite site and the bundled `server.ts` API.
- The manual GitHub workflow deploys a new service named `literium-web` to project `literium`, region `us-west1`.
- This service is separate from the Cloud Run-backed deployment managed by AI Studio.
- The workflow is manual-only. No verified `run.app` URL is available yet.
- Do not route production clients to it until a real deployment returns its URL and both the web root and `/api/health` pass, plus secrets, Firebase, CORS, callbacks and media integrations are checked.

### Static build mirror

`jonsnowx1r-lab/literium-deploy` is a static artifact mirror (web assets, APK and version metadata), not an independently running Node backend. `sync-ai-studio.yml` updates that mirror only; it does not publish the AI Studio runtime.

## Kotlin failover behavior

Primary origin is `https://literium.ai.studio/`; Render is `https://literium-wjct.onrender.com/`.

- WebView loads AI Studio first and tries Render if the main document fails.
- Retrofit retries on the alternate origin only for safe read methods (`GET`, `HEAD`, `OPTIONS`) after connection errors or HTTP 500/502/503/504.
- It never replays `POST` writes automatically. A timeout may occur after the first host already applied the operation; retry could duplicate payments, quota use, media uploads, publishing or notifications.
- After a successful read-only failover the backup is used for the rest of that process. Restart returns to AI Studio.

Write failover requires durable idempotency keys stored and enforced in shared Firestore transactions/request records.

## API parity

The source inventory found 36 Express routes in `server.ts` and 25 Retrofit methods for ordinary app-facing endpoints. The remaining routes are primarily webhooks, scheduler endpoints, operations/admin functions, public promotion and client-error reporting. These are not automatically missing native features; destructive admin/reset APIs must not be exposed to Android.

Common API families: AI chat/image/writing/SEO, article unlock, campaign review, analytics, Stripe/NOWPayments, payout status/creation, media upload/status, KYC, Telegram/YouTube verification and health.

Keep the server's business rules authoritative. Web and Kotlin clients should call the same server contract and share Firestore schemas/rules; do not reimplement payment accounting independently in each client.

## Cloud Run: free quota and cost controls

Published request-based Cloud Run Always Free allowance:
- 2 million requests/month.
- 180,000 vCPU-seconds/month.
- 360,000 GiB-seconds of memory/month.
- 1 GB monthly outbound transfer from North America.

The allowance is shared across projects under the same billing account and resets monthly. Anything beyond the allowance is billable. The existing AI Studio deployment is itself Cloud Run-backed, so its usage may consume some of the same allowance if attached to the same billing account. Cloud Run is free only within available quota; it is not an unlimited free server.

Artifact Registry has a separate free storage allowance of 0.5 GiB/month per billing account. The GitHub workflow builds the image on GitHub Actions and pushes it to Artifact Registry; it does not use Cloud Build for Docker image compilation.

The independent standard-GCP service workflow configures request-based CPU throttling, zero minimum instances, a maximum of one instance, 1 vCPU and 1 GiB RAM. These reduce idle cost but are not a hard billing cap. A billing budget/alert is still recommended. The Google Cloud project must have billing enabled and the service account must have Cloud Run and Artifact Registry permissions.

## A zero-card alternative: Google AI Studio Starter Tier

Google introduced a separate AI Studio app-builder Starter Tier. When the account is eligible, it provides a Google-managed project without requiring a payment method or Cloud Billing account. Each AI Studio Publish creates a Cloud Run service; the Starter Tier currently allows up to **two active web apps per Google Account**, scales them to zero while idle and pins the project to one region. The bundle has hard product limits, including a maximum of one active container instance per app. The first Literium AI Studio publication may already use one app slot, leaving at most one additional slot if this account is eligible and has capacity.

This is the preferred zero-card path to test before enabling the standard Cloud Run workflow: import the current Literium web project into a second AI Studio Build app from GitHub, keep its React web client and Node.js server together, configure the same existing Firebase project and server-side integrations, publish it, then test its `.run.app` / `.ai.studio` URL and all critical API flows. It should remain a standby and must not run the same publishing/notification scheduler in parallel with the primary.

Important limitation: Starter Tier is a Google-managed restricted project. It does not provide the full GCP project/IAM/API controls expected by the repository's `GCP_SA_KEY_LITERIUM` GitHub workflow. The existing direct Cloud Run workflow is for a normal GCP project with Cloud Run and Artifact Registry permissions; it is not a way to deploy into the managed Starter Tier project. Confirm which project type currently owns `literium.ai.studio` before choosing the path. Do not assume the Starter Tier quota or the standard Cloud Run free tier is unlimited production capacity.

## Deployment prerequisites / not yet verified

Required GitHub secrets for the manual deployment:
- `GCP_SA_KEY_LITERIUM`
- `GEMINI_API_KEY`
- `WEB_APP_URL`
- `FIREBASE_SERVICE_ACCOUNT_JSON`
- `BOTS_CRON_SECRET`

Optional integration secrets: Stripe, Cloudinary, Telegram and NOWPayments secrets. Cloud Run and Artifact Registry APIs must be enabled.

This session has no active Google Cloud project console/CLI credential, so billing state, remaining free-tier quota, IAM and actual secret presence cannot be independently inspected or changed. The independent service remains a candidate until a manual workflow completes, prints a `run.app` URL and passes the smoke tests.

## Scheduler and payments safety

- Bots publishing, promotional notifications and client-error collection target AI Studio primary only.
- Keep one active scheduler; do not invoke the same cycle against AI Studio, Render and Cloud Run simultaneously.
- Future server-side scheduler failover needs a Firestore lease/lock.
- Preserve existing payment webhook idempotency by provider event/payment ID.
- Add client idempotency keys and shared Firestore enforcement before retrying any write against another host.
- Verify with sandbox/test users before any real-money failover.

## Branch discipline

Continue only on `kilo/ivory-engine-kc6` per `AGENTS.md`. Do not wholesale merge `main`; preserve current native app features and subscription hardening.
