import AppKit
import AVKit
import Combine
import Foundation

struct SmokeOptions {
    let folder: URL
    let directory: URL
    let report: URL

    static func arguments() -> Self? {
        let arguments = CommandLine.arguments
        func value(_ option: String) -> URL? {
            guard let index = arguments.firstIndex(of: option), arguments.indices.contains(index + 1) else { return nil }
            return URL(fileURLWithPath: arguments[index + 1])
        }
        guard let folder = value("--smoke-samples"), let directory = value("--data-dir"),
              let report = value("--smoke-result") else { return nil }
        return SmokeOptions(folder: folder, directory: directory, report: report)
    }
}

extension LibraryModel {
    func smoke(_ options: SmokeOptions) async {
        var checks: [String] = []
        var timings: [String: Double] = [:]
        var failure: String?
        do {
            try await start(dataDirectory: options.directory)
            guard let connection = service else { throw LibraryError(message: "未启动素材服务。") }
            await scan(path: options.folder.path)
            try await until { self.total == 3 && self.folders.count == 1 }
            checks.append("SwiftUI 应用启动后索引已有文件夹")
            guard let root = currentLibrary, let folder = folders.first else { throw LibraryError(message: "缺少目录。") }
            guard let snapshot = catalog,
                  let matches = SidebarFolderMatches.find(SidebarFolderMatches.query("\(root.name)\\\(folder.folder)"),
                                                          roots: snapshot.roots, directories: snapshot.directories),
                  matches.folders[root.id]?.contains(where: { $0.folder == folder.folder }) == true else {
                throw LibraryError(message: "侧栏未按素材库与相对路径找到文件夹。")
            }
            checks.append("侧栏可用素材库名称和相对路径定位文件夹")
            let rootView = viewID
            openFolder(root: root.id, folder: folder.folder)
            try await until { self.total == 2 && self.asset(at: 0) != nil }
            guard isFolderExpanded(root: root.id, folder: "") else {
                throw LibraryError(message: "进入子文件夹时侧栏未展开其素材库。")
            }
            checks.append("AppKit 素材网格进入子目录")
            guard let item = asset(at: 0) else { throw LibraryError(message: "没有素材。") }
            select(assets: [item], folder: nil)
            visible(first: 0, last: 1)
            guard !(await awaitThumbnailFocus(item.id, in: rootView)),
                  await awaitThumbnailFocus(item.id, in: viewID) else {
                throw LibraryError(message: "网格缩略图未收到当前目录的可见范围。")
            }
            checks.append("网格缩略图只使用当前目录的可见范围")
            let poster: MediaPath = try await connection.call("poster", item.identity.merging(["grid": true]) { _, new in new })
            guard let path = poster.path, FileManager.default.fileExists(atPath: path) else {
                throw LibraryError(message: "未生成缩略图。")
            }
            let posters = PosterStore()
            let posterStart = DispatchTime.now().uptimeNanoseconds
            guard let cover = await posters.cachedPoster(item, service: connection, prefetch: true),
                  posters.memoryPoster(item) === cover else {
                throw LibraryError(message: "本机封面未直接进入网格内存缓存。")
            }
            timings["本机封面读取"] = Double(DispatchTime.now().uptimeNanoseconds - posterStart) / 1_000_000
            let directoryRevision = catalog?.directoryRevision
            await edit("tags", assets: [item], values: ["tags": ["测试标签"]])
            await edit("rating", assets: [item], values: ["rating": 4])
            try await until { self.selection?.tags?.contains("测试标签") == true && self.selection?.rating == 4 }
            guard let directoryRevision, catalog?.directoryRevision == directoryRevision,
                  branches[root.id]?.contains(where: { $0.folder.folder == folder.folder }) == true else {
                throw LibraryError(message: "标签或评分更新后丢失了目录树。")
            }
            checks.append("生成缓存缩略图并保存共享标签和评分")
            var scoped = route
            scoped.filters.rating = "4+"
            changeQuery(scoped)
            try await until { self.total == 1 }
            await save()
            let saved: WorkspaceState = try await connection.call("workspace")
            guard saved.tabs?.first?.route.filters.rating == "4+" else {
                throw LibraryError(message: "未保存标签页和筛选。")
            }
            checks.append("文件夹筛选与素材库标签页保存")
            let sample = options.folder.deletingLastPathComponent().appendingPathComponent("搜索测试")
            checks += try await checkSearchAndAssistant(first: sample.appendingPathComponent("样本甲").path,
                                                        second: sample.appendingPathComponent("样本乙").path, using: connection)
            let previewSample = options.folder.deletingLastPathComponent().appendingPathComponent("预览翻页")
            checks += try await checkQuickPreviewPaging(previewSample.path)
            let playbackSample = options.folder.deletingLastPathComponent().appendingPathComponent("预览播放")
            let previewTimings = try await checkQuickPreviewPlayback(playbackSample.path, using: connection)
            timings.merge(previewTimings) { _, later in later }
            checks.append("原生播放器显示首帧，快速换片只播放最终素材，关闭后停止播放")
            checks.append("后台准备时保持暂停，切换后直接复用已准备的原生播放器")
            let restored = try await checkWorkspaceRestart(options.directory, using: connection)
            timings.merge(restored) { _, later in later }
            checks.append("重启恢复已选素材、目录树展开状态和手动分栏高度")
        } catch {
            failure = error.localizedDescription
        }
        let body: [String: Any] = ["ok": failure == nil, "checks": checks, "timings_ms": timings, "error": failure ?? ""]
        if let data = try? JSONSerialization.data(withJSONObject: body, options: [.sortedKeys]) {
            try? data.write(to: options.report, options: .atomic)
        }
        service?.stop()
        NSApp.terminate(nil)
    }

    func checkSearchAndAssistant(first: String, second: String, using connection: LibraryService) async throws -> [String] {
        struct Match: Decodable { let scope: String; let count: Int }
        struct Plan: Decodable { let id: String; let count: Int; let status: String }
        struct Turn: Decodable { let id: Int; let calls: Int; let results: [Match]; let plans: [Plan] }
        await scan(path: first)
        await scan(path: second)
        guard let local = catalog?.roots.first(where: { $0.path == first }),
              let other = catalog?.roots.first(where: { $0.path == second }) else {
            throw LibraryError(message: "两个搜索测试库未连接。")
        }
        navigate(Route(root: local.id, folder: "项目甲", mode: "folder", sort: "name", recursive: false))
        try await until { self.total == 1 && self.asset(at: 0)?.name == "澄碧湖现场.txt" }
        guard let asset = asset(at: 0) else { throw LibraryError(message: "缺少搜索测试素材。") }
        await edit("tags", assets: [asset], values: ["tags": ["航拍镜头"]])

        let keyword = "航拍镜头 澄碧湖"
        search("澄碧湖", debounce: true)
        search(keyword)
        try await until { !self.searchPending && self.total == 1 && self.asset(at: 0)?.id == asset.id }
        travel(-1)
        guard route.folder == "项目甲", !route.hasSearch else {
            throw LibraryError(message: "后退没有回到搜索前的目录。")
        }
        let expected: [(CatalogSearchScope, Int)] = [(.subfolders, 2), (.library, 3), (.all, 4)]
        for (scope, count) in expected {
            search(keyword, scope: scope)
            try await until { !self.searchPending && self.total == count }
        }
        guard route.listingSort == "relevance" && self.asset(at: 0)?.id != asset.id else {
            throw LibraryError(message: "搜索未优先显示命中文件名的素材。")
        }
        changeSort("size")
        try await until { !self.searchPending && self.route.listingSort == "size" }
        search("")
        guard route.listingSort == "name" else { throw LibraryError(message: "清除搜索未恢复目录排序。") }
        search(keyword, scope: .all)
        try await until { !self.searchPending && self.total == 4 }
        await save()
        let state: WorkspaceState = try await connection.call("workspace")
        guard state.tabs?.first(where: { $0.route.root == local.id })?.route.currentSearchScope == .all,
              referenceCurrentSearch() else { throw LibraryError(message: "未保存搜索范围或无法引用搜索结果。") }

        navigate(Route(root: other.id, mode: "folder", search: "其他现场", sort: "name"))
        try await until { !self.searchPending && self.total == 1 && self.asset(at: 0)?.name == "其他现场.txt" }
        if let current = self.asset(at: 0) { select(assets: [current], folder: nil) }
        let referenced = assistantContext(scope: "selection")
        guard referenced["scope_mode"] as? String == "view", (referenced["selection"] as? [[String: Any]])?.isEmpty == true else {
            throw LibraryError(message: "主窗口已选素材覆盖了正在引用的搜索。")
        }
        let turn: Turn = try await connection.call("assistant-run", [
            "text": "现场", "local_only": true, "context": referenced,
        ])
        guard turn.calls == 0, let match = turn.results.first, match.count == 1 else {
            throw LibraryError(message: "助手没有按引用范围执行本机查找。")
        }
        try await browseAssistantResults(turn: turn.id, scope: match.scope)
        try await until { self.total == 1 && self.asset(at: 0)?.id == asset.id && self.route.listingSort == "relevance" }
        let edit: Turn = try await connection.call("assistant-run", [
            "text": "/评分 4", "context": referenced,
        ])
        guard edit.calls == 0, let plan = edit.plans.first, plan.status == "ready", plan.count == 4,
              var query = referenced["query"] as? [String: String] else {
            throw LibraryError(message: "本机整理未按引用范围生成方案。")
        }
        query.removeValue(forKey: "revision")
        let before: CatalogPage = try await connection.call("items", query)
        guard before.files.count == 4 && before.files.allSatisfy({ $0.rating == 0 }) else {
            throw LibraryError(message: "审核之前写入了评分。")
        }
        let confirmed: Plan = try await connection.call("assistant-review", ["plan": plan.id, "approve": true])
        let after: CatalogPage = try await connection.call("items", query)
        let unrelated: CatalogPage = try await connection.call("items", [
            "root": String(other.id), "recursive": "1", "search": "其他现场",
        ])
        guard confirmed.status == "applied", after.files.count == 4, after.files.allSatisfy({ $0.rating == 4 }),
              unrelated.files.first?.rating == 0 else {
            throw LibraryError(message: "评分应用范围不正确。")
        }
        assistantSearchReference = nil
        return ["按名称与标签组合搜索并返回原视图", "切换搜索范围并保存到素材库标签页",
                "默认按相关度排列，清空搜索恢复目录排序",
                "切换主窗口后仍按引用范围本机查找并打开对应结果",
                "零模型调用生成评分方案，审核后仅修改引用范围"]
    }

    func checkQuickPreviewPaging(_ path: String) async throws -> [String] {
        await scan(path: path)
        guard let root = catalog?.roots.first(where: { $0.path == path }) else {
            throw LibraryError(message: "预览测试库未连接。")
        }
        navigate(Route(root: root.id, mode: "folder", sort: "name", recursive: false))
        let boundary = Self.pageSize * 2
        try await until { self.total == 324 && self.asset(at: 0)?.name == "排片-000.txt" }
        guard let selected = asset(at: 0), asset(at: boundary) == nil else {
            throw LibraryError(message: "预览测试缺少已选素材或目标页已在缓存中。")
        }
        select(assets: [selected], folder: nil)
        let origin = viewID
        guard previewNeighbors(around: 0, in: origin) == 0..<7,
              previewNeighbors(around: Self.pageSize - 1, in: origin) == 156..<163,
              previewNeighbors(around: total - 1, in: origin) == 317..<324 else {
            throw LibraryError(message: "预览缩略图的范围跨页或触及边界时不正确。")
        }

        async let next = previewAsset(at: boundary, in: origin)
        async let following = previewAsset(at: boundary + 1, in: origin)
        let (firstMatch, secondMatch) = await (next, following)
        guard let firstMatch, firstMatch.name == "排片-320.txt", secondMatch?.name == "排片-321.txt",
              selection?.id == selected.id, viewID == origin else {
            throw LibraryError(message: "快速预览未载入目标页，或改变了网格选中项。")
        }

        let previous = await previewAsset(at: boundary - 1, in: origin)
        let pastEnd = await previewAsset(at: total, in: origin)
        let beforeStart = await previewAsset(at: -1, in: origin)
        guard previous?.name == "排片-319.txt", pastEnd == nil, beforeStart == nil else {
            throw LibraryError(message: "快速预览向前翻页或边界处理失败。")
        }

        let scope = route
        guard await edit("tags", assets: [selected], values: ["tags": ["正在预览"]]) else {
            throw LibraryError(message: "无法写入预览回归用标签。")
        }
        let stable = await previewPosition(of: selected, previous: 0, in: viewID, route: scope)
        guard viewID != origin, stable == 0 else {
            throw LibraryError(message: "同步标签后无法继续预览当前素材。")
        }
        guard await edit("rename", assets: [selected], values: ["stem": "排片-999"]) else {
            throw LibraryError(message: "无法改变预览测试的排序。")
        }
        let refreshed = viewID
        let relocated = await previewPosition(of: firstMatch, previous: boundary, in: refreshed, route: scope)
        guard relocated == boundary - 1 else {
            throw LibraryError(message: "索引刷新后没有重新定位正在预览的素材。")
        }
        let neighbor = await previewAsset(at: boundary, in: refreshed)
        guard neighbor?.id == secondMatch?.id else {
            throw LibraryError(message: "索引刷新后快速预览切到了错误的素材。")
        }

        search("排片-001")
        let stale = await previewAsset(at: 0, in: origin)
        let wrongScope = await previewPosition(of: firstMatch, previous: boundary, in: refreshed, route: scope)
        guard stale == nil, wrongScope == nil, previewNeighbors(around: 0, in: refreshed).isEmpty else {
            throw LibraryError(message: "旧视图的预览请求返回了素材。")
        }
        try await until { !self.searchPending && self.total == 1 }
        return ["附近素材条保持索引顺序，跨页且覆盖目录边界", "快速预览双向跨页、并发读取同一页且保留网格选中项",
                "标签和排序更新后重新定位预览素材", "快速预览拒绝越界和已切换视图的请求"]
    }

    func checkQuickPreviewPlayback(_ path: String, using connection: LibraryService) async throws -> [String: Double] {
        await scan(path: path)
        guard let root = catalog?.roots.first(where: { $0.path == path }) else {
            throw LibraryError(message: "预览播放测试库未连接。")
        }
        navigate(Route(root: root.id, mode: "folder", sort: "name", recursive: false))
        try await until {
            self.total == 2 && self.asset(at: 0)?.name == "镜头-01.mp4" && self.asset(at: 1)?.name == "镜头-02.mp4"
        }
        guard let first = asset(at: 0), let last = asset(at: 1) else {
            throw LibraryError(message: "预览播放测试缺少视频。")
        }

        let superseded = MediaPreview()
        let warming = MediaPreview()
        let frame = NSRect(x: 200, y: 200, width: 320, height: 180)
        let window = NSWindow(contentRect: frame, styleMask: [.titled], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.title = "视频首帧测试"
        let surface = PreviewPlayerView(frame: NSRect(origin: .zero, size: frame.size))
        window.contentView = surface
        window.orderFront(nil)
        defer {
            superseded.stop()
            warming.stop()
            surface.detachPlayer()
            window.close()
        }

        var timings = try await measureFirstFrame(first, using: connection, surface: surface, delay: .zero, label: "首次打开")
        superseded.play(first, using: connection, offline: false, startDelay: .milliseconds(40))
        superseded.stop()
        let switched = try await measureFirstFrame(last, using: connection, surface: surface, delay: .milliseconds(40), label: "快速换片")
        guard superseded.player == nil, superseded.error == nil else {
            throw LibraryError(message: "快速换片仍在读取已跳过的视频。")
        }
        timings.merge(switched) { _, later in later }
        warming.play(last, using: connection, offline: false, warmOnly: true)
        try await until { warming.player != nil || warming.error != nil }
        guard let candidate = warming.player, candidate.rate == 0,
              candidate.currentTime().seconds < 0.01, let prepared = warming.takePrepared(), warming.player == nil else {
            throw LibraryError(message: warming.error ?? "后台播放器未在片头保持暂停。")
        }
        let warmed = try await measureFirstFrame(last, using: connection, surface: surface, delay: .zero,
                                                 label: "预读后换片", prepared: prepared)
        timings.merge(warmed) { _, later in later }
        return timings
    }

    private func measureFirstFrame(_ asset: Asset, using connection: LibraryService, surface: PreviewPlayerView,
                                   delay: Duration, label: String, prepared: MediaPreview.Prepared? = nil) async throws -> [String: Double] {
        let playback = MediaPreview()
        let started = DispatchTime.now().uptimeNanoseconds
        func elapsed() -> Double { Double(DispatchTime.now().uptimeNanoseconds - started) / 1_000_000 }
        var sourceReady: Double?
        var playerReady: Double?
        var firstFrame: Double?
        let attachment = playback.$player.sink { candidate in
            guard let candidate else { return }
            surface.display(candidate) { _ in firstFrame = elapsed() }
        }
        defer {
            attachment.cancel()
            surface.detachPlayer()
            playback.stop()
        }
        let record: (MediaPreview.Readiness) -> Void = { stage in
            switch stage {
            case .source: sourceReady = elapsed()
            case .player: playerReady = elapsed()
            }
        }
        if let prepared { playback.playPrepared(prepared, onReadiness: record) }
        else { playback.play(asset, using: connection, offline: false, startDelay: delay, onReadiness: record) }
        try await until {
            playback.error != nil || (firstFrame != nil && (playback.player?.currentTime().seconds ?? 0) > 0)
        }
        guard let player = playback.player, player.rate > 0,
              (player.currentItem?.asset as? AVURLAsset)?.url.lastPathComponent == asset.name,
              surface.isReadyForDisplay, let sourceReady, let playerReady, let firstFrame,
              sourceReady <= playerReady, playerReady <= firstFrame,
              prepared.map({ $0.player === player }) ?? true else {
            throw LibraryError(message: playback.error ?? "没有按预期显示 \(asset.name) 的首帧。")
        }
        playback.stop()
        guard player.rate == 0, playback.player == nil, !playback.preparing else {
            throw LibraryError(message: "关闭快速预览后视频仍在播放。")
        }
        return ["\(label)选源": sourceReady, "\(label)播放器就绪": playerReady, "\(label)首帧就绪": firstFrame]
    }

    private func checkWorkspaceRestart(_ directory: URL, using connection: LibraryService) async throws -> [String: Double] {
        guard let asset = asset(at: 1) else { throw LibraryError(message: "缺少可恢复的选中项。") }
        guard let anotherLibrary = catalog?.roots.first(where: { $0.id != route.root }) else {
            throw LibraryError(message: "缺少用来验证展开状态的另一座素材库。")
        }
        let expectedRoute = route
        select(assets: [asset], folder: nil)
        setFolderExpanded(true, root: anotherLibrary.id, folder: "")
        setPreferredHeight(240, for: .tags)
        setPreferredHeight(330, for: .preview)
        await save()
        connection.stop()

        let reopened = LibraryModel()
        let started = DispatchTime.now().uptimeNanoseconds
        func elapsed() -> Double { Double(DispatchTime.now().uptimeNanoseconds - started) / 1_000_000 }
        var pages: [Double] = []
        let subscription = reopened.$viewID.dropFirst().sink { _ in pages.append(elapsed()) }
        defer {
            subscription.cancel()
            reopened.service?.stop()
        }
        try await reopened.start(dataDirectory: directory)
        guard pages.count == 1, let firstPage = pages.first, reopened.route == expectedRoute,
              reopened.selection?.id == asset.id, reopened.catalog?.directoryEntries != nil else {
            throw LibraryError(message: "工作区没有恢复原选中项，或目录补齐时重复载入了素材。")
        }
        guard reopened.isFolderExpanded(root: anotherLibrary.id, folder: "") else {
            throw LibraryError(message: "重启后未恢复其他素材库的目录展开状态。")
        }
        guard reopened.preferredHeight(for: .tags) == 240, reopened.preferredHeight(for: .preview) == 330,
              WorkspaceSplitLayout(pane: .preview, size: CGSize(width: 250, height: 240)).height(for: 330) < 330,
              WorkspaceSplitLayout(pane: .preview, size: CGSize(width: 300, height: 650)).height(for: 330) == 330 else {
            throw LibraryError(message: "手动分栏高度未保存，或窗口缩小后无法恢复。")
        }
        return ["重启恢复素材页": firstPage, "重启恢复目录树": elapsed()]
    }

    private func until(_ ready: () -> Bool) async throws {
        for _ in 0..<200 {
            if ready() { return }
            if let issue { throw LibraryError(message: issue) }
            try await Task.sleep(for: .milliseconds(50))
        }
        throw LibraryError(message: "等待测试操作超时。")
    }
}
