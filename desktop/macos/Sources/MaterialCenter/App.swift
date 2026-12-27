import AppKit
import Combine
import SwiftUI
import UniformTypeIdentifiers

@MainActor
final class MaterialCenterDelegate: NSObject, NSApplicationDelegate {
    weak var model: LibraryModel?

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard let model, let service = model.service else { return .terminateNow }
        Task {
            await model.save()
            service.stop()
            sender.reply(toApplicationShouldTerminate: true)
        }
        return .terminateLater
    }
}

@main
struct MaterialCenterApp: App {
    @NSApplicationDelegateAdaptor(MaterialCenterDelegate.self) private var delegate
    @StateObject private var model = LibraryModel()

    var body: some Scene {
        Window("素材中心", id: "library") {
            WorkspaceView(model: model)
                .frame(minWidth: 760, minHeight: 500)
                .preferredColorScheme(model.preferences.theme == "dark" ? .dark :
                    model.preferences.theme == "light" ? .light : nil)
                .task {
                    if let smoke = SmokeOptions.arguments() {
                        await model.smoke(smoke)
                        return
                    }
                    do {
                        delegate.model = model
                        try await model.start()
                        await model.watch()
                    } catch { model.issue = error.localizedDescription }
                }
        }
        .defaultSize(width: 1260, height: 790)
        .commands {
            CommandGroup(after: .newItem) {
                Button("连接素材文件夹…", action: model.chooseFolder).keyboardShortcut("o")
                Button("关闭素材库标签页") {
                    if let active = model.active { model.closeTab(active) }
                }.keyboardShortcut("w", modifiers: [.command, .shift])
                Button("切换素材库标签页") { model.cycleTab(1) }.keyboardShortcut(.tab, modifiers: [.control])
                Button("倒序切换素材库标签页") { model.cycleTab(-1) }.keyboardShortcut(.tab, modifiers: [.control, .shift])
                Button("后退") { model.travel(-1) }.keyboardShortcut("[")
                Button("前进") { model.travel(1) }.keyboardShortcut("]")
            }
        }
        Window("AI 助手", id: "assistant") { AssistantView(model: model) }
            .defaultSize(width: 655, height: 760)
        Settings { PreferencesView(model: model) }
    }
}

extension LibraryModel {
    func chooseFolder() {
        let picker = NSOpenPanel()
        picker.title = catalog?.roots.isEmpty == false ? "连接其他素材库" : "连接素材库"
        picker.canChooseDirectories = true
        picker.canChooseFiles = false
        picker.allowsMultipleSelection = false
        picker.prompt = "连接"
        let completion: (NSApplication.ModalResponse) -> Void = { response in
            if response == .OK, let url = picker.url {
                Task { await self.scan(path: url.path) }
            }
        }
        if let window = NSApp.keyWindow { picker.beginSheetModal(for: window, completionHandler: completion) }
        else { picker.begin(completionHandler: completion) }
    }
}

struct WorkspaceView: View {
    @ObservedObject var model: LibraryModel
    @State private var showInspector = true
    @State private var showFilters = false
    @Environment(\.openWindow) private var openWindow
    @State private var input: Input?
    @State private var confirmation: Confirmation?
    @State private var quickPreview: QuickPreviewSelection?
    @State private var quickTarget: Int?
    @State private var quickWarmup = QuickPreviewWarmup()
    @State private var receivingFolders = false
    @State private var folderSearch = ""
    @State private var tagSearch = ""
    @State private var folderMatches: SidebarFolderMatches?
    @State private var matchedFolderSearch: FolderSearchRequest?

    private struct FolderSearchRequest: Equatable {
        let query: String
        let revision: String?
        let hasDirectories: Bool
    }

    private struct Input: Identifiable {
        let title: String
        let label: String
        let initial: String
        let accept: (String) -> Void
        var id: String { title }
    }
    private struct Confirmation {
        let title: String
        let detail: String
        let action: () -> Void
    }

    private struct QuickPreviewSelection {
        var asset: Asset
        var index: Int?
        var view: UUID
        let route: Route
        var autoplayDelay: Duration = .zero
        var direction = 1
    }

    var body: some View {
        GeometryReader { geometry in
            workspace(width: geometry.size.width)
        }
    }

    private func workspace(width: CGFloat) -> some View {
        NavigationSplitView {
            sidebar
                .navigationSplitViewColumnWidth(min: 175, ideal: 218, max: max(218, width - 485))
        } detail: {
            searchableWorkspace
                .frame(minWidth: 280)
                .navigationTitle(model.contents)
                .toolbar { toolbar }
                .inspector(isPresented: $showInspector) {
                    Inspector(model: model, playbackSuspended: quickPreview != nil)
                        .inspectorColumnWidth(min: 205, ideal: 285, max: max(285, width - 455))
                }
        }
        .onDrop(of: [.fileURL], isTargeted: $receivingFolders, perform: receiveFolders)
        .overlay {
            if receivingFolders {
                RoundedRectangle(cornerRadius: 12).strokeBorder(Color.accentColor, style: StrokeStyle(lineWidth: 2, dash: [7]))
                    .padding(5).allowsHitTesting(false)
            }
        }
        .sheet(item: $input) { request in
            TextEntry(title: request.title, label: request.label, initial: request.initial, accept: request.accept)
        }
        .sheet(isPresented: $showFilters) { FilterSheet(model: model) }
        .sheet(isPresented: Binding(get: { quickPreview != nil }, set: { if !$0 { closeQuickPreview() } })) {
            quickPreviewSheet
        }
        .alert(confirmation?.title ?? "", isPresented: Binding(get: { confirmation != nil }, set: {
            if !$0 { confirmation = nil }
        }), presenting: confirmation) { request in
            Button("取消", role: .cancel) {}
            Button("确认", role: .destructive, action: request.action)
        } message: { request in Text(request.detail) }
        .alert("素材中心", isPresented: Binding(get: { model.issue != nil }, set: {
            if !$0 { model.issue = nil }
        })) {
            Button("确定", role: .cancel) {}
        } message: { Text(model.issue ?? "") }
    }

    @ViewBuilder private var quickPreviewSheet: some View {
        if let current = quickPreview {
            let position = quickTarget ?? current.index
            let matchingScope = model.route == current.route
            let refreshing = matchingScope && current.view != model.viewID
            VStack(alignment: .leading, spacing: 12) {
                Text(current.asset.name).font(.title3)
                PreviewContent(asset: current.asset, model: model, quickPlayback: playbackOptions(for: current))
                    .id(current.asset.id)
                if matchingScope, let index = current.index, model.canPreview(at: index, in: current.view) {
                    QuickPreviewStrip(model: model, index: index, snapshot: current.view, select: chooseQuickPreview)
                }
                HStack {
                    Button("上一项", systemImage: "chevron.left") { moveQuickPreview(-1) }
                        .keyboardShortcut(.leftArrow, modifiers: [])
                        .disabled(position.map { model.canPreview(at: $0 - 1, in: current.view) } != true)
                    Button("下一项", systemImage: "chevron.right") { moveQuickPreview(1) }
                        .keyboardShortcut(.rightArrow, modifiers: [])
                        .disabled(position.map { model.canPreview(at: $0 + 1, in: current.view) } != true)
                    if quickTarget != nil || refreshing {
                        ProgressView().controlSize(.small).accessibilityLabel("正在读取素材")
                    } else if !matchingScope || position == nil {
                        Text(matchingScope ? "当前筛选中无法定位这项素材" : "素材范围已改变")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    Spacer()
                    Button("关闭", action: closeQuickPreview).keyboardShortcut(.cancelAction)
                }
            }
            .padding(18).frame(minWidth: 480, idealWidth: 640)
            .task(id: quickTarget) {
                guard let target = quickTarget else { return }
                let asset = await model.previewAsset(at: target, in: current.view)
                guard !Task.isCancelled, quickPreview?.view == current.view, quickTarget == target else { return }
                if let asset { showQuickPreview(asset, at: target, from: current) }
                quickTarget = nil
            }
            .task(id: model.viewID) {
                let revision = model.viewID
                guard var active = quickPreview, active.view != revision, active.route == model.route else { return }
                quickTarget = nil
                quickWarmup.clear()
                let position = await model.previewPosition(of: active.asset, previous: active.index, in: revision, route: active.route)
                guard !Task.isCancelled, model.viewID == revision, model.route == active.route,
                      quickPreview?.view == active.view, quickPreview?.asset.id == active.asset.id else { return }
                active.index = position
                active.view = revision
                quickPreview = active
            }
            .onReceive(NotificationCenter.default.publisher(for: NSApplication.didResignActiveNotification)) { _ in
                quickWarmup.clear()
            }
            .onDisappear { quickWarmup.clear() }
        }
    }

    private func playbackOptions(for current: QuickPreviewSelection) -> QuickPreviewPlayback {
        QuickPreviewPlayback(delay: current.autoplayDelay, takePrepared: {
            quickWarmup.take(for: current.asset, in: current.view,
                             offline: model.catalog?.roots.first(where: { $0.id == current.asset.root })?.available == false)
        }, onFirstFrame: { player in
            guard NSApp.isActive, let index = current.index, model.viewID == current.view, quickTarget == nil,
                  quickPreview?.asset.id == current.asset.id else { return }
            quickWarmup.schedule(next: index + current.direction, in: current.view, model: model, whilePlaying: player)
        })
    }

    private func moveQuickPreview(_ offset: Int) {
        guard let current = quickPreview, let position = quickTarget ?? current.index else { return }
        chooseQuickPreview(position + offset)
    }

    private func chooseQuickPreview(_ target: Int) {
        guard let current = quickPreview, target != (quickTarget ?? current.index),
              model.canPreview(at: target, in: current.view) else { return }
        if let asset = model.asset(at: target) {
            quickTarget = nil
            showQuickPreview(asset, at: target, from: current)
        } else {
            quickWarmup.clear()
            quickTarget = target
        }
    }

    private func showQuickPreview(_ asset: Asset, at position: Int, from current: QuickPreviewSelection) {
        quickWarmup.retain(for: asset, in: current.view)
        let direction = current.index.map { position < $0 ? -1 : 1 } ?? current.direction
        quickPreview = QuickPreviewSelection(asset: asset, index: position, view: current.view, route: current.route,
                                             autoplayDelay: .milliseconds(40), direction: direction)
    }

    private func closeQuickPreview() {
        quickWarmup.clear()
        quickTarget = nil
        quickPreview = nil
    }

    @ViewBuilder
    private var searchableWorkspace: some View {
        let scopes = model.availableSearchScopes
        let text = Binding(get: { model.route.search }, set: { model.search($0, debounce: true) })
        let stack = workspaceContent
            .searchable(text: text, prompt: Text(model.route.mode == "assistant" ? "在 AI 搜索结果中查找" : "搜索名称、路径或标签"))
        if scopes.count > 1 {
            stack.searchScopes(Binding(get: { model.route.currentSearchScope }, set: {
                model.search(model.route.search, scope: $0)
            })) {
                ForEach(scopes) { scope in Text(model.searchScopeLabel(scope)).tag(scope) }
            }
            .onSubmit(of: .search) { model.search(model.route.search) }
        } else {
            stack.onSubmit(of: .search) { model.search(model.route.search) }
        }
    }

    private var workspaceContent: some View {
        VStack(spacing: 0) {
            if !model.tabs.isEmpty { tabBar }
            if model.catalog?.roots.isEmpty != false {
                ContentUnavailableView {
                    Label("连接素材库", systemImage: "folder.badge.plus")
                } description: {
                    Text("连接本机文件夹或 NAS，建立索引后即可浏览原素材。")
                } actions: {
                    Button("选择文件夹…", action: model.chooseFolder).buttonStyle(.borderedProminent)
                    Button("SMB 地址…", action: connectShare)
                }
            } else if model.route.mode == "trash" {
                trashView
            } else {
                browseControls
                if !model.route.filters.query.isEmpty { appliedFilters }
                if model.route.hasSearch { searchSummary }
                if model.total == 0 && model.folders.isEmpty {
                    if model.searchPending {
                        ProgressView("正在搜索…").frame(maxWidth: .infinity, maxHeight: .infinity)
                    } else {
                        ContentUnavailableView {
                            Label("未找到素材", systemImage: "magnifyingglass")
                        } description: {
                            Text(model.route.hasSearch ? "可扩大搜索范围，或调整关键词与筛选。" : "可以调整筛选，或打开其他文件夹。")
                        } actions: {
                            if model.route.hasSearch {
                                if model.availableSearchScopes.contains(.all) && model.route.currentSearchScope != .all {
                                    Button("搜索全部素材库") { model.search(model.route.search, scope: .all) }
                                }
                                Button("清除关键词") { model.search("") }
                            }
                        }
                    }
                } else {
                    AssetGrid(model: model, confirmTrash: confirmTrash, rename: rename, quickLook: { asset, index in
                        guard model.canPreview(at: index, in: model.viewID), model.asset(at: index)?.id == asset.id else { return }
                        quickTarget = nil
                        quickPreview = QuickPreviewSelection(asset: asset, index: index, view: model.viewID, route: model.route)
                    })
                }
            }
            footer
        }
    }

    private var searchSummary: some View {
        HStack(spacing: 8) {
            Text(model.searchScopeLabel(model.route.currentSearchScope))
                .font(.callout).foregroundStyle(.secondary).lineLimit(1)
            if model.searchPending && (model.total > 0 || !model.folders.isEmpty) {
                ProgressView().controlSize(.small)
            }
            Spacer()
            if model.total > 0 {
                Button("交给 AI 助手", systemImage: "sparkles") {
                    if model.referenceCurrentSearch() { openWindow(id: "assistant") }
                }
                .controlSize(.small)
                .disabled(!model.canReferenceSearch)
            }
        }
        .padding(.horizontal, 12).padding(.vertical, 5)
    }

    private var folderSearchRequest: FolderSearchRequest {
        FolderSearchRequest(query: SidebarFolderMatches.query(folderSearch),
                            revision: model.catalog?.directoryRevision.map(String.init) ?? model.catalog?.browseRevisions["items"],
                            hasDirectories: model.catalog?.directoryEntries != nil)
    }

    private var sidebar: some View {
        let tags = model.catalog?.tags ?? []
        let query = tagSearch.trimmingCharacters(in: .whitespacesAndNewlines)
        let shownTags = query.isEmpty ? tags : tags.filter { $0.tag.localizedStandardContains(query) }
        return WorkspaceVerticalSplit(pane: .tags, preferredHeight: model.paneHeightBinding(.tags)) { _ in
            directorySidebar
        } lower: {
            VStack(spacing: 0) {
                sidebarSearch("筛选标签", text: $tagSearch)
                List {
                    Section("标签") {
                        if shownTags.isEmpty {
                            Text(query.isEmpty ? "暂无标签" : "未找到匹配的标签").font(.caption).foregroundStyle(.secondary)
                        }
                        ForEach(shownTags) { tag in
                            sidebarRow(tag.tag, symbol: "tag", count: tag.count,
                                       active: model.route.mode == "tag" && model.route.folder == tag.tag) {
                                model.navigate(Route(folder: tag.tag, mode: "tag"))
                            }
                        }
                    }
                }
                .listStyle(.sidebar)
            }
        }
        .navigationTitle("素材中心")
    }

    private var directorySidebar: some View {
        let request = folderSearchRequest
        let searching = !request.query.isEmpty
        return VStack(spacing: 0) {
            sidebarSearch("搜索文件夹", text: $folderSearch)
            ZStack {
                // 保留原目录树实例，使搜索结束时展开状态和滚动位置仍在。
                librarySidebar.opacity(searching ? 0 : 1)
                    .allowsHitTesting(!searching).accessibilityHidden(searching)
                if searching { folderSearchResults(request) }
            }
        }
        .task(id: request) { await findSidebarFolders(request) }
    }

    private func sidebarSearch(_ title: String, text: Binding<String>) -> some View {
        HStack(spacing: 6) {
            Image(systemName: "magnifyingglass").foregroundStyle(.secondary).accessibilityHidden(true)
            TextField(title, text: text).textFieldStyle(.plain).accessibilityLabel(Text(title))
            if !text.wrappedValue.isEmpty {
                Button {
                    text.wrappedValue = ""
                } label: {
                    Image(systemName: "xmark.circle.fill").foregroundStyle(.secondary)
                }
                .buttonStyle(.plain)
                .accessibilityLabel("清除\(title)")
            }
        }
        .padding(.vertical, 6)
        .padding(.horizontal, 8)
        .background(.quaternary, in: RoundedRectangle(cornerRadius: 7))
        .padding(.horizontal, 8)
        .padding(.vertical, 5)
    }

    private func findSidebarFolders(_ request: FolderSearchRequest) async {
        guard !request.query.isEmpty, let catalog = model.catalog else {
            folderMatches = nil
            matchedFolderSearch = nil
            return
        }
        try? await Task.sleep(for: .milliseconds(120))
        guard !Task.isCancelled else { return }
        let search = Task.detached(priority: .userInitiated) {
            SidebarFolderMatches.find(request.query, roots: catalog.roots, directories: catalog.directories)
        }
        let matches = await withTaskCancellationHandler {
            await search.value
        } onCancel: {
            search.cancel()
        }
        guard !Task.isCancelled, request == folderSearchRequest else { return }
        folderMatches = matches
        matchedFolderSearch = request
    }

    @ViewBuilder private func folderSearchResults(_ request: FolderSearchRequest) -> some View {
        if matchedFolderSearch == request, let folderMatches {
            let roots = (model.catalog?.roots ?? []).filter {
                folderMatches.libraries.contains($0.id) || folderMatches.folders[$0.id] != nil
            }
            if roots.isEmpty {
                Text("未找到匹配的文件夹").font(.caption).foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                List {
                    ForEach(roots) { library in
                        Section(library.name) {
                            if folderMatches.libraries.contains(library.id) {
                                sidebarRow(library.name, symbol: library.available == false ? "externaldrive.badge.exclamationmark" : "externaldrive",
                                           count: library.count,
                                           active: model.route.mode == "folder" && model.route.root == library.id && model.route.folder.isEmpty) {
                                    model.openFolder(root: library.id, folder: "")
                                }
                            }
                            ForEach(folderMatches.folders[library.id] ?? []) { folder in
                                sidebarRow(folder.name, symbol: "folder", count: folder.count,
                                           active: model.route.mode == "folder" && model.route.root == folder.root &&
                                               model.route.folder == folder.folder,
                                           detail: folder.parent.isEmpty ? nil : folder.parent) {
                                    model.openFolder(root: folder.root, folder: folder.folder)
                                }
                            }
                        }
                    }
                }
                .listStyle(.sidebar)
            }
        } else {
            ProgressView().controlSize(.small).accessibilityLabel("正在搜索文件夹")
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }

    private var librarySidebar: some View {
        List {
            if let catalog = model.catalog {
                Section("素材库") {
                    ForEach(LibraryModel.views, id: \.mode) { view in
                        sidebarRow(view.name, symbol: view.image, count: count(view.mode, in: catalog),
                                   active: model.route.mode == view.mode) {
                            model.navigate(Route(mode: view.mode))
                        }
                    }
                }
                Section("已连接") {
                    ForEach(catalog.roots) { library in
                        DisclosureGroup(isExpanded: folderExpansion(root: library.id, folder: "")) {
                            ForEach(model.branches[library.id] ?? []) { branch in
                                SidebarDirectory(branch: branch, expansion: {
                                    folderExpansion(root: $0.root, folder: $0.folder)
                                }) { folder in
                                    sidebarRow(folder.name, symbol: "folder", count: folder.count,
                                               active: model.route.mode == "folder" && model.route.root == folder.root &&
                                                   model.route.folder == folder.folder) {
                                        model.openFolder(root: folder.root, folder: folder.folder)
                                    }
                                }
                            }
                        } label: {
                            sidebarRow(library.name, symbol: library.available == false ? "externaldrive.badge.exclamationmark" : "externaldrive",
                                       count: library.count, active: model.route.mode == "folder" &&
                                           model.route.root == library.id && model.route.folder.isEmpty) {
                                model.openFolder(root: library.id, folder: "")
                            }
                            .contextMenu {
                                if library.smbAddress != nil {
                                    Button("重试 SMB 连接") { Task { await model.connectShare(root: library.id) } }
                                }
                                Button("同步共享标签") { Task { await model.perform("sync-tags", ["force": true]) } }
                                if library.sharedTags == 0 {
                                    Button("启用共享标签") { Task { await model.perform("shared-enable", ["root": library.id]) } }
                                }
                                Button("断开素材库…", role: .destructive) {
                                    confirmation = Confirmation(title: "断开 \(library.name)？", detail: "从本机移除索引和本地收藏。") {
                                        Task { await model.disconnect(library) }
                                    }
                                }
                            }
                        }
                    }
                }
                if !model.pinned.isEmpty { savedSection("常用文件夹", items: model.pinned, symbol: "pin") }
                if !model.smart.isEmpty { savedSection("智能文件夹", items: model.smart, symbol: "folder.badge.gearshape") }
            }
        }
        .listStyle(.sidebar)
    }

    private func folderExpansion(root: Int, folder: String) -> Binding<Bool> {
        Binding(get: { model.isFolderExpanded(root: root, folder: folder) },
                set: { model.setFolderExpanded($0, root: root, folder: folder) })
    }

    private func sidebarRow(_ name: String, symbol: String, count: Int?, active: Bool,
                            detail: String? = nil, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            HStack {
                Label {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(name).lineLimit(1)
                        if let detail {
                            Text(detail).font(.caption2).foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
                        }
                    }
                } icon: {
                    Image(systemName: symbol)
                }
                Spacer(minLength: 4)
                if let count {
                    Text(count.formatted()).font(.caption).monospacedDigit().foregroundStyle(.secondary)
                        .fixedSize(horizontal: true, vertical: false)
                }
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .listRowBackground(active ? Color.accentColor.opacity(0.16) : nil)
    }

    private func savedSection(_ title: String, items: [SavedView], symbol: String) -> some View {
        Section(title) {
            ForEach(items) { item in
                sidebarRow(item.name, symbol: symbol, count: nil, active: model.route == item.route) { model.navigate(item.route) }
                    .contextMenu {
                        Button("移除", role: .destructive) {
                            model.pinned.removeAll { $0.id == item.id }
                            model.smart.removeAll { $0.id == item.id }
                            model.scheduleSave()
                        }
                    }
            }
        }
    }

    private func count(_ mode: String, in catalog: Catalog) -> Int? {
        switch mode {
        case "all": catalog.total
        case "favorite": catalog.favorites
        case "trash": catalog.trashCount
        default: catalog.kindCounts[mode, default: 0]
        }
    }

    private var tabBar: some View {
        ScrollView(.horizontal) {
            HStack(spacing: 6) {
                ForEach(model.tabs) { tab in
                    HStack(spacing: 6) {
                        Button {
                            model.selectTab(tab.id)
                        } label: {
                            Label(model.catalog?.roots.first { $0.id == tab.route.root }?.name ?? "素材库", systemImage: "externaldrive")
                                .lineLimit(1)
                        }.buttonStyle(.plain)
                        Button { model.closeTab(tab.id) } label: { Image(systemName: "xmark").font(.caption2) }
                            .buttonStyle(.plain).accessibilityLabel("关闭标签页")
                    }
                    .padding(.horizontal, 10).padding(.vertical, 6)
                    .background(model.active == tab.id ? Color.accentColor.opacity(0.16) : Color.clear, in: Capsule())
                }
                Menu("打开素材库标签页", systemImage: "plus") {
                    ForEach(model.catalog?.roots ?? []) { root in
                        Button(root.name) { model.openFolder(root: root.id, folder: "") }
                    }
                }
                .menuStyle(.borderlessButton)
                .menuIndicator(.hidden)
                .fixedSize()
            }.padding(.horizontal, 12).padding(.vertical, 5)
        }.scrollIndicators(.hidden)
    }

    private var browseControls: some View {
        HStack(spacing: 10) {
            if model.canUp {
                Button("上一级", systemImage: "arrow.up", action: model.up).labelStyle(.iconOnly)
            }
            Picker("类型", selection: routeBinding(\.kind)) {
                Text("全部类型").tag("all")
                Text("图片").tag("image")
                Text("视频").tag("video")
                Text("音频").tag("audio")
                Text("文档").tag("document")
                Text("字体").tag("font")
                Text("工程").tag("project")
                Text("压缩包").tag("archive")
                Text("其他").tag("other")
            }.labelsHidden().fixedSize()
            Picker("排序", selection: Binding(get: { model.route.listingSort }, set: { model.changeSort($0) })) {
                Text("最近修改").tag("modified")
                Text("名称").tag("name")
                Text("最大文件").tag("size")
                if model.route.hasSearch || model.route.searchSort != nil { Text("相关度").tag("relevance") }
            }.labelsHidden().fixedSize()
            Button(model.route.filters.query.isEmpty ? "筛选" : "已筛选", systemImage: "line.3.horizontal.decrease.circle") { showFilters = true }
            if model.route.mode == "folder" {
                Toggle("含子文件夹素材", isOn: routeBinding(\.recursive))
                    .toggleStyle(.checkbox)
            }
            Spacer()
            Slider(value: $model.preferences.thumbnailSize, in: 100...275)
                .frame(width: 85)
                .accessibilityLabel("缩略图大小")
                .onChange(of: model.preferences.thumbnailSize) { _, _ in model.scheduleSave() }
            Button {
                model.preferences.showList.toggle()
                model.scheduleSave()
            } label: {
                Label("切换素材视图", systemImage: model.preferences.showList ? "square.grid.2x2" : "list.bullet")
            }.labelStyle(.iconOnly)
        }
        .controlSize(.small)
        .padding(.horizontal, 12).padding(.vertical, 8)
        .background(.bar)
    }

    private var footer: some View {
        HStack {
            if model.busy { ProgressView().controlSize(.small) }
            if model.status.isEmpty {
                Text("\((model.route.mode == "trash" ? model.trash.count : model.total).formatted()) 项素材")
                if !model.selected.isEmpty { Text("已选 \(model.selected.count.formatted()) 项") }
                if model.byteCount > 0 { Text(ByteCountFormatter.string(fromByteCount: model.byteCount, countStyle: .file)) }
            } else { Text(model.status).lineLimit(1) }
            Spacer()
        }
        .font(.caption).foregroundStyle(.secondary)
        .padding(.horizontal, 12).padding(.vertical, 5)
        .background(.bar)
    }

    private var appliedFilters: some View {
        let filters = model.route.filters
        return ScrollView(.horizontal) {
            HStack(spacing: 6) {
                if !filters.extensions.isEmpty {
                    filterChip("扩展名", filters.extensions.replacingOccurrences(of: ",", with: "、")) { $0.extensions = "" }
                }
                if !filters.colors.isEmpty {
                    let labels = FilterSheet.colors.compactMap { filters.colors.contains($0.0) ? $0.1 : nil }
                    filterChip("色系", labels.joined(separator: "、")) { $0.colors = [] }
                }
                if !filters.shape.isEmpty {
                    let shape = ["landscape": "横版", "portrait": "竖版", "square": "方形"][filters.shape] ?? filters.shape
                    filterChip("形状", shape) { $0.shape = "" }
                }
                if !filters.rating.isEmpty {
                    let rating = filters.rating == "0" ? "未评分" :
                        filters.rating.hasSuffix("+") ? "\(filters.rating.dropLast()) 星及以上" : "\(filters.rating) 星"
                    filterChip("评分", rating) { $0.rating = "" }
                }
                if !filters.minSize.isEmpty || !filters.maxSize.isEmpty {
                    filterChip("大小", filterRange(filters.minSize, filters.maxSize) + " MB") {
                        $0.minSize = ""; $0.maxSize = ""
                    }
                }
                if !filters.from.isEmpty || !filters.through.isEmpty {
                    filterChip("修改日期", filterRange(filters.from, filters.through)) { $0.from = ""; $0.through = "" }
                }
                if !filters.minWidth.isEmpty || !filters.maxWidth.isEmpty || !filters.minHeight.isEmpty || !filters.maxHeight.isEmpty {
                    let width = filters.minWidth.isEmpty && filters.maxWidth.isEmpty ? "" : "宽 \(filterRange(filters.minWidth, filters.maxWidth))"
                    let height = filters.minHeight.isEmpty && filters.maxHeight.isEmpty ? "" : "高 \(filterRange(filters.minHeight, filters.maxHeight))"
                    filterChip("尺寸", [width, height].filter { !$0.isEmpty }.joined(separator: " · ")) {
                        $0.minWidth = ""; $0.maxWidth = ""; $0.minHeight = ""; $0.maxHeight = ""
                    }
                }
                Button("清除高级筛选") { changeAppliedFilters { $0 = Filters() } }.buttonStyle(.borderless)
            }.controlSize(.small).padding(.horizontal, 12).padding(.vertical, 4)
        }
        .scrollIndicators(.hidden)
        .accessibilityLabel("已应用的高级筛选")
        .background(.bar)
    }

    private func filterChip(_ name: String, _ value: String, remove: @escaping (inout Filters) -> Void) -> some View {
        Button {
            changeAppliedFilters(remove)
        } label: {
            HStack(spacing: 5) {
                Text("\(name) \(value)").lineLimit(1)
                Image(systemName: "xmark").font(.caption2)
            }
        }.help("移除\(name)筛选").accessibilityLabel("移除\(name)筛选").accessibilityValue(value)
    }

    private func changeAppliedFilters(_ change: (inout Filters) -> Void) {
        var target = model.route
        change(&target.filters)
        model.changeQuery(target)
    }

    private func filterRange(_ minimum: String, _ maximum: String) -> String {
        minimum.isEmpty ? "≤ \(maximum)" : maximum.isEmpty ? "≥ \(minimum)" : "\(minimum) – \(maximum)"
    }

    private var trashView: some View {
        List(model.trash) { asset in
            HStack {
                Label(asset.name, systemImage: "doc")
                Spacer()
                Button("还原") { Task { await model.restore(asset, purge: false) } }
                Button("彻底删除…", role: .destructive) {
                    confirmation = Confirmation(title: "彻底删除 \(asset.name)？", detail: "这项操作无法撤销。") {
                        Task { await model.restore(asset, purge: true) }
                    }
                }
            }
        }
    }

    @ToolbarContentBuilder
    private var toolbar: some ToolbarContent {
        ToolbarItemGroup(placement: .navigation) {
            Button("后退", systemImage: "chevron.left") { model.travel(-1) }.disabled(!model.canBack)
            Button("前进", systemImage: "chevron.right") { model.travel(1) }.disabled(!model.canForward)
        }
        ToolbarItemGroup(placement: .primaryAction) {
            if model.catalog?.roots.isEmpty == false {
                Menu("素材库管理", systemImage: "folder.badge.plus") {
                    Button("连接文件夹…", action: model.chooseFolder)
                    Button("连接 SMB 地址…", action: connectShare)
                    if let library = model.currentLibrary {
                        Button("刷新当前文件夹") { Task { await model.scan(path: library.path, reconcile: true) } }
                        Button("固定当前文件夹…") { saveView(smart: false) }.disabled(model.route.mode == "assistant")
                        Button("保存为智能文件夹…") { saveView(smart: true) }.disabled(model.route.mode == "assistant")
                    }
                }
                .disabled(model.busy)
                Button("AI 助手", systemImage: "sparkles") { openWindow(id: "assistant") }
            }
            Button("预览与详情", systemImage: "sidebar.right") { showInspector.toggle() }
            SettingsLink { Label("设置", systemImage: "gearshape") }
        }
    }

    private func routeBinding<T>(_ key: WritableKeyPath<Route, T>) -> Binding<T> {
        Binding(get: { model.route[keyPath: key] }, set: { value in
            var changed = model.route
            changed[keyPath: key] = value
            model.changeQuery(changed)
        })
    }

    private func connectShare() {
        input = Input(title: "连接共享素材库", label: "SMB 地址", initial: "smb://") { address in
            Task { await model.connectShare(address) }
        }
    }
    private func rename(_ asset: Asset) {
        let name = (asset.name as NSString).deletingPathExtension
        input = Input(title: "重命名素材", label: "名称", initial: name) { value in
            Task { await model.edit("rename", assets: [asset], values: ["stem": value]) }
        }
    }
    private func saveView(smart: Bool) {
        input = Input(title: smart ? "保存智能文件夹" : "固定文件夹", label: "名称", initial: model.contents) { value in
            model.keepView(value, smartView: smart)
        }
    }
    private func confirmTrash(_ assets: [Asset]) {
        guard !assets.isEmpty else { return }
        confirmation = Confirmation(title: "移入素材回收站？", detail: "将 \(assets.count) 项原素材移入所在素材库的回收站。") {
            Task { await model.edit("recycle", assets: assets) }
        }
    }

    private func receiveFolders(_ providers: [NSItemProvider]) -> Bool {
        let items = providers.filter { $0.hasItemConformingToTypeIdentifier(UTType.fileURL.identifier) }
        guard !items.isEmpty, !model.busy else { return false }
        Task {
            for item in items {
                let url: URL? = await withCheckedContinuation { continuation in
                    item.loadItem(forTypeIdentifier: UTType.fileURL.identifier, options: nil) { value, _ in
                        if let url = value as? URL { continuation.resume(returning: url) }
                        else if let data = value as? Data {
                            continuation.resume(returning: URL(dataRepresentation: data, relativeTo: nil))
                        } else { continuation.resume(returning: nil) }
                    }
                }
                if let url, url.isFileURL {
                    let directory = await Task.detached { (try? url.resourceValues(forKeys: [.isDirectoryKey]).isDirectory) == true }.value
                    if directory { await model.scan(path: url.path) }
                }
            }
        }
        return true
    }
}

private struct SidebarDirectory<Row: View>: View {
    let branch: FolderBranch
    let expansion: (CatalogFolder) -> Binding<Bool>
    let row: (CatalogFolder) -> Row

    var body: some View {
        if let children = branch.children {
            DisclosureGroup(isExpanded: expansion(branch.folder)) {
                ForEach(children) { child in
                    SidebarDirectory(branch: child, expansion: expansion, row: row)
                }
            } label: {
                row(branch.folder)
            }
        } else {
            row(branch.folder)
        }
    }
}

struct TextEntry: View {
    @Environment(\.dismiss) private var dismiss
    let title: String
    let label: String
    let initial: String
    let accept: (String) -> Void
    @State private var text = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(title).font(.headline)
            TextField(label, text: $text)
            HStack {
                Spacer()
                Button("取消") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("确定") {
                    dismiss()
                    accept(text.trimmingCharacters(in: .whitespacesAndNewlines))
                }
                .keyboardShortcut(.defaultAction)
                .disabled(text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }
        }
        .padding(18).frame(width: 380)
        .onAppear { text = initial }
    }
}
