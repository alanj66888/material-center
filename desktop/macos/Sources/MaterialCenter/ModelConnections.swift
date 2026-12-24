import SwiftUI

struct ModelConnection: Decodable, Identifiable {
    let id, name, endpoint, chatModel, visionModel: String
    let defaultChat, defaultVision, hasKey: Bool
    let replyMode: String?
    enum CodingKeys: String, CodingKey {
        case id, name, endpoint
        case chatModel = "chat_model", visionModel = "vision_model"
        case defaultChat = "default_chat", defaultVision = "default_vision", hasKey = "has_key"
        case replyMode = "reply_mode"
    }

    static func modeLabel(_ mode: String?) -> String {
        switch mode {
        case "stream": "流式"
        case "buffered": "整段"
        default: "自动"
        }
    }

    var chatLabel: String { "\(name) · \(chatModel) · \(Self.modeLabel(replyMode))" }

    static func read(_ service: LibraryService) async throws -> [Self] {
        struct Profiles: Decodable { let profiles: [ModelConnection] }
        let result: Profiles = try await service.call("ai-model-list")
        return result.profiles
    }
}

struct ModelConnectionsView: View {
    @Environment(\.dismiss) private var dismiss
    let service: LibraryService
    @State private var profiles: [ModelConnection] = []
    @State private var selected: String?
    @State private var name = ""
    @State private var endpoint = ""
    @State private var key = ""
    @State private var chat = ""
    @State private var replyMode = "auto"
    @State private var vision = ""
    @State private var defaultChat = false
    @State private var defaultVision = false
    @State private var clearKey = false
    @State private var busy = false
    @State private var remove = false
    @State private var note = ""
    @State private var found: [String] = []
    @State private var discovered = ""
    @State private var modelFilter = ""
    private var current: ModelConnection? { profiles.first { $0.id == selected } }
    private var filtered: [String] { found.filter { modelFilter.isEmpty || $0.localizedCaseInsensitiveContains(modelFilter) } }

    var body: some View {
        HSplitView {
            VStack(alignment: .leading, spacing: 10) {
                Button("新建连接", systemImage: "plus") { edit(nil) }.disabled(busy)
                List(selection: $selected) {
                    ForEach(profiles) { item in
                        VStack(alignment: .leading) {
                            Text(item.name)
                            if item.defaultChat || item.defaultVision {
                                Text(item.defaultChat && item.defaultVision ? "助手和识别默认" :
                                       item.defaultChat ? "助手默认" : "识别默认")
                                    .font(.caption).foregroundStyle(.secondary)
                            }
                        }.tag(item.id)
                    }
                }.disabled(busy)
            }.padding(12).frame(minWidth: 160, idealWidth: 188)
            VStack(alignment: .leading) {
                Form {
                    Section("连接") {
                        TextField("连接名称", text: $name)
                        TextField("兼容 API 地址", text: $endpoint, prompt: Text("https://…/v1"))
                        SecureField("API 密钥", text: $key, prompt: current?.hasKey == true ? Text("已保存，可填写新密钥") : nil)
                        if current?.hasKey == true { Toggle("移除已保存密钥", isOn: $clearKey) }
                        Button("测试并获取模型") { Task { await test() } }
                            .disabled(endpoint.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                        if !found.isEmpty {
                            TextField("按模型 ID 搜索", text: $modelFilter)
                            Picker("接口返回的模型", selection: $discovered) {
                                if filtered.isEmpty { Text("没有匹配的模型").tag("") }
                                ForEach(filtered, id: \.self) { Text($0).tag($0) }
                            }
                            HStack {
                                Button("用于助手") { chat = discovered }
                                Button("用于素材识别") { vision = discovered }
                            }.disabled(discovered.isEmpty)
                        }
                    }
                    Section("用途") {
                        TextField("助手模型 ID", text: $chat, prompt: Text("支持工具调用的模型"))
                        Picker("助手回复方式", selection: $replyMode) {
                            ForEach(["auto", "stream", "buffered"], id: \.self) { mode in
                                Text(ModelConnection.modeLabel(mode)).tag(mode)
                            }
                        }.disabled(chat.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                        Toggle("设为 AI 助手默认", isOn: $defaultChat)
                        Button("测试工具调用") { Task { await probe("chat", model: chat, capability: "工具调用") } }
                            .disabled(endpoint.isEmpty || chat.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                        TextField("素材识别模型 ID", text: $vision, prompt: Text("支持图片输入的模型"))
                        Toggle("设为素材识别默认", isOn: $defaultVision)
                        Button("测试图片识别") { Task { await probe("vision", model: vision, capability: "图片识别") } }
                            .disabled(endpoint.isEmpty || vision.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                        Text("能力测试每次发送一个内置示例，可能产生 API 用量。").foregroundStyle(.secondary)
                    }
                }.formStyle(.grouped).disabled(busy)
                if !note.isEmpty { Text(note).font(.caption).textSelection(.enabled).padding(.horizontal, 14) }
                HStack {
                    Button("删除连接", role: .destructive) { remove = true }.disabled(current == nil || busy)
                    Spacer()
                    Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction)
                    Button("保存连接") { Task { await save() } }
                        .buttonStyle(.borderedProminent)
                        .disabled(busy || name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ||
                                  endpoint.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                }.padding(14)
            }.frame(minWidth: 440)
        }.frame(width: 725, height: 510)
        .task { await refresh() }
        .onChange(of: selected) { _, id in edit(profiles.first { $0.id == id }) }
        .onChange(of: endpoint) { _, _ in found = [] }
        .onChange(of: modelFilter) { _, _ in
            if !filtered.contains(discovered) { discovered = filtered.first ?? "" }
        }
        .onDisappear { key = "" }
        .confirmationDialog("删除模型连接", isPresented: $remove, titleVisibility: .visible) {
            Button("删除", role: .destructive) { Task { await delete() } }
        } message: {
            Text(current?.name ?? "")
        }
    }

    private func refresh(preferred: String? = nil) async {
        do {
            profiles = try await ModelConnection.read(service)
            edit(profiles.first { $0.id == preferred } ?? profiles.first)
        } catch { note = error.localizedDescription }
    }

    private func edit(_ item: ModelConnection?) {
        selected = item?.id
        name = item?.name ?? ""
        endpoint = item?.endpoint ?? ""
        chat = item?.chatModel ?? ""
        replyMode = item?.replyMode ?? "auto"
        vision = item?.visionModel ?? ""
        defaultChat = item?.defaultChat ?? false
        defaultVision = item?.defaultVision ?? false
        clearKey = false
        key = ""
        found = []
        modelFilter = ""
    }

    private func perform(_ operation: () async throws -> String) async {
        guard !busy else { return }
        busy = true
        note = "正在处理…"
        defer { busy = false }
        do { note = try await operation() }
        catch { note = error.localizedDescription }
    }

    private func test() async {
        struct ModelList: Decodable { let models: [String] }
        await perform {
            var parameters: [String: Any] = ["endpoint": endpoint, "api_key": key.trimmingCharacters(in: .whitespacesAndNewlines),
                                              "clear_key": clearKey]
            if let selected { parameters["profile"] = selected }
            let result: ModelList = try await service.call("ai-model-test", parameters)
            found = result.models
            modelFilter = ""
            discovered = found.first ?? ""
            return "接口连通 · 获取到 \(found.count) 个模型"
        }
    }

    private func probe(_ role: String, model: String, capability: String) async {
        struct Probe: Decodable {
            let elapsedMS: Int
            let replyMode: String?
            enum CodingKeys: String, CodingKey { case elapsedMS = "elapsed_ms", replyMode = "reply_mode" }
        }
        await perform {
            let modelID = model.trimmingCharacters(in: .whitespacesAndNewlines)
            var parameters: [String: Any] = [
                "role": role, "model": modelID, "endpoint": endpoint, "clear_key": clearKey,
                "api_key": key.trimmingCharacters(in: .whitespacesAndNewlines)
            ]
            if role == "chat" { parameters["reply_mode"] = replyMode }
            if let selected { parameters["profile"] = selected }
            let result: Probe = try await service.call("ai-model-probe", parameters)
            let mode = result.replyMode.map { " · \(ModelConnection.modeLabel($0))回复" } ?? ""
            return "\(modelID) · \(capability)通过\(mode) · \(result.elapsedMS) ms"
        }
    }

    private func save() async {
        await perform {
            var parameters: [String: Any] = ["name": name, "endpoint": endpoint, "chat_model": chat.trimmingCharacters(in: .whitespacesAndNewlines),
                "vision_model": vision.trimmingCharacters(in: .whitespacesAndNewlines), "default_chat": defaultChat,
                "default_vision": defaultVision, "reply_mode": replyMode, "clear_key": clearKey,
                "api_key": key.trimmingCharacters(in: .whitespacesAndNewlines)]
            if let selected { parameters["profile"] = selected }
            let result: ModelConnection = try await service.call("ai-model-save", parameters)
            await refresh(preferred: result.id)
            return "连接已保存"
        }
    }

    private func delete() async {
        guard let selected else { return }
        await perform {
            let _: Acknowledgement = try await service.call("ai-model-delete", ["profile": selected])
            await refresh()
            return "连接已删除"
        }
    }
}
