import AppKit
import Foundation
import WebKit
import Darwin

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate, NSWindowDelegate {
    private var window: NSWindow!
    private var webView: WKWebView!
    private var childProcess: Process?
    private var logHandle: FileHandle?
    private var targetPort: Int = 8799
    private var allowHostPort: String = "127.0.0.1:8799"
    private var forceNewServer: Bool = false
    private var pollTimer: Timer?
    private var startupAttempts: Int = 0
    private var termSource: DispatchSourceSignal?
    private var intSource: DispatchSourceSignal?
    private let bgColor = NSColor(srgbRed: 11.0 / 255.0, green: 15.0 / 255.0, blue: 25.0 / 255.0, alpha: 1.0)

    func applicationDidFinishLaunching(_ notification: Notification) {
        installSignalHandlers()
        parseArguments()
        setupMenus()
        setupWindow()
        showSplash("正在启动微信云同步助手本地引擎…", sub: "零注入 · 仅连接 127.0.0.1 回环控制台")
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        startOrAttachBackend()
    }

    private func installSignalHandlers() {
        signal(SIGTERM, SIG_IGN)
        signal(SIGINT, SIG_IGN)
        let ts = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
        ts.setEventHandler { [weak self] in
            self?.shutdownChild()
            NSApp.terminate(nil)
        }
        ts.resume()
        termSource = ts

        let ins = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
        ins.setEventHandler { [weak self] in
            self?.shutdownChild()
            NSApp.terminate(nil)
        }
        ins.resume()
        intSource = ins
    }

    private func shutdownChild() {
        pollTimer?.invalidate()
        pollTimer = nil
        if let proc = childProcess, proc.isRunning {
            proc.terminate()
            let deadline = Date().addingTimeInterval(1.5)
            while proc.isRunning && Date() < deadline {
                usleep(50_000)
            }
            if proc.isRunning {
                kill(proc.processIdentifier, SIGKILL)
            }
        }
        childProcess = nil
        try? logHandle?.close()
        logHandle = nil
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return true
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag {
            window.makeKeyAndOrderFront(nil)
        }
        NSApp.activate(ignoringOtherApps: true)
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        shutdownChild()
    }

    private func parseArguments() {
        let env = ProcessInfo.processInfo.environment
        if let pStr = env["WX_SYNC_PORT"], let p = Int(pStr), p >= 1024 && p <= 65500 {
            targetPort = p
        }
        let args = CommandLine.arguments
        var i = 1
        while i < args.count {
            if args[i] == "--new-server" {
                forceNewServer = true
            } else if args[i] == "--port", i + 1 < args.count, let p = Int(args[i + 1]), p >= 1024 && p <= 65500 {
                targetPort = p
                i += 1
            }
            i += 1
        }
    }

    private func setupMenus() {
        let mainMenu = NSMenu()
        let appName = "微信云同步助手"

        // App menu
        let appMenuItem = NSMenuItem()
        mainMenu.addItem(appMenuItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "关于 \(appName)", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(withTitle: "隐藏 \(appName)", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(withTitle: "退出 \(appName)", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appMenuItem.submenu = appMenu

        // Edit menu (enables Cmd+C/V/X/A/Z in WKWebView inputs)
        let editMenuItem = NSMenuItem()
        mainMenu.addItem(editMenuItem)
        let editMenu = NSMenu(title: "编辑")
        editMenu.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "重做", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(NSMenuItem.separator())
        editMenu.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "拷贝", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editMenuItem.submenu = editMenu

        // View menu
        let viewMenuItem = NSMenuItem()
        mainMenu.addItem(viewMenuItem)
        let viewMenu = NSMenu(title: "视图")
        let reloadItem = NSMenuItem(title: "重新载入", action: #selector(reloadPage), keyEquivalent: "r")
        reloadItem.target = self
        viewMenu.addItem(reloadItem)
        viewMenuItem.submenu = viewMenu

        // Window menu
        let winMenuItem = NSMenuItem()
        mainMenu.addItem(winMenuItem)
        let winMenu = NSMenu(title: "窗口")
        winMenu.addItem(withTitle: "最小化", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        winMenu.addItem(withTitle: "关闭窗口", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        winMenuItem.submenu = winMenu

        NSApp.mainMenu = mainMenu
        NSApp.windowsMenu = winMenu
    }

    @objc private func reloadPage() {
        if let url = URL(string: "http://127.0.0.1:\(targetPort)/") {
            webView.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData))
        }
    }

    private func setupWindow() {
        let rect = NSRect(x: 0, y: 0, width: 1180, height: 840)
        window = NSWindow(
            contentRect: rect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "微信云同步助手"
        window.minSize = NSSize(width: 920, height: 640)
        window.center()
        window.setFrameAutosaveName("WeChatCloudSyncMainWindow")
        window.backgroundColor = bgColor
        window.appearance = NSAppearance(named: .darkAqua)
        window.titlebarAppearsTransparent = true
        window.isReleasedWhenClosed = false
        window.delegate = self

        let cfg = WKWebViewConfiguration()
        cfg.defaultWebpagePreferences.allowsContentJavaScript = true
        webView = WKWebView(frame: window.contentView?.bounds ?? rect, configuration: cfg)
        webView.autoresizingMask = [.width, .height]
        webView.navigationDelegate = self
        webView.uiDelegate = self
        if #available(macOS 12.0, *) {
            webView.underPageBackgroundColor = bgColor
        }
        webView.setValue(false, forKey: "drawsBackground")
        window.contentView = webView
    }

    private func showSplash(_ title: String, sub: String, isError: Bool = false) {
        let accent = isError ? "#f43f5e" : "#38bdf8"
        let spin = isError ? "" : """
        <div style="width:28px;height:28px;border:3px solid rgba(56,189,248,.22);border-top-color:\(accent);border-radius:50%;animation:sp .9s linear infinite;margin:0 auto 16px"></div>
        """
        let html = """
        <!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8">
        <style>
          body{margin:0;height:100vh;background:#0b0f19;color:#f1f5f9;font-family:-apple-system,"PingFang SC",sans-serif;display:flex;align-items:center;justify-content:center;text-align:center;}
          @keyframes sp{to{transform:rotate(360deg)}}
        </style></head><body><div>\(spin)
        <div style="font-size:16px;font-weight:700;margin-bottom:6px">\(escapeHTML(title))</div>
        <div style="font-size:12.5px;color:#94a3b8;max-width:480px;line-height:1.6">\(escapeHTML(sub))</div>
        </div></body></html>
        """
        webView.loadHTMLString(html, baseURL: nil)
    }

    private func escapeHTML(_ s: String) -> String {
        return s
            .replacingOccurrences(of: "&", with: "&amp;")
            .replacingOccurrences(of: "<", with: "&lt;")
            .replacingOccurrences(of: ">", with: "&gt;")
    }

    private func probeServer(port: Int, completion: @escaping (Bool) -> Void) {
        guard let url = URL(string: "http://127.0.0.1:\(port)/api/config") else {
            completion(false)
            return
        }
        var req = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 0.6)
        req.httpMethod = "GET"
        let task = URLSession.shared.dataTask(with: req) { data, resp, err in
            guard err == nil,
                  let http = resp as? HTTPURLResponse,
                  http.statusCode == 200,
                  let d = data,
                  let txt = String(data: d, encoding: .utf8),
                  txt.contains("\"config\"") else {
                DispatchQueue.main.async { completion(false) }
                return
            }
            DispatchQueue.main.async { completion(true) }
        }
        task.resume()
    }

    private func findFreePort(startingAt start: Int) -> Int {
        for p in start..<(start + 40) {
            let sock = Darwin.socket(AF_INET, SOCK_STREAM, 0)
            if sock < 0 { continue }
            var yes: Int32 = 1
            setsockopt(sock, SOL_SOCKET, SO_REUSEADDR, &yes, socklen_t(MemoryLayout<Int32>.size))
            var addr = sockaddr_in()
            addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
            addr.sin_family = sa_family_t(AF_INET)
            addr.sin_port = in_port_t(UInt16(p).bigEndian)
            addr.sin_addr = in_addr(s_addr: inet_addr("127.0.0.1"))
            let ok = withUnsafePointer(to: &addr) {
                $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                    Darwin.bind(sock, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
                }
            }
            Darwin.close(sock)
            if ok == 0 {
                return p
            }
        }
        return start
    }

    private func findPythonExecutable() -> String? {
        let fm = FileManager.default
        let home = fm.homeDirectoryForCurrentUser.path
        var candidates: [String] = []
        if let expHome = ProcessInfo.processInfo.environment["WECHAT_EXPORT_HOME"], !expHome.isEmpty {
            candidates.append("\(expHome)/.venv/bin/python")
        }
        candidates.append("\(home)/.local/share/wechat-cloud-sync/.venv/bin/python")
        if let vols = try? fm.contentsOfDirectory(atPath: "/Volumes") {
            for v in vols.sorted() {
                if v.hasPrefix(".") { continue }
                candidates.append("/Volumes/\(v)/02-微信工具与数据/WeChatExport/.venv/bin/python")
                candidates.append("/Volumes/\(v)/WeChatExport/.venv/bin/python")
            }
        }
        candidates.append("\(home)/WeChatExport/.venv/bin/python")
        candidates.append(contentsOf: [
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3",
            "/usr/bin/python3",
        ])
        for c in candidates {
            if fm.isExecutableFile(atPath: c) {
                return c
            }
        }
        return nil
    }

    private func startOrAttachBackend() {
        if !forceNewServer {
            probeServer(port: targetPort) { [weak self] alive in
                guard let self = self else { return }
                if alive {
                    self.allowHostPort = "127.0.0.1:\(self.targetPort)"
                    self.loadConsole()
                } else {
                    self.spawnBackend()
                }
            }
            return
        }
        spawnBackend()
    }

    private func spawnBackend() {
        guard let pyExe = findPythonExecutable() else {
            showSplash("未找到 Python 3", sub: "请先安装 Python 3.10+（例如 brew install python3）后再启动微信云同步助手。", isError: true)
            return
        }
        guard let resURL = Bundle.main.resourceURL else {
            showSplash("应用资源缺失", sub: "未找到 Contents/Resources 目录。", isError: true)
            return
        }
        let cliPath = resURL.appendingPathComponent("assistant/cli.py").path
        guard FileManager.default.fileExists(atPath: cliPath) else {
            showSplash("脚本缺失", sub: "未找到 \(cliPath)", isError: true)
            return
        }

        targetPort = findFreePort(startingAt: targetPort)
        allowHostPort = "127.0.0.1:\(targetPort)"

        let logsDir = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library")
            .appendingPathComponent("Logs")
            .appendingPathComponent("WeChatCloudSync")
        try? FileManager.default.createDirectory(at: logsDir, withIntermediateDirectories: true)
        let logURL = logsDir.appendingPathComponent("app.log")
        if !FileManager.default.fileExists(atPath: logURL.path) {
            FileManager.default.createFile(atPath: logURL.path, contents: nil)
        }
        if let fh = try? FileHandle(forWritingTo: logURL) {
            fh.seekToEndOfFile()
            let stamp = "=== Native App Launch \(Date()) py=\(pyExe) port=\(targetPort) ===\n"
            if let d = stamp.data(using: .utf8) {
                fh.write(d)
            }
            logHandle = fh
        }

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: pyExe)
        proc.arguments = [cliPath, "ui", "--no-open", "--port", "\(targetPort)"]
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:" + (env["PATH"] ?? "")
        env["PYTHONUNBUFFERED"] = "1"
        proc.environment = env
        if let fh = logHandle {
            proc.standardOutput = fh
            proc.standardError = fh
        }
        do {
            try proc.run()
            childProcess = proc
        } catch {
            showSplash("启动本地服务失败", sub: error.localizedDescription, isError: true)
            return
        }

        startupAttempts = 0
        pollTimer = Timer.scheduledTimer(withTimeInterval: 0.14, repeats: true) { [weak self] t in
            guard let self = self else { t.invalidate(); return }
            self.startupAttempts += 1
            if let p = self.childProcess, !p.isRunning {
                t.invalidate()
                self.showSplash("本地服务意外退出", sub: "请查看日志：\(logURL.path)", isError: true)
                return
            }
            self.probeServer(port: self.targetPort) { alive in
                if alive {
                    t.invalidate()
                    self.pollTimer = nil
                    self.loadConsole()
                } else if self.startupAttempts > 120 {
                    t.invalidate()
                    self.pollTimer = nil
                    self.showSplash("启动超时", sub: "本地服务未在 16 秒内就绪，请查看日志：\(logURL.path)", isError: true)
                }
            }
        }
    }

    private func loadConsole() {
        guard let url = URL(string: "http://127.0.0.1:\(targetPort)/") else { return }
        webView.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData))
    }

    // MARK: - WKNavigationDelegate
    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        guard let url = navigationAction.request.url else {
            decisionHandler(.allow)
            return
        }
        let scheme = (url.scheme ?? "").lowercased()
        if scheme == "about" || scheme == "data" {
            decisionHandler(.allow)
            return
        }
        let host = (url.host ?? "").lowercased()
        let port = url.port ?? 80
        if (host == "127.0.0.1" || host == "localhost") && ("\(host):\(port)" == allowHostPort || port == targetPort) {
            decisionHandler(.allow)
            return
        }
        NSWorkspace.shared.open(url)
        decisionHandler(.cancel)
    }

    // MARK: - WKUIDelegate (Native NSAlert for alert/confirm/prompt)
    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let alert = NSAlert()
        alert.messageText = "微信云同步助手"
        alert.informativeText = message
        alert.addButton(withTitle: "好")
        alert.beginSheetModal(for: window) { _ in completionHandler() }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let alert = NSAlert()
        alert.messageText = "请确认操作"
        alert.informativeText = message
        alert.alertStyle = .warning
        alert.addButton(withTitle: "确认")
        alert.addButton(withTitle: "取消")
        alert.beginSheetModal(for: window) { resp in
            completionHandler(resp == .alertFirstButtonReturn)
        }
    }

    func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String, defaultText: String?, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (String?) -> Void) {
        let alert = NSAlert()
        alert.messageText = "确认输入"
        alert.informativeText = prompt
        alert.alertStyle = .critical
        let tf = NSTextField(frame: NSRect(x: 0, y: 0, width: 260, height: 24))
        tf.stringValue = defaultText ?? ""
        alert.accessoryView = tf
        alert.addButton(withTitle: "确认")
        alert.addButton(withTitle: "取消")
        alert.window.initialFirstResponder = tf
        alert.beginSheetModal(for: window) { resp in
            completionHandler(resp == .alertFirstButtonReturn ? tf.stringValue : nil)
        }
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = AppDelegate()
app.delegate = delegate
app.run()
