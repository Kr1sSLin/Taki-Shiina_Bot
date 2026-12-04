package com.krisslin.androidaiassistant.feature.chat

import android.content.Context
import android.accessibilityservice.AccessibilityService
import android.graphics.Bitmap
import android.net.Uri
import android.util.Base64
import android.os.ParcelFileDescriptor
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.lifecycle.ViewModel
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.ViewModelStore
import androidx.lifecycle.ViewModelStoreOwner
import androidx.lifecycle.viewmodel.compose.LocalViewModelStoreOwner
import androidx.compose.runtime.CompositionLocalProvider
import androidx.room.Room
import androidx.test.core.app.ApplicationProvider
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import androidx.work.WorkManager
import com.google.gson.Gson
import com.google.gson.JsonArray
import com.google.gson.JsonObject
import com.google.gson.JsonParser
import com.krisslin.androidaiassistant.core.database.AppDatabase
import com.krisslin.androidaiassistant.core.database.repository.ChatRepository
import com.krisslin.androidaiassistant.core.database.repository.MessageStatus
import com.krisslin.androidaiassistant.core.database.repository.UserFactRepository
import com.krisslin.androidaiassistant.core.database.repository.BotNotificationRepository
import com.krisslin.androidaiassistant.core.database.repository.UserProgressRepository
import com.krisslin.androidaiassistant.core.network.BuildConfig
import com.krisslin.androidaiassistant.core.network.api.AuthApi
import com.krisslin.androidaiassistant.core.network.api.ChatApi
import com.krisslin.androidaiassistant.core.network.api.GamificationApi
import com.krisslin.androidaiassistant.core.network.api.ApiEnvelope
import com.krisslin.androidaiassistant.core.network.api.InteractionSendData
import com.krisslin.androidaiassistant.core.network.api.InteractionSendRequest
import com.krisslin.androidaiassistant.core.network.api.PointsOverviewData
import com.krisslin.androidaiassistant.core.network.api.MemoryPermissionSync
import com.krisslin.androidaiassistant.core.network.auth.AuthRepository
import com.krisslin.androidaiassistant.core.network.auth.TokenManager
import com.krisslin.androidaiassistant.core.network.ws.BotWebSocketClient
import com.krisslin.androidaiassistant.core.network.ws.WebSocketEvent
import com.krisslin.androidaiassistant.core.push.ReminderScheduler
import com.krisslin.androidaiassistant.core.ui.theme.AppTheme
import com.krisslin.androidaiassistant.core.ui.theme.ThemeMode
import com.krisslin.androidaiassistant.feature.interaction.InteractionMenuViewModel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.ResponseBody.Companion.toResponseBody
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import retrofit2.HttpException
import retrofit2.Response
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.IOException
import java.lang.reflect.Proxy
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CopyOnWriteArrayList

@RunWith(AndroidJUnit4::class)
class ChatTimelineSynchronizerTest {
    private val context = ApplicationProvider.getApplicationContext<Context>()
    private val databaseName = "p2-history-${UUID.randomUUID()}.db"
    private val session = "default_session"
    private lateinit var database: AppDatabase
    private lateinit var repository: ChatRepository
    private lateinit var tokens: TokenManager
    private lateinit var auth: AuthRepository
    private lateinit var api: ChatApi
    private var page: (String?) -> JsonObject = { error("未安排历史页") }
    private var image: () -> Response<okhttp3.ResponseBody> = { error("未安排图片") }
    private var status: (String) -> JsonObject = { error("未安排请求状态") }
    private val requested = mutableListOf<String?>()
    private val imageFiles = mutableListOf<File>()

    @Before
    fun setUp() {
        openDatabase()
        tokens = TokenManager(context)
        setOwner("owner-a")
        val authApi = Proxy.newProxyInstance(AuthApi::class.java.classLoader, arrayOf(AuthApi::class.java)) { _, _, _ ->
            error("历史同步不应外呼认证")
        } as AuthApi
        auth = AuthRepository(authApi, tokens)
        api = Proxy.newProxyInstance(ChatApi::class.java.classLoader, arrayOf(ChatApi::class.java)) { _, method, args ->
            when (method.name) {
                "history" -> (args[3] as String?).let { requested += it; page(it) }
                "historyImage" -> image()
                "requestStatus" -> status(args[0] as String)
                "memoryFacts" -> JsonObject().apply {
                    addProperty("code", 0)
                    add("data", JsonObject().apply {
                        add("items", JsonArray()); addProperty("nextCursor", 0); addProperty("hasMore", false)
                    })
                }
                else -> error("历史同步出现无关外呼：${method.name}")
            }
        } as ChatApi
    }

    @After
    fun tearDown() {
        tokens.clearTokens()
        database.close()
        context.deleteDatabase(databaseName)
        imageFiles.forEach { it.delete() }
    }

    private fun openDatabase() {
        database = Room.databaseBuilder(context, AppDatabase::class.java, databaseName).build()
        repository = ChatRepository(database.chatMessageDao(), database.chatAttachmentDao(), database)
    }

    private fun synchronizer() = ChatTimelineSynchronizer(api, repository,
        UserFactRepository(database, database.userFactDao()), auth, session,
        ChatImageAttachmentManager(context, repository, session, api))

    private fun createChatViewModel(
        gifts: GamificationApi,
        socket: BotWebSocketClient,
        progress: UserProgressRepository = UserProgressRepository(database.userProgressDao()),
        sessionAssembler: ChatSessionAssembler = ChatSessionAssembler()
    ): ChatViewModel {
        val facts = UserFactRepository(database, database.userFactDao())
        return ChatViewModel(
            storage = ChatStorageGateway(
                chatRepository = repository,
                userFactRepository = facts,
                botNotificationRepository = BotNotificationRepository(database.botNotificationDao()),
                userProgressRepository = progress
            ),
            transport = ChatTransportGateway(
                chatApi = api,
                gamificationApi = gifts,
                authRepository = auth,
                memoryPermissionSync = MemoryPermissionSync(api, facts, auth),
                botWebSocketClient = socket,
                gson = Gson()
            ),
            platform = ChatPlatformGateway(
                context = context,
                reminderScheduler = ReminderScheduler(WorkManager.getInstance(context))
            ),
            sessionAssembler = sessionAssembler
        )
    }

    private fun mountPreview(activity: HistoryPreviewActivity, gifts: GamificationApi, socket: BotWebSocketClient): ChatViewModel {
        val model = ViewModelProvider(activity, object : ViewModelProvider.Factory {
            @Suppress("UNCHECKED_CAST")
            override fun <T : ViewModel> create(modelClass: Class<T>): T = createChatViewModel(gifts, socket) as T
        })[ChatViewModel::class.java]
        ViewModelProvider(activity.auxiliaryModels, object : ViewModelProvider.Factory {
            @Suppress("UNCHECKED_CAST")
            override fun <T : ViewModel> create(modelClass: Class<T>): T = InteractionMenuViewModel(gifts) as T
        })[InteractionMenuViewModel::class.java]
        activity.setContent {
            CompositionLocalProvider(LocalViewModelStoreOwner provides activity.auxiliaryModels) {
                AppTheme(themeMode = ThemeMode.LIGHT, darkThemeDetected = false) { ChatRoute(viewModel = model) }
            }
        }
        return model
    }

    private fun showPreview() {
        val runner = InstrumentationRegistry.getInstrumentation()
        val component = "${context.packageName}/${HistoryPreviewActivity::class.java.name}"
        val result = ParcelFileDescriptor.AutoCloseInputStream(runner.uiAutomation.executeShellCommand(
            "am start -W --activity-reorder-to-front -n $component"
        )).bufferedReader().use { it.readText() }
        assertTrue("隔离测试界面启动失败：$result", "Status: ok" in result)
    }

    private suspend fun withPreview(block: suspend (HistoryPreviewActivity) -> Unit) {
        val runner = InstrumentationRegistry.getInstrumentation()
        val monitor = runner.addMonitor(HistoryPreviewActivity::class.java.name, null, false)
        val activity = try {
            showPreview()
            runner.waitForMonitorWithTimeout(monitor, 10_000) as? HistoryPreviewActivity
                ?: error("隔离测试 Activity 未创建")
        } finally {
            runner.removeMonitor(monitor)
        }
        try {
            block(activity)
        } finally {
            runner.runOnMainSync { activity.finish() }
            runner.waitForIdleSync()
        }
    }

    private suspend fun awaitState(description: String, predicate: suspend () -> Boolean) {
        try {
            withTimeout(15_000) { while (!predicate()) delay(40) }
        } catch (error: kotlinx.coroutines.TimeoutCancellationException) {
            throw AssertionError(description, error)
        }
    }

    private fun previewShows(text: String): Boolean {
        fun contains(node: android.view.accessibility.AccessibilityNodeInfo?): Boolean {
            if (node == null) return false
            if (node.isVisibleToUser && node.text?.contains(text) == true) return true
            return (0 until node.childCount).any { contains(node.getChild(it)) }
        }
        val root = InstrumentationRegistry.getInstrumentation().uiAutomation.rootInActiveWindow
        return root?.packageName?.toString() == context.packageName && contains(root)
    }

    private fun scope(owner: String = "owner-a") = "${BuildConfig.API_BASE_URL.trimEnd('/')}|$owner"

    private fun setOwner(owner: String) {
        val payload = Base64.encodeToString("""{"sub":"$owner"}""".toByteArray(), Base64.URL_SAFE or Base64.NO_WRAP or Base64.NO_PADDING)
        tokens.saveTokens("synthetic.$payload.synthetic", "synthetic-refresh")
    }

    private fun item(id: String, content: String = id, source: String = "sql", timestamp: Long = 7L) = JsonObject().apply {
        addProperty("messageId", id); addProperty("role", "user"); addProperty("userId", "owner-a")
        addProperty("content", content); addProperty("timestamp", timestamp); addProperty("historySource", source)
    }

    private fun response(items: List<JsonObject> = emptyList(), next: String = "done", more: Boolean = false,
                         versioned: Boolean = true, blocked: Boolean = false) = JsonObject().apply {
        addProperty("code", 0)
        add("data", JsonObject().apply {
            add("items", JsonArray().apply { items.forEach { add(it) } })
            if (versioned) {
                addProperty("historySyncVersion", 1); addProperty("datasetGeneration", "synthetic-g1")
                addProperty("nextCursor", next); addProperty("hasMore", more)
                addProperty("blocked", blocked); addProperty("pollAfterMs", 1000)
            }
        })
    }

    @Test
    fun pagesResumeAfterReopenAndResetDoesNotOverwriteSql() = runBlocking {
        page = { cursor ->
            if (cursor == "start") response(listOf(item("a", "SQL authority")), "page-a", true)
            else throw IOException("合成断线")
        }
        assertFalse(synchronizer().syncHistory(false).success)
        assertEquals("page-a", repository.historyState(scope()))
        assertEquals("SQL authority", repository.getMessage("a")?.content)
        database.close(); openDatabase(); requested.clear()
        page = { response(listOf(item("b"))) }
        assertTrue(synchronizer().syncHistory(false).success)
        assertEquals(listOf("page-a"), requested)
        val records = repository.getMessages(session, Int.MAX_VALUE)
        assertEquals(listOf("a", "b"), records.map { it.messageId })
        var reset = true
        page = {
            if (reset) { reset = false; throw HttpException(Response.error<JsonObject>(409,
                """{"code":40910,"data":{"reason":"cursor_reset_required"}}""".toResponseBody("application/json".toMediaType()))) }
            response(listOf(item("a", "old projection", "legacy")), "reset-done")
        }
        assertTrue(synchronizer().syncHistory(false).success)
        assertEquals("SQL authority", repository.getMessage("a")?.content)
        assertEquals("reset-done", repository.historyState(scope()))
    }

    @Test
    fun checkpointFailureRollsBackMessagesAndOldServerDoesNotAdvanceIt() = runBlocking {
        database.openHelper.writableDatabase.execSQL("""CREATE TRIGGER p2_checkpoint_failure BEFORE INSERT ON history_sync_state
            WHEN NEW.`key`='${scope()}' BEGIN SELECT RAISE(ABORT,'synthetic checkpoint interruption'); END""")
        page = { response(listOf(item("rolled-back"))) }
        assertFalse(synchronizer().syncHistory(false).success)
        assertNull(repository.getMessage("rolled-back"))
        assertNull(repository.historyState(scope()))
        database.openHelper.writableDatabase.execSQL("DROP TRIGGER p2_checkpoint_failure")
        page = { response(listOf(item("retained"))) }
        assertTrue(synchronizer().syncHistory(false).success)
        page = { response(listOf(item("limited")), versioned = false) }
        val limited = synchronizer().syncHistory(false)
        assertFalse(limited.success)
        assertEquals("当前服务端仅支持有限历史同步", limited.notice)
        assertEquals("done", repository.historyState(scope()))
        assertNotNull(repository.getMessage("retained"))
    }

    @Test
    fun accountChangeRejectsPageAndDoesNotConsumePreviousImageQueue() = runBlocking {
        page = { setOwner("owner-b"); response(listOf(item("wrong-account"))) }
        assertFalse(synchronizer().syncHistory(false).success)
        assertNull(repository.getMessage("wrong-account"))
        assertNull(repository.historyState(scope()))
        setOwner("owner-a")
        val source = item("image-message", "[图片]").apply { addProperty("requestId", "synthetic-image-source"); addProperty("imageCount", 1) }
        var downloads = 0
        val bytes = ByteArrayOutputStream().use { output ->
            Bitmap.createBitmap(2, 2, Bitmap.Config.ARGB_8888).apply {
                compress(Bitmap.CompressFormat.PNG, 100, output); recycle()
            }
            output.toByteArray()
        }
        page = { response(listOf(source)) }
        image = { downloads++; setOwner("owner-b"); Response.success(bytes.toResponseBody("image/png".toMediaType())) }
        synchronizer().syncHistory(false)
        assertEquals(1, repository.getPendingHistoryAttachments(session).size)
        page = { response() }
        assertTrue(synchronizer().syncHistory(false).success)
        assertEquals(1, downloads)
        setOwner("owner-a")
        image = { downloads++; Response.success(bytes.toResponseBody("image/png".toMediaType())) }
        assertTrue(synchronizer().syncHistory(false).success)
        assertEquals(2, downloads)
        assertTrue(repository.getPendingHistoryAttachments(session).isEmpty())
        val attachment = repository.getAttachmentsByMessageId("image-message").single()
        val file = File(Uri.parse(attachment.localUri).path!!).also { imageFiles += it }
        assertArrayEquals(bytes, file.readBytes())
    }

    @Test
    fun deletingDuringHistoryDownloadDiscardsLateFileOnlyForThatAccount() = runBlocking {
        val source = item("late-image", "[图片]").apply { addProperty("imageCount", 1) }
        page = { response(listOf(source)) }
        val dir = File(context.filesDir, "chat_attachments/history")
        val before = dir.list().orEmpty().toSet()
        val bytes = ByteArrayOutputStream().use { out ->
            Bitmap.createBitmap(2, 2, Bitmap.Config.ARGB_8888).apply { compress(Bitmap.CompressFormat.PNG, 100, out); recycle() }
            out.toByteArray()
        }
        var downloads = 0
        image = {
            downloads++
            runBlocking { repository.deleteLocally(scope(), "late-image", "late-image") }
            Response.success(bytes.toResponseBody("image/png".toMediaType()))
        }
        assertTrue(synchronizer().syncHistory(false).success)
        assertEquals(1, downloads)
        assertEquals(before, dir.list().orEmpty().toSet())
        assertNull(repository.getMessage("late-image"))
        assertTrue(repository.getAttachmentsByMessageId("late-image").isEmpty())
        database.close(); openDatabase()
        assertTrue(synchronizer().syncHistory(true).success)
        assertNull(repository.getMessage("late-image"))
        assertEquals(1, downloads)
        setOwner("owner-b")
        image = { Response.success(bytes.toResponseBody("image/png".toMediaType())) }
        assertTrue(synchronizer().syncHistory(true).success)
        val restored = repository.getAttachmentsByMessageId("late-image").single()
        imageFiles += File(Uri.parse(restored.localUri).path!!)
        assertEquals("downloaded", restored.uploadState)
    }

    @Test
    fun deletedFailedImageStaysGoneOnReconnectWhileSiblingCanRetry() = runBlocking {
        val runner = InstrumentationRegistry.getInstrumentation()
        val events = MutableSharedFlow<WebSocketEvent>(extraBufferCapacity = 8)
        val frames = CopyOnWriteArrayList<JsonObject>()
        val socket = object : BotWebSocketClient {
            override val events = events
            override fun connect(token: String) = Unit
            override fun disconnect() = Unit
            override fun send(rawJson: String): Boolean {
                frames += JsonParser.parseString(rawJson).asJsonObject
                return true
            }
        }
        val gifts = Proxy.newProxyInstance(GamificationApi::class.java.classLoader, arrayOf(GamificationApi::class.java)) { _, _, _ ->
            throw IOException("图片删除测试不外呼积分")
        } as GamificationApi
        val original = File.createTempFile("delete-source-", ".jpg", context.cacheDir).also { imageFiles += it }
        Bitmap.createBitmap(4, 4, Bitmap.Config.ARGB_8888).apply {
            original.outputStream().use { compress(Bitmap.CompressFormat.JPEG, 90, it) }; recycle()
        }
        page = { response() }
        var deletedId = ""
        withPreview { activity ->
            lateinit var model: ChatViewModel
            runner.runOnMainSync { model = mountPreview(activity, gifts, socket) }
            suspend fun sendOriginal(count: Int): String {
                runner.runOnMainSync { model.onPickImages(listOf(Uri.fromFile(original))); model.sendText() }
                awaitState("未发出第 $count 条图片消息") { frames.size == count }
                val id = frames.last()["requestId"].asString
                imageFiles += File(Uri.parse(repository.getAttachmentsByMessageId(id).single().localUri).path!!)
                return id
            }
            val a = sendOriginal(1)
            val b = sendOriginal(2)
            deletedId = a
            val sources = listOf(a, b).map { id -> item(id, "[图片]").apply { addProperty("imageCount", 1) } }
            val operation = JsonObject().apply {
                addProperty("status", "failed"); addProperty("failureCategory", "vision_timeout")
                add("sources", JsonArray().apply { sources.forEach { add(it) } })
                add("requestIds", JsonArray().apply { add(a); add(b) })
            }
            fun replay(next: String) = response(sources, next).apply {
                getAsJsonObject("data").add("operations", JsonArray().apply { add(operation) })
            }
            page = { replay("first") }
            events.emit(WebSocketEvent.Connected)
            awaitState("同批两张图片未标记失败") { listOf(a, b).all { repository.getMessage(it)?.status == MessageStatus.ERROR } }
            val deletedUri = repository.getAttachmentsByMessageId(a).single().localUri
            runner.runOnMainSync { model.deleteMessage(a) }
            awaitState("本机未删除图片") { repository.getMessage(a) == null && model.uiState.value.messages.none { it.id == a } }
            assertNull(repository.historyState("${scope()}:pending_request:$a"))
            val neighbor = "orphan-repair-neighbor"
            repository.saveUserMessage(neighbor, session, "", contentType = "image",
                timestamp = File(Uri.parse(deletedUri).path!!).lastModified())
            val manager = ChatImageAttachmentManager(context, repository, session, api)
            manager.repairOrphans()
            assertTrue(repository.getAttachmentsByMessageId(neighbor).none { it.localUri == deletedUri })

            page = { replay("incremental") }
            events.emit(WebSocketEvent.Disconnected); events.emit(WebSocketEvent.Connected)
            awaitState("增量历史游标未推进") { repository.historyState(scope()) == "incremental" }
            assertNull(repository.getMessage(a))
            page = { replay("full") }
            runner.runOnMainSync { model.reconnect() }
            events.emit(WebSocketEvent.Connected)
            awaitState("全量历史未处理") { repository.historyState(scope()) == "full" }
            assertEquals("start", requested.last())
            for (id in listOf(a, "echo-barrier")) events.emit(WebSocketEvent.Message(
                """{"type":"chat.message.echo","requestId":"echo-$id","payload":{"clientMessageId":"$id","content":"回声","imageCount":${if (id == a) 1 else 0},"timestamp":1}}"""
            ))
            awaitState("未处理后续回声") { repository.getMessage("echo-barrier") != null }
            assertNull(repository.getMessage(a))
            assertTrue(repository.getAttachmentsByMessageId(a).isEmpty())
            assertEquals(MessageStatus.ERROR, repository.getMessage(b)?.status)

            runner.runOnMainSync { model.retryMessage(b) }
            awaitState("未删除的同批图片不能重试") { frames.size == 3 }
            val retry = frames.last()["requestId"].asString
            assertNotEquals(b, retry)
            imageFiles += File(Uri.parse(repository.getAttachmentsByMessageId(retry).single().localUri).path!!)
            val fresh = sendOriginal(4)
            assertNotEquals(a, fresh)
            assertEquals(frames.first().getAsJsonObject("payload")["images"].asJsonArray[0].asJsonObject["dataBase64"],
                frames.last().getAsJsonObject("payload")["images"].asJsonArray[0].asJsonObject["dataBase64"])
        }
        database.close(); openDatabase()
        assertTrue(synchronizer().syncHistory(true).success)
        assertNull(repository.getMessage(deletedId))
        assertTrue(repository.getAttachmentsByMessageId(deletedId).isEmpty())
    }

    @Test
    fun scans10050EqualTimestampRowsAndWaitsOnBlockedPage() = runBlocking {
        var blocked = true
        page = { cursor ->
            if (blocked) { blocked = false; response(next = "0", more = true, blocked = true) }
            else {
                val start = cursor!!.toInt()
                val end = minOf(start + 300, 10050)
                response((start until end).map { item("row-${it.toString().padStart(5, '0')}") }, end.toString(), end < 10050)
            }
        }
        val began = android.os.SystemClock.elapsedRealtime()
        assertTrue(synchronizer().syncHistory(false).success)
        assertTrue(android.os.SystemClock.elapsedRealtime() - began >= 1000)
        assertEquals(35, requested.size)
        val records = repository.getMessages(session, Int.MAX_VALUE)
        assertEquals(10050, records.size)
        assertEquals(10050, records.map { it.messageId }.toSet().size)
        assertTrue(records.zipWithNext().all { (a, b) -> a.messageId < b.messageId })
        assertEquals("10050", repository.historyState(scope()))
    }

    @Test
    fun balanceResyncsAfterStartReconnectAndGift() = runBlocking {
        page = { response() }
        val progress = UserProgressRepository(database.userProgressDao())
        progress.applyBalance(55)
        var serverBalance = 39
        val gifts = Proxy.newProxyInstance(GamificationApi::class.java.classLoader, arrayOf(GamificationApi::class.java)) { _, method, _ ->
            when (method.name) {
                "pointsOverview" -> ApiEnvelope(0, "ok", PointsOverviewData(balance = serverBalance), null)
                "interactionSend" -> ApiEnvelope(0, "ok", InteractionSendData(success = true, balance = 29), null)
                else -> error("余额回归出现无关外呼：${method.name}")
            }
        } as GamificationApi
        val events = MutableSharedFlow<WebSocketEvent>(extraBufferCapacity = 4)
        val socket = object : BotWebSocketClient {
            override val events = events
            override fun connect(token: String) = Unit
            override fun disconnect() = Unit
            override fun send(rawJson: String) = false
        }
        val owner = object : ViewModelStoreOwner { override val viewModelStore = ViewModelStore() }
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        lateinit var model: ChatViewModel
        instrumentation.runOnMainSync {
            model = ViewModelProvider(owner, object : ViewModelProvider.Factory {
                @Suppress("UNCHECKED_CAST")
                override fun <T : ViewModel> create(modelClass: Class<T>): T = createChatViewModel(gifts, socket, progress) as T
            })[ChatViewModel::class.java]
        }
        try {
            withTimeout(15000) { while (model.uiState.value.balance != 39) delay(50) }
            serverBalance = 34
            events.emit(WebSocketEvent.Connected)
            withTimeout(15000) { while (model.uiState.value.balance != 34) delay(50) }
            instrumentation.runOnMainSync { model.sendInteraction("coffee") }
            withTimeout(15000) { while (model.uiState.value.balance != 29) delay(50) }
            events.emit(WebSocketEvent.Message("""{"type":"points.snapshot","payload":{"balance":0}}"""))
            withTimeout(15000) { while (model.uiState.value.balance != 0) delay(50) }
            assertEquals(0, progress.get()?.balance)
        } finally {
            instrumentation.runOnMainSync { owner.viewModelStore.clear() }
        }
    }

    @Test
    fun pendingTextImageAndGiftResumeFromRoomWithoutAutomaticResend() = runBlocking {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        val frames = CopyOnWriteArrayList<JsonObject>()
        val giftPosts = CopyOnWriteArrayList<InteractionSendRequest>()
        val outcomes = ConcurrentHashMap<String, JsonObject>()
        val events = MutableSharedFlow<WebSocketEvent>(extraBufferCapacity = 12)
        val socket = object : BotWebSocketClient {
            override val events = events
            override fun connect(token: String) = Unit
            override fun disconnect() = Unit
            override fun send(rawJson: String): Boolean {
                frames += JsonParser.parseString(rawJson).asJsonObject
                return true
            }
        }
        val gifts = Proxy.newProxyInstance(GamificationApi::class.java.classLoader, arrayOf(GamificationApi::class.java)) { _, method, args ->
            when (method.name) {
                "pointsOverview" -> ApiEnvelope(0, "ok", PointsOverviewData(balance = 29), null)
                "interactionSend" -> {
                    giftPosts += args[1] as InteractionSendRequest
                    throw IOException("合成 HTTP 超时，服务端仍持有原操作")
                }
                else -> error("未安排的积分外呼：${method.name}")
            }
        } as GamificationApi
        fun operation(id: String, phase: String, extra: String = "") =
            JsonParser.parseString("""{"code":0,"data":{"status":"$phase","requestIds":["$id"]$extra}}""").asJsonObject
        status = { id ->
            outcomes[id] ?: throw HttpException(Response.error<Any>(404, """{"code":40401}""".toResponseBody()))
        }
        page = { response() }
        val owner = object : ViewModelStoreOwner { override val viewModelStore = ViewModelStore() }
        lateinit var model: ChatViewModel
        fun openModel() = instrumentation.runOnMainSync {
            model = ViewModelProvider(owner, object : ViewModelProvider.Factory {
                @Suppress("UNCHECKED_CAST")
                override fun <T : ViewModel> create(modelClass: Class<T>): T = createChatViewModel(gifts, socket) as T
            })[ChatViewModel::class.java]
        }
        suspend fun await(predicate: suspend () -> Boolean) = withTimeout(15_000) {
            while (!predicate()) delay(40)
        }
        fun JsonObject.id() = get("requestId").asString
        try {
            openModel()
            instrumentation.runOnMainSync { model.onInputChange("合成文字"); model.sendText() }
            await { frames.size == 1 }
            val textId = frames[0].id()
            assertEquals(MessageStatus.CONFIRMING, repository.getMessage(textId)?.status)
            events.emit(WebSocketEvent.Message("""{"type":"chat.message.echo","requestId":"$textId","payload":{"content":"合成文字","timestamp":1}}"""))
            await { repository.getMessage(textId)?.status == MessageStatus.AWAITING_REPLY }
            outcomes[textId] = operation(textId, "processing")

            val file = File.createTempFile("p0-send-", ".jpg", context.cacheDir)
            imageFiles += file
            Bitmap.createBitmap(12, 12, Bitmap.Config.ARGB_8888).apply {
                file.outputStream().use { compress(Bitmap.CompressFormat.JPEG, 90, it) }; recycle()
            }
            instrumentation.runOnMainSync { model.onPickImages(listOf(Uri.fromFile(file))); model.sendText() }
            await { frames.size == 2 }
            val imageId = frames[1].id()
            val attachment = repository.getAttachmentsByMessageId(imageId).single()
            imageFiles += File(Uri.parse(attachment.localUri).path!!)
            instrumentation.runOnMainSync { model.onInputChange("合成附言"); model.sendInteraction("coffee") }
            await { giftPosts.size == 1 }
            val giftId = giftPosts.single().requestId
            val giftRow = "interaction_user_$giftId"
            outcomes[giftId] = operation(giftId, "processing")
            events.emit(WebSocketEvent.Disconnected)
            await { repository.getMessage(imageId)?.status == MessageStatus.CONFIRM_ON_RECONNECT }
            assertEquals(MessageStatus.AWAITING_REPLY, repository.getMessage(textId)?.status)

            instrumentation.runOnMainSync { owner.viewModelStore.clear() }
            database.close()
            openDatabase()
            val reply = item("resume-reply", "从历史恢复", timestamp = System.currentTimeMillis()).apply { addProperty("role", "bot") }
            page = { response(listOf(reply), "resumed") }
            outcomes[textId] = operation(textId, "completed", ""","replyMessageId":"resume-reply"""")
            outcomes[giftId] = operation(giftId, "failed", ""","refundStatus":"pending","failureCategory":"generation"""")
            openModel()
            instrumentation.runOnMainSync { model.onResume() }
            await { repository.getMessage(textId)?.status == MessageStatus.COMPLETED &&
                repository.getMessage(imageId)?.status == MessageStatus.NOT_ACCEPTED &&
                repository.getMessage(giftRow)?.status == MessageStatus.REFUND_PENDING }
            assertEquals("从历史恢复", repository.getMessage("resume-reply_0")?.content)
            assertEquals(2, frames.size)
            assertEquals(1, giftPosts.size)

            outcomes[giftId] = operation(giftId, "failed", ""","refundStatus":"refunded","failureCategory":"generation"""")
            events.emit(WebSocketEvent.Message("""{"type":"bot.error","requestId":"$textId","payload":{"errorCode":"CHAT_RETRY","message":"迟到","recoveryAction":"resend_new_request"}}"""))
            events.emit(WebSocketEvent.Message("""{"type":"chat.reply.stream","payload":{"done":true,"messageId":"proactive","messageKind":"proactive","finalContent":"早。","requestIds":[]}}"""))
            events.emit(WebSocketEvent.Message("""{"type":"chat.reply.stream","payload":{"done":true,"messageId":"proactive","messageKind":"proactive","finalContent":"早。","requestIds":[]}}"""))
            await { repository.getMessage(giftRow)?.errorCode == "AI_FAILED_REFUNDED" &&
                repository.getMessage("proactive_0")?.content == "早。" }
            assertEquals(MessageStatus.COMPLETED, repository.getMessage(textId)?.status)
            assertEquals(1, repository.getMessages(session).count { it.messageId == "proactive_0" })

            instrumentation.runOnMainSync { model.retryMessage(imageId) }
            await { frames.size == 3 }
            assertEquals(imageId, frames[2].id())
            assertEquals(frames[1].getAsJsonObject("payload").get("images"), frames[2].getAsJsonObject("payload").get("images"))
            assertEquals(attachment.localUri, repository.getAttachmentsByMessageId(imageId).single().localUri)

            instrumentation.runOnMainSync { model.retryMessage(giftRow) }
            await { giftPosts.size == 2 }
            assertNotEquals(giftId, giftPosts[1].requestId)
            assertEquals("coffee", giftPosts[1].itemId)
            assertEquals("合成附言", giftPosts[1].text)
        } finally {
            instrumentation.runOnMainSync { owner.viewModelStore.clear() }
        }
    }

    @Test
    fun textImageAndGiftConvergeAfterPressingHome() = runBlocking {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        val frames = CopyOnWriteArrayList<JsonObject>()
        val charges = ConcurrentHashMap.newKeySet<String>()
        val giftPosts = CopyOnWriteArrayList<String>()
        val outcomes = ConcurrentHashMap<String, String>()
        val items = CopyOnWriteArrayList<JsonObject>()
        val events = MutableSharedFlow<WebSocketEvent>(extraBufferCapacity = 8)
        val socket = object : BotWebSocketClient {
            override val events = events
            override fun connect(token: String) = Unit
            override fun disconnect() = Unit
            override fun send(rawJson: String): Boolean {
                frames += JsonParser.parseString(rawJson).asJsonObject
                return true
            }
        }
        val gifts = Proxy.newProxyInstance(GamificationApi::class.java.classLoader, arrayOf(GamificationApi::class.java)) { _, method, args ->
            when (method.name) {
                "pointsOverview" -> ApiEnvelope(0, "ok", PointsOverviewData(balance = 40 - 11 * charges.size), null)
                "interactionSend" -> {
                    val id = (args[1] as InteractionSendRequest).requestId
                    giftPosts += id
                    charges += id
                    throw IOException("合成送礼：已扣款，但 HTTP 响应未到")
                }
                else -> throw IOException("GUI 验收不外呼积分")
            }
        } as GamificationApi
        page = { response(items.toList()) }
        status = { id ->
            val replyId = outcomes[id]
            JsonObject().apply {
                addProperty("code", 0)
                add("data", JsonObject().apply {
                    addProperty("status", if (replyId == null) "processing" else "completed")
                    add("requestIds", JsonArray().apply { add(id) })
                    if (replyId != null) addProperty("replyMessageId", replyId)
                })
            }
        }
        val photo = File.createTempFile("p0-home-", ".jpg", context.cacheDir)
        imageFiles += photo
        Bitmap.createBitmap(120, 80, Bitmap.Config.ARGB_8888).apply {
            eraseColor(android.graphics.Color.rgb(80, 140, 190))
            photo.outputStream().use { compress(Bitmap.CompressFormat.JPEG, 90, it) }; recycle()
        }
        withPreview { activity ->
            lateinit var model: ChatViewModel
            instrumentation.runOnMainSync { model = mountPreview(activity, gifts, socket) }
            awaitState("首屏余额未初始化") { model.uiState.value.balance == 40 }
            events.emit(WebSocketEvent.Connected)
            for (kind in listOf("文字", "图片", "礼物")) {
                instrumentation.runOnMainSync {
                    model.onInputChange("合成$kind")
                    when (kind) {
                        "图片" -> { model.onPickImages(listOf(Uri.fromFile(photo))); model.sendText() }
                        "礼物" -> model.sendInteraction("coffee")
                        else -> model.sendText()
                    }
                }
                awaitState("$kind 未提交给隔离服务") {
                    when (kind) {
                        "文字" -> frames.size == 1
                        "图片" -> frames.size == 2
                        else -> giftPosts.size == 1
                    }
                }
                val requestId = if (kind == "礼物") giftPosts.single() else frames.last().get("requestId").asString
                val rowId = if (kind == "礼物") "interaction_user_$requestId" else requestId
                assertTrue("$kind 未能按 Home", instrumentation.uiAutomation.performGlobalAction(AccessibilityService.GLOBAL_ACTION_HOME))
                awaitState("$kind 按 Home 后界面未离开前台") { activity.lifecycle.currentState == Lifecycle.State.CREATED }
                assertTrue("$kind 的未知结果不能标为失败",
                    repository.getMessage(rowId)?.status in MessageStatus.awaitingConfirmation)
                if (kind == "图片") {
                    val attachment = repository.getAttachmentsByMessageId(rowId).single()
                    imageFiles += File(Uri.parse(attachment.localUri).path!!)
                }

                val replyId = "home-reply-$kind"
                val reply = "$kind 已从服务端恢复"
                val now = System.currentTimeMillis()
                items += item(rowId, "合成$kind", timestamp = now - 1).apply { addProperty("requestId", requestId) }
                items += item(replyId, reply, timestamp = now).apply { addProperty("role", "bot") }
                outcomes[requestId] = replyId
                showPreview()
                awaitState("$kind 回前台后未收敛到原请求终态") {
                    activity.lifecycle.currentState == Lifecycle.State.RESUMED && repository.getMessage(rowId)?.status == MessageStatus.COMPLETED
                }
                awaitState("$kind 最终回复没有显示在聊天界面") { previewShows(reply) }
                assertFalse(previewShows("本次回复失败"))
                assertNull(repository.getMessage(rowId)?.errorCode)
            }
            assertEquals(2, frames.size)
            assertEquals(listOf(giftPosts.single()), charges.toList())
            awaitState("送礼后的显示余额与隔离服务账本不一致") { model.uiState.value.balance == 29 }
        }
    }

    @Test
    fun chatScreenConsumesReconnectedHistoryAndRestoredImage() = runBlocking {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        val events = MutableSharedFlow<WebSocketEvent>(extraBufferCapacity = 4)
        val socket = object : BotWebSocketClient {
            override val events = events
            override fun connect(token: String) = Unit
            override fun disconnect() = Unit
            override fun send(rawJson: String) = false
        }
        val gifts = Proxy.newProxyInstance(GamificationApi::class.java.classLoader, arrayOf(GamificationApi::class.java)) { _, _, _ ->
            throw IOException("GUI 历史测试不外呼积分")
        } as GamificationApi
        val bytes = ByteArrayOutputStream().use { output ->
            Bitmap.createBitmap(160, 100, Bitmap.Config.ARGB_8888).apply {
                eraseColor(android.graphics.Color.rgb(80, 140, 190))
                compress(Bitmap.CompressFormat.PNG, 100, output); recycle()
            }
            output.toByteArray()
        }
        val source = item("ui-image", "恢复后的原图", timestamp = 1700000000001L).apply {
            addProperty("requestId", "ui-image-source"); addProperty("imageCount", 1)
        }
        val reply = item("ui-reply", "历史已恢复\n同一条回复不会重复", timestamp = 1700000000002L).apply { addProperty("role", "bot") }
        var interrupt = true
        page = { cursor ->
            if (cursor == "start") response(listOf(item("ui-old", "较早保留的历史", timestamp = 1700000000000L)), "ui-page-a", true)
            else if (interrupt) throw IOException("合成断线")
            else response(listOf(source, reply), "ui-done")
        }
        image = { Response.success(bytes.toResponseBody("image/png".toMediaType())) }
        // 足够长的缓存，确保首屏停在顶部时无法误把末条消息判为可见。
        repeat(60) { index ->
            repository.saveUserMessage("cached-$index", session, "缓存历史 $index", timestamp = 1600000000000L + index)
        }
        lateinit var model: ChatViewModel
        withPreview { activity ->
            instrumentation.runOnMainSync { model = mountPreview(activity, gifts, socket) }
            withTimeout(15000) { while (model.uiState.value.messages.size != 61 || repository.historyState(scope()) != "ui-page-a") delay(50) }
            suspend fun waitVisible(text: String) {
                fun contains(node: android.view.accessibility.AccessibilityNodeInfo?): Boolean {
                    if (node == null) return false
                    if (node.isVisibleToUser && node.text?.contains(text) == true) return true
                    return (0 until node.childCount).any { contains(node.getChild(it)) }
                }
                try {
                    withTimeout(15000) {
                        while (!contains(instrumentation.uiAutomation.rootInActiveWindow)) delay(100)
                    }
                } catch (error: Exception) {
                    val screenshot = File(context.getExternalFilesDir(null), "startup-scroll-failure.png")
                    instrumentation.uiAutomation.takeScreenshot()?.apply {
                        screenshot.outputStream().use { compress(Bitmap.CompressFormat.PNG, 100, it) }
                        recycle()
                    }
                    throw AssertionError("未看到消息：$text；数据库条数=${model.uiState.value.messages.size}", error)
                }
            }
            waitVisible("较早保留的历史")
            interrupt = false
            events.emit(WebSocketEvent.Disconnected)
            events.emit(WebSocketEvent.Connected)
            withTimeout(15000) { while (model.uiState.value.messages.size != 64 || model.uiState.value.messages.none { it.id == "ui-image" && it.attachments.size == 1 }) delay(50) }
            val ids = model.uiState.value.messages.map { it.id }
            assertEquals((0 until 60).map { "cached-$it" } + listOf("ui-old", "ui-image", "ui-reply_0", "ui-reply_1"), ids)
            waitVisible("同一条回复不会重复")
            assertEquals("ui-done", repository.historyState(scope()))
            val attachment = repository.getAttachmentsByMessageId("ui-image").single()
            imageFiles += File(Uri.parse(attachment.localUri).path!!)
            instrumentation.waitForIdleSync()
            delay(1200)
            val screenshot = File(context.getExternalFilesDir(null), "p2-history-reconnected.png")
            instrumentation.uiAutomation.takeScreenshot().apply {
                screenshot.outputStream().use { compress(Bitmap.CompressFormat.PNG, 100, it) }
                recycle()
            }
            assertTrue(screenshot.length() > 0)
        }
    }
}

class HistoryPreviewActivity : ComponentActivity() {
    val auxiliaryModels = object : ViewModelStoreOwner { override val viewModelStore = ViewModelStore() }
    override fun onDestroy() {
        auxiliaryModels.viewModelStore.clear()
        super.onDestroy()
    }
}
