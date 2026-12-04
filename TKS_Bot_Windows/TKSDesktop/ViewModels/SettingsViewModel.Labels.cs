using TKSDesktop.App;

namespace TKSDesktop.ViewModels;

public sealed partial class SettingsViewModel
{
    /* ---- 主动交互 / 关于 / 连通性结果文案 ---- */

    public string ProactiveActionText => I18n.T(ProactiveEnabled ? "settings.proactive.disable" : "settings.proactive.enable");

    /// <summary>版本号（**唯一来源 = <c>App.AppVersion</c>**，不得硬编码）。</summary>
    public string VersionText => App.AppVersion.Informational;

    /// <summary>构建日期（取程序集文件时间，非硬编码）。</summary>
    public string BuildDateText => ReadBuildDate();

    /// <summary>产物形态（安装版 / 便携版）。</summary>
    public string DistributionText => App.AppVersion.DistributionKind(_paths.IsPortable);

    /// <summary>后端地址（当前设置值）。</summary>
    public string BackendText => ApiBaseUrl;

    /// <summary>设备 ID（`device_{uuidv4}` —— FR-W-AUTH-2）。</summary>
    public string DeviceIdText => _auth.DeviceId;

    /// <summary>连通性测试结果文案（三态不同 —— EDGE-W-28）。</summary>
    public string TestConnectionResultText => TestOutcome switch
    {
        ConnectionTestOutcome.Ok => I18n.T("settings.testConnection.ok"),
        ConnectionTestOutcome.HealthUnavailable => I18n.T("settings.testConnection.healthUnavailable"),
        ConnectionTestOutcome.Unreachable => I18n.T("settings.testConnection.unreachable"),
        _ => string.Empty,
    };

    /* ---- 静态 UI 文案（全部走 I18n，XAML 只绑定 —— V-W-S8） ---- */

    /// <summary>页面标题。</summary>
    public string TitleText => I18n.T("settings.title");

    /// <summary>主题分组标题。</summary>
    public string ThemeLabel => I18n.T("settings.theme");

    /// <summary>「跟随系统」。</summary>
    public string ThemeSystemText => I18n.T("settings.theme.system");

    /// <summary>「日间」。</summary>
    public string ThemeLightText => I18n.T("settings.theme.light");

    /// <summary>「夜间」。</summary>
    public string ThemeDarkText => I18n.T("settings.theme.dark");

    /// <summary>城市标签。</summary>
    public string CityLabel => I18n.T("settings.city");

    /// <summary>城市提示。</summary>
    public string CityHint => I18n.T("settings.city.hint");

    /// <summary>服务地址分组标题。</summary>
    public string ServerLabel => I18n.T("settings.server");

    /// <summary>REST 地址标签。</summary>
    public string ApiBaseUrlLabel => I18n.T("settings.apiBaseUrl");

    /// <summary>WS 地址标签。</summary>
    public string WsBaseUrlLabel => I18n.T("settings.wsBaseUrl");

    /// <summary>「由 REST 地址推导」按钮文案。</summary>
    public string DeriveWsText => I18n.T("settings.deriveWs");

    /// <summary>「测试连通性」按钮文案。</summary>
    public string TestConnectionText => I18n.T("settings.testConnection");

    /// <summary>清空本地会话按钮文案。</summary>
    public string ClearLocalText => I18n.T("settings.clearLocal");

    /// <summary>自启开关文案。</summary>
    public string AutostartLabel => I18n.T("settings.autostart");

    /// <summary>自启当前指向文案（无指向时为空）。</summary>
    public string AutostartCurrentText => AutostartTarget is null
        ? string.Empty
        : I18n.T("settings.autostart.current", AutostartTarget);

    /// <summary>关闭行为标签。</summary>
    public string CloseBehaviorLabel => I18n.T("settings.closeBehavior");

    /// <summary>「最小化到托盘」。</summary>
    public string CloseBehaviorTrayText => I18n.T("settings.closeBehavior.tray");

    /// <summary>「直接退出」。</summary>
    public string CloseBehaviorQuitText => I18n.T("settings.closeBehavior.quit");

    /// <summary>全局快捷键标签。</summary>
    public string HotkeyLabel => I18n.T("settings.hotkey");

    /// <summary>全局快捷键开关文案。</summary>
    public string HotkeyEnabledLabel => I18n.T("settings.hotkey.enabled");

    /// <summary>发送键标签。</summary>
    public string SendKeyLabel => I18n.T("settings.sendKey");

    /// <summary>「Enter 发送」。</summary>
    public string SendKeyEnterText => I18n.T("settings.sendKey.enter");

    /// <summary>「Ctrl+Enter 发送」。</summary>
    public string SendKeyCtrlEnterText => I18n.T("settings.sendKey.ctrlenter");

    /// <summary>通知分组标题。</summary>
    public string NotificationsLabel => I18n.T("settings.notifications");

    /// <summary>聊天通知。</summary>
    public string NotifyChatText => I18n.T("settings.notifications.chat");

    /// <summary>问候通知。</summary>
    public string NotifyGreetingText => I18n.T("settings.notifications.greeting");

    /// <summary>提醒通知。</summary>
    public string NotifyReminderText => I18n.T("settings.notifications.reminder");

    /// <summary>错误通知。</summary>
    public string NotifyErrorText => I18n.T("settings.notifications.error");

    /// <summary>进度通知。</summary>
    public string NotifyProgressText => I18n.T("settings.notifications.progress");

    /// <summary>勿扰分组标题。</summary>
    public string DndLabel => I18n.T("settings.dnd");

    /// <summary>勿扰开关文案。</summary>
    public string DndEnabledText => I18n.T("settings.dnd.enabled");

    /// <summary>勿扰开始标签。</summary>
    public string DndStartText => I18n.T("settings.dnd.start");

    /// <summary>勿扰结束标签。</summary>
    public string DndEndText => I18n.T("settings.dnd.end");

    /// <summary>勿扰说明（**跨午夜**语义）。</summary>
    public string DndHintText => I18n.T("settings.dnd.hint");

    /// <summary>数据与存储分组标题。</summary>
    public string DataLabel => I18n.T("settings.data");

    /// <summary>凭据存储状态标签。</summary>
    public string StorageCredentialsLabel => I18n.T("settings.storage.credentials");

    /// <summary>凭据已加密文案。</summary>
    public string StorageEncryptedText => I18n.T("settings.storage.encrypted");

    /// <summary>凭据未保存文案（**不得降级为明文**）。</summary>
    public string StorageNotSavedText => I18n.T("settings.storage.notSaved");

    /// <summary>凭据存储状态的实际文案（二选一）。</summary>
    public string StorageStatusTextValue => !IsCredentialEncrypted ? StorageNotSavedText
        : HasPersistedCredential ? StorageEncryptedText : string.Empty;

    /// <summary>凭据文件路径标签。</summary>
    public string StoragePathLabel => I18n.T("settings.storage.path");

    /// <summary>附件占用文案（<c>settings.storage.attachments</c>）。</summary>
    public string AttachmentsLabel => I18n.T("settings.storage.attachments", AttachmentsSizeText);

    /// <summary>清理入口文案。</summary>
    public string CleanupText => I18n.T("settings.storage.cleanup");

    /// <summary>导出分组标题。</summary>
    public string ExportLabel => I18n.T("settings.export");

    /// <summary>导出 JSON。</summary>
    public string ExportJsonText => I18n.T("settings.export.json");

    /// <summary>导出纯文本。</summary>
    public string ExportTextText => I18n.T("settings.export.text");

    /// <summary>打开日志目录。</summary>
    public string OpenLogsText => I18n.T("settings.logs");

    /// <summary>打开数据目录。</summary>
    public string OpenDataDirText => I18n.T("settings.dataDir");

    /// <summary>关于分组标题。</summary>
    public string AboutLabel => I18n.T("settings.about");

    /// <summary>版本标签。</summary>
    public string AboutVersionLabel => I18n.T("settings.about.version");

    /// <summary>构建日期标签。</summary>
    public string AboutBuildDateLabel => I18n.T("settings.about.buildDate");

    /// <summary>产物形态标签。</summary>
    public string AboutDistributionLabel => I18n.T("settings.about.distribution");

    /// <summary>设备 ID 标签。</summary>
    public string AboutDeviceIdLabel => I18n.T("settings.about.deviceId");

    /// <summary>后端地址标签。</summary>
    public string AboutServerLabel => I18n.T("settings.about.server");

    /// <summary>检查更新按钮文案。</summary>
    public string CheckUpdateText => I18n.T("settings.about.checkUpdate");

    /// <summary>退出登录按钮文案。</summary>
    public string LogoutText => I18n.T("settings.logout");

    /// <summary>退出登录时清除本地数据勾选项文案。</summary>
    public string LogoutClearDataText => I18n.T("settings.logout.clearData");

    /// <summary>保存按钮文案。</summary>
    public string SaveText => I18n.T("common.save");

    /// <summary>关闭按钮文案。</summary>
    public string CloseText => I18n.T("common.close");

    /// <summary>刷新按钮文案。</summary>
    public string RefreshText => I18n.T("common.refresh");

    private static string ReadBuildDate()
    {
        try
        {
            var location = Environment.ProcessPath;
            if (string.IsNullOrWhiteSpace(location) || !File.Exists(location))
            {
                return I18n.T("common.unknown");
            }

            return File.GetLastWriteTime(location).ToString("yyyy-MM-dd", CultureInfo.CurrentCulture);
        }
        catch (Exception)
        {
            return I18n.T("common.unknown");
        }
    }

    /// <summary>字节数 → 人类可读（MB 保留一位小数）。</summary>
    internal static string FormatSize(long bytes)
    {
        const double Megabyte = 1024d * 1024d;
        if (bytes < 0)
        {
            return I18n.T("common.unknown");
        }

        return bytes >= Megabyte
            ? (bytes / Megabyte).ToString("0.0", CultureInfo.CurrentCulture) + " MB"
            : (bytes / 1024d).ToString("0", CultureInfo.CurrentCulture) + " KB";
    }
}
