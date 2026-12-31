package com.cliphijack.chita

import android.media.AudioDeviceInfo
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class TtsControllerTest {

    @Test
    fun bluetoothAndHeadsetDeviceDetection() {
        assertTrue(TtsUtils.isHeadsetDeviceType(AudioDeviceInfo.TYPE_BLUETOOTH_A2DP))
        assertTrue(TtsUtils.isHeadsetDeviceType(AudioDeviceInfo.TYPE_BLUETOOTH_SCO))
        assertTrue(TtsUtils.isHeadsetDeviceType(26)) // TYPE_BLE_HEADSET
        assertTrue(TtsUtils.isHeadsetDeviceType(AudioDeviceInfo.TYPE_WIRED_HEADSET))
        assertTrue(TtsUtils.isHeadsetDeviceType(AudioDeviceInfo.TYPE_USB_HEADSET))

        assertFalse(TtsUtils.isHeadsetDeviceType(AudioDeviceInfo.TYPE_BUILTIN_SPEAKER))
        assertFalse(TtsUtils.isHeadsetDeviceType(AudioDeviceInfo.TYPE_BUILTIN_EARPIECE))
    }

    @Test
    fun threeModeTtsPolicy() {
        assertFalse(TtsUtils.shouldSpeakTts(ChitaPrefs.TTS_MODE_OFF, true))
        assertFalse(TtsUtils.shouldSpeakTts(ChitaPrefs.TTS_MODE_OFF, false))

        assertTrue(TtsUtils.shouldSpeakTts(ChitaPrefs.TTS_MODE_BT_ONLY, true))
        assertFalse(TtsUtils.shouldSpeakTts(ChitaPrefs.TTS_MODE_BT_ONLY, false))

        assertTrue(TtsUtils.shouldSpeakTts(ChitaPrefs.TTS_MODE_ALWAYS, true))
        assertTrue(TtsUtils.shouldSpeakTts(ChitaPrefs.TTS_MODE_ALWAYS, false))
    }

    @Test
    fun sanitizeSpeechRemovesEmojiMarkdownUrlsAndPrefixes() {
        val raw = "산타: [업무] **오늘 일정 3건** 들어왔어요! 🎉 https://example.com/orders?id=1"
        val clean = TtsUtils.sanitizeForSpeech(raw)
        assertEquals("오늘 일정 3건 들어왔어요! 링크", clean)

        val ellipsized = TtsUtils.sanitizeForSpeech("산타: 긴 내용 요약입니다...")
        assertEquals("긴 내용 요약입니다", ellipsized)
    }

    @Test
    fun bargeInRelaxedThresholdDuringTtsPlayback() {
        val idlePolicy = VadBargeInPolicy.compute(noiseFloor = 0.002, ttsActive = false, headsetConnected = true)
        val btTtsPolicy = VadBargeInPolicy.compute(noiseFloor = 0.002, ttsActive = true, headsetConnected = true)
        val spkTtsPolicy = VadBargeInPolicy.compute(noiseFloor = 0.002, ttsActive = true, headsetConnected = false)

        assertTrue(btTtsPolicy.startThresh > idlePolicy.startThresh * 1.5)
        assertTrue(btTtsPolicy.peakThresh > idlePolicy.peakThresh)
        assertEquals(4, btTtsPolicy.requiredFrames)
        assertFalse(btTtsPolicy.allowFastJump)

        assertTrue(spkTtsPolicy.speakerEchoGuard)
        assertTrue(spkTtsPolicy.startThresh > btTtsPolicy.startThresh)
        assertEquals(4, spkTtsPolicy.requiredFrames)

        val disabledBargeIn = VadBargeInPolicy.compute(
            noiseFloor = 0.002,
            ttsActive = true,
            headsetConnected = true,
            bargeInEnabled = false,
        )
        assertFalse(disabledBargeIn.bargeInAllowed)
    }

    @Test
    fun ttsRateDefaultsAndOptionsAreValid() {
        assertEquals(1.25f, ChitaPrefs.DEFAULT_TTS_RATE, 0.001f)
        assertEquals(listOf(1.0f, 1.25f, 1.5f, 1.75f), ChitaPrefs.TTS_RATE_OPTIONS)
    }
}
