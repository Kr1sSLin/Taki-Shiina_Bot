using Microsoft.Extensions.Logging;
using TKSDesktop.App;
using TKSDesktop.Contracts;
using TKSDesktop.Contracts.Dtos;
using TKSDesktop.Core.Platform;
using TKSDesktop.Core.Services.Delivery;
using TKSDesktop.Core.Services.Ports;

namespace TKSDesktop.Core.Services.Chat;

/// <summary>
/// 对话核心（PRD §6.3–§6.5 / §10.2–§10.3）。
///
/// <list type="bullet">
///   <item><b>乐观发送</b>（FR-W-CHAT-3）：先落库 <c>sending</c> 并发 <see cref="MessageChanged"/>，
///         WS 入队成功再置 <c>sent</c>，失败置 <c>error</c> + <c>SEND_FAILED</c>；</item>
///   <item><b>未连接禁止发送</b>（FR-W-CHAT-4 / EDGE-W-6）：直接拒绝，**不做离线队列**；</item>
///   <item><b>幂等键</b>（FR-W-CHAT-2 / 陷阱 1）：<c>requestId</c> 同时是本地主键、WS 帧顶层
///         <c>requestId</c> 与重发键；</item>
///   <item><b>回声跳过</b>（EDGE-W-4）：<c>originDeviceId</c> 等于本机 deviceId 的 <c>chat.message.echo</c>
///         必须跳过，否则自己的消息会重复上屏；</item>
///   <item><b>排队的防抖窗口</b>（FR-W-CHAT-15 / EDGE-W-17）：一律使用服务端下发的
///         <c>debounceWindowSec</c>，**严禁硬编码 8/20**；</item>
///   <item><b>思考态</b>（FR-W-CHAT-14）：<c>chat.typing.stage</c> 原样透传（无 <c>stage</c> → <c>null</c>）；</item>
///   <item><b>流式</b>（FR-W-CHAT-5/6/7/8）：复用 <see cref="StreamingAccumulator"/>（150s 重置超时）与
///         <see cref="StreamingTimeoutWatch"/>；<c>done</c> 时按 <c>finalContent</c> 经
///         <see cref="MessageSplitter"/> 拆分落库、删除 <c>pending_{requestId}</c> 占位、按
///         <c>payload.requestIds</c> 批量标记被防抖合并的用户消息为已送达；</item>
///   <item><b>三路去重</b>（FR-W-INT-12 / EDGE-W-21）：按拆分后 <c>{messageId}_{index}</c> 查
///         <c>delivered_bot_messages</c>，已投递则跳过，写库后标记；</item>
///   <item><b>历史分隔符</b>（C-5 / FR-W-SYNC-8）：经 <see cref="ProtocolConstants.IsHistorySeparator"/>
///         识别并置 <see cref="ChatMessageView.IsHistorySeparator"/>，**不得**当普通气泡；</item>
///   <item><b>互动行</b>（FR-W-SYNC-11）：<c>contentType == "interaction"</c> 或
///         <c>messageKind ∈ {{interaction, interaction_failed}}</c> → 落库为 <c>interaction</c> 并按互动标记渲染；</item>
///   <item><b>断线兜底</b>（FR-W-CONN-8）：连接断开时把 <c>sending</c> 用户消息标记为
///         <c>CONNECTION_LOST</c> 并清空打字态，**非静默丢弃**；</item>
///   <item><b>清空会话</b>（FR-W-CHAT-12 / 陷阱 10）：<c>ClearConversationAsync(advanceCursor: true)</c>。</item>
/// </list>
///
/// <para><b>线程与事件</b>：WS 帧派发用 <see cref="SemaphoreSlim"/> 串行化（<see cref="StreamingAccumulator"/>
/// 不是线程安全的），所有事件一律经 <see cref="IUiDispatcher"/> 投递（FR-W-ARCH-3）；
/// 全程不使用 <c>.Result</c> / <c>.Wait()</c>。</para>
///
/// <para><b>依赖</b>：只依赖 <c>Core/Services/Ports</c> 的窄接口。构造末尾三个参数是
/// <b>可选</b>窄能力：<see cref="TimeProvider"/>（时间源，DI 已注册 <c>TimeProvider.System</c>）、
/// <see cref="IAuthService"/>（取本机 deviceId，仅用于 EDGE-W-4 的回声比对）、
/// <see cref="IAttachmentPort"/>（FR-W-IMG-6 附件绑定）。缺失时功能降级并记日志，不影响发送主链路。</para>
/// </summary>
public sealed partial class ChatService : IChatService, IInteractionDelivery, IDisposable
{
    /// <summary>未连接提示（i18n key）。</summary>
    private const string NoticeNotConnected = "chat.notConnected";

    /// <summary>流式超时提示（i18n key）。</summary>
    private const string NoticeTimeout = "chat.timeout";

    /// <summary>空回复提示（i18n key）。</summary>
    private const string NoticeEmptyReply = "chat.emptyReply";

    /// <summary>断线提示（i18n key）。</summary>
    private const string NoticeConnectionLost = "chat.connectionLost";

    private readonly IChatRepositoryPort _repository;
    private readonly IRestPort? _rest;
    private readonly IWssPort _wss;
    private readonly IReminderScheduler _reminders;
    private readonly IUserNotificationService _notifications;
    private readonly IUiDispatcher _dispatcher;
    private readonly ILogger<ChatService> _logger;
    private readonly IAuthService? _auth;
    private readonly IAttachmentPort? _attachments;
    private readonly IHistoryImageRestorer? _imageRestorer;
    private readonly IMediaService? _media;
    private readonly TimeProvider _timeProvider;

    private readonly StreamingAccumulator _streaming;
    private readonly StreamingTimeoutWatch _timeoutWatch;

    /// <summary>帧派发串行闸（<see cref="StreamingAccumulator"/> 非线程安全）。</summary>
    private readonly SemaphoreSlim _frameGate = new(1, 1);

    private readonly object _stateGate = new();

    /// <summary>流式占位消息的创建时刻（占位的时间戳必须稳定，不随每个 delta 抖动）。</summary>
    private readonly Dictionary<string, long> _streamingStartedAt = new(StringComparer.Ordinal);

    private ChatTypingState _typing = new(false, null, null);

    private string? _deviceId;

    private bool _disposed;

    /// <summary>构造。</summary>
    /// <param name="repository">聊天落库端口。</param>
    /// <param name="wss">WS 长连接端口（帧 / 连接状态 / 发送 / 重连）。</param>
    /// <param name="reminders">提醒调度（<c>timerInstruction</c> —— FR-W-REM-1）。</param>
    /// <param name="notifications">通知服务（错误类通知 —— FR-W-NOTI-1）。</param>
    /// <param name="dispatcher">UI 线程调度（FR-W-ARCH-3：所有事件必须经此投递）。</param>
    /// <param name="logger">日志。</param>
    /// <param name="timeProvider">时间源；<c>null</c> 时用 <see cref="TimeProvider.System"/>（测试可注入假时钟）。</param>
    /// <param name="authService">本机 deviceId 来源（EDGE-W-4 回声比对）；<c>null</c> 时退化为「本地已有同 requestId → 跳过」。</param>
    /// <param name="attachmentPort">附件端口（FR-W-IMG-6 把草稿附件挂到真实消息）；<c>null</c> 时跳过绑定。</param>
    public ChatService(
        IChatRepositoryPort repository,
        IWssPort wss,
        IReminderScheduler reminders,
        IUserNotificationService notifications,
        IUiDispatcher dispatcher,
        ILogger<ChatService> logger,
        TimeProvider? timeProvider = null,
        IAuthService? authService = null,
        IAttachmentPort? attachmentPort = null,
        IRestPort? rest = null,
        IHistoryImageRestorer? imageRestorer = null,
        IMediaService? media = null)
    {
        ArgumentNullException.ThrowIfNull(repository);
        ArgumentNullException.ThrowIfNull(wss);
        ArgumentNullException.ThrowIfNull(reminders);
        ArgumentNullException.ThrowIfNull(notifications);
        ArgumentNullException.ThrowIfNull(dispatcher);
        ArgumentNullException.ThrowIfNull(logger);

        _repository = repository;
        _rest = rest;
        _wss = wss;
        _reminders = reminders;
        _notifications = notifications;
        _dispatcher = dispatcher;
        _logger = logger;
        _auth = authService;
        _attachments = attachmentPort;
        _imageRestorer = imageRestorer;
        _media = media;
        _timeProvider = timeProvider ?? TimeProvider.System;

        _streaming = new StreamingAccumulator(_timeProvider);
        _timeoutWatch = new StreamingTimeoutWatch(_timeProvider, OnStreamTimeout, logger);

        _wss.ConnectionChanged += OnConnectionChanged;
        _wss.FrameReceived += OnFrameReceived;
    }

    /// <inheritdoc />
    public event EventHandler<ConnectionSnapshot>? ConnectionChanged;

    /// <inheritdoc />
    public event EventHandler<ChatTypingState>? TypingChanged;

    /// <inheritdoc />
    public event EventHandler<ChatMessageView>? MessageChanged;

    /// <inheritdoc />
    public event EventHandler<string>? MessageRemoved;

    /// <inheritdoc />
    public event EventHandler? ConversationCleared;

    /// <inheritdoc />
    public event EventHandler<string>? NoticeRaised;

    /// <inheritdoc />
    public event EventHandler<string>? ScrollToMessageRequested;

    /// <inheritdoc />
    public ConnectionSnapshot State => _wss.Current;

    /// <summary>当前时间（可注入的毫秒时间戳）。</summary>
    private long NowMs => _timeProvider.GetUtcNow().ToUnixTimeMilliseconds();

    private string? CurrentHistoryScope => (_rest as IHistoryCursorPort)?.HistoryScope;

    private async Task<bool> IsLocallyDeletedAsync(string messageId, CancellationToken ct = default)
    {
        if (_repository is not IHistoryCheckpointPort checkpoints || string.IsNullOrWhiteSpace(messageId))
        {
            return false;
        }

        var scope = CurrentHistoryScope;
        if (!string.IsNullOrEmpty(scope)
            && await checkpoints.GetHistoryStateAsync($"{scope}:deleted:{messageId}", ct).ConfigureAwait(false) is not null)
        {
            return true;
        }

        return await checkpoints.GetHistoryStateAsync("local:deleted:" + messageId, ct).ConfigureAwait(false) is not null;
    }

    /// <summary>当前打字 / 排队态（只读，供诊断与自检）。</summary>
    public ChatTypingState Typing
    {
        get
        {
            lock (_stateGate)
            {
                return _typing;
            }
        }
    }

    /// <summary>在途流式请求数（诊断 / 自检用）。</summary>
    public int InFlightStreamCount => _streaming.Count;

    /* ===================================================================== */
    /* 连接（FR-W-CONN-6/8）                                                  */
    /* ===================================================================== */

    /// <inheritdoc />
    /// <remarks>FR-W-CONN-6：手动重连必须先置 full-sync 标志，再请求连接层重连。</remarks>
    public async Task ReconnectAsync()
    {
        _wss.MarkFullSyncRequired();
        await _wss.ReconnectAsync(manual: true).ConfigureAwait(false);
    }

    private void OnConnectionChanged(object? sender, ConnectionSnapshot snapshot)
        => _ = HandleConnectionChangedAsync(snapshot);

    private async Task HandleConnectionChangedAsync(ConnectionSnapshot snapshot)
    {
        try
        {
            lock (_stateGate)
            {
                _typing = new ChatTypingState(false, null, null);
            }

            await RaiseAsync(() => ConnectionChanged?.Invoke(this, snapshot)).ConfigureAwait(false);

            if (snapshot.Status == ConnectionStatus.Connected)
            {
                return;
            }

            // FR-W-CONN-8：断开时把在途 / sending 的请求显式标记，**不得静默丢弃**；并清空打字态。
            await MarkInFlightAsConnectionLostAsync().ConfigureAwait(false);
            await RaiseTypingAsync(new ChatTypingState(false, null, null)).ConfigureAwait(false);

            _logger.LogInformation("连接状态 {Status}：在途流式请求 {InFlight} 个已按 CONNECTION_LOST 处理", snapshot.Status, _streaming.Count);
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            _logger.LogWarning(ex, "处理连接状态变化失败");
        }
    }

    private async Task MarkInFlightAsConnectionLostAsync()
    {
        _timeoutWatch.DisarmAll();
        _streamingStartedAt.Clear();

        var touched = 0;

        foreach (var requestId in _streaming.Clear())
        {
            // 丢弃半截流式占位：其主键是 pending_{requestId}，与重连后全量同步拉回的正式消息不同，
            // 保留会同时出现「半截 + 完整」两份内容。
            var pendingId = StreamingAccumulator.PendingMessageId(requestId);
            if (await _repository.GetMessageAsync(pendingId).ConfigureAwait(false) is not null)
            {
                _ = await _repository.DeleteMessageAsync(pendingId).ConfigureAwait(false);
                await RaiseMessageRemovedAsync(pendingId).ConfigureAwait(false);
            }

            if (await MarkSendingAsConnectionLostAsync(requestId).ConfigureAwait(false))
            {
                touched++;
            }
        }

        // 兜底：仍处于 sending 的用户消息（含本进程重启前遗留的发送中气泡）。
        var sending = await _repository.ListSendingMessagesAsync().ConfigureAwait(false);
        foreach (var row in sending)
        {
            if (await MarkSendingAsConnectionLostAsync(row.MessageId).ConfigureAwait(false))
            {
                touched++;
            }
        }

        if (touched > 0)
        {
            await RaiseNoticeAsync(NoticeConnectionLost).ConfigureAwait(false);
        }
    }

    /// <summary>把一条处于 <c>sending</c> 的用户消息标记为 <c>CONNECTION_LOST</c>。</summary>
    private async Task<bool> MarkSendingAsConnectionLostAsync(string messageId)
    {
        if (string.IsNullOrWhiteSpace(messageId))
        {
            return false;
        }

        var row = await _repository.GetMessageAsync(messageId).ConfigureAwait(false);
        if (row is null || !row.IsUser
            || !string.Equals(row.Status, ProtocolConstants.StatusSending, StringComparison.Ordinal))
        {
            return false;
        }

        _ = await _repository
            .UpdateMessageStatusAsync(messageId, ProtocolConstants.StatusError, ErrorCatalog.ConnectionLost)
            .ConfigureAwait(false);
        await RaiseRowAsync(messageId).ConfigureAwait(false);

        _logger.LogWarning("连接断开，消息标记为 CONNECTION_LOST messageId={MessageId}", messageId);
        return true;
    }

    /* ===================================================================== */
    /* 流式超时（FR-W-CHAT-8）                                                */
    /* ===================================================================== */

    private void OnStreamTimeout(string requestId) => _ = HandleStreamTimeoutAsync(requestId);

    private async Task HandleStreamTimeoutAsync(string requestId)
    {
        try
        {
            await _frameGate.WaitAsync().ConfigureAwait(false);
            try
            {
                if (!_streaming.Contains(requestId))
                {
                    return;
                }

                _ = _streaming.Remove(requestId);
                _streamingStartedAt.Remove(requestId);

                var pendingId = StreamingAccumulator.PendingMessageId(requestId);
                if (await _repository.GetMessageAsync(pendingId).ConfigureAwait(false) is not null)
                {
                    _ = await _repository.DeleteMessageAsync(pendingId).ConfigureAwait(false);
                    await RaiseMessageRemovedAsync(pendingId).ConfigureAwait(false);
                }

                _ = await _repository
                    .UpdateMessageStatusAsync(requestId, ProtocolConstants.StatusError, ErrorCatalog.Timeout)
                    .ConfigureAwait(false);
                await RaiseRowAsync(requestId).ConfigureAwait(false);

                _logger.LogWarning("流式超时（150s 无新 delta）requestId={RequestId}", requestId);
                await RaiseNoticeAsync(NoticeTimeout).ConfigureAwait(false);
            }
            finally
            {
                _frameGate.Release();
            }
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            _logger.LogWarning(ex, "处理流式超时失败 requestId={RequestId}", requestId);
        }
    }

    /* ===================================================================== */
    /* 视图映射与事件投递                                                     */
    /* ===================================================================== */

    /// <summary>
    /// 落库行 → 渲染视图。`IsHistorySeparator` **必须**经
    /// <see cref="ProtocolConstants.IsHistorySeparator"/> 判定（C-5 / FR-W-SYNC-8）。
    /// </summary>
    private static ChatMessageView ToView(
        ChatMessageRecord record,
        string? interactionItemName = null,
        string? interactionItemIcon = null,
        bool interactionFailed = false)
        => new(
            record.MessageId,
            record.Role,
            record.ContentType,
            record.Content,
            record.Status,
            record.Timestamp,
            record.ErrorCode,
            interactionItemName,
            interactionItemIcon,
            interactionFailed,
            ProtocolConstants.IsHistorySeparator(record.Content),
            record.AttachmentPaths);

    private async Task NotifyBotReplyAsync(ChatReplyStreamPayloadDto payload, ChatMessageView first)
    {
        var greeting = string.Equals(payload.MessageKind, "greeting", StringComparison.Ordinal);
        var category = greeting ? NotificationCategory.Greeting : NotificationCategory.Chat;
        var title = I18n.T(greeting ? "notification.greeting.title" : "notification.chat.title");

        try
        {
            await _dispatcher.InvokeAsync(() =>
            {
                // FR-W-NOTI-4：带上 messageId，点击后可定位到该条消息。
                _notifications.Notify(category, title, first.Content,
                    string.IsNullOrWhiteSpace(payload.MessageId) ? first.MessageId : payload.MessageId);
            }).ConfigureAwait(false);
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            _logger.LogWarning(ex, "回复通知投递失败 messageId={MessageId}", first.MessageId);
        }
    }

    private Task RaiseTypingAsync(ChatTypingState state)
    {
        lock (_stateGate)
        {
            _typing = state;
        }

        return RaiseAsync(() => TypingChanged?.Invoke(this, state));
    }

    private Task RaiseAsync(Action action) => _dispatcher.InvokeAsync(action);

    private Task RaiseMessageChangedAsync(ChatMessageView view)
        => RaiseAsync(() => MessageChanged?.Invoke(this, view));

    private Task RaiseMessageRemovedAsync(string messageId)
        => RaiseAsync(() => MessageRemoved?.Invoke(this, messageId));

    private Task RaiseNoticeAsync(string i18nKey)
        => RaiseAsync(() => NoticeRaised?.Invoke(this, i18nKey));

    /// <summary>按主键重读并投递一次 <see cref="MessageChanged"/>（行不存在时静默跳过）。</summary>
    private async Task RaiseRowAsync(string messageId)
    {
        var row = await _repository.GetMessageAsync(messageId).ConfigureAwait(false);
        if (row is null)
        {
            return;
        }

        await RaiseMessageChangedAsync(ToView(row)).ConfigureAwait(false);
    }

    /// <inheritdoc />
    public void Dispose()
    {
        if (_disposed)
        {
            return;
        }

        _disposed = true;

        _wss.ConnectionChanged -= OnConnectionChanged;
        _wss.FrameReceived -= OnFrameReceived;

        _timeoutWatch.Dispose();
        _frameGate.Dispose();
    }
}
