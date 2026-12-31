package com.cliphijack.chita

import android.content.Context
import java.io.File
import java.io.PrintWriter
import java.io.StringWriter
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

object ChitaErrorLogger {
    private const val FILE_NAME = "last_error.txt"

    @Volatile
    private var uncaughtHookInstalled = false

    fun installUncaughtHandler(context: Context) {
        if (uncaughtHookInstalled) return
        uncaughtHookInstalled = true
        val appCtx = context.applicationContext
        val prev = Thread.getDefaultUncaughtExceptionHandler()
        Thread.setDefaultUncaughtExceptionHandler { thread, throwable ->
            recordError(appCtx, "Uncaught(${thread.name})", throwable)
            prev?.uncaughtException(thread, throwable)
        }
    }

    fun recordError(context: Context, where: String, throwable: Throwable) {
        try {
            val sw = StringWriter()
            throwable.printStackTrace(PrintWriter(sw))
            val ts = SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.US).format(Date())
            val text = "[$ts] $where: ${throwable.javaClass.simpleName}: ${throwable.message}\n$sw"
            val f = File(context.filesDir, FILE_NAME)
            f.writeText(text.take(4000), Charsets.UTF_8)
        } catch (_: Exception) {
        }
    }

    fun readLastError(context: Context): String {
        return try {
            val f = File(context.filesDir, FILE_NAME)
            if (f.isFile) f.readText(Charsets.UTF_8).trim() else ""
        } catch (_: Exception) {
            ""
        }
    }

    fun clearLastError(context: Context) {
        try {
            val f = File(context.filesDir, FILE_NAME)
            if (f.exists()) f.delete()
        } catch (_: Exception) {
        }
    }
}
