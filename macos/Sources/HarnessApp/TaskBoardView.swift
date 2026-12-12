import SwiftUI

private struct BoardSnapshot: Decodable {
    let revision: Int
    let path: String
    let agents: [BoardAgent]
    let tasks: [BoardTask]
    let budget: BoardBudget
    let remote: RemotePolicy?
    let cost: BoardCosts?

    func name(_ id: String) -> String { agents.first { $0.id == id }?.name ?? id }
    func task(_ id: String) -> BoardTask? { tasks.first { $0.id == id } }
    func reviewers(for agent: String) -> [BoardAgent] {
        agents.filter { $0.availableCLI }
    }

    var parents: [BoardTask] {
        tasks.filter { !$0.planning && !$0.fromFeishu && !$0.requiresCodexPair && $0.parent.isEmpty && ["draft", "ready", "paused"].contains($0.state) }
    }

    func dependenciesMet(_ task: BoardTask) -> Bool {
        (task.previous.isEmpty || self.task(task.previous)?.state == "done") &&
        !tasks.contains { $0.parent == task.id && !["done", "cancelled"].contains($0.state) }
    }

    var dispatchBlocked: Bool {
        tasks.contains { ["running", "inspecting", "unknown", "inspect_unknown"].contains($0.state) }
    }
}

private struct BoardBudget: Decodable {
    let limit, used, version: Int
    func allows(_ count: Int) -> Bool { limit == 0 || used + count <= limit }
    var usage: String {
        limit == 0 ? "已派 \(used) 次 · 不限次数" : "已派 \(used) 次 · 上限 \(limit) 次 · 剩余 \(max(0, limit - used)) 次"
    }
}

private struct BoardAgent: Decodable, Identifiable {
    let id, name, issue, kind: String
    let can_review: Bool
    var availableCLI: Bool { kind == "codex" && can_review && issue.isEmpty }
}

private struct PlanStep: Decodable {
    let title, agent, reason, acceptance: String
    let previous: Int
}

private struct BoardTask: Decodable, Identifiable {
    let id, title, agent, state, parent, previous, result: String
    let reviewer, feedback: String
    let recovered: Bool
    let version: Int
    let edit_path, patch_diff, patch_hash: String?
    let review_passed: Bool?
    let independent_review, accounts_checked: Bool?

    let plan: [PlanStep]?
    let needs_plan, plan_memory: Bool?
    let inbox: String?
    let inbox_shared: Bool?
    var planning: Bool { plan != nil || needs_plan == true }
    let handoff: String?
    let shared: Bool?
    var fromFeishu: Bool { handoff != nil }
    var editPath: String { edit_path ?? "" }
    var fileCount: Int { editPath.split(separator: "\n").count }
    var isPatch: Bool { !editPath.isEmpty }
    var independent: Bool { independent_review == true }
    var requiresCodexPair: Bool { isPatch || independent }
    var hasRequiredCheck: Bool { !independent || accounts_checked == true }
    var hasPatch: Bool { isPatch && patch_diff?.isEmpty == false && patch_hash?.isEmpty == false }
    var canApply: Bool {
        state == "inspected" && hasPatch && review_passed == true && hasRequiredCheck
            && !reviewer.isEmpty && !feedback.isEmpty
    }

    var status: String {
        switch state {
        case "draft": return "待确认"
        case "ready": return "待执行"
        case "paused": return "已暂停"
        case "running": return "执行中"
        case "review": return reviewer.isEmpty ? "待验收" : "待发起复核"
        case "inspecting": return "复核中"
        case "inspected":
            if isPatch { return canApply ? "复核通过 · 待应用" : "复核未通过" }
            return "复核意见待验收"
        case "inspect_unknown": return "需核对复核结果"
        case "failed": return "执行失败"
        case "unknown": return "需核对执行结果"
        case "done": return isPatch ? "已应用并验收" : "已验收"
        case "cancelled": return "已取消"
        default: return "请重新载入"
        }
    }
    var tint: Color {
        if isPatch && state == "inspected" { return canApply ? Palette.success : Palette.failure }
        switch state {
        case "failed", "unknown", "inspect_unknown": return Palette.failure
        case "done": return Palette.success
        case "ready", "running", "review", "inspecting", "inspected": return .accentColor
        default: return .secondary
        }
    }
}

private struct BoardAction: Encodable {
    let revision: Int
    let action, id: String
    let version: Int
    let title, agent, parent, previous: String
    let reviewer: String?
    let limit: Int?
    let edit_path, patch_hash: String?
    let independent_review: Bool?
    var batch: [String: Int] = [:]
    var cost_version: Int?

    func priced(_ cost: BoardCosts?) -> Self {
        var request = self
        if dispatches || ["share_plan", "hide_plan", "share_reply", "hide_reply", "plan", "plan_memory", "split"].contains(action) { request.cost_version = cost?.version }
        return request
    }

    init(_ action: String, revision: Int, task: BoardTask? = nil, title: String = "",
         agent: String = "", parent: String = "", previous: String = "", reviewer: String? = nil,
         limit: Int? = nil, budgetVersion: Int? = nil, editPath: String? = nil, independentReview: Bool = false) {
        self.action = action
        self.revision = revision
        self.id = task?.id ?? ""
        self.version = budgetVersion ?? task?.version ?? 0
        self.title = title
        self.agent = agent
        self.parent = parent
        self.previous = previous
        self.reviewer = reviewer
        self.limit = limit
        self.edit_path = action == "create" ? editPath : nil
        self.independent_review = action == "create" && independentReview ? true : nil
        self.patch_hash = action == "apply_patch" ? task?.patch_hash : nil
    }

    var dispatches: Bool { ["parallel", "run", "inspect", "execute_plan"].contains(action) }
    var needsConfirmation: Bool { dispatches || ["plan", "plan_memory", "approve_plan", "discard_plan", "share_result", "hide_result", "split", "cancel", "reconcile", "verify", "accept", "return"].contains(action) }
}

private struct BoardSaved: Decodable { let saved: Bool }

@MainActor
struct TaskBoardView: View {
    @EnvironmentObject private var model: DesktopModel
    @State private var board: BoardSnapshot?
    @State private var title = ""
    @State private var agent = ""
    @State private var reviewer = ""
    @State private var proposesEdit = false
    @State private var independentReview = false
    @State private var editPath = ""
    @State private var parent = ""
    @State private var previous = ""
    @State private var failure = ""
    @State private var notice = ""
    @State private var sequence: BoardAction?
    @State private var busy = false
    @State private var requestID = UUID()
    @State private var confirm: BoardAction?
    @State private var approval: PatchApproval?
    @State private var query = ""
    @State private var selection: Set<String> = []

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                Text("需求与任务").font(.system(size: 26, weight: .semibold))
                Spacer()
                Button("刷新") { Task { await submit() } }.disabled(busy)
            }
            if busy, let sequence {
                HStack {
                    ProgressView("正在执行方案并检查结果…")
                    Button("停止后续步骤") { Task { await stopSequence(sequence) } }
                }
                Text("已发出的调用会继续。关闭窗口不会取消本次授权。").font(.caption).foregroundStyle(.secondary)
            } else if busy { ProgressView("正在处理，请等待执行回执…") }
            if !failure.isEmpty { FeedbackLabel(failure, .failure).textSelection(.enabled) }
            if !notice.isEmpty { FeedbackLabel(notice, .success) }
            if let board {
                if board.path.isEmpty {
                    Text("请先在「项目工作区」选择项目。").foregroundStyle(.secondary)
                } else {
                    Label(board.path, systemImage: "folder").textSelection(.enabled)
                    if let remote = board.remote {
                        RemoteEditor(policy: remote, revision: board.revision, path: board.path) { request in
                            Task { await submit(remoteEdit: request) }
                        }.id(remote.stamp).disabled(busy)
                    }
                    BudgetEditor(budget: board.budget) { limit in
                        let edit = BoardAction("budget", revision: board.revision, limit: limit, budgetVersion: board.budget.version)
                        Task { await submit(edit) }
                    }.id("\(board.revision)-\(board.budget.version)").disabled(busy)
                    if let cost = board.cost {
                        TaskCosts(cost: cost, revision: board.revision, path: board.path,
                                  agents: Dictionary(uniqueKeysWithValues: board.agents.map { ($0.id, $0.name) }),
                                  title: { board.task($0)?.title ?? "已移除的任务" },
                                  page: { cursor in
                                      try await model.request("/work-costs?revision=\(board.revision)&before=\(cursor)")
                                  },
                                  submit: { request in Task { await submit(costEdit: request) } })
                            .id(board.revision).disabled(busy)
                    }
                    if board.dispatchBlocked {
                        Text("当前项目有任务正在处理或结果待核对。请刷新看板并核对回执，再执行、复核或应用修改。")
                            .foregroundStyle(.secondary)
                    }
                    creator(board).disabled(busy)
                    parallelControls(board)
                    Divider()
                    TextField("搜索当前项目的任务", text: $query)
                    let visible = board.tasks.filter { query.isEmpty || $0.title.localizedCaseInsensitiveContains(query) }
                    if visible.isEmpty {
                        Text(query.isEmpty ? "还没有任务。创建草稿后，可拆分子任务并指定执行顺序。" : "没找到匹配的任务。")
                            .foregroundStyle(.secondary)
                    }
                    LazyVStack(alignment: .leading, spacing: 12) {
                        ForEach(visible) { task in
                            BoardRow(board: board, task: task) { edit in
                                if edit.action == "apply_patch" {
                                    guard task.canApply else { return }
                                    approval = PatchApproval(board: board, task: task, request: edit)
                                } else if edit.needsConfirmation {
                                    confirm = edit.priced(board.cost)
                                } else {
                                    Task { await submit(edit) }
                                }
                            }.id("\(board.revision)-\(task.id)-\(task.version)").disabled(busy)
                        }
                    }
                }
            }
        }
        .task(id: "\(model.connectionGeneration)-\(model.projectWorkspace?.revision ?? -1)-\(model.connected)") {
            board = nil
            confirm = nil
            approval = nil
            clearDraft()
            query = ""
            await submit()
        }
        .sheet(item: $approval) { snapshot in
            PatchConfirmation(approval: snapshot) {
                approval = nil
                Task { await submit(snapshot.request) }
            }
        }
        .confirmationDialog("确认操作", isPresented: Binding(get: { confirm != nil },
            set: { if !$0 { confirm = nil } }), presenting: confirm) { edit in
            let reconcile = board?.task(edit.id)?.requiresCodexPair == true ? "结束本次等待" : "已核实未执行"
            Button(["execute_plan": "授权本次执行", "plan": "生成方案", "plan_memory": "带记忆生成", "approve_plan": "确认创建草稿", "discard_plan": "放弃方案", "split": "生成子任务草稿", "parallel": "并行执行", "run": "开始执行",
                    "cancel": "取消任务", "reconcile": reconcile, "verify": "确认核对结果",
                    "inspect": "发起复核", "return": "退回草稿", "accept": "确认验收"][edit.action] ?? "确认") {
                Task { await submit(edit) }
            }
            Button("返回", role: .cancel) {}
        } message: { edit in
            let estimate = board?.cost?.preview(for: edit.action == "parallel" ? 2 : 1)
            let preview = edit.cost_version == nil || edit.action == "execute_plan" ? "" : "\(estimate ?? "")\n"
            Text(verbatim: preview + prompt(for: edit))
        }
    }

    private func prompt(for edit: BoardAction) -> String {
        guard let board else { return "项目已切换，请刷新任务。" }
        let details = "如有已验收的关联结果或上次退回的复核意见，将一并发送给执行者。"
        if edit.action == "parallel" {
            let rows = board.tasks.filter { edit.batch[$0.id] != nil }
            let titles = rows.map { "\(board.name($0.agent)) · \($0.isPatch ? $0.editPath : $0.title)" }
            let sharing = rows.contains(where: { $0.isPatch }) ? "修改提案会将各自的目标文件全文发送给对应执行者，项目文件暂不改变。" : ""
            let check = ""
            return "同时发送两项只读任务，占用 2 次派单，可能产生费用。\(check)\(sharing)\(details)\n" + titles.joined(separator: "\n")
        }
        guard let item = board.task(edit.id) else { return "找不到原任务，请刷新。" }
        let message: String
        switch edit.action {
        case "share_plan": message = "允许原私聊查看完整方案并确认创建草稿。方案可能包含项目记忆，请先核对每一步。执行仍需在 Mac 授权。"
        case "share_reply": message = "允许原私聊查看并验收本版汇总，请确认可分享以下内容。\n\n\(item.result)"
        case "hide_plan", "hide_reply": message = "停止后续查询正文和确认。已经送达的消息无法撤回。"
        case "share_result": message = "仅允许发起任务的飞书本人私聊查询本版结果并按版本验收。请确认以下内容可分享。\n\n\(item.result)"
        case "hide_result": message = "将停止飞书查询这份结果和发起后续追问。已送达的消息无法撤回。"
        case "run" where item.fromFeishu:
            message = "将任务和授权记忆摘要（最多 640 字）发给 \(board.name(item.agent))。追问还会附上前次验收结果。占用 1 次派单，可能产生费用。\(details)"
        case "plan", "plan_memory":
            let context = edit.action == "plan_memory" ? "同时发送本项目最多 5 条有效记忆，优先匹配需求中的主题，其余按最近更新补足，合计最多 3600 字。方案可能引用这些内容，派单前请先核对。" : "本次不附带项目记忆。"
            message = "将目标与可用 Agent 的名称、类型、标识和职责发送给 SAM 的 DeepSeek 模型。\(context)可能产生费用。仅生成方案，不派单。"
        case "execute_plan":
            let count = item.plan?.count ?? 0
            let calls = 2 * count + 1
            let hold = board.cost.map { $0.cap > 0 ? "按当前费率设置，全程预留合计约 " + $0.money($0.reserve * calls) + "，逐次扣记，实际费用可能更高。" : "未设置金额上限。" } ?? ""
            let workers = (item.plan ?? []).map { board.name($0.agent) }.joined(separator: "、")
            message = "按预览交给 " + workers + "，使用本机 Codex。每步目标、验收条件和结果将发送给 DeepSeek 检查，通过后交给依赖任务。由 " + board.name(item.agent) + " 汇总，最终由你验收。\n" + "共 \(count + 1) 次派单和 \(count) 次检查，可能产生费用。" + hold + "检查未通过或预算不足时停止。关闭窗口不会停止执行。"
        case "approve_plan": message = "将按方案创建 \(item.plan?.count ?? 0) 个子任务草稿。执行时，已验收的前置结果会提供给依赖它的任务。仍需逐项确认派单。"
        case "discard_plan": message = "删除当前方案并保留需求。不会派单，已发生的规划费用仍会保留。"
        case "split": message = "将需求和可用执行者职责发给 SAM 生成最多 6 个草稿，可能产生费用。不会自动派单。"
        case "reconcile" where item.requiresCodexPair || item.fromFeishu:
            message = item.state == "inspect_unknown"
                ? "请确认已核对本次复核。任务将回到待发起复核，不能手动补录意见。不会自动重发或写入文件。"
                : "请确认已核对本次执行。任务将标为执行失败，可重新指派。不会自动重发或写入文件。"
        case "reconcile": message = item.state == "inspect_unknown"
            ? "只有确认复核人未执行时，才可恢复为待发起复核。此操作不会重发。"
            : "仅在已核对下游且确认操作未生效时标记为失败，避免重复执行。"
        case "verify":
            if item.state == "inspect_unknown" {
                message = "请确认填写的意见来自本次复核的真实回执。保存后供人工验收，不会重新发起复核。"
            } else if !item.reviewer.isEmpty {
                message = "请确认已核对回执和产物。发起复核时，你填写的结果摘要将发送给 \(board.name(item.reviewer))。"
            } else {
                message = "请确认已核对下游回执和产物。任务将进入验收环节，无需重新执行。"
            }
        case "run" where item.isPatch:
            message = "将任务和 \(item.editPath) 的全文发送给 \(board.name(item.agent)) 提出修改，占用 1 次派单，可能产生费用。暂不写入文件。\(details)"
        case "inspect" where item.isPatch:
            message = "将任务、修改摘要和 \(item.editPath) 的差异发给 \(board.name(item.reviewer)) 只读复核，占用 1 次派单，可能产生费用。复核通过后仍需你确认写入。"
        case "run": message = "将把任务发送给 \(board.name(item.agent))，占用 1 次派单，可能产生费用。\(details)"
        case "inspect": message = "将任务说明和执行结果发给 \(board.name(item.reviewer)) 只读复核，占用 1 次派单，可能产生费用。收到意见后仍需你验收。"
        case "return" where item.isPatch:
            message = "退回后本轮差异将作废，已写入的内容不会撤销。若上次应用时中断，请先核对文件和任务状态。已收到的复核意见会保留并在下次执行时发给执行者。你可在草稿中调整复核人。"
        case "return": message = "将任务退回草稿，保留复核意见。下次执行会把意见发给执行者。"
        case "cancel": message = "取消后无法继续执行此任务。"
        default: message = item.state == "inspected" ? "请确认已检查执行结果与复核意见。" : "请确认已检查交付结果。"
        }
        let check = ""
        return "\(item.title)\n\(check)\(message)"
    }

    @ViewBuilder private func parallelControls(_ board: BoardSnapshot) -> some View {
        let available = board.tasks.filter { task in
            !task.fromFeishu && task.state == "ready" && board.dependenciesMet(task)
                && board.agents.contains { $0.id == task.agent && $0.availableCLI }
        }
        if available.count > 1 {
            DisclosureGroup("使用同一 Codex 账号并行执行两项只读任务") {
                VStack(alignment: .leading) {
                    ForEach(available) { task in
                        Toggle(board.name(task.agent) + " · " + task.title, isOn: Binding(
                            get: { selection.contains(task.id) },
                            set: { flag in
                                if flag { selection.insert(task.id) } else { selection.remove(task.id) }
                            }))
                    }
                    let rows = available.filter { selection.contains($0.id) }
                    Button("并行执行") {
                        var request = BoardAction("parallel", revision: board.revision)
                        request.batch = Dictionary(uniqueKeysWithValues: rows.map { ($0.id, $0.version) })
                        confirm = request.priced(board.cost)
                    }.disabled(rows.count != 2 || !board.budget.allows(2) || board.cost?.allows(2) == false || board.dispatchBlocked)
                    if let cost = board.cost, !cost.allows(2) {
                        FeedbackLabel(cost.preview(for: 2), .failure)
                    }
                    if !board.budget.allows(2) { Text("并行执行需要至少 2 次剩余派单额度。").foregroundStyle(.secondary) }
                }
            }.disabled(busy)
        }
    }

    private func creator(_ board: BoardSnapshot) -> some View {
        let eligible = board.reviewers(for: agent)
        let predecessors = board.tasks.filter { $0.state != "cancelled" && $0.id != parent }
        let requiresPair = proposesEdit || independentReview
        let executors = board.agents.filter { !requiresPair || $0.availableCLI }
        let executorCLI = executors.contains { $0.id == agent && $0.availableCLI }
        let paths = editPath.split(whereSeparator: { $0.isNewline })
            .map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
        let path = paths.joined(separator: "\n")
        let pathIssue = paths.count > 4 ? "最多选择 4 个文件，请拆分任务。" :
            (Set(paths).count != paths.count ? "路径重复，请每个文件只填一次。" : "")
        let agentMissing = !agent.isEmpty && !executors.contains { $0.id == agent }
        let reviewerMissing = !reviewer.isEmpty && !eligible.contains { $0.id == reviewer }
        let parentMissing = !parent.isEmpty && !board.parents.contains { $0.id == parent }
        let previousMissing = !previous.isEmpty && !predecessors.contains { $0.id == previous }
        let invalid = agentMissing || reviewerMissing || parentMissing || previousMissing
            || (proposesEdit && (path.isEmpty || !pathIssue.isEmpty)) || (requiresPair && reviewer.isEmpty)
        return VStack(alignment: .leading, spacing: 12) {
            Text("新建需求或子任务").font(.headline)
            TextField("填写目标、限制与验收条件", text: $title, axis: .vertical).lineLimit(2...8)
            Toggle("提出文件修改", isOn: $proposesEdit)
            if proposesEdit {
                HStack {
                    Text("项目相对路径 · 每行一个").font(.callout)
                    Spacer()
                    Text("\(paths.count) / 4").font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                }
                TextEditor(text: $editPath)
                    .font(.system(.callout, design: .monospaced))
                    .scrollContentBackground(.hidden)
                    .padding(6).frame(height: 84)
                    .background(Palette.wash, in: RoundedRectangle(cornerRadius: 8))
                    .accessibilityLabel("修改文件的项目相对路径，每行一个")
                if !pathIssue.isEmpty { FeedbackLabel(pathIssue, .failure) }
                Text("项目应为 Git 仓库根目录。请选择 Git 已跟踪且无本地改动的 UTF-8 文本文件（原文合计最多 32 KiB），执行和复核使用同一 Codex 账号的不同只读会话。执行者会收到所有文件全文，复核人查看整组差异。任一文件不通过，整组退回。写入前需要你确认。")
                    .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
            if requiresPair && executors.isEmpty {
                FeedbackLabel("没有可用的本机 Codex，请在「配置引导」中检查 Codex 的程序和登录状态。", .failure)
            }
            Picker("执行者", selection: $agent) {
                Text("选择 Agent").tag("")
                if agentMissing { Text("执行者已移除，请重新选择").tag(agent).disabled(true) }
                ForEach(executors) { agent in Text(agent.name).tag(agent.id) }
            }
            .onChange(of: requiresPair) { enabled in
                if enabled && !executorCLI {
                    agent = ""
                    reviewer = ""
                }
            }
            .onChange(of: agent) { id in
                if id.isEmpty { reviewer = "" }
            }
            if let selected = board.agents.first(where: { $0.id == agent }), !selected.issue.isEmpty {
                FeedbackLabel(selected.issue, .failure)
            }
            Picker("只读复核", selection: $reviewer) {
                Text(requiresPair ? "请选择 Codex 复核" : "无需复核，直接由我验收").tag("").disabled(requiresPair)
                if reviewerMissing { Text("复核人不可用，请重新选择").tag(reviewer).disabled(true) }
                ForEach(eligible) { reviewer in Text(reviewer.name).tag(reviewer.id) }
            }.disabled(agent.isEmpty)
            Picker("所属需求", selection: $parent) {
                Text("独立需求").tag("")
                if parentMissing { Text("所属需求不可用，请重新选择").tag(parent).disabled(true) }
                ForEach(board.parents) { item in Text(String(item.title.prefix(42))).tag(item.id) }
            }
            Picker("等待验收", selection: $previous) {
                Text("无需等待其他任务").tag("")
                if previousMissing { Text("前置任务不可用，请重新选择").tag(previous).disabled(true) }
                ForEach(predecessors) { item in Text(String(item.title.prefix(42))).tag(item.id) }
            }
            HStack {
                Text("创建草稿后，确认并点击执行才会派单。").font(.caption).foregroundStyle(.secondary)
                Spacer()
                Button("创建草稿") {
                    let edit = BoardAction("create", revision: board.revision, title: title, agent: agent,
                                           parent: parent, previous: previous, reviewer: reviewer,
                                           editPath: proposesEdit ? path : nil, independentReview: independentReview)
                    Task { await submit(edit) }
                }.disabled(invalid || agent.isEmpty || title.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                    .buttonStyle(GlassButtonStyle(prominent: true))
            }
        }.padding(16).workspaceGlass(in: RoundedRectangle(cornerRadius: 12))
    }

    private func clearDraft() {
        title = ""
        agent = ""
        reviewer = ""
        proposesEdit = false
        independentReview = false
        editPath = ""
        parent = ""
        previous = ""
    }

    private func stopSequence(_ edit: BoardAction) async {
        guard let parent = board?.task(edit.id) else { return }
        let id = requestID
        do {
            let current: BoardSnapshot = try await model.request("/work-board")
            guard current.revision == edit.revision, let active = current.task(parent.id),
                  active.version == edit.version + 2, active.state == "ready" else {
                if requestID == id && busy { failure = "尚未开始或已进入汇总，请稍后核对进度。" }
                return
            }
            let pause = BoardAction("pause", revision: edit.revision, task: active)
            let _: BoardSaved = try await model.request("/work-board", method: "POST", body: JSONEncoder().encode(pause))
            if requestID == id && busy { notice = "后续步骤已暂停，正在等待本轮调用结束。" }
        } catch {
            if requestID == id && busy { failure = "暂停未确认，请稍后刷新并检查任务状态。" }
        }
    }

    private func submit(_ edit: BoardAction? = nil, costEdit: CostEdit? = nil, remoteEdit: RemoteEdit? = nil) async {
        guard (edit == nil && costEdit == nil) || !busy else { return }
        if let revision = edit?.revision ?? costEdit?.revision, revision != board?.revision { return }
        let id = UUID()
        requestID = id
        busy = true
        sequence = edit?.action == "execute_plan" ? edit : nil
        failure = ""
        notice = ""
        defer { if requestID == id { busy = false } }
        guard model.connected else { failure = "请先连接本机服务。"; return }
        if let remoteEdit {
            do {
                let saved: BoardSaved = try await model.request("/work-board/remote", method: "POST",
                    body: JSONEncoder().encode(remoteEdit))
                guard requestID == id else { return }
                if saved.saved {
                    notice = remoteEdit.summary || remoteEdit.todos ? "已更新自动整理授权。请在本人飞书私聊发送 /project-task 获取新指令。" : "已关闭自动整理，已开始的任务仍会继续。"
                } else { failure = "未确认保存，请刷新查看当前授权。" }
            } catch {
                guard requestID == id else { return }
                failure = (error as? APIError)?.message ?? "无法确认自动整理授权，请检查本机服务并刷新。"
            }
        } else if let costEdit {
            do {
                let result: BoardSaved = try await model.request("/work-costs", method: "POST",
                    body: JSONEncoder().encode(costEdit))
                guard requestID == id else { return }
                if result.saved {
                    notice = costEdit.action == "confirm" ? "已按账单核实并锁定这笔金额。" : "已保存本项目的费用设置。"
                } else {
                    failure = "费用设置未得到确认，请刷新看板核实当前记录。"
                }
            } catch {
                guard requestID == id else { return }
                let reason = (error as? APIError)?.message ?? "请检查本机服务连接并刷新看板。"
                failure = "本次费用操作未确认，请核对最新明细。\(reason)"
            }
        } else if let edit {
            do {
                let result: BoardSaved = try await model.request("/work-board", method: "POST",
                    body: JSONEncoder().encode(edit), timeout: edit.action == "execute_plan" ? 4500 : (edit.dispatches ? 600 : 55))
                guard requestID == id else { return }
                if result.saved {
                    if edit.action == "create" { clearDraft() }
                    switch edit.action {
                    case "plan", "plan_memory": notice = "方案已生成，请核对分工、依赖和验收条件。尚未派单。"
                    case "approve_plan": notice = "已创建子任务草稿。完成各项验收后，可由原需求执行者汇总。"
                    case "discard_plan": notice = "已放弃方案，可重新规划。"
                    case "share_plan", "share_reply": notice = "已允许原私聊查询本版内容。请在原聊天中发送进度指令。"
                    case "hide_plan", "hide_reply": notice = "已撤回分享，旧版确认指令已失效。"
                    case "share_result": notice = "已允许飞书本人私聊查看并验收本版结果。"
                    case "hide_result": notice = "已撤回结果分享。已送达的消息仍会保留。"
                    case "execute_plan", "run", "inspect": break
                    case "apply_patch": notice = "已写入项目文件并验收。未暂存或提交，请在项目中验证修改。"
                    case "budget": notice = "已保存本项目的派单次数上限。"
                    case "return": notice = "已退回草稿。如有复核意见，将在下次执行时发给执行者。"
                    default: notice = "任务状态已更新。"
                    }
                } else {
                    failure = "未收到有效回执，请刷新并核对任务状态。"
                }
            } catch {
                guard requestID == id else { return }
                failure = error.localizedDescription
                if edit.dispatches && !failure.contains("未派单") { failure += " 请先核对回执，避免重复派单。" }
                if edit.action == "apply_patch" { failure += " 请刷新并核对文件。若上次中断，请先查看 Git 差异。确认只有本次提案的部分修改后，可再次确认原提案补齐。若有其他改动，请保留本地内容，先处理冲突。" }
            }
        }
        do {
            let value: BoardSnapshot = try await model.request("/work-board")
            guard requestID == id else { return }
            if let old = board, old.revision != value.revision || old.path != value.path {
                approval = nil
                clearDraft()
                confirm = nil
                query = ""
                failure = ""
                notice = ""
            }
            selection.removeAll()
            board = value
            if let edit, edit.dispatches, failure.isEmpty, let task = value.task(edit.id) {
                if task.state == "review" { notice = task.reviewer.isEmpty ? "已收到执行结果，请查看并验收。" : "已收到执行结果，请发起只读复核。" }
                if task.state == "inspected" {
                    if task.isPatch && !task.canApply {
                        failure = "修改提案未通过复核，请查看意见并退回草稿。项目文件未更改。"
                    } else {
                        notice = task.isPatch ? "复核通过，请核对差异并决定是否写入项目文件。" : "已收到复核意见，请查看后验收或退回。"
                    }
                }
                if ["failed", "unknown", "inspect_unknown"].contains(task.state) { failure = task.status + "，请展开任务核对详情。" }
            }
        } catch {
            if requestID == id && !Task.isCancelled {
                failure += error is DecodingError
                    ? " 看板数据格式不兼容，请确认本机服务已更新到匹配的版本后刷新。"
                    : " 刷新任务失败。\(error.localizedDescription)"
                clearDraft()
                query = ""
                confirm = nil
                approval = nil
                board = nil
            }
        }
    }
}

private struct BudgetEditor: View {
    let budget: BoardBudget
    let save: (Int) -> Void
    @State private var input: String

    init(budget: BoardBudget, save: @escaping (Int) -> Void) {
        self.budget = budget
        self.save = save
        _input = State(initialValue: String(budget.limit))
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            DisclosureGroup {
                VStack(alignment: .leading, spacing: 8) {
                    HStack {
                        Text("累计次数上限")
                        TextField("0", text: $input).frame(width: 84).accessibilityLabel("项目累计派单次数上限")
                        let number = Int(input)
                        Button("保存上限") { if let number { save(number) } }
                            .disabled(!(0...10000).contains(number ?? -1) || number == budget.limit)
                    }
                    Text("填 0 表示不限，最多可设 10000 次。重新派发和只读复核各计 1 次，并行两项计 2 次。聊天和生成草稿不计入。修改上限不会清零。项目金额上限可在「用量与费用」设置。")
                        .font(.caption).foregroundStyle(.secondary)
                }.padding(.top, 6)
            } label: {
                HStack {
                    Text("项目派单预算").font(.headline)
                    Spacer()
                    Text(budget.usage).monospacedDigit().foregroundStyle(.secondary)
                }
            }
            if !budget.allows(1) {
                FeedbackLabel("已用完派单次数。请调高上限或设为 0，再执行任务或发起复核。", .failure)
            }
        }.padding(12).workspaceGlass(in: RoundedRectangle(cornerRadius: 12))
    }
}

private struct BoardRow: View {
    let board: BoardSnapshot
    let task: BoardTask
    let submit: (BoardAction) -> Void
    @State private var verifiedSummary = ""

    private var canSend: Bool { !board.dispatchBlocked && board.budget.allows(1) && board.cost?.allows(1) != false }
    private var reviewers: [BoardAgent] { board.reviewers(for: task.agent) }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .top) {
                Text(task.title).font(.headline).textSelection(.enabled)
                Spacer()
                Text(task.status).foregroundStyle(task.tint).fixedSize()
            }
            HStack {
                Text("执行 · \(board.name(task.agent))")
                if !task.planning && !task.fromFeishu && ["draft", "paused"].contains(task.state) {
                    Menu {
                        if !task.requiresCodexPair { Button("无需复核") { setReviewer("") }.disabled(task.reviewer.isEmpty) }
                        ForEach(reviewers) { reviewer in
                            Button(reviewer.name) { setReviewer(reviewer.id) }.disabled(task.reviewer == reviewer.id)
                        }
                    } label: {
                        Text(task.reviewer.isEmpty ? "设置只读复核" : "复核 · \(board.name(task.reviewer))")
                    }.fixedSize().disabled(reviewers.isEmpty && (task.requiresCodexPair || task.reviewer.isEmpty))
                } else if !task.reviewer.isEmpty {
                    Text("复核 · \(board.name(task.reviewer))")
                }
            }.font(.callout).foregroundStyle(.secondary)
            TaskTrace(revision: board.revision, root: task.id,
                      hasChildren: board.tasks.contains { $0.parent == task.id },
                      taskName: { board.task($0)?.title ?? "下级任务" }, agentName: { board.name($0) })
                .id(board.cost?.version)
            if let channel = task.inbox {
                if channel.isEmpty {
                    FeedbackLabel("原私聊账号已变化，请检查本人身份与聊天权限。", .failure)
                } else {
                    Label("\(channel)规划需求 · /project-task 进度 \(task.id)", systemImage: "tray").font(.caption).textSelection(.enabled)
                }
                if task.inbox_shared == true {
                    action("撤回本版分享", task.plan == nil ? "hide_reply" : "hide_plan")
                } else if !channel.isEmpty {
                    if task.plan != nil {
                        action("允许\(channel)查看方案并确认草稿", "share_plan")
                    } else if task.state == "review" && task.reviewer.isEmpty {
                        action("允许\(channel)查看汇总并验收", "share_reply")
                    }
                }
            }
            if let steps = task.plan {
                PlanPreview(board: board, steps: steps, memory: task.plan_memory == true)
                HStack {
                    if task.previous.isEmpty && task.reviewer.isEmpty {
                        action("执行并检查方案…", "execute_plan").buttonStyle(GlassButtonStyle(prominent: true))
                            .disabled(board.dispatchBlocked || board.cost == nil)
                    }
                    action("确认方案并创建草稿", "approve_plan")
                    action("放弃方案", "discard_plan")
                }
            }
            if let excerpt = task.handoff {
                Text("飞书本人私聊 · \(task.id)").font(.caption).textSelection(.enabled)
                if excerpt.isEmpty {
                    FeedbackLabel("记忆或账号授权已变化。请取消未执行的任务，在飞书重新指派。", .failure)
                } else {
                    DisclosureGroup("查看交接摘要") { Text(excerpt).textSelection(.enabled) }
                    if task.shared == true {
                        action("撤回结果分享", "hide_result")
                    } else if task.state == "review" {
                        action("允许飞书查看并验收", "share_result")
                    }
                }
            }
            if task.isPatch {
                Label(task.editPath, systemImage: "doc.text").font(.callout.monospaced()).textSelection(.enabled)
            }
            if task.recovered && !(task.isPatch && task.state == "inspected" && !task.canApply) {
                FeedbackLabel("已从本次派单的成功回执恢复，未重复发送。", .success)
            }
            if let parent = board.task(task.parent) {
                Label(parent.title, systemImage: "arrow.turn.up.left").lineLimit(1)
            }
            if let previous = board.task(task.previous) {
                Label("前置任务 · \(previous.status) · \(previous.title)", systemImage: "link").lineLimit(1)
            }
            if task.isPatch && task.state == "failed" && !task.result.isEmpty {
                FeedbackLabel(task.result, .failure).textSelection(.enabled)
            } else if !task.result.isEmpty {
                DisclosureGroup(task.isPatch ? "查看修改摘要" : "查看结果") {
                    Text(task.result).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
                }
            }
            if task.hasPatch {
                DisclosureGroup("查看完整差异") { PatchDiff(task: task) }
            }
            if !task.feedback.isEmpty {
                DisclosureGroup(task.feedback.hasPrefix("SAM ") ? "查看 SAM 检查依据" : !task.reviewer.isEmpty && ["inspected", "done"].contains(task.state) ? "查看复核意见" : "查看上次退回的意见") {
                    Text(task.feedback).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
                }
            }
            if task.state == "review" && !task.reviewer.isEmpty && !reviewers.contains(where: { $0.id == task.reviewer }) {
                FeedbackLabel(task.requiresCodexPair ? "复核人暂不可用。请检查该 Codex 的配置和授权，或退回草稿更换复核人。" : "复核人暂不可用。请检查该 Codex 的配置和授权，恢复后刷新看板。", .failure)
            }
            if (task.requiresCodexPair || task.fromFeishu) && ["unknown", "inspect_unknown"].contains(task.state) {
                FeedbackLabel("没有收到可验证的回执。此任务不能手动补录结果。核对原会话后可结束等待，再手动发起新一轮操作。", .failure)
                action("结束本次等待", "reconcile")
            } else if task.state == "inspect_unknown" || (task.state == "unknown" && !task.reviewer.isEmpty) {
                verifyReceipt
            } else if ["failed", "unknown"].contains(task.state) {
                Text(task.fromFeishu ? "请核对原会话，确认未执行后再从飞书重新指派。" : task.isPatch ? "请检查目标文件及任务说明，再退回草稿、重新指派或取消任务。" : "请先核对下游的实际操作，再决定是否重新指派。")
                    .font(.callout).foregroundStyle(Palette.failure)
            }
            HStack {
                if !task.planning && ["draft", "paused"].contains(task.state) { action("确认待执行", "ready") }
                if task.plan == nil && !task.fromFeishu && !task.requiresCodexPair && task.state == "draft" && task.parent.isEmpty && !board.tasks.contains(where: { $0.parent == task.id && $0.state != "cancelled" }) {
                    Menu("让 SAM 规划") {
                        Button("仅根据需求规划…") { submit(BoardAction("plan", revision: board.revision, task: task)) }
                        Button("结合已确认的项目记忆规划…") { submit(BoardAction("plan_memory", revision: board.revision, task: task)) }
                    }.fixedSize().disabled(board.dispatchBlocked || board.cost?.allows(1) == false)
                }
                if task.state == "ready" {
                    action(board.tasks.contains(where: { $0.parent == task.id && $0.state != "cancelled" }) ? "汇总验收结果" : "执行", "run")
                        .disabled(!canSend || task.handoff == "" || !board.dependenciesMet(task))
                    action("暂停", "pause")
                }
                if task.state == "review" && !task.reviewer.isEmpty {
                    action("发起只读复核", "inspect")
                        .disabled(!canSend || !task.hasRequiredCheck || (task.isPatch && !task.hasPatch) || !reviewers.contains { $0.id == task.reviewer })
                }
                if task.canApply {
                    action("核对并应用…", "apply_patch")
                        .buttonStyle(GlassButtonStyle(prominent: true)).disabled(board.dispatchBlocked)
                } else if !task.isPatch && task.hasRequiredCheck && (task.state == "inspected" || (!task.independent && task.state == "review" && task.reviewer.isEmpty)) {
                    action("验收通过", "accept")
                }
                if task.state == "inspected" || (task.requiresCodexPair && ["failed", "review"].contains(task.state)) {
                    action("退回草稿", "return")
                }
                if !task.fromFeishu && !task.requiresCodexPair && task.state == "unknown" && task.reviewer.isEmpty {
                    action("已执行完成", "verify")
                    action("未执行", "reconcile")
                }
                if !task.planning && !task.fromFeishu && ["draft", "paused", "failed", "review"].contains(task.state) {
                    Menu("重新指派") {
                        if task.requiresCodexPair && ["draft", "paused"].contains(task.state)
                            && reviewers.contains(where: { $0.id == task.reviewer })
                            && board.agents.contains(where: { $0.id == task.agent && $0.availableCLI }) {
                            Button("交换执行者与复核人") {
                                submit(BoardAction("assign", revision: board.revision, task: task,
                                                   agent: task.reviewer, reviewer: task.agent))
                            }
                            Divider()
                        }
                        ForEach(board.agents.filter { $0.id != task.reviewer && (!task.requiresCodexPair || $0.availableCLI) }) { agent in
                            Button(agent.name) { submit(BoardAction("assign", revision: board.revision, task: task, agent: agent.id)) }
                        }
                    }.fixedSize()
                }
                if task.plan == nil && ["draft", "ready", "paused", "failed"].contains(task.state) { action("取消任务", "cancel") }
            }
            if task.state == "ready" && !board.dependenciesMet(task) {
                Text("请先验收前置任务及尚未完成的子任务。").font(.caption).foregroundStyle(.secondary)
            }
        }.padding(16).workspaceGlass(in: RoundedRectangle(cornerRadius: 12))
    }

    private var verifyReceipt: some View {
        let inspection = task.state == "inspect_unknown"
        let placeholder = inspection ? "填写已核实的复核意见" : "填写已核实的执行结果摘要，供只读复核使用"
        return VStack(alignment: .leading, spacing: 8) {
            FeedbackLabel("未确认\(inspection ? "复核" : "执行")是否完成，已暂停派单。请查看原会话和产物，核实后再选择对应操作。", .failure)
            TextField(placeholder, text: $verifiedSummary, axis: .vertical).lineLimit(2...8)
            HStack {
                let summary = verifiedSummary.trimmingCharacters(in: .whitespacesAndNewlines)
                Button(inspection ? "已完成复核，保存意见" : "已执行完成，保存摘要") {
                    submit(BoardAction("verify", revision: board.revision, task: task, title: summary))
                }.disabled(summary.isEmpty || summary.unicodeScalars.count > 4000)
                action(inspection ? "已核实未复核" : "已核实未执行", "reconcile")
            }
        }
    }

    private func setReviewer(_ id: String) {
        submit(BoardAction("reviewer", revision: board.revision, task: task, reviewer: id))
    }

    private func action(_ title: String, _ action: String) -> some View {
        Button(title) { submit(BoardAction(action, revision: board.revision, task: task)) }
    }
}

// Keep the approved diff and request together even if the underlying project changes.
private struct PatchApproval: Identifiable {
    let board: BoardSnapshot
    let task: BoardTask
    let request: BoardAction
    var id: String { task.id }
}

private struct PatchDiff: View {
    let task: BoardTask

    var body: some View {
        ScrollView([.vertical, .horizontal]) {
            Text(verbatim: task.patch_diff ?? "")
                .font(.system(.callout, design: .monospaced))
                .fixedSize()
                .textSelection(.enabled)
                .padding(10)
        }
        .frame(maxWidth: .infinity, minHeight: 120, idealHeight: 200, maxHeight: 320, alignment: .topLeading)
        .background(Palette.wash, in: RoundedRectangle(cornerRadius: 8))
        .accessibilityLabel("完整文件差异")
    }
}

private struct PatchConfirmation: View {
    @Environment(\.dismiss) private var dismiss
    let approval: PatchApproval
    let apply: () -> Void

    var body: some View {
        let task = approval.task
        VStack(alignment: .leading, spacing: 12) {
            Text("核对文件修改 · \(task.fileCount) 个文件").font(.title2.bold())
            Label(approval.board.path, systemImage: "folder").foregroundStyle(.secondary)
            Label(task.editPath, systemImage: "doc.text").font(.headline.monospaced())
            ScrollView {
                VStack(alignment: .leading, spacing: 6) {
                    Text(verbatim: task.title).bold()
                    Text(verbatim: task.result)
                    Text("复核意见 · \(approval.board.name(task.reviewer))").bold()
                    Text(verbatim: task.feedback)
                }.frame(maxWidth: .infinity, alignment: .leading)
            }.frame(maxHeight: 128)
            Text("请核对全部差异。减号表示删除，加号表示新增。").font(.callout)
            PatchDiff(task: task)
            Text("先核对所有文件，再依次写入，不暂存、提交或推送。中断后请检查 Git 差异，重新确认时会跳过已与提案一致的文件。")
                .foregroundStyle(.secondary)
            HStack {
                Spacer()
                Button("取消") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("确认写入并验收", action: apply)
                    .buttonStyle(GlassButtonStyle(prominent: true))
                    .disabled(!task.canApply)
            }
        }.textSelection(.enabled).padding(24).frame(width: 670, height: 610)
    }
}


private struct RemotePolicy: Decodable {
    let stamp: String
    let ready, configured, summary, todos: Bool
    let used, limit: Int
}

private struct RemoteEdit: Encodable {
    let revision: Int
    let stamp: String
    let summary, todos: Bool
    let limit: Int
}

private struct RemoteEditor: View {
    let policy: RemotePolicy
    let revision: Int
    let path: String
    let save: (RemoteEdit) -> Void
    @State private var summary = false
    @State private var todos = false
    @State private var limit = 1
    @State private var confirm = false

    private var status: String {
        if policy.summary || policy.todos {
            return policy.used >= policy.limit ? "次数已用完" : "剩余 \(policy.limit - policy.used) 次"
        }
        return policy.configured ? "授权已暂停" : "未开启"
    }

    var body: some View {
        DisclosureGroup("飞书本人私聊自动整理 · \(status)") {
            VStack(alignment: .leading, spacing: 10) {
                Text("只将单条已授权记忆的前 640 字交给本机 Codex。自由指派、追问和结果分享仍需在 Mac 确认。")
                if !policy.ready {
                    Text("请核对飞书本人账号，并在项目工作区将飞书私聊固定绑定到当前项目。")
                        .foregroundStyle(.secondary)
                } else {
                    Toggle("生成进展摘要", isOn: $summary)
                    Toggle("提取待办事项", isOn: $todos)
                    Stepper("本轮最多 \(limit) 次", value: $limit, in: 1...20)
                    Button(policy.configured ? "重新授权…" : "允许自动整理…") { confirm = true }
                        .disabled(!summary && !todos)
                    Text("本人私聊示例：自动总结项目记忆《上线计划》、自动提取项目记忆《上线计划》的待办。请把书名号里的内容换成可唯一定位记忆的关键词。")
                        .font(.callout).foregroundStyle(.secondary).textSelection(.enabled)
                    Text("不写「自动」只建草稿。发送 /project-task 查看指令。重新授权会重置本轮次数，旧版号失效。")
                        .font(.callout).foregroundStyle(.secondary)
                }
                if policy.configured {
                    Button("关闭自动整理") {
                        save(RemoteEdit(revision: revision, stamp: policy.stamp, summary: false, todos: false, limit: limit))
                    }
                }
            }.padding(.top, 8)
        }
        .onAppear { summary = policy.summary; todos = policy.todos; limit = policy.limit }
        .alert("允许飞书本人私聊自动调用 Codex？", isPresented: $confirm) {
            Button("取消", role: .cancel) {}
            Button("确认授权") {
                save(RemoteEdit(revision: revision, stamp: policy.stamp, summary: summary, todos: todos, limit: limit))
            }
        } message: {
            Text("\(path)\n\(summary ? "生成进展摘要 " : "")\(todos ? "提取待办事项" : "")\n本轮最多 \(limit) 次，计入项目派单和费用预算，可能产生费用。关闭后已开始的任务仍会继续。")
        }
    }
}

private struct PlanPreview: View {
    let board: BoardSnapshot
    let steps: [PlanStep]
    let memory: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Label(memory ? "待确认方案 · 已附项目记忆" : "待确认方案 · 仅根据需求", systemImage: "list.number")
                .font(.headline)
            ForEach(steps.indices, id: \.self) { index in
                let step = steps[index]
                VStack(alignment: .leading, spacing: 5) {
                    Text("\(index + 1). \(step.title)").fontWeight(.medium)
                    Text("\(board.name(step.agent)) · \(step.agent) · " + (step.previous == 0 ? "无计划内依赖" : "等第 \(step.previous) 步验收"))
                        .font(.callout).foregroundStyle(.secondary)
                    Text("分工理由　\(step.reason)")
                    Text("验收条件　\(step.acceptance)")
                }.frame(maxWidth: .infinity, alignment: .leading)
            }
            Text("计划中的步骤均需确认执行。可在草稿中调整执行者，完成验收后再汇总。")
                .font(.caption).foregroundStyle(.secondary)
        }.textSelection(.enabled).padding(12).workspaceGlass(in: RoundedRectangle(cornerRadius: 10))
    }
}
