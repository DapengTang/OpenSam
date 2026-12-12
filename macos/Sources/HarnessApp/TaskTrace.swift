import SwiftUI

private struct TraceEvent: Decodable, Identifiable {
    let task, agent, label, hint: String
    let version: Int
    let at: TimeInterval
    let cost: CostRecord?
    let route, memory: String?
    var id: String { cost.map { "fee-\($0.id)" } ?? "step-\(task)-\(version)" }
}

private struct TracePage: Decodable {
    let stamp, currency, origin: String
    let tasks, attempts, calls, confirmed, estimated, held, pending, unpriced: Int
    let events: [TraceEvent]
    let older: Bool

    func money(_ amount: Int) -> String { BoardCosts.money(amount, currency) }
}

struct TaskTrace: View {
    @EnvironmentObject private var model: DesktopModel
    let revision: Int
    let root: String
    let hasChildren: Bool
    let taskName: (String) -> String
    let agentName: (String) -> String
    @State private var expanded = false
    @State private var children = true
    @State private var page: TracePage?
    @State private var events: [TraceEvent] = []
    @State private var loading = false
    @State private var failure = ""
    @State private var request = UUID()

    var body: some View {
        DisclosureGroup("执行记录与费用", isExpanded: $expanded) {
            if expanded {
                VStack(alignment: .leading, spacing: 9) {
                    HStack {
                        if hasChildren {
                            Toggle("包含下级任务", isOn: $children)
                        }
                        Spacer()
                        if loading { ProgressView().controlSize(.small) }
                        Button("刷新记录") { Task { await load() } }.disabled(loading)
                    }
                    if !failure.isEmpty { FeedbackLabel(failure, .failure) }
                    if let page {
                        Text("需求来源 · \(page.origin)").font(.callout)
                        Text("\(page.tasks) 项任务 · \(page.attempts) 笔费用记录 · 已记录 \(page.calls) 次模型调用")
                            .font(.callout.weight(.medium))
                        Text("已核实 \(page.money(page.confirmed))　估算 \(page.money(page.estimated))　占用 \(page.money(page.held))")
                            .monospacedDigit()
                        Text("待核对 \(page.pending) 笔 · 未计价 \(page.unpriced) 笔。缺少用量时无法确定实际费用，请以账单为准。")
                            .font(.caption).foregroundStyle(.secondary)
                        if events.isEmpty {
                            Text("暂无历史流水。").foregroundStyle(.secondary)
                        } else {
                            ScrollView {
                                LazyVStack(alignment: .leading, spacing: 10) {
                                    ForEach(events) { event in
                                        row(event, page)
                                        Divider()
                                    }
                                    if page.older {
                                        Button("加载更早的记录") { Task { await load(more: true) } }.disabled(loading)
                                    }
                                }
                            }.frame(height: min(320, CGFloat(events.count) * 105))
                        }
                    }
                }
                .padding(.vertical, 6)
                .task(id: children) { await load() }
            }
        }
    }

    private func row(_ event: TraceEvent, _ page: TracePage) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                Text(Date(timeIntervalSince1970: event.at), format: .dateTime.month().day().hour().minute().second())
                    .foregroundStyle(.secondary).monospacedDigit()
                Text(event.agent == "@split" ? "SAM" : agentName(event.agent)).fontWeight(.medium)
                Text(event.task == root ? "本任务" : taskName(event.task)).lineLimit(1)
                Spacer()
                Text("第 \(event.version) 版").foregroundStyle(.secondary)
            }
            if let fee = event.cost {
                if let route = event.route, let memory = event.memory {
                    Text("\(route) · 记忆处理：\(memory)").foregroundStyle(.secondary)
                }
                Text("#\(fee.id) · \(fee.role) · \(fee.outcomeLabel)").foregroundStyle(fee.outcomeColor)
                Text("\(fee.status) \(page.money(fee.amount)) · \(fee.calls) 次调用 · 输入 \(fee.input_tokens)（缓存 \(fee.cached_tokens)）· 输出 \(fee.output_tokens) · \(fee.elapsed_ms) 毫秒")
                    .foregroundStyle(.secondary).monospacedDigit()
                if let previous = fee.previous_amount {
                    Text("核账前金额 \(page.money(previous))").foregroundStyle(.secondary)
                }
                if fee.missing > 0 || fee.calls == 0 {
                    Text("用量记录不完整，请在项目费用明细核对。").foregroundStyle(.secondary)
                }
                if !event.hint.isEmpty { FeedbackLabel(event.hint, .failure) }
            } else {
                Text(event.label)
            }
        }.font(.caption).textSelection(.enabled)
    }

    @MainActor private func load(more: Bool = false) async {
        let id = UUID()
        request = id
        failure = ""
        loading = true
        defer { if request == id { loading = false } }
        if !more { events = []; page = nil }
        let cursor = more ? "&offset=\(events.count)&stamp=\(page?.stamp ?? "")" : ""
        do {
            let next: TracePage = try await model.request("/work-board/trace?revision=\(revision)&task=\(root)&children=\(children)\(cursor)")
            guard request == id, !Task.isCancelled else { return }
            events.append(contentsOf: next.events)
            page = next
        } catch {
            guard request == id, !Task.isCancelled else { return }
            events = []
            page = nil
            failure = "执行记录读取失败。请刷新任务看板，再展开查看最新记录。"
        }
    }
}
