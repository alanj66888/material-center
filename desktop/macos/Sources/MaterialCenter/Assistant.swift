import SwiftUI
import AppKit

struct AssistantAsset: Decodable, Identifiable {
    struct Change: Decodable { let before: String; let after: String }
    let id: Int
    let path: String
    let name: String
    let change: Change?
    let reviewNote: String?
    let clipID: Int?
    let startMS: Int?
    let caption: String?
    let previewIdentity: String?
    var listIdentity: Int { clipID ?? id }

    enum CodingKeys: String, CodingKey {
        case id, path, name, change, caption
        case reviewNote = "review_note"
        case clipID = "clip_id", startMS = "start_ms", previewIdentity = "preview_identity"
    }
}

struct AssistantHistory: Decodable {
    let turns: [AssistantTurn]
    let running: Bool
    let settings: [String: String]
    let conversation: AssistantConversation
    let conversations: [AssistantConversation]
    let older: Bool
    let newer: Bool?
    let active: AssistantActivity?
}

struct AssistantStep: Decodable, Identifiable {
    let id: Int
    let title: String
    let detail: String
}

struct AssistantActivity: Decodable {
    let id: Int?
    let conversation: String?
    let user: String?
    let stage: String?
    let calls: Int?
    let steps: [AssistantStep]?
    let results: [AssistantTurn.Match]?
    let scopeSummary: String?
    let partialReply: String?

    enum CodingKeys: String, CodingKey {
        case id, conversation, user, stage, calls, steps, results
        case scopeSummary = "scope_summary", partialReply = "partial_reply"
    }
}

struct AssistantConversation: Decodable, Identifiable {
    let id: String
    let title: String
    let draft: String?
    let draftScope: String?

    enum CodingKeys: String, CodingKey {
        case id, title, draft
        case draftScope = "draft_scope"
    }
}

struct AssistantTurn: Decodable, Identifiable {
    struct Match: Decodable, Identifiable {
        let scope: String
        let count: Int
        let groups: Int?
        let clips: Int?
        var id: String { scope }
    }
    struct Usage: Decodable {
        let input, output, cached, reported: Int?
        enum CodingKeys: String, CodingKey {
            case input = "input_tokens", output = "output_tokens"
            case cached = "cached_input_tokens", reported = "reported_calls"
        }
    }
    let id: Int
    let user: String
    let reply: String
    let calls: Int
    let results: [Match]
    var plans: [AssistantPlan]
    let usage: Usage?
    let status: String
    let localOnly: Bool
    let steps: [AssistantStep]?
    let scopeSummary: String?
    let scopeMode: String?

    enum CodingKeys: String, CodingKey {
        case id, user, reply, calls, results, plans, usage, status, steps
        case localOnly = "local_only"
        case scopeSummary = "scope_summary"
        case scopeMode = "scope_mode"
    }

    var usageLabel: String {
        var label = "模型调用 \(calls) 次"
        guard let usage, let reported = usage.reported, reported > 0,
              let input = usage.input, let output = usage.output else { return label }
        if reported < calls { label += " · \(reported) 次已回传用量" }
        label += " · 输入 \(input.formatted()) · 输出 \(output.formatted()) token"
        if let cached = usage.cached, cached > 0 { label += " · 缓存命中 \(cached.formatted())" }
        return label
    }
}

struct AssistantPlan: Decodable, Identifiable {
    enum Value: Decodable {
        case tags([String]), number(Int), toggle(Bool)
        init(from decoder: Decoder) throws {
            let value = try decoder.singleValueContainer()
            if let tags = try? value.decode([String].self) { self = .tags(tags) }
            else if let number = try? value.decode(Int.self) { self = .number(number) }
            else { self = .toggle(try value.decode(Bool.self)) }
        }
    }
    struct Outcome: Decodable {
        let error: String?
        let count: Int?
        let excluded: [Int]?
        let job: String?
    }
    let id: String
    let operation: String
    let value: Value
    let count: Int
    let scope: String
    let status: String
    let result: Outcome?
    var undoRemaining: Int?
    var undone: Int?
    let recognitionModel: String?
    let recognitionName: String?
    let hasRecognitionTargets: Bool?

    enum CodingKeys: String, CodingKey {
        case id, operation, value, count, scope, status, result, undone
        case undoRemaining = "undo_remaining"
        case recognitionModel = "recognition_model", recognitionName = "recognition_name"
        case hasRecognitionTargets = "has_recognition_targets"
    }

    var description: String {
        switch (operation, value) {
        case ("append_tags", .tags(let tags)): return "追加标签 " + tags.joined(separator: "、")
        case ("remove_tags", .tags(let tags)): return "移除标签 " + tags.joined(separator: "、")
        case ("rating", .number(let score)): return "设为 \(score) 星"
        case ("favorite", .toggle(let favorite)): return favorite ? "添加到个人收藏" : "从个人收藏移除"
        case ("recognize_folder", .number(let cap)): return "建立识别任务 · 调用上限 \(cap) 次"
        default: return operation
        }
    }
}

struct AssistantResultPage: Decodable {
    let total: Int
    let offset: Int
    let sample: [AssistantAsset]
}

struct AssistantView: View {
    @ObservedObject var model: LibraryModel
    @Environment(\.openWindow) private var openWindow
    @State private var history: [AssistantTurn] = []
    @State private var input = ""
    @State private var endpoint = ""
    @State private var modelName = ""
    @State private var secret = ""
    @State private var scope = "view"
    @State private var settings = false
    @State private var managingModels = false
    @State private var modelProfiles: [ModelConnection] = []
    @State private var selectedProfile = "default"
    @State private var selectedVision = ""
    @State private var jobs = false
    @State private var jobToOpen: String?
    @State private var active = false
    @State private var remoteActive = false
    @State private var reviewBusy = false
    @State private var note = ""
    @State private var requestID: String?
    @State private var browser: BrowserRequest?
    @State private var templateRequest: TemplateRequest?
    @State private var localEditRequest: LocalEditRequest?
    @State private var conversations: [AssistantConversation] = []
    @State private var conversation = ""
    @State private var changingChat = false
    @State private var reading = false
    @State private var older = false
    @State private var newer = false
    @State private var focusedTurn: Int?
    @State private var scrollRequest = UUID()
    @State private var searchingHistory = false
    @State private var historyHit: AssistantHistoryHit?
    @State private var pendingInput: String?
    @State private var runningTask: AssistantActivity?
    @State private var expandActiveSteps = true
    @State private var suppressNextEmptyDraft = false
    @State private var focusComposer = 0
    @State private var draftTask: Task<Void, Never>?
    @State private var rename = false
    @State private var titleDraft = ""

    private struct BrowserRequest: Identifiable {
        var id = UUID()
        let title: String
        let read: (Int) async throws -> AssistantResultPage
        var apply: (([Int]) async -> Void)? = nil
        var clips = false
        var undo = false
    }

    private struct LocalEditRequest: Identifiable {
        let id = UUID()
        let operation: AssistantLocalEdit
        let description: String
        let context: [String: Any]
        let mode: String
    }

    private struct TemplateRequest: Identifiable {
        var id = UUID()
        let seed: AssistantTemplate?
    }

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Menu {
                    ForEach(conversations) { chat in
                        Button {
                            Task { await changeChat("select", id: chat.id) }
                        } label: {
                            if chat.id == conversation { Label(chat.title, systemImage: "checkmark") }
                            else { Text(chat.title) }
                        }
                    }
                } label: {
                    Text(conversations.first(where: { $0.id == conversation })?.title ?? "对话历史")
                        .lineLimit(1)
                        .frame(maxWidth: 170, alignment: .leading)
                }
                .fixedSize()
                .disabled(busy || conversation.isEmpty)
                Button("新建对话", systemImage: "plus") { Task { await changeChat("create") } }
                    .labelStyle(.iconOnly).disabled(busy || conversation.isEmpty)
                    .help("新建对话")
                Button("重命名对话", systemImage: "pencil") {
                    titleDraft = conversations.first(where: { $0.id == conversation })?.title ?? ""
                    rename = true
                }.labelStyle(.iconOnly).disabled(busy || conversation.isEmpty)
                    .help("重命名对话")
                Button("搜索对话", systemImage: "magnifyingglass") { searchingHistory = true }
                    .labelStyle(.iconOnly).help("搜索对话（⌘F）")
                    .keyboardShortcut("f", modifiers: .command).disabled(busy || conversation.isEmpty)
                Spacer()
                Button("模型设置", systemImage: "slider.horizontal.3") { settings = true }
                    .labelStyle(.iconOnly).help("模型设置")
                Button("整理任务", systemImage: "checklist") { jobToOpen = nil; jobs = true }
            }
            .padding(12)
            Divider()
            ScrollViewReader { reader in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 12) {
                        if older, let first = history.first {
                            Button("加载更早消息") {
                                Task {
                                    await refresh(before: first.id)
                                    reader.scrollTo(first.id, anchor: .top)
                                }
                            }.disabled(reading)
                        }
                        if history.isEmpty && pendingInput == nil && runningTask == nil {
                            ContentUnavailableView("把素材任务交给助手", systemImage: "sparkles",
                                                   description: Text("试试查找某个项目的素材，再让助手准备一批标签方案。"))
                        }
                        ForEach(history) { turn in
                            message(turn)
                                .overlay {
                                    if focusedTurn == turn.id {
                                        RoundedRectangle(cornerRadius: 10).strokeBorder(Color.accentColor, lineWidth: 2)
                                            .allowsHitTesting(false)
                                    }
                                }.id(turn.id)
                        }
                        if focusedTurn != nil, newer, let last = history.last {
                            Button("加载更新消息") { Task { await refresh(after: last.id) } }.disabled(reading)
                        }
                        if let task = runningTask, let id = task.id {
                            VStack(alignment: .leading, spacing: 7) {
                                Text(task.user ?? "").font(.headline).textSelection(.enabled)
                                if let source = task.scopeSummary, !source.isEmpty {
                                    Text(source).font(.caption).foregroundStyle(.secondary)
                                }
                                Text("\(task.stage ?? "") · 已调用 \(task.calls ?? 0) 次")
                                    .font(.caption).foregroundStyle(.secondary)
                                if let steps = task.steps, !steps.isEmpty {
                                    DisclosureGroup("执行步骤", isExpanded: $expandActiveSteps) { stepList(steps) }
                                }
                                ForEach(task.results ?? []) { match in resultButton(match, turn: id) }
                                if let text = task.partialReply, !text.isEmpty {
                                    Text(text).textSelection(.enabled)
                                }
                            }.padding(12).frame(maxWidth: .infinity, alignment: .leading)
                                .background(.quaternary, in: RoundedRectangle(cornerRadius: 10))
                                .id("pending")
                        } else if let pendingInput {
                            Text(pendingInput).font(.headline).textSelection(.enabled).id("pending")
                        }
                    }
                    .padding(14)
                }
                .onChange(of: history.last?.id) { _, last in
                    if focusedTurn == nil, let last { reader.scrollTo(last, anchor: .bottom) }
                }
                .onChange(of: scrollRequest) { _, _ in
                    if let focusedTurn { reader.scrollTo(focusedTurn, anchor: .top) }
                    else if let last = history.last { reader.scrollTo(last.id, anchor: .bottom) }
                }
                .onChange(of: pendingInput) { _, pending in
                    if pending != nil { reader.scrollTo("pending", anchor: .bottom) }
                }
                .onChange(of: runningTask?.id) { _, id in
                    if id != nil { reader.scrollTo("pending", anchor: .bottom) }
                }
                .overlay(alignment: .bottomTrailing) {
                    if focusedTurn != nil {
                        Button("回到最新", systemImage: "arrow.down.to.line") {
                            Task { await refresh(resetFeed: true) }
                        }.buttonStyle(.bordered).controlSize(.small).padding(12).disabled(reading)
                    } else if let reply = runningTask?.partialReply, !reply.isEmpty {
                        Button("跳到最新回复", systemImage: "arrow.down") { reader.scrollTo("pending", anchor: .bottom) }
                            .buttonStyle(.bordered).controlSize(.small).padding(12)
                    }
                }
            }
            Divider()
            VStack(alignment: .leading, spacing: 7) {
                HStack(spacing: 8) {
                    if model.assistantSearchReference == nil {
                        Picker("素材范围", selection: $scope) {
                            ForEach(AssistantScope.allCases) { Text($0.label).tag($0.rawValue) }
                        }.labelsHidden().fixedSize().disabled(busy)
                    } else {
                        Button("取消引用") {
                            model.assistantSearchReference = nil
                            focusComposer += 1
                        }.disabled(busy)
                    }
                    Text(scopeDetails.description).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                        .help(scopeDetails.description)
                    Spacer()
                    localEditMenu
                    Button("查台词") {
                        if !input.trimmingCharacters(in: .whitespacesAndNewlines).hasPrefix("/台词 ") {
                            input = "/台词 " + input.trimmingCharacters(in: .whitespacesAndNewlines)
                        }
                        send(local: true)
                    }.disabled(!canSend || input.count > 160).help("用输入框中的词句查找已有字幕")
                }
                ZStack(alignment: .topLeading) {
                    AssistantComposer(text: $input, focusRequest: focusComposer) { send(local: false) }
                        .disabled(conversation.isEmpty || changingChat)
                    if input.isEmpty {
                        Text("例如：查找澄碧湖的航拍，准备一批候选标签")
                            .foregroundStyle(.secondary).padding(.horizontal, 8).padding(.vertical, 6)
                            .allowsHitTesting(false)
                    }
                }
                .frame(height: 76)
                .clipShape(RoundedRectangle(cornerRadius: 6))
                .overlay(RoundedRectangle(cornerRadius: 6).strokeBorder(.quaternary))
                HStack {
                    Button("本机查找") { send(local: true) }.disabled(!canSend)
                    Button("本机查重") { send(local: true, retryText: "/查重") }
                        .disabled(busy || conversation.isEmpty || !scopeDetails.available)
                    Button("任务模板") { openTemplates(input, scopeMode: effectiveScope, local: false) }.disabled(busy)
                    if active || remoteActive {
                        Button("停止") { Task { await stop() } }
                    }
                    Text(note).font(.caption).foregroundStyle(.secondary).lineLimit(2)
                    Spacer()
                    Button("发送") { send(local: false) }
                        .buttonStyle(.borderedProminent)
                        .disabled(!canSend).help("Return 发送，Shift+Return 换行")
                }
            }
            .padding(12)
        }
        .frame(minWidth: 460, minHeight: 460)
        .task {
            endpoint = model.preferences.endpoint
            modelName = model.preferences.model
            await refresh(restore: true)
            await readModelProfiles()
            if model.assistantSearchReference != nil { focusComposer += 1 }
            while !Task.isCancelled {
                if (active || remoteActive) && !reviewBusy { await readProgress() }
                try? await Task.sleep(for: .milliseconds(220))
            }
        }
        .onChange(of: input) { _, value in
            if suppressNextEmptyDraft {
                suppressNextEmptyDraft = false
                if value.isEmpty { return }
            }
            scheduleDraft(value, scopeMode: effectiveScope)
        }
        .onChange(of: scope) { _, _ in scheduleDraft(input, scopeMode: effectiveScope) }
        .onChange(of: model.assistantSearchReference) { _, reference in
            if reference != nil { focusComposer += 1 }
        }
        .onDisappear {
            secret = ""
            let previous = draftTask
            previous?.cancel()
            let draft = input, id = conversation, scopeMode = effectiveScope
            model.assistantSearchReference = nil
            if pendingInput == nil || !draft.isEmpty {
                Task {
                    await previous?.value
                    await saveDraft(draft, in: id, scopeMode: scopeMode)
                }
            }
        }
        .alert("重命名对话", isPresented: $rename) {
            TextField("对话名称", text: $titleDraft)
            Button("取消", role: .cancel) {}
            Button("保存") { Task { await changeChat("rename", id: conversation, title: titleDraft) } }
                .disabled(titleDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || titleDraft.count > 80)
        }
        .sheet(isPresented: $settings) { options }
        .sheet(isPresented: $searchingHistory, onDismiss: {
            if let hit = historyHit {
                historyHit = nil
                Task { await changeChat("select", id: hit.conversation, anchor: hit.turn, resetFeed: true) }
            }
        }) {
            if let service = model.service {
                AssistantHistorySearch(service: service, conversation: conversation) { historyHit = $0 }
            }
        }
        .sheet(isPresented: $jobs) { OrganizerWindow(model: model, initialJob: jobToOpen) }
        .sheet(item: $localEditRequest) { request in
            AssistantLocalEditPanel(operation: request.operation, scope: request.description) { argument in
                send(local: true, retryText: request.operation.rawValue + " " + argument,
                     captured: (request.context, request.mode))
            }
        }
        .sheet(item: $templateRequest) { request in
            if let service = model.service {
                AssistantTemplatesView(service: service, seed: request.seed, currentScope: effectiveScope,
                                       hasDraft: !input.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty) { item in
                    scope = item.scope
                    input = item.input
                    focusComposer += 1
                }
            }
        }
        .sheet(item: $browser) { request in
            AssistantBrowser(title: request.title, read: request.read, apply: request.apply,
                             clipModel: request.clips ? model : nil, undo: request.undo) { asset in
                await model.locateAssistantAsset(id: asset.id, path: asset.path)
                openWindow(id: "library")
            }
        }
    }

    private var busy: Bool { active || remoteActive || reviewBusy || changingChat }
    private var effectiveScope: String { model.assistantSearchReference == nil ? scope : "view" }

    private var localEditMenu: some View {
        Menu("本机整理") {
            ForEach(AssistantLocalEdit.allCases) { operation in
                Button(operation.title + (operation.requiresInput ? "…" : "")) { prepareLocalEdit(operation) }
            }
        }
        .fixedSize()
        .disabled(busy || conversation.isEmpty || !scopeDetails.available)
        .help("为指定素材范围生成待审核的整理方案")
    }

    private func prepareLocalEdit(_ operation: AssistantLocalEdit) {
        guard localEditRequest == nil, !busy, !reading, scopeDetails.available else { return }
        let context = model.assistantContext(scope: scope)
        let mode = effectiveScope
        if operation.requiresInput {
            localEditRequest = LocalEditRequest(operation: operation, description: scopeDetails.description,
                                                context: context, mode: mode)
        } else {
            send(local: true, retryText: operation.rawValue, captured: (context, mode))
        }
    }
    private var canSend: Bool {
        !busy && !conversation.isEmpty && scopeDetails.available && !input.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    private var scopeDetails: (description: String, available: Bool) {
        if let reference = model.assistantSearchReference { return ("已引用 \(reference.description)", true) }
        return switch scope {
        case "selection":
            model.selected.isEmpty ? ("先在素材库中选中素材", false) : ("\(model.selected.count.formatted()) 项素材", true)
        case "library":
            model.currentLibrary.map { ($0.name, true) } ?? ("先打开一个素材库", false)
        case "all":
            ("\((model.catalog?.roots.filter { $0.available != false }.count ?? 0).formatted()) 个已连接素材库", true)
        default:
            (model.contents, model.route.mode != "trash")
        }
    }

    private var options: some View {
        VStack(alignment: .leading) {
            Form {
                Picker("助手模型连接", selection: $selectedProfile) {
                    Text(defaultChat.map { "跟随默认 · \($0.chatLabel)" } ?? "跟随默认（使用手动配置）").tag("default")
                    Text("手动配置").tag("")
                    ForEach(modelProfiles.filter { !$0.chatModel.isEmpty }) { item in Text(item.chatLabel).tag(item.id) }
                }.onChange(of: selectedProfile) { _, _ in secret = "" }
                Button("管理模型连接") { managingModels = true }.disabled(model.service == nil)
                if chatConnection == nil {
                    TextField("接口地址", text: $endpoint)
                    TextField("支持工具调用的模型", text: $modelName)
                    SecureField("API 密钥（本次打开）", text: $secret)
                } else {
                    SecureField("临时密钥（可选）", text: $secret,
                                prompt: chatConnection?.hasKey == true ?
                                    Text("留空使用已保存密钥") : nil)
                }
                Picker("识别任务连接", selection: $selectedVision) {
                    let visionDefault = modelProfiles.first { $0.defaultVision }
                    Text(visionDefault.map { "跟随默认 · \($0.name) · \($0.visionModel)" } ?? "跟随默认").tag("")
                    ForEach(modelProfiles.filter { !$0.visionModel.isEmpty }) { item in
                        Text("\(item.name) · \(item.visionModel)").tag(item.id)
                    }
                }
                Text("模型可收到任务文字和少量命中的文件名、目录名及标签。确认整理方案后才会写入素材库。")
                    .font(.caption).foregroundStyle(.secondary)
            }.formStyle(.grouped)
            Button("完成") { settings = false }.keyboardShortcut(.defaultAction)
                .frame(maxWidth: .infinity, alignment: .trailing)
                .padding([.horizontal, .bottom], 14)
        }.frame(width: 470)
            .sheet(isPresented: $managingModels, onDismiss: { Task { await readModelProfiles() } }) {
                if let service = model.service { ModelConnectionsView(service: service) }
            }
    }

    private var defaultChat: ModelConnection? { modelProfiles.first { $0.defaultChat } }
    private var chatConnection: ModelConnection? {
        selectedProfile == "default" ? defaultChat : modelProfiles.first { $0.id == selectedProfile }
    }

    private func message(_ turn: AssistantTurn) -> some View {
        VStack(alignment: .leading, spacing: 7) {
            Text(turn.user).font(.headline).textSelection(.enabled)
            if let source = turn.scopeSummary, !source.isEmpty {
                Text(source).font(.caption).foregroundStyle(.secondary)
            }
            Text(turn.reply).textSelection(.enabled)
            HStack {
                Button("复制回复") {
                    NSPasteboard.general.clearContents()
                    if NSPasteboard.general.setString(turn.reply, forType: .string) { note = "已复制回复" }
                }
                Button("编辑重发") {
                    input = turn.user
                    focusComposer += 1
                }
                Button("存为模板") { openTemplates(turn.user, scopeMode: turn.scopeMode ?? scope, local: turn.localOnly) }
                    .disabled(busy)
                if ["failed", "stopped", "interrupted"].contains(turn.status) {
                    Button("重试") { send(local: turn.localOnly, retryText: turn.user) }
                        .disabled(busy).help("按当前素材范围和模型设置重试")
                }
            }.controlSize(.small)
            if let steps = turn.steps, !steps.isEmpty {
                DisclosureGroup("执行步骤") { stepList(steps) }
            }
            if turn.calls > 0 { Text(turn.usageLabel).font(.caption).foregroundStyle(.secondary) }
            ForEach(turn.results) { match in resultButton(match, turn: turn.id) }
            ForEach(turn.plans) { plan in
                Divider()
                Text("\(plan.description) · \(plan.count.formatted()) 项 · \(plan.scope)").font(.subheadline)
                if let name = plan.recognitionModel {
                    let connection = plan.recognitionName.flatMap { $0.isEmpty ? nil : $0 }
                    Text("识别模型  \(connection.map { "\($0) · " } ?? "")\(name)")
                        .font(.caption).foregroundStyle(.secondary)
                }
                HStack {
                    if plan.operation != "recognize_folder" {
                        Button(plan.status == "ready" ? "审核改动" : "查看方案素材") { inspect(plan) }.disabled(busy)
                    } else {
                        if plan.hasRecognitionTargets == true {
                            Button("查看识别范围") { inspect(plan) }
                        }
                        if let job = plan.result?.job {
                            Button("打开此任务") { jobToOpen = job; jobs = true }
                        }
                    }
                    if let remaining = plan.undoRemaining, remaining > 0, plan.status != "applying" {
                        Button("撤销改动（\(remaining.formatted())）") { inspect(plan, undo: true) }.disabled(busy)
                    }
                    if plan.status == "ready" {
                        if plan.operation == "recognize_folder" {
                            Button("确认创建任务") {
                            Task { await resolve(plan, approve: true) }
                            }.buttonStyle(.borderedProminent).disabled(busy)
                        }
                        Button("放弃") { Task { await resolve(plan, approve: false) } }.disabled(busy)
                    }
                }
                if plan.status != "ready" {
                    Text(planStatus(plan)).font(.caption).foregroundStyle(.secondary)
                    if let excluded = plan.result?.excluded, !excluded.isEmpty {
                        Text("已排除 \(excluded.count.formatted()) 项").font(.caption).foregroundStyle(.secondary)
                    }
                    if let undone = plan.undone, undone > 0 {
                        Text("已撤销 \(undone.formatted()) 项").font(.caption).foregroundStyle(.secondary)
                    }
                }
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(.quaternary, in: RoundedRectangle(cornerRadius: 10))
    }

    private func resultButton(_ match: AssistantTurn.Match, turn: Int) -> some View {
        Button(match.clips.map { "查看 \($0.formatted()) 个台词片段" } ??
               match.groups.map { "查看 \($0.formatted()) 组重复素材" } ?? "查看 \(match.count.formatted()) 项匹配素材") {
            if match.clips != nil {
                browser = BrowserRequest(title: "台词片段", read: { offset in
                    guard let service = model.service else { throw LibraryError(message: "素材服务未连接。") }
                    return try await service.call("assistant-clips", ["turn": turn, "scope": match.scope, "offset": offset])
                }, clips: true)
                return
            }
            Task {
                do {
                    try await model.browseAssistantResults(turn: turn, scope: match.scope)
                    openWindow(id: "library")
                } catch { note = error.localizedDescription }
            }
        }.disabled(match.count == 0).help("在素材网格中打开")
    }

    private func stepList(_ steps: [AssistantStep]) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            ForEach(steps) { step in Text("\(step.title) · \(step.detail)").font(.caption) }
        }.frame(maxWidth: .infinity, alignment: .leading)
    }

    private func planStatus(_ plan: AssistantPlan) -> String {
        switch plan.status {
        case "discarded": "已放弃"
        case "applying": "正在应用"
        case "interrupted": "应用中断，可检查已记录的改动"
        case "failed": plan.result?.error ?? "应用失败"
        case "partial": "已应用 \(plan.result?.count ?? 0) 项 · \(plan.result?.error ?? "部分未应用")"
        default: plan.operation == "recognize_folder" ? "已加入整理任务" : "已应用"
        }
    }

    private func inspect(_ plan: AssistantPlan, undo: Bool = false) {
        let title = undo ? "撤销助手的改动" : plan.operation == "recognize_folder" ? "识别任务的素材" :
            plan.status == "ready" ? "审核整理改动" : "整理方案包含的素材"
        var request = BrowserRequest(title: title, read: { offset in
            guard let service = model.service else { throw LibraryError(message: "素材服务未连接。") }
            return try await service.call("assistant-plan-items", ["plan": plan.id, "offset": offset, "undo": undo])
        }, undo: undo)
        if undo {
            request.apply = { await undoPlan(plan, excluded: $0) }
        } else if plan.status == "ready" && plan.operation != "recognize_folder" {
            request.apply = { await resolve(plan, approve: true, excluded: $0) }
        }
        browser = request
    }

    private func refresh(restore: Bool = false, before: Int? = nil, after: Int? = nil, anchor: Int? = nil,
                         requestedConversation: String? = nil, resetFeed: Bool = false) async {
        guard let service = model.service, !reading else { return }
        reading = true
        defer { reading = false }
        do {
            var parameters: [String: Any] = [:]
            if let before { parameters["before"] = before }
            if let after { parameters["after"] = after }
            if let anchor { parameters["anchor"] = anchor }
            if let requestedConversation { parameters["conversation"] = requestedConversation }
            let state: AssistantHistory = try await service.call("assistant-state", parameters)
            let switched = conversation != state.conversation.id
            let replacing = switched || resetFeed || anchor != nil
            conversations = state.conversations
            if switched {
                draftTask?.cancel()
                conversation = state.conversation.id
                input = state.conversation.draft ?? ""
            }
            if replacing {
                history = []
                focusedTurn = anchor
            }
            if replacing || before != nil || (after == nil && history.count <= 32) { older = state.older }
            if replacing || after != nil { newer = state.newer == true }
            let merged = Dictionary((history + state.turns).map { ($0.id, $0) }, uniquingKeysWith: { _, latest in latest })
            history = merged.values.sorted { $0.id < $1.id }
            if anchor != nil || resetFeed { scrollRequest = UUID() }
            remoteActive = state.running
            runningTask = state.active?.conversation == conversation ? state.active : nil
            if restore {
                let legacyProfile = state.settings["profile"] ?? ""
                endpoint = state.settings["manual_endpoint"] ?? (legacyProfile.isEmpty ? state.settings["endpoint"] : nil) ?? endpoint
                modelName = state.settings["manual_model"] ?? (legacyProfile.isEmpty ? state.settings["model"] : nil) ?? modelName
                selectedProfile = state.settings["chat_choice"] ?? (legacyProfile.isEmpty ? "default" : legacyProfile)
                selectedVision = state.settings["vision_choice"] ?? ""
                scope = state.settings["scope"] ?? scope
            }
            if switched, let savedScope = state.conversation.draftScope { scope = savedScope }
        } catch { note = error.localizedDescription }
    }

    private func readModelProfiles() async {
        guard let service = model.service else { return }
        do {
            let previousEndpoint = chatConnection?.endpoint
            modelProfiles = try await ModelConnection.read(service)
            if !selectedProfile.isEmpty && selectedProfile != "default" &&
                !modelProfiles.contains(where: { $0.id == selectedProfile && !$0.chatModel.isEmpty }) {
                selectedProfile = "default"
            }
            if !selectedVision.isEmpty &&
                !modelProfiles.contains(where: { $0.id == selectedVision && !$0.visionModel.isEmpty }) { selectedVision = "" }
            if previousEndpoint != chatConnection?.endpoint { secret = "" }
        } catch { note = error.localizedDescription }
    }

    private func scheduleDraft(_ draft: String, scopeMode: String) {
        let previous = draftTask
        previous?.cancel()
        let id = conversation
        draftTask = Task {
            try? await Task.sleep(for: .milliseconds(450))
            await previous?.value
            guard !Task.isCancelled else { return }
            await saveDraft(draft, in: id, scopeMode: scopeMode)
        }
    }

    private func openTemplates(_ text: String, scopeMode: String, local: Bool) {
        let instruction = text.trimmingCharacters(in: .whitespacesAndNewlines)
        let seed = instruction.isEmpty ? nil : AssistantTemplate(id: "", name: "", instruction: instruction, scope: scopeMode,
            localOnly: local || AssistantTemplate.isLocalCommand(instruction))
        templateRequest = TemplateRequest(seed: seed)
    }

    private func saveDraft(_ draft: String, in id: String, scopeMode: String) async {
        guard let service = model.service, !id.isEmpty else { return }
        do {
            let _: Acknowledgement = try await service.call("assistant-conversation", [
                "action": "draft", "conversation": id, "text": draft, "scope_mode": scopeMode])
        } catch { note = error.localizedDescription }
    }

    private func changeChat(_ action: String, id: String? = nil, title: String = "", anchor: Int? = nil,
                            resetFeed: Bool = false) async {
        guard let service = model.service, !busy, !reading, !conversation.isEmpty else { return }
        changingChat = true
        defer { changingChat = false }
        let previous = draftTask
        previous?.cancel()
        await previous?.value
        await saveDraft(input, in: conversation, scopeMode: effectiveScope)
        do {
            var parameters: [String: Any] = ["action": action, "text": title]
            if let id { parameters["conversation"] = id }
            let _: Acknowledgement = try await service.call("assistant-conversation", parameters)
            note = ""
            await refresh(anchor: anchor, requestedConversation: action == "select" ? id : nil, resetFeed: resetFeed)
            if action == "create" { focusComposer += 1 }
        } catch { note = error.localizedDescription }
    }

    private func send(local: Bool, retryText: String? = nil, captured: (context: [String: Any], mode: String)? = nil) {
        guard let service = model.service, !busy, !reading, !conversation.isEmpty else { return }
        let text = (retryText ?? input).trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return }
        if focusedTurn != nil {
            Task {
                await refresh(resetFeed: true)
                if focusedTurn == nil { send(local: local, retryText: retryText, captured: captured) }
            }
            return
        }
        guard captured != nil || scopeDetails.available else { note = scopeDetails.description; return }
        let local = local || AssistantTemplate.isLocalCommand(text)
        if !local && chatConnection == nil && (endpoint.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ||
                       modelName.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty) {
            settings = true
            note = "填写接口和支持工具调用的模型后即可发送。"
            return
        }
        let context = captured?.context ?? model.assistantContext(scope: scope)
        let identifier = UUID().uuidString
        let chatID = conversation
        let scopeMode = captured?.mode ?? effectiveScope
        var request: [String: Any] = ["text": text, "endpoint": endpoint, "model": modelName, "api_key": secret,
                                      "local_only": local, "context": context, "request_id": identifier, "conversation": chatID,
                                      "consume_draft": retryText == nil, "profile": selectedProfile,
                                      "vision_profile": selectedVision]
        if let connection = chatConnection { request["credential_endpoint"] = connection.endpoint }
        else if selectedProfile == "default" { request["credential_endpoint"] = "" }
        requestID = identifier
        active = true
        pendingInput = text
        let initialDraft: Task<Void, Never>?
        if retryText == nil {
            let previous = draftTask
            previous?.cancel()
            let save = Task {
                await previous?.value
                await saveDraft(text, in: chatID, scopeMode: scopeMode)
            }
            draftTask = save
            initialDraft = save
            suppressNextEmptyDraft = !input.isEmpty
            input = ""
        } else { initialDraft = nil }
        note = AssistantLocalEdit.matches(text) ? "正在生成整理方案…" :
            text == "/查重" ? "正在查重…" : local ? "正在查找本机索引…" : "正在处理…"
        Task {
            do {
                await initialDraft?.value
                let turn: AssistantTurn = try await service.call("assistant-run", request)
                note = turn.status == "failed" ? "任务失败 · 可在消息中重试" : "本轮调用 \(turn.calls) 次"
            } catch {
                if retryText == nil && input.isEmpty { input = text }
                note = error.localizedDescription
            }
            active = false
            pendingInput = nil
            runningTask = nil
            requestID = nil
            await refresh()
        }
    }

    private func stop() async {
        guard let service = model.service else { return }
        do {
            var values: [String: Any] = requestID.map { ["request_id": $0] } ?? [:]
            if let id = runningTask?.id { values["turn_id"] = id }
            let _: Acknowledgement = try await service.call("assistant-cancel", values)
            note = "正在停止…"
        } catch { note = error.localizedDescription }
    }

    private func readProgress() async {
        guard let service = model.service,
              let result: AssistantActivity = try? await service.call("assistant-progress"),
              active || remoteActive else { return }
        if result.id != nil {
            runningTask = result.conversation == conversation ? result : nil
        } else if !active {
            await refresh()
        }
    }

    private func resolve(_ plan: AssistantPlan, approve: Bool, excluded: [Int] = []) async {
        guard let service = model.service, !busy else { return }
        reviewBusy = true
        defer { reviewBusy = false }
        do {
            let resolved: AssistantPlan = try await service.call("assistant-review", [
                "plan": plan.id, "approve": approve, "excluded": excluded])
            if resolved.status == "applied" || resolved.status == "partial" { await model.refresh(force: true) }
        } catch { note = error.localizedDescription }
        await refresh()
    }

    private func undoPlan(_ plan: AssistantPlan, excluded: [Int]) async {
        struct UndoResult: Decodable {
            let restored, remaining, conflicts: Int
            let errors: [String]
        }
        guard let service = model.service, !busy else { return }
        reviewBusy = true
        note = "正在撤销选中的改动…"
        defer { reviewBusy = false }
        do {
            let result: UndoResult = try await service.call("assistant-undo", ["plan": plan.id, "excluded": excluded])
            if let turn = history.firstIndex(where: { $0.plans.contains { $0.id == plan.id } }),
               let entry = history[turn].plans.firstIndex(where: { $0.id == plan.id }) {
                let total = (plan.undoRemaining ?? 0) + (plan.undone ?? 0)
                history[turn].plans[entry].undoRemaining = result.remaining
                history[turn].plans[entry].undone = max(0, total - result.remaining)
            }
            note = "已撤销 \(result.restored.formatted()) 项"
            if result.conflicts > 0 { note += " · 跳过 \(result.conflicts.formatted()) 项已变更或不可访问的素材" }
            if let error = result.errors.first { note += " · \(error)" }
            if result.restored > 0 { await model.refresh(force: true) }
        } catch { note = error.localizedDescription }
        await refresh()
    }
}

private struct AssistantLocalEditPanel: View {
    @Environment(\.dismiss) private var dismiss
    let operation: AssistantLocalEdit
    let scope: String
    let submit: (String) -> Void
    @State private var tags = ""
    @State private var stars: Int?

    private var argument: String? {
        if operation == .rating { return stars.map(String.init) }
        let value = tags.trimmingCharacters(in: .whitespacesAndNewlines)
        return value.isEmpty || value.count > 680 ? nil : value
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(operation.title).font(.headline)
            Text(scope).font(.callout).foregroundStyle(.secondary)
            if operation == .rating {
                Picker("评分", selection: $stars) {
                    Text("请选择评分").tag(nil as Int?)
                    Text("清除评分").tag(Optional(0))
                    ForEach(1...5, id: \.self) { score in Text("\(score) 星").tag(Optional(score)) }
                }
            } else {
                TextField("标签，用逗号分隔", text: $tags)
            }
            HStack {
                Spacer()
                Button("取消") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("生成方案") {
                    guard let argument else { return }
                    dismiss()
                    submit(argument)
                }
                .keyboardShortcut(.defaultAction)
                .disabled(argument == nil)
            }
        }
        .padding(18).frame(width: 400)
    }
}

private struct AssistantComposer: NSViewRepresentable {
    @Environment(\.isEnabled) private var isEnabled
    @Binding var text: String
    var focusRequest: Int
    var submit: () -> Void

    final class Input: NSTextView {
        var submit: (() -> Void)?

        override func keyDown(with event: NSEvent) {
            // 输入法确认候选词和 Shift 换行交给系统处理。
            if (event.keyCode == 36 || event.keyCode == 76), !event.modifierFlags.contains(.shift), !hasMarkedText() {
                if !event.isARepeat { submit?() }
                return
            }
            super.keyDown(with: event)
        }
    }

    final class Coordinator: NSObject, NSTextViewDelegate {
        var parent: AssistantComposer
        var lastFocus: Int

        init(_ parent: AssistantComposer) {
            self.parent = parent
            lastFocus = parent.focusRequest
        }

        func textDidChange(_ notification: Notification) {
            if let view = notification.object as? NSTextView { parent.text = view.string }
        }

        func textView(_ textView: NSTextView, shouldChangeTextIn range: NSRange, replacementString: String?) -> Bool {
            textView.string.utf16.count - range.length + (replacementString?.utf16.count ?? 0) <= 4000
        }
    }

    func makeCoordinator() -> Coordinator { Coordinator(self) }

    func makeNSView(context: Context) -> NSScrollView {
        let scroll = NSScrollView()
        scroll.hasVerticalScroller = true
        scroll.autohidesScrollers = true
        let input = Input(frame: scroll.bounds)
        input.delegate = context.coordinator
        input.autoresizingMask = [.width]
        input.isVerticallyResizable = true
        input.isHorizontallyResizable = false
        input.textContainer?.widthTracksTextView = true
        input.textContainerInset = NSSize(width: 4, height: 5)
        input.isRichText = false
        input.font = .systemFont(ofSize: NSFont.systemFontSize)
        input.setAccessibilityLabel("发送给 AI 助手")
        scroll.documentView = input
        return scroll
    }

    func updateNSView(_ scroll: NSScrollView, context: Context) {
        context.coordinator.parent = self
        guard let input = scroll.documentView as? Input else { return }
        input.isEditable = isEnabled
        input.submit = submit
        if input.string != text && !input.hasMarkedText() { input.string = text }
        if context.coordinator.lastFocus != focusRequest {
            context.coordinator.lastFocus = focusRequest
            input.window?.makeFirstResponder(input)
            input.setSelectedRange(NSRange(location: input.string.utf16.count, length: 0))
        }
    }
}

struct AssistantBrowser: View {
    @Environment(\.dismiss) private var dismiss
    let title: String
    let read: (Int) async throws -> AssistantResultPage
    let apply: (([Int]) async -> Void)?
    let clipModel: LibraryModel?
    let undo: Bool
    let locate: (AssistantAsset) async -> Void
    @State private var page: AssistantResultPage?
    @State private var error: String?
    @State private var loading = false
    @State private var excluded: Set<Int> = []
    @State private var clip: Clip?

    private struct Clip: Identifiable {
        let id: Int
        let asset: Asset
        let start: Int
        let caption: String
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(title).font(.headline)
            if undo { Text("恢复勾选项原来的值。已变更或不可访问的素材会跳过。").font(.caption) }
            if let error { Text(error).foregroundStyle(.red) }
            if let page {
                List(page.sample, id: \.listIdentity) { asset in
                    HStack {
                        VStack(alignment: .leading, spacing: 2) {
                            if apply != nil {
                                Toggle(asset.name, isOn: Binding(get: { !excluded.contains(asset.id) }, set: {
                                    if $0 { excluded.remove(asset.id) } else { excluded.insert(asset.id) }
                                })).toggleStyle(.checkbox)
                            } else { Text(asset.name).lineLimit(1) }
                            Text(asset.path).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                            if let time = asset.startMS, let caption = asset.caption {
                                Text("\(Duration.milliseconds(time).formatted(.time(pattern: .minuteSecond)))  \(caption)")
                                    .font(.caption).textSelection(.enabled)
                            }
                            if let change = asset.change {
                                Text("\(undo ? "助手写入" : "当前")  \(change.before)").font(.caption)
                                Text("\(undo ? "撤销后" : "应用后")  \(change.after)").font(.caption)
                            }
                            if let note = asset.reviewNote { Text(note).font(.caption).foregroundStyle(.secondary) }
                        }
                        Spacer()
                        if clipModel != nil {
                            Button("播放片段") { Task { await playClip(asset) } }
                        } else {
                            Button("定位") {
                                if apply == nil { dismiss() }
                                Task { await locate(asset) }
                            }
                        }
                    }
                }.frame(minHeight: 225)
                HStack {
                    Button("上一页") { Task { await load(max(0, page.offset - 10)) } }.disabled(loading || page.offset == 0)
                    Button("下一页") { Task { await load(page.offset + 10) } }.disabled(loading || page.offset + 10 >= page.total)
                    Text("\(page.offset + page.sample.count) / \(page.total)").font(.caption)
                    Spacer()
                    Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction)
                    if let apply {
                        Button("\(undo ? "撤销" : "应用")勾选项（\((page.total - excluded.count).formatted())）") {
                            let choices = Array(excluded)
                            dismiss()
                            Task { await apply(choices) }
                        }.buttonStyle(.borderedProminent)
                            .disabled(loading || page.total <= excluded.count)
                    }
                }
            } else if loading { ProgressView().controlSize(.small) }
        }.padding(16).frame(minWidth: apply == nil && clipModel == nil ? 420 : 560)
            .task { await load(0) }
            .sheet(item: $clip) { item in
                if let clipModel {
                    VStack(alignment: .leading, spacing: 10) {
                        Text(item.asset.name).font(.headline)
                        Text(item.caption).textSelection(.enabled).font(.caption)
                        PreviewContent(asset: item.asset, model: clipModel, startAt: item.start)
                        Button("关闭") { clip = nil }.keyboardShortcut(.cancelAction)
                    }.padding(18).frame(minWidth: 500, idealWidth: 690)
                }
            }
    }

    private func playClip(_ entry: AssistantAsset) async {
        guard let service = clipModel?.service, let start = entry.startMS, let clipID = entry.clipID else { return }
        do {
            var identity: [String: Any] = ["id": entry.id, "path": entry.path]
            if let revision = entry.previewIdentity { identity["preview_identity"] = revision }
            let asset: Asset = try await service.call("assistant-clip-asset", identity)
            clip = Clip(id: clipID, asset: asset, start: start, caption: entry.caption ?? "")
        } catch { self.error = error.localizedDescription }
    }

    private func load(_ offset: Int) async {
        guard !loading else { return }
        loading = true
        defer { loading = false }
        do { page = try await read(offset); error = nil }
        catch { self.error = error.localizedDescription }
    }
}
