package com.cliphijack.chita

import android.media.AudioDeviceInfo
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class HeadsetMicRouterTest {

    @Test
    fun prioritizesBleThenBtScoThenUsbThenWiredAndRespectsBtPermission() {
        val ble = MicDeviceCandidate(1, HeadsetMicRouter.TYPE_BLE_HEADSET_COMPAT, "Galaxy Buds3 Pro")
        val sco = MicDeviceCandidate(2, AudioDeviceInfo.TYPE_BLUETOOTH_SCO, "BT Handsfree")
        val usb = MicDeviceCandidate(3, AudioDeviceInfo.TYPE_USB_HEADSET, "USB-C Mic")
        val wired = MicDeviceCandidate(4, AudioDeviceInfo.TYPE_WIRED_HEADSET, "Wired Headset")
        val speaker = MicDeviceCandidate(5, AudioDeviceInfo.TYPE_BUILTIN_SPEAKER, "Speaker")

        assertEquals(ble, HeadsetMicRouter.selectBestHeadset(listOf(speaker, wired, usb, sco, ble), true))
        assertEquals(sco, HeadsetMicRouter.selectBestHeadset(listOf(speaker, wired, usb, sco), true))
        assertEquals(usb, HeadsetMicRouter.selectBestHeadset(listOf(speaker, wired, usb), true))
        assertEquals(wired, HeadsetMicRouter.selectBestHeadset(listOf(speaker, wired), true))

        // BLUETOOTH_CONNECT 미허용 시 BT 장치는 건너뛰고 USB/유선 또는 null 반환
        assertEquals(usb, HeadsetMicRouter.selectBestHeadset(listOf(ble, sco, usb, wired), false))
        assertNull(HeadsetMicRouter.selectBestHeadset(listOf(ble, sco, speaker), false))
    }

    @Test
    fun honestMicStatusReportsBluetoothOrFallbackReasonAccurately() {
        assertEquals(
            "🎙️ 블루투스: Buds Pro",
            HeadsetMicRouter.formatHonestMicStatus(
                AudioDeviceInfo.TYPE_BLUETOOTH_SCO,
                "Buds Pro",
                ChitaPrefs.MIC_MODE_HEADSET_FIRST,
                "",
            ),
        )
        assertEquals(
            "🎙️ 헤드셋: USB-C Audio",
            HeadsetMicRouter.formatHonestMicStatus(
                AudioDeviceInfo.TYPE_USB_HEADSET,
                "USB-C Audio",
                ChitaPrefs.MIC_MODE_HEADSET_FIRST,
                "",
            ),
        )
        val fallback = HeadsetMicRouter.formatHonestMicStatus(
            AudioDeviceInfo.TYPE_BUILTIN_MIC,
            "Built-in Mic",
            ChitaPrefs.MIC_MODE_HEADSET_FIRST,
            "BLUETOOTH_CONNECT 권한 필요",
        )
        assertTrue(fallback.contains("폰 내장 마이크"))
        assertTrue(fallback.contains("BLUETOOTH_CONNECT"))
    }
}
