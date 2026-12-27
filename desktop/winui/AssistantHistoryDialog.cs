using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Documents;
using Windows.System;

namespace MaterialCenter.WinUI;

internal sealed record AssistantHistoryHit(string Conversation, long? Turn);

internal static class AssistantHistoryDialog
{
    internal static async Task<AssistantHistoryHit?> OpenAsync(LibraryService service, XamlRoot owner, string conversation)
    {
        var query = new TextBox { Header = "关键词", PlaceholderText = "对话标题、消息、文件名或整理方案", MaxLength = 160 };
        var scope = new ComboBox { Header = "搜索范围", ItemsSource = new[] { "全部对话", "当前对话" }, SelectedIndex = 0 };
        var status = new TextBlock { TextWrapping = TextWrapping.Wrap };
        var matches = new ListView { Height = 302, SelectionMode = ListViewSelectionMode.Single };
        var more = new Button { Content = "加载更多结果", Visibility = Visibility.Collapsed };
        var content = new StackPanel { Spacing = 9, MinWidth = 355 };
        content.Children.Add(query);
        content.Children.Add(scope);
        content.Children.Add(status);
        content.Children.Add(matches);
        content.Children.Add(more);
        var dialog = new ContentDialog { XamlRoot = owner, Title = "搜索对话", Content = content,
            PrimaryButtonText = "打开", CloseButtonText = "关闭", IsPrimaryButtonEnabled = false };
        int? next = null;
        var pending = 0;
        var closed = false;
        var composing = false;
        AssistantHistoryHit? invoked = null;

        AssistantHistoryHit? Selected() => (matches.SelectedItem as FrameworkElement)?.Tag as AssistantHistoryHit;
        async Task LoadAsync(int offset, int request)
        {
            if (closed || request != pending) return;
            var phrase = query.Text.Trim();
            if (phrase.Length == 0) return;
            more.IsEnabled = false;
            status.Text = "正在搜索…";
            try
            {
                var found = await service.CallAsync("assistant-history-search", new
                {
                    query = phrase, conversation = scope.SelectedIndex == 1 ? conversation : null, offset
                });
                if (closed || request != pending) return;
                foreach (var hit in found["results"]!.AsArray().OfType<JsonObject>())
                {
                    var text = new TextBlock { TextWrapping = TextWrapping.Wrap };
                    text.Inlines.Add(new Run { Text = hit["leading"]!.ToString() });
                    text.Inlines.Add(new Run { Text = hit["match"]!.ToString(), FontWeight = Microsoft.UI.Text.FontWeights.Bold });
                    text.Inlines.Add(new Run { Text = hit["trailing"]!.ToString() });
                    var title = new TextBlock { Text = $"{hit["title"]} · {hit["source"]}", TextTrimming = TextTrimming.CharacterEllipsis,
                        FontWeight = Microsoft.UI.Text.FontWeights.SemiBold };
                    var row = new StackPanel { Spacing = 3, Padding = new Thickness(0, 4, 0, 4),
                        Tag = new AssistantHistoryHit(hit["conversation"]!.ToString(), hit["turn"]?.GetValue<long>()) };
                    row.Children.Add(title);
                    row.Children.Add(text);
                    matches.Items.Add(row);
                }
                if (offset == 0 && matches.Items.Count > 0) matches.SelectedIndex = 0;
                next = found["next"]?.GetValue<int>();
                more.Visibility = next.HasValue ? Visibility.Visible : Visibility.Collapsed;
                status.Text = matches.Items.Count == 0 ? "没有匹配的对话或消息" : $"已显示 {matches.Items.Count:N0} 条结果";
            }
            catch (Exception error) { if (!closed && request == pending) status.Text = error.Message; }
            finally { if (!closed && request == pending) more.IsEnabled = true; }
        }

        async Task ResetAsync()
        {
            var request = ++pending;
            matches.Items.Clear();
            next = null;
            more.Visibility = Visibility.Collapsed;
            status.Text = "";
            await Task.Delay(165);
            await LoadAsync(0, request);
        }

        void OpenSelected()
        {
            if (Selected() is not { } hit) return;
            invoked = hit;
            dialog.Hide();
        }

        query.TextChanged += async (_, _) => { if (!composing) await ResetAsync(); };
        query.TextCompositionStarted += (_, _) =>
        {
            composing = true;
            pending++;
            matches.Items.Clear();
        };
        query.TextCompositionEnded += async (_, _) => { composing = false; await ResetAsync(); };
        scope.SelectionChanged += async (_, _) => await ResetAsync();
        matches.SelectionChanged += (_, _) => dialog.IsPrimaryButtonEnabled = Selected() is not null;
        matches.DoubleTapped += (_, _) => OpenSelected();
        query.KeyDown += (_, args) =>
        {
            if (!composing && args.Key == VirtualKey.Enter && Selected() is not null) { args.Handled = true; OpenSelected(); }
        };
        matches.KeyDown += (_, args) =>
        {
            if (args.Key == VirtualKey.Enter && Selected() is not null) { args.Handled = true; OpenSelected(); }
        };
        more.Click += async (_, _) => { if (next is { } offset) await LoadAsync(offset, pending); };
        dialog.Opened += (_, _) => query.Focus(FocusState.Programmatic);
        dialog.Closed += (_, _) => closed = true;
        var result = await dialog.ShowAsync();
        return invoked ?? (result == ContentDialogResult.Primary ? Selected() : null);
    }
}
