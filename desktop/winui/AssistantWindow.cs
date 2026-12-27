using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Input;
using Windows.ApplicationModel.DataTransfer;
using Windows.System;
using Windows.UI.Core;

namespace MaterialCenter.WinUI;

internal sealed class AssistantWindow : Window
{
    internal static readonly string[] ScopeModes = ["view", "selection", "library", "all"];
    internal static readonly string[] ScopeLabels = ["当前视图", "所选素材", "当前素材库", "全部素材库"];
    private readonly LibraryService service;
    private readonly Func<string, object> capture;
    private readonly Func<string, (string Description, bool Available)> describeScope;
    private readonly Func<JsonNode, Task> locate;
    private readonly Func<long, string, Task> browse;
    private readonly Func<string?, Task> openJobs;
    private readonly Func<Task> updated;
    private readonly Grid root = new();
    private readonly StackPanel messages = new() { Spacing = 14, Padding = new Thickness(2, 6, 12, 12) };
    private readonly ScrollViewer scroll;
    private readonly TextBox endpoint = new() { Header = "接口地址", PlaceholderText = "https://…/v1", MaxLength = 2048 };
    private readonly TextBox model = new() { Header = "支持工具调用的模型", MaxLength = 120 };
    private readonly PasswordBox key = new() { Header = "API 密钥（本次打开）", MaxLength = 4096 };
    private readonly ComboBox connection = new() { Header = "助手模型连接", DisplayMemberPath = "Label", HorizontalAlignment = HorizontalAlignment.Stretch };
    private readonly ComboBox visionConnection = new() { Header = "识别任务连接", DisplayMemberPath = "Label", HorizontalAlignment = HorizontalAlignment.Stretch };
    private readonly ComboBox scope = new() { ItemsSource = ScopeLabels, SelectedIndex = 0 };
    private readonly Button dropSearchReference = new() { Content = "取消引用", Visibility = Visibility.Collapsed };
    private readonly TextBlock scopePreview = Paragraph("");
    private readonly Expander options = new() { Header = "模型设置", HorizontalAlignment = HorizontalAlignment.Stretch };
    private readonly TextBox composer = new() { PlaceholderText = "例如：找出澄碧湖的航拍，帮我准备一批候选标签", AcceptsReturn = true,
        TextWrapping = TextWrapping.Wrap, MinHeight = 64, MaxHeight = 118, MaxLength = 4000, IsEnabled = false };
    private readonly TextBlock status = Paragraph("");
    private readonly Button send = new() { Content = "发送", IsEnabled = false };
    private readonly Button stop = new() { Content = "停止", IsEnabled = false };
    private readonly Button local = new() { Content = "本机查找", IsEnabled = false };
    private readonly Button duplicates = new() { Content = "本机查重", IsEnabled = false };
    private readonly Button captions = new() { Content = "查台词", IsEnabled = false };
    private readonly DropDownButton localEdits = new() { Content = "本机整理", IsEnabled = false };
    private readonly Button templates = new() { Content = "任务模板", IsEnabled = false };
    private readonly Button newChat = new() { Content = "新建对话", IsEnabled = false };
    private readonly Button rename = new() { Content = "重命名", IsEnabled = false };
    private readonly Button findChat = new() { Content = "搜索对话", IsEnabled = false };
    private readonly Button latest = new() { Content = "回到最新", Visibility = Visibility.Collapsed };
    private readonly ComboBox chats = new() { MinWidth = 150, MaxWidth = 255 };
    private readonly DispatcherTimer timer = new() { Interval = TimeSpan.FromMilliseconds(220) };
    private readonly DispatcherTimer draftTimer = new() { Interval = TimeSpan.FromMilliseconds(450) };
    private readonly SemaphoreSlim draftWriter = new(1);
    private readonly SortedDictionary<long, JsonObject> turns = new();
    private bool sending, reading, reviewBusy, closed, remoteActive, pollingProgress, changingChat, restoring, composing, older;
    private bool newer, historySearchOpen;
    private long? focusedTurn;
    private string stateIdentity = "";
    private string conversation = "";
    private string? pendingText;
    private JsonNode? runningTask;
    private readonly StackPanel runningCard = new() { Spacing = 6, Margin = new Thickness(12, 5, 12, 5) };
    private readonly TextBlock runningReply = Paragraph("");
    private string currentActivity = "";
    private string? requestId;
    private ContentDialog? assetBrowser;
    private ContentDialog? localEditDialog;
    private string savedProfile = "default";
    private string savedVision = "";
    private sealed record Chat(string Id, string Title);
    private sealed record ConnectionChoice(string Id, string Label, bool HasKey = false, string? Endpoint = null);
    private bool Busy => sending || reviewBusy || remoteActive || changingChat;
    private bool templatesOpen;
    private (object Context, string Description)? searchReference;
    private string CurrentScope => searchReference != null ? "view" : ScopeModes[Math.Max(0, scope.SelectedIndex)];
    private (string Description, bool Available) CurrentScopeDescription => searchReference is { } search
        ? ($"已引用 {search.Description}", true) : describeScope(CurrentScope);

    internal void ReferenceSearch(object context, string description)
    {
        searchReference = (context, description);
        UpdateButtons();
        if (composer.IsEnabled) composer.Focus(FocusState.Keyboard);
    }

    internal AssistantWindow(LibraryService service, ElementTheme theme, string defaultEndpoint, string defaultModel,
        Func<string, object> capture, Func<string, (string Description, bool Available)> describeScope,
        Func<JsonNode, Task> locate, Func<long, string, Task> browse,
        Func<string?, Task> openJobs, Func<Task> updated)
    {
        this.service = service;
        this.capture = capture;
        this.describeScope = describeScope;
        this.locate = locate;
        this.browse = browse;
        this.openJobs = openJobs;
        this.updated = updated;
        Title = "素材中心 · AI 助手";
        SystemBackdrop = new MicaBackdrop();
        root.RequestedTheme = theme;
        root.Padding = new Thickness(18, 12, 18, 14);
        root.RowSpacing = 9;
        foreach (var height in new[] { GridLength.Auto, GridLength.Auto, new GridLength(1, GridUnitType.Star), GridLength.Auto })
            root.RowDefinitions.Add(new RowDefinition { Height = height });

        endpoint.Text = defaultEndpoint;
        model.Text = defaultModel;
        var settings = new StackPanel { Spacing = 6 };
        settings.Children.Add(connection);
        var manageModels = new Button { Content = "管理模型连接" };
        manageModels.Click += async (_, _) =>
        {
            await ModelConnectionsWindow.OpenAsync(service, theme);
            if (!closed) await ReloadProfilesAsync();
        };
        settings.Children.Add(manageModels);
        settings.Children.Add(endpoint); settings.Children.Add(model); settings.Children.Add(key);
        settings.Children.Add(visionConnection);
        settings.Children.Add(Paragraph("模型可收到任务文字和少量命中的文件名、目录名及标签。搜索只读本机索引，待确认方案由你决定是否应用。"));
        options.Content = settings;
        var top = new Grid { ColumnSpacing = 8 };
        top.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        top.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        top.Children.Add(options);
        var jobs = new Button { Content = "整理任务", VerticalAlignment = VerticalAlignment.Top };
        jobs.Click += async (_, _) => await openJobs(null);
        Grid.SetColumn(jobs, 1); top.Children.Add(jobs);
        Grid.SetRow(top, 1); root.Children.Add(top);

        var switcher = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8 };
        chats.DisplayMemberPath = nameof(Chat.Title);
        AutomationProperties.SetName(chats, "对话历史");
        switcher.Children.Add(chats); switcher.Children.Add(newChat); switcher.Children.Add(rename); switcher.Children.Add(findChat);
        switcher.Children.Add(latest);
        root.Children.Add(switcher);
        chats.SelectionChanged += async (_, _) =>
        {
            if (!restoring && chats.SelectedItem is Chat item && item.Id != conversation)
                await ChangeChatAsync("select", item.Id);
        };
        newChat.Click += async (_, _) => await ChangeChatAsync("create");
        rename.Click += async (_, _) => await RenameChatAsync();
        findChat.Click += async (_, _) => await SearchHistoryAsync();
        latest.Click += async (_, _) => await RefreshAsync(resetFeed: true);
        ToolTipService.SetToolTip(findChat, "搜索对话（Ctrl+F）");
        var findShortcut = new KeyboardAccelerator { Key = VirtualKey.F, Modifiers = VirtualKeyModifiers.Control };
        findShortcut.Invoked += async (_, args) =>
        {
            args.Handled = true;
            await SearchHistoryAsync();
        };
        root.KeyboardAccelerators.Add(findShortcut);

        scroll = new ScrollViewer { Content = messages, VerticalScrollBarVisibility = ScrollBarVisibility.Auto };
        Grid.SetRow(scroll, 2); root.Children.Add(scroll);
        var input = new StackPanel { Spacing = 7 };
        var context = new Grid { ColumnSpacing = 8 };
        context.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        context.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        context.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        AutomationProperties.SetName(scope, "素材范围");
        scopePreview.VerticalAlignment = VerticalAlignment.Center;
        scopePreview.TextTrimming = TextTrimming.CharacterEllipsis;
        scopePreview.TextWrapping = TextWrapping.NoWrap;
        context.Children.Add(scope);
        context.Children.Add(dropSearchReference);
        dropSearchReference.Click += (_, _) =>
        {
            searchReference = null;
            UpdateButtons();
            composer.Focus(FocusState.Keyboard);
        };
        Grid.SetColumn(scopePreview, 1);
        context.Children.Add(scopePreview);
        var scopeActions = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 6 };
        scopeActions.Children.Add(captions);
        scopeActions.Children.Add(localEdits);
        Grid.SetColumn(scopeActions, 2);
        context.Children.Add(scopeActions);
        var editChoices = new MenuFlyout();
        foreach (var (command, label) in EditCommands)
        {
            var choice = new MenuFlyoutItem { Text = label };
            choice.Click += async (_, _) => await PrepareLocalEditAsync(command, label);
            editChoices.Items.Add(choice);
        }
        localEdits.Flyout = editChoices;
        ToolTipService.SetToolTip(localEdits, "为当前指定范围生成待审核的标签、评分或收藏方案");
        ToolTipService.SetToolTip(captions, "用输入框中的词句查找已有字幕");
        captions.Click += async (_, _) =>
        {
            if (!composer.Text.TrimStart().StartsWith("/台词 ", StringComparison.Ordinal))
                composer.Text = "/台词 " + composer.Text.Trim();
            await SendAsync(localOnly: true);
        };
        input.Children.Add(context);
        input.Children.Add(composer);
        var actions = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8 };
        actions.Children.Add(send); actions.Children.Add(stop);
        local.Click += async (_, _) => await SendAsync(localOnly: true);
        actions.Children.Add(local);
        duplicates.Click += async (_, _) => await SendAsync(localOnly: true, retryText: "/查重");
        actions.Children.Add(duplicates);
        templates.Click += async (_, _) => await OpenTemplatesAsync(composer.Text, CurrentScope, localOnly: false);
        actions.Children.Add(templates);
        input.Children.Add(actions); input.Children.Add(status);
        Grid.SetRow(input, 3); root.Children.Add(input);
        Content = root;
        send.Click += async (_, _) => await SendAsync(localOnly: false);
        connection.SelectionChanged += (_, _) =>
        {
            var choice = connection.SelectedItem as ConnectionChoice;
            var custom = choice?.Endpoint is null;
            endpoint.Visibility = model.Visibility = custom ? Visibility.Visible : Visibility.Collapsed;
            key.Header = custom ? "API 密钥（本次打开）" : "临时密钥（可选）";
            key.PlaceholderText = choice?.HasKey == true ? "使用已保存密钥，或在这里临时覆盖" : "";
            key.Password = "";
        };
        stop.Click += async (_, _) =>
        {
            try
            {
                await service.CallAsync("assistant-cancel", new { request_id = requestId, turn_id = runningTask?["id"]?.GetValue<long>() });
                status.Text = "正在停止…";
            }
            catch (Exception error) { status.Text = error.Message; }
        };
        ToolTipService.SetToolTip(send, "Enter 发送，Shift+Enter 换行");
        composer.TextCompositionStarted += (_, _) => composing = true;
        composer.TextCompositionEnded += (_, _) => composing = false;
        composer.PreviewKeyDown += async (_, args) =>
        {
            if (args.Key != VirtualKey.Enter || composing ||
                (InputKeyboardSource.GetKeyStateForCurrentThread(VirtualKey.Shift) & CoreVirtualKeyStates.Down) != 0) return;
            args.Handled = true;
            await SendAsync(localOnly: false);
        };
        composer.TextChanged += (_, _) =>
        {
            UpdateButtons();
            ScheduleDraft();
        };
        scope.SelectionChanged += (_, _) =>
        {
            UpdateButtons();
            ScheduleDraft();
        };
        draftTimer.Tick += async (_, _) => await FlushDraftAsync();
        timer.Tick += async (_, _) =>
        {
            UpdateButtons();
            if ((sending || remoteActive) && !reviewBusy) await ReadProgressAsync();
        };
        timer.Start();
        Closed += (_, _) =>
        {
            closed = true;
            timer.Stop();
            draftTimer.Stop();
            if (pendingText is null || composer.Text.Length > 0) _ = FlushDraftAsync();
            key.Password = "";
        };
        WindowSizing.Resize(this, new Windows.Graphics.SizeInt32(660, 810));
    }

    internal async Task LoadAsync()
    {
        await RefreshAsync(restoreSettings: true);
        if (!closed) await ReloadProfilesAsync();
    }

    private async Task ReloadProfilesAsync()
    {
        try
        {
            var profiles = await ModelConnection.ReadAsync(service);
            if (closed) return;
            var preferred = (connection.SelectedItem as ConnectionChoice)?.Id ?? savedProfile;
            var preferredVision = (visionConnection.SelectedItem as ConnectionChoice)?.Id ?? savedVision;
            var chatDefault = profiles.FirstOrDefault(item => item.DefaultChat);
            var visionDefault = profiles.FirstOrDefault(item => item.DefaultVision);
            static string ChatLabel(ModelConnection item) => $"{item.Name} · {item.ChatModel} · {ModelConnection.ModeLabel(item.ReplyMode)}";
            var choices = new[] {
                new ConnectionChoice("default", chatDefault is null ? "跟随默认（使用手动配置）" :
                    $"跟随默认 · {ChatLabel(chatDefault)}", chatDefault?.HasKey == true, chatDefault?.Endpoint),
                new ConnectionChoice("", "手动配置")
            }.Concat(profiles.Where(item => item.ChatModel.Length > 0)
                .Select(item => new ConnectionChoice(item.Id, ChatLabel(item), item.HasKey, item.Endpoint))).ToArray();
            var visionChoices = new[] { new ConnectionChoice("", visionDefault is null ? "跟随默认" :
                $"跟随默认 · {visionDefault.Name} · {visionDefault.VisionModel}") }.Concat(
                profiles.Where(item => item.VisionModel.Length > 0)
                    .Select(item => new ConnectionChoice(item.Id, $"{item.Name} · {item.VisionModel}"))).ToArray();
            connection.ItemsSource = choices;
            connection.SelectedItem = choices.FirstOrDefault(item => item.Id == preferred) ?? choices[0];
            visionConnection.ItemsSource = visionChoices;
            visionConnection.SelectedItem = visionChoices.FirstOrDefault(item => item.Id == preferredVision) ?? visionChoices[0];
        }
        catch (Exception error) { if (!closed) status.Text = error.Message; }
    }

    private async Task RefreshAsync(bool restoreSettings = false, long? before = null, long? after = null,
        long? anchor = null, string? requestedConversation = null, bool resetFeed = false)
    {
        if (closed || reading) return;
        reading = true;
        try
        {
            var state = await service.CallAsync("assistant-state", new { before, after, anchor, conversation = requestedConversation });
            if (closed) return;
            remoteActive = state["running"]?.GetValue<bool>() == true;
            if (restoreSettings && state["settings"] is JsonObject settings)
            {
                var legacyProfile = settings["profile"]?.ToString();
                if ((settings["manual_endpoint"] ?? (string.IsNullOrEmpty(legacyProfile) ? settings["endpoint"] : null)) is { } savedEndpoint)
                    endpoint.Text = savedEndpoint.ToString();
                if ((settings["manual_model"] ?? (string.IsNullOrEmpty(legacyProfile) ? settings["model"] : null)) is { } savedModel)
                    model.Text = savedModel.ToString();
                savedProfile = settings["chat_choice"]?.ToString() ?? (string.IsNullOrEmpty(legacyProfile) ? "default" : legacyProfile);
                savedVision = settings["vision_choice"]?.ToString() ?? "";
                if (settings["scope"] is { } saved && Array.IndexOf(ScopeModes, saved.ToString()) is var index && index >= 0)
                    scope.SelectedIndex = index;
            }
            var current = state["conversation"]!;
            var identifier = current["id"]!.ToString();
            var switched = identifier != conversation;
            var replacing = switched || resetFeed || anchor.HasValue;
            var previousLast = turns.Count == 0 ? 0 : turns.Keys.Last();
            restoring = true;
            try
            {
                if (switched)
                {
                    conversation = identifier;
                    if (current["draft_scope"]?.ToString() is { } source && Array.IndexOf(ScopeModes, source) is var index && index >= 0)
                        scope.SelectedIndex = index;
                    composer.Text = current["draft"]!.ToString();
                    composer.SelectionStart = composer.Text.Length;
                }
                var list = state["conversations"]!.AsArray().OfType<JsonObject>()
                    .Select(item => new Chat(item["id"]!.ToString(), item["title"]!.ToString())).ToArray();
                chats.ItemsSource = list;
                chats.SelectedItem = list.Single(item => item.Id == conversation);
            }
            finally { restoring = false; }
            if (replacing)
            {
                turns.Clear();
                focusedTurn = anchor;
            }
            SetActivity(state["active"]);
            if (replacing || before.HasValue || (!after.HasValue && turns.Count <= 32))
                older = state["older"]!.GetValue<bool>();
            if (replacing || after.HasValue) newer = state["newer"]?.GetValue<bool>() == true;
            foreach (var turn in state["turns"]!.AsArray().OfType<JsonObject>())
                turns[turn["id"]!.GetValue<long>()] = turn;
            var identity = conversation + older + newer + focusedTurn + string.Concat(turns.Values.Select(turn => turn.ToJsonString()));
            if (identity == stateIdentity)
            {
                if (anchor is { } exact) ScrollToTurn(exact);
                return;
            }
            stateIdentity = identity;
            var extent = scroll.ExtentHeight;
            var offset = scroll.VerticalOffset;
            Render();
            if (anchor is { } target)
                ScrollToTurn(target);
            else if (before is not null)
                DispatcherQueue.TryEnqueue(() => scroll.ChangeView(null, offset + scroll.ExtentHeight - extent, null, true));
            else if (after is not null)
                DispatcherQueue.TryEnqueue(() => scroll.ChangeView(null, offset, null, true));
            else if (replacing || (turns.Count > 0 && turns.Keys.Last() != previousLast))
                ScrollToEnd();
        }
        catch (Exception error) { if (!closed) status.Text = error.Message; }
        finally { reading = false; UpdateButtons(); }
    }

    private void ScheduleDraft()
    {
        if (restoring || closed) return;
        draftTimer.Stop();
        draftTimer.Start();
    }

    private async Task FlushDraftAsync()
    {
        draftTimer.Stop();
        if (conversation.Length == 0) return;
        await WriteDraftAsync(conversation, composer.Text, CurrentScope);
    }

    private async Task WriteDraftAsync(string id, string draft, string scopeMode)
    {
        await draftWriter.WaitAsync();
        try { await service.CallAsync("assistant-conversation", new { action = "draft", conversation = id, text = draft, scope_mode = scopeMode }); }
        catch (Exception error) { if (!closed) status.Text = error.Message; }
        finally { draftWriter.Release(); }
    }

    private async Task OpenTemplatesAsync(string text, string scopeMode, bool localOnly)
    {
        if (closed || Busy || templatesOpen || root.XamlRoot is null) return;
        templatesOpen = true;
        try
        {
            var seed = string.IsNullOrWhiteSpace(text) ? null :
                new AssistantTemplatesDialog.Template("", "", text.Trim(), scopeMode,
                    localOnly || IsLocalCommand(text.Trim()));
            var dialog = new AssistantTemplatesDialog(service, root.XamlRoot, CurrentScope, !string.IsNullOrWhiteSpace(composer.Text));
            var chosen = await dialog.ShowAsync(seed);
            if (closed || chosen is null) return;
            scope.SelectedIndex = Math.Max(0, Array.IndexOf(ScopeModes, chosen.Scope));
            composer.Text = chosen.Input;
            composer.SelectionStart = composer.Text.Length;
            composer.Focus(FocusState.Programmatic);
            await FlushDraftAsync();
        }
        catch (Exception error) { if (!closed) status.Text = error.Message; }
        finally { templatesOpen = false; }
    }

    private async Task ChangeChatAsync(string action, string? id = null, string? title = null, long? anchor = null,
        bool resetFeed = false)
    {
        if (closed || Busy || reading || conversation.Length == 0) return;
        changingChat = true;
        UpdateButtons();
        try
        {
            await FlushDraftAsync();
            await service.CallAsync("assistant-conversation", new { action, conversation = id, text = title ?? "" });
            status.Text = "";
            await RefreshAsync(anchor: anchor, requestedConversation: action == "select" ? id : null, resetFeed: resetFeed);
            if (action == "create") composer.Focus(FocusState.Programmatic);
        }
        catch (Exception error) { if (!closed) status.Text = error.Message; }
        finally { changingChat = false; UpdateButtons(); }
    }

    private async Task SearchHistoryAsync()
    {
        if (closed || Busy || reading || conversation.Length == 0 || historySearchOpen || root.XamlRoot is null) return;
        historySearchOpen = true;
        AssistantHistoryHit? hit = null;
        try { hit = await AssistantHistoryDialog.OpenAsync(service, root.XamlRoot, conversation); }
        catch (Exception error) { if (!closed) status.Text = error.Message; }
        finally { historySearchOpen = false; }
        if (hit is not null && !closed)
            await ChangeChatAsync("select", hit.Conversation, anchor: hit.Turn, resetFeed: true);
    }

    private async Task RenameChatAsync()
    {
        if (Busy || chats.SelectedItem is not Chat item || root.XamlRoot == null) return;
        var title = new TextBox { Text = item.Title, MaxLength = 80, Header = "对话名称" };
        title.SelectAll();
        var dialog = new ContentDialog { Title = "重命名对话", Content = title, PrimaryButtonText = "保存",
            CloseButtonText = "取消", DefaultButton = ContentDialogButton.Primary, XamlRoot = root.XamlRoot };
        title.TextChanged += (_, _) => dialog.IsPrimaryButtonEnabled = !string.IsNullOrWhiteSpace(title.Text);
        if (await dialog.ShowAsync() == ContentDialogResult.Primary) await ChangeChatAsync("rename", item.Id, title.Text);
    }

    private static readonly (string Command, string Label)[] EditCommands =
    [
        ("/加标签", "追加标签…"), ("/移除标签", "移除标签…"), ("/评分", "统一评分…"),
        ("/收藏", "添加到个人收藏"), ("/取消收藏", "从个人收藏移除")
    ];

    private async Task PrepareLocalEditAsync(string command, string label)
    {
        var description = CurrentScopeDescription;
        if (closed || Busy || reading || !description.Available || localEditDialog != null || root.XamlRoot == null) return;
        var captured = (Payload: searchReference?.Context ?? capture(CurrentScope), Mode: CurrentScope);
        if (command is "/收藏" or "/取消收藏")
        {
            await SendAsync(localOnly: true, retryText: command, captured: captured);
            return;
        }
        string argument = "";
        var content = new StackPanel { Spacing = 10 };
        content.Children.Add(Paragraph(description.Description));
        var dialog = new ContentDialog
        {
            XamlRoot = root.XamlRoot, Title = label.TrimEnd('…'), Content = content,
            PrimaryButtonText = "生成方案", CloseButtonText = "取消", IsPrimaryButtonEnabled = false,
            DefaultButton = ContentDialogButton.Primary
        };
        if (command == "/评分")
        {
            var rating = new ComboBox { Header = "评分", HorizontalAlignment = HorizontalAlignment.Stretch };
            rating.ItemsSource = new[] { "清除评分", "1 星", "2 星", "3 星", "4 星", "5 星" };
            rating.SelectionChanged += (_, _) =>
            {
                dialog.IsPrimaryButtonEnabled = rating.SelectedIndex >= 0;
                argument = rating.SelectedIndex.ToString(System.Globalization.CultureInfo.InvariantCulture);
            };
            content.Children.Add(rating);
        }
        else
        {
            var tags = new TextBox { Header = "标签", PlaceholderText = "多个标签用逗号分隔", MaxLength = 680 };
            tags.TextChanged += (_, _) =>
            {
                argument = tags.Text.Trim();
                dialog.IsPrimaryButtonEnabled = argument.Length > 0;
            };
            content.Children.Add(tags);
        }
        localEditDialog = dialog;
        ContentDialogResult result;
        try { result = await dialog.ShowAsync(); }
        catch (Exception error) { if (!closed) status.Text = error.Message; return; }
        finally { localEditDialog = null; }
        if (result == ContentDialogResult.Primary)
            await SendAsync(localOnly: true, retryText: $"{command} {argument}", captured: captured);
    }

    private static bool IsLocalEdit(string text)
    {
        var command = text.Split((char[]?)null, 2, StringSplitOptions.RemoveEmptyEntries).FirstOrDefault();
        return EditCommands.Any(edit => edit.Command == command);
    }

    private async Task SendAsync(bool localOnly, string? retryText = null, (object Payload, string Mode)? captured = null)
    {
        var text = (retryText ?? composer.Text).Trim();
        if (closed || Busy || reading || conversation.Length == 0 || text.Length == 0) return;
        if (focusedTurn.HasValue)
        {
            await RefreshAsync(resetFeed: true);
            if (closed || Busy) return;
        }
        localOnly |= IsLocalCommand(text);
        var choice = connection.SelectedItem as ConnectionChoice;
        var profile = choice?.Id;
        var visionProfile = (visionConnection.SelectedItem as ConnectionChoice)?.Id;
        if (!localOnly && choice?.Endpoint is null &&
            (string.IsNullOrWhiteSpace(endpoint.Text) || string.IsNullOrWhiteSpace(model.Text)))
        {
            options.IsExpanded = true;
            endpoint.Focus(FocusState.Programmatic);
            status.Text = "填写接口地址和支持工具调用的模型后即可发送。";
            return;
        }
        var currentScope = captured?.Mode ?? CurrentScope;
        var scopeState = CurrentScopeDescription;
        if (captured == null && !scopeState.Available)
        {
            status.Text = scopeState.Description;
            return;
        }
        var requestContext = captured?.Payload ?? searchReference?.Context ?? capture(currentScope);
        var requestEndpoint = endpoint.Text.Trim();
        var requestModel = model.Text.Trim();
        var requestKey = key.Password.Trim();
        sending = true;
        remoteActive = true;
        requestId = Guid.NewGuid().ToString("N");
        pendingText = text;
        if (retryText is null)
        {
            draftTimer.Stop();
            restoring = true;
            try { composer.Text = ""; }
            finally { restoring = false; }
        }
        Render();
        ScrollToEnd();
        UpdateButtons();
        status.Text = IsLocalEdit(text) ? "正在生成整理方案…" :
            text == "/查重" ? "正在查重…" : localOnly ? "正在查找本机索引…" : "正在处理…";
        try
        {
            if (retryText is null) await WriteDraftAsync(conversation, text, currentScope);
            var result = await service.CallAsync("assistant-run", new
            {
                text, endpoint = requestEndpoint, model = requestModel, api_key = requestKey,
                local_only = localOnly, context = requestContext, request_id = requestId, conversation,
                consume_draft = retryText is null, profile, vision_profile = visionProfile,
                credential_endpoint = profile == "default" ? choice?.Endpoint ?? "" : choice?.Endpoint
            });
            if (closed) return;
            status.Text = result["status"]?.ToString() == "failed" ? "任务失败 · 可在消息中重试" : $"本轮调用 {result["calls"]} 次";
        }
        catch (Exception error)
        {
            if (!closed)
            {
                if (retryText is null && composer.Text.Length == 0) composer.Text = text;
                status.Text = error.Message;
            }
        }
        finally
        {
            sending = false;
            requestId = null;
            pendingText = null;
            if (!closed) SetActivity(null);
            if (!closed) Render();
            await RefreshAsync();
            UpdateButtons();
        }
    }

    private void UpdateButtons()
    {
        if (closed) return;
        var available = !Busy && conversation.Length != 0;
        composer.IsEnabled = conversation.Length != 0 && !changingChat;
        var context = CurrentScopeDescription;
        scope.Visibility = searchReference == null ? Visibility.Visible : Visibility.Collapsed;
        dropSearchReference.Visibility = searchReference == null ? Visibility.Collapsed : Visibility.Visible;
        dropSearchReference.IsEnabled = available;
        if (scopePreview.Text != context.Description)
        {
            scopePreview.Text = context.Description;
            ToolTipService.SetToolTip(scopePreview, context.Description);
        }
        send.IsEnabled = local.IsEnabled = available && context.Available && !string.IsNullOrWhiteSpace(composer.Text);
        duplicates.IsEnabled = available && context.Available;
        localEdits.IsEnabled = available && context.Available;
        captions.IsEnabled = send.IsEnabled && composer.Text.Trim().Length <= 160;
        templates.IsEnabled = available;
        chats.IsEnabled = newChat.IsEnabled = rename.IsEnabled = available;
        findChat.IsEnabled = available;
        scope.IsEnabled = available;
        stop.IsEnabled = sending || remoteActive;
    }

    private async Task ReadProgressAsync()
    {
        if (pollingProgress || closed) return;
        pollingProgress = true;
        try
        {
            var progress = await service.CallAsync("assistant-progress");
            if (closed || (!sending && !remoteActive)) return;
            if (progress["id"] is not null)
                SetActivity(progress);
            else if (!sending)
                await RefreshAsync();
        }
        catch (Exception) { }
        finally { pollingProgress = false; }
    }

    private void ScrollToEnd() =>
        DispatcherQueue.TryEnqueue(() => scroll.ChangeView(null, scroll.ScrollableHeight, null, true));

    private void ScrollToTurn(long id) => DispatcherQueue.TryEnqueue(Microsoft.UI.Dispatching.DispatcherQueuePriority.Low, () =>
    {
        var entry = messages.Children.OfType<FrameworkElement>().FirstOrDefault(item => item.Tag is long key && key == id);
        entry?.StartBringIntoView(new BringIntoViewOptions { AnimationDesired = false, VerticalAlignmentRatio = 0.12 });
    });

    private void Render()
    {
        latest.Visibility = focusedTurn.HasValue ? Visibility.Visible : Visibility.Collapsed;
        messages.Children.Clear();
        if (older && turns.Count > 0)
        {
            var more = new Button { Content = "加载更早消息", HorizontalAlignment = HorizontalAlignment.Center };
            more.Click += async (_, _) => await RefreshAsync(before: turns.Keys.First());
            messages.Children.Add(more);
        }
        if (turns.Count == 0 && pendingText is null && runningTask is null)
        {
            messages.Children.Add(Paragraph("可以交给助手查找素材、核对范围，或生成批量整理方案。已有本机索引可直接使用「本机查找」。"));
            return;
        }
        foreach (var turn in turns.Values)
        {
            var turnId = turn["id"]!.GetValue<long>();
            var focused = focusedTurn == turnId;
            var entry = new StackPanel { Spacing = 7 };
            var question = turn["user"]?.ToString() ?? "";
            var answer = turn["reply"]?.ToString() ?? "";
            var prompt = Paragraph(question);
            prompt.FontWeight = Microsoft.UI.Text.FontWeights.SemiBold;
            entry.Children.Add(prompt);
            if (turn["scope_summary"]?.ToString() is { Length: > 0 } source)
                entry.Children.Add(Paragraph(source));
            entry.Children.Add(Paragraph(answer));
            var messageActions = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 6 };
            var copy = new Button { Content = "复制回复" };
            copy.Click += (_, _) =>
            {
                var clipboard = new DataPackage();
                clipboard.SetText(answer);
                Clipboard.SetContent(clipboard);
                status.Text = "已复制回复";
            };
            var edit = new Button { Content = "编辑重发" };
            edit.Click += (_, _) =>
            {
                composer.Text = question;
                composer.SelectionStart = composer.Text.Length;
                composer.Focus(FocusState.Programmatic);
            };
            messageActions.Children.Add(copy); messageActions.Children.Add(edit);
            var reusable = new Button { Content = "存为模板" };
            reusable.Click += async (_, _) => await OpenTemplatesAsync(question,
                turn["scope_mode"]?.ToString() ?? CurrentScope, turn["local_only"]?.GetValue<bool>() == true);
            messageActions.Children.Add(reusable);
            if (turn["status"]?.ToString() is "failed" or "stopped" or "interrupted")
            {
                var retry = new Button { Content = "重试" };
                ToolTipService.SetToolTip(retry, "按当前素材范围和模型设置重试");
                retry.Click += async (_, _) => await SendAsync(turn["local_only"]?.GetValue<bool>() == true, question);
                messageActions.Children.Add(retry);
            }
            entry.Children.Add(messageActions);
            if (Steps(turn["steps"]) is { } activity) entry.Children.Add(activity);
            if (turn["calls"]?.GetValue<int>() is int calls && calls > 0)
            {
                var meter = Paragraph(UsageLabel(turn["usage"], calls));
                meter.FontSize = 12;
                meter.Opacity = 0.7;
                entry.Children.Add(meter);
            }
            AddResults(entry, turn);
            foreach (var plan in turn["plans"]!.AsArray().OfType<JsonObject>()) entry.Children.Add(Plan(plan));
            messages.Children.Add(new Border
            {
                Child = entry, Tag = turnId, Padding = new Thickness(12), CornerRadius = new CornerRadius(8),
                BorderThickness = focused ? new Thickness(2) : new Thickness(0),
                BorderBrush = focused && Application.Current.Resources.TryGetValue("AccentFillColorDefaultBrush", out var accent) ? accent as Brush : null,
                Background = Application.Current.Resources.TryGetValue("CardBackgroundFillColorDefaultBrush", out var brush) ? brush as Brush : null
            });
        }
        if (focusedTurn.HasValue && newer && turns.Count > 0)
        {
            var nextPage = new Button { Content = "加载更新消息", HorizontalAlignment = HorizontalAlignment.Center };
            nextPage.Click += async (_, _) => await RefreshAsync(after: turns.Keys.Last());
            messages.Children.Add(nextPage);
        }
        if (runningTask is not null)
            messages.Children.Add(runningCard);
        else if (pendingText is not null)
            messages.Children.Add(Paragraph(pendingText));
    }

    private void SetActivity(JsonNode? activity)
    {
        if (activity?["conversation"]?.ToString() != conversation) activity = null;
        runningTask = activity;
        var text = activity?["partial_reply"]?.ToString() ?? "";
        var structure = activity?.DeepClone() as JsonObject;
        structure?.Remove("partial_reply");
        var identity = structure?.ToJsonString() ?? "";
        var changedText = runningReply.Text != text;
        var wasVisible = messages.Children.Contains(runningCard);
        var atEnd = scroll.ScrollableHeight - scroll.VerticalOffset < 48;
        if (changedText)
        {
            runningReply.Text = text;
            runningReply.Visibility = text.Length == 0 ? Visibility.Collapsed : Visibility.Visible;
        }
        if (identity == currentActivity)
        {
            if (changedText && atEnd) ScrollToEnd();
            return;
        }
        currentActivity = identity;
        var expanded = runningCard.Children.OfType<Expander>().FirstOrDefault()?.IsExpanded ?? true;
        runningCard.Children.Clear();
        if (activity is null)
        {
            messages.Children.Remove(runningCard);
            return;
        }
        var title = Paragraph(activity["user"]?.ToString() ?? "");
        title.FontWeight = Microsoft.UI.Text.FontWeights.SemiBold;
        runningCard.Children.Add(title);
        if (activity["scope_summary"]?.ToString() is { Length: > 0 } context)
            runningCard.Children.Add(Paragraph(context));
        var stage = $"{activity["stage"]} · 已调用 {activity["calls"]} 次";
        runningCard.Children.Add(Paragraph(stage));
        if (Steps(activity["steps"], expanded) is { } progressSteps) runningCard.Children.Add(progressSteps);
        AddResults(runningCard, activity);
        runningReply.Visibility = text.Length == 0 ? Visibility.Collapsed : Visibility.Visible;
        runningCard.Children.Add(runningReply);
        if (!wasVisible) Render();
        if (atEnd) ScrollToEnd();
    }

    private static Expander? Steps(JsonNode? entries, bool expanded = false)
    {
        if (entries is not JsonArray { Count: > 0 } steps) return null;
        var list = new StackPanel { Spacing = 4 };
        foreach (var step in steps.OfType<JsonObject>())
            list.Children.Add(Paragraph($"{step["title"]} · {step["detail"]}"));
        return new Expander { Header = "执行步骤", Content = list, IsExpanded = expanded,
            HorizontalAlignment = HorizontalAlignment.Stretch };
    }

    private void AddResults(StackPanel entry, JsonNode turn)
    {
        if (turn["results"] is not JsonArray results) return;
        var id = turn["id"]!.GetValue<long>();
        foreach (var result in results.OfType<JsonObject>())
        {
            var name = result["scope"]!.ToString();
            var clips = result["clips"]?.GetValue<int>();
            var label = clips is not null ? $"查看 {clips} 个台词片段" :
                result["groups"] is { } groups ? $"查看 {groups} 组重复素材" : $"查看 {result["count"]} 项匹配素材";
            var matches = new Button { Content = label, IsEnabled = result["count"]?.GetValue<int>() > 0 };
            ToolTipService.SetToolTip(matches, clips is null ? "在素材网格中打开" : "查看字幕和播放时间");
            matches.Click += async (_, _) =>
            {
                try
                {
                    if (clips is not null)
                        await ReadPageAsync("台词片段", offset => service.CallAsync("assistant-clips", new { turn = id, scope = name, offset }),
                            clips: true);
                    else
                        await browse(id, name);
                }
                catch (Exception error) { if (!closed) status.Text = error.Message; }
            };
            entry.Children.Add(matches);
        }
    }

    internal static bool IsLocalCommand(string text) => IsLocalEdit(text) || text is "/查重" or "/台词" ||
        text.StartsWith("/查找 ", StringComparison.Ordinal) || text.StartsWith("/台词 ", StringComparison.Ordinal);

    private static string UsageLabel(JsonNode? usage, int calls)
    {
        var label = $"模型调用 {calls} 次";
        var reported = usage?["reported_calls"]?.GetValue<int>() ?? 0;
        if (reported == 0) return label;
        label += reported < calls ? $" · {reported} 次已回传用量" : "";
        label += $" · 输入 {usage!["input_tokens"]!.GetValue<long>():N0} · 输出 {usage["output_tokens"]!.GetValue<long>():N0} token";
        if (usage["cached_input_tokens"]?.GetValue<long>() is long cached && cached > 0)
            label += $" · 缓存命中 {cached:N0}";
        return label;
    }

    private UIElement Plan(JsonNode plan)
    {
        var body = new StackPanel { Spacing = 6, Margin = new Thickness(0, 5, 0, 3) };
        var id = plan["id"]!.ToString();
        var operation = plan["operation"]!.ToString();
        var value = plan["value"];
        var action = operation switch
        {
            "append_tags" => "追加标签 " + string.Join("、", value!.AsArray().Select(item => item!.ToString())),
            "remove_tags" => "移除标签 " + string.Join("、", value!.AsArray().Select(item => item!.ToString())),
            "rating" => $"设置为 {value} 星",
            "favorite" => value!.GetValue<bool>() ? "添加到个人收藏" : "从个人收藏移除",
            _ => $"建立识别任务 · 调用上限 {value} 次",
        };
        body.Children.Add(Paragraph($"{action} · {plan["count"]} 项 · {plan["scope"]}"));
        if (plan["recognition_model"]?.ToString() is { Length: > 0 } modelName)
        {
            var name = plan["recognition_name"]?.ToString();
            body.Children.Add(Paragraph(string.IsNullOrEmpty(name) ? $"识别模型  {modelName}" : $"识别模型  {name} · {modelName}"));
        }
        var state = plan["status"]!.ToString();
        var excludedCount = (plan["result"]?["excluded"] as JsonArray)?.Count ?? 0;
        var note = state switch
        {
            "ready" => "等待你确认",
            "discarded" => "已放弃",
            "applying" => "正在应用",
            "interrupted" => "应用中断，可检查已记录的改动",
            "failed" => plan["result"]?["error"]?.ToString() ?? "应用失败",
            "partial" => $"已应用 {plan["result"]?["count"]} 项 · {plan["result"]?["error"]}",
            _ => operation == "recognize_folder" ? "已加入整理任务" : "已应用",
        };
        if (excludedCount > 0) note += $" · 已排除 {excludedCount:N0} 项";
        if (plan["undone"]?.GetValue<int>() is > 0 and var undone) note += $" · 已撤销 {undone:N0} 项";
        body.Children.Add(Paragraph(note));
        var actions = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 7 };
        if (operation != "recognize_folder")
        {
            var names = new Button { Content = state == "ready" ? "审核改动" : "查看方案素材" };
            names.Click += async (_, _) =>
                await ReadPageAsync(state == "ready" ? "审核整理改动" : "整理方案包含的素材",
                    offset => service.CallAsync("assistant-plan-items", new { plan = id, offset }),
                    state == "ready" ? excluded => ReviewAsync(id, true, excluded) : null);
            actions.Children.Add(names);
        }
        else
        {
            if (plan["has_recognition_targets"]?.GetValue<bool>() == true)
            {
                var targets = new Button { Content = "查看识别范围" };
                targets.Click += async (_, _) => await ReadPageAsync("识别任务的素材",
                    offset => service.CallAsync("assistant-plan-items", new { plan = id, offset }));
                actions.Children.Add(targets);
            }
            if (plan["result"]?["job"]?.ToString() is { Length: > 0 } job)
            {
                var open = new Button { Content = "打开此任务" };
                open.Click += async (_, _) => await openJobs(job);
                actions.Children.Add(open);
            }
        }
        if (plan["undo_remaining"]?.GetValue<int>() is > 0 and var remaining && state != "applying")
        {
            var undo = new Button { Content = $"撤销改动（{remaining:N0}）", IsEnabled = !Busy };
            undo.Click += async (_, _) =>
                await ReadPageAsync("撤销助手的改动",
                    offset => service.CallAsync("assistant-plan-items", new { plan = id, offset, undo = true }),
                    excluded => UndoAsync(id, excluded), undo: true);
            actions.Children.Add(undo);
        }
        if (state == "ready")
        {
            if (operation == "recognize_folder")
            {
                var confirm = new Button { Content = "确认创建任务" };
                confirm.Click += async (_, _) => await ReviewAsync(id, true);
                actions.Children.Add(confirm);
            }
            var discard = new Button { Content = "放弃" };
            discard.Click += async (_, _) => await ReviewAsync(id, false);
            actions.Children.Add(discard);
        }
        if (actions.Children.Count > 0) body.Children.Add(actions);
        return body;
    }

    private async Task ReviewAsync(string id, bool approve, long[]? excluded = null)
    {
        if (Busy || closed) return;
        reviewBusy = true;
        UpdateButtons();
        try
        {
            var result = await service.CallAsync("assistant-review", new { plan = id, approve, excluded });
            if (closed) return;
            if (result["status"]?.ToString() is "applied" or "partial") await updated();
        }
        catch (Exception error) { if (!closed) status.Text = error.Message; }
        finally { reviewBusy = false; await RefreshAsync(); }
    }

    private async Task UndoAsync(string id, long[] excluded)
    {
        if (Busy || closed) return;
        reviewBusy = true;
        UpdateButtons();
        status.Text = "正在撤销选中的改动…";
        try
        {
            var result = await service.CallAsync("assistant-undo", new { plan = id, excluded });
            if (closed) return;
            var restored = result["restored"]!.GetValue<int>();
            var remaining = result["remaining"]!.GetValue<int>();
            var plan = turns.Values.SelectMany(turn => turn["plans"]!.AsArray())
                .FirstOrDefault(item => item?["id"]?.ToString() == id);
            if (plan is not null)
            {
                var total = (plan["undo_remaining"]?.GetValue<int>() ?? 0) + (plan["undone"]?.GetValue<int>() ?? 0);
                plan["undo_remaining"] = remaining;
                plan["undone"] = Math.Max(0, total - remaining);
            }
            status.Text = $"已撤销 {restored:N0} 项";
            if (result["conflicts"]?.GetValue<int>() is > 0 and var conflicts)
                status.Text += $" · 跳过 {conflicts:N0} 项已变更或不可访问的素材";
            if (result["errors"] is JsonArray { Count: > 0 } errors)
                status.Text += $" · {errors[0]}";
            if (restored > 0) await updated();
        }
        catch (Exception error) { if (!closed) status.Text = error.Message; }
        finally { reviewBusy = false; await RefreshAsync(); }
    }

    private async Task ReadPageAsync(string title, Func<int, Task<JsonNode>> read, Func<long[], Task>? apply = null,
        bool clips = false, bool undo = false)
    {
        if (assetBrowser != null || closed || root.XamlRoot == null) return;
        var body = new StackPanel { Spacing = 8, MinWidth = 280 };
        var indicator = Paragraph("");
        var files = new ListView { Height = 300, SelectionMode = ListViewSelectionMode.Single };
        var controls = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8 };
        var previous = new Button { Content = "上一页" };
        var next = new Button { Content = "下一页" };
        controls.Children.Add(previous); controls.Children.Add(next);
        if (undo) body.Children.Add(Paragraph("恢复勾选项原来的值。已变更或不可访问的素材会跳过。"));
        body.Children.Add(indicator); body.Children.Add(files); body.Children.Add(controls);
        var offset = 0;
        var total = 0;
        var children = Array.Empty<JsonObject>();
        var readingPage = false;
        var excluded = new HashSet<long>();
        var dialog = new ContentDialog
        {
            Title = title, Content = body, XamlRoot = root.XamlRoot,
            PrimaryButtonText = undo ? "撤销勾选项" : clips ? "播放片段" : apply is null ? "定位到素材" : "应用勾选项",
            SecondaryButtonText = apply is null ? "" : "定位到素材", CloseButtonText = "关闭",
            DefaultButton = ContentDialogButton.Close, IsPrimaryButtonEnabled = false, IsSecondaryButtonEnabled = false
        };
        void UpdatePageActions()
        {
            var selected = files.SelectedIndex >= 0;
            var range = $"{(children.Length == 0 ? 0 : offset + 1)}–{offset + children.Length} / {total}";
            indicator.Text = apply is null ? range : $"{range} · {(undo ? "待撤销" : "待应用")} {total - excluded.Count:N0} 项";
            dialog.IsPrimaryButtonEnabled = !readingPage && (apply is null ? selected : total > excluded.Count);
            dialog.IsSecondaryButtonEnabled = !readingPage && selected;
        }
        async Task Page(int target)
        {
            if (readingPage || closed) return;
            readingPage = true;
            UpdatePageActions();
            try
            {
                var result = await read(target);
                offset = result["offset"]!.GetValue<int>();
                total = result["total"]!.GetValue<int>();
                children = result["sample"]!.AsArray().OfType<JsonObject>().ToArray();
                files.ItemsSource = children.Select(file =>
                {
                    var row = new StackPanel { Spacing = 2 };
                    var name = file["name"]?.ToString() ?? "";
                    if (apply is null)
                    {
                        row.Children.Add(Paragraph(name));
                        if (file["start_ms"]?.GetValue<long>() is long position)
                        {
                            var time = TimeSpan.FromMilliseconds(position).ToString(@"hh\:mm\:ss\.fff");
                            row.Children.Add(Paragraph($"{time}  {file["caption"]}"));
                        }
                    }
                    else
                    {
                        var id = file["id"]!.GetValue<long>();
                        var include = new CheckBox { Content = name, IsChecked = !excluded.Contains(id) };
                        include.Checked += (_, _) => { excluded.Remove(id); UpdatePageActions(); };
                        include.Unchecked += (_, _) => { excluded.Add(id); UpdatePageActions(); };
                        row.Children.Add(include);
                    }
                    var path = file["path"]?.ToString() ?? "";
                    row.Children.Add(new TextBlock { Text = path, FontSize = 11, Opacity = 0.72,
                        TextTrimming = TextTrimming.CharacterEllipsis, MaxWidth = 370 });
                    if (file["change"] is JsonObject change)
                    {
                        row.Children.Add(Paragraph($"{(undo ? "助手写入" : "当前")}  {change["before"]}"));
                        row.Children.Add(Paragraph($"{(undo ? "撤销后" : "应用后")}  {change["after"]}"));
                    }
                    if (file["review_note"] is { } note) row.Children.Add(Paragraph(note.ToString()));
                    ToolTipService.SetToolTip(row, path);
                    return row;
                }).ToArray();
                previous.IsEnabled = offset > 0;
                next.IsEnabled = offset + children.Length < total;
                readingPage = false;
                UpdatePageActions();
            }
            catch (Exception error) { indicator.Text = error.Message; }
            finally { readingPage = false; }
        }
        previous.Click += async (_, _) => await Page(Math.Max(0, offset - 10));
        next.Click += async (_, _) => await Page(offset + 10);
        files.SelectionChanged += (_, _) => UpdatePageActions();
        dialog.SecondaryButtonClick += async (_, args) =>
        {
            args.Cancel = true;
            if (files.SelectedIndex >= 0 && files.SelectedIndex < children.Length)
                await locate(children[files.SelectedIndex]);
        };
        assetBrowser = dialog;
        ContentDialogResult choice;
        try
        {
            await Page(0);
            if (closed) return;
            choice = await dialog.ShowAsync();
        }
        finally { assetBrowser = null; }
        if (closed) return;
        if (choice == ContentDialogResult.Primary && apply is not null)
            await apply(excluded.ToArray());
        else if (choice == ContentDialogResult.Primary &&
                 files.SelectedIndex >= 0 && files.SelectedIndex < children.Length)
            await locate(children[files.SelectedIndex]);
    }

    private static TextBlock Paragraph(string text) => new() { Text = text, TextWrapping = TextWrapping.Wrap, IsTextSelectionEnabled = true };
}
