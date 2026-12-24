import SwiftUI
import AppKit

struct WorkspaceSplitLayout {
    let pane: WorkspacePane
    let size: CGSize

    var dividerHeight: CGFloat { min(8, max(0, size.height)) }
    var contentHeight: CGFloat { max(0, size.height - dividerHeight) }

    func height(for preferred: CGFloat?) -> CGFloat {
        let automatic = switch pane {
        case .tags: min(160, contentHeight / 3)
        case .preview: min(size.width * 9 / 16 + 24, contentHeight * 0.44)
        }
        let minimum: CGFloat = pane == .tags ? 82 : 76
        let otherMinimum: CGFloat = pane == .tags ? 100 : 76
        let scale = min(1, contentHeight / (minimum + otherMinimum))
        return min(contentHeight - otherMinimum * scale, max(minimum * scale, preferred ?? automatic))
    }

    func upperHeight(anchoredHeight: CGFloat) -> CGFloat {
        pane == .tags ? contentHeight - anchoredHeight : anchoredHeight
    }

    func heightAfterMoving(_ distance: CGFloat, from height: CGFloat) -> CGFloat {
        self.height(for: height + (pane == .tags ? -distance : distance))
    }
}

struct WorkspaceVerticalSplit<Upper: View, Lower: View>: View {
    let pane: WorkspacePane
    @Binding var preferredHeight: Double?
    @GestureState private var dragDistance: CGFloat = 0
    @State private var hovered = false
    @FocusState private var focused: Bool
    private let upper: (CGFloat) -> Upper
    private let lower: () -> Lower

    init(pane: WorkspacePane, preferredHeight: Binding<Double?>,
         @ViewBuilder upper: @escaping (CGFloat) -> Upper, @ViewBuilder lower: @escaping () -> Lower) {
        self.pane = pane
        _preferredHeight = preferredHeight
        self.upper = upper
        self.lower = lower
    }

    var body: some View {
        GeometryReader { geometry in
            let layout = WorkspaceSplitLayout(pane: pane, size: geometry.size)
            let height = layout.height(for: preferredHeight.map { CGFloat($0) })
            let displayed = layout.heightAfterMoving(dragDistance, from: height)
            let upperHeight = layout.upperHeight(anchoredHeight: displayed)
            VStack(spacing: 0) {
                upper(upperHeight).frame(maxWidth: .infinity, maxHeight: .infinity)
                    .frame(height: upperHeight).clipped()
                divider(layout: layout, height: height, displayed: displayed)
                lower().frame(maxWidth: .infinity, maxHeight: .infinity)
                    .frame(height: layout.contentHeight - upperHeight).clipped()
            }
        }
    }

    private func divider(layout: WorkspaceSplitLayout, height: CGFloat, displayed: CGFloat) -> some View {
        let highlighted = hovered || focused || dragDistance != 0
        return Rectangle()
            .fill(highlighted ? Color.accentColor : Color(nsColor: .separatorColor))
            .frame(height: 1)
            .frame(maxWidth: .infinity)
            .frame(height: layout.dividerHeight)
            .contentShape(Rectangle())
            // 拖动距离取窗口坐标，让指针与分隔线同步移动。
            .gesture(DragGesture(minimumDistance: 1, coordinateSpace: .global)
                .updating($dragDistance) { value, distance, _ in distance = value.translation.height }
                .onEnded { value in resize(layout.heightAfterMoving(value.translation.height, from: height), from: height) })
            .simultaneousGesture(TapGesture(count: 2).onEnded { preferredHeight = nil })
            .onHover { inside in
                hovered = inside
                (inside ? NSCursor.resizeUpDown : NSCursor.arrow).set()
            }
            .focusable()
            .focused($focused)
            .onMoveCommand { direction in
                if direction == .up { resize(layout.heightAfterMoving(-12, from: height), from: height) }
                if direction == .down { resize(layout.heightAfterMoving(12, from: height), from: height) }
            }
            .onKeyPress(.home) {
                preferredHeight = nil
                return .handled
            }
            .accessibilityLabel(Text(pane == .tags ? "调整目录与标签高度" : "调整预览与详情高度"))
            .accessibilityValue(Text("\(Int(displayed.rounded())) 点"))
            .accessibilityAdjustableAction { direction in
                switch direction {
                case .increment: resize(layout.height(for: height + 12), from: height)
                case .decrement: resize(layout.height(for: height - 12), from: height)
                @unknown default: break
                }
            }
            .help("拖动或按上下方向键调整，双击或按 Home 恢复自动高度")
    }

    private func resize(_ target: CGFloat, from original: CGFloat) {
        // 只记录用户完成的调整，缩小窗口时的临时限高不会改写偏好。
        if abs(target - original) >= 0.5 { preferredHeight = Double(target) }
    }
}

extension LibraryModel {
    func paneHeightBinding(_ pane: WorkspacePane) -> Binding<Double?> {
        Binding(get: { self.preferredHeight(for: pane) },
                set: { self.setPreferredHeight($0, for: pane) })
    }
}
