// meeting-capture — records the microphone and everything the Mac plays (Core Audio process tap,
// macOS 14.2+) into two time-aligned 16 kHz mono s16le raw files.
//
//   meeting-capture --list-devices                  JSON list of input devices on stdout
//   meeting-capture <outdir> [--mic-uid UID] [--no-mic] [--no-system] [--start-muted]
//       writes <outdir>/mic.raw and <outdir>/system.raw (sample 0 of both = helper start time)
//       stdout: one JSON object per line ({"event":...} / {"level":...}); stops on SIGTERM,
//       SIGINT, or "stop" / EOF on stdin.
import AVFoundation
import AudioToolbox
import CoreAudio
import Foundation

setvbuf(stdout, nil, _IOLBF, 0)

let outRate = 16_000.0
let startTime = Date()

func emit(_ obj: [String: Any]) {
    if let d = try? JSONSerialization.data(withJSONObject: obj), let s = String(data: d, encoding: .utf8) {
        print(s)
    }
}

func fail(_ msg: String) -> Never {
    emit(["event": "error", "msg": msg])
    exit(1)
}

// MARK: - Core Audio property helpers

func prop<T>(_ obj: AudioObjectID, _ sel: AudioObjectPropertySelector,
             _ scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal, _ def: T) -> T {
    var addr = AudioObjectPropertyAddress(mSelector: sel, mScope: scope, mElement: kAudioObjectPropertyElementMain)
    var v = def
    var size = UInt32(MemoryLayout<T>.size)
    let st = AudioObjectGetPropertyData(obj, &addr, 0, nil, &size, &v)
    return st == noErr ? v : def
}

func stringProp(_ obj: AudioObjectID, _ sel: AudioObjectPropertySelector) -> String {
    var addr = AudioObjectPropertyAddress(mSelector: sel, mScope: kAudioObjectPropertyScopeGlobal,
                                          mElement: kAudioObjectPropertyElementMain)
    var cf: Unmanaged<CFString>?
    var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    guard AudioObjectGetPropertyData(obj, &addr, 0, nil, &size, &cf) == noErr, let s = cf else { return "" }
    return s.takeRetainedValue() as String
}

func allDevices() -> [AudioObjectID] {
    var addr = AudioObjectPropertyAddress(mSelector: kAudioHardwarePropertyDevices,
                                          mScope: kAudioObjectPropertyScopeGlobal,
                                          mElement: kAudioObjectPropertyElementMain)
    var size: UInt32 = 0
    AudioObjectGetPropertyDataSize(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size)
    var ids = [AudioObjectID](repeating: 0, count: Int(size) / MemoryLayout<AudioObjectID>.size)
    AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size, &ids)
    return ids
}

func inputChannels(_ dev: AudioObjectID) -> Int {
    var addr = AudioObjectPropertyAddress(mSelector: kAudioDevicePropertyStreamConfiguration,
                                          mScope: kAudioDevicePropertyScopeInput,
                                          mElement: kAudioObjectPropertyElementMain)
    var size: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(dev, &addr, 0, nil, &size) == noErr, size > 0 else { return 0 }
    let raw = UnsafeMutableRawPointer.allocate(byteCount: Int(size), alignment: 16)
    defer { raw.deallocate() }
    guard AudioObjectGetPropertyData(dev, &addr, 0, nil, &size, raw) == noErr else { return 0 }
    let abl = UnsafeMutableAudioBufferListPointer(raw.assumingMemoryBound(to: AudioBufferList.self))
    return abl.reduce(0) { $0 + Int($1.mNumberChannels) }
}

func defaultDevice(_ sel: AudioObjectPropertySelector) -> AudioObjectID {
    prop(AudioObjectID(kAudioObjectSystemObject), sel, kAudioObjectPropertyScopeGlobal, AudioObjectID(0))
}

// MARK: - --list-devices

if CommandLine.arguments.count > 1 && CommandLine.arguments[1] == "--list-devices" {
    let defIn = defaultDevice(kAudioHardwarePropertyDefaultInputDevice)
    var list: [[String: Any]] = []
    for d in allDevices() where inputChannels(d) > 0 {
        let uid = stringProp(d, kAudioDevicePropertyDeviceUID)
        let name = stringProp(d, kAudioObjectPropertyName)
        if uid.isEmpty || name.hasPrefix("CADefaultDeviceAggregate") { continue }
        list.append(["uid": uid, "name": name, "default": d == defIn])
    }
    emit(["devices": list])
    exit(0)
}

// MARK: - Arguments

var args = Array(CommandLine.arguments.dropFirst())
guard let outDirArg = args.first, !outDirArg.hasPrefix("--") else {
    fail("usage: meeting-capture <outdir> [--mic-uid UID] [--no-mic] [--no-system] | --list-devices")
}
args.removeFirst()
var micUID: String? = nil
var wantMic = true
var wantSystem = true
var startMuted = false
while !args.isEmpty {
    let a = args.removeFirst()
    switch a {
    case "--mic-uid": micUID = args.isEmpty ? nil : args.removeFirst()
    case "--no-mic": wantMic = false
    case "--no-system": wantSystem = false
    case "--start-muted": startMuted = true
    default: fail("unknown argument \(a)")
    }
}
let outDir = URL(fileURLWithPath: outDirArg)
try? FileManager.default.createDirectory(at: outDir, withIntermediateDirectories: true)

// MARK: - Sink: convert any PCM buffer → 16 kHz mono Int16, keep it aligned to the helper's clock

final class Sink {
    let name: String
    let handle: FileHandle
    let queue: DispatchQueue
    let outFmt = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: outRate, channels: 1, interleaved: false)!
    var converter: AVAudioConverter?
    var converterInFmt: AVAudioFormat?
    var written: Int64 = 0
    var levelDB: Double = -100
    var gotFirst = false
    var muted = false     // only touched on `queue`; muted audio is written as silence to keep alignment
    var zeroRun: Int64 = 0      // consecutive exact-zero samples while unmuted (macOS blocking the mic)
    var zeroWarned = false

    init(name: String, url: URL) {
        self.name = name
        FileManager.default.createFile(atPath: url.path, contents: nil)
        guard let h = try? FileHandle(forWritingTo: url) else { fail("cannot write \(url.path)") }
        handle = h
        queue = DispatchQueue(label: "sink.\(name)")
    }

    /// Called from the audio thread: copy the samples, convert + write on our own queue.
    func push(_ buf: AVAudioPCMBuffer, arrived: Date) {
        guard let copy = AVAudioPCMBuffer(pcmFormat: buf.format, frameCapacity: buf.frameLength) else { return }
        copy.frameLength = buf.frameLength
        let src = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: buf.audioBufferList))
        let dst = UnsafeMutableAudioBufferListPointer(copy.mutableAudioBufferList)
        for i in 0..<min(src.count, dst.count) {
            if let s = src[i].mData, let d = dst[i].mData {
                memcpy(d, s, Int(min(src[i].mDataByteSize, dst[i].mDataByteSize)))
            }
        }
        queue.async { self.process(copy, arrived: arrived) }
    }

    private func process(_ buf: AVAudioPCMBuffer, arrived: Date) {
        if converter == nil || converterInFmt != buf.format {
            converter = AVAudioConverter(from: buf.format, to: outFmt)
            converter?.downmix = true
            converterInFmt = buf.format
        }
        guard let conv = converter else { return }
        let cap = AVAudioFrameCount(Double(buf.frameLength) * outRate / buf.format.sampleRate) + 64
        guard let out = AVAudioPCMBuffer(pcmFormat: outFmt, frameCapacity: cap) else { return }
        var fed = false
        var err: NSError?
        conv.convert(to: out, error: &err) { _, status in
            if fed { status.pointee = .noDataNow; return nil }
            fed = true
            status.pointee = .haveData
            return buf
        }
        let n = Int(out.frameLength)
        guard n > 0, let ch = out.floatChannelData?[0] else { return }

        // Alignment: sample k of every file = startTime + k/16000. Pad the start delay and any
        // gap (device switch, stalled stream) with silence so mic and system stay in step.
        let arrivedEnd = Int64(arrived.timeIntervalSince(startTime) * outRate)
        let expectedStart = arrivedEnd - Int64(n)
        if expectedStart - written > Int64(outRate * (gotFirst ? 0.5 : 0.05)) {
            let pad = Int(expectedStart - written)
            handle.write(Data(count: pad * 2))
            written += Int64(pad)
        }
        gotFirst = true

        var pcm = [Int16](repeating: 0, count: n)
        if muted {
            pcm.withUnsafeBufferPointer { handle.write(Data(buffer: $0)) }
            written += Int64(n)
            levelDB = -100
            return
        }
        var sumSq: Double = 0
        for i in 0..<n {
            let v = max(-1.0, min(1.0, ch[i]))
            sumSq += Double(v * v)
            pcm[i] = Int16(v * 32767)
        }
        pcm.withUnsafeBufferPointer { handle.write(Data(buffer: $0)) }
        written += Int64(n)
        // A real mic is never exactly zero; 5 s of pure zeros means macOS is withholding it.
        if name == "mic" {
            if sumSq == 0 {
                zeroRun += Int64(n)
                if !zeroWarned && zeroRun >= Int64(outRate * 5) { zeroWarned = true; emit(["event": "mic_silent"]) }
            } else {
                if zeroWarned { emit(["event": "mic_ok"]) }
                zeroRun = 0; zeroWarned = false
            }
        }
        let rms = sqrt(sumSq / Double(n))
        levelDB = rms > 1e-6 ? 20 * log10(rms) : -100
    }

    func setMuted(_ m: Bool) { queue.async { self.muted = m; if m { self.levelDB = -100 } } }

    func close() { queue.sync { try? handle.synchronize(); try? handle.close() } }
}

// MARK: - System audio: global process tap → private aggregate device → IOProc

final class FormatBox {
    private let lock = NSLock()
    private var fmt = AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 2)!
    func set(_ f: AVAudioFormat) { lock.lock(); fmt = f; lock.unlock() }
    func get() -> AVAudioFormat { lock.lock(); defer { lock.unlock() }; return fmt }
}

final class SystemCapture {
    let sink: Sink
    var tapID = AudioObjectID(kAudioObjectUnknown)
    var aggID = AudioObjectID(kAudioObjectUnknown)
    var procID: AudioDeviceIOProcID?
    let fmtBox = FormatBox()

    init(sink: Sink) { self.sink = sink }

    /// The IOProc delivers tap audio at the aggregate device's current rate; keep the format in step.
    func refreshFormat(_ why: String) {
        let base = readTapFormat() ?? fmtBox.get()
        let aggRate = aggID != kAudioObjectUnknown
            ? prop(aggID, kAudioDevicePropertyNominalSampleRate, kAudioObjectPropertyScopeGlobal, Float64(0)) : 0
        let rate = aggRate > 0 ? aggRate : base.sampleRate
        guard let f = AVAudioFormat(commonFormat: base.commonFormat, sampleRate: rate,
                                    channels: base.channelCount, interleaved: base.isInterleaved) else { return }
        let old = fmtBox.get()
        if old.sampleRate != f.sampleRate || old.channelCount != f.channelCount || why == "start" {
            fmtBox.set(f)
            emit(["event": "system_format", "why": why, "rate": rate, "tap_rate": base.sampleRate,
                  "channels": f.channelCount])
        }
    }

    func readTapFormat() -> AVAudioFormat? {
        var asbd = prop(tapID, kAudioTapPropertyFormat, kAudioObjectPropertyScopeGlobal, AudioStreamBasicDescription())
        guard asbd.mSampleRate > 0 else { return nil }
        return AVAudioFormat(streamDescription: &asbd)
    }

    func start() throws {
        let desc = CATapDescription(stereoGlobalTapButExcludeProcesses: [])
        desc.uuid = UUID()
        desc.name = "Meeting Scribe tap"
        desc.isPrivate = true
        desc.muteBehavior = .unmuted
        var st = AudioHardwareCreateProcessTap(desc, &tapID)
        guard st == noErr else { throw NSError(domain: "tap", code: Int(st), userInfo: [NSLocalizedDescriptionKey: "AudioHardwareCreateProcessTap failed (\(st))"]) }

        guard let tapFmt = readTapFormat() else {
            throw NSError(domain: "tap", code: 1, userInfo: [NSLocalizedDescriptionKey: "could not read the tap's audio format"])
        }
        fmtBox.set(tapFmt)
        // Bluetooth headsets drop the output to 16/24 kHz when any app opens their mic (call mode),
        // and back when it closes: follow the tap's format or the audio comes out at the wrong speed.
        var fmtAddr = AudioObjectPropertyAddress(mSelector: kAudioTapPropertyFormat, mScope: kAudioObjectPropertyScopeGlobal,
                                                 mElement: kAudioObjectPropertyElementMain)
        AudioObjectAddPropertyListenerBlock(tapID, &fmtAddr, DispatchQueue.main) { [weak self] _, _ in
            self?.refreshFormat("tap")
        }

        let outDev = defaultDevice(kAudioHardwarePropertyDefaultSystemOutputDevice)
        let outUID = stringProp(outDev, kAudioDevicePropertyDeviceUID)
        var agg: [String: Any] = [
            kAudioAggregateDeviceNameKey: "Meeting Scribe capture",
            kAudioAggregateDeviceUIDKey: UUID().uuidString,
            kAudioAggregateDeviceIsPrivateKey: true,
            kAudioAggregateDeviceIsStackedKey: false,
            kAudioAggregateDeviceTapAutoStartKey: true,
            kAudioAggregateDeviceTapListKey: [[kAudioSubTapDriftCompensationKey: true,
                                               kAudioSubTapUIDKey: desc.uuid.uuidString]],
        ]
        if !outUID.isEmpty {   // clock the aggregate from the real output device
            agg[kAudioAggregateDeviceMainSubDeviceKey] = outUID
            agg[kAudioAggregateDeviceSubDeviceListKey] = [[kAudioSubDeviceUIDKey: outUID]]
        }
        st = AudioHardwareCreateAggregateDevice(agg as CFDictionary, &aggID)
        guard st == noErr else { throw NSError(domain: "tap", code: Int(st), userInfo: [NSLocalizedDescriptionKey: "AudioHardwareCreateAggregateDevice failed (\(st))"]) }
        var rateAddr = AudioObjectPropertyAddress(mSelector: kAudioDevicePropertyNominalSampleRate,
                                                  mScope: kAudioObjectPropertyScopeGlobal,
                                                  mElement: kAudioObjectPropertyElementMain)
        for (obj, tag) in [(aggID, "aggregate"), (outDev, "output")] where obj != kAudioObjectUnknown {
            AudioObjectAddPropertyListenerBlock(obj, &rateAddr, DispatchQueue.main) { [weak self] _, _ in
                self?.refreshFormat(tag)
            }
        }
        refreshFormat("start")

        // If the output device has its own inputs (USB headset), they come first in the
        // buffer list — the tap's buffers are always the last ones.
        let sink = self.sink
        let box = self.fmtBox
        st = AudioDeviceCreateIOProcIDWithBlock(&procID, aggID, nil) { _, inInput, _, _, _ in
            let tapFmt = box.get()
            let tapBuffers = tapFmt.isInterleaved ? 1 : Int(tapFmt.channelCount)
            let abl = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: inInput))
            guard abl.count >= tapBuffers else { return }
            let first = abl.count - tapBuffers
            let bytesPerFrame = Int(tapFmt.streamDescription.pointee.mBytesPerFrame)
            guard bytesPerFrame > 0 else { return }
            let frames = AVAudioFrameCount(Int(abl[first].mDataByteSize) / bytesPerFrame)
            guard frames > 0, let buf = AVAudioPCMBuffer(pcmFormat: tapFmt, frameCapacity: frames) else { return }
            buf.frameLength = frames
            let dst = UnsafeMutableAudioBufferListPointer(buf.mutableAudioBufferList)
            for i in 0..<tapBuffers where i < dst.count {
                if let s = abl[first + i].mData, let d = dst[i].mData {
                    memcpy(d, s, Int(min(abl[first + i].mDataByteSize, dst[i].mDataByteSize)))
                }
            }
            sink.push(buf, arrived: Date())
        }
        guard st == noErr else { throw NSError(domain: "tap", code: Int(st), userInfo: [NSLocalizedDescriptionKey: "AudioDeviceCreateIOProcID failed (\(st))"]) }
        st = AudioDeviceStart(aggID, procID)
        guard st == noErr else { throw NSError(domain: "tap", code: Int(st), userInfo: [NSLocalizedDescriptionKey: "AudioDeviceStart failed (\(st))"]) }
        emit(["event": "system_started", "rate": tapFmt.sampleRate, "channels": tapFmt.channelCount, "output": outUID])
    }

    func stop() {
        if aggID != kAudioObjectUnknown {
            AudioDeviceStop(aggID, procID)
            if let p = procID { AudioDeviceDestroyIOProcID(aggID, p) }
            AudioHardwareDestroyAggregateDevice(aggID)
        }
        if tapID != kAudioObjectUnknown { AudioHardwareDestroyProcessTap(tapID) }
    }
}

// MARK: - Microphone: AVAudioEngine input, restarted on device changes

final class MicCapture {
    let sink: Sink
    let uid: String?
    var engine = AVAudioEngine()
    var observer: NSObjectProtocol?

    init(sink: Sink, uid: String?) { self.sink = sink; self.uid = uid }

    func start() throws {
        engine = AVAudioEngine()
        let input = engine.inputNode
        if let uid = uid, !uid.isEmpty,
           let dev = allDevices().first(where: { stringProp($0, kAudioDevicePropertyDeviceUID) == uid }),
           let au = input.audioUnit {
            var d = dev
            AudioUnitSetProperty(au, kAudioOutputUnitProperty_CurrentDevice, kAudioUnitScope_Global, 0,
                                 &d, UInt32(MemoryLayout<AudioObjectID>.size))
        }
        let fmt = input.outputFormat(forBus: 0)
        guard fmt.sampleRate > 0, fmt.channelCount > 0 else {
            throw NSError(domain: "mic", code: 1, userInfo: [NSLocalizedDescriptionKey: "no microphone input available"])
        }
        let sink = self.sink
        input.installTap(onBus: 0, bufferSize: 4096, format: fmt) { buf, _ in sink.push(buf, arrived: Date()) }
        try engine.start()
        if observer == nil {
            observer = NotificationCenter.default.addObserver(
                forName: .AVAudioEngineConfigurationChange, object: nil, queue: .main) { [weak self] _ in
                guard let self = self else { return }
                self.engine.inputNode.removeTap(onBus: 0)
                self.engine.stop()
                do { try self.start(); emit(["event": "mic_restarted"]) }
                catch { emit(["event": "warning", "msg": "mic restart failed: \(error.localizedDescription)"]) }
            }
        }
        emit(["event": "mic_started", "rate": fmt.sampleRate, "channels": fmt.channelCount])
    }

    func stop() {
        if let o = observer { NotificationCenter.default.removeObserver(o) }
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
    }
}

// MARK: - Run

let micSink = Sink(name: "mic", url: outDir.appendingPathComponent("mic.raw"))
let sysSink = Sink(name: "system", url: outDir.appendingPathComponent("system.raw"))
if startMuted { micSink.setMuted(true) }
var mic: MicCapture? = nil
var sys: SystemCapture? = nil

// Mic first: opening a Bluetooth headset's mic switches its output rate, so let that settle before
// the system tap reads its format.
// Ask for the microphone the proper way. Without this, a background-launched app can be refused
// silently (no prompt) and AVAudioEngine then delivers nothing but zeros.
if wantMic {
    var status = AVCaptureDevice.authorizationStatus(for: .audio)
    if status == .notDetermined {
        let sem = DispatchSemaphore(value: 0)
        AVCaptureDevice.requestAccess(for: .audio) { _ in sem.signal() }
        _ = sem.wait(timeout: .now() + 120)
        status = AVCaptureDevice.authorizationStatus(for: .audio)
    }
    if status == .denied || status == .restricted {
        emit(["event": "mic_denied"])
    }
}
if wantMic {
    let m = MicCapture(sink: micSink, uid: micUID)
    do { try m.start(); mic = m } catch {
        emit(["event": "warning", "msg": "microphone: \(error.localizedDescription)"])
    }
    Thread.sleep(forTimeInterval: 0.6)
}
if wantSystem {
    let s = SystemCapture(sink: sysSink)
    do { try s.start(); sys = s } catch { s.stop(); fail("system audio: \(error.localizedDescription)") }
}
emit(["event": "started", "t0": startTime.timeIntervalSince1970])

func shutdown() -> Never {
    mic?.stop()
    sys?.stop()
    micSink.close()
    sysSink.close()
    emit(["event": "stopped", "mic_samples": micSink.written, "system_samples": sysSink.written])
    exit(0)
}

signal(SIGTERM, SIG_IGN)
signal(SIGINT, SIG_IGN)
let sigs = [SIGTERM, SIGINT].map { sig -> DispatchSourceSignal in
    let src = DispatchSource.makeSignalSource(signal: sig, queue: .main)
    src.setEventHandler { shutdown() }
    src.resume()
    return src
}

// stdin: "mute" / "unmute" toggle the mic track; "stop" or EOF (parent died) → shut down
Thread.detachNewThread {
    while let line = readLine() {
        let cmd = line.trimmingCharacters(in: .whitespaces)
        if cmd == "stop" { break }
        if cmd == "mute" || cmd == "unmute" {
            micSink.setMuted(cmd == "mute")
            emit(["event": cmd == "mute" ? "muted" : "unmuted"])
        }
    }
    DispatchQueue.main.async { shutdown() }
}

let meter = DispatchSource.makeTimerSource(queue: .main)
meter.schedule(deadline: .now() + 0.2, repeating: 0.15)
meter.setEventHandler {
    emit(["level": ["mic": (micSink.levelDB * 10).rounded() / 10, "system": (sysSink.levelDB * 10).rounded() / 10],
          "t": (Date().timeIntervalSince(startTime) * 10).rounded() / 10])
    micSink.levelDB = max(micSink.levelDB - 3, -100)   // decay when no buffers arrive
    sysSink.levelDB = max(sysSink.levelDB - 3, -100)
}
meter.resume()
_ = sigs
dispatchMain()
