import AppKit
import SwiftUI

extension DesktopModel {
    @discardableResult func selectProjectWorkspace(clear: Bool = false) async -> Bool {
        guard connected, !changingProjectWorkspace else { return false }
        projectWorkspaceError = nil
        let generation = connectionGeneration
        changingProjectWorkspace = true
        defer { if generation == connectionGeneration { changingProjectWorkspace = false } }
        if projectWorkspace == nil { await loadProjectWorkspace() }
        guard let current = projectWorkspace, generation == connectionGeneration else { return false }
        var path = ""
        if !clear {
            guard let folder = chooseDirectory(in: current.path, title: "选择 Agent 使用的项目工作区") else { return false }
            path = folder.path
        }
        guard generation == connectionGeneration else { return false }
        do {
            let data = try JSONEncoder().encode(ProjectWorkspace(path: path, revision: current.revision))
            let value: ProjectWorkspace = try await request("/project-workspace", method: "PUT", body: data)
            guard generation == connectionGeneration else { return false }
            projectWorkspace = value
            projectWorkspaceError = nil
            return true
        } catch {
            guard generation == connectionGeneration else { return false }
            let reason = error.localizedDescription
            await loadProjectWorkspace()
            if generation == connectionGeneration { projectWorkspaceError = reason }
            return false
        }
    }
}

@MainActor private func chooseDirectory(in path: String, title: String) -> URL? {
    let panel = NSOpenPanel()
    panel.title = title
    panel.prompt = "使用这个文件夹"
    panel.canChooseFiles = false
    panel.canChooseDirectories = true
    panel.allowsMultipleSelection = false
    if !path.isEmpty { panel.directoryURL = URL(fileURLWithPath: path) }
    return panel.runModal() == .OK ? panel.url : nil
}

private struct CatalogItem: Decodable, Identifiable {
    let path: String
    let root: String
    let archived: Bool
    var id: String { path }
    var isRoot: Bool { path == root }
}

private struct WorkspaceCatalog: Decodable {
    let selection: ProjectWorkspace
    let items: [CatalogItem]
    var root: String? { items.first { $0.path == selection.path }?.root }
}

private struct CatalogChange: Encodable {
    let operation: String
    let root: String
    let path: String
    let revision: Int
}

private struct ProjectDiscovery: Decodable {
    let paths: [String]
    let partial: Bool
}

struct ProjectWorkspaceView: View {
    @EnvironmentObject var model: DesktopModel
    @State private var catalog: WorkspaceCatalog?
    @State private var found: ProjectDiscovery?
    @State private var feedback: FeedbackMessage?
    @State private var toArchive: CatalogItem?

    @MainActor private func refresh(change: CatalogChange? = nil) async {
        guard model.connected, !model.changingProjectWorkspace else { return }
        let generation = model.connectionGeneration
        model.changingProjectWorkspace = true
        defer { if generation == model.connectionGeneration { model.changingProjectWorkspace = false } }
        feedback = nil
        found = nil
        do {
            if let change {
                do {
                    let updated: WorkspaceCatalog = try await model.request(
                        "/workspaces/mutate", method: "POST", body: try JSONEncoder().encode(change))
                    guard generation == model.connectionGeneration else { return }
                    accept(updated)
                    switch change.operation {
                    case "archive": feedback = FeedbackMessage("已归档，原文件和历史记录均保留。", .success)
                    case "restore": feedback = FeedbackMessage("已恢复，可以切换到该目录。", .success)
                    default: feedback = FeedbackMessage("已切换目录，下一条项目任务将使用此目录。", .success)
                    }
                    return
                } catch {
                    guard generation == model.connectionGeneration else { return }
                    feedback = FeedbackMessage(error.localizedDescription, .failure)
                }
            }
            let updated: WorkspaceCatalog = try await model.request("/workspaces")
            if generation == model.connectionGeneration { accept(updated) }
        } catch {
            if generation == model.connectionGeneration && !Task.isCancelled {
                feedback = FeedbackMessage(error.localizedDescription, .failure)
            }
        }
    }

    @MainActor private func accept(_ updated: WorkspaceCatalog) {
        guard updated.selection.revision >= (model.projectWorkspace?.revision ?? 0) else { return }
        model.projectWorkspace = updated.selection
        model.projectWorkspaceError = nil
        catalog = updated
    }

    @MainActor private func update(_ operation: String, path: String? = nil) {
        guard let catalog else { return }
        let root = catalog.root ?? ""
        let title = operation == "project" ? "选择工作空间中的子项目" : "选择工作空间根目录"
        guard let folder = path ?? chooseDirectory(in: root, title: title)?.path else { return }
        let action = CatalogChange(operation: operation, root: root, path: folder,
                                   revision: catalog.selection.revision)
        Task { await refresh(change: action) }
    }

    @MainActor private func discover() async {
        guard let catalog, !model.changingProjectWorkspace else { return }
        let generation = model.connectionGeneration
        model.changingProjectWorkspace = true
        defer { if generation == model.connectionGeneration { model.changingProjectWorkspace = false } }
        feedback = nil
        found = nil
        do {
            let result: ProjectDiscovery = try await model.request("/workspaces/discover?revision=\(catalog.selection.revision)")
            if generation == model.connectionGeneration { found = result }
        } catch {
            if generation == model.connectionGeneration { feedback = FeedbackMessage(error.localizedDescription, .failure) }
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                Text("项目工作区").font(.system(size: 28, weight: .medium))
                Spacer()
                if model.changingProjectWorkspace { ProgressView().controlSize(.small) }
                Button("刷新") { Task { await refresh() } }
                Button("添加工作空间…") { update("workspace") }
                    .buttonStyle(GlassButtonStyle(prominent: true))
                    .disabled(catalog == nil)
            }
            Text("Codex、DeepSeek Harness 和 TRAE 从选定目录处理下一条项目任务。选择目录不会授予额外的文件权限。")
                .foregroundStyle(.secondary)
            let path = model.projectWorkspace?.path ?? ""
            HStack {
                Label(path.isEmpty ? "沿用各执行端的目录" : path, systemImage: "folder")
                    .textSelection(.enabled).accessibilityLabel("当前工作区").accessibilityValue(path)
                Spacer()
                if !path.isEmpty {
                    Button("清除选择") {
                        Task {
                            feedback = nil
                            if await model.selectProjectWorkspace(clear: true) {
                                await refresh()
                                if feedback == nil { feedback = FeedbackMessage("已清除选择，已登记的目录仍然保留。", .success) }
                            }
                        }
                    }
                }
            }
            if let feedback {
                FeedbackLabel(feedback.text, feedback.tone).font(.callout)
            } else if let error = model.projectWorkspaceError {
                FeedbackLabel(error, .failure).font(.callout)
            }
            if let catalog {
                EntryBindingsView(selection: catalog.selection).id(catalog.selection.revision)
                if let root = catalog.root {
                    HStack {
                        Text("当前工作空间").font(.headline)
                        Spacer()
                        Button("添加子项目…") { update("project") }
                        Button("查找 Git 项目") { Task { await discover() } }
                    }
                    if let found { candidates(found) }
                    card(catalog, root: root)
                    ProjectMCPView(selection: catalog.selection).id(catalog.selection.revision)
                }
                ForEach(catalog.items.filter { $0.isRoot && $0.path != catalog.root }) { item in
                    card(catalog, root: item.path)
                }
            }
        }
        .buttonStyle(GlassButtonStyle())
        .disabled(!model.connected || model.changingProjectWorkspace)
        .task(id: model.connected) {
            catalog = nil
            found = nil
            feedback = nil
            if model.connected { await refresh() }
        }
        .alert("归档此目录？", isPresented: Binding(get: { toArchive != nil }, set: { if !$0 { toArchive = nil } }),
               presenting: toArchive) { item in
            Button("取消", role: .cancel) {}
            Button("归档") { update("archive", path: item.path) }
        } message: { item in
            Text("归档后可以恢复，文件保持原位。若当前选择在归档范围内，将清除选择并沿用各执行端的目录。\n\(item.path)")
        }
    }

    @ViewBuilder private func candidates(_ result: ProjectDiscovery) -> some View {
        Text(result.paths.isEmpty ? "未发现新的 Git 项目。" : "找到以下 Git 项目，请选择要添加的目录。")
        if result.partial {
            Text("部分目录未扫描，可通过「添加子项目」手动选择。").foregroundStyle(.secondary)
        }
        ForEach(result.paths, id: \.self) { path in
            HStack {
                Text(verbatim: path).font(.callout).textSelection(.enabled)
                Spacer()
                Button("添加并切换") { update("project", path: path) }
            }
        }
    }

    private func card(_ catalog: WorkspaceCatalog, root: String) -> some View {
        let archived = catalog.items.contains { $0.path == root && $0.archived }
        return VStack(alignment: .leading, spacing: 14) {
            ForEach(catalog.items.filter { $0.root == root && (!archived || $0.isRoot) }) { item in
                HStack(spacing: 10) {
                    Image(systemName: item.isRoot ? "folder.fill" : "arrow.turn.down.right")
                    VStack(alignment: .leading, spacing: 3) {
                        Text(verbatim: URL(fileURLWithPath: item.path).lastPathComponent).font(.headline)
                        Text(verbatim: item.path).font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                    }
                    Spacer()
                    if item.archived {
                        Text("已归档").foregroundStyle(.secondary)
                        Button("恢复") { update("restore", path: item.path) }
                    } else {
                        if item.path == catalog.selection.path {
                            FeedbackLabel("使用中", .success)
                        } else {
                            Button("切换") { update("switch", path: item.path) }
                        }
                        Button("归档") { toArchive = item }
                    }
                }
            }
        }.padding(16).workspaceGlass(in: RoundedRectangle(cornerRadius: 12))
    }
}

private struct ProjectMCPView: View {
    struct Access: Decodable {
        let enabled: Bool
        let version: Int
        let codex: String
        let configuration: String
    }

    struct Change: Encodable {
        let revision: Int
        let version: Int
        let enabled: Bool
    }

    let selection: ProjectWorkspace
    @EnvironmentObject var model: DesktopModel
    @State private var access: Access?
    @State private var busy = false
    @State private var feedback: FeedbackMessage?

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Label("项目记忆 · MCP", systemImage: "link").font(.headline)
                Spacer()
                if busy {
                    ProgressView().controlSize(.small)
                } else if let access {
                    Button(access.enabled ? "关闭项目授权" : "启用项目授权") {
                        Task { await load(change: Change(revision: selection.revision,
                                                       version: access.version, enabled: !access.enabled)) }
                    }
                } else {
                    Button("重试") { Task { await load() } }
                }
            }
            Text("仅允许本机接入的客户端查询此项目已确认的记忆、提交待确认的进度。切换项目后，已配置的客户端仍绑定此目录。关闭授权或归档后停止访问。")
                .font(.callout).foregroundStyle(.secondary)
            if let access, access.enabled {
                Text("请将配置合并到可信客户端的项目级 MCP 设置中。配置包含本机路径，请勿公开。客户端须主动调用工具提交进度。")
                    .font(.callout).foregroundStyle(.secondary)
                HStack {
                    Button("复制 Codex 配置") { copy(access.codex) }
                    Button("复制 JSON 配置") { copy(access.configuration) }
                }.disabled(busy)
            }
            if let feedback { FeedbackLabel(feedback.text, feedback.tone).font(.callout) }
        }
        .padding(16).workspaceGlass(in: RoundedRectangle(cornerRadius: 12))
        .task { await load() }
    }

    @MainActor private func load(change: Change? = nil) async {
        guard !busy else { return }
        busy = true
        feedback = nil
        defer { busy = false }
        do {
            if let change {
                access = try await model.request("/project-mcp", method: "POST", body: try JSONEncoder().encode(change))
                feedback = FeedbackMessage(change.enabled ? "已启用项目授权，请复制配置。" : "已关闭项目授权。", .success)
            } else {
                access = try await model.request("/project-mcp?revision=\(selection.revision)")
            }
        } catch {
            access = nil
            if !Task.isCancelled { feedback = FeedbackMessage(error.localizedDescription, .failure) }
        }
    }

    private func copy(_ text: String) {
        NSPasteboard.general.clearContents()
        feedback = NSPasteboard.general.setString(text, forType: .string)
            ? FeedbackMessage("已复制项目 MCP 配置。", .success)
            : FeedbackMessage("无法写入剪贴板，请稍后重试。", .failure)
    }
}

private struct EntryBindingsView: View {
    private struct Entry: Decodable, Identifiable {
        let entry: String
        let path: String
        let version: Int
        let suspended: Bool
        var id: String { entry }
        var title: String { entry == "feishu_dm" ? "飞书私聊" : "钉钉私聊" }
    }

    private struct Change: Encodable {
        let entry: String
        let bind: Bool
        let version: Int
        let revision: Int
    }

    let selection: ProjectWorkspace
    @EnvironmentObject var model: DesktopModel
    @State private var bindings: [Entry] = []
    @State private var feedback: FeedbackMessage?
    @State private var busy = false

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("私聊入口绑定").font(.headline)
            Text("绑定后，此入口已获准的私聊使用指定项目，不随桌面切换。聊天权限和 Agent 权限保持不变。")
                .font(.callout).foregroundStyle(.secondary)
            ForEach(bindings) { row in
                HStack {
                    Text(row.title).fontWeight(.medium)
                    if row.suspended { FeedbackLabel("已暂停", .failure) }
                    Text(row.path.isEmpty ? "跟随桌面选择" : row.path)
                        .font(.callout).lineLimit(1).truncationMode(.middle).help(row.path)
                    Spacer()
                    if !selection.path.isEmpty && (row.suspended || row.path != selection.path) {
                        Button("绑定当前项目") { Task { await load(row, bind: true) } }
                    }
                    if !row.path.isEmpty {
                        Button("解除绑定") { Task { await load(row, bind: false) } }
                    }
                }
            }
            if let feedback {
                FeedbackLabel(feedback.text, feedback.tone).font(.callout)
                if feedback.tone == .failure { Button("刷新绑定") { Task { await load() } } }
            }
        }
        .disabled(busy)
        .padding(16).workspaceGlass(in: RoundedRectangle(cornerRadius: 12))
        .task { await load() }
    }

    @MainActor private func load(_ row: Entry? = nil, bind: Bool = false) async {
        guard !busy else { return }
        busy = true
        defer { busy = false }
        feedback = nil
        do {
            if let row {
                let change = Change(entry: row.entry, bind: bind, version: row.version, revision: selection.revision)
                bindings = try await model.request("/workspace-entries", method: "POST", body: try JSONEncoder().encode(change))
                feedback = FeedbackMessage(row.title + (bind ? "已绑定当前项目。" : "已改为跟随桌面选择。"), .success)
            } else {
                bindings = try await model.request("/workspace-entries")
            }
        } catch {
            if !Task.isCancelled { feedback = FeedbackMessage(error.localizedDescription, .failure) }
        }
    }
}
