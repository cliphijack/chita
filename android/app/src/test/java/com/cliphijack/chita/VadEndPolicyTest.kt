package com.cliphijack.chita

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class VadEndPolicyTest {

    @Test
    fun breathOrClothPopPeak0015DoesNotResetSilenceCounter() {
        var st = VadEndState(speechCount = 20, silenceCount = 0, noiseFloor = 0.0022)
        // 조용한 1프레임 -> silenceCount = 1
        st = VadEndPolicy.step(st, rms = 0.0015, peak = 0.004)
        assertEquals(1, st.silenceCount)

        // 숨소리/옷깃 스침 (예전 버그였던 peak=0.015, 낮은 rms=0.002) -> 절대 리셋 안 됨!
        for (i in 1..10) {
            st = VadEndPolicy.step(st, rms = 0.0020, peak = 0.015)
            assertEquals(1 + i, st.silenceCount)
        }
        assertTrue(st.silenceCount >= 11)
    }

    @Test
    fun singleLoudPopDoesNotResetSilenceButTwoRealSpeechFramesDo() {
        var st = VadEndState(speechCount = 25, silenceCount = 10, noiseFloor = 0.0022)

        // 1프레임 단발 기침/팝 (rms 높고 peak 높아도 연속 1프레임이면 silenceCount 유지)
        st = VadEndPolicy.step(st, rms = 0.012, peak = 0.050)
        assertEquals(11, st.silenceCount)
        assertEquals(1, st.resumeSpeechStreak)

        // 바로 다시 조용해지면 팝 무시 완료
        st = VadEndPolicy.step(st, rms = 0.0015, peak = 0.004)
        assertEquals(12, st.silenceCount)
        assertEquals(0, st.resumeSpeechStreak)

        // 실제 발화 연속 2프레임(100ms) 입력 시 silenceCount=0 리셋
        st = VadEndPolicy.step(st, rms = 0.010, peak = 0.032)
        assertEquals(13, st.silenceCount)
        st = VadEndPolicy.step(st, rms = 0.011, peak = 0.035)
        assertEquals(0, st.silenceCount)
        assertEquals(0, st.resumeSpeechStreak)
    }

    @Test
    fun maxUtteranceCapIs25SecondsAndOneSecondSilenceOptionSupported() {
        assertEquals(500, VoiceCaptureEngine.MAX_UTTERANCE_FRAMES)
        assertTrue(1000 in ChitaPrefs.SILENCE_CUT_OPTIONS_MS)
        assertEquals(listOf(1000, 1500, 2200, 3000), ChitaPrefs.SILENCE_CUT_OPTIONS_MS)
        assertFalse(VadEndPolicy.isSpeechActiveFrame(rms = 0.002, peak = 0.015, noiseFloor = 0.0022))
    }
}
