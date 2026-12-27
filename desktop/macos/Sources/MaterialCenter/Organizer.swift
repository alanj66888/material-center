import SwiftUI

struct OrganizerJob: Decodable, Identifiable {
    let id: String
    let source: String
    let folder: String
    let scopeLabel: String?
    enum CodingKeys: String, CodingKey {
        case id, source, folder
        case scopeLabel = "scope_label"
    }
    var title: String {
        if let scopeLabel, !scopeLabel.isEmpty { return scopeLabel }
        let root = URL(fileURLWithPath: source).lastPathComponent
        return folder.isEmpty ? root : "\(root) / \(folder)"
    }
}

struct OrganizerJobs: Decodable { let jobs: [OrganizerJob] }

struct OrganizerStatus: Decodable {
    let id: String
    let endpoint: String
    let budget: Int
    let spent: Int
    let total: Int
    let scanned: Int
    let items: [String: Int]
    let running: Bool
    let scanComplete: Bool
    let lastError: String
    let hasSavedKey: Bool?
    enum CodingKeys: String, CodingKey {
        case id, endpoint, budget, spent, total, scanned, items, running
        case scanComplete = "scan_complete", lastError = "last_error"
        case hasSavedKey = "has_saved_key"
    }
}

struct Suggestions: Decodable {
    struct Item: Decodable, Identifiable, Hashable {
        let id: Int
        let name: String
        let path: String
        let tags: [String]
    }
    let suggestions: [Item]
}

struct OrganizerWindow: View {
    @ObservedObject var model: LibraryModel
    var initialJob: String? = nil
    @Environment(\.dismiss) private var dismiss
    @State private var jobs: [OrganizerJob] = []
    @State private var selected: String?
    @State private var status: OrganizerStatus?
    @State private var error: String?
    @State private var form: FormMode?
    @State private var starting = false
    @State private var page: Suggestions?
    @State private var reviewed: [Int: Set<String>] = [:]

    enum FormMode: String, Identifiable {
        case create, run, retry, budget
        var id: String { rawValue }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("AI 整理任务").font(.title2)
                Spacer()
                Button("新建任务", systemImage: "plus") { form = .create }
                    .disabled(model.currentLibrary == nil || model.route.mode != "folder")
            }
            if jobs.isEmpty {
                ContentUnavailableView("暂无整理任务", systemImage: "sparkles", description: Text("在素材库中为当前文件夹创建任务。"))
            } else if let page {
                review(page)
            } else {
                Picker("任务", selection: $selected) {
                    ForEach(jobs) { job in Text(job.title).tag(Optional(job.id)) }
                }
                if let status {
                    VStack(alignment: .leading, spacing: 8) {
                        ProgressView(value: Double(status.scanned), total: Double(max(1, status.total)))
                        Text("已检查 \(status.scanned.formatted()) / \(status.total.formatted()) 项")
                        Text("已计入 \(status.spent.formatted()) / \(status.budget.formatted()) 次调用 · 待审核 \(status.items["review", default: 0]) 项")
                        Text("无封面 \(status.items["missing", default: 0]) · 等待队友 \(status.items["waiting", default: 0]) · 达上限 \(status.items["budget", default: 0])")
                            .foregroundStyle(.secondary)
                        if status.items["uncertain", default: 0] > 0 {
                            Text("调用结果未确认 \(status.items["uncertain", default: 0]) 项")
                        }
                        if status.items["changed", default: 0] > 0 {
                            Text("已变更或移除 \(status.items["changed", default: 0]) 项")
                        }
                        if !status.lastError.isEmpty { Text(status.lastError).foregroundStyle(.secondary) }
                        HStack {
                            Button("开始或继续") { form = .run }
                                .buttonStyle(.borderedProminent)
                                .disabled(status.running || starting || (status.scanComplete &&
                                    status.items["todo", default: 0] == 0 &&
                                    !(status.budget > status.spent && status.items["budget", default: 0] > 0)))
                            Button("暂停") {
                                Task { await submit("ai-job-pause", ["job": status.id]) }
                            }.disabled(!status.running)
                            Button("复查等待项") { form = .retry }.disabled(status.running || starting)
                            Button("调整上限") { form = .budget }.disabled(status.running || starting)
                            Button("审核建议") { Task { await loadReview() } }
                                .disabled(status.running || starting || status.items["review", default: 0] == 0)
                        }
                    }
                    .padding(.vertical, 6)
                }
            }
            Spacer(minLength: 4)
            HStack {
                if let error { Text(error).foregroundStyle(.red).lineLimit(2) }
                Spacer()
                Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction)
            }
        }
        .padding(20)
        .frame(minWidth: 610, minHeight: 325)
        .task { selected = initialJob; await list() }
        .task(id: selected) {
            while !Task.isCancelled {
                await readStatus()
                try? await Task.sleep(for: .seconds(1))
            }
        }
        .sheet(item: $form) { insertForm($0) }
    }

    @ViewBuilder
    private func insertForm(_ mode: FormMode) -> some View {
        if mode == .create, let library = model.currentLibrary {
            JobForm(title: "新建 AI 整理任务", source: library.path,
                    folder: model.route.folder, initial: model.preferences, service: model.service) { endpoint, modelName, budget, share, profile in
                Task {
                    guard let connection = model.service else { return }
                    do {
                        var parameters: [String: Any] = [
                            "source": library.path, "folder": model.route.folder, "endpoint": endpoint,
                            "model": modelName, "budget": budget, "share": share,
                        ]
                        if !profile.isEmpty { parameters["profile"] = profile }
                        let added: OrganizerStatus = try await connection.call("ai-job-create", parameters)
                        await list()
                        selected = added.id
                    } catch { self.error = error.localizedDescription }
                }
            }
        } else if let status {
            BudgetForm(title: mode == .budget ? "调整总调用上限" : "确认任务预算", status: status,
                       editing: mode == .budget) { key, budget in
                if mode == .budget {
                    Task { await submit("ai-job-budget", ["job": status.id, "budget": budget]) }
                } else {
                    begin(status, key: key, retry: mode == .retry)
                }
            }
        }
    }

    private func list() async {
        guard let connection = model.service else { return }
        do {
            let response: OrganizerJobs = try await connection.call("ai-jobs")
            jobs = response.jobs
            if !jobs.contains(where: { $0.id == selected }) { selected = jobs.first?.id }
        } catch { self.error = error.localizedDescription }
    }

    private func readStatus() async {
        guard let selected, let connection = model.service else { return }
        do {
            let reply: OrganizerStatus = try await connection.call("ai-job-status", ["job": selected])
            if self.selected == selected, !Task.isCancelled { status = reply }
        } catch { self.error = error.localizedDescription }
    }

    private func submit(_ method: String, _ parameters: [String: Any]) async {
        guard let connection = model.service else { return }
        do {
            let _: Acknowledgement = try await connection.call(method, parameters)
            await readStatus()
        } catch { self.error = error.localizedDescription }
    }

    private func begin(_ job: OrganizerStatus, key: String, retry: Bool) {
        guard let connection = model.service else { return }
        starting = true
        Task {
            defer { starting = false }
            do {
                let reply: OrganizerStatus = try await connection.call("ai-job-run", [
                    "job": job.id, "api_key": key, "approved_budget": job.budget, "retry": retry
                ])
                if selected == job.id { status = reply }
            } catch { self.error = error.localizedDescription }
        }
    }

    private func review(_ page: Suggestions) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            List(page.suggestions) { asset in
                VStack(alignment: .leading, spacing: 5) {
                    Text(asset.name).font(.headline)
                    Text(asset.path).foregroundStyle(.secondary).font(.caption).lineLimit(1)
                    ForEach(asset.tags, id: \.self) { tag in
                        Toggle(tag, isOn: Binding(get: { reviewed[asset.id]?.contains(tag) == true }, set: {
                            if $0 { reviewed[asset.id, default: []].insert(tag) }
                            else { reviewed[asset.id, default: []].remove(tag) }
                        })).toggleStyle(.checkbox)
                    }
                }
                .padding(.vertical, 4)
            }
            .frame(minHeight: 240)
            HStack {
                Button("返回任务") { self.page = nil }
                Button("全部勾选") { reviewed = Dictionary(uniqueKeysWithValues: page.suggestions.map { ($0.id, Set($0.tags)) }) }
                Spacer()
                Button("跳过本页") {
                    let skip = Dictionary(uniqueKeysWithValues: page.suggestions.map { (String($0.id), [String]()) })
                    Task { await apply(skip, discard: true) }
                }
                Button("应用所选") {
                    let choices = Dictionary(uniqueKeysWithValues: reviewed.filter { !$0.value.isEmpty }.map { (String($0.key), $0.value.sorted()) })
                    Task { await apply(choices, discard: false) }
                }
                .buttonStyle(.borderedProminent)
                .disabled(!reviewed.values.contains { !$0.isEmpty })
            }
        }
    }

    private func loadReview() async {
        guard let connection = model.service, let selected else { return }
        do {
            let response: Suggestions = try await connection.call("ai-job-review", ["job": selected])
            reviewed = [:]
            page = response.suggestions.isEmpty ? nil : response
            if page == nil { await readStatus() }
        } catch { self.error = error.localizedDescription }
    }

    private func apply(_ choices: [String: [String]], discard: Bool) async {
        struct Result: Decodable { let applied: Int; let changed: Int; let errors: [String] }
        guard let connection = model.service, let selected else { return }
        do {
            let result: Result = try await connection.call("ai-job-apply", ["job": selected, "choices": choices, "discard": discard])
            if result.applied > 0 { await model.refresh(force: true) }
            error = result.errors.first ?? (result.changed > 0 ? "已跳过 \(result.changed) 项已移动或替换的素材。" : nil)
            await loadReview()
        } catch { self.error = error.localizedDescription }
    }
}

struct JobForm: View {
    @Environment(\.dismiss) private var dismiss
    let title: String
    let source: String
    let folder: String
    let initial: Preferences
    let service: LibraryService?
    let accept: (String, String, Int, Bool, String) -> Void
    @State private var draft = Preferences()
    @State private var profiles: [ModelConnection] = []
    @State private var profile = ""
    @State private var error: String?

    var body: some View {
        Form {
            LabeledContent("整理范围", value: URL(fileURLWithPath: source).appendingPathComponent(folder).path)
            if !profiles.isEmpty {
                Picker("素材识别连接", selection: $profile) {
                    Text("手动配置").tag("")
                    ForEach(profiles) { item in Text("\(item.name) · \(item.visionModel)").tag(item.id) }
                }
            }
            if profile.isEmpty {
                TextField("接口地址", text: $draft.endpoint)
                TextField("视觉模型", text: $draft.model)
            }
            if let error { Text(error).foregroundStyle(.secondary) }
            TextField("总调用上限", value: $draft.budget, format: .number)
            Toggle("复用团队建议", isOn: $draft.team)
            HStack {
                Spacer()
                Button("取消") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("创建任务") {
                    dismiss()
                    accept(draft.endpoint, draft.model, draft.budget, draft.team, profile)
                }
                .keyboardShortcut(.defaultAction)
                .disabled((profile.isEmpty && (draft.endpoint.isEmpty || draft.model.isEmpty)) || !(0...1_000_000).contains(draft.budget))
            }
        }
        .formStyle(.grouped).frame(width: 460).padding(14)
        .navigationTitle(title)
        .onAppear { draft = initial }
        .task {
            guard let service else { return }
            do {
                profiles = try await ModelConnection.read(service).filter { !$0.visionModel.isEmpty }
                profile = profiles.first { $0.defaultVision }?.id ?? ""
            } catch { self.error = error.localizedDescription }
        }
    }
}

struct BudgetForm: View {
    @Environment(\.dismiss) private var dismiss
    let title: String
    let status: OrganizerStatus
    let editing: Bool
    let accept: (String, Int) -> Void
    @State private var key = ""
    @State private var budget = 0

    var body: some View {
        Form {
            Text(title).font(.headline)
            if editing {
                TextField("任务总调用上限", value: $budget, format: .number)
                Text("已经计入 \(status.spent) 次调用。")
            } else {
                if status.budget > status.spent {
                    Text("最多还可调用 \(status.budget - status.spent) 次。每次只发送一张缓存封面。")
                    Text(status.endpoint).foregroundStyle(.secondary)
                    SecureField("API 密钥（本次运行）", text: $key,
                                prompt: status.hasSavedKey == true ? Text("留空使用已保存密钥") : nil)
                } else {
                    Text("本次只使用已有建议。")
                }
            }
            HStack {
                Spacer()
                Button("取消") { dismiss() }.keyboardShortcut(.cancelAction)
                Button(editing ? "保存" : "继续整理") {
                    dismiss()
                    accept(key.trimmingCharacters(in: .whitespacesAndNewlines), budget)
                    key = ""
                }.keyboardShortcut(.defaultAction)
                    .disabled(editing && (budget < status.spent || budget > 1_000_000))
            }
        }
        .formStyle(.grouped).frame(width: 440).padding(14)
        .onAppear { budget = status.budget }
    }
}
