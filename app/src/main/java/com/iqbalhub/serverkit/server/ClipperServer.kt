package com.iqbalhub.serverkit.server

import android.content.Context
import com.chaquo.python.PyObject
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import com.iqbalhub.serverkit.service.ServerService
import fi.iki.elonen.NanoHTTPD
import fi.iki.elonen.NanoHTTPD.Response.Status
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayInputStream
import java.io.File
import java.io.IOException
import java.util.Base64

/**
 * Single built-in YT Clipper HTTP server.
 * Runs the bundled Flask app (clipper.server) in-process via Chaquopy and binds only to 127.0.0.1.
 */
object ClipperServer {
    private const val APP_KEY = "yt_clipper"
    private const val MODULE_NAME = "clipper.server"
    private const val PREFERRED_PORT = 8765
    private const val MAX_BODY_BYTES = 20L * 1024 * 1024

    private val lock = Any()
    @Volatile private var httpServer: ClipperHttpServer? = null
    @Volatile private var boundPort: Int = 0

    val port: Int get() = boundPort
    val url: String get() = "http://127.0.0.1:$boundPort/"
    val isRunning: Boolean get() = httpServer != null && boundPort > 0

    /** Notified whenever the server starts or stops (including from the notification). */
    @Volatile var onStateChanged: ((running: Boolean, port: Int) -> Unit)? = null

    fun ensureStarted(context: Context): Int = synchronized(lock) {
        httpServer?.let { return boundPort }
        val appContext = context.applicationContext

        if (!Python.isStarted()) {
            Python.start(AndroidPlatform(appContext))
        }

        val dataDir = File(appContext.filesDir, "yt_clipper_data").apply { mkdirs() }
        val wsgi = Python.getInstance().getModule("serverkit_wsgi")
        wsgi.callAttr("load_builtin", APP_KEY, MODULE_NAME, dataDir.absolutePath)

        val candidates = listOf(PREFERRED_PORT, 0)
        var lastErr: Throwable? = null
        for (candidate in candidates) {
            val server = ClipperHttpServer(candidate, wsgi)
            try {
                server.start(NanoHTTPD.SOCKET_READ_TIMEOUT, false)
                httpServer = server
                boundPort = server.listeningPort
                ServerService.onStopAll = { stop(appContext) }
                ServerService.update(appContext, "Running locally on port $boundPort")
                onStateChanged?.invoke(true, boundPort)
                return boundPort
            } catch (e: IOException) {
                lastErr = e
                runCatching { server.stop() }
            }
        }
        throw IllegalStateException("Could not start local YT Clipper server: ${lastErr?.message}")
    }

    fun stop(context: Context) = synchronized(lock) {
        runCatching {
            if (Python.isStarted()) Python.getInstance().getModule("clipper.server").callAttr("shutdown")
        }
        runCatching { httpServer?.stop() }
        httpServer = null
        boundPort = 0
        runCatching {
            if (Python.isStarted()) {
                Python.getInstance().getModule("serverkit_wsgi").callAttr("unload", APP_KEY)
            }
        }
        ServerService.stop(context.applicationContext)
        onStateChanged?.invoke(false, 0)
    }

    private class ClipperHttpServer(
        port: Int,
        private val wsgi: PyObject
    ) : NanoHTTPD("127.0.0.1", port) {

        override fun serve(session: IHTTPSession): Response {
            return try {
                val method = session.method.name
                val path = session.uri ?: "/"
                val query = session.queryParameterString ?: ""
                val headersMap = LinkedHashMap<String, String>()
                for ((k, v) in session.headers) {
                    headersMap[k] = v
                }

                val bodyBytes = readBody(session, headersMap)
                val b64 = if (bodyBytes.isEmpty()) "" else Base64.getEncoder().encodeToString(bodyBytes)
                val remote = session.remoteIpAddress ?: "127.0.0.1"

                val result = wsgi.callAttr(
                    "handle",
                    APP_KEY,
                    method,
                    path,
                    query,
                    JSONObject(headersMap as Map<*, *>).toString(),
                    b64,
                    "127.0.0.1",
                    listeningPort,
                    remote
                ).asList()

                val statusCode = result[0].toInt()
                val reason = result[1].toString()
                val respHeadersJson = JSONArray(result[2].toString())
                val respBytes = Base64.getDecoder().decode(result[3].toString())

                var contentType = "application/octet-stream"
                val extraHeaders = ArrayList<Pair<String, String>>()
                for (i in 0 until respHeadersJson.length()) {
                    val pair = respHeadersJson.getJSONArray(i)
                    val name = pair.getString(0)
                    val value = pair.getString(1)
                    if (name.equals("Content-Type", ignoreCase = true)) {
                        contentType = value
                    } else if (!name.equals("Content-Length", ignoreCase = true) &&
                        !name.equals("Transfer-Encoding", ignoreCase = true)
                    ) {
                        extraHeaders.add(name to value)
                    }
                }

                val status = Status.lookup(statusCode) ?: object : Response.IStatus {
                    override fun getRequestStatus(): Int = statusCode
                    override fun getDescription(): String = "$statusCode $reason"
                }

                val response = if (method == "HEAD") {
                    newFixedLengthResponse(status, contentType, ByteArrayInputStream(ByteArray(0)), 0)
                } else {
                    newFixedLengthResponse(status, contentType, ByteArrayInputStream(respBytes), respBytes.size.toLong())
                }
                for ((name, value) in extraHeaders) {
                    response.addHeader(name, value)
                }
                response
            } catch (t: Throwable) {
                val msg = "500 YT Clipper error\n\n${t.message ?: t::class.java.simpleName}"
                newFixedLengthResponse(Status.INTERNAL_ERROR, "text/plain; charset=utf-8", msg)
            }
        }

        private fun readBody(session: IHTTPSession, headers: Map<String, String>): ByteArray {
            val method = session.method
            if (method != Method.POST && method != Method.PUT && method != Method.PATCH && method != Method.DELETE) {
                return ByteArray(0)
            }
            val length = headers["content-length"]?.toLongOrNull() ?: 0L
            if (length <= 0L) return ByteArray(0)
            if (length > MAX_BODY_BYTES) {
                throw IllegalArgumentException("Request body too large (${length / 1048576} MB).")
            }
            val buf = ByteArray(length.toInt())
            var offset = 0
            val input = session.inputStream
            while (offset < buf.size) {
                val read = input.read(buf, offset, buf.size - offset)
                if (read <= 0) break
                offset += read
            }
            return if (offset == buf.size) buf else buf.copyOf(offset)
        }
    }
}
