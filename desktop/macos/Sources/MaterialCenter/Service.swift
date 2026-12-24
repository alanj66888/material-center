import Foundation

struct LibraryError: LocalizedError {
    let message: String
    var status: Int = 400
    var errorDescription: String? { message }
}

final class LibraryService: @unchecked Sendable {
    private struct Reply: Decodable {
        let id: Int?
        let error: String?
        let status: Int?
    }

    private let queue = DispatchQueue(label: "local.materialcenter.service")
    private let process: Process
    private let input: FileHandle
    private let output: FileHandle
    private let dataDirectory: URL
    private var buffer = Data()
    private var nextID = 0
    private var waiters: [Int: CheckedContinuation<Data, Error>] = [:]
    private var terminal: Error?

    init(dataDirectory: URL? = nil) throws {
        let process = Process()
        let parent = Bundle.main.bundleURL
        let helper = parent.appendingPathComponent("Contents/Helpers/MaterialCenter.Service.app/Contents/MacOS/MaterialCenter.Service")
        let directory = dataDirectory ?? Self.defaultDataDirectory()
        self.dataDirectory = directory
        let arguments = ["--workspace", "swiftui", "--data-dir", directory.path]
        if let script = ProcessInfo.processInfo.environment["MATERIALCENTER_SERVICE_SCRIPT"],
           let python = ProcessInfo.processInfo.environment["MATERIALCENTER_PYTHON"] {
            process.executableURL = URL(fileURLWithPath: python)
            process.arguments = [script] + arguments
        } else {
            guard FileManager.default.isExecutableFile(atPath: helper.path) else {
                throw LibraryError(message: "应用缺少素材服务。")
            }
            process.executableURL = helper
            process.arguments = arguments
        }
        let stdin = Pipe(), stdout = Pipe()
        process.standardInput = stdin
        process.standardOutput = stdout
        process.standardError = FileHandle.standardError
        self.process = process
        input = stdin.fileHandleForWriting
        output = stdout.fileHandleForReading
        try process.run()
        output.readabilityHandler = { [weak self] handle in
            let chunk = handle.availableData
            self?.queue.async { [weak self] in
                if chunk.isEmpty {
                    self?.end(LibraryError(message: "本机素材服务已退出。"))
                } else {
                    self?.receive(chunk)
                }
            }
        }
    }

    private static func defaultDataDirectory() -> URL {
        let environment = ProcessInfo.processInfo.environment
        if let override = environment["SUCAIYU_DATA_DIR"], !override.isEmpty {
            return URL(fileURLWithPath: override, isDirectory: true)
        }
        let home = environment["HOME"].map { URL(fileURLWithPath: $0, isDirectory: true) }
            ?? FileManager.default.homeDirectoryForCurrentUser
        return home.appendingPathComponent("Library/Application Support/素材屿", isDirectory: true)
    }

    func cachedPosterDirectories(for key: String?) -> [URL] {
        // 只用索引提供的哈希定位本机缩略图。
        guard let key, key.utf8.count == 64,
              key.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) else { return [] }
        return ["grid-preview-cache", "preview-cache"].map {
            dataDirectory.appendingPathComponent($0, isDirectory: true).appendingPathComponent(key, isDirectory: true)
        }
    }

    func call<T: Decodable>(_ method: String, _ parameters: [String: Any] = [:], as type: T.Type = T.self) async throws -> T {
        let payload = try JSONSerialization.data(withJSONObject: parameters)
        let operation = try JSONEncoder().encode(method)
        let data: Data = try await withCheckedThrowingContinuation { continuation in
            queue.async {
                if let terminal = self.terminal {
                    continuation.resume(throwing: terminal)
                    return
                }
                self.nextID += 1
                let id = self.nextID
                self.waiters[id] = continuation
                var message = Data("{\"id\":\(id),\"method\":".utf8)
                message.append(operation)
                message.append(Data(",\"params\":".utf8))
                message.append(payload)
                message.append(Data("}\n".utf8))
                do {
                    try self.input.write(contentsOf: message)
                } catch {
                    self.end(error)
                }
            }
        }
        return try JSONDecoder().decode(Envelope<T>.self, from: data).result
    }

    func stop() {
        queue.async {
            guard self.terminal == nil else { return }
            try? self.input.write(contentsOf: Data("{\"method\":\"shutdown\"}\n".utf8))
            self.end(LibraryError(message: "本机素材服务已关闭。"))
            self.queue.asyncAfter(deadline: .now() + 1) {
                if self.process.isRunning { self.process.terminate() }
            }
        }
    }

    private struct Envelope<T: Decodable>: Decodable {
        let result: T
    }

    private func receive(_ chunk: Data) {
        buffer.append(chunk)
        while let newline = buffer.firstIndex(of: 10) {
            let line = Data(buffer[..<newline])
            buffer.removeSubrange(...newline)
            guard let reply = try? JSONDecoder().decode(Reply.self, from: line) else {
                end(LibraryError(message: "本机素材服务返回了无效的响应。"))
                return
            }
            guard let id = reply.id, let waiter = waiters.removeValue(forKey: id) else { continue }
            if let error = reply.error {
                waiter.resume(throwing: LibraryError(message: error, status: reply.status ?? 400))
            } else {
                waiter.resume(returning: line)
            }
        }
        if buffer.count > 64 * 1024 * 1024 { end(LibraryError(message: "素材服务返回的数据过大。")) }
    }

    private func end(_ error: Error) {
        guard terminal == nil else { return }
        terminal = error
        output.readabilityHandler = nil
        try? input.close()
        try? output.close()
        let pending = waiters
        waiters.removeAll()
        for continuation in pending.values { continuation.resume(throwing: error) }
    }
}

struct Acknowledgement: Decodable {}
