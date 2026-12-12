import SwiftUI

// Amounts and rates per million tokens use millionths of the selected currency.
// Never round-trip editable prices through floating-point values or formatted text.
enum CostAmount {
    static let unit = 1_000_000

    static func parse(_ raw: String) -> Int? {
        let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        let parts = text.split(separator: ".", omittingEmptySubsequences: false)
        guard (1...2).contains(parts.count), parts[0].count <= 7,
              parts.allSatisfy({ $0.allSatisfy { $0.isASCII && $0.isNumber } }),
              let whole = Int(parts[0]), whole <= unit else { return nil }
        let fraction = parts.count == 1 ? "" : String(parts[1])
        guard fraction.count <= 6,
              let remainder = Int(fraction + String(repeating: "0", count: 6 - fraction.count)),
              whole < unit || remainder == 0 else { return nil }
        return whole * unit + remainder
    }

    static func string(_ amount: Int) -> String {
        let whole = String(amount / unit)
        var tail = String(String(unit + amount % unit).dropFirst())
        while tail.last == "0" { tail.removeLast() }
        return tail.isEmpty ? whole : "\(whole).\(tail)"
    }
}

struct CostRate: Codable, Equatable {
    let input, cached, output: Int
}

struct CostRecord: Decodable, Identifiable {
    let id: Int
    let task, agent, action, state: String
    let amount, calls, missing, input_tokens, cached_tokens, output_tokens, elapsed_ms: Int
    let started: TimeInterval
    let reserve: Int?
    let rate: CostRate?
    let outcome: String?
    let previous_amount: Int?
    let confirmed_at: TimeInterval?

    var outcomeLabel: String {
        switch outcome {
        case "review": return "已收到执行结果"
        case "inspected": return "已收到复核意见"
        case "check_passed": return "检查通过"
        case "check_rejected": return "检查未通过"
        case "check_failed": return "检查中止"
        case "split": return "已拆解"
        case "running", "inspecting": return "处理中"
        case "rejected": return action == "inspect" ? "复核请求被拒，原执行结果已保留" : "执行请求被拒，请核对项目和权限"
        case "failed": return "执行失败"
        case "interrupted": return "处理中断"
        case "unknown", "inspect_unknown": return "需核对执行状态"
        default: return "执行结果请查看任务看板"
        }
    }
    var outcomeColor: Color {
        switch outcome {
        case "review", "inspected", "split", "check_passed": return Palette.success
        case "check_rejected", "check_failed", "rejected", "failed", "interrupted", "unknown", "inspect_unknown": return Palette.failure
        default: return .secondary
        }
    }

    var canConfirm: Bool { ["estimated", "pending", "unpriced"].contains(state) }
    var role: String { outcome?.hasPrefix("check_") == true ? "检查" : action == "split" ? "拆解或检查" : action == "inspect" ? "复核" : "执行" }
    var status: String {
        switch state {
        case "running": return amount > 0 ? "处理中 · 已预留" : "处理中"
        case "pending": return amount > 0 ? "待核对 · 占用" : "待核对"
        case "unpriced": return "未计价"
        case "estimated": return "估算"
        case "confirmed": return "已核实"
        default: return "请刷新查看状态"
        }
    }
}

struct BoardCosts: Decodable {
    let version, cap, reserve: Int
    let currency: String
    let currency_locked: Bool
    let rates: [String: CostRate]
    let spent, held, pending, running, total, input_tokens, cached_tokens, output_tokens: Int
    let unpriced: Int?
    let entries: [CostRecord]
    let older: Bool

    var occupied: Int { spent + held }
    var remaining: Int { max(0, cap - occupied) }
    func money(_ amount: Int) -> String { Self.money(amount, currency) }
    static func money(_ amount: Int, _ currency: String) -> String {
        (currency == "USD" ? "US$" : "¥") + CostAmount.string(amount)
    }
    func allows(_ count: Int) -> Bool { cap == 0 || count * reserve <= remaining }
    func preview(for count: Int) -> String {
        guard cap > 0 else { return "本项目未启用金额上限，本次不预留费用。" }
        let hold = count * reserve
        guard allows(count) else { return "本次需预留 \(money(hold))，余额不足。请核对费用或调整预算。" }
        return "本次预留 \(money(hold))，预留后剩余 \(money(remaining - hold))。实际费用可能超过预留。"
    }
}

struct CostEdit: Encodable {
    let action: String
    let revision, version: Int
    var currency: String?
    var cap, reserve: Int?
    var rates: [String: CostRate]?
    var id, amount: Int?
}

struct TaskCosts: View {
    let cost: BoardCosts
    let revision: Int
    let path: String
    let agents: [String: String]
    let title: (String) -> String
    let page: (Int) async throws -> BoardCosts
    let submit: (CostEdit) -> Void
    @State private var editing = false
    @State private var history = false
    @State private var pendingOnly = false

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            DisclosureGroup {
                VStack(alignment: .leading, spacing: 10) {
                    HStack(alignment: .top) {
                        metric("已估算及核实", cost.money(cost.spent))
                        metric("预留中", cost.money(cost.held))
                        metric("每次预留", cost.cap > 0 ? cost.money(cost.reserve) : "未开启")
                        metric("剩余额度", cost.cap > 0 ? cost.money(cost.remaining) : "未设限")
                    }
                    if cost.cap > 0 {
                        ProgressView(value: Double(min(cost.occupied, cost.cap)), total: Double(cost.cap))
                            .accessibilityLabel("项目费用占用")
                    }
                    if let count = cost.unpriced, count > 0 {
                        Text("有 \(count) 笔记录未计价，未纳入已占用金额。可在费用明细中按账单核对。")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    Text("已收到的用量 · 输入 \(cost.input_tokens) 个 token（含缓存命中 \(cost.cached_tokens) 个），输出 \(cost.output_tokens) 个。")
                    Text("仅统计本看板的拆解、执行和复核。默认不计价。按自填单价估算，实际费用以供应商账单为准。在途调用可能超出预留。")
                        .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                    if cost.running > 0 {
                        Text("还有 \(cost.running) 笔正在处理，完成后请刷新看板再修改单价或预算。")
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    HStack {
                        Button("预算与单价…") { editing = true }.disabled(cost.running > 0)
                        Button("费用明细（\(cost.total)）…") { pendingOnly = false; history = true }
                        if cost.pending > 0 {
                            Button("核对 \(cost.pending) 笔费用…") { pendingOnly = true; history = true }
                        }
                    }
                }.padding(.top, 8)
            } label: {
                HStack {
                    Text("用量与费用").font(.headline)
                    Spacer()
                    if cost.pending > 0 { Text("\(cost.pending) 笔待核对").font(.caption) }
                    if cost.unpriced == cost.total && cost.total > 0 && cost.cap == 0 {
                        Text("共 \(cost.total) 笔 · 未计价").foregroundStyle(.secondary)
                    } else {
                        Text("已占用 \(cost.money(cost.occupied)) / \(cost.cap == 0 ? "未设限" : cost.money(cost.cap))")
                            .monospacedDigit().foregroundStyle(.secondary)
                    }
                }
            }
            if !cost.allows(1) {
                FeedbackLabel("剩余额度不足以预留 \(cost.money(cost.reserve))，已暂停新拆解、执行和复核。请核对明细或调整预算。", .failure)
            }
        }
        .padding(12).workspaceGlass(in: RoundedRectangle(cornerRadius: 12))
        .sheet(isPresented: $editing) {
            CostSettings(panel: self)
        }
        .sheet(isPresented: $history) {
            CostHistory(panel: self, pendingOnly: pendingOnly)
        }
    }

    private func metric(_ label: String, _ value: String) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(label).font(.caption).foregroundStyle(.secondary)
            Text(value).monospacedDigit().textSelection(.enabled)
        }.frame(maxWidth: .infinity, alignment: .leading)
    }

    func name(_ id: String) -> String {
        id == "@split" ? "SAM 拆解与检查" : agents[id] ?? id
    }
}

private struct RateDraft: Identifiable {
    let id: String
    var input, cached, output: String

    init(id: String, rate: CostRate?) {
        self.id = id
        input = rate.map { CostAmount.string($0.input) } ?? ""
        cached = rate.map { CostAmount.string($0.cached) } ?? ""
        output = rate.map { CostAmount.string($0.output) } ?? ""
    }

    var empty: Bool { input.isEmpty && cached.isEmpty && output.isEmpty }
    var rate: CostRate? {
        guard let input = CostAmount.parse(input), let cached = CostAmount.parse(cached),
              let output = CostAmount.parse(output) else { return nil }
        return CostRate(input: input, cached: cached, output: output)
    }
}

private struct CostSettings: View {
    @Environment(\.dismiss) private var dismiss
    let panel: TaskCosts
    @State private var limited: Bool
    @State private var cap: String
    @State private var reserve: String
    @State private var currency: String
    @State private var prices: [RateDraft]
    @State private var confirming = false

    init(panel: TaskCosts) {
        self.panel = panel
        let cost = panel.cost
        _limited = State(initialValue: cost.cap > 0)
        _cap = State(initialValue: cost.cap == 0 ? "" : CostAmount.string(cost.cap))
        _reserve = State(initialValue: cost.reserve == 0 ? "" : CostAmount.string(cost.reserve))
        _currency = State(initialValue: cost.currency)
        let ids = Set(panel.agents.keys).union(cost.rates.keys).subtracting(["@split"])
        _prices = State(initialValue: (["@split"] + ids.sorted()).map { RateDraft(id: $0, rate: cost.rates[$0]) })
    }

    private var limit: Int { limited ? CostAmount.parse(cap) ?? 0 : 0 }
    private var hold: Int { limited ? CostAmount.parse(reserve) ?? 0 : 0 }
    private var rates: [String: CostRate] {
        Dictionary(uniqueKeysWithValues: prices.compactMap { price in
            price.rate.map { (price.id, $0) }
        })
    }
    private var issue: String? {
        if limited && (limit == 0 || hold == 0 || hold > limit) {
            return "金额上限和每次预留需大于 0，预留不能超过上限。"
        }
        if let invalid = prices.first(where: { !$0.empty && $0.rate == nil }) {
            return "请填写「\(panel.name(invalid.id))」的三项有效单价，或全部留空。"
        }
        return nil
    }
    private var changed: Bool {
        currency != panel.cost.currency || limit != panel.cost.cap || hold != panel.cost.reserve || rates != panel.cost.rates
    }
    private var confirmation: String {
        let summary = limited
            ? "累计上限 \(BoardCosts.money(limit, currency))，每次预留 \(BoardCosts.money(hold, currency))。"
            : "不限制金额，新任务不预留费用。"
        return "\(panel.path)\n\(summary)共设置 \(rates.count) 组单价。历史费用和已有预留保持不变。"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("预算与单价").font(.title2.bold())
            Label(panel.path, systemImage: "folder").foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
            HStack {
                Picker("项目币种", selection: $currency) {
                    Text("人民币 CNY").tag("CNY")
                    Text("美元 USD").tag("USD")
                }.frame(width: 215).disabled(panel.cost.currency_locked)
                Spacer()
                Toggle("启用项目累计金额上限", isOn: $limited)
            }
            if panel.cost.currency_locked {
                Text("已产生计价、预留或核实记录，项目币种已锁定。").font(.caption).foregroundStyle(.secondary)
            }
            if limited {
                HStack {
                    Text("累计上限")
                    TextField("金额", text: $cap).accessibilityLabel("项目累计金额上限")
                    Text("每次预留")
                    TextField("金额", text: $reserve).accessibilityLabel("每次派单预留金额")
                }
                Text("拆解、执行、复核各预留一笔，并行两项预留两笔。用量或单价缺失时保留预留，需按账单核对。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            Divider()
            Text("每百万 token 单价 · \(currency)").font(.headline)
            Text("全部留空表示未定价，三项填 0 表示按零费用估算。所有金额范围为 0 到 100 万，最多 6 位小数。")
                .font(.caption).foregroundStyle(.secondary)
            HStack {
                Text("用途 / 执行者").frame(width: 180, alignment: .leading)
                ForEach(["未命中缓存的输入", "缓存命中", "输出"], id: \.self) { title in
                    Text(title).frame(maxWidth: .infinity, alignment: .leading)
                }
            }.font(.caption).foregroundStyle(.secondary)
            ScrollView {
                VStack(spacing: 10) {
                    ForEach($prices) { $price in
                        let name = panel.name(price.id)
                        HStack {
                            Text(name).lineLimit(2).frame(width: 180, alignment: .leading).help(price.id)
                            TextField("未设置", text: $price.input).accessibilityLabel("\(name) 非缓存输入单价")
                            TextField("未设置", text: $price.cached).accessibilityLabel("\(name) 命中缓存单价")
                            TextField("未设置", text: $price.output).accessibilityLabel("\(name) 输出单价")
                        }
                    }
                }
            }
            if let issue { FeedbackLabel(issue, .failure) }
            HStack {
                Spacer()
                Button("取消") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("保存设置…") { confirming = true }
                    .disabled(!changed || issue != nil).buttonStyle(GlassButtonStyle(prominent: true))
            }
        }
        .padding(24).frame(width: 648, height: 544)
        .confirmationDialog("保存本项目费用设置？", isPresented: $confirming) {
            Button("确认保存") {
                let edit = CostEdit(action: "configure", revision: panel.revision, version: panel.cost.version,
                                    currency: currency, cap: limit, reserve: hold, rates: rates)
                dismiss()
                panel.submit(edit)
            }
            Button("返回", role: .cancel) {}
        } message: { Text(confirmation) }
    }
}

private struct CostHistory: View {
    @Environment(\.dismiss) private var dismiss
    let panel: TaskCosts
    @State private var pendingOnly: Bool
    @State private var entries: [CostRecord]
    @State private var older: Bool
    @State private var loading = false
    @State private var issue = ""
    @State private var selected: CostRecord?
    @State private var amount = ""
    @State private var confirming = false

    init(panel: TaskCosts, pendingOnly: Bool) {
        self.panel = panel
        _pendingOnly = State(initialValue: pendingOnly)
        _entries = State(initialValue: panel.cost.entries)
        _older = State(initialValue: panel.cost.older)
    }

    private var rows: [CostRecord] {
        pendingOnly ? entries.filter { $0.state == "pending" } : entries
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("费用明细 · \(panel.cost.currency)").font(.title2.bold())
                Spacer()
                Toggle("仅看待核对费用", isOn: Binding(get: { pendingOnly }, set: {
                    pendingOnly = $0
                    selected = nil
                }))
            }
            Label(panel.path, systemImage: "folder").foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
            Text("每条对应一次看板操作。输入包含缓存命中，缺失回执时仅汇总已知用量。核对时请填写供应商账单中的该笔总金额。")
                .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 10) {
                    if rows.isEmpty {
                        Text(older ? "已加载的记录中暂无匹配项，请继续载入较早的记录。" : "没有匹配的费用记录。")
                            .foregroundStyle(.secondary)
                    }
                    ForEach(rows) { entry in record(entry) }
                    if !issue.isEmpty { FeedbackLabel(issue, .failure) }
                    if older {
                        Button(loading ? "正在载入…" : "载入更早的记录") { Task { await nextPage() } }
                            .disabled(loading)
                    }
                }.padding(.horizontal, 2)
            }
            if let selected {
                Divider()
                Text("核对第 \(selected.id) 笔 · \(selected.role) · \(panel.name(selected.agent))").font(.headline)
                Text(panel.title(selected.task)).lineLimit(2)
                HStack {
                    Text("账单金额（\(panel.cost.currency)）")
                    TextField("可填 0，最多 6 位小数", text: $amount).accessibilityLabel("账单金额")
                    Button("取消核对") { self.selected = nil }
                    Button("确认金额…") { confirming = true }
                        .disabled(CostAmount.parse(amount) == nil || loading)
                        .buttonStyle(GlassButtonStyle(prominent: true))
                }
                if !amount.isEmpty && CostAmount.parse(amount) == nil {
                    FeedbackLabel("请填写 0 到 100 万之间的金额，最多保留 6 位小数。", .failure)
                }
            }
            HStack {
                Text("已载入 \(entries.count) / \(panel.cost.total) 笔").font(.caption).foregroundStyle(.secondary)
                Spacer()
                Button("关闭") { dismiss() }.keyboardShortcut(.cancelAction)
            }
        }
        .padding(24).frame(width: 648, height: 566)
        .confirmationDialog("确认核对金额？", isPresented: $confirming, presenting: selected) { row in
            Button("确认并锁定") {
                guard let value = CostAmount.parse(amount) else { return }
                let edit = CostEdit(action: "confirm", revision: panel.revision, version: panel.cost.version,
                                    id: row.id, amount: value)
                dismiss()
                panel.submit(edit)
            }
            Button("返回", role: .cancel) {}
        } message: { row in
            let previous = row.state == "unpriced" ? "未计价" : panel.cost.money(row.amount)
            Text("第 \(row.id) 笔 · \(panel.name(row.agent)) · \(row.role)\n原记录为\(previous)。按账单计入 \(panel.cost.money(CostAmount.parse(amount) ?? 0))，并结清本笔预留。确认后金额不可修改，不会触发付款。")
        }
    }

    private func record(_ entry: CostRecord) -> some View {
        let name = panel.name(entry.agent)
        let cost = panel.cost
        let date = Date(timeIntervalSince1970: entry.started)
        return VStack(alignment: .leading, spacing: 7) {
            HStack {
                Text("\(entry.role) · \(name)").font(.headline).lineLimit(1)
                Spacer()
                Text(entry.status).foregroundStyle(entry.state == "confirmed" ? Palette.success : .secondary)
                if entry.state != "unpriced" { Text(cost.money(entry.amount)).monospacedDigit() }
                if entry.canConfirm {
                    Button("核对金额") { selected = entry; amount = "" }
                        .accessibilityLabel("核对第 \(entry.id) 笔金额")
                }
            }
            Text(panel.title(entry.task)).lineLimit(2)
            let calls = entry.calls == 0 ? "暂无调用回执" : "已记录 \(entry.calls) 次调用 · \(entry.missing) 次用量缺失"
            Text("\(date.formatted(date: .abbreviated, time: .standard)) · 第 \(entry.id) 笔 · \(calls)")
                .font(.caption).foregroundStyle(.secondary)
            DisclosureGroup("用量与计价依据") {
                VStack(alignment: .leading, spacing: 5) {
                    Text("输入 \(entry.input_tokens) 个 token（命中缓存 \(entry.cached_tokens) 个） · 输出 \(entry.output_tokens) 个")
                    if let rate = entry.rate {
                        Text("每百万 token · 非缓存输入 \(cost.money(rate.input)) · 缓存命中 \(cost.money(rate.cached)) · 输出 \(cost.money(rate.output))")
                    } else {
                        Text("本次未设置单价。")
                    }
                    if let reserve = entry.reserve { Text("派单时预留 \(cost.money(reserve))") }
                    if entry.state == "pending" {
                        Text("本次缺少完整用量、对应单价或涉及不同服务，请按供应商账单核对总额。")
                    }
                    if let previous = entry.previous_amount, let stamp = entry.confirmed_at {
                        let confirmed = Date(timeIntervalSince1970: stamp)
                        Text("核对前占用 \(cost.money(previous)) · \(confirmed.formatted(date: .abbreviated, time: .standard)) 已按账单核实")
                    }
                    let elapsed = entry.elapsed_ms > 0 ? " · \(entry.elapsed_ms) 毫秒" : ""
                    Text(entry.outcomeLabel + elapsed)
                        .foregroundStyle(entry.outcomeColor)
                }.frame(maxWidth: .infinity, alignment: .leading).textSelection(.enabled)
            }.font(.callout)
        }.padding(12).workspaceGlass(in: RoundedRectangle(cornerRadius: 10), highlighted: selected?.id == entry.id)
    }

    private func nextPage() async {
        guard let cursor = entries.last?.id, !loading else { return }
        loading = true
        issue = ""
        defer { loading = false }
        do {
            let batch = try await panel.page(cursor)
            guard batch.version == panel.cost.version, batch.entries.allSatisfy({ $0.id < cursor }),
                  !batch.older || !batch.entries.isEmpty else {
                issue = "项目费用已更新。请关闭明细，刷新看板后再核对。"
                return
            }
            entries.append(contentsOf: batch.entries)
            older = batch.older
        } catch {
            issue = "载入明细失败。请检查本机服务连接，关闭明细并刷新看板后重试。"
        }
    }
}
