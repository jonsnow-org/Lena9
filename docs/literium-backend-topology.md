# Literium deployment topology and version-unification record

**Reviewed:** 2027-01-01  
**Reference branch:** `kilo/ivory-engine-kc6`  
**Application source:** `src/`, `server/`, `server.ts`, and `android-native/`

## Executive conclusion

The historical application builds do **not** contain a second independently operating Literium API backend. They point to the same Render Express service. The archived Flutter application was a WebView shell, and the old `literium-deploy` repository is a static build mirror containing a compiled `server.cjs`; its latest observed commit is 2026-09-26 and there is no Node service runtime/deployment configuration in that repository.

The only additional backend deployment path found in the current source is a **prepared but not verified as deployed** Google Cloud Run workflow. It is the best candidate for a true active-passive API standby because it builds the same `server.ts` application from the same Dockerfile. Until its runtime URL and credentials are configured and tested, it must not be represented as an available backup.

## 1. Application versions reviewed

| Version/build | Implementation | Backend origin in source | Finding |
|---|---|---|---|
| Historical tags `v1.0.116`, `v1.0.129`, `v1.0.182`, `v1.0.183` | Kotlin native / prior Android builds | `https://literium-wjct.onrender.com` | All inspected Kotlin network modules use the same Render backend. |
| Archived Flutter wrapper | Flutter + one WebView | `https://literium.ai.studio` | Not a separate API backend. It loaded the website in a WebView. The archive README says it was retired on 2026-09-02. |
| Current Kotlin/Compose | Android native implementation | `https://literium-wjct.onrender.com` | Same API service as the web application. Compose UI is enabled by default in the current Gradle configuration. |
| Website build mirror `jonsnowx1r-lab/literium-deploy` | Static HTML/JS/CSS, APK, `server.cjs` artifact | No independent runtime URL found | Last observed commit: 2026-09-26. It is an artifact mirror, not evidence of a running Node host. |

The old Flutter `config.dart` points to AI Studio, but the later Kotlin `NetworkModule.kt` explicitly documents why that host is not suitable for the API: AI Studio is static-site hosting and did not run the Node/Express backend. The APK has a website-host fallback from Render to AI Studio in `MainActivity.kt`; that fallback is for loading the **website UI only**. Retrofit API requests remain pinned to Render.

## 2. Current services and their roles

| Service | Role | Current status from repository evidence |
|---|---|---|
| Render `literium-wjct.onrender.com` | Primary Node/Express API and web-serving process | Primary configured API origin in Kotlin; health-check and scheduled workflows call it. Live runtime health is not asserted by this source review. |
| Firebase project `literium` | Firebase Auth, Firestore, FCM; shared identity and data | Shared by web and Android. Direct Firestore features can continue independently of the Express process where security rules permit. |
| AI Studio `literium.ai.studio` | Historical/alternate website origin | Not an API standby. |
| Google Cloud Run | Potential second Node/Express host | Dockerfile and manual deployment workflow exist; workflow comments say it was not used and GCP secrets were not configured. No deployed `run.app` URL was found in the repository. |
| GitHub Actions | CI, release builds, health and scheduled HTTP invocations | Operational automation, not a persistent API server. |

### Cloud Run preparation already present

- `Dockerfile` builds the Vite web app and bundles `server.ts` into `dist/server.cjs`.
- `.github/workflows/deploy-web-cloudrun.yml` deploys service `literium-web` to project `literium`, region `us-west1`.
- The workflow is `workflow_dispatch` only. It is not an active automatic failover.
- It expects `GCP_SA_KEY_LITERIUM` and runtime secrets including Firebase Admin credentials, Gemini, Stripe, Cloudinary, Telegram, NOWPayments and cron secrets.
- A successful GitHub push to the build branch does not prove that Cloud Run has been deployed.

## 3. Backend/API parity

A source-level route inventory found 36 Express routes in `server.ts`. The Kotlin Retrofit interface contains 25 methods for app-facing endpoints.

The 11 routes not represented as ordinary Android app calls are not all missing product features: they include signed payment webhooks, cron-only automation, admin/developer reset utilities, client-error operations, and a public Sham promotion feed intended for external distribution. These should remain server-to-server or web/ops contracts unless a native UI needs them. Destructive admin/reset endpoints must not be exposed as mobile methods.

The following route families are present in the shared server and Kotlin API contract:

- AI chat, image generation, writing assistance and SEO.
- Article unlock and campaign review.
- Analytics tracking and admin summary.
- Stripe and NOWPayments deposit/payout creation/status.
- Media upload/status.
- KYC submission and admin document retrieval.
- Telegram/YouTube social verification.
- Health check.

The web application and Android app share Firebase collections and server contracts; the Android data models/repositories map the same Firestore user, article, wallet, quota and creator-service fields. The current `main` and `kilo/ivory-engine-kc6` trees were compared for the server, Firestore rules, creator services editor, article editor, promotion UI, advertiser dashboard, writer profile, user types, AI quota utility, Firebase setup and key Android model/repository/screen files. Those feature files are identical except for the branch-specific subscription-payment hardening described below.

## 4. Branch reconciliation: do not overwrite the current Kotlin branch with main

At this review:

- `main` is at `10bcbd9239b3c24109ead9f08be4de7347913682`.
- `kilo/ivory-engine-kc6` is at `3ca6308b9575d9867df934e18e58e999ed4505e0`.
- The branches diverged from `34010843fe6146731031cd16fb88aad369f48b96`.
- `main` is two commits ahead; the main-only commits are the Literium feature integration and a generated APK sync.
- The Kotlin branch has 68 commits ahead of the common base and contains subsequent fixes. It must remain the working branch.

The main-only feature integration is commit `631698628c02ec79185e907dc25a8a207ff1f6b5`. Its important product changes (creator services, explicit consent for metadata-only Sham promotion, authenticated server-metered AI quota and image settlement) are already represented in the current branch. The file-level checks confirmed equality for the central implementation files; do not replay this merge wholesale.

The current branch also intentionally contains newer subscription hardening than main:
- Card number, expiry and CVC are no longer collected for a subscription payment path that has no connected card processor.
- External transfer references are saved into `purchaseRequests`.
- The web success receipt waits until Firestore confirms request creation.
- Admin finance views show proof references and distinguish platform subscriptions from author article sales.
- Android follows the same request/reference semantics and uses the actual Firestore request document ID.

These subscription fixes must be retained when later reconciling with main. The current branch CI run `53118387995` completed successfully for all three jobs: Python tests, Literium web/API TypeScript/build, and Kotlin Android compilation.

## 5. Recommended resilient deployment model

Use **one canonical codebase and one shared data plane**, with two independently deployable API processes:

1. **Primary:** Render, currently configured.
2. **Standby:** Cloud Run, built from the exact same Git commit/container source and configured with the same Firebase project and required server-side integrations.
3. **Shared data:** Firebase Auth and Firestore remain the common source of identity and durable application state. Both processes must use the same Firebase project and security model.
4. **One active scheduler:** GitHub scheduled workflows must target only the elected active backend. Do not point both deployments at the same cron simultaneously.
5. **Explicit failover:** a health controller or an operator switches the active API origin after verifying the standby health endpoint and required integrations. Website UI fallback alone is insufficient.

### Safety conditions before automatic API failover

Do not blindly retry every failed HTTP request against a second host. A timeout can happen after the first server completed the operation but before its response reached the app. Replaying a POST could duplicate charges, quota usage, uploads, notifications or scheduled work.

Before enabling client-side automatic failover for state-changing calls:

- Add a client-generated `Idempotency-Key` to payment creation, AI image settlement, paid quota consumption, media uploads and other money/quota-affecting writes.
- Persist and enforce those keys in Firestore transactions or durable request records shared by both servers.
- Keep payment webhooks idempotent by provider event/payment ID (the current NOWPayments event record is an existing example).
- Ensure scheduled jobs use a single active lease/lock in Firestore so only one backend executes each cycle.
- Verify Cloud Run has the same environment secrets, callback URLs, CORS/auth behaviour, upload storage configuration, and runtime permissions as Render.
- Test failover and failback using non-production/test requests first; never test with duplicate real-money payments.

Until these conditions and a real Cloud Run URL are verified, keep Render as the sole API origin and show a clear service-unavailable state if it is down. Firebase-direct content features may continue where their security rules allow them; server-dependent actions should not be silently redirected to AI Studio.

## 6. What remains unverified

This source review cannot prove that Render is currently healthy, that Cloud Run resources exist, or that the required GCP secrets are configured. No Cloud Run URL was found in repository files or deployment workflow history inspected here. These checks require access to the relevant runtime/Google Cloud deployment and secret configuration; do not infer them from the existence of a workflow file.

## 7. Source files

- `server.ts`, `server/firebaseAdmin.ts`, `server/nowPayments.ts`, `server/paymentProvider.ts`
- `Dockerfile`, `.github/workflows/deploy-web-cloudrun.yml`, `.github/workflows/health-check.yml`
- `android-native/app/src/main/kotlin/studio/ai/literium/literium_app/data/remote/NetworkModule.kt`
- `android-native/app/src/main/kotlin/studio/ai/literium/literium_app/data/remote/LiteriumApiService.kt`
- `archive/flutter-webview-app/README.md`, `archive/flutter-webview-app/flutter_app/lib/config.dart`
- `docs/literium-web-spec.md`
