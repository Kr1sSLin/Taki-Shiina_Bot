using System.Windows;
using System.Windows.Controls;
using TKSDesktop.App;

namespace TKSDesktop.Views;

/// <summary>
/// History &amp; memory view (FR-W-HIS-1..5).
///
/// Code-behind only forwards the "close" gesture to the hosting window; all data
/// loading and read-only enforcement live in the view model, so nothing here
/// touches the database or the network.
/// </summary>
public partial class HistoryView : UserControl
{
    /// <summary>构造。</summary>
    public HistoryView()
    {
        InitializeComponent();
        FactsColumn.Width = new GridLength(0);
    }

    public bool NotificationsOnly
    {
        set
        {
            if (!value) return;
            PageTitle.Text = I18n.T("nav.notifications");
            ArchiveButton.Visibility = Visibility.Collapsed;
            RemindersButton.Visibility = Visibility.Visible;
        }
    }

    internal void ShowArchive()
    {
        NotificationsPane.Visibility = Visibility.Collapsed;
        FactsPane.Visibility = Visibility.Visible;
        PageTitle.Text = I18n.T("history.facts");
        ArchiveBack.Visibility = Visibility.Visible;
        ArchiveButton.Visibility = Visibility.Collapsed;
    }

    internal bool CloseDetail()
    {
        if (DataContext is not ViewModels.HistoryViewModel { SelectedFact: not null } model) return false;
        model.SelectedFact = null;
        return true;
    }

    private void Archive_Click(object sender, RoutedEventArgs e) => ShowArchive();
    private void CloseDetail_Click(object sender, RoutedEventArgs e) => CloseDetail();
    private void ArchiveBack_Click(object sender, RoutedEventArgs e)
    {
        CloseDetail();
        NotificationsPane.Visibility = Visibility.Visible;
        FactsPane.Visibility = Visibility.Collapsed;
        PageTitle.Text = I18n.T("history.title");
        ArchiveBack.Visibility = Visibility.Collapsed;
        ArchiveButton.Visibility = Visibility.Visible;
    }

    private void Reminders_Click(object sender, RoutedEventArgs e)
    {
        if (Window.GetWindow(this) is MainWindow main && main.DataContext is ViewModels.MainViewModel model)
            model.OpenRemindersCommand.Execute(null);
    }

    private void Close_Click(object sender, RoutedEventArgs e)
    {
        if (Window.GetWindow(this) is MainWindow main) main.ShowChat();
        else Window.GetWindow(this)?.Close();
    }
}
