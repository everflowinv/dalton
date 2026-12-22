package io.dalton.shell

import android.app.Activity
import android.app.AlertDialog
import android.content.Intent
import android.content.pm.PackageInfo
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.provider.Settings
import android.widget.Toast
import androidx.core.content.FileProvider
import java.io.File
import java.io.FileOutputStream
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest
import java.util.concurrent.Executors

class UpdateChecker(
    private val activity: Activity,
    private val prefs: ShellPrefs,
) {
    private val appContext = activity.applicationContext
    private val executor = Executors.newSingleThreadExecutor()
    private val mainHandler = Handler(Looper.getMainLooper())
    @Volatile private var isChecking = false
    @Volatile private var isDownloading = false
    private var dialogShowing = false
    private var lastAttemptElapsedMs = -1L
    private var resumed = false

    private val scheduledRunnable = Runnable {
        checkIfDue()
    }

    fun onResume() {
        resumed = true
        resumePendingInstallIfAny()
        val manifestUrl = buildManifestUrl() ?: return
        val remaining = remainingIntervalMs()
        if (remaining <= 0L) {
            checkIfDue(manifestUrl)
        } else {
            scheduleNext(remaining)
        }
    }

    fun onPause() {
        resumed = false
        mainHandler.removeCallbacks(scheduledRunnable)
    }

    private fun buildManifestUrl(): String? {
        val base = BuildConfig.UPDATE_FEED.trim().trimEnd('/')
        if (base.isEmpty() || !UpdateManifest.isHttpsUrl(base)) return null
        return Uri.parse(base).buildUpon()
            .appendPath(UpdateManifest.MANIFEST_FILENAME)
            .build()
            .toString()
    }

    private fun remainingIntervalMs(): Long {
        if (lastAttemptElapsedMs >= 0L) {
            val sinceAttempt = SystemClock.elapsedRealtime() - lastAttemptElapsedMs
            return (CHECK_INTERVAL_MS - sinceAttempt).coerceAtLeast(0L)
        }
        val sinceSuccess = System.currentTimeMillis() - prefs.lastUpdateCheckMs
        return (CHECK_INTERVAL_MS - sinceSuccess).coerceAtLeast(0L)
    }

    private fun scheduleNext(delayMs: Long) {
        mainHandler.removeCallbacks(scheduledRunnable)
        mainHandler.postDelayed(scheduledRunnable, delayMs.coerceAtLeast(1_000L))
    }

    private fun checkIfDue(manifestUrl: String? = buildManifestUrl()) {
        if (manifestUrl == null || isChecking || isDownloading || dialogShowing) return
        if (remainingIntervalMs() > 0L) {
            scheduleNext(remainingIntervalMs())
            return
        }

        isChecking = true
        lastAttemptElapsedMs = SystemClock.elapsedRealtime()
        scheduleNext(CHECK_INTERVAL_MS)
        executor.execute {
            try {
                val json = fetchHttpsText(manifestUrl)
                prefs.lastUpdateCheckMs = System.currentTimeMillis()
                val manifest = UpdateManifest.parse(json, manifestUrl) ?: return@execute
                if (manifest.versionCode > BuildConfig.VERSION_CODE &&
                    manifest.versionCode != prefs.dismissedVersionCode
                ) {
                    mainHandler.post { promptUpdate(manifest) }
                }
            } catch (_: Exception) {
                // Wait for the next 6h interval or next cold start before retrying.
            } finally {
                isChecking = false
            }
        }
    }

    private fun promptUpdate(manifest: UpdateManifest) {
        if (activity.isFinishing || activity.isDestroyed || dialogShowing) return
        dialogShowing = true
        val message = activity.getString(
            R.string.update_dialog_message,
            manifest.versionName,
            BuildConfig.VERSION_NAME,
        )
        AlertDialog.Builder(activity)
            .setTitle(R.string.update_dialog_title)
            .setMessage(message)
            .setPositiveButton(R.string.update_action_install) { _, _ ->
                dialogShowing = false
                startDownload(manifest)
            }
            .setNegativeButton(R.string.update_action_later) { _, _ ->
                dialogShowing = false
                prefs.dismissedVersionCode = manifest.versionCode
            }
            .setOnCancelListener {
                dialogShowing = false
            }
            .show()
    }

    private fun startDownload(manifest: UpdateManifest) {
        if (isDownloading) return
        if (!UpdateManifest.isHttpsUrl(manifest.url)) {
            showToast(activity.getString(R.string.update_failed))
            return
        }

        isDownloading = true
        showToast(activity.getString(R.string.update_downloading))
        executor.execute {
            val dir = File(appContext.cacheDir, "updates").apply { mkdirs() }
            // Clean stale update APKs / temp files before starting a new download.
            dir.listFiles()?.forEach { runCatching { it.delete() } }
            prefs.clearPendingUpdate()

            val finalName = "update-${manifest.versionCode}.apk"
            val tmpFile = File(dir, "$finalName.tmp")
            val finalFile = File(dir, finalName)
            try {
                val (digest, bytes) = downloadHttpsFileWithSha256(manifest.url, tmpFile)
                if (!digest.equals(manifest.sha256, ignoreCase = true) ||
                    (manifest.size != null && bytes != manifest.size)
                ) {
                    tmpFile.delete()
                    mainHandler.post { showToast(activity.getString(R.string.update_checksum_failed)) }
                    return@execute
                }
                if (!verifyArchivePackage(tmpFile, manifest.versionCode)) {
                    tmpFile.delete()
                    mainHandler.post { showToast(activity.getString(R.string.update_invalid_package)) }
                    return@execute
                }
                check(tmpFile.renameTo(finalFile)) { "Could not move the verified update into place" }
                prefs.pendingUpdateVersionCode = manifest.versionCode
                prefs.pendingUpdateSha256 = manifest.sha256
                prefs.pendingUpdateFile = finalName

                mainHandler.post {
                    if (resumed) {
                        installPendingFile(finalFile, manifest.versionCode, manifest.sha256)
                    }
                }
            } catch (_: Exception) {
                tmpFile.delete()
                finalFile.delete()
                mainHandler.post { showToast(activity.getString(R.string.update_failed)) }
            } finally {
                isDownloading = false
            }
        }
    }

    private fun resumePendingInstallIfAny() {
        val fileName = prefs.pendingUpdateFile
        val expectedVersion = prefs.pendingUpdateVersionCode
        val expectedSha = prefs.pendingUpdateSha256
        if (fileName.isEmpty() || expectedVersion <= 0 || expectedSha.isEmpty()) return
        if (expectedVersion <= BuildConfig.VERSION_CODE) {
            cleanupPendingFile(fileName)
            return
        }
        val apkFile = File(File(appContext.cacheDir, "updates"), fileName)
        if (!apkFile.isFile) {
            prefs.clearPendingUpdate()
            return
        }
        installPendingFile(apkFile, expectedVersion, expectedSha)
    }

    private fun installPendingFile(apkFile: File, expectedVersion: Int, expectedSha: String) {
        // The finished download and the return to the foreground can both arrive here.
        if (activity.isFinishing || activity.isDestroyed || dialogShowing) return
        if (!activity.packageManager.canRequestPackageInstalls()) {
            dialogShowing = true
            AlertDialog.Builder(activity)
                .setTitle(R.string.update_permission_title)
                .setMessage(R.string.update_permission_message)
                .setPositiveButton(R.string.update_permission_open_settings) { _, _ ->
                    val intent = Intent(
                        Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                        Uri.parse("package:${activity.packageName}"),
                    )
                    runCatching { activity.startActivity(intent) }
                }
                .setNegativeButton(android.R.string.cancel) { _, _ ->
                    cleanupPendingFile(apkFile.name)
                }
                .setOnDismissListener { dialogShowing = false }
                .show()
            return
        }

        executor.execute {
            val validDigest = runCatching { sha256OfFile(apkFile).equals(expectedSha, ignoreCase = true) }
                .getOrDefault(false)
            if (!validDigest || !verifyArchivePackage(apkFile, expectedVersion)) {
                apkFile.delete()
                prefs.clearPendingUpdate()
                mainHandler.post { showToast(activity.getString(R.string.update_invalid_package)) }
                return@execute
            }
            mainHandler.post {
                if (activity.isFinishing || activity.isDestroyed) return@post
                val uri = FileProvider.getUriForFile(
                    activity,
                    "${activity.packageName}.fileprovider",
                    apkFile,
                )
                val intent = Intent(Intent.ACTION_VIEW).apply {
                    setDataAndType(uri, "application/vnd.android.package-archive")
                    addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
                }
                runCatching {
                    activity.startActivity(intent)
                    prefs.clearPendingUpdate()
                }.onFailure {
                    showToast(activity.getString(R.string.update_failed))
                }
            }
        }
    }

    private fun cleanupPendingFile(fileName: String) {
        runCatching { File(File(appContext.cacheDir, "updates"), fileName).delete() }
        prefs.clearPendingUpdate()
    }

    @Suppress("DEPRECATION")
    private fun verifyArchivePackage(apkFile: File, expectedVersionCode: Int): Boolean {
        val pm = appContext.packageManager
        val flags = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            PackageManager.GET_SIGNING_CERTIFICATES
        } else {
            PackageManager.GET_SIGNATURES
        }
        val archiveInfo = pm.getPackageArchiveInfo(apkFile.absolutePath, flags) ?: return false
        if (archiveInfo.packageName != appContext.packageName) return false
        val archiveVersion = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            archiveInfo.longVersionCode
        } else {
            archiveInfo.versionCode.toLong()
        }
        if (archiveVersion <= BuildConfig.VERSION_CODE.toLong() ||
            archiveVersion != expectedVersionCode.toLong()
        ) {
            return false
        }
        val ownInfo = runCatching { pm.getPackageInfo(appContext.packageName, flags) }.getOrNull()
            ?: return false
        val archiveSigners = signerDigests(archiveInfo)
        val ownSigners = signerDigests(ownInfo)
        return archiveSigners.isNotEmpty() && ownSigners.isNotEmpty() && archiveSigners == ownSigners
    }

    @Suppress("DEPRECATION")
    private fun signerDigests(info: PackageInfo): Set<String> {
        val signatures = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            val signingInfo = info.signingInfo ?: return emptySet()
            if (signingInfo.hasMultipleSigners()) {
                signingInfo.apkContentsSigners
            } else {
                signingInfo.signingCertificateHistory
            }
        } else {
            info.signatures
        } ?: return emptySet()
        return signatures.map { sig ->
            MessageDigest.getInstance("SHA-256")
                .digest(sig.toByteArray())
                .joinToString("") { "%02x".format(it) }
        }.toSet()
    }

    private fun sha256OfFile(file: File): String {
        val md = MessageDigest.getInstance("SHA-256")
        file.inputStream().use { input ->
            val buf = ByteArray(16 * 1024)
            while (true) {
                val n = input.read(buf)
                if (n <= 0) break
                md.update(buf, 0, n)
            }
        }
        return md.digest().joinToString("") { "%02x".format(it) }
    }

    private fun fetchHttpsText(initialUrl: String): String {
        val conn = openSafeHttpsConnection(initialUrl)
        try {
            if (conn.responseCode !in 200..299) {
                throw IllegalStateException("HTTP ${conn.responseCode}")
            }
            return conn.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() }
        } finally {
            conn.disconnect()
        }
    }

    private fun downloadHttpsFileWithSha256(initialUrl: String, outFile: File): Pair<String, Long> {
        val conn = openSafeHttpsConnection(initialUrl)
        val md = MessageDigest.getInstance("SHA-256")
        var total = 0L
        try {
            if (conn.responseCode !in 200..299) {
                throw IllegalStateException("HTTP ${conn.responseCode}")
            }
            conn.inputStream.use { input ->
                FileOutputStream(outFile).use { output ->
                    val buffer = ByteArray(16 * 1024)
                    while (true) {
                        val read = input.read(buffer)
                        if (read <= 0) break
                        md.update(buffer, 0, read)
                        output.write(buffer, 0, read)
                        total += read
                    }
                }
            }
        } finally {
            conn.disconnect()
        }
        return md.digest().joinToString("") { "%02x".format(it) } to total
    }

    private fun openSafeHttpsConnection(initialUrl: String): HttpURLConnection {
        var currentUrl = initialUrl
        var redirects = 0
        while (redirects <= MAX_REDIRECTS) {
            if (!UpdateManifest.isHttpsUrl(currentUrl)) {
                throw SecurityException("Update URL must be HTTPS")
            }
            val conn = (URL(currentUrl).openConnection() as HttpURLConnection).apply {
                instanceFollowRedirects = false
                connectTimeout = 10_000
                readTimeout = 60_000
                requestMethod = "GET"
            }
            val code = conn.responseCode
            if (code in 300..399) {
                val location = conn.getHeaderField("Location")
                conn.disconnect()
                if (location.isNullOrBlank()) {
                    throw IllegalStateException("Redirect missing Location")
                }
                val nextUrl = URL(URL(currentUrl), location).toString()
                if (!UpdateManifest.isHttpsUrl(nextUrl)) {
                    throw SecurityException("Refusing non-HTTPS update redirect")
                }
                currentUrl = nextUrl
                redirects++
                continue
            }
            return conn
        }
        throw IllegalStateException("Too many redirects")
    }

    private fun showToast(message: String) {
        Toast.makeText(activity, message, Toast.LENGTH_LONG).show()
    }

    companion object {
        private const val CHECK_INTERVAL_MS = 6L * 60L * 60L * 1000L
        private const val MAX_REDIRECTS = 5
    }
}
