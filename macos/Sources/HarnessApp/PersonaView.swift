import SwiftUI

private struct PersonaProfile: Codable {
    var identity = "", style = "", length = "简短", context = "", decision = ""
    var personal = "", activity = "适中", dispatch = "", facts = "", project = "", business = ""
    var agents: [String: String] = [:]
}

private struct PersonaState: Decodable {
    let revision: Int
    let profile, defaults: PersonaProfile
    let versions: [Int]
    let names: [String: String]
}

private struct PersonaEdit: Encodable {
    let revision: Int
    let profile: PersonaProfile
}

private struct PersonaTrial: Encodable {
    let profile: PersonaProfile
    let scene, history, question: String
}

@MainActor
struct PersonaView: View {
    @EnvironmentObject private var model: DesktopModel
    @State private var current: PersonaState?
    @State private var draft = PersonaProfile()
    @State private var busy = false
    @State private var scene = "普通对话"
    @State private var history = ""
    @State private var question = ""
    @State private var preview = ""
    @State private var notice = ""
    @State private var error = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("提示词与人格").font(.system(size: 26, weight: .bold))
            Text("本机所有工作空间共用，保存后下一轮生效。请勿填写凭据或私人资料。偏好不会增加工具或数据权限。")
                .foregroundStyle(.secondary)
            if let current {
                versionBar(current)
                writing(current)
                agents(current)
                trialPanel(current)
            }
            HStack {
                Button("重新载入") { Task { await update() } }
                if busy { ProgressView().controlSize(.small) }
                if !notice.isEmpty { Text(notice).foregroundStyle(.green) }
                if !error.isEmpty { Text(error).foregroundStyle(.red) }
            }
        }
        .disabled(busy)
        .task { await update() }
    }

    @ViewBuilder private func versionBar(_ current: PersonaState) -> some View {
        HStack {
            Text("版本 \(current.revision)")
            Menu("载入历史草稿") {
                ForEach(current.versions, id: \.self) { id in
                    Button("版本 \(id)") { Task { await update(version: id) } }
                }
            }.fixedSize().disabled(current.versions.isEmpty)
            Button("恢复默认草稿") {
                draft = current.defaults
                notice = "已载入默认草稿，保存后生效。"
                error = ""
                preview = ""
            }
            Spacer()
            Button("保存新版本") { Task { await update(save: true) } }
                .buttonStyle(GlassButtonStyle(prominent: true))
        }
    }

    @ViewBuilder private func writing(_ current: PersonaState) -> some View {
        field("身份与性格", $draft.identity)
        field("表达风格", $draft.style)
        Picker("回复篇幅", selection: $draft.length) {
            ForEach(["简短", "适中", "详细"], id: \.self) { Text($0) }
        }.pickerStyle(.segmented)
        field("对话理解", $draft.context)
        field("回复与追问", $draft.decision)
        field("代本人回复", $draft.personal)
        Picker("群聊积极程度", selection: $draft.activity) {
            ForEach(["克制", "适中", "积极"], id: \.self) { Text($0) }
        }.pickerStyle(.segmented)
        field("事实核验", $draft.facts)
        field("项目咨询", $draft.project)
        field("任务调度", $draft.dispatch)
        field("自定义业务规则", $draft.business)
    }

    @ViewBuilder private func agents(_ current: PersonaState) -> some View {
        DisclosureGroup("Agent 执行提示词") {
            Text("在「Agent」中维护擅长的任务。这里补充 Codex、DeepSeek Harness、TRAE 和 HTTP Agent 的执行偏好。").foregroundStyle(.secondary)
            ForEach(current.names.keys.sorted(), id: \.self) { id in
                field(current.names[id] ?? id, Binding(get: { draft.agents[id] ?? "" }, set: { draft.agents[id] = $0 }))
            }
        }
    }

    @ViewBuilder private func trialPanel(_ current: PersonaState) -> some View {
        Divider()
        Text("模拟对话").font(.headline)
        Text("将当前场景的草稿和示例发给已配置的 DeepSeek，可能产生用量。不会读取真实历史、调用工具或发送到聊天。")
            .foregroundStyle(.secondary)
        Picker("场景", selection: $scene) {
            ForEach(["普通对话", "群聊", "代本人回复"], id: \.self) { Text($0) }
        }
        field("模拟历史（可选）", $history)
        field("当前消息", $question)
        Button("试用草稿") { Task { await simulate() } }
            .disabled(question.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
        if !preview.isEmpty { Text(preview).textSelection(.enabled) }
    }

    private func field(_ title: String, _ value: Binding<String>) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            Text(title).font(.headline)
            TextField("可选", text: value, axis: .vertical).lineLimit(1...6).textFieldStyle(.roundedBorder)
        }
    }

    private func update(save: Bool = false, version: Int? = nil) async {
        busy = true
        error = ""
        notice = ""
        preview = ""
        defer { busy = false }
        do {
            let result: PersonaState
            if save, let current {
                let body = PersonaEdit(revision: current.revision, profile: draft)
                result = try await model.request("/persona", method: "PUT", body: JSONEncoder().encode(body))
                notice = "已保存，下一轮生效。"
            } else if let version {
                result = try await model.request("/persona?revision=\(version)")
                notice = "已载入版本 \(version) 的草稿，保存后生效。"
            } else {
                result = try await model.request("/persona")
            }
            if version == nil { current = result }
            draft = result.profile
        } catch is CancellationError {
        } catch { self.error = "设置未更新，请检查输入或重新载入。\(error.localizedDescription)" }
    }

    private func simulate() async {
        struct Result: Decodable { let text: String }
        busy = true
        error = ""
        notice = ""
        preview = ""
        defer { busy = false }
        do {
            let trial = PersonaTrial(profile: draft, scene: scene, history: history, question: question)
            let result: Result = try await model.request("/persona/preview", method: "POST",
                body: JSONEncoder().encode(trial), timeout: 36)
            preview = result.text
        } catch is CancellationError {
        } catch { self.error = "模拟未完成，请检查 DeepSeek 连接和输入。\(error.localizedDescription)" }
    }
}
