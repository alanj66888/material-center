using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace MaterialCenter.WinUI;

public sealed partial class MainWindow
{
    private Task? queueRun;
    private bool queueManagerActive;

    private sealed record OrganizerJob(string Id, string Name, string Folder)
    {
        public override string ToString() => Folder.Length == 0 ? Name : $"{Name} / {Folder}";
    }

    private async void OnOrganizerQueue(object sender, RoutedEventArgs args) => await OpenOrganizerQueueAsync();

    private async Task OpenOrganizerQueueAsync(string? preferredJob = null)
    {
        if (stopped || !initialized || service == null || organizing || queueManagerActive ||
            settingsDialog != null || sharedDialog != null || advancedFiltersDialog != null) return;
        queueManagerActive = true;
        var source = route.Mode == "folder" && route.SmartFolderId == null ? CurrentRoot?["path"]?.ToString() : null;
        var folder = route.Folder;
        var selectedJob = preferredJob;
        try
        {
            while (!stopped)
            {
                var result = await service.CallAsync("ai-jobs");
                var jobs = result["jobs"]!.AsArray().Select(entry =>
                {
                    var scope = entry!["scope_label"]?.ToString();
                    return new OrganizerJob(entry["id"]!.ToString(),
                        string.IsNullOrEmpty(scope) ? RootName(entry["source"]!.ToString()) : scope,
                        entry["folder"]!.ToString());
                }).ToArray();
                var list = new ComboBox { Header = "任务", ItemsSource = jobs, HorizontalAlignment = HorizontalAlignment.Stretch };
                list.SelectedItem = jobs.FirstOrDefault(entry => entry.Id == selectedJob) ?? jobs.FirstOrDefault();
                var stats = new TextBlock { TextWrapping = TextWrapping.Wrap };
                var panel = new StackPanel { Spacing = 10, MinWidth = 340 };
                panel.Children.Add(list);
                panel.Children.Add(stats);
                var controls = new CommandBar { DefaultLabelPosition = CommandBarDefaultLabelPosition.Right, IsDynamicOverflowEnabled = false };
                panel.Children.Add(controls);
                var dialog = OrganizerDialog("AI 整理任务", panel, "开始或继续", "关闭");
                if (source != null) dialog.SecondaryButtonText = "新建任务";
                var command = "";
                AppBarButton Command(string label, string symbol, string action)
                {
                    var button = new AppBarButton { Label = label, Icon = new FontIcon { Glyph = symbol }, IsEnabled = false };
                    button.Click += (_, _) => { command = action; dialog.Hide(); };
                    controls.PrimaryCommands.Add(button);
                    return button;
                }
                var pause = Command("暂停", "\uE769", "pause");
                var review = Command("审核", "\uE73E", "review");
                var retry = Command("复查等待项", "\uE72C", "retry");
                var budget = Command("调整上限", "\uE713", "budget");
                var reading = false;
                async Task UpdateAsync()
                {
                    if (reading || stopped) return;
                    if (list.SelectedItem is not OrganizerJob job)
                    {
                        stats.Text = source != null ? "可为当前文件夹及其子目录创建整理任务。" : "进入一个素材库或文件夹后即可新建任务。";
                        dialog.IsPrimaryButtonEnabled = false;
                        return;
                    }
                    reading = true;
                    try
                    {
                        var state = await service.CallAsync("ai-job-status", new { job = job.Id });
                        if (stopped || list.SelectedItem is not OrganizerJob current || current.Id != job.Id) return;
                        var active = state["running"]?.GetValue<bool>() == true;
                        var processing = queueRun?.IsCompleted == false || active;
                        var pending = JobCount(state, "todo");
                        var capped = JobCount(state, "budget");
                        var spent = state["spent"]!.GetValue<int>();
                        var limit = state["budget"]!.GetValue<int>();
                        var scanned = state["scanned"]!.GetValue<int>();
                        var phase = active ? "正在整理" : state["scan_complete"]?.GetValue<bool>() == true ? "范围已检查" : "等待继续";
                        var missing = JobCount(state, "missing");
                        var waiting = JobCount(state, "waiting");
                        var uncertain = JobCount(state, "uncertain");
                        stats.Text = $"{phase} · 已检查 {scanned:N0} / {state["total"]!.GetValue<int>():N0} 项\n" +
                            $"已计入 {spent:N0} / {limit:N0} 次 · 待审核 {JobCount(state, "review"):N0} 项\n" +
                            $"无封面 {missing:N0} · 等待团队 {waiting:N0} · 达上限 {capped:N0} · 调用结果未确认 {uncertain:N0}";
                        if (JobCount(state, "changed") is > 0 and var changed)
                            stats.Text += $" · 已变更或移除 {changed:N0}";
                        if (state["last_error"]?.GetValue<string>() is { Length: > 0 } error) stats.Text += "\n" + error;
                        pause.IsEnabled = active;
                        review.IsEnabled = !processing && JobCount(state, "review") > 0;
                        retry.IsEnabled = !processing && missing + waiting + uncertain > 0;
                        budget.IsEnabled = !processing;
                        dialog.IsPrimaryButtonEnabled = !processing &&
                            (state["scan_complete"]?.GetValue<bool>() != true || pending > 0 || spent < limit && capped > 0);
                    }
                    catch (Exception error) { if (!stopped) stats.Text = error.Message; }
                    finally { reading = false; }
                }
                dialog.IsPrimaryButtonEnabled = false;
                list.SelectionChanged += async (_, _) => await UpdateAsync();
                var timer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(1) };
                timer.Tick += async (_, _) => await UpdateAsync();
                await UpdateAsync();
                timer.Start();
                ContentDialogResult response;
                try { response = await dialog.ShowAsync(); }
                finally { timer.Stop(); }
                var selection = list.SelectedItem as OrganizerJob;
                selectedJob = selection?.Id;
                if (response == ContentDialogResult.Secondary && source != null)
                    selectedJob = await CreateOrganizerJobAsync(source, folder) ?? selectedJob;
                else if (selection != null && response == ContentDialogResult.Primary)
                    await ConfirmOrganizerJobAsync(selection.Id, retry: false);
                else if (selection != null && command.Length != 0)
                {
                    switch (command)
                    {
                        case "pause": await service.CallAsync("ai-job-pause", new { job = selection.Id }); break;
                        case "retry": await ConfirmOrganizerJobAsync(selection.Id, retry: true); break;
                        case "review": await ReviewOrganizerJobAsync(selection.Id); break;
                        case "budget": await ChangeOrganizerJobBudgetAsync(selection.Id); break;
                    }
                }
                else break;
            }
        }
        catch (Exception error) { if (!stopped) ShowNotice(error.Message, InfoBarSeverity.Warning); }
        finally { organizerDialog = null; queueManagerActive = false; }
    }

    private static int JobCount(JsonNode state, string status) => state["items"]?[status]?.GetValue<int>() ?? 0;

    private static NumberBox JobBudgetBox(int budget) => new()
    {
        Header = "任务总调用上限", Value = budget, Minimum = 0, Maximum = 1_000_000,
        ValidationMode = NumberBoxValidationMode.Disabled, SpinButtonPlacementMode = NumberBoxSpinButtonPlacementMode.Compact
    };

    private async Task<string?> CreateOrganizerJobAsync(string source, string folder)
    {
        var profiles = (await ModelConnection.ReadAsync(service!)).Where(item => item.VisionModel.Length > 0).ToArray();
        var endpoint = new TextBox { Header = "兼容 API 地址", Text = organizerEndpoint, MaxLength = 2048 };
        var model = new TextBox { Header = "视觉模型", Text = organizerModel, MaxLength = 120 };
        var connections = new ComboBox { Header = "素材识别连接", HorizontalAlignment = HorizontalAlignment.Stretch };
        connections.ItemsSource = new[] { "手动配置" }.Concat(profiles.Select(item => $"{item.Name} · {item.VisionModel}")).ToArray();
        connections.SelectedIndex = Array.FindIndex(profiles, item => item.DefaultVision) + 1;
        var budget = JobBudgetBox(organizerCallLimit);
        var share = new CheckBox { Content = "复用团队建议", IsChecked = organizerShare };
        var form = new StackPanel { Spacing = 10 };
        form.Children.Add(SettingsText((folder.Length == 0 ? source : Path.Combine(source, folder)) + "\n包含子文件夹中的图片和视频。"));
        if (profiles.Length > 0) form.Children.Add(connections);
        foreach (var field in new Control[] { endpoint, model, budget, share }) form.Children.Add(field);
        form.Children.Add(SettingsText("任务会保存范围、模型和调用上限。开始时确认预算。"));
        var dialog = OrganizerDialog("新建 AI 整理任务", form, "创建任务", "取消");
        void Validate()
        {
            var custom = connections.SelectedIndex <= 0;
            endpoint.Visibility = model.Visibility = custom ? Visibility.Visible : Visibility.Collapsed;
            dialog.IsPrimaryButtonEnabled = (!custom || !string.IsNullOrWhiteSpace(endpoint.Text) &&
                !string.IsNullOrWhiteSpace(model.Text)) && budget.Value is >= 0 and <= 1_000_000 && budget.Value % 1 == 0;
        }
        connections.SelectionChanged += (_, _) => Validate();
        endpoint.TextChanged += (_, _) => Validate();
        model.TextChanged += (_, _) => Validate();
        budget.ValueChanged += (_, _) => Validate();
        Validate();
        if (await dialog.ShowAsync() != ContentDialogResult.Primary || stopped) return null;
        var created = await service!.CallAsync("ai-job-create", new
        {
            source, folder, endpoint = endpoint.Text.Trim(), model = model.Text.Trim(),
            budget = (int)budget.Value, share = share.IsChecked == true,
            profile = connections.SelectedIndex > 0 ? profiles[connections.SelectedIndex - 1].Id : null
        });
        return created["id"]!.ToString();
    }

    private async Task ConfirmOrganizerJobAsync(string job, bool retry)
    {
        var state = await service!.CallAsync("ai-job-status", new { job });
        var left = state["budget"]!.GetValue<int>() - state["spent"]!.GetValue<int>();
        var secret = new PasswordBox { Header = "API 密钥（本次运行）", MaxLength = 4096 };
        if (state["has_saved_key"]?.GetValue<bool>() == true) secret.PlaceholderText = "留空使用已保存密钥";
        var panel = new StackPanel { Spacing = 10 };
        panel.Children.Add(SettingsText(left == 0 ? "本次仅复用已有建议。" :
            $"最多还可调用 {left:N0} 次。每次只发送一张最长边 320 像素的缓存封面。\n接口 {state["endpoint"]}"));
        if (left > 0) panel.Children.Add(secret);
        panel.Children.Add(SettingsText("任务会在后台运行。暂停或退出后可继续，结果需审核后才会写入标签。"));
        var dialog = OrganizerDialog("确认任务预算", panel, "继续整理", "取消");
        if (await dialog.ShowAsync() != ContentDialogResult.Primary || stopped) return;
        var key = secret.Password.Trim();
        secret.Password = "";
        queueRun = TrackOrganizerJobAsync(job, key, retry, state["budget"]!.GetValue<int>());
        OrganizeButton.IsEnabled = false;
    }

    private async Task TrackOrganizerJobAsync(string job, string key, bool retry, int approvedBudget)
    {
        try
        {
            StatusText.Text = "AI 整理任务正在后台运行…";
            var state = await service!.CallAsync("ai-job-run", new { job, api_key = key, retry, approved_budget = approvedBudget });
            if (!stopped) StatusText.Text = $"AI 整理已保存进度 · 待审核 {JobCount(state, "review"):N0} 项";
        }
        catch (Exception error) { if (!stopped) ShowNotice(error.Message, InfoBarSeverity.Warning); }
        finally
        {
            queueRun = null;
            if (!stopped) OrganizeButton.IsEnabled = CanOrganize();
        }
    }

    private async Task ChangeOrganizerJobBudgetAsync(string job)
    {
        var state = await service!.CallAsync("ai-job-status", new { job });
        var box = JobBudgetBox(state["budget"]!.GetValue<int>());
        var spent = state["spent"]!.GetValue<int>();
        var body = new StackPanel { Spacing = 10 };
        body.Children.Add(SettingsText($"已经计入 {spent:N0} 次。保存后从新的总额度扣减。"));
        body.Children.Add(box);
        var dialog = OrganizerDialog("调整任务预算", body, "保存上限", "取消");
        void Validate() => dialog.IsPrimaryButtonEnabled = box.Value >= spent && box.Value <= 1_000_000 && box.Value % 1 == 0;
        box.ValueChanged += (_, _) => Validate();
        Validate();
        if (await dialog.ShowAsync() == ContentDialogResult.Primary && !stopped)
            await service.CallAsync("ai-job-budget", new { job, budget = (int)box.Value });
    }

    private async Task ReviewOrganizerJobAsync(string job)
    {
        while (!stopped)
        {
            var page = await service!.CallAsync("ai-job-review", new { job });
            if (page["suggestions"]!.AsArray().Count == 0) return;
            var (choice, choices) = await ChooseOrganizerTagsAsync(page, "审核通过的建议将追加到原素材标签。", persistent: true);
            if (choice == ContentDialogResult.None || stopped) return;
            var result = await service.CallAsync("ai-job-apply", new { job, choices, discard = choice == ContentDialogResult.Secondary });
            if (result["applied"]!.GetValue<int>() > 0) await ReloadAsync();
            if (result["changed"]!.GetValue<int>() > 0)
                ShowNotice($"有 {result["changed"]} 项素材已移动或替换，已跳过。", InfoBarSeverity.Warning);
            if (result["errors"]!.AsArray().FirstOrDefault() is { } failure)
            {
                ShowNotice(failure.ToString(), InfoBarSeverity.Warning);
                return;
            }
        }
    }
}
