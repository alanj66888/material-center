import SwiftUI

enum AssistantLocalEdit: String, CaseIterable, Identifiable {
    case appendTags = "/加标签", removeTags = "/移除标签", rating = "/评分"
    case favorite = "/收藏", unfavorite = "/取消收藏"

    var id: Self { self }
    var title: String {
        switch self {
        case .appendTags: return "追加标签"
        case .removeTags: return "移除标签"
        case .rating: return "统一评分"
        case .favorite: return "添加到个人收藏"
        case .unfavorite: return "从个人收藏移除"
        }
    }
    var requiresInput: Bool { self != .favorite && self != .unfavorite }

    static func matches(_ text: String) -> Bool {
        guard let command = text.split(maxSplits: 1, whereSeparator: \.isWhitespace).first else { return false }
        return Self(rawValue: String(command)) != nil
    }
}

enum AssistantScope: String, CaseIterable, Identifiable {
    case view, selection, library, all
    var id: String { rawValue }
    var label: String {
        switch self {
        case .view: "当前视图"
        case .selection: "所选素材"
        case .library: "当前素材库"
        case .all: "全部素材库"
        }
    }
}

struct AssistantTemplate: Decodable, Identifiable {
    let id: String
    let name: String
    let instruction: String
    let scope: String
    let localOnly: Bool

    enum CodingKeys: String, CodingKey {
        case id, name, instruction, scope
        case localOnly = "local_only"
    }

    var input: String {
        localOnly && !Self.isLocalCommand(instruction) ? "/查找 " + instruction : instruction
    }

    static func isLocalCommand(_ text: String) -> Bool {
        AssistantLocalEdit.matches(text) || text == "/查重" || text == "/台词" ||
            text.hasPrefix("/查找 ") || text.hasPrefix("/台词 ")
    }
}

struct AssistantTemplatesView: View {
    @Environment(\.dismiss) private var dismiss
    let service: LibraryService
    let seed: AssistantTemplate?
    let currentScope: String
    let hasDraft: Bool
    let apply: (AssistantTemplate) -> Void
    @State private var templates: [AssistantTemplate] = []
    @State private var selected = ""
    @State private var name = ""
    @State private var instruction = ""
    @State private var scope = "view"
    @State private var localOnly = false
    @State private var busy = false
    @State private var status = ""

    private var form: AssistantTemplate {
        AssistantTemplate(id: selected, name: name.trimmingCharacters(in: .whitespacesAndNewlines),
                          instruction: instruction.trimmingCharacters(in: .whitespacesAndNewlines),
                          scope: scope, localOnly: localOnly)
    }

    private var canFill: Bool { !busy && !form.instruction.isEmpty && form.input.count <= 4000 }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("任务模板").font(.headline).padding([.top, .horizontal], 16)
            Form {
                Picker("已保存模板", selection: $selected) {
                    Text("新模板").tag("")
                    ForEach(templates) { Text($0.name).tag($0.id) }
                }
                TextField("模板名称", text: $name)
                LabeledContent("任务指令") {
                    TextEditor(text: $instruction).frame(minHeight: 115, idealHeight: 150)
                        .accessibilityLabel("任务指令")
                }
                Picker("素材范围", selection: $scope) {
                    ForEach(AssistantScope.allCases) { Text($0.label).tag($0.rawValue) }
                }
                Toggle("本机任务", isOn: $localOnly).help("在本机查找素材，也可使用 /查重")
                HStack {
                    Button("新建模板") { setEditor(nil) }
                    Button("保存模板") { Task { await save() } }
                        .disabled(!canFill || form.name.isEmpty || form.name.count > 80)
                    Button("删除模板", role: .destructive) { Task { await delete() } }
                        .disabled(selected.isEmpty)
                }
            }.formStyle(.grouped).disabled(busy)
            if !status.isEmpty { Text(status).font(.caption).padding(.horizontal, 16) }
            HStack {
                Spacer()
                Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction).disabled(busy)
                Button(hasDraft ? "替换输入框内容" : "填入输入框") {
                    apply(form)
                    dismiss()
                }.buttonStyle(.borderedProminent).disabled(!canFill)
            }.padding([.horizontal, .bottom], 16)
        }.frame(width: 545, height: 450)
            .task {
                await perform {
                    try await load(preferred: seed == nil ? nil : "")
                    if let seed { setEditor(seed) }
                }
            }
            .onChange(of: selected) { _, identifier in
                setEditor(templates.first { $0.id == identifier })
            }
            .interactiveDismissDisabled(busy)
    }

    private func setEditor(_ item: AssistantTemplate?) {
        selected = item?.id ?? ""
        name = item?.name ?? ""
        instruction = item?.instruction ?? ""
        scope = item?.scope ?? currentScope
        localOnly = item?.localOnly ?? false
    }

    private func load(preferred: String? = nil) async throws {
        struct Response: Decodable { let templates: [AssistantTemplate] }
        let response: Response = try await service.call("assistant-templates")
        templates = response.templates
        setEditor(preferred == nil ? templates.first : templates.first { $0.id == preferred })
    }

    private func perform(_ operation: () async throws -> Void) async {
        guard !busy else { return }
        busy = true
        status = ""
        defer { busy = false }
        do { try await operation() }
        catch { status = error.localizedDescription }
    }

    private func save() async {
        let item = form
        await perform {
            var parameters: [String: Any] = ["name": item.name, "instruction": item.instruction,
                                             "scope": item.scope, "local_only": item.localOnly]
            if !item.id.isEmpty { parameters["template"] = item.id }
            let saved: AssistantTemplate = try await service.call("assistant-template-save", parameters)
            try await load(preferred: saved.id)
            status = "模板已保存"
        }
    }

    private func delete() async {
        let identifier = selected
        guard !identifier.isEmpty else { return }
        await perform {
            let _: Acknowledgement = try await service.call("assistant-template-delete", ["template": identifier])
            try await load()
            status = "模板已删除"
        }
    }
}
