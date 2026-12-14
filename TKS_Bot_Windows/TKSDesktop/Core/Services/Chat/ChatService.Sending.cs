using Microsoft.Extensions.Logging;
using TKSDesktop.Contracts;
using TKSDesktop.Contracts.Dtos;
using TKSDesktop.Core.Services.Delivery;
using TKSDesktop.Core.Services.Ports;

namespace TKSDesktop.Core.Services.Chat;

public sealed partial class ChatService
{
    /* ===================================================================== */
    /* 发送（FR-W-CHAT-2/3/4）                                                */
    /* ===================================================================== */

    /// <inheritdoc />
    public async Task<SendResult> SendAsync(
        string requestId,
        string? text,
        IReadOnlyList<AttachmentDraft> attachments)
    {
        ArgumentException.ThrowIfNullOrWhiteSpace(requestId);
        ArgumentNullException.ThrowIfNull(attachments);

        // FR-W-CHAT-4 / EDGE-W-6：未连接**禁止**发送（不做离线队列），且必须让 UI 可见。
        if (!_wss.IsConnected)
        {
            _logger.LogInformation("未连接，已拒绝发送 requestId={RequestId}", requestId);
            await RaiseNoticeAsync(NoticeNotConnected).ConfigureAwait(false);
            return new SendResult(false, null, NoticeNotConnected);
        }

        var content = (text ?? string.Empty).Trim();
        if (ProtocolConstants.ChatInputTooLong(content))
            return new SendResult(false, "INPUT_TOO_LONG", "error.server.INPUT_TOO_LONG");
        if (content.Length == 0 && attachments.Count == 0)
        {
            // 文本为空且无附件 → 本地先拒绝，避免服务端 EMPTY_MESSAGE 往返。
            var i18nKey = ErrorCatalog.I18nKeyOf(ErrorCatalog.EmptyMessage);
            await RaiseNoticeAsync(i18nKey).ConfigureAwait(false);
            return new SendResult(false, ErrorCatalog.EmptyMessage, i18nKey);
        }

        // FR-W-CHAT-3：乐观入库（status=sending），requestId 即本地主键。
        var record = BuildUserRecord(requestId, content, attachments.Count > 0, ProtocolConstants.StatusSending, null);
        await _repository.UpsertMessageAsync(record).ConfigureAwait(false);

        if (_attachments is not null && attachments.Count > 0)
        {
            // FR-W-IMG-6：把草稿附件挂到真实消息上（失败不影响发送本身）。
            var bound = await TryBindAttachmentsAsync(requestId, attachments).ConfigureAwait(false);
            if (bound)
            {
                record = record with { AttachmentPaths = [.. attachments.Select(static a => a.LocalPath)] };
            }
        }

        await RaiseMessageChangedAsync(ToView(record)).ConfigureAwait(false);

        var images = BuildImages(attachments.Select(static a => (a.LocalPath, (string?)a.MimeType)));
        var enqueued = _wss.SendChatMessage(
            requestId,
            content.Length == 0 ? null : content,
            images.Count == 0 ? null : images);

        return await CompleteSendAsync(requestId, enqueued).ConfigureAwait(false);
    }

    public async Task<SendResult> SendFallbackAsync(string requestId, string text)
    {
        if (_rest is null || State.Status != ConnectionStatus.Degraded || string.IsNullOrWhiteSpace(text))
        {
            return new(false, null, NoticeNotConnected);
        }

        var row = BuildUserRecord(requestId, text.Trim(), false, ProtocolConstants.StatusSending, null);
        if (ProtocolConstants.ChatInputTooLong(text.Trim()))
            return new(false, "INPUT_TOO_LONG", "error.server.INPUT_TOO_LONG");
        await _repository.UpsertMessageAsync(row).ConfigureAwait(false);
        await RaiseMessageChangedAsync(ToView(row)).ConfigureAwait(false);
        var result = await _rest.SendChatAsync(new RestChatRequestDto
        {
            RequestId = requestId,
            ConversationId = ProtocolConstants.DefaultSessionId,
            Message = text.Trim(),
            Stream = false,
        }).ConfigureAwait(false);
        var status = result.Success ? ProtocolConstants.StatusSent : ProtocolConstants.StatusError;
        var errorCode = ProtocolConstants.ChatRecoveryCode(result.Value?.RecoveryAction, result.ErrorCode ?? "SEND_FAILED");
        await _repository.UpdateMessageStatusAsync(requestId, status, result.Success ? null : errorCode).ConfigureAwait(false);
        await RaiseMessageChangedAsync(ToView(row with { Status = status, ErrorCode = result.Success ? null : errorCode })).ConfigureAwait(false);
        if (!result.Success || result.Value is null)
        {
            return new(false, result.ErrorCode, result.I18nKey);
        }

        var data = result.Value;
        var finalId = string.IsNullOrWhiteSpace(data.MessageId) ? "rest_" + requestId : data.MessageId;
        if (!await IsLocallyDeletedAsync(finalId).ConfigureAwait(false))
        {
            foreach (var segment in MessageSplitter.Split(finalId, data.Reply, NowMs))
            {
                if (await IsLocallyDeletedAsync(segment.MessageId).ConfigureAwait(false))
                {
                    continue;
                }

                var bot = new ChatMessageRecord(segment.MessageId, "bot", "text", segment.Content,
                    ProtocolConstants.StatusReceived, segment.Timestamp);
                await _repository.UpsertMessageAsync(bot).ConfigureAwait(false);
                await RaiseMessageChangedAsync(ToView(bot)).ConfigureAwait(false);
            }
        }

        if (data.TimerInstruction is { } timer)
        {
            await _reminders.ScheduleAsync([requestId], timer).ConfigureAwait(false);
        }

        return new(true, null, null);
    }

    /// <inheritdoc />
    /// <remarks>FR-W-CHAT-11：**复用同一 requestId**（本地主键 = WS 顶层 requestId = 幂等键），
    /// 因此服务端侧不会产生第二条消息。</remarks>
    public async Task<SendResult> RetryAsync(string messageId)
    {
        ArgumentException.ThrowIfNullOrWhiteSpace(messageId);

        var row = await _repository.GetMessageAsync(messageId).ConfigureAwait(false);
        if (row is null || !row.IsUser
            || !string.Equals(row.Status, ProtocolConstants.StatusError, StringComparison.Ordinal))
        {
            // 只有「失败的用户消息」可重发；其余情况不猜、不重发。
            _logger.LogWarning("不可重发 messageId={MessageId}（不存在 / 非用户消息 / 非失败态）", messageId);
            return new SendResult(false, null, ErrorCatalog.UnknownI18nKey);
        }

        if (!_wss.IsConnected)
        {
            await RaiseNoticeAsync(NoticeNotConnected).ConfigureAwait(false);
            return new SendResult(false, null, NoticeNotConnected);
        }

        if (row.ErrorCode is "EDIT_INPUT" or "POLL_STATUS")
            return new SendResult(false, row.ErrorCode, "error.server.INPUT_TOO_LONG");
        if (row.ErrorCode == "RESEND_NEW_REQUEST")
        {
            var drafts = new List<AttachmentDraft>();
            foreach (var path in row.AttachmentPaths)
            {
                if (_media is null) return new SendResult(false, null, ErrorCatalog.UnknownI18nKey);
                var imported = await _media.AddFromFileAsync(path).ConfigureAwait(false);
                if (!imported.Success || imported.Draft is null) return new SendResult(false, null, imported.ErrorI18nKey);
                drafts.Add(imported.Draft);
            }
            return await SendAsync(Guid.NewGuid().ToString("N"), row.Content, drafts).ConfigureAwait(false);
        }

        await _repository
            .UpdateMessageStatusAsync(messageId, ProtocolConstants.StatusSending, null)
            .ConfigureAwait(false);
        await RaiseRowAsync(messageId).ConfigureAwait(false);

        var images = BuildImages(row.AttachmentPaths.Select(static p => (p, (string?)null)));
        var enqueued = _wss.SendChatMessage(
            messageId,
            row.Content.Length == 0 ? null : row.Content,
            images.Count == 0 ? null : images);

        return await CompleteSendAsync(messageId, enqueued).ConfigureAwait(false);
    }

    /* ===================================================================== */
    /* 互动投递（IInteractionDelivery）                                       */
    /* ===================================================================== */

    /// <summary>`done=true` 收尾（§10.3）：删占位 → 批量送达 → 拆分落库 → 排程提醒 → 通知。</summary>
    public async Task BeginAsync(string requestId, string itemId, string? text)
    {
        await _repository.UpsertMessageAsync(new ChatMessageRecord(requestId, "user", "interaction",
            string.IsNullOrWhiteSpace(text) ? itemId : text, ProtocolConstants.StatusSending, NowMs)).ConfigureAwait(false);
        await RaiseRowAsync(requestId).ConfigureAwait(false);
        await RaiseTypingAsync(new ChatTypingState(true, "interaction_merge", null)).ConfigureAwait(false);
    }

    public async Task CompleteAsync(string requestId, InteractionSendDataDto? response, bool success, string? errorCode)
    {
        await _frameGate.WaitAsync().ConfigureAwait(false);
        try
        {
            if (!success && response?.RecoveryAction == "resend_new_request")
            {
                await HandleBotErrorAsync(new(requestId, new()
                {
                    ErrorCode = errorCode,
                    Message = response.MessageText,
                    RequestIds = response.RequestIds ?? response.MergedRequestIds,
                    RecoveryAction = response.RecoveryAction
                })).ConfigureAwait(false);
                return;
            }
            var existing = await _repository.GetMessageAsync(requestId).ConfigureAwait(false);
            // A successful WS response can precede a lost HTTP response.
            if (success || existing?.Status != ProtocolConstants.StatusSent)
                await _repository.UpdateMessageStatusAsync(requestId,
                    success ? ProtocolConstants.StatusSent : ProtocolConstants.StatusError, errorCode).ConfigureAwait(false);
            await RaiseRowAsync(requestId).ConfigureAwait(false);
            var ids = (response?.MergedRequestIds ?? []).Append(requestId).Distinct(StringComparer.Ordinal).ToList();
            if (response is not null && (!string.IsNullOrWhiteSpace(response.MessageId) || ids.Count > 1))
            {
                var payload = new ChatReplyStreamPayloadDto
                {
                    Done = true,
                    MessageId = response.MessageId,
                    FinalContent = response.Reply ?? response.FallbackText,
                    RequestIds = success ? ids : response.MergedRequestIds ?? [],
                    MessageKind = success ? "interaction" : "interaction_failed",
                    InteractionItemName = response.Item?.Name,
                    InteractionItemIcon = response.Item?.Icon,
                    InteractionFailed = !success,
                    TimerInstruction = response.TimerInstruction,
                };
                await FinishStreamAsync(requestId, payload).ConfigureAwait(false);
            }
            await RaiseTypingAsync(new ChatTypingState(false, null, null)).ConfigureAwait(false);
        }
        finally
        {
            _frameGate.Release();
        }
    }

    /* ===================================================================== */
    /* 本地操作（FR-W-CHAT-12/17）                                            */
    /* ===================================================================== */

    /// <inheritdoc />
    public async Task DeleteLocalAsync(string messageId)
    {
        ArgumentException.ThrowIfNullOrWhiteSpace(messageId);

        var requestId = messageId.StartsWith("interaction_user_", StringComparison.Ordinal)
            ? messageId["interaction_user_".Length..]
            : messageId.StartsWith("pending_", StringComparison.Ordinal)
                ? messageId["pending_".Length..]
                : messageId;
        var pendingId = StreamingAccumulator.PendingMessageId(requestId);

        if (_repository is IHistoryCheckpointPort checkpoints)
        {
            var scope = CurrentHistoryScope;
            var tombstoneKey = string.IsNullOrEmpty(scope)
                ? "local:deleted:" + messageId
                : $"{scope}:deleted:{messageId}";
            await checkpoints.SetHistoryStateAsync(tombstoneKey, "1").ConfigureAwait(false);

            if (!string.IsNullOrEmpty(scope))
            {
                await checkpoints.DeleteHistoryStateAsync($"{scope}:image:{messageId}").ConfigureAwait(false);
            }

            await checkpoints.DeleteHistoryStateAsync("local:image:" + messageId).ConfigureAwait(false);
        }

        bool resetTyping;
        await _frameGate.WaitAsync().ConfigureAwait(false);
        try
        {
            _timeoutWatch.Disarm(requestId);
            _ = _streaming.Complete(requestId);
            _streamingStartedAt.Remove(requestId);
            resetTyping = _streaming.Count == 0;
        }
        finally
        {
            _frameGate.Release();
        }

        if (resetTyping)
        {
            await RaiseTypingAsync(new ChatTypingState(false, null, null)).ConfigureAwait(false);
        }

        // 保留磁盘附件原文件以防草稿框正在使用，仅删除数据库消息行与级联附件元数据。
        _ = await _repository.DeleteMessageAsync(messageId).ConfigureAwait(false);
        var deletedPending = !string.Equals(pendingId, messageId, StringComparison.Ordinal)
            && await _repository.DeleteMessageAsync(pendingId).ConfigureAwait(false);

        await RaiseMessageRemovedAsync(messageId).ConfigureAwait(false);
        if (deletedPending)
        {
            await RaiseMessageRemovedAsync(pendingId).ConfigureAwait(false);
        }

        _logger.LogInformation("已删除本地消息 messageId={MessageId}", messageId);
    }

    /// <inheritdoc />
    /// <remarks>FR-W-CHAT-12 / 陷阱 10：**必须**推进游标（<c>advanceCursor: true</c>），
    /// 否则清空后 <c>since = max(本地最大 timestamp, 游标)</c> 退化为 0，历史立刻被回灌。</remarks>
    public async Task ClearLocalConversationAsync()
    {
        _timeoutWatch.DisarmAll();
        _ = _streaming.Clear();
        _streamingStartedAt.Clear();

        var deleted = await _repository.ClearConversationAsync(advanceCursor: true).ConfigureAwait(false);
        await RaiseTypingAsync(new ChatTypingState(false, null, null)).ConfigureAwait(false);
        await RaiseAsync(() => ConversationCleared?.Invoke(this, EventArgs.Empty)).ConfigureAwait(false);

        _logger.LogInformation("已清空本地会话并推进游标 deletedMessages={Deleted}", deleted);
    }

    /// <inheritdoc />
    public async Task<IReadOnlyList<ChatMessageView>> SearchAsync(string term, int limit)
    {
        if (string.IsNullOrWhiteSpace(term))
        {
            return [];
        }

        // FR-W-CHAT-17：分词器路由（trigram / LIKE 回退）由仓储实现，这里只透传。
        var safeLimit = limit <= 0 ? ProtocolConstants.LocalFirstPageSize : limit;
        var rows = await _repository.SearchMessagesAsync(term, safeLimit).ConfigureAwait(false);

        var views = new List<ChatMessageView>(rows.Count);
        foreach (var row in rows)
        {
            views.Add(ToView(row));
        }

        return views;
    }

    /// <summary>
    /// FR-W-NOTI-4：请求 UI 滚动定位到某条消息（点击通知后）。
    /// 通知激活的解析在平台层，本方法供其回调（事件投递经 <see cref="IUiDispatcher"/>）。
    /// </summary>
    public Task RequestScrollTo(string messageId)
    {
        ArgumentException.ThrowIfNullOrWhiteSpace(messageId);
        return RaiseAsync(() => ScrollToMessageRequested?.Invoke(this, messageId));
    }

    /* ===================================================================== */
    /* 发送辅助                                                               */
    /* ===================================================================== */

    private async Task<SendResult> CompleteSendAsync(string requestId, bool enqueued)
    {
        if (enqueued)
        {
            _ = await _repository
                .UpdateMessageStatusAsync(requestId, ProtocolConstants.StatusSent, null)
                .ConfigureAwait(false);
            await RaiseRowAsync(requestId).ConfigureAwait(false);
            return new SendResult(true, null, null);
        }

        // FR-W-CHAT-3：入队失败 → error + SEND_FAILED（可由 RetryAsync 复用同一 requestId 重发）。
        _ = await _repository
            .UpdateMessageStatusAsync(requestId, ProtocolConstants.StatusError, ErrorCatalog.SendFailed)
            .ConfigureAwait(false);
        await RaiseRowAsync(requestId).ConfigureAwait(false);

        _logger.LogWarning("消息入队失败（SEND_FAILED）requestId={RequestId}", requestId);
        return new SendResult(false, ErrorCatalog.SendFailed, ErrorCatalog.I18nKeyOf(ErrorCatalog.SendFailed));
    }

    private static ChatMessageRecord BuildUserRecord(
        string requestId,
        string content,
        bool hasAttachments,
        string status,
        string? errorCode)
    {
        var contentType = hasAttachments ? (content.Length > 0 ? "mixed" : "image") : "text";
        return new ChatMessageRecord(
            requestId,
            "user",
            contentType,
            content,
            status,
            DateTimeOffset.UtcNow.ToUnixTimeMilliseconds(),
            errorCode,
            MessageType: hasAttachments ? "image" : "text");
    }

    private async Task<bool> TryBindAttachmentsAsync(string messageId, IReadOnlyList<AttachmentDraft> attachments)
    {
        var ids = attachments
            .Select(static a => a.AttachmentId)
            .Where(static id => !string.IsNullOrWhiteSpace(id))
            .ToArray();

        if (ids.Length == 0)
        {
            return false;
        }

        try
        {
            await _attachments!.BindAsync(ids, messageId).ConfigureAwait(false);
            return true;
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            _logger.LogWarning(ex, "附件绑定失败 messageId={MessageId}", messageId);
            return false;
        }
    }

    /// <summary>
    /// 把本地图片路径读成 WS 载荷（FR-W-IMG-2：<c>mimeType</c> + <c>dataBase64</c> + 本地 <c>localUri</c>）。
    /// 读取失败的项被跳过并记警告（一张图失败不得让整条消息发不出去）。
    /// </summary>
    private IReadOnlyList<ChatImagePayloadDto> BuildImages(IEnumerable<(string Path, string? MimeType)> items)
    {
        var images = new List<ChatImagePayloadDto>();

        foreach (var (path, mimeType) in items)
        {
            if (string.IsNullOrWhiteSpace(path))
            {
                continue;
            }

            byte[]? bytes = TryReadAllBytes(path);
            if (bytes is null || bytes.Length == 0)
            {
                _logger.LogWarning("附件读取失败，已跳过 file={File}", Path.GetFileName(path));
                continue;
            }

            images.Add(new ChatImagePayloadDto
            {
                MimeType = string.IsNullOrWhiteSpace(mimeType) ? GuessMimeType(path) : mimeType,
                DataBase64 = Convert.ToBase64String(bytes),
                LocalUri = path,
            });
        }

        return images;
    }

    private byte[]? TryReadAllBytes(string path)
    {
        try
        {
            return File.Exists(path) ? File.ReadAllBytes(path) : null;
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or NotSupportedException)
        {
            _logger.LogWarning("读取附件失败 file={File}", Path.GetFileName(path));
            return null;
        }
    }

    /// <summary>按扩展名推断 MIME（草稿未给出 <c>MimeType</c> 时的回退，与服务端 VISION_* 判定集合一致）。</summary>
    private static string GuessMimeType(string path)
        => Path.GetExtension(path).Equals(".png", StringComparison.OrdinalIgnoreCase)
            ? "image/png"
            : "image/jpeg";
}
