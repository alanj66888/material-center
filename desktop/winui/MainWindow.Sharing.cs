using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow
{
    private ContentDialog? sharedDialog;
    private StackPanel? sharedRows;
    private bool sharedActionPending;
    private string sharedActionError = "";

    private static string SharedRootStatus(JsonObject root)
    {
        if (root["available"]?.GetValue<bool>() == false) return "目录离线";
        if (root["available"] == null) return "正在检查连接";
        if (root["sync_error"]?.ToString() is { Length: > 0 }) return "同步暂未完成";
        return root["shared_tags"]?.GetValue<int>() == 1 ? "共享标签已连接" : "标签保存在本机";
    }

    private async void ShowSharedLibraries(object sender, RoutedEventArgs args)
    {
        if (service == null || sharedDialog != null) return;
        var rows = new StackPanel { Spacing = 12 };
        sharedActionError = "";
        sharedRows = rows;
        sharedDialog = new ContentDialog
        {
            XamlRoot = RootGrid.XamlRoot,
            Title = "共享标签状态",
            Content = new ScrollViewer { Content = rows, MaxHeight = 440, HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled },
            PrimaryButtonText = "立即同步",
            CloseButtonText = "关闭",
            IsPrimaryButtonEnabled = Roots.Any()
        };
        sharedDialog.PrimaryButtonClick += SyncFromSharedDialog;
        RenderSharedRows();
        try { await sharedDialog.ShowAsync(); }
        finally { sharedRows = null; sharedDialog = null; }
    }

    private void RenderSharedRows()
    {
        if (sharedRows == null) return;
        sharedRows.Children.Clear();
        sharedRows.Children.Add(new TextBlock
        {
            Text = "连接 NAS 素材库后会自动同步标签。个人收藏留在本机。",
            TextWrapping = TextWrapping.Wrap
        });
        if (sharedActionError.Length > 0)
            sharedRows.Children.Add(new InfoBar { IsOpen = true, IsClosable = false, Severity = InfoBarSeverity.Error, Message = sharedActionError });
        foreach (var root in Roots)
        {
            var path = root["path"]!.ToString();
            var identifier = root["id"]!.GetValue<long>();
            var details = new StackPanel { Spacing = 4 };
            details.Children.Add(new TextBlock { Text = RootName(path), FontSize = 16, TextWrapping = TextWrapping.Wrap });
            details.Children.Add(new TextBlock { Text = path, FontSize = 12, TextWrapping = TextWrapping.Wrap });
            var status = SharedRootStatus(root);
            if (root["sync_error"]?.ToString() is { Length: > 0 } error) status += " · " + error;
            details.Children.Add(new TextBlock { Text = status, TextWrapping = TextWrapping.Wrap });
            sharedRows.Children.Add(details);
            if (root["available"]?.GetValue<bool>() != true || root["shared_tags"]?.GetValue<int>() == 1) continue;
            var enable = new Button { Content = "让此目录共享标签", IsEnabled = !sharedActionPending };
            enable.Click += async (_, _) =>
            {
                if (sharedActionPending || service == null) return;
                sharedActionPending = true;
                sharedActionError = "";
                enable.IsEnabled = false;
                try { await service.ActionAsync("shared-enable", new { root = identifier }); await ReloadAsync(); }
                catch (Exception failure) { sharedActionError = failure.Message; }
                finally { sharedActionPending = false; RenderSharedRows(); }
            };
            details.Children.Add(enable);
        }
        if (!Roots.Any()) sharedRows.Children.Add(new TextBlock { Text = "连接素材文件夹后，这里会显示各目录的状态。", TextWrapping = TextWrapping.Wrap });
    }

    private async void SyncFromSharedDialog(ContentDialog sender, ContentDialogButtonClickEventArgs args)
    {
        args.Cancel = true;
        if (sharedActionPending || service == null) return;
        var deferral = args.GetDeferral();
        sharedActionPending = true;
        sharedActionError = "";
        try
        {
            var result = await service.ActionAsync("sync-tags", new { force = true });
            await ReloadAsync();
            if (result["pending_moves"]?.GetValue<int>() > 0)
                ShowNotice("改名后的标签正在后台同步", InfoBarSeverity.Informational);
            else if (result["pending_tags"]?.AsArray().Count > 0)
                ShowNotice("其余素材库正在后台同步", InfoBarSeverity.Informational);
        }
        catch (Exception error)
        {
            sharedActionError = error.Message;
        }
        finally
        {
            sharedActionPending = false;
            RenderSharedRows();
            deferral.Complete();
        }
    }
}
