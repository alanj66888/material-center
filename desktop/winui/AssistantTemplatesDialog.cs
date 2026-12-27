using System.Text.Json.Nodes;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace MaterialCenter.WinUI;

internal sealed class AssistantTemplatesDialog
{
    internal sealed record Template(string Id, string Name, string Instruction, string Scope, bool LocalOnly)
    {
        public string Input => LocalOnly && !AssistantWindow.IsLocalCommand(Instruction)
            ? "/查找 " + Instruction : Instruction;
    }

    private readonly LibraryService service;
    private readonly string currentScope;
    private readonly ComboBox saved = new() { Header = "已保存模板", DisplayMemberPath = nameof(Template.Name), HorizontalAlignment = HorizontalAlignment.Stretch };
    private readonly TextBox title = new() { Header = "模板名称", MaxLength = 80 };
    private readonly TextBox instruction = new() { Header = "任务指令", MaxLength = 4000, AcceptsReturn = true,
        TextWrapping = TextWrapping.Wrap, MinHeight = 95, MaxHeight = 160 };
    private readonly ComboBox scope = new() { Header = "素材范围", ItemsSource = AssistantWindow.ScopeLabels, HorizontalAlignment = HorizontalAlignment.Stretch };
    private readonly CheckBox local = new() { Content = "本机任务" };
    private readonly Button add = new() { Content = "新建模板" };
    private readonly Button save = new() { Content = "保存模板" };
    private readonly Button delete = new() { Content = "删除模板" };
    private readonly TextBlock status = new() { TextWrapping = TextWrapping.Wrap };
    private readonly ContentDialog dialog;
    private Template? editing;
    private bool busy, loading;

    internal AssistantTemplatesDialog(LibraryService service, XamlRoot xamlRoot, string currentScope, bool hasDraft)
    {
        this.service = service;
        this.currentScope = currentScope;
        var body = new StackPanel { Spacing = 8, MinWidth = 300 };
        foreach (var field in new Control[] { saved, title, instruction, scope, local }) body.Children.Add(field);
        var commands = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8 };
        commands.Children.Add(add); commands.Children.Add(save); commands.Children.Add(delete);
        body.Children.Add(commands);
        body.Children.Add(status);
        dialog = new ContentDialog
        {
            Title = "任务模板", XamlRoot = xamlRoot, Content = new ScrollViewer { Content = body, MaxHeight = 475 },
            PrimaryButtonText = hasDraft ? "替换输入框内容" : "填入输入框", CloseButtonText = "关闭",
            DefaultButton = ContentDialogButton.Close
        };
        dialog.Closing += (_, args) => { if (busy) args.Cancel = true; };
        saved.SelectionChanged += (_, _) => { if (!loading) Edit(saved.SelectedItem as Template); };
        title.TextChanged += (_, _) => RefreshActions();
        instruction.TextChanged += (_, _) => RefreshActions();
        local.Checked += (_, _) => RefreshActions();
        local.Unchecked += (_, _) => RefreshActions();
        add.Click += (_, _) => { saved.SelectedIndex = -1; Edit(null); title.Focus(FocusState.Programmatic); };
        save.Click += async (_, _) => await SaveAsync();
        delete.Click += async (_, _) => await DeleteAsync();
        ToolTipService.SetToolTip(local, "在本机查找素材，也可使用 /查重");
    }

    internal async Task<Template?> ShowAsync(Template? seed)
    {
        try
        {
            await ReadAsync(seed is null ? null : "");
            if (seed is not null) Edit(seed);
        }
        catch (Exception error)
        {
            Edit(seed);
            status.Text = error.Message;
        }
        return await dialog.ShowAsync() == ContentDialogResult.Primary ? Form() : null;
    }

    private async Task ReadAsync(string? preferred)
    {
        var reply = await service.CallAsync("assistant-templates");
        var items = reply["templates"]!.AsArray().OfType<JsonObject>().Select(row => new Template(
            row["id"]!.ToString(), row["name"]!.ToString(), row["instruction"]!.ToString(),
            row["scope"]!.ToString(), row["local_only"]!.GetValue<bool>())).ToArray();
        loading = true;
        saved.ItemsSource = items;
        saved.SelectedItem = preferred is null ? items.FirstOrDefault() : items.FirstOrDefault(item => item.Id == preferred);
        loading = false;
        Edit(saved.SelectedItem as Template);
    }

    private void Edit(Template? item)
    {
        editing = item;
        title.Text = item?.Name ?? "";
        instruction.Text = item?.Instruction ?? "";
        scope.SelectedIndex = Math.Max(0, Array.IndexOf(AssistantWindow.ScopeModes, item?.Scope ?? currentScope));
        local.IsChecked = item?.LocalOnly == true;
        status.Text = "";
        RefreshActions();
    }

    private Template Form() => new(editing?.Id ?? "", title.Text.Trim(), instruction.Text.Trim(),
        AssistantWindow.ScopeModes[Math.Max(0, scope.SelectedIndex)], local.IsChecked == true);

    private void RefreshActions()
    {
        var form = Form();
        var canFill = !busy && form.Instruction.Length > 0 && form.Input.Length <= 4000;
        dialog.IsPrimaryButtonEnabled = canFill;
        save.IsEnabled = canFill && form.Name.Length > 0;
        delete.IsEnabled = !busy && editing?.Id.Length > 0;
        add.IsEnabled = saved.IsEnabled = title.IsEnabled = instruction.IsEnabled = scope.IsEnabled = local.IsEnabled = !busy;
    }

    private async Task SaveAsync()
    {
        var form = Form();
        await PerformAsync(async () =>
        {
            var result = await service.CallAsync("assistant-template-save", new
            {
                name = form.Name, instruction = form.Instruction, scope = form.Scope,
                local_only = form.LocalOnly, template = form.Id.Length > 0 ? form.Id : null
            });
            await ReadAsync(result["id"]!.ToString());
            status.Text = "模板已保存";
        });
    }

    private async Task DeleteAsync()
    {
        if (editing is not { Id.Length: > 0 } item) return;
        await PerformAsync(async () =>
        {
            await service.CallAsync("assistant-template-delete", new { template = item.Id });
            await ReadAsync(null);
            status.Text = "模板已删除";
        });
    }

    private async Task PerformAsync(Func<Task> action)
    {
        if (busy) return;
        busy = true;
        RefreshActions();
        try { await action(); }
        catch (Exception error) { status.Text = error.Message; }
        finally { busy = false; RefreshActions(); }
    }
}
