using System.ComponentModel;
using System.Windows;
using System.Windows.Controls.Primitives;
using System.Windows.Input;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Media.Animation;
using System.Windows.Media.Media3D;
using TKSDesktop.App;
using TKSDesktop.Core.Services;
using TKSDesktop.Platform.Windows;
using TKSDesktop.ViewModels;

namespace TKSDesktop.Views;

/// <summary>
/// 独立液态玻璃桌面悬浮陪伴挂件（Rev.3）。
///
/// 仅在已登录主会话（<see cref="MainWindow.Start"/>）中创建，
/// 在 <see cref="MainWindow.PrepareForReauthentication"/> 与 <see cref="MainWindow.OnClosed"/> 中销毁。
/// </summary>
public sealed partial class FloatingTrayWidgetWindow : Window
{
    private const int PreviewMaxChars = 96;

    private readonly MainViewModel _mainViewModel;
    private readonly Action<string?> _openChatCallback;
    private readonly Action _toggleMainCallback;

    private bool _hasInitialPlacement;
    private bool _adjustingAnchor;
    private bool _isAlerting;
    private string? _latestReplyMessageId;

    /// <summary>构造。</summary>
    public FloatingTrayWidgetWindow(
        MainViewModel mainViewModel,
        double uiScaleFactor,
        Action<string?> openChatCallback,
        Action toggleMainCallback)
    {
        ArgumentNullException.ThrowIfNull(mainViewModel);
        ArgumentNullException.ThrowIfNull(openChatCallback);
        ArgumentNullException.ThrowIfNull(toggleMainCallback);

        InitializeComponent();

        _mainViewModel = mainViewModel;
        _openChatCallback = openChatCallback;
        _toggleMainCallback = toggleMainCallback;

        UiScale.Apply(WidgetRoot, uiScaleFactor);
        DataContext = _mainViewModel;

        SourceInitialized += OnSourceInitialized;
        Loaded += OnLoaded;
        SizeChanged += OnWindowSizeChanged;

        _mainViewModel.PropertyChanged += OnMainPropertyChanged;
        _mainViewModel.Chat.PropertyChanged += OnChatPropertyChanged;
        _mainViewModel.Chat.BotReplyCompleted += OnBotReplyCompleted;

        SyncVisualFallback();
        RefreshStatusVisuals();
        RefreshUnreadBadge();
        UpdateBreathingAnimation();
    }

    private void OnSourceInitialized(object? sender, EventArgs e)
    {
        var handle = new WindowInteropHelper(this).Handle;
        if (handle == IntPtr.Zero)
        {
            return;
        }

        // WS_EX_TOOLWINDOW：不进入 Alt+Tab 列表，避免主窗口最小化时被误激活抢占焦点。
        var exStyle = NativeMethods.GetWindowLong(handle, NativeMethods.GwlExStyle);
        _ = NativeMethods.SetWindowLong(handle, NativeMethods.GwlExStyle, exStyle | NativeMethods.WsExToolWindow);
    }

    private void OnLoaded(object sender, RoutedEventArgs e)
    {
        if (_hasInitialPlacement)
        {
            return;
        }

        _hasInitialPlacement = true;
        PositionAtBottomRightWorkArea();
    }

    private void PositionAtBottomRightWorkArea()
    {
        UpdateLayout();
        var workArea = SystemParameters.WorkArea;
        var width = ActualWidth > 0 ? ActualWidth : 240d;
        var height = ActualHeight > 0 ? ActualHeight : 76d;

        _adjustingAnchor = true;
        try
        {
            Left = Math.Max(workArea.Left + 12d, workArea.Right - width - 20d);
            Top = Math.Max(workArea.Top + 12d, workArea.Bottom - height - 20d);
        }
        finally
        {
            _adjustingAnchor = false;
        }
    }

    private void OnWindowSizeChanged(object sender, SizeChangedEventArgs e)
    {
        if (!_hasInitialPlacement || _adjustingAnchor || e.PreviousSize.Width <= 0 || e.PreviousSize.Height <= 0)
        {
            return;
        }

        var deltaWidth = e.NewSize.Width - e.PreviousSize.Width;
        var deltaHeight = e.NewSize.Height - e.PreviousSize.Height;
        if (Math.Abs(deltaWidth) < 0.5 && Math.Abs(deltaHeight) < 0.5)
        {
            return;
        }

        var workArea = SystemParameters.WorkArea;
        var maxLeft = Math.Max(workArea.Left + 8d, workArea.Right - e.NewSize.Width - 8d);
        var maxTop = Math.Max(workArea.Top + 8d, workArea.Bottom - e.NewSize.Height - 8d);

        _adjustingAnchor = true;
        try
        {
            Left = Math.Clamp(Left - deltaWidth, workArea.Left + 8d, maxLeft);
            Top = Math.Clamp(Top - deltaHeight, workArea.Top + 8d, maxTop);
        }
        finally
        {
            _adjustingAnchor = false;
        }
    }

    private void WidgetCapsule_MouseLeftButtonDown(object sender, MouseButtonEventArgs e)
    {
        if (IsInteractiveChild(e.OriginalSource as DependencyObject, WidgetCapsule))
        {
            return;
        }

        if (e.ClickCount == 2)
        {
            e.Handled = true;
            OpenChatAndDismissPreview();
            return;
        }

        if (e.ButtonState == MouseButtonState.Pressed)
        {
            var startLeft = Left;
            var startTop = Top;
            try
            {
                DragMove();
            }
            catch (InvalidOperationException)
            {
                // 鼠标在消息派发间隙已释放：忽略。
            }

            if (Math.Abs(Left - startLeft) < 6d && Math.Abs(Top - startTop) < 6d)
            {
                OpenChatAndDismissPreview();
            }
        }
    }

    private static bool IsInteractiveChild(DependencyObject? source, DependencyObject boundary)
    {
        var current = source;
        while (current is not null && !ReferenceEquals(current, boundary))
        {
            if (current is ButtonBase)
            {
                return true;
            }

            current = current is Visual or Visual3D
                ? VisualTreeHelper.GetParent(current)
                : LogicalTreeHelper.GetParent(current);
        }

        return false;
    }

    private void ToggleMainButton_Click(object sender, RoutedEventArgs e) => _toggleMainCallback();

    private void OpenChatButton_Click(object sender, RoutedEventArgs e) => OpenChatAndDismissPreview();

    private void MarkReadButton_Click(object sender, RoutedEventArgs e) => DismissPreviewAndMarkRead();

    private void OpenChatAndDismissPreview()
    {
        var targetId = _latestReplyMessageId;
        DismissPreviewAndMarkRead();
        _openChatCallback(targetId);
    }

    private void DismissPreviewAndMarkRead()
    {
        ReplyPreviewCard.Visibility = Visibility.Collapsed;
        _latestReplyMessageId = null;
        StopAlertPulse();
        _mainViewModel.Chat.AcknowledgeWidgetReplies();
        _ = _mainViewModel.Chat.MarkVisibleIncomingReadAsync();
        RefreshUnreadBadge();
    }

    private void OnMainPropertyChanged(object? sender, PropertyChangedEventArgs e)
    {
        if (e.PropertyName is nameof(MainViewModel.UseOpaqueFallback)
            or nameof(MainViewModel.IsSystemBlurAvailable)
            or nameof(MainViewModel.IsAnimationReduced))
        {
            SyncVisualFallback();
            UpdateBreathingAnimation();
            if (_mainViewModel.IsAnimationReduced || _mainViewModel.UseOpaqueFallback)
            {
                PulseHalo.BeginAnimation(OpacityProperty, null);
                PulseHalo.Opacity = _isAlerting && !_mainViewModel.UseOpaqueFallback ? 0.55 : 0;
            }
        }
        else if (string.Equals(e.PropertyName, nameof(MainViewModel.ConnectionTooltip), StringComparison.Ordinal))
        {
            RefreshStatusVisuals();
        }
    }

    private void OnChatPropertyChanged(object? sender, PropertyChangedEventArgs e)
    {
        switch (e.PropertyName)
        {
            case nameof(ChatViewModel.IsWidgetReplying):
            case nameof(ChatViewModel.IsOfflineCache):
            case nameof(ChatViewModel.IsDisconnected):
            case nameof(ChatViewModel.IsDegraded):
            case nameof(ChatViewModel.ConnectionStatusText):
                RefreshStatusVisuals();
                UpdateBreathingAnimation();
                break;

            case nameof(ChatViewModel.UnreadNotificationCount):
            case nameof(ChatViewModel.UnreadWidgetReplyCount):
                RefreshUnreadBadge();
                if (_mainViewModel.Chat.UnreadWidgetReplyCount == 0)
                {
                    ReplyPreviewCard.Visibility = Visibility.Collapsed;
                    _latestReplyMessageId = null;
                    StopAlertPulse();
                }
                break;
        }
    }

    private void OnBotReplyCompleted(object? sender, ChatMessageView reply)
    {
        _latestReplyMessageId = reply.MessageId;
        var summary = NormalizeSummary(reply.Content);
        ReplyPreviewText.Text = summary;
        ReplyPreviewCard.Visibility = Visibility.Visible;
        RefreshStatusVisuals();
        RefreshUnreadBadge();
        StartAlertPulse();
    }

    private static string NormalizeSummary(string content)
    {
        var singleLine = content
            .Replace("\r\n", " ", StringComparison.Ordinal)
            .Replace('\n', ' ')
            .Replace('\r', ' ')
            .Trim();

        return singleLine.Length <= PreviewMaxChars
            ? singleLine
            : string.Concat(singleLine.AsSpan(0, PreviewMaxChars), "\u2026");
    }

    private void SyncVisualFallback()
    {
        VisualPreferences.SetUseOpaqueFallback(this, _mainViewModel.UseOpaqueFallback);
    }

    private void RefreshStatusVisuals()
    {
        var chat = _mainViewModel.Chat;

        if (chat.IsWidgetReplying)
        {
            StatusSubtitleText.Text = I18n.T("widget.replying");
            StatusSubtitleText.SetResourceReference(System.Windows.Controls.TextBlock.ForegroundProperty, "Tks.Brush.Accent");
            StatusDot.SetResourceReference(System.Windows.Shapes.Shape.FillProperty, "Tks.Brush.Accent");
            return;
        }

        if (chat.IsOfflineCache)
        {
            StatusSubtitleText.Text = I18n.T("widget.offline");
            StatusSubtitleText.SetResourceReference(System.Windows.Controls.TextBlock.ForegroundProperty, "Tks.Brush.Danger");
            StatusDot.SetResourceReference(System.Windows.Shapes.Shape.FillProperty, "Tks.Brush.Danger");
            return;
        }

        if (chat.IsDisconnected || chat.IsDegraded)
        {
            StatusSubtitleText.Text = I18n.T("widget.disconnected");
            StatusSubtitleText.SetResourceReference(System.Windows.Controls.TextBlock.ForegroundProperty, "Tks.Brush.Danger");
            StatusDot.SetResourceReference(System.Windows.Shapes.Shape.FillProperty, "Tks.Brush.Danger");
            return;
        }

        var connectedText = I18n.T("conn.status.connected");
        if (string.Equals(chat.ConnectionStatusText, connectedText, StringComparison.Ordinal))
        {
            StatusSubtitleText.Text = I18n.T("widget.online");
            StatusSubtitleText.SetResourceReference(System.Windows.Controls.TextBlock.ForegroundProperty, "Tks.Brush.Success");
            StatusDot.SetResourceReference(System.Windows.Shapes.Shape.FillProperty, "Tks.Brush.Success");
            return;
        }

        StatusSubtitleText.Text = I18n.T("widget.connecting");
        StatusSubtitleText.SetResourceReference(System.Windows.Controls.TextBlock.ForegroundProperty, "Tks.Brush.TextSecondary");
        StatusDot.SetResourceReference(System.Windows.Shapes.Shape.FillProperty, "Tks.Brush.Accent");
    }

    private void RefreshUnreadBadge()
    {
        var totalUnread = _mainViewModel.Chat.UnreadWidgetReplyCount + _mainViewModel.Chat.UnreadNotificationCount;
        if (totalUnread <= 0)
        {
            UnreadBadge.Visibility = Visibility.Collapsed;
            UnreadCountText.Text = string.Empty;
            return;
        }

        UnreadCountText.Text = totalUnread > 99
            ? "99+"
            : totalUnread.ToString(CultureInfo.InvariantCulture);
        UnreadBadge.Visibility = Visibility.Visible;
    }

    private void UpdateBreathingAnimation()
    {
        StatusDot.BeginAnimation(OpacityProperty, null);
        if (_mainViewModel.IsAnimationReduced || _mainViewModel.UseOpaqueFallback)
        {
            StatusDot.Opacity = 1d;
            return;
        }

        var chat = _mainViewModel.Chat;
        if (chat.IsDisconnected || chat.IsDegraded || chat.IsOfflineCache)
        {
            StatusDot.Opacity = 1d;
            return;
        }

        var duration = chat.IsWidgetReplying ? TimeSpan.FromMilliseconds(650) : TimeSpan.FromMilliseconds(1600);
        var breathing = new DoubleAnimation(0.48, 1.0, new Duration(duration))
        {
            AutoReverse = true,
            RepeatBehavior = RepeatBehavior.Forever,
        };
        StatusDot.BeginAnimation(OpacityProperty, breathing);
    }

    private void StartAlertPulse()
    {
        _isAlerting = true;
        WidgetCapsule.SetResourceReference(System.Windows.Controls.Border.BorderBrushProperty, "Tks.Brush.ComposerRim");

        PulseHalo.BeginAnimation(OpacityProperty, null);
        if (_mainViewModel.IsAnimationReduced || _mainViewModel.UseOpaqueFallback)
        {
            PulseHalo.Opacity = _mainViewModel.UseOpaqueFallback ? 0d : 0.55d;
            return;
        }

        var pulse = new DoubleAnimation(0.18, 0.85, new Duration(TimeSpan.FromMilliseconds(750)))
        {
            AutoReverse = true,
            RepeatBehavior = new RepeatBehavior(4),
        };
        pulse.Completed += (_, _) =>
        {
            if (_isAlerting && !_mainViewModel.UseOpaqueFallback)
            {
                PulseHalo.Opacity = 0.45d;
            }
        };
        PulseHalo.BeginAnimation(OpacityProperty, pulse);
    }

    private void StopAlertPulse()
    {
        _isAlerting = false;
        PulseHalo.BeginAnimation(OpacityProperty, null);
        PulseHalo.Opacity = 0d;
        WidgetCapsule.SetResourceReference(System.Windows.Controls.Border.BorderBrushProperty, "Tks.Brush.GlassBorder");
    }

    /// <inheritdoc />
    protected override void OnClosed(EventArgs e)
    {
        _mainViewModel.PropertyChanged -= OnMainPropertyChanged;
        _mainViewModel.Chat.PropertyChanged -= OnChatPropertyChanged;
        _mainViewModel.Chat.BotReplyCompleted -= OnBotReplyCompleted;
        StatusDot.BeginAnimation(OpacityProperty, null);
        PulseHalo.BeginAnimation(OpacityProperty, null);
        base.OnClosed(e);
    }
}
