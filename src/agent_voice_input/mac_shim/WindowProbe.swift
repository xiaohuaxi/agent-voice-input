import AppKit
import ApplicationServices
import Foundation

struct CgWindowCandidate {
    let ownerPid: Int
    let layer: Int
    let alpha: Double
    let bounds: CGRect
    let windowNumber: Int
}

let kPrimaryWindowMinSide: CGFloat = 40.0
let kPrimaryWindowMinArea: CGFloat = 10_000.0

private func isValidWindowBounds(_ r: CGRect) -> Bool {
    // Use raw size components rather than CGRect.width/height (CGRectGetWidth normalizes negatives via abs).
    let w = r.size.width
    let h = r.size.height
    return r.origin.x.isFinite && r.origin.y.isFinite
        && w.isFinite && h.isFinite
        && w > 0.0 && h > 0.0
        && (w * h).isFinite
}

func isPrimaryWindowBounds(_ r: CGRect) -> Bool {
    guard isValidWindowBounds(r) else { return false }
    let w = r.size.width
    let h = r.size.height
    return min(w, h) >= kPrimaryWindowMinSide && (w * h) >= kPrimaryWindowMinArea
}

func selectFrontmostWindowCgMatch(
    from candidates: [CgWindowCandidate],
    ownerPid: Int,
    minLayer: Int = Int(CGWindowLevelForKey(.normalWindow)),
    maxLayer: Int = Int(CGWindowLevelForKey(.floatingWindow)),
    allowSmallFallback: Bool = false
) -> (windowId: Int, frame: CGRect)? {
    guard ownerPid > 0 else { return nil }
    var bestFallback: (windowId: Int, frame: CGRect, area: CGFloat)? = nil
    for win in candidates {
        if win.ownerPid != ownerPid { continue }
        if win.windowNumber <= 0 { continue }
        if win.layer < minLayer || win.layer > maxLayer { continue }
        if !win.alpha.isFinite || win.alpha <= 0.01 { continue }
        let r = win.bounds
        guard isValidWindowBounds(r) else { continue }
        if isPrimaryWindowBounds(r) {
            return (win.windowNumber, r)
        }
        if allowSmallFallback {
            let area = r.size.width * r.size.height
            if bestFallback == nil || area > bestFallback!.area {
                bestFallback = (win.windowNumber, r, area)
            }
        }
    }
    if let fb = bestFallback {
        return (fb.windowId, fb.frame)
    }
    return nil
}

func selectFrontmostWindowNumber(from candidates: [CgWindowCandidate], ownerPid: Int) -> Int {
    let normalLayer = Int(CGWindowLevelForKey(.normalWindow))
    return selectFrontmostWindowCgMatch(
        from: candidates,
        ownerPid: ownerPid,
        minLayer: normalLayer,
        maxLayer: normalLayer,
        allowSmallFallback: true
    )?.windowId ?? 0
}

private func collectCgWindowCandidates(
    forPid pid: Int,
    minLayer: Int,
    maxLayer: Int
) -> [CgWindowCandidate] {
    guard pid > 0 else { return [] }
    guard let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
        return []
    }
    var candidates: [CgWindowCandidate] = []
    for entry in list {
        let ownerPid = (entry[kCGWindowOwnerPID as String] as? Int) ?? ((entry[kCGWindowOwnerPID as String] as? NSNumber)?.intValue ?? 0)
        if ownerPid != pid { continue }
        let layer = (entry[kCGWindowLayer as String] as? Int) ?? ((entry[kCGWindowLayer as String] as? NSNumber)?.intValue ?? -1)
        if layer < minLayer || layer > maxLayer { continue }
        let winNum = (entry[kCGWindowNumber as String] as? Int) ?? ((entry[kCGWindowNumber as String] as? NSNumber)?.intValue ?? 0)
        let alpha = (entry[kCGWindowAlpha as String] as? Double) ?? ((entry[kCGWindowAlpha as String] as? NSNumber)?.doubleValue ?? 1.0)
        if let boundsDict = entry[kCGWindowBounds as String] as? NSDictionary,
           let cgRect = CGRect(dictionaryRepresentation: boundsDict as CFDictionary) {
            candidates.append(CgWindowCandidate(ownerPid: ownerPid, layer: layer, alpha: alpha, bounds: cgRect, windowNumber: winNum))
        }
    }
    return candidates
}

func queryFrontmostWindowNumber(pid: Int) -> Int {
    guard pid > 0 else { return 0 }
    let normalLayer = Int(CGWindowLevelForKey(.normalWindow))
    let candidates = collectCgWindowCandidates(forPid: pid, minLayer: normalLayer, maxLayer: normalLayer)
    return selectFrontmostWindowNumber(from: candidates, ownerPid: pid)
}

private let kMaxWebAreaFieldLen = 512
let kRejectedWebAreaUrl = "about:rejected"

func shouldProbeAxForEventKind(_ kind: String) -> Bool {
    return kind == "ptt_start" || kind == "toggle"
}

let kGhosttyBundleId = "com.mitchellh.ghostty"
let kAppleTerminalBundleId = "com.apple.Terminal"
let kITerm2BundleId = "com.googlecode.iterm2"
let kGrokBotBundleId = "com.anysphere.sand"

private let kInstanceCountedBundles: [String: String] = [
    "com.mitchellh.ghostty": kGhosttyBundleId,
    "com.apple.terminal": kAppleTerminalBundleId,
    "com.googlecode.iterm2": kITerm2BundleId,
    "com.anysphere.sand": kGrokBotBundleId,
]

func canonicalInstanceCountedBundleId(_ bundleId: String) -> String? {
    let norm = bundleId.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    return kInstanceCountedBundles[norm]
}

func isGhosttyBundleId(_ bundleId: String) -> Bool {
    bundleId.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == kGhosttyBundleId
}

func runningInstanceCount(
    bundleId: String,
    allowProbe: Bool = true,
    countProvider: ((String) -> Int)? = nil
) -> Int {
    guard allowProbe, let canonicalId = canonicalInstanceCountedBundleId(bundleId) else {
        return 0
    }
    if let provider = countProvider {
        return max(0, provider(canonicalId))
    }
    return NSRunningApplication.runningApplications(withBundleIdentifier: canonicalId)
        .filter { !$0.isTerminated }
        .count
}

func shouldProbeAxTitle(bundleId: String, appInstances: Int) -> Bool {
    if isGhosttyBundleId(bundleId) {
        return appInstances >= 2
    }
    return true
}

func shouldProbeWebAreaForEventKind(_ kind: String) -> Bool {
    return kind == "ptt_start" || kind == "toggle"
}

func shouldProbeWebAreaTitle(bundleId: String, windowTitle: String, allowDeepProbe: Bool = true) -> Bool {
    guard allowDeepProbe else { return false }
    guard bundleId.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == "com.anthropic.claudefordesktop" else {
        return false
    }
    _ = windowTitle
    return true
}

func sanitizeWebAreaTitle(_ raw: String) -> String {
    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty && trimmed.count <= kMaxWebAreaFieldLen else {
        return ""
    }
    if trimmed.unicodeScalars.contains(where: { CharacterSet.controlCharacters.contains($0) }) {
        return ""
    }
    return trimmed
}

private func isClaudeTrustedOrigin(_ comps: URLComponents) -> Bool {
    guard comps.port == nil,
          comps.user == nil,
          comps.password == nil,
          comps.percentEncodedUser == nil,
          comps.percentEncodedPassword == nil else {
        return false
    }
    guard let scheme = comps.scheme?.lowercased(),
          let host = comps.host?.lowercased() else {
        return false
    }
    return (scheme == "app" && host == "localhost") || (scheme == "https" && host == "claude.ai")
}

func sanitizeWebAreaUrl(_ raw: String) -> String {
    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty else {
        return ""
    }
    if trimmed.lowercased().hasPrefix("file://") {
        return ""
    }
    guard trimmed.count <= kMaxWebAreaFieldLen,
          !trimmed.unicodeScalars.contains(where: { CharacterSet.controlCharacters.contains($0) }) else {
        return kRejectedWebAreaUrl
    }
    guard var comps = URLComponents(string: trimmed),
          isClaudeTrustedOrigin(comps),
          let scheme = comps.scheme?.lowercased(),
          let host = comps.host?.lowercased() else {
        return kRejectedWebAreaUrl
    }
    comps.scheme = scheme
    comps.host = host
    comps.query = nil
    comps.fragment = nil
    guard let cleaned = comps.string,
          !cleaned.isEmpty,
          cleaned.count <= kMaxWebAreaFieldLen,
          !cleaned.unicodeScalars.contains(where: { CharacterSet.controlCharacters.contains($0) }) else {
        return kRejectedWebAreaUrl
    }
    return cleaned
}

func isClaudeShellWebArea(urlRaw: String, title: String) -> Bool {
    let lowUrl = urlRaw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if lowUrl.hasPrefix("file://") {
        return true
    }
    let cleanUrl = sanitizeWebAreaUrl(urlRaw)
    if !cleanUrl.isEmpty {
        return false
    }
    return sanitizeWebAreaTitle(title).isEmpty
}

private func isClaudeWebAreaTitleSuffix(_ title: String) -> Bool {
    let trimmed = sanitizeWebAreaTitle(title)
    guard !trimmed.isEmpty else { return false }
    let low = trimmed.lowercased()
    for suffix in ["claude code", "claude"] {
        for sep in [" - ", " \u{2013} ", " \u{2014} "] {
            let tail = sep + suffix
            if low.hasSuffix(tail) {
                let prefix = trimmed.dropLast(tail.count).trimmingCharacters(in: .whitespacesAndNewlines)
                if !prefix.isEmpty {
                    return true
                }
            }
        }
    }
    return false
}

private func isGenericClaudeWebAreaTitle(_ trimmed: String) -> Bool {
    let low = trimmed.lowercased()
    if low.isEmpty || low == "claude" || low == "claude code" {
        return true
    }
    let dashSet = CharacterSet.whitespacesAndNewlines.union(CharacterSet(charactersIn: "-\u{2013}\u{2014}"))
    let stripped = low.trimmingCharacters(in: dashSet)
    return stripped.isEmpty || stripped == "claude" || stripped == "claude code"
}

func selectPreferredWebAreaTitle(_ candidates: [String]) -> String {
    var fallback = ""
    for raw in candidates {
        let trimmed = sanitizeWebAreaTitle(raw)
        if isGenericClaudeWebAreaTitle(trimmed) {
            continue
        }
        if isClaudeWebAreaTitleSuffix(trimmed) {
            return trimmed
        }
        if fallback.isEmpty {
            fallback = trimmed
        }
    }
    return fallback
}

private func isClaudeTrustedOriginUrl(_ cleanUrl: String) -> Bool {
    guard let comps = URLComponents(string: cleanUrl) else { return false }
    return isClaudeTrustedOrigin(comps)
}

private func isStrictUuid36(_ s: Substring) -> Bool {
    let bytes = Array(s.utf8)
    guard bytes.count == 36 else { return false }
    for (idx, b) in bytes.enumerated() {
        if idx == 8 || idx == 13 || idx == 18 || idx == 23 {
            if b != 0x2D { return false }
        } else {
            let isDigit = (b >= 0x30 && b <= 0x39)
            let isLowerHex = (b >= 0x61 && b <= 0x66)
            let isUpperHex = (b >= 0x41 && b <= 0x46)
            if !(isDigit || isLowerHex || isUpperHex) { return false }
        }
    }
    return true
}

func isClaudeSessionRouteUrl(_ cleanUrl: String) -> Bool {
    guard let comps = URLComponents(string: cleanUrl),
          isClaudeTrustedOrigin(comps) else {
        return false
    }
    var path = comps.percentEncodedPath
    if path.hasSuffix("/") {
        path.removeLast()
    }
    guard path.hasPrefix("/") else { return false }
    let segs = path.dropFirst().split(separator: "/", omittingEmptySubsequences: false)
    guard segs.count == 2 else { return false }
    let mode = segs[0].lowercased()
    guard mode == "cowork" || mode == "epitaxy" || mode == "code" else { return false }
    let idSeg = segs[1]
    guard idSeg.count == 42, idSeg.lowercased().hasPrefix("local_") else { return false }
    return isStrictUuid36(idSeg.dropFirst(6))
}

func selectPreferredWebAreaResult(
    _ candidates: [(title: String, pageUrl: String)]
) -> (title: String, pageUrl: String) {
    var bestAppSession: (title: String, pageUrl: String)? = nil
    var bestTrustedOther: (title: String, pageUrl: String)? = nil
    var bestWeb: (title: String, pageUrl: String)? = nil
    var titleOnlyList: [String] = []
    for raw in candidates {
        let cleanTitle = sanitizeWebAreaTitle(raw.title)
        let cleanUrl = sanitizeWebAreaUrl(raw.pageUrl)
        if cleanTitle.isEmpty && cleanUrl.isEmpty {
            continue
        }
        if !cleanUrl.isEmpty {
            if isClaudeSessionRouteUrl(cleanUrl) {
                if bestAppSession == nil || (isClaudeWebAreaTitleSuffix(cleanTitle) && !isClaudeWebAreaTitleSuffix(bestAppSession!.title)) {
                    bestAppSession = (cleanTitle, cleanUrl)
                }
            } else if isClaudeTrustedOriginUrl(cleanUrl) {
                if bestTrustedOther == nil || (!cleanTitle.isEmpty && bestTrustedOther!.title.isEmpty) {
                    bestTrustedOther = (cleanTitle, cleanUrl)
                }
            } else if bestWeb == nil {
                bestWeb = (cleanTitle, cleanUrl)
            }
        } else {
            titleOnlyList.append(cleanTitle)
        }
    }
    if let hit = bestAppSession { return hit }
    if let hit = bestTrustedOther { return hit }
    if let hit = bestWeb { return hit }
    return (selectPreferredWebAreaTitle(titleOnlyList), "")
}

private func readAxUrlString(_ el: AXUIElement) -> String {
    var urlRef: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, "AXURL" as CFString, &urlRef) == .success,
          let u = urlRef else {
        return ""
    }
    if let s = u as? String { return s }
    if let url = u as? URL { return url.absoluteString }
    if let nsUrl = u as? NSURL { return nsUrl.absoluteString ?? "" }
    return ""
}

func resolveClaudeWebAreaDeadlineMs(
    nowMs: UInt64,
    budgetMs: UInt64,
    outerDeadlineMonoMs: UInt64?
) -> UInt64 {
    let ownDeadlineMs = nowMs &+ budgetMs
    guard let outer = outerDeadlineMonoMs else { return ownDeadlineMs }
    return min(outer, ownDeadlineMs)
}

private func queryClaudeWebAreaMetadata(
    axWin: AXUIElement,
    maxDepth: Int = 12,
    maxNodes: Int = 96,
    budgetMs: UInt64 = 80,
    deadlineMonoMs: UInt64? = nil
) -> (title: String, pageUrl: String) {
    let containerRoles: Set<String> = [
        "AXWindow",
        "AXGroup",
        "AXSplitGroup",
        "AXTabGroup",
        "AXScrollArea",
        "AXSheet",
        "AXLayoutArea",
        "AXUnknown",
    ]
    let deadlineMs = resolveClaudeWebAreaDeadlineMs(
        nowMs: monotonicMs(),
        budgetMs: budgetMs,
        outerDeadlineMonoMs: deadlineMonoMs
    )
    func applyRemainingTimeout(_ el: AXUIElement) -> Bool {
        let now = monotonicMs()
        if now >= deadlineMs { return false }
        let remMs = deadlineMs &- now
        if remMs <= 5 { return false }
        let timeoutSec = Float(min(remMs, budgetMs)) / 1000.0
        _ = AXUIElementSetMessagingTimeout(el, timeoutSec)
        return true
    }

    var queue: [(AXUIElement, Int)] = [(axWin, 0)]
    var head = 0
    var visited = 0
    var candidates: [(title: String, pageUrl: String)] = []
    while head < queue.count && visited < maxNodes {
        let (cur, depth) = queue[head]
        head += 1
        visited += 1
        guard applyRemainingTimeout(cur) else { break }
        var roleRef: CFTypeRef?
        guard AXUIElementCopyAttributeValue(cur, kAXRoleAttribute as CFString, &roleRef) == .success,
              let role = roleRef as? String else {
            continue
        }
        if role == "AXWebArea" {
            guard applyRemainingTimeout(cur) else { break }
            let rawUrl = readAxUrlString(cur)
            let cleanUrl = sanitizeWebAreaUrl(rawUrl)
            guard applyRemainingTimeout(cur) else {
                if !cleanUrl.isEmpty {
                    candidates.append(("", cleanUrl))
                }
                break
            }
            var titleRef: CFTypeRef?
            let rawTitle: String = {
                if AXUIElementCopyAttributeValue(cur, kAXTitleAttribute as CFString, &titleRef) == .success,
                   let s = titleRef as? String {
                    return s
                }
                return ""
            }()
            let cleanTitle = sanitizeWebAreaTitle(rawTitle)
            if !cleanUrl.isEmpty || !cleanTitle.isEmpty {
                candidates.append((cleanTitle, cleanUrl))
                if isClaudeSessionRouteUrl(cleanUrl) && isClaudeWebAreaTitleSuffix(cleanTitle) {
                    return (cleanTitle, cleanUrl)
                }
            }
            // Allow descending through the outer file:// Electron shell AXWebArea (depth 8 -> nested content AXWebArea at depth 9),
            // but never descend into a business content AXWebArea's internal DOM.
            if !(depth < maxDepth && isClaudeShellWebArea(urlRaw: rawUrl, title: rawTitle)) {
                continue
            }
        } else if !(depth < maxDepth && containerRoles.contains(role)) {
            continue
        }
        guard applyRemainingTimeout(cur) else { break }
        var childrenRef: CFTypeRef?
        guard AXUIElementCopyAttributeValue(cur, kAXChildrenAttribute as CFString, &childrenRef) == .success,
              let rawChildren = childrenRef as? [AnyObject] else {
            continue
        }
        var enqueued = 0
        for item in rawChildren {
            if enqueued >= 24 { break }
            guard CFGetTypeID(item) == AXUIElementGetTypeID() else { continue }
            let child = unsafeBitCast(item, to: AXUIElement.self)
            if CFEqual(child, cur) || CFEqual(child, axWin) { continue }
            queue.append((child, depth + 1))
            enqueued += 1
        }
    }
    return selectPreferredWebAreaResult(candidates)
}

func queryFrontWindowMetadata(
    pid: Int,
    bundleId: String,
    pinnedWindowId: Int? = nil,
    allowAxProbe: Bool = true,
    allowDeepWebAreaProbe: Bool = true,
    axBudgetMs: UInt64 = 200,
    appInstances: Int = 1,
    liveWindowNumberProvider: (Int) -> Int = queryFrontmostWindowNumber
) -> (hwnd: Int, title: String, axTitle: String, document: String, pageUrl: String, axTrusted: Bool) {
    let trusted = AXIsProcessTrusted()
    guard pid > 0 else { return (pinnedWindowId ?? 0, "", "", "", "", trusted) }
    let effectiveWinNum: Int
    if let pinned = pinnedWindowId {
        if pinned <= 0 {
            return (0, "", "", "", "", trusted)
        }
        if !allowAxProbe {
            return (pinned, "", "", "", "", trusted)
        }
        let liveWinNum = liveWindowNumberProvider(pid)
        if liveWinNum != pinned {
            return (pinned, "", "", "", "", trusted)
        }
        effectiveWinNum = pinned
    } else {
        effectiveWinNum = liveWindowNumberProvider(pid)
    }
    var axTitle = ""
    var rawAxTitle = ""
    var axDoc = ""
    var axPageUrl = ""
    let isGhostty = isGhosttyBundleId(bundleId)
    if allowAxProbe && shouldProbeAxTitle(bundleId: bundleId, appInstances: appInstances) && trusted {
        let deadlineMs = monotonicMs() &+ max(30, axBudgetMs)
        let isClaudeDeepProbe = shouldProbeWebAreaTitle(bundleId: bundleId, windowTitle: "", allowDeepProbe: allowDeepWebAreaProbe)
        func applyOuterTimeout(_ el: AXUIElement, maxCallSec: Float = 0.15) -> Bool {
            let now = monotonicMs()
            if now >= deadlineMs { return false }
            let remMs = deadlineMs &- now
            if remMs <= 5 { return false }
            let capSec = min(Float(remMs) / 1000.0, maxCallSec)
            _ = AXUIElementSetMessagingTimeout(el, capSec)
            return true
        }

        let axApp = AXUIElementCreateApplication(pid_t(pid))
        var winRef: CFTypeRef?
        var st: AXError = .failure
        let winCallCap: Float = isClaudeDeepProbe ? 0.07 : 0.15
        if applyOuterTimeout(axApp, maxCallSec: winCallCap) {
            st = AXUIElementCopyAttributeValue(axApp, kAXFocusedWindowAttribute as CFString, &winRef)
        }
        if (st != .success || winRef == nil) && st != .cannotComplete && applyOuterTimeout(axApp, maxCallSec: winCallCap) {
            st = AXUIElementCopyAttributeValue(axApp, kAXMainWindowAttribute as CFString, &winRef)
        }
        if st == .success, let w = winRef, CFGetTypeID(w) == AXUIElementGetTypeID() {
            let axWin = unsafeBitCast(w, to: AXUIElement.self)
            var titleStatus: AXError = .failure
            let titleCallCap: Float = isClaudeDeepProbe ? 0.05 : 0.15
            if applyOuterTimeout(axWin, maxCallSec: titleCallCap) {
                var titleRef: CFTypeRef?
                titleStatus = AXUIElementCopyAttributeValue(axWin, kAXTitleAttribute as CFString, &titleRef)
                if titleStatus == .success, let s = titleRef as? String {
                    axTitle = s.trimmingCharacters(in: kTitleAsciiWsSet)
                    rawAxTitle = axTitle
                }
            }
            // Claude Desktop routes via AXWebArea URL/title; multi-instance Ghostty only reads AXTitle
            // for secondary-instance routing/drift detection and never probes AXDocument.
            if !isClaudeDeepProbe && !isGhostty && titleStatus != .cannotComplete && applyOuterTimeout(axWin) {
                var docRef: CFTypeRef?
                if AXUIElementCopyAttributeValue(axWin, kAXDocumentAttribute as CFString, &docRef) == .success, let d = docRef {
                    let s = (d as? String) ?? (d as? URL)?.absoluteString ?? (d as? NSURL)?.absoluteString ?? ""
                    let rawDoc = s.trimmingCharacters(in: .whitespacesAndNewlines)
                    if rawDoc.lowercased().hasPrefix("file://") {
                        axDoc = rawDoc
                    }
                }
            }
            // Share the exact same absolute deadlineMs (no extra +80ms over budget) and still probe WebArea even if
            // outer AXTitle returned .cannotComplete so Cowork/Code page_url routing can still succeed within budget.
            if isClaudeDeepProbe && monotonicMs() < deadlineMs {
                let webMeta = queryClaudeWebAreaMetadata(
                    axWin: axWin,
                    maxDepth: 12,
                    maxNodes: 96,
                    budgetMs: 80,
                    deadlineMonoMs: deadlineMs
                )
                if !webMeta.title.isEmpty {
                    axTitle = webMeta.title
                }
                if !webMeta.pageUrl.isEmpty {
                    axPageUrl = webMeta.pageUrl
                }
            }
            if let pinned = pinnedWindowId, pinned > 0, liveWindowNumberProvider(pid) != pinned {
                return (pinned, "", "", "", "", trusted)
            }
        }
    } else if allowAxProbe && isGhostty && appInstances == 1 && trusted {
        let fastTitle = queryWindowAxTitleFast(pid: pid, budgetMs: 50)
        if let pinned = pinnedWindowId, pinned > 0, liveWindowNumberProvider(pid) != pinned {
            return (pinned, "", "", "", "", trusted)
        }
        rawAxTitle = fastTitle
    }
    return (effectiveWinNum, axTitle, rawAxTitle, axDoc, axPageUrl, trusted)
}

func snapshotFrontmostAppBasic() -> (name: String, bundleId: String, pid: Int) {
    guard let app = NSWorkspace.shared.frontmostApplication else { return ("", "", 0) }
    let name = app.localizedName ?? app.bundleURL?.deletingPathExtension().lastPathComponent ?? ""
    let bundleId = app.bundleIdentifier ?? ""
    let pid = Int(app.processIdentifier)
    return (name, bundleId, pid)
}

func shouldQueryDeferredHwnd(wantBundleIds: [String], currentBundleId: String) -> Bool {
    let wants = wantBundleIds
        .map { $0.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() }
        .filter { !$0.isEmpty }
    if wants.isEmpty { return true }
    let cur = currentBundleId.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    return !cur.isEmpty && wants.contains(cur)
}

func shouldQueryDeferredHwnd(wantBundleId: String, currentBundleId: String) -> Bool {
    let want = wantBundleId.trimmingCharacters(in: .whitespacesAndNewlines)
    return shouldQueryDeferredHwnd(wantBundleIds: want.isEmpty ? [] : [want], currentBundleId: currentBundleId)
}

func shouldProbeDeferredTitle(wantTitleForHwnds: [Int], currentHwnd: Int) -> Bool {
    currentHwnd > 0 && wantTitleForHwnds.contains(currentHwnd)
}

func shouldProbeDeferredTitle(wantTitleForHwnd: Int, currentHwnd: Int) -> Bool {
    wantTitleForHwnd > 0 && currentHwnd == wantTitleForHwnd
}

func resolveFastAxRemainingTimeoutSec(
    nowMs: UInt64,
    deadlineMs: UInt64,
    minRemainingMs: UInt64 = 5
) -> Float? {
    if nowMs >= deadlineMs { return nil }
    let remMs = deadlineMs &- nowMs
    if remMs <= minRemainingMs { return nil }
    return Float(remMs) / 1000.0
}

func queryWindowAxTitleFast(pid: Int, budgetMs: UInt64 = 50) -> String {
    guard pid > 0 && AXIsProcessTrusted() else { return "" }
    let deadlineMs = monotonicMs() &+ max(10, budgetMs)
    func applyRemainingTimeout(_ el: AXUIElement) -> Bool {
        guard let sec = resolveFastAxRemainingTimeoutSec(nowMs: monotonicMs(), deadlineMs: deadlineMs) else {
            return false
        }
        _ = AXUIElementSetMessagingTimeout(el, sec)
        return true
    }
    let axApp = AXUIElementCreateApplication(pid_t(pid))
    var winRef: CFTypeRef?
    var st: AXError = .failure
    if applyRemainingTimeout(axApp) {
        st = AXUIElementCopyAttributeValue(axApp, kAXFocusedWindowAttribute as CFString, &winRef)
    }
    if (st != .success || winRef == nil) && st != .cannotComplete && applyRemainingTimeout(axApp) {
        st = AXUIElementCopyAttributeValue(axApp, kAXMainWindowAttribute as CFString, &winRef)
    }
    guard st == .success, let w = winRef, CFGetTypeID(w) == AXUIElementGetTypeID() else { return "" }
    let axWin = unsafeBitCast(w, to: AXUIElement.self)
    guard applyRemainingTimeout(axWin) else { return "" }
    var titleRef: CFTypeRef?
    guard AXUIElementCopyAttributeValue(axWin, kAXTitleAttribute as CFString, &titleRef) == .success,
          let s = titleRef as? String else { return "" }
    return s.trimmingCharacters(in: kTitleAsciiWsSet)
}

let kTitleAsciiWsSet = CharacterSet(charactersIn: " \t\r\n\u{000B}\u{000C}")
private let kTitleMultiWsRe = try! NSRegularExpression(pattern: "[ \\t\\r\\n\\x0b\\x0c]+")
private let kTermIndexPrefixRe = try! NSRegularExpression(
    pattern: "^(\\[[0-9]+/[0-9]+\\]|\\[[0-9]+:[0-9]+(?:\\.[0-9]+)?\\*?\\]|[0-9]+:[0-9]+(?:\\.[0-9]+)?\\*?)(?:[ \\t\\r\\n\\x0b\\x0c]+|$)"
)
private let kTermElevPrefixRe = try! NSRegularExpression(
    pattern: "^(?:Administrator:(?:[ \\t\\r\\n\\x0b\\x0c]+|$)|\\u7ba1\\u7406\\u5458:[ \\t\\r\\n\\x0b\\x0c]*)",
    options: [.caseInsensitive]
)
private let kTermBracketBlinkPrefixRe = try! NSRegularExpression(
    pattern: "^\\[ (?:!|\\.{1,3}|[\\u00b7\\u2022*]) \\][ \\t\\r\\n\\x0b\\x0c]+"
)
private let kTermSpinnerPrefixRe = try! NSRegularExpression(
    pattern: "^[\\u2800-\\u28ff\\u25d0-\\u25d3\\u2733\\u2734\\u2722\\u2736\\u273b\\u273d\\u00b7\\u2022\\u25cf* \\t\\r\\n\\x0b\\x0c]+"
)
private let kTermSpinnerInlineRe = try! NSRegularExpression(
    pattern: "[\\u2800-\\u28ff\\u25d0-\\u25d3\\u2733\\u2734\\u2722\\u2736\\u273b\\u273d]+[ \\t\\r\\n\\x0b\\x0c]*"
)
private let kShellTabPrefixRe = try! NSRegularExpression(
    pattern: "^(?:\\[[0-9]+/[0-9]+\\]\\s+|\\[[0-9]+:[0-9]+(?:\\.[0-9]+)?\\*?\\]\\s+|[0-9]+:[0-9]+(?:\\.[0-9]+)?\\*?\\s+|[\\u25cf\\u2022*]\\s+)+"
)
private let kShellElevPrefixRe = try! NSRegularExpression(
    pattern: "^(?:Administrator:\\s+|\\u7ba1\\u7406\\u5458:\\s*)",
    options: [.caseInsensitive]
)
private let kExplicitWinShellPromptRe = try! NSRegularExpression(
    pattern: "^(?:(?:pwsh|powershell|cmd)\\s*[\\u00b7|]\\s*|PS\\s+(?:[A-Za-z]:[/\\\\]|~(?:[/\\\\]|$)|[/\\\\]{2})|[A-Za-z]:[/\\\\])",
    options: [.caseInsensitive]
)
private let kPrefixedTagRe = try! NSRegularExpression(
    pattern: "\\[(?:agy|claude|codex):#?([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}|[0-9a-fA-F]{8,36})\\]",
    options: [.caseInsensitive]
)
private let kHashTagRe = try! NSRegularExpression(
    pattern: "\\[[#\\u00a7]([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}|[0-9a-fA-F]{6,36})\\](?=$|[^0-9A-Za-z_])"
)
private let kFullUuidRe = try! NSRegularExpression(
    pattern: "(?:^|[^0-9A-Za-z_/\\\\-])([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-(?:[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?=$|[^0-9A-Za-z_/\\\\-])|(?:[0-9a-fA-F]{4}-(?:[0-9a-fA-F]{1,11})?|[0-9a-fA-F]{1,4})(?=(?:\\.{3}|\\u2026)(?:$|[^0-9A-Za-z_./\\\\-])|$)))"
)
private let kUuidOrTruncPrefixRe = try! NSRegularExpression(
    pattern: "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-(?:[0-9a-f]{1,4}|[0-9a-f]{4}-[0-9a-f]{1,12})$"
)
private let kStrict8HexRe = try! NSRegularExpression(pattern: "^[0-9a-f]{8}$")

func normalizeTerminalTitleForDrift(_ title: String) -> String {
    var body = title.trimmingCharacters(in: kTitleAsciiWsSet)
    if body.isEmpty { return "" }
    var preserved: [String] = []
    var blinkFallback: String? = nil
    while !body.isEmpty {
        let ns = body as NSString
        let full = NSRange(location: 0, length: ns.length)
        if let m = kTermIndexPrefixRe.firstMatch(in: body, range: full) {
            preserved.append(ns.substring(with: m.range(at: 1)))
            blinkFallback = nil
            body = ns.substring(from: m.range.location + m.range.length)
                .trimmingCharacters(in: kTitleAsciiWsSet)
            continue
        }
        let afterElev = kTermElevPrefixRe.stringByReplacingMatches(in: body, range: full, withTemplate: "")
            .trimmingCharacters(in: kTitleAsciiWsSet)
        if afterElev != body { body = afterElev; continue }
        let afterBlink = kTermBracketBlinkPrefixRe.stringByReplacingMatches(in: body, range: full, withTemplate: "")
            .trimmingCharacters(in: kTitleAsciiWsSet)
        if afterBlink != body && !afterBlink.isEmpty {
            if blinkFallback == nil { blinkFallback = body }
            body = afterBlink
            continue
        }
        let afterSpin = kTermSpinnerPrefixRe.stringByReplacingMatches(in: body, range: full, withTemplate: "")
            .trimmingCharacters(in: kTitleAsciiWsSet)
        if afterSpin != body { body = afterSpin; continue }
        break
    }
    body = kTermSpinnerInlineRe.stringByReplacingMatches(
        in: body, range: NSRange(location: 0, length: (body as NSString).length), withTemplate: ""
    )
    body = kTitleMultiWsRe.stringByReplacingMatches(
        in: body, range: NSRange(location: 0, length: (body as NSString).length), withTemplate: " "
    ).trimmingCharacters(in: kTitleAsciiWsSet)
    if body.isEmpty, let fb = blinkFallback {
        var restored = kTermSpinnerInlineRe.stringByReplacingMatches(
            in: fb, range: NSRange(location: 0, length: (fb as NSString).length), withTemplate: ""
        )
        restored = kTitleMultiWsRe.stringByReplacingMatches(
            in: restored, range: NSRange(location: 0, length: (restored as NSString).length), withTemplate: " "
        ).trimmingCharacters(in: kTitleAsciiWsSet)
        body = restored
    }
    if !preserved.isEmpty {
        let pfx = preserved.joined(separator: " ")
        return body.isEmpty ? pfx : "\(pfx) \(body)"
    }
    return body
}

func isExplicitWindowsShellTitle(_ title: String) -> Bool {
    var body = title.trimmingCharacters(in: .whitespacesAndNewlines)
    while !body.isEmpty {
        let afterTab = kShellTabPrefixRe.stringByReplacingMatches(
            in: body,
            range: NSRange(location: 0, length: (body as NSString).length),
            withTemplate: ""
        ).trimmingCharacters(in: .whitespacesAndNewlines)
        let afterElev = kShellElevPrefixRe.stringByReplacingMatches(
            in: afterTab,
            range: NSRange(location: 0, length: (afterTab as NSString).length),
            withTemplate: ""
        ).trimmingCharacters(in: .whitespacesAndNewlines)
        if afterElev == body { break }
        body = afterElev
    }
    if body.isEmpty { return false }
    let full = NSRange(location: 0, length: (body as NSString).length)
    return kExplicitWinShellPromptRe.firstMatch(in: body, range: full) != nil
}

func stripHostTagsFromTitle(_ title: String) -> String {
    guard title.contains("[@") else {
        return title.trimmingCharacters(in: .whitespacesAndNewlines)
    }
    let ns = title as NSString
    let total = ns.length
    var out = ""
    out.reserveCapacity(total)
    var pos = 0
    while pos < total {
        let lbRange = ns.range(of: "[@", options: .literal, range: NSRange(location: pos, length: total - pos))
        if lbRange.location == NSNotFound {
            out.append(ns.substring(from: pos))
            break
        }
        let afterLb = lbRange.location + 2
        let rbRange = ns.range(of: "]", options: .literal, range: NSRange(location: afterLb, length: total - afterLb))
        if rbRange.location == NSNotFound {
            out.append(ns.substring(from: pos))
            break
        }
        var cut = lbRange.location
        while cut > pos {
            let cu = ns.character(at: cut - 1)
            if let scalar = UnicodeScalar(cu), CharacterSet.whitespacesAndNewlines.contains(scalar) {
                cut -= 1
            } else {
                break
            }
        }
        if cut > pos {
            out.append(ns.substring(with: NSRange(location: pos, length: cut - pos)))
        }
        pos = rbRange.location + 1
    }
    return out.trimmingCharacters(in: .whitespacesAndNewlines)
}

func extractTitleSessionToken(_ title: String) -> String {
    let trimmed = title.trimmingCharacters(in: .whitespacesAndNewlines)
    if trimmed.isEmpty { return "" }
    if isExplicitWindowsShellTitle(trimmed) { return "" }
    let clean = stripHostTagsFromTitle(trimmed)
    let ns = clean as NSString
    let full = NSRange(location: 0, length: ns.length)
    for re in [kPrefixedTagRe, kHashTagRe, kFullUuidRe] {
        let matches = re.matches(in: clean, range: full)
        if let last = matches.last, last.numberOfRanges > 1 {
            var tok = ns.substring(with: last.range(at: 1)).lowercased()
            while tok.hasSuffix("-") {
                tok.removeLast()
            }
            return tok
        }
    }
    return ""
}

func sessionTokensMatch(_ a: String, _ b: String) -> Bool {
    let na = a.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let nb = b.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if na.isEmpty || nb.isEmpty { return false }
    if na == nb { return true }
    let ra = NSRange(location: 0, length: (na as NSString).length)
    let rb = NSRange(location: 0, length: (nb as NSString).length)
    if kUuidOrTruncPrefixRe.firstMatch(in: na, range: ra) != nil
        && kUuidOrTruncPrefixRe.firstMatch(in: nb, range: rb) != nil {
        return na.hasPrefix(nb) || nb.hasPrefix(na)
    }
    return false
}

func isStrict8Hex(_ s: String) -> Bool {
    let clean = s.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    guard clean.utf8.count == 8 else { return false }
    let r = NSRange(location: 0, length: (clean as NSString).length)
    return kStrict8HexRe.firstMatch(in: clean, range: r) != nil
}

func isRfc4122UuidV4OrTrunc(_ s: String) -> Bool {
    let clean = s.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let ns = clean as NSString
    guard ns.length >= 20 else { return false }
    let r = NSRange(location: 0, length: ns.length)
    guard kUuidOrTruncPrefixRe.firstMatch(in: clean, range: r) != nil else { return false }
    let c14 = ns.character(at: 14)
    let c19 = ns.character(at: 19)
    // ASCII '4' = 52; '8' = 56, '9' = 57, 'a' = 97, 'b' = 98
    return c14 == 52 && (c19 == 56 || c19 == 57 || c19 == 97 || c19 == 98)
}

func isUuidV4ShortPair(_ a: String, _ b: String) -> Bool {
    let na = a.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let nb = b.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if na.isEmpty || nb.isEmpty { return false }
    return (isStrict8Hex(na) && isRfc4122UuidV4OrTrunc(nb) && nb.hasPrefix(na))
        || (isStrict8Hex(nb) && isRfc4122UuidV4OrTrunc(na) && na.hasPrefix(nb))
}

func sessionTokensEquivalentForGuard(_ a: String, _ b: String) -> Bool {
    return sessionTokensMatch(a, b) || isUuidV4ShortPair(a, b)
}

// Deliberate exception: keep paste_cmd_v RPC free of a new CLI parameter; Python-side guards check CLI
// conflicts while native recheck relies on window/hwnd identity and RFC 4122 UUIDv4 2^-32 randomness.
func matchesPasteTitleExpectation(
    currentTitle: String,
    expectSessionToken: String,
    expectTitle: String
) -> Bool {
    let expTok = expectSessionToken.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if !expTok.isEmpty {
        let curTok = extractTitleSessionToken(currentTitle)
        return !curTok.isEmpty && sessionTokensEquivalentForGuard(curTok, expTok)
    }
    let expTitle = expectTitle.trimmingCharacters(in: kTitleAsciiWsSet)
    if !expTitle.isEmpty {
        let curTok = extractTitleSessionToken(currentTitle)
        if !curTok.isEmpty { return false }
        let curNorm = normalizeTerminalTitleForDrift(currentTitle)
        return !curNorm.isEmpty && curNorm == expTitle
    }
    return true
}

final class FrontmostWindowFrameCache {
    static let shared = FrontmostWindowFrameCache()
    private let lock = NSLock()
    private let bgQueue = DispatchQueue(label: "agent_voice_input.hud_frame_ax", qos: .utility)
    private var cachedPid: Int = 0
    private var cachedWindowId: Int = 0
    private var cachedFrame: CGRect? = nil
    private var cachedAtMs: UInt64 = 0
    private var refreshInFlightPid: Int = 0
    private var refreshInFlightWindowId: Int = 0
    private var pendingCallbacks: [(CGRect?) -> Void] = []

    func freshFrame(forPid pid: Int, windowId: Int, maxAgeMs: UInt64 = 2500, nowMs: UInt64 = monotonicMs()) -> CGRect? {
        guard pid > 0 && windowId > 0 else { return nil }
        lock.lock()
        defer { lock.unlock() }
        if cachedPid == pid && cachedWindowId == windowId,
           let f = cachedFrame,
           nowMs >= cachedAtMs,
           (nowMs &- cachedAtMs) <= maxAgeMs {
            return f
        }
        return nil
    }

    func storeFrame(pid: Int, windowId: Int, frame: CGRect?, nowMs: UInt64 = monotonicMs()) {
        guard pid > 0 && windowId > 0 else { return }
        lock.lock()
        if let f = frame {
            cachedPid = pid
            cachedWindowId = windowId
            cachedFrame = f
            cachedAtMs = nowMs
        } else if cachedPid == pid && cachedWindowId == windowId {
            cachedFrame = nil
            cachedAtMs = 0
        }
        lock.unlock()
    }

    func refreshAsync(forPid pid: Int, windowId: Int, onResolved: ((CGRect?) -> Void)? = nil) {
        guard pid > 0 && windowId > 0 && pid != Int(ProcessInfo.processInfo.processIdentifier) else { return }
        guard AXIsProcessTrusted() else { return }
        lock.lock()
        if refreshInFlightPid == pid && refreshInFlightWindowId == windowId {
            if let cb = onResolved {
                pendingCallbacks.append(cb)
            }
            lock.unlock()
            return
        }
        refreshInFlightPid = pid
        refreshInFlightWindowId = windowId
        pendingCallbacks.removeAll()
        if let cb = onResolved {
            pendingCallbacks.append(cb)
        }
        lock.unlock()

        bgQueue.async { [weak self] in
            let frame = queryWindowAxFrameOffMain(pid: pid)
            let stillSameWin = (queryCgFrontmostWindowMatch(forPid: pid)?.windowId == windowId)
            let validatedFrame = stillSameWin ? frame : nil
            guard let self = self else { return }
            let ts = monotonicMs()
            self.lock.lock()
            if stillSameWin {
                if let f = validatedFrame {
                    self.cachedPid = pid
                    self.cachedWindowId = windowId
                    self.cachedFrame = f
                    self.cachedAtMs = ts
                } else if self.cachedPid == pid && self.cachedWindowId == windowId {
                    self.cachedFrame = nil
                    self.cachedAtMs = 0
                }
            }
            var callbacks: [(CGRect?) -> Void] = []
            if self.refreshInFlightPid == pid && self.refreshInFlightWindowId == windowId {
                self.refreshInFlightPid = 0
                self.refreshInFlightWindowId = 0
                callbacks = self.pendingCallbacks
                self.pendingCallbacks.removeAll()
            }
            self.lock.unlock()
            if !callbacks.isEmpty {
                DispatchQueue.main.async {
                    for cb in callbacks {
                        cb(validatedFrame)
                    }
                }
            }
        }
    }
}

private func queryWindowAxFrameOffMain(pid: Int) -> CGRect? {
    guard pid > 0 && AXIsProcessTrusted() else { return nil }
    let deadlineMs = monotonicMs() &+ 150
    func applyTimeout(_ el: AXUIElement) -> Bool {
        let now = monotonicMs()
        if now >= deadlineMs { return false }
        let remMs = deadlineMs &- now
        if remMs <= 5 { return false }
        _ = AXUIElementSetMessagingTimeout(el, min(Float(remMs) / 1000.0, 0.10))
        return true
    }
    let axApp = AXUIElementCreateApplication(pid_t(pid))
    var winRef: CFTypeRef?
    var st: AXError = .failure
    if applyTimeout(axApp) {
        st = AXUIElementCopyAttributeValue(axApp, kAXFocusedWindowAttribute as CFString, &winRef)
    }
    if (st != .success || winRef == nil) && st != .cannotComplete && applyTimeout(axApp) {
        st = AXUIElementCopyAttributeValue(axApp, kAXMainWindowAttribute as CFString, &winRef)
    }
    guard st == .success, let w = winRef, CFGetTypeID(w) == AXUIElementGetTypeID() else {
        return nil
    }
    let axWin = unsafeBitCast(w, to: AXUIElement.self)
    var posRef: CFTypeRef?
    var sizeRef: CFTypeRef?
    var pos = CGPoint.zero
    var size = CGSize.zero
    guard applyTimeout(axWin),
          AXUIElementCopyAttributeValue(axWin, kAXPositionAttribute as CFString, &posRef) == .success,
          let pVal = posRef, CFGetTypeID(pVal) == AXValueGetTypeID(),
          AXValueGetValue(unsafeBitCast(pVal, to: AXValue.self), .cgPoint, &pos),
          applyTimeout(axWin),
          AXUIElementCopyAttributeValue(axWin, kAXSizeAttribute as CFString, &sizeRef) == .success,
          let sVal = sizeRef, CFGetTypeID(sVal) == AXValueGetTypeID(),
          AXValueGetValue(unsafeBitCast(sVal, to: AXValue.self), .cgSize, &size),
          isPrimaryWindowBounds(CGRect(origin: pos, size: size)) else {
        return nil
    }
    return CGRect(origin: pos, size: size)
}

private func queryCgFrontmostWindowMatch(forPid pid: Int) -> (windowId: Int, frame: CGRect)? {
    guard pid > 0 else { return nil }
    let normalLayer = Int(CGWindowLevelForKey(.normalWindow))
    let floatLayer = Int(CGWindowLevelForKey(.floatingWindow))
    let candidates = collectCgWindowCandidates(forPid: pid, minLayer: normalLayer, maxLayer: floatLayer)
    return selectFrontmostWindowCgMatch(
        from: candidates,
        ownerPid: pid,
        minLayer: normalLayer,
        maxLayer: floatLayer,
        allowSmallFallback: false
    )
}

func queryFrontmostWindowCgMatch(useAxFrameCache: Bool = true) -> (pid: Int, windowId: Int, frame: CGRect?)? {
    guard let app = NSWorkspace.shared.frontmostApplication else { return nil }
    let pid = Int(app.processIdentifier)
    guard pid > 0 && pid != Int(ProcessInfo.processInfo.processIdentifier) else { return nil }

    // WindowServer in-memory lookup identifies the active windowId and fallback CG bounds without blocking on hung apps.
    let cgMatch = queryCgFrontmostWindowMatch(forPid: pid)
    let windowId = cgMatch?.windowId ?? 0
    // Fast path: reuse recent background AX geometry cache ONLY if allowed and matching BOTH current PID and current windowId.
    if useAxFrameCache, windowId > 0, let cached = FrontmostWindowFrameCache.shared.freshFrame(forPid: pid, windowId: windowId) {
        return (pid, windowId, cached)
    }
    return (pid, windowId, cgMatch?.frame)
}

private func queryFrontmostWindowCgFrame() -> CGRect? {
    queryFrontmostWindowCgMatch()?.frame
}
