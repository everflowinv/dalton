package io.dalton.shell

import android.content.Intent
import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.text.InputType
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.inputmethod.EditorInfo
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.ScrollView
import android.widget.TextView
import androidx.activity.ComponentActivity
import androidx.activity.enableEdgeToEdge
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.Executors

class ServerSetupActivity : ComponentActivity() {
    private val executor = Executors.newSingleThreadExecutor()
    private lateinit var prefs: ShellPrefs
    private lateinit var inputView: EditText
    private lateinit var errorView: TextView
    private lateinit var submitButton: Button
    private lateinit var progressBar: ProgressBar

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()

        if (BuildConfig.FIXED_ORIGIN.isNotEmpty()) {
            openMain()
            return
        }

        prefs = ShellPrefs(this)
        setContentView(buildContentView())
    }

    private fun buildContentView(): View {
        val bgColor = ContextCompat.getColor(this, R.color.shell_bg)
        val textColor = ContextCompat.getColor(this, R.color.shell_text)
        val secondaryColor = ContextCompat.getColor(this, R.color.shell_text_secondary)
        val borderColor = ContextCompat.getColor(this, R.color.shell_border)
        val surfaceColor = ContextCompat.getColor(this, R.color.shell_surface)
        val errorColor = ContextCompat.getColor(this, R.color.shell_error)

        val scroll = ScrollView(this).apply {
            setBackgroundColor(bgColor)
            isFillViewport = true
        }
        val padH = dp(24)
        val container = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(padH, dp(32), padH, dp(32))
        }

        ViewCompat.setOnApplyWindowInsetsListener(scroll) { v, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout())
            val ime = insets.getInsets(WindowInsetsCompat.Type.ime())
            v.setPadding(bars.left, bars.top, bars.right, maxOf(bars.bottom, ime.bottom))
            WindowInsetsCompat.CONSUMED
        }

        val title = TextView(this).apply {
            text = getString(R.string.setup_title)
            setTextColor(textColor)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 24f)
        }
        val subtitle = TextView(this).apply {
            text = getString(R.string.setup_subtitle)
            setTextColor(secondaryColor)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            setPadding(0, dp(8), 0, dp(24))
        }

        val label = TextView(this).apply {
            text = getString(R.string.setup_label)
            setTextColor(textColor)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            setPadding(0, 0, 0, dp(6))
        }

        val inputBg = GradientDrawable().apply {
            setColor(surfaceColor)
            setStroke(dp(1), borderColor)
            cornerRadius = dp(10).toFloat()
        }
        inputView = EditText(this).apply {
            id = View.generateViewId()
            hint = getString(R.string.setup_hint)
            setText(prefs.serverOrigin)
            setTextColor(textColor)
            setHintTextColor(secondaryColor)
            background = inputBg
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            imeOptions = EditorInfo.IME_ACTION_DONE
            isSingleLine = true
            minimumHeight = dp(48)
            setPadding(dp(14), dp(12), dp(14), dp(12))
            setOnEditorActionListener { _, actionId, _ ->
                if (actionId == EditorInfo.IME_ACTION_DONE) {
                    validateAndSave()
                    true
                } else {
                    false
                }
            }
        }

        label.labelFor = inputView.id

        errorView = TextView(this).apply {
            setTextColor(errorColor)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            setPadding(0, dp(8), 0, dp(8))
            visibility = View.GONE
        }

        submitButton = Button(this, null, 0, R.style.ShellPrimaryButton).apply {
            text = getString(R.string.setup_continue)
            setOnClickListener { validateAndSave() }
        }

        progressBar = ProgressBar(this).apply {
            visibility = View.GONE
            setPadding(0, dp(16), 0, 0)
        }

        val spacer = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        ).apply { topMargin = dp(16) }

        container.addView(title)
        container.addView(subtitle)
        container.addView(label)
        container.addView(inputView)
        container.addView(errorView)
        container.addView(submitButton, spacer)
        container.addView(progressBar)

        scroll.addView(container)
        return scroll
    }

    private fun validateAndSave() {
        val raw = inputView.text?.toString().orEmpty()
        val normalized = UrlPolicy.normalizeOrigin(raw, allowLanHttp = BuildConfig.ALLOW_LAN_HTTP)
        if (normalized == null) {
            showError(getString(R.string.setup_error_invalid_url))
            return
        }

        setLoading(true)
        errorView.visibility = View.GONE
        executor.execute {
            val ok = verifyPublicConfig(normalized)
            runOnUiThread {
                setLoading(false)
                if (!ok) {
                    showError(getString(R.string.setup_error_unreachable))
                    return@runOnUiThread
                }
                prefs.serverOrigin = normalized
                openMain()
            }
        }
    }

    private fun verifyPublicConfig(origin: String): Boolean {
        val probeUrl = "${origin.trimEnd('/')}/api/v1/dalton/public-config"
        val conn = try {
            (URL(probeUrl).openConnection() as HttpURLConnection).apply {
                connectTimeout = 8_000
                readTimeout = 8_000
                instanceFollowRedirects = false
                requestMethod = "GET"
                setRequestProperty("Accept", "application/json")
            }
        } catch (_: Exception) {
            return false
        }
        return try {
            if (conn.responseCode != 200) return false
            val body = conn.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() }
            SimpleJson.parseObject(body)
            true
        } catch (_: Exception) {
            false
        } finally {
            conn.disconnect()
        }
    }

    private fun setLoading(loading: Boolean) {
        submitButton.isEnabled = !loading
        inputView.isEnabled = !loading
        progressBar.visibility = if (loading) View.VISIBLE else View.GONE
    }

    private fun showError(message: String) {
        errorView.text = message
        errorView.visibility = View.VISIBLE
    }

    private fun openMain() {
        val intent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK
        }
        startActivity(intent)
        finish()
    }

    private fun dp(value: Int): Int =
        TypedValue.applyDimension(
            TypedValue.COMPLEX_UNIT_DIP,
            value.toFloat(),
            resources.displayMetrics,
        ).toInt()
}
