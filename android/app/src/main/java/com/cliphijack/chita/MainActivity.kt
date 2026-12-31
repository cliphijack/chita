package com.cliphijack.chita

import android.Manifest
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.graphics.Color
import android.graphics.drawable.GradientDrawable
import android.media.audiofx.NoiseSuppressor
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings
import android.text.InputType
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.appcompat.widget.SwitchCompat
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import java.io.File
import java.util.concurrent.Executors

class MainActivity : AppCompatActivity() {

    companion object {
        const val EXTRA_START_UPDATE = "com.cliphijack.chita.START_UPDATE"
    }

    private val ioExecutor = Executors.newSingleThreadExecutor()

    private lateinit var statusPill: TextView
    private lateinit var toggleServiceBtn: Button
    private lateinit var resetPosBtn: Button
    private lateinit var bridgeInput: EditText
    private lateinit var testResultText: TextView

    private lateinit var updateBannerCard: LinearLayout
    private lateinit var updateTitleText: TextView
    private lateinit var updateNotesText: TextView
    private lateinit var updateActionBtn: Button

    private lateinit var errorCard: LinearLayout
    private lateinit var errorBodyText: TextView

    private lateinit var micStatusBadge: TextView
    private lateinit var micBtn: Button
    private lateinit var notifStatusBadge: TextView
    private lateinit var notifBtn: Button
    private lateinit var overlayStatusBadge: TextView
    private lateinit var overlayBtn: Button
    private lateinit var batteryStatusBadge: TextView
    private lateinit var batteryBtn: Button
    private lateinit var btStatusBadge: TextView
    private lateinit var btBtn: Button

    private val fontButtons = mutableListOf<Pair<Float, Button>>()
    private val silenceButtons = mutableListOf<Pair<Int, Button>>()
    private val micModeButtons = mutableListOf<Pair<String, Button>>()
    private val ttsModeButtons = mutableListOf<Pair<String, Button>>()
    private val ttsRateButtons = mutableListOf<Pair<Float, Button>>()
    private val themeButtons = mutableListOf<Pair<ThemePalette, View>>()
    private lateinit var mediaSwitch: SwitchCompat
    private lateinit var noiseSwitch: SwitchCompat
    private lateinit var bargeInSwitch: SwitchCompat
    private lateinit var autoCalibrateSwitch: SwitchCompat
    private lateinit var silenceStatusText: TextView
    private lateinit var ttsHeadsetBadge: TextView
    private lateinit var ttsStatusText: TextView
    private lateinit var micActiveRouteText: TextView

    private var uiTtsManager: ChitaTtsManager? = null

    private var availableUpdate: VersionInfo? = null
    private var updateDownloading = false
    private var pendingInstallAfterPerm: File? = null

    private val micPermLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { refreshAllUi() }

    private val notifPermLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { refreshAllUi() }

    private val btPermLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) {
        refreshAllUi()
        notifyOverlayRefresh()
    }

    private val stateReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            when (intent?.action) {
                ChitaOverlayService.BROADCAST_UPDATE_AVAILABLE -> {
                    ChitaOverlayService.latestAvailableUpdate?.let { showUpdateBanner(it) }
                }
                ChitaOverlayService.BROADCAST_MIC_STATUS -> {
                    refreshMicStatusUi()
                }
                ChitaOverlayService.BROADCAST_CONFIG_CHANGED -> {
                    refreshAllUi()
                }
                else -> {
                    refreshServiceButton()
                    refreshMicStatusUi()
                }
            }
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        ChitaErrorLogger.installUncaughtHandler(this)
        uiTtsManager = ChitaTtsManager(
            context = this,
            onStatusChanged = { _, msg ->
                runOnUiThread {
                    if (::ttsStatusText.isInitialized) {
                        ttsStatusText.text = msg
                    }
                }
            },
            onHeadsetChanged = {
                runOnUiThread { refreshTtsStatusUi() }
            },
        )
        setContentView(buildUi())

        val filter = IntentFilter().apply {
            addAction(ChitaOverlayService.BROADCAST_SERVICE_STATE)
            addAction(ChitaOverlayService.BROADCAST_UPDATE_AVAILABLE)
            addAction(ChitaOverlayService.BROADCAST_MIC_STATUS)
            addAction(ChitaOverlayService.BROADCAST_CONFIG_CHANGED)
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            registerReceiver(stateReceiver, filter, Context.RECEIVER_NOT_EXPORTED)
        } else {
            @Suppress("DEPRECATION")
            registerReceiver(stateReceiver, filter)
        }

        checkForUpdatesSilently(autoLaunchIfRequested = intent?.getBooleanExtra(EXTRA_START_UPDATE, false) == true)
    }

    override fun onNewIntent(intent: Intent?) {
        super.onNewIntent(intent)
        if (intent?.getBooleanExtra(EXTRA_START_UPDATE, false) == true) {
            val cached = ChitaOverlayService.latestAvailableUpdate ?: availableUpdate
            if (cached != null) {
                showUpdateBanner(cached)
                startOneTapUpdate(cached)
            } else {
                checkForUpdatesSilently(autoLaunchIfRequested = true)
            }
        }
    }

    override fun onResume() {
        super.onResume()
        refreshAllUi()
        val pendingFile = pendingInstallAfterPerm
        if (pendingFile != null && canInstallPackagesCompat()) {
            pendingInstallAfterPerm = null
            launchApkInstaller(pendingFile)
        }
    }

    override fun onDestroy() {
        try {
            unregisterReceiver(stateReceiver)
        } catch (_: Exception) {
        }
        uiTtsManager?.release()
        uiTtsManager = null
        ioExecutor.shutdownNow()
        super.onDestroy()
    }

    private fun dp(v: Int): Int = (v * resources.displayMetrics.density).toInt()

    @Suppress("DEPRECATION")
    private fun currentVersionPair(): Pair<Int, String> {
        return try {
            val pInfo = packageManager.getPackageInfo(packageName, 0)
            val code = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                pInfo.longVersionCode.toInt()
            } else {
                pInfo.versionCode
            }
            code to (pInfo.versionName ?: "1.1")
        } catch (_: Exception) {
            2 to "1.1"
        }
    }

    private fun buildUi(): View {
        val (verCode, verName) = currentVersionPair()
        val scroll = ScrollView(this).apply {
            setBackgroundColor(Color.parseColor("#070A10"))
            isFillViewport = true
        }
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(18), dp(20), dp(18), dp(28))
        }
        scroll.addView(root)

        // Header
        val headerRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        val titleCol = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        }
        titleCol.addView(TextView(this).apply {
            text = "Chita v$verName"
            setTextColor(Color.parseColor("#F8FAFC"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 25f)
            paint.isFakeBoldText = true
        })
        titleCol.addView(TextView(this).apply {
            text = "갤럭시 폴드5 · 산타 속기사 오버레이 (build $verCode)"
            setTextColor(Color.parseColor("#94A3B8"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
        })
        statusPill = TextView(this).apply {
            setPadding(dp(12), dp(6), dp(12), dp(6))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            paint.isFakeBoldText = true
        }
        headerRow.addView(titleCol)
        headerRow.addView(statusPill)
        root.addView(headerRow)

        // Update Banner Card (hidden unless newer version exists)
        updateBannerCard = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            visibility = View.GONE
            setPadding(dp(16), dp(14), dp(16), dp(14))
            background = roundedRect("#0D2A22", "#34D399", 16)
        }
        updateTitleText = TextView(this).apply {
            setTextColor(Color.parseColor("#A7F3D0"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
            paint.isFakeBoldText = true
        }
        updateNotesText = TextView(this).apply {
            setTextColor(Color.parseColor("#CBD5E1"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setPadding(0, dp(4), 0, dp(10))
        }
        updateActionBtn = Button(this).apply {
            text = "원탭 업데이트 설치"
            isAllCaps = false
            setTextColor(Color.parseColor("#052E22"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            paint.isFakeBoldText = true
            background = roundedRect("#6EE7B7", null, 10)
            setOnClickListener {
                availableUpdate?.let { startOneTapUpdate(it) }
            }
        }
        updateBannerCard.addView(updateTitleText)
        updateBannerCard.addView(updateNotesText)
        updateBannerCard.addView(updateActionBtn)
        root.addView(updateBannerCard, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        ).apply { topMargin = dp(12) })

        // Last Error Card (hidden unless last_error.txt exists)
        errorCard = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            visibility = View.GONE
            setPadding(dp(14), dp(12), dp(14), dp(12))
            background = roundedRect("#2D1119", "#FB7185", 14)
        }
        val errHeader = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        errHeader.addView(TextView(this).apply {
            text = "최근 오류 기록 (last_error.txt)"
            setTextColor(Color.parseColor("#FDA4AF"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            paint.isFakeBoldText = true
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        })
        errHeader.addView(Button(this).apply {
            text = "지우기"
            isAllCaps = false
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            setTextColor(Color.parseColor("#FFE4E6"))
            background = roundedRect("#881337", null, 8)
            setOnClickListener {
                ChitaErrorLogger.clearLastError(this@MainActivity)
                refreshErrorCard()
            }
        }, LinearLayout.LayoutParams(dp(64), dp(30)))
        errorBodyText = TextView(this).apply {
            setTextColor(Color.parseColor("#FECDD3"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            setPadding(0, dp(6), 0, 0)
            maxLines = 8
        }
        errorCard.addView(errHeader)
        errorCard.addView(errorBodyText)
        root.addView(errorCard, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        ).apply { topMargin = dp(12) })

        // Big Start / Stop Button + Reset Position Button
        toggleServiceBtn = Button(this).apply {
            isAllCaps = false
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 17f)
            paint.isFakeBoldText = true
            setPadding(dp(16), dp(15), dp(16), dp(15))
            setOnClickListener { onStartStopClicked() }
        }
        root.addView(toggleServiceBtn, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        ).apply { topMargin = dp(14) })

        resetPosBtn = Button(this).apply {
            text = "치타 화면 중앙으로 불러오기 (위치 초기화)"
            isAllCaps = false
            setTextColor(Color.parseColor("#E2E8F0"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            paint.isFakeBoldText = true
            background = roundedRect("#1E293B", "#334155", 12)
            setOnClickListener { onResetCenterClicked() }
        }
        root.addView(resetPosBtn, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            dp(42),
        ).apply { topMargin = dp(8) })

        // Card 1: Permissions
        val permCard = makeCard("권한 체크리스트 (배터리 제한 없음 포함)")
        val (mRow, mBadge, mBtn) = makePermissionRow("마이크 권한 (음성 인식)") {
            micPermLauncher.launch(Manifest.permission.RECORD_AUDIO)
        }
        micStatusBadge = mBadge
        micBtn = mBtn
        permCard.addView(mRow)

        val (nRow, nBadge, nBtn) = makePermissionRow("알림 권한 (백그라운드 유지)") {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                notifPermLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
            }
        }
        notifStatusBadge = nBadge
        notifBtn = nBtn
        permCard.addView(nRow)

        val (oRow, oBadge, oBtn) = makePermissionRow("다른 앱 위에 표시 (오버레이)") {
            val intent = Intent(
                Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                Uri.parse("package:$packageName"),
            )
            startActivity(intent)
        }
        overlayStatusBadge = oBadge
        overlayBtn = oBtn
        permCard.addView(oRow)

        val (bRow, bBadge, bBtn) = makePermissionRow("배터리 제한 없음") {
            requestIgnoreBatteryOptimizations()
        }
        batteryStatusBadge = bBadge
        batteryBtn = bBtn
        permCard.addView(bRow)

        val (btRow, btBadge, btButton) = makePermissionRow("근처 기기 / 블루투스") {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                btPermLauncher.launch(Manifest.permission.BLUETOOTH_CONNECT)
            }
        }
        btStatusBadge = btBadge
        btBtn = btButton
        permCard.addView(btRow)
        root.addView(permCard)

        // Card 2: Bridge Server + Update Check
        val bridgeCard = makeCard("PC 모바일 브릿지 (Tailscale 전용)")
        bridgeInput = EditText(this).apply {
            setText(ChitaPrefs.getBridgeUrl(this@MainActivity))
            setTextColor(Color.parseColor("#F1F5F9"))
            setHintTextColor(Color.parseColor("#64748B"))
            hint = ChitaPrefs.DEFAULT_BRIDGE_URL.ifEmpty { "http://100.x.x.x:8798" }
            inputType = InputType.TYPE_TEXT_VARIATION_URI
            setSingleLine(true)
            setPadding(dp(12), dp(10), dp(12), dp(10))
            background = roundedRect("#0B111B", "#334155", 10)
        }
        bridgeCard.addView(bridgeInput)

        val bridgeBtnRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
        }
        val testBtn = Button(this).apply {
            text = "저장 · 연결 테스트"
            isAllCaps = false
            setTextColor(Color.parseColor("#052E22"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            paint.isFakeBoldText = true
            background = roundedRect("#6EE7B7", null, 10)
            setOnClickListener { onTestBridgeClicked() }
        }
        val checkUpdBtn = Button(this).apply {
            text = "업데이트 확인"
            isAllCaps = false
            setTextColor(Color.parseColor("#E2E8F0"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            paint.isFakeBoldText = true
            background = roundedRect("#1E293B", "#334155", 10)
            setOnClickListener { checkForUpdatesManually() }
        }
        bridgeBtnRow.addView(testBtn, LinearLayout.LayoutParams(0, dp(42), 1.3f).apply {
            marginEnd = dp(8)
        })
        bridgeBtnRow.addView(checkUpdBtn, LinearLayout.LayoutParams(0, dp(42), 1f))
        bridgeCard.addView(bridgeBtnRow, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        ).apply { topMargin = dp(10) })

        testResultText = TextView(this).apply {
            text = "PC Tailscale 브릿지(:8798) 확인 대기"
            setTextColor(Color.parseColor("#94A3B8"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
        }
        bridgeCard.addView(testResultText, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        ).apply { topMargin = dp(8) })
        root.addView(bridgeCard)

        // Card 2.5: Bluetooth TTS + Barge-in
        val ttsCard = makeCard("블루투스 전용 TTS 읽기 & 끼어들기(Barge-in)")
        ttsHeadsetBadge = TextView(this).apply {
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            paint.isFakeBoldText = true
            setPadding(dp(10), dp(7), dp(10), dp(7))
        }
        ttsCard.addView(ttsHeadsetBadge, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        ).apply { bottomMargin = dp(10) })

        ttsCard.addView(makeLabel("산타 답장 음성 읽기 모드"))
        val ttsModeRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        val modeLabels = listOf(
            ChitaPrefs.TTS_MODE_OFF to "항상 끄기",
            ChitaPrefs.TTS_MODE_BT_ONLY to "블루투스만",
            ChitaPrefs.TTS_MODE_ALWAYS to "항상 켜기",
        )
        for ((modeKey, label) in modeLabels) {
            val b = Button(this).apply {
                text = label
                isAllCaps = false
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                paint.isFakeBoldText = true
                setOnClickListener {
                    ChitaPrefs.setTtsMode(this@MainActivity, modeKey)
                    refreshTtsStatusUi()
                }
            }
            ttsModeButtons.add(modeKey to b)
            ttsModeRow.addView(b, LinearLayout.LayoutParams(0, dp(40), 1f).apply {
                marginEnd = dp(6)
            })
        }
        ttsCard.addView(ttsModeRow)

        ttsCard.addView(makeLabel("TTS 말하기 속도").apply {
            setPadding(0, dp(12), 0, dp(6))
        })
        val ttsRateRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        for (rate in ChitaPrefs.TTS_RATE_OPTIONS) {
            val label = if (rate == 1.0f) "1.0x" else "${rate}x"
            val b = Button(this).apply {
                text = label
                isAllCaps = false
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                paint.isFakeBoldText = true
                setOnClickListener {
                    ChitaPrefs.setTtsRate(this@MainActivity, rate)
                    uiTtsManager?.refreshSpeechRate()
                    notifyOverlayRefresh()
                    refreshTtsStatusUi()
                }
            }
            ttsRateButtons.add(rate to b)
            ttsRateRow.addView(b, LinearLayout.LayoutParams(0, dp(38), 1f).apply {
                marginEnd = dp(6)
            })
        }
        ttsCard.addView(ttsRateRow)

        val ttsTestRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        ttsStatusText = TextView(this).apply {
            text = uiTtsManager?.lastStatusMessage ?: "한국어 TTS 확인 중..."
            setTextColor(Color.parseColor("#94A3B8"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        }
        val ttsTestBtn = Button(this).apply {
            text = "TTS 테스트"
            isAllCaps = false
            setTextColor(Color.parseColor("#052E22"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            paint.isFakeBoldText = true
            background = roundedRect("#6EE7B7", null, 8)
            setOnClickListener {
                val (_, msg) = uiTtsManager?.testSpeak() ?: (false to "TTS 미초기화")
                ttsStatusText.text = msg
            }
        }
        ttsTestRow.addView(ttsStatusText)
        ttsTestRow.addView(ttsTestBtn, LinearLayout.LayoutParams(dp(96), dp(36)))
        ttsCard.addView(ttsTestRow, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        ).apply { topMargin = dp(10) })

        bargeInSwitch = SwitchCompat(this).apply {
            text = "말하기 끼어들기 (Barge-in)"
            setTextColor(Color.parseColor("#E2E8F0"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            isChecked = ChitaPrefs.isBargeInEnabled(this@MainActivity)
            setOnCheckedChangeListener { _, isChecked ->
                ChitaPrefs.setBargeInEnabled(this@MainActivity, isChecked)
            }
        }
        ttsCard.addView(bargeInSwitch, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        ).apply { topMargin = dp(10) })
        root.addView(ttsCard)

        // Card 3: Overlay & Audio Customization
        val optCard = makeCard("치타 오버레이 & 음성 인식 설정")

        optCard.addView(makeLabel("마이크 입력 소스 (블루투스 헤드셋 라우팅)"))
        val micModeRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        val micModeLabels = listOf(
            ChitaPrefs.MIC_MODE_HEADSET_FIRST to "헤드셋 우선 (자동)",
            ChitaPrefs.MIC_MODE_PHONE_ONLY to "폰 내장 마이크",
        )
        for ((modeKey, label) in micModeLabels) {
            val b = Button(this).apply {
                text = label
                isAllCaps = false
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                paint.isFakeBoldText = true
                setOnClickListener {
                    ChitaPrefs.setMicInputMode(this@MainActivity, modeKey)
                    notifyOverlayRefresh()
                    refreshMicStatusUi()
                }
            }
            micModeButtons.add(modeKey to b)
            micModeRow.addView(b, LinearLayout.LayoutParams(0, dp(38), 1f).apply {
                marginEnd = dp(6)
            })
        }
        optCard.addView(micModeRow)

        micActiveRouteText = TextView(this).apply {
            text = "🎙️ 대기 중"
            setTextColor(Color.parseColor("#CBD5E1"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setPadding(dp(10), dp(7), dp(10), dp(7))
            background = roundedRect("#0B111B", "#334155", 10)
        }
        optCard.addView(micActiveRouteText, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        ).apply { topMargin = dp(8); bottomMargin = dp(12) })

        optCard.addView(makeLabel("문장 끝 침묵 대기 시간 (말 잘림 방지)"))
        val silenceRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        for (ms in ChitaPrefs.SILENCE_CUT_OPTIONS_MS) {
            val label = String.format("%.1f초", ms / 1000.0)
            val b = Button(this).apply {
                text = label
                isAllCaps = false
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
                paint.isFakeBoldText = true
                setOnClickListener {
                    ChitaPrefs.resetAdaptiveCounters(this@MainActivity, ms)
                    notifyOverlayRefresh()
                    refreshOptionsUi()
                }
            }
            silenceButtons.add(ms to b)
            silenceRow.addView(b, LinearLayout.LayoutParams(0, dp(38), 1f).apply {
                marginEnd = dp(6)
            })
        }
        optCard.addView(silenceRow)

        val autoRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        autoCalibrateSwitch = SwitchCompat(this).apply {
            text = "침묵 대기 자동 보정 (실사용 학습)"
            setTextColor(Color.parseColor("#E2E8F0"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            isChecked = ChitaPrefs.isAutoCalibrateEnabled(this@MainActivity)
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
            setOnCheckedChangeListener { _, isChecked ->
                ChitaPrefs.setAutoCalibrateEnabled(this@MainActivity, isChecked)
                refreshOptionsUi()
            }
        }
        val resetSilenceBtn = Button(this).apply {
            text = "2.2초 초기화"
            isAllCaps = false
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            setTextColor(Color.parseColor("#E2E8F0"))
            background = roundedRect("#1E293B", "#334155", 8)
            setOnClickListener {
                ChitaPrefs.resetAdaptiveCounters(this@MainActivity, ChitaPrefs.DEFAULT_SILENCE_CUT_MS)
                notifyOverlayRefresh()
                refreshOptionsUi()
            }
        }
        autoRow.addView(autoCalibrateSwitch)
        autoRow.addView(resetSilenceBtn, LinearLayout.LayoutParams(dp(92), dp(32)))
        optCard.addView(autoRow, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        ).apply { topMargin = dp(10) })

        silenceStatusText = TextView(this).apply {
            setTextColor(Color.parseColor("#94A3B8"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
        }
        optCard.addView(silenceStatusText, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        ).apply { topMargin = dp(4) })

        val nsAvail = NoiseSuppressor.isAvailable()
        noiseSwitch = SwitchCompat(this).apply {
            text = "소음 억제 NoiseSuppressor (${if (nsAvail) "기기 지원됨" else "미지원"})"
            setTextColor(Color.parseColor("#E2E8F0"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            isEnabled = nsAvail
            isChecked = nsAvail && ChitaPrefs.isNoiseSuppressorEnabled(this@MainActivity)
            setOnCheckedChangeListener { _, isChecked ->
                ChitaPrefs.setNoiseSuppressorEnabled(this@MainActivity, isChecked)
            }
        }
        optCard.addView(noiseSwitch, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        ).apply { topMargin = dp(12) })

        mediaSwitch = SwitchCompat(this).apply {
            text = "미디어 재생 중 자동 차단 (에코 게이트)"
            setTextColor(Color.parseColor("#E2E8F0"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            isChecked = ChitaPrefs.isBlockDuringMedia(this@MainActivity)
            setOnCheckedChangeListener { _, isChecked ->
                ChitaPrefs.setBlockDuringMedia(this@MainActivity, isChecked)
            }
        }
        optCard.addView(mediaSwitch, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        ).apply { topMargin = dp(10) })

        optCard.addView(makeLabel("말풍선 글자 크기").apply {
            setPadding(0, dp(14), 0, dp(6))
        })
        val sizeRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        for (sp in ChitaPrefs.FONT_SIZES) {
            val b = Button(this).apply {
                text = "${sp.toInt()}sp"
                isAllCaps = false
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
                paint.isFakeBoldText = true
                setOnClickListener {
                    ChitaPrefs.setBubbleTextSizeSp(this@MainActivity, sp)
                    notifyOverlayRefresh()
                    refreshOptionsUi()
                }
            }
            fontButtons.add(sp to b)
            sizeRow.addView(b, LinearLayout.LayoutParams(0, dp(40), 1f).apply {
                marginEnd = dp(6)
            })
        }
        optCard.addView(sizeRow)

        optCard.addView(makeLabel("테마색").apply {
            setPadding(0, dp(14), 0, dp(6))
        })
        val swatchRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
        }
        for (palette in ChitaPrefs.THEMES) {
            val dot = TextView(this).apply {
                text = palette.label
                gravity = Gravity.CENTER
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
                paint.isFakeBoldText = true
                setTextColor(Color.parseColor("#07130F"))
                setOnClickListener {
                    ChitaPrefs.setThemeId(this@MainActivity, palette.id)
                    notifyOverlayRefresh()
                    refreshOptionsUi()
                }
            }
            themeButtons.add(palette to dot)
            swatchRow.addView(dot, LinearLayout.LayoutParams(0, dp(36), 1f).apply {
                marginEnd = dp(6)
            })
        }
        optCard.addView(swatchRow)
        root.addView(optCard)

        root.addView(TextView(this).apply {
            text = "치타 조작: 탭 = 일시정지/재개 · 드래그 = 이동(안전 영역 자동 보정) · 길게 누르기 = 이 설정 열기"
            setTextColor(Color.parseColor("#64748B"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setPadding(dp(4), dp(14), dp(4), 0)
        })

        return scroll
    }

    private fun makeCard(title: String): LinearLayout {
        val card = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(16), dp(14), dp(16), dp(16))
            background = roundedRect("#0F172A", "#1E293B", 16)
        }
        card.addView(TextView(this).apply {
            text = title
            setTextColor(Color.parseColor("#6EE7B7"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            paint.isFakeBoldText = true
            setPadding(0, 0, 0, dp(10))
        })
        return card.apply {
            layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT,
            ).apply { topMargin = dp(14) }
        }
    }

    private fun makeLabel(text: String): TextView = TextView(this).apply {
        this.text = text
        setTextColor(Color.parseColor("#CBD5E1"))
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
        setPadding(0, 0, 0, dp(6))
    }

    private fun makePermissionRow(
        title: String,
        onClick: () -> Unit,
    ): Triple<LinearLayout, TextView, Button> {
        val row = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(0, dp(5), 0, dp(5))
        }
        val label = TextView(this).apply {
            text = title
            setTextColor(Color.parseColor("#E2E8F0"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 13f)
            layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
        }
        val badge = TextView(this).apply {
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 11f)
            paint.isFakeBoldText = true
            setPadding(dp(8), dp(4), dp(8), dp(4))
        }
        val btn = Button(this).apply {
            text = "허용"
            isAllCaps = false
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            setTextColor(Color.parseColor("#052E22"))
            background = roundedRect("#6EE7B7", null, 8)
            setOnClickListener { onClick() }
        }
        row.addView(label)
        row.addView(badge, LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.WRAP_CONTENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        ).apply { marginEnd = dp(8) })
        row.addView(btn, LinearLayout.LayoutParams(dp(64), dp(34)))
        return Triple(row, badge, btn)
    }

    private fun roundedRect(fillHex: String, strokeHex: String?, radiusDp: Int): GradientDrawable {
        return GradientDrawable().apply {
            shape = GradientDrawable.RECTANGLE
            cornerRadius = dp(radiusDp).toFloat()
            setColor(Color.parseColor(fillHex))
            if (strokeHex != null) {
                setStroke(dp(1), Color.parseColor(strokeHex))
            }
        }
    }

    private fun hasMicPermission(): Boolean =
        ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED

    private fun hasNotifPermission(): Boolean =
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED
        } else {
            true
        }

    private fun hasOverlayPermission(): Boolean = Settings.canDrawOverlays(this)

    private fun hasBluetoothConnectPermission(): Boolean =
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            ContextCompat.checkSelfPermission(this, Manifest.permission.BLUETOOTH_CONNECT) == PackageManager.PERMISSION_GRANTED
        } else {
            true
        }

    private fun isIgnoringBatteryOptimizations(): Boolean {
        return try {
            val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
            pm.isIgnoringBatteryOptimizations(packageName)
        } catch (_: Throwable) {
            false
        }
    }

    private fun requestIgnoreBatteryOptimizations() {
        try {
            val intent = Intent(
                Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                Uri.parse("package:$packageName"),
            )
            startActivity(intent)
        } catch (_: Throwable) {
            try {
                startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
            } catch (t: Throwable) {
                ChitaErrorLogger.recordError(this, "batteryOptSettings", t)
                refreshErrorCard()
            }
        }
    }

    private fun canInstallPackagesCompat(): Boolean =
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            packageManager.canRequestPackageInstalls()
        } else {
            true
        }

    private fun refreshAllUi() {
        updatePermRow(hasMicPermission(), micStatusBadge, micBtn)
        updatePermRow(hasNotifPermission(), notifStatusBadge, notifBtn)
        updatePermRow(hasOverlayPermission(), overlayStatusBadge, overlayBtn)
        updatePermRow(
            granted = isIgnoringBatteryOptimizations(),
            badge = batteryStatusBadge,
            btn = batteryBtn,
            missingLabel = "미허용 — 화면 OFF 시 끊길 수 있음",
        )
        batteryStatusBadge.setTextSize(TypedValue.COMPLEX_UNIT_SP, if (isIgnoringBatteryOptimizations()) 11f else 10f)
        updatePermRow(hasBluetoothConnectPermission(), btStatusBadge, btBtn)
        refreshServiceButton()
        refreshOptionsUi()
        refreshTtsStatusUi()
        refreshMicStatusUi()
        refreshErrorCard()
    }

    private fun refreshMicStatusUi() {
        val micMode = ChitaPrefs.getMicInputMode(this)
        for ((key, btn) in micModeButtons) {
            val selected = key == micMode
            btn.background = roundedRect(
                if (selected) "#6EE7B7" else "#1E293B",
                if (selected) "#A7F3D0" else "#334155",
                10,
            )
            btn.setTextColor(Color.parseColor(if (selected) "#052E22" else "#CBD5E1"))
        }

        if (::micActiveRouteText.isInitialized) {
            if (ChitaOverlayService.isRunning) {
                val live = ChitaOverlayService.currentMicStatus
                micActiveRouteText.text = live
                val isHeadset = live.startsWith("🎙️ 블루투스:") || live.startsWith("🎙️ 헤드셋:")
                micActiveRouteText.setTextColor(Color.parseColor(if (isHeadset) "#6EE7B7" else "#CBD5E1"))
                micActiveRouteText.background = roundedRect(
                    if (isHeadset) "#103329" else "#0B111B",
                    if (isHeadset) "#2F9E73" else "#334155",
                    10,
                )
            } else {
                val preview = when {
                    micMode == ChitaPrefs.MIC_MODE_PHONE_ONLY -> "🎙️ 대기 중 (설정: 폰 내장 마이크)"
                    !hasBluetoothConnectPermission() -> "🎙️ 대기 중 (근처 기기/블루투스 권한 필요)"
                    uiTtsManager?.isHeadsetConnected() == true -> "🎙️ 대기 중 (시작 시 헤드셋 마이크 연결)"
                    else -> "🎙️ 대기 중 (헤드셋 미연결 — 폰 내장 마이크)"
                }
                micActiveRouteText.text = preview
                micActiveRouteText.setTextColor(Color.parseColor("#94A3B8"))
                micActiveRouteText.background = roundedRect("#0B111B", "#334155", 10)
            }
        }
    }

    private fun refreshTtsStatusUi() {
        val mode = ChitaPrefs.getTtsMode(this)
        val hasBt = uiTtsManager?.isHeadsetConnected() == true
        for ((key, btn) in ttsModeButtons) {
            val selected = key == mode
            btn.background = roundedRect(
                if (selected) "#6EE7B7" else "#1E293B",
                if (selected) "#A7F3D0" else "#334155",
                10,
            )
            btn.setTextColor(Color.parseColor(if (selected) "#052E22" else "#CBD5E1"))
        }

        val curRate = ChitaPrefs.getTtsRate(this)
        for ((rate, btn) in ttsRateButtons) {
            val selected = kotlin.math.abs(rate - curRate) < 0.01f
            btn.background = roundedRect(
                if (selected) "#6EE7B7" else "#1E293B",
                if (selected) "#A7F3D0" else "#334155",
                10,
            )
            btn.setTextColor(Color.parseColor(if (selected) "#052E22" else "#CBD5E1"))
        }

        if (::bargeInSwitch.isInitialized) {
            val want = ChitaPrefs.isBargeInEnabled(this)
            if (bargeInSwitch.isChecked != want) {
                bargeInSwitch.isChecked = want
            }
        }

        if (::ttsHeadsetBadge.isInitialized) {
            when {
                mode == ChitaPrefs.TTS_MODE_OFF -> {
                    ttsHeadsetBadge.text = "🔇 TTS 꺼짐 — 말풍선으로만 표시"
                    ttsHeadsetBadge.setTextColor(Color.parseColor("#94A3B8"))
                    ttsHeadsetBadge.background = roundedRect("#1E293B", "#334155", 10)
                }
                hasBt -> {
                    ttsHeadsetBadge.text = "🎧 블루투스/헤드셋 연결됨 — 답장 즉시 읽기 + 끼어들기 활성"
                    ttsHeadsetBadge.setTextColor(Color.parseColor("#6EE7B7"))
                    ttsHeadsetBadge.background = roundedRect("#103329", "#2F9E73", 10)
                }
                mode == ChitaPrefs.TTS_MODE_ALWAYS -> {
                    ttsHeadsetBadge.text = "🔊 스피커 항상 켜기 — 에코 가드 활성 (BT 미연결)"
                    ttsHeadsetBadge.setTextColor(Color.parseColor("#FDE68A"))
                    ttsHeadsetBadge.background = roundedRect("#33280B", "#D97706", 10)
                }
                else -> {
                    ttsHeadsetBadge.text = "🔇 스피커 — TTS 생략 (블루투스 연결 시 자동 읽기)"
                    ttsHeadsetBadge.setTextColor(Color.parseColor("#CBD5E1"))
                    ttsHeadsetBadge.background = roundedRect("#1E293B", "#334155", 10)
                }
            }
        }
    }

    private fun refreshErrorCard() {
        val err = ChitaErrorLogger.readLastError(this)
        if (err.isNotEmpty()) {
            errorBodyText.text = err
            errorCard.visibility = View.VISIBLE
        } else {
            errorCard.visibility = View.GONE
        }
    }

    private fun updatePermRow(
        granted: Boolean,
        badge: TextView,
        btn: Button,
        missingLabel: String = "필요",
    ) {
        if (granted) {
            badge.text = "허용됨"
            badge.setTextColor(Color.parseColor("#6EE7B7"))
            badge.background = roundedRect("#103329", "#2F9E73", 8)
            btn.visibility = View.GONE
        } else {
            badge.text = missingLabel
            badge.setTextColor(Color.parseColor("#FDA4AF"))
            badge.background = roundedRect("#3B1420", "#E11D48", 8)
            btn.visibility = View.VISIBLE
        }
    }

    private fun refreshServiceButton() {
        val running = ChitaOverlayService.isRunning
        if (running) {
            statusPill.text = "실행 중"
            statusPill.setTextColor(Color.parseColor("#6EE7B7"))
            statusPill.background = roundedRect("#103329", "#2F9E73", 99)
            toggleServiceBtn.text = "치타 중지"
            toggleServiceBtn.setTextColor(Color.parseColor("#FFE4E6"))
            toggleServiceBtn.background = roundedRect("#9F1239", "#FB7185", 14)
        } else {
            statusPill.text = "대기 중"
            statusPill.setTextColor(Color.parseColor("#94A3B8"))
            statusPill.background = roundedRect("#1E293B", "#334155", 99)
            toggleServiceBtn.text = "치타 시작"
            toggleServiceBtn.setTextColor(Color.parseColor("#052E22"))
            toggleServiceBtn.background = roundedRect("#6EE7B7", "#A7F3D0", 14)
        }
    }

    private fun refreshOptionsUi() {
        val curSilence = ChitaPrefs.getSilenceCutMs(this)
        for ((ms, btn) in silenceButtons) {
            val selected = ms == curSilence
            btn.background = roundedRect(
                if (selected) "#6EE7B7" else "#1E293B",
                if (selected) "#A7F3D0" else "#334155",
                10,
            )
            btn.setTextColor(Color.parseColor(if (selected) "#052E22" else "#CBD5E1"))
        }

        if (::autoCalibrateSwitch.isInitialized) {
            val autoOn = ChitaPrefs.isAutoCalibrateEnabled(this)
            if (autoCalibrateSwitch.isChecked != autoOn) {
                autoCalibrateSwitch.isChecked = autoOn
            }
            val quickCnt = ChitaPrefs.getQuickContinuationCount(this)
            val cleanCnt = ChitaPrefs.getCleanStreakCount(this)
            if (::silenceStatusText.isInitialized) {
                val secStr = String.format("%.1f초", curSilence / 1000.0)
                silenceStatusText.text = if (autoOn) {
                    "현재: $secStr (자동 보정 중 · 잘림 감지 ${quickCnt}회 · 정상 ${cleanCnt}회)"
                } else {
                    "현재: $secStr (자동 보정 꺼짐 · 수동 고정)"
                }
            }
        }

        val curSp = ChitaPrefs.getBubbleTextSizeSp(this)
        for ((sp, btn) in fontButtons) {
            val selected = sp == curSp
            btn.background = roundedRect(
                if (selected) "#6EE7B7" else "#1E293B",
                if (selected) "#A7F3D0" else "#334155",
                10,
            )
            btn.setTextColor(Color.parseColor(if (selected) "#052E22" else "#CBD5E1"))
        }

        val curTheme = ChitaPrefs.getThemeId(this)
        for ((palette, view) in themeButtons) {
            val selected = palette.id == curTheme
            view.background = roundedRect(
                palette.acc,
                if (selected) "#FFFFFF" else null,
                10,
            )
            view.alpha = if (selected) 1.0f else 0.55f
        }
    }

    private fun onStartStopClicked() {
        if (ChitaOverlayService.isRunning) {
            startService(Intent(this, ChitaOverlayService::class.java).apply {
                action = ChitaOverlayService.ACTION_STOP
            })
            return
        }

        val typedUrl = bridgeInput.text.toString().trim()
        if (!BridgeClient.isAllowedBridgeUrl(typedUrl)) {
            testResultText.text = "Tailscale(100.64.0.0/10) 또는 localhost 주소만 사용할 수 있습니다."
            testResultText.setTextColor(Color.parseColor("#FDA4AF"))
            return
        }
        ChitaPrefs.setBridgeUrl(this, typedUrl)

        if (!hasMicPermission()) {
            micPermLauncher.launch(Manifest.permission.RECORD_AUDIO)
            return
        }
        if (!hasNotifPermission() && Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            notifPermLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
            return
        }
        if (!hasOverlayPermission()) {
            startActivity(Intent(
                Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                Uri.parse("package:$packageName"),
            ))
            return
        }

        val intent = Intent(this, ChitaOverlayService::class.java).apply {
            action = ChitaOverlayService.ACTION_START
        }
        ContextCompat.startForegroundService(this, intent)
    }

    private fun onResetCenterClicked() {
        if (ChitaOverlayService.isRunning) {
            startService(Intent(this, ChitaOverlayService::class.java).apply {
                action = ChitaOverlayService.ACTION_RESET_POSITION
            })
            testResultText.text = "치타를 현재 화면 중앙으로 불러왔습니다."
            testResultText.setTextColor(Color.parseColor("#6EE7B7"))
        } else {
            ChitaPrefs.setOverlayPos(this, 120, 320)
            testResultText.text = "오버레이 위치를 초기화했습니다. 치타 시작을 눌러 주세요."
            testResultText.setTextColor(Color.parseColor("#CBD5E1"))
        }
    }

    private fun onTestBridgeClicked() {
        val url = bridgeInput.text.toString().trim()
        if (!BridgeClient.isAllowedBridgeUrl(url)) {
            testResultText.text = "차단됨: Tailscale(100.64.0.0/10) 또는 localhost 주소만 허용됩니다."
            testResultText.setTextColor(Color.parseColor("#FDA4AF"))
            return
        }
        ChitaPrefs.setBridgeUrl(this, url)
        testResultText.text = "연결 확인 중..."
        testResultText.setTextColor(Color.parseColor("#CBD5E1"))
        ioExecutor.execute {
            val res = BridgeClient.testHealth(url)
            runOnUiThread {
                testResultText.text = res.message
                testResultText.setTextColor(
                    Color.parseColor(if (res.ok) "#6EE7B7" else "#FDA4AF"),
                )
            }
        }
    }

    private fun checkForUpdatesSilently(autoLaunchIfRequested: Boolean) {
        val url = ChitaPrefs.getBridgeUrl(this)
        val (curCode, _) = currentVersionPair()
        ioExecutor.execute {
            val info = BridgeClient.checkVersion(url)
            if (info.ok && info.versionCode > curCode) {
                runOnUiThread {
                    showUpdateBanner(info)
                    if (autoLaunchIfRequested) {
                        startOneTapUpdate(info)
                    }
                }
            }
        }
    }

    private fun checkForUpdatesManually() {
        val url = bridgeInput.text.toString().trim()
        if (!BridgeClient.isAllowedBridgeUrl(url)) {
            testResultText.text = "Tailscale 주소만 허용됩니다."
            testResultText.setTextColor(Color.parseColor("#FDA4AF"))
            return
        }
        ChitaPrefs.setBridgeUrl(this, url)
        val (curCode, curName) = currentVersionPair()
        testResultText.text = "업데이트 확인 중..."
        testResultText.setTextColor(Color.parseColor("#CBD5E1"))
        ioExecutor.execute {
            val info = BridgeClient.checkVersion(url)
            runOnUiThread {
                if (!info.ok) {
                    testResultText.text = "업데이트 확인 실패: ${info.error}"
                    testResultText.setTextColor(Color.parseColor("#FDA4AF"))
                } else if (info.versionCode > curCode) {
                    showUpdateBanner(info)
                    testResultText.text = "새 버전 v${info.versionName} (code ${info.versionCode}) 사용 가능!"
                    testResultText.setTextColor(Color.parseColor("#6EE7B7"))
                } else {
                    updateBannerCard.visibility = View.GONE
                    testResultText.text = "최신 버전입니다 (현재 v$curName / 서버 v${info.versionName})."
                    testResultText.setTextColor(Color.parseColor("#6EE7B7"))
                }
            }
        }
    }

    private fun showUpdateBanner(info: VersionInfo) {
        availableUpdate = info
        val mb = info.sizeBytes / (1024.0 * 1024.0)
        updateTitleText.text = "새 버전 v${info.versionName} 업데이트 가능 (${String.format("%.2f MB", mb)})"
        updateNotesText.text = info.notes.ifBlank { "원탭으로 새 APK를 받아 바로 덮어쓰기 설치합니다." }
        updateBannerCard.visibility = View.VISIBLE
    }

    private fun startOneTapUpdate(info: VersionInfo) {
        if (updateDownloading) return
        updateDownloading = true
        updateActionBtn.isEnabled = false
        updateActionBtn.text = "다운로드 중... 0%"
        val url = ChitaPrefs.getBridgeUrl(this)

        ioExecutor.execute {
            try {
                val apkFile = BridgeClient.downloadUpdateApk(this, url, info) { pct ->
                    runOnUiThread { updateActionBtn.text = "다운로드 중... $pct%" }
                }
                runOnUiThread {
                    updateDownloading = false
                    updateActionBtn.isEnabled = true
                    updateActionBtn.text = "원탭 업데이트 설치"
                    if (!canInstallPackagesCompat() && Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                        pendingInstallAfterPerm = apkFile
                        testResultText.text = "이 앱의 출처 허용을 켜면 바로 설치가 시작됩니다."
                        testResultText.setTextColor(Color.parseColor("#FDE68A"))
                        startActivity(Intent(
                            Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                            Uri.parse("package:$packageName"),
                        ))
                    } else {
                        launchApkInstaller(apkFile)
                    }
                }
            } catch (e: Exception) {
                ChitaErrorLogger.recordError(this, "selfUpdateDownload", e)
                runOnUiThread {
                    updateDownloading = false
                    updateActionBtn.isEnabled = true
                    updateActionBtn.text = "다시 시도"
                    testResultText.text = "업데이트 실패: ${e.message}"
                    testResultText.setTextColor(Color.parseColor("#FDA4AF"))
                    refreshErrorCard()
                }
            }
        }
    }

    private fun launchApkInstaller(apkFile: File) {
        try {
            val uri = FileProvider.getUriForFile(this, "$packageName.fileprovider", apkFile)
            val intent = Intent(Intent.ACTION_VIEW).apply {
                setDataAndType(uri, "application/vnd.android.package-archive")
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
            }
            startActivity(intent)
        } catch (t: Throwable) {
            ChitaErrorLogger.recordError(this, "launchApkInstaller", t)
            refreshErrorCard()
            testResultText.text = "설치 화면 호출 실패: ${t.message}"
            testResultText.setTextColor(Color.parseColor("#FDA4AF"))
        }
    }

    private fun notifyOverlayRefresh() {
        if (ChitaOverlayService.isRunning) {
            startService(Intent(this, ChitaOverlayService::class.java).apply {
                action = ChitaOverlayService.ACTION_REFRESH_CONFIG
            })
        }
    }
}
