using System.Collections.Concurrent;
using System.Diagnostics;
using System.Text;
using System.Text.Json.Nodes;

namespace MaterialCenter.WinUI;

public sealed class ServiceException(string message, int status) : Exception(message)
{
    public int Status { get; } = status;
}

public sealed class LibraryService : IAsyncDisposable
{
    private readonly Process process;
    private readonly ProcessJob job = new();
    private readonly ConcurrentDictionary<long, TaskCompletionSource<JsonNode>> pending = new();
    private readonly SemaphoreSlim writer = new(1);
    private readonly TaskCompletionSource ready = new(TaskCreationOptions.RunContinuationsAsynchronously);
    private long sequence;
    private bool stopped;
    public string DataDirectory { get; }

    public LibraryService(string dataDirectory)
    {
        DataDirectory = dataDirectory;
        var packaged = Path.Combine(AppContext.BaseDirectory, "service", "MaterialCenter.Service.exe");
        var start = new ProcessStartInfo
        {
            RedirectStandardInput = true, RedirectStandardOutput = true,
            RedirectStandardError = true, CreateNoWindow = true, UseShellExecute = false,
            StandardInputEncoding = new UTF8Encoding(false), StandardOutputEncoding = Encoding.UTF8,
            StandardErrorEncoding = Encoding.UTF8
        };
        if (File.Exists(packaged)) start.FileName = packaged;
        else
        {
            var root = new DirectoryInfo(AppContext.BaseDirectory);
            while (root != null && !File.Exists(Path.Combine(root.FullName, "desktop", "winui_service.py"))) root = root.Parent;
            if (root == null) throw new FileNotFoundException("缺少本机素材服务，请重新解压完整程序目录。");
            start.FileName = Path.Combine(root.FullName, ".build", "native-venv", "Scripts", "python.exe");
            start.ArgumentList.Add("-X"); start.ArgumentList.Add("utf8");
            start.ArgumentList.Add(Path.Combine(root.FullName, "desktop", "winui_service.py"));
            start.WorkingDirectory = root.FullName;
        }
        start.ArgumentList.Add("--data-dir"); start.ArgumentList.Add(dataDirectory);
        // 子进程的可用核数可能和窗口不同，媒体任务也要遵守桌面窗口的处理器预算。
        start.Environment["SUCAIYU_DESKTOP_CPU_COUNT"] = Environment.ProcessorCount.ToString(System.Globalization.CultureInfo.InvariantCulture);
        process = Process.Start(start) ?? throw new IOException("无法启动本机素材服务。");
        job.Assign(process);
        _ = ReadAsync();
        _ = process.StandardError.ReadToEndAsync();
    }

    public Task Ready => ready.Task.WaitAsync(TimeSpan.FromSeconds(30));
    private async Task ReadAsync()
    {
        try
        {
            // 在后台解析服务响应，目录大时也不给窗口线程增加解析负担。
            while (await process.StandardOutput.ReadLineAsync().ConfigureAwait(false) is { } line)
            {
                var message = JsonNode.Parse(line)!;
                if (message["ready"]?.GetValue<bool>() == true) { ready.TrySetResult(); continue; }
                if (!pending.TryRemove(message["id"]!.GetValue<long>(), out var completion)) continue;
                if (message["error"] is { } error)
                    completion.TrySetException(new ServiceException(error.ToString(), message["status"]?.GetValue<int>() ?? 500));
                else completion.TrySetResult(message["result"] ?? new JsonObject());
            }
            throw new IOException("本机素材服务已退出，请重新打开程序。");
        }
        catch (Exception error)
        {
            ready.TrySetException(error);
            foreach (var pair in pending) if (pending.TryRemove(pair.Key, out var completion)) completion.TrySetException(error);
        }
    }

    public async Task<JsonNode> CallAsync(string method, object? parameters = null, CancellationToken cancellation = default)
    {
        ObjectDisposedException.ThrowIf(stopped, this);
        cancellation.ThrowIfCancellationRequested();
        var id = Interlocked.Increment(ref sequence);
        var keepContext = MainWindow.SmokeLegacyServiceContext;
        // 在发起请求时固定参数，避免排队期间读取界面正在修改的对象。
        var request = System.Text.Json.JsonSerializer.Serialize(new { id, method, @params = parameters ?? new { } });
        var completion = new TaskCompletionSource<JsonNode>(TaskCreationOptions.RunContinuationsAsynchronously);
        pending[id] = completion;
        try
        {
            await writer.WaitAsync(cancellation).ConfigureAwait(keepContext);
            try
            {
                // 即使界面在布局或滚动，管道也能写完当前请求并释放写锁。
                await process.StandardInput.WriteLineAsync(request).ConfigureAwait(keepContext);
                await process.StandardInput.FlushAsync(cancellation).ConfigureAwait(keepContext);
            }
            finally { writer.Release(); }
            var timeout = method switch
            {
                "ai-job-run" or "assistant-run" => Timeout.InfiniteTimeSpan,
                "ai-run" => TimeSpan.FromMinutes(50),
                "playback" => TimeSpan.FromSeconds(640),
                _ => TimeSpan.FromSeconds(100)
            };
            return await completion.Task.WaitAsync(timeout, cancellation).ConfigureAwait(keepContext);
        }
        finally { pending.TryRemove(id, out _); }
    }

    internal async Task<JsonNode> PrepareDocumentPreviewAsync(MediaAsset row, CancellationToken cancellation)
    {
        var operation = row.TypeLabel is "AI" or "AIT" ? "illustrator-artboards" : "indesign-pages";
        var asset = new { id = row.Id, path = row.Path, root = row.Root, preview_identity = row.Data?["preview_identity"] };
        var result = await CallAsync($"{operation}-start", asset, cancellation);
        while (result["state"]?.ToString() == "running")
        {
            var job = result["job"]?.ToString() ?? throw new IOException("预览任务未启动");
            await Task.Delay(180, cancellation);
            result = await CallAsync($"{operation}-status", new { job }, cancellation);
        }
        if (result["state"]?.ToString() != "ready")
            throw new IOException(result["message"]?.ToString() ?? "无法生成预览");
        return await CallAsync("metadata", new
        {
            id = row.Id, path = row.Path, root = row.Root, interactive = true, readable = false
        }, cancellation);
    }

    public Task<JsonNode> ActionAsync(string action, object? body = null)
    {
        var values = body == null ? new JsonObject() : System.Text.Json.JsonSerializer.SerializeToNode(body)!.AsObject();
        values["action"] = action;
        return CallAsync("action", values);
    }

    public async ValueTask DisposeAsync()
    {
        if (stopped) return;
        stopped = true;
        using var deadline = new CancellationTokenSource(TimeSpan.FromMilliseconds(800));
        try
        {
            await writer.WaitAsync(deadline.Token);
            try
            {
                await process.StandardInput.WriteLineAsync("{\"method\":\"shutdown\"}".AsMemory(), deadline.Token);
                await process.StandardInput.FlushAsync(deadline.Token);
            }
            finally { writer.Release(); }
            await process.WaitForExitAsync(deadline.Token);
        }
        catch (OperationCanceledException) { }
        catch (IOException) { }
        // 关闭作业句柄会终止超时的服务及其子进程。
        finally { job.Dispose(); process.Dispose(); }
    }
}
