#!/usr/bin/env bash
# على محاكي شغّال: يثبّت النسخة 1 ويتحقق أنها ترقّي نفسها إلى 2 بلا أي نقرة.
# المدخلات: مجلد فيه v1.apk وv2.apk.
set -euo pipefail
DIR=$1
PKG=studio.ai.literium.literium_app
version() { adb shell dumpsys package $PKG | grep -oE 'versionCode=[0-9]+' | head -1 | cut -d= -f2; }
wait_for() { for _ in $(seq 1 90); do "$@" && return 0; sleep 2; done; return 1; }

mkdir -p "$DIR/www" && cp "$DIR/v2.apk" "$DIR/www/Literium.apk"
printf '{"versionCode":2,"url":"http://10.0.2.2:8000/Literium.apk","sha256":"%s"}\n' \
  "$(sha256sum "$DIR/v2.apk" | cut -d' ' -f1)" > "$DIR/www/latest.json"
python3 -m http.server 8000 --directory "$DIR/www" >/dev/null 2>&1 &
trap 'kill %1 2>/dev/null; adb logcat -d | grep -E "LiteriumUpdate|AndroidRuntime|WM-" | tail -60' EXIT

adb install "$DIR/v1.apk"
adb shell appops set $PKG REQUEST_INSTALL_PACKAGES allow   # ما يفعله المستخدم مرة واحدة
adb logcat -c
adb shell am start -n $PKG/.MainActivity
wait_for sh -c 'adb logcat -d -s LiteriumUpdate | grep -q "downloaded 2"'
[ "$(version)" = 1 ] || { echo "ثُبّت التحديث والتطبيق مفتوح"; exit 1; }
adb shell input keyevent KEYCODE_HOME
wait_for sh -c "adb shell dumpsys package $PKG | grep -q 'versionCode=2 '"
sleep 15   # رقم النسخة يظهر قبل أن ينتهي النظام من إيقاف العملية القديمة
adb logcat -b crash -c
adb shell am start -W -n $PKG/.MainActivity
sleep 8
crashes=$(adb logcat -b crash -d)
if ! adb shell pidof $PKG >/dev/null || echo "$crashes" | grep -q "$PKG"; then
  echo "النسخة الجديدة لا تعمل"; echo "$crashes" | tail -60
  adb logcat -d | grep -E "$PKG|ActivityManager" | tail -40
  exit 1
fi
echo "✓ التطبيق حدّث نفسه من 1 إلى $(version)"
