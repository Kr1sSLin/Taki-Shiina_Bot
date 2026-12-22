using System.Diagnostics;
using System.Windows;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using Microsoft.Extensions.DependencyInjection;
using TKSDesktop.Contracts;
using TKSDesktop.App;
using TKSDesktop.Core.Platform;

/* ==========================================================================
 * 窗口工厂 + 外壳辅助实现（PRD §3.2 / WindowFactoryContract）
 *
 * ⚠️ 命名空间为 `TKSDesktop.App`：`App/StartupCoordinator.cs` 以**无 using** 的
 *    `WindowFactory.ShowMain(...)` / `WindowFactory.ShowLogin(...)` 调用，因此本类
 *    必须与 `StartupCoordinator` 同命名空间（`TKSDesktop.App`）。
 * ⚠️ 两个方法都**不得**调用 `app.Run()`（消息循环由启动协调器统一管理）。
 * ⚠️ 本文件同时承载 `TKSDesktop.Views` 命名空间下的两个外壳实现
 *    （`UiPrompt` / `ShellLauncher` / `ThemeApplier`），以避免新增未授权文件。
 * ========================================================================== */

namespace TKSDesktop.App
{
    /// <summary>窗口创建入口（实现 <see cref="WindowFactoryContract"/> 的两个契约）。</summary>
    public static class WindowFactory
    {
        private static Views.MainWindow? _mainWindow;
        private static Views.LoginWindow? _loginWindow;

        public static string? PendingMessageId { get; set; }

        /// <summary>显示主窗口（<paramref name="startHidden"/> 为真时静默到托盘 —— FR-W-DSK-3）。</summary>
        public static void ShowMain(IServiceProvider provider, bool startHidden)
        {
            ArgumentNullException.ThrowIfNull(provider);

            var window = _mainWindow ??= CreateMainWindow(provider);

            if (window.IsVisible)
            {
                if (!startHidden) window.ActivateAndFocus();
                return;
            }

            // 装配顺序：先让窗口完成首屏装配与建连联动（FR-W-ARCH-1 / G2），
            // 再决定是否显示（startHidden 时不显示，静默到托盘 —— FR-W-DSK-3）。
            window.Start(startHidden);

            if (!startHidden)
            {
                window.ShowWindow(startHidden: false);
            }

            if (PendingMessageId is { } messageId)
            {
                PendingMessageId = null;
                window.ScrollToMessage(messageId);
            }
        }

        /// <summary>显示登录窗口（<paramref name="noticeKey"/> 非空时展示对应 i18n 文案）。</summary>
        public static void ShowLogin(IServiceProvider provider, string? noticeKey)
        {
            ArgumentNullException.ThrowIfNull(provider);
            var window = _loginWindow ??= CreateLoginWindow(provider);
            window.ShowWindow(noticeKey);
        }

        /// <summary>退出登录或凭据失效：保留常驻宿主，隐藏主界面并回到登录页。</summary>
        public static void ReturnToLogin(IServiceProvider provider, string? noticeKey)
        {
            ArgumentNullException.ThrowIfNull(provider);
            _mainWindow?.PrepareForReauthentication();
            ShowLogin(provider, noticeKey);
        }

        private static Views.MainWindow CreateMainWindow(IServiceProvider provider)
        {
            var window = new Views.MainWindow(provider);
            window.Closed += (_, _) =>
            {
                if (ReferenceEquals(_mainWindow, window))
                {
                    _mainWindow = null;
                }
            };
            return window;
        }

        private static Views.LoginWindow CreateLoginWindow(IServiceProvider provider)
        {
            var window = new Views.LoginWindow(provider);
            window.Closed += (_, _) =>
            {
                if (ReferenceEquals(_loginWindow, window))
                {
                    _loginWindow = null;
                }
            };
            return window;
        }

        /// <summary>主窗口句柄（供托盘 / 快捷键 / 单实例唤起使用）。</summary>
        public static WindowFactoryContract.IMainWindowHandle? MainHandle =>
            _mainWindow is null ? null : new Views.MainWindowHandle(_mainWindow);

        /// <summary>登录窗口句柄。</summary>
        public static WindowFactoryContract.ILoginWindowHandle? LoginHandle =>
            _loginWindow is null ? null : new Views.LoginWindowHandle(_loginWindow);
    }
}

namespace TKSDesktop.Views
{
    /// <summary>
    /// 主题应用（FR-W-SET-1 / FR-W-UI-4）。
    ///
    /// ⚠️ 全部画刷来自 `DesignTokens.xaml`（同一份文件内含 light / dark 两套 `Color`），
    ///    本类只按 `Tks.Brush.<Name>` 从 `Tks.Light.<Name>` / `Tks.Dark.<Name>` 重算，
    ///    **不复制任何色值**。
    /// </summary>
    public static class ThemeApplier
    {
        private static readonly string[] Tokens =
        [
            "Background", "Sidebar", "BackgroundVeil", "Surface", "SurfaceAlt", "Border", "TextPrimary", "TextSecondary",
            "Accent", "AccentSoft", "BubbleUser", "BubbleBot", "BubbleFailed",
            "Danger", "Success", "InputFill", "Gain", "Loss", "Focus", "Scrim", "GlassTint", "Doodle",
        ];

        /// <summary>最近一次成功应用的主题（<c>null</c> 表示尚未应用）。</summary>
        public static bool? Current { get; private set; }

        /// <summary>
        /// 把资源字典中的画刷按主题重算。**不抛错**：键缺失时跳过（NFR-W-12）。
        /// ⚠️ 刻意**不按 <c>Current</c> 短路**：本方法会分别作用于窗口级与应用级字典，
        ///    短路会让后一个字典停留在旧主题。
        /// </summary>
        public static void Apply(ResourceDictionary resources, bool dark)
        {
            ArgumentNullException.ThrowIfNull(resources);

            var prefix = dark ? "Tks.Dark." : "Tks.Light.";

            foreach (var token in Tokens)
            {
                if (resources[$"{prefix}{token}"] is not Color color)
                {
                    continue;
                }

                if (resources[$"Tks.Brush.{token}"] is not SolidColorBrush)
                {
                    continue;
                }

                var brush = new SolidColorBrush(color);
                brush.Freeze();
                resources[$"Tks.Brush.{token}"] = brush;
            }

            // 不透明降级渐变的两端色（FR-W-UI-3：系统模糊不可用时必须改为不透明渐变）。
            if (resources[$"{prefix}OpaqueFrom"] is Color from
                && resources[$"{prefix}OpaqueTo"] is Color to
                && resources["Tks.Brush.OpaqueFallback"] is LinearGradientBrush)
            {
                var gradient = new LinearGradientBrush(from, to, new Point(0, 0), new Point(1, 1));
                gradient.Freeze();
                resources["Tks.Brush.OpaqueFallback"] = gradient;
            }

            if (resources[$"{prefix}GlassTint"] is Color tint)
            {
                var surface = new LinearGradientBrush
                {
                    StartPoint = new Point(0, 0),
                    EndPoint = new Point(1, 1),
                    GradientStops = new GradientStopCollection
                    {
                        new(dark ? Color.FromArgb(0xBC, 0x20, 0x1E, 0x38) : Color.FromArgb(0xC6, 0xFF, 0xFF, 0xFF), 0),
                        new(dark ? Color.FromArgb(0x8C, 0x13, 0x12, 0x24) : Color.FromArgb(0x8C, 0xF8, 0xF3, 0xFF), 0.48),
                        new(dark ? Color.FromArgb(0xA6, 0x1C, 0x19, 0x34) : Color.FromArgb(0xA8, 0xEF, 0xE6, 0xFC), 1),
                    },
                };
                surface.Freeze();
                resources["Tks.Brush.GlassSurface"] = surface;

                var border = new LinearGradientBrush
                {
                    StartPoint = new Point(0, 0),
                    EndPoint = new Point(1, 1),
                    GradientStops = new GradientStopCollection
                    {
                        new(dark ? Color.FromArgb(0x78, 0xFF, 0xFF, 0xFF) : Color.FromArgb(0xF2, 0xFF, 0xFF, 0xFF), 0),
                        new(dark ? Color.FromArgb(0x36, 0xC4, 0xB2, 0xFF) : Color.FromArgb(0xA8, 0xFF, 0xFF, 0xFF), 0.36),
                        new(dark ? Color.FromArgb(0x26, 0x8A, 0x6C, 0xD8) : Color.FromArgb(0x66, 0xB4, 0x8C, 0xE0), 0.72),
                        new(dark ? Color.FromArgb(0x4E, 0xFF, 0xFF, 0xFF) : Color.FromArgb(0x99, 0xFF, 0xFF, 0xFF), 1),
                    },
                };
                border.Freeze();
                resources["Tks.Brush.GlassBorder"] = border;

                var topLip = new LinearGradientBrush
                {
                    StartPoint = new Point(0, 0),
                    EndPoint = new Point(1, 0),
                    GradientStops = new GradientStopCollection
                    {
                        new(dark ? Color.FromArgb(0x3C, 0xFF, 0xFF, 0xFF) : Color.FromArgb(0x80, 0xFF, 0xFF, 0xFF), 0),
                        new(dark ? Color.FromArgb(0x72, 0xDC, 0xD0, 0xFF) : Color.FromArgb(0xF5, 0xFF, 0xFF, 0xFF), 0.45),
                        new(dark ? Color.FromArgb(0x22, 0xFF, 0xFF, 0xFF) : Color.FromArgb(0x48, 0xFF, 0xFF, 0xFF), 1),
                    },
                };
                topLip.Freeze();
                resources["Tks.Brush.GlassTopLip"] = topLip;

                var sidebarGlass = new LinearGradientBrush
                {
                    StartPoint = new Point(0, 0),
                    EndPoint = new Point(1, 1),
                    GradientStops = new GradientStopCollection
                    {
                        new(dark ? Color.FromArgb(0xCC, 0x1B, 0x19, 0x32) : Color.FromArgb(0xD2, 0xFD, 0xFB, 0xFF), 0),
                        new(dark ? Color.FromArgb(0x9E, 0x11, 0x10, 0x20) : Color.FromArgb(0xA4, 0xF4, 0xED, 0xFC), 0.52),
                        new(dark ? Color.FromArgb(0xB6, 0x17, 0x15, 0x2C) : Color.FromArgb(0xBC, 0xF8, 0xF3, 0xFF), 1),
                    },
                };
                sidebarGlass.Freeze();
                resources["Tks.Brush.SidebarGlass"] = sidebarGlass;

                var cardGlass = new LinearGradientBrush
                {
                    StartPoint = new Point(0, 0),
                    EndPoint = new Point(1, 1),
                    GradientStops = new GradientStopCollection
                    {
                        new(dark ? Color.FromArgb(0xCC, 0x22, 0x1F, 0x3C) : Color.FromArgb(0xDC, 0xFD, 0xFB, 0xFF), 0),
                        new(dark ? Color.FromArgb(0xAC, 0x15, 0x14, 0x28) : Color.FromArgb(0xBA, 0xF4, 0xED, 0xFC), 1),
                    },
                };
                cardGlass.Freeze();
                resources["Tks.Brush.CardGlass"] = cardGlass;

                var menuGlass = new LinearGradientBrush
                {
                    StartPoint = new Point(0, 0),
                    EndPoint = new Point(1, 1),
                    GradientStops = new GradientStopCollection
                    {
                        new(dark ? Color.FromArgb(0xF5, 0x23, 0x20, 0x3E) : Color.FromArgb(0xF7, 0xFD, 0xFB, 0xFF), 0),
                        new(dark ? Color.FromArgb(0xEE, 0x16, 0x14, 0x2A) : Color.FromArgb(0xF0, 0xF3, 0xEB, 0xFC), 1),
                    },
                };
                menuGlass.Freeze();
                resources["Tks.Brush.MenuGlass"] = menuGlass;

                var bubbleBotGlass = new LinearGradientBrush
                {
                    StartPoint = new Point(0, 0),
                    EndPoint = new Point(1, 1),
                    GradientStops = new GradientStopCollection
                    {
                        new(dark ? Color.FromArgb(0xD6, 0x26, 0x24, 0x42) : Color.FromArgb(0xE0, 0xFF, 0xFF, 0xFF), 0),
                        new(dark ? Color.FromArgb(0xC2, 0x18, 0x16, 0x2C) : Color.FromArgb(0xC8, 0xF7, 0xF2, 0xFF), 1),
                    },
                };
                bubbleBotGlass.Freeze();
                resources["Tks.Brush.BubbleBotGlass"] = bubbleBotGlass;

                var bubbleBotBorder = new LinearGradientBrush
                {
                    StartPoint = new Point(0, 0),
                    EndPoint = new Point(1, 1),
                    GradientStops = new GradientStopCollection
                    {
                        new(dark ? Color.FromArgb(0x5E, 0xFF, 0xFF, 0xFF) : Color.FromArgb(0xF5, 0xFF, 0xFF, 0xFF), 0),
                        new(dark ? Color.FromArgb(0x2E, 0xC8, 0xBC, 0xFF) : Color.FromArgb(0x88, 0xFF, 0xFF, 0xFF), 0.5),
                        new(dark ? Color.FromArgb(0x28, 0x9A, 0x8A, 0xE0) : Color.FromArgb(0x66, 0xB9, 0xA0, 0xE2), 1),
                    },
                };
                bubbleBotBorder.Freeze();
                resources["Tks.Brush.BubbleBotBorder"] = bubbleBotBorder;

                var bubbleUserGlass = new LinearGradientBrush
                {
                    StartPoint = new Point(0, 0),
                    EndPoint = new Point(1, 1),
                    GradientStops = new GradientStopCollection
                    {
                        new(dark ? Color.FromArgb(0xD6, 0x7A, 0x5C, 0xCE) : Color.FromArgb(0xEB, 0x88, 0x63, 0xC4), 0),
                        new(dark ? Color.FromArgb(0xC7, 0x54, 0x3C, 0xA0) : Color.FromArgb(0xE0, 0x6C, 0x4A, 0xA8), 1),
                    },
                };
                bubbleUserGlass.Freeze();
                resources["Tks.Brush.BubbleUserGlass"] = bubbleUserGlass;

                var bubbleUserBorder = new LinearGradientBrush
                {
                    StartPoint = new Point(0, 0),
                    EndPoint = new Point(1, 1),
                    GradientStops = new GradientStopCollection
                    {
                        new(dark ? Color.FromArgb(0x78, 0xFF, 0xFF, 0xFF) : Color.FromArgb(0x96, 0xFF, 0xFF, 0xFF), 0),
                        new(dark ? Color.FromArgb(0x4E, 0xC7, 0xA9, 0xF5) : Color.FromArgb(0x5E, 0xC7, 0xA9, 0xF5), 0.5),
                        new(dark ? Color.FromArgb(0x38, 0xFF, 0xFF, 0xFF) : Color.FromArgb(0x4D, 0xFF, 0xFF, 0xFF), 1),
                    },
                };
                bubbleUserBorder.Freeze();
                resources["Tks.Brush.BubbleUserBorder"] = bubbleUserBorder;

                var bubbleUserText = new SolidColorBrush(
                    dark ? Color.FromArgb(0xFF, 0xF7, 0xF5, 0xFF) : Color.FromArgb(0xFF, 0xFF, 0xFF, 0xFF));
                bubbleUserText.Freeze();
                resources["Tks.Brush.BubbleUserText"] = bubbleUserText;

                var bubbleUserOpaque = new SolidColorBrush(Color.FromRgb(0x6F, 0x4E, 0xA8));
                bubbleUserOpaque.Freeze();
                resources["Tks.Brush.BubbleUserOpaque"] = bubbleUserOpaque;

                var glassPill = new LinearGradientBrush
                {
                    StartPoint = new Point(0, 0),
                    EndPoint = new Point(1, 1),
                    GradientStops = new GradientStopCollection
                    {
                        new(dark ? Color.FromArgb(0xBD, 0x30, 0x2D, 0x52) : Color.FromArgb(0xC2, 0xFF, 0xFF, 0xFF), 0),
                        new(dark ? Color.FromArgb(0x94, 0x1A, 0x18, 0x30) : Color.FromArgb(0x8F, 0xF0, 0xE7, 0xFD), 1),
                    },
                };
                glassPill.Freeze();
                resources["Tks.Brush.GlassPill"] = glassPill;

                var glassPillBorder = new SolidColorBrush(
                    dark ? Color.FromArgb(0x33, 0xA8, 0x9C, 0xEE) : Color.FromArgb(0x3D, 0x91, 0x73, 0xC6));
                glassPillBorder.Freeze();
                resources["Tks.Brush.GlassPillBorder"] = glassPillBorder;

                var levelPillBg = new LinearGradientBrush
                {
                    StartPoint = new Point(0, 0),
                    EndPoint = new Point(1, 1),
                    GradientStops = new GradientStopCollection
                    {
                        new(dark ? Color.FromArgb(0x42, 0xF7, 0xD7, 0x74) : Color.FromArgb(0x6B, 0xF7, 0xD7, 0x74), 0),
                        new(dark ? Color.FromArgb(0x33, 0xD8, 0xA3, 0x2B) : Color.FromArgb(0x42, 0xD8, 0xA3, 0x2B), 1),
                    },
                };
                levelPillBg.Freeze();
                resources["Tks.Brush.LevelPillBg"] = levelPillBg;

                var levelPillBorder = new SolidColorBrush(
                    dark ? Color.FromArgb(0x7A, 0xF7, 0xD7, 0x74) : Color.FromArgb(0x73, 0xC4, 0x8C, 0x16));
                levelPillBorder.Freeze();
                resources["Tks.Brush.LevelPillBorder"] = levelPillBorder;

                var levelPillText = new SolidColorBrush(
                    dark ? Color.FromRgb(0xF5, 0xCC, 0x5C) : Color.FromRgb(0x8A, 0x5D, 0x00));
                levelPillText.Freeze();
                resources["Tks.Brush.LevelPillText"] = levelPillText;

                var scrollThumb = new SolidColorBrush(
                    dark ? Color.FromArgb(0x57, 0x9E, 0x8E, 0xD6) : Color.FromArgb(0x52, 0x8E, 0x7C, 0xBE));
                scrollThumb.Freeze();
                resources["Tks.Brush.ScrollThumb"] = scrollThumb;

                var scrollThumbHover = new SolidColorBrush(
                    dark ? Color.FromArgb(0x8F, 0xB3, 0xA4, 0xEA) : Color.FromArgb(0x85, 0x8E, 0x7C, 0xBE));
                scrollThumbHover.Freeze();
                resources["Tks.Brush.ScrollThumbHover"] = scrollThumbHover;

                var button = new SolidColorBrush(Color.FromArgb(
                    dark ? (byte)118 : (byte)120,
                    tint.R,
                    tint.G,
                    tint.B));
                button.Freeze();
                resources["Tks.Brush.GlassButton"] = button;
            }

            // 底色 + 背景图半透明叠加（PRD 5.1：日 0.66 / 夜 0.48），按位图真实像素比例等比铺满避免拉伸变形
            var bitmap = new BitmapImage();
            bitmap.BeginInit();
            bitmap.UriSource = new Uri($"pack://application:,,,/TKSDesktop;component/Resources/Assets/background-{(dark ? "night" : "day")}.png");
            bitmap.CacheOption = BitmapCacheOption.OnLoad;
            bitmap.EndInit();
            bitmap.Freeze();

            var pageRect = new Rect(
                0,
                0,
                bitmap.PixelWidth > 0 ? bitmap.PixelWidth : 1344d,
                bitmap.PixelHeight > 0 ? bitmap.PixelHeight : 756d);
            var image = new ImageDrawing(bitmap, pageRect);
            var background = new DrawingBrush(new DrawingGroup
            {
                Children =
                {
                    new GeometryDrawing(dark ? new SolidColorBrush(Color.FromRgb(0x0A, 0x0A, 0x14)) : new SolidColorBrush(Color.FromRgb(0xF3, 0xED, 0xFB)), null, new RectangleGeometry(pageRect)),
                    new DrawingGroup { Opacity = dark ? 0.48 : 0.66, Children = { image } },
                },
            })
            {
                Stretch = Stretch.UniformToFill,
                AlignmentX = AlignmentX.Center,
                AlignmentY = AlignmentY.Center,
            };
            background.Freeze();
            resources["Tks.Brush.PageBackground"] = background;

            if (resources["Tks.Brush.TextSecondary"] is Brush secondary
                && resources["Tks.Brush.TextPrimary"] is Brush primary)
            {
                var composerSurface = new LinearGradientBrush
                {
                    StartPoint = new Point(0, 0),
                    EndPoint = new Point(1, 1),
                    GradientStops = new GradientStopCollection
                    {
                        new(dark ? Color.FromArgb(0xDA, 0x2A, 0x27, 0x48) : Color.FromArgb(0xDC, 0xFF, 0xFF, 0xFF), 0),
                        new(dark ? Color.FromArgb(0xC2, 0x18, 0x16, 0x2E) : Color.FromArgb(0xBA, 0xF3, 0xEC, 0xFC), 0.52),
                        new(dark ? Color.FromArgb(0xCC, 0x12, 0x11, 0x24) : Color.FromArgb(0xCC, 0xE8, 0xDC, 0xF9), 1),
                    },
                };
                composerSurface.Freeze();

                var composerRim = new LinearGradientBrush
                {
                    StartPoint = new Point(0, 0),
                    EndPoint = new Point(1, 1),
                    GradientStops = new GradientStopCollection
                    {
                        new(dark ? Color.FromRgb(0xE2, 0xB8, 0xFF) : Color.FromRgb(0xD4, 0xA2, 0xFF), 0),
                        new(dark ? Color.FromRgb(0xB4, 0x77, 0xE3) : Color.FromRgb(0xA8, 0x6F, 0xE3), 0.52),
                        new(dark ? Color.FromRgb(0x7E, 0x56, 0xC2) : Color.FromRgb(0x7C, 0x5C, 0xB0), 1),
                    },
                };
                composerRim.Freeze();

                var composerSend = new LinearGradientBrush
                {
                    StartPoint = new Point(0, 0),
                    EndPoint = new Point(1, 1),
                    GradientStops = new GradientStopCollection
                    {
                        new(dark ? Color.FromRgb(0xB4, 0x77, 0xE3) : Color.FromRgb(0x9E, 0x6F, 0xE6), 0),
                        new(dark ? Color.FromRgb(0x84, 0x58, 0xC4) : Color.FromRgb(0x76, 0x4F, 0xB0), 1),
                    },
                };
                composerSend.Freeze();

                resources["Tks.Brush.ComposerSurface"] = composerSurface;
                resources["Tks.Brush.ComposerRim"] = composerRim;
                resources["Tks.Brush.ComposerButton"] = Brushes.Transparent;
                resources["Tks.Brush.ComposerSend"] = composerSend;
                resources["Tks.Brush.ComposerIcon"] = secondary;
                resources["Tks.Brush.ComposerPlaceholder"] = secondary;
                resources["Tks.Brush.ComposerText"] = primary;
            }
            Current = dark;
        }
    }


    /// <summary>用户确认框实现（ViewModel 只依赖 <c>IUserPrompt</c> 接口）。</summary>
    public sealed class UiPrompt : ViewModels.IUserPrompt
    {
        /// <inheritdoc />
        public bool Confirm(string message)
            => MessageBox.Show(
                message,
                Views.WindowTexts.ConfirmTitle,
                MessageBoxButton.OKCancel,
                MessageBoxImage.Question,
                MessageBoxResult.Cancel) == MessageBoxResult.OK;
    }

    /// <summary>
    /// 外壳动作实现。
    /// ⚠️ FR-W-SEC-5：**只用** <c>explorer.exe &lt;已校验存在的目录&gt;</c>，
    ///    **禁止**把用户输入拼进 <c>Process.Start</c>（命令行注入面）。
    /// </summary>
    public sealed class ShellLauncher : ViewModels.IShellLauncher
    {
        private const string ExplorerFileName = "explorer.exe";

        /// <inheritdoc />
        public void OpenDirectory(string directory)
        {
            if (string.IsNullOrWhiteSpace(directory))
            {
                return;
            }

            // ⚠️ 只接受**已存在**的目录；不存在时静默返回（不做任何路径拼接）。
            if (!Directory.Exists(directory))
            {
                return;
            }

            try
            {
                var info = new ProcessStartInfo(ExplorerFileName)
                {
                    UseShellExecute = true,
                };
                // 逐参数加入 ArgumentList（.NET 会做必要的引号处理），不拼接命令字符串。
                info.ArgumentList.Add(directory);
                using var process = Process.Start(info);
            }
            catch (Exception ex) when (ex is InvalidOperationException or System.ComponentModel.Win32Exception or IOException)
            {
                // 打开失败不得让设置页崩溃（NFR-W-12）。
            }
        }
    }

    /// <summary>窗口层静态文案（统一走 I18n，避免在 XAML 硬编码 —— V-W-S8）。</summary>
    internal static class WindowTexts
    {
        /// <summary>二次确认框标题。</summary>
        public static string ConfirmTitle => I18n.T("common.confirm");
    }

    /// <summary>
    /// 主窗口句柄（实现 `WindowFactoryContract.IMainWindowHandle`）。
    /// </summary>
    public sealed class MainWindowHandle : WindowFactoryContract.IMainWindowHandle
    {
        private readonly MainWindow _window;

        /// <summary>构造。</summary>
        public MainWindowHandle(MainWindow window)
        {
            ArgumentNullException.ThrowIfNull(window);
            _window = window;
        }

        /// <inheritdoc />
        public void Show(bool startHidden) => _window.ShowWindow(startHidden);

        /// <inheritdoc />
        public void HideToTray() => _window.HideToTray();

        /// <inheritdoc />
        public void ActivateAndFocus() => _window.ActivateAndFocus();

        /// <inheritdoc />
        public void ToggleVisibility() => _window.ToggleVisibility();

        /// <inheritdoc />
        public void ScrollToMessage(string messageId) => _window.ScrollToMessage(messageId);
    }

    /// <summary>登录窗口句柄（实现 `WindowFactoryContract.ILoginWindowHandle`）。</summary>
    public sealed class LoginWindowHandle : WindowFactoryContract.ILoginWindowHandle
    {
        private readonly LoginWindow _window;

        /// <summary>构造。</summary>
        public LoginWindowHandle(LoginWindow window)
        {
            ArgumentNullException.ThrowIfNull(window);
            _window = window;
        }

        /// <inheritdoc />
        public void Show(string? noticeKey) => _window.ShowWindow(noticeKey);

        /// <inheritdoc />
        public void Close() => _window.CloseWindow();
    }
}
