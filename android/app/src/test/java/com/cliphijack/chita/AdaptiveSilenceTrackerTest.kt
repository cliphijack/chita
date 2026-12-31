package com.cliphijack.chita

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class AdaptiveSilenceTrackerTest {

    @Test
    fun twoQuickContinuationsIncreaseSilenceBy200msUpTo3200msCap() {
        val tracker = AdaptiveSilenceTracker(initialSilenceMs = 2200)

        // 첫 발화 종료 (t=10_000)
        val r0 = tracker.onUtteranceFinished(8_000L, 10_000L, autoEnabled = true)
        assertFalse(r0.changed)

        // 1회 빠른 이어말하기 (gap=1500ms in 500..4000ms) -> 아직 변경 없음, count=1
        val r1 = tracker.onUtteranceFinished(11_500L, 14_000L, autoEnabled = true)
        assertFalse(r1.changed)
        assertEquals(1, tracker.quickContinuationCount)

        // 2회 빠른 이어말하기 (gap=1200ms) -> +200ms 보정 (2400ms)
        val r2 = tracker.onUtteranceFinished(15_200L, 18_000L, autoEnabled = true)
        assertTrue(r2.changed)
        assertEquals(2400, r2.newSilenceMs)
        assertEquals(200, r2.deltaMs)
        assertEquals(0, tracker.quickContinuationCount)

        // 상한 3200ms 초과 불가
        val capTracker = AdaptiveSilenceTracker(initialSilenceMs = 3100)
        capTracker.onUtteranceFinished(1_000L, 3_000L, autoEnabled = true)
        capTracker.onUtteranceFinished(4_000L, 6_000L, autoEnabled = true)
        val rCap = capTracker.onUtteranceFinished(7_000L, 9_000L, autoEnabled = true)
        assertTrue(rCap.changed)
        assertEquals(3200, rCap.newSilenceMs)

        // 3200ms에서 추가 상승 없음
        capTracker.onUtteranceFinished(20_000L, 22_000L, autoEnabled = true)
        capTracker.onUtteranceFinished(23_000L, 25_000L, autoEnabled = true)
        val rOver = capTracker.onUtteranceFinished(26_000L, 28_000L, autoEnabled = true)
        assertFalse(rOver.changed)
        assertEquals(3200, capTracker.silenceCutMs)
    }

    @Test
    fun twelveCleanUtterancesRelaxSilenceBy100msDownTo1400msFloor() {
        val tracker = AdaptiveSilenceTracker(initialSilenceMs = 2200)
        var t = 1_000L
        for (i in 1..11) {
            val res = tracker.onUtteranceFinished(t, t + 2_000L, autoEnabled = true)
            assertFalse(res.changed)
            t += 12_000L // gap = 10s (> 4s, 정상 발화)
        }
        assertEquals(11, tracker.cleanStreakCount)

        val r12 = tracker.onUtteranceFinished(t, t + 2_000L, autoEnabled = true)
        assertTrue(r12.changed)
        assertEquals(2100, r12.newSilenceMs)
        assertEquals(-100, r12.deltaMs)
        assertEquals(0, tracker.cleanStreakCount)

        // 하한 1400ms 미만 완화 불가
        val floorTracker = AdaptiveSilenceTracker(initialSilenceMs = 1400)
        var tf = 1_000L
        for (i in 1..12) {
            val res = floorTracker.onUtteranceFinished(tf, tf + 2_000L, autoEnabled = true)
            assertFalse(res.changed)
            tf += 12_000L
        }
        assertEquals(1400, floorTracker.silenceCutMs)
    }

    @Test
    fun manualResetClearsCountersAndDisabledAutoDoesNotAdjust() {
        val tracker = AdaptiveSilenceTracker(initialSilenceMs = 2200)
        tracker.onUtteranceFinished(1_000L, 3_000L, autoEnabled = true)
        tracker.onUtteranceFinished(4_000L, 6_000L, autoEnabled = true)
        assertEquals(1, tracker.quickContinuationCount)

        // 수동 변경 시 누적 카운터 초기화
        tracker.resetCounters(1500)
        assertEquals(1500, tracker.silenceCutMs)
        assertEquals(0, tracker.quickContinuationCount)
        assertEquals(0, tracker.cleanStreakCount)

        // autoEnabled=false면 잘림이 연속돼도 변경 안 함
        tracker.onUtteranceFinished(10_000L, 12_000L, autoEnabled = false)
        tracker.onUtteranceFinished(13_000L, 15_000L, autoEnabled = false)
        val rOff = tracker.onUtteranceFinished(16_000L, 18_000L, autoEnabled = false)
        assertFalse(rOff.changed)
        assertEquals(1500, tracker.silenceCutMs)
    }
}
