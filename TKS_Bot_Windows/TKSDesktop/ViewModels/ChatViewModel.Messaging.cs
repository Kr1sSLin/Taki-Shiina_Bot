using CommunityToolkit.Mvvm.Input;
using TKSDesktop.App;
using TKSDesktop.Contracts;
using TKSDesktop.Core.Services;

namespace TKSDesktop.ViewModels;

public sealed partial class ChatViewModel
{
    /* ---- 发送 / 降级 / 重发 / 本地操作 ---- */

    [RelayCommand]
    private async Task SendFallbackAsync()
    {
        if (!IsDegraded || IsSending || string.IsNullOrWhiteSpace(InputText))
        {
            return;
        }

        if (_media.Drafts.Count > 0)
        {
            ShowNotice(I18n.T("chat.degraded.textOnly"));
            return;
        }

        IsSending = true;
        try
        {
            var result = await _chat.SendFallbackAsync(Guid.NewGuid().ToString("D"), InputText).ConfigureAwait(true);
            if (result.Success)
            {
                InputText = string.Empty;
            }
            else
            {
                ShowNotice(I18n.T(result.I18nKey ?? "error.unknown"));
            }
        }
        finally
        {
            IsSending = false;
        }
    }

    /// <summary>重发（供视图内按钮调用；命令名为 <c>RetryMessageCommand</c>）。</summary>
    [RelayCommand(CanExecute = nameof(CanRetryMessage))]
    private async Task RetryMessageAsync(MessageItemViewModel? item)
    {
        if (item is null || !item.CanRetry)
        {
            return;
        }

        if (item.ErrorCode == "POLL_STATUS")
        {
            await _sync.SyncFullAsync().ConfigureAwait(true);
            return;
        }
        if (item.ErrorCode == "EDIT_INPUT")
        {
            InputText = item.Content;
            foreach (var path in item.Attachments)
                await _media.AddFromFileAsync(path).ConfigureAwait(true);
            await RefreshDraftThumbnailsAsync().ConfigureAwait(true);
            return;
        }
        var result = await _chat.RetryAsync(item.MessageId).ConfigureAwait(true);
        if (!result.Success)
        {
            ShowNotice(I18n.T(result.I18nKey ?? ErrorCatalog.I18nKeyOf(result.ErrorCode)));
        }
    }

    private static bool CanRetryMessage(MessageItemViewModel? item) => item?.CanRetry == true;

    /// <summary>发送当前输入（FR-W-CHAT-1/2/3/4；含附言合并的互动文本）。</summary>
    [RelayCommand]
    private async Task SendAsync()
    {
        if (IsSending || IsOfflineCache)
        {
            return;
        }

        var text = InputText;
        var attachments = _media.Drafts.ToList();
        if (string.IsNullOrWhiteSpace(text) && attachments.Count == 0)
        {
            return;
        }

        IsSending = true;
        try
        {
            // requestId 同时作为本地主键、WS 顶层 requestId 与幂等键（FR-W-CHAT-3）。
            var requestId = Guid.NewGuid().ToString("D");
            var result = await _chat
                .SendAsync(requestId, string.IsNullOrWhiteSpace(text) ? null : text, attachments)
                .ConfigureAwait(true);

            if (result.Success)
            {
                InputText = string.Empty;
                await _media.ClearDraftsAsync().ConfigureAwait(true);
                await RefreshDraftThumbnailsAsync().ConfigureAwait(true);
                return;
            }

            // 失败**不得**静默：给出错误码文案（或服务端下发的 i18n key）。
            ShowNotice(I18n.T(result.I18nKey ?? ErrorCatalog.I18nKeyOf(result.ErrorCode)));
        }
        finally
        {
            IsSending = false;
        }
    }

    /// <summary>重发一条失败的用户消息（**复用同一 requestId** —— FR-W-CHAT-11）。</summary>
    [RelayCommand]
    private async Task RetryAsync(MessageItemViewModel? item)
    {
        if (item is null || !item.CanRetry)
        {
            return;
        }

        var result = await _chat.RetryAsync(item.MessageId).ConfigureAwait(true);
        if (!result.Success)
        {
            ShowNotice(I18n.T(result.I18nKey ?? ErrorCatalog.I18nKeyOf(result.ErrorCode)));
        }
    }

    /// <summary>手动重连或同步（FR-W-CONN-6 / FR-W-DSK-6 的 <c>Ctrl+Shift+R</c>）。</summary>
    [RelayCommand]
    private async Task ReconnectAsync()
    {
        if (IsDisconnected || IsDegraded || _chat.State.Status != ConnectionStatus.Connected)
        {
            await _chat.ReconnectAsync().ConfigureAwait(true);
            await _sync.SyncFullAsync().ConfigureAwait(true);
            ShowNotice(I18n.T("conn.reconnect.ok"));
            return;
        }

        await _sync.SyncIncrementalAsync().ConfigureAwait(true);
    }

    /// <summary>删除一条本地消息（点击或右键删除胶囊即刻执行，无二次确认弹窗）。</summary>
    [RelayCommand]
    private async Task DeleteMessageAsync(MessageItemViewModel? item)
    {
        if (item is null)
        {
            return;
        }

        await _chat.DeleteLocalAsync(item.MessageId).ConfigureAwait(true);
    }

    /// <summary>复制一条消息正文（经事件交由 View 层写入剪贴板）。</summary>
    [RelayCommand]
    private void CopyMessage(MessageItemViewModel? item)
    {
        if (item is null || string.IsNullOrEmpty(item.Content))
        {
            return;
        }

        CopyTextRequested?.Invoke(this, item.Content);
        ShowNotice(I18n.T("common.copied"));
    }

    /// <summary>
    /// 清空本地会话。⚠️ **必须**调 <see cref="Core.Services.IChatService.ClearLocalConversationAsync"/>，
    /// 与设置页共用同一实现（FR-W-CHAT-12）。
    /// </summary>
    [RelayCommand]
    private async Task ClearLocalAsync()
    {
        if (!_prompt.Confirm(I18n.T("chat.clear.confirm")))
        {
            return;
        }

        await _chat.ClearLocalConversationAsync().ConfigureAwait(true);

        await _dispatcher.InvokeAsync(() =>
        {
            _byId.Clear();
            Messages.Clear();
            _loadedCount = 0;
            CanLoadMore = false;
        }).ConfigureAwait(true);

        ShowNotice(I18n.T("chat.clear.done"));
    }

    /* ---- 图片与草稿附件 ---- */

    /// <summary>添加图片（文件对话框由 View 层给出路径 —— FR-W-IMG-1）。</summary>
    public async Task AddImagesAsync(IReadOnlyList<string> sourcePaths, CancellationToken ct = default)
    {
        ArgumentNullException.ThrowIfNull(sourcePaths);
        if (sourcePaths.Count == 0)
        {
            return;
        }

        foreach (var path in sourcePaths)
        {
            var result = await _media.AddFromFileAsync(path, ct).ConfigureAwait(true);
            if (!result.Success)
            {
                // 失败必须可见（类型 / 体积 / 数量上限），不得静默丢弃（FR-W-IMG-2）。
                ShowNotice(I18n.T(result.ErrorI18nKey ?? "image.invalidType"));
                break;
            }
        }

        await RefreshDraftThumbnailsAsync(ct).ConfigureAwait(true);
    }

    /// <summary>
    /// 从剪贴板粘贴图片（<c>Ctrl+V</c> —— FR-W-IMG-8）。
    /// ⚠️ 剪贴板无图时**必须**给出 <c>image.paste.empty</c> 提示，**不得静默**。
    /// </summary>
    public async Task PasteImageAsync(CancellationToken ct = default)
    {
        var result = await _media.AddFromClipboardAsync(ct).ConfigureAwait(true);
        if (!result.Success)
        {
            ShowNotice(I18n.T(result.ErrorI18nKey ?? "image.paste.empty"));
            return;
        }

        await RefreshDraftThumbnailsAsync(ct).ConfigureAwait(true);
    }

    /// <summary>移除一张草稿附件（缩略图上的单张移除按钮 —— FR-W-IMG-3）。</summary>
    [RelayCommand]
    private async Task RemoveDraftAsync(string? localPath)
    {
        if (string.IsNullOrWhiteSpace(localPath))
        {
            return;
        }

        var draft = _media.Drafts.FirstOrDefault(
            d => string.Equals(d.LocalPath, localPath, StringComparison.OrdinalIgnoreCase));

        if (draft is null)
        {
            return;
        }

        await _media.RemoveDraftAsync(draft.AttachmentId).ConfigureAwait(true);
        await RefreshDraftThumbnailsAsync().ConfigureAwait(true);
    }

    private async Task RestoreDraftsAsync(CancellationToken ct)
    {
        await _media.RestoreDraftsAsync(ct).ConfigureAwait(true);
        await RefreshDraftThumbnailsAsync(ct).ConfigureAwait(true);
    }

    private async Task RefreshDraftThumbnailsAsync(CancellationToken ct = default)
    {
        _ = ct;
        var paths = _media.Drafts.Select(static d => d.LocalPath).ToList();

        await _dispatcher.InvokeAsync(() =>
        {
            DraftThumbnails.Clear();
            foreach (var path in paths)
            {
                DraftThumbnails.Add(path);
            }

            RaiseDraftDerived();
        }).ConfigureAwait(true);
    }

    /// <summary>把草稿缩略图集合的显隐同步到 <see cref="HasDrafts"/>。</summary>
    private void RaiseDraftDerived()
    {
        OnPropertyChanged(nameof(HasDrafts));
        OnPropertyChanged(nameof(RemoveDraftText));
    }

    /* ---- 互动 / 托盘 / Emoji 面板 ---- */

    /// <summary>打开互动浮层（右下角「+」；离线缓存态整体禁用 —— FR-W-PROG-4）。</summary>
    [RelayCommand]
    private void OpenInteractionMenu()
    {
        InteractionMenuRequested?.Invoke(this, EventArgs.Empty);
    }

    /// <summary>Esc 收回托盘（FR-W-DSK-6）。</summary>
    [RelayCommand]
    private void HideToTray() => HideToTrayRequested?.Invoke(this, EventArgs.Empty);

    /// <summary>切换 Emoji 面板（**占位推起内容，不用浮层遮盖** —— FR-W-UI-5）。</summary>
    [RelayCommand]
    private void ToggleEmojiPanel() => IsEmojiPanelOpen = !IsEmojiPanelOpen;

    /// <summary>切换 Emoji 分类（分类平铺 —— FR-W-UI-5）。</summary>
    [RelayCommand]
    private void SelectEmojiCategory(string? category) => EmojiCategory = category ?? EmojiCategorySmileysKey;

    partial void OnEmojiCategoryChanged(string value) => FillEmojiPalette();

    /// <summary>
    /// 填充 Emoji 平铺集合（分类平铺 —— FR-W-UI-5）。
    /// ⚠️ emoji 字符本身是**符号数据**而非界面文案，故不属于 i18n 资源层管辖（NFR-W-10 只约束文案）；
    ///    分类**标签**仍全部走 <see cref="I18n"/>。
    /// </summary>
    private void FillEmojiPalette()
    {
        var glyphs = EmojiCategory switch
        {
            EmojiCategoryGesturesKey => GestureGlyphs,
            EmojiCategoryFacesKey => FaceGlyphs,
            EmojiCategoryFoodKey => FoodGlyphs,
            _ => SmileyGlyphs,
        };

        EmojiPalette.Clear();
        foreach (var glyph in glyphs)
        {
            EmojiPalette.Add(glyph);
        }
    }

    /// <summary>把选中的 emoji 插入输入框。</summary>
    [RelayCommand]
    private void InsertEmoji(string? emoji)
    {
        if (string.IsNullOrEmpty(emoji))
        {
            return;
        }

        InputText += emoji;
    }

    /// <summary>表情类 emoji（分类平铺数据）。</summary>
    private static readonly string[] SmileyGlyphs =
    [
        "\U0001F600", "\U0001F603", "\U0001F604", "\U0001F601", "\U0001F606", "\U0001F605",
        "\U0001F602", "\U0001F642", "\U0001F643", "\U0001F609", "\U0001F60A", "\U0001F60D",
        "\U0001F618", "\U0001F617", "\U0001F61A", "\U0001F60B", "\U0001F61B", "\U0001F61C",
    ];

    /// <summary>手势类 emoji。</summary>
    private static readonly string[] GestureGlyphs =
    [
        "\U0001F44D", "\U0001F44E", "\U0001F44C", "\U0001F44F", "\U0001F64C", "\U0001F450",
        "\U0001F91D", "\U0001F64F", "\U0001F4AA", "\U0000270C", "\U0001F44B", "\U0001F91F",
        "\U0001F440", "\U0001F441",
    ];

    /// <summary>面孔 / 熊猫类 emoji。</summary>
    private static readonly string[] FaceGlyphs =
    [
        "\U0001F43C", "\U0001F43E", "\U0001F431", "\U0001F436", "\U0001F430", "\U0001F98A",
        "\U0001F43B", "\U0001F428", "\U0001F42F", "\U0001F981", "\U0001F42E", "\U0001F437",
        "\U0001F438", "\U0001F439",
    ];

    /// <summary>食物类 emoji。</summary>
    private static readonly string[] FoodGlyphs =
    [
        "\U0001F35C", "\U0001F35A", "\U0001F363", "\U0001F359", "\U0001F358", "\U0001F361",
        "\U0001F367", "\U0001F366", "\U0001F369", "\U0001F382", "\U00002615", "\U0001F375",
        "\U0001F37A", "\U0001F34E",
    ];
}
