using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
using System.Text;

namespace MaterialCenter.WinUI;

[StructLayout(LayoutKind.Sequential)]
public struct DropPoint { public int X, Y; }

[ComVisible(true), Guid("00000122-0000-0000-C000-000000000046"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
public interface IShellDropTarget
{
    [PreserveSig] int DragEnter(IDataObject data, uint keys, DropPoint point, ref uint effect);
    [PreserveSig] int DragOver(uint keys, DropPoint point, ref uint effect);
    [PreserveSig] int DragLeave();
    [PreserveSig] int Drop(IDataObject data, uint keys, DropPoint point, ref uint effect);
}

// 直接接收资源管理器的 CF_HDROP，目录仍经同一连接命令扫描。
[ComVisible(true), ClassInterface(ClassInterfaceType.None)]
public sealed class ShellFolderDrop : IShellDropTarget, IDisposable
{
    private const uint CopyEffect = 1;
    private readonly IntPtr window;
    private readonly Action<string[]> onDrop;
    private bool acceptsFiles, registered, initialized;
    private static FORMATETC DropFormat => new() { cfFormat = 15, dwAspect = DVASPECT.DVASPECT_CONTENT, lindex = -1, tymed = TYMED.TYMED_HGLOBAL };

    public ShellFolderDrop(IntPtr window, Action<string[]> onDrop)
    {
        this.window = window;
        this.onDrop = onDrop;
    }

    public int Register()
    {
        var result = OleInitialize(IntPtr.Zero);
        if (result < 0) return result;
        initialized = true;
        result = RegisterDragDrop(window, this);
        registered = result >= 0;
        if (!registered) Dispose();
        return result;
    }

    public int DragEnter(IDataObject data, uint keys, DropPoint point, ref uint effect)
    {
        var format = DropFormat;
        acceptsFiles = data.QueryGetData(ref format) == 0;
        return DragOver(keys, point, ref effect);
    }

    public int DragOver(uint keys, DropPoint point, ref uint effect)
    {
        effect = acceptsFiles ? (effect & CopyEffect) : 0;
        return 0;
    }

    public int DragLeave() { acceptsFiles = false; return 0; }

    public int Drop(IDataObject data, uint keys, DropPoint point, ref uint effect)
    {
        var allowed = (effect & CopyEffect) != 0;
        acceptsFiles = false;
        effect = 0;
        if (!allowed) return 0;
        try
        {
            var format = DropFormat;
            data.GetData(ref format, out var medium);
            string[] paths;
            try
            {
                if (medium.tymed != TYMED.TYMED_HGLOBAL) return 0;
                var count = Math.Min(DragQueryFileW(medium.unionmember, uint.MaxValue, null, 0), 128u);
                var files = new List<string>();
                for (var index = 0u; index < count; index++)
                {
                    var length = DragQueryFileW(medium.unionmember, index, null, 0);
                    if (length == 0 || length > 32767) continue;
                    var name = new StringBuilder((int)length + 1);
                    if (DragQueryFileW(medium.unionmember, index, name, (uint)name.Capacity) > 0) files.Add(name.ToString());
                }
                paths = files.ToArray();
            }
            finally { ReleaseStgMedium(ref medium); }
            if (paths.Length != 0) { onDrop(paths); effect = CopyEffect; }
        }
        catch (COMException) { }
        return 0;
    }

    public void Dispose()
    {
        if (registered) { RevokeDragDrop(window); registered = false; }
        if (initialized) { OleUninitialize(); initialized = false; }
    }

    [DllImport("ole32.dll")] private static extern int OleInitialize(IntPtr reserved);
    [DllImport("ole32.dll")] private static extern void OleUninitialize();
    [DllImport("ole32.dll")] private static extern int RegisterDragDrop(IntPtr window, [MarshalAs(UnmanagedType.Interface)] IShellDropTarget target);
    [DllImport("ole32.dll")] private static extern int RevokeDragDrop(IntPtr window);
    [DllImport("ole32.dll")] private static extern void ReleaseStgMedium(ref STGMEDIUM medium);
    [DllImport("shell32.dll", CharSet = CharSet.Unicode)] private static extern uint DragQueryFileW(IntPtr drop, uint index, StringBuilder? name, uint capacity);
}
