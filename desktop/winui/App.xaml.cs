using Microsoft.UI.Xaml;

namespace MaterialCenter.WinUI;

public partial class App : Application
{
    private Window? window;
    private static readonly object startupTraceGate = new();
    private static readonly string? startupTraceDirectory = MainWindow.Option("--trace-startup") == "enabled"
        ? MainWindow.Option("--data-dir") : null;

    internal static void RecordStartupStage(string stage)
    {
        if (startupTraceDirectory == null) return;
        try
        {
            lock (startupTraceGate)
            {
                Directory.CreateDirectory(startupTraceDirectory);
                File.AppendAllText(Path.Combine(startupTraceDirectory, "winui-startup.log"), $"{DateTimeOffset.UtcNow:O} {stage}\n");
            }
        }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
    }

    public App()
    {
        RecordStartupStage("app_constructor");
        InitializeComponent();
        UnhandledException += (_, args) =>
        {
            if (MainWindow.Option("--smoke-result") is { } report)
                System.IO.File.WriteAllText(report, System.Text.Json.JsonSerializer.Serialize(new { ok = false, error = args.Exception.ToString() }), new System.Text.UTF8Encoding(false));
        };
    }
    protected override void OnLaunched(LaunchActivatedEventArgs args)
    {
        RecordStartupStage("app_launched");
        window = new MainWindow();
        RecordStartupStage("window_constructed");
        window.Activate();
        RecordStartupStage("window_activated");
    }
}
