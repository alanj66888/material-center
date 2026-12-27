using System.ComponentModel;
using System.Runtime.InteropServices;

namespace MaterialCenter.WinUI;

internal static class WindowsFileMenu
{
    private static readonly Guid UiObject = new("3981E225-F559-11D3-8E3A-00C04F6837D5");
    private const uint FirstCommand = 1, LastCommand = 0x7FFF;

    internal static async Task<int> ShowAsync(nint owner, string[] paths, Func<bool>? isCurrent = null,
        bool queryOnly = false, CancellationToken cancellation = default)
    {
        if (paths.Length == 0) return 0;
        var identifiers = new nint[paths.Length];
        IShellItemArray? items = null;
        IContextMenu? context = null;
        try
        {
            // UNC 文件解析可能等待网络，在后台完成；实际菜单继续使用窗口的 STA 线程。
            await Task.Run(() =>
            {
                Marshal.ThrowExceptionForHR(CoInitializeEx(0, 0));
                try
                {
                    for (var index = 0; index < paths.Length; index++)
                    {
                        cancellation.ThrowIfCancellationRequested();
                        Marshal.ThrowExceptionForHR(SHParseDisplayName(paths[index], 0, out identifiers[index], 0, out _));
                    }
                }
                finally { CoUninitialize(); }
            }, cancellation);
            cancellation.ThrowIfCancellationRequested();
            if (isCurrent?.Invoke() == false) return 0;
            Marshal.ThrowExceptionForHR(SHCreateShellItemArrayFromIDLists((uint)identifiers.Length, identifiers, out items));
            Marshal.ThrowExceptionForHR(items.BindToHandler(0, UiObject, typeof(IContextMenu).GUID, out context));
            return ShowPopup(owner, context, queryOnly);
        }
        finally
        {
            if (context != null) Marshal.ReleaseComObject(context);
            if (items != null) Marshal.ReleaseComObject(items);
            foreach (var identifier in identifiers) Marshal.FreeCoTaskMem(identifier);
        }
    }

    private static int ShowPopup(nint owner, IContextMenu context, bool queryOnly)
    {
        nint menu = 0;
        try
        {
            menu = CreatePopupMenu();
            if (menu == 0) throw new Win32Exception(Marshal.GetLastWin32Error());
            var queried = context.QueryContextMenu(menu, 0, FirstCommand, LastCommand, 0);
            Marshal.ThrowExceptionForHR(queried);
            var count = queried & 0xffff;
            if (count == 0 || queryOnly) return count;

            var extended = context as IContextMenu3;
            var draw = extended == null ? context as IContextMenu2 : null;
            nint MenuMessage(nint window, uint message, nuint wParam, nint lParam, nuint id, nuint data)
            {
                if (message is 0x002B or 0x002C or 0x0117 or 0x0120)
                {
                    try
                    {
                        if (extended != null && extended.HandleMenuMsg2(message, wParam, lParam, out var result) == 0)
                            return result;
                        if (draw != null && message != 0x0120 && draw.HandleMenuMsg(message, wParam, lParam) == 0) return 0;
                    }
                    catch (COMException) { }
                }
                return DefSubclassProc(window, message, wParam, lParam);
            }

            // 文件关联和外壳扩展由 Windows 提供。转发绘制与子菜单消息，保留系统命令行为。
            SubclassProcedure forward = MenuMessage;
            const nuint subclassId = 0x5346434D;
            if (!SetWindowSubclass(owner, forward, subclassId, 0)) throw new InvalidOperationException("无法显示 Windows 文件菜单。");
            uint command;
            try
            {
                if (!GetCursorPos(out var point)) throw new Win32Exception(Marshal.GetLastWin32Error());
                const uint returnCommand = 0x100, allowRightButton = 0x002;
                command = TrackPopupMenuEx(menu, returnCommand | allowRightButton, point.X, point.Y, owner, 0);
            }
            finally
            {
                RemoveWindowSubclass(owner, forward, subclassId);
            }
            if (command >= FirstCommand && command < FirstCommand + count)
            {
                var info = new InvokeCommandInfo
                {
                    Size = Marshal.SizeOf<InvokeCommandInfo>(), Owner = owner,
                    Verb = (nint)(command - FirstCommand), Show = 1,
                };
                Marshal.ThrowExceptionForHR(context.InvokeCommand(ref info));
            }
            return count;
        }
        finally
        {
            if (menu != 0) DestroyMenu(menu);
        }
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct ScreenPoint { public int X, Y; }

    [StructLayout(LayoutKind.Sequential)]
    private struct InvokeCommandInfo
    {
        public int Size, Mask;
        public nint Owner, Verb, Parameters, Directory;
        public int Show, HotKey;
        public nint Icon;
    }

    [ComImport, Guid("B63EA76D-1F85-456F-A19C-48159EFA858B"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IShellItemArray
    {
        [PreserveSig] int BindToHandler(nint bindContext, in Guid handler, in Guid iid, out IContextMenu context);
    }

    [ComImport, Guid("000214E4-0000-0000-C000-000000000046"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IContextMenu
    {
        [PreserveSig] int QueryContextMenu(nint menu, uint index, uint first, uint last, uint flags);
        [PreserveSig] int InvokeCommand(ref InvokeCommandInfo info);
    }

    [ComImport, Guid("000214F4-0000-0000-C000-000000000046"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IContextMenu2
    {
        [PreserveSig] int QueryContextMenu(nint menu, uint index, uint first, uint last, uint flags);
        [PreserveSig] int InvokeCommand(ref InvokeCommandInfo info);
        [PreserveSig] int GetCommandString(nuint command, uint flags, nint reserved, nint buffer, uint length);
        [PreserveSig] int HandleMenuMsg(uint message, nuint wParam, nint lParam);
    }

    [ComImport, Guid("BCFCE0A0-EC17-11D0-8D10-00A0C90F2719"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IContextMenu3
    {
        [PreserveSig] int QueryContextMenu(nint menu, uint index, uint first, uint last, uint flags);
        [PreserveSig] int InvokeCommand(ref InvokeCommandInfo info);
        [PreserveSig] int GetCommandString(nuint command, uint flags, nint reserved, nint buffer, uint length);
        [PreserveSig] int HandleMenuMsg(uint message, nuint wParam, nint lParam);
        [PreserveSig] int HandleMenuMsg2(uint message, nuint wParam, nint lParam, out nint result);
    }

    private delegate nint SubclassProcedure(nint window, uint message, nuint wParam, nint lParam, nuint id, nuint data);

    [DllImport("shell32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern int SHParseDisplayName(string path, nint bindContext, out nint identifier, uint requestedAttributes, out uint attributes);
    [DllImport("shell32.dll")]
    private static extern int SHCreateShellItemArrayFromIDLists(uint count,
        [MarshalAs(UnmanagedType.LPArray, SizeParamIndex = 0)] nint[] identifiers, out IShellItemArray items);
    [DllImport("ole32.dll")]
    private static extern int CoInitializeEx(nint reserved, uint model);
    [DllImport("ole32.dll")]
    private static extern void CoUninitialize();
    [DllImport("user32.dll", SetLastError = true)]
    private static extern nint CreatePopupMenu();
    [DllImport("user32.dll")]
    private static extern bool DestroyMenu(nint menu);
    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool GetCursorPos(out ScreenPoint point);
    [DllImport("user32.dll")]
    private static extern uint TrackPopupMenuEx(nint menu, uint flags, int x, int y, nint owner, nint parameters);
    [DllImport("comctl32.dll")]
    private static extern bool SetWindowSubclass(nint owner, SubclassProcedure procedure, nuint id, nuint data);
    [DllImport("comctl32.dll")]
    private static extern bool RemoveWindowSubclass(nint owner, SubclassProcedure procedure, nuint id);
    [DllImport("comctl32.dll")]
    private static extern nint DefSubclassProc(nint owner, uint message, nuint wParam, nint lParam);
}
