import SwiftUI
import WebKit

enum Destination: String, Identifiable {
    case home, devices, models

    var id: String { rawValue }
    static let sidebar: [Destination] = [.devices]

    var title: String {
        switch self {
        case .home: return "Artorias"
        case .devices: return "设备管理"
        case .models: return "模型设置"
        }
    }

    var symbol: String {
        switch self {
        case .home: return "bubble.left.and.bubble.right"
        case .devices: return "desktopcomputer"
        case .models: return "cpu"
        }
    }
}

struct Conversation: Identifiable, Decodable {
    let id: String
    let title: String
    let active: Bool
}

@MainActor
final class Desktop: NSObject, ObservableObject, WKNavigationDelegate, WKUIDelegate,
                     WKScriptMessageHandler, WKDownloadDelegate {
    @Published var sessions = [Conversation]()
    @Published var error: String?
    @Published var connected = false
    @Published var destination: Destination = .home
    @Published var accountName = ""
    @Published var accountReady = false
    @Published var busy = false
    @Published var query = ""
    let service = LocalService()
    private(set) var web = WKWebView()
    private var connecting = false
    private var startupTimeout: Task<Void, Never>?

    func connect() async {
        guard !connecting else { return }
        connecting = true
        startupTimeout?.cancel()
        defer { connecting = false }
        error = nil
        connected = false
        do {
            try await service.connect()
            let resources = Bundle.main.resourceURL!
            let css = try String(contentsOf: resources.appendingPathComponent("Desktop.css"), encoding: .utf8)
            let script = try String(contentsOf: resources.appendingPathComponent("Desktop.js"), encoding: .utf8)
            let literal = String(decoding: try JSONEncoder().encode(css), as: UTF8.self)
            let controller = web.configuration.userContentController
            controller.removeAllUserScripts()
            controller.removeScriptMessageHandler(forName: "desktop")
            controller.add(self, name: "desktop")
            controller.addUserScript(WKUserScript(source: "(() => { const desktopCSS = \(literal);\n\(script)\n})();",
                                                  injectionTime: .atDocumentEnd, forMainFrameOnly: true))
            web.navigationDelegate = self
            web.uiDelegate = self
            web.load(URLRequest(url: LocalService.url, cachePolicy: .reloadIgnoringLocalCacheData))
            startupTimeout = Task { [weak self] in
                try? await Task.sleep(for: .seconds(20))
                guard !Task.isCancelled, let self, !self.connected, self.error == nil else { return }
                self.error = "会话页面未就绪，请检查本地服务版本并重新连接。"
            }
        } catch { self.error = error.localizedDescription }
    }

    func manageService(_ action: String) async {
        guard !connecting else { return }
        connecting = true
        defer { connecting = false }
        do {
            if action == "stop" {
                let alert = NSAlert()
                alert.messageText = "停止常驻服务？"
                alert.informativeText = "正在进行的工作可能中断，登录自启动也会关闭。"
                alert.addButton(withTitle: "停止")
                alert.addButton(withTitle: "取消")
                guard alert.runModal() == .alertFirstButtonReturn else { return }
            }
            try await service.manage(action)
            if action == "stop" {
                startupTimeout?.cancel()
                web.stopLoading()
                connected = false
                error = "常驻服务已停止，重新连接可再次启动。"
            }
        } catch { self.error = error.localizedDescription }
    }

    func command(_ name: String, id: String = "") {
        guard connected else { return }
        if name == "new" { query = "" }
        web.callAsyncJavaScript("window.artoriasAction(name, id)",
                                arguments: ["name": name, "id": id], in: nil, in: .page,
                                completionHandler: nil)
    }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.frameInfo.isMainFrame, let body = message.body as? [String: Any],
              let rows = body["sessions"], let data = try? JSONSerialization.data(withJSONObject: rows),
              let list = try? JSONDecoder().decode([Conversation].self, from: data) else { return }
        sessions = list
        destination = Destination(rawValue: body["page"] as? String ?? "") ?? .home
        accountName = body["accountName"] as? String ?? ""
        accountReady = body["accountReady"] as? Bool ?? false
        busy = body["busy"] as? Bool ?? false
        startupTimeout?.cancel()
        connected = true
    }

    func webView(_ view: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { decisionHandler(.cancel); return }
        let local = url.scheme == "http" && url.host == "127.0.0.1" && url.port == 8765
        if action.shouldPerformDownload && (local || url.scheme == "blob") {
            decisionHandler(.download)
        } else if local && (url.path == "/" || action.targetFrame?.isMainFrame == false) {
            decisionHandler(.allow)
        } else {
            if action.navigationType == .linkActivated && ["https","http"].contains(url.scheme ?? "") {
                NSWorkspace.shared.open(url)
            }
            decisionHandler(.cancel)
        }
    }

    func webView(_ view: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse,
                  suggestedFilename: String, completionHandler: @escaping (URL?) -> Void) {
        let panel = NSSavePanel()
        panel.nameFieldStringValue = (suggestedFilename as NSString).lastPathComponent
        panel.begin { result in completionHandler(result == .OK ? panel.url : nil) }
    }

    func webView(_ view: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!,
                 withError error: Error) { self.error = error.localizedDescription }

    func webViewWebContentProcessDidTerminate(_ view: WKWebView) { error = "会话窗口已中断" }

    func webView(_ view: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "确认")
        alert.addButton(withTitle: "取消")
        completionHandler(alert.runModal() == .alertFirstButtonReturn)
    }

    func webView(_ view: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.runModal()
        completionHandler()
    }
}

struct ConversationView: NSViewRepresentable {
    let desktop: Desktop
    func makeNSView(context: Context) -> WKWebView { desktop.web }
    func updateNSView(_ view: WKWebView, context: Context) {}
}
