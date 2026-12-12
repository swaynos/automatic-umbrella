import AVFoundation
import AppKit
import AudioToolbox
import Darwin
import Foundation

private enum RecorderError: Error, LocalizedError {
    case microphoneDenied
    case noInput
    case invalidSocket
    case invalidResponse

    var errorDescription: String? {
        switch self {
        case .microphoneDenied:
            return "Microphone access is off. Allow it in System Settings, then try again."
        case .noInput:
            return "No microphone input is available."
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

private final class AudioMeterView: NSView {
    var level: CGFloat = 0 {
        didSet { needsDisplay = true }
    }

    override func draw(_ dirtyRect: NSRect) {
        super.draw(dirtyRect)
        let track = bounds.insetBy(dx: 0, dy: 3)
        let radius = track.height / 2
        NSColor.quaternaryLabelColor.setFill()
        NSBezierPath(
            roundedRect: track,
            xRadius: radius,
            yRadius: radius
        ).fill()

        let normalized = min(1, max(0, level))
        guard normalized > 0 else { return }
        let fillWidth = min(track.width, max(4, track.width * normalized))
        let fill = NSRect(
            x: track.minX,
            y: track.minY,
            width: fillWidth,
            height: track.height
        )
        NSColor.systemGreen.setFill()
        NSBezierPath(
            roundedRect: fill,
            xRadius: min(radius, fillWidth / 2),
            yRadius: radius
        ).fill()
    }
}

private final class MicrophoneRecorder {
    private let condition = NSCondition()
    private var engine: AVAudioEngine?
    private var outputFile: AVAudioFile?
    private var firstSampleNs: Int64?
    private var totalFrames: Int64 = 0
    private var sampleRate: Double = 0
    private var channelCount: UInt32 = 0
    private var currentPath: URL?
    private var recordingEnabled = false
    private var lastLevel: Float = 0
    private var callbackError = false
    private var lastBufferUptime: TimeInterval?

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
        return format.sampleRate > 0 && format.channelCount > 0 && !callbackError
    }

    var hasWriteError: Bool {
        condition.lock()
        defer { condition.unlock() }
        return callbackError
    }

    func authorize() throws {
        let authorization = AVCaptureDevice.authorizationStatus(for: .audio)
        if authorization == .notDetermined {
            let semaphore = DispatchSemaphore(value: 0)
            var granted = false
            AVCaptureDevice.requestAccess(for: .audio) { result in
                granted = result
                semaphore.signal()
            }
            guard semaphore.wait(timeout: .now() + 120) == .success, granted else {
                throw RecorderError.microphoneDenied
            }
        } else if authorization != .authorized {
            throw RecorderError.microphoneDenied
        }
    }

    func start(path: URL) throws {
        try authorize()
        let audioEngine = AVAudioEngine()
        let input = audioEngine.inputNode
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
    private let microphone = MicrophoneRecorder()
    private var client: LocalRecorderClient!
    private var outputDirectory: URL?
    private var activeAudio: [AudioSegmentReport] = []
    private var state = "READY"
    private var lastError: String?
    private var activeElapsed: TimeInterval = 0
    private var statusItem: NSStatusItem!
    private var panel: NSPanel!
    private var stateLabel: NSTextField!
    private var flowField: NSTextField!
    private var outputLabel: NSTextField!
    private var levelIndicator: AudioMeterView!
    private var levelReadout: NSTextField!
    private var startButton: NSButton!
    private var pauseButton: NSButton!
    private var resumeButton: NSButton!
    private var stopButton: NSButton!
    private var closeButton: NSButton!
    private var timer: Timer?
    private var requestInFlight = false
    private var statusPollInFlight = false
    private var lastServiceResponse = Date()
    private var recordingStartedUptime = ProcessInfo.processInfo.systemUptime

    func applicationDidFinishLaunching(_ notification: Notification) {
        let arguments = CommandLine.arguments
        guard let index = arguments.firstIndex(of: "--socket"), arguments.indices.contains(index + 1) else {
            NSApp.terminate(nil)
            return
        }
        client = LocalRecorderClient(socketPath: arguments[index + 1])
        NSApp.setActivationPolicy(.accessory)
        buildStatusItem()
        buildPanel()
        updateView()
        panel.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        timer = Timer.scheduledTimer(withTimeInterval: 0.2, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.tick() }
        }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        false
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if state == "CLOSED" {
            return .terminateNow
        }
        if requestInFlight {
            return .terminateCancel
        }
        closeSession()
        return .terminateLater
    }

    private func buildStatusItem() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        statusItem.button?.title = "○ REC"
        statusItem.button?.target = self
        statusItem.button?.action = #selector(togglePanel)
    }

    private func buildPanel() {
        panel = NSPanel(
            contentRect: NSRect(x: 0, y: 0, width: 410, height: 330),
            styleMask: [.titled, .closable],
            backing: .buffered,
            defer: false
        )
        panel.title = "Record Flow"
        panel.level = .floating
        panel.isFloatingPanel = true
        panel.hidesOnDeactivate = false
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary]

        stateLabel = NSTextField(labelWithString: "READY — MIC OFF")
        stateLabel.font = .boldSystemFont(ofSize: 16)
        flowField = NSTextField(string: "")
        flowField.placeholderString = "Name this flow"
        outputLabel = NSTextField(wrappingLabelWithString: "Capture scope: authenticated Chrome page viewport only.")
        outputLabel.lineBreakMode = .byWordWrapping
        outputLabel.maximumNumberOfLines = 3
        levelIndicator = AudioMeterView()
        levelIndicator.wantsLayer = true
        levelReadout = NSTextField(labelWithString: "MIC OFF")

        startButton = button("Start", #selector(startRecording))
        pauseButton = button("Pause", #selector(pauseRecording))
        resumeButton = button("Resume", #selector(resumeRecording))
        stopButton = button("Stop", #selector(stopRecording))
        closeButton = button("Close session", #selector(closeSession))

        let controls = NSStackView(views: [startButton, pauseButton, resumeButton, stopButton])
        controls.orientation = .horizontal
        controls.distribution = .fillEqually
        controls.spacing = 8
        let meterTitle = NSStackView(views: [
            NSTextField(labelWithString: "Microphone input level"),
            levelReadout
        ])
        meterTitle.orientation = .horizontal
        meterTitle.distribution = .equalSpacing
        meterTitle.widthAnchor.constraint(equalToConstant: 374).isActive = true
        let stack = NSStackView(views: [
            stateLabel,
            NSTextField(labelWithString: "Flow name"),
            flowField,
            meterTitle,
            levelIndicator,
            outputLabel,
            controls,
            closeButton
        ])
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 10
        stack.edgeInsets = NSEdgeInsets(top: 18, left: 18, bottom: 18, right: 18)
        for view in [
            flowField as NSView,
            outputLabel as NSView,
            levelIndicator as NSView,
            controls as NSView
        ] {
            view.widthAnchor.constraint(equalToConstant: 374).isActive = true
        }
        levelIndicator.heightAnchor.constraint(equalToConstant: 18).isActive = true
        panel.contentView = stack
        if let visible = NSScreen.main?.visibleFrame {
            panel.setFrameTopLeftPoint(
                NSPoint(x: visible.maxX - panel.frame.width - 20, y: visible.maxY - 48)
            )
        } else {
            panel.center()
        }
    }

    private func button(_ title: String, _ action: Selector) -> NSButton {
        let result = NSButton(title: title, target: self, action: action)
        result.bezelStyle = .rounded
        return result
    }

    @objc private func togglePanel() {
        if panel.isVisible {
            panel.orderOut(nil)
        } else {
            panel.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
        }
    }

    @objc private func startRecording() {
        let flow = flowField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !flow.isEmpty else {
            setFailure("Enter a name for this recording.")
            return
        }
        state = "STARTING"
        activeElapsed = 0
        lastError = nil
        updateView()
        runBackground {
            do {
                let prepared = try self.client.request("prepare", values: ["flow": flow])
                guard let directory = prepared["outputDirectory"] as? String else {
                    throw RecorderError.invalidResponse
                }
                let index = prepared["nextSegmentIndex"] as? Int ?? 0
                await MainActor.run {
                    self.outputDirectory = URL(fileURLWithPath: directory)
                    self.activeAudio = []
                }
                let audioPath = URL(fileURLWithPath: directory)
                    .appendingPathComponent("segments")
                    .appendingPathComponent(String(format: "audio-%03d.wav", index))
                try self.microphone.start(path: audioPath)
                await MainActor.run {
                    self.state = "STARTING · SYNCING · MIC ON"
                    self.updateView()
                }
                _ = try self.client.request("activate")
                try self.microphone.beginRecording()
                let started = ProcessInfo.processInfo.systemUptime
                await MainActor.run {
                    self.recordingStartedUptime = started
                    self.state = "RECORDING"
                    self.lastError = nil
                    self.updateView()
                }
            } catch {
                if let report = self.microphone.stop() {
                    await MainActor.run { self.activeAudio.append(report) }
                }
                let status = try? self.client.request("status")
                let serviceState = status?["state"] as? String
                if serviceState == "prepared" {
                    let reports = await MainActor.run { self.activeAudio }
                    if reports.isEmpty {
                        _ = try? self.client.request("cancel-prepare")
                        await MainActor.run { self.outputDirectory = nil }
                    } else {
                        let segments = (try? reports.map {
                            try JSONSerialization.jsonObject(with: JSONEncoder().encode($0))
                        }) ?? []
                        _ = try? self.client.request("recover", values: ["audioSegments": segments])
                    }
                } else if serviceState == "recording" {
                    _ = try? self.client.request("pause")
                } else if serviceState == "failed" {
                    let reports = await MainActor.run { self.activeAudio }
                    let segments = (try? reports.map {
                        try JSONSerialization.jsonObject(with: JSONEncoder().encode($0))
                    }) ?? []
                    _ = try? self.client.request("recover", values: ["audioSegments": segments])
                }
                await MainActor.run {
                    if self.outputDirectory != nil {
                        self.outputLabel.stringValue =
                            "Partial files preserved locally: \(self.outputDirectory!.path)"
                    }
                    self.setFailure(error.localizedDescription)
                }
            }
        }
    }

    @objc private func pauseRecording() {
        activeElapsed += max(0, ProcessInfo.processInfo.systemUptime - recordingStartedUptime)
        state = "PAUSING · MIC OFF"
        _ = microphone.stop().map { activeAudio.append($0) }
        updateView()
        runBackground {
            do {
                _ = try self.client.request("pause")
                await MainActor.run {
                    self.state = "PAUSED · MIC OFF"
                    self.lastError = nil
                    self.updateView()
                }
            } catch {
                await MainActor.run { self.setFailure(error.localizedDescription) }
            }
        }
    }

    @objc private func resumeRecording() {
        state = "RESUMING"
        updateView()
        runBackground {
            do {
                let status = try self.client.request("status")
                guard let directory = status["outputDirectory"] as? String else {
                    throw RecorderError.invalidResponse
                }
                let index = status["nextSegmentIndex"] as? Int ?? 0
                let audioPath = URL(fileURLWithPath: directory)
                    .appendingPathComponent("segments")
                    .appendingPathComponent(String(format: "audio-%03d.wav", index))
                try self.microphone.start(path: audioPath)
                await MainActor.run {
                    self.state = "RESUMING · SYNCING · MIC ON"
                    self.updateView()
                }
                _ = try self.client.request("resume")
                try self.microphone.beginRecording()
                await MainActor.run {
                    self.recordingStartedUptime = ProcessInfo.processInfo.systemUptime
                    self.state = "RECORDING"
                    self.lastError = nil
                    self.updateView()
                }
            } catch {
                if let report = self.microphone.stop() {
                    await MainActor.run { self.activeAudio.append(report) }
                }
                let status = try? self.client.request("status")
                if status?["state"] as? String == "failed" {
                    let reports = await MainActor.run { self.activeAudio }
                    let segments = (try? reports.map {
                        try JSONSerialization.jsonObject(with: JSONEncoder().encode($0))
                    }) ?? []
                    _ = try? self.client.request("recover", values: ["audioSegments": segments])
                } else if status?["state"] as? String == "recording" {
                    _ = try? self.client.request("pause")
                }
                await MainActor.run { self.setFailure(error.localizedDescription) }
            }
        }
    }

    @objc private func stopRecording() {
        state = "SAVING · MIC OFF"
        if let stopped = microphone.stop() {
            activeAudio.append(stopped)
        }
        updateView()
        runBackground {
            do {
                let segments = try self.activeAudio.map { try JSONSerialization.jsonObject(with: JSONEncoder().encode($0)) }
                let current = try self.client.request("status")
                let response: [String: Any]
                if current["state"] as? String == "failed" {
                    response = try self.client.request("recover", values: ["audioSegments": segments])
                } else {
                    response = try self.client.request("stop", values: ["audioSegments": segments])
                }
                await MainActor.run {
                    if response["state"] as? String == "complete",
                       response["audioSource"] as? String == "microphone" {
                        self.state = "SAVED"
                    } else if response["state"] as? String == "complete" {
                        self.state = "SAVED · VIDEO ONLY"
                    } else {
                        self.state = "SAVED · PARTIAL"
                    }
                    self.lastError = nil
                    if let directory = response["outputDirectory"] as? String {
                        self.outputLabel.stringValue = "Saved locally: \(directory)"
                    }
                    self.activeAudio = []
                    self.updateView()
                }
            } catch {
                await MainActor.run { self.setFailure(error.localizedDescription) }
            }
        }
    }

    @objc private func closeSession() {
        state = "CLOSING · MIC OFF"
        if let stopped = microphone.stop() {
            activeAudio.append(stopped)
        }
        updateView()
        runBackground {
            let serviceState = (try? self.client.request("status"))?["state"] as? String
            if serviceState == "recording" || serviceState == "paused" {
                let segments = try? self.activeAudio.map {
                    try JSONSerialization.jsonObject(with: JSONEncoder().encode($0))
                }
                _ = try? self.client.request("stop", values: ["audioSegments": segments ?? []])
            } else if serviceState == "failed" {
                let segments = try? self.activeAudio.map {
                    try JSONSerialization.jsonObject(with: JSONEncoder().encode($0))
                }
                _ = try? self.client.request("recover", values: ["audioSegments": segments ?? []])
            }
            _ = try? self.client.request("close")
            await MainActor.run {
                self.state = "CLOSED"
                self.updateView()
                NSApp.terminate(nil)
            }
        }
    }

    private func runBackground(_ operation: @escaping () async -> Void) {
        guard !requestInFlight else { return }
        requestInFlight = true
        updateView()
        Task.detached {
            await operation()
            await MainActor.run {
                self.requestInFlight = false
                self.updateView()
            }
        }
    }

    private func tick() {
        let actualMic = microphone.isCapturing
        let level = actualMic ? Double(microphone.level) : 0
        levelIndicator.level = CGFloat(level)
        levelReadout.stringValue = actualMic ? "\(Int(level * 100))%" : "MIC OFF"
        if state == "RECORDING" && microphone.hasWriteError {
            failMicrophone("The microphone audio file could not be written. Stop and inspect the saved segments.")
        } else if state == "RECORDING" && !microphone.isCapturing {
            failMicrophone("Microphone capture stopped. Browser capture is pausing.")
        }
        if !statusPollInFlight {
            statusPollInFlight = true
            let recorderClient = client!
            let microphoneActive = microphone.isCapturing
            let microphoneLevel = Double(microphone.level)
            Task.detached {
                let status = try? recorderClient.request(
                    "heartbeat",
                    values: [
                        "microphoneActive": microphoneActive,
                        "microphoneLevel": microphoneLevel
                    ]
                )
                await MainActor.run {
                    if let status {
                        self.lastServiceResponse = Date()
                        if status["state"] as? String == "failed" && !self.state.hasPrefix("ERROR") {
                            if let report = self.microphone.stop() {
                                self.activeAudio.append(report)
                            }
                            self.setFailure("Browser capture stopped. The microphone is now off.")
                            let values = (try? self.activeAudio.map {
                                try JSONSerialization.jsonObject(with: JSONEncoder().encode($0))
                            }) ?? []
                            Task.detached {
                                _ = try? recorderClient.request("recover", values: ["audioSegments": values])
                            }
                        }
                    } else if ["RECORDING", "PAUSED · MIC OFF", "PAUSING · MIC OFF"].contains(self.state),
                              Date().timeIntervalSince(self.lastServiceResponse) > 3 {
                        if let report = self.microphone.stop() {
                            self.activeAudio.append(report)
                        }
                        self.setFailure("Recorder service was lost. The microphone is now off.")
                        if let outputDirectory = self.outputDirectory {
                            self.outputLabel.stringValue =
                                "Partial files preserved locally: \(outputDirectory.path)"
                        }
                    }
                    if let queued = status?["queuedFlow"] as? String, !queued.isEmpty,
                       self.state == "READY" || self.state == "SAVED" {
                        self.flowField.stringValue = queued
                    }
                    self.statusPollInFlight = false
                    self.updateView()
                }
            }
        }
    }

    private func setFailure(_ message: String) {
        state = "ERROR · MIC OFF"
        lastError = message
        updateView()
    }

    private func failMicrophone(_ message: String) {
        if let report = microphone.stop() {
            activeAudio.append(report)
        }
        setFailure(message)
        let recorderClient = client!
        Task.detached {
            _ = try? recorderClient.request("pause")
        }
    }

    private func updateView() {
        let actualMic = microphone.isCapturing
        stateLabel.stringValue = lastError ?? state
        stateLabel.textColor = actualMic ? .systemRed : (lastError == nil ? .labelColor : .systemOrange)
        if actualMic && state == "RECORDING" {
            let elapsed = max(0, Int(activeElapsed +
                ProcessInfo.processInfo.systemUptime - recordingStartedUptime))
            statusItem.button?.title =
                String(format: "🔴 REC %02d:%02d", elapsed / 60, elapsed % 60)
        } else if actualMic &&
                    (state.hasPrefix("STARTING") || state.hasPrefix("RESUMING")) {
            statusItem.button?.title = "🔴 SYNCING"
        } else if state.hasPrefix("PAUSED") {
            let elapsed = max(0, Int(activeElapsed))
            statusItem.button?.title =
                String(format: "Ⅱ %02d:%02d OFF", elapsed / 60, elapsed % 60)
        } else {
            statusItem.button?.title = actualMic ? "🔴 MIC ON" : "○ MIC OFF"
        }
        statusItem.button?.contentTintColor =
            actualMic ? NSColor.systemRed : NSColor.secondaryLabelColor
        let canStart = !requestInFlight && (state == "READY" || state == "SAVED" || state.hasPrefix("ERROR"))
        startButton.isEnabled = canStart
        flowField.isEnabled = canStart
        pauseButton.isEnabled = !requestInFlight && state == "RECORDING"
        resumeButton.isEnabled = !requestInFlight && state.hasPrefix("PAUSED")
        stopButton.isEnabled = !requestInFlight &&
            (state == "RECORDING" || state.hasPrefix("PAUSED") ||
             (state.hasPrefix("ERROR") && outputDirectory != nil))
        closeButton.isEnabled = !requestInFlight &&
            (state == "READY" || state == "SAVED" || state.hasPrefix("ERROR") ||
             state == "RECORDING" || state.hasPrefix("PAUSED"))
        if !actualMic {
            levelIndicator.level = 0
            levelReadout.stringValue = "MIC OFF"
        }
        if lastError == nil {
            if state == "READY" {
                outputLabel.stringValue = "Capture scope: authenticated Chrome page viewport only. Audio stays local."
            } else if let outputDirectory, state == "SAVED" {
                outputLabel.stringValue = "Saved locally: \(outputDirectory.path)"
            } else if state.hasPrefix("PAUSED") {
                outputLabel.stringValue = "Microphone and browser capture are paused. Resume when ready."
            } else if state == "RECORDING" {
                outputLabel.stringValue = "Recording browser viewport and microphone narration locally."
            } else if state.contains("SYNCING") {
                outputLabel.stringValue =
                    "Microphone is live for sync; wait for RECORDING before demonstrating."
            }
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
