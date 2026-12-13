import Foundation
import AppKit

@MainActor
final class LocalService {
    static let url = URL(string: "http://127.0.0.1:8765/")!
    static let log = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Logs/Artorias.log")
    private var child: Process?
    var onExit: (() -> Void)?

    private func ready() async throws -> Bool {
        var request = URLRequest(url: Self.url.appendingPathComponent("bootstrap"))
        request.cachePolicy = .reloadIgnoringLocalCacheData
        request.timeoutInterval = 2
        do {
            let (data, response) = try await URLSession.shared.data(for: request)
            guard response.url == request.url, (response as? HTTPURLResponse)?.statusCode == 200,
                  let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let token = json["token"] as? String, !token.isEmpty else {
                throw failure("8765 端口未返回 Artorias 本地服务信息。")
            }
            return true
        } catch let error as URLError where error.code == .cannotConnectToHost {
            return false
        }
    }

    private func failure(_ message: String) -> NSError {
        NSError(domain: "Artorias", code: 1, userInfo: [NSLocalizedDescriptionKey: message])
    }

    func connect() async throws {
        if try await ready() { return }
        if child?.isRunning != true {
            guard let file = Bundle.main.url(forResource: "Project", withExtension: "txt") else {
                throw failure("缺少项目路径，请重新构建。")
            }
            let root = URL(fileURLWithPath: try String(contentsOf: file, encoding: .utf8), isDirectory: true)
            let command = root.appendingPathComponent(".venv/bin/artorias-assistant")
            guard FileManager.default.isExecutableFile(atPath: command.path) else {
                throw failure("找不到本地服务，请在项目中重新执行构建脚本。")
            }
            let process = Process()
            process.currentDirectoryURL = root
            process.executableURL = command
            process.arguments = ["--no-browser", "--memory", "managed", "--port", "8765"]
            var env = ProcessInfo.processInfo.environment
            env["PATH"] = [root.appendingPathComponent(".venv/bin").path,
                           NSHomeDirectory() + "/.local/bin", "/opt/homebrew/bin",
                           "/usr/local/bin", env["PATH"] ?? "/usr/bin:/bin"].joined(separator: ":")
            process.environment = env
            if !FileManager.default.fileExists(atPath: Self.log.path) {
                FileManager.default.createFile(atPath: Self.log.path, contents: nil,
                                               attributes: [.posixPermissions: 0o600])
            }
            let log = try FileHandle(forWritingTo: Self.log)
            try log.seekToEnd()
            process.standardOutput = log
            process.standardError = log
            process.terminationHandler = { [weak self] ended in
                DispatchQueue.main.async {
                    guard let self, self.child === ended else { return }
                    self.child = nil
                    self.onExit?()
                }
            }
            try process.run()
            child = process
        }
        for _ in 0..<180 {
            try await Task.sleep(for: .milliseconds(500))
            guard child?.isRunning == true else { throw failure("本地服务已退出，请查看日志。") }
            if try await ready() { return }
        }
        throw failure("本地服务启动超时，请查看日志后重试。")
    }

    func stop() {
        onExit = nil
        if let child, child.isRunning { child.terminate() }
    }
}
