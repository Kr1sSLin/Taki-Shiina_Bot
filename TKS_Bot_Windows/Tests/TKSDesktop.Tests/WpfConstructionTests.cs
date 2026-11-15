using System.Windows;
using Microsoft.Extensions.DependencyInjection;
using TKSDesktop.ViewModels;
using TKSDesktop.App;
using TKSDesktop.Views;
using Xunit;

namespace TKSDesktop.Tests;

[CollectionDefinition("WpfConstruction", DisableParallelization = true)]
public sealed class WpfConstructionCollection;

[Collection("WpfConstruction")]
public sealed class WpfConstructionTests
{
    [Fact]
    public async Task ApplicationResources_WindowsAndPanels_CompleteLayout()
    {
        var completion = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var thread = new Thread(() =>
        {
            var root = Path.Combine(Path.GetTempPath(), "tks-wpf-" + Guid.NewGuid().ToString("N"));
            try
            {
                var app = new Application { ShutdownMode = ShutdownMode.OnExplicitShutdown };
                foreach (var dictionary in new[] { "Controls", "DoodleBackground" })
                {
                    app.Resources.MergedDictionaries.Add(new ResourceDictionary
                    {
                        Source = new Uri($"pack://application:,,,/TKSDesktop;component/Resources/Themes/{dictionary}.xaml"),
                    });
                }

                var paths = new AppPaths(root, new Dictionary<string, string?>
                {
                    [AppPaths.EnvConfigDir] = Path.Combine(root, "config"),
                    [AppPaths.EnvDataDir] = Path.Combine(root, "data"),
                    [AppPaths.EnvStateDir] = Path.Combine(root, "state"),
                });
                paths.EnsureDirectories();
                M5VisualTests.CheckResources(app, root);
                var provider = AppBootstrap.BuildServiceProvider(CliOptions.Parse([]), paths);
                try
                {
                    var login = new LoginWindow(provider) { ShowActivated = false, ShowInTaskbar = false };
                    login.Show();
                    login.UpdateLayout();
                    Assert.True(login.IsVisible);
                    login.WindowState = WindowState.Minimized;
                    login.ShowWindow(null);
                    Assert.True(login.IsVisible);
                    Assert.Equal(WindowState.Normal, login.WindowState);
                    login.Hide();
                    login.ShowWindow(null);
                    Assert.True(login.IsVisible);
                    login.Hide();
                    var main = new MainWindow(provider) { ShowActivated = false, ShowInTaskbar = false };
                    main.Show();
                    main.UpdateLayout();
                    Assert.True(main.IsVisible);
                    // 液态玻璃契约（PRD 4.2 / 5.3 / 5.9）：侧栏 240 宽、导航顺序与 184×56、紫色令牌日夜值、礼物 5 个矢量
                    Assert.Equal(240, ((System.Windows.Controls.Grid)main.FindName("RootGrid")).ColumnDefinitions[0].ActualWidth);
                    var navButtons = new[] { "ChatNav", "ProfileNav", "HistoryNav", "NotificationsNav", "SettingsNav" }
                        .Select(name => (System.Windows.Controls.RadioButton)main.FindName(name)).ToArray();
                    Assert.Equal(["聊天", "我的陪伴", "历史与记忆", "通知中心", "设置"], navButtons.Select(b => b.Content));
                    Assert.All(navButtons, b => { Assert.Equal(184, b.ActualWidth); Assert.Equal(56, b.ActualHeight); });
                    Assert.Equal(navButtons.OrderBy(b => b.TranslatePoint(new Point(), main).Y), navButtons);
                    var tokens = new Dictionary<string, (string Day, string Night)>
                    {
                        ["Background"] = ("#F3EDFB", "#0A0A14"),
                        ["Surface"] = ("#FBF8FF", "#12121E"),
                        ["SurfaceAlt"] = ("#E7DFF1", "#26263A"),
                        ["Accent"] = ("#7C5CB0", "#A0A0E0"),
                        ["AccentSoft"] = ("#E6D9F7", "#2E2E5C"),
                        ["TextPrimary"] = ("#1F1B27", "#DCDCE6"),
                        ["TextSecondary"] = ("#4A4457", "#B4B4CC"),
                        ["Border"] = ("#D5CBDF", "#303045"),
                        ["Success"] = ("#28623C", "#A7D8B0"),
                    };
                    foreach (var dark in new[] { false, true })
                    {
                        ThemeApplier.Apply(app.Resources, dark);
                        foreach (var (name, value) in tokens)
                        {
                            var expected = (System.Windows.Media.Color)System.Windows.Media.ColorConverter.ConvertFromString(dark ? value.Night : value.Day);
                            Assert.Equal(expected, ((System.Windows.Media.SolidColorBrush)app.Resources[$"Tks.Brush.{name}"]).Color);
                        }
                    }
                    ThemeApplier.Apply(app.Resources, false);
                    var giftImages = new GiftImageConverter();
                    foreach (var gift in new[] { "coffee", "noodles", "gamepad", "white_dragon", "energy_bar" })
                        Assert.IsType<System.Windows.Media.DrawingImage>(giftImages.Convert(gift, typeof(System.Windows.Media.ImageSource), null!, System.Globalization.CultureInfo.InvariantCulture));
                    // C3/C4：设置页已删除的两句文案不得再出现
                    Assert.DoesNotContain(I18n.AllKeys.Select(I18n.T), text => text.Contains("外观一致，操作习惯由你决定") || text.Contains("颜色与圆角随主题同步切换"));
                    var chatPane = (ChatView)main.FindName("ChatPane");
                    if (Environment.GetEnvironmentVariable("TKS_COMPOSER_PREVIEW_DIR") is { Length: > 0 } shellPreviewDir)
                    {
                        Directory.CreateDirectory(shellPreviewDir);
                        main.Width = 1056;
                        main.Height = 744;
                        var chat = provider.GetRequiredService<ChatViewModel>();
                        chat.LevelDisplayName = "黑白骑士";
                        chat.ContinuousDays = 33;
                        chat.PointsBalance = 532;
                        chat.Messages.Add(new MessageItemViewModel(new TKSDesktop.Core.Services.ChatMessageView(
                            "preview-1", "assistant", "text", "早。\n今天想从哪件小事开始？", "sent", DateTimeOffset.Now.ToUnixTimeMilliseconds(), null, null, null, false, false, [])));
                        chat.Messages.Add(new MessageItemViewModel(new TKSDesktop.Core.Services.ChatMessageView(
                            "preview-2", "user", "text", "先把手头的事做完，\n然后去喝杯咖啡。", "sent", DateTimeOffset.Now.ToUnixTimeMilliseconds(), null, null, null, false, false, [])));
                        chat.Messages.Add(new MessageItemViewModel(new TKSDesktop.Core.Services.ChatMessageView(
                            "preview-3", "assistant", "text", "行。慢慢来。\n做完了再跟我说。", "sent", DateTimeOffset.Now.ToUnixTimeMilliseconds(), null, null, null, false, false, [])));
                        ThemeApplier.Apply(app.Resources, false);
                        main.UpdateLayout();
                        SavePreview((FrameworkElement)main.Content, Path.Combine(shellPreviewDir, "shell-chat-day.png"));
                        ThemeApplier.Apply(app.Resources, true);
                        main.UpdateLayout();
                        SavePreview((FrameworkElement)main.Content, Path.Combine(shellPreviewDir, "shell-chat-night.png"));
                        ThemeApplier.Apply(app.Resources, false);
                        var host = (System.Windows.Controls.ContentControl)main.FindName("PageHost");
                        ((FrameworkElement)main.FindName("ChatSurface")).Visibility = Visibility.Collapsed;
                        host.Content = new SettingsView { DataContext = provider.GetRequiredService<SettingsViewModel>() };
                        host.Visibility = Visibility.Visible;
                        ((System.Windows.Controls.RadioButton)main.FindName("SettingsNav")).IsChecked = true;
                        main.UpdateLayout();
                        SavePreview((FrameworkElement)main.Content, Path.Combine(shellPreviewDir, "shell-settings-day.png"));
                        ThemeApplier.Apply(app.Resources, true);
                        main.UpdateLayout();
                        SavePreview((FrameworkElement)main.Content, Path.Combine(shellPreviewDir, "shell-settings-night.png"));
                        ThemeApplier.Apply(app.Resources, false);
                        host.Content = new ProfileView { DataContext = new { LevelName = "黑白骑士", ContinuousDaysText = "已连续陪伴 33 天", ProgressPercent = 55d, ProgressToNextText = "距离功夫大师，还差 27 天", PointsLabel = "积分余额", Balance = 532, MakeupBalanceText = "1 / 12", LedgerTitleText = "积分流水", MakeupUseText = "使用补签卡" } };
                        ((System.Windows.Controls.RadioButton)main.FindName("ProfileNav")).IsChecked = true;
                        main.UpdateLayout();
                        SavePreview((FrameworkElement)main.Content, Path.Combine(shellPreviewDir, "shell-profile-day.png"));
                        host.Content = null;
                        host.Visibility = Visibility.Collapsed;
                        ((FrameworkElement)main.FindName("ChatSurface")).Visibility = Visibility.Visible;
                        ((System.Windows.Controls.RadioButton)main.FindName("ChatNav")).IsChecked = true;
                        chat.Messages.Clear();
                    }
                    var composer = (System.Windows.Controls.Border)chatPane.FindName("ComposerCapsule");
                    Assert.True(composer.MinHeight >= 56);
                    Assert.NotNull(chatPane.FindName("EmojiButton"));
                    Assert.NotNull(chatPane.FindName("AddImageButton"));
                    Assert.NotNull(chatPane.FindName("SendButton"));
                    // Alt release after restoring a menu-less window is consumed;
                    // Alt+Space and close commands still reach normal processing.
                    var hook = typeof(MainWindow).GetMethod("WindowMessageHook",
                        System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.NonPublic)!;
                    object[] altRelease = [IntPtr.Zero, 0x0112, new IntPtr(0xF100), IntPtr.Zero, false];
                    hook.Invoke(main, altRelease);
                    Assert.True((bool)altRelease[4]);
                    foreach (var command in new[] { (0xF100, 32), (0xF060, 0) })
                    {
                        object[] args = [IntPtr.Zero, 0x0112, new IntPtr(command.Item1), new IntPtr(command.Item2), false];
                        hook.Invoke(main, args);
                        Assert.False((bool)args[4]);
                    }
                    // Reference composer uses vector icons, never the old text buttons.
                    foreach (var name in new[] { "EmojiButton", "AddImageButton", "SendButton" })
                    {
                        var iconButton = (System.Windows.Controls.Button)chatPane.FindName(name);
                        Assert.IsType<System.Windows.Controls.Viewbox>(iconButton.Content);
                        Assert.False(string.IsNullOrWhiteSpace(System.Windows.Automation.AutomationProperties.GetName(iconButton)));
                    }
                    var emojiButton = (System.Windows.Controls.Button)chatPane.FindName("EmojiButton");
                    Assert.Equal(System.Windows.Media.Colors.Transparent,
                        ((System.Windows.Media.SolidColorBrush)emojiButton.Background).Color);
                    var inputBox = (System.Windows.Controls.TextBox)chatPane.FindName("InputBox");
                    Assert.Equal(new Thickness(0), inputBox.BorderThickness);
                    Assert.Equal(System.Windows.Media.Colors.Transparent,
                        ((System.Windows.Media.SolidColorBrush)inputBox.Background).Color);
                    // Wide windows must keep semicircular ends, not scale into an ellipse.
                    foreach (var width in new[] { 520d, 900d, 1400d })
                    {
                        main.Width = width;
                        main.UpdateLayout();
                        Assert.Equal(composer.ActualHeight / 2, composer.CornerRadius.TopLeft, 1);
                        foreach (var name in new[] { "EmojiButton", "AddImageButton", "SendButton" })
                        {
                            var button = (FrameworkElement)chatPane.FindName(name);
                            var bounds = button.TransformToAncestor(composer).TransformBounds(new Rect(button.RenderSize));
                            Assert.Equal(button.ActualWidth, button.ActualHeight, 1);
                            Assert.True(button.ActualHeight / composer.ActualHeight is >= 0.60 and <= 0.70,
                                $"width={width}, button={button.ActualHeight}, composer={composer.ActualHeight}");
                            Assert.True(bounds.Top >= 8 && bounds.Bottom <= composer.ActualHeight - 8);
                        }
                        if (Environment.GetEnvironmentVariable("TKS_COMPOSER_PREVIEW_DIR") is { Length: > 0 } previewDir)
                        {
                            Directory.CreateDirectory(previewDir);
                            var bitmap = new System.Windows.Media.Imaging.RenderTargetBitmap(
                                (int)Math.Ceiling(composer.ActualWidth), (int)Math.Ceiling(composer.ActualHeight),
                                96, 96, System.Windows.Media.PixelFormats.Pbgra32);
                            bitmap.Render(composer);
                            var png = new System.Windows.Media.Imaging.PngBitmapEncoder();
                            png.Frames.Add(System.Windows.Media.Imaging.BitmapFrame.Create(bitmap));
                            using var file = File.Create(Path.Combine(previewDir, $"composer-{width:0}.png"));
                            png.Save(file);
                        }
                    }
                    var filterFactory = typeof(ChatView).GetMethod(
                        "BuildImageDialogFilter",
                        System.Reflection.BindingFlags.Static | System.Reflection.BindingFlags.NonPublic);
                    // Exercise image-based picker insertion rather than Button.Content text.
                    typeof(ChatView).GetMethod("InsertEmoji_Click",
                        System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.NonPublic)!
                        .Invoke(chatPane, [new System.Windows.Controls.Button { Tag = "😀" }, new RoutedEventArgs()]);
                    Assert.Equal("😀", inputBox.Text);
                    inputBox.Clear();
                    if (Environment.GetEnvironmentVariable("TKS_COMPOSER_PREVIEW_DIR") is { Length: > 0 } emojiPreviewDir)
                    {
                        main.Width = 900;
                        provider.GetRequiredService<ChatViewModel>().IsEmojiPanelOpen = true;
                        main.UpdateLayout();
                        var panel = (FrameworkElement)chatPane.FindName("EmojiPanel");
                        var bitmap = new System.Windows.Media.Imaging.RenderTargetBitmap(
                            (int)Math.Ceiling(panel.ActualWidth), (int)Math.Ceiling(panel.ActualHeight),
                            96, 96, System.Windows.Media.PixelFormats.Pbgra32);
                        bitmap.Render(panel);
                        var png = new System.Windows.Media.Imaging.PngBitmapEncoder();
                        png.Frames.Add(System.Windows.Media.Imaging.BitmapFrame.Create(bitmap));
                        using var file = File.Create(Path.Combine(emojiPreviewDir, "emoji-panel.png"));
                        png.Save(file);
                        provider.GetRequiredService<ChatViewModel>().IsEmojiPanelOpen = false;
                    }
                    var filter = Assert.IsType<string>(filterFactory!.Invoke(null, null));
                    var filterParts = filter.Split('|');
                    Assert.Equal(2, filterParts.Length);
                    Assert.Contains("*.jpg", filterParts[1], StringComparison.OrdinalIgnoreCase);
                    Assert.Contains("*.jpeg", filterParts[1], StringComparison.OrdinalIgnoreCase);
                    Assert.Contains("*.png", filterParts[1], StringComparison.OrdinalIgnoreCase);
                    chatPane.OpenSearch();
                    main.UpdateLayout();
                    Assert.Equal(Visibility.Visible, ((FrameworkElement)chatPane.FindName("SearchPanel")).Visibility);
                    Assert.True(provider.GetRequiredService<ChatViewModel>().IsSearchOpen);
                    provider.GetRequiredService<ChatViewModel>().CloseSearchCommand.Execute(null);
                    main.Width = 520;
                    main.Height = 640;
                    main.UpdateLayout();
                    Assert.True(((FrameworkElement)main.Content).ActualWidth > 0);
                    var actionStrip = (System.Windows.Controls.WrapPanel)main.FindName("ActionStrip");
                    foreach (var scale in new[] { 1d, 1.25d, 1.5d, 2d })
                    {
                        ((FrameworkElement)main.Content).LayoutTransform = new System.Windows.Media.ScaleTransform(scale, scale);
                        main.Width = 520 * scale;
                        main.Height = 640 * scale;
                        main.UpdateLayout();
                        var settings = new SettingsView { DataContext = provider.GetRequiredService<SettingsViewModel>() };
                        settings.LayoutTransform = new System.Windows.Media.ScaleTransform(scale, scale);
                        settings.Measure(new Size(720 * scale, 620 * scale));
                        settings.Arrange(new Rect(0, 0, 720 * scale, 620 * scale));
                        settings.UpdateLayout();
                        // 设置改为嵌入主窗口，避免此隔离布局检查访问服务器。
                        Func<FrameworkElement> createSettings = () => new SettingsView { DataContext = provider.GetRequiredService<SettingsViewModel>() };
                        typeof(MainWindow).GetMethod("ShowEmbedded", System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.NonPublic)!
                            .Invoke(main, [createSettings, "settings.title", null]);
                        var settingsHost = (System.Windows.Controls.ContentControl)main.FindName("PageHost");
                        main.UpdateLayout();
                        Assert.IsType<SettingsView>(settingsHost.Content);
                        Assert.Equal(Visibility.Visible, settingsHost.Visibility);
                        Assert.Equal(Visibility.Collapsed, ((FrameworkElement)main.FindName("ChatSurface")).Visibility);
                        typeof(MainWindow).GetMethod("ShowChat", System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.NonPublic)!.Invoke(main, null);
                        main.UpdateLayout();
                        var launcher = (System.Windows.Controls.Button)main.FindName("InteractionLauncher");
                        var point = launcher.TranslatePoint(new Point(launcher.ActualWidth / 2, launcher.ActualHeight / 2), main);
                        var hit = main.InputHitTest(point) as DependencyObject;
                        Assert.NotNull(hit);
                        Assert.True(ReferenceEquals(hit, launcher) || launcher.IsAncestorOf(hit));
                        Assert.NotNull(launcher.Command);
                        Assert.True(launcher.Command.CanExecute(null));
                        // 此布局检查使用未登录夹具，不触发需要网络的礼物加载。
                        var overlay = (FrameworkElement)main.FindName("InteractionOverlay");
                        overlay.Visibility = Visibility.Visible;
                        main.UpdateLayout();
                        Assert.Equal(Visibility.Visible, overlay.Visibility);
                        provider.GetRequiredService<InteractionMenuViewModel>().CloseCommand.Execute(null);
                        Assert.Equal(Visibility.Collapsed, overlay.Visibility);
                        foreach (FrameworkElement button in actionStrip.Children)
                        {
                            var bounds = button.TransformToAncestor(actionStrip).TransformBounds(new Rect(button.RenderSize));
                            Assert.True(bounds.Right <= actionStrip.ActualWidth + 1);
                            Assert.True(bounds.Bottom <= actionStrip.ActualHeight + 1);
                        }
                    }
                    main.Hide();
                    foreach (var panel in new FrameworkElement[]
                    {
                        new SettingsView(), new HistoryView(), new ProfileView(),
                        new RemindersView(), new InteractionMenu(), new ChatView(),
                    })
                    {
                        panel.Measure(new Size(800, 800));
                        panel.Arrange(new Rect(0, 0, 800, 800));
                        panel.UpdateLayout();
                    }
                    var chatView = new ChatView
                    {
                        DataContext = provider.GetRequiredService<ChatViewModel>(),
                        Background = (System.Windows.Media.Brush)app.Resources["Tks.Brush.Background"]
                    };
                    var historyList = (System.Windows.Controls.ItemsControl)chatView.FindName("MessageItems");
                    historyList.ItemsSource = Enumerable.Range(0, 10050).Select(index =>
                        new MessageItemViewModel(new TKSDesktop.Core.Services.ChatMessageView(
                            "virtual-" + index.ToString("D5", CultureInfo.InvariantCulture), "assistant", "text", "恢复的历史 " + index, "sent", index / 2,
                            null, null, null, false, false, []))).ToArray();
                    chatView.Measure(new Size(600, 400));
                    chatView.Arrange(new Rect(0, 0, 600, 400));
                    chatView.UpdateLayout();
                    var realized = Enumerable.Range(0, 10050).Count(index => historyList.ItemContainerGenerator.ContainerFromIndex(index) is not null);
                    Assert.InRange(realized, 1, 100);
                    var pendingVisuals = new Queue<DependencyObject>();
                    pendingVisuals.Enqueue(historyList);
                    System.Windows.Controls.VirtualizingPanel? virtualPanel = null;
                    while (pendingVisuals.TryDequeue(out var visual))
                    {
                        if (visual is System.Windows.Controls.VirtualizingPanel found) { virtualPanel = found; break; }
                        for (var child = 0; child < System.Windows.Media.VisualTreeHelper.GetChildrenCount(visual); child++)
                            pendingVisuals.Enqueue(System.Windows.Media.VisualTreeHelper.GetChild(visual, child));
                    }
                    Assert.NotNull(virtualPanel);
                    virtualPanel.BringIndexIntoViewPublic(10049);
                    chatView.UpdateLayout();
                    var historyScroll = (System.Windows.Controls.ScrollViewer)historyList.Template.FindName("MessageScrollViewer", historyList);
                    historyScroll.ScrollToEnd();
                    chatView.UpdateLayout();
                    chatView.Dispatcher.Invoke(() => { }, System.Windows.Threading.DispatcherPriority.ContextIdle);
                    chatView.UpdateLayout();
                    Assert.NotNull(historyList.ItemContainerGenerator.ContainerFromIndex(10049));
                    var lastContainer = (FrameworkElement)historyList.ItemContainerGenerator.ContainerFromIndex(10049);
                    var lastBounds = lastContainer.TransformToAncestor(historyList).TransformBounds(new Rect(lastContainer.RenderSize));
                    Assert.True(lastBounds.Top < historyList.ActualHeight && lastBounds.Bottom > 0);
                    // Recycling cleanup is deferred; bounded realization matters, not immediate eviction of row 0.
                    Assert.InRange(Enumerable.Range(0, 10050).Count(index => historyList.ItemContainerGenerator.ContainerFromIndex(index) is not null), 1, 100);
                    if (Environment.GetEnvironmentVariable("TKS_COMPOSER_PREVIEW_DIR") is { Length: > 0 } historyPreviewDir)
                    {
                        var bitmap = new System.Windows.Media.Imaging.RenderTargetBitmap(600, 400, 96, 96, System.Windows.Media.PixelFormats.Pbgra32);
                        bitmap.Render(chatView);
                        var encoder = new System.Windows.Media.Imaging.PngBitmapEncoder();
                        encoder.Frames.Add(System.Windows.Media.Imaging.BitmapFrame.Create(bitmap));
                        using var output = File.Create(Path.Combine(historyPreviewDir, "p2-history-last-page.png"));
                        encoder.Save(output);
                    }
                    var messageTemplate = (DataTemplate)chatView.Resources["Tks.MessageTemplate"];
                    foreach (var role in new[] { "user", "assistant" })
                    {
                        var bubble = (FrameworkElement)messageTemplate.LoadContent();
                        bubble.DataContext = new TKSDesktop.ViewModels.MessageItemViewModel(
                            new TKSDesktop.Core.Services.ChatMessageView(
                                "layout-" + role, role, "text", "Layout probe", "sent", 0,
                                null, null, null, false, false, []));
                        bubble.Measure(new Size(600, 800));
                        bubble.Arrange(new Rect(0, 0, 600, 800));
                        bubble.UpdateLayout();
                    }
                    app.Shutdown();
                }
                finally
                {
                    provider.DisposeAsync().AsTask().GetAwaiter().GetResult();
                }

                app.Shutdown();
                completion.SetResult();
            }
            catch (Exception ex)
            {
                completion.SetException(ex);
            }
            finally
            {
                if (Directory.Exists(root))
                {
                    Directory.Delete(root, recursive: true);
                }
            }
        })
        {
            IsBackground = true,
        };
        thread.SetApartmentState(ApartmentState.STA);
        thread.Start();
        await completion.Task.WaitAsync(TimeSpan.FromSeconds(30));
    }

    private static void SavePreview(FrameworkElement element, string path)
    {
        var bitmap = new System.Windows.Media.Imaging.RenderTargetBitmap(
            (int)Math.Ceiling(element.ActualWidth), (int)Math.Ceiling(element.ActualHeight),
            96, 96, System.Windows.Media.PixelFormats.Pbgra32);
        bitmap.Render(element);
        var encoder = new System.Windows.Media.Imaging.PngBitmapEncoder();
        encoder.Frames.Add(System.Windows.Media.Imaging.BitmapFrame.Create(bitmap));
        using var file = File.Create(path);
        encoder.Save(file);
    }
}
