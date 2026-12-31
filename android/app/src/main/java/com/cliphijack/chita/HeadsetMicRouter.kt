package com.cliphijack.chita

import android.media.AudioDeviceInfo

data class MicDeviceCandidate(
    val id: Int,
    val type: Int,
    val productName: String,
)

object HeadsetMicRouter {
    // AudioDeviceInfo.TYPE_BLE_HEADSET = 26 (API 31+)
    const val TYPE_BLE_HEADSET_COMPAT = 26

    /**
     * 헤드셋 통신 마이크 우선순위: BLE 헤드셋 -> BT SCO -> USB 헤드셋 -> 유선 헤드셋
     */
    val HEADSET_PRIORITY_ORDER = listOf(
        TYPE_BLE_HEADSET_COMPAT,
        AudioDeviceInfo.TYPE_BLUETOOTH_SCO,
        AudioDeviceInfo.TYPE_USB_HEADSET,
        AudioDeviceInfo.TYPE_WIRED_HEADSET,
    )

    fun isBluetoothInputOrCommType(deviceType: Int): Boolean {
        return deviceType == TYPE_BLE_HEADSET_COMPAT || deviceType == AudioDeviceInfo.TYPE_BLUETOOTH_SCO
    }

    fun isHeadsetInputOrCommType(deviceType: Int): Boolean {
        return deviceType in HEADSET_PRIORITY_ORDER
    }

    /**
     * 사용 가능한 장치 후보 중 우선순위가 가장 높은 헤드셋 장치를 선택한다.
     * BLUETOOTH_CONNECT 권한이 없으면 BT 장치는 건너뛰고 유선/USB 헤드셋만 고려한다.
     */
    fun selectBestHeadset(
        candidates: List<MicDeviceCandidate>,
        hasBluetoothConnectPerm: Boolean,
    ): MicDeviceCandidate? {
        for (preferredType in HEADSET_PRIORITY_ORDER) {
            if (isBluetoothInputOrCommType(preferredType) && !hasBluetoothConnectPerm) {
                continue
            }
            val found = candidates.firstOrNull { it.type == preferredType }
            if (found != null) return found
        }
        return null
    }

    /**
     * AudioRecord.routedDevice 결과를 바탕으로 현재 실제 입력 마이크 상태를 정직하게 문자열로 만든다.
     */
    fun formatHonestMicStatus(
        routedType: Int?,
        routedName: String?,
        micMode: String,
        fallbackReason: String,
    ): String {
        val cleanName = routedName?.trim().orEmpty().ifEmpty { "알 수 없는 장치" }
        if (routedType != null && isBluetoothInputOrCommType(routedType)) {
            return "🎙️ 블루투스: $cleanName"
        }
        if (routedType != null && isHeadsetInputOrCommType(routedType)) {
            return "🎙️ 헤드셋: $cleanName"
        }
        val reason = when {
            micMode == ChitaPrefs.MIC_MODE_PHONE_ONLY -> "설정: 폰 내장 마이크"
            fallbackReason.isNotBlank() -> fallbackReason
            routedType != null -> "OS 라우팅: $cleanName"
            else -> "기본 내장 마이크"
        }
        return "🎙️ 폰 내장 마이크 ($reason)"
    }
}
