import Foundation
import Combine
import ImageIO
import UniformTypeIdentifiers

@MainActor
final class DesktopModel: ObservableObject {
    @Published var projectWorkspace: ProjectWorkspace?
    @Published var changingProjectWorkspace = false
    @Published var projectWorkspaceError: String?
    let isCyberSAM: Bool
    @Published var workspace = UserDefaults.standard.string(forKey: "workspace") ?? (Bundle.main.object(forInfoDictionaryKey: "HarnessWorkspace") as? String ?? "")
    @Published var configPath = UserDefaults.standard.string(forKey: "configPath")
        ?? (Bundle.main.object(forInfoDictionaryKey: "HarnessConfig") as? String ?? "config.yaml")
    @Published var python = UserDefaults.standard.string(forKey: "python") ?? (Bundle.main.object(forInfoDictionaryKey: "HarnessPython") as? String ?? "/usr/bin/python3")
    @Published var port = UserDefaults.standard.string(forKey: "port") ?? "18791"
    @Published var activity: AgentActivity?
    @Published var activityError: String?
    @Published var composingConversation: String?
    @Published var connected = false
    @Published var connecting = false
    @Published var startupAlert: String?
    private var didStartAtLaunch = false
    private var reportedServices = ""
    @Published var bridge = BridgeStatus(running: false, pid: nil)
    @Published var health: Health?
    @Published var conversations: [Conversation] = []
    @Published var historyLoaded = false
    @Published var historyError: String?
    var loadedConversation: String?
    @Published var selection: String?
    @Published var messages: [ChatMessage] = []
    @Published var drafts: [String: String] = [:]
    @Published var imageDrafts: [String: [DraftImage]] = [:]
    @Published var importingImages: [String: UUID] = [:]
    @Published var imageAttachmentsAvailable = false
    @Published var desktopAgentRoutingAvailable = false
    @Published var documentWatchAvailable = false
    @Published var desktopAgents: DesktopAgentSettings?
    @Published var entryPermissionRows: [EntryPermissionRow]?
    var builtinSenderID: String? { desktopAgents?.agents.first { $0.kind == "loop" }.map { "agent:" + $0.id } }
    @Published var archiveAvailable = false
    @Published var pagedHistoryAvailable = false
    @Published var pagedConversationListAvailable = false
    @Published var moreConversations = false
    @Published var conversationCounts: [String:Int] = [:]
    var listQuery = ""
    var listSource: ConversationSource = .all
    var listGeneration = 0
    var listRequestID = 0
    var listCursor: Conversation?
    var loadingMoreConversations = false
    var cachedSelection: Conversation?
    var syncCursors: [String:String] = [:]
    @Published var recoveryAvailable = false
    @Published var memoryRetryAvailable = false
    var connectionGeneration: Int { imageGeneration }
    @Published var asyncTurnsAvailable = false
    @Published var multipleActivitiesAvailable = false
    @Published var workItems: [ActiveWorkItem] = []
    @Published var workItemsError: String?
    @Published var turnsByConversation: [String: [String: ReceptionTurn]] = [:]
    @Published var tasksByConversation: [String: [String: EngineeringTask]] = [:]
    @Published var sendingConversations: Set<String> = []
    @Published var cancellingTasks: Set<String> = []
    @Published var loadingTaskDetails: Set<String> = []
    @Published var taskDetailErrors: [String: String] = [:]
    @Published var acceptedTurnRetries: [String: AcceptedTurnRetry] = [:]
    @Published var retryingTurns: Set<String> = []
    @Published var submissionErrors: [String: String] = [:]
    @Published var followLatestByConversation: [String: Bool] = [:]
    var scrollAnchors: [String: Int] = [:]
    var historyCache = HistoryCache()
    private var cancelRequestIDs: [String: String] = [:]
    private var capabilitiesLoaded = false
    private var uploadTasks: [UUID: Task<Void, Never>] = [:]
    private var imageGeneration = 0
    private var pendingMessages: [String: PendingMessage] = [:]
    @Published var creating = false
    @Published var sending = false
    @Published var sendingConversation: String?
    @Published var controlling = false
    private enum ReadSource: CaseIterable { case older, messages, bridge, dingTalk, personalReply }
    private var lastPersonalFailureAt: Double = 0
    private struct ReadFailure {
        let notice: DesktopNotice
        var dismissed = false
    }
    @Published private var readFailures: [ReadSource: ReadFailure] = [:]
    @Published private var actionNotice: DesktopNotice?
    private var visibleReadSource: ReadSource? {
        ReadSource.allCases.first { readFailures[$0]?.dismissed == false }
    }
    var chatNotice: DesktopNotice? {
        actionNotice ?? visibleReadSource.flatMap { readFailures[$0]?.notice }
    }
    var bridgeError: String? { readFailures[.bridge]?.notice.detail }
    var error: String? {
        get { chatNotice?.text }
        set { actionNotice = newValue.map { DesktopNotice(title: "操作未完成", detail: $0) } }
    }
    func dismissChatNotice() {
        if actionNotice != nil { actionNotice = nil }
        else if let source = visibleReadSource { readFailures[source]?.dismissed = true }
    }
    private func recordReadFailure(_ notice: DesktopNotice, for source: ReadSource, requested: Bool = false) {
        if readFailures[source]?.notice != notice || (requested && readFailures[source]?.dismissed == true) {
            readFailures[source] = ReadFailure(notice: notice)
        }
    }
    private func clearReadFailure(_ source: ReadSource) {
        if readFailures[source] != nil { readFailures.removeValue(forKey: source) }
    }
    private func finishAction(_ operation: DesktopNotice.Operation) {
        if actionNotice?.title == operation.rawValue { actionNotice = nil }
    }
    @Published var notice = ""
    @Published var hasOlder = false
    @Published var loadingMessages = false
    var transport: URLSession = .shared
    var imageTransport: URLSession = {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.urlCache = nil
        configuration.httpCookieStorage = nil
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        return URLSession(configuration: configuration)
    }()
    private var server: Process?
    private var logHandle: FileHandle?
    private var token = UUID().uuidString
    private var activePort = "18791"
    private var connectionScope: String?
    private var refreshing = false
    private var refreshGeneration: Int?
    private var turnPollingGeneration: Int?
    private var turnPollingOffset = 0
    private var turnPollingTask: Task<Void, Never>?
    private var messageGeneration = 0
    var selected: Conversation? { conversations.first { $0.id == selection } ?? (cachedSelection?.id == selection ? cachedSelection : nil) }

    init(isCyberSAM: Bool = false) {
        self.isCyberSAM = isCyberSAM
    }

    func isSending(_ cid: String) -> Bool { sendingConversations.contains(cid) }

    var hasActiveWork: Bool {
        !sendingConversations.isEmpty || creating || activity?.execution?.state == "running"
            || workItems.contains(where: \.active)
            || turnsByConversation.values.contains { $0.values.contains(where: \.active) }
            || tasksByConversation.values.contains { $0.values.contains(where: \.active) }
    }

    @discardableResult private func remember(_ turn: ReceptionTurn) -> ReceptionTurn {
        if let current = turnsByConversation[turn.conversation_id]?[turn.turn_id], current.updated_at > turn.updated_at { return current }
        turnsByConversation[turn.conversation_id, default: [:]][turn.turn_id] = turn
        return turn
    }
    @discardableResult private func remember(_ task: EngineeringTask, preserveProgress: Bool = false) -> EngineeringTask {
        let current = tasksByConversation[task.conversation_id]?[task.job_id]
        if let current, current.updated_at > task.updated_at { return current }
        var merged = task
        if preserveProgress && merged.progress.isEmpty { merged.progress = current?.progress ?? [] }
        tasksByConversation[task.conversation_id, default: [:]][task.job_id] = merged
        return merged
    }
    static func conversationPath(_ cid: String) -> String {
        let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-_."))
        return "/conversations/" + (cid.addingPercentEncoding(withAllowedCharacters: allowed) ?? "")
    }

    private func response(_ path: String, method: String = "GET", body: Data? = nil, timeout: TimeInterval? = nil) async throws -> (Data, HTTPURLResponse) {
        guard path.hasPrefix("/"), !path.hasPrefix("//"),
              let url = URL(string: "http://127.0.0.1:\(activePort)\(path)") else { throw APIError(message: "端口格式无效") }
        var req = URLRequest(url: url)
        req.httpMethod = method; req.httpBody = body
        if path == "/desktop-agents/deepseek-key" || path.hasPrefix("/component-setup") || path.contains("/identity?") {
            req.cachePolicy = .reloadIgnoringLocalCacheData
            req.setValue("no-store", forHTTPHeaderField: "Cache-Control")
        }
        req.timeoutInterval = path == "/bridge/restart" ? 30 : path.hasPrefix("/directory/") ? 40 : path == "/health" ? 1 : (method == "POST" && path.hasSuffix("/messages") ? (asyncTurnsAvailable ? 65 : 660) : 10)
        if method == "POST" && path.hasSuffix("/messages") {
            req.setValue("respond-async", forHTTPHeaderField: "Prefer")
        }
        if let timeout { req.timeoutInterval = timeout }
        req.setValue(token, forHTTPHeaderField: "X-Desktop-Token")
        req.setValue(method == "PUT" && path.contains("/archives/") ? "application/zip" : "application/json", forHTTPHeaderField: "Content-Type")
        let (data, raw) = try await transport.data(for: req, delegate: ImageRequestDelegate())
        guard let http = raw as? HTTPURLResponse else { throw APIError(message: "无效的服务响应") }
        return (data, http)
    }

    func archiveBytes(_ path: String) async throws -> Data {
        let (data, response) = try await response(path, timeout:60)
        guard response.statusCode == 200 && response.mimeType == "application/zip" else { throw APIError(message:"归档下载失败") }
        return data
    }

    func request<T: Decodable>(_ path: String, method: String = "GET", body: Data? = nil, timeout: TimeInterval? = nil) async throws -> T {
        let (data, response) = try await response(path, method: method, body: body, timeout: timeout)
        guard 200..<300 ~= response.statusCode else {
            let failure = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
            throw APIError(message: (failure?["detail"] as? String) ?? (failure?["message"] as? String) ?? "服务请求失败（\(response.statusCode)）", statusCode: response.statusCode)
        }
        return try JSONDecoder().decode(T.self, from: data)
    }

    func startAtLaunch() {
        guard isCyberSAM, !didStartAtLaunch else { return }
        didStartAtLaunch = true
        Task { await connect() }
    }

    @Published private(set) var restartingControl = false
    @Published private(set) var restartResult: FeedbackMessage?

    func restartControl() async {
        guard connected, !restartingControl, !controlling, !hasActiveWork else { return }
        restartingControl = true
        defer { restartingControl = false }
        restartResult = FeedbackMessage("正在检查任务、项目绑定和记忆…", .neutral)
        let before: RestartCheck
        do {
            before = try await request("/restart-check/prepare", method: "POST", timeout: 10)
        } catch {
            restartResult = FeedbackMessage((error as? APIError)?.message ?? "重启前检查未完成，服务未停止。", .failure)
            return
        }
        guard !hasActiveWork, !Task.isCancelled else {
            restartResult = FeedbackMessage("有新任务，已取消重启。", .neutral)
            return
        }
        restartResult = FeedbackMessage("正在重新连接本机服务…", .neutral)
        guard await finishForQuit() else {
            restartResult = FeedbackMessage("旧服务尚未退出，请稍后在连接设置中重新启动。", .failure)
            return
        }
        await connect()
        guard connected else {
            restartResult = FeedbackMessage(error ?? "请在连接设置中检查服务端口。", .failure)
            return
        }
        do {
            let after: RestartCheck = try await request("/restart-check")
            let changes = after.differences(from: before)
            restartResult = changes.isEmpty
                ? FeedbackMessage("已重连，项目、入口绑定和记录数量与重启前一致。", .success)
                : FeedbackMessage(changes.joined(separator: "，") + "。请核对后再继续。", .failure)
        } catch {
            restartResult = FeedbackMessage("已重连，未能核对记录数量。请重新检查。", .failure)
        }
    }

    private var stoppingServer: Process?

    @discardableResult func finishForQuit() async -> Bool {
        let process = server ?? stoppingServer
        stoppingServer = process
        shutdown()
        let deadline = ProcessInfo.processInfo.systemUptime + 85
        while process?.isRunning == true && ProcessInfo.processInfo.systemUptime < deadline {
            try? await Task.sleep(nanoseconds: 100_000_000)
        }
        guard process?.isRunning != true else { return false }
        stoppingServer = nil
        return true
    }

    func connect() async {
        guard !connecting && !connected else { return }
        guard stoppingServer?.isRunning != true else {
            error = "上一次控制服务还在退出。请稍后重试，避免重复启动。"
            return
        }
        stoppingServer = nil
        guard FileManager.default.fileExists(atPath: workspace + "/im_bridge/desktop_server.py") else {
            error = "请选择包含 im_bridge 的项目目录。"; return
        }
        guard let p = Int(port), (1024...65535).contains(p) else { error = "端口需在 1024–65535 之间。"; return }
        connecting = true; error = nil; notice = ""
        defer { connecting = false }
        do {
            shutdown()
            let scope = workspace + "\0" + configPath
            prepareConnectionScope(scope)
            conversations = []; messages = []; selection = nil; health = nil
            historyLoaded = false; historyError = nil; loadedConversation = nil
            activity = nil; activityError = nil; composingConversation = nil
            // Read through the app first, so macOS can present directory access
            // on the owning app before a child interpreter waits on file access.
            let source = try FileHandle(forReadingFrom: URL(fileURLWithPath: workspace + "/im_bridge/desktop_server.py"))
            try source.close()
            let venvConfig = URL(fileURLWithPath: python).deletingLastPathComponent().deletingLastPathComponent().appendingPathComponent("pyvenv.cfg")
            if FileManager.default.fileExists(atPath: venvConfig.path) { _ = try Data(contentsOf: venvConfig) }
            token = UUID().uuidString; activePort = String(p)
            let handshake = FileManager.default.temporaryDirectory.appendingPathComponent("harness-" + UUID().uuidString)
            try FileManager.default.createDirectory(at: handshake, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
            defer { try? FileManager.default.removeItem(at: handshake) }
            let ready = handshake.appendingPathComponent("ready.json")
            let process = Process()
            process.executableURL = URL(fileURLWithPath: python)
            process.currentDirectoryURL = URL(fileURLWithPath: workspace)
            var config = configPath.hasPrefix("/") ? configPath : workspace + "/" + configPath
            if isCyberSAM && configPath == "config.yaml" && !FileManager.default.fileExists(atPath: config) {
                config = workspace + "/cybersam.example.yaml"
            }
            var arguments = ["-m", "im_bridge.desktop_server", "--workspace", workspace, "--config", config, "--port", activePort, "--ready-file", ready.path]
            if isCyberSAM {
                arguments.append("--desktop-agent-routing")
                arguments.append("--manage-services")
            }
            process.arguments = arguments
            var env = ProcessInfo.processInfo.environment
            env["OPENSAM_TRAE_HELPER"] = Bundle.main.bundleURL.appendingPathComponent("Contents/Helpers/OpenSam TRAE Bridge.app").path
            env["HARNESS_DESKTOP_TOKEN"] = token
            env["HARNESS_DESKTOP_PARENT"] = String(ProcessInfo.processInfo.processIdentifier)
            env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:\(NSHomeDirectory())/.local/bin:" + (env["PATH"] ?? "/usr/bin:/bin")
            process.environment = env
            let logs = URL(fileURLWithPath: workspace).appendingPathComponent("logs")
            try FileManager.default.createDirectory(at: logs, withIntermediateDirectories: true)
            let log = logs.appendingPathComponent("desktop-launch.log")
            if !FileManager.default.fileExists(atPath: log.path) { FileManager.default.createFile(atPath: log.path, contents: nil) }
            let handle = try FileHandle(forWritingTo: log); try handle.seekToEnd()
            process.standardOutput = handle; process.standardError = handle
            try process.run(); server = process; logHandle = handle
            for _ in 0..<180 {
                try await Task.sleep(nanoseconds: 250_000_000)
                let failureFile = handshake.appendingPathComponent("startup-error.json")
                if let data = try? Data(contentsOf: failureFile),
                   let failure = try? JSONDecoder().decode(StartupFailure.self, from: data),
                   failure.pid == process.processIdentifier { throw APIError(message: failure.detail) }
                if !process.isRunning { throw APIError(message: "控制服务启动失败（退出码 \(process.terminationStatus)），请查看 logs/desktop-launch.log 中本次启动的错误。") }
                guard let data = try? Data(contentsOf: ready),
                      let endpoint = try? JSONDecoder().decode(StartupEndpoint.self, from: data),
                      endpoint.pid == process.processIdentifier,
                      (1024...65535).contains(endpoint.port) else { continue }
                activePort = String(endpoint.port)
                if let result: Health = try? await request("/health") {
                    health = result; connected = true
                    notice = endpoint.port == p ? "本地连接端口：\(activePort)" : "首选端口 \(p) 已占用，已自动连接空闲端口 \(activePort)。"
                    for key in (ProcessInfo.processInfo.arguments.contains("--ephemeral") ? [] : ["workspace", "configPath", "python", "port"]) {
                        let values = ["workspace": workspace, "configPath": configPath, "python": python, "port": port]
                        UserDefaults.standard.set(values[key], forKey: key)
                    }
                    if isCyberSAM { await loadProjectWorkspace() }
                    await refresh(); return
                }
            }
            throw APIError(message: "连接超时；请用“选择…”重新选择项目目录，并检查目录访问权限、端口占用及 logs/desktop-launch.log。")
        } catch {
            shutdown()
            actionNotice = .failure(.connect, error)
            if isCyberSAM { startupAlert = self.error }
        }
    }

    /// In-memory drafts and unknown receipts survive reconnects to the same DB.
    /// A different workspace/config never reuses attachment refs or message IDs.
    func prepareConnectionScope(_ scope: String) {
        if connectionScope != scope {
            historyCache = HistoryCache(); turnsByConversation = [:]; tasksByConversation = [:]
            pendingMessages = [:]; cancelRequestIDs = [:]; submissionErrors = [:]
            acceptedTurnRetries = [:]; taskDetailErrors = [:]
            drafts = [:]; imageDrafts = [:]; scrollAnchors = [:]; followLatestByConversation = [:]
        }
        connectionScope = scope
    }

    func shutdown() {
        projectWorkspace = nil
        projectWorkspaceError = nil
        changingProjectWorkspace = false
        if let process = server, process.isRunning { process.terminate() }
        server = nil; try? logHandle?.close(); logHandle = nil; connected = false
        reportedServices = ""
        readFailures.removeAll()
        activity = nil; activityError = nil; composingConversation = nil
        imageGeneration += 1
        messageGeneration += 1; loadingMessages = false
        archiveAvailable = false
        syncCursors = [:]; cachedSelection = nil
        listCursor = nil; moreConversations = false; conversationCounts = [:]
        listGeneration += 1; loadingMoreConversations = false; pagedHistoryAvailable = false
        pagedConversationListAvailable = false
        turnPollingTask?.cancel(); turnPollingTask = nil; turnPollingGeneration = nil
        sendingConversations = []; sending = false; sendingConversation = nil
        cancellingTasks = []; loadingTaskDetails = []; retryingTurns = []
        uploadTasks.values.forEach { $0.cancel() }; uploadTasks.removeAll()
        for key in Array(imageDrafts.keys) {
            imageDrafts[key] = imageDrafts[key]?.map { image in
                var restored = image
                restored.state = image.attachment?.available == true ? .ready : .pending
                return restored
            }
        }
        importingImages.removeAll()
        recoveryAvailable = false; memoryRetryAvailable = false
        imageAttachmentsAvailable = false; asyncTurnsAvailable = false; multipleActivitiesAvailable = false; capabilitiesLoaded = false
        desktopAgentRoutingAvailable = false; desktopAgents = nil
        entryPermissionRows = nil
        documentWatchAvailable = false
        workItems = []; workItemsError = nil
    }

    func refresh(forceHistory: Bool = false) async {
        let generation = imageGeneration
        func current() -> Bool { connected && generation == imageGeneration && !Task.isCancelled }
        guard current() else { return }
        if forceHistory, let cid = selection { syncCursors[cid] = nil }
        guard !refreshing || refreshGeneration != generation else { return }
        refreshing = true; refreshGeneration = generation
        defer { if refreshGeneration == generation { refreshing = false; refreshGeneration = nil } }
        if !capabilitiesLoaded { await refreshImageCapabilities() }
        else if desktopAgentRoutingAvailable && desktopAgents == nil { try? await loadDesktopAgents() }
        guard current() else { return }
        if turnPollingTask == nil {
            turnPollingTask = Task { [weak self] in
                guard let self else { return }
                await self.refreshTurns()
                if generation == self.imageGeneration { self.turnPollingTask = nil }
            }
        }
        do {
            if pagedConversationListAvailable {
                try await refreshConversationPage()
            } else {
                let received: [Conversation] = try await request("/conversations")
                let items = received.filter { !$0.isArchivedDocumentThread }
                guard current() else { return }
                if conversations != items { conversations = items }
                if !historyLoaded { historyLoaded = true }
                if historyError != nil { historyError = nil }
            }
            guard current() else { return }
            if let cid = selection { await loadMessages(cid, quietly: true) }
        } catch {
            guard current() else { return }
            if !DesktopNotice.isCancelled(error) {
                let message = DesktopNotice.failure(.list, error).detail
                if historyError != message { historyError = message }
            }
        }
        guard current() else { return }
        do {
            let value: AgentActivity = try await request("/activity")
            guard current() else { return }
            if activity != value { activity = value }
            if activityError != nil { activityError = nil }
        } catch {
            guard current() else { return }
            if !DesktopNotice.isCancelled(error) {
                let message = DesktopNotice.failure(.activity, error).detail
                if activityError != message { activityError = message }
            }
        }
        if multipleActivitiesAvailable {
            do {
                let page: ActiveWorkPage = try await request("/activities")
                guard current() else { return }
                if workItems != page.items { workItems = page.items }
                if workItemsError != nil { workItemsError = nil }
            } catch {
                guard current() else { return }
                if !DesktopNotice.isCancelled(error) {
                    let message = DesktopNotice.failure(.activity, error).detail
                    if workItemsError != message { workItemsError = message }
                }
            }
        }
        guard current() else { return }
        do {
            let value: BridgeStatus = try await request("/bridge")
            guard current() else { return }
            if bridge != value { bridge = value }
            if let issue = value.dingTalkIssue {
                recordReadFailure(issue, for: .dingTalk)
            } else {
                clearReadFailure(.dingTalk)
            }
            if let failure = value.lastPersonalFailure, let at = failure.result_at, at > lastPersonalFailureAt {
                lastPersonalFailureAt = at
                let when = Date(timeIntervalSince1970: at).formatted(date: .abbreviated, time: .standard)
                let detail = failure.result == "reply_failed"
                    ? "代回复处理失败，未发到群里。请查看对应钉钉会话。"
                    : "代回复送达情况未知，请先核对原群消息，避免重复回复。"
                recordReadFailure(DesktopNotice(title: "钉钉个人代回复需要核对", detail: when + " · " + detail),
                                  for: .personalReply, requested: true)
            }
            if let rows = value.services {
                let issues = rows.filter { $0.state == "failed" }.map { "\($0.name)：\($0.detail)" }.joined(separator: "\n")
                if issues != reportedServices {
                    if !issues.isEmpty { startupAlert = issues }
                    else if startupAlert == reportedServices { startupAlert = nil }
                }
                reportedServices = issues
            }
            clearReadFailure(.bridge)
        } catch {
            guard current() else { return }
            if !DesktopNotice.isCancelled(error) {
                recordReadFailure(.failure(.bridge, error), for: .bridge)
                if bridge.channels != nil { bridge.channels = nil }
            }
        }
        if server?.isRunning == false {
            connected = false
            self.error = "本地控制服务已退出，请重新连接。"
        }
    }

    func retryFailedServices() async {
        guard connected && !controlling else { return }
        controlling = true
        defer { controlling = false }
        do {
            bridge = try await request("/services/retry", method: "POST")
            reportedServices = ""
            clearReadFailure(.bridge)
            finishAction(.retry)
        } catch { actionNotice = .failure(.retry, error) }
    }

    func loadMessages(_ cid: String, older: Bool = false, quietly: Bool = false) async {
        guard selection == cid, !Task.isCancelled else { return }
        if quietly && loadingMessages { return }
        let source: ReadSource = older ? .older : .messages
        messageGeneration += 1
        let generation = messageGeneration
        loadingMessages = true
        defer { if generation == messageGeneration { loadingMessages = false } }
        do {
            let before = older ? (messages.first?.id ?? 0) : 0
            var page: [ChatMessage]
            var reset = false
            if pagedHistoryAvailable && !older {
                let cursor = loadedConversation == cid ? syncCursors[cid] ?? "" : ""
                let sync: HistoryDelta = try await request(Self.conversationPath(cid) + "/history-sync?cursor=\(cursor)&oldest=\(messages.first?.id ?? 0)")
                guard !Task.isCancelled, selection == cid, generation == messageGeneration else { return }
                clearReadFailure(source)
                syncCursors[cid] = sync.cursor
                reset = sync.reset
                page = sync.messages
                if !reset && page.isEmpty { return }
            } else { page = try await request(Self.conversationPath(cid) + "/messages?before=\(before)") }
            guard !Task.isCancelled, selection == cid, generation == messageGeneration else { return }
            clearReadFailure(source)
            for index in page.indices {
                if let turn = page[index].reception, turn.conversation_id == cid { page[index].reception = remember(turn) }
                page[index].jobs = page[index].jobs?.filter { $0.conversation_id == cid }.map { remember($0, preserveProgress: true) }
            }
            if older {
                messages = page + messages
                hasOlder = page.count == 100
            } else if !reset && (quietly || pagedHistoryAvailable) && loadedConversation == cid {
                let existing = Set(messages.map(\.id))
                // Reload newest page so running/failed statuses are updated too.
                let incoming = Dictionary(uniqueKeysWithValues: page.map { ($0.id, $0) })
                let merged = (messages.map { incoming[$0.id] ?? $0 } + page.filter { !existing.contains($0.id) }).sorted { $0.id < $1.id }
                if messages != merged { messages = merged }
            } else {
                if messages != page { messages = page }
                let olderFlag = page.count == 100
                if hasOlder != olderFlag { hasOlder = olderFlag }
            }
            loadedConversation = cid
            cacheHistory(cid)
        } catch {
            guard selection == cid, generation == messageGeneration, !Task.isCancelled, !DesktopNotice.isCancelled(error) else { return }
            recordReadFailure(.failure(older ? .older : .messages, error), for: source, requested: !quietly)
        }
    }

    /// Selection invalidates in-flight reads; each chat keeps its loaded older page.
    func activateConversation(_ cid: String?) {
        if let old = loadedConversation { cacheHistory(old) }
        clearReadFailure(.messages)
        clearReadFailure(.older)
        messageGeneration += 1; loadingMessages = false
        if let cid, let cached = historyCache.get(cid) {
            messages = cached.messages; hasOlder = cached.hasOlder; loadedConversation = cid
        } else { messages = []; hasOlder = false; loadedConversation = nil }
    }

    func refreshTurns() async {
        let generation = imageGeneration
        guard connected && asyncTurnsAvailable && turnPollingGeneration != generation else { return }
        turnPollingGeneration = generation
        defer { if turnPollingGeneration == generation { turnPollingGeneration = nil } }
        let pending = turnsByConversation.values.flatMap { $0.values }.filter { $0.active }
            .sorted { ($0.conversation_id, $0.turn_id) < ($1.conversation_id, $1.turn_id) }
        guard !pending.isEmpty else { return }
        let offset = turnPollingOffset % pending.count
        let batch = (0..<min(4, pending.count)).map { pending[(offset + $0) % pending.count] }
        turnPollingOffset = (offset + batch.count) % pending.count
        // Four independent reads at most, each bounded to two seconds. A lost
        // status endpoint never blocks history, activities, or other chats.
        await withTaskGroup(of: Void.self) { group in
            for turn in batch {
                group.addTask { @MainActor in
                    do {
                        let value: ReceptionTurn = try await self.request(Self.conversationPath(turn.conversation_id) + "/turns/" + turn.turn_id, timeout: 2)
                        guard !Task.isCancelled, self.connected, generation == self.imageGeneration else { return }
                        guard value.conversation_id == turn.conversation_id, value.turn_id == turn.turn_id,
                              value.client_message_id == turn.client_message_id else {
                            self.submissionErrors[turn.conversation_id] = "接待回合归属校验失败，请核对原消息状态。"
                            return
                        }
                        self.remember(value)
                        if value.status != "accepted" { self.acceptedTurnRetries[value.turn_id] = nil }
                        self.submissionErrors[value.conversation_id] = nil
                    } catch {
                        guard !Task.isCancelled, self.connected, generation == self.imageGeneration else { return }
                        self.submissionErrors[turn.conversation_id] = "消息已保存，接待状态暂时无法同步；请查询状态，不要作为新消息重发。"
                    }
                }
            }
        }
    }

    func cancelTask(_ job: EngineeringTask) async {
        guard job.can_cancel, !cancellingTasks.contains(job.job_id) else { return }
        cancellingTasks.insert(job.job_id)
        let generation = imageGeneration
        defer { if generation == imageGeneration { cancellingTasks.remove(job.job_id) } }
        let key = cancelRequestIDs[job.job_id] ?? UUID().uuidString
        cancelRequestIDs[job.job_id] = key
        do {
            let changed: EngineeringTask = try await request(Self.conversationPath(job.conversation_id) + "/tasks/" + job.job_id + "/cancel", method: "POST",
                body: JSONEncoder().encode(["request_id": key]))
            guard generation == imageGeneration else { return }
            guard changed.conversation_id == job.conversation_id, changed.job_id == job.job_id else { throw APIError(message: "任务归属校验失败") }
            remember(changed)
            submissionErrors[job.conversation_id] = nil
            if selection == job.conversation_id { await loadMessages(job.conversation_id, quietly: true) }
        } catch { if generation == imageGeneration { submissionErrors[job.conversation_id] = "取消尚未确认；任务可能已开始，请刷新状态。" } }
    }

    func loadTaskDetails(_ job: EngineeringTask) async {
        guard !loadingTaskDetails.contains(job.job_id) else { return }
        loadingTaskDetails.insert(job.job_id)
        let generation = imageGeneration
        defer { if generation == imageGeneration { loadingTaskDetails.remove(job.job_id) } }
        do {
            for attempt in 0..<2 {
                let result: EngineeringTask = try await request(Self.conversationPath(job.conversation_id) + "/tasks/" + job.job_id)
                guard generation == imageGeneration else { return }
                guard result.conversation_id == job.conversation_id, result.job_id == job.job_id else { throw APIError(message: "任务归属校验失败") }
                let current = remember(result)
                if current.updated_at > result.updated_at {
                    // History may have advanced while an expanded detail was
                    // loading. One bounded follow-up retrieves that newer state.
                    if attempt == 0 { continue }
                    taskDetailErrors[job.job_id] = "任务状态已更新，公开进度尚在同步，可以重试查询。"
                } else { taskDetailErrors[job.job_id] = nil }
                return
            }
        } catch { if generation == imageGeneration { taskDetailErrors[job.job_id] = "执行进度暂时无法同步，可以重试查询。" } }
    }

    func retryAcceptedTurn(_ turn: ReceptionTurn) async {
        guard let retry = acceptedTurnRetries[turn.turn_id], retry.conversationID == turn.conversation_id,
              !retryingTurns.contains(turn.turn_id) else { return }
        retryingTurns.insert(turn.turn_id)
        let generation = imageGeneration
        defer { if generation == imageGeneration { retryingTurns.remove(turn.turn_id) } }
        do {
            let (data, http) = try await response(Self.conversationPath(retry.conversationID) + "/turns", method: "POST", body: retry.body)
            let value = try JSONDecoder().decode(ReceptionTurn.self, from: data)
            guard generation == imageGeneration else { return }
            guard ((200..<300).contains(http.statusCode) || http.statusCode == 429), value.conversation_id == retry.conversationID,
                  value.turn_id == turn.turn_id, value.client_message_id == turn.client_message_id else { throw APIError(message: "回合归属校验失败") }
            remember(value)
            if (200..<300).contains(http.statusCode) || value.status != "accepted" { acceptedTurnRetries[value.turn_id] = nil }
            submissionErrors[retry.conversationID] = nil
            await refresh()
        } catch { if generation == imageGeneration { submissionErrors[retry.conversationID] = "消息仍已保存，本次继续排队尚未确认。请按原编号查询或重试。" } }
    }

    @discardableResult
    func createConversation(draft: String = "", movingImagesFrom source: String? = nil) async -> String? {
        guard !creating else { return nil }
        if let source, importingImages[source] != nil { return nil }
        creating = true; defer { creating = false }
        let originatingSelection = selection
        let generation = connectionGeneration
        do {
            let item: Conversation = try await request("/conversations", method: "POST", body: Data("{}".utf8))
            guard generation == connectionGeneration, !Task.isCancelled else { return nil }
            drafts[item.id] = draft
            if let source { imageDrafts[item.id] = imageDrafts.removeValue(forKey: source) ?? [] }
            conversations.insert(item, at: 0)
            if selection == originatingSelection { selection = item.id }
            finishAction(.create)
            return item.id
        } catch {
            if generation == connectionGeneration { actionNotice = .failure(.create, error) }
            return nil
        }
    }

    func send(_ text: String, cid: String) async -> Bool {
        do {
            _ = try await submitMessage(text, cid: cid)
            return true
        } catch { return false }
    }

    func submitMessage(_ text: String, cid: String) async throws -> ChatMessage? {
        guard !isSending(cid), importingImages[cid] == nil else {
            throw APIError(message: "本轮消息仍在提交，请稍后再试。")
        }
        sendingConversations.insert(cid); sending = true; sendingConversation = cid
        let generation = imageGeneration
        let imageIDs = Set((imageDrafts[cid] ?? []).map(\.id))
        defer {
            if generation == imageGeneration {
                sendingConversations.remove(cid); sending = !sendingConversations.isEmpty
                sendingConversation = sendingConversations.sorted().first
            }
        }
        do {
            let hasImages = !imageIDs.isEmpty
            let conversation = conversations.first { $0.id == cid } ?? (cachedSelection?.id == cid ? cachedSelection : nil)
            let routesAgents = desktopAgentRoutingAvailable && conversation?.platform == "desktop"
            guard conversation?.platform != "feishu" else { throw APIError(message: "请在对应的飞书私聊或群聊中回复。") }
            var reply: ChatMessage?
            var useAsyncTurns = asyncTurnsAvailable
            var body = try JSONEncoder().encode(["text": text])
            var parts: [[String: String]] = text.isEmpty ? [] : [["type": "text", "text": text]]
            if hasImages {
                guard imageAttachmentsAvailable else { throw APIError(message: "当前模式尚未启用图片，请移除图片后发送文字。") }
                guard await uploadImages(for: cid) else { throw APIError(message: "部分图片上传失败。请重试或移除后再发送。") }
                let attachments = (imageDrafts[cid] ?? []).compactMap(\.attachment)
                guard !attachments.isEmpty, attachments.count == imageDrafts[cid]?.count else { throw APIError(message: "图片尚未准备好，请重试。") }
                parts += attachments.map { ["type": "image", "attachment_id": $0.attachment_id] }
            }
            if hasImages || useAsyncTurns || acceptsImages(in: cid) || routesAgents || pendingMessages[cid] != nil {
                let fingerprint = try JSONSerialization.data(withJSONObject: [
                    "text": text, "parts": parts
                ], options: .sortedKeys)
                if let previous = pendingMessages[cid], previous.fingerprint == fingerprint {
                    body = previous.body
                    useAsyncTurns = previous.usesAsyncTurns
                } else {
                    let key = UUID().uuidString
                    var payload: [String: Any] = ["client_message_id": key]
                    if hasImages || !routesAgents { payload["parts"] = parts }
                    if !useAsyncTurns { payload["text"] = text }
                    body = try JSONSerialization.data(withJSONObject: payload)
                    pendingMessages[cid] = PendingMessage(fingerprint: fingerprint, key: key, body: body, usesAsyncTurns: useAsyncTurns)
                }
            }
            if useAsyncTurns {
                let (data, http) = try await response(Self.conversationPath(cid) + "/turns", method: "POST", body: body)
                let receipt = try? JSONDecoder().decode(ReceptionTurn.self, from: data)
                let accepted = (try? JSONSerialization.jsonObject(with: data) as? [String: Any])?["accepted"] as? Bool == true
                guard (200..<300).contains(http.statusCode) || (http.statusCode == 429 && accepted),
                      let receipt, receipt.conversation_id == cid,
                      receipt.client_message_id == pendingMessages[cid]?.key else {
                    throw APIError(message: http.statusCode == 409 ? "消息编号与内容冲突，未覆盖原消息。请核对原会话记录。" : "接收状态暂未确认；已保留草稿，再次发送会使用同一消息编号。")
                }
                guard generation == imageGeneration else { throw CancellationError() }
                remember(receipt)
                if http.statusCode == 429 {
                    acceptedTurnRetries[receipt.turn_id] = AcceptedTurnRetry(conversationID: cid, turnID: receipt.turn_id, body: body)
                }
            } else {
                let path = Self.conversationPath(cid) + "/messages"
                let saved: MessageReceipt = try await request(path, method: "POST", body: body)
                guard saved.saved else { throw APIError(message: "消息尚未保存，请重试。") }
                reply = saved.reply
            }
            guard generation == imageGeneration else { throw CancellationError() }
            imageDrafts[cid]?.removeAll { imageIDs.contains($0.id) }
            pendingMessages.removeValue(forKey: cid)
            if drafts[cid] == text { drafts[cid] = "" }
            submissionErrors[cid] = nil
            await refresh()
            return reply
        } catch {
            guard generation == imageGeneration else { throw CancellationError() }
            submissionErrors[cid] = DesktopNotice.failure(.send, error).text
            if !Task.isCancelled { await refresh() }
            throw error
        }
    }

    func stopExternal() async {
        guard !controlling else { return }
        controlling = true; defer { controlling = false }
        do {
            let identities = (bridge.external ?? []).map { ["pid": $0.pid, "fingerprint": $0.fingerprint] as [String: Any] }
            bridge = try await request("/bridge/stop-external", method: "POST", body: JSONSerialization.data(withJSONObject: ["processes": identities]))
            finishAction(.stop)
            for _ in 0..<12 {
                if !bridge.hasExternal { break }
                try await Task.sleep(nanoseconds: 500_000_000)
                bridge = try await request("/bridge")
            }
            if bridge.hasExternal { error = "停止请求已发送，进程尚未退出。请稍后刷新或在原终端检查。" }
        } catch { actionNotice = .failure(.stop, error) }
    }

    func restartBridge() async {
        controlling = true; defer { controlling = false }
        do {
            bridge = try await request("/bridge/restart", method: "POST")
            clearReadFailure(.bridge)
            finishAction(.restart)
        } catch { actionNotice = .failure(.restart, error) }
    }

    func controlBridge() async {
        controlling = true; defer { controlling = false }
        let stopping = bridge.running
        do {
            bridge = try await request("/bridge/\(stopping ? "stop" : "start")", method: "POST")
            clearReadFailure(.bridge)
            finishAction(stopping ? .stop : .start)
        } catch { actionNotice = .failure(stopping ? .stop : .start, error) }
    }
}

extension DesktopModel {
    func refreshImageCapabilities() async {
        let generation = imageGeneration
        capabilitiesLoaded = true
        do {
            let capabilities: AttachmentCapabilities = try await request("/capabilities")
            guard connected && generation == imageGeneration else { return }
            if Task.isCancelled { capabilitiesLoaded = false; return }
            imageAttachmentsAvailable = capabilities.features.contains("image_attachments")
            archiveAvailable = capabilities.features.contains("attachment_archives")
            pagedHistoryAvailable = capabilities.history_contract == "paged-v1" || capabilities.features.contains("paged_history")
            pagedConversationListAvailable = pagedHistoryAvailable && capabilities.features.contains("paged_conversations")
            recoveryAvailable = capabilities.features.contains("operator_recovery")
            memoryRetryAvailable = capabilities.features.contains("memory_retry")
            asyncTurnsAvailable = capabilities.features.contains("async_turns")
            multipleActivitiesAvailable = capabilities.features.contains("multiple_activities")
            desktopAgentRoutingAvailable = capabilities.features.contains("desktop_agent_routing")
            documentWatchAvailable = capabilities.features.contains("document_watch")
            if desktopAgentRoutingAvailable { try? await loadDesktopAgents() }
            if !capabilities.features.contains("entry_agent_permissions") { entryPermissionRows = nil }
        } catch {
            guard connected && generation == imageGeneration else { return }
            capabilitiesLoaded = false
            guard !Task.isCancelled, !DesktopNotice.isCancelled(error) else { return }
            recoveryAvailable = false; memoryRetryAvailable = false
            archiveAvailable = false; pagedHistoryAvailable = false; pagedConversationListAvailable = false
            imageAttachmentsAvailable = false; asyncTurnsAvailable = false; multipleActivitiesAvailable = false
        }
    }

    func loadEntryPermissions() async throws {
        let generation = connectionGeneration
        let snapshot: EntryPermissionSnapshot = try await request("/entry-agent-permissions")
        guard connected && generation == connectionGeneration else { throw APIError(message: "连接已切换，请重新载入。") }
        let previous = Dictionary(uniqueKeysWithValues: (entryPermissionRows ?? []).map { ($0.id, $0) })
        entryPermissionRows = snapshot.entries.map { row in
            if let saved = previous[row.id], saved.revision > row.revision { return saved }
            return row
        }
    }

    func saveEntryPermission(_ row: EntryPermissionRow, rule: EntryAgentRule?) async throws {
        let generation = connectionGeneration
        struct Edit: Encodable {
            let revision: Int
            let rule: EntryAgentRule?
            enum CodingKeys: CodingKey { case revision, rule }
            func encode(to encoder: Encoder) throws {
                var body = encoder.container(keyedBy: CodingKeys.self)
                try body.encode(revision, forKey: .revision)
                try body.encode(rule, forKey: .rule)
            }
        }
        let updated: EntryPermissionRow = try await request("/entry-agent-permissions/" + row.id, method: "PUT",
            body: JSONEncoder().encode(Edit(revision: row.revision, rule: rule)))
        guard connected && generation == connectionGeneration else { throw APIError(message: "连接已切换，请重新载入。") }
        if let i = entryPermissionRows?.firstIndex(where: { $0.id == updated.id }), updated.revision >= (entryPermissionRows?[i].revision ?? 0) {
            entryPermissionRows?[i] = updated
        }
    }

    func loadDesktopAgents() async throws {
        let generation = connectionGeneration
        let settings: DesktopAgentSettings = try await request("/desktop-agents")
        guard connected && generation == connectionGeneration else { return }
        if settings.revision >= (desktopAgents?.revision ?? 0) { desktopAgents = settings }
    }

    var deepSeekService: DesktopServiceStatus? { bridge.services?.first { $0.id == "loop" } }

    func loadDeepSeekSettings() async throws {
        let generation = connectionGeneration
        try await loadDesktopAgents()
        guard connected, generation == connectionGeneration else { return }
        let status: BridgeStatus = try await request("/bridge")
        guard connected, generation == connectionGeneration else { return }
        bridge = status
    }

    func saveDeepSeekKey(_ value: String) async throws {
        let generation = connectionGeneration
        let receipt: Saved = try await request("/desktop-agents/deepseek-key", method: "PUT",
                                               body: JSONEncoder().encode(["key": value]))
        guard connected, generation == connectionGeneration else { throw APIError(message: "连接已切换，请核对当前配置。") }
        guard receipt.saved else { throw APIError(message: "未收到密钥保存回执。") }
    }

    func saveDesktopAgents(_ draft: DesktopAgentSettings) async throws -> DesktopAgentSettings {
        let generation = connectionGeneration
        let settings: DesktopAgentSettings = try await request("/desktop-agents", method: "PUT", body: JSONEncoder().encode(draft))
        guard connected && generation == connectionGeneration else { throw APIError(message: "连接已切换，请重新载入设置。") }
        if settings.revision >= (desktopAgents?.revision ?? 0) { desktopAgents = settings }
        return settings
    }

    func acceptsImages(in cid: String) -> Bool {
        guard imageAttachmentsAvailable else { return false }
        guard desktopAgentRoutingAvailable, cid != "new" else { return true }
        return conversations.first(where: { $0.id == cid })?.platform == "desktop" ||
            (cachedSelection?.id == cid && cachedSelection?.platform == "desktop")
    }

    func addImageData(_ data: Data, filename: String, to key: String, clipboard: Bool = false) {
        guard connected, acceptsImages(in: key) else { error = "此会话暂不支持从本机发送图片。"; return }
        guard !isSending(key) && !creating else { error = "请等待当前消息发送完毕后再添加图片。"; return }
        do {
            let images = imageDrafts[key] ?? []
            guard images.count < ImageInputLimits.count else { throw APIError(message: "一条消息最多添加 4 张图片。") }
            let image = try ImageInputLimits.prepare(data, filename: filename, clipboard: clipboard)
            guard images.reduce(0, { $0 + $1.data.count }) + image.data.count <= ImageInputLimits.totalBytes else {
                throw APIError(message: "一条消息的图片总大小不能超过 20 MiB。")
            }
            imageDrafts[key, default: []].append(image)
            if key != "new" { startImageUpload(image.id, for: key) }
            finishAction(.attach)
        } catch { actionNotice = .failure(.attach, error) }
    }

    func addImageFile(_ url: URL, to key: String) {
        guard connected, acceptsImages(in: key) else { error = "此会话暂不支持从本机发送图片。"; return }
        guard !isSending(key) && !creating else { error = "请等待当前消息发送完毕后再添加图片。"; return }
        guard (imageDrafts[key] ?? []).count < ImageInputLimits.count else { error = "一条消息最多添加 4 张图片。"; return }
        guard url.isFileURL else { error = "请添加本地图片文件，暂不支持图片链接。"; return }
        let scoped = url.startAccessingSecurityScopedResource()
        defer { if scoped { url.stopAccessingSecurityScopedResource() } }
        do {
            let values = try url.resourceValues(forKeys: [.fileSizeKey, .isRegularFileKey])
            guard values.isRegularFile == true, let size = values.fileSize, size <= ImageInputLimits.fileBytes else {
                throw APIError(message: "请选择不超过 10 MiB 的图片文件。")
            }
            addImageData(try Data(contentsOf: url), filename: url.lastPathComponent, to: key)
        } catch { self.error = "无法读取这张图片，请重新选择本地文件。" }
    }

    func removeImage(_ id: UUID, from key: String) {
        guard !isSending(key) else { return }
        uploadTasks.removeValue(forKey: id)?.cancel()
        imageDrafts[key]?.removeAll { $0.id == id }
    }

    func retryImage(_ id: UUID, for key: String) {
        guard !isSending(key), key != "new" else { return }
        startImageUpload(id, for: key)
    }

    @discardableResult
    private func startImageUpload(_ id: UUID, for key: String) -> Task<Void, Never>? {
        if let task = uploadTasks[id] { return task }
        guard let image = imageDrafts[key]?.first(where: { $0.id == id }), image.attachment == nil else { return nil }
        let generation = imageGeneration
        changeImage(id, in: key) { $0.state = .uploading(0) }
        let task = Task { [weak self] in
            guard let self else { return }
            defer { if generation == self.imageGeneration { self.uploadTasks.removeValue(forKey: id) } }
            do {
                let metadata = try await self.uploadImage(image, cid: key) { [weak self] fraction in
                    Task { @MainActor in
                        guard let self, generation == self.imageGeneration else { return }
                        self.changeImage(id, in: key) { draft in
                            if case .uploading = draft.state { draft.state = .uploading(min(1, max(0, fraction))) }
                        }
                    }
                }
                guard !Task.isCancelled, generation == self.imageGeneration else { return }
                self.changeImage(id, in: key) { $0.attachment = metadata; $0.state = .ready }
            } catch {
                guard !Task.isCancelled, generation == self.imageGeneration else { return }
                self.changeImage(id, in: key) { $0.state = .failed(DesktopNotice.failure(.upload, error).detail) }
            }
        }
        uploadTasks[id] = task
        return task
    }

    private func changeImage(_ id: UUID, in key: String, _ change: (inout DraftImage) -> Void) {
        guard let index = imageDrafts[key]?.firstIndex(where: { $0.id == id }) else { return }
        change(&imageDrafts[key]![index])
    }

    private func uploadImages(for cid: String) async -> Bool {
        for image in imageDrafts[cid] ?? [] {
            if let task = startImageUpload(image.id, for: cid) { await task.value }
        }
        return (imageDrafts[cid] ?? []).allSatisfy { $0.attachment?.available == true }
    }

    static func imagePath(cid: String, aid: String? = nil, original: Bool = false) -> String {
        let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-_."))
        let conversation = cid.addingPercentEncoding(withAllowedCharacters: allowed) ?? ""
        let base = "/conversations/\(conversation)/attachments"
        guard let aid else { return base }
        return base + "/" + (aid.addingPercentEncoding(withAllowedCharacters: allowed) ?? "") + "?mode=" + (original ? "original" : "preview")
    }

    private func imageRequest(_ path: String, method: String = "GET") throws -> URLRequest {
        guard connected, let url = URL(string: "http://127.0.0.1:\(activePort)\(path)") else {
            throw AttachmentLoadError(message: "请先连接本地服务。", retryable: true)
        }
        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 45)
        request.httpMethod = method
        request.setValue(token, forHTTPHeaderField: "X-Desktop-Token")
        return request
    }

    func documentData(cid: String, aid: String) async throws -> Data {
        let request = try imageRequest(Self.imagePath(cid: cid, aid: aid, original: true), method: "GET")
        let (data, response) = try await imageTransport.data(for: request, delegate: ImageRequestDelegate())
        _ = try checkImageResponse(response)
        guard data.count <= 10 * 1024 * 1024 else { throw APIError(message: "文件超过下载大小限制。") }
        return data
    }

    private func checkImageResponse(_ response: URLResponse) throws -> HTTPURLResponse {
        guard let http = response as? HTTPURLResponse else { throw AttachmentLoadError(message: "图片服务响应无效。", retryable: true) }
        guard (200..<300).contains(http.statusCode) else {
            let message: String
            let retryable: Bool
            switch http.statusCode {
            case 401: message = "连接已失效，请重新连接。"; retryable = true
            case 403: message = "无权访问这张图片。"; retryable = false
            case 404, 410: message = "图片已失效或已移除。"; retryable = false
            case 413: message = "图片过大，请先缩小后重试。"; retryable = false
            case 400, 415, 422: message = "图片不符合要求，请转换为静态 JPEG、PNG 或 WebP。"; retryable = false
            case 409: message = "图片标识冲突，请移除后重新添加。"; retryable = false
            default: message = "图片服务暂不可用，请重试。"; retryable = true
            }
            throw AttachmentLoadError(message: message, retryable: retryable)
        }
        return http
    }

    private func uploadImage(_ image: DraftImage, cid: String, progress: @escaping @Sendable (Double) -> Void) async throws -> ImageAttachment {
        let boundary = "SAM-" + UUID().uuidString
        var request = try imageRequest(Self.imagePath(cid: cid), method: "POST")
        request.setValue("multipart/form-data; boundary=\(boundary)", forHTTPHeaderField: "Content-Type")
        let suffix = image.mimeType == "image/jpeg" ? "jpg" : image.mimeType == "image/webp" ? "webp" : "png"
        var body = Data("--\(boundary)\r\nContent-Disposition: form-data; name=\"upload_key\"\r\n\r\n\(image.id.uuidString)\r\n--\(boundary)\r\nContent-Disposition: form-data; name=\"file\"; filename=\"image.\(suffix)\"\r\nContent-Type: \(image.mimeType)\r\n\r\n".utf8)
        body.append(image.data); body.append(Data("\r\n--\(boundary)--\r\n".utf8))
        let (data, response) = try await imageTransport.upload(for: request, from: body, delegate: ImageRequestDelegate(progress: progress))
        _ = try checkImageResponse(response)
        let metadata = try JSONDecoder().decode(ImageAttachment.self, from: data)
        guard metadata.available, !metadata.attachment_id.isEmpty else { throw AttachmentLoadError(message: "图片尚未准备好，请重试。", retryable: true) }
        return metadata
    }

    func imageData(_ attachment: ImageAttachment, cid: String, original: Bool = false) async throws -> Data {
        guard attachment.available else { throw AttachmentLoadError(message: "图片已失效或无法使用。", retryable: false) }
        let request = try imageRequest(Self.imagePath(cid: cid, aid: attachment.attachment_id, original: original))
        let (data, response) = try await imageTransport.data(for: request, delegate: ImageRequestDelegate())
        let http = try checkImageResponse(response)
        guard ["image/jpeg", "image/png", "image/webp"].contains(http.mimeType ?? ""), data.count <= ImageInputLimits.fileBytes else {
            throw AttachmentLoadError(message: "图片响应格式无效。", retryable: false)
        }
        return data
    }
}

extension DesktopModel {
    func loadProjectWorkspace() async {
        let generation = connectionGeneration
        do {
            let value: ProjectWorkspace = try await request("/project-workspace")
            guard generation == connectionGeneration, value.revision >= (projectWorkspace?.revision ?? 0) else { return }
            projectWorkspace = value
            projectWorkspaceError = nil
        } catch {
            if generation == connectionGeneration { projectWorkspaceError = error.localizedDescription }
        }
    }

}
