package com.cliphijack.chita

import kotlin.math.max
import kotlin.math.min

data class AdaptiveAdjustmentResult(
    val changed: Boolean,
    val newSilenceMs: Int,
    val deltaMs: Int,
    val quickContinuationCount: Int,
    val cleanStreakCount: Int,
)

/**
 * 실사용 중 문장 잘림(발화 종료 후 500~4000ms 이내 즉시 이어말하기)과 정상 연속 발화를
 * 패시브로 관찰해 침묵 대기 시간(silenceCutMs)을 자동 보정하는 순수 상태 머신.
 */
class AdaptiveSilenceTracker(
    initialSilenceMs: Int = DEFAULT_SILENCE_MS,
    initialQuickCount: Int = 0,
    initialCleanCount: Int = 0,
) {
    companion object {
        const val DEFAULT_SILENCE_MS = 2200
        const val MIN_SILENCE_MS = 1400
        const val MAX_SILENCE_MS = 3200
        const val STEP_UP_MS = 200
        const val STEP_DOWN_MS = 100
        const val QUICK_CONT_MIN_MS = 500L
        const val QUICK_CONT_MAX_MS = 4000L
        const val QUICK_CONT_TRIGGER_COUNT = 2
        const val CLEAN_STREAK_TRIGGER_COUNT = 12
        const val COOLDOWN_MS = 10_000L
    }

    var silenceCutMs: Int = initialSilenceMs.coerceIn(1000, MAX_SILENCE_MS)
        private set
    var quickContinuationCount: Int = initialQuickCount.coerceAtLeast(0)
        private set
    var cleanStreakCount: Int = initialCleanCount.coerceAtLeast(0)
        private set
    var lastUtteranceEndMs: Long = 0L
        private set
    var lastAdjustmentMs: Long = 0L
        private set

    fun onUtteranceFinished(
        utteranceStartMs: Long,
        utteranceEndMs: Long,
        autoEnabled: Boolean,
    ): AdaptiveAdjustmentResult {
        val gapMs = if (lastUtteranceEndMs > 0L) utteranceStartMs - lastUtteranceEndMs else -1L
        val isQuickContinuation = gapMs in QUICK_CONT_MIN_MS..QUICK_CONT_MAX_MS
        lastUtteranceEndMs = utteranceEndMs

        if (!autoEnabled) {
            return AdaptiveAdjustmentResult(
                changed = false,
                newSilenceMs = silenceCutMs,
                deltaMs = 0,
                quickContinuationCount = quickContinuationCount,
                cleanStreakCount = cleanStreakCount,
            )
        }

        val cooldownReady = lastAdjustmentMs == 0L || (utteranceEndMs - lastAdjustmentMs) >= COOLDOWN_MS

        if (isQuickContinuation) {
            quickContinuationCount += 1
            cleanStreakCount = 0
            if (quickContinuationCount >= QUICK_CONT_TRIGGER_COUNT && cooldownReady) {
                val nextMs = min(MAX_SILENCE_MS, silenceCutMs + STEP_UP_MS)
                quickContinuationCount = 0
                if (nextMs != silenceCutMs) {
                    val delta = nextMs - silenceCutMs
                    silenceCutMs = nextMs
                    lastAdjustmentMs = utteranceEndMs
                    return AdaptiveAdjustmentResult(
                        changed = true,
                        newSilenceMs = silenceCutMs,
                        deltaMs = delta,
                        quickContinuationCount = quickContinuationCount,
                        cleanStreakCount = cleanStreakCount,
                    )
                }
            }
        } else {
            cleanStreakCount += 1
            if (cleanStreakCount >= CLEAN_STREAK_TRIGGER_COUNT && cooldownReady) {
                val nextMs = max(MIN_SILENCE_MS, silenceCutMs - STEP_DOWN_MS)
                cleanStreakCount = 0
                if (nextMs != silenceCutMs) {
                    val delta = nextMs - silenceCutMs
                    silenceCutMs = nextMs
                    lastAdjustmentMs = utteranceEndMs
                    return AdaptiveAdjustmentResult(
                        changed = true,
                        newSilenceMs = silenceCutMs,
                        deltaMs = delta,
                        quickContinuationCount = quickContinuationCount,
                        cleanStreakCount = cleanStreakCount,
                    )
                }
            }
        }

        return AdaptiveAdjustmentResult(
            changed = false,
            newSilenceMs = silenceCutMs,
            deltaMs = 0,
            quickContinuationCount = quickContinuationCount,
            cleanStreakCount = cleanStreakCount,
        )
    }

    fun resetCounters(newSilenceMs: Int? = null) {
        if (newSilenceMs != null) {
            silenceCutMs = newSilenceMs.coerceIn(1000, MAX_SILENCE_MS)
        }
        quickContinuationCount = 0
        cleanStreakCount = 0
        lastUtteranceEndMs = 0L
        lastAdjustmentMs = 0L
    }
}
