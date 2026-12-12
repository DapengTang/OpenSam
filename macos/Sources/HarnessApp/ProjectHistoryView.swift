import SwiftUI

private struct ProjectTurn: Decodable, Identifiable {
    let id: Int
    let created_at: Double
    let platform, state, agent, question, answer: String

    var channel: String {
        ["desktop": "本机", "feishu": "飞书", "dingtalk": "钉钉", "weixin": "微信"][platform] ?? "其他入口"
    }
    var status: String {
        ["completed": "已完成", "running": "处理中", "interrupted": "已中断", "failed": "执行失败"][state] ?? "待核对"
    }
}

private struct ProjectTurnPage: Decodable {
    let revision: Int
    let items: [ProjectTurn]
    let has_more: Bool
}

private struct HistoryRequest: Encodable {
    let revision, before: Int
    let query: String
}

@MainActor
struct ProjectHistoryView: View {
    @EnvironmentObject private var model: DesktopModel
    @Environment(\.dismiss) private var dismiss
    @State private var query = ""
    @State private var rows: [ProjectTurn] = []
    @State private var more = false
    @State private var busy = false
    @State private var error = ""
    @State private var request = UUID()

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Text("本项目对话").font(.title2.bold())
                Spacer()
                Button("刷新") { Task { await load() } }.disabled(busy)
                Button("完成") { dismiss() }.keyboardShortcut(.cancelAction)
            }
            Label(model.projectWorkspace?.path ?? "", systemImage: "folder")
                .lineLimit(1).truncationMode(.middle).foregroundStyle(.secondary)
            GlassTextField(prompt: "搜索本项目的提问和回复", text: $query, icon: "magnifyingglass")
            Text("按提问时的项目显示，旧版未标记项目的消息仍可在对话记录中查看。")
                .font(.callout).foregroundStyle(.secondary)
            if !error.isEmpty { FeedbackLabel(error, .failure) }
            if busy { ProgressView().controlSize(.small) }
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 12) {
                    if rows.isEmpty && !busy && error.isEmpty {
                        Text(query.isEmpty ? "这个项目还没有问答记录。" : "本项目没有匹配的问答。")
                            .foregroundStyle(.secondary).padding(.top, 24)
                    }
                    ForEach(rows) { row in
                        VStack(alignment: .leading, spacing: 8) {
                            HStack {
                                Text(row.channel)
                                if !row.agent.isEmpty { Text(row.agent).lineLimit(1) }
                                Spacer()
                                Text(Date(timeIntervalSince1970: row.created_at), format: .dateTime.month().day().hour().minute())
                                Text(row.status).foregroundStyle(row.state == "completed" ? Color.green :
                                    (["failed", "interrupted"].contains(row.state) ? Color.red : Color.secondary))
                            }.font(.caption).foregroundStyle(.secondary)
                            Text(verbatim: row.question.isEmpty ? "〔非文字消息〕" : row.question)
                                .fontWeight(.medium).textSelection(.enabled)
                            if !row.answer.isEmpty {
                                Divider()
                                Text(verbatim: row.answer).textSelection(.enabled)
                            }
                        }
                        .padding(14).frame(maxWidth: .infinity, alignment: .leading)
                        .workspaceGlass(in: RoundedRectangle(cornerRadius: 12))
                    }
                    if more {
                        Button("显示更早的问答") { Task { await load(older: true) } }
                            .disabled(busy).frame(maxWidth: .infinity)
                    }
                }
            }
        }
        .padding(24).frame(width: 660, height: 580)
        .task(id: query) { await load(debounce: !query.isEmpty) }
        .onChange(of: model.projectWorkspace?.revision) { _ in dismiss() }
        .onChange(of: model.connectionGeneration) { _ in dismiss() }
        .onChange(of: model.connected) { if !$0 { dismiss() } }
    }

    private func load(older: Bool = false, debounce: Bool = false) async {
        guard let project = model.projectWorkspace, !project.path.isEmpty else { dismiss(); return }
        let key = UUID()
        request = key
        busy = true
        error = ""
        defer { if request == key { busy = false } }
        if !older { rows = []; more = false }
        guard query.utf8.count <= 800, query.unicodeScalars.count <= 200 else {
            error = "搜索内容过长，请缩短到 200 字以内。"
            return
        }
        let payload = HistoryRequest(revision: project.revision, before: rows.last?.id ?? 0, query: query)
        do {
            if debounce { try await Task.sleep(nanoseconds: 250_000_000) }
            let page: ProjectTurnPage = try await model.request(
                "/project-history", method: "POST", body: JSONEncoder().encode(payload))
            guard !Task.isCancelled, request == key, query == payload.query,
                  model.projectWorkspace?.revision == page.revision else { return }
            rows.append(contentsOf: page.items)
            more = page.has_more
        } catch {
            guard request == key, !Task.isCancelled, !DesktopNotice.isCancelled(error) else { return }
            self.error = DesktopNotice.failure(.list, error).detail
        }
    }
}
