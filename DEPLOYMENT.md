# ⚠️ اقرأ هذا قبل أي تعديل: النشر والمزامنة تلقائيان

> **Every merge into `main` goes to production by itself** (web on two hosts, Firestore rules, Android APK).
> Details below are in Arabic.

## طريقة العمل
1. أنشئ فرعاً من `main`، ثم افتح Pull Request إلى `main`.
2. انتظر نجاح الفحوص، ثم ادمج. **لا تحتاج إلى أي خطوة نشر يدوية.**
3. تحقق: `/api/health` على الخادمين يعرض رقم آخر `commit` في `main`.

الفرع `kilo/ivory-engine-kc6` دُمج في `main` بتاريخ 2027-01-02، والعمل عليه لا يُنشر.

## ماذا يحدث بعد الدمج
| الوجهة | كيف تتحدّث | المدة التقريبية |
|---|---|---|
| Render `https://literium-wjct.onrender.com` | ينشر من `main` مباشرة | دقيقة إلى دقيقتين |
| AI Studio `https://literium.ai.studio` | `publish-web-release.yml` يبني فرع `web-release`، و`scripts/boot.mjs` يجلبه | 5 إلى 15 دقيقة |
| قواعد Firestore | `deploy-firestore-rules.yml` عند تغيّر `firestore.rules` | دقائق |
| تطبيق أندرويد | `build-kotlin-apk.yml` عند تغيّر `android-native/` | نحو 15 دقيقة |

## الويب وكوتلين تطبيقان منفصلان
- **تعديلات الخادم** (`server.ts`, `server/`) تصل التطبيقين معاً لأنهما يستعملان نفس الـAPI.
  لا تغيّر شكل طلب أو رد قائم دون تعديل كوتلين، والنسخ المثبتة القديمة ما زالت تستعمله.
- **تعديلات واجهة الويب** (`src/`) **لا تصل** إلى أندرويد. نفّذ المقابل في `android-native/` في نفس الـPR.
- إن كان التعديل يخص الويب وحده فاكتب `[web-only]` في رسالة الـcommit (وفي عنوان الدمج).
- فحص `web-kotlin-parity.yml` يفشل إن تغيّر `src/` دون `android-native/` ودون هذه العلامة.
  الفحص يتأكد من وجود تعديل فقط، لا من تطابق السلوك؛ هذا على المطوّر.
- المستخدم لا يحصل على APK الجديد تلقائياً داخل التطبيق: ينزّله من الموقع أو من GitHub Releases (أو Obtainium).

## ممنوع
- **لا تضغط Push من AI Studio إلى `main`.** ملفاته أقدم من المستودع وقد تستبدل الكود وتنشره.
- لا تعدّل فرع `web-release` يدوياً (يُكتب آلياً).
- لا تضع أسراراً في المستودع. المستودع عام.
- الأسرار تُضبط في كل خادم على حدة (Render وAI Studio).

## متى تحتاج AI Studio يدوياً
فقط إن تغيّر `scripts/boot.mjs` أو الأسرار: انقل الملف إلى AI Studio ثم اضغط Republish.
للإيقاف المؤقت للتحديث الذاتي: `LITERIUM_SELF_UPDATE=off`.

## إن لم يتحدّث AI Studio
1. راجع نتيجة `Publish web release` في GitHub Actions. إن فشلت، بقي الموقع على النسخة السابقة.
2. قارن `commit` في `/api/health` مع `release.json` على فرع `web-release`.
3. راجع سجل الخادم عن أسطر `[boot]`.
