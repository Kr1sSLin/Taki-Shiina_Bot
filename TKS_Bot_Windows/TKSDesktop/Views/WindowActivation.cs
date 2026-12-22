using System.Windows;
using System.Windows.Interop;
using TKSDesktop.Platform.Windows;

namespace TKSDesktop.Views;

/// <summary>Restore visibility and focus through the same path for every entry point.</summary>
internal static class WindowActivation
{
    public static bool Restore(Window window)
    {
        window.Dispatcher.VerifyAccess();
        if (!window.IsVisible) window.Show();

        // A modal owned window must receive activation; activating its disabled
        // owner causes Windows' warning sound and leaves the dialog behind.
        var ownerHandle = new WindowInteropHelper(window).EnsureHandle();
        if (window.WindowState == WindowState.Minimized || NativeMethods.IsIconic(ownerHandle))
        {
            // 先走 SW_RESTORE 以保留最小化前的最大化态（WPF_RESTORETOMAXIMIZED），再兜底退出 Minimized。
            _ = NativeMethods.ShowWindow(ownerHandle, NativeMethods.SwRestore);
            if (window.WindowState == WindowState.Minimized)
            {
                window.WindowState = WindowState.Normal;
            }
        }

        // ShowDialog disables the native HWND without changing WPF IsEnabled.
        var modal = window.OwnedWindows.Cast<Window>().LastOrDefault(child => child.IsVisible && child.IsEnabled);
        var target = !NativeMethods.IsWindowEnabled(ownerHandle) && modal is not null ? modal : window;
        var keepTopmost = target.Topmost;
        if (!keepTopmost)
        {
            target.Topmost = true;
            target.Topmost = false;
        }

        var handle = new WindowInteropHelper(target).EnsureHandle();
        var restored = SingleInstanceGuard.ForceForeground(handle);
        var activated = target.Activate();
        _ = target.Focus();
        return restored || activated;
    }
}
