import SwiftUI
import AppKit

/// 同一份源码可构建为 SAM 或 cyberSAM；两者只有本地身份与默认外观不同。
enum ProductProfile {
    static let cyberSAMBundleIdentifiers: Set<String> = ["local.cybersam.desktop"]
    static var isCyberSAM: Bool {
        guard let bundleID = Bundle.main.bundleIdentifier else { return false }
        return cyberSAMBundleIdentifiers.contains(bundleID)
    }
    /// cyberSAM 以浅色为主风格，默认不跟随系统深色；SAM 保持跟随系统。
    static var defaultAppearance: AppearanceMode { isCyberSAM ? .light : .system }
    static var displayName: String { isCyberSAM ? "cyberSAM" : "SAM" }

    static var versionDescription: String {
        guard let version = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String,
              !version.isEmpty else { return "版本信息不可用" }
        guard let build = Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String,
              !build.isEmpty else { return version }
        return "\(version)（\(build)）"
    }
}

enum AppearanceMode: String, CaseIterable, Identifiable {
    case system, light, dark
    var id: String { rawValue }
    var title: String { switch self { case .system: return "跟随系统"; case .light: return "浅色"; case .dark: return "深色" } }
    var scheme: ColorScheme? { switch self { case .system: return nil; case .light: return .light; case .dark: return .dark } }
    var appearance: NSAppearance? { switch self { case .system: return nil; case .light: return NSAppearance(named: .aqua); case .dark: return NSAppearance(named: .darkAqua) } }
}

enum AccentStyle: String, CaseIterable, Identifiable {
    case neutral, blue, green, violet
    var id: String { rawValue }
    var title: String { switch self { case .neutral: return "中性"; case .blue: return "蓝色"; case .green: return "绿色"; case .violet: return "紫色" } }
    var color: Color { switch self { case .neutral: return .primary; case .blue: return Color(nsColor: .systemBlue); case .green: return Color(nsColor: .systemGreen); case .violet: return Color(nsColor: .systemPurple) } }
    func fiberColors(dark: Bool) -> (base: String, crest: String) {
        switch (self, dark) {
        case (.neutral, true): return ("#8b5cf6", "#d4c4ff")
        case (.neutral, false): return ("#7958a5", "#ad8bd1")
        case (.blue, true): return ("#5e8cff", "#b5d8ff")
        case (.blue, false): return ("#306ca4", "#6d9fbf")
        case (.green, true): return ("#328978", "#8bdec4")
        case (.green, false): return ("#397e6c", "#7aa995")
        case (.violet, true): return ("#7857c0", "#c7aff7")
        case (.violet, false): return ("#7958a5", "#a391be")
        }
    }
}

private struct WorkspaceAccentKey: EnvironmentKey {
    static let defaultValue: AccentStyle = .neutral
}

extension EnvironmentValues {
    var workspaceAccent: AccentStyle {
        get { self[WorkspaceAccentKey.self] }
        set { self[WorkspaceAccentKey.self] = newValue }
    }
}

@MainActor final class ThemeStore: ObservableObject {
    private let defaults: UserDefaults
    private static let nameKey = "opensam.profile.name"
    private static let avatarKey = "opensam.profile.avatar"
    @Published var assistantName: String {
        didSet {
            let name = assistantName.trimmingCharacters(in: .whitespacesAndNewlines)
            if name.isEmpty { defaults.removeObject(forKey: Self.nameKey) }
            else { defaults.set(name, forKey: Self.nameKey) }
        }
    }
    @Published private(set) var assistantAvatar: NSImage?
    @Published private(set) var importingAvatar = false
    var assistantProfile: AssistantProfile {
        AssistantProfile(customName: assistantName.trimmingCharacters(in: .whitespacesAndNewlines), avatar: assistantAvatar)
    }
    @Published var mode: AppearanceMode {
        didSet { defaults.set(mode.rawValue, forKey: "appearance.mode"); applyAppearance() }
    }
    @Published var accent: AccentStyle {
        didSet { defaults.set(accent.rawValue, forKey: "appearance.accent") }
    }
    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
        assistantName = defaults.string(forKey: Self.nameKey) ?? ""
        assistantAvatar = defaults.data(forKey: Self.avatarKey).flatMap(NSImage.init(data:))
        mode = AppearanceMode(rawValue: defaults.string(forKey: "appearance.mode") ?? "") ?? ProductProfile.defaultAppearance
        accent = AccentStyle(rawValue: defaults.string(forKey: "appearance.accent") ?? "") ?? .neutral
    }
    func importAvatar(from url: URL) async throws {
        guard !importingAvatar else { return }
        importingAvatar = true
        defer { importingAvatar = false }
        let png = try await Task.detached(priority: .userInitiated) { try AvatarThumbnail.read(url) }.value
        guard let image = NSImage(data: png) else { throw CocoaError(.fileReadCorruptFile) }
        defaults.set(png, forKey: Self.avatarKey)
        assistantAvatar = image
    }
    func removeAvatar() {
        defaults.removeObject(forKey: Self.avatarKey)
        assistantAvatar = nil
    }
    func applyAppearance() { NSApplication.shared.appearance = mode.appearance }
}

// Shared surface tokens. Text keeps native primary/secondary contrast in either appearance.
enum Palette {
    static func adaptive(light: CGFloat, dark: CGFloat) -> Color {
        adaptive(light: NSColor(calibratedWhite: light, alpha: 1), dark: NSColor(calibratedWhite: dark, alpha: 1))
    }
    private static func adaptive(light: NSColor, dark: NSColor) -> Color {
        Color(nsColor: NSColor(name: nil) { appearance in
            appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua ? dark : light
        })
    }
    static let paper = adaptive(light: 0.985, dark: 0)
    static let wash = adaptive(light: 0.945, dark: 0.055)
    static let line = Color.primary.opacity(0.10)
    static let controlHint = Color.primary.opacity(0.72)
    static let success = adaptive(light: NSColor(srgbRed: 0.08, green: 0.40, blue: 0.25, alpha: 1),
                                  dark: NSColor(srgbRed: 0.47, green: 0.86, blue: 0.62, alpha: 1))
    static let failure = adaptive(light: NSColor(srgbRed: 0.68, green: 0.11, blue: 0.16, alpha: 1),
                                  dark: NSColor(srgbRed: 1, green: 0.53, blue: 0.55, alpha: 1))
    static let localMessage = adaptive(light: NSColor(srgbRed: 0.65, green: 0.16, blue: 0.20, alpha: 1), dark: .systemRed)
    static let platformMessage = adaptive(light: NSColor(srgbRed: 0.12, green: 0.38, blue: 0.22, alpha: 1), dark: .systemGreen)
}

enum FeedbackTone: String, Decodable {
    case neutral, success, failure

    var color: Color {
        switch self {
        case .success: return Palette.success
        case .failure: return Palette.failure
        case .neutral: return .secondary
        }
    }

    var symbol: String? {
        switch self {
        case .success: return "checkmark.circle"
        case .failure: return "exclamationmark.circle"
        case .neutral: return nil
        }
    }

    static func phase(_ phase: String) -> Self {
        switch phase {
        case "done", "ready", "online", "polling", "succeeded", "complete", "completed", "answered", "sent", "parsed":
            return .success
        case "failed", "timed_out", "conflict", "unreadable", "dependency_missing", "limit_exceeded": return .failure
        default: return .neutral
        }
    }

    static func confirmed(_ flag: Bool?) -> Self { flag == true ? .success : .neutral }
}

struct FeedbackMessage: Equatable {
    let text: String
    let tone: FeedbackTone

    init(_ text: String, _ tone: FeedbackTone) {
        self.text = text
        self.tone = tone
    }
}

struct FeedbackLabel: View {
    let message: String
    let tone: FeedbackTone

    init(_ message: String, _ tone: FeedbackTone) {
        self.message = message
        self.tone = tone
    }

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 6) {
            if let symbol = tone.symbol {
                Image(systemName: symbol)
                    .accessibilityHidden(true)
            }
            Text(verbatim: message)
        }
        .foregroundStyle(tone.color)
    }
}

struct ConversationCardBackground: View {
    enum Kind { case message, selection }

    let kind: Kind
    var indicator: Color? = nil
    var indicatorEdge: Alignment = .trailing
    @Environment(\.workspaceAccent) private var accent
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let selected = kind == .selection
        let shape = RoundedRectangle(cornerRadius: selected ? 8 : 12)
        shape.fill(Color(nsColor: fill(dark: scheme == .dark, selected: selected)))
            .overlay(alignment: indicatorEdge) {
                if let indicator, !selected {
                    Rectangle().fill(indicator).frame(width: 3.5)
                }
            }
            .clipShape(shape)
            .overlay { shape.strokeBorder(Color.primary.opacity(selected ? 0.16 : 0.08), lineWidth: 1) }
            .allowsHitTesting(false)
            .accessibilityHidden(true)
    }

    private func fill(dark: Bool, selected: Bool) -> NSColor {
        // Blend into an opaque color so moving fibers cannot compete with text or selection.
        let pigment = UInt32(accent.fiberColors(dark: dark).base.dropFirst(), radix: 16) ?? 0x7958a5
        let base: CGFloat = dark ? 0.055 : 0.985
        let strength: CGFloat = selected ? (dark ? 0.31 : 0.26) : (dark ? 0.16 : 0.15)
        func channel(_ shift: UInt32) -> CGFloat {
            let accent = CGFloat((pigment >> shift) & 0xff) / 255
            return base + (accent - base) * strength
        }
        return NSColor(srgbRed: channel(16), green: channel(8), blue: channel(0), alpha: 1)
    }
}

struct ThemeRoot: ViewModifier {
    @EnvironmentObject var theme: ThemeStore
    func body(content: Content) -> some View {
        content.preferredColorScheme(theme.mode.scheme)
            .tint(theme.accent.color).accentColor(theme.accent.color)
            .environment(\.workspaceAccent, theme.accent)
            .environment(\.assistantProfile, theme.assistantProfile)
            .onAppear { theme.applyAppearance() }
    }
}

struct AppearanceView: View {
    var embedded = false
    @EnvironmentObject var theme: ThemeStore
    var close: (() -> Void)? = nil
    var body: some View {
        VStack(alignment: .leading, spacing: 28) {
            HStack {
                VStack(alignment: .leading, spacing: 8) {
                    Text("外观").font(.system(size: embedded ? 28 : 24, weight: .medium))
                }
                Spacer()
                if let close { Button("完成", action: close).keyboardShortcut(.cancelAction) }
            }
            AssistantProfileSettings()
            VStack(alignment: .leading, spacing: 14) {
                Text("主题").font(.system(size: 13, weight: .semibold))
                HStack(spacing: 14) {
                    ForEach(AppearanceMode.allCases) { mode in
                        Button { theme.mode = mode } label: {
                            VStack(spacing: 12) {
                                ThemePreview(mode: mode, accent: theme.accent.color)
                                    .frame(height: 104).clipShape(RoundedRectangle(cornerRadius: 9))
                                    .overlay(RoundedRectangle(cornerRadius: 9).stroke(theme.mode == mode ? theme.accent.color : Palette.line, lineWidth: theme.mode == mode ? 2 : 1))
                                HStack(spacing: 6) {
                                    Image(systemName: theme.mode == mode ? "checkmark.circle.fill" : "circle").foregroundStyle(theme.mode == mode ? theme.accent.color : .secondary)
                                    Text(mode.title)
                                }.font(.system(size: 12))
                            }.padding(3).contentShape(Rectangle())
                        }.buttonStyle(.plain).accessibilityLabel(mode.title).accessibilityValue(theme.mode == mode ? "已选择" : "未选择")
                    }
                }
                Text(theme.mode == .system ? "随 macOS 的浅色或深色外观自动切换。" : "始终使用\(theme.mode.title)外观，不受系统设置影响。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            VStack(alignment: .leading, spacing: 14) {
                Text("强调色").font(.system(size: 13, weight: .semibold))
                HStack(spacing: 12) {
                    ForEach(AccentStyle.allCases) { accent in
                        Button { theme.accent = accent } label: {
                            HStack(spacing: 7) {
                                Circle().fill(accent.color).frame(width: 13, height: 13)
                                Text(accent.title)
                                if theme.accent == accent { Image(systemName: "checkmark").font(.caption2) }
                            }.font(.system(size: 12)).padding(.horizontal, 12).padding(.vertical, 10)
                                .workspaceGlass(in: Capsule(), highlighted: theme.accent == accent)
                                .contentShape(Capsule())
                        }.buttonStyle(.plain).accessibilityLabel("\(accent.title)强调色").accessibilityValue(theme.accent == accent ? "已选择" : "未选择")
                    }
                }
                Text("用于背景、链接、开关与选中状态。服务状态保留原有含义。").font(.caption).foregroundStyle(.secondary)
            }
        }.padding(embedded ? 0 : 30).frame(width: embedded ? nil : 580)
    }
}

private struct ThemePreview: View {
    let mode: AppearanceMode
    let accent: Color
    var body: some View {
        GeometryReader { geometry in
            ZStack {
                miniature(dark: mode == .dark)
                if mode == .system {
                    miniature(dark: true).mask(alignment: .trailing) { Rectangle().frame(width: geometry.size.width / 2) }
                }
            }
        }.accessibilityHidden(true)
    }
    func miniature(dark: Bool) -> some View {
        let sidebarFill = Color(white: dark ? 0.13 : 0.925)
        let canvasFill = Color(white: dark ? 0.06 : 0.985)
        let inkStrong = dark ? Color.white.opacity(0.32) : Color.black.opacity(0.24)
        let inkSoft = dark ? Color.white.opacity(0.16) : Color.black.opacity(0.12)
        let composerFill = dark ? Color.white.opacity(0.10) : Color.white
        let composerStroke = dark ? Color.white.opacity(0.20) : Color.black.opacity(0.14)
        return HStack(spacing: 0) {
            VStack(alignment: .leading, spacing: 7) {
                HStack(spacing: 3) { ForEach(0..<3) { _ in Circle().fill(inkStrong).frame(width: 4, height: 4) } }.padding(.bottom, 8)
                RoundedRectangle(cornerRadius: 2).fill(inkStrong).frame(height: 5)
                RoundedRectangle(cornerRadius: 2).fill(inkSoft).frame(height: 5)
                Spacer()
            }.padding(10).frame(width: 45).background(sidebarFill)
            Rectangle().fill(inkSoft).frame(width: 0.5)
            VStack(alignment: .leading, spacing: 8) {
                RoundedRectangle(cornerRadius: 2).fill(inkStrong).frame(width: 45, height: 5)
                RoundedRectangle(cornerRadius: 2).fill(inkSoft).frame(height: 4)
                Spacer()
                HStack { Spacer(); Circle().fill(accent).frame(width: 10, height: 10) }
                    .padding(6)
                    .background(composerFill, in: RoundedRectangle(cornerRadius: 5))
                    .overlay(RoundedRectangle(cornerRadius: 5).strokeBorder(composerStroke, lineWidth: 0.75))
            }.padding(10).frame(maxWidth: .infinity)
        }.background(canvasFill)
            .environment(\.colorScheme, dark ? .dark : .light)
    }
}
