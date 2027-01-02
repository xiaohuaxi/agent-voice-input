import AppKit
import ApplicationServices
import Foundation

private let stdoutLock = NSLock()

func writeJsonLine(_ dict: [String: Any]) {
    guard JSONSerialization.isValidJSONObject(dict),
          let data = try? JSONSerialization.data(withJSONObject: dict, options: []),
          let str = String(data: data, encoding: .utf8) else { return }
    stdoutLock.lock()
    fputs(str + "\n", stdout); fflush(stdout)
    stdoutLock.unlock()
}

func monotonicMs() -> UInt64 {
    ProcessInfo.processInfo.systemUptime.isFinite ? UInt64(ProcessInfo.processInfo.systemUptime * 1000.0) : 0
}

func postEventsIfWithinDeadline<T>(
    events: [T],
    deadlineMonoMs: UInt64,
    nowMs: () -> UInt64 = monotonicMs,
    postEvent: (T) -> Void
) -> Bool {
    if deadlineMonoMs > 0 && nowMs() >= deadlineMonoMs {
        return false
    }
    for ev in events {
        postEvent(ev)
    }
    return true
}

private func parseOptionalBool(_ raw: Any?) -> Bool? {
    if let b = raw as? Bool { return b }
    if let n = raw as? NSNumber { return n.boolValue }
    return nil
}

private func parseOptionalInt(_ raw: Any?) -> Int? {
    guard let raw = raw else { return nil }
    if let n = raw as? NSNumber, CFGetTypeID(n) == CFBooleanGetTypeID() {
        return nil
    }
    if let i = raw as? Int { return i }
    if let n = raw as? NSNumber { return n.intValue }
    return nil
}

func currentMouseDownCount() -> Int {
    let left = UInt64(CGEventSource.counterForEventType(.combinedSessionState, eventType: .leftMouseDown))
    let right = UInt64(CGEventSource.counterForEventType(.combinedSessionState, eventType: .rightMouseDown))
    return Int(left &+ right)
}

let kVirtualKeyAnsiV: UInt16 = 9

func isPasteShortcutEvent(keyCode: UInt16, modifierFlags: NSEvent.ModifierFlags) -> Bool {
    keyCode == kVirtualKeyAnsiV
        && modifierFlags.intersection([.command, .control, .option]).contains(.command)
}

func buildPasteCmdVReplyPayload(
    seqId: Int,
    ok: Bool,
    posted: Bool,
    clip: Bool?,
    reason: String,
    fgName: String,
    clipSeq: Int?,
    pasteShortcutSeq: Int? = nil,
    consumedFallbackIds: [Int]? = nil
) -> [String: Any] {
    var payload: [String: Any] = [
        "type": "reply", "reply": "paste_cmd_v", "seq_id": seqId, "ok": ok,
        "posted": posted, "reason": reason,
    ]
    if let c = clip { payload["clipboard"] = c }
    if !fgName.isEmpty { payload["fg_process"] = fgName }
    if let seq = clipSeq {
        payload["clipboard_seq"] = seq
        if let pSeq = pasteShortcutSeq {
            payload["paste_shortcut_seq"] = pSeq
        }
    }
    if let consumed = consumedFallbackIds {
        payload["consumed_fallback_ids"] = consumed
    }
    return payload
}

func makePasteCmdVReplyPayload(
    seqId: Int,
    ok: Bool,
    posted: Bool,
    clip: Bool?,
    reason: String,
    fgName: String,
    clipSeq: Int?,
    noFallbackWrite: Bool,
    pasteboardGuard: PasteboardGuard,
    canMonitorPasteShortcut: Bool,
    hasListenEventAccess: () -> Bool = { CGPreflightListenEventAccess() },
    pasteShortcutSeq: Int = 0
) -> [String: Any] {
    let pSeq: Int? = (clipSeq != nil && canMonitorPasteShortcut && hasListenEventAccess()) ? pasteShortcutSeq : nil
    let consumedIds: [Int]? = (!posted && (clip == true || noFallbackWrite)) ? pasteboardGuard.consumedFallbackIdsSnapshot() : nil
    return buildPasteCmdVReplyPayload(
        seqId: seqId,
        ok: ok,
        posted: posted,
        clip: clip,
        reason: reason,
        fgName: fgName,
        clipSeq: clipSeq,
        pasteShortcutSeq: pSeq,
        consumedFallbackIds: consumedIds
    )
}

func checkPastePostEventAccessPreflight(
    seqId: Int,
    pasteText: String?,
    noFallbackWrite: Bool,
    pasteboardGuard: PasteboardGuard,
    canMonitorPasteShortcut: Bool,
    pasteShortcutSeq: Int = 0,
    preflightPostEventAccess: () -> Bool = { CGPreflightPostEventAccess() },
    hasListenEventAccess: () -> Bool = { CGPreflightListenEventAccess() },
    postAccessPrompted: inout Bool,
    requestPostEventAccess: () -> Void = { DispatchQueue.main.async { _ = CGRequestPostEventAccess() } }
) -> [String: Any]? {
    if preflightPostEventAccess() {
        return nil
    }
    if noFallbackWrite {
        return makePasteCmdVReplyPayload(
            seqId: seqId,
            ok: true,
            posted: false,
            clip: false,
            reason: "accessibility_denied",
            fgName: "",
            clipSeq: nil,
            noFallbackWrite: true,
            pasteboardGuard: pasteboardGuard,
            canMonitorPasteShortcut: canMonitorPasteShortcut,
            hasListenEventAccess: hasListenEventAccess,
            pasteShortcutSeq: pasteShortcutSeq
        )
    }
    let payload: [String: Any]
    if let pasteTxt = pasteText {
        let (clipOk, clipSeq) = pasteboardGuard.writePersistentFallback(pasteTxt)
        payload = makePasteCmdVReplyPayload(
            seqId: seqId,
            ok: true,
            posted: false,
            clip: clipOk,
            reason: clipOk ? "accessibility_denied" : "clipboard_failed",
            fgName: "",
            clipSeq: clipSeq,
            noFallbackWrite: false,
            pasteboardGuard: pasteboardGuard,
            canMonitorPasteShortcut: canMonitorPasteShortcut,
            hasListenEventAccess: hasListenEventAccess,
            pasteShortcutSeq: pasteShortcutSeq
        )
    } else {
        payload = makePasteCmdVReplyPayload(
            seqId: seqId,
            ok: true,
            posted: false,
            clip: nil,
            reason: "accessibility_denied",
            fgName: "",
            clipSeq: nil,
            noFallbackWrite: false,
            pasteboardGuard: pasteboardGuard,
            canMonitorPasteShortcut: canMonitorPasteShortcut,
            hasListenEventAccess: hasListenEventAccess,
            pasteShortcutSeq: pasteShortcutSeq
        )
    }
    if !postAccessPrompted {
        postAccessPrompted = true
        requestPostEventAccess()
    }
    return payload
}

func normalizeMacAppProcessName(_ raw: String) -> String {
    let low = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    return low.hasSuffix(".app") ? String(low.dropLast(4)).trimmingCharacters(in: .whitespacesAndNewlines) : low
}

struct PasteFocusExpectation {
    let bundleId: String
    let process: String
    let pid: Int
    let hwnd: Int
    let sessionToken: String
    let title: String

    init(
        bundleId: String = "",
        process: String = "",
        pid: Int = 0,
        hwnd: Int = 0,
        sessionToken: String = "",
        title: String = ""
    ) {
        self.bundleId = bundleId.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        self.process = normalizeMacAppProcessName(process)
        self.pid = max(0, pid)
        self.hwnd = hwnd
        let tok = sessionToken.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        self.sessionToken = tok
        self.title = tok.isEmpty ? title.trimmingCharacters(in: kTitleAsciiWsSet) : ""
    }

    var hasFocusExpectation: Bool { !bundleId.isEmpty || !process.isEmpty || pid > 0 || hwnd > 0 }
    var hasTitleExpectation: Bool { !sessionToken.isEmpty || !title.isEmpty }
}

struct PasteFocusSnapshot {
    let matched: Bool
    let fgName: String
    let pid: Int
    let hwnd: Int
    let multiInstance: Bool

    init(matched: Bool, fgName: String, pid: Int, hwnd: Int, multiInstance: Bool = false) {
        self.matched = matched
        self.fgName = fgName
        self.pid = pid
        self.hwnd = hwnd
        self.multiInstance = multiInstance
    }
}

struct ManagedPasteOptions {
    let noFallbackWrite: Bool
    let requireRestorableSnapshot: Bool
    let clearAfterPasteIfFallbackId: Int
    let expectedKeyDownCount: Int?
    let expectedPasteShortcutSeq: Int?
    let expectedMouseDownCount: Int?

    init(
        noFallbackWrite: Bool = false,
        requireRestorableSnapshot: Bool = false,
        clearAfterPasteIfFallbackId: Int = 0,
        expectedKeyDownCount: Int? = nil,
        expectedPasteShortcutSeq: Int? = nil,
        expectedMouseDownCount: Int? = nil
    ) {
        self.noFallbackWrite = noFallbackWrite
        self.requireRestorableSnapshot = requireRestorableSnapshot
        self.clearAfterPasteIfFallbackId = max(0, clearAfterPasteIfFallbackId)
        self.expectedKeyDownCount = expectedKeyDownCount
        self.expectedPasteShortcutSeq = expectedPasteShortcutSeq
        self.expectedMouseDownCount = expectedMouseDownCount
    }
}

struct ManagedPasteOutcome {
    let posted: Bool
    let clipboard: Bool
    let reason: String
    let fgName: String
    let ok: Bool
    let clipSeq: Int?
}

func evaluatePasteFocusMatch(
    expectation: PasteFocusExpectation,
    curName: String,
    curBundleId: String,
    curPid: Int,
    curHwnd: Int,
    appInstances: Int = 0,
    requireSingleInstance: Bool = false
) -> PasteFocusSnapshot {
    if !expectation.hasFocusExpectation && !expectation.hasTitleExpectation {
        return PasteFocusSnapshot(matched: true, fgName: "", pid: 0, hwnd: 0)
    }
    let curProc = normalizeMacAppProcessName(curName)
    let curBundle = curBundleId.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let strictBundleMismatch = requireSingleInstance && !expectation.bundleId.isEmpty && curBundle != expectation.bundleId
    let appMismatch = strictBundleMismatch
        || (!expectation.bundleId.isEmpty && !curBundle.isEmpty && curBundle != expectation.bundleId)
        || ((expectation.bundleId.isEmpty || curBundle.isEmpty) && !expectation.process.isEmpty && !curProc.isEmpty && curProc != expectation.process)
        || (expectation.hasFocusExpectation && curBundle.isEmpty && curProc.isEmpty)
    let pidMismatch = (expectation.pid > 0 && curPid != expectation.pid)
    let hwndMismatch = (expectation.hwnd > 0 && curHwnd != expectation.hwnd)
    let isMultiInstance = requireSingleInstance && !appMismatch && appInstances > 1
    let singleInstanceMismatch = requireSingleInstance && !appMismatch && appInstances != 1
    return PasteFocusSnapshot(
        matched: !(appMismatch || pidMismatch || hwndMismatch || singleInstanceMismatch),
        fgName: curName,
        pid: curPid,
        hwnd: curHwnd,
        multiInstance: isMultiInstance
    )
}

func executeManagedPasteGate(
    pasteText: String,
    expectation: PasteFocusExpectation,
    deadlineMonoMs: UInt64,
    preChangeCount: Int,
    snap: PasteboardGuard.ClipSnap?,
    probedTitle: String?,
    probedPid: Int,
    probedHwnd: Int,
    pasteboardGuard: PasteboardGuard,
    options: ManagedPasteOptions = ManagedPasteOptions(),
    nowMs: () -> UInt64 = monotonicMs,
    checkFocus: () -> PasteFocusSnapshot,
    isHotkeyOrModifierHeld: () -> Bool,
    isMouseButtonPressed: () -> Bool = { NSEvent.pressedMouseButtons != 0 },
    isKeyCountAvailable: () -> Bool = { true },
    currentPasteShortcutSeq: () -> Int = { 0 },
    currentKeyDownCount: () -> Int = { 0 },
    currentMouseDownCount: () -> Int = { 0 },
    prepareCmdV: () -> (() -> Void)?
) -> ManagedPasteOutcome {
    func failOutcome(_ reason: String, fgName: String) -> ManagedPasteOutcome {
        if options.noFallbackWrite {
            return ManagedPasteOutcome(posted: false, clipboard: false, reason: reason, fgName: fgName, ok: true, clipSeq: nil)
        }
        let (clipOk, clipSeq) = pasteboardGuard.writePersistentFallback(pasteText)
        return ManagedPasteOutcome(posted: false, clipboard: clipOk, reason: clipOk ? reason : "clipboard_failed", fgName: fgName, ok: true, clipSeq: clipSeq)
    }

    // (b) Single pre-write gate on main thread: deadline -> focus -> title -> input/activity -> snapshot
    if nowMs() >= deadlineMonoMs {
        // Snapshot is read-only; pasteboard has NOT been written yet -> report paste_deadline_exceeded.
        return ManagedPasteOutcome(posted: false, clipboard: false, reason: "paste_deadline_exceeded", fgName: "", ok: true, clipSeq: nil)
    }
    let focus = checkFocus()
    if !focus.matched {
        return failOutcome(focus.multiInstance ? "multi_instance" : "focus_changed", fgName: focus.fgName)
    }
    if expectation.hasTitleExpectation {
        let targetShifted = (focus.pid <= 0 || focus.pid != probedPid)
            || (probedHwnd > 0 && focus.hwnd != probedHwnd)
        if targetShifted || !matchesPasteTitleExpectation(
            currentTitle: probedTitle ?? "",
            expectSessionToken: expectation.sessionToken,
            expectTitle: expectation.title
        ) {
            return failOutcome("focus_changed", fgName: focus.fgName)
        }
    }
    if isHotkeyOrModifierHeld() || (options.noFallbackWrite && isMouseButtonPressed()) {
        return failOutcome(options.noFallbackWrite ? "input_held" : "key_held", fgName: focus.fgName)
    }
    if options.expectedPasteShortcutSeq != nil || options.expectedKeyDownCount != nil {
        if !isKeyCountAvailable() {
            return failOutcome("key_count_unavailable", fgName: focus.fgName)
        }
    }
    if let expPasteSeq = options.expectedPasteShortcutSeq, currentPasteShortcutSeq() != expPasteSeq {
        return failOutcome("paste_shortcut_activity", fgName: focus.fgName)
    }
    if let expKeyDown = options.expectedKeyDownCount, currentKeyDownCount() != expKeyDown {
        return failOutcome("key_activity", fgName: focus.fgName)
    }
    if let expMouseDown = options.expectedMouseDownCount, currentMouseDownCount() != expMouseDown {
        return failOutcome("mouse_activity", fgName: focus.fgName)
    }
    // (d) Same window & keys released: if clipboard changed during read, fail closed under noFallbackWrite
    //     or drop snapshot in direct mode (no recapture loop).
    let clipChanged = (pasteboardGuard.currentChangeCount != preChangeCount)
    if options.noFallbackWrite && clipChanged {
        return ManagedPasteOutcome(posted: false, clipboard: false, reason: "clipboard_changed", fgName: focus.fgName, ok: true, clipSeq: nil)
    }
    let effectiveSnap: PasteboardGuard.ClipSnap? = clipChanged ? nil : snap
    if options.requireRestorableSnapshot && !PasteboardGuard.isSnapRestorableForDeferredPaste(effectiveSnap) {
        return failOutcome("unrestorable_snapshot", fgName: focus.fgName)
    }
    guard let postCmdV = prepareCmdV() else {
        return failOutcome("cgevent_failed", fgName: focus.fgName)
    }
    // Atomic main-thread sequence (<1ms, zero async, zero focus re-check):
    // cancel old timer -> write transient text -> record writtenChangeCount -> post Cmd+V ->
    // optional post-paste fallback promotion -> arm 2500ms timer
    let writeResult = pasteboardGuard.writeTransientDetailed(pasteText, snap: effectiveSnap)
    guard writeResult == .ok else {
        let writeReason = (writeResult == .clipboardChanged) ? "clipboard_changed" : "clipboard_failed"
        return ManagedPasteOutcome(posted: false, clipboard: false, reason: writeReason, fgName: focus.fgName, ok: true, clipSeq: nil)
    }
    postCmdV()
    if options.clearAfterPasteIfFallbackId > 0 {
        _ = pasteboardGuard.promotePendingRestoreToClearOnly(options.clearAfterPasteIfFallbackId)
    }
    pasteboardGuard.armPendingRestoreTimer()
    return ManagedPasteOutcome(posted: true, clipboard: true, reason: "ok", fgName: focus.fgName, ok: true, clipSeq: nil)
}

func runManagedPastePipeline(
    pasteText: String,
    expectation: PasteFocusExpectation,
    deadlineMonoMs: UInt64,
    pasteboardGuard: PasteboardGuard,
    options: ManagedPasteOptions = ManagedPasteOptions(),
    nowMs: @escaping () -> UInt64 = monotonicMs,
    checkFocus: @escaping () -> PasteFocusSnapshot,
    isHotkeyOrModifierHeld: @escaping () -> Bool,
    isMouseButtonPressed: @escaping () -> Bool = { NSEvent.pressedMouseButtons != 0 },
    isKeyCountAvailable: @escaping () -> Bool = { true },
    currentPasteShortcutSeq: @escaping () -> Int = { 0 },
    currentKeyDownCount: @escaping () -> Int = { 0 },
    currentMouseDownCount: @escaping () -> Int = { 0 },
    probeAxTitleAsync: @escaping (_ pid: Int, _ budgetMs: UInt64, _ completion: @escaping (String) -> Void) -> Void,
    prepareCmdV: @escaping () -> (() -> Void)?,
    completion: @escaping (ManagedPasteOutcome) -> Void
) {
    if options.noFallbackWrite && pasteboardGuard.restorePending {
        completion(ManagedPasteOutcome(posted: false, clipboard: false, reason: "restore_pending", fgName: "", ok: true, clipSeq: nil))
        return
    }
    // (a) One-shot snapshot via single-slot worker (nil on timeout/error/>10MiB; never retries or refuses)
    pasteboardGuard.captureSnapshotAsync(
        deadlineMonoMs: deadlineMonoMs,
        strict: options.requireRestorableSnapshot
    ) { preChangeCount, snap in
        let finishManagedPaste: (String?, Int, Int) -> Void = { probedTitle, probedPid, probedHwnd in
            let outcome = executeManagedPasteGate(
                pasteText: pasteText,
                expectation: expectation,
                deadlineMonoMs: deadlineMonoMs,
                preChangeCount: preChangeCount,
                snap: snap,
                probedTitle: probedTitle,
                probedPid: probedPid,
                probedHwnd: probedHwnd,
                pasteboardGuard: pasteboardGuard,
                options: options,
                nowMs: nowMs,
                checkFocus: checkFocus,
                isHotkeyOrModifierHeld: isHotkeyOrModifierHeld,
                isMouseButtonPressed: isMouseButtonPressed,
                isKeyCountAvailable: isKeyCountAvailable,
                currentPasteShortcutSeq: currentPasteShortcutSeq,
                currentKeyDownCount: currentKeyDownCount,
                currentMouseDownCount: currentMouseDownCount,
                prepareCmdV: prepareCmdV
            )
            completion(outcome)
        }

        if !expectation.hasTitleExpectation {
            finishManagedPaste(nil, 0, 0)
            return
        }
        let curNow = nowMs()
        if curNow >= deadlineMonoMs {
            completion(ManagedPasteOutcome(posted: false, clipboard: false, reason: "paste_deadline_exceeded", fgName: "", ok: true, clipSeq: nil))
            return
        }
        let preFocus = checkFocus()
        if !preFocus.matched || preFocus.pid <= 0 {
            if options.noFallbackWrite {
                completion(ManagedPasteOutcome(posted: false, clipboard: false, reason: preFocus.multiInstance ? "multi_instance" : "focus_changed", fgName: preFocus.fgName, ok: true, clipSeq: nil))
                return
            }
            let (clipOk, clipSeq) = pasteboardGuard.writePersistentFallback(pasteText)
            completion(ManagedPasteOutcome(posted: false, clipboard: clipOk, reason: clipOk ? "focus_changed" : "clipboard_failed", fgName: preFocus.fgName, ok: true, clipSeq: clipSeq))
            return
        }
        let axBudget = min(UInt64(50), deadlineMonoMs &- curNow)
        let probePid = preFocus.pid
        let probeHwnd = preFocus.hwnd
        probeAxTitleAsync(probePid, axBudget) { curTitle in
            finishManagedPaste(curTitle, probePid, probeHwnd)
        }
    }
}

@main
struct MacShimMain {
    static func main() {
        signal(SIGPIPE, SIG_IGN)
        var (mode, hotkey, triggerMode, tapMaxMs, holdCancelMs, holdHintMs, debounceMs, seconds) = ("bridge", "RControl", "tap_toggle", 500, 800, 250, 180, 10)
        var pasteboardNameArg: String? = nil
        var dumpHudPngDir: String? = nil
        var providerDelayMs = 2000
        var providerText = "stalled_promise_data"
        let args = CommandLine.arguments
        var i = 1
        while i < args.count {
            let arg = args[i].lowercased()
            if arg == "--self-check" || arg == "-self-check" { mode = "self-check"; i += 1; continue }
            if arg == "--audio-status" || arg == "-audio-status" { mode = "audio-status"; i += 1; continue }
            if arg == "--pasteboard-worker" || arg == "-pasteboard-worker" { mode = "pasteboard-worker"; i += 1; continue }
            if arg == "--self-check-promise-provider" { mode = "self-check-promise-provider"; i += 1; continue }
            let nextVal: String? = (i + 1 < args.count) ? args[i + 1] : nil
            switch arg {
            case "--mode", "-mode": if let v = nextVal { mode = v.lowercased(); i += 2 } else { i += 1 }
            case "--hotkey", "-hotkey": if let v = nextVal { hotkey = v; i += 2 } else { i += 1 }
            case "--trigger-mode", "-triggermode": if let v = nextVal { triggerMode = v.lowercased(); i += 2 } else { i += 1 }
            case "--tap-max-ms", "-tapmaxms": if let v = nextVal, let n = Int(v) { tapMaxMs = n; i += 2 } else { i += 1 }
            case "--hold-cancel-ms", "-holdcancelms": if let v = nextVal, let n = Int(v) { holdCancelMs = n; i += 2 } else { i += 1 }
            case "--hold-hint-ms", "-holdhintms": if let v = nextVal, let n = Int(v) { holdHintMs = n; i += 2 } else { i += 1 }
            case "--debounce-ms", "-debouncems": if let v = nextVal, let n = Int(v) { debounceMs = n; i += 2 } else { i += 1 }
            case "--seconds", "-seconds": if let v = nextVal, let n = Int(v) { seconds = max(1, n); i += 2 } else { i += 1 }
            case "--pasteboard-name", "-pasteboardname": if let v = nextVal { pasteboardNameArg = v; i += 2 } else { i += 1 }
            case "--dump-hud-png": if let v = nextVal { dumpHudPngDir = v; i += 2 } else { i += 1 }
            case "--delay-ms": if let v = nextVal, let n = Int(v) { providerDelayMs = max(0, n); i += 2 } else { i += 1 }
            case "--text": if let v = nextVal { providerText = v; i += 2 } else { i += 1 }
            default: i += 1
            }
        }
        if mode == "audio-status" { Foundation.exit(runAudioStatusMode()) }
        if mode == "pasteboard-worker" { Foundation.exit(runPasteboardWorker(pasteboardName: pasteboardNameArg)) }
        if mode == "self-check-promise-provider" {
            Foundation.exit(runSelfCheckPromiseProvider(pasteboardName: pasteboardNameArg ?? "", delayMs: providerDelayMs, text: providerText))
        }
        if mode == "self-check" { Foundation.exit(runSelfCheck(dumpHudPngDir: dumpHudPngDir)) }

        let spec: TargetKeySpec
        do { spec = try resolveTargetKey(hotkey) } catch {
            writeJsonLine(["ok": false, "error": error.localizedDescription])
            Foundation.exit(2)
        }

        let isPtt = (triggerMode == "ptt" || triggerMode == "push_to_talk")
        let isKeyTest = (mode == "key-test")
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)

        let hud = HudPillController(hotkeyLabel: spec.hudLabel, hotkeyLabelEn: spec.hudLabelEn, isPtt: isPtt)
        let audioMonitor = CoreAudioInputMonitor()
        let pasteboardGuard = PasteboardGuard()
        let audioQueryQueue = DispatchQueue(label: "agent_voice_input.audio_query", qos: .userInitiated)
        let windowQueryQueue = DispatchQueue(label: "agent_voice_input.window_query", qos: .userInitiated)
        let eventEmitQueue = DispatchQueue(label: "agent_voice_input.event_emit", qos: .userInitiated)
        var engine = HotkeyEngine(
            spec: spec,
            isPtt: isPtt,
            tapMaxMs: tapMaxMs,
            holdCancelMs: holdCancelMs,
            holdHintMs: holdHintMs,
            debounceMs: debounceMs,
            keyTest: isKeyTest
        )
        var globalMonitor: Any?
        var wakeObserver: NSObjectProtocol?
        var sessionInactiveObservers: [NSObjectProtocol] = []
        var screenLockObserver: NSObjectProtocol?
        var pasteShortcutSeq: Int = 0
        var powerResumeDebouncer = PowerResumeDebouncer()
        var holdHintWorkItem: DispatchWorkItem?
        var holdCancelWorkItem: DispatchWorkItem?

        let cancelHoldWorkItems: () -> Void = {
            holdHintWorkItem?.cancel(); holdHintWorkItem = nil
            holdCancelWorkItem?.cancel(); holdCancelWorkItem = nil
        }

        let cleanupAndExit: (Int32) -> Never = { code in
            DispatchQueue.global().asyncAfter(deadline: .now() + 2.0) { Foundation.exit(code) }
            cancelHoldWorkItems()
            if let wo = wakeObserver { NSWorkspace.shared.notificationCenter.removeObserver(wo); wakeObserver = nil }
            for obs in sessionInactiveObservers { NSWorkspace.shared.notificationCenter.removeObserver(obs) }
            sessionInactiveObservers.removeAll()
            if let sl = screenLockObserver { DistributedNotificationCenter.default().removeObserver(sl); screenLockObserver = nil }
            if let gm = globalMonitor { NSEvent.removeMonitor(gm); globalMonitor = nil }
            pasteboardGuard.flushPendingRestore()
            pasteboardGuard.shutdown()
            audioMonitor.stop()
            hud.close()
            Foundation.exit(code)
        }

        let emitStepEvents: ([EmittedEvent], UInt64) -> Void = { emitted, now in
            if isKeyTest {
                for item in emitted {
                    let kname = KEY_CODE_NAMES[item.vk] ?? String(format: "VK_0x%02X", item.vk)
                    var ktPayload: [String: Any] = ["event": item.kind, "vk": String(format: "0x%02X", item.vk), "key_name": kname, "flags": String(format: "0x%X", item.flags), "is_down": item.isDown, "tainted": item.tainted]
                    if item.kind == "hold_cancel" { ktPayload["hold_ms"] = item.holdMs }
                    writeJsonLine(ktPayload)
                }
                return
            }
            for item in emitted {
                let appSnap = snapshotFrontmostAppBasic()
                let allowAxProbe = shouldProbeAxForEventKind(item.kind)
                let allowDeepProbe = shouldProbeWebAreaForEventKind(item.kind)
                let appInstances = appSnap.pid > 0
                    ? runningInstanceCount(bundleId: appSnap.bundleId, allowProbe: allowAxProbe)
                    : 0
                let pinnedHwnd = queryFrontmostWindowNumber(pid: appSnap.pid)
                eventEmitQueue.async {
                    let meta = queryFrontWindowMetadata(
                        pid: appSnap.pid,
                        bundleId: appSnap.bundleId,
                        pinnedWindowId: pinnedHwnd,
                        allowAxProbe: allowAxProbe,
                        allowDeepWebAreaProbe: allowDeepProbe,
                        appInstances: appInstances
                    )
                    var payload: [String: Any] = ["event": item.kind, "hwnd": meta.hwnd, "process": appSnap.name, "bundle_id": appSnap.bundleId, "pid": appSnap.pid, "app_instances": appInstances, "title": meta.title, "ax_title": meta.axTitle, "document": meta.document, "page_url": meta.pageUrl, "ax_trusted": meta.axTrusted, "ts_ms": now]
                    if item.kind == "hold_cancel" { payload["hold_ms"] = item.holdMs }
                    writeJsonLine(payload)
                }
            }
        }

        let checkOtherNonModDown: () -> Bool = {
            spec.isModifier ? hasAnyNonModifierKeyPhysicallyDown(excluding: spec) : false
        }

        func applyStep(_ step: HotkeyStepResult, now: UInt64) {
            if step.cancelTimers {
                cancelHoldWorkItems()
            }
            if step.armTimers {
                cancelHoldWorkItems()
                let gen = step.timerGen
                if step.hintDelayMs > 0 {
                    let hw = DispatchWorkItem {
                        if engine.holdGen == gen { holdHintWorkItem = nil }
                        let tNow = monotonicMs()
                        let kdCount = CGEventSource.counterForEventType(.combinedSessionState, eventType: .keyDown)
                        let liveFlags = UInt(truncatingIfNeeded: CGEventSource.flagsState(.combinedSessionState).rawValue)
                        let hStep = engine.onHoldHintTimeout(
                            gen: gen,
                            nowMs: tNow,
                            keyDownCounter: kdCount,
                            rawFlags: liveFlags,
                            isKeyPhysicallyDown: { CGEventSource.keyState(.combinedSessionState, key: CGKeyCode($0)) },
                            hasOtherNonModifierKeyDown: checkOtherNonModDown
                        )
                        applyStep(hStep, now: tNow)
                    }
                    holdHintWorkItem = hw
                    DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(step.hintDelayMs), execute: hw)
                }
                if step.cancelDelayMs > 0 {
                    let cw = DispatchWorkItem {
                        if engine.holdGen == gen { holdCancelWorkItem = nil }
                        let tNow = monotonicMs()
                        let kdCount = CGEventSource.counterForEventType(.combinedSessionState, eventType: .keyDown)
                        let liveFlags = UInt(truncatingIfNeeded: CGEventSource.flagsState(.combinedSessionState).rawValue)
                        let cStep = engine.onHoldCancelTimeout(
                            gen: gen,
                            nowMs: tNow,
                            keyDownCounter: kdCount,
                            rawFlags: liveFlags,
                            isKeyPhysicallyDown: { CGEventSource.keyState(.combinedSessionState, key: CGKeyCode($0)) },
                            hasOtherNonModifierKeyDown: checkOtherNonModDown
                        )
                        applyStep(cStep, now: tNow)
                    }
                    holdCancelWorkItem = cw
                    DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(step.cancelDelayMs), execute: cw)
                }
            }
            if !isKeyTest {
                if step.clearHoldPreview {
                    hud.setHoldCancelPreview(false)
                } else if step.showHoldPreview {
                    hud.setHoldCancelPreview(true)
                } else if step.armPreviewSafetyClear {
                    hud.scheduleHoldPreviewSafetyClear(delayMs: 400)
                }
            }
            if !step.events.isEmpty {
                emitStepEvents(step.events, now)
            }
        }

        signal(SIGINT, SIG_IGN); signal(SIGTERM, SIG_IGN)
        let sigIntSrc = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
        sigIntSrc.setEventHandler { cleanupAndExit(0) }; sigIntSrc.resume()
        let sigTermSrc = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
        sigTermSrc.setEventHandler { cleanupAndExit(0) }; sigTermSrc.resume()

        let canMonitorPasteShortcut = CGPreflightListenEventAccess()
        let hasListenAccess = CGPreflightListenEventAccess() || AXIsProcessTrusted()
        let listenMask: NSEvent.EventTypeMask = (!spec.isModifier || isKeyTest || hasListenAccess)
            ? [.flagsChanged, .keyDown, .keyUp]
            : [.flagsChanged]

        globalMonitor = NSEvent.addGlobalMonitorForEvents(matching: listenMask) { ev in
            if ev.cgEvent?.getIntegerValueField(.eventSourceUserData) == AVI_INJECT_TAG { return }
            let rawKind: RawEventKind
            switch ev.type {
            case .flagsChanged: rawKind = .flagsChanged
            case .keyDown: rawKind = .keyDown
            case .keyUp: rawKind = .keyUp
            default: return
            }
            if !isKeyTest && canMonitorPasteShortcut && rawKind == .keyDown
                && isPasteShortcutEvent(keyCode: ev.keyCode, modifierFlags: ev.modifierFlags) {
                pasteShortcutSeq &+= 1
                pasteboardGuard.recordPhysicalPasteShortcut()
            }
            if isKeyTest && rawKind == .keyDown && ev.keyCode == 0x35 { cleanupAndExit(0) }

            let now = monotonicMs()
            if isStaleKeyEventTimestamp(ev.timestamp, systemUptime: ProcessInfo.processInfo.systemUptime) {
                let staleReset = engine.resetForStaleEvent()
                applyStep(staleReset, now: now)
                return
            }
            let kdCount = CGEventSource.counterForEventType(.combinedSessionState, eventType: .keyDown)
            let step = engine.handleEventStep(
                kind: rawKind,
                keyCode: ev.keyCode,
                rawFlags: ev.modifierFlags.rawValue,
                isARepeat: (rawKind == .keyDown) ? ev.isARepeat : false,
                nowMs: now,
                keyDownCounter: kdCount,
                isKeyPhysicallyDown: { CGEventSource.keyState(.combinedSessionState, key: CGKeyCode($0)) },
                hasOtherNonModifierKeyDown: checkOtherNonModDown
            )
            applyStep(step, now: now)
        }

        if isKeyTest {
            writeJsonLine(["event": "key_test_ready", "hotkey": hotkey, "target_vk": String(format: "0x%02X", spec.primaryKeyCode), "mode": triggerMode, "seconds": seconds, "tap_max_ms": tapMaxMs, "hold_cancel_ms": holdCancelMs, "hold_hint_ms": holdHintMs, "listen_access": hasListenAccess])
            DispatchQueue.main.asyncAfter(deadline: .now() + .seconds(seconds)) { cleanupAndExit(0) }
            app.run(); cleanupAndExit(0)
        }

        let initialAudioStatus = audioMonitor.start()
        wakeObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didWakeNotification,
            object: nil,
            queue: .main
        ) { _ in
            let now = monotonicMs()
            guard powerResumeDebouncer.shouldEmit(nowMs: now) else { return }
            let resetStep = engine.resetForPowerResume()
            applyStep(resetStep, now: now)
            audioMonitor.refreshAfterWake()
            eventEmitQueue.async {
                writeJsonLine(["event": "power_resume", "ts_ms": now])
            }
        }
        for notifName in [NSWorkspace.willSleepNotification, NSWorkspace.screensDidSleepNotification, NSWorkspace.sessionDidResignActiveNotification] {
            sessionInactiveObservers.append(NSWorkspace.shared.notificationCenter.addObserver(forName: notifName, object: nil, queue: .main) { _ in
                let now = monotonicMs()
                eventEmitQueue.async { writeJsonLine(["event": "session_inactive", "ts_ms": now]) }
            })
        }
        screenLockObserver = DistributedNotificationCenter.default().addObserver(
            forName: Notification.Name("com.apple.screenIsLocked"),
            object: nil,
            queue: .main
        ) { _ in
            let now = monotonicMs()
            eventEmitQueue.async { writeJsonLine(["event": "session_inactive", "ts_ms": now]) }
        }
        var postAccessPrompted = false
        var pasteInFlight = false
        var pendingPasteJobs: [() -> Void] = []
        var runNextPasteJob: (() -> Void)!
        runNextPasteJob = {
            guard !pasteInFlight, !pendingPasteJobs.isEmpty else { return }
            pasteInFlight = true
            let job = pendingPasteJobs.removeFirst()
            job()
        }
        let finishCurrentPasteJob: () -> Void = {
            pasteInFlight = false
            runNextPasteJob()
        }

        let isHotkeyOrModifierHeld: () -> Bool = {
            let modFlags = CGEventSource.flagsState(.combinedSessionState)
            let blockingMods: CGEventFlags = [.maskShift, .maskControl, .maskAlternate, .maskCommand]
            let fnHeld = (spec.highFlag == FLAG_FUNCTION) && modFlags.contains(.maskSecondaryFn)
            let nonModHeld = !spec.isModifier && (
                CGEventSource.keyState(.combinedSessionState, key: CGKeyCode(spec.primaryKeyCode))
                || spec.altKeyCodes.contains(where: { CGEventSource.keyState(.combinedSessionState, key: CGKeyCode($0)) })
            )
            return engine.targetDown || !modFlags.intersection(blockingMods).isEmpty || fnHeld || nonModHeld
        }

        let stdinThread = Thread {
            while true {
                let keepReading = autoreleasepool { () -> Bool in
                    guard let rawLine = readLine(strippingNewline: true) else {
                        return false
                    }
                    let trimmed = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
                    if trimmed.isEmpty { return true }
                    let enqueuedMs = monotonicMs()
                    guard let data = trimmed.data(using: .utf8),
                          let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { return true }
                    let op = (obj["cmd"] as? String) ?? "unknown"
                    let seqId = (obj["seq_id"] as? Int) ?? ((obj["seq_id"] as? NSNumber)?.intValue ?? 0)
                    switch op {
                    case "ping":
                        audioQueryQueue.async {
                            writeJsonLine(["type": "reply", "reply": "ping", "seq_id": seqId, "ok": true, "ax_trusted": AXIsProcessTrusted(), "listen_event_access": CGPreflightListenEventAccess(), "audio_status": queryAudioInputStatus()])
                        }
                        return true
                    case "audio_status":
                        audioQueryQueue.async {
                            writeJsonLine(["type": "reply", "reply": "audio_status", "seq_id": seqId, "ok": true, "audio_status": queryAudioInputStatus()])
                        }
                        return true
                    default:
                        break
                    }
                    DispatchQueue.main.async {
                        switch op {
                        case "fg_window":
                            let appSnap = snapshotFrontmostAppBasic()
                            let appInstances = appSnap.pid > 0 ? runningInstanceCount(bundleId: appSnap.bundleId) : 0
                            let pinnedHwnd = queryFrontmostWindowNumber(pid: appSnap.pid)
                            windowQueryQueue.async {
                                let meta = queryFrontWindowMetadata(
                                    pid: appSnap.pid,
                                    bundleId: appSnap.bundleId,
                                    pinnedWindowId: pinnedHwnd,
                                    allowAxProbe: true,
                                    allowDeepWebAreaProbe: true,
                                    appInstances: appInstances
                                )
                                writeJsonLine(["type": "reply", "reply": "fg_window", "seq_id": seqId, "ok": true, "hwnd": meta.hwnd, "process": appSnap.name, "bundle_id": appSnap.bundleId, "pid": appSnap.pid, "app_instances": appInstances, "title": meta.title, "ax_title": meta.axTitle, "document": meta.document, "page_url": meta.pageUrl, "ax_trusted": meta.axTrusted])
                            }
                        case "key_state":
                            let held = isHotkeyOrModifierHeld()
                            let immediate = parseOptionalBool(obj["immediate"]) ?? false
                            let replyPayload: [String: Any] = ["type": "reply", "reply": "key_state", "seq_id": seqId, "ok": true, "hotkey_held": held]
                            if immediate {
                                writeJsonLine(replyPayload)
                            } else {
                                eventEmitQueue.async {
                                    writeJsonLine(replyPayload)
                                }
                            }
                        case "deferred_probe":
                            var wantBundles: [String] = []
                            if let arr = obj["want_bundle_ids"] as? [Any] {
                                for raw in arr {
                                    if let s = raw as? String, !s.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                                        wantBundles.append(s)
                                    }
                                }
                            }
                            if let singleBundle = obj["want_bundle_id"] as? String, !singleBundle.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                                wantBundles.append(singleBundle)
                            }
                            var wantTitleHwnds: [Int] = []
                            if let arr = obj["want_title_for_hwnds"] as? [Any] {
                                for raw in arr {
                                    if let n = raw as? Int, n > 0 {
                                        wantTitleHwnds.append(n)
                                    } else if let n = (raw as? NSNumber)?.intValue, n > 0 {
                                        wantTitleHwnds.append(n)
                                    }
                                }
                            }
                            let singleTitleHwnd = (obj["want_title_for_hwnd"] as? Int) ?? ((obj["want_title_for_hwnd"] as? NSNumber)?.intValue ?? 0)
                            if singleTitleHwnd > 0 {
                                wantTitleHwnds.append(singleTitleHwnd)
                            }
                            let frontmost = NSWorkspace.shared.frontmostApplication
                            let bundleId = (frontmost?.bundleIdentifier ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                            let appPid = Int(frontmost?.processIdentifier ?? 0)
                            let appInstances = appPid > 0 ? runningInstanceCount(bundleId: bundleId) : 0
                            let hwnd = (appPid > 0 && shouldQueryDeferredHwnd(wantBundleIds: wantBundles, currentBundleId: bundleId)) ? queryFrontmostWindowNumber(pid: appPid) : 0
                            let mods: CGEventFlags = [.maskShift, .maskControl, .maskAlternate, .maskCommand]
                            let clipSeq = pasteboardGuard.currentChangeCount
                            let currentFallbackId = pasteboardGuard.activeFallbackId
                            let consumedIds = pasteboardGuard.consumedFallbackIdsSnapshot()
                            let restorePending = pasteboardGuard.restorePending
                            let mouseDown = NSEvent.pressedMouseButtons != 0
                            let modsDown = !CGEventSource.flagsState(.combinedSessionState).intersection(mods).isEmpty
                            let keyCountAvailable = canMonitorPasteShortcut && CGPreflightListenEventAccess()
                            let keyDownCount = Int(CGEventSource.counterForEventType(.combinedSessionState, eventType: .keyDown))
                            let mouseDownCount = currentMouseDownCount()
                            let pasteSeq = keyCountAvailable ? pasteShortcutSeq : 0
                            let needAxTitle = (appPid > 0 && shouldProbeDeferredTitle(wantTitleForHwnds: wantTitleHwnds, currentHwnd: hwnd))
                            let sendReply: (String) -> Void = { title in
                                writeJsonLine([
                                    "type": "reply", "reply": "deferred_probe", "seq_id": seqId, "ok": true,
                                    "bundle_id": bundleId, "app_pid": appPid, "app_instances": appInstances,
                                    "hwnd": hwnd, "title": title,
                                    "clipboard_seq": clipSeq,
                                    "current_fallback_id": currentFallbackId,
                                    "consumed_fallback_ids": consumedIds,
                                    "restore_pending": restorePending,
                                    "mouse_buttons_down": mouseDown,
                                    "modifiers_down": modsDown,
                                    "key_down_count": keyDownCount,
                                    "mouse_down_count": mouseDownCount,
                                    "key_count_available": keyCountAvailable,
                                    "paste_shortcut_seq": pasteSeq,
                                ])
                            }
                            if needAxTitle {
                                windowQueryQueue.async {
                                    let title = queryWindowAxTitleFast(pid: appPid, budgetMs: 50)
                                    sendReply(title)
                                }
                            } else {
                                sendReply("")
                            }
                        case "clear_clip_if_fallback_id":
                            let fbId = (obj["fallback_id"] as? Int) ?? ((obj["fallback_id"] as? NSNumber)?.intValue ?? 0)
                            let cleared = pasteboardGuard.clearIfFallbackIdMatches(fbId)
                            writeJsonLine(["type": "reply", "reply": "clear_clip_if_fallback_id", "seq_id": seqId, "ok": true, "cleared": cleared])
                        case "paste_cmd_v":
                            let pasteTextOpt = obj["text"] as? String
                            let forceClipboardOnly = parseOptionalBool(obj["force_clipboard_only"]) ?? false
                            let noFallbackWrite = parseOptionalBool(obj["no_fallback_write"]) ?? false
                            let requireRestorableSnapshot = parseOptionalBool(obj["require_restorable_snapshot"]) ?? false
                            let clearAfterPasteIfFallbackId = parseOptionalInt(obj["clear_after_paste_if_fallback_id"]) ?? 0
                            let expKeyDownCount = parseOptionalInt(obj["expected_key_down_count"])
                            let expPasteShortcutSeq = parseOptionalInt(obj["expected_paste_shortcut_seq"])
                            let expMouseDownCount = parseOptionalInt(obj["expected_mouse_down_count"])
                            let reqDeadlineMs = parseOptionalInt(obj["deadline_ms"]) ?? 0
                            let effectiveBudgetMs: UInt64 = (reqDeadlineMs > 0) ? UInt64(min(reqDeadlineMs, 10_000)) : 2800
                            let pasteDeadlineMs: UInt64 = enqueuedMs &+ effectiveBudgetMs
                            let pasteExpectation = PasteFocusExpectation(
                                bundleId: (obj["expect_bundle_id"] as? String) ?? "",
                                process: (obj["expect_process"] as? String) ?? "",
                                pid: parseOptionalInt(obj["expect_pid"]) ?? 0,
                                hwnd: parseOptionalInt(obj["expect_hwnd"]) ?? 0,
                                sessionToken: (obj["expect_session_token"] as? String) ?? "",
                                title: (obj["expect_title"] as? String) ?? ""
                            )
                            let pasteOptions = ManagedPasteOptions(
                                noFallbackWrite: noFallbackWrite,
                                requireRestorableSnapshot: requireRestorableSnapshot,
                                clearAfterPasteIfFallbackId: clearAfterPasteIfFallbackId,
                                expectedKeyDownCount: expKeyDownCount,
                                expectedPasteShortcutSeq: expPasteShortcutSeq,
                                expectedMouseDownCount: expMouseDownCount
                            )
                            let expHwnd = pasteExpectation.hwnd
                            let expSessionToken = pasteExpectation.sessionToken
                            let expTitle = pasteExpectation.title
                            let hasTitleExpectation = pasteExpectation.hasTitleExpectation
                            let hasFocusExpectation = pasteExpectation.hasFocusExpectation

                            let pasteJob: () -> Void = {
                                var jobDone = false
                                let completeJob: () -> Void = {
                                    guard !jobDone else { return }
                                    jobDone = true
                                    finishCurrentPasteJob()
                                }
                                let replyPaste: (Bool, Bool?, String, String, Bool, Int?) -> Void = { posted, clip, reason, fgName, ok, clipSeq in
                                    writeJsonLine(makePasteCmdVReplyPayload(
                                        seqId: seqId,
                                        ok: ok,
                                        posted: posted,
                                        clip: clip,
                                        reason: reason,
                                        fgName: fgName,
                                        clipSeq: clipSeq,
                                        noFallbackWrite: noFallbackWrite,
                                        pasteboardGuard: pasteboardGuard,
                                        canMonitorPasteShortcut: canMonitorPasteShortcut,
                                        pasteShortcutSeq: pasteShortcutSeq
                                    ))
                                    completeJob()
                                }
                                let checkFocus: () -> PasteFocusSnapshot = {
                                    if !hasFocusExpectation && !hasTitleExpectation {
                                        return PasteFocusSnapshot(matched: true, fgName: "", pid: 0, hwnd: 0)
                                    }
                                    guard let curApp = NSWorkspace.shared.frontmostApplication else {
                                        return PasteFocusSnapshot(matched: false, fgName: "", pid: 0, hwnd: 0)
                                    }
                                    let curName = curApp.localizedName ?? curApp.bundleURL?.deletingPathExtension().lastPathComponent ?? ""
                                    let curBundle = curApp.bundleIdentifier ?? ""
                                    let curPid = Int(curApp.processIdentifier)
                                    let needHwnd = (expHwnd > 0 || hasTitleExpectation) && curPid > 0
                                    let curHwnd = needHwnd ? queryFrontmostWindowNumber(pid: curPid) : 0
                                    let requireSingleInst = noFallbackWrite
                                        && !pasteExpectation.bundleId.isEmpty
                                        && canonicalInstanceCountedBundleId(pasteExpectation.bundleId) != nil
                                    let appInstances = (requireSingleInst && curPid > 0) ? runningInstanceCount(bundleId: curBundle) : 0
                                    return evaluatePasteFocusMatch(
                                        expectation: pasteExpectation,
                                        curName: curName,
                                        curBundleId: curBundle,
                                        curPid: curPid,
                                        curHwnd: curHwnd,
                                        appInstances: appInstances,
                                        requireSingleInstance: requireSingleInst
                                    )
                                }
                                let buildCmdVEvents: () -> [CGEvent]? = {
                                    guard let src = CGEventSource(stateID: .privateState) else { return nil }
                                    let steps: [(CGKeyCode, Bool, CGEventFlags)] = [
                                        (0x37, true, .maskCommand),
                                        (0x09, true, .maskCommand),
                                        (0x09, false, .maskCommand),
                                        (0x37, false, []),
                                    ]
                                    var events: [CGEvent] = []
                                    events.reserveCapacity(steps.count)
                                    for (kc, isDown, fl) in steps {
                                        guard let ev = CGEvent(keyboardEventSource: src, virtualKey: kc, keyDown: isDown) else {
                                            return nil
                                        }
                                        ev.flags = fl
                                        ev.setIntegerValueField(.eventSourceUserData, value: AVI_INJECT_TAG)
                                        events.append(ev)
                                    }
                                    return events
                                }

                                if noFallbackWrite && (forceClipboardOnly || pasteTextOpt == nil) {
                                    replyPaste(false, false, "invalid_request", "", false, nil)
                                    return
                                }
                                // Fast-path: force_clipboard_only persists text on main thread without worker snapshot, focus, or AX checks,
                                // while still honoring pasteDeadlineMs so an expired request never clobbers a newer user copy.
                                if forceClipboardOnly, let pasteTxt = pasteTextOpt {
                                    let (clipOk, clipReason, clipSeq) = pasteboardGuard.writePersistentFallbackIfWithinDeadline(
                                        pasteTxt,
                                        deadlineMonoMs: pasteDeadlineMs
                                    )
                                    replyPaste(false, clipOk, clipReason, "", true, clipSeq)
                                    return
                                }
                                if monotonicMs() >= pasteDeadlineMs {
                                    // Expired before writing pasteboard or posting Cmd+V: safe for Python to persist clipboard fallback.
                                    replyPaste(false, pasteTextOpt != nil ? false : nil, "paste_deadline_exceeded", "", true, nil)
                                    return
                                }
                                if let deniedPayload = checkPastePostEventAccessPreflight(
                                    seqId: seqId,
                                    pasteText: pasteTextOpt,
                                    noFallbackWrite: noFallbackWrite,
                                    pasteboardGuard: pasteboardGuard,
                                    canMonitorPasteShortcut: canMonitorPasteShortcut,
                                    pasteShortcutSeq: pasteShortcutSeq,
                                    postAccessPrompted: &postAccessPrompted
                                ) {
                                    writeJsonLine(deniedPayload)
                                    completeJob()
                                    return
                                }
                                // Legacy Cmd+V only mode (no managed clipboard text)
                                guard let pasteTxt = pasteTextOpt else {
                                    let finishLegacyPaste: (String?, Int, Int) -> Void = { probedTitle, probedPid, probedHwnd in
                                        if monotonicMs() >= pasteDeadlineMs {
                                            replyPaste(false, nil, "paste_deadline_exceeded", "", true, nil)
                                            return
                                        }
                                        if isHotkeyOrModifierHeld() {
                                            replyPaste(false, nil, "key_held", "", false, nil)
                                            return
                                        }
                                        let focus = checkFocus()
                                        if !focus.matched {
                                            replyPaste(false, nil, "focus_changed", focus.fgName, true, nil)
                                            return
                                        }
                                        if hasTitleExpectation {
                                            let targetShifted = (focus.pid <= 0 || focus.pid != probedPid)
                                                || (probedHwnd > 0 && focus.hwnd != probedHwnd)
                                            if targetShifted || !matchesPasteTitleExpectation(
                                                currentTitle: probedTitle ?? "",
                                                expectSessionToken: expSessionToken,
                                                expectTitle: expTitle
                                            ) {
                                                replyPaste(false, nil, "focus_changed", focus.fgName, true, nil)
                                                return
                                            }
                                        }
                                        guard let events = buildCmdVEvents() else {
                                            replyPaste(false, nil, "cgevent_failed", focus.fgName, true, nil)
                                            return
                                        }
                                        let postedOk = postEventsIfWithinDeadline(events: events, deadlineMonoMs: pasteDeadlineMs) { ev in
                                            ev.post(tap: .cghidEventTap)
                                        }
                                        replyPaste(postedOk, nil, postedOk ? "ok" : "paste_deadline_exceeded", focus.fgName, true, nil)
                                    }
                                    if !hasTitleExpectation {
                                        finishLegacyPaste(nil, 0, 0)
                                        return
                                    }
                                    if isHotkeyOrModifierHeld() {
                                        replyPaste(false, nil, "key_held", "", false, nil)
                                        return
                                    }
                                    let preFocus = checkFocus()
                                    if !preFocus.matched || preFocus.pid <= 0 {
                                        replyPaste(false, nil, "focus_changed", preFocus.fgName, true, nil)
                                        return
                                    }
                                    let nowMs = monotonicMs()
                                    if nowMs >= pasteDeadlineMs {
                                        replyPaste(false, nil, "paste_deadline_exceeded", "", true, nil)
                                        return
                                    }
                                    let axBudget = min(UInt64(50), pasteDeadlineMs &- nowMs)
                                    let probePid = preFocus.pid
                                    let probeHwnd = preFocus.hwnd
                                    windowQueryQueue.async {
                                        let curTitle = queryWindowAxTitleFast(pid: probePid, budgetMs: axBudget)
                                        DispatchQueue.main.async {
                                            finishLegacyPaste(curTitle, probePid, probeHwnd)
                                        }
                                    }
                                    return
                                }

                                runManagedPastePipeline(
                                    pasteText: pasteTxt,
                                    expectation: pasteExpectation,
                                    deadlineMonoMs: pasteDeadlineMs,
                                    pasteboardGuard: pasteboardGuard,
                                    options: pasteOptions,
                                    checkFocus: checkFocus,
                                    isHotkeyOrModifierHeld: isHotkeyOrModifierHeld,
                                    isMouseButtonPressed: { NSEvent.pressedMouseButtons != 0 },
                                    isKeyCountAvailable: { canMonitorPasteShortcut && CGPreflightListenEventAccess() },
                                    currentPasteShortcutSeq: { pasteShortcutSeq },
                                    currentKeyDownCount: { Int(CGEventSource.counterForEventType(.combinedSessionState, eventType: .keyDown)) },
                                    currentMouseDownCount: currentMouseDownCount,
                                    probeAxTitleAsync: { probePid, axBudget, done in
                                        windowQueryQueue.async {
                                            let curTitle = queryWindowAxTitleFast(pid: probePid, budgetMs: axBudget)
                                            DispatchQueue.main.async {
                                                done(curTitle)
                                            }
                                        }
                                    },
                                    prepareCmdV: {
                                        guard let events = buildCmdVEvents() else { return nil }
                                        return {
                                            for ev in events {
                                                ev.post(tap: .cghidEventTap)
                                            }
                                        }
                                    },
                                    completion: { outcome in
                                        replyPaste(
                                            outcome.posted,
                                            outcome.clipboard,
                                            outcome.reason,
                                            outcome.fgName,
                                            outcome.ok,
                                            outcome.clipSeq
                                        )
                                    }
                                )
                            }
                            pendingPasteJobs.append(pasteJob)
                            runNextPasteJob()
                        case "hud":
                            let dms = (obj["duration_ms"] as? Int) ?? ((obj["duration_ms"] as? NSNumber)?.intValue ?? 0)
                            let maxDur = (obj["max_duration_sec"] as? Int) ?? ((obj["max_duration_sec"] as? NSNumber)?.intValue ?? 0)
                            let warnRem = (obj["warn_remain_sec"] as? Int) ?? ((obj["warn_remain_sec"] as? NSNumber)?.intValue ?? 0)
                            let bgCount = (obj["bg_count"] as? Int) ?? ((obj["bg_count"] as? NSNumber)?.intValue ?? 0)
                            let pos = (obj["position"] as? String) ?? "bottom"
                            let layer = (obj["layer"] as? String) ?? ""
                            let clearMain = parseOptionalBool(obj["clear_main"])
                            let clearToast = parseOptionalBool(obj["clear_toast"])
                            hud.update(
                                state: (obj["state"] as? String) ?? "",
                                customText: (obj["text"] as? String) ?? "",
                                durationMs: dms,
                                position: pos,
                                maxDurationSec: maxDur,
                                warnRemainSec: warnRem,
                                layer: layer,
                                clearMain: clearMain,
                                clearToast: clearToast,
                                bgCount: bgCount,
                                preserveHoldPreview: engine.holdHintShown && !engine.holdFired
                            )
                            writeJsonLine(["type": "reply", "reply": "hud", "seq_id": seqId, "ok": true])
                        case "hud_level":
                            let lvl = (obj["level"] as? Double) ?? ((obj["level"] as? NSNumber)?.doubleValue ?? 0.0)
                            hud.updateAudioLevel(CGFloat(lvl))
                            if seqId > 0 {
                                writeJsonLine(["type": "reply", "reply": "hud_level", "seq_id": seqId, "ok": true])
                            }
                        case "quit":
                            cleanupAndExit(0)
                        default:
                            writeJsonLine(["type": "reply", "reply": op, "seq_id": seqId, "ok": false, "error": "unknown_cmd:\(op)"])
                        }
                    }
                    return true
                }
                if !keepReading { break }
            }
            DispatchQueue.main.async { cleanupAndExit(0) }
            DispatchQueue.global().asyncAfter(deadline: .now() + 2.0) { Foundation.exit(0) }
        }
        stdinThread.name = "mac-shim-stdin"
        stdinThread.start()

        writeJsonLine(["event": "ready", "target_vk": String(format: "0x%02X", spec.primaryKeyCode), "mode": triggerMode, "listen_access": hasListenAccess, "ui_culture": hostUiCulture(), "caps": ["paste_clip", "key_state_immediate", "deferred_paste", "deferred_paste_clip"], "audio_status": initialAudioStatus])
        app.run(); cleanupAndExit(0)
    }
}
