import AVFoundation
import AppKit
import AudioToolbox
import CoreAudio
import Darwin
import Foundation

private enum RecorderError: Error, LocalizedError {
    case microphoneDenied
    case noInput
    case inputUnavailable
    case invalidSocket
    case invalidResponse

    var errorDescription: String? {
        switch self {
        case .microphoneDenied:
            return "Microphone access is off. Allow it in System Settings, then try again."
        case .noInput:
            return "No microphone input is available."
        case .inputUnavailable:
            return "The selected audio input is unavailable. Choose another input or None — video only."
        case .invalidSocket:
            return "The local recorder service is not available."
        case .invalidResponse:
            return "The local recorder returned an invalid response."
        }
    }
}

private struct AudioSegmentReport: Encodable {
    let file: String
    let firstSampleMonotonicNs: Int64
    let stoppedMonotonicNs: Int64
    let sampleRate: Double
    let channels: UInt32
    let frames: Int64
}

private struct AudioInputDevice: Equatable {
    let id: AudioDeviceID
    let uid: String
    let name: String
}

private enum AudioInputSelection: Equatable {
    case none
    case systemDefault
    case device(uid: String, name: String)

    static let defaultsKey = "recordFlow.audioInputSelection"
    static let deviceUIDKey = "recordFlow.audioInputDeviceUID"
    static let deviceNameKey = "recordFlow.audioInputDeviceName"

    static func load(from defaults: UserDefaults = .standard) -> AudioInputSelection {
        switch defaults.string(forKey: defaultsKey) {
        case "none":
            return .none
        case "device":
            guard let uid = defaults.string(forKey: deviceUIDKey), !uid.isEmpty else {
                return .systemDefault
            }
            return .device(
                uid: uid,
                name: defaults.string(forKey: deviceNameKey) ?? "Selected microphone"
            )
        default:
            return .systemDefault
        }
    }

    var storageValue: String {
        switch self {
        case .none: return "none"
        case .systemDefault: return "system-default"
        case .device: return "device"
        }
    }

    var deviceUID: String? {
        if case let .device(uid, _) = self { return uid }
        return nil
    }

    var savedDeviceName: String? {
        if case let .device(_, name) = self { return name }
        return nil
    }
}

private enum AudioInputCatalog {
    static func inputDevices() -> [AudioInputDevice] {
        var address = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDevices,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(
            AudioObjectID(kAudioObjectSystemObject), &address, 0, nil, &size
        ) == noErr, size >= UInt32(MemoryLayout<AudioDeviceID>.size) else {
            return []
        }
        let count = Int(size) / MemoryLayout<AudioDeviceID>.size
        var ids = [AudioDeviceID](repeating: 0, count: count)
        guard AudioObjectGetPropertyData(
            AudioObjectID(kAudioObjectSystemObject), &address, 0, nil, &size, &ids
        ) == noErr else {
            return []
        }
        return ids.compactMap { id in
            guard hasInputChannels(id),
                  let uid = stringProperty(id, selector: kAudioDevicePropertyDeviceUID),
                  let name = stringProperty(id, selector: kAudioObjectPropertyName) else {
                return nil
            }
            return AudioInputDevice(id: id, uid: uid, name: name)
        }.sorted {
            let order = $0.name.localizedCaseInsensitiveCompare($1.name)
            return order == .orderedSame ? $0.uid < $1.uid : order == .orderedAscending
        }
    }

    static func resolve(_ selection: AudioInputSelection) throws -> AudioInputDevice? {
        switch selection {
        case .none:
            return nil
        case .systemDefault:
            guard let id = defaultInputID(),
                  let device = inputDevices().first(where: { $0.id == id }) else {
                throw RecorderError.noInput
            }
            return device
        case let .device(uid, _):
            guard let device = inputDevices().first(where: { $0.uid == uid }) else {
                throw RecorderError.inputUnavailable
            }
            return device
        }
    }

    static func currentDeviceID(uid: String) -> AudioDeviceID? {
        inputDevices().first(where: { $0.uid == uid })?.id
    }

    private static func defaultInputID() -> AudioDeviceID? {
        var address = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultInputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var id: AudioDeviceID = kAudioObjectUnknown
        var size = UInt32(MemoryLayout<AudioDeviceID>.size)
        guard AudioObjectGetPropertyData(
            AudioObjectID(kAudioObjectSystemObject), &address, 0, nil, &size, &id
        ) == noErr, id != kAudioObjectUnknown else {
            return nil
        }
        return id
    }

    private static func stringProperty(
        _ object: AudioObjectID,
        selector: AudioObjectPropertySelector
    ) -> String? {
        var address = AudioObjectPropertyAddress(
            mSelector: selector,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var value: Unmanaged<CFString>?
        var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
        guard AudioObjectGetPropertyData(
            object, &address, 0, nil, &size, &value
        ) == noErr, let value else {
            return nil
        }
        let result = value.takeUnretainedValue() as String
        return result.isEmpty ? nil : result
    }

    private static func hasInputChannels(_ id: AudioDeviceID) -> Bool {
        var address = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyStreamConfiguration,
            mScope: kAudioDevicePropertyScopeInput,
            mElement: kAudioObjectPropertyElementMain
        )
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(id, &address, 0, nil, &size) == noErr,
              size >= UInt32(MemoryLayout<AudioBufferList>.size) else {
            return false
        }
        let storage = UnsafeMutableRawPointer.allocate(
            byteCount: Int(size),
            alignment: MemoryLayout<AudioBufferList>.alignment
        )
        defer { storage.deallocate() }
        let buffers = storage.bindMemory(to: AudioBufferList.self, capacity: 1)
        guard AudioObjectGetPropertyData(id, &address, 0, nil, &size, buffers) == noErr else {
            return false
        }
        return UnsafeMutableAudioBufferListPointer(buffers)
            .contains(where: { $0.mNumberChannels > 0 })
    }
}

private final class MicrophoneRecorder {
    private let simulatePermissionDenialForTesting: Bool
    private let condition = NSCondition()
    private var engine: AVAudioEngine?
    private var outputFile: AVAudioFile?
    private var firstSampleNs: Int64?
    private var totalFrames: Int64 = 0
    private var sampleRate: Double = 0
    private var channelCount: UInt32 = 0
    private var currentPath: URL?
    private var recordingEnabled = false
    private var recordingStartHostTime: UInt64?
    private var discardNextBufferWithoutHostTime = false
    private var lastLevel: Float = 0
    private var callbackError = false
    private var lastBufferUptime: TimeInterval?

    init(simulatePermissionDenialForTesting: Bool = false) {
        self.simulatePermissionDenialForTesting = simulatePermissionDenialForTesting
    }

    var level: Float {
        condition.lock()
        defer { condition.unlock() }
        return lastLevel
    }

    var isCapturing: Bool {
        condition.lock()
        defer { condition.unlock() }
        guard let engine, outputFile != nil, engine.isRunning,
              let lastBufferUptime,
              ProcessInfo.processInfo.systemUptime - lastBufferUptime < 1 else { return false }
        let format = engine.inputNode.outputFormat(forBus: 0)
        return format.sampleRate == sampleRate
            && format.channelCount == channelCount
            && format.sampleRate > 0
            && format.channelCount > 0
            && !callbackError
    }

    var hasWriteError: Bool {
        condition.lock()
        defer { condition.unlock() }
        return callbackError
    }

    func authorize() async throws {
        // This explicit test-only switch exercises denial handling without changing TCC.
        if simulatePermissionDenialForTesting {
            throw RecorderError.microphoneDenied
        }
        let authorization = AVCaptureDevice.authorizationStatus(for: .audio)
        if authorization == .notDetermined {
            let granted = await withCheckedContinuation { continuation in
                AVCaptureDevice.requestAccess(for: .audio) { result in
                    continuation.resume(returning: result)
                }
            }
            guard granted else {
                throw RecorderError.microphoneDenied
            }
        } else if authorization != .authorized {
            throw RecorderError.microphoneDenied
        }
    }

    func start(path: URL, deviceID: AudioDeviceID) async throws {
        try await authorize()
        try startAuthorized(path: path, deviceID: deviceID)
    }

    private func startAuthorized(path: URL, deviceID: AudioDeviceID) throws {
        let audioEngine = AVAudioEngine()
        let input = audioEngine.inputNode
        guard let audioUnit = input.audioUnit else {
            throw RecorderError.noInput
        }
        var selectedDeviceID = deviceID
        let deviceStatus = AudioUnitSetProperty(
            audioUnit,
            kAudioOutputUnitProperty_CurrentDevice,
            kAudioUnitScope_Global,
            0,
            &selectedDeviceID,
            UInt32(MemoryLayout<AudioDeviceID>.size)
        )
        guard deviceStatus == noErr else {
            throw RecorderError.inputUnavailable
        }
        let format = input.outputFormat(forBus: 0)
        guard format.sampleRate > 0, format.channelCount > 0 else {
            throw RecorderError.noInput
        }
        try FileManager.default.createDirectory(
            at: path.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        condition.lock()
        firstSampleNs = nil
        totalFrames = 0
        sampleRate = format.sampleRate
        channelCount = format.channelCount
        lastLevel = 0
        recordingEnabled = false
        recordingStartHostTime = nil
        discardNextBufferWithoutHostTime = false
        lastBufferUptime = nil
        callbackError = false
        currentPath = path
        condition.unlock()

        do {
            let file = try AVAudioFile(
                forWriting: path,
                settings: format.settings,
                commonFormat: format.commonFormat,
                interleaved: format.isInterleaved
            )
            try FileManager.default.setAttributes(
                [.posixPermissions: 0o600],
                ofItemAtPath: path.path
            )
            condition.lock()
            outputFile = file
            engine = audioEngine
            condition.unlock()

            input.installTap(onBus: 0, bufferSize: 1024, format: format) { [weak self] buffer, time in
                guard let self else { return }
                self.consume(buffer: buffer, time: time)
            }
            audioEngine.prepare()
            try audioEngine.start()

            condition.lock()
            let deadline = Date(timeIntervalSinceNow: 3)
            while lastBufferUptime == nil && !callbackError {
                if !condition.wait(until: deadline) {
                    break
                }
            }
            let hasInput = lastBufferUptime != nil
            let failed = callbackError
            condition.unlock()
            guard hasInput, !failed else {
                stopAndDiscard()
                throw RecorderError.noInput
            }
        } catch {
            stopAndDiscard()
            throw error
        }
    }

    func beginRecording() throws {
        condition.lock()
        defer { condition.unlock() }
        guard engine != nil, outputFile != nil, lastBufferUptime != nil,
              !callbackError else {
            throw RecorderError.noInput
        }
        recordingStartHostTime = mach_absolute_time()
        discardNextBufferWithoutHostTime = true
        recordingEnabled = true
    }

    func stop() -> AudioSegmentReport? {
        condition.lock()
        let currentEngine = engine
        let path = currentPath
        condition.unlock()
        guard let currentEngine, let path else { return nil }

        currentEngine.inputNode.removeTap(onBus: 0)
        currentEngine.stop()
        condition.lock()
        let firstSample = firstSampleNs
        let frames = totalFrames
        let rate = sampleRate
        let channels = channelCount
        recordingEnabled = false
        recordingStartHostTime = nil
        discardNextBufferWithoutHostTime = false
        outputFile = nil
        engine = nil
        currentPath = nil
        lastLevel = 0
        lastBufferUptime = nil
        callbackError = false
        condition.unlock()
        guard let firstSample else {
            try? FileManager.default.removeItem(at: path)
            return nil
        }
        try? FileManager.default.setAttributes(
            [.posixPermissions: 0o600],
            ofItemAtPath: path.path
        )
        return AudioSegmentReport(
            file: path.lastPathComponent,
            firstSampleMonotonicNs: firstSample,
            stoppedMonotonicNs: Int64(ProcessInfo.processInfo.systemUptime * 1_000_000_000),
            sampleRate: rate,
            channels: channels,
            frames: frames
        )
    }

    private func stopAndDiscard() {
        condition.lock()
        let currentEngine = engine
        let path = currentPath
        condition.unlock()
        currentEngine?.inputNode.removeTap(onBus: 0)
        currentEngine?.stop()
        condition.lock()
        outputFile = nil
        engine = nil
        currentPath = nil
        recordingEnabled = false
        recordingStartHostTime = nil
        discardNextBufferWithoutHostTime = false
        lastLevel = 0
        lastBufferUptime = nil
        condition.unlock()
        if let path {
            try? FileManager.default.removeItem(at: path)
        }
    }

    func cancel() {
        stopAndDiscard()
    }

    private func consume(buffer: AVAudioPCMBuffer, time: AVAudioTime) {
        condition.lock()
        guard let file = outputFile else {
            condition.unlock()
            return
        }
        do {
            lastLevel = Self.meterValue(fromRMS: Self.rms(buffer))
            lastBufferUptime = ProcessInfo.processInfo.systemUptime
            if recordingEnabled {
                let bufferIsAfterStart: Bool
                if time.isHostTimeValid, let recordingStartHostTime {
                    discardNextBufferWithoutHostTime = false
                    bufferIsAfterStart = time.hostTime >= recordingStartHostTime
                } else if discardNextBufferWithoutHostTime {
                    discardNextBufferWithoutHostTime = false
                    bufferIsAfterStart = false
                } else {
                    bufferIsAfterStart = true
                }
                if bufferIsAfterStart {
                    try file.write(from: buffer)
                    if firstSampleNs == nil {
                        if time.isHostTimeValid {
                            firstSampleNs = Int64(
                                AVAudioTime.seconds(forHostTime: time.hostTime) * 1_000_000_000
                            )
                        } else {
                            firstSampleNs = Int64(
                                ProcessInfo.processInfo.systemUptime * 1_000_000_000
                            )
                        }
                    }
                    totalFrames += Int64(buffer.frameLength)
                }
            }
            condition.broadcast()
        } catch {
            callbackError = true
            condition.broadcast()
        }
        condition.unlock()
    }

    private static func rms(_ buffer: AVAudioPCMBuffer) -> Float {
        let frameCount = Int(buffer.frameLength)
        let channelCount = Int(buffer.format.channelCount)
        guard frameCount > 0, channelCount > 0 else { return 0 }
        var total: Double = 0
        switch buffer.format.commonFormat {
        case .pcmFormatFloat32:
            guard let channels = buffer.floatChannelData else { return 0 }
            for channel in 0..<channelCount {
                for frame in 0..<frameCount {
                    let channelIndex = buffer.format.isInterleaved ? 0 : channel
                    let frameIndex = buffer.format.isInterleaved
                        ? frame * channelCount + channel
                        : frame
                    let value = Double(channels[channelIndex][frameIndex])
                    total += value * value
                }
            }
        case .pcmFormatInt16:
            guard let channels = buffer.int16ChannelData else { return 0 }
            for channel in 0..<channelCount {
                for frame in 0..<frameCount {
                    let channelIndex = buffer.format.isInterleaved ? 0 : channel
                    let frameIndex = buffer.format.isInterleaved
                        ? frame * channelCount + channel
                        : frame
                    let value = Double(channels[channelIndex][frameIndex]) / 32_768
                    total += value * value
                }
            }
        case .pcmFormatInt32:
            guard let channels = buffer.int32ChannelData else { return 0 }
            for channel in 0..<channelCount {
                for frame in 0..<frameCount {
                    let channelIndex = buffer.format.isInterleaved ? 0 : channel
                    let frameIndex = buffer.format.isInterleaved
                        ? frame * channelCount + channel
                        : frame
                    let value =
                        Double(channels[channelIndex][frameIndex]) / 2_147_483_648
                    total += value * value
                }
            }
        default:
            return 0
        }
        return Float(sqrt(total / Double(frameCount * channelCount)))
    }

    private static func meterValue(fromRMS rms: Float) -> Float {
        guard rms.isFinite, rms > 0 else { return 0 }
        let decibels = 20 * log10(Double(rms))
        // Ignore very low room noise while keeping conversational speech
        // visible, without changing the samples written to the WAV file.
        return Float(min(1, max(0, (decibels + 58) / 46)))
    }
}

private final class LocalRecorderClient: @unchecked Sendable {
    let socketPath: String
    private let lock = NSLock()

    init(socketPath: String) {
        self.socketPath = socketPath
    }

    func request(_ command: String, values: [String: Any] = [:]) throws -> [String: Any] {
        lock.lock()
        defer { lock.unlock() }
        var request = values
        request["command"] = command
        let body = try JSONSerialization.data(withJSONObject: request, options: [])
        let descriptor = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
        guard descriptor >= 0 else { throw RecorderError.invalidSocket }
        defer { Darwin.close(descriptor) }
        let timeoutSeconds: Int = command == "stop" ? 60 :
            (["activate", "pause", "resume"].contains(command) ? 20 : 4)
        var timeout = timeval(tv_sec: timeoutSeconds, tv_usec: 0)
        withUnsafePointer(to: &timeout) { pointer in
            _ = Darwin.setsockopt(
                descriptor,
                SOL_SOCKET,
                SO_RCVTIMEO,
                pointer,
                socklen_t(MemoryLayout<timeval>.size)
            )
            _ = Darwin.setsockopt(
                descriptor,
                SOL_SOCKET,
                SO_SNDTIMEO,
                pointer,
                socklen_t(MemoryLayout<timeval>.size)
            )
        }

        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let pathBytes = Array(socketPath.utf8)
        guard pathBytes.count < MemoryLayout.size(ofValue: address.sun_path) else {
            throw RecorderError.invalidSocket
        }
        withUnsafeMutablePointer(to: &address.sun_path) { pointer in
            pointer.withMemoryRebound(to: CChar.self, capacity: pathBytes.count + 1) { path in
                for (index, byte) in pathBytes.enumerated() {
                    path[index] = CChar(bitPattern: byte)
                }
                path[pathBytes.count] = 0
            }
        }
        let connectResult = withUnsafePointer(to: &address) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { socketAddress in
                Darwin.connect(
                    descriptor,
                    socketAddress,
                    socklen_t(MemoryLayout<sockaddr_un>.size)
                )
            }
        }
        guard connectResult == 0 else { throw RecorderError.invalidSocket }

        var line = body
        line.append(10)
        let sent = line.withUnsafeBytes { bytes in
            Darwin.send(descriptor, bytes.baseAddress, bytes.count, 0)
        }
        guard sent == line.count else { throw RecorderError.invalidSocket }
        var response = Data()
        var buffer = [UInt8](repeating: 0, count: 4096)
        while response.count < 64 * 1024 {
            let count = Darwin.recv(descriptor, &buffer, buffer.count, 0)
            if count <= 0 { break }
            response.append(contentsOf: buffer[0..<count])
            if response.contains(10) { break }
        }
        guard let result = try JSONSerialization.jsonObject(with: response) as? [String: Any],
              result["ok"] as? Bool == true,
              let payload = result["result"] as? [String: Any] else {
            let message = (try? JSONSerialization.jsonObject(with: response) as? [String: Any])?["error"] as? String
            throw NSError(
                domain: "RecordFlow",
                code: 1,
                userInfo: [NSLocalizedDescriptionKey: message ?? RecorderError.invalidResponse.localizedDescription]
            )
        }
        return payload
    }
}

@MainActor
private final class RecorderApp: NSObject, NSApplicationDelegate {
    private let microphone = MicrophoneRecorder(
        simulatePermissionDenialForTesting: CommandLine.arguments.contains(
            "--test-simulate-microphone-denial"
        )
    )
    private var client: LocalRecorderClient!
    private var controllerLockDescriptor: Int32 = -1
    private var outputDirectory: URL?
    private var activeAudio: [AudioSegmentReport] = []
    private var state = "READY"
    private var serviceState = "unknown"
    private var queuedFlow: String?
    private var currentFlow: String?
    private var audioInputSelection = AudioInputSelection.systemDefault
    private var resolvedAudioInput: AudioInputDevice?
    private var recordingAudioMode = "microphone"
    private var audioFailureReported = false
    private var lastResult: String?
    private var lastResultPath: URL?
    private var lastError: String?
    private var statusItem: NSStatusItem?
    private lazy var stopTemplateImage = Self.loadStopTemplateImage()
    private var timer: Timer?
    private var requestInFlight = false
    private var statusPollInFlight = false
    private var initialStatusChecked = false
    private var recoveryStarted = false
    private var stopRequested = false
    private var lastServiceResponse = Date()
    private var recordingStartedUptime = ProcessInfo.processInfo.systemUptime
    private var audioPreferences: UserDefaults {
        if CommandLine.arguments.contains("--test-isolated-audio-preferences"),
           let suite = UserDefaults(suiteName: "com.automaticumbrella.recordflow.ui-test") {
            return suite
        }
        return .standard
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        audioInputSelection = AudioInputSelection.load(from: audioPreferences)
        let arguments = CommandLine.arguments
        if arguments.contains("--test-force-missing-audio-device") {
            audioInputSelection = .device(
                uid: "record-flow-test-missing-device",
                name: "Fixture Missing Input"
            )
        }
        let argumentSocket: String? = {
            guard let index = arguments.firstIndex(of: "--socket"),
                  arguments.indices.contains(index + 1) else { return nil }
            return arguments[index + 1]
        }()
        guard let socketPath = argumentSocket ??
                Bundle.main.infoDictionary?["RecordFlowSocketPath"] as? String,
              acquireControllerLock(socketPath: socketPath) else {
            NSApp.terminate(nil)
            return
        }
        client = LocalRecorderClient(socketPath: socketPath)
        timer = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.tick() }
        }
        NSApp.dockTile.badgeLabel = nil
        refreshDockTile()
    }

    func applicationDockMenu(_ sender: NSApplication) -> NSMenu? {
        let menu = NSMenu()
        menu.autoenablesItems = false

        let summary = NSMenuItem(title: dockSummary, action: nil, keyEquivalent: "")
        summary.isEnabled = false
        menu.addItem(summary)
        if let lastResult {
            let result = NSMenuItem(title: "Last recording: \(lastResult)", action: nil, keyEquivalent: "")
            result.isEnabled = false
            menu.addItem(result)
        }
        if lastResultPath != nil {
            let showFolder = NSMenuItem(
                title: "Show recording in Finder",
                action: #selector(openLastRecording),
                keyEquivalent: ""
            )
            showFolder.image = symbolImage("folder")
            showFolder.target = self
            showFolder.isEnabled = true
            menu.addItem(showFolder)
        }
        if let lastError {
            let error = NSMenuItem(title: lastError, action: nil, keyEquivalent: "")
            error.image = symbolImage("exclamationmark.triangle")
            error.isEnabled = false
            menu.addItem(error)
        }

        let audioInput = NSMenuItem(title: "Audio Input", action: nil, keyEquivalent: "")
        audioInput.isEnabled = !isSessionActive && !requestInFlight
        let audioMenu = NSMenu()
        addAudioSelection(
            title: "None — video only",
            selection: .none,
            to: audioMenu,
            enabled: audioInput.isEnabled
        )
        addAudioSelection(
            title: "System Default",
            selection: .systemDefault,
            to: audioMenu,
            enabled: audioInput.isEnabled
        )
        let devices = AudioInputCatalog.inputDevices()
        let duplicateNames = Dictionary(grouping: devices, by: \.name)
        for device in devices {
            let title = (duplicateNames[device.name]?.count ?? 0) > 1
                ? "\(device.name) — \(device.uid.suffix(6))"
                : device.name
            addAudioSelection(
                title: title,
                selection: .device(uid: device.uid, name: device.name),
                to: audioMenu,
                enabled: audioInput.isEnabled
            )
        }
        if case let .device(uid, name) = audioInputSelection,
           !devices.contains(where: { $0.uid == uid }) {
            let unavailable = NSMenuItem(
                title: "\(name) (Unavailable)",
                action: nil,
                keyEquivalent: ""
            )
            unavailable.state = .on
            unavailable.isEnabled = false
            audioMenu.addItem(unavailable)
        }
        audioInput.submenu = audioMenu
        menu.addItem(audioInput)

        menu.addItem(.separator())
        let newRecording = NSMenuItem(
            title: queuedFlow.map { "New Recording — \($0)" } ?? "New Recording",
            action: #selector(startRecordingFromDock),
            keyEquivalent: ""
        )
        newRecording.image = symbolImage("record.circle")
        newRecording.target = self
        newRecording.isEnabled = canStart
        menu.addItem(newRecording)

        let pause = NSMenuItem(title: "Pause", action: #selector(pauseRecording), keyEquivalent: "")
        pause.image = symbolImage("pause.fill")
        pause.target = self
        pause.isEnabled = !requestInFlight && state == "RECORDING"
        menu.addItem(pause)

        let resume = NSMenuItem(title: "Resume", action: #selector(resumeRecording), keyEquivalent: "")
        resume.image = symbolImage("play.fill")
        resume.target = self
        resume.isEnabled = !requestInFlight && state == "PAUSED"
        menu.addItem(resume)

        menu.addItem(.separator())
        let close = NSMenuItem(
            title: "Close Browser Session",
            action: #selector(closeSession),
            keyEquivalent: ""
        )
        close.image = symbolImage("rectangle.on.rectangle")
        close.target = self
        close.isEnabled = !requestInFlight &&
            (serviceState == "ready" || serviceState == "complete" ||
             serviceState == "failed" || serviceState == "recovered") &&
            !isSessionActive
        menu.addItem(close)
        return menu
    }

    private func addAudioSelection(
        title: String,
        selection: AudioInputSelection,
        to menu: NSMenu,
        enabled: Bool
    ) {
        let item = NSMenuItem(
            title: title,
            action: #selector(selectAudioInput(_:)),
            keyEquivalent: ""
        )
        item.target = self
        item.representedObject = selection
        item.isEnabled = enabled
        item.state = audioInputSelection == selection ? .on : .off
        menu.addItem(item)
    }

    @objc private func selectAudioInput(_ sender: NSMenuItem) {
        guard !isSessionActive, !requestInFlight,
              let selection = sender.representedObject as? AudioInputSelection else {
            return
        }
        audioInputSelection = selection
        let defaults = audioPreferences
        defaults.set(selection.storageValue, forKey: AudioInputSelection.defaultsKey)
        if case let .device(uid, name) = selection {
            defaults.set(uid, forKey: AudioInputSelection.deviceUIDKey)
            defaults.set(name, forKey: AudioInputSelection.deviceNameKey)
        } else {
            defaults.removeObject(forKey: AudioInputSelection.deviceUIDKey)
            defaults.removeObject(forKey: AudioInputSelection.deviceNameKey)
        }
        refreshDockTile()
    }

    func applicationShouldHandleReopen(
        _ sender: NSApplication,
        hasVisibleWindows: Bool
    ) -> Bool {
        true
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if state == "CLOSED" { return .terminateNow }
        guard !requestInFlight, !isSessionActive else {
            lastError = "Stop and save the active recording before quitting."
            refreshDockTile()
            return .terminateCancel
        }
        // Quitting the controller does not silently close the authenticated browser service.
        return .terminateNow
    }

    func applicationWillTerminate(_ notification: Notification) {
        timer?.invalidate()
        if controllerLockDescriptor >= 0 {
            var lock = flock()
            lock.l_type = Int16(F_UNLCK)
            lock.l_whence = Int16(SEEK_SET)
            _ = Darwin.fcntl(controllerLockDescriptor, F_SETLK, &lock)
            Darwin.close(controllerLockDescriptor)
            controllerLockDescriptor = -1
        }
    }

    private var isSessionActive: Bool {
        ["STARTING", "RECORDING", "PAUSING", "PAUSED", "RESUMING", "SAVING"].contains(state) ||
            statusItem != nil
    }

    private var canStart: Bool {
        !requestInFlight &&
            (serviceState == "ready" || serviceState == "complete" || serviceState == "recovered") &&
            !isSessionActive
    }

    private var dockSummary: String {
        if isSessionActive { return "Record Flow — \(currentFlow ?? "Recording")" }
        if serviceState == "ready" { return "Record Flow — Ready" }
        if serviceState == "complete" { return "Record Flow — Ready for another recording" }
        if serviceState == "recovered" { return "Record Flow — Ready after partial recovery" }
        if serviceState == "failed" { return "Record Flow — Partial recording needs attention" }
        if serviceState == "closed" { return "Record Flow — Browser session closed" }
        return lastError == nil ? "Record Flow — Connecting to browser session" : "Record Flow — Needs attention"
    }

    private func acquireControllerLock(socketPath: String) -> Bool {
        let lockPath = (socketPath as NSString).appendingPathExtension("controller-lock") ??
            socketPath + ".controller-lock"
        let directory = URL(fileURLWithPath: lockPath).deletingLastPathComponent()
        do {
            try FileManager.default.createDirectory(
                at: directory,
                withIntermediateDirectories: true,
                attributes: [.posixPermissions: 0o700]
            )
            try FileManager.default.setAttributes(
                [.posixPermissions: 0o700],
                ofItemAtPath: directory.path
            )
        } catch {
            return false
        }
        let descriptor = Darwin.open(lockPath, O_CREAT | O_RDWR, S_IRUSR | S_IWUSR)
        guard descriptor >= 0 else { return false }
        var lock = flock()
        lock.l_type = Int16(F_WRLCK)
        lock.l_whence = Int16(SEEK_SET)
        guard Darwin.fcntl(descriptor, F_SETLK, &lock) == 0 else {
            Darwin.close(descriptor)
            return false
        }
        _ = Darwin.fchmod(descriptor, mode_t(S_IRUSR | S_IWUSR))
        controllerLockDescriptor = descriptor
        return true
    }

    @objc private func startRecordingFromDock() {
        guard canStart else { return }
        let flow = queuedFlow ?? automaticFlowName()
        queuedFlow = nil
        currentFlow = flow
        outputDirectory = nil
        activeAudio = []
        lastResult = nil
        lastResultPath = nil
        lastError = nil
        recoveryStarted = false
        stopRequested = false
        audioFailureReported = false
        resolvedAudioInput = nil
        let selectedAudioInput = audioInputSelection
        recordingAudioMode = selectedAudioInput == .none ? "none" : "microphone"
        state = "STARTING"
        NSApp.dockTile.badgeLabel = nil
        refreshDockTile()

        runBackground {
            do {
                let resolved = try AudioInputCatalog.resolve(selectedAudioInput)
                var prepareValues: [String: Any] = [
                    "flow": flow,
                    "audioMode": resolved == nil ? "none" : "microphone",
                    "audioSelection": resolved == nil
                        ? "none"
                        : selectedAudioInput.storageValue,
                ]
                if let resolved {
                    prepareValues["audioDeviceUID"] = resolved.uid
                    prepareValues["audioDeviceName"] = resolved.name
                }
                let prepared = try self.client.request("prepare", values: prepareValues)
                guard let directory = prepared["outputDirectory"] as? String else {
                    throw RecorderError.invalidResponse
                }
                let index = prepared["nextSegmentIndex"] as? Int ?? 0
                await MainActor.run {
                    self.outputDirectory = URL(fileURLWithPath: directory)
                    self.activeAudio = []
                    self.resolvedAudioInput = resolved
                    self.serviceState = "prepared"
                    self.refreshDockTile()
                }
                if resolved != nil {
                    let audioPath = URL(fileURLWithPath: directory)
                        .appendingPathComponent("segments")
                        .appendingPathComponent(String(format: "audio-%03d.wav", index))
                    guard let deviceID = resolved?.id else {
                        throw RecorderError.inputUnavailable
                    }
                    try await self.microphone.start(path: audioPath, deviceID: deviceID)
                }
                _ = try self.client.request("activate")
                if resolved != nil {
                    try self.microphone.beginRecording()
                }
                let started = ProcessInfo.processInfo.systemUptime
                await MainActor.run {
                    self.recordingStartedUptime = started
                    self.serviceState = "recording"
                    self.state = "RECORDING"
                    self.lastError = nil
                    self.installStopItem()
                    self.refreshDockTile()
                }
            } catch {
                if let report = self.microphone.stop() {
                    await MainActor.run { self.activeAudio.append(report) }
                }
                let status = try? self.client.request("status")
                var currentState = status?["state"] as? String
                let reports = await MainActor.run { self.activeAudio }
                let segments = (try? Self.encode(reports)) ?? []
                var recovered: [String: Any]?
                var canceledBeforeCapture = false
                if currentState == "prepared" {
                    if segments.isEmpty {
                        _ = try? self.client.request("cancel-prepare")
                        currentState = "ready"
                        canceledBeforeCapture = true
                    } else {
                        recovered = try? self.client.request("recover", values: ["audioSegments": segments])
                    }
                } else if currentState == "recording" || currentState == "paused" {
                    recovered = try? self.client.request("stop", values: ["audioSegments": segments])
                } else if currentState == "failed" {
                    recovered = try? self.client.request("recover", values: ["audioSegments": segments])
                }
                await MainActor.run {
                    if let recovered {
                        self.finishResult(recovered)
                    } else if canceledBeforeCapture {
                        self.outputDirectory = nil
                        self.lastResultPath = nil
                        self.lastResult = "Not saved — capture did not start"
                        self.serviceState = "ready"
                        self.state = "READY"
                        self.lastError = error.localizedDescription
                        self.refreshDockTile()
                    } else {
                        self.serviceState = currentState ?? "unknown"
                        if self.outputDirectory != nil {
                            self.lastResultPath = self.outputDirectory
                            self.lastResult = "Partial — capture did not start cleanly"
                        }
                        self.lastError = error.localizedDescription
                        self.state = self.outputDirectory == nil ? "READY" : "PARTIAL"
                        self.refreshDockTile()
                    }
                }
            }
        }
    }

    @objc private func pauseRecording() {
        guard !requestInFlight, state == "RECORDING" else { return }
        state = "PAUSING"
        if let report = microphone.stop() { activeAudio.append(report) }
        refreshDockTile()
        runBackground {
            do {
                let response = try self.client.request("pause")
                await MainActor.run {
                    self.serviceState = response["state"] as? String ?? "paused"
                    self.state = "PAUSED"
                    self.lastError = nil
                    self.refreshDockTile()
                }
            } catch {
                await MainActor.run {
                    self.lastError = error.localizedDescription
                    self.state = "ERROR"
                    self.refreshDockTile()
                }
            }
        }
    }

    @objc private func resumeRecording() {
        guard !requestInFlight, state == "PAUSED" else { return }
        let resumeAudioMode = recordingAudioMode
        let resumeAudioInput = resolvedAudioInput
        state = "RESUMING"
        refreshDockTile()
        runBackground {
            do {
                let status = try self.client.request("status")
                guard let directory = status["outputDirectory"] as? String else {
                    throw RecorderError.invalidResponse
                }
                let index = status["nextSegmentIndex"] as? Int ?? 0
                if resumeAudioMode == "microphone" {
                    guard let resumeAudioInput,
                          let deviceID = AudioInputCatalog.currentDeviceID(uid: resumeAudioInput.uid) else {
                        throw RecorderError.inputUnavailable
                    }
                    let audioPath = URL(fileURLWithPath: directory)
                        .appendingPathComponent("segments")
                        .appendingPathComponent(String(format: "audio-%03d.wav", index))
                    try await self.microphone.start(path: audioPath, deviceID: deviceID)
                }
                _ = try self.client.request("resume")
                if resumeAudioMode == "microphone" {
                    try self.microphone.beginRecording()
                }
                await MainActor.run {
                    self.recordingStartedUptime = ProcessInfo.processInfo.systemUptime
                    self.serviceState = "recording"
                    self.state = "RECORDING"
                    self.lastError = nil
                    self.installStopItem()
                    self.refreshDockTile()
                }
            } catch {
                if let report = self.microphone.stop() {
                    await MainActor.run { self.activeAudio.append(report) }
                }
                let status = try? self.client.request("status")
                if status?["state"] as? String == "failed" {
                    let reports = await MainActor.run { self.activeAudio }
                    let segments = (try? Self.encode(reports)) ?? []
                    if let result = try? self.client.request("recover", values: ["audioSegments": segments]) {
                        await MainActor.run { self.finishResult(result) }
                        return
                    }
                }
                await MainActor.run {
                    self.serviceState = status?["state"] as? String ?? self.serviceState
                    self.lastError = error.localizedDescription
                    self.state = self.serviceState == "paused" ? "PAUSED" : "ERROR"
                    self.refreshDockTile()
                }
            }
        }
    }

    @objc private func stopRecording() {
        guard !requestInFlight, !stopRequested, statusItem != nil, isSessionActive else { return }
        stopRequested = true
        state = "SAVING"
        if let report = microphone.stop() { activeAudio.append(report) }
        refreshDockTile()
        runBackground {
            do {
                let current = try self.client.request("status")
                let reports = await MainActor.run { self.activeAudio }
                let segments = try Self.encode(reports)
                let response: [String: Any]
                if current["state"] as? String == "failed" {
                    response = try self.client.request("recover", values: ["audioSegments": segments])
                } else if current["state"] as? String == "complete" {
                    response = current
                } else {
                    response = try self.client.request("stop", values: ["audioSegments": segments])
                }
                await MainActor.run { self.finishResult(response) }
            } catch {
                await MainActor.run {
                    self.serviceState = "unknown"
                    self.finishUnknownResult(error.localizedDescription)
                }
            }
        }
    }

    @objc private func closeSession() {
        guard !requestInFlight, !isSessionActive,
              serviceState == "ready" || serviceState == "complete" ||
              serviceState == "failed" || serviceState == "recovered" else { return }
        state = "CLOSING"
        refreshDockTile()
        runBackground {
            do {
                _ = try self.client.request("close")
                await MainActor.run {
                    self.serviceState = "closed"
                    self.state = "CLOSED"
                    self.refreshDockTile()
                    NSApp.terminate(nil)
                }
            } catch {
                await MainActor.run {
                    self.state = "READY"
                    self.lastError = error.localizedDescription
                    self.refreshDockTile()
                }
            }
        }
    }

    @objc private func openLastRecording() {
        guard let lastResultPath else { return }
        NSWorkspace.shared.open(lastResultPath)
    }

    private func runBackground(_ operation: @escaping () async -> Void) {
        guard !requestInFlight else { return }
        requestInFlight = true
        refreshDockTile()
        Task.detached {
            await operation()
            await MainActor.run {
                self.requestInFlight = false
                self.refreshDockTile()
            }
        }
    }

    private func tick() {
        guard client != nil, !statusPollInFlight else { return }
        statusPollInFlight = true
        let microphoneActive = microphone.isCapturing
        let microphoneLevel = Double(microphone.level)
        if recordingAudioMode == "microphone",
           state == "RECORDING",
           !microphoneActive,
           ProcessInfo.processInfo.systemUptime - recordingStartedUptime > 2,
           !audioFailureReported {
            audioFailureReported = true
            statusPollInFlight = false
            failAudioCapture()
            return
        }
        let recorderClient = client!
        let initialCheck = !initialStatusChecked
        Task.detached {
            let status = try? recorderClient.request(
                initialCheck ? "status" : "heartbeat",
                values: initialCheck ? [:] : [
                    "microphoneActive": microphoneActive,
                    "microphoneLevel": microphoneLevel
                ]
            )
            await MainActor.run {
                var initialRecovery: String?
                if let status {
                    self.lastServiceResponse = Date()
                    if initialCheck { self.initialStatusChecked = true }
                    if CommandLine.arguments.contains("--test-enable-audio-failure-injection"),
                       status["testSimulateAudioInputLoss"] as? Bool == true,
                       self.recordingAudioMode == "microphone",
                       self.state == "RECORDING",
                       !self.audioFailureReported {
                        self.audioFailureReported = true
                        self.statusPollInFlight = false
                        self.failAudioCapture()
                        return
                    }
                    let previousServiceState = self.serviceState
                    self.serviceState = status["state"] as? String ?? "unknown"
                    if let directory = status["outputDirectory"] as? String,
                       self.outputDirectory == nil,
                       ["recording", "paused", "prepared", "failed"].contains(self.serviceState) {
                        self.outputDirectory = URL(fileURLWithPath: directory)
                        self.lastResultPath = self.outputDirectory
                        self.currentFlow = status["flowName"] as? String
                    }
                    if initialCheck && ["recording", "paused"].contains(self.serviceState) {
                        self.state = "SAVING"
                        self.lastError = "The previous controller ended; preserving a partial recording."
                        initialRecovery = "controller-lost"
                    } else if initialCheck && self.serviceState == "prepared" {
                        initialRecovery = "cancel-prepare"
                    }
                    if let queued = status["queuedFlow"] as? String, !queued.isEmpty,
                       !self.isSessionActive {
                        self.queuedFlow = queued
                    }
                    if self.serviceState == "failed", self.outputDirectory != nil,
                       !self.requestInFlight, !self.recoveryStarted {
                        self.recoveryStarted = true
                        if let report = self.microphone.stop() { self.activeAudio.append(report) }
                        self.state = "SAVING"
                        self.refreshDockTile()
                        let reports = self.activeAudio
                        let segments = (try? Self.encode(reports)) ?? []
                        let client = self.client!
                        self.runBackground {
                            let result = try? client.request("recover", values: ["audioSegments": segments])
                            await MainActor.run {
                                if let result {
                                    self.finishResult(result)
                                } else {
                                    self.finishUnknownResult("Browser capture failed; partial files were preserved.")
                                }
                            }
                        }
                    } else if previousServiceState == "unknown" && self.serviceState == "recording" &&
                                !self.isSessionActive {
                        self.lastError = "A recording was active before the controller reconnected."
                    }
                } else if self.isSessionActive,
                          Date().timeIntervalSince(self.lastServiceResponse) > 3 {
                    if let report = self.microphone.stop() { self.activeAudio.append(report) }
                    self.state = "PARTIAL"
                    self.lastResult = "Partial — recorder service disconnected"
                    self.lastResultPath = self.outputDirectory
                    self.lastError = "Microphone is off. Browser service could not confirm the save."
                    self.removeStopItem()
                    self.refreshDockTile()
                }
                self.statusPollInFlight = false
                self.refreshDockTile()
                if let initialRecovery {
                    let client = self.client!
                    self.runBackground {
                        do {
                            if initialRecovery == "controller-lost" {
                                _ = try client.request("controller-lost")
                                let result = try client.request(
                                    "recover",
                                    values: ["audioSegments": [[String: Any]]()]
                                )
                                await MainActor.run {
                                    self.finishResult(result)
                                    self.lastResult = "Partial — controller ended during capture"
                                    self.state = "PARTIAL"
                                    self.lastError = "Browser output was preserved; microphone narration may be incomplete."
                                    self.refreshDockTile()
                                }
                            } else {
                                _ = try client.request("cancel-prepare")
                                await MainActor.run {
                                    self.serviceState = "ready"
                                    self.state = "READY"
                                    self.lastResult = "Not saved — capture had not started"
                                    self.lastResultPath = nil
                                    self.outputDirectory = nil
                                    self.refreshDockTile()
                                }
                            }
                        } catch {
                            await MainActor.run {
                                self.finishUnknownResult(
                                    "The interrupted recording could not be finalized: \(error.localizedDescription)"
                                )
                            }
                        }
                    }
                }
            }
        }
    }

    private func failAudioCapture() {
        guard !requestInFlight, state == "RECORDING" else { return }
        if let report = microphone.stop() { activeAudio.append(report) }
        state = "SAVING"
        lastError = "The selected audio input stopped. Saving available output as partial."
        refreshDockTile()
        let segments = (try? Self.encode(activeAudio)) ?? []
        runBackground {
            do {
                let current = try self.client.request("status")
                let response: [String: Any]
                if current["state"] as? String == "failed" {
                    response = try self.client.request(
                        "recover",
                        values: ["audioSegments": segments]
                    )
                } else {
                    response = try self.client.request(
                        "audio-failed",
                        values: ["audioSegments": segments]
                    )
                }
                await MainActor.run {
                    self.finishResult(response)
                    self.lastError = "The selected audio input stopped. Available output was saved as partial."
                    self.refreshDockTile()
                }
            } catch {
                await MainActor.run {
                    self.finishUnknownResult(
                        "The selected audio input stopped; browser output may be partial."
                    )
                }
            }
        }
    }

    private func installStopItem() {
        guard statusItem == nil else { return }
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        if let button = item.button {
            button.title = ""
            button.setAccessibilityIdentifier("record-flow-stop-button")
            button.target = self
            button.action = #selector(stopRecording)
        }
        statusItem = item
        refreshStopButton()
    }

    private func removeStopItem() {
        guard let statusItem else { return }
        NSStatusBar.system.removeStatusItem(statusItem)
        self.statusItem = nil
    }

    private func finishResult(_ response: [String: Any]) {
        serviceState = response["state"] as? String ?? serviceState
        let complete = serviceState == "complete"
        let audio = response["audioSource"] as? String
        if complete {
            lastResult = audio == "microphone" ? "Saved" : "Saved — video only"
            state = audio == "microphone" ? "SAVED" : "SAVED · VIDEO ONLY"
            NSApp.dockTile.badgeLabel = "✓"
        } else {
            lastResult = "Partial — inspect the saved files"
            state = "PARTIAL"
            NSApp.dockTile.badgeLabel = "!"
        }
        if let path = response["outputDirectory"] as? String {
            lastResultPath = URL(fileURLWithPath: path)
            outputDirectory = lastResultPath
        } else {
            lastResultPath = outputDirectory
        }
        currentFlow = currentFlow ?? (response["flowName"] as? String)
        lastError = response["error"] as? String
        activeAudio = []
        recoveryStarted = false
        removeStopItem()
        refreshDockTile()
    }

    private func finishUnknownResult(_ message: String) {
        state = "PARTIAL"
        lastResult = "Partial — save could not be confirmed"
        lastResultPath = outputDirectory
        lastError = message
        recoveryStarted = true
        removeStopItem()
        NSApp.dockTile.badgeLabel = "!"
        refreshDockTile()
    }

    private func refreshDockTile() {
        refreshStopButton()
        // The Dock menu is the only idle control surface; no idle status-bar item is created.
    }

    private func refreshStopButton() {
        guard let button = statusItem?.button else { return }
        let saving = state == "SAVING"
        button.title = ""
        button.imagePosition = .imageOnly
        button.image = saving
            ? symbolImage("hourglass", description: "Saving recording")
            : stopTemplateImage ?? symbolImage("stop.circle", description: "Stop and save recording")
        let appearance = NSApp.effectiveAppearance.bestMatch(from: [.darkAqua, .aqua])
        let stopTint: NSColor = appearance == .darkAqua ? .white : .black
        // Explicitly follow the app's current system appearance: white in dark,
        // black in light. The timer refreshes this when the mode changes.
        button.contentTintColor = saving ? .secondaryLabelColor : stopTint
        button.toolTip = saving
            ? "Saving Record Flow…"
            : "Stop and save this Record Flow recording"
        button.setAccessibilityLabel(saving ? "Saving recording" : "Stop and save recording")
        button.setAccessibilityHelp(
            saving
                ? "The recording is being finalized."
                : "Click once to stop capture and save the recording."
        )
        button.isEnabled = !requestInFlight && !stopRequested
    }

    private static func loadStopTemplateImage() -> NSImage? {
        let representations: [(name: String, pixels: Int)] = [
            ("RecordFlowStopTemplate", 18),
            ("RecordFlowStopTemplate@2x", 36),
        ]
        let image = NSImage(size: NSSize(width: 18, height: 18))
        var loadedRepresentation = false
        for item in representations {
            guard let url = Bundle.main.url(
                forResource: item.name,
                withExtension: "png"
            ),
                  let data = try? Data(contentsOf: url),
                  let representation = NSBitmapImageRep(data: data),
                  representation.pixelsWide == item.pixels,
                  representation.pixelsHigh == item.pixels else {
                continue
            }
            representation.size = NSSize(width: 18, height: 18)
            image.addRepresentation(representation)
            loadedRepresentation = true
        }
        guard loadedRepresentation else { return nil }
        image.isTemplate = true
        return image
    }

    private func symbolImage(
        _ name: String,
        description: String? = nil
    ) -> NSImage? {
        guard let image = NSImage(
            systemSymbolName: name,
            accessibilityDescription: description
        )?.withSymbolConfiguration(
            NSImage.SymbolConfiguration(pointSize: 16, weight: .regular)
        ) else {
            return nil
        }
        image.isTemplate = true
        return image
    }

    private func automaticFlowName() -> String {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = TimeZone.current
        formatter.dateFormat = "yyyy-MM-dd HH.mm.ss"
        return "Recording \(formatter.string(from: Date()))"
    }

    private static func encode(_ reports: [AudioSegmentReport]) throws -> [[String: Any]] {
        try reports.map {
            guard let value = try JSONSerialization.jsonObject(with: JSONEncoder().encode($0))
                    as? [String: Any] else {
                throw RecorderError.invalidResponse
            }
            return value
        }
    }
}

@main
private struct RecordFlowMain {
    @MainActor
    static func main() {
        _ = Darwin.umask(0o077)
        let app = NSApplication.shared
        let delegate = RecorderApp()
        app.delegate = delegate
        app.run()
    }
}
