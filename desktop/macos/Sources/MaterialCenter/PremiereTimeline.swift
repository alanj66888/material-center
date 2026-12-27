import SwiftUI
import AppKit

struct PremiereTimeline: View {
    let asset: Asset
    let service: LibraryService
    let offline: Bool
    @Binding var preview: NSImage?
    let playSequence: (String) -> Void
    let stopSequence: () -> Void
    @State private var expanded = false
    @State private var sequences: [Sequence]?
    @State private var selected: Int?
    @State private var history: [Int] = []
    @State private var trackLabel: String?
    @State private var detail: Timeline?
    @State private var message: String?
    @State private var frameNumber = 1
    @State private var shownFrame: Int?
    @State private var frameMessage: String?
    @State private var renderTask: Task<Void, Never>?
    @State private var renderSession: UUID?
    @State private var renderJob: String?
    @State private var renderingSequence = false
    @State private var playingSequence = false
    @State private var showMarkers = false
    private var premiere: Bool { asset.ext == "prproj" }
    private var usesStorylines: Bool { asset.ext == "fcpxml" }
    private var timelineMethod: String {
        switch asset.ext {
        case "prproj": return "premiere-timeline"
        case "drp": return "resolve-timeline"
        default: return "fcpxml-timeline"
        }
    }

    private struct Sequence: Decodable, Identifiable {
        let id: Int
        let name: String
        let category: String?
        var label: String { category.map { name + " · " + $0 } ?? name }
    }

    private struct Clip: Decodable {
        let name: String
        let kind: String
        let start: Double
        let end: Double
        let path: String?
        let sequence: Int?
        let source_in: Double?
        let source_out: Double?
        let speed: Double?
        let muted: Bool?
        let type_name: String?
        let role: String?
        let retimed: Bool?

        var caption: String {
            var parts = ["\(PremiereTimeline.seconds(start))–\(PremiereTimeline.seconds(end)) 秒"]
            if let type_name { parts.append(type_name) }
            else if kind == "transition" { parts.append("转场") }
            if let role { parts.append("角色 " + role) }
            if let source_in, let source_out {
                parts.append("源 \(PremiereTimeline.seconds(source_in))–\(PremiereTimeline.seconds(source_out)) 秒")
            }
            if let speed { parts.append(speed.formatted(.percent) + " 速度") }
            if retimed == true { parts.append("已变速") }
            if muted == true { parts.append("已停用") }
            return parts.joined(separator: " · ")
        }
    }

    private struct Track: Decodable, Identifiable {
        let label: String
        let locked: Bool
        let muted: Bool
        let items: [Clip]
        var id: String { label }

        var description: String {
            let state = (locked ? " · 已锁定" : "") + (muted ? " · 已静音" : "")
            return "\(label) · \(items.count) 项" + state
        }
    }

    private struct Timeline: Decodable {
        struct Marker: Decodable {
            let name: String
            let time: Double
            let type_name: String?
            let note: String?
        }
        let width: Int?
        let height: Int?
        let frame_rate: Double?
        let duration: Double
        let timecode_start: Double?
        let tracks: [Track]
        let markers: [Marker]?

        var frameCount: Int {
            guard let frame_rate, frame_rate > 0, duration > 0 else { return 0 }
            return max(1, Int(min((duration * frame_rate).rounded(), Double(Int32.max))))
        }

        func summary(storyline: Bool) -> String {
            var parts: [String] = []
            if let width, let height { parts.append("\(width) × \(height)") }
            if let frame_rate { parts.append("\(PremiereTimeline.seconds(frame_rate)) fps") }
            parts.append("\(PremiereTimeline.seconds(duration)) 秒")
            parts.append("\(tracks.count) 条" + (storyline ? "故事线" : "轨道"))
            parts.append("\(tracks.reduce(0) { $0 + $1.items.count }) 项")
            if let timecode_start, timecode_start != 0 {
                parts.append("起始时间码 \(PremiereTimeline.seconds(timecode_start)) 秒")
            }
            return parts.joined(separator: " · ")
        }
    }

    private struct Catalogue: Decodable { let sequences: [Sequence]? }
    private struct Detail: Decodable { let timeline: Timeline? }
    private struct FrameResponse: Decodable {
        let state: String
        let job: String?
        let path: String?
        let message: String?
    }

    var body: some View {
        DisclosureGroup(asset.ext == "drp" ? "时间线与轨道" : "序列与轨道", isExpanded: $expanded) {
            VStack(alignment: .leading, spacing: 8) {
                if let sequences, !sequences.isEmpty {
                    HStack {
                        Button("返回上一个序列", systemImage: "chevron.left") {
                            if let prior = history.popLast() { selected = prior }
                        }
                        .labelStyle(.iconOnly)
                        .disabled(history.isEmpty)
                        Picker("序列", selection: Binding(get: { selected }, set: navigate)) {
                            ForEach(sequences) { sequence in Text(sequence.label).tag(Optional(sequence.id)) }
                        }
                    }
                }
                if let detail { timeline(detail) }
                if let message { Text(message).font(.caption).foregroundStyle(.secondary) }
            }
            .padding(.top, 6)
        }
        .task(id: expanded) {
            if expanded && sequences == nil { await loadCatalogue() }
        }
        .task(id: selected) {
            if let selected { await loadTimeline(selected) }
        }
        .onDisappear { stopRender() }
    }

    @ViewBuilder private func timeline(_ timeline: Timeline) -> some View {
        Text(timeline.summary(storyline: usesStorylines)).font(.caption).foregroundStyle(.secondary)
        if let markers = timeline.markers, !markers.isEmpty {
            DisclosureGroup("标记 · \(markers.count) 项", isExpanded: $showMarkers) {
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 6) {
                        ForEach(markers.indices, id: \.self) { index in
                            let marker = markers[index]
                            Text("\(Self.seconds(marker.time)) 秒 · \(marker.name)" +
                                 (marker.type_name.map { " · " + $0 } ?? ""))
                            if let note = marker.note { Text(note).foregroundStyle(.secondary) }
                        }
                    }
                    .font(.caption).textSelection(.enabled)
                }
                .frame(maxHeight: 176)
            }
        }
        if premiere && timeline.frameCount > 0 {
            HStack {
                Text("帧")
                TextField("帧号", value: $frameNumber, format: .number.grouping(.never))
                    .accessibilityLabel("序列内帧号（从 1 开始）")
                    .textFieldStyle(.roundedBorder)
                    .disabled(renderTask != nil)
                Button(renderTask != nil && !renderingSequence ? "取消等待" : offline ? "读取缓存" :
                       shownFrame == frameNumber ? "重新生成" : "预览画面") {
                    if renderTask != nil { stopRender(); frameMessage = "已取消等待" }
                    else { renderPreview(entire: false) }
                }
                .disabled(renderingSequence || (renderTask == nil && !(1...timeline.frameCount).contains(frameNumber)))
            }
            Button(renderingSequence ? "转入后台" : "播放序列", systemImage: "play") {
                if renderingSequence { stopRender(); frameMessage = "序列将在后台继续生成" }
                else { renderPreview(entire: true) }
            }
            .disabled(renderTask != nil && !renderingSequence)
            .contextMenu {
                Button("重新生成播放预览") { renderPreview(entire: true, refresh: true) }
                    .disabled(offline || renderTask != nil)
            }
            if let frameMessage { Text(frameMessage).font(.caption).foregroundStyle(.secondary) }
        }
        if timeline.tracks.isEmpty {
            Text("此序列没有轨道").font(.caption).foregroundStyle(.secondary)
        } else {
            Picker(usesStorylines ? "故事线" : "轨道", selection: $trackLabel) {
                Text(usesStorylines ? "全部故事线" : "全部轨道").tag(String?.none)
                ForEach(timeline.tracks) { track in Text(track.description).tag(Optional(track.label)) }
            }
            let visible = timeline.tracks.filter { trackLabel == nil || $0.label == trackLabel }
            if visible.allSatisfy({ $0.items.isEmpty }) {
                Text("此轨道没有片段").font(.caption).foregroundStyle(.secondary)
            } else {
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 7) {
                        ForEach(visible) { track in
                            ForEach(track.items.indices, id: \.self) { index in
                                clipRow(track.items[index], track: track.label, duration: timeline.duration)
                            }
                        }
                    }
                }
                .frame(maxHeight: 242)
            }
        }
    }

    private func clipRow(_ clip: Clip, track: String, duration: Double) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            let name = "\(track) · \(clip.name)"
            if let nested = clip.sequence {
                Button(name, systemImage: "arrow.turn.down.right") { navigate(nested) }
                    .buttonStyle(.plain)
                    .help("打开嵌套序列")
            } else {
                Text(name).fontWeight(.medium).lineLimit(1).help(name)
            }
            Text(clip.caption).font(.caption).foregroundStyle(.secondary)
            if let path = clip.path {
                Text(path).font(.caption).lineLimit(1).help(path).textSelection(.enabled)
            }
            if duration > 0 {
                let left = min(1, max(0, clip.start / duration))
                let right = min(1, max(left, clip.end / duration))
                GeometryReader { geometry in
                    Capsule().fill(.quaternary)
                    Capsule().fill(Color.accentColor)
                        .opacity(clip.muted == true ? 0.4 : 1)
                        .frame(width: geometry.size.width * (right - left))
                        .offset(x: geometry.size.width * left)
                }
                .frame(height: 3)
                .accessibilityHidden(true)
            }
        }
    }

    private func navigate(_ target: Int?) {
        guard target != selected else { return }
        if let selected { history.append(selected) }
        selected = target
    }

    private func loadCatalogue() async {
        message = "正在读取工程…"
        do {
            let request = asset.identity.merging(["cached_only": offline]) { _, value in value }
            let result: Catalogue = try await service.call(timelineMethod, request)
            guard !Task.isCancelled else { return }
            sequences = result.sequences
            selected = result.sequences?.first?.id
            message = result.sequences == nil ? "本机尚未缓存序列列表" :
                result.sequences?.isEmpty == true ? "此工程没有序列" : nil
        } catch {
            if !Task.isCancelled { message = error.localizedDescription }
        }
    }

    private func loadTimeline(_ sequence: Int) async {
        stopRender()
        showMarkers = false
        if playingSequence {
            stopSequence()
            playingSequence = false
        }
        frameNumber = 1
        frameMessage = nil
        if shownFrame != nil {
            shownFrame = nil
            preview = nil
        }
        detail = nil
        trackLabel = nil
        message = "正在读取轨道…"
        do {
            let request = asset.identity.merging(["cached_only": offline, "sequence": sequence]) { _, value in value }
            let result: Detail = try await service.call(timelineMethod, request)
            guard !Task.isCancelled else { return }
            detail = result.timeline
            message = result.timeline == nil ? "本机尚未缓存这个序列" : nil
        } catch {
            if !Task.isCancelled { message = error.localizedDescription }
        }
    }

    private func renderPreview(entire: Bool, refresh: Bool = false) {
        guard let sequence = selected, renderTask == nil else { return }
        if entire && refresh && playingSequence {
            stopSequence()
            playingSequence = false
        }
        let frame = frameNumber
        let session = UUID()
        renderSession = session
        renderingSequence = entire
        let request = asset.identity.merging(["sequence": sequence, "offset": frame - 1, "cached_only": offline,
                                               "refresh": !offline && (entire ? refresh : shownFrame == frame)]) { _, value in value }
        frameMessage = offline ? "正在读取本机缓存…" : "正在准备序列预览…"
        renderTask = Task {
            defer {
                if renderSession == session {
                    renderTask = nil
                    renderSession = nil
                    renderJob = nil
                    renderingSequence = false
                }
            }
            do {
                var reply: FrameResponse = try await service.call(entire ? "premiere-sequence-start" : "premiere-frame-start", request)
                if Task.isCancelled {
                    if !entire, let job = reply.job { await cancel(job) }
                    return
                }
                while reply.state == "running", let job = reply.job {
                    renderJob = job
                    frameMessage = entire ? "Premiere Pro 正在生成播放预览…" : "Premiere Pro 正在生成这一帧…"
                    try await Task.sleep(for: .milliseconds(entire ? 500 : 250))
                    reply = try await service.call("premiere-frame-status", ["job": job])
                    try Task.checkCancellation()
                }
                if let path = reply.path {
                    if entire {
                        playSequence(path)
                        playingSequence = true
                    } else if let image = NSImage(contentsOfFile: path) {
                        preview = image
                        shownFrame = frame
                        playingSequence = false
                    }
                }
                frameMessage = (reply.path == nil || entire ? "" : "第 \(frame) 帧 · ") + (reply.message ?? "")
            } catch {
                if !Task.isCancelled { frameMessage = error.localizedDescription }
            }
        }
    }

    private func stopRender() {
        renderTask?.cancel()
        renderTask = nil
        renderSession = nil
        if !renderingSequence, let job = renderJob { Task { await cancel(job) } }
        renderJob = nil
        renderingSequence = false
    }

    private func cancel(_ job: String) async {
        let _: FrameResponse? = try? await service.call("premiere-frame-cancel", ["job": job])
    }

    private static func seconds(_ value: Double) -> String {
        value.formatted(.number.precision(.fractionLength(0...3)))
    }
}
