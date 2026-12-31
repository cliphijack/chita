package com.cliphijack.chita

import android.content.Context

data class ThemePalette(
    val id: String,
    val label: String,
    val acc: String,
    val hi: String,
    val lo: String,
    val dark: String,
)

object ChitaPrefs {
    private const val PREFS_NAME = "chita_prefs"
    private const val KEY_BRIDGE_URL = "bridge_url"
    private const val KEY_BUBBLE_SP = "bubble_sp"
    private const val KEY_THEME_ID = "theme_id"
    private const val KEY_BLOCK_MEDIA = "block_during_media"
    private const val KEY_SILENCE_CUT_MS = "silence_cut_ms"
    private const val KEY_AUTO_CALIBRATE = "auto_silence_calibrate"
    private const val KEY_QUICK_CONT_COUNT = "adaptive_quick_cont_count"
    private const val KEY_CLEAN_STREAK_COUNT = "adaptive_clean_streak_count"
    private const val KEY_NOISE_SUPPRESSOR = "noise_suppressor_enabled"
    private const val KEY_TTS_MODE = "tts_mode"
    private const val KEY_TTS_RATE = "tts_rate"
    private const val KEY_BARGE_IN = "barge_in_enabled"
    private const val KEY_MIC_INPUT_MODE = "mic_input_mode"
    private const val KEY_OVERLAY_X = "overlay_x"
    private const val KEY_OVERLAY_Y = "overlay_y"

    val DEFAULT_BRIDGE_URL: String = BuildConfig.DEFAULT_BRIDGE_URL
    const val DEFAULT_SILENCE_CUT_MS = 2200

    const val TTS_MODE_OFF = "off"
    const val TTS_MODE_BT_ONLY = "bt_only"
    const val TTS_MODE_ALWAYS = "always"
    val TTS_MODES = listOf(TTS_MODE_OFF, TTS_MODE_BT_ONLY, TTS_MODE_ALWAYS)

    const val DEFAULT_TTS_RATE = 1.25f
    val TTS_RATE_OPTIONS = listOf(1.0f, 1.25f, 1.5f, 1.75f)

    const val MIC_MODE_HEADSET_FIRST = "headset_first"
    const val MIC_MODE_PHONE_ONLY = "phone_only"
    val MIC_INPUT_MODES = listOf(MIC_MODE_HEADSET_FIRST, MIC_MODE_PHONE_ONLY)

    val SILENCE_CUT_OPTIONS_MS = listOf(1000, 1500, 2200, 3000)

    val THEMES = listOf(
        ThemePalette("mint", "민트", "#6ee7b7", "#a7f3d0", "#2f9e73", "#1f6b4e"),
        ThemePalette("gold", "골드", "#fbbf24", "#fde68a", "#d97706", "#92400e"),
        ThemePalette("coral", "코랄", "#fb7185", "#fda4af", "#e11d48", "#9f1239"),
        ThemePalette("sky", "스카이", "#38bdf8", "#bae6fd", "#0284c7", "#075985"),
        ThemePalette("violet", "바이올렛", "#c084fc", "#e9d5ff", "#9333ea", "#6b21a8"),
    )

    val FONT_SIZES = listOf(12f, 14f, 17f, 20f)

    private fun prefs(ctx: Context) = ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    fun getBridgeUrl(ctx: Context): String =
        prefs(ctx).getString(KEY_BRIDGE_URL, DEFAULT_BRIDGE_URL)?.trim().orEmpty()
            .ifEmpty { DEFAULT_BRIDGE_URL }

    fun setBridgeUrl(ctx: Context, url: String) {
        prefs(ctx).edit().putString(KEY_BRIDGE_URL, url.trim().trimEnd('/')).apply()
    }

    fun getBubbleTextSizeSp(ctx: Context): Float =
        prefs(ctx).getFloat(KEY_BUBBLE_SP, 14f)

    fun setBubbleTextSizeSp(ctx: Context, sp: Float) {
        prefs(ctx).edit().putFloat(KEY_BUBBLE_SP, sp).apply()
    }

    fun getThemeId(ctx: Context): String =
        prefs(ctx).getString(KEY_THEME_ID, "mint") ?: "mint"

    fun setThemeId(ctx: Context, id: String) {
        prefs(ctx).edit().putString(KEY_THEME_ID, id).apply()
    }

    fun getTheme(ctx: Context): ThemePalette {
        val id = getThemeId(ctx)
        return THEMES.firstOrNull { it.id == id } ?: THEMES.first()
    }

    fun isBlockDuringMedia(ctx: Context): Boolean =
        prefs(ctx).getBoolean(KEY_BLOCK_MEDIA, true)

    fun setBlockDuringMedia(ctx: Context, enabled: Boolean) {
        prefs(ctx).edit().putBoolean(KEY_BLOCK_MEDIA, enabled).apply()
    }

    fun getSilenceCutMs(ctx: Context): Int =
        prefs(ctx).getInt(KEY_SILENCE_CUT_MS, DEFAULT_SILENCE_CUT_MS)
            .coerceIn(1000, AdaptiveSilenceTracker.MAX_SILENCE_MS)

    fun setSilenceCutMs(ctx: Context, ms: Int) {
        val valid = ms.coerceIn(1000, AdaptiveSilenceTracker.MAX_SILENCE_MS)
        prefs(ctx).edit().putInt(KEY_SILENCE_CUT_MS, valid).apply()
    }

    fun isAutoCalibrateEnabled(ctx: Context): Boolean =
        prefs(ctx).getBoolean(KEY_AUTO_CALIBRATE, true)

    fun setAutoCalibrateEnabled(ctx: Context, enabled: Boolean) {
        prefs(ctx).edit().putBoolean(KEY_AUTO_CALIBRATE, enabled).apply()
    }

    fun getQuickContinuationCount(ctx: Context): Int =
        prefs(ctx).getInt(KEY_QUICK_CONT_COUNT, 0).coerceAtLeast(0)

    fun getCleanStreakCount(ctx: Context): Int =
        prefs(ctx).getInt(KEY_CLEAN_STREAK_COUNT, 0).coerceAtLeast(0)

    fun saveAdaptiveState(ctx: Context, silenceMs: Int, quickCount: Int, cleanCount: Int) {
        prefs(ctx).edit()
            .putInt(KEY_SILENCE_CUT_MS, silenceMs.coerceIn(1000, AdaptiveSilenceTracker.MAX_SILENCE_MS))
            .putInt(KEY_QUICK_CONT_COUNT, quickCount.coerceAtLeast(0))
            .putInt(KEY_CLEAN_STREAK_COUNT, cleanCount.coerceAtLeast(0))
            .apply()
    }

    fun resetAdaptiveCounters(ctx: Context, newSilenceMs: Int? = null) {
        val ed = prefs(ctx).edit()
            .putInt(KEY_QUICK_CONT_COUNT, 0)
            .putInt(KEY_CLEAN_STREAK_COUNT, 0)
        if (newSilenceMs != null) {
            ed.putInt(KEY_SILENCE_CUT_MS, newSilenceMs.coerceIn(1000, AdaptiveSilenceTracker.MAX_SILENCE_MS))
        }
        ed.apply()
    }

    fun isNoiseSuppressorEnabled(ctx: Context): Boolean =
        prefs(ctx).getBoolean(KEY_NOISE_SUPPRESSOR, true)

    fun setNoiseSuppressorEnabled(ctx: Context, enabled: Boolean) {
        prefs(ctx).edit().putBoolean(KEY_NOISE_SUPPRESSOR, enabled).apply()
    }

    fun getTtsMode(ctx: Context): String {
        val m = prefs(ctx).getString(KEY_TTS_MODE, TTS_MODE_BT_ONLY) ?: TTS_MODE_BT_ONLY
        return if (m in TTS_MODES) m else TTS_MODE_BT_ONLY
    }

    fun setTtsMode(ctx: Context, mode: String) {
        val valid = if (mode in TTS_MODES) mode else TTS_MODE_BT_ONLY
        prefs(ctx).edit().putString(KEY_TTS_MODE, valid).apply()
    }

    fun getTtsRate(ctx: Context): Float {
        val r = prefs(ctx).getFloat(KEY_TTS_RATE, DEFAULT_TTS_RATE)
        return if (TTS_RATE_OPTIONS.any { kotlin.math.abs(it - r) < 0.01f }) r else DEFAULT_TTS_RATE
    }

    fun setTtsRate(ctx: Context, rate: Float) {
        val valid = TTS_RATE_OPTIONS.firstOrNull { kotlin.math.abs(it - rate) < 0.01f } ?: DEFAULT_TTS_RATE
        prefs(ctx).edit().putFloat(KEY_TTS_RATE, valid).apply()
    }

    fun getMicInputMode(ctx: Context): String {
        val m = prefs(ctx).getString(KEY_MIC_INPUT_MODE, MIC_MODE_HEADSET_FIRST) ?: MIC_MODE_HEADSET_FIRST
        return if (m in MIC_INPUT_MODES) m else MIC_MODE_HEADSET_FIRST
    }

    fun setMicInputMode(ctx: Context, mode: String) {
        val valid = if (mode in MIC_INPUT_MODES) mode else MIC_MODE_HEADSET_FIRST
        prefs(ctx).edit().putString(KEY_MIC_INPUT_MODE, valid).apply()
    }

    fun isBargeInEnabled(ctx: Context): Boolean =
        prefs(ctx).getBoolean(KEY_BARGE_IN, true)

    fun setBargeInEnabled(ctx: Context, enabled: Boolean) {
        prefs(ctx).edit().putBoolean(KEY_BARGE_IN, enabled).apply()
    }

    fun getOverlayPos(ctx: Context): Pair<Int, Int> {
        val p = prefs(ctx)
        return p.getInt(KEY_OVERLAY_X, 24) to p.getInt(KEY_OVERLAY_Y, 260)
    }

    fun setOverlayPos(ctx: Context, x: Int, y: Int) {
        prefs(ctx).edit().putInt(KEY_OVERLAY_X, x).putInt(KEY_OVERLAY_Y, y).apply()
    }
}
