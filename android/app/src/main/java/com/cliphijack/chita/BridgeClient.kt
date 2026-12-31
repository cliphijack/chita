package com.cliphijack.chita

import android.content.Context
import org.json.JSONObject
import java.io.BufferedReader
import java.io.File
import java.io.FileOutputStream
import java.io.InputStreamReader
import java.net.HttpURLConnection
import java.net.URI
import java.net.URL

data class HealthResult(
    val ok: Boolean,
    val message: String,
    val myaiReady: Boolean = false,
    val keySet: Boolean = false,
)

data class VersionInfo(
    val ok: Boolean,
    val versionCode: Int,
    val versionName: String,
    val apkUrl: String,
    val sizeBytes: Long,
    val notes: String,
    val error: String = "",
)

data class VoiceUploadResult(
    val ok: Boolean,
    val action: String,
    val tag: String,
    val text: String,
    val replyHint: String,
    val state: String,
    val error: String = "",
)

data class BridgeEvent(
    val id: Long,
    val tsEpochMs: Long,
    val type: String,
    val state: String,
    val text: String,
    val tag: String,
    val ttlMs: Long,
    val cmd: String = "",
    val args: Map<String, Any?> = emptyMap(),
)

data class EventsPollResult(
    val ok: Boolean,
    val lastId: Long,
    val state: String,
    val events: List<BridgeEvent>,
)

object BridgeClient {

    /**
     * Tailscale(100.64.0.0/10) 또는 로컬호스트(127.0.0.1/localhost) URL만 허용한다.
     */
    fun isAllowedBridgeUrl(rawUrl: String): Boolean {
        return try {
            val uri = URI(rawUrl.trim())
            val scheme = uri.scheme?.lowercase() ?: return false
            if (scheme != "http" && scheme != "https") return false
            val host = uri.host?.lowercase() ?: return false
            if (host == "localhost" || host == "127.0.0.1" || host == "::1") return true
            val parts = host.split(".")
            if (parts.size == 4 && parts.all { it.toIntOrNull() in 0..255 }) {
                val a = parts[0].toInt()
                val b = parts[1].toInt()
                if (a == 100 && b in 64..127) return true
                if (a == 127) return true
            }
            false
        } catch (_: Exception) {
            false
        }
    }

    fun testHealth(baseUrl: String): HealthResult {
        val clean = baseUrl.trim().trimEnd('/')
        if (!isAllowedBridgeUrl(clean)) {
            return HealthResult(false, "Tailscale(100.64.0.0/10) 또는 localhost 주소만 허용됩니다.")
        }
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL("$clean/health").openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                connectTimeout = 3000
                readTimeout = 4000
            }
            val code = conn.responseCode
            val body = readStream(conn, code in 200..299)
            if (code != 200) {
                return HealthResult(false, "HTTP $code 응답")
            }
            val json = JSONObject(body)
            val ok = json.optBoolean("ok", false)
            val myai = json.optBoolean("myai", false)
            val keyStatus = json.optString("elevenlabs_key", "MISSING")
            val chatId = json.optString("orca_chat_id", "")
            val msg = buildString {
                append("연결 성공! ")
                append("Scribe=${if (keyStatus == "SET") "준비" else "키없음"} · ")
                append("3090=${if (myai) "준비" else "대기"}")
                if (chatId.isNotEmpty()) append(" · 산타 연결됨")
            }
            HealthResult(ok, msg, myaiReady = myai, keySet = (keyStatus == "SET"))
        } catch (e: Exception) {
            HealthResult(false, "연결 실패: ${e.message ?: e.javaClass.simpleName}")
        } finally {
            conn?.disconnect()
        }
    }

    fun checkVersion(baseUrl: String): VersionInfo {
        val clean = baseUrl.trim().trimEnd('/')
        if (!isAllowedBridgeUrl(clean)) {
            return VersionInfo(false, 0, "", "", 0L, "", "허용되지 않은 주소")
        }
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL("$clean/version.json").openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                connectTimeout = 3000
                readTimeout = 4000
            }
            val code = conn.responseCode
            val body = readStream(conn, code in 200..299)
            if (code != 200) {
                return VersionInfo(false, 0, "", "", 0L, "", "HTTP $code")
            }
            val json = JSONObject(body)
            VersionInfo(
                ok = json.optBoolean("ok", false),
                versionCode = json.optInt("versionCode", 0),
                versionName = json.optString("versionName", ""),
                apkUrl = json.optString("apkUrl", "/chita.apk"),
                sizeBytes = json.optLong("sizeBytes", 0L),
                notes = json.optString("notes", ""),
            )
        } catch (e: Exception) {
            VersionInfo(false, 0, "", "", 0L, "", e.message ?: "network_error")
        } finally {
            conn?.disconnect()
        }
    }

    fun downloadUpdateApk(
        context: Context,
        baseUrl: String,
        versionInfo: VersionInfo,
        onProgress: (Int) -> Unit = {},
    ): File {
        val clean = baseUrl.trim().trimEnd('/')
        require(isAllowedBridgeUrl(clean)) { "허용되지 않은 브릿지 주소" }
        val targetUrl = when {
            versionInfo.apkUrl.startsWith("/") -> "$clean${versionInfo.apkUrl}"
            isAllowedBridgeUrl(versionInfo.apkUrl) -> versionInfo.apkUrl
            else -> "$clean/chita.apk"
        }
        val updatesDir = File(context.cacheDir, "updates").apply { mkdirs() }
        val outFile = File(updatesDir, "chita-update.apk")
        if (outFile.exists()) outFile.delete()

        var conn: HttpURLConnection? = null
        try {
            conn = (URL(targetUrl).openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                connectTimeout = 5000
                readTimeout = 30000
            }
            val code = conn.responseCode
            if (code != 200) {
                throw IllegalStateException("APK 다운로드 HTTP $code")
            }
            val expectedLen = if (versionInfo.sizeBytes > 0L) versionInfo.sizeBytes else conn.contentLengthLong
            var totalRead = 0L
            val buf = ByteArray(16 * 1024)
            conn.inputStream.use { input ->
                FileOutputStream(outFile).use { fos ->
                    while (true) {
                        val n = input.read(buf)
                        if (n <= 0) break
                        fos.write(buf, 0, n)
                        totalRead += n
                        if (expectedLen > 0L) {
                            onProgress(((totalRead * 100L) / expectedLen).toInt().coerceIn(0, 100))
                        }
                    }
                    fos.flush()
                }
            }
            if (versionInfo.sizeBytes > 0L && outFile.length() != versionInfo.sizeBytes) {
                outFile.delete()
                throw IllegalStateException("APK 크기 불일치(${outFile.length()} != ${versionInfo.sizeBytes})")
            }
            if (outFile.length() < 1024) {
                outFile.delete()
                throw IllegalStateException("APK 파일이 손상되었습니다.")
            }
            return outFile
        } finally {
            conn?.disconnect()
        }
    }

    fun uploadVoice(baseUrl: String, wavBytes: ByteArray, spkActive: Boolean): VoiceUploadResult {
        val clean = baseUrl.trim().trimEnd('/')
        if (!isAllowedBridgeUrl(clean)) {
            return VoiceUploadResult(false, "LOG_ONLY", "[일반]", "", "", "idle", "허용되지 않은 주소")
        }
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL("$clean/voice").openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                doOutput = true
                connectTimeout = 4000
                readTimeout = 18000
                setRequestProperty("Content-Type", "audio/wav")
                setRequestProperty("X-Spk-Active", if (spkActive) "true" else "false")
                setFixedLengthStreamingMode(wavBytes.size)
            }
            conn.outputStream.use { it.write(wavBytes) }
            val code = conn.responseCode
            val body = readStream(conn, code in 200..299)
            val json = JSONObject(body)
            if (code != 200) {
                return VoiceUploadResult(
                    ok = false,
                    action = "LOG_ONLY",
                    tag = "[일반]",
                    text = "",
                    replyHint = "",
                    state = json.optString("state", "idle"),
                    error = json.optString("error", "HTTP $code"),
                )
            }
            VoiceUploadResult(
                ok = json.optBoolean("ok", true),
                action = json.optString("action", "LOG_ONLY"),
                tag = json.optString("tag", "[일반]"),
                text = json.optString("text", ""),
                replyHint = json.optString("reply_hint", ""),
                state = json.optString("state", "idle"),
            )
        } catch (e: Exception) {
            VoiceUploadResult(
                ok = false,
                action = "LOG_ONLY",
                tag = "[일반]",
                text = "",
                replyHint = "",
                state = "idle",
                error = e.message ?: "network_error",
            )
        } finally {
            conn?.disconnect()
        }
    }

    fun pollEvents(baseUrl: String, sinceId: Long, waitSec: Double = 1.0): EventsPollResult {
        val clean = baseUrl.trim().trimEnd('/')
        if (!isAllowedBridgeUrl(clean)) {
            return EventsPollResult(false, sinceId, "idle", emptyList())
        }
        val clampedWait = waitSec.coerceIn(0.2, 5.0)
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL("$clean/events?since=$sinceId&wait=$clampedWait").openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                connectTimeout = 3000
                readTimeout = ((clampedWait + 3.0) * 1000).toInt()
            }
            if (conn.responseCode != 200) {
                return EventsPollResult(false, sinceId, "idle", emptyList())
            }
            val body = readStream(conn, true)
            val json = JSONObject(body)
            val lastId = json.optLong("last_id", sinceId)
            val state = json.optString("state", "idle")
            val arr = json.optJSONArray("events")
            val list = mutableListOf<BridgeEvent>()
            if (arr != null) {
                for (i in 0 until arr.length()) {
                    val o = arr.getJSONObject(i)
                    val argsObj = o.optJSONObject("args")
                    val argsMap = mutableMapOf<String, Any?>()
                    if (argsObj != null) {
                        val keys = argsObj.keys()
                        while (keys.hasNext()) {
                            val k = keys.next()
                            argsMap[k] = argsObj.opt(k)
                        }
                    }
                    list.add(
                        BridgeEvent(
                            id = o.optLong("id", 0L),
                            tsEpochMs = o.optLong("ts_epoch_ms", 0L),
                            type = o.optString("type", ""),
                            state = o.optString("state", "idle"),
                            text = o.optString("text", ""),
                            tag = o.optString("tag", ""),
                            ttlMs = o.optLong("ttl_ms", 7000L),
                            cmd = o.optString("cmd", ""),
                            args = argsMap,
                        )
                    )
                }
            }
            EventsPollResult(true, lastId, state, list)
        } catch (_: Exception) {
            EventsPollResult(false, sinceId, "idle", emptyList())
        } finally {
            conn?.disconnect()
        }
    }

    fun sendCommandAck(baseUrl: String, cmd: String, ok: Boolean, message: String) {
        val clean = baseUrl.trim().trimEnd('/')
        if (!isAllowedBridgeUrl(clean)) return
        var conn: HttpURLConnection? = null
        try {
            val payload = JSONObject().apply {
                put("type", "cmd_ack")
                put("cmd", cmd)
                put("ok", ok)
                put("message", message)
            }.toString().toByteArray(Charsets.UTF_8)
            conn = (URL("$clean/feedback").openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                doOutput = true
                connectTimeout = 2000
                readTimeout = 2500
                setRequestProperty("Content-Type", "application/json; charset=utf-8")
                setFixedLengthStreamingMode(payload.size)
            }
            conn.outputStream.use { it.write(payload) }
            conn.responseCode
        } catch (_: Exception) {
        } finally {
            conn?.disconnect()
        }
    }

    private fun readStream(conn: HttpURLConnection, ok: Boolean): String {
        val stream = if (ok) conn.inputStream else (conn.errorStream ?: conn.inputStream)
        return BufferedReader(InputStreamReader(stream, Charsets.UTF_8)).use { it.readText() }
    }
}
