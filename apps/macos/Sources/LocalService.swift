import Foundation
import AppKit

@MainActor
final class LocalService {
    static let url = URL(string: "http://127.0.0.1:8765/")!
    static let log = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Logs/Artorias.log")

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
        } catch let error as URLError where error.code == .cannotConnectToHost || error.code == .networkConnectionLost {
            return false
        }
    }

    private func failure(_ message: String) -> NSError {
        NSError(domain: "Artorias", code: 1, userInfo: [NSLocalizedDescriptionKey: message])
    }

    func manage(_ action: String) async throws {
        guard let file = Bundle.main.url(forResource: "Project", withExtension: "txt") else {
            throw failure("缺少项目路径，请重新构建。")
        }
        let root = URL(fileURLWithPath: try String(contentsOf: file, encoding: .utf8), isDirectory: true)
        let python = root.appendingPathComponent(".venv/bin/python")
        // launchctl runs in the user's GUI domain and owns the service lifecycle.
        let result = try await Task.detached {
            let process = Process()
            process.currentDirectoryURL = root
            process.executableURL = python
            process.arguments = ["-m", "artorias_local_app.resident", action, "--root", root.path]
            let pipe = Pipe()
            process.standardError = pipe
            try process.run()
            let output = pipe.fileHandleForReading.readDataToEndOfFile()
            process.waitUntilExit()
            return (process.terminationStatus, String(decoding: output, as: UTF8.self))
        }.value
        if result.0 != 0 { throw failure(result.1.isEmpty ? "常驻服务操作失败。" : result.1) }
    }

    func connect() async throws {
        if try await ready() { return }
        try await manage("start")
        for _ in 0..<180 {
            try await Task.sleep(for: .milliseconds(500))
            if try await ready() { return }
        }
        throw failure("本地服务启动超时，请查看日志后重试。")
    }
}
