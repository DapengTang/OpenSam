import SwiftUI

private struct GroupOptions: Codable {
    var workspace: String
    var revision: Int
    var platform: String
    var chat: String
    var enabled: Bool
    var messages: Int
    var minutes: Int
    var semantic: Bool
    var recall: Bool
    var model: String
}

@MainActor
struct GroupContextView: View {
    @EnvironmentObject private var model: DesktopModel
    @State private var platform = "dingtalk"
    private struct Room: Decodable, Identifiable { let id: String; let name: String }
    private struct Preview: Decodable { let result: String }
    @State private var rooms: [Room] = []
    @State private var preview = ""
    @State private var confirmClear = false
    @State private var chat = ""
    @State private var options: GroupOptions?
    @State private var busy = false
    @State private var error = ""
    @State private var saved = false

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            Text("群聊上下文").font(.largeTitle.bold())
            Label(model.projectWorkspace?.path ?? "请先选择工作空间", systemImage: "folder")
            Text("只使用当前工作空间中机器人收到并成功回复的群聊文本。个人记忆、待办和任务授权仍按成员隔离。")
                .foregroundStyle(.secondary)
            HStack {
                Picker("平台", selection: $platform) {
                    Text("飞书").tag("feishu")
                    Text("钉钉").tag("dingtalk")
                }.fixedSize()
                Menu("选择群") {
                    Button("平台默认设置") { chat = "" }
                    ForEach(rooms) { room in
                        Button(room.name.isEmpty ? room.id : room.name) { chat = room.id }
                    }
                }.fixedSize()
                TextField("群 ID，留空设置平台默认值", text: $chat)
                Button("载入设置") { Task { await update() } }
            }
            if let room = rooms.first(where: { $0.id == normalized }) {
                Text(room.name).font(.headline)
            }
            if let draft = options, draft.platform == platform, draft.chat == normalized {
                editor(draft)
            } else if !busy {
                Text("请载入对应范围的设置后再编辑。").foregroundStyle(.secondary)
            }
            if busy { ProgressView().controlSize(.small) }
            if !error.isEmpty { FeedbackLabel(error, .failure) }
            if saved { FeedbackLabel("已保存，下条消息起生效。", .success) }
        }
        .disabled(busy)
        .onChange(of: platform) { _ in chat = ""; rooms = []; options = nil }
        .onChange(of: chat) { _ in saved = false; preview = ""; error = ""; options = nil }
        .task(id: platform + "|" + (model.projectWorkspace?.path ?? "") + "|" + chat) {
            if rooms.isEmpty {
                rooms = (try? await model.request("/group-context/groups?platform=" + platform) as [Room]) ?? []
            }
            if !Task.isCancelled && (normalized.isEmpty || rooms.contains(where: { $0.id == normalized })) {
                await update()
            }
        }
    }

    private var normalized: String { chat.trimmingCharacters(in: .whitespacesAndNewlines) }

    private func field<T>(_ path: WritableKeyPath<GroupOptions,T>, _ value: GroupOptions) -> Binding<T> {
        Binding(get: { (options ?? value)[keyPath: path] }, set: {
            options?[keyPath: path] = $0
            saved = false
            preview = ""
        })
    }

    @ViewBuilder private func editor(_ value: GroupOptions) -> some View {
        Divider()
        Text(value.chat.isEmpty ? "平台默认设置" : (value.revision <= 0 ? "当前继承平台设置，保存后本群单独生效" : "本群独立设置")).font(.headline)
        Toggle("允许跨成员接续公开话题", isOn: field(\.enabled, value))
        if value.enabled {
            Stepper("最近最多 \(value.messages) 条消息", value: field(\.messages, value), in: 2...20, step: 2)
            Stepper("回看最近 \(value.minutes) 分钟", value: field(\.minutes, value), in: 1...1440)
            Toggle("在窗口内找回较早的话题", isOn: field(\.recall, value))
            Toggle("多个话题难以区分时使用模型判断", isOn: field(\.semantic, value))
            if value.semantic {
                Picker("判断模型", selection: field(\.model, value)) {
                    Text("DeepSeek Flash").tag("deepseek-flash")
                    Text("DeepSeek V4 Pro").tag("deepseek-v4-pro")
                }
                Text("仅在入口允许时调用，可能产生费用。无法确定话题时将追问。").font(.caption)
            }
        }
        Label("群聊脱敏和个人记忆隔离始终开启。此设置不会扩大群准入范围。", systemImage: "lock")
            .foregroundStyle(.secondary)
        HStack {
            Button("保存设置") { Task { await update(value) } }
            .buttonStyle(GlassButtonStyle(prominent: true))
            Button("模拟接话") { Task { await update(value, action: "simulate") } }
            if !value.chat.isEmpty && value.revision > 0 {
                Button("恢复继承") { Task { await update(value, action: "inherit") } }
            }
            Button("清空公开窗口") { confirmClear = true }
        }
        .disabled(value.workspace.isEmpty)
        .confirmationDialog(value.chat.isEmpty ? "清空本平台所有群的公开窗口？" : "清空本群公开窗口？",
                            isPresented: $confirmClear, titleVisibility: .visible) {
            Button("清空", role: .destructive) { Task { await update(value, action: "clear") } }
        } message: { Text("保留原始聊天记录和已保存的设置。") }
        Text("模拟使用虚构的笑话和诗歌，不调用模型，不发送群消息。").font(.caption)
        if !preview.isEmpty { Text(preview) }
    }

    private func update(_ value: GroupOptions? = nil, action: String = "save") async {
        busy = true
        preview = ""
        error = ""
        saved = false
        defer { busy = false }
        do {
            if let value {
                if action == "simulate" {
                    let result: Preview = try await model.request("/group-context/simulate", method: "POST",
                        body: JSONEncoder().encode(value), timeout: 12)
                    preview = result.result
                    return
                }
                let path = action == "save" ? "/group-context" : "/group-context/" + action
                options = try await model.request(path, method: action == "save" ? "PUT" : "POST",
                    body: JSONEncoder().encode(value), timeout: 12) as GroupOptions
                if action == "clear" { preview = "公开窗口已清空。" } else { saved = true }
            } else {
                let key = normalized.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? ""
                options = try await model.request("/group-context?platform=\(platform)&chat=\(key)") as GroupOptions
            }
        } catch is CancellationError {
        } catch {
            self.error = "群聊设置未更新，请检查本机服务和工作空间后重新载入。\(error.localizedDescription)"
        }
    }
}
