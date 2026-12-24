import AVKit
import SwiftUI

struct PlayerSurface: NSViewRepresentable {
    let player: AVPlayer
    var onFirstFrame: ((AVPlayer) -> Void)? = nil

    func makeNSView(context: Context) -> PreviewPlayerView {
        PreviewPlayerView()
    }
    func updateNSView(_ view: PreviewPlayerView, context: Context) {
        view.display(player, onFirstFrame: onFirstFrame)
    }
    static func dismantleNSView(_ view: PreviewPlayerView, coordinator: ()) {
        view.detachPlayer()
    }
}

final class PreviewPlayerView: AVPlayerView {
    private var frameObservation: NSKeyValueObservation?

    func display(_ current: AVPlayer, onFirstFrame: ((AVPlayer) -> Void)?) {
        guard player !== current else { return }
        frameObservation = nil
        controlsStyle = .inline
        videoGravity = .resizeAspect
        player = current
        guard let onFirstFrame else { return }
        frameObservation = observe(\.isReadyForDisplay, options: [.initial, .new]) { [weak current] view, _ in
            Task { @MainActor [weak view] in
                guard let view, let current, view.player === current, view.isReadyForDisplay,
                      view.frameObservation != nil else { return }
                view.frameObservation = nil
                onFirstFrame(current)
            }
        }
    }

    func detachPlayer() {
        frameObservation = nil
        player = nil
    }
}

@MainActor
final class MediaPreview: ObservableObject {
    enum Readiness: String { case source, player }
    struct Prepared {
        let player: AVPlayer
        let lease: String?
        let service: LibraryService
    }

    @Published private(set) var player: AVPlayer?
    @Published private(set) var preparing = false
    @Published private(set) var error: String?
    private var playback: Task<Void, Never>?
    private var observation: NSKeyValueObservation?
    private var openingPlayer: AVPlayer?
    private var lease: String?
    private var service: LibraryService?
    private var generation = UUID()
    private var onReadiness: ((Readiness) -> Void)?

    func play(_ asset: Asset, using connection: LibraryService, offline: Bool, startAt: Int? = nil,
              localPreview: String? = nil, startDelay: Duration = .zero,
              warmOnly: Bool = false,
              onReadiness: ((Readiness) -> Void)? = nil) {
        stop()
        service = connection
        self.onReadiness = onReadiness
        error = nil
        let token = generation
        preparing = true
        playback = Task {
            do {
                // 快速换片时让已取消的素材在创建解码器或读取 NAS 之前退出。
                if startDelay > .zero { try await Task.sleep(for: startDelay) }
                guard token == generation, !Task.isCancelled else { return }
                let source: MediaPath
                if let localPreview {
                    source = MediaPath(path: localPreview, lease: nil, mode: "file", offsetMS: nil)
                } else {
                    // 实际播放的音视频选源走独立线程，避免等待批量缩略图和工程预览。
                    source = try await connection.call("source", asset.identity.merging([
                        "readable": !offline, "media_only": asset.media, "warm_only": warmOnly,
                    ]) { _, value in value })
                }
                guard token == generation, !Task.isCancelled else {
                    release(source.lease, using: connection)
                    return
                }
                prepare(source, asset: asset, using: connection, token: token,
                        canFallback: !offline && localPreview == nil && !warmOnly, startAt: startAt, warmOnly: warmOnly)
            } catch {
                guard token == generation, !Task.isCancelled else { return }
                self.error = error.localizedDescription
                preparing = false
            }
        }
    }

    private func prepare(_ source: MediaPath, asset: Asset, using connection: LibraryService, token: UUID,
                         canFallback: Bool, startAt: Int?, warmOnly: Bool = false) {
        guard let url = source.url else {
            release(source.lease, using: connection)
            preparing = false
            error = "暂无可用的预览。"
            return
        }
        lease = source.lease
        onReadiness?(.source)
        let item = AVPlayerItem(url: url)
        let player = AVPlayer(playerItem: item)
        openingPlayer = player
        observation = item.observe(\.status, options: [.initial, .new]) { [weak self] item, _ in
            Task { @MainActor [weak self] in
                guard let self, token == generation, openingPlayer === player, observation != nil else { return }
                if item.status == .readyToPlay {
                    observation = nil
                    if let startAt {
                        let relative = max(0, startAt - (source.offsetMS ?? 0))
                        if relative > 0 {
                            let target = CMTime(value: Int64(relative), timescale: 1000)
                            let moved: Bool = await withCheckedContinuation { continuation in
                                player.seek(to: target, toleranceBefore: .zero, toleranceAfter: .zero) {
                                    continuation.resume(returning: $0)
                                }
                            }
                            guard token == generation else { return }
                            if !moved {
                                if canFallback {
                                    release(lease, using: connection)
                                    lease = nil
                                    fallback(asset, using: connection, token: token, previous: source.mode ?? "original", startAt: startAt)
                                } else {
                                    preparing = false
                                    error = "无法定位到指定片段。"
                                }
                                return
                            }
                        }
                    }
                    if warmOnly, player.status == .readyToPlay {
                        // 用暂停的播放器准备解码管线，真正切到该素材时才开始播放。
                        let _: Bool = await withCheckedContinuation { continuation in
                            player.preroll(atRate: 1) { continuation.resume(returning: $0) }
                        }
                        guard token == generation else { return }
                    }
                    openingPlayer = nil
                    preparing = false
                    onReadiness?(.player)
                    self.player = player
                    if !warmOnly { player.play() }
                } else if item.status == .failed {
                    observation = nil
                    openingPlayer = nil
                    release(lease, using: connection, invalid: !warmOnly)
                    lease = nil
                    if canFallback {
                        fallback(asset, using: connection, token: token, previous: source.mode ?? "original", startAt: startAt)
                    } else {
                        preparing = false
                        error = "无法播放此预览。"
                    }
                }
            }
        }
    }

    private func fallback(_ asset: Asset, using connection: LibraryService, token: UUID, previous: String, startAt: Int?) {
        playback = Task {
            do {
                var arguments = asset.identity
                arguments["previous"] = previous
                arguments["force_video_encoding"] = true
                if let startAt, startAt > 0 { arguments["seek_ms"] = startAt }
                let reply: MediaPath = try await connection.call("playback", arguments)
                guard token == generation, !Task.isCancelled else {
                    release(reply.lease, using: connection)
                    return
                }
                prepare(reply, asset: asset, using: connection, token: token, canFallback: false, startAt: startAt)
            } catch {
                guard token == generation else { return }
                self.error = error.localizedDescription
                preparing = false
            }
        }
    }

    func takePrepared() -> Prepared? {
        guard let player, let service, player.rate == 0, player.currentItem?.status == .readyToPlay else { return nil }
        let result = Prepared(player: player, lease: lease, service: service)
        self.player = nil
        lease = nil
        stop()
        return result
    }

    func playPrepared(_ prepared: Prepared, onReadiness: ((Readiness) -> Void)? = nil) {
        stop()
        service = prepared.service
        lease = prepared.lease
        onReadiness?(.source)
        onReadiness?(.player)
        player = prepared.player
        prepared.player.play()
    }

    func stop() {
        generation = UUID()
        playback?.cancel()
        playback = nil
        observation = nil
        openingPlayer?.cancelPendingPrerolls()
        openingPlayer?.replaceCurrentItem(with: nil)
        openingPlayer = nil
        player?.pause()
        player = nil
        if let service { release(lease, using: service) }
        lease = nil
        onReadiness = nil
        preparing = false
        error = nil
    }

    private func release(_ lease: String?, using service: LibraryService, invalid: Bool = false) {
        guard let lease else { return }
        Task { let _: Acknowledgement? = try? await service.call("stream-release", ["lease": lease, "invalid": invalid]) }
    }
}

struct Inspector: View {
    @ObservedObject var model: LibraryModel
    var playbackSuspended = false
    @State private var tags = ""
    @State private var defaultTags = ""
    @State private var editingAsset: Int?

    @ViewBuilder var body: some View {
        if let asset = model.selection, model.selected.count == 1 {
            VSplitView {
                GeometryReader { geometry in
                    ScrollView {
                        PreviewContent(asset: asset, model: model,
                                       surfaceHeight: max(52, geometry.size.height - 24),
                                       playbackSuspended: playbackSuspended)
                            .padding(12)
                    }
                }
                .frame(minHeight: 76, idealHeight: 220)
                details.frame(minHeight: 76)
            }
        } else {
            details
        }
    }

    private var details: some View {
        ScrollView {
            if let asset = model.selection {
                VStack(alignment: .leading, spacing: 12) {
                    if model.selected.count == 1 {
                        Text(asset.name).font(.headline).textSelection(.enabled)
                        Text(asset.path).font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                        HStack {
                            Button {
                                Task { await model.edit("update", assets: [asset], values: ["favorite": asset.favorite != 1]) }
                            } label: {
                                Label("收藏", systemImage: asset.favorite == 1 ? "star.fill" : "star")
                            }
                            Button("在 Finder 中显示", systemImage: "folder") {
                                NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: asset.path)])
                            }
                            .labelStyle(.iconOnly)
                        }
                    } else {
                        Label("已选 \(model.selected.count.formatted()) 项素材", systemImage: "checkmark.rectangle.stack")
                    }
                    Divider()
                    ratings
                    Text("共享标签").font(.headline)
                    TextField(model.selected.count == 1 ? "使用逗号分隔标签" : "输入要追加或移除的标签", text: $tags, axis: .vertical)
                        .lineLimit(2...5)
                        .textFieldStyle(.roundedBorder)
                    if model.selected.count == 1 {
                        Button("保存标签") {
                            let value = tags, base = defaultTags
                            Task {
                                if await model.edit("update", assets: [asset], values: ["tags": value, "base_tags": base]) {
                                    model.clearTagDraft(for: asset, submitted: value)
                                    if model.selection?.id == asset.id && tags == value {
                                        defaultTags = model.selection?.tags ?? value
                                        tags = defaultTags
                                    }
                                }
                            }
                        }
                        .disabled(tags == defaultTags)
                    } else {
                        HStack {
                            Button("追加") { editTags("append") }
                            Button("移除") { editTags("remove") }
                        }
                        .disabled(cleanTags.isEmpty)
                    }
                }
                .padding(14)
                .onChange(of: InspectKey(ids: model.selected.map(\.id), tags: asset.tags), initial: true) { old, new in
                    if old.ids != new.ids || editingAsset != (new.ids.count == 1 ? asset.id : nil) {
                        editingAsset = new.ids.count == 1 ? asset.id : nil
                        let draft = editingAsset == nil ? nil : model.tagDraft(for: asset)
                        defaultTags = draft?.baseline ?? (editingAsset == nil ? "" : new.tags ?? "")
                        tags = draft?.text ?? defaultTags
                    } else if tags == defaultTags && editingAsset != nil {
                        defaultTags = new.tags ?? ""
                        tags = defaultTags
                    }
                }
                .onChange(of: tags) { _, value in
                    if editingAsset == asset.id, model.selected.count == 1 {
                        model.rememberTagDraft(for: asset, text: value, baseline: defaultTags)
                    }
                }
            } else if let folder = model.highlightedFolder {
                VStack(alignment: .leading, spacing: 10) {
                    Label(folder.name, systemImage: "folder").font(.headline)
                    Text("\(folder.count.formatted()) 项素材")
                    Button("打开文件夹") { model.openFolder(root: folder.root, folder: folder.folder) }
                }
                .padding(16)
            } else {
                ContentUnavailableView("选择素材查看详情", systemImage: "sidebar.right")
                    .padding(.top, 32)
            }
        }
    }

    struct InspectKey: Equatable { let ids: [Int]; let tags: String? }

    private var ratings: some View {
        let rating = model.selected.first?.rating ?? 0
        return HStack(spacing: 6) {
            ForEach(1...5, id: \.self) { value in
                Button {
                    Task { await model.edit("rating", assets: model.selected, values: ["rating": value]) }
                } label: {
                    Image(systemName: value <= rating ? "star.fill" : "star")
                }
                .accessibilityLabel("\(value) 星")
                .buttonStyle(.plain)
            }
            Button("清除评分") {
                Task { await model.edit("rating", assets: model.selected, values: ["rating": 0]) }
            }
            .buttonStyle(.link)
        }
    }

    private var cleanTags: [String] {
        tags.split { ",，\n".contains($0) }.map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
    }

    private func editTags(_ mode: String) {
        let values = cleanTags, assets = model.selected
        Task { await model.edit("tags", assets: assets, values: ["tags": values, "mode": mode]) }
    }
}

struct PreviewContent: View {
    let asset: Asset
    @ObservedObject var model: LibraryModel
    var startAt: Int? = nil
    var surfaceHeight: CGFloat? = nil
    var quickPlayback: QuickPreviewPlayback? = nil
    var playbackSuspended = false
    @StateObject private var playback = MediaPreview()
    @State private var displayedVideo: ObjectIdentifier?
    @State private var poster: NSImage?
    @State private var layerPoster: NSImage?
    @State private var info: MediaInfo?
    @State private var posters = PosterStore()
    @State private var meshTask: Task<Void, Never>?
    @State private var meshView = 0
    @State private var meshError: String?
    @State private var meshPlaybackTask: Task<Void, Never>?
    @State private var meshPlaybackGeneration = UUID()
    @State private var meshClipID: Int?
    @State private var meshOffset = 0
    @State private var meshPlaying = false
    @State private var meshSampled = false
    @State private var meshAnimationError: String?
    @State private var pageTask: Task<Void, Never>?
    @State private var idmlPageAsset: Asset?
    @State private var documentRenderTask: Task<Void, Never>?
    @State private var pageIndex = 0
    @State private var pageNumber = "1"
    @State private var pageError: String?
    @State private var animateFrame: Int?
    @State private var animateKeys: [Int]?
    @State private var animateKeysMessage: String?
    @State private var showAnimateKeys = false
    @State private var animation: NSImage?
    @State private var animationPlaying = false
    @State private var animationTask: Task<Void, Never>?
    @State private var frameTask: Task<Void, Never>?
    @State private var animationSequence: ImageAnimation?
    @State private var animationError: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            ZStack {
                RoundedRectangle(cornerRadius: 8).fill(asset.media ? Color.black : Color(nsColor: .controlBackgroundColor))
                if let player = playback.player {
                    PlayerSurface(player: player, onFirstFrame: asset.kind == "video" ? { ready in
                        displayedVideo = ObjectIdentifier(ready)
                        quickPlayback?.onFirstFrame(ready)
                    } : nil)
                    // 播放器就绪时可能还没有视频帧，先留住封面，避免切换时闪黑。
                    if asset.kind == "video", displayedVideo != ObjectIdentifier(player), let displayed = layerPoster ?? poster {
                        Image(nsImage: displayed).resizable().scaledToFit().allowsHitTesting(false)
                    }
                } else {
                    if let animation, animationSequence != nil {
                        Image(nsImage: animation).resizable().scaledToFit()
                    } else if let animation, animationPlaying {
                        AnimatedPreviewSurface(image: animation)
                    } else if let displayed = layerPoster ?? poster {
                        Image(nsImage: displayed).resizable().scaledToFit()
                    } else {
                        Image(systemName: asset.kind == "audio" ? "waveform" : "photo")
                            .font(.system(size: 32)).foregroundStyle(.secondary)
                    }
                    if playback.preparing {
                        ProgressView().padding(12).background(.regularMaterial, in: Circle())
                    } else if asset.media || (info?.motion_preview == true && (!offline || info?.motion_preview_cached == true)),
                              let service = model.service {
                        Button(asset.ext == "procreate" ? "播放绘制过程" : "播放", systemImage: "play.fill") {
                            playback.play(asset, using: service, offline: offline, startAt: startAt)
                        }
                        .buttonStyle(.borderedProminent)
                    }
                }
            }
            .aspectRatio(surfaceHeight == nil ? CGFloat(16.0 / 9.0) : nil, contentMode: .fit)
            .frame(height: surfaceHeight)
            .clipShape(RoundedRectangle(cornerRadius: 8))
            .overlay(alignment: .bottomLeading) {
                if info?.mesh_triangles != nil {
                    Button("顺时针转动模型 45 度", systemImage: "rotate.right", action: rotateMesh)
                        .labelStyle(.iconOnly)
                        .help("顺时针转动模型 45 度")
                        .disabled(meshTask != nil)
                        .padding(8)
                }
            }
            .overlay(alignment: .bottomTrailing) {
                if info?.animated_image == true {
                    Button(animationPlaying ? "停止动图" : "播放动图",
                           systemImage: animationPlaying ? "stop.fill" : "play.fill", action: toggleAnimation)
                        .labelStyle(.iconOnly)
                        .disabled(animationTask != nil)
                        .padding(8)
                }
            }
            if let error = playback.error {
                Text(error).font(.caption).foregroundStyle(.secondary)
            }
            if let clips = info?.mesh_clips ?? info?.fbx_clips, let clip = currentMeshClip {
                Picker("动画片段", selection: Binding(get: { clip.id }, set: { id in
                    meshClipID = id
                    meshOffset = 0
                    previewMeshAnimation(offset: 0)
                })) {
                    ForEach(clips) { item in Text(item.name).tag(item.id) }
                }
                HStack(spacing: 6) {
                    Button(meshPlaying ? "暂停模型动画" : "播放模型动画",
                           systemImage: meshPlaying ? "pause.fill" : "play.fill") {
                        if meshPlaying { stopMeshPlayback() }
                        else { previewMeshAnimation(offset: meshOffset >= clip.duration_ms ? 0 : meshOffset, play: true) }
                    }
                    .labelStyle(.iconOnly)
                    Slider(value: Binding(get: { Double(meshOffset) }, set: { value in
                        meshOffset = Int(value)
                        previewMeshAnimation(offset: meshOffset, debounce: true)
                    }), in: 0...Double(clip.duration_ms), step: 40) { Text("动画时间轴") }
                    Text("\(meshTime(meshOffset)) / \(meshTime(clip.duration_ms))")
                        .font(.caption.monospacedDigit())
                }
                if let meshAnimationError { Text(meshAnimationError).font(.caption).foregroundStyle(.secondary) }
            }
            if let boards = info?.artboard_catalogue ?? info?.sketch_artboards,
               !boards.isEmpty, !isCadDrawing || boards.count > 1 {
                Menu {
                    ForEach(boards.indices, id: \.self) { index in
                        Button(boards[index].displayName) { turnDocumentPage(index) }
                    }
                } label: {
                    Text(boards.indices.contains(pageIndex) ? boards[pageIndex].name
                         : isCadDrawing ? "选择图纸布局" : "选择画板")
                        .lineLimit(1)
                }
                .disabled(pageTask != nil)
                documentPages(boards.count)
            } else if (["fla", "xfl"].contains(asset.ext) && documentPageCount > 0)
                || (documentPageCount > 1 && ["pdf", "ai", "ait", "indd", "indt", "idml", "cdr", "cdt"].contains(asset.ext)) {
                documentPages(documentPageCount)
            }
            if ["fla", "xfl"].contains(asset.ext), documentPageCount > 0 {
                Button(animateFrame.map { "第 \($0 + 1) 帧" } ?? "关键帧") {
                    animateKeys = nil
                    animateKeysMessage = nil
                    showAnimateKeys = true
                }
                .disabled(pageTask != nil)
                .popover(isPresented: $showAnimateKeys) { animateKeyframeList(max(0, pageIndex)) }
            }
            if info?.document_render_available == true, !offline {
                HStack(spacing: 8) {
                    Button(["ai", "ait"].contains(asset.ext) ? "生成画板预览" : "用 InDesign 生成页面", systemImage: "doc.richtext") {
                        renderDocument()
                    }
                    .disabled(pageTask != nil || documentRenderTask != nil)
                    if documentRenderTask != nil {
                        ProgressView().controlSize(.small)
                    }
                }
            }
            if let service = model.service, ["psd", "psb", "pdd", "psdt", "xcf", "clip", "af", "afdesign", "afphoto", "afpub", "procreate", "kra", "ora"].contains(asset.ext) {
                PhotoshopLayerPicker(asset: asset, service: service, offline: offline, preview: $layerPoster)
                    .id("\(asset.id):\(asset.posterKey ?? ""):\(offline)")
            }
            if let service = model.service, ["aep", "aet", "aepx"].contains(asset.ext) {
                AfterEffectsTimeline(asset: asset, service: service, offline: offline, preview: Binding(
                    get: { layerPoster }, set: { image in
                        if image != nil { playback.stop() }
                        layerPoster = image
                    }
                ), playComposition: { path in
                    playback.play(asset, using: service, offline: offline, localPreview: path)
                }, stopComposition: { playback.stop() })
                    .id("\(asset.id):\(asset.posterKey ?? ""):\(offline)")
            }
            if let service = model.service, ["prproj", "fcpxml", "drp"].contains(asset.ext) {
                PremiereTimeline(asset: asset, service: service, offline: offline, preview: Binding(
                    get: { layerPoster }, set: { image in
                        if image != nil { playback.stop() }
                        layerPoster = image
                    }
                ), playSequence: { path in
                    playback.play(asset, using: service, offline: offline, localPreview: path)
                }, stopSequence: { playback.stop() })
                    .id("\(asset.id):\(asset.posterKey ?? ""):\(offline)")
            }
            if let pageError { Text(pageError).font(.caption).foregroundStyle(.secondary) }
            if let animationError { Text(animationError).font(.caption).foregroundStyle(.secondary) }
            HStack {
                if let width = info?.width, let height = info?.height { Text("\(width) × \(height)") }
                if let size = asset.size { Text(ByteCountFormatter.string(fromByteCount: size, countStyle: .file)) }
                if let duration = info?.duration, duration.isFinite && duration >= 0 &&
                   duration < Double(Int32.max) {
                    Text(Duration.seconds(Int(duration)).formatted(.time(pattern: .minuteSecond)))
                }
            }
            .font(.caption)
            .foregroundStyle(.secondary)
            if let depth = info?.bit_depth { Text("位深   \(depth) 位／通道").font(.caption) }
            if let dpi = info?.resolution_dpi { Text("分辨率   \(dpi.formatted()) dpi").font(.caption) }
            if let color = info?.color_mode { Text("颜色模式   \(color)").font(.caption) }
            if let width = info?.page_width, let height = info?.page_height {
                let label = (info?.page_count ?? 0) > 1 ? "首页尺寸" : "页面尺寸"
                Text("\(label)   \(width.formatted()) × \(height.formatted()) pt").font(.caption)
            }
            if let version = info?.blender_version { Text("Blender 文件版本   \(version)").font(.caption) }
            if let version = info?.xcf_version { Text("XCF 文件版本   \(version)").font(.caption) }
            if let version = info?.affinity_container_version { Text("Affinity 工程格式版本   \(version)").font(.caption) }
            if let vertices = info?.mesh_vertices { Text("网格顶点   \(vertices.formatted())").font(.caption) }
            if let triangles = info?.mesh_triangles { Text("三角面   \(triangles.formatted())").font(.caption) }
            if let meshError { Text(meshError).font(.caption).foregroundStyle(.secondary) }
            if let compression = info?.project_compression { Text("工程压缩   \(compression)").font(.caption) }
            if let width = info?.preview_width, let height = info?.preview_height {
                Text("内嵌预览   \(width) × \(height)").font(.caption)
            }
            if info?.preview_page_count == 0 { Text("文件未保存页面预览").font(.caption) }
            if info?.illustrator_preview_kind == "embedded", info?.document_render_available != true {
                Text("逐画板查看需要 PDF 兼容数据。").font(.caption)
            } else if info?.illustrator_preview_kind == "missing" {
                Text("文件暂无可读取的作品缩略图").font(.caption)
            }
            if let frameRate = info?.animate_frame_rate {
                Text("帧率   \(frameRate.formatted(.number.precision(.fractionLength(0...2)))) fps").font(.caption)
            }
            if let count = info?.animate_scene_count {
                Text("场景   \(count) 项").font(.caption)
                if let scenes = info?.animate_scenes, !scenes.isEmpty {
                    Text(scenes.joined(separator: "\n")).font(.caption).textSelection(.enabled)
                }
            }
            if let count = info?.composition_count {
                let label = asset.ext == "drp" ? "时间线" : ["prproj", "fcpxml"].contains(asset.ext) ? "序列" : "合成"
                Text("\(label)   \(count) 项").font(.caption)
                if let names = info?.composition_names, !names.isEmpty {
                    Text(names.joined(separator: "\n")).font(.caption).textSelection(.enabled)
                }
            }
            if let count = info?.source_count {
                Text("引用素材   \(count) 项").font(.caption)
                if let sources = info?.project_sources, !sources.isEmpty {
                    Text(sources.joined(separator: "\n")).font(.caption).textSelection(.enabled)
                }
            }
        }
        .task(id: "\(asset.id):\(asset.posterKey ?? "")") {
            let keepPage = asset.ext == "idml" && idmlPageAsset.map {
                $0.id == asset.id && $0.path == asset.path && $0.size == asset.size && $0.modified == asset.modified
            } == true ? pageIndex : 0
            idmlPageAsset = asset.ext == "idml" ? asset : nil
            playback.stop()
            displayedVideo = nil
            resetMesh()
            resetMeshAnimation()
            resetDocumentPages()
            resetAnimation()
            if keepPage <= 0 { poster = nil }
            layerPoster = nil
            info = nil
            guard let service = model.service else { return }
            let quickMedia = quickPlayback != nil && asset.media && !offline
            if asset.media && !playbackSuspended && (startAt != nil || quickMedia) {
                if let prepared = quickPlayback?.takePrepared() { playback.playPrepared(prepared) }
                else {
                    playback.play(asset, using: service, offline: offline, startAt: startAt,
                                  startDelay: quickPlayback?.delay ?? .zero)
                }
            }
            if keepPage > 0 {
                let details: MediaInfo? = try? await service.call("metadata", asset.identity.merging(["readable": !offline]) { _, value in value })
                guard !Task.isCancelled else { return }
                info = details
                if keepPage < documentPageCount {
                    turnDocumentPage(keepPage)
                    return
                }
            }
            // 快速切换时先显示本机封面，给播放器留出读取原素材的带宽。
            async let image = posters.asset(asset, service: service, offline: offline || quickMedia)
            async let detail = previewMetadata(using: service, delay: quickMedia ? quickPlayback?.delay : nil)
            let resolved = await image
            guard !Task.isCancelled else { return }
            poster = resolved
            let metadata = await detail
            if !Task.isCancelled { info = metadata }
        }
        .onChange(of: playbackSuspended) { _, suspended in
            if suspended { playback.stop() }
        }
        .onDisappear {
            playback.stop()
            displayedVideo = nil
            resetMesh()
            resetMeshAnimation()
            resetDocumentPages()
            resetAnimation()
        }
    }

    private func previewMetadata(using service: LibraryService, delay: Duration?) async -> MediaInfo? {
        if let delay { try? await Task.sleep(for: delay) }
        guard !Task.isCancelled else { return nil }
        return try? await service.call("metadata", asset.identity.merging(["readable": !offline]) { _, value in value })
    }

    private func toggleAnimation() {
        if animationPlaying {
            frameTask?.cancel()
            frameTask = nil
            animationPlaying = false
            return
        }
        if let sequence = animationSequence {
            playFrames(sequence)
            return
        }
        if animation != nil {
            animationPlaying = true
            return
        }
        guard let service = model.service, animationTask == nil else { return }
        animationError = nil
        let request = asset.identity.merging(["cached_only": offline]) { _, new in new }
        animationTask = Task {
            defer { if !Task.isCancelled { animationTask = nil } }
            do {
                let result: ImageAnimation = try await service.call("image-animation", request)
                guard !Task.isCancelled else { return }
                if let frames = result.frames, frames.count > 1 {
                    animationSequence = result
                    playFrames(result)
                } else if let path = result.path, let decoded = NSImage(contentsOfFile: path) {
                    animation = decoded
                    animationPlaying = true
                } else {
                    animationError = "本机尚未缓存这张动图"
                }
            } catch {
                if !Task.isCancelled { animationError = "暂时无法播放动图" }
            }
        }
    }

    private func playFrames(_ sequence: ImageAnimation) {
        guard let frames = sequence.frames, frames.count > 1 else { return }
        animationError = nil
        animationPlaying = true
        frameTask = Task {
            defer {
                if !Task.isCancelled {
                    animationPlaying = false
                    frameTask = nil
                }
            }
            do {
                var index = 0, completed = 0
                var data = try await Self.readFrame(frames[index].path)
                var deadline = ProcessInfo.processInfo.systemUptime
                while !Task.isCancelled {
                    guard let image = NSImage(data: data) else {
                        animationError = "无法打开动图画面"
                        return
                    }
                    animation = image
                    deadline += frames[index].duration_ms / 1000
                    index += 1
                    if index == frames.count {
                        completed += 1
                        if let plays = sequence.plays, plays > 0, completed >= plays {
                            try await Self.waitUntilFrame(deadline)
                            return
                        }
                        index = 0
                    }
                    let next = frames[index].path
                    async let nextData = Self.readFrame(next)
                    try await Self.waitUntilFrame(deadline)
                    data = try await nextData
                }
            } catch {
                if !Task.isCancelled {
                    animationSequence = nil
                    animation = nil
                    animationError = "暂时无法播放动图"
                }
            }
        }
    }

    private nonisolated static func readFrame(_ path: String) async throws -> Data {
        try Data(contentsOf: URL(fileURLWithPath: path))
    }

    private nonisolated static func waitUntilFrame(_ deadline: TimeInterval) async throws {
        try await Task.sleep(for: .seconds(max(0.001, deadline - ProcessInfo.processInfo.systemUptime)))
    }

    private func resetAnimation() {
        animationTask?.cancel()
        animationTask = nil
        frameTask?.cancel()
        frameTask = nil
        animationSequence = nil
        animation = nil
        animationPlaying = false
        animationError = nil
    }

    private var documentPageCount: Int { info?.preview_page_count ?? info?.page_count ?? 0 }
    private var isCadDrawing: Bool { ["dxf", "dwg"].contains(asset.ext) }

    private func documentPages(_ count: Int) -> some View {
        let artboard = ["ai", "ait", "sketch", "xd", "fig"].contains(asset.ext)
        let unit = ["fla", "xfl"].contains(asset.ext) ? "场景" : isCadDrawing ? "布局" : artboard ? "画板" : "页"
        return HStack(spacing: 6) {
            Button("上一\(unit)", systemImage: "chevron.left") { turnDocumentPage(pageIndex - 1) }
                .labelStyle(.iconOnly)
                .disabled(pageIndex <= 0)
            TextField(unit == "页" ? "页码" : "\(unit)编号", text: $pageNumber)
                .multilineTextAlignment(.center)
                .frame(width: 48)
                .onSubmit {
                    if let number = Int(pageNumber), number > 0 { turnDocumentPage(number - 1) }
                    else { pageNumber = pageIndex < 0 ? "" : String(pageIndex + 1) }
                }
            Text(["indd", "indt", "idml", "cdr", "cdt"].contains(asset.ext) ? "/ \(count) 页预览" : "/ \(count) \(unit)")
                .font(.caption).foregroundStyle(.secondary)
            Button("下一\(unit)", systemImage: "chevron.right") { turnDocumentPage(pageIndex + 1) }
                .labelStyle(.iconOnly)
                .disabled(pageIndex + 1 >= count)
        }
        .disabled(pageTask != nil || documentRenderTask != nil)
        .frame(maxWidth: .infinity)
    }

    private struct DocumentRender: Decodable {
        let state: String
        let job: String?
        let message: String?
    }

    private func renderDocument() {
        guard let service = model.service, !offline, pageTask == nil, documentRenderTask == nil else { return }
        let operation = ["ai", "ait"].contains(asset.ext) ? "illustrator-artboards" : "indesign-pages"
        pageError = nil
        documentRenderTask = Task {
            defer { if !Task.isCancelled { documentRenderTask = nil } }
            do {
                var result: DocumentRender = try await service.call("\(operation)-start", asset.identity)
                while result.state == "running", let job = result.job {
                    try await Task.sleep(for: .milliseconds(250))
                    result = try await service.call("\(operation)-status", ["job": job])
                }
                try Task.checkCancellation()
                guard result.state == "ready" else {
                    pageError = result.message ?? "暂时无法生成预览"
                    return
                }
                let request = asset.identity.merging(["document_page": 0, "interactive": true]) { _, new in new }
                let page: MediaPath = try await service.call("poster", request)
                try Task.checkCancellation()
                guard let path = page.path, let image = NSImage(contentsOfFile: path) else {
                    pageError = "已生成预览，暂时无法显示首页"
                    return
                }
                let metadata: MediaInfo = try await service.call("metadata", asset.identity)
                try Task.checkCancellation()
                poster = image
                info = metadata
                pageIndex = 0
                pageNumber = "1"
            } catch {
                if !Task.isCancelled { pageError = error.localizedDescription }
            }
        }
    }

    private struct AnimateKeyframes: Decodable { let frames: [Int]? }

    private func animateKeyframeList(_ scene: Int) -> some View {
        Group {
            if let animateKeys, !animateKeys.isEmpty {
                List(animateKeys, id: \.self) { frame in
                    Button("第 \(frame + 1) 帧") {
                        showAnimateKeys = false
                        turnDocumentPage(scene, frame: frame)
                    }
                }
                .frame(width: 170, height: 230)
                .accessibilityLabel("已存关键帧")
            } else if let animateKeysMessage {
                Text(animateKeysMessage).font(.caption).padding(12)
            } else {
                ProgressView("正在读取关键帧…").controlSize(.small).padding(12)
            }
        }
        .task(id: "\(asset.id):\(asset.posterKey ?? ""):\(scene)") {
            if animateKeys == nil { animateKeysMessage = nil }
            guard let service = model.service else {
                animateKeysMessage = "素材库暂不可用"
                return
            }
            let request = asset.identity.merging(["scene": scene, "cached_only": offline]) { _, new in new }
            do {
                let result: AnimateKeyframes = try await service.call("animate-frames", request)
                guard !Task.isCancelled else { return }
                animateKeys = result.frames
                animateKeysMessage = result.frames == nil ? "本机尚未缓存关键帧目录" : "本场景没有已存关键帧"
            } catch {
                if !Task.isCancelled { animateKeysMessage = error.localizedDescription }
            }
        }
    }

    private func turnDocumentPage(_ index: Int, frame: Int? = nil) {
        guard let service = model.service, pageTask == nil, documentRenderTask == nil,
              index != pageIndex || frame != animateFrame,
              index >= 0, index < documentPageCount else {
            pageNumber = pageIndex < 0 ? "" : String(pageIndex + 1)
            return
        }
        pageError = nil
        var request = asset.identity.merging(["document_page": index, "interactive": true, "cached_only": offline]) { _, new in new }
        if let frame { request["document_frame"] = frame }
        pageTask = Task {
            defer {
                if !Task.isCancelled {
                    pageNumber = pageIndex < 0 ? "" : String(pageIndex + 1)
                    pageTask = nil
                }
            }
            do {
                let result: MediaPath = try await service.call("poster", request)
                guard !Task.isCancelled else { return }
                if let path = result.path, let image = NSImage(contentsOfFile: path) {
                    if index != max(0, pageIndex) {
                        animateKeys = nil
                        animateKeysMessage = nil
                    }
                    pageIndex = index
                    animateFrame = frame
                    poster = image
                } else {
                    pageError = frame == nil ? "本机尚未缓存这一页" : "无法显示这一关键帧"
                }
            } catch {
                if !Task.isCancelled { pageError = frame == nil ? "暂时无法显示这一页" : "暂时无法显示这一关键帧" }
            }
        }
    }

    private func resetDocumentPages() {
        pageTask?.cancel()
        pageTask = nil
        // 离开预览时只停止查询进度。应用生成好的页面可从本机缓存重新打开。
        documentRenderTask?.cancel()
        documentRenderTask = nil
        pageIndex = ["sketch", "xd", "fig", "fla", "xfl"].contains(asset.ext) ? -1 : 0
        animateFrame = nil
        animateKeys = nil
        animateKeysMessage = nil
        showAnimateKeys = false
        pageNumber = pageIndex < 0 ? "" : "1"
        pageError = nil
    }

    private func rotateMesh() {
        guard let service = model.service, meshTask == nil else { return }
        let next = (meshView + 1) % 8
        meshError = nil
        if meshSampled, let clip = currentMeshClip {
            stopMeshPlayback()
            meshTask = Task {
                defer { if !Task.isCancelled { meshTask = nil } }
                do {
                    if try await showMeshPose(clip: clip, offset: meshOffset, view: next) { meshView = next }
                } catch {
                    if !Task.isCancelled { meshError = "暂时无法显示这一视角" }
                }
            }
            return
        }
        let request = asset.identity.merging(["mesh_view": next, "interactive": true, "cached_only": offline]) { _, new in new }
        meshTask = Task {
            defer { if !Task.isCancelled { meshTask = nil } }
            do {
                let result: MediaPath = try await service.call("poster", request)
                guard !Task.isCancelled else { return }
                if let path = result.path, let image = NSImage(contentsOfFile: path) {
                    meshView = next
                    poster = image
                } else {
                    meshError = "本机尚未缓存这一视角"
                }
            } catch {
                if !Task.isCancelled { meshError = "暂时无法显示这一视角" }
            }
        }
    }

    private var currentMeshClip: MeshAnimationClip? {
        let clips = info?.mesh_clips ?? info?.fbx_clips ?? []
        return clips.first { $0.id == meshClipID } ?? clips.first
    }

    private func meshTime(_ offset: Int) -> String {
        String(format: "%d:%02d.%d", offset / 60000, offset / 1000 % 60, offset / 100 % 10)
    }

    private func stopMeshPlayback() {
        meshPlaybackGeneration = UUID()
        meshPlaybackTask?.cancel()
        meshPlaybackTask = nil
        meshPlaying = false
    }

    private func resetMeshAnimation() {
        stopMeshPlayback()
        meshClipID = nil
        meshOffset = 0
        meshSampled = false
        meshAnimationError = nil
    }

    private func previewMeshAnimation(offset: Int, debounce: Bool = false, play: Bool = false) {
        guard let clip = currentMeshClip else { return }
        stopMeshPlayback()
        let generation = meshPlaybackGeneration
        meshPlaying = play
        meshAnimationError = nil
        meshPlaybackTask = Task {
            defer {
                if generation == meshPlaybackGeneration {
                    meshPlaybackTask = nil
                    meshPlaying = false
                }
            }
            do {
                if debounce { try await Task.sleep(for: .milliseconds(65)) }
                var position = min(clip.duration_ms, max(0, offset))
                guard try await showMeshPose(clip: clip, offset: position, view: meshView) else { return }
                meshOffset = position
                if !play || position >= clip.duration_ms { return }
                let began = ProcessInfo.processInfo.systemUptime
                while !Task.isCancelled && generation == meshPlaybackGeneration {
                    let next = min(clip.duration_ms, position + 40)
                    let elapsed = Int((ProcessInfo.processInfo.systemUptime - began) * 1000)
                    let wait = next - offset - elapsed
                    if wait > 0 { try await Task.sleep(for: .milliseconds(wait)) }
                    let now = Int((ProcessInfo.processInfo.systemUptime - began) * 1000)
                    position = min(clip.duration_ms, max(next, offset + now))
                    guard try await showMeshPose(clip: clip, offset: position, view: meshView) else { return }
                    meshOffset = position
                    if position >= clip.duration_ms { return }
                }
            } catch {
                if !Task.isCancelled && generation == meshPlaybackGeneration { meshAnimationError = "暂时无法显示这一时刻" }
            }
        }
    }

    private func showMeshPose(clip: MeshAnimationClip, offset: Int, view: Int) async throws -> Bool {
        guard let service = model.service else { return false }
        let request = asset.identity.merging([
            "clip": clip.id, "offset_ms": offset, "mesh_view": view, "cached_only": offline,
        ]) { _, new in new }
        let result: MediaPath = try await service.call("mesh-frame", request)
        guard !Task.isCancelled else { return false }
        guard let path = result.path, let image = NSImage(contentsOfFile: path) else {
            meshAnimationError = "本机尚未缓存这一时刻"
            return false
        }
        poster = image
        meshSampled = true
        return true
    }

    private func resetMesh() {
        meshTask?.cancel()
        meshTask = nil
        meshView = 0
        meshError = nil
    }

    private var offline: Bool { model.catalog?.roots.first { $0.id == asset.root }?.available == false }
}

private struct AfterEffectsTimeline: View {
    let asset: Asset
    let service: LibraryService
    let offline: Bool
    @Binding var preview: NSImage?
    let playComposition: (String) -> Void
    let stopComposition: () -> Void
    @State private var expanded = false
    @State private var compositions: [Composition]?
    @State private var selected: Int?
    @State private var history: [Int] = []
    @State private var timeline: Timeline?
    @State private var message: String?
    @State private var offset = 0
    @State private var shownOffset: Int?
    @State private var renderMessage: String?
    @State private var renderTask: Task<Void, Never>?
    @State private var renderSession: UUID?
    @State private var renderJob: String?
    @State private var renderingComposition = false
    @State private var playingComposition = false

    private struct Composition: Decodable, Identifiable {
        let id: Int
        let name: String
        let folder: String
        var label: String { folder.isEmpty ? name : "\(folder) / \(name)" }
    }

    private struct Layer: Decodable, Identifiable {
        let id: Int
        let number: Int
        let name: String
        let kind: String
        let enabled: Bool
        let in_point: Double?
        let out_point: Double?
        let source_composition: Int?
        let source_path: String?

        var kindLabel: String {
            switch kind {
            case "composition": "预合成"
            case "footage": "素材"
            case "text": "文字"
            case "shape": "形状"
            case "solid": "纯色"
            case "camera": "摄像机"
            case "light": "灯光"
            case "null": "空对象"
            case "adjustment": "调整图层"
            default: "图层"
            }
        }
    }

    private struct Marker: Decodable {
        let time: Double?
        let name: String
    }

    private struct Timeline: Decodable {
        let width: Int
        let height: Int
        let duration: Double?
        let frame_rate: Double?
        let layers: [Layer]
        let markers: [Marker]
    }

    private struct Catalogue: Decodable { let compositions: [Composition]? }
    private struct Detail: Decodable { let timeline: Timeline? }
    private struct FrameResponse: Decodable {
        let state: String
        let job: String?
        let path: String?
        let message: String?
    }

    var body: some View {
        DisclosureGroup("合成与图层", isExpanded: $expanded) {
            VStack(alignment: .leading, spacing: 8) {
                if let compositions, !compositions.isEmpty {
                    HStack {
                        Button("返回上一个合成", systemImage: "chevron.left") {
                            if let prior = history.popLast() { selected = prior }
                        }
                        .labelStyle(.iconOnly)
                        .disabled(history.isEmpty)
                        Picker("选择合成", selection: Binding(get: { selected }, set: navigate)) {
                            ForEach(compositions) { comp in
                                Text(comp.label).tag(Optional(comp.id))
                            }
                        }
                        .labelsHidden()
                    }
                }
                if let timeline {
                    Text("\(timeline.width) × \(timeline.height) · \(number(timeline.frame_rate)) fps · \(number(timeline.duration)) 秒 · \(timeline.layers.count) 层")
                        .font(.caption).foregroundStyle(.secondary)
                    if let fps = timeline.frame_rate, let duration = timeline.duration, fps > 0, duration > 0 {
                        let frames = max(1, Int(min((fps * duration).rounded(), Double(Int32.max))))
                        HStack {
                            Stepper("第 \(offset + 1) 帧", value: $offset, in: 0...(frames - 1))
                                .disabled(renderTask != nil)
                            Button(renderTask != nil && !renderingComposition ? "取消" : !offline && shownOffset == offset ? "重新生成" : "预览画面") {
                                if renderTask != nil { stopRender(); renderMessage = "已请求取消生成" }
                                else { renderPreview(entire: false) }
                            }
                            .disabled(renderingComposition)
                        }
                        HStack {
                            Button(renderingComposition ? "转入后台" : playingComposition ? "停止合成预览" : "播放合成") {
                                if renderingComposition { stopRender(); renderMessage = "合成预览在后台继续生成" }
                                else if playingComposition { stopPlayback() }
                                else { renderPreview(entire: true) }
                            }
                            .disabled(renderTask != nil && !renderingComposition)
                            Button("重新生成合成预览", systemImage: "arrow.clockwise") { renderPreview(entire: true, refresh: true) }
                                .labelStyle(.iconOnly)
                                .disabled(offline || renderTask != nil)
                        }
                        if let renderMessage { Text(renderMessage).font(.caption).foregroundStyle(.secondary) }
                    }
                    if !timeline.markers.isEmpty {
                        let markers = timeline.markers.prefix(5).map { "\(number($0.time)) 秒 \($0.name)" }
                        Text("标记 \(timeline.markers.count) 项  " + markers.joined(separator: " · "))
                            .font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                    }
                    ScrollView {
                        LazyVStack(alignment: .leading, spacing: 7) {
                            ForEach(timeline.layers) { layer in
                                timelineRow(layer, duration: timeline.duration ?? 0)
                            }
                        }
                    }
                    .frame(maxHeight: 224)
                }
                if let message { Text(message).font(.caption).foregroundStyle(.secondary) }
            }
            .padding(.top, 6)
        }
        .task(id: expanded) {
            guard expanded, compositions == nil else { return }
            let request = asset.identity.merging(["cached_only": offline]) { _, value in value }
            message = "正在读取工程…"
            do {
                let result: Catalogue = try await service.call("after-effects-timeline", request)
                guard !Task.isCancelled else { return }
                compositions = result.compositions
                selected = result.compositions?.first?.id
                message = result.compositions == nil ? "本机尚未缓存合成列表" :
                    result.compositions?.isEmpty == true ? "此工程没有合成" : nil
            } catch {
                if !Task.isCancelled { message = error.localizedDescription }
            }
        }
        .task(id: selected) {
            guard let chosen = selected else { return }
            stopRender()
            stopPlayback()
            offset = 0
            shownOffset = nil
            preview = nil
            renderMessage = nil
            let request = asset.identity.merging(["cached_only": offline, "composition": chosen]) { _, value in value }
            timeline = nil
            message = "正在读取图层…"
            do {
                let result: Detail = try await service.call("after-effects-timeline", request)
                guard !Task.isCancelled else { return }
                timeline = result.timeline
                message = result.timeline == nil ? "本机尚未缓存这个合成" : nil
            } catch {
                if !Task.isCancelled { message = error.localizedDescription }
            }
        }
        .onDisappear { stopRender(); stopPlayback() }
    }

    @ViewBuilder private func timelineRow(_ row: Layer, duration: Double) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            if let target = row.source_composition {
                Button("\(row.number). \(row.name)", systemImage: "arrow.turn.down.right") { navigate(target) }
                    .buttonStyle(.plain)
                    .help("打开预合成")
            } else {
                Text("\(row.number). \(row.name)").fontWeight(.medium)
            }
            let time = "\(number(row.in_point))–\(number(row.out_point)) 秒"
            Text("\(row.kindLabel) · \(time)" + (row.enabled ? "" : " · 已关闭"))
                .font(.caption).foregroundStyle(.secondary)
            if let source = row.source_path {
                Text(source).font(.caption).lineLimit(1).help(source).textSelection(.enabled)
            }
            if let start = row.in_point, let end = row.out_point, duration > 0 {
                let left = min(1, max(0, start / duration))
                let right = min(1, max(left, end / duration))
                if right > left {
                    GeometryReader { geometry in
                        Capsule().fill(.quaternary)
                        Capsule().fill(Color.accentColor)
                            .opacity(row.enabled ? 1 : 0.45)
                            .frame(width: geometry.size.width * (right - left))
                            .offset(x: geometry.size.width * left)
                    }
                    .frame(height: 3)
                    .accessibilityHidden(true)
                }
            }
        }
    }

    private func number(_ value: Double?) -> String {
        value?.formatted(.number.precision(.fractionLength(0...2))) ?? "—"
    }

    private func navigate(_ target: Int?) {
        guard target != selected else { return }
        if let selected { history.append(selected) }
        selected = target
    }

    private func renderPreview(entire: Bool, refresh: Bool = false) {
        guard let composition = selected, renderTask == nil else { return }
        stopPlayback()
        let frame = offset
        var request = asset.identity.merging(["composition": composition, "cached_only": offline,
                                               "refresh": !offline && (entire ? refresh : shownOffset == frame)]) { _, value in value }
        if !entire { request["offset"] = frame }
        let method = entire ? "after-effects-composition-start" : "after-effects-frame-start"
        let session = UUID()
        renderSession = session
        renderingComposition = entire
        renderMessage = "正在准备合成预览…"
        renderTask = Task {
            defer {
                if renderSession == session {
                    renderTask = nil
                    renderSession = nil
                    renderJob = nil
                    renderingComposition = false
                }
            }
            do {
                var reply: FrameResponse = try await service.call(method, request)
                if Task.isCancelled {
                    if !entire, let job = reply.job { await cancelFrame(job) }
                    return
                }
                while reply.state == "running", let job = reply.job {
                    renderJob = job
                    renderMessage = entire ? "After Effects 正在生成合成视频…" : "After Effects 正在生成这一帧…"
                    try await Task.sleep(for: .milliseconds(entire ? 500 : 250))
                    reply = try await service.call("after-effects-frame-status", ["job": job])
                    try Task.checkCancellation()
                }
                guard !Task.isCancelled else { return }
                if let path = reply.path {
                    if entire {
                        playComposition(path)
                        playingComposition = true
                    } else if let image = NSImage(contentsOfFile: path) {
                        preview = image
                        shownOffset = frame
                    }
                }
                renderMessage = reply.message
            } catch {
                if !Task.isCancelled { renderMessage = error.localizedDescription }
            }
        }
    }

    private func stopRender() {
        renderTask?.cancel()
        renderTask = nil
        renderSession = nil
        if !renderingComposition, let job = renderJob { Task { await cancelFrame(job) } }
        renderJob = nil
        renderingComposition = false
    }

    private func stopPlayback() {
        if playingComposition { stopComposition(); playingComposition = false }
    }

    private func cancelFrame(_ job: String) async {
        let _: FrameResponse? = try? await service.call("after-effects-frame-cancel", ["job": job])
    }
}

private struct PhotoshopLayerPicker: View {
    let asset: Asset
    let service: LibraryService
    let offline: Bool
    @Binding var preview: NSImage?
    private var layerMethod: String {
        switch asset.ext {
        case "clip": "clip-layers"
        case "af", "afdesign", "afphoto", "afpub": "affinity-layers"
        case "procreate": "procreate-layers"
        case "kra", "ora": "raster-layers"
        case "xcf": "xcf-layers"
        default: "photoshop-layers"
        }
    }
    @State private var showing = false
    @State private var entries: [Entry]?
    @State private var selected: Entry?
    @State private var work: Task<Void, Never>?
    @State private var message: String?

    private struct Entry: Decodable, Identifiable {
        let id: Int
        let name: String
        let kind: String
        let depth: Int
        let visible: Bool
        let previewable: Bool?
    }

    private struct Catalogue: Decodable { let layers: [Entry]? }

    var body: some View {
        Button(selected?.name ?? "图层", systemImage: "square.3.layers.3d") {
            showing.toggle()
            if showing, entries == nil { load() }
        }
        .help("查看工程图层")
        .popover(isPresented: $showing, arrowEdge: .bottom) {
            VStack(alignment: .leading, spacing: 8) {
                Button("合成图", systemImage: "photo") {
                    preview = nil
                    selected = nil
                    showing = false
                }
                .disabled(work != nil)
                if let entries {
                    List(entries) { entry in
                        Button { open(entry) } label: {
                            HStack {
                                Label(entry.name, systemImage: entry.kind == "group" || entry.kind == "artboard" ? "folder" : "square.on.square")
                                    .lineLimit(1)
                                Spacer()
                                if entry.previewable == false { Text("仅信息").font(.caption).foregroundStyle(.secondary) }
                                if !entry.visible { Image(systemName: "eye.slash").accessibilityLabel("隐藏") }
                                if selected?.id == entry.id { Image(systemName: "checkmark").accessibilityHidden(true) }
                            }
                            .padding(.leading, CGFloat(min(max(entry.depth, 0), 8) * 12))
                            .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .disabled(work != nil || entry.previewable == false)
                    }
                    .frame(height: min(320, max(44, CGFloat(entries.count) * 27)))
                }
                if work != nil { ProgressView().controlSize(.small) }
                if let message { Text(message).font(.caption).foregroundStyle(.secondary) }
            }
            .padding(12)
            .frame(width: 290)
        }
        .onAppear { preview = nil }
        .onDisappear { work?.cancel() }
    }

    private func load() {
        guard work == nil else { return }
        let request = asset.identity.merging(["cached_only": offline]) { _, value in value }
        message = nil
        work = Task {
            defer { if !Task.isCancelled { work = nil } }
            do {
                let result: Catalogue = try await service.call(layerMethod, request)
                guard !Task.isCancelled else { return }
                entries = result.layers
                if result.layers == nil { message = "本机尚未缓存图层列表" }
                else if result.layers?.isEmpty == true { message = "此文件没有独立图层" }
            } catch {
                if !Task.isCancelled { message = error.localizedDescription }
            }
        }
    }

    private func open(_ entry: Entry) {
        guard work == nil else { return }
        let request = asset.identity.merging(["cached_only": offline, "layer": entry.id]) { _, value in value }
        message = nil
        work = Task {
            defer { if !Task.isCancelled { work = nil } }
            do {
                let result: MediaPath = try await service.call(layerMethod, request)
                guard !Task.isCancelled else { return }
                if let path = result.path, let image = NSImage(contentsOfFile: path) {
                    preview = image
                    selected = entry
                    showing = false
                } else {
                    message = "本机尚未缓存这一画面"
                }
            } catch {
                if !Task.isCancelled { message = error.localizedDescription }
            }
        }
    }
}

private struct ImageAnimation: Decodable {
    struct Frame: Decodable {
        let path: String
        let duration_ms: Double
    }
    let path: String?
    let frames: [Frame]?
    let plays: Int?
}

private struct AnimatedPreviewSurface: NSViewRepresentable {
    let image: NSImage

    func makeNSView(context: Context) -> NSImageView {
        let view = NSImageView()
        view.imageScaling = .scaleProportionallyUpOrDown
        view.animates = true
        return view
    }

    func updateNSView(_ view: NSImageView, context: Context) {
        if view.image !== image { view.image = image }
    }
}
