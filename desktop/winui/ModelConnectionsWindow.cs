using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;
using Windows.Graphics;

namespace MaterialCenter.WinUI;

internal sealed record ModelConnection(string Id, string Name, string Endpoint, string ChatModel,
    string VisionModel, bool DefaultChat, bool DefaultVision, bool HasKey, string ReplyMode)
{
    public string Title => Name + (DefaultChat ? " · 助手默认" : "") + (DefaultVision ? " · 识别默认" : "");
    public static string ModeLabel(string? value) => value switch
    {
        "stream" => "流式",
        "buffered" => "整段",
        _ => "自动",
    };

    internal static async Task<ModelConnection[]> ReadAsync(LibraryService service)
    {
        var state = await service.CallAsync("ai-model-list");
        return state["profiles"]!.AsArray().Select(row => new ModelConnection(
            row!["id"]!.ToString(), row["name"]!.ToString(), row["endpoint"]!.ToString(),
            row["chat_model"]!.ToString(), row["vision_model"]!.ToString(), row["default_chat"]!.GetValue<bool>(),
            row["default_vision"]!.GetValue<bool>(), row["has_key"]!.GetValue<bool>(),
            row["reply_mode"]?.ToString() ?? "auto")).ToArray();
    }
}

internal sealed class ModelConnectionsWindow : Window
{
    private static ModelConnectionsWindow? active;
    private readonly LibraryService service;
    private readonly TaskCompletionSource finished = new(TaskCreationOptions.RunContinuationsAsynchronously);
    private readonly Grid root = new() { Padding = new Thickness(18), ColumnSpacing = 16 };
    private readonly ListView list = new() { DisplayMemberPath = nameof(ModelConnection.Title), SelectionMode = ListViewSelectionMode.Single };
    private readonly TextBox title = new() { Header = "连接名称", MaxLength = 80, PlaceholderText = "例如：团队接口" };
    private readonly TextBox endpoint = new() { Header = "兼容 API 地址", MaxLength = 2048, PlaceholderText = "https://…/v1" };
    private readonly PasswordBox key = new() { Header = "API 密钥", MaxLength = 4096 };
    private readonly TextBox chat = new() { Header = "助手模型 ID", MaxLength = 120 };
    private static readonly string[] ReplyModes = ["auto", "stream", "buffered"];
    private readonly ComboBox replyMode = new() { Header = "助手回复方式",
        ItemsSource = ReplyModes.Select(ModelConnection.ModeLabel).ToArray(), SelectedIndex = 0 };
    private readonly TextBox vision = new() { Header = "素材识别模型 ID", MaxLength = 120 };
    private readonly CheckBox defaultChat = new() { Content = "设为 AI 助手默认" };
    private readonly CheckBox defaultVision = new() { Content = "设为素材识别默认" };
    private readonly CheckBox clear = new() { Content = "移除已保存密钥", Visibility = Visibility.Collapsed };
    private readonly ComboBox discovered = new() { Header = "接口返回的模型", HorizontalAlignment = HorizontalAlignment.Stretch };
    private readonly StackPanel discovery = new() { Spacing = 6, Visibility = Visibility.Collapsed };
    private readonly StackPanel editor = new() { Spacing = 10 };
    private readonly Button add = new() { Content = "新建连接" };
    private readonly Button save = new() { Content = "保存连接" };
    private readonly Button delete = new() { Content = "删除连接" };
    private readonly Button test = new() { Content = "测试并获取模型" };
    private readonly Button testChat = new() { Content = "测试工具调用" };
    private readonly Button testVision = new() { Content = "测试图片识别" };
    private readonly TextBox modelFilter = new() { PlaceholderText = "按模型 ID 搜索" };
    private readonly TextBlock note = Hint("");
    private ModelConnection? selected;
    private string? discoveredEndpoint;
    private string[] models = [];
    private bool busy, closed, refreshing;
    internal static Window? OpenWindow => active;

    internal static Task OpenAsync(LibraryService service, ElementTheme theme)
    {
        if (active is null)
        {
            var window = new ModelConnectionsWindow(service, theme);
            active = window;
            _ = window.PerformAsync(async () => { await window.RefreshAsync(); return ""; });
        }
        active.Activate();
        return active.finished.Task;
    }

    private ModelConnectionsWindow(LibraryService service, ElementTheme theme)
    {
        this.service = service;
        Title = "素材中心 · 模型连接";
        SystemBackdrop = new MicaBackdrop();
        root.RequestedTheme = theme;
        root.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(190) });
        root.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        var left = new Grid { RowSpacing = 10 };
        left.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        left.RowDefinitions.Add(new RowDefinition { Height = new GridLength(1, GridUnitType.Star) });
        left.Children.Add(add);
        Grid.SetRow(list, 1); left.Children.Add(list);
        root.Children.Add(left);
        editor.Children.Add(title);
        editor.Children.Add(endpoint);
        editor.Children.Add(key);
        editor.Children.Add(clear);
        editor.Children.Add(test);
        discovery.Children.Add(modelFilter);
        discovery.Children.Add(discovered);
        var useChat = new Button { Content = "用于助手" };
        var useVision = new Button { Content = "用于素材识别" };
        useChat.Click += (_, _) => { if (discovered.SelectedItem is string value) chat.Text = value; };
        useVision.Click += (_, _) => { if (discovered.SelectedItem is string value) vision.Text = value; };
        discovery.Children.Add(Row(useChat, useVision));
        editor.Children.Add(discovery);
        editor.Children.Add(chat);
        editor.Children.Add(replyMode);
        ToolTipService.SetToolTip(replyMode, "自动优先使用流式回复。遇到兼容接口问题时可选择整段。");
        editor.Children.Add(Row(defaultChat, testChat));
        editor.Children.Add(vision);
        editor.Children.Add(Row(defaultVision, testVision));
        editor.Children.Add(Hint("能力测试每次发送一个内置示例，可能产生 API 用量。"));
        editor.Children.Add(Row(save, delete));
        editor.Children.Add(note);
        save.Style = (Style)Application.Current.Resources["AccentButtonStyle"];
        var scroll = new ScrollViewer { Content = editor, VerticalScrollBarVisibility = ScrollBarVisibility.Auto };
        Grid.SetColumn(scroll, 1); root.Children.Add(scroll);
        Content = root;
        WindowSizing.Resize(this, new SizeInt32(760, 740));

        list.SelectionChanged += (_, _) =>
        {
            if (!refreshing) Edit(list.SelectedItem as ModelConnection);
        };
        add.Click += (_, _) => { list.SelectedIndex = -1; Edit(null); title.Focus(FocusState.Programmatic); };
        save.Click += async (_, _) => await SaveAsync();
        delete.Click += async (_, _) => await DeleteAsync();
        test.Click += async (_, _) => await TestAsync();
        testChat.Click += async (_, _) => await ProbeAsync("chat", chat.Text.Trim(), "工具调用");
        testVision.Click += async (_, _) => await ProbeAsync("vision", vision.Text.Trim(), "图片识别");
        modelFilter.TextChanged += (_, _) => FilterModels();
        chat.TextChanged += (_, _) => UpdateProbeActions();
        vision.TextChanged += (_, _) => UpdateProbeActions();
        endpoint.TextChanged += (_, _) =>
        {
            if (endpoint.Text != discoveredEndpoint) discovery.Visibility = Visibility.Collapsed;
            UpdateProbeActions();
        };
        Closed += (_, _) =>
        {
            closed = true;
            key.Password = "";
            active = null;
            finished.TrySetResult();
        };
    }

    private async Task RefreshAsync(string? id = null)
    {
        var profiles = await ModelConnection.ReadAsync(service);
        if (closed) return;
        refreshing = true;
        list.ItemsSource = profiles;
        list.SelectedItem = profiles.FirstOrDefault(profile => profile.Id == id) ?? profiles.FirstOrDefault();
        refreshing = false;
        Edit(list.SelectedItem as ModelConnection);
    }

    private void Edit(ModelConnection? item)
    {
        selected = item;
        title.Text = item?.Name ?? "";
        endpoint.Text = item?.Endpoint ?? "";
        key.Password = "";
        key.PlaceholderText = item?.HasKey == true ? "已保存，填写新密钥可替换" : "按模型服务要求填写";
        clear.Visibility = item?.HasKey == true ? Visibility.Visible : Visibility.Collapsed;
        clear.IsChecked = false;
        chat.Text = item?.ChatModel ?? "";
        replyMode.SelectedIndex = Math.Max(0, Array.IndexOf(ReplyModes, item?.ReplyMode));
        vision.Text = item?.VisionModel ?? "";
        defaultChat.IsChecked = item?.DefaultChat == true;
        defaultVision.IsChecked = item?.DefaultVision == true;
        discoveredEndpoint = null;
        models = [];
        modelFilter.Text = "";
        discovery.Visibility = Visibility.Collapsed;
        delete.IsEnabled = item is not null;
        UpdateProbeActions();
        note.Text = "";
    }

    private async Task SaveAsync() => await PerformAsync(async () =>
    {
        var result = await service.CallAsync("ai-model-save", new
        {
            profile = selected?.Id, name = title.Text, endpoint = endpoint.Text, api_key = key.Password.Trim(),
            chat_model = chat.Text.Trim(), vision_model = vision.Text.Trim(), clear_key = clear.IsChecked == true,
            default_chat = defaultChat.IsChecked == true, default_vision = defaultVision.IsChecked == true,
            reply_mode = ReplyModes[Math.Max(0, replyMode.SelectedIndex)]
        });
        await RefreshAsync(result["id"]!.ToString());
        return "连接已保存";
    });

    private async Task TestAsync() => await PerformAsync(async () =>
    {
        var requestedEndpoint = endpoint.Text;
        var result = await service.CallAsync("ai-model-test", new
        {
            endpoint = requestedEndpoint, profile = selected?.Id, api_key = key.Password.Trim(), clear_key = clear.IsChecked == true
        });
        if (closed) return "";
        models = result["models"]!.AsArray().Select(item => item!.ToString()).ToArray();
        modelFilter.Text = "";
        FilterModels();
        discoveredEndpoint = requestedEndpoint;
        discovery.Visibility = models.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
        return $"接口连通 · 获取到 {models.Length:N0} 个模型";
    });

    private void FilterModels()
    {
        var query = modelFilter.Text.Trim();
        var filtered = models.Where(model => model.Contains(query, StringComparison.OrdinalIgnoreCase)).ToArray();
        discovered.ItemsSource = filtered;
        discovered.SelectedIndex = filtered.Length > 0 ? 0 : -1;
    }

    private async Task ProbeAsync(string role, string model, string capability) => await PerformAsync(async () =>
    {
        var result = await service.CallAsync("ai-model-probe", new
        {
            role, model, endpoint = endpoint.Text, profile = selected?.Id,
            api_key = key.Password.Trim(), clear_key = clear.IsChecked == true,
            reply_mode = role == "chat" ? ReplyModes[Math.Max(0, replyMode.SelectedIndex)] : null
        });
        var mode = result["reply_mode"]?.ToString();
        return $"{model} · {capability}通过{(mode is null ? "" : $" · {ModelConnection.ModeLabel(mode)}回复")} · {result["elapsed_ms"]} ms";
    });

    private async Task DeleteAsync()
    {
        if (selected is not { } item || root.XamlRoot is null || busy) return;
        var confirmation = new ContentDialog { Title = "删除连接", Content = item.Name, PrimaryButtonText = "删除",
            CloseButtonText = "取消", DefaultButton = ContentDialogButton.Close, XamlRoot = root.XamlRoot };
        if (await confirmation.ShowAsync() != ContentDialogResult.Primary) return;
        await PerformAsync(async () =>
        {
            await service.CallAsync("ai-model-delete", new { profile = item.Id });
            await RefreshAsync();
            return "连接已删除";
        });
    }

    private async Task PerformAsync(Func<Task<string>> operation)
    {
        if (busy) return;
        busy = true;
        SetActions(false);
        note.Text = "正在处理…";
        try
        {
            var result = await operation();
            if (!closed) note.Text = result;
        }
        catch (Exception error) { if (!closed) note.Text = error.Message; }
        finally
        {
            busy = false;
            if (!closed) SetActions(true);
        }
    }

    private void SetActions(bool enabled)
    {
        save.IsEnabled = add.IsEnabled = list.IsEnabled = test.IsEnabled = enabled;
        title.IsEnabled = endpoint.IsEnabled = key.IsEnabled = chat.IsEnabled = vision.IsEnabled = enabled;
        defaultChat.IsEnabled = defaultVision.IsEnabled = clear.IsEnabled = discovered.IsEnabled = enabled;
        modelFilter.IsEnabled = enabled;
        delete.IsEnabled = enabled && selected is not null;
        UpdateProbeActions();
    }

    private void UpdateProbeActions()
    {
        var ready = !busy && !string.IsNullOrWhiteSpace(endpoint.Text);
        testChat.IsEnabled = ready && !string.IsNullOrWhiteSpace(chat.Text);
        replyMode.IsEnabled = !busy && !string.IsNullOrWhiteSpace(chat.Text);
        testVision.IsEnabled = ready && !string.IsNullOrWhiteSpace(vision.Text);
    }

    private static StackPanel Row(params FrameworkElement[] elements)
    {
        var row = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8 };
        foreach (var element in elements) row.Children.Add(element);
        return row;
    }

    private static TextBlock Hint(string text) => new() { Text = text, TextWrapping = TextWrapping.Wrap };
}
