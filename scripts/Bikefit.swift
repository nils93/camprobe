import AppKit
import CoreImage
import Foundation
import AVFoundation
import IOKit

struct RecordingMode {
    let height: Int
    let fps: Int
    var width: Int { height == 720 ? 1280 : 1920 }
    static let available = [720, 1080].flatMap { height in
        [30, 60].map { RecordingMode(height: height, fps: $0) }
    }
    var title: String { "\(height)p · \(fps) fps" }
}

func cameraError(_ text: String) -> NSError {
    NSError(domain: "Bikefit", code: 1, userInfo: [NSLocalizedDescriptionKey: text])
}

func connectionError(_ text: String) -> NSError {
    NSError(domain: "Bikefit.Connection", code: 1, userInfo: [NSLocalizedDescriptionKey: text])
}

func sessionError(_ cause: NSError?) -> NSError {
    guard let cause = cause else { return connectionError("Fehler in der Kamerasitzung.") }
    let underlying = (cause.userInfo[NSUnderlyingErrorKey] as? NSError) ?? cause
    if underlying.domain == NSOSStatusErrorDomain && underlying.code == Int(kIOReturnNotResponding) {
        return connectionError("Das Gerät antwortet nicht (IOKit).")
    }
    return connectionError("\(cause.localizedDescription) (\(underlying.domain) \(underlying.code))")
}

func cameraIDs() -> [String] {
    AVCaptureDevice.DiscoverySession(deviceTypes: [.external], mediaType: .video, position: .unspecified)
        .devices.filter { $0.isConnected && $0.localizedName.localizedCaseInsensitiveContains("UGREEN") }
        .map(\.uniqueID).sorted()
}

// Session, frame delivery and writer state are serialized per physical camera.
final class CameraCapture: NSObject, AVCaptureVideoDataOutputSampleBufferDelegate {
    private let queue = DispatchQueue(label: "bikefit.camera")
    let session = AVCaptureSession()
    private let renderQueue = DispatchQueue(label: "bikefit.preview")
    private let renderSlot = DispatchSemaphore(value: 1)
    private let context = CIContext()
    private var nextPreview = DispatchTime.now()
    private var portraitPreview = false
    private let output = AVCaptureVideoDataOutput()
    private var ready = false
    private var observers: [NSObjectProtocol] = []
    private var writer: AVAssetWriter?
    private var track: AVAssetWriterInput?
    private var startTime: CMTime?
    private var fps: Int32 = 30
    private var lastSlot: Int64 = -1
    private var closing = false
    private var watchdog: DispatchSourceTimer?
    private var lastFrame = DispatchTime.now()
    private let onFrame: (CameraCapture, CGImage, Bool) -> Void
    private let onEnd: (Error?) -> Void
    private var recordingEnded: ((Error?) -> Void)?

    init(onFrame: @escaping (CameraCapture, CGImage, Bool) -> Void, onEnd: @escaping (Error?) -> Void) {
        self.onFrame = onFrame
        self.onEnd = onEnd
    }

    func start(id: String, mode: RecordingMode) {
        queue.async {
            do {
                guard let device = AVCaptureDevice(uniqueID: id), device.isConnected else {
                    throw connectionError("Kamera getrennt. Bitte die Vorschau neu laden.")
                }
                self.fps = Int32(mode.fps)
                let input = try AVCaptureDeviceInput(device: device)
                let output = self.output
                guard self.session.canAddInput(input) else { throw cameraError("Kameraeingang nicht verfügbar.") }
                self.session.addInput(input)
                guard self.session.canAddOutput(output) else { throw cameraError("Videoausgabe nicht verfügbar.") }
                self.session.addOutput(output)
                let preset: AVCaptureSession.Preset = mode.height == 720 ? .hd1280x720 : .hd1920x1080
                if self.session.canSetSessionPreset(preset) { self.session.sessionPreset = preset }
                let formats = device.formats.filter {
                    let dims = CMVideoFormatDescriptionGetDimensions($0.formatDescription)
                    return dims.width == mode.width && dims.height == mode.height &&
                        $0.videoSupportedFrameRateRanges.contains {
                            $0.minFrameRate <= Double(mode.fps) + 0.1 && $0.maxFrameRate >= Double(mode.fps) - 0.1
                        }
                }
                // Prefer formats supporting the fastest frame intervals at this size.
                guard let format = formats.max(by: {
                    ($0.videoSupportedFrameRateRanges.map(\.maxFrameRate).max() ?? 0) <
                    ($1.videoSupportedFrameRateRanges.map(\.maxFrameRate).max() ?? 0)
                }) else { throw cameraError("Kamera unterstützt \(mode.title) nicht.") }
                try device.lockForConfiguration()
                device.activeFormat = format
                let range = format.videoSupportedFrameRateRanges.first {
                    $0.minFrameRate <= Double(mode.fps) + 0.1 && $0.maxFrameRate >= Double(mode.fps) - 0.1
                }!
                let interval = max(range.minFrameDuration, min(range.maxFrameDuration, CMTime(value: 1, timescale: Int32(mode.fps))))
                device.activeVideoMinFrameDuration = interval
                device.activeVideoMaxFrameDuration = interval
                device.unlockForConfiguration()
                output.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA,
                                        kCVPixelBufferWidthKey as String: mode.width,
                                        kCVPixelBufferHeightKey as String: mode.height]
                output.alwaysDiscardsLateVideoFrames = true
                output.setSampleBufferDelegate(self, queue: self.queue)
                let center = NotificationCenter.default
                self.observers.append(center.addObserver(forName: AVCaptureDevice.wasDisconnectedNotification, object: device, queue: nil) { [weak self] _ in
                    self?.stop(error: connectionError("macOS meldet die Kamera als getrennt."))
                })
                self.observers.append(center.addObserver(forName: AVCaptureSession.runtimeErrorNotification, object: self.session, queue: nil) { [weak self] note in
                    let cause = note.userInfo?[AVCaptureSessionErrorKey] as? NSError
                    self?.stop(error: sessionError(cause))
                })
                self.lastFrame = .now()
                let timer = DispatchSource.makeTimerSource(queue: self.queue)
                timer.schedule(deadline: .now() + 10, repeating: 2)
                timer.setEventHandler { [weak self] in
                    guard let self = self, DispatchTime.now() >= self.lastFrame + 10 else { return }
                    self.finish(error: connectionError("Seit zehn Sekunden kein Kamerabild."))
                }
                self.watchdog = timer
                timer.resume()
                self.session.startRunning()
            } catch { self.finish(error: error) }
        }
    }

    func record(mode: RecordingMode, file: URL, rotate: Bool, ended: @escaping (Error?) -> Void) {
        queue.async {
            self.recordingEnded = ended
            do {
                guard self.ready, !self.closing, let connection = self.output.connection(with: .video) else {
                    throw cameraError("Kamera ist nicht bereit.")
                }
                let angle: CGFloat = rotate ? 270 : 0
                guard connection.isVideoRotationAngleSupported(angle) else { throw cameraError("Kameradrehung nicht verfügbar.") }
                connection.videoRotationAngle = angle
                let writer = try AVAssetWriter(outputURL: file, fileType: .mp4)
                let track = AVAssetWriterInput(mediaType: .video, outputSettings: [
                    AVVideoCodecKey: AVVideoCodecType.h264,
                    AVVideoWidthKey: rotate ? mode.height : mode.width,
                    AVVideoHeightKey: rotate ? mode.width : mode.height,
                    AVVideoCompressionPropertiesKey: [AVVideoAverageBitRateKey: (mode.height == 720 ? 3_000_000 : 6_000_000) * mode.fps / 30]
                ])
                track.expectsMediaDataInRealTime = true
                writer.add(track)
                guard writer.startWriting() else { throw writer.error ?? cameraError("Datei kann nicht geschrieben werden.") }
                self.writer = writer
                self.track = track
            } catch { self.finishRecording(error) }
        }
    }

    func captureOutput(_ output: AVCaptureOutput, didOutput sample: CMSampleBuffer, from connection: AVCaptureConnection) {
        guard !closing else { return }
        lastFrame = .now()
        guard let buffer = CMSampleBufferGetImageBuffer(sample) else { return }
        ready = true
        if lastFrame >= nextPreview, renderSlot.wait(timeout: .now()) == .success {
            nextPreview = lastFrame + .milliseconds(50)
            let portrait = portraitPreview
            renderQueue.async {
                var image = CIImage(cvPixelBuffer: buffer)
                let rotated = image.extent.height > image.extent.width
                if portrait != rotated { image = image.oriented(portrait ? .left : .right) }
                let frame = self.context.createCGImage(image, from: image.extent)
                DispatchQueue.main.async {
                    defer { self.renderSlot.signal() }
                    if let frame = frame { self.onFrame(self, frame, portrait) }
                }
            }
        }
        guard let writer = writer,
              let settings = track?.outputSettings,
              CVPixelBufferGetWidth(buffer) == settings[AVVideoWidthKey] as? Int,
              CVPixelBufferGetHeight(buffer) == settings[AVVideoHeightKey] as? Int else { return }
        let pts = CMSampleBufferGetPresentationTimeStamp(sample)
        if startTime == nil {
            writer.startSession(atSourceTime: pts)
            startTime = pts
        }
        guard let startTime = startTime, let track = track, track.isReadyForMoreMediaData else { return }
        let slot = CMTimeConvertScale(pts - startTime, timescale: fps, method: .roundHalfAwayFromZero).value
        guard slot > lastSlot else { return }
        lastSlot = slot
        if !track.append(sample) {
            finishRecording(writer.error ?? cameraError("Videobild konnte nicht gespeichert werden."))
        }
    }

    func setPortraitPreview(_ portrait: Bool) { queue.async { self.portraitPreview = portrait } }

    func stopRecording() { queue.async { self.finishRecording(nil) } }

    private func finishRecording(_ error: Error?) {
        guard let callback = recordingEnded else { return }
        recordingEnded = nil
        let writer = self.writer
        self.writer = nil
        let wroteFrames = lastSlot >= 0
        startTime = nil
        lastSlot = -1
        let input = track
        track = nil
        func notify(_ failure: Error?) { DispatchQueue.main.async { callback(failure) } }
        if let writer = writer, writer.status == .writing, wroteFrames {
            input?.markAsFinished()
            writer.finishWriting { notify(error ?? writer.error) }
        } else {
            if writer?.status == .writing { writer?.cancelWriting() }
            notify(error ?? writer?.error ?? cameraError("Aufnahme enthält keine Bilder."))
        }
    }

    func stop(error: Error? = nil) { queue.async { self.finish(error: error) } }

    private func finish(error: Error?) {
        guard !closing else { return }
        closing = true
        watchdog?.cancel()
        for observer in observers { NotificationCenter.default.removeObserver(observer) }
        observers.removeAll()
        finishRecording(error)
        if session.isRunning { session.stopRunning() }
        DispatchQueue.main.async { self.onEnd(error) }
    }

}

class Recorder: NSObject, NSWindowDelegate {
    let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 700, height: 450),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
    let status = NSTextField(wrappingLabelWithString: "")
    let modePicker = NSPopUpButton(frame: .zero, pullsDown: false)
    let refresh = NSButton(), swap = NSButton(), record = NSButton()
    let rescan = NSButton()
    let chooseFolder = NSButton()
    let outputPath = NSTextField(labelWithString: "")
    let preferences = UserDefaults(suiteName: "camprobe.bikefit")!
    var outputDirectory: URL {
        if let path = preferences.string(forKey: "outputDirectory") {
            return URL(fileURLWithPath: path, isDirectory: true)
        }
        let script = URL(fileURLWithPath: #filePath)
        return script.deletingLastPathComponent().deletingLastPathComponent().appendingPathComponent("output")
    }
    var ids: [String] = []
    var labels: [NSTextField] = [], pictures: [NSView] = []
    var tasks: [String: CameraCapture] = [:]
    var live: [String: CameraCapture] = [:]
    var readyIDs: Set<String> = []
    var searchID = UUID()
    var reconnectUntil: [String: DispatchTime] = [:]
    var restartPreview = false
    var cameraFailure: String?
    var previewing = false, stopping = false, failed = false
    var folder: URL?
    let roles = ["Front", "Seite"]

    func setup() {
        window.title = "Bikefit-Aufnahme"
        window.delegate = self
        window.collectionBehavior.insert(.fullScreenPrimary)
        window.contentMinSize = NSSize(width: 700, height: 450)
        let stack = NSStackView()
        stack.orientation = .vertical
        stack.spacing = 14
        let row = NSStackView()
        row.distribution = .fill
        row.alignment = .height
        row.spacing = 16
        for _ in roles {
            let label = NSTextField(labelWithString: "")
            label.font = .boldSystemFont(ofSize: 17)
            let picture = NSView()
            picture.wantsLayer = true
            picture.layer?.contentsGravity = .resizeAspect
            let column = NSStackView(views: [label, picture])
            column.orientation = .vertical
            column.distribution = .fill
            picture.widthAnchor.constraint(equalTo: column.widthAnchor).isActive = true
            row.addArrangedSubview(column)
            labels.append(label)
            pictures.append(picture)
        }
        // Allocate horizontal space in proportion to the portrait and landscape feeds.
        pictures[0].widthAnchor.constraint(equalTo: pictures[1].widthAnchor, multiplier: (9.0 / 16) / (16.0 / 9)).isActive = true
        for label in labels { label.lineBreakMode = .byTruncatingMiddle; label.setContentCompressionResistancePriority(.defaultLow, for: .horizontal) }
        let buttons = NSStackView()
        for (button, title, action) in [(refresh, "Livebild starten", #selector(preview)),
                                        (rescan, "Kameras neu erkennen", #selector(redetect)),
                                        (swap, "Ansichten tauschen", #selector(exchange)),
                                        (record, "Aufnahme starten", #selector(toggle))] {
            button.title = title
            button.bezelStyle = .rounded
            button.target = self
            button.action = action
            buttons.addArrangedSubview(button)
        }
        stack.addArrangedSubview(row)
        modePicker.target = self
        modePicker.action = #selector(changeMode)
        modePicker.addItems(withTitles: RecordingMode.available.map(\.title))
        let formatRow = NSStackView(views: [NSTextField(labelWithString: "Aufnahmeformat"), modePicker])
        stack.addArrangedSubview(formatRow)
        chooseFolder.title = "Ordner wählen …"
        chooseFolder.bezelStyle = .rounded
        chooseFolder.target = self
        chooseFolder.action = #selector(selectOutputDirectory)
        outputPath.lineBreakMode = .byTruncatingMiddle
        outputPath.widthAnchor.constraint(lessThanOrEqualToConstant: 400).isActive = true
        stack.addArrangedSubview(NSStackView(views: [NSTextField(labelWithString: "Ausgabeordner"), outputPath, chooseFolder]))
        stack.addArrangedSubview(buttons)
        stack.addArrangedSubview(status)
        status.preferredMaxLayoutWidth = 640
        let content = window.contentView!
        content.addSubview(stack)
        stack.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 16),
            stack.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -16),
            stack.topAnchor.constraint(equalTo: content.topAnchor, constant: 12),
            stack.bottomAnchor.constraint(equalTo: content.bottomAnchor, constant: -12),
            row.widthAnchor.constraint(equalTo: stack.widthAnchor)
        ])
        status.stringValue = "Starte das Livebild, um Front und Seite zuzuordnen."
        update()
        window.center()
        window.makeKeyAndOrderFront(nil)
    }

    func update() {
        for i in roles.indices {
            labels[i].stringValue = roles[i] + (ids.count == 2 && live[ids[i]] != nil ? " · Kamera " + ids[i] : "")
        }
        let path = outputDirectory.path
        outputPath.stringValue = (path as NSString).abbreviatingWithTildeInPath
        outputPath.toolTip = path
        chooseFolder.isEnabled = tasks.isEmpty
        modePicker.isEnabled = tasks.isEmpty && !previewing
        refresh.title = live.isEmpty ? "Livebild starten" : "Livebild stoppen"
        refresh.isEnabled = !previewing && tasks.isEmpty
        rescan.isEnabled = tasks.isEmpty && !stopping
        swap.isEnabled = refresh.isEnabled && readyIDs.count == 2
        record.isEnabled = !stopping && (!tasks.isEmpty || (!previewing && readyIDs.count == 2))
        record.title = tasks.isEmpty ? "Aufnahme starten" : "Aufnahme stoppen"
    }

    @objc func selectOutputDirectory() {
        let panel = NSOpenPanel()
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.canCreateDirectories = true
        panel.directoryURL = outputDirectory
        panel.prompt = "Auswählen"
        panel.beginSheetModal(for: window) { response in
            guard response == .OK, let url = panel.url else { return }
            self.preferences.set(url.path, forKey: "outputDirectory")
            self.update()
        }
    }

    @objc func preview() {
        if !live.isEmpty { stopLive(); return }
        beginSearch()
    }

    @objc func redetect() {
        guard tasks.isEmpty, !stopping else { return }
        if live.isEmpty { beginSearch(); return }
        restartPreview = true
        status.stringValue = "Kameraverbindungen werden neu aufgebaut …"
        stopLive()
    }

    func beginSearch() {
        let token = UUID()
        searchID = token
        reconnectUntil.removeAll()
        previewing = true
        status.stringValue = "Suche die beiden UGREEN-Kameras …"
        update()
        AVCaptureDevice.requestAccess(for: .video) { granted in
            DispatchQueue.main.async {
                guard self.searchID == token else { return }
                guard granted else {
                    self.previewing = false
                    self.status.stringValue = "Bitte den Kamerazugriff freigeben."
                    self.update()
                    return
                }
                self.findCameras(token, until: .now() + 10)
            }
        }
    }

    func findCameras(_ token: UUID, until deadline: DispatchTime) {
        guard searchID == token else { return }
        let found = cameraIDs()
        guard found.count == 2, Set(found).count == 2 else {
            status.stringValue = "Erkannt: \(Set(found).count) UGREEN-Kameras. "
            if Set(found).count < 2 && DispatchTime.now() < deadline {
                status.stringValue += "Suche läuft …"
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { self.findCameras(token, until: deadline) }
            } else {
                previewing = false
                status.stringValue += "Bitte zwei UGREEN-Kameras anschließen und erneut suchen."
                update()
            }
            return
        }
        if Set(ids) != Set(found) { ids = found }
        for id in ids { connect(id, token: token) }
    }

    func connect(_ id: String, token: UUID) {
        let mode = RecordingMode.available[modePicker.indexOfSelectedItem]
        let capture = CameraCapture(onFrame: { capture, frame, portrait in
            guard self.searchID == token, self.live[id] === capture,
                  let i = self.ids.firstIndex(of: id), portrait == (self.roles[i] == "Front"),
                  let layer = self.pictures[i].layer else { return }
            CATransaction.begin()
            CATransaction.setDisableActions(true)
            layer.contents = frame
            CATransaction.commit()
            if self.readyIDs.insert(id).inserted {
                self.reconnectUntil.removeValue(forKey: id)
                if self.readyIDs.count == 2 {
                    self.previewing = false
                    self.status.stringValue = self.failed ? "Livebild aktiv · Letzte Aufnahme unterbrochen." : "Livebild aktiv"
                }
                self.update()
            }
        }, onEnd: { error in self.liveEnded(id, token: token, error: error) })
        live[id] = capture
        capture.setPortraitPreview(ids.first == id)
        capture.start(id: id, mode: mode)
    }

    func reconnect(_ id: String, token: UUID) {
        guard token == searchID, let deadline = reconnectUntil[id] else { return }
        guard DispatchTime.now() < deadline else {
            reconnectUntil.removeValue(forKey: id)
            previewing = false
            status.stringValue = "Automatische Suche beendet. Bitte Anschluss prüfen und „Kameras neu erkennen“ wählen."
            update()
            return
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) {
            guard self.searchID == token, self.live[id] == nil else { return }
            if cameraIDs().contains(id) { self.connect(id, token: token) }
            else { self.reconnect(id, token: token) }
        }
    }

    @objc func changeMode() {
        if !live.isEmpty { restartPreview = true; stopLive() }
    }

    func stopLive() {
        searchID = UUID()
        reconnectUntil.removeAll()
        previewing = true
        readyIDs.removeAll()
        for capture in live.values { capture.stop() }
        update()
    }

    func liveEnded(_ id: String, token: UUID, error: Error?) {
        live.removeValue(forKey: id)
        let wasReady = readyIDs.remove(id) != nil
        if let index = ids.firstIndex(of: id) { pictures[index].layer?.contents = nil }
        if let error = error, token == searchID {
            let role = ids.firstIndex(of: id).map { roles[$0] } ?? "Kamera"
            let message = role + ": " + error.localizedDescription
            if !tasks.isEmpty {
                cameraFailure = message
                failed = true
            }
            if wasReady || reconnectUntil[id] != nil || (error as NSError).domain == "Bikefit.Connection" {
                if reconnectUntil[id] == nil { reconnectUntil[id] = .now() + 60 }
                if !tasks.isEmpty && !stopping { stop() }
                status.stringValue = message + " Verbindung wird neu aufgebaut …"
                previewing = !live.isEmpty && readyIDs.isEmpty
                reconnect(id, token: token)
                update()
                return
            }
            cameraFailure = message
            if !tasks.isEmpty && !stopping { stop() }
            stopLive()
        }
        if live.isEmpty {
            previewing = false
            status.stringValue = cameraFailure ?? "Livebild gestoppt"
            cameraFailure = nil
            if restartPreview { restartPreview = false; preview(); return }
        }
        update()
    }

    @objc func exchange() {
        ids.swapAt(0, 1)
        for i in roles.indices {
            pictures[i].layer?.contents = nil
            live[ids[i]]?.setPortraitPreview(roles[i] == "Front")
        }
        update()
    }
    @objc func toggle() {
        if !tasks.isEmpty { stop(); return }
        let mode = RecordingMode.available[modePicker.indexOfSelectedItem]
        let fm = FileManager.default
        do {
            guard ids.count == 2, Set(ids).count == 2, Set(ids).isSubset(of: Set(cameraIDs())) else {
                throw cameraError("Kameras geändert. Bitte die Vorschau neu laden.")
            }
            let formatter = DateFormatter()
            formatter.dateFormat = "yyyy-MM-dd_HH-mm-ss"
            let dir = outputDirectory.appendingPathComponent(formatter.string(from: Date()) + "-" + UUID().uuidString.prefix(4))
            try fm.createDirectory(at: dir, withIntermediateDirectories: true)
            folder = dir
            failed = false
            cameraFailure = nil
            for i in roles.indices {
                let role = roles[i]
                guard let capture = live[ids[i]] else { throw cameraError("Livebild fehlt.") }
                tasks[role] = capture
                capture.record(mode: mode, file: dir.appendingPathComponent(role + ".mp4"), rotate: role == "Front") { self.ended(role, error: $0) }
            }
            status.stringValue = "Aufnahme gestartet · Ziel \(mode.title) · ohne Ton"
        } catch {
            failed = true
            status.stringValue = error.localizedDescription
            if !tasks.isEmpty { stop() }
        }
        update()
    }
    func stop() {
        stopping = true
        status.stringValue = "Videodateien werden abgeschlossen …"
        for capture in tasks.values { capture.stopRecording() }
        update()
    }
    func ended(_ role: String, error: Error?) {
        tasks.removeValue(forKey: role)
        if let error = error, cameraFailure == nil { cameraFailure = role + ": " + error.localizedDescription }
        failed = failed || error != nil || !stopping
        if !tasks.isEmpty {
            if !stopping { stop() }
            return
        }
        stopping = false
        status.stringValue = failed ? (cameraFailure ?? "Aufnahme unterbrochen.") : "Gespeichert: Front.mp4 und Seite.mp4"
        if let folder = folder { NSWorkspace.shared.open(folder) }
        update()
    }
    func windowShouldClose(_ sender: NSWindow) -> Bool {
        if !tasks.isEmpty { if !stopping { stop() }; return false }
        NSApp.terminate(nil)
        return true
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let recorder = Recorder()
recorder.setup()
app.activate(ignoringOtherApps: true)
DispatchQueue.main.async { recorder.window.toggleFullScreen(nil) }
app.run()
