import SwiftUI

struct FilterSheet: View {
    @ObservedObject var model: LibraryModel
    @Environment(\.dismiss) private var dismiss
    @State private var filters = Filters()

    static let colors = [
        ("red", "红"), ("orange", "橙"), ("yellow", "黄"), ("green", "绿"),
        ("cyan", "青"), ("blue", "蓝"), ("purple", "紫"), ("pink", "粉"),
        ("brown", "棕"), ("black", "黑"), ("gray", "灰"), ("white", "白"),
    ]

    var body: some View {
        VStack(alignment: .leading) {
            Form {
                Section("颜色") {
                    LazyVGrid(columns: [GridItem(.adaptive(minimum: 75))], alignment: .leading) {
                        ForEach(Self.colors, id: \.0) { value in
                            Toggle(value.1, isOn: Binding(get: { filters.colors.contains(value.0) }, set: {
                                if $0 { filters.colors.insert(value.0) }
                                else { filters.colors.remove(value.0) }
                            })).toggleStyle(.checkbox)
                        }
                    }
                }
                Section("格式与评分") {
                    TextField("扩展名，以逗号分隔", text: $filters.extensions)
                    Picker("评分", selection: $filters.rating) {
                        Text("全部").tag("")
                        Text("未评分").tag("0")
                        ForEach(1...5, id: \.self) { score in
                            Text("\(score) 星及以上").tag("\(score)+")
                        }
                    }
                }
                Section("大小与日期") {
                    HStack {
                        TextField("最小 MB", text: $filters.minSize)
                        TextField("最大 MB", text: $filters.maxSize)
                    }
                    HStack {
                        TextField("起始日期 YYYY-MM-DD", text: $filters.from)
                        TextField("结束日期 YYYY-MM-DD", text: $filters.through)
                    }
                }
                Section("尺寸与形状") {
                    Picker("形状", selection: $filters.shape) {
                        Text("全部").tag("")
                        Text("横向").tag("landscape")
                        Text("竖向").tag("portrait")
                        Text("正方形").tag("square")
                    }
                    HStack {
                        TextField("最小宽度", text: $filters.minWidth)
                        TextField("最大宽度", text: $filters.maxWidth)
                    }
                    HStack {
                        TextField("最小高度", text: $filters.minHeight)
                        TextField("最大高度", text: $filters.maxHeight)
                    }
                }
            }.formStyle(.grouped)
            HStack {
                Button("清空") { filters = Filters() }
                Spacer()
                if filters.invalidDates { Text("请检查日期和先后顺序。").foregroundStyle(.red) }
                Button("取消") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("应用筛选") {
                    var route = model.route
                    route.filters = filters
                    model.changeQuery(route)
                    dismiss()
                }.keyboardShortcut(.defaultAction).disabled(filters.invalidDates)
            }.padding([.horizontal, .bottom], 18)
        }
        .frame(width: 550, height: 570)
        .onAppear { filters = model.route.filters }
    }
}

struct PreferencesView: View {
    @ObservedObject var model: LibraryModel
    @State private var draft = Preferences()
    @State private var error: String?
    @State private var saving = false
    @State private var managingModels = false

    var body: some View {
        VStack {
            TabView {
                Form {
                    Picker("外观", selection: $draft.theme) {
                        Text("跟随系统").tag("system")
                        Text("浅色").tag("light")
                        Text("深色").tag("dark")
                    }
                    Toggle("启动时恢复素材库标签页和浏览位置", isOn: $draft.restoreWorkspace)
                }.formStyle(.grouped).tabItem { Label("常用", systemImage: "gearshape") }
                Form {
                    Slider(value: $draft.thumbnailSize, in: 100...275) { Text("缩略图大小") }
                    Toggle("使用列表浏览", isOn: $draft.showList)
                    Toggle("显示格式", isOn: $draft.showType)
                    Toggle("显示标签", isOn: $draft.showTags)
                    Picker("子文件夹排序", selection: $draft.folderSort) {
                        Text("名称升序").tag("name")
                        Text("名称降序").tag("descending")
                        Text("素材数量").tag("count")
                        Text("素材数量从少到多").tag("countAscending")
                    }
                }.formStyle(.grouped).tabItem { Label("浏览", systemImage: "square.grid.2x2") }
                Form {
                    Toggle("在后台准备整库缩略图", isOn: $draft.backgroundThumbnails)
                }.formStyle(.grouped).tabItem { Label("媒体与缓存", systemImage: "photo.on.rectangle") }
                Form {
                    ForEach(model.catalog?.roots ?? []) { library in
                        LabeledContent(library.name, value: library.available == false ? "离线" : library.sharedTags == 1 ? "共享" : "已连接")
                    }
                    Button("同步共享标签") { Task { await model.perform("sync-tags", ["force": true]) } }
                }.formStyle(.grouped).tabItem { Label("素材库", systemImage: "externaldrive") }
                Form {
                    Button("管理模型连接") { managingModels = true }.disabled(model.service == nil)
                    TextField("接口地址", text: $draft.endpoint)
                    TextField("视觉模型", text: $draft.model)
                    TextField("默认调用上限", value: $draft.budget, format: .number)
                    Toggle("复用团队共享的 AI 建议", isOn: $draft.team)
                }.formStyle(.grouped).tabItem { Label("AI 整理", systemImage: "sparkles") }
                Form {
                    LabeledContent("打开素材库", value: "⌘O")
                    LabeledContent("后退和前进", value: "⌘[ / ⌘]")
                    LabeledContent("切换素材库标签页", value: "⌃Tab")
                    LabeledContent("关闭素材库标签页", value: "⇧⌘W")
                    LabeledContent("移入素材回收站", value: "⌘⌫")
                }.formStyle(.grouped).tabItem { Label("快捷键", systemImage: "keyboard") }
            }
            HStack {
                if let error { Text(error).foregroundStyle(.red).lineLimit(2) }
                Spacer()
                Button("保存设置") {
                    saving = true
                    Task {
                        defer { saving = false }
                        do { try await model.applyPreferences(draft); error = nil }
                        catch { self.error = error.localizedDescription }
                    }
                }
                .buttonStyle(.borderedProminent)
                .disabled(saving || model.service == nil)
            }
        }
        .padding(16)
        .frame(width: 600, height: 390)
        .onAppear { draft = model.preferences }
        .sheet(isPresented: $managingModels) {
            if let service = model.service { ModelConnectionsView(service: service) }
        }
    }
}
