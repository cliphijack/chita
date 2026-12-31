package com.cliphijack.chita

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class CommandDispatcherTest {

    private class FakeHost : CommandHost {
        var curPaused: Boolean? = null
        var centerCalls = 0
        var curTtsMode: String? = null
        var curTtsRate: Float? = null
        var curBargeIn: Boolean? = null
        var curSilenceMs: Int? = null
        var curMicMode: String? = null
        var curFontSp: Float? = null
        var curVolumePct: Int? = null
        var lastOpenedPkg: String? = null
        var lastSpoken: String? = null
        var updateCheckCalls = 0
        var refreshCalls = 0

        override fun setPaused(paused: Boolean) { curPaused = paused }
        override fun resetCenter() { centerCalls++ }
        override fun setTtsMode(mode: String) { curTtsMode = mode }
        override fun setTtsRate(rate: Float) { curTtsRate = rate }
        override fun setBargeInEnabled(enabled: Boolean) { curBargeIn = enabled }
        override fun setSilenceCutMs(ms: Int) { curSilenceMs = ms }
        override fun setMicInputMode(mode: String) { curMicMode = mode }
        override fun setFontSizeSp(sp: Float) { curFontSp = sp }
        override fun setVolumePercent(percent: Int) { curVolumePct = percent }
        override fun openPackage(packageName: String): Boolean {
            lastOpenedPkg = packageName
            return packageName == "com.nhn.android.nmap"
        }
        override fun speakNow(text: String) { lastSpoken = text }
        override fun triggerUpdateCheck() { updateCheckCalls++ }
        override fun refreshUi() { refreshCalls++ }
    }

    @Test
    fun allowlistCommandsDispatchCleanly() {
        val host = FakeHost()
        val dispatcher = CommandDispatcher(host)

        assertTrue(dispatcher.dispatch("pause", emptyMap()).ok)
        assertEquals(true, host.curPaused)
        assertTrue(dispatcher.dispatch("resume", emptyMap()).ok)
        assertEquals(false, host.curPaused)

        assertTrue(dispatcher.dispatch("center", emptyMap()).ok)
        assertEquals(1, host.centerCalls)

        assertTrue(dispatcher.dispatch("tts_mode", mapOf("mode" to "bt_only")).ok)
        assertEquals(ChitaPrefs.TTS_MODE_BT_ONLY, host.curTtsMode)

        assertTrue(dispatcher.dispatch("tts_rate", mapOf("rate" to 1.5)).ok)
        assertEquals(1.5f, host.curTtsRate ?: 0f, 0.001f)

        assertTrue(dispatcher.dispatch("barge_in", mapOf("enabled" to false)).ok)
        assertEquals(false, host.curBargeIn)

        assertTrue(dispatcher.dispatch("silence_sec", mapOf("sec" to 3.0)).ok)
        assertEquals(3000, host.curSilenceMs)

        assertTrue(dispatcher.dispatch("mic_source", mapOf("source" to "phone")).ok)
        assertEquals(ChitaPrefs.MIC_MODE_PHONE_ONLY, host.curMicMode)

        assertTrue(dispatcher.dispatch("font_size", mapOf("sp" to 17)).ok)
        assertEquals(17f, host.curFontSp ?: 0f, 0.001f)

        assertTrue(dispatcher.dispatch("volume", mapOf("percent" to 120)).ok)
        assertEquals(100, host.curVolumePct)

        assertTrue(dispatcher.dispatch("open_app", mapOf("package" to "com.nhn.android.nmap")).ok)
        assertEquals("com.nhn.android.nmap", host.lastOpenedPkg)

        val spk = dispatcher.dispatch("speak", mapOf("text" to "도착 5분 전입니다"))
        assertTrue(spk.ok)
        assertEquals("도착 5분 전입니다", host.lastSpoken)

        val ntf = dispatcher.dispatch("notify", mapOf("title" to "산타", "text" to "배달 완료"))
        assertEquals("[산타] 배달 완료", ntf.bubbleText)

        assertTrue(dispatcher.dispatch("check_update", emptyMap()).ok)
        assertEquals(1, host.updateCheckCalls)

        assertTrue(dispatcher.dispatch("driving_mode", mapOf("enabled" to true)).ok)
        assertEquals(false, host.curBargeIn)
        assertEquals(ChitaPrefs.TTS_MODE_BT_ONLY, host.curTtsMode)
        assertEquals(3000, host.curSilenceMs)

        assertTrue(dispatcher.dispatch("driving_mode", mapOf("enabled" to false)).ok)
        assertEquals(true, host.curBargeIn)
        assertEquals(2200, host.curSilenceMs)
    }

    @Test
    fun rejectsDangerousOrUnknownCommandsAndInvalidPackages() {
        val host = FakeHost()
        val dispatcher = CommandDispatcher(host)

        val shellAttempt = dispatcher.dispatch("exec_shell", mapOf("cmd" to "rm -rf /"))
        assertFalse(shellAttempt.ok)
        assertTrue(shellAttempt.ackMessage.startsWith("unsupported_command"))

        val badPkg = dispatcher.dispatch("open_app", mapOf("package" to "com.bad/../../sh"))
        assertFalse(badPkg.ok)
        assertEquals(0, host.refreshCalls)
    }
}
