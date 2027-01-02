# OnCore Project

> **⚠️ Read [DEPLOYMENT.md](DEPLOYMENT.md) first.** Every merge into `main` deploys to production automatically.
> Web UI changes (`src/`) need the matching Android change (`android-native/`) or `[web-only]` in the commit message.

## Structure
- onecore-ai/: unified foundation model implementation (Python/PyTorch).
- src/, server/, android-native/: Literium app.

## Development Rules
- Branch from main and open a pull request into main (kilo/ivory-engine-kc6 is merged and no longer deploys).
- Commit and push after each phase to your branch.
- No Python locally; rely on CI (ci-verify.yml) for tests.

## Verification
- GitHub Actions runs pytest on push and every 6 hours.
- Synthetic data training smoke included.

## Autonomous Operation
- Use synthetic data in tests; do not block on missing external data.
- Auto-continue in future sessions; report last commit.