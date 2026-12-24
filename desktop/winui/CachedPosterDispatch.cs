using System.Collections.Concurrent;
using System.Diagnostics;
using System.Runtime.CompilerServices;
using Microsoft.UI.Dispatching;

namespace MaterialCenter.WinUI;

internal sealed class CachedPosterDispatch(DispatcherQueue dispatcher)
{
    private readonly ConcurrentQueue<Action> completions = new();
    private int queued;

    internal Completion<T> Batch<T>(Task<T> decoded) => new(decoded, this);

    private void Enqueue(Action continuation)
    {
        completions.Enqueue(continuation);
        Schedule();
    }

    private void Schedule()
    {
        if (Interlocked.Exchange(ref queued, 1) != 0) return;
        if (dispatcher.TryEnqueue(Drain)) return;
        completions.Clear();
        Interlocked.Exchange(ref queued, 0);
    }

    private void Drain()
    {
        var started = Stopwatch.GetTimestamp();
        try
        {
            // 给滚动、布局和输入留出界面线程时间。
            for (var count = 0; count < 8 && completions.TryDequeue(out var apply); count++)
            {
                apply();
                if (Stopwatch.GetElapsedTime(started).TotalMilliseconds >= 3) break;
            }
        }
        finally
        {
            Interlocked.Exchange(ref queued, 0);
            if (!completions.IsEmpty) Schedule();
        }
    }

    internal readonly struct Completion<T>(Task<T> decoded, CachedPosterDispatch owner) : INotifyCompletion
    {
        public Completion<T> GetAwaiter() => this;
        public bool IsCompleted => decoded.IsCompleted;
        public T GetResult() => decoded.GetAwaiter().GetResult();

        public void OnCompleted(Action continuation)
        {
            var dispatch = owner;
            decoded.ConfigureAwait(false).GetAwaiter().OnCompleted(() => dispatch.Enqueue(continuation));
        }
    }
}
