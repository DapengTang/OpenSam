import SwiftUI

struct RestartCheck: Decodable {
    let project, selection: String
    let suspended, blockers: [String]
    let projects, messages, tasks, notes, unknown, recovered, pending, memory_errors: Int

    func differences(from old: Self) -> [String] {
        var changes: [String] = []
        if selection != old.selection || project != old.project { changes.append("项目或私聊绑定发生变化") }
        for (name, before, after) in [("聊天消息", old.messages, messages), ("任务", old.tasks, tasks), ("项目记忆", old.notes, notes)] {
            if before != after { changes.append("\(name)从 \(before) 条变为 \(after) 条") }
        }
        return changes
    }
}

struct RestartCheckView: View {
    @EnvironmentObject private var model: DesktopModel
    let busy: Bool
    @State private var report: RestartCheck?
    @State private var failure = ""
    @State private var loading = false
    @State private var current = UUID()

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text("本机部署检查").font(.headline)
                Spacer()
                if loading { ProgressView().controlSize(.small) }
                Button("重新检查") { Task { await refresh() } }.disabled(loading || busy || !model.connected)
            }
            if !failure.isEmpty { FeedbackLabel(failure, .failure) }
            if model.connected, let report {
                switch report.project {
                case "empty": FeedbackLabel("尚未选择项目。请先在页面上方选择工作目录。", .neutral)
                case "ready": FeedbackLabel("当前项目目录可读取。", .success)
                default: FeedbackLabel("当前目录不可用。请在「项目工作区」核对目录和访问权限。", .failure)
                }
                if !report.suspended.isEmpty {
                    let entries = report.suspended.map { $0 == "feishu_dm" ? "飞书" : "钉钉" }.joined(separator: "、")
                    FeedbackLabel("\(entries)私聊绑定已暂停，请在「项目工作区」重新绑定。", .failure)
                }
                Text("本机共登记 \(report.projects) 个目录 · \(report.messages) 条消息 · \(report.tasks) 项任务 · \(report.notes) 条项目记忆")
                    .foregroundStyle(.secondary)
                ForEach(report.blockers, id: \.self) { reason in FeedbackLabel(reason, .neutral) }
                if report.unknown > 0 {
                    FeedbackLabel("\(report.unknown) 项任务缺少明确回执。请在「需求与任务」核对执行记录，避免重复派单。", .failure)
                }
                if report.recovered > 0 {
                    FeedbackLabel("\(report.recovered) 项任务已从本地回执恢复结果，请核对后验收。", .success)
                }
                if report.pending > 0 { FeedbackLabel("\(report.pending) 笔费用待核对，请在项目费用明细对照账单。", .neutral) }
                if report.memory_errors > 0 { FeedbackLabel("\(report.memory_errors) 条记忆整理失败记录，请核对记忆模型和连接。", .failure) }
            }
            if model.connected, model.bridgeError == nil, let services = model.bridge.services, !services.isEmpty {
                let failed = services.filter { $0.state == "failed" }
                Text("本机服务已就绪 \(services.filter { $0.state == "ready" }.count)/\(services.count) · 账号和模型连接请在各组件单独核对。")
                ForEach(failed) { service in
                    FeedbackLabel("\(service.name) 启动失败，请在「服务管理」查看原因。", .failure)
                }
                if !failed.isEmpty {
                    Button("重试启动失败的服务") { Task { await model.retryFailedServices() } }
                        .disabled(model.controlling || busy)
                }
            } else if model.bridgeError != nil {
                FeedbackLabel("暂时读不到服务状态，请在「服务管理」重新检查。", .failure)
            }
        }
        .font(.callout)
        .task(id: model.connected) { await refresh() }
    }

    @MainActor private func refresh() async {
        let id = UUID()
        current = id
        failure = ""
        report = nil
        loading = model.connected
        guard model.connected else { return }
        defer { if current == id { loading = false } }
        do {
            let value: RestartCheck = try await model.request("/restart-check")
            if current == id && !Task.isCancelled { report = value }
        } catch {
            if current == id && !Task.isCancelled {
                failure = "无法读取部署检查结果，请核对内置服务连接后重新检查。"
            }
        }
    }
}
