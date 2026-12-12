import SwiftUI

private struct MemoryPolicy: Codable, Equatable {
    var enabled: Bool
    var endpoint: String
    var flash: String
    var pro: String
    var allow_codex: Bool
    var codex: String
    var rules: String
}

private struct MemorySetup: Decodable {
    let workspace: String
    let revision: Int
    let key_hint: String
    var policy: MemoryPolicy
}

private struct MemoryUpdate: Encodable {
    let workspace: String
    let revision: Int
    let policy: MemoryPolicy
    let key: String
}

private struct MemoryCheck: Encodable {
    let workspace: String
    let revision: Int
    let sample: String
}

private struct MemoryReport: Decodable {
    let message: String
}

struct MemoryModelsView: View {
    @EnvironmentObject private var model: DesktopModel
    @State private var settings: MemorySetup?
    @State private var saved: MemoryPolicy?
    @State private var key = ""
    @State private var sample = ""
    @State private var account = ""
    @State private var message = ""
    @State private var failed = false
    @State private var operation: Task<Void, Never>?
    @State private var running = ""
    @State private var generation = UUID()

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("统一记忆管理器").font(.system(size: 28, weight: .medium))
            if let path = model.projectWorkspace?.path, !path.isEmpty {
                Label(path, systemImage: "folder").foregroundStyle(.secondary).textSelection(.enabled)
            }
            Text("设置仅对当前工作空间生效。开启后，经过敏感信息筛查的任务结果会发送到下方 DeepSeek 接口判断归属，选中的模型再生成记忆候选。候选不会自动共享。")
                .foregroundStyle(.secondary)
            if let form = Binding($settings) {
                editor(form.policy)
                    .disabled(operation != nil)
            }
            if !running.isEmpty {
                HStack {
                    ProgressView().controlSize(.small)
                    Text(running)
                    if running.contains("浏览器") {
                        Button("取消登录") { stop() }
                    }
                }
            } else if !message.isEmpty {
                FeedbackLabel(message, failed ? .failure : .success).textSelection(.enabled)
            }
            HStack {
                Button("重新读取") { load() }
                Spacer()
                Button("保存设置") { run("save") }
                    .buttonStyle(GlassButtonStyle(prominent: true))
                    .disabled(settings == nil)
            }.disabled(operation != nil || !model.connected)
        }
        .task(id: model.projectWorkspace?.revision) { load() }
        .onDisappear { stop() }
    }

    @ViewBuilder private func editor(_ form: Binding<MemoryPolicy>) -> some View {
        let changed = saved != form.wrappedValue || !key.isEmpty
        Toggle("启用模型整理", isOn: form.enabled)
        VStack(alignment: .leading, spacing: 12) {
            Text("DeepSeek · 记忆专用").font(.headline)
            TextField("完整的聊天接口地址", text: form.endpoint)
            SecureField("输入新 API Key，留空保留该接口原密钥", text: $key).privacySensitive()
            if saved?.endpoint == form.wrappedValue.endpoint {
                Text(settings?.key_hint ?? "").font(.caption).foregroundStyle(.secondary).privacySensitive()
            } else {
                Text("更换接口后需单独配置密钥。").font(.caption).foregroundStyle(.secondary)
            }
            LabeledContent("路由和日常整理") { TextField("Flash 模型名称", text: form.flash) }
            LabeledContent("深度整理") { TextField("Pro 模型名称", text: form.pro) }
            HStack {
                Button("测试 Flash") { run("flash") }
                Button("测试 Pro") { run("pro") }
            }.disabled(changed)
        }.padding().workspaceGlass(in: RoundedRectangle(cornerRadius: 12))
        VStack(alignment: .leading, spacing: 12) {
            Toggle("允许路由到本机 Codex", isOn: form.allow_codex).font(.headline)
            Text("启用后，当前工作空间的记忆整理可使用任务执行所用的本机 Codex 账号。")
                .foregroundStyle(.secondary)
            if !account.isEmpty { Text(account).privacySensitive() }
            TextField("Codex 模型名称，留空使用默认模型", text: form.codex)
            HStack {
                Button("刷新账号") { run("account") }
                Button("测试连接") { run("codex") }.disabled(changed)
            }
        }.padding().workspaceGlass(in: RoundedRectangle(cornerRadius: 12))
        VStack(alignment: .leading, spacing: 12) {
            Text("记忆模型路由规则").font(.headline)
            TextEditor(text: form.rules).frame(minHeight: 88).accessibilityLabel("记忆模型路由规则")
            TextField("输入脱敏样例，使用已保存的模型模拟分配", text: $sample)
            HStack {
                Button("模拟路由") { run("simulate") }.disabled(changed || sample.isEmpty)
                Text(changed ? "请保存后再测试。" : "模拟和连接测试会请求模型，可能产生费用。")
                    .font(.caption).foregroundStyle(.secondary)
            }
        }.padding().workspaceGlass(in: RoundedRectangle(cornerRadius: 12))
    }

    private func stop() {
        generation = UUID()
        operation?.cancel()
        operation = nil
        key = ""
        running = ""
    }

    private func load() {
        stop()
        settings = nil
        saved = nil
        account = ""
        sample = ""
        run("load")
    }

    private func run(_ action: String) {
        guard operation == nil else { return }
        let token = generation
        let base = "/memory-models"
        message = ""
        running = action == "login" ? "请在浏览器完成登录，最多等待 3 分钟。" : "正在处理…"
        operation = Task { @MainActor in
            defer {
                if generation == token { operation = nil; running = "" }
            }
            do {
                if action == "load" || action == "save" {
                    var body: Data?
                    if action == "save", let settings {
                        body = try JSONEncoder().encode(MemoryUpdate(
                            workspace: settings.workspace, revision: settings.revision,
                            policy: settings.policy, key: key.trimmingCharacters(in: .whitespacesAndNewlines)))
                    }
                    let result: MemorySetup = try await model.request(base, method: body == nil ? "GET" : "PUT", body: body)
                    guard generation == token else { return }
                    settings = result
                    saved = result.policy
                    key = ""
                    if action == "save" { message = "已保存当前工作空间的记忆设置。" }
                } else if let settings {
                    let check = MemoryCheck(workspace: settings.workspace, revision: settings.revision,
                                            sample: action == "simulate" ? sample : "")
                    let report: MemoryReport = try await model.request(
                        base + "/" + action, method: "POST", body: JSONEncoder().encode(check),
                        timeout: action == "login" ? 195 : 85)
                    guard generation == token else { return }
                    if action == "account" || action == "login" {
                        account = report.message
                        message = "已核实本机 Codex 账号。"
                    } else { message = report.message }
                }
                failed = false
            } catch {
                guard generation == token else { return }
                if action == "account" || action == "login" { account = "" }
                message = error.localizedDescription
                failed = true
            }
        }
    }
}
