import AppKit
import SwiftUI

struct QuickPreviewStrip: View {
    @ObservedObject var model: LibraryModel
    let index: Int
    let snapshot: UUID
    let select: (Int) -> Void
    @State private var posters = PosterStore()

    var body: some View {
        HStack(spacing: 6) {
            ForEach(model.previewNeighbors(around: index, in: snapshot), id: \.self) { position in
                QuickPreviewTile(model: model, position: position, snapshot: snapshot, selected: position == index,
                                 posters: posters, action: { select(position) })
            }
            Spacer(minLength: 4)
            Text("\(index + 1) / \(model.total)")
                .font(.caption.monospacedDigit())
                .foregroundStyle(.secondary)
                .accessibilityLabel("第 \(index + 1) 项，共 \(model.total) 项")
        }
        .accessibilityElement(children: .contain)
        .accessibilityLabel("附近素材")
    }
}

private struct QuickPreviewTile: View {
    let model: LibraryModel
    let position: Int
    let snapshot: UUID
    let selected: Bool
    let posters: PosterStore
    let action: () -> Void
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var asset: Asset?
    @State private var poster: NSImage?

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: 5)
        Button(action: action) {
            ZStack {
                shape.fill(.quaternary)
                if let poster {
                    Image(nsImage: poster).resizable().scaledToFill()
                } else {
                    Image(systemName: placeholder).foregroundStyle(.secondary)
                }
            }
            .frame(width: 46, height: 34)
            .clipShape(shape)
            .overlay { shape.strokeBorder(selected ? Color.accentColor : Color.clear, lineWidth: 2) }
        }
        .buttonStyle(.plain)
        .help(asset?.name ?? "第 \(position + 1) 项")
        .accessibilityLabel(asset?.name ?? "第 \(position + 1) 项")
        .accessibilityAddTraits(selected ? .isSelected : [])
        .animation(reduceMotion ? nil : .easeOut(duration: 0.12), value: selected)
        .task(id: snapshot) {
            asset = nil
            poster = nil
            let item = await model.previewAsset(at: position, in: snapshot)
            guard !Task.isCancelled, let item, let service = model.service else { return }
            asset = item
            // 只取已有封面。浏览邻近素材时，不抢占当前视频的解码资源。
            let image = await posters.asset(item, service: service, offline: true)
            if !Task.isCancelled { poster = image }
        }
    }

    private var placeholder: String {
        switch asset?.kind {
        case "video": "film"
        case "audio": "waveform"
        case "image": "photo"
        default: "doc"
        }
    }
}
