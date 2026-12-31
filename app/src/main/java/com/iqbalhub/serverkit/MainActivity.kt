package com.iqbalhub.serverkit

import android.Manifest
import android.annotation.SuppressLint
import android.app.DownloadManager
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.ApplicationInfo
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.view.Gravity
import android.view.View
import android.webkit.CookieManager
import android.webkit.DownloadListener
import android.webkit.URLUtil
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import com.iqbalhub.serverkit.server.ClipperServer
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject

class MainActivity : AppCompatActivity() {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private lateinit var root: LinearLayout
    private lateinit var contentFrame: FrameLayout
    private lateinit var webView: WebView

    // Top bar controls
    private lateinit var statusDot: View
    private lateinit var barTitle: TextView
    private lateinit var barStatus: TextView
    private lateinit var refreshBtn: TextView
    private lateinit var toggleBtn: TextView

    // Overlay for starting / stopped / error states
    private lateinit var statusOverlay: LinearLayout
    private lateinit var statusSpinner: ProgressBar
    private lateinit var statusTitle: TextView
    private lateinit var statusSub: TextView
    private lateinit var actionBtn: Button

    private var filePathCallback: ValueCallback<Array<Uri>>? = null

    private val fileChooserLauncher =
        registerForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
            val cb = filePathCallback
            filePathCallback = null
            if (uri != null) cb?.onReceiveValue(arrayOf(uri))
            else cb?.onReceiveValue(null)
        }

    private val notificationLauncher =
        registerForActivityResult(ActivityResultContracts.RequestPermission()) { /* optional */ }

    /** Downloads started from this screen: DownloadManager id to (link, file name). */
    private val pendingDownloads = HashMap<Long, Pair<String, String>>()

    private val downloadReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            val id = intent.getLongExtra(DownloadManager.EXTRA_DOWNLOAD_ID, -1L)
            val (url, fileName) = pendingDownloads.remove(id) ?: return
            // Ask DownloadManager how it ended; a cancelled download has no row at all.
            val dm = getSystemService(DOWNLOAD_SERVICE) as DownloadManager
            val ok = dm.query(DownloadManager.Query().setFilterById(id))?.use { c ->
                c.moveToFirst() &&
                    c.getInt(c.getColumnIndexOrThrow(DownloadManager.COLUMN_STATUS)) == DownloadManager.STATUS_SUCCESSFUL
            } ?: false
            showDownloadState(url, if (ok) "done" else "failed")
            val text = if (ok) "Downloaded $fileName" else "Download failed: $fileName"
            Toast.makeText(this@MainActivity, text, Toast.LENGTH_LONG).show()
        }
    }

    /** Lets the page update the button that was tapped. */
    private fun showDownloadState(url: String, state: String) {
        webView.evaluateJavascript(
            "window.onDownloadState && window.onDownloadState(${JSONObject.quote(url)}, '$state')", null
        )
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        // Exported: the "download complete" message comes from the system's download app.
        ContextCompat.registerReceiver(
            this, downloadReceiver, IntentFilter(DownloadManager.ACTION_DOWNLOAD_COMPLETE),
            ContextCompat.RECEIVER_EXPORTED
        )

        WindowCompat.setDecorFitsSystemWindows(window, false)
        window.statusBarColor = BAR_COLOR
        window.navigationBarColor = BG_COLOR
        WindowCompat.getInsetsController(window, window.decorView).apply {
            isAppearanceLightStatusBars = false
            isAppearanceLightNavigationBars = false
        }

        if (applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE != 0) {
            WebView.setWebContentsDebuggingEnabled(true)
        }

        buildUi()
        setContentView(root)

        ViewCompat.setOnApplyWindowInsetsListener(root) { v, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout())
            v.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            insets
        }

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (webView.canGoBack()) webView.goBack()
                else finish()
            }
        })

        ClipperServer.onStateChanged = { running, port ->
            runOnUiThread {
                if (isFinishing || isDestroyed) return@runOnUiThread
                if (running) {
                    updateBarState(running = true, port = port)
                } else {
                    showStoppedUi()
                }
            }
        }

        requestNotificationPermissionIfNeeded()
        // Auto-start server when the app opens.
        if (ClipperServer.isRunning) {
            updateBarState(running = true, port = ClipperServer.port)
            webView.loadUrl(ClipperServer.url)
        } else {
            startClipper()
        }
    }

    override fun onResume() {
        super.onResume()
        if (!ClipperServer.isRunning && barStatus.text != "Stopped" && barStatus.text != "Starting…" && actionBtn.text != "Retry") {
            showStoppedUi()
        } else if (ClipperServer.isRunning && barStatus.text == "Stopped") {
            updateBarState(running = true, port = ClipperServer.port)
            webView.loadUrl(ClipperServer.url)
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun buildUi() {
        root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(BG_COLOR)
        }

        // ---- Slim top bar ----
        val topBar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setBackgroundColor(BAR_COLOR)
            setPadding(dp(14), dp(10), dp(12), dp(10))
        }

        val leftGroup = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }

        statusDot = View(this).apply {
            background = GradientDrawable().apply {
                shape = GradientDrawable.OVAL
                setColor(DOT_STARTING)
            }
        }
        val dotParams = LinearLayout.LayoutParams(dp(8), dp(8)).apply {
            marginEnd = dp(8)
        }

        val titleStack = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        barTitle = TextView(this).apply {
            text = "YT Clipper"
            setTextColor(Color.parseColor("#F3F6FB"))
            textSize = 15f
            typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
        }
        barStatus = TextView(this).apply {
            text = "Starting…"
            setTextColor(Color.parseColor("#9AA6B8"))
            textSize = 12f
            setPadding(dp(8), 0, 0, 0)
        }
        titleStack.addView(barTitle)
        titleStack.addView(barStatus)
        leftGroup.addView(statusDot, dotParams)
        leftGroup.addView(titleStack)

        val rightGroup = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }

        refreshBtn = TextView(this).apply {
            text = "↻ Refresh"
            setTextColor(Color.parseColor("#DCE4F0"))
            textSize = 12.5f
            typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
            gravity = Gravity.CENTER
            setPadding(dp(11), dp(6), dp(11), dp(6))
            background = pillDrawable(Color.parseColor("#1D2433"), Color.parseColor("#313B4F"))
            setOnClickListener { onRefreshClicked() }
        }
        val refreshParams = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.WRAP_CONTENT,
            LinearLayout.LayoutParams.WRAP_CONTENT
        ).apply { marginEnd = dp(8) }

        toggleBtn = TextView(this).apply {
            text = "Stop"
            setTextColor(Color.parseColor("#FECACA"))
            textSize = 12.5f
            typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
            gravity = Gravity.CENTER
            setPadding(dp(13), dp(6), dp(13), dp(6))
            background = pillDrawable(Color.parseColor("#3B1B22"), Color.parseColor("#7F2B38"))
            setOnClickListener { onToggleServerClicked() }
        }

        rightGroup.addView(refreshBtn, refreshParams)
        rightGroup.addView(toggleBtn)

        topBar.addView(
            leftGroup,
            LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        )
        topBar.addView(
            rightGroup,
            LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT)
        )

        val divider = View(this).apply {
            setBackgroundColor(Color.parseColor("#1F2635"))
        }

        // ---- Main content frame (WebView + state overlay) ----
        contentFrame = FrameLayout(this).apply {
            setBackgroundColor(BG_COLOR)
        }

        webView = WebView(this).apply {
            setBackgroundColor(BG_COLOR)
            settings.apply {
                javaScriptEnabled = true
                domStorageEnabled = true
                allowFileAccess = false
                allowContentAccess = true
                mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
                setSupportZoom(false)
                textZoom = 100
                useWideViewPort = true
                loadWithOverviewMode = true
            }
            webChromeClient = object : WebChromeClient() {
                override fun onShowFileChooser(
                    view: WebView?,
                    callback: ValueCallback<Array<Uri>>,
                    params: FileChooserParams?
                ): Boolean {
                    filePathCallback?.onReceiveValue(null)
                    filePathCallback = callback
                    return try {
                        fileChooserLauncher.launch(arrayOf("text/plain", "*/*"))
                        true
                    } catch (e: Exception) {
                        filePathCallback = null
                        false
                    }
                }
            }
            webViewClient = object : WebViewClient() {
                override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                    val host = request.url.host ?: return false
                    if (host == "127.0.0.1" || host == "localhost") return false
                    runCatching { startActivity(Intent(Intent.ACTION_VIEW, request.url)) }
                    return true
                }

                override fun onPageFinished(view: WebView?, url: String?) {
                    super.onPageFinished(view, url)
                    if (ClipperServer.isRunning) {
                        statusOverlay.visibility = View.GONE
                    }
                }
            }
            setDownloadListener(DownloadListener { url, userAgent, contentDisposition, mimetype, _ ->
                handleDownload(url, userAgent, contentDisposition, mimetype)
            })
        }

        statusOverlay = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setBackgroundColor(BG_COLOR)
            setPadding(dp(32), dp(32), dp(32), dp(32))
        }

        statusSpinner = ProgressBar(this)
        statusTitle = TextView(this).apply {
            text = "YT Clipper"
            setTextColor(Color.parseColor("#F3F6FB"))
            textSize = 24f
            typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
            gravity = Gravity.CENTER
            setPadding(0, dp(20), 0, dp(6))
        }
        statusSub = TextView(this).apply {
            text = "Starting local Python engine…"
            setTextColor(Color.parseColor("#9AA6B8"))
            textSize = 14f
            gravity = Gravity.CENTER
        }
        actionBtn = Button(this).apply {
            text = "Start server"
            visibility = View.GONE
            setOnClickListener { startClipper() }
        }

        val btnParams = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.WRAP_CONTENT,
            LinearLayout.LayoutParams.WRAP_CONTENT
        ).apply { topMargin = dp(20) }

        statusOverlay.addView(statusSpinner)
        statusOverlay.addView(statusTitle)
        statusOverlay.addView(statusSub)
        statusOverlay.addView(actionBtn, btnParams)

        contentFrame.addView(
            webView,
            FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT)
        )
        contentFrame.addView(
            statusOverlay,
            FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT)
        )

        root.addView(
            topBar,
            LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT)
        )
        root.addView(
            divider,
            LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, dp(1))
        )
        root.addView(
            contentFrame,
            LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f)
        )
    }

    private fun onRefreshClicked() {
        if (!ClipperServer.isRunning) {
            Toast.makeText(this, "Server is stopped. Tap Start first.", Toast.LENGTH_SHORT).show()
            return
        }
        val currentUrl = webView.url
        if (currentUrl.isNullOrBlank() || currentUrl == "about:blank") {
            webView.loadUrl(ClipperServer.url)
        } else {
            webView.reload()
        }
    }

    private fun onToggleServerClicked() {
        if (ClipperServer.isRunning) {
            stopClipper()
        } else {
            startClipper()
        }
    }

    private fun updateBarState(running: Boolean, port: Int = 0, busy: Boolean = false) {
        val dot = statusDot.background as GradientDrawable
        when {
            busy -> {
                dot.setColor(DOT_STARTING)
                barStatus.text = "Starting…"
                toggleBtn.isEnabled = false
                toggleBtn.alpha = 0.6f
                refreshBtn.isEnabled = false
                refreshBtn.alpha = 0.45f
            }
            running -> {
                dot.setColor(DOT_RUNNING)
                barStatus.text = if (port > 0) ":$port" else "Running"
                toggleBtn.text = "Stop"
                toggleBtn.setTextColor(Color.parseColor("#FECACA"))
                toggleBtn.background = pillDrawable(Color.parseColor("#3B1B22"), Color.parseColor("#7F2B38"))
                toggleBtn.isEnabled = true
                toggleBtn.alpha = 1f
                refreshBtn.isEnabled = true
                refreshBtn.alpha = 1f
            }
            else -> {
                dot.setColor(DOT_STOPPED)
                barStatus.text = "Stopped"
                toggleBtn.text = "Start"
                toggleBtn.setTextColor(Color.parseColor("#A7F3D0"))
                toggleBtn.background = pillDrawable(Color.parseColor("#133329"), Color.parseColor("#1F6B50"))
                toggleBtn.isEnabled = true
                toggleBtn.alpha = 1f
                refreshBtn.isEnabled = false
                refreshBtn.alpha = 0.45f
            }
        }
    }

    private fun startClipper() {
        updateBarState(running = false, busy = true)
        statusOverlay.visibility = View.VISIBLE
        statusSpinner.visibility = View.VISIBLE
        actionBtn.visibility = View.GONE
        statusTitle.text = "YT Clipper"
        statusSub.text = "Starting local Python engine…"

        scope.launch {
            try {
                val port = withContext(Dispatchers.IO) {
                    ClipperServer.ensureStarted(applicationContext)
                }
                updateBarState(running = true, port = port)
                webView.loadUrl(ClipperServer.url)
            } catch (t: Throwable) {
                updateBarState(running = false)
                statusSpinner.visibility = View.GONE
                statusTitle.text = "Startup failed"
                statusSub.text = t.message ?: t::class.java.simpleName
                actionBtn.text = "Retry"
                actionBtn.visibility = View.VISIBLE
            }
        }
    }

    private fun showStoppedUi() {
        webView.loadUrl("about:blank")
        updateBarState(running = false)
        statusOverlay.visibility = View.VISIBLE
        statusSpinner.visibility = View.GONE
        statusTitle.text = "Server stopped"
        statusSub.text = "Tap Start to turn YT Clipper back on."
        actionBtn.text = "Start server"
        actionBtn.visibility = View.VISIBLE
    }

    private fun stopClipper() {
        scope.launch {
            withContext(Dispatchers.IO) {
                ClipperServer.stop(applicationContext)
            }
            showStoppedUi()
        }
    }

    private fun handleDownload(url: String, userAgent: String?, contentDisposition: String?, mimetype: String?) {
        val fileName = URLUtil.guessFileName(url, contentDisposition, mimetype)
        try {
            val req = DownloadManager.Request(Uri.parse(url)).apply {
                setTitle(fileName)
                setDescription("YT Clipper")
                setMimeType(mimetype)
                setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
                setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, fileName)
                userAgent?.let { addRequestHeader("User-Agent", it) }
                CookieManager.getInstance().getCookie(url)?.let { addRequestHeader("Cookie", it) }
            }
            val dm = getSystemService(DOWNLOAD_SERVICE) as DownloadManager
            pendingDownloads[dm.enqueue(req)] = url to fileName
            showDownloadState(url, "started")
            Toast.makeText(this, "Downloading $fileName…", Toast.LENGTH_SHORT).show()
        } catch (e: Exception) {
            runCatching { startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url))) }
                .onFailure { Toast.makeText(this, "Download failed: ${e.message}", Toast.LENGTH_LONG).show() }
        }
    }

    private fun requestNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT < 33) return
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            notificationLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
        }
    }

    private fun pillDrawable(fillColor: Int, strokeColor: Int): GradientDrawable =
        GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = dp(999).toFloat()
            setColor(fillColor)
            setStroke(dp(1), strokeColor)
        }

    private fun dp(value: Int): Int = (value * resources.displayMetrics.density).toInt()

    override fun onDestroy() {
        ClipperServer.onStateChanged = null
        unregisterReceiver(downloadReceiver)
        filePathCallback?.onReceiveValue(null)
        filePathCallback = null
        scope.cancel()
        webView.destroy()
        super.onDestroy()
    }

    companion object {
        private val BG_COLOR = Color.parseColor("#0B0E14")
        private val BAR_COLOR = Color.parseColor("#111621")
        private val DOT_RUNNING = Color.parseColor("#34D399")
        private val DOT_STARTING = Color.parseColor("#FBBF24")
        private val DOT_STOPPED = Color.parseColor("#64748B")
    }
}
