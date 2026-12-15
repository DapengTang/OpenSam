import SwiftUI
import AppKit

@MainActor
final class DesktopAppDelegate: NSObject, NSApplicationDelegate {
    static let launchModel = DesktopModel(isCyberSAM: ProductProfile.isCyberSAM)
    func applicationDidFinishLaunching(_ notification: Notification) {
        Self.launchModel.startAtLaunch()
    }
    func applicationWillTerminate(_ notification: Notification) { Self.launchModel.shutdown() }
    private var quitting = false

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        false
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        let model = Self.launchModel
        guard model.isCyberSAM else { return .terminateNow }
        if !quitting {
            quitting = true
            Task {
                await model.finishForQuit()
                sender.reply(toApplicationShouldTerminate: true)
            }
        }
        return .terminateLater
    }
}

@main
struct HarnessApp: App {
    @NSApplicationDelegateAdaptor(DesktopAppDelegate.self) private var delegate
    @StateObject private var model = DesktopAppDelegate.launchModel
    @StateObject private var theme = ThemeStore()
    @StateObject private var navigation = SettingsNavigation(isCyberSAM: ProductProfile.isCyberSAM)
    @StateObject private var panels = WorkspacePanels()
    var body: some Scene {
        WindowGroup("CyberSAM") {
            WorkspaceView().frame(minWidth: 980, minHeight: 680)
                .navigationTitle(theme.assistantProfile.name(or: "CyberSAM"))
                .modifier(ThemeRoot()).environmentObject(model).environmentObject(theme).environmentObject(navigation)
                .environmentObject(panels)
                .background {
                    WindowTitleBar(background: NSColor(Palette.paper)).frame(width: 0, height: 0)
                }
                .alert("服务启动异常", isPresented: Binding(get: { model.startupAlert != nil },
                                                    set: { if !$0 { model.startupAlert = nil } })) {
                    if model.connected, model.deepSeekService?.state == "failed", navigation.page != .deepSeek,
                       !navigation.isBusy, !panels.isPresented {
                        Button("配置 DeepSeek API Key") {
                            navigation.select(.deepSeek)
                        }
                    }
                    Button("关闭", role: .cancel) { }
                } message: { Text(model.startupAlert ?? "") }
        }
        .defaultSize(width: 1180, height: 800)
        .windowStyle(.hiddenTitleBar)
        .commands {
            WindowFullScreenCommand()
            CommandGroup(replacing: .newItem) {
                Button("新建对话") { model.selection = nil }.keyboardShortcut("n").disabled(navigation.isPresented || panels.isPresented)
            }
            CommandGroup(replacing: .appSettings) {
                Button("设置…") { navigation.toggle() }.keyboardShortcut(",", modifiers: .command).disabled(panels.isPresented)
            }
        }
    }
}

struct WorkspaceView: View {
    @Environment(\.assistantProfile) private var profile
    private static let minimumSidebarWidth: CGFloat = 224
    private static let maximumSidebarWidth: CGFloat = 480
    private static let minimumConversationWidth: CGFloat = 540
    private static let dividerHitWidth: CGFloat = 9

    @EnvironmentObject var model: DesktopModel
    @StateObject private var agentActivity = AgentActivityPresentation()
    @EnvironmentObject var navigation: SettingsNavigation
    @EnvironmentObject var panels: WorkspacePanels
    @State private var query = ""
    @State private var source: ConversationSource = .all
    @State private var collapsed = false
    @AppStorage("workspaceSidebarWidth") private var sidebarWidth = 252.0
    @GestureState private var sidebarDrag: CGFloat? = nil
    @Environment(\.colorSchemeContrast) private var contrast
    @State private var dividerHovered = false
    @State private var avatarHovered = false
    @State private var appActive = NSApp?.isActive ?? true
    @State private var showingProjectHistory = false
    @State private var pollWake = 0
    var filtered: [Conversation] {
        model.conversations.filter { item in
            (model.pagedConversationListAvailable || query.isEmpty ||
                (item.displayTitle + item.title + item.chat_id + item.source).localizedCaseInsensitiveContains(query)) &&
            source.matches(item)
        }
    }
    var body: some View {
        WorkspacePanelHost(panels: panels) {
            ZStack {
                workspace
                    .opacity(navigation.isPresented ? 0 : 1)
                    .allowsHitTesting(!navigation.isPresented)
                    .disabled(navigation.isPresented)
                    .accessibilityHidden(navigation.isPresented)
                if navigation.isPresented { SettingsWorkspace() }
            }
        }.background(Palette.paper)
        .onChange(of: model.activity) { agentActivity.observe($0) }
        .onChange(of: model.connected) { connected in
            if !connected {
                agentActivity.reset()
                panels.dismiss()
            }
        }
        .onChange(of: query) { _ in model.updateListFilter(query:query, source:source) }
        .onChange(of: source) { _ in model.updateListFilter(query:query, source:source) }
        .sheet(isPresented: $showingProjectHistory) { ProjectHistoryView().environmentObject(model) }
        .task(id: pollWake) {
            while !Task.isCancelled {
                await model.refresh()
                let interval: UInt64 = (appActive || model.hasActiveWork) ? 2_000_000_000 : 12_000_000_000
                try? await Task.sleep(nanoseconds: interval)
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
            appActive = true
            pollWake += 1
        }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didResignActiveNotification)) { _ in
            appActive = false
        }
        .onChange(of: model.selection) { cid in
            panels.dismiss()
            model.activateConversation(cid)
            if let cid {
                if !filtered.contains(where: { $0.id == cid }) { source = .all; query = "" }
                Task { await model.loadMessages(cid, quietly: model.loadedConversation == cid) }
            }
        }
    }
    var workspace: some View {
        GeometryReader { geometry in
            let upperBound = min(Self.maximumSidebarWidth, geometry.size.width - Self.minimumConversationWidth - Self.dividerHitWidth)
            let widths = Self.minimumSidebarWidth...max(Self.minimumSidebarWidth, upperBound)
            let preferred = sidebarWidth.isFinite ? CGFloat(sidebarWidth) : 252
            let start = clampSidebarWidth(preferred, to: widths)
            let width = clampSidebarWidth(start + (sidebarDrag ?? 0), to: widths)
            HStack(spacing: 0) {
                if !collapsed {
                    sidebar.frame(width: width)
                    sidebarDivider(start: start, width: width, limits: widths)
                }
                conversationPane
            }
        }
    }

    private func clampSidebarWidth(_ width: CGFloat, to limits: ClosedRange<CGFloat>) -> CGFloat {
        min(max(width, limits.lowerBound), limits.upperBound)
    }

    private func sidebarDivider(start: CGFloat, width: CGFloat, limits: ClosedRange<CGFloat>) -> some View {
        let resizing = sidebarDrag != nil
        return Color.clear
            .overlay {
                if dividerHovered || resizing || contrast == .increased {
                    Capsule().fill(Color.primary.opacity(resizing || contrast == .increased ? 0.65 : 0.40))
                        .frame(width: 3, height: 30)
                        .allowsHitTesting(false)
                }
            }
            .frame(width: Self.dividerHitWidth)
            .frame(maxHeight: .infinity)
            .contentShape(Rectangle())
            .onHover { hovered in
                dividerHovered = hovered
                if hovered || resizing { NSCursor.resizeLeftRight.set() }
                else { NSCursor.arrow.set() }
            }
            .onDisappear {
                if dividerHovered || resizing { NSCursor.arrow.set() }
                dividerHovered = false
            }
            .gesture(DragGesture(minimumDistance: 1, coordinateSpace: .global)
                .updating($sidebarDrag) { value, translation, _ in
                    translation = value.translation.width
                }
                .onEnded { value in
                    sidebarWidth = Double(clampSidebarWidth(start + value.translation.width, to: limits))
                    if !dividerHovered { NSCursor.arrow.set() }
                })
            .help("左右拖动调整侧栏宽度")
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("侧栏宽度")
            .accessibilityValue("\(Int(width.rounded())) 点")
            .accessibilityAdjustableAction { direction in
                switch direction {
                case .increment: sidebarWidth = Double(clampSidebarWidth(width + 16, to: limits))
                case .decrement: sidebarWidth = Double(clampSidebarWidth(width - 16, to: limits))
                @unknown default: break
                }
            }
    }

    private var conversationPane: some View {
        VStack(spacing: 0) {
            HStack(spacing: 12) {
                Button { collapsed.toggle() } label: { Image(systemName: "sidebar.left") }
                    .accessibilityLabel(collapsed ? "展开侧栏" : "收起侧栏").help("切换侧栏")
                Text(model.selected?.displayTitle ?? "新对话").font(.system(size: 13, weight: .medium)).lineLimit(1)
                Text(model.selected?.source ?? "本机").font(.caption).foregroundStyle(.secondary)
                Spacer()
                if model.isCyberSAM && model.connected {
                    let path = model.projectWorkspace?.path ?? ""
                    Button { navigation.select(.projectWorkspace) } label: {
                        Label(path.isEmpty ? "选择工作区" : URL(fileURLWithPath: path).lastPathComponent, systemImage: "folder")
                            .lineLimit(1).truncationMode(.middle)
                    }.help(path.isEmpty ? "设置项目工作区" : path)
                }
                if model.selected != nil {
                    Button {
                        panels.present(dismissOnOutsideTap: true) { close in
                            ConversationDetailsView(embedded: false, close: close)
                        }
                    } label: {
                        Image(systemName: "info.circle").font(.system(size: 14))
                    }.help("查看会话详情").accessibilityLabel("查看会话详情")
                }
                if collapsed { settingsButton }
            }.buttonStyle(.plain).foregroundStyle(.secondary).padding(.horizontal, 24).frame(height: 58)
            if let notice = model.chatNotice {
                HStack(alignment: .firstTextBaseline, spacing: 10) {
                    Image(systemName: "exclamationmark.circle").accessibilityHidden(true)
                    VStack(alignment: .leading, spacing: 4) {
                        Text(notice.title).fontWeight(.semibold)
                        Text(notice.detail).foregroundStyle(.secondary)
                    }.fixedSize(horizontal: false, vertical: true).textSelection(.enabled)
                    Button { model.dismissChatNotice() } label: { Image(systemName: "xmark") }
                        .buttonStyle(.plain).help("关闭提示").accessibilityLabel("关闭提示")
                }.font(.callout).padding(12)
                    .background(Color.orange.opacity(0.09), in: RoundedRectangle(cornerRadius: 9))
                    .workspaceGlass(in: RoundedRectangle(cornerRadius: 9))
                    .frame(maxWidth: 540, alignment: .leading)
                    .frame(maxWidth: .infinity, alignment: .leading).padding(.horizontal, 24)
            }
            if !model.connected {
                ConnectionView().frame(maxWidth: 560).padding(32).frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                ChatView(conversation: model.selected,
                         identityActive: identityActive, welcomeIndicator: agentStatus.indicator)
                    .id(model.selection ?? "new")
            }
        }.frame(maxWidth: .infinity, maxHeight: .infinity)
    }
    private var identityActive: Bool {
        !navigation.isPresented && !panels.isPresented
    }
    private var agentStatus: SidebarAgentStatus {
        let key = model.selection ?? "new"
        return SidebarAgentStatus.resolve(connected: model.connected, connecting: model.connecting,
            connectionFailed: model.error != nil, activity: model.activity,
            unavailable: model.multipleActivitiesAvailable ? model.workItemsError != nil : model.activityError != nil,
            recent: agentActivity.recent, sending: model.sending || model.creating,
            composing: model.composingConversation == key && !(model.drafts[key] ?? "").isEmpty,
            workItems: model.workItems)
    }
    private func count(_ value: ConversationSource) -> Int {
        if model.pagedConversationListAvailable { return model.conversationCounts[value.rawValue] ?? 0 }
        return model.conversations.filter(value.matches).count
    }
    private func historyFilterRow(_ sources: [ConversationSource]) -> some View {
        HStack(spacing: 4) {
            ForEach(sources, id: \.self) { value in
                Button { source = value } label: {
                    Text("\(value.label) \(count(value))")
                        .font(.system(size: 10))
                        .fixedSize()
                        .padding(.horizontal, 7).padding(.vertical, 5)
                        .workspaceGlass(in: Capsule(), highlighted: true, visible: source == value)
                }.buttonStyle(.plain).foregroundStyle(source == value ? .primary : .secondary)
                    .accessibilityAddTraits(source == value ? .isSelected : [])
            }
        }
    }
    private var historyFilters: some View {
        let sources = ConversationSource.allCases
        return ViewThatFits(in: .horizontal) {
            historyFilterRow(sources)
            VStack(alignment: .leading, spacing: 4) {
                historyFilterRow(Array(sources.prefix(3)))
                historyFilterRow(Array(sources.dropFirst(3)))
            }
        }.padding(.horizontal, 14).padding(.bottom, 12)
    }
    var historyEmpty: some View {
        VStack(spacing: 10) {
            AgentIdentityMark(diameter: 48, indicator: !model.connected ? .dormant : model.historyError != nil ? .error : !model.historyLoaded ? .loading : !query.isEmpty ? .puzzled : .idle)
            if !model.connected {
                Text("连接后查看历史记录")
            } else if !model.historyLoaded && model.historyError == nil {
                ProgressView().controlSize(.small)
                Text("正在加载历史…")
            } else if let error = model.historyError {
                Text("历史加载失败").foregroundStyle(.primary)
                Text(error).lineLimit(3)
                Button("重试") { Task { await model.refresh() } }
            } else if !query.isEmpty || source != .all {
                Text(query.isEmpty ? "没有\(source.label)记录" : "没有匹配的对话")
                Text("已保存 \(model.conversations.count) 个对话")
                Button("查看全部") { source = .all; query = "" }
            } else {
                Text("还没有保存的对话")
                Text("这里只显示 Bridge 已保存的消息，平台历史不会自动同步。").multilineTextAlignment(.center)
            }
        }.buttonStyle(.plain).font(.caption).foregroundStyle(.secondary).padding(20)
    }
    private var settingsButton: some View {
        Button { navigation.open() } label: {
            Label("设置", systemImage: "gearshape").font(.system(size: 13))
        }.buttonStyle(.plain).help("设置（⌘ ,）").accessibilityLabel("设置")
    }
    private func openNewConversation() {
        guard !navigation.isPresented && !panels.isPresented else { return }
        model.selection = nil
    }
    var sidebar: some View {
        VStack(alignment: .leading, spacing: 0) {
            VStack(spacing: 6) {
                AgentIdentity(diameter: 84, indicator: agentStatus.indicator, active: identityActive)
                    .overlay(alignment: .topTrailing) {
                        if avatarHovered {
                            Image(systemName: "pencil.circle.fill").symbolRenderingMode(.palette)
                                .foregroundStyle(Palette.paper, Color.accentColor)
                                .font(.system(size: 19)).allowsHitTesting(false).accessibilityHidden(true)
                        }
                    }
                    .onHover { avatarHovered = $0 }
                    .gesture(TapGesture(count: 2).onEnded { openNewConversation() }
                        .exclusively(before: TapGesture().onEnded { navigation.select(.appearance) }))
                    .help("单击编辑头像和名称，双击打开新对话（⌘N）")
                    .accessibilityLabel("编辑头像和名称")
                    .accessibilityValue("\(profile.name(or: "CyberSAM")) · \(agentStatus.label)")
                    .accessibilityAddTraits(.isButton)
                    .accessibilityAction { navigation.select(.appearance) }
                    .accessibilityAction(named: "新建对话") { openNewConversation() }
                HStack(alignment: .center, spacing: 10) {
                    ConnectedAppIcons(connected: model.connected, reliable: model.bridgeError == nil, bridge: model.bridge)
                    Text(verbatim: profile.name(or: "CyberSAM")).font(.system(size: 21, weight: .semibold, design: .rounded))
                        .lineLimit(1).truncationMode(.tail)
                    Text(agentStatus.label).font(.system(size: 12)).foregroundStyle(.secondary)
                        .fixedSize()
                        .accessibilityLabel("AI 状态：\(agentStatus.label)")
                }
                .contentShape(Rectangle())
                .onTapGesture(count: 2) { openNewConversation() }
                .help("双击打开新对话（⌘N）")
            }.frame(maxWidth: .infinity).padding(.top, 32).padding(.bottom, 18)
            GlassTextField(prompt: "搜索对话", text: $query, icon: "magnifyingglass")
                .padding(.horizontal, 14)
            HStack {
                Text("对话记录")
                Spacer()
                if model.isCyberSAM, model.projectWorkspace?.path.isEmpty == false {
                    Button { showingProjectHistory = true } label: {
                        Label("本项目", systemImage: "folder")
                    }
                    .buttonStyle(.plain).foregroundStyle(.secondary)
                    .disabled(!model.connected)
                    .help("只查看当前项目的问答记录")
                }
                Button { Task { await model.refresh(forceHistory:true) } } label: { Image(systemName: "arrow.clockwise") }.buttonStyle(.plain).help("刷新历史记录").disabled(!model.connected)
            }.font(.system(size: 11, weight: .medium)).foregroundStyle(.tertiary).padding(.horizontal, 24).padding(.top, 22).padding(.bottom, 10)
            historyFilters
            ScrollView {
                LazyVStack(spacing: 3) {
                    ForEach(filtered) { item in
                        let selected = model.selection == item.id
                        let work = ConversationWorkStatus.resolve(conversationID: item.id, connected: model.connected,
                            activity: model.activity, unavailable: model.multipleActivitiesAvailable ? model.workItemsError != nil : model.activityError != nil,
                            sending: model.isSending(item.id), sendingID: item.id, workItems: model.workItems)
                        Button { model.selection = item.id } label: {
                            VStack(alignment: .leading, spacing: 6) {
                                HStack(spacing: 6) {
                                    Text(item.displayTitle).font(.system(size: 13, weight: .medium)).lineLimit(1)
                                    Spacer(minLength: 0)
                                    if let work {
                                        StatusBadge(indicator: work.indicator, diameter: 22, animated: work.animated,
                                                    active: identityActive, animatesCompactHalo: true)
                                            .frame(width: 22, height: 22).accessibilityHidden(true)
                                    }
                                }.frame(height: 22)
                                HStack {
                                    Text("\(item.source) · \(item.platform == "desktop" ? profile.name(or: item.kind) : item.kind)")
                                        .lineLimit(1)
                                    Spacer()
                                    Text(Date(timeIntervalSince1970: item.updated_at), style: .time)
                                }.font(.system(size: 10)).foregroundStyle(selected ? Palette.controlHint : Color.secondary)
                            }.padding(11).frame(maxWidth: .infinity, alignment: .leading)
                                .background {
                                    if selected { ConversationCardBackground(kind: .selection) }
                                }
                                .contentShape(Rectangle())
                        }.buttonStyle(.plain)
                            .accessibilityAddTraits(selected ? .isSelected : [])
                            .accessibilityValue(work?.label ?? "")
                            .help(work.map { "\(item.displayTitle) · \($0.label)" } ?? item.displayTitle)
                    }
                    if model.moreConversations { Button("加载更多对话") { Task { await model.loadMoreConversations() } } }
                    if filtered.isEmpty { historyEmpty }
                    if !filtered.isEmpty, let error = model.historyError {
                        Text("刷新失败，正在显示已加载的记录。\n" + error).font(.caption).foregroundStyle(.orange).padding(12)
                    }
                }.padding(.horizontal, 12)
            }
            Text("仅显示已保存的消息").font(.system(size: 10)).foregroundStyle(.tertiary).padding(.horizontal, 24).padding(.top, 8)
                .help("升级前未保存的正文，以及未投递给 Bridge 的平台历史，不会自动出现在这里。")
            settingsButton.padding(22)
        }
    }
}

struct ChatView: View {
    @Environment(\.assistantProfile) private var profile
    @EnvironmentObject var model: DesktopModel
    @State private var composing = false
    @State private var mentionFocusActive = false
    @State private var hasPendingInput = false
    @State private var composerHovered = false
    @State private var receivingDrop = false
    @State private var composerHeight: CGFloat = ImageComposerEditor.minimumHeight
    @State private var editorSelection = NSRange(location: 0, length: 0)
    @State private var mentionHighlightedID: String?
    @State private var dismissedMentionAt: Int?
    @State private var mentionPopupHovered = false
    @State private var cursorRequestID = 0
    @State private var cursorRequest: ComposerCursorRequest?
    @State private var scrollViewportHeight: CGFloat = 0
    @State private var programmaticScrollUntil = Date.distantPast
    let conversation: Conversation?
    var identityActive = true
    var welcomeIndicator: AgentState? = nil
    private var draftKey: String { conversation?.id ?? "new" }
    private var hasImages: Bool { !(model.imageDrafts[draftKey] ?? []).isEmpty }
    private var draft: String {
        get { model.drafts[conversation?.id ?? "new"] ?? "" }
        nonmutating set { model.drafts[conversation?.id ?? "new"] = newValue }
    }
    @State private var restoredScroll = false
    private var followLatest: Bool {
        get { model.followLatestByConversation[draftKey] ?? true }
        nonmutating set { model.followLatestByConversation[draftKey] = newValue }
    }
    var sendingHere: Bool { model.isSending(draftKey) }
    private var canSubmit: Bool {
        !hasPendingInput && !model.creating && !sendingHere && conversation?.platform != "feishu" &&
            model.importingImages[draftKey] == nil &&
            (!draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || hasImages) &&
            (conversation?.session_id != "" || model.acceptsImages(in: draftKey))
    }
    private func agentLabel(_ agent: DesktopAgentEntry) -> String {
        let name = agent.name.isEmpty ? "@\(agent.alias)" : agent.name
        return agent.kind == "loop" ? profile.name(or: name) : name
    }
    var empty: Bool { conversation == nil || model.messages.isEmpty && !model.loadingMessages && !sendingHere }
    private var supportsAgentMention: Bool {
        model.desktopAgentRoutingAvailable && (conversation == nil || conversation?.platform == "desktop") &&
            !sendingHere && !model.creating && identityActive
    }
    private var activeMentionToken: ComposerMentionToken? {
        guard supportsAgentMention, (mentionFocusActive || composing || mentionPopupHovered),
              let settings = model.desktopAgents,
              settings.agents.contains(where: \.enabled) else { return nil }
        let nsLength = (draft as NSString).length
        let loc = min(max(0, editorSelection.location), nsLength)
        let len = min(max(0, editorSelection.length), nsLength - loc)
        guard let token = ComposerMention.detect(
            in: draft,
            selectedRange: NSRange(location: loc, length: len),
            hasMarkedText: hasPendingInput
        ) else { return nil }
        if dismissedMentionAt == token.triggerRange.location { return nil }
        return token
    }
    private var mentionCandidates: [DesktopAgentEntry] {
        guard let token = activeMentionToken, let settings = model.desktopAgents else { return [] }
        return ComposerMention.candidates(from: settings, query: token.query)
    }
    private var mentionStateKey: String {
        guard let token = activeMentionToken else { return "closed" }
        return "\(token.triggerRange.location):\(token.query):\(model.desktopAgents?.revision ?? -1)"
    }
    var body: some View {
        VStack(spacing: 0) {
            ZStack(alignment: .bottom) {
                if empty {
                    VStack(spacing: 0) {
                        Spacer(minLength: 16)
                        VStack(spacing: 14) {
                            AgentIdentity(diameter: 112, indicator: welcomeIndicator ?? currentIndicator,
                                          active: identityActive).padding(.bottom, 2)
                            Text("\(profile.name(or: "SAM"))，你的数字分身，随时待命").font(.system(size: 12)).foregroundStyle(.secondary).lineLimit(1)
                            Text("今天，从哪件事开始？").font(.system(size: 30, weight: .medium))
                            Text("继续一段对话，整理一个想法，或把下一件事交给 \(profile.name(or: "SAM"))。").font(.system(size: 13)).foregroundStyle(.secondary).lineLimit(2)
                        }.padding(.bottom, 32)
                    }.frame(maxWidth: .infinity, maxHeight: .infinity)
                } else {
                    ScrollViewReader { proxy in
                        VStack(spacing: 0) {
                            ZStack(alignment: .bottom) {
                                ScrollView {
                                    LazyVStack(alignment: .leading, spacing: 30) {
                                        if model.hasOlder {
                                            Button("加载更早的消息") {
                                                followLatest = false
                                                if let c = conversation {
                                                    let anchor = model.scrollAnchors[c.id] ?? model.messages.first?.id
                                                    Task {
                                                        await model.loadMessages(c.id, older: true)
                                                        if let anchor { proxy.scrollTo(anchor, anchor: .top) }
                                                    }
                                                }
                                            }.disabled(model.loadingMessages)
                                        }
                                        ForEach(ChatTurnDisplay.group(model.messages)) { turn in
                                            ChatTurnView(turn: turn, conversationID: conversation?.id,
                                                         platformSource: conversation?.source ?? "本机")
                                                .id(turn.id).background {
                                                    if !followLatest {
                                                        GeometryReader { geometry in
                                                            Color.clear.preference(key: HistoryPositionKey.self,
                                                                value: [turn.id: geometry.frame(in: .named("history")).minY])
                                                        }
                                                    }
                                                }
                                        }
                                        Color.clear.frame(height: 12).id("bottom").background {
                                            GeometryReader { geometry in
                                                Color.clear.preference(key: HistoryBottomKey.self,
                                                    value: geometry.frame(in: .named("history")).maxY)
                                            }
                                        }
                                    }.frame(maxWidth: 740).padding(.horizontal, 32).padding(.vertical, 30).frame(maxWidth: .infinity)
                                }.coordinateSpace(name: "history")
                                .background {
                                    GeometryReader { geometry in
                                        Color.clear.onAppear { scrollViewportHeight = geometry.size.height }
                                            .onChange(of: geometry.size.height) { scrollViewportHeight = $0 }
                                    }
                                }
                                .onPreferenceChange(HistoryPositionKey.self) { positions in
                                    if restoredScroll && !followLatest,
                                       let id = positions.min(by: { abs($0.value) < abs($1.value) })?.key {
                                        model.scrollAnchors[draftKey] = id
                                    }
                                }
                                .onPreferenceChange(HistoryBottomKey.self) { bottomMaxY in
                                    guard restoredScroll, scrollViewportHeight > 0, Date() >= programmaticScrollUntil else { return }
                                    let awayFromBottom = bottomMaxY > scrollViewportHeight + 120
                                    if awayFromBottom && followLatest {
                                        followLatest = false
                                    } else if !awayFromBottom && !followLatest && bottomMaxY <= scrollViewportHeight + 36 {
                                        followLatest = true
                                    }
                                }
                                .onAppear { restoreScroll(proxy) }
                                .onChange(of: model.messages.last?.id) { _ in
                                    if !restoredScroll { restoreScroll(proxy) }
                                    else if followLatest { scrollToLatest(proxy) }
                                }

                                if !followLatest {
                                    Button {
                                        followLatest = true
                                        scrollToLatest(proxy)
                                    } label: {
                                        Label("回到最新消息", systemImage: "arrow.down")
                                            .font(.caption.weight(.medium))
                                            .padding(.horizontal, 14).padding(.vertical, 7)
                                            .workspaceGlass(in: Capsule(), highlighted: true, material: .regular)
                                            .contentShape(Capsule())
                                    }.buttonStyle(.plain)
                                        .shadow(color: .black.opacity(0.14), radius: 8, y: 2)
                                        .padding(.bottom, 12)
                                        .accessibilityLabel("回到最新消息")
                                }
                            }
                            if sendingHere {
                                HStack(spacing: 8) {
                                    Spacer()
                                    ProgressView().controlSize(.small)
                                    Text(model.messages.contains(where: { $0.execution?.active == true }) ? "处理中" : "正在发送或等待处理…")
                                }.font(.caption).foregroundStyle(.secondary).frame(maxWidth: 740).padding(.horizontal, 32).padding(.bottom, 10)
                            }
                        }
                    }
                }

                if let token = activeMentionToken, let settings = model.desktopAgents {
                    HStack(spacing: 0) {
                        ComposerMentionPopup(
                            settings: settings,
                            candidates: mentionCandidates,
                            query: token.query,
                            activeAgentID: ComposerMention.activeLeadingAgent(in: draft, settings: settings)?.id,
                            highlightedID: $mentionHighlightedID,
                            isHovered: $mentionPopupHovered,
                            onSelect: { applyMention($0, token: token, settings: settings) }
                        )
                        Spacer(minLength: 0)
                    }
                    .frame(maxWidth: 740)
                    .padding(.horizontal, 32)
                    .padding(.bottom, 8)
                    .zIndex(30)
                }
            }
            if conversation?.platform == "feishu" {
                Text("请在飞书中回复").font(.callout).foregroundStyle(.secondary).padding(.bottom, 18)
            } else {
                composer.padding(.bottom, empty ? 0 : 18)
            }
            if empty && conversation?.platform != "feishu" {
                VStack(spacing: 0) {
                    HStack(spacing: 12) {
                        Button("梳理今天的进展") { setDraftText("帮我梳理今天的项目进展") }
                            .padding(.horizontal, 12).padding(.vertical, 7)
                            .workspaceGlass(in: Capsule()).contentShape(Capsule())
                        Button("接着刚才的话题聊") { setDraftText("我们接着刚才的话题聊") }
                            .padding(.horizontal, 12).padding(.vertical, 7)
                            .workspaceGlass(in: Capsule()).contentShape(Capsule())
                    }.buttonStyle(.plain).font(.caption).foregroundStyle(.secondary).padding(.top, 20)
                    Spacer(minLength: 32)
                }.frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
            }
        }.frame(maxWidth: .infinity, maxHeight: .infinity)
        .onChange(of: mentionStateKey) { _ in syncMentionHighlight() }
        .onChange(of: draft) { updated in
            if updated.isEmpty {
                editorSelection = NSRange(location: 0, length: 0)
                dismissedMentionAt = nil
            }
        }
        .onChange(of: composing) { focused in
            let key = conversation?.id ?? "new"
            if focused { model.composingConversation = key }
            else if model.composingConversation == key { model.composingConversation = nil }
        }
        .onDisappear {
            mentionPopupHovered = false
            mentionFocusActive = false
            if model.composingConversation == (conversation?.id ?? "new") { model.composingConversation = nil }
        }
    }
    private var currentIndicator: AgentState {
        AgentStateResolver.current(conversationID: conversation?.id, loadedID: model.loadedConversation,
            messages: model.messages, sending: sendingHere, sendingID: conversation?.id, creating: model.creating,
            blocked: conversation?.session_id == "", composing: composing && !draft.isEmpty,
            loadingHistory: model.loadingMessages && model.loadedConversation != model.selection)
    }
    var composer: some View {
        let shape = RoundedRectangle(cornerRadius: 18)
        return VStack(alignment: .leading, spacing: 10) {
            if let failure = model.submissionErrors[draftKey] {
                Text(failure).font(.caption).foregroundStyle(.orange).textSelection(.enabled)
            }
            VStack(alignment: .leading, spacing: 12) {
                if model.importingImages[draftKey] != nil {
                    HStack { ProgressView().controlSize(.small); Text("正在读取图片…").font(.caption).foregroundStyle(.secondary) }
                }
                if hasImages { DraftImageStrip(draftKey: draftKey).frame(height: 136) }
                ZStack(alignment: .topLeading) {
                    if draft.isEmpty && !hasPendingInput {
                        Text("给 \(profile.name(or: "CyberSAM")) 发消息…").lineLimit(1)
                            .font(.system(size: 14)).foregroundStyle(Palette.controlHint)
                            .padding(.leading, 5).allowsHitTesting(false).accessibilityHidden(true)
                    }
                    ImageComposerEditor(text: Binding(get: { draft }, set: { draft = $0 }),
                        hasPendingInput: $hasPendingInput,
                        enabled: !sendingHere && !model.creating,
                        recipientName: profile.name(or: "SAM"),
                        focused: { isFocused in
                            composing = isFocused
                            if isFocused {
                                mentionFocusActive = true
                            } else {
                                DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) {
                                    if !composing && !mentionPopupHovered {
                                        mentionFocusActive = false
                                    }
                                }
                            }
                        },
                        receive: { ImageInputActions.paste($0, model: model, key: draftKey) },
                        measuredHeight: $composerHeight,
                        cursorRequest: cursorRequest,
                        keyHandlers: ComposerKeyHandlers(
                            isActive: activeMentionToken != nil,
                            onMoveUp: { moveMentionHighlight(delta: -1) },
                            onMoveDown: { moveMentionHighlight(delta: 1) },
                            onConfirm: { confirmMentionSelection() },
                            onEscape: { dismissMentionPopup() }
                        ),
                        onSelectionChange: { currentText, range, marked in
                            editorSelection = range
                            if !marked && composing { mentionFocusActive = true }
                            if let dismissed = dismissedMentionAt {
                                let detected = ComposerMention.detect(in: currentText, selectedRange: range, hasMarkedText: marked)
                                if detected?.triggerRange.location != dismissed {
                                    dismissedMentionAt = nil
                                }
                            }
                        }).frame(height: composerHeight)
                }
                HStack(spacing: 10) {
                    StatusBadge(indicator: currentIndicator, diameter: 30,
                                animated: currentIndicator == .thinking || currentIndicator == .completed,
                                active: identityActive)
                    if model.desktopAgentRoutingAvailable && (conversation == nil || conversation?.platform == "desktop"),
                       let settings = model.desktopAgents {
                        if let targeted = ComposerMention.activeLeadingAgent(in: draft, settings: settings) {
                            HStack(spacing: 5) {
                                Text("本条 · " + agentLabel(targeted))
                                    .lineLimit(1)
                                    .foregroundStyle(Color.accentColor)
                                    .fontWeight(.medium)
                                Button {
                                    let cleared = ComposerMention.clearingLeadingMention(in: draft, settings: settings)
                                    setDraftText(cleared.text, caretUTF16: cleared.caretUTF16)
                                } label: {
                                    Image(systemName: "xmark.circle.fill")
                                        .font(.system(size: 11))
                                        .foregroundStyle(.secondary)
                                }
                                .buttonStyle(.plain)
                                .help("取消本条点名，恢复默认回复者")
                                .accessibilityLabel("取消点名")
                            }
                            .padding(.horizontal, 8).padding(.vertical, 3)
                            .workspaceGlass(in: Capsule(), highlighted: true)
                        } else {
                            let agent = settings.agents.first { $0.id == settings.default_id }
                            Text("默认 · " + (agent.map(agentLabel) ?? "Agent"))
                                .foregroundStyle(.secondary).lineLimit(1)
                        }
                        Menu {
                            ForEach(settings.agents.filter(\.enabled)) { agent in
                                Button("\(agentLabel(agent))  @\(agent.alias)") {
                                    applyMention(agent, token: activeMentionToken, settings: settings)
                                }.disabled(!ComposerMention.isSelectable(agent, in: settings))
                            }
                        } label: {
                            Text("点名")
                        }
                        .menuStyle(.borderlessButton)
                        .fixedSize()
                        .padding(.horizontal, 9).padding(.vertical, 4)
                        .workspaceGlass(in: Capsule())
                        .help("为当前消息指定回复 Agent（也可直接输入 @）")
                    } else {
                        Text("本地 \(profile.name(or: "SAM"))").lineLimit(1)
                        Text("沿用对话上下文").foregroundStyle(.tertiary)
                    }
                    Spacer()
                    Button { ImageInputActions.choose(model: model, key: draftKey) } label: {
                        Image(systemName: "photo.badge.plus").font(.system(size: 16))
                    }.buttonStyle(.plain).accessibilityLabel("添加图片")
                        .help(model.acceptsImages(in: draftKey) ? "选择图片，也可以粘贴或拖入（最多 4 张）" : "当前模式尚未启用图片")
                        .disabled(!model.acceptsImages(in: draftKey) || sendingHere || model.creating)
                    Button { submit() } label: {
                        Image(systemName: "arrow.up").font(.system(size: 15, weight: .semibold))
                            .foregroundStyle(canSubmit ? .primary : .secondary).frame(width: 30, height: 30)
                            .workspaceGlass(in: Circle(), highlighted: canSubmit)
                            .contentShape(Circle())
                    }.buttonStyle(.plain).keyboardShortcut(.return, modifiers: .command).help("发送消息（⌘ Enter）")
                        .disabled(!canSubmit)
                }.font(.caption).foregroundStyle(.secondary)
            }.padding(16)
                .workspaceGlass(in: shape, material: .regular)
                .contentShape(shape)
                .overlay(ComposerBorder(shape: shape, hasContent: hasImages || !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                                        hovered: composerHovered || receivingDrop, focused: composing, active: identityActive && !sendingHere && !model.creating))
                .onDrop(of: ["public.file-url", "public.image"], isTargeted: $receivingDrop) {
                    ImageInputActions.drop($0, model: model, key: draftKey)
                }
                .onHover { composerHovered = $0 }
                .onDisappear { composerHovered = false }
        }.frame(maxWidth: 740).padding(.horizontal, 32)
    }

    private func setDraftText(_ updated: String, caretUTF16: Int? = nil) {
        let loc = caretUTF16 ?? (updated as NSString).length
        dismissedMentionAt = nil
        draft = updated
        editorSelection = NSRange(location: loc, length: 0)
        cursorRequestID += 1
        cursorRequest = ComposerCursorRequest(id: cursorRequestID, text: updated, location: loc)
    }

    private func syncMentionHighlight() {
        guard activeMentionToken != nil, let settings = model.desktopAgents else {
            mentionHighlightedID = nil
            mentionPopupHovered = false
            return
        }
        let selectable = mentionCandidates.filter { ComposerMention.isSelectable($0, in: settings) }
        mentionHighlightedID = selectable.first?.id
    }

    private func moveMentionHighlight(delta: Int) -> Bool {
        guard activeMentionToken != nil, let settings = model.desktopAgents else { return false }
        let selectable = mentionCandidates.filter { ComposerMention.isSelectable($0, in: settings) }
        guard !selectable.isEmpty else { return false }
        let currentID = mentionHighlightedID ?? selectable.first?.id
        if let current = selectable.firstIndex(where: { $0.id == currentID }) {
            let next = (current + delta + selectable.count) % selectable.count
            mentionHighlightedID = selectable[next].id
        } else {
            mentionHighlightedID = (delta >= 0 ? selectable.first : selectable.last)?.id
        }
        return true
    }

    private func confirmMentionSelection() -> Bool {
        guard let token = activeMentionToken, let settings = model.desktopAgents else { return false }
        let selectable = mentionCandidates.filter { ComposerMention.isSelectable($0, in: settings) }
        guard let chosen = selectable.first(where: { $0.id == mentionHighlightedID }) ?? selectable.first else {
            return false
        }
        applyMention(chosen, token: token, settings: settings)
        return true
    }

    private func dismissMentionPopup() -> Bool {
        guard let token = activeMentionToken else { return false }
        dismissedMentionAt = token.triggerRange.location
        mentionPopupHovered = false
        return true
    }

    private func applyMention(_ agent: DesktopAgentEntry, token: ComposerMentionToken?, settings: DesktopAgentSettings) {
        guard ComposerMention.isSelectable(agent, in: settings) else { return }
        let applied = ComposerMention.apply(agent: agent, to: draft, token: token, settings: settings)
        mentionPopupHovered = false
        setDraftText(applied.text, caretUTF16: applied.caretUTF16)
    }

    func submit() {
        guard canSubmit else { return }
        dismissedMentionAt = nil
        mentionPopupHovered = false
        let text = draft
        followLatest = true
        Task {
            if let c = conversation {
                _ = await model.send(text, cid: c.id)
            } else {
                if let id = await model.createConversation(draft: text, movingImagesFrom: "new") {
                    if model.drafts["new"] == text { model.drafts["new"] = "" }
                    _ = await model.send(text, cid: id)
                }
            }
        }
    }

    private func restoreScroll(_ proxy: ScrollViewProxy) {
        guard model.loadedConversation == conversation?.id, !model.messages.isEmpty else { return }
        let anchor = model.scrollAnchors[draftKey]
        let latest = followLatest
        programmaticScrollUntil = Date().addingTimeInterval(0.35)
        DispatchQueue.main.async {
            guard model.selection == conversation?.id else { return }
            if latest { proxy.scrollTo("bottom", anchor: .bottom) }
            else if let anchor { proxy.scrollTo(anchor, anchor: .top) }
            restoredScroll = true
        }
    }

    private func scrollToLatest(_ proxy: ScrollViewProxy) {
        // Scroll after SwiftUI has fitted the new history, outside its layout transaction.
        programmaticScrollUntil = Date().addingTimeInterval(0.35)
        DispatchQueue.main.async {
            guard followLatest, model.selection == conversation?.id else { return }
            proxy.scrollTo("bottom", anchor: .bottom)
        }
    }
}

struct HistoryPositionKey: PreferenceKey {
    static var defaultValue: [Int: CGFloat] = [:]
    static func reduce(value: inout [Int: CGFloat], nextValue: () -> [Int: CGFloat]) {
        value.merge(nextValue(), uniquingKeysWith: { _, latest in latest })
    }
}

struct HistoryBottomKey: PreferenceKey {
    static var defaultValue: CGFloat = 0
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) { value = nextValue() }
}

struct CopyMessageButton: View {
    let text: String
    @State private var copied = false

    var body: some View {
        Button {
            NSPasteboard.general.clearContents()
            NSPasteboard.general.setString(text, forType: .string)
            copied = true
        } label: {
            Image(systemName: copied ? "checkmark" : "doc.on.doc")
                .foregroundStyle(copied ? Color.accentColor : Color.secondary)
        }
        .buttonStyle(.plain)
        .help(copied ? "已复制回复" : "复制回复")
        .accessibilityLabel(copied ? "已复制回复" : "复制回复")
        .task(id: copied) {
            guard copied else { return }
            try? await Task.sleep(nanoseconds: 1_500_000_000)
            copied = false
        }
    }
}

struct MessageRow: View {
    @EnvironmentObject private var model: DesktopModel
    @Environment(\.assistantProfile) private var profile
    @EnvironmentObject private var panels: WorkspacePanels
    let message: ChatMessage
    var conversationID: String? = nil
    var showsHeader = true
    var platformSource: String = "本机"
    var assistant: Bool { message.role == "assistant" }
    private var usesProfile: Bool { message.usesAssistantProfile(builtinSenderID: model.builtinSenderID) }
    private var author: String { usesProfile ? profile.name(or: message.author) : message.author }
    private var isLocalSender: Bool { message.sender_id == "local-owner" }
    private var senderIndicator: Color { isLocalSender ? Palette.localMessage : Palette.platformMessage }
    private var senderBadgeLabel: String {
        if isLocalSender { return "本机" }
        return platformSource == "本机" ? "IM" : platformSource
    }
    private var imageSources: [HistoryImageSource] {
        let stored = conversationID.map { id in
            (message.attachments ?? []).filter { !$0.isDocument }.map { HistoryImageSource.attachment($0, conversationID: id) }
        } ?? []
        return stored + message.files.compactMap(HistoryImageSource.savedImageURL).map(HistoryImageSource.savedFile)
    }
    private var authorButton: some View {
        Button(author) {
            panels.present(dismissOnOutsideTap: true) { close in
                VStack(alignment: .leading, spacing: 10) {
                    HStack {
                        Text(verbatim: author).font(.headline)
                        Spacer()
                        Button("关闭", action: close).keyboardShortcut(.cancelAction)
                    }
                    Text("发送者 ID：\(message.sender_id)")
                    if !message.corp_id.isEmpty { Text("企业 ID：\(message.corp_id)") }
                    Text(Date(timeIntervalSince1970: message.created_at), style: .date)
                }.textSelection(.enabled).padding(20).frame(width: 380)
            }
        }.buttonStyle(.plain).font(.system(size: 12, weight: .semibold))
    }
    private var senderSourceBadge: some View {
        HStack(spacing: 4) {
            Circle().fill(senderIndicator).frame(width: 5, height: 5)
            Text(senderBadgeLabel)
        }
        .font(.system(size: 10, weight: .medium))
        .foregroundStyle(senderIndicator)
        .padding(.horizontal, 6).padding(.vertical, 2)
        .background(senderIndicator.opacity(0.13), in: Capsule())
        .accessibilityLabel("消息来源：\(senderBadgeLabel)")
    }
    var body: some View {
        VStack(alignment: assistant ? .leading : .trailing, spacing: 10) {
            if showsHeader {
                if assistant {
                    HStack(spacing: 8) {
                        AgentIdentityMark(diameter: 28, indicator: message.status == "failed" ? .error : .satisfied,
                                          usesProfile: usesProfile)
                        authorButton
                        Text(Date(timeIntervalSince1970: message.created_at), style: .time).font(.caption2).foregroundStyle(.tertiary)
                        Spacer()
                        if message.status == "failed" { Text("处理失败").font(.caption).foregroundStyle(.orange) }
                        if !message.text.isEmpty {
                            HStack(spacing: 12) {
                                CopyMessageButton(text: message.signedText)
                                Button { exportMarkdown(message.signedText) } label: { Image(systemName: "square.and.arrow.down") }
                                    .buttonStyle(.plain).foregroundStyle(.secondary)
                                    .help("保存 Markdown").accessibilityLabel("保存 Markdown")
                            }
                        }
                    }
                } else {
                    HStack(spacing: 8) {
                        Spacer(minLength: 16)
                        if message.status == "failed" { Text("处理失败").font(.caption).foregroundStyle(.orange) }
                        Text(Date(timeIntervalSince1970: message.created_at), style: .time).font(.caption2).foregroundStyle(.tertiary)
                        senderSourceBadge
                        authorButton
                        Image(systemName: "person.crop.circle").font(.system(size: 16)).foregroundStyle(.secondary)
                    }
                }
            }
            if !message.text.isEmpty {
                if assistant { MarkdownBody(text: message.text) }
                else {
                    HStack(spacing: 0) {
                        Spacer(minLength: 72)
                        Text(message.text)
                            .foregroundStyle(.primary)
                            .font(.system(size: 14)).lineSpacing(6)
                            .multilineTextAlignment(.leading)
                            .textSelection(.enabled)
                            .padding(.leading, 15).padding(.trailing, 19).padding(.vertical, 13)
                            .background { ConversationCardBackground(kind: .message, indicator: senderIndicator, indicatorEdge: .trailing) }
                    }
                    .frame(maxWidth: .infinity, alignment: .trailing)
                }
            }
            let images = imageSources
            if !images.isEmpty {
                HStack(spacing: 0) {
                    if !assistant { Spacer(minLength: 0) }
                    MessageImageStrip(sources: images).frame(height: 138)
                    if assistant { Spacer(minLength: 0) }
                }
            }
            if let conversationID, let attachments = message.attachments {
                ForEach(attachments.filter(\.isDocument)) { attachment in
                    MessageFileCard(attachment: attachment, conversationID: conversationID)
                }
            }
            ForEach(message.files.filter { HistoryImageSource.savedImageURL($0) == nil }, id: \.self) { path in
                Button { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)]) } label: { Label(URL(fileURLWithPath: path).lastPathComponent, systemImage: "doc") }.buttonStyle(.plain).font(.caption).foregroundStyle(.secondary)
            }
            if assistant, let footer = message.reply_footer, !footer.isEmpty {
                Text(verbatim: footer).font(.callout).foregroundStyle(.secondary).textSelection(.enabled)
            }
        }
        .frame(maxWidth: .infinity, alignment: assistant ? .leading : .trailing)
    }
}

func exportMarkdown(_ text: String) {
    let panel = NSSavePanel(); panel.nameFieldStringValue = "SAM回复.md"
    if panel.runModal() == .OK, let url = panel.url {
        do { try text.write(to: url, atomically: true, encoding: .utf8) }
        catch { let alert = NSAlert(error: error); alert.runModal() }
    }
}

struct ServiceView: View {
    @EnvironmentObject private var navigation: SettingsNavigation
    var embedded = false
    @State private var confirmRestart = false
    @EnvironmentObject var model: DesktopModel
    @Environment(\.dismiss) var dismiss
    var body: some View {
        VStack(alignment: .leading, spacing: 20) {
            HStack { Text("服务管理").font(.system(size: embedded ? 28 : 22, weight: .medium)); Spacer(); if !embedded { Button("完成") { dismiss() } } }
            HStack { Text("本地控制服务"); Spacer(); Text(model.connected ? (model.bridgeError == nil ? "已连接" : "连接待确认") : "未连接").foregroundStyle(.secondary) }
            HStack { Text("IM 接收进程"); Spacer(); Text(model.bridge.running ? "由 App 管理" : model.bridge.hasExternal ? "外部进程" : "未运行").foregroundStyle(.secondary) }
            if let error = model.bridgeError { Text("状态读取失败：" + error).font(.caption).foregroundStyle(.orange) }
            if let services = model.bridge.services {
                ForEach(services) { service in
                    VStack(alignment: .leading, spacing: 4) {
                        HStack {
                            Text(service.name)
                            Spacer()
                            Text(service.label).foregroundStyle(service.state == "failed" ? Color.orange : .secondary)
                        }
                        if !service.detail.isEmpty {
                            Text(service.detail).font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                        }
                        if service.id == "loop" {
                            Button("配置 DeepSeek API Key") { navigation.select(.deepSeek) }
                        }
                    }
                }
                if services.contains(where: { $0.state == "failed" }) {
                    Button("重试异常服务") { Task { await model.retryFailedServices() } }
                        .disabled(!model.connected || model.controlling)
                }
            }
            ForEach(model.bridge.channels ?? []) { channel in
                VStack(alignment: .leading, spacing: 8) {
                    HStack {
                        Circle().fill(channel.state == "online" ? Color.green : channel.state == "failed" ? .orange : .secondary).frame(width: 7, height: 7)
                        AgentIdentityMark(diameter: 30, indicator: AgentStateResolver.channel(channel.state))
                        Text(channel.name).fontWeight(.medium)
                        Spacer(); Text(channel.label).foregroundStyle(.secondary)
                    }
                    Text(channel.detail).font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
                    if channel.changed_at > 0 {
                        Text("状态更新：" + Date(timeIntervalSince1970: channel.changed_at).formatted(date: .omitted, time: .standard)).font(.caption2).foregroundStyle(.tertiary)
                    }
                }.padding(14).workspaceGlass(in: RoundedRectangle(cornerRadius: 10))
            }
            if model.bridge.channels == nil { Text("尚无可靠的平台连接状态，请刷新或重启接收服务。").font(.caption).foregroundStyle(.secondary) }
            Text("本机聊天与 IM 接收独立运行。关闭接收不会删除历史，也不影响窗口内续聊。").foregroundStyle(.secondary)
            if let error = model.error { Text(error).font(.callout).foregroundStyle(.orange).textSelection(.enabled) }
            if model.bridge.hasExternal {
                Text("同项目外部进程").font(.headline)
                ForEach(model.bridge.external ?? []) { process in
                    HStack {
                        VStack(alignment: .leading, spacing: 6) {
                            Text("PID \(String(process.pid)) · \(process.mode)").font(.system(.callout, design: .monospaced))
                            Text(process.started).font(.caption).foregroundStyle(.secondary)
                        }
                        Spacer()
                    }.padding(12).workspaceGlass(in: RoundedRectangle(cornerRadius: 8))
                }
                Text("停止后会中断这些进程的接收与未完成工作；确认退出后，再由 App 开启服务。仅操作上方列出的同项目进程。").font(.caption).foregroundStyle(.secondary)
                Button("停止以上外部进程") { Task { await model.stopExternal() } }.disabled(model.controlling)
            }
            HStack {
                Button("查看日志") { NSWorkspace.shared.open(URL(fileURLWithPath: model.workspace).appendingPathComponent("logs")) }.buttonStyle(.plain)
                Button("重试连接") { confirmRestart = true }.disabled(!model.connected || !model.bridge.running || model.controlling)
                Spacer()
                Button(model.controlling ? "正在处理…" : model.bridge.running ? "停止 IM 服务" : "开启 IM 服务") { Task { await model.controlBridge() } }
                    .buttonStyle(GlassButtonStyle(prominent: true)).disabled(!model.connected || model.controlling || model.bridge.hasExternal && !model.bridge.running)
            }
        }.padding(embedded ? 0 : 28).frame(width: embedded ? nil : 560)
        .alert("重启 IM 接收服务？", isPresented: $confirmRestart) {
            Button("取消", role: .cancel) { }
            Button("重试连接") { Task { await model.restartBridge() } }
        } message: { Text("将重新连接所有已启用的平台，可能中断正在处理的 IM 消息。权限和历史记录保持不变。") }
    }
}

struct ConnectionView: View {
    var embedded = false
    @EnvironmentObject var model: DesktopModel
    var body: some View {
        VStack(alignment: .leading, spacing: 20) {
            if embedded { Text("连接设置").font(.system(size: 28, weight: .medium)) }
            else { HStack(spacing: 12) { StatusBadge(indicator: model.connecting ? .booting : model.error != nil ? .error : .listening, diameter: 48, animated: model.connecting); Text("连接本地 SAM").font(.title.weight(.semibold)) } }
            Text("选择 Bridge 项目和 Python 环境。连接后可以管理 IM 服务、查看记录，并在这里续聊。").foregroundStyle(.secondary)
            VStack(alignment: .leading, spacing: 12) {
                Text("Bridge 程序目录").font(.headline)
                HStack {
                    GlassTextField(prompt: "包含 im_bridge 的目录", text: $model.workspace, label: "Bridge 程序目录")
                    Button("选择…") {
                        let panel = NSOpenPanel(); panel.canChooseDirectories = true; panel.canChooseFiles = false
                        if panel.runModal() == .OK, let url = panel.url { model.workspace = url.path }
                    }
                }
                Text("Python 可执行文件").font(.headline)
                GlassTextField(prompt: "例如 /项目/.venv/bin/python", text: $model.python, label: "Python 可执行文件")
                Text("配置文件").font(.headline)
                GlassTextField(prompt: "config.yaml 或绝对路径", text: $model.configPath, label: "配置文件")
                Text("本地控制端口").font(.headline)
                GlassTextField(prompt: "18791", text: $model.port, label: "本地控制端口").frame(width: 120)
            }.disabled(model.connected || model.connecting)
            if model.connected {
                Text("已连接 · v\(model.health?.version ?? "")。退出 App 将停止由它管理的服务。").font(.callout).foregroundStyle(.secondary)
                Text(model.notice).font(.caption).foregroundStyle(.secondary)
            } else {
                Button(model.connecting ? "正在连接…" : "连接本地服务") { Task { await model.connect() } }
                    .buttonStyle(GlassButtonStyle(prominent: true)).disabled(model.connecting)
            }
            if model.health?.session_enabled == false {
                Text("当前未开启 session.enabled；可查看记录和管理权限，启用后才能续聊。").foregroundStyle(.orange)
            }
        }
    }
}

