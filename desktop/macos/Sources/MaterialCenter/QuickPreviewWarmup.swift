import AVFoundation
import Foundation

struct QuickPreviewPlayback {
    let delay: Duration
    let takePrepared: () -> MediaPreview.Prepared?
    let onFirstFrame: (AVPlayer) -> Void
}

@MainActor
final class QuickPreviewWarmup {
    private var task: Task<Void, Never>?
    private var candidate: (asset: Asset, snapshot: UUID, playback: MediaPreview)?

    private var canWarm: Bool {
        let system = ProcessInfo.processInfo
        return !system.isLowPowerModeEnabled && system.thermalState != .serious && system.thermalState != .critical
    }

    func schedule(next index: Int, in snapshot: UUID, model: LibraryModel, whilePlaying player: AVPlayer) {
        clear()
        guard model.canPreview(at: index, in: snapshot), canWarm else { return }
        task = Task { [weak self, weak player] in
            try? await Task.sleep(for: .milliseconds(500))
            guard !Task.isCancelled, let self, canWarm, (player?.rate ?? 0) > 0,
                  model.canPreview(at: index, in: snapshot), let asset = model.asset(at: index), asset.kind == "video",
                  let service = model.service, model.catalog?.roots.first(where: { $0.id == asset.root })?.available != false else { return }
            let playback = MediaPreview()
            candidate = (asset, snapshot, playback)
            playback.play(asset, using: service, offline: false, warmOnly: true)
            try? await Task.sleep(for: .seconds(5))
            if !Task.isCancelled { clear() }
        }
    }

    func retain(for asset: Asset, in snapshot: UUID) {
        if !matches(asset, snapshot) { clear() }
    }

    func take(for asset: Asset, in snapshot: UUID, offline: Bool) -> MediaPreview.Prepared? {
        defer { clear() }
        guard !offline, matches(asset, snapshot) else { return nil }
        return candidate?.playback.takePrepared()
    }

    private func matches(_ asset: Asset, _ snapshot: UUID) -> Bool {
        guard let candidate, candidate.snapshot == snapshot else { return false }
        return candidate.asset.id == asset.id && candidate.asset.path == asset.path &&
            candidate.asset.modified == asset.modified && candidate.asset.size == asset.size
    }

    func clear() {
        task?.cancel()
        task = nil
        candidate?.playback.stop()
        candidate = nil
    }
}
