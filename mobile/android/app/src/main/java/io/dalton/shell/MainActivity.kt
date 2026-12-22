package io.dalton.shell

import android.annotation.SuppressLint
import android.content.ActivityNotFoundException
import android.content.ClipData
import android.content.Context
import android.content.Intent
import android.graphics.Color
import android.graphics.drawable.GradientDrawable
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.net.Uri
import android.net.http.SslError
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.Message
import android.provider.MediaStore
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.MimeTypeMap
import android.webkit.RenderProcessGoneDetail
import android.webkit.SslErrorHandler
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import androidx.webkit.JavaScriptReplyProxy
import androidx.webkit.WebMessageCompat
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import java.io.File
import java.util.UUID

class MainActivity : ComponentActivity() {
    private enum class ErrorKind { NETWORK, SERVER, SSL }

    private lateinit var prefs: ShellPrefs
    private lateinit var downloads: Downloads
    private lateinit var updateChecker: UpdateChecker
    private lateinit var serverOrigin: String

    private lateinit var rootLayout: FrameLayout
    private lateinit var contentColumn: LinearLayout
    private lateinit var statusBarSpacer: View
    private lateinit var webView: WebView
    private lateinit var errorOverlay: LinearLayout
    private lateinit var errorMessageView: TextView

    private val mainHandler = Handler(Looper.getMainLooper())
    private var errorKind: ErrorKind? = null
    private var pageHadError = false
    private var isResumed = false
    private var lastLoadedUrl: String? = null
    private var lastKeyboardOpen: Boolean? = null

    private var filePathCallback: ValueCallback<Array<Uri>>? = null
    private var pendingCameraUri: Uri? = null
    private var pendingCameraFile: File? = null

    private val connectivityManager by lazy {
        getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
    }

    private val networkCallback = object : ConnectivityManager.NetworkCallback() {
        override fun onAvailable(network: Network) {
            mainHandler.post {
                if (errorOverlay.visibility == View.VISIBLE &&
                    errorKind != ErrorKind.SSL &&
                    isResumed
                ) {
                    retryLoad()
                }
            }
        }
    }

    private val backCallback = object : OnBackPressedCallback(false) {
        override fun handleOnBackPressed() {
            if (::webView.isInitialized && webView.canGoBack()) {
                webView.goBack()
            } else {
                isEnabled = false
                onBackPressedDispatcher.onBackPressed()
            }
        }
    }

    private val fileChooserLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        val callback = filePathCallback
        filePathCallback = null
        val cameraUri = pendingCameraUri
        val cameraFile = pendingCameraFile
        pendingCameraUri = null
        pendingCameraFile = null

        if (callback == null) return@registerForActivityResult
        if (result.resultCode != RESULT_OK) {
            callback.onReceiveValue(null)
            return@registerForActivityResult
        }

        val data = result.data
        val uris = mutableListOf<Uri>()
        when {
            data?.clipData != null -> {
                val clip = data.clipData!!
                for (i in 0 until clip.itemCount) {
                    val uri = clip.getItemAt(i).uri
                    if (uri != null && isAllowedPickedUri(uri, cameraUri, cameraFile)) {
                        uris.add(uri)
                    }
                }
            }
            data?.data != null -> {
                val uri = data.data!!
                if (isAllowedPickedUri(uri, cameraUri, cameraFile)) {
                    uris.add(uri)
                }
            }
            cameraUri != null && cameraFile != null && cameraFile.isFile && cameraFile.length() > 0L -> {
                uris.add(cameraUri)
            }
        }
        callback.onReceiveValue(if (uris.isEmpty()) null else uris.toTypedArray())
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()

        prefs = ShellPrefs(this)
        val resolvedOrigin = BuildConfig.FIXED_ORIGIN.ifEmpty { prefs.serverOrigin }
        if (resolvedOrigin.isEmpty() ||
            !UrlPolicy.isAllowedServerOrigin(resolvedOrigin, allowLanHttp = BuildConfig.ALLOW_LAN_HTTP)
        ) {
            openServerSetup()
            return
        }
        serverOrigin = resolvedOrigin
        downloads = Downloads(this, serverOrigin)
        updateChecker = UpdateChecker(this, prefs)

        onBackPressedDispatcher.addCallback(this, backCallback)
        setContentView(buildContentView())
        configureWebView()

        val savedUrl = savedInstanceState?.getString(KEY_SAVED_URL)
            ?.takeIf { UrlPolicy.isSameOrigin(it, serverOrigin) }
        loadUrl(savedUrl ?: serverOrigin)

        registerNetworkCallback()
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        if (::serverOrigin.isInitialized) {
            val current = lastLoadedUrl
            if (!current.isNullOrBlank() && UrlPolicy.isSameOrigin(current, serverOrigin)) {
                outState.putString(KEY_SAVED_URL, current)
            }
        }
    }

    override fun onResume() {
        super.onResume()
        isResumed = true
        if (::webView.isInitialized) {
            webView.onResume()
            if (errorOverlay.visibility == View.VISIBLE && errorKind != ErrorKind.SSL) {
                retryLoad()
            }
        }
        if (::updateChecker.isInitialized) {
            updateChecker.onResume()
        }
    }

    override fun onPause() {
        isResumed = false
        CookieManager.getInstance().flush()
        if (::updateChecker.isInitialized) {
            updateChecker.onPause()
        }
        if (::webView.isInitialized) {
            webView.onPause()
        }
        super.onPause()
    }

    override fun onDestroy() {
        runCatching { connectivityManager.unregisterNetworkCallback(networkCallback) }
        if (::downloads.isInitialized) downloads.clearPendingBlobs()
        filePathCallback?.onReceiveValue(null)
        filePathCallback = null
        pendingCameraUri = null
        pendingCameraFile = null
        if (::webView.isInitialized) {
            webView.destroy()
        }
        super.onDestroy()
    }

    private fun buildContentView(): View {
        val bgColor = ContextCompat.getColor(this, R.color.shell_bg)
        rootLayout = FrameLayout(this).apply {
            setBackgroundColor(bgColor)
        }

        contentColumn = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
        }

        statusBarSpacer = View(this).apply {
            setBackgroundColor(bgColor)
        }

        webView = WebView(this)
        contentColumn.addView(
            statusBarSpacer,
            LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0),
        )
        contentColumn.addView(
            webView,
            LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f),
        )

        errorOverlay = buildErrorOverlay()
        errorOverlay.visibility = View.GONE

        rootLayout.addView(
            contentColumn,
            FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT,
            ),
        )
        rootLayout.addView(
            errorOverlay,
            FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT,
            ),
        )

        // Native shell owns all safe areas and IME bottom padding, then consumes
        // them so web env(safe-area-inset-*) stays 0 with no double spacing on any
        // WebView version. Keyboard visibility is forwarded to web for Enter handling.
        ViewCompat.setOnApplyWindowInsetsListener(rootLayout) { view, insets ->
            val systemBars = insets.getInsets(WindowInsetsCompat.Type.systemBars())
            val cutout = insets.getInsets(WindowInsetsCompat.Type.displayCutout())
            val ime = insets.getInsets(WindowInsetsCompat.Type.ime())

            val topInset = maxOf(systemBars.top, cutout.top)
            val leftInset = maxOf(systemBars.left, cutout.left)
            val rightInset = maxOf(systemBars.right, cutout.right)
            val bottomInset = maxOf(systemBars.bottom, ime.bottom, cutout.bottom)

            val spacerParams = statusBarSpacer.layoutParams
            if (spacerParams.height != topInset) {
                spacerParams.height = topInset
                statusBarSpacer.layoutParams = spacerParams
            }
            view.setPadding(leftInset, 0, rightInset, bottomInset)

            val keyboardOpen = insets.isVisible(WindowInsetsCompat.Type.ime()) &&
                ime.bottom > systemBars.bottom
            if (lastKeyboardOpen != keyboardOpen) {
                lastKeyboardOpen = keyboardOpen
                pushKeyboardState(keyboardOpen)
            }

            WindowInsetsCompat.CONSUMED
        }

        return rootLayout
    }

    private fun buildErrorOverlay(): LinearLayout {
        val bgColor = ContextCompat.getColor(this, R.color.shell_bg)
        val textColor = ContextCompat.getColor(this, R.color.shell_text)
        val secondaryColor = ContextCompat.getColor(this, R.color.shell_text_secondary)
        val borderColor = ContextCompat.getColor(this, R.color.shell_border)

        val layout = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setBackgroundColor(bgColor)
            setPadding(dp(32), dp(32), dp(32), dp(32))
        }

        val title = TextView(this).apply {
            text = getString(R.string.error_title)
            setTextColor(textColor)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 20f)
            gravity = Gravity.CENTER
        }
        errorMessageView = TextView(this).apply {
            text = getString(R.string.error_message_offline)
            setTextColor(secondaryColor)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            gravity = Gravity.CENTER
            setPadding(0, dp(8), 0, dp(24))
        }

        val retryBtn = Button(this, null, 0, R.style.ShellPrimaryButton).apply {
            text = getString(R.string.error_retry)
            setOnClickListener { retryLoad() }
        }

        layout.addView(title)
        layout.addView(errorMessageView)
        layout.addView(retryBtn)

        if (BuildConfig.FIXED_ORIGIN.isEmpty()) {
            val changeBg = GradientDrawable().apply {
                setColor(Color.TRANSPARENT)
                setStroke(dp(1), borderColor)
                cornerRadius = dp(10).toFloat()
            }
            val changeBtn = Button(this).apply {
                text = getString(R.string.error_change_server)
                setTextColor(textColor)
                background = changeBg
                isAllCaps = false
                minimumHeight = dp(48)
                setPadding(dp(24), dp(12), dp(24), dp(12))
                setOnClickListener { openServerSetup() }
            }
            val params = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { topMargin = dp(12) }
            layout.addView(changeBtn, params)
        }

        return layout
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun configureWebView() {
        val cookieManager = CookieManager.getInstance()
        cookieManager.setAcceptCookie(true)
        cookieManager.setAcceptThirdPartyCookies(webView, false)

        webView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            allowFileAccess = false
            allowContentAccess = true
            setSupportMultipleWindows(true)
            javaScriptCanOpenWindowsAutomatically = true
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            useWideViewPort = true
            loadWithOverviewMode = true
        }

        installOriginRestrictedBridge()

        webView.setDownloadListener { url, userAgent, contentDisposition, mimeType, _ ->
            if (url.startsWith("blob:", ignoreCase = true)) {
                if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) {
                    val escapedUrl = escapeJsString(url)
                    webView.evaluateJavascript(
                        "window.__daltonDownloadBlob && window.__daltonDownloadBlob($escapedUrl, '');",
                        null,
                    )
                }
            } else {
                downloads.startHttpDownload(url, userAgent, contentDisposition, mimeType)
            }
        }

        webView.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(
                view: WebView,
                request: WebResourceRequest,
            ): Boolean {
                if (!request.isForMainFrame) return false
                val url = request.url?.toString().orEmpty()
                return handleNavigation(url)
            }

            override fun onPageStarted(view: WebView, url: String?, favicon: android.graphics.Bitmap?) {
                if (!url.isNullOrBlank() && url != "about:blank") {
                    if (!UrlPolicy.isSameOrigin(url, serverOrigin)) {
                        view.stopLoading()
                        if (UrlPolicy.classifyNavigation(url, serverOrigin, BuildConfig.ALLOW_LAN_HTTP) ==
                            NavigationAction.OPEN_EXTERNAL_BROWSER
                        ) {
                            openExternalBrowser(url)
                        }
                        if (view.canGoBack()) {
                            view.goBack()
                        } else {
                            view.loadUrl(lastLoadedUrl ?: serverOrigin)
                        }
                        return
                    }
                    lastLoadedUrl = url
                }
                pageHadError = false
                errorKind = null
                updateBackState()
            }

            override fun onPageFinished(view: WebView, url: String?) {
                updateBackState()
                if (!pageHadError) {
                    hideErrorOverlay()
                }
                if (!url.isNullOrBlank() && UrlPolicy.isSameOrigin(url, serverOrigin)) {
                    if (!WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
                        view.evaluateJavascript(BRIDGE_SCRIPT, null)
                    } else {
                        view.evaluateJavascript(
                            "window.__daltonSyncTheme && window.__daltonSyncTheme();",
                            null,
                        )
                    }
                    lastKeyboardOpen?.let { pushKeyboardState(it) }
                }
            }

            override fun doUpdateVisitedHistory(view: WebView, url: String?, isReload: Boolean) {
                // In-page route changes never reach onPageStarted.
                if (!url.isNullOrBlank() && UrlPolicy.isSameOrigin(url, serverOrigin)) {
                    lastLoadedUrl = url
                }
                updateBackState()
            }

            override fun onReceivedError(
                view: WebView,
                request: WebResourceRequest,
                error: WebResourceError,
            ) {
                if (request.isForMainFrame && errorKind != ErrorKind.SSL) {
                    pageHadError = true
                    showErrorOverlay(ErrorKind.NETWORK, getString(R.string.error_message_offline))
                }
            }

            override fun onReceivedHttpError(
                view: WebView,
                request: WebResourceRequest,
                errorResponse: WebResourceResponse,
            ) {
                if (request.isForMainFrame &&
                    errorResponse.statusCode in 500..599 &&
                    errorKind != ErrorKind.SSL
                ) {
                    pageHadError = true
                    showErrorOverlay(
                        ErrorKind.SERVER,
                        getString(R.string.error_message_server, errorResponse.statusCode),
                    )
                }
            }

            override fun onReceivedSslError(
                view: WebView,
                handler: SslErrorHandler,
                error: SslError,
            ) {
                handler.cancel()
                if (UrlPolicy.isSameOrigin(error.url ?: "", serverOrigin)) {
                    pageHadError = true
                    showErrorOverlay(ErrorKind.SSL, getString(R.string.error_message_ssl))
                }
            }

            override fun onRenderProcessGone(
                view: WebView,
                detail: RenderProcessGoneDetail,
            ): Boolean {
                recreateWebViewAfterCrash(view)
                return true
            }
        }

        webView.webChromeClient = object : WebChromeClient() {
            override fun onCreateWindow(
                view: WebView,
                isDialog: Boolean,
                isUserGesture: Boolean,
                resultMsg: Message,
            ): Boolean {
                val transport = resultMsg.obj as? WebView.WebViewTransport ?: return false
                val tempWebView = WebView(this@MainActivity)
                tempWebView.webViewClient = object : WebViewClient() {
                    override fun shouldOverrideUrlLoading(
                        popup: WebView,
                        request: WebResourceRequest,
                    ): Boolean {
                        val targetUrl = request.url?.toString().orEmpty()
                        when (UrlPolicy.classifyNavigation(targetUrl, serverOrigin, BuildConfig.ALLOW_LAN_HTTP)) {
                            NavigationAction.ALLOW_IN_WEBVIEW -> loadUrl(targetUrl)
                            NavigationAction.OPEN_EXTERNAL_BROWSER -> openExternalBrowser(targetUrl)
                            NavigationAction.BLOCK -> Unit
                        }
                        popup.destroy()
                        return true
                    }
                }
                transport.webView = tempWebView
                resultMsg.sendToTarget()
                return true
            }

            override fun onShowFileChooser(
                webView: WebView,
                callback: ValueCallback<Array<Uri>>,
                params: FileChooserParams,
            ): Boolean {
                filePathCallback?.onReceiveValue(null)
                filePathCallback = callback
                pendingCameraUri = null
                pendingCameraFile = null

                val acceptTypes = params.acceptTypes
                    ?.flatMap { it.split(',') }
                    ?.map { it.trim() }
                    ?.filter { it.isNotEmpty() }
                    .orEmpty()
                val allowsImage = acceptTypes.isEmpty() || acceptTypes.any {
                    it == "*/*" || it.startsWith("image/") || it.equals(".jpg", true) ||
                        it.equals(".jpeg", true) || it.equals(".png", true) || it.equals(".webp", true)
                }

                val cameraIntent = if (allowsImage) createCameraCaptureIntent() else null
                if (params.isCaptureEnabled && cameraIntent != null) {
                    return try {
                        fileChooserLauncher.launch(cameraIntent)
                        true
                    } catch (_: ActivityNotFoundException) {
                        clearFileChooserState()
                        false
                    }
                }

                val contentIntent = Intent(Intent.ACTION_GET_CONTENT).apply {
                    addCategory(Intent.CATEGORY_OPENABLE)
                    if (params.mode == FileChooserParams.MODE_OPEN_MULTIPLE) {
                        putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true)
                    }
                    when (acceptTypes.size) {
                        0 -> type = "*/*"
                        1 -> type = normalizeMimeFilter(acceptTypes[0])
                        else -> {
                            type = "*/*"
                            putExtra(
                                Intent.EXTRA_MIME_TYPES,
                                acceptTypes.map { normalizeMimeFilter(it) }.distinct().toTypedArray(),
                            )
                        }
                    }
                }

                val chooser = Intent.createChooser(contentIntent, params.title).apply {
                    if (cameraIntent != null) {
                        putExtra(Intent.EXTRA_INITIAL_INTENTS, arrayOf(cameraIntent))
                    }
                }

                return try {
                    fileChooserLauncher.launch(chooser)
                    true
                } catch (_: ActivityNotFoundException) {
                    clearFileChooserState()
                    false
                }
            }
        }
    }

    private fun recreateWebViewAfterCrash(deadView: WebView) {
        downloads.clearPendingBlobs()
        val index = contentColumn.indexOfChild(deadView)
        contentColumn.removeView(deadView)
        runCatching { deadView.destroy() }
        webView = WebView(this)
        val insertIndex = if (index >= 0) index else contentColumn.childCount
        contentColumn.addView(
            webView,
            insertIndex,
            LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f),
        )
        configureWebView()
        loadUrl(lastLoadedUrl ?: serverOrigin)
    }

    private fun installOriginRestrictedBridge() {
        val allowedOrigins = setOf(serverOrigin)
        if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) {
            WebViewCompat.addWebMessageListener(
                webView,
                BRIDGE_NAME,
                allowedOrigins,
            ) { _: WebView, message: WebMessageCompat, sourceOrigin: Uri, isMainFrame: Boolean, replyProxy: JavaScriptReplyProxy ->
                if (!isMainFrame) return@addWebMessageListener
                if (!sourceOrigin.toString().equals(serverOrigin, ignoreCase = true)) {
                    return@addWebMessageListener
                }
                val raw = message.data ?: return@addWebMessageListener
                handleBridgeMessage(raw, replyProxy)
            }
        }
        if (WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
            WebViewCompat.addDocumentStartJavaScript(webView, BRIDGE_SCRIPT, allowedOrigins)
        }
    }

    private fun handleBridgeMessage(raw: String, replyProxy: JavaScriptReplyProxy) {
        val payload = try {
            SimpleJson.parseObject(raw)
        } catch (_: Exception) {
            return
        }
        when (payload["type"] as? String) {
            "theme" -> {
                val colorStr = payload["color"] as? String
                val isLight = payload["isLight"] as? Boolean ?: return
                runOnUiThread { applySystemBarTheme(colorStr, isLight) }
            }
            "blob_start" -> {
                val id = payload["id"] as? String ?: return
                val name = payload["filename"] as? String
                val mime = payload["mimeType"] as? String
                downloads.onBlobStart(id, name, mime) { ok ->
                    runCatching { replyProxy.postMessage(blobAckJson(id, ok)) }
                }
            }
            "blob_chunk" -> {
                val id = payload["id"] as? String ?: return
                val data = payload["data"] as? String ?: return
                downloads.onBlobChunk(id, data) { ok ->
                    runCatching { replyProxy.postMessage(blobAckJson(id, ok)) }
                }
            }
            "blob_end" -> {
                val id = payload["id"] as? String ?: return
                downloads.onBlobEnd(id)
            }
            "blob_error" -> {
                val id = payload["id"] as? String ?: return
                downloads.cancelBlob(id)
            }
            "download_url" -> {
                val url = payload["url"] as? String ?: return
                val filename = payload["filename"] as? String
                val ua = if (::webView.isInitialized) webView.settings.userAgentString else null
                downloads.startHttpDownload(url, ua, null, null, explicitFilename = filename)
            }
        }
    }

    private fun blobAckJson(id: String, ok: Boolean): String {
        val escaped = id.replace("\\", "\\\\").replace("\"", "\\\"")
        return "{\"type\":\"blob_ack\",\"id\":\"$escaped\",\"ok\":$ok}"
    }

    private fun pushKeyboardState(open: Boolean) {
        if (!::webView.isInitialized) return
        webView.evaluateJavascript("window.__daltonKeyboardOpen = $open;", null)
    }

    private fun applySystemBarTheme(colorHex: String?, isLight: Boolean) {
        if (!colorHex.isNullOrBlank()) {
            runCatching {
                val parsed = Color.parseColor(colorHex)
                statusBarSpacer.setBackgroundColor(parsed)
                rootLayout.setBackgroundColor(parsed)
            }
        }
        val controller = WindowInsetsControllerCompat(window, window.decorView)
        controller.isAppearanceLightStatusBars = isLight
        controller.isAppearanceLightNavigationBars = isLight
    }

    private fun handleNavigation(url: String): Boolean {
        return when (UrlPolicy.classifyNavigation(url, serverOrigin, BuildConfig.ALLOW_LAN_HTTP)) {
            NavigationAction.ALLOW_IN_WEBVIEW -> false
            NavigationAction.OPEN_EXTERNAL_BROWSER -> {
                openExternalBrowser(url)
                true
            }
            NavigationAction.BLOCK -> true
        }
    }

    private fun openExternalBrowser(url: String) {
        val uri = Uri.parse(url)
        val intent = Intent(Intent.ACTION_VIEW, uri).apply {
            addCategory(Intent.CATEGORY_BROWSABLE)
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        runCatching { startActivity(intent) }
    }

    private fun isAllowedPickedUri(uri: Uri, expectedCameraUri: Uri?, cameraFile: File?): Boolean {
        if (!uri.scheme.equals("content", ignoreCase = true)) return false
        val ownAuthority = "${packageName}.fileprovider"
        if (uri.authority.equals(ownAuthority, ignoreCase = true)) {
            return expectedCameraUri != null &&
                uri == expectedCameraUri &&
                cameraFile != null &&
                cameraFile.isFile &&
                cameraFile.length() > 0L
        }
        return true
    }

    private fun clearFileChooserState() {
        filePathCallback?.onReceiveValue(null)
        filePathCallback = null
        pendingCameraUri = null
        pendingCameraFile = null
    }

    private fun createCameraCaptureIntent(): Intent? {
        val cameraDir = File(cacheDir, "camera").apply { mkdirs() }
        val photoFile = File(cameraDir, "capture-${UUID.randomUUID()}.jpg")
        val uri = FileProvider.getUriForFile(
            this,
            "${packageName}.fileprovider",
            photoFile,
        )
        val intent = Intent(MediaStore.ACTION_IMAGE_CAPTURE).apply {
            putExtra(MediaStore.EXTRA_OUTPUT, uri)
            clipData = ClipData.newRawUri("", uri)
            addFlags(Intent.FLAG_GRANT_WRITE_URI_PERMISSION or Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
        return if (intent.resolveActivity(packageManager) != null) {
            pendingCameraUri = uri
            pendingCameraFile = photoFile
            intent
        } else {
            null
        }
    }

    private fun normalizeMimeFilter(raw: String): String = when {
        raw.contains('/') -> raw
        raw.startsWith('.') -> {
            MimeTypeMap.getSingleton()
                .getMimeTypeFromExtension(raw.removePrefix(".").lowercase())
                ?: "*/*"
        }
        else -> "*/*"
    }

    private fun loadUrl(url: String) {
        lastLoadedUrl = url
        webView.loadUrl(url)
    }

    private fun updateBackState() {
        backCallback.isEnabled = ::webView.isInitialized && webView.canGoBack()
    }

    private fun showErrorOverlay(kind: ErrorKind, message: String) {
        errorKind = kind
        errorMessageView.text = message
        errorOverlay.visibility = View.VISIBLE
    }

    private fun hideErrorOverlay() {
        errorKind = null
        errorOverlay.visibility = View.GONE
    }

    private fun retryLoad() {
        pageHadError = false
        errorKind = null
        val target = lastLoadedUrl ?: serverOrigin
        webView.loadUrl(target)
    }

    private fun registerNetworkCallback() {
        val request = NetworkRequest.Builder()
            .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
            .build()
        runCatching { connectivityManager.registerNetworkCallback(request, networkCallback) }
    }

    private fun openServerSetup() {
        val intent = Intent(this, ServerSetupActivity::class.java)
        startActivity(intent)
        finish()
    }

    private fun escapeJsString(value: String): String =
        "'" + value
            .replace("\\", "\\\\")
            .replace("'", "\\'")
            .replace("\n", "\\n")
            .replace("\r", "\\r") + "'"

    private fun dp(value: Int): Int =
        TypedValue.applyDimension(
            TypedValue.COMPLEX_UNIT_DIP,
            value.toFloat(),
            resources.displayMetrics,
        ).toInt()

    companion object {
        private const val BRIDGE_NAME = "DaltonShellBridge"
        private const val KEY_SAVED_URL = "saved_url"

        private val BRIDGE_SCRIPT = """
            (function () {
              if (window.__daltonShellReady) return;
              window.__daltonShellReady = true;

              var bridge = window.$BRIDGE_NAME;
              var hasBridge = !!(bridge && typeof bridge.postMessage === 'function');

              function post(obj) {
                try {
                  if (hasBridge) bridge.postMessage(JSON.stringify(obj));
                } catch (e) {}
              }

              function parseColorToHex(raw) {
                if (!raw) return null;
                raw = String(raw).trim();
                if (raw.charAt(0) === '#') {
                  var h = raw.slice(1);
                  if (h.length === 3) h = h[0]+h[0]+h[1]+h[1]+h[2]+h[2];
                  if (h.length === 6) return '#' + h;
                }
                var m = raw.match(/rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?\)/i);
                if (!m) return null;
                if (m[4] !== undefined && parseFloat(m[4]) === 0) return null;
                var toHex = function (n) {
                  var s = Math.max(0, Math.min(255, parseInt(n, 10))).toString(16);
                  return s.length === 1 ? '0' + s : s;
                };
                return '#' + toHex(m[1]) + toHex(m[2]) + toHex(m[3]);
              }

              function isLightHex(hex) {
                if (!hex || hex.length !== 7) return false;
                var r = parseInt(hex.slice(1, 3), 16);
                var g = parseInt(hex.slice(3, 5), 16);
                var b = parseInt(hex.slice(5, 7), 16);
                return (0.299 * r + 0.587 * g + 0.114 * b) / 255 > 0.55;
              }

              var lastThemeKey = '';
              function syncTheme() {
                try {
                  var root = document.documentElement;
                  var hex = null;
                  if (root) hex = parseColorToHex(getComputedStyle(root).backgroundColor);
                  if (!hex && document.body) hex = parseColorToHex(getComputedStyle(document.body).backgroundColor);
                  var dataTheme = root ? root.getAttribute('data-theme') : null;
                  var isLight = dataTheme === 'light' ? true : (dataTheme === 'dark' ? false : (hex ? isLightHex(hex) : (window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches)));
                  if (!hex) hex = isLight ? '#ffffff' : '#191919';
                  var key = hex + '|' + isLight;
                  if (key !== lastThemeKey) {
                    lastThemeKey = key;
                    post({ type: 'theme', color: hex, isLight: isLight });
                  }
                } catch (e) {}
              }
              window.__daltonSyncTheme = syncTheme;

              if (document.documentElement && typeof MutationObserver !== 'undefined') {
                new MutationObserver(syncTheme).observe(document.documentElement, {
                  attributes: true,
                  attributeFilter: ['data-theme', 'class', 'style']
                });
              }
              if (window.matchMedia) {
                var mq = window.matchMedia('(prefers-color-scheme: light)');
                if (mq.addEventListener) mq.addEventListener('change', syncTheme);
              }
              document.addEventListener('DOMContentLoaded', syncTheme);
              window.addEventListener('load', syncTheme);
              syncTheme();

              if (!hasBridge) return;

              var blobSeq = 0;
              var ackWaiters = {};
              bridge.onmessage = function (ev) {
                try {
                  var msg = JSON.parse(ev.data);
                  if (msg && msg.type === 'blob_ack' && ackWaiters[msg.id]) {
                    var fn = ackWaiters[msg.id];
                    delete ackWaiters[msg.id];
                    fn(!!msg.ok);
                  }
                } catch (e) {}
              };

              function sendAndWaitAck(obj) {
                return new Promise(function (resolve) {
                  ackWaiters[obj.id] = resolve;
                  post(obj);
                });
              }

              function bytesToBase64(bytes) {
                var binary = '';
                var chunk = 0x8000;
                for (var i = 0; i < bytes.length; i += chunk) {
                  binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
                }
                return btoa(binary);
              }

              function downloadBlob(url, filename) {
                var id = 'b' + (++blobSeq) + '_' + Date.now();
                var step = 196608; // multiple of 3 bytes for clean base64 slices
                fetch(url)
                  .then(function (res) { return res.blob(); })
                  .then(function (blob) {
                    return sendAndWaitAck({
                      type: 'blob_start',
                      id: id,
                      filename: filename || 'download',
                      mimeType: blob.type || ''
                    }).then(function (started) {
                      if (!started) return;
                      function sendNext(off) {
                        if (off >= blob.size) {
                          post({ type: 'blob_end', id: id });
                          return;
                        }
                        var end = Math.min(off + step, blob.size);
                        return blob.slice(off, end).arrayBuffer().then(function (buf) {
                          var data = bytesToBase64(new Uint8Array(buf));
                          return sendAndWaitAck({ type: 'blob_chunk', id: id, data: data }).then(function (ok) {
                            if (ok) return sendNext(end);
                          });
                        });
                      }
                      return sendNext(0);
                    });
                  })
                  .catch(function () {
                    delete ackWaiters[id];
                    post({ type: 'blob_error', id: id });
                  });
              }
              window.__daltonDownloadBlob = downloadBlob;

              function handleAnchorDownload(el, ev) {
                var href = el.getAttribute('href') || el.href || '';
                var hasDownload = el.hasAttribute('download') || !!el.download;
                if (!hasDownload) return false;
                var name = el.getAttribute('download') || el.download || 'download';
                if (href.indexOf('blob:') === 0) {
                  if (ev) ev.preventDefault();
                  downloadBlob(href, name);
                  return true;
                }
                if (href.indexOf('https://') === 0 || href.indexOf('http://') === 0) {
                  if (ev) ev.preventDefault();
                  post({ type: 'download_url', url: href, filename: name });
                  return true;
                }
                return false;
              }

              document.addEventListener('click', function (ev) {
                var el = ev.target;
                while (el && el.tagName !== 'A') el = el.parentElement;
                if (!el) return;
                handleAnchorDownload(el, ev);
              }, true);

              var origClick = HTMLAnchorElement.prototype.click;
              HTMLAnchorElement.prototype.click = function () {
                if (handleAnchorDownload(this, null)) return;
                return origClick.apply(this, arguments);
              };
            })();
        """.trimIndent()
    }
}
