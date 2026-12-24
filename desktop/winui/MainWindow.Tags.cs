using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Windows.ApplicationModel.DataTransfer;
using Windows.System;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow
{
    private sealed class TagDraft(string baseline, string fingerprint)
    {
        public string Baseline = baseline;
        public string Text = baseline;
        public string Fingerprint { get; } = fingerprint;
        public bool Saving;
        public string Error = "";
    }

    private readonly Dictionary<string, TagDraft> drafts = [];
    private readonly DispatcherTimer tagDraftSaveTimer = new() { Interval = TimeSpan.FromMilliseconds(250) };
    private bool bindingTags;
    private bool tagOperationRunning;
    private ContentDialog? tagRemovalDialog;
    private MediaAsset[] tagTargets = [];
    private string tagIdentity = "";
    private string tagBaseline = "";
    private string tagFingerprint = "";
    private bool tagTargetsWritable;
    private const string TagClipboardFormat = "MaterialCenter.Tags.v1";
    private static string DraftKey(MediaAsset row) => row.Identifier + "\0" + row.Path;
    private static string DraftPath(string key) => key[(key.IndexOf('\0') + 1)..];

    private TagDraft? ActiveTagDraft() => drafts.GetValueOrDefault(tagIdentity) is { } draft &&
        draft.Fingerprint == tagFingerprint ? draft : null;

    private void ScheduleTagDraftSave()
    {
        tagDraftSaveTimer.Stop();
        tagDraftSaveTimer.Start();
    }

    private void RestoreTagDrafts(JsonNode workspace)
    {
        if (workspace["tag_drafts"] is not JsonArray entries) return;
        foreach (var entry in entries.OfType<JsonObject>())
            if (entry["target"] is JsonValue key && key.TryGetValue<string>(out var target) && !string.IsNullOrEmpty(target) &&
                entry["fingerprint"] is JsonValue version && version.TryGetValue<string>(out var fingerprint) && fingerprint is { Length: 64 } &&
                entry["baseline"] is JsonValue original && original.TryGetValue<string>(out var baseline) && baseline != null &&
                entry["text"] is JsonValue draft && draft.TryGetValue<string>(out var text) && text != null && text != baseline)
                drafts[target] = new(baseline, fingerprint) { Text = text };
    }
    private void MoveTagDrafts(IReadOnlyDictionary<string, string> paths)
    {
        foreach (var (key, draft) in drafts.ToArray())
        {
            var mapped = string.Join('\n', key.Split('\n').Select(part =>
                paths.TryGetValue(DraftPath(part), out var target) ? part[..(part.IndexOf('\0') + 1)] + target : part
            ).Order(StringComparer.Ordinal));
            if (mapped != key && drafts.TryAdd(mapped, draft)) drafts.Remove(key);
        }
    }
    private static string[] SplitTags(string text) => text.Split([',', '，', ';', '；'], StringSplitOptions.TrimEntries | StringSplitOptions.RemoveEmptyEntries).Distinct(StringComparer.Ordinal).ToArray();

    private void RefreshTagEditor()
    {
        var rows = chosen.Values.Where(row => !row.IsTrash).ToArray();
        if (rows.Length == 0 && selected is { IsTrash: false } row) rows = [row];
        var identity = rows.Length switch
        {
            0 => "",
            1 => DraftKey(rows[0]),
            _ => string.Join('\n', rows.Select(DraftKey).Order(StringComparer.Ordinal))
        };
        var changedSelection = identity != tagIdentity;
        tagTargets = rows;
        tagIdentity = identity;
        tagBaseline = rows.Length == 1 ? rows[0].Tags : "";
        tagFingerprint = rows.Length > 0 ? Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(
            string.Join('\0', rows.OrderBy(DraftKey, StringComparer.Ordinal).Select(asset => asset.CacheKey))))) : "";
        var draft = ActiveTagDraft();
        var value = draft?.Text ?? tagBaseline;
        tagTargetsWritable = rows.Length > 0 && rows.All(asset => Roots.Any(root => root["id"]?.GetValue<long>() == asset.Root && root["available"]?.GetValue<bool>() == true));
        bindingTags = true;
        try
        {
            TagsEditor.Visibility = rows.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
            if (TagsBox.Text != value) TagsBox.Text = value;
            if (changedSelection) TagsBox.SelectionStart = TagsBox.Text.Length;
            TagsBox.IsEnabled = TagSuggestionsButton.IsEnabled = rows.Length > 0 && !tagOperationRunning;
            FavoriteButton.Visibility = rows.Length == 1 ? Visibility.Visible : Visibility.Collapsed;
            FavoriteButton.IsChecked = rows.Length == 1 && rows[0].Favorite;
            SaveTagsButton.Content = rows.Length > 1 ? "追加标签" : "保存标签";
            RefreshRatingEditor();
            RefreshTagDraftStatus(draft);
        }
        finally { bindingTags = false; }
    }

    private bool HasTagChanges(TagDraft draft) => tagTargets.Length > 1
        ? SplitTags(draft.Text).Length > 0
        : !SplitTags(draft.Baseline).ToHashSet(StringComparer.Ordinal).SetEquals(SplitTags(draft.Text));

    private void RefreshTagDraftStatus(TagDraft? draft)
    {
        var changed = draft != null && HasTagChanges(draft);
        SaveTagsButton.IsEnabled = tagTargetsWritable && TagsBox.IsEnabled && draft is { Saving: false } && changed;
        TagDraftText.Text = draft switch
        {
            { Saving: true } => "正在保存标签…",
            _ when tagOperationRunning => "正在处理标签…",
            { Error.Length: > 0 } => "保存失败 · 草稿已保留",
            _ when !tagTargetsWritable => changed ? "离线草稿 · 重连后保存" : "离线可编辑草稿，重连后保存",
            _ when changed && tagTargets.Length == 1 && !SplitTags(draft!.Baseline).ToHashSet(StringComparer.Ordinal).SetEquals(SplitTags(tagBaseline))
                => "未保存 · 将合并同事的更新",
            _ when changed => "未保存 · 回车保存，Esc 撤销",
            _ when tagTargets.Length > 1 => "批量追加，保留已有标签",
            _ => "标签用逗号分隔，回车保存"
        };
        ToolTipService.SetToolTip(TagDraftText, draft?.Error is { Length: > 0 } error ? error : TagDraftText.Text);
    }

    private void CaptureTagEdit(TextBox sender, TextBoxTextChangingEventArgs args)
    {
        if (bindingTags || tagTargets.Length == 0) return;
        // 先保存草稿，随后到达的后台刷新也能读到刚输入的内容。
        var draft = ActiveTagDraft();
        if (draft == null) drafts[tagIdentity] = draft = new(tagBaseline, tagFingerprint);
        draft.Text = sender.Text;
        draft.Error = "";
        if (!draft.Saving && draft.Text == draft.Baseline) drafts.Remove(tagIdentity);
        ScheduleTagDraftSave();
    }

    private void OnTagsEdited(object sender, TextChangedEventArgs args)
    {
        if (bindingTags || tagTargets.Length == 0) return;
        RefreshTagDraftStatus(ActiveTagDraft());
    }

    private async void OnTagsKeyDown(object sender, KeyRoutedEventArgs args)
    {
        if (args.Key == VirtualKey.Enter)
        {
            args.Handled = true;
            await SaveTagsAsync();
        }
        else if (args.Key == VirtualKey.Escape && ActiveTagDraft() is { Saving: false })
        {
            args.Handled = true;
            drafts.Remove(tagIdentity);
            ScheduleTagDraftSave();
            RefreshTagEditor();
        }
    }

    private async void SaveTags(object sender, RoutedEventArgs args) => await SaveTagsAsync();

    private async Task SaveTagsAsync()
    {
        if (service == null || !tagTargetsWritable || !TagsBox.IsEnabled ||
            ActiveTagDraft() is not { Saving: false } draft || !HasTagChanges(draft)) return;
        var targets = tagTargets;
        var identity = tagIdentity;
        var submitted = draft.Text;
        var baseline = draft.Baseline;
        draft.Saving = true;
        draft.Error = "";
        RefreshTagEditor();
        try
        {
            if (targets.Length == 1)
                await service.ActionAsync("update", new { id = targets[0].Id, tags = submitted, base_tags = baseline, expected_paths = ExpectedPaths(targets) });
            else
                await service.ActionAsync("tags", new { ids = targets.Select(asset => asset.Id).ToArray(), tags = SplitTags(submitted), expected_paths = ExpectedPaths(targets) });
            draft.Saving = false;
            if (draft.Text == submitted && ReferenceEquals(drafts.GetValueOrDefault(identity), draft)) drafts.Remove(identity);
            else if (targets.Length == 1) draft.Baseline = submitted;
            ScheduleTagDraftSave();
            await ReloadAsync();
        }
        catch (Exception error)
        {
            draft.Saving = false;
            draft.Error = error.Message;
            if (tagIdentity == identity) RefreshTagEditor();
            ShowNotice(error.Message, InfoBarSeverity.Error);
        }
    }

    private static DataPackage CreateTagClipboardData(string[] tags)
    {
        var data = new DataPackage();
        data.SetText(string.Join(", ", tags));
        data.SetData(TagClipboardFormat, JsonSerializer.Serialize(tags));
        return data;
    }

    private void CopyTags(string[] tags)
    {
        try
        {
            Clipboard.SetContent(CreateTagClipboardData(tags));
            StatusText.Text = $"已复制 {tags.Length:N0} 个标签";
        }
        catch (Exception error) { ShowNotice("无法复制标签：" + error.Message, InfoBarSeverity.Warning); }
    }

    private static bool ClipboardContainsTags()
    {
        try { return Clipboard.GetContent().Contains(TagClipboardFormat); }
        catch (Exception) { return false; }
    }

    private static async Task<string[]> ReadClipboardTagsAsync(DataPackageView data)
    {
        if (!data.Contains(TagClipboardFormat) || await data.GetDataAsync(TagClipboardFormat) is not string { Length: <= 24_000 } payload)
            return [];
        var tags = JsonSerializer.Deserialize<string[]>(payload) ?? [];
        return SplitTags(string.Join(',', tags)).ToArray();
    }

    private void OnSidebarTagContext(UIElement sender, ContextRequestedEventArgs args)
    {
        var target = FindParent<ListViewItem>(args.OriginalSource, TagsList)?.Content as SidebarTag;
        if (target == null && !args.TryGetPosition(sender, out _)) target = TagsList.SelectedItem as SidebarTag;
        if (target == null) return;
        var menu = new MenuFlyout();
        var view = new MenuFlyoutItem { Text = "查看带此标签的素材", Icon = new SymbolIcon(Symbol.View) };
        view.Click += async (_, _) => await NavigateAsync(new("tag", Folder: target.Name));
        var copy = new MenuFlyoutItem { Text = "复制标签", Icon = new SymbolIcon(Symbol.Copy) };
        copy.Click += (_, _) => CopyTags([target.Name]);
        menu.Items.Add(view);
        menu.Items.Add(copy);
        ShowContextMenu(menu, sender, args);
    }

    private bool CanApplyTagOperation() =>
        !stopped && !loading && tagTargetsWritable && TagsBox.IsEnabled && !drafts.Values.Any(draft => draft.Saving);

    private void FillTagActions(IList<MenuFlyoutItemBase> items)
    {
        var identity = tagIdentity;
        var editable = CanApplyTagOperation();
        var common = new HashSet<string>(StringComparer.Ordinal);
        if (tagTargets.Length > 0) common.UnionWith(SplitTags(tagTargets[0].Tags));
        for (var index = 1; index < tagTargets.Length && common.Count > 0; index++)
            common.IntersectWith(SplitTags(tagTargets[index].Tags));
        var edit = new MenuFlyoutItem { Text = tagTargets.Length > 1 ? "追加标签…" : "编辑标签…", IsEnabled = TagsBox.IsEnabled };
        edit.Click += (_, _) => { if (identity == tagIdentity) FocusTagEditor(); };
        var copy = new MenuFlyoutItem
        {
            Text = tagTargets.Length > 1 ? "复制共同标签" : "复制标签",
            Icon = new SymbolIcon(Symbol.Copy), IsEnabled = common.Count > 0
        };
        copy.Click += (_, _) => CopyTags(common.Order(StringComparer.CurrentCulture).ToArray());
        var paste = new MenuFlyoutItem
        {
            Text = "粘贴标签", Icon = new SymbolIcon(Symbol.Paste),
            IsEnabled = editable && ClipboardContainsTags()
        };
        paste.Click += async (_, _) => await PasteTagsAsync(identity);
        var remove = new MenuFlyoutItem
        {
            Text = "移除标签…", IsEnabled = editable && tagTargets.Any(row => SplitTags(row.Tags).Length > 0)
        };
        remove.Click += async (_, _) => await ChooseTagsToRemoveAsync(identity);
        items.Add(edit);
        items.Add(new MenuFlyoutSeparator());
        items.Add(copy);
        items.Add(paste);
        items.Add(remove);
    }

    private void OnBatchTagActionsOpening(object sender, object args)
    {
        if (sender is not MenuFlyout menu) return;
        menu.Items.Clear();
        FillTagActions(menu.Items);
    }

    private async Task PasteTagsAsync(string identity)
    {
        if (identity != tagIdentity || !CanApplyTagOperation()) return;
        try
        {
            var tags = await ReadClipboardTagsAsync(Clipboard.GetContent());
            if (tags.Length > 0 && identity == tagIdentity) await ApplyTagOperationAsync(tags, remove: false);
        }
        catch (Exception error) { ShowNotice("无法粘贴标签：" + error.Message, InfoBarSeverity.Warning); }
    }

    private async Task ChooseTagsToRemoveAsync(string identity)
    {
        if (identity != tagIdentity || !CanApplyTagOperation() || tagRemovalDialog != null) return;
        var tags = tagTargets.SelectMany(row => SplitTags(row.Tags)).Distinct(StringComparer.Ordinal)
            .Order(StringComparer.CurrentCulture).ToArray();
        if (tags.Length == 0) return;
        var choices = new ListView { ItemsSource = tags, SelectionMode = ListViewSelectionMode.Multiple, MaxHeight = 310 };
        AutomationProperties.SetName(choices, "要移除的标签");
        var dialog = new ContentDialog
        {
            XamlRoot = RootGrid.XamlRoot, Title = $"从 {tagTargets.Length:N0} 个素材移除标签",
            Content = choices, PrimaryButtonText = "移除所选标签", CloseButtonText = "取消",
            IsPrimaryButtonEnabled = false, DefaultButton = ContentDialogButton.Close
        };
        choices.SelectionChanged += (_, _) => dialog.IsPrimaryButtonEnabled = choices.SelectedItems.Count > 0;
        tagRemovalDialog = dialog;
        try
        {
            if (await dialog.ShowAsync() == ContentDialogResult.Primary && identity == tagIdentity)
                await ApplyTagOperationAsync(choices.SelectedItems.OfType<string>().ToArray(), remove: true);
        }
        catch (Exception error) { ShowNotice(error.Message, InfoBarSeverity.Error); }
        finally { tagRemovalDialog = null; }
    }

    private async Task ApplyTagOperationAsync(string[] tags, bool remove)
    {
        if (service == null || tags.Length == 0 || !CanApplyTagOperation()) return;
        var targets = tagTargets;
        tagOperationRunning = true;
        RefreshTagEditor();
        try
        {
            await service.ActionAsync("tags", new
            {
                ids = targets.Select(asset => asset.Id), tags, mode = remove ? "remove" : "append",
                expected_paths = ExpectedPaths(targets)
            });
            if (stopped) return;
            await ReloadAsync();
            StatusText.Text = remove ? $"已从 {targets.Length:N0} 个素材移除所选标签" : $"已为 {targets.Length:N0} 个素材追加标签";
        }
        catch (Exception error) { ShowNotice(error.Message, InfoBarSeverity.Error); }
        finally
        {
            tagOperationRunning = false;
            if (!stopped) RefreshTagEditor();
        }
    }

    private void FocusTagEditor()
    {
        if (!TagsBox.IsEnabled || TagsEditor.Visibility != Visibility.Visible) return;
        TagsBox.Focus(FocusState.Keyboard);
        TagsBox.SelectionStart = TagsBox.Text.Length;
    }

    private IEnumerable<string> SuggestedTags()
    {
        var current = SplitTags(TagsBox.Text).ToHashSet(StringComparer.Ordinal);
        var tail = TagsBox.Text.Split([',', '，', ';', '；'])[^1].Trim();
        var prefix = SplitTags(tagBaseline).Contains(tail) ? "" : tail;
        return catalog?["tags"]?.AsArray()
            .OrderByDescending(item => item?["count"]?.GetValue<int>() ?? 0)
            .Select(item => item?["tag"]?.ToString() ?? "")
            .Where(tag => tag.Length != 0 && !current.Contains(tag) && tag.Contains(prefix, StringComparison.OrdinalIgnoreCase)).Take(20) ?? [];
    }

    private void InsertTagSuggestion(string tag)
    {
        var parts = TagsBox.Text.Split([',', '，', ';', '；']).ToList();
        if (SplitTags(tagBaseline).Contains(parts[^1].Trim())) parts.Add(tag);
        else parts[^1] = tag;
        TagsBox.Text = string.Join(", ", SplitTags(string.Join(',', parts))) + ", ";
        FocusTagEditor();
    }

    private void ShowTagSuggestions(object sender, RoutedEventArgs args)
    {
        var menu = new MenuFlyout();
        var identity = tagIdentity;
        foreach (var tag in SuggestedTags())
        {
            var item = new MenuFlyoutItem { Text = tag };
            item.Click += (_, _) => { if (tagIdentity == identity) InsertTagSuggestion(tag); };
            menu.Items.Add(item);
        }
        if (menu.Items.Count == 0) menu.Items.Add(new MenuFlyoutItem { Text = "没有匹配的已有标签", IsEnabled = false });
        menu.ShowAt(TagSuggestionsButton);
    }
}
