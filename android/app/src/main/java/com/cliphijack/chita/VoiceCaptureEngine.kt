package com.cliphijack.chita

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.pm.PackageManager
import android.media.AudioDeviceCallback
import android.media.AudioDeviceInfo
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.AudioRouting
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.NoiseSuppressor
import android.os.Build
import android.os.Handler
import android.os.Looper
import androidx.core.content.ContextCompat
import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.ArrayDeque
import kotlin.math.abs
import kotlin.math.max
import kotlin.math.sqrt

data class VadOnsetPolicy(
    val startThresh: Double,
    val peakThresh: Double,
    val requiredFrames: Int,
    val allowFastJump: Boolean,
    val speakerEchoGuard: Boolean,
    val bargeInAllowed: Boolean = true,
)

object VadBargeInPolicy {
    /**
     * TTS 재생 중에는 작은 소음/기침으로 오작동하지 않도록 시작 임계값을 1.7x 상향하고 4프레임(200ms) 연속 발화를 요구한다.
     * bargeInEnabled == false (주행 모드 등)일 때는 TTS 재생 중 끼어들기를 비활성화한다.
     */
    fun compute(
        noiseFloor: Double,
        ttsActive: Boolean,
        headsetConnected: Boolean,
        bargeInEnabled: Boolean = true,
    ): VadOnsetPolicy {
        val baseStart = max(0.0055, noiseFloor * 3.0)
        if (!ttsActive) {
            return VadOnsetPolicy(
                startThresh = baseStart,
                peakThresh = 0.014,
                requiredFrames = 3,
                allowFastJump = true,
                speakerEchoGuard = false,
                bargeInAllowed = true,
            )
        }
        if (!bargeInEnabled) {
            return VadOnsetPolicy(
                startThresh = 1.0,
                peakThresh = 1.0,
                requiredFrames = 999,
                allowFastJump = false,
                speakerEchoGuard = true,
                bargeInAllowed = false,
            )
        }
        if (!headsetConnected) {
            return VadOnsetPolicy(
                startThresh = max(0.025, noiseFloor * 6.0),
                peakThresh = 0.045,
                requiredFrames = 4,
                allowFastJump = false,
                speakerEchoGuard = true,
                bargeInAllowed = true,
            )
        }
        return VadOnsetPolicy(
            startThresh = baseStart * 1.7,
            peakThresh = 0.024,
            requiredFrames = 4,
            allowFastJump = false,
            speakerEchoGuard = false,
            bargeInAllowed = true,
        )
    }
}

data class VadEndState(
    val speechCount: Int = 0,
    val silenceCount: Int = 0,
    val resumeSpeechStreak: Int = 0,
    val noiseFloor: Double = 0.0022,
)

object VadEndPolicy {
    const val REQUIRED_RESUME_FRAMES = 2

    fun holdRmsThreshold(noiseFloor: Double): Double = max(0.0045, noiseFloor * 2.1)

    fun holdPeakThreshold(noiseFloor: Double): Double = max(0.030, noiseFloor * 5.5)

    fun isSpeechActiveFrame(rms: Double, peak: Double, noiseFloor: Double): Boolean {
        return rms >= holdRmsThreshold(noiseFloor) || peak >= holdPeakThreshold(noiseFloor)
    }

    /**
     * 침묵 구간 중 단발 숨소리/옷깃 팝(1프레임)으로는 silenceCount를 리셋하지 않고,
     * 연속 2프레임(100ms) 이상 실제 발화가 이어질 때만 침묵 카운터를 초기화한다.
     */
    fun step(state: VadEndState, rms: Double, peak: Double): VadEndState {
        val active = isSpeechActiveFrame(rms, peak, state.noiseFloor)
        if (active) {
            if (state.silenceCount == 0) {
                return state.copy(
                    speechCount = state.speechCount + 1,
                    silenceCount = 0,
                    resumeSpeechStreak = 0,
                )
            }
            val nextStreak = state.resumeSpeechStreak + 1
            if (nextStreak >= REQUIRED_RESUME_FRAMES) {
                return state.copy(
                    speechCount = state.speechCount + 1,
                    silenceCount = 0,
                    resumeSpeechStreak = 0,
                )
            }
            return state.copy(
                speechCount = state.speechCount + 1,
                silenceCount = state.silenceCount + 1,
                resumeSpeechStreak = nextStreak,
            )
        }

        val nextSilence = state.silenceCount + 1
        val nextNoise = if (nextSilence >= 4) {
            (0.97 * state.noiseFloor + 0.03 * rms).coerceIn(0.0008, 0.025)
        } else {
            state.noiseFloor
        }
        return state.copy(
            silenceCount = nextSilence,
            resumeSpeechStreak = 0,
            noiseFloor = nextNoise,
        )
    }
}

private data class RoutingSetupResult(
    val useCommunicationSource: Boolean,
    val preferredInputDevice: AudioDeviceInfo?,
    val fallbackReason: String,
    val usedLegacySco: Boolean,
)

/**
 * 16kHz mono PCM16 AudioRecord + 헤드셋 마이크 라우팅(BT SCO/BLE·유선·USB) + 보수적 히스테리시스 VAD 캡처 엔진.
 */
class VoiceCaptureEngine(
    private val context: Context,
    private val onStateChanged: (String) -> Unit,
    private val onUtteranceCaptured: (wavBytes: ByteArray, spkActive: Boolean) -> Unit,
    private val onError: (String) -> Unit,
    private val isTtsSpeaking: () -> Boolean = { false },
    private val isHeadsetConnected: () -> Boolean = { false },
    private val onBargeIn: () -> Unit = {},
    private val onMicStatusChanged: (String) -> Unit = {},
    private val onSilenceAutoAdjusted: (Int) -> Unit = {},
) {
    companion object {
        const val SAMPLE_RATE = 16000
        const val FRAME_MS = 50
        const val FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS / 1000 // 800 samples = 50ms
        const val PRE_ROLL_FRAMES = 24       // 1.2s
        const val TAIL_FRAMES = 9            // 0.45s
        const val MAX_UTTERANCE_FRAMES = 500 // 25s
        const val MIN_SPEECH_FRAMES = 12     // 0.6s
    }

    @Volatile
    private var running = false
    @Volatile
    var paused: Boolean = false
        private set
    @Volatile
    private var routeDirty = false
    @Volatile
    private var activeMicMode: String = ChitaPrefs.getMicInputMode(context)

    private var workerThread: Thread? = null
    private val audioManager = context.getSystemService(Context.AUDIO_SERVICE) as AudioManager
    private val mainHandler = Handler(Looper.getMainLooper())
    private val adaptiveTracker = AdaptiveSilenceTracker(
        initialSilenceMs = ChitaPrefs.getSilenceCutMs(context),
        initialQuickCount = ChitaPrefs.getQuickContinuationCount(context),
        initialCleanCount = ChitaPrefs.getCleanStreakCount(context),
    )

    fun resetAdaptiveSilence(newSilenceMs: Int? = null) {
        synchronized(adaptiveTracker) {
            adaptiveTracker.resetCounters(newSilenceMs)
        }
    }

    fun syncExternalSilenceSetting() {
        val prefMs = ChitaPrefs.getSilenceCutMs(context)
        synchronized(adaptiveTracker) {
            if (prefMs != adaptiveTracker.silenceCutMs) {
                adaptiveTracker.resetCounters(prefMs)
            }
        }
    }

    private val deviceCallback = object : AudioDeviceCallback() {
        override fun onAudioDevicesAdded(addedDevices: Array<out AudioDeviceInfo>?) {
            if (running && !paused && addedDevices?.any { HeadsetMicRouter.isHeadsetInputOrCommType(it.type) } == true) {
                routeDirty = true
            }
        }

        override fun onAudioDevicesRemoved(removedDevices: Array<out AudioDeviceInfo>?) {
            if (running && !paused && removedDevices?.any { HeadsetMicRouter.isHeadsetInputOrCommType(it.type) } == true) {
                routeDirty = true
            }
        }
    }

    fun setPaused(value: Boolean) {
        if (paused != value) {
            paused = value
            routeDirty = true
        }
        onStateChanged(if (value) "paused" else "idle")
    }

    fun requestRerouteIfModeChanged() {
        val desired = ChitaPrefs.getMicInputMode(context)
        if (desired != activeMicMode) {
            activeMicMode = desired
            routeDirty = true
        }
    }

    fun start() {
        if (running) return
        running = true
        activeMicMode = ChitaPrefs.getMicInputMode(context)
        try {
            audioManager.registerAudioDeviceCallback(deviceCallback, mainHandler)
        } catch (_: Throwable) {
        }
        workerThread = Thread(::captureLoop, "ChitaAudioVadThread").apply {
            priority = Thread.NORM_PRIORITY + 1
            start()
        }
    }

    fun stop() {
        running = false
        routeDirty = true
        try {
            audioManager.unregisterAudioDeviceCallback(deviceCallback)
        } catch (_: Throwable) {
        }
        workerThread?.interrupt()
        workerThread = null
        releaseAudioRouting(usedLegacySco = true)
    }

    private fun hasBluetoothConnectPermission(): Boolean {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            ContextCompat.checkSelfPermission(
                context,
                Manifest.permission.BLUETOOTH_CONNECT,
            ) == PackageManager.PERMISSION_GRANTED
        } else {
            true
        }
    }

    private fun setupAudioRouting(micMode: String): RoutingSetupResult {
        if (micMode == ChitaPrefs.MIC_MODE_PHONE_ONLY) {
            releaseAudioRouting(usedLegacySco = false)
            return RoutingSetupResult(
                useCommunicationSource = false,
                preferredInputDevice = null,
                fallbackReason = "설정: 폰 내장 마이크",
                usedLegacySco = false,
            )
        }

        val hasBtPerm = hasBluetoothConnectPermission()
        val inputDevices = try {
            audioManager.getDevices(AudioManager.GET_DEVICES_INPUTS).toList()
        } catch (_: Throwable) {
            emptyList()
        }

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            val commDevices = try {
                audioManager.availableCommunicationDevices
            } catch (_: Throwable) {
                emptyList()
            }
            val candidates = commDevices.map {
                MicDeviceCandidate(it.id, it.type, it.productName?.toString().orEmpty())
            }
            val best = HeadsetMicRouter.selectBestHeadset(candidates, hasBtPerm)
            if (best == null) {
                val btBlocked = !hasBtPerm && candidates.any { HeadsetMicRouter.isBluetoothInputOrCommType(it.type) }
                val reason = if (btBlocked) "BLUETOOTH_CONNECT 권한 필요" else "BT/헤드셋 통신 장치 없음"
                releaseAudioRouting(usedLegacySco = false)
                return RoutingSetupResult(false, null, reason, false)
            }

            val commDev = commDevices.firstOrNull { it.id == best.id }
            if (commDev != null) {
                try {
                    audioManager.mode = AudioManager.MODE_IN_COMMUNICATION
                    val ok = audioManager.setCommunicationDevice(commDev)
                    if (ok) {
                        try {
                            Thread.sleep(150L)
                        } catch (_: InterruptedException) {
                        }
                        val preferredIn = inputDevices.firstOrNull { it.type == best.type }
                            ?: inputDevices.firstOrNull { HeadsetMicRouter.isHeadsetInputOrCommType(it.type) }
                        return RoutingSetupResult(true, preferredIn, "", false)
                    }
                    releaseAudioRouting(usedLegacySco = false)
                    return RoutingSetupResult(false, null, "setCommunicationDevice 실패", false)
                } catch (_: Throwable) {
                    releaseAudioRouting(usedLegacySco = false)
                    return RoutingSetupResult(false, null, "통신 장치 설정 예외", false)
                }
            }
        } else {
            val inCandidates = inputDevices.map {
                MicDeviceCandidate(it.id, it.type, it.productName?.toString().orEmpty())
            }
            val best = HeadsetMicRouter.selectBestHeadset(inCandidates, hasBtPerm)
            if (best != null) {
                val preferredIn = inputDevices.firstOrNull { it.id == best.id }
                if (best.type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO) {
                    return try {
                        audioManager.mode = AudioManager.MODE_IN_COMMUNICATION
                        @Suppress("DEPRECATION")
                        audioManager.startBluetoothSco()
                        @Suppress("DEPRECATION")
                        audioManager.isBluetoothScoOn = true
                        try {
                            Thread.sleep(200L)
                        } catch (_: InterruptedException) {
                        }
                        RoutingSetupResult(true, preferredIn, "", true)
                    } catch (_: Throwable) {
                        releaseAudioRouting(usedLegacySco = true)
                        RoutingSetupResult(false, null, "BT SCO 연결 실패", false)
                    }
                }
                return RoutingSetupResult(true, preferredIn, "", false)
            }
        }

        val reason = if (!hasBtPerm) "BLUETOOTH_CONNECT 권한 필요" else "헤드셋 미연결"
        releaseAudioRouting(usedLegacySco = false)
        return RoutingSetupResult(false, null, reason, false)
    }

    private fun releaseAudioRouting(usedLegacySco: Boolean) {
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                audioManager.clearCommunicationDevice()
            } else if (usedLegacySco) {
                @Suppress("DEPRECATION")
                audioManager.isBluetoothScoOn = false
                @Suppress("DEPRECATION")
                audioManager.stopBluetoothSco()
            }
            if (audioManager.mode != AudioManager.MODE_NORMAL) {
                audioManager.mode = AudioManager.MODE_NORMAL
            }
        } catch (_: Throwable) {
        }
    }

    private fun reportHonestMicRoute(record: AudioRecord, micMode: String, fallbackReason: String) {
        try {
            val routed = record.routedDevice
            val msg = HeadsetMicRouter.formatHonestMicStatus(
                routedType = routed?.type,
                routedName = routed?.productName?.toString(),
                micMode = micMode,
                fallbackReason = fallbackReason,
            )
            onMicStatusChanged(msg)
        } catch (_: Throwable) {
        }
    }

    @SuppressLint("MissingPermission")
    private fun captureLoop() {
        val minBuf = AudioRecord.getMinBufferSize(
            SAMPLE_RATE,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        )
        val bufSize = max(minBuf, FRAME_SAMPLES * 2 * 12)
        val frameBuf = ShortArray(FRAME_SAMPLES)

        while (running && !Thread.currentThread().isInterrupted) {
            if (paused) {
                releaseAudioRouting(usedLegacySco = true)
                onMicStatusChanged("🔇 일시정지 — 마이크 라우팅 해제됨")
                onStateChanged("paused")
                routeDirty = false
                try {
                    Thread.sleep(120L)
                } catch (_: InterruptedException) {
                    break
                }
                continue
            }

            routeDirty = false
            val micMode = ChitaPrefs.getMicInputMode(context)
            activeMicMode = micMode
            val routing = setupAudioRouting(micMode)
            val audioSource = if (routing.useCommunicationSource) {
                MediaRecorder.AudioSource.VOICE_COMMUNICATION
            } else {
                MediaRecorder.AudioSource.VOICE_RECOGNITION
            }

            val record = try {
                AudioRecord(
                    audioSource,
                    SAMPLE_RATE,
                    AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT,
                    bufSize,
                )
            } catch (e: Exception) {
                releaseAudioRouting(routing.usedLegacySco)
                onError("마이크 초기화 실패: ${e.message}")
                running = false
                return
            }

            if (record.state != AudioRecord.STATE_INITIALIZED) {
                record.release()
                releaseAudioRouting(routing.usedLegacySco)
                onError("AudioRecord 초기화 실패")
                running = false
                return
            }

            if (routing.preferredInputDevice != null) {
                try {
                    record.preferredDevice = routing.preferredInputDevice
                } catch (_: Throwable) {
                }
            }

            var noiseSuppressor: NoiseSuppressor? = null
            var aec: AcousticEchoCanceler? = null
            var lastNsEnabled = ChitaPrefs.isNoiseSuppressorEnabled(context)
            if (NoiseSuppressor.isAvailable()) {
                try {
                    noiseSuppressor = NoiseSuppressor.create(record.audioSessionId)?.apply {
                        enabled = lastNsEnabled
                    }
                } catch (_: Throwable) {
                    noiseSuppressor = null
                }
            }
            if (routing.useCommunicationSource && AcousticEchoCanceler.isAvailable()) {
                try {
                    aec = AcousticEchoCanceler.create(record.audioSessionId)?.apply {
                        enabled = true
                    }
                } catch (_: Throwable) {
                    aec = null
                }
            }

            val routingListener = AudioRouting.OnRoutingChangedListener { router ->
                if (router is AudioRecord) {
                    reportHonestMicRoute(router, micMode, routing.fallbackReason)
                }
            }
            try {
                record.addOnRoutingChangedListener(routingListener, mainHandler)
            } catch (_: Throwable) {
            }

            val preRoll = ArrayDeque<ShortArray>(PRE_ROLL_FRAMES + 1)
            val speechFrames = mutableListOf<ShortArray>()
            var inSpeech = false
            var utteranceStartMs = 0L
            var endState = VadEndState()
            var onsetStreak = 0
            var noiseFloor = 0.0022
            var utteranceSpkActive = false

            try {
                record.startRecording()
                onStateChanged("idle")
                reportHonestMicRoute(record, micMode, routing.fallbackReason)

                while (running && !paused && !routeDirty && !Thread.currentThread().isInterrupted) {
                    var offset = 0
                    while (offset < FRAME_SAMPLES && running && !paused && !routeDirty) {
                        val read = record.read(frameBuf, offset, FRAME_SAMPLES - offset)
                        if (read <= 0) {
                            if (read < 0) Thread.sleep(20)
                            break
                        }
                        offset += read
                    }
                    if (offset < FRAME_SAMPLES) continue

                    val wantNs = ChitaPrefs.isNoiseSuppressorEnabled(context)
                    if (noiseSuppressor != null && wantNs != lastNsEnabled) {
                        try {
                            noiseSuppressor.enabled = wantNs
                            lastNsEnabled = wantNs
                        } catch (_: Throwable) {
                        }
                    }

                    val frameCopy = frameBuf.copyOf()
                    val (rms, peak) = computeStats(frameCopy)
                    val musicActive = audioManager.isMusicActive
                    val blockMedia = ChitaPrefs.isBlockDuringMedia(context)

                    if (musicActive && blockMedia && !inSpeech) {
                        onsetStreak = 0
                        pushPreRoll(preRoll, frameCopy)
                        continue
                    }

                    val ttsActive = isTtsSpeaking()
                    val bargeInEnabled = ChitaPrefs.isBargeInEnabled(context)
                    val policy = VadBargeInPolicy.compute(noiseFloor, ttsActive, isHeadsetConnected(), bargeInEnabled)
                    val silenceCutFrames = (ChitaPrefs.getSilenceCutMs(context) / FRAME_MS).coerceIn(15, 80)

                    if (!inSpeech) {
                        if (policy.bargeInAllowed && rms >= policy.startThresh && peak >= policy.peakThresh) {
                            onsetStreak += if (policy.allowFastJump && rms >= policy.startThresh * 1.4) 2 else 1
                            if (onsetStreak >= policy.requiredFrames) {
                                if (ttsActive) {
                                    onBargeIn()
                                }
                                inSpeech = true
                                utteranceStartMs = System.currentTimeMillis()
                                endState = VadEndState(speechCount = 1, silenceCount = 0, resumeSpeechStreak = 0, noiseFloor = noiseFloor)
                                onsetStreak = 0
                                utteranceSpkActive = musicActive
                                speechFrames.clear()
                                speechFrames.addAll(preRoll)
                                speechFrames.add(frameCopy)
                                onStateChanged("listen")
                            } else {
                                pushPreRoll(preRoll, frameCopy)
                            }
                        } else {
                            onsetStreak = 0
                            if (!policy.speakerEchoGuard) {
                                noiseFloor = (0.95 * noiseFloor + 0.05 * rms).coerceIn(0.0008, 0.025)
                            }
                            pushPreRoll(preRoll, frameCopy)
                        }
                    } else {
                        speechFrames.add(frameCopy)
                        if (musicActive) utteranceSpkActive = true

                        endState = VadEndPolicy.step(endState, rms, peak)
                        noiseFloor = endState.noiseFloor

                        val reachedCut = endState.silenceCount >= silenceCutFrames
                        val reachedMax = speechFrames.size >= MAX_UTTERANCE_FRAMES
                        if (reachedCut || reachedMax) {
                            val validSpeech = endState.speechCount >= MIN_SPEECH_FRAMES
                            val captured = if (validSpeech) {
                                val excessSilence = max(0, endState.silenceCount - TAIL_FRAMES)
                                val keepEnd = max(1, speechFrames.size - excessSilence)
                                encodeWavPcm16(speechFrames.subList(0, keepEnd))
                            } else {
                                null
                            }
                            val spkFlag = utteranceSpkActive
                            inSpeech = false
                            speechFrames.clear()
                            endState = VadEndState(noiseFloor = noiseFloor)
                            preRoll.clear()

                            if (captured != null) {
                                val adj = synchronized(adaptiveTracker) {
                                    adaptiveTracker.onUtteranceFinished(
                                        utteranceStartMs,
                                        System.currentTimeMillis(),
                                        ChitaPrefs.isAutoCalibrateEnabled(context),
                                    )
                                }
                                ChitaPrefs.saveAdaptiveState(
                                    context,
                                    adj.newSilenceMs,
                                    adj.quickContinuationCount,
                                    adj.cleanStreakCount,
                                )
                                if (adj.changed) {
                                    onSilenceAutoAdjusted(adj.newSilenceMs)
                                }
                                onUtteranceCaptured(captured, spkFlag)
                            } else {
                                onStateChanged(if (paused) "paused" else "idle")
                            }
                        }
                    }
                }
            } catch (_: InterruptedException) {
                break
            } catch (e: Exception) {
                onError("녹음 루프 오류: ${e.message}")
                break
            } finally {
                try {
                    record.removeOnRoutingChangedListener(routingListener)
                } catch (_: Throwable) {
                }
                try {
                    aec?.release()
                } catch (_: Throwable) {
                }
                try {
                    noiseSuppressor?.release()
                } catch (_: Throwable) {
                }
                try {
                    if (record.recordingState == AudioRecord.RECORDSTATE_RECORDING) {
                        record.stop()
                    }
                } catch (_: Throwable) {
                }
                record.release()
                releaseAudioRouting(routing.usedLegacySco)
            }
        }
    }

    private fun pushPreRoll(preRoll: ArrayDeque<ShortArray>, frame: ShortArray) {
        if (preRoll.size >= PRE_ROLL_FRAMES) {
            preRoll.removeFirst()
        }
        preRoll.addLast(frame)
    }

    private fun computeStats(samples: ShortArray): Pair<Double, Double> {
        var sumSq = 0.0
        var maxAbs = 0.0
        for (s in samples) {
            val f = s / 32768.0
            sumSq += f * f
            val a = abs(f)
            if (a > maxAbs) maxAbs = a
        }
        return sqrt(sumSq / samples.size) to maxAbs
    }

    private fun encodeWavPcm16(frames: List<ShortArray>): ByteArray {
        val totalSamples = frames.sumOf { it.size }
        val dataBytes = totalSamples * 2
        val out = ByteArrayOutputStream(44 + dataBytes)
        val header = ByteBuffer.allocate(44).order(ByteOrder.LITTLE_ENDIAN)
        header.put("RIFF".toByteArray(Charsets.US_ASCII))
        header.putInt(36 + dataBytes)
        header.put("WAVE".toByteArray(Charsets.US_ASCII))
        header.put("fmt ".toByteArray(Charsets.US_ASCII))
        header.putInt(16)
        header.putShort(1)
        header.putShort(1)
        header.putInt(SAMPLE_RATE)
        header.putInt(SAMPLE_RATE * 2)
        header.putShort(2)
        header.putShort(16)
        header.put("data".toByteArray(Charsets.US_ASCII))
        header.putInt(dataBytes)
        out.write(header.array())

        val sampleBuf = ByteBuffer.allocate(FRAME_SAMPLES * 2).order(ByteOrder.LITTLE_ENDIAN)
        for (frame in frames) {
            sampleBuf.clear()
            for (s in frame) {
                sampleBuf.putShort(s)
            }
            out.write(sampleBuf.array(), 0, frame.size * 2)
        }
        return out.toByteArray()
    }
}
