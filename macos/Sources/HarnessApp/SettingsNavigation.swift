import Foundation
import Combine

enum SettingsPage: String, CaseIterable, Identifiable {
    case chat, appearance, permissions, connection, projectWorkspace, samPolicy, dingInbox, persona, groupContext, memoryModels, workLedger, taskBoard, setup, agents, entryAgents, deepSeek, externalServices, documentWatch, service, detail
    var id: String { rawValue }
    var title: String {
        switch self {
        case .chat: return "返回聊天"
        case .appearance: return "外观"
        case .permissions: return "聊天权限"
        case .connection: return "连接设置"
        case .samPolicy: return "SAM 智能路由"
        case .dingInbox: return "钉钉消息托管"
        case .persona: return "提示词与人格"
        case .groupContext: return "群聊上下文"
        case .memoryModels: return "记忆模型与路由"
        case .workLedger: return "记忆与执行记录"
        case .taskBoard: return "需求与任务"
        case .projectWorkspace: return "项目工作区"
        case .setup: return "配置引导"
        case .agents: return "Agent"
        case .entryAgents: return "入口与 Agent"
        case .deepSeek: return "DeepSeek API"
        case .externalServices: return "外部服务"
        case .documentWatch: return "文档同步策略"
        case .service: return "服务管理"
        case .detail: return "会话详情"
        }
    }
    var symbol: String {
        switch self {
        case .chat: return "arrow.left"
        case .appearance: return "circle.lefthalf.filled"
        case .permissions: return "slider.horizontal.3"
        case .connection: return "link"
        case .samPolicy: return "arrow.triangle.branch"
        case .dingInbox: return "tray.full"
        case .persona: return "text.bubble"
        case .groupContext: return "bubble.left.and.bubble.right"
        case .memoryModels: return "cpu"
        case .workLedger: return "books.vertical"
        case .taskBoard: return "list.bullet.rectangle"
        case .projectWorkspace: return "folder"
        case .setup: return "puzzlepiece"
        case .agents: return "person.2"
        case .entryAgents: return "square.grid.3x3"
        case .deepSeek: return "key"
        case .externalServices: return "antenna.radiowaves.left.and.right"
        case .documentWatch: return "doc.text.magnifyingglass"
        case .service: return "network"
        case .detail: return "info.circle"
        }
    }
}

/// Editable settings pages own their exit decision; all navigation uses this same gate.
@MainActor final class SettingsNavigation: ObservableObject {
    @Published private(set) var page: SettingsPage = .chat
    @Published private(set) var requested: SettingsPage?
    @Published var permissionBusy = false
    @Published var editingBusy = false
    @Published var hasUnsavedChanges = false
    private var lastPage: SettingsPage
    var isPresented: Bool { page != .chat }
    var isBusy: Bool { permissionBusy || editingBusy }

    init(isCyberSAM: Bool = false) {
        lastPage = isCyberSAM ? .externalServices : .appearance
    }

    var setupSlot = "sam"

    func open() { if !isPresented { select(lastPage) } }
    func toggle() { if isPresented { select(.chat) } else { open() } }
    func select(_ destination: SettingsPage) {
        guard destination != page, !isBusy else { return }
        if page == .permissions || (hasUnsavedChanges && [.dingInbox, .agents, .documentWatch, .setup, .deepSeek].contains(page)) {
            requested = destination
        } else {
            move(to: destination)
        }
    }
    func finishNavigation() {
        guard let destination = requested else { return }
        requested = nil
        hasUnsavedChanges = false
        move(to: destination)
    }
    func cancelNavigation() { requested = nil }
    private func move(to destination: SettingsPage) {
        page = destination
        hasUnsavedChanges = false
        if destination != .chat { lastPage = destination }
    }
}
