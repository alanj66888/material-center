using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using System.Text.Json.Nodes;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow
{
    private ContentDialog? purgeDialog;
    private async void PurgeSelectedTrash(object sender, RoutedEventArgs args) => await ConfirmPurgeAsync();
    private async void PurgeAllTrash(object sender, RoutedEventArgs args) => await ConfirmPurgeAsync(all: true);

    private async Task ConfirmPurgeAsync(bool all = false)
    {
        if (service == null || route.Mode != "trash" || purgeDialog != null) return;
        MediaAsset[] targets;
        try
        {
            targets = all ? ReadTrashRows(await service.CallAsync("trash")) : chosen.Values.Where(row => row.IsTrash).ToArray();
        }
        catch (Exception error) { ShowNotice(error.Message, InfoBarSeverity.Error); return; }
        if (stopped || route.Mode != "trash" || purgeDialog != null) return;
        if (targets.Length == 0) return;
        const string phrase = "彻底删除";
        var input = new TextBox { Header = "输入「彻底删除」以确认", MaxLength = phrase.Length };
        var warning = new TextBlock
        {
            Text = all ? "清空当前可访问的共享回收站，包括筛选条件未显示的素材。删除后无法在素材中心还原。" :
                "这些素材会从共享回收站中移除，其他同事也无法再还原。",
            TextWrapping = TextWrapping.Wrap
        };
        var body = new StackPanel { Spacing = 12 };
        body.Children.Add(warning);
        body.Children.Add(input);
        var dialog = new ContentDialog
        {
            XamlRoot = RootGrid.XamlRoot,
            Title = all ? $"清空回收站的 {targets.Length:N0} 项素材？" : $"彻底删除 {targets.Length:N0} 项素材？",
            Content = body,
            CloseButtonText = "取消",
            PrimaryButtonText = phrase,
            IsPrimaryButtonEnabled = false,
            DefaultButton = ContentDialogButton.Close
        };
        input.TextChanged += (_, _) => dialog.IsPrimaryButtonEnabled = input.Text == phrase;
        purgeDialog = dialog;
        try
        {
            if (await dialog.ShowAsync() == ContentDialogResult.Primary && input.Text == phrase)
                await PurgeRowsAsync(targets);
        }
        finally { purgeDialog = null; }
    }

    private static MediaAsset[] ReadTrashRows(JsonNode trash) =>
        trash["items"]!.AsArray().OfType<JsonObject>().Select(item =>
        {
            var row = new MediaAsset(-1) { IsTrash = true };
            row.Fill(item);
            return row;
        }).ToArray();

    private async Task PurgeRowsAsync(MediaAsset[] rows)
    {
        if (service == null || rows.Length == 0) return;
        if (quickPreview?.Asset is { IsTrash: true } preview && rows.Any(row => row.Path == preview.Path)) quickPreview.Close();
        ReleasePreviewBeforeMutation();
        try
        {
            var errors = new List<string>();
            var removed = 0;
            foreach (var batch in rows.Chunk(500))
            {
                if (stopped) return;
                var result = await service.ActionAsync("purge", new
                {
                    items = batch.Select(row => new { id = row.Identifier, root = row.Root }).ToArray(),
                    confirmation = "PERMANENTLY_DELETE"
                });
                removed += result["processed"]!.AsArray().Count;
                errors.AddRange(result["errors"]!.AsArray().Select(item => item?["error"]?.ToString() ?? "无法删除素材"));
            }
            await ReloadAsync();
            if (errors.Count > 0) ShowNotice($"已彻底删除 {removed:N0} 项。另有 {errors.Count:N0} 项失败：{string.Join("；", errors.Take(3))}", InfoBarSeverity.Warning);
            else StatusText.Text = $"已彻底删除 {removed:N0} 项";
        }
        catch (Exception error) { await ReloadAsync(); ShowNotice(error.Message, InfoBarSeverity.Error); }
    }
}
