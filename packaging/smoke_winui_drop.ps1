param(
    [Parameter(Mandatory=$true)][string]$Directory,
    [Parameter(Mandatory=$true)][string]$Report,
    [Parameter(Mandatory=$true)][int]$Left,
    [Parameter(Mandatory=$true)][int]$Top
)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
Add-Type -ReferencedAssemblies System.Windows.Forms, System.Drawing -TypeDefinition @"
using System;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Forms;

public sealed class DropReceiver : Form {
    [DllImport("user32.dll")] private static extern short GetAsyncKeyState(int key);
    private readonly string directory;
    private readonly string report;
    private bool sourceStarted;
    protected override bool ShowWithoutActivation { get { return true; } }

    public DropReceiver(string directory, string report, int left, int top) {
        this.directory = directory;
        this.report = report;
        Text = "拖放验证接收窗口";
        StartPosition = FormStartPosition.Manual;
        Bounds = new Rectangle(left, top, 154, 138);
        TopMost = true;
        AllowDrop = true;
    }

    protected override void OnShown(EventArgs args) {
        base.OnShown(args);
        Point point = PointToScreen(new Point(42, 42));
        File.WriteAllText(report, "{\`"hwnd\`":" + Handle.ToInt64() + ",\`"target\`":[" + point.X + "," + point.Y + "]}", new UTF8Encoding(false));
    }

    protected override void OnDragEnter(DragEventArgs args) {
        if (args.Data.GetDataPresent(DataFormats.FileDrop)) args.Effect = DragDropEffects.Copy;
    }

    protected override void OnDragDrop(DragEventArgs args) {
        var files = args.Data.GetData(DataFormats.FileDrop) as string[];
        if (files != null) File.WriteAllLines(report + ".files", files, new UTF8Encoding(false));
    }

    protected override void OnMouseMove(MouseEventArgs args) {
        if (args.Button != MouseButtons.Left || sourceStarted) return;
        sourceStarted = true;
        BeginInvoke(new Action(StartFolderDrag));
    }

    private void StartFolderDrag() {
        if ((GetAsyncKeyState(1) & 0x8000) == 0) return;
        var data = new DataObject();
        data.SetData(DataFormats.FileDrop, new[] { directory });
        File.WriteAllText(report + ".inbound", "started");
        var effect = DoDragDrop(data, DragDropEffects.Copy);
        File.WriteAllText(report + ".inbound", effect.ToString());
    }

    protected override void OnQueryContinueDrag(QueryContinueDragEventArgs args) {
        base.OnQueryContinueDrag(args);
        File.WriteAllText(report + ".drag-state", args.KeyState + " " + args.Action);
    }
}
"@
[Windows.Forms.Application]::Run([DropReceiver]::new($Directory, $Report, $Left, $Top))
