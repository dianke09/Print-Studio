import Darwin
import Foundation
import ImageCaptureCore

struct ScannerResult: Encodable {
    let device: String
    let sources: [String]
    let checkedSource: String
    let supportedDpi: [Int]
}

enum Source: String {
    case flatbed
    case adf

    var type: ICScannerFunctionalUnitType {
        switch self {
        case .flatbed: return .flatbed
        case .adf: return .documentFeeder
        }
    }
}

final class ScannerProbe: NSObject, ICDeviceBrowserDelegate, ICScannerDeviceDelegate {
    var scanners: [ICScannerDevice] = []
    var source: Source?
    var result: ScannerResult?
    var error: String?
    private var checkingSelection = false

    func deviceBrowser(_ browser: ICDeviceBrowser, didAdd device: ICDevice, moreComing: Bool) {
        if let scanner = device as? ICScannerDevice {
            scanners.append(scanner)
        }
    }

    func deviceBrowser(_ browser: ICDeviceBrowser, didRemove device: ICDevice, moreGoing: Bool) {
        scanners.removeAll { $0 === device }
    }

    func device(_ device: ICDevice, didOpenSessionWithError sessionError: Error?) {
        if let sessionError {
            error = sessionError.localizedDescription
            return
        }
        guard let scanner = device as? ICScannerDevice, let source else { return }
        guard scanner.availableFunctionalUnitTypes.contains(where: { $0.uintValue == source.type.rawValue }) else {
            error = "当前扫描仪未报告所选进纸来源。"
            return
        }
        checkingSelection = true
        scanner.requestSelect(source.type)
    }

    func device(_ device: ICDevice, didCloseSessionWithError sessionError: Error?) {
        if let sessionError {
            error = sessionError.localizedDescription
        }
    }

    func didRemove(_ device: ICDevice) {
        error = "扫描仪在检查期间断开。"
    }

    func scannerDevice(_ scanner: ICScannerDevice, didSelect unit: ICScannerFunctionalUnit, error selectionError: Error?) {
        guard checkingSelection, let source else { return }
        if let selectionError {
            error = selectionError.localizedDescription
            return
        }
        guard unit.type == source.type else {
            error = "扫描仪返回了其他进纸来源。"
            return
        }
        let sources = [Source.flatbed, .adf].filter { candidate in
            scanner.availableFunctionalUnitTypes.contains { $0.uintValue == candidate.type.rawValue }
        }
        result = ScannerResult(
            device: scanner.name ?? "未命名扫描仪",
            sources: sources.map(\.rawValue),
            checkedSource: source.rawValue,
            supportedDpi: Array(unit.supportedResolutions)
        )
    }
}

func fail(_ message: String) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(EXIT_FAILURE)
}

func emit<T: Encodable>(_ value: T) {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    do {
        let json = try encoder.encode(value)
        FileHandle.standardOutput.write(json)
        FileHandle.standardOutput.write(Data([10]))
    } catch {
        fail("无法编码扫描仪检查结果。")
    }
}

let arguments = Array(CommandLine.arguments.dropFirst())
let isList = arguments == ["list"]
let selectedSource = arguments.count == 3 && arguments[0] == "check"
    ? Source(rawValue: arguments[2])
    : nil
guard isList || selectedSource != nil else {
    fail("用法\n  scanner-probe list\n  scanner-probe check <设备名称> <flatbed|adf>")
}

let probe = ScannerProbe()
let browser = ICDeviceBrowser()
browser.delegate = probe

// Apple documents combining device and location bits for this property.
let scannerBits = ICDeviceTypeMask.scanner.rawValue
let locations = ICDeviceLocationTypeMask.local.rawValue | ICDeviceLocationTypeMask.bonjour.rawValue
guard let mask = ICDeviceTypeMask(rawValue: scannerBits | locations) else {
    fail("当前 ImageCaptureCore SDK 无法构造扫描仪发现掩码。")
}
browser.browsedDeviceTypeMask = mask
let wakeTimer = Timer(timeInterval: 0.2, repeats: true) { _ in }
RunLoop.current.add(wakeTimer, forMode: .default)
browser.start()
RunLoop.current.run(until: Date().addingTimeInterval(8))

if isList {
    let devices = probe.scanners.compactMap(\.name).sorted()
    browser.stop()
    emit(devices)
    exit(devices.isEmpty ? EXIT_FAILURE : EXIT_SUCCESS)
}

let matches = probe.scanners.filter { $0.name == arguments[1] }
guard matches.count == 1, let scanner = matches.first else {
    browser.stop()
    fail("扫描仪未找到或存在重名。请重新检查设备名称及网络。")
}
probe.source = selectedSource
scanner.delegate = probe
scanner.requestOpenSession()
let deadline = ProcessInfo.processInfo.systemUptime + 15
while probe.result == nil && probe.error == nil && ProcessInfo.processInfo.systemUptime < deadline {
    RunLoop.current.run(until: Date().addingTimeInterval(0.1))
}

if scanner.hasOpenSession {
    scanner.requestCloseSession()
    RunLoop.current.run(until: Date().addingTimeInterval(1))
}
browser.stop()
if let result = probe.result {
    emit(result)
    exit(EXIT_SUCCESS)
}
fail(probe.error ?? "等待扫描仪会话或进纸来源超时。")
