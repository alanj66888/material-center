import SwiftUI

struct AssistantHistoryHit: Decodable, Identifiable {
    let conversation, title: String
    let turn: Int?
    let source, leading, match, trailing: String
    var id: String { "\(conversation):\(turn ?? 0)" }
}

struct AssistantHistoryResults: Decodable {
    let results: [AssistantHistoryHit]
    let next: Int?
}

struct AssistantHistorySearch: View {
    @Environment(\.dismiss) private var dismiss
    let service: LibraryService
    let conversation: String
    var open: (AssistantHistoryHit) -> Void
    @FocusState private var searchFocused: Bool
    @State private var query = ""
    @State private var currentOnly = false
    @State private var results: [AssistantHistoryHit] = []
    @State private var selection: String?
    @State private var next: Int?
    @State private var loading = false
    @State private var error: String?
    @State private var loadedQuery: Search?

    private struct Search: Equatable {
        let query: String
        let currentOnly: Bool
    }
    private var search: Search { Search(query: query.trimmingCharacters(in: .whitespacesAndNewlines), currentOnly: currentOnly) }
    private var selected: AssistantHistoryHit? {
        loadedQuery == search ? results.first { $0.id == selection } : nil
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("搜索对话").font(.headline)
            TextField("对话标题、消息、文件名或整理方案", text: $query)
                .textFieldStyle(.roundedBorder).focused($searchFocused)
                .onSubmit { if let selected { choose(selected) } }
            Picker("搜索范围", selection: $currentOnly) {
                Text("全部对话").tag(false)
                Text("当前对话").tag(true)
            }.pickerStyle(.segmented).labelsHidden()
            List(selection: $selection) {
                ForEach(loadedQuery == search ? results : []) { hit in
                    VStack(alignment: .leading, spacing: 4) {
                        Text("\(hit.title) · \(hit.source)").font(.subheadline.weight(.semibold)).lineLimit(1)
                        Text("\(hit.leading)\(Text(hit.match).bold())\(hit.trailing)").font(.callout)
                    }.padding(.vertical, 4).frame(maxWidth: .infinity, alignment: .leading)
                        .contentShape(Rectangle()).tag(hit.id)
                        .onTapGesture(count: 2) { choose(hit) }
                }
            }.frame(minHeight: 300)
            HStack {
                if loading { ProgressView().controlSize(.small) }
                if let error { Text(error).foregroundStyle(.red).lineLimit(2) }
                else if loadedQuery == search && !search.query.isEmpty {
                    Text(results.isEmpty ? "没有匹配的对话或消息" : "已显示 \(results.count.formatted()) 条结果")
                        .font(.caption).foregroundStyle(.secondary)
                }
                Spacer()
                if let next, loadedQuery == search {
                    Button("加载更多结果") { Task { await load(search, offset: next) } }.disabled(loading)
                }
                Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("打开") { if let selected { choose(selected) } }
                    .buttonStyle(.borderedProminent).keyboardShortcut(.defaultAction).disabled(selected == nil)
            }
        }
        .padding(18).frame(minWidth: 560)
        .onAppear { searchFocused = true }
        .task(id: search) {
            let requested = search
            loadedQuery = nil
            error = nil
            loading = false
            guard !requested.query.isEmpty else { return }
            try? await Task.sleep(for: .milliseconds(165))
            guard !Task.isCancelled else { return }
            await load(requested, offset: 0)
        }
    }

    private func choose(_ hit: AssistantHistoryHit) {
        guard loadedQuery == search else { return }
        open(hit)
        dismiss()
    }

    private func load(_ requested: Search, offset: Int) async {
        guard !loading && requested == search else { return }
        loading = true
        defer { if requested == search && !Task.isCancelled { loading = false } }
        do {
            var args: [String: Any] = ["query": requested.query, "offset": offset]
            if requested.currentOnly { args["conversation"] = conversation }
            let page: AssistantHistoryResults = try await service.call("assistant-history-search", args)
            guard requested == search && !Task.isCancelled else { return }
            if offset == 0 {
                results = page.results
                selection = results.first?.id
            } else {
                results += page.results
            }
            next = page.next
            loadedQuery = requested
            error = nil
        } catch {
            if requested == search && !Task.isCancelled { self.error = error.localizedDescription }
        }
    }
}
