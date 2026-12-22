using System.Windows;
using System.Windows.Controls;
using TKSDesktop.App;

namespace TKSDesktop.Views;

/// <summary>
/// Settings view (FR-W-SET-1..12).
///
/// Every control binds to <c>SettingsViewModel</c>; the code-behind only forwards
/// the "close" gesture. Directory-opening and export actions go through the view
/// model so that path handling stays on the <c>IShellLauncher</c> abstraction
/// (FR-W-SEC-5 forbids string-concatenated <c>Process.Start</c>).
/// </summary>
public partial class SettingsView : UserControl
{
    private bool _compactOverview;

    /// <summary>Constructs the settings view.</summary>
    public SettingsView()
    {
        InitializeComponent();
    }

    private void ShowSection(string section)
    {
        OverviewGrid.Visibility = section == "overview" ? Visibility.Visible : Visibility.Collapsed;
        ServerPanel.Visibility = section == "server" ? Visibility.Visible : Visibility.Collapsed;
        BehaviourPanel.Visibility = section == "behaviour" ? Visibility.Visible : Visibility.Collapsed;
        NotificationsPanel.Visibility = section == "notifications" ? Visibility.Visible : Visibility.Collapsed;
        DataPanel.Visibility = section == "data" ? Visibility.Visible : Visibility.Collapsed;
        AboutPanel.Visibility = LogoutPanel.Visibility = section == "about" ? Visibility.Visible : Visibility.Collapsed;
        SettingsBack.Visibility = section == "overview" ? Visibility.Collapsed : Visibility.Visible;
        PageTitle.Text = section switch
        {
            "server" => I18n.T("settings.server"),
            "notifications" => I18n.T("settings.notifications"),
            "data" => I18n.T("settings.data"),
            "about" => I18n.T("settings.about"),
            _ => I18n.T("settings.title"),
        };
        SettingsScroll.ScrollToTop();
    }

    private void SettingsBack_Click(object sender, RoutedEventArgs e) => ShowSection("overview");
    private void Server_Click(object sender, RoutedEventArgs e) => ShowSection("server");
    private void Behaviour_Click(object sender, RoutedEventArgs e) => ShowSection("behaviour");
    private void NotificationSettings_Click(object sender, RoutedEventArgs e) => ShowSection("notifications");
    private void SectionMenu_Click(object sender, RoutedEventArgs e)
    {
        if (sender is MenuItem { Tag: string section }) ShowSection(section);
    }

    private void Sections_Click(object sender, RoutedEventArgs e)
    {
        if (sender is Button { ContextMenu: { } menu } button)
        {
            menu.PlacementTarget = button;
            menu.Placement = System.Windows.Controls.Primitives.PlacementMode.Bottom;
            menu.DataContext = button.DataContext;
            menu.IsOpen = true;
        }
    }

    private void Notifications_Click(object sender, RoutedEventArgs e)
    {
        if (Window.GetWindow(this) is MainWindow main) main.ShowNotifications();
    }

    private void OverviewGrid_SizeChanged(object sender, SizeChangedEventArgs e)
    {
        var narrow = e.NewSize.Width < 560;
        if (narrow == _compactOverview) return;
        _compactOverview = narrow;
        OverviewGrid.RowDefinitions.Clear();
        var lengths = narrow
            ? new[] { GridLength.Auto, new GridLength(14), GridLength.Auto, new GridLength(14), GridLength.Auto, new GridLength(14), GridLength.Auto }
            : new[] { GridLength.Auto, new GridLength(14), GridLength.Auto };
        foreach (var length in lengths)
            OverviewGrid.RowDefinitions.Add(new RowDefinition { Height = length });
        OverviewGrid.ColumnDefinitions[0].Width = new GridLength(1, GridUnitType.Star);
        OverviewGrid.ColumnDefinitions[1].Width = new GridLength(narrow ? 0 : 14);
        OverviewGrid.ColumnDefinitions[2].Width = narrow ? new GridLength(0) : new GridLength(1, GridUnitType.Star);
        Grid.SetRow(NotificationCard, narrow ? 2 : 0);
        Grid.SetColumn(NotificationCard, narrow ? 0 : 2);
        Grid.SetRow(GeneralCard, narrow ? 4 : 2);
        Grid.SetRow(DesktopCard, narrow ? 6 : 2);
        Grid.SetColumn(DesktopCard, narrow ? 0 : 2);
    }
}
