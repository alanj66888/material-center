using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;

namespace MaterialCenter.WinUI;

internal static class WindowsSmbConnection
{
    internal const int LogonFailure = 1326;
    internal const int Cancelled = 1223;
    internal const int CredentialConflict = 1219;
    private const int DiskResource = 1;
    private const int MoreData = 234;
    private const int ConnectionUnavailable = 1201;
    private const uint ConnectInteractive = 0x00000008;
    private const uint ConnectPrompt = 0x00000010;

    internal static string StandardUnc(string path)
    {
        const string extended = @"\\?\UNC\";
        return path.StartsWith(extended, StringComparison.OrdinalIgnoreCase)
            ? @"\\" + path[extended.Length..] : path;
    }

    internal static string? ShareRoot(string path)
    {
        path = StandardUnc(path);
        if (!path.StartsWith(@"\\", StringComparison.Ordinal)) return null;
        var parts = path[2..].Split('\\', 3);
        if (parts.Length < 2 || parts[0] is "" or "." or "?" || parts[1].Length == 0) return null;
        return @"\\" + parts[0] + "\\" + parts[1];
    }

    internal static string NormalizeInput(string input)
    {
        var path = input.StartsWith("smb:", StringComparison.OrdinalIgnoreCase) ? FromSmbLink(input) : input;
        var fullPath = StandardUnc(Path.GetFullPath(path));
        // 盘符是当前 Windows 会话里的别名，索引和登录应使用它指向的 UNC 路径。
        if (fullPath.Length < 3 || !char.IsAsciiLetter(fullPath[0]) || fullPath[1] != ':' || fullPath[2] != '\\')
            return fullPath;
        var length = 512;
        var remote = new StringBuilder(length);
        var result = WNetGetConnectionW(fullPath[..2], remote, ref length);
        if (result == MoreData && length > remote.Capacity && length <= 32768)
        {
            remote = new StringBuilder(length);
            result = WNetGetConnectionW(fullPath[..2], remote, ref length);
        }
        var target = StandardUnc(remote.ToString());
        return result is (0 or ConnectionUnavailable) && ShareRoot(target) != null
            ? Path.Combine(target, fullPath[3..]) : fullPath;
    }

    private static string FromSmbLink(string link)
    {
        const string prefix = "smb://";
        const string invalid = "请输入完整的 SMB 地址，例如 smb://NAS/团队素材。";
        if (!link.StartsWith(prefix, StringComparison.OrdinalIgnoreCase) || link.Any(char.IsControl) ||
            link.IndexOfAny(['\\', '#', '?']) >= 0) throw new ArgumentException(invalid);
        var slash = link.IndexOf('/', prefix.Length);
        if (slash <= prefix.Length) throw new ArgumentException(invalid);
        var authority = link[prefix.Length..slash];
        if (authority.Contains('@')) throw new ArgumentException("请移除链接中的账号或密码，由 Windows 处理登录。");
        if (!Uri.TryCreate(prefix + authority + "/", UriKind.Absolute, out var server) ||
            server.HostNameType is not (UriHostNameType.Dns or UriHostNameType.IPv4 or UriHostNameType.IPv6))
            throw new ArgumentException(invalid);
        if (server.Port is not (-1 or 445))
            throw new ArgumentException("此连接入口使用 SMB 默认端口。请先在 Windows 中连接该共享，再选择它的系统路径。");

        var host = server.IdnHost.Trim('[', ']');
        if (server.HostNameType == UriHostNameType.IPv6)
        {
            // Windows UNC 用 s 表示 IPv6 区域编号，链接可能把编号前的百分号写成 %25。
            var scope = host.IndexOf('%');
            if (scope >= 0)
            {
                var zone = host[(scope + 1)..];
                if (zone.Length > 2 && zone.StartsWith("25", StringComparison.Ordinal)) zone = zone[2..];
                if (zone.Length == 0 || !zone.All(char.IsAsciiDigit))
                    throw new ArgumentException("请使用带数字区域编号的 IPv6 地址，或粘贴 Windows 共享路径。");
                host = host[..scope] + "s" + zone;
            }
            host = host.Replace(':', '-') + ".ipv6-literal.net";
        }
        var invalidCharacters = Path.GetInvalidFileNameChars();
        var parts = link[(slash + 1)..].TrimEnd('/').Split('/').Select(Uri.UnescapeDataString).ToArray();
        if (parts.Any(part => part is "" or "." or ".." || part.IndexOfAny(invalidCharacters) >= 0 ||
            part.EndsWith(' ') || part.EndsWith('.'))) throw new ArgumentException(invalid);
        return @"\\" + host + "\\" + string.Join("\\", parts);
    }

    internal static int ReadError(string path)
    {
        try
        {
            // 读取第一个目录项即可触发 SMB 鉴权，空目录也能通过。
            using var entries = Directory.EnumerateFileSystemEntries(path).GetEnumerator();
            _ = entries.MoveNext();
            return 0;
        }
        catch (Exception error) when (error is UnauthorizedAccessException or IOException)
        {
            return error.HResult & 0xFFFF;
        }
    }

    internal static bool NeedsCredentials(int error) => error is
        5 or 86 or 1244 or LogonFailure or 1330 or 1907;

    internal static int SignIn(nint owner, string share)
    {
        // 系统凭据窗口负责账号和密码。只连接 UNC，不分配盘符。
        var resource = new NetworkResource { Type = DiskResource, RemoteName = share };
        return WNetAddConnection3W(owner, ref resource, null, null, ConnectInteractive | ConnectPrompt);
    }

    internal static IOException ConnectionError(int error) => new(error == CredentialConflict
        ? "Windows 已使用其他账号连接这台服务器。请先在系统里切换账号，再重试。"
        : new Win32Exception(error).Message);

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct NetworkResource
    {
        public int Scope, Type, DisplayType, Usage;
        public string? LocalName, RemoteName, Comment, Provider;
    }

    [DllImport("mpr.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern int WNetAddConnection3W(nint owner, ref NetworkResource resource,
        string? password, string? username, uint flags);

    [DllImport("mpr.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern int WNetGetConnectionW(string device, StringBuilder remoteName, ref int length);
}
