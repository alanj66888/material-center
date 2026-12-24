using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;

namespace MaterialCenter.WinUI;

public sealed class PhotoshopLayerNavigation : UserControl
{
    private readonly Expander expander = new() { Header = "图层", HorizontalAlignment = HorizontalAlignment.Stretch };
    private readonly ListView list = new() { IsItemClickEnabled = true, SelectionMode = ListViewSelectionMode.None,
        DisplayMemberPath = nameof(LayerEntry.Label), MaxHeight = 168 };
    private readonly TextBlock status = new() { TextWrapping = TextWrapping.Wrap, MaxWidth = 360 };
    private Func<int?, Task<JsonNode>>? read;
    private Func<string, Task<bool>>? show;
    private IReadOnlyList<LayerEntry>? entries;
    private int version;
    private bool loading, opening;

    internal IReadOnlyList<LayerEntry>? Entries => entries;
    internal int SelectedLayer { get; private set; } = -1;
    internal bool ListVisible => list.ActualHeight > 0;
    internal bool PickerOpen => expander.IsExpanded;
    internal string LayerStatus => status.Text;

    internal void ShowPicker() => expander.IsExpanded = true;
    internal void HidePicker() => expander.IsExpanded = false;

    public PhotoshopLayerNavigation()
    {
        var panel = new StackPanel { Spacing = 8 };
        panel.Children.Add(status);
        panel.Children.Add(list);
        expander.Content = panel;
        AutomationProperties.SetName(expander, "Photoshop 图层");
        AutomationProperties.SetName(list, "图层列表");
        ScrollViewer.SetHorizontalScrollBarVisibility(list, ScrollBarVisibility.Disabled);
        expander.Expanding += async (_, _) => await LoadAsync();
        list.ItemClick += async (_, args) =>
        {
            if (args.ClickedItem is LayerEntry entry) await OpenAsync(entry.Id);
        };
        Content = expander;
        Visibility = Visibility.Collapsed;
    }

    internal void Reset()
    {
        version++;
        Visibility = Visibility.Collapsed;
        expander.IsExpanded = false;
        read = null;
        show = null;
        list.ItemsSource = null;
        entries = null;
        SelectedLayer = -1;
        loading = opening = false;
        status.Text = "";
        expander.Header = "图层";
    }

    internal void Configure(MediaAsset row, LibraryService service, bool offline, bool quick, Func<string, Task<bool>> preview)
    {
        if (!row.SupportsDesignLayers) return;
        var (method, label) = row.TypeLabel switch
        {
            "XCF" => ("xcf-layers", "GIMP 图层"),
            "CLIP" => ("clip-layers", "Clip Studio Paint 图层"),
            "AF" or "AFDESIGN" or "AFPHOTO" or "AFPUB" => ("affinity-layers", "Affinity 图层"),
            "PROCREATE" => ("procreate-layers", "Procreate 图层"),
            "KRA" => ("raster-layers", "Krita 图层"),
            "ORA" => ("raster-layers", "OpenRaster 图层"),
            _ => ("photoshop-layers", "Photoshop 图层"),
        };
        AutomationProperties.SetName(expander, label);
        read = layer => layer == -1
            ? service.CallAsync("poster", new { id = row.Id, path = row.Path, root = row.Root, cached_only = offline,
                interactive = true, quick })
            : service.CallAsync(method, new { id = row.Id, path = row.Path, root = row.Root,
                cached_only = offline, quick, layer });
        show = preview;
        Visibility = Visibility.Visible;
    }

    internal async Task LoadAsync()
    {
        if (loading || entries != null || read is not { } load) return;
        var current = version;
        loading = true;
        status.Visibility = Visibility.Visible;
        status.Text = "正在读取图层…";
        try
        {
            var result = await load(null);
            if (current != version) return;
            if (result["layers"] is not JsonArray layers)
            {
                status.Text = "本机尚未缓存图层列表";
                return;
            }
            var items = new List<LayerEntry>(layers.Count + 1) { new(-1, "合成图", 0, "composite", true) };
            foreach (var item in layers.OfType<JsonObject>())
                items.Add(new(item["id"]!.GetValue<int>(), item["name"]!.GetValue<string>(),
                    item["depth"]!.GetValue<int>(), item["kind"]!.GetValue<string>(), item["visible"]!.GetValue<bool>(),
                    item["previewable"]?.GetValue<bool>() ?? true));
            entries = items;
            list.ItemsSource = items;
            status.Text = layers.Count == 0 ? "此文件没有独立图层" : "";
            status.Visibility = layers.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
        }
        catch (Exception error) when (error is ServiceException or IOException or TimeoutException or ObjectDisposedException)
        {
            if (current == version) status.Text = error.Message;
        }
        finally { if (current == version) loading = false; }
    }

    internal async Task OpenAsync(int layer)
    {
        if (opening || layer == SelectedLayer || read is not { } load || show is not { } preview ||
            entries?.FirstOrDefault(item => item.Id == layer) is not { } entry) return;
        if (!entry.Previewable)
        {
            status.Visibility = Visibility.Visible;
            status.Text = "此图层没有可独立查看的像素画面";
            return;
        }
        var current = version;
        opening = true;
        status.Visibility = Visibility.Visible;
        status.Text = "正在读取画面…";
        try
        {
            var result = await load(layer);
            if (current != version) return;
            if (result["path"]?.ToString() is not { } path)
            {
                status.Text = "本机尚未缓存这一画面";
                return;
            }
            if (!await preview(path) || current != version) return;
            SelectedLayer = layer;
            expander.Header = layer == -1 ? "图层" : new TextBlock { Text = entry.Name,
                TextTrimming = TextTrimming.CharacterEllipsis, MaxWidth = 132 };
            status.Visibility = Visibility.Collapsed;
        }
        catch (Exception error) when (error is ServiceException or IOException or TimeoutException or ObjectDisposedException
            or System.Runtime.InteropServices.COMException)
        {
            if (current == version) status.Text = error.Message;
        }
        finally { if (current == version) opening = false; }
    }

    internal sealed record LayerEntry(int Id, string Name, int Depth, string Kind, bool Visible, bool Previewable = true)
    {
        public string Label => new string('　', Math.Clamp(Depth, 0, 8)) + Name +
            (Kind is "group" or "artboard" ? " （组）" : "") + (Visible ? "" : " （隐藏）") +
            (Previewable ? "" : " （仅信息）");
    }
}
