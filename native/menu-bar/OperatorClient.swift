import Foundation

struct ServiceStatus: Decodable {
    let installed: Bool
    let loaded: Bool
    let adminPort: Int
}

struct PairingCode: Decodable {
    let code: String
    let expiresAt: Date
    let qrPayload: String
}

struct PairingSession: Decodable, Identifiable {
    let id: String
    let deviceName: String
    let peer: String
    let expiresAt: Date
}

struct PairedDevice: Decodable, Identifiable {
    let id: String
    let deviceName: String
    let lastSeen: Date
    let revokedAt: Date?
}

struct PairingSessions: Decodable { let sessions: [PairingSession] }
struct PairedDevices: Decodable { let devices: [PairedDevice] }

struct HubDiagnostics: Decodable {
    struct Hub: Decodable {
        struct Printer: Decodable, Identifiable {
            let id: String
            let displayName: String
            let queueStatus: String
            let acceptingJobs: Bool?
            let capabilityState: String
        }

        let baseUrl: String?
        let transport: String?
        let printWorker: Bool?
        let maintenanceMode: Bool?
        let freeBytes: Int64?
        let printers: [Printer]?
    }

    let hub: Hub
}

enum OperatorError: LocalizedError {
    case missingInstallation
    case invalidIdentifier
    case commandFailed
    case invalidResponse

    var errorDescription: String? {
        switch self {
        case .missingInstallation:
            return "找不到已安装的轻印 Hub。请先在终端运行项目的安装脚本。"
        case .invalidIdentifier:
            return "操作目标标识无效。请刷新后重试。"
        case .commandFailed:
            return "本机管理命令未完成。请刷新 Hub 状态，或用 ctl diagnostics 检查。"
        case .invalidResponse:
            return "无法识别 Hub 返回的数据。请检查 Hub 版本。"
        }
    }
}

enum OperatorCommand {
    case status
    case diagnostics
    case pairingCode
    case pairingSessions
    case decide(String, approve: Bool)
    case devices
    case revoke(String)

    private func validate(_ id: String) throws {
        guard id.utf8.count == 32, id.utf8.allSatisfy({
            (48...57).contains($0) || (97...102).contains($0)
        }) else {
            throw OperatorError.invalidIdentifier
        }
    }

    func arguments() throws -> [String] {
        switch self {
        case .status: return ["status"]
        case .diagnostics: return ["diagnostics"]
        case .pairingCode: return ["pair-code", "--json"]
        case .pairingSessions: return ["pair-sessions"]
        case .devices: return ["devices"]
        case let .decide(id, approve):
            try validate(id)
            return ["pair-confirm", id] + (approve ? [] : ["--deny"])
        case let .revoke(id):
            try validate(id)
            return ["revoke", id]
        }
    }
}

enum OperatorClient {
    static func read<T: Decodable>(_ type: T.Type, for command: OperatorCommand) async throws -> T {
        let data = try await invoke(command)
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        do {
            return try decoder.decode(type, from: data)
        } catch {
            throw OperatorError.invalidResponse
        }
    }

    static func perform(_ command: OperatorCommand) async throws {
        _ = try await invoke(command)
    }

    private static func invoke(_ command: OperatorCommand) async throws -> Data {
        try Task.checkCancellation()
        let arguments = try command.arguments()
        return try await withCheckedThrowingContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                continuation.resume(with: Result { try call(arguments) })
            }
        }
    }

    private static func call(_ arguments: [String]) throws -> Data {
        let home = FileManager.default.homeDirectoryForCurrentUser
        let installation = home.appendingPathComponent("Library/Application Support/PrintStudio/app")
        let executable = installation.appendingPathComponent("deploy/ctl")
        let python = installation.appendingPathComponent(".venv/bin/python")
        guard FileManager.default.isExecutableFile(atPath: executable.path),
              FileManager.default.isExecutableFile(atPath: python.path) else {
            throw OperatorError.missingInstallation
        }

        let output = Pipe()
        let process = Process()
        process.executableURL = executable
        process.arguments = arguments
        process.environment = [
            "HOME": home.path,
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "PYTHONNOUSERSITE": "1",
        ]
        process.standardInput = FileHandle.nullDevice
        process.standardOutput = output
        process.standardError = FileHandle.nullDevice
        do {
            try process.run()
        } catch {
            throw OperatorError.commandFailed
        }
        let timeout = DispatchWorkItem {
            if process.isRunning { process.terminate() }
        }
        DispatchQueue.global().asyncAfter(deadline: .now() + 45, execute: timeout)
        defer { timeout.cancel() }

        var data = Data()
        while let chunk = try output.fileHandleForReading.read(upToCount: 16384), !chunk.isEmpty {
            guard data.count + chunk.count <= 1_048_576 else {
                if process.isRunning { process.terminate() }
                process.waitUntilExit()
                throw OperatorError.invalidResponse
            }
            data.append(chunk)
        }
        process.waitUntilExit()
        guard process.terminationReason == .exit, process.terminationStatus == 0 else {
            throw OperatorError.commandFailed
        }
        return data
    }
}
