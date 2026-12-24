using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow
{
    private string organizerEndpoint = "";
    private string organizerModel = "";
    private int organizerCallLimit = 20;
    private bool organizerShare = true;
    private bool organizing;
    private ContentDialog? organizerDialog;

    private sealed record TagSuggestion(long Id, string Name, string Folder, string Tag)
    {
        public override string ToString() => $"{Tag}    ·    {Folder} / {Name}";
    }

    private bool CanOrganize() => !stopped && !loading && !organizing && queueRun?.IsCompleted != false && route.Mode != "trash" &&
        chosen.Count is > 0 and <= 5000 && chosen.Values.Any(row => row.Kind is "image" or "video");

    private async void OnOrganizeAssets(object sender, RoutedEventArgs args) => await OrganizeAssetsAsync();

    private async Task OrganizeAssetsAsync()
    {
        if (service == null || !CanOrganize()) return;
        var targets = chosen.Values.Select(row => new { id = row.Id, path = row.Path }).ToArray();
        organizing = true;
        OrganizeButton.IsEnabled = false;
        try
        {
            var profiles = (await ModelConnection.ReadAsync(service)).Where(item => item.VisionModel.Length > 0).ToArray();
            var endpoint = new TextBox { Header = "兼容 API 地址", Text = organizerEndpoint,
                PlaceholderText = "https://服务商地址/v1", MaxLength = 2048, IsSpellCheckEnabled = false };
            var model = new TextBox { Header = "支持图片输入的模型名称", Text = organizerModel, MaxLength = 120 };
            var key = new PasswordBox { Header = "API 密钥（仅用于本次）", MaxLength = 4096 };
            var limit = new NumberBox
            {
                Header = "本批最多调用次数", Minimum = 0, Maximum = 100, Value = organizerCallLimit,
                SmallChange = 1, SpinButtonPlacementMode = NumberBoxSpinButtonPlacementMode.Compact
            };
            var form = new StackPanel { Spacing = 12, MinWidth = 300 };
            var share = new CheckBox { Content = "在共享素材库内复用识别建议", IsChecked = organizerShare };
            var connections = new ComboBox { Header = "素材识别连接", HorizontalAlignment = HorizontalAlignment.Stretch };
            connections.ItemsSource = new[] { "手动配置" }.Concat(profiles.Select(item => $"{item.Name} · {item.VisionModel}")).ToArray();
            connections.SelectedIndex = Array.FindIndex(profiles, item => item.DefaultVision) + 1;
            if (profiles.Length > 0) form.Children.Add(connections);
            foreach (var field in new Control[] { endpoint, model, key, limit, share }) form.Children.Add(field);
            var config = OrganizerDialog("AI 整理", form, "预估调用量", "取消");
            void Validate()
            {
                var connection = connections.SelectedIndex > 0 ? profiles[connections.SelectedIndex - 1] : null;
                endpoint.Visibility = model.Visibility = connection is null ? Visibility.Visible : Visibility.Collapsed;
                key.PlaceholderText = connection?.HasKey == true ? "留空使用已保存密钥" : "";
                config.IsPrimaryButtonEnabled = (connection is not null || !string.IsNullOrWhiteSpace(endpoint.Text) &&
                    !string.IsNullOrWhiteSpace(model.Text)) && limit.Value is >= 0 and <= 100 && limit.Value % 1 == 0;
            }
            connections.SelectionChanged += (_, _) => { key.Password = ""; Validate(); };
            endpoint.TextChanged += (_, _) => Validate();
            model.TextChanged += (_, _) => Validate();
            limit.ValueChanged += (_, _) => Validate();
            Validate();
            var configure = await config.ShowAsync();
            var secret = key.Password.Trim();
            key.Password = "";
            if (configure != ContentDialogResult.Primary || stopped) return;
            var profile = connections.SelectedIndex > 0 ? profiles[connections.SelectedIndex - 1].Id : null;

            StatusText.Text = "正在读取本机封面并预估调用量…";
            var plan = await service.CallAsync("ai-plan", new
            {
                endpoint = endpoint.Text.Trim(), model = model.Text.Trim(), limit = (int)limit.Value,
                share = share.IsChecked == true, targets, profile
            });
            if (stopped) return;
            if (profile is null)
            {
                organizerEndpoint = plan["endpoint"]!.GetValue<string>();
                organizerModel = model.Text.Trim();
            }
            organizerCallLimit = (int)limit.Value;
            organizerShare = share.IsChecked == true;
            _ = PersistAsync();
            var calls = plan["calls"]!.GetValue<int>();
            var cached = plan["cached_assets"]!.GetValue<int>();
            var waiting = plan["team_waiting_assets"]!.GetValue<int>();
            var confirmation = OrganizerDialog("确认识别预算", OrganizerEstimate(plan, calls, cached),
                calls > 0 ? "开始识别" : waiting > 0 ? "检查团队建议" : "查看缓存建议", "取消");
            confirmation.IsPrimaryButtonEnabled = calls > 0 || cached > 0 || waiting > 0;
            if (await confirmation.ShowAsync() != ContentDialogResult.Primary || stopped) return;
            var identifier = plan["plan"]!.GetValue<string>();
            var reply = await RunOrganizerAsync(identifier, secret);
            secret = "";
            if (!stopped) await ReviewOrganizerAsync(identifier, reply);
        }
        catch (Exception error) { if (!stopped) ShowNotice(error.Message, InfoBarSeverity.Error); }
        finally
        {
            organizing = false;
            organizerDialog = null;
            if (!stopped)
            {
                OrganizeButton.IsEnabled = CanOrganize();
                if (StatusText.Text == "正在读取本机封面并预估调用量…") StatusText.Text = "就绪";
            }
        }
    }

    private StackPanel OrganizerEstimate(JsonNode plan, int calls, int cached)
    {
        var info = new StackPanel { Spacing = 10 };
        void Note(string message) => info.Children.Add(new TextBlock { Text = message, TextWrapping = TextWrapping.Wrap });
        Note($"选中 {plan["selected"]} 项 · 已缓存识别结果 {cached} 项");
        Note($"本批最多调用 {calls} 次。每次发送一张最长边 {plan["poster_pixels"]} 像素的缓存封面，限制 {plan["output_tokens"]} 个输出 token。");
        if (calls > 0) Note($"发送到 {plan["endpoint"]}。相同封面合并识别，费用以模型服务商实际计量为准。");
        if (plan["team_enabled"]?.GetValue<bool>() == true)
        {
            Note($"其中 {plan["team_cached_assets"]} 项可复用团队识别。共享盘会保存封面指纹和待审核的标签建议。");
            if (plan["team_waiting_assets"]!.GetValue<int>() > 0)
                Note($"{plan["team_waiting_assets"]} 项共享状态待确认，本批跳过模型调用。");
        }
        var missing = plan["missing"]!.GetValue<int>();
        var unsupported = plan["unsupported"]!.GetValue<int>();
        var deferred = plan["deferred_assets"]!.GetValue<int>();
        if (missing > 0) Note($"{missing} 项尚无本机封面。");
        if (unsupported > 0) Note($"{unsupported} 项属于当前不识别的素材类型。");
        if (deferred > 0) Note($"{deferred} 项因调用上限留到后续批次。");
        return info;
    }

    private ContentDialog OrganizerDialog(string title, object content, string primary, string close) => organizerDialog = new()
    {
        XamlRoot = RootGrid.XamlRoot, Title = title, Content = content, PrimaryButtonText = primary,
        CloseButtonText = close, DefaultButton = ContentDialogButton.Close
    };

    private async Task<JsonNode> RunOrganizerAsync(string identifier, string secret)
    {
        var progress = new StackPanel { Spacing = 12, HorizontalAlignment = HorizontalAlignment.Center };
        progress.Children.Add(new ProgressRing { IsActive = true, Width = 36, Height = 36 });
        var status = new TextBlock { Text = "正在准备…", HorizontalAlignment = HorizontalAlignment.Center };
        progress.Children.Add(status);
        progress.Children.Add(new TextBlock { Text = "停止后会保留已经完成的识别结果。", TextWrapping = TextWrapping.Wrap });
        var dialog = OrganizerDialog("正在识别封面", progress, "", "停止");
        var dismissed = dialog.ShowAsync().AsTask();
        var running = service!.CallAsync("ai-run", new { plan = identifier, api_key = secret });
        var timer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(1) };
        var polling = false;
        timer.Tick += async (_, _) =>
        {
            if (polling || stopped || running.IsCompleted) return;
            polling = true;
            try
            {
                var state = await service.CallAsync("ai-status", new { plan = identifier });
                if (!dismissed.IsCompleted) status.Text = $"已调用 {state["attempted"]} / {state["planned"]} 次，完成 {state["completed"]} 次";
            }
            catch (Exception) { }
            finally { polling = false; }
        };
        timer.Start();
        try
        {
            if (await Task.WhenAny(dismissed, running) == dismissed && !running.IsCompleted)
                await service.CallAsync("ai-cancel", new { plan = identifier });
            else if (!dismissed.IsCompleted)
                dialog.Hide();
            await dismissed;
            return await running;
        }
        finally { timer.Stop(); }
    }

    private async Task ReviewOrganizerAsync(string identifier, JsonNode reply)
    {
        var count = reply["suggestions"]!.AsArray().Sum(row => row!["tags"]!.AsArray().Count);
        var status = $"已调用 {reply["attempted"]} 次，生成 {count:N0} 条标签建议。";
        if (reply["cancelled"]?.GetValue<bool>() == true) status += " 已停止。";
        if (reply["team_waiting_assets"] is JsonNode waiting && waiting.GetValue<int>() > 0)
            status += $" {waiting} 项等待团队建议或共享盘恢复。";
        if (reply["errors"]?.AsArray().FirstOrDefault() is { } error) status += " " + error.GetValue<string>();
        if (count == 0)
        {
            ShowNotice(status, InfoBarSeverity.Informational);
            return;
        }
        var (resultCode, choices) = await ChooseOrganizerTagsAsync(reply, status, persistent: false);
        if (resultCode != ContentDialogResult.Primary || stopped) return;
        var result = await service!.CallAsync("ai-apply", new { plan = identifier, choices });
        await ReloadAsync();
        StatusText.Text = $"已为 {result["applied"]} 项素材追加审核通过的标签";
        if (result["errors"]?.AsArray().FirstOrDefault() is { } failed)
            ShowNotice(StatusText.Text + "。" + failed.GetValue<string>(), InfoBarSeverity.Warning);
    }

    private async Task<(ContentDialogResult, Dictionary<string, string[]>)> ChooseOrganizerTagsAsync(
        JsonNode reply, string status, bool persistent)
    {
        var items = reply["suggestions"]!.AsArray().SelectMany(row => row!["tags"]!.AsArray().Select(tag =>
            new TagSuggestion(row["id"]!.GetValue<long>(), row["name"]!.GetValue<string>(),
                Path.GetFileName(Path.GetDirectoryName(row["path"]!.GetValue<string>())) ?? "", tag!.GetValue<string>()))).ToArray();
        var list = new ListView { ItemsSource = items, SelectionMode = ListViewSelectionMode.Multiple, Height = 300 };
        var body = new StackPanel { Spacing = 8 };
        body.Children.Add(new TextBlock { Text = status, TextWrapping = TextWrapping.Wrap });
        body.Children.Add(new TextBlock { Text = "勾选后追加到素材的共享标签。", TextWrapping = TextWrapping.Wrap });
        var all = new Button { Content = "选择全部建议" };
        all.Click += (_, _) => list.SelectAll();
        body.Children.Add(all);
        body.Children.Add(list);
        var review = OrganizerDialog("审核标签建议", body, "应用所选", "关闭");
        if (persistent) review.SecondaryButtonText = "跳过本页";
        review.IsPrimaryButtonEnabled = false;
        list.SelectionChanged += (_, _) => review.IsPrimaryButtonEnabled = list.SelectedItems.Count > 0;
        var action = await review.ShowAsync();
        var chosenTags = action == ContentDialogResult.Secondary ? items : list.SelectedItems.OfType<TagSuggestion>();
        var choices = chosenTags.GroupBy(item => item.Id)
            .ToDictionary(group => group.Key.ToString(), group => group.Select(item => item.Tag).ToArray());
        return (action, choices);
    }
}
