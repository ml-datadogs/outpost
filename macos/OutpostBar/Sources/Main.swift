import AppKit
import Combine
import SwiftUI

private func nsColorForOverall(_ overall: String?) -> NSColor {
    switch overall {
    case "ok":
        return .systemGreen
    case "attention":
        return .systemYellow
    case "warning":
        return .systemOrange
    case "critical":
        return .systemRed
    default:
        return .secondaryLabelColor
    }
}

func makeStatusIcon(overall: String?, appearance: NSAppearance? = nil) -> NSImage {
    let size = NSSize(width: 21, height: 18)
    let image = NSImage(size: size, flipped: false) { _ in
        let drawBlock = {
            let cfg = NSImage.SymbolConfiguration(pointSize: 13.5, weight: .medium)
            if let sym = NSImage(systemSymbolName: "network", accessibilityDescription: "Outpost")?
                .withSymbolConfiguration(cfg)
            {
                let tinted = NSImage(size: sym.size, flipped: false) { rect in
                    sym.draw(in: rect)
                    NSColor.labelColor.set()
                    rect.fill(using: .sourceAtop)
                    return true
                }
                tinted.draw(in: NSRect(x: 1, y: 1.5, width: 15, height: 15))
            }
        }
        if let appearance {
            appearance.performAsCurrentDrawingAppearance(drawBlock)
        } else {
            drawBlock()
        }

        let cutoutRect = NSRect(x: 13.0, y: 1.0, width: 7.0, height: 7.0)
        NSGraphicsContext.current?.compositingOperation = .clear
        NSBezierPath(ovalIn: cutoutRect).fill()
        NSGraphicsContext.current?.compositingOperation = .sourceOver

        let dotRect = NSRect(x: 14.0, y: 2.0, width: 5.0, height: 5.0)
        nsColorForOverall(overall).setFill()
        NSBezierPath(ovalIn: dotRect).fill()
        return true
    }
    image.isTemplate = false
    return image
}

private final class StatusPanel: NSPanel {
    override var canBecomeKey: Bool { true }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    private var statusItem: NSStatusItem!
    private var panel: StatusPanel!
    private var effectView: NSVisualEffectView!
    private var hostingView: NSHostingView<PopoverView>!
    private var store: StatusStore!
    private var globalMonitor: Any?
    private var localKeyMonitor: Any?
    private var appearanceObserver: NSKeyValueObservation?
    private var cancellables: Set<AnyCancellable> = []
    private var lastStatus: PublicStatus?

    func applicationDidFinishLaunching(_ notification: Notification) {
        store = StatusStore(startLoop: true)

        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = statusItem.button {
            button.imagePosition = .imageLeading
            button.font = NSFont.monospacedDigitSystemFont(ofSize: 11.5, weight: .medium)
            button.target = self
            button.action = #selector(togglePanel(_:))
            appearanceObserver = button.observe(\.effectiveAppearance, options: [.new]) { [weak self] _, _ in
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    self.updateStatusItem(status: self.lastStatus)
                }
            }
        }

        buildPanel()

        store.onStatusChange = { [weak self] status in
            self?.updateStatusItem(status: status)
        }
        store.objectWillChange
            .receive(on: RunLoop.main)
            .sink { [weak self] _ in
                DispatchQueue.main.async {
                    self?.resizePanelToFit(keepTopEdge: true)
                }
            }
            .store(in: &cancellables)

        updateStatusItem(status: store.payload?.status)

        globalMonitor = NSEvent.addGlobalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown]) {
            [weak self] _ in
            guard let self, self.panel.isVisible else { return }
            self.hidePanel()
        }
        localKeyMonitor = NSEvent.addLocalMonitorForEvents(matching: [.keyDown]) { [weak self] event in
            if event.keyCode == 53, let self, self.panel.isVisible {
                self.hidePanel()
                return nil
            }
            return event
        }
    }

    func applicationDidResignActive(_ notification: Notification) {
        if panel.isVisible {
            hidePanel()
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        if let globalMonitor {
            NSEvent.removeMonitor(globalMonitor)
        }
        if let localKeyMonitor {
            NSEvent.removeMonitor(localKeyMonitor)
        }
    }

    private func buildPanel() {
        panel = StatusPanel(
            contentRect: NSRect(x: 0, y: 0, width: 428, height: 320),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.level = .popUpMenu
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .transient]
        panel.isMovableByWindowBackground = false

        effectView = NSVisualEffectView(frame: NSRect(x: 0, y: 0, width: 428, height: 320))
        effectView.material = .popover
        effectView.blendingMode = .behindWindow
        effectView.state = .active
        effectView.wantsLayer = true
        effectView.layer?.cornerRadius = 14
        effectView.layer?.cornerCurve = .continuous
        effectView.layer?.masksToBounds = true
        effectView.layer?.borderWidth = 1
        effectView.layer?.borderColor = NSColor.white.withAlphaComponent(0.14).cgColor

        hostingView = NSHostingView(rootView: PopoverView(store: store))
        hostingView.translatesAutoresizingMaskIntoConstraints = false
        effectView.addSubview(hostingView)
        NSLayoutConstraint.activate([
            hostingView.leadingAnchor.constraint(equalTo: effectView.leadingAnchor),
            hostingView.trailingAnchor.constraint(equalTo: effectView.trailingAnchor),
            hostingView.topAnchor.constraint(equalTo: effectView.topAnchor),
            hostingView.bottomAnchor.constraint(equalTo: effectView.bottomAnchor),
        ])

        panel.contentView = effectView
    }

    private func resizePanelToFit(keepTopEdge: Bool) {
        guard let hostingView, let effectView else { return }
        hostingView.layoutSubtreeIfNeeded()
        let measured = hostingView.fittingSize
        let size = NSSize(width: max(428, measured.width), height: max(120, measured.height))
        if keepTopEdge && panel.isVisible {
            var frame = panel.frame
            let top = frame.maxY
            frame.size = size
            frame.origin.y = top - size.height
            effectView.frame = NSRect(origin: .zero, size: size)
            panel.setFrame(frame, display: true)
        } else {
            effectView.frame = NSRect(origin: .zero, size: size)
            panel.setContentSize(size)
        }
    }

    private func updateStatusItem(status: PublicStatus?) {
        lastStatus = status
        guard let button = statusItem.button else { return }
        button.image = makeStatusIcon(overall: status?.overall, appearance: button.effectiveAppearance)
        button.title = status?.menuBarBadge ?? ""

        if let status {
            button.toolTip = "Outpost · \(status.overallTitle) (\(status.generatedAt))"
        } else {
            button.toolTip = "Outpost"
        }
    }

    @objc private func togglePanel(_ sender: AnyObject?) {
        if panel.isVisible {
            hidePanel()
        } else {
            showPanel()
        }
    }

    private func showPanel() {
        guard let button = statusItem.button, let btnWindow = button.window else { return }
        resizePanelToFit(keepTopEdge: false)
        let size = panel.frame.size

        let btnRect = btnWindow.convertToScreen(button.convert(button.bounds, to: nil))
        let visibleFrame = (btnWindow.screen ?? NSScreen.main)?.visibleFrame
            ?? NSRect(x: 0, y: 0, width: 1440, height: 900)

        var x = btnRect.midX - size.width / 2.0
        x = max(visibleFrame.minX + 8.0, min(x, visibleFrame.maxX - size.width - 8.0))
        let y = max(visibleFrame.minY + 8.0, btnRect.minY - size.height - 6.0)

        panel.setFrame(NSRect(x: x, y: y, width: size.width, height: size.height), display: true)
        NSApp.activate(ignoringOtherApps: true)
        panel.makeKeyAndOrderFront(nil)
    }

    private func hidePanel() {
        panel.orderOut(nil)
    }
}

@MainActor
private func runSelfTest() -> Int32 {
    let repoRoot = StatusStore.resolveRepoRoot()
    let sem = DispatchSemaphore(value: 0)
    var result: Result<(BridgePayload, Data), Error>!
    DispatchQueue.global(qos: .userInitiated).async {
        result = StatusStore.runBridgeSync(repoRoot: repoRoot, force: false, probeSurgeOnly: false)
        sem.signal()
    }
    if sem.wait(timeout: .now() + 50.0) == .timedOut {
        fputs("OutpostBar self-test failed: timeout\n", stderr)
        return 1
    }

    switch result! {
    case let .success((payload, _)):
        let overall = payload.status?.overall ?? "nil"
        let badge = payload.status?.menuBarBadge ?? ""
        let svcCount = payload.status?.services.count ?? 0
        let accCount = payload.status?.accounts.count ?? 0
        let icon = makeStatusIcon(overall: payload.status?.overall)
        guard icon.size.width > 0 && icon.size.height > 0 else {
            fputs("OutpostBar self-test failed: empty status icon\n", stderr)
            return 1
        }
        print(
            "OutpostBar self-test OK: overall=\(overall) badge='\(badge)' services=\(svcCount) accounts=\(accCount)"
        )
        return 0
    case let .failure(err):
        fputs("OutpostBar self-test failed: \(err.localizedDescription)\n", stderr)
        return 1
    }
}

@MainActor
private func runRenderPreview(outputPath: String) -> Int32 {
    let app = NSApplication.shared
    app.setActivationPolicy(.prohibited)

    let store = StatusStore(startLoop: false)
    if store.payload == nil {
        let repoRoot = StatusStore.resolveRepoRoot()
        if case let .success((decoded, _)) = StatusStore.runBridgeSync(
            repoRoot: repoRoot, force: false, probeSurgeOnly: false
        ) {
            store.payload = decoded
        }
    }

    let darkAppearance = NSAppearance(named: .darkAqua)
    let hosting = NSHostingView(rootView: PopoverView(store: store))
    hosting.appearance = darkAppearance
    hosting.translatesAutoresizingMaskIntoConstraints = false

    let container = NSView(frame: NSRect(x: 0, y: 0, width: 428, height: 320))
    container.appearance = darkAppearance
    container.wantsLayer = true
    container.layer?.backgroundColor = NSColor(calibratedRed: 0.11, green: 0.115, blue: 0.145, alpha: 1.0).cgColor
    container.layer?.cornerRadius = 14
    container.layer?.cornerCurve = .continuous
    container.layer?.masksToBounds = true
    container.layer?.borderWidth = 1
    container.layer?.borderColor = NSColor.white.withAlphaComponent(0.14).cgColor

    container.addSubview(hosting)
    NSLayoutConstraint.activate([
        hosting.leadingAnchor.constraint(equalTo: container.leadingAnchor),
        hosting.trailingAnchor.constraint(equalTo: container.trailingAnchor),
        hosting.topAnchor.constraint(equalTo: container.topAnchor),
        hosting.bottomAnchor.constraint(equalTo: container.bottomAnchor),
    ])

    let win = NSWindow(
        contentRect: NSRect(x: -10000, y: -10000, width: 428, height: 320),
        styleMask: [.borderless],
        backing: .buffered,
        defer: false
    )
    win.appearance = darkAppearance
    win.isOpaque = false
    win.backgroundColor = .clear
    win.contentView = container
    win.orderBack(nil)

    hosting.layoutSubtreeIfNeeded()
    let fit = hosting.fittingSize
    let size = NSSize(width: max(428, fit.width), height: max(120, fit.height))
    container.frame = NSRect(origin: .zero, size: size)
    win.setContentSize(size)
    win.layoutIfNeeded()
    RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.25))
    container.layoutSubtreeIfNeeded()

    let bounds = container.bounds
    guard let rep = container.bitmapImageRepForCachingDisplay(in: bounds) else {
        fputs("Failed to allocate bitmap rep\n", stderr)
        return 1
    }
    container.cacheDisplay(in: bounds, to: rep)
    guard let png = rep.representation(using: .png, properties: [:]) else {
        fputs("Failed to encode PNG\n", stderr)
        return 1
    }
    do {
        try png.write(to: URL(fileURLWithPath: outputPath))
        print("Rendered preview: \(Int(size.width))x\(Int(size.height)) -> \(outputPath)")
        return 0
    } catch {
        fputs("Failed to write preview PNG: \(error.localizedDescription)\n", stderr)
        return 1
    }
}

@MainActor
@main
enum OutpostBarMain {
    private static var retainedDelegate: AppDelegate?

    static func main() {
        let args = CommandLine.arguments
        if args.contains("--self-test") {
            exit(runSelfTest())
        }
        if let idx = args.firstIndex(of: "--render-preview"), idx + 1 < args.count {
            exit(runRenderPreview(outputPath: args[idx + 1]))
        }

        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let delegate = AppDelegate()
        retainedDelegate = delegate
        app.delegate = delegate
        app.run()
    }
}
