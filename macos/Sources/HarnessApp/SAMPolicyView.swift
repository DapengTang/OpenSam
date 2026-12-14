import SwiftUI

private struct RouteRule: Codable, Identifiable {
    let id = UUID()
    var keyword = ""
    var target: String
    enum CodingKeys: String, CodingKey { case keyword, target }
}

private struct SAMPolicy: Codable {
    var enabled = false
    var business_routing = false
    var group_routing = false
    var default_agent = ""
    var agents: [String] = []
    var fallback_agents: [String] = []
    var rules: [RouteRule] = []
    var model = ""
    var instructions = ""
}

private struct RoutingDraft: Codable {
    var workspace = ""
    var revision = 0
    var registry = 0
    var policy = SAMPolicy()
    var entry: String?
    var text: String?
}

private struct Candidate: Decodable, Identifiable {
    let id, name, role, kind, issue: String
}

private struct RoutingSettings: Decodable {
    let edit: RoutingDraft
    let options: [Candidate]
    let changed, available: Bool
}

private struct Prediction: Decodable {
    let target, reason: String
}

@MainActor
struct SAMPolicyView: View {
    @EnvironmentObject private var model: DesktopModel
    @State private var draft = RoutingDraft()
    @State private var snapshot: RoutingSettings?
    @State private var example = ""
    @State private var entry = "desktop"
    @State private var notice = ""
    @State private var failure = ""
    @State private var loading = false
    @State private var requestID = UUID()

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                Text("SAM 智能路由").font(.system(size: 26, weight: .semibold))
                Spacer()
                Button("重新载入") { Task { await update() } }.disabled(loading)
            }
            if let snapshot {
                if draft.workspace.isEmpty {
                    Text("请先到「项目工作区」选择目录，再为该工作空间设置路由。")
                } else if !snapshot.available {
                    Text("请先启用内置 SAM。")
                } else {
                    editor(snapshot).disabled(loading)
                }
            }
            if loading { ProgressView("正在处理…") }
            if !failure.isEmpty { FeedbackLabel(failure, .failure).textSelection(.enabled) }
            if !notice.isEmpty { FeedbackLabel(notice, .success).textSelection(.enabled) }
        }
        .task(id: "\(model.connectionGeneration)-\(model.projectWorkspace?.revision ?? -1)-\(model.connected)") {
            snapshot = nil
            draft = RoutingDraft()
            example = ""
            await update()
        }
    }

    @ViewBuilder private func editor(_ snapshot: RoutingSettings) -> some View {
        Label(model.projectWorkspace?.path ?? "当前工作空间", systemImage: "folder").foregroundStyle(.secondary)
        Toggle("允许 SAM 自动指派任务", isOn: $draft.policy.enabled)
        Text("适用于桌面与已核验的本人私聊。明确点名和已有指派优先，入口权限仍然生效。")
            .font(.callout).foregroundStyle(.secondary)
        Toggle("按业务问题分派", isOn: $draft.policy.business_routing)
        if draft.policy.business_routing {
            Text("生产故障排查交给 Codex。测试排查、环境和项目咨询交给 DeepSeek Harness。缺少环境或关键信息时由 SAM 先追问。请勾选这两个执行者。")
                .font(.callout).foregroundStyle(.secondary)
            Toggle("同时用于已准入的钉钉和飞书群聊", isOn: $draft.policy.group_routing)
            Text("仅处理交给 SAM 的文字消息。群内代本人回复保持原设置。业务分派不使用关键词、默认或备用执行者。")
                .font(.caption).foregroundStyle(.secondary)
        }
        if snapshot.changed {
            FeedbackLabel("Agent 配置有变更。请核对名单并保存后再使用自动指派。", .failure)
        }
        Text("候选执行者").font(.headline)
        ForEach(snapshot.options) { item in
            VStack(alignment: .leading, spacing: 4) {
                Toggle(item.name, isOn: Binding(get: { draft.policy.agents.contains(item.id) }, set: { value in
                    if value { draft.policy.agents.append(item.id) }
                    else {
                        if draft.policy.default_agent == item.id { draft.policy.default_agent = "" }
                        draft.policy.agents.removeAll { $0 == item.id }
                        draft.policy.fallback_agents.removeAll { $0 == item.id }
                        draft.policy.rules.removeAll { $0.target == item.id }
                    }
                }))
                if !item.role.isEmpty { Text(item.role).font(.callout).foregroundStyle(.secondary) }
                if !item.issue.isEmpty { FeedbackLabel(item.issue, .failure) }
            }
        }
        Text("取消勾选会一并清除对应的默认选择、备用顺序与关键词规则，保存后生效。").font(.caption).foregroundStyle(.secondary)
        if draft.policy.business_routing {
            Picker("其他消息的意图判断", selection: $draft.policy.model) {
                Text("仅使用本机规则").tag("")
                Text("DeepSeek Flash").tag("deepseek-flash")
                Text("DeepSeek Pro").tag("deepseek-v4-pro")
            }
        } else {
            Picker("工作空间默认执行者与账号", selection: $draft.policy.default_agent) {
                Text("沿用入口默认").tag("")
                ForEach(snapshot.options.filter { draft.policy.agents.contains($0.id) }) { item in
                    Text("\(item.name) · \(item.id)").tag(item.id)
                }
            }
            Text("从已勾选的 Agent 中选用其绑定账号。开启自动指派后，关键词未命中时使用该选项。启用模型判断时将作为模型偏好。「入口与 Agent」单独设置的默认回复者优先。")
                .font(.caption).foregroundStyle(.secondary)
            Divider()
            HStack {
                Text("按顺序匹配首条关键词").font(.headline)
                Spacer()
                Button("添加规则") {
                    if let agent = draft.policy.agents.first { draft.policy.rules.append(RouteRule(target: agent)) }
                }.disabled(draft.policy.agents.isEmpty || draft.policy.rules.count >= 32)
            }
            ForEach($draft.policy.rules) { $rule in
                HStack {
                    TextField("例如 代码审查", text: $rule.keyword)
                    Picker("指派给", selection: $rule.target) {
                        ForEach(snapshot.options.filter { draft.policy.agents.contains($0.id) }) { item in
                            Text(item.name).tag(item.id)
                        }
                    }
                    Button("删除") {
                        let id = rule.id
                        draft.policy.rules.removeAll { $0.id == id }
                    }
                }
            }
            Picker("没有命中规则时", selection: $draft.policy.model) {
                Text("使用默认执行者").tag("")
                Text("DeepSeek Flash 判断").tag("deepseek-flash")
                Text("DeepSeek Pro 判断").tag("deepseek-v4-pro")
            }
            if !draft.policy.model.isEmpty {
                Text("用自己的话说明何时交给哪个 Agent。判断模型会收到本轮文本和候选职责，沿用 SAM 的 API 配置。")
                    .font(.callout).foregroundStyle(.secondary)
                TextEditor(text: $draft.policy.instructions).frame(minHeight: 90)
                    .accessibilityLabel("智能路由偏好")
            }
            Divider()
            fallbackEditor(snapshot)
        }
        Divider()
        Text("试一条新消息").font(.headline)
        Text("模拟当前草稿，忽略历史指派。模型判断会调用 API 并可能计费，模拟不会把任务交给下游。")
            .font(.callout).foregroundStyle(.secondary)
        HStack {
            Picker("入口", selection: $entry) {
                Text("桌面").tag("desktop")
                Text("钉钉私聊").tag("dingtalk_dm")
                Text("本人飞书私聊").tag("feishu_dm")
                Text("钉钉群聊").tag("dingtalk_group")
                Text("飞书群聊").tag("feishu_group")
            }.fixedSize()
            TextField("输入测试需求", text: $example)
            Button("模拟路由") { Task { await update("POST") } }.disabled(example.isEmpty)
        }
        HStack {
            Button("恢复默认草稿") { draft.policy = SAMPolicy(); notice = ""; failure = "" }
            Spacer()
            Button("保存设置") { Task { await update("PUT") } }
                .buttonStyle(GlassButtonStyle(prominent: true))
        }
    }

    @ViewBuilder private func fallbackEditor(_ snapshot: RoutingSettings) -> some View {
        let order = draft.policy.fallback_agents
        let available = snapshot.options.filter { draft.policy.agents.contains($0.id) && !order.contains($0.id) }
        HStack {
            Text("派单前的备用执行者").font(.headline)
            Spacer()
            Menu("添加备用执行者") {
                ForEach(available) { candidate in
                    Button(candidate.name) { draft.policy.fallback_agents.append(candidate.id) }
                }
            }.disabled(available.isEmpty || draft.policy.agents.count < 2)
        }
        Text(order.isEmpty ? "当前关闭。勾选至少两位候选执行者，再添加备用人选。" :
            "按下方顺序选择首位可用且已获授权的执行者，跳过首选本人。移除全部备用人选即可关闭。")
            .font(.callout).foregroundStyle(.secondary)
        ForEach(Array(order.enumerated()), id: \.element) { index, id in
            HStack {
                let name = snapshot.options.first { $0.id == id }?.name ?? id
                Text("\(index + 1). \(name)")
                Spacer()
                Button { draft.policy.fallback_agents.swapAt(index, index - 1) } label: {
                    Image(systemName: "arrow.up")
                }.disabled(index == 0).accessibilityLabel("上移 \(name)")
                Button { draft.policy.fallback_agents.swapAt(index, index + 1) } label: {
                    Image(systemName: "arrow.down")
                }.disabled(index + 1 >= order.count).accessibilityLabel("下移 \(name)")
                Button("移除") { draft.policy.fallback_agents.removeAll { $0 == id } }
            }
        }
        Text("当关键词规则或工作空间默认执行者缺少程序、桥接断开、凭据未加载，或标准 Codex CLI 明确返回未登录时，按顺序使用备用人选。模型判断会参考备用偏好。首选未获授权、已停用或登录检查超时则停止。点名、已有指派和已发出的任务不会自动改派。")
            .font(.caption).foregroundStyle(.secondary)
    }

    private func update(_ method: String = "GET") async {
        let id = UUID()
        requestID = id
        notice = ""
        failure = ""
        loading = true
        defer { if requestID == id { loading = false } }
        guard model.connected else { failure = "请先连接本机服务。"; return }
        do {
            if method == "POST" {
                var trial = draft
                trial.entry = entry
                trial.text = example
                let result: Prediction = try await model.request("/sam-routing/simulate", method: method,
                    body: JSONEncoder().encode(trial), timeout: 20)
                guard id == requestID else { return }
                notice = "模拟结果 · \(result.target) · \(result.reason)"
            } else {
                let body = method == "PUT" ? try JSONEncoder().encode(draft) : nil
                let value: RoutingSettings = try await model.request("/sam-routing", method: method, body: body)
                guard id == requestID else { return }
                snapshot = value
                draft = value.edit
                let ids = Set(value.options.map(\.id))
                if !ids.contains(draft.policy.default_agent) { draft.policy.default_agent = "" }
                draft.policy.agents.removeAll { !ids.contains($0) }
                draft.policy.fallback_agents.removeAll { !ids.contains($0) }
                draft.policy.rules.removeAll { !ids.contains($0.target) }
                if method == "PUT" { notice = "当前工作空间的路由已保存。" }
            }
        } catch {
            if requestID == id && !Task.isCancelled { failure = error.localizedDescription }
        }
    }
}
