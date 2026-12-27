param([Parameter(Mandatory=$true)][string]$Executable, [switch]$UsePath)
$ErrorActionPreference = 'Stop'
chcp 65001 > $null
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$OutputEncoding = [Console]::OutputEncoding
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
using System.Text;

public static class WinUiPickerSmoke {
    private delegate bool Enumerate(IntPtr window, IntPtr value);
    [DllImport("user32.dll")] private static extern bool EnumChildWindows(IntPtr window, Enumerate callback, IntPtr value);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] private static extern int GetClassName(IntPtr window, StringBuilder name, int count);
    [DllImport("user32.dll")] private static extern int GetDlgCtrlID(IntPtr window);
    [DllImport("user32.dll")] private static extern bool IsWindowVisible(IntPtr window);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] private static extern IntPtr SendMessage(IntPtr window, uint code, IntPtr argument, string text);
    [DllImport("user32.dll")] private static extern bool PostMessage(IntPtr window, uint code, IntPtr argument, IntPtr data);

    public static bool SelectFolder(IntPtr dialog, string folder) {
        IntPtr entry = IntPtr.Zero;
        IntPtr accept = IntPtr.Zero;
        EnumChildWindows(dialog, (window, ignored) => {
            if (!IsWindowVisible(window)) return true;
            var name = new StringBuilder(128);
            GetClassName(window, name, name.Capacity);
            var id = GetDlgCtrlID(window);
            if (name.ToString() == "Edit" && id == 1152) entry = window;
            if (name.ToString() == "Button" && id == 1) accept = window;
            return true;
        }, IntPtr.Zero);
        if (entry == IntPtr.Zero || accept == IntPtr.Zero) return false;
        if (SendMessage(entry, 0x000C, IntPtr.Zero, folder) == IntPtr.Zero) return false;
        return PostMessage(accept, 0x00F5, IntPtr.Zero, IntPtr.Zero);
    }
}
"@

function Wait-For([scriptblock]$Query, [string]$Failure) {
    $clock = [Diagnostics.Stopwatch]::StartNew()
    do {
        $result = & $Query
        if ($result) { return $result }
        Start-Sleep -Milliseconds 125
    } until ($clock.ElapsedMilliseconds -gt 14000)
    throw $Failure
}

# 用隔离索引和原生对话框自己的控件，避免操作其他窗口。
$application = (Resolve-Path -LiteralPath $Executable).Path
$parent = [IO.Path]::GetFullPath([IO.Path]::GetTempPath())
$fixture = Join-Path $parent ('material-winui-picker-' + [Guid]::NewGuid().ToString('N'))
$source = Join-Path $fixture '界面选择测试'
$index = Join-Path $fixture 'index'
$proc = $null
try {
    [IO.Directory]::CreateDirectory($source) | Out-Null
    [IO.File]::WriteAllText((Join-Path $source '样本.txt'), '原生选择器隔离样例', [Text.UTF8Encoding]::new($false))
    $start = [Diagnostics.ProcessStartInfo]::new($application, ('--data-dir "' + $index + '"'))
    $start.UseShellExecute = $false
    $proc = [Diagnostics.Process]::Start($start)
    $mainHandle = Wait-For {
        $proc.Refresh()
        if ($proc.MainWindowHandle -ne [IntPtr]::Zero) { $proc.MainWindowHandle }
    } 'WinUI 窗口未出现'
    $main = [Windows.Automation.AutomationElement]::FromHandle($mainHandle)
    $scope = [Windows.Automation.TreeScope]::Descendants
    $id = [Windows.Automation.AutomationElement]::AutomationIdProperty
    $connect = Wait-For {
        $button = $main.FindFirst($scope, [Windows.Automation.PropertyCondition]::new($id, 'ConnectButton'))
        if ($button -and $button.Current.IsEnabled) { $button }
    } '缺少连接文件夹按钮'
    if ($UsePath) {
        $connect.GetCurrentPattern([Windows.Automation.ExpandCollapsePattern]::Pattern).Expand()
        $pathName = [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::NameProperty, '输入本机或 NAS 路径…')
        $pathCommand = Wait-For {
            $item = $main.FindFirst($scope, $pathName)
            if ($item -and !$item.Current.IsOffscreen) { $item }
        } '连接菜单未显示路径选项'
        $pathCommand.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke()
        $pathInput = Wait-For {
            $field = $main.FindFirst($scope, [Windows.Automation.PropertyCondition]::new($id, 'FolderPathInput'))
            if ($field -and !$field.Current.IsOffscreen) { $field }
        } '未出现路径输入框'
        $pathInput.GetCurrentPattern([Windows.Automation.ValuePattern]::Pattern).SetValue('"' + $source + '"')
        $confirm = Wait-For {
            $button = $main.FindFirst($scope, [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::NameProperty, '连接并扫描'))
            if ($button -and $button.Current.IsEnabled) { $button }
        } '路径输入后未启用连接按钮'
        $confirm.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke()
    }
    else {
        $connect.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke()
        $dialogClass = [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::ClassNameProperty, '#32770')
        $picker = Wait-For {
            $nested = $main.FindFirst($scope, $dialogClass)
            if ($nested -and !$nested.Current.IsOffscreen) { return $nested }
            $desktop = [Windows.Automation.AutomationElement]::RootElement
            foreach ($window in $desktop.FindAll([Windows.Automation.TreeScope]::Children, $dialogClass)) {
                if ($window.Current.ProcessId -eq $proc.Id -and !$window.Current.IsOffscreen) { return $window }
            }
        } '未检测到该 WinUI 进程的系统选择文件夹对话框'
        if (![WinUiPickerSmoke]::SelectFolder([IntPtr]$picker.Current.NativeWindowHandle, $source)) {
            throw '无法在系统选择器中提交隔离目录'
        }
    }
    $preferences = Join-Path $index 'winui-workspace.json'
    Wait-For {
        if (Test-Path -LiteralPath $preferences) {
            $workspace = Get-Content -LiteralPath $preferences -Encoding UTF8 -Raw | ConvertFrom-Json
            if ($workspace.route.Source -eq $source) { $true }
        }
    } '系统选择器没有扫描并保存所选目录' | Out-Null
    Wait-For {
        $count = $main.FindFirst($scope, [Windows.Automation.PropertyCondition]::new($id, 'SelectionText'))
        if ($count -and $count.Current.Name -eq '1 项') { $true }
    } '目录已连接，但样本未出现在素材列表' | Out-Null
    Wait-For {
        $button = $main.FindFirst($scope, [Windows.Automation.PropertyCondition]::new($id, 'ConnectButton'))
        if (!$button -or $button.Current.IsOffscreen) { $true }
    } '连接成功后仍显示首次连接入口' | Out-Null
    [Console]::WriteLine($(if ($UsePath) { '输入中文路径并扫描通过' } else { '系统文件夹选择器弹出、提交中文路径并扫描通过' }))
}
finally {
    if ($proc) {
        if (!$proc.HasExited) {
            $proc.CloseMainWindow() | Out-Null
            if (!$proc.WaitForExit(3500)) { $proc.Kill(); $proc.WaitForExit(3500) | Out-Null }
        }
        $proc.Dispose()
    }
    if (Test-Path -LiteralPath $fixture) {
        $resolved = (Resolve-Path -LiteralPath $fixture).Path
        if ($resolved -eq $fixture -and (Split-Path -Parent $resolved).TrimEnd('\') -eq $parent.TrimEnd('\')) {
            Remove-Item -LiteralPath $resolved -Recurse -Force
        }
    }
}
