package io.dalton.shell

import android.content.Context

class ShellPrefs(context: Context) {
    private val prefs = context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    var serverOrigin: String
        get() = prefs.getString(KEY_SERVER_ORIGIN, "").orEmpty()
        set(value) {
            prefs.edit().putString(KEY_SERVER_ORIGIN, value.trim()).apply()
        }

    var dismissedVersionCode: Int
        get() = prefs.getInt(KEY_DISMISSED_VERSION_CODE, 0)
        set(value) {
            prefs.edit().putInt(KEY_DISMISSED_VERSION_CODE, value).apply()
        }

    var lastUpdateCheckMs: Long
        get() = prefs.getLong(KEY_LAST_UPDATE_CHECK_MS, 0L)
        set(value) {
            prefs.edit().putLong(KEY_LAST_UPDATE_CHECK_MS, value).apply()
        }

    var pendingUpdateVersionCode: Int
        get() = prefs.getInt(KEY_PENDING_UPDATE_VERSION_CODE, 0)
        set(value) {
            prefs.edit().putInt(KEY_PENDING_UPDATE_VERSION_CODE, value).apply()
        }

    var pendingUpdateSha256: String
        get() = prefs.getString(KEY_PENDING_UPDATE_SHA256, "").orEmpty()
        set(value) {
            prefs.edit().putString(KEY_PENDING_UPDATE_SHA256, value.trim().lowercase()).apply()
        }

    var pendingUpdateFile: String
        get() = prefs.getString(KEY_PENDING_UPDATE_FILE, "").orEmpty()
        set(value) {
            prefs.edit().putString(KEY_PENDING_UPDATE_FILE, value.trim()).apply()
        }

    fun clearPendingUpdate() {
        prefs.edit()
            .remove(KEY_PENDING_UPDATE_VERSION_CODE)
            .remove(KEY_PENDING_UPDATE_SHA256)
            .remove(KEY_PENDING_UPDATE_FILE)
            .apply()
    }

    companion object {
        private const val PREFS_NAME = "dalton_shell"
        private const val KEY_SERVER_ORIGIN = "server_origin"
        private const val KEY_DISMISSED_VERSION_CODE = "dismissed_version_code"
        private const val KEY_LAST_UPDATE_CHECK_MS = "last_update_check_ms"
        private const val KEY_PENDING_UPDATE_VERSION_CODE = "pending_update_version_code"
        private const val KEY_PENDING_UPDATE_SHA256 = "pending_update_sha256"
        private const val KEY_PENDING_UPDATE_FILE = "pending_update_file"
    }
}
