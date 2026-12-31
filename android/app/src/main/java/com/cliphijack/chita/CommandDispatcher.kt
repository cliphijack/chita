package com.cliphijack.chita

import kotlin.math.abs

data class CommandResult(
    val ok: Boolean,
    val bubbleText: String,
    val speakText: String = "",
    val ackMessage: String = bubbleText,
)

/**
 * 향후 AccessibilityService(DroidPod 스타일 화면 제어) 옵션 모듈을 꽂기 위한 확장 인터페이스.
 */
interface ScreenAutomationExtension {
    fun canHandle(cmd: String): Boolean
    fun execute(cmd: String, args: Map<String, Any?>): CommandResult
}

interface CommandHost {
    fun setPaused(paused: Boolean)
    fun resetCenter()
    fun setTtsMode(mode: String)
    fun setTtsRate(rate: Float)
    fun setBargeInEnabled(enabled: Boolean)
    fun setSilenceCutMs(ms: Int)
    fun setMicInputMode(mode: String)
    fun setFontSizeSp(sp: Float)
    fun setVolumePercent(percent: Int)
    fun openPackage(packageName: String): Boolean
    fun speakNow(text: String)
    fun triggerUpdateCheck()
    fun refreshUi()
}

class CommandDispatcher(
    private val host: CommandHost,
    private val screenExtension: ScreenAutomationExtension? = null,
) {
    companion object {
        private val VALID_PACKAGE_REGEX = Regex("""^[a-zA-Z0-9_]+(\.[a-zA-Z0-9_]+)+$""")
        private val ALLOWED_SILENCE_SEC = listOf(1.0, 1.5, 2.2, 3.0)
        private val ALLOWED_FONT_SP = listOf(12f, 14f, 17f, 20f)
    }

    fun dispatch(rawCmd: String, args: Map<String, Any?>): CommandResult {
        val cmd = rawCmd.trim().lowercase()
        if (cmd.isEmpty()) {
            return CommandResult(ok = false, bubbleText = "", ackMessage = "empty_command")
        }

        val res = when (cmd) {
            "pause" -> {
                host.setPaused(true)
                CommandResult(true, "치타 일시정지")
            }
            "resume" -> {
                host.setPaused(false)
                CommandResult(true, "치타 재개")
            }
            "center" -> {
                host.resetCenter()
                CommandResult(true, "치타 화면 중앙 이동")
            }
            "tts_mode" -> handleTtsMode(args)
            "tts_rate" -> handleTtsRate(args)
            "barge_in" -> handleBargeIn(args)
            "silence_sec" -> handleSilenceSec(args)
            "mic_source" -> handleMicSource(args)
            "font_size" -> handleFontSize(args)
            "volume" -> handleVolume(args)
            "open_app" -> handleOpenApp(args)
            "speak" -> handleSpeak(args)
            "notify" -> handleNotify(args)
            "check_update" -> {
                host.triggerUpdateCheck()
                CommandResult(true, "업데이트 확인 중")
            }
            "driving_mode" -> handleDrivingMode(args)
            else -> {
                if (screenExtension != null && screenExtension.canHandle(cmd)) {
                    screenExtension.execute(cmd, args)
                } else {
                    CommandResult(ok = false, bubbleText = "", ackMessage = "unsupported_command: $cmd")
                }
            }
        }

        if (res.ok) {
            host.refreshUi()
        }
        return res
    }

    private fun handleTtsMode(args: Map<String, Any?>): CommandResult {
        val mode = args["mode"]?.toString()?.trim()?.lowercase().orEmpty()
        if (mode !in ChitaPrefs.TTS_MODES) {
            return CommandResult(false, "", ackMessage = "invalid_tts_mode: $mode")
        }
        host.setTtsMode(mode)
        val label = when (mode) {
            ChitaPrefs.TTS_MODE_OFF -> "끄기"
            ChitaPrefs.TTS_MODE_ALWAYS -> "항상 켜기"
            else -> "블루투스만"
        }
        return CommandResult(true, "TTS 모드: $label")
    }

    private fun handleTtsRate(args: Map<String, Any?>): CommandResult {
        val rawRate = asDouble(args["rate"]) ?: return CommandResult(false, "", ackMessage = "invalid_rate")
        val snapped = ChitaPrefs.TTS_RATE_OPTIONS.minByOrNull { abs(it - rawRate) } ?: ChitaPrefs.DEFAULT_TTS_RATE
        host.setTtsRate(snapped)
        val label = if (snapped == 1.0f) "1.0x" else "${snapped}x"
        return CommandResult(true, "TTS 속도 $label")
    }

    private fun handleBargeIn(args: Map<String, Any?>): CommandResult {
        val enabled = asBoolean(args["enabled"] ?: args["state"])
            ?: return CommandResult(false, "", ackMessage = "invalid_barge_in")
        host.setBargeInEnabled(enabled)
        return CommandResult(true, if (enabled) "끼어들기 켜짐" else "끼어들기 꺼짐")
    }

    private fun handleSilenceSec(args: Map<String, Any?>): CommandResult {
        val rawSec = asDouble(args["sec"]) ?: return CommandResult(false, "", ackMessage = "invalid_silence_sec")
        val snapped = ALLOWED_SILENCE_SEC.minByOrNull { abs(it - rawSec) } ?: 2.2
        host.setSilenceCutMs((snapped * 1000).toInt())
        return CommandResult(true, String.format("침묵 대기 %.1f초", snapped))
    }

    private fun handleMicSource(args: Map<String, Any?>): CommandResult {
        val src = args["source"]?.toString()?.trim()?.lowercase().orEmpty()
        val mapped = when (src) {
            "headset", ChitaPrefs.MIC_MODE_HEADSET_FIRST -> ChitaPrefs.MIC_MODE_HEADSET_FIRST
            "phone", ChitaPrefs.MIC_MODE_PHONE_ONLY -> ChitaPrefs.MIC_MODE_PHONE_ONLY
            else -> return CommandResult(false, "", ackMessage = "invalid_mic_source: $src")
        }
        host.setMicInputMode(mapped)
        val label = if (mapped == ChitaPrefs.MIC_MODE_HEADSET_FIRST) "헤드셋 우선" else "폰 내장 마이크"
        return CommandResult(true, "마이크: $label")
    }

    private fun handleFontSize(args: Map<String, Any?>): CommandResult {
        val rawSp = asDouble(args["sp"]) ?: return CommandResult(false, "", ackMessage = "invalid_font_size")
        val snapped = ALLOWED_FONT_SP.minByOrNull { abs(it - rawSp) } ?: 14f
        host.setFontSizeSp(snapped)
        return CommandResult(true, "말풍선 ${snapped.toInt()}sp")
    }

    private fun handleVolume(args: Map<String, Any?>): CommandResult {
        val rawPct = asDouble(args["percent"])?.toInt()
            ?: return CommandResult(false, "", ackMessage = "invalid_volume")
        val pct = rawPct.coerceIn(0, 100)
        host.setVolumePercent(pct)
        return CommandResult(true, "볼륨 $pct%")
    }

    private fun handleOpenApp(args: Map<String, Any?>): CommandResult {
        val pkg = args["package"]?.toString()?.trim().orEmpty()
        if (!VALID_PACKAGE_REGEX.matches(pkg)) {
            return CommandResult(false, "", ackMessage = "invalid_package: $pkg")
        }
        val launched = host.openPackage(pkg)
        return if (launched) {
            CommandResult(true, "앱 실행: $pkg")
        } else {
            CommandResult(false, "앱을 찾을 수 없음: $pkg", ackMessage = "package_not_found: $pkg")
        }
    }

    private fun handleSpeak(args: Map<String, Any?>): CommandResult {
        val text = args["text"]?.toString()?.trim().orEmpty()
        if (text.isEmpty()) {
            return CommandResult(false, "", ackMessage = "empty_speak_text")
        }
        host.speakNow(text)
        return CommandResult(true, text, speakText = text)
    }

    private fun handleNotify(args: Map<String, Any?>): CommandResult {
        val title = args["title"]?.toString()?.trim().orEmpty()
        val text = args["text"]?.toString()?.trim().orEmpty()
        val msg = when {
            title.isNotEmpty() && text.isNotEmpty() -> "[$title] $text"
            text.isNotEmpty() -> text
            title.isNotEmpty() -> title
            else -> return CommandResult(false, "", ackMessage = "empty_notify")
        }
        return CommandResult(true, msg)
    }

    private fun handleDrivingMode(args: Map<String, Any?>): CommandResult {
        val enabled = asBoolean(args["enabled"] ?: args["state"])
            ?: return CommandResult(false, "", ackMessage = "invalid_driving_mode")
        if (enabled) {
            host.setBargeInEnabled(false)
            host.setTtsMode(ChitaPrefs.TTS_MODE_BT_ONLY)
            host.setSilenceCutMs(3000)
            return CommandResult(true, "주행 모드 켜짐 (BT TTS · 끼어들기 OFF · 3.0초)")
        } else {
            host.setBargeInEnabled(true)
            host.setSilenceCutMs(2200)
            return CommandResult(true, "주행 모드 꺼짐 (끼어들기 ON · 2.2초)")
        }
    }

    private fun asDouble(v: Any?): Double? = when (v) {
        is Number -> v.toDouble()
        is String -> v.trim().toDoubleOrNull()
        else -> null
    }

    private fun asBoolean(v: Any?): Boolean? = when (v) {
        is Boolean -> v
        is String -> when (v.trim().lowercase()) {
            "true", "on", "1", "yes" -> true
            "false", "off", "0", "no" -> false
            else -> null
        }
        is Number -> v.toInt() != 0
        else -> null
    }
}
