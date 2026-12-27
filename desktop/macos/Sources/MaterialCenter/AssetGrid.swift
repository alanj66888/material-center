import AppKit
import ImageIO
import SwiftUI

@MainActor
final class PosterStore {
    private let images = NSCache<NSString, NSImage>()
    private let diskQueue = OperationQueue()
    private let coldReadLimit: Int
    private var diskLoads: [String: Task<Void, Never>] = [:]
    private var loading: Set<String> = []
    private var latestFailure: [String: Date] = [:]

    init() {
        let system = ProcessInfo.processInfo
        let memoryMiB = Int(system.physicalMemory / 1_048_576)
        images.countLimit = 768
        images.totalCostLimit = min(192, max(48, memoryMiB / 64)) * 1_048_576
        diskQueue.maxConcurrentOperationCount = min(8, max(2, system.activeProcessorCount / 2))
        coldReadLimit = min(6, max(2, system.activeProcessorCount))
    }

    private func assetKey(_ asset: Asset) -> String {
        asset.posterKey ?? "\(asset.path):\(asset.modified ?? 0):\(asset.size ?? 0)"
    }

    func memoryPoster(_ asset: Asset) -> NSImage? {
        images.object(forKey: assetKey(asset) as NSString)
    }

    func cachedPoster(_ asset: Asset, service: LibraryService, prefetch: Bool = false) async -> NSImage? {
        let key = assetKey(asset)
        if let cached = images.object(forKey: key as NSString) { return cached }
        let directories = service.cachedPosterDirectories(for: asset.posterKey)
        guard !Task.isCancelled, !directories.isEmpty else { return nil }
        if let pending = diskLoads[key] {
            await pending.value
        } else {
            // 本机封面使用独立队列，滚动到已缓存素材时不用等待 NAS 缩略图。
            let task = Task {
                defer { diskLoads.removeValue(forKey: key) }
                let thumbnail: CGImage? = await withCheckedContinuation { continuation in
                    let operation = BlockOperation {
                        continuation.resume(returning: Self.decodeCached(directories))
                    }
                    operation.queuePriority = prefetch ? .low : .high
                    diskQueue.addOperation(operation)
                }
                if let thumbnail { _ = remember(thumbnail, for: key) }
            }
            diskLoads[key] = task
            await task.value
        }
        return images.object(forKey: key as NSString)
    }

    func asset(_ asset: Asset, service: LibraryService, offline: Bool,
               authorize: (@MainActor () async -> Bool)? = nil) async -> NSImage? {
        if let cached = await cachedPoster(asset, service: service) { return cached }
        return await image(assetKey(asset)) {
            if !offline, let authorize, !(await authorize()) { throw CancellationError() }
            var query = asset.identity
            query["grid"] = true
            query["cached_only"] = offline
            let poster: MediaPath = try await service.call("poster", query)
            return poster.url
        }
    }

    func folder(_ folder: CatalogFolder, source: String, service: LibraryService) async -> NSImage? {
        await image("folder:\(source):\(folder.folder):\(folder.count)") {
            let response: [String?] = try await service.call("folder-covers", [
                "folders": [["source": source, "folder": folder.folder]]
            ])
            return response.first.flatMap { $0 }.map { URL(fileURLWithPath: $0) }
        }
    }

    private func image(_ key: String, source: @MainActor () async throws -> URL?) async -> NSImage? {
        while !Task.isCancelled && (loading.count >= coldReadLimit || loading.contains(key)) {
            if let cached = images.object(forKey: key as NSString) { return cached }
            try? await Task.sleep(for: .milliseconds(30))
        }
        guard !Task.isCancelled else { return nil }
        if let cached = images.object(forKey: key as NSString) { return cached }
        if let failure = latestFailure[key], Date().timeIntervalSince(failure) < 5 { return nil }
        loading.insert(key)
        defer { loading.remove(key) }
        for attempt in 0..<4 {
            guard !Task.isCancelled else { return nil }
            do {
                if let url = try await source(), !Task.isCancelled,
                   let thumbnail = await Task.detached(priority: .utility, operation: { Self.decode(url) }).value {
                    return remember(thumbnail, for: key)
                }
                break
            } catch let error as LibraryError where error.status == 429 {
                // 滚动取消和服务忙都是暂时状态，不能记为缺少封面。
                guard attempt < 3 else { return nil }
                try? await Task.sleep(for: .milliseconds(35 * (attempt + 1)))
            } catch is CancellationError {
                return nil
            } catch {
                break
            }
        }
        guard !Task.isCancelled else { return nil }
        latestFailure[key] = Date()
        if latestFailure.count > 512 {
            latestFailure = latestFailure.filter { Date().timeIntervalSince($0.value) < 5 }
        }
        return nil
    }

    private func remember(_ thumbnail: CGImage, for key: String) -> NSImage {
        let image = NSImage(cgImage: thumbnail, size: .zero)
        images.setObject(image, forKey: key as NSString, cost: thumbnail.bytesPerRow * thumbnail.height)
        return image
    }

    nonisolated private static func decodeCached(_ directories: [URL]) -> CGImage? {
        for directory in directories {
            guard let image = decode(directory.appendingPathComponent("poster.jpg")) else { continue }
            // 与素材服务共用缓存回收时间，每分钟最多更新一次。
            let now = Date()
            if let modified = try? directory.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate,
               now.timeIntervalSince(modified) >= 60 {
                try? FileManager.default.setAttributes([.modificationDate: now], ofItemAtPath: directory.path)
            }
            return image
        }
        return nil
    }

    nonisolated private static func decode(_ url: URL) -> CGImage? {
        guard let input = CGImageSourceCreateWithURL(url as CFURL, nil) else { return nil }
        let options: CFDictionary = [
            kCGImageSourceCreateThumbnailFromImageAlways: true,
            kCGImageSourceCreateThumbnailWithTransform: true,
            kCGImageSourceThumbnailMaxPixelSize: 480,
        ] as CFDictionary
        return CGImageSourceCreateThumbnailAtIndex(input, 0, options)
    }
}

final class AssetCollection: NSCollectionView {
    var openItem: ((IndexPath) -> Void)?
    var doubleClickItem: ((IndexPath) -> Void)?
    var selectedMenu: ((IndexPath) -> NSMenu?)?
    var deleteSelection: (() -> Void)?

    override func mouseDown(with event: NSEvent) {
        super.mouseDown(with: event)
        if event.clickCount == 2, let path = indexPathForItem(at: convert(event.locationInWindow, from: nil)) {
            doubleClickItem?(path)
        }
    }

    override func keyDown(with event: NSEvent) {
        if event.keyCode == 36, let selected = selectionIndexPaths.first {
            openItem?(selected)
        } else if event.keyCode == 51 && event.modifierFlags.contains(.command) {
            deleteSelection?()
        } else {
            super.keyDown(with: event)
        }
    }

    override func menu(for event: NSEvent) -> NSMenu? {
        guard let path = indexPathForItem(at: convert(event.locationInWindow, from: nil)) else { return nil }
        return selectedMenu?(path)
    }
}

final class HoverImageView: NSImageView {
    var moved: ((Int) -> Void)?
    var exited: (() -> Void)?
    private var area: NSTrackingArea?

    override func updateTrackingAreas() {
        if let area { removeTrackingArea(area) }
        let replacement = NSTrackingArea(rect: .zero, options: [.mouseMoved, .mouseEnteredAndExited, .activeInKeyWindow, .inVisibleRect],
                                         owner: self, userInfo: nil)
        addTrackingArea(replacement)
        area = replacement
        super.updateTrackingAreas()
    }

    override func mouseMoved(with event: NSEvent) {
        let point = convert(event.locationInWindow, from: nil)
        if bounds.width > 0 { moved?(Int(max(0, min(80, point.x * 80 / bounds.width)))) }
    }

    override func mouseExited(with event: NSEvent) { exited?() }
}

final class AssetTile: NSCollectionViewItem {
    static let reuse = NSUserInterfaceItemIdentifier("MaterialCenter.Asset")
    private let poster = HoverImageView()
    private let nameLabel = NSTextField(labelWithString: "")
    private let detail = NSTextField(labelWithString: "")
    private var request: Task<Void, Never>?
    private var hover: Task<Void, Never>?
    private var hoverPosition: Int?
    private var cover: NSImage?
    private var hasResolvedPoster = false
    private var representedKey = ""

    override func loadView() {
        view = NSView()
        view.wantsLayer = true
        view.layer?.cornerRadius = 8
        poster.imageScaling = .scaleProportionallyUpOrDown
        poster.symbolConfiguration = NSImage.SymbolConfiguration(pointSize: 26, weight: .regular)
        poster.contentTintColor = .secondaryLabelColor
        poster.wantsLayer = true
        poster.layer?.cornerRadius = 6
        poster.layer?.masksToBounds = true
        nameLabel.lineBreakMode = .byTruncatingMiddle
        nameLabel.maximumNumberOfLines = 1
        nameLabel.font = .systemFont(ofSize: NSFont.smallSystemFontSize, weight: .medium)
        detail.lineBreakMode = .byTruncatingTail
        detail.maximumNumberOfLines = 1
        detail.font = .systemFont(ofSize: NSFont.smallSystemFontSize)
        detail.textColor = .secondaryLabelColor
        for child in [poster, nameLabel, detail] {
            child.translatesAutoresizingMaskIntoConstraints = false
            view.addSubview(child)
        }
        NSLayoutConstraint.activate([
            poster.topAnchor.constraint(equalTo: view.topAnchor, constant: 5),
            poster.leadingAnchor.constraint(equalTo: view.leadingAnchor, constant: 5),
            poster.trailingAnchor.constraint(equalTo: view.trailingAnchor, constant: -5),
            nameLabel.topAnchor.constraint(equalTo: poster.bottomAnchor, constant: 5),
            nameLabel.leadingAnchor.constraint(equalTo: poster.leadingAnchor),
            nameLabel.trailingAnchor.constraint(equalTo: poster.trailingAnchor),
            detail.topAnchor.constraint(equalTo: nameLabel.bottomAnchor, constant: 2),
            detail.leadingAnchor.constraint(equalTo: nameLabel.leadingAnchor),
            detail.trailingAnchor.constraint(equalTo: nameLabel.trailingAnchor),
            detail.bottomAnchor.constraint(equalTo: view.bottomAnchor, constant: -5),
        ])
        updateAppearance()
    }

    override var isSelected: Bool { didSet { updateAppearance() } }
    override func prepareForReuse() {
        super.prepareForReuse()
        stopLoading()
        poster.moved = nil
        poster.exited = nil
        representedKey = ""
    }

    func display(key: String, name: String, summary: String, symbol: String, cached: NSImage? = nil,
                 load: (@MainActor () async -> NSImage?)? = nil) {
        _ = view
        if nameLabel.stringValue != name {
            nameLabel.stringValue = name
            view.setAccessibilityLabel(name)
        }
        if detail.stringValue != summary { detail.stringValue = summary }
        // 标签或详情文字变化时保留同一素材的封面和进行中的读取。
        if representedKey == key {
            if let cached {
                if cover !== cached { setPoster(cached) }
            } else if request == nil, !hasResolvedPoster, let load {
                loadPoster(key, load: load)
            }
            return
        }
        stopLoading()
        representedKey = key
        poster.moved = nil
        poster.exited = nil
        cover = cached ?? NSImage(systemSymbolName: symbol, accessibilityDescription: nil)
        hasResolvedPoster = cached != nil
        poster.image = cover
        if cached == nil, let load { loadPoster(key, load: load) }
    }

    private func setPoster(_ image: NSImage) {
        cover = image
        hasResolvedPoster = true
        if hoverPosition == nil { poster.image = image }
    }

    private func loadPoster(_ key: String, load: @escaping @MainActor () async -> NSImage?) {
        request = Task { [weak self] in
            let image = await load()
            guard !Task.isCancelled, let self, representedKey == key else { return }
            request = nil
            if let image { setPoster(image) }
        }
    }

    func stopLoading() {
        request?.cancel()
        request = nil
        hover?.cancel()
        hover = nil
        hoverPosition = nil
        poster.image = cover
    }

    func enableHover(for asset: Asset, service: LibraryService) {
        poster.moved = { [weak self] position in
            guard let self, hoverPosition != position else { return }
            let initial = hoverPosition == nil
            let key = representedKey
            hoverPosition = position
            hover?.cancel()
            hover = Task { [weak self] in
                do {
                    if initial {
                        let _: Acknowledgement = try await service.call("hover_focus", ["ids": [asset.id]])
                    }
                    try await Task.sleep(for: .milliseconds(80))
                    let reply: MediaPath = try await service.call("hover_frame", asset.identity.merging(["position": position]) { _, new in new })
                    guard let url = reply.url else { return }
                    let image = await Task.detached(priority: .utility) {
                        CGImageSourceCreateWithURL(url as CFURL, nil).flatMap { CGImageSourceCreateImageAtIndex($0, 0, nil) }
                    }.value
                    guard !Task.isCancelled, let self, self.representedKey == key,
                          self.hoverPosition == position else { return }
                    if let image { self.poster.image = NSImage(cgImage: image, size: .zero) }
                } catch { return }
            }
        }
        poster.exited = { [weak self] in
            guard let self else { return }
            hover?.cancel()
            hover = nil
            hoverPosition = nil
            poster.image = cover
        }
    }

    private func updateAppearance() {
        guard isViewLoaded else { return }
        view.layer?.backgroundColor = (isSelected ? NSColor.selectedContentBackgroundColor.withAlphaComponent(0.24) : .clear).cgColor
        poster.layer?.backgroundColor = NSColor.controlBackgroundColor.cgColor
    }
}

struct AssetGrid: NSViewRepresentable {
    @ObservedObject var model: LibraryModel
    let confirmTrash: ([Asset]) -> Void
    let rename: (Asset) -> Void
    let quickLook: (Asset, Int) -> Void

    func makeCoordinator() -> Coordinator { Coordinator(self) }

    func makeNSView(context: Context) -> NSScrollView {
        let scroll = NSScrollView()
        scroll.drawsBackground = false
        scroll.hasVerticalScroller = true
        scroll.autohidesScrollers = true
        let layout = NSCollectionViewFlowLayout()
        layout.minimumInteritemSpacing = 8
        layout.minimumLineSpacing = 8
        layout.sectionInset = NSEdgeInsets(top: 10, left: 10, bottom: 12, right: 10)
        let view = AssetCollection()
        view.collectionViewLayout = layout
        view.backgroundColors = [.clear]
        view.isSelectable = true
        view.allowsMultipleSelection = true
        view.autoresizingMask = [.width]
        view.register(AssetTile.self, forItemWithIdentifier: AssetTile.reuse)
        view.dataSource = context.coordinator
        view.delegate = context.coordinator
        view.setDraggingSourceOperationMask(.copy, forLocal: false)
        scroll.documentView = view
        context.coordinator.attach(scroll, view: view)
        return scroll
    }

    func updateNSView(_ nsView: NSScrollView, context: Context) {
        context.coordinator.parent = self
        context.coordinator.update()
    }

    static func dismantleNSView(_ nsView: NSScrollView, coordinator: Coordinator) {
        coordinator.stop()
    }

    @MainActor
    final class Coordinator: NSObject, NSCollectionViewDataSource, NSCollectionViewDelegateFlowLayout {
        var parent: AssetGrid
        private let posters = PosterStore()
        private weak var view: AssetCollection?
        private var scrollToken: NSObjectProtocol?
        private var lastView: UUID?
        private var lastVisual = ""
        private var lastPage = -1
        private var latestFolders: [CatalogFolder] = []
        private var lastWidth: CGFloat = 0
        private var syncing = false
        private var visibilityQueued = false
        private var posterPrefetch: Task<Void, Never>?
        private var lastPosterWindow: PosterWindow?

        private struct PosterWindow: Equatable {
            let view: UUID
            let pageChange: Int
            let first: Int
            let last: Int
        }

        init(_ parent: AssetGrid) { self.parent = parent }

        func attach(_ scroll: NSScrollView, view: AssetCollection) {
            self.view = view
            scroll.contentView.postsBoundsChangedNotifications = true
            scrollToken = NotificationCenter.default.addObserver(forName: NSView.boundsDidChangeNotification,
                object: scroll.contentView, queue: .main) { [weak self] _ in
                    Task { @MainActor [weak self] in self?.queueVisible() }
                }
            view.openItem = { [weak self] in self?.open($0) }
            view.doubleClickItem = { [weak self] path in
                guard let self else { return }
                if path.section == 0 {
                    open(path)
                } else if path.section == 1, let asset = parent.model.asset(at: path.item) {
                    parent.quickLook(asset, path.item)
                }
            }
            view.selectedMenu = { [weak self] in self?.contextMenu($0) }
            view.deleteSelection = { [weak self] in
                guard let self else { return }
                parent.confirmTrash(parent.model.selected)
            }
        }

        func stop() {
            if let scrollToken { NotificationCenter.default.removeObserver(scrollToken) }
            scrollToken = nil
            posterPrefetch?.cancel()
            posterPrefetch = nil
            lastPosterWindow = nil
        }

        func update() {
            guard let view else { return }
            let model = parent.model
            let preferences = model.preferences
            let visual = "\(preferences.thumbnailSize):\(preferences.showList):\(preferences.showType):\(preferences.showTags)"
            if lastView != model.viewID || latestFolders != model.folders || visual != lastVisual {
                lastView = model.viewID
                lastVisual = visual
                latestFolders = model.folders
                lastPage = model.changedPages
                let first = model.first
                let selected = Set(model.selected.map(\.id))
                syncing = true
                view.collectionViewLayout?.invalidateLayout()
                view.reloadData()
                DispatchQueue.main.async { [weak self, weak view] in
                    guard let self, let view, lastView == model.viewID else { return }
                    defer { syncing = false; queueVisible() }
                    if first > 0 && first < model.total {
                        view.scrollToItems(at: [IndexPath(item: first, section: 1)], scrollPosition: .top)
                    }
                    let matches = Set(view.indexPathsForVisibleItems().filter {
                        $0.section == 1 && model.asset(at: $0.item).map { selected.contains($0.id) } == true
                    })
                    if !matches.isEmpty { view.selectItems(at: matches, scrollPosition: []) }
                }
            } else if lastPage != model.changedPages {
                lastPage = model.changedPages
                for path in view.indexPathsForVisibleItems() where path.section == 1 {
                    if let tile = view.item(at: path) as? AssetTile { display(tile, at: path) }
                }
                queueVisible()
            }
        }

        func numberOfSections(in collectionView: NSCollectionView) -> Int { 2 }
        func collectionView(_ collectionView: NSCollectionView, numberOfItemsInSection section: Int) -> Int {
            section == 0 ? parent.model.folders.count : parent.model.total
        }

        func collectionView(_ collectionView: NSCollectionView, layout collectionViewLayout: NSCollectionViewLayout,
                            sizeForItemAt indexPath: IndexPath) -> NSSize {
            let width = max(120, collectionView.enclosingScrollView?.contentSize.width ?? collectionView.bounds.width)
            if parent.model.preferences.showList && indexPath.section == 1 {
                return NSSize(width: max(100, width - 22), height: 64)
            }
            let desired = CGFloat(parent.model.preferences.thumbnailSize)
            let columns = max(1, floor((width - 12) / (desired + 8)))
            let cell = floor((width - 20 - (columns - 1) * 8) / columns)
            return NSSize(width: cell, height: min(240, cell * 0.72 + 36))
        }

        func collectionView(_ collectionView: NSCollectionView, itemForRepresentedObjectAt path: IndexPath) -> NSCollectionViewItem {
            let item = collectionView.makeItem(withIdentifier: AssetTile.reuse, for: path)
            if let tile = item as? AssetTile { display(tile, at: path) }
            return item
        }

        func collectionView(_ collectionView: NSCollectionView, willDisplay item: NSCollectionViewItem,
                            forRepresentedObjectAt indexPath: IndexPath) {
            if let tile = item as? AssetTile { display(tile, at: indexPath) }
            queueVisible()
        }

        func collectionView(_ collectionView: NSCollectionView, didEndDisplaying item: NSCollectionViewItem,
                            forRepresentedObjectAt indexPath: IndexPath) {
            (item as? AssetTile)?.stopLoading()
        }

        private func queueVisible() {
            guard !visibilityQueued else { return }
            visibilityQueued = true
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                visibilityQueued = false
                guard !syncing, let view else { return }
                let width = view.enclosingScrollView?.contentSize.width ?? view.bounds.width
                if abs(lastWidth - width) > 1 {
                    lastWidth = width
                    view.collectionViewLayout?.invalidateLayout()
                }
                let indices = view.indexPathsForVisibleItems().filter { $0.section == 1 }.map(\.item)
                if let first = indices.min(), let last = indices.max() {
                    parent.model.visible(first: first, last: last)
                    prefetchCachedPosters(first: first, last: last)
                } else if lastPosterWindow != nil {
                    parent.model.clearThumbnailFocus()
                    posterPrefetch?.cancel()
                    lastPosterWindow = nil
                }
            }
        }

        private func prefetchCachedPosters(first: Int, last: Int) {
            let model = parent.model
            let window = PosterWindow(view: model.viewID, pageChange: model.changedPages, first: first, last: last)
            guard lastPosterWindow != window, let service = model.service else { return }
            let movingUp = lastPosterWindow.map { window.view == $0.view && first < $0.first } ?? false
            lastPosterWindow = window
            posterPrefetch?.cancel()
            posterPrefetch = Task { [posters] in
                try? await Task.sleep(for: .milliseconds(60))
                guard !Task.isCancelled, model.viewID == window.view else { return }
                let ahead = min(18, max(6, last - first + 1))
                let before = max(0, first - (movingUp ? ahead : 6))..<first
                let after = (last + 1)..<max(last + 1, min(model.total, last + 1 + (movingUp ? 6 : ahead)))
                let assets = (Array(before) + Array(after)).compactMap { model.asset(at: $0) }
                await withTaskGroup(of: Void.self) { group in
                    for asset in assets {
                        group.addTask { _ = await posters.cachedPoster(asset, service: service, prefetch: true) }
                    }
                }
            }
        }

        private func display(_ tile: AssetTile, at path: IndexPath) {
            let model = parent.model
            guard let service = model.service else { return }
            if path.section == 0, model.folders.indices.contains(path.item), let root = model.currentLibrary {
                let folder = model.folders[path.item]
                tile.display(key: "\(folder.id):\(folder.count)", name: folder.name, summary: "\(folder.count.formatted()) 项", symbol: "folder") { [posters] in
                    await posters.folder(folder, source: root.path, service: service)
                }
            } else if let asset = model.asset(at: path.item) {
                let preferences = model.preferences
                let info = [asset.duplicateGroup.map { "重复组 \($0)" } ?? "", preferences.showType ? asset.ext.uppercased() : "",
                            preferences.showTags ? asset.tags ?? "" : ""]
                    .filter { !$0.isEmpty }.joined(separator: " · ")
                let symbol = switch asset.kind {
                case "video": "film"
                case "image": "photo"
                case "audio": "waveform"
                case "font": "textformat"
                default: "doc"
                }
                let offline = model.catalog?.roots.first(where: { $0.id == asset.root })?.available == false
                let origin = model.viewID
                tile.display(key: asset.posterKey ?? "\(asset.id):\(asset.modified ?? 0):\(asset.size ?? 0)", name: asset.name,
                             summary: info, symbol: symbol, cached: posters.memoryPoster(asset)) { [posters] in
                    await posters.asset(asset, service: service, offline: offline) {
                        await model.awaitThumbnailFocus(asset.id, in: origin)
                    }
                }
                if asset.kind == "video" && !offline { tile.enableHover(for: asset, service: service) }
            } else {
                tile.display(key: "placeholder:\(path.item)", name: "", summary: "", symbol: "doc")
            }
        }

        func collectionView(_ collectionView: NSCollectionView, didSelectItemsAt indexPaths: Set<IndexPath>) { syncSelection() }
        func collectionView(_ collectionView: NSCollectionView, didDeselectItemsAt indexPaths: Set<IndexPath>) { syncSelection() }

        private func syncSelection() {
            guard !syncing, let view else { return }
            let selected = view.selectionIndexPaths.sorted { $0.section == $1.section ? $0.item < $1.item : $0.section < $1.section }
            let assets = selected.filter { $0.section == 1 }.compactMap { parent.model.asset(at: $0.item) }
            let folder = selected.first.flatMap { path in
                path.section == 0 && parent.model.folders.indices.contains(path.item) ? parent.model.folders[path.item] : nil
            }
            parent.model.select(assets: assets, folder: folder)
        }

        func collectionView(_ collectionView: NSCollectionView, pasteboardWriterForItemAt indexPath: IndexPath) -> NSPasteboardWriting? {
            guard indexPath.section == 1, let asset = parent.model.asset(at: indexPath.item) else { return nil }
            return URL(fileURLWithPath: asset.path) as NSURL
        }

        private func open(_ path: IndexPath) {
            if path.section == 0 && parent.model.folders.indices.contains(path.item) {
                let folder = parent.model.folders[path.item]
                parent.model.openFolder(root: folder.root, folder: folder.folder)
            } else if let asset = parent.model.asset(at: path.item) {
                NSWorkspace.shared.open(URL(fileURLWithPath: asset.path))
            }
        }

        private func contextMenu(_ path: IndexPath) -> NSMenu? {
            let menu = NSMenu()
            if path.section == 0 {
                guard parent.model.folders.indices.contains(path.item) else { return nil }
                let folder = parent.model.folders[path.item]
                add(menu, "打开文件夹") { [weak self] in self?.open(path) }
                if let root = parent.model.currentLibrary {
                    add(menu, "在 Finder 中显示") {
                        NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: root.path).appendingPathComponent(folder.folder)])
                    }
                }
                return menu
            }
            guard let item = parent.model.asset(at: path.item) else { return nil }
            let selected = parent.model.selected
            let batch = selected.contains(where: { $0.id == item.id }) ? selected : [item]
            add(menu, "打开原文件") { [weak self] in self?.open(path) }
            add(menu, "快速预览") { [weak self] in self?.parent.quickLook(item, path.item) }
            add(menu, "在 Finder 中显示") { NSWorkspace.shared.activateFileViewerSelecting(batch.map { URL(fileURLWithPath: $0.path) }) }
            add(menu, "复制路径") {
                NSPasteboard.general.clearContents()
                NSPasteboard.general.setString(batch.map(\.path).joined(separator: "\n"), forType: .string)
            }
            if batch.count == 1 { add(menu, "重命名…") { [weak self] in self?.parent.rename(item) } }
            let rating = NSMenu()
            for score in 0...5 {
                add(rating, score == 0 ? "清除评分" : String(repeating: "★", count: score)) { [weak self] in
                    guard let model = self?.parent.model else { return }
                    Task { await model.edit("rating", assets: batch, values: ["rating": score]) }
                }
            }
            let ratingItem = NSMenuItem(title: "评分", action: nil, keyEquivalent: "")
            ratingItem.submenu = rating
            menu.addItem(ratingItem)
            menu.addItem(.separator())
            add(menu, "移入素材回收站…") { [weak self] in self?.parent.confirmTrash(batch) }
            return menu
        }

        private func add(_ menu: NSMenu, _ title: String, _ action: @escaping () -> Void) {
            let item = NSMenuItem(title: title, action: #selector(invoke(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = action
            menu.addItem(item)
        }

        @objc private func invoke(_ item: NSMenuItem) { (item.representedObject as? () -> Void)?() }
    }
}
