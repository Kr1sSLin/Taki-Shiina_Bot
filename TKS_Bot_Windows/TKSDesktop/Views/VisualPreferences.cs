using System.Windows;
using System.Windows.Media;
using System.Windows.Shapes;

namespace TKSDesktop.Views;

/// <summary>Inherited visual policy, independent of each panel's DataContext.</summary>
public static class VisualPreferences
{
    public static readonly DependencyProperty UseOpaqueFallbackProperty = DependencyProperty.RegisterAttached(
        "UseOpaqueFallback", typeof(bool), typeof(VisualPreferences),
        new FrameworkPropertyMetadata(true, FrameworkPropertyMetadataOptions.Inherits));

    public static bool GetUseOpaqueFallback(DependencyObject target) => (bool)target.GetValue(UseOpaqueFallbackProperty);

    public static void SetUseOpaqueFallback(DependencyObject target, bool value) => target.SetValue(UseOpaqueFallbackProperty, value);
    public static readonly DependencyProperty SampleBackdropProperty = DependencyProperty.RegisterAttached(
        "SampleBackdrop", typeof(bool), typeof(VisualPreferences), new PropertyMetadata(false, OnSampleBackdropChanged));

    public static bool GetSampleBackdrop(DependencyObject target) => (bool)target.GetValue(SampleBackdropProperty);
    public static void SetSampleBackdrop(DependencyObject target, bool value) => target.SetValue(SampleBackdropProperty, value);

    public static readonly DependencyProperty IsPillProperty = DependencyProperty.RegisterAttached(
        "IsPill", typeof(bool), typeof(VisualPreferences), new PropertyMetadata(false, OnIsPillChanged));

    public static bool GetIsPill(DependencyObject target) => (bool)target.GetValue(IsPillProperty);
    public static void SetIsPill(DependencyObject target, bool value) => target.SetValue(IsPillProperty, value);

    private static void OnIsPillChanged(DependencyObject target, DependencyPropertyChangedEventArgs e)
    {
        if (target is not System.Windows.Controls.Border border) return;
        if (e.NewValue is true)
        {
            border.Loaded += PillLoaded;
            border.SizeChanged += PillSizeChanged;
            ApplyPillRadius(border);
        }
        else
        {
            border.Loaded -= PillLoaded;
            border.SizeChanged -= PillSizeChanged;
        }
    }

    private static void PillLoaded(object sender, RoutedEventArgs e) => ApplyPillRadius((System.Windows.Controls.Border)sender);

    private static void PillSizeChanged(object sender, SizeChangedEventArgs e) => ApplyPillRadius((System.Windows.Controls.Border)sender);

    private static void ApplyPillRadius(System.Windows.Controls.Border border)
    {
        if (border.ActualWidth <= 0 || border.ActualHeight <= 0) return;
        var radius = Math.Min(border.ActualWidth, border.ActualHeight) / 2.0;
        if (Math.Abs(border.CornerRadius.TopLeft - radius) > 0.05
            || Math.Abs(border.CornerRadius.TopRight - radius) > 0.05
            || Math.Abs(border.CornerRadius.BottomRight - radius) > 0.05
            || Math.Abs(border.CornerRadius.BottomLeft - radius) > 0.05)
        {
            border.CornerRadius = new CornerRadius(radius);
        }
    }

    private static void OnSampleBackdropChanged(DependencyObject target, DependencyPropertyChangedEventArgs e)
    {
        if (target is not Rectangle shape) return;
        if (e.NewValue is true)
        {
            shape.Loaded += BackdropLoaded;
            shape.Unloaded += BackdropUnloaded;
        }
        else
        {
            shape.Loaded -= BackdropLoaded;
            shape.Unloaded -= BackdropUnloaded;
            shape.LayoutUpdated -= UpdateBackdrop;
        }
    }

    private static void BackdropLoaded(object sender, RoutedEventArgs e)
    {
        var shape = (Rectangle)sender;
        shape.LayoutUpdated -= UpdateBackdrop;
        shape.LayoutUpdated += UpdateBackdrop;
        UpdateBackdrop(shape, EventArgs.Empty);
    }

    private static void BackdropUnloaded(object sender, RoutedEventArgs e)
        => ((Rectangle)sender).LayoutUpdated -= UpdateBackdrop;

    private static void UpdateBackdrop(object? sender, EventArgs e)
    {
        if (sender is not Rectangle { ActualWidth: > 0, ActualHeight: > 0 } shape
            || Window.GetWindow(shape) is not Window window
            || window.FindName("BackdropVisual") is not FrameworkElement backdrop) return;
        var position = shape.TranslatePoint(new Point(0, 0), backdrop);
        var bounds = new Rect(position, new Size(shape.ActualWidth, shape.ActualHeight));
        if (shape.Fill is VisualBrush existing && existing.Visual == backdrop && existing.Viewbox == bounds) return;
        shape.Fill = new VisualBrush(backdrop)
        {
            ViewboxUnits = BrushMappingMode.Absolute,
            Viewbox = bounds,
            Stretch = Stretch.Fill,
        };
    }

}
