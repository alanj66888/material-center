using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow
{
    private readonly List<FolderPin> folderPins = [];

    private void RestoreFolderPins(JsonNode workspace)
    {
        if (workspace["pinned_folders"] is not JsonArray entries) return;
        foreach (var entry in entries.OfType<JsonObject>())
        {
            if (entry["Source"] is not JsonValue source || !source.TryGetValue<string>(out var path) ||
                string.IsNullOrWhiteSpace(path) || entry["Folder"] is not JsonValue folder ||
                !folder.TryGetValue<string>(out var relative) || relative == null) continue;
            var pin = new FolderPin(path, relative);
            if (!folderPins.Contains(pin)) folderPins.Add(pin);
        }
    }

    private void SetFolderPin(FolderPin pin, bool pinned)
    {
        if (stopped || folderPins.Contains(pin) == pinned) return;
        if (pinned) folderPins.Add(pin);
        else folderPins.Remove(pin);
        RefreshFolderPins();
        StatusText.Text = pinned ? "已固定到快速访问" : "已取消固定";
        _ = PersistAsync();
    }

    private void RefreshFolderPins()
    {
        UpdateWatchNavigationFolders();
        if (folderPins.Count == 0)
        {
            PinnedFoldersPanel.Visibility = Visibility.Collapsed;
            PinnedFolders.ItemsSource = null;
            return;
        }

        var roots = Roots.ToDictionary(root => root["path"]!.ToString(), StringComparer.Ordinal);
        var missing = folderPins.Where(pin => pin.Folder.Length > 0 && roots.ContainsKey(pin.Source))
            .Select(pin => (Root: roots[pin.Source]["id"]!.ToString(), pin.Folder)).ToHashSet();
        if (missing.Count > 0 && catalog?["directories"] is JsonArray directories)
        {
            foreach (var entry in directories)
            {
                missing.Remove((entry!["root"]!.ToString(), entry["folder"]!.ToString()));
                if (missing.Count == 0) break;
            }
        }

        var rows = folderPins.Select(pin =>
        {
            var root = roots.GetValueOrDefault(pin.Source);
            var exists = root != null && !missing.Contains((root["id"]!.ToString(), pin.Folder));
            var status = root == null ? "未连接" : !exists ? "未找到" :
                root["available"]?.GetValue<bool>() == false ? "离线" : "";
            var name = pin.Folder.Length == 0 ? RootName(pin.Source) : pin.Folder.Split('/')[^1];
            return new PinnedFolderRow(pin, name, status, exists);
        }).ToArray();

        if (PinnedFolders.ItemsSource is not PinnedFolderRow[] current || !current.SequenceEqual(rows))
            PinnedFolders.ItemsSource = rows;
        else rows = current;
        PinnedFoldersPanel.Visibility = Visibility.Visible;
        PinnedFolders.SelectedItem = route.SmartFolderId == null && route.Mode == "folder"
            ? rows.FirstOrDefault(row => row.Pin.Source == route.Source && row.Pin.Folder == route.Folder)
            : null;
    }

    private static BrowseRoute PinnedRoute(PinnedFolderRow shortcut) => new("folder", shortcut.Pin.Source, shortcut.Pin.Folder);

    private async void OnPinnedFolderClick(object sender, ItemClickEventArgs args)
    {
        if (args.ClickedItem is PinnedFolderRow row) await OpenPinnedFolderAsync(row);
    }

    private async Task OpenPinnedFolderAsync(PinnedFolderRow row)
    {
        if (stopped) return;
        if (!row.CanOpen)
        {
            ShowNotice(row.Status == "未连接" ? "连接此素材库后可打开固定目录。" : "索引中已找不到这个目录。", InfoBarSeverity.Warning);
            return;
        }
        await OpenBrowseFolderAsync(PinnedRoute(row));
    }

    private void OnPinnedFolderContext(UIElement sender, ContextRequestedEventArgs args)
    {
        var row = FindParent<ListViewItem>(args.OriginalSource, PinnedFolders)?.Content as PinnedFolderRow;
        if (row == null && !args.TryGetPosition(sender, out _)) row = PinnedFolders.SelectedItem as PinnedFolderRow;
        if (row != null) ShowContextMenu(CreateFolderMenu(PinnedRoute(row), row), sender, args);
    }
}
