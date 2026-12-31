package com.cliphijack.chita

import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.ServiceInfo
import android.content.res.Configuration
import android.graphics.Color
import android.graphics.PixelFormat
import android.media.AudioManager
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.provider.Settings
import android.util.TypedValue
import android.view.Gravity
import android.view.MotionEvent
import android.view.View
import android.view.ViewConfiguration
import android.view.WindowInsets
import android.view.WindowManager
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import java.util.concurrent.Executors
import kotlin.math.hypot
import kotlin.math.max
import kotlin.math.roundToInt

class ChitaOverlayService : Service() {

    companion object {
        const val ACTION_START = "com.cliphijack.chita.START"
        const val ACTION_STOP = "com.cliphijack.chita.STOP"
        const val ACTION_TOGGLE_PAUSE = "com.cliphijack.chita.TOGGLE_PAUSE"
        const val ACTION_REFRESH_CONFIG = "com.cliphijack.chita.REFRESH_CONFIG"
        const val ACTION_RESET_POSITION = "com.cliphijack.chita.RESET_POSITION"
        const val BROADCAST_SERVICE_STATE = "com.cliphijack.chita.SERVICE_STATE"
        const val BROADCAST_UPDATE_AVAILABLE = "com.cliphijack.chita.UPDATE_AVAILABLE"
        const val BROADCAST_MIC_STATUS = "com.cliphijack.chita.MIC_STATUS"
        const val BROADCAST_CONFIG_CHANGED = "com.cliphijack.chita.CONFIG_CHANGED"

        private const val CHANNEL_ID = "chita_mic_overlay"
        private const val NOTIF_ID = 8798
        private const val EVENT_MAX_AGE_MS = 15_000L

        @Volatile
        var isRunning: Boolean = false
            private set

        @Volatile
        var latestAvailableUpdate: VersionInfo? = null
            private set

        @Volatile
        var currentMicStatus: String = "대기 중"
            private set
    }

    private lateinit var windowManager: WindowManager
    private lateinit var rootLayout: LinearLayout
    private lateinit var mascotTouchBox: TouchInterceptFrameLayout
    private lateinit var webView: WebView
    private lateinit var bubbleLeft: TextView
    private lateinit var bubbleRight: TextView
    private lateinit var wmParams: WindowManager.LayoutParams

    private val mainHandler = Handler(Looper.getMainLooper())
    private val uploadExecutor = Executors.newSingleThreadExecutor()
    private val ackExecutor = Executors.newSingleThreadExecutor()

    private var voiceEngine: VoiceCaptureEngine? = null
    private var ttsManager: ChitaTtsManager? = null
    private var commandDispatcher: CommandDispatcher? = null
    private var eventsThread: Thread? = null
    private var versionThread: Thread? = null

    @Volatile
    private var serviceAlive = false
    @Volatile
    private var currentState = "idle"
    @Volatile
    private var webLoaded = false
    @Volatile
    private var lastEventId = -1L
    @Volatile
    private var isScreenOn = true

    private val screenReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            when (intent?.action) {
                Intent.ACTION_SCREEN_OFF -> {
                    isScreenOn = false
                    mainHandler.post { setWebViewPowerSaving(paused = true) }
                }
                Intent.ACTION_SCREEN_ON -> {
                    isScreenOn = true
                    mainHandler.post { setWebViewPowerSaving(paused = false) }
                }
            }
        }
    }

    private var savedMascotX = 24
    private var savedMascotY = 260
    private var bubbleOnLeft = false
    private var mascotWidthPx = 0
    private var mascotHeightPx = 0
    private var overlayCreated = false

    private val hideBubbleRunnable = Runnable {
        try {
            if (overlayCreated) {
                bubbleLeft.visibility = View.GONE
                bubbleRight.visibility = View.GONE
                syncWindowLayout()
            }
        } catch (t: Throwable) {
            ChitaErrorLogger.recordError(this, "hideBubble", t)
        }
    }

    private val returnToIdleRunnable = Runnable {
        val target = if (voiceEngine?.paused == true) "paused" else "idle"
        applyMascotState(target)
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        ChitaErrorLogger.installUncaughtHandler(this)
        isRunning = true
        serviceAlive = true
        val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
        isScreenOn = pm.isInteractive
        windowManager = getSystemService(Context.WINDOW_SERVICE) as WindowManager
        createNotificationChannel()
        startForegroundInternal()

        try {
            val screenFilter = IntentFilter().apply {
                addAction(Intent.ACTION_SCREEN_OFF)
                addAction(Intent.ACTION_SCREEN_ON)
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                registerReceiver(screenReceiver, screenFilter, Context.RECEIVER_NOT_EXPORTED)
            } else {
                @Suppress("DEPRECATION")
                registerReceiver(screenReceiver, screenFilter)
            }
        } catch (t: Throwable) {
            ChitaErrorLogger.recordError(this, "registerScreenReceiver", t)
        }

        if (Settings.canDrawOverlays(this)) {
            try {
                createOverlayView()
                if (!isScreenOn) {
                    setWebViewPowerSaving(paused = true)
                }
            } catch (t: Throwable) {
                ChitaErrorLogger.recordError(this, "createOverlayView", t)
            }
        }

        ttsManager = ChitaTtsManager(this)
        commandDispatcher = CommandDispatcher(buildCommandHost())

        voiceEngine = VoiceCaptureEngine(
            context = this,
            onStateChanged = { state ->
                mainHandler.post { applyMascotState(state) }
            },
            onUtteranceCaptured = { wavBytes, spkActive ->
                handleCapturedUtterance(wavBytes, spkActive)
            },
            onError = { errMsg ->
                mainHandler.post { showBubble(errMsg, 5000L) }
            },
            isTtsSpeaking = { ttsManager?.isSpeaking == true },
            isHeadsetConnected = { ttsManager?.isHeadsetConnected() == true },
            onBargeIn = { ttsManager?.stop() },
            onMicStatusChanged = { status ->
                currentMicStatus = status
                sendBroadcast(Intent(BROADCAST_MIC_STATUS).setPackage(packageName))
            },
            onSilenceAutoAdjusted = { newMs ->
                mainHandler.post {
                    showBubble(String.format("침묵 대기 자동 보정: %.1f초", newMs / 1000.0), 4500L)
                    sendBroadcast(Intent(BROADCAST_CONFIG_CHANGED).setPackage(packageName))
                }
            },
        ).also { it.start() }

        startEventPollingLoop()
        startVersionCheckLoop()
        sendBroadcast(Intent(BROADCAST_SERVICE_STATE).setPackage(packageName))
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                stopSelf()
                return START_NOT_STICKY
            }
            ACTION_TOGGLE_PAUSE -> {
                togglePause()
            }
            ACTION_REFRESH_CONFIG -> {
                mainHandler.post { refreshVisualConfig() }
            }
            ACTION_RESET_POSITION -> {
                mainHandler.post { resetToCenterPosition() }
            }
        }
        return START_STICKY
    }

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        mainHandler.post {
            try {
                if (!overlayCreated) return@post
                val safe = currentSafeRect()
                val (cx, cy) = OverlayBoundsHelper.clampMascotPosition(
                    savedMascotX,
                    savedMascotY,
                    mascotWidthPx,
                    mascotHeightPx,
                    safe,
                )
                savedMascotX = cx
                savedMascotY = cy
                ChitaPrefs.setOverlayPos(this, savedMascotX, savedMascotY)
                bubbleOnLeft = OverlayBoundsHelper.shouldPlaceBubbleOnLeft(savedMascotX, mascotWidthPx, safe)
                refreshBubbleVisibilitySide()
                syncWindowLayout()
            } catch (t: Throwable) {
                ChitaErrorLogger.recordError(this, "onConfigurationChanged", t)
            }
        }
    }

    override fun onDestroy() {
        serviceAlive = false
        isRunning = false
        currentMicStatus = "대기 중"
        mainHandler.removeCallbacksAndMessages(null)
        try {
            unregisterReceiver(screenReceiver)
        } catch (_: Throwable) {
        }
        voiceEngine?.stop()
        voiceEngine = null
        ttsManager?.release()
        ttsManager = null
        eventsThread?.interrupt()
        eventsThread = null
        versionThread?.interrupt()
        versionThread = null
        uploadExecutor.shutdownNow()
        ackExecutor.shutdownNow()

        if (overlayCreated && ::rootLayout.isInitialized) {
            try {
                if (rootLayout.isAttachedToWindow) {
                    windowManager.removeViewImmediate(rootLayout)
                }
            } catch (t: Throwable) {
                ChitaErrorLogger.recordError(this, "removeView", t)
            }
        }
        overlayCreated = false
        if (::webView.isInitialized) {
            try {
                webView.resumeTimers()
                webView.onResume()
                webView.destroy()
            } catch (_: Throwable) {
            }
        }
        sendBroadcast(Intent(BROADCAST_SERVICE_STATE).setPackage(packageName))
        super.onDestroy()
    }

    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val nm = getSystemService(NotificationManager::class.java)
            val ch = NotificationChannel(
                CHANNEL_ID,
                "Chita 음성 오버레이",
                NotificationManager.IMPORTANCE_LOW,
            ).apply {
                description = "치타 플로팅 오버레이 및 마이크 상시 인식 상태"
                setShowBadge(false)
            }
            nm.createNotificationChannel(ch)
        }
    }

    private fun buildNotification(): Notification {
        val openIntent = PendingIntent.getActivity(
            this,
            0,
            Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        val pauseIntent = PendingIntent.getService(
            this,
            1,
            Intent(this, ChitaOverlayService::class.java).apply { action = ACTION_TOGGLE_PAUSE },
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        val stopIntent = PendingIntent.getService(
            this,
            2,
            Intent(this, ChitaOverlayService::class.java).apply { action = ACTION_STOP },
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        val isPaused = voiceEngine?.paused == true
        val statusText = if (isPaused) "일시정지 중 (탭하여 재개)" else "듣고 있어요 · 산타 연결 대기"
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_chita_notif)
            .setContentTitle("Chita 치타 속기사")
            .setContentText(statusText)
            .setOngoing(true)
            .setSilent(true)
            .setContentIntent(openIntent)
            .addAction(0, if (isPaused) "재개" else "일시정지", pauseIntent)
            .addAction(0, "중지", stopIntent)
            .build()
    }

    private fun startForegroundInternal() {
        val notif = buildNotification()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            ServiceCompat.startForeground(
                this,
                NOTIF_ID,
                notif,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE,
            )
        } else {
            startForeground(NOTIF_ID, notif)
        }
    }

    private fun makeBubbleView(bgRes: Int, density: Float): TextView {
        return TextView(this).apply {
            visibility = View.GONE
            maxWidth = (196 * density).toInt()
            setTextColor(Color.parseColor("#0F172A"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, ChitaPrefs.getBubbleTextSizeSp(this@ChitaOverlayService))
            setPadding((12 * density).toInt(), (8 * density).toInt(), (12 * density).toInt(), (8 * density).toInt())
            elevation = 8 * density
            setBackgroundResource(bgRes)
            setOnClickListener {
                try {
                    val upd = latestAvailableUpdate
                    if (upd != null && upd.versionCode > currentAppVersionCode()) {
                        val intent = Intent(this@ChitaOverlayService, MainActivity::class.java).apply {
                            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP)
                            putExtra(MainActivity.EXTRA_START_UPDATE, true)
                        }
                        startActivity(intent)
                    } else {
                        hideBubbleRunnable.run()
                    }
                } catch (t: Throwable) {
                    ChitaErrorLogger.recordError(this@ChitaOverlayService, "bubbleClick", t)
                }
            }
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun createOverlayView() {
        val density = resources.displayMetrics.density
        mascotWidthPx = (118 * density).toInt()
        mascotHeightPx = (114 * density).toInt()

        rootLayout = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setBackgroundColor(Color.TRANSPARENT)
        }

        webView = WebView(this).apply {
            setBackgroundColor(Color.TRANSPARENT)
            isVerticalScrollBarEnabled = false
            isHorizontalScrollBarEnabled = false
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = false
            settings.allowFileAccess = true
            webViewClient = object : WebViewClient() {
                override fun onPageFinished(view: WebView?, url: String?) {
                    webLoaded = true
                    refreshVisualConfig()
                    applyMascotState(currentState)
                }
            }
            loadUrl("file:///android_asset/cheetah_overlay.html")
        }

        mascotTouchBox = TouchInterceptFrameLayout(this).apply {
            addView(
                webView,
                FrameLayout.LayoutParams(mascotWidthPx, mascotHeightPx),
            )
            setupMascotGestures(this)
        }

        bubbleLeft = makeBubbleView(R.drawable.bubble_bg_left, density)
        bubbleRight = makeBubbleView(R.drawable.bubble_bg_right, density)

        val safe = currentSafeRect()
        val (rawX, rawY) = ChitaPrefs.getOverlayPos(this)
        val (cx, cy) = OverlayBoundsHelper.clampMascotPosition(rawX, rawY, mascotWidthPx, mascotHeightPx, safe)
        savedMascotX = cx
        savedMascotY = cy
        bubbleOnLeft = OverlayBoundsHelper.shouldPlaceBubbleOnLeft(savedMascotX, mascotWidthPx, safe)

        wmParams = WindowManager.LayoutParams(
            WindowManager.LayoutParams.WRAP_CONTENT,
            WindowManager.LayoutParams.WRAP_CONTENT,
            WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
            PixelFormat.TRANSLUCENT,
        ).apply {
            gravity = Gravity.TOP or Gravity.START
            x = savedMascotX
            y = savedMascotY
        }

        // [bubbleLeft, mascotTouchBox, bubbleRight] 고정 배치:
        // WebView가 부모에서 detach/re-attach 되지 않도록 뷰 트리를 절대 제거·재추가하지 않는다.
        val bubbleMargin = (6 * density).toInt()
        rootLayout.addView(bubbleLeft, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.WRAP_CONTENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        ).apply { marginEnd = bubbleMargin })
        rootLayout.addView(mascotTouchBox, LinearLayout.LayoutParams(mascotWidthPx, mascotHeightPx))
        rootLayout.addView(bubbleRight, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.WRAP_CONTENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        ).apply { marginStart = bubbleMargin })

        windowManager.addView(rootLayout, wmParams)
        overlayCreated = true
    }

    private fun setupMascotGestures(target: TouchInterceptFrameLayout) {
        val touchSlop = ViewConfiguration.get(this).scaledTouchSlop
        var activePointerId = MotionEvent.INVALID_POINTER_ID
        var downRawX = 0f
        var downRawY = 0f
        var startMascotX = 0
        var startMascotY = 0
        var dragging = false
        var longPressed = false

        val longPressRunnable = Runnable {
            try {
                longPressed = true
                val intent = Intent(this, MainActivity::class.java).apply {
                    addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP)
                }
                startActivity(intent)
            } catch (t: Throwable) {
                ChitaErrorLogger.recordError(this, "longPressOpenMain", t)
            }
        }

        target.touchListener = { ev ->
            try {
                when (ev.actionMasked) {
                    MotionEvent.ACTION_DOWN -> {
                        activePointerId = ev.getPointerId(0)
                        downRawX = ev.rawX
                        downRawY = ev.rawY
                        startMascotX = savedMascotX
                        startMascotY = savedMascotY
                        dragging = false
                        longPressed = false
                        mainHandler.postDelayed(longPressRunnable, 550L)
                        true
                    }
                    MotionEvent.ACTION_POINTER_DOWN -> {
                        // 멀티터치 추가 손가락은 무시해 좌표 튐 방지
                        true
                    }
                    MotionEvent.ACTION_MOVE -> {
                        if (ev.findPointerIndex(activePointerId) == -1) {
                            true
                        } else {
                            val dx = (ev.rawX - downRawX).toInt()
                            val dy = (ev.rawY - downRawY).toInt()
                            if (!dragging && hypot(dx.toDouble(), dy.toDouble()) > touchSlop) {
                                dragging = true
                                mainHandler.removeCallbacks(longPressRunnable)
                            }
                            if (dragging) {
                                val safe = currentSafeRect()
                                val (cx, cy) = OverlayBoundsHelper.clampMascotPosition(
                                    startMascotX + dx,
                                    startMascotY + dy,
                                    mascotWidthPx,
                                    mascotHeightPx,
                                    safe,
                                )
                                savedMascotX = cx
                                savedMascotY = cy
                                syncWindowLayout()
                            }
                            true
                        }
                    }
                    MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                        mainHandler.removeCallbacks(longPressRunnable)
                        activePointerId = MotionEvent.INVALID_POINTER_ID
                        if (dragging) {
                            val safe = currentSafeRect()
                            val (cx, cy) = OverlayBoundsHelper.clampMascotPosition(
                                savedMascotX,
                                savedMascotY,
                                mascotWidthPx,
                                mascotHeightPx,
                                safe,
                            )
                            savedMascotX = cx
                            savedMascotY = cy
                            ChitaPrefs.setOverlayPos(this, savedMascotX, savedMascotY)
                            bubbleOnLeft = OverlayBoundsHelper.shouldPlaceBubbleOnLeft(savedMascotX, mascotWidthPx, safe)
                            refreshBubbleVisibilitySide()
                            syncWindowLayout()
                        } else if (!longPressed && ev.actionMasked == MotionEvent.ACTION_UP) {
                            togglePause()
                        }
                        true
                    }
                    else -> false
                }
            } catch (t: Throwable) {
                ChitaErrorLogger.recordError(this, "overlayTouch", t)
                false
            }
        }
    }

    private fun currentSafeRect(): SafeRect {
        return try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                val metrics = windowManager.currentWindowMetrics
                val b = metrics.bounds
                val insets = metrics.windowInsets.getInsetsIgnoringVisibility(
                    WindowInsets.Type.systemBars() or WindowInsets.Type.displayCutout(),
                )
                SafeRect(
                    left = b.left + insets.left,
                    top = b.top + insets.top,
                    right = max(b.left + insets.left + mascotWidthPx, b.right - insets.right),
                    bottom = max(b.top + insets.top + mascotHeightPx, b.bottom - insets.bottom),
                )
            } else {
                val dm = resources.displayMetrics
                val statusBarH = getStatusBarHeightFallback()
                SafeRect(0, statusBarH, dm.widthPixels, dm.heightPixels)
            }
        } catch (t: Throwable) {
            ChitaErrorLogger.recordError(this, "currentSafeRect", t)
            val dm = resources.displayMetrics
            SafeRect(0, 60, max(300, dm.widthPixels), max(300, dm.heightPixels))
        }
    }

    private fun getStatusBarHeightFallback(): Int {
        val id = resources.getIdentifier("status_bar_height", "dimen", "android")
        return if (id > 0) resources.getDimensionPixelSize(id) else (24 * resources.displayMetrics.density).toInt()
    }

    private fun refreshBubbleVisibilitySide() {
        if (!overlayCreated) return
        val activeText = when {
            bubbleLeft.visibility == View.VISIBLE -> bubbleLeft.text
            bubbleRight.visibility == View.VISIBLE -> bubbleRight.text
            else -> ""
        }
        if (activeText.isNullOrEmpty()) {
            bubbleLeft.visibility = View.GONE
            bubbleRight.visibility = View.GONE
            return
        }
        if (bubbleOnLeft) {
            bubbleLeft.text = activeText
            bubbleLeft.visibility = View.VISIBLE
            bubbleRight.visibility = View.GONE
        } else {
            bubbleRight.text = activeText
            bubbleRight.visibility = View.VISIBLE
            bubbleLeft.visibility = View.GONE
        }
    }

    private fun syncWindowLayout() {
        if (!overlayCreated || !::rootLayout.isInitialized) return
        if (!rootLayout.isAttachedToWindow) return
        try {
            val safe = currentSafeRect()
            val (cx, cy) = OverlayBoundsHelper.clampMascotPosition(
                savedMascotX,
                savedMascotY,
                mascotWidthPx,
                mascotHeightPx,
                safe,
            )
            savedMascotX = cx
            savedMascotY = cy

            val density = resources.displayMetrics.density
            val marginPx = (6 * density).toInt()
            var leftBubbleWithMargin = 0
            var totalW = mascotWidthPx

            if (bubbleOnLeft && bubbleLeft.visibility == View.VISIBLE) {
                bubbleLeft.measure(
                    View.MeasureSpec.makeMeasureSpec(safe.width, View.MeasureSpec.AT_MOST),
                    View.MeasureSpec.makeMeasureSpec(safe.height, View.MeasureSpec.AT_MOST),
                )
                leftBubbleWithMargin = bubbleLeft.measuredWidth + marginPx
                totalW += leftBubbleWithMargin
            } else if (!bubbleOnLeft && bubbleRight.visibility == View.VISIBLE) {
                bubbleRight.measure(
                    View.MeasureSpec.makeMeasureSpec(safe.width, View.MeasureSpec.AT_MOST),
                    View.MeasureSpec.makeMeasureSpec(safe.height, View.MeasureSpec.AT_MOST),
                )
                totalW += bubbleRight.measuredWidth + marginPx
            }

            wmParams.x = OverlayBoundsHelper.computeWindowX(
                mascotX = savedMascotX,
                mascotW = mascotWidthPx,
                bubbleOnLeft = bubbleOnLeft,
                leftBubbleWidthWithMargin = leftBubbleWithMargin,
                totalRootWidth = totalW,
                safe = safe,
            )
            wmParams.y = savedMascotY
            windowManager.updateViewLayout(rootLayout, wmParams)
        } catch (t: Throwable) {
            ChitaErrorLogger.recordError(this, "syncWindowLayout", t)
        }
    }

    private fun resetToCenterPosition() {
        try {
            if (!overlayCreated && Settings.canDrawOverlays(this)) {
                createOverlayView()
            }
            if (!overlayCreated) return
            val safe = currentSafeRect()
            val (cx, cy) = OverlayBoundsHelper.centerMascotPosition(mascotWidthPx, mascotHeightPx, safe)
            savedMascotX = cx
            savedMascotY = cy
            ChitaPrefs.setOverlayPos(this, savedMascotX, savedMascotY)
            bubbleOnLeft = OverlayBoundsHelper.shouldPlaceBubbleOnLeft(savedMascotX, mascotWidthPx, safe)
            showBubble("화면 중앙으로 불러왔어요!", 3500L)
        } catch (t: Throwable) {
            ChitaErrorLogger.recordError(this, "resetToCenter", t)
        }
    }

    private fun togglePause() {
        val engine = voiceEngine ?: return
        val nextPaused = !engine.paused
        engine.setPaused(nextPaused)
        if (nextPaused) {
            showBubble("잠깐 쉬고 있어요.", 3500L)
        } else {
            showBubble("다시 듣고 있어요!", 3000L)
        }
        try {
            val nm = getSystemService(NotificationManager::class.java)
            nm.notify(NOTIF_ID, buildNotification())
        } catch (_: Throwable) {
        }
    }

    private fun setWebViewPowerSaving(paused: Boolean) {
        if (!::webView.isInitialized) return
        try {
            if (paused) {
                webView.onPause()
                webView.pauseTimers()
            } else {
                webView.onResume()
                webView.resumeTimers()
            }
        } catch (t: Throwable) {
            ChitaErrorLogger.recordError(this, "webViewPowerSaving", t)
        }
    }

    private fun refreshVisualConfig() {
        try {
            ttsManager?.refreshSpeechRate()
            voiceEngine?.requestRerouteIfModeChanged()
            voiceEngine?.syncExternalSilenceSetting()
            if (overlayCreated) {
                val sp = ChitaPrefs.getBubbleTextSizeSp(this)
                bubbleLeft.setTextSize(TypedValue.COMPLEX_UNIT_SP, sp)
                bubbleRight.setTextSize(TypedValue.COMPLEX_UNIT_SP, sp)
            }
            if (webLoaded && ::webView.isInitialized) {
                val t = ChitaPrefs.getTheme(this)
                webView.evaluateJavascript(
                    "window.setChitaTheme('${t.acc}','${t.hi}','${t.lo}','${t.dark}');",
                    null,
                )
            }
        } catch (t: Throwable) {
            ChitaErrorLogger.recordError(this, "refreshVisualConfig", t)
        }
    }

    private fun applyMascotState(state: String) {
        currentState = state
        if (webLoaded && ::webView.isInitialized) {
            try {
                webView.evaluateJavascript("window.setChitaState('$state');", null)
            } catch (t: Throwable) {
                ChitaErrorLogger.recordError(this, "applyMascotState", t)
            }
        }
    }

    private fun showBubble(text: String, ttlMs: Long = 7000L) {
        if (!overlayCreated || text.isBlank()) return
        try {
            mainHandler.removeCallbacks(hideBubbleRunnable)
            val safe = currentSafeRect()
            bubbleOnLeft = OverlayBoundsHelper.shouldPlaceBubbleOnLeft(savedMascotX, mascotWidthPx, safe)
            if (bubbleOnLeft) {
                bubbleLeft.text = text
                bubbleLeft.visibility = View.VISIBLE
                bubbleRight.visibility = View.GONE
            } else {
                bubbleRight.text = text
                bubbleRight.visibility = View.VISIBLE
                bubbleLeft.visibility = View.GONE
            }
            syncWindowLayout()
            mainHandler.postDelayed(hideBubbleRunnable, ttlMs.coerceIn(1500L, 12000L))
        } catch (t: Throwable) {
            ChitaErrorLogger.recordError(this, "showBubble", t)
        }
    }

    private fun handleCapturedUtterance(wavBytes: ByteArray, spkActive: Boolean) {
        mainHandler.post { applyMascotState("think") }
        uploadExecutor.execute {
            val url = ChitaPrefs.getBridgeUrl(this)
            val result = BridgeClient.uploadVoice(url, wavBytes, spkActive)
            mainHandler.post {
                if (!result.ok) {
                    applyMascotState(if (voiceEngine?.paused == true) "paused" else "idle")
                    if (result.error.isNotBlank()) {
                        showBubble("전송 오류: ${result.error}", 5000L)
                    }
                    return@post
                }
                if (result.action == "SEND_SANTA") {
                    applyMascotState("sent")
                    val bubbleText = result.replyHint.ifBlank { "${result.tag} ${result.text}" }
                    showBubble(bubbleText, 7000L)
                    mainHandler.removeCallbacks(returnToIdleRunnable)
                    mainHandler.postDelayed(returnToIdleRunnable, 1600L)
                } else {
                    applyMascotState(if (voiceEngine?.paused == true) "paused" else "idle")
                }
            }
        }
    }

    private fun startEventPollingLoop() {
        eventsThread = Thread({
            // 최초 연결 시 since=-1로 서버 최신 ID만 동기화해 과거 말풍선 재생을 원천 차단한다.
            while (serviceAlive && !Thread.currentThread().isInterrupted) {
                try {
                    val url = ChitaPrefs.getBridgeUrl(this)
                    val waitSec = if (isScreenOn) 1.0 else 3.0
                    val poll = BridgeClient.pollEvents(url, lastEventId, waitSec = waitSec)
                    if (poll.ok) {
                        val wasUninitialized = lastEventId < 0L
                        lastEventId = poll.lastId
                        if (!wasUninitialized) {
                            val nowMs = System.currentTimeMillis()
                            for (ev in poll.events) {
                                val tooOld = ev.tsEpochMs > 0L && (nowMs - ev.tsEpochMs) > EVENT_MAX_AGE_MS
                                if (tooOld) continue
                                if (ev.type == "reply" && ev.text.isNotBlank()) {
                                    mainHandler.post {
                                        applyMascotState("sent")
                                        showBubble(ev.text, ev.ttlMs)
                                        ttsManager?.speakReply(ev.text)
                                        mainHandler.removeCallbacks(returnToIdleRunnable)
                                        mainHandler.postDelayed(returnToIdleRunnable, 1400L)
                                    }
                                } else if (ev.type == "feedback" && ev.text.isNotBlank()) {
                                    mainHandler.post { showBubble(ev.text, ev.ttlMs) }
                                } else if (ev.type == "command" && ev.cmd.isNotBlank()) {
                                    mainHandler.post { handleRemoteCommand(ev) }
                                }
                            }
                        }
                    } else {
                        Thread.sleep(if (isScreenOn) 1500L else 3000L)
                    }
                } catch (_: InterruptedException) {
                    break
                } catch (t: Throwable) {
                    ChitaErrorLogger.recordError(this, "eventsPoll", t)
                    try {
                        Thread.sleep(if (isScreenOn) 1500L else 3000L)
                    } catch (_: InterruptedException) {
                        break
                    }
                }
            }
        }, "ChitaEventsPollThread").apply { start() }
    }

    private fun handleRemoteCommand(ev: BridgeEvent) {
        val dispatcher = commandDispatcher ?: return
        try {
            val res = dispatcher.dispatch(ev.cmd, ev.args)
            val bubble = ev.text.ifBlank { res.bubbleText }
            if (bubble.isNotBlank()) {
                showBubble(bubble, ev.ttlMs)
            }
            if (ev.text.isNotBlank() && res.speakText.isBlank() && ev.cmd != "pause") {
                ttsManager?.speakReply(ev.text)
            }
            val url = ChitaPrefs.getBridgeUrl(this)
            ackExecutor.execute {
                BridgeClient.sendCommandAck(url, ev.cmd, res.ok, res.ackMessage)
            }
        } catch (t: Throwable) {
            ChitaErrorLogger.recordError(this, "remoteCommand(${ev.cmd})", t)
        }
    }

    private fun buildCommandHost(): CommandHost {
        val audioManager = getSystemService(Context.AUDIO_SERVICE) as AudioManager
        return object : CommandHost {
            override fun setPaused(paused: Boolean) {
                voiceEngine?.setPaused(paused)
                try {
                    val nm = getSystemService(NotificationManager::class.java)
                    nm.notify(NOTIF_ID, buildNotification())
                } catch (_: Throwable) {
                }
            }

            override fun resetCenter() {
                resetToCenterPosition()
            }

            override fun setTtsMode(mode: String) {
                ChitaPrefs.setTtsMode(this@ChitaOverlayService, mode)
            }

            override fun setTtsRate(rate: Float) {
                ChitaPrefs.setTtsRate(this@ChitaOverlayService, rate)
                ttsManager?.refreshSpeechRate()
            }

            override fun setBargeInEnabled(enabled: Boolean) {
                ChitaPrefs.setBargeInEnabled(this@ChitaOverlayService, enabled)
            }

            override fun setSilenceCutMs(ms: Int) {
                ChitaPrefs.resetAdaptiveCounters(this@ChitaOverlayService, ms)
                voiceEngine?.resetAdaptiveSilence(ms)
            }

            override fun setMicInputMode(mode: String) {
                ChitaPrefs.setMicInputMode(this@ChitaOverlayService, mode)
                voiceEngine?.requestRerouteIfModeChanged()
            }

            override fun setFontSizeSp(sp: Float) {
                ChitaPrefs.setBubbleTextSizeSp(this@ChitaOverlayService, sp)
                refreshVisualConfig()
            }

            override fun setVolumePercent(percent: Int) {
                try {
                    val stream = if (audioManager.mode == AudioManager.MODE_IN_COMMUNICATION) {
                        AudioManager.STREAM_VOICE_CALL
                    } else {
                        AudioManager.STREAM_MUSIC
                    }
                    val maxVol = audioManager.getStreamMaxVolume(stream)
                    val targetVol = ((maxVol * percent) / 100.0).roundToInt().coerceIn(0, maxVol)
                    audioManager.setStreamVolume(stream, targetVol, 0)
                } catch (t: Throwable) {
                    ChitaErrorLogger.recordError(this@ChitaOverlayService, "setVolume", t)
                }
            }

            override fun openPackage(packageName: String): Boolean {
                return try {
                    val launchIntent = packageManager.getLaunchIntentForPackage(packageName) ?: return false
                    launchIntent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                    startActivity(launchIntent)
                    true
                } catch (t: Throwable) {
                    ChitaErrorLogger.recordError(this@ChitaOverlayService, "openPackage($packageName)", t)
                    false
                }
            }

            override fun speakNow(text: String) {
                ttsManager?.speakReply(text)
            }

            override fun triggerUpdateCheck() {
                val url = ChitaPrefs.getBridgeUrl(this@ChitaOverlayService)
                ackExecutor.execute {
                    val info = BridgeClient.checkVersion(url)
                    if (info.ok && info.versionCode > currentAppVersionCode()) {
                        latestAvailableUpdate = info
                        sendBroadcast(Intent(BROADCAST_UPDATE_AVAILABLE).setPackage(packageName))
                        mainHandler.post {
                            showBubble("새 버전 v${info.versionName} 업데이트 가능 (눌러서 설치)", 9000L)
                        }
                    } else if (info.ok) {
                        mainHandler.post { showBubble("최신 버전입니다 (v${info.versionName})", 4000L) }
                    }
                }
            }

            override fun refreshUi() {
                sendBroadcast(Intent(BROADCAST_CONFIG_CHANGED).setPackage(packageName))
            }
        }
    }

    private fun startVersionCheckLoop() {
        versionThread = Thread({
            try {
                Thread.sleep(2000L)
            } catch (_: InterruptedException) {
                return@Thread
            }
            while (serviceAlive && !Thread.currentThread().isInterrupted) {
                try {
                    val url = ChitaPrefs.getBridgeUrl(this)
                    val info = BridgeClient.checkVersion(url)
                    if (info.ok && info.versionCode > currentAppVersionCode()) {
                        latestAvailableUpdate = info
                        sendBroadcast(Intent(BROADCAST_UPDATE_AVAILABLE).setPackage(packageName))
                        mainHandler.post {
                            showBubble("새 버전 v${info.versionName} 업데이트 가능 (눌러서 설치)", 9000L)
                        }
                    }
                } catch (_: Throwable) {
                }
                try {
                    Thread.sleep(30 * 60 * 1000L)
                } catch (_: InterruptedException) {
                    break
                }
            }
        }, "ChitaVersionCheckThread").apply { start() }
    }

    @Suppress("DEPRECATION")
    private fun currentAppVersionCode(): Int {
        return try {
            val pInfo = packageManager.getPackageInfo(packageName, 0)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                pInfo.longVersionCode.toInt()
            } else {
                pInfo.versionCode
            }
        } catch (_: Exception) {
            2
        }
    }

    private class TouchInterceptFrameLayout(context: Context) : FrameLayout(context) {
        var touchListener: ((MotionEvent) -> Boolean)? = null

        override fun onInterceptTouchEvent(ev: MotionEvent): Boolean = true

        @SuppressLint("ClickableViewAccessibility")
        override fun onTouchEvent(event: MotionEvent): Boolean {
            return touchListener?.invoke(event) ?: super.onTouchEvent(event)
        }
    }
}
