import SwiftUI

private struct WorkLedger: Decodable {
    struct Note: Identifiable, Decodable {
        let id, origin, body: String
        let approved, revision: Int
        let topic: String?
        let days, expires, expired, configured: Int?
        var inactive: Bool { expired == 1 || ((expires ?? 0) > 0 && Double(expires ?? 0) <= Date().timeIntervalSince1970) }
        var duration: String { (days ?? 0) == 0 ? "长期有效" : String(days ?? 0) + " 天" }
        var validity: String {
            if let end = expires, end > 0 {
                return Date(timeIntervalSince1970: Double(end)).formatted(date: .abbreviated, time: .shortened) + " 到期"
            }
            return approved == 1 ? duration : "确认后" + duration
        }
        let feishu_grant, grant_token: String?
        var regrant: Bool { feishu_grant == "other" }
        var hasGrant: Bool { ["current", "other", "unknown"].contains(feishu_grant ?? "") }
        var grantLabel: String {
            switch feishu_grant {
            case "current": return "已授权给当前飞书账号"
            case "other": return "旧账号仍有授权，当前飞书账号未获授权"
            case "unknown": return "仍有飞书授权，暂时无法核对账号"
            case "none": return "尚未授权飞书"
            default: return "请更新本机服务后核对飞书授权"
            }
        }
        struct Past: Decodable { let body: String; let revision: Int }
        let history: [Past]
        let updated: Double
        var source: String {
            if origin.hasPrefix("mcp:") { return "外部客户端" }
            if origin.hasPrefix("local:") { return "手动添加" }
            return "执行记录 " + String(origin.prefix(8))
        }
    }
    struct Run: Identifiable, Decodable {
        let id, status, state, agent, platform, reason: String
        let started_at: Double
        let ended_at: Double?
        var display: String {
            ["recorded":"已登记", "running":"执行中", "pending":"等待整理", "extracted":"已提取",
             "processing":"整理中", "skipped":"跳过提取", "failed":"执行失败", "error":"整理失败",
             "duplicate":"已去重", "interrupted":"执行中断"][status] ?? "待核对"
        }
    }
    let path: String
    let feishu_binding: String?
    let revision: Int
    let notes: [Note]
    let runs: [Run]
}

private struct NoteRequest: Encodable {
    let revision: Int
    let action, id: String
    let version: Int
    let body: String
    let target: String?
    let target_version: Int?
    let grant_token: String?
    let topic: String?
    let days: Int?
}

struct WorkLedgerView: View {
    @EnvironmentObject var model: DesktopModel
    @State private var ledger: WorkLedger?
    @State private var policyNote: WorkLedger.Note?
    @State private var expiredOnly = false
    @State private var editing: WorkLedger.Note?
    @State private var deleting: WorkLedger.Note?
    @State private var granting: WorkLedger.Note?
    @State private var replacement: WorkLedger.Note?
    @State private var original: WorkLedger.Note?
    @State private var requestID = UUID()
    @State private var draft = ""
    @State private var query = ""
    @State private var busy = false
    @State private var error = ""
    @State private var notice = ""
    @State private var runs = false

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                Text("记忆与执行记录").font(.system(size: 26, weight: .semibold))
                Spacer()
                if busy { ProgressView().controlSize(.small) }
                Button("刷新") { Task { await load() } }
            }
            if !error.isEmpty { FeedbackLabel(error, .failure) }
            if !notice.isEmpty { FeedbackLabel(notice, .success) }
            if let ledger {
                Label(ledger.path, systemImage: "folder").foregroundStyle(.secondary).textSelection(.enabled)
                Picker("内容", selection: $runs) {
                    Text("项目记忆").tag(false)
                    Text("最近 50 次执行").tag(true)
                }.pickerStyle(.segmented).labelsHidden()
                if runs {
                    if ledger.runs.isEmpty { Text("当前项目还没有执行记录。").foregroundStyle(.secondary) }
                    ForEach(ledger.runs) { run in
                        HStack {
                            Text(String(run.id.prefix(8))).monospaced().textSelection(.enabled)
                            Text(run.platform + " · " + run.agent)
                            Spacer()
                            Text(Date(timeIntervalSince1970: run.started_at), style: .time)
                            if let end = run.ended_at {
                                Text(String(format: "%.1f 秒", end - run.started_at))
                            }
                            Text(run.display).foregroundStyle(color(run))
                        }.font(.callout)
                        if !run.reason.isEmpty {
                            Text(run.reason).font(.caption).foregroundStyle(.secondary)
                        }
                    }
                } else {
                    notes(ledger)
                }
            }
        }.disabled(busy)
        .task(id: "\(model.connectionGeneration)-\(model.projectWorkspace?.revision ?? -1)-\(model.connected)") {
            requestID = UUID()
            busy = false
            ledger = nil
            policyNote = nil
            expiredOnly = false
            deleting = nil
            granting = nil
            original = nil
            replacement = nil
            editing = nil
            draft = ""
            query = ""
            await load()
        }
        .confirmationDialog(granting?.regrant == true ? "改授给当前飞书账号？" : "允许当前飞书账号查询？",
                            isPresented: Binding(get: { granting != nil }, set: { if !$0 { granting = nil } }),
                            titleVisibility: .visible, presenting: granting) { note in
            Button(note.regrant ? "撤销旧授权并改授" : "确认授权") {
                Task { await load(note.regrant ? "regrant" : "grant", note) }
            }
            Button("取消", role: .cancel) {}
        } message: { note in
            let change = note.regrant ? "旧账号将不能再查询这条记忆。已发出的消息不会被删除。\n" : ""
            Text(change + "当前配置的本人飞书私聊将可用 /project-memory 查询这条记忆。请先核对配置引导中的本人账号。\n\n" + String(note.body.prefix(160)))
        }
        .sheet(item: $policyNote) { note in
            ValidityEditor(note: note) { action, topic, days in
                policyNote = nil
                Task { await load(action, note, topic: topic, days: days) }
            }
        }
        .sheet(item: $original) { old in
            if let candidate = replacement {
                comparison(old, candidate)
            }
        }
        .alert("删除这条项目记忆？", isPresented: Binding(get: { deleting != nil }, set: { if !$0 { deleting = nil } })) {
            Button("取消", role: .cancel) {}
            Button("删除", role: .destructive) {
                if let note = deleting { Task { await load("delete", note) } }
            }
        } message: { Text("删除后本项目无法再检索此条记忆。原对话和历史备份仍保留。") }
    }

    private func color(_ run: WorkLedger.Run) -> Color {
        if ["failed", "interrupted", "error"].contains(run.status) { return Palette.failure }
        return ["recorded", "extracted", "duplicate"].contains(run.status) ? Palette.success : .secondary
    }

    @ViewBuilder private func notes(_ ledger: WorkLedger) -> some View {
        Text("候选仅在本页可见。确认后，本机 SAM 优先读取命中主题的有效记忆，再按更新时间补足，最多 5 条，已授权的 MCP 客户端可检索。飞书需逐条开启，限已验证的本人私聊用 /project-memory 查询。发送 /project-task 查看指派和验收说明。修改后需重新确认。")
            .font(.callout).foregroundStyle(.secondary)
        switch ledger.feishu_binding {
        case "pinned":
            Text("飞书私聊已固定到本项目。").font(.callout).foregroundStyle(.secondary)
        case "following":
            Text("飞书私聊跟随当前项目，切换项目会改变可查询的范围。").font(.callout).foregroundStyle(.secondary)
        case "other_project":
            Text("飞书私聊固定到了其他项目。如需在这里授权，请先到「项目工作区」调整绑定，再刷新本页。")
                .font(.callout).foregroundStyle(.secondary)
        case "suspended":
            FeedbackLabel("飞书私聊的项目目录不可用。请到「项目工作区」核对目录与绑定，再刷新本页。", .failure)
        default:
            Text("暂时无法确认飞书本人账号。请在「配置引导」核对本人 Open ID，再刷新本页。已有授权仍可撤回。")
                .font(.callout).foregroundStyle(.secondary)
        }
        if let replacement {
            Text("请选择要替换的已确认记忆").font(.headline)
            Text("新候选 · " + replacement.body).lineLimit(3).textSelection(.enabled)
        } else {
            TextField("输入项目进展或待确认的决策", text: $draft, axis: .vertical).lineLimit(2...6)
        }
        HStack {
            if replacement != nil {
                Button("取消替换") {
                    replacement = nil
                    query = ""
                    Task { await load() }
                }
            } else {
                Button(editing == nil ? "添加候选" : "保存修改") {
                    Task { await load(editing == nil ? "submit" : "edit", editing) }
                }.disabled(draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || draft.count > 4000)
                if editing != nil { Button("取消编辑") { editing = nil; draft = "" } }
            }
            Spacer()
            TextField("搜索正文或主题", text: $query).frame(maxWidth: 220).onSubmit { Task { await load() } }
            Button("搜索") { Task { await load() } }
        }
        if replacement == nil {
            Toggle("只看已过期", isOn: $expiredOnly)
                .onChange(of: expiredOnly) { _ in if self.ledger != nil { Task { await load() } } }
        }
        if ledger.notes.isEmpty { Text("没有匹配的项目记忆。").foregroundStyle(.secondary) }
        ForEach(ledger.notes) { note in
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    Text(note.inactive ? "已过期" : note.approved == 1 ? "已确认" : "待确认")
                        .foregroundStyle(note.inactive ? Palette.failure : note.approved == 1 ? Palette.success : Color.secondary)
                    Text(note.source)
                    Text(Date(timeIntervalSince1970: note.updated), style: .date)
                    Spacer()
                    actions(note)
                }.font(.callout)
                HStack {
                    if let topic = note.topic, !topic.isEmpty {
                        Label(topic, systemImage: "tag").lineLimit(2)
                    }
                    Text(note.validity)
                    Spacer()
                    if replacement == nil && note.days != nil {
                        Button(note.inactive ? "核对并续用…" : "主题与有效期…") { policyNote = note }
                    }
                }.font(.callout).foregroundStyle(.secondary)
                Text(note.body).textSelection(.enabled)
                if note.approved == 1 && !note.inactive && replacement == nil {
                    HStack {
                        Text(note.grantLabel)
                            .foregroundStyle(note.feishu_grant == "current" ? Palette.success : Color.secondary)
                        Spacer()
                        if note.hasGrant {
                            Button("撤回飞书授权") { Task { await load("revoke", note) } }
                        }
                        if let token = note.grant_token, !token.isEmpty {
                            Button(note.regrant ? "改授给当前账号…" : "允许本人飞书查询…") { granting = note }
                        }
                    }.font(.callout)
                }
                if !note.history.isEmpty {
                    DisclosureGroup("查看之前的内容") {
                        ForEach(note.history, id: \.revision) { old in
                            Text("v\(old.revision) · " + old.body).textSelection(.enabled)
                        }
                    }
                }
            }.padding(14).workspaceGlass(in: RoundedRectangle(cornerRadius: 12))
        }
    }

    @ViewBuilder private func actions(_ note: WorkLedger.Note) -> some View {
        if replacement != nil {
            if note.approved == 1 {
                Button("选为原记忆") { original = note }
            }
        } else {
            if note.approved == 0 {
                Button("确认共享到本项目") { Task { await load("approve", note) } }
                Button("替换已有记忆") {
                    replacement = note
                    query = ""
                    Task { await load() }
                }.disabled(editing != nil)
            }
            Button("编辑") { editing = note; draft = note.body }
            Button("删除", role: .destructive) { deleting = note }
        }
    }

    private func comparison(_ old: WorkLedger.Note, _ candidate: WorkLedger.Note) -> some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("确认替换这条项目记忆？").font(.title2.bold())
            ScrollView {
                VStack(alignment: .leading, spacing: 10) {
                    Text("原记忆 · " + old.source).font(.headline)
                    Text(old.body).textSelection(.enabled)
                    Divider()
                    Text("新记忆 · " + candidate.source).font(.headline)
                    Text(candidate.body).textSelection(.enabled)
                }.frame(maxWidth: .infinity, alignment: .leading)
            }
            let topic = (candidate.topic ?? "").isEmpty ? (old.topic ?? "") : (candidate.topic ?? "")
            let duration = candidate.configured == 1 ? candidate.duration : old.duration
            Text("替换后主题为「" + (topic.isEmpty ? "未设置" : topic) + "」，有效期从确认时重新计算，" + duration + "。")
            Text("新内容将立即共享给本项目，原内容保留在修改历史中。原飞书授权将撤销，需重新允许本人查询。")
                .foregroundStyle(.secondary)
            HStack {
                Spacer()
                Button("返回") { original = nil }.keyboardShortcut(.cancelAction)
                Button("确认替换") {
                    original = nil
                    Task { await load("replace", candidate, target: old) }
                }.buttonStyle(.borderedProminent)
            }
        }.padding(24).frame(width: 530, height: 440)
    }

    @MainActor private func load(_ action: String = "", _ note: WorkLedger.Note? = nil,
                                 target: WorkLedger.Note? = nil, topic: String? = nil, days: Int? = nil) async {
        guard !busy else { return }
        busy = true
        let request = requestID
        defer { if request == requestID { busy = false } }
        notice = ""
        error = ""
        do {
            if !action.isEmpty, let ledger {
                let payload = NoteRequest(revision: ledger.revision, action: action, id: note?.id ?? "",
                                          version: note?.revision ?? 0, body: ["edit","submit"].contains(action) ? draft : "",
                                          target: target?.id, target_version: target?.revision,
                                          grant_token: ["grant", "regrant"].contains(action) ? note?.grant_token : nil, topic: topic, days: days)
                let result: [String: Bool] = try await model.request("/work-ledger", method: "POST", body: JSONEncoder().encode(payload))
                guard request == requestID else { return }
                if action == "submit" || action == "edit" || editing?.id == note?.id { draft = ""; editing = nil }
                if action == "replace" {
                    replacement = nil
                    query = ""
                    notice = "已替换并确认。原内容可在修改历史中查看，飞书授权已清除。"
                } else if action == "grant" || action == "regrant" {
                    notice = action == "regrant" ? "已撤销旧账号授权，并允许当前本人飞书私聊查询这条记忆。" : "已允许当前本人飞书私聊查询这条记忆。"
                } else if action == "revoke" {
                    notice = "已撤回这条记忆的飞书授权。已发出的消息仍保留。"
                } else if action == "expire" {
                    notice = "已立即停用，项目检索与飞书交接不再使用这条记忆。"
                } else if action == "renew" {
                    notice = "已重新确认并启用，原飞书授权未恢复。可取消过期筛选查看。"
                } else if action == "policy" {
                    notice = note?.approved == 1 ? "主题与有效期已保存，旧飞书授权已撤销。" : "已保存候选设置，确认后才生效。"
                } else if result["expired"] == true {
                    notice = "相同记忆已过期。请在「只看已过期」中核对并续用。"
                } else if result["duplicate"] == true {
                    notice = result["approved"] == true ? "相同记忆已确认，未重复添加或更改授权。" : "相同内容已在候选中，未重复添加。"
                } else {
                    notice = "项目记忆已更新。"
                }
            }
            var url = URLComponents()
            url.path = "/work-ledger"
            url.queryItems = [URLQueryItem(name: "q", value: query)]
            if replacement != nil { url.queryItems?.append(URLQueryItem(name: "approved_only", value: "true")) }
            if expiredOnly && replacement == nil { url.queryItems?.append(URLQueryItem(name: "expired_only", value: "true")) }
            let value: WorkLedger = try await model.request(url.string ?? "/work-ledger")
            guard request == requestID else { return }
            if ledger?.revision != value.revision {
                editing = nil
                draft = ""
                replacement = nil
                original = nil
            }
            ledger = value
        } catch {
            guard request == requestID else { return }
            self.error = error.localizedDescription
            if action == "replace" || action.isEmpty || ["grant", "regrant", "revoke"].contains(action) {
                ledger = nil
                replacement = nil
                original = nil
                query = ""
            }
        }
    }
}

private struct ValidityEditor: View {
    @Environment(\.dismiss) private var dismiss
    let note: WorkLedger.Note
    let save: (String, String, Int) -> Void
    @State private var topic: String
    @State private var days: Int
    @State private var confirmExpiry = false

    init(note: WorkLedger.Note, save: @escaping (String, String, Int) -> Void) {
        self.note = note
        self.save = save
        _topic = State(initialValue: note.topic ?? "")
        _days = State(initialValue: note.days ?? 0)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text(note.inactive ? "核对并续用记忆" : "主题与有效期").font(.title2.bold())
            ScrollView {
                Text(note.body).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
            }.frame(maxHeight: 120)
            TextField("主题（可选），例如 订单接口版本", text: $topic)
            Text("同一项目、同一主题只允许一条有效记忆。留空时不检查主题冲突。").font(.callout).foregroundStyle(.secondary)
            Picker("有效期", selection: $days) {
                Text("长期").tag(0)
                ForEach([7, 30, 90, 365], id: \.self) { value in Text(String(value) + " 天").tag(value) }
                if ![0, 7, 30, 90, 365].contains(days) { Text(String(days) + " 天").tag(days) }
            }.pickerStyle(.segmented)
            Text(note.approved == 1 ? "从本次保存重新计时。原飞书授权将撤销，已有对话和已发出的消息仍保留。" : "候选不会被检索，有效期从确认时开始。")
                .font(.callout).foregroundStyle(.secondary)
            HStack {
                if note.approved == 1 && !note.inactive {
                    Button("立即停用…", role: .destructive) { confirmExpiry = true }
                }
                Spacer()
                Button("取消") { dismiss() }.keyboardShortcut(.cancelAction)
                Button(note.inactive ? "重新确认并启用" : "保存") {
                    save(note.inactive ? "renew" : "policy", topic, days)
                }.buttonStyle(.borderedProminent).disabled(topic.unicodeScalars.count > 64)
            }
            if topic.unicodeScalars.count > 64 { FeedbackLabel("主题最多可填 64 个字符。", .failure) }
        }.padding(24).frame(width: 520, height: 390)
        .confirmationDialog("立即停用并撤销飞书授权？", isPresented: $confirmExpiry, titleVisibility: .visible) {
            Button("确认停用", role: .destructive) { save("expire", topic, days) }
            Button("取消", role: .cancel) {}
        }
    }
}
