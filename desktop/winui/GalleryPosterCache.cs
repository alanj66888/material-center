namespace MaterialCenter.WinUI;

internal sealed class GalleryPosterCache
{
    private sealed class Entry(string key, GalleryPoster poster)
    {
        public string Key { get; } = key;
        public GalleryPoster Poster { get; set; } = poster;
        public List<WeakReference<MediaAsset>> Rows { get; } = [];
    }

    private readonly Dictionary<string, LinkedListNode<Entry>> entries = new(StringComparer.Ordinal);
    private readonly LinkedList<Entry> order = [];

    public int Count => entries.Count;
    public long PixelBytes { get; private set; }

    public bool TryUse(MediaAsset row, int minimumWidth = 0)
    {
        if (!entries.TryGetValue(row.CacheKey, out var node) || node.Value.Poster.PixelBytes == 0 ||
            node.Value.Poster.Width < minimumWidth) return false;
        Attach(node, row);
        return true;
    }

    public void Remember(string key, MediaAsset row, GalleryPoster poster)
    {
        if (!entries.TryGetValue(key, out var node))
        {
            node = new LinkedListNode<Entry>(new(key, poster));
            entries.Add(key, node);
            order.AddLast(node);
            PixelBytes += poster.PixelBytes;
        }
        else if (node.Value.Poster.PixelBytes == 0 || node.Value.Poster.Width < poster.Width)
        {
            var entry = node.Value;
            var previous = entry.Poster;
            entry.Poster = poster;
            PixelBytes += poster.PixelBytes - previous.PixelBytes;
            UpdateRows(entry, previous, poster);
        }
        Attach(node, row);
    }

    private void Attach(LinkedListNode<Entry> node, MediaAsset row)
    {
        if (node != order.Last)
        {
            order.Remove(node);
            order.AddLast(node);
        }
        var entry = node.Value;
        if (ReferenceEquals(row.GalleryThumbnail, entry.Poster)) return;
        entry.Rows.RemoveAll(reference => !reference.TryGetTarget(out var owner) ||
            !ReferenceEquals(owner.GalleryThumbnail, entry.Poster));
        entry.Rows.Add(new(row));
        row.GalleryThumbnail = entry.Poster;
    }

    private static void UpdateRows(Entry entry, GalleryPoster previous, GalleryPoster? replacement)
    {
        // 只更新实际引用该位图的卡片。已淘汰的索引页无需由缓存保活。
        for (var i = entry.Rows.Count - 1; i >= 0; i--)
        {
            if (entry.Rows[i].TryGetTarget(out var row) && ReferenceEquals(row.GalleryThumbnail, previous))
                row.GalleryThumbnail = row.CacheKey == entry.Key ? replacement : null;
            else
                entry.Rows.RemoveAt(i);
        }
    }

    public void Remove(string key)
    {
        if (!entries.Remove(key, out var node)) return;
        order.Remove(node);
        PixelBytes -= node.Value.Poster.PixelBytes;
        UpdateRows(node.Value, node.Value.Poster, null);
    }

    public void Clear()
    {
        while (order.First is { } node) Remove(node.Value.Key);
    }

    public void Trim(int limit, long byteBudget, string? selectedKey, Func<MediaAsset, bool> isVisible)
    {
        var node = order.First;
        while (node != null && (Count > limit || PixelBytes > byteBudget))
        {
            var entry = node.Value;
            node = node.Next;
            if (entry.Key == selectedKey || entry.Rows.Exists(reference =>
                reference.TryGetTarget(out var row) && ReferenceEquals(row.GalleryThumbnail, entry.Poster) && isVisible(row)))
                continue;
            Remove(entry.Key);
        }
    }
}
