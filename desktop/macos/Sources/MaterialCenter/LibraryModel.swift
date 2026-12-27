import AppKit
import SwiftUI

@MainActor
final class LibraryModel: ObservableObject {
    static let pageSize = 160
    @Published private(set) var catalog: Catalog?
    @Published private(set) var branches: [Int: [FolderBranch]] = [:]
    @Published private(set) var expandedFolders: [Int: Set<String>] = [:]
    @Published private var paneHeights: [String: Double] = [:]
    @Published private(set) var tabs: [LibraryTab] = []
    @Published private(set) var active: UUID?
    @Published var pinned: [SavedView] = []
    @Published var smart: [SavedView] = []
    @Published var preferences = Preferences()
    @Published var route = Route()
    @Published private(set) var folders: [CatalogFolder] = []
    @Published private(set) var selected: [Asset] = []
    @Published private(set) var highlightedFolder: CatalogFolder?
    @Published private(set) var total = 0
    @Published private(set) var byteCount: Int64 = 0
    @Published private(set) var first = 0
    @Published private(set) var viewID = UUID()
    @Published private(set) var changedPages = 0
    @Published private(set) var trash: [RecycledAsset] = []
    @Published var assistantSearchReference: AssistantSearchReference?
    @Published var busy = false
    @Published var status = ""
    @Published var issue: String?

    private(set) var service: LibraryService?
    private var lastRoot: Int?
    private var pages: [Int: [Asset]] = [:]
    private var inFlight: [Int: Task<CatalogPage?, Never>] = [:]
    private var loadedOrder: [Int] = []
    private var assetRevision: String?
    private var structureRevision: String?
    private var loadedRoute: Route?
    private var refreshTask: Task<Void, Never>?
    private var refreshSequence = 0
    private var saveTask: Task<Void, Never>?
    private var history: [Route] = []
    private var historyIndex = -1
    private var lastScroll = Date.distantPast
    private var visibleAssetIDs: [Int] = []
    private var focusedAssetIDs: [Int] = []
    private var focusRevision = 0
    private var focusTask: Task<Bool, Never>?
    private var attemptedReconnect: Set<Int> = []
    private var tagDrafts: [String: TagDraft] = [:]

    var currentLibrary: Library? { catalog?.roots.first { $0.id == route.root } }
    var activeTab: LibraryTab? { tabs.first { $0.id == active } }
    var selection: Asset? { selected.first }
    var canBack: Bool { historyIndex > 0 }
    var canForward: Bool { historyIndex + 1 < history.count }
    var canUp: Bool { route.mode == "folder" && !route.folder.isEmpty }
    var searchPending: Bool { route.hasSearch && loadedRoute != route && status.isEmpty }
    var canReferenceSearch: Bool { route.hasSearch && route.mode != "trash" && loadedRoute == route && total > 0 }
    var availableSearchScopes: [CatalogSearchScope] {
        guard route.mode == "folder", currentLibrary != nil else { return [.view] }
        var scopes: [CatalogSearchScope] = [.view]
        if !route.recursive || route.currentSearchScope == .subfolders { scopes.append(.subfolders) }
        if !route.folder.isEmpty || route.currentSearchScope == .library { scopes.append(.library) }
        scopes.append(.all)
        return scopes
    }
    var contents: String {
        route.mode == "assistant" ? (route.assistantQuery?["duplicate_scan"] != nil ? "重复素材" : "AI 搜索结果") :
        route.mode == "folder" ? (folders.first { $0.folder == route.folder }?.name ??
            (route.folder.split(separator: "/").last.map(String.init) ?? currentLibrary?.name ?? "素材库")) :
            route.mode == "tag" ? route.folder : Self.views.first { $0.mode == route.mode }?.name ?? "全部素材"
    }
    static let views: [(mode: String, name: String, image: String)] = [
        ("all", "全部素材", "square.grid.2x2"), ("favorite", "收藏", "star"),
        ("image", "图片素材", "photo"), ("video", "视频素材", "film"), ("audio", "音频素材", "waveform"),
        ("trash", "素材回收站", "trash"),
    ]

    func start(dataDirectory: URL? = nil) async throws {
        guard service == nil else { return }
        let connection = try LibraryService(dataDirectory: dataDirectory)
        service = connection
        do {
            let workspaceLoad = Task<WorkspaceState, Error> { try await connection.call("workspace") }
            defer { workspaceLoad.cancel() }
            // 先用摘要恢复视图，素材页到达后再读取目录树。
            let snapshot: Catalog = try await connection.call("catalog", ["include_directories": false])
            let workspace = try await workspaceLoad.value
            catalog = snapshot
            preferences = workspace.preferences ?? Preferences()
            if workspace.preferences == nil {
                preferences.endpoint = workspace.organizerEndpoint ?? ""
                preferences.model = workspace.organizerModel ?? ""
                preferences.budget = workspace.organizerLimit ?? 20
                preferences.team = workspace.organizerShare ?? true
                preferences.backgroundThumbnails = workspace.legacyThumbnails ?? true
                preferences.restoreWorkspace = workspace.legacyRestore ?? true
            }
            pinned = workspace.pinned ?? []
            smart = workspace.smart ?? []
            tagDrafts = workspace.tagDrafts ?? [:]
            paneHeights = (workspace.paneHeights ?? [:]).filter { $0.value.isFinite && $0.value > 0 }
            let legacyLibrary = snapshot.roots.first { $0.path == (workspace.lastLibrary ?? workspace.scope?.source) }
            let known = Set(snapshot.roots.map(\.id))
            expandedFolders = (workspace.expandedFolders ?? [:]).filter { known.contains($0.key) }
            lastRoot = workspace.lastRoot.flatMap { known.contains($0) ? $0 : nil } ?? legacyLibrary?.id ?? snapshot.roots.first?.id
            if preferences.restoreWorkspace {
                tabs = (workspace.tabs ?? []).filter { $0.route.root.map(known.contains) ?? false }
            }
            if let tab = tabs.first(where: { $0.id == workspace.active }) ?? tabs.first {
                active = tab.id
                route = tab.route
                first = tab.first
            } else if let lastRoot {
                let folder = preferences.restoreWorkspace && legacyLibrary?.id == lastRoot ? workspace.scope?.folder ?? "" : ""
                route = Route(root: lastRoot, folder: folder, mode: "folder")
                let tab = LibraryTab(route: route)
                tabs = [tab]
                active = tab.id
            }
            if workspace.expandedFolders == nil { revealFolder(route) }
            remember(route)
            let thumbnailsEnabled = preferences.backgroundThumbnails
            let cacheConfiguration = Task<Acknowledgement, Error> {
                try await connection.call("grid-cache-config", ["enabled": thumbnailsEnabled])
            }
            defer { cacheConfiguration.cancel() }
            await reload(route, startAt: first, selection: activeTab?.selectedIDs ?? [])
            _ = try await cacheConfiguration.value
            await refresh()
        } catch {
            connection.stop()
            service = nil
            throw error
        }
    }

    func watch() async {
        // NAS 文件探测可能等待系统超时，标签通知仍需独立接收。
        async let tags: Void = watchSharedTags()
        async let sources: Void = watchSources()
        _ = await (tags, sources)
    }

    private func watchSharedTags() async {
        while !Task.isCancelled, let connection = service {
            do {
                let sync: SharedTagSync = try await connection.call("action", ["action": "sync-tags", "tags_only": true])
                try Task.checkCancellation()
                await refresh()
                try Task.checkCancellation()
                // 共享目录有变更时立即同步。监听漏报时，服务端仍在两秒后唤醒。
                if sync.watching, let cursor = sync.cursor {
                    let notification: SharedTagWait = try await connection.call("action", [
                        "action": "wait-tags", "after": cursor,
                    ])
                    if notification.waited { continue }
                }
                try await Task.sleep(for: .seconds(2))
            } catch is CancellationError {
                return
            } catch {
                status = error.localizedDescription
                try? await Task.sleep(for: .seconds(3))
            }
        }
    }

    private func watchSources() async {
        while !Task.isCancelled, service != nil {
            if let library = currentLibrary, library.available == false, library.smbAddress != nil, !busy,
               attemptedReconnect.insert(library.id).inserted {
                await connectShare(root: library.id, interactive: false)
            }
            guard !Task.isCancelled else { return }
            await watchSource()
            try? await Task.sleep(for: .seconds(2))
        }
    }

    private struct SharedTagSync: Decodable {
        let watching: Bool
        let cursor: Int?
    }

    private struct SharedTagWait: Decodable {
        let waited: Bool
    }

    func refresh(force: Bool = false) async {
        guard !Task.isCancelled, let service, force || !busy else { return }
        refreshSequence += 1
        let request = refreshSequence
        do {
            let knownDirectories = catalog?.directoryEntries != nil ? catalog?.directoryRevision : nil
            let query = knownDirectories.map { ["known_directory_revision": $0] } ?? [:]
            var latest: Catalog = try await service.call("catalog", query)
            guard !Task.isCancelled, request == refreshSequence, force || !busy else { return }
            if let cached = catalog?.directoryRevision, let incoming = latest.directoryRevision, incoming < cached { return }
            let directoriesChanged = catalog?.directoryRevision != latest.directoryRevision
            let installingDirectories = catalog?.directoryEntries == nil && latest.directoryEntries != nil
            if latest.directoryEntries == nil { latest.directoryEntries = catalog?.directoryEntries }
            let trashChanged = catalog?.trashRevision != latest.trashRevision
            let availableRoots = latest.roots.filter { $0.available != false }.map(\.id)
            let previousRoots = catalog?.roots.filter { $0.available != false }.map(\.id)
            let changed = assetRevision != latest.browseRevisions[route.revisionKey] ||
                previousRoots != availableRoots
            if force || directoriesChanged || changed || (route.mode == "trash" && trashChanged) {
                guard force || Date().timeIntervalSince(lastScroll) > 0.35 else { return }
                catalog = latest
                rebuildBranches(latest)
                await reload(route, startAt: first)
            } else {
                catalog = latest
                if installingDirectories {
                    rebuildBranches(latest)
                    if loadedRoute == route { folders = visibleFolders(in: latest, route: route) }
                }
            }
        } catch {
            if !Task.isCancelled, request == refreshSequence { status = error.localizedDescription }
        }
    }

    private func rebuildBranches(_ snapshot: Catalog) {
        let revision = snapshot.directoryRevision.map(String.init) ?? snapshot.browseRevisions["items"]
        guard structureRevision != revision else { return }
        structureRevision = revision
        let known = Set(snapshot.roots.map(\.id))
        let folders = snapshot.directories.filter { $0.folder != "." && known.contains($0.root) }
        branches = Dictionary(grouping: folders, by: \.root).compactMapValues { records in
            let byParent = Dictionary(grouping: records, by: \.parent)
            func children(_ parent: String) -> [FolderBranch]? {
                guard let folders = byParent[parent] else { return nil }
                return folders.sorted { $0.nameOrder < $1.nameOrder }.map {
                    FolderBranch(folder: $0, children: children($0.folder))
                }
            }
            return children("")
        }
    }

    func isFolderExpanded(root: Int, folder: String) -> Bool {
        expandedFolders[root]?.contains(folder) == true
    }

    func preferredHeight(for pane: WorkspacePane) -> Double? {
        paneHeights[pane.rawValue]
    }

    func setPreferredHeight(_ height: Double?, for pane: WorkspacePane) {
        guard height != preferredHeight(for: pane), height.map({ $0.isFinite && $0 > 0 }) ?? true else { return }
        paneHeights[pane.rawValue] = height
        scheduleSave()
    }

    func setFolderExpanded(_ expanded: Bool, root: Int, folder: String) {
        guard expanded != isFolderExpanded(root: root, folder: folder) else { return }
        var folders = expandedFolders[root] ?? []
        if expanded { folders.insert(folder) }
        else { folders.remove(folder) }
        expandedFolders[root] = folders.isEmpty ? nil : folders
        scheduleSave()
    }

    private func revealFolder(_ target: Route) {
        guard target.mode == "folder", let root = target.root, !target.folder.isEmpty, target.folder != "." else { return }
        // 展开进入目标所需的祖先，保留其它分支和目标子树的手动状态。
        var expanded = expandedFolders[root] ?? []
        let count = expanded.count
        expanded.insert("")
        var parent = ""
        for component in target.folder.split(separator: "/").dropLast() {
            parent = parent.isEmpty ? String(component) : "\(parent)/\(component)"
            expanded.insert(parent)
        }
        if expanded.count != count { expandedFolders[root] = expanded }
    }

    func navigate(_ next: Route, at position: Int = 0, selection: [Int] = []) {
        saveTabRoute()
        route = next
        revealFolder(next)
        if let root = next.root {
            lastRoot = root
            if let tab = tabs.first(where: { $0.route.root == root }) {
                active = tab.id
            } else {
                let tab = LibraryTab(route: next.mode == "assistant" ? Route(root: root, mode: "folder") : next)
                tabs.append(tab)
                active = tab.id
            }
        } else {
            active = nil
        }
        remember(next)
        move(next, startAt: position, selection: selection)
    }

    func locateAssistantAsset(id: Int, path: String) async {
        struct Location: Decodable {
            let source: String?
            let folder: String?
            let position: Int?
        }
        guard let service else { return }
        do {
            let result: Location = try await service.call("asset-location", ["id": id, "path": path, "sort": route.sort])
            guard let root = catalog?.roots.first(where: { $0.path == result.source }), let position = result.position else {
                issue = "这项素材已移动或移除，请重新搜索。"
                return
            }
            navigate(Route(root: root.id, folder: result.folder ?? "", mode: "folder", sort: route.sort),
                     at: position, selection: [id])
        } catch { issue = error.localizedDescription }
    }

    func browseAssistantResults(turn: Int, scope: String) async throws {
        struct Result: Decodable { let query: [String: String] }
        guard let service else { throw LibraryError(message: "素材服务未连接。") }
        let result: Result = try await service.call("assistant-result-query", ["turn": turn, "scope": scope])
        let root = result.query["root"].flatMap(Int.init).flatMap { id in catalog?.roots.first { $0.id == id }?.id }
        let sort = result.query["sort"] ?? "modified"
        navigate(Route(root: root, mode: "assistant", sort: sort == "relevance" ? route.sort : sort,
                       recursive: result.query["recursive"] == "1", assistantQuery: result.query,
                       searchSort: sort == "relevance" ? sort : nil))
    }

    func openFolder(root: Int, folder: String) {
        var target = root == route.root && route.assistantQuery == nil ? route : Route()
        if root != route.root || folder != route.folder || route.mode != "folder" {
            target.search = ""
            target.searchScope = nil
            target.searchSort = nil
        }
        target.root = root
        target.mode = "folder"
        target.folder = folder
        navigate(target)
    }

    func selectTab(_ id: UUID) {
        guard id != active, let tab = tabs.first(where: { $0.id == id }) else { return }
        saveTabRoute()
        active = id
        lastRoot = tab.route.root
        route = tab.route
        revealFolder(tab.route)
        remember(tab.route)
        move(tab.route, startAt: tab.first, selection: tab.selectedIDs ?? [])
    }

    func closeTab(_ id: UUID) {
        tabs.removeAll { $0.id == id }
        if id == active {
            if let next = tabs.last { selectTab(next.id) }
            else { navigate(Route()) }
        }
        scheduleSave()
    }

    func cycleTab(_ step: Int) {
        guard !tabs.isEmpty else { return }
        let index = tabs.firstIndex { $0.id == active } ?? 0
        selectTab(tabs[(index + step + tabs.count) % tabs.count].id)
    }

    private func remember(_ route: Route) {
        guard historyIndex < 0 || history[historyIndex] != route else { return }
        history = Array(history.prefix(historyIndex + 1))
        history.append(route)
        historyIndex = history.count - 1
    }

    func travel(_ delta: Int) {
        let target = historyIndex + delta
        guard history.indices.contains(target) else { return }
        saveTabRoute()
        historyIndex = target
        route = history[target]
        revealFolder(route)
        active = tabs.first { $0.route.root == route.root }?.id
        move(route)
    }

    func up() {
        guard canUp, let root = route.root else { return }
        openFolder(root: root, folder: route.folder.split(separator: "/").dropLast().joined(separator: "/"))
    }

    func changeQuery(_ changed: Route, debounce: Bool = false) {
        guard route != changed else { return }
        route = changed
        move(changed, debounce: debounce)
    }

    func searchScopeLabel(_ value: CatalogSearchScope) -> String {
        switch value {
        case .subfolders: return "含子文件夹"
        case .library: return "当前素材库"
        case .all: return "全部素材库"
        case .view:
            switch route.mode {
            case "folder": return route.recursive ? "当前视图（含子文件夹）" : "当前文件夹"
            case "assistant": return "AI 搜索结果"
            case "all": return "全部素材库"
            default: return "当前视图"
            }
        }
    }

    func search(_ text: String, scope: CatalogSearchScope? = nil, debounce: Bool = false) {
        var next = route
        next.search = text
        if let scope { next.searchScope = scope == .view ? nil : scope }
        if !next.hasSearch && route.assistantQuery?["sort"] != "relevance" {
            next.searchSort = nil
        } else if route.mode != "trash" && !route.hasSearch && next.hasSearch && next.searchSort == nil {
            next.searchSort = "relevance"
        }
        guard next != route else {
            if !debounce && loadedRoute != next { move(next) }
            return
        }
        // 连续编辑词组只更新当前搜索记录，后退可回到搜索前的视图。
        if !route.hasSearch && next.hasSearch {
            if history.indices.contains(historyIndex) { history[historyIndex] = route }
            remember(next)
        } else if route.hasSearch && route.currentSearchScope != next.currentSearchScope {
            remember(next)
        } else if history.indices.contains(historyIndex) {
            history[historyIndex] = next
        }
        status = ""
        changeQuery(next, debounce: debounce)
    }

    func changeSort(_ sort: String) {
        var next = route
        if route.mode != "trash" && (route.hasSearch || route.searchSort != nil) {
            next.searchSort = sort
        } else {
            next.sort = sort
        }
        changeQuery(next)
    }

    func referenceCurrentSearch() -> Bool {
        guard canReferenceSearch, let catalog else { return false }
        assistantSearchReference = AssistantSearchReference(
            query: route.query(catalog), description: "「\(route.searchText)」 · \(searchScopeLabel(route.currentSearchScope))")
        return true
    }

    func assistantContext(scope: String) -> [String: Any] {
        let reference = assistantSearchReference
        var query = reference?.query ?? catalog.map { route.query($0) } ?? ["recursive": "1"]
        if reference == nil, scope == "library", let currentLibrary { query["root"] = String(currentLibrary.id) }
        let selection = reference == nil ? selected.map { ["id": $0.id, "path": $0.path] as [String: Any] } : []
        return ["query": query, "scope_mode": reference == nil ? scope : "view", "selection": selection,
                "recognition": ["endpoint": preferences.endpoint, "model": preferences.model, "share": preferences.team]]
    }

    private func move(_ target: Route, startAt: Int = 0, debounce: Bool = false, selection: [Int] = []) {
        refreshTask?.cancel()
        refreshTask = Task {
            if debounce { try? await Task.sleep(for: .milliseconds(200)) }
            guard !Task.isCancelled else { return }
            await reload(target, startAt: startAt, selection: selection)
        }
    }

    private func reload(_ target: Route, startAt position: Int, selection requested: [Int] = []) async {
        guard let service, let snapshot = catalog else { return }
        do {
            if target.mode == "trash" {
                let reply: Trash = try await service.call("trash")
                guard !Task.isCancelled, route == target else { return }
                trash = reply.items
                loadedRoute = target
                assetRevision = snapshot.browseRevisions[target.revisionKey]
                scheduleSave()
                return
            }
            let offset = max(0, position) / Self.pageSize * Self.pageSize
            var query: [String: Any] = target.query(snapshot)
            query["offset"] = String(offset)
            query["limit"] = String(Self.pageSize)
            query["poster_keys"] = true
            var page: CatalogPage = try await service.call("items", query)
            if page.total > 0 && page.offset >= page.total {
                query["offset"] = String((page.total - 1) / Self.pageSize * Self.pageSize)
                page = try await service.call("items", query)
            }
            guard !Task.isCancelled, route == target else { return }
            let carried = requested.isEmpty && loadedRoute == target ? selected.map(\.id) : requested
            let onPage = Dictionary(uniqueKeysWithValues: page.files.map { ($0.id, $0) })
            let remaining = carried.filter { onPage[$0] == nil }
            let restored: [String: Asset]
            if remaining.isEmpty { restored = [:] }
            else {
                restored = try await service.call("selection", ["query": target.query(snapshot), "ids": Array(remaining.prefix(5000))])
                guard !Task.isCancelled, route == target else { return }
            }
            guard let catalog, catalog.browseRevisions[target.revisionKey] == snapshot.browseRevisions[target.revisionKey] else { return }
            folders = visibleFolders(in: catalog, route: target)
            pages = [page.offset: page.files]
            loadedOrder = [page.offset]
            for pending in inFlight.values { pending.cancel() }
            inFlight.removeAll()
            assetRevision = snapshot.browseRevisions[target.revisionKey]
            loadedRoute = target
            total = page.total
            byteCount = page.size
            first = min(max(0, page.total - 1), max(0, position))
            selected = carried.compactMap { onPage[$0] ?? restored[String($0)] }
            highlightedFolder = nil
            viewID = UUID()
            clearThumbnailFocus()
            status = ""
            let focusRoot = (query["root"] as? String).flatMap(Int.init)
            let focus: [String: Any] = ["root": focusRoot.map { $0 as Any } ?? NSNull(), "folder": query["folder"] ?? ""]
            Task { let _: Acknowledgement? = try? await service.call("grid-cache-focus", focus) }
            scheduleSave()
        } catch let error as LibraryError where error.status == 409 {
            status = error.localizedDescription
        } catch {
            if route == target && !Task.isCancelled { status = error.localizedDescription }
        }
    }

    private func visibleFolders(in snapshot: Catalog, route: Route) -> [CatalogFolder] {
        guard route.mode == "folder", !route.hasSearch || route.currentSearchScope == .view else { return [] }
        return sortedFolders(snapshot.directories.filter { folder in
            folder.root == route.root && folder.folder != "." && folder.parent == route.folder &&
                (!route.hasSearch || folder.name.localizedCaseInsensitiveContains(route.searchText))
        })
    }

    private func sortedFolders(_ entries: [CatalogFolder]) -> [CatalogFolder] {
        entries.sorted {
            switch preferences.folderSort {
            case "count": return $0.count == $1.count ? $0.nameOrder < $1.nameOrder : $0.count > $1.count
            case "countAscending": return $0.count == $1.count ? $0.nameOrder < $1.nameOrder : $0.count < $1.count
            case "descending": return $0.nameOrder > $1.nameOrder
            default: return $0.nameOrder < $1.nameOrder
            }
        }
    }

    func asset(at index: Int) -> Asset? {
        let offset = index / Self.pageSize * Self.pageSize
        guard let items = pages[offset], index >= offset, items.indices.contains(index - offset) else { return nil }
        return items[index - offset]
    }

    func canPreview(at index: Int, in origin: UUID) -> Bool {
        origin == viewID && loadedRoute == route && route.mode != "trash" && (0..<total).contains(index)
    }

    func previewNeighbors(around index: Int, in snapshot: UUID) -> Range<Int> {
        guard canPreview(at: index, in: snapshot) else { return 0..<0 }
        let count = min(total, 7)
        let start = min(max(0, index - count / 2), total - count)
        return start..<(start + count)
    }

    func previewAsset(at index: Int, in origin: UUID) async -> Asset? {
        guard canPreview(at: index, in: origin), !Task.isCancelled else { return nil }
        if let asset = asset(at: index) { return asset }
        let offset = index / Self.pageSize * Self.pageSize
        let page = await loadPage(offset)?.value
        guard canPreview(at: index, in: origin), !Task.isCancelled,
              let page, page.offset == offset, page.files.indices.contains(index - offset) else { return nil }
        return page.files[index - offset]
    }

    func previewPosition(of asset: Asset, previous: Int?, in snapshot: UUID, route expected: Route) async -> Int? {
        guard expected == route, loadedRoute == expected, snapshot == viewID,
              !Task.isCancelled, let service, let catalog, let assetRevision else { return nil }
        if let previous, canPreview(at: previous, in: snapshot),
           let cached = self.asset(at: previous), cached.id == asset.id, cached.path == asset.path {
            return previous
        }
        struct Position: Decodable { let position: Int? }
        // 用新的索引快照和原有筛选重新定位，避免直接复用同步前的素材顺序。
        var query = expected.query(catalog)
        query["revision"] = assetRevision
        let result: Position? = try? await service.call("asset-location", [
            "id": asset.id, "path": asset.path, "sort": expected.listingSort, "query": query,
        ])
        guard !Task.isCancelled, route == expected, let position = result?.position,
              canPreview(at: position, in: snapshot) else { return nil }
        return position
    }

    func visible(first: Int, last: Int) {
        guard first >= 0 && first < total, loadedRoute == route else { return }
        if self.first != first {
            self.first = first
            lastScroll = Date()
            scheduleSave()
        }
        visibleAssetIDs = (first...max(first, min(last, first + 39))).compactMap { asset(at: $0)?.id }
        let ahead = min(64, max(20, (last - first) * 2))
        let start = max(0, first - ahead) / Self.pageSize
        let end = min(total - 1, last + ahead) / Self.pageSize
        for index in start...max(start, end) {
            loadPage(index * Self.pageSize)
        }
        let near = (max(0, first - 32)...min(total - 1, last + 32)).compactMap { asset(at: $0)?.id }
        updateThumbnailFocus(Array(near.prefix(500)))
    }

    func clearThumbnailFocus() {
        visibleAssetIDs = []
        updateThumbnailFocus([])
    }

    private func updateThumbnailFocus(_ ids: [Int]) {
        guard focusedAssetIDs != ids, let service else { return }
        focusedAssetIDs = ids
        focusRevision += 1
        focusTask?.cancel()
        let origin = viewID
        focusTask = Task {
            guard !Task.isCancelled else { return false }
            let acknowledged: Acknowledgement? = try? await service.call("thumbnail-focus", ["ids": ids])
            guard !Task.isCancelled, viewID == origin else { return false }
            if acknowledged == nil { focusedAssetIDs = [] }
            return acknowledged != nil
        }
    }

    func awaitThumbnailFocus(_ id: Int, in origin: UUID) async -> Bool {
        // 等待网格上报可见范围，避免新缩略图被服务误判为过期请求。
        let clock = ContinuousClock()
        let deadline = clock.now + .milliseconds(350)
        while !Task.isCancelled, viewID == origin, loadedRoute == route, clock.now < deadline {
            let revision = focusRevision
            if focusedAssetIDs.contains(id), let pending = focusTask, await pending.value,
               !Task.isCancelled, viewID == origin, loadedRoute == route, focusRevision == revision {
                return true
            }
            try? await Task.sleep(for: .milliseconds(12))
        }
        return false
    }

    @discardableResult
    private func loadPage(_ offset: Int) -> Task<CatalogPage?, Never>? {
        guard pages[offset] == nil, let service, let catalog,
              let current = loadedRoute, current == route else { return nil }
        if let pending = inFlight[offset] { return pending }
        let origin = viewID
        var query: [String: Any] = current.query(catalog)
        query["revision"] = assetRevision
        query["offset"] = String(offset)
        query["limit"] = String(Self.pageSize)
        query["poster_keys"] = true
        // 网格预取和快速预览共用同一项读取，页面未缓存时也只请求一次。
        let task = Task<CatalogPage?, Never> {
            defer { if viewID == origin { inFlight.removeValue(forKey: offset) } }
            do {
                let page: CatalogPage = try await service.call("items", query)
                guard !Task.isCancelled, viewID == origin, current == route else { return nil }
                pages[offset] = page.files
                loadedOrder.append(offset)
                if loadedOrder.count > 8, let expired = loadedOrder.first(where: { abs($0 - first) > Self.pageSize * 2 }) {
                    pages.removeValue(forKey: expired)
                    loadedOrder.removeAll { $0 == expired }
                }
                changedPages += 1
                return page
            } catch let error as LibraryError where error.status == 409 {
                return nil
            } catch {
                if !Task.isCancelled && viewID == origin && current == route { status = error.localizedDescription }
                return nil
            }
        }
        inFlight[offset] = task
        return task
    }

    func select(assets: [Asset], folder: CatalogFolder?) {
        selected = assets
        highlightedFolder = folder
        scheduleSave()
    }

    private func watchSource() async {
        guard let service, !busy, route.mode == "folder", let root = currentLibrary, root.available == true else { return }
        let savedRoute = route
        do {
            var watched = visibleAssetIDs
            if let active = selected.first, active.root == root.id, !watched.contains(active.id) {
                watched.insert(active.id, at: 0)
            }
            let change: SourceChange = try await service.call("watch-source", [
                "root": root.id, "folder": savedRoute.folder, "recursive": savedRoute.recursive, "ids": watched,
            ])
            guard !Task.isCancelled else { return }
            if let mappings = change.renamedFolders, !mappings.isEmpty {
                let prefixes = mappings.keys.sorted { $0.count > $1.count }
                func moved(_ old: Route) -> Route {
                    guard old.root == root.id, let prefix = prefixes.first(where: {
                        old.folder == $0 || old.folder.hasPrefix($0 + "/")
                    }), let new = mappings[prefix] else { return old }
                    var route = old
                    route.folder = new + old.folder.dropFirst(prefix.count)
                    return route
                }
                for index in tabs.indices { tabs[index].route = moved(tabs[index].route) }
                for index in pinned.indices { pinned[index].route = moved(pinned[index].route) }
                for index in smart.indices { smart[index].route = moved(smart[index].route) }
                history = history.map(moved)
                route = moved(route)
                scheduleSave()
            }
            if change.changed == true { await refresh() }
        } catch {
            if savedRoute == route && currentLibrary?.available == true { status = error.localizedDescription }
        }
    }

    func scan(path: String, reconcile: Bool = false) async {
        guard let service, !busy else { return }
        busy = true
        defer { busy = false }
        do {
            status = "正在读取素材…"
            let result: Scan = try await service.call("action", [
                "action": "scan-start", "path": path, "reconcile": reconcile,
                "folder": reconcile ? route.folder : "", "recursive": true
            ])
            try await finishScan(result)
            let snapshot: Catalog = try await service.call("catalog")
            catalog = snapshot
            rebuildBranches(snapshot)
            busy = false
            if !reconcile, let library = snapshot.roots.first(where: {
                URL(fileURLWithPath: $0.path).standardizedFileURL == URL(fileURLWithPath: result.path ?? path).standardizedFileURL
            }) {
                openFolder(root: library.id, folder: "")
            } else {
                await reload(route, startAt: first)
            }
        } catch {
            issue = error.localizedDescription
        }
    }

    private func finishScan(_ scan: Scan) async throws {
        guard let service, let id = scan.id else { throw LibraryError(message: "无法启动扫描。") }
        var current = scan
        while current.running {
            try Task.checkCancellation()
            current = try await service.call("scan_status", ["id": id, "wait_ms": 150])
            status = "正在索引 \(current.files ?? 0) 项素材"
        }
        if let message = current.error, !message.isEmpty { throw LibraryError(message: message) }
        status = ""
    }

    func connectShare(_ address: String? = nil, root: Int? = nil, interactive: Bool = true) async {
        guard let service, !busy else { return }
        busy = true
        defer { busy = false }
        do {
            status = "正在连接共享素材库…"
            var query: [String: Any] = root.map { ["root": $0] } ?? ["address": address ?? ""]
            query["interactive"] = interactive
            let result: ShareConnection = try await service.call("connect-smb", query)
            if let scan = result.scan { try await finishScan(scan) }
            let snapshot: Catalog = try await service.call("catalog")
            catalog = snapshot
            rebuildBranches(snapshot)
            if let library = snapshot.roots.first(where: { $0.path == result.path }) {
                openFolder(root: library.id, folder: route.root == library.id ? route.folder : "")
            }
        } catch {
            if interactive { issue = error.localizedDescription }
            else { status = "共享素材库离线，可从素材库菜单重试连接。" }
        }
    }

    @discardableResult
    func edit(_ action: String, assets: [Asset], values: [String: Any] = [:]) async -> Bool {
        guard let service, let first = assets.first else { return false }
        var request = values
        request["action"] = action
        request["ids"] = assets.map(\.id)
        if ["update", "rename"].contains(action) {
            request["id"] = first.id
            request["path"] = first.path
        }
        request["expected_paths"] = Dictionary(uniqueKeysWithValues: assets.map { (String($0.id), $0.path) })
        do {
            let _: Acknowledgement = try await service.call("action", request)
            await refresh(force: true)
            return true
        } catch {
            issue = error.localizedDescription
            return false
        }
    }

    func tagDraft(for asset: Asset) -> TagDraft? {
        guard let draft = tagDrafts[String(asset.id)], draft.modified == asset.modified,
              draft.identity == (asset.previewIdentity ?? asset.path) else { return nil }
        return draft
    }

    func rememberTagDraft(for asset: Asset, text: String, baseline: String) {
        let key = String(asset.id)
        if text == baseline {
            guard tagDrafts.removeValue(forKey: key) != nil else { return }
        } else {
            tagDrafts[key] = TagDraft(identity: asset.previewIdentity ?? asset.path,
                                      modified: asset.modified, baseline: baseline, text: text)
        }
        scheduleSave()
    }

    func clearTagDraft(for asset: Asset, submitted: String) {
        let key = String(asset.id)
        guard tagDrafts[key]?.text == submitted else { return }
        tagDrafts.removeValue(forKey: key)
        scheduleSave()
    }

    func restore(_ asset: RecycledAsset, purge: Bool) async {
        await perform(purge ? "purge" : "restore", ["items": [["id": asset.id, "root": asset.root]]])
    }

    func perform(_ action: String, _ body: [String: Any] = [:]) async {
        guard let service else { return }
        do {
            let _: Acknowledgement = try await service.call("action", body.merging(["action": action]) { _, action in action })
            await refresh(force: true)
        } catch { issue = error.localizedDescription }
    }

    func disconnect(_ library: Library) async {
        await perform("remove", ["id": library.id])
        if catalog?.roots.contains(where: { $0.id == library.id }) == false {
            expandedFolders.removeValue(forKey: library.id)
            if let id = tabs.first(where: { $0.route.root == library.id })?.id { closeTab(id) }
            scheduleSave()
        }
    }

    func keepView(_ name: String, smartView: Bool) {
        let saved = SavedView(name: name, route: route)
        if smartView { smart.append(saved) } else { pinned.append(saved) }
        scheduleSave()
    }

    private func saveTabRoute() {
        if route.mode != "assistant", let index = tabs.firstIndex(where: { $0.id == active }) {
            tabs[index].route = route
            tabs[index].first = first
            tabs[index].selectedIDs = selected.map(\.id)
        }
    }

    func scheduleSave() {
        saveTask?.cancel()
        saveTask = Task {
            try? await Task.sleep(for: .milliseconds(250))
            if !Task.isCancelled { await save() }
        }
    }

    func save() async {
        guard let service else { return }
        saveTabRoute()
        let workspace = WorkspaceState(tabs: tabs, active: active, lastRoot: lastRoot, pinned: pinned, smart: smart,
                                       preferences: preferences, tagDrafts: tagDrafts, expandedFolders: expandedFolders,
                                       paneHeights: paneHeights)
        do {
            let object = try JSONSerialization.jsonObject(with: JSONEncoder().encode(workspace))
            let _: Acknowledgement = try await service.call("workspace", ["state": object])
        } catch { status = "工作区保存失败。\(error.localizedDescription)" }
    }

    func applyPreferences(_ new: Preferences) async throws {
        guard let service else { return }
        let _: Acknowledgement = try await service.call("ai-defaults", [
            "endpoint": new.endpoint, "model": new.model, "limit": new.budget, "share": new.team
        ])
        let _: Acknowledgement = try await service.call("grid-cache-config", ["enabled": new.backgroundThumbnails])
        let changeSort = preferences.folderSort != new.folderSort
        preferences = new
        if changeSort { folders = sortedFolders(folders) }
        await save()
    }
}
