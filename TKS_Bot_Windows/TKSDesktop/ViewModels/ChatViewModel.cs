using System.Collections.ObjectModel;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;
using TKSDesktop.App;
using TKSDesktop.Contracts;
using TKSDesktop.Core.Platform;
using TKSDesktop.Core.Services;

namespace TKSDesktop.ViewModels;

/// <summary>
/// 聊天页视图模型（FR-W-CHAT-1..18 / FR-W-CONN-5 / FR-W-CONN-8 / FR-W-IMG-1/3/7/8/9 /
/// FR-W-PROG-4 / FR-W-ARCH-3）。
///
/// 契约要点：
/// <list type="bullet">
///   <item>首屏只加载 <see cref="ProtocolConstants.LocalFirstPageSize"/>（50）条，向上滚动分页；</item>
///   <item>同期内相邻消息间隔 ≤ 1 分钟只显示一条时间（FR-W-CHAT-13），跨日由 C-5 分隔线承担；</item>
///   <item>C-5 分隔线（<c>IsHistorySeparator</c>）单独渲染为细线，**不得**当普通气泡；</item>
///   <item>互动气泡（<c>InteractionItemName</c> / <c>Icon</c> 非空）复用同一气泡模板（FR-W-SYNC-11 / FR-W-INT-6）；</item>
///   <item>连接状态断开时提供「重新连接」（FR-W-CONN-5）；</item>
///   <item>离线缓存态时整体禁用输入与互动入口（FR-W-PROG-4）；</item>
///   <item>所有 <see cref="ObservableCollection{T}"/> 变更**必须**经 <see cref="IUiDispatcher"/>（FR-W-ARCH-3）。</item>
/// </list>
/// </summary>
public sealed partial class ChatViewModel : ObservableObject, IDisposable
{
    private readonly IChatService _chat;
    private readonly IMediaService _media;
    private readonly ISettingsService _settings;
    private readonly IGamificationService _gamification;
    private readonly ILocalHistoryReader _history;
    private readonly IUserPrompt _prompt;
    private readonly IUiDispatcher _dispatcher;
    private readonly ISyncService _sync;

    private readonly Dictionary<string, MessageItemViewModel> _byId = new(StringComparer.Ordinal);
    private readonly List<string> _unreadIncoming = [];
    private readonly HashSet<string> _seenWidgetBotMessageIds = new(StringComparer.Ordinal);
    private readonly HashSet<string> _seenWidgetBotTurnIds = new(StringComparer.Ordinal);

    private bool _disposed;
    private int _loadedCount;

    public bool IsFollowingLatest { get; set; } = true;

    /// <summary>主窗口聊天区当前是否处于前台可见且激活态（由 <c>MainWindow</c> 实时同步）。</summary>
    public bool IsChatForegroundActive { get; set; }

    /// <summary>构造。</summary>
    public ChatViewModel(
        IChatService chat,
        IMediaService media,
        ISettingsService settings,
        IGamificationService gamification,
        ILocalHistoryReader history,
        IUserPrompt prompt,
        IUiDispatcher dispatcher,
        ISyncService sync)
    {
        ArgumentNullException.ThrowIfNull(chat);
        ArgumentNullException.ThrowIfNull(media);
        ArgumentNullException.ThrowIfNull(settings);
        ArgumentNullException.ThrowIfNull(gamification);
        ArgumentNullException.ThrowIfNull(history);
        ArgumentNullException.ThrowIfNull(prompt);
        ArgumentNullException.ThrowIfNull(dispatcher);

        _chat = chat;
        _media = media;
        _settings = settings;
        _gamification = gamification;
        _history = history;
        _prompt = prompt;
        _dispatcher = dispatcher;
        _sync = sync;
        _sync.ChatSynchronized += OnChatSynchronized;
        _sync.SyncFailed += OnSyncFailed;

        ConnectionStatusText = I18n.T("conn.status.connecting");
        ApplyConnection(_chat.State);
        ApplyProgress(_gamification.Current);

        _chat.ConnectionChanged += OnConnectionChanged;
        _chat.TypingChanged += OnTypingChanged;
        _chat.MessageChanged += OnMessageChanged;
        _chat.MessageChanged += OnWidgetMessageChanged;
        _chat.MessageRemoved += OnMessageRemoved;
        _chat.ConversationCleared += OnConversationCleared;
        _chat.ConversationCleared += OnWidgetConversationCleared;
        _chat.NoticeRaised += OnNoticeRaised;
        _chat.ScrollToMessageRequested += OnScrollToMessageRequested;
        _gamification.ProgressChanged += OnProgressChanged;

        FillEmojiPalette();
    }

    /* ---- 事件（供 View 层响应，避免 ViewModel 引用 WPF） ---- */

    /// <summary>请求把消息列表滚动到末尾。</summary>
    public event EventHandler? ScrollToEndRequested;

    /// <summary>请求把消息列表滚动到指定消息（点击通知 —— FR-W-NOTI-4）。</summary>
    public event EventHandler<string>? ScrollToMessageRequested;

    /// <summary>请求弹出互动浮层（右下角「+」）（FR-W-INT-1）。</summary>
    public event EventHandler? InteractionMenuRequested;

    /// <summary>请求退出到托盘（Esc —— FR-W-DSK-6）。</summary>
    public event EventHandler? HideToTrayRequested;

    /// <summary>请求复制指定文本到剪贴板（由 View 层执行，避免 ViewModel 引用 WPF）。</summary>
    public event EventHandler<string>? CopyTextRequested;

    /// <summary>收到立希新回复完成（供独立桌面悬浮挂件弹出预览与脉冲高亮）。</summary>
    public event EventHandler<ChatMessageView>? BotReplyCompleted;

    /* ---- 消息列表 ---- */

    /// <summary>消息（含 C-5 分隔线项）。</summary>
    public ObservableCollection<MessageItemViewModel> Messages { get; } = [];

    /// <summary>本地聊天记录搜索结果（最多 100 条）。</summary>
    public ObservableCollection<ChatSearchResult> SearchResults { get; } = [];

    [ObservableProperty]
    private bool _isSearchOpen;

    [ObservableProperty]
    private string _searchTerm = string.Empty;

    [ObservableProperty]
    private string _searchStatusText = string.Empty;

    [ObservableProperty]
    private bool _isSearchBusy;

    private int _searchGeneration;

    /// <summary>输入框正文。</summary>
    [ObservableProperty]
    private string _inputText = string.Empty;

    /// <summary>草稿附件缩略图路径（输入框上方，可单张移除 —— FR-W-IMG-3）。</summary>
    public ObservableCollection<string> DraftThumbnails { get; } = [];

    /// <summary>顶部状态条文案（FR-W-CHAT-14）。</summary>
    [ObservableProperty]
    private string _typingText = string.Empty;

    /// <summary>是否显示状态条。</summary>
    [ObservableProperty]
    private bool _isTypingVisible;

    /// <summary>连接状态文案（FR-W-CONN-5）。</summary>
    [ObservableProperty]
    private string _connectionStatusText = string.Empty;

    /// <summary>是否断开（显示「重新连接」按钮）。</summary>
    [ObservableProperty]
    private bool _isDisconnected;

    /// <summary>降级态（重连达上限 —— FR-W-CHAT-9）。</summary>
    [ObservableProperty]
    private bool _isDegraded;

    /// <summary>轻量提示（NoticeRaised / 图片错误等）。</summary>
    [ObservableProperty]
    private string _noticeText = string.Empty;

    /// <summary>是否显示轻量提示。</summary>
    [ObservableProperty]
    private bool _isNoticeVisible;

    /// <summary>是否正在发送（发送期间禁用重复提交）。</summary>
    [ObservableProperty]
    private bool _isSending;

    /// <summary>是否可向上加载更早的消息（还有更多）。</summary>
    [ObservableProperty]
    private bool _canLoadMore;

    /// <summary>是否为离线缓存态（FR-W-PROG-4：互动菜单整体禁用）。</summary>
    [ObservableProperty]
    private bool _isOfflineCache;

    /// <summary>离线数据提示文案（<c>common.offlineData</c>）。</summary>
    [ObservableProperty]
    private string _offlineNoticeText = string.Empty;

    /// <summary>当前积分余额（互动菜单与输入条展示）。</summary>
    [ObservableProperty]
    private int _pointsBalance;

    [ObservableProperty]
    private int _continuousDays;

    /// <summary>当前等级称号。</summary>
    [ObservableProperty]
    private string _levelDisplayName = string.Empty;

    /// <summary>Bot 通知未读数（历史入口红点 —— FR-W-HIS-1）。</summary>
    [ObservableProperty]
    private int _unreadNotificationCount;

    /// <summary>桌面悬浮挂件回复态标记（不改变主聊天区 PRD-03 隐藏阶段策略）。</summary>
    [ObservableProperty]
    private bool _isWidgetReplying;

    /// <summary>桌面悬浮挂件未读新回复计数。</summary>
    [ObservableProperty]
    private int _unreadWidgetReplyCount;

    /// <summary>Emoji 面板是否展开（**展开时占位推起内容**，非浮层 —— FR-W-UI-5）。</summary>
    [ObservableProperty]
    private bool _isEmojiPanelOpen;

    /// <summary>当前 Emoji 分类。</summary>
    [ObservableProperty]
    private string _emojiCategory = EmojiCategorySmileysKey;

    /// <summary>当前分类的 emoji 平铺集合。</summary>
    public ObservableCollection<string> EmojiPalette { get; } = [];

    /* ---- 静态 UI 文案（XAML 只绑定 —— V-W-S8） ---- */

    /// <summary>输入占位文案（随发送键设置变化，FR-W-SET-8）。</summary>
    public string InputPlaceholder => I18n.T("chat.input.placeholder");

    /// <summary>发送按钮文案。</summary>
    public string SendText => I18n.T("chat.send");

    /// <summary>「重新连接」按钮文案。</summary>
    public string ReconnectText => I18n.T("conn.reconnect");

    /// <summary>侧栏同步/重连按钮文案（已连接时显示刷新，断开或降级时显示重新连接）。</summary>
    public string SyncActionText => IsDisconnected || IsDegraded ? I18n.T("conn.reconnect") : I18n.T("common.refresh");

    /// <summary>「加载更早的消息」按钮文案。</summary>
    public string LoadMoreText => I18n.T("chat.loadMore");

    /// <summary>「添加图片」按钮文案。</summary>
    public string AddImageText => I18n.T("image.add");

    /// <summary>「送出互动」入口文案。</summary>
    public string InteractionText => I18n.T("profile.interaction");

    /// <summary>历史与记忆入口文案。</summary>
    public string HistoryText => I18n.T("history.title");

    /// <summary>个人中心入口文案。</summary>
    public string ProfileText => I18n.T("profile.title");

    /// <summary>提醒入口文案。</summary>
    public string RemindersText => I18n.T("reminder.title");

    /// <summary>设置入口文案。</summary>
    public string SettingsText => I18n.T("settings.title");

    /// <summary>搜索入口文案。</summary>
    public string SearchText => I18n.T("chat.search.placeholder");

    public string SearchButtonText => I18n.T("chat.search.action");

    public string CloseSearchText => I18n.T("common.close");

    /// <summary>清空本地会话入口文案。</summary>
    public string ClearLocalText => I18n.T("settings.clearLocal");

    /// <summary>联系人卡片标题（<c>app.name</c>）。</summary>
    public string ContactName => I18n.T("app.name");

    /// <summary>输入条提示：当前发送键语义（Enter / Ctrl+Enter）。</summary>
    public string SendKeyHintText => I18n.T(
        string.Equals(_settings.Current.SendKey, "ctrl+enter", StringComparison.Ordinal)
            ? "settings.sendKey.ctrlenter"
            : "settings.sendKey.enter");

    /// <summary>未读通知文案（<c>history.unread</c>）。</summary>
    public string UnreadText => I18n.T("history.unread", UnreadNotificationCount);

    /// <summary>是否允许输入（离线缓存态禁用 —— FR-W-PROG-4）。</summary>
    public bool CanInteract => !IsOfflineCache;

    /// <summary>重发按钮文案。</summary>
    public string RetryText => I18n.T("common.retry");

    /// <summary>气泡菜单：复制文案。</summary>
    public string CopyText => I18n.T("common.copy");

    /// <summary>气泡菜单：撤回预留文案。</summary>
    public string RecallText => I18n.T("chat.menu.recall");

    /// <summary>气泡菜单：删除文案。</summary>
    public string DeleteText => I18n.T("common.delete");

    /// <summary>缩略图单张移除按钮的自动化名称。</summary>
    public string RemoveDraftText => I18n.T("common.delete");

    /// <summary>降级模式提示（<c>chat.degraded.title</c> —— FR-W-CHAT-9）。</summary>
    public string DegradedNoticeText => I18n.T("chat.degraded.title");

    public string FallbackSendText => I18n.T("chat.degraded.send");

    public string FallbackNoticeText => I18n.T("chat.degraded.notice");

    /// <summary>Emoji 面板开关按钮文案。</summary>
    public string EmojiButtonText => I18n.T("emoji.open");

    public IReadOnlyList<EmojiGroup> EmojiGroups { get; } = EmojiGroup.All;

    /// <summary>是否有草稿附件（决定缩略图条显隐 —— FR-W-IMG-3）。</summary>
    public bool HasDrafts => DraftThumbnails.Count > 0;

    /// <summary>当前发送键是否为 Ctrl+Enter（FR-W-SET-8）。</summary>
    public bool IsSendKeyCtrlEnter =>
        string.Equals(_settings.Current.SendKey, "ctrl+enter", StringComparison.Ordinal);

    /* ---- Emoji 分类标签（i18n 与分类键分离：标签走 I18n，键不落 UI 文案） ---- */

    /// <summary>`smileys` 分类键。</summary>
    public const string EmojiCategorySmileysKey = "smileys";

    /// <summary>`gestures` 分类键。</summary>
    public const string EmojiCategoryGesturesKey = "gestures";

    /// <summary>`faces` 分类键。</summary>
    public const string EmojiCategoryFacesKey = "faces";

    /// <summary>`food` 分类键。</summary>
    public const string EmojiCategoryFoodKey = "food";

    /// <summary>表情分类标签。</summary>
    public string EmojiCategorySmileys => I18n.T("emoji.smileys");

    /// <summary>手势分类标签。</summary>
    public string EmojiCategoryGestures => I18n.T("emoji.gestures");

    /// <summary>面孔分类标签。</summary>
    public string EmojiCategoryFaces => I18n.T("emoji.animals");

    /// <summary>食物分类标签。</summary>
    public string EmojiCategoryFood => I18n.T("emoji.food");

    /* ------------------------------------------------------------------ */
    /* 内部：状态映射与轻量提示                                           */
    /* ------------------------------------------------------------------ */

    private void ApplyConnection(ConnectionSnapshot snapshot)
    {
        ArgumentNullException.ThrowIfNull(snapshot);

        ConnectionStatusText = I18n.T(snapshot.Status switch
        {
            ConnectionStatus.Connecting => "conn.status.connecting",
            ConnectionStatus.Connected => "conn.status.connected",
            ConnectionStatus.Reconnecting => "conn.status.reconnecting",
            ConnectionStatus.Refreshing => "conn.status.refreshing",
            ConnectionStatus.Degraded => "conn.status.degraded",
            ConnectionStatus.Disconnected => "conn.status.disconnected",
            _ => "conn.status.disconnected",
        }, snapshot.Attempt);

        IsDisconnected = snapshot.Status is ConnectionStatus.Disconnected
            or ConnectionStatus.Unauthenticated;
        IsDegraded = snapshot.Degraded || snapshot.Status == ConnectionStatus.Degraded;
        if (IsDisconnected || IsDegraded)
        {
            IsWidgetReplying = false;
        }

        OnPropertyChanged(nameof(SyncActionText));
    }

    private void ApplyTyping(ChatTypingState state)
    {
        ArgumentNullException.ThrowIfNull(state);
        IsWidgetReplying = state.Typing;
        // PRD-03: transport keeps stages for diagnostics; chat shows no phases.
        IsTypingVisible = false;
        TypingText = string.Empty;
    }

    private void ApplyProgress(ProgressSnapshot? snapshot)
    {
        if (snapshot is null)
        {
            return;
        }

        PointsBalance = snapshot.Balance;
        ContinuousDays = snapshot.ContinuousDays;
        LevelDisplayName = LevelVisuals.ResolveDisplayName(snapshot.LevelCode, snapshot.LevelName);
        IsOfflineCache = snapshot.IsOfflineCache;
        OfflineNoticeText = snapshot.IsOfflineCache
            ? I18n.T("common.offlineData", FormatSyncTime(snapshot.SyncedAt))
            : string.Empty;

        OnPropertyChanged(nameof(CanInteract));
    }

    private void ShowNotice(string text)
    {
        if (string.IsNullOrWhiteSpace(text))
        {
            return;
        }

        NoticeText = text;
        IsNoticeVisible = true;
    }

    /// <summary>文件选择器无法打开时由视图上报，确保失败不会静默或上升为顶层崩溃。</summary>
    public void ReportImagePickerFailure() => ShowNotice(I18n.T("image.fileDialog.failed"));

    /// <summary>轻量提示「已消费」（View 关闭提示条时调用）。</summary>
    public void ClearNotice()
    {
        NoticeText = string.Empty;
        IsNoticeVisible = false;
    }

    /// <summary>撤回消息预留位：仅对用户本人消息展示顶部即将上线提示。</summary>
    [RelayCommand]
    private void RecallMessage(MessageItemViewModel? item)
    {
        if (item is null || !item.IsUser)
        {
            return;
        }

        ShowNotice(I18n.T("chat.recall.reservedHint"));
    }

    /// <summary>桌面悬浮挂件已读确认：清零未读回复角标。</summary>
    public void AcknowledgeWidgetReplies()
    {
        UnreadWidgetReplyCount = 0;
    }

    private void OnWidgetMessageChanged(object? sender, ChatMessageView view)
    {
        if (view is null || view.IsHistorySeparator || string.Equals(view.Role, "user", StringComparison.Ordinal))
        {
            return;
        }

        _dispatcher.Invoke(() =>
        {
            if (string.Equals(view.Status, ProtocolConstants.StatusStreaming, StringComparison.Ordinal))
            {
                IsWidgetReplying = true;
                return;
            }

            IsWidgetReplying = false;
            if (string.IsNullOrWhiteSpace(view.Content) || !TryMarkWidgetBotReplySeen(view.MessageId))
            {
                return;
            }

            if (IsChatForegroundActive)
            {
                return;
            }

            UnreadWidgetReplyCount++;
            BotReplyCompleted?.Invoke(this, view);
        });
    }

    private void RecordSeenWidgetBotMessage(ChatMessageView view)
    {
        if (view is null
            || view.IsHistorySeparator
            || string.Equals(view.Role, "user", StringComparison.Ordinal)
            || string.Equals(view.Status, ProtocolConstants.StatusStreaming, StringComparison.Ordinal))
        {
            return;
        }

        _ = TryMarkWidgetBotReplySeen(view.MessageId);
    }

    private bool TryMarkWidgetBotReplySeen(string messageId)
    {
        if (string.IsNullOrWhiteSpace(messageId))
        {
            return false;
        }

        var isNewMessage = _seenWidgetBotMessageIds.Add(messageId);
        var turnKey = ResolveWidgetTurnKey(messageId);
        var isNewTurn = !string.IsNullOrEmpty(turnKey) && _seenWidgetBotTurnIds.Add(turnKey);
        return isNewMessage && isNewTurn;
    }

    /// <summary>
    /// 归并同一回合按 <c>\n</c> 拆分的多条 Bot 气泡主键（如 <c>req_0</c>、<c>req_1</c> → <c>req</c>）。
    /// </summary>
    private static string ResolveWidgetTurnKey(string messageId)
    {
        if (string.IsNullOrWhiteSpace(messageId))
        {
            return string.Empty;
        }

        var separatorIndex = messageId.LastIndexOf('_');
        if (separatorIndex <= 0 || separatorIndex == messageId.Length - 1)
        {
            return messageId;
        }

        for (var i = separatorIndex + 1; i < messageId.Length; i++)
        {
            if (messageId[i] is < '0' or > '9')
            {
                return messageId;
            }
        }

        return messageId[..separatorIndex];
    }

    private void OnWidgetConversationCleared(object? sender, EventArgs e)
    {
        _dispatcher.Invoke(() =>
        {
            _seenWidgetBotMessageIds.Clear();
            _seenWidgetBotTurnIds.Clear();
            IsWidgetReplying = false;
            UnreadWidgetReplyCount = 0;
        });
    }

    /// <summary>同步时刻 → 本地 `MM-DD HH:mm`（离线缓存提示用）。</summary>
    private static string FormatSyncTime(long unixMilliseconds)
        => MessageItemViewModel
            .FromUnixMilliseconds(unixMilliseconds)
            .ToString("MM-dd HH:mm", CultureInfo.CurrentCulture);

    /// <inheritdoc />
    public void Dispose()
    {
        if (_disposed)
        {
            return;
        }

        _disposed = true;

        _chat.ConnectionChanged -= OnConnectionChanged;
        _chat.TypingChanged -= OnTypingChanged;
        _chat.MessageChanged -= OnMessageChanged;
        _chat.MessageChanged -= OnWidgetMessageChanged;
        _sync.ChatSynchronized -= OnChatSynchronized;
        _sync.SyncFailed -= OnSyncFailed;
        _chat.MessageRemoved -= OnMessageRemoved;
        _chat.ConversationCleared -= OnConversationCleared;
        _chat.ConversationCleared -= OnWidgetConversationCleared;
        _chat.NoticeRaised -= OnNoticeRaised;
        _chat.ScrollToMessageRequested -= OnScrollToMessageRequested;
        _gamification.ProgressChanged -= OnProgressChanged;

        GC.SuppressFinalize(this);
    }
}
