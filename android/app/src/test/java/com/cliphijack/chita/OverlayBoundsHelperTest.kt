package com.cliphijack.chita

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class OverlayBoundsHelperTest {

    @Test
    fun clampExtremeNegativeAndPositiveDragCoordinates() {
        val safe = SafeRect(left = 0, top = 80, right = 1080, bottom = 2200)
        val mascotW = 350
        val mascotH = 340

        val (negX, negY) = OverlayBoundsHelper.clampMascotPosition(-9999, -5000, mascotW, mascotH, safe)
        assertEquals(0, negX)
        assertEquals(80, negY)

        val (overX, overY) = OverlayBoundsHelper.clampMascotPosition(99999, 88888, mascotW, mascotH, safe)
        assertEquals(1080 - mascotW, overX)
        assertEquals(2200 - mascotH, overY)
    }

    @Test
    fun clampAfterFold5UnfoldToCoverTransition() {
        val unfolded = SafeRect(left = 0, top = 72, right = 1812, bottom = 2100)
        val mascotW = 350
        val mascotH = 340

        // Unfolded 오른쪽 끝으로 드래그한 좌표
        val (unfoldedX, unfoldedY) = OverlayBoundsHelper.clampMascotPosition(1700, 1900, mascotW, mascotH, unfolded)
        assertEquals(1812 - mascotW, unfoldedX)
        assertEquals(2100 - mascotH, unfoldedY)

        // Fold 5 접힘(커버 화면 폭 904)으로 바뀌었을 때 즉시 안전 영역 안으로 clamp
        val cover = SafeRect(left = 0, top = 84, right = 904, bottom = 2200)
        val (coverX, coverY) = OverlayBoundsHelper.clampMascotPosition(unfoldedX, unfoldedY, mascotW, mascotH, cover)
        assertTrue(coverX in cover.left..(cover.right - mascotW))
        assertTrue(coverY in cover.top..(cover.bottom - mascotH))
        assertEquals(904 - mascotW, coverX)
    }

    @Test
    fun bubbleSideAndWindowAnchorStayInsideSafeBounds() {
        val safe = SafeRect(left = 0, top = 80, right = 1080, bottom = 2200)
        val mascotW = 350

        assertFalse(OverlayBoundsHelper.shouldPlaceBubbleOnLeft(100, mascotW, safe))
        assertTrue(OverlayBoundsHelper.shouldPlaceBubbleOnLeft(700, mascotW, safe))

        // 오른쪽에 치타가 있고 왼쪽 말풍선이 500px일 때 윈도우 X는 safe.left..safe.right-totalW 안에 유지
        val wx = OverlayBoundsHelper.computeWindowX(
            mascotX = 730,
            mascotW = mascotW,
            bubbleOnLeft = true,
            leftBubbleWidthWithMargin = 500,
            totalRootWidth = mascotW + 500,
            safe = safe,
        )
        assertEquals(230, wx)
        assertTrue(wx >= safe.left && wx + mascotW + 500 <= safe.right)

        // 말풍선 폭이 커서 음수가 되려 해도 safe.left 이상으로 고정
        val wxClamped = OverlayBoundsHelper.computeWindowX(
            mascotX = 400,
            mascotW = mascotW,
            bubbleOnLeft = true,
            leftBubbleWidthWithMargin = 600,
            totalRootWidth = mascotW + 600,
            safe = safe,
        )
        assertTrue(wxClamped >= safe.left)
    }
}
