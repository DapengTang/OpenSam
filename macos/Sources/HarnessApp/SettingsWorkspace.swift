import SwiftUI

struct SettingsWorkspace: View {
    @EnvironmentObject var model: DesktopModel
    @EnvironmentObject var navigation: SettingsNavigation
    @EnvironmentObject var panels: WorkspacePanels
    var body: some View {
        HStack(spacing: 0) {
            ScrollView {
                VStack(alignment: .leading, spacing: 0) {
                    Button { navigation.select(.chat) } label: { Label("返回聊天", systemImage: "arrow.left") }
                        .buttonStyle(.plain).font(.system(size: 13)).padding(.top, 24).padding(.bottom, 28)
                        .help("返回聊天（Esc 或 ⌘ ,）")
                    Text("设置").font(.system(size: 24, weight: .semibold)).padding(.bottom, 30)
                    if model.isCyberSAM {
                        section("服务与协作", pages: [.setup, .projectWorkspace, .externalServices, .dingInbox, .agents, .persona, .entryAgents, .deepSeek, .documentWatch])
                        section("当前项目", pages: [.taskBoard, .workLedger, .samPolicy, .groupContext, .memoryModels])
                        section("本机管理", pages: [.connection, .permissions, .service])
                    } else {
                        if model.desktopAgentRoutingAvailable { section("服务与协作", pages: [.dingInbox, .agents, .entryAgents]) }
                        section("连接与权限", pages: [.permissions, .connection, .service])
                    }
                    section("个人", pages: [.appearance])
                    section("当前对话", pages: [.detail])

                }.padding(.horizontal, 18)
            }.frame(width: 202).frame(maxHeight: .infinity)
                .background {
                    WorkspaceGlass(shape: Rectangle(), material: .regular, bordered: false)
                        .ignoresSafeArea(.container, edges: .vertical)
                }
                .disabled(navigation.isBusy)
            Divider().ignoresSafeArea(.container, edges: .vertical)
            Group {
                switch navigation.page {
                case .externalServices:
                    ExternalServicesView()
                case .permissions:
                    PermissionsView(isCyberSAM: model.isCyberSAM) { navigation.finishNavigation() }
                case .agents:
                    DesktopAgentSettingsView()
                case .entryAgents:
                    EntryAgentPermissionsView().id(model.connectionGeneration)
                case .documentWatch:
                    DocumentWatchSettingsView()
                default:
                    ScrollView {
                        VStack(alignment: .leading, spacing: 28) {
                            switch navigation.page {
                            case .appearance: AppearanceView(embedded: true)
                            case .taskBoard: TaskBoardView().id(model.connectionGeneration)
                            case .workLedger: WorkLedgerView().id(model.connectionGeneration)
                            case .dingInbox: DingInboxView().id(model.connectionGeneration)
                            case .persona: PersonaView().id(model.connectionGeneration)
                            case .groupContext: GroupContextView().id(model.connectionGeneration)
                            case .samPolicy: SAMPolicyView().id(model.connectionGeneration)
                            case .memoryModels: MemoryModelsView().id(model.connectionGeneration)
                            case .projectWorkspace: ProjectWorkspaceView()
                            case .setup: ComponentSetupView(initialSlot: navigation.setupSlot).id(model.connectionGeneration)
                            case .connection: ConnectionView(embedded: true)
                            case .service: ServiceView(embedded: true)
                            case .deepSeek: ComponentSetupView(samOnly: true).id(model.connectionGeneration)
                            case .detail: ConversationDetailsView(embedded: true)
                            default: EmptyView()
                            }
                        }.frame(maxWidth: 760, alignment: .leading).padding(36)
                            .frame(maxWidth: .infinity, alignment: .top)
                    }
                }
            }.frame(maxWidth: .infinity, maxHeight: .infinity).id(navigation.page)
        }
        .onExitCommand {
            if !panels.isPresented { navigation.select(.chat) }
        }
    }
    private func section(_ title: String, pages: [SettingsPage]) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(title).font(.system(size: 11)).foregroundStyle(.secondary).padding(.horizontal, 10).padding(.bottom, 6)
            ForEach(pages) { page in
                Button { navigation.select(page) } label: {
                    HStack(spacing: 10) {
                        Image(systemName: page.symbol).frame(width: 18)
                        Text(page.title)
                        Spacer()
                    }.font(.system(size: 13)).padding(.horizontal, 10).padding(.vertical, 10)
                        .workspaceGlass(in: RoundedRectangle(cornerRadius: 8), highlighted: true,
                                        visible: navigation.page == page)
                        .contentShape(Rectangle())
                }.buttonStyle(.plain).accessibilityValue(navigation.page == page ? "已选择" : "未选择")
            }
        }.padding(.bottom, 24)
    }
}

struct ConversationDetailsView: View {
    @EnvironmentObject var model: DesktopModel
    var embedded = false
    var close: (() -> Void)? = nil

    var body: some View {
        VStack(alignment: .leading, spacing: 20) {
            HStack {
                Text("会话详情").font(.system(size: embedded ? 28 : 20, weight: .medium))
                Spacer()
                if let close {
                    Button("关闭", action: close).keyboardShortcut(.cancelAction)
                }
            }
            if model.isCyberSAM {
                LabeledContent("App 版本") {
                    Text(ProductProfile.versionDescription).monospacedDigit().textSelection(.enabled)
                }.font(.callout)
            }
            if let item = model.selected {
                Text(item.displayTitle).font(.headline)
                HStack(spacing: 10) {
                    if model.recoveryAvailable { RecoveryButton(cid: item.id) }
                    if model.archiveAvailable { StorageButton(cid: item.id) }
                }
                VStack(alignment: .leading, spacing: 18) {
                    detailRow("来源", value: "\(item.source) · \(item.kind)")
                    Divider()
                    detailRow("聊天 ID", value: item.chat_id)
                    Divider()
                    detailRow("会话 ID", value: item.session_id.isEmpty ? "尚未建立" : item.session_id)
                }.padding(20).frame(maxWidth: .infinity, alignment: .leading)
                    .workspaceGlass(in: RoundedRectangle(cornerRadius: 12))
                Text(item.platform == "desktop"
                     ? "本机独立对话，上下文保存在本地工作区。"
                     : "在此续聊沿用当前上下文，回复仅显示在 App 内。")
                    .font(.callout).foregroundStyle(.secondary)
            } else {
                Text("尚未选择对话").font(.headline)
                Text("返回聊天并选择一段历史对话后，可以在这里查看会话信息。").foregroundStyle(.secondary)
            }
        }
        .padding(embedded ? 0 : 24)
        .frame(width: embedded ? nil : 520, alignment: .leading)
    }

    private func detailRow(_ title: String, value: String) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(title).font(.caption).foregroundStyle(.secondary)
            Text(value).font(.system(.callout, design: .monospaced)).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
        }
    }
}
