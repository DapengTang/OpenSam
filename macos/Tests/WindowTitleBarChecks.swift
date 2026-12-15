import AppKit
import SwiftUI

/// Real SwiftUI scene, but no DesktopModel, receiver, credentials or live user content.
/// All events are queued in the fixture process, never posted to the system.
@main
struct WindowTitleBarChecks: App {
    @State private var settings = false
    @State private var text = "输入区"

    init() {
        setbuf(stdout, nil)
        NSApplication.shared.setActivationPolicy(.regular)
        NSApplication.shared.activate(ignoringOtherApps: true)
        DispatchQueue.global().asyncAfter(deadline: .now() + 30) { exit(2) }
    }

    var body: some Scene {
        WindowGroup("OpenSam · 窗口测试") {
            VStack {
                if settings { Text("设置") } else { Text("新对话") }
                Spacer()
                TextField("输入", text: $text)
            }
            .frame(minWidth: 400, minHeight: 280)
            .background(Color.black.ignoresSafeArea())
            .background { WindowTitleBar(background: .black).frame(width: 0, height: 0) }
            .task { await exercise() }
        }
        .windowStyle(.hiddenTitleBar)
        .defaultSize(width: 680, height: 460)
        .commands {
            CommandGroup(replacing: .newItem) { Button("新建对话") {}.keyboardShortcut("n") }
            WindowFullScreenCommand()
        }
    }

    @MainActor private func waitFor(_ description: String, _ ready: () -> Bool) async {
        for _ in 0..<70 {
            if ready() { return }
            try? await Task.sleep(for: .milliseconds(50))
        }
        precondition(ready(), description)
    }

    @MainActor private func focus(_ window: NSWindow) async {
        NSApp.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
        await waitFor("Window focus") { NSApp.isActive && window.isKeyWindow }
        NSApp.mainMenu?.update()
    }

    @MainActor private func shortcut(_ window: NSWindow, _ key: String, _ code: UInt16, control: Bool = false) {
        let event = NSEvent.keyEvent(with: .keyDown, location: .zero,
            modifierFlags: control ? [.control, .command] : .command,
            timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: window.windowNumber, context: nil,
            characters: control ? "\u{6}" : key, charactersIgnoringModifiers: key, isARepeat: false, keyCode: code)!
        precondition(NSApp.mainMenu!.performKeyEquivalent(with: event), "Missing window shortcut: \(key)")
    }

    @MainActor private func doubleClick(_ window: NSWindow, fraction: CGFloat) async {
        let top = window.frame.height
        let inset = top - window.contentLayoutRect.maxY
        precondition(inset > 0 && window.contentView!.frame.maxY <= top - inset + 1)
        let point = NSPoint(x: window.frame.width * fraction, y: top - inset / 2)
        for count in 1...2 {
            for type in [NSEvent.EventType.leftMouseDown, .leftMouseUp] {
                let event = NSEvent.mouseEvent(with: type, location: point, modifierFlags: [],
                    timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: window.windowNumber,
                    context: nil, eventNumber: count, clickCount: count, pressure: type == .leftMouseDown ? 1 : 0)!
                NSApp.postEvent(event, atStart: false)
            }
        }
        try? await Task.sleep(for: .milliseconds(750))
    }

    @MainActor private func exercise() async {
        try? await Task.sleep(for: .milliseconds(650))
        guard let window = NSApp.windows.first(where: { $0.isVisible && $0.styleMask.contains(.titled) }),
              let visible = window.screen?.visibleFrame else {
            fatalError("Start the check from a logged-in Mac desktop.")
        }
        window.makeKeyAndOrderFront(nil)
        let initial = NSRect(x: round(visible.midX - 340), y: round(visible.midY - 230), width: 680, height: 460)
        window.setFrame(initial, display: true)
        precondition(window.isMovable && !window.isMovableByWindowBackground)
        precondition(window.titleVisibility == .hidden && window.titlebarSeparatorStyle == .none)
        for button in [NSWindow.ButtonType.closeButton, .miniaturizeButton, .zoomButton] {
            precondition(window.standardWindowButton(button)?.isEnabled == true)
        }
        let action = UserDefaults.standard.string(forKey: "AppleActionOnDoubleClick") ?? "Maximize"
        print("Native title bar, resizable window and controls ready. Double click: \(action)")
        await doubleClick(window, fraction: 0.25)
        switch action.lowercased() {
        case "minimize", "miniaturize":
            precondition(window.isMiniaturized)
            window.deminiaturize(nil)
        case "none":
            precondition(window.frame == initial && !window.isMiniaturized)
        default:
            precondition(window.frame.width > initial.width && window.frame.height > initial.height)
            settings = true
            try? await Task.sleep(for: .milliseconds(250))
            await doubleClick(window, fraction: 0.75)
            precondition(window.frame == initial, "Restore must preserve position and size")
        }
        try? await Task.sleep(for: .milliseconds(550))
        print("Double-click behavior passed")
        await focus(window)
        shortcut(window, "m", 46)
        await waitFor("Command-M") { window.isMiniaturized }
        try? await Task.sleep(for: .milliseconds(700))
        window.deminiaturize(nil)
        await waitFor("Restore from Dock") { !window.isMiniaturized && window.isVisible }
        print("Minimize and restore passed")
        try? await Task.sleep(for: .milliseconds(750))
        for entering in [true, false] {
            await focus(window)
            shortcut(window, "f", 3, control: true)
            await waitFor("Control-Command-F") { window.styleMask.contains(.fullScreen) == entering }
            // The mask can change before the Space animation has completed.
            try? await Task.sleep(for: .milliseconds(1450))
            precondition(window.styleMask.contains(.fullScreen) == entering)
        }
        precondition(!window.styleMask.contains(.fullSizeContentView))
        precondition(window.frame == initial)
        print("Full screen and restore passed")
        await focus(window)
        shortcut(window, "w", 13)
        await waitFor("Command-W") { !window.isVisible }
        print("Close passed")
        exit(0)
    }
}
