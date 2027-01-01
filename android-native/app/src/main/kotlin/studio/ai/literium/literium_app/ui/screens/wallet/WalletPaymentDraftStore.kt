package studio.ai.literium.literium_app.ui.screens.wallet

import android.content.Context
import android.content.SharedPreferences
import java.security.MessageDigest
import java.util.UUID

/**
 * Device-local idempotency helper for the native wallet.
 *
 * Preference names and values contain only a per-user digest, operation
 * fingerprint and random idempotency key. No destination, transaction
 * reference, wallet address, bank details or provider credential is stored.
 */
class WalletPaymentDraftStore(
    context: Context,
    userId: String
) {
    private val preferences: SharedPreferences = context.applicationContext.getSharedPreferences(
        "literium_wallet_payment_drafts_v1",
        Context.MODE_PRIVATE
    )
    private val userScope = sha256(userId)

    fun getAutomaticKey(rail: String, amount: Double): String {
        val cents = amountCents(amount)
        val prefix = "v1:$userScope:auto:$rail:"
        val fingerprint = sha256("$rail|$cents")
        return getOrCreate("$prefix$fingerprint", prefix, maxEntries = 20)
    }

    fun rotateAutomaticKey(rail: String, amount: Double): String {
        val cents = amountCents(amount)
        val prefix = "v1:$userScope:auto:$rail:"
        val fingerprint = sha256("$rail|$cents")
        val preferenceKey = "$prefix$fingerprint"
        val key = UUID.randomUUID().toString()
        writeKey(preferenceKey, key)
        prune(prefix, preferenceKey, maxEntries = 20)
        return key
    }

    fun getManualRequestKey(
        mode: String,
        amount: Double,
        method: String,
        referenceOrDestination: String
    ): String {
        val prefix = "v1:$userScope:manual:$mode:"
        val fingerprint = sha256(
            listOf(
                mode,
                amountCents(amount).toString(),
                method.trim(),
                referenceOrDestination.trim()
            ).joinToString("\u0000")
        )
        return getOrCreate("$prefix$fingerprint", prefix, maxEntries = 20)
    }

    fun clearManualRequestKey(
        mode: String,
        amount: Double,
        method: String,
        referenceOrDestination: String,
        expectedKey: String
    ) {
        val prefix = "v1:$userScope:manual:$mode:"
        val fingerprint = sha256(
            listOf(
                mode,
                amountCents(amount).toString(),
                method.trim(),
                referenceOrDestination.trim()
            ).joinToString("\u0000")
        )
        val preferenceKey = "$prefix$fingerprint"
        if (readKey(preferenceKey) == expectedKey) {
            preferences.edit().remove(preferenceKey).apply()
        }
    }

    private fun getOrCreate(preferenceKey: String, prefix: String, maxEntries: Int): String {
        readKey(preferenceKey)?.let { return it }
        val key = UUID.randomUUID().toString()
        writeKey(preferenceKey, key)
        prune(prefix, preferenceKey, maxEntries)
        return key
    }

    private fun readKey(preferenceKey: String): String? {
        val raw = runCatching { preferences.getString(preferenceKey, null) }.getOrNull() ?: return null
        val key = raw.substringBefore('|')
        return key.takeIf { UUID_PATTERN.matches(it) }
    }

    private fun writeKey(preferenceKey: String, key: String) {
        preferences.edit()
            .putString(preferenceKey, "$key|\${System.currentTimeMillis()}")
            .apply()
    }

    private fun prune(prefix: String, keepKey: String, maxEntries: Int) {
        val oldKeys = runCatching {
            preferences.all.entries
                .filter { (name, value) -> name.startsWith(prefix) && value is String && name != keepKey }
                .sortedBy { (_, value) -> (value as String).substringAfter('|', "0").toLongOrNull() ?: 0L }
                .map { it.key }
        }.getOrDefault(emptyList())
        val allCount = runCatching { preferences.all.keys.count { it.startsWith(prefix) } }.getOrDefault(0)
        val removeCount = (allCount - maxEntries).coerceAtLeast(0)
        if (removeCount > 0) {
            preferences.edit().apply {
                oldKeys.take(removeCount).forEach { remove(it) }
            }.apply()
        }
    }

    private fun amountCents(amount: Double): Long =
        if (amount.isFinite()) kotlin.math.round(amount * 100.0).toLong() else 0L

    private fun sha256(value: String): String {
        val bytes = MessageDigest.getInstance("SHA-256").digest(value.toByteArray(Charsets.UTF_8))
        return bytes.joinToString("") { byte -> "%02x".format(byte) }
    }

    private companion object {
        val UUID_PATTERN = Regex("^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89aAbB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$")
    }
}
