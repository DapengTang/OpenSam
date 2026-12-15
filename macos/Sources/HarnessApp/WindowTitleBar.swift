import AppKit
import SwiftUI

/// Keep the title visually hidden, but give AppKit the actual title bar.
/// A transparent full-size SwiftUI host otherwise receives the title-bar clicks.
struct WindowTitleBar: NSViewRepresentable {
    let background: NSColor

    func makeNSView(context: Context) -> Anchor { Anchor() }

    func updateNSView(_ view: Anchor, context: Context) {
        view.paper = background
    }

    final class Anchor: NSView {
        var paper: NSColor = .windowBackgroundColor {
            didSet { if oldValue != paper { window?.backgroundColor = paper } }
        }

        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            let center = NotificationCenter.default
            center.removeObserver(self)
            guard let window else { return }
            // macOS may restore a window directly into full screen.
            for event in [NSWindow.didBecomeKeyNotification, NSWindow.didExitFullScreenNotification] {
                center.addObserver(self, selector: #selector(windowReady(_:)), name: event, object: window)
            }
            configure()
        }

        @objc private func windowReady(_ notification: Notification) { configure() }

        private func configure() {
            // Wait for SwiftUI to finish applying the scene's initial window style.
            DispatchQueue.main.async { [weak self] in
                guard let self, let window = self.window,
                      window.styleMask.contains(.titled), !window.styleMask.contains(.fullScreen)
                else { return }
                window.titleVisibility = .hidden
                window.titlebarAppearsTransparent = true
                window.titlebarSeparatorStyle = .none
                window.backgroundColor = self.paper
                if window.styleMask.contains(.fullSizeContentView) {
                    let frame = window.frame
                    window.styleMask.remove(.fullSizeContentView)
                    // AppKit preserves content size on a mask change. Preserve the
                    // saved outer frame instead, including on repeated launches.
                    window.setFrame(frame, display: true)
                }
            }
        }
    }
}

/// SwiftUI already supplies Close, Minimize and Zoom in the Window menu.
/// Route the full-screen shortcut to the active document window only.
struct WindowFullScreenCommand: Commands {
    var body: some Commands {
        CommandGroup(after: .windowSize) {
            Button("切换全屏幕") {
                guard let window = NSApp.keyWindow, window.canBecomeMain,
                      window.attachedSheet == nil, window.styleMask.contains(.resizable)
                else { return }
                window.toggleFullScreen(nil)
            }
            .keyboardShortcut("f", modifiers: [.control, .command])
        }
    }
}
