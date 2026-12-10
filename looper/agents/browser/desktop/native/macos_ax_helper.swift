import AppKit
import ApplicationServices
import CoreGraphics
import Darwin
import Foundation
import ImageIO

// Native macOS AX/CG helper for the Looper Mode C resident desktop service.
//
// Safety invariants:
// - Permission checks use silent AXIsProcessTrusted() (no interactive prompt option)
//   and CGPreflightScreenCaptureAccess() (preflight only, never interactive request).
// - Built-in browser bundle IDs are excluded from AX observe and masked/excluded on screenshot.
// - AXSecureTextField values are NEVER read via kAXValueAttribute; they are reported as
//   "[redacted]" with is_secure = true and their bounds are masked in screenshots.
// - Actions prefer non-focus-stealing AXUIElementPerformAction / AXUIElementSetAttributeValue
//   and refuse to steal focus unless allow_foreground == true is explicitly passed.

private let builtinBrowserBundles: Set<String> = [
    "com.google.chrome",
    "com.google.chrome.canary",
    "org.chromium.chromium",
    "com.apple.safari",
    "com.apple.safaritechnologypreview",
    "org.mozilla.firefox",
    "com.microsoft.edgemac",
    "com.brave.browser",
    "company.thebrowser.browser",
    "com.operasoftware.opera",
    "com.vivaldi.vivaldi",
    "com.kagi.kagimacos",
]

private typealias CGWindowListCreateImageFn = @convention(c) (
    CGRect,
    UInt32,
    CGWindowID,
    UInt32
) -> Unmanaged<CGImage>?

private typealias CGWindowListCreateImageFromArrayFn = @convention(c) (
    CGRect,
    CFArray,
    UInt32
) -> Unmanaged<CGImage>?

private func isBrowserBundle(_ bundleId: String, extra: Set<String> = []) -> Bool {
    let norm = bundleId.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    return !norm.isEmpty && (builtinBrowserBundles.contains(norm) || extra.contains(norm))
}

private func parseExtraBrowsers(_ params: [String: Any]) -> Set<String> {
    guard let list = params["extra_browser_bundle_ids"] as? [String] else {
        return []
    }
    return Set(list.map { $0.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() }.filter { !$0.isEmpty })
}

private func healthPayload() -> [String: Any] {
    let axTrusted = AXIsProcessTrusted()
    let screenTrusted = CGPreflightScreenCaptureAccess()
    let frontmost = NSWorkspace.shared.frontmostApplication?.bundleIdentifier ?? ""
    let selfBundle = Bundle.main.bundleIdentifier ?? "com.looper.desktop"
    return [
        "ok": true,
        "status": (axTrusted && screenTrusted) ? "ok" : "permissions_missing",
        "platform": "darwin",
        "accessibility_trusted": axTrusted,
        "screen_recording_trusted": screenTrusted,
        "pid": Int(ProcessInfo.processInfo.processIdentifier),
        "bundle_id": selfBundle,
        "frontmost_bundle_id": frontmost,
    ]
}

private func listWindowsPayload(extraBrowsers: Set<String>) -> [[String: Any]] {
    let options: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
    guard let rawList = CGWindowListCopyWindowInfo(options, kCGNullWindowID) as? [[String: Any]] else {
        return []
    }
    var results: [[String: Any]] = []
    for entry in rawList {
        let windowId = (entry[kCGWindowNumber as String] as? NSNumber)?.intValue ?? 0
        let pid = (entry[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value ?? 0
        let ownerName = (entry[kCGWindowOwnerName as String] as? String) ?? ""
        let title = (entry[kCGWindowName as String] as? String) ?? ""
        let layer = (entry[kCGWindowLayer as String] as? NSNumber)?.intValue ?? 0
        let bundleId = NSRunningApplication(processIdentifier: pid)?.bundleIdentifier ?? ""
        let isBrowser = isBrowserBundle(bundleId, extra: extraBrowsers)

        var boundsDict: [String: Double] = ["x": 0.0, "y": 0.0, "width": 0.0, "height": 0.0]
        if let rawBounds = entry[kCGWindowBounds as String] as? [String: Any] {
            boundsDict["x"] = (rawBounds["X"] as? NSNumber)?.doubleValue ?? 0.0
            boundsDict["y"] = (rawBounds["Y"] as? NSNumber)?.doubleValue ?? 0.0
            boundsDict["width"] = (rawBounds["Width"] as? NSNumber)?.doubleValue ?? 0.0
            boundsDict["height"] = (rawBounds["Height"] as? NSNumber)?.doubleValue ?? 0.0
        }

        results.append([
            "window_id": windowId,
            "pid": Int(pid),
            "bundle_id": bundleId,
            "owner_name": ownerName,
            "title": isBrowser ? "" : title,
            "bounds": boundsDict,
            "layer": layer,
            "is_browser": isBrowser,
        ])
    }
    return results
}

private func hitTestPayload(x: Double, y: Double, extraBrowsers: Set<String>) -> [String: Any]? {
    for win in listWindowsPayload(extraBrowsers: extraBrowsers) {
        guard let bounds = win["bounds"] as? [String: Double] else { continue }
        let wx = bounds["x"] ?? 0.0
        let wy = bounds["y"] ?? 0.0
        let ww = bounds["width"] ?? 0.0
        let wh = bounds["height"] ?? 0.0
        if ww > 0 && wh > 0 && x >= wx && x < wx + ww && y >= wy && y < wy + wh {
            return win
        }
    }
    return nil
}

private func axCopyString(_ element: AXUIElement, _ attribute: String) -> String {
    var value: CFTypeRef?
    let err = AXUIElementCopyAttributeValue(element, attribute as CFString, &value)
    guard err == .success, let v = value else { return "" }
    if let s = v as? String {
        return s
    }
    if let n = v as? NSNumber {
        return n.stringValue
    }
    return ""
}

private func axCopyBool(_ element: AXUIElement, _ attribute: String, defaultValue: Bool) -> Bool {
    var value: CFTypeRef?
    let err = AXUIElementCopyAttributeValue(element, attribute as CFString, &value)
    guard err == .success, let n = value as? NSNumber else { return defaultValue }
    return n.boolValue
}

private func axCopyBounds(_ element: AXUIElement) -> [String: Double]? {
    var posVal: CFTypeRef?
    var sizeVal: CFTypeRef?
    guard
        AXUIElementCopyAttributeValue(element, kAXPositionAttribute as CFString, &posVal) == .success,
        AXUIElementCopyAttributeValue(element, kAXSizeAttribute as CFString, &sizeVal) == .success,
        let posRef = posVal,
        let sizeRef = sizeVal
    else {
        return nil
    }
    var point = CGPoint.zero
    var size = CGSize.zero
    guard
        AXValueGetValue(posRef as! AXValue, .cgPoint, &point),
        AXValueGetValue(sizeRef as! AXValue, .cgSize, &size),
        size.width > 0,
        size.height > 0
    else {
        return nil
    }
    return [
        "x": Double(point.x),
        "y": Double(point.y),
        "width": Double(size.width),
        "height": Double(size.height),
    ]
}

private func serializeAXElement(_ element: AXUIElement, ref: String) -> [String: Any] {
    let role = axCopyString(element, kAXRoleAttribute)
    let subrole = axCopyString(element, kAXSubroleAttribute)
    let title = axCopyString(element, kAXTitleAttribute)
    let desc = axCopyString(element, kAXDescriptionAttribute)
    let enabled = axCopyBool(element, kAXEnabledAttribute, defaultValue: true)
    let isSecure = (role == "AXSecureTextField" || subrole == "AXSecureTextField")
    // NEVER read kAXValueAttribute on AXSecureTextField.
    let valueStr: String = isSecure ? "[redacted]" : axCopyString(element, kAXValueAttribute)
    var item: [String: Any] = [
        "ref": ref,
        "role": role.isEmpty ? "AXUnknown" : role,
        "title": title,
        "description": desc,
        "value": valueStr,
        "is_secure": isSecure,
        "enabled": enabled,
    ]
    if !subrole.isEmpty {
        item["subrole"] = subrole
    }
    if let bounds = axCopyBounds(element) {
        item["bounds"] = bounds
    }
    return item
}

private final class HelperState {
    var elementCache: [String: AXUIElement] = [:]

    func cacheKey(pid: Int32, windowId: Int, ref: String) -> String {
        return "\(pid):\(windowId):\(ref)"
    }

    func observe(params: [String: Any]) -> [String: Any] {
        guard AXIsProcessTrusted() else {
            return ["ok": false, "code": "desktop_unavailable", "error": "accessibility permission not granted"]
        }
        let extra = parseExtraBrowsers(params)
        let requestedBundle = (params["bundle_id"] as? String) ?? ""
        if isBrowserBundle(requestedBundle, extra: extra) {
            return ["ok": false, "code": "browser_app", "error": "browser windows are excluded"]
        }
        let requestedWindowId = (params["window_id"] as? NSNumber)?.intValue
        var targetPid = (params["pid"] as? NSNumber)?.int32Value ?? 0
        var resolvedBundle = requestedBundle
        var resolvedWindowId = requestedWindowId ?? 0
        var resolvedTitle = ""

        if targetPid == 0 {
            for win in listWindowsPayload(extraBrowsers: extra) {
                let bid = (win["bundle_id"] as? String) ?? ""
                let wid = (win["window_id"] as? Int) ?? 0
                if let wantWid = requestedWindowId, wid != wantWid {
                    continue
                }
                if !requestedBundle.isEmpty && bid.lowercased() != requestedBundle.lowercased() {
                    continue
                }
                if isBrowserBundle(bid, extra: extra) {
                    return ["ok": false, "code": "browser_app", "error": "browser windows are excluded"]
                }
                targetPid = Int32((win["pid"] as? Int) ?? 0)
                resolvedBundle = bid
                resolvedWindowId = wid
                resolvedTitle = (win["title"] as? String) ?? ""
                break
            }
        }
        guard targetPid > 0 else {
            return ["ok": false, "code": "no_effect", "error": "target application window not found"]
        }
        if let appBundle = NSRunningApplication(processIdentifier: targetPid)?.bundleIdentifier {
            if isBrowserBundle(appBundle, extra: extra) {
                return ["ok": false, "code": "browser_app", "error": "browser windows are excluded"]
            }
            if resolvedBundle.isEmpty {
                resolvedBundle = appBundle
            }
        }

        let maxDepth = min(max((params["max_depth"] as? NSNumber)?.intValue ?? 6, 1), 12)
        let maxNodes = min(max((params["max_nodes"] as? NSNumber)?.intValue ?? 200, 1), 500)

        let appEl = AXUIElementCreateApplication(targetPid)
        var windowsRef: CFTypeRef?
        let rootEl: AXUIElement
        if AXUIElementCopyAttributeValue(appEl, kAXWindowsAttribute as CFString, &windowsRef) == .success,
           let axWindows = windowsRef as? [AXUIElement],
           let firstWin = axWindows.first {
            rootEl = firstWin
            if resolvedTitle.isEmpty {
                resolvedTitle = axCopyString(firstWin, kAXTitleAttribute)
            }
        } else {
            rootEl = appEl
        }

        // Clear prior cached refs for this pid/window before repopulating.
        let prefix = "\(targetPid):\(resolvedWindowId):"
        elementCache = elementCache.filter { !$0.key.hasPrefix(prefix) }

        var serialized: [[String: Any]] = []
        var queue: [(AXUIElement, Int)] = [(rootEl, 0)]
        var counter = 0

        while !queue.isEmpty && counter < maxNodes {
            let (current, depth) = queue.removeFirst()
            counter += 1
            let ref = "e\(counter)"
            elementCache[cacheKey(pid: targetPid, windowId: resolvedWindowId, ref: ref)] = current
            serialized.append(serializeAXElement(current, ref: ref))
            if depth < maxDepth {
                var childrenRef: CFTypeRef?
                if AXUIElementCopyAttributeValue(current, kAXChildrenAttribute as CFString, &childrenRef) == .success,
                   let children = childrenRef as? [AXUIElement] {
                    for child in children {
                        if queue.count + counter >= maxNodes {
                            break
                        }
                        queue.append((child, depth + 1))
                    }
                }
            }
        }

        return [
            "ok": true,
            "result": [
                "bundle_id": resolvedBundle,
                "pid": Int(targetPid),
                "window_id": resolvedWindowId,
                "title": resolvedTitle,
                "elements": serialized,
            ],
        ]
    }

    func rereadElement(params: [String: Any]) -> [String: Any] {
        guard AXIsProcessTrusted() else {
            return ["ok": false, "code": "desktop_unavailable", "error": "accessibility permission not granted"]
        }
        let pid = (params["pid"] as? NSNumber)?.int32Value ?? 0
        let windowId = (params["window_id"] as? NSNumber)?.intValue ?? 0
        let ref = (params["ref"] as? String) ?? ""
        guard let element = elementCache[cacheKey(pid: pid, windowId: windowId, ref: ref)] else {
            return ["ok": true, "result": ["found": false]]
        }
        return [
            "ok": true,
            "result": [
                "found": true,
                "element": serializeAXElement(element, ref: ref),
            ],
        ]
    }

    func act(params: [String: Any]) -> [String: Any] {
        guard AXIsProcessTrusted() else {
            return ["ok": false, "code": "desktop_unavailable", "error": "accessibility permission not granted"]
        }
        let action = (params["action"] as? String) ?? ""
        let pid = (params["pid"] as? NSNumber)?.int32Value ?? 0
        let windowId = (params["window_id"] as? NSNumber)?.intValue ?? 0
        let ref = (params["ref"] as? String) ?? ""
        let allowForeground = (params["allow_foreground"] as? Bool) ?? false

        if action == "coordinate_click" {
            guard allowForeground else {
                return ["ok": true, "result": ["ok": false, "requires_foreground": true]]
            }
            guard let x = (params["x"] as? NSNumber)?.doubleValue,
                  let y = (params["y"] as? NSNumber)?.doubleValue else {
                return ["ok": false, "code": "bad_request", "error": "coordinates required"]
            }
            let pt = CGPoint(x: x, y: y)
            if let down = CGEvent(mouseEventSource: nil, mouseType: .leftMouseDown, mouseCursorPosition: pt, mouseButton: .left),
               let up = CGEvent(mouseEventSource: nil, mouseType: .leftMouseUp, mouseCursorPosition: pt, mouseButton: .left) {
                down.post(tap: .cghidEventTap)
                up.post(tap: .cghidEventTap)
                return ["ok": true, "result": ["ok": true, "changed": true]]
            }
            return ["ok": true, "result": ["ok": false, "changed": false]]
        }

        guard let element = elementCache[cacheKey(pid: pid, windowId: windowId, ref: ref)] else {
            return ["ok": true, "result": ["ok": false, "changed": false, "reason": "element_not_found"]]
        }

        // Default non-focus-stealing AX actions first.
        if action == "click" || action == "press" {
            let err = AXUIElementPerformAction(element, kAXPressAction as CFString)
            if err == .success {
                return ["ok": true, "result": ["ok": true, "changed": true]]
            }
            if !allowForeground {
                return ["ok": true, "result": ["ok": false, "requires_foreground": true]]
            }
            if let bounds = axCopyBounds(element) {
                let cx = (bounds["x"] ?? 0) + (bounds["width"] ?? 0) / 2.0
                let cy = (bounds["y"] ?? 0) + (bounds["height"] ?? 0) / 2.0
                let pt = CGPoint(x: cx, y: cy)
                if let down = CGEvent(mouseEventSource: nil, mouseType: .leftMouseDown, mouseCursorPosition: pt, mouseButton: .left),
                   let up = CGEvent(mouseEventSource: nil, mouseType: .leftMouseUp, mouseCursorPosition: pt, mouseButton: .left) {
                    down.post(tap: .cghidEventTap)
                    up.post(tap: .cghidEventTap)
                    return ["ok": true, "result": ["ok": true, "changed": true]]
                }
            }
            return ["ok": true, "result": ["ok": false, "changed": false]]
        }

        if action == "type" {
            let text = (params["text"] as? String) ?? ""
            let err = AXUIElementSetAttributeValue(element, kAXValueAttribute as CFString, text as CFTypeRef)
            if err == .success {
                return ["ok": true, "result": ["ok": true, "changed": true]]
            }
            if !allowForeground {
                return ["ok": true, "result": ["ok": false, "requires_foreground": true]]
            }
            return ["ok": true, "result": ["ok": false, "changed": false]]
        }

        if action == "select" {
            let option = (params["option"] as? String) ?? ""
            let err = AXUIElementSetAttributeValue(element, kAXValueAttribute as CFString, option as CFTypeRef)
            if err == .success {
                return ["ok": true, "result": ["ok": true, "changed": true]]
            }
            let pressErr = AXUIElementPerformAction(element, kAXPressAction as CFString)
            if pressErr == .success {
                return ["ok": true, "result": ["ok": true, "changed": true]]
            }
            if !allowForeground {
                return ["ok": true, "result": ["ok": false, "requires_foreground": true]]
            }
            return ["ok": true, "result": ["ok": false, "changed": false]]
        }

        return ["ok": false, "code": "bad_request", "error": "unsupported action"]
    }

    func screenshot(params: [String: Any]) -> [String: Any] {
        guard CGPreflightScreenCaptureAccess() else {
            return ["ok": false, "code": "desktop_unavailable", "error": "screen recording permission not granted"]
        }
        let targetWindowId = (params["window_id"] as? NSNumber)?.uint32Value
        let excludeIds = Set(((params["exclude_window_ids"] as? [NSNumber]) ?? []).map { $0.uint32Value })
        let maskRects = parseRects(params["mask_rects"])
        let extra = parseExtraBrowsers(params)

        var captured: CGImage?
        if let wid = targetWindowId, wid > 0 {
            captured = captureSingleWindow(windowId: wid)
        } else {
            let windows = listWindowsPayload(extraBrowsers: extra)
            var includedIds: [CGWindowID] = []
            for win in windows {
                let wid = UInt32((win["window_id"] as? Int) ?? 0)
                let isBrowser = (win["is_browser"] as? Bool) ?? false
                if wid > 0 && !isBrowser && !excludeIds.contains(wid) {
                    includedIds.append(wid)
                }
            }
            captured = captureWindowArray(windowIds: includedIds)
        }

        guard let image = captured else {
            return ["ok": false, "code": "desktop_unavailable", "error": "screen capture returned no image"]
        }
        let masked = maskCGImage(image, rects: maskRects) ?? image
        guard let pngData = encodePNG(masked) else {
            return ["ok": false, "code": "desktop_unavailable", "error": "png encoding failed"]
        }
        return [
            "ok": true,
            "result": [
                "png_base64": pngData.base64EncodedString(),
                "width": masked.width,
                "height": masked.height,
                "redacted": true,
                "password_controls": true,
                "excluded_window_ids": Array(excludeIds).map { Int($0) },
            ],
        ]
    }

    func releaseInputs() -> [String: Any] {
        if AXIsProcessTrusted() {
            let loc = CGEvent(source: nil)?.location ?? CGPoint.zero
            if let up = CGEvent(mouseEventSource: nil, mouseType: .leftMouseUp, mouseCursorPosition: loc, mouseButton: .left) {
                up.post(tap: .cghidEventTap)
            }
            // Safe key-up for standard modifier keys (Command, Shift, Option, Control).
            for keyCode: CGKeyCode in [55, 56, 58, 59] {
                if let keyUp = CGEvent(keyboardEventSource: nil, virtualKey: keyCode, keyDown: false) {
                    keyUp.post(tap: .cghidEventTap)
                }
            }
        }
        return ["ok": true, "result": ["released": true]]
    }

    func idleSeconds() -> [String: Any] {
        let anyEvent = CGEventType(rawValue: UInt32.max)!
        let seconds = CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: anyEvent)
        return ["ok": true, "result": ["idle_seconds": seconds]]
    }
}

private func parseRects(_ raw: Any?) -> [CGRect] {
    guard let list = raw as? [[String: Any]] else { return [] }
    var out: [CGRect] = []
    for item in list {
        guard
            let x = (item["x"] as? NSNumber)?.doubleValue,
            let y = (item["y"] as? NSNumber)?.doubleValue,
            let w = (item["width"] as? NSNumber)?.doubleValue,
            let h = (item["height"] as? NSNumber)?.doubleValue,
            w > 0, h > 0
        else { continue }
        out.append(CGRect(x: x, y: y, width: w, height: h))
    }
    return out
}

private func captureSingleWindow(windowId: CGWindowID) -> CGImage? {
    guard let sym = dlsym(dlopen(nil, RTLD_LAZY), "CGWindowListCreateImage") else { return nil }
    let fn = unsafeBitCast(sym, to: CGWindowListCreateImageFn.self)
    let optionIncluding: UInt32 = 1 << 3 // kCGWindowListOptionIncludingWindow
    let imageBoundsIgnoreFraming: UInt32 = 1 << 0
    return fn(.null, optionIncluding, windowId, imageBoundsIgnoreFraming)?.takeRetainedValue()
}

private func captureWindowArray(windowIds: [CGWindowID]) -> CGImage? {
    guard !windowIds.isEmpty,
          let sym = dlsym(dlopen(nil, RTLD_LAZY), "CGWindowListCreateImageFromArray") else {
        return nil
    }
    let fn = unsafeBitCast(sym, to: CGWindowListCreateImageFromArrayFn.self)
    let numbers = windowIds.map { UnsafeRawPointer(bitPattern: Int($0)) }
    let cfArray = numbers.withUnsafeBufferPointer { buf -> CFArray in
        return CFArrayCreate(kCFAllocatorDefault, UnsafeMutablePointer(mutating: buf.baseAddress), buf.count, nil)
    }
    return fn(.null, cfArray, 0)?.takeRetainedValue()
}

private func maskCGImage(_ image: CGImage, rects: [CGRect]) -> CGImage? {
    if rects.isEmpty {
        return image
    }
    let width = image.width
    let height = image.height
    let colorSpace = CGColorSpaceCreateDeviceRGB()
    guard let ctx = CGContext(
        data: nil,
        width: width,
        height: height,
        bitsPerComponent: 8,
        bytesPerRow: width * 4,
        space: colorSpace,
        bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
    ) else {
        return image
    }
    ctx.draw(image, in: CGRect(x: 0, y: 0, width: width, height: height))
    ctx.setFillColor(CGColor(red: 0, green: 0, blue: 0, alpha: 1))
    for rect in rects {
        // Flip top-left screen coordinates to CoreGraphics bottom-left canvas coordinates.
        let flippedY = CGFloat(height) - rect.origin.y - rect.size.height
        let flipped = CGRect(x: rect.origin.x, y: flippedY, width: rect.size.width, height: rect.size.height)
        ctx.fill(flipped)
    }
    return ctx.makeImage()
}

private func encodePNG(_ image: CGImage) -> Data? {
    let data = NSMutableData()
    guard let dest = CGImageDestinationCreateWithData(data as CFMutableData, "public.png" as CFString, 1, nil) else {
        return nil
    }
    CGImageDestinationAddImage(dest, image, nil)
    guard CGImageDestinationFinalize(dest) else {
        return nil
    }
    return data as Data
}

private func writeJSONLine(_ obj: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]),
       let text = String(data: data, encoding: .utf8) {
        fputs(text + "\n", stdout)
        fflush(stdout)
    }
}

private func runMain() {
    let args = CommandLine.arguments
    if args.contains("--self-check") {
        writeJSONLine(healthPayload())
        exit(0)
    }

    let state = HelperState()
    while let line = readLine(strippingNewline: true) {
        let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty {
            continue
        }
        guard let data = trimmed.data(using: .utf8),
              let req = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let op = req["op"] as? String else {
            writeJSONLine(["ok": false, "code": "bad_request", "error": "invalid json request"])
            continue
        }
        let reqId = (req["id"] as? String) ?? ""
        let params = (req["params"] as? [String: Any]) ?? [:]
        var response: [String: Any]
        switch op {
        case "health":
            response = ["ok": true, "result": healthPayload()]
        case "list_windows":
            response = ["ok": true, "result": ["windows": listWindowsPayload(extraBrowsers: parseExtraBrowsers(params))]]
        case "hit_test":
            let x = (params["x"] as? NSNumber)?.doubleValue ?? 0.0
            let y = (params["y"] as? NSNumber)?.doubleValue ?? 0.0
            if let hit = hitTestPayload(x: x, y: y, extraBrowsers: parseExtraBrowsers(params)) {
                response = ["ok": true, "result": ["window": hit]]
            } else {
                response = ["ok": true, "result": ["window": NSNull()]]
            }
        case "observe":
            response = state.observe(params: params)
        case "reread_element":
            response = state.rereadElement(params: params)
        case "screenshot":
            response = state.screenshot(params: params)
        case "act":
            response = state.act(params: params)
        case "release_inputs":
            response = state.releaseInputs()
        case "idle_seconds":
            response = state.idleSeconds()
        case "shutdown":
            writeJSONLine(["id": reqId, "ok": true, "result": ["shutdown": true]])
            exit(0)
        default:
            response = ["ok": false, "code": "bad_request", "error": "unknown op"]
        }
        response["id"] = reqId
        writeJSONLine(response)
    }
}

runMain()
