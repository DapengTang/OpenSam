import AppKit
import SwiftUI

private struct SetupForm: Codable, Equatable {
    var revision = 0
    var enabled = true
    var native = false
    var program = ""
    var directory = ""
    var profile = ""
    var model = ""
    var url = ""
    var key = ""
}

private struct SetupNotice: Decodable { let message: String; var login: String? }

struct ComponentSetupView: View {
    @EnvironmentObject private var desktop: DesktopModel
    @EnvironmentObject private var navigation: SettingsNavigation
    @State private var slot = "sam"
    @State private var form = SetupForm()
    @State private var baseline: SetupForm?
    @State private var busy = false
    @State private var status: SetupNotice?
    @State private var error: String?
    @State private var notice: String?
    @State private var pendingSlot: String?
    @State private var confirmRestart = false
    @State private var confirm = false
    var samOnly: Bool
    init(initialSlot: String = "sam", samOnly: Bool = false) {
        self.samOnly = samOnly
        _slot = State(initialValue: samOnly ? "sam" : initialSlot)
    }
    private struct Access: Decodable { let granted: Bool }
    private var helper: URL { Bundle.main.bundleURL.appendingPathComponent("Contents/Helpers/OpenSam TRAE Bridge.app") }


    private let slots = ["sam", "codex", "deepseek-harness", "trae-personal"]
    private let names = ["SAM", "Codex", "DeepSeek Harness", "TRAE 个人版"]
    private var isClient: Bool { slot == "deepseek-harness" || slot == "trae-personal" }
    private var dirty: Bool { baseline.map { $0 != form } ?? false }

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            Text(samOnly ? "DeepSeek API" : "配置引导").font(.system(size: 28, weight: .medium))
            if !desktop.connected {
                Text("连接本机服务后可读取组件配置。")
                Button("前往连接设置") { navigation.select(.connection) }
            } else {
                if !samOnly {
                    Picker("组件", selection: Binding(get: { slot }, set: { value in
                        if dirty { pendingSlot = value; confirm = true } else { slot = value }
                    })) {
                        ForEach(slots.indices, id: \.self) { i in Text(names[i]).tag(slots[i]) }
                    }.pickerStyle(.segmented).disabled(busy)
                }
                if baseline != nil {
                    VStack(alignment: .leading, spacing: 12) {
                        HStack {
                            Text(slot == "sam" ? "SAM · 模型接口" : names[slots.firstIndex(of: slot) ?? 0]).font(.headline)
                            Spacer()
                            Toggle("启用", isOn: $form.enabled)
                        }
                        if let status, !dirty { Text(status.message).font(.callout).foregroundStyle(.secondary) }
                        if !dirty, let baseline {
                            let endpoint = "/component-setup/" + slot + "/identity?revision=" + String(baseline.revision)
                            SetupIdentityView(endpoint: endpoint).id(endpoint)
                        }
                        if isClient {
                            Picker("接入方式", selection: $form.native) {
                                Text("本机客户端").tag(true)
                                Text("兼容 HTTP 接口").tag(false)
                            }.pickerStyle(.radioGroup).horizontalRadioGroupLayout()
                        }
                        if slot == "sam" || (isClient && !form.native) {
                            field("请求地址", "完整的 Chat Completions 地址", $form.url)
                            if slot == "sam" { field("接待模型", "模型 ID", $form.profile) }
                            field(slot == "sam" ? "推理模型" : "模型", "模型 ID", $form.model)
                            VStack(alignment: .leading) {
                                Text("API Key").font(.caption)
                                SecureField("留空沿用这个接口已保存的凭据", text: $form.key).privacySensitive()
                            }
                        } else {
                            pathField(slot == "codex" ? "Codex CLI" : "客户端", $form.program, folder: false)
                            if slot == "codex" || slot == "trae-personal" {
                                pathField(slot == "codex" ? "Codex 账号目录" : "TRAE 用户数据目录", $form.directory, folder: true)
                            }
                            if slot == "codex" {
                                field("Codex 模型", "留空沿用 CLI 默认模型", $form.model)
                                if let login = status?.login, !dirty {
                                    Button("复制终端登录命令") {
                                        NSPasteboard.general.clearContents()
                                        NSPasteboard.general.setString(login, forType: .string)
                                        notice = "请在终端运行已复制的命令，登录后回到这里检测连接。"
                                    }
                                }
                            }
                            if slot == "deepseek-harness" { field("CLI profile", "headless", $form.profile) }
                            if isClient {
                                Button("打开客户端登录") { openClient() }
                            }
                            if slot == "trae-personal" {
                                Text("检测和派单会在所选项目中登记 TRAE Hooks。请在 TRAE 的 Agent 窗口打开该项目，并允许桌面助手使用辅助功能。")
                                    .font(.callout).foregroundStyle(.secondary)
                                Button("重新检查权限") { Task { await checkAccess() } }
                                Button("在 Finder 中显示助手") { NSWorkspace.shared.activateFileViewerSelecting([helper]) }
                                Button("授权桌面助手…") {
                                    NSWorkspace.shared.open(helper)
                                }
                            }
                        }
                        HStack {
                            if dirty {
                                Button(form.enabled ? "保存并检测连接" : "保存配置") {
                                    Task { await save(checkAfter: form.enabled) }
                                }.buttonStyle(.borderedProminent)
                                if form.enabled { Button("仅保存配置") { Task { await save() } } }
                            }
                            if !dirty { Button("检测已保存的连接") { Task { await check() } }.buttonStyle(.borderedProminent).disabled(!form.enabled) }
                        }
                    }.textFieldStyle(.roundedBorder).disabled(busy)
                } else if !busy {
                    Button("重新读取配置") { Task { await load() } }
                }
                if !samOnly {
                    Divider()
                    RestartCheckView(busy: busy || desktop.restartingControl)
                    Button("检查并重启本机服务…") { confirmRestart = true }
                        .disabled(busy || dirty || desktop.restartingControl || desktop.controlling || desktop.hasActiveWork)
                        .confirmationDialog("重启时会暂时断开消息接收，确认继续？", isPresented: $confirmRestart) {
                            Button("重启本机服务") { Task { await desktop.restartControl() } }
                            Button("取消", role: .cancel) {}
                        }
                }
                if busy { ProgressView().controlSize(.small) }
                if let notice { Label(notice, systemImage: "checkmark.circle").foregroundStyle(.green) }
                if let error { Label(error, systemImage: "exclamationmark.circle").foregroundStyle(.red).textSelection(.enabled) }
            }
            if !samOnly, let result = desktop.restartResult {
                FeedbackLabel(result.text, result.tone)
            }
        }.frame(maxWidth: .infinity, alignment: .leading)
        .disabled(desktop.restartingControl)
        .task(id: slot + String(desktop.connected)) { if desktop.connected { await load() } }
        .onChange(of: dirty) { modified in
            navigation.hasUnsavedChanges = modified
            if modified { notice = nil; error = nil }
        }
        .onChange(of: navigation.requested) { if $0 != nil { confirm = true } }
        .confirmationDialog("放弃未保存的配置？", isPresented: $confirm) {
            Button("放弃更改", role: .destructive) {
                if let next = pendingSlot { pendingSlot = nil; slot = next }
                else { navigation.finishNavigation() }
            }
            Button("继续编辑", role: .cancel) { pendingSlot = nil; navigation.cancelNavigation() }
        }
        .onDisappear { form.key = ""; navigation.hasUnsavedChanges = false }
    }

    private func field(_ label: String, _ prompt: String, _ value: Binding<String>) -> some View {
        VStack(alignment: .leading) { Text(label).font(.caption); TextField(prompt, text: value) }
    }

    private func pathField(_ label: String, _ value: Binding<String>, folder: Bool) -> some View {
        HStack(alignment: .bottom) {
            field(label, "留空使用本机默认值", value)
            Button("选择…") {
                let panel = NSOpenPanel()
                panel.canChooseDirectories = folder
                panel.canChooseFiles = !folder
                if panel.runModal() == .OK, let url = panel.url { value.wrappedValue = url.path }
            }
        }
    }

    private func openClient() {
        let bundles = slot == "deepseek-harness" ? ["com.deepseek.dsh", "ai.deepseek.dsh.desktop.next"] : ["cn.trae.app"]
        let url = form.program.isEmpty
            ? bundles.compactMap { NSWorkspace.shared.urlForApplication(withBundleIdentifier: $0) }.first
            : URL(fileURLWithPath: form.program)
        if let url, let id = Bundle(url: url)?.bundleIdentifier, bundles.contains(id) { NSWorkspace.shared.open(url) }
        else { error = "请选择已安装的客户端。" }
    }

    @MainActor private func checkAccess() async {
        busy = true; error = nil; notice = nil
        defer { busy = false }
        do {
            let state: Access = try await desktop.request("/component-setup/trae-personal/access")
            if state.granted { notice = "当前桌面助手已获辅助功能授权。" }
            else { error = "当前桌面助手尚未获授权。若同名开关已开启，请在 Finder 中定位当前助手，再到辅助功能设置重新添加。" }
        } catch { self.error = error.localizedDescription }
    }

    @MainActor private func load() async {
        let target = slot
        busy = true; baseline = nil; status = nil; form = SetupForm(); error = nil; notice = nil
        defer { if target == slot { busy = false } }
        do {
            let result: SetupForm = try await desktop.request("/component-setup/" + target)
            guard target == slot, !Task.isCancelled else { return }
            form = result; baseline = result
            let info: SetupNotice? = try? await desktop.request("/component-setup/" + target + "/availability")
            if target == slot { status = info }
        } catch { if !Task.isCancelled && target == slot { self.error = error.localizedDescription } }
    }

    @MainActor private func save(checkAfter: Bool = false) async {
        busy = true; navigation.editingBusy = true; error = nil; notice = nil
        defer { busy = false; navigation.editingBusy = false }
        do {
            let data = try JSONEncoder().encode(form)
            let result: SetupForm = try await desktop.request("/component-setup/" + slot, method: "PUT", body: data)
            form = result; baseline = result; notice = "配置已保存"
            status = try? await desktop.request("/component-setup/" + slot + "/availability")
            try? await desktop.loadDesktopAgents()
            if checkAfter { await check(saved: true) }
        } catch { self.error = error.localizedDescription }
    }

    @MainActor private func check(saved: Bool = false) async {
        busy = true; navigation.editingBusy = true; notice = saved ? "配置已保存" : nil; error = nil
        defer { busy = false; navigation.editingBusy = false }
        do {
            let result: SetupNotice = try await desktop.request("/component-setup/" + slot + "/check", method: "POST", timeout: 150)
            notice = saved ? "配置已保存，" + result.message : result.message
        } catch { self.error = error.localizedDescription }
    }
}
