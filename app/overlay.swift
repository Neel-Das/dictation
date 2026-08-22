// overlay.swift — the recording waveform shown at the top of the screen.
//
// Runs as a SEPARATE process from dictate.py for two reasons:
//   1. dictate.py's main thread is blocked in Carbon's RunApplicationEventLoop
//      for the global hotkey; AppKit needs its own NSApplication run loop.
//   2. If the overlay ever hangs or crashes, dictation keeps working.
//
// dictate.py spawns it on record start and writes one float per line to stdin
// (0.0–1.0 mic level). Closing stdin / killing the process removes the overlay.
//
// CRITICAL: this window must never take keyboard focus, or the transcript would
// paste into the overlay's app instead of whatever the user was typing in.
// Hence .nonactivatingPanel + .accessory activation policy + ignoresMouseEvents.

import Cocoa

let BAR_COUNT = 28
let BAR_W: CGFloat = 3
let BAR_GAP: CGFloat = 2.5
let PILL_W: CGFloat = 172
let PILL_H: CGFloat = 34
let TOP_MARGIN: CGFloat = 14   // gap below the menu bar; raise to sit lower

final class WaveView: NSView {
    private var levels = [CGFloat](repeating: 0, count: BAR_COUNT)   // displayed
    private var targets = [CGFloat](repeating: 0, count: BAR_COUNT)  // goal
    private var phase: CGFloat = 0
    var level: CGFloat = 0   // set from the stdin thread

    override var isFlipped: Bool { false }

    func tick() {
        // Shift history left, newest sample on the right.
        targets.removeFirst()
        targets.append(min(1, level))
        // Ease displayed heights toward targets so it looks fluid, not jumpy.
        for i in 0..<BAR_COUNT {
            levels[i] += (targets[i] - levels[i]) * 0.35
        }
        phase += 0.12
        needsDisplay = true
    }

    override func draw(_ dirtyRect: NSRect) {
        guard let ctx = NSGraphicsContext.current?.cgContext else { return }
        ctx.clear(dirtyRect)

        // Translucent dark pill.
        let pill = NSBezierPath(roundedRect: bounds, xRadius: bounds.height / 2,
                                yRadius: bounds.height / 2)
        NSColor(calibratedWhite: 0.08, alpha: 0.82).setFill()
        pill.fill()
        NSColor(calibratedWhite: 1, alpha: 0.10).setStroke()
        pill.lineWidth = 1
        pill.stroke()

        let totalW = CGFloat(BAR_COUNT) * BAR_W + CGFloat(BAR_COUNT - 1) * BAR_GAP
        var x = (bounds.width - totalW) / 2
        let midY = bounds.height / 2
        let maxH = bounds.height - 12

        for i in 0..<BAR_COUNT {
            // Idle shimmer so it reads as "listening" even in silence.
            let idle = 0.06 + 0.03 * sin(phase + CGFloat(i) * 0.45)
            let amp = max(idle, levels[i])
            let h = max(3, amp * maxH)
            let rect = NSRect(x: x, y: midY - h / 2, width: BAR_W, height: h)
            let bar = NSBezierPath(roundedRect: rect, xRadius: BAR_W / 2,
                                   yRadius: BAR_W / 2)
            // Brighter toward the newest (right-hand) bars.
            let t = CGFloat(i) / CGFloat(BAR_COUNT - 1)
            NSColor(calibratedRed: 0.40 + 0.35 * t, green: 0.75 + 0.15 * t,
                    blue: 1.0, alpha: 0.75 + 0.25 * t).setFill()
            bar.fill()
            x += BAR_W + BAR_GAP
        }
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    var panel: NSPanel!
    var view: WaveView!

    func applicationDidFinishLaunching(_ note: Notification) {
        let screen = NSScreen.main ?? NSScreen.screens[0]
        // visibleFrame excludes the menu bar (and the notch area on MacBooks),
        // so the pill sits below it rather than crowding the top edge.
        let f = screen.visibleFrame
        let rect = NSRect(x: f.midX - PILL_W / 2,
                          y: f.maxY - PILL_H - TOP_MARGIN,
                          width: PILL_W, height: PILL_H)

        panel = NSPanel(contentRect: rect,
                        styleMask: [.borderless, .nonactivatingPanel],
                        backing: .buffered, defer: false)
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.level = .statusBar            // above normal windows, below alerts
        panel.ignoresMouseEvents = true     // clicks pass through to the app below
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary,
                                    .stationary, .ignoresCycle]
        panel.hidesOnDeactivate = false

        view = WaveView(frame: NSRect(origin: .zero,
                                      size: NSSize(width: PILL_W, height: PILL_H)))
        panel.contentView = view
        panel.orderFrontRegardless()        // show WITHOUT activating this app

        Timer.scheduledTimer(withTimeInterval: 1.0 / 60, repeats: true) { _ in
            self.view.tick()
        }
        readLevels()
    }

    /// Read newline-delimited floats from stdin on a background thread.
    /// EOF (parent closed the pipe or died) exits, so the overlay can't linger.
    private func readLevels() {
        Thread.detachNewThread {
            while let line = readLine(strippingNewline: true) {
                if let v = Double(line) {
                    DispatchQueue.main.async { self.view.level = CGFloat(v) }
                }
            }
            DispatchQueue.main.async { NSApp.terminate(nil) }
        }
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)   // no Dock icon, never becomes frontmost
let delegate = AppDelegate()
app.delegate = delegate
app.run()
