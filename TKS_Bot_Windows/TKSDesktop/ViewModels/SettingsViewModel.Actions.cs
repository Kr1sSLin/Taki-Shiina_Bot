using CommunityToolkit.Mvvm.Input;
using TKSDesktop.App;
using TKSDesktop.Contracts;
using TKSDesktop.Core.Services;

namespace TKSDesktop.ViewModels;

public sealed partial class SettingsViewModel
{
    /* ------------------------------------------------------------------ */
    /* 主动交互设置                                                        */
    /* ------------------------------------------------------------------ */

    public async Task RefreshProactiveAsync()
    {
        if (_memory is null) return;
        var result = await _memory.GetProactiveAsync().ConfigureAwait(true);
        ProactiveAvailable = result.IsSuccess && result.Value is not null;
        if (ProactiveAvailable)
        {
            ProactiveEnabled = result.Value!.Enabled;
            ProactiveStatusText = I18n.T("settings.proactive.description");
        }
        else ProactiveStatusText = I18n.T("settings.proactive.unavailable");
    }

    [RelayCommand]
    private async Task ToggleProactiveAsync()
    {
        if (_memory is null || !ProactiveAvailable) return;
        ProactiveAvailable = false;
        ProactiveStatusText = I18n.T("settings.proactive.saving");
        var result = await _memory.SetProactiveAsync(!ProactiveEnabled).ConfigureAwait(true);
        if (result.IsSuccess && result.Value is not null)
        {
            ProactiveEnabled = result.Value.Enabled;
            ProactiveStatusText = I18n.T("settings.proactive.applied");
            ProactiveAvailable = true;
        }
        else
        {
            ProactiveStatusText = I18n.T("settings.proactive.failed");
            await RefreshProactiveAsync().ConfigureAwait(true);
        }
    }

    /* ------------------------------------------------------------------ */
    /* 命令与异步动作                                                      */
    /* ------------------------------------------------------------------ */

    /// <summary>把 <paramref name="themeValue"/>（`system` / `light` / `dark`）设为当前主题并立即应用。</summary>
    [RelayCommand]
    private async Task SetThemeAsync(string? themeValue)
    {
        Theme = NormalizeTheme(themeValue);
        await ApplyAndSaveAsync().ConfigureAwait(true);
        ThemeApplied?.Invoke(this, _settings.IsDarkThemeEffective);
    }

    /// <summary>设置关闭行为；RadioButton 只读派生属性使用 OneWay 显示，由命令回写源值。</summary>
    [RelayCommand]
    private void SetCloseBehavior(string? behavior)
    {
        var normalized = NormalizeCloseBehavior(behavior);
        CloseBehavior = !IsTrayAvailable && normalized == CloseBehaviorTray
            ? CloseBehaviorQuit
            : normalized;
    }

    /// <summary>设置发送键；RadioButton 只读派生属性使用 OneWay 显示，由命令回写源值。</summary>
    [RelayCommand]
    private void SetSendKey(string? sendKey)
        => SendKey = string.Equals(sendKey, SendKeyCtrlEnter, StringComparison.Ordinal)
            ? SendKeyCtrlEnter
            : "enter";

    /// <summary>由 REST 地址推导 WS 地址（FR-W-CFG-4）。</summary>
    [RelayCommand]
    private void DeriveWsBaseUrl() => WsBaseUrl = UrlPolicy.DeriveWsBaseUrl(ApiBaseUrl);

    /// <summary>测试连通性（三态文案：ok / healthUnavailable / unreachable —— FR-W-SET-4）。</summary>
    [RelayCommand]
    private async Task TestConnectionAsync(CancellationToken ct = default)
    {
        var state = await _connectivity.TestAsync(ApiBaseUrl, ct).ConfigureAwait(true);

        TestOutcome = state switch
        {
            ConnectivityState.Reachable => ConnectionTestOutcome.Ok,
            ConnectivityState.HealthEndpointUnavailable => ConnectionTestOutcome.HealthUnavailable,
            _ => ConnectionTestOutcome.Unreachable,
        };

        OnPropertyChanged(nameof(TestConnectionResultText));
    }

    /// <summary>
    /// 清空本地会话。⚠️ **必须**调 <see cref="IChatService.ClearLocalConversationAsync"/>
    /// （与聊天页共用同一实现 —— FR-W-CHAT-12），并二次确认。
    /// </summary>
    [RelayCommand]
    private async Task ClearLocalAsync()
    {
        if (!_prompt.Confirm(I18n.T("chat.clear.confirm")))
        {
            return;
        }

        await _chat.ClearLocalConversationAsync().ConfigureAwait(true);
        StorageStatusText = I18n.T("chat.clear.done");
    }

    /// <summary>清理超过 N 天的本地附件（二次确认 —— FR-W-SET-11）。</summary>
    [RelayCommand]
    private async Task CleanupAttachmentsAsync(CancellationToken ct = default)
    {
        if (!_prompt.Confirm(I18n.T("settings.storage.cleanup.confirm", CleanupOlderThanDays)))
        {
            return;
        }

        var removed = await _media.CleanupAttachmentsAsync(CleanupOlderThanDays, ct).ConfigureAwait(true);
        StorageStatusText = I18n.T("settings.storage.cleanup.done", removed);
        await RefreshStorageAsync(ct).ConfigureAwait(true);
    }

    /// <summary>
    /// 导出聊天记录（JSON）。由 View 层给出目标路径（<c>SaveFileDialog</c>）。
    /// </summary>
    public async Task ExportJsonAsync(string targetPath, CancellationToken ct = default)
    {
        if (string.IsNullOrWhiteSpace(targetPath))
        {
            return;
        }

        var records = await LoadAllMessagesAsync(ct).ConfigureAwait(true);
        var json = System.Text.Json.JsonSerializer.Serialize(records);
        await File.WriteAllTextAsync(targetPath, json, ct).ConfigureAwait(true);
        StorageStatusText = I18n.T("settings.export.done", targetPath);
    }

    /// <summary>导出聊天记录（纯文本）。</summary>
    public async Task ExportTextAsync(string targetPath, CancellationToken ct = default)
    {
        if (string.IsNullOrWhiteSpace(targetPath))
        {
            return;
        }

        var records = await LoadAllMessagesAsync(ct).ConfigureAwait(true);
        var lines = records.Select(static record =>
            string.Create(
                CultureInfo.InvariantCulture,
                $"[{record.Timestamp}] {record.Role}: {record.Content}"));

        await File.WriteAllLinesAsync(targetPath, lines, ct).ConfigureAwait(true);
        StorageStatusText = I18n.T("settings.export.done", targetPath);
    }

    /// <summary>
    /// 打开日志目录。⚠️ FR-W-SEC-5：只允许 <c>explorer.exe &lt;已校验存在的目录&gt;</c>，
    /// 目录不存在时静默返回（**不得**拼接用户输入）。
    /// </summary>
    [RelayCommand]
    private void OpenLogsDirectory() => _shell.OpenDirectory(_paths.LogsDir);

    /// <summary>打开数据目录（同样受 FR-W-SEC-5 约束）。</summary>
    [RelayCommand]
    private void OpenDataDirectory() => _shell.OpenDirectory(_paths.DataDir);

    /// <summary>检查更新：**纯本地 `version.json`**，不发起任何网络请求（FR-W-SET-9）。</summary>
    [RelayCommand]
    private async Task CheckUpdateAsync(CancellationToken ct = default)
    {
        var manifest = Path.Combine(_paths.AppDir, UpdateManifestFileName);

        // ⚠️ 缺文件 → **静默视为无更新**（不得报错、不得提示）。
        if (!File.Exists(manifest))
        {
            UpdateStatusText = string.Empty;
            return;
        }

        try
        {
            var json = await File.ReadAllTextAsync(manifest, ct).ConfigureAwait(true);
            using var document = System.Text.Json.JsonDocument.Parse(json);

            var version = document.RootElement.TryGetProperty("version", out var node)
                ? node.GetString()
                : null;

            UpdateStatusText = string.IsNullOrWhiteSpace(version)
                ? I18n.T("settings.about.noUpdateSource")
                : I18n.T("settings.about.localManifest", version);
        }
        catch (Exception ex) when (ex is System.Text.Json.JsonException or IOException or UnauthorizedAccessException)
        {
            // 清单损坏按「无更新」处理（不打扰用户）。
            UpdateStatusText = string.Empty;
        }
    }

    /// <summary>退出登录（含「同时清除本地数据」勾选 —— FR-W-AUTH-7）。</summary>
    [RelayCommand]
    private async Task LogoutAsync(CancellationToken ct = default)
    {
        if (!_prompt.Confirm(I18n.T("settings.logout.confirm")))
        {
            return;
        }

        if (LogoutClearLocalData)
        {
            // 与聊天页共用同一清空实现（FR-W-CHAT-12）。
            await _chat.ClearLocalConversationAsync().ConfigureAwait(true);
        }

        await _auth.LogoutAsync(ct).ConfigureAwait(true);
        LogoutRequested?.Invoke(this, EventArgs.Empty);
    }

    /// <summary>保存全部设置（落盘 + 平台联动）。</summary>
    [RelayCommand]
    private async Task SaveAsync(CancellationToken ct = default)
    {
        var settings = _settings.Current;
        ConnectionSaveErrorText = string.Empty;
        var apiChanged = !string.Equals(ApiBaseUrl.Trim().TrimEnd('/'), settings.ApiBaseUrl.Trim().TrimEnd('/'), StringComparison.Ordinal);
        var wsChanged = !string.Equals(WsBaseUrl.Trim().TrimEnd('/'), settings.WsBaseUrl.Trim().TrimEnd('/'), StringComparison.Ordinal);
        var api = apiChanged ? UrlPolicy.ValidateApiBaseUrl(ApiBaseUrl) : UrlValidationResult.Valid();
        var ws = wsChanged ? UrlPolicy.ValidateWsBaseUrl(WsBaseUrl) : UrlValidationResult.Valid();
        var error = !api.IsValid ? api.MessageKey : !ws.IsValid ? ws.MessageKey : null;
        if (error is not null)
        {
            ConnectionSaveErrorText = I18n.T(error);
            return;
        }
        if ((api.RequiresPlaintextConfirmation || ws.RequiresPlaintextConfirmation)
            && !_prompt.Confirm(I18n.T("settings.url.warning.plaintext"))) return;

        settings.Theme = NormalizeTheme(Theme);
        settings.City = TruncateCity(City);
        settings.ApiBaseUrl = UrlPolicy.NormalizeApiBaseUrl(ApiBaseUrl);
        settings.WsBaseUrl = WsBaseUrl.Trim().TrimEnd('/');

        // EDGE-W-9：托盘不可用时**临时强制**「直接退出」，并如实提示。
        settings.CloseBehavior = IsTrayAvailable ? CloseBehavior : CloseBehaviorQuit;

        settings.Autostart = Autostart;
        settings.AutostartHidden = true;
        settings.GlobalShortcutEnabled = GlobalShortcutEnabled;
        settings.GlobalShortcut = GlobalShortcut.Trim();
        settings.SendKey = string.Equals(SendKey, SendKeyCtrlEnter, StringComparison.Ordinal)
            ? SendKeyCtrlEnter
            : "enter";

        settings.Notifications.Chat = NotifyChat;
        settings.Notifications.Greeting = NotifyGreeting;
        settings.Notifications.Reminder = NotifyReminder;
        settings.Notifications.Error = NotifyError;
        settings.Notifications.Progress = NotifyProgress;

        settings.DoNotDisturb.Enabled = DndEnabled;
        settings.DoNotDisturb.Start = DndStart;
        settings.DoNotDisturb.End = DndEnd;

        await _settings.SaveAsync(settings, ct).ConfigureAwait(true);

        // EDGE-W-8：快捷键注册失败**必须**在界面可见（服务层已把结果交给平台层）。
        RefreshHotkeyStatusFromPlatform();

        TrayUnavailableText = IsTrayAvailable ? string.Empty : I18n.T("settings.tray.unavailable");
        OnPropertyChanged(nameof(VersionText));
        OnPropertyChanged(nameof(AutostartCurrentText));
        OnPropertyChanged(nameof(StorageStatusTextValue));
        OnPropertyChanged(nameof(BackendText));
    }

    /// <summary>刷新存储与平台能力状态（进入设置页时调用）。</summary>
    public async Task RefreshStorageAsync(CancellationToken ct = default)
    {
        try
        {
            var status = _auth.CredentialStatus;
            IsCredentialEncrypted = status.IsEncryptionAvailable;
            HasPersistedCredential = status.HasPersistedCredential;
            CredentialFilePath = status.CredentialFilePath;

            var bytes = await _media.GetAttachmentsSizeAsync(ct).ConfigureAwait(true);
            AttachmentsSizeText = FormatSize(bytes);
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        {
            AttachmentsSizeText = I18n.T("common.unknown");
        }

        AutostartTarget = _autoStart.CurrentTargetPath;
        IsTrayAvailable = _tray.IsAvailable;
        TrayUnavailableText = IsTrayAvailable ? string.Empty : I18n.T("settings.tray.unavailable");

        RaiseDerived();
    }

    /* ------------------------------------------------------------------ */
    /* 辅助：快捷键状态 / 导出 / 规范化                                    */
    /* ------------------------------------------------------------------ */

    /// <summary>把平台层最近一次快捷键注册结果映射为界面文案（失败**不得静默**）。</summary>
    private void RefreshHotkeyStatusFromPlatform()
    {
        if (!GlobalShortcutEnabled)
        {
            HotkeyStatusText = string.Empty;
            IsHotkeyStatusVisible = false;
            return;
        }

        if (_hotkey.IsRegistered)
        {
            HotkeyStatusText = I18n.T("settings.hotkey.ok");
            IsHotkeyStatusVisible = true;
            return;
        }

        // 未注册成功：如实提示（被占用文案优先，其次格式非法）。
        HotkeyStatusText = I18n.T("settings.hotkey.inUse");
        IsHotkeyStatusVisible = true;
    }

    private async Task<List<ExportRecord>> LoadAllMessagesAsync(CancellationToken ct)
    {
        var messages = await _chat.SearchAsync(string.Empty, ProtocolConstants.ServerHistoryLimit * 4).ConfigureAwait(true);
        _ = ct;

        return messages
            .Select(static view => new ExportRecord(view.Timestamp, view.Role, view.Content))
            .ToList();
    }

    /// <summary>导出记录（JSON 友好）。</summary>
    public sealed record ExportRecord(long Timestamp, string Role, string Content);

    /// <summary>城市截断：**丢弃 `#` 及其后内容**（FR-W-SET-3）。</summary>
    internal static string TruncateCity(string? city)
    {
        var value = (city ?? string.Empty).Trim();
        var hash = value.IndexOf('#', StringComparison.Ordinal);
        return hash >= 0 ? value[..hash].Trim() : value;
    }

    private static string NormalizeTheme(string? value) => value switch
    {
        ThemeLight => ThemeLight,
        ThemeDark => ThemeDark,
        _ => ThemeSystem,
    };

    private static string NormalizeCloseBehavior(string? value)
        => string.Equals(value, CloseBehaviorQuit, StringComparison.Ordinal) ? CloseBehaviorQuit : CloseBehaviorTray;
}
