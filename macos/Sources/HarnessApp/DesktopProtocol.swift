import Foundation

struct ProjectWorkspace: Codable {
    let path: String
    let revision: Int
}

struct EntryModelLimit: Codable, Equatable {
    var allowed: [String]
    var defaultModel: String
    enum CodingKeys: String, CodingKey { case allowed, defaultModel = "default" }
}

struct EntryAgentRule: Codable, Equatable {
    var allowed: [String]
    var default_id: String
    var models: [String: EntryModelLimit]
}

struct EntryAgentOption: Decodable, Identifiable {
    let id, slot, name, alias, kind, model: String
    let models: [String]
    let custom_models, enabled, supported, configured: Bool
}

struct EntryPermissionRow: Decodable, Identifiable {
    let id, name, group, detail: String
    let revision: Int
    let inherited: Bool
    let rule: EntryAgentRule
    let agents: [EntryAgentOption]
    let unavailable: String?
    var status: String { unavailable != nil ? "接收器不可用" : inherited ? "沿用原设置" : rule.allowed.isEmpty ? "已关闭" : "单独配置" }
}

struct EntryPermissionSnapshot: Decodable { let entries: [EntryPermissionRow] }

struct DesktopAgentEntry: Codable, Equatable, Identifiable {
    var id: String = UUID().uuidString
    var name = ""
    var alias = ""
    var kind = "http"
    var enabled = true
    var url = ""
    var model = ""
    var native: String?
    var program: String?
    var directory: String?
    var profile: String?
    var saved_key: Bool?
    var key_env = ""
    var responsibility: String?
}

struct DesktopAgentSettings: Codable, Equatable {
    var revision: Int
    var default_id: String
    var agents: [DesktopAgentEntry]
    var issues: [String: String] = [:]

    enum CodingKeys: String, CodingKey { case revision, default_id, agents, issues }

    func encode(to encoder: Encoder) throws {
        var values = encoder.container(keyedBy: CodingKeys.self)
        try values.encode(revision, forKey: .revision)
        try values.encode(default_id, forKey: .default_id)
        try values.encode(agents, forKey: .agents)
    }
}
import Combine
import ImageIO
import UniformTypeIdentifiers

enum ConversationSource: String, CaseIterable {
    case all, desktop, group, direct

    var label: String {
        switch self {
        case .all: return "全部"
        case .desktop: return "本机"
        case .group: return "群聊"
        case .direct: return "单聊"
        }
    }

    func matches(_ conversation: Conversation) -> Bool {
        self == .all || self == conversation.historySource
    }
}

struct Conversation: Codable, Identifiable, Hashable {
    let id: String
    let platform: String
    let chat_id: String
    let title: String
    let is_direct: Int
    let session_id: String
    let updated_at: Double
    var source: String { platform == "desktop" ? "本机" : platform == "dingtalk" ? "钉钉" : platform == "weixin" ? "微信" : "飞书" }
    var isArchivedDocumentThread: Bool { platform == "feishu" && chat_id.hasPrefix("comment:") }
    var historySource: ConversationSource {
        if platform == "desktop" { return .desktop }
        return is_direct == 1 ? .direct : .group
    }
    var kind: String { historySource == .desktop ? "SAM" : historySource.label }
    var displayTitle: String {
        guard historySource == .group || historySource == .direct else { return title }
        let name = title.trimmingCharacters(in: .whitespacesAndNewlines)
        let idPattern = #"^(?:o[uc]_[\w-]+|cid[\w+/=-]{12,}|[0-9]{8,}|[a-f0-9-]{24,})$"#
        if name.isEmpty || name == chat_id || name.range(of: idPattern, options: [.regularExpression, .caseInsensitive]) != nil {
            return historySource == .direct ? "私聊会话" : "群聊会话"
        }
        return name
    }
}

struct ChatMessage: Codable, Identifiable, Equatable {
    let id: Int
    let role: String
    let sender_id: String
    let sender_name: String
    let corp_id: String
    let text: String
    let files: [String]
    let status: String
    let created_at: Double
    let execution: ExecutionRecord?
    var attachments: [ImageAttachment]? = nil
    var message_key: String? = nil
    var reception: ReceptionTurn? = nil
    var jobs: [EngineeringTask]? = nil
    var sender_display_name: String? = nil
    var reply_footer: String? = nil
    var signedText: String {
        guard let footer = reply_footer, !footer.isEmpty else { return text }
        return text.isEmpty ? footer : text + "\n\n" + footer
    }
    var showsAgentWork: Bool { role == "user" ? reception != nil || !(jobs ?? []).isEmpty : reception == nil && !(jobs ?? []).isEmpty }
    func usesAssistantProfile(builtinSenderID: String?) -> Bool {
        role == "assistant" && (!sender_id.hasPrefix("agent:") || sender_id == builtinSenderID)
    }
    // Present the current assistant name without rewriting historical message data.
    var author: String {
        if role == "assistant" { return sender_id.hasPrefix("agent:") ? sender_name : "SAM" }
        if let sender_display_name, !sender_display_name.isEmpty { return sender_display_name }
        return sender_name.isEmpty || sender_name == sender_id ? "用户" : sender_name
    }
}
/// Match replies by persisted identity, never by their position in an interleaved history.
struct ChatTurnDisplay: Identifiable {
    let id: Int
    var question: ChatMessage?
    var answers: [ChatMessage]
    var work: ChatMessage? { question ?? answers.first }

    static func group(_ messages: [ChatMessage]) -> [Self] {
        var groups: [Self] = []
        var owners: [String: Int] = [:]
        var jobOwners: [String: Int] = [:]
        for message in messages where message.role == "user" {
            groups.append(Self(id: message.id, question: message, answers: []))
            let index = groups.count - 1
            if let key = message.message_key { owners[key] = index; owners[key + ":reply"] = index }
            if let turn = message.reception {
                owners["turn:" + turn.turn_id + ":final"] = index
                turn.result_message_keys.forEach { owners[$0] = index }
            }
            for job in message.jobs ?? [] {
                jobOwners[job.job_id] = index
                if !job.result_message_key.isEmpty { owners[job.result_message_key] = index }
            }
        }
        for message in messages where message.role != "user" {
            let owner = message.message_key.flatMap { owners[$0] }
                ?? message.reception.flatMap { owners[$0.message_key] }
                ?? (message.jobs ?? []).compactMap { jobOwners[$0.job_id] }.first
            if let owner { groups[owner].answers.append(message) }
            else {
                groups.append(Self(id: message.id, question: nil, answers: [message]))
                let index = groups.count - 1
                if let turn = message.reception { owners[turn.message_key] = index }
                for job in message.jobs ?? [] { jobOwners[job.job_id] = index }
            }
        }
        return groups.sorted { $0.id < $1.id }
    }
}
struct ExecutionStep: Codable, Identifiable, Equatable {
    let id: Int
    let kind: String
    let title: String
    let text: String
    let status: String
    let updated_at: Double
    var item_key: String? = nil
}
struct ExecutionPage: Codable {
    let steps: [ExecutionStep]
    let has_older_steps: Bool
}
struct ExecutionRecord: Codable, Identifiable, Equatable {
    let id: String
    let state: String
    let started_at: Double
    let updated_at: Double
    let ended_at: Double?
    let steps: [ExecutionStep]
    let has_older_steps: Bool
    var active: Bool { state == "running" }
    var label: String {
        switch state {
        case "running":
            return steps.contains { $0.item_key == "local-followup-queue" && $0.status == "running" }
                ? "等待本机 Agent" : "处理中"
        case "completed": return "已完成"
        case "failed": return "处理失败"
        case "interrupted": return "处理已中断"
        default: return "状态待确认"
        }
    }
    var symbol: String {
        switch state {
        case "completed": return "checkmark.circle"
        case "failed": return "exclamationmark.circle"
        case "interrupted": return "pause.circle"
        default: return "clock"
        }
    }
    func elapsed(at now: Date) -> String {
        let seconds = max(0, Int((ended_at ?? now.timeIntervalSince1970) - started_at))
        return seconds < 60 ? "\(seconds) 秒" : "\(seconds / 60) 分 \(seconds % 60) 秒"
    }
}
struct ExternalProcess: Codable, Identifiable, Equatable {
    let pid: Int
    let started: String
    let mode: String
    let fingerprint: String
    var id: Int { pid }
}
struct ChannelHealth: Codable, Identifiable, Equatable {
    let platform: String
    let state: String
    let detail: String
    let changed_at: Double
    var id: String { platform }
    var result: String? = nil
    var result_at: Double? = nil
    var isPersonal: Bool { platform.hasPrefix("dingtalk-personal:") }
    var name: String {
        if isPersonal { return "钉钉个人 @订阅" }
        return platform == "dingtalk" ? "钉钉" : platform == "weixin" ? "微信" : "飞书"
    }
    var label: String {
        switch state {
        case "online": return "在线"
        case "failed": return "连接失败"
        case "connecting": return "连接中"
        case "disabled": return "未启用"
        case "stopped": return "已停止"
        default: return "连接待确认"
        }
    }
}
struct BridgeStatus: Codable, Equatable {
    let running: Bool
    let pid: Int?
    var external: [ExternalProcess]? = nil
    var channels: [ChannelHealth]? = nil
    var services: [DesktopServiceStatus]? = nil
    var hasExternal: Bool { !(external ?? []).isEmpty }
    var online: Bool { (channels ?? []).contains { $0.state == "online" } }
    var failed: Bool { (channels ?? []).contains { $0.state == "failed" } }
    var title: String {
        if !running && !hasExternal { return "IM 接收未开启" }
        if failed { return "平台连接异常" }
        if online { return (channels ?? []).filter { $0.state == "online" }.map { $0.name + "在线" }.joined(separator: " · ") }
        return "平台连接待确认"
    }
}
extension BridgeStatus {
    var dingTalkIssue: DesktopNotice? {
        guard running || hasExternal else { return nil }
        let rows = (channels ?? []).filter { $0.platform == "dingtalk" || $0.isPersonal }
        let issues = rows.filter { $0.state == "failed" || $0.state == "stopped" }
        if !issues.isEmpty {
            return DesktopNotice(title: "钉钉接收异常", detail: issues.map {
                "\($0.name)\($0.label)，请在服务设置中核对连接。"
            }.joined(separator: "\n"))
        }
        return nil
    }

    var lastPersonalFailure: ChannelHealth? {
        (channels ?? []).filter {
            $0.isPersonal && $0.result_at != nil &&
                ($0.result == "reply_failed" || $0.result == "delivery_unconfirmed")
        }.max { ($0.result_at ?? 0) < ($1.result_at ?? 0) }
    }
}
struct Health: Codable { let version: String; let session_enabled: Bool; let dingtalk_stream: Bool }

/// A cached online row must never outlive a lost control connection or receiver.
struct IMConnectionIndicator {
    let online: Bool
    let label: String
    static func resolve(platform: String, connected: Bool, reliable: Bool, bridge: BridgeStatus) -> Self {
        guard connected else { return Self(online: false, label: "未连接本地服务") }
        guard reliable else { return Self(online: false, label: "状态读取失败，连接待确认") }
        let channel = bridge.channels?.first { $0.platform == platform }
        guard bridge.running || bridge.hasExternal else {
            return Self(online: false, label: channel?.state == "disabled" ? "未启用" : "IM 接收未开启")
        }
        guard let channel else { return Self(online: false, label: "连接待确认") }
        return Self(online: channel.state == "online", label: channel.label)
    }
}
struct Entry: Codable, Equatable {
    var id = ""
    var name = ""
    var corp_id: String? = nil
    var corp_name: String? = nil
    var task_owner: String? = nil
}
struct Policy: Codable, Equatable {
    var group_mode = "allowlist"
    var direct_mode = "deny"
    var groups: [Entry] = []
    var users: [Entry] = []
}
struct Saved: Codable { let saved: Bool }
struct MessageReceipt: Decodable {
    let saved: Bool
    let reply: ChatMessage?
}
struct StartupEndpoint: Codable { let port: Int; let pid: Int32 }
struct StartupFailure: Decodable { let pid: Int32; let detail: String }
struct DesktopServiceStatus: Codable, Equatable, Identifiable {
    let id: String
    let name: String
    let state: String
    let detail: String
    var label: String {
        switch state {
        case "ready": return "已就绪"
        case "failed": return "异常"
        case "stopped": return "已停止"
        case "starting": return "检查中"
        case "unchecked": return "待检测"
        default: return "待启动"
        }
    }
}
struct APIError: LocalizedError {
    let message: String
    var statusCode: Int? = nil
    var errorDescription: String? { message }
}

struct DesktopNotice: Equatable {
    let title: String
    let detail: String
    var text: String { title + "\n" + detail }

    enum Operation: String {
        case bridge = "暂时无法刷新服务状态"
        case list = "暂时无法刷新对话列表"
        case messages = "暂时无法加载这段对话的消息"
        case older = "暂时无法加载更早的消息"
        case activity = "暂时无法刷新任务进度"
        case connect = "本地控制服务连接失败"
        case create = "新对话的创建结果尚未确认"
        case send = "消息提交遇到问题"
        case retry = "服务重试结果尚未确认"
        case start = "消息桥接的启动结果尚未确认"
        case stop = "消息桥接的停止结果尚未确认"
        case restart = "消息桥接的重启结果尚未确认"
        case attach = "无法添加附件"
        case upload = "附件上传未完成"

        var recovery: String {
            switch self {
            case .bridge: return "应用会自动重试。你也可以在「设置 → 服务管理」查看服务是否正在运行。"
            case .list: return "应用会自动刷新。你也可以点击对话记录旁的刷新按钮。"
            case .messages: return "应用会自动重试。你也可以重新打开这段对话，查看最新记录。"
            case .older: return "请稍后在这段对话顶部再次点击「加载更早的消息」。"
            case .activity: return "应用会自动重试。你可以稍后在这段对话中查看任务进度。"
            case .connect: return "请在「设置 → 连接设置」检查本地服务的连接，再重新连接。"
            case .create: return "请先刷新左侧对话列表。如果没有看到新对话，再点一次新建。"
            case .send: return "请先刷新这段对话，查看消息是否已出现，再决定是否重新发送。"
            case .retry, .start, .stop, .restart: return "请在「设置 → 服务管理」查看最新状态，再决定是否重试。"
            case .attach: return "请确认文件仍在原位置且可读取，然后重新选择。"
            case .upload: return "请在输入框的附件上点击重试，或移除附件后再发送。"
            }
        }
    }

    static func isCancelled(_ error: Error) -> Bool {
        if error is CancellationError { return true }
        let ns = error as NSError
        return ns.domain == NSURLErrorDomain && ns.code == NSURLErrorCancelled
    }

    static func failure(_ operation: Operation, _ error: Error) -> Self {
        let title = operation.rawValue
        let ns = error as NSError
        let reason: String
        if isCancelled(error) {
            reason = "应用在收到结果前结束了这次请求。"
        } else if ns.domain == NSURLErrorDomain {
            switch ns.code {
            case NSURLErrorTimedOut: reason = "本地服务没有在规定时间内回应。"
            case NSURLErrorCannotConnectToHost, NSURLErrorCannotFindHost: reason = "应用未能连上本地服务。"
            case NSURLErrorNetworkConnectionLost: reason = "等待回应时，与本地服务的连接中断了。"
            case NSURLErrorNotConnectedToInternet: reason = "当前网络连接不可用。"
            default: reason = "应用与本地服务通信时遇到了问题。"
            }
        } else if let api = error as? APIError {
            let detail = api.message.trimmingCharacters(in: .whitespacesAndNewlines)
            if detail.unicodeScalars.contains(where: { (0x3400...0x9fff).contains($0.value) }),
               detail.count <= 240, !detail.contains("\n"), !detail.contains("://"),
               !detail.hasPrefix("服务请求失败（") {
                if api.statusCode == nil && detail.contains("请") { return Self(title: title, detail: detail) }
                reason = detail.hasSuffix("。") ? detail : detail + "。"
            } else {
                switch api.statusCode ?? 0 {
                case 401, 403: reason = "本地服务拒绝了这次访问，请先检查连接授权。"
                case 404: reason = "服务未找到这项记录或功能。"
                case 409: reason = "服务中的记录已发生变化。"
                case 429: reason = "服务正在处理较多请求，需要稍等片刻。"
                case 408, 504: reason = "服务未能及时返回结果。"
                case 499: reason = "服务报告这次请求已取消。"
                case 500...599: reason = "本地服务处理请求时遇到了问题。"
                default:
                    let cancelled = ["cancelled", "canceled"].contains(detail.lowercased())
                    reason = cancelled ? "服务报告这次请求已取消。" : "应用未收到可以确认操作结果的回应。"
                }
            }
        } else if error is DecodingError {
            reason = "本地服务返回了应用无法读取的数据。"
        } else if ns.domain == NSCocoaErrorDomain && ns.code == NSFileReadNoPermissionError {
            reason = "应用没有读取所需文件的权限。"
        } else {
            reason = "应用未能完成这次操作。"
        }
        return Self(title: title, detail: reason + operation.recovery)
    }
}

struct ImageAttachment: Codable, Identifiable, Equatable {
    let attachment_id: String
    let mime_type: String
    let size: Int
    let width: Int
    let height: Int
    let status: String
    var preview_url: String? = nil
    var kind: String? = nil
    var filename: String? = nil
    var part_index: Int? = nil
    var id: String { attachment_id }
    var available: Bool { status == "ready" }
    var isDocument: Bool { kind == "file" || mime_type == "application/octet-stream" }
}

struct AttachmentCapabilities: Decodable {
    var history_contract: String?
    let features: [String]
}

/// Reception, engineering execution and delivery are independent business states.
struct ReceptionTurn: Codable, Equatable, Identifiable {
    let conversation_id: String
    let turn_id: String
    let client_message_id: String
    let message_key: String
    let status: String
    let status_url: String
    let result_message_keys: [String]
    let job_ids: [String]
    let context_update_id: String
    let error_code: String
    let updated_at: Double
    var id: String { turn_id }
    var active: Bool { ["accepted", "interpreting"].contains(status) }
    var label: String {
        switch status {
        case "accepted": return "等待接待"
        case "interpreting": return "正在接待"
        case "awaiting_user": return "等待你补充"
        case "answered": return context_update_id.isEmpty ? "已回复" : job_ids.isEmpty ? "工程补充已排队" : "补充已交接工程"
        case "engineering_queued": return "已交接工程"
        case "failed": return "接待失败"
        case "needs_reconciliation": return "接待状态待核对"
        default: return "接待状态待确认"
        }
    }
}

struct EngineeringProgress: Codable, Equatable, Identifiable {
    let key: String
    let kind: String
    let title: String
    let text: String
    let status: String
    let updated_at: Double
    var id: String { key }
}
struct EngineeringResult: Codable, Equatable { let status: String; let text: String }
struct TaskDelivery: Codable, Equatable, Identifiable {
    let delivery_id: String
    let channel: String
    let status: String
    let part_index: Int
    let part_count: Int
    let error_code: String
    let updated_at: Double
    var id: String { delivery_id }
}
struct EngineeringTask: Codable, Equatable, Identifiable {
    let conversation_id: String
    let job_id: String
    let status: String
    let created_at: Double
    let updated_at: Double
    var progress: [EngineeringProgress]
    let result_message_key: String
    let result: EngineeringResult?
    let delivery_status: String
    let deliveries: [TaskDelivery]
    let can_cancel: Bool
    let context_update_ids: [String]
    var id: String { job_id }
    var active: Bool { ["queued", "dispatching", "running"].contains(status) }
    var label: String { Self.label(status) }
    static func label(_ status: String) -> String {
        switch status {
        case "queued": return "工程已排队"
        case "dispatching": return "工程准备执行"
        case "running": return "工程执行中"
        case "succeeded": return "工程已完成"
        case "failed": return "工程失败"
        case "cancelled": return "工程已取消"
        case "needs_reconciliation": return "工程状态待核对"
        default: return "工程状态待确认"
        }
    }
    var deliveryLabel: String { Self.deliveryLabel(delivery_status) }
    static func deliveryLabel(_ status: String) -> String {
        switch status {
        case "not_created": return "结果尚未生成"
        case "pending": return "结果待送达"
        case "sending": return "正在发送结果"
        case "sent": return "结果已保存到本地或平台已接收"
        case "failed": return "结果送达失败"
        case "unknown": return "送达结果未知，未自动重发"
        default: return "送达状态待确认"
        }
    }
}
struct ActiveWorkItem: Codable, Equatable, Identifiable {
    let kind: String
    let conversation_id: String
    let turn_id: String
    let job_id: String
    let status: String
    let delivery_status: String
    let updated_at: Double
    var id: String { kind + ":" + (job_id.isEmpty ? turn_id : job_id) }
    var active: Bool { kind == "reception" ? ["accepted", "interpreting"].contains(status) : ["queued", "dispatching", "running"].contains(status) }
}
struct ActiveWorkPage: Codable { let items: [ActiveWorkItem]; let has_more: Bool }

struct ConversationHistory {
    var messages: [ChatMessage]
    var hasOlder: Bool
}

struct PendingMessage {
    let fingerprint: Data
    let key: String
    let body: Data
    let usesAsyncTurns: Bool
}
struct AcceptedTurnRetry {
    let conversationID: String
    let turnID: String
    let body: Data
}

enum ImageUploadState: Equatable {
    case pending, uploading(Double), failed(String), ready
}

struct DraftImage: Identifiable {
    let id: UUID
    let filename: String
    let mimeType: String
    let data: Data
    let thumbnail: Data
    let width: Int
    let height: Int
    var state: ImageUploadState = .pending
    var attachment: ImageAttachment? = nil
}

enum ImageInputLimits {
    static let count = 4
    static let fileBytes = 10 * 1024 * 1024
    static let totalBytes = 20 * 1024 * 1024
    static let pixels = 16_000_000

    /// Inspect bytes and match a selected file's extension before decoding.
    static func prepare(_ input: Data, filename: String, clipboard: Bool = false) throws -> DraftImage {
        guard !input.isEmpty, input.count <= (clipboard ? 64 * 1024 * 1024 : fileBytes) else {
            throw APIError(message: "单张图片不能超过 10 MiB，请先缩小图片。")
        }
        guard let source = CGImageSourceCreateWithData(input as CFData, [kCGImageSourceShouldCache: false] as CFDictionary),
              CGImageSourceGetCount(source) == 1,
              let rawType = CGImageSourceGetType(source) as String?,
              let properties = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any],
              let width = properties[kCGImagePropertyPixelWidth] as? Int,
              let height = properties[kCGImagePropertyPixelHeight] as? Int,
              width > 0, height > 0, width <= pixels / height else {
            throw APIError(message: "图片无法读取、含多帧或超过 1600 万像素，请转换为静态 JPEG、PNG 或 WebP。")
        }
        let types = [UTType.jpeg.identifier: "image/jpeg", UTType.png.identifier: "image/png", UTType.webP.identifier: "image/webp"]
        var bytes = input
        let mime: String
        if let accepted = types[rawType] { mime = accepted }
        else if clipboard && rawType == UTType.tiff.identifier,
                let image = CGImageSourceCreateImageAtIndex(source, 0, [kCGImageSourceShouldCache: false] as CFDictionary) {
            bytes = try png(image); mime = "image/png"
        } else { throw APIError(message: "请先转换为静态 JPEG、PNG 或 WebP，再添加图片。") }
        let suffix = mime == "image/jpeg" ? "jpg" : mime == "image/webp" ? "webp" : "png"
        let localName = URL(fileURLWithPath: filename).lastPathComponent
        let storedName: String
        if clipboard {
            // Clipboard image data has no original filename. A TIFF conversion
            // explicitly creates a PNG; selected files never take this path.
            storedName = URL(fileURLWithPath: localName).deletingPathExtension().lastPathComponent + "." + suffix
        } else {
            let ext = URL(fileURLWithPath: localName).pathExtension.lowercased()
            let declared = ["jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"][ext]
            guard declared == mime else { throw APIError(message: "图片内容与文件扩展名不一致，请正确导出为 JPEG、PNG 或 WebP 后重新选择。") }
            storedName = localName
        }
        guard bytes.count <= fileBytes else { throw APIError(message: "单张图片不能超过 10 MiB，请先缩小图片。") }
        let options: [CFString: Any] = [kCGImageSourceCreateThumbnailFromImageAlways: true,
            kCGImageSourceCreateThumbnailWithTransform: true, kCGImageSourceThumbnailMaxPixelSize: 360,
            kCGImageSourceShouldCacheImmediately: true]
        guard let thumbnail = CGImageSourceCreateThumbnailAtIndex(source, 0, options as CFDictionary) else {
            throw APIError(message: "无法生成图片预览，请换一张图片。")
        }
        return DraftImage(id: UUID(), filename: storedName,
            mimeType: mime, data: bytes, thumbnail: try png(thumbnail), width: width, height: height)
    }

    private static func png(_ image: CGImage) throws -> Data {
        let data = NSMutableData()
        guard let destination = CGImageDestinationCreateWithData(data, UTType.png.identifier as CFString, 1, nil) else {
            throw APIError(message: "无法转换图片。")
        }
        CGImageDestinationAddImage(destination, image, nil)
        guard CGImageDestinationFinalize(destination) else { throw APIError(message: "无法转换图片。") }
        return data as Data
    }
}

struct AttachmentLoadError: LocalizedError {
    let message: String
    let retryable: Bool
    var errorDescription: String? { message }
}

/// Never follow an attachment redirect with the local control token.
final class ImageRequestDelegate: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    let progress: (@Sendable (Double) -> Void)?
    init(progress: (@Sendable (Double) -> Void)? = nil) { self.progress = progress }
    func urlSession(_ session: URLSession, task: URLSessionTask, didSendBodyData bytesSent: Int64,
                    totalBytesSent: Int64, totalBytesExpectedToSend: Int64) {
        if totalBytesExpectedToSend > 0 { progress?(Double(totalBytesSent) / Double(totalBytesExpectedToSend)) }
    }
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

struct AgentActivity: Decodable, Equatable {
    let execution: ActivityExecution?
}
struct ActivityExecution: Decodable, Equatable {
    let id: String
    let conversation_id: String
    let state: String
    let started_at: Double
    let updated_at: Double
    let ended_at: Double?
    let kind: String?
}
