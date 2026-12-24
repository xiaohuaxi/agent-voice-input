import AVFoundation
import CoreAudio
import Foundation
import Security

enum AudioPropertyRead<T> {
    case value(T)
    case badObject
    case unknownProperty
    case failed(OSStatus)
}

enum DefaultDeviceQueryResult {
    case ok(AudioDeviceID) // includes legitimate kAudioObjectUnknown when no input exists
    case failed(OSStatus)
}

private func classifyAudioPropError<T>(_ status: OSStatus) -> AudioPropertyRead<T> {
    if status == OSStatus(kAudioHardwareBadObjectError) {
        return .badObject
    }
    if status == OSStatus(kAudioHardwareUnknownPropertyError) {
        return .unknownProperty
    }
    return .failed(status)
}

private func audioDeviceInputChannelCount(_ devId: AudioDeviceID) -> AudioPropertyRead<Int> {
    var addr = AudioObjectPropertyAddress(
        mSelector: kAudioDevicePropertyStreamConfiguration,
        mScope: kAudioObjectPropertyScopeInput,
        mElement: kAudioObjectPropertyElementMain
    )
    if !AudioObjectHasProperty(devId, &addr) { return .unknownProperty }
    var size: UInt32 = 0
    let sizeStatus = AudioObjectGetPropertyDataSize(devId, &addr, 0, nil, &size)
    if sizeStatus != noErr {
        return classifyAudioPropError(sizeStatus)
    }
    if size < UInt32(MemoryLayout<AudioBufferList>.size) {
        return .value(0)
    }
    let rawPtr = UnsafeMutableRawPointer.allocate(
        byteCount: Int(size),
        alignment: MemoryLayout<AudioBufferList>.alignment
    )
    defer { rawPtr.deallocate() }
    let dataStatus = AudioObjectGetPropertyData(devId, &addr, 0, nil, &size, rawPtr)
    if dataStatus != noErr {
        return classifyAudioPropError(dataStatus)
    }
    let ablPtr = rawPtr.assumingMemoryBound(to: AudioBufferList.self)
    let buffers = UnsafeMutableAudioBufferListPointer(ablPtr)
    var totalChannels = 0
    for buf in buffers {
        totalChannels += Int(buf.mNumberChannels)
    }
    return .value(totalChannels)
}

private func isAudioDeviceAlive(_ devId: AudioDeviceID) -> AudioPropertyRead<Bool> {
    var addr = AudioObjectPropertyAddress(
        mSelector: kAudioDevicePropertyDeviceIsAlive,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain
    )
    if !AudioObjectHasProperty(devId, &addr) {
        return .value(true)
    }
    var alive: UInt32 = 1
    var size = UInt32(MemoryLayout<UInt32>.size)
    let status = AudioObjectGetPropertyData(devId, &addr, 0, nil, &size, &alive)
    if status != noErr {
        return classifyAudioPropError(status)
    }
    return .value(alive != 0)
}

private func readAudioStringProperty(_ devId: AudioObjectID, selector: AudioObjectPropertySelector) -> AudioPropertyRead<String> {
    var addr = AudioObjectPropertyAddress(
        mSelector: selector,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain
    )
    if !AudioObjectHasProperty(devId, &addr) {
        return .unknownProperty
    }
    var unmanagedStr: Unmanaged<CFString>?
    var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    let status = withUnsafeMutablePointer(to: &unmanagedStr) { ptr in
        AudioObjectGetPropertyData(devId, &addr, 0, nil, &size, ptr)
    }
    if status != noErr {
        return classifyAudioPropError(status)
    }
    guard let cfStr = unmanagedStr?.takeRetainedValue() else {
        return .failed(OSStatus(kAudioHardwareUnspecifiedError))
    }
    return .value((cfStr as String).trimmingCharacters(in: .whitespacesAndNewlines))
}

private func queryDefaultInputDeviceID() -> DefaultDeviceQueryResult {
    var addr = AudioObjectPropertyAddress(
        mSelector: kAudioHardwarePropertyDefaultInputDevice,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain
    )
    var devId = AudioDeviceID(kAudioObjectUnknown)
    var size = UInt32(MemoryLayout<AudioDeviceID>.size)
    let status = AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size, &devId)
    if status != noErr {
        return .failed(status)
    }
    return .ok(devId)
}

func queryMicrophonePermissionInfo() -> [String: Any] {
    let micAuth: String
    switch AVCaptureDevice.authorizationStatus(for: .audio) {
    case .authorized:
        micAuth = "authorized"
    case .denied:
        micAuth = "denied"
    case .restricted:
        micAuth = "restricted"
    case .notDetermined:
        micAuth = "not_determined"
    @unknown default:
        micAuth = "unknown"
    }
    var info: [String: Any] = ["mic_auth": micAuth]
    var sid = SecuritySessionId(0)
    var attrs = SessionAttributeBits(rawValue: 0)
    if SessionGetInfo(callerSecuritySession, &sid, &attrs) == errSessionSuccess {
        info["has_graphic_session"] = attrs.contains(.sessionHasGraphicAccess)
        info["is_remote_session"] = attrs.contains(.sessionIsRemote)
    }
    return info
}

func evaluateAudioInputSnapshot(
    deviceIds: [AudioDeviceID]?,
    permInfo: [String: Any] = [:],
    readInputChannels: (AudioDeviceID) -> AudioPropertyRead<Int>,
    readIsAlive: (AudioDeviceID) -> AudioPropertyRead<Bool>,
    readUid: (AudioDeviceID) -> AudioPropertyRead<String>,
    readName: (AudioDeviceID) -> AudioPropertyRead<String>,
    queryDefaultInput: () -> DefaultDeviceQueryResult
) -> [String: Any] {
    func makeSnapshot(
        halOk: Bool,
        listComplete: Bool,
        hasInput: Bool,
        defaultUid: String = "",
        defaultName: String = "",
        defaultNameUnique: Bool = false,
        aliveUids: [String] = [],
        uidNames: [String: String] = [:]
    ) -> [String: Any] {
        var out: [String: Any] = [
            "hal_ok": halOk,
            "list_complete": listComplete,
            "has_input": hasInput,
            "input_count": aliveUids.count,
            "default_uid": defaultUid,
            "default_name": defaultName,
            "default_name_unique": defaultNameUnique,
            "alive_uids": aliveUids,
            "uid_names": uidNames,
        ]
        for (k, v) in permInfo { out[k] = v }
        return out
    }
    guard let deviceIds = deviceIds else {
        return makeSnapshot(halOk: false, listComplete: false, hasInput: false)
    }

    var aliveUids: [String] = []
    var uidNames: [String: String] = [:]
    var aliveById: [AudioDeviceID: (uid: String, name: String)] = [:]
    var hadIncompleteRead = false
    for devId in deviceIds {
        if devId == AudioDeviceID(kAudioObjectUnknown) { continue }
        switch readInputChannels(devId) {
        case .value(let ch):
            if ch <= 0 { continue }
        case .badObject:
            // Device removed concurrently during enumeration; do not block real unplug events.
            continue
        case .unknownProperty:
            // Output-only devices legitimately lack input stream configuration.
            continue
        case .failed:
            hadIncompleteRead = true
            continue
        }

        switch readIsAlive(devId) {
        case .value(let alive):
            if !alive { continue }
        case .badObject:
            continue
        case .unknownProperty, .failed:
            hadIncompleteRead = true
            continue
        }

        let uid: String
        switch readUid(devId) {
        case .value(let rawUid):
            if rawUid.isEmpty {
                hadIncompleteRead = true
                continue
            }
            uid = rawUid
        case .badObject:
            continue
        case .unknownProperty, .failed:
            hadIncompleteRead = true
            continue
        }

        let name: String
        if case .value(let rawName) = readName(devId) {
            name = rawName
        } else {
            name = ""
        }
        if !aliveUids.contains(uid) {
            aliveUids.append(uid)
        }
        uidNames[uid] = name
        aliveById[devId] = (uid: uid, name: name)
    }

    let defId: AudioDeviceID
    switch queryDefaultInput() {
    case .ok(let resolvedId):
        defId = resolvedId
    case .failed:
        hadIncompleteRead = true
        defId = AudioDeviceID(kAudioObjectUnknown)
    }

    if aliveUids.isEmpty {
        if hadIncompleteRead {
            return makeSnapshot(halOk: false, listComplete: false, hasInput: false)
        }
        return makeSnapshot(halOk: true, listComplete: true, hasInput: false)
    }

    let listComplete = !hadIncompleteRead
    var defaultUid = ""
    var defaultName = ""
    if let entry = aliveById[defId] {
        defaultUid = entry.uid
        defaultName = entry.name
    }
    var defaultNameUnique = listComplete && !defaultUid.isEmpty && !defaultName.isEmpty && !defaultName.contains(":")
    if defaultNameUnique {
        for (otherUid, otherName) in uidNames where otherUid != defaultUid {
            if otherName.isEmpty || otherName == defaultName || otherName.hasPrefix(defaultName) || defaultName.hasPrefix(otherName) {
                defaultNameUnique = false
                break
            }
        }
    }
    return makeSnapshot(
        halOk: true,
        listComplete: listComplete,
        hasInput: true,
        defaultUid: defaultUid,
        defaultName: defaultName,
        defaultNameUnique: defaultNameUnique,
        aliveUids: aliveUids,
        uidNames: uidNames
    )
}

func queryAudioInputStatus() -> [String: Any] {
    let permInfo = queryMicrophonePermissionInfo()
    let sysObj = AudioObjectID(kAudioObjectSystemObject)
    var devicesAddr = AudioObjectPropertyAddress(
        mSelector: kAudioHardwarePropertyDevices,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain
    )
    var dataSize: UInt32 = 0
    var enumeratedIds: [AudioDeviceID]? = nil
    if AudioObjectGetPropertyDataSize(sysObj, &devicesAddr, 0, nil, &dataSize) == noErr {
        let count = Int(dataSize) / MemoryLayout<AudioDeviceID>.size
        var deviceIds = [AudioDeviceID](repeating: 0, count: count)
        if count == 0 {
            enumeratedIds = []
        } else {
            var actualSize = dataSize
            if AudioObjectGetPropertyData(sysObj, &devicesAddr, 0, nil, &actualSize, &deviceIds) == noErr {
                let actualCount = min(count, Int(actualSize) / MemoryLayout<AudioDeviceID>.size)
                enumeratedIds = Array(deviceIds.prefix(actualCount))
            }
        }
    }
    return evaluateAudioInputSnapshot(
        deviceIds: enumeratedIds,
        permInfo: permInfo,
        readInputChannels: audioDeviceInputChannelCount,
        readIsAlive: isAudioDeviceAlive,
        readUid: { readAudioStringProperty($0, selector: kAudioDevicePropertyDeviceUID) },
        readName: { readAudioStringProperty($0, selector: kAudioObjectPropertyName) },
        queryDefaultInput: queryDefaultInputDeviceID
    )
}

private func audioStatusSnapshotKey(_ st: [String: Any]) -> String {
    let hasIn = (st["has_input"] as? Bool) ?? false
    let cnt = (st["input_count"] as? Int) ?? 0
    let defUid = (st["default_uid"] as? String) ?? ""
    let defName = (st["default_name"] as? String) ?? ""
    let defUniq = (st["default_name_unique"] as? Bool) ?? false
    let uids = (st["alive_uids"] as? [String]) ?? []
    let uidNames = (st["uid_names"] as? [String: String]) ?? [:]
    let pairs = uids.map { "\($0)=\(uidNames[$0] ?? "")" }.joined(separator: ",")
    return "\(hasIn)|\(cnt)|\(defUid)|\(defName)|\(defUniq)|\(pairs)"
}

final class CoreAudioInputMonitor {
    private let queue = DispatchQueue(label: "agent_voice_input.coreaudio")
    private var sysDevicesBlock: AudioObjectPropertyListenerBlock?
    private var sysDefaultBlock: AudioObjectPropertyListenerBlock?
    private var devAliveBlock: AudioObjectPropertyListenerBlock?
    private var sysDevicesRegistered = false
    private var sysDefaultRegistered = false
    private var wakeNeedsSysDevicesRebind = false
    private var wakeNeedsSysDefaultRebind = false
    private var wakeNeedsAliveRebind = false
    private var wakeRetryGen: UInt64 = 0
    private var watchedDefaultDevId: AudioDeviceID = AudioDeviceID(kAudioObjectUnknown)
    private var lastSnapshotKey: String = ""
    private var started = false

    @discardableResult
    private func rebindDefaultDeviceAliveListenerOnQueue(forceRebind: Bool = false) -> Bool {
        guard case .ok(let newDevId) = queryDefaultInputDeviceID() else {
            return false
        }
        if !forceRebind && newDevId == watchedDefaultDevId { return true }
        var aliveAddr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyDeviceIsAlive,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        if watchedDefaultDevId != AudioDeviceID(kAudioObjectUnknown), let oldBlock = devAliveBlock {
            let rmStatus = AudioObjectRemovePropertyListenerBlock(watchedDefaultDevId, &aliveAddr, queue, oldBlock)
            if rmStatus == noErr
                || rmStatus == OSStatus(kAudioHardwareBadObjectError)
                || rmStatus == OSStatus(kAudioHardwareUnknownPropertyError) {
                watchedDefaultDevId = AudioDeviceID(kAudioObjectUnknown)
            } else {
                // Removal failed transiently; retain watchedDefaultDevId so a later retry can unbind it.
                return false
            }
        }
        if newDevId != AudioDeviceID(kAudioObjectUnknown), let block = devAliveBlock, AudioObjectHasProperty(newDevId, &aliveAddr) {
            if AudioObjectAddPropertyListenerBlock(newDevId, &aliveAddr, queue, block) == noErr {
                watchedDefaultDevId = newDevId
                return true
            }
            return false
        }
        return true
    }

    @discardableResult
    private func emitIfChangedOnQueue(forceRebindAlive: Bool = false) -> (trusted: Bool, aliveOk: Bool) {
        if !started { return (true, true) }
        let st = queryAudioInputStatus()
        let halOk = (st["hal_ok"] as? Bool) ?? true
        let listComplete = (st["list_complete"] as? Bool) ?? true
        if !halOk || !listComplete {
            // HAL unavailable or device enumeration incomplete (e.g. peripheral glitch after wake);
            // keep last trusted snapshot and never emit an incomplete audio_devices_changed event.
            return (false, false)
        }
        let aliveOk = rebindDefaultDeviceAliveListenerOnQueue(forceRebind: forceRebindAlive)
        let key = audioStatusSnapshotKey(st)
        if key != lastSnapshotKey {
            lastSnapshotKey = key
            var ev = st
            ev["event"] = "audio_devices_changed"
            writeJsonLine(ev)
        }
        return (true, aliveOk)
    }

    private func refreshSystemListenerOnQueue(
        selector: AudioObjectPropertySelector,
        block: AudioObjectPropertyListenerBlock?,
        currentlyRegistered: inout Bool
    ) -> Bool {
        guard let blk = block else { return false }
        let sysObj = AudioObjectID(kAudioObjectSystemObject)
        var addr = AudioObjectPropertyAddress(
            mSelector: selector,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        if currentlyRegistered {
            let rmStatus = AudioObjectRemovePropertyListenerBlock(sysObj, &addr, queue, blk)
            if rmStatus == noErr
                || rmStatus == OSStatus(kAudioHardwareBadObjectError)
                || rmStatus == OSStatus(kAudioHardwareUnknownPropertyError) {
                currentlyRegistered = false
            } else {
                // Removal failed transiently; avoid stacking a duplicate listener registration.
                return false
            }
        }
        let addStatus = AudioObjectAddPropertyListenerBlock(sysObj, &addr, queue, blk)
        if addStatus == noErr {
            currentlyRegistered = true
            return true
        }
        return false
    }

    private func performWakeRefreshAttemptOnQueue(gen: UInt64, retryIndex: Int) {
        guard started, gen == wakeRetryGen else { return }
        if wakeNeedsSysDevicesRebind {
            if refreshSystemListenerOnQueue(
                selector: kAudioHardwarePropertyDevices,
                block: sysDevicesBlock,
                currentlyRegistered: &sysDevicesRegistered
            ) {
                wakeNeedsSysDevicesRebind = false
            }
        }
        if wakeNeedsSysDefaultRebind {
            if refreshSystemListenerOnQueue(
                selector: kAudioHardwarePropertyDefaultInputDevice,
                block: sysDefaultBlock,
                currentlyRegistered: &sysDefaultRegistered
            ) {
                wakeNeedsSysDefaultRebind = false
            }
        }
        let (trusted, aliveOk) = emitIfChangedOnQueue(forceRebindAlive: wakeNeedsAliveRebind)
        if trusted && aliveOk {
            wakeNeedsAliveRebind = false
        }
        let needsRetry = wakeNeedsSysDevicesRebind || wakeNeedsSysDefaultRebind || wakeNeedsAliveRebind || !trusted || !aliveOk
        if needsRetry {
            let delays: [TimeInterval] = [1.0, 2.0]
            if retryIndex < delays.count {
                let delay = delays[retryIndex]
                queue.asyncAfter(deadline: .now() + delay) { [weak self] in
                    self?.performWakeRefreshAttemptOnQueue(gen: gen, retryIndex: retryIndex + 1)
                }
            }
        }
    }

    func start() -> [String: Any] {
        return queue.sync {
            let initial = queryAudioInputStatus()
            if started { return initial }
            started = true
            let initialHalOk = (initial["hal_ok"] as? Bool) ?? true
            let initialListComplete = (initial["list_complete"] as? Bool) ?? true
            let initialTrusted = initialHalOk && initialListComplete
            if initialTrusted {
                lastSnapshotKey = audioStatusSnapshotKey(initial)
            } else {
                lastSnapshotKey = ""
            }

            let listener: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
                _ = self?.emitIfChangedOnQueue()
            }
            sysDevicesBlock = listener
            sysDefaultBlock = listener
            devAliveBlock = listener

            let sysObj = AudioObjectID(kAudioObjectSystemObject)
            var devsAddr = AudioObjectPropertyAddress(
                mSelector: kAudioHardwarePropertyDevices,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            sysDevicesRegistered = (AudioObjectAddPropertyListenerBlock(sysObj, &devsAddr, queue, listener) == noErr)

            var defAddr = AudioObjectPropertyAddress(
                mSelector: kAudioHardwarePropertyDefaultInputDevice,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            sysDefaultRegistered = (AudioObjectAddPropertyListenerBlock(sysObj, &defAddr, queue, listener) == noErr)

            let aliveOk = rebindDefaultDeviceAliveListenerOnQueue()
            if !initialTrusted || !sysDevicesRegistered || !sysDefaultRegistered || !aliveOk {
                wakeRetryGen &+= 1
                let gen = wakeRetryGen
                wakeNeedsSysDevicesRebind = !sysDevicesRegistered
                wakeNeedsSysDefaultRebind = !sysDefaultRegistered
                wakeNeedsAliveRebind = !aliveOk
                let delays: [TimeInterval] = [1.0, 2.0]
                queue.asyncAfter(deadline: .now() + delays[0]) { [weak self] in
                    self?.performWakeRefreshAttemptOnQueue(gen: gen, retryIndex: 1)
                }
            }
            return initial
        }
    }

    func refreshAfterWake() {
        queue.async { [weak self] in
            guard let self = self, self.started else { return }
            self.wakeRetryGen &+= 1
            let gen = self.wakeRetryGen
            self.wakeNeedsSysDevicesRebind = true
            self.wakeNeedsSysDefaultRebind = true
            self.wakeNeedsAliveRebind = true
            self.performWakeRefreshAttemptOnQueue(gen: gen, retryIndex: 0)
        }
    }

    func stop() {
        queue.sync {
            if !started { return }
            started = false
            wakeRetryGen &+= 1
            wakeNeedsSysDevicesRebind = false
            wakeNeedsSysDefaultRebind = false
            wakeNeedsAliveRebind = false
            let sysObj = AudioObjectID(kAudioObjectSystemObject)
            if let b1 = sysDevicesBlock {
                var devsAddr = AudioObjectPropertyAddress(
                    mSelector: kAudioHardwarePropertyDevices,
                    mScope: kAudioObjectPropertyScopeGlobal,
                    mElement: kAudioObjectPropertyElementMain
                )
                _ = AudioObjectRemovePropertyListenerBlock(sysObj, &devsAddr, queue, b1)
            }
            if let b2 = sysDefaultBlock {
                var defAddr = AudioObjectPropertyAddress(
                    mSelector: kAudioHardwarePropertyDefaultInputDevice,
                    mScope: kAudioObjectPropertyScopeGlobal,
                    mElement: kAudioObjectPropertyElementMain
                )
                _ = AudioObjectRemovePropertyListenerBlock(sysObj, &defAddr, queue, b2)
            }
            if watchedDefaultDevId != AudioDeviceID(kAudioObjectUnknown), let b3 = devAliveBlock {
                var aliveAddr = AudioObjectPropertyAddress(
                    mSelector: kAudioDevicePropertyDeviceIsAlive,
                    mScope: kAudioObjectPropertyScopeGlobal,
                    mElement: kAudioObjectPropertyElementMain
                )
                _ = AudioObjectRemovePropertyListenerBlock(watchedDefaultDevId, &aliveAddr, queue, b3)
                watchedDefaultDevId = AudioDeviceID(kAudioObjectUnknown)
            }
            sysDevicesRegistered = false
            sysDefaultRegistered = false
            sysDevicesBlock = nil
            sysDefaultBlock = nil
            devAliveBlock = nil
        }
    }
}

func runAudioStatusMode() -> Int32 {
    signal(SIGPIPE, SIG_IGN)
    writeJsonLine(["ok": true, "mode": "audio-status", "audio_status": queryAudioInputStatus()])
    return 0
}
