using Microsoft.Extensions.Logging;
using TKSDesktop.App;
using TKSDesktop.Contracts;
using TKSDesktop.Contracts.Dtos;
using TKSDesktop.Core.Services.Delivery;
using TKSDesktop.Core.Services.Ports;

namespace TKSDesktop.Core.Services.Chat;

public sealed partial class ChatService
{
    /* ===================================================================== */
    /* WS 帧派发                                                              */
    /* ===================================================================== */

    private void OnFrameReceived(object? sender, WsServerFrame frame) => _ = DispatchFrameAsync(frame);

    /// <summary>帧派发串行化；单个帧解析失败不得影响后续帧（NFR-W-12）。</summary>
    private async Task DispatchFrameAsync(WsServerFrame frame)
    {
        try
        {
            await _frameGate.WaitAsync().ConfigureAwait(false);
            try
            {
                switch (frame)
                {
                    case WsEchoFrame echo:
                        await HandleEchoAsync(echo).ConfigureAwait(false);
                        break;
                    case WsQueuedFrame queued:
                        await HandleQueuedAsync(queued).ConfigureAwait(false);
                        break;
                    case WsTypingFrame typing:
                        await HandleTypingAsync(typing).ConfigureAwait(false);
                        break;
                    case WsReplyStreamFrame reply:
                        await HandleReplyStreamAsync(reply).ConfigureAwait(false);
                        break;
                    case WsBotErrorFrame error:
                        await HandleBotErrorAsync(error).ConfigureAwait(false);
                        break;
                    default:
                        // 其余帧（pong / memory.fact.created / 积分等级等）由各自的订阅方处理。
                        break;
                }
            }
            finally
            {
                _frameGate.Release();
            }
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            _logger.LogWarning(ex, "处理 WS 帧失败 frame={Frame}", frame.GetType().Name);
        }
    }

    /// <summary>`chat.message.echo`：多设备回声，按 <c>requestId</c> 幂等（EDGE-W-4 / FR-W-CHAT-2）。</summary>
    private async Task HandleEchoAsync(WsEchoFrame echo)
    {
        var requestId = echo.RequestId;
        if (string.IsNullOrWhiteSpace(requestId))
        {
            return;
        }

        var payload = echo.Payload;

        // EDGE-W-4：自己发的消息会收到**自己的**回声 —— 必须跳过，否则重复上屏。
        if (IsOwnEcho(payload.OriginDeviceId))
        {
            _logger.LogDebug("收到本机回声，已跳过 requestId={RequestId}", requestId);
            return;
        }

        var messageId = string.IsNullOrWhiteSpace(payload.ClientMessageId) ? requestId : payload.ClientMessageId;
        if (await IsLocallyDeletedAsync(messageId).ConfigureAwait(false))
        {
            return;
        }

        var existing = await _repository.GetMessageAsync(messageId).ConfigureAwait(false);
        if (existing is not null)
        {
            // 幂等：同一 requestId 只保留一条；仍在 sending 时补一次终态（其它设备已确认送达）。
            if (string.Equals(existing.Status, ProtocolConstants.StatusSending, StringComparison.Ordinal))
            {
                await _repository
                    .UpdateMessageStatusAsync(messageId, ProtocolConstants.StatusSent, null)
                    .ConfigureAwait(false);
                await RaiseRowAsync(messageId).ConfigureAwait(false);
            }

            await RestoreEchoImagesQuietlyAsync(requestId, messageId, payload.ImageCount).ConfigureAwait(false);

            return;
        }

        var hasImages = payload.ImageCount > 0;
        var record = new ChatMessageRecord(
            messageId,
            "user",
            hasImages ? (string.IsNullOrWhiteSpace(payload.Content) ? "image" : "mixed") : "text",
            hasImages && string.IsNullOrWhiteSpace(payload.Content) ? ProtocolConstants.ImagePlaceholder : payload.Content ?? string.Empty,
            ProtocolConstants.StatusSent,
            payload.Timestamp > 0 ? payload.Timestamp : NowMs,
            MessageType: hasImages ? "image" : "text");

        await _repository.UpsertMessageAsync(record).ConfigureAwait(false);
        await RaiseMessageChangedAsync(ToView(record)).ConfigureAwait(false);

        await RestoreEchoImagesQuietlyAsync(requestId, messageId, payload.ImageCount).ConfigureAwait(false);

        _logger.LogInformation("已入库其它设备的回声 requestId={RequestId} images={ImageCount}", requestId, payload.ImageCount);
    }

    private async Task RestoreEchoImagesQuietlyAsync(string requestId, string messageId, int imageCount)
    {
        if (imageCount < 1 || _imageRestorer is null) return;
        try
        {
            await _imageRestorer.RestoreEchoImagesAsync(requestId, messageId, imageCount).ConfigureAwait(false);
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            _logger.LogWarning(ex, "回声图片补拉失败 requestId={RequestId}", requestId);
        }
    }

    /// <summary>`chat.queued`（FR-W-CHAT-15 / EDGE-W-17）：窗口秒数**必须**取服务端下发值。</summary>
    private Task HandleQueuedAsync(WsQueuedFrame queued)
    {
        string? stage;
        lock (_stateGate)
        {
            stage = _typing.Stage;
        }

        var state = new ChatTypingState(Typing: true, Stage: stage, DebounceWindowSec: queued.Payload.DebounceWindowSec);
        return RaiseTypingAsync(state);
    }

    /// <summary>`chat.typing`（FR-W-CHAT-14）：<c>stage</c> 原样透传，无值时 <c>null</c>。</summary>
    private Task HandleTypingAsync(WsTypingFrame typing)
    {
        var payload = typing.Payload;
        return RaiseTypingAsync(new ChatTypingState(payload.Typing, payload.Stage, null));
    }

    /// <summary>`chat.reply.stream`（FR-W-CHAT-5/7/8）。</summary>
    private async Task HandleReplyStreamAsync(WsReplyStreamFrame reply)
    {
        var requestId = reply.RequestId;
        if (string.IsNullOrWhiteSpace(requestId))
        {
            var payload = reply.Payload;
            if (payload.Done && payload.MessageKind is ("proactive" or "greeting")
                && payload.RequestIds is null or { Count: 0 } && !string.IsNullOrWhiteSpace(payload.MessageId))
            {
                var content = HistoryText.StripTimestampPrefix(payload.FinalContent ?? string.Empty);
                var written = await PersistBotReplyAsync(payload.MessageId, content,
                    payload.Timestamp is > 0 ? payload.Timestamp.Value : NowMs, payload).ConfigureAwait(false);
                if (written.Count > 0)
                {
                    await NotifyBotReplyAsync(payload, written[0]).ConfigureAwait(false);
                }
            }
            return;
        }

        if (!reply.Payload.Done)
        {
            await AppendDeltaAsync(requestId, reply.Payload).ConfigureAwait(false);
            return;
        }

        await FinishStreamAsync(requestId, reply.Payload).ConfigureAwait(false);
    }

    /// <summary>流式增量：首个非空 delta 建占位，之后就地 UPDATE（FR-W-CHAT-5/8）。</summary>
    private async Task AppendDeltaAsync(string requestId, ChatReplyStreamPayloadDto payload)
    {
        var pendingId = StreamingAccumulator.PendingMessageId(requestId);
        var hadEntry = _streaming.Contains(requestId);
        if (!hadEntry && await IsLocallyDeletedAsync(pendingId).ConfigureAwait(false))
        {
            return;
        }

        // Append 对空 / 全空白 delta 返回 false 且不建条目 —— 不得为空白建占位。
        var created = _streaming.Append(requestId, payload.Delta, payload.ContentType, payload.ModelProvider);
        if (!created && !hadEntry)
        {
            return;
        }

        var entry = _streaming.Get(requestId);
        if (entry is null)
        {
            return;
        }

        if (created)
        {
            _streamingStartedAt[requestId] = NowMs;
        }

        var timestamp = _streamingStartedAt.TryGetValue(requestId, out var startedAt) ? startedAt : NowMs;

        var record = new ChatMessageRecord(
            pendingId,
            "bot",
            entry.ContentType,
            entry.Content,
            ProtocolConstants.StatusStreaming,
            timestamp,
            ModelProvider: entry.ModelProvider);

        await _repository.UpsertMessageAsync(record).ConfigureAwait(false);
        await RaiseMessageChangedAsync(ToView(record)).ConfigureAwait(false);

        // FR-W-CHAT-8：每收到一个 delta 重置 150s 计时。
        _timeoutWatch.Arm(requestId);
    }

    private async Task FinishStreamAsync(string requestId, ChatReplyStreamPayloadDto payload)
    {
        var entry = _streaming.Complete(requestId);
        _timeoutWatch.Disarm(requestId);
        _streamingStartedAt.Remove(requestId);

        // ① 删除流式占位（占位主键是 pending_{requestId}，与服务端正式 messageId 不同）。
        var pendingId = StreamingAccumulator.PendingMessageId(requestId);
        if (await _repository.GetMessageAsync(pendingId).ConfigureAwait(false) is not null)
        {
            _ = await _repository.DeleteMessageAsync(pendingId).ConfigureAwait(false);
            await RaiseMessageRemovedAsync(pendingId).ConfigureAwait(false);
        }

        // ② FR-W-CHAT-7：一次回复可能对应多条被防抖合并的用户消息 —— 按服务端下发的 requestIds 批量置 sent。
        IReadOnlyList<string> requestIds = payload.RequestIds is { Count: > 0 } ids ? ids : [requestId];
        foreach (var id in requestIds)
        {
            if (string.IsNullOrWhiteSpace(id))
            {
                continue;
            }

            var row = await _repository.GetMessageAsync(id).ConfigureAwait(false);
            if (row is null || !row.IsUser
                || string.Equals(row.Status, ProtocolConstants.StatusSent, StringComparison.Ordinal))
            {
                continue;
            }

            await _repository
                .UpdateMessageStatusAsync(id, ProtocolConstants.StatusSent, null)
                .ConfigureAwait(false);
            await RaiseRowAsync(id).ConfigureAwait(false);
        }

        // ③ 最终内容：优先 finalContent（服务端已清洗并剥离 [[TIMER:...]]），缺失时回退到累积 delta。
        var finalContent = HistoryText.StripTimestampPrefix(
            string.IsNullOrWhiteSpace(payload.FinalContent) ? entry?.Content ?? string.Empty : payload.FinalContent);
        var finalMessageId = string.IsNullOrWhiteSpace(payload.MessageId)
            ? string.Create(CultureInfo.InvariantCulture, $"bot_{requestId}")
            : payload.MessageId;
        var timestamp = payload.Timestamp is { } ts && ts > 0 ? ts : NowMs;

        var written = await PersistBotReplyAsync(finalMessageId, finalContent, timestamp, payload).ConfigureAwait(false);

        if (finalContent.Trim().Length == 0)
        {
            // FR-W-CHAT-10：空内容不得落库（服务端已做重采样与占位兜底，这里只是兜底）。
            _logger.LogWarning("收到空 Bot 回复，已丢弃 requestId={RequestId}", requestId);
            await RaiseNoticeAsync(NoticeEmptyReply).ConfigureAwait(false);
        }

        // ④ FR-W-REM-1：只消费服务端已解析的 timerInstruction。
        if (payload.TimerInstruction is not null)
        {
            await _reminders.ScheduleAsync(requestIds, payload.TimerInstruction).ConfigureAwait(false);
        }

        await RaiseTypingAsync(new ChatTypingState(false, null, null)).ConfigureAwait(false);

        // ⑤ FR-W-NOTI-1：仅在本次**首次**落库时通知，避免三路到达重复弹（EDGE-W-21）。
        if (written.Count > 0)
        {
            await NotifyBotReplyAsync(payload, written[0]).ConfigureAwait(false);
        }
    }

    /// <summary>
    /// 落库 Bot 回复（FR-W-CHAT-6 / FR-W-SYNC-5）：**唯一**拆分实现 <see cref="MessageSplitter"/>，
    /// 主键 <c>{{messageId}}_{{index}}</c>，并用 <c>delivered_bot_messages</c> 做三路去重（FR-W-INT-12 / EDGE-W-21）。
    /// </summary>
    private async Task<IReadOnlyList<ChatMessageView>> PersistBotReplyAsync(
        string finalMessageId,
        string content,
        long timestamp,
        ChatReplyStreamPayloadDto payload)
    {
        if (await IsLocallyDeletedAsync(finalMessageId).ConfigureAwait(false))
        {
            return [];
        }

        var segments = MessageSplitter.Split(finalMessageId, content, timestamp);
        if (segments.Count == 0)
        {
            return [];
        }

        var contentType = ResolveBotContentType(payload);
        var interactionFailed = IsInteractionFailed(payload);

        var views = new List<ChatMessageView>(segments.Count);
        var delivered = new List<string>(segments.Count);

        foreach (var segment in segments)
        {
            if (await IsLocallyDeletedAsync(segment.MessageId).ConfigureAwait(false))
            {
                continue;
            }

            // 三路去重：已投递过的拆分后 messageId 必须跳过（WS / HTTP reply / 历史补拉）。
            if (await _repository.IsDeliveredAsync(segment.MessageId).ConfigureAwait(false))
            {
                _logger.LogDebug("Bot 消息片段已投递，跳过 messageId={MessageId}", segment.MessageId);
                continue;
            }

            var record = new ChatMessageRecord(
                segment.MessageId,
                "bot",
                contentType,
                segment.Content,
                ProtocolConstants.StatusReceived,
                segment.Timestamp,
                ModelProvider: payload.ModelProvider);

            await _repository.UpsertMessageAsync(record).ConfigureAwait(false);
            delivered.Add(segment.MessageId);

            var view = ToView(record, payload.InteractionItemName, payload.InteractionItemIcon, interactionFailed);
            views.Add(view);
            await RaiseMessageChangedAsync(view).ConfigureAwait(false);
        }

        if (delivered.Count > 0)
        {
            await _repository.MarkDeliveredAsync(delivered).ConfigureAwait(false);
        }

        return views;
    }

    /// <summary>`bot.error`：置 <c>error</c> + 落 <c>bot_notifications</c> + 错误类通知（§5.3.2）。</summary>
    private async Task HandleBotErrorAsync(WsBotErrorFrame error)
    {
        var payload = error.Payload;
        var code = string.IsNullOrWhiteSpace(payload.ErrorCode) ? ErrorCatalog.InternalError : payload.ErrorCode;
        var timestamp = payload.Timestamp > 0 ? payload.Timestamp : NowMs;

        IReadOnlyList<string> requestIds = payload.RequestIds is { Count: > 0 } ids
            ? ids
            : string.IsNullOrWhiteSpace(error.RequestId) ? Array.Empty<string>() : [error.RequestId];

        foreach (var requestId in requestIds)
        {
            if (string.IsNullOrWhiteSpace(requestId))
            {
                continue;
            }

            // 释放该请求的流式在途状态并删除半截占位（错误后不会再有 done 帧）。
            _ = _streaming.Remove(requestId);
            _timeoutWatch.Disarm(requestId);
            _streamingStartedAt.Remove(requestId);

            var pendingId = StreamingAccumulator.PendingMessageId(requestId);
            if (await _repository.GetMessageAsync(pendingId).ConfigureAwait(false) is not null)
            {
                _ = await _repository.DeleteMessageAsync(pendingId).ConfigureAwait(false);
                await RaiseMessageRemovedAsync(pendingId).ConfigureAwait(false);
            }

            _ = await _repository
                .UpdateMessageStatusAsync(requestId, ProtocolConstants.StatusError, ProtocolConstants.ChatRecoveryCode(payload.RecoveryAction, code))
                .ConfigureAwait(false);
            await RaiseRowAsync(requestId).ConfigureAwait(false);
        }

        await _repository
            .InsertBotNotificationAsync(code, payload.Message ?? string.Empty, timestamp)
            .ConfigureAwait(false);

        await RaiseTypingAsync(new ChatTypingState(false, null, null)).ConfigureAwait(false);

        // FR-W-NOTI-1：错误类走独立通知渠道（语义 ID 1004）。
        var title = I18n.T("notification.error.title");
        var body = string.IsNullOrWhiteSpace(payload.Message) ? I18n.T(ErrorCatalog.I18nKeyOf(code)) : payload.Message;

        _logger.LogWarning("服务端错误 code={Code} requestIds={RequestIds}", code, string.Join(",", requestIds));

        try
        {
            await _dispatcher.InvokeAsync(() =>
            {
                _notifications.Notify(NotificationCategory.Error, title, body);
            }).ConfigureAwait(false);
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            _logger.LogWarning(ex, "错误通知投递失败 code={Code}", code);
        }
    }

    /* ===================================================================== */
    /* 帧解析与回声判定辅助                                                   */
    /* ===================================================================== */

    /// <summary>
    /// FR-W-SYNC-11：`messageKind ∈ {{interaction, interaction_failed}}` 或 <c>contentType == "interaction"</c>
    /// 的回复按互动落库（<c>content_type = 'interaction'</c>，重启后据此恢复互动气泡）。
    /// </summary>
    private static string ResolveBotContentType(ChatReplyStreamPayloadDto payload)
    {
        if (string.Equals(payload.ContentType, "interaction", StringComparison.Ordinal))
        {
            return "interaction";
        }

        if (string.Equals(payload.MessageKind, "interaction", StringComparison.Ordinal)
            || string.Equals(payload.MessageKind, "interaction_failed", StringComparison.Ordinal))
        {
            return "interaction";
        }

        return payload.ContentType switch
        {
            "text" or "image" or "mixed" => payload.ContentType,
            _ => "text",
        };
    }

    private static bool IsInteractionFailed(ChatReplyStreamPayloadDto payload)
        => string.Equals(payload.MessageKind, "interaction_failed", StringComparison.Ordinal)
           || payload.InteractionFailed == true;

    private bool IsOwnEcho(string? originDeviceId)
    {
        if (string.IsNullOrWhiteSpace(originDeviceId))
        {
            return false;
        }

        var local = LocalDeviceId();
        return local is not null && string.Equals(local, originDeviceId, StringComparison.Ordinal);
    }

    private string? LocalDeviceId()
    {
        if (_deviceId is not null)
        {
            return _deviceId;
        }

        try
        {
            // 只经窄接口取 deviceId（**不得**依赖 Core.Auth 的具体类）。
            _deviceId = _auth?.DeviceId;
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            _logger.LogDebug("读取本机 deviceId 失败（回声比对降级）: {Error}", ex.Message);
        }

        return _deviceId;
    }
}
