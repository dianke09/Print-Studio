import AppKit
import CoreImage.CIFilterBuiltins
import SwiftUI

@main
@MainActor
struct PrintStudioMenu: App {
    @StateObject private var model = OperatorModel()

    var body: some Scene {
        MenuBarExtra("轻印 Hub", systemImage: "printer") {
            OperatorView(model: model)
        }
        .menuBarExtraStyle(.window)
    }
}

@MainActor
private final class OperatorModel: ObservableObject {
    @Published private(set) var status: ServiceStatus?
    @Published private(set) var diagnostics: HubDiagnostics.Hub?
    @Published private(set) var code: PairingCode?
    @Published private(set) var sessions: [PairingSession] = []
    @Published private(set) var devices: [PairedDevice] = []
    @Published private(set) var reachable = false
    @Published private(set) var busy = false
    @Published private(set) var notice: String?

    var canChangeAccess: Bool { reachable && diagnostics?.maintenanceMode != true }

    func refresh() async {
        await perform {
            let current = try await OperatorClient.read(ServiceStatus.self, for: .status)
            status = current
            guard current.installed, current.loaded else {
                clearConnection()
                return
            }
            do {
                async let pending = OperatorClient.read(PairingSessions.self, for: .pairingSessions)
                async let paired = OperatorClient.read(PairedDevices.self, for: .devices)
                async let report = OperatorClient.read(HubDiagnostics.self, for: .diagnostics)
                let (incoming, knownDevices, hubReport) = try await (pending, paired, report)
                sessions = incoming.sessions
                devices = knownDevices.devices
                diagnostics = hubReport.hub
                reachable = true
            } catch {
                clearConnection()
                throw error
            }
        }
    }

    func refreshSessions() async {
        guard reachable, !busy else { return }
        busy = true
        defer { busy = false }
        do {
            sessions = try await OperatorClient.read(PairingSessions.self, for: .pairingSessions).sessions
        } catch is CancellationError {
            return
        } catch {
            clearConnection()
            notice = "本机管理连接已断开。请刷新 Hub 状态。"
        }
    }

    func generateCode() async {
        guard canChangeAccess else { return }
        await perform {
            code = try await OperatorClient.read(PairingCode.self, for: .pairingCode)
        }
    }

    func decide(_ session: PairingSession, approve: Bool) async {
        guard canChangeAccess else { return }
        await perform {
            try await OperatorClient.perform(.decide(session.id, approve: approve))
            sessions.removeAll { $0.id == session.id }
            code = nil
            notice = approve ? "已批准。请在发起配对的设备上完成连接。" : "已拒绝配对。"
        }
    }

    func revoke(_ device: PairedDevice) async {
        guard canChangeAccess else { return }
        await perform {
            try await OperatorClient.perform(.revoke(device.id))
            devices = try await OperatorClient.read(PairedDevices.self, for: .devices).devices
            notice = "已撤销设备访问权限。"
        }
    }

    private func clearConnection() {
        reachable = false
        diagnostics = nil
        code = nil
        sessions = []
        devices = []
    }

    private func perform(_ operation: () async throws -> Void) async {
        guard !busy else { return }
        busy = true
        notice = nil
        defer { busy = false }
        do {
            try await operation()
        } catch is CancellationError {
            return
        } catch let error as OperatorError {
            notice = error.errorDescription
        } catch {
            notice = "本机管理命令未完成。请刷新后重试。"
        }
    }
}

private enum OperatorConfirmation: Identifiable {
    case approve(PairingSession)
    case revoke(PairedDevice)

    var id: String {
        switch self {
        case let .approve(session): return session.id
        case let .revoke(device): return device.id
        }
    }
}

@MainActor
private struct OperatorView: View {
    @ObservedObject var model: OperatorModel
    @State private var confirmation: OperatorConfirmation?

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Label("轻印 Hub", systemImage: "printer")
                    .font(.headline)
                Spacer()
                if model.busy {
                    ProgressView().controlSize(.small)
                }
                Button("刷新") { Task { await model.refresh() } }
                    .disabled(model.busy)
            }
            .padding(14)
            Divider()
            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    if let notice = model.notice {
                        Text(notice)
                            .font(.callout)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    statusGroup
                    pairingGroup
                    devicesGroup
                }
                .padding(14)
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            Divider()
            Button("退出菜单栏") { NSApplication.shared.terminate(nil) }
                .frame(maxWidth: .infinity, alignment: .trailing)
                .padding(12)
        }
        .frame(width: 400, height: 530)
        .task {
            await model.refresh()
            while !Task.isCancelled {
                do {
                    try await Task.sleep(nanoseconds: 4_000_000_000)
                } catch {
                    return
                }
                await model.refreshSessions()
            }
        }
        .alert(item: $confirmation) { action in
            switch action {
            case let .approve(request):
                Alert(title: Text("批准配对"), message: Text("允许「\(request.deviceName)」连接本机 Hub？"),
                      primaryButton: .default(Text("批准")) { Task { await model.decide(request, approve: true) } },
                      secondaryButton: .cancel(Text("取消")))
            case let .revoke(device):
                Alert(title: Text("撤销访问"), message: Text("「\(device.deviceName)」需要重新配对才可连接。"),
                      primaryButton: .destructive(Text("撤销")) { Task { await model.revoke(device) } },
                      secondaryButton: .cancel(Text("取消")))
            }
        }
    }

    private var statusGroup: some View {
        GroupBox("Hub 状态") {
            VStack(alignment: .leading, spacing: 6) {
                if let status = model.status {
                    if status.installed {
                        Text(model.reachable ? "本机管理服务已连接"
                             : status.loaded ? "登录服务已载入，管理连接未就绪" : "登录服务已停止")
                        Text("管理端口 \(status.adminPort)").foregroundStyle(.secondary)
                    } else {
                        Text("请先安装轻印 Hub。")
                    }
                } else {
                    Text("等待检查本机登录服务。").foregroundStyle(.secondary)
                }
                if let hub = model.diagnostics {
                    if hub.maintenanceMode == true {
                        Text("Hub 正在维护。配对与打印将在维护后恢复。")
                    }
                    if let address = hub.baseUrl {
                        Text(address)
                            .font(.system(.caption, design: .monospaced))
                            .textSelection(.enabled)
                    }
                    if let freeBytes = hub.freeBytes {
                        Text("可用磁盘 \(ByteCountFormatter.string(fromByteCount: freeBytes, countStyle: .file))")
                            .foregroundStyle(.secondary)
                    }
                    if hub.printWorker == false {
                        Text("打印任务处理服务不可用。")
                    }
                    if let queues = hub.printers, !queues.isEmpty {
                        ForEach(queues) { queue in
                            let state = queue.acceptingJobs.map { $0 ? "接受任务" : "暂停接收" } ?? "状态未知"
                            Text("\(queue.displayName) · \(state)")
                                .font(.caption)
                        }
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private var pairingGroup: some View {
        GroupBox("配对手机") {
            VStack(alignment: .leading, spacing: 8) {
                Button("生成配对码") { Task { await model.generateCode() } }
                    .disabled(!model.canChangeAccess || model.busy)
                if let code = model.code {
                    TimelineView(.periodic(from: .now, by: 1)) { timeline in
                        if code.expiresAt > timeline.date {
                            PairingCodeView(code: code)
                        } else {
                            Text("配对码已过期。请重新生成。").foregroundStyle(.secondary)
                        }
                    }
                }
                if model.sessions.isEmpty {
                    Text("暂无配对请求。").foregroundStyle(.secondary)
                }
                ForEach(model.sessions) { request in
                    Divider()
                    VStack(alignment: .leading, spacing: 4) {
                        Text(request.deviceName).font(.body.weight(.semibold))
                        Text(request.peer).font(.caption).foregroundStyle(.secondary)
                        HStack {
                            Button("拒绝") { Task { await model.decide(request, approve: false) } }
                            Button("批准") { confirmation = .approve(request) }
                        }
                        .disabled(!model.canChangeAccess || model.busy)
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private var devicesGroup: some View {
        GroupBox("设备访问") {
            VStack(alignment: .leading, spacing: 8) {
                if model.devices.isEmpty {
                    Text("暂无设备记录。").foregroundStyle(.secondary)
                }
                ForEach(model.devices) { device in
                    HStack {
                        VStack(alignment: .leading, spacing: 4) {
                            Text(device.deviceName).font(.body.weight(.semibold))
                            if let revokedAt = device.revokedAt {
                                Text("撤销于 \(revokedAt.formatted(date: .abbreviated, time: .shortened))")
                                    .font(.caption).foregroundStyle(.secondary)
                            } else {
                                Text("上次连接 \(device.lastSeen.formatted(date: .abbreviated, time: .shortened))")
                                    .font(.caption).foregroundStyle(.secondary)
                            }
                        }
                        Spacer(minLength: 10)
                        if device.revokedAt == nil {
                            Button("撤销") { confirmation = .revoke(device) }
                                .disabled(!model.canChangeAccess || model.busy)
                        }
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

private struct PairingCodeView: View {
    let code: PairingCode

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            if let image = qrImage {
                Image(nsImage: image)
                    .interpolation(.none)
                    .resizable()
                    .scaledToFit()
                    .frame(width: 145, height: 145)
                    .padding(12)
                    .background(Color.white)
                    .accessibilityLabel("轻印配对二维码")
            }
            HStack {
                Text(code.code).font(.system(.title3, design: .monospaced))
                    .textSelection(.enabled)
                Text(code.expiresAt, style: .timer)
                    .font(.caption.monospacedDigit())
                    .foregroundStyle(.secondary)
            }
        }
    }

    private var qrImage: NSImage? {
        let filter = CIFilter.qrCodeGenerator()
        filter.message = Data(code.qrPayload.utf8)
        filter.correctionLevel = "M"
        guard let output = filter.outputImage else { return nil }
        let image = output.transformed(by: CGAffineTransform(scaleX: 6, y: 6))
        guard let pixels = CIContext().createCGImage(image, from: image.extent) else { return nil }
        return NSImage(cgImage: pixels, size: NSSize(width: image.extent.width, height: image.extent.height))
    }
}
