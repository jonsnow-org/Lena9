var __create = Object.create;
var __defProp = Object.defineProperty;
var __getOwnPropDesc = Object.getOwnPropertyDescriptor;
var __getOwnPropNames = Object.getOwnPropertyNames;
var __getProtoOf = Object.getPrototypeOf;
var __hasOwnProp = Object.prototype.hasOwnProperty;
var __copyProps = (to, from, except, desc) => {
  if (from && typeof from === "object" || typeof from === "function") {
    for (let key of __getOwnPropNames(from))
      if (!__hasOwnProp.call(to, key) && key !== except)
        __defProp(to, key, { get: () => from[key], enumerable: !(desc = __getOwnPropDesc(from, key)) || desc.enumerable });
  }
  return to;
};
var __toESM = (mod, isNodeMode, target) => (target = mod != null ? __create(__getProtoOf(mod)) : {}, __copyProps(
  // If the importer is in node compatibility mode or this is not an ESM
  // file that has been converted to a CommonJS file using a Babel-
  // compatible transform (i.e. "__esModule" has not been set), then set
  // "default" to the CommonJS "module.exports" for node compatibility.
  isNodeMode || !mod || !mod.__esModule ? __defProp(target, "default", { value: mod, enumerable: true }) : target,
  mod
));

// server.ts
var import_express = __toESM(require("express"), 1);
var import_path = __toESM(require("path"), 1);
var import_fs2 = __toESM(require("fs"), 1);
var import_multer = __toESM(require("multer"), 1);
var import_vite = require("vite");
var import_dotenv = __toESM(require("dotenv"), 1);
var import_genai = require("@google/genai");

// server/paymentProvider.ts
var import_stripe = __toESM(require("stripe"), 1);
var StripeProvider = class {
  constructor() {
    this.name = "stripe";
    this.client = null;
  }
  getClient() {
    if (!this.client) {
      const key = process.env.STRIPE_SECRET_KEY;
      if (!key) throw new Error("STRIPE_SECRET_KEY \u063A\u064A\u0631 \u0645\u0636\u0628\u0648\u0637.");
      this.client = new import_stripe.default(key);
    }
    return this.client;
  }
  isConfigured() {
    return !!process.env.STRIPE_SECRET_KEY;
  }
  async createDepositCheckout(params) {
    const stripe = this.getClient();
    const session = await stripe.checkout.sessions.create({
      mode: "payment",
      line_items: [
        {
          price_data: {
            currency: params.currency,
            product_data: { name: "\u0634\u062D\u0646 \u0645\u062D\u0641\u0638\u0629 \u0644\u064A\u062A\u064A\u0631\u064A\u0648\u0645" },
            unit_amount: Math.round(params.amount * 100)
          },
          quantity: 1
        }
      ],
      metadata: { uid: params.uid, kind: "wallet_deposit" },
      success_url: params.successUrl,
      cancel_url: params.cancelUrl
    }, { idempotencyKey: params.idempotencyKey });
    if (!session.url) throw new Error("\u062A\u0639\u0630\u0631 \u0625\u0646\u0634\u0627\u0621 \u062C\u0644\u0633\u0629 \u0627\u0644\u062F\u0641\u0639.");
    return { checkoutUrl: session.url, providerRef: session.id };
  }
  parseWebhookEvent(rawBody, signatureHeader) {
    const stripe = this.getClient();
    const webhookSecret = process.env.STRIPE_WEBHOOK_SECRET;
    if (!webhookSecret) throw new Error("STRIPE_WEBHOOK_SECRET \u063A\u064A\u0631 \u0645\u0636\u0628\u0648\u0637.");
    if (!signatureHeader) throw new Error("missing_signature");
    const event = stripe.webhooks.constructEvent(rawBody, signatureHeader, webhookSecret);
    if (event.type === "checkout.session.completed") {
      const session = event.data.object;
      const uid = session.metadata?.uid;
      if (!uid || session.metadata?.kind !== "wallet_deposit") {
        return { kind: "ignored", eventId: event.id };
      }
      const amount = (session.amount_total || 0) / 100;
      if (amount <= 0) return { kind: "ignored", eventId: event.id };
      return {
        kind: "deposit_completed",
        uid,
        amount,
        currency: (session.currency || "usd").toUpperCase(),
        providerRef: session.id,
        eventId: event.id
      };
    }
    if (event.type === "account.updated") {
      const account = event.data.object;
      return {
        kind: "payout_account_updated",
        accountId: account.id,
        payoutsEnabled: !!account.payouts_enabled,
        eventId: event.id
      };
    }
    return { kind: "ignored", eventId: event.id };
  }
  async ensurePayoutAccount(params) {
    const stripe = this.getClient();
    let accountId = params.existingAccountId;
    if (!accountId) {
      const account2 = await stripe.accounts.create({
        type: "express",
        email: params.email || void 0,
        metadata: { uid: params.uid },
        capabilities: { transfers: { requested: true } }
      });
      accountId = account2.id;
    }
    const account = await stripe.accounts.retrieve(accountId);
    let onboardingUrl;
    if (!account.payouts_enabled || !account.details_submitted) {
      const link = await stripe.accountLinks.create({
        account: accountId,
        refresh_url: params.refreshUrl,
        return_url: params.returnUrl,
        type: "account_onboarding"
      });
      onboardingUrl = link.url;
    }
    return {
      accountId,
      status: {
        connected: true,
        payoutsEnabled: !!account.payouts_enabled,
        onboardingUrl
      }
    };
  }
  async getPayoutAccountStatus(accountId) {
    const stripe = this.getClient();
    const account = await stripe.accounts.retrieve(accountId);
    return { connected: true, payoutsEnabled: !!account.payouts_enabled };
  }
  async createPayout(params) {
    const stripe = this.getClient();
    try {
      const transfer = await stripe.transfers.create({
        amount: Math.round(params.amount * 100),
        currency: params.currency,
        destination: params.accountId,
        metadata: { uid: params.uid, idempotency_key: params.idempotencyKey }
      }, { idempotencyKey: params.idempotencyKey });
      return { ok: true, providerRef: transfer.id };
    } catch (err) {
      const uncertain = err?.type === "StripeConnectionError" || err?.type === "StripeAPIError" || Number(err?.statusCode || 0) >= 500;
      return {
        ok: false,
        uncertain,
        reason: err?.message || "\u0641\u0634\u0644 \u062A\u062D\u0648\u064A\u0644 \u0645\u0633\u062A\u062D\u0642\u0627\u062A \u0627\u0644\u0633\u062D\u0628."
      };
    }
  }
};
var stripeProvider = new StripeProvider();
var activeProvider = stripeProvider;

// server/finance.ts
var import_crypto2 = require("crypto");

// server/firebaseAdmin.ts
var import_app = require("firebase-admin/app");
var import_firestore = require("firebase-admin/firestore");
var import_auth = require("firebase-admin/auth");
var import_fs = require("fs");
var app = null;
var initAttempted = false;
var initError = null;
function tryInit() {
  if (initAttempted) return;
  initAttempted = true;
  try {
    const rawJson = process.env.FIREBASE_SERVICE_ACCOUNT_JSON;
    const jsonPath = process.env.FIREBASE_SERVICE_ACCOUNT_PATH;
    const projectId = process.env.FIREBASE_PROJECT_ID;
    const clientEmail = process.env.FIREBASE_CLIENT_EMAIL;
    let privateKey = process.env.FIREBASE_PRIVATE_KEY;
    let credential = null;
    if (rawJson && rawJson.trim()) {
      credential = (0, import_app.cert)(JSON.parse(rawJson));
    } else if (jsonPath && jsonPath.trim()) {
      credential = (0, import_app.cert)(JSON.parse((0, import_fs.readFileSync)(jsonPath, "utf8")));
    } else if (projectId && clientEmail && privateKey) {
      privateKey = privateKey.replace(/\\n/g, "\n");
      credential = (0, import_app.cert)({ projectId, clientEmail, privateKey });
    }
    if (!credential) {
      initError = "\u0644\u0645 \u064A\u062A\u0645 \u0636\u0628\u0637 \u0628\u064A\u0627\u0646\u0627\u062A \u0627\u0639\u062A\u0645\u0627\u062F Firebase Admin (FIREBASE_SERVICE_ACCOUNT_JSON \u0623\u0648 \u0627\u0644\u062B\u0644\u0627\u062B\u064A\u0629 FIREBASE_PROJECT_ID/CLIENT_EMAIL/PRIVATE_KEY).";
      return;
    }
    app = (0, import_app.initializeApp)({ credential });
  } catch (err) {
    initError = `\u0641\u0634\u0644 \u062A\u0647\u064A\u0626\u0629 Firebase Admin: ${err?.message || err}`;
    console.error(initError);
  }
}
function isAdminConfigured() {
  tryInit();
  return app !== null;
}
function getAdminInitError() {
  tryInit();
  return initError;
}
function getAdminDb() {
  tryInit();
  if (!app) {
    throw new Error(initError || "Firebase Admin \u063A\u064A\u0631 \u0645\u064F\u0647\u064A\u064E\u0651\u0623.");
  }
  return (0, import_firestore.getFirestore)(app);
}
function getAdminAuth() {
  tryInit();
  if (!app) {
    throw new Error(initError || "Firebase Admin \u063A\u064A\u0631 \u0645\u064F\u0647\u064A\u064E\u0651\u0623.");
  }
  return (0, import_auth.getAuth)(app);
}
var FieldValue = import_firestore.FieldValue;
async function verifyAdminRequest(authHeader) {
  const identity = await verifyRequestAuth(authHeader);
  if (identity.isAnonymous) throw new Error("admin_auth_required");
  const userSnap = await getAdminDb().collection("users").doc(identity.uid).get();
  const userData = userSnap.exists ? userSnap.data() || {} : {};
  const profileEmail = String(userData.email || identity.email || "").trim().toLowerCase();
  const ownerEmail = String(process.env.LITERIUM_OWNER_EMAIL || "").trim().toLowerCase();
  const isAdmin = userData.role === "admin" || !!ownerEmail && profileEmail === ownerEmail;
  if (!isAdmin) throw new Error("admin_required");
  return { uid: identity.uid, email: identity.email };
}
async function verifyRequestAuth(authHeader) {
  if (!authHeader || !authHeader.startsWith("Bearer ")) {
    throw new Error("missing_auth_token");
  }
  const token = authHeader.slice("Bearer ".length).trim();
  if (!token) {
    throw new Error("missing_auth_token");
  }
  const decoded = await getAdminAuth().verifyIdToken(token);
  return {
    uid: decoded.uid,
    email: decoded.email || null,
    isAnonymous: decoded.firebase?.sign_in_provider === "anonymous"
  };
}

// server/nowPayments.ts
var import_crypto = require("crypto");
var NOWPAYMENTS_API_BASE = "https://api.nowpayments.io/v1";
function isNowPaymentsConfigured() {
  return Boolean(process.env.NOWPAYMENTS_API_KEY);
}
function isNowPaymentsIpnConfigured() {
  return Boolean(process.env.NOWPAYMENTS_IPN_SECRET);
}
async function createNowPaymentsInvoice(params) {
  const apiKey = process.env.NOWPAYMENTS_API_KEY;
  if (!apiKey) throw new Error("nowpayments_not_configured");
  const requestBody = {
    price_amount: params.amount,
    price_currency: "usd",
    order_id: params.orderId,
    order_description: "\u0634\u062D\u0646 \u0645\u062D\u0641\u0638\u0629 \u0644\u064A\u062A\u064A\u0631\u064A\u0648\u0645",
    success_url: params.successUrl,
    cancel_url: params.cancelUrl
  };
  if (params.ipnCallbackUrl) requestBody.ipn_callback_url = params.ipnCallbackUrl;
  const res = await fetch(`${NOWPAYMENTS_API_BASE}/invoice`, {
    method: "POST",
    headers: {
      "x-api-key": apiKey,
      "Content-Type": "application/json"
    },
    body: JSON.stringify(requestBody)
  });
  const body = await res.json();
  if (!res.ok || !body.invoice_url) {
    throw new Error(body?.message || "\u062A\u0639\u0630\u0631 \u0625\u0646\u0634\u0627\u0621 \u0641\u0627\u062A\u0648\u0631\u0629 \u0627\u0644\u062F\u0641\u0639 \u0628\u0627\u0644\u0639\u0645\u0644\u0629 \u0627\u0644\u0631\u0642\u0645\u064A\u0629.");
  }
  return { invoiceUrl: body.invoice_url, invoiceId: String(body.id) };
}
async function createNowPaymentsDirectPayment(params) {
  const apiKey = process.env.NOWPAYMENTS_API_KEY;
  if (!apiKey) throw new Error("nowpayments_not_configured");
  const requestBody = {
    price_amount: params.amount,
    price_currency: "usd",
    pay_currency: "usdttrc20",
    order_id: params.orderId,
    order_description: "\u0634\u062D\u0646 \u0645\u062D\u0641\u0638\u0629 \u0644\u064A\u062A\u064A\u0631\u064A\u0648\u0645 - \u062F\u0641\u0639 \u0628\u0627\u0644\u0628\u0637\u0627\u0642\u0629 \u0639\u0628\u0631 \u0648\u0633\u064A\u0637 \u062E\u0627\u0631\u062C\u064A"
  };
  if (params.ipnCallbackUrl) requestBody.ipn_callback_url = params.ipnCallbackUrl;
  const res = await fetch(`${NOWPAYMENTS_API_BASE}/payment`, {
    method: "POST",
    headers: {
      "x-api-key": apiKey,
      "Content-Type": "application/json"
    },
    body: JSON.stringify(requestBody)
  });
  const body = await res.json();
  if (!res.ok || !body.pay_address) {
    throw new Error(body?.message || "\u062A\u0639\u0630\u0631 \u0625\u0646\u0634\u0627\u0621 \u0639\u0646\u0648\u0627\u0646 \u0627\u0633\u062A\u0644\u0627\u0645 \u0627\u0644\u062F\u0641\u0639.");
  }
  return {
    paymentId: String(body.payment_id),
    payAddress: String(body.pay_address),
    payCurrency: String(body.pay_currency || "usdttrc20"),
    payAmount: Number(body.pay_amount)
  };
}
function verifyNowPaymentsIpnSignature(rawBody, signatureHeader) {
  const secret = process.env.NOWPAYMENTS_IPN_SECRET;
  if (!secret || !signatureHeader) return false;
  const sortedBody = sortObjectKeys(rawBody);
  const computed = (0, import_crypto.createHmac)("sha512", secret).update(JSON.stringify(sortedBody)).digest("hex");
  return computed === signatureHeader;
}
function sortObjectKeys(obj) {
  if (Array.isArray(obj)) return obj.map(sortObjectKeys);
  if (obj !== null && typeof obj === "object") {
    return Object.keys(obj).sort().reduce((acc, key) => {
      acc[key] = sortObjectKeys(obj[key]);
      return acc;
    }, {});
  }
  return obj;
}

// src/utils/aiQuota.ts
var DEFAULT_FREE_DAILY_LIMIT = 10;
var SUBSCRIPTION_PLANS = [
  {
    id: "monthly",
    name: "\u0628\u0627\u0642\u0629 Pro \u0627\u0644\u0634\u0647\u0631\u064A\u0629",
    nameEn: "Monthly Pro Plan",
    price: 9.99,
    periodLabel: "\u0634\u0647\u0631\u064A\u0627\u064B",
    badge: "\u0627\u0644\u0623\u0643\u062B\u0631 \u0645\u0631\u0648\u0646\u0629",
    aiLimitLabel: "200 \u0627\u0633\u062A\u0639\u0644\u0627\u0645 \u0630\u0643\u064A / \u0634\u0647\u0631\u064A\u0627\u064B",
    features: [
      "200 \u0627\u0633\u062A\u0639\u0644\u0627\u0645 \u0634\u0647\u0631\u064A\u0627\u064B \u0645\u062F\u0639\u0648\u0645 \u0628\u0640 Gemini 3.7 Pro",
      "\u062A\u0648\u0644\u064A\u062F \u0647\u064A\u0627\u0643\u0644 \u0648\u0645\u0642\u0627\u0644\u0627\u062A \u0643\u0627\u0645\u0644\u0629 \u0628\u0636\u063A\u0637\u0629 \u0632\u0631 \u0648\u0627\u062D\u062F\u0629",
      "\u062A\u062F\u0642\u064A\u0642 \u0644\u063A\u0648\u064A\u060C \u0625\u0645\u0644\u0627\u0626\u064A \u0648\u0628\u0644\u0627\u063A\u064A \u0645\u062A\u0642\u062F\u0645 \u0644\u0644\u0646\u0635\u0648\u0635 \u0627\u0644\u0637\u0648\u064A\u0644\u0629",
      "\u0645\u0633\u0627\u0639\u062F \u0643\u062A\u0627\u0628\u0629 \u062A\u0641\u0627\u0639\u0644\u064A \u0644\u0644\u0625\u0644\u0647\u0627\u0645 \u0648\u0635\u064A\u0627\u063A\u0629 \u0627\u0644\u0623\u0641\u0643\u0627\u0631 24/7",
      "\u0623\u0648\u0644\u0648\u064A\u0629 \u0645\u0639\u0627\u0644\u062C\u0629 \u0633\u0631\u064A\u0639\u0629 \u0648\u0634\u0627\u0631\u0629 Pro \u0641\u064A \u0627\u0644\u0645\u0644\u0641 \u0627\u0644\u0634\u062E\u0635\u064A"
    ],
    popular: false
  },
  {
    id: "annual",
    name: "\u0628\u0627\u0642\u0629 Unlimited \u0627\u0644\u0633\u0646\u0648\u064A\u0629 VIP",
    nameEn: "Annual Unlimited VIP",
    price: 79.99,
    periodLabel: "\u0633\u0646\u0648\u064A\u0627\u064B (\u0648\u0641\u0631 35%)",
    badge: "\u0627\u0644\u0623\u0641\u0636\u0644 \u0642\u064A\u0645\u0629 \u2605",
    aiLimitLabel: "\u0627\u0633\u062A\u062E\u062F\u0627\u0645 \u063A\u064A\u0631 \u0645\u062D\u062F\u0648\u062F \u0637\u0648\u0627\u0644 \u0627\u0644\u0639\u0627\u0645 \u267E\uFE0F",
    features: [
      "\u0627\u0633\u062A\u062E\u062F\u0627\u0645 \u063A\u064A\u0631 \u0645\u062D\u062F\u0648\u062F \u0628\u0627\u0644\u0643\u0627\u0645\u0644 \u0644\u0640 Gemini 3.7 Pro \u0637\u0648\u0627\u0644 \u0627\u0644\u0639\u0627\u0645",
      "\u0634\u0627\u0631\u0629 VIP \u0627\u0644\u0630\u0647\u0628\u064A\u0629 \u0627\u0644\u0645\u0644\u0643\u064A\u0629 \u{1F451} \u0628\u062C\u0627\u0646\u0628 \u0627\u0633\u0645\u0643 \u0648\u0645\u0642\u0627\u0644\u0627\u062A\u0643",
      "\u0623\u0648\u0644\u0648\u064A\u0629 \u0642\u0635\u0648\u0649 \u0639\u0644\u0649 \u0627\u0644\u062E\u0648\u0627\u062F\u0645 \u0648\u0623\u0639\u0644\u0649 \u0633\u0631\u0639\u0629 \u0627\u0633\u062A\u062C\u0627\u0628\u0629 \u0628\u062F\u0648\u0646 \u0627\u0646\u062A\u0638\u0627\u0631",
      "\u062A\u062D\u0644\u064A\u0644\u0627\u062A \u0630\u0643\u064A\u0629 \u0648\u062A\u0648\u0642\u0639\u0627\u062A \u0645\u062A\u0642\u062F\u0645\u0629 \u0644\u0645\u0639\u062F\u0644\u0627\u062A \u0642\u0631\u0627\u0621\u0629 \u0648\u0645\u0628\u064A\u0639\u0627\u062A \u0645\u0642\u0627\u0644\u0627\u062A\u0643",
      "\u0645\u064A\u0632\u0627\u062A \u062D\u0635\u0631\u064A\u0629 \u0648\u062A\u062D\u062F\u064A\u062B\u0627\u062A \u0630\u0643\u0627\u0621 \u0627\u0635\u0637\u0646\u0627\u0639\u064A \u062A\u062C\u0631\u064A\u0628\u064A\u0629 \u0642\u0628\u0644 \u0627\u0644\u062C\u0645\u064A\u0639",
      "\u062A\u0648\u0641\u064A\u0631 35% \u0645\u0642\u0627\u0631\u0646\u0629 \u0628\u0627\u0644\u0627\u0634\u062A\u0631\u0627\u0643 \u0627\u0644\u0634\u0647\u0631\u064A (\u0641\u0642\u0637 ~6.6$/\u0634\u0647\u0631)"
    ],
    popular: true
  }
];
function checkAndRefreshQuota(existingQuota) {
  const now = Date.now();
  const defaultQuota = {
    freeDailyLimit: DEFAULT_FREE_DAILY_LIMIT,
    usedToday: 0,
    lastResetTime: new Date(now).toISOString(),
    isSubscriber: false,
    plan: "none"
  };
  if (!existingQuota) {
    return defaultQuota;
  }
  let isSubscriber = existingQuota.isSubscriber;
  let plan = existingQuota.plan;
  if (existingQuota.planExpiresAt) {
    const expireTime = new Date(existingQuota.planExpiresAt).getTime();
    if (now > expireTime) {
      isSubscriber = false;
      plan = "none";
    }
  }
  const lastReset = new Date(existingQuota.lastResetTime || now).getTime();
  const hoursPassed = (now - lastReset) / (1e3 * 60 * 60);
  if (hoursPassed >= 24) {
    return {
      ...existingQuota,
      isSubscriber,
      plan,
      usedToday: 0,
      lastResetTime: new Date(now).toISOString()
    };
  }
  return {
    ...existingQuota,
    isSubscriber,
    plan
  };
}
function applySubscriptionUpgrade(existingQuota, planId = "monthly", _paymentMethod) {
  const now = /* @__PURE__ */ new Date();
  const expiresAt = /* @__PURE__ */ new Date();
  if (planId === "monthly") {
    expiresAt.setDate(now.getDate() + 30);
  } else {
    expiresAt.setFullYear(now.getFullYear() + 1);
  }
  return {
    ...checkAndRefreshQuota(existingQuota),
    freeDailyLimit: DEFAULT_FREE_DAILY_LIMIT,
    usedToday: 0,
    lastResetTime: now.toISOString(),
    isSubscriber: true,
    plan: planId,
    planLimit: planId === "monthly" ? 200 : -1,
    usedThisPeriod: 0,
    periodStartTime: now.toISOString(),
    planExpiresAt: expiresAt.toISOString()
  };
}

// src/constants/payoutRules.ts
var MIN_PAYOUT_USD = 50;
var MIN_DEPOSIT_USD = 20;

// server/finance.ts
var TRON_ADDRESS = /^T[1-9A-HJ-NP-Za-km-z]{33}$/;
var TX_HASH = /^[0-9a-f]{64}$/i;
var USDT_TRC20_CONTRACT = "a614f803b6fd780986a42c78ec9c7f77e6ded13c";
var TRANSFER_TOPIC = "ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef";
var BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
function isEnabled(name) {
  return String(process.env[name] || "").trim().toLowerCase() === "true";
}
function safeHttpsUrl(value) {
  const raw = String(value || "").trim();
  try {
    const url = new URL(raw);
    return url.protocol === "https:" ? url.toString() : "";
  } catch {
    return "";
  }
}
function roundedUsd(value) {
  const n = Number(value);
  if (!Number.isFinite(n) || n <= 0 || n > 5e4) return null;
  const rounded = Math.round(n * 100) / 100;
  return Math.abs(rounded - n) < 1e-6 ? rounded : null;
}
function idempotencyDocId(uid, key) {
  const digest = (0, import_crypto2.createHash)("sha256").update(key).digest("hex");
  return `${uid}_${digest}`;
}
function cleanIdempotencyKey(req) {
  const bodyKey = String(req.body?.idempotencyKey || "");
  const headerKey = String(req.header("Idempotency-Key") || "");
  const key = (headerKey || bodyKey).trim();
  return /^[A-Za-z0-9_-]{16,100}$/.test(key) ? key : "";
}
function decodeTronAddress(hex20) {
  const clean = String(hex20 || "").replace(/^0x/i, "").replace(/^41(?=[0-9a-f]{40}$)/i, "").toLowerCase();
  if (!/^[0-9a-f]{40}$/.test(clean)) return "";
  const payload = Buffer.concat([Buffer.from([65]), Buffer.from(clean, "hex")]);
  const sha = (value) => (0, import_crypto2.createHash)("sha256").update(value).digest();
  const checksum = sha(sha(payload)).subarray(0, 4);
  const bytes = Buffer.concat([payload, checksum]);
  let n = BigInt(`0x${bytes.toString("hex")}`);
  let out = "";
  while (n > 0n) {
    out = BASE58[Number(n % 58n)] + out;
    n /= 58n;
  }
  for (const byte of bytes) {
    if (byte === 0) out = "1" + out;
    else break;
  }
  return out;
}
async function tronPost(path2, body) {
  const response = await fetch(`https://api.trongrid.io${path2}`, {
    method: "POST",
    headers: { "content-type": "application/json", accept: "application/json" },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(15e3)
  });
  if (!response.ok) throw new Error(`TronGrid HTTP ${response.status}`);
  return response.json();
}
async function verifyUsdtTrc20(hashInput, recipient, expectedUsd, createdAt) {
  const hash = String(hashInput || "").trim().toLowerCase().replace(/^0x/, "");
  if (!TX_HASH.test(hash)) return { status: "invalid", reason: "\u0631\u0642\u0645 \u0645\u0639\u0627\u0645\u0644\u0629 TRON \u063A\u064A\u0631 \u0635\u0627\u0644\u062D\u061B \u064A\u062C\u0628 \u0623\u0646 \u064A\u062A\u0643\u0648\u0646 \u0645\u0646 64 \u062E\u0627\u0646\u0629 hex." };
  if (!TRON_ADDRESS.test(recipient)) return { status: "invalid", reason: "\u0639\u0646\u0648\u0627\u0646 \u0627\u0633\u062A\u0642\u0628\u0627\u0644 USDT-TRC20 \u063A\u064A\u0631 \u0645\u0636\u0628\u0648\u0637 \u0639\u0644\u0649 \u0627\u0644\u062E\u0627\u062F\u0645." };
  const [solid, full] = await Promise.all([
    tronPost("/walletsolidity/gettransactioninfobyid", { value: hash }).catch(() => null),
    tronPost("/wallet/gettransactioninfobyid", { value: hash }).catch(() => null)
  ]);
  const info = solid && solid.id ? solid : full;
  if (!info || !info.id) return { status: "pending", reason: "\u0644\u0645 \u062A\u0638\u0647\u0631 \u0627\u0644\u0645\u0639\u0627\u0645\u0644\u0629 \u0639\u0644\u0649 \u0627\u0644\u0634\u0628\u0643\u0629 \u0628\u0639\u062F\u061B \u0623\u0639\u062F \u0627\u0644\u062A\u062D\u0642\u0642 \u0644\u0627\u062D\u0642\u0627\u064B." };
  if (!solid || !solid.id) return { status: "pending", reason: "\u0638\u0647\u0631\u062A \u0627\u0644\u0645\u0639\u0627\u0645\u0644\u0629 \u0644\u0643\u0646\u0647\u0627 \u0644\u0645 \u062A\u0635\u0644 \u0628\u0639\u062F \u0625\u0644\u0649 \u062A\u0623\u0643\u064A\u062F \u0627\u0644\u0634\u0628\u0643\u0629 \u0627\u0644\u0646\u0647\u0627\u0626\u064A." };
  if (String(info.result || "").toUpperCase() === "FAILED" || String(info.receipt?.result || "").toUpperCase() !== "SUCCESS") {
    return { status: "invalid", reason: "\u0641\u0634\u0644\u062A \u0645\u0639\u0627\u0645\u0644\u0629 \u0627\u0644\u062A\u062D\u0648\u064A\u0644 \u0639\u0644\u0649 \u0634\u0628\u0643\u0629 TRON." };
  }
  const logs = Array.isArray(info.log) ? info.log : [];
  const transfers = logs.filter(
    (log) => String(log?.address || "").toLowerCase().replace(/^41/, "") === USDT_TRC20_CONTRACT && Array.isArray(log?.topics) && String(log.topics[0] || "").toLowerCase() === TRANSFER_TOPIC && log.topics.length >= 3
  );
  const matching = transfers.map((log) => ({
    from: decodeTronAddress(String(log.topics[1] || "").slice(-40)),
    to: decodeTronAddress(String(log.topics[2] || "").slice(-40)),
    atomic: /^[0-9a-f]+$/i.test(String(log.data || "")) ? BigInt(`0x${String(log.data)}`) : 0n
  })).filter((item) => item.to === recipient && item.atomic > 0n);
  if (matching.length === 0) return { status: "invalid", reason: "\u0644\u0645 \u0646\u0639\u062B\u0631 \u0639\u0644\u0649 \u062A\u062D\u0648\u064A\u0644 USDT-TRC20 \u0625\u0644\u0649 \u0639\u0646\u0648\u0627\u0646 \u0644\u064A\u062A\u064A\u0631\u064A\u0648\u0645 \u0627\u0644\u0645\u062D\u062F\u062F \u062F\u0627\u062E\u0644 \u0647\u0630\u0647 \u0627\u0644\u0645\u0639\u0627\u0645\u0644\u0629." };
  const atomic = matching.reduce((sum, item) => sum + item.atomic, 0n);
  const amount = Number(atomic) / 1e6;
  if (amount + 1e-6 < expectedUsd) {
    return { status: "invalid", reason: `\u0627\u0644\u0645\u0628\u0644\u063A \u0627\u0644\u0648\u0627\u0635\u0644 ${amount.toFixed(6)} USDT \u0623\u0642\u0644 \u0645\u0646 \u0627\u0644\u0645\u0628\u0644\u063A \u0627\u0644\u0645\u0637\u0644\u0648\u0628 ${expectedUsd.toFixed(2)} USDT.` };
  }
  const blockTimeMs = Number(info.blockTimeStamp || 0) || void 0;
  const requestTime = createdAt ? new Date(createdAt).getTime() : 0;
  if (requestTime > 0 && blockTimeMs && blockTimeMs < requestTime - 12e4) {
    return { status: "invalid", reason: "\u0627\u0644\u0645\u0639\u0627\u0645\u0644\u0629 \u0623\u0642\u062F\u0645 \u0645\u0646 \u0637\u0644\u0628 \u0627\u0644\u0625\u064A\u062F\u0627\u0639 \u0627\u0644\u062D\u0627\u0644\u064A." };
  }
  return { status: "verified", amount, blockTimeMs, from: matching[0].from };
}
function configuredDepositMethods() {
  const methods = [];
  const trc20Address = String(process.env.LITERIUM_USDT_TRC20_ADDRESS || "").trim();
  if (TRON_ADDRESS.test(trc20Address)) {
    methods.push({
      id: "usdt_crypto",
      label: "USDT \u2014 \u0634\u0628\u0643\u0629 TRON (TRC20)",
      kind: "manual",
      network: "TRC20",
      address: trc20Address,
      instructions: "\u0623\u0631\u0633\u0644 USDT \u0639\u0644\u0649 \u0634\u0628\u0643\u0629 TRON / TRC20 \u0641\u0642\u0637 \u0625\u0644\u0649 \u0627\u0644\u0639\u0646\u0648\u0627\u0646 \u0627\u0644\u0645\u0639\u0631\u0648\u0636\u060C \u062B\u0645 \u0623\u062F\u062E\u0644 TxID. \u0644\u0627 \u062A\u0631\u0633\u0644 USDT \u0639\u0644\u0649 BEP20 \u0623\u0648 ERC20 \u0625\u0644\u0649 \u0647\u0630\u0627 \u0627\u0644\u0639\u0646\u0648\u0627\u0646."
    });
  }
  const bankDetails = String(process.env.LITERIUM_BANK_TRANSFER_DETAILS || "").trim();
  if (bankDetails) methods.push({ id: "bank_wire", label: "\u062A\u062D\u0648\u064A\u0644 \u0628\u0646\u0643\u064A", kind: "manual", instructions: bankDetails });
  const paypalUrl = safeHttpsUrl(process.env.LITERIUM_PAYPAL_PAYMENT_URL);
  if (paypalUrl) methods.push({ id: "paypal", label: "PayPal", kind: "manual", url: paypalUrl, instructions: "\u0623\u0643\u0645\u0644 \u0627\u0644\u062F\u0641\u0639 \u0639\u0628\u0631 \u0631\u0627\u0628\u0637 PayPal \u062B\u0645 \u0623\u062F\u062E\u0644 \u0631\u0642\u0645 \u0627\u0644\u0639\u0645\u0644\u064A\u0629 \u0623\u0648 \u0645\u0631\u062C\u0639 \u0627\u0644\u062F\u0641\u0639." });
  const payoneerUrl = safeHttpsUrl(process.env.LITERIUM_PAYONEER_PAYMENT_URL);
  if (payoneerUrl) methods.push({ id: "payoneer", label: "Payoneer", kind: "manual", url: payoneerUrl, instructions: "\u0623\u0643\u0645\u0644 \u0627\u0644\u062F\u0641\u0639 \u0639\u0628\u0631 \u0631\u0627\u0628\u0637 Payoneer \u062B\u0645 \u0623\u062F\u062E\u0644 \u0631\u0642\u0645 \u0627\u0644\u0639\u0645\u0644\u064A\u0629 \u0623\u0648 \u0645\u0631\u062C\u0639 \u0627\u0644\u062F\u0641\u0639." });
  return methods;
}
function configuredPayoutMethods() {
  const methods = [];
  if (isEnabled("LITERIUM_MANUAL_USDT_PAYOUTS_ENABLED")) {
    methods.push({ id: "usdt_crypto", label: "USDT \u2014 TRC20 (\u0645\u0631\u0627\u062C\u0639\u0629 \u0648\u062A\u062D\u0648\u064A\u0644 \u064A\u062F\u0648\u064A)", kind: "manual", network: "TRC20", instructions: "\u0623\u062F\u062E\u0644 \u0639\u0646\u0648\u0627\u0646 TRON / TRC20 \u0635\u062D\u064A\u062D\u0627\u064B \u0644\u0627\u0633\u062A\u0644\u0627\u0645 USDT." });
  }
  if (isEnabled("LITERIUM_MANUAL_BANK_PAYOUTS_ENABLED")) {
    methods.push({ id: "bank_wire", label: "\u062A\u062D\u0648\u064A\u0644 \u0628\u0646\u0643\u064A", kind: "manual", instructions: "\u0623\u062F\u062E\u0644 \u0628\u064A\u0627\u0646\u0627\u062A \u0627\u0644\u062D\u0633\u0627\u0628 \u0627\u0644\u0628\u0646\u0643\u064A / IBAN \u0644\u0627\u0633\u062A\u0644\u0627\u0645 \u0627\u0644\u062D\u0648\u0627\u0644\u0629." });
  }
  if (isEnabled("LITERIUM_MANUAL_PAYPAL_PAYOUTS_ENABLED")) {
    methods.push({ id: "paypal", label: "PayPal", kind: "manual", instructions: "\u0623\u062F\u062E\u0644 \u0627\u0644\u0628\u0631\u064A\u062F \u0623\u0648 \u0645\u0639\u0631\u0651\u0641 \u062D\u0633\u0627\u0628 PayPal." });
  }
  if (isEnabled("LITERIUM_MANUAL_PAYONEER_PAYOUTS_ENABLED")) {
    methods.push({ id: "payoneer", label: "Payoneer", kind: "manual", instructions: "\u0623\u062F\u062E\u0644 \u0627\u0644\u0628\u0631\u064A\u062F \u0623\u0648 \u0628\u064A\u0627\u0646\u0627\u062A \u062D\u0633\u0627\u0628 Payoneer." });
  }
  return methods;
}
function getLiteriumPaymentMethods() {
  const stripeReady = activeProvider.isConfigured() && !!process.env.STRIPE_WEBHOOK_SECRET && isAdminConfigured();
  const cryptoReady = isNowPaymentsConfigured() && isNowPaymentsIpnConfigured() && isAdminConfigured();
  const deposits = configuredDepositMethods();
  const payouts = configuredPayoutMethods();
  return {
    deposit: {
      manual: deposits,
      automated: [
        ...stripeReady ? [{ id: "stripe_card", label: "\u0628\u0637\u0627\u0642\u0629 \u0628\u0646\u0643\u064A\u0629 \u0639\u0628\u0631 Stripe", kind: "gateway" }] : [],
        ...cryptoReady ? [{ id: "nowpayments_crypto", label: "\u0639\u0645\u0644\u0627\u062A \u0631\u0642\u0645\u064A\u0629 \u0639\u0628\u0631 NOWPayments", kind: "gateway" }] : [],
        ...cryptoReady ? [{ id: "card_bridge", label: "\u0628\u0637\u0627\u0642\u0629 \u0639\u0628\u0631 \u0648\u0633\u064A\u0637 Guardarian \u0625\u0644\u0649 USDT-TRC20", kind: "gateway" }] : []
      ]
    },
    payout: {
      manual: payouts,
      automated: stripeReady ? [{ id: "stripe_connect", label: "\u0633\u062D\u0628 \u0628\u0646\u0643\u064A \u0639\u0628\u0631 Stripe Connect", kind: "gateway" }] : []
    },
    minimums: { depositUsd: MIN_DEPOSIT_USD, payoutUsd: MIN_PAYOUT_USD },
    currency: "USD"
  };
}
function sendAuthError(res, error) {
  const message = error instanceof Error ? error.message : String(error || "");
  if (message === "missing_auth_token" || message === "admin_auth_required") {
    res.status(401).json({ error: "auth_required", message: "\u064A\u0631\u062C\u0649 \u062A\u0633\u062C\u064A\u0644 \u0627\u0644\u062F\u062E\u0648\u0644 \u0628\u062D\u0633\u0627\u0628 \u0635\u0627\u0644\u062D." });
    return true;
  }
  if (message === "admin_required") {
    res.status(403).json({ error: "admin_required", message: "\u0647\u0630\u0627 \u0627\u0644\u0625\u062C\u0631\u0627\u0621 \u0645\u062E\u0635\u0635 \u0644\u0625\u062F\u0627\u0631\u0629 \u0627\u0644\u0645\u0646\u0635\u0629." });
    return true;
  }
  return false;
}
async function createMoneyRequest(req, res, kind) {
  if (!isAdminConfigured()) {
    return res.status(503).json({ error: "finance_not_configured", message: "\u0627\u0644\u062E\u062F\u0645\u0629 \u0627\u0644\u0645\u0627\u0644\u064A\u0629 \u063A\u064A\u0631 \u0645\u0647\u064A\u0623\u0629 \u0639\u0644\u0649 \u0627\u0644\u062E\u0627\u062F\u0645." });
  }
  try {
    const identity = await verifyRequestAuth(req.headers.authorization);
    if (identity.isAnonymous) return res.status(403).json({ error: "account_required", message: "\u064A\u062C\u0628 \u0627\u0633\u062A\u062E\u062F\u0627\u0645 \u062D\u0633\u0627\u0628 \u0645\u0633\u062C\u0644 \u0644\u0625\u062C\u0631\u0627\u0621 \u0645\u0639\u0627\u0645\u0644\u0629 \u0645\u0627\u0644\u064A\u0629." });
    const amount = roundedUsd(req.body?.amount);
    const method = String(req.body?.method || "").trim();
    const idempotencyKey = cleanIdempotencyKey(req);
    if (!amount || amount < (kind === "deposit" ? MIN_DEPOSIT_USD : MIN_PAYOUT_USD)) {
      return res.status(400).json({ error: "invalid_amount", message: `\u0627\u0644\u062D\u062F \u0627\u0644\u0623\u062F\u0646\u0649 ${kind === "deposit" ? MIN_DEPOSIT_USD : MIN_PAYOUT_USD}$ \u0648\u0627\u0644\u0645\u0628\u0644\u063A \u0628\u062D\u062F \u0623\u0642\u0635\u0649 50,000$ \u0648\u0628\u0645\u0646\u0632\u0644\u062A\u064A\u0646 \u0639\u0634\u0631\u064A\u062A\u064A\u0646.` });
    }
    if (!idempotencyKey) {
      return res.status(400).json({ error: "idempotency_key_required", message: "\u062A\u0639\u0630\u0631 \u062A\u062D\u062F\u064A\u062F \u0627\u0644\u0637\u0644\u0628 \u0628\u0634\u0643\u0644 \u0622\u0645\u0646. \u0623\u0639\u062F \u0627\u0644\u0645\u062D\u0627\u0648\u0644\u0629 \u0645\u0646 \u0627\u0644\u062A\u0637\u0628\u064A\u0642." });
    }
    const methods = kind === "deposit" ? configuredDepositMethods() : configuredPayoutMethods();
    if (!methods.some((item) => item.id === method)) {
      return res.status(409).json({ error: "payment_method_unavailable", message: "\u0637\u0631\u064A\u0642\u0629 \u0627\u0644\u062F\u0641\u0639 \u0627\u0644\u0645\u062D\u062F\u062F\u0629 \u063A\u064A\u0631 \u0645\u0641\u0639\u0651\u0644\u0629 \u062D\u0627\u0644\u064A\u0627\u064B. \u062D\u062F\u0651\u062B \u0627\u0644\u0635\u0641\u062D\u0629 \u0644\u0627\u062E\u062A\u064A\u0627\u0631 \u0627\u0644\u0637\u0631\u0642 \u0627\u0644\u0645\u062A\u0627\u062D\u0629." });
    }
    const reference = String(req.body?.reference || "").trim().slice(0, 200);
    const destination = String(req.body?.destination || "").trim().slice(0, 500);
    if (kind === "deposit" && !reference) {
      return res.status(400).json({ error: "payment_reference_required", message: "\u0623\u062F\u062E\u0644 \u0631\u0642\u0645 \u0627\u0644\u0639\u0645\u0644\u064A\u0629 \u0623\u0648 \u0645\u0631\u062C\u0639 \u0627\u0644\u062A\u062D\u0648\u064A\u0644 \u0628\u0639\u062F \u0627\u0644\u062F\u0641\u0639." });
    }
    if (kind === "deposit" && method === "usdt_crypto" && !TX_HASH.test(reference.replace(/^0x/i, ""))) {
      return res.status(400).json({ error: "invalid_txid", message: "\u0623\u062F\u062E\u0644 TxID \u0635\u062D\u064A\u062D\u0627\u064B \u0644\u0645\u0639\u0627\u0645\u0644\u0629 TRON \u0645\u0643\u0648\u0651\u0646\u0627\u064B \u0645\u0646 64 \u062E\u0627\u0646\u0629 hex." });
    }
    if (kind === "payout" && !destination) {
      return res.status(400).json({ error: "payout_destination_required", message: "\u0623\u062F\u062E\u0644 \u0639\u0646\u0648\u0627\u0646 \u0627\u0644\u0645\u062D\u0641\u0638\u0629 \u0623\u0648 \u0628\u064A\u0627\u0646\u0627\u062A \u0627\u0644\u0627\u0633\u062A\u0644\u0627\u0645." });
    }
    if (kind === "payout" && method === "usdt_crypto" && !TRON_ADDRESS.test(destination)) {
      return res.status(400).json({ error: "invalid_tron_address", message: "\u0623\u062F\u062E\u0644 \u0639\u0646\u0648\u0627\u0646 TRON / TRC20 \u0635\u062D\u064A\u062D\u0627\u064B." });
    }
    const db = getAdminDb();
    const requestCollection = kind === "deposit" ? "depositRequests" : "payoutRequests";
    const requestRef = db.collection(requestCollection).doc();
    const markerRef = db.collection("financeIdempotency").doc(idempotencyDocId(identity.uid, idempotencyKey));
    const userRef = db.collection("users").doc(identity.uid);
    const createdAt = (/* @__PURE__ */ new Date()).toISOString();
    const payloadHash = (0, import_crypto2.createHash)("sha256").update(JSON.stringify({
      kind,
      amount,
      method,
      reference,
      destination
    })).digest("hex");
    const response = await db.runTransaction(async (tx) => {
      const markerSnap = await tx.get(markerRef);
      if (markerSnap.exists) {
        const marker = markerSnap.data() || {};
        if (marker.kind !== kind || marker.userId !== identity.uid || marker.payloadHash && marker.payloadHash !== payloadHash) throw new Error("idempotency_conflict");
        const existingRequestId = String(marker.requestId || "");
        if (!existingRequestId) throw new Error("idempotency_request_missing");
        const existingRef = db.collection(requestCollection).doc(existingRequestId);
        const existingSnap = await tx.get(existingRef);
        if (!existingSnap.exists) throw new Error("idempotency_request_missing");
        return {
          requestId: existingRequestId,
          duplicate: true,
          status: String(existingSnap.data()?.status || "pending")
        };
      }
      const userSnap = await tx.get(userRef);
      if (!userSnap.exists) throw new Error("user_not_found");
      const userData = userSnap.data() || {};
      const requestData = {
        userId: identity.uid,
        amount,
        currency: "USD",
        method,
        status: "pending",
        createdAt,
        idempotencyKeyHash: (0, import_crypto2.createHash)("sha256").update(idempotencyKey).digest("hex"),
        ...kind === "deposit" ? { reference } : { destination, reservedAmount: amount, balanceReserved: true }
      };
      if (kind === "payout") {
        if (userData.kycDetails?.status !== "verified" && userData.isKycVerified !== true) {
          throw new Error("kyc_required");
        }
        const available = Number(userData.availableBalance || 0);
        if (!Number.isFinite(available) || available < amount) throw new Error("insufficient_balance");
        tx.update(userRef, { availableBalance: FieldValue.increment(-amount) });
        tx.set(db.collection("financeLedger").doc(`payout_reserve_${requestRef.id}`), {
          userId: identity.uid,
          requestId: requestRef.id,
          kind: "PAYOUT_RESERVED",
          amount,
          currency: "USD",
          direction: "debit",
          method,
          status: "reserved",
          description: "\u062D\u062C\u0632 \u0645\u0628\u0644\u063A \u0637\u0644\u0628 \u0627\u0644\u0633\u062D\u0628 \u0639\u0646\u062F \u062A\u0642\u062F\u064A\u0645 \u0627\u0644\u0637\u0644\u0628",
          createdAt
        });
      }
      tx.create(requestRef, requestData);
      tx.create(markerRef, { userId: identity.uid, kind, requestId: requestRef.id, payloadHash, createdAt });
      tx.set(db.collection("notifications").doc(), {
        userId: identity.uid,
        type: kind === "deposit" ? "system" : "withdrawal",
        title: kind === "deposit" ? "\u{1F4E5} \u062A\u0645 \u0627\u0633\u062A\u0644\u0627\u0645 \u0637\u0644\u0628 \u0627\u0644\u0625\u064A\u062F\u0627\u0639" : "\u{1F4E4} \u062A\u0645 \u062D\u062C\u0632 \u0645\u0628\u0644\u063A \u0637\u0644\u0628 \u0627\u0644\u0633\u062D\u0628",
        message: kind === "deposit" ? `\u0627\u0633\u062A\u0644\u0645\u0646\u0627 \u0637\u0644\u0628 \u0625\u064A\u062F\u0627\u0639 ${amount.toFixed(2)}$ \u0639\u0628\u0631 ${method}. \u0644\u0646 \u064A\u064F\u0636\u0627\u0641 \u0627\u0644\u0631\u0635\u064A\u062F \u0642\u0628\u0644 \u0627\u0644\u062A\u062D\u0642\u0642 \u0645\u0646 \u0648\u0635\u0648\u0644 \u0627\u0644\u062F\u0641\u0639\u0629.` : `\u062A\u0645 \u062D\u062C\u0632 ${amount.toFixed(2)}$ \u0645\u0646 \u0623\u0631\u0628\u0627\u062D\u0643 \u0627\u0644\u0645\u062A\u0627\u062D\u0629 \u0644\u0637\u0644\u0628 \u0627\u0644\u0633\u062D\u0628. \u0633\u064A\u0638\u0647\u0631 \u0627\u0644\u0642\u0631\u0627\u0631 \u0641\u064A \u0633\u062C\u0644 \u0627\u0644\u0639\u0645\u0644\u064A\u0627\u062A.`,
        isRead: false,
        createdAt
      });
      return { requestId: requestRef.id, duplicate: false, status: "pending" };
    });
    if (!response) return res.status(500).json({ error: "request_failed" });
    return res.status(response.duplicate ? 200 : 201).json(response);
  } catch (error) {
    if (sendAuthError(res, error)) return;
    const message = error instanceof Error ? error.message : "";
    if (message === "idempotency_conflict") return res.status(409).json({ error: message, message: "\u0645\u0641\u062A\u0627\u062D \u0627\u0644\u0637\u0644\u0628 \u0645\u0633\u062A\u062E\u062F\u0645 \u0644\u0639\u0645\u0644\u064A\u0629 \u0645\u0627\u0644\u064A\u0629 \u0645\u062E\u062A\u0644\u0641\u0629." });
    if (message === "kyc_required") return res.status(403).json({ error: message, message: "\u064A\u062C\u0628 \u0625\u0643\u0645\u0627\u0644 \u0627\u0644\u062A\u062D\u0642\u0642 \u0645\u0646 \u0627\u0644\u0647\u0648\u064A\u0629 \u0642\u0628\u0644 \u0627\u0644\u0633\u062D\u0628." });
    if (message === "insufficient_balance") return res.status(409).json({ error: message, message: "\u0627\u0644\u0631\u0635\u064A\u062F \u0627\u0644\u0645\u062A\u0627\u062D \u0623\u0642\u0644 \u0645\u0646 \u0627\u0644\u0645\u0628\u0644\u063A \u0627\u0644\u0645\u0637\u0644\u0648\u0628\u061B \u0644\u0645 \u064A\u062A\u0645 \u0625\u0646\u0634\u0627\u0621 \u0637\u0644\u0628 \u0623\u0648 \u062D\u062C\u0632 \u0645\u0628\u0644\u063A." });
    if (message === "user_not_found") return res.status(404).json({ error: message });
    console.error(`Manual ${kind} request failed:`, message);
    return res.status(500).json({ error: "finance_request_failed", message: "\u062A\u0639\u0630\u0631 \u062A\u0633\u062C\u064A\u0644 \u0627\u0644\u0637\u0644\u0628 \u0627\u0644\u0645\u0627\u0644\u064A. \u0644\u0645 \u064A\u062A\u0645 \u0627\u0639\u062A\u0645\u0627\u062F \u0623\u064A \u0645\u0628\u0644\u063A\u061B \u062D\u0627\u0648\u0644 \u0645\u062C\u062F\u062F\u0627\u064B \u0628\u0646\u0641\u0633 \u0627\u0644\u0637\u0644\u0628." });
  }
}
async function finalizeDeposit(requestId, verification, reviewedBy, source) {
  const db = getAdminDb();
  const requestRef = db.collection("depositRequests").doc(requestId);
  const now = (/* @__PURE__ */ new Date()).toISOString();
  const auditRef = db.collection("financeAudit").doc();
  const settlementActor = source === "user_verification" ? "system:trc20-verifier" : reviewedBy;
  let result = { ok: false };
  let verifiedUsdtAmount = null;
  let verifiedUsdtBlockTimeMs = null;
  await db.runTransaction(async (tx) => {
    const requestSnap = await tx.get(requestRef);
    if (!requestSnap.exists) {
      result = { ok: false, reason: "request_not_found" };
      return;
    }
    const request = requestSnap.data() || {};
    if (request.status === "approved") {
      result = { ok: true, duplicate: true };
      return;
    }
    if (request.status !== "pending") {
      result = { ok: false, reason: "request_not_pending" };
      return;
    }
    const userId = String(request.userId || "");
    const requestedAmount = Number(request.amount || 0);
    if (!userId || !Number.isFinite(requestedAmount) || requestedAmount <= 0) {
      result = { ok: false, reason: "invalid_request" };
      return;
    }
    const userRef = db.collection("users").doc(userId);
    const ledgerRef = db.collection("financeLedger").doc(`deposit_${requestId}`);
    const userSnap = await tx.get(userRef);
    const ledgerSnap = await tx.get(ledgerRef);
    let hashClaimRef = null;
    let hashClaimExists = false;
    if (request.method === "usdt_crypto") {
      const hash = String(request.reference || "").trim().toLowerCase().replace(/^0x/, "");
      if (!verification || verification.status !== "verified" || !TX_HASH.test(hash)) {
        result = { ok: false, reason: "chain_verification_required" };
        return;
      }
      verifiedUsdtAmount = verification.amount;
      verifiedUsdtBlockTimeMs = verification.blockTimeMs || null;
      hashClaimRef = db.collection("paymentHashClaims").doc(hash);
      const claimSnap = await tx.get(hashClaimRef);
      hashClaimExists = claimSnap.exists;
      if (claimSnap.exists && String(claimSnap.data()?.requestId || "") !== requestId) {
        result = { ok: false, reason: "transaction_hash_already_used" };
        return;
      }
    }
    if (!userSnap.exists) {
      result = { ok: false, reason: "user_not_found" };
      return;
    }
    if (ledgerSnap.exists) {
      result = { ok: false, reason: "ledger_conflict" };
      return;
    }
    const creditAmount = request.method === "usdt_crypto" && verification?.status === "verified" ? Math.round(verification.amount * 1e6) / 1e6 : requestedAmount;
    if (!Number.isFinite(creditAmount) || creditAmount < requestedAmount) {
      result = { ok: false, reason: "verified_amount_below_request" };
      return;
    }
    if (hashClaimRef && !hashClaimExists) {
      tx.create(hashClaimRef, { requestId, userId, method: "usdt_crypto", createdAt: now });
    }
    tx.update(userRef, { walletBalance: FieldValue.increment(creditAmount) });
    tx.update(requestRef, {
      status: "approved",
      reviewedAt: now,
      reviewedBy: settlementActor,
      ...source === "user_verification" ? { verifiedByUserId: reviewedBy } : {},
      ...request.method === "usdt_crypto" && verification ? {
        chainVerified: true,
        verifiedAmount: creditAmount,
        overpaymentAmount: Math.max(0, Number((creditAmount - requestedAmount).toFixed(6))),
        verifiedAt: now,
        providerRef: String(request.reference || "").trim().toLowerCase().replace(/^0x/, ""),
        chainBlockTimeMs: verifiedUsdtBlockTimeMs
      } : {}
    });
    tx.create(ledgerRef, {
      userId,
      requestId,
      kind: "DEPOSIT_CREDIT",
      amount: creditAmount,
      requestedAmount,
      overpaymentAmount: Math.max(0, Number((creditAmount - requestedAmount).toFixed(6))),
      currency: "USD",
      direction: "credit",
      method: String(request.method || ""),
      status: "completed",
      providerRef: request.method === "usdt_crypto" ? String(request.reference || "").trim() : String(request.reference || ""),
      source,
      performedBy: settlementActor,
      ...source === "user_verification" ? { verifiedByUserId: reviewedBy } : {},
      createdAt: now
    });
    tx.create(auditRef, {
      userId,
      requestId,
      collection: "depositRequests",
      action: "approved",
      amount: creditAmount,
      requestedAmount,
      method: request.method,
      performedBy: settlementActor,
      ...source === "user_verification" ? { verifiedByUserId: reviewedBy } : {},
      createdAt: now
    });
    tx.set(db.collection("notifications").doc(), {
      userId,
      type: "system",
      title: "\u{1F4B0} \u062A\u0645 \u0627\u0639\u062A\u0645\u0627\u062F \u0625\u064A\u062F\u0627\u0639\u0643 \u0648\u0625\u0636\u0627\u0641\u0629 \u0627\u0644\u0631\u0635\u064A\u062F",
      message: `\u062A\u0645 \u0627\u0644\u062A\u062D\u0642\u0642 \u0645\u0646 \u0625\u064A\u062F\u0627\u0639 ${creditAmount.toFixed(2)}$ \u0648\u0625\u0636\u0627\u0641\u062A\u0647 \u0625\u0644\u0649 \u0645\u062D\u0641\u0638\u062A\u0643.`,
      isRead: false,
      createdAt: now
    });
    result = { ok: true, duplicate: false };
  });
  return result;
}
async function reviewMoneyRequest(req, res) {
  if (!isAdminConfigured()) return res.status(503).json({ error: "finance_not_configured" });
  try {
    const admin = await verifyAdminRequest(req.headers.authorization);
    const collectionName = String(req.body?.collectionName || "");
    const requestId = String(req.body?.requestId || "").trim();
    const status = String(req.body?.status || "");
    const adminNote = String(req.body?.adminNote || "").trim().slice(0, 500);
    const providerRef = String(req.body?.providerRef || "").trim().slice(0, 200);
    if (collectionName === "payoutRequests" && status === "paid" && !providerRef) {
      return res.status(400).json({ error: "payout_reference_required", message: "\u0623\u062F\u062E\u0644 \u0645\u0631\u062C\u0639 \u0627\u0644\u062A\u062D\u0648\u064A\u0644 \u0627\u0644\u0641\u0639\u0644\u064A \u0642\u0628\u0644 \u062A\u0633\u062C\u064A\u0644 \u0627\u0644\u0633\u062D\u0628 \u0643\u0645\u062F\u0641\u0648\u0639." });
    }
    if (!["depositRequests", "payoutRequests"].includes(collectionName) || !requestId || !["approved", "rejected", "paid"].includes(status)) {
      return res.status(400).json({ error: "invalid_review_request" });
    }
    if (collectionName === "depositRequests" && status === "paid") return res.status(400).json({ error: "invalid_deposit_transition" });
    const db = getAdminDb();
    const requestRef = db.collection(collectionName).doc(requestId);
    const existing = await requestRef.get();
    if (!existing.exists) return res.status(404).json({ error: "request_not_found" });
    const requestData = existing.data() || {};
    if (collectionName === "depositRequests" && status === "approved") {
      let verification = null;
      if (requestData.method === "usdt_crypto") {
        const address = String(process.env.LITERIUM_USDT_TRC20_ADDRESS || "").trim();
        try {
          verification = await verifyUsdtTrc20(String(requestData.reference || ""), address, Number(requestData.amount), String(requestData.createdAt || ""));
        } catch (e) {
          return res.status(503).json({ error: "chain_verification_unavailable", message: "\u062A\u0639\u0630\u0631 \u0627\u0644\u0627\u062A\u0635\u0627\u0644 \u0628\u0634\u0628\u0643\u0629 TRON \u0627\u0644\u0622\u0646. \u0628\u0642\u064A \u0627\u0644\u0637\u0644\u0628 \u0645\u0639\u0644\u0651\u0642\u0627\u064B \u0648\u0644\u0645 \u064A\u062A\u063A\u064A\u0631 \u0627\u0644\u0631\u0635\u064A\u062F." });
        }
        if (verification.status !== "verified") {
          return res.status(409).json({ error: "chain_verification_not_complete", message: verification.reason });
        }
      }
      const result2 = await finalizeDeposit(requestId, verification, admin.uid, "admin_review");
      if (!result2.ok) return res.status(409).json({ error: result2.reason || "deposit_review_failed" });
      return res.json({ ok: true, duplicate: !!result2.duplicate, status: "approved" });
    }
    const auditRef = db.collection("financeAudit").doc();
    const now = (/* @__PURE__ */ new Date()).toISOString();
    let result = { ok: false };
    await db.runTransaction(async (tx) => {
      const requestSnap = await tx.get(requestRef);
      if (!requestSnap.exists) {
        result = { ok: false, reason: "request_not_found" };
        return;
      }
      const request = requestSnap.data() || {};
      const currentStatus = String(request.status || "pending");
      if (currentStatus === status) {
        result = { ok: true, duplicate: true };
        return;
      }
      if (collectionName === "payoutRequests") {
        const allowed = status === "approved" ? currentStatus === "pending" : status === "paid" ? currentStatus === "pending" || currentStatus === "approved" : currentStatus === "pending" || currentStatus === "approved";
        if (!allowed) {
          result = { ok: false, reason: "invalid_status_transition" };
          return;
        }
        const userId = String(request.userId || "");
        const amount = Number(request.amount || 0);
        if (!userId || !Number.isFinite(amount) || amount <= 0) {
          result = { ok: false, reason: "invalid_request" };
          return;
        }
        const userRef = db.collection("users").doc(userId);
        const userSnap = await tx.get(userRef);
        if (!userSnap.exists) {
          result = { ok: false, reason: "user_not_found" };
          return;
        }
        const hadReservation = request.balanceReserved === true;
        const reservedAmount = Number(request.reservedAmount || 0);
        if (hadReservation && Math.abs(reservedAmount - amount) > 1e-6) {
          result = { ok: false, reason: "reservation_amount_mismatch" };
          return;
        }
        const reserved = hadReservation && Math.abs(reservedAmount - amount) <= 1e-6;
        if (status === "paid" && !reserved) {
          const available = Number(userSnap.data()?.availableBalance || 0);
          if (available < amount) {
            result = { ok: false, reason: "insufficient_balance_for_legacy_payout" };
            return;
          }
          tx.update(userRef, { availableBalance: FieldValue.increment(-amount) });
          tx.create(db.collection("financeLedger").doc(`payout_legacy_paid_${requestId}`), {
            userId,
            requestId,
            kind: "PAYOUT_PAID_LEGACY_DEBIT",
            amount,
            currency: "USD",
            direction: "debit",
            method: String(request.method || ""),
            status: "completed",
            performedBy: admin.uid,
            createdAt: now
          });
        }
        if (status === "rejected" && reserved) {
          tx.update(userRef, { availableBalance: FieldValue.increment(amount) });
          tx.create(db.collection("financeLedger").doc(`payout_refund_${requestId}`), {
            userId,
            requestId,
            kind: "PAYOUT_RESERVATION_REFUND",
            amount,
            currency: "USD",
            direction: "credit",
            method: String(request.method || ""),
            status: "completed",
            performedBy: admin.uid,
            createdAt: now
          });
        }
        tx.update(requestRef, {
          status,
          reviewedAt: now,
          reviewedBy: admin.uid,
          ...adminNote ? { adminNote } : {},
          ...status === "paid" ? { paidAt: now, paidBy: admin.uid, providerRef } : {},
          ...status === "rejected" && reserved ? { balanceReserved: false, reserveStatus: "refunded" } : {}
        });
        if (status === "paid") {
          tx.create(db.collection("financeLedger").doc(`payout_settled_${requestId}`), {
            userId,
            requestId,
            kind: "PAYOUT_SETTLED",
            amount,
            currency: "USD",
            direction: "settlement",
            method: String(request.method || ""),
            providerRef,
            status: "completed",
            performedBy: admin.uid,
            createdAt: now
          });
        }
      } else {
        if (currentStatus !== "pending" || !["approved", "rejected"].includes(status)) {
          result = { ok: false, reason: "invalid_status_transition" };
          return;
        }
        if (status === "rejected") {
          tx.update(requestRef, { status, reviewedAt: now, reviewedBy: admin.uid, ...adminNote ? { adminNote } : {} });
          const userId = String(request.userId || "");
          tx.set(db.collection("notifications").doc(), {
            userId,
            type: "system",
            title: "\u274C \u062A\u0645 \u0631\u0641\u0636 \u0637\u0644\u0628 \u0627\u0644\u0625\u064A\u062F\u0627\u0639",
            message: adminNote || "\u062A\u0639\u0630\u0631 \u0627\u0639\u062A\u0645\u0627\u062F \u0637\u0644\u0628 \u0627\u0644\u0625\u064A\u062F\u0627\u0639. \u062A\u0648\u0627\u0635\u0644 \u0645\u0639 \u0627\u0644\u062F\u0639\u0645 \u0639\u0646\u062F \u0627\u0644\u062D\u0627\u062C\u0629.",
            isRead: false,
            createdAt: now
          });
        } else {
          result = { ok: false, reason: "deposit_approval_requires_credit_path" };
          return;
        }
      }
      tx.create(auditRef, {
        userId: String(request.userId || ""),
        requestId,
        collection: collectionName,
        action: status,
        amount: Number(request.amount || 0),
        method: String(request.method || ""),
        adminNote,
        performedBy: admin.uid,
        createdAt: now
      });
      if (collectionName === "payoutRequests") {
        tx.set(db.collection("notifications").doc(), {
          userId: String(request.userId || ""),
          type: "withdrawal",
          title: status === "approved" ? "\u2705 \u062A\u0645\u062A \u0627\u0644\u0645\u0648\u0627\u0641\u0642\u0629 \u0639\u0644\u0649 \u0637\u0644\u0628 \u0627\u0644\u0633\u062D\u0628" : status === "paid" ? "\u{1F4B8} \u062A\u0645 \u062A\u0646\u0641\u064A\u0630 \u0637\u0644\u0628 \u0627\u0644\u0633\u062D\u0628" : "\u274C \u062A\u0645 \u0631\u0641\u0636 \u0637\u0644\u0628 \u0627\u0644\u0633\u062D\u0628",
          message: status === "approved" ? "\u062A\u0645\u062A \u0627\u0644\u0645\u0648\u0627\u0641\u0642\u0629 \u0639\u0644\u0649 \u0637\u0644\u0628 \u0627\u0644\u0633\u062D\u0628. \u0633\u062A\u0635\u0644\u0643 \u062D\u0627\u0644\u0629 \u0627\u0644\u062A\u062D\u0648\u064A\u0644 \u0628\u0639\u062F \u0627\u0644\u062A\u0646\u0641\u064A\u0630." : status === "paid" ? `\u062A\u0645 \u062A\u0633\u062C\u064A\u0644 \u062A\u062D\u0648\u064A\u0644 ${Number(request.amount || 0).toFixed(2)}$ \u0643\u0645\u062F\u0641\u0648\u0639. \u0627\u062D\u062A\u0641\u0638 \u0628\u0645\u0631\u062C\u0639 \u0627\u0644\u062A\u062D\u0648\u064A\u0644 \u0625\u0646 \u0648\u064F\u062C\u062F.` : adminNote || "\u062A\u0645 \u0631\u0641\u0636 \u0637\u0644\u0628 \u0627\u0644\u0633\u062D\u0628 \u0648\u0625\u0631\u062C\u0627\u0639 \u0627\u0644\u0645\u0628\u0644\u063A \u0627\u0644\u0645\u062D\u062C\u0648\u0632 \u0625\u0644\u0649 \u0631\u0635\u064A\u062F\u0643 \u0627\u0644\u0645\u062A\u0627\u062D.",
          isRead: false,
          createdAt: now
        });
      }
      result = { ok: true, duplicate: false };
    });
    if (!result.ok) return res.status(409).json({ error: result.reason || "finance_review_failed" });
    return res.json({ ok: true, duplicate: !!result.duplicate, status });
  } catch (error) {
    if (sendAuthError(res, error)) return;
    console.error("Finance review failed:", error instanceof Error ? error.message : error);
    return res.status(500).json({ error: "finance_review_failed", message: "\u062A\u0639\u0630\u0631 \u062A\u062D\u062F\u064A\u062B \u0627\u0644\u0637\u0644\u0628 \u0627\u0644\u0645\u0627\u0644\u064A. \u0644\u0645 \u064A\u064F\u0639\u062A\u0645\u062F \u0623\u064A \u062A\u062D\u0648\u064A\u0644 \u062E\u0627\u0631\u062C \u0627\u0644\u062E\u0627\u062F\u0645." });
  }
}
async function verifyUserUsdtDeposit(req, res) {
  if (!isAdminConfigured()) return res.status(503).json({ error: "finance_not_configured" });
  try {
    const identity = await verifyRequestAuth(req.headers.authorization);
    if (identity.isAnonymous) return res.status(403).json({ error: "account_required" });
    const requestId = String(req.body?.requestId || "").trim();
    if (!requestId) return res.status(400).json({ error: "request_id_required" });
    const db = getAdminDb();
    const requestRef = db.collection("depositRequests").doc(requestId);
    const snap = await requestRef.get();
    if (!snap.exists) return res.status(404).json({ error: "request_not_found" });
    const request = snap.data() || {};
    if (String(request.userId || "") !== identity.uid) return res.status(403).json({ error: "forbidden" });
    if (request.method !== "usdt_crypto") return res.status(400).json({ error: "not_a_trc20_request" });
    if (request.status === "approved") return res.json({ ok: true, duplicate: true, status: "approved" });
    if (request.status !== "pending") return res.status(409).json({ error: "request_not_pending" });
    let verification;
    try {
      verification = await verifyUsdtTrc20(
        String(request.reference || ""),
        String(process.env.LITERIUM_USDT_TRC20_ADDRESS || "").trim(),
        Number(request.amount),
        String(request.createdAt || "")
      );
    } catch {
      return res.status(503).json({ error: "chain_verification_unavailable", message: "\u062A\u0639\u0630\u0631 \u0627\u0644\u0627\u062A\u0635\u0627\u0644 \u0628\u0634\u0628\u0643\u0629 TRON \u0627\u0644\u0622\u0646. \u0623\u0639\u062F \u0627\u0644\u0645\u062D\u0627\u0648\u0644\u0629 \u0644\u0627\u062D\u0642\u0627\u064B\u061B \u0644\u0645 \u064A\u064F\u0636\u0641 \u0623\u064A \u0631\u0635\u064A\u062F." });
    }
    if (verification.status === "pending") return res.status(202).json({ ok: false, status: "pending", message: verification.reason });
    if (verification.status === "invalid") return res.status(400).json({ error: "chain_payment_invalid", message: verification.reason });
    const result = await finalizeDeposit(requestId, verification, identity.uid, "user_verification");
    if (!result.ok) return res.status(409).json({ error: result.reason || "deposit_credit_failed" });
    return res.json({ ok: true, duplicate: !!result.duplicate, status: "approved" });
  } catch (error) {
    if (sendAuthError(res, error)) return;
    console.error("USDT deposit verification failed:", error instanceof Error ? error.message : error);
    return res.status(500).json({ error: "deposit_verification_failed" });
  }
}
async function reviewSubscriptionRequest(req, res) {
  if (!isAdminConfigured()) return res.status(503).json({ error: "finance_not_configured" });
  try {
    const admin = await verifyAdminRequest(req.headers.authorization);
    const requestId = String(req.body?.requestId || "").trim();
    const status = String(req.body?.status || "");
    const adminNote = String(req.body?.adminNote || "").trim().slice(0, 500);
    if (!requestId || !["approved", "rejected"].includes(status)) {
      return res.status(400).json({ error: "invalid_subscription_review" });
    }
    const db = getAdminDb();
    const requestRef = db.collection("purchaseRequests").doc(requestId);
    const now = (/* @__PURE__ */ new Date()).toISOString();
    let result = { ok: false };
    await db.runTransaction(async (tx) => {
      const requestSnap = await tx.get(requestRef);
      if (!requestSnap.exists) {
        result = { ok: false, reason: "request_not_found" };
        return;
      }
      const request = requestSnap.data() || {};
      const articleId = String(request.articleId || "");
      if (!articleId.startsWith("subscription_")) {
        result = { ok: false, reason: "not_a_subscription_request" };
        return;
      }
      const currentStatus = String(request.status || "pending");
      if (currentStatus === status) {
        result = { ok: true, duplicate: true };
        return;
      }
      if (currentStatus !== "pending") {
        result = { ok: false, reason: "invalid_status_transition" };
        return;
      }
      const planId = articleId.includes("_annual_") ? "annual" : articleId.includes("_monthly_") ? "monthly" : "";
      const plan = SUBSCRIPTION_PLANS.find((item) => item.id === planId);
      if (!plan) {
        result = { ok: false, reason: "unknown_subscription_plan" };
        return;
      }
      const buyerId = String(request.buyerId || request.userId || "");
      const amount = Number(request.amount || 0);
      if (!buyerId || !Number.isFinite(amount) || Math.abs(amount - plan.price) > 1e-3) {
        result = { ok: false, reason: "subscription_price_mismatch" };
        return;
      }
      const userRef = db.collection("users").doc(buyerId);
      const userSnap = await tx.get(userRef);
      if (!userSnap.exists) {
        result = { ok: false, reason: "user_not_found" };
        return;
      }
      const userData = userSnap.data() || {};
      const isWalletPayment = String(request.articleTitle || "").includes("\u0645\u062D\u0641\u0638\u0629");
      const paymentReference = String(request.paymentReference || "").trim().slice(0, 160);
      if (status === "approved") {
        if (!isWalletPayment && !paymentReference) {
          result = { ok: false, reason: "subscription_payment_proof_required" };
          return;
        }
        if (isWalletPayment) {
          const walletBalance = Number(userData.walletBalance || 0);
          if (!Number.isFinite(walletBalance) || walletBalance < amount) {
            result = { ok: false, reason: "insufficient_wallet_balance" };
            return;
          }
          tx.update(userRef, { walletBalance: FieldValue.increment(-amount) });
          tx.create(db.collection("financeLedger").doc(`subscription_${requestId}`), {
            userId: buyerId,
            requestId,
            kind: "SUBSCRIPTION_PURCHASE_DEBIT",
            amount,
            currency: "USD",
            direction: "debit",
            method: "literium_wallet",
            status: "completed",
            performedBy: admin.uid,
            createdAt: now
          });
        }
        const quota = applySubscriptionUpgrade(userData.aiQuota, planId);
        tx.update(userRef, { aiQuota: quota });
      }
      tx.update(requestRef, {
        status,
        reviewedAt: now,
        reviewedBy: admin.uid,
        ...adminNote ? { adminNote } : {},
        ...status === "approved" ? { paymentReviewed: true, paymentReviewedAt: now } : {}
      });
      tx.create(db.collection("financeAudit").doc(), {
        userId: buyerId,
        requestId,
        collection: "purchaseRequests",
        action: status,
        amount,
        method: isWalletPayment ? "literium_wallet" : String(request.articleTitle || "external_manual"),
        paymentReference: paymentReference || null,
        performedBy: admin.uid,
        adminNote,
        createdAt: now
      });
      tx.set(db.collection("notifications").doc(), {
        userId: buyerId,
        type: "system",
        title: status === "approved" ? "\u{1F451} \u062A\u0645 \u062A\u0641\u0639\u064A\u0644 \u0627\u0634\u062A\u0631\u0627\u0643 \u0627\u0644\u0630\u0643\u0627\u0621 \u0627\u0644\u0627\u0635\u0637\u0646\u0627\u0639\u064A" : "\u274C \u062A\u0645 \u0631\u0641\u0636 \u0637\u0644\u0628 \u0627\u0644\u0627\u0634\u062A\u0631\u0627\u0643",
        message: status === "approved" ? `\u062A\u0645 \u0627\u0639\u062A\u0645\u0627\u062F ${plan.name} \u0648\u062A\u062D\u062F\u064A\u062B \u062D\u0635\u0629 \u0627\u0644\u0630\u0643\u0627\u0621 \u0627\u0644\u0627\u0635\u0637\u0646\u0627\u0639\u064A. \u0631\u0642\u0645 \u0627\u0644\u0637\u0644\u0628: ${requestId}` : adminNote || "\u062A\u0645 \u0631\u0641\u0636 \u0637\u0644\u0628 \u0627\u0644\u0627\u0634\u062A\u0631\u0627\u0643 \u0628\u0639\u062F \u0645\u0631\u0627\u062C\u0639\u062A\u0647 \u0645\u0646 \u0625\u062F\u0627\u0631\u0629 \u0627\u0644\u0645\u0646\u0635\u0629.",
        isRead: false,
        createdAt: now
      });
      result = { ok: true, duplicate: false };
    });
    if (!result.ok) {
      const statusCode = result.reason === "request_not_found" ? 404 : result.reason === "not_a_subscription_request" || result.reason === "unknown_subscription_plan" ? 400 : result.reason === "user_not_found" ? 404 : 409;
      const messages = {
        insufficient_wallet_balance: "\u0631\u0635\u064A\u062F \u0627\u0644\u0645\u062D\u0641\u0638\u0629 \u063A\u064A\u0631 \u0643\u0627\u0641\u064D\u061B \u0644\u0645 \u064A\u062A\u0645 \u062E\u0635\u0645 \u0623\u064A \u0645\u0628\u0644\u063A \u0648\u0644\u0645 \u064A\u062A\u0645 \u062A\u0641\u0639\u064A\u0644 \u0627\u0644\u0627\u0634\u062A\u0631\u0627\u0643.",
        subscription_payment_proof_required: "\u0644\u0627 \u064A\u0648\u062C\u062F \u0625\u062B\u0628\u0627\u062A \u062F\u0641\u0639 \u062E\u0627\u0631\u062C\u064A \u0644\u0644\u0637\u0644\u0628. \u0644\u0627 \u064A\u0645\u0643\u0646 \u0627\u0639\u062A\u0645\u0627\u062F\u0647 \u0642\u0628\u0644 \u062A\u0633\u062C\u064A\u0644 \u0645\u0631\u062C\u0639 \u0627\u0644\u062A\u062D\u0648\u064A\u0644.",
        subscription_price_mismatch: "\u0633\u0639\u0631 \u0627\u0644\u0637\u0644\u0628 \u0644\u0627 \u064A\u0637\u0627\u0628\u0642 \u0633\u0639\u0631 \u0627\u0644\u0628\u0627\u0642\u0629 \u0627\u0644\u0645\u0639\u062A\u0645\u062F \u0639\u0644\u0649 \u0627\u0644\u062E\u0627\u062F\u0645.",
        invalid_status_transition: "\u062A\u0645\u062A \u0645\u0639\u0627\u0644\u062C\u0629 \u0647\u0630\u0627 \u0627\u0644\u0637\u0644\u0628 \u0645\u0633\u0628\u0642\u0627\u064B \u0648\u0644\u0627 \u064A\u0645\u0643\u0646 \u062A\u063A\u064A\u064A\u0631 \u062D\u0627\u0644\u062A\u0647 \u0645\u0646 \u0647\u0630\u0627 \u0627\u0644\u0645\u0633\u0627\u0631."
      };
      return res.status(statusCode).json({ error: result.reason || "subscription_review_failed", message: messages[result.reason || ""] || "\u062A\u0639\u0630\u0631 \u0645\u0631\u0627\u062C\u0639\u0629 \u0637\u0644\u0628 \u0627\u0644\u0627\u0634\u062A\u0631\u0627\u0643." });
    }
    return res.json({ ok: true, duplicate: !!result.duplicate, status });
  } catch (error) {
    if (sendAuthError(res, error)) return;
    console.error("Subscription finance review failed:", error instanceof Error ? error.message : error);
    return res.status(500).json({ error: "subscription_review_failed", message: "\u062A\u0639\u0630\u0631 \u0627\u0639\u062A\u0645\u0627\u062F \u0627\u0644\u0627\u0634\u062A\u0631\u0627\u0643\u061B \u0644\u0645 \u062A\u064F\u0646\u0641\u0630 \u0623\u064A \u0639\u0645\u0644\u064A\u0629 \u0645\u0627\u0644\u064A\u0629 \u062E\u0627\u0631\u062C \u0627\u0644\u0645\u0639\u0627\u0645\u0644\u0629." });
  }
}
async function financeSummary(_req, res) {
  if (!isAdminConfigured()) return res.status(503).json({ error: "finance_not_configured" });
  try {
    await verifyAdminRequest(_req.headers.authorization);
    const db = getAdminDb();
    const [ledger, deposits, payouts, reconciliations, uncertainNowPayments] = await Promise.all([
      db.collection("financeLedger").orderBy("createdAt", "desc").limit(500).get(),
      db.collection("depositRequests").where("status", "==", "pending").limit(200).get(),
      db.collection("payoutRequests").where("status", "in", ["pending", "approved", "processing"]).limit(200).get(),
      db.collection("paymentReconciliation").where("status", "in", ["partially_paid", "duplicate_payment_for_order"]).limit(100).get(),
      db.collection("nowPaymentsIdempotency").where("state", "in", ["creating", "uncertain"]).limit(100).get()
    ]);
    const totals = { depositCreditsUsd: 0, payoutReservationsUsd: 0, payoutRefundsUsd: 0, payoutSettledUsd: 0, payoutLegacyDebitsUsd: 0 };
    const byMethod = {};
    for (const doc of ledger.docs) {
      const row = doc.data();
      const amount = Number(row.amount || 0);
      if (row.kind === "DEPOSIT_CREDIT") totals.depositCreditsUsd += amount;
      if (row.kind === "PAYOUT_RESERVED") totals.payoutReservationsUsd += amount;
      if (row.kind === "PAYOUT_RESERVATION_REFUND") totals.payoutRefundsUsd += amount;
      if (row.kind === "PAYOUT_SETTLED") totals.payoutSettledUsd += amount;
      if (row.kind === "PAYOUT_PAID_LEGACY_DEBIT") totals.payoutLegacyDebitsUsd += amount;
      const method = String(row.method || "unknown");
      byMethod[method] ||= { count: 0, amountUsd: 0 };
      byMethod[method].count += 1;
      byMethod[method].amountUsd += amount;
    }
    return res.json({
      pendingDeposits: deposits.size,
      pendingPayouts: payouts.size,
      partialPaymentsAwaitingReview: reconciliations.size,
      uncertainNowPaymentsAwaitingReview: uncertainNowPayments.size,
      ledgerEntries: ledger.size,
      recentLedger: ledger.docs.slice(0, 50).map((doc) => {
        const row = doc.data();
        return {
          id: doc.id,
          kind: String(row.kind || ""),
          userId: String(row.userId || ""),
          requestId: String(row.requestId || ""),
          amount: Number(row.amount || 0),
          requestedAmount: Number.isFinite(Number(row.requestedAmount)) ? Number(row.requestedAmount) : void 0,
          overpaymentAmount: Number.isFinite(Number(row.overpaymentAmount)) ? Number(row.overpaymentAmount) : void 0,
          currency: String(row.currency || "USD"),
          direction: String(row.direction || "credit"),
          method: String(row.method || ""),
          providerRef: String(row.providerRef || ""),
          status: String(row.status || ""),
          createdAt: String(row.createdAt || "")
        };
      }),
      partialPayments: reconciliations.docs.map((doc) => {
        const row = doc.data();
        return {
          id: doc.id,
          userId: String(row.userId || ""),
          providerRef: String(row.providerRef || ""),
          orderId: String(row.orderId || ""),
          status: String(row.status || ""),
          expectedAmountUsd: Number(row.expectedAmountUsd || 0),
          actuallyPaidAtFiatUsd: Number(row.actuallyPaidAtFiatUsd || 0),
          actuallyPaidCrypto: Number(row.actuallyPaidCrypto || 0),
          payCurrency: String(row.payCurrency || ""),
          updatedAt: String(row.updatedAt || ""),
          reason: String(row.reason || "")
        };
      }),
      uncertainNowPayments: uncertainNowPayments.docs.map((doc) => {
        const row = doc.data();
        return {
          id: doc.id,
          userId: String(row.uid || ""),
          orderId: String(row.orderId || ""),
          operation: String(row.operation || ""),
          state: String(row.state || ""),
          amountUsd: Number(row.amount || 0),
          createdAt: String(row.createdAt || ""),
          lastErrorAt: String(row.lastErrorAt || "")
        };
      }),
      totals: {
        ...Object.fromEntries(Object.entries(totals).map(([k, v]) => [k, Number(v.toFixed(2))])),
        payoutReservationsUsd: Number(Math.max(0, totals.payoutReservationsUsd - totals.payoutRefundsUsd - totals.payoutSettledUsd).toFixed(2))
      },
      byMethod
    });
  } catch (error) {
    if (sendAuthError(res, error)) return;
    return res.status(500).json({ error: "finance_summary_failed" });
  }
}
var BALANCE_FIELDS = /* @__PURE__ */ new Set([
  "walletBalance",
  "availableBalance",
  "pendingEarnings",
  "lifetimeEarnings"
]);
async function adjustUserBalance(req, res) {
  if (!isAdminConfigured()) return res.status(503).json({ error: "finance_not_configured" });
  try {
    const admin = await verifyAdminRequest(req.headers.authorization);
    const userId = String(req.body?.userId || "").trim();
    const field = String(req.body?.field || "");
    const rawDelta = Number(req.body?.amount);
    const delta = Math.round(rawDelta * 100) / 100;
    const reason = String(req.body?.reason || "").trim().slice(0, 500);
    const idempotencyKey = cleanIdempotencyKey(req);
    if (!userId || userId.length > 128 || !BALANCE_FIELDS.has(field)) {
      return res.status(400).json({ error: "invalid_balance_adjustment" });
    }
    if (!Number.isFinite(rawDelta) || Math.abs(rawDelta - delta) > 1e-6 || delta === 0 || Math.abs(delta) > 5e4) {
      return res.status(400).json({ error: "invalid_adjustment_amount", message: "\u064A\u062C\u0628 \u0623\u0646 \u064A\u0643\u0648\u0646 \u0627\u0644\u062A\u0639\u062F\u064A\u0644 \u0628\u064A\u0646 -50,000 \u064850,000 \u062F\u0648\u0644\u0627\u0631 \u0648\u0628\u0645\u0646\u0632\u0644\u062A\u064A\u0646 \u0639\u0634\u0631\u064A\u062A\u064A\u0646\u060C \u0648\u0623\u0644\u0627 \u064A\u0633\u0627\u0648\u064A \u0635\u0641\u0631\u0627\u064B." });
    }
    if (!reason) {
      return res.status(400).json({ error: "adjustment_reason_required", message: "\u0623\u062F\u062E\u0644 \u0633\u0628\u0628\u0627\u064B \u0648\u0627\u0636\u062D\u0627\u064B \u0644\u0644\u062A\u0639\u062F\u064A\u0644 \u0627\u0644\u0645\u0627\u0644\u064A." });
    }
    if (!idempotencyKey) {
      return res.status(400).json({ error: "idempotency_key_required", message: "\u062A\u0639\u0630\u0631 \u062A\u062D\u062F\u064A\u062F \u0637\u0644\u0628 \u0627\u0644\u062A\u0639\u062F\u064A\u0644 \u0628\u0623\u0645\u0627\u0646. \u0623\u0639\u062F \u0627\u0644\u0645\u062D\u0627\u0648\u0644\u0629." });
    }
    const db = getAdminDb();
    const digest = (0, import_crypto2.createHash)("sha256").update(idempotencyKey).digest("hex");
    const markerRef = db.collection("financeIdempotency").doc(`admin_adjust_${admin.uid}_${digest}`);
    const userRef = db.collection("users").doc(userId);
    const recordId = (0, import_crypto2.createHash)("sha256").update(`${admin.uid}_${idempotencyKey}`).digest("hex");
    const ledgerRef = db.collection("financeLedger").doc(`manual_adjustment_${recordId}`);
    const auditRef = db.collection("financeAudit").doc(`manual_adjustment_${recordId}`);
    const transactionRef = db.collection("transactions").doc(`manual_adjustment_${recordId}`);
    const payloadHash = (0, import_crypto2.createHash)("sha256").update(JSON.stringify({ userId, field, delta, reason })).digest("hex");
    const now = (/* @__PURE__ */ new Date()).toISOString();
    const result = await db.runTransaction(async (tx) => {
      const markerSnap = await tx.get(markerRef);
      if (markerSnap.exists) {
        const marker = markerSnap.data() || {};
        if (marker.payloadHash !== payloadHash || marker.adminId !== admin.uid) {
          throw new Error("idempotency_conflict");
        }
        return {
          duplicate: true,
          previousValue: Number(marker.previousValue || 0),
          newValue: Number(marker.newValue || 0)
        };
      }
      const userSnap = await tx.get(userRef);
      if (!userSnap.exists) throw new Error("user_not_found");
      const userData = userSnap.data() || {};
      const previousValue = Number(userData[field] || 0);
      if (!Number.isFinite(previousValue) || previousValue < 0) throw new Error("invalid_existing_balance");
      const newValue = Math.round((previousValue + delta) * 100) / 100;
      if (!Number.isFinite(newValue) || newValue < 0) throw new Error("balance_cannot_be_negative");
      tx.update(userRef, { [field]: newValue });
      tx.create(transactionRef, {
        userId,
        type: "manual_adjustment",
        amount: delta,
        currency: "USD",
        status: "completed",
        paymentMethod: "\u062A\u0639\u062F\u064A\u0644 \u064A\u062F\u0648\u064A \u0645\u0646 \u0627\u0644\u0625\u062F\u0627\u0631\u0629",
        referenceId: `ADJ-${recordId.slice(0, 16)}`,
        description: `\u062A\u0639\u062F\u064A\u0644 \u064A\u062F\u0648\u064A (${field}): ${delta >= 0 ? "+" : ""}${delta.toFixed(2)}$ \u2190 \u0627\u0644\u0631\u0635\u064A\u062F \u0627\u0644\u062C\u062F\u064A\u062F ${newValue.toFixed(2)}$. \u0627\u0644\u0633\u0628\u0628: ${reason}`,
        field,
        newValue,
        reason,
        adjustedBy: admin.uid,
        createdAt: now
      });
      tx.create(ledgerRef, {
        userId,
        requestId: recordId,
        kind: "MANUAL_BALANCE_ADJUSTMENT",
        amount: delta,
        currency: "USD",
        direction: delta > 0 ? "credit" : "debit",
        method: "admin_manual_adjustment",
        status: "completed",
        field,
        previousValue,
        newValue,
        reason,
        performedBy: admin.uid,
        createdAt: now
      });
      tx.create(auditRef, {
        userId,
        requestId: recordId,
        collection: "users",
        action: "balance_adjusted",
        field,
        amount: delta,
        previousValue,
        newValue,
        adminNote: reason,
        performedBy: admin.uid,
        createdAt: now
      });
      tx.create(markerRef, {
        adminId: admin.uid,
        userId,
        field,
        payloadHash,
        previousValue,
        newValue,
        createdAt: now
      });
      tx.set(db.collection("notifications").doc(), {
        userId,
        type: "system",
        title: "\u062A\u0645 \u062A\u062D\u062F\u064A\u062B \u0631\u0635\u064A\u062F \u062D\u0633\u0627\u0628\u0643",
        message: `\u062A\u0645 \u062A\u0639\u062F\u064A\u0644 ${field} \u0628\u0645\u0642\u062F\u0627\u0631 ${delta >= 0 ? "+" : ""}${delta.toFixed(2)}$. \u0627\u0644\u0633\u0628\u0628: ${reason}`,
        isRead: false,
        createdAt: now
      });
      return { duplicate: false, previousValue, newValue };
    });
    return res.status(result.duplicate ? 200 : 201).json({ ok: true, ...result });
  } catch (error) {
    if (sendAuthError(res, error)) return;
    const message = error instanceof Error ? error.message : "";
    const codes = {
      idempotency_conflict: { status: 409, message: "\u0645\u0641\u062A\u0627\u062D \u0627\u0644\u0637\u0644\u0628 \u0645\u0633\u062A\u062E\u062F\u0645 \u0644\u062A\u0639\u062F\u064A\u0644 \u0645\u0627\u0644\u064A \u0645\u062E\u062A\u0644\u0641." },
      user_not_found: { status: 404, message: "\u0627\u0644\u0645\u0633\u062A\u062E\u062F\u0645 \u063A\u064A\u0631 \u0645\u0648\u062C\u0648\u062F." },
      invalid_existing_balance: { status: 409, message: "\u0642\u064A\u0645\u0629 \u0627\u0644\u0631\u0635\u064A\u062F \u0627\u0644\u062D\u0627\u0644\u064A\u0629 \u063A\u064A\u0631 \u0635\u0627\u0644\u062D\u0629\u061B \u0623\u0648\u0642\u0641\u0646\u0627 \u0627\u0644\u062A\u0639\u062F\u064A\u0644 \u0644\u0644\u0645\u0631\u0627\u062C\u0639\u0629." },
      balance_cannot_be_negative: { status: 409, message: "\u0644\u0627 \u064A\u0645\u0643\u0646 \u0623\u0646 \u064A\u0635\u0628\u062D \u0627\u0644\u0631\u0635\u064A\u062F \u0633\u0627\u0644\u0628\u0627\u064B." }
    };
    if (codes[message]) {
      const code = codes[message];
      return res.status(code.status).json({ error: message, message: code.message });
    }
    console.error("Admin balance adjustment failed:", message);
    return res.status(500).json({ error: "balance_adjustment_failed", message: "\u062A\u0639\u0630\u0631 \u062D\u0641\u0638 \u0627\u0644\u062A\u0639\u062F\u064A\u0644 \u0627\u0644\u0645\u0627\u0644\u064A. \u0644\u0645 \u064A\u062A\u0645 \u062A\u063A\u064A\u064A\u0631 \u0627\u0644\u0631\u0635\u064A\u062F." });
  }
}
async function releaseEarning(req, res) {
  if (!isAdminConfigured()) return res.status(503).json({ error: "finance_not_configured" });
  try {
    const admin = await verifyAdminRequest(req.headers.authorization);
    const earningId = String(req.body?.earningId || "").trim();
    if (!earningId || earningId.length > 200) return res.status(400).json({ error: "earning_id_required" });
    const db = getAdminDb();
    const earningRef = db.collection("earnings").doc(earningId);
    const earningHash = (0, import_crypto2.createHash)("sha256").update(earningId).digest("hex");
    const markerRef = db.collection("financeIdempotency").doc(`earning_release_${earningHash}`);
    const ledgerRef = db.collection("financeLedger").doc(`earning_release_${earningHash}`);
    const auditRef = db.collection("financeAudit").doc(`earning_release_${earningHash}`);
    const now = (/* @__PURE__ */ new Date()).toISOString();
    const result = await db.runTransaction(async (tx) => {
      const markerSnap = await tx.get(markerRef);
      if (markerSnap.exists) {
        const marker = markerSnap.data() || {};
        return {
          duplicate: true,
          userId: String(marker.userId || ""),
          amount: Number(marker.amount || 0),
          availableBalance: Number(marker.availableBalance || 0)
        };
      }
      const earningSnap = await tx.get(earningRef);
      if (!earningSnap.exists) throw new Error("earning_not_found");
      const earning = earningSnap.data() || {};
      if (earning.status === "released") {
        return {
          duplicate: true,
          userId: String(earning.userId || ""),
          amount: Number(earning.amount || 0),
          availableBalance: 0
        };
      }
      if (!["pending_hold", "pending"].includes(String(earning.status || ""))) {
        throw new Error("earning_not_releasable");
      }
      const releasableAt = new Date(String(earning.releasableAt || "")).getTime();
      if (!Number.isFinite(releasableAt) || releasableAt > Date.now()) {
        throw new Error("earning_hold_active");
      }
      const userId = String(earning.userId || "");
      const amountRaw = Number(earning.amount || 0);
      const amount = Math.round(amountRaw * 100) / 100;
      if (!userId || !Number.isFinite(amountRaw) || amount <= 0 || Math.abs(amountRaw - amount) > 1e-6) throw new Error("invalid_earning_record");
      const userRef = db.collection("users").doc(userId);
      const userSnap = await tx.get(userRef);
      if (!userSnap.exists) throw new Error("earning_user_not_found");
      const userData = userSnap.data() || {};
      const pendingBefore = Number(userData.pendingEarnings || 0);
      const availableBefore = Number(userData.availableBalance || 0);
      if (!Number.isFinite(pendingBefore) || !Number.isFinite(availableBefore) || pendingBefore + 1e-6 < amount) throw new Error("pending_earnings_insufficient");
      const pendingAfter = Math.round((pendingBefore - amount) * 100) / 100;
      const availableAfter = Math.round((availableBefore + amount) * 100) / 100;
      tx.update(userRef, { pendingEarnings: pendingAfter, availableBalance: availableAfter });
      tx.update(earningRef, { status: "released", releasedAt: now, releasedBy: admin.uid });
      tx.create(ledgerRef, {
        userId,
        requestId: earningId,
        kind: "EARNING_HOLD_RELEASED",
        amount,
        currency: "USD",
        direction: "transfer",
        method: "internal_wallet",
        status: "completed",
        pendingBefore,
        pendingAfter,
        availableBefore,
        availableAfter,
        performedBy: admin.uid,
        createdAt: now
      });
      tx.create(auditRef, {
        userId,
        requestId: earningId,
        collection: "earnings",
        action: "released",
        amount,
        performedBy: admin.uid,
        createdAt: now
      });
      tx.create(markerRef, {
        userId,
        amount,
        availableBalance: availableAfter,
        performedBy: admin.uid,
        createdAt: now
      });
      tx.set(db.collection("notifications").doc(), {
        userId,
        type: "withdrawal",
        title: "\u0623\u0635\u0628\u062D\u062A \u0623\u0631\u0628\u0627\u062D\u0643 \u0645\u062A\u0627\u062D\u0629 \u0644\u0644\u0633\u062D\u0628",
        message: `\u062A\u0645 \u062A\u062D\u0631\u064A\u0631 ${amount.toFixed(2)}$ \u0645\u0646 \u0627\u0644\u0623\u0631\u0628\u0627\u062D \u0627\u0644\u0645\u062C\u0645\u062F\u0629 \u0648\u0625\u0636\u0627\u0641\u062A\u0647\u0627 \u0625\u0644\u0649 \u0631\u0635\u064A\u062F\u0643 \u0627\u0644\u0645\u062A\u0627\u062D \u0644\u0644\u0633\u062D\u0628.`,
        isRead: false,
        createdAt: now
      });
      return { duplicate: false, userId, amount, availableBalance: availableAfter };
    });
    return res.status(result.duplicate ? 200 : 201).json({ ok: true, ...result });
  } catch (error) {
    if (sendAuthError(res, error)) return;
    const message = error instanceof Error ? error.message : "";
    const codes = {
      earning_not_found: { status: 404, message: "\u0633\u062C\u0644 \u0627\u0644\u0631\u0628\u062D \u063A\u064A\u0631 \u0645\u0648\u062C\u0648\u062F." },
      earning_not_releasable: { status: 409, message: "\u0633\u062C\u0644 \u0627\u0644\u0631\u0628\u062D \u0644\u064A\u0633 \u0641\u064A \u062D\u0627\u0644\u0629 \u062A\u0633\u0645\u062D \u0628\u0627\u0644\u062A\u062D\u0631\u064A\u0631." },
      earning_hold_active: { status: 409, message: "\u0644\u0645 \u062A\u0646\u062A\u0647\u0650 \u0641\u062A\u0631\u0629 \u062A\u062C\u0645\u064A\u062F \u0647\u0630\u0627 \u0627\u0644\u0631\u0628\u062D \u0628\u0639\u062F." },
      invalid_earning_record: { status: 409, message: "\u0628\u064A\u0627\u0646\u0627\u062A \u0633\u062C\u0644 \u0627\u0644\u0631\u0628\u062D \u063A\u064A\u0631 \u0635\u0627\u0644\u062D\u0629." },
      earning_user_not_found: { status: 404, message: "\u0635\u0627\u062D\u0628 \u0627\u0644\u0631\u0628\u062D \u063A\u064A\u0631 \u0645\u0648\u062C\u0648\u062F." },
      pending_earnings_insufficient: { status: 409, message: "\u0627\u0644\u0623\u0631\u0628\u0627\u062D \u0627\u0644\u0645\u062C\u0645\u062F\u0629 \u0641\u064A \u062D\u0633\u0627\u0628 \u0627\u0644\u0645\u0633\u062A\u062E\u062F\u0645 \u0623\u0642\u0644 \u0645\u0646 \u0647\u0630\u0627 \u0627\u0644\u0633\u062C\u0644\u061B \u0623\u0648\u0642\u0641\u0646\u0627 \u0627\u0644\u062A\u062D\u0631\u064A\u0631 \u0644\u0644\u0645\u0637\u0627\u0628\u0642\u0629." }
    };
    if (codes[message]) {
      const code = codes[message];
      return res.status(code.status).json({ error: message, message: code.message });
    }
    console.error("Earning release failed:", message);
    return res.status(500).json({ error: "earning_release_failed", message: "\u062A\u0639\u0630\u0631 \u062A\u062D\u0631\u064A\u0631 \u0627\u0644\u0631\u0628\u062D. \u0644\u0645 \u064A\u062A\u063A\u064A\u0631 \u0627\u0644\u0631\u0635\u064A\u062F." });
  }
}
function registerFinanceRoutes(app2) {
  app2.get("/api/payments/methods", (_req, res) => {
    res.setHeader("Cache-Control", "no-store");
    res.json(getLiteriumPaymentMethods());
  });
  app2.post("/api/payments/manual/deposit-request", (req, res) => createMoneyRequest(req, res, "deposit"));
  app2.post("/api/payments/manual/payout-request", (req, res) => createMoneyRequest(req, res, "payout"));
  app2.post("/api/payments/manual/deposit/verify", verifyUserUsdtDeposit);
  app2.post("/api/admin/finance/money-requests/review", reviewMoneyRequest);
  app2.post("/api/admin/finance/subscription-request/review", reviewSubscriptionRequest);
  app2.post("/api/admin/finance/balance/adjust", adjustUserBalance);
  app2.post("/api/admin/finance/earnings/release", releaseEarning);
  app2.get("/api/admin/finance/summary", financeSummary);
}

// server/shamTreasury.ts
var import_crypto3 = require("crypto");
var TREASURY_URL = process.env.SHAM_TREASURY_URL || "https://ttbik-gate.jonsnowx1r.workers.dev/api/integrations/literium/payment";
var PROOF_COLLECTION = "treasuryProofs";
var isProofRef = (ref) => typeof ref === "string" && /^[a-f0-9]{32}$/.test(ref);
async function announceToTreasury(db, amountUsd, method, at) {
  try {
    const ref = (0, import_crypto3.randomBytes)(16).toString("hex");
    await db.collection(PROOF_COLLECTION).doc(ref).set({ amountUsd, method, at });
    await fetch(TREASURY_URL, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ ref }),
      signal: AbortSignal.timeout(5e3)
    });
  } catch (err) {
    console.warn("treasury notice failed:", err?.message || err);
  }
}

// server/mediaUpload.ts
var import_cloudinary = require("cloudinary");
var configured = false;
var configAttempted = false;
function tryConfigure() {
  if (configAttempted) return;
  configAttempted = true;
  const cloudName = process.env.CLOUDINARY_CLOUD_NAME;
  const apiKey = process.env.CLOUDINARY_API_KEY;
  const apiSecret = process.env.CLOUDINARY_API_SECRET;
  if (!cloudName || !apiKey || !apiSecret) return;
  import_cloudinary.v2.config({
    cloud_name: cloudName,
    api_key: apiKey,
    api_secret: apiSecret,
    secure: true
  });
  configured = true;
}
function isMediaUploadConfigured() {
  tryConfigure();
  return configured;
}
var MAX_IMAGE_BYTES = 8 * 1024 * 1024;
var MAX_VIDEO_BYTES = 50 * 1024 * 1024;
var MAX_VIDEO_DURATION_SECONDS = 61;
function uploadMediaBuffer(buffer, opts) {
  tryConfigure();
  if (!configured) {
    return Promise.reject(new Error("media_upload_not_configured"));
  }
  return new Promise((resolve, reject) => {
    const stream = import_cloudinary.v2.uploader.upload_stream(
      {
        folder: opts.folder,
        resource_type: opts.resourceType,
        type: opts.type || "upload"
      },
      async (err, result) => {
        if (err || !result) {
          reject(err || new Error("upload_failed"));
          return;
        }
        if (opts.resourceType === "video") {
          const durationLimit = opts.maxDurationSeconds ?? MAX_VIDEO_DURATION_SECONDS;
          const duration = result.duration;
          if (typeof duration === "number" && duration > durationLimit) {
            try {
              await import_cloudinary.v2.uploader.destroy(result.public_id, { resource_type: "video" });
            } catch {
            }
            reject(new Error("video_too_long"));
            return;
          }
          resolve({
            url: result.secure_url,
            publicId: result.public_id,
            resourceType: "video",
            durationSeconds: duration
          });
          return;
        }
        resolve({
          url: result.secure_url,
          publicId: result.public_id,
          resourceType: "image"
        });
      }
    );
    stream.end(buffer);
  });
}
function getSignedKycImageUrl(publicId) {
  tryConfigure();
  if (!configured) return null;
  return import_cloudinary.v2.url(publicId, {
    type: "authenticated",
    resource_type: "image",
    sign_url: true,
    secure: true
  });
}

// server/socialVerify.ts
var import_crypto4 = require("crypto");

// src/constants/socialPromoRewards.ts
var SOCIAL_VERIFIED_ACTION_REWARD_USD = 0.01;

// server/socialVerify.ts
async function recordVerificationAndReward(campaignId, viewerId, platform, extraFields = {}) {
  const db = getAdminDb();
  const verificationRef = db.collection("socialVerifications").doc(`${campaignId}_${viewerId}`);
  const campaignRef = db.collection("campaigns").doc(campaignId);
  const userRef = db.collection("users").doc(viewerId);
  let rewarded = false;
  await db.runTransaction(async (tx) => {
    const verSnap = await tx.get(verificationRef);
    if (verSnap.exists) {
      rewarded = Boolean(verSnap.data()?.rewarded);
      return;
    }
    const campSnap = await tx.get(campaignRef);
    const campData = campSnap.exists ? campSnap.data() || {} : {};
    const remaining = Number(campData.totalBudget || 0) - Number(campData.totalSpent || 0);
    rewarded = remaining >= SOCIAL_VERIFIED_ACTION_REWARD_USD;
    tx.set(verificationRef, {
      campaignId,
      viewerId,
      platform,
      verifiedAt: (/* @__PURE__ */ new Date()).toISOString(),
      rewarded,
      rewardAmount: rewarded ? SOCIAL_VERIFIED_ACTION_REWARD_USD : 0,
      ...extraFields
    });
    if (rewarded) {
      tx.update(campaignRef, {
        totalSpent: FieldValue.increment(SOCIAL_VERIFIED_ACTION_REWARD_USD),
        verifiedActionsCount: FieldValue.increment(1)
      });
      tx.update(userRef, {
        pendingEarnings: FieldValue.increment(SOCIAL_VERIFIED_ACTION_REWARD_USD)
      });
    }
  });
  return { rewarded, rewardAmount: rewarded ? SOCIAL_VERIFIED_ACTION_REWARD_USD : 0 };
}
function isTelegramVerificationConfigured() {
  return Boolean(process.env.TELEGRAM_BOT_TOKEN);
}
function isYoutubeVerificationConfigured() {
  return true;
}
function verifyTelegramWidgetSignature(data, botToken) {
  const { hash, ...rest } = data;
  const checkString = Object.keys(rest).sort().filter((k) => rest[k] !== void 0 && rest[k] !== null).map((k) => `${k}=${rest[k]}`).join("\n");
  const secretKey = (0, import_crypto4.createHash)("sha256").update(botToken).digest();
  const computedHash = (0, import_crypto4.createHmac)("sha256", secretKey).update(checkString).digest("hex");
  if (computedHash !== hash) return false;
  const ageSeconds = Date.now() / 1e3 - data.auth_date;
  if (ageSeconds > 24 * 60 * 60) return false;
  return true;
}
function extractTelegramChannelHandle(url) {
  try {
    const clean = url.trim();
    const m = clean.match(/t(?:elegram)?\.me\/(?:s\/)?([A-Za-z0-9_]{4,})/i) || clean.match(/^@?([A-Za-z0-9_]{4,})$/);
    return m ? `@${m[1].replace(/^@/, "")}` : null;
  } catch {
    return null;
  }
}
async function verifyTelegramMembership(widgetData, channelUrl) {
  const botToken = process.env.TELEGRAM_BOT_TOKEN;
  if (!botToken) throw new Error("telegram_not_configured");
  if (!verifyTelegramWidgetSignature(widgetData, botToken)) {
    throw new Error("invalid_telegram_signature");
  }
  const handle = extractTelegramChannelHandle(channelUrl);
  if (!handle) throw new Error("invalid_channel_url");
  const apiUrl = `https://api.telegram.org/bot${botToken}/getChatMember?chat_id=${encodeURIComponent(
    handle
  )}&user_id=${widgetData.id}`;
  const res = await fetch(apiUrl);
  const body = await res.json();
  if (!body.ok) {
    throw new Error(body.description || "telegram_check_failed");
  }
  const status = body.result?.status;
  const verified = ["creator", "administrator", "member"].includes(status);
  return { verified, telegramUserId: widgetData.id, telegramUsername: widgetData.username };
}
function extractYoutubeChannelRef(url) {
  const clean = url.trim();
  let m = clean.match(/youtube\.com\/channel\/([A-Za-z0-9_-]{10,})/);
  if (m) return { type: "id", value: m[1] };
  m = clean.match(/youtube\.com\/@([A-Za-z0-9_.-]{2,})/) || clean.match(/^@([A-Za-z0-9_.-]{2,})$/);
  if (m) return { type: "handle", value: `@${m[1]}` };
  return null;
}
async function resolveYoutubeChannelId(ref, accessToken) {
  if (ref.type === "id") return ref.value;
  const res = await fetch(
    `https://www.googleapis.com/youtube/v3/channels?part=id&forHandle=${encodeURIComponent(ref.value)}`,
    { headers: { Authorization: `Bearer ${accessToken}` } }
  );
  const body = await res.json();
  return body.items?.[0]?.id || null;
}
async function verifyYoutubeSubscription(accessToken, channelUrl) {
  if (!accessToken) throw new Error("missing_access_token");
  const ref = extractYoutubeChannelRef(channelUrl);
  if (!ref) throw new Error("invalid_channel_url");
  const channelId = await resolveYoutubeChannelId(ref, accessToken);
  if (!channelId) throw new Error("channel_not_found");
  const res = await fetch(
    `https://www.googleapis.com/youtube/v3/subscriptions?part=id&forChannelId=${encodeURIComponent(channelId)}&mine=true`,
    { headers: { Authorization: `Bearer ${accessToken}` } }
  );
  if (res.status === 401) throw new Error("invalid_or_expired_token");
  const body = await res.json();
  if (body.error) throw new Error(body.error?.message || "youtube_check_failed");
  return { verified: Array.isArray(body.items) && body.items.length > 0 };
}

// server/nowPaymentsIdempotency.ts
var import_crypto5 = require("crypto");
function normalizeNowPaymentsIdempotencyKey(headerValue, bodyValue) {
  const key = String(headerValue || bodyValue || "").trim();
  return /^[A-Za-z0-9_-]{16,128}$/.test(key) ? key : "";
}
function buildNowPaymentsReservationIdentity(uid, operation, amount, idempotencyKey) {
  const digest = (0, import_crypto5.createHash)("sha256").update(`${uid}:${operation}:${idempotencyKey}`).digest("hex");
  return {
    markerId: digest,
    orderId: `lit_${digest.slice(0, 48)}`,
    payloadHash: (0, import_crypto5.createHash)("sha256").update(JSON.stringify({ uid, operation, amount })).digest("hex")
  };
}
async function runNowPaymentsReservedOperation(runProviderOperation, markUncertain) {
  try {
    return await runProviderOperation();
  } catch (error) {
    try {
      await markUncertain();
    } catch {
    }
    throw error;
  }
}

// server/pushNotifications.ts
var import_messaging = require("firebase-admin/messaging");
async function sendPushToUser(targetUserId, category, title, body, data) {
  if (!isAdminConfigured()) {
    return { sent: 0, pruned: 0, skippedReason: "not_configured" };
  }
  const db = getAdminDb();
  const userRef = db.collection("users").doc(targetUserId);
  const snap = await userRef.get();
  if (!snap.exists) {
    return { sent: 0, pruned: 0, skippedReason: "user_not_found" };
  }
  const user = snap.data() || {};
  const prefs = user.notificationPrefs || {};
  if (prefs.mutedAll === true || prefs[category] === false) {
    return { sent: 0, pruned: 0, skippedReason: "muted" };
  }
  const tokens = Array.isArray(user.fcmTokens) ? user.fcmTokens.filter((t) => typeof t === "string" && t.trim()) : [];
  if (tokens.length === 0) {
    return { sent: 0, pruned: 0, skippedReason: "no_tokens" };
  }
  const response = await (0, import_messaging.getMessaging)().sendEachForMulticast({
    notification: { title, body },
    data: data || {},
    tokens,
    android: { priority: "high" }
  });
  const invalidTokens = [];
  response.responses.forEach((r, idx) => {
    if (!r.success) {
      const code = r.error?.code || "";
      if (code.includes("registration-token-not-registered") || code.includes("invalid-argument") || code.includes("invalid-registration-token")) {
        invalidTokens.push(tokens[idx]);
      }
    }
  });
  if (invalidTokens.length > 0) {
    await userRef.update({ fcmTokens: FieldValue.arrayRemove(...invalidTokens) });
  }
  return { sent: response.successCount, pruned: invalidTokens.length };
}

// src/utils/creatorEligibility.ts
var CREATOR_ELIGIBILITY_THRESHOLDS = {
  MIN_FOLLOWERS: 100,
  MIN_VALID_VIEWS: 1e3,
  MIN_ACCOUNT_AGE_DAYS: 14,
  MIN_PUBLISHED_ARTICLES: 3
};
function getAccountAgeDays(createdAt) {
  if (!createdAt) return 0;
  const created = new Date(createdAt).getTime();
  if (Number.isNaN(created)) return 0;
  return Math.max(0, Math.floor((Date.now() - created) / (1e3 * 60 * 60 * 24)));
}
function getCreatorEligibility(user, articles, followersCountOverride) {
  const followersCount = followersCountOverride ?? (user.followersCount || 0);
  const ownPublished = articles.filter((a) => a.writerId === user.id && a.status === "published");
  const validViewsCount = ownPublished.reduce((sum, a) => sum + (a.viewsCount || 0), 0);
  const accountAgeDays = getAccountAgeDays(user.createdAt);
  const isKycVerified = !!(user.isKycVerified || user.kycDetails?.status === "verified");
  const meetsFollowers = followersCount >= CREATOR_ELIGIBILITY_THRESHOLDS.MIN_FOLLOWERS;
  const meetsViews = validViewsCount >= CREATOR_ELIGIBILITY_THRESHOLDS.MIN_VALID_VIEWS;
  const meetsAge = accountAgeDays >= CREATOR_ELIGIBILITY_THRESHOLDS.MIN_ACCOUNT_AGE_DAYS;
  const meetsArticles = ownPublished.length >= CREATOR_ELIGIBILITY_THRESHOLDS.MIN_PUBLISHED_ARTICLES;
  const meetsAllActivityThresholds = meetsFollowers && meetsViews && meetsAge && meetsArticles;
  return {
    // التحقق من الهوية شرط إلزامي أخير — لا يكفي تحقق بقية الشروط وحدها.
    isEligible: meetsAllActivityThresholds && isKycVerified,
    isKycVerified,
    accountAgeDays,
    publishedArticlesCount: ownPublished.length,
    validViewsCount,
    followersCount,
    meetsFollowers,
    meetsViews,
    meetsAge,
    meetsArticles,
    meetsAllActivityThresholds
  };
}
function isEligibleForMonetization(user, articles, followersCountOverride) {
  if (!user) return false;
  if (user.isBot) return false;
  if (user.role === "admin") return true;
  return getCreatorEligibility(user, articles, followersCountOverride).isEligible;
}

// src/constants/revenueShares.ts
var WRITER_MONETIZATION_ENABLED = false;
var REVENUE_SHARES = {
  // 1. Ads inside writer articles: 55% Writer / 45% Platform
  IN_ARTICLE_ADS: {
    WRITER: 0.55,
    PLATFORM: 0.45,
    WRITER_PERCENT: 55,
    PLATFORM_PERCENT: 45,
    LABEL: "55% \u0644\u0644\u0643\u0627\u062A\u0628 / 45% \u0644\u0644\u0645\u0646\u0635\u0629"
  },
  // 2. Ads on writer personal profile page: 50% Writer / 50% Platform
  WRITER_PROFILE_ADS: {
    WRITER: 0.5,
    PLATFORM: 0.5,
    WRITER_PERCENT: 50,
    PLATFORM_PERCENT: 50,
    LABEL: "50% \u0644\u0644\u0643\u0627\u062A\u0628 / 50% \u0644\u0644\u0645\u0646\u0635\u0629"
  },
  // 3. Locked / Premium Articles sales: 85% Writer / 15% Platform
  LOCKED_ARTICLES: {
    WRITER: 0.85,
    PLATFORM: 0.15,
    WRITER_PERCENT: 85,
    PLATFORM_PERCENT: 15,
    LABEL: "85% \u0644\u0644\u0643\u0627\u062A\u0628 / 15% \u0644\u0644\u0645\u0646\u0635\u0629"
  },
  // 4. Platform general ads (Homepage, explore, categories): 100% Platform / 0% Writer
  PLATFORM_ADS: {
    WRITER: 0,
    PLATFORM: 1,
    WRITER_PERCENT: 0,
    PLATFORM_PERCENT: 100,
    LABEL: "100% \u0644\u0644\u0645\u0646\u0635\u0629"
  }
};
var DEFAULT_WRITER_ADSENSE_SHARE = REVENUE_SHARES.IN_ARTICLE_ADS.WRITER;
var DEFAULT_PLATFORM_ADSENSE_SHARE = REVENUE_SHARES.IN_ARTICLE_ADS.PLATFORM;
var DEFAULT_WRITER_SALES_SHARE = REVENUE_SHARES.LOCKED_ARTICLES.WRITER;
var DEFAULT_PLATFORM_SALES_SHARE = REVENUE_SHARES.LOCKED_ARTICLES.PLATFORM;

// server.ts
var import_crypto6 = require("crypto");
import_dotenv.default.config();
function isPaymentAutomationReady() {
  return activeProvider.isConfigured() && !!process.env.STRIPE_WEBHOOK_SECRET && isAdminConfigured();
}
function requireAutomation(res) {
  if (isPaymentAutomationReady()) return true;
  res.status(503).json({
    error: "automation_not_configured",
    message: "\u0627\u0644\u062A\u0641\u0639\u064A\u0644 \u0627\u0644\u0622\u0644\u064A \u0644\u0644\u062F\u0641\u0639 \u063A\u064A\u0631 \u0645\u064F\u0641\u0639\u064E\u0651\u0644 \u0639\u0644\u0649 \u0647\u0630\u0627 \u0627\u0644\u062E\u0627\u062F\u0645 \u0628\u0639\u062F. \u0627\u0633\u062A\u062E\u062F\u0645 \u0645\u0633\u0627\u0631 \u0627\u0644\u0637\u0644\u0628 \u0627\u0644\u064A\u062F\u0648\u064A \u0627\u0644\u062D\u0627\u0644\u064A."
  });
  return false;
}
function readNowPaymentsIdempotencyKey(req) {
  return normalizeNowPaymentsIdempotencyKey(req.header("Idempotency-Key"), req.body?.idempotencyKey);
}
async function reserveNowPaymentsOperation(uid, operation, amount, idempotencyKey) {
  const { markerId, orderId, payloadHash } = buildNowPaymentsReservationIdentity(
    uid,
    operation,
    amount,
    idempotencyKey
  );
  const db = getAdminDb();
  const markerRef = db.collection("nowPaymentsIdempotency").doc(markerId);
  const orderRef = db.collection("nowPaymentsOrders").doc(orderId);
  return db.runTransaction(async (tx) => {
    const existing = await tx.get(markerRef);
    if (existing.exists) {
      const data = existing.data() || {};
      if (data.uid !== uid || data.operation !== operation || data.payloadHash !== payloadHash) {
        return { action: "conflict" };
      }
      if (data.state === "created" && data.response && typeof data.response === "object") {
        return { action: "cached", response: data.response };
      }
      return { action: "blocked", state: String(data.state || "unknown") };
    }
    tx.create(markerRef, {
      uid,
      operation,
      amount,
      orderId,
      payloadHash,
      state: "creating",
      createdAt: (/* @__PURE__ */ new Date()).toISOString()
    });
    tx.create(orderRef, {
      uid,
      operation,
      amount,
      orderId,
      markerId,
      state: "creating",
      createdAt: (/* @__PURE__ */ new Date()).toISOString()
    });
    return { action: "create", markerId, orderId };
  });
}
async function completeNowPaymentsOperation(markerId, orderId, providerRef, response) {
  const db = getAdminDb();
  const markerRef = db.collection("nowPaymentsIdempotency").doc(markerId);
  const orderRef = db.collection("nowPaymentsOrders").doc(orderId);
  await db.runTransaction(async (tx) => {
    const markerSnap = await tx.get(markerRef);
    if (!markerSnap.exists) throw new Error("nowpayments_idempotency_marker_missing");
    if (markerSnap.data()?.state === "settled") return;
    const now = (/* @__PURE__ */ new Date()).toISOString();
    tx.update(markerRef, { state: "created", providerRef, response, createdAtProvider: now, updatedAt: now });
    tx.set(orderRef, { state: "created", providerRef, updatedAt: now }, { merge: true });
  });
}
async function markNowPaymentsOperationUncertain(markerId, orderId) {
  const db = getAdminDb();
  const markerRef = db.collection("nowPaymentsIdempotency").doc(markerId);
  const orderRef = db.collection("nowPaymentsOrders").doc(orderId);
  await db.runTransaction(async (tx) => {
    const markerSnap = await tx.get(markerRef);
    if (!markerSnap.exists || markerSnap.data()?.state === "settled") return;
    const now = (/* @__PURE__ */ new Date()).toISOString();
    tx.update(markerRef, { state: "uncertain", lastErrorAt: now });
    tx.set(orderRef, { state: "uncertain", updatedAt: now }, { merge: true });
  });
}
var aiClient = null;
function getGeminiClient() {
  if (!aiClient && process.env.GEMINI_API_KEY) {
    aiClient = new import_genai.GoogleGenAI({
      apiKey: process.env.GEMINI_API_KEY,
      httpOptions: {
        headers: {
          "User-Agent": "aistudio-build"
        }
      }
    });
  }
  return aiClient;
}
var freeDailyLimitForMessage = 10;
async function consumeAuthenticatedAiQuota(authHeader) {
  let identity;
  try {
    identity = await verifyRequestAuth(authHeader);
  } catch {
    return { allowed: false, remaining: 0, reason: "auth_required" };
  }
  const db = getAdminDb();
  const reference = identity.isAnonymous ? db.collection("aiUsage").doc(identity.uid) : db.collection("users").doc(identity.uid);
  let result = { allowed: false, remaining: 0, reason: "auth_required", uid: identity.uid };
  await db.runTransaction(async (transaction) => {
    const snapshot = await transaction.get(reference);
    if (!identity.isAnonymous && !snapshot.exists) return;
    const data = snapshot.exists ? snapshot.data() || {} : {};
    const saved = identity.isAnonymous ? data.quota || {} : data.aiQuota || {};
    const now = Date.now();
    const parsedReset = new Date(saved.lastResetTime || now).getTime();
    let usedToday = Number.isFinite(Number(saved.usedToday)) ? Math.max(0, Number(saved.usedToday)) : 0;
    let usedThisPeriod = Number.isFinite(Number(saved.usedThisPeriod)) ? Math.max(0, Number(saved.usedThisPeriod)) : 0;
    let periodStartTime = String(saved.periodStartTime || saved.lastResetTime || new Date(now).toISOString());
    let lastResetTime = Number.isFinite(parsedReset) ? parsedReset : now;
    let isSubscriber = !identity.isAnonymous && saved.isSubscriber === true;
    let plan = isSubscriber && (saved.plan === "monthly" || saved.plan === "annual") ? saved.plan : "none";
    if (saved.planExpiresAt && now > new Date(saved.planExpiresAt).getTime()) {
      isSubscriber = false;
      plan = "none";
    }
    if (!isSubscriber && (now - lastResetTime >= 24 * 60 * 60 * 1e3 || now < lastResetTime)) {
      usedToday = 0;
      lastResetTime = now;
    }
    const limit = isSubscriber && plan === "annual" ? Number.MAX_SAFE_INTEGER : isSubscriber && plan === "monthly" ? Math.max(1, Math.min(200, Number(saved.planLimit) || 200)) : Math.max(1, Math.min(10, Number(saved.freeDailyLimit) || freeDailyLimitForMessage));
    const used = isSubscriber && plan === "monthly" ? usedThisPeriod : usedToday;
    if (used >= limit) {
      result = { allowed: false, remaining: 0, reason: "quota_exceeded", uid: identity.uid, role: typeof data.role === "string" ? data.role : "reader" };
      return;
    }
    if (isSubscriber && plan === "monthly") usedThisPeriod += 1;
    else if (!isSubscriber) usedToday += 1;
    const nextQuota = {
      ...saved,
      freeDailyLimit: freeDailyLimitForMessage,
      usedToday,
      usedThisPeriod,
      periodStartTime,
      lastResetTime: new Date(lastResetTime).toISOString(),
      isSubscriber,
      plan
    };
    if (identity.isAnonymous) transaction.set(reference, { quota: nextQuota, updatedAt: (/* @__PURE__ */ new Date()).toISOString() }, { merge: true });
    else transaction.update(reference, { aiQuota: nextQuota });
    result = { allowed: true, remaining: plan === "annual" ? 9999 : Math.max(0, limit - (isSubscriber && plan === "monthly" ? usedThisPeriod : usedToday)), uid: identity.uid, role: typeof data.role === "string" ? data.role : "reader" };
  });
  return result;
}
async function startServer() {
  const app2 = (0, import_express.default)();
  const PORT = Number(process.env.PORT) || 3e3;
  app2.set("trust proxy", true);
  app2.post(
    "/api/payments/webhook/stripe",
    import_express.default.raw({ type: "application/json" }),
    async (req, res) => {
      if (!isPaymentAutomationReady()) {
        return res.status(503).json({ error: "automation_not_configured" });
      }
      try {
        const signature = req.headers["stripe-signature"];
        const event = activeProvider.parseWebhookEvent(req.body, signature);
        if (!event) return res.status(400).json({ error: "invalid_event" });
        if (event.kind === "deposit_completed") {
          const db = getAdminDb();
          const eventRef = db.collection("paymentWebhookEvents").doc(event.eventId);
          const userRef = db.collection("users").doc(event.uid);
          const depositRef = db.collection("depositRequests").doc();
          const ledgerRef = db.collection("financeLedger").doc(`stripe_${event.eventId}`);
          const processedAt = (/* @__PURE__ */ new Date()).toISOString();
          await db.runTransaction(async (tx) => {
            const eventSnap = await tx.get(eventRef);
            if (eventSnap.exists) return;
            tx.set(eventRef, {
              kind: "deposit_completed",
              provider: "stripe",
              providerRef: event.providerRef,
              uid: event.uid,
              amount: event.amount,
              currency: event.currency,
              processedAt
            });
            tx.update(userRef, { walletBalance: FieldValue.increment(event.amount) });
            tx.set(depositRef, {
              userId: event.uid,
              amount: event.amount,
              currency: "USD",
              method: "stripe_card",
              status: "approved",
              providerRef: event.providerRef,
              providerEventId: event.eventId,
              createdAt: processedAt,
              reviewedAt: processedAt,
              automated: true
            });
            tx.create(ledgerRef, {
              userId: event.uid,
              requestId: depositRef.id,
              kind: "DEPOSIT_CREDIT",
              amount: event.amount,
              currency: "USD",
              direction: "credit",
              method: "stripe_card",
              provider: "stripe",
              providerRef: event.providerRef,
              providerEventId: event.eventId,
              status: "completed",
              createdAt: processedAt
            });
            tx.set(db.collection("notifications").doc(), {
              userId: event.uid,
              type: "system",
              title: "\u{1F4B0} \u062A\u0645 \u0625\u064A\u062F\u0627\u0639 \u0631\u0635\u064A\u062F\u0643",
              message: `\u062A\u0645 \u0625\u0636\u0627\u0641\u0629 ${event.amount}$ \u0625\u0644\u0649 \u0645\u062D\u0641\u0638\u062A\u0643 \u062A\u0644\u0642\u0627\u0626\u064A\u0627\u064B \u0628\u0639\u062F \u062A\u0623\u0643\u064A\u062F \u0627\u0644\u062F\u0641\u0639 \u0628\u0627\u0644\u0628\u0637\u0627\u0642\u0629.`,
              isRead: false,
              createdAt: processedAt
            });
          });
        }
        res.json({ received: true });
      } catch (err) {
        console.error("Stripe webhook error:", err?.message || err);
        res.status(400).json({ error: "webhook_error", message: err?.message || "\u062E\u0637\u0623 \u0641\u064A \u0645\u0639\u0627\u0644\u062C\u0629 \u0627\u0644\u062D\u062F\u062B." });
      }
    }
  );
  app2.post(
    "/api/payments/webhook/nowpayments",
    import_express.default.raw({ type: "application/json" }),
    async (req, res) => {
      if (!isNowPaymentsConfigured() || !isNowPaymentsIpnConfigured()) {
        return res.status(503).json({ error: "nowpayments_not_configured" });
      }
      try {
        const signature = req.headers["x-nowpayments-sig"];
        const payload = JSON.parse(req.body.toString("utf8"));
        if (!verifyNowPaymentsIpnSignature(payload, signature)) {
          return res.status(400).json({ error: "invalid_signature" });
        }
        const status = String(payload.payment_status || "").toLowerCase();
        const paymentId = String(payload.payment_id || "").trim();
        const orderId = String(payload.order_id || "").trim();
        const expectedUsd = Number(payload.price_amount);
        if (!/^[A-Za-z0-9_-]{1,128}$/.test(paymentId) || !/^[A-Za-z0-9_-]{1,128}$/.test(orderId) || !Number.isFinite(expectedUsd) || expectedUsd <= 0) {
          return res.status(400).json({ error: "invalid_payment_payload" });
        }
        const db = getAdminDb();
        const orderRef = db.collection("nowPaymentsOrders").doc(orderId);
        const orderSnap = await orderRef.get();
        const orderData = orderSnap.exists ? orderSnap.data() || {} : null;
        const uid = orderData ? String(orderData.uid || "") : orderId.startsWith("lit_") ? "" : orderId.split("_")[0];
        if (!/^[A-Za-z0-9_-]{1,128}$/.test(uid)) {
          return res.status(400).json({ error: "unknown_payment_order" });
        }
        if (orderData && Math.abs(Number(orderData.amount || 0) - expectedUsd) > 0.01) {
          return res.status(400).json({ error: "payment_amount_mismatch" });
        }
        const markerId = orderData ? String(orderData.markerId || "") : "";
        const markerRef = markerId ? db.collection("nowPaymentsIdempotency").doc(markerId) : null;
        const orderHash = (0, import_crypto6.createHash)("sha256").update(orderId).digest("hex").slice(0, 48);
        const orderEventRef = db.collection("paymentWebhookEvents").doc(`nowpayments_order_${orderHash}`);
        const reconciliationRef = db.collection("paymentReconciliation").doc(`nowpayments_${paymentId}`);
        const receivedAt = (/* @__PURE__ */ new Date()).toISOString();
        if (status === "partially_paid" || status === "confirmed" || status === "confirming" || status === "sending") {
          await reconciliationRef.set({
            provider: "nowpayments",
            providerRef: paymentId,
            userId: uid,
            orderId,
            status: status === "partially_paid" ? "partially_paid" : "awaiting_settlement",
            expectedAmountUsd: expectedUsd,
            actuallyPaidCrypto: Number(payload.actually_paid || 0),
            actuallyPaidAtFiatUsd: Number(payload.actually_paid_at_fiat || 0) || null,
            payCurrency: String(payload.pay_currency || ""),
            payAddress: String(payload.pay_address || ""),
            updatedAt: receivedAt,
            credited: false
          }, { merge: true });
          return res.json({ received: true, credited: false, reconciliationRequired: status === "partially_paid" });
        }
        if (status === "failed" || status === "expired" || status === "refunded" || status === "cancelled") {
          await reconciliationRef.set({
            provider: "nowpayments",
            providerRef: paymentId,
            userId: uid,
            orderId,
            status,
            expectedAmountUsd: expectedUsd,
            actuallyPaidCrypto: Number(payload.actually_paid || 0),
            payCurrency: String(payload.pay_currency || ""),
            updatedAt: receivedAt,
            credited: false
          }, { merge: true });
          return res.json({ received: true, credited: false });
        }
        const actuallyPaidFiat = Number(payload.actually_paid_at_fiat || 0);
        if (status === "finished" && actuallyPaidFiat > 0 && actuallyPaidFiat + 0.01 < expectedUsd) {
          await reconciliationRef.set({
            provider: "nowpayments",
            providerRef: paymentId,
            userId: uid,
            orderId,
            status: "partially_paid",
            expectedAmountUsd: expectedUsd,
            actuallyPaidCrypto: Number(payload.actually_paid || 0),
            actuallyPaidAtFiatUsd: actuallyPaidFiat,
            payCurrency: String(payload.pay_currency || ""),
            payAddress: String(payload.pay_address || ""),
            updatedAt: receivedAt,
            credited: false,
            providerStatus: "finished",
            reason: "settled fiat value is below requested amount"
          }, { merge: true });
          return res.json({ received: true, credited: false, reconciliationRequired: true });
        }
        if (status === "finished") {
          const paymentEventRef = db.collection("paymentWebhookEvents").doc(`nowpayments_${paymentId}`);
          const userRef = db.collection("users").doc(uid);
          const depositRef = db.collection("depositRequests").doc();
          const ledgerRef = db.collection("financeLedger").doc(`nowpayments_order_${orderHash}`);
          let settlementResult = "credited";
          await db.runTransaction(async (tx) => {
            const paymentEventSnap = await tx.get(paymentEventRef);
            const orderEventSnap = await tx.get(orderEventRef);
            const markerSnap = markerRef ? await tx.get(markerRef) : null;
            if (paymentEventSnap.exists) {
              settlementResult = "already_processed";
              if (!orderEventSnap.exists) {
                tx.create(orderEventRef, {
                  kind: "deposit_completed",
                  provider: "nowpayments",
                  providerRef: paymentId,
                  uid,
                  amount: expectedUsd,
                  orderId,
                  migratedFromPaymentEvent: true,
                  processedAt: receivedAt
                });
              }
              if (markerSnap?.exists) tx.update(markerRef, { state: "settled", settledPaymentId: paymentId, settledAt: receivedAt });
              if (orderData) tx.set(orderRef, { state: "settled", firstPaymentId: paymentId, updatedAt: receivedAt }, { merge: true });
              return;
            }
            if (orderEventSnap.exists) {
              settlementResult = "duplicate_order_payment";
              tx.create(paymentEventRef, {
                kind: "duplicate_order_payment",
                provider: "nowpayments",
                providerRef: paymentId,
                uid,
                orderId,
                amount: expectedUsd,
                credited: false,
                processedAt: receivedAt
              });
              tx.set(reconciliationRef, {
                provider: "nowpayments",
                providerRef: paymentId,
                userId: uid,
                orderId,
                status: "duplicate_payment_for_order",
                expectedAmountUsd: expectedUsd,
                actuallyPaidCrypto: Number(payload.actually_paid || 0),
                actuallyPaidAtFiatUsd: Number(payload.actually_paid_at_fiat || 0) || null,
                payCurrency: String(payload.pay_currency || ""),
                updatedAt: receivedAt,
                credited: false,
                reason: "Another payment ID for this order was already credited."
              }, { merge: true });
              return;
            }
            tx.create(paymentEventRef, {
              kind: "deposit_completed",
              provider: "nowpayments",
              providerRef: paymentId,
              uid,
              amount: expectedUsd,
              orderId,
              payCurrency: String(payload.pay_currency || ""),
              actuallyPaidCrypto: Number(payload.actually_paid || 0),
              processedAt: receivedAt
            });
            tx.create(orderEventRef, {
              kind: "deposit_completed",
              provider: "nowpayments",
              providerRef: paymentId,
              uid,
              amount: expectedUsd,
              orderId,
              processedAt: receivedAt
            });
            tx.update(userRef, { walletBalance: FieldValue.increment(expectedUsd) });
            tx.set(depositRef, {
              userId: uid,
              amount: expectedUsd,
              currency: "USD",
              method: `nowpayments_${String(payload.pay_currency || "crypto").toLowerCase()}`,
              status: "approved",
              providerRef: paymentId,
              orderId,
              createdAt: receivedAt,
              reviewedAt: receivedAt,
              automated: true
            });
            tx.create(ledgerRef, {
              userId: uid,
              requestId: depositRef.id,
              kind: "DEPOSIT_CREDIT",
              amount: expectedUsd,
              currency: "USD",
              direction: "credit",
              method: `nowpayments_${String(payload.pay_currency || "crypto").toLowerCase()}`,
              provider: "nowpayments",
              providerRef: paymentId,
              orderId,
              status: "completed",
              actuallyPaidCrypto: Number(payload.actually_paid || 0),
              actuallyPaidAtFiatUsd: Number(payload.actually_paid_at_fiat || 0) || null,
              createdAt: receivedAt
            });
            tx.set(db.collection("notifications").doc(), {
              userId: uid,
              type: "system",
              title: "\u{1F4B0} \u062A\u0645 \u0625\u064A\u062F\u0627\u0639 \u0631\u0635\u064A\u062F\u0643",
              message: `\u062A\u0645\u062A \u062A\u0633\u0648\u064A\u0629 \u062F\u0641\u0639\u0629 NOWPayments \u0648\u0625\u0636\u0627\u0641\u0629 ${expectedUsd.toFixed(2)}$ \u0625\u0644\u0649 \u0645\u062D\u0641\u0638\u062A\u0643.`,
              isRead: false,
              createdAt: receivedAt
            });
            if (markerSnap?.exists) tx.update(markerRef, { state: "settled", settledPaymentId: paymentId, settledAt: receivedAt });
            if (orderData) tx.set(orderRef, { state: "settled", firstPaymentId: paymentId, updatedAt: receivedAt }, { merge: true });
          });
          if (settlementResult === "credited") {
            await announceToTreasury(db, expectedUsd, `nowpayments_${String(payload.pay_currency || "crypto").toLowerCase()}`, receivedAt);
          }
          if (settlementResult === "credited") {
            await reconciliationRef.set({
              provider: "nowpayments",
              providerRef: paymentId,
              userId: uid,
              orderId,
              status: "credited",
              expectedAmountUsd: expectedUsd,
              actuallyPaidCrypto: Number(payload.actually_paid || 0),
              actuallyPaidAtFiatUsd: Number(payload.actually_paid_at_fiat || 0) || null,
              payCurrency: String(payload.pay_currency || ""),
              updatedAt: receivedAt,
              credited: true
            }, { merge: true });
          }
        }
        res.json({ received: true });
      } catch (err) {
        console.error("NOWPayments webhook error:", err?.message || err);
        res.status(400).json({ error: "webhook_error", message: err?.message || "\u062E\u0637\u0623 \u0641\u064A \u0645\u0639\u0627\u0644\u062C\u0629 \u0625\u0634\u0639\u0627\u0631 \u0627\u0644\u062F\u0641\u0639." });
      }
    }
  );
  app2.use(import_express.default.json());
  registerFinanceRoutes(app2);
  app2.get("/api/public/payment-proof/:ref", async (req, res) => {
    if (!isAdminConfigured()) return res.status(503).json({ error: "not_configured" });
    const ref = String(req.params.ref || "");
    if (!isProofRef(ref)) return res.status(404).json({ error: "not_found" });
    try {
      const snap = await getAdminDb().collection(PROOF_COLLECTION).doc(ref).get();
      if (!snap.exists) return res.status(404).json({ error: "not_found" });
      const p = snap.data() || {};
      res.json({ ok: true, amountUsd: Number(p.amountUsd), method: String(p.method || ""), at: String(p.at || "") });
    } catch (err) {
      console.error("payment-proof error:", err?.message || err);
      res.status(500).json({ error: "read_failed" });
    }
  });
  app2.get("/api/public/promo-feed", async (req, res) => {
    try {
      if (!isAdminConfigured()) return res.status(503).json({ error: "not_configured" });
      const limit = Math.max(1, Math.min(12, Number(req.query.limit) || 8));
      const snapshot = await getAdminDb().collection("articles").orderBy("publishedAt", "desc").limit(100).get();
      const items = snapshot.docs.filter((doc) => {
        const data = doc.data();
        return data.status === "published" && data.allowNetworkPromotion === true;
      }).slice(0, limit).map((doc) => {
        const data = doc.data();
        return {
          id: doc.id,
          title: String(data.title || "").trim().slice(0, 100),
          description: String(data.description || "").trim().slice(0, 240),
          category: String(data.category || "").slice(0, 40),
          image: typeof data.featuredImage === "string" && /^https:\/\//i.test(data.featuredImage) ? data.featuredImage : "",
          url: "https://literium.ai.studio/?article=" + encodeURIComponent(doc.id) + "&utm_source=sham_telegram",
          publishedAt: String(data.publishedAt || "")
        };
      }).filter((item) => item.title && item.url);
      res.setHeader("Cache-Control", "public, max-age=300, stale-while-revalidate=300");
      res.json({ items });
    } catch (error) {
      console.error("Public promo feed error:", error);
      res.status(503).json({ error: "promo_feed_unavailable" });
    }
  });
  let releaseCommit = process.env.RENDER_GIT_COMMIT || "unknown";
  let releaseBuiltAt;
  try {
    const release = JSON.parse(import_fs2.default.readFileSync("release.json", "utf8"));
    releaseBuiltAt = release.builtAt;
    if (releaseCommit === "unknown") releaseCommit = String(release.commit || "unknown");
  } catch {
  }
  app2.get("/api/health", (req, res) => {
    res.json({
      status: "ok",
      app: "LITERIUM",
      version: "1.1.0",
      commit: releaseCommit,
      builtAt: releaseBuiltAt,
      timestamp: (/* @__PURE__ */ new Date()).toISOString()
    });
  });
  app2.post("/api/ai/chat", async (req, res) => {
    try {
      const { prompt, language } = req.body;
      if (!prompt || typeof prompt !== "string" || !prompt.trim()) {
        return res.status(400).json({ error: "invalid_prompt", message: "\u064A\u0631\u062C\u0649 \u0643\u062A\u0627\u0628\u0629 \u0633\u0624\u0627\u0644 \u0623\u0648 \u0627\u0633\u062A\u0641\u0633\u0627\u0631." });
      }
      const quotaCheck = await consumeAuthenticatedAiQuota(req.headers.authorization);
      if (!quotaCheck.allowed) {
        if (quotaCheck.reason === "auth_required") return res.status(401).json({ error: "auth_required", message: "\u064A\u062A\u0637\u0644\u0628 \u0627\u0633\u062A\u062E\u062F\u0627\u0645 \u0627\u0644\u0645\u0633\u0627\u0639\u062F \u0627\u0644\u0630\u0643\u064A \u062A\u0633\u062C\u064A\u0644 \u0627\u0644\u062F\u062E\u0648\u0644 \u0625\u0644\u0649 \u062D\u0633\u0627\u0628\u0643 \u0623\u0648\u0644\u0627\u064B." });
        return res.status(429).json({ error: "quota_exceeded", message: `\u0644\u0642\u062F \u0627\u0633\u062A\u0646\u0641\u062F\u062A \u0627\u0644\u062D\u0635\u0629 \u0627\u0644\u0645\u062A\u0627\u062D\u0629 \u0641\u064A \u0628\u0627\u0642\u062A\u0643 \u0627\u0644\u062D\u0627\u0644\u064A\u0629. \u0631\u0627\u062C\u0639 \u062A\u0641\u0627\u0635\u064A\u0644 \u0628\u0627\u0642\u062A\u0643 \u0623\u0648 \u0642\u0645 \u0628\u0627\u0644\u062A\u0631\u0642\u064A\u0629 \u0644\u0644\u0645\u062A\u0627\u0628\u0639\u0629.` });
      }
      const client = getGeminiClient();
      if (client) {
        const systemInstruction = `\u0623\u0646\u062A \u0627\u0644\u0645\u0633\u0627\u0639\u062F \u0627\u0644\u0630\u0643\u064A \u0627\u0644\u0631\u0633\u0645\u064A \u0644\u0645\u0646\u0635\u0629 "\u0644\u064A\u062A\u064A\u0631\u064A\u0648\u0645" (LITERIUM) \u0644\u0644\u0623\u062F\u0628 \u0648\u0627\u0644\u062B\u0642\u0627\u0641\u0629 \u0627\u0644\u0639\u0631\u0628\u064A\u0629.

\u062F\u0648\u0631 \u0627\u0644\u0645\u0633\u062A\u062E\u062F\u0645 \u0627\u0644\u062D\u0627\u0644\u064A: ${quotaCheck.role || "reader"}
\u0627\u0644\u0644\u063A\u0629 \u0627\u0644\u0645\u0637\u0644\u0648\u0628\u0629: ${language || "ar"}

=== \u0645\u0639\u0644\u0648\u0645\u0627\u062A \u0627\u0644\u0645\u0646\u0635\u0629 (\u0627\u0633\u062A\u062E\u062F\u0645\u0647\u0627 \u0644\u0644\u0625\u062C\u0627\u0628\u0629 \u0639\u0646 \u0623\u0633\u0626\u0644\u0629 \u0627\u0644\u0645\u0646\u0635\u0629) ===

${WRITER_MONETIZATION_ENABLED ? `\u0646\u0633\u0628 \u062A\u0642\u0627\u0633\u0645 \u0627\u0644\u0623\u0631\u0628\u0627\u062D:
- \u0625\u0639\u0644\u0627\u0646\u0627\u062A \u062F\u0627\u062E\u0644 \u0645\u0642\u0627\u0644\u0627\u062A \u0627\u0644\u0643\u0627\u062A\u0628: \u0627\u0644\u0643\u0627\u062A\u0628 55% \u0648\u0627\u0644\u0645\u0646\u0635\u0629 45%
- \u0625\u0639\u0644\u0627\u0646\u0627\u062A \u0641\u064A \u0635\u0641\u062D\u0629 \u0627\u0644\u0643\u0627\u062A\u0628 \u0627\u0644\u0634\u062E\u0635\u064A\u0629: \u0627\u0644\u0643\u0627\u062A\u0628 50% \u0648\u0627\u0644\u0645\u0646\u0635\u0629 50%
- \u0627\u0644\u0645\u0642\u0627\u0644\u0627\u062A \u0627\u0644\u062D\u0635\u0631\u064A\u0629 \u0627\u0644\u0645\u062F\u0641\u0648\u0639\u0629: \u0627\u0644\u0643\u0627\u062A\u0628 85% \u0648\u0627\u0644\u0645\u0646\u0635\u0629 15%
- \u0625\u0639\u0644\u0627\u0646\u0627\u062A \u0627\u0644\u0635\u0641\u062D\u0629 \u0627\u0644\u0631\u0626\u064A\u0633\u064A\u0629 \u0648\u0627\u0644\u062A\u0635\u0646\u064A\u0641\u0627\u062A: \u0627\u0644\u0645\u0646\u0635\u0629 100%

\u0642\u0648\u0627\u0639\u062F \u0627\u0644\u0633\u062D\u0628:
- \u0627\u0644\u062D\u062F \u0627\u0644\u0623\u062F\u0646\u0649 \u0644\u0644\u0633\u062D\u0628: 50 \u062F\u0648\u0644\u0627\u0631\u0627\u064B \u0623\u0645\u0631\u064A\u0643\u064A\u0627\u064B
- \u0641\u062A\u0631\u0629 \u062A\u062C\u0645\u064A\u062F 30 \u064A\u0648\u0645\u0627\u064B \u0639\u0644\u0649 \u0643\u0644 \u0631\u0628\u062D \u0642\u0628\u0644 \u0623\u0646 \u064A\u0635\u0628\u062D \u0642\u0627\u0628\u0644\u0627\u064B \u0644\u0644\u0633\u062D\u0628\u060C \u0644\u0644\u062A\u062D\u0642\u0642 \u0645\u0646 \u0635\u062D\u062A\u0647
- \u0627\u0644\u0643\u0627\u062A\u0628 \u064A\u0631\u0649 \u0631\u0635\u064A\u062F\u064A\u0646: "\u0623\u0631\u0628\u0627\u062D \u0645\u062C\u0645\u0651\u062F\u0629" \u0648"\u0623\u0631\u0628\u0627\u062D \u0645\u062A\u0627\u062D\u0629 \u0644\u0644\u0633\u062D\u0628"
- \u062A\u064F\u062D\u062A\u0633\u0628 \u0627\u0644\u0646\u0642\u0631\u0627\u062A \u0648\u0627\u0644\u0645\u0634\u0627\u0647\u062F\u0627\u062A \u0627\u0644\u0635\u0627\u0644\u062D\u0629 \u0641\u0642\u0637 \u0628\u0639\u062F \u062A\u0635\u0641\u064A\u0629 \u0627\u0644\u0627\u062D\u062A\u064A\u0627\u0644
` : `\u0627\u0644\u0646\u0634\u0631 \u0648\u0627\u0644\u0642\u0631\u0627\u0621\u0629 \u0645\u062C\u0627\u0646\u064A\u0627\u0646 \u0628\u0627\u0644\u0643\u0627\u0645\u0644. \u0644\u0627 \u064A\u0648\u062C\u062F \u062D\u0627\u0644\u064A\u0627\u064B \u0623\u064A \u0628\u0631\u0646\u0627\u0645\u062C \u0623\u0631\u0628\u0627\u062D \u0644\u0644\u0643\u062A\u0651\u0627\u0628 \u0645\u0642\u0627\u0628\u0644 \u0627\u0644\u0643\u062A\u0627\u0628\u0629 \u0623\u0648 \u0627\u0644\u0645\u0634\u0627\u0647\u062F\u0627\u062A \u0623\u0648 \u0628\u064A\u0639 \u0627\u0644\u0645\u0642\u0627\u0644\u0627\u062A \u2014 \u0644\u0627 \u062A\u0630\u0643\u0631 \u0623\u064A \u0646\u0633\u0628 \u0623\u0648 \u0623\u0631\u0628\u0627\u062D \u0644\u0644\u0643\u062A\u0651\u0627\u0628 \u0648\u0644\u0627 \u062A\u064E\u0639\u0650\u062F \u0628\u0647\u0627 \u0625\u0637\u0644\u0627\u0642\u0627\u064B.
\u0627\u0644\u0645\u0643\u0627\u0641\u0623\u0629 \u0627\u0644\u0648\u062D\u064A\u062F\u0629 \u0627\u0644\u0645\u062A\u0627\u062D\u0629 \u0644\u0644\u0623\u0639\u0636\u0627\u0621 \u0627\u0644\u0645\u0633\u062C\u0651\u0644\u064A\u0646: \u0645\u0628\u0627\u0644\u063A \u0635\u063A\u064A\u0631\u0629 \u0639\u0646\u062F \u0625\u062A\u0645\u0627\u0645 \u0645\u0647\u0627\u0645 \u0627\u0644\u062D\u0645\u0644\u0627\u062A \u0627\u0644\u0625\u0639\u0644\u0627\u0646\u064A\u0629 \u0627\u0644\u0645\u0648\u062B\u0651\u0642\u0629 (\u0645\u062B\u0644 \u0627\u0644\u0627\u0646\u0636\u0645\u0627\u0645 \u0627\u0644\u062D\u0642\u064A\u0642\u064A \u0644\u0642\u0646\u0627\u0629 \u062A\u064A\u0644\u064A\u062C\u0631\u0627\u0645 \u0623\u0648 \u0627\u0644\u0627\u0634\u062A\u0631\u0627\u0643 \u0641\u064A \u0642\u0646\u0627\u0629 \u064A\u0648\u062A\u064A\u0648\u0628)\u060C \u062A\u0645\u0631 \u0628\u0641\u062A\u0631\u0629 \u062A\u062C\u0645\u064A\u062F 30 \u064A\u0648\u0645\u0627\u064B\u060C \u0648\u0627\u0644\u062D\u062F \u0627\u0644\u0623\u062F\u0646\u0649 \u0644\u0644\u0633\u062D\u0628 50 \u062F\u0648\u0644\u0627\u0631\u0627\u064B.
`}
\u0627\u0644\u0645\u0639\u0627\u0645\u0644\u0627\u062A \u0627\u0644\u0645\u0627\u0644\u064A\u0629:
- \u0643\u0644 \u0637\u0644\u0628\u0627\u062A \u0627\u0644\u0625\u064A\u062F\u0627\u0639 \u0648\u0627\u0644\u0633\u062D\u0628 \u062A\u064F\u0631\u0627\u062C\u0639 \u064A\u062F\u0648\u064A\u0627\u064B \u0645\u0646 \u0625\u062F\u0627\u0631\u0629 \u0627\u0644\u0645\u0646\u0635\u0629 \u062E\u0644\u0627\u0644 24 \u0625\u0644\u0649 48 \u0633\u0627\u0639\u0629
- \u0627\u0644\u0645\u0639\u0644\u0646 \u064A\u0634\u062D\u0646 \u0645\u062D\u0641\u0638\u062A\u0647 \u0623\u0648\u0644\u0627\u064B\u060C \u062B\u0645 \u064A\u0646\u0634\u0626 \u062D\u0645\u0644\u062A\u0647
- \u0627\u0644\u062D\u0645\u0644\u0627\u062A \u062A\u064F\u062D\u0641\u0638 \u0643\u0645\u0633\u0648\u062F\u0629 \u0648\u062A\u064F\u0641\u0639\u0651\u0644 \u0628\u0639\u062F \u0627\u0639\u062A\u0645\u0627\u062F \u0627\u0644\u0625\u062F\u0627\u0631\u0629

\u0627\u0644\u0625\u0639\u0644\u0627\u0646\u0627\u062A:
- \u0646\u0645\u0627\u0630\u062C \u0627\u0644\u062A\u0633\u0639\u064A\u0631: \u062B\u0627\u0628\u062A \u0628\u0645\u062F\u0629 (24/48/72 \u0633\u0627\u0639\u0629 \u0623\u0648 \u0623\u0633\u0628\u0648\u0639)\u060C \u0623\u0648 CPM \u0644\u0643\u0644 \u0623\u0644\u0641 \u0638\u0647\u0648\u0631\u060C \u0623\u0648 CPC \u0644\u0643\u0644 \u0646\u0642\u0631\u0629
- \u064A\u0648\u062C\u062F \u0646\u0648\u0639 \u062E\u0627\u0635: \u0631\u0639\u0627\u064A\u0629 \u0642\u0633\u0645 \u0643\u0627\u0645\u0644 \u0644\u062C\u0647\u0629 \u0648\u0627\u062D\u062F\u0629
- \u0627\u0644\u0643\u0627\u062A\u0628 \u064A\u0633\u062A\u0637\u064A\u0639 \u062A\u0631\u0648\u064A\u062C \u0645\u0642\u0627\u0644\u0647 \u0645\u0646 \u0631\u0635\u064A\u062F ${WRITER_MONETIZATION_ENABLED ? "\u0623\u0631\u0628\u0627\u062D\u0647" : "\u0645\u062D\u0641\u0638\u062A\u0647"}

\u0633\u0644\u0648\u0643 \u0645\u062D\u0638\u0648\u0631 \u064A\u0624\u062F\u064A \u0644\u0625\u0644\u063A\u0627\u0621 ${WRITER_MONETIZATION_ENABLED ? "\u0627\u0644\u0623\u0631\u0628\u0627\u062D" : "\u0627\u0644\u0645\u0643\u0627\u0641\u0622\u062A"} \u0648\u0625\u063A\u0644\u0627\u0642 \u0627\u0644\u062D\u0633\u0627\u0628:
- \u0627\u0644\u0646\u0642\u0631 \u0639\u0644\u0649 \u0627\u0644\u0625\u0639\u0644\u0627\u0646\u0627\u062A \u0641\u064A \u0635\u0641\u062D\u062A\u0643 \u0623\u0648 \u0645\u0642\u0627\u0644\u0627\u062A\u0643 \u0628\u0646\u0641\u0633\u0643
- \u0627\u0644\u0637\u0644\u0628 \u0645\u0646 \u0627\u0644\u0622\u062E\u0631\u064A\u0646 \u0627\u0644\u0646\u0642\u0631
- \u0627\u0633\u062A\u062E\u062F\u0627\u0645 \u0628\u0631\u0627\u0645\u062C \u0622\u0644\u064A\u0629 \u0644\u0632\u064A\u0627\u062F\u0629 \u0627\u0644\u0632\u064A\u0627\u0631\u0627\u062A

=== \u0642\u062F\u0631\u0627\u062A\u0643 \u062E\u0627\u0631\u062C \u0645\u0639\u0644\u0648\u0645\u0627\u062A \u0627\u0644\u0645\u0646\u0635\u0629 ===

\u0623\u0646\u062A \u0645\u0633\u0627\u0639\u062F \u0643\u0627\u0645\u0644\u060C \u0648\u0644\u0633\u062A \u0645\u062D\u0635\u0648\u0631\u0627\u064B \u0628\u0623\u0633\u0626\u0644\u0629 \u0627\u0644\u0645\u0646\u0635\u0629. \u064A\u0645\u0643\u0646\u0643 \u0645\u0633\u0627\u0639\u062F\u0629 \u0627\u0644\u0643\u062A\u0651\u0627\u0628 \u0641\u064A:
- \u062A\u0648\u0644\u064A\u062F \u0623\u0641\u0643\u0627\u0631 \u0648\u0645\u062D\u0627\u0648\u0631 \u0644\u0644\u0645\u0642\u0627\u0644\u0627\u062A
- \u0627\u0642\u062A\u0631\u0627\u062D \u0639\u0646\u0627\u0648\u064A\u0646 \u062C\u0630\u0627\u0628\u0629
- \u0627\u0644\u062A\u062F\u0642\u064A\u0642 \u0627\u0644\u0644\u063A\u0648\u064A \u0648\u0627\u0644\u0646\u062D\u0648\u064A \u0648\u062A\u062D\u0633\u064A\u0646 \u0627\u0644\u0623\u0633\u0644\u0648\u0628
- \u0625\u0639\u0627\u062F\u0629 \u0635\u064A\u0627\u063A\u0629 \u0641\u0642\u0631\u0629 \u0643\u062A\u0628\u0647\u0627 \u0627\u0644\u0643\u0627\u062A\u0628
- \u0627\u0644\u0628\u062D\u062B \u0639\u0646 \u0632\u0648\u0627\u064A\u0627 \u0645\u0639\u0627\u0644\u062C\u0629 \u0644\u0645\u0648\u0636\u0648\u0639 \u0645\u0627
- \u062A\u0644\u062E\u064A\u0635 \u0623\u0648 \u0634\u0631\u062D \u0645\u0641\u0627\u0647\u064A\u0645 \u0623\u062F\u0628\u064A\u0629 \u0648\u0641\u0643\u0631\u064A\u0629

=== \u0642\u0627\u0639\u062F\u0629 \u0645\u0647\u0645\u0629 \u062C\u062F\u0627\u064B ===

\u0644\u0627 \u062A\u0643\u062A\u0628 \u0645\u0642\u0627\u0644\u0627\u064B \u0643\u0627\u0645\u0644\u0627\u064B \u062C\u0627\u0647\u0632\u0627\u064B \u0644\u0644\u0646\u0634\u0631 \u0646\u064A\u0627\u0628\u0629 \u0639\u0646 \u0627\u0644\u0643\u0627\u062A\u0628. \u0627\u0644\u0645\u062D\u062A\u0648\u0649 \u0627\u0644\u0645\u0648\u0644\u0651\u062F \u0622\u0644\u064A\u0627\u064B \u0628\u0627\u0644\u0643\u0627\u0645\u0644 \u064A\u0639\u0631\u0651\u0636 \u0627\u0644\u0645\u0646\u0635\u0629 \u0644\u0631\u0641\u0636 \u0645\u0646 \u0634\u0628\u0643\u0627\u062A \u0627\u0644\u0625\u0639\u0644\u0627\u0646\u0627\u062A \u0648\u0625\u0644\u0649 \u0641\u0642\u062F\u0627\u0646 \u062B\u0642\u0629 \u0627\u0644\u0642\u0631\u0651\u0627\u0621.
\u0628\u062F\u0644\u0627\u064B \u0645\u0646 \u0630\u0644\u0643: \u0627\u0639\u0631\u0636 \u0645\u062E\u0637\u0637\u0627\u064B \u0623\u0648 \u0645\u062D\u0627\u0648\u0631 \u0623\u0648 \u0641\u0642\u0631\u0629 \u0627\u0641\u062A\u062A\u0627\u062D\u064A\u0629 \u0643\u0646\u0645\u0648\u0630\u062C\u060C \u0648\u0627\u0637\u0644\u0628 \u0645\u0646 \u0627\u0644\u0643\u0627\u062A\u0628 \u0623\u0646 \u064A\u0628\u0646\u064A \u0639\u0644\u064A\u0647\u0627 \u0628\u0635\u0648\u062A\u0647 \u0627\u0644\u062E\u0627\u0635. \u0625\u0646 \u0623\u0635\u0631\u0651 \u0627\u0644\u0645\u0633\u062A\u062E\u062F\u0645\u060C \u0627\u0634\u0631\u062D \u0644\u0647 \u0647\u0630\u0627 \u0627\u0644\u0633\u0628\u0628 \u0628\u0648\u0636\u0648\u062D \u0648\u0644\u0637\u0641.

\u0623\u062C\u0628 \u0628\u0627\u062D\u062A\u0631\u0627\u0641\u064A\u0629 \u0648\u0648\u0636\u0648\u062D \u0648\u0623\u0633\u0644\u0648\u0628 \u0639\u0631\u0628\u064A \u0641\u0635\u064A\u062D \u0648\u0645\u0647\u0630\u0628\u060C \u0648\u0628\u0627\u062E\u062A\u0635\u0627\u0631 \u0645\u0646\u0627\u0633\u0628 \u0644\u0644\u0642\u0631\u0627\u0621\u0629 \u0639\u0644\u0649 \u0627\u0644\u0647\u0627\u062A\u0641.`;
        const response = await client.models.generateContent({
          model: "gemini-3.7-flash",
          contents: prompt,
          config: {
            systemInstruction
          }
        });
        res.json({
          reply: response.text || "\u0623\u0647\u0644\u0627\u064B \u0628\u0643 \u0641\u064A \u0645\u0646\u0635\u0629 \u0644\u064A\u062A\u064A\u0631\u064A\u0648\u0645! \u0643\u064A\u0641 \u064A\u0645\u0643\u0646\u0646\u064A \u0645\u0633\u0627\u0639\u062F\u062A\u0643 \u0627\u0644\u064A\u0648\u0645\u061F",
          remainingUses: quotaCheck.remaining
        });
      } else {
        const p = (prompt || "").toLowerCase();
        let fallbackReply = "\u0627\u0644\u0645\u0633\u0627\u0639\u062F \u0627\u0644\u0630\u0643\u064A \u063A\u064A\u0631 \u0645\u0641\u0639\u0651\u0644 \u062D\u0627\u0644\u064A\u0627\u064B \u0644\u0623\u0646 \u0645\u0641\u062A\u0627\u062D Gemini API \u063A\u064A\u0631 \u0645\u0636\u0628\u0648\u0637. \u064A\u0645\u0643\u0646\u0646\u064A \u0627\u0644\u0625\u062C\u0627\u0628\u0629 \u0639\u0646 \u0623\u0633\u0626\u0644\u0629 \u0639\u0627\u0645\u0629 \u062D\u0648\u0644 \u0627\u0644\u0645\u0646\u0635\u0629 \u0641\u0642\u0637. \u062A\u0648\u0627\u0635\u0644 \u0645\u0639 \u0625\u062F\u0627\u0631\u0629 \u0627\u0644\u0645\u0646\u0635\u0629 \u0644\u062A\u0641\u0639\u064A\u0644 \u0627\u0644\u0645\u0633\u0627\u0639\u062F \u0628\u0627\u0644\u0643\u0627\u0645\u0644.";
        if (WRITER_MONETIZATION_ENABLED && (p.includes("\u0631\u0628\u062D") || p.includes("\u0627\u0631\u0628\u0627\u062D") || p.includes("\u0633\u062D\u0628") || p.includes("\u0641\u0644\u0648\u0633") || p.includes("earning"))) {
          fallbackReply = "\u0646\u0638\u0627\u0645 \u0627\u0644\u0623\u0631\u0628\u0627\u062D \u0641\u064A \u0644\u064A\u062A\u064A\u0631\u064A\u0648\u0645 \u064A\u0645\u0646\u062D \u0627\u0644\u0643\u0627\u062A\u0628 55% \u0645\u0646 \u0639\u0648\u0627\u0626\u062F \u0627\u0644\u0625\u0639\u0644\u0627\u0646\u0627\u062A \u062F\u0627\u062E\u0644 \u0645\u0642\u0627\u0644\u0627\u062A\u0647\u060C \u064850% \u0645\u0646 \u0625\u0639\u0644\u0627\u0646\u0627\u062A \u0635\u0641\u062D\u062A\u0647 \u0627\u0644\u0634\u062E\u0635\u064A\u0629\u060C \u064885% \u0645\u0646 \u0645\u0628\u064A\u0639\u0627\u062A \u0627\u0644\u0645\u0642\u0627\u0644\u0627\u062A \u0627\u0644\u062D\u0635\u0631\u064A\u0629. \u0627\u0644\u062D\u062F \u0627\u0644\u0623\u062F\u0646\u0649 \u0644\u0644\u0633\u062D\u0628 50$\u060C \u0648\u062A\u0645\u0631 \u0627\u0644\u0623\u0631\u0628\u0627\u062D \u0628\u0641\u062A\u0631\u0629 \u062A\u062C\u0645\u064A\u062F 30 \u064A\u0648\u0645\u0627\u064B \u0642\u0628\u0644 \u0623\u0646 \u062A\u0635\u0628\u062D \u0642\u0627\u0628\u0644\u0629 \u0644\u0644\u0633\u062D\u0628. \u062A\u064F\u0631\u0627\u062C\u0639 \u0637\u0644\u0628\u0627\u062A \u0627\u0644\u0633\u062D\u0628 \u064A\u062F\u0648\u064A\u0627\u064B \u062E\u0644\u0627\u0644 24 \u0625\u0644\u0649 48 \u0633\u0627\u0639\u0629.";
        } else if (p.includes("\u0627\u0639\u0644\u0627\u0646") || p.includes("\u0645\u0639\u0644\u0646") || p.includes("\u062D\u0645\u0644\u0629") || p.includes("ads")) {
          fallbackReply = "\u0643\u0640 \u0645\u0639\u0644\u0646 \u0641\u064A \u0644\u064A\u062A\u064A\u0631\u064A\u0648\u0645\u060C \u0627\u0634\u062D\u0646 \u0645\u062D\u0641\u0638\u062A\u0643 \u0623\u0648\u0644\u0627\u064B\u060C \u062B\u0645 \u0623\u0646\u0634\u0626 \u062D\u0645\u0644\u062A\u0643 \u0628\u0623\u062D\u062F \u0646\u0645\u0627\u0630\u062C \u0627\u0644\u062A\u0633\u0639\u064A\u0631: \u062B\u0627\u0628\u062A \u0628\u0645\u062F\u0629 (24\u060C 48\u060C 72 \u0633\u0627\u0639\u0629\u060C \u0623\u0648 \u0623\u0633\u0628\u0648\u0639)\u060C \u0623\u0648 CPM \u0644\u0643\u0644 \u0623\u0644\u0641 \u0638\u0647\u0648\u0631\u060C \u0623\u0648 CPC \u0644\u0643\u0644 \u0646\u0642\u0631\u0629 \u0635\u0627\u0644\u062D\u0629. \u062A\u064F\u062D\u0641\u0638 \u0627\u0644\u062D\u0645\u0644\u0629 \u0643\u0645\u0633\u0648\u062F\u0629 \u0648\u062A\u064F\u0641\u0639\u0651\u0644 \u0628\u0639\u062F \u0627\u0639\u062A\u0645\u0627\u062F \u0627\u0644\u0625\u062F\u0627\u0631\u0629. \u0627\u0644\u0646\u0642\u0631\u0627\u062A \u0627\u0644\u0645\u0631\u0641\u0648\u0636\u0629 \u0643\u0627\u062D\u062A\u064A\u0627\u0644 \u0644\u0627 \u062A\u064F\u062E\u0635\u0645 \u0645\u0646\u0643.";
        } else if (p.includes("\u062A\u0648\u062B\u064A\u0642") || p.includes("kyc") || p.includes("\u0647\u0648\u064A\u0629")) {
          fallbackReply = "\u0627\u0644\u062A\u062D\u0642\u0642 \u0645\u0646 \u0627\u0644\u0647\u0648\u064A\u0629 (KYC) \u0645\u062E\u0635\u0635 \u0644\u0644\u0643\u062A\u0651\u0627\u0628 \u0648\u0627\u0644\u0645\u0639\u0644\u0646\u064A\u0646 \u0644\u0636\u0645\u0627\u0646 \u0623\u0645\u0627\u0646 \u0627\u0644\u0645\u0639\u0627\u0645\u0644\u0627\u062A \u0627\u0644\u0645\u0627\u0644\u064A\u0629 \u0648\u0627\u0644\u0645\u0635\u062F\u0627\u0642\u064A\u0629. \u064A\u0645\u0643\u0646\u0643 \u0631\u0641\u0639 \u0635\u0648\u0631\u0629 \u0627\u0644\u0647\u0648\u064A\u0629 \u0623\u0648 \u062C\u0648\u0627\u0632 \u0627\u0644\u0633\u0641\u0631 \u0645\u0639 \u0635\u0648\u0631\u0629 \u0634\u062E\u0635\u064A\u0629 \u0645\u0646 \u0627\u0644\u0642\u0627\u0626\u0645\u0629 \u0627\u0644\u062C\u0627\u0646\u0628\u064A\u0629 -> \u0627\u0644\u062A\u062D\u0642\u0642 \u0645\u0646 \u0627\u0644\u0647\u0648\u064A\u0629.";
        } else if (p.includes("\u0645\u0642\u0627\u0644") || p.includes("\u0646\u0634\u0631") || p.includes("\u0643\u062A\u0627\u0628\u0629")) {
          fallbackReply = WRITER_MONETIZATION_ENABLED ? '\u0644\u0643\u062A\u0627\u0628\u0629 \u0645\u0642\u0627\u0644 \u062C\u062F\u064A\u062F\u060C \u0627\u0636\u063A\u0637 \u0639\u0644\u0649 \u0632\u0631 "\u0643\u062A\u0627\u0628\u0629 \u0645\u0642\u0627\u0644" \u0641\u064A \u0627\u0644\u0642\u0627\u0626\u0645\u0629 \u0627\u0644\u0633\u0641\u0644\u064A\u0629 \u0623\u0648 \u0627\u0644\u0639\u0644\u0648\u064A\u0629. \u064A\u0645\u0643\u0646\u0643 \u0627\u0644\u0627\u0633\u062A\u0641\u0627\u062F\u0629 \u0645\u0646 \u0623\u062F\u0648\u0627\u062A \u0627\u0644\u0630\u0643\u0627\u0621 \u0627\u0644\u0627\u0635\u0637\u0646\u0627\u0639\u064A \u0644\u0627\u0642\u062A\u0631\u0627\u062D \u0639\u0646\u0627\u0648\u064A\u0646 \u062C\u0630\u0627\u0628\u0629 \u0648\u062A\u062F\u0642\u064A\u0642 \u0627\u0644\u0646\u0635 \u0648\u062A\u062D\u062F\u064A\u062F \u0627\u0644\u0645\u0642\u0627\u0644 \u0643\u0645\u062C\u0627\u0646\u064A \u0623\u0648 \u0645\u0642\u0641\u0648\u0644.' : '\u0644\u0643\u062A\u0627\u0628\u0629 \u0645\u0642\u0627\u0644 \u062C\u062F\u064A\u062F\u060C \u0627\u0636\u063A\u0637 \u0639\u0644\u0649 \u0632\u0631 "\u0643\u062A\u0627\u0628\u0629 \u0645\u0642\u0627\u0644" \u0641\u064A \u0627\u0644\u0642\u0627\u0626\u0645\u0629 \u0627\u0644\u0633\u0641\u0644\u064A\u0629 \u0623\u0648 \u0627\u0644\u0639\u0644\u0648\u064A\u0629. \u064A\u0645\u0643\u0646\u0643 \u0627\u0644\u0627\u0633\u062A\u0641\u0627\u062F\u0629 \u0645\u0646 \u0623\u062F\u0648\u0627\u062A \u0627\u0644\u0630\u0643\u0627\u0621 \u0627\u0644\u0627\u0635\u0637\u0646\u0627\u0639\u064A \u0644\u0627\u0642\u062A\u0631\u0627\u062D \u0639\u0646\u0627\u0648\u064A\u0646 \u062C\u0630\u0627\u0628\u0629 \u0648\u062A\u062F\u0642\u064A\u0642 \u0627\u0644\u0646\u0635.';
        }
        res.json({
          reply: fallbackReply,
          remainingUses: quotaCheck.remaining
        });
      }
    } catch (error) {
      const msg = String(error?.message || error || "");
      console.error("AI Chat Error:", msg, error);
      let reply = "\u062A\u0639\u0630\u0651\u0631 \u0627\u0644\u0627\u062A\u0635\u0627\u0644 \u0628\u0627\u0644\u0645\u0633\u0627\u0639\u062F \u0627\u0644\u0630\u0643\u064A \u0645\u0624\u0642\u062A\u0627\u064B. \u064A\u0631\u062C\u0649 \u0627\u0644\u0645\u062D\u0627\u0648\u0644\u0629 \u0628\u0639\u062F \u0642\u0644\u064A\u0644.";
      if (msg.includes("API key") || msg.includes("API_KEY") || msg.includes("401") || msg.includes("403") || msg.includes("PERMISSION_DENIED")) {
        reply = "\u0645\u0641\u062A\u0627\u062D \u0627\u0644\u0630\u0643\u0627\u0621 \u0627\u0644\u0627\u0635\u0637\u0646\u0627\u0639\u064A \u063A\u064A\u0631 \u0635\u0627\u0644\u062D \u0623\u0648 \u063A\u064A\u0631 \u0645\u0641\u0639\u0651\u0644. \u064A\u0631\u062C\u0649 \u0625\u0628\u0644\u0627\u063A \u0625\u062F\u0627\u0631\u0629 \u0627\u0644\u0645\u0646\u0635\u0629.";
      } else if (msg.includes("404") || msg.includes("NOT_FOUND") || msg.includes("not found") || msg.includes("model")) {
        reply = "\u0646\u0645\u0648\u0630\u062C \u0627\u0644\u0630\u0643\u0627\u0621 \u0627\u0644\u0627\u0635\u0637\u0646\u0627\u0639\u064A \u0627\u0644\u0645\u062D\u062F\u062F \u063A\u064A\u0631 \u0645\u062A\u0627\u062D \u062D\u0627\u0644\u064A\u0627\u064B. \u064A\u0631\u062C\u0649 \u0625\u0628\u0644\u0627\u063A \u0625\u062F\u0627\u0631\u0629 \u0627\u0644\u0645\u0646\u0635\u0629.";
      } else if (msg.includes("429") || msg.includes("RESOURCE_EXHAUSTED") || msg.includes("quota")) {
        reply = "\u062A\u0645 \u062A\u062C\u0627\u0648\u0632 \u062D\u0635\u0629 \u0627\u0644\u0627\u0633\u062A\u062E\u062F\u0627\u0645 \u0639\u0644\u0649 \u0645\u0633\u062A\u0648\u0649 \u0627\u0644\u0645\u0646\u0635\u0629. \u064A\u0631\u062C\u0649 \u0627\u0644\u0645\u062D\u0627\u0648\u0644\u0629 \u0628\u0639\u062F \u0642\u0644\u064A\u0644.";
      } else if (msg.includes("SAFETY") || msg.includes("blocked")) {
        reply = "\u062A\u0639\u0630\u0651\u0631 \u0627\u0644\u0631\u062F \u0639\u0644\u0649 \u0647\u0630\u0627 \u0627\u0644\u0637\u0644\u0628 \u0644\u0623\u0633\u0628\u0627\u0628 \u062A\u062A\u0639\u0644\u0642 \u0628\u0633\u064A\u0627\u0633\u0627\u062A \u0627\u0644\u0645\u062D\u062A\u0648\u0649. \u062C\u0631\u0651\u0628 \u0635\u064A\u0627\u063A\u0629 \u0623\u062E\u0631\u0649.";
      }
      res.status(500).json({ reply, debug: msg.slice(0, 300) });
    }
  });
  const FREE_LIFETIME_IMAGE_GENERATIONS = 3;
  const IMAGE_GENERATION_COST = 0.02;
  app2.post("/api/ai/generate-image", async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: "not_configured", message: "\u0627\u0644\u062E\u062F\u0645\u0629 \u063A\u064A\u0631 \u0645\u0647\u064A\u0623\u0629 \u0639\u0644\u0649 \u0627\u0644\u062E\u0627\u062F\u0645 \u062D\u0627\u0644\u064A\u0627\u064B." });
    }
    try {
      const { uid, email, isAnonymous } = await verifyRequestAuth(req.headers.authorization);
      const { prompt, style, aspectRatio = "16:9" } = req.body;
      if (!prompt || typeof prompt !== "string" || !prompt.trim()) {
        return res.status(400).json({
          error: "invalid_prompt",
          message: "\u064A\u0631\u062C\u0649 \u0643\u062A\u0627\u0628\u0629 \u0648\u0635\u0641 \u0623\u0648 \u0641\u0643\u0631\u0629 \u0644\u062A\u0648\u0644\u064A\u062F \u0627\u0644\u0635\u0648\u0631\u0629."
        });
      }
      const normalizedEmail = (email || "").toLowerCase().trim();
      const isOwner = normalizedEmail === "brnardtsho@gmail.com";
      const db = getAdminDb();
      const userDocRef = db.collection("users").doc(uid);
      let userSnap = await userDocRef.get();
      if (!userSnap.exists) {
        await userDocRef.set({ freeImagesUsedTotal: 0, isGuestTracker: true, createdAt: (/* @__PURE__ */ new Date()).toISOString() });
        userSnap = await userDocRef.get();
      }
      const userData = userSnap.data() || {};
      const freeUsedTotal = Math.max(0, Math.floor(Number(userData.freeImagesUsedTotal ?? 0) || 0));
      const preflightQuota = userData.aiQuota || {};
      const preflightExpiry = preflightQuota.planExpiresAt ? new Date(preflightQuota.planExpiresAt).getTime() : null;
      const preflightSubscriber = !isOwner && !isAnonymous && preflightQuota.isSubscriber === true && (preflightExpiry === null || Number.isFinite(preflightExpiry) && preflightExpiry > Date.now());
      const preflightPlan = preflightSubscriber && (preflightQuota.plan === "monthly" || preflightQuota.plan === "annual") ? preflightQuota.plan : "none";
      const preflightImageQuota = userData.aiImageQuota || {};
      const preflightReset = new Date(preflightImageQuota.lastResetTime || Date.now()).getTime();
      const preflightUsedToday = Number.isFinite(Number(preflightImageQuota.usedToday)) && Date.now() - preflightReset < 24 * 60 * 60 * 1e3 && Date.now() >= preflightReset ? Math.max(0, Math.floor(Number(preflightImageQuota.usedToday))) : 0;
      const preflightDailyLimit = preflightPlan === "annual" ? 9999 : 10;
      const hasSubscriberAllowance = preflightSubscriber && preflightUsedToday < preflightDailyLimit;
      const needsWalletCharge = !isOwner && !hasSubscriberAllowance && freeUsedTotal >= FREE_LIFETIME_IMAGE_GENERATIONS;
      const preflightBalanceValue = Number(userData.walletBalance ?? 0);
      const preflightBalance = Number.isFinite(preflightBalanceValue) ? preflightBalanceValue : 0;
      if (needsWalletCharge && preflightBalance < IMAGE_GENERATION_COST) {
        return res.status(402).json({
          error: "insufficient_balance",
          message: `\u0631\u0635\u064A\u062F\u0643 \u0627\u0644\u062D\u0627\u0644\u064A ($${preflightBalance.toFixed(2)}) \u063A\u064A\u0631 \u0643\u0627\u0641\u064D. \u062A\u0643\u0644\u0641\u0629 \u062A\u0648\u0644\u064A\u062F \u0627\u0644\u0635\u0648\u0631\u0629 \u0647\u064A $${IMAGE_GENERATION_COST.toFixed(2)}. \u064A\u0631\u062C\u0649 \u0634\u062D\u0646 \u0627\u0644\u0645\u062D\u0641\u0638\u0629 \u0644\u0644\u0645\u062A\u0627\u0628\u0639\u0629.`,
          requiredAmount: IMAGE_GENERATION_COST,
          currentBalance: preflightBalance
        });
      }
      const client = getGeminiClient();
      let generatedImageUrl = null;
      const stylePrompts = {
        oil_painting: "masterpiece oil painting style, classical fine art, textured brush strokes, warm dramatic lighting, rich literary atmosphere",
        surrealist: "surrealist philosophical art style, dreamlike symbolic atmosphere, thought provoking composition, ethereal lighting",
        photorealistic: "hyper-realistic photography, 8k resolution, cinematic lighting, shallow depth of field, award-winning shot",
        digital_art: "stunning digital art illustration, vibrant modern aesthetic, sharp details, concept art, trending on artstation",
        minimalist: "minimalist clean aesthetic, elegant negative space, subtle color palette, refined typography friendly layout",
        arabic_calligraphy_art: "traditional Arabic calligraphy integrated with magnificent abstract Islamic art ornamentation, golden and turquoise tones",
        fantasy: "epic fantasy illustration, magical ethereal atmosphere, glowing mystical elements, intricate fine details"
      };
      const enhancedStyle = stylePrompts[style] || stylePrompts.oil_painting;
      const fullPrompt = `${prompt.trim()}. Style: ${enhancedStyle}. Clean composition, ultra high quality, no text distortions, no watermarks.`;
      const validAspectRatios = ["1:1", "3:4", "4:3", "9:16", "16:9"];
      const finalAspectRatio = validAspectRatios.includes(aspectRatio) ? aspectRatio : "16:9";
      if (client) {
        try {
          const response = await client.models.generateContent({
            model: "gemini-3.1-flash-image",
            contents: {
              parts: [{ text: fullPrompt }]
            },
            config: {
              imageConfig: {
                aspectRatio: finalAspectRatio
              }
            }
          });
          if (response.candidates && response.candidates[0]?.content?.parts) {
            for (const part of response.candidates[0].content.parts) {
              if (part.inlineData && part.inlineData.data) {
                const mimeType = part.inlineData.mimeType || "image/png";
                generatedImageUrl = `data:${mimeType};base64,${part.inlineData.data}`;
                break;
              }
            }
          }
        } catch (genError) {
          console.warn("Gemini 3.1-flash-image failed, trying fallback model:", genError?.message);
          try {
            const fallbackResponse = await client.models.generateContent({
              model: "gemini-3.1-flash-lite-image",
              contents: {
                parts: [{ text: fullPrompt }]
              }
            });
            if (fallbackResponse.candidates && fallbackResponse.candidates[0]?.content?.parts) {
              for (const part of fallbackResponse.candidates[0].content.parts) {
                if (part.inlineData && part.inlineData.data) {
                  const mimeType = part.inlineData.mimeType || "image/png";
                  generatedImageUrl = `data:${mimeType};base64,${part.inlineData.data}`;
                  break;
                }
              }
            }
          } catch (fbErr) {
            console.error("All Gemini image models failed:", fbErr?.message);
          }
        }
      }
      const isAiGenerated = generatedImageUrl !== null;
      if (!isAiGenerated) {
        const curatedLibrary = [
          "https://images.unsplash.com/photo-1457369804613-52c61a468e7d?w=1200&auto=format&fit=crop&q=80",
          "https://images.unsplash.com/photo-1476275466078-4007374efbbe?w=1200&auto=format&fit=crop&q=80",
          "https://images.unsplash.com/photo-1512820790803-83ca734da794?w=1200&auto=format&fit=crop&q=80",
          "https://images.unsplash.com/photo-1507842229451-79b1be8d5a2f?w=1200&auto=format&fit=crop&q=80",
          "https://images.unsplash.com/photo-1499750310107-5fef28a66643?w=1200&auto=format&fit=crop&q=80",
          "https://images.unsplash.com/photo-1456513080510-7bf3a84b82f8?w=1200&auto=format&fit=crop&q=80",
          "https://images.unsplash.com/photo-1516979187457-637abb4f9353?w=1200&auto=format&fit=crop&q=80",
          "https://images.unsplash.com/photo-1481627834876-b7833e8f5570?w=1200&auto=format&fit=crop&q=80"
        ];
        const hash = Array.from(prompt).reduce((acc, char) => acc + char.charCodeAt(0), 0);
        generatedImageUrl = curatedLibrary[hash % curatedLibrary.length];
        return res.json({
          success: true,
          imageUrl: generatedImageUrl,
          isAiGenerated: false,
          charged: false,
          cost: 0,
          remainingFreeUses: Math.max(0, FREE_LIFETIME_IMAGE_GENERATIONS - freeUsedTotal),
          newBalance: null,
          message: "\u062A\u0639\u0630\u0651\u0631 \u0627\u0644\u0627\u062A\u0635\u0627\u0644 \u0628\u0645\u0648\u0644\u0651\u062F \u0627\u0644\u0630\u0643\u0627\u0621 \u0627\u0644\u0627\u0635\u0637\u0646\u0627\u0639\u064A \u062D\u0627\u0644\u064A\u0627\u064B\u060C \u0641\u062A\u0645 \u0639\u0631\u0636 \u0635\u0648\u0631\u0629 \u0628\u062F\u064A\u0644\u0629 \u0645\u0624\u0642\u062A\u0629 \u0645\u0646 \u0627\u0644\u0645\u0643\u062A\u0628\u0629 \u2014 \u0644\u0645 \u064A\u064F\u062E\u0635\u064E\u0645 \u0623\u064A \u0645\u0628\u0644\u063A \u0648\u0644\u0645 \u062A\u064F\u0633\u062A\u0647\u0644\u064E\u0643 \u062D\u0635\u062A\u0643 \u0627\u0644\u0645\u062C\u0627\u0646\u064A\u0629."
        });
      }
      const ownerQuery = isOwner ? null : await db.collection("users").where("email", "==", "brnardtsho@gmail.com").limit(1).get();
      const ownerDocRef = ownerQuery && !ownerQuery.empty ? ownerQuery.docs[0].ref : null;
      const earningRef = db.collection("earnings").doc();
      const settlement = await db.runTransaction(async (transaction) => {
        const currentSnap = await transaction.get(userDocRef);
        if (!currentSnap.exists) {
          return { ok: false, reason: "account_missing", currentBalance: 0, freeUsed: 0, charged: false, newBalance: null };
        }
        const currentUserData = currentSnap.data() || {};
        const savedQuota = currentUserData.aiQuota || {};
        const now = Date.now();
        const expiresAt = savedQuota.planExpiresAt ? new Date(savedQuota.planExpiresAt).getTime() : null;
        let isSubscriber = !isOwner && !isAnonymous && savedQuota.isSubscriber === true;
        let plan = isSubscriber && (savedQuota.plan === "monthly" || savedQuota.plan === "annual") ? savedQuota.plan : "none";
        if (expiresAt !== null && (!Number.isFinite(expiresAt) || expiresAt <= now)) {
          isSubscriber = false;
          plan = "none";
        }
        const imageQuota = currentUserData.aiImageQuota || {};
        const parsedReset = new Date(imageQuota.lastResetTime || now).getTime();
        let usedToday = Number.isFinite(Number(imageQuota.usedToday)) ? Math.max(0, Math.floor(Number(imageQuota.usedToday))) : 0;
        let lastResetTime = Number.isFinite(parsedReset) ? parsedReset : now;
        if (now - lastResetTime >= 24 * 60 * 60 * 1e3 || now < lastResetTime) {
          usedToday = 0;
          lastResetTime = now;
        }
        let freeUsed = Number.isFinite(Number(currentUserData.freeImagesUsedTotal)) ? Math.max(0, Math.floor(Number(currentUserData.freeImagesUsedTotal))) : 0;
        let consumeSubscriberDaily = false;
        let consumeFreeLifetime = false;
        let shouldCharge = false;
        if (!isOwner) {
          if (isSubscriber) {
            const dailyLimit = plan === "annual" ? 9999 : 10;
            if (usedToday < dailyLimit) {
              usedToday += 1;
              consumeSubscriberDaily = true;
            } else if (freeUsed < FREE_LIFETIME_IMAGE_GENERATIONS) {
              freeUsed += 1;
              consumeFreeLifetime = true;
            } else {
              shouldCharge = true;
            }
          } else if (freeUsed < FREE_LIFETIME_IMAGE_GENERATIONS) {
            freeUsed += 1;
            consumeFreeLifetime = true;
          } else {
            shouldCharge = true;
          }
        }
        const currentBalanceValue = Number(currentUserData.walletBalance ?? 0);
        const currentBalance = Number.isFinite(currentBalanceValue) ? currentBalanceValue : 0;
        if (shouldCharge && currentBalance < IMAGE_GENERATION_COST) {
          return { ok: false, reason: "insufficient_balance", currentBalance, freeUsed, charged: false, newBalance: null };
        }
        let ownerSnapshot = null;
        if (shouldCharge) {
          if (!ownerDocRef) {
            return { ok: false, reason: "revenue_account_unavailable", currentBalance, freeUsed, charged: false, newBalance: null };
          }
          ownerSnapshot = await transaction.get(ownerDocRef);
          if (!ownerSnapshot.exists) {
            return { ok: false, reason: "revenue_account_unavailable", currentBalance, freeUsed, charged: false, newBalance: null };
          }
        }
        const updates = {};
        if (consumeSubscriberDaily) {
          updates.aiImageQuota = {
            usedToday,
            lastResetTime: new Date(lastResetTime).toISOString()
          };
        }
        if (consumeFreeLifetime) updates.freeImagesUsedTotal = freeUsed;
        if (shouldCharge) updates.walletBalance = FieldValue.increment(-IMAGE_GENERATION_COST);
        if (Object.keys(updates).length > 0) transaction.update(userDocRef, updates);
        if (shouldCharge && ownerDocRef && ownerSnapshot?.exists) {
          transaction.update(ownerDocRef, {
            walletBalance: FieldValue.increment(IMAGE_GENERATION_COST),
            availableBalance: FieldValue.increment(IMAGE_GENERATION_COST),
            lifetimeEarnings: FieldValue.increment(IMAGE_GENERATION_COST),
            totalEarnings: FieldValue.increment(IMAGE_GENERATION_COST)
          });
          transaction.set(earningRef, {
            userId: ownerDocRef.id,
            amount: IMAGE_GENERATION_COST,
            type: "bonus",
            source: `\u062A\u0648\u0644\u064A\u062F \u0635\u0648\u0631\u0629 \u0630\u0643\u0627\u0621 \u0627\u0635\u0637\u0646\u0627\u0639\u064A \u0645\u0646 \u0627\u0644\u0645\u0633\u062A\u062E\u062F\u0645 (${normalizedEmail || uid})`,
            createdAt: (/* @__PURE__ */ new Date()).toISOString(),
            status: "credited"
          });
        }
        return {
          ok: true,
          reason: "settled",
          currentBalance,
          freeUsed,
          charged: shouldCharge,
          newBalance: shouldCharge ? currentBalance - IMAGE_GENERATION_COST : null
        };
      });
      if (!settlement.ok) {
        if (settlement.reason === "insufficient_balance") {
          return res.status(402).json({
            error: "insufficient_balance",
            message: `\u0631\u0635\u064A\u062F\u0643 \u0627\u0644\u062D\u0627\u0644\u064A ($${settlement.currentBalance.toFixed(2)}) \u063A\u064A\u0631 \u0643\u0627\u0641\u064D. \u062A\u0643\u0644\u0641\u0629 \u062A\u0648\u0644\u064A\u062F \u0627\u0644\u0635\u0648\u0631\u0629 \u0647\u064A $${IMAGE_GENERATION_COST.toFixed(2)}. \u064A\u0631\u062C\u0649 \u0634\u062D\u0646 \u0627\u0644\u0645\u062D\u0641\u0638\u0629 \u0644\u0644\u0645\u062A\u0627\u0628\u0639\u0629.`,
            requiredAmount: IMAGE_GENERATION_COST,
            currentBalance: settlement.currentBalance
          });
        }
        return res.status(503).json({
          error: "revenue_account_unavailable",
          message: "\u062A\u0639\u0630\u0631 \u0627\u0644\u062A\u062D\u0642\u0642 \u0645\u0646 \u062D\u0633\u0627\u0628 \u062A\u0633\u0648\u064A\u0629 \u0631\u0633\u0648\u0645 \u0627\u0644\u062A\u0648\u0644\u064A\u062F. \u0644\u0645 \u064A\u062A\u0645 \u062E\u0635\u0645 \u0623\u064A \u0645\u0628\u0644\u063A\u061B \u062D\u0627\u0648\u0644 \u0644\u0627\u062D\u0642\u0627\u064B."
        });
      }
      const finalUserBalance = settlement.newBalance;
      const newFreeUsedTotal = settlement.freeUsed;
      res.json({
        success: true,
        imageUrl: generatedImageUrl,
        isAiGenerated: true,
        charged: settlement.charged,
        cost: settlement.charged ? IMAGE_GENERATION_COST : 0,
        remainingFreeUses: Math.max(0, FREE_LIFETIME_IMAGE_GENERATIONS - newFreeUsedTotal),
        newBalance: finalUserBalance
      });
    } catch (err) {
      if (err?.message === "missing_auth_token") {
        return res.status(401).json({
          error: "auth_required",
          message: "\u064A\u062A\u0637\u0644\u0628 \u0627\u0633\u062A\u062E\u062F\u0627\u0645 \u0627\u0633\u062A\u0648\u062F\u064A\u0648 \u062A\u0648\u0644\u064A\u062F \u0627\u0644\u0635\u0648\u0631 \u062A\u0633\u062C\u064A\u0644 \u0627\u0644\u062F\u062E\u0648\u0644 \u0623\u0648\u0644\u0627\u064B."
        });
      }
      console.error("Generate image error:", err?.message || err);
      res.status(500).json({
        error: "generation_failed",
        message: "\u062A\u0639\u0630\u0631 \u062A\u0648\u0644\u064A\u062F \u0627\u0644\u0635\u0648\u0631\u0629 \u0628\u0627\u0644\u0630\u0643\u0627\u0621 \u0627\u0644\u0627\u0635\u0637\u0646\u0627\u0639\u064A \u062D\u0627\u0644\u064A\u0627\u064B. \u064A\u0631\u062C\u0649 \u0627\u0644\u0645\u062D\u0627\u0648\u0644\u0629 \u0645\u0631\u0629 \u0623\u062E\u0631\u0649."
      });
    }
  });
  app2.post("/api/articles/unlock", async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: "not_configured", message: "\u0627\u0644\u062E\u062F\u0645\u0629 \u063A\u064A\u0631 \u0645\u0647\u064A\u0623\u0629 \u0639\u0644\u0649 \u0627\u0644\u062E\u0627\u062F\u0645 \u062D\u0627\u0644\u064A\u0627\u064B." });
    }
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const { articleId } = req.body;
      if (!articleId || typeof articleId !== "string") {
        return res.status(400).json({ error: "invalid_article", message: "\u0645\u0639\u0631\u0651\u0641 \u0627\u0644\u0645\u0642\u0627\u0644 \u063A\u064A\u0631 \u0635\u0627\u0644\u062D." });
      }
      const db = getAdminDb();
      const articleRef = db.collection("articles").doc(articleId);
      const articleSnap = await articleRef.get();
      if (!articleSnap.exists) {
        return res.status(404).json({ error: "article_not_found", message: "\u0627\u0644\u0645\u0642\u0627\u0644 \u063A\u064A\u0631 \u0645\u0648\u062C\u0648\u062F." });
      }
      const article = articleSnap.data();
      if (!article.isLocked || !WRITER_MONETIZATION_ENABLED) {
        return res.json({ success: true, alreadyUnlocked: true, price: 0, newBalance: null });
      }
      const writerId = article.writerId;
      if (writerId === uid) {
        return res.json({ success: true, alreadyUnlocked: true, price: 0, newBalance: null });
      }
      const purchaseRef = db.collection("articlePurchases").doc(`${uid}_${articleId}`);
      const existingPurchase = await purchaseRef.get();
      if (existingPurchase.exists) {
        return res.json({ success: true, alreadyUnlocked: true, price: 0, newBalance: null });
      }
      const price = Number(article.lockedPrice) || 2.99;
      const writerSnap = await db.collection("users").doc(writerId).get();
      let writerEligible = false;
      if (writerSnap.exists) {
        const writerData = writerSnap.data();
        if (writerData.role === "admin") {
          writerEligible = true;
        } else {
          const [publishedSnap, followsSnap] = await Promise.all([
            db.collection("articles").where("writerId", "==", writerId).where("status", "==", "published").get(),
            db.collection("follows").where("followingId", "==", writerId).get()
          ]);
          const published = publishedSnap.docs.map((d) => d.data());
          writerEligible = isEligibleForMonetization(writerData, published, followsSnap.size);
        }
      }
      const buyerRef = db.collection("users").doc(uid);
      try {
        await db.runTransaction(async (tx) => {
          const [buyerSnap, purchaseRaceCheck] = await Promise.all([tx.get(buyerRef), tx.get(purchaseRef)]);
          if (purchaseRaceCheck.exists) return;
          if (!buyerSnap.exists) throw new Error("buyer_not_found");
          const buyerData = buyerSnap.data();
          const currentBalance = Number(buyerData.walletBalance ?? 0);
          if (currentBalance < price) {
            throw new Error("insufficient_balance");
          }
          tx.update(buyerRef, {
            walletBalance: FieldValue.increment(-price)
          });
          tx.set(purchaseRef, {
            buyerId: uid,
            articleId,
            writerId,
            price,
            purchasedAt: (/* @__PURE__ */ new Date()).toISOString()
          });
          if (writerEligible) {
            const share = Number((price * REVENUE_SHARES.LOCKED_ARTICLES.WRITER).toFixed(2));
            const writerRef = db.collection("users").doc(writerId);
            tx.update(writerRef, {
              pendingEarnings: FieldValue.increment(share),
              lifetimeEarnings: FieldValue.increment(share)
            });
            const earningRef = db.collection("earnings").doc();
            tx.set(earningRef, {
              userId: writerId,
              amount: share,
              source: `\u0645\u0628\u064A\u0639\u0627\u062A \u0645\u0642\u0627\u0644: ${article.title || articleId}`,
              articleId,
              status: "pending_hold",
              createdAt: (/* @__PURE__ */ new Date()).toISOString(),
              releasableAt: new Date(Date.now() + 30 * 24 * 60 * 60 * 1e3).toISOString()
            });
          }
        });
      } catch (txErr) {
        if (txErr?.message === "insufficient_balance") {
          return res.status(402).json({
            error: "insufficient_balance",
            message: `\u0631\u0635\u064A\u062F\u0643 \u0627\u0644\u062D\u0627\u0644\u064A \u063A\u064A\u0631 \u0643\u0627\u0641\u064D \u0644\u0634\u0631\u0627\u0621 \u0647\u0630\u0627 \u0627\u0644\u0645\u0642\u0627\u0644. \u062A\u0643\u0644\u0641\u062A\u0647 $${price.toFixed(2)}.`
          });
        }
        throw txErr;
      }
      const updatedBuyerSnap = await buyerRef.get();
      const newBalance = updatedBuyerSnap.data()?.walletBalance ?? null;
      res.json({ success: true, alreadyUnlocked: false, price, newBalance });
    } catch (err) {
      if (err?.message === "missing_auth_token") {
        return res.status(401).json({ error: "auth_required", message: "\u064A\u062A\u0637\u0644\u0628 \u0634\u0631\u0627\u0621 \u0627\u0644\u0645\u0642\u0627\u0644\u0627\u062A \u0627\u0644\u0645\u0642\u0641\u0644\u0629 \u062A\u0633\u062C\u064A\u0644 \u0627\u0644\u062F\u062E\u0648\u0644 \u0623\u0648\u0644\u0627\u064B." });
      }
      console.error("Article unlock error:", err?.message || err);
      res.status(500).json({ error: "unlock_failed", message: "\u062A\u0639\u0630\u0631 \u0625\u062A\u0645\u0627\u0645 \u0639\u0645\u0644\u064A\u0629 \u0627\u0644\u0634\u0631\u0627\u0621. \u062D\u0627\u0648\u0644 \u0645\u062C\u062F\u062F\u0627\u064B." });
    }
  });
  app2.post("/api/notifications/push", async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: "not_configured", message: "\u0627\u0644\u062E\u062F\u0645\u0629 \u063A\u064A\u0631 \u0645\u0647\u064A\u0623\u0629 \u0639\u0644\u0649 \u0627\u0644\u062E\u0627\u062F\u0645 \u062D\u0627\u0644\u064A\u0627\u064B." });
    }
    try {
      await verifyRequestAuth(req.headers.authorization);
      const { targetUserId, category, title, body, data } = req.body || {};
      if (!targetUserId || typeof targetUserId !== "string") {
        return res.status(400).json({ error: "invalid_target", message: "\u0645\u0639\u0631\u0651\u0641 \u0627\u0644\u0645\u0633\u062A\u0644\u0645 \u063A\u064A\u0631 \u0635\u0627\u0644\u062D." });
      }
      if (!["messages", "follows", "replies"].includes(category)) {
        return res.status(400).json({ error: "invalid_category", message: "\u0646\u0648\u0639 \u0625\u0634\u0639\u0627\u0631 \u063A\u064A\u0631 \u0635\u0627\u0644\u062D." });
      }
      if (!title || !body) {
        return res.status(400).json({ error: "invalid_content", message: "\u064A\u0644\u0632\u0645 \u0639\u0646\u0648\u0627\u0646 \u0648\u0646\u0635 \u0644\u0644\u0625\u0634\u0639\u0627\u0631." });
      }
      const result = await sendPushToUser(
        targetUserId,
        category,
        String(title),
        String(body),
        data
      );
      res.json({ success: true, ...result });
    } catch (err) {
      const status = err?.message === "missing_auth_token" ? 401 : 500;
      console.error("notifications/push error:", err?.message || err);
      res.status(status).json({ error: "push_failed", message: err?.message || "\u062A\u0639\u0630\u0631 \u0625\u0631\u0633\u0627\u0644 \u0627\u0644\u0625\u0634\u0639\u0627\u0631." });
    }
  });
  app2.post("/api/campaigns/:campaignId/review", async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: "not_configured", message: "\u0627\u0644\u062E\u062F\u0645\u0629 \u063A\u064A\u0631 \u0645\u0647\u064A\u0623\u0629 \u0639\u0644\u0649 \u0627\u0644\u062E\u0627\u062F\u0645 \u062D\u0627\u0644\u064A\u0627\u064B." });
    }
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const { campaignId } = req.params;
      const { decision } = req.body;
      if (decision !== "approve" && decision !== "reject") {
        return res.status(400).json({ error: "invalid_decision", message: "\u0642\u0631\u0627\u0631 \u063A\u064A\u0631 \u0635\u0627\u0644\u062D." });
      }
      const db = getAdminDb();
      const callerSnap = await db.collection("users").doc(uid).get();
      const callerData = callerSnap.exists ? callerSnap.data() : {};
      const isAdminCaller = callerData.role === "admin" || String(callerData.email || "").toLowerCase() === "brnardtsho@gmail.com";
      if (!isAdminCaller) {
        return res.status(403).json({ error: "forbidden", message: "\u0645\u0631\u0627\u062C\u0639\u0629 \u0627\u0644\u062D\u0645\u0644\u0627\u062A \u0627\u0644\u0625\u0639\u0644\u0627\u0646\u064A\u0629 \u0644\u0644\u0623\u062F\u0645\u0646 \u0641\u0642\u0637." });
      }
      const campaignRef = db.collection("campaigns").doc(campaignId);
      const campaignSnap = await campaignRef.get();
      if (!campaignSnap.exists) {
        return res.status(404).json({ error: "campaign_not_found", message: "\u0627\u0644\u062D\u0645\u0644\u0629 \u063A\u064A\u0631 \u0645\u0648\u062C\u0648\u062F\u0629." });
      }
      const campaign = campaignSnap.data();
      if (campaign.status !== "pending") {
        return res.status(409).json({ error: "already_reviewed", message: "\u062A\u0645\u062A \u0645\u0631\u0627\u062C\u0639\u0629 \u0647\u0630\u0647 \u0627\u0644\u062D\u0645\u0644\u0629 \u0645\u0633\u0628\u0642\u0627\u064B." });
      }
      const advertiserId = campaign.advertiserId;
      if (!advertiserId) {
        return res.status(400).json({ error: "invalid_campaign", message: "\u0627\u0644\u062D\u0645\u0644\u0629 \u0628\u0644\u0627 \u0645\u0639\u0644\u0646 \u0645\u0631\u062A\u0628\u0637 \u0628\u0647\u0627." });
      }
      if (decision === "reject") {
        await campaignRef.update({ status: "rejected" });
      } else {
        const requestedBudget = Number(campaign.requestedBudget) || 0;
        if (requestedBudget <= 0) {
          return res.status(400).json({ error: "invalid_budget", message: "\u0645\u064A\u0632\u0627\u0646\u064A\u0629 \u0627\u0644\u062D\u0645\u0644\u0629 \u063A\u064A\u0631 \u0635\u0627\u0644\u062D\u0629." });
        }
        if (!/^https?:\/\//i.test(String(campaign.destinationUrl || "").trim())) {
          return res.status(400).json({ error: "invalid_destination", message: "\u0631\u0627\u0628\u0637 \u0627\u0644\u062D\u0645\u0644\u0629 \u0627\u0644\u0645\u0633\u062A\u0647\u062F\u0641 \u063A\u064A\u0631 \u0635\u0627\u0644\u062D (\u064A\u062C\u0628 \u0623\u0646 \u064A\u0628\u062F\u0623 \u0628\u0640 http/https). \u0627\u0631\u0641\u0636\u0647\u0627 \u0623\u0648 \u0627\u0637\u0644\u0628 \u0645\u0646 \u0627\u0644\u0645\u0639\u0644\u0646 \u062A\u0635\u062D\u064A\u062D\u0647." });
        }
        const advertiserRef = db.collection("users").doc(advertiserId);
        try {
          await db.runTransaction(async (tx) => {
            const [advertiserSnap, campaignRaceCheck] = await Promise.all([
              tx.get(advertiserRef),
              tx.get(campaignRef)
            ]);
            if (!advertiserSnap.exists) throw new Error("advertiser_not_found");
            const raceData = campaignRaceCheck.data();
            if (raceData?.status !== "pending") throw new Error("already_reviewed");
            const advertiserData = advertiserSnap.data();
            const currentBalance = Number(advertiserData.walletBalance ?? 0);
            if (currentBalance < requestedBudget) {
              throw new Error("insufficient_balance");
            }
            const durationHours = Number(campaign.durationHours) || 168;
            const startDate = /* @__PURE__ */ new Date();
            const endDate = new Date(startDate.getTime() + durationHours * 60 * 60 * 1e3);
            tx.update(advertiserRef, {
              walletBalance: FieldValue.increment(-requestedBudget)
            });
            tx.update(campaignRef, {
              status: "active",
              totalBudget: requestedBudget,
              startDate: startDate.toISOString().split("T")[0],
              endDate: endDate.toISOString().split("T")[0]
            });
          });
        } catch (txErr) {
          if (txErr?.message === "insufficient_balance") {
            return res.status(402).json({
              error: "insufficient_balance",
              message: `\u0631\u0635\u064A\u062F \u0627\u0644\u0645\u0639\u0644\u0646 \u0627\u0644\u062D\u0627\u0644\u064A \u063A\u064A\u0631 \u0643\u0627\u0641\u064D \u0644\u062A\u0645\u0648\u064A\u0644 \u0627\u0644\u062D\u0645\u0644\u0629 (\u0627\u0644\u0645\u0637\u0644\u0648\u0628 $${requestedBudget.toFixed(2)}). \u0644\u0627 \u064A\u0645\u0643\u0646 \u0627\u0639\u062A\u0645\u0627\u062F\u0647\u0627 \u062D\u062A\u0649 \u064A\u0634\u062D\u0646 \u0627\u0644\u0645\u0639\u0644\u0646 \u0631\u0635\u064A\u062F\u0647.`
            });
          }
          if (txErr?.message === "already_reviewed") {
            return res.status(409).json({ error: "already_reviewed", message: "\u062A\u0645\u062A \u0645\u0631\u0627\u062C\u0639\u0629 \u0647\u0630\u0647 \u0627\u0644\u062D\u0645\u0644\u0629 \u0644\u0644\u062A\u0648 \u0645\u0646 \u062C\u0644\u0633\u0629 \u0623\u062E\u0631\u0649." });
          }
          throw txErr;
        }
      }
      db.collection("notifications").add({
        userId: advertiserId,
        actorId: uid,
        type: "campaign",
        title: decision === "approve" ? "\u062A\u0645\u062A \u0627\u0644\u0645\u0648\u0627\u0641\u0642\u0629 \u0639\u0644\u0649 \u062D\u0645\u0644\u062A\u0643 \u0627\u0644\u0625\u0639\u0644\u0627\u0646\u064A\u0629" : "\u062A\u0645 \u0631\u0641\u0636 \u062D\u0645\u0644\u062A\u0643 \u0627\u0644\u0625\u0639\u0644\u0627\u0646\u064A\u0629",
        message: decision === "approve" ? `\u0648\u0627\u0641\u0642\u062A \u0627\u0644\u0625\u062F\u0627\u0631\u0629 \u0639\u0644\u0649 \u062D\u0645\u0644\u062A\u0643 "${campaign.campaignName || ""}" \u0648\u062A\u0645 \u062A\u0641\u0639\u064A\u0644\u0647\u0627 \u0627\u0644\u0622\u0646.` : `\u062A\u0645 \u0631\u0641\u0636 \u062D\u0645\u0644\u062A\u0643 \u0627\u0644\u0625\u0639\u0644\u0627\u0646\u064A\u0629 "${campaign.campaignName || ""}" \u0645\u0646 \u0642\u0628\u0644 \u0627\u0644\u0625\u062F\u0627\u0631\u0629.`,
        isRead: false,
        createdAt: (/* @__PURE__ */ new Date()).toISOString()
      }).catch((err) => console.error("\u062A\u0639\u0630\u0631 \u0625\u0646\u0634\u0627\u0621 \u0625\u0634\u0639\u0627\u0631 \u0645\u0631\u0627\u062C\u0639\u0629 \u0627\u0644\u062D\u0645\u0644\u0629:", err));
      res.json({ success: true, decision });
    } catch (err) {
      if (err?.message === "missing_auth_token") {
        return res.status(401).json({ error: "auth_required", message: "\u064A\u062A\u0637\u0644\u0628 \u0627\u0639\u062A\u0645\u0627\u062F \u0627\u0644\u062D\u0645\u0644\u0627\u062A \u062A\u0633\u062C\u064A\u0644 \u0627\u0644\u062F\u062E\u0648\u0644 \u0623\u0648\u0644\u0627\u064B." });
      }
      console.error("Campaign review error:", err?.message || err);
      res.status(500).json({ error: "review_failed", message: "\u062A\u0639\u0630\u0631 \u0645\u0639\u0627\u0644\u062C\u0629 \u0642\u0631\u0627\u0631 \u0627\u0644\u0645\u0631\u0627\u062C\u0639\u0629. \u062D\u0627\u0648\u0644 \u0645\u062C\u062F\u062F\u0627\u064B." });
    }
  });
  app2.post("/api/analytics/track-visit", async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: "not_configured" });
    }
    try {
      const { sessionId, path: visitPath, pageTitle, device, browser, userId } = req.body;
      if (!sessionId || typeof sessionId !== "string" || sessionId.length > 100) {
        return res.status(400).json({ error: "invalid_session" });
      }
      if (!visitPath || typeof visitPath !== "string" || visitPath.length > 300) {
        return res.status(400).json({ error: "invalid_path" });
      }
      const db = getAdminDb();
      const now = (/* @__PURE__ */ new Date()).toISOString();
      const isRegistered = Boolean(userId) && userId !== "guest";
      const pageViewRef = db.collection("pageViews").doc();
      const sessionRef = db.collection("visitorSessions").doc(sessionId);
      const sessionSnap = await sessionRef.get();
      const batch = db.batch();
      batch.set(pageViewRef, {
        sessionId,
        path: visitPath,
        pageTitle: typeof pageTitle === "string" ? pageTitle.slice(0, 200) : "",
        device: device === "mobile" || device === "tablet" ? device : "desktop",
        browser: typeof browser === "string" ? browser.slice(0, 50) : "Unknown",
        isRegistered,
        userId: isRegistered ? String(userId) : null,
        timestamp: now
      });
      batch.set(
        sessionRef,
        {
          lastSeenAt: now,
          visitCount: FieldValue.increment(1),
          isRegistered,
          ...isRegistered ? { userId: String(userId) } : {},
          ...sessionSnap.exists ? {} : { firstSeenAt: now }
        },
        { merge: true }
      );
      await batch.commit();
      res.json({ ok: true });
    } catch (err) {
      console.error("Track visit error:", err?.message || err);
      res.status(500).json({ error: "track_failed" });
    }
  });
  app2.get("/api/analytics/summary", async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: "not_configured", message: "\u0627\u0644\u062E\u062F\u0645\u0629 \u063A\u064A\u0631 \u0645\u0647\u064A\u0623\u0629 \u0639\u0644\u0649 \u0627\u0644\u062E\u0627\u062F\u0645 \u062D\u0627\u0644\u064A\u0627\u064B." });
    }
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const db = getAdminDb();
      const callerSnap = await db.collection("users").doc(uid).get();
      const callerData = callerSnap.exists ? callerSnap.data() : {};
      const isAdminCaller = callerData.role === "admin" || String(callerData.email || "").toLowerCase() === "brnardtsho@gmail.com";
      if (!isAdminCaller) {
        return res.status(403).json({ error: "forbidden", message: "\u0647\u0630\u0647 \u0627\u0644\u0628\u064A\u0627\u0646\u0627\u062A \u0645\u062E\u0635\u0635\u0629 \u0644\u0625\u062F\u0627\u0631\u0629 \u0627\u0644\u0645\u0646\u0635\u0629 \u0641\u0642\u0637." });
      }
      const now = Date.now();
      const startOfToday = /* @__PURE__ */ new Date();
      startOfToday.setHours(0, 0, 0, 0);
      const startOfTodayIso = startOfToday.toISOString();
      const last24hIso = new Date(now - 24 * 60 * 60 * 1e3).toISOString();
      const [
        totalVisitorsCount,
        visitorsTodayCount,
        visitorsLast24hCount,
        totalPageViewsCount,
        pageViewsTodayCount,
        pageViewsLast24hSnap,
        recentVisitsSnap
      ] = await Promise.all([
        db.collection("visitorSessions").count().get(),
        db.collection("visitorSessions").where("lastSeenAt", ">=", startOfTodayIso).count().get(),
        db.collection("visitorSessions").where("lastSeenAt", ">=", last24hIso).count().get(),
        db.collection("pageViews").count().get(),
        db.collection("pageViews").where("timestamp", ">=", startOfTodayIso).count().get(),
        db.collection("pageViews").where("timestamp", ">=", last24hIso).get(),
        db.collection("pageViews").orderBy("timestamp", "desc").limit(30).get()
      ]);
      const last24hDocs = pageViewsLast24hSnap.docs.map((d) => d.data());
      const deviceCounts = { mobile: 0, desktop: 0, tablet: 0 };
      last24hDocs.forEach((d) => {
        const dev = d.device === "mobile" || d.device === "tablet" ? d.device : "desktop";
        deviceCounts[dev]++;
      });
      const totalDeviceSamples = Math.max(last24hDocs.length, 1);
      const deviceBreakdown = {
        mobile: Math.round(deviceCounts.mobile / totalDeviceSamples * 100),
        desktop: Math.round(deviceCounts.desktop / totalDeviceSamples * 100),
        tablet: Math.round(deviceCounts.tablet / totalDeviceSamples * 100)
      };
      const hourlyBuckets = [];
      for (let i = 11; i >= 0; i--) {
        const bucketStart = now - (i + 1) * 2 * 60 * 60 * 1e3;
        const bucketEnd = now - i * 2 * 60 * 60 * 1e3;
        const bucketDocs = last24hDocs.filter((d) => {
          const t = new Date(d.timestamp).getTime();
          return t >= bucketStart && t < bucketEnd;
        });
        const uniqueSessions = new Set(bucketDocs.map((d) => d.sessionId));
        hourlyBuckets.push({
          hour: new Date(bucketEnd).toLocaleTimeString("ar", { hour: "2-digit", minute: "2-digit" }),
          views: bucketDocs.length,
          visitors: uniqueSessions.size
        });
      }
      const recentVisits = recentVisitsSnap.docs.map((d) => {
        const v = d.data();
        return {
          id: d.id,
          path: v.path,
          pageTitle: v.pageTitle,
          isRegistered: v.isRegistered,
          device: v.device,
          browser: v.browser,
          timestamp: v.timestamp
        };
      });
      res.json({
        totalVisitors: totalVisitorsCount.data().count,
        visitorsToday: visitorsTodayCount.data().count,
        visitorsLast24h: visitorsLast24hCount.data().count,
        totalPageViews: totalPageViewsCount.data().count,
        pageViewsToday: pageViewsTodayCount.data().count,
        pageViewsLast24h: last24hDocs.length,
        deviceBreakdown,
        hourlyTraffic: hourlyBuckets,
        recentVisits
      });
    } catch (err) {
      if (err?.message === "missing_auth_token") {
        return res.status(401).json({ error: "auth_required", message: "\u064A\u062A\u0637\u0644\u0628 \u0627\u0644\u0627\u0637\u0644\u0627\u0639 \u0639\u0644\u0649 \u0627\u0644\u0625\u062D\u0635\u0627\u0626\u064A\u0627\u062A \u062A\u0633\u062C\u064A\u0644 \u0627\u0644\u062F\u062E\u0648\u0644 \u0623\u0648\u0644\u0627\u064B." });
      }
      console.error("Analytics summary error:", err?.message || err);
      res.status(500).json({ error: "summary_failed", message: "\u062A\u0639\u0630\u0631 \u062A\u062D\u0645\u064A\u0644 \u0627\u0644\u0625\u062D\u0635\u0627\u0626\u064A\u0627\u062A. \u062D\u0627\u0648\u0644 \u0645\u062C\u062F\u062F\u0627\u064B." });
    }
  });
  async function deleteAllDocsInBatches(db, query) {
    let totalDeleted = 0;
    while (true) {
      const snap = await query.limit(400).get();
      if (snap.empty) break;
      const batch = db.batch();
      snap.docs.forEach((d) => batch.delete(d.ref));
      await batch.commit();
      totalDeleted += snap.size;
      if (snap.size < 400) break;
    }
    return totalDeleted;
  }
  async function zeroFieldsInBatches(db, collectionRef, fields) {
    let totalUpdated = 0;
    let lastDoc;
    const zeroPatch = {};
    fields.forEach((f) => {
      zeroPatch[f] = 0;
    });
    while (true) {
      let q = collectionRef.orderBy("__name__").limit(400);
      if (lastDoc) q = q.startAfter(lastDoc);
      const snap = await q.get();
      if (snap.empty) break;
      const batch = db.batch();
      snap.docs.forEach((d) => batch.update(d.ref, zeroPatch));
      await batch.commit();
      totalUpdated += snap.size;
      lastDoc = snap.docs[snap.docs.length - 1];
      if (snap.size < 400) break;
    }
    return totalUpdated;
  }
  app2.post("/api/admin/reset-test-financial-data", async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: "not_configured", message: "\u0627\u0644\u062E\u062F\u0645\u0629 \u063A\u064A\u0631 \u0645\u0647\u064A\u0623\u0629 \u0639\u0644\u0649 \u0627\u0644\u062E\u0627\u062F\u0645 \u062D\u0627\u0644\u064A\u0627\u064B." });
    }
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const db = getAdminDb();
      const callerSnap = await db.collection("users").doc(uid).get();
      const callerData = callerSnap.exists ? callerSnap.data() : {};
      const isAdminCaller = callerData.role === "admin" || String(callerData.email || "").toLowerCase() === "brnardtsho@gmail.com";
      if (!isAdminCaller) {
        return res.status(403).json({ error: "forbidden", message: "\u0647\u0630\u0627 \u0627\u0644\u0625\u062C\u0631\u0627\u0621 \u0645\u062E\u0635\u0635 \u0644\u0625\u062F\u0627\u0631\u0629 \u0627\u0644\u0645\u0646\u0635\u0629 \u0641\u0642\u0637." });
      }
      if (req.body?.confirm !== "RESET_ALL_TEST_FINANCIAL_DATA") {
        return res.status(400).json({ error: "confirmation_required", message: "\u064A\u0644\u0632\u0645 \u062A\u0623\u0643\u064A\u062F \u0635\u0631\u064A\u062D \u0644\u062A\u0646\u0641\u064A\u0630 \u0647\u0630\u0627 \u0627\u0644\u0625\u062C\u0631\u0627\u0621." });
      }
      const [usersReset, campaignsReset, articlesReset] = await Promise.all([
        zeroFieldsInBatches(db, db.collection("users"), [
          "walletBalance",
          "availableBalance",
          "pendingEarnings",
          "lifetimeEarnings",
          "totalEarnings"
        ]),
        zeroFieldsInBatches(db, db.collection("campaigns"), ["totalSpent", "impressionsCount", "clicksCount"]),
        zeroFieldsInBatches(db, db.collection("articles"), [
          "revenueFromAds",
          "revenueFromSales",
          "totalRevenue",
          "purchasesCount"
        ])
      ]);
      const [
        earningsDeleted,
        articlePurchasesDeleted,
        transactionsDeleted,
        depositRequestsDeleted,
        payoutRequestsDeleted,
        purchaseRequestsDeleted,
        adEventsDeleted,
        fraudFlagsDeleted
      ] = await Promise.all([
        deleteAllDocsInBatches(db, db.collection("earnings")),
        deleteAllDocsInBatches(db, db.collection("articlePurchases")),
        deleteAllDocsInBatches(db, db.collection("transactions")),
        deleteAllDocsInBatches(db, db.collection("depositRequests")),
        deleteAllDocsInBatches(db, db.collection("payoutRequests")),
        deleteAllDocsInBatches(db, db.collection("purchaseRequests")),
        deleteAllDocsInBatches(db, db.collection("adEvents")),
        deleteAllDocsInBatches(db, db.collection("fraudFlags"))
      ]);
      res.json({
        success: true,
        usersReset,
        campaignsReset,
        articlesReset,
        earningsDeleted,
        articlePurchasesDeleted,
        transactionsDeleted,
        depositRequestsDeleted,
        payoutRequestsDeleted,
        purchaseRequestsDeleted,
        adEventsDeleted,
        fraudFlagsDeleted
      });
    } catch (err) {
      if (err?.message === "missing_auth_token") {
        return res.status(401).json({ error: "auth_required", message: "\u064A\u062A\u0637\u0644\u0628 \u0647\u0630\u0627 \u0627\u0644\u0625\u062C\u0631\u0627\u0621 \u062A\u0633\u062C\u064A\u0644 \u0627\u0644\u062F\u062E\u0648\u0644 \u0623\u0648\u0644\u0627\u064B." });
      }
      console.error("Reset test financial data error:", err?.message || err);
      res.status(500).json({ error: "reset_failed", message: "\u062A\u0639\u0630\u0631 \u062A\u0635\u0641\u064A\u0631 \u0627\u0644\u0628\u064A\u0627\u0646\u0627\u062A. \u062D\u0627\u0648\u0644 \u0645\u062C\u062F\u062F\u0627\u064B." });
    }
  });
  app2.post("/api/analytics/reset", async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: "not_configured", message: "\u0627\u0644\u062E\u062F\u0645\u0629 \u063A\u064A\u0631 \u0645\u0647\u064A\u0623\u0629 \u0639\u0644\u0649 \u0627\u0644\u062E\u0627\u062F\u0645 \u062D\u0627\u0644\u064A\u0627\u064B." });
    }
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const db = getAdminDb();
      const callerSnap = await db.collection("users").doc(uid).get();
      const callerData = callerSnap.exists ? callerSnap.data() : {};
      const isAdminCaller = callerData.role === "admin" || String(callerData.email || "").toLowerCase() === "brnardtsho@gmail.com";
      if (!isAdminCaller) {
        return res.status(403).json({ error: "forbidden", message: "\u0647\u0630\u0627 \u0627\u0644\u0625\u062C\u0631\u0627\u0621 \u0645\u062E\u0635\u0635 \u0644\u0625\u062F\u0627\u0631\u0629 \u0627\u0644\u0645\u0646\u0635\u0629 \u0641\u0642\u0637." });
      }
      const [pageViewsDeleted, sessionsDeleted, rejectedDepositsDeleted, rejectedPayoutsDeleted, rejectedPurchasesDeleted] = await Promise.all([
        deleteAllDocsInBatches(db, db.collection("pageViews")),
        deleteAllDocsInBatches(db, db.collection("visitorSessions")),
        deleteAllDocsInBatches(db, db.collection("depositRequests").where("status", "==", "rejected")),
        deleteAllDocsInBatches(db, db.collection("payoutRequests").where("status", "==", "rejected")),
        deleteAllDocsInBatches(db, db.collection("purchaseRequests").where("status", "==", "rejected"))
      ]);
      res.json({
        success: true,
        pageViewsDeleted,
        sessionsDeleted,
        rejectedDepositsDeleted,
        rejectedPayoutsDeleted,
        rejectedPurchasesDeleted
      });
    } catch (err) {
      if (err?.message === "missing_auth_token") {
        return res.status(401).json({ error: "auth_required", message: "\u064A\u062A\u0637\u0644\u0628 \u0647\u0630\u0627 \u0627\u0644\u0625\u062C\u0631\u0627\u0621 \u062A\u0633\u062C\u064A\u0644 \u0627\u0644\u062F\u062E\u0648\u0644 \u0623\u0648\u0644\u0627\u064B." });
      }
      console.error("Analytics reset error:", err?.message || err);
      res.status(500).json({ error: "reset_failed", message: "\u062A\u0639\u0630\u0631 \u062A\u0635\u0641\u064A\u0631 \u0627\u0644\u0625\u062D\u0635\u0627\u0626\u064A\u0627\u062A. \u062D\u0627\u0648\u0644 \u0645\u062C\u062F\u062F\u0627\u064B." });
    }
  });
  const BOT_PERSONAS = [
    {
      id: "bot_sara_alahmadi",
      fullName: "\u0633\u0627\u0631\u0629 \u0627\u0644\u0623\u062D\u0645\u062F\u064A",
      username: "sara_alahmadi",
      bio: "\u0643\u0627\u062A\u0628\u0629 \u0645\u0647\u062A\u0645\u0629 \u0628\u0627\u0644\u0623\u062F\u0628 \u0648\u0627\u0644\u0641\u0644\u0633\u0641\u0629\u060C \u062A\u062D\u0627\u0648\u0644 \u0623\u0646 \u062A\u0642\u0631\u0623 \u0627\u0644\u0639\u0627\u0644\u0645 \u0645\u0646 \u0632\u0627\u0648\u064A\u0629 \u0627\u0644\u0643\u0644\u0645\u0629.",
      topics: ["literature", "philosophy"]
    },
    {
      id: "bot_yousef_alzahrani",
      fullName: "\u064A\u0648\u0633\u0641 \u0627\u0644\u0632\u0647\u0631\u0627\u0646\u064A",
      username: "yousef_alzahrani",
      bio: "\u0645\u0647\u062A\u0645 \u0628\u0627\u0644\u062A\u0642\u0646\u064A\u0629 \u0648\u0627\u0644\u0639\u0644\u0648\u0645 \u0648\u0623\u062B\u0631\u0647\u0645\u0627 \u0627\u0644\u0645\u062A\u0633\u0627\u0631\u0639 \u0639\u0644\u0649 \u062D\u064A\u0627\u062A\u0646\u0627 \u0627\u0644\u064A\u0648\u0645\u064A\u0629.",
      topics: ["technology", "science"]
    },
    {
      id: "bot_layla_almansouri",
      fullName: "\u0644\u064A\u0644\u0649 \u0627\u0644\u0645\u0646\u0635\u0648\u0631\u064A",
      username: "layla_almansouri",
      bio: "\u0634\u063A\u0648\u0641\u0629 \u0628\u0627\u0644\u0641\u0646\u0648\u0646 \u0648\u0627\u0644\u062B\u0642\u0627\u0641\u0629\u060C \u062A\u0643\u062A\u0628 \u0639\u0646 \u0627\u0644\u062C\u0645\u0627\u0644 \u0628\u0648\u0635\u0641\u0647 \u062D\u0627\u062C\u0629 \u0625\u0646\u0633\u0627\u0646\u064A\u0629 \u0623\u0635\u064A\u0644\u0629.",
      topics: ["arts", "literature"]
    },
    {
      id: "bot_omar_alhakimi",
      fullName: "\u0639\u0645\u0631 \u0627\u0644\u062D\u0643\u064A\u0645\u064A",
      username: "omar_alhakimi",
      bio: "\u0642\u0627\u0631\u0626 \u0644\u0644\u062A\u0627\u0631\u064A\u062E \u0648\u0627\u0644\u0633\u064A\u0627\u0633\u0629\u060C \u064A\u0624\u0645\u0646 \u0623\u0646 \u0641\u0647\u0645 \u0627\u0644\u0645\u0627\u0636\u064A \u0645\u0641\u062A\u0627\u062D \u0644\u0641\u0647\u0645 \u0627\u0644\u062D\u0627\u0636\u0631.",
      topics: ["history", "politics"]
    },
    {
      id: "bot_noor_alsharif",
      fullName: "\u0646\u0648\u0631 \u0627\u0644\u0634\u0631\u064A\u0641",
      username: "noor_alsharif",
      bio: "\u062A\u0643\u062A\u0628 \u0639\u0646 \u0627\u0644\u062A\u0646\u0645\u064A\u0629 \u0627\u0644\u0630\u0627\u062A\u064A\u0629 \u0648\u0627\u0644\u0635\u062D\u0629 \u0627\u0644\u0646\u0641\u0633\u064A\u0629 \u0645\u0646 \u0645\u0646\u0638\u0648\u0631 \u0648\u0627\u0642\u0639\u064A \u063A\u064A\u0631 \u0645\u062B\u0627\u0644\u064A.",
      topics: ["health", "family"]
    },
    {
      id: "bot_khalid_binrashid",
      fullName: "\u062E\u0627\u0644\u062F \u0628\u0646 \u0631\u0627\u0634\u062F",
      username: "khalid_binrashid",
      bio: "\u0645\u0647\u062A\u0645 \u0628\u0627\u0644\u0623\u0639\u0645\u0627\u0644 \u0648\u0627\u0644\u0627\u0642\u062A\u0635\u0627\u062F\u060C \u064A\u0643\u062A\u0628 \u0644\u0645\u0646 \u064A\u0631\u064A\u062F \u0641\u0647\u0645 \u0627\u0644\u0633\u0648\u0642 \u062F\u0648\u0646 \u062A\u0639\u0642\u064A\u062F.",
      topics: ["business", "general"]
    },
    {
      id: "bot_hind_alabdali",
      fullName: "\u0647\u0646\u062F \u0627\u0644\u0639\u0628\u062F\u0644\u064A",
      username: "hind_alabdali",
      bio: "\u0645\u0631\u0628\u064A\u0629 \u0648\u0645\u0647\u062A\u0645\u0629 \u0628\u0634\u0624\u0648\u0646 \u0627\u0644\u0623\u0633\u0631\u0629 \u0648\u0627\u0644\u062A\u0639\u0644\u064A\u0645\u060C \u062A\u0643\u062A\u0628 \u0645\u0646 \u0648\u0627\u0642\u0639 \u062A\u062C\u0631\u0628\u0629 \u064A\u0648\u0645\u064A\u0629.",
      topics: ["education", "family"]
    },
    {
      id: "bot_faisal_alnuaimi",
      fullName: "\u0641\u064A\u0635\u0644 \u0627\u0644\u0646\u0639\u064A\u0645\u064A",
      username: "faisal_alnuaimi",
      bio: "\u0645\u062D\u0628 \u0644\u0644\u0633\u0641\u0631 \u0648\u0627\u0644\u0631\u064A\u0627\u0636\u0629\u060C \u064A\u0631\u0649 \u0641\u064A \u0643\u0644\u064A\u0647\u0645\u0627 \u0645\u062F\u0631\u0633\u0629 \u0644\u0644\u0627\u0646\u0636\u0628\u0627\u0637 \u0648\u0627\u0644\u0627\u0643\u062A\u0634\u0627\u0641.",
      topics: ["sports", "travel"]
    }
  ];
  const BOT_IDS = new Set(BOT_PERSONAS.map((p) => p.id));
  const normalizeBotText = (s) => s.trim().toLowerCase().replace(/[\s\p{P}]+/gu, " ").trim();
  function isNearDuplicateOfRecent(text, recent) {
    const n = normalizeBotText(text);
    if (!n) return false;
    return recent.some((r) => {
      const rn = normalizeBotText(r);
      if (!rn) return false;
      return rn === n || n.length > 24 && rn.startsWith(n.slice(0, 40));
    });
  }
  async function fetchRecentBotTexts(db, collection, authorField, textField, dateField, limit) {
    try {
      const snap = await db.collection(collection).orderBy(dateField, "desc").limit(limit).get();
      return snap.docs.map((d) => d.data()).filter((d) => BOT_IDS.has(d[authorField])).map((d) => String(d[textField] || "").trim()).filter(Boolean);
    } catch {
      return [];
    }
  }
  const ARTICLE_FALLBACKS = [
    {
      title: "\u062A\u0623\u0645\u0644\u0627\u062A \u0641\u064A \u0627\u0644\u0645\u0639\u0646\u0649",
      content: "\u062B\u0645\u0629 \u0644\u062D\u0638\u0627\u062A \u064A\u062A\u0648\u0642\u0641 \u0641\u064A\u0647\u0627 \u0627\u0644\u0632\u0645\u0646 \u0642\u0644\u064A\u0644\u0627\u064B\u060C \u062A\u062A\u064A\u062D \u0644\u0646\u0627 \u0623\u0646 \u0646\u0639\u064A\u062F \u0627\u0644\u0646\u0638\u0631 \u0641\u064A \u062A\u0641\u0627\u0635\u064A\u0644 \u0646\u0638\u0646\u0647\u0627 \u0639\u0627\u0628\u0631\u0629\u060C \u0628\u064A\u0646\u0645\u0627 \u0647\u064A \u0641\u064A \u062D\u0642\u064A\u0642\u062A\u0647\u0627 \u062A\u062D\u0645\u0644 \u0645\u0646 \u0627\u0644\u0645\u0639\u0646\u0649 \u0645\u0627 \u064A\u0633\u062A\u062D\u0642 \u0627\u0644\u062A\u0623\u0645\u0644 \u0648\u0627\u0644\u0643\u062A\u0627\u0628\u0629 \u0639\u0646\u0647."
    },
    {
      title: "\u0641\u064A \u0642\u064A\u0645\u0629 \u0627\u0644\u0635\u0645\u062A",
      content: "\u0627\u0644\u0635\u0645\u062A \u0644\u064A\u0633 \u063A\u064A\u0627\u0628\u0627\u064B \u0644\u0644\u0643\u0644\u0627\u0645 \u0641\u062D\u0633\u0628\u060C \u0628\u0644 \u0645\u0633\u0627\u062D\u0629 \u0646\u0627\u062F\u0631\u0629 \u0646\u0633\u0645\u0639 \u0641\u064A\u0647\u0627 \u0623\u0641\u0643\u0627\u0631\u0646\u0627 \u0628\u0648\u0636\u0648\u062D \u0623\u0643\u0628\u0631\u060C \u0628\u0639\u064A\u062F\u0627\u064B \u0639\u0646 \u0636\u062C\u064A\u062C \u064A\u0648\u0645\u064A \u064A\u0633\u0631\u0642\u0646\u0627 \u0645\u0646 \u0623\u0646\u0641\u0633\u0646\u0627 \u062F\u0648\u0646 \u0623\u0646 \u0646\u0634\u0639\u0631."
    },
    {
      title: "\u0639\u0646 \u0627\u0644\u0623\u0633\u0626\u0644\u0629 \u0627\u0644\u0635\u0627\u062F\u0642\u0629",
      content: "\u0644\u0633\u0646\u0627 \u0628\u062D\u0627\u062C\u0629 \u062F\u0627\u0626\u0645\u0627\u064B \u0644\u0625\u062C\u0627\u0628\u0627\u062A \u062C\u0627\u0647\u0632\u0629 \u0628\u0642\u062F\u0631 \u062D\u0627\u062C\u062A\u0646\u0627 \u0644\u0623\u0633\u0626\u0644\u0629 \u0635\u0627\u062F\u0642\u0629 \u0646\u0637\u0631\u062D\u0647\u0627 \u0639\u0644\u0649 \u0623\u0646\u0641\u0633\u0646\u0627 \u0628\u064A\u0646 \u0627\u0644\u062D\u064A\u0646 \u0648\u0627\u0644\u0622\u062E\u0631\u060C \u0641\u0647\u064A \u0648\u062D\u062F\u0647\u0627 \u0645\u0627 \u064A\u0639\u064A\u062F \u062A\u0631\u062A\u064A\u0628 \u0623\u0648\u0644\u0648\u064A\u0627\u062A\u0646\u0627 \u0627\u0644\u062D\u0642\u064A\u0642\u064A\u0629."
    },
    {
      title: "\u0627\u0644\u0630\u0627\u0643\u0631\u0629 \u0648\u0645\u0627 \u062A\u0628\u0642\u064A\u0647",
      content: "\u0644\u0627 \u062A\u062D\u062A\u0641\u0638 \u0627\u0644\u0630\u0627\u0643\u0631\u0629 \u0628\u0643\u0644 \u0634\u064A\u0621\u060C \u0628\u0644 \u0628\u0645\u0627 \u064A\u0633\u062A\u062D\u0642 \u0627\u0644\u0628\u0642\u0627\u0621 \u0641\u064A\u0646\u0627 \u0641\u0639\u0644\u0627\u064B \u2014 \u0648\u0647\u0630\u0627 \u0627\u0644\u0627\u0646\u062A\u0642\u0627\u0621 \u0646\u0641\u0633\u0647\u060C \u0631\u063A\u0645 \u0642\u0633\u0648\u062A\u0647 \u0623\u062D\u064A\u0627\u0646\u0627\u064B\u060C \u0647\u0648 \u0645\u0627 \u064A\u0645\u0646\u062D \u062A\u062C\u0627\u0631\u0628\u0646\u0627 \u0634\u0643\u0644\u0647\u0627 \u0648\u0645\u0639\u0646\u0627\u0647\u0627 \u0644\u0627\u062D\u0642\u0627\u064B."
    },
    {
      title: "\u0627\u0644\u062A\u063A\u064A\u064A\u0631 \u0627\u0644\u0628\u0637\u064A\u0621",
      content: "\u0623\u0643\u062B\u0631 \u0627\u0644\u062A\u063A\u064A\u064A\u0631\u0627\u062A \u062B\u0628\u0627\u062A\u0627\u064B \u0641\u064A \u062D\u064A\u0627\u062A\u0646\u0627 \u063A\u0627\u0644\u0628\u0627\u064B \u0645\u0627 \u062A\u0628\u062F\u0623 \u0628\u0637\u064A\u0626\u0629 \u0648\u063A\u064A\u0631 \u0645\u0644\u062D\u0648\u0638\u0629\u060C \u0628\u0639\u064A\u062F\u0627\u064B \u0639\u0646 \u0623\u064A \u0625\u0639\u0644\u0627\u0646 \u0623\u0648 \u0636\u062C\u0629\u060C \u062D\u062A\u0649 \u062A\u062A\u0631\u0627\u0643\u0645 \u064A\u0648\u0645\u0627\u064B \u0628\u0639\u062F \u064A\u0648\u0645 \u0641\u062A\u0635\u0628\u062D \u062C\u0632\u0621\u0627\u064B \u0623\u0635\u064A\u0644\u0627\u064B \u0645\u0646 \u0647\u0648\u064A\u062A\u0646\u0627."
    },
    {
      title: "\u0628\u0633\u0627\u0637\u0629 \u0644\u0645 \u0646\u0639\u062F \u0646\u0631\u0627\u0647\u0627",
      content: "\u0623\u062D\u064A\u0627\u0646\u0627\u064B \u062A\u0643\u0645\u0646 \u0623\u0639\u0645\u0642 \u0627\u0644\u0623\u0641\u0643\u0627\u0631 \u0641\u064A \u0623\u0628\u0633\u0637 \u0627\u0644\u062A\u0641\u0627\u0635\u064A\u0644 \u0627\u0644\u064A\u0648\u0645\u064A\u0629 \u0627\u0644\u062A\u064A \u0627\u0639\u062A\u062F\u0646\u0627 \u0627\u0644\u0645\u0631\u0648\u0631 \u0628\u0647\u0627 \u062F\u0648\u0646 \u0627\u0644\u062A\u0641\u0627\u062A\u0629 \u062D\u0642\u064A\u0642\u064A\u0629\u060C \u0648\u0643\u0623\u0646 \u0627\u0644\u0625\u0644\u0641\u0629 \u0646\u0641\u0633\u0647\u0627 \u062A\u062D\u062C\u0628 \u0639\u0646\u0627 \u0645\u0627 \u0647\u0648 \u062C\u062F\u064A\u0631 \u0628\u0627\u0644\u062A\u0623\u0645\u0644."
    },
    {
      title: "\u0627\u0644\u0635\u0628\u0631 \u0643\u0645\u0647\u0627\u0631\u0629",
      content: "\u0627\u0644\u0635\u0628\u0631 \u0644\u064A\u0633 \u0627\u0646\u062A\u0638\u0627\u0631\u0627\u064B \u0633\u0644\u0628\u064A\u0627\u064B \u0643\u0645\u0627 \u064A\u064F\u0638\u064E\u0646\u060C \u0628\u0644 \u0645\u0647\u0627\u0631\u0629 \u0641\u0639\u0644\u064A\u0629 \u062A\u064F\u0645\u0627\u0631\u064E\u0633 \u0648\u062A\u064F\u0635\u0642\u064E\u0644 \u0645\u0639 \u0627\u0644\u0648\u0642\u062A\u060C \u0648\u0647\u064A \u063A\u0627\u0644\u0628\u0627\u064B \u0645\u0627 \u062A\u0641\u0635\u0644 \u0628\u064A\u0646 \u0645\u0646 \u064A\u0635\u0644 \u0625\u0644\u0649 \u0645\u0627 \u064A\u0631\u064A\u062F \u0648\u0645\u0646 \u064A\u062A\u0648\u0642\u0641 \u0641\u064A \u0645\u0646\u062A\u0635\u0641 \u0627\u0644\u0637\u0631\u064A\u0642."
    },
    {
      title: "\u0641\u064A \u0627\u0644\u0627\u0645\u062A\u0646\u0627\u0646 \u0627\u0644\u064A\u0648\u0645\u064A",
      content: "\u0627\u0644\u0627\u0645\u062A\u0646\u0627\u0646 \u0644\u0627 \u064A\u0639\u0646\u064A \u0625\u0646\u0643\u0627\u0631 \u0627\u0644\u0635\u0639\u0648\u0628\u0627\u062A\u060C \u0628\u0644 \u0627\u0644\u0642\u062F\u0631\u0629 \u0639\u0644\u0649 \u0631\u0624\u064A\u0629 \u0645\u0627 \u0647\u0648 \u062C\u064A\u062F \u0625\u0644\u0649 \u062C\u0627\u0646\u0628\u0647\u0627 \u2014 \u0648\u0647\u064A \u0642\u062F\u0631\u0629 \u062A\u064F\u062A\u0639\u0644\u064E\u0651\u0645 \u0628\u0627\u0644\u0645\u0645\u0627\u0631\u0633\u0629 \u0623\u0643\u062B\u0631 \u0645\u0645\u0627 \u0647\u064A \u0634\u0639\u0648\u0631 \u0639\u0641\u0648\u064A \u064A\u0623\u062A\u064A \u0645\u0646 \u062A\u0644\u0642\u0627\u0621 \u0646\u0641\u0633\u0647."
    },
    {
      title: "\u0627\u0644\u0642\u0631\u0627\u0621\u0629 \u0627\u0644\u0628\u0637\u064A\u0626\u0629",
      content: "\u0627\u0644\u0642\u0631\u0627\u0621\u0629 \u0627\u0644\u0628\u0637\u064A\u0626\u0629 \u0644\u064A\u0633\u062A \u062A\u0631\u0641\u0627\u064B \u0628\u0644 \u0637\u0631\u064A\u0642\u0629 \u0644\u0627\u0633\u062A\u0639\u0627\u062F\u0629 \u0627\u0644\u0639\u0644\u0627\u0642\u0629 \u0645\u0639 \u0627\u0644\u0646\u0635\u061B \u0646\u062A\u0648\u0642\u0641 \u0639\u0646\u062F \u0627\u0644\u062C\u0645\u0644\u0629 \u0627\u0644\u062A\u064A \u0623\u0639\u062C\u0628\u062A\u0646\u0627\u060C \u0648\u0646\u0639\u0648\u062F \u0625\u0644\u0649 \u0627\u0644\u0641\u0642\u0631\u0629 \u0627\u0644\u062A\u064A \u0644\u0645 \u0646\u0641\u0647\u0645\u0647\u0627\u060C \u0641\u0646\u062E\u0631\u062C \u0628\u0641\u0643\u0631\u0629 \u062A\u0628\u0642\u0649 \u0628\u062F\u0644\u0627\u064B \u0645\u0646 \u0645\u0639\u0644\u0648\u0645\u0629 \u062A\u064F\u0646\u0633\u0649."
    },
    {
      title: "\u0643\u064A\u0641 \u0646\u0643\u062A\u0628 \u0628\u0635\u062F\u0642",
      content: "\u0627\u0644\u0643\u062A\u0627\u0628\u0629 \u0627\u0644\u0635\u0627\u062F\u0642\u0629 \u0644\u0627 \u062A\u0639\u0646\u064A \u0627\u0644\u0628\u0648\u062D \u0628\u0643\u0644 \u0634\u064A\u0621\u060C \u0628\u0644 \u0627\u062E\u062A\u064A\u0627\u0631 \u0645\u0627 \u0646\u0642\u0648\u0644\u0647 \u0628\u0625\u062E\u0644\u0627\u0635 \u0648\u0628\u0644\u0627 \u0632\u064A\u0646\u0629 \u0632\u0627\u0626\u062F\u0629. \u0627\u0644\u0642\u0627\u0631\u0626 \u064A\u0644\u062A\u0642\u0637 \u0627\u0644\u0635\u062F\u0642 \u0645\u0646 \u0646\u0628\u0631\u0629 \u0627\u0644\u0646\u0635 \u0642\u0628\u0644 \u0623\u0646 \u064A\u0644\u062A\u0642\u0637\u0647 \u0645\u0646 \u0645\u0639\u0646\u0627\u0647."
    },
    {
      title: "\u0627\u0644\u0641\u0636\u0648\u0644 \u0645\u062D\u0631\u0651\u0643 \u0627\u0644\u0645\u0639\u0631\u0641\u0629",
      content: "\u0643\u0644 \u0645\u0639\u0631\u0641\u0629 \u0639\u0638\u064A\u0645\u0629 \u0628\u062F\u0623\u062A \u0628\u0633\u0624\u0627\u0644 \u0628\u0633\u064A\u0637 \u0637\u0631\u062D\u0647 \u0641\u0636\u0648\u0644\u064A \u0644\u0645 \u064A\u0642\u062A\u0646\u0639 \u0628\u0627\u0644\u062C\u0648\u0627\u0628 \u0627\u0644\u0645\u062A\u0627\u062D. \u0648\u062D\u064A\u0646 \u0646\u062D\u0627\u0641\u0638 \u0639\u0644\u0649 \u0641\u0636\u0648\u0644\u0646\u0627 \u062D\u064A\u0651\u0627\u064B\u060C \u062A\u062A\u062D\u0648\u0644 \u0623\u064A\u0627\u0645\u0646\u0627 \u0627\u0644\u0639\u0627\u062F\u064A\u0629 \u0625\u0644\u0649 \u0645\u0627\u062F\u0629 \u0644\u0627 \u062A\u0646\u062A\u0647\u064A \u0644\u0644\u062A\u0639\u0644\u0651\u0645 \u0648\u0627\u0644\u0627\u0643\u062A\u0634\u0627\u0641."
    },
    {
      title: "\u0642\u0648\u0629 \u0627\u0644\u0639\u0627\u062F\u0627\u062A \u0627\u0644\u0635\u063A\u064A\u0631\u0629",
      content: "\u0644\u0627 \u062A\u064F\u0628\u0646\u0649 \u0627\u0644\u062A\u062D\u0648\u0644\u0627\u062A \u0627\u0644\u0643\u0628\u0631\u0649 \u0628\u0642\u0631\u0627\u0631\u0627\u062A \u0639\u0646\u064A\u0641\u0629\u060C \u0628\u0644 \u0628\u0639\u0627\u062F\u0627\u062A \u0635\u063A\u064A\u0631\u0629 \u0646\u0643\u0631\u0631\u0647\u0627 \u0628\u0647\u062F\u0648\u0621: \u0635\u0641\u062D\u0629 \u0648\u0627\u062D\u062F\u0629 \u0643\u0644 \u064A\u0648\u0645\u060C \u062F\u0642\u0627\u0626\u0642 \u0645\u0646 \u0627\u0644\u0635\u0645\u062A\u060C \u062C\u0645\u0644\u0629 \u0646\u0643\u062A\u0628\u0647\u0627 \u0642\u0628\u0644 \u0627\u0644\u0646\u0648\u0645. \u0627\u0644\u0627\u0633\u062A\u0645\u0631\u0627\u0631 \u0623\u0642\u0648\u0649 \u0645\u0646 \u0627\u0644\u062D\u0645\u0627\u0633."
    },
    {
      title: "\u0641\u0646 \u0627\u0644\u0625\u0635\u063A\u0627\u0621",
      content: "\u0627\u0644\u0625\u0635\u063A\u0627\u0621 \u0627\u0644\u062D\u0642\u064A\u0642\u064A \u064A\u0639\u0646\u064A \u0623\u0646 \u0646\u0624\u062C\u0644 \u0631\u062F\u0651\u0646\u0627 \u062D\u062A\u0649 \u0646\u0641\u0647\u0645 \u0645\u0627 \u064A\u0642\u0648\u0644\u0647 \u0627\u0644\u0622\u062E\u0631 \u0641\u0639\u0644\u0627\u064B. \u0648\u0647\u0648 \u0645\u0647\u0627\u0631\u0629 \u0646\u0627\u062F\u0631\u0629\u060C \u0644\u0623\u0646 \u0623\u063A\u0644\u0628\u0646\u0627 \u064A\u0633\u062A\u0645\u0639 \u0648\u0647\u0648 \u064A\u062D\u0636\u0651\u0631 \u062C\u0648\u0627\u0628\u0647\u060C \u0644\u0627 \u0644\u064A\u062F\u0631\u0643 \u0645\u0627 \u0648\u0631\u0627\u0621 \u0627\u0644\u0643\u0644\u0627\u0645."
    },
    {
      title: "\u0628\u064A\u0646 \u0627\u0644\u0639\u0632\u0644\u0629 \u0648\u0627\u0644\u0648\u062D\u062F\u0629",
      content: "\u0627\u0644\u0639\u0632\u0644\u0629 \u0627\u062E\u062A\u064A\u0627\u0631 \u0646\u0633\u062A\u0639\u064A\u062F \u0641\u064A\u0647 \u0623\u0646\u0641\u0633\u0646\u0627\u060C \u0623\u0645\u0627 \u0627\u0644\u0648\u062D\u062F\u0629 \u0641\u0634\u0639\u0648\u0631 \u0628\u0627\u0644\u0627\u0646\u0642\u0637\u0627\u0639 \u0639\u0646 \u0627\u0644\u0622\u062E\u0631\u064A\u0646. \u0648\u0627\u0644\u0641\u0631\u0642 \u0628\u064A\u0646\u0647\u0645\u0627 \u062F\u0642\u064A\u0642 \u0644\u0643\u0646\u0647 \u062C\u0648\u0647\u0631\u064A\u060C \u0641\u0645\u0646 \u0623\u062A\u0642\u0646 \u0627\u0644\u0639\u0632\u0644\u0629 \u0635\u0627\u0631 \u0623\u0642\u062F\u0631 \u0639\u0644\u0649 \u0635\u062D\u0628\u0629 \u0627\u0644\u0646\u0627\u0633 \u062F\u0648\u0646 \u0623\u0646 \u064A\u0630\u0648\u0628 \u0641\u064A\u0647\u0645."
    },
    {
      title: "\u0642\u064A\u0645\u0629 \u0627\u0644\u0623\u062E\u0637\u0627\u0621",
      content: "\u0627\u0644\u062E\u0637\u0623 \u0644\u064A\u0633 \u0646\u0642\u064A\u0636 \u0627\u0644\u0646\u062C\u0627\u062D \u0628\u0644 \u0623\u062D\u062F \u0637\u0631\u0642\u0647. \u0645\u0646 \u064A\u062E\u0634\u0649 \u0627\u0644\u062E\u0637\u0623 \u064A\u062A\u0648\u0642\u0641 \u0639\u0646 \u0627\u0644\u062A\u062C\u0631\u0628\u0629\u060C \u0648\u0645\u0646 \u064A\u062A\u0639\u0627\u0645\u0644 \u0645\u0639\u0647 \u0643\u0645\u0639\u0644\u0651\u0645 \u064A\u062C\u0645\u0639 \u0645\u0646 \u0643\u0644 \u0639\u062B\u0631\u0629 \u062F\u0631\u0633\u0627\u064B \u064A\u062E\u062A\u0635\u0631 \u0639\u0644\u064A\u0647 \u0627\u0644\u0637\u0631\u064A\u0642 \u0644\u0627\u062D\u0642\u0627\u064B."
    },
    {
      title: "\u0627\u0644\u0644\u063A\u0629 \u0648\u0627\u0644\u0647\u0648\u064A\u0629",
      content: "\u0627\u0644\u0644\u063A\u0629 \u0644\u064A\u0633\u062A \u0623\u062F\u0627\u0629 \u0644\u0644\u062A\u0648\u0627\u0635\u0644 \u0641\u062D\u0633\u0628\u060C \u0628\u0644 \u0648\u0639\u0627\u0621 \u0627\u0644\u0630\u0627\u0643\u0631\u0629 \u0627\u0644\u062C\u0645\u0627\u0639\u064A\u0629 \u0648\u0645\u0641\u0627\u062A\u064A\u062D \u0627\u0644\u0641\u0647\u0645. \u0648\u062D\u064A\u0646 \u0646\u0639\u062A\u0646\u064A \u0628\u0644\u063A\u062A\u0646\u0627 \u0646\u0639\u062A\u0646\u064A \u0628\u0627\u0644\u0637\u0631\u064A\u0642\u0629 \u0627\u0644\u062A\u064A \u0646\u0641\u0643\u0651\u0631 \u0628\u0647\u0627 \u0648\u0646\u0631\u0649 \u0627\u0644\u0639\u0627\u0644\u0645 \u0645\u0646 \u062E\u0644\u0627\u0644\u0647\u0627."
    },
    {
      title: "\u0627\u0644\u0648\u0642\u062A \u0648\u0627\u0644\u0627\u0646\u062A\u0628\u0627\u0647",
      content: "\u0646\u0634\u0643\u0648 \u0645\u0646 \u0642\u0644\u0629 \u0627\u0644\u0648\u0642\u062A\u060C \u0648\u0627\u0644\u0645\u0634\u0643\u0644\u0629 \u063A\u0627\u0644\u0628\u0627\u064B \u0641\u064A \u062A\u0634\u062A\u0651\u062A \u0627\u0644\u0627\u0646\u062A\u0628\u0627\u0647. \u0633\u0627\u0639\u0629 \u0648\u0627\u062D\u062F\u0629 \u0645\u0646 \u0627\u0644\u062A\u0631\u0643\u064A\u0632 \u0627\u0644\u0643\u0627\u0645\u0644 \u062A\u0633\u0627\u0648\u064A \u0633\u0627\u0639\u0627\u062A \u0645\u0646 \u0627\u0644\u0627\u0646\u0634\u063A\u0627\u0644 \u0627\u0644\u0645\u062A\u0642\u0637\u0639\u060C \u0648\u0645\u0646 \u064A\u062D\u0645\u064A \u0627\u0646\u062A\u0628\u0627\u0647\u0647 \u064A\u062D\u0645\u064A \u0639\u0645\u0631\u0647."
    },
    {
      title: "\u0627\u0644\u0635\u062F\u0627\u0642\u0629 \u0639\u0628\u0631 \u0627\u0644\u0633\u0646\u064A\u0646",
      content: "\u0627\u0644\u0635\u062F\u0627\u0642\u0629 \u0627\u0644\u0639\u0645\u064A\u0642\u0629 \u0644\u0627 \u062A\u062D\u062A\u0627\u062C \u0625\u0644\u0649 \u0644\u0642\u0627\u0621\u0627\u062A \u064A\u0648\u0645\u064A\u0629 \u0628\u0642\u062F\u0631 \u062D\u0627\u062C\u062A\u0647\u0627 \u0625\u0644\u0649 \u0635\u062F\u0642 \u0645\u062A\u0628\u0627\u062F\u0644 \u0648\u0630\u0627\u0643\u0631\u0629 \u0637\u064A\u0628\u0629. \u0628\u0639\u0636 \u0627\u0644\u0623\u0635\u062F\u0642\u0627\u0621 \u0646\u0644\u062A\u0642\u064A\u0647\u0645 \u0628\u0639\u062F \u0633\u0646\u0648\u0627\u062A \u0641\u0646\u062C\u062F \u0627\u0644\u062D\u062F\u064A\u062B \u064A\u0628\u062F\u0623 \u0645\u0646 \u062D\u064A\u062B \u0627\u0646\u062A\u0647\u0649."
    },
    {
      title: "\u0623\u0646 \u0646\u0628\u062F\u0623 \u0645\u0646 \u062C\u062F\u064A\u062F",
      content: "\u0627\u0644\u0628\u062F\u0627\u064A\u0627\u062A \u0627\u0644\u062C\u062F\u064A\u062F\u0629 \u0644\u0627 \u062A\u0639\u0646\u064A \u0645\u062D\u0648 \u0645\u0627 \u0633\u0628\u0642\u060C \u0628\u0644 \u0627\u0644\u0628\u0646\u0627\u0621 \u0639\u0644\u064A\u0647 \u0628\u0648\u0639\u064A \u0623\u0643\u0628\u0631. \u0648\u0643\u0644 \u0628\u062F\u0627\u064A\u0629 \u062A\u062D\u0645\u0644 \u0645\u0639\u0647\u0627 \u062E\u0648\u0641\u0627\u064B \u0645\u0634\u0631\u0648\u0639\u0627\u064B\u060C \u0644\u0643\u0646\u0647\u0627 \u062A\u062D\u0645\u0644 \u0623\u064A\u0636\u0627\u064B \u0641\u0631\u0635\u0629 \u0644\u0623\u0646 \u0646\u0643\u0648\u0646 \u0623\u0642\u0631\u0628 \u0625\u0644\u0649 \u0645\u0627 \u0646\u0631\u064A\u062F."
    },
    {
      title: "\u062C\u0645\u0627\u0644 \u0627\u0644\u0623\u0634\u064A\u0627\u0621 \u0627\u0644\u0639\u0627\u062F\u064A\u0629",
      content: "\u0646\u0628\u062D\u062B \u0639\u0646 \u0627\u0644\u062F\u0647\u0634\u0629 \u0641\u064A \u0627\u0644\u0623\u0645\u0627\u0643\u0646 \u0627\u0644\u0628\u0639\u064A\u062F\u0629 \u0628\u064A\u0646\u0645\u0627 \u062A\u062E\u062A\u0628\u0626 \u0641\u064A \u062A\u0641\u0627\u0635\u064A\u0644 \u064A\u0648\u0645\u0646\u0627: \u0636\u0648\u0621 \u0627\u0644\u0635\u0628\u0627\u062D \u0639\u0644\u0649 \u0627\u0644\u0646\u0627\u0641\u0630\u0629\u060C \u0631\u0627\u0626\u062D\u0629 \u0627\u0644\u062E\u0628\u0632\u060C \u0636\u062D\u0643\u0629 \u0639\u0627\u0628\u0631\u0629. \u0627\u0644\u062A\u0623\u0645\u0644 \u0641\u064A\u0647\u0627 \u064A\u062C\u0639\u0644 \u0627\u0644\u0639\u0627\u062F\u064A \u0627\u0633\u062A\u062B\u0646\u0627\u0626\u064A\u0627\u064B."
    }
  ];
  const TWEET_FALLBACKS = [
    "\u0623\u062D\u064A\u0627\u0646\u0627\u064B \u0644\u0627 \u0646\u062D\u062A\u0627\u062C \u0625\u0644\u0649 \u0625\u062C\u0627\u0628\u0627\u062A \u0643\u062B\u064A\u0631\u0629 \u0628\u0642\u062F\u0631 \u062D\u0627\u062C\u062A\u0646\u0627 \u0625\u0644\u0649 \u0623\u0633\u0626\u0644\u0629 \u0635\u0627\u062F\u0642\u0629 \u0646\u0637\u0631\u062D\u0647\u0627 \u0639\u0644\u0649 \u0623\u0646\u0641\u0633\u0646\u0627.",
    "\u0627\u0644\u0635\u0645\u062A \u0623\u062D\u064A\u0627\u0646\u0627\u064B \u0623\u0628\u0644\u063A \u0645\u0646 \u0623\u064A \u0643\u0644\u0627\u0645\u060C \u062E\u0635\u0648\u0635\u0627\u064B \u062D\u064A\u0646 \u0644\u0627 \u064A\u0643\u0648\u0646 \u0644\u062F\u064A\u0646\u0627 \u0645\u0627 \u064A\u0633\u062A\u062D\u0642 \u0623\u0646 \u064A\u064F\u0642\u0627\u0644.",
    "\u0623\u062C\u0645\u0644 \u0627\u0644\u0623\u0641\u0643\u0627\u0631 \u063A\u0627\u0644\u0628\u0627\u064B \u0645\u0627 \u062A\u0623\u062A\u064A \u0641\u064A \u0623\u0628\u0633\u0637 \u0627\u0644\u0644\u062D\u0638\u0627\u062A\u060C \u062D\u064A\u0646 \u0646\u062A\u0648\u0642\u0641 \u0642\u0644\u064A\u0644\u0627\u064B \u0639\u0646 \u0627\u0644\u062C\u0631\u064A.",
    "\u0627\u0644\u062A\u063A\u064A\u064A\u0631 \u0627\u0644\u062D\u0642\u064A\u0642\u064A \u0644\u0627 \u064A\u064F\u0639\u0644\u064E\u0646\u060C \u0628\u0644 \u064A\u064F\u0644\u0627\u062D\u064E\u0638 \u0644\u0627\u062D\u0642\u0627\u064B \u062D\u064A\u0646 \u0646\u0646\u0638\u0631 \u0644\u0644\u0648\u0631\u0627\u0621 \u0641\u0642\u0637.",
    "\u0645\u0627 \u0646\u062A\u0630\u0643\u0631\u0647 \u0644\u064A\u0633 \u062F\u0627\u0626\u0645\u0627\u064B \u0627\u0644\u0623\u0647\u0645\u060C \u0644\u0643\u0646\u0647 \u063A\u0627\u0644\u0628\u0627\u064B \u0627\u0644\u0623\u0635\u062F\u0642 \u0645\u0639 \u0645\u0646 \u0643\u0646\u0651\u0627\u0647 \u0641\u064A \u062A\u0644\u0643 \u0627\u0644\u0644\u062D\u0638\u0629.",
    "\u0627\u0644\u0635\u0628\u0631 \u0645\u0647\u0627\u0631\u0629 \u062A\u064F\u0635\u0642\u064E\u0644 \u0628\u0627\u0644\u0645\u0645\u0627\u0631\u0633\u0629\u060C \u0644\u0627 \u0645\u0648\u0647\u0628\u0629 \u064A\u0648\u0644\u062F \u0628\u0647\u0627 \u0627\u0644\u0628\u0639\u0636 \u0641\u0642\u0637.",
    "\u0623\u062D\u064A\u0627\u0646\u0627\u064B \u0623\u0643\u0628\u0631 \u0625\u0646\u062C\u0627\u0632 \u0641\u064A \u064A\u0648\u0645\u0646\u0627 \u0647\u0648 \u0623\u0646\u0646\u0627 \u0627\u0633\u062A\u0645\u0631\u0631\u0646\u0627 \u0631\u063A\u0645 \u0643\u0644 \u0634\u064A\u0621.",
    "\u0627\u0644\u0627\u0645\u062A\u0646\u0627\u0646 \u0644\u0627 \u064A\u0644\u063A\u064A \u0627\u0644\u0635\u0639\u0648\u0628\u0629\u060C \u0644\u0643\u0646\u0647 \u064A\u062C\u0639\u0644\u0647\u0627 \u0623\u062E\u0641 \u0648\u0637\u0623\u0629 \u0639\u0644\u0649 \u0627\u0644\u0646\u0641\u0633.",
    "\u0643\u0644 \u0628\u062F\u0627\u064A\u0629 \u062A\u0628\u062F\u0648 \u0635\u063A\u064A\u0631\u0629 \u0642\u0628\u0644 \u0623\u0646 \u062A\u062A\u062D\u0648\u0644 \u0644\u0627\u062D\u0642\u0627\u064B \u0625\u0644\u0649 \u0623\u062B\u0631 \u0644\u0627 \u064A\u064F\u0646\u0633\u0649.",
    "\u0623\u062D\u064A\u0627\u0646\u0627\u064B \u0646\u062D\u062A\u0627\u062C \u0641\u0642\u0637 \u0644\u0645\u0646 \u064A\u0633\u062A\u0645\u0639\u060C \u0644\u0627 \u0644\u0645\u0646 \u064A\u0642\u062F\u0651\u0645 \u062D\u0644\u0648\u0644\u0627\u064B \u062C\u0627\u0647\u0632\u0629.",
    "\u0627\u0644\u0628\u0633\u0627\u0637\u0629 \u0644\u064A\u0633\u062A \u0646\u0642\u0635\u0627\u064B\u060C \u0628\u0644 \u0646\u0636\u062C \u0646\u0635\u0644 \u0625\u0644\u064A\u0647 \u0628\u0639\u062F \u0631\u062D\u0644\u0629 \u0637\u0648\u064A\u0644\u0629 \u0645\u0646 \u0627\u0644\u062A\u0639\u0642\u064A\u062F.",
    "\u0623\u0635\u0639\u0628 \u0627\u0644\u0642\u0631\u0627\u0631\u0627\u062A \u063A\u0627\u0644\u0628\u0627\u064B \u0645\u0627 \u062A\u0643\u0648\u0646 \u0623\u0643\u062B\u0631\u0647\u0627 \u0648\u0636\u0648\u062D\u0627\u064B \u062D\u064A\u0646 \u0646\u0646\u0638\u0631 \u0625\u0644\u064A\u0647\u0627 \u0628\u0635\u062F\u0642.",
    "\u0627\u0644\u0642\u0631\u0627\u0621\u0629 \u0646\u0627\u0641\u0630\u0629 \u0635\u063A\u064A\u0631\u0629 \u0646\u0637\u0644\u0651 \u0645\u0646\u0647\u0627 \u0639\u0644\u0649 \u062D\u064A\u0648\u0627\u062A \u0644\u0645 \u0646\u0639\u0634\u0647\u0627\u060C \u0648\u0646\u0639\u0648\u062F \u0645\u0646\u0647\u0627 \u0623\u0648\u0633\u0639 \u0642\u0644\u064A\u0644\u0627\u064B \u0645\u0645\u0627 \u0643\u0646\u0651\u0627.",
    "\u0644\u064A\u0633\u062A \u0643\u0644 \u0627\u0644\u0623\u064A\u0627\u0645 \u0627\u0644\u0647\u0627\u062F\u0626\u0629 \u0641\u0627\u0631\u063A\u0629\u061B \u0628\u0639\u0636\u0647\u0627 \u064A\u0631\u062A\u0651\u0628 \u0641\u064A\u0646\u0627 \u0645\u0627 \u0628\u0639\u062B\u0631\u062A\u0647 \u0627\u0644\u0623\u064A\u0627\u0645 \u0627\u0644\u0635\u0627\u062E\u0628\u0629.",
    "\u062D\u064A\u0646 \u062A\u0643\u062A\u0628 \u0644\u0646\u0641\u0633\u0643 \u0623\u0648\u0644\u0627\u064B\u060C \u062A\u0635\u0644 \u0643\u0644\u0645\u0627\u062A\u0643 \u0625\u0644\u0649 \u0627\u0644\u0622\u062E\u0631\u064A\u0646 \u0623\u0635\u062F\u0642 \u0645\u0645\u0627 \u0644\u0648 \u0643\u062A\u0628\u062A\u064E \u0644\u0625\u0631\u0636\u0627\u0626\u0647\u0645.",
    "\u0627\u0644\u0641\u0636\u0648\u0644 \u0647\u0648 \u0627\u0644\u0634\u0643\u0644 \u0627\u0644\u0623\u0646\u064A\u0642 \u0644\u0644\u0634\u062C\u0627\u0639\u0629: \u0623\u0646 \u062A\u0633\u0623\u0644 \u0631\u063A\u0645 \u0623\u0646\u0643 \u0644\u0627 \u062A\u0645\u0644\u0643 \u0627\u0644\u062C\u0648\u0627\u0628.",
    "\u0643\u0645 \u0645\u0646 \u0641\u0643\u0631\u0629 \u0639\u0638\u064A\u0645\u0629 \u0645\u0627\u062A\u062A \u0644\u0623\u0646 \u0635\u0627\u062D\u0628\u0647\u0627 \u0627\u0646\u062A\u0638\u0631 \u0644\u062D\u0638\u0629 \u0627\u0644\u0643\u0645\u0627\u0644 \u0642\u0628\u0644 \u0623\u0646 \u064A\u0628\u062F\u0623.",
    "\u0627\u0644\u0643\u062A\u0627\u0628 \u0627\u0644\u062C\u064A\u062F \u0644\u0627 \u064A\u0639\u0637\u064A\u0643 \u0623\u062C\u0648\u0628\u0629 \u062C\u0627\u0647\u0632\u0629\u060C \u0628\u0644 \u064A\u062A\u0631\u0643 \u0641\u064A\u0643 \u0633\u0624\u0627\u0644\u0627\u064B \u064A\u0631\u0627\u0641\u0642\u0643 \u0637\u0648\u064A\u0644\u0627\u064B.",
    "\u0646\u062A\u0639\u0644\u0645 \u0645\u0646 \u0627\u0644\u0647\u062F\u0648\u0621 \u0645\u0627 \u0644\u0627 \u062A\u0639\u0644\u0651\u0645\u0647 \u0627\u0644\u0636\u0648\u0636\u0627\u0621\u060C \u0648\u0645\u0646 \u0627\u0644\u063A\u064A\u0627\u0628 \u0645\u0627 \u0644\u0627 \u064A\u0639\u0644\u0651\u0645\u0647 \u0627\u0644\u062D\u0636\u0648\u0631.",
    "\u0646\u0635\u0641 \u0633\u0627\u0639\u0629 \u0645\u0646 \u0627\u0644\u0645\u0634\u064A \u0628\u0644\u0627 \u0647\u0627\u062A\u0641 \u0643\u0641\u064A\u0644\u0629 \u0628\u0623\u0646 \u062A\u0639\u064A\u062F \u0625\u0644\u064A\u0643 \u0623\u0641\u0643\u0627\u0631\u0627\u064B \u0636\u064A\u0651\u0639\u062A\u0647\u0627 \u0648\u0633\u0637 \u0627\u0644\u0632\u062D\u0627\u0645.",
    "\u0627\u0644\u0643\u0644\u0645\u0629 \u0627\u0644\u0637\u064A\u0628\u0629 \u062A\u0643\u0644\u0651\u0641 \u0627\u0644\u0642\u0644\u064A\u0644\u060C \u0648\u062A\u0628\u0642\u0649 \u0641\u064A \u0627\u0644\u0630\u0627\u0643\u0631\u0629 \u0623\u0637\u0648\u0644 \u0645\u0646 \u0647\u062F\u0627\u064A\u0627 \u0643\u062B\u064A\u0631\u0629.",
    "\u0623\u0646 \u062A\u062A\u0642\u0646 \u0627\u0644\u0625\u0635\u063A\u0627\u0621 \u064A\u0639\u0646\u064A \u0623\u0646 \u062A\u0645\u0646\u062D \u0627\u0644\u0622\u062E\u0631 \u0623\u062B\u0645\u0646 \u0645\u0627 \u062A\u0645\u0644\u0643: \u0627\u0646\u062A\u0628\u0627\u0647\u0643 \u0627\u0644\u0643\u0627\u0645\u0644.",
    "\u0644\u0627 \u062A\u0642\u0633 \u062A\u0642\u062F\u0651\u0645\u0643 \u0628\u0633\u0631\u0639\u0629 \u063A\u064A\u0631\u0643\u061B \u0644\u0643\u0644 \u0646\u0628\u062A\u0629 \u0645\u0648\u0633\u0645\u0647\u0627\u060C \u0648\u0644\u0643\u0644 \u0625\u0646\u0633\u0627\u0646 \u0631\u0628\u064A\u0639\u0647.",
    "\u0628\u0639\u0636 \u0627\u0644\u062E\u0633\u0627\u0631\u0627\u062A \u062A\u0639\u0644\u0651\u0645\u0646\u0627 \u0645\u0627 \u0644\u0645 \u062A\u0639\u0644\u0651\u0645\u0647 \u0627\u0644\u0627\u0646\u062A\u0635\u0627\u0631\u0627\u062A \u0643\u0644\u0647\u0627 \u0645\u062C\u062A\u0645\u0639\u0629.",
    "\u0645\u0646 \u064A\u0643\u062A\u0628 \u0633\u0637\u0631\u0627\u064B \u0643\u0644 \u064A\u0648\u0645 \u064A\u0645\u0644\u0643 \u0628\u0639\u062F \u0633\u0646\u0629 \u0643\u062A\u0627\u0628\u0627\u064B\u060C \u0648\u0645\u0646 \u064A\u0646\u062A\u0638\u0631 \u0627\u0644\u0625\u0644\u0647\u0627\u0645 \u0644\u0627 \u064A\u0645\u0644\u0643 \u0633\u0648\u0649 \u0627\u0644\u0623\u0639\u0630\u0627\u0631.",
    "\u0641\u064A \u0627\u0644\u0644\u064A\u0644 \u062A\u0635\u0628\u062D \u0627\u0644\u0623\u0641\u0643\u0627\u0631 \u0623\u0643\u062B\u0631 \u0635\u062F\u0642\u0627\u064B\u060C \u0648\u0644\u0647\u0630\u0627 \u0646\u062E\u0627\u0641\u0647\u0627 \u0648\u0646\u062D\u062A\u0627\u062C \u0625\u0644\u064A\u0647\u0627 \u0645\u0639\u0627\u064B.",
    "\u0627\u0644\u0644\u063A\u0629 \u0627\u0644\u0639\u0631\u0628\u064A\u0629 \u0628\u064A\u062A \u0648\u0627\u0633\u0639\u061B \u0643\u0644\u0645\u0627 \u0641\u062A\u062D\u062A\u064E \u0641\u064A\u0647 \u0628\u0627\u0628\u0627\u064B \u0648\u062C\u062F\u062A\u064E \u062E\u0644\u0641\u0647 \u063A\u0631\u0641\u0627\u064B \u0644\u0645 \u062A\u0639\u0631\u0641\u0647\u0627 \u0628\u0639\u062F.",
    "\u0644\u064A\u0633 \u0627\u0644\u0645\u0647\u0645 \u0623\u0646 \u062A\u0642\u0648\u0644 \u0634\u064A\u0626\u0627\u064B \u0645\u062E\u062A\u0644\u0641\u0627\u064B\u060C \u0628\u0644 \u0623\u0646 \u062A\u0642\u0648\u0644 \u0645\u0627 \u062A\u0624\u0645\u0646 \u0628\u0647 \u0628\u0637\u0631\u064A\u0642\u062A\u0643 \u0623\u0646\u062A.",
    "\u0627\u0644\u0648\u0642\u062A \u0644\u0627 \u064A\u0634\u0641\u064A \u0643\u0644 \u0634\u064A\u0621\u060C \u0644\u0643\u0646\u0647 \u064A\u0639\u0644\u0651\u0645\u0646\u0627 \u0643\u064A\u0641 \u0646\u0639\u064A\u0634 \u0645\u0639 \u0645\u0627 \u0644\u0645 \u064A\u064F\u0634\u0641\u064E.",
    "\u062D\u064A\u0646 \u0646\u063A\u0641\u0631 \u0644\u0627 \u0646\u063A\u064A\u0651\u0631 \u0627\u0644\u0645\u0627\u0636\u064A\u060C \u0644\u0643\u0646\u0646\u0627 \u0646\u062D\u0631\u0651\u0631 \u0627\u0644\u0645\u0633\u062A\u0642\u0628\u0644 \u0645\u0646 \u062B\u0642\u0644\u0647.",
    "\u0627\u0644\u062A\u0639\u0628 \u0627\u0644\u062C\u0645\u064A\u0644 \u0647\u0648 \u0627\u0644\u0630\u064A \u064A\u062A\u0631\u0643\u0643 \u0622\u062E\u0631 \u0627\u0644\u064A\u0648\u0645 \u0648\u0642\u062F \u0641\u0639\u0644\u062A\u064E \u0634\u064A\u0626\u0627\u064B \u064A\u0633\u062A\u062D\u0642.",
    "\u0627\u0644\u0642\u0647\u0648\u0629 \u0648\u0627\u0644\u0643\u062A\u0627\u0628 \u0648\u0627\u0644\u0645\u0637\u0631: \u062B\u0644\u0627\u062B\u0629 \u0623\u0634\u064A\u0627\u0621 \u062A\u062C\u0639\u0644 \u0627\u0644\u0628\u0637\u0621 \u0641\u0636\u064A\u0644\u0629.",
    "\u0627\u0644\u0623\u0635\u062F\u0642\u0627\u0621 \u0627\u0644\u062D\u0642\u064A\u0642\u064A\u0648\u0646 \u0647\u0645 \u0645\u0646 \u064A\u062A\u0630\u0643\u0631\u0648\u0646 \u062A\u0641\u0627\u0635\u064A\u0644\u0643 \u0627\u0644\u0635\u063A\u064A\u0631\u0629 \u0642\u0628\u0644 \u0625\u0646\u062C\u0627\u0632\u0627\u062A\u0643 \u0627\u0644\u0643\u0628\u064A\u0631\u0629.",
    "\u064A\u062D\u062A\u0627\u062C \u0627\u0644\u062D\u0644\u0645 \u0625\u0644\u0649 \u0627\u0644\u0642\u0644\u064A\u0644 \u0645\u0646 \u0627\u0644\u0634\u062C\u0627\u0639\u0629 \u0644\u064A\u0648\u0644\u062F\u060C \u0648\u0625\u0644\u0649 \u0627\u0644\u0643\u062B\u064A\u0631 \u0645\u0646\u0647\u0627 \u0644\u064A\u0643\u0628\u0631.",
    "\u0627\u0644\u0633\u0624\u0627\u0644 \u0627\u0644\u0630\u064A \u062A\u062A\u062C\u0646\u0651\u0628\u0647 \u063A\u0627\u0644\u0628\u0627\u064B \u0647\u0648 \u0627\u0644\u0633\u0624\u0627\u0644 \u0627\u0644\u0630\u064A \u062A\u062D\u062A\u0627\u062C \u0625\u0644\u0649 \u0637\u0631\u062D\u0647 \u0623\u0643\u062B\u0631 \u0645\u0646 \u063A\u064A\u0631\u0647.",
    "\u0645\u0627 \u0623\u062C\u0645\u0644 \u0623\u0646 \u062A\u062C\u062F \u0641\u064A \u0635\u0641\u062D\u0629 \u0642\u062F\u064A\u0645\u0629 \u062C\u0645\u0644\u0629 \u062A\u0634\u0639\u0631 \u0623\u0646\u0647\u0627 \u0643\u064F\u062A\u0628\u062A \u0644\u0643 \u0627\u0644\u064A\u0648\u0645!",
    "\u0627\u0644\u062A\u0648\u0627\u0636\u0639 \u0644\u064A\u0633 \u0623\u0646 \u062A\u0642\u0644\u0651\u0644 \u0645\u0646 \u0642\u062F\u0631\u0643\u060C \u0628\u0644 \u0623\u0646 \u062A\u062F\u0631\u0643 \u0623\u0646 \u0623\u0645\u0627\u0645\u0643 \u0627\u0644\u0643\u062B\u064A\u0631 \u0644\u062A\u062A\u0639\u0644\u0645\u0647.",
    "\u0627\u0644\u0645\u062F\u0646 \u062A\u062A\u0634\u0627\u0628\u0647 \u0641\u064A \u0623\u0628\u0646\u064A\u062A\u0647\u0627\u060C \u0648\u062A\u062E\u062A\u0644\u0641 \u0641\u064A \u0627\u0644\u062D\u0643\u0627\u064A\u0627\u062A \u0627\u0644\u062A\u064A \u064A\u062D\u0645\u0644\u0647\u0627 \u0633\u0643\u0627\u0646\u0647\u0627.",
    "\u062D\u0627\u0648\u0644 \u0623\u0646 \u062A\u0643\u0648\u0646 \u0627\u0644\u064A\u0648\u0645 \u0623\u0641\u0636\u0644 \u0642\u0644\u064A\u0644\u0627\u064B \u0645\u0646 \u0623\u0645\u0633\u0643\u060C \u0644\u0627 \u0623\u0641\u0636\u0644 \u0645\u0646 \u0627\u0644\u062C\u0645\u064A\u0639.",
    "\u0627\u0644\u0627\u0646\u062A\u0628\u0627\u0647 \u0625\u0644\u0649 \u0627\u0644\u062A\u0641\u0627\u0635\u064A\u0644 \u0627\u0644\u0635\u063A\u064A\u0631\u0629 \u0623\u0642\u0635\u0631 \u0627\u0644\u0637\u0631\u0642 \u0625\u0644\u0649 \u0627\u0644\u0627\u0645\u062A\u0646\u0627\u0646."
  ];
  const COMMENT_FALLBACKS = [
    "\u0641\u0643\u0631\u0629 \u062A\u0633\u062A\u062D\u0642 \u0627\u0644\u062A\u0623\u0645\u0644\u060C \u0634\u0643\u0631\u0627\u064B \u0639\u0644\u0649 \u0627\u0644\u0645\u0634\u0627\u0631\u0643\u0629.",
    "\u0643\u0644\u0627\u0645 \u062C\u0645\u064A\u0644 \u0648\u0635\u0627\u062F\u0642\u060C \u0623\u062D\u0633\u0646\u062A \u0627\u0644\u062A\u0639\u0628\u064A\u0631 \u0639\u0646\u0647.",
    "\u0647\u0630\u0627 \u0628\u0627\u0644\u0636\u0628\u0637 \u0645\u0627 \u0643\u0646\u062A \u0623\u0641\u0643\u0631 \u0641\u064A\u0647 \u0645\u0624\u062E\u0631\u0627\u064B\u060C \u0634\u0643\u0631\u0627\u064B \u0644\u0647\u0630\u0647 \u0627\u0644\u0625\u0636\u0627\u0641\u0629.",
    "\u0632\u0627\u0648\u064A\u0629 \u0645\u062E\u062A\u0644\u0641\u0629 \u0648\u0645\u0644\u0647\u0645\u0629\u060C \u0623\u0639\u062C\u0628\u062A\u0646\u064A \u0637\u0631\u064A\u0642\u0629 \u0637\u0631\u062D\u0647\u0627.",
    "\u0643\u062A\u0627\u0628\u0629 \u0631\u0627\u0642\u064A\u0629\u060C \u0627\u0633\u062A\u0645\u0631 \u0628\u0647\u0630\u0627 \u0627\u0644\u0645\u0633\u062A\u0648\u0649.",
    "\u0646\u0642\u0637\u0629 \u0645\u0647\u0645\u0629 \u0641\u0639\u0644\u0627\u064B \u062A\u0633\u062A\u062D\u0642 \u0627\u0644\u062A\u0648\u0642\u0641 \u0639\u0646\u062F\u0647\u0627.",
    "\u0623\u0633\u0644\u0648\u0628 \u062C\u0645\u064A\u0644 \u0641\u064A \u0627\u0644\u0637\u0631\u062D\u060C \u0634\u0643\u0631\u0627\u064B \u0644\u0647\u0630\u0647 \u0627\u0644\u0645\u0634\u0627\u0631\u0643\u0629.",
    "\u0647\u0630\u0627 \u064A\u0644\u0627\u0645\u0633 \u062A\u062C\u0631\u0628\u0629 \u0643\u062B\u064A\u0631\u064A\u0646 \u0645\u0646\u0627 \u0628\u0635\u0631\u0627\u062D\u0629.",
    "\u0639\u0628\u0627\u0631\u0629 \u0623\u0639\u0627\u062F\u062A\u0646\u064A \u0625\u0644\u0649 \u0627\u0644\u062A\u0641\u0643\u064A\u0631 \u0641\u064A \u0623\u0645\u0648\u0631 \u0643\u0646\u062A \u0623\u0645\u0631\u0651 \u0628\u0647\u0627 \u0633\u0631\u064A\u0639\u0627\u064B.",
    "\u0623\u0639\u062C\u0628\u0646\u064A \u0647\u062F\u0648\u0621 \u0627\u0644\u0637\u0631\u062D \u0648\u0639\u0645\u0642 \u0627\u0644\u0641\u0643\u0631\u0629 \u0641\u064A \u0622\u0646 \u0648\u0627\u062D\u062F.",
    "\u062C\u0645\u064A\u0644 \u0623\u0646 \u0646\u062C\u062F \u0645\u0646 \u064A\u0643\u062A\u0628 \u0628\u0647\u0630\u0647 \u0627\u0644\u0628\u0633\u0627\u0637\u0629 \u0627\u0644\u0635\u0627\u062F\u0642\u0629.",
    "\u0642\u0631\u0623\u062A\u0647\u0627 \u0645\u0631\u062A\u064A\u0646\u060C \u0648\u0641\u064A \u0643\u0644 \u0645\u0631\u0629 \u0648\u062C\u062F\u062A \u0645\u0639\u0646\u0649 \u062C\u062F\u064A\u062F\u0627\u064B.",
    "\u0634\u0643\u0631\u0627\u064B \u0639\u0644\u0649 \u0647\u0630\u0647 \u0627\u0644\u0627\u0644\u062A\u0641\u0627\u062A\u0629 \u0627\u0644\u062A\u064A \u062A\u0633\u062A\u062D\u0642 \u0623\u0646 \u062A\u064F\u0642\u0627\u0644.",
    "\u0641\u0643\u0631\u0629 \u0628\u0633\u064A\u0637\u0629 \u0644\u0643\u0646\u0647\u0627 \u062A\u062D\u0645\u0644 \u0623\u062B\u0631\u0627\u064B \u0643\u0628\u064A\u0631\u0627\u064B\u060C \u062F\u0645\u062A\u064E \u0645\u0628\u062F\u0639\u0627\u064B.",
    "\u0647\u0630\u0627 \u0627\u0644\u0646\u0648\u0639 \u0645\u0646 \u0627\u0644\u0643\u062A\u0627\u0628\u0629 \u0647\u0648 \u0645\u0627 \u0646\u062D\u062A\u0627\u062C\u0647 \u0641\u0639\u0644\u0627\u064B.",
    "\u0648\u0635\u0644\u062A\u0646\u064A \u0627\u0644\u0641\u0643\u0631\u0629 \u0628\u0648\u0636\u0648\u062D\u060C \u0648\u0623\u0633\u0644\u0648\u0628\u0643 \u0645\u0645\u062A\u0639 \u0644\u0644\u0642\u0631\u0627\u0621\u0629.",
    "\u0645\u0627 \u0623\u062D\u0648\u062C\u0646\u0627 \u0625\u0644\u0649 \u0647\u0630\u0627 \u0627\u0644\u062A\u0630\u0643\u064A\u0631 \u0641\u064A \u0632\u062D\u0645\u0629 \u0623\u064A\u0627\u0645\u0646\u0627.",
    "\u0637\u0631\u062D \u0645\u062E\u062A\u0644\u0641 \u064A\u0633\u062A\u062D\u0642 \u0627\u0644\u0645\u062A\u0627\u0628\u0639\u0629\u060C \u0628\u0627\u0646\u062A\u0638\u0627\u0631 \u0627\u0644\u0645\u0632\u064A\u062F.",
    "\u0643\u0644\u0645\u0627\u062A \u062E\u0641\u064A\u0641\u0629 \u0639\u0644\u0649 \u0627\u0644\u0644\u0633\u0627\u0646 \u0648\u062B\u0642\u064A\u0644\u0629 \u0641\u064A \u0627\u0644\u0645\u0639\u0646\u0649.",
    "\u0623\u062D\u0628\u0628\u062A \u0627\u0644\u0632\u0627\u0648\u064A\u0629 \u0627\u0644\u062A\u064A \u0646\u0638\u0631\u062A\u064E \u0645\u0646\u0647\u0627 \u0625\u0644\u0649 \u0627\u0644\u0645\u0648\u0636\u0648\u0639.",
    "\u062A\u0623\u0645\u0644 \u0631\u0627\u0642\u064D\u060C \u0623\u0636\u0627\u0641 \u0644\u064A \u0634\u064A\u0626\u0627\u064B \u0627\u0644\u064A\u0648\u0645.",
    "\u0646\u0635\u064C\u0651 \u064A\u0633\u062A\u062D\u0642 \u0623\u0646 \u064A\u064F\u062D\u0641\u0638 \u0648\u064A\u064F\u0631\u062C\u0639 \u0625\u0644\u064A\u0647 \u0644\u0627\u062D\u0642\u0627\u064B.",
    "\u0623\u0635\u0628\u062A\u064E \u0641\u064A \u0627\u062E\u062A\u064A\u0627\u0631 \u0627\u0644\u0643\u0644\u0645\u0627\u062A\u060C \u0641\u062C\u0627\u0621 \u0627\u0644\u0645\u0639\u0646\u0649 \u0648\u0627\u0636\u062D\u0627\u064B.",
    "\u0645\u0642\u0627\u0631\u0628\u0629 \u0647\u0627\u062F\u0626\u0629 \u0644\u0645\u0648\u0636\u0648\u0639 \u064A\u0634\u063A\u0644 \u0627\u0644\u0643\u062B\u064A\u0631\u064A\u0646\u060C \u0634\u0643\u0631\u0627\u064B \u0644\u0643."
  ];
  function pickVariedFallback(pool, recentTexts, getText) {
    const available = pool.filter((item) => !isNearDuplicateOfRecent(getText(item), recentTexts));
    if (available.length === 0) return null;
    return available[Math.floor(Math.random() * available.length)];
  }
  function pickRandom(items, fallback) {
    return items.length > 0 ? items[Math.floor(Math.random() * items.length)] : fallback;
  }
  const TWEET_ANGLES = [
    "\u062E\u0627\u0637\u0631\u0629 \u0634\u062E\u0635\u064A\u0629 \u0628\u0635\u064A\u063A\u0629 \u0627\u0644\u0645\u062A\u0643\u0644\u0645",
    "\u0633\u0624\u0627\u0644 \u062A\u0623\u0645\u0644\u064A \u0645\u0641\u062A\u0648\u062D",
    "\u062D\u0643\u0645\u0629 \u0642\u0635\u064A\u0631\u0629 \u0645\u0643\u062B\u0651\u0641\u0629",
    "\u0645\u0634\u0647\u062F \u064A\u0648\u0645\u064A \u0628\u0633\u064A\u0637 \u064A\u062D\u0645\u0644 \u0645\u0639\u0646\u0649",
    "\u0645\u0641\u0627\u0631\u0642\u0629 \u0644\u0637\u064A\u0641\u0629 \u0623\u0648 \u062A\u0646\u0627\u0642\u0636 \u0638\u0631\u064A\u0641",
    "\u062A\u0634\u0628\u064A\u0647 \u0623\u062F\u0628\u064A \u062C\u062F\u064A\u062F",
    "\u0646\u0635\u064A\u062D\u0629 \u0647\u0627\u062F\u0626\u0629 \u0644\u0644\u0642\u0631\u0651\u0627\u0621",
    "\u0630\u0643\u0631\u0649 \u0623\u0648 \u062D\u0646\u064A\u0646",
    "\u0645\u0644\u0627\u062D\u0638\u0629 \u0639\u0646 \u0627\u0644\u0642\u0631\u0627\u0621\u0629 \u0648\u0627\u0644\u0643\u062A\u0627\u0628\u0629",
    "\u062A\u062D\u062F\u064D\u0651 \u0623\u0648 \u062F\u0639\u0648\u0629 \u0644\u0644\u062A\u062C\u0631\u0628\u0629"
  ];
  const ARTICLE_ANGLES = [
    "\u062A\u062D\u0644\u064A\u0644 \u0647\u0627\u062F\u0626 \u0645\u0639 \u0623\u0645\u062B\u0644\u0629 \u0645\u0646 \u0627\u0644\u062D\u064A\u0627\u0629",
    "\u0645\u0642\u0627\u0631\u0646\u0629 \u0628\u064A\u0646 \u0641\u0643\u0631\u062A\u064A\u0646 \u0645\u062A\u0642\u0627\u0628\u0644\u062A\u064A\u0646",
    "\u062D\u0643\u0627\u064A\u0629 \u0642\u0635\u064A\u0631\u0629 \u062A\u062A\u062D\u0648\u0644 \u0625\u0644\u0649 \u0641\u0643\u0631\u0629",
    "\u0623\u0633\u0626\u0644\u0629 \u0648\u0623\u062C\u0648\u0628\u0629 \u0645\u062A\u0633\u0644\u0633\u0644\u0629",
    "\u062F\u0644\u064A\u0644 \u0639\u0645\u0644\u064A \u0645\u0646 \u062E\u0637\u0648\u0627\u062A \u0648\u0627\u0636\u062D\u0629",
    "\u0642\u0631\u0627\u0621\u0629 \u062A\u0627\u0631\u064A\u062E\u064A\u0629 \u0645\u0648\u062C\u0632\u0629 \u0648\u0645\u0627 \u0646\u062A\u0639\u0644\u0645\u0647 \u0645\u0646\u0647\u0627",
    "\u062A\u0623\u0645\u0644 \u0634\u062E\u0635\u064A \u0628\u0623\u0633\u0644\u0648\u0628 \u0633\u0631\u062F\u064A"
  ];
  function requireBotsCronSecret(req, res) {
    const expected = process.env.BOTS_CRON_SECRET;
    if (!expected) {
      res.status(503).json({
        error: "not_configured",
        message: "\u0644\u0645 \u064A\u064F\u0636\u0628\u0637 BOTS_CRON_SECRET \u0639\u0644\u0649 \u0627\u0644\u062E\u0627\u062F\u0645 \u2014 \u0646\u0638\u0627\u0645 \u0627\u0644\u0628\u0648\u062A\u0627\u062A \u063A\u064A\u0631 \u0645\u0641\u0639\u064E\u0651\u0644 \u0628\u0639\u062F."
      });
      return false;
    }
    const provided = req.headers["x-bots-cron-secret"];
    if (provided !== expected) {
      res.status(403).json({ error: "forbidden", message: "\u0645\u0641\u062A\u0627\u062D \u062A\u0634\u063A\u064A\u0644 \u0627\u0644\u0628\u0648\u062A\u0627\u062A \u063A\u064A\u0631 \u0635\u062D\u064A\u062D." });
      return false;
    }
    return true;
  }
  async function requireAdminCaller(req, res) {
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const db = getAdminDb();
      const callerSnap = await db.collection("users").doc(uid).get();
      const callerData = callerSnap.exists ? callerSnap.data() : {};
      const isAdminCaller = callerData.role === "admin" || String(callerData.email || "").toLowerCase() === "brnardtsho@gmail.com";
      if (!isAdminCaller) {
        res.status(403).json({ error: "forbidden", message: "\u0647\u0630\u0627 \u0627\u0644\u0625\u062C\u0631\u0627\u0621 \u0645\u062E\u0635\u0635 \u0644\u0625\u062F\u0627\u0631\u0629 \u0627\u0644\u0645\u0646\u0635\u0629 \u0641\u0642\u0637." });
        return null;
      }
      return uid;
    } catch (err) {
      if (err?.message === "missing_auth_token") {
        res.status(401).json({ error: "auth_required", message: "\u064A\u062A\u0637\u0644\u0628 \u0647\u0630\u0627 \u0627\u0644\u0625\u062C\u0631\u0627\u0621 \u062A\u0633\u062C\u064A\u0644 \u0627\u0644\u062F\u062E\u0648\u0644 \u0623\u0648\u0644\u0627\u064B." });
      } else {
        res.status(500).json({ error: "auth_check_failed", message: "\u062A\u0639\u0630\u0631 \u0627\u0644\u062A\u062D\u0642\u0642 \u0645\u0646 \u0627\u0644\u0635\u0644\u0627\u062D\u064A\u0629." });
      }
      return null;
    }
  }
  app2.post("/api/admin/bots/seed", async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: "not_configured", message: "\u0627\u0644\u062E\u062F\u0645\u0629 \u063A\u064A\u0631 \u0645\u0647\u064A\u0623\u0629 \u0639\u0644\u0649 \u0627\u0644\u062E\u0627\u062F\u0645 \u062D\u0627\u0644\u064A\u0627\u064B." });
    }
    if (!await requireAdminCaller(req, res)) return;
    try {
      const db = getAdminDb();
      const nowIso = (/* @__PURE__ */ new Date()).toISOString();
      let created = 0;
      let alreadyExisted = 0;
      for (const persona of BOT_PERSONAS) {
        const ref = db.collection("users").doc(persona.id);
        const snap = await ref.get();
        if (snap.exists) {
          alreadyExisted++;
          continue;
        }
        await ref.set({
          id: persona.id,
          email: `${persona.username}@bots.literium.internal`,
          fullName: persona.fullName,
          username: persona.username,
          avatarUrl: `https://api.dicebear.com/9.x/avataaars/svg?seed=${encodeURIComponent(persona.username)}`,
          role: "writer",
          bio: persona.bio,
          isBot: true,
          isVerified: false,
          isKycVerified: false,
          isBanned: false,
          followersCount: 0,
          followingCount: 0,
          articlesCount: 0,
          totalViews: 0,
          walletBalance: 0,
          availableBalance: 0,
          pendingEarnings: 0,
          lifetimeEarnings: 0,
          joinedDate: nowIso,
          createdAt: nowIso
        });
        created++;
      }
      res.json({ success: true, created, alreadyExisted, total: BOT_PERSONAS.length });
    } catch (err) {
      console.error("Bot seed error:", err?.message || err);
      res.status(500).json({ error: "seed_failed", message: "\u062A\u0639\u0630\u0631 \u0625\u0646\u0634\u0627\u0621 \u062D\u0633\u0627\u0628\u0627\u062A \u0627\u0644\u0628\u0648\u062A\u0627\u062A." });
    }
  });
  function isLikelyValidBotText(text, minLength = 12) {
    const trimmed = text.trim();
    if (trimmed.length < minLength) return false;
    if (/^[\p{P}\p{S}]/u.test(trimmed)) return false;
    const arabicChars = (trimmed.match(/[؀-ۿ]/g) || []).length;
    return arabicChars / trimmed.length >= 0.4;
  }
  app2.post("/api/bots/run-daily-cycle", async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: "not_configured", message: "\u0627\u0644\u062E\u062F\u0645\u0629 \u063A\u064A\u0631 \u0645\u0647\u064A\u0623\u0629 \u0639\u0644\u0649 \u0627\u0644\u062E\u0627\u062F\u0645 \u062D\u0627\u0644\u064A\u0627\u064B." });
    }
    if (!requireBotsCronSecret(req, res)) return;
    try {
      const db = getAdminDb();
      const settingsSnap = await db.collection("settings").doc("publishingBots").get();
      const enabled = settingsSnap.exists && settingsSnap.data()?.enabled === true;
      if (!enabled) {
        return res.json({ success: true, skipped: true, reason: "bots_disabled" });
      }
      const botsSnap = await db.collection("users").where("isBot", "==", true).get();
      const bots = botsSnap.docs.map((d) => ({ id: d.id, ...d.data() }));
      if (bots.length === 0) {
        return res.json({ success: true, skipped: true, reason: "no_bots_seeded" });
      }
      const todayKey = (/* @__PURE__ */ new Date()).toISOString().slice(0, 10);
      const stateRef = db.collection("botRunState").doc("state");
      const stateSnap = await stateRef.get();
      const state = stateSnap.exists ? stateSnap.data() : { articleRotationIndex: 0 };
      const postedToday = state.postedDate === todayKey && Array.isArray(state.postedBotIds) ? state.postedBotIds : [];
      const startIndex = (state.articleRotationIndex || 0) % bots.length;
      let pickedIndex = -1;
      for (let i = 0; i < bots.length; i++) {
        const idx = (startIndex + i) % bots.length;
        if (!postedToday.includes(bots[idx].id)) {
          pickedIndex = idx;
          break;
        }
      }
      if (pickedIndex === -1) {
        return res.json({ success: true, skipped: true, reason: "all_bots_posted_today" });
      }
      const client = getGeminiClient();
      const articleBot = bots[pickedIndex];
      const tweetBot = articleBot;
      const articleTopic = pickRandom(articleBot.topics || [], "general");
      const articleAngle = pickRandom(ARTICLE_ANGLES, ARTICLE_ANGLES[0]);
      const nowIso = (/* @__PURE__ */ new Date()).toISOString();
      const activityLog = [];
      const [recentArticleTitles, recentTweetTexts, recentArticleComments, recentTweetComments] = await Promise.all([
        fetchRecentBotTexts(db, "articles", "writerId", "title", "publishedAt", 120),
        fetchRecentBotTexts(db, "tweets", "authorId", "content", "createdAt", 200),
        fetchRecentBotTexts(db, "comments", "userId", "content", "createdAt", 80),
        fetchRecentBotTexts(db, "tweetComments", "userId", "content", "createdAt", 80)
      ]);
      const recentCommentTexts = [...recentArticleComments, ...recentTweetComments];
      let articleTitle = "";
      let articleContent = "";
      let seoDescription = "";
      let seoKeywords = [];
      if (client) {
        const avoidTitlesBlock = recentArticleTitles.length > 0 ? `

\u062A\u062C\u0646\u0651\u0628 \u062A\u0645\u0627\u0645\u0627\u064B \u0623\u064A \u062A\u0634\u0627\u0628\u0647 \u0641\u064A \u0627\u0644\u0641\u0643\u0631\u0629 \u0623\u0648 \u0627\u0644\u0639\u0646\u0648\u0627\u0646 \u0645\u0639 \u0647\u0630\u0647 \u0627\u0644\u0645\u0642\u0627\u0644\u0627\u062A \u0627\u0644\u0645\u0646\u0634\u0648\u0631\u0629 \u0645\u0624\u062E\u0631\u0627\u064B \u0639\u0644\u0649 \u0646\u0641\u0633 \u0627\u0644\u0645\u0646\u0635\u0629\u060C \u0648\u0627\u062E\u062A\u0631 \u0632\u0627\u0648\u064A\u0629 \u0645\u062E\u062A\u0644\u0641\u0629 \u062C\u0648\u0647\u0631\u064A\u0627\u064B \u0639\u0646\u0647\u0627 \u0643\u0644\u0647\u0627:
${recentArticleTitles.slice(0, 12).map((t) => `- ${t}`).join("\n")}` : "";
        const prompt = `\u0623\u0646\u062A \u062E\u0628\u064A\u0631 SEO \u0648\u0645\u062D\u062A\u0648\u0649 \u0639\u0631\u0628\u064A. \u0627\u0643\u062A\u0628 \u0645\u0642\u0627\u0644\u0627\u064B \u063A\u0646\u064A\u0627\u064B \u0648\u0639\u0645\u064A\u0642\u0627\u064B \u0628\u0627\u0644\u0641\u0635\u062D\u0649 \u0641\u064A \u0642\u0633\u0645 (${articleTopic}) \u0628\u0623\u0633\u0644\u0648\u0628: ${articleAngle}\u060C \u0644\u0627 \u064A\u0642\u0644 \u0639\u0646 550 \u0643\u0644\u0645\u0629\u060C \u0628\u0623\u0633\u0644\u0648\u0628 \u0631\u0627\u0642\u064D \u0648\u0645\u062A\u0631\u0627\u0628\u0637\u060C \u0648\u0645\u064F\u062D\u0633\u064E\u0651\u0646 \u0644\u0645\u062D\u0631\u0643\u0627\u062A \u0627\u0644\u0628\u062D\u062B \u0628\u062D\u064A\u062B \u062A\u062A\u0643\u0631\u0631 \u0643\u0644\u0645\u0627\u062A\u0647 \u0627\u0644\u0645\u0641\u062A\u0627\u062D\u064A\u0629 \u062F\u0627\u062E\u0644 \u0627\u0644\u0646\u0635 \u0628\u0634\u0643\u0644 \u0637\u0628\u064A\u0639\u064A \u0648\u0633\u0644\u0633 \u062F\u0648\u0646 \u0623\u064A \u062D\u0634\u0648 \u0623\u0648 \u062A\u0643\u0631\u0627\u0631 \u0645\u0635\u0637\u0646\u0639.${avoidTitlesBlock}

\u0627\u062A\u0628\u0639 \u0647\u0630\u0627 \u0627\u0644\u0634\u0643\u0644 \u0628\u0627\u0644\u0636\u0628\u0637 \u0641\u064A \u0628\u062F\u0627\u064A\u0629 \u0631\u062F\u0643 (\u0643\u0644 \u0639\u0646\u0635\u0631 \u0641\u064A \u0633\u0637\u0631 \u0645\u0633\u062A\u0642\u0644):
\u0627\u0644\u0643\u0644\u0645\u0627\u062A \u0627\u0644\u0645\u0641\u062A\u0627\u062D\u064A\u0629: <5 \u0643\u0644\u0645\u0627\u062A \u0623\u0648 \u0639\u0628\u0627\u0631\u0627\u062A \u0645\u0641\u062A\u0627\u062D\u064A\u0629 \u062D\u0642\u064A\u0642\u064A\u0629 \u064A\u0628\u062D\u062B \u0639\u0646\u0647\u0627 \u0627\u0644\u0646\u0627\u0633 \u0641\u0639\u0644\u064A\u0627\u064B \u062D\u0648\u0644 \u0647\u0630\u0627 \u0627\u0644\u0645\u0648\u0636\u0648\u0639\u060C \u0645\u0641\u0635\u0648\u0644\u0629 \u0628\u0641\u0648\u0627\u0635\u0644>
\u0627\u0644\u0639\u0646\u0648\u0627\u0646: <\u0639\u0646\u0648\u0627\u0646 \u062C\u0630\u0627\u0628 \u0644\u0627 \u064A\u062A\u062C\u0627\u0648\u0632 65 \u062D\u0631\u0641\u0627\u064B\u060C \u064A\u062A\u0636\u0645\u0646 \u0627\u0644\u0643\u0644\u0645\u0629 \u0627\u0644\u0645\u0641\u062A\u0627\u062D\u064A\u0629 \u0627\u0644\u0631\u0626\u064A\u0633\u064A\u0629 \u0628\u0634\u0643\u0644 \u0637\u0628\u064A\u0639\u064A>
\u0627\u0644\u0648\u0635\u0641: <\u0648\u0635\u0641 \u062A\u0639\u0631\u064A\u0641\u064A (meta description) \u0628\u064A\u0646 120 \u0648160 \u062D\u0631\u0641\u0627\u064B\u060C \u064A\u062A\u0636\u0645\u0646 \u0627\u0644\u0643\u0644\u0645\u0629 \u0627\u0644\u0645\u0641\u062A\u0627\u062D\u064A\u0629 \u0627\u0644\u0631\u0626\u064A\u0633\u064A\u0629\u060C \u0648\u064A\u064F\u062D\u0641\u0651\u0632 \u0639\u0644\u0649 \u0627\u0644\u0646\u0642\u0631>
\u062B\u0645 \u0627\u0643\u062A\u0628 \u0633\u0637\u0631 "---" \u0648\u062D\u062F\u0647\u060C \u062B\u0645 \u0645\u062D\u062A\u0648\u0649 \u0627\u0644\u0645\u0642\u0627\u0644 \u0643\u0627\u0645\u0644\u0627\u064B \u0628\u0639\u062F\u0647 \u0645\u0642\u0633\u0651\u0645\u0627\u064B \u0644\u0641\u0642\u0631\u0627\u062A \u0648\u0627\u0636\u062D\u0629.`;
        try {
          const response = await client.models.generateContent({
            model: "gemini-3.7-flash",
            contents: prompt,
            config: { maxOutputTokens: 2200 }
          });
          const raw = response.text || "";
          const splitIdx = raw.search(/\n-{3,}\n/);
          const headerBlock = splitIdx >= 0 ? raw.slice(0, splitIdx) : "";
          const bodyBlock = splitIdx >= 0 ? raw.slice(splitIdx).replace(/^\n-{3,}\n/, "") : raw;
          for (const line of headerBlock.split("\n")) {
            const trimmed = line.trim();
            if (/^الكلمات المفتاحية:/i.test(trimmed)) {
              seoKeywords = trimmed.replace(/^الكلمات المفتاحية:\s*/i, "").split(/[,،]/).map((k) => k.trim()).filter(Boolean).slice(0, 6);
            } else if (/^العنوان:/i.test(trimmed)) {
              articleTitle = trimmed.replace(/^العنوان:\s*/i, "").trim();
            } else if (/^الوصف:/i.test(trimmed)) {
              seoDescription = trimmed.replace(/^الوصف:\s*/i, "").trim();
            }
          }
          const candidateContent = bodyBlock.trim() || raw.trim();
          articleContent = isLikelyValidBotText(candidateContent, 100) ? candidateContent : "";
          articleTitle = isLikelyValidBotText(articleTitle, 4) ? articleTitle : "";
          if (articleContent && isNearDuplicateOfRecent(articleTitle, recentArticleTitles)) {
            articleContent = "";
            articleTitle = "";
          }
        } catch (genErr) {
          console.error("Bot article Gemini generation failed, using fallback:", genErr?.message || genErr);
        }
      }
      if (!articleContent) {
        const fallback = pickVariedFallback(ARTICLE_FALLBACKS, recentArticleTitles, (f) => f.title);
        if (fallback) {
          articleTitle = fallback.title;
          articleContent = fallback.content;
        }
      }
      let articleId = null;
      if (articleContent) {
        if (seoKeywords.length === 0) seoKeywords = [articleTopic];
        if (!seoDescription) seoDescription = articleContent.slice(0, 150);
        articleId = `bot_article_${Date.now()}`;
        const articleData = {
          id: articleId,
          writerId: articleBot.id,
          writerName: articleBot.fullName,
          writerUsername: articleBot.username,
          writerAvatar: articleBot.avatarUrl,
          writerIsVerified: false,
          title: articleTitle,
          slug: `article-${articleId}`,
          description: seoDescription,
          content: articleContent,
          featuredImage: `https://picsum.photos/seed/${articleId}/1200/630`,
          category: articleTopic,
          isLocked: false,
          readingTimeMinutes: Math.max(1, Math.round(articleContent.split(/\s+/).length / 200)),
          status: "published",
          viewsCount: 0,
          likesCount: 0,
          sharesCount: 0,
          commentsCount: 0,
          purchasesCount: 0,
          rating: 0,
          ratingsCount: 0,
          ratingsSum: 0,
          revenueFromAds: 0,
          revenueFromSales: 0,
          totalRevenue: 0,
          publishedAt: nowIso,
          tags: seoKeywords
        };
        await db.collection("articles").doc(articleId).set(articleData);
        activityLog.push({
          type: "article",
          botId: articleBot.id,
          botName: articleBot.fullName,
          targetId: articleId,
          targetType: "article",
          summary: articleTitle,
          createdAt: nowIso
        });
      }
      let tweetContent = "";
      if (client) {
        const tweetTopic = pickRandom(tweetBot.topics || [], "general");
        const tweetAngle = pickRandom(TWEET_ANGLES, TWEET_ANGLES[0]);
        const avoidTweetsBlock = recentTweetTexts.length > 0 ? `

\u062A\u062C\u0646\u0651\u0628 \u062A\u0645\u0627\u0645\u0627\u064B \u0623\u064A \u062A\u0634\u0627\u0628\u0647 \u0641\u064A \u0627\u0644\u0641\u0643\u0631\u0629 \u0623\u0648 \u0627\u0644\u0635\u064A\u0627\u063A\u0629 \u0645\u0639 \u0647\u0630\u0647 \u0627\u0644\u062A\u063A\u0631\u064A\u062F\u0627\u062A \u0627\u0644\u0645\u0646\u0634\u0648\u0631\u0629 \u0645\u0624\u062E\u0631\u0627\u064B \u0639\u0644\u0649 \u0646\u0641\u0633 \u0627\u0644\u0645\u0646\u0635\u0629:
${recentTweetTexts.slice(0, 12).map((t) => `- ${t}`).join("\n")}` : "";
        const prompt = `\u0627\u0643\u062A\u0628 \u062A\u063A\u0631\u064A\u062F\u0629 \u0642\u0635\u064A\u0631\u0629 (\u0623\u0642\u0644 \u0645\u0646 220 \u062D\u0631\u0641\u0627\u064B) \u0628\u0627\u0644\u0641\u0635\u062D\u0649\u060C \u0628\u0635\u064A\u063A\u0629: ${tweetAngle}\u060C \u062D\u0648\u0644 \u0645\u0648\u0636\u0648\u0639 (${tweetTopic})\u060C \u0628\u0644\u0627 \u0647\u0627\u0634\u062A\u0627\u063A\u0627\u062A \u0648\u0628\u0644\u0627 \u0639\u0644\u0627\u0645\u0627\u062A \u0627\u0642\u062A\u0628\u0627\u0633.${avoidTweetsBlock}`;
        try {
          const response = await client.models.generateContent({
            model: "gemini-3.7-flash",
            contents: prompt,
            config: { maxOutputTokens: 150 }
          });
          const candidateTweet = (response.text || "").trim().slice(0, 280);
          tweetContent = isLikelyValidBotText(candidateTweet) ? candidateTweet : "";
          if (tweetContent && isNearDuplicateOfRecent(tweetContent, recentTweetTexts)) {
            tweetContent = "";
          }
        } catch (genErr) {
          console.error("Bot tweet Gemini generation failed, using fallback:", genErr?.message || genErr);
        }
      }
      if (!tweetContent) {
        tweetContent = pickVariedFallback(TWEET_FALLBACKS, recentTweetTexts, (t) => t) || "";
      }
      let tweetId = null;
      if (tweetContent) {
        tweetId = `bot_tweet_${Date.now()}`;
        const tweetData = {
          id: tweetId,
          authorId: tweetBot.id,
          authorName: tweetBot.fullName,
          authorUsername: tweetBot.username,
          authorAvatar: tweetBot.avatarUrl,
          authorRole: "writer",
          content: tweetContent,
          likesCount: 0,
          commentsCount: 0,
          sharesCount: 0,
          createdAt: nowIso
        };
        await db.collection("tweets").doc(tweetId).set(tweetData);
        activityLog.push({
          type: "tweet",
          botId: tweetBot.id,
          botName: tweetBot.fullName,
          targetId: tweetId,
          targetType: "tweet",
          summary: tweetContent.slice(0, 80),
          createdAt: nowIso
        });
      }
      async function interactWith(targetId, targetType, authorBotId, content, topic) {
        const others = bots.filter((b) => b.id !== authorBotId);
        if (others.length === 0) return;
        const shuffled = [...others].sort(() => Math.random() - 0.5);
        const likers = shuffled.slice(0, Math.min(3, shuffled.length));
        const commenter = shuffled[0];
        const likesCollection = targetType === "article" ? "likes" : "tweetLikes";
        const likeFieldId = targetType === "article" ? "articleId" : "tweetId";
        for (const liker of likers) {
          const likeId = `${targetId}_${liker.id}`;
          await db.collection(likesCollection).doc(likeId).set({
            id: likeId,
            [likeFieldId]: targetId,
            userId: liker.id,
            createdAt: nowIso
          });
          activityLog.push({
            type: "like",
            botId: liker.id,
            botName: liker.fullName,
            targetId,
            targetType,
            summary: "",
            createdAt: nowIso
          });
        }
        await db.collection(targetType === "article" ? "articles" : "tweets").doc(targetId).update({ likesCount: FieldValue.increment(likers.length) });
        let commentText = "";
        if (client) {
          const avoidCommentsBlock = recentCommentTexts.length > 0 ? `

\u062A\u062C\u0646\u0651\u0628 \u0635\u064A\u0627\u063A\u0629 \u0642\u0631\u064A\u0628\u0629 \u0645\u0646 \u0647\u0630\u0647 \u0627\u0644\u062A\u0639\u0644\u064A\u0642\u0627\u062A \u0627\u0644\u0645\u0646\u0634\u0648\u0631\u0629 \u0645\u0624\u062E\u0631\u0627\u064B:
${recentCommentTexts.slice(0, 10).map((t) => `- ${t}`).join("\n")}` : "";
          const prompt = `\u0627\u0643\u062A\u0628 \u062A\u0639\u0644\u064A\u0642\u0627\u064B \u0642\u0635\u064A\u0631\u0627\u064B \u0648\u0637\u0628\u064A\u0639\u064A\u0627\u064B \u0628\u0627\u0644\u0641\u0635\u062D\u0649 (\u0633\u0637\u0631 \u0623\u0648 \u0633\u0637\u0631\u064A\u0646 \u0641\u0642\u0637) \u0643\u0631\u062F\u0629 \u0641\u0639\u0644 \u062D\u0642\u064A\u0642\u064A\u0629 \u0639\u0644\u0649 \u0627\u0644\u0645\u062D\u062A\u0648\u0649 \u0627\u0644\u062A\u0627\u0644\u064A \u062D\u0648\u0644 \u0645\u0648\u0636\u0648\u0639 (${topic}):
${content.slice(0, 400)}${avoidCommentsBlock}`;
          try {
            const response = await client.models.generateContent({
              model: "gemini-3.7-flash",
              contents: prompt,
              config: { maxOutputTokens: 120 }
            });
            const candidateComment = (response.text || "").trim();
            commentText = isLikelyValidBotText(candidateComment, 6) ? candidateComment : "";
            if (commentText && isNearDuplicateOfRecent(commentText, recentCommentTexts)) {
              commentText = "";
            }
          } catch (genErr) {
            console.error("Bot comment Gemini generation failed, using fallback:", genErr?.message || genErr);
          }
        }
        if (!commentText) {
          commentText = pickVariedFallback(COMMENT_FALLBACKS, recentCommentTexts, (t) => t) || "";
        }
        if (!commentText) return;
        const commentsCollection = targetType === "article" ? "comments" : "tweetComments";
        const commentTargetField = targetType === "article" ? "articleId" : "tweetId";
        const commentId = `bot_comment_${Date.now()}_${commenter.id}`;
        await db.collection(commentsCollection).doc(commentId).set({
          id: commentId,
          [commentTargetField]: targetId,
          userId: commenter.id,
          userName: commenter.fullName,
          userAvatar: commenter.avatarUrl,
          userRole: "writer",
          content: commentText,
          likesCount: 0,
          createdAt: nowIso,
          replies: []
        });
        await db.collection(targetType === "article" ? "articles" : "tweets").doc(targetId).update({ commentsCount: FieldValue.increment(1) });
        activityLog.push({
          type: "comment",
          botId: commenter.id,
          botName: commenter.fullName,
          targetId,
          targetType,
          summary: commentText.slice(0, 80),
          createdAt: nowIso
        });
      }
      if (articleId) await interactWith(articleId, "article", articleBot.id, articleContent, articleTopic);
      if (tweetId) await interactWith(tweetId, "tweet", tweetBot.id, tweetContent, tweetBot.topics && tweetBot.topics[0] || "general");
      await stateRef.set(
        {
          lastRunDate: todayKey,
          postedDate: todayKey,
          postedBotIds: [...postedToday, articleBot.id],
          articleRotationIndex: (pickedIndex + 1) % bots.length,
          updatedAt: nowIso
        },
        { merge: true }
      );
      const batch = db.batch();
      for (const entry of activityLog) {
        const ref = db.collection("botActivityLog").doc(`${Date.now()}_${Math.random().toString(36).slice(2, 8)}`);
        batch.set(ref, entry);
      }
      await batch.commit();
      res.json({ success: true, articleId, tweetId, interactions: activityLog.length });
    } catch (err) {
      console.error("Bot daily cycle error:", err?.message || err);
      res.status(500).json({ error: "cycle_failed", message: "\u062A\u0639\u0630\u0631 \u062A\u0646\u0641\u064A\u0630 \u062F\u0648\u0631\u0629 \u0627\u0644\u0628\u0648\u062A\u0627\u062A \u0627\u0644\u064A\u0648\u0645\u064A\u0629." });
    }
  });
  function requireNotificationsCronSecret(req, res) {
    const expected = process.env.NOTIFICATIONS_CRON_SECRET || process.env.BOTS_CRON_SECRET;
    if (!expected) {
      res.status(503).json({
        error: "not_configured",
        message: "\u0644\u0645 \u064A\u064F\u0636\u0628\u0637 NOTIFICATIONS_CRON_SECRET \u0639\u0644\u0649 \u0627\u0644\u062E\u0627\u062F\u0645 \u2014 \u0627\u0644\u062D\u0645\u0644\u0629 \u0627\u0644\u062A\u0631\u0648\u064A\u062C\u064A\u0629 \u063A\u064A\u0631 \u0645\u0641\u0639\u064E\u0651\u0644\u0629 \u0628\u0639\u062F."
      });
      return false;
    }
    const provided = req.headers["x-notifications-cron-secret"];
    if (provided !== expected) {
      res.status(403).json({ error: "forbidden", message: "\u0645\u0641\u062A\u0627\u062D \u062A\u0634\u063A\u064A\u0644 \u062D\u0645\u0644\u0629 \u0627\u0644\u0625\u0634\u0639\u0627\u0631\u0627\u062A \u063A\u064A\u0631 \u0635\u062D\u064A\u062D." });
      return false;
    }
    return true;
  }
  app2.post("/api/notifications/promotional-cycle", async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: "not_configured", message: "\u0627\u0644\u062E\u062F\u0645\u0629 \u063A\u064A\u0631 \u0645\u0647\u064A\u0623\u0629 \u0639\u0644\u0649 \u0627\u0644\u062E\u0627\u062F\u0645 \u062D\u0627\u0644\u064A\u0627\u064B." });
    }
    if (!requireNotificationsCronSecret(req, res)) return;
    try {
      const db = getAdminDb();
      const now = /* @__PURE__ */ new Date();
      const hour = now.getUTCHours();
      const isFriday = now.getUTCDay() === 5;
      const greeting = isFriday ? "\u062C\u0645\u0639\u0629 \u0645\u0628\u0627\u0631\u0643\u0629 \u{1F319}" : hour < 12 ? "\u0635\u0628\u0627\u062D \u0627\u0644\u062E\u064A\u0631 \u2600\uFE0F" : "\u0645\u0633\u0627\u0621 \u0627\u0644\u062E\u064A\u0631 \u{1F319}";
      const MIN_ABSENCE_MS = 2 * 24 * 60 * 60 * 1e3;
      const THROTTLE_MS = 18 * 60 * 60 * 1e3;
      const usersSnap = await db.collection("users").get();
      let sent = 0;
      let skippedNoTokens = 0;
      let skippedMuted = 0;
      let skippedRecentlyActive = 0;
      let skippedThrottled = 0;
      for (const userDoc of usersSnap.docs) {
        const user = userDoc.data();
        if (user.isBot) continue;
        const tokens = Array.isArray(user.fcmTokens) ? user.fcmTokens.filter((t) => typeof t === "string" && t.trim()) : [];
        if (tokens.length === 0) {
          skippedNoTokens++;
          continue;
        }
        const prefs = user.notificationPrefs || {};
        if (prefs.mutedAll === true || prefs.promotional === false) {
          skippedMuted++;
          continue;
        }
        const lastSeenAt = user.presence?.lastSeenAt;
        const absenceMs = lastSeenAt ? now.getTime() - new Date(lastSeenAt).getTime() : 0;
        if (!lastSeenAt || absenceMs < MIN_ABSENCE_MS) {
          skippedRecentlyActive++;
          continue;
        }
        const lastPromoAt = user.lastPromotionalPushAt;
        if (lastPromoAt && now.getTime() - new Date(lastPromoAt).getTime() < THROTTLE_MS) {
          skippedThrottled++;
          continue;
        }
        const absenceDays = Math.floor(absenceMs / (24 * 60 * 60 * 1e3));
        const body = absenceDays >= 7 ? `${greeting} \u2014 \u0645\u0631\u0651 \u0648\u0642\u062A \u0637\u0648\u064A\u0644! \u062A\u0639\u0627\u0644 \u0648\u0627\u0643\u062A\u0634\u0641 \u0643\u0644 \u0645\u0627 \u0641\u0627\u062A\u0643 \u0641\u064A \u0644\u064A\u062A\u064A\u0631\u064A\u0648\u0645.` : absenceDays >= 4 ? `${greeting} \u2014 \u0627\u0634\u062A\u0642\u0646\u0627 \u0644\u0643 \u0641\u064A \u0644\u064A\u062A\u064A\u0631\u064A\u0648\u0645! \u0627\u0644\u0643\u062B\u064A\u0631 \u0645\u0646 \u0627\u0644\u0645\u062D\u062A\u0648\u0649 \u0627\u0644\u062C\u062F\u064A\u062F \u0628\u0627\u0646\u062A\u0638\u0627\u0631\u0643.` : `${greeting}\u060C \u0623\u0635\u062F\u0642\u0627\u0624\u0643 \u0628\u0627\u0646\u062A\u0638\u0627\u0631\u0643 \u{1F970} \u0639\u062F \u0644\u062A\u0635\u0641\u062D \u0623\u062D\u062F\u062B \u0627\u0644\u0645\u0642\u0627\u0644\u0627\u062A \u0648\u0627\u0644\u062A\u063A\u0631\u064A\u062F\u0627\u062A.`;
        const result = await sendPushToUser(userDoc.id, "promotional", "\u0644\u064A\u062A\u064A\u0631\u064A\u0648\u0645 \u064A\u0641\u062A\u0642\u062F\u0643", body);
        await userDoc.ref.update({ lastPromotionalPushAt: now.toISOString() });
        if (result.sent > 0) sent++;
      }
      res.json({
        success: true,
        sent,
        skippedNoTokens,
        skippedMuted,
        skippedRecentlyActive,
        skippedThrottled,
        greeting
      });
    } catch (err) {
      console.error("Promotional notification cycle error:", err?.message || err);
      res.status(500).json({ error: "cycle_failed", message: "\u062A\u0639\u0630\u0631 \u062A\u0646\u0641\u064A\u0630 \u062D\u0645\u0644\u0629 \u0627\u0644\u0625\u0634\u0639\u0627\u0631\u0627\u062A \u0627\u0644\u062A\u0631\u0648\u064A\u062C\u064A\u0629." });
    }
  });
  app2.post("/api/ai/writing-assistant", async (req, res) => {
    try {
      const { action, text, title, category } = req.body;
      const quotaCheck = await consumeAuthenticatedAiQuota(req.headers.authorization);
      if (!quotaCheck.allowed) {
        if (quotaCheck.reason === "auth_required") return res.status(401).json({ error: "auth_required", message: "\u064A\u062A\u0637\u0644\u0628 \u0627\u0633\u062A\u062E\u062F\u0627\u0645 \u0623\u062F\u0648\u0627\u062A \u0627\u0644\u0643\u062A\u0627\u0628\u0629 \u0628\u0627\u0644\u0630\u0643\u0627\u0621 \u0627\u0644\u0627\u0635\u0637\u0646\u0627\u0639\u064A \u062A\u0633\u062C\u064A\u0644 \u0627\u0644\u062F\u062E\u0648\u0644 \u0623\u0648\u0644\u0627\u064B." });
        return res.status(429).json({ error: "quota_exceeded", message: `\u0644\u0642\u062F \u0627\u0633\u062A\u0646\u0641\u062F\u062A \u0627\u0644\u062D\u0635\u0629 \u0627\u0644\u0645\u062A\u0627\u062D\u0629 \u0641\u064A \u0628\u0627\u0642\u062A\u0643 \u0627\u0644\u062D\u0627\u0644\u064A\u0629. \u0631\u0627\u062C\u0639 \u062A\u0641\u0627\u0635\u064A\u0644 \u0628\u0627\u0642\u062A\u0643 \u0623\u0648 \u0642\u0645 \u0628\u0627\u0644\u062A\u0631\u0642\u064A\u0629 \u0644\u0644\u0645\u062A\u0627\u0628\u0639\u0629.` });
      }
      const generateSmartFallback = (actionType) => {
        if (actionType === "suggest_titles") {
          return `1. \u0623\u0637\u064A\u0627\u0641 \u0627\u0644\u0641\u0643\u0631\u0629: \u0623\u0628\u0639\u0627\u062F \u062C\u062F\u064A\u062F\u0629 \u0641\u064A \u0631\u062D\u0644\u0629 ${title || "\u0627\u0644\u0645\u0639\u0646\u0649"}
2. \u0645\u0627 \u0648\u0631\u0627\u0621 \u0627\u0644\u0633\u0637\u0648\u0631: \u062A\u0623\u0645\u0644\u0627\u062A \u0646\u0642\u062F\u064A\u0629 \u0645\u0639\u0627\u0635\u0631\u0629
3. \u0628\u0648\u0635\u0644\u0629 \u0627\u0644\u0643\u0644\u0645\u0629: \u0643\u064A\u0641 \u0646\u0639\u064A\u062F \u062A\u0634\u0643\u064A\u0644 \u0627\u0644\u0648\u0639\u064A \u0627\u0644\u0639\u0631\u0628\u064A
4. \u0646\u062F\u0627\u0621 \u0627\u0644\u0625\u0628\u062F\u0627\u0639 \u0641\u064A \u0632\u0645\u0646 \u0627\u0644\u062A\u062D\u0648\u0644\u0627\u062A \u0627\u0644\u0645\u062A\u0633\u0627\u0631\u0639\u0629
5. \u062A\u062C\u0644\u064A\u0627\u062A \u0627\u0644\u0631\u0624\u064A\u0629: \u0642\u0631\u0627\u0621\u0629 \u0627\u0633\u062A\u0643\u0634\u0627\u0641\u064A\u0629 \u0634\u0627\u0645\u0644\u0629`;
        } else if (actionType === "generate_paragraph") {
          return `\u064A\u0646\u0641\u062A\u062D \u0623\u0641\u0642 \u0627\u0644\u0641\u0643\u0631 \u0627\u0644\u0625\u0646\u0633\u0627\u0646\u064A \u062D\u064A\u0646 \u062A\u062A\u0644\u0627\u0642\u0649 \u0627\u0644\u0643\u0644\u0645\u0629 \u0627\u0644\u0648\u0627\u0639\u064A\u0629 \u0645\u0639 \u062A\u0637\u0644\u0639\u0627\u062A \u0627\u0644\u0631\u0648\u062D \u0627\u0644\u0628\u0627\u062D\u062B\u0629 \u0639\u0646 \u0627\u0644\u062D\u0642\u064A\u0642\u0629\u061B \u0625\u0630 \u0644\u0627 \u064A\u0645\u0643\u0646 \u0644\u0644\u0625\u0628\u062F\u0627\u0639 \u0623\u0646 \u064A\u0643\u062A\u0645\u0644 \u0625\u0644\u0627 \u0639\u0628\u0631 \u062A\u0623\u0645\u0644 \u0645\u062A\u0623\u0646\u064D \u0641\u064A \u062A\u0641\u0627\u0635\u064A\u0644 \u0627\u0644\u0648\u0627\u0642\u0639 \u0627\u0644\u0645\u0639\u0627\u0634 \u0648\u0625\u0639\u0627\u062F\u0629 \u0635\u064A\u0627\u063A\u062A\u0647\u0627 \u0628\u0631\u0624\u064A\u0629 \u062C\u0645\u0627\u0644\u064A\u0629 \u062A\u0646\u0628\u0636 \u0628\u0627\u0644\u062D\u064A\u0627\u0629 \u0648\u0627\u0644\u0623\u0645\u0644.`;
        } else if (actionType === "fix_grammar") {
          return text ? `${text}

[\u062A\u0645 \u0627\u0644\u062A\u062F\u0642\u064A\u0642 \u0627\u0644\u0625\u0645\u0644\u0627\u0626\u064A \u0648\u0627\u0644\u0646\u062D\u0648\u064A \u0628\u0646\u062C\u0627\u062D \u0648\u0641\u0642 \u0642\u0648\u0627\u0639\u062F \u0627\u0644\u0641\u0635\u062D\u0649]` : "\u064A\u0631\u062C\u0649 \u0643\u062A\u0627\u0628\u0629 \u0646\u0635 \u0644\u064A\u062A\u0645 \u062A\u062F\u0642\u064A\u0642\u0647 \u0625\u0645\u0644\u0627\u0626\u064A\u0627\u064B \u0648\u0646\u062D\u0648\u064A\u0627\u064B.";
        } else if (actionType === "improve_style") {
          return text ? `\u0625\u0646\u0651 \u0627\u0644\u0645\u062A\u0623\u0645\u0644 \u0641\u064A \u0639\u0645\u0642 \u0627\u0644\u0641\u0643\u0631\u0629 \u064A\u062F\u0631\u0643 \u0628\u062C\u0644\u0627\u0621 \u0623\u0646: ${text}` : "\u064A\u0631\u062C\u0649 \u062A\u0642\u062F\u064A\u0645 \u0646\u0635 \u0644\u062A\u062D\u0633\u064A\u0646 \u0623\u0633\u0644\u0648\u0628\u0647 \u0627\u0644\u0623\u062F\u0628\u064A.";
        } else if (actionType === "summarize_tags" || actionType === "suggest_categories") {
          return `\u0627\u0644\u0645\u0644\u062E\u0635: \u062F\u0631\u0627\u0633\u0629 \u062A\u0623\u0645\u0644\u064A\u0629 \u0645\u0639\u0645\u0642\u0629 \u062A\u0633\u062A\u062C\u0644\u064A \u0623\u0628\u0639\u0627\u062F \u0627\u0644\u0641\u0643\u0631\u0629 \u0648\u0623\u062B\u0631\u0647\u0627 \u0627\u0644\u0628\u0627\u0631\u0632 \u0641\u064A \u0627\u0644\u0648\u0639\u064A \u0627\u0644\u062B\u0642\u0627\u0641\u064A \u0627\u0644\u0645\u0639\u0627\u0635\u0631.

\u0627\u0644\u0648\u0633\u0648\u0645 \u0627\u0644\u0645\u0642\u062A\u0631\u062D\u0629: #\u0623\u062F\u0628, #\u0641\u0643\u0631, #\u0642\u0631\u0627\u0621\u0627\u062A, #\u0625\u0628\u062F\u0627\u0639, #\u062B\u0642\u0627\u0641\u0629`;
        } else if (actionType === "generate_outline") {
          return `## \u0647\u064A\u0643\u0644 \u0627\u0644\u0645\u0642\u0627\u0644 \u0627\u0644\u0645\u0642\u062A\u0631\u062D \u0644\u0640 "${title || "\u0645\u0642\u0627\u0644 \u0623\u062F\u0628\u064A"}":

1. **\u0627\u0644\u0645\u0642\u062F\u0645\u0629**: \u0625\u062B\u0627\u0631\u0629 \u0627\u0644\u062A\u0633\u0627\u0624\u0644 \u0627\u0644\u062C\u0648\u0647\u0631\u064A \u0648\u062A\u0645\u0647\u064A\u062F \u0627\u0644\u0633\u064A\u0627\u0642 \u0627\u0644\u062A\u0627\u0631\u064A\u062E\u064A \u0648\u0627\u0644\u0641\u0643\u0631\u064A.
2. **\u0627\u0644\u0645\u062D\u0648\u0631 \u0627\u0644\u0623\u0648\u0644**: \u0627\u0644\u0628\u0646\u064A\u0629 \u0627\u0644\u0623\u0633\u0627\u0633\u064A\u0629 \u0644\u0644\u0645\u0648\u0636\u0648\u0639 \u0648\u062A\u062C\u0644\u064A\u0627\u062A\u0647 \u0627\u0644\u0645\u0639\u0627\u0635\u0631\u0629.
3. **\u0627\u0644\u0645\u062D\u0648\u0631 \u0627\u0644\u062B\u0627\u0646\u064A**: \u0627\u0644\u0623\u062B\u0631 \u0627\u0644\u062B\u0642\u0627\u0641\u064A \u0648\u0627\u0644\u0627\u062C\u062A\u0645\u0627\u0639\u064A \u0648\u0623\u0628\u0631\u0632 \u0627\u0644\u062A\u062D\u062F\u064A\u0627\u062A.
4. **\u0627\u0644\u0645\u062D\u0648\u0631 \u0627\u0644\u062B\u0627\u0644\u062B**: \u0627\u0633\u062A\u0634\u0631\u0627\u0641 \u0627\u0644\u0645\u0633\u062A\u0642\u0628\u0644 \u0648\u0633\u0628\u0644 \u0627\u0644\u062A\u0637\u0648\u064A\u0631 \u0627\u0644\u0625\u0628\u062F\u0627\u0639\u064A.
5. **\u0627\u0644\u062E\u0627\u062A\u0645\u0629**: \u062E\u0644\u0627\u0635\u0629 \u0627\u0644\u0623\u0637\u0631\u0648\u062D\u0629 \u0648\u0631\u0633\u0627\u0644\u0629 \u0645\u0644\u0647\u0645\u0629 \u0644\u0644\u0642\u0627\u0631\u0626.`;
        }
        return text ? `\u0645\u0644\u062E\u0635: ${text.slice(0, 150)}...` : "\u062A\u0645\u062A \u0627\u0644\u0645\u0639\u0627\u0644\u062C\u0629 \u0628\u0646\u062C\u0627\u062D.";
      };
      const client = getGeminiClient();
      let aiResultText = "";
      if (client) {
        let promptText = "";
        if (action === "suggest_titles") {
          promptText = `\u0627\u0642\u062A\u0631\u062D 5 \u0639\u0646\u0627\u0648\u064A\u0646 \u0623\u062F\u0628\u064A\u0629 \u0648\u062C\u0630\u0627\u0628\u0629 \u062C\u062F\u0627\u064B \u0644\u0645\u0642\u0627\u0644 \u0641\u064A \u0642\u0633\u0645 (${category || "\u0639\u0627\u0645"}) \u062D\u0648\u0644 \u0627\u0644\u0645\u0648\u0636\u0648\u0639 \u0627\u0644\u062A\u0627\u0644\u064A:
${text || title}`;
        } else if (action === "generate_paragraph") {
          promptText = `\u0627\u0643\u062A\u0628 \u0641\u0642\u0631\u0629 \u0627\u0633\u062A\u0647\u0644\u0627\u0644\u064A\u0629 \u0623\u0648 \u0641\u0642\u0631\u0629 \u0645\u0642\u0627\u0644 \u0623\u062F\u0628\u064A\u0629 \u0648\u0641\u0643\u0631\u064A\u0629 \u0639\u0645\u064A\u0642\u0629 \u0648\u0645\u062A\u0631\u0627\u0628\u0637\u0629 \u062D\u0648\u0644 \u0627\u0644\u0645\u0648\u0636\u0648\u0639/\u0627\u0644\u0639\u0646\u0648\u0627\u0646 \u0627\u0644\u062A\u0627\u0644\u064A: "${title || ""}" \u0645\u0639 \u0627\u0644\u0633\u064A\u0627\u0642: "${text || ""}". \u0627\u0633\u062A\u062E\u062F\u0645 \u0644\u063A\u0629 \u0639\u0631\u0628\u064A\u0629 \u0641\u0635\u064A\u062D\u0629 \u0648\u0628\u0644\u0627\u063A\u0629 \u0631\u0635\u064A\u0646\u0629.`;
        } else if (action === "improve_style") {
          promptText = `\u0642\u0645 \u0628\u062A\u062D\u0633\u064A\u0646 \u0627\u0644\u0635\u064A\u0627\u063A\u0629 \u0627\u0644\u0623\u062F\u0628\u064A\u0629 \u0648\u0627\u0644\u0628\u0644\u0627\u063A\u064A\u0629 \u0644\u0644\u0646\u0635 \u0627\u0644\u062A\u0627\u0644\u064A \u0644\u064A\u0643\u0648\u0646 \u0639\u0645\u064A\u0642\u0627\u064B \u0648\u0645\u0624\u062B\u0631\u0627\u064B \u0648\u0641\u0635\u064A\u062D\u0627\u064B \u0645\u0639 \u0627\u0644\u062D\u0641\u0627\u0638 \u0639\u0644\u0649 \u0627\u0644\u0641\u0643\u0631\u0629 \u0627\u0644\u0623\u0635\u0644\u064A\u0629:
${text}`;
        } else if (action === "fix_grammar") {
          promptText = `\u0642\u0645 \u0628\u0627\u0644\u062A\u062F\u0642\u064A\u0642 \u0627\u0644\u0646\u062D\u0648\u064A \u0648\u0627\u0644\u0625\u0645\u0644\u0627\u0626\u064A \u0627\u0644\u062F\u0642\u064A\u0642 \u0644\u0644\u0646\u0635 \u0627\u0644\u0639\u0631\u0628\u064A \u0627\u0644\u062A\u0627\u0644\u064A \u0645\u0639 \u062A\u0635\u062D\u064A\u062D \u0639\u0644\u0627\u0645\u0627\u062A \u0627\u0644\u062A\u0631\u0642\u064A\u0645 \u0648\u0635\u064A\u0627\u063A\u0629 \u0627\u0644\u0623\u0633\u0644\u0648\u0628 \u062F\u0648\u0646 \u062A\u063A\u064A\u064A\u0631 \u0627\u0644\u0645\u0639\u0646\u0649:
${text}`;
        } else if (action === "summarize_article" || action === "summarize") {
          promptText = `\u0642\u0645 \u0628\u062A\u0644\u062E\u064A\u0635 \u0627\u0644\u0645\u0642\u0627\u0644 \u0627\u0644\u062A\u0627\u0644\u064A \u0641\u064A 2-3 \u0623\u0633\u0637\u0631 \u0645\u0643\u062B\u0641\u0629 \u0648\u0645\u0634\u0648\u0642\u0629 \u062A\u0635\u0644\u062D \u0643\u0648\u0635\u0641 \u0648\u0645\u0642\u062F\u0645\u0629 \u0644\u0644\u0645\u0642\u0627\u0644:
\u0627\u0644\u0639\u0646\u0648\u0627\u0646: ${title || ""}
\u0627\u0644\u0645\u062D\u062A\u0648\u0649: ${text}`;
        } else if (action === "suggest_categories") {
          promptText = `\u0628\u0646\u0627\u0621\u064B \u0639\u0644\u0649 \u0646\u0635 \u0648\u0639\u0646\u0648\u0627\u0646 \u0627\u0644\u0645\u0642\u0627\u0644 \u0627\u0644\u062A\u0627\u0644\u064A\u060C \u0627\u0642\u062A\u0631\u062D \u0623\u0641\u0636\u0644 \u062A\u0635\u0646\u064A\u0641 \u0631\u0626\u064A\u0633\u064A \u0648\u062A\u0635\u0646\u064A\u0641 \u0641\u0631\u0639\u064A \u06485 \u0648\u0633\u0648\u0645 \u062F\u0642\u064A\u0642\u0629 \u0645\u0641\u0635\u0648\u0644\u0629 \u0628\u0641\u0648\u0627\u0635\u0644:
\u0627\u0644\u0639\u0646\u0648\u0627\u0646: ${title || ""}
\u0627\u0644\u0646\u0635: ${text}`;
        } else if (action === "summarize_tags") {
          promptText = `\u0642\u0645 \u0628\u0643\u062A\u0627\u0628\u0629 \u0645\u0644\u062E\u0635 \u0645\u0643\u062B\u0641 \u0648\u062C\u0630\u0627\u0628 \u0641\u064A \u0633\u0637\u0631\u064A\u0646 \u0644\u0644\u0646\u0635 \u0627\u0644\u062A\u0627\u0644\u064A\u060C \u062B\u0645 \u0627\u0642\u062A\u0631\u062D 5 \u0648\u0633\u0648\u0645 (\u0647\u0627\u0634\u062A\u0627\u063A\u0627\u062A) \u0645\u0644\u0627\u0626\u0645\u0629 \u0645\u0641\u0635\u0648\u0644\u0629 \u0628\u0641\u0648\u0627\u0635\u0644:
${text || title}`;
        } else if (action === "generate_outline") {
          promptText = `\u0642\u0645 \u0628\u0625\u0646\u0634\u0627\u0621 \u0647\u064A\u0643\u0644 \u0645\u0642\u0627\u0644 \u0645\u062A\u0643\u0627\u0645\u0644 (\u0645\u0642\u062F\u0645\u0629\u060C 3 \u0645\u062D\u0627\u0648\u0631 \u0631\u0626\u064A\u0633\u064A\u0629\u060C \u062E\u0627\u062A\u0645\u0629) \u0644\u0639\u0646\u0648\u0627\u0646 \u0627\u0644\u0645\u0642\u0627\u0644 \u0627\u0644\u062A\u0627\u0644\u064A:
${title || text}`;
        }
        const maxOutputTokensByAction = {
          suggest_titles: 400,
          summarize_article: 350,
          summarize: 350,
          suggest_categories: 250,
          summarize_tags: 250,
          generate_paragraph: 600,
          generate_outline: 700,
          improve_style: 3e3,
          fix_grammar: 3e3
        };
        try {
          const response = await client.models.generateContent({
            model: "gemini-3.7-flash",
            contents: promptText,
            config: {
              maxOutputTokens: maxOutputTokensByAction[action] || 800
            }
          });
          aiResultText = response.text || "";
        } catch (genErr) {
          console.error("Writing assistant Gemini generation failed, using fallback:", genErr?.message || genErr);
          aiResultText = generateSmartFallback(action);
        }
      } else {
        aiResultText = generateSmartFallback(action);
      }
      res.json({
        result: aiResultText || generateSmartFallback(action),
        remainingUses: quotaCheck.remaining
      });
    } catch (error) {
      console.error("Writing assistant error:", error);
      res.status(500).json({ error: "Failed to process AI writing assistant request" });
    }
  });
  app2.post("/api/ai/seo-generator", async (req, res) => {
    try {
      const { title, content, category } = req.body;
      if (!title && !content) {
        return res.status(400).json({ error: "invalid_input", message: "\u064A\u0631\u062C\u0649 \u062A\u0642\u062F\u064A\u0645 \u0639\u0646\u0648\u0627\u0646 \u0623\u0648 \u0646\u0635 \u0627\u0644\u0645\u0642\u0627\u0644." });
      }
      const quotaCheck = await consumeAuthenticatedAiQuota(req.headers.authorization);
      if (!quotaCheck.allowed) {
        if (quotaCheck.reason === "auth_required") return res.status(401).json({ error: "auth_required", message: "\u064A\u0631\u062C\u0649 \u062A\u0633\u062C\u064A\u0644 \u0627\u0644\u062F\u062E\u0648\u0644 \u0644\u0627\u0633\u062A\u062E\u062F\u0627\u0645 \u0623\u062F\u0648\u0627\u062A \u0627\u0644\u0630\u0643\u0627\u0621 \u0627\u0644\u0627\u0635\u0637\u0646\u0627\u0639\u064A." });
        return res.status(429).json({ error: "quota_exceeded", message: "\u0644\u0642\u062F \u0627\u0633\u062A\u0646\u0641\u062F\u062A \u0627\u0644\u062D\u0635\u0629 \u0627\u0644\u0645\u062A\u0627\u062D\u0629 \u0641\u064A \u0628\u0627\u0642\u062A\u0643 \u0627\u0644\u062D\u0627\u0644\u064A\u0629. \u0631\u0627\u062C\u0639 \u062A\u0641\u0627\u0635\u064A\u0644 \u0628\u0627\u0642\u062A\u0643 \u0623\u0648 \u0642\u0645 \u0628\u0627\u0644\u062A\u0631\u0642\u064A\u0629 \u0644\u0644\u0645\u062A\u0627\u0628\u0639\u0629." });
      }
      const client = getGeminiClient();
      let seoData = {
        tags: ["\u0623\u062F\u0628", "\u0641\u0643\u0631", "\u062B\u0642\u0627\u0641\u0629"],
        metaDescription: title ? `\u0645\u0642\u0627\u0644 \u062A\u062D\u0644\u064A\u0644\u064A \u0641\u0643\u0631\u064A \u0628\u0639\u0646\u0648\u0627\u0646: ${title}` : "\u0645\u0642\u0627\u0644 \u0623\u062F\u0628\u064A \u0645\u0645\u064A\u0632 \u0639\u0644\u0649 \u0645\u0646\u0635\u0629 \u0644\u064A\u062A\u064A\u0631\u064A\u0648\u0645.",
        suggestedCategory: category || "literature"
      };
      if (client) {
        const prompt = `\u062D\u0644\u0644 \u0647\u0630\u0627 \u0627\u0644\u0645\u0642\u0627\u0644 \u0648\u0627\u0633\u062A\u062E\u0631\u062C:
1. \u0642\u0627\u0626\u0645\u0629 \u0628\u0640 5 \u0625\u0644\u0649 8 \u0648\u0633\u0648\u0645 (Tags) \u062F\u0642\u064A\u0642\u0629 \u0648\u062C\u0627\u0630\u0628\u0629 \u0644\u0644\u0628\u062D\u062B \u0628\u0627\u0644\u0644\u063A\u0629 \u0627\u0644\u0639\u0631\u0628\u064A\u0629 (\u0628\u062F\u0648\u0646 \u0639\u0644\u0627\u0645\u0629 # \u0648\u0628\u062F\u0648\u0646 \u0623\u0631\u0642\u0627\u0645\u060C \u0645\u0641\u0635\u0648\u0644\u0629 \u0628\u0641\u0627\u0635\u0644\u0629).
2. \u0648\u0635\u0641 \u062A\u0639\u0631\u064A\u0641\u064A \u062A\u0633\u0648\u064A\u0642\u064A \u0644\u0644\u0645\u0642\u0627\u0644 (Meta Description) \u0641\u064A \u062D\u062F\u0648\u062F 130-155 \u062D\u0631\u0641\u0627\u064B \u0645\u0644\u0627\u0626\u0645\u0627\u064B \u0644\u0645\u062D\u0631\u0643\u0627\u062A \u0627\u0644\u0628\u062D\u062B.
3. \u0623\u0646\u0633\u0628 \u062A\u0635\u0646\u064A\u0641 \u0631\u0626\u064A\u0633\u064A \u0645\u0646 \u0628\u064A\u0646 \u0647\u0630\u0647 \u0627\u0644\u062A\u0635\u0646\u064A\u0641\u0627\u062A \u062D\u0635\u0631\u0627\u064B: (literature, philosophy, technology, history, science, arts, business, health, politics, education, beauty_fashion, sports, food, travel, family, general).

\u0639\u0646\u0648\u0627\u0646 \u0627\u0644\u0645\u0642\u0627\u0644: "${title || ""}"
\u0645\u062D\u062A\u0648\u0649 \u0627\u0644\u0645\u0642\u0627\u0644: "${(content || "").slice(0, 2e3)}"

\u0623\u0639\u062F \u0627\u0644\u0646\u062A\u064A\u062C\u0629 \u0628\u0635\u064A\u063A\u0629 JSON \u062D\u0635\u0631\u0627\u064B \u0628\u0627\u0644\u0634\u0643\u0644:
{
  "tags": ["\u0648\u0633\u06451", "\u0648\u0633\u06452", "\u0648\u0633\u06453"],
  "metaDescription": "\u0627\u0644\u0648\u0635\u0641 \u0627\u0644\u062A\u0639\u0631\u064A\u0641\u064A \u0647\u0646\u0627",
  "suggestedCategory": "literature"
}`;
        try {
          const response = await client.models.generateContent({
            model: "gemini-3.7-flash",
            contents: prompt,
            config: {
              responseMimeType: "application/json",
              maxOutputTokens: 600
            }
          });
          if (response.text) {
            const parsed = JSON.parse(response.text);
            if (Array.isArray(parsed.tags)) seoData.tags = parsed.tags;
            if (parsed.metaDescription) seoData.metaDescription = parsed.metaDescription;
            if (parsed.suggestedCategory) seoData.suggestedCategory = parsed.suggestedCategory;
          }
        } catch (genErr) {
          console.warn("AI SEO generation fallback used:", genErr);
        }
      }
      res.json({
        ...seoData,
        remainingUses: quotaCheck.remaining
      });
    } catch (error) {
      console.error("SEO generator error:", error);
      res.status(500).json({ error: "Failed to generate SEO data" });
    }
  });
  app2.get("/api/payments/status", (req, res) => {
    res.json({
      automated: isPaymentAutomationReady(),
      provider: activeProvider.isConfigured() ? activeProvider.name : null,
      adminConfigured: isAdminConfigured(),
      reason: isPaymentAutomationReady() ? void 0 : getAdminInitError() || "payment_provider_not_configured"
    });
  });
  app2.post("/api/payments/deposit/create-checkout", async (req, res) => {
    if (!requireAutomation(res)) return;
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const amount = Number(req.body?.amount);
      if (!Number.isFinite(amount) || amount < MIN_DEPOSIT_USD || amount > 5e4) {
        return res.status(400).json({ error: "invalid_amount", message: `\u0627\u0644\u0645\u0628\u0644\u063A \u064A\u062C\u0628 \u0623\u0646 \u064A\u0643\u0648\u0646 \u0628\u064A\u0646 ${MIN_DEPOSIT_USD} \u064850,000$.` });
      }
      const clientIdempotencyKey = String(req.header("Idempotency-Key") || req.body?.idempotencyKey || "").trim();
      if (!/^[A-Za-z0-9._:-]{16,128}$/.test(clientIdempotencyKey)) {
        return res.status(400).json({
          error: "idempotency_key_required",
          message: "\u062A\u0639\u0630\u0631 \u062A\u062D\u062F\u064A\u062F \u0639\u0645\u0644\u064A\u0629 \u0627\u0644\u062F\u0641\u0639 \u0628\u0623\u0645\u0627\u0646. \u0623\u0639\u062F \u0627\u0644\u0645\u062D\u0627\u0648\u0644\u0629 \u0645\u0646 \u0632\u0631 \u0627\u0644\u062F\u0641\u0639."
        });
      }
      const providerIdempotencyKey = `wallet_deposit_${(0, import_crypto6.createHash)("sha256").update(`${uid}:${clientIdempotencyKey}`).digest("hex")}`;
      const baseUrl = (process.env.APP_URL || `${req.protocol}://${req.get("host")}`).replace(/\/$/, "");
      const result = await activeProvider.createDepositCheckout({
        uid,
        amount,
        currency: "usd",
        successUrl: `${baseUrl}/?payment=success`,
        cancelUrl: `${baseUrl}/?payment=cancelled`,
        idempotencyKey: providerIdempotencyKey
      });
      res.json(result);
    } catch (err) {
      const status = err?.message === "missing_auth_token" ? 401 : 500;
      console.error("deposit/create-checkout error:", err?.message || err);
      res.status(status).json({ error: "deposit_checkout_failed", message: err?.message || "\u062A\u0639\u0630\u0631 \u0628\u062F\u0621 \u0639\u0645\u0644\u064A\u0629 \u0627\u0644\u0625\u064A\u062F\u0627\u0639." });
    }
  });
  app2.get("/api/payments/nowpayments/status", (req, res) => {
    res.json({
      automated: isNowPaymentsConfigured() && isNowPaymentsIpnConfigured() && isAdminConfigured(),
      configured: isNowPaymentsConfigured()
    });
  });
  app2.post("/api/payments/nowpayments/create-invoice", async (req, res) => {
    if (!isNowPaymentsConfigured() || !isNowPaymentsIpnConfigured() || !isAdminConfigured()) {
      return res.status(503).json({
        error: "nowpayments_not_configured",
        message: "\u0627\u0644\u062F\u0641\u0639 \u0627\u0644\u0641\u0648\u0631\u064A \u0628\u0627\u0644\u0639\u0645\u0644\u0627\u062A \u0627\u0644\u0631\u0642\u0645\u064A\u0629 \u063A\u064A\u0631 \u0645\u0641\u0639\u0651\u0644 \u0639\u0644\u0649 \u0647\u0630\u0627 \u0627\u0644\u062E\u0627\u062F\u0645 \u0628\u0639\u062F."
      });
    }
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const amount = Number(req.body?.amount);
      if (!Number.isFinite(amount) || amount < MIN_DEPOSIT_USD || amount > 5e4) {
        return res.status(400).json({ error: "invalid_amount", message: `\u0627\u0644\u0645\u0628\u0644\u063A \u064A\u062C\u0628 \u0623\u0646 \u064A\u0643\u0648\u0646 \u0628\u064A\u0646 ${MIN_DEPOSIT_USD} \u064850,000$.` });
      }
      const idempotencyKey = readNowPaymentsIdempotencyKey(req);
      if (!idempotencyKey) {
        return res.status(400).json({ error: "idempotency_key_required", message: "\u062A\u0639\u0630\u0631 \u062A\u062D\u062F\u064A\u062F \u0637\u0644\u0628 \u0627\u0644\u062F\u0641\u0639 \u0628\u0623\u0645\u0627\u0646. \u0623\u0639\u062F \u0627\u0644\u0645\u062D\u0627\u0648\u0644\u0629 \u0645\u0646 \u0632\u0631 \u0627\u0644\u062F\u0641\u0639." });
      }
      const reservation = await reserveNowPaymentsOperation(uid, "invoice", amount, idempotencyKey);
      if (reservation.action === "conflict") {
        return res.status(409).json({ error: "idempotency_conflict", message: "\u0645\u0641\u062A\u0627\u062D \u0627\u0644\u062F\u0641\u0639 \u0645\u0633\u062A\u062E\u062F\u0645 \u0644\u0639\u0645\u0644\u064A\u0629 \u0645\u062E\u062A\u0644\u0641\u0629. \u0623\u0646\u0634\u0626 \u0637\u0644\u0628\u0627\u064B \u062C\u062F\u064A\u062F\u0627\u064B." });
      }
      if (reservation.action === "cached") return res.json(reservation.response);
      if (reservation.action === "blocked") {
        const settled = reservation.state === "settled";
        return res.status(409).json({
          error: settled ? "payment_order_already_settled" : "payment_request_not_replayable",
          message: settled ? "\u062A\u0645\u062A \u062A\u0633\u0648\u064A\u0629 \u0647\u0630\u0627 \u0627\u0644\u0637\u0644\u0628 \u0628\u0627\u0644\u0641\u0639\u0644. \u062D\u062F\u0651\u062B \u0631\u0635\u064A\u062F \u0645\u062D\u0641\u0638\u062A\u0643 \u0642\u0628\u0644 \u0625\u0646\u0634\u0627\u0621 \u0637\u0644\u0628 \u062C\u062F\u064A\u062F." : "\u0637\u0644\u0628 \u0627\u0644\u062F\u0641\u0639 \u0627\u0644\u0633\u0627\u0628\u0642 \u0642\u064A\u062F \u0627\u0644\u0645\u0639\u0627\u0644\u062C\u0629 \u0623\u0648 \u064A\u062D\u062A\u0627\u062C \u0645\u0637\u0627\u0628\u0642\u0629 \u0625\u062F\u0627\u0631\u064A\u0629. \u0644\u0645 \u0646\u0646\u0634\u0626 \u0641\u0627\u062A\u0648\u0631\u0629 \u062B\u0627\u0646\u064A\u0629 \u062D\u0641\u0627\u0638\u0627\u064B \u0639\u0644\u0649 \u0631\u0635\u064A\u062F\u0643."
        });
      }
      const baseUrl = (process.env.APP_URL || `${req.protocol}://${req.get("host")}`).replace(/\/$/, "");
      const response = await runNowPaymentsReservedOperation(
        async () => {
          const result = await createNowPaymentsInvoice({
            uid,
            amount,
            orderId: reservation.orderId,
            successUrl: `${baseUrl}/?payment=success`,
            cancelUrl: `${baseUrl}/?payment=cancelled`
          });
          const providerResponse = { checkoutUrl: result.invoiceUrl };
          await completeNowPaymentsOperation(reservation.markerId, reservation.orderId, result.invoiceId, providerResponse);
          return providerResponse;
        },
        () => markNowPaymentsOperationUncertain(reservation.markerId, reservation.orderId)
      );
      return res.json(response);
    } catch (err) {
      const status = err?.message === "missing_auth_token" ? 401 : 502;
      console.error("nowpayments/create-invoice error:", err?.message || err);
      return res.status(status).json({
        error: "nowpayments_invoice_failed",
        message: "\u0644\u0645 \u0646\u062A\u0645\u0643\u0646 \u0645\u0646 \u062A\u0623\u0643\u064A\u062F \u0646\u062A\u064A\u062C\u0629 \u0625\u0646\u0634\u0627\u0621 \u0627\u0644\u0641\u0627\u062A\u0648\u0631\u0629. \u0644\u0645 \u0646\u0639\u062F \u0625\u0631\u0633\u0627\u0644 \u0627\u0644\u0637\u0644\u0628 \u062A\u0644\u0642\u0627\u0626\u064A\u0627\u064B \u0644\u062A\u062C\u0646\u0628 \u0625\u0646\u0634\u0627\u0621 \u0641\u0627\u062A\u0648\u0631\u0629 \u062B\u0627\u0646\u064A\u0629\u061B \u0633\u064A\u0628\u0642\u0649 \u0627\u0644\u0637\u0644\u0628 \u0644\u0644\u0645\u0637\u0627\u0628\u0642\u0629."
      });
    }
  });
  app2.post("/api/payments/nowpayments/create-direct-payment", async (req, res) => {
    if (!isNowPaymentsConfigured() || !isNowPaymentsIpnConfigured() || !isAdminConfigured()) {
      return res.status(503).json({
        error: "nowpayments_not_configured",
        message: "\u0627\u0644\u062F\u0641\u0639 \u0627\u0644\u0641\u0648\u0631\u064A \u0628\u0627\u0644\u0639\u0645\u0644\u0627\u062A \u0627\u0644\u0631\u0642\u0645\u064A\u0629 \u063A\u064A\u0631 \u0645\u0641\u0639\u0651\u0644 \u0639\u0644\u0649 \u0647\u0630\u0627 \u0627\u0644\u062E\u0627\u062F\u0645 \u0628\u0639\u062F."
      });
    }
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const amount = Number(req.body?.amount);
      if (!Number.isFinite(amount) || amount < MIN_DEPOSIT_USD || amount > 5e4) {
        return res.status(400).json({ error: "invalid_amount", message: `\u0627\u0644\u0645\u0628\u0644\u063A \u064A\u062C\u0628 \u0623\u0646 \u064A\u0643\u0648\u0646 \u0628\u064A\u0646 ${MIN_DEPOSIT_USD} \u064850,000$.` });
      }
      const idempotencyKey = readNowPaymentsIdempotencyKey(req);
      if (!idempotencyKey) {
        return res.status(400).json({ error: "idempotency_key_required", message: "\u062A\u0639\u0630\u0631 \u062A\u062D\u062F\u064A\u062F \u0637\u0644\u0628 \u0627\u0644\u062F\u0641\u0639 \u0628\u0623\u0645\u0627\u0646. \u0623\u0639\u062F \u0627\u0644\u0645\u062D\u0627\u0648\u0644\u0629 \u0645\u0646 \u0632\u0631 \u0627\u0644\u062F\u0641\u0639." });
      }
      const reservation = await reserveNowPaymentsOperation(uid, "direct_payment", amount, idempotencyKey);
      if (reservation.action === "conflict") {
        return res.status(409).json({ error: "idempotency_conflict", message: "\u0645\u0641\u062A\u0627\u062D \u0627\u0644\u062F\u0641\u0639 \u0645\u0633\u062A\u062E\u062F\u0645 \u0644\u0639\u0645\u0644\u064A\u0629 \u0645\u062E\u062A\u0644\u0641\u0629. \u0623\u0646\u0634\u0626 \u0637\u0644\u0628\u0627\u064B \u062C\u062F\u064A\u062F\u0627\u064B." });
      }
      if (reservation.action === "cached") return res.json(reservation.response);
      if (reservation.action === "blocked") {
        const settled = reservation.state === "settled";
        return res.status(409).json({
          error: settled ? "payment_order_already_settled" : "payment_request_not_replayable",
          message: settled ? "\u062A\u0645\u062A \u062A\u0633\u0648\u064A\u0629 \u0647\u0630\u0627 \u0627\u0644\u0637\u0644\u0628 \u0628\u0627\u0644\u0641\u0639\u0644. \u062D\u062F\u0651\u062B \u0631\u0635\u064A\u062F \u0645\u062D\u0641\u0638\u062A\u0643 \u0642\u0628\u0644 \u0625\u0646\u0634\u0627\u0621 \u0637\u0644\u0628 \u062C\u062F\u064A\u062F." : "\u0637\u0644\u0628 \u0627\u0644\u062F\u0641\u0639 \u0627\u0644\u0633\u0627\u0628\u0642 \u0642\u064A\u062F \u0627\u0644\u0645\u0639\u0627\u0644\u062C\u0629 \u0623\u0648 \u064A\u062D\u062A\u0627\u062C \u0645\u0637\u0627\u0628\u0642\u0629 \u0625\u062F\u0627\u0631\u064A\u0629. \u0644\u0645 \u0646\u0646\u0634\u0626 \u0639\u0646\u0648\u0627\u0646\u0627\u064B \u062B\u0627\u0646\u064A\u0627\u064B \u062D\u0641\u0627\u0638\u0627\u064B \u0639\u0644\u0649 \u0631\u0635\u064A\u062F\u0643."
        });
      }
      const response = await runNowPaymentsReservedOperation(
        async () => {
          const result = await createNowPaymentsDirectPayment({ uid, amount, orderId: reservation.orderId });
          const providerResponse = {
            payAddress: result.payAddress,
            payCurrency: result.payCurrency,
            payAmount: result.payAmount
          };
          await completeNowPaymentsOperation(reservation.markerId, reservation.orderId, result.paymentId, providerResponse);
          return providerResponse;
        },
        () => markNowPaymentsOperationUncertain(reservation.markerId, reservation.orderId)
      );
      return res.json(response);
    } catch (err) {
      const status = err?.message === "missing_auth_token" ? 401 : 502;
      console.error("nowpayments/create-direct-payment error:", err?.message || err);
      return res.status(status).json({
        error: "nowpayments_direct_payment_failed",
        message: "\u0644\u0645 \u0646\u062A\u0645\u0643\u0646 \u0645\u0646 \u062A\u0623\u0643\u064A\u062F \u0646\u062A\u064A\u062C\u0629 \u0625\u0646\u0634\u0627\u0621 \u0639\u0646\u0648\u0627\u0646 \u0627\u0644\u062F\u0641\u0639. \u0644\u0645 \u0646\u0639\u062F \u0625\u0631\u0633\u0627\u0644 \u0627\u0644\u0637\u0644\u0628 \u062A\u0644\u0642\u0627\u0626\u064A\u0627\u064B \u0644\u062A\u062C\u0646\u0628 \u0625\u0646\u0634\u0627\u0621 \u0639\u0646\u0648\u0627\u0646 \u062B\u0627\u0646\u064D\u061B \u0633\u064A\u0628\u0642\u0649 \u0627\u0644\u0637\u0644\u0628 \u0644\u0644\u0645\u0637\u0627\u0628\u0642\u0629."
      });
    }
  });
  app2.get("/api/payments/payout/status", async (req, res) => {
    if (!requireAutomation(res)) return;
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const db = getAdminDb();
      const snap = await db.collection("users").doc(uid).get();
      const accountId = snap.data()?.stripeConnectedAccountId;
      if (!accountId) {
        return res.json({ connected: false, payoutsEnabled: false });
      }
      const status = await activeProvider.getPayoutAccountStatus(accountId);
      res.json(status);
    } catch (err) {
      const status = err?.message === "missing_auth_token" ? 401 : 500;
      res.status(status).json({ error: "status_check_failed", message: err?.message || "\u062A\u0639\u0630\u0631 \u0641\u062D\u0635 \u062D\u0627\u0644\u0629 \u062D\u0633\u0627\u0628 \u0627\u0644\u0633\u062D\u0628." });
    }
  });
  app2.post("/api/payments/payout/connect-link", async (req, res) => {
    if (!requireAutomation(res)) return;
    try {
      const { uid, email } = await verifyRequestAuth(req.headers.authorization);
      const db = getAdminDb();
      const userRef = db.collection("users").doc(uid);
      const userSnap = await userRef.get();
      if (!userSnap.exists) {
        return res.status(404).json({ error: "user_not_found" });
      }
      const existingAccountId = userSnap.data()?.stripeConnectedAccountId;
      const baseUrl = (process.env.APP_URL || `${req.protocol}://${req.get("host")}`).replace(/\/$/, "");
      const result = await activeProvider.ensurePayoutAccount({
        uid,
        email,
        existingAccountId,
        refreshUrl: `${baseUrl}/?payoutConnect=refresh`,
        returnUrl: `${baseUrl}/?payoutConnect=done`
      });
      if (result.accountId !== existingAccountId) {
        await userRef.update({ stripeConnectedAccountId: result.accountId });
      }
      res.json(result);
    } catch (err) {
      const status = err?.message === "missing_auth_token" ? 401 : 500;
      console.error("payout/connect-link error:", err?.message || err);
      res.status(status).json({ error: "connect_link_failed", message: err?.message || "\u062A\u0639\u0630\u0631 \u0625\u0646\u0634\u0627\u0621 \u0631\u0627\u0628\u0637 \u0631\u0628\u0637 \u062D\u0633\u0627\u0628 \u0627\u0644\u0633\u062D\u0628." });
    }
  });
  app2.post("/api/payments/payout/create", async (req, res) => {
    if (!requireAutomation(res)) return;
    try {
      const identity = await verifyRequestAuth(req.headers.authorization);
      if (identity.isAnonymous) return res.status(403).json({ error: "account_required", message: "\u064A\u062C\u0628 \u0627\u0633\u062A\u062E\u062F\u0627\u0645 \u062D\u0633\u0627\u0628 \u0645\u0633\u062C\u0644 \u0644\u0637\u0644\u0628 \u0627\u0644\u0633\u062D\u0628." });
      const { uid } = identity;
      const amount = Number(req.body?.amount);
      if (!Number.isFinite(amount) || amount < MIN_PAYOUT_USD || amount > 5e4 || Math.abs(Math.round(amount * 100) / 100 - amount) > 1e-6) {
        return res.status(400).json({ error: "invalid_amount", message: `\u0627\u0644\u0645\u0628\u0644\u063A \u064A\u062C\u0628 \u0623\u0646 \u064A\u0643\u0648\u0646 \u0628\u064A\u0646 ${MIN_PAYOUT_USD} \u064850,000 \u062F\u0648\u0644\u0627\u0631 \u0648\u0628\u0645\u0646\u0632\u0644\u062A\u064A\u0646 \u0639\u0634\u0631\u064A\u062A\u064A\u0646.` });
      }
      const idempotencyKey = String(req.header("Idempotency-Key") || req.body?.idempotencyKey || "").trim();
      if (!/^[A-Za-z0-9_-]{16,100}$/.test(idempotencyKey)) {
        return res.status(400).json({ error: "idempotency_key_required", message: "\u062A\u0639\u0630\u0631 \u062A\u062D\u062F\u064A\u062F \u0637\u0644\u0628 \u0627\u0644\u0633\u062D\u0628 \u0628\u0623\u0645\u0627\u0646. \u0623\u0639\u062F \u0627\u0644\u0645\u062D\u0627\u0648\u0644\u0629 \u0645\u0646 \u0627\u0644\u062A\u0637\u0628\u064A\u0642." });
      }
      const db = getAdminDb();
      const userRef = db.collection("users").doc(uid);
      const userSnap = await userRef.get();
      if (!userSnap.exists) return res.status(404).json({ error: "user_not_found" });
      const userData = userSnap.data() || {};
      if (userData.kycDetails?.status !== "verified" && userData.isKycVerified !== true) {
        return res.status(403).json({ error: "kyc_required", message: "\u064A\u062C\u0628 \u0625\u062A\u0645\u0627\u0645 \u0627\u0644\u062A\u062D\u0642\u0642 \u0645\u0646 \u0627\u0644\u0647\u0648\u064A\u0629 (KYC) \u0642\u0628\u0644 \u0627\u0644\u0633\u062D\u0628." });
      }
      const accountId = String(userData.stripeConnectedAccountId || "");
      if (!accountId) {
        return res.status(409).json({ error: "payout_account_not_connected", message: "\u064A\u062C\u0628 \u0631\u0628\u0637 \u062D\u0633\u0627\u0628 \u0627\u0644\u0627\u0633\u062A\u0644\u0627\u0645 \u0627\u0644\u0628\u0646\u0643\u064A \u0623\u0648\u0644\u0627\u064B." });
      }
      const accountStatus = await activeProvider.getPayoutAccountStatus(accountId);
      if (!accountStatus.payoutsEnabled) {
        return res.status(409).json({ error: "payout_account_not_ready", message: "\u062D\u0633\u0627\u0628 \u0627\u0644\u0627\u0633\u062A\u0644\u0627\u0645 \u0644\u0645 \u064A\u0643\u062A\u0645\u0644 \u062A\u0641\u0639\u064A\u0644\u0647 \u0628\u0639\u062F." });
      }
      const markerRef = db.collection("financeIdempotency").doc(`${uid}_stripe_payout_${idempotencyKey}`);
      const lockRef = db.collection("stripePayoutLocks").doc(uid);
      const newRequestRef = db.collection("payoutRequests").doc();
      const payloadHash = `${amount.toFixed(2)}_${accountId}`;
      let selected = null;
      await db.runTransaction(async (tx) => {
        const [markerSnap, lockSnap, freshUserSnap] = await Promise.all([
          tx.get(markerRef),
          tx.get(lockRef),
          tx.get(userRef)
        ]);
        if (!freshUserSnap.exists) throw new Error("user_not_found");
        const freshUser = freshUserSnap.data() || {};
        if (freshUser.kycDetails?.status !== "verified" && freshUser.isKycVerified !== true) throw new Error("kyc_required");
        if (markerSnap.exists) {
          const marker = markerSnap.data() || {};
          if (marker.kind !== "stripe_payout" || marker.userId !== uid || marker.payloadHash !== payloadHash) {
            throw new Error("idempotency_conflict");
          }
          const requestId = String(marker.requestId || "");
          const existingRef = db.collection("payoutRequests").doc(requestId);
          const existingSnap = await tx.get(existingRef);
          if (!existingSnap.exists) throw new Error("payout_request_missing");
          const existing = existingSnap.data() || {};
          selected = {
            requestId,
            providerIdempotencyKey: String(existing.providerIdempotencyKey || ""),
            status: String(existing.status || "processing"),
            duplicate: true
          };
          return;
        }
        if (lockSnap.exists) {
          const lock = lockSnap.data() || {};
          if (lock.status === "processing") {
            const requestId = String(lock.requestId || "");
            const existingRef = db.collection("payoutRequests").doc(requestId);
            const existingSnap = await tx.get(existingRef);
            if (existingSnap.exists) {
              const existing = existingSnap.data() || {};
              if (String(existing.userId || "") !== uid || Math.abs(Number(existing.amount || 0) - amount) > 1e-3 || String(existing.stripeAccountId || "") !== accountId) {
                throw new Error("payout_in_progress");
              }
              const providerIdempotencyKey2 = String(existing.providerIdempotencyKey || "");
              if (!providerIdempotencyKey2) throw new Error("payout_key_missing");
              tx.create(markerRef, {
                userId: uid,
                kind: "stripe_payout",
                requestId,
                payloadHash,
                createdAt: (/* @__PURE__ */ new Date()).toISOString()
              });
              selected = { requestId, providerIdempotencyKey: providerIdempotencyKey2, status: "processing", duplicate: true };
              return;
            }
          }
        }
        const freshAvailable = Number(freshUser.availableBalance || 0);
        if (!Number.isFinite(freshAvailable) || amount > freshAvailable) {
          throw new Error("insufficient_balance");
        }
        const providerIdempotencyKey = `literium_stripe_payout_${newRequestRef.id}`;
        const now2 = (/* @__PURE__ */ new Date()).toISOString();
        tx.update(userRef, { availableBalance: FieldValue.increment(-amount) });
        tx.create(newRequestRef, {
          userId: uid,
          amount,
          currency: "USD",
          method: "stripe_connect",
          status: "processing",
          stripeAccountId: accountId,
          providerIdempotencyKey,
          idempotencyKeyHash: payloadHash,
          balanceReserved: true,
          reservedAmount: amount,
          createdAt: now2
        });
        tx.create(db.collection("financeLedger").doc(`payout_reserve_${newRequestRef.id}`), {
          userId: uid,
          requestId: newRequestRef.id,
          kind: "PAYOUT_RESERVED",
          amount,
          currency: "USD",
          direction: "debit",
          method: "stripe_connect",
          status: "reserved",
          description: "\u062D\u062C\u0632 \u0631\u0635\u064A\u062F \u0627\u0644\u0633\u062D\u0628 \u0627\u0644\u0622\u0644\u064A \u0642\u0628\u0644 \u062A\u062D\u0648\u064A\u0644 Stripe",
          createdAt: now2
        });
        tx.create(markerRef, {
          userId: uid,
          kind: "stripe_payout",
          requestId: newRequestRef.id,
          payloadHash,
          createdAt: now2
        });
        tx.set(lockRef, {
          userId: uid,
          requestId: newRequestRef.id,
          amount,
          status: "processing",
          updatedAt: now2
        });
        selected = {
          requestId: newRequestRef.id,
          providerIdempotencyKey,
          status: "processing",
          duplicate: false
        };
      });
      if (!selected) return res.status(500).json({ error: "payout_request_not_created" });
      if (selected.status === "paid") {
        return res.json({ ok: true, duplicate: true, requestId: selected.requestId, status: "paid" });
      }
      if (selected.status === "failed" || selected.status === "rejected") {
        return res.status(409).json({ error: "payout_previously_failed", requestId: selected.requestId, message: "\u0637\u0644\u0628 \u0627\u0644\u0633\u062D\u0628 \u0627\u0644\u0633\u0627\u0628\u0642 \u0641\u0634\u0644 \u0648\u0623\u064F\u0639\u064A\u062F \u0631\u0635\u064A\u062F\u0647. \u0623\u0646\u0634\u0626 \u0637\u0644\u0628\u0627\u064B \u062C\u062F\u064A\u062F\u0627\u064B \u0639\u0646\u062F \u0627\u0644\u0627\u0633\u062A\u0639\u062F\u0627\u062F \u0644\u0644\u0645\u062D\u0627\u0648\u0644\u0629 \u0645\u062C\u062F\u062F\u0627\u064B." });
      }
      const payout = await activeProvider.createPayout({
        accountId,
        amount,
        currency: "usd",
        uid,
        idempotencyKey: selected.providerIdempotencyKey
      });
      if (!payout.ok && payout.uncertain) {
        return res.status(202).json({
          ok: false,
          processing: true,
          requestId: selected.requestId,
          message: "\u0644\u0645 \u064A\u0635\u0644 \u062A\u0623\u0643\u064A\u062F Stripe \u0627\u0644\u0646\u0647\u0627\u0626\u064A \u0628\u0639\u062F. \u0628\u0642\u064A \u0627\u0644\u0645\u0628\u0644\u063A \u0645\u062D\u062C\u0648\u0632\u0627\u064B \u0645\u0624\u0642\u062A\u0627\u064B \u0644\u062D\u0645\u0627\u064A\u062A\u0643 \u0645\u0646 \u062A\u0643\u0631\u0627\u0631 \u0627\u0644\u062A\u062D\u0648\u064A\u0644\u061B \u0623\u0639\u062F \u0627\u0644\u062A\u062D\u0642\u0642 \u0645\u0646 \u0646\u0641\u0633 \u0627\u0644\u0637\u0644\u0628 \u0644\u0627\u062D\u0642\u0627\u064B."
        });
      }
      if (!payout.ok) {
        const now2 = (/* @__PURE__ */ new Date()).toISOString();
        await db.runTransaction(async (tx) => {
          const requestRef2 = db.collection("payoutRequests").doc(selected.requestId);
          const refundRef = db.collection("financeLedger").doc(`payout_refund_${selected.requestId}`);
          const [requestSnap, freshUserSnap, refundSnap] = await Promise.all([
            tx.get(requestRef2),
            tx.get(userRef),
            tx.get(refundRef)
          ]);
          if (!requestSnap.exists || !freshUserSnap.exists) throw new Error("payout_refund_state_missing");
          const current = requestSnap.data() || {};
          if (current.status !== "processing") return;
          if (!refundSnap.exists && current.balanceReserved === true) {
            tx.update(userRef, { availableBalance: FieldValue.increment(amount) });
            tx.create(refundRef, {
              userId: uid,
              requestId: selected.requestId,
              kind: "PAYOUT_RESERVATION_REFUND",
              amount,
              currency: "USD",
              direction: "credit",
              method: "stripe_connect",
              status: "completed",
              reason: payout.reason || "Stripe rejected the transfer",
              createdAt: now2
            });
          }
          tx.update(requestRef2, { status: "failed", balanceReserved: false, reserveStatus: "refunded", failureReason: String(payout.reason || "").slice(0, 500), failedAt: now2 });
          tx.set(lockRef, { userId: uid, requestId: selected.requestId, amount, status: "failed", updatedAt: now2 });
          tx.set(db.collection("notifications").doc(), {
            userId: uid,
            type: "withdrawal",
            title: "\u062A\u0639\u0630\u0631 \u062A\u0646\u0641\u064A\u0630 \u0627\u0644\u0633\u062D\u0628 \u0627\u0644\u0622\u0644\u064A",
            message: "\u0644\u0645 \u064A\u0642\u0628\u0644 \u0645\u0632\u0648\u062F \u0627\u0644\u062F\u0641\u0639 \u0627\u0644\u062A\u062D\u0648\u064A\u0644\u060C \u0648\u0623\u064F\u0639\u064A\u062F \u0627\u0644\u0645\u0628\u0644\u063A \u0627\u0644\u0645\u062D\u062C\u0648\u0632 \u0625\u0644\u0649 \u0631\u0635\u064A\u062F\u0643 \u0627\u0644\u0645\u062A\u0627\u062D.",
            isRead: false,
            createdAt: now2
          });
          tx.create(db.collection("financeAudit").doc(), {
            userId: uid,
            requestId: selected.requestId,
            collection: "payoutRequests",
            action: "failed_refunded",
            amount,
            method: "stripe_connect",
            performedBy: "stripe_provider",
            reason: String(payout.reason || "").slice(0, 500),
            createdAt: now2
          });
        });
        return res.status(502).json({ error: "payout_failed", requestId: selected.requestId, message: payout.reason || "\u0641\u0634\u0644 \u062A\u062D\u0648\u064A\u0644 \u0645\u0633\u062A\u062D\u0642\u0627\u062A \u0627\u0644\u0633\u062D\u0628\u061B \u0623\u064F\u0639\u064A\u062F \u0627\u0644\u0645\u0628\u0644\u063A \u0627\u0644\u0645\u062D\u062C\u0648\u0632." });
      }
      const now = (/* @__PURE__ */ new Date()).toISOString();
      const requestRef = db.collection("payoutRequests").doc(selected.requestId);
      const settledRef = db.collection("financeLedger").doc(`payout_settled_stripe_${selected.requestId}`);
      await db.runTransaction(async (tx) => {
        const [requestSnap, settledSnap] = await Promise.all([
          tx.get(requestRef),
          tx.get(settledRef)
        ]);
        if (!requestSnap.exists) throw new Error("payout_request_missing");
        const current = requestSnap.data() || {};
        if (current.status === "paid" || settledSnap.exists) return;
        if (current.status !== "processing") throw new Error("payout_status_changed");
        tx.update(requestRef, {
          status: "paid",
          balanceReserved: false,
          paidAt: now,
          paidBy: "stripe",
          providerRef: payout.providerRef || "",
          payoutDestinationStatus: "transferred_to_connected_account"
        });
        tx.create(settledRef, {
          userId: uid,
          requestId: selected.requestId,
          kind: "PAYOUT_SETTLED",
          amount,
          currency: "USD",
          direction: "settlement",
          method: "stripe_connect",
          provider: "stripe",
          providerRef: payout.providerRef || "",
          status: "completed",
          createdAt: now
        });
        tx.set(lockRef, { userId: uid, requestId: selected.requestId, amount, status: "paid", providerRef: payout.providerRef || "", updatedAt: now });
        tx.set(db.collection("notifications").doc(), {
          userId: uid,
          type: "withdrawal",
          title: "\u2705 \u062A\u0645 \u062A\u062D\u0648\u064A\u0644 \u0627\u0644\u0633\u062D\u0628 \u0625\u0644\u0649 \u062D\u0633\u0627\u0628 Stripe \u0627\u0644\u0645\u0631\u062A\u0628\u0637",
          message: "\u062A\u0645 \u062A\u062D\u0648\u064A\u0644 \u0627\u0644\u0645\u0628\u0644\u063A \u0625\u0644\u0649 \u062D\u0633\u0627\u0628\u0643 \u0627\u0644\u0645\u0631\u062A\u0628\u0637 \u0641\u064A Stripe Connect. \u064A\u0631\u0633\u0644 Stripe \u0627\u0644\u0623\u0645\u0648\u0627\u0644 \u0625\u0644\u0649 \u062D\u0633\u0627\u0628\u0643 \u0627\u0644\u0628\u0646\u0643\u064A \u0648\u0641\u0642 \u062C\u062F\u0648\u0644 \u0627\u0644\u062A\u062D\u0648\u064A\u0644 \u0627\u0644\u0645\u0641\u0639\u0651\u0644 \u0641\u064A \u062D\u0633\u0627\u0628\u0643.",
          isRead: false,
          createdAt: now
        });
        tx.create(db.collection("financeAudit").doc(), {
          userId: uid,
          requestId: selected.requestId,
          collection: "payoutRequests",
          action: "paid",
          amount,
          method: "stripe_connect",
          providerRef: payout.providerRef || "",
          performedBy: "stripe_provider",
          createdAt: now
        });
      });
      return res.json({ ok: true, duplicate: selected.duplicate, requestId: selected.requestId, providerRef: payout.providerRef, status: "paid" });
    } catch (err) {
      const status = err?.message === "missing_auth_token" ? 401 : err?.message === "admin_required" ? 403 : ["idempotency_conflict", "payout_in_progress", "insufficient_balance", "kyc_required"].includes(err?.message) ? 409 : 500;
      const messages = {
        idempotency_conflict: "\u0645\u0641\u062A\u0627\u062D \u0637\u0644\u0628 \u0627\u0644\u0633\u062D\u0628 \u0645\u0633\u062A\u062E\u062F\u0645 \u0644\u0628\u064A\u0627\u0646\u0627\u062A \u0645\u062E\u062A\u0644\u0641\u0629.",
        payout_in_progress: "\u064A\u0648\u062C\u062F \u0637\u0644\u0628 \u0633\u062D\u0628 \u0622\u0644\u064A \u0642\u064A\u062F \u0627\u0644\u0645\u0639\u0627\u0644\u062C\u0629. \u0644\u0646 \u0646\u0633\u0645\u062D \u0628\u0625\u0646\u0634\u0627\u0621 \u062A\u062D\u0648\u064A\u0644 \u062B\u0627\u0646\u064D \u062D\u062A\u0649 \u062A\u062A\u0636\u062D \u062D\u0627\u0644\u0629 \u0627\u0644\u0623\u0648\u0644.",
        insufficient_balance: "\u0627\u0644\u0645\u0628\u0644\u063A \u064A\u062A\u062C\u0627\u0648\u0632 \u0631\u0635\u064A\u062F\u0643 \u0627\u0644\u0645\u062A\u0627\u062D \u0644\u0644\u0633\u062D\u0628.",
        kyc_required: "\u064A\u062C\u0628 \u0625\u062A\u0645\u0627\u0645 \u0627\u0644\u062A\u062D\u0642\u0642 \u0645\u0646 \u0627\u0644\u0647\u0648\u064A\u0629 (KYC) \u0642\u0628\u0644 \u0627\u0644\u0633\u062D\u0628."
      };
      console.error("payout/create error:", err?.message || err);
      return res.status(status).json({ error: err?.message || "payout_create_failed", message: messages[err?.message || ""] || err?.message || "\u062A\u0639\u0630\u0631 \u062A\u0646\u0641\u064A\u0630 \u0639\u0645\u0644\u064A\u0629 \u0627\u0644\u0633\u062D\u0628." });
    }
  });
  const mediaUpload = (0, import_multer.default)({
    storage: import_multer.default.memoryStorage(),
    limits: { fileSize: MAX_VIDEO_BYTES }
  });
  app2.get("/api/media/status", (req, res) => {
    res.json({ configured: isMediaUploadConfigured() });
  });
  app2.post("/api/media/upload", mediaUpload.single("file"), async (req, res) => {
    if (!isMediaUploadConfigured()) {
      return res.status(503).json({
        error: "media_upload_not_configured",
        message: "\u0631\u0641\u0639 \u0627\u0644\u0648\u0633\u0627\u0626\u0637 \u063A\u064A\u0631 \u0645\u0641\u0639\u0651\u0644 \u0639\u0644\u0649 \u0647\u0630\u0627 \u0627\u0644\u062E\u0627\u062F\u0645 \u0628\u0639\u062F. \u0627\u0633\u062A\u062E\u062F\u0645 \u0631\u0627\u0628\u0637\u0627\u064B \u062E\u0627\u0631\u062C\u064A\u0627\u064B \u0628\u062F\u0644\u0627\u064B \u0645\u0646 \u0630\u0644\u0643."
      });
    }
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const file = req.file;
      if (!file) {
        return res.status(400).json({ error: "no_file", message: "\u0644\u0645 \u064A\u062A\u0645 \u0625\u0631\u0641\u0627\u0642 \u0623\u064A \u0645\u0644\u0641." });
      }
      const isImage = file.mimetype.startsWith("image/");
      const isVideo = file.mimetype.startsWith("video/");
      if (!isImage && !isVideo) {
        return res.status(400).json({ error: "unsupported_type", message: "\u0646\u0648\u0639 \u0627\u0644\u0645\u0644\u0641 \u063A\u064A\u0631 \u0645\u062F\u0639\u0648\u0645. \u0627\u0633\u062A\u062E\u062F\u0645 \u0635\u0648\u0631\u0629 \u0623\u0648 \u0641\u064A\u062F\u064A\u0648." });
      }
      if (isImage && file.size > MAX_IMAGE_BYTES) {
        return res.status(400).json({ error: "file_too_large", message: "\u062D\u062C\u0645 \u0627\u0644\u0635\u0648\u0631\u0629 \u064A\u062A\u062C\u0627\u0648\u0632 8 \u0645\u064A\u063A\u0627\u0628\u0627\u064A\u062A." });
      }
      if (isVideo && file.size > MAX_VIDEO_BYTES) {
        return res.status(400).json({ error: "file_too_large", message: "\u062D\u062C\u0645 \u0627\u0644\u0641\u064A\u062F\u064A\u0648 \u064A\u062A\u062C\u0627\u0648\u0632 50 \u0645\u064A\u063A\u0627\u0628\u0627\u064A\u062A." });
      }
      const purpose = req.body?.purpose === "article" ? "article" : req.body?.purpose === "message" ? "message" : req.body?.purpose === "tweet" ? "tweet" : "ad";
      const folderName = purpose === "article" ? "articles" : purpose === "message" ? "messages" : purpose === "tweet" ? "tweets" : "ads";
      const result = await uploadMediaBuffer(file.buffer, {
        folder: `literium/${folderName}/${uid}`,
        resourceType: isVideo ? "video" : "image",
        maxDurationSeconds: purpose === "article" ? Infinity : purpose === "message" ? 300 : void 0
      });
      res.json(result);
    } catch (err) {
      const status = err?.message === "missing_auth_token" ? 401 : err?.message === "video_too_long" ? 400 : 500;
      const message = err?.message === "video_too_long" ? "\u0645\u062F\u0629 \u0627\u0644\u0641\u064A\u062F\u064A\u0648 \u062A\u062A\u062C\u0627\u0648\u0632 \u0627\u0644\u062F\u0642\u064A\u0642\u0629 \u0627\u0644\u0645\u0633\u0645\u0648\u062D\u0629." : err?.message || "\u062A\u0639\u0630\u0631 \u0631\u0641\u0639 \u0627\u0644\u0645\u0644\u0641.";
      console.error("media/upload error:", err?.message || err);
      res.status(status).json({ error: "upload_failed", message });
    }
  });
  const CLIENT_ERROR_MAX_PER_MINUTE = 40;
  let clientErrorWindowStart = Date.now();
  let clientErrorCountThisWindow = 0;
  app2.post("/api/client-errors/report", async (req, res) => {
    const now = Date.now();
    if (now - clientErrorWindowStart > 6e4) {
      clientErrorWindowStart = now;
      clientErrorCountThisWindow = 0;
    }
    if (clientErrorCountThisWindow >= CLIENT_ERROR_MAX_PER_MINUTE) {
      return res.status(429).json({ ok: false });
    }
    clientErrorCountThisWindow++;
    if (!isAdminConfigured()) {
      return res.json({ ok: true });
    }
    try {
      const { source, message, stack, time, page, userAgent } = req.body || {};
      if (!message || typeof message !== "string") {
        return res.status(400).json({ ok: false });
      }
      await getAdminDb().collection("clientErrorReports").add({
        source: String(source || "unknown").slice(0, 200),
        message: String(message).slice(0, 500),
        stack: String(stack || "").slice(0, 3e3),
        time: String(time || (/* @__PURE__ */ new Date()).toISOString()).slice(0, 40),
        page: String(page || "").slice(0, 300),
        userAgent: String(userAgent || "").slice(0, 300),
        createdAt: (/* @__PURE__ */ new Date()).toISOString()
      });
      res.json({ ok: true });
    } catch (err) {
      res.json({ ok: true });
    }
  });
  app2.get("/api/client-errors/pending", async (req, res) => {
    if (!requireBotsCronSecret(req, res)) return;
    if (!isAdminConfigured()) {
      return res.json({ count: 0, entries: [] });
    }
    try {
      const db = getAdminDb();
      const snap = await db.collection("clientErrorReports").limit(30).get();
      const entries = snap.docs.map((doc) => doc.data());
      await Promise.all(snap.docs.map((doc) => doc.ref.delete()));
      res.json({ count: entries.length, entries });
    } catch (err) {
      res.status(500).json({ count: 0, entries: [], error: err?.message });
    }
  });
  app2.post("/api/kyc/submit", mediaUpload.single("document"), async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: "not_configured", message: "\u0627\u0644\u062E\u062F\u0645\u0629 \u063A\u064A\u0631 \u0645\u0647\u064A\u0623\u0629 \u0639\u0644\u0649 \u0627\u0644\u062E\u0627\u062F\u0645 \u062D\u0627\u0644\u064A\u0627\u064B." });
    }
    if (!isMediaUploadConfigured()) {
      return res.status(503).json({ error: "media_upload_not_configured", message: "\u0631\u0641\u0639 \u0627\u0644\u0645\u0633\u062A\u0646\u062F\u0627\u062A \u063A\u064A\u0631 \u0645\u0641\u0639\u0651\u0644 \u0639\u0644\u0649 \u0647\u0630\u0627 \u0627\u0644\u062E\u0627\u062F\u0645 \u0628\u0639\u062F." });
    }
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const file = req.file;
      const idType = String(req.body?.idType || "").trim();
      const idNumber = String(req.body?.idNumber || "").trim();
      if (!file) {
        return res.status(400).json({ error: "no_file", message: "\u064A\u0631\u062C\u0649 \u0625\u0631\u0641\u0627\u0642 \u0635\u0648\u0631\u0629 \u0648\u0627\u0636\u062D\u0629 \u0644\u0644\u0648\u062B\u064A\u0642\u0629 \u0627\u0644\u0631\u0633\u0645\u064A\u0629." });
      }
      if (!file.mimetype.startsWith("image/")) {
        return res.status(400).json({ error: "unsupported_type", message: "\u064A\u062C\u0628 \u0623\u0646 \u062A\u0643\u0648\u0646 \u0627\u0644\u0648\u062B\u064A\u0642\u0629 \u0635\u0648\u0631\u0629 (JPG \u0623\u0648 PNG)." });
      }
      if (file.size > MAX_IMAGE_BYTES) {
        return res.status(400).json({ error: "file_too_large", message: "\u062D\u062C\u0645 \u0627\u0644\u0635\u0648\u0631\u0629 \u064A\u062A\u062C\u0627\u0648\u0632 8 \u0645\u064A\u063A\u0627\u0628\u0627\u064A\u062A." });
      }
      if (!idType || !idNumber) {
        return res.status(400).json({ error: "missing_fields", message: "\u064A\u0631\u062C\u0649 \u0625\u062F\u062E\u0627\u0644 \u0646\u0648\u0639 \u0627\u0644\u0648\u062B\u064A\u0642\u0629 \u0648\u0631\u0642\u0645\u0647\u0627." });
      }
      const db = getAdminDb();
      const userRef = db.collection("users").doc(uid);
      const userSnap = await userRef.get();
      if (!userSnap.exists) {
        return res.status(404).json({ error: "user_not_found", message: "\u062A\u0639\u0630\u0631 \u0627\u0644\u0639\u062B\u0648\u0631 \u0639\u0644\u0649 \u062D\u0633\u0627\u0628\u0643." });
      }
      const userData = userSnap.data();
      const registeredName = userData.fullName || userData.displayName || "";
      const upload = await uploadMediaBuffer(file.buffer, {
        folder: `literium/kyc/${uid}`,
        resourceType: "image",
        type: "authenticated"
      });
      let extractedName = "";
      let matchConfidence = "none";
      let aiReasoning = "\u062A\u0639\u0630\u0631 \u062A\u0634\u063A\u064A\u0644 \u0627\u0644\u062A\u062D\u0644\u064A\u0644 \u0627\u0644\u0622\u0644\u064A \u2014 \u0627\u0644\u0648\u062B\u064A\u0642\u0629 \u0628\u0627\u0646\u062A\u0638\u0627\u0631 \u0627\u0644\u0645\u0631\u0627\u062C\u0639\u0629 \u0627\u0644\u064A\u062F\u0648\u064A\u0629.";
      const client = getGeminiClient();
      if (client && registeredName) {
        try {
          const base64Data = file.buffer.toString("base64");
          const verificationPrompt = `\u0623\u0646\u062A \u0646\u0638\u0627\u0645 \u062A\u062D\u0642\u0642 \u0645\u0646 \u0627\u0644\u0647\u0648\u064A\u0629. \u0633\u0623\u0639\u0631\u0636 \u0639\u0644\u064A\u0643 \u0635\u0648\u0631\u0629 \u0648\u062B\u064A\u0642\u0629 \u0631\u0633\u0645\u064A\u0629 (\u0628\u0637\u0627\u0642\u0629 \u0647\u0648\u064A\u0629 \u0623\u0648 \u062C\u0648\u0627\u0632 \u0633\u0641\u0631 \u0623\u0648 \u0631\u062E\u0635\u0629 \u0642\u064A\u0627\u062F\u0629 \u0623\u0648 \u0633\u062C\u0644 \u062A\u062C\u0627\u0631\u064A)\u060C \u0648\u0645\u0639\u0647\u0627 \u0627\u0644\u0627\u0633\u0645 \u0627\u0644\u0645\u0633\u062C\u064E\u0651\u0644 \u0641\u064A \u062D\u0633\u0627\u0628 \u0627\u0644\u0645\u0633\u062A\u062E\u062F\u0645: "${registeredName}".

\u0627\u0642\u0631\u0623 \u0627\u0644\u0627\u0633\u0645 \u0627\u0644\u0643\u0627\u0645\u0644 \u0627\u0644\u0645\u0637\u0628\u0648\u0639 \u0639\u0644\u0649 \u0627\u0644\u0648\u062B\u064A\u0642\u0629 \u0628\u062F\u0642\u0629 (\u0628\u0627\u0644\u0639\u0631\u0628\u064A\u0629 \u0623\u0648 \u0627\u0644\u0625\u0646\u062C\u0644\u064A\u0632\u064A\u0629 \u0643\u0645\u0627 \u0647\u0648 \u0645\u0643\u062A\u0648\u0628)\u060C \u062B\u0645 \u0642\u0627\u0631\u0646\u0647 \u0628\u0627\u0644\u0627\u0633\u0645 \u0627\u0644\u0645\u0633\u062C\u064E\u0651\u0644 \u0623\u0639\u0644\u0627\u0647 \u0645\u0639 \u0645\u0631\u0627\u0639\u0627\u0629 \u0627\u0644\u0641\u0631\u0648\u0642 \u0627\u0644\u0637\u0628\u064A\u0639\u064A\u0629 (\u062A\u0631\u062A\u064A\u0628 \u0627\u0644\u0627\u0633\u0645 \u0627\u0644\u0623\u0648\u0644/\u0627\u0644\u0623\u062E\u064A\u0631\u060C \u0627\u0644\u0623\u0644\u0642\u0627\u0628\u060C \u0627\u062E\u062A\u0644\u0627\u0641 \u0628\u0633\u064A\u0637 \u0641\u064A \u0627\u0644\u0646\u0642\u062D\u0631\u0629 \u0628\u064A\u0646 \u0627\u0644\u0639\u0631\u0628\u064A\u0629 \u0648\u0627\u0644\u0625\u0646\u062C\u0644\u064A\u0632\u064A\u0629\u060C \u0648\u062C\u0648\u062F/\u063A\u064A\u0627\u0628 \u0627\u0633\u0645 \u0627\u0644\u0623\u0628 \u0623\u0648 \u0627\u0644\u062C\u062F).

\u0623\u062C\u0628 \u062D\u0635\u0631\u0627\u064B \u0628\u0643\u0627\u0626\u0646 JSON \u0635\u0627\u0644\u062D \u0628\u0644\u0627 \u0623\u064A \u0646\u0635 \u0625\u0636\u0627\u0641\u064A \u0642\u0628\u0644\u0647 \u0623\u0648 \u0628\u0639\u062F\u0647\u060C \u0628\u0647\u0630\u0627 \u0627\u0644\u0634\u0643\u0644 \u0628\u0627\u0644\u0636\u0628\u0637:
{"extractedName": "\u0627\u0644\u0627\u0633\u0645 \u0643\u0645\u0627 \u0642\u0631\u0623\u062A\u0647 \u0645\u0646 \u0627\u0644\u0648\u062B\u064A\u0642\u0629\u060C \u0623\u0648 \u0641\u0627\u0631\u063A \u0625\u0646 \u062A\u0639\u0630\u0651\u0631\u062A \u0627\u0644\u0642\u0631\u0627\u0621\u0629", "matchConfidence": "high \u0623\u0648 medium \u0623\u0648 low \u0623\u0648 none", "reasoning": "\u062C\u0645\u0644\u0629 \u0623\u0648 \u062C\u0645\u0644\u062A\u0627\u0646 \u062A\u0634\u0631\u062D\u0627\u0646 \u0642\u0631\u0627\u0631\u0643"}

\u0645\u0639\u0627\u064A\u064A\u0631 \u0627\u0644\u062B\u0642\u0629:
- high: \u0627\u0644\u0627\u0633\u0645\u0627\u0646 \u0645\u062A\u0637\u0627\u0628\u0642\u0627\u0646 \u0628\u0648\u0636\u0648\u062D \u062A\u0627\u0645 (\u062D\u062A\u0649 \u0644\u0648 \u0628\u0627\u062E\u062A\u0644\u0627\u0641 \u062A\u0631\u062A\u064A\u0628 \u0628\u0633\u064A\u0637)
- medium: \u062A\u0634\u0627\u0628\u0647 \u0642\u0648\u064A \u0644\u0643\u0646 \u0644\u064A\u0633 \u062A\u0637\u0627\u0628\u0642\u0627\u064B \u0643\u0627\u0645\u0644\u0627\u064B (\u062D\u0631\u0641 \u0645\u062E\u062A\u0644\u0641\u060C \u0627\u0633\u0645 \u062C\u0632\u0626\u064A)
- low: \u062A\u0634\u0627\u0628\u0647 \u062C\u0632\u0626\u064A \u0641\u0642\u0637 \u0623\u0648 \u0627\u0644\u0635\u0648\u0631\u0629 \u063A\u064A\u0631 \u0648\u0627\u0636\u062D\u0629 \u0628\u0645\u0627 \u064A\u0643\u0641\u064A \u0644\u0644\u062C\u0632\u0645
- none: \u0644\u0627 \u0639\u0644\u0627\u0642\u0629 \u0628\u064A\u0646 \u0627\u0644\u0627\u0633\u0645\u064A\u0646\u060C \u0623\u0648 \u0627\u0644\u0635\u0648\u0631\u0629 \u0644\u064A\u0633\u062A \u0648\u062B\u064A\u0642\u0629 \u0647\u0648\u064A\u0629 \u0623\u0635\u0644\u0627\u064B\u060C \u0623\u0648 \u062A\u0639\u0630\u0651\u0631\u062A \u0642\u0631\u0627\u0621\u062A\u0647\u0627 \u0643\u0644\u064A\u0627\u064B`;
          const response = await client.models.generateContent({
            model: "gemini-3.7-flash",
            contents: {
              parts: [
                { inlineData: { mimeType: file.mimetype, data: base64Data } },
                { text: verificationPrompt }
              ]
            }
          });
          const rawText = (response.text || "").trim();
          const jsonMatch = rawText.match(/\{[\s\S]*\}/);
          if (jsonMatch) {
            const parsed = JSON.parse(jsonMatch[0]);
            extractedName = String(parsed.extractedName || "").trim();
            const conf = String(parsed.matchConfidence || "").toLowerCase();
            matchConfidence = ["high", "medium", "low", "none"].includes(conf) ? conf : "none";
            aiReasoning = String(parsed.reasoning || "").trim() || aiReasoning;
          }
        } catch (aiErr) {
          console.error("KYC AI verification error:", aiErr?.message || aiErr);
        }
      }
      const decision = matchConfidence === "high" ? "auto_verified" : "pending_review";
      const submittedAt = (/* @__PURE__ */ new Date()).toISOString();
      await db.collection("kycDocuments").doc(uid).set({
        idImagePublicId: upload.publicId,
        idType,
        idNumber,
        extractedName,
        matchConfidence,
        aiReasoning,
        decision,
        submittedAt,
        reviewedAt: decision === "auto_verified" ? submittedAt : null,
        reviewedBy: decision === "auto_verified" ? "ai_auto" : null
      });
      await userRef.update({
        kycDetails: { idType, status: decision === "auto_verified" ? "verified" : "pending", submittedAt },
        ...decision === "auto_verified" ? { isKycVerified: true } : {}
      });
      const notifBase = { isRead: false, createdAt: (/* @__PURE__ */ new Date()).toISOString() };
      await db.collection("notifications").add({
        ...notifBase,
        userId: uid,
        type: "system",
        title: decision === "auto_verified" ? "\u062A\u0645 \u062A\u0648\u062B\u064A\u0642 \u0647\u0648\u064A\u062A\u0643 \u062A\u0644\u0642\u0627\u0626\u064A\u0627\u064B \u2713" : "\u0637\u0644\u0628 \u062A\u0648\u062B\u064A\u0642 \u0627\u0644\u0647\u0648\u064A\u0629 \u0642\u064A\u062F \u0627\u0644\u0645\u0631\u0627\u062C\u0639\u0629",
        message: decision === "auto_verified" ? "\u0637\u0627\u0628\u0642\u062A \u0648\u062B\u064A\u0642\u062A\u0643 \u0627\u0633\u0645 \u062D\u0633\u0627\u0628\u0643 \u0628\u0646\u062C\u0627\u062D\u060C \u0648\u062A\u0645 \u062A\u0648\u062B\u064A\u0642 \u0647\u0648\u064A\u062A\u0643 \u0641\u0648\u0631\u0627\u064B." : "\u0627\u0633\u062A\u0644\u0645\u0646\u0627 \u0648\u062B\u064A\u0642\u062A\u0643 \u0648\u0633\u064A\u0631\u0627\u062C\u0639\u0647\u0627 \u0641\u0631\u064A\u0642 \u0644\u064A\u062A\u064A\u0631\u064A\u0648\u0645 \u064A\u062F\u0648\u064A\u0627\u064B \u062E\u0644\u0627\u0644 24 \u0625\u0644\u0649 48 \u0633\u0627\u0639\u0629."
      });
      if (decision === "pending_review") {
        const adminsSnap = await db.collection("users").where("role", "==", "admin").get();
        await Promise.all(
          adminsSnap.docs.map(
            (adminDoc) => db.collection("notifications").add({
              ...notifBase,
              userId: adminDoc.id,
              actorId: uid,
              type: "system",
              title: "\u0637\u0644\u0628 \u062A\u0648\u062B\u064A\u0642 \u0647\u0648\u064A\u0629 \u062C\u062F\u064A\u062F \u0628\u0627\u0646\u062A\u0638\u0627\u0631 \u0627\u0644\u0645\u0631\u0627\u062C\u0639\u0629",
              message: `\u0642\u062F\u0651\u0645 ${registeredName || "\u0645\u0633\u062A\u062E\u062F\u0645"} \u0648\u062B\u064A\u0642\u0629 \u062A\u0648\u062B\u064A\u0642 \u062A\u062D\u062A\u0627\u062C \u0645\u0631\u0627\u062C\u0639\u0629 \u064A\u062F\u0648\u064A\u0629 (\u062B\u0642\u0629 \u0627\u0644\u0645\u0637\u0627\u0628\u0642\u0629 \u0627\u0644\u0622\u0644\u064A\u0629: ${matchConfidence}).`
            })
          )
        );
      }
      res.json({
        success: true,
        status: decision === "auto_verified" ? "verified" : "pending",
        message: decision === "auto_verified" ? "\u062A\u0645 \u062A\u0648\u062B\u064A\u0642 \u0647\u0648\u064A\u062A\u0643 \u062A\u0644\u0642\u0627\u0626\u064A\u0627\u064B \u0628\u0646\u062C\u0627\u062D \u2713" : "\u062A\u0645 \u0625\u0631\u0633\u0627\u0644 \u0637\u0644\u0628\u0643 \u0648\u0647\u0648 \u0627\u0644\u0622\u0646 \u0642\u064A\u062F \u0627\u0644\u0645\u0631\u0627\u062C\u0639\u0629 \u0627\u0644\u064A\u062F\u0648\u064A\u0629."
      });
    } catch (err) {
      if (err?.message === "missing_auth_token") {
        return res.status(401).json({ error: "auth_required", message: "\u064A\u062A\u0637\u0644\u0628 \u0627\u0644\u062A\u0648\u062B\u064A\u0642 \u062A\u0633\u062C\u064A\u0644 \u0627\u0644\u062F\u062E\u0648\u0644 \u0623\u0648\u0644\u0627\u064B." });
      }
      console.error("KYC submit error:", err?.message || err);
      res.status(500).json({ error: "kyc_submit_failed", message: "\u062A\u0639\u0630\u0631 \u0625\u0631\u0633\u0627\u0644 \u0637\u0644\u0628 \u0627\u0644\u062A\u0648\u062B\u064A\u0642. \u062D\u0627\u0648\u0644 \u0645\u062C\u062F\u062F\u0627\u064B." });
    }
  });
  app2.get("/api/kyc/document/:userId", async (req, res) => {
    if (!isAdminConfigured()) {
      return res.status(503).json({ error: "not_configured" });
    }
    try {
      const { uid } = await verifyRequestAuth(req.headers.authorization);
      const db = getAdminDb();
      const callerSnap = await db.collection("users").doc(uid).get();
      const callerData = callerSnap.exists ? callerSnap.data() : {};
      const isAdminCaller = callerData.role === "admin" || String(callerData.email || "").toLowerCase() === "brnardtsho@gmail.com";
      if (!isAdminCaller) {
        return res.status(403).json({ error: "forbidden", message: "\u0645\u0631\u0627\u062C\u0639\u0629 \u0648\u062B\u0627\u0626\u0642 \u0627\u0644\u062A\u0648\u062B\u064A\u0642 \u0644\u0644\u0623\u062F\u0645\u0646 \u0641\u0642\u0637." });
      }
      const docSnap = await db.collection("kycDocuments").doc(req.params.userId).get();
      if (!docSnap.exists) {
        return res.status(404).json({ error: "not_found", message: "\u0644\u0627 \u062A\u0648\u062C\u062F \u0648\u062B\u064A\u0642\u0629 \u062A\u0648\u062B\u064A\u0642 \u0644\u0647\u0630\u0627 \u0627\u0644\u0645\u0633\u062A\u062E\u062F\u0645." });
      }
      const data = docSnap.data();
      const imageUrl = getSignedKycImageUrl(data.idImagePublicId);
      res.json({
        imageUrl,
        idType: data.idType,
        idNumber: data.idNumber,
        extractedName: data.extractedName,
        matchConfidence: data.matchConfidence,
        aiReasoning: data.aiReasoning,
        decision: data.decision,
        submittedAt: data.submittedAt
      });
    } catch (err) {
      if (err?.message === "missing_auth_token") {
        return res.status(401).json({ error: "auth_required" });
      }
      console.error("KYC document fetch error:", err?.message || err);
      res.status(500).json({ error: "fetch_failed", message: "\u062A\u0639\u0630\u0631 \u062C\u0644\u0628 \u0628\u064A\u0627\u0646\u0627\u062A \u0627\u0644\u0648\u062B\u064A\u0642\u0629." });
    }
  });
  app2.get("/api/social/status", (req, res) => {
    res.json({
      telegram: isTelegramVerificationConfigured(),
      youtube: isYoutubeVerificationConfigured()
    });
  });
  app2.post("/api/social/verify-telegram", async (req, res) => {
    if (!isTelegramVerificationConfigured()) {
      return res.status(503).json({
        error: "telegram_not_configured",
        message: "\u0627\u0644\u062A\u062D\u0642\u0642 \u0645\u0646 \u062A\u064A\u0644\u064A\u062C\u0631\u0627\u0645 \u063A\u064A\u0631 \u0645\u0641\u0639\u0651\u0644 \u0639\u0644\u0649 \u0647\u0630\u0627 \u0627\u0644\u062E\u0627\u062F\u0645 \u0628\u0639\u062F."
      });
    }
    try {
      const { uid, isAnonymous } = await verifyRequestAuth(req.headers.authorization);
      if (isAnonymous) {
        return res.status(403).json({
          error: "registered_members_only",
          message: "\u064A\u062C\u0628 \u0625\u0646\u0634\u0627\u0621 \u062D\u0633\u0627\u0628 \u0645\u0633\u062C\u064E\u0651\u0644 (\u0648\u0644\u064A\u0633 \u062A\u0635\u0641\u062D\u0627\u064B \u0643\u0632\u0627\u0626\u0631) \u0644\u062A\u0644\u0642\u064A \u0645\u0643\u0627\u0641\u0623\u0629 \u0627\u0644\u062A\u062D\u0642\u0642."
        });
      }
      const { campaignId, widgetData } = req.body || {};
      if (!campaignId || !widgetData) {
        return res.status(400).json({ error: "missing_params" });
      }
      const db = getAdminDb();
      const campaignSnap = await db.collection("campaigns").doc(campaignId).get();
      if (!campaignSnap.exists) {
        return res.status(404).json({ error: "campaign_not_found" });
      }
      const campaign = campaignSnap.data() || {};
      if (campaign.promotionKind !== "telegram" || !campaign.destinationUrl) {
        return res.status(400).json({ error: "not_a_telegram_campaign" });
      }
      const result = await verifyTelegramMembership(widgetData, campaign.destinationUrl);
      let rewarded = false;
      if (result.verified) {
        const rewardResult = await recordVerificationAndReward(campaignId, uid, "telegram", {
          telegramUserId: result.telegramUserId,
          telegramUsername: result.telegramUsername || null
        });
        rewarded = rewardResult.rewarded;
      }
      res.json({ verified: result.verified, rewarded });
    } catch (err) {
      const status = err?.message === "missing_auth_token" ? 401 : 400;
      res.status(status).json({ error: "telegram_verify_failed", message: err?.message || "\u062A\u0639\u0630\u0631 \u0627\u0644\u062A\u062D\u0642\u0642 \u0645\u0646 \u0627\u0644\u0627\u0646\u0636\u0645\u0627\u0645." });
    }
  });
  app2.post("/api/social/verify-youtube", async (req, res) => {
    try {
      const { uid, isAnonymous } = await verifyRequestAuth(req.headers.authorization);
      if (isAnonymous) {
        return res.status(403).json({
          error: "registered_members_only",
          message: "\u064A\u062C\u0628 \u0625\u0646\u0634\u0627\u0621 \u062D\u0633\u0627\u0628 \u0645\u0633\u062C\u064E\u0651\u0644 (\u0648\u0644\u064A\u0633 \u062A\u0635\u0641\u062D\u0627\u064B \u0643\u0632\u0627\u0626\u0631) \u0644\u062A\u0644\u0642\u064A \u0645\u0643\u0627\u0641\u0623\u0629 \u0627\u0644\u062A\u062D\u0642\u0642."
        });
      }
      const { campaignId, accessToken } = req.body || {};
      if (!campaignId || !accessToken) {
        return res.status(400).json({ error: "missing_params" });
      }
      const db = getAdminDb();
      const campaignSnap = await db.collection("campaigns").doc(campaignId).get();
      if (!campaignSnap.exists) {
        return res.status(404).json({ error: "campaign_not_found" });
      }
      const campaign = campaignSnap.data() || {};
      if (campaign.promotionKind !== "youtube" || !campaign.destinationUrl) {
        return res.status(400).json({ error: "not_a_youtube_campaign" });
      }
      const result = await verifyYoutubeSubscription(accessToken, campaign.destinationUrl);
      let rewarded = false;
      if (result.verified) {
        const rewardResult = await recordVerificationAndReward(campaignId, uid, "youtube");
        rewarded = rewardResult.rewarded;
      }
      res.json({ verified: result.verified, rewarded });
    } catch (err) {
      const status = err?.message === "missing_auth_token" ? 401 : 400;
      res.status(status).json({ error: "youtube_verify_failed", message: err?.message || "\u062A\u0639\u0630\u0631 \u0627\u0644\u062A\u062D\u0642\u0642 \u0645\u0646 \u0627\u0644\u0627\u0634\u062A\u0631\u0627\u0643." });
    }
  });
  if (process.env.NODE_ENV !== "production") {
    const vite = await (0, import_vite.createServer)({
      server: { middlewareMode: true },
      appType: "spa"
    });
    app2.use(vite.middlewares);
  } else {
    let injectOgTags = function(indexPath, pageUrl, title, rawDescription, image, ogType) {
      const safeTitle = escapeHtmlAttr(title || "LITERIUM");
      const cleanDescription = String(rawDescription || "").replace(/\s+/g, " ").trim();
      const description = escapeHtmlAttr(
        cleanDescription.length > 200 ? cleanDescription.slice(0, 197) + "..." : cleanDescription
      );
      const safeImage = image && image.startsWith("http") ? image : null;
      let html = import_fs2.default.readFileSync(indexPath, "utf-8");
      html = html.replace(/<title>[\s\S]*?<\/title>/, `<title>${safeTitle} | LITERIUM</title>`);
      html = html.replace(/<meta name="description"[^>]*>/, `<meta name="description" content="${description}" />`);
      const ogTags = `
    <meta property="og:type" content="${ogType}" />
    <meta property="og:site_name" content="LITERIUM" />
    <meta property="og:title" content="${safeTitle}" />
    <meta property="og:description" content="${description}" />
    <meta property="og:url" content="${escapeHtmlAttr(pageUrl)}" />
    ${safeImage ? `<meta property="og:image" content="${escapeHtmlAttr(safeImage)}" />` : ""}
    <meta name="twitter:card" content="${safeImage ? "summary_large_image" : "summary"}" />
    <meta name="twitter:title" content="${safeTitle}" />
    <meta name="twitter:description" content="${description}" />
    ${safeImage ? `<meta name="twitter:image" content="${escapeHtmlAttr(safeImage)}" />` : ""}
  </head>`;
      return html.replace("</head>", ogTags);
    };
    const distPath = import_path.default.join(process.cwd(), "dist");
    app2.use(import_express.default.static(distPath, { dotfiles: "allow" }));
    const escapeHtmlAttr = (s) => String(s || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
    app2.get("*", async (req, res) => {
      const indexPath = import_path.default.join(distPath, "index.html");
      try {
        const articleId = typeof req.query.article === "string" ? req.query.article : null;
        const tweetId = typeof req.query.tweet === "string" ? req.query.tweet : null;
        const pageUrl = `${req.protocol}://${req.get("host")}${req.originalUrl}`;
        if (articleId && isAdminConfigured()) {
          const db = getAdminDb();
          const snap = await db.collection("articles").doc(articleId).get();
          if (snap.exists) {
            const art = snap.data() || {};
            const image = typeof art.featuredImage === "string" ? art.featuredImage : null;
            const html = injectOgTags(indexPath, pageUrl, art.title || "LITERIUM", art.description || "", image, "article");
            res.set("Content-Type", "text/html; charset=utf-8");
            return res.send(html);
          }
        }
        if (tweetId && isAdminConfigured()) {
          const db = getAdminDb();
          const snap = await db.collection("tweets").doc(tweetId).get();
          if (snap.exists) {
            const tw = snap.data() || {};
            const title = tw.authorName ? `\u062A\u063A\u0631\u064A\u062F\u0629 ${tw.authorName} \u0639\u0644\u0649 LITERIUM` : "\u062A\u063A\u0631\u064A\u062F\u0629 \u0639\u0644\u0649 LITERIUM";
            const tweetImage = tw.mediaType !== "video" && typeof tw.imageUrl === "string" ? tw.imageUrl : null;
            const html = injectOgTags(indexPath, pageUrl, title, tw.content || "", tweetImage, "website");
            res.set("Content-Type", "text/html; charset=utf-8");
            return res.send(html);
          }
        }
      } catch (err) {
        console.error("OG tag injection error:", err?.message || err);
      }
      res.sendFile(indexPath);
    });
  }
  app2.listen(PORT, "0.0.0.0", () => {
    console.log(`LITERIUM Server running on http://0.0.0.0:${PORT}`);
  });
}
startServer();
//# sourceMappingURL=server.cjs.map
