package io.dalton.shell

import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.os.Handler
import android.os.Looper
import android.provider.MediaStore
import android.util.Base64
import android.webkit.CookieManager
import android.webkit.MimeTypeMap
import android.webkit.URLUtil
import android.widget.Toast
import androidx.core.content.FileProvider
import java.io.File
import java.io.FileOutputStream
import java.io.InputStream
import java.net.HttpURLConnection
import java.net.URL
import java.util.UUID
import java.util.concurrent.Executors

class Downloads(context: Context, private val serverOrigin: String) {
    private val appContext = context.applicationContext
    private val executor = Executors.newSingleThreadExecutor()
    private val mainHandler = Handler(Looper.getMainLooper())
    // Guarded by executor thread (all blob operations run serially on executor).
    private val blobStreams = mutableMapOf<String, BlobTransfer>()

    private class BlobTransfer(
        val file: File,
        val stream: FileOutputStream,
        val filename: String,
        val mimeType: String,
        var bytesWritten: Long = 0L,
    )

    fun startHttpDownload(
        url: String,
        userAgent: String?,
        contentDisposition: String?,
        mimeType: String?,
        explicitFilename: String? = null,
    ) {
        if (!isAllowedDownloadUrl(url)) {
            showToast(appContext.getString(R.string.download_blocked))
            return
        }
        val rawName = explicitFilename?.takeIf { it.isNotBlank() }
            ?: URLUtil.guessFileName(url, contentDisposition, mimeType)
        val safeName = sanitizeFilename(rawName)
        val resolvedMime = resolveMimeType(safeName, mimeType)
        val cookie = if (UrlPolicy.isSameOrigin(url, serverOrigin)) {
            CookieManager.getInstance().getCookie(url)
        } else {
            null
        }

        showToast(appContext.getString(R.string.download_started, safeName))
        executor.execute {
            val saved = downloadFollowingSafeRedirects(
                initialUrl = url,
                userAgent = userAgent,
                cookie = cookie,
                safeName = safeName,
                mimeType = resolvedMime,
            )
            mainHandler.post {
                if (saved != null) {
                    shareUri(saved, safeName, resolvedMime)
                } else {
                    showToast(appContext.getString(R.string.download_failed, safeName))
                }
            }
        }
    }

    fun onBlobStart(
        rawId: String,
        rawFilename: String?,
        rawMime: String?,
        onAck: (Boolean) -> Unit,
    ) {
        val id = sanitizeId(rawId)
        executor.execute {
            cancelBlobLocked(id)
            val safeName = sanitizeFilename(rawFilename)
            val resolvedMime = resolveMimeType(safeName, rawMime)
            val dir = File(appContext.cacheDir, "downloads").apply { mkdirs() }
            val file = File(dir, "blob-$id.tmp")
            val ok = try {
                val stream = FileOutputStream(file)
                blobStreams[id] = BlobTransfer(file, stream, safeName, resolvedMime)
                true
            } catch (_: Exception) {
                file.delete()
                false
            }
            mainHandler.post { onAck(ok) }
        }
    }

    fun onBlobChunk(rawId: String, base64Data: String, onAck: (Boolean) -> Unit) {
        val id = sanitizeId(rawId)
        executor.execute {
            val transfer = blobStreams[id]
            if (transfer == null) {
                mainHandler.post { onAck(false) }
                return@execute
            }
            val ok = try {
                val chunk = Base64.decode(base64Data, Base64.DEFAULT)
                if (transfer.bytesWritten + chunk.size > MAX_BLOB_BYTES) {
                    cancelBlobLocked(id)
                    mainHandler.post {
                        showToast(appContext.getString(R.string.download_failed, transfer.filename))
                    }
                    false
                } else {
                    transfer.stream.write(chunk)
                    transfer.bytesWritten += chunk.size
                    true
                }
            } catch (_: Exception) {
                cancelBlobLocked(id)
                mainHandler.post {
                    showToast(appContext.getString(R.string.download_failed, transfer.filename))
                }
                false
            }
            mainHandler.post { onAck(ok) }
        }
    }

    fun onBlobEnd(rawId: String) {
        val id = sanitizeId(rawId)
        executor.execute {
            val transfer = blobStreams.remove(id) ?: return@execute
            val savedUri = try {
                transfer.stream.flush()
                transfer.stream.close()
                transfer.file.inputStream().use { input ->
                    saveStreamToDownloads(input, transfer.filename, transfer.mimeType)
                }
            } catch (_: Exception) {
                runCatching { transfer.stream.close() }
                null
            } finally {
                transfer.file.delete()
            }
            mainHandler.post {
                if (savedUri != null) {
                    shareUri(savedUri, transfer.filename, transfer.mimeType)
                } else {
                    showToast(appContext.getString(R.string.download_failed, transfer.filename))
                }
            }
        }
    }

    fun cancelBlob(rawId: String) {
        val id = sanitizeId(rawId)
        executor.execute { cancelBlobLocked(id) }
    }

    fun clearPendingBlobs() {
        executor.execute {
            blobStreams.keys.toList().forEach { cancelBlobLocked(it) }
        }
    }

    private fun cancelBlobLocked(id: String) {
        val transfer = blobStreams.remove(id) ?: return
        runCatching { transfer.stream.close() }
        transfer.file.delete()
    }

    private fun downloadFollowingSafeRedirects(
        initialUrl: String,
        userAgent: String?,
        cookie: String?,
        safeName: String,
        mimeType: String,
    ): Uri? {
        var currentUrl = initialUrl
        var redirects = 0
        while (redirects <= MAX_REDIRECTS) {
            if (!isAllowedDownloadUrl(currentUrl)) return null
            val conn = try {
                (URL(currentUrl).openConnection() as HttpURLConnection).apply {
                    instanceFollowRedirects = false
                    connectTimeout = 15_000
                    readTimeout = 60_000
                    requestMethod = "GET"
                    if (!userAgent.isNullOrBlank()) setRequestProperty("User-Agent", userAgent)
                    if (!cookie.isNullOrBlank() && UrlPolicy.isSameOrigin(currentUrl, serverOrigin)) {
                        setRequestProperty("Cookie", cookie)
                    }
                }
            } catch (_: Exception) {
                return null
            }
            try {
                val code = conn.responseCode
                if (code in 300..399) {
                    val location = conn.getHeaderField("Location") ?: return null
                    val nextUrl = URL(URL(currentUrl), location).toString()
                    if (currentUrl.startsWith("https://", ignoreCase = true) &&
                        !nextUrl.startsWith("https://", ignoreCase = true)
                    ) {
                        return null
                    }
                    currentUrl = nextUrl
                    redirects++
                    continue
                }
                if (code !in 200..299) return null
                return conn.inputStream.use { input ->
                    saveStreamToDownloads(input, safeName, mimeType)
                }
            } catch (_: Exception) {
                return null
            } finally {
                conn.disconnect()
            }
        }
        return null
    }

    private fun saveStreamToDownloads(input: InputStream, filename: String, mimeType: String): Uri? {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            val values = ContentValues().apply {
                put(MediaStore.Downloads.DISPLAY_NAME, filename)
                put(MediaStore.Downloads.MIME_TYPE, mimeType)
                put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS)
                put(MediaStore.Downloads.IS_PENDING, 1)
            }
            val resolver = appContext.contentResolver
            val uri = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values) ?: return null
            return try {
                val out = resolver.openOutputStream(uri) ?: run {
                    resolver.delete(uri, null, null)
                    return null
                }
                out.use { input.copyTo(it, bufferSize = 16 * 1024) }
                values.clear()
                values.put(MediaStore.Downloads.IS_PENDING, 0)
                val updated = resolver.update(uri, values, null, null)
                if (updated <= 0) {
                    resolver.delete(uri, null, null)
                    null
                } else {
                    uri
                }
            } catch (_: Exception) {
                resolver.delete(uri, null, null)
                null
            }
        }

        val dir = File(appContext.cacheDir, "downloads").apply { mkdirs() }
        val file = File(dir, "dl-${UUID.randomUUID()}-$filename")
        return try {
            FileOutputStream(file).use { out ->
                input.copyTo(out, bufferSize = 16 * 1024)
            }
            FileProvider.getUriForFile(
                appContext,
                "${appContext.packageName}.fileprovider",
                file,
            )
        } catch (_: Exception) {
            file.delete()
            null
        }
    }

    private fun isAllowedDownloadUrl(url: String): Boolean {
        if (UpdateManifest.isHttpsUrl(url)) return true
        return BuildConfig.ALLOW_LAN_HTTP &&
            UrlPolicy.isAllowedServerOrigin(url, allowLanHttp = true)
    }

    private fun shareUri(uri: Uri, filename: String, mimeType: String) {
        showToast(appContext.getString(R.string.download_saved, filename))
        val shareIntent = Intent(Intent.ACTION_SEND).apply {
            type = mimeType
            putExtra(Intent.EXTRA_STREAM, uri)
            putExtra(Intent.EXTRA_TITLE, filename)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
        val chooser = Intent.createChooser(
            shareIntent,
            appContext.getString(R.string.download_share_title, filename),
        ).apply {
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        runCatching { appContext.startActivity(chooser) }
    }

    private fun sanitizeId(raw: String): String =
        raw.replace(Regex("[^a-zA-Z0-9_-]"), "").take(48).ifEmpty { UUID.randomUUID().toString() }

    private fun sanitizeFilename(raw: String?): String {
        val cleaned = raw.orEmpty()
            .substringAfterLast('/')
            .substringAfterLast('\\')
            .replace(Regex("[\\r\\n\\t\\u0000-\\u001F]"), "_")
            .trim()
            .trim('.')
            .take(120)
        return cleaned.ifEmpty { "download" }
    }

    private fun resolveMimeType(filename: String, rawMime: String?): String {
        val trimmed = rawMime?.substringBefore(';')?.trim().orEmpty()
        if (trimmed.isNotEmpty() && trimmed != "application/octet-stream") return trimmed
        val ext = filename.substringAfterLast('.', "").lowercase()
        if (ext.isNotEmpty()) {
            MimeTypeMap.getSingleton().getMimeTypeFromExtension(ext)?.let { return it }
        }
        return "application/octet-stream"
    }

    private fun showToast(message: String) {
        Toast.makeText(appContext, message, Toast.LENGTH_SHORT).show()
    }

    companion object {
        private const val MAX_REDIRECTS = 5
        private const val MAX_BLOB_BYTES = 100L * 1024L * 1024L
    }
}
