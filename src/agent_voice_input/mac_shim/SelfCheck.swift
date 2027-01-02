import AppKit
import ApplicationServices
import AVFoundation
import CoreAudio
import Foundation
import Security

func runSelfCheckPromiseProvider(pasteboardName: String, delayMs: Int, text: String) -> Int32 {
    signal(SIGPIPE, SIG_IGN)
    let parentPid = getppid()
    let parentExitSrc = installParentExitWatchdog(parentPid: parentPid)
    return withExtendedLifetime(parentExitSrc) { () -> Int32 in
        final class DelayedProvider: NSObject, NSPasteboardItemDataProvider {
            let delayMs: Int
            let text: String
            init(delayMs: Int, text: String) {
                self.delayMs = max(0, delayMs)
                self.text = text
            }
            func pasteboard(_ pasteboard: NSPasteboard?, item: NSPasteboardItem, provideDataForType type: NSPasteboard.PasteboardType) {
                if delayMs > 0 {
                    usleep(useconds_t(min(delayMs, 5000) * 1000))
                }
                if type == .string {
                    item.setString(text, forType: .string)
                }
            }
        }
        // Exit immediately if parent closes stdin or dies so self-check never leaves orphan helpers.
        let watchdog = Thread {
            var b: UInt8 = 0
            while true {
                let n = Darwin.read(STDIN_FILENO, &b, 1)
                if n == 0 || (n < 0 && errno != EINTR) || getppid() != parentPid {
                    Darwin._exit(0)
                }
            }
        }
        watchdog.start()

        let pb = NSPasteboard(name: NSPasteboard.Name(pasteboardName))
        let provider = DelayedProvider(delayMs: delayMs, text: text)
        pb.clearContents()
        let item = NSPasteboardItem()
        guard item.setDataProvider(provider, forTypes: [.string]), pb.writeObjects([item]) else {
            return 2
        }
        let cc = pb.changeCount
        let line = "READY \(cc)\n"
        fputs(line, stdout)
        fflush(stdout)
        let endAt = Date().addingTimeInterval(6.0)
        while Date() < endAt {
            if getppid() != parentPid { break }
            RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.02))
        }
        return 0
    }
}

private func regionHasDistinctForeground(
    data: UnsafeMutablePointer<UInt8>,
    bpr: Int,
    spp: Int,
    pxW: Int,
    pxH: Int,
    rect: NSRect,
    scale: CGFloat,
    bgR: Int,
    bgG: Int,
    bgB: Int
) -> Bool {
    let leftPx = max(0, min(pxW, Int(floor(rect.minX * scale))))
    let rightPx = max(0, min(pxW, Int(ceil(rect.maxX * scale))))
    let topPx = max(2, min(pxH - 2, pxH - Int(ceil(rect.maxY * scale))))
    let botPx = max(2, min(pxH - 2, pxH - Int(floor(rect.minY * scale))))
    if leftPx >= rightPx || topPx >= botPx { return false }
    for y in topPx..<botPx {
        let row = y * bpr
        for x in leftPx..<rightPx {
            let idx = row + x * spp
            let a = Int(data[idx + 3])
            if a < 180 { continue }
            let dr = abs(Int(data[idx]) - bgR)
            let dg = abs(Int(data[idx + 1]) - bgG)
            let db = abs(Int(data[idx + 2]) - bgB)
            if dr + dg + db >= 36 { return true }
        }
    }
    return false
}

private func writeBitmapAsPng(_ rep: NSBitmapImageRep, to url: URL) throws {
    guard let pngData = rep.representation(using: .png, properties: [:]) else {
        throw NSError(domain: "SelfCheck", code: 40, userInfo: [NSLocalizedDescriptionKey: "failed to encode PNG for \(url.lastPathComponent)"])
    }
    try pngData.write(to: url, options: .atomic)
}

private func renderStatusPillBitmap(
    label: String,
    state: String,
    customText: String,
    explicitLayer: String,
    zh: Bool,
    visibleW: CGFloat,
    visibleH: CGFloat,
    visibleOriginX: CGFloat,
    visibleOriginY: CGFloat,
    scale: CGFloat,
    position: String,
    holdCancelPreview: Bool,
    expectTruncated: Bool
) throws -> (rep: NSBitmapImageRep, geom: HudStatusLayoutGeometry, frame: NSRect) {
    func assertLayout(_ cond: Bool, _ msg: String) throws {
        if !cond {
            throw NSError(domain: "SelfCheck", code: 10, userInfo: [NSLocalizedDescriptionKey: "HUD layout check failed: \(msg)"])
        }
    }
    func measureCell(_ attr: NSAttributedString) -> NSSize {
        let raw = attr.size()
        return NSSize(width: ceil(raw.width) + 4.0, height: ceil(raw.height))
    }

    let style = resolveHudVisualStyle(state: state, explicitLayer: explicitLayer, zh: zh)
    let isToast = (style.layer == "toast")
    let normPos = isToast ? normalizeHudToastPosition(position) : normalizeHudPosition(position)
    let isCentered = isToast && isCenteredToastPosition(normPos)
    let rawTxt = customText.isEmpty ? style.defaultText : customText
    let baseSeg = splitHudSegments(rawTxt)
    let effHold = holdCancelPreview && !isToast && isCancellableMainHudState(state)
    let seg = effHold
        ? HudSegments(icon: baseSeg.icon, main: baseSeg.main, hint: "(\(formatHoldCancelHint(zh: zh)))", hasSpaceBeforeHint: true)
        : baseSeg
    let centerPal = isCentered ? effectiveCenteredToastPalette(style: style) : nil
    let mainCol = (centerPal?.mainText ?? style.mainText).nsColor
    let hintCol = effHold ? rgba(251, 191, 36, 1.0) : (centerPal?.hintText ?? style.hintText).nsColor
    let effIconCol = (centerPal?.icon ?? style.icon).nsColor
    let effIconKind = HudPillController.resolveIconKind(stateKind: style.iconKind, iconSeg: seg.icon)
    let hasIcon = isToast ? !effIconKind.isEmpty : (!seg.icon.isEmpty || !style.iconKind.isEmpty)
    let bodyTxt = isToast ? stripLeadingHudSymbol(rawTxt) : (seg.main + (seg.hint.isEmpty ? "" : ((seg.hasSpaceBeforeHint ? " " : "") + seg.hint)))
    let hasBody = !bodyTxt.isEmpty
    let mainFont = isCentered ? HudPillController.centeredToastFont : (isToast ? HudPillController.toastFont : HudPillController.hudFont)
    let hintFont = isCentered ? HudPillController.centeredToastHintFont : mainFont
    let para = NSMutableParagraphStyle()
    para.alignment = hasIcon ? .left : .center
    para.lineBreakMode = .byTruncatingTail
    let attr = NSMutableAttributedString()
    if isToast && seg.hint.isEmpty {
        if !bodyTxt.isEmpty {
            attr.append(NSAttributedString(string: bodyTxt, attributes: [.font: mainFont, .foregroundColor: mainCol, .paragraphStyle: para]))
        }
    } else {
        if !seg.main.isEmpty {
            attr.append(NSAttributedString(string: seg.main, attributes: [.font: mainFont, .foregroundColor: mainCol, .paragraphStyle: para]))
        }
        if !seg.hint.isEmpty {
            let prefixSpace = (seg.hasSpaceBeforeHint && attr.length > 0) ? " " : ""
            attr.append(NSAttributedString(string: prefixSpace + seg.hint, attributes: [.font: hintFont, .foregroundColor: hintCol, .paragraphStyle: para]))
        }
    }
    let measured = hasBody ? measureCell(attr) : NSSize(width: 0.0, height: isCentered ? 20.0 : (isToast ? 17.0 : 18.0))
    let geom = computeStatusHudLayout(
        isToast: isToast,
        hasIcon: hasIcon,
        hasBody: hasBody,
        textW: measured.width,
        textH: measured.height,
        visibleWidth: visibleW,
        scale: scale,
        isCentered: isCentered
    )
    let pillX = snapToPixel(visibleOriginX + (visibleW - geom.pillW) / 2.0, scale: scale)
    let pillY = isToast
        ? computeHudToastY(visibleMinY: visibleOriginY, visibleMaxY: visibleOriginY + visibleH, mainH: 36.0, toastH: geom.pillH, position: normPos, scale: scale)
        : computeHudPillY(visibleMinY: visibleOriginY, visibleMaxY: visibleOriginY + visibleH, pillH: geom.pillH, position: normPos)
    let pillFrame = NSRect(x: pillX, y: pillY, width: geom.pillW, height: geom.pillH)

    try assertLayout(geom.pillW > 0.0 && geom.pillW <= geom.maxW && geom.pillH > 0.0 && geom.pillW >= geom.padL + geom.padR, "\(label): bounds invalid")
    if expectTruncated {
        try assertLayout(geom.truncated && abs(geom.pillW - geom.maxW) <= 1.0, "\(label): expected truncation at maxW=\(geom.maxW) got pillW=\(geom.pillW)")
    } else {
        try assertLayout(!geom.truncated, "\(label): unexpected truncation pillW=\(geom.pillW) maxW=\(geom.maxW)")
    }
    if isCentered {
        try assertLayout(geom.pillH >= 52.0, "\(label): centered toast height < 52 (\(geom.pillH))")
        let expectedCenterY = visibleOriginY + visibleH - visibleH * 0.45
        let actualCenterY = pillFrame.midY
        if visibleH >= geom.pillH + 32.0 {
            try assertLayout(abs(actualCenterY - expectedCenterY) <= 1.0, "\(label): centered Y error > 1px (got \(actualCenterY), expected \(expectedCenterY))")
        }
    }
    if hasIcon {
        try assertLayout(geom.iconFrame.minX >= geom.padL - 0.5, "\(label): iconFrame left padding")
        if hasBody {
            try assertLayout(geom.iconFrame.maxX < geom.labelFrame.minX, "\(label): iconFrame overlaps labelFrame")
        }
    }
    if hasBody {
        if !expectTruncated {
            try assertLayout(geom.labelFrame.width >= measured.width - 0.5, "\(label): labelFrame smaller than measured text")
        } else {
            try assertLayout(geom.labelFrame.width > 0.0, "\(label): truncated labelFrame empty")
        }
        try assertLayout(geom.labelFrame.maxX <= geom.pillW - geom.padR + 0.5, "\(label): labelFrame right padding")
    }

    let pxW = Int(round(geom.pillW * scale))
    let pxH = Int(round(geom.pillH * scale))
    guard let rep = NSBitmapImageRep(
        bitmapDataPlanes: nil,
        pixelsWide: pxW,
        pixelsHigh: pxH,
        bitsPerSample: 8,
        samplesPerPixel: 4,
        hasAlpha: true,
        isPlanar: false,
        colorSpaceName: .deviceRGB,
        bytesPerRow: 0,
        bitsPerPixel: 0
    ), let ctx = NSGraphicsContext(bitmapImageRep: rep) else {
        throw NSError(domain: "SelfCheck", code: 13, userInfo: [NSLocalizedDescriptionKey: "\(label): failed to allocate status offscreen bitmap"])
    }
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = ctx
    defer { NSGraphicsContext.restoreGraphicsState() }
    ctx.cgContext.scaleBy(x: scale, y: scale)
    ctx.cgContext.clear(CGRect(x: 0.0, y: 0.0, width: geom.pillW, height: geom.pillH))

    let effBorder = isCentered ? effectiveCenteredToastBorder(style: style) : (style.border, style.borderWidth)
    let strokeInset = effBorder.1 * 0.5
    let capsule = NSBezierPath(
        roundedRect: NSRect(x: strokeInset, y: strokeInset, width: geom.pillW - effBorder.1, height: geom.pillH - effBorder.1),
        xRadius: (geom.pillH - effBorder.1) / 2.0,
        yRadius: (geom.pillH - effBorder.1) / 2.0
    )
    style.bg.nsColor.setFill()
    capsule.fill()
    effBorder.0.nsColor.setStroke()
    capsule.lineWidth = effBorder.1
    capsule.stroke()

    if hasIcon {
        drawStatusIcon(
            kind: effIconKind,
            color: effIconCol,
            bounds: geom.iconFrame,
            box: isCentered ? StatusIconView.centeredToastBoxSize : (isToast ? StatusIconView.toastBoxSize : StatusIconView.mainBoxSize),
            isFlipped: false,
            isCentered: isCentered
        )
    }
    if hasBody {
        let drawRect = NSRect(x: geom.labelFrame.minX + 2.0, y: geom.labelFrame.minY, width: max(1.0, geom.labelFrame.width - 2.0), height: geom.labelFrame.height)
        attr.draw(with: drawRect, options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine])
    }
    ctx.flushGraphics()

    guard let data = rep.bitmapData else {
        throw NSError(domain: "SelfCheck", code: 14, userInfo: [NSLocalizedDescriptionKey: "\(label): missing status bitmapData"])
    }
    let bpr = rep.bytesPerRow
    let spp = rep.samplesPerPixel
    try assertLayout(data[3] == 0, "\(label): status top-left corner alpha not 0")
    let bgX = max(3, min(pxW - 4, Int(round(geom.padL * 0.5 * scale))))
    let bgIdx = (pxH / 2) * bpr + bgX * spp
    try assertLayout(Int(data[bgIdx + 3]) >= 180, "\(label): status interior pixel transparent")
    let bgR = Int(data[bgIdx]), bgG = Int(data[bgIdx + 1]), bgB = Int(data[bgIdx + 2])
    if hasIcon {
        try assertLayout(regionHasDistinctForeground(data: data, bpr: bpr, spp: spp, pxW: pxW, pxH: pxH, rect: geom.iconFrame, scale: scale, bgR: bgR, bgG: bgG, bgB: bgB), "\(label): iconFrame blank")
    }
    if hasBody {
        try assertLayout(regionHasDistinctForeground(data: data, bpr: bpr, spp: spp, pxW: pxW, pxH: pxH, rect: geom.labelFrame, scale: scale, bgR: bgR, bgG: bgG, bgB: bgB), "\(label): labelFrame blank")
    }
    return (rep, geom, pillFrame)
}

private func dumpHudPreviewPngs(to dirPath: String) throws {
    let dirUrl = URL(fileURLWithPath: dirPath, isDirectory: true)
    try FileManager.default.createDirectory(at: dirUrl, withIntermediateDirectories: true)

    let specs: [(file: String, state: String, customText: String, zh: Bool, visibleW: CGFloat, expectTruncated: Bool)] = [
        ("01_center_max_duration_zh.png", "max_duration", "", true, 1440.0, false),
        ("02_center_max_duration_en.png", "max_duration", "", false, 1440.0, false),
        ("03_center_no_mic_zh.png", "no_mic", "", true, 1440.0, false),
        ("04_center_mic_permission_zh.png", "mic_permission", "", true, 1440.0, false),
        ("05_center_initial_silence_zh.png", "initial_silence", "! 麦克风无输入信号，请检查静音/设备", true, 1440.0, false),
        ("08_center_max_duration_warn_15s_zh.png", "max_duration_warn", "", true, 1440.0, false),
        (
            "06_center_long_truncated_zh.png",
            "wayland_scope_unsupported",
            "✕ Wayland 全局快捷键无法校验应用范围，请设 scope=\"all\" 或用 tmux 快捷键（这是一段用于验收单行尾部省略号截断效果的超长中文告警提示文案示例）",
            true,
            1440.0,
            true
        ),
    ]

    var centerMaxZh: (rep: NSBitmapImageRep, geom: HudStatusLayoutGeometry, frame: NSRect)? = nil
    for sp in specs {
        let rendered = try renderStatusPillBitmap(
            label: "dump_\(sp.file)",
            state: sp.state,
            customText: sp.customText,
            explicitLayer: "toast",
            zh: sp.zh,
            visibleW: sp.visibleW,
            visibleH: 900.0,
            visibleOriginX: 0.0,
            visibleOriginY: 0.0,
            scale: 2.0,
            position: "center",
            holdCancelPreview: false,
            expectTruncated: sp.expectTruncated
        )
        try writeBitmapAsPng(rendered.rep, to: dirUrl.appendingPathComponent(sp.file))
        if sp.file == "01_center_max_duration_zh.png" {
            centerMaxZh = rendered
        }
    }

    // Composite 1440x900 desktop workspace preview showing actual 45% placement + bottom main pill
    let canvasW: CGFloat = 1440.0
    let canvasH: CGFloat = 900.0
    let menuBarH: CGFloat = 28.0
    let dockH: CGFloat = 56.0
    let visibleOriginY: CGFloat = dockH
    let visibleH: CGFloat = canvasH - menuBarH - dockH
    let centerRendered = try renderStatusPillBitmap(
        label: "dump_workspace_center",
        state: "max_duration",
        customText: "",
        explicitLayer: "toast",
        zh: true,
        visibleW: canvasW,
        visibleH: visibleH,
        visibleOriginX: 0.0,
        visibleOriginY: visibleOriginY,
        scale: 2.0,
        position: "center",
        holdCancelPreview: false,
        expectTruncated: false
    )
    let mainRendered = try renderStatusPillBitmap(
        label: "dump_workspace_main",
        state: "recognizing",
        customText: "",
        explicitLayer: "main",
        zh: true,
        visibleW: canvasW,
        visibleH: visibleH,
        visibleOriginX: 0.0,
        visibleOriginY: visibleOriginY,
        scale: 2.0,
        position: "bottom",
        holdCancelPreview: false,
        expectTruncated: false
    )
    _ = centerMaxZh

    guard let wsRep = NSBitmapImageRep(
        bitmapDataPlanes: nil,
        pixelsWide: Int(canvasW),
        pixelsHigh: Int(canvasH),
        bitsPerSample: 8,
        samplesPerPixel: 4,
        hasAlpha: true,
        isPlanar: false,
        colorSpaceName: .deviceRGB,
        bytesPerRow: 0,
        bitsPerPixel: 0
    ), let wsCtx = NSGraphicsContext(bitmapImageRep: wsRep) else {
        throw NSError(domain: "SelfCheck", code: 41, userInfo: [NSLocalizedDescriptionKey: "failed to allocate workspace preview bitmap"])
    }
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = wsCtx
    defer { NSGraphicsContext.restoreGraphicsState() }

    // Dark desktop background with simulated terminal editor window
    rgba(22, 24, 30, 1.0).setFill()
    NSRect(x: 0.0, y: 0.0, width: canvasW, height: canvasH).fill()

    // Simulated top menu bar
    rgba(34, 36, 44, 1.0).setFill()
    NSRect(x: 0.0, y: canvasH - menuBarH, width: canvasW, height: menuBarH).fill()

    // Simulated editor/terminal window frame in workspace
    let winRect = NSRect(x: 120.0, y: dockH + 36.0, width: canvasW - 240.0, height: visibleH - 72.0)
    let winPath = NSBezierPath(roundedRect: winRect, xRadius: 12.0, yRadius: 12.0)
    rgba(30, 33, 41, 1.0).setFill()
    winPath.fill()
    rgba(64, 70, 84, 0.7).setStroke()
    winPath.lineWidth = 1.0
    winPath.stroke()

    // Subtle simulated dock strip
    let dockRect = NSRect(x: (canvasW - 520.0) * 0.5, y: 8.0, width: 520.0, height: dockH - 14.0)
    let dockPath = NSBezierPath(roundedRect: dockRect, xRadius: 14.0, yRadius: 14.0)
    rgba(44, 48, 58, 0.85).setFill()
    dockPath.fill()

    // Subtle 45% vertical reference line (dashed) for proportion inspection
    let guideY = visibleOriginY + visibleH - visibleH * 0.45
    let guide = NSBezierPath()
    guide.move(to: NSPoint(x: 0.0, y: guideY))
    guide.line(to: NSPoint(x: canvasW, y: guideY))
    guide.setLineDash([6.0, 6.0], count: 2, phase: 0.0)
    rgba(251, 191, 36, 0.22).setStroke()
    guide.lineWidth = 1.0
    guide.stroke()

    // Draw subtle drop shadow behind centered capsule (approximating NSPanel hasShadow=true)
    if let centerCg = centerRendered.rep.cgImage {
        wsCtx.cgContext.saveGState()
        wsCtx.cgContext.setShadow(offset: CGSize(width: 0.0, height: -8.0), blur: 20.0, color: NSColor(srgbRed: 0, green: 0, blue: 0, alpha: 0.55).cgColor)
        wsCtx.cgContext.draw(centerCg, in: centerRendered.frame)
        wsCtx.cgContext.restoreGState()
    }
    if let mainCg = mainRendered.rep.cgImage {
        wsCtx.cgContext.saveGState()
        wsCtx.cgContext.setShadow(offset: CGSize(width: 0.0, height: -4.0), blur: 10.0, color: NSColor(srgbRed: 0, green: 0, blue: 0, alpha: 0.45).cgColor)
        wsCtx.cgContext.draw(mainCg, in: mainRendered.frame)
        wsCtx.cgContext.restoreGState()
    }

    // Small footer annotation in top-left of menu bar
    let note = NSAttributedString(
        string: "1440x900 Workspace Preview  |  VisibleH=\(Int(visibleH))  |  Center Pill Y=\(Int(centerRendered.frame.origin.y)) (45% line=\(Int(guideY)))",
        attributes: [
            .font: NSFont.monospacedSystemFont(ofSize: 11.0, weight: .regular),
            .foregroundColor: rgba(180, 186, 200, 0.9),
        ]
    )
    note.draw(at: NSPoint(x: 16.0, y: canvasH - menuBarH + 6.0))
    wsCtx.flushGraphics()

    try writeBitmapAsPng(wsRep, to: dirUrl.appendingPathComponent("07_workspace_1440x900_preview.png"))
}

private func runHudLayoutSelfCheck() throws -> Int {
    func assertLayout(_ cond: Bool, _ msg: String) throws {
        if !cond {
            throw NSError(domain: "SelfCheck", code: 10, userInfo: [NSLocalizedDescriptionKey: "HUD layout check failed: \(msg)"])
        }
    }

    func measureCell(_ attr: NSAttributedString) -> NSSize {
        let raw = attr.size()
        return NSSize(width: ceil(raw.width) + 4.0, height: ceil(raw.height))
    }

    func renderAndVerifyWave(
        label: String,
        text: String,
        elapsedSec: Int,
        maxDurSec: Int,
        warnRemSec: Int,
        bgCount: Int,
        zh: Bool,
        visibleW: CGFloat,
        scale: CGFloat,
        holdCancelPreview: Bool = false,
        barNorms: [CGFloat] = [0.2, 0.45, 0.75, 0.95, 1.0, 0.85, 0.6, 0.35, 0.15],
        verifyPerBar: Bool = false
    ) throws {
        let seg = splitHudSegments(text)
        var isWarn = false
        var remainSec = 0
        if maxDurSec > 0 && warnRemSec > 0 {
            remainSec = max(0, maxDurSec - elapsedSec)
            isWarn = (remainSec <= warnRemSec)
        }
        let effHint: String
        let hintTpl: String
        if holdCancelPreview {
            effHint = formatHoldCancelHint(zh: zh)
            hintTpl = effHint
        } else {
            let rawHint = isWarn ? formatCountdownHint(remainSec, zh: zh) : seg.hint
            effHint = stripOuterParens(rawHint)
            hintTpl = isWarn ? stripOuterParens(countdownHintSlotTemplate(remainSec, zh: zh)) : effHint
        }
        let durStr = formatRecordingDuration(elapsedSec)
        let durTpl = durationSlotTemplate(elapsedSec)

        let centerPara = NSMutableParagraphStyle()
        centerPara.alignment = .center
        let leftPara = NSMutableParagraphStyle()
        leftPara.alignment = .left

        let mainCol = isWarn ? rgba(254, 252, 232) : rgba(248, 250, 252)
        let hintCol = (isWarn || holdCancelPreview) ? rgba(251, 191, 36, 1.0) : rgba(200, 178, 182, 1.0)
        let bgCol = isWarn ? rgba(72, 38, 12, 0.98) : rgba(64, 18, 26, 0.98)
        let borderCol = isWarn ? rgba(245, 158, 11, 0.72) : rgba(232, 88, 102, 0.68)
        let waveActiveCol = isWarn ? HudPillController.warnWaveActive : HudPillController.recWaveActive
        let waveQuietCol = isWarn ? HudPillController.warnWaveQuiet : HudPillController.recWaveQuiet
        let badgeBgCol = isWarn ? HudPillController.warnBadgeBg : HudPillController.recBadgeBg
        let badgeBorderCol = isWarn ? HudPillController.warnBadgeBorder : HudPillController.recBadgeBorder
        let badgeTextCol = isWarn ? HudPillController.warnBadgeTextCol : HudPillController.recBadgeTextCol

        let durAttr = NSAttributedString(string: durStr, attributes: [.font: HudPillController.monoDurFont, .foregroundColor: mainCol, .paragraphStyle: centerPara])
        let durTplAttr = NSAttributedString(string: durTpl, attributes: [.font: HudPillController.monoDurFont, .foregroundColor: mainCol, .paragraphStyle: centerPara])
        let durActSz = measureCell(durAttr)
        let durTplSz = measureCell(durTplAttr)
        let durSlotW = max(durActSz.width, durTplSz.width)
        let durH = max(durActSz.height, durTplSz.height)

        let hintAttr = NSAttributedString(string: effHint, attributes: [.font: HudPillController.hudFont, .foregroundColor: hintCol, .paragraphStyle: leftPara])
        let hintTplAttr = NSAttributedString(string: hintTpl, attributes: [.font: HudPillController.hudFont, .foregroundColor: hintCol, .paragraphStyle: leftPara])
        let hintActSz = effHint.isEmpty ? NSSize.zero : measureCell(hintAttr)
        let hintTplSz = effHint.isEmpty ? NSSize.zero : measureCell(hintTplAttr)
        let hintSlotW = max(hintActSz.width, hintTplSz.width)
        let hintH = max(hintActSz.height, hintTplSz.height)

        let hasBadge = bgCount > 0
        let badgeStr = hasBadge ? "+\(bgCount)" : ""
        let badgeAttr = NSAttributedString(string: badgeStr, attributes: [.font: HudPillController.badgeFont, .foregroundColor: badgeTextCol, .paragraphStyle: centerPara])
        let badgeSz = hasBadge ? measureCell(badgeAttr) : NSSize.zero

        let geom = computeWaveHudLayout(
            durSlotW: durSlotW,
            durH: durH,
            hintW: hintSlotW,
            hintH: hintH,
            hasHint: !effHint.isEmpty,
            badgeTextW: badgeSz.width,
            badgeTextH: badgeSz.height,
            hasBadge: hasBadge,
            visibleWidth: visibleW,
            scale: scale
        )

        try assertLayout(geom.pillW > 0.0 && geom.pillW <= geom.maxW && geom.pillH > 0.0 && geom.pillW >= geom.padL + geom.padR, "\(label): bounds invalid")
        try assertLayout(!geom.truncated, "\(label): unexpected truncation pillW=\(geom.pillW) maxW=\(geom.maxW)")
        try assertLayout(geom.durFrame.minX >= geom.padL - 0.5, "\(label): durFrame left padding")
        try assertLayout(geom.durFrame.width >= durActSz.width && geom.durSlotW >= durActSz.width, "\(label): durFrame overflow")
        try assertLayout(geom.durFrame.maxX < geom.waveFrame.minX, "\(label): durFrame overlaps waveFrame")
        try assertLayout(geom.waveFrame.width > 0.0, "\(label): waveFrame empty")
        if !effHint.isEmpty {
            try assertLayout(geom.waveFrame.maxX < geom.hintFrame.minX, "\(label): waveFrame overlaps hintFrame")
            try assertLayout(geom.hintFrame.width >= hintActSz.width && geom.hintSlotW >= hintActSz.width, "\(label): hintFrame overflow")
        }
        if hasBadge {
            try assertLayout(geom.padR == 10.0, "\(label): expected optical padR=10.0 with badge, got \(geom.padR)")
            let prevRight = effHint.isEmpty ? geom.waveFrame.maxX : geom.hintFrame.maxX
            try assertLayout(prevRight < geom.badgeFrame.minX, "\(label): badgeFrame overlaps previous segment")
            try assertLayout(geom.badgeFrame.width >= badgeSz.width, "\(label): badgeFrame overflow")
            try assertLayout(geom.badgeFrame.maxX <= geom.pillW - geom.padR, "\(label): badgeFrame right padding")
        } else {
            try assertLayout(geom.padR == 16.0, "\(label): expected padR=16.0 without badge, got \(geom.padR)")
            try assertLayout(geom.badgeFrame == .zero, "\(label): unexpected badgeFrame when bgCount=0")
            let lastRight = effHint.isEmpty ? geom.waveFrame.maxX : geom.hintFrame.maxX
            try assertLayout(lastRight <= geom.pillW - geom.padR, "\(label): hintFrame right padding")
        }

        let pxW = Int(round(geom.pillW * scale))
        let pxH = Int(round(geom.pillH * scale))
        guard let rep = NSBitmapImageRep(
            bitmapDataPlanes: nil,
            pixelsWide: pxW,
            pixelsHigh: pxH,
            bitsPerSample: 8,
            samplesPerPixel: 4,
            hasAlpha: true,
            isPlanar: false,
            colorSpaceName: .deviceRGB,
            bytesPerRow: 0,
            bitsPerPixel: 0
        ), let ctx = NSGraphicsContext(bitmapImageRep: rep) else {
            throw NSError(domain: "SelfCheck", code: 11, userInfo: [NSLocalizedDescriptionKey: "\(label): failed to allocate offscreen bitmap"])
        }
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = ctx
        defer { NSGraphicsContext.restoreGraphicsState() }
        ctx.cgContext.scaleBy(x: scale, y: scale)
        ctx.cgContext.clear(CGRect(x: 0.0, y: 0.0, width: geom.pillW, height: geom.pillH))

        let capsule = NSBezierPath(roundedRect: NSRect(x: 0.5, y: 0.5, width: geom.pillW - 1.0, height: geom.pillH - 1.0), xRadius: (geom.pillH - 1.0) / 2.0, yRadius: (geom.pillH - 1.0) / 2.0)
        bgCol.setFill()
        capsule.fill()
        borderCol.setStroke()
        capsule.lineWidth = 1.0
        capsule.stroke()

        durAttr.draw(in: geom.durFrame)
        let waveView = WaveBarsView(frame: NSRect(origin: .zero, size: geom.waveFrame.size))
        waveView.activeColor = waveActiveCol
        waveView.quietColor = waveQuietCol
        waveView.barNorms = barNorms
        ctx.cgContext.saveGState()
        ctx.cgContext.translateBy(x: geom.waveFrame.minX, y: geom.waveFrame.minY)
        waveView.draw(waveView.bounds)
        ctx.cgContext.restoreGState()
        if !effHint.isEmpty {
            hintAttr.draw(in: NSRect(x: geom.hintFrame.minX + 2.0, y: geom.hintFrame.minY, width: max(1.0, geom.hintFrame.width - 2.0), height: geom.hintFrame.height))
        }
        if hasBadge {
            let bPath = NSBezierPath(roundedRect: geom.badgeFrame, xRadius: geom.badgeFrame.height / 2.0, yRadius: geom.badgeFrame.height / 2.0)
            badgeBgCol.setFill()
            bPath.fill()
            badgeBorderCol.setStroke()
            bPath.lineWidth = 1.0
            bPath.stroke()
            let drawBadgeRect = NSRect(x: geom.badgeFrame.minX, y: geom.badgeFrame.minY + geom.badgeLabelFrame.minY, width: geom.badgeFrame.width, height: geom.badgeLabelFrame.height)
            badgeAttr.draw(in: drawBadgeRect)
        }
        ctx.flushGraphics()

        guard let data = rep.bitmapData else {
            throw NSError(domain: "SelfCheck", code: 12, userInfo: [NSLocalizedDescriptionKey: "\(label): missing bitmapData"])
        }
        let bpr = rep.bytesPerRow
        let spp = rep.samplesPerPixel
        try assertLayout(data[3] == 0, "\(label): top-left corner alpha not 0")
        let bgX = max(3, min(pxW - 4, Int(round(geom.padL * 0.5 * scale))))
        let bgIdx = (pxH / 2) * bpr + bgX * spp
        try assertLayout(Int(data[bgIdx + 3]) >= 180, "\(label): interior pixel unexpectedly transparent")
        let bgR = Int(data[bgIdx]), bgG = Int(data[bgIdx + 1]), bgB = Int(data[bgIdx + 2])
        try assertLayout(regionHasDistinctForeground(data: data, bpr: bpr, spp: spp, pxW: pxW, pxH: pxH, rect: geom.durFrame, scale: scale, bgR: bgR, bgG: bgG, bgB: bgB), "\(label): durFrame blank")
        try assertLayout(regionHasDistinctForeground(data: data, bpr: bpr, spp: spp, pxW: pxW, pxH: pxH, rect: geom.waveFrame, scale: scale, bgR: bgR, bgG: bgG, bgB: bgB), "\(label): waveFrame blank")
        if verifyPerBar {
            for idx in 0..<9 {
                let norm = (idx < barNorms.count) ? min(1.0, max(0.0, barNorms[idx])) : 0.0
                let bx = geom.waveFrame.minX + CGFloat(idx) * (WaveBarsView.barWidth + WaveBarsView.barGap)
                let barRect = NSRect(x: bx, y: geom.waveFrame.minY, width: WaveBarsView.barWidth, height: geom.waveFrame.height)
                let kind = norm > 0.01 ? "active" : "quiet"
                try assertLayout(
                    regionHasDistinctForeground(data: data, bpr: bpr, spp: spp, pxW: pxW, pxH: pxH, rect: barRect, scale: scale, bgR: bgR, bgG: bgG, bgB: bgB),
                    "\(label): wave bar[\(idx)] (\(kind), norm=\(norm)) invisible"
                )
            }
        }
        if !effHint.isEmpty {
            try assertLayout(regionHasDistinctForeground(data: data, bpr: bpr, spp: spp, pxW: pxW, pxH: pxH, rect: geom.hintFrame, scale: scale, bgR: bgR, bgG: bgG, bgB: bgB), "\(label): hintFrame blank")
        }
        if hasBadge {
            try assertLayout(regionHasDistinctForeground(data: data, bpr: bpr, spp: spp, pxW: pxW, pxH: pxH, rect: geom.badgeFrame, scale: scale, bgR: bgR, bgG: bgG, bgB: bgB), "\(label): badgeFrame blank")
        }
    }

    func renderAndVerifyStatus(
        label: String,
        state: String,
        customText: String,
        explicitLayer: String,
        zh: Bool,
        visibleW: CGFloat,
        scale: CGFloat,
        holdCancelPreview: Bool = false,
        position: String = "bottom",
        visibleH: CGFloat = 900.0,
        visibleOriginX: CGFloat = 0.0,
        visibleOriginY: CGFloat = 0.0,
        expectTruncated: Bool = false
    ) throws {
        _ = try renderStatusPillBitmap(
            label: label,
            state: state,
            customText: customText,
            explicitLayer: explicitLayer,
            zh: zh,
            visibleW: visibleW,
            visibleH: visibleH,
            visibleOriginX: visibleOriginX,
            visibleOriginY: visibleOriginY,
            scale: scale,
            position: position,
            holdCancelPreview: holdCancelPreview,
            expectTruncated: expectTruncated
        )
    }

    var cases = 0
    let scaleSpecs: [(scale: CGFloat, width: CGFloat)] = [(1.0, 1280.0), (2.0, 1440.0)]
    let enRecTexts = [
        "● Listening… (press Right Ctrl to end)",
        "● Listening… (release Right Ctrl to end)",
        "● Listening… (press Right Option to end)",
        "● Listening… (release ScrollLock to end)",
    ]
    let zhRecTexts = [
        "● 录音中… (按右 Ctrl 结束)",
        "● 录音中… (松开右 Ctrl 结束)",
        "● 录音中… (按右 Option 结束)",
        "● 录音中… (松开 ScrollLock 结束)",
    ]
    let mainStates = ["recognizing", "processing", "refining", "done", "copied"]
    let toastStates = [
        "cancelled", "empty", "no_mic", "mic_unavailable", "initial_silence", "mic_no_stream",
        "mic_permission", "mic_disconnected", "audio_recovered", "paste_failed", "error",
    ]

    for spec in scaleSpecs {
        for zh in [false, true] {
            let langTag = zh ? "zh" : "en"
            let recTexts = zh ? zhRecTexts : enRecTexts
            for (rIdx, recTxt) in recTexts.enumerated() {
                let dur = (rIdx == 0) ? 0 : ((rIdx == 1) ? 59 : ((rIdx == 2) ? 65 : 605))
                for bg in [0, 1, 2] {
                    try renderAndVerifyWave(
                        label: "mac_rec_\(langTag)_s\(Int(spec.scale))_k\(rIdx)_bg\(bg)",
                        text: recTxt,
                        elapsedSec: dur,
                        maxDurSec: 0,
                        warnRemSec: 0,
                        bgCount: bg,
                        zh: zh,
                        visibleW: spec.width,
                        scale: spec.scale
                    )
                    cases += 1
                }
            }
            let mixedWaveNorms: [CGFloat] = [0.0, 0.005, 0.01, 0.25, 0.75, 1.0, 0.0, 0.01, 0.0]
            try renderAndVerifyWave(
                label: "mac_rec_wave_mixed_\(langTag)_s\(Int(spec.scale))",
                text: recTexts[0],
                elapsedSec: 5,
                maxDurSec: 0,
                warnRemSec: 0,
                bgCount: 0,
                zh: zh,
                visibleW: spec.width,
                scale: spec.scale,
                barNorms: mixedWaveNorms,
                verifyPerBar: true
            )
            cases += 1
            try renderAndVerifyWave(
                label: "mac_warn_wave_mixed_\(langTag)_s\(Int(spec.scale))",
                text: recTexts[0],
                elapsedSec: 55,
                maxDurSec: 60,
                warnRemSec: 15,
                bgCount: 0,
                zh: zh,
                visibleW: spec.width,
                scale: spec.scale,
                barNorms: mixedWaveNorms,
                verifyPerBar: true
            )
            cases += 1
            try renderAndVerifyWave(
                label: "mac_warn12_\(langTag)_s\(Int(spec.scale))",
                text: recTexts[0],
                elapsedSec: 48,
                maxDurSec: 60,
                warnRemSec: 15,
                bgCount: 0,
                zh: zh,
                visibleW: spec.width,
                scale: spec.scale
            )
            cases += 1
            try renderAndVerifyWave(
                label: "mac_warn5_bg2_\(langTag)_s\(Int(spec.scale))",
                text: recTexts[2],
                elapsedSec: 55,
                maxDurSec: 60,
                warnRemSec: 15,
                bgCount: 2,
                zh: zh,
                visibleW: spec.width,
                scale: spec.scale
            )
            cases += 1
            try renderAndVerifyWave(
                label: "mac_rec_hold_\(langTag)_s\(Int(spec.scale))",
                text: recTexts[0],
                elapsedSec: 12,
                maxDurSec: 0,
                warnRemSec: 0,
                bgCount: 0,
                zh: zh,
                visibleW: spec.width,
                scale: spec.scale,
                holdCancelPreview: true
            )
            cases += 1
            try renderAndVerifyWave(
                label: "mac_rec_hold_bg2_\(langTag)_s\(Int(spec.scale))",
                text: recTexts[2],
                elapsedSec: 65,
                maxDurSec: 600,
                warnRemSec: 15,
                bgCount: 2,
                zh: zh,
                visibleW: spec.width,
                scale: spec.scale,
                holdCancelPreview: true
            )
            cases += 1
            try renderAndVerifyWave(
                label: "mac_rec_hold_warn_\(langTag)_s\(Int(spec.scale))",
                text: recTexts[0],
                elapsedSec: 55,
                maxDurSec: 60,
                warnRemSec: 15,
                bgCount: 1,
                zh: zh,
                visibleW: spec.width,
                scale: spec.scale,
                holdCancelPreview: true
            )
            cases += 1
            try renderAndVerifyStatus(
                label: "mac_main_recognizing_hold_\(langTag)_s\(Int(spec.scale))",
                state: "recognizing",
                customText: "",
                explicitLayer: "main",
                zh: zh,
                visibleW: spec.width,
                scale: spec.scale,
                holdCancelPreview: true
            )
            cases += 1
            try renderAndVerifyStatus(
                label: "mac_main_refining_hold_\(langTag)_s\(Int(spec.scale))",
                state: "refining",
                customText: "",
                explicitLayer: "main",
                zh: zh,
                visibleW: spec.width,
                scale: spec.scale,
                holdCancelPreview: true
            )
            cases += 1

            for st in mainStates {
                try renderAndVerifyStatus(
                    label: "mac_main_\(st)_\(langTag)_s\(Int(spec.scale))",
                    state: st,
                    customText: "",
                    explicitLayer: "main",
                    zh: zh,
                    visibleW: spec.width,
                    scale: spec.scale
                )
                cases += 1
            }
            try renderAndVerifyStatus(
                label: "mac_main_cancelling_\(langTag)_s\(Int(spec.scale))",
                state: "processing",
                customText: zh ? "○ 正在取消…" : "○ Cancelling…",
                explicitLayer: "main",
                zh: zh,
                visibleW: spec.width,
                scale: spec.scale
            )
            cases += 1

            for tst in toastStates {
                try renderAndVerifyStatus(
                    label: "mac_toast_\(tst)_\(langTag)_s\(Int(spec.scale))",
                    state: tst,
                    customText: "",
                    explicitLayer: "toast",
                    zh: zh,
                    visibleW: spec.width,
                    scale: spec.scale
                )
                cases += 1
            }
            try renderAndVerifyStatus(
                label: "mac_toast_copied_\(langTag)_s\(Int(spec.scale))",
                state: "copied",
                customText: "",
                explicitLayer: "toast",
                zh: zh,
                visibleW: spec.width,
                scale: spec.scale
            )
            cases += 1

            for cst in ["max_duration", "max_duration_warn", "initial_silence", "no_mic", "mic_permission", "queue_full", "missing_asr_key", "config_drift", "capture_failed", "mic_disconnected", "mic_unavailable", "mic_no_stream", "error_retry", "error", "asr_empty_retry", "asr_empty", "paste_failed_retry", "paste_failed", "partial_asr", "partial_asr_unsaved", "partial_asr_copied", "partial_asr_copied_unsaved"] {
                try renderAndVerifyStatus(
                    label: "mac_center_\(cst)_\(langTag)_s\(Int(spec.scale))",
                    state: cst,
                    customText: "",
                    explicitLayer: "toast",
                    zh: zh,
                    visibleW: spec.width,
                    scale: spec.scale,
                    position: "center",
                    visibleH: 900.0
                )
                cases += 1
            }
            // Negative-coordinate secondary screen + narrow workspace + overlong truncation check
            try renderAndVerifyStatus(
                label: "mac_center_neg_screen_\(langTag)_s\(Int(spec.scale))",
                state: "max_duration",
                customText: "",
                explicitLayer: "toast",
                zh: zh,
                visibleW: 1280.0,
                scale: spec.scale,
                position: "center",
                visibleH: 800.0,
                visibleOriginX: -1280.0,
                visibleOriginY: -100.0
            )
            cases += 1
            try renderAndVerifyStatus(
                label: "mac_center_narrow_\(langTag)_s\(Int(spec.scale))",
                state: "no_mic",
                customText: "",
                explicitLayer: "toast",
                zh: zh,
                visibleW: 520.0,
                scale: spec.scale,
                position: "center",
                visibleH: 720.0
            )
            cases += 1
            try renderAndVerifyStatus(
                label: "mac_center_truncate_\(langTag)_s\(Int(spec.scale))",
                state: "wayland_scope_unsupported",
                customText: zh
                    ? "✕ Wayland 全局快捷键无法校验应用范围，请设 scope=\"all\" 或用 tmux 快捷键（这是一段用于验收单行尾部省略号截断效果的超长中文告警提示文案示例）"
                    : "✕ Wayland hotkey cannot check app scope; set scope=\"all\" or use tmux hotkey — extra long suffix to verify single-line tail truncation at maxW=600pt",
                explicitLayer: "toast",
                zh: zh,
                visibleW: spec.width,
                scale: spec.scale,
                position: "center",
                visibleH: 900.0,
                expectTruncated: true
            )
            cases += 1
        }
    }

    // Verify single-slot toast replacement & clearMain/clearToast invariants through production HudPillController.update(...)
    let ctrl = HudPillController(hotkeyLabel: "右 Ctrl", hotkeyLabelEn: "Right Ctrl", isPtt: false, headless: true)
    defer { ctrl.close() }
    ctrl.update(state: "recording", customText: "", durationMs: 0, bgCount: 2)
    try assertLayout(ctrl.debugMainVisible && ctrl.debugMainBgCount == 2 && !ctrl.debugToastVisible && ctrl.debugToastSlotCount == 0, "slot init recording bg=2")
    for (idx, (tst, expMs)) in [("initial_silence", 0), ("mic_no_stream", 4500), ("max_duration", 5000), ("copied", 5000), ("cancelled", 1600), ("audio_recovered", 2400)].enumerated() {
        ctrl.update(state: tst, customText: "", durationMs: 0, layer: "toast", clearMain: false)
        try assertLayout(
            ctrl.debugToastSlotCount == 1
                && ctrl.debugToastVisible
                && ctrl.debugToastUpdateCount == idx + 1
                && ctrl.debugToastLastAutoHideMs == expMs
                && !ctrl.debugToastLastText.isEmpty
                && ctrl.debugMainVisible,
            "slot toast in-place replace \(tst)"
        )
    }
    ctrl.update(state: "recording", customText: "", durationMs: 0, clearToast: false, bgCount: 1)
    try assertLayout(ctrl.debugMainVisible && ctrl.debugMainBgCount == 1 && ctrl.debugToastVisible && ctrl.debugToastSlotCount == 1, "slot recording bg 2->1 keeps toast")
    ctrl.update(state: "recording", customText: "", durationMs: 0, clearToast: false, bgCount: 0)
    try assertLayout(ctrl.debugMainVisible && ctrl.debugMainBgCount == 0 && ctrl.debugToastVisible && ctrl.debugToastSlotCount == 1, "slot recording bg 1->0 keeps toast")
    ctrl.update(state: "cancelled", customText: "", durationMs: 0, layer: "toast", clearMain: true)
    try assertLayout(!ctrl.debugMainVisible && ctrl.debugMainBgCount == 0 && ctrl.debugToastVisible && ctrl.debugToastSlotCount == 1, "slot clearMain hides main keeps toast")
    ctrl.update(state: "hide_toast", customText: "", durationMs: 0)
    try assertLayout(!ctrl.debugMainVisible && !ctrl.debugToastVisible && ctrl.debugToastSlotCount == 1, "slot hide_toast clears toast")
    ctrl.update(state: "initial_silence", customText: "", durationMs: 0, layer: "toast", clearMain: false)
    try assertLayout(ctrl.debugToastVisible && ctrl.debugToastLastAutoHideMs == 0 && ctrl.debugToastSlotCount == 1, "slot re-show persistent initial_silence reuses single slot")
    ctrl.update(state: "hide_toast", customText: "", durationMs: 0)
    try assertLayout(!ctrl.debugToastVisible && ctrl.debugToastSlotCount == 1, "slot hide_toast clears persistent initial_silence")
    ctrl.update(state: "mic_no_stream", customText: "", durationMs: 0, layer: "toast", clearMain: false)
    try assertLayout(ctrl.debugToastVisible && ctrl.debugToastLastAutoHideMs == 4500 && ctrl.debugToastSlotCount == 1, "slot re-show toast reuses single slot")
    ctrl.update(state: "recording", customText: "", durationMs: 0, clearToast: nil, bgCount: 0)
    try assertLayout(ctrl.debugMainVisible && !ctrl.debugToastVisible, "slot fresh recording default clearToast clears toast")

    // Verify hold-to-cancel preview activates ONLY on cancellable main states and restores cleanly
    ctrl.update(state: "recording", customText: "● 录音中… (按右 Ctrl 结束)", durationMs: 0, clearToast: false, bgCount: 2)
    ctrl.update(state: "audio_recovered", customText: "", durationMs: 0, layer: "toast", clearMain: false)
    ctrl.setHoldCancelPreview(true)
    try assertLayout(ctrl.debugHoldPreviewActive && ctrl.debugMainEffectiveHint == formatHoldCancelHint(zh: true) && ctrl.debugMainBgCount == 2 && ctrl.debugToastVisible, "slot recording hold preview zh")
    ctrl.setHoldCancelPreview(false)
    try assertLayout(!ctrl.debugHoldPreviewActive && ctrl.debugMainEffectiveHint != formatHoldCancelHint(zh: true) && ctrl.debugMainBgCount == 2 && ctrl.debugToastVisible, "slot recording hold preview restore")

    ctrl.update(state: "refining", customText: "◈ Refining…", durationMs: 0, layer: "main", clearToast: false)
    ctrl.setHoldCancelPreview(true)
    try assertLayout(ctrl.debugHoldPreviewActive && ctrl.debugMainEffectiveHint == "(\(formatHoldCancelHint(zh: false)))", "slot refining hold preview en")
    ctrl.setHoldCancelPreview(false)
    try assertLayout(!ctrl.debugHoldPreviewActive && ctrl.debugMainEffectiveHint.isEmpty, "slot refining hold preview restore")

    ctrl.update(state: "done", customText: "", durationMs: 900, layer: "main", clearToast: false)
    ctrl.setHoldCancelPreview(true)
    try assertLayout(!ctrl.debugHoldPreviewActive, "slot done ignores hold preview")
    ctrl.update(state: "copied", customText: "", durationMs: 5000, layer: "main", clearToast: false)
    ctrl.setHoldCancelPreview(true)
    try assertLayout(!ctrl.debugHoldPreviewActive, "slot copied ignores hold preview")

    ctrl.update(state: "hide_all", customText: "", durationMs: 0)
    ctrl.setHoldCancelPreview(true)
    try assertLayout(!ctrl.debugMainVisible && !ctrl.debugToastVisible && !ctrl.debugHoldPreviewActive, "slot hide_all clears both")

    // Verify dual-screen re-anchor ONLY on terminal failure toasts with clearMain=true,
    // bypassing both main HUD and prior toast anchor inheritance while preserving concurrent anchor invariants.
    let screen1 = NSRect(x: 0.0, y: 0.0, width: 1440.0, height: 900.0)
    let screen2 = NSRect(x: 1440.0, y: 0.0, width: 2560.0, height: 1440.0)
    var activeScreen: (scale: CGFloat, visibleFrame: NSRect) = (2.0, screen1)
    let anchorCtrl = HudPillController(hotkeyLabel: "右 Ctrl", hotkeyLabelEn: "Right Ctrl", isPtt: false, headless: true)
    anchorCtrl.debugHeadlessScreenProvider = { activeScreen }
    defer { anchorCtrl.close() }

    // 1) Start recording on screen1
    anchorCtrl.update(state: "recording", customText: "", durationMs: 0, bgCount: 1)
    try assertLayout(anchorCtrl.debugMainVisible && anchorCtrl.debugAnchoredVisibleFrame == screen1 && anchorCtrl.debugAnchoredScale == 2.0, "reanchor init recording on screen1")

    // 2) Switch foreground to screen2 while recording continues -> concurrent failure (clearMain=false) MUST stay anchored on screen1
    activeScreen = (1.0, screen2)
    anchorCtrl.update(state: "error_retry", customText: "", durationMs: 0, layer: "toast", clearMain: false)
    try assertLayout(
        anchorCtrl.debugMainVisible
            && anchorCtrl.debugToastVisible
            && anchorCtrl.debugToastLastAutoHideMs == 15000
            && anchorCtrl.debugAnchoredVisibleFrame == screen1
            && anchorCtrl.debugAnchoredScale == 2.0,
        "reanchor concurrent error_retry (clearMain=false) preserves screen1 anchor"
    )

    // 3) Non-failure toast (cancelled) with clearMain=true while main+toast are on screen1 MUST NOT re-anchor to screen2
    anchorCtrl.update(state: "cancelled", customText: "", durationMs: 0, layer: "toast", clearMain: true)
    try assertLayout(
        !anchorCtrl.debugMainVisible
            && anchorCtrl.debugToastVisible
            && anchorCtrl.debugAnchoredVisibleFrame == screen1
            && anchorCtrl.debugAnchoredScale == 2.0,
        "reanchor non-failure cancelled (clearMain=true) keeps screen1 anchor"
    )

    // 4) Terminal failure (error_retry) with clearMain=true while BOTH main (recognizing) AND prior toast are on screen1
    //    MUST bypass both anchor sources and re-anchor to screen2, hiding main and reusing single toast slot
    activeScreen = (2.0, screen1)
    anchorCtrl.update(state: "hide_all", customText: "", durationMs: 0)
    anchorCtrl.update(state: "recognizing", customText: "", durationMs: 0, layer: "main")
    anchorCtrl.update(state: "initial_silence", customText: "", durationMs: 0, layer: "toast", clearMain: false)
    try assertLayout(anchorCtrl.debugMainVisible && anchorCtrl.debugToastVisible && anchorCtrl.debugAnchoredVisibleFrame == screen1, "reanchor setup main+toast on screen1")
    activeScreen = (1.0, screen2)
    anchorCtrl.update(state: "error_retry", customText: "", durationMs: 0, layer: "toast", clearMain: true)
    try assertLayout(
        !anchorCtrl.debugMainVisible
            && anchorCtrl.debugToastVisible
            && anchorCtrl.debugToastSlotCount == 1
            && anchorCtrl.debugToastLastAutoHideMs == 15000
            && anchorCtrl.debugAnchoredVisibleFrame == screen2
            && anchorCtrl.debugAnchoredScale == 1.0,
        "reanchor terminal error_retry (clearMain=true) bypasses main+toast anchor to screen2"
    )

    // 5) Terminal failure (partial_asr_copied) with clearMain=true when ONLY prior toast is visible on screen2
    //    MUST bypass prior toast anchor and re-anchor to screen1
    activeScreen = (2.0, screen1)
    anchorCtrl.update(state: "partial_asr_copied", customText: "", durationMs: 0, layer: "toast", clearMain: true)
    try assertLayout(
        !anchorCtrl.debugMainVisible
            && anchorCtrl.debugToastVisible
            && anchorCtrl.debugToastSlotCount == 1
            && anchorCtrl.debugToastLastAutoHideMs == 15000
            && anchorCtrl.debugAnchoredVisibleFrame == screen1
            && anchorCtrl.debugAnchoredScale == 2.0,
        "reanchor terminal partial_asr_copied (clearMain=true) bypasses prior toast anchor to screen1"
    )
    for tfSt in ["error_retry", "error", "asr_empty_retry", "asr_empty", "paste_failed_retry", "paste_failed", "partial_asr", "partial_asr_unsaved", "partial_asr_copied", "partial_asr_copied_unsaved"] {
        try assertLayout(isTerminalFailureToastState(tfSt), "missing terminal failure state \(tfSt)")
        anchorCtrl.update(state: tfSt, customText: "", durationMs: 0, position: "center", layer: "toast", clearMain: true)
        try assertLayout(
            anchorCtrl.debugToastVisible
                && anchorCtrl.debugToastLastAutoHideMs == 15000
                && anchorCtrl.debugLastToastPosition == "center",
            "centered terminal failure duration != 15000 for \(tfSt)"
        )
    }

    // 6) Background AX anchor correction generation guard across terminal failure re-anchor + hideMain():
    //    stale pre-reanchor gen MUST NOT overwrite screen2 anchor; current gen after hideMain() MUST still apply
    //    while toast remains visible on the same window, and MUST stop applying after hideToast().
    var activeWin: (pid: Int, windowId: Int) = (100, 10)
    let axCtrl = HudPillController(hotkeyLabel: "右 Ctrl", hotkeyLabelEn: "Right Ctrl", isPtt: false, headless: true)
    axCtrl.debugHeadlessScreenProvider = { activeScreen }
    axCtrl.debugHeadlessAnchorWindowProvider = { activeWin }
    defer { axCtrl.close() }

    activeScreen = (2.0, screen1)
    activeWin = (100, 10)
    axCtrl.update(state: "recognizing", customText: "", durationMs: 0, layer: "main")
    let staleGen = axCtrl.debugAnchorSessionGen
    try assertLayout(axCtrl.debugMainVisible && axCtrl.debugAnchoredVisibleFrame == screen1, "ax-guard init recognizing on screen1")

    activeScreen = (1.0, screen2)
    activeWin = (200, 20)
    axCtrl.update(state: "error_retry", customText: "", durationMs: 0, layer: "toast", clearMain: true)
    let freshGen = axCtrl.debugAnchorSessionGen
    try assertLayout(
        !axCtrl.debugMainVisible
            && axCtrl.debugToastVisible
            && freshGen != staleGen
            && axCtrl.debugAnchoredVisibleFrame == screen2,
        "ax-guard terminal failure advanced gen and kept toast visible after hideMain"
    )
    // Stale AX callback from pre-reanchor session MUST be ignored
    let staleApplied = axCtrl.debugApplyHeadlessAxAnchorCorrection(
        sessionGen: staleGen,
        pid: 100,
        windowId: 10,
        livePid: 100,
        liveWindowId: 10,
        correctedScale: 2.0,
        correctedFrame: screen1
    )
    try assertLayout(!staleApplied && axCtrl.debugAnchoredVisibleFrame == screen2, "ax-guard rejects stale pre-reanchor generation")
    // Current gen with drifted live window MUST be ignored
    let driftedApplied = axCtrl.debugApplyHeadlessAxAnchorCorrection(
        sessionGen: freshGen,
        pid: 200,
        windowId: 20,
        livePid: 200,
        liveWindowId: 99,
        correctedScale: 2.0,
        correctedFrame: screen1
    )
    try assertLayout(!driftedApplied && axCtrl.debugAnchoredVisibleFrame == screen2, "ax-guard rejects drifted live window")
    // Current gen after hideMain() with matching live window MUST still refine toast anchor
    let screen2Refined = NSRect(x: 1440.0, y: 24.0, width: 2560.0, height: 1416.0)
    let freshApplied = axCtrl.debugApplyHeadlessAxAnchorCorrection(
        sessionGen: freshGen,
        pid: 200,
        windowId: 20,
        livePid: 200,
        liveWindowId: 20,
        correctedScale: 1.5,
        correctedFrame: screen2Refined
    )
    try assertLayout(freshApplied && axCtrl.debugAnchoredVisibleFrame == screen2Refined && axCtrl.debugAnchoredScale == 1.5, "ax-guard applies current gen correction after hideMain while toast visible")
    // Stale AX callback with SAME (pid, windowId) but expired generation MUST be ignored
    activeScreen = (2.0, screen1)
    activeWin = (200, 20)
    axCtrl.update(state: "hide_all", customText: "", durationMs: 0)
    axCtrl.update(state: "recognizing", customText: "", durationMs: 0, layer: "main")
    let sameWinStaleGen = axCtrl.debugAnchorSessionGen
    activeScreen = (1.0, screen2)
    axCtrl.update(state: "error_retry", customText: "", durationMs: 0, layer: "toast", clearMain: true)
    let sameWinFreshGen = axCtrl.debugAnchorSessionGen
    try assertLayout(
        !axCtrl.debugMainVisible
            && axCtrl.debugToastVisible
            && sameWinFreshGen != sameWinStaleGen
            && axCtrl.debugAnchoredVisibleFrame == screen2,
        "ax-guard same-window reanchor advanced gen"
    )
    let sameWinStaleApplied = axCtrl.debugApplyHeadlessAxAnchorCorrection(
        sessionGen: sameWinStaleGen,
        pid: 200,
        windowId: 20,
        livePid: 200,
        liveWindowId: 20,
        correctedScale: 2.0,
        correctedFrame: screen1
    )
    try assertLayout(!sameWinStaleApplied && axCtrl.debugAnchoredVisibleFrame == screen2, "ax-guard rejects same-(pid,windowId) stale generation")

    // After hideToast() hides last visible HUD, current gen MUST no longer apply
    axCtrl.update(state: "hide_toast", customText: "", durationMs: 0)
    let afterHideApplied = axCtrl.debugApplyHeadlessAxAnchorCorrection(
        sessionGen: sameWinFreshGen,
        pid: 200,
        windowId: 20,
        livePid: 200,
        liveWindowId: 20,
        correctedScale: 2.0,
        correctedFrame: screen1
    )
    try assertLayout(!afterHideApplied && !axCtrl.debugToastVisible, "ax-guard rejects correction after hideToast")

    // 7) Centered toast multi-screen anchor isolation:
    //    - Main pill stays anchored on screen1 while centered toast opens on foreground screen2.
    //    - Main pill updates (bgCount, hold preview, recognizing/refining, AX anchor correction) MUST NOT
    //      move the centered toast or overwrite its position/frame.
    //    - Switching back to a normal bottom toast restores regular anchor semantics.
    //    - Fresh recording on screen1 while centered toast is visible on screen2 refreshes main anchor to screen1.
    activeScreen = (2.0, screen1)
    activeWin = (100, 10)
    axCtrl.update(state: "hide_all", customText: "", durationMs: 0)
    axCtrl.update(state: "recording", customText: "", durationMs: 0, position: "bottom", bgCount: 2)
    let mainGenBeforeCenter = axCtrl.debugAnchorSessionGen
    try assertLayout(axCtrl.debugAnchoredVisibleFrame == screen1 && axCtrl.debugAnchoredScale == 2.0, "center-iso init main on screen1")

    activeScreen = (1.0, screen2)
    activeWin = (200, 20)
    axCtrl.update(state: "initial_silence", customText: "", durationMs: 0, position: "center", layer: "toast", clearMain: false)
    let centerFrameInitial = axCtrl.debugToastFrame
    try assertLayout(
        axCtrl.debugMainVisible
            && axCtrl.debugToastVisible
            && axCtrl.debugToastUsesOwnAnchor
            && axCtrl.debugLastToastPosition == "center"
            && axCtrl.debugToastAnchoredVisibleFrame == screen2
            && axCtrl.debugToastAnchoredScale == 1.0
            && axCtrl.debugAnchoredVisibleFrame == screen1
            && axCtrl.debugAnchoredScale == 2.0
            && axCtrl.debugAnchorSessionGen == mainGenBeforeCenter
            && centerFrameInitial.height >= 52.0
            && abs(centerFrameInitial.midY - (screen2.maxY - screen2.height * 0.45)) <= 1.0,
        "center-iso centered toast uses own screen2 anchor without touching main screen1 anchor"
    )

    // Main pill bgCount update + hold preview + state transitions MUST NOT move centered toast
    axCtrl.update(state: "recording", customText: "", durationMs: 0, position: "bottom", clearToast: false, bgCount: 1)
    axCtrl.setHoldCancelPreview(true)
    axCtrl.setHoldCancelPreview(false)
    axCtrl.update(state: "recognizing", customText: "", durationMs: 0, position: "bottom", layer: "main", clearToast: false)
    axCtrl.update(state: "refining", customText: "", durationMs: 0, position: "bottom", layer: "main", clearToast: false)
    // Main AX correction on screen1 must also leave centered toast untouched on screen2
    let screen1Refined = NSRect(x: 0.0, y: 24.0, width: 1440.0, height: 876.0)
    _ = axCtrl.debugApplyHeadlessAxAnchorCorrection(
        sessionGen: mainGenBeforeCenter,
        pid: 100,
        windowId: 10,
        livePid: 100,
        liveWindowId: 10,
        correctedScale: 2.0,
        correctedFrame: screen1Refined
    )
    try assertLayout(
        axCtrl.debugToastUsesOwnAnchor
            && axCtrl.debugLastToastPosition == "center"
            && axCtrl.debugToastAnchoredVisibleFrame == screen2
            && axCtrl.debugToastFrame == centerFrameInitial,
        "center-iso main updates & AX correction leave centered toast immovable on screen2"
    )

    // Returning to normal bottom toast restores regular anchor semantics
    axCtrl.update(state: "audio_recovered", customText: "", durationMs: 0, position: "bottom", layer: "toast", clearMain: false)
    try assertLayout(
        !axCtrl.debugToastUsesOwnAnchor
            && axCtrl.debugLastToastPosition == "bottom"
            && axCtrl.debugToastAnchoredVisibleFrame == screen1Refined
            && axCtrl.debugToastFrame.height < 52.0,
        "center-iso switching back to bottom toast restores regular anchor and size"
    )

    // Centered toast visible alone on screen2 MUST NOT block fresh recording on screen1 from refreshing main anchor
    axCtrl.update(state: "hide_all", customText: "", durationMs: 0)
    activeScreen = (1.0, screen2)
    axCtrl.update(state: "max_duration", customText: "", durationMs: 0, position: "center", layer: "toast", clearMain: false)
    try assertLayout(!axCtrl.debugMainVisible && axCtrl.debugToastVisible && axCtrl.debugToastUsesOwnAnchor && axCtrl.debugToastAnchoredVisibleFrame == screen2, "center-iso solo centered toast on screen2")
    activeScreen = (2.0, screen1)
    axCtrl.update(state: "recording", customText: "", durationMs: 0, position: "bottom", clearToast: false, bgCount: 0)
    try assertLayout(
        axCtrl.debugMainVisible
            && axCtrl.debugAnchoredVisibleFrame == screen1
            && axCtrl.debugAnchoredScale == 2.0
            && axCtrl.debugToastVisible
            && axCtrl.debugToastAnchoredVisibleFrame == screen2,
        "center-iso fresh recording refreshes main anchor to screen1 despite solo centered toast on screen2"
    )

    // 8) Native last-15s centered countdown toast lifecycle (host monotonic clock, zero IPC storm):
    //    - Decoupled from bottom-pill dynamic warnRemainSec: triggers only when maxDuration > 15 and remain <= 15
    //    - Updates once per integer second down to 1s (clamped >=1s, no 0s flicker)
    //    - Suppresses non-center toasts (clearMain=false) while allowing initial_silence preemption + recovery
    //    - Dismisses immediately on early stop, allows cancelled (clearMain=true), seamlessly transitions to max_duration
    try assertLayout(formatMaxDurationWarnText(15, zh: true) == "! 即将达最长时长，15s 后自动停止", "countdown copy zh 15s")
    try assertLayout(formatMaxDurationWarnText(1, zh: false) == "! Max duration soon — stopping in 1s", "countdown copy en 1s")
    try assertLayout(formatMaxDurationWarnText(0, zh: true) == "! 即将达最长时长，1s 后自动停止", "countdown copy clamp 0->1")

    axCtrl.update(state: "hide_all", customText: "", durationMs: 0)
    axCtrl.update(state: "recording", customText: "● 录音中… (按右 Ctrl 结束)", durationMs: 0, position: "bottom", maxDurationSec: 60, warnRemainSec: 15)
    axCtrl.debugStepHeadlessRecording(elapsedSec: 44)
    try assertLayout(!axCtrl.debugToastVisible, "countdown must stay hidden before warn window")

    axCtrl.debugStepHeadlessRecording(elapsedSec: 45)
    let warnUpd15 = axCtrl.debugToastUpdateCount
    try assertLayout(
        axCtrl.debugToastVisible
            && axCtrl.debugToastState == "max_duration_warn"
            && axCtrl.debugLastToastPosition == "center"
            && axCtrl.debugToastLastAutoHideMs == 15000
            && axCtrl.debugToastLastText == formatMaxDurationWarnText(15, zh: true),
        "countdown enters at 15s centered with 15000ms autoHide"
    )
    // Repeated frame within same integer second must NOT re-emit toast update
    axCtrl.debugStepHeadlessRecording(elapsedSec: 45)
    try assertLayout(axCtrl.debugToastUpdateCount == warnUpd15, "countdown dedupes within same second")

    // Non-center toast (clearMain=false) is suppressed while countdown is active
    axCtrl.update(state: "copied", customText: "", durationMs: 0, position: "bottom", layer: "toast", clearMain: false)
    try assertLayout(axCtrl.debugToastVisible && axCtrl.debugToastState == "max_duration_warn", "countdown suppresses non-center toast")

    // Descending to 1s and clamping at >=1s when elapsed reaches maxDuration
    axCtrl.debugStepHeadlessRecording(elapsedSec: 59)
    let warnUpd1 = axCtrl.debugToastUpdateCount
    try assertLayout(axCtrl.debugToastLastText == formatMaxDurationWarnText(1, zh: true), "countdown reaches 1s")
    axCtrl.debugStepHeadlessRecording(elapsedSec: 60)
    try assertLayout(axCtrl.debugToastUpdateCount == warnUpd1 && axCtrl.debugToastLastText == formatMaxDurationWarnText(1, zh: true), "countdown clamps >=1s without redundant redraw")

    // initial_silence preempts countdown and is never clobbered by subsequent ticks; hide_toast allows recovery
    axCtrl.update(state: "initial_silence", customText: "", durationMs: 0, position: "center", layer: "toast", clearMain: false)
    try assertLayout(axCtrl.debugToastVisible && axCtrl.debugToastState == "initial_silence", "initial_silence preempts countdown")
    axCtrl.debugStepHeadlessRecording(elapsedSec: 59)
    try assertLayout(axCtrl.debugToastVisible && axCtrl.debugToastState == "initial_silence", "countdown tick never clobbers initial_silence")
    axCtrl.update(state: "hide_toast", customText: "", durationMs: 0)
    try assertLayout(!axCtrl.debugToastVisible, "hide_toast clears initial_silence")
    axCtrl.debugStepHeadlessRecording(elapsedSec: 59)
    try assertLayout(axCtrl.debugToastVisible && axCtrl.debugToastState == "max_duration_warn" && axCtrl.debugToastLastText == formatMaxDurationWarnText(1, zh: true), "countdown restores after initial_silence clears")

    // Seamless transition to 5000ms centered max_duration followed by recognizing (clearToast=false)
    axCtrl.update(state: "max_duration", customText: "", durationMs: 0, position: "center", layer: "toast", clearMain: false)
    try assertLayout(axCtrl.debugToastVisible && axCtrl.debugToastState == "max_duration" && axCtrl.debugToastLastAutoHideMs == 5000, "max_duration replaces countdown in-place")
    axCtrl.update(state: "recognizing", customText: "", durationMs: 0, position: "bottom", layer: "main", clearToast: false)
    try assertLayout(axCtrl.debugMainVisible && axCtrl.debugToastVisible && axCtrl.debugToastState == "max_duration", "recognizing preserves max_duration after countdown")

    // Early manual stop immediately dismisses active countdown
    axCtrl.update(state: "hide_all", customText: "", durationMs: 0)
    axCtrl.update(state: "recording", customText: "● Listening… (press Right Ctrl to end)", durationMs: 0, position: "bottom", maxDurationSec: 60, warnRemainSec: 15)
    axCtrl.debugStepHeadlessRecording(elapsedSec: 50)
    try assertLayout(axCtrl.debugToastVisible && axCtrl.debugToastState == "max_duration_warn" && axCtrl.debugToastLastText == formatMaxDurationWarnText(10, zh: false), "en countdown 10s")
    axCtrl.update(state: "recognizing", customText: "", durationMs: 0, position: "bottom", layer: "main", clearToast: false)
    try assertLayout(axCtrl.debugMainVisible && !axCtrl.debugToastVisible, "early stop dismisses active countdown")

    // Cancel (clearMain=true) replaces active countdown cleanly
    axCtrl.update(state: "hide_all", customText: "", durationMs: 0)
    axCtrl.update(state: "recording", customText: "● 录音中… (按右 Ctrl 结束)", durationMs: 0, position: "bottom", maxDurationSec: 60, warnRemainSec: 15)
    axCtrl.debugStepHeadlessRecording(elapsedSec: 50)
    try assertLayout(axCtrl.debugToastVisible && axCtrl.debugToastState == "max_duration_warn", "countdown active before cancel")
    axCtrl.update(state: "cancelled", customText: "", durationMs: 0, position: "bottom", layer: "toast", clearMain: true)
    try assertLayout(!axCtrl.debugMainVisible && axCtrl.debugToastVisible && axCtrl.debugToastState == "cancelled", "cancel replaces active countdown")

    // Short caps (maxDuration <= 15) never show centered countdown even with production bottom-pill warnRemainSec
    axCtrl.update(state: "hide_all", customText: "", durationMs: 0)
    axCtrl.update(state: "recording", customText: "● 录音中… (按右 Ctrl 结束)", durationMs: 0, position: "bottom", maxDurationSec: 10, warnRemainSec: 3)
    axCtrl.debugStepHeadlessRecording(elapsedSec: 5)
    axCtrl.debugStepHeadlessRecording(elapsedSec: 8)
    try assertLayout(!axCtrl.debugToastVisible, "short cap 10s (warnRemain=3) suppresses centered countdown")

    axCtrl.update(state: "hide_all", customText: "", durationMs: 0)
    axCtrl.update(state: "recording", customText: "● 录音中… (按右 Ctrl 结束)", durationMs: 0, position: "bottom", maxDurationSec: 15, warnRemainSec: 5)
    axCtrl.debugStepHeadlessRecording(elapsedSec: 10)
    axCtrl.debugStepHeadlessRecording(elapsedSec: 12)
    try assertLayout(!axCtrl.debugToastVisible, "boundary cap 15s (warnRemain=5) suppresses centered countdown")

    // Medium cap (maxDuration=20, production bottom-pill warnRemain=6) still uses fixed 15s centered threshold
    axCtrl.update(state: "hide_all", customText: "", durationMs: 0)
    axCtrl.update(state: "recording", customText: "● 录音中… (按右 Ctrl 结束)", durationMs: 0, position: "bottom", maxDurationSec: 20, warnRemainSec: 6)
    axCtrl.debugStepHeadlessRecording(elapsedSec: 4)
    try assertLayout(!axCtrl.debugToastVisible, "medium cap 20s stays hidden at remain=16s")
    axCtrl.debugStepHeadlessRecording(elapsedSec: 5)
    try assertLayout(
        axCtrl.debugToastVisible
            && axCtrl.debugToastState == "max_duration_warn"
            && axCtrl.debugToastLastText == formatMaxDurationWarnText(15, zh: true),
        "medium cap 20s (warnRemain=6) enters fixed 15s centered countdown at elapsed=5s"
    )

    // Medium cap (44.9s -> ceil 45s, production bottom-pill warnRemain=10) enters fixed 15s centered countdown at 30s
    axCtrl.update(state: "hide_all", customText: "", durationMs: 0)
    axCtrl.update(state: "recording", customText: "● 录音中… (按右 Ctrl 结束)", durationMs: 0, position: "bottom", maxDurationSec: 45, warnRemainSec: 10)
    axCtrl.debugStepHeadlessRecording(elapsedSec: 29)
    try assertLayout(!axCtrl.debugToastVisible, "medium cap 45s stays hidden at remain=16s")
    axCtrl.debugStepHeadlessRecording(elapsedSec: 30)
    try assertLayout(
        axCtrl.debugToastVisible
            && axCtrl.debugToastState == "max_duration_warn"
            && axCtrl.debugToastLastText == formatMaxDurationWarnText(15, zh: true),
        "medium cap 45s (warnRemain=10) enters fixed 15s centered countdown at elapsed=30s"
    )

    return cases
}

func runSelfCheck(dumpHudPngDir: String? = nil) -> Int32 {
    func check(_ cond: Bool, _ msg: String) throws {
        if !cond { throw NSError(domain: "SelfCheck", code: 1, userInfo: [NSLocalizedDescriptionKey: msg]) }
    }
    do {
        let rctrl = try resolveTargetKey("RControl")
        try check(rctrl.primaryKeyCode == 0x3E && rctrl.deviceMask == NX_DEVICERCTLKEYMASK && rctrl.isModifier, "RControl spec")
        try check(try resolveTargetKey("LControl").primaryKeyCode == 0x3B, "LControl")
        try check(try resolveTargetKey("RAlt").primaryKeyCode == 0x3D, "RAlt")
        try check(try resolveTargetKey("RCommand").primaryKeyCode == 0x36, "RCommand")
        try check(try resolveTargetKey("Fn").primaryKeyCode == 0x3F, "Fn")
        try check(try resolveTargetKey("F8").primaryKeyCode == 0x64 && (try resolveTargetKey("F20")).primaryKeyCode == 0x5A, "F-keys")

        // 1-3: RControl via standard (0x3E+mask), mask-only (0x3B+0x2000), and keyCode-only (0x3E+FLAG_CONTROL)
        var hotkeyFsmChecks = 0
        var eng = HotkeyEngine(spec: rctrl, isPtt: false, tapMaxMs: 500, holdCancelMs: 800, holdHintMs: 250, debounceMs: 180, keyTest: false)
        for (idx, (kc, flags)) in [(UInt16(0x3E), FLAG_CONTROL | NX_DEVICERCTLKEYMASK), (UInt16(0x3B), FLAG_CONTROL | NX_DEVICERCTLKEYMASK), (UInt16(0x3E), FLAG_CONTROL)].enumerated() {
            let t = UInt64(1000 + idx * 500)
            let downStep = eng.handleEventStep(kind: .flagsChanged, keyCode: kc, rawFlags: flags, isARepeat: false, nowMs: t, keyDownCounter: 10)
            try check(downStep.events.isEmpty && downStep.armTimers && downStep.hintDelayMs == 250 && downStep.cancelDelayMs == 800, "down \(idx)")
            let upStep = eng.handleEventStep(kind: .flagsChanged, keyCode: kc, rawFlags: 0, isARepeat: false, nowMs: t + 100, keyDownCounter: 10)
            try check(upStep.cancelTimers && !upStep.clearHoldPreview && upStep.events.count == 1 && upStep.events[0].kind == "toggle", "up \(idx)")
        }
        // Boundary 500ms exact -> toggle
        _ = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 3000, keyDownCounter: 10)
        let tap500 = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: 0, isARepeat: false, nowMs: 3500, keyDownCounter: 10)
        try check(tap500.events.count == 1 && tap500.events[0].kind == "toggle", "tap 500ms boundary")
        hotkeyFsmChecks += 1

        // 4: LControl must NOT trigger RControl
        _ = eng.handleEvent(kind: .flagsChanged, keyCode: 0x3B, rawFlags: FLAG_CONTROL | NX_DEVICELCTLKEYMASK, isARepeat: false, nowMs: 4000, keyDownCounter: 10)
        try check(eng.handleEvent(kind: .flagsChanged, keyCode: 0x3B, rawFlags: 0, isARepeat: false, nowMs: 4100, keyDownCounter: 10).isEmpty, "LControl isolation")
        hotkeyFsmChecks += 1

        // 5: FlagsChanged-only + counter increment suppresses tap_toggle AND emits ptt_cancel on PTT release
        _ = eng.handleEvent(kind: .flagsChanged, keyCode: 0x3E, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 4500, keyDownCounter: 10)
        try check(eng.handleEvent(kind: .flagsChanged, keyCode: 0x3E, rawFlags: 0, isARepeat: false, nowMs: 4620, keyDownCounter: 11).isEmpty, "counter chord tap suppression")

        var pttEng = HotkeyEngine(spec: rctrl, isPtt: true, tapMaxMs: 500, holdCancelMs: 800, holdHintMs: 250, debounceMs: 180, keyTest: false)
        let ps1 = pttEng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 5000, keyDownCounter: 20)
        let pc1 = pttEng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: 0, isARepeat: false, nowMs: 5150, keyDownCounter: 21)
        try check(!ps1.armTimers && ps1.events.count == 1 && ps1.events[0].kind == "ptt_start" && pc1.events.count == 1 && pc1.events[0].kind == "ptt_cancel", "counter-only ptt_cancel")
        let ps2 = pttEng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 6000, keyDownCounter: 21)
        let pe2 = pttEng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: 0, isARepeat: false, nowMs: 7500, keyDownCounter: 21)
        try check(!ps2.armTimers && ps2.events.count == 1 && ps2.events[0].kind == "ptt_start" && pe2.events.count == 1 && pe2.events[0].kind == "ptt_stop", "ptt >800ms release emits ptt_stop")
        hotkeyFsmChecks += 1

        // 6: Swallowed .keyUp recovery via isKeyPhysicallyDown physical state check
        _ = eng.handleEvent(kind: .keyDown, keyCode: 0x08, rawFlags: 0, isARepeat: false, nowMs: 8000, keyDownCounter: 30)
        try check(eng.otherKeysDown.contains(0x08), "otherKeysDown recorded")
        // Physical state reports key 0x08 is no longer held -> pruned, so subsequent RControl tap succeeds!
        _ = eng.handleEvent(kind: .flagsChanged, keyCode: 0x3E, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 8500, keyDownCounter: 30, isKeyPhysicallyDown: { _ in false })
        try check(eng.otherKeysDown.isEmpty, "stale key pruned")
        let recov = eng.handleEvent(kind: .flagsChanged, keyCode: 0x3E, rawFlags: 0, isARepeat: false, nowMs: 8600, keyDownCounter: 30, isKeyPhysicallyDown: { _ in false })
        try check(recov.count == 1 && recov[0].kind == "toggle", "recovered toggle after swallowed keyUp")
        hotkeyFsmChecks += 1

        // 7: Hesitation deadzone (501ms..799ms): 250ms preview shows, release restores preview and emits ZERO events
        let dzDown = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 9000, keyDownCounter: 30, isKeyPhysicallyDown: { _ in false })
        let dzHint = eng.onHoldHintTimeout(gen: dzDown.timerGen, nowMs: 9250, keyDownCounter: 30, rawFlags: FLAG_CONTROL, isKeyPhysicallyDown: { _ in false })
        try check(dzHint.showHoldPreview && eng.holdHintShown, "250ms hold preview activates")
        let dzUp = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: 0, isARepeat: false, nowMs: 9600, keyDownCounter: 30, isKeyPhysicallyDown: { _ in false })
        try check(dzUp.cancelTimers && dzUp.clearHoldPreview && dzUp.events.isEmpty, "600ms deadzone silent & clears preview")
        _ = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 10000, keyDownCounter: 30, isKeyPhysicallyDown: { _ in false })
        try check(eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: 0, isARepeat: false, nowMs: 10501, keyDownCounter: 30, isKeyPhysicallyDown: { _ in false }).events.isEmpty, "501ms deadzone silent")
        _ = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 11000, keyDownCounter: 30, isKeyPhysicallyDown: { _ in false })
        try check(eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: 0, isARepeat: false, nowMs: 11799, keyDownCounter: 30, isKeyPhysicallyDown: { _ in false }).events.isEmpty, "799ms deadzone silent")
        hotkeyFsmChecks += 1

        // 8: Real-time 800ms hold_cancel BEFORE keyup + keyup swallowed even after >8000ms + stale gen ignored
        let hcDown = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 12000, keyDownCounter: 30, isKeyPhysicallyDown: { _ in false })
        let hcHint = eng.onHoldHintTimeout(gen: hcDown.timerGen, nowMs: 12250, keyDownCounter: 30, rawFlags: FLAG_CONTROL, isKeyPhysicallyDown: { _ in false })
        try check(hcHint.showHoldPreview, "hold hint before real-time cancel")
        let hcFire = eng.onHoldCancelTimeout(gen: hcDown.timerGen, nowMs: 12800, keyDownCounter: 30, rawFlags: FLAG_CONTROL, isKeyPhysicallyDown: { _ in false })
        try check(eng.holdFired && hcFire.armPreviewSafetyClear && hcFire.events.count == 1 && hcFire.events[0].kind == "hold_cancel" && hcFire.events[0].holdMs == 800, "real-time 800ms hold_cancel")
        let hcStale = eng.onHoldCancelTimeout(gen: hcDown.timerGen, nowMs: 12900, keyDownCounter: 30, rawFlags: FLAG_CONTROL, isKeyPhysicallyDown: { _ in false })
        try check(hcStale.events.isEmpty, "stale hold timer ignored")
        let hcUpLate = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: 0, isARepeat: false, nowMs: 24000, keyDownCounter: 30, isKeyPhysicallyDown: { _ in false })
        try check(hcUpLate.events.isEmpty && !eng.targetDown && !eng.holdFired, "post-hold_cancel keyup after 12s swallowed")
        hotkeyFsmChecks += 1

        // 9: Timer jitter fallback: release at 805ms before timer tick still emits hold_cancel once
        let jitDown = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 25000, keyDownCounter: 30, isKeyPhysicallyDown: { _ in false })
        _ = eng.onHoldHintTimeout(gen: jitDown.timerGen, nowMs: 25250, keyDownCounter: 30, rawFlags: FLAG_CONTROL, isKeyPhysicallyDown: { _ in false })
        let jitUp = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: 0, isARepeat: false, nowMs: 25805, keyDownCounter: 30, isKeyPhysicallyDown: { _ in false })
        try check(jitUp.events.count == 1 && jitUp.events[0].kind == "hold_cancel" && jitUp.events[0].holdMs == 805 && jitUp.armPreviewSafetyClear, "jitter fallback hold_cancel")
        hotkeyFsmChecks += 1

        // 10: No Input Monitoring timer callback secondary check (keyDownCounter increment + other modifier + lost release)
        let nmDown = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 27000, keyDownCounter: 40, isKeyPhysicallyDown: { _ in false })
        let nmHintBlocked = eng.onHoldHintTimeout(gen: nmDown.timerGen, nowMs: 27250, keyDownCounter: 41, rawFlags: FLAG_CONTROL, isKeyPhysicallyDown: { _ in false })
        try check(!nmHintBlocked.showHoldPreview && eng.chordTainted, "timer hint recheck catches counter increment")
        let nmCancelBlocked = eng.onHoldCancelTimeout(gen: nmDown.timerGen, nowMs: 27800, keyDownCounter: 41, rawFlags: FLAG_CONTROL, isKeyPhysicallyDown: { _ in false })
        try check(nmCancelBlocked.events.isEmpty, "timer cancel blocked after counter taint")
        _ = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: 0, isARepeat: false, nowMs: 27900, keyDownCounter: 41, isKeyPhysicallyDown: { _ in false })

        // Mid-preview counter taint at 800ms clears preview & blocks cancel
        let mpDown = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 29000, keyDownCounter: 50, isKeyPhysicallyDown: { _ in false })
        let mpHint = eng.onHoldHintTimeout(gen: mpDown.timerGen, nowMs: 29250, keyDownCounter: 50, rawFlags: FLAG_CONTROL, isKeyPhysicallyDown: { _ in false })
        try check(mpHint.showHoldPreview, "mid-preview hint shown")
        let mpCancel = eng.onHoldCancelTimeout(gen: mpDown.timerGen, nowMs: 29800, keyDownCounter: 51, rawFlags: FLAG_CONTROL, isKeyPhysicallyDown: { _ in false })
        try check(mpCancel.events.isEmpty && mpCancel.clearHoldPreview && eng.chordTainted, "800ms counter recheck clears preview & blocks cancel")
        _ = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: 0, isARepeat: false, nowMs: 29900, keyDownCounter: 51, isKeyPhysicallyDown: { _ in false })

        // Other modifier (Shift) or target no longer physically down in timer callback
        let modDown = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 31000, keyDownCounter: 60, isKeyPhysicallyDown: { _ in false })
        let modCancel = eng.onHoldCancelTimeout(gen: modDown.timerGen, nowMs: 31800, keyDownCounter: 60, rawFlags: FLAG_CONTROL | FLAG_SHIFT, isKeyPhysicallyDown: { _ in false })
        try check(modCancel.events.isEmpty && eng.chordTainted, "timer cancel catches other modifier flags")
        _ = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: 0, isARepeat: false, nowMs: 31900, keyDownCounter: 60, isKeyPhysicallyDown: { _ in false })

        let lostDown = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 33000, keyDownCounter: 70, isKeyPhysicallyDown: { _ in false })
        let lostCheck = eng.onHoldHintTimeout(gen: lostDown.timerGen, nowMs: 33250, keyDownCounter: 70, rawFlags: 0, isKeyPhysicallyDown: { _ in false })
        try check(!lostCheck.showHoldPreview && !eng.targetDown, "timer recovers stuck targetDown when rawFlags=0")
        hotkeyFsmChecks += 1

        // 11: holdCancelMs = 0 disables hold timers cleanly; tight threshold keeps holdHintMs strictly < holdCancelMs
        var noHoldEng = HotkeyEngine(spec: rctrl, isPtt: false, tapMaxMs: 500, holdCancelMs: 0, holdHintMs: 250, debounceMs: 180, keyTest: false)
        try check(noHoldEng.holdCancelMs == 0 && noHoldEng.holdHintMs == 0, "holdCancelMs=0 disables timers")
        let nhDown = noHoldEng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 1000, keyDownCounter: 1)
        try check(!nhDown.armTimers, "holdCancelMs=0 does not arm timers")
        try check(noHoldEng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: 0, isARepeat: false, nowMs: 2500, keyDownCounter: 1).events.isEmpty, "holdCancelMs=0 ignores long release")
        let tightEng = HotkeyEngine(spec: rctrl, isPtt: false, tapMaxMs: 50, holdCancelMs: 80, holdHintMs: 250, debounceMs: 0, keyTest: false)
        try check(tightEng.tapMaxMs == 50 && tightEng.holdCancelMs == 80 && tightEng.holdHintMs == 40 && tightEng.holdHintMs < tightEng.holdCancelMs, "tight holdHintMs strictly < holdCancelMs")
        hotkeyFsmChecks += 1

        // 12: No Input Monitoring pre-held regular key before pressing modifier hotkey -> immediately taints & blocks both hold_cancel and toggle
        let preKeyDown = eng.handleEventStep(
            kind: .flagsChanged,
            keyCode: 0x3E,
            rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK,
            isARepeat: false,
            nowMs: 35000,
            keyDownCounter: 80,
            isKeyPhysicallyDown: { _ in false },
            hasOtherNonModifierKeyDown: { true }
        )
        try check(eng.chordTainted && !preKeyDown.armTimers && preKeyDown.events.isEmpty, "pre-held normal key taints modifier down")
        try check(
            !eng.onHoldHintTimeout(
                gen: preKeyDown.timerGen,
                nowMs: 35250,
                keyDownCounter: 80,
                rawFlags: FLAG_CONTROL,
                isKeyPhysicallyDown: { _ in false },
                hasOtherNonModifierKeyDown: { true }
            ).showHoldPreview,
            "pre-held normal key blocks hint"
        )
        try check(
            eng.onHoldCancelTimeout(
                gen: preKeyDown.timerGen,
                nowMs: 35800,
                keyDownCounter: 80,
                rawFlags: FLAG_CONTROL,
                isKeyPhysicallyDown: { _ in false },
                hasOtherNonModifierKeyDown: { true }
            ).events.isEmpty,
            "pre-held normal key blocks hold_cancel"
        )
        try check(
            eng.handleEventStep(
                kind: .flagsChanged,
                keyCode: 0x3E,
                rawFlags: 0,
                isARepeat: false,
                nowMs: 35900,
                keyDownCounter: 80,
                isKeyPhysicallyDown: { _ in false },
                hasOtherNonModifierKeyDown: { false }
            ).events.isEmpty,
            "pre-held normal key release swallowed"
        )
        // Normal key detected physically down at 800ms timer callback clears preview and blocks hold_cancel
        let midScanDown = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 37000, keyDownCounter: 80, isKeyPhysicallyDown: { _ in false }, hasOtherNonModifierKeyDown: { false })
        let midScanHint = eng.onHoldHintTimeout(gen: midScanDown.timerGen, nowMs: 37250, keyDownCounter: 80, rawFlags: FLAG_CONTROL, isKeyPhysicallyDown: { _ in false }, hasOtherNonModifierKeyDown: { false })
        try check(midScanHint.showHoldPreview, "mid-scan preview shown")
        let midScanCancel = eng.onHoldCancelTimeout(gen: midScanDown.timerGen, nowMs: 37800, keyDownCounter: 80, rawFlags: FLAG_CONTROL, isKeyPhysicallyDown: { _ in false }, hasOtherNonModifierKeyDown: { true })
        try check(midScanCancel.events.isEmpty && midScanCancel.clearHoldPreview && eng.chordTainted, "mid-scan physical normal key clears preview & blocks hold_cancel")
        _ = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: 0, isARepeat: false, nowMs: 37900, keyDownCounter: 80, isKeyPhysicallyDown: { _ in false }, hasOtherNonModifierKeyDown: { false })
        hotkeyFsmChecks += 1

        // 13: Power resume reset clears stuck hold/preview/otherKeysDown/PTT and debounces duplicate wake events
        let wakeDown = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 40000, keyDownCounter: 90)
        let wakeHint = eng.onHoldHintTimeout(gen: wakeDown.timerGen, nowMs: 40260, keyDownCounter: 90, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK)
        try check(eng.targetDown && eng.holdHintShown && wakeHint.showHoldPreview, "power_resume setup hold preview")
        _ = eng.handleEventStep(kind: .keyDown, keyCode: 0x00, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 40300, keyDownCounter: 91)
        try check(!eng.otherKeysDown.isEmpty, "power_resume setup otherKeysDown")
        let wakeReset = eng.resetForPowerResume()
        try check(
            !eng.targetDown && !eng.pttActive && !eng.chordTainted && !eng.holdFired && !eng.holdHintShown && eng.otherKeysDown.isEmpty,
            "power_resume clears all stuck engine state"
        )
        try check(wakeReset.cancelTimers && wakeReset.clearHoldPreview, "power_resume cancels timers and clears preview")
        try check(
            eng.onHoldCancelTimeout(gen: wakeDown.timerGen, nowMs: 41000, keyDownCounter: 91, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK).events.isEmpty,
            "power_resume invalidates stale pre-sleep timer gen"
        )
        _ = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 42000, keyDownCounter: 92)
        let wakeTapUp = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: 0, isARepeat: false, nowMs: 42120, keyDownCounter: 92)
        try check(wakeTapUp.events.count == 1 && wakeTapUp.events[0].kind == "toggle", "post-resume fresh tap emits toggle")
        var wakePtt = HotkeyEngine(spec: rctrl, isPtt: true, tapMaxMs: 500, holdCancelMs: 800, holdHintMs: 250, debounceMs: 180, keyTest: false)
        _ = wakePtt.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 1000, keyDownCounter: 1)
        try check(wakePtt.pttActive && wakePtt.targetDown, "power_resume ptt setup")
        let wakePttReset = wakePtt.resetForPowerResume()
        try check(!wakePtt.pttActive && !wakePtt.targetDown && wakePttReset.cancelTimers && wakePttReset.clearHoldPreview, "power_resume clears ptt state")
        try check(wakePttReset.events.count == 1 && wakePttReset.events[0].kind == "ptt_stop", "power_resume emits exactly one ptt_stop for active PTT")
        let wakePttUp = wakePtt.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: 0, isARepeat: false, nowMs: 1400, keyDownCounter: 1)
        try check(wakePttUp.events.isEmpty, "post-resume PTT key-up must not re-emit ptt_stop")
        let wakePttIdleReset = wakePtt.resetForPowerResume()
        try check(wakePttIdleReset.events.isEmpty, "idle PTT resume emits no ptt_stop")
        // Stale key event during active PTT cancels (ptt_cancel) rather than submitting (ptt_stop)
        var stalePtt = HotkeyEngine(spec: rctrl, isPtt: true, tapMaxMs: 500, holdCancelMs: 800, holdHintMs: 250, debounceMs: 180, keyTest: false)
        _ = stalePtt.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 1000, keyDownCounter: 1)
        try check(stalePtt.pttActive && stalePtt.targetDown, "stale event ptt setup")
        let stalePttReset = stalePtt.resetForStaleEvent()
        try check(!stalePtt.pttActive && !stalePtt.targetDown && stalePttReset.cancelTimers && stalePttReset.clearHoldPreview, "stale event clears ptt state")
        try check(stalePttReset.events.count == 1 && stalePttReset.events[0].kind == "ptt_cancel" && stalePttReset.events[0].tainted, "stale event emits only ptt_cancel (never ptt_stop) for active PTT")
        let stalePttUp = stalePtt.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: 0, isARepeat: false, nowMs: 1400, keyDownCounter: 1)
        try check(stalePttUp.events.isEmpty, "post-stale-reset PTT key-up emits no ptt_stop")
        let stalePttIdleReset = stalePtt.resetForStaleEvent()
        try check(stalePttIdleReset.events.isEmpty, "idle PTT stale reset emits no event")
        // Debounce gate runs BEFORE reset so a duplicate wake never wipes a fresh press between wake 1 and wake 2
        var wakeDebouncer = PowerResumeDebouncer(debounceMs: 2000)
        try check(wakeDebouncer.shouldEmit(nowMs: 50000), "power_resume debouncer allows wake 1")
        _ = eng.resetForPowerResume()
        _ = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: FLAG_CONTROL | NX_DEVICERCTLKEYMASK, isARepeat: false, nowMs: 50050, keyDownCounter: 93)
        try check(eng.targetDown, "fresh key-down after wake 1 is active")
        if wakeDebouncer.shouldEmit(nowMs: 50100) {
            _ = eng.resetForPowerResume()
            try check(false, "power_resume debouncer must suppress wake 2 within 100ms")
        }
        try check(eng.targetDown, "debounced wake 2 must not wipe active key-down")
        let wake2Up = eng.handleEventStep(kind: .flagsChanged, keyCode: 0x3E, rawFlags: 0, isARepeat: false, nowMs: 50180, keyDownCounter: 93)
        try check(wake2Up.events.count == 1 && wake2Up.events[0].kind == "toggle", "key pressed across debounced wake 2 still emits toggle")
        try check(!wakeDebouncer.shouldEmit(nowMs: 51999), "power_resume debouncer suppresses 1999ms duplicate")
        try check(wakeDebouncer.shouldEmit(nowMs: 52000), "power_resume debouncer allows after window")
        hotkeyFsmChecks += 1

        try check(isZhUiCulture("zh-Hans-CN") && isZhUiCulture("zh_TW.UTF-8") && !isZhUiCulture("en-US"), "ui_culture zh detection")
        try check(computeHudPillY(visibleMinY: 50.0, visibleMaxY: 900.0, pillH: 36.0, position: "bottom") == 58.0, "HUD bottom pillY")
        try check(computeHudPillY(visibleMinY: 50.0, visibleMaxY: 900.0, pillH: 36.0, position: "") == 58.0, "HUD default pillY")
        try check(computeHudPillY(visibleMinY: 50.0, visibleMaxY: 900.0, pillH: 36.0, position: " TOP ") == 850.0, "HUD top pillY")
        try check(computeHudToastY(visibleMinY: 50.0, visibleMaxY: 900.0, mainH: 36.0, toastH: 32.0, position: "bottom") == 102.0, "HUD bottom toastY")
        try check(computeHudToastY(visibleMinY: 50.0, visibleMaxY: 900.0, mainH: 0.0, toastH: 32.0, position: "") == 102.0, "HUD bottom toastY min mainH")
        try check(computeHudToastY(visibleMinY: 50.0, visibleMaxY: 900.0, mainH: 36.0, toastH: 32.0, position: " TOP ") == 810.0, "HUD top toastY")
        try check(normalizeHudPosition("center") == "bottom", "main pill normalizeHudPosition rejects center")
        try check(normalizeHudToastPosition(" CENTER ") == "center" && isCenteredToastPosition("center") && !isCenteredToastPosition("bottom"), "toast position center normalization")
        let centeredY = computeHudToastY(visibleMinY: 0.0, visibleMaxY: 900.0, mainH: 36.0, toastH: 52.0, position: "center", scale: 2.0)
        try check(abs((centeredY + 26.0) - (900.0 - 900.0 * 0.45)) <= 0.5, "HUD centered toastY 45% placement")

        // Multi-screen HUD selection self-check (CG top-left -> AppKit bottom-left coordinate conversion + fallbacks)
        do {
            let horizScreens: [CGRect] = [
                CGRect(x: 0.0, y: 0.0, width: 1440.0, height: 900.0),       // primary
                CGRect(x: 1440.0, y: -540.0, width: 2560.0, height: 1440.0), // taller right display top-aligned with primary
            ]
            let convRight = cgRectToAppKit(CGRect(x: 1800.0, y: 200.0, width: 1200.0, height: 800.0), primaryScreenMaxY: 900.0)
            try check(convRight == CGRect(x: 1800.0, y: -100.0, width: 1200.0, height: 800.0), "cgRectToAppKit right display")
            // Focused window on secondary screen while mouse stays on primary -> picks secondary (index 1)
            try check(
                selectHudScreenIndex(
                    screenFrames: horizScreens,
                    focusedWindowCgFrame: CGRect(x: 1800.0, y: 200.0, width: 1200.0, height: 800.0),
                    mouseLocation: CGPoint(x: 500.0, y: 400.0),
                    mainScreenIndex: 0
                ) == 1,
                "HUD screen prefers focused window on secondary over mouse on primary"
            )
            // Vertical stack: primary + display above (CG y < 0) + display below (CG y >= primaryH)
            let vertScreens: [CGRect] = [
                CGRect(x: 0.0, y: 0.0, width: 1920.0, height: 1080.0),     // primary
                CGRect(x: 0.0, y: 1080.0, width: 1920.0, height: 1080.0),  // above primary (CG y in -1080..0)
                CGRect(x: 0.0, y: -1080.0, width: 1920.0, height: 1080.0), // below primary (CG y in 1080..2160)
            ]
            try check(
                selectHudScreenIndex(
                    screenFrames: vertScreens,
                    focusedWindowCgFrame: CGRect(x: 200.0, y: -900.0, width: 1000.0, height: 700.0),
                    mouseLocation: CGPoint(x: 500.0, y: 500.0),
                    mainScreenIndex: 0
                ) == 1,
                "HUD screen maps top display CG negative Y to AppKit upper display"
            )
            try check(
                selectHudScreenIndex(
                    screenFrames: vertScreens,
                    focusedWindowCgFrame: CGRect(x: 200.0, y: 1200.0, width: 1000.0, height: 700.0),
                    mouseLocation: CGPoint(x: 500.0, y: 500.0),
                    mainScreenIndex: 0
                ) == 2,
                "HUD screen maps bottom display CG positive Y to AppKit lower display"
            )
            // No focused window frame -> falls back to mouse screen
            try check(
                selectHudScreenIndex(
                    screenFrames: horizScreens,
                    focusedWindowCgFrame: nil,
                    mouseLocation: CGPoint(x: 2000.0, y: 100.0),
                    mainScreenIndex: 0
                ) == 1,
                "HUD screen nil focused frame falls back to mouse screen"
            )
            // Off-screen focused window + out-of-bounds mouse -> falls back to mainScreenIndex then 0
            try check(
                selectHudScreenIndex(
                    screenFrames: horizScreens,
                    focusedWindowCgFrame: CGRect(x: 9000.0, y: 9000.0, width: 400.0, height: 300.0),
                    mouseLocation: CGPoint(x: -500.0, y: -500.0),
                    mainScreenIndex: 1
                ) == 1,
                "HUD screen off-screen window + mouse falls back to mainScreenIndex"
            )
            try check(
                selectHudScreenIndex(
                    screenFrames: horizScreens,
                    focusedWindowCgFrame: nil,
                    mouseLocation: CGPoint(x: -500.0, y: -500.0),
                    mainScreenIndex: nil
                ) == 0,
                "HUD screen falls back to first screen when all signals absent"
            )
            // Straddling two screens: selects screen with larger intersection area
            let sideBySide: [CGRect] = [
                CGRect(x: 0.0, y: 0.0, width: 1440.0, height: 900.0),
                CGRect(x: 1440.0, y: 0.0, width: 1440.0, height: 900.0),
            ]
            try check(
                selectHudScreenIndex(
                    screenFrames: sideBySide,
                    focusedWindowCgFrame: CGRect(x: 1140.0, y: 100.0, width: 1000.0, height: 600.0), // 300px on 0, 700px on 1
                    mouseLocation: CGPoint(x: 100.0, y: 100.0),
                    mainScreenIndex: 0
                ) == 1,
                "HUD screen straddling window picks screen with larger overlap (secondary)"
            )
            try check(
                selectHudScreenIndex(
                    screenFrames: sideBySide,
                    focusedWindowCgFrame: CGRect(x: 740.0, y: 100.0, width: 1000.0, height: 600.0), // 700px on 0, 300px on 1
                    mouseLocation: CGPoint(x: 2000.0, y: 100.0),
                    mainScreenIndex: 1
                ) == 0,
                "HUD screen straddling window picks screen with larger overlap (primary)"
            )
            try check(
                selectHudScreenIndex(screenFrames: [], focusedWindowCgFrame: nil, mouseLocation: .zero) == nil,
                "HUD screen empty screens returns nil"
            )
            // Floating always-on-top Ghostty window on secondary display ahead of normal primary window
            let floatLayer = Int(CGWindowLevelForKey(.floatingWindow))
            let normalLayer = Int(CGWindowLevelForKey(.normalWindow))
            let floatWinRect = CGRect(x: 1800.0, y: 200.0, width: 1200.0, height: 800.0)
            let normalWinRect = CGRect(x: 100.0, y: 100.0, width: 1000.0, height: 700.0)
            let winCandidates: [CgWindowCandidate] = [
                CgWindowCandidate(ownerPid: 999, layer: normalLayer, alpha: 1.0, bounds: normalWinRect, windowNumber: 1001),
                CgWindowCandidate(ownerPid: 42, layer: Int(CGWindowLevelForKey(.statusWindow)), alpha: 1.0, bounds: normalWinRect, windowNumber: 1002),
                CgWindowCandidate(ownerPid: 42, layer: floatLayer, alpha: 1.0, bounds: CGRect(x: 0.0, y: 0.0, width: 4.0, height: 4.0), windowNumber: 1003),
                CgWindowCandidate(ownerPid: 42, layer: floatLayer, alpha: 0.0, bounds: normalWinRect, windowNumber: 1004),
                CgWindowCandidate(ownerPid: 42, layer: floatLayer, alpha: 1.0, bounds: floatWinRect, windowNumber: 1005),
                CgWindowCandidate(ownerPid: 42, layer: normalLayer, alpha: 1.0, bounds: normalWinRect, windowNumber: 1006),
            ]
            let pickedFloatRect = selectFrontmostWindowCgFrame(from: winCandidates, ownerPid: 42)
            try check(pickedFloatRect == floatWinRect, "floating always-on-top window on secondary preferred over trailing normal window")
            try check(
                selectHudScreenIndex(
                    screenFrames: horizScreens,
                    focusedWindowCgFrame: pickedFloatRect,
                    mouseLocation: CGPoint(x: 500.0, y: 400.0),
                    mainScreenIndex: 0
                ) == 1,
                "HUD screen anchors to floating secondary Ghostty window"
            )
            // Same-PID multi-window cache invalidation: windowId mismatch immediately misses old cached frame
            let testCache = FrontmostWindowFrameCache()
            let nowCacheMs = monotonicMs()
            testCache.storeFrame(pid: 4242, windowId: 101, frame: floatWinRect, nowMs: nowCacheMs)
            try check(testCache.freshFrame(forPid: 4242, windowId: 101, nowMs: nowCacheMs &+ 100) == floatWinRect, "HUD frame cache hits exact (pid, windowId)")
            try check(testCache.freshFrame(forPid: 4242, windowId: 202, nowMs: nowCacheMs &+ 100) == nil, "HUD frame cache invalidates immediately on same-PID different windowId")
            try check(testCache.freshFrame(forPid: 4242, windowId: 0, nowMs: nowCacheMs &+ 100) == nil, "HUD frame cache ignores zero windowId")
        }

        try check(stripLeadingHudSymbol("! 麦克风暂忙") == "麦克风暂忙", "stripLeadingHudSymbol bang")
        try check(stripLeadingHudSymbol("⚠ 麦克风暂忙") == "麦克风暂忙", "stripLeadingHudSymbol warn")
        try check(stripLeadingHudSymbol("⚠️ 麦克风暂忙") == "麦克风暂忙", "stripLeadingHudSymbol warn vs16")
        try check(stripLeadingHudSymbol("✕ 无可用麦克风") == "无可用麦克风", "stripLeadingHudSymbol cross")

        let stBusy = resolveHudVisualStyle(state: "mic_unavailable", zh: true)
        let stInitSilence = resolveHudVisualStyle(state: "initial_silence", zh: true)
        let stNoStream = resolveHudVisualStyle(state: "mic_no_stream", zh: true)
        let stRecov = resolveHudVisualStyle(state: "audio_recovered", zh: true)
        let stEmpty = resolveHudVisualStyle(state: "empty", zh: true)
        let stCancelled = resolveHudVisualStyle(state: "cancelled", zh: true)
        let stNoMic = resolveHudVisualStyle(state: "no_mic", zh: true)
        let stPerm = resolveHudVisualStyle(state: "mic_permission", zh: true)
        let stPaste = resolveHudVisualStyle(state: "paste_failed", zh: true)
        let stRecog = resolveHudVisualStyle(state: "recognizing", zh: true)
        let stCopiedMain = resolveHudVisualStyle(state: "copied", zh: true)
        let stCopiedToast = resolveHudVisualStyle(state: "copied", explicitLayer: "toast", zh: true)
        try check(stBusy.layer == "toast" && stBusy.iconKind == "warning" && stBusy.borderWidth == 1.0, "style mic_unavailable")
        try check(
            stInitSilence.layer == "toast"
                && stInitSilence.iconKind == "warning"
                && stInitSilence.autoHideMs == 0
                && stInitSilence.bg == stNoStream.bg
                && stInitSilence.border == stNoStream.border
                && stInitSilence.icon == stNoStream.icon
                && stInitSilence.mainText == stNoStream.mainText
                && stInitSilence.hintText == stNoStream.hintText
                && stInitSilence.defaultText == "! 尚未检测到声音，请确认麦克风",
            "style initial_silence"
        )
        try check(
            stNoStream.layer == "toast"
                && stNoStream.iconKind == "warning"
                && stNoStream.autoHideMs == 4500
                && stNoStream.bg == stBusy.bg
                && stNoStream.border == stBusy.border
                && stNoStream.defaultText == "! 麦克风无音频流，请检查耳机/设备",
            "style mic_no_stream"
        )
        try check(stRecov.layer == "toast" && stRecov.iconKind == "warning" && stRecov.bg == stBusy.bg && stRecov.border == stBusy.border, "style audio_recovered")
        try check(stEmpty.layer == "toast" && stEmpty.iconKind == "empty_ring" && stEmpty.border == stBusy.border, "style empty")
        try check(stCancelled.layer == "toast" && stCancelled.iconKind == "empty_ring" && stCancelled.autoHideMs == 1600 && stCancelled.defaultText == "○ 已取消", "style cancelled")
        try check(stNoMic.layer == "toast" && stNoMic.iconKind == "cross" && stNoMic.autoHideMs == 4000 && stNoMic.bg == stBusy.bg && stNoMic.border != stBusy.border, "style no_mic")
        try check(stPerm.layer == "toast" && stPerm.iconKind == "cross" && stPerm.autoHideMs == 4500, "style mic_permission")
        let stMaxDur = resolveHudVisualStyle(state: "max_duration", zh: true)
        let stMissingKey = resolveHudVisualStyle(state: "missing_asr_key", zh: true)
        let stCfgDrift = resolveHudVisualStyle(state: "config_drift", zh: true)
        let stWlScope = resolveHudVisualStyle(state: "wayland_scope_unsupported", zh: true)
        let stCapFail = resolveHudVisualStyle(state: "capture_failed", zh: true)
        try check(stMaxDur.layer == "toast" && stMaxDur.iconKind == "warning" && stMaxDur.autoHideMs == 5000, "style max_duration")
        try check(stMissingKey.layer == "toast" && stMissingKey.iconKind == "cross" && stMissingKey.autoHideMs == 4500, "style missing_asr_key")
        try check(stCfgDrift.layer == "toast" && stCfgDrift.iconKind == "cross" && stCfgDrift.autoHideMs == 4500, "style config_drift")
        try check(stWlScope.layer == "toast" && stWlScope.iconKind == "cross" && stWlScope.autoHideMs == 4500, "style wayland_scope_unsupported")
        try check(stCapFail.layer == "toast" && stCapFail.iconKind == "cross" && stCapFail.autoHideMs == 4000, "style capture_failed")
        try check(stPaste.layer == "toast" && stPaste.iconKind == "cross" && stPaste.autoHideMs == 15000 && stPaste.border == stNoMic.border, "style paste_failed")
        for tfSt in ["error_retry", "error", "asr_empty_retry", "asr_empty", "paste_failed_retry", "paste_failed", "partial_asr", "partial_asr_unsaved", "partial_asr_copied", "partial_asr_copied_unsaved"] {
            let tfs = resolveHudVisualStyle(state: tfSt, zh: true)
            try check(tfs.layer == "toast" && tfs.autoHideMs == 15000 && isTerminalFailureToastState(tfSt), "style terminal failure \(tfSt) 15000ms")
        }
        let stFallback = resolveHudVisualStyle(state: "unknown_custom_error", zh: true)
        try check(stFallback.layer == "toast" && stFallback.autoHideMs == 2600 && !isTerminalFailureToastState("unknown_custom_error"), "style unknown error default 2600ms")
        try check(!isTerminalFailureToastState("cancelled") && !isTerminalFailureToastState("copied") && !isTerminalFailureToastState("refiner_fallback") && !isTerminalFailureToastState("initial_silence"), "non-failure states excluded from terminal failure reanchor")
        try check(stRecog.layer == "main" && stRecog.iconKind == "recognizing", "style recognizing")
        try check(stCopiedMain.layer == "main" && stCopiedMain.iconKind == "done" && stCopiedMain.autoHideMs == 5000 && stCopiedMain.bg != stBusy.bg, "style copied main")
        try check(
            stCopiedToast.layer == "toast"
                && stCopiedToast.iconKind == "done"
                && stCopiedToast.autoHideMs == 5000
                && stCopiedToast.bg == stBusy.bg
                && stCopiedToast.mainText == stBusy.mainText
                && stCopiedToast.hintText == stBusy.hintText
                && stCopiedToast.border == stCopiedMain.border
                && stCopiedToast.icon == stCopiedMain.icon,
            "style copied toast"
        )

        try check(splitHudSegments("● 录音中… (按右 Ctrl 结束)") == HudSegments(icon: "●", main: "录音中…", hint: "(按右 Ctrl 结束)", hasSpaceBeforeHint: true), "HUD split recording zh")
        try check(stripOuterParens("(按右 Ctrl 结束)") == "按右 Ctrl 结束" && stripOuterParens("12s 后自动完成") == "12s 后自动完成" && stripOuterParens("") == "", "HUD strip outer parens")
        try check(splitHudSegments("✓ 已复制(窗口已切换)") == HudSegments(icon: "✓", main: "已复制", hint: "(窗口已切换)", hasSpaceBeforeHint: false), "HUD split copied zh")
        try check(splitHudSegments("Custom HUD") == HudSegments(icon: "", main: "Custom HUD", hint: "", hasSpaceBeforeHint: false), "HUD split custom")
        try check(formatRecordingDuration(-5) == "0s" && formatRecordingDuration(0) == "0s" && formatRecordingDuration(9) == "9s" && formatRecordingDuration(59) == "59s", "HUD duration seconds")
        try check(formatRecordingDuration(60) == "1m 00s" && formatRecordingDuration(65) == "1m 05s" && formatRecordingDuration(605) == "10m 05s", "HUD duration minutes")
        try check(durationSlotTemplate(0) == "8s" && durationSlotTemplate(59) == "88s" && durationSlotTemplate(60) == "8m 88s" && durationSlotTemplate(600) == "88m 88s", "HUD duration slot template")
        try check(recordingCountdownWarnSec(0) == 0 && recordingCountdownWarnSec(600) == 15 && recordingCountdownWarnSec(45) == 15 && recordingCountdownWarnSec(30) == 10 && recordingCountdownWarnSec(9) == 3 && recordingCountdownWarnSec(2) == 1, "HUD countdown warn sec")
        try check(formatCountdownHint(12, zh: true) == "(12s 后自动完成)" && formatCountdownHint(5, zh: false) == "(auto-finish in 5s)", "HUD countdown hint")
        try check(countdownHintSlotTemplate(12, zh: true) == "(88s 后自动完成)" && countdownHintSlotTemplate(9, zh: false) == "(auto-finish in 8s)", "HUD countdown slot template")

        let audioSt = queryAudioInputStatus()
        let validMicAuths: Set<String> = ["authorized", "denied", "restricted", "not_determined", "unknown"]
        guard let halOk = audioSt["hal_ok"] as? Bool,
              let listComplete = audioSt["list_complete"] as? Bool,
              let micAuth = audioSt["mic_auth"] as? String,
              !micAuth.isEmpty,
              validMicAuths.contains(micAuth),
              let hasInput = audioSt["has_input"] as? Bool,
              let inputCount = audioSt["input_count"] as? Int,
              let defaultUid = audioSt["default_uid"] as? String,
              let _ = audioSt["default_name"] as? String,
              let defaultNameUnique = audioSt["default_name_unique"] as? Bool,
              let aliveUids = audioSt["alive_uids"] as? [String] else {
            throw NSError(domain: "SelfCheck", code: 2, userInfo: [NSLocalizedDescriptionKey: "invalid queryAudioInputStatus structure"])
        }
        try check(halOk || !listComplete, "audio_status hal_ok/list_complete invariant")
        try check(listComplete || !defaultNameUnique, "audio_status incomplete list must not claim unique name")
        try check(aliveUids.count == inputCount && (inputCount > 0) == hasInput, "audio_status count invariant")
        try check(defaultUid.isEmpty || aliveUids.contains(defaultUid), "audio_status default_uid invariant")

        // Isolated NSPasteboard single-slot clipboard guard self-check (never touches NSPasteboard.general)
        do {
            // Stale NSEvent timestamp guard self-check
            try check(!isStaleKeyEventTimestamp(99.5, systemUptime: 100.0), "fresh event not stale")
            try check(!isStaleKeyEventTimestamp(98.0, systemUptime: 100.0), "boundary 2.0s event not stale")
            try check(isStaleKeyEventTimestamp(97.9, systemUptime: 100.0), "old >2.0s event marked stale")
            try check(!isStaleKeyEventTimestamp(0.0, systemUptime: 100.0), "synthetic zero timestamp not stale")
            try check(!isStaleKeyEventTimestamp(105.0, systemUptime: 100.0), "future timestamp not stale")

            func awaitMainAsync<T>(timeoutSec: TimeInterval = 5.0, _ start: (@escaping (T) -> Void) -> Void) throws -> T {
                var result: T?
                start { val in result = val }
                let limit = Date().addingTimeInterval(timeoutSec)
                while result == nil && Date() < limit {
                    RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
                }
                guard let unwrapped = result else {
                    throw NSError(domain: "SelfCheck", code: 3, userInfo: [NSLocalizedDescriptionKey: "awaitMainAsync timed out"])
                }
                return unwrapped
            }

            func captureSync(_ guardObj: PasteboardGuard, deadlineMonoMs: UInt64 = 0) throws -> (Int, PasteboardGuard.ClipSnap?) {
                return try awaitMainAsync { done in
                    guardObj.captureSnapshotAsync(deadlineMonoMs: deadlineMonoMs) { preCc, snap in
                        done((preCc, snap))
                    }
                }
            }

            func linearPasteSync(_ guardObj: PasteboardGuard, _ text: String, deadlineMonoMs: UInt64 = 0, armTimer: Bool = false) throws -> Bool {
                let (preCc, snap) = try captureSync(guardObj, deadlineMonoMs: deadlineMonoMs)
                let effSnap: PasteboardGuard.ClipSnap? = (guardObj.currentChangeCount == preCc) ? snap : nil
                guard guardObj.writeTransient(text, snap: effSnap) else { return false }
                if armTimer {
                    guardObj.armPendingRestoreTimer()
                }
                return true
            }

            try check(PasteboardGuard.defaultMaxSnapshotBytes == 10 * 1024 * 1024, "pb defaultMaxSnapshotBytes 10MiB")
            try check(PasteboardGuard.defaultMaxCaptureMs == 500, "pb defaultMaxCaptureMs 500ms")
            try check(PasteboardGuard.defaultRestoreDelayMs == 2500, "pb defaultRestoreDelayMs 2500ms")

            // 0) pasteboardItems == nil vs empty array semantics + minimal wire framing round-trip
            if case .readFailed = PasteboardGuard.classifyRawPasteboardItems(nil) {
                // expected: read failure must NEVER map to .clearOnly
            } else {
                try check(false, "pb classifyRawPasteboardItems(nil) must return .readFailed, not .clearOnly")
            }
            if case .clearOnly = PasteboardGuard.classifyRawPasteboardItems([]) {
                // expected: truly empty pasteboard maps to .clearOnly
            } else {
                try check(false, "pb classifyRawPasteboardItems([]) must return .clearOnly")
            }
            let (rtReadFailedHdr, rtReadFailedPayload) = encodePasteboardResponse(outcome: .readFailed)
            try check(rtReadFailedHdr.count == 5 && rtReadFailedPayload.isEmpty && rtReadFailedHdr[0] == kPbStatusNone, "pb wire encode .readFailed")
            if case .some(nil) = decodePasteboardResponse(statusByte: rtReadFailedHdr[0], payload: rtReadFailedPayload) {
                // expected
            } else {
                try check(false, "pb wire decode .readFailed -> nil snap")
            }
            let overCapItems: [[(NSPasteboard.PasteboardType, Data)]] = Array(repeating: [(.string, Data("x".utf8))], count: kPbMaxItems + 1)
            let (overCapHdr, overCapPayload) = encodePasteboardResponse(outcome: .items(overCapItems))
            try check(overCapHdr.count == 5 && overCapPayload.isEmpty && overCapHdr[0] == kPbStatusNone, "pb encoder caps >4096 items symmetrically")
            if case .some(nil) = decodePasteboardResponse(statusByte: overCapHdr[0], payload: overCapPayload) {
                // expected
            } else {
                try check(false, "pb decoder accepts downgraded >4096 item frame")
            }

            let testPb = NSPasteboard.withUniqueName()
            let pbg = PasteboardGuard(pasteboard: testPb, restoreDelayMs: 50, maxSnapshotBytes: 4096, maxCaptureMs: 500)
            defer {
                pbg.shutdown()
                testPb.releaseGlobally()
            }
            try check(pbg.workerSpawnCount == 0, "pb worker is lazily spawned on demand")
            let samplePng = Data([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0x01, 0x02])
            let sampleHtml = Data("<b>clip</b>".utf8)

            // 1) Composite PNG + HTML + plain text via single-slot lazy worker + rapid-fire #1 + #2 preserving Image0
            testPb.clearContents()
            let seedItem = NSPasteboardItem()
            _ = seedItem.setData(samplePng, forType: .png)
            _ = seedItem.setData(sampleHtml, forType: .html)
            _ = seedItem.setString("orig_caption", forType: .string)
            try check(testPb.writeObjects([seedItem]), "pb seed composite")
            try check(try linearPasteSync(pbg, "voice_1"), "pb transient #1")
            try check(pbg.restorePending && testPb.string(forType: .string) == "voice_1", "pb #1 armed")
            try check(pbg.workerSpawnCount == 1 && pbg.workerKillCount == 0 && pbg.workerRequestCount == 1, "pb #1 lazily spawned single worker")
            let p1Types = testPb.pasteboardItems?.first?.types ?? []
            try check(p1Types.contains(PasteboardGuard.transientType) && p1Types.contains(PasteboardGuard.autoGeneratedType), "pb #1 transient markers")
            try check(try linearPasteSync(pbg, "voice_2"), "pb transient #2 rapid-fire")
            try check(pbg.restorePending && testPb.string(forType: .string) == "voice_2", "pb #2 armed")
            try check(pbg.workerRequestCount == 1, "pb #2 reused savedSnap synchronously without extra worker IPC")
            try check(pbg.flushPendingRestore(), "pb flush returned true")
            try check(!pbg.restorePending, "pb flushed idle")
            try check(testPb.data(forType: .png) == samplePng && testPb.data(forType: .html) == sampleHtml && testPb.string(forType: .string) == "orig_caption", "pb restored composite Image0")

            // 1b) Composite PNG + RTF + plain text: back-to-back within restore window, post-window paste, and user copy after #2 never clobbered
            let sampleRtf = Data("{\\rtf1\\ansi{\\b rich_clip}}".utf8)
            testPb.clearContents()
            let rtfItem = NSPasteboardItem()
            _ = rtfItem.setData(samplePng, forType: .png)
            _ = rtfItem.setData(sampleRtf, forType: .rtf)
            _ = rtfItem.setString("orig_rtf_plain", forType: .string)
            try check(testPb.writeObjects([rtfItem]), "pb seed PNG+RTF+text composite")
            try check(try linearPasteSync(pbg, "voice_rtf_1", armTimer: true), "pb PNG+RTF+text transient #1")
            try check(pbg.restorePending && testPb.string(forType: .string) == "voice_rtf_1", "pb PNG+RTF+text #1 armed")
            try check(try linearPasteSync(pbg, "voice_rtf_2", armTimer: true), "pb PNG+RTF+text back-to-back #2 within restore window")
            try check(pbg.restorePending && testPb.string(forType: .string) == "voice_rtf_2", "pb PNG+RTF+text #2 armed")
            let rtfWait1 = Date().addingTimeInterval(0.5)
            while pbg.restorePending && Date() < rtfWait1 {
                RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
            }
            try check(!pbg.restorePending && testPb.data(forType: .png) == samplePng && testPb.data(forType: .rtf) == sampleRtf && testPb.string(forType: .string) == "orig_rtf_plain", "pb PNG+RTF+text restored intact after back-to-back window")
            // Outside restore window: subsequent paste #3 re-snapshots and restores exact PNG+RTF+text
            try check(try linearPasteSync(pbg, "voice_rtf_3", armTimer: true), "pb PNG+RTF+text post-window #3")
            let rtfWait2 = Date().addingTimeInterval(0.5)
            while pbg.restorePending && Date() < rtfWait2 {
                RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
            }
            try check(!pbg.restorePending && testPb.data(forType: .png) == samplePng && testPb.data(forType: .rtf) == sampleRtf && testPb.string(forType: .string) == "orig_rtf_plain", "pb PNG+RTF+text restored intact after post-window paste #3")
            // User copies fresh content after #2 transient write -> flush must NOT overwrite fresh user copy
            try check(try linearPasteSync(pbg, "voice_rtf_4a", armTimer: false), "pb PNG+RTF+text #4a")
            try check(try linearPasteSync(pbg, "voice_rtf_4b", armTimer: false), "pb PNG+RTF+text #4b")
            testPb.clearContents()
            try check(testPb.setString("user_new_copy_after_second_write", forType: .string), "pb simulate user copy after #2 write")
            _ = pbg.flushPendingRestore()
            try check(!pbg.restorePending && testPb.string(forType: .string) == "user_new_copy_after_second_write" && testPb.data(forType: .rtf) == nil && testPb.data(forType: .png) == nil, "pb flush after user copy never clobbered fresh copy")
            // Restore samplePng + orig_caption seed for step 2
            testPb.clearContents()
            let reseedItem = NSPasteboardItem()
            _ = reseedItem.setData(samplePng, forType: .png)
            _ = reseedItem.setData(sampleHtml, forType: .html)
            _ = reseedItem.setString("orig_caption", forType: .string)
            try check(testPb.writeObjects([reseedItem]), "pb reseed composite before step 2")

            // 2) Timer restore succeeds when untouched, and ABORTS if clipboard changes before timer expires
            try check(try linearPasteSync(pbg, "voice_timer_ok", armTimer: true), "pb timer ok write")
            let restoreDeadline = Date().addingTimeInterval(0.5)
            while pbg.restorePending && Date() < restoreDeadline {
                RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
            }
            try check(!pbg.restorePending && testPb.data(forType: .png) == samplePng && testPb.string(forType: .string) == "orig_caption", "pb timer restored original clipboard")

            try check(try linearPasteSync(pbg, "voice_timer_abort", armTimer: true), "pb timer abort setup")
            testPb.clearContents()
            try check(testPb.setString("user_cmd_c_before_timer", forType: .string), "pb simulate user copy before timer")
            let waitAbortUntil = Date().addingTimeInterval(0.12)
            while Date() < waitAbortUntil {
                RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
            }
            try check(!pbg.restorePending && testPb.string(forType: .string) == "user_cmd_c_before_timer" && testPb.data(forType: .png) == nil, "pb timer aborted restore after changeCount mismatch")

            // 3) Focus-drift / force_clipboard_only persistent write cancels armed restore timer and omits TransientType
            testPb.clearContents()
            let seedImg2 = NSPasteboardItem()
            _ = seedImg2.setData(samplePng, forType: .png)
            _ = testPb.writeObjects([seedImg2])
            try check(try linearPasteSync(pbg, "voice_before_drift", armTimer: true), "pb transient before drift")
            try check(pbg.restorePending, "pb timer armed before drift")
            let expiredFb = pbg.writePersistentFallbackIfWithinDeadline(
                "expired_stale_fallback",
                deadlineMonoMs: 1000,
                nowMs: { 1000 }
            )
            try check(!expiredFb.written && expiredFb.reason == "paste_deadline_exceeded" && expiredFb.ownedChangeCount == nil, "pb force_clipboard_only expired deadline refuses write")
            try check(pbg.restorePending && testPb.string(forType: .string) == "voice_before_drift", "pb expired force_clipboard_only left clipboard and timer intact")
            let validFb = pbg.writePersistentFallbackIfWithinDeadline(
                "fallback_keep",
                deadlineMonoMs: 1001,
                nowMs: { 1000 }
            )
            try check(validFb.written && validFb.reason == "clipboard_only" && validFb.ownedChangeCount == testPb.changeCount, "pb persistent fallback within deadline")
            let fbTypes = testPb.pasteboardItems?.first?.types ?? []
            try check(!pbg.restorePending && !fbTypes.contains(PasteboardGuard.transientType), "pb fallback cancelled timer & omitted transient marker")
            let waitCancelledUntil = Date().addingTimeInterval(0.12)
            while Date() < waitCancelledUntil {
                RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
            }
            try check(testPb.string(forType: .string) == "fallback_keep" && testPb.data(forType: .png) == nil, "pb cancelled timer never overwrote fallback")

            // 3b) Micro-window external Cmd+C right after writeObjects bumps changeCount past clearContents() ->
            //     writeTransient refuses to adopt foreign changeCount, skips arming restore, and returns false so Cmd+V is aborted.
            testPb.clearContents()
            let seedImgMicro = NSPasteboardItem()
            _ = seedImgMicro.setData(samplePng, forType: .png)
            try check(testPb.writeObjects([seedImgMicro]), "pb seed micro-window image")
            let (microPreCc, microSnap) = try captureSync(pbg)
            try check(microSnap != nil && pbg.currentChangeCount == microPreCc, "pb captured micro-window image")
            let microWrote = pbg.writeTransient("voice_micro_window", snap: microSnap) {
                let extPb = NSPasteboard(name: testPb.name)
                extPb.clearContents()
                _ = extPb.setString("user_micro_window_copy", forType: .string)
            }
            try check(!microWrote, "pb micro-window writeTransient returned false")
            pbg.armPendingRestoreTimer()
            try check(!pbg.restorePending, "pb micro-window mismatch skipped restore arm")
            let waitMicroUntil = Date().addingTimeInterval(0.12)
            while Date() < waitMicroUntil {
                RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
            }
            try check(testPb.string(forType: .string) == "user_micro_window_copy" && testPb.data(forType: .png) == nil, "pb micro-window concurrent user copy never overwritten")

            // 3c) .currentHostOnly writes bump changeCount strictly, keep payloads readable, and
            //     flushPendingRestore rejects concurrent changeCount mutations on both .items and .clearOnly.
            testPb.clearContents()
            try check(testPb.setString("orig_local_only_text", forType: .string), "pb seed .currentHostOnly items test")
            let ccBeforeTransient = testPb.changeCount
            try check(try linearPasteSync(pbg, "voice_local_only_transient"), "pb .currentHostOnly writeTransient succeeded")
            let ccAfterTransient = testPb.changeCount
            try check(ccAfterTransient > ccBeforeTransient, "pb .currentHostOnly writeTransient incremented changeCount")
            try check(testPb.string(forType: .string) == "voice_local_only_transient", "pb .currentHostOnly writeTransient readable")
            try check(pbg.flushPendingRestore(), "pb .currentHostOnly .items restore succeeded")
            try check(testPb.changeCount > ccAfterTransient, "pb .currentHostOnly .items restore incremented changeCount")
            try check(testPb.string(forType: .string) == "orig_local_only_text", "pb .currentHostOnly .items restore readable")

            testPb.clearContents()
            let concealedLocal = NSPasteboardItem()
            _ = concealedLocal.setString("secret_local_only", forType: .string)
            _ = concealedLocal.setData(Data(), forType: PasteboardGuard.concealedType)
            try check(testPb.writeObjects([concealedLocal]), "pb seed concealed for .currentHostOnly .clearOnly test")
            try check(try linearPasteSync(pbg, "voice_over_concealed_local"), "pb transient over concealed_local")
            let ccBeforeClearOnly = testPb.changeCount
            try check(pbg.flushPendingRestore(), "pb .currentHostOnly .clearOnly flush succeeded")
            try check(testPb.changeCount > ccBeforeClearOnly && (testPb.pasteboardItems ?? []).isEmpty, "pb .currentHostOnly .clearOnly incremented changeCount and cleared")

            testPb.clearContents()
            let concealedConcurrent = NSPasteboardItem()
            _ = concealedConcurrent.setString("secret_concurrent", forType: .string)
            _ = concealedConcurrent.setData(Data(), forType: PasteboardGuard.concealedType)
            try check(testPb.writeObjects([concealedConcurrent]), "pb seed concealed for concurrent changeCount reject")
            try check(try linearPasteSync(pbg, "voice_over_concealed_concurrent"), "pb transient over concealed_concurrent")
            testPb.clearContents()
            try check(testPb.setString("user_copy_before_clearonly_flush", forType: .string), "pb user copy before clearOnly flush")
            let ccForeignBeforeClearOnly = testPb.changeCount
            try check(!pbg.flushPendingRestore(), "pb .clearOnly flush rejected concurrent changeCount change")
            try check(testPb.changeCount == ccForeignBeforeClearOnly && testPb.string(forType: .string) == "user_copy_before_clearonly_flush", "pb .clearOnly concurrent user copy preserved")

            // 4) ConcealedType & external TransientType -> clearOnly; oversize (>maxSnapshotBytes) -> nil snap & still pastes
            testPb.clearContents()
            let pwItem = NSPasteboardItem()
            _ = pwItem.setString("top_secret_pw", forType: .string)
            _ = pwItem.setData(Data(), forType: PasteboardGuard.concealedType)
            _ = testPb.writeObjects([pwItem])
            try check(try linearPasteSync(pbg, "voice_over_concealed"), "pb transient over concealed")
            pbg.flushPendingRestore()
            try check((testPb.pasteboardItems ?? []).isEmpty && testPb.string(forType: .string) == nil, "pb concealed cleared")

            testPb.clearContents()
            let extTrItem = NSPasteboardItem()
            _ = extTrItem.setString("external_ephemeral_snippet", forType: .string)
            _ = extTrItem.setData(Data(), forType: PasteboardGuard.transientType)
            _ = testPb.writeObjects([extTrItem])
            try check(try linearPasteSync(pbg, "voice_over_ext_transient"), "pb transient over external transient")
            pbg.flushPendingRestore()
            try check((testPb.pasteboardItems ?? []).isEmpty && testPb.string(forType: .string) == nil, "pb external transient cleared")

            testPb.clearContents()
            let bigItem = NSPasteboardItem()
            _ = bigItem.setData(Data(repeating: 0xAA, count: 8192), forType: .png)
            _ = testPb.writeObjects([bigItem])
            try check(try linearPasteSync(pbg, "voice_oversize"), "pb transient over oversize")
            try check(!pbg.restorePending && testPb.string(forType: .string) == "voice_oversize", "pb oversize skips restore arm and still pastes")
            try check(try linearPasteSync(pbg, "voice_oversize_2"), "pb transient #2 after oversize")
            try check(!pbg.restorePending && testPb.string(forType: .string) == "voice_oversize_2", "pb oversize burst never snapshots voice_oversize")

            // 5) PNG + TIFF deduplication & TIFF-only fallback
            testPb.clearContents()
            let dualImgItem = NSPasteboardItem()
            let oversizeTiff = Data(repeating: 0xBB, count: 8192)
            try check(dualImgItem.setData(samplePng, forType: .png) && dualImgItem.setData(oversizeTiff, forType: .tiff) && testPb.writeObjects([dualImgItem]), "pb seed PNG+TIFF")
            try check(try linearPasteSync(pbg, "voice_dual_img"), "pb transient over PNG+TIFF")
            try check(pbg.restorePending, "pb PNG+TIFF armed without double-counting oversize TIFF")
            pbg.flushPendingRestore()
            try check(!pbg.restorePending && testPb.data(forType: .png) == samplePng && testPb.data(forType: .tiff) != oversizeTiff, "pb PNG restored without TIFF duplication")

            let sampleTiff = Data([0x49, 0x49, 0x2A, 0x00, 0x08, 0x00, 0x00, 0x00])
            testPb.clearContents()
            let tiffOnlyItem = NSPasteboardItem()
            try check(tiffOnlyItem.setData(sampleTiff, forType: .tiff) && testPb.writeObjects([tiffOnlyItem]), "pb seed TIFF-only")
            try check(try linearPasteSync(pbg, "voice_tiff_only"), "pb transient over TIFF-only")
            pbg.flushPendingRestore()
            try check(!pbg.restorePending && testPb.data(forType: .tiff) == sampleTiff, "pb TIFF-only fallback restored")
            try check(pbg.workerSpawnCount == 1 && pbg.workerKillCount == 0, "pb reused single lazy worker across all normal tests")

            // 6) postEventsIfWithinDeadline + resolveClaudeWebAreaDeadlineMs pure helpers
            var postedExpiredCount = 0
            let expiredOk = postEventsIfWithinDeadline(
                events: [0x37, 0x09, 0x09, 0x37],
                deadlineMonoMs: 1000,
                nowMs: { 1000 },
                postEvent: { _ in postedExpiredCount += 1 }
            )
            try check(!expiredOk && postedExpiredCount == 0, "pre-keystroke expired deadline posts zero keyboard events")
            var postedValidCount = 0
            let validOk = postEventsIfWithinDeadline(
                events: [0x37, 0x09, 0x09, 0x37],
                deadlineMonoMs: 1001,
                nowMs: { 1000 },
                postEvent: { _ in postedValidCount += 1 }
            )
            try check(validOk && postedValidCount == 4, "pre-keystroke valid deadline posts all 4 keyboard events")
            try check(
                resolveClaudeWebAreaDeadlineMs(nowMs: 1000, budgetMs: 80, outerDeadlineMonoMs: 1180) == 1080,
                "claude web area deadline caps at own 80ms budget when outer deadline is looser"
            )
            try check(
                resolveClaudeWebAreaDeadlineMs(nowMs: 1000, budgetMs: 80, outerDeadlineMonoMs: 1035) == 1035,
                "claude web area deadline honors tighter outer 200ms deadline"
            )

            // 7) Cross-process stalled Promise (simulating 60s RDP hang):
            //    200ms hard timeout -> SIGKILL + waitpid reap (0 zombie) -> voice paste proceeds with nil snap ->
            //    next request lazily respawns worker and restores healthy clipboard.
            func spawnPromiseProvider(pbName: String, delayMs: Int, text: String) throws -> (pid: pid_t, inFd: Int32, cc: Int) {
                var inPipe: [Int32] = [-1, -1]
                var outPipe: [Int32] = [-1, -1]
                guard Darwin.pipe(&inPipe) == 0 else {
                    throw NSError(domain: "SelfCheck", code: 20, userInfo: [NSLocalizedDescriptionKey: "provider pipe failed"])
                }
                guard Darwin.pipe(&outPipe) == 0 else {
                    _ = Darwin.close(inPipe[0]); _ = Darwin.close(inPipe[1])
                    throw NSError(domain: "SelfCheck", code: 20, userInfo: [NSLocalizedDescriptionKey: "provider out pipe failed"])
                }
                setCloseOnExec(inPipe[0]); setCloseOnExec(inPipe[1])
                setCloseOnExec(outPipe[0]); setCloseOnExec(outPipe[1])
                let pidOpt = spawnChildProcess(
                    executablePath: resolveCurrentExecutablePath(),
                    arguments: [
                        "--self-check-promise-provider",
                        "--pasteboard-name", pbName,
                        "--delay-ms", "\(delayMs)",
                        "--text", text,
                    ],
                    stdinReadFd: inPipe[0],
                    stdoutWriteFd: outPipe[1]
                )
                _ = Darwin.close(inPipe[0])
                _ = Darwin.close(outPipe[1])
                guard let childPid = pidOpt else {
                    _ = Darwin.close(inPipe[1]); _ = Darwin.close(outPipe[0])
                    throw NSError(domain: "SelfCheck", code: 21, userInfo: [NSLocalizedDescriptionKey: "spawn provider failed"])
                }
                let readyLine = readLineWithDeadline(fd: outPipe[0], deadlineMonoMs: monotonicMs() &+ 3000) ?? ""
                _ = Darwin.close(outPipe[0])
                let parts = readyLine.trimmingCharacters(in: .whitespacesAndNewlines).split(separator: " ")
                guard parts.count == 2, parts[0] == "READY", let cc = Int(parts[1]) else {
                    _ = Darwin.kill(childPid, SIGKILL)
                    _ = Darwin.close(inPipe[1])
                    var st: Int32 = 0
                    _ = Darwin.waitpid(childPid, &st, 0)
                    throw NSError(domain: "SelfCheck", code: 22, userInfo: [NSLocalizedDescriptionKey: "provider did not emit READY (got \(readyLine))"])
                }
                return (childPid, inPipe[1], cc)
            }

            func stopPromiseProvider(_ prov: (pid: pid_t, inFd: Int32, cc: Int)) {
                _ = Darwin.kill(prov.pid, SIGKILL)
                _ = Darwin.close(prov.inFd)
                var st: Int32 = 0
                while true {
                    let w = Darwin.waitpid(prov.pid, &st, 0)
                    if w < 0 && errno == EINTR { continue }
                    break
                }
            }

            func waitPidReaped(_ pid: pid_t, timeoutSec: TimeInterval = 1.5) -> Bool {
                guard pid > 0 else { return true }
                let limit = Date().addingTimeInterval(timeoutSec)
                while Date() < limit {
                    if Darwin.kill(pid, 0) != 0 && errno == ESRCH {
                        return true
                    }
                    RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
                }
                return Darwin.kill(pid, 0) != 0 && errno == ESRCH
            }

            let promisePbNameStr = "avi.selfcheck.\(ProcessInfo.processInfo.processIdentifier).\(monotonicMs())"
            let promisePb = NSPasteboard(name: NSPasteboard.Name(promisePbNameStr))
            let promiseGuard = PasteboardGuard(pasteboard: promisePb, restoreDelayMs: 40, maxSnapshotBytes: 4096, maxCaptureMs: 200)
            defer {
                promiseGuard.shutdown()
                promisePb.releaseGlobally()
            }
            // First healthy read lazily spawns workerPid1
            promisePb.clearContents()
            _ = promisePb.setString("warmup_ok", forType: .string)
            let (_, warmSnap) = try captureSync(promiseGuard, deadlineMonoMs: monotonicMs() &+ 2000)
            try check(warmSnap != nil && promiseGuard.workerSpawnCount == 1, "pb lazy worker warmup succeeded")
            let workerPid1 = promiseGuard.currentWorkerPid
            try check(workerPid1 > 0, "pb workerPid1 active")

            // 7a) Stalled 2s Promise hits 200ms hard timeout -> SIGKILL + waitpid reap -> voice paste still proceeds cleanly
            let provStall = try spawnPromiseProvider(pbName: promisePbNameStr, delayMs: 2000, text: "stalled_rdp")
            defer { stopPromiseProvider(provStall) }
            try check(promisePb.changeCount == provStall.cc, "pb stalled promise changeCount matches")
            let t0 = monotonicMs()
            let (stallPreCc, stallSnap) = try captureSync(promiseGuard, deadlineMonoMs: t0 &+ 1250)
            let elapsedStall = monotonicMs() &- t0
            try check(stallSnap == nil, "pb stalled promise returned nil snapshot")
            try check(promiseGuard.workerKillCount == 1, "pb stalled promise killed worker once (got \(promiseGuard.workerKillCount))")
            try check(waitPidReaped(workerPid1), "pb stalled workerPid1 SIGKILLed and reaped (zero zombie)")
            try check(elapsedStall < 1000, "pb stalled promise hard timeout well below 2s stall (got \(elapsedStall)ms)")
            try check(promiseGuard.currentChangeCount == stallPreCc, "pb stalled promise left clipboard intact until write")
            try check(promiseGuard.writeTransient("voice_after_stalled_promise", snap: stallSnap), "pb paste succeeded after stalled promise")
            try check(!promiseGuard.restorePending && promisePb.string(forType: .string) == "voice_after_stalled_promise", "pb voice text landed without restore arm")

            // 7b) Next healthy copy lazily respawns workerPid2 and restores intact
            promisePb.clearContents()
            try check(promisePb.setString("local_healthy_after_stall", forType: .string), "pb seed healthy copy after stall")
            try check(try linearPasteSync(promiseGuard, "voice_after_respawn", deadlineMonoMs: monotonicMs() &+ 2000), "pb healthy paste after stall")
            let workerPid2 = promiseGuard.currentWorkerPid
            try check(promiseGuard.workerSpawnCount == 2 && workerPid2 > 0 && workerPid2 != workerPid1, "pb lazily respawned workerPid2")
            try check(promiseGuard.restorePending && promisePb.string(forType: .string) == "voice_after_respawn", "pb respawned worker armed restore")
            try check(promiseGuard.flushPendingRestore() && promisePb.string(forType: .string) == "local_healthy_after_stall", "pb restored healthy copy after stall")

            // 8) Mid-read changeCount change (user Cmd+C during worker read):
            //    NO recapture, NO paste refusal; drops stale snapshot so stale data never overwrites user's new copy.
            let provMid = try spawnPromiseProvider(pbName: promisePbNameStr, delayMs: 80, text: "old_slow_clip")
            defer { stopPromiseProvider(provMid) }
            var midCaptured: (Int, PasteboardGuard.ClipSnap?)?
            promiseGuard.captureSnapshotAsync(deadlineMonoMs: monotonicMs() &+ 1500) { preCc, snap in
                midCaptured = (preCc, snap)
            }
            let copyAt = Date().addingTimeInterval(0.020)
            while Date() < copyAt {
                RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
            }
            promisePb.clearContents()
            try check(promisePb.setString("user_fresh_mid_copy", forType: .string), "pb simulate mid-read user Cmd+C")
            let midLimit = Date().addingTimeInterval(2.0)
            while midCaptured == nil && Date() < midLimit {
                RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
            }
            guard let (midPreCc, midSnap) = midCaptured else {
                try check(false, "pb mid-read capture timed out")
                return 1
            }
            try check(promiseGuard.currentChangeCount != midPreCc, "pb detected mid-read changeCount mismatch")
            let midEffectiveSnap: PasteboardGuard.ClipSnap? = (promiseGuard.currentChangeCount == midPreCc) ? midSnap : nil
            try check(midEffectiveSnap == nil, "pb dropped stale snapshot on mid-read changeCount mismatch")
            try check(promiseGuard.writeTransient("voice_over_mid_copy", snap: midEffectiveSnap), "pb voice paste still succeeded on mid-read change")
            promiseGuard.armPendingRestoreTimer()
            try check(!promiseGuard.restorePending && promisePb.string(forType: .string) == "voice_over_mid_copy", "pb skipped restore so stale old_slow_clip is never restored")

            // 9) Pinned trigger windowId mismatch & pinned==0 (no trigger-time window) both discard drifted window B metadata
            let driftedMeta = queryFrontWindowMetadata(
                pid: 4242,
                bundleId: "com.example.editor",
                pinnedWindowId: 101,
                liveWindowNumberProvider: { _ in 202 }
            )
            try check(driftedMeta.hwnd == 101 && driftedMeta.title.isEmpty && driftedMeta.document.isEmpty, "pinned windowId drift discards window B title/document")
            let zeroPinnedMeta = queryFrontWindowMetadata(
                pid: 4242,
                bundleId: "com.example.editor",
                pinnedWindowId: 0,
                liveWindowNumberProvider: { _ in 303 }
            )
            try check(zeroPinnedMeta.hwnd == 0 && zeroPinnedMeta.title.isEmpty && zeroPinnedMeta.document.isEmpty, "pinned windowId == 0 never backfills later window B")

            // 10) Hotkey AX gating, multi-instance Ghostty AXTitle gating & Claude Desktop AXWebArea probe gating
            try check(shouldProbeAxForEventKind("ptt_start") && shouldProbeAxForEventKind("toggle"), "start/toggle events allow AX probe")
            try check(!shouldProbeAxForEventKind("ptt_stop") && !shouldProbeAxForEventKind("ptt_cancel") && !shouldProbeAxForEventKind("hold_cancel"), "stop/cancel events skip AX probe")
            try check(!shouldProbeAxTitle(bundleId: "com.mitchellh.ghostty", appInstances: 0), "ghostty with 0 instances skips AXTitle")
            try check(!shouldProbeAxTitle(bundleId: "com.mitchellh.ghostty", appInstances: 1), "single-instance ghostty skips AXTitle")
            try check(shouldProbeAxTitle(bundleId: "com.mitchellh.ghostty", appInstances: 2), "multi-instance ghostty probes AXTitle")
            try check(shouldProbeAxTitle(bundleId: "COM.MITCHELLH.GHOSTTY", appInstances: 3), "multi-instance ghostty AXTitle check is case-insensitive")
            try check(shouldProbeAxTitle(bundleId: "com.apple.Terminal", appInstances: 1), "non-ghostty single instance probes AXTitle")
            try check(shouldProbeAxTitle(bundleId: "", appInstances: 1), "empty bundleId probes AXTitle")
            try check(isGhosttyBundleId("com.mitchellh.ghostty") && isGhosttyBundleId(" COM.MITCHELLH.GHOSTTY "), "isGhosttyBundleId matches case-insensitively")
            try check(!isGhosttyBundleId("com.apple.Terminal") && !isGhosttyBundleId(""), "isGhosttyBundleId rejects non-ghostty bundleIds")
            var queriedInstanceBundles: [String] = []
            let fakeCountProvider: (String) -> Int = { bid in
                queriedInstanceBundles.append(bid)
                switch bid {
                case "com.mitchellh.ghostty": return 2
                case "com.apple.Terminal": return 3
                case "com.googlecode.iterm2": return 4
                case "com.anysphere.sand": return 1
                default: return 99
                }
            }
            try check(runningInstanceCount(bundleId: "", countProvider: fakeCountProvider) == 0, "empty bundleId skips runningInstanceCount enumeration")
            try check(runningInstanceCount(bundleId: "com.apple.Safari", countProvider: fakeCountProvider) == 0, "non-counted bundleId skips runningInstanceCount enumeration")
            try check(runningInstanceCount(bundleId: "com.mitchellh.ghostty", allowProbe: false, countProvider: fakeCountProvider) == 0, "allowProbe=false skips ghostty runningInstanceCount enumeration")
            try check(runningInstanceCount(bundleId: "com.apple.Terminal", allowProbe: false, countProvider: fakeCountProvider) == 0, "allowProbe=false skips Terminal runningInstanceCount enumeration")
            try check(runningInstanceCount(bundleId: "com.googlecode.iterm2", allowProbe: false, countProvider: fakeCountProvider) == 0, "allowProbe=false skips iTerm2 runningInstanceCount enumeration")
            try check(runningInstanceCount(bundleId: "com.anysphere.sand", allowProbe: false, countProvider: fakeCountProvider) == 0, "allowProbe=false skips Grok Bot runningInstanceCount enumeration")
            try check(queriedInstanceBundles.isEmpty, "skipped/non-counted runningInstanceCount never invokes provider")
            try check(runningInstanceCount(bundleId: " COM.MITCHELLH.GHOSTTY ", countProvider: fakeCountProvider) == 2, "ghostty runningInstanceCount passes canonical bundleId and returns count")
            try check(runningInstanceCount(bundleId: "com.apple.terminal", countProvider: fakeCountProvider) == 3, "Terminal runningInstanceCount maps lowercase input to canonical com.apple.Terminal")
            try check(runningInstanceCount(bundleId: "COM.GOOGLECODE.ITERM2", countProvider: fakeCountProvider) == 4, "iTerm2 runningInstanceCount passes canonical com.googlecode.iterm2")
            try check(runningInstanceCount(bundleId: " COM.ANYSPHERE.SAND ", countProvider: fakeCountProvider) == 1, "Grok Bot runningInstanceCount passes canonical com.anysphere.sand")
            try check(queriedInstanceBundles == ["com.mitchellh.ghostty", "com.apple.Terminal", "com.googlecode.iterm2", "com.anysphere.sand"], "runningInstanceCount queries exact canonical bundleIds for all counted apps")
            try check(runningInstanceCount(bundleId: "com.mitchellh.ghostty") >= 0 && runningInstanceCount(bundleId: "com.apple.Terminal") >= 0 && runningInstanceCount(bundleId: "com.googlecode.iterm2") >= 0 && runningInstanceCount(bundleId: "com.anysphere.sand") >= 0, "live runningInstanceCount returns non-negative counts for all counted apps")
            let multiGhosttyDrifted = queryFrontWindowMetadata(
                pid: 4242,
                bundleId: "com.mitchellh.ghostty",
                pinnedWindowId: 101,
                appInstances: 2,
                liveWindowNumberProvider: { _ in 202 }
            )
            try check(multiGhosttyDrifted.hwnd == 101 && multiGhosttyDrifted.title.isEmpty && multiGhosttyDrifted.document.isEmpty, "multi-instance ghostty drifted pinnedWindowId discards metadata cleanly")
            try check(shouldProbeWebAreaForEventKind("ptt_start") && shouldProbeWebAreaForEventKind("toggle"), "start/toggle events allow deep web area probe")
            try check(!shouldProbeWebAreaForEventKind("ptt_stop") && !shouldProbeWebAreaForEventKind("ptt_cancel") && !shouldProbeWebAreaForEventKind("hold_cancel"), "stop/cancel events skip deep web area probe")
            try check(shouldProbeWebAreaTitle(bundleId: "com.anthropic.claudefordesktop", windowTitle: "", allowDeepProbe: true), "claude desktop allows deep web area probe")
            try check(!shouldProbeWebAreaTitle(bundleId: "com.anthropic.claudefordesktop", windowTitle: "Claude", allowDeepProbe: false), "claude desktop respects allowDeepProbe=false")
            try check(!shouldProbeWebAreaTitle(bundleId: "com.openai.codex", windowTitle: "Claude", allowDeepProbe: true), "non-claude bundleId skips web area probe")
            let sampleUuid = "11111111-2222-4333-8444-555555555555"
            try check(isClaudeShellWebArea(urlRaw: "file:///Applications/Claude.app/Contents/Resources/main_window/index.html", title: ""), "file:// main_window shell AXWebArea allows descent")
            try check(!isClaudeShellWebArea(urlRaw: "app://localhost/cowork/local_\(sampleUuid)", title: "Weekly Plan - Claude"), "app:// content AXWebArea blocks internal DOM descent")
            try check(sanitizeWebAreaUrl("app://LOCALHOST/cowork/local_\(sampleUuid)?token=secret#frag") == "app://localhost/cowork/local_\(sampleUuid)", "sanitizeWebAreaUrl strips query/fragment and lowercases trusted scheme/host")
            try check(sanitizeWebAreaUrl("app://user:pass@LOCALHOST/cowork/local_\(sampleUuid)?token=secret#frag") == kRejectedWebAreaUrl, "sanitizeWebAreaUrl rejects userinfo instead of laundering to localhost")
            try check(sanitizeWebAreaUrl("app://@localhost/epitaxy/local_\(sampleUuid)") == kRejectedWebAreaUrl, "sanitizeWebAreaUrl rejects bare @ userinfo")
            try check(sanitizeWebAreaUrl("app://localhost:8080/epitaxy/local_\(sampleUuid)") == kRejectedWebAreaUrl, "sanitizeWebAreaUrl rejects port as non-session sentinel")
            try check(sanitizeWebAreaUrl("https://evil.example/code/local_\(sampleUuid)") == kRejectedWebAreaUrl, "sanitizeWebAreaUrl rejects untrusted host as non-session sentinel")
            try check(sanitizeWebAreaUrl("file:///etc/passwd").isEmpty, "sanitizeWebAreaUrl skips file:// shell URLs")
            try check(sanitizeWebAreaUrl("app://localhost/new\nInjected") == kRejectedWebAreaUrl, "sanitizeWebAreaUrl rejects control chars as non-session sentinel")
            try check(isClaudeSessionRouteUrl("app://localhost/cowork/local_\(sampleUuid)"), "isClaudeSessionRouteUrl accepts app://localhost cowork UUID")
            try check(isClaudeSessionRouteUrl("app://localhost/epitaxy/local_\(sampleUuid)"), "isClaudeSessionRouteUrl accepts app://localhost epitaxy UUID")
            try check(isClaudeSessionRouteUrl("https://claude.ai/code/local_\(sampleUuid)"), "isClaudeSessionRouteUrl accepts https://claude.ai code UUID")
            try check(!isClaudeSessionRouteUrl("app://evil.local/cowork/local_\(sampleUuid)"), "isClaudeSessionRouteUrl rejects untrusted app host")
            try check(!isClaudeSessionRouteUrl("app://localhost:8080/cowork/local_\(sampleUuid)"), "isClaudeSessionRouteUrl rejects port on localhost")
            try check(!isClaudeSessionRouteUrl("https://evil.example/cowork/local_\(sampleUuid)"), "isClaudeSessionRouteUrl rejects untrusted https host")
            try check(!isClaudeSessionRouteUrl("https://claude.ai:8443/cowork/local_\(sampleUuid)"), "isClaudeSessionRouteUrl rejects port on claude.ai")
            try check(!isClaudeSessionRouteUrl("app://localhost/cowork/local_short"), "isClaudeSessionRouteUrl rejects non-UUID local id")
            try check(!isClaudeSessionRouteUrl("app://localhost/cowork/local_\(sampleUuid)/extra"), "isClaudeSessionRouteUrl rejects trailing path segments")
            try check(!isClaudeSessionRouteUrl("app://localhost/prefix/cowork/local_\(sampleUuid)"), "isClaudeSessionRouteUrl rejects prefixed path segments")
            try check(!isClaudeSessionRouteUrl(kRejectedWebAreaUrl), "isClaudeSessionRouteUrl rejects about:rejected sentinel")
            try check(sanitizeWebAreaTitle("Line1\nLine2 - Claude").isEmpty, "sanitizeWebAreaTitle rejects control chars")
            try check(sanitizeWebAreaTitle(String(repeating: "a", count: 600)).isEmpty, "sanitizeWebAreaTitle rejects oversized title > 512 chars")
            try check(selectPreferredWebAreaTitle(["", "Claude", "  claude  "]).isEmpty, "selectPreferredWebAreaTitle ignores empty and generic Claude")
            try check(selectPreferredWebAreaTitle(["Sidebar", "Refactor Auth - Claude Code", "Other - Claude"]) == "Refactor Auth - Claude Code", "selectPreferredWebAreaTitle prefers Claude Code suffix over plain title")
            try check(selectPreferredWebAreaTitle(["Sidebar", "Weekly Plan \u{2014} Claude"]) == "Weekly Plan \u{2014} Claude", "selectPreferredWebAreaTitle prefers em-dash Claude suffix")
            try check(selectPreferredWebAreaTitle([" - Claude", "Fallback Web Title"]) == "Fallback Web Title", "selectPreferredWebAreaTitle ignores empty-prefix suffix and falls back")
            let selNested = selectPreferredWebAreaResult([
                ("", ""),
                ("Shell", ""),
                ("Spoof - Claude", "https://evil.example/cowork/local_\(sampleUuid)"),
                ("Weekly Plan - Claude", "app://localhost/cowork/local_\(sampleUuid)"),
            ])
            try check(selNested.title == "Weekly Plan - Claude" && selNested.pageUrl == "app://localhost/cowork/local_\(sampleUuid)", "selectPreferredWebAreaResult picks trusted app:// session WebArea over untrusted host")
            let selTrustedOverUntrusted = selectPreferredWebAreaResult([
                ("Spoof - Claude", "app://evil.host/cowork/local_\(sampleUuid)"),
                ("Claude", "app://localhost/new"),
            ])
            try check(selTrustedOverUntrusted.pageUrl == "app://localhost/new", "selectPreferredWebAreaResult prefers trusted app://localhost/new over untrusted app:// host")
            let selUserinfoOnly = selectPreferredWebAreaResult([
                ("Refactor Auth - Claude Code", "app://user:pass@localhost/epitaxy/local_\(sampleUuid)"),
            ])
            try check(selUserinfoOnly.pageUrl == kRejectedWebAreaUrl, "selectPreferredWebAreaResult emits non-empty about:rejected for userinfo-only WebArea so Python stays fail-closed")
            let selBlank = selectPreferredWebAreaResult([
                ("Claude", "app://localhost/epitaxy"),
            ])
            try check(selBlank.title == "Claude" && selBlank.pageUrl == "app://localhost/epitaxy", "selectPreferredWebAreaResult preserves blank app:// route for Python fail-closed check")

            // 11) Deferred auto-paste lightweight probe gating (single & multi-target), 50ms shared AXTitle budget,
            //     paste_shortcut_seq / key_count_available, & atomic owned persistent fallback clipboard_seq
            try check(shouldQueryDeferredHwnd(wantBundleId: "", currentBundleId: "com.apple.Safari"), "deferred_probe empty wantBundleId allows CGWindowList")
            try check(shouldQueryDeferredHwnd(wantBundleId: "com.mitchellh.ghostty", currentBundleId: "COM.MITCHELLH.GHOSTTY"), "deferred_probe matches wantBundleId case-insensitively")
            try check(!shouldQueryDeferredHwnd(wantBundleId: "com.mitchellh.ghostty", currentBundleId: "com.apple.Safari"), "deferred_probe skips CGWindowList when frontmost bundle differs")
            try check(!shouldQueryDeferredHwnd(wantBundleId: "com.mitchellh.ghostty", currentBundleId: ""), "deferred_probe skips CGWindowList when frontmost bundle empty")
            try check(shouldQueryDeferredHwnd(wantBundleIds: ["com.mitchellh.ghostty", "com.apple.Terminal"], currentBundleId: "COM.APPLE.TERMINAL"), "deferred_probe multi-target wantBundleIds matches second bundle")
            try check(!shouldQueryDeferredHwnd(wantBundleIds: ["com.mitchellh.ghostty", "com.apple.Terminal"], currentBundleId: "com.google.Chrome"), "deferred_probe multi-target wantBundleIds skips CGWindowList off-app")
            try check(shouldProbeDeferredTitle(wantTitleForHwnd: 42, currentHwnd: 42), "deferred_probe probes AXTitle only when hwnd matches wantTitleForHwnd")
            try check(!shouldProbeDeferredTitle(wantTitleForHwnd: 0, currentHwnd: 42), "deferred_probe skips AXTitle when wantTitleForHwnd == 0")
            try check(!shouldProbeDeferredTitle(wantTitleForHwnd: 42, currentHwnd: 99), "deferred_probe skips AXTitle when hwnd differs")
            try check(shouldProbeDeferredTitle(wantTitleForHwnds: [42, 84], currentHwnd: 84), "deferred_probe multi-target wantTitleForHwnds matches second hwnd")
            try check(!shouldProbeDeferredTitle(wantTitleForHwnds: [42, 84], currentHwnd: 99), "deferred_probe multi-target wantTitleForHwnds skips AXTitle off-window")
            try check(resolveFastAxRemainingTimeoutSec(nowMs: 1000, deadlineMs: 1050) == 0.05, "shared 50ms AXTitle budget full remaining")
            try check(resolveFastAxRemainingTimeoutSec(nowMs: 1040, deadlineMs: 1050) == 0.01, "shared 50ms AXTitle budget shrinks across calls")
            try check(resolveFastAxRemainingTimeoutSec(nowMs: 1045, deadlineMs: 1050) == nil, "shared 50ms AXTitle budget stops at <=5ms floor")
            try check(resolveFastAxRemainingTimeoutSec(nowMs: 1060, deadlineMs: 1050) == nil, "shared 50ms AXTitle budget stops after deadline")
            try check(queryWindowAxTitleFast(pid: 0, budgetMs: 50).isEmpty, "queryWindowAxTitleFast returns empty for pid <= 0")
            try check(isPasteShortcutEvent(keyCode: kVirtualKeyAnsiV, modifierFlags: [.command]), "paste_shortcut_seq matches Cmd+V")
            try check(isPasteShortcutEvent(keyCode: kVirtualKeyAnsiV, modifierFlags: [.command, .shift]), "paste_shortcut_seq matches Cmd+Shift+V")
            try check(isPasteShortcutEvent(keyCode: kVirtualKeyAnsiV, modifierFlags: [.command, .option, .shift]), "paste_shortcut_seq matches Cmd+Opt+Shift+V")
            try check(!isPasteShortcutEvent(keyCode: kVirtualKeyAnsiV, modifierFlags: []), "paste_shortcut_seq ignores plain V")
            try check(!isPasteShortcutEvent(keyCode: kVirtualKeyAnsiV, modifierFlags: [.control]), "paste_shortcut_seq ignores Ctrl+V")
            try check(!isPasteShortcutEvent(keyCode: 8, modifierFlags: [.command]), "paste_shortcut_seq ignores Cmd+C")
            _ = NSEvent.pressedMouseButtons
            let combinedKeyCount = Int(CGEventSource.counterForEventType(.combinedSessionState, eventType: .keyDown))
            try check(combinedKeyCount >= 0, "CGEventSource combinedSessionState keyDown counter readable")
            let keyCountAvail = CGPreflightListenEventAccess()
            _ = keyCountAvail
            let dpPb = NSPasteboard(name: NSPasteboard.Name("avi.selfcheck.dp.\(ProcessInfo.processInfo.processIdentifier).\(monotonicMs())"))
            let dpGuard = PasteboardGuard(pasteboard: dpPb)
            defer {
                dpGuard.shutdown()
                dpPb.releaseGlobally()
            }
            let dpBeforeCc = dpGuard.currentChangeCount
            let (dpWritten, dpReason, dpOwnedCc) = dpGuard.writePersistentFallbackIfWithinDeadline(
                "deferred_fallback_check",
                deadlineMonoMs: monotonicMs() &+ 2000
            )
            try check(dpWritten && dpReason == "clipboard_only", "persistent fallback write succeeded for deferred_paste")
            try check(dpOwnedCc != nil && dpOwnedCc != dpBeforeCc && dpOwnedCc == dpPb.changeCount, "persistent fallback returns exact owned NSPasteboard changeCount")
            try check(dpPb.string(forType: .string) == "deferred_fallback_check", "persistent fallback stored exact text")
            // Concurrent external copy in micro-window -> writePersistentFallback must NOT adopt foreign changeCount
            let (dpRaceWritten, dpRaceReason, dpRaceCc) = dpGuard.writePersistentFallbackIfWithinDeadline(
                "deferred_fallback_raced",
                deadlineMonoMs: monotonicMs() &+ 2000,
                afterWriteHook: {
                    dpPb.clearContents()
                    _ = dpPb.setString("user_external_copy", forType: .string)
                }
            )
            try check(dpRaceWritten && dpRaceReason == "clipboard_only" && dpRaceCc == nil, "persistent fallback returns nil clipboard_seq on concurrent overwrite")
            try check(dpPb.string(forType: .string) == "user_external_copy", "concurrent user copy preserved")
            let dpReplyWithSeq = buildPasteCmdVReplyPayload(
                seqId: 7, ok: true, posted: false, clip: true, reason: "clipboard_only", fgName: "",
                clipSeq: dpOwnedCc, pasteShortcutSeq: 5, consumedFallbackIds: [11, 12]
            )
            try check((dpReplyWithSeq["clipboard_seq"] as? Int) == dpOwnedCc && (dpReplyWithSeq["paste_shortcut_seq"] as? Int) == 5 && (dpReplyWithSeq["consumed_fallback_ids"] as? [Int]) == [11, 12], "persistent fallback reply atomically includes clipboard_seq, paste_shortcut_seq, and consumed_fallback_ids")
            let dpReplyNoSeq = buildPasteCmdVReplyPayload(
                seqId: 8, ok: true, posted: false, clip: true, reason: "clipboard_only", fgName: "",
                clipSeq: nil, pasteShortcutSeq: 5
            )
            try check(dpReplyNoSeq["clipboard_seq"] == nil && dpReplyNoSeq["paste_shortcut_seq"] == nil, "raced persistent fallback reply omits both clipboard_seq and paste_shortcut_seq")

            // 12) v0.27.14 fallback_id receipt, double-hop plain-text restore rebinding, 8-slot consumed ring,
            //     clearIfFallbackIdMatches hit/miss, and AVI_INJECT_TAG check
            let fbPb = NSPasteboard(name: NSPasteboard.Name("avi.selfcheck.fb.\(ProcessInfo.processInfo.processIdentifier).\(monotonicMs())"))
            let fbGuard = PasteboardGuard(pasteboard: fbPb, restoreDelayMs: 5000)
            defer {
                fbGuard.shutdown()
                fbPb.releaseGlobally()
            }
            let (fbW1, fbIdC) = fbGuard.writePersistentFallback("slot_c_plain")
            try check(fbW1 && fbIdC != nil && fbGuard.activeFallbackId == fbIdC!, "fallback_id receipt minted on persistent write")
            // Hop 1: A borrows clipboard via captureSnapshotAsync -> writeTransient -> flushPendingRestore
            var hop1Snap: PasteboardGuard.ClipSnap? = nil
            var hop1Done = false
            fbGuard.captureSnapshotAsync(deadlineMonoMs: monotonicMs() &+ 1000) { _, snap in
                hop1Snap = snap
                hop1Done = true
            }
            let h1Limit = Date().addingTimeInterval(1.0)
            while !hop1Done && Date() < h1Limit { RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.002)) }
            try check(hop1Done && fbGuard.writeTransient("borrow_a", snap: hop1Snap), "hop 1 transient write succeeded")
            try check(fbGuard.flushPendingRestore(), "hop 1 flush succeeded")
            let hop1Seq = fbPb.changeCount
            try check(fbPb.string(forType: .string) == "slot_c_plain", "hop 1 restored exact plain fallback text")
            try check(!(fbPb.types?.contains(PasteboardGuard.ownRestoredMarker) ?? false) && !(fbPb.types?.contains(PasteboardGuard.transientType) ?? false), "hop 1 plain fallback restore omits hidden markers")
            try check(fbGuard.activeFallbackId == fbIdC! && hop1Seq != fbIdC!, "hop 1 preserved logical fallback_id across new changeCount")

            // Hop 2: B borrows clipboard again -> flush restores clean plain text and STILL preserves logical fbIdC
            var hop2Snap: PasteboardGuard.ClipSnap? = nil
            var hop2Done = false
            fbGuard.captureSnapshotAsync(deadlineMonoMs: monotonicMs() &+ 1000) { _, snap in
                hop2Snap = snap
                hop2Done = true
            }
            let h2Limit = Date().addingTimeInterval(1.0)
            while !hop2Done && Date() < h2Limit { RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.002)) }
            try check(hop2Done && fbGuard.writeTransient("borrow_b", snap: hop2Snap), "hop 2 transient write succeeded")
            try check(fbGuard.flushPendingRestore(), "hop 2 flush succeeded")
            let hop2Seq = fbPb.changeCount
            try check(hop2Seq != hop1Seq && fbPb.string(forType: .string) == "slot_c_plain", "hop 2 restored exact plain fallback text")
            try check(!(fbPb.types?.contains(PasteboardGuard.ownRestoredMarker) ?? false) && !(fbPb.types?.contains(PasteboardGuard.transientType) ?? false), "hop 2 plain fallback restore omits hidden markers")
            try check(fbGuard.activeFallbackId == fbIdC!, "hop 2 preserved logical fallback_id")

            // clearIfFallbackIdMatches hit clears clipboard; external overwrite skips without clobbering
            try check(fbGuard.clearIfFallbackIdMatches(fbIdC!), "clearIfFallbackIdMatches hit clears matching fallback")
            try check((fbPb.pasteboardItems ?? []).isEmpty && fbGuard.activeFallbackId == 0, "clearIfFallbackIdMatches emptied clipboard and cleared tracking")
            let (_, fbIdKeep) = fbGuard.writePersistentFallback("slot_keep")
            try check(fbIdKeep != nil && fbGuard.activeFallbackId == fbIdKeep!, "setup clear-skip fallback")
            fbPb.clearContents()
            _ = fbPb.setString("user_external_x", forType: .string)
            try check(!fbGuard.clearIfFallbackIdMatches(fbIdKeep!), "clearIfFallbackIdMatches must skip after external user copy")
            try check(fbPb.string(forType: .string) == "user_external_x", "external user copy preserved after skipped clear")

            // M9: clearIfFallbackIdMatches while another Cmd+V (B) is borrowing clipboard over A converts
            // pending .plainFallback(A) to .clearOnly without prematurely clearing B or resurrecting A.
            let (_, fbIdBorrowA) = fbGuard.writePersistentFallback("slot_a_under_b")
            try check(fbIdBorrowA != nil && fbGuard.activeFallbackId == fbIdBorrowA!, "M9 setup fallback A")
            var m9Snap: PasteboardGuard.ClipSnap? = nil
            var m9SnapDone = false
            fbGuard.captureSnapshotAsync(deadlineMonoMs: monotonicMs() &+ 1000) { _, snap in
                m9Snap = snap
                m9SnapDone = true
            }
            let m9Limit = Date().addingTimeInterval(1.0)
            while !m9SnapDone && Date() < m9Limit { RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.002)) }
            try check(m9SnapDone && fbGuard.writeTransient("borrow_b_transient", snap: m9Snap), "M9 B transient write over A succeeded")
            try check(fbGuard.activeFallbackId == 0 && fbGuard.restorePending, "M9 activeFallbackId cleared while B owns transient")
            try check(!fbGuard.clearIfFallbackIdMatches(fbIdBorrowA! + 999), "M9 mismatched id must not promote pending plainFallback")
            try check(fbGuard.clearIfFallbackIdMatches(fbIdBorrowA!), "M9 matching savedFallbackId must promote pending plainFallback to clearOnly")
            try check(fbPb.string(forType: .string) == "borrow_b_transient" && fbGuard.restorePending, "M9 B transient clip stays intact until 1.2s timer fires")
            try check(fbGuard.flushPendingRestore(), "M9 flush after promotion succeeded")
            try check((fbPb.pasteboardItems ?? []).isEmpty && fbGuard.activeFallbackId == 0, "M9 flush cleared clipboard without resurrecting A")

            // M9b: if user copies X after promotion, flush still respects changeCount and preserves X
            let (_, fbIdBorrowA2) = fbGuard.writePersistentFallback("slot_a2_under_b")
            try check(fbIdBorrowA2 != nil, "M9b setup fallback A2")
            var m9bSnap: PasteboardGuard.ClipSnap? = nil
            var m9bDone = false
            fbGuard.captureSnapshotAsync(deadlineMonoMs: monotonicMs() &+ 1000) { _, snap in
                m9bSnap = snap
                m9bDone = true
            }
            let m9bLimit = Date().addingTimeInterval(1.0)
            while !m9bDone && Date() < m9bLimit { RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.002)) }
            try check(m9bDone && fbGuard.writeTransient("borrow_b2_transient", snap: m9bSnap), "M9b B2 transient write succeeded")
            try check(fbGuard.clearIfFallbackIdMatches(fbIdBorrowA2!), "M9b matching savedFallbackId promoted to clearOnly")
            fbPb.clearContents()
            _ = fbPb.setString("user_x_mid_restore", forType: .string)
            _ = fbGuard.flushPendingRestore()
            try check(fbPb.string(forType: .string) == "user_x_mid_restore" && fbGuard.activeFallbackId == 0, "M9b user copy during restore window preserved after promotion")

            // 8-slot consumedFallbackIds ring: Cmd+V(A) -> Cmd+C(X) -> Cmd+V(X) records A and ignores X
            let (_, fbIdA) = fbGuard.writePersistentFallback("slot_a_manual")
            try check(fbIdA != nil, "setup manual consume A")
            fbGuard.recordPhysicalPasteShortcut()
            fbPb.clearContents()
            _ = fbPb.setString("user_x_manual", forType: .string)
            fbGuard.recordPhysicalPasteShortcut()
            try check(fbGuard.consumedFallbackIdsSnapshot() == [fbIdA!], "consumed ring recorded A and ignored X")
            var lastIds: [Int] = []
            for idx in 0..<9 {
                let (_, nextId) = fbGuard.writePersistentFallback("slot_ring_\(idx)")
                fbGuard.recordPhysicalPasteShortcut()
                if let nid = nextId { lastIds.append(nid) }
            }
            try check(fbGuard.consumedFallbackIdsSnapshot() == Array(lastIds.suffix(8)), "consumedFallbackIds ring retains latest 8 distinct IDs")
            try check(AVI_INJECT_TAG != 0, "AVI_INJECT_TAG sentinel non-zero for injected Cmd+V filtering")
        }

        let hudLayoutCases = try runHudLayoutSelfCheck()
        let pasteGuardChecks = try runPasteGuardSelfCheck()
        let audioMonitorChecks = try runAudioMonitorSelfCheck()
        let windowSelectionChecks = try runWindowSelectionSelfCheck()
        if let dumpDir = dumpHudPngDir, !dumpDir.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            try dumpHudPreviewPngs(to: dumpDir)
        }

        #if arch(arm64)
        let archName = "arm64"
        #elseif arch(x86_64)
        let archName = "x86_64"
        #else
        let archName = "unknown"
        #endif
        writeJsonLine(["ok": true, "mode": "self-check", "arch": archName, "rcontrol_vk": String(format: "0x%02X", rctrl.primaryKeyCode), "rcontrol_mask": String(format: "0x%04X", rctrl.deviceMask), "ui_culture": hostUiCulture(), "ax_trusted": AXIsProcessTrusted(), "listen_event_access": CGPreflightListenEventAccess(), "hud_layout_cases": hudLayoutCases, "hotkey_fsm_checks": hotkeyFsmChecks, "paste_guard_checks": pasteGuardChecks, "audio_monitor_checks": audioMonitorChecks, "window_selection_checks": windowSelectionChecks, "audio_status": audioSt])
        return 0
    } catch {
        fputs("self-check error: \(error.localizedDescription)\n", stderr)
        return 1
    }
}

private func runPasteGuardSelfCheck() throws -> Int {
    var checks = 0
    func assertPG(_ cond: Bool, _ msg: String) throws {
        if !cond {
            throw NSError(domain: "SelfCheck", code: 30, userInfo: [NSLocalizedDescriptionKey: "paste guard self-check failed: \(msg)"])
        }
        checks += 1
    }

    // 1. Swift <-> Python equivalence matrix for normalizeTerminalTitleForDrift
    let normCases: [(String, String)] = [
        ("", ""),
        ("   ", ""),
        ("  \u{280b} \u{25d1} \u{2734}  ", ""),
        ("Administrator:", ""),
        ("Administrator: \u{280b}", ""),
        ("\u{7ba1}\u{7406}\u{5458}: \u{25cf}", ""),
        ("\u{280b} agent-voice-input", "agent-voice-input"),
        ("\u{2819} agent-voice-input", "agent-voice-input"),
        ("\u{25d0}   build   task  ", "build task"),
        ("\u{2733} Claude Code", "Claude Code"),
        ("\u{00b7} Claude Code", "Claude Code"),
        ("foo * bar", "foo * bar"),
        ("* foo * bar", "foo * bar"),
        ("repo \u{280b} build", "repo build"),
        ("[1/2] \u{280b} zsh", "[1/2] zsh"),
        ("[1/2] \u{2819} zsh", "[1/2] zsh"),
        ("[2/2] zsh", "[2/2] zsh"),
        ("Administrator: [1/2] \u{280b} zsh", "[1/2] zsh"),
        ("[1/2] Administrator: \u{280b} repo", "[1/2] repo"),
        ("0:0.0 \"bash\"", "0:0.0 \"bash\""),
        ("0:0.1 \"bash\"", "0:0.1 \"bash\""),
        ("0:0.0 \u{280b} \"bash\"", "0:0.0 \"bash\""),
        ("[1/2] 0:0.1 \u{280b} zsh", "[1/2] 0:0.1 zsh"),
        ("[1/2] \u{280b}", "[1/2]"),
        ("1:2* \u{7ba1}\u{7406}\u{5458}: \u{25cf} repo", "1:2* repo"),
        ("[ . ] Action Required | proj | title | 01a2a3", "Action Required | proj | title | 01a2a3"),
        ("[ ! ] Action Required | proj | title | 01a2a3", "Action Required | proj | title | 01a2a3"),
        ("[ .. ] Action Required | proj | title | 01a2a3", "Action Required | proj | title | 01a2a3"),
        ("[ ... ] Action Required | proj | title | 01a2a3", "Action Required | proj | title | 01a2a3"),
        ("[ * ] Action Required | proj | title | 01a2a3", "Action Required | proj | title | 01a2a3"),
        ("[ \u{00b7} ] Action Required | proj | title | 01a2a3", "Action Required | proj | title | 01a2a3"),
        ("[ \u{2022} ] Action Required | proj | title | 01a2a3", "Action Required | proj | title | 01a2a3"),
        ("[1/2] [ ! ] \u{280b} bash", "[1/2] bash"),
        ("[0:1] [ . ] proj", "[0:1] proj"),
        ("[0:1] [ ! ] proj", "[0:1] proj"),
        ("[0:1.2] [ .. ] proj", "[0:1.2] proj"),
        ("Administrator: [ . ] Action Required", "Action Required"),
        ("\u{280b} [ ! ] repo", "repo"),
        ("[ . ]", "[ . ]"),
        ("[ ! ]", "[ ! ]"),
        ("[ . ] \u{280b}", "[ . ]"),
        ("[ ! ] *", "[ ! ] *"),
        ("[ . ] \u{280b} repo", "repo"),
        ("[ . ] [1/2]", "[1/2]"),
        ("[1/2] [ . ] \u{280b}", "[1/2] [ . ]"),
        ("[  !  ] prod", "[ ! ] prod"),
        ("[!] prod", "[!] prod"),
        ("[!!] prod", "[!!] prod"),
        ("[!*] prod", "[!*] prod"),
        ("[ !* ] prod", "[ !* ] prod"),
        ("[1/2] bash", "[1/2] bash"),
        ("[0:1] tmux", "[0:1] tmux"),
        ("[tab 2] zsh", "[tab 2] zsh"),
        ("[main] repo", "[main] repo"),
        ("[ ] repo", "[ ] repo"),
        ("[....] repo", "[....] repo"),
        ("[\u{ff11}/\u{ff12}] [ . ] proj", "[\u{ff11}/\u{ff12}] [ . ] proj"),
        ("foo\u{001f}bar", "foo\u{001f}bar"),
        ("[ . ]\u{00a0}proj", "[ . ]\u{00a0}proj"),
        ("foo\r\n  bar", "foo bar"),
    ]
    for (raw, want) in normCases {
        let got = normalizeTerminalTitleForDrift(raw)
        try assertPG(got == want, "normalizeTerminalTitleForDrift(\(raw.debugDescription)) got \(got.debugDescription) want \(want.debugDescription)")
    }
    try assertPG(
        normalizeTerminalTitleForDrift("[ . ] Action Required | proj | title | 01a2a3") == normalizeTerminalTitleForDrift("[ ! ] Action Required | proj | title | 01a2a3"),
        "bracket blink [ . ] vs [ ! ] must normalize identically"
    )
    try assertPG(
        normalizeTerminalTitleForDrift("[0:1] [ . ] proj") == normalizeTerminalTitleForDrift("[0:1] [ ! ] proj"),
        "bracket tmux [0:1] + blink [ . ] vs [ ! ] must normalize identically"
    )
    try assertPG(
        normalizeTerminalTitleForDrift("[0:1] proj") != normalizeTerminalTitleForDrift("[0:2] proj"),
        "distinct [0:1] vs [0:2] bracket tmux indices must not collide"
    )
    try assertPG(
        normalizeTerminalTitleForDrift("[1/2] zsh") != normalizeTerminalTitleForDrift("[2/2] zsh"),
        "distinct [1/2] vs [2/2] indices must not collide"
    )
    try assertPG(
        normalizeTerminalTitleForDrift("0:0.0 bash") != normalizeTerminalTitleForDrift("0:0.1 bash"),
        "distinct 0:0.0 vs 0:0.1 indices must not collide"
    )

    // 2. Swift <-> Python equivalence matrix for extractTitleSessionToken (3 formats, priority, last-match)
    let tokenCases: [(String, String)] = [
        ("", ""),
        ("feat/codex-config", ""),
        ("[1/2] zsh", ""),
        ("short [#12345]", ""),
        ("claude [claude:#DEADBEEF]", "deadbeef"),
        ("codex [codex:12345678]", "12345678"),
        ("agy [agy:#a1b2c3d4]", "a1b2c3d4"),
        ("agy \u{00b7} ~/repo [#a1b2c3d4]", "a1b2c3d4"),
        ("agy [#a1b2c3d4] \u{00b7} agent-voice-input \u{00b7} \u{4f1a}\u{8bdd}\u{6807}\u{9898}", "a1b2c3d4"),
        ("claude [#a1b2c3d4] \u{00b7} agent-voice-input \u{00b7} Fix audio gate [@devbox]", "a1b2c3d4"),
        ("[0:1] claude [#a1b2c3d4] [@devbox]", "a1b2c3d4"),
        ("[0:1.2*] PS C:\\Users\\me [#a1b2c3d4]", ""),
        ("claude [#a1b2c3d4]   [@box1]   [@box2]", "a1b2c3d4"),
        (String(repeating: "[@", count: 32_000), ""),
        ("claude [\u{00a7}AbCdEf] [@devbox]", "abcdef"),
        ("codex [#1a2b3c][@devbox]", "1a2b3c"),
        ("codex 12345678-1111-2222-3333-444444444444", "12345678-1111-2222-3333-444444444444"),
        ("old [#11112222] new [#33334444]", "33334444"),
        ("old [claude:#11112222] new [codex:#33334444]", "33334444"),
        ("11111111-1111-1111-1111-111111111111 22222222-2222-2222-2222-222222222222", "22222222-2222-2222-2222-222222222222"),
        ("12345678-1111-2222-3333-444444444444 [#aabbccdd] [claude:#DEADBEEF]", "deadbeef"),
        ("12345678-1111-2222-3333-444444444444 [#aabbccdd]", "aabbccdd"),
        // M1: Bare UUIDs adjacent to POSIX/Windows path separators are excluded; standalone/explicit tags preserved
        ("[1/2] dev@box:/mnt/12345678-1111-4222-8333-444444444444", ""),
        ("[2/2] root@box:/mnt/12345678-1111-4222-8333-444444444444", ""),
        ("C:\\mnt\\12345678-1111-4222-8333-444444444444", ""),
        ("dev@win:C:\\work\\12345678-1111-4222-8333-444444444444", ""),
        ("~/12345678-1111-4222-8333-444444444444/sub", ""),
        ("12345678-1111-4222-8333-444444444444/sub", ""),
        ("12345678-1111-4222-8333-444444444444\\sub", ""),
        ("codex 0196abcd-1111-4222-8333-444444444444", "0196abcd-1111-4222-8333-444444444444"),
        ("0196abcd-1111-4222-8333-444444444444 - codex", "0196abcd-1111-4222-8333-444444444444"),
        ("dev@box:/mnt/12345678-1111-4222-8333-444444444444 [codex:#a1b2c3d4]", "a1b2c3d4"),
        ("dev@box:/mnt/12345678-1111-4222-8333-444444444444 [#a1b2c3d4]", "a1b2c3d4"),
        // M2: Explicit Windows shell titles veto token extraction (parity with Python & PowerShell)
        ("pwsh | C:/work/[#12345678]", ""),
        ("pwsh \u{00b7} ~/work/[#12345678]", ""),
        ("[1/2] Administrator: pwsh | C:/work/[#12345678]", ""),
        ("\u{7ba1}\u{7406}\u{5458}: powershell | C:\\work\\[claude:#12345678]", ""),
        ("cmd | C:/work/12345678-1234-1234-1234-1234567890ab", ""),
        ("PS ~/work/12345678-1111-4222-8333-444444444444", ""),
        ("PS ~/work/[#12345678]", ""),
        ("PS C:\\work\\[#12345678]", ""),
        ("PS \\\\server\\share\\[#12345678]", ""),
        ("C:\\work\\[#12345678]", ""),
        ("C:/work/[#12345678]", ""),
        // Truncated UUID prefixes (arbitrary length 20..35, `...` / U+2026 / hard EOL, trailing dash strip, rightmost priority)
        ("proj | 0196abcd-1111-4222-8...", "0196abcd-1111-4222-8"),
        ("proj | 0196abcd-1111-4222-8333\u{2026}", "0196abcd-1111-4222-8333"),
        ("proj | 0196abcd-1111-4222-8333-...", "0196abcd-1111-4222-8333"),
        ("proj | 0196abcd-1111-4222-8333-4...", "0196abcd-1111-4222-8333-4"),
        ("proj | 0196abcd-1111-4222-8333-44444...", "0196abcd-1111-4222-8333-44444"),
        ("proj | 0196abcd-1111-4222-8333-444444\u{2026} [@devbox]", "0196abcd-1111-4222-8333-444444"),
        ("proj | 0196abcd-1111-4222-8333-4444444 [@devbox]", "0196abcd-1111-4222-8333-4444444"),
        ("proj | 0196abcd-1111-4222-8333-44444444444...", "0196abcd-1111-4222-8333-44444444444"),
        ("proj | 0196abcd-1111-4222-8333-444444444444", "0196abcd-1111-4222-8333-444444444444"),
        ("ref 11111111-1111-4111-8111-111111111111 | 22222222-2222-4222-8222-22222...", "22222222-2222-4222-8222-22222"),
        // Negative cases for truncated UUIDs
        ("proj | 0196abcd-1111-4222-...", ""),
        ("proj | 0196abcd-1111-4222-\u{2026}", ""),
        ("proj | 0196abcd-1111-4222-8333-4444....", ""),
        ("proj | 0196abcd-1111-4222-8333-4444...foo", ""),
        ("foo-0196abcd-1111-4222-8333-44444...", ""),
        ("id_0196abcd-1111-4222-8333-44444...", ""),
        ("/mnt/0196abcd-1111-4222-8333-44444...", ""),
        ("2026-12-25...", ""),
        ("deadbeef0123456789abcdef0123456789abcdef", ""),
    ]
    for (raw, want) in tokenCases {
        let got = extractTitleSessionToken(raw)
        try assertPG(got == want, "extractTitleSessionToken(\(raw.debugDescription)) got \(got.debugDescription) want \(want.debugDescription)")
    }

    // 2b. sessionTokensMatch mutual-prefix matrix
    try assertPG(sessionTokensMatch("0196abcd-1111-4222-8333-444444444444", "0196abcd-1111-4222-8333-44444"), "full vs 29-char trunc UUID")
    try assertPG(sessionTokensMatch("0196abcd-1111-4222-8333-44444", "0196abcd-1111-4222-8333-444444444444"), "29-char trunc vs full UUID")
    try assertPG(sessionTokensMatch("0196abcd-1111-4222-8", "0196abcd-1111-4222-8333-444444444444"), "20-char trunc vs full UUID")
    try assertPG(sessionTokensMatch("0196abcd-1111-4222-8333", "0196abcd-1111-4222-8333-444444"), "23-char vs 30-char trunc UUID")
    try assertPG(!sessionTokensMatch("0196abcd-1111-4222-8333-44444", "0196abcd-1111-4222-8333-55555"), "diverging trunc UUIDs rejected")
    try assertPG(!sessionTokensMatch("a1b2c3d4", "a1b2c3"), "plain 8-hex vs 6-hex rejected")
    try assertPG(!sessionTokensMatch("0196abcd", "0196abcd-1111-4222-8333-444444444444"), "plain 8-hex vs full UUID rejected")
    try assertPG(!sessionTokensMatch("", "0196abcd-1111-4222-8333-44444"), "empty token rejected")

    // 2c. sessionTokensEquivalentForGuard (guard-only 8-hex <-> RFC 4122 UUIDv4 short-alias equivalence)
    try assertPG(sessionTokensEquivalentForGuard("f1beb941", "f1beb941-1111-4222-8333-444444444444"), "guard allows 8-hex -> full UUIDv4")
    try assertPG(sessionTokensEquivalentForGuard("F1BEB941-1111-4222-9333-444444444444", "f1beb941"), "guard allows full UUIDv4 -> 8-hex mixed case")
    try assertPG(sessionTokensEquivalentForGuard("f1beb941", "f1beb941-1111-4222-a"), "guard allows 8-hex <-> 20-char trunc UUIDv4")
    try assertPG(sessionTokensEquivalentForGuard("f1beb941", "f1beb941-1111-4222-b333-444444444444"), "guard allows variant b UUIDv4")
    try assertPG(!sessionTokensEquivalentForGuard("f1beb941", "f1beb941-1111-4222-"), "guard rejects 19-char trunc UUIDv4")
    try assertPG(!sessionTokensEquivalentForGuard("f1beb941", "f1beb941-1111-4222-5333-444444444444"), "guard rejects non-RFC4122 variant 5")
    try assertPG(!sessionTokensEquivalentForGuard("0196abcd", "0196abcd-1111-7222-8333-444444444444"), "guard rejects 8-hex <-> UUIDv7")
    try assertPG(!sessionTokensEquivalentForGuard("f1beb9", "f1beb941-1111-4222-8333-444444444444"), "guard rejects 6-hex <-> UUIDv4")
    try assertPG(!sessionTokensEquivalentForGuard("deadbeef", "f1beb941-1111-4222-8333-444444444444"), "guard rejects mismatched prefix UUIDv4")

    // 3. matchesPasteTitleExpectation matrix
    try assertPG(matchesPasteTitleExpectation(currentTitle: "claude \u{00b7} repo [#A1B2C3D4] running", expectSessionToken: "a1b2c3d4", expectTitle: ""), "token match ignores dynamic suffix & case")
    try assertPG(!matchesPasteTitleExpectation(currentTitle: "claude \u{00b7} repo [#deadbeef]", expectSessionToken: "a1b2c3d4", expectTitle: ""), "token mismatch rejected")
    try assertPG(matchesPasteTitleExpectation(currentTitle: "[ ! ] Action Required | proj | chat | 0196abcd-1111-4222-8333-44444...", expectSessionToken: "0196abcd-1111-4222-8333-444444444444", expectTitle: ""), "Action Required full-to-truncated UUID allowed")
    try assertPG(matchesPasteTitleExpectation(currentTitle: "proj | chat | 0196abcd-1111-4222-8333-444444444444", expectSessionToken: "0196abcd-1111-4222-8333-44444", expectTitle: ""), "truncated-to-full UUID allowed")
    try assertPG(!matchesPasteTitleExpectation(currentTitle: "proj | chat | 0196abcd-1111-4222-8333-55555...", expectSessionToken: "0196abcd-1111-4222-8333-44444", expectTitle: ""), "diverging truncated UUID rejected")
    try assertPG(!matchesPasteTitleExpectation(currentTitle: "claude [#a1b2c3]", expectSessionToken: "a1b2c3d4", expectTitle: ""), "8-hex vs 6-hex rejected in paste expectation")
    try assertPG(matchesPasteTitleExpectation(currentTitle: "agy --conversation=f1beb941-1111-4222-8333-444444444444", expectSessionToken: "f1beb941", expectTitle: ""), "8-hex -> full UUIDv4 allowed in paste expectation")
    try assertPG(matchesPasteTitleExpectation(currentTitle: "agy [#f1beb941] \u{00b7} repo", expectSessionToken: "f1beb941-1111-4222-8333-444444444444", expectTitle: ""), "full UUIDv4 -> 8-hex allowed in paste expectation")
    try assertPG(!matchesPasteTitleExpectation(currentTitle: "codex 0196abcd-1111-7222-8333-444444444444", expectSessionToken: "0196abcd", expectTitle: ""), "8-hex -> UUIDv7 rejected in paste expectation")
    try assertPG(!matchesPasteTitleExpectation(currentTitle: "", expectSessionToken: "a1b2c3d4", expectTitle: ""), "empty title fails closed under token expectation")
    try assertPG(!matchesPasteTitleExpectation(currentTitle: "[1/2] zsh", expectSessionToken: "a1b2c3d4", expectTitle: ""), "missing token fails closed under token expectation")
    try assertPG(matchesPasteTitleExpectation(currentTitle: "[1/2] \u{2819} zsh", expectSessionToken: "", expectTitle: "[1/2] zsh"), "title match ignores spinner variation")
    // Verify expectTitle is NOT re-normalized (e.g. "[  !  ] prod" normalized once -> "[ ! ] prod" must still match "[  !  ] prod" and reject "prod")
    let doubleSpaceNorm = normalizeTerminalTitleForDrift("[  !  ] prod")
    try assertPG(doubleSpaceNorm == "[ ! ] prod", "normalizeTerminalTitleForDrift('[  !  ] prod') must collapse to '[ ! ] prod'")
    let doubleSpaceExp = PasteFocusExpectation(bundleId: "org.alacritty", process: "Alacritty", hwnd: 101, title: doubleSpaceNorm)
    try assertPG(doubleSpaceExp.title == "[ ! ] prod", "PasteFocusExpectation must NOT re-normalize expect_title into 'prod'")
    try assertPG(matchesPasteTitleExpectation(currentTitle: "[  !  ] prod", expectSessionToken: "", expectTitle: doubleSpaceExp.title), "PasteFocusExpectation '[ ! ] prod' must match original '[  !  ] prod'")
    try assertPG(!matchesPasteTitleExpectation(currentTitle: "prod", expectSessionToken: "", expectTitle: doubleSpaceExp.title), "PasteFocusExpectation '[ ! ] prod' must reject bare 'prod'")
    let nbspTailExp = PasteFocusExpectation(bundleId: "org.alacritty", process: "Alacritty", hwnd: 101, title: "proj\u{00a0}")
    try assertPG(nbspTailExp.title == "proj\u{00a0}", "PasteFocusExpectation must preserve trailing NBSP under 6-char ASCII trim")
    try assertPG(matchesPasteTitleExpectation(currentTitle: "proj\u{00a0}", expectSessionToken: "", expectTitle: nbspTailExp.title), "trailing NBSP title matches itself")
    try assertPG(!matchesPasteTitleExpectation(currentTitle: "[2/2] zsh", expectSessionToken: "", expectTitle: "[1/2] zsh"), "tab index change rejected")
    try assertPG(!matchesPasteTitleExpectation(currentTitle: "0:0.1 bash", expectSessionToken: "", expectTitle: "0:0.0 bash"), "tmux pane index change rejected")
    try assertPG(!matchesPasteTitleExpectation(currentTitle: "", expectSessionToken: "", expectTitle: "[1/2] zsh"), "empty title fails closed under title expectation")
    try assertPG(!matchesPasteTitleExpectation(currentTitle: "\u{280b} \u{25d0}", expectSessionToken: "", expectTitle: "[1/2] zsh"), "pure spinner fails closed under title expectation")
    try assertPG(!matchesPasteTitleExpectation(currentTitle: "[1/2] zsh [#a1b2c3d4]", expectSessionToken: "", expectTitle: "[1/2] zsh"), "newly appearing token fails closed under title-only expectation")
    try assertPG(!matchesPasteTitleExpectation(currentTitle: "[2/2] root@box:/mnt/12345678-1111-4222-8333-444444444444", expectSessionToken: "", expectTitle: "[1/2] dev@box:/mnt/12345678-1111-4222-8333-444444444444"), "path UUID does not bypass cross-tab title comparison")
    try assertPG(matchesPasteTitleExpectation(currentTitle: "pwsh | C:/work/[#12345678]", expectSessionToken: "", expectTitle: "pwsh | C:/work/[#12345678]"), "explicit pwsh shell title with [#token] in path matches same expect_title")
    try assertPG(matchesPasteTitleExpectation(currentTitle: "PS ~/work/12345678-1111-4222-8333-444444444444", expectSessionToken: "", expectTitle: "PS ~/work/12345678-1111-4222-8333-444444444444"), "explicit PS tilde shell title with UUID in path matches same expect_title")
    try assertPG(matchesPasteTitleExpectation(currentTitle: "", expectSessionToken: "", expectTitle: ""), "no expectation allows empty title")

    // 4. Isolated NSPasteboard + injected focus/AX/keystroke gate checks (zero real clipboard or CGEvent side effects)
    let pgPb = NSPasteboard(name: NSPasteboard.Name("avi.selfcheck.pasteguard.\(ProcessInfo.processInfo.processIdentifier).\(monotonicMs())"))
    let pgGuard = PasteboardGuard(pasteboard: pgPb, restoreDelayMs: 5000)
    defer {
        pgGuard.shutdown()
        pgPb.releaseGlobally()
    }

    func hasTransientMarkers(_ pb: NSPasteboard) -> Bool {
        guard let types = pb.types else { return false }
        return types.contains(PasteboardGuard.transientType) || types.contains(PasteboardGuard.ownTransientMarker)
    }

    func runManagedCase(
        label: String,
        pasteText: String,
        expectation: PasteFocusExpectation,
        focusProvider: @escaping () -> PasteFocusSnapshot,
        probedTitle: String,
        asyncProbe: Bool = true
    ) throws -> (outcome: ManagedPasteOutcome, postCount: Int) {
        pgGuard.cancelPendingRestore()
        pgPb.clearContents()
        try assertPG(pgPb.setString("prior_user_clip", forType: .string), "\(label): seed prior clip")
        var postCount = 0
        var capturedOutcome: ManagedPasteOutcome?
        runManagedPastePipeline(
            pasteText: pasteText,
            expectation: expectation,
            deadlineMonoMs: monotonicMs() &+ 2500,
            pasteboardGuard: pgGuard,
            checkFocus: focusProvider,
            isHotkeyOrModifierHeld: { false },
            probeAxTitleAsync: { _, _, done in
                if asyncProbe {
                    DispatchQueue.global(qos: .userInitiated).async {
                        DispatchQueue.main.async {
                            done(probedTitle)
                        }
                    }
                } else {
                    done(probedTitle)
                }
            },
            prepareCmdV: {
                return { postCount += 1 }
            },
            completion: { out in
                capturedOutcome = out
            }
        )
        let waitLimit = Date().addingTimeInterval(2.5)
        while capturedOutcome == nil && Date() < waitLimit {
            RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
        }
        guard let outcome = capturedOutcome else {
            throw NSError(domain: "SelfCheck", code: 31, userInfo: [NSLocalizedDescriptionKey: "\(label): managed paste timed out"])
        }
        return (outcome, postCount)
    }

    func verifyRefused(
        _ label: String,
        outcome: ManagedPasteOutcome,
        postCount: Int,
        expectedFallback: String
    ) throws {
        try assertPG(outcome.ok && !outcome.posted && outcome.clipboard, "\(label): expected ok=true posted=false clipboard=true")
        try assertPG(outcome.reason == "focus_changed", "\(label): expected reason=focus_changed got \(outcome.reason)")
        try assertPG(postCount == 0, "\(label): refused paste must NOT post keystroke (got \(postCount))")
        try assertPG(!hasTransientMarkers(pgPb), "\(label): refused paste must NOT write transient pasteboard markers")
        let stored = pgPb.string(forType: .string) ?? ""
        try assertPG(!stored.isEmpty && stored == expectedFallback, "\(label): refused paste must persist non-empty fallback text (got \(stored.debugDescription))")
        try assertPG(outcome.clipSeq != nil && outcome.clipSeq == pgPb.changeCount, "\(label): refused paste must report exact owned clipSeq")
        try assertPG(!pgGuard.restorePending, "\(label): refused paste must NOT arm restore timer")
    }

    // 4a) expect_hwnd mismatch
    let hwndExp = PasteFocusExpectation(bundleId: "com.mitchellh.ghostty", process: "Ghostty", hwnd: 101)
    let hwndRes = try runManagedCase(
        label: "refuse_hwnd_mismatch",
        pasteText: "voice_hwnd",
        expectation: hwndExp,
        focusProvider: {
            evaluatePasteFocusMatch(expectation: hwndExp, curName: "Ghostty", curBundleId: "com.mitchellh.ghostty", curPid: 500, curHwnd: 202)
        },
        probedTitle: "[1/2] zsh"
    )
    try verifyRefused("refuse_hwnd_mismatch", outcome: hwndRes.outcome, postCount: hwndRes.postCount, expectedFallback: "voice_hwnd")

    // 4b) expect_title mismatch ([1/2] zsh -> [2/2] zsh)
    let titleExp = PasteFocusExpectation(bundleId: "org.alacritty", process: "Alacritty", hwnd: 101, title: "[1/2] zsh")
    let titleMismatchRes = try runManagedCase(
        label: "refuse_title_mismatch",
        pasteText: "voice_title",
        expectation: titleExp,
        focusProvider: {
            evaluatePasteFocusMatch(expectation: titleExp, curName: "Alacritty", curBundleId: "org.alacritty", curPid: 501, curHwnd: 101)
        },
        probedTitle: "[2/2] zsh"
    )
    try verifyRefused("refuse_title_mismatch", outcome: titleMismatchRes.outcome, postCount: titleMismatchRes.postCount, expectedFallback: "voice_title")

    // 4c) expect_session_token mismatch
    let tokExp = PasteFocusExpectation(bundleId: "org.alacritty", process: "Alacritty", hwnd: 101, sessionToken: "a1b2c3d4")
    let tokMismatchRes = try runManagedCase(
        label: "refuse_token_mismatch",
        pasteText: "voice_tok",
        expectation: tokExp,
        focusProvider: {
            evaluatePasteFocusMatch(expectation: tokExp, curName: "Alacritty", curBundleId: "org.alacritty", curPid: 501, curHwnd: 101)
        },
        probedTitle: "claude \u{00b7} other [#deadbeef]"
    )
    try verifyRefused("refuse_token_mismatch", outcome: tokMismatchRes.outcome, postCount: tokMismatchRes.postCount, expectedFallback: "voice_tok")

    // 4d) Empty / timed-out AX title fail-closed (both title & token expectations)
    let emptyTitleRes = try runManagedCase(
        label: "refuse_empty_ax_title",
        pasteText: "voice_empty",
        expectation: titleExp,
        focusProvider: {
            evaluatePasteFocusMatch(expectation: titleExp, curName: "Alacritty", curBundleId: "org.alacritty", curPid: 501, curHwnd: 101)
        },
        probedTitle: ""
    )
    try verifyRefused("refuse_empty_ax_title", outcome: emptyTitleRes.outcome, postCount: emptyTitleRes.postCount, expectedFallback: "voice_empty")

    let emptyTokRes = try runManagedCase(
        label: "refuse_empty_ax_token",
        pasteText: "voice_empty_tok",
        expectation: tokExp,
        focusProvider: {
            evaluatePasteFocusMatch(expectation: tokExp, curName: "Alacritty", curBundleId: "org.alacritty", curPid: 501, curHwnd: 101)
        },
        probedTitle: ""
    )
    try verifyRefused("refuse_empty_ax_token", outcome: emptyTokRes.outcome, postCount: emptyTokRes.postCount, expectedFallback: "voice_empty_tok")

    // 4e) Focus hwnd shifted while AX probe was in flight
    var focusCallIdx = 0
    let midShiftRes = try runManagedCase(
        label: "refuse_mid_probe_hwnd_shift",
        pasteText: "voice_shift",
        expectation: titleExp,
        focusProvider: {
            focusCallIdx += 1
            let liveHwnd = (focusCallIdx == 1) ? 101 : 202
            return evaluatePasteFocusMatch(expectation: titleExp, curName: "Alacritty", curBundleId: "org.alacritty", curPid: 501, curHwnd: liveHwnd)
        },
        probedTitle: "[1/2] zsh"
    )
    try verifyRefused("refuse_mid_probe_hwnd_shift", outcome: midShiftRes.outcome, postCount: midShiftRes.postCount, expectedFallback: "voice_shift")

    // 4f) Matching path: same session token + dynamic suffix -> posts keystroke, writes transient, arms restore
    let tokMatchRes = try runManagedCase(
        label: "allow_token_dynamic_suffix",
        pasteText: "voice_tok_ok",
        expectation: tokExp,
        focusProvider: {
            evaluatePasteFocusMatch(expectation: tokExp, curName: "Alacritty", curBundleId: "org.alacritty", curPid: 501, curHwnd: 101)
        },
        probedTitle: "claude \u{00b7} repo [#A1B2C3D4] running tests"
    )
    try assertPG(tokMatchRes.outcome.ok && tokMatchRes.outcome.posted && tokMatchRes.outcome.clipboard && tokMatchRes.outcome.reason == "ok" && tokMatchRes.outcome.clipSeq == nil, "allow_token_dynamic_suffix: expected posted=true reason=ok")
    try assertPG(tokMatchRes.postCount == 1, "allow_token_dynamic_suffix: expected 1 posted keystroke")
    try assertPG(hasTransientMarkers(pgPb), "allow_token_dynamic_suffix: expected transient pasteboard markers")
    try assertPG(pgPb.string(forType: .string) == "voice_tok_ok", "allow_token_dynamic_suffix: expected transient paste text")
    try assertPG(pgGuard.restorePending, "allow_token_dynamic_suffix: expected pending restore armed")
    try assertPG(pgGuard.flushPendingRestore() && pgPb.string(forType: .string) == "prior_user_clip", "allow_token_dynamic_suffix: flush restores prior_user_clip")

    // 4g) Matching path: spinner-only variation on expect_title -> posts keystroke, writes transient, arms restore
    let spinMatchRes = try runManagedCase(
        label: "allow_spinner_variation",
        pasteText: "voice_spin_ok",
        expectation: titleExp,
        focusProvider: {
            evaluatePasteFocusMatch(expectation: titleExp, curName: "Alacritty", curBundleId: "org.alacritty", curPid: 501, curHwnd: 101)
        },
        probedTitle: "[1/2] \u{2819} zsh"
    )
    try assertPG(spinMatchRes.outcome.ok && spinMatchRes.outcome.posted && spinMatchRes.outcome.clipboard && spinMatchRes.outcome.reason == "ok" && spinMatchRes.outcome.clipSeq == nil, "allow_spinner_variation: expected posted=true reason=ok")
    try assertPG(spinMatchRes.postCount == 1, "allow_spinner_variation: expected 1 posted keystroke")
    try assertPG(hasTransientMarkers(pgPb), "allow_spinner_variation: expected transient pasteboard markers")
    try assertPG(pgPb.string(forType: .string) == "voice_spin_ok", "allow_spinner_variation: expected transient paste text")
    try assertPG(pgGuard.restorePending, "allow_spinner_variation: expected pending restore armed")
    try assertPG(pgGuard.flushPendingRestore() && pgPb.string(forType: .string) == "prior_user_clip", "allow_spinner_variation: flush restores prior_user_clip")

    // 4h) M1 & M2 managed pipeline checks: cross-tab path UUID rejected; explicit Windows shell same title allowed
    let pathUuidExp = PasteFocusExpectation(
        bundleId: "org.alacritty",
        process: "Alacritty",
        hwnd: 101,
        title: "[1/2] dev@box:/mnt/12345678-1111-4222-8333-444444444444"
    )
    let pathUuidDriftRes = try runManagedCase(
        label: "refuse_path_uuid_cross_tab",
        pasteText: "voice_path_uuid",
        expectation: pathUuidExp,
        focusProvider: {
            evaluatePasteFocusMatch(expectation: pathUuidExp, curName: "Alacritty", curBundleId: "org.alacritty", curPid: 501, curHwnd: 101)
        },
        probedTitle: "[2/2] root@box:/mnt/12345678-1111-4222-8333-444444444444"
    )
    try verifyRefused("refuse_path_uuid_cross_tab", outcome: pathUuidDriftRes.outcome, postCount: pathUuidDriftRes.postCount, expectedFallback: "voice_path_uuid")

    for (shellLbl, shellTitle) in [
        ("allow_explicit_pwsh_title", "pwsh | C:/work/[#12345678]"),
        ("allow_explicit_ps_tilde_uuid_title", "PS ~/work/12345678-1111-4222-8333-444444444444"),
    ] {
        let shellExp = PasteFocusExpectation(bundleId: "org.alacritty", process: "Alacritty", hwnd: 101, title: shellTitle)
        let shellRes = try runManagedCase(
            label: shellLbl,
            pasteText: "voice_shell_ok",
            expectation: shellExp,
            focusProvider: {
                evaluatePasteFocusMatch(expectation: shellExp, curName: "Alacritty", curBundleId: "org.alacritty", curPid: 501, curHwnd: 101)
            },
            probedTitle: shellTitle
        )
        try assertPG(shellRes.outcome.ok && shellRes.outcome.posted && shellRes.outcome.clipboard && shellRes.outcome.reason == "ok" && shellRes.outcome.clipSeq == nil, "\(shellLbl): expected posted=true reason=ok")
        try assertPG(shellRes.postCount == 1, "\(shellLbl): expected 1 posted keystroke")
        try assertPG(pgGuard.flushPendingRestore() && pgPb.string(forType: .string) == "prior_user_clip", "\(shellLbl): flush restores prior_user_clip")
    }

    // 4i) m1: Production runManagedPastePipeline auto-restore timer closure (short 30ms delay, NO manual flushPendingRestore)
    let autoPb = NSPasteboard(name: NSPasteboard.Name("avi.selfcheck.pasteguard.autorestore.\(ProcessInfo.processInfo.processIdentifier).\(monotonicMs())"))
    let autoGuard = PasteboardGuard(pasteboard: autoPb, restoreDelayMs: 30)
    defer {
        autoGuard.shutdown()
        autoPb.releaseGlobally()
    }
    autoPb.clearContents()
    try assertPG(autoPb.setString("auto_restore_prior_clip", forType: .string), "auto_restore_timer: seed prior clip")
    var autoPostCount = 0
    var autoOutcome: ManagedPasteOutcome?
    var sawTransientAtCompletion = false
    var sawRestorePendingAtCompletion = false
    var sawVoiceTextAtCompletion = false
    runManagedPastePipeline(
        pasteText: "voice_auto_restore_ok",
        expectation: titleExp,
        deadlineMonoMs: monotonicMs() &+ 2500,
        pasteboardGuard: autoGuard,
        checkFocus: {
            evaluatePasteFocusMatch(expectation: titleExp, curName: "Alacritty", curBundleId: "org.alacritty", curPid: 501, curHwnd: 101)
        },
        isHotkeyOrModifierHeld: { false },
        probeAxTitleAsync: { _, _, done in
            DispatchQueue.global(qos: .userInitiated).async {
                DispatchQueue.main.async {
                    done("[1/2] \u{2819} zsh")
                }
            }
        },
        prepareCmdV: {
            return { autoPostCount += 1 }
        },
        completion: { out in
            sawTransientAtCompletion = hasTransientMarkers(autoPb)
            sawRestorePendingAtCompletion = autoGuard.restorePending
            sawVoiceTextAtCompletion = (autoPb.string(forType: .string) == "voice_auto_restore_ok")
            autoOutcome = out
        }
    )
    let autoDoneLimit = Date().addingTimeInterval(2.5)
    while autoOutcome == nil && Date() < autoDoneLimit {
        RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(0.005))
    }
    guard let autoOut = autoOutcome else {
        throw NSError(domain: "SelfCheck", code: 32, userInfo: [NSLocalizedDescriptionKey: "auto_restore_timer: managed paste timed out"])
    }
    try assertPG(autoOut.ok && autoOut.posted && autoOut.clipboard && autoOut.reason == "ok" && autoOut.clipSeq == nil, "auto_restore_timer: expected posted=true reason=ok")
    try assertPG(autoPostCount == 1, "auto_restore_timer: expected 1 posted keystroke")
    try assertPG(sawTransientAtCompletion && sawVoiceTextAtCompletion && sawRestorePendingAtCompletion, "auto_restore_timer: expected transient text & armed restore at completion")
    let autoRestoreLimit = Date().addingTimeInterval(1.5)
    while (autoGuard.restorePending || autoPb.string(forType: .string) != "auto_restore_prior_clip") && Date() < autoRestoreLimit {
        RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(0.01))
    }
    try assertPG(!autoGuard.restorePending, "auto_restore_timer: restorePending must clear automatically without flushPendingRestore")
    try assertPG(autoPb.string(forType: .string) == "auto_restore_prior_clip", "auto_restore_timer: original clipboard must be restored automatically by timer")

    // 5) Protocol v6: kPbReqFlagStrict + kPbStatusSensitiveClearOnly + writeTransientDetailed + deferred noFallbackWrite matrix
    let reqNonStrict = encodePasteboardRequestWord(maxSnapshotBytes: 4096, strict: false)
    let decNonStrict = decodePasteboardRequestWord(reqNonStrict)
    try assertPG(decNonStrict.maxSnapshotBytes == 4096 && !decNonStrict.strict && (reqNonStrict & kPbReqFlagStrict) == 0, "v6 req word non-strict roundtrip")
    let reqStrict = encodePasteboardRequestWord(maxSnapshotBytes: 4096, strict: true)
    let decStrict = decodePasteboardRequestWord(reqStrict)
    try assertPG(decStrict.maxSnapshotBytes == 4096 && decStrict.strict && (reqStrict & kPbReqFlagStrict) != 0, "v6 req word strict roundtrip")

    let (sensHdr, sensPayload) = encodePasteboardResponse(outcome: .sensitiveClearOnly)
    try assertPG(sensHdr.count == 5 && sensPayload.isEmpty && sensHdr[0] == kPbStatusSensitiveClearOnly, "v6 wire encode .sensitiveClearOnly")
    if case .some(.some(.sensitiveClearOnly)) = decodePasteboardResponse(statusByte: sensHdr[0], payload: sensPayload) {
        // expected
    } else {
        try assertPG(false, "v6 wire decode .sensitiveClearOnly")
    }
    try assertPG(PasteboardGuard.isSnapRestorableForDeferredPaste(.clearOnly), "v6 .clearOnly restorable")
    try assertPG(PasteboardGuard.isSnapRestorableForDeferredPaste(.plainFallback(text: "x", fallbackId: 1)), "v6 .plainFallback restorable")
    try assertPG(PasteboardGuard.isSnapRestorableForDeferredPaste(.items([[(.string, Data("x".utf8))]])), "v6 .items restorable")
    try assertPG(!PasteboardGuard.isSnapRestorableForDeferredPaste(nil), "v6 nil unrestorable")
    try assertPG(!PasteboardGuard.isSnapRestorableForDeferredPaste(.sensitiveClearOnly), "v6 .sensitiveClearOnly unrestorable")

    // Classify concealed / external transient vs ownRestored vs empty
    let concealedItem = NSPasteboardItem()
    _ = concealedItem.setString("s3cr3t", forType: .string)
    _ = concealedItem.setData(Data(), forType: PasteboardGuard.concealedType)
    if case .sensitiveClearOnly = PasteboardGuard.classifyRawPasteboardItems([concealedItem]) {
        // expected
    } else {
        try assertPG(false, "v6 concealedType must map to .sensitiveClearOnly")
    }
    let extTransientItem = NSPasteboardItem()
    _ = extTransientItem.setString("ephemeral", forType: .string)
    _ = extTransientItem.setData(Data(), forType: PasteboardGuard.transientType)
    if case .sensitiveClearOnly = PasteboardGuard.classifyRawPasteboardItems([extTransientItem]) {
        // expected
    } else {
        try assertPG(false, "v6 external transientType must map to .sensitiveClearOnly")
    }
    let ownRestoredItem = NSPasteboardItem()
    _ = ownRestoredItem.setString("restored_user", forType: .string)
    _ = ownRestoredItem.setData(Data(), forType: PasteboardGuard.transientType)
    _ = ownRestoredItem.setData(Data(), forType: PasteboardGuard.ownRestoredMarker)
    try assertPG(PasteboardGuard.classifyRawPasteboardItems([ownRestoredItem]) == nil, "v6 ownRestoredMarker stays capturable")

    // Strict capture: proprietary-only rejected; missing promised whitelist data rejected; multi-UTI rich text allowed
    let strictPb = NSPasteboard(name: NSPasteboard.Name("avi.selfcheck.v6strict.\(ProcessInfo.processInfo.processIdentifier).\(monotonicMs())"))
    defer { strictPb.releaseGlobally() }
    strictPb.clearContents()
    let propItem = NSPasteboardItem()
    _ = propItem.setData(Data([1, 2, 3]), forType: NSPasteboard.PasteboardType("com.example.proprietary.blob"))
    try assertPG(strictPb.writeObjects([propItem]), "v6 seed proprietary-only item")
    if case .unpreserved = PasteboardGuard.captureCurrentReadOnly(pasteboardName: strictPb.name, maxSnapshotBytes: 4096, strict: true) {
        // expected
    } else {
        try assertPG(false, "v6 strict capture must reject proprietary-only item")
    }
    strictPb.clearContents()
    let richMultiItem = NSPasteboardItem()
    _ = richMultiItem.setString("web_clip", forType: .string)
    _ = richMultiItem.setData(Data("<i>web</i>".utf8), forType: .html)
    _ = richMultiItem.setData(Data([9, 8, 7]), forType: NSPasteboard.PasteboardType("org.chromium.source-custom-data"))
    try assertPG(strictPb.writeObjects([richMultiItem]), "v6 seed multi-UTI rich text")
    if case .items(let capItems) = PasteboardGuard.captureCurrentReadOnly(pasteboardName: strictPb.name, maxSnapshotBytes: 4096, strict: true),
       capItems.count == 1, !capItems[0].isEmpty {
        // expected
    } else {
        try assertPG(false, "v6 strict capture must allow rich text carrying extra proprietary UTI")
    }
    final class NilPngDataProvider: NSObject, NSPasteboardItemDataProvider {
        func pasteboard(_ pasteboard: NSPasteboard?, item: NSPasteboardItem, provideDataForType type: NSPasteboard.PasteboardType) {
            if type == .string {
                _ = item.setString("partial_ok", forType: .string)
            }
            // Deliberately provide no data for .png so item.data returns nil.
        }
    }
    strictPb.clearContents()
    let nilPngProvider = NilPngDataProvider()
    let nilPngItem = NSPasteboardItem()
    _ = nilPngItem.setDataProvider(nilPngProvider, forTypes: [.string, .png])
    try assertPG(strictPb.writeObjects([nilPngItem]), "v6 seed partial nil-data promised item")
    if case .unpreserved = PasteboardGuard.captureCurrentReadOnly(pasteboardName: strictPb.name, maxSnapshotBytes: 4096, strict: true) {
        // expected
    } else {
        try assertPG(false, "v6 strict capture must reject declared whitelist type returning nil data")
    }
    if case .items(_) = PasteboardGuard.captureCurrentReadOnly(pasteboardName: strictPb.name, maxSnapshotBytes: 4096, strict: false) {
        // expected: direct non-strict mode still preserves available string data
    } else {
        try assertPG(false, "v6 non-strict capture still preserves available whitelist entries")
    }

    // writeTransientDetailed: .clipboardChanged on concurrent write + best-effort snap restore on writeObjects failure
    let wtPb = NSPasteboard(name: NSPasteboard.Name("avi.selfcheck.v6wt.\(ProcessInfo.processInfo.processIdentifier).\(monotonicMs())"))
    let wtGuard = PasteboardGuard(pasteboard: wtPb, restoreDelayMs: 500)
    defer {
        wtGuard.shutdown()
        wtPb.releaseGlobally()
    }
    wtPb.clearContents()
    _ = wtPb.setString("orig_items_val", forType: .string)
    let itemsSnap: PasteboardGuard.ClipSnap = .items([[(.string, Data("orig_items_val".utf8))]])
    let chgRes = wtGuard.writeTransientDetailed("voice_race", snap: itemsSnap, afterWriteHook: {
        wtPb.clearContents()
        _ = wtPb.setString("user_new_copy", forType: .string)
    })
    try assertPG(chgRes == .clipboardChanged && !wtGuard.restorePending && wtPb.string(forType: .string) == "user_new_copy", "v6 writeTransientDetailed concurrent external write returns .clipboardChanged")

    let failItemsRes = wtGuard.writeTransientDetailed("voice_fail", snap: itemsSnap, writeObjectsOverride: { _ in false })
    try assertPG(failItemsRes == .failed && !wtGuard.restorePending && wtPb.string(forType: .string) == "orig_items_val", "v6 writeTransientDetailed writeObjects failure best-effort restores .items snap")

    let (_, fbOrigId) = wtGuard.writePersistentFallback("orig_fb_val")
    try assertPG(fbOrigId != nil && wtGuard.activeFallbackId == fbOrigId!, "v6 seed fallback for writeObjects failure restore")
    let failFbRes = wtGuard.writeTransientDetailed("voice_fail_fb", snap: .plainFallback(text: "orig_fb_val", fallbackId: fbOrigId!), writeObjectsOverride: { _ in false })
    try assertPG(failFbRes == .failed && !wtGuard.restorePending && wtPb.string(forType: .string) == "orig_fb_val" && wtGuard.activeFallbackId == fbOrigId!, "v6 writeTransientDetailed writeObjects failure best-effort restores .plainFallback and rebinds activeFallbackId")

    // Direct-paste flushPendingRestore still clears .sensitiveClearOnly via .currentHostOnly
    try assertPG(wtGuard.writeTransientDetailed("voice_sens", snap: .sensitiveClearOnly) == .ok && wtGuard.restorePending, "v6 direct writeTransientDetailed accepts .sensitiveClearOnly")
    try assertPG(wtGuard.flushPendingRestore() && (wtPb.pasteboardItems ?? []).isEmpty, "v6 flushPendingRestore clears .sensitiveClearOnly")

    // Deferred paste noFallbackWrite=true full failure matrix + post-Cmd+V promotePendingRestoreToClearOnly
    let dpPb = NSPasteboard(name: NSPasteboard.Name("avi.selfcheck.v6dp.\(ProcessInfo.processInfo.processIdentifier).\(monotonicMs())"))
    let dpGuard = PasteboardGuard(pasteboard: dpPb, restoreDelayMs: 500)
    defer {
        dpGuard.shutdown()
        dpPb.releaseGlobally()
    }
    let grokExp = PasteFocusExpectation(bundleId: "com.anysphere.sand", process: "Grok Bot", pid: 47344, hwnd: 200874)
    let matchedGrokFocus: () -> PasteFocusSnapshot = {
        evaluatePasteFocusMatch(
            expectation: grokExp,
            curName: "Grok Bot",
            curBundleId: "com.anysphere.sand",
            curPid: 47344,
            curHwnd: 200874,
            appInstances: 1,
            requireSingleInstance: true
        )
    }

    func runDeferredCase(
        label: String,
        options: ManagedPasteOptions,
        deadlineMonoMs: UInt64? = nil,
        focusProvider: @escaping () -> PasteFocusSnapshot = matchedGrokFocus,
        hotkeyHeld: Bool = false,
        mousePressed: Bool = false,
        keyCountAvail: Bool = true,
        curPasteSeq: Int = 0,
        curKeyDown: Int = 100,
        curMouseDown: Int = 42,
        prepareFail: Bool = false
    ) throws -> (outcome: ManagedPasteOutcome, postCount: Int) {
        var postCount = 0
        var captured: ManagedPasteOutcome?
        runManagedPastePipeline(
            pasteText: "deferred_voice_text",
            expectation: grokExp,
            deadlineMonoMs: deadlineMonoMs ?? (monotonicMs() &+ 2500),
            pasteboardGuard: dpGuard,
            options: options,
            checkFocus: focusProvider,
            isHotkeyOrModifierHeld: { hotkeyHeld },
            isMouseButtonPressed: { mousePressed },
            isKeyCountAvailable: { keyCountAvail },
            currentPasteShortcutSeq: { curPasteSeq },
            currentKeyDownCount: { curKeyDown },
            currentMouseDownCount: { curMouseDown },
            probeAxTitleAsync: { _, _, done in done("") },
            prepareCmdV: {
                if prepareFail { return nil }
                return { postCount += 1 }
            },
            completion: { out in captured = out }
        )
        let lim = Date().addingTimeInterval(2.5)
        while captured == nil && Date() < lim {
            RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
        }
        guard let out = captured else {
            throw NSError(domain: "SelfCheck", code: 33, userInfo: [NSLocalizedDescriptionKey: "\(label): deferred pipeline timed out"])
        }
        return (out, postCount)
    }

    let baseOpts = ManagedPasteOptions(
        noFallbackWrite: true,
        requireRestorableSnapshot: true,
        clearAfterPasteIfFallbackId: 0,
        expectedKeyDownCount: 100,
        expectedPasteShortcutSeq: 0,
        expectedMouseDownCount: 42
    )

    // Seed an active fallback so we verify zero-write preservation across every failure path
    let (_, seedFbId) = dpGuard.writePersistentFallback("keep_prior_fb_untouched")
    try assertPG(seedFbId != nil, "v6 seed prior fallback")
    let seedCc = dpPb.changeCount

    func assertZeroWriteFailure(_ label: String, _ res: (outcome: ManagedPasteOutcome, postCount: Int), expectedReason: String) throws {
        try assertPG(res.outcome.ok && !res.outcome.posted && !res.outcome.clipboard && res.outcome.clipSeq == nil, "\(label): expected ok=true posted=false clipboard=false clipSeq=nil")
        try assertPG(res.outcome.reason == expectedReason, "\(label): expected reason=\(expectedReason) got \(res.outcome.reason)")
        try assertPG(res.postCount == 0, "\(label): must NOT post Cmd+V")
        try assertPG(dpPb.changeCount == seedCc && dpPb.string(forType: .string) == "keep_prior_fb_untouched" && dpGuard.activeFallbackId == seedFbId!, "\(label): must NOT mutate clipboard or fallback tracking")
    }

    try assertZeroWriteFailure("v6_focus_changed_pid", try runDeferredCase(
        label: "v6_focus_changed_pid",
        options: baseOpts,
        focusProvider: {
            evaluatePasteFocusMatch(expectation: grokExp, curName: "Grok Bot", curBundleId: "com.anysphere.sand", curPid: 99999, curHwnd: 200874, appInstances: 1, requireSingleInstance: true)
        }
    ), expectedReason: "focus_changed")

    try assertZeroWriteFailure("v6_focus_changed_empty_bundle", try runDeferredCase(
        label: "v6_focus_changed_empty_bundle",
        options: baseOpts,
        focusProvider: {
            evaluatePasteFocusMatch(expectation: grokExp, curName: "Grok Bot", curBundleId: "", curPid: 47344, curHwnd: 200874, appInstances: 1, requireSingleInstance: true)
        }
    ), expectedReason: "focus_changed")

    try assertZeroWriteFailure("v6_multi_instance", try runDeferredCase(
        label: "v6_multi_instance",
        options: baseOpts,
        focusProvider: {
            evaluatePasteFocusMatch(expectation: grokExp, curName: "Grok Bot", curBundleId: "com.anysphere.sand", curPid: 47344, curHwnd: 200874, appInstances: 2, requireSingleInstance: true)
        }
    ), expectedReason: "multi_instance")

    try assertZeroWriteFailure("v6_input_held_mod", try runDeferredCase(label: "v6_input_held_mod", options: baseOpts, hotkeyHeld: true), expectedReason: "input_held")
    try assertZeroWriteFailure("v6_input_held_mouse", try runDeferredCase(label: "v6_input_held_mouse", options: baseOpts, mousePressed: true), expectedReason: "input_held")
    try assertZeroWriteFailure("v6_key_count_unavail", try runDeferredCase(label: "v6_key_count_unavail", options: baseOpts, keyCountAvail: false), expectedReason: "key_count_unavailable")
    // paste_shortcut_activity MUST precede key_activity when both counters advanced!
    try assertZeroWriteFailure("v6_paste_shortcut_precedence", try runDeferredCase(label: "v6_paste_shortcut_precedence", options: baseOpts, curPasteSeq: 1, curKeyDown: 101), expectedReason: "paste_shortcut_activity")
    try assertZeroWriteFailure("v6_key_activity", try runDeferredCase(label: "v6_key_activity", options: baseOpts, curKeyDown: 101), expectedReason: "key_activity")
    try assertZeroWriteFailure("v6_mouse_activity", try runDeferredCase(label: "v6_mouse_activity", options: baseOpts, curMouseDown: 43), expectedReason: "mouse_activity")
    try assertZeroWriteFailure("v6_cgevent_failed", try runDeferredCase(label: "v6_cgevent_failed", options: baseOpts, prepareFail: true), expectedReason: "cgevent_failed")
    try assertZeroWriteFailure("v6_deadline_exceeded", try runDeferredCase(label: "v6_deadline_exceeded", options: baseOpts, deadlineMonoMs: 1), expectedReason: "paste_deadline_exceeded")

    // Mid-read clipboard change under noFallbackWrite=true returns clipboard_changed without touching clipboard
    let gateClipChg = executeManagedPasteGate(
        pasteText: "deferred_voice_text",
        expectation: grokExp,
        deadlineMonoMs: monotonicMs() &+ 2500,
        preChangeCount: seedCc - 1,
        snap: .plainFallback(text: "keep_prior_fb_untouched", fallbackId: seedFbId!),
        probedTitle: nil,
        probedPid: 0,
        probedHwnd: 0,
        pasteboardGuard: dpGuard,
        options: baseOpts,
        checkFocus: matchedGrokFocus,
        isHotkeyOrModifierHeld: { false },
        isMouseButtonPressed: { false },
        isKeyCountAvailable: { true },
        currentPasteShortcutSeq: { 0 },
        currentKeyDownCount: { 100 },
        currentMouseDownCount: { 42 },
        prepareCmdV: { { } }
    )
    try assertZeroWriteFailure("v6_clipboard_changed_mid_read", (gateClipChg, 0), expectedReason: "clipboard_changed")

    // Password-manager concealed clipboard -> unrestorable_snapshot (zero write!)
    dpGuard.cancelPendingRestore()
    dpPb.clearContents()
    let pmItem = NSPasteboardItem()
    _ = pmItem.setString("1password_secret", forType: .string)
    _ = pmItem.setData(Data(), forType: PasteboardGuard.concealedType)
    try assertPG(dpPb.writeObjects([pmItem]), "v6 seed concealed clipboard")
    let pmCc = dpPb.changeCount
    let pmRes = try runDeferredCase(label: "v6_unrestorable_concealed", options: baseOpts)
    try assertPG(pmRes.outcome.ok && !pmRes.outcome.posted && !pmRes.outcome.clipboard && pmRes.outcome.reason == "unrestorable_snapshot" && pmRes.postCount == 0 && dpPb.changeCount == pmCc && dpPb.string(forType: .string) == "1password_secret", "v6 concealed clipboard yields unrestorable_snapshot with zero write")

    // End-to-end --pasteboard-worker kPbReqFlagStrict roundtrip on isolated named pasteboard (NEVER general):
    // Same partially-restorable multi-item clipboard ([.string, proprietary-only UTI]):
    //   1) strict: true (requireRestorableSnapshot=true) -> worker rejects -> unrestorable_snapshot, zero write
    //   2) strict: false (requireRestorableSnapshot=false) -> worker preserves .string item -> posted=true & restores .string
    dpGuard.cancelPendingRestore()
    dpPb.clearContents()
    let partialTextItem = NSPasteboardItem()
    _ = partialTextItem.setString("partial_keep_worker", forType: .string)
    let partialPropItem = NSPasteboardItem()
    _ = partialPropItem.setData(Data([4, 5, 6]), forType: NSPasteboard.PasteboardType("com.example.proprietary.worker.blob"))
    try assertPG(dpPb.writeObjects([partialTextItem, partialPropItem]), "v6 seed partially-restorable multi-item clipboard for worker")
    let partialCc = dpPb.changeCount
    let reqCountBeforeStrict = dpGuard.workerRequestCount
    let strictWorkerRes = try runDeferredCase(label: "v6_worker_strict_reject_partial", options: baseOpts)
    try assertPG(dpGuard.workerRequestCount == reqCountBeforeStrict + 1, "v6 strict partial check must go through --pasteboard-worker")
    try assertPG(strictWorkerRes.outcome.ok && !strictWorkerRes.outcome.posted && !strictWorkerRes.outcome.clipboard && strictWorkerRes.outcome.reason == "unrestorable_snapshot" && strictWorkerRes.postCount == 0 && dpPb.changeCount == partialCc && dpPb.string(forType: .string) == "partial_keep_worker", "v6 worker strict=true rejects partially-restorable clipboard with zero write")

    let nonStrictOpts = ManagedPasteOptions(
        noFallbackWrite: true,
        requireRestorableSnapshot: false,
        clearAfterPasteIfFallbackId: 0,
        expectedKeyDownCount: 100,
        expectedPasteShortcutSeq: 0,
        expectedMouseDownCount: 42
    )
    let nonStrictWorkerRes = try runDeferredCase(label: "v6_worker_nonstrict_allow_partial", options: nonStrictOpts)
    try assertPG(dpGuard.workerRequestCount == reqCountBeforeStrict + 2, "v6 non-strict partial check must also go through --pasteboard-worker")
    try assertPG(nonStrictWorkerRes.outcome.ok && nonStrictWorkerRes.outcome.posted && nonStrictWorkerRes.outcome.clipboard && nonStrictWorkerRes.outcome.reason == "ok" && nonStrictWorkerRes.postCount == 1 && dpGuard.restorePending, "v6 worker strict=false allows same partially-restorable clipboard")
    try assertPG(dpGuard.flushPendingRestore() && dpPb.string(forType: .string) == "partial_keep_worker", "v6 worker strict=false restores preserved text item from same clipboard")

    // Single proprietary-only item via real --pasteboard-worker under strict=true -> unrestorable_snapshot, zero write
    dpGuard.cancelPendingRestore()
    dpPb.clearContents()
    let propOnlyWorkerItem = NSPasteboardItem()
    _ = propOnlyWorkerItem.setData(Data([7, 8, 9]), forType: NSPasteboard.PasteboardType("com.example.proprietary.only.worker"))
    try assertPG(dpPb.writeObjects([propOnlyWorkerItem]), "v6 seed proprietary-only item for worker")
    let propOnlyCc = dpPb.changeCount
    let reqCountBeforePropOnly = dpGuard.workerRequestCount
    let propOnlyWorkerRes = try runDeferredCase(label: "v6_worker_strict_reject_prop_only", options: baseOpts)
    try assertPG(dpGuard.workerRequestCount == reqCountBeforePropOnly + 1, "v6 proprietary-only check must go through --pasteboard-worker")
    try assertPG(propOnlyWorkerRes.outcome.ok && !propOnlyWorkerRes.outcome.posted && !propOnlyWorkerRes.outcome.clipboard && propOnlyWorkerRes.outcome.reason == "unrestorable_snapshot" && propOnlyWorkerRes.postCount == 0 && dpPb.changeCount == propOnlyCc, "v6 worker strict=true rejects proprietary-only item with zero write")

    // Pre-injection abort preserves fallback; successful paste promotes ONLY matching fallback_id AFTER postCmdV()
    let (_, slotAFbId) = dpGuard.writePersistentFallback("slot_a_text")
    try assertPG(slotAFbId != nil, "v6 seed slot A fallback")
    let optsClearA = ManagedPasteOptions(
        noFallbackWrite: true,
        requireRestorableSnapshot: true,
        clearAfterPasteIfFallbackId: slotAFbId!,
        expectedKeyDownCount: 100,
        expectedPasteShortcutSeq: 0,
        expectedMouseDownCount: 42
    )
    let abortBeforePost = try runDeferredCase(label: "v6_abort_preserves_fb", options: optsClearA, prepareFail: true)
    try assertPG(!abortBeforePost.outcome.posted && abortBeforePost.outcome.reason == "cgevent_failed" && dpGuard.activeFallbackId == slotAFbId! && dpPb.string(forType: .string) == "slot_a_text", "v6 pre-injection abort must NOT promote or clear fallback A")

    // Success: clearAfterPasteIfFallbackId matches -> promotes AFTER postCmdV() -> flush clears clipboard
    let okClearA = try runDeferredCase(label: "v6_success_promotes_matching_fb", options: optsClearA)
    try assertPG(okClearA.outcome.ok && okClearA.outcome.posted && okClearA.outcome.clipboard && okClearA.outcome.reason == "ok" && okClearA.postCount == 1, "v6 deferred paste succeeded")
    try assertPG(dpGuard.restorePending, "v6 deferred paste armed restore timer")
    // While restorePending is true, a second deferred paste MUST return restore_pending without interrupting timer
    let busyRes = try runDeferredCase(label: "v6_restore_pending_reject", options: baseOpts)
    try assertPG(!busyRes.outcome.posted && !busyRes.outcome.clipboard && busyRes.outcome.reason == "restore_pending" && busyRes.postCount == 0 && dpGuard.restorePending, "v6 restore_pending refuses without interrupting active restore")
    try assertPG(dpGuard.flushPendingRestore() && (dpPb.pasteboardItems ?? []).isEmpty && dpGuard.activeFallbackId == 0, "v6 promoted fallback A flushed to empty clipboard")

    // Success when clipboard holds ANOTHER slot's fallback B -> must NOT promote B; flush preserves B's fallbackId!
    let (_, slotBFbId) = dpGuard.writePersistentFallback("slot_b_other_text")
    try assertPG(slotBFbId != nil && slotBFbId! != slotAFbId!, "v6 seed slot B fallback")
    let okKeepB = try runDeferredCase(label: "v6_success_keeps_other_fb", options: optsClearA)
    try assertPG(okKeepB.outcome.posted && okKeepB.postCount == 1 && dpGuard.restorePending, "v6 deferred paste over slot B succeeded")
    try assertPG(dpGuard.flushPendingRestore() && dpPb.string(forType: .string) == "slot_b_other_text" && dpGuard.activeFallbackId == slotBFbId!, "v6 non-matching slot B fallback preserved with original fallbackId")

    // Real accessibility_denied preflight path (shared production checkPastePostEventAccessPreflight):
    // 1) Record a genuine consumed fallback ID via recordPhysicalPasteShortcut(), keep another text on clipboard
    dpGuard.recordPhysicalPasteShortcut()
    try assertPG(dpGuard.consumedFallbackIdsSnapshot().contains(slotBFbId!), "v6 recordPhysicalPasteShortcut captures genuine consumed fallback id")
    dpPb.clearContents()
    _ = dpPb.setString("untouched_before_denied", forType: .string)
    let deniedCc = dpPb.changeCount
    var promptedNoFb = false
    var promptCallsNoFb = 0
    let grantedRes = checkPastePostEventAccessPreflight(
        seqId: 76,
        pasteText: "should_proceed",
        noFallbackWrite: true,
        pasteboardGuard: dpGuard,
        canMonitorPasteShortcut: true,
        pasteShortcutSeq: 9,
        preflightPostEventAccess: { true },
        hasListenEventAccess: { true },
        postAccessPrompted: &promptedNoFb,
        requestPostEventAccess: { promptCallsNoFb += 1 }
    )
    try assertPG(grantedRes == nil && !promptedNoFb && promptCallsNoFb == 0 && dpPb.changeCount == deniedCc, "v6 preflight granted returns nil without writing or prompting")

    let deniedNoFbPayload = checkPastePostEventAccessPreflight(
        seqId: 77,
        pasteText: "must_not_clobber_clip",
        noFallbackWrite: true,
        pasteboardGuard: dpGuard,
        canMonitorPasteShortcut: true,
        pasteShortcutSeq: 9,
        preflightPostEventAccess: { false },
        hasListenEventAccess: { true },
        postAccessPrompted: &promptedNoFb,
        requestPostEventAccess: { promptCallsNoFb += 1 }
    )
    try assertPG(deniedNoFbPayload != nil, "v6 real accessibility_denied preflight returns early failure payload")
    if let p = deniedNoFbPayload {
        try assertPG((p["ok"] as? Bool) == true && (p["posted"] as? Bool) == false && (p["clipboard"] as? Bool) == false && (p["reason"] as? String) == "accessibility_denied" && p["clipboard_seq"] == nil && (p["consumed_fallback_ids"] as? [Int]) == dpGuard.consumedFallbackIdsSnapshot(), "v6 noFallbackWrite accessibility_denied returns clipboard=false and real consumed_fallback_ids")
    }
    try assertPG(promptCallsNoFb == 0 && !promptedNoFb && dpPb.changeCount == deniedCc && dpPb.string(forType: .string) == "untouched_before_denied", "v6 noFallbackWrite accessibility_denied performs zero clipboard writes and zero authorization prompts")

    // 2) Contrast: direct paste (noFallbackWrite=false) under accessibility_denied writes persistent fallback & prompts once
    var promptedDirect = false
    var promptCallsDirect = 0
    let deniedDirectPayload = checkPastePostEventAccessPreflight(
        seqId: 78,
        pasteText: "direct_fallback_text",
        noFallbackWrite: false,
        pasteboardGuard: dpGuard,
        canMonitorPasteShortcut: true,
        pasteShortcutSeq: 12,
        preflightPostEventAccess: { false },
        hasListenEventAccess: { true },
        postAccessPrompted: &promptedDirect,
        requestPostEventAccess: { promptCallsDirect += 1 }
    )
    try assertPG(deniedDirectPayload != nil, "v6 direct accessibility_denied preflight returns fallback payload")
    if let p = deniedDirectPayload {
        try assertPG((p["ok"] as? Bool) == true && (p["posted"] as? Bool) == false && (p["clipboard"] as? Bool) == true && (p["reason"] as? String) == "accessibility_denied" && (p["clipboard_seq"] as? Int) != nil && (p["paste_shortcut_seq"] as? Int) == 12 && (p["consumed_fallback_ids"] as? [Int]) == dpGuard.consumedFallbackIdsSnapshot(), "v6 direct accessibility_denied writes fallback with clipboard_seq, paste_shortcut_seq, and consumed_fallback_ids")
    }
    try assertPG(promptCallsDirect == 1 && promptedDirect && dpPb.string(forType: .string) == "direct_fallback_text", "v6 direct accessibility_denied prompts once and writes persistent fallback")

    return checks
}

private func runAudioMonitorSelfCheck() throws -> Int {
    var checks = 0
    func assertAM(_ cond: Bool, _ msg: String) throws {
        if !cond {
            throw NSError(domain: "SelfCheck", code: 35, userInfo: [NSLocalizedDescriptionKey: "audio monitor self-check failed: \(msg)"])
        }
        checks += 1
    }

    let builtIn: AudioDeviceID = 10
    let secondary: AudioDeviceID = 20
    let outputOnly: AudioDeviceID = 30
    let halErr = OSStatus(kAudioHardwareUnspecifiedError)

    // 1) Dual input devices where secondary peripheral fails at channels / alive / uid (or unknownProperty / empty uid):
    //    MUST return hal_ok=true, has_input=true (recording never blocked), list_complete=false, default_name_unique=false.
    for failStage in ["channels", "alive", "alive_unknown", "uid", "uid_unknown", "uid_empty"] {
        let st = evaluateAudioInputSnapshot(
            deviceIds: [builtIn, secondary],
            readInputChannels: { id in
                if id == builtIn { return .value(1) }
                return (failStage == "channels") ? .failed(halErr) : .value(1)
            },
            readIsAlive: { id in
                if id == builtIn { return .value(true) }
                if failStage == "alive" { return .failed(halErr) }
                if failStage == "alive_unknown" { return .unknownProperty }
                return .value(true)
            },
            readUid: { id in
                if id == builtIn { return .value("builtin-uid") }
                if failStage == "uid" { return .failed(halErr) }
                if failStage == "uid_unknown" { return .unknownProperty }
                if failStage == "uid_empty" { return .value("") }
                return .value("usb-uid")
            },
            readName: { _ in .value("USB Mic") },
            queryDefaultInput: { .ok(builtIn) }
        )
        try assertAM((st["hal_ok"] as? Bool) == true, "partial_\(failStage): expected hal_ok=true")
        try assertAM((st["has_input"] as? Bool) == true, "partial_\(failStage): expected has_input=true")
        try assertAM((st["list_complete"] as? Bool) == false, "partial_\(failStage): expected list_complete=false")
        try assertAM((st["default_name_unique"] as? Bool) == false, "partial_\(failStage): expected default_name_unique=false")
        try assertAM((st["default_uid"] as? String) == "builtin-uid", "partial_\(failStage): expected builtin default_uid")
        try assertAM((st["alive_uids"] as? [String]) == ["builtin-uid"], "partial_\(failStage): expected builtin alive_uids")
    }

    // 2) Complete enumeration (including output-only .value(0) and .unknownProperty streamConfig):
    //    hal_ok=true, list_complete=true, accurate default_name_unique.
    let completeUnique = evaluateAudioInputSnapshot(
        deviceIds: [builtIn, outputOnly, 40],
        readInputChannels: { id in
            if id == builtIn { return .value(1) }
            if id == outputOnly { return .unknownProperty }
            return .value(0)
        },
        readIsAlive: { _ in .value(true) },
        readUid: { id in .value(id == builtIn ? "builtin-uid" : "out-\(id)") },
        readName: { id in .value(id == builtIn ? "Built-in Mic" : "Speakers") },
        queryDefaultInput: { .ok(builtIn) }
    )
    try assertAM((completeUnique["hal_ok"] as? Bool) == true, "complete_unique: expected hal_ok=true")
    try assertAM((completeUnique["has_input"] as? Bool) == true, "complete_unique: expected has_input=true")
    try assertAM((completeUnique["list_complete"] as? Bool) == true, "complete_unique: expected list_complete=true")
    try assertAM((completeUnique["default_name_unique"] as? Bool) == true, "complete_unique: expected default_name_unique=true")

    let completeDupName = evaluateAudioInputSnapshot(
        deviceIds: [builtIn, secondary],
        readInputChannels: { _ in .value(1) },
        readIsAlive: { _ in .value(true) },
        readUid: { id in .value(id == builtIn ? "usb-1" : "usb-2") },
        readName: { _ in .value("USB Mic") },
        queryDefaultInput: { .ok(builtIn) }
    )
    try assertAM((completeDupName["hal_ok"] as? Bool) == true, "complete_dup: expected hal_ok=true")
    try assertAM((completeDupName["list_complete"] as? Bool) == true, "complete_dup: expected list_complete=true")
    try assertAM((completeDupName["default_name_unique"] as? Bool) == false, "complete_dup: expected default_name_unique=false")

    // 3) Real hot-unplug (.badObject) -> hal_ok=true, list_complete=true, has_input=false
    for badStage in ["channels", "alive", "uid"] {
        let st = evaluateAudioInputSnapshot(
            deviceIds: [builtIn],
            readInputChannels: { _ in (badStage == "channels") ? .badObject : .value(1) },
            readIsAlive: { _ in (badStage == "alive") ? .badObject : .value(true) },
            readUid: { _ in (badStage == "uid") ? .badObject : .value("builtin-uid") },
            readName: { _ in .value("Built-in Mic") },
            queryDefaultInput: { .ok(AudioDeviceID(kAudioObjectUnknown)) }
        )
        try assertAM((st["hal_ok"] as? Bool) == true, "unplug_badobj_\(badStage): expected hal_ok=true")
        try assertAM((st["list_complete"] as? Bool) == true, "unplug_badobj_\(badStage): expected list_complete=true")
        try assertAM((st["has_input"] as? Bool) == false, "unplug_badobj_\(badStage): expected has_input=false")
        try assertAM((st["default_name_unique"] as? Bool) == false, "unplug_badobj_\(badStage): expected default_name_unique=false")
    }

    // 4) Zero usable input devices + HAL failure vs genuine no-input
    let noInputCandidateFail = evaluateAudioInputSnapshot(
        deviceIds: [secondary],
        readInputChannels: { _ in .value(1) },
        readIsAlive: { _ in .failed(halErr) },
        readUid: { _ in .value("usb-uid") },
        readName: { _ in .value("USB Mic") },
        queryDefaultInput: { .ok(AudioDeviceID(kAudioObjectUnknown)) }
    )
    try assertAM((noInputCandidateFail["hal_ok"] as? Bool) == false, "no_input_candidate_fail: expected hal_ok=false")
    try assertAM((noInputCandidateFail["list_complete"] as? Bool) == false, "no_input_candidate_fail: expected list_complete=false")
    try assertAM((noInputCandidateFail["has_input"] as? Bool) == false, "no_input_candidate_fail: expected has_input=false")

    let noInputDefFail = evaluateAudioInputSnapshot(
        deviceIds: [outputOnly],
        readInputChannels: { _ in .value(0) },
        readIsAlive: { _ in .value(true) },
        readUid: { _ in .value("out-uid") },
        readName: { _ in .value("Speakers") },
        queryDefaultInput: { .failed(halErr) }
    )
    try assertAM((noInputDefFail["hal_ok"] as? Bool) == false, "no_input_def_fail: expected hal_ok=false")
    try assertAM((noInputDefFail["list_complete"] as? Bool) == false, "no_input_def_fail: expected list_complete=false")

    let sysListFail = evaluateAudioInputSnapshot(
        deviceIds: nil,
        readInputChannels: { _ in .value(0) },
        readIsAlive: { _ in .value(false) },
        readUid: { _ in .value("") },
        readName: { _ in .value("") },
        queryDefaultInput: { .ok(AudioDeviceID(kAudioObjectUnknown)) }
    )
    try assertAM((sysListFail["hal_ok"] as? Bool) == false, "sys_list_fail: expected hal_ok=false")
    try assertAM((sysListFail["list_complete"] as? Bool) == false, "sys_list_fail: expected list_complete=false")

    let genuineNoInput = evaluateAudioInputSnapshot(
        deviceIds: [outputOnly],
        readInputChannels: { _ in .unknownProperty },
        readIsAlive: { _ in .value(true) },
        readUid: { _ in .value("out-uid") },
        readName: { _ in .value("Speakers") },
        queryDefaultInput: { .ok(AudioDeviceID(kAudioObjectUnknown)) }
    )
    try assertAM((genuineNoInput["hal_ok"] as? Bool) == true, "genuine_no_input: expected hal_ok=true")
    try assertAM((genuineNoInput["list_complete"] as? Bool) == true, "genuine_no_input: expected list_complete=true")
    try assertAM((genuineNoInput["has_input"] as? Bool) == false, "genuine_no_input: expected has_input=false")

    // 5) Healthy input device + default-device query .failed -> hal_ok=true, has_input=true, list_complete=false
    let activeDefFail = evaluateAudioInputSnapshot(
        deviceIds: [builtIn],
        readInputChannels: { _ in .value(1) },
        readIsAlive: { _ in .value(true) },
        readUid: { _ in .value("builtin-uid") },
        readName: { _ in .value("Built-in Mic") },
        queryDefaultInput: { .failed(halErr) }
    )
    try assertAM((activeDefFail["hal_ok"] as? Bool) == true, "active_def_fail: expected hal_ok=true")
    try assertAM((activeDefFail["has_input"] as? Bool) == true, "active_def_fail: expected has_input=true")
    try assertAM((activeDefFail["list_complete"] as? Bool) == false, "active_def_fail: expected list_complete=false")
    try assertAM((activeDefFail["default_name_unique"] as? Bool) == false, "active_def_fail: expected default_name_unique=false")
    try assertAM((activeDefFail["alive_uids"] as? [String]) == ["builtin-uid"], "active_def_fail: expected builtin alive_uids")

    return checks
}

private func runWindowSelectionSelfCheck() throws -> Int {
    var checks = 0
    func assertWS(_ cond: Bool, _ msg: String) throws {
        if !cond {
            throw NSError(domain: "SelfCheck", code: 36, userInfo: [NSLocalizedDescriptionKey: "window selection self-check failed: \(msg)"])
        }
        checks += 1
    }

    let normalLayer = Int(CGWindowLevelForKey(.normalWindow))
    let floatLayer = Int(CGWindowLevelForKey(.floatingWindow))
    let statusLayer = Int(CGWindowLevelForKey(.statusWindow))
    let pid = 7001
    let otherPid = 7999

    func cand(
        _ id: Int,
        w: CGFloat,
        h: CGFloat,
        x: CGFloat = 100.0,
        y: CGFloat = 100.0,
        layer: Int = normalLayer,
        alpha: Double = 1.0,
        ownerPid: Int = pid
    ) -> CgWindowCandidate {
        CgWindowCandidate(
            ownerPid: ownerPid,
            layer: layer,
            alpha: alpha,
            bounds: CGRect(x: x, y: y, width: w, height: h),
            windowNumber: id
        )
    }

    // 1) Direct isPrimaryWindowBounds table: exact thresholds, noise, legitimate windows, invalid geometry
    let boundsCases: [(String, CGRect, Bool)] = [
        ("boundary_40x250_pass", CGRect(x: 0.0, y: 0.0, width: 40.0, height: 250.0), true),
        ("boundary_250x40_pass", CGRect(x: 0.0, y: 0.0, width: 250.0, height: 40.0), true),
        ("boundary_39x300_reject", CGRect(x: 0.0, y: 0.0, width: 39.0, height: 300.0), false),
        ("boundary_300x39_reject", CGRect(x: 0.0, y: 0.0, width: 300.0, height: 39.0), false),
        ("boundary_100x100_pass", CGRect(x: 0.0, y: 0.0, width: 100.0, height: 100.0), true),
        ("boundary_99x100_reject", CGRect(x: 0.0, y: 0.0, width: 99.0, height: 100.0), false),
        ("boundary_100x99_reject", CGRect(x: 0.0, y: 0.0, width: 100.0, height: 99.0), false),
        ("noise_1x1", CGRect(x: 0.0, y: 0.0, width: 1.0, height: 1.0), false),
        ("noise_66x20", CGRect(x: 112.0, y: 86.0, width: 66.0, height: 20.0), false),
        ("noise_711x16", CGRect(x: 100.0, y: 0.0, width: 711.0, height: 16.0), false),
        ("noise_64x64", CGRect(x: 200.0, y: 200.0, width: 64.0, height: 64.0), false),
        ("noise_84x77", CGRect(x: 200.0, y: 200.0, width: 84.0, height: 77.0), false),
        ("noise_82x37", CGRect(x: 200.0, y: 200.0, width: 82.0, height: 37.0), false),
        ("valid_spotlight_680x56", CGRect(x: 380.0, y: 180.0, width: 680.0, height: 56.0), true),
        ("valid_raycast_750x60", CGRect(x: 345.0, y: 180.0, width: 750.0, height: 60.0), true),
        ("valid_find_bar_300x44", CGRect(x: 500.0, y: 80.0, width: 300.0, height: 44.0), true),
        ("valid_sheet_260x120", CGRect(x: 400.0, y: 200.0, width: 260.0, height: 120.0), true),
        ("valid_calculator_232x320", CGRect(x: 300.0, y: 200.0, width: 232.0, height: 320.0), true),
        ("valid_narrow_term_200x120", CGRect(x: 100.0, y: 100.0, width: 200.0, height: 120.0), true),
        ("valid_negative_secondary_origin", CGRect(x: -1440.0, y: -900.0, width: 800.0, height: 600.0), true),
        ("invalid_0x0", CGRect(x: 10.0, y: 10.0, width: 0.0, height: 0.0), false),
        ("invalid_neg_width", CGRect(x: 10.0, y: 10.0, width: -200.0, height: 200.0), false),
        ("invalid_neg_height", CGRect(x: 10.0, y: 10.0, width: 200.0, height: -200.0), false),
        ("invalid_nan_x", CGRect(x: CGFloat.nan, y: 10.0, width: 400.0, height: 300.0), false),
        ("invalid_nan_w", CGRect(x: 10.0, y: 10.0, width: CGFloat.nan, height: 300.0), false),
        ("invalid_inf_y", CGRect(x: 10.0, y: CGFloat.infinity, width: 400.0, height: 300.0), false),
        ("invalid_inf_h", CGRect(x: 10.0, y: 10.0, width: 400.0, height: CGFloat.infinity), false),
        ("invalid_null_rect", CGRect.null, false),
        ("invalid_infinite_rect", CGRect.infinite, false),
    ]
    for (lbl, rect, want) in boundsCases {
        try assertWS(isPrimaryWindowBounds(rect) == want, "isPrimaryWindowBounds[\(lbl)] expected \(want)")
    }

    // 2) Production incident sequence: 66x20 traffic-light hover appears -> disappears -> reappears + evaluatePasteFocusMatch
    let grokMain = cand(5001, w: 803.0, h: 1005.0, x: 100.0, y: 80.0)
    let grokHoverA = cand(5099, w: 66.0, h: 20.0, x: 112.0, y: 86.0)
    let grokHoverB = cand(5100, w: 66.0, h: 20.0, x: 112.0, y: 86.0)
    let idWithHover = selectFrontmostWindowNumber(from: [grokHoverA, grokMain], ownerPid: pid)
    let idWithoutHover = selectFrontmostWindowNumber(from: [grokMain], ownerPid: pid)
    let idHoverReappear = selectFrontmostWindowNumber(from: [grokHoverB, grokMain], ownerPid: pid)
    try assertWS(idWithHover == 5001 && idWithoutHover == 5001 && idHoverReappear == 5001, "incident 66x20 hover appear/disappear/reappear must stabilize hwnd on 803x1005 main window")
    let grokExp = PasteFocusExpectation(bundleId: "com.example.grokbot", process: "Grok Bot", hwnd: idWithHover)
    try assertWS(
        evaluatePasteFocusMatch(expectation: grokExp, curName: "Grok Bot", curBundleId: "com.example.grokbot", curPid: pid, curHwnd: idWithoutHover).matched,
        "incident 66x20 disappeared at stop must pass evaluatePasteFocusMatch"
    )
    try assertWS(
        evaluatePasteFocusMatch(expectation: grokExp, curName: "Grok Bot", curBundleId: "com.example.grokbot", curPid: pid, curHwnd: idHoverReappear).matched,
        "incident 66x20 reappeared with new windowNumber must pass evaluatePasteFocusMatch"
    )

    // 3) Real same-PID dual-window switch with 66x20 present -> hwnd switches A -> B and evaluatePasteFocusMatch rejects
    let ghosttyA = cand(6001, w: 943.0, h: 1009.0, x: 50.0, y: 50.0)
    let ghosttyB = cand(6002, w: 943.0, h: 1009.0, x: 960.0, y: 50.0)
    let ghosttyHover = cand(6099, w: 66.0, h: 20.0, x: 62.0, y: 56.0)
    let beforeSwitch = selectFrontmostWindowNumber(from: [ghosttyHover, ghosttyA, ghosttyB], ownerPid: pid)
    let afterSwitch = selectFrontmostWindowNumber(from: [ghosttyHover, ghosttyB, ghosttyA], ownerPid: pid)
    try assertWS(beforeSwitch == 6001 && afterSwitch == 6002, "real same-PID dual-window switch must transition hwnd 6001 -> 6002")
    let ghosttyExp = PasteFocusExpectation(bundleId: kGhosttyBundleId, process: "Ghostty", hwnd: beforeSwitch)
    try assertWS(
        !evaluatePasteFocusMatch(expectation: ghosttyExp, curName: "Ghostty", curBundleId: kGhosttyBundleId, curPid: pid, curHwnd: afterSwitch).matched,
        "real same-PID dual-window switch must be rejected by evaluatePasteFocusMatch"
    )

    // 4) Table-driven selection matrix across WindowProbe (L=0, allowSmallFallback=true) & HudLayout (L=0...3, allowSmallFallback=false)
    struct SelectionCase {
        let name: String
        let queryPid: Int
        let candidates: [CgWindowCandidate]
        let wantWindowId: Int
        let wantHudWindowId: Int?
    }

    let mainWin = cand(9001, w: 803.0, h: 1005.0, x: 100.0, y: 80.0)
    let matrix: [SelectionCase] = [
        // Noise interception (L=0 and L=3)
        SelectionCase(name: "noise_1x1_l0", queryPid: pid, candidates: [cand(101, w: 1.0, h: 1.0), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),
        SelectionCase(name: "noise_711x16_l0", queryPid: pid, candidates: [cand(102, w: 711.0, h: 16.0), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),
        SelectionCase(name: "noise_64x64_l0", queryPid: pid, candidates: [cand(103, w: 64.0, h: 64.0), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),
        SelectionCase(name: "noise_84x77_l0", queryPid: pid, candidates: [cand(104, w: 84.0, h: 77.0), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),
        SelectionCase(name: "noise_82x37_l0", queryPid: pid, candidates: [cand(105, w: 82.0, h: 37.0), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),
        SelectionCase(name: "noise_1x1_l3", queryPid: pid, candidates: [cand(111, w: 1.0, h: 1.0, layer: floatLayer), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),
        SelectionCase(name: "noise_711x16_l3", queryPid: pid, candidates: [cand(112, w: 711.0, h: 16.0, layer: floatLayer), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),
        SelectionCase(name: "noise_64x64_l3_ime", queryPid: pid, candidates: [cand(113, w: 64.0, h: 64.0, layer: floatLayer), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),
        SelectionCase(name: "noise_84x77_l3_ime", queryPid: pid, candidates: [cand(114, w: 84.0, h: 77.0, layer: floatLayer), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),
        SelectionCase(name: "noise_82x37_l3", queryPid: pid, candidates: [cand(115, w: 82.0, h: 37.0, layer: floatLayer), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),

        // Alpha, invalid bounds, non-positive windowNumber, foreign PID, secondary screen negative coords
        SelectionCase(name: "alpha_0_skip", queryPid: pid, candidates: [cand(201, w: 800.0, h: 600.0, alpha: 0.0), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),
        SelectionCase(name: "alpha_0_01_skip", queryPid: pid, candidates: [cand(202, w: 800.0, h: 600.0, alpha: 0.01), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),
        SelectionCase(name: "alpha_0_011_accept", queryPid: pid, candidates: [cand(203, w: 800.0, h: 600.0, alpha: 0.011), mainWin], wantWindowId: 203, wantHudWindowId: 203),
        SelectionCase(name: "alpha_nan_skip", queryPid: pid, candidates: [cand(204, w: 800.0, h: 600.0, alpha: Double.nan), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),
        SelectionCase(name: "bounds_0x0_skip", queryPid: pid, candidates: [cand(205, w: 0.0, h: 0.0), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),
        SelectionCase(name: "bounds_neg_w_skip", queryPid: pid, candidates: [cand(206, w: -800.0, h: 600.0), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),
        SelectionCase(name: "bounds_neg_h_skip", queryPid: pid, candidates: [cand(207, w: 800.0, h: -600.0), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),
        SelectionCase(name: "bounds_nan_skip", queryPid: pid, candidates: [cand(208, w: 800.0, h: 600.0, x: CGFloat.nan), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),
        SelectionCase(name: "bounds_inf_skip", queryPid: pid, candidates: [cand(209, w: 800.0, h: CGFloat.infinity), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),
        SelectionCase(name: "secondary_neg_coords_accept", queryPid: pid, candidates: [cand(210, w: 800.0, h: 600.0, x: -1440.0, y: -900.0), mainWin], wantWindowId: 210, wantHudWindowId: 210),
        SelectionCase(name: "win_id_zero_and_neg_skip", queryPid: pid, candidates: [cand(0, w: 800.0, h: 600.0), cand(-7, w: 800.0, h: 600.0), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),
        SelectionCase(name: "foreign_pid_skip", queryPid: pid, candidates: [cand(211, w: 1200.0, h: 800.0, ownerPid: otherPid), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),
        SelectionCase(name: "status_layer_skip", queryPid: pid, candidates: [cand(212, w: 1200.0, h: 800.0, layer: statusLayer), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),

        // Legitimate short/small/nested/floating windows
        SelectionCase(name: "spotlight_680x56_l0", queryPid: pid, candidates: [cand(301, w: 680.0, h: 56.0), mainWin], wantWindowId: 301, wantHudWindowId: 301),
        SelectionCase(name: "raycast_750x60_l0", queryPid: pid, candidates: [cand(302, w: 750.0, h: 60.0), mainWin], wantWindowId: 302, wantHudWindowId: 302),
        SelectionCase(name: "spotlight_680x56_l3", queryPid: pid, candidates: [cand(303, w: 680.0, h: 56.0, layer: floatLayer), mainWin], wantWindowId: 9001, wantHudWindowId: 303),
        SelectionCase(name: "find_bar_250x40", queryPid: pid, candidates: [cand(304, w: 250.0, h: 40.0), mainWin], wantWindowId: 304, wantHudWindowId: 304),
        SelectionCase(name: "find_bar_300x44", queryPid: pid, candidates: [cand(305, w: 300.0, h: 44.0), mainWin], wantWindowId: 305, wantHudWindowId: 305),
        SelectionCase(name: "sheet_260x120", queryPid: pid, candidates: [cand(306, w: 260.0, h: 120.0), mainWin], wantWindowId: 306, wantHudWindowId: 306),
        SelectionCase(name: "calculator_232x320", queryPid: pid, candidates: [cand(307, w: 232.0, h: 320.0), mainWin], wantWindowId: 307, wantHudWindowId: 307),
        SelectionCase(name: "narrow_term_200x120", queryPid: pid, candidates: [cand(308, w: 200.0, h: 120.0), mainWin], wantWindowId: 308, wantHudWindowId: 308),
        SelectionCase(
            name: "windows_app_nested_inner_front",
            queryPid: pid,
            candidates: [
                cand(309, w: 1170.0, h: 720.0, x: 200.0, y: 150.0),
                cand(310, w: 1920.0, h: 1050.0, x: 0.0, y: 0.0),
            ],
            wantWindowId: 309,
            wantHudWindowId: 309
        ),
        SelectionCase(
            name: "windows_app_nested_outer_front",
            queryPid: pid,
            candidates: [
                cand(310, w: 1920.0, h: 1050.0, x: 0.0, y: 0.0),
                cand(309, w: 1170.0, h: 720.0, x: 200.0, y: 150.0),
            ],
            wantWindowId: 310,
            wantHudWindowId: 310
        ),
        SelectionCase(
            name: "floating_l3_1200x800_vs_l0",
            queryPid: pid,
            candidates: [
                cand(311, w: 1200.0, h: 800.0, x: 1800.0, y: 200.0, layer: floatLayer),
                cand(312, w: 1000.0, h: 700.0, x: 100.0, y: 100.0, layer: normalLayer),
            ],
            wantWindowId: 312,
            wantHudWindowId: 311
        ),

        // Exact threshold boundaries
        SelectionCase(name: "threshold_40x250_pass", queryPid: pid, candidates: [cand(401, w: 40.0, h: 250.0), mainWin], wantWindowId: 401, wantHudWindowId: 401),
        SelectionCase(name: "threshold_39x300_reject", queryPid: pid, candidates: [cand(402, w: 39.0, h: 300.0), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),
        SelectionCase(name: "threshold_100x100_pass", queryPid: pid, candidates: [cand(403, w: 100.0, h: 100.0), mainWin], wantWindowId: 403, wantHudWindowId: 403),
        SelectionCase(name: "threshold_99x100_reject", queryPid: pid, candidates: [cand(404, w: 99.0, h: 100.0), mainWin], wantWindowId: 9001, wantHudWindowId: 9001),

        // All-small fallback (WindowProbe -> largest visible L=0; HudLayout -> nil)
        SelectionCase(name: "all_small_1x1_and_100x60", queryPid: pid, candidates: [cand(501, w: 1.0, h: 1.0), cand(502, w: 100.0, h: 60.0)], wantWindowId: 502, wantHudWindowId: nil),
        SelectionCase(name: "all_small_66x20_and_100x60", queryPid: pid, candidates: [cand(503, w: 66.0, h: 20.0), cand(504, w: 100.0, h: 60.0)], wantWindowId: 504, wantHudWindowId: nil),
        SelectionCase(name: "all_small_tie_z_order", queryPid: pid, candidates: [cand(505, w: 80.0, h: 60.0), cand(506, w: 80.0, h: 60.0)], wantWindowId: 505, wantHudWindowId: nil),
        SelectionCase(name: "all_small_tie_rotated_z_order", queryPid: pid, candidates: [cand(507, w: 60.0, h: 80.0), cand(508, w: 80.0, h: 60.0)], wantWindowId: 507, wantHudWindowId: nil),
        SelectionCase(name: "all_small_only_66x20", queryPid: pid, candidates: [cand(509, w: 66.0, h: 20.0)], wantWindowId: 509, wantHudWindowId: nil),
        SelectionCase(
            name: "all_small_ignores_invalid_and_l3",
            queryPid: pid,
            candidates: [
                cand(510, w: 90.0, h: 90.0, layer: floatLayer),
                cand(511, w: 90.0, h: 90.0, alpha: 0.01),
                cand(0, w: 90.0, h: 90.0),
                cand(512, w: -90.0, h: 90.0),
                cand(513, w: 66.0, h: 20.0),
            ],
            wantWindowId: 513,
            wantHudWindowId: nil
        ),

        // Truly windowless -> WindowProbe returns 0
        SelectionCase(name: "windowless_empty", queryPid: pid, candidates: [], wantWindowId: 0, wantHudWindowId: nil),
        SelectionCase(name: "windowless_foreign_pid_only", queryPid: pid, candidates: [cand(601, w: 1200.0, h: 800.0, ownerPid: otherPid)], wantWindowId: 0, wantHudWindowId: nil),
        SelectionCase(name: "windowless_l3_only", queryPid: pid, candidates: [cand(602, w: 1200.0, h: 800.0, layer: floatLayer)], wantWindowId: 0, wantHudWindowId: 602),
        SelectionCase(name: "windowless_alpha_le_0_01_only", queryPid: pid, candidates: [cand(603, w: 800.0, h: 600.0, alpha: 0.0), cand(604, w: 800.0, h: 600.0, alpha: 0.01)], wantWindowId: 0, wantHudWindowId: nil),
        SelectionCase(name: "windowless_zero_or_neg_size_only", queryPid: pid, candidates: [cand(605, w: 0.0, h: 0.0), cand(606, w: -800.0, h: 600.0)], wantWindowId: 0, wantHudWindowId: nil),
        SelectionCase(name: "windowless_nonpositive_win_id_only", queryPid: pid, candidates: [cand(0, w: 800.0, h: 600.0), cand(-3, w: 800.0, h: 600.0)], wantWindowId: 0, wantHudWindowId: nil),
        SelectionCase(name: "windowless_nonpositive_query_pid", queryPid: 0, candidates: [mainWin], wantWindowId: 0, wantHudWindowId: nil),
    ]

    for tc in matrix {
        let gotWinId = selectFrontmostWindowNumber(from: tc.candidates, ownerPid: tc.queryPid)
        try assertWS(gotWinId == tc.wantWindowId, "matrix[\(tc.name)] WindowProbe got=\(gotWinId) want=\(tc.wantWindowId)")
        let gotHud = selectFrontmostWindowCgMatch(from: tc.candidates, ownerPid: tc.queryPid, allowSmallFallback: false)
        try assertWS(gotHud?.windowId == tc.wantHudWindowId, "matrix[\(tc.name)] HudLayout got=\(String(describing: gotHud?.windowId)) want=\(String(describing: tc.wantHudWindowId))")
        let gotHudFrame = selectFrontmostWindowCgFrame(from: tc.candidates, ownerPid: tc.queryPid)
        try assertWS((gotHudFrame != nil) == (tc.wantHudWindowId != nil), "matrix[\(tc.name)] selectFrontmostWindowCgFrame presence mismatch")
    }

    return checks
}
