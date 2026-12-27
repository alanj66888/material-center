import Foundation

struct Library: Decodable, Identifiable {
    let id: Int
    let path: String
    let count: Int
    let available: Bool?
    let smbAddress: String?
    let sharedTags: Int
    let kindCounts: [String: Int]
    var name: String { URL(fileURLWithPath: path).lastPathComponent }
    enum CodingKeys: String, CodingKey {
        case id, path, count, available
        case smbAddress = "smb_address", sharedTags = "shared_tags", kindCounts = "kind_counts"
    }
}

struct CatalogFolder: Decodable, Identifiable, Hashable {
    let root: Int
    let folder: String
    let count: Int
    let nameOrder: Int
    var name: String { folder.split(separator: "/").last.map(String.init) ?? "" }
    var parent: String { folder.split(separator: "/").dropLast().joined(separator: "/") }
    var id: String { "\(root):\(folder)" }
    enum CodingKeys: String, CodingKey {
        case root, folder, count
        case nameOrder = "name_order"
    }
}

struct FolderBranch: Identifiable {
    let folder: CatalogFolder
    let children: [FolderBranch]?
    var id: String { folder.id }
}

struct SidebarFolderMatches {
    let libraries: Set<Int>
    let folders: [Int: [CatalogFolder]]

    static func query(_ text: String) -> String {
        text.trimmingCharacters(in: .whitespacesAndNewlines).replacingOccurrences(of: "\\", with: "/")
    }

    static func find(_ query: String, roots: [Library], directories: [CatalogFolder]) -> Self? {
        var matches: [Int: [CatalogFolder]] = [:]
        let byID = Dictionary(uniqueKeysWithValues: roots.map { ($0.id, $0.name) })
        let usePath = query.contains("/")
        let libraries = Set(byID.filter { $0.value.localizedStandardContains(query) }.keys)
        for folder in directories {
            guard !Task.isCancelled else { return nil }
            guard folder.folder != ".", let library = byID[folder.root] else { continue }
            let candidate = usePath ? "\(library)/\(folder.folder)" : folder.name
            if candidate.localizedStandardContains(query) {
                matches[folder.root, default: []].append(folder)
            }
        }
        return Self(libraries: libraries, folders: matches)
    }
}

struct Catalog: Decodable {
    let roots: [Library]
    var directoryEntries: [CatalogFolder]?
    let directoryRevision: Int?
    let tags: [CatalogTag]
    let total: Int
    let favorites: Int
    let kindCounts: [String: Int]
    let browseRevisions: [String: String]
    let trashCount: Int?
    let trashRevision: Int?
    var directories: [CatalogFolder] { directoryEntries ?? [] }
    enum CodingKeys: String, CodingKey {
        case roots, tags, total, favorites
        case directoryEntries = "directories", directoryRevision = "directory_revision"
        case kindCounts = "kind_counts", browseRevisions = "browse_revisions"
        case trashCount = "trash_count", trashRevision = "trash_revision"
    }
}

struct CatalogTag: Decodable, Identifiable {
    let tag: String
    let count: Int
    var id: String { tag }
}

struct Asset: Decodable, Identifiable, Equatable {
    let id: Int
    let root: Int
    let path: String
    let name: String
    let kind: String
    let ext: String
    let size: Int64?
    let modified: Double?
    let tags: String?
    let rating: Int?
    let favorite: Int?
    let posterKey: String?
    let previewIdentity: String?
    let projectPreviewRevision: String?
    let duplicateGroup: Int?
    var identity: [String: Any] {
        var identity: [String: Any] = ["id": id, "root": root, "path": path]
        if let previewIdentity { identity["preview_identity"] = previewIdentity }
        if let projectPreviewRevision { identity["project_preview_revision"] = projectPreviewRevision }
        return identity
    }
    var media: Bool { kind == "video" || kind == "audio" }
    enum CodingKeys: String, CodingKey {
        case id, root, path, name, kind, ext, size, modified, tags, rating, favorite
        case posterKey = "poster_cache_key", previewIdentity = "preview_identity"
        case projectPreviewRevision = "project_preview_revision"
        case duplicateGroup = "duplicate_group"
    }
}

struct CatalogPage: Decodable {
    let offset: Int
    let total: Int
    let size: Int64
    let files: [Asset]
}

struct MediaInfo: Decodable {
    let width: Int?
    let height: Int?
    let duration: Double?
    let codec: String?
    let bit_depth: Int?
    let resolution_dpi: Double?
    let color_mode: String?
    let animated_image: Bool?
    let page_count: Int?
    let preview_page_count: Int?
    let sketch_artboards: [DesignArtboard]?
    let artboard_catalogue: [DesignArtboard]?
    let illustrator_preview_kind: String?
    let document_render_available: Bool?
    let page_width: Double?
    let page_height: Double?
    let preview_width: Int?
    let preview_height: Int?
    let motion_preview: Bool?
    let motion_preview_cached: Bool?
    let blender_version: String?
    let xcf_version: Int?
    let affinity_container_version: Int?
    let mesh_vertices: Int?
    let mesh_triangles: Int?
    let fbx_clips: [MeshAnimationClip]?
    let mesh_clips: [MeshAnimationClip]?
    let project_compression: String?
    let animate_frame_rate: Double?
    let animate_scene_count: Int?
    let animate_scenes: [String]?
    let composition_count: Int?
    let composition_names: [String]?
    let source_count: Int?
    let project_sources: [String]?
}

struct MeshAnimationClip: Decodable, Identifiable {
    let id: Int
    let name: String
    let duration_ms: Int
}

struct DesignArtboard: Decodable {
    let name: String
    let page: String?
    var displayName: String { page.map { "\($0) / \(name)" } ?? name }
}

struct MediaPath: Decodable {
    let path: String?
    let lease: String?
    let mode: String?
    let offsetMS: Int?
    enum CodingKeys: String, CodingKey {
        case path, lease, mode
        case offsetMS = "offset_ms"
    }
    var url: URL? {
        guard let path else { return nil }
        return path.hasPrefix("/") ? URL(fileURLWithPath: path) : URL(string: path)
    }
}

struct Scan: Decodable {
    let id: String?
    let path: String?
    let running: Bool
    let files: Int?
    let error: String?
}

struct ShareConnection: Decodable {
    let path: String
    let scan: Scan?
}

struct SourceChange: Decodable {
    let changed: Bool?
    let renamedFolders: [String: String]?
    enum CodingKeys: String, CodingKey { case changed; case renamedFolders = "renamed_folders" }
}

struct RecycledAsset: Decodable, Identifiable {
    let id: String
    let root: Int
    let name: String
    let path: String?
    let kind: String?
}

struct Trash: Decodable {
    let items: [RecycledAsset]
}

struct Filters: Codable, Hashable {
    var extensions = ""
    var minSize = ""
    var maxSize = ""
    var from = ""
    var through = ""
    var colors: Set<String> = []
    var shape = ""
    var rating = ""
    var minWidth = ""
    var maxWidth = ""
    var minHeight = ""
    var maxHeight = ""

    var query: [String: String] {
        let sizes = ["min_size": minSize, "max_size": maxSize].mapValues { text -> String in
            guard let value = Double(text), value.isFinite, value >= 0, value < 8_000_000_000_000 else { return text }
            return String(Int64(value * 1_048_576))
        }
        var values = sizes.merging([
            "extensions": extensions,
            "colors": colors.sorted().joined(separator: ","), "shape": shape, "rating": rating,
            "min_width": minWidth, "max_width": maxWidth, "min_height": minHeight, "max_height": maxHeight,
        ]) { first, _ in first }.filter { !$0.value.isEmpty }
        if let start = date(from) { values["modified_after"] = String(Int(start.timeIntervalSince1970)) }
        if let end = date(through), let exclusive = Calendar.current.date(byAdding: .day, value: 1, to: end) {
            values["modified_before"] = String(Int(exclusive.timeIntervalSince1970))
        }
        return values
    }

    var invalidDates: Bool {
        let start = date(from), end = date(through)
        if !from.isEmpty && start == nil || !through.isEmpty && end == nil { return true }
        if let start, let end { return start > end }
        return false
    }

    private func date(_ value: String) -> Date? {
        guard !value.isEmpty else { return nil }
        let parser = DateFormatter()
        parser.locale = Locale(identifier: "en_US_POSIX")
        parser.calendar = Calendar(identifier: .gregorian)
        parser.dateFormat = "yyyy-MM-dd"
        guard let day = parser.date(from: value), parser.string(from: day) == value else { return nil }
        return day
    }
    var revisionKey: String {
        let dimensions = [shape, minWidth, maxWidth, minHeight, maxHeight].contains { !$0.isEmpty }
        if !colors.isEmpty { return dimensions ? "visual" : "colors" }
        return dimensions ? "dimensions" : "items"
    }
}

enum CatalogSearchScope: String, Codable, Hashable, Identifiable {
    case view, subfolders, library, all
    var id: Self { self }
}

struct Route: Codable, Hashable {
    var root: Int?
    var folder = ""
    var mode = "all"
    var search = ""
    var kind = "all"
    var sort = "modified"
    var recursive = true
    var filters = Filters()
    var assistantQuery: [String: String]?
    var searchScope: CatalogSearchScope?
    var searchSort: String?

    var searchText: String { search.trimmingCharacters(in: .whitespacesAndNewlines) }
    var hasSearch: Bool { !searchText.isEmpty }
    var currentSearchScope: CatalogSearchScope { searchScope ?? .view }
    var listingSort: String { searchSort ?? sort }

    private var assistantRefinements: [[String: String]] {
        guard let raw = assistantQuery?["refine"], let data = raw.data(using: .utf8) else { return [] }
        return (try? JSONDecoder().decode([[String: String]].self, from: data)) ?? []
    }

    var revisionKey: String {
        guard let assistantQuery else { return filters.revisionKey }
        let layers = [assistantQuery] + assistantRefinements
        let colors = !filters.colors.isEmpty || layers.contains { !($0["colors"] ?? "").isEmpty }
        let fields = ["shape", "min_width", "max_width", "min_height", "max_height"]
        let dimensions = ["dimensions", "visual"].contains(filters.revisionKey) ||
            layers.contains { layer in fields.contains { !(layer[$0] ?? "").isEmpty } }
        return colors ? (dimensions ? "visual" : "colors") : (dimensions ? "dimensions" : "items")
    }

    func query(_ catalog: Catalog) -> [String: String] {
        var values = filters.query
        if var original = assistantQuery {
            if hasSearch { values["search"] = searchText }
            if kind != "all" { values["kind"] = kind }
            if !values.isEmpty, let data = try? JSONEncoder().encode(assistantRefinements + [values]) {
                original["refine"] = String(decoding: data, as: UTF8.self)
            }
            if (original["root"] ?? "").isEmpty {
                let allowed = original["available_roots"].map { Set($0.split(separator: ",").map(String.init)) }
                original["available_roots"] = catalog.roots.filter { $0.available != false }
                    .map { String($0.id) }.filter { allowed?.contains($0) ?? true }.joined(separator: ",")
            }
            original["sort"] = listingSort
            original["snapshot"] = "browse"
            original["revision"] = catalog.browseRevisions[revisionKey]
            return original
        }
        values["root"] = root.map(String.init) ?? ""
        values["folder"] = mode == "folder" ? folder : ""
        values["tag"] = mode == "tag" ? folder : ""
        values["view"] = ["favorite", "image", "video", "audio"].contains(mode) ? mode : "all"
        values["recursive"] = mode == "folder" && !recursive ? "0" : "1"
        values["search"] = searchText
        values["kind"] = kind
        values["sort"] = listingSort
        values["snapshot"] = "browse"
        values["revision"] = catalog.browseRevisions[revisionKey]
        if hasSearch && mode != "trash" {
            switch currentSearchScope {
            case .view: break
            case .subfolders:
                values["recursive"] = "1"
            case .library:
                values["recursive"] = "1"
                values["folder"] = ""
            case .all:
                values["recursive"] = "1"
                values["root"] = ""
                values["folder"] = ""
            }
        }
        if values["root"] == "" {
            values["available_roots"] = catalog.roots.filter { $0.available != false }.map { String($0.id) }.joined(separator: ",")
        }
        return values
    }
}

struct AssistantSearchReference: Equatable {
    let query: [String: String]
    let description: String
}

struct LibraryTab: Codable, Identifiable {
    var id = UUID()
    var route: Route
    var first = 0
    var selectedIDs: [Int]?
}

struct SavedView: Codable, Identifiable {
    var id = UUID()
    var name: String
    var route: Route
}

struct TagDraft: Codable {
    let identity: String
    let modified: Double?
    let baseline: String
    let text: String
}

struct Preferences: Codable {
    var restoreWorkspace = true
    var backgroundThumbnails = true
    var thumbnailSize = 156.0
    var showList = false
    var folderSort = "name"
    var showType = true
    var showTags = true
    var theme = "system"
    var endpoint = ""
    var model = ""
    var budget = 20
    var team = true
}

enum WorkspacePane: String {
    case tags, preview
}

struct WorkspaceState: Codable {
    struct LegacyScope: Codable {
        let mode: String?
        let source: String?
        let folder: String?
    }
    var tabs: [LibraryTab]?
    var active: UUID?
    var lastRoot: Int?
    var pinned: [SavedView]?
    var smart: [SavedView]?
    var preferences: Preferences?
    var tagDrafts: [String: TagDraft]?
    var expandedFolders: [Int: Set<String>]?
    var paneHeights: [String: Double]?
    var scope: LegacyScope?
    var lastLibrary: String?
    var organizerEndpoint: String?
    var organizerModel: String?
    var organizerLimit: Int?
    var organizerShare: Bool?
    var legacyThumbnails: Bool?
    var legacyRestore: Bool?
    enum CodingKeys: String, CodingKey {
        case tabs, active, lastRoot, pinned, smart, preferences, tagDrafts, expandedFolders, paneHeights, scope
        case lastLibrary = "last_library", organizerEndpoint = "organizer_endpoint", organizerModel = "organizer_model"
        case organizerLimit = "organizer_limit", organizerShare = "organizer_share"
        case legacyThumbnails = "background_thumbnails", legacyRestore = "restore_workspace"
    }
}
