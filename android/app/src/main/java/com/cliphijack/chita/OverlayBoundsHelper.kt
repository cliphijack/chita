package com.cliphijack.chita

import kotlin.math.max

data class SafeRect(
    val left: Int,
    val top: Int,
    val right: Int,
    val bottom: Int,
) {
    val width: Int get() = max(0, right - left)
    val height: Int get() = max(0, bottom - top)
    val centerX: Int get() = left + width / 2
    val centerY: Int get() = top + height / 2
}

object OverlayBoundsHelper {

    /**
     * 마스코트 좌상단 좌표를 현재 안전 디스플레이 영역(상태바·내비바 제외) 안으로 강제 clamp한다.
     */
    fun clampMascotPosition(
        x: Int,
        y: Int,
        mascotW: Int,
        mascotH: Int,
        safe: SafeRect,
    ): Pair<Int, Int> {
        val maxX = max(safe.left, safe.right - mascotW)
        val maxY = max(safe.top, safe.bottom - mascotH)
        val clampedX = x.coerceIn(safe.left, maxX)
        val clampedY = y.coerceIn(safe.top, maxY)
        return clampedX to clampedY
    }

    /**
     * 마스코트가 화면 왼쪽 절반에 있으면 오른쪽(안쪽)에, 오른쪽 절반에 있으면 왼쪽(안쪽)에 말풍선을 둔다.
     */
    fun shouldPlaceBubbleOnLeft(mascotX: Int, mascotW: Int, safe: SafeRect): Boolean {
        return (mascotX + mascotW / 2) >= safe.centerX
    }

    /**
     * 말풍선 가시성과 좌우 방향을 반영해 WindowManager.LayoutParams.x를 안전 영역 안에 맞춘다.
     */
    fun computeWindowX(
        mascotX: Int,
        mascotW: Int,
        bubbleOnLeft: Boolean,
        leftBubbleWidthWithMargin: Int,
        totalRootWidth: Int,
        safe: SafeRect,
    ): Int {
        val (clampedMascotX, _) = clampMascotPosition(mascotX, safe.top, mascotW, 0, safe)
        val rawWindowX = if (bubbleOnLeft && leftBubbleWidthWithMargin > 0) {
            clampedMascotX - leftBubbleWidthWithMargin
        } else {
            clampedMascotX
        }
        val maxWindowX = max(safe.left, safe.right - max(mascotW, totalRootWidth))
        return rawWindowX.coerceIn(safe.left, maxWindowX)
    }

    /**
     * 화면 중앙 좌표를 반환한다.
     */
    fun centerMascotPosition(mascotW: Int, mascotH: Int, safe: SafeRect): Pair<Int, Int> {
        val cx = safe.centerX - mascotW / 2
        val cy = safe.centerY - mascotH / 2
        return clampMascotPosition(cx, cy, mascotW, mascotH, safe)
    }
}
