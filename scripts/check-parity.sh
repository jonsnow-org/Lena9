#!/usr/bin/env bash
# Fails when the web UI changed without a matching Android change and nobody said [web-only].
# Usage: check-parity.sh <base> <head> [extra text such as the PR title and body]
set -euo pipefail
base=$1 head=$2 text=${3:-}
changed=$(git diff --name-only "$base...$head")
web=$(grep -E '^src/' <<<"$changed" | grep -vE '\.test\.tsx?$' || true)
[ -z "$web" ] && { echo "No web UI changes."; exit 0; }
grep -qE '^android-native/' <<<"$changed" && { echo "Web and Android both changed."; exit 0; }
if grep -qF '[web-only]' <<<"$text$(git log --format=%B "$base..$head")"; then echo "Marked [web-only]."; exit 0; fi
echo "::error::src/ changed but android-native/ did not. Update the Android app, or add [web-only] to a commit message (see DEPLOYMENT.md)."
echo "$web"
exit 1
