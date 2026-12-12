import SwiftUI

struct PermissionEditor {
    let user: Bool
    let index: Int?
    var entry: Entry
}

struct PermissionsView: View {
    @EnvironmentObject var model: DesktopModel
    @EnvironmentObject var navigation: SettingsNavigation
    @EnvironmentObject var panels: WorkspacePanels
    var close: () -> Void
    @State private var platform: String
    @State private var reloadCount = 0
    @State private var policy = Policy()
    @State private var saved = Policy()
    @State private var busy = false
    @State private var loaded = false
    @State private var feedback = ""
    @State private var failure = false
    @State private var pending = ""
    @State private var confirmLeave = false

    init(isCyberSAM: Bool = false, close: @escaping () -> Void) {
        self.close = close
        _platform = State(initialValue: isCyberSAM ? "feishu" : "dingtalk")
    }

    var stream: Bool { platform == "dingtalk" && model.health?.dingtalk_stream == true }
    var dirty: Bool { loaded && policy != saved }
    var platformName: String { platform == "dingtalk" ? "钉钉" : "飞书" }

    var body: some View {
        HStack(spacing: 0) {
            VStack(spacing: 0) {
                ScrollView {
                    VStack(alignment: .leading, spacing: 28) {
                        VStack(alignment: .leading, spacing: 12) {
                            Text("聊天权限").font(.system(size: 28, weight: .medium))
                            Text("管理\(platformName)中谁可以与 SAM 对话。").font(.system(size: 13)).foregroundStyle(.secondary)
                        }.padding(.top, 36)
                        HStack(spacing: 8) {
                            platformButton("钉钉", id: "dingtalk", symbol: "bubble.left.and.bubble.right")
                            platformButton("飞书", id: "feishu", symbol: "paperplane")
                        }.frame(maxWidth: 280).disabled(busy)
                        if !model.connected {
                            Text("连接本地服务后，可管理聊天权限。").foregroundStyle(.secondary)
                            Button("前往连接设置") { navigation.select(.connection) }
                        } else if busy && !loaded {
                            ProgressView("正在读取权限…").frame(maxWidth: .infinity).padding(40)
                        } else if !loaded {
                            VStack(alignment: .leading, spacing: 12) {
                                Text("权限加载失败").font(.headline)
                                Text(feedback).foregroundStyle(.secondary)
                                Button("重新读取") { Task { await load() } }
                            }.padding(24).frame(maxWidth: .infinity, alignment: .leading)
                                .workspaceGlass(in: RoundedRectangle(cornerRadius: 14))
                        } else {
                            permissionSection(user: false)
                            permissionSection(user: true)
                            HStack(alignment: .top, spacing: 10) {
                                Image(systemName: "info.circle")
                                Text("保存后，新消息立即按新规则判断。群内 @ 条件和身份校验仍然生效，正在执行的任务不会被中断。")
                            }.font(.system(size: 12)).lineSpacing(4).foregroundStyle(.secondary).padding(.bottom, 24)
                        }
                    }.frame(maxWidth: 760).padding(.horizontal, 44).frame(maxWidth: .infinity)
                }
                HStack(spacing: 12) {
                    StatusBadge(indicator: busy ? .busy : failure ? .error : !feedback.isEmpty ? .satisfied : dirty ? .listening : .idle, diameter: 34, animated: busy)
                    VStack(alignment: .leading, spacing: 4) {
                        Text(dirty ? "有未保存的修改" : "\(platformName)权限").font(.system(size: 12, weight: .medium))
                        if !feedback.isEmpty && loaded { Text(feedback).font(.caption).foregroundStyle(failure ? Color.orange : .secondary).lineLimit(2) }
                    }
                    Spacer()
                    Button("重新读取") { navigate("reload") }.buttonStyle(.plain).foregroundStyle(.secondary)
                    Button(busy ? "正在保存…" : "保存更改") { Task { _ = await save() } }
                        .buttonStyle(GlassButtonStyle(prominent: true))
                        .font(.system(size: 12, weight: .medium))
                        .disabled(!loaded || !dirty)
                }.disabled(busy || !model.connected).frame(maxWidth: 760).padding(.horizontal, 44).padding(.vertical, 18).frame(maxWidth: .infinity)
                    .workspaceGlass(in: Rectangle(), material: .regular, bordered: false)
                    .overlay(alignment: .top) { Divider() }
            }.frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .task(id: model.connected ? "\(platform)/\(reloadCount)" : nil) {
            guard model.connected else {
                loaded = false
                busy = false
                return
            }
            await load()
        }
        .onChange(of: busy) { navigation.permissionBusy = $0 }
        .onDisappear { navigation.permissionBusy = false }
        .onChange(of: navigation.requested) { destination in
            if destination != nil { navigate("close") }
        }
        .onChange(of: policy) { value in if value != saved { feedback = "" } }
        .alert("保存权限修改？", isPresented: $confirmLeave) {
            Button("保存并继续") { Task { if await save() { proceed(pending) } else { navigation.cancelNavigation() } } }
            Button("放弃修改", role: .destructive) { proceed(pending) }
            Button("继续编辑", role: .cancel) { navigation.cancelNavigation() }
        } message: { Text("当前平台的修改尚未保存。") }
    }

    private func edit(_ item: PermissionEditor) {
        panels.present { dismiss in
            PermissionEntryEditor(draft: item, stream: stream, platform: platform, close: dismiss) { entry in
                if item.user {
                    var updated = entry
                    if let index = item.index {
                        if policy.users[index].id != entry.id || policy.users[index].corp_id != entry.corp_id {
                            updated.task_owner = nil
                        }
                        policy.users[index] = updated
                    } else { policy.users.append(entry) }
                } else {
                    if let index = item.index { policy.groups[index] = entry } else { policy.groups.append(entry) }
                }
                feedback = ""
                dismiss()
            }
        }
    }

    func platformButton(_ title: String, id: String, symbol: String) -> some View {
        Button { navigate(id) } label: {
            HStack(spacing: 10) { Image(systemName: symbol).frame(width: 18); Text(title); Spacer() }
                .font(.system(size: 13)).padding(.horizontal, 12).padding(.vertical, 11)
                .workspaceGlass(in: RoundedRectangle(cornerRadius: 9), highlighted: platform == id)
                .contentShape(Rectangle())
        }.buttonStyle(.plain).accessibilityAddTraits(platform == id ? .isSelected : []).padding(.bottom, 4)
    }
    func permissionSection(user: Bool) -> some View {
        let mode = user ? $policy.direct_mode : $policy.group_mode
        let entries = user ? policy.users : policy.groups
        return VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text(user ? "单聊" : "群聊").font(.system(size: 14, weight: .semibold))
                Spacer()
                Text(mode.wrappedValue == "deny" ? "已关闭" : mode.wrappedValue == "all" ? "全部允许" : "仅允许名单内的\(user ? "用户" : "群聊")").font(.caption).foregroundStyle(.secondary)
            }
            VStack(spacing: 0) {
                HStack(spacing: 24) {
                    VStack(alignment: .leading, spacing: 6) {
                        Text(user ? "接收私聊消息" : "接收群聊消息").font(.system(size: 13, weight: .medium))
                        Text(user ? "允许联系人直接向 SAM 发起请求。" : "允许 SAM 处理来自群聊的请求。")
                            .font(.system(size: 12)).foregroundStyle(.secondary)
                    }
                    Spacer()
                    Toggle(user ? "接收私聊消息" : "接收群聊消息", isOn: Binding(get: { mode.wrappedValue != "deny" }, set: { mode.wrappedValue = $0 ? "allowlist" : "deny"; feedback = "" }))
                        .labelsHidden().toggleStyle(.switch).controlSize(.small)
                }.padding(20)
                if mode.wrappedValue != "deny" {
                    Divider().padding(.horizontal, 20)
                    HStack(spacing: 20) {
                        VStack(alignment: .leading, spacing: 6) {
                            Text("接收范围").font(.system(size: 13, weight: .medium))
                            Text(user && stream ? "企业机器人私聊须同时匹配企业与用户身份。" : "选择全部接收，或仅允许指定名单。")
                                .font(.system(size: 12)).foregroundStyle(.secondary)
                        }
                        Spacer()
                        GlassMenuPicker(label: "接收范围", options: user && stream ? ["allowlist"] : ["allowlist", "all"],
                                        selection: mode) { $0 == "all" ? "全部允许" : "仅白名单" }
                            .frame(width: 120)
                    }.padding(20)
                    if mode.wrappedValue == "allowlist" {
                        Divider().padding(.horizontal, 20)
                        VStack(spacing: 0) {
                            if entries.isEmpty {
                                HStack {
                                    Text("尚未添加\(user ? "用户" : "群聊")，此时不会接收消息。")
                                        .font(.system(size: 12)).foregroundStyle(.secondary)
                                    Spacer()
                                }.padding(20)
                            }
                            ForEach(Array(entries.enumerated()), id: \.offset) { index, entry in
                                HStack(spacing: 12) {
                                    Image(systemName: user ? "person" : "person.2").font(.system(size: 13)).frame(width: 32, height: 32)
                                        .workspaceGlass(in: RoundedRectangle(cornerRadius: 8))
                                    VStack(alignment: .leading, spacing: 5) {
                                        Text(entry.name.isEmpty ? (user ? "未命名用户" : "未命名群聊") : entry.name).font(.system(size: 13, weight: .medium))
                                        if let company = entry.corp_name, !company.isEmpty { Text(company).font(.caption).foregroundStyle(.secondary) }
                                        Text(entry.id).font(.system(size: 11, design: .monospaced)).foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
                                    }
                                    Spacer(minLength: 12)
                                    if user && stream {
                                        Toggle("任务本人", isOn: Binding(
                                            get: { entry.task_owner == "yes" },
                                            set: { enabled in
                                                for i in policy.users.indices {
                                                    policy.users[i].task_owner = enabled && index == i ? "yes" : nil
                                                }
                                            }
                                        )).help("仅选自己的账号。保存后可私聊登记规划需求，查询并确认 Mac 单独分享的方案和汇总。")
                                    }
                                    Button("编辑") { edit(PermissionEditor(user: user, index: index, entry: entry)) }.buttonStyle(.plain).font(.caption).foregroundStyle(.secondary)
                                    Button {
                                        if user { policy.users.remove(at: index) } else { policy.groups.remove(at: index) }
                                        feedback = ""
                                    } label: { Image(systemName: "minus.circle").foregroundStyle(.secondary) }.buttonStyle(.plain).help("从名单移除；保存后生效")
                                }.padding(.horizontal, 20).padding(.vertical, 14)
                            }
                            Button { edit(PermissionEditor(user: user, index: nil, entry: Entry())) } label: {
                                HStack { Label(user ? "添加用户" : "添加群聊", systemImage: "plus"); Spacer() }.font(.system(size: 12)).padding(20)
                            }.buttonStyle(.plain)
                        }
                    }
                }
            }.workspaceGlass(in: RoundedRectangle(cornerRadius: 14)).disabled(busy)
        }
    }
    func navigate(_ destination: String) {
        if destination == platform { return }
        if dirty { pending = destination; confirmLeave = true } else { proceed(destination) }
    }
    func proceed(_ destination: String) {
        if destination == "close" { close(); return }
        loaded = false
        if destination == "reload" { reloadCount += 1 }
        else { platform = destination }
    }
    func load() async {
        busy = true; loaded = false; feedback = ""
        defer { if !Task.isCancelled { busy = false } }
        do {
            let received: Policy = try await model.request("/permissions/\(platform)")
            guard !Task.isCancelled else { return }
            policy = received
            saved = received
            loaded = true
            failure = false
        } catch {
            guard !Task.isCancelled else { return }
            failure = true
            feedback = error.localizedDescription
        }
    }
    func save() async -> Bool {
        busy = true; defer { busy = false }
        do {
            let _: Saved = try await model.request("/permissions/\(platform)", method: "PUT", body: JSONEncoder().encode(policy))
            saved = policy; failure = false; feedback = "已保存，新消息立即生效。"; return true
        } catch { failure = true; feedback = error.localizedDescription; return false }
    }
}

struct PermissionEntryEditor: View {
    @EnvironmentObject var model: DesktopModel
    let platform: String
    let draft: PermissionEditor
    let stream: Bool
    let close: () -> Void
    let submit: (Entry) -> Void
    @State private var entry: Entry
    @State private var query = ""
    @State private var enterpriseQuery = ""
    @State private var organization = ""
    @State private var organizations: [DirectoryOrganization] = []
    @State private var results: [DirectoryCandidate] = []
    @State private var searching = false
    @State private var notice = ""
    @State private var manual = false
    init(draft: PermissionEditor, stream: Bool, platform: String, close: @escaping () -> Void, submit: @escaping (Entry) -> Void) {
        self.draft = draft; self.stream = stream; self.platform = platform; self.submit = submit
        self.close = close
        _entry = State(initialValue: draft.entry)
    }
    var valid: Bool { !entry.id.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && (!draft.user || !stream || !(entry.corp_id ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty) }
    var body: some View {
        ViewThatFits(in: .vertical) {
            form.fixedSize(horizontal: false, vertical: true)
            ScrollView { form }
        }
        .frame(width: 560)
        .task {
            do {
                organizations = try await model.request("/directory/\(platform)/organizations")
                let current = organizations.filter { $0.current }
                if current.count == 1 { organization = current[0].id }
            } catch { notice = error.localizedDescription }
        }
        .onChange(of: organization) { _ in results = []; notice = "" }
        .onChange(of: enterpriseQuery) { value in
            if let selected = organizations.first(where: { $0.id == organization }), !value.isEmpty && !selected.name.localizedCaseInsensitiveContains(value) { organization = "" }
        }
    }

    private var form: some View {
        VStack(alignment: .leading, spacing: 20) {
            Text("\(draft.index == nil ? "添加" : "编辑")\(draft.user ? "用户" : "群聊")").font(.system(size: 20, weight: .semibold))
            Text("按名称查找，选择后自动填写身份信息。").font(.callout).foregroundStyle(.secondary)
            if platform == "dingtalk" {
                field("搜索企业", hint: "输入已登录企业的名称", text: $enterpriseQuery)
                let matches = organizations.filter { enterpriseQuery.isEmpty || $0.name.localizedCaseInsensitiveContains(enterpriseQuery) }
                HStack {
                    Text("查询企业")
                    GlassMenuPicker(label: "查询企业", options: [""] + matches.map(\.id), selection: $organization) { id in
                        matches.first(where: { $0.id == id })?.name ?? "请选择企业"
                    }
                }
                if !enterpriseQuery.isEmpty && !organizations.contains(where: { $0.name.localizedCaseInsensitiveContains(enterpriseQuery) }) {
                    Text("未找到匹配的已登录企业，请先通过 DWS 登录该企业。").font(.caption).foregroundStyle(.secondary)
                }
            }
            HStack(alignment: .bottom) {
                field(draft.user ? "搜索用户" : "搜索群聊", hint: draft.user ? "输入姓名" : "输入群名称", text: $query)
                    .onSubmit { Task { await search() } }
                Button(searching ? "查询中…" : "搜索") { Task { await search() } }
                    .disabled(searching || query.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || (platform == "dingtalk" && organization.isEmpty))
                    .padding(.bottom, 8)
            }
            if !notice.isEmpty { Text(notice).font(.caption).foregroundStyle(.secondary) }
            ScrollView {
                VStack(spacing: 0) {
                    ForEach(results) { result in
                        Button {
                            entry.id = result.id; entry.name = result.name; entry.corp_id = result.corp_id; entry.corp_name = result.corp_name
                        } label: {
                            HStack {
                                VStack(alignment: .leading, spacing: 5) {
                                    Text(result.name).font(.system(size: 13, weight: .medium))
                                    Text([result.corp_name, result.detail].filter { !$0.isEmpty }.joined(separator: " · ")).font(.caption).foregroundStyle(.secondary)
                                    Text(result.id).font(.system(size: 11, design: .monospaced)).foregroundStyle(.secondary)
                                }
                                Spacer()
                                if entry.id == result.id && entry.corp_id == result.corp_id { Image(systemName: "checkmark.circle.fill") }
                            }.padding(12).frame(maxWidth: .infinity, alignment: .leading).contentShape(Rectangle())
                        }.buttonStyle(.plain)
                        Divider()
                    }
                }
            }.frame(height: results.isEmpty ? 0 : 160)
                .workspaceGlass(in: RoundedRectangle(cornerRadius: 10), visible: !results.isEmpty)
                .clipShape(RoundedRectangle(cornerRadius: 10))
            if !entry.id.isEmpty {
                VStack(alignment: .leading, spacing: 5) {
                    Text("已选择：\(entry.name)").font(.system(size: 13, weight: .medium))
                    Text("\(draft.user ? "用户" : "群聊") ID：\(entry.id)")
                    if let corp = entry.corp_id, !corp.isEmpty { Text("企业 ID：\(corp)") }
                }.font(.caption).textSelection(.enabled)
            }
            DisclosureGroup("手动填写 ID", isExpanded: $manual) {
                VStack(spacing: 12) {
                    field("备注名称", hint: "可选", text: $entry.name)
                    field(draft.user ? "用户 ID" : "群聊 ID", hint: "必填", text: $entry.id)
                    if draft.user && stream { field("企业 ID", hint: "必填", text: Binding(get: { entry.corp_id ?? "" }, set: { entry.corp_id = $0 })) }
                }.padding(.top, 12)
            }.font(.caption)

            HStack {
                Text("返回设置页保存后生效").font(.caption).foregroundStyle(.secondary)
                Spacer()
                Button("取消", action: close).keyboardShortcut(.cancelAction)
                Button("完成") {
                    entry.id = entry.id.trimmingCharacters(in: .whitespacesAndNewlines)
                    entry.corp_id = entry.corp_id?.trimmingCharacters(in: .whitespacesAndNewlines)
                    submit(entry)
                }.keyboardShortcut(.defaultAction).buttonStyle(GlassButtonStyle(prominent: true)).disabled(!valid)
            }.padding(.top, 8)
        }.padding(28)
    }
    func search() async {
        searching = true; results = []; notice = ""
        defer { searching = false }
        var parts = URLComponents()
        parts.path = "/directory/\(platform)/search"
        parts.queryItems = [URLQueryItem(name: "kind", value: draft.user ? "user" : "group"), URLQueryItem(name: "q", value: query), URLQueryItem(name: "organization", value: organization)]
        let selectedOrg = organization
        let searchedQuery = query
        do {
            let response: DirectoryResponse = try await model.request(parts.string!)
            guard selectedOrg == organization && searchedQuery == query else { return }
            results = response.items
            notice = results.isEmpty ? "未找到匹配结果。\(response.notice)" : response.notice
        } catch { notice = error.localizedDescription }
    }
    func field(_ label: String, hint: String, text: Binding<String>) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(label).font(.system(size: 12, weight: .medium))
            GlassTextField(prompt: hint, text: text, label: label)
        }
    }
}


struct DirectoryOrganization: Decodable, Identifiable {
    let id: String
    let corp_id: String
    let name: String
    let current: Bool
}
struct DirectoryCandidate: Decodable, Identifiable {
    let id: String
    let name: String
    let corp_id: String
    let corp_name: String
    let detail: String
}
struct DirectoryResponse: Decodable {
    let items: [DirectoryCandidate]
    let notice: String
}
