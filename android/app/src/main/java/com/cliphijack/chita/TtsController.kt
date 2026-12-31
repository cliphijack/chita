package com.cliphijack.chita

import android.content.Context
import android.media.AudioAttributes
import android.media.AudioDeviceCallback
import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.os.Handler
import android.os.Looper
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import java.util.Locale
import java.util.UUID

object TtsUtils {
    // AudioDeviceInfo.TYPE_BLE_HEADSET = 26 (API 31+)
    private const val TYPE_BLE_HEADSET_COMPAT = 26

    private val HEADSET_OUTPUT_TYPES = setOf(
        AudioDeviceInfo.TYPE_BLUETOOTH_A2DP,
        AudioDeviceInfo.TYPE_BLUETOOTH_SCO,
        TYPE_BLE_HEADSET_COMPAT,
        AudioDeviceInfo.TYPE_WIRED_HEADSET,
        AudioDeviceInfo.TYPE_USB_HEADSET,
    )

    private val URL_REGEX = Regex("""https?://\S+""")
    private val MARKDOWN_REGEX = Regex("""[*_`~#>]+""")
    private val TAG_PREFIX_REGEX = Regex("""^(산타\s*:\s*|\[[^\]]+\]\s*)+""")
    private val EMOJI_AND_SYMBOL_REGEX = Regex("""[\p{So}\p{Cs}\uFE0E\uFE0F\u200D]""")
    private val MULTI_SPACE_REGEX = Regex("""\s+""")

    fun isHeadsetDeviceType(deviceType: Int): Boolean = deviceType in HEADSET_OUTPUT_TYPES

    fun shouldSpeakTts(mode: String, hasHeadset: Boolean): Boolean {
        return when (mode) {
            ChitaPrefs.TTS_MODE_OFF -> false
            ChitaPrefs.TTS_MODE_ALWAYS -> true
            else -> hasHeadset
        }
    }

    /**
     * 말풍선 텍스트에서 이모지·마크다운·URL·접두 태그를 제거해 TTS 발화용 자연스러운 한 줄로 정리한다.
     */
    fun sanitizeForSpeech(rawText: String): String {
        var s = rawText.trim()
        if (s.isEmpty()) return ""
        s = TAG_PREFIX_REGEX.replace(s, "")
        s = URL_REGEX.replace(s, " 링크 ")
        s = MARKDOWN_REGEX.replace(s, " ")
        s = EMOJI_AND_SYMBOL_REGEX.replace(s, "")
        s = MULTI_SPACE_REGEX.replace(s, " ").trim()
        if (s.endsWith("...")) {
            s = s.removeSuffix("...").trim()
        }
        return s
    }
}

class ChitaTtsManager(
    context: Context,
    private val onStatusChanged: ((koreanSupported: Boolean, statusMessage: String) -> Unit)? = null,
    private val onHeadsetChanged: ((connected: Boolean) -> Unit)? = null,
) {
    private val appCtx = context.applicationContext
    private val audioManager = appCtx.getSystemService(Context.AUDIO_SERVICE) as AudioManager
    private val mainHandler = Handler(Looper.getMainLooper())

    private var tts: TextToSpeech? = null
    @Volatile
    private var ttsReady = false
    @Volatile
    var koreanSupported: Boolean = false
        private set
    @Volatile
    var isSpeaking: Boolean = false
        private set
    @Volatile
    var lastStatusMessage: String = "TTS 초기화 중..."
        private set

    private val deviceCallback = object : AudioDeviceCallback() {
        override fun onAudioDevicesAdded(addedDevices: Array<out AudioDeviceInfo>?) {
            onHeadsetChanged?.invoke(isHeadsetConnected())
        }

        override fun onAudioDevicesRemoved(removedDevices: Array<out AudioDeviceInfo>?) {
            onHeadsetChanged?.invoke(isHeadsetConnected())
        }
    }

    init {
        try {
            audioManager.registerAudioDeviceCallback(deviceCallback, mainHandler)
        } catch (_: Throwable) {
        }

        try {
            tts = TextToSpeech(appCtx) { status ->
                if (status != TextToSpeech.SUCCESS) {
                    ttsReady = false
                    koreanSupported = false
                    lastStatusMessage = "TTS 엔진 초기화 실패 (조용히 생략)"
                    onStatusChanged?.invoke(false, lastStatusMessage)
                    return@TextToSpeech
                }
                val engine = tts ?: return@TextToSpeech
                val langRes = try {
                    engine.setLanguage(Locale.KOREAN)
                } catch (_: Throwable) {
                    TextToSpeech.LANG_NOT_SUPPORTED
                }
                if (langRes == TextToSpeech.LANG_MISSING_DATA || langRes == TextToSpeech.LANG_NOT_SUPPORTED) {
                    ttsReady = false
                    koreanSupported = false
                    lastStatusMessage = "한국어 TTS 미지원 (조용히 생략)"
                    onStatusChanged?.invoke(false, lastStatusMessage)
                    return@TextToSpeech
                }

                try {
                    engine.setSpeechRate(ChitaPrefs.getTtsRate(appCtx))
                    applyCompatibleAudioAttributes(engine)
                    engine.setOnUtteranceProgressListener(object : UtteranceProgressListener() {
                        override fun onStart(utteranceId: String?) {
                            isSpeaking = true
                        }

                        override fun onDone(utteranceId: String?) {
                            isSpeaking = false
                        }

                        @Deprecated("Deprecated in Java")
                        override fun onError(utteranceId: String?) {
                            isSpeaking = false
                        }

                        override fun onError(utteranceId: String?, errorCode: Int) {
                            isSpeaking = false
                        }

                        override fun onStop(utteranceId: String?, interrupted: Boolean) {
                            isSpeaking = false
                        }
                    })
                } catch (_: Throwable) {
                }

                ttsReady = true
                koreanSupported = true
                lastStatusMessage = "한국어 TTS 준비됨"
                onStatusChanged?.invoke(true, lastStatusMessage)
            }
        } catch (t: Throwable) {
            ttsReady = false
            koreanSupported = false
            lastStatusMessage = "TTS 사용 불가: ${t.message}"
            onStatusChanged?.invoke(false, lastStatusMessage)
        }
    }

    fun isHeadsetConnected(): Boolean {
        return try {
            val devices = audioManager.getDevices(AudioManager.GET_DEVICES_OUTPUTS)
            devices.any { TtsUtils.isHeadsetDeviceType(it.type) }
        } catch (_: Throwable) {
            false
        }
    }

    fun speakReply(rawText: String): Boolean {
        val mode = ChitaPrefs.getTtsMode(appCtx)
        val headset = isHeadsetConnected()
        if (!TtsUtils.shouldSpeakTts(mode, headset)) {
            return false
        }
        if (!ttsReady || !koreanSupported) {
            return false
        }
        val clean = TtsUtils.sanitizeForSpeech(rawText)
        if (clean.isEmpty()) return false

        return try {
            val engine = tts ?: return false
            engine.setSpeechRate(ChitaPrefs.getTtsRate(appCtx))
            applyCompatibleAudioAttributes(engine)
            val uid = UUID.randomUUID().toString()
            isSpeaking = true
            val res = engine.speak(clean, TextToSpeech.QUEUE_FLUSH, null, uid)
            if (res != TextToSpeech.SUCCESS) {
                isSpeaking = false
                false
            } else {
                true
            }
        } catch (t: Throwable) {
            isSpeaking = false
            ChitaErrorLogger.recordError(appCtx, "ttsSpeak", t)
            false
        }
    }

    fun testSpeak(): Pair<Boolean, String> {
        val mode = ChitaPrefs.getTtsMode(appCtx)
        val headset = isHeadsetConnected()
        if (mode == ChitaPrefs.TTS_MODE_OFF) {
            return false to "TTS가 '항상 끄기' 상태입니다."
        }
        if (mode == ChitaPrefs.TTS_MODE_BT_ONLY && !headset) {
            return false to "스피커 상태 — 블루투스 연결 시에만 읽습니다."
        }
        if (!ttsReady || !koreanSupported) {
            return false to lastStatusMessage
        }
        val ok = speakReply("안녕하세요, 치타 블루투스 음성 테스트입니다.")
        return if (ok) true to "TTS 테스트 재생 중..." else false to "TTS 재생 실패"
    }

    private fun applyCompatibleAudioAttributes(engine: TextToSpeech) {
        val inComm = try {
            audioManager.mode == AudioManager.MODE_IN_COMMUNICATION
        } catch (_: Throwable) {
            false
        }
        val usage = if (inComm) {
            AudioAttributes.USAGE_VOICE_COMMUNICATION
        } else {
            AudioAttributes.USAGE_ASSISTANCE_NAVIGATION_GUIDANCE
        }
        engine.setAudioAttributes(
            AudioAttributes.Builder()
                .setUsage(usage)
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                .build(),
        )
    }

    fun refreshSpeechRate() {
        try {
            tts?.setSpeechRate(ChitaPrefs.getTtsRate(appCtx))
        } catch (_: Throwable) {
        }
    }

    fun stop() {
        isSpeaking = false
        try {
            tts?.stop()
        } catch (_: Throwable) {
        }
    }

    fun release() {
        stop()
        try {
            audioManager.unregisterAudioDeviceCallback(deviceCallback)
        } catch (_: Throwable) {
        }
        try {
            tts?.shutdown()
        } catch (_: Throwable) {
        }
        tts = null
        ttsReady = false
    }
}
