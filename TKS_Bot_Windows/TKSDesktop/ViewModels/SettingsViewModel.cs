using CommunityToolkit.Mvvm.ComponentModel;
using TKSDesktop.App;
using TKSDesktop.Contracts;
using TKSDesktop.Core.Platform;
using TKSDesktop.Core.Services;

namespace TKSDesktop.ViewModels;

/// <summary>服务地址连通性测试结果（三态各一文案 —— FR-W-SET-4 / EDGE-W-28）。</summary>
public enum ConnectionTestOutcome
{
    /// <summary>未测试。</summary>
    NotTested,

    /// <summary>连接正常。</summary>
    Ok,

    /// <summary>服务可达，但健康检查路径不可用（404 中间态）。</summary>
    HealthUnavailable,

    /// <summary>无法确认服务可达。</summary>
    Unreachable,
}

/// <summary>
/// 设置页视图模型（FR-W-SET-1..12 / FR-W-NOTI-7 / FR-W-SEC-5 / FR-W-AUTH-7/10 / EDGE-W-8/9/10）。
///
/// <list type="bullet">
///   <item>主题三态 + **监听系统主题变化**（FR-W-SET-1）；</item>
///   <item>城市：**截断 `#` 之后内容**；</item>
///   <item>服务地址：可改 + 「由 REST 推导」+ 连通性测试三态文案（FR-W-SET-4）；</item>
///   <item>清空本地会话 **必须** 调 <c>IChatService.ClearLocalConversationAsync()</c>（与聊天页共用 —— FR-W-CHAT-12）；</item>
///   <item>全局快捷键失败**必须**显示 <c>settings.hotkey.inUse</c>，**不得静默回落**（EDGE-W-8）；</item>
///   <item>勿扰时段**支持跨午夜**（由 <c>DoNotDisturbSettings.ContainsLocal</c> 承担）；</item>
///   <item>托盘不可用时**临时强制「直接退出」**并提示 <c>settings.tray.unavailable</c>（EDGE-W-9）；</item>
///   <item>打开目录**只允许** <c>explorer.exe &lt;已校验存在的目录&gt;</c>（FR-W-SEC-5）；</item>
///   <item>检查更新**纯本地 `version.json`**，缺文件静默视为无更新（FR-W-SET-9）。</item>
/// </list>
/// </summary>
public sealed partial class SettingsViewModel : ObservableObject, IDisposable
{
    private const string ThemeSystem = "system";
    private const string ThemeLight = "light";
    private const string ThemeDark = "dark";
    private const string CloseBehaviorTray = "tray";
    private const string CloseBehaviorQuit = "quit";
    private const string SendKeyCtrlEnter = "ctrl+enter";
    private const string UpdateManifestFileName = "version.json";

    private readonly ISettingsService _settings;
    private readonly IAuthService _auth;
    private readonly IChatService _chat;
    private readonly IMediaService _media;
    private readonly IConnectivityTest _connectivity;
    private readonly IUserPrompt _prompt;
    private readonly IShellLauncher _shell;
    private readonly IAutoStartManager _autoStart;
    private readonly IGlobalHotkey _hotkey;
    private readonly ITrayIcon _tray;
    private readonly IWindowChrome _windowChrome;
    private readonly IPaths _paths;
    private readonly IUiDispatcher _dispatcher;
    private readonly MemoryManagementService? _memory;

    private bool _disposed;
    private bool _loading;

    /// <summary>构造。</summary>
    public SettingsViewModel(
        ISettingsService settings,
        IAuthService auth,
        IChatService chat,
        IMediaService media,
        IConnectivityTest connectivity,
        IUserPrompt prompt,
        IShellLauncher shell,
        IAutoStartManager autoStart,
        IGlobalHotkey hotkey,
        ITrayIcon tray,
        IWindowChrome windowChrome,
        IPaths paths,
        IUiDispatcher dispatcher,
        MemoryManagementService? memory = null)
    {
        ArgumentNullException.ThrowIfNull(settings);
        ArgumentNullException.ThrowIfNull(auth);
        ArgumentNullException.ThrowIfNull(chat);
        ArgumentNullException.ThrowIfNull(media);
        ArgumentNullException.ThrowIfNull(connectivity);
        ArgumentNullException.ThrowIfNull(prompt);
        ArgumentNullException.ThrowIfNull(shell);
        ArgumentNullException.ThrowIfNull(autoStart);
        ArgumentNullException.ThrowIfNull(hotkey);
        ArgumentNullException.ThrowIfNull(tray);
        ArgumentNullException.ThrowIfNull(windowChrome);
        ArgumentNullException.ThrowIfNull(paths);
        ArgumentNullException.ThrowIfNull(dispatcher);

        _settings = settings;
        _auth = auth;
        _chat = chat;
        _media = media;
        _connectivity = connectivity;
        _prompt = prompt;
        _shell = shell;
        _autoStart = autoStart;
        _hotkey = hotkey;
        _tray = tray;
        _windowChrome = windowChrome;
        _paths = paths;
        _dispatcher = dispatcher;
        _memory = memory;

        // FR-W-SET-1：**必须监听**系统主题变化（「跟随系统」时界面随之切换）。
        _windowChrome.SystemThemeChanged += OnSystemThemeChanged;

        LoadFromSettings();
    }

    /// <summary>请求切换主题（View 层据此重算资源字典并播放揭示动画 —— FR-W-UI-4）。</summary>
    public event EventHandler<bool>? ThemeApplied;

    /// <summary>请求退出登录（View 层回到登录页）。</summary>
    public event EventHandler? LogoutRequested;

    [ObservableProperty]
    private string _connectionSaveErrorText = string.Empty;

    [ObservableProperty]
    private bool _proactiveAvailable;

    [ObservableProperty]
    private bool _proactiveEnabled;

    [ObservableProperty]
    private string _proactiveStatusText = I18n.T("settings.proactive.loading");

    /* ---- 主题（FR-W-SET-1） ---- */

    /// <summary>`system` / `light` / `dark`。</summary>
    [ObservableProperty]
    private string _theme = ThemeSystem;

    /// <summary>是否跟随系统。</summary>
    public bool IsThemeSystem => string.Equals(Theme, ThemeSystem, StringComparison.Ordinal);

    /// <summary>是否日间。</summary>
    public bool IsThemeLight => string.Equals(Theme, ThemeLight, StringComparison.Ordinal);

    /// <summary>是否夜间。</summary>
    public bool IsThemeDark => string.Equals(Theme, ThemeDark, StringComparison.Ordinal);

    /* ---- 城市与服务地址（FR-W-SET-2/3/4） ---- */

    /// <summary>天气城市（<c>#</c> 之后内容被截断）。</summary>
    [ObservableProperty]
    private string _city = string.Empty;

    /// <summary>REST 基址。</summary>
    [ObservableProperty]
    private string _apiBaseUrl = string.Empty;

    /// <summary>WS 基址。</summary>
    [ObservableProperty]
    private string _wsBaseUrl = string.Empty;

    /// <summary>最近一次连通性测试结果。</summary>
    [ObservableProperty]
    private ConnectionTestOutcome _testOutcome = ConnectionTestOutcome.NotTested;

    /* ---- 本地数据（FR-W-SET-10/11） ---- */

    /// <summary>是否已加密保存凭据（DPAPI）。</summary>
    [ObservableProperty]
    private bool _isCredentialEncrypted;

    /// <summary>是否已持久化凭据。</summary>
    [ObservableProperty]
    private bool _hasPersistedCredential;

    /// <summary>凭据文件路径。</summary>
    [ObservableProperty]
    private string _credentialFilePath = string.Empty;

    /// <summary>附件占用空间文案。</summary>
    [ObservableProperty]
    private string _attachmentsSizeText = string.Empty;

    /// <summary>清理入口的天数参数（默认 30）。</summary>
    [ObservableProperty]
    private int _cleanupOlderThanDays = 30;

    /// <summary>清理结果文案。</summary>
    [ObservableProperty]
    private string _storageStatusText = string.Empty;

    /* ---- 自启 / 关闭行为 / 快捷键 / 发送键（FR-W-SET-5..8） ---- */

    /// <summary>开机自启开关。</summary>
    [ObservableProperty]
    private bool _autostart;

    /// <summary>自启注册表当前指向（<c>null</c> 时隐藏）。</summary>
    [ObservableProperty]
    private string? _autostartTarget;

    /// <summary>关闭窗口行为（`tray` / `quit`）。</summary>
    [ObservableProperty]
    private string _closeBehavior = CloseBehaviorTray;

    /// <summary>是否最小化到托盘。</summary>
    public bool IsCloseToTray => string.Equals(CloseBehavior, CloseBehaviorTray, StringComparison.Ordinal);

    /// <summary>是否关闭即退出。</summary>
    public bool IsCloseToQuit => string.Equals(CloseBehavior, CloseBehaviorQuit, StringComparison.Ordinal);

    /// <summary>托盘是否可用（EDGE-W-9：不可用时临时强制「直接退出」）。</summary>
    [ObservableProperty]
    private bool _isTrayAvailable = true;

    /// <summary>托盘不可用提示（<c>settings.tray.unavailable</c>）。</summary>
    [ObservableProperty]
    private string _trayUnavailableText = string.Empty;

    /// <summary>全局快捷键是否启用。</summary>
    [ObservableProperty]
    private bool _globalShortcutEnabled = true;

    /// <summary>全局快捷键组合键（如 `Control+Alt+T`）。</summary>
    [ObservableProperty]
    private string _globalShortcut = ProtocolConstants.DefaultGlobalShortcut;

    /// <summary>快捷键状态文案（成功 / 被占用 / 格式非法 —— **失败不得静默**）。</summary>
    [ObservableProperty]
    private string _hotkeyStatusText = string.Empty;

    /// <summary>是否显示快捷键状态。</summary>
    [ObservableProperty]
    private bool _isHotkeyStatusVisible;

    /// <summary>发送键（`enter` / `ctrl+enter`）。</summary>
    [ObservableProperty]
    private string _sendKey = "enter";

    /// <summary>是否 Enter 发送。</summary>
    public bool IsSendKeyEnter => !string.Equals(SendKey, SendKeyCtrlEnter, StringComparison.Ordinal);

    /// <summary>是否 Ctrl+Enter 发送。</summary>
    public bool IsSendKeyCtrlEnter => string.Equals(SendKey, SendKeyCtrlEnter, StringComparison.Ordinal);

    /* ---- 通知（FR-W-NOTI-7） ---- */

    /// <summary>聊天通知开关。</summary>
    [ObservableProperty]
    private bool _notifyChat = true;

    /// <summary>问候通知开关。</summary>
    [ObservableProperty]
    private bool _notifyGreeting = true;

    /// <summary>提醒通知开关。</summary>
    [ObservableProperty]
    private bool _notifyReminder = true;

    /// <summary>错误通知开关。</summary>
    [ObservableProperty]
    private bool _notifyError = true;

    /// <summary>进度通知开关。</summary>
    [ObservableProperty]
    private bool _notifyProgress = true;

    /// <summary>通知能力状态（Toast / 降级托盘气泡 —— EDGE-W-10）。</summary>
    [ObservableProperty]
    private string _notificationCapability = string.Empty;

    /* ---- 勿扰时段（支持跨午夜） ---- */

    /// <summary>是否启用勿扰时段。</summary>
    [ObservableProperty]
    private bool _dndEnabled;

    /// <summary>勿扰开始时刻 `HH:mm`。</summary>
    [ObservableProperty]
    private string _dndStart = "23:00";

    /// <summary>勿扰结束时刻 `HH:mm`。</summary>
    [ObservableProperty]
    private string _dndEnd = "08:00";

    /* ---- 关于（FR-W-SET-9） ---- */

    /// <summary>退出登录时同时清除本地数据。</summary>
    [ObservableProperty]
    private bool _logoutClearLocalData;

    /// <summary>检查更新结果文案（缺文件时为空 —— **静默视为无更新**）。</summary>
    [ObservableProperty]
    private string _updateStatusText = string.Empty;

    /// <inheritdoc />
    public void Dispose()
    {
        if (_disposed)
        {
            return;
        }

        _disposed = true;
        _windowChrome.SystemThemeChanged -= OnSystemThemeChanged;
        GC.SuppressFinalize(this);
    }

    /* ------------------------------------------------------------------ */
    /* 内部：初始化 / 主题监听 / 属性变更通知                             */
    /* ------------------------------------------------------------------ */

    private void LoadFromSettings()
    {
        _loading = true;

        var current = _settings.Current;
        Theme = NormalizeTheme(current.Theme);
        City = current.City;
        ApiBaseUrl = current.ApiBaseUrl;
        WsBaseUrl = current.WsBaseUrl;
        Autostart = current.Autostart;
        AutostartTarget = _autoStart.CurrentTargetPath;
        CloseBehavior = NormalizeCloseBehavior(current.CloseBehavior);
        GlobalShortcutEnabled = current.GlobalShortcutEnabled;
        GlobalShortcut = current.GlobalShortcut;
        SendKey = string.Equals(current.SendKey, SendKeyCtrlEnter, StringComparison.Ordinal)
            ? SendKeyCtrlEnter
            : "enter";

        NotifyChat = current.Notifications.Chat;
        NotifyGreeting = current.Notifications.Greeting;
        NotifyReminder = current.Notifications.Reminder;
        NotifyError = current.Notifications.Error;
        NotifyProgress = current.Notifications.Progress;

        DndEnabled = current.DoNotDisturb.Enabled;
        DndStart = current.DoNotDisturb.Start;
        DndEnd = current.DoNotDisturb.End;

        IsTrayAvailable = _tray.IsAvailable;
        TrayUnavailableText = IsTrayAvailable ? string.Empty : I18n.T("settings.tray.unavailable");

        _loading = false;
        RaiseDerived();
    }

    private async Task ApplyAndSaveAsync()
    {
        var settings = _settings.Current;
        settings.Theme = NormalizeTheme(Theme);
        await _settings.SaveAsync(settings).ConfigureAwait(true);
    }

    private void OnSystemThemeChanged(object? sender, EventArgs e)
        => _dispatcher.Invoke(() =>
        {
            // 仅当处于「跟随系统」时才需要重算（FR-W-SET-1 的监听要求）。
            if (!IsThemeSystem)
            {
                return;
            }

            ThemeApplied?.Invoke(this, _settings.IsDarkThemeEffective);
        });

    private void RaiseDerived()
    {
        OnPropertyChanged(nameof(IsThemeSystem));
        OnPropertyChanged(nameof(IsThemeLight));
        OnPropertyChanged(nameof(IsThemeDark));
        OnPropertyChanged(nameof(IsCloseToTray));
        OnPropertyChanged(nameof(IsCloseToQuit));
        OnPropertyChanged(nameof(IsSendKeyEnter));
        OnPropertyChanged(nameof(IsSendKeyCtrlEnter));
        OnPropertyChanged(nameof(TestConnectionResultText));
        OnPropertyChanged(nameof(AutostartCurrentText));
        OnPropertyChanged(nameof(StorageStatusTextValue));
        OnPropertyChanged(nameof(AttachmentsLabel));
        OnPropertyChanged(nameof(VersionText));
        OnPropertyChanged(nameof(BuildDateText));
        OnPropertyChanged(nameof(DistributionText));
        OnPropertyChanged(nameof(BackendText));
        OnPropertyChanged(nameof(DeviceIdText));
    }

    partial void OnProactiveEnabledChanged(bool value) => OnPropertyChanged(nameof(ProactiveActionText));

    partial void OnThemeChanged(string value) => RaiseDerived();

    partial void OnCloseBehaviorChanged(string value) => RaiseDerived();

    partial void OnSendKeyChanged(string value) => RaiseDerived();

    partial void OnAutostartTargetChanged(string? value) => OnPropertyChanged(nameof(AutostartCurrentText));

    partial void OnIsCredentialEncryptedChanged(bool value) => OnPropertyChanged(nameof(StorageStatusTextValue));

    partial void OnHasPersistedCredentialChanged(bool value) => OnPropertyChanged(nameof(StorageStatusTextValue));

    partial void OnAttachmentsSizeTextChanged(string value) => OnPropertyChanged(nameof(AttachmentsLabel));

    partial void OnTestOutcomeChanged(ConnectionTestOutcome value)
        => OnPropertyChanged(nameof(TestConnectionResultText));

    partial void OnCredentialFilePathChanged(string value) => RaiseDerived();

    partial void OnIsTrayAvailableChanged(bool value)
    {
        if (_loading)
        {
            return;
        }

        // EDGE-W-9：托盘不可用时把关闭行为**临时强制**为「直接退出」。
        if (!value)
        {
            CloseBehavior = CloseBehaviorQuit;
        }
    }

    partial void OnGlobalShortcutEnabledChanged(bool value) => RefreshHotkeyStatusFromPlatform();

    partial void OnApiBaseUrlChanged(string value)
    {
        ConnectionSaveErrorText = string.Empty;
        OnPropertyChanged(nameof(BackendText));
    }

    partial void OnWsBaseUrlChanged(string value) => ConnectionSaveErrorText = string.Empty;
}
