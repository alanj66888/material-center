using System.Runtime.InteropServices;
using Microsoft.UI.Windowing;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media.Imaging;
using Windows.Graphics;
using Windows.UI.ViewManagement;

namespace MaterialCenter.WinUI;

internal static class WindowSizing
{
    [DllImport("user32.dll")] private static extern uint GetDpiForWindow(IntPtr window);

    public static SizeInt32 Fit(SizeInt32 logical, RectInt32 workArea, uint dpi)
    {
        var scale = Math.Max(96u, dpi) / 96.0;
        var margin = (int)Math.Round(24 * scale);
        return new SizeInt32(
            Math.Min((int)Math.Round(logical.Width * scale), Math.Max(1, workArea.Width - margin)),
            Math.Min((int)Math.Round(logical.Height * scale), Math.Max(1, workArea.Height - margin)));
    }

    public static void Resize(Window window, SizeInt32 logical)
    {
        var work = DisplayArea.GetFromWindowId(window.AppWindow.Id, DisplayAreaFallback.Primary).WorkArea;
        var dpi = GetDpiForWindow(WinRT.Interop.WindowNative.GetWindowHandle(window));
        window.AppWindow.Resize(Fit(logical, work, dpi));
    }
}

public sealed partial class MainWindow
{
    private static readonly Dictionary<string, string> AppIcons = new()
    {
        ["original"] = "app-icon.ico", ["light"] = "winui-icon-light.ico", ["dark"] = "winui-icon-dark.ico"
    };
    private string appIcon = "original";
    private UISettings? uiSettings;
    private AccessibilitySettings? accessibilitySettings;

    private void ApplyAppIcon(string choice)
    {
        if (choice == appIcon || !AppIcons.TryGetValue(choice, out var file)) return;
        var path = Path.Combine(AppContext.BaseDirectory, "Icons", file);
        if (!File.Exists(path)) return;
        AppWindow.SetIcon(path);
        TitleIcon.Source = new BitmapImage { DecodePixelWidth = 48, UriSource = new Uri(path) };
        appIcon = choice;
    }

    private void SetInspectorPoster(BitmapSource? image, bool animate = true)
    {
        PreviewImage.OpacityTransition = null;
        animate = animate && image != null && (uiSettings ??= new()).AnimationsEnabled &&
            !(accessibilitySettings ??= new()).HighContrast;
        PreviewImage.Opacity = animate ? 0 : 1;
        PreviewImage.Source = image;
        if (!animate) return;
        PreviewImage.OpacityTransition = new ScalarTransition { Duration = TimeSpan.FromMilliseconds(150) };
        DispatcherQueue.TryEnqueue(() => { if (!stopped && PreviewImage.Source == image) PreviewImage.Opacity = 1; });
    }
}
