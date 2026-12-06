// Phial for the Dock: a native window around the Phial server. It starts the server (uv run server.py) when
// it isn't already running, shows http://localhost:8790 in a web view, and stops the server it started on quit.
// It stands on its own: a watchdog checks the server every few seconds and starts (or restarts) one of its own if
// the server it was using goes away, whoever started it, then reloads the page where you were.
// Built by mac/build.sh into ~/Applications/Phial.app, which records where this project lives (PhialProjectDir).
import AppKit
import WebKit

let home = FileManager.default.homeDirectoryForCurrentUser.path
let projectDir = Bundle.main.object(forInfoDictionaryKey: "PhialProjectDir") as? String ?? "\(home)/Projects/phial"
let address = URL(string: "http://127.0.0.1:8790/")!
let logPath = "\(home)/Library/Logs/Phial.log"

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandler {
    var window: NSWindow!
    var web: WKWebView!
    var server: Process?
    var starting = false
    var watchdog: Timer?
    var gaveUp = false    // after a failed start, wait for Reload (⌘R) instead of retrying forever
    var offline = false   // after a failed start, retry with uv --offline (uses the packages it already has)

    func applicationDidFinishLaunching(_ note: Notification) {
        buildMenu()
        let config = WKWebViewConfiguration()
        config.userContentController.add(self, name: "phial")  // the focus timer: Dock badge and bounce
        config.mediaTypesRequiringUserActionForPlayback = []    // focus music starts with the timer
        config.applicationNameForUserAgent = "Version/18.0 Safari/605.1.15"  // so YouTube's player loads
        web = WKWebView(frame: .zero, configuration: config)
        web.navigationDelegate = self
        web.uiDelegate = self
        web.allowsBackForwardNavigationGestures = true
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1240, height: 820),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
                          backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false  // closing only hides it: the Dock icon brings it back
        window.title = "Phial"
        window.minSize = NSSize(width: 760, height: 520)
        window.contentView = web
        window.setFrameAutosaveName("PhialMain")
        if !window.setFrameUsingName("PhialMain") { window.center() }
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        web.loadHTMLString(loadingPage("Starting Phial…"), baseURL: nil)

        Task { await self.ensureServer(reload: address) }
        watchdog = Timer.scheduledTimer(withTimeInterval: 5, repeats: true) { [weak self] _ in
            guard let self = self, !self.starting, !self.gaveUp else { return }
            Task {
                if await self.serverUp() { return }
                // the server went away (it crashed, or it belonged to something that has quit): bring up our own
                let here = await MainActor.run { self.web.url?.host == "127.0.0.1" ? self.web.url : nil }
                await MainActor.run { self.web.loadHTMLString(self.loadingPage("Restarting Phial…"), baseURL: nil) }
                await self.ensureServer(reload: here ?? address)
            }
        }
    }

    // Use the server if it's up; otherwise start ours and wait for it, then show `reload`.
    func ensureServer(reload: URL) async {
        await MainActor.run { self.starting = true }
        defer { Task { @MainActor in self.starting = false } }
        if await serverUp() { await MainActor.run { self.web.load(URLRequest(url: reload)) }; return }
        for attempt in 0..<2 {
            await MainActor.run { self.startServer() }
            for _ in 0..<240 {  // the first start installs its packages: allow up to two minutes
                try? await Task.sleep(nanoseconds: 500_000_000)
                if await serverUp() { await MainActor.run { self.web.load(URLRequest(url: reload)) }; return }
                if let s = server, !s.isRunning { break }
            }
            if attempt == 0 { offline = true }  // no network? try once more with the packages already installed
        }
        await MainActor.run {
            self.gaveUp = true
            self.web.loadHTMLString(self.loadingPage("Phial's server didn't start. Details are in ~/Library/Logs/Phial.log. Press ⌘R to try again."), baseURL: nil)
        }
    }

    func startServer() {
        let uv = ["/opt/homebrew/bin/uv", "/usr/local/bin/uv", "\(home)/.local/bin/uv"].first {
            FileManager.default.isExecutableFile(atPath: $0) } ?? "/opt/homebrew/bin/uv"
        let p = Process()
        p.executableURL = URL(fileURLWithPath: uv)
        if let old = server, old.isRunning { old.terminate() }
        p.arguments = offline ? ["run", "--quiet", "--offline", "server.py"] : ["run", "--quiet", "server.py"]
        p.currentDirectoryURL = URL(fileURLWithPath: projectDir)
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:\(home)/.local/bin"
        env.removeValue(forKey: "ANTHROPIC_API_KEY")  // always the Claude Max login, never a billed key
        p.environment = env
        if !FileManager.default.fileExists(atPath: logPath) { FileManager.default.createFile(atPath: logPath, contents: nil) }
        if let log = FileHandle(forWritingAtPath: logPath) {
            log.seekToEndOfFile()
            log.write("\n--- \(Date()) starting server\(offline ? " (offline)" : "") ---\n".data(using: .utf8)!)
            p.standardOutput = log; p.standardError = log
        }
        do { try p.run(); server = p } catch {
            web.loadHTMLString(loadingPage("Couldn't start uv: \(error.localizedDescription)"), baseURL: nil)
        }
    }

    func serverUp() async -> Bool {
        var request = URLRequest(url: address.appendingPathComponent("api/courses"))
        request.timeoutInterval = 1
        guard let (_, response) = try? await URLSession.shared.data(for: request) else { return false }
        return (response as? HTTPURLResponse)?.statusCode == 200
    }

    // The page's focus vessel posts {badge: "14"} each second while a session runs, and {alert: true} when one ends.
    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        guard let body = message.body as? [String: Any] else { return }
        if let badge = body["badge"] as? String { NSApp.dockTile.badgeLabel = badge.isEmpty ? nil : badge }
        if body["alert"] as? Bool == true {
            NSApp.requestUserAttention(.informationalRequest)  // one bounce of the Dock icon
            NSSound(named: "Glass")?.play()                    // heard even when the window is hidden
        }
    }

    func applicationWillTerminate(_ note: Notification) {
        watchdog?.invalidate()
        if let s = server, s.isRunning { s.terminate(); s.waitUntilExit() }
    }

    func applicationShouldHandleReopen(_ app: NSApplication, hasVisibleWindows: Bool) -> Bool {
        window.makeKeyAndOrderFront(nil)
        return true
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ app: NSApplication) -> Bool { false }

    // Source links and anything off Phial open in the default app (PDFs at their page in the browser).
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url { NSWorkspace.shared.open(url) }
        return nil
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        // a click inside a study page's frame (its own tabs and anchors) stays in that frame
        let mainFrame = action.targetFrame?.isMainFrame ?? true
        if let url = action.request.url, action.navigationType == .linkActivated,
           url.host != "127.0.0.1" && url.host != "localhost" || (mainFrame && url.path.hasPrefix("/files/")) {
            NSWorkspace.shared.open(url)
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }

    func loadingPage(_ message: String) -> String {
        """
        <html><body style="font:15px -apple-system;display:flex;height:100vh;margin:0;align-items:center;
        justify-content:center;color:#626a73;background:#f4f0e6;font:14px Georgia,serif;letter-spacing:.12em"><div>\(message)</div></body></html>
        """
    }

    @objc func reload() {
        gaveUp = false; offline = false
        let here = web.url?.host == "127.0.0.1" ? web.url! : address
        Task { await ensureServer(reload: here) }
    }
    @objc func newChat() { web.evaluateJavaScript("document.querySelector('#new')?.click()") }
    @objc func openFolder() {
        // the course folder named in config.json ("folder"), else the project folder
        var folder = projectDir
        if let data = FileManager.default.contents(atPath: "\(projectDir)/config.json"),
           let config = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let path = config["folder"] as? String { folder = (path as NSString).expandingTildeInPath }
        NSWorkspace.shared.open(URL(fileURLWithPath: folder))
    }

    func buildMenu() {
        let main = NSMenu()
        let appItem = NSMenuItem(); main.addItem(appItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "About Phial", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Hide Phial", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(withTitle: "Quit Phial", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu

        let fileItem = NSMenuItem(); main.addItem(fileItem)
        let fileMenu = NSMenu(title: "File")
        fileMenu.addItem(withTitle: "New Chat", action: #selector(newChat), keyEquivalent: "n")
        fileMenu.addItem(withTitle: "Open Course Folder", action: #selector(openFolder), keyEquivalent: "o")
        fileMenu.addItem(withTitle: "Reload", action: #selector(reload), keyEquivalent: "r")
        fileMenu.addItem(.separator())
        fileMenu.addItem(withTitle: "Close Window", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        fileItem.submenu = fileMenu

        let editItem = NSMenuItem(); main.addItem(editItem)
        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu

        let windowItem = NSMenuItem(); main.addItem(windowItem)
        let windowMenu = NSMenu(title: "Window")
        windowMenu.addItem(withTitle: "Minimize", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        windowItem.submenu = windowMenu
        NSApp.windowsMenu = windowMenu
        NSApp.mainMenu = main
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
