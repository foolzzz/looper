import AppKit
import ApplicationServices
import CommonCrypto
import CoreGraphics
import Darwin
import Foundation
import ImageIO

// Native macOS AX/CG helper for the Looper Mode C resident desktop service.
//
// Safety invariants:
// - Permission checks use silent AXIsProcessTrusted() (no interactive prompt option)
//   and CGPreflightScreenCaptureAccess() (preflight only, never interactive request).
// - Built-in browser and sensitive/credential/IDE bundle IDs are excluded from AX observe
//   and masked/excluded on screenshot.
// - AXSecureTextField values are NEVER returned raw; they are reported as "[redacted]"
//   alongside a non-reversible SHA-256 value_hash and value_length for state-change checks,
//   and their bounds are masked in screenshots (with origin + Retina backing scale transform).
// - Actions prefer non-focus-stealing AX delivery; press NEVER calls kAXPressAction for
//   navigation keys; foreground fallback hit-tests coordinates against live z-order windows
//   before posting any CGEvent.

private let rtldDefault = UnsafeMutableRawPointer(bitPattern: -2)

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

private let builtinForbiddenBundles: Set<String> = [
    "com.apple.keychainaccess",
    "com.apple.passwords",
    "com.apple.systempreferences",
    "com.apple.systemsettings",
    "com.1password.1password",
    "com.agilebits.onepassword7",
    "com.bitwarden.desktop",
    "com.apple.terminal",
    "com.googlecode.iterm2",
    "com.microsoft.vscode",
    "com.apple.dt.xcode",
    "com.todesktop.230313mzl4w4u92",
    "com.jetbrains.intellij",
    "com.jetbrains.pycharm",
    "dev.zed.zed",
]

private let builtinForbiddenPrefixes: [String] = [
    "com.jetbrains.",
]

private let safeNavigationKeys: Set<String> = [
    "Tab",
    "Escape",
    "ArrowUp",
    "ArrowDown",
    "ArrowLeft",
    "ArrowRight",
    "PageUp",
    "PageDown",
]

private let keyCodeByName: [String: CGKeyCode] = [
    "Return": 36,
    "Enter": 36,
    "Tab": 48,
    "Space": 49,
    "Escape": 53,
    "PageUp": 116,
    "PageDown": 121,
    "ArrowLeft": 123,
    "ArrowRight": 124,
    "ArrowDown": 125,
    "ArrowUp": 126,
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

private typealias AXUIElementGetWindowFn = @convention(c) (
    AXUIElement,
    UnsafeMutablePointer<CGWindowID>
) -> AXError

private func sha256Hex(_ input: String) -> String {
    let data = Data(input.utf8)
    var digest = [UInt8](repeating: 0, count: Int(CC_SHA256_DIGEST_LENGTH))
    data.withUnsafeBytes { ptr in
        _ = CC_SHA256(ptr.baseAddress, CC_LONG(data.count), &digest)
    }
    return digest.map { String(format: "%02x", $0) }.joined()
}

private func isBrowserBundle(_ bundleId: String, extra: Set<String> = []) -> Bool {
    let norm = bundleId.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    return !norm.isEmpty && (builtinBrowserBundles.contains(norm) || extra.contains(norm))
}

private func isForbiddenBundle(_ bundleId: String, extra: Set<String> = []) -> Bool {
    let norm = bundleId.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if norm.isEmpty { return false }
    if builtinForbiddenBundles.contains(norm) || extra.contains(norm) { return true }
    return builtinForbiddenPrefixes.contains { norm.hasPrefix($0) }
}

private func parseBundleSet(_ params: [String: Any], key: String) -> Set<String> {
    guard let list = params[key] as? [String] else {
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

private func requestPermissionsPayload() -> [String: Any] {
    let promptKey = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
    let axOptions = [promptKey: true] as CFDictionary
    let axTrusted = AXIsProcessTrustedWithOptions(axOptions)
    let screenTrusted = CGRequestScreenCaptureAccess()
    let selfBundle = Bundle.main.bundleIdentifier ?? "com.looper.desktop"
    return [
        "ok": true,
        "prompted": true,
        "status": (axTrusted && screenTrusted) ? "ok" : "permissions_missing",
        "platform": "darwin",
        "accessibility_trusted": axTrusted,
        "screen_recording_trusted": screenTrusted,
        "pid": Int(ProcessInfo.processInfo.processIdentifier),
        "bundle_id": selfBundle,
    ]
}

private func listWindowsPayload(extraBrowsers: Set<String>, extraForbidden: Set<String> = []) -> [[String: Any]] {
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
        let isForbid = isForbiddenBundle(bundleId, extra: extraForbidden)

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
            "title": (isBrowser || isForbid) ? "" : title,
            "bounds": boundsDict,
            "layer": layer,
            "is_browser": isBrowser,
            "is_forbidden": isForbid,
        ])
    }
    return results
}

private func hitTestPayload(x: Double, y: Double, extraBrowsers: Set<String>, extraForbidden: Set<String> = []) -> [String: Any]? {
    for win in listWindowsPayload(extraBrowsers: extraBrowsers, extraForbidden: extraForbidden) {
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

private func axCopyInt(_ element: AXUIElement, _ attribute: String) -> Int? {
    var value: CFTypeRef?
    let err = AXUIElementCopyAttributeValue(element, attribute as CFString, &value)
    guard err == .success, let n = value as? NSNumber else { return nil }
    return n.intValue
}

private func axCopyBool(_ element: AXUIElement, _ attribute: String, defaultValue: Bool) -> Bool {
    var value: CFTypeRef?
    let err = AXUIElementCopyAttributeValue(element, attribute as CFString, &value)
    guard err == .success, let n = value as? NSNumber else { return defaultValue }
    return n.boolValue
}

private func axCopyElement(_ element: AXUIElement, _ attribute: String) -> AXUIElement? {
    var value: CFTypeRef?
    let err = AXUIElementCopyAttributeValue(element, attribute as CFString, &value)
    guard err == .success, let v = value, CFGetTypeID(v) == AXUIElementGetTypeID() else {
        return nil
    }
    return (v as! AXUIElement)
}

private func isPidBlocked(_ pid: Int32, extraBrowsers: Set<String>, extraForbidden: Set<String>) -> [String: Any]? {
    guard pid > 0 else {
        return ["ok": false, "code": "bad_request", "error": "invalid target pid"]
    }
    if let bid = NSRunningApplication(processIdentifier: pid)?.bundleIdentifier {
        if isBrowserBundle(bid, extra: extraBrowsers) {
            return ["ok": false, "code": "browser_app", "error": "browser windows are excluded"]
        }
        if isForbiddenBundle(bid, extra: extraForbidden) {
            return ["ok": false, "code": "forbidden", "error": "forbidden application"]
        }
    }
    return nil
}

private func postKeyToPid(pid: Int32, keyCode: CGKeyCode) -> Bool {
    guard pid > 0,
          let down = CGEvent(keyboardEventSource: nil, virtualKey: keyCode, keyDown: true),
          let up = CGEvent(keyboardEventSource: nil, virtualKey: keyCode, keyDown: false) else {
        return false
    }
    down.postToPid(pid)
    up.postToPid(pid)
    return true
}

private func postUnicodeTextToPid(pid: Int32, text: String) -> Bool {
    guard pid > 0, !text.isEmpty else { return false }
    let utf16 = Array(text.utf16)
    let chunkSize = 16
    var offset = 0
    while offset < utf16.count {
        let end = min(offset + chunkSize, utf16.count)
        var slice = Array(utf16[offset..<end])
        guard let down = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: true),
              let up = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: false) else {
            return false
        }
        down.keyboardSetUnicodeString(stringLength: slice.count, unicodeString: &slice)
        up.keyboardSetUnicodeString(stringLength: slice.count, unicodeString: &slice)
        down.postToPid(pid)
        up.postToPid(pid)
        offset = end
    }
    return true
}

private func axCopyBounds(_ element: AXUIElement) -> [String: Double]? {
    var posVal: CFTypeRef?
    var sizeVal: CFTypeRef?
    guard
        AXUIElementCopyAttributeValue(element, kAXPositionAttribute as CFString, &posVal) == .success,
        AXUIElementCopyAttributeValue(element, kAXSizeAttribute as CFString, &sizeVal) == .success,
        let posRef = posVal,
        let sizeRef = sizeVal,
        CFGetTypeID(posRef) == AXValueGetTypeID(),
        CFGetTypeID(sizeRef) == AXValueGetTypeID()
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

private func axWindowId(_ element: AXUIElement) -> CGWindowID? {
    guard let sym = dlsym(rtldDefault, "_AXUIElementGetWindow") else { return nil }
    let fn = unsafeBitCast(sym, to: AXUIElementGetWindowFn.self)
    var wid: CGWindowID = 0
    if fn(element, &wid) == .success && wid > 0 {
        return wid
    }
    return nil
}

private func boundsRoughlyMatch(_ a: [String: Double]?, _ b: [String: Double]?) -> Bool {
    guard let a = a, let b = b else { return false }
    let tol = 4.0
    return abs((a["x"] ?? 0) - (b["x"] ?? 0)) <= tol
        && abs((a["y"] ?? 0) - (b["y"] ?? 0)) <= tol
        && abs((a["width"] ?? 0) - (b["width"] ?? 0)) <= tol
        && abs((a["height"] ?? 0) - (b["height"] ?? 0)) <= tol
}

private func serializeAXElement(_ element: AXUIElement, ref: String) -> [String: Any] {
    let role = axCopyString(element, kAXRoleAttribute)
    let subrole = axCopyString(element, kAXSubroleAttribute)
    let title = axCopyString(element, kAXTitleAttribute)
    let desc = axCopyString(element, kAXDescriptionAttribute)
    let enabled = axCopyBool(element, kAXEnabledAttribute, defaultValue: true)
    let isSecure = (role == "AXSecureTextField" || subrole == "AXSecureTextField")

    var item: [String: Any] = [
        "ref": ref,
        "role": role.isEmpty ? "AXUnknown" : role,
        "title": title,
        "description": desc,
        "is_secure": isSecure,
        "enabled": enabled,
    ]
    if isSecure {
        // Never expose raw value of AXSecureTextField; emit non-reversible SHA-256 + length for no_effect checks.
        let charCount = axCopyInt(element, kAXNumberOfCharactersAttribute)
        let rawVal = axCopyString(element, kAXValueAttribute)
        item["value"] = "[redacted]"
        item["value_length"] = charCount ?? rawVal.count
        item["value_hash"] = rawVal.isEmpty ? "" : sha256Hex(rawVal)
    } else {
        item["value"] = axCopyString(element, kAXValueAttribute)
    }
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
        let extraBrowsers = parseBundleSet(params, key: "extra_browser_bundle_ids")
        let extraForbidden = parseBundleSet(params, key: "extra_forbidden_bundle_ids")
        let requestedBundle = (params["bundle_id"] as? String) ?? ""
        if isBrowserBundle(requestedBundle, extra: extraBrowsers) {
            return ["ok": false, "code": "browser_app", "error": "browser windows are excluded"]
        }
        if isForbiddenBundle(requestedBundle, extra: extraForbidden) {
            return ["ok": false, "code": "forbidden", "error": "forbidden application"]
        }
        let requestedWindowId = (params["window_id"] as? NSNumber)?.intValue
        var targetPid = (params["pid"] as? NSNumber)?.int32Value ?? 0
        var resolvedBundle = requestedBundle
        var resolvedWindowId = requestedWindowId ?? 0
        var resolvedTitle = ""
        var resolvedBounds: [String: Double]? = nil

        for win in listWindowsPayload(extraBrowsers: extraBrowsers, extraForbidden: extraForbidden) {
            let bid = (win["bundle_id"] as? String) ?? ""
            let wid = (win["window_id"] as? Int) ?? 0
            if let wantWid = requestedWindowId, wid != wantWid {
                continue
            }
            if !requestedBundle.isEmpty && bid.lowercased() != requestedBundle.lowercased() {
                continue
            }
            if targetPid > 0 && Int32((win["pid"] as? Int) ?? 0) != targetPid {
                continue
            }
            if isBrowserBundle(bid, extra: extraBrowsers) {
                return ["ok": false, "code": "browser_app", "error": "browser windows are excluded"]
            }
            if isForbiddenBundle(bid, extra: extraForbidden) {
                return ["ok": false, "code": "forbidden", "error": "forbidden application"]
            }
            targetPid = Int32((win["pid"] as? Int) ?? 0)
            resolvedBundle = bid
            resolvedWindowId = wid
            resolvedTitle = (win["title"] as? String) ?? ""
            resolvedBounds = win["bounds"] as? [String: Double]
            break
        }

        guard targetPid > 0 else {
            return ["ok": false, "code": "no_effect", "error": "target application window not found"]
        }
        if let appBundle = NSRunningApplication(processIdentifier: targetPid)?.bundleIdentifier {
            if isBrowserBundle(appBundle, extra: extraBrowsers) {
                return ["ok": false, "code": "browser_app", "error": "browser windows are excluded"]
            }
            if isForbiddenBundle(appBundle, extra: extraForbidden) {
                return ["ok": false, "code": "forbidden", "error": "forbidden application"]
            }
            if resolvedBundle.isEmpty {
                resolvedBundle = appBundle
            }
        }

        let maxDepth = min(max((params["max_depth"] as? NSNumber)?.intValue ?? 6, 1), 12)
        let maxNodes = min(max((params["max_nodes"] as? NSNumber)?.intValue ?? 200, 1), 500)

        let appEl = AXUIElementCreateApplication(targetPid)
        var windowsRef: CFTypeRef?
        var rootEl: AXUIElement? = nil
        if AXUIElementCopyAttributeValue(appEl, kAXWindowsAttribute as CFString, &windowsRef) == .success,
           let axWindows = windowsRef as? [AXUIElement] {
            if let wantWid = requestedWindowId {
                for candidate in axWindows {
                    if let cid = axWindowId(candidate), Int(cid) == wantWid {
                        rootEl = candidate
                        break
                    }
                }
                if rootEl == nil, let bounds = resolvedBounds {
                    for candidate in axWindows {
                        if boundsRoughlyMatch(axCopyBounds(candidate), bounds) {
                            rootEl = candidate
                            break
                        }
                    }
                }
                if rootEl == nil {
                    return ["ok": false, "code": "no_effect", "error": "requested window_id not found in AX tree"]
                }
            } else {
                rootEl = axWindows.first
            }
        }
        let chosenRoot = rootEl ?? appEl
        if resolvedTitle.isEmpty {
            resolvedTitle = axCopyString(chosenRoot, kAXTitleAttribute)
        }

        // Clear prior cached refs for this pid/window before repopulating.
        let prefix = "\(targetPid):\(resolvedWindowId):"
        elementCache = elementCache.filter { !$0.key.hasPrefix(prefix) }

        var serialized: [[String: Any]] = []
        var queue: [(AXUIElement, Int)] = [(chosenRoot, 0)]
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

    func getAppState(params: [String: Any]) -> [String: Any] {
        guard AXIsProcessTrusted() else {
            return ["ok": false, "code": "desktop_unavailable", "error": "accessibility permission not granted"]
        }
        let extraBrowsers = parseBundleSet(params, key: "extra_browser_bundle_ids")
        let extraForbidden = parseBundleSet(params, key: "extra_forbidden_bundle_ids")
        let requestedBundle = (params["bundle_id"] as? String) ?? ""
        if isBrowserBundle(requestedBundle, extra: extraBrowsers) {
            return ["ok": false, "code": "browser_app", "error": "browser windows are excluded"]
        }
        if isForbiddenBundle(requestedBundle, extra: extraForbidden) {
            return ["ok": false, "code": "forbidden", "error": "forbidden application"]
        }

        let obsResp = observe(params: params)
        guard (obsResp["ok"] as? Bool) == true,
              var obsResult = obsResp["result"] as? [String: Any] else {
            return obsResp
        }

        let targetPid = Int32((obsResult["pid"] as? Int) ?? 0)
        let resolvedBundle = (obsResult["bundle_id"] as? String) ?? requestedBundle
        let appWindows = listWindowsPayload(extraBrowsers: extraBrowsers, extraForbidden: extraForbidden).filter {
            Int32(($0["pid"] as? Int) ?? 0) == targetPid
                || (!resolvedBundle.isEmpty && (($0["bundle_id"] as? String) ?? "").lowercased() == resolvedBundle.lowercased())
        }

        let appEl = AXUIElementCreateApplication(targetPid)
        var focusedElementPayload: Any = NSNull()
        if let focusedEl = axCopyElement(appEl, kAXFocusedUIElementAttribute) {
            focusedElementPayload = serializeAXElement(focusedEl, ref: "focused")
        }

        var menuItems: [String] = []
        if let menuBar = axCopyElement(appEl, kAXMenuBarAttribute) {
            var childrenRef: CFTypeRef?
            if AXUIElementCopyAttributeValue(menuBar, kAXChildrenAttribute as CFString, &childrenRef) == .success,
               let children = childrenRef as? [AXUIElement] {
                for child in children.prefix(20) {
                    let title = axCopyString(child, kAXTitleAttribute)
                    if !title.isEmpty {
                        menuItems.append(title)
                    }
                }
            }
        }

        obsResult["windows"] = appWindows
        obsResult["focused_element"] = focusedElementPayload
        obsResult["menu_bar"] = menuItems
        obsResult["frontmost_bundle_id"] = NSWorkspace.shared.frontmostApplication?.bundleIdentifier ?? ""
        return ["ok": true, "result": obsResult]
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

    private func verifyForegroundHit(
        x: Double,
        y: Double,
        expectedWindowId: Int,
        extraBrowsers: Set<String>,
        extraForbidden: Set<String>
    ) -> [String: Any]? {
        guard let hit = hitTestPayload(x: x, y: y, extraBrowsers: extraBrowsers, extraForbidden: extraForbidden) else {
            return ["ok": false, "code": "forbidden", "error": "no window at target coordinates"]
        }
        let bid = (hit["bundle_id"] as? String) ?? ""
        if isBrowserBundle(bid, extra: extraBrowsers) || ((hit["is_browser"] as? Bool) ?? false) {
            return ["ok": false, "code": "browser_app", "error": "target occluded by browser window"]
        }
        if isForbiddenBundle(bid, extra: extraForbidden) || ((hit["is_forbidden"] as? Bool) ?? false) {
            return ["ok": false, "code": "forbidden", "error": "target occluded by forbidden application"]
        }
        if expectedWindowId > 0 && ((hit["window_id"] as? Int) ?? -1) != expectedWindowId {
            return ["ok": false, "code": "forbidden", "error": "target occluded by another window"]
        }
        return nil
    }

    private func verifyForegroundKeyboardTarget(
        expectedPid: Int32,
        extraBrowsers: Set<String>,
        extraForbidden: Set<String>
    ) -> [String: Any]? {
        guard let frontmost = NSWorkspace.shared.frontmostApplication else {
            return ["ok": false, "code": "forbidden", "error": "no frontmost application"]
        }
        let bid = frontmost.bundleIdentifier ?? ""
        if isBrowserBundle(bid, extra: extraBrowsers) {
            return ["ok": false, "code": "browser_app", "error": "frontmost application is a browser"]
        }
        if isForbiddenBundle(bid, extra: extraForbidden) {
            return ["ok": false, "code": "forbidden", "error": "frontmost application is forbidden"]
        }
        if expectedPid > 0 && frontmost.processIdentifier != expectedPid {
            return ["ok": false, "code": "forbidden", "error": "frontmost application does not match target pid"]
        }
        return nil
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
        let extraBrowsers = parseBundleSet(params, key: "extra_browser_bundle_ids")
        let extraForbidden = parseBundleSet(params, key: "extra_forbidden_bundle_ids")

        if action == "coordinate_click" {
            guard allowForeground else {
                return ["ok": true, "result": ["ok": false, "requires_foreground": true]]
            }
            guard let x = (params["x"] as? NSNumber)?.doubleValue,
                  let y = (params["y"] as? NSNumber)?.doubleValue else {
                return ["ok": false, "code": "bad_request", "error": "coordinates required"]
            }
            if let denied = verifyForegroundHit(
                x: x,
                y: y,
                expectedWindowId: windowId,
                extraBrowsers: extraBrowsers,
                extraForbidden: extraForbidden
            ) {
                return denied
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

        if action == "click" {
            let err = AXUIElementPerformAction(element, kAXPressAction as CFString)
            if err == .success {
                return ["ok": true, "result": ["ok": true, "changed": true, "delivery_path": "ax"]]
            }
            let confirmErr = AXUIElementPerformAction(element, kAXConfirmAction as CFString)
            if confirmErr == .success {
                return ["ok": true, "result": ["ok": true, "changed": true, "delivery_path": "ax"]]
            }
            if !allowForeground {
                return ["ok": true, "result": ["ok": false, "requires_foreground": true]]
            }
            if let bounds = axCopyBounds(element) {
                let cx = (bounds["x"] ?? 0) + (bounds["width"] ?? 0) / 2.0
                let cy = (bounds["y"] ?? 0) + (bounds["height"] ?? 0) / 2.0
                if let denied = verifyForegroundHit(
                    x: cx,
                    y: cy,
                    expectedWindowId: windowId,
                    extraBrowsers: extraBrowsers,
                    extraForbidden: extraForbidden
                ) {
                    return denied
                }
                let pt = CGPoint(x: cx, y: cy)
                if let down = CGEvent(mouseEventSource: nil, mouseType: .leftMouseDown, mouseCursorPosition: pt, mouseButton: .left),
                   let up = CGEvent(mouseEventSource: nil, mouseType: .leftMouseUp, mouseCursorPosition: pt, mouseButton: .left) {
                    down.post(tap: .cghidEventTap)
                    up.post(tap: .cghidEventTap)
                    return ["ok": true, "result": ["ok": true, "changed": true, "delivery_path": "foreground_confirmed"]]
                }
            }
            return ["ok": true, "result": ["ok": false, "changed": false]]
        }

        if action == "press" {
            let key = (params["key"] as? String) ?? ""
            guard let keyCode = keyCodeByName[key] else {
                return ["ok": false, "code": "bad_request", "error": "unsupported key"]
            }
            // NEVER invoke kAXPressAction for navigation keys (Tab, Escape, Arrows, PageUp/Down).
            if safeNavigationKeys.contains(key) {
                if !allowForeground {
                    if let denied = isPidBlocked(pid, extraBrowsers: extraBrowsers, extraForbidden: extraForbidden) {
                        return denied
                    }
                    if postKeyToPid(pid: pid, keyCode: keyCode) {
                        return ["ok": true, "result": ["ok": true, "changed": true, "delivery_path": "post_to_pid"]]
                    }
                    return ["ok": true, "result": ["ok": false, "requires_foreground": true]]
                }
                if let denied = verifyForegroundKeyboardTarget(
                    expectedPid: pid,
                    extraBrowsers: extraBrowsers,
                    extraForbidden: extraForbidden
                ) {
                    return denied
                }
                if let down = CGEvent(keyboardEventSource: nil, virtualKey: keyCode, keyDown: true),
                   let up = CGEvent(keyboardEventSource: nil, virtualKey: keyCode, keyDown: false) {
                    down.post(tap: .cghidEventTap)
                    up.post(tap: .cghidEventTap)
                    return ["ok": true, "result": ["ok": true, "changed": true, "delivery_path": "foreground_confirmed"]]
                }
                return ["ok": true, "result": ["ok": false, "changed": false]]
            }
            // Enter / Return / Space (already gated as ACTIVATE/SUBMIT confirmation by service.py).
            if !allowForeground {
                let err = AXUIElementPerformAction(element, kAXPressAction as CFString)
                if err == .success {
                    return ["ok": true, "result": ["ok": true, "changed": true, "delivery_path": "ax"]]
                }
                if let denied = isPidBlocked(pid, extraBrowsers: extraBrowsers, extraForbidden: extraForbidden) {
                    return denied
                }
                if postKeyToPid(pid: pid, keyCode: keyCode) {
                    return ["ok": true, "result": ["ok": true, "changed": true, "delivery_path": "post_to_pid"]]
                }
                return ["ok": true, "result": ["ok": false, "requires_foreground": true]]
            }
            if let denied = verifyForegroundKeyboardTarget(
                expectedPid: pid,
                extraBrowsers: extraBrowsers,
                extraForbidden: extraForbidden
            ) {
                return denied
            }
            if let down = CGEvent(keyboardEventSource: nil, virtualKey: keyCode, keyDown: true),
               let up = CGEvent(keyboardEventSource: nil, virtualKey: keyCode, keyDown: false) {
                down.post(tap: .cghidEventTap)
                up.post(tap: .cghidEventTap)
                return ["ok": true, "result": ["ok": true, "changed": true, "delivery_path": "foreground_confirmed"]]
            }
            return ["ok": true, "result": ["ok": false, "changed": false]]
        }

        if action == "type" {
            let text = (params["text"] as? String) ?? ""
            let err = AXUIElementSetAttributeValue(element, kAXValueAttribute as CFString, text as CFTypeRef)
            if err == .success {
                return ["ok": true, "result": ["ok": true, "changed": true, "delivery_path": "ax"]]
            }
            if !allowForeground {
                if let denied = isPidBlocked(pid, extraBrowsers: extraBrowsers, extraForbidden: extraForbidden) {
                    return denied
                }
                if !text.isEmpty && postUnicodeTextToPid(pid: pid, text: text) {
                    return ["ok": true, "result": ["ok": true, "changed": true, "delivery_path": "post_to_pid"]]
                }
                return ["ok": true, "result": ["ok": false, "requires_foreground": true]]
            }
            if let denied = verifyForegroundKeyboardTarget(
                expectedPid: pid,
                extraBrowsers: extraBrowsers,
                extraForbidden: extraForbidden
            ) {
                return denied
            }
            if !text.isEmpty && postUnicodeTextToPid(pid: pid, text: text) {
                return ["ok": true, "result": ["ok": true, "changed": true, "delivery_path": "foreground_confirmed"]]
            }
            return ["ok": true, "result": ["ok": false, "changed": false]]
        }

        if action == "select" {
            let option = (params["option"] as? String) ?? ""
            let err = AXUIElementSetAttributeValue(element, kAXValueAttribute as CFString, option as CFTypeRef)
            if err == .success {
                return ["ok": true, "result": ["ok": true, "changed": true, "delivery_path": "ax"]]
            }
            let pressErr = AXUIElementPerformAction(element, kAXPressAction as CFString)
            if pressErr == .success {
                return ["ok": true, "result": ["ok": true, "changed": true, "delivery_path": "ax"]]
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
        let extraBrowsers = parseBundleSet(params, key: "extra_browser_bundle_ids")
        let extraForbidden = parseBundleSet(params, key: "extra_forbidden_bundle_ids")
        let windows = listWindowsPayload(extraBrowsers: extraBrowsers, extraForbidden: extraForbidden)

        var captured: CGImage?
        var captureBounds = CGDisplayBounds(CGMainDisplayID())
        if let wid = targetWindowId, wid > 0 {
            if excludeIds.contains(wid) {
                return ["ok": false, "code": "forbidden", "error": "target window is excluded"]
            }
            guard let win = windows.first(where: { UInt32(($0["window_id"] as? Int) ?? 0) == wid }) else {
                return ["ok": false, "code": "bad_request", "error": "window_not_found"]
            }
            let bid = (win["bundle_id"] as? String) ?? ""
            if isBrowserBundle(bid, extra: extraBrowsers) || ((win["is_browser"] as? Bool) ?? false) {
                return ["ok": false, "code": "browser_app", "error": "browser windows are excluded"]
            }
            if isForbiddenBundle(bid, extra: extraForbidden) || ((win["is_forbidden"] as? Bool) ?? false) {
                return ["ok": false, "code": "forbidden", "error": "forbidden application"]
            }
            if let b = win["bounds"] as? [String: Double] {
                captureBounds = CGRect(
                    x: b["x"] ?? 0.0,
                    y: b["y"] ?? 0.0,
                    width: max(b["width"] ?? 1.0, 1.0),
                    height: max(b["height"] ?? 1.0, 1.0)
                )
            }
            captured = captureSingleWindow(windowId: wid)
        } else {
            var includedIds: [CGWindowID] = []
            for win in windows {
                let wid = UInt32((win["window_id"] as? Int) ?? 0)
                let isBrowser = (win["is_browser"] as? Bool) ?? false
                let isForbid = (win["is_forbidden"] as? Bool) ?? false
                if wid > 0 && !isBrowser && !isForbid && !excludeIds.contains(wid) {
                    includedIds.append(wid)
                }
            }
            captured = captureWindowArray(windowIds: includedIds, bounds: captureBounds)
        }

        guard let image = captured else {
            return ["ok": false, "code": "desktop_unavailable", "error": "screen capture returned no image"]
        }
        let masked = maskCGImage(image, rects: maskRects, captureBounds: captureBounds) ?? image
        guard let pngData = encodePNG(masked) else {
            return ["ok": false, "code": "desktop_unavailable", "error": "png encoding failed"]
        }
        return [
            "ok": true,
            "result": [
                "png_base64": pngData.base64EncodedString(),
                "width": masked.width,
                "height": masked.height,
                "capture_bounds": [
                    "x": Double(captureBounds.origin.x),
                    "y": Double(captureBounds.origin.y),
                    "width": Double(captureBounds.size.width),
                    "height": Double(captureBounds.size.height),
                ],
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
    guard let sym = dlsym(rtldDefault, "CGWindowListCreateImage") else { return nil }
    let fn = unsafeBitCast(sym, to: CGWindowListCreateImageFn.self)
    let optionIncluding: UInt32 = 1 << 3 // kCGWindowListOptionIncludingWindow
    let imageBoundsIgnoreFraming: UInt32 = 1 << 0
    return fn(.null, optionIncluding, windowId, imageBoundsIgnoreFraming)?.takeRetainedValue()
}

private func captureWindowArray(windowIds: [CGWindowID], bounds: CGRect) -> CGImage? {
    guard !windowIds.isEmpty,
          let sym = dlsym(rtldDefault, "CGWindowListCreateImageFromArray") else {
        return nil
    }
    let fn = unsafeBitCast(sym, to: CGWindowListCreateImageFromArrayFn.self)
    let numbers = windowIds.map { UnsafeRawPointer(bitPattern: Int($0)) }
    let cfArray = numbers.withUnsafeBufferPointer { buf -> CFArray in
        return CFArrayCreate(kCFAllocatorDefault, UnsafeMutablePointer(mutating: buf.baseAddress), buf.count, nil)
    }
    return fn(bounds, cfArray, 0)?.takeRetainedValue()
}

private func maskCGImage(_ image: CGImage, rects: [CGRect], captureBounds: CGRect) -> CGImage? {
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
    let scaleX = captureBounds.size.width > 0 ? CGFloat(width) / captureBounds.size.width : 1.0
    let scaleY = captureBounds.size.height > 0 ? CGFloat(height) / captureBounds.size.height : 1.0
    for rect in rects {
        let localX = (rect.origin.x - captureBounds.origin.x) * scaleX
        let localY = (rect.origin.y - captureBounds.origin.y) * scaleY
        let localW = rect.size.width * scaleX
        let localH = rect.size.height * scaleY
        let flippedY = CGFloat(height) - localY - localH
        ctx.fill(CGRect(x: localX, y: flippedY, width: localW, height: localH))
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

// MARK: - Native Mode C UDS Server, Machine Lease, and Policy Engine

private let rpcProtocolVersion: UInt16 = 1
private let rpcMagicBytes: [UInt8] = [0x4C, 0x50, 0x43, 0x55] // "LPCU"
private let rpcMaxFrameBytes: Int = 4 * 1024 * 1024
private let rpcStatusOK: UInt16 = 0
private let rpcStatusVersion: UInt16 = 1
private let rpcStatusPeer: UInt16 = 2
private let activeIndicatorText = "正在使用你的桌面"
private let redactedValueText = "[redacted]"
private let leaseFilename = "machine.lease"
private let servicePidFilename = "service.pid"
private let serviceLockFilename = "service.lock"
private let defaultIdleTimeoutS: Double = 1800.0
private let defaultLeaseTTLS: Double = 1800.0
private let defaultPendingOpenLeaseTTLS: Double = 30.0
private let defaultCapabilityTTLS: Double = 60.0
private let defaultObservationTTLS: Double = 120.0
private let defaultConfirmationTTLS: Double = 120.0
private let defaultRetentionDays: Int = 7
private let defaultMaxAuditBytes: Int64 = 2 * 1024 * 1024 * 1024

private let rpcAllowedKinds: Set<String> = [
    "session.open", "observe", "act", "screenshot", "grant", "revoke", "stop", "health", "request_permissions",
]

private let rpcRequestKeys: Set<String> = [
    "v", "kind", "nonce", "body", "session_id", "capability",
]

private let rpcClaimKeys: Set<String> = [
    "approved",
    "caller_gid",
    "caller_pid",
    "caller_uid",
    "identity",
    "peer_gid",
    "peer_pid",
    "peer_uid",
    "purpose",
    "sensitive",
]

private let activateRoles: Set<String> = [
    "AXButton",
    "AXMenuItem",
    "AXCheckBox",
    "AXPopUpButton",
    "AXRadioButton",
    "AXMenuButton",
    "AXDisclosureTriangle",
    "AXSwitch",
    "AXTab",
    "AXLink",
    "AXSegmentedControl",
    "AXIncrementor",
]

private let inputRoles: Set<String> = [
    "AXTextField",
    "AXTextArea",
    "AXSearchField",
    "AXComboBox",
    "AXSecureTextField",
]

private let secureRoles: Set<String> = [
    "AXSecureTextField",
]

private let allowedPressKeys: Set<String> = safeNavigationKeys.union(["Enter", "Return", "Space"])

private let blockedKeyCombos: Set<Set<String>> = [
    ["cmd", "q"],
    ["ctrl", "cmd", "q"],
    ["cmd", "alt", "esc"],
    ["cmd", "shift", "q"],
    ["cmd", "alt", "shift", "q"],
    ["alt", "f4"],
    ["ctrl", "alt", "delete"],
    ["cmd", "ctrl", "eject"],
    ["cmd", "alt", "eject"],
    ["cmd", "ctrl", "power"],
]

private let keyAliases: [String: String] = [
    "cmd": "cmd", "command": "cmd", "meta": "cmd", "super": "cmd", "win": "cmd", "windows": "cmd",
    "ctrl": "ctrl", "control": "ctrl", "ctl": "ctrl",
    "alt": "alt", "option": "alt", "opt": "alt",
    "shift": "shift",
    "esc": "esc", "escape": "esc",
    "del": "delete", "delete": "delete",
]

private func asBool(_ val: Any?) -> Bool? {
    guard let num = val as? NSNumber else { return nil }
    if CFGetTypeID(num) == CFBooleanGetTypeID() {
        return num.boolValue
    }
    return nil
}

private func asInt(_ val: Any?) -> Int? {
    guard let num = val as? NSNumber else { return nil }
    if CFGetTypeID(num) == CFBooleanGetTypeID() {
        return nil
    }
    let d = num.doubleValue
    if !d.isFinite || d != floor(d) {
        return nil
    }
    return num.intValue
}

private func asDouble(_ val: Any?) -> Double? {
    guard let num = val as? NSNumber else { return nil }
    if CFGetTypeID(num) == CFBooleanGetTypeID() {
        return nil
    }
    let d = num.doubleValue
    return d.isFinite ? d : nil
}

private func randomURLSafeToken(byteCount: Int = 32) -> String {
    var bytes = [UInt8](repeating: 0, count: byteCount)
    arc4random_buf(&bytes, byteCount)
    let b64 = Data(bytes).base64EncodedString()
    return b64
        .replacingOccurrences(of: "+", with: "-")
        .replacingOccurrences(of: "/", with: "_")
        .replacingOccurrences(of: "=", with: "")
}

private func randomHexId(byteCount: Int = 16) -> String {
    var bytes = [UInt8](repeating: 0, count: byteCount)
    arc4random_buf(&bytes, byteCount)
    return bytes.map { String(format: "%02x", $0) }.joined()
}

private func constantTimeEqual(_ a: String, _ b: String) -> Bool {
    let ab = Array(a.utf8)
    let bb = Array(b.utf8)
    guard ab.count == bb.count else { return false }
    var diff: UInt8 = 0
    for i in 0..<ab.count {
        diff |= ab[i] ^ bb[i]
    }
    return diff == 0
}

private func isValidSessionId(_ s: String) -> Bool {
    guard !s.isEmpty && s.count <= 64 else { return false }
    for b in s.utf8 {
        let ok = (b >= 65 && b <= 90) || (b >= 97 && b <= 122) || (b >= 48 && b <= 57) || b == 95 || b == 45
        if !ok { return false }
    }
    return true
}

private func isValidToken(_ s: String) -> Bool {
    guard s.count >= 16 && s.count <= 128 else { return false }
    for b in s.utf8 {
        let ok = (b >= 65 && b <= 90) || (b >= 97 && b <= 122) || (b >= 48 && b <= 57) || b == 95 || b == 45
        if !ok { return false }
    }
    return true
}

private func normalizeBundleId(_ raw: String?) -> String {
    return (raw ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
}

private func tokenizeKeyCombo(_ raw: String) -> [String] {
    var text = raw
    text = text.replacingOccurrences(of: "\u{2318}", with: " cmd ")
    text = text.replacingOccurrences(of: "\u{2325}", with: " alt ")
    text = text.replacingOccurrences(of: "\u{2303}", with: " ctrl ")
    text = text.replacingOccurrences(of: "\u{21e7}", with: " shift ")
    text = text.replacingOccurrences(of: "\u{238b}", with: " esc ")
    let seps = CharacterSet(charactersIn: "+-, \t\r\n")
    let parts = text.lowercased().components(separatedBy: seps).filter { !$0.isEmpty }
    return parts.map { keyAliases[$0] ?? $0 }
}

private func isBlockedKeyCombo(_ raw: Any?) -> Bool {
    guard let val = raw else { return false }
    var tokens: [String] = []
    if let s = val as? String {
        tokens = tokenizeKeyCombo(s)
    } else if let list = val as? [Any] {
        for item in list {
            guard let s = item as? String else { return true }
            tokens.append(contentsOf: tokenizeKeyCombo(s))
        }
    } else {
        return true
    }
    if tokens.isEmpty { return false }
    return blockedKeyCombos.contains(Set(tokens))
}

private func classifyAxEffect(
    role: String?,
    action: String,
    subrole: String?,
    isSecure: Bool,
    key: String?,
    inForm: Bool
) -> String {
    let secure = isSecure || (role != nil && secureRoles.contains(role!)) || (subrole != nil && secureRoles.contains(subrole!))
    let act = action.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    if act == "coordinate_click" || act == "select" {
        return "activate"
    }
    if act == "press" {
        guard let k = key, allowedPressKeys.contains(k) else { return "activate" }
        if let r = role, activateRoles.contains(r) { return "activate" }
        if safeNavigationKeys.contains(k) { return "read" }
        if k == "Enter" || k == "Return" {
            return (inForm || (role != nil && inputRoles.contains(role!))) ? "submit" : "activate"
        }
        return "activate"
    }
    if secure { return "input" }
    if let r = role, activateRoles.contains(r) { return "activate" }
    if let r = role, inputRoles.contains(r) { return "input" }
    return "activate"
}

private func requiresOperatorConfirmation(
    effect: String,
    isSecure: Bool,
    allowForeground: Bool,
    coordinateFallback: Bool
) -> Bool {
    if effect == "activate" || effect == "submit" { return true }
    if isSecure || allowForeground || coordinateFallback { return true }
    return false
}

private func canonicalJSONString(_ obj: Any) -> String? {
    guard JSONSerialization.isValidJSONObject(obj),
          let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]),
          let text = String(data: data, encoding: .utf8) else {
        return nil
    }
    return text
}

private func ensureDir0700(_ path: String) throws {
    let fm = FileManager.default
    var isDir: ObjCBool = false
    if !fm.fileExists(atPath: path, isDirectory: &isDir) {
        try fm.createDirectory(atPath: path, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    }
    _ = Darwin.chmod(path, 0o700)
}

private func writeAllFD(_ fd: Int32, _ data: Data) -> Bool {
    return data.withUnsafeBytes { rawBuf -> Bool in
        guard let base = rawBuf.baseAddress else { return true }
        var written = 0
        while written < rawBuf.count {
            let n = Darwin.write(fd, base.advanced(by: written), rawBuf.count - written)
            if n < 0 {
                if errno == EINTR { continue }
                return false
            }
            if n == 0 { return false }
            written += n
        }
        return true
    }
}

private func isPidDead(_ pid: Int) -> Bool {
    if pid <= 0 { return false }
    if Darwin.kill(pid_t(pid), 0) == 0 { return false }
    return errno == ESRCH
}

private struct LeaseRecord {
    let sessionId: String
    let owner: String
    let pid: Int
    let token: String
    let acquiredAt: Double
    let expiresAt: Double
    let ttlS: Double

    func toPublicDict() -> [String: Any] {
        return [
            "session_id": sessionId,
            "owner": owner,
            "pid": pid,
            "acquired_at": acquiredAt,
            "expires_at": expiresAt,
            "ttl_s": ttlS,
        ]
    }

    func toStorageDict() -> [String: Any] {
        return [
            "session_id": sessionId,
            "owner": owner,
            "pid": pid,
            "token": token,
            "acquired_at": acquiredAt,
            "expires_at": expiresAt,
            "ttl_s": ttlS,
        ]
    }

    static func fromStorage(_ data: Data) -> LeaseRecord? {
        guard !data.isEmpty,
              let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let sid = obj["session_id"] as? String,
              isValidSessionId(sid),
              let owner = obj["owner"] as? String,
              let pid = asInt(obj["pid"]),
              let token = obj["token"] as? String,
              !token.isEmpty,
              let acquiredAt = asDouble(obj["acquired_at"]),
              let expiresAt = asDouble(obj["expires_at"]),
              let ttlS = asDouble(obj["ttl_s"]) else {
            return nil
        }
        return LeaseRecord(
            sessionId: sid,
            owner: owner,
            pid: pid,
            token: token,
            acquiredAt: acquiredAt,
            expiresAt: expiresAt,
            ttlS: ttlS
        )
    }
}

@_silgen_name("flock")
private func posixFlock(_ fd: Int32, _ operation: Int32) -> Int32

private enum LeaseAcquireResult {
    case acquired(String)
    case heldBy(String)
    case ioError
}

private final class NativeMachineLease {
    let stateDir: String
    let path: String
    let pid: Int
    private let lock = NSLock()

    init(stateDir: String, pid: Int = Int(getpid())) {
        self.stateDir = stateDir
        self.path = (stateDir as NSString).appendingPathComponent(leaseFilename)
        self.pid = pid
    }

    private func withLockedFD<T>(_ body: (Int32) throws -> T) throws -> T {
        try ensureDir0700(stateDir)
        lock.lock()
        defer { lock.unlock() }
        let fd = Darwin.open(path, O_CREAT | O_RDWR | O_NOFOLLOW, 0o600)
        if fd < 0 {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
        }
        defer { Darwin.close(fd) }
        _ = Darwin.fchmod(fd, 0o600)
        while posixFlock(fd, LOCK_EX) != 0 {
            if errno == EINTR { continue }
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
        }
        defer { _ = posixFlock(fd, LOCK_UN) }
        return try body(fd)
    }

    private func readFD(_ fd: Int32) -> LeaseRecord? {
        _ = Darwin.lseek(fd, 0, SEEK_SET)
        var data = Data()
        var buf = [UInt8](repeating: 0, count: 4096)
        while true {
            let n = Darwin.read(fd, &buf, buf.count)
            if n < 0 {
                if errno == EINTR { continue }
                return nil
            }
            if n == 0 { break }
            data.append(buf, count: n)
        }
        return LeaseRecord.fromStorage(data)
    }

    private func writeFD(_ fd: Int32, _ record: LeaseRecord?) throws {
        let raw: Data?
        if let rec = record {
            let dict = rec.toStorageDict()
            guard JSONSerialization.isValidJSONObject(dict) else {
                throw NSError(domain: NSPOSIXErrorDomain, code: Int(EINVAL))
            }
            raw = try JSONSerialization.data(withJSONObject: dict, options: [.sortedKeys])
        } else {
            raw = nil
        }

        if Darwin.lseek(fd, 0, SEEK_SET) != 0 {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
        }
        if Darwin.ftruncate(fd, 0) != 0 {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
        }
        if let raw = raw {
            if !writeAllFD(fd, raw) {
                let writeErr = errno != 0 ? Int(errno) : Int(EIO)
                _ = Darwin.lseek(fd, 0, SEEK_SET)
                _ = Darwin.ftruncate(fd, 0)
                _ = Darwin.fsync(fd)
                throw NSError(domain: NSPOSIXErrorDomain, code: writeErr)
            }
        }
        if Darwin.fsync(fd) != 0 {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
        }
    }

    private func isStale(_ rec: LeaseRecord, now: Double) -> Bool {
        if rec.expiresAt <= now { return true }
        if isPidDead(rec.pid) { return true }
        return false
    }

    func clearIfDeadPid() {
        guard FileManager.default.fileExists(atPath: path) else { return }
        _ = try? withLockedFD { fd in
            if let existing = readFD(fd), isPidDead(existing.pid) {
                try writeFD(fd, nil)
            }
        }
    }

    func acquire(sessionId: String, owner: String, ttlS: Double) -> LeaseAcquireResult {
        do {
            return try withLockedFD { fd in
                let now = Date().timeIntervalSince1970
                if let existing = readFD(fd), !isStale(existing, now: now) {
                    return .heldBy(existing.sessionId)
                }
                let token = randomURLSafeToken(byteCount: 32)
                let rec = LeaseRecord(
                    sessionId: sessionId,
                    owner: owner,
                    pid: pid,
                    token: token,
                    acquiredAt: now,
                    expiresAt: now + ttlS,
                    ttlS: ttlS
                )
                try writeFD(fd, rec)
                return .acquired(token)
            }
        } catch {
            return .ioError
        }
    }

    func renew(sessionId: String, token: String, ttlS: Double) -> Bool {
        do {
            return try withLockedFD { fd in
                let now = Date().timeIntervalSince1970
                guard let existing = readFD(fd),
                      existing.expiresAt > now,
                      existing.sessionId == sessionId,
                      constantTimeEqual(existing.token, token) else {
                    return false
                }
                let updated = LeaseRecord(
                    sessionId: existing.sessionId,
                    owner: existing.owner,
                    pid: existing.pid,
                    token: existing.token,
                    acquiredAt: existing.acquiredAt,
                    expiresAt: now + ttlS,
                    ttlS: ttlS
                )
                try writeFD(fd, updated)
                return true
            }
        } catch {
            return false
        }
    }

    func forceRevoke(sessionId: String? = nil) {
        _ = try? withLockedFD { fd in
            guard let existing = readFD(fd) else { return }
            if let target = sessionId, existing.sessionId != target { return }
            try writeFD(fd, nil)
        }
    }

    func current() -> LeaseRecord? {
        guard FileManager.default.fileExists(atPath: path) else { return nil }
        return (try? withLockedFD { fd -> LeaseRecord? in
            let now = Date().timeIntervalSince1970
            guard let existing = readFD(fd) else { return nil }
            if isStale(existing, now: now) {
                try? writeFD(fd, nil)
                return nil
            }
            return existing
        }) ?? nil
    }
}

private struct ObservationRecord {
    let observationId: String
    let sessionId: String
    let bundleId: String
    let pid: Int
    let windowId: Int
    let title: String
    let elementsByRef: [String: [String: Any]]
    let elementOrder: [String]
    let snapshotHash: String
    let secureRects: [[String: Double]]
    let createdAt: Double
    let expiresAt: Double
}

private final class PendingConfirmation {
    let confirmationId: String
    let sessionId: String
    let observationId: String
    let bindingHash: String
    let effect: String
    let bundleId: String
    let windowId: Int
    let ref: String?
    let role: String?
    let isSecure: Bool
    let requiresForeground: Bool
    let createdAt: Double
    let expiresAt: Double
    var confirmed: Bool = false
    var consumed: Bool = false

    init(
        confirmationId: String,
        sessionId: String,
        observationId: String,
        bindingHash: String,
        effect: String,
        bundleId: String,
        windowId: Int,
        ref: String?,
        role: String?,
        isSecure: Bool,
        requiresForeground: Bool,
        createdAt: Double,
        expiresAt: Double
    ) {
        self.confirmationId = confirmationId
        self.sessionId = sessionId
        self.observationId = observationId
        self.bindingHash = bindingHash
        self.effect = effect
        self.bundleId = bundleId
        self.windowId = windowId
        self.ref = ref
        self.role = role
        self.isSecure = isSecure
        self.requiresForeground = requiresForeground
        self.createdAt = createdAt
        self.expiresAt = expiresAt
    }
}

private final class NativeSession {
    let sessionId: String
    let token: String
    let uid: uid_t
    let pid: pid_t
    let leaseToken: String
    let openedAt: Double
    var lastActivityAt: Double
    var expiresAt: Double
    var confirmed: Bool = false
    var actionSeq: Int = 0
    var pausedForTakeover: Bool = false
    var stopped: Bool = false
    let stopCond = NSCondition()
    var lastAppStateElements: [String: [String: [String: Any]]] = [:]

    init(sessionId: String, token: String, uid: uid_t, pid: pid_t, leaseToken: String, now: Double, capTTL: Double) {
        self.sessionId = sessionId
        self.token = token
        self.uid = uid
        self.pid = pid
        self.leaseToken = leaseToken
        self.openedAt = now
        self.lastActivityAt = now
        self.expiresAt = now + capTTL
    }

    func markStopped() {
        stopCond.lock()
        stopped = true
        stopCond.broadcast()
        stopCond.unlock()
    }

    func isStopped() -> Bool {
        stopCond.lock()
        let v = stopped
        stopCond.unlock()
        return v
    }

    func waitInterruptible(seconds: Double) -> Bool {
        let deadline = Date().addingTimeInterval(max(0.0, seconds))
        stopCond.lock()
        defer { stopCond.unlock() }
        while !stopped {
            if !stopCond.wait(until: deadline) {
                break
            }
        }
        return stopped
    }
}

private struct ParsedRPCRequest {
    let kind: String
    let nonce: String
    let body: [String: Any]
    let sessionId: String?
    let capability: String?
}

private enum RPCParseError: Error {
    case failure(code: String, message: String)
}

private func rejectClaims(_ value: Any, depth: Int) throws {
    if depth > 8 {
        throw RPCParseError.failure(code: "bad_request", message: "request is too deep")
    }
    if let dict = value as? [String: Any] {
        for (k, v) in dict {
            if rpcClaimKeys.contains(k) {
                throw RPCParseError.failure(code: "untrusted_identity", message: "self-reported identity is not trusted")
            }
            try rejectClaims(v, depth: depth + 1)
        }
    } else if let arr = value as? [Any] {
        if arr.count > 256 {
            throw RPCParseError.failure(code: "bad_request", message: "request is too wide")
        }
        for item in arr {
            try rejectClaims(item, depth: depth + 1)
        }
    }
}

private func parseRPCRequest(_ data: Data) throws -> ParsedRPCRequest {
    guard data.count <= rpcMaxFrameBytes else {
        throw RPCParseError.failure(code: "frame_too_large", message: "frame too large")
    }
    guard let rawObj = try? JSONSerialization.jsonObject(with: data, options: []),
          let dict = rawObj as? [String: Any] else {
        throw RPCParseError.failure(code: "bad_request", message: "request must be an object")
    }
    try rejectClaims(dict, depth: 0)
    for key in dict.keys where !rpcRequestKeys.contains(key) {
        throw RPCParseError.failure(code: "bad_request", message: "unknown field")
    }
    guard let vObj = dict["v"] else {
        throw RPCParseError.failure(code: "bad_request", message: "version")
    }
    guard let vInt = asInt(vObj), vInt == Int(rpcProtocolVersion) else {
        throw RPCParseError.failure(code: "version_mismatch", message: "version mismatch")
    }
    guard let kind = dict["kind"] as? String, rpcAllowedKinds.contains(kind) else {
        throw RPCParseError.failure(code: "bad_request", message: "unknown kind")
    }
    guard let nonce = dict["nonce"] as? String, isValidToken(nonce) else {
        throw RPCParseError.failure(code: "bad_request", message: "nonce")
    }
    guard let body = dict["body"] as? [String: Any] else {
        throw RPCParseError.failure(code: "bad_request", message: "body")
    }
    if kind == "session.open" {
        if dict["session_id"] != nil || dict["capability"] != nil || !body.isEmpty {
            throw RPCParseError.failure(code: "bad_request", message: "session.open carries no capability")
        }
        return ParsedRPCRequest(kind: kind, nonce: nonce, body: body, sessionId: nil, capability: nil)
    }
    guard let sid = dict["session_id"] as? String, isValidSessionId(sid) else {
        throw RPCParseError.failure(code: "bad_request", message: "session_id")
    }
    guard let cap = dict["capability"] as? String, isValidToken(cap) else {
        throw RPCParseError.failure(code: "bad_request", message: "capability")
    }
    return ParsedRPCRequest(kind: kind, nonce: nonce, body: body, sessionId: sid, capability: cap)
}

private func elementStateChanged(_ before: [String: Any]?, _ after: [String: Any]?) -> Bool {
    if before == nil && after == nil { return false }
    if before == nil || after == nil { return true }
    let b = before!
    let a = after!
    let keys = ["value", "value_hash", "value_length", "title", "description", "enabled", "role", "checked", "selected"]
    for k in keys {
        let bv = b[k].map { "\($0)" } ?? "<nil>"
        let av = a[k].map { "\($0)" } ?? "<nil>"
        if bv != av { return true }
    }
    return false
}

private func computeElementDelta(
    previous: [String: [String: Any]]?,
    current: [String: [String: Any]]
) -> [String: Any] {
    guard let prev = previous else {
        return [
            "initial": true,
            "has_changes": true,
            "added_refs": current.keys.sorted(),
            "changed_refs": [String](),
            "removed_refs": [String](),
        ]
    }
    let added = current.keys.filter { prev[$0] == nil }.sorted()
    let removed = prev.keys.filter { current[$0] == nil }.sorted()
    let changed = current.keys.filter { ref in
        guard let oldEl = prev[ref], let newEl = current[ref] else { return false }
        return elementStateChanged(oldEl, newEl)
    }.sorted()
    return [
        "initial": false,
        "has_changes": !(added.isEmpty && removed.isEmpty && changed.isEmpty),
        "added_refs": added,
        "changed_refs": changed,
        "removed_refs": removed,
    ]
}

private func findMatchingElement(
    elements: [[String: Any]],
    windowTitle: String,
    condition: String,
    text: String?,
    role: String?,
    name: String?
) -> [String: Any]? {
    let textNeedle = text?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let roleNeedle = role?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let nameNeedle = name?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let hasText = textNeedle != nil && !(textNeedle!.isEmpty)
    let hasRole = roleNeedle != nil && !(roleNeedle!.isEmpty)
    let hasName = nameNeedle != nil && !(nameNeedle!.isEmpty)

    if condition == "text_appears" && hasText && !hasRole && !hasName {
        if windowTitle.lowercased().contains(textNeedle!) {
            return ["ref": NSNull(), "role": "AXWindow", "title": windowTitle]
        }
    }

    for el in elements {
        let elRole = (el["role"] as? String) ?? ""
        let elTitle = (el["title"] as? String) ?? ""
        let elDesc = (el["description"] as? String) ?? ""
        let isSec = (el["is_secure"] as? Bool) ?? false
        let elVal = isSec ? "" : ((el["value"] as? String) ?? "")
        let haystack = "\(elTitle)\n\(elDesc)\n\(elVal)".lowercased()

        if hasRole && elRole.lowercased() != roleNeedle! { continue }
        if hasName && !elTitle.lowercased().contains(nameNeedle!) && !elDesc.lowercased().contains(nameNeedle!) { continue }
        if hasText && !haystack.contains(textNeedle!) { continue }
        return el
    }
    return nil
}

private final class NativeDesktopServer {
    let socketPath: String
    let stateDir: String
    let auditDir: String
    let idleTimeoutS: Double
    let expectedUid: uid_t
    let lease: NativeMachineLease
    let helper = HelperState()

    private let stateLock = NSLock()
    private let opLock = NSLock()
    private let auditLock = NSLock()
    private let helperLock = NSLock()
    private let connQueue = DispatchQueue(label: "com.looper.desktop.conn", attributes: .concurrent)

    private var listenFD: Int32 = -1
    private var instanceLockFD: Int32 = -1
    private var boundSocketDev: dev_t = 0
    private var boundSocketIno: ino_t = 0
    private var hasBoundSocketIdentity: Bool = false
    private var stopping = false
    private var sessions: [String: NativeSession] = [:]
    private var byToken: [String: String] = [:]
    private var nonces: [String: Double] = [:]
    private var readGrants: [String: Set<String>] = [:]
    private var controlGrants: [String: [String: String]] = [:]
    private var observations: [String: ObservationRecord] = [:]
    private var confirmations: [String: PendingConfirmation] = [:]
    private var isoFormatter: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f
    }()

    init(socketPath: String, stateDir: String, auditDir: String, idleTimeoutS: Double) {
        self.socketPath = socketPath
        self.stateDir = stateDir
        self.auditDir = auditDir
        self.idleTimeoutS = idleTimeoutS
        self.expectedUid = geteuid()
        self.lease = NativeMachineLease(stateDir: stateDir)
    }

    private func writePidFile() throws {
        try ensureDir0700(stateDir)
        let pidPath = (stateDir as NSString).appendingPathComponent(servicePidFilename)
        let tmpPath = (stateDir as NSString).appendingPathComponent(".\(servicePidFilename).\(getpid()).\(randomHexId(byteCount: 4))")
        let fd = Darwin.open(tmpPath, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0o600)
        if fd < 0 {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
        }
        _ = Darwin.fchmod(fd, 0o600)
        let ok = writeAllFD(fd, Data("\(getpid())\n".utf8))
        _ = Darwin.fsync(fd)
        Darwin.close(fd)
        if !ok {
            _ = Darwin.unlink(tmpPath)
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(EIO))
        }
        _ = Darwin.rename(tmpPath, pidPath)
    }

    private func removePidFile() {
        let pidPath = (stateDir as NSString).appendingPathComponent(servicePidFilename)
        if let text = try? String(contentsOfFile: pidPath, encoding: .utf8),
           text.trimmingCharacters(in: .whitespacesAndNewlines) == "\(getpid())" {
            _ = Darwin.unlink(pidPath)
        }
    }

    private enum SocketProbeResult {
        case live
        case stale
        case missing
        case busy
    }

    private func acquireInstanceLock() -> Bool {
        let lockPath = (stateDir as NSString).appendingPathComponent(serviceLockFilename)
        let fd = Darwin.open(lockPath, O_CREAT | O_RDWR | O_NOFOLLOW, 0o600)
        if fd < 0 {
            return false
        }
        _ = Darwin.fchmod(fd, 0o600)
        while posixFlock(fd, LOCK_EX | LOCK_NB) != 0 {
            if errno == EINTR { continue }
            Darwin.close(fd)
            return false
        }
        self.instanceLockFD = fd
        return true
    }

    private func releaseInstanceLock() {
        if instanceLockFD >= 0 {
            _ = posixFlock(instanceLockFD, LOCK_UN)
            Darwin.close(instanceLockFD)
            instanceLockFD = -1
        }
    }

    private func unlinkOwnedSocket() {
        guard hasBoundSocketIdentity else { return }
        var st = stat()
        if Darwin.lstat(socketPath, &st) == 0,
           (st.st_mode & S_IFMT) == S_IFSOCK,
           st.st_dev == boundSocketDev,
           st.st_ino == boundSocketIno {
            _ = Darwin.unlink(socketPath)
        }
        hasBoundSocketIdentity = false
    }

    private func probeExistingSocket(_ path: String) -> SocketProbeResult {
        let fd = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
        if fd < 0 { return .busy }
        defer { Darwin.close(fd) }
        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let cPath = Array(path.utf8CString)
        guard cPath.count <= MemoryLayout.size(ofValue: addr.sun_path) else { return .busy }
        withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
            ptr.withMemoryRebound(to: CChar.self, capacity: cPath.count) { dst in
                for i in 0..<cPath.count { dst[i] = cPath[i] }
            }
        }
        let rc = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                Darwin.connect(fd, sa, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        if rc == 0 {
            return .live
        }
        if errno == ECONNREFUSED {
            return .stale
        }
        if errno == ENOENT {
            return .missing
        }
        return .busy
    }

    func startAndRun() -> Int32 {
        signal(SIGPIPE, SIG_IGN)
        do {
            try ensureDir0700(stateDir)
            try ensureDir0700(auditDir)
            let parentDir = (socketPath as NSString).deletingLastPathComponent
            if !parentDir.isEmpty {
                try ensureDir0700(parentDir)
            }
        } catch {
            fputs("error: failed to prepare directories: \(error)\n", stderr)
            return 1
        }

        if !acquireInstanceLock() {
            fputs("error: desktop-service already running on \(socketPath) (instance lock held)\n", stderr)
            return 1
        }

        // Validate existing path at socketPath.
        var st = stat()
        if Darwin.lstat(socketPath, &st) == 0 {
            let isSock = (st.st_mode & S_IFMT) == S_IFSOCK
            if !isSock {
                releaseInstanceLock()
                fputs("error: refusing to overwrite non-socket path \(socketPath)\n", stderr)
                return 1
            }
            switch probeExistingSocket(socketPath) {
            case .live:
                releaseInstanceLock()
                fputs("error: desktop-service already running on \(socketPath)\n", stderr)
                return 1
            case .busy:
                releaseInstanceLock()
                fputs("error: desktop-service socket \(socketPath) is busy or unverifiable; refusing to remove\n", stderr)
                return 1
            case .missing:
                break
            case .stale:
                var stAfter = stat()
                if Darwin.lstat(socketPath, &stAfter) == 0,
                   (stAfter.st_mode & S_IFMT) == S_IFSOCK,
                   stAfter.st_dev == st.st_dev,
                   stAfter.st_ino == st.st_ino {
                    _ = Darwin.unlink(socketPath)
                }
            }
        }

        lease.clearIfDeadPid()
        do {
            try writePidFile()
        } catch {
            releaseInstanceLock()
            fputs("error: failed to write pid file: \(error)\n", stderr)
            return 1
        }

        let fd = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
        if fd < 0 {
            removePidFile()
            releaseInstanceLock()
            fputs("error: socket() failed: \(errno)\n", stderr)
            return 1
        }
        var one: Int32 = 1
        _ = setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))

        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let cPath = Array(socketPath.utf8CString)
        guard cPath.count <= MemoryLayout.size(ofValue: addr.sun_path) else {
            Darwin.close(fd)
            removePidFile()
            releaseInstanceLock()
            fputs("error: socket path too long\n", stderr)
            return 1
        }
        withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
            ptr.withMemoryRebound(to: CChar.self, capacity: cPath.count) { dst in
                for i in 0..<cPath.count { dst[i] = cPath[i] }
            }
        }
        let bindRC = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                Darwin.bind(fd, sa, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        if bindRC != 0 {
            let e = errno
            Darwin.close(fd)
            removePidFile()
            releaseInstanceLock()
            fputs("error: bind(\(socketPath)) failed: \(e)\n", stderr)
            return 1
        }
        var boundSt = stat()
        if Darwin.lstat(socketPath, &boundSt) == 0 {
            self.boundSocketDev = boundSt.st_dev
            self.boundSocketIno = boundSt.st_ino
            self.hasBoundSocketIdentity = true
        }
        _ = Darwin.chmod(socketPath, 0o600)
        if Darwin.listen(fd, 16) != 0 {
            let e = errno
            Darwin.close(fd)
            unlinkOwnedSocket()
            removePidFile()
            releaseInstanceLock()
            fputs("error: listen() failed: \(e)\n", stderr)
            return 1
        }

        self.listenFD = fd

        // Install signal handlers via GCD DispatchSource (async-signal-safe).
        let sigQueue = DispatchQueue(label: "com.looper.desktop.signals")
        signal(SIGTERM, SIG_IGN)
        signal(SIGINT, SIG_IGN)
        signal(SIGUSR1, SIG_IGN)

        let termSrc = DispatchSource.makeSignalSource(signal: SIGTERM, queue: sigQueue)
        termSrc.setEventHandler { [weak self] in
            self?.shutdownAndExit(code: 0)
        }
        termSrc.resume()

        let intSrc = DispatchSource.makeSignalSource(signal: SIGINT, queue: sigQueue)
        intSrc.setEventHandler { [weak self] in
            self?.shutdownAndExit(code: 0)
        }
        intSrc.resume()

        let usr1Src = DispatchSource.makeSignalSource(signal: SIGUSR1, queue: sigQueue)
        usr1Src.setEventHandler { [weak self] in
            self?.emergencyStopAll()
        }
        usr1Src.resume()

        fputs("looper desktop-service listening on \(socketPath)\n", stdout)
        fflush(stdout)

        while true {
            var clientAddr = sockaddr_storage()
            var clientLen = socklen_t(MemoryLayout<sockaddr_storage>.size)
            let clientFD = withUnsafeMutablePointer(to: &clientAddr) { ptr in
                ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                    Darwin.accept(fd, sa, &clientLen)
                }
            }
            if clientFD < 0 {
                if errno == EINTR { continue }
                stateLock.lock()
                let isStopping = stopping
                stateLock.unlock()
                if isStopping { break }
                continue
            }
            connQueue.async { [weak self] in
                self?.handleConnection(clientFD)
            }
        }

        return 0
    }

    func shutdownAndExit(code: Int32) {
        stateLock.lock()
        if stopping {
            stateLock.unlock()
            return
        }
        stopping = true
        let lfd = listenFD
        listenFD = -1
        stateLock.unlock()

        emergencyStopAll()
        unlinkOwnedSocket()
        removePidFile()
        pruneAuditDir()
        if lfd >= 0 {
            Darwin.close(lfd)
        }
        releaseInstanceLock()
        exit(code)
    }

    func emergencyStopAll() {
        stateLock.lock()
        let allSessions = Array(sessions.values)
        sessions.removeAll()
        byToken.removeAll()
        readGrants.removeAll()
        controlGrants.removeAll()
        observations.removeAll()
        confirmations.removeAll()
        stateLock.unlock()

        for s in allSessions {
            s.markStopped()
        }
        lease.forceRevoke(sessionId: nil)
        helperLock.lock()
        _ = helper.releaseInputs()
        helperLock.unlock()
    }

    // MARK: Socket I/O

    private func readExact(_ fd: Int32, count: Int) -> Data? {
        var out = Data(count: count)
        var got = 0
        let ok = out.withUnsafeMutableBytes { rawBuf -> Bool in
            guard let base = rawBuf.baseAddress else { return false }
            while got < count {
                let n = Darwin.recv(fd, base.advanced(by: got), count - got, 0)
                if n < 0 {
                    if errno == EINTR { continue }
                    return false
                }
                if n == 0 { return false }
                got += n
            }
            return true
        }
        return ok ? out : nil
    }

    private func writeExact(_ fd: Int32, _ data: Data) -> Bool {
        return data.withUnsafeBytes { rawBuf -> Bool in
            guard let base = rawBuf.baseAddress else { return true }
            var sent = 0
            while sent < rawBuf.count {
                let n = Darwin.send(fd, base.advanced(by: sent), rawBuf.count - sent, 0)
                if n < 0 {
                    if errno == EINTR { continue }
                    return false
                }
                if n == 0 { return false }
                sent += n
            }
            return true
        }
    }

    private func sendHandshake(_ fd: Int32, status: UInt16) {
        var bytes = rpcMagicBytes
        bytes.append(UInt8((rpcProtocolVersion >> 8) & 0xFF))
        bytes.append(UInt8(rpcProtocolVersion & 0xFF))
        bytes.append(UInt8((status >> 8) & 0xFF))
        bytes.append(UInt8(status & 0xFF))
        _ = writeExact(fd, Data(bytes))
    }

    @discardableResult
    private func sendResponse(_ fd: Int32, code: String, message: String, body: [String: Any], nonce: String, kind: String) -> Bool {
        let payload: [String: Any] = [
            "v": Int(rpcProtocolVersion),
            "kind": kind,
            "nonce": nonce,
            "code": code,
            "message": String(message.prefix(200)),
            "body": body,
        ]
        guard let jsonData = try? JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys]),
              jsonData.count >= 1,
              jsonData.count <= rpcMaxFrameBytes else {
            return false
        }
        var header = [UInt8](repeating: 0, count: 4)
        let len = UInt32(jsonData.count)
        header[0] = UInt8((len >> 24) & 0xFF)
        header[1] = UInt8((len >> 16) & 0xFF)
        header[2] = UInt8((len >> 8) & 0xFF)
        header[3] = UInt8(len & 0xFF)
        var frame = Data(header)
        frame.append(jsonData)
        return writeExact(fd, frame)
    }

    private func readPeerCredentials(_ fd: Int32) -> (uid: uid_t, gid: gid_t, pid: pid_t)? {
        var uid: uid_t = 0
        var gid: gid_t = 0
        guard Darwin.getpeereid(fd, &uid, &gid) == 0 else { return nil }
        var pid: pid_t = 0
        var pidLen = socklen_t(MemoryLayout<pid_t>.size)
        _ = getsockopt(fd, 0 /* SOL_LOCAL */, 0x002 /* LOCAL_PEERPID */, &pid, &pidLen)
        return (uid, gid, pid)
    }

    private func handleConnection(_ fd: Int32) {
        defer { Darwin.close(fd) }
        var one: Int32 = 1
        _ = setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))
        var tv = timeval(tv_sec: 5, tv_usec: 0)
        _ = setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
        _ = setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))

        guard let peer = readPeerCredentials(fd) else {
            _ = readExact(fd, count: 8)
            sendHandshake(fd, status: rpcStatusPeer)
            return
        }
        if peer.uid != expectedUid {
            _ = readExact(fd, count: 8)
            sendHandshake(fd, status: rpcStatusPeer)
            return
        }
        guard let hs = readExact(fd, count: 8) else { return }
        let magic = [hs[0], hs[1], hs[2], hs[3]]
        let version = (UInt16(hs[4]) << 8) | UInt16(hs[5])
        if magic != rpcMagicBytes || version != rpcProtocolVersion {
            sendHandshake(fd, status: rpcStatusVersion)
            return
        }
        sendHandshake(fd, status: rpcStatusOK)

        guard let lenBytes = readExact(fd, count: 4) else { return }
        let length = (Int(lenBytes[0]) << 24) | (Int(lenBytes[1]) << 16) | (Int(lenBytes[2]) << 8) | Int(lenBytes[3])
        if length < 1 || length > rpcMaxFrameBytes {
            sendResponse(fd, code: "frame_too_large", message: "frame too large", body: [:], nonce: "", kind: "")
            return
        }
        guard let payload = readExact(fd, count: length) else { return }

        let req: ParsedRPCRequest
        do {
            req = try parseRPCRequest(payload)
        } catch RPCParseError.failure(let code, let message) {
            sendResponse(fd, code: code, message: message, body: [:], nonce: "", kind: "")
            return
        } catch {
            sendResponse(fd, code: "bad_request", message: "invalid request", body: [:], nonce: "", kind: "")
            return
        }

        // Extend send timeout for long-running wait calls.
        if req.kind == "observe", (req.body["mode"] as? String) == "wait" {
            var longTV = timeval(tv_sec: 65, tv_usec: 0)
            _ = setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &longTV, socklen_t(MemoryLayout<timeval>.size))
        }

        let (code, message, body) = dispatch(req, peer: peer)
        let sent = sendResponse(fd, code: code, message: message, body: body, nonce: req.nonce, kind: req.kind)
        if !sent, req.kind == "session.open", code == "ok", let sid = body["session_id"] as? String {
            revokeSession(sid, reason: "response_write_failed", releaseInputs: false)
        }
    }

    // MARK: Auth & Session Lifecycle

    private func takeNonce(_ nonce: String) -> Bool {
        let now = Date().timeIntervalSince1970
        stateLock.lock()
        defer { stateLock.unlock() }
        nonces = nonces.filter { $0.value > now }
        if nonces[nonce] != nil { return false }
        nonces[nonce] = now + defaultCapabilityTTLS
        return true
    }

    private func evictIdleSessions() {
        let now = Date().timeIntervalSince1970
        let pendingTTL = max(1.0, min(idleTimeoutS, defaultPendingOpenLeaseTTLS))
        stateLock.lock()
        let expired = sessions.values.filter { s in
            if !s.confirmed && (now - s.openedAt >= pendingTTL) {
                return true
            }
            return now - s.lastActivityAt >= idleTimeoutS
        }.map { $0.sessionId }
        stateLock.unlock()
        for sid in expired {
            revokeSession(sid, reason: "idle_timeout", releaseInputs: true)
        }
    }

    private func revokeSession(_ sessionId: String, reason: String, releaseInputs: Bool) {
        stateLock.lock()
        let removed = sessions.removeValue(forKey: sessionId)
        if let s = removed {
            byToken.removeValue(forKey: s.token)
        }
        readGrants.removeValue(forKey: sessionId)
        controlGrants.removeValue(forKey: sessionId)
        observations = observations.filter { $0.value.sessionId != sessionId }
        confirmations = confirmations.filter { $0.value.sessionId != sessionId }
        stateLock.unlock()

        removed?.markStopped()
        lease.forceRevoke(sessionId: sessionId)
        if releaseInputs {
            helperLock.lock()
            _ = helper.releaseInputs()
            helperLock.unlock()
        }
        bestEffortAudit(
            sessionId: sessionId,
            seq: 0,
            tool: "session.revoke",
            arguments: ["reason": reason],
            target: nil,
            kind: "read",
            effect: "read",
            decision: "allowed",
            result: "ok",
            screenshots: []
        )
    }

    private func dispatch(_ req: ParsedRPCRequest, peer: (uid: uid_t, gid: gid_t, pid: pid_t)) -> (String, String, [String: Any]) {
        if !takeNonce(req.nonce) {
            if let sid = req.sessionId, let cap = req.capability {
                stateLock.lock()
                let s = sessions[sid]
                let owner = byToken[cap]
                stateLock.unlock()
                if let s = s, owner == sid, peer.uid == s.uid, constantTimeEqual(s.token, cap) {
                    revokeSession(sid, reason: "disconnect:nonce_replay", releaseInputs: true)
                }
            }
            return ("nonce_replay", "nonce replayed", [:])
        }

        if req.kind == "session.open" {
            evictIdleSessions()
            let sid = randomHexId(byteCount: 16)
            let owner = "uid:\(peer.uid):pid:\(peer.pid)"
            let pendingTTL = max(1.0, min(defaultLeaseTTLS, min(idleTimeoutS, defaultPendingOpenLeaseTTLS)))
            switch lease.acquire(sessionId: sid, owner: owner, ttlS: pendingTTL) {
            case .heldBy(let holder):
                if !holder.isEmpty && isValidSessionId(holder) {
                    return ("in use by \(holder)", "", ["holder_session_id": holder])
                }
                return ("desktop_unavailable", "failed to acquire machine lease", [:])
            case .ioError:
                return ("desktop_unavailable", "failed to acquire machine lease", [:])
            case .acquired(let leaseToken):
                let cap = randomURLSafeToken(byteCount: 32)
                let now = Date().timeIntervalSince1970
                let session = NativeSession(
                    sessionId: sid,
                    token: cap,
                    uid: peer.uid,
                    pid: peer.pid,
                    leaseToken: leaseToken,
                    now: now,
                    capTTL: defaultCapabilityTTLS
                )
                stateLock.lock()
                sessions[sid] = session
                byToken[cap] = sid
                stateLock.unlock()
                return ("ok", "", [
                    "session_id": sid,
                    "capability": cap,
                    "expires_in_ms": Int(defaultCapabilityTTLS * 1000.0),
                ])
            }
        }

        guard let sid = req.sessionId, let cap = req.capability else {
            return ("bad_request", "missing credentials", [:])
        }

        stateLock.lock()
        let owner = byToken[cap]
        let session = sessions[sid]
        stateLock.unlock()

        if let owner = owner, owner != sid {
            revokeSession(owner, reason: "disconnect:cross_session", releaseInputs: true)
            return ("cross_session", "capability does not cross sessions", [:])
        }
        guard let session = session, owner != nil, constantTimeEqual(session.token, cap) else {
            return ("forbidden", "capability rejected", [:])
        }
        let now = Date().timeIntervalSince1970
        if now >= session.expiresAt {
            revokeSession(sid, reason: "capability_expired", releaseInputs: true)
            return ("capability_expired", "capability expired", [:])
        }
        if peer.uid != session.uid {
            return ("peer_mismatch", "peer uid mismatch", [:])
        }

        // Priority out-of-band stop: never waits on opLock!
        if req.kind == "stop" {
            revokeSession(sid, reason: "stop", releaseInputs: false)
            helperLock.lock()
            let relRes = helper.releaseInputs()
            helperLock.unlock()
            let released = ((relRes["result"] as? [String: Any])?["released"] as? Bool) ?? true
            return ("ok", "", [
                "stopped": true,
                "inputs_released": released,
                "lease_revoked": true,
                "grants_revoked": true,
            ])
        }

        // Non-blocking health: never stalls behind an active wait or slow action!
        if req.kind == "health" {
            return handleHealth(session)
        }

        // One-click macOS TCC registration / permission prompt.
        if req.kind == "request_permissions" {
            if let err = touch(session) { return err }
            return ("ok", "", requestPermissionsPayload())
        }

        // Interruptible wait: manages opLock per-poll so health/stop stay responsive.
        if req.kind == "observe", (req.body["mode"] as? String) == "wait" {
            return handleWait(session, body: req.body)
        }

        opLock.lock()
        defer { opLock.unlock() }
        return handleSerialized(req.kind, body: req.body, session: session)
    }

    private func touch(_ session: NativeSession) -> (String, String, [String: Any])? {
        let now = Date().timeIntervalSince1970
        guard lease.renew(sessionId: session.sessionId, token: session.leaseToken, ttlS: defaultLeaseTTLS) else {
            return ("desktop_unavailable", "failed to renew machine lease", ["reason": "lease_renew_failed"])
        }
        stateLock.lock()
        session.lastActivityAt = now
        session.confirmed = true
        stateLock.unlock()
        return nil
    }

    private func nextSeq(_ session: NativeSession) -> Int {
        stateLock.lock()
        session.actionSeq += 1
        let s = session.actionSeq
        stateLock.unlock()
        return s
    }

    private func validateActiveSession(_ session: NativeSession) -> (String, String, [String: Any])? {
        evictIdleSessions()
        if session.isStopped() {
            return ("forbidden", "", ["reason": "session_revoked"])
        }
        stateLock.lock()
        let exists = sessions[session.sessionId] != nil
        let lastAct = session.lastActivityAt
        stateLock.unlock()
        if !exists {
            return ("forbidden", "", ["reason": "session_revoked"])
        }
        if Date().timeIntervalSince1970 - lastAct >= idleTimeoutS {
            revokeSession(session.sessionId, reason: "idle_timeout", releaseInputs: true)
            return ("forbidden", "", ["reason": "idle_timeout"])
        }
        guard let curLease = lease.current() else {
            revokeSession(session.sessionId, reason: "lease_expired", releaseInputs: true)
            return ("forbidden", "", ["reason": "lease_expired"])
        }
        if curLease.sessionId != session.sessionId {
            return ("in use by \(curLease.sessionId)", "", ["holder_session_id": curLease.sessionId])
        }
        return nil
    }

    private func handleHealth(_ session: NativeSession) -> (String, String, [String: Any]) {
        if let err = validateActiveSession(session) { return err }
        if let err = touch(session) { return err }
        var payload = healthPayload()
        payload["driver"] = "macos"
        payload["session_id"] = session.sessionId
        payload["active_indicator"] = activeIndicatorText
        stateLock.lock()
        payload["paused_for_takeover"] = session.pausedForTakeover
        stateLock.unlock()
        if let cur = lease.current() {
            payload["lease"] = cur.toPublicDict()
        } else {
            payload["lease"] = NSNull()
        }
        return ("ok", "", payload)
    }

    private func handleSerialized(_ kind: String, body: [String: Any], session: NativeSession) -> (String, String, [String: Any]) {
        if let err = validateActiveSession(session) { return err }
        switch kind {
        case "grant":
            return handleGrant(session, body: body)
        case "revoke":
            return handleRevoke(session, body: body)
        case "observe":
            return handleObserve(session, body: body)
        case "screenshot":
            return handleScreenshot(session, body: body)
        case "act":
            return handleAct(session, body: body)
        default:
            return ("forbidden", "", ["reason": "unsupported_kind"])
        }
    }

    // MARK: Policy & Grants

    private func checkBundleAccess(_ bundleId: String?) -> String? {
        let norm = normalizeBundleId(bundleId)
        if norm.isEmpty { return "forbidden" }
        if isBrowserBundle(norm) { return "browser_app" }
        if isForbiddenBundle(norm) { return "forbidden" }
        return nil
    }

    private func hasReadGrant(_ sessionId: String, bundleId: String) -> Bool {
        if checkBundleAccess(bundleId) != nil { return false }
        let norm = normalizeBundleId(bundleId)
        stateLock.lock()
        defer { stateLock.unlock() }
        return readGrants[sessionId]?.contains(norm) ?? false
    }

    private func hasControlGrant(_ sessionId: String, bundleId: String, turnId: String?) -> Bool {
        if checkBundleAccess(bundleId) != nil { return false }
        guard let tid = turnId?.trimmingCharacters(in: .whitespacesAndNewlines), !tid.isEmpty else { return false }
        let norm = normalizeBundleId(bundleId)
        stateLock.lock()
        defer { stateLock.unlock() }
        return controlGrants[sessionId]?[norm] == tid
    }

    private func handleGrant(_ session: NativeSession, body: [String: Any]) -> (String, String, [String: Any]) {
        let scope = ((body["scope"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        if scope == "confirm" {
            guard let confId = body["confirmation_id"] as? String,
                  let bindingHash = body["binding_hash"] as? String else {
                return ("forbidden", "", ["reason": "invalid_confirmation"])
            }
            if !preflightAuditWritable() {
                return ("audit_unavailable", "", ["reason": "audit_unavailable"])
            }
            let now = Date().timeIntervalSince1970
            stateLock.lock()
            let conf = confirmations[confId]
            let valid = conf != nil
                && conf!.sessionId == session.sessionId
                && !conf!.consumed
                && conf!.expiresAt > now
                && constantTimeEqual(conf!.bindingHash, bindingHash)
            if valid { conf!.confirmed = true }
            stateLock.unlock()
            guard valid, let c = conf else {
                return ("forbidden", "", ["reason": "confirmation_invalid_or_expired"])
            }
            let seq = nextSeq(session)
            let ok = writeAuditFailClosed(
                sessionId: session.sessionId,
                seq: seq,
                tool: "desktop.confirm",
                arguments: ["confirmation_id": confId, "binding_hash": bindingHash],
                target: ["bundle_id": c.bundleId, "ref": c.ref ?? NSNull(), "role": c.role ?? NSNull()],
                kind: "write",
                effect: c.effect,
                decision: "confirmed",
                result: "ok",
                screenshots: []
            )
            if !ok {
                stateLock.lock()
                c.confirmed = false
                stateLock.unlock()
                return ("audit_unavailable", "", ["reason": "audit_write_failed"])
            }
            if let err = touch(session) { return err }
            return ("ok", "", [
                "confirmed": true,
                "confirmation_id": confId,
                "binding_hash": bindingHash,
                "effect": c.effect,
            ])
        }

        guard let bundleId = body["bundle_id"] as? String, !bundleId.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            return ("forbidden", "", ["reason": "bundle_id_required"])
        }
        let rawTurn = body["turn_id"]
        if rawTurn != nil && !(rawTurn is String) && !(rawTurn is NSNull) {
            return ("forbidden", "", ["reason": "invalid_turn_id"])
        }
        let turnId = rawTurn as? String

        if let denied = checkBundleAccess(bundleId) {
            bestEffortAudit(
                sessionId: session.sessionId,
                seq: nextSeq(session),
                tool: "desktop.grant",
                arguments: ["bundle_id": bundleId, "scope": scope],
                target: ["bundle_id": bundleId],
                kind: "write",
                effect: "activate",
                decision: "refused",
                result: denied,
                screenshots: []
            )
            return (denied, "", ["bundle_id": bundleId, "reason": denied])
        }
        if scope != "read" && scope != "control" {
            return ("forbidden", "", ["bundle_id": bundleId, "reason": "invalid_scope"])
        }
        var boundTurn: String? = nil
        if scope == "control" {
            guard let t = turnId?.trimmingCharacters(in: .whitespacesAndNewlines), !t.isEmpty else {
                return ("forbidden", "", ["bundle_id": bundleId, "reason": "turn_id_required"])
            }
            boundTurn = t
        }
        let seq = nextSeq(session)
        let ok = writeAuditFailClosed(
            sessionId: session.sessionId,
            seq: seq,
            tool: "desktop.grant",
            arguments: ["bundle_id": bundleId, "scope": scope, "turn_id": boundTurn ?? NSNull()],
            target: ["bundle_id": bundleId],
            kind: "write",
            effect: scope == "read" ? "read" : "activate",
            decision: "allowed",
            result: "ok",
            screenshots: []
        )
        if !ok {
            return ("audit_unavailable", "", ["reason": "audit_write_failed"])
        }
        let norm = normalizeBundleId(bundleId)
        stateLock.lock()
        if scope == "read" {
            readGrants[session.sessionId, default: []].insert(norm)
        } else {
            controlGrants[session.sessionId, default: [:]][norm] = boundTurn!
        }
        stateLock.unlock()
        if let err = touch(session) { return err }
        return ("ok", "", [
            "bundle_id": bundleId,
            "scope": scope,
            "turn_id": boundTurn ?? NSNull(),
            "granted": true,
        ])
    }

    private func handleRevoke(_ session: NativeSession, body: [String: Any]) -> (String, String, [String: Any]) {
        let rawBundle = body["bundle_id"]
        let rawScope = body["scope"]
        let rawTurn = body["turn_id"]
        if rawBundle != nil && !(rawBundle is String) && !(rawBundle is NSNull) {
            return ("forbidden", "", ["reason": "invalid_bundle_id"])
        }
        if rawScope != nil && !(rawScope is String) && !(rawScope is NSNull) {
            return ("forbidden", "", ["reason": "invalid_scope"])
        }
        if rawTurn != nil && !(rawTurn is String) && !(rawTurn is NSNull) {
            return ("forbidden", "", ["reason": "invalid_turn_id"])
        }
        let bundleId = rawBundle as? String
        let scope = rawScope as? String
        let turnId = rawTurn as? String
        let norm = bundleId.map { normalizeBundleId($0) }

        var revoked = 0
        stateLock.lock()
        if scope == nil || scope == "read" {
            if let n = norm {
                if readGrants[session.sessionId]?.remove(n) != nil { revoked += 1 }
            } else if turnId == nil {
                revoked += readGrants[session.sessionId]?.count ?? 0
                readGrants[session.sessionId]?.removeAll()
            }
        }
        if scope == nil || scope == "control" {
            if var controls = controlGrants[session.sessionId] {
                if let n = norm {
                    if let curT = controls[n], turnId == nil || curT == turnId!.trimmingCharacters(in: .whitespacesAndNewlines) {
                        controls.removeValue(forKey: n)
                        revoked += 1
                    }
                } else if let tid = turnId?.trimmingCharacters(in: .whitespacesAndNewlines) {
                    let keys = controls.filter { $0.value == tid }.map { $0.key }
                    for k in keys {
                        controls.removeValue(forKey: k)
                        revoked += 1
                    }
                } else {
                    revoked += controls.count
                    controls.removeAll()
                }
                controlGrants[session.sessionId] = controls
            }
        }
        stateLock.unlock()

        bestEffortAudit(
            sessionId: session.sessionId,
            seq: nextSeq(session),
            tool: "desktop.revoke",
            arguments: ["bundle_id": bundleId ?? NSNull(), "scope": scope ?? NSNull(), "turn_id": turnId ?? NSNull()],
            target: bundleId != nil ? ["bundle_id": bundleId!] : nil,
            kind: "write",
            effect: "read",
            decision: "allowed",
            result: "ok",
            screenshots: []
        )
        if let err = touch(session) { return err }
        return ("ok", "", ["revoked": revoked])
    }

    // MARK: Observe / AppState / Wait

    private func createObservation(
        sessionId: String,
        bundleId: String,
        pid: Int,
        windowId: Int,
        title: String,
        rawElements: [[String: Any]]
    ) -> ObservationRecord {
        var byRef: [String: [String: Any]] = [:]
        var order: [String] = []
        var secureRects: [[String: Double]] = []
        var elementsForHash: [[String: Any]] = []

        for (idx, raw) in rawElements.enumerated() {
            let refStr = ((raw["ref"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let ref = refStr.isEmpty ? "e\(idx + 1)" : refStr
            let role = ((raw["role"] as? String) ?? "AXUnknown").trimmingCharacters(in: .whitespacesAndNewlines)
            let subrole = (raw["subrole"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            let isSec = (asBool(raw["is_secure"]) ?? false) || secureRoles.contains(role) || (subrole != nil && secureRoles.contains(subrole!))
            var el: [String: Any] = [
                "ref": ref,
                "role": role,
                "title": (raw["title"] as? String) ?? "",
                "description": (raw["description"] as? String) ?? "",
                "value": isSec ? redactedValueText : ((raw["value"] as? String) ?? ""),
                "is_secure": isSec,
                "enabled": asBool(raw["enabled"]) ?? true,
            ]
            if let sr = subrole, !sr.isEmpty { el["subrole"] = sr }
            if let b = raw["bounds"] as? [String: Any],
               let x = asDouble(b["x"]), let y = asDouble(b["y"]),
               let w = asDouble(b["width"]), let h = asDouble(b["height"]),
               w > 0, h > 0 {
                let rect = ["x": x, "y": y, "width": w, "height": h]
                el["bounds"] = rect
                if isSec { secureRects.append(rect) }
            }
            byRef[ref] = el
            order.append(ref)
            elementsForHash.append(el)
        }

        let hashPayload: [String: Any] = [
            "bundle_id": normalizeBundleId(bundleId),
            "pid": pid,
            "window_id": windowId,
            "elements": elementsForHash,
        ]
        let snapHash = sha256Hex(canonicalJSONString(hashPayload) ?? "")
        let now = Date().timeIntervalSince1970
        let obs = ObservationRecord(
            observationId: "obs_\(randomHexId(byteCount: 12))",
            sessionId: sessionId,
            bundleId: bundleId,
            pid: pid,
            windowId: windowId,
            title: title,
            elementsByRef: byRef,
            elementOrder: order,
            snapshotHash: snapHash,
            secureRects: secureRects,
            createdAt: now,
            expiresAt: now + defaultObservationTTLS
        )
        stateLock.lock()
        observations = observations.filter { $0.value.expiresAt > now }
        observations[obs.observationId] = obs
        stateLock.unlock()
        return obs
    }

    private func validateReadTarget(_ session: NativeSession, bundleId: Any?, toolName: String) -> (String, String, [String: Any])? {
        guard let bid = bundleId as? String, !bid.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            return ("forbidden", "", ["reason": "bundle_id_required"])
        }
        if isBrowserBundle(bid) {
            bestEffortAudit(
                sessionId: session.sessionId,
                seq: nextSeq(session),
                tool: toolName,
                arguments: ["bundle_id": bid],
                target: ["bundle_id": bid],
                kind: "read",
                effect: "read",
                decision: "refused",
                result: "browser_app",
                screenshots: []
            )
            return ("browser_app", "", [
                "excluded": true,
                "bundle_id": bid,
                "summary": "A browser window is present; browser contents are excluded from Mode C desktop access.",
            ])
        }
        if isForbiddenBundle(bid) {
            bestEffortAudit(
                sessionId: session.sessionId,
                seq: nextSeq(session),
                tool: toolName,
                arguments: ["bundle_id": bid],
                target: ["bundle_id": bid],
                kind: "read",
                effect: "read",
                decision: "refused",
                result: "forbidden",
                screenshots: []
            )
            return ("forbidden", "", ["reason": "forbidden_app", "bundle_id": bid])
        }
        if !hasReadGrant(session.sessionId, bundleId: bid) {
            return ("forbidden", "", ["reason": "read_grant_required", "bundle_id": bid])
        }
        if !AXIsProcessTrusted() {
            var h = healthPayload()
            h["driver"] = "macos"
            return ("desktop_unavailable", "", ["reason": "accessibility_not_trusted", "health": h])
        }
        return nil
    }

    private func handleObserve(_ session: NativeSession, body: [String: Any]) -> (String, String, [String: Any]) {
        if asBool(body["resume"]) == true {
            stateLock.lock()
            session.pausedForTakeover = false
            stateLock.unlock()
        }
        if let mode = body["mode"] as? String {
            if mode == "app_state" {
                return handleGetAppState(session, body: body)
            }
            if mode == "wait" {
                return handleWait(session, body: body)
            }
        }
        if asBool(body["list_windows"]) == true {
            let windows = listWindowsPayload(extraBrowsers: [])
            var sanitized: [[String: Any]] = []
            for win in windows {
                let bid = (win["bundle_id"] as? String) ?? ""
                let isBr = isBrowserBundle(bid) || ((win["is_browser"] as? Bool) ?? false)
                let isForb = isForbiddenBundle(bid)
                sanitized.append([
                    "window_id": (win["window_id"] as? Int) ?? 0,
                    "pid": (win["pid"] as? Int) ?? 0,
                    "bundle_id": bid,
                    "owner_name": (win["owner_name"] as? String) ?? "",
                    "title": isBr ? "[excluded browser window]" : ((win["title"] as? String) ?? ""),
                    "bounds": (win["bounds"] as? [String: Any]) ?? [:],
                    "layer": (win["layer"] as? Int) ?? 0,
                    "is_browser": isBr,
                    "is_forbidden": isForb,
                ])
            }
            if !writeAuditFailClosed(
                sessionId: session.sessionId,
                seq: nextSeq(session),
                tool: "desktop.list_windows",
                arguments: [:],
                target: nil,
                kind: "read",
                effect: "read",
                decision: "allowed",
                result: "ok",
                screenshots: []
            ) {
                return ("audit_unavailable", "", ["reason": "audit_write_failed"])
            }
            if let err = touch(session) { return err }
            return ("ok", "", ["windows": sanitized, "active_indicator": activeIndicatorText])
        }

        if let denied = validateReadTarget(session, bundleId: body["bundle_id"], toolName: "desktop.observe") {
            return denied
        }
        let bundleId = body["bundle_id"] as! String
        var params: [String: Any] = ["bundle_id": bundleId]
        if let wid = asInt(body["window_id"]) { params["window_id"] = wid }

        helperLock.lock()
        let rawResp = helper.observe(params: params)
        helperLock.unlock()

        guard (rawResp["ok"] as? Bool) == true, let raw = rawResp["result"] as? [String: Any] else {
            return ("no_effect", "", ["reason": "observe_failed", "detail": (rawResp["error"] as? String) ?? "observe_failed"])
        }
        let resolvedBundle = (raw["bundle_id"] as? String) ?? bundleId
        if isBrowserBundle(resolvedBundle) {
            return ("browser_app", "", [
                "excluded": true,
                "bundle_id": resolvedBundle,
                "summary": "A browser window is present; browser contents are excluded from Mode C desktop access.",
            ])
        }
        let obs = createObservation(
            sessionId: session.sessionId,
            bundleId: resolvedBundle,
            pid: (raw["pid"] as? Int) ?? 0,
            windowId: (raw["window_id"] as? Int) ?? 0,
            title: (raw["title"] as? String) ?? "",
            rawElements: (raw["elements"] as? [[String: Any]]) ?? []
        )
        if !writeAuditFailClosed(
            sessionId: session.sessionId,
            seq: nextSeq(session),
            tool: "desktop.observe",
            arguments: ["bundle_id": resolvedBundle, "window_id": obs.windowId],
            target: ["bundle_id": resolvedBundle, "window_id": obs.windowId, "title": obs.title],
            kind: "read",
            effect: "read",
            decision: "allowed",
            result: "ok",
            screenshots: []
        ) {
            return ("audit_unavailable", "", ["reason": "audit_write_failed"])
        }
        if let err = touch(session) { return err }
        let orderedEls = obs.elementOrder.compactMap { obs.elementsByRef[$0] }
        return ("ok", "", [
            "observation_id": obs.observationId,
            "bundle_id": obs.bundleId,
            "pid": obs.pid,
            "window_id": obs.windowId,
            "title": obs.title,
            "snapshot_hash": obs.snapshotHash,
            "elements": orderedEls,
            "secure_field_count": obs.secureRects.count,
            "active_indicator": activeIndicatorText,
        ])
    }

    private func handleGetAppState(_ session: NativeSession, body: [String: Any]) -> (String, String, [String: Any]) {
        if let denied = validateReadTarget(session, bundleId: body["bundle_id"], toolName: "desktop.get_app_state") {
            return denied
        }
        let bundleId = body["bundle_id"] as! String
        let maxDepth = min(max(asInt(body["max_depth"]) ?? 6, 1), 12)
        let maxNodes = min(max(asInt(body["max_nodes"]) ?? 200, 1), 500)
        var params: [String: Any] = ["bundle_id": bundleId, "max_depth": maxDepth, "max_nodes": maxNodes]
        if let wid = asInt(body["window_id"]) { params["window_id"] = wid }

        helperLock.lock()
        let rawResp = helper.getAppState(params: params)
        helperLock.unlock()

        guard (rawResp["ok"] as? Bool) == true, let raw = rawResp["result"] as? [String: Any] else {
            return ("no_effect", "", ["reason": "observe_failed", "detail": (rawResp["error"] as? String) ?? "observe_failed"])
        }
        let resolvedBundle = (raw["bundle_id"] as? String) ?? bundleId
        if isBrowserBundle(resolvedBundle) {
            return ("browser_app", "", [
                "excluded": true,
                "bundle_id": resolvedBundle,
                "summary": "A browser window is present; browser contents are excluded from Mode C desktop access.",
            ])
        }
        if isForbiddenBundle(resolvedBundle) {
            return ("forbidden", "", ["reason": "forbidden_app", "bundle_id": resolvedBundle])
        }
        let obs = createObservation(
            sessionId: session.sessionId,
            bundleId: resolvedBundle,
            pid: (raw["pid"] as? Int) ?? 0,
            windowId: (raw["window_id"] as? Int) ?? 0,
            title: (raw["title"] as? String) ?? "",
            rawElements: (raw["elements"] as? [[String: Any]]) ?? []
        )
        let deltaKey = "\(normalizeBundleId(obs.bundleId)):\(obs.windowId)"
        stateLock.lock()
        let prev = session.lastAppStateElements[deltaKey]
        session.lastAppStateElements[deltaKey] = obs.elementsByRef
        stateLock.unlock()
        let delta = computeElementDelta(previous: prev, current: obs.elementsByRef)

        var focusedSafe: Any = NSNull()
        if let f = raw["focused_element"] as? [String: Any] {
            let fRole = (f["role"] as? String) ?? "AXUnknown"
            let isSec = (asBool(f["is_secure"]) ?? false) || fRole == "AXSecureTextField"
            focusedSafe = [
                "ref": (f["ref"] as? String) ?? "focused",
                "role": fRole,
                "title": (f["title"] as? String) ?? "",
                "description": (f["description"] as? String) ?? "",
                "value": isSec ? redactedValueText : ((f["value"] as? String) ?? ""),
                "is_secure": isSec,
                "enabled": asBool(f["enabled"]) ?? true,
            ]
        }

        var safeWindows: [[String: Any]] = []
        if let rawWins = raw["windows"] as? [[String: Any]] {
            for w in rawWins {
                let bid = (w["bundle_id"] as? String) ?? resolvedBundle
                if isBrowserBundle(bid) || isForbiddenBundle(bid) { continue }
                safeWindows.append([
                    "window_id": (w["window_id"] as? Int) ?? 0,
                    "pid": (w["pid"] as? Int) ?? obs.pid,
                    "bundle_id": bid,
                    "title": (w["title"] as? String) ?? "",
                    "bounds": (w["bounds"] as? [String: Any]) ?? [:],
                    "layer": (w["layer"] as? Int) ?? 0,
                ])
            }
        }
        let menuBar = Array(((raw["menu_bar"] as? [String]) ?? []).prefix(20))

        if !writeAuditFailClosed(
            sessionId: session.sessionId,
            seq: nextSeq(session),
            tool: "desktop.get_app_state",
            arguments: ["bundle_id": resolvedBundle, "window_id": obs.windowId],
            target: ["bundle_id": resolvedBundle, "window_id": obs.windowId, "title": obs.title],
            kind: "read",
            effect: "read",
            decision: "allowed",
            result: "ok",
            screenshots: []
        ) {
            return ("audit_unavailable", "", ["reason": "audit_write_failed"])
        }
        if let err = touch(session) { return err }
        let orderedEls = obs.elementOrder.compactMap { obs.elementsByRef[$0] }
        return ("ok", "", [
            "observation_id": obs.observationId,
            "bundle_id": obs.bundleId,
            "pid": obs.pid,
            "window_id": obs.windowId,
            "title": obs.title,
            "snapshot_hash": obs.snapshotHash,
            "elements": orderedEls,
            "windows": safeWindows,
            "focused_element": focusedSafe,
            "menu_bar": menuBar,
            "delta": delta,
            "secure_field_count": obs.secureRects.count,
            "active_indicator": activeIndicatorText,
        ])
    }

    private func handleWait(_ session: NativeSession, body: [String: Any]) -> (String, String, [String: Any]) {
        if let err = validateActiveSession(session) { return err }
        if let denied = validateReadTarget(session, bundleId: body["bundle_id"], toolName: "desktop.wait") {
            return denied
        }
        let bundleId = body["bundle_id"] as! String
        guard let condition = body["condition"] as? String,
              ["text_appears", "element_appears", "element_gone", "window_appears"].contains(condition) else {
            return ("bad_request", "", ["reason": "invalid_condition"])
        }
        guard let query = body["query"] as? [String: Any] else {
            return ("bad_request", "", ["reason": "query_required"])
        }
        let qText = query["text"] as? String
        let qRole = query["role"] as? String
        let qName = query["name"] as? String
        if query["text"] != nil && qText == nil && !(query["text"] is NSNull) {
            return ("bad_request", "", ["reason": "invalid_query_text"])
        }
        if query["role"] != nil && qRole == nil && !(query["role"] is NSNull) {
            return ("bad_request", "", ["reason": "invalid_query_role"])
        }
        if query["name"] != nil && qName == nil && !(query["name"] is NSNull) {
            return ("bad_request", "", ["reason": "invalid_query_name"])
        }
        if condition != "window_appears" {
            let nonEmpty = [qText, qRole, qName].contains { !($0?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ?? true) }
            if !nonEmpty {
                return ("bad_request", "", ["reason": "query_empty"])
            }
        }
        let timeoutMs: Int
        if let rawT = body["timeout_ms"] {
            guard let t = asDouble(rawT) else { return ("bad_request", "", ["reason": "invalid_timeout_ms"]) }
            timeoutMs = Int(t)
        } else {
            timeoutMs = 5000
        }
        if timeoutMs < 50 || timeoutMs > 30000 {
            return ("bad_request", "", ["reason": "timeout_ms_out_of_range"])
        }
        let pollIntervalMs: Int
        if let rawP = body["poll_interval_ms"] {
            guard let p = asDouble(rawP) else { return ("bad_request", "", ["reason": "invalid_poll_interval_ms"]) }
            pollIntervalMs = min(max(Int(p), 20), 2000)
        } else {
            pollIntervalMs = 250
        }
        let resolvedWid = asInt(body["window_id"])

        let started = ProcessInfo.processInfo.systemUptime
        let deadline = started + Double(timeoutMs) / 1000.0
        var polls = 0

        while true {
            if session.isStopped() {
                return ("forbidden", "", ["reason": "session_revoked"])
            }
            polls += 1
            if condition == "window_appears" {
                let windows = listWindowsPayload(extraBrowsers: [])
                let norm = normalizeBundleId(bundleId)
                let matchedWin = windows.first { win in
                    if normalizeBundleId(win["bundle_id"] as? String) != norm { return false }
                    if let wid = resolvedWid, ((win["window_id"] as? Int) ?? -1) != wid { return false }
                    let wt = ((win["title"] as? String) ?? "").lowercased()
                    if let qt = qText, !qt.isEmpty, !wt.contains(qt.lowercased()) { return false }
                    if let qn = qName, !qn.isEmpty, !wt.contains(qn.lowercased()) { return false }
                    return true
                }
                if let mw = matchedWin {
                    let wid = (mw["window_id"] as? Int) ?? 0
                    helperLock.lock()
                    let rawResp = helper.observe(params: ["bundle_id": bundleId, "window_id": wid])
                    helperLock.unlock()
                    let raw = (rawResp["result"] as? [String: Any]) ?? [
                        "bundle_id": (mw["bundle_id"] as? String) ?? bundleId,
                        "pid": (mw["pid"] as? Int) ?? 0,
                        "window_id": wid,
                        "title": (mw["title"] as? String) ?? "",
                        "elements": [[String: Any]](),
                    ]
                    let obs = createObservation(
                        sessionId: session.sessionId,
                        bundleId: (raw["bundle_id"] as? String) ?? bundleId,
                        pid: (raw["pid"] as? Int) ?? 0,
                        windowId: (raw["window_id"] as? Int) ?? wid,
                        title: (raw["title"] as? String) ?? "",
                        rawElements: (raw["elements"] as? [[String: Any]]) ?? []
                    )
                    let elapsedMs = Int((ProcessInfo.processInfo.systemUptime - started) * 1000.0)
                    if !writeAuditFailClosed(
                        sessionId: session.sessionId,
                        seq: nextSeq(session),
                        tool: "desktop.wait",
                        arguments: ["bundle_id": obs.bundleId, "condition": condition, "timeout_ms": timeoutMs],
                        target: ["bundle_id": obs.bundleId, "window_id": obs.windowId],
                        kind: "read",
                        effect: "read",
                        decision: "allowed",
                        result: "ok",
                        screenshots: [],
                        durationMs: elapsedMs
                    ) {
                        return ("audit_unavailable", "", ["reason": "audit_write_failed"])
                    }
                    if let err = touch(session) { return err }
                    return ("ok", "", [
                        "matched": true,
                        "condition": condition,
                        "observation_id": obs.observationId,
                        "bundle_id": obs.bundleId,
                        "window_id": obs.windowId,
                        "title": obs.title,
                        "matched_ref": NSNull(),
                        "elements": obs.elementOrder.compactMap { obs.elementsByRef[$0] },
                        "elapsed_ms": elapsedMs,
                        "polls": polls,
                        "active_indicator": activeIndicatorText,
                    ])
                }
            } else {
                var obsParams: [String: Any] = ["bundle_id": bundleId]
                if let wid = resolvedWid { obsParams["window_id"] = wid }
                helperLock.lock()
                let rawResp = helper.observe(params: obsParams)
                helperLock.unlock()
                if (rawResp["ok"] as? Bool) == true, let raw = rawResp["result"] as? [String: Any] {
                    let obs = createObservation(
                        sessionId: session.sessionId,
                        bundleId: (raw["bundle_id"] as? String) ?? bundleId,
                        pid: (raw["pid"] as? Int) ?? 0,
                        windowId: (raw["window_id"] as? Int) ?? 0,
                        title: (raw["title"] as? String) ?? "",
                        rawElements: (raw["elements"] as? [[String: Any]]) ?? []
                    )
                    let elements = obs.elementOrder.compactMap { obs.elementsByRef[$0] }
                    let matchedEl = findMatchingElement(
                        elements: elements,
                        windowTitle: obs.title,
                        condition: condition,
                        text: qText,
                        role: qRole,
                        name: qName
                    )
                    let satisfied = (condition == "element_gone") ? (matchedEl == nil) : (matchedEl != nil)
                    if satisfied {
                        let elapsedMs = Int((ProcessInfo.processInfo.systemUptime - started) * 1000.0)
                        if !writeAuditFailClosed(
                            sessionId: session.sessionId,
                            seq: nextSeq(session),
                            tool: "desktop.wait",
                            arguments: ["bundle_id": obs.bundleId, "condition": condition, "timeout_ms": timeoutMs],
                            target: ["bundle_id": obs.bundleId, "window_id": obs.windowId],
                            kind: "read",
                            effect: "read",
                            decision: "allowed",
                            result: "ok",
                            screenshots: [],
                            durationMs: elapsedMs
                        ) {
                            return ("audit_unavailable", "", ["reason": "audit_write_failed"])
                        }
                        if let err = touch(session) { return err }
                        return ("ok", "", [
                            "matched": true,
                            "condition": condition,
                            "observation_id": obs.observationId,
                            "bundle_id": obs.bundleId,
                            "window_id": obs.windowId,
                            "title": obs.title,
                            "matched_ref": matchedEl?["ref"] ?? NSNull(),
                            "matched_element": matchedEl ?? NSNull(),
                            "elements": elements,
                            "elapsed_ms": elapsedMs,
                            "polls": polls,
                            "active_indicator": activeIndicatorText,
                        ])
                    }
                }
            }

            let remaining = deadline - ProcessInfo.processInfo.systemUptime
            if remaining <= 0 {
                let elapsedMs = Int((ProcessInfo.processInfo.systemUptime - started) * 1000.0)
                bestEffortAudit(
                    sessionId: session.sessionId,
                    seq: nextSeq(session),
                    tool: "desktop.wait",
                    arguments: ["bundle_id": bundleId, "condition": condition, "timeout_ms": timeoutMs],
                    target: ["bundle_id": bundleId, "window_id": resolvedWid ?? NSNull()],
                    kind: "read",
                    effect: "read",
                    decision: "allowed",
                    result: "wait_timeout",
                    screenshots: [],
                    durationMs: elapsedMs
                )
                if let err = touch(session) { return err }
                return ("ok", "", [
                    "reason": "wait_timeout",
                    "matched": false,
                    "condition": condition,
                    "bundle_id": bundleId,
                    "elapsed_ms": elapsedMs,
                    "polls": polls,
                    "active_indicator": activeIndicatorText,
                ])
            }
            if session.waitInterruptible(seconds: min(Double(pollIntervalMs) / 1000.0, remaining)) {
                return ("forbidden", "", ["reason": "session_revoked"])
            }
        }
    }

    // MARK: Screenshot & Act

    private func collectExcludedWindows(
        sessionId: String,
        windows: [[String: Any]],
        excludeUngranted: Bool
    ) -> ([Int], [[String: Double]]) {
        var ids: [Int] = []
        var rects: [[String: Double]] = []
        for win in windows {
            let bid = (win["bundle_id"] as? String) ?? ""
            let isBr = isBrowserBundle(bid) || ((win["is_browser"] as? Bool) ?? false)
            let isForb = isForbiddenBundle(bid)
            let isUngranted = excludeUngranted && !hasReadGrant(sessionId, bundleId: bid)
            if isBr || isForb || isUngranted {
                ids.append((win["window_id"] as? Int) ?? 0)
                if let b = win["bounds"] as? [String: Any],
                   let x = asDouble(b["x"]), let y = asDouble(b["y"]),
                   let w = asDouble(b["width"]), let h = asDouble(b["height"]) {
                    rects.append(["x": x, "y": y, "width": w, "height": h])
                }
            }
        }
        return (ids, rects)
    }

    private func latestSecureRects(sessionId: String, bundleId: String?, windowId: Int?) -> [[String: Double]] {
        let now = Date().timeIntervalSince1970
        let norm = bundleId.map { normalizeBundleId($0) }
        stateLock.lock()
        let matches = observations.values.filter { obs in
            obs.sessionId == sessionId
                && obs.expiresAt > now
                && (norm == nil || normalizeBundleId(obs.bundleId) == norm!)
                && (windowId == nil || obs.windowId == windowId!)
        }
        stateLock.unlock()
        var out: [[String: Double]] = []
        for m in matches { out.append(contentsOf: m.secureRects) }
        return out
    }

    private func captureMaskedScreenshot(
        session: NativeSession,
        bundleId: String?,
        windowId: Int?,
        windows: [[String: Any]],
        excludeUngranted: Bool,
        extraMaskRects: [[String: Double]],
        seq: Int,
        suffix: String
    ) -> ([String: Any], String?)? {
        let (excludedIds, excludedRects) = collectExcludedWindows(
            sessionId: session.sessionId,
            windows: windows,
            excludeUngranted: excludeUngranted
        )
        let secRects = latestSecureRects(sessionId: session.sessionId, bundleId: bundleId, windowId: windowId)
        let allMasks = excludedRects + secRects + extraMaskRects

        var params: [String: Any] = [
            "exclude_window_ids": excludedIds,
            "mask_rects": allMasks,
        ]
        if let bid = bundleId { params["bundle_id"] = bid }
        if let wid = windowId { params["window_id"] = wid }

        helperLock.lock()
        let resp = helper.screenshot(params: params)
        helperLock.unlock()
        guard (resp["ok"] as? Bool) == true, let shot = resp["result"] as? [String: Any] else {
            return nil
        }

        var relPath: String? = nil
        if let b64 = shot["png_base64"] as? String, let pngData = Data(base64Encoded: b64) {
            let sessionDir = (auditDir as NSString).appendingPathComponent(session.sessionId)
            do {
                try ensureDir0700(sessionDir)
                let filename = String(format: "%04d-%@.png", seq, suffix)
                let filePath = (sessionDir as NSString).appendingPathComponent(filename)
                let fd = Darwin.open(filePath, O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW, 0o600)
                if fd >= 0 {
                    _ = Darwin.fchmod(fd, 0o600)
                    let ok = writeAllFD(fd, pngData)
                    _ = Darwin.fsync(fd)
                    Darwin.close(fd)
                    if ok {
                        relPath = "\(session.sessionId)/\(filename)"
                    }
                }
            } catch {
                return nil
            }
        }

        var payload: [String: Any] = [
            "redacted": true,
            "password_controls": true,
            "browser_windows_excluded": true,
            "excluded_window_ids": excludedIds,
            "masked_rects": allMasks,
            "width": (shot["width"] as? Int) ?? 0,
            "height": (shot["height"] as? Int) ?? 0,
            "screenshot_path": relPath ?? NSNull(),
        ]
        if let b64 = shot["png_base64"] as? String {
            payload["png_base64"] = b64
        }
        return (payload, relPath)
    }

    private func handleScreenshot(_ session: NativeSession, body: [String: Any]) -> (String, String, [String: Any]) {
        stateLock.lock()
        let paused = session.pausedForTakeover
        stateLock.unlock()
        if paused {
            return ("forbidden", "", ["reason": "operator_takeover_paused"])
        }
        var targetBundle: String? = nil
        if let rawB = body["bundle_id"], !(rawB is NSNull) {
            guard let s = rawB as? String, !s.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
                return ("bad_request", "", ["reason": "invalid_bundle_id"])
            }
            targetBundle = s.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        var targetWid: Int? = nil
        if let rawW = body["window_id"], !(rawW is NSNull) {
            guard let w = asInt(rawW) else { return ("bad_request", "", ["reason": "invalid_window_id"]) }
            targetWid = w
        }

        let windows = listWindowsPayload(extraBrowsers: [])
        if let wid = targetWid {
            guard let matched = windows.first(where: { (($0["window_id"] as? Int) ?? -1) == wid }) else {
                return ("bad_request", "", ["reason": "window_not_found", "window_id": wid])
            }
            let resolvedB = (matched["bundle_id"] as? String) ?? ""
            if let tb = targetBundle, normalizeBundleId(tb) != normalizeBundleId(resolvedB) {
                return ("forbidden", "", ["reason": "window_bundle_mismatch"])
            }
            targetBundle = resolvedB
        } else if let tb = targetBundle {
            if isBrowserBundle(tb) { return ("browser_app", "", ["excluded": true, "bundle_id": tb]) }
            if isForbiddenBundle(tb) { return ("forbidden", "", ["reason": "forbidden_app", "bundle_id": tb]) }
            if !hasReadGrant(session.sessionId, bundleId: tb) {
                return ("forbidden", "", ["reason": "read_grant_required", "bundle_id": tb])
            }
            guard let matched = windows.first(where: { normalizeBundleId($0["bundle_id"] as? String) == normalizeBundleId(tb) }) else {
                return ("bad_request", "", ["reason": "window_not_found", "bundle_id": tb])
            }
            targetWid = (matched["window_id"] as? Int) ?? 0
        }

        if let tb = targetBundle {
            if isBrowserBundle(tb) { return ("browser_app", "", ["excluded": true, "bundle_id": tb]) }
            if isForbiddenBundle(tb) { return ("forbidden", "", ["reason": "forbidden_app", "bundle_id": tb]) }
            if !hasReadGrant(session.sessionId, bundleId: tb) {
                return ("forbidden", "", ["reason": "read_grant_required", "bundle_id": tb])
            }
        }

        if !CGPreflightScreenCaptureAccess() {
            var h = healthPayload()
            h["driver"] = "macos"
            return ("desktop_unavailable", "", ["reason": "screen_recording_not_trusted", "health": h])
        }

        let excludeUngranted = (targetWid == nil)
        let seq = nextSeq(session)
        var payload: [String: Any]
        var relPath: String? = nil
        var shotSaved = true

        if let captured = captureMaskedScreenshot(
            session: session,
            bundleId: targetBundle,
            windowId: targetWid,
            windows: windows,
            excludeUngranted: excludeUngranted,
            extraMaskRects: [],
            seq: seq,
            suffix: "read"
        ) {
            payload = captured.0
            relPath = captured.1
        } else {
            shotSaved = false
            let (eIds, eRects) = collectExcludedWindows(sessionId: session.sessionId, windows: windows, excludeUngranted: excludeUngranted)
            payload = [
                "redacted": true,
                "password_controls": true,
                "browser_windows_excluded": true,
                "excluded_window_ids": eIds,
                "masked_rects": eRects,
                "screenshot_saved": false,
                "screenshot_path": NSNull(),
            ]
        }
        payload["screenshot_saved"] = shotSaved
        payload["active_indicator"] = activeIndicatorText

        if !writeAuditFailClosed(
            sessionId: session.sessionId,
            seq: seq,
            tool: "desktop.screenshot",
            arguments: ["bundle_id": targetBundle ?? NSNull(), "window_id": targetWid ?? NSNull()],
            target: ["bundle_id": targetBundle ?? NSNull(), "window_id": targetWid ?? NSNull()],
            kind: "read",
            effect: "read",
            decision: "allowed",
            result: "ok",
            screenshots: relPath != nil ? [relPath!] : []
        ) {
            return ("audit_unavailable", "", ["reason": "audit_write_failed"])
        }
        if let err = touch(session) { return err }
        return ("ok", "", payload)
    }

    private func handleAct(_ session: NativeSession, body: [String: Any]) -> (String, String, [String: Any]) {
        guard let actionName = body["action"] as? String,
              ["click", "type", "press", "hotkey", "select", "coordinate_click"].contains(actionName) else {
            return ("bad_request", "", ["reason": "invalid_action"])
        }

        var key: String? = nil
        if actionName == "press" || actionName == "hotkey" {
            var comboToCheck: Any? = nil
            if let rk = body["keys"] {
                comboToCheck = rk
            } else if let k = body["key"] as? String, let mods = body["modifiers"] as? [Any] {
                comboToCheck = mods + [k]
            } else if let k = body["key"] as? String {
                comboToCheck = k
            }
            if comboToCheck != nil && isBlockedKeyCombo(comboToCheck) {
                return ("dangerous_shortcut", "", ["reason": "dangerous_shortcut"])
            }
            if actionName == "hotkey" {
                return ("bad_request", "", ["reason": "unsupported_action"])
            }
            guard let rk = body["key"] as? String, allowedPressKeys.contains(rk) else {
                return ("bad_request", "", ["reason": "invalid_key"])
            }
            key = rk
        }

        guard let turnId = body["turn_id"] as? String, !turnId.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            return ("forbidden", "", ["reason": "turn_id_required"])
        }
        guard let obsId = body["observation_id"] as? String, !obsId.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            return ("forbidden", "", ["reason": "observation_id_required"])
        }

        let now = Date().timeIntervalSince1970
        stateLock.lock()
        let obs = observations[obsId]
        stateLock.unlock()
        guard let obs = obs, obs.sessionId == session.sessionId, obs.expiresAt > now else {
            return ("forbidden", "", ["reason": "observation_invalid_or_expired"])
        }
        if let reqB = body["bundle_id"] as? String, normalizeBundleId(reqB) != normalizeBundleId(obs.bundleId) {
            return ("forbidden", "", ["reason": "observation_bundle_mismatch"])
        }
        if let reqW = body["window_id"], !(reqW is NSNull) {
            guard let wi = asInt(reqW), wi == obs.windowId else {
                return ("forbidden", "", ["reason": "observation_window_mismatch"])
            }
        }
        if let denied = checkBundleAccess(obs.bundleId) {
            return (denied, "", ["reason": denied, "bundle_id": obs.bundleId])
        }

        let coordinateFallback = (actionName == "coordinate_click")
        var coordX: Double? = nil
        var coordY: Double? = nil
        if coordinateFallback || body["x"] != nil || body["y"] != nil {
            guard let x = asDouble(body["x"]), let y = asDouble(body["y"]) else {
                return ("bad_request", "", ["reason": "invalid_coordinates"])
            }
            coordX = x
            coordY = y
            guard let hit = hitTestPayload(x: x, y: y, extraBrowsers: []) else {
                return ("forbidden", "", ["reason": "coordinate_no_window"])
            }
            let hitB = (hit["bundle_id"] as? String) ?? ""
            if isBrowserBundle(hitB) || ((hit["is_browser"] as? Bool) ?? false) {
                return ("browser_app", "", ["reason": "browser_app", "bundle_id": hitB])
            }
            if isForbiddenBundle(hitB) {
                return ("forbidden", "", ["reason": "forbidden_app", "bundle_id": hitB])
            }
            if ((hit["window_id"] as? Int) ?? -1) != obs.windowId || normalizeBundleId(hitB) != normalizeBundleId(obs.bundleId) {
                return ("forbidden", "", ["reason": "coordinate_window_mismatch"])
            }
        }

        let ref = body["ref"] as? String
        var element: [String: Any]? = nil
        var liveBefore: [String: Any]? = nil
        if !coordinateFallback {
            guard let r = ref, !r.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
                return ("forbidden", "", ["reason": "ref_required"])
            }
            guard let el = obs.elementsByRef[r] else {
                return ("no_effect", "", ["reason": "element_not_found", "ref": r])
            }
            element = el
            helperLock.lock()
            let rr = helper.rereadElement(params: ["pid": obs.pid, "window_id": obs.windowId, "ref": r])
            helperLock.unlock()
            guard (rr["ok"] as? Bool) == true,
                  let res = rr["result"] as? [String: Any],
                  (res["found"] as? Bool) == true,
                  let lb = res["element"] as? [String: Any] else {
                return ("no_effect", "", ["reason": "observation_stale", "ref": r])
            }
            if ((lb["role"] as? String) ?? "") != ((el["role"] as? String) ?? "") {
                return ("no_effect", "", ["reason": "observation_stale", "ref": r])
            }
            liveBefore = lb
        }

        let allowForeground = asBool(body["allow_foreground"]) ?? false
        let elRole = element?["role"] as? String
        let elSubrole = element?["subrole"] as? String
        let isSecure = (asBool(element?["is_secure"]) ?? false)
        let inForm = (asBool(element?["in_form"]) ?? false)
        let effect = classifyAxEffect(
            role: elRole,
            action: actionName,
            subrole: elSubrole,
            isSecure: isSecure,
            key: key,
            inForm: inForm
        )
        let needsConfirm = requiresOperatorConfirmation(
            effect: effect,
            isSecure: isSecure,
            allowForeground: allowForeground,
            coordinateFallback: coordinateFallback
        )

        var redactedParams: [String: Any] = [:]
        var bindingParams: [String: Any] = [:]
        if let rawText = body["text"] as? String {
            if isSecure {
                redactedParams["text"] = redactedValueText
                bindingParams["text_sha256"] = sha256Hex(rawText)
            } else {
                redactedParams["text"] = rawText
                bindingParams["text"] = rawText
            }
        }
        if let k = key {
            redactedParams["key"] = k
            bindingParams["key"] = k
        }
        if let opt = body["option"] {
            redactedParams["option"] = opt
            bindingParams["option"] = opt
        }
        if coordinateFallback, let x = coordX, let y = coordY {
            redactedParams["x"] = x
            redactedParams["y"] = y
            bindingParams["x"] = x
            bindingParams["y"] = y
        }

        let bindPayload: [String: Any] = [
            "session_id": session.sessionId,
            "observation_id": obs.observationId,
            "snapshot_hash": obs.snapshotHash,
            "bundle_id": normalizeBundleId(obs.bundleId),
            "window_id": obs.windowId,
            "action": actionName,
            "ref": ref ?? NSNull(),
            "params": bindingParams,
            "allow_foreground": allowForeground,
        ]
        let bindingHash = sha256Hex(canonicalJSONString(bindPayload) ?? "")
        let confId = body["confirmation_id"] as? String
        let hasControl = hasControlGrant(session.sessionId, bundleId: obs.bundleId, turnId: turnId)

        if needsConfirm {
            var consumed = false
            if let cid = confId {
                stateLock.lock()
                if let c = confirmations[cid],
                   c.sessionId == session.sessionId,
                   c.confirmed,
                   !c.consumed,
                   c.expiresAt > now,
                   constantTimeEqual(c.bindingHash, bindingHash) {
                    c.consumed = true
                    consumed = true
                }
                stateLock.unlock()
            }
            if !consumed {
                if !hasControl {
                    return ("forbidden", "", ["reason": "control_grant_required", "bundle_id": obs.bundleId, "turn_id": turnId])
                }
                let pending = PendingConfirmation(
                    confirmationId: "conf_\(randomHexId(byteCount: 12))",
                    sessionId: session.sessionId,
                    observationId: obs.observationId,
                    bindingHash: bindingHash,
                    effect: effect,
                    bundleId: obs.bundleId,
                    windowId: obs.windowId,
                    ref: ref,
                    role: elRole,
                    isSecure: isSecure,
                    requiresForeground: allowForeground,
                    createdAt: now,
                    expiresAt: now + defaultConfirmationTTLS
                )
                stateLock.lock()
                confirmations[pending.confirmationId] = pending
                stateLock.unlock()
                return ("forbidden", "", [
                    "reason": "confirmation_required",
                    "confirmation_id": pending.confirmationId,
                    "binding_hash": bindingHash,
                    "observation_id": obs.observationId,
                    "effect": effect,
                    "bundle_id": obs.bundleId,
                    "window_id": obs.windowId,
                    "ref": ref ?? NSNull(),
                    "role": elRole ?? NSNull(),
                    "is_secure": isSecure,
                    "requires_foreground": allowForeground,
                    "active_indicator": activeIndicatorText,
                ])
            }
        } else if !hasControl {
            return ("forbidden", "", ["reason": "control_grant_required", "bundle_id": obs.bundleId, "turn_id": turnId])
        }

        // Operator takeover check before foreground actions.
        stateLock.lock()
        let paused = session.pausedForTakeover
        stateLock.unlock()
        if paused {
            return ("forbidden", "", ["reason": "operator_takeover_paused"])
        }
        if allowForeground {
            let idle = CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: CGEventType(rawValue: UInt32.max)!)
            if idle < 0.5 {
                stateLock.lock()
                session.pausedForTakeover = true
                stateLock.unlock()
                return ("forbidden", "", ["reason": "operator_takeover_paused"])
            }
        }

        if !AXIsProcessTrusted() {
            var h = healthPayload()
            h["driver"] = "macos"
            return ("desktop_unavailable", "", ["reason": "accessibility_not_trusted", "health": h])
        }
        if session.isStopped() {
            return ("forbidden", "", ["reason": "session_revoked"])
        }

        // Fail-closed mandatory BEFORE screenshot & audit preflight.
        let seq = nextSeq(session)
        let windows = listWindowsPayload(extraBrowsers: [])
        guard let beforeShot = captureMaskedScreenshot(
            session: session,
            bundleId: obs.bundleId,
            windowId: obs.windowId,
            windows: windows,
            excludeUngranted: false,
            extraMaskRects: obs.secureRects,
            seq: seq,
            suffix: "before"
        ), let beforeRel = beforeShot.1 else {
            return ("audit_unavailable", "", ["reason": "before_screenshot_failed"])
        }
        if !preflightAuditWritable() {
            return ("audit_unavailable", "", ["reason": "audit_unavailable"])
        }
        if session.isStopped() {
            return ("forbidden", "", ["reason": "session_revoked"])
        }

        var driverAction: [String: Any] = [
            "action": actionName,
            "bundle_id": obs.bundleId,
            "pid": obs.pid,
            "window_id": obs.windowId,
            "ref": ref ?? "",
            "allow_foreground": allowForeground,
        ]
        if let t = body["text"] { driverAction["text"] = t }
        if let k = key { driverAction["key"] = k }
        if let o = body["option"] { driverAction["option"] = o }
        if coordinateFallback, let x = coordX, let y = coordY {
            driverAction["x"] = x
            driverAction["y"] = y
        }

        let t0 = ProcessInfo.processInfo.systemUptime
        helperLock.lock()
        let actResp = helper.act(params: driverAction)
        helperLock.unlock()
        let durationMs = max(0, Int((ProcessInfo.processInfo.systemUptime - t0) * 1000.0))

        if session.isStopped() {
            helperLock.lock()
            _ = helper.releaseInputs()
            helperLock.unlock()
            return ("forbidden", "", ["reason": "session_revoked"])
        }
        let driverResult = (actResp["result"] as? [String: Any]) ?? [:]
        if (driverResult["requires_foreground"] as? Bool) == true && !allowForeground {
            return ("forbidden", "", [
                "reason": "foreground_required",
                "effect": effect,
                "observation_id": obs.observationId,
                "bundle_id": obs.bundleId,
                "ref": ref ?? NSNull(),
            ])
        }

        var changed = (driverResult["changed"] as? Bool) ?? true
        if !coordinateFallback, let r = ref {
            helperLock.lock()
            let rr = helper.rereadElement(params: ["pid": obs.pid, "window_id": obs.windowId, "ref": r])
            helperLock.unlock()
            let liveAfter = ((rr["result"] as? [String: Any])?["element"] as? [String: Any])
            changed = elementStateChanged(liveBefore, liveAfter)
        }

        guard let afterShot = captureMaskedScreenshot(
            session: session,
            bundleId: obs.bundleId,
            windowId: obs.windowId,
            windows: listWindowsPayload(extraBrowsers: []),
            excludeUngranted: false,
            extraMaskRects: obs.secureRects,
            seq: seq,
            suffix: "after"
        ), let afterRel = afterShot.1 else {
            return ("audit_unavailable", "", ["reason": "after_screenshot_failed"])
        }

        let driverOk = (actResp["ok"] as? Bool) == true && ((driverResult["ok"] as? Bool) ?? true)
        let resultCode = (driverOk && changed) ? "ok" : "no_effect"
        let deliveryPath = (driverResult["delivery_path"] as? String) ?? (allowForeground ? "foreground_confirmed" : "ax")

        var auditArgs: [String: Any] = [
            "action": actionName,
            "bundle_id": obs.bundleId,
            "window_id": obs.windowId,
            "observation_id": obs.observationId,
            "ref": ref ?? NSNull(),
            "turn_id": turnId,
            "allow_foreground": allowForeground,
            "delivery_path": deliveryPath,
        ]
        for (k, v) in redactedParams { auditArgs[k] = v }

        let auditOk = writeAuditFailClosed(
            sessionId: session.sessionId,
            seq: seq,
            tool: "desktop.\(actionName)",
            arguments: auditArgs,
            target: [
                "bundle_id": obs.bundleId,
                "window_id": obs.windowId,
                "ref": ref ?? NSNull(),
                "role": elRole ?? NSNull(),
                "title": (element?["title"] as? String) ?? NSNull(),
            ],
            kind: "write",
            effect: effect,
            decision: needsConfirm ? "confirmed" : "allowed",
            result: resultCode,
            screenshots: [beforeRel, afterRel],
            confirmationId: confId,
            durationMs: durationMs
        )
        if !auditOk {
            return ("audit_unavailable", "", ["reason": "audit_write_failed"])
        }
        if let err = touch(session) { return err }
        return (resultCode, "", [
            "effect": effect,
            "changed": changed,
            "delivery_path": deliveryPath,
            "redacted": isSecure,
            "bundle_id": obs.bundleId,
            "window_id": obs.windowId,
            "ref": ref ?? NSNull(),
            "before_screenshot": beforeRel,
            "after_screenshot": afterRel,
            "active_indicator": activeIndicatorText,
        ])
    }

    // MARK: Audit

    private func preflightAuditWritable() -> Bool {
        do {
            try ensureDir0700(auditDir)
            let auditFile = (auditDir as NSString).appendingPathComponent("audit.jsonl")
            let fd = Darwin.open(auditFile, O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW, 0o600)
            if fd < 0 { return false }
            Darwin.close(fd)
            return true
        } catch {
            return false
        }
    }

    private func writeAuditFailClosed(
        sessionId: String,
        seq: Int,
        tool: String,
        arguments: [String: Any],
        target: [String: Any]?,
        kind: String,
        effect: String,
        decision: String,
        result: String,
        screenshots: [String],
        confirmationId: String? = nil,
        durationMs: Int? = nil
    ) -> Bool {
        let record: [String: Any] = [
            "session_id": sessionId,
            "seq": seq,
            "tool": tool,
            "arguments": arguments,
            "target": target ?? NSNull(),
            "kind": kind,
            "effect": effect,
            "level": kind == "write" ? "external" : "inside",
            "decision": decision,
            "confirmation_id": confirmationId ?? NSNull(),
            "result": result,
            "screenshots": screenshots,
            "duration_ms": durationMs ?? NSNull(),
            "created_at": isoFormatter.string(from: Date()),
        ]
        guard let raw = try? JSONSerialization.data(withJSONObject: record, options: [.sortedKeys]) else {
            return false
        }
        var line = raw
        line.append(0x0A)
        auditLock.lock()
        defer { auditLock.unlock() }
        do {
            try ensureDir0700(auditDir)
            let auditFile = (auditDir as NSString).appendingPathComponent("audit.jsonl")
            let fd = Darwin.open(auditFile, O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW, 0o600)
            if fd < 0 { return false }
            defer { Darwin.close(fd) }
            _ = Darwin.fchmod(fd, 0o600)
            let ok = writeAllFD(fd, line)
            _ = Darwin.fsync(fd)
            return ok
        } catch {
            return false
        }
    }

    private func bestEffortAudit(
        sessionId: String,
        seq: Int,
        tool: String,
        arguments: [String: Any],
        target: [String: Any]?,
        kind: String,
        effect: String,
        decision: String,
        result: String,
        screenshots: [String],
        durationMs: Int? = nil
    ) {
        _ = writeAuditFailClosed(
            sessionId: sessionId,
            seq: seq,
            tool: tool,
            arguments: arguments,
            target: target,
            kind: kind,
            effect: effect,
            decision: decision,
            result: result,
            screenshots: screenshots,
            durationMs: durationMs
        )
    }

    private func pruneAuditDir() {
        let fm = FileManager.default
        guard let enumerator = fm.enumerator(atPath: auditDir) else { return }
        let cutoff = Date().addingTimeInterval(-Double(defaultRetentionDays) * 86400.0)
        var kept: [(Date, Int64, String)] = []
        while let rel = enumerator.nextObject() as? String {
            guard rel.hasSuffix(".png") else { continue }
            let full = (auditDir as NSString).appendingPathComponent(rel)
            guard let attrs = try? fm.attributesOfItem(atPath: full),
                  let mtime = attrs[.modificationDate] as? Date,
                  let size = (attrs[.size] as? NSNumber)?.int64Value else { continue }
            if mtime < cutoff {
                try? fm.removeItem(atPath: full)
            } else {
                kept.append((mtime, size, full))
            }
        }
        var total = kept.reduce(Int64(0)) { $0 + $1.1 }
        if total > defaultMaxAuditBytes {
            kept.sort { $0.0 < $1.0 }
            for item in kept {
                if total <= defaultMaxAuditBytes { break }
                try? fm.removeItem(atPath: item.2)
                total -= item.1
            }
        }
    }
}

private func parseServeArgs(_ args: [String]) -> (socketPath: String, stateDir: String, auditDir: String, idleTimeoutS: Double) {
    let defaultState = (NSHomeDirectory() as NSString).appendingPathComponent(".looper/desktop-service")
    var stateDir: String? = nil
    var socketPath: String? = nil
    var auditDir: String? = nil
    var idleTimeoutS: Double = defaultIdleTimeoutS

    var i = 1
    while i < args.count {
        let arg = args[i]
        if arg == "--state-dir", i + 1 < args.count {
            stateDir = (args[i + 1] as NSString).expandingTildeInPath
            i += 2
        } else if arg == "--socket", i + 1 < args.count {
            socketPath = (args[i + 1] as NSString).expandingTildeInPath
            i += 2
        } else if arg == "--audit-dir", i + 1 < args.count {
            auditDir = (args[i + 1] as NSString).expandingTildeInPath
            i += 2
        } else if arg == "--idle-timeout", i + 1 < args.count {
            if let v = Double(args[i + 1]), v > 0 { idleTimeoutS = v }
            i += 2
        } else {
            i += 1
        }
    }

    let resolvedState = stateDir ?? defaultState
    let resolvedSocket = socketPath ?? (resolvedState as NSString).appendingPathComponent("desktop.sock")
    let resolvedAudit = auditDir ?? (resolvedState as NSString).appendingPathComponent("audit")
    return (resolvedSocket, resolvedState, resolvedAudit, idleTimeoutS)
}

private func runMain() {
    let args = CommandLine.arguments
    if args.contains("--self-check") {
        writeJSONLine(healthPayload())
        exit(0)
    }
    if args.contains("--request-permissions") {
        writeJSONLine(requestPermissionsPayload())
        exit(0)
    }
    if args.contains("--serve") {
        let cfg = parseServeArgs(args)
        let server = NativeDesktopServer(
            socketPath: cfg.socketPath,
            stateDir: cfg.stateDir,
            auditDir: cfg.auditDir,
            idleTimeoutS: cfg.idleTimeoutS
        )
        exit(server.startAndRun())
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
        case "request_permissions":
            response = ["ok": true, "result": requestPermissionsPayload()]
        case "list_windows":
            response = [
                "ok": true,
                "result": [
                    "windows": listWindowsPayload(
                        extraBrowsers: parseBundleSet(params, key: "extra_browser_bundle_ids"),
                        extraForbidden: parseBundleSet(params, key: "extra_forbidden_bundle_ids")
                    )
                ],
            ]
        case "hit_test":
            let x = (params["x"] as? NSNumber)?.doubleValue ?? 0.0
            let y = (params["y"] as? NSNumber)?.doubleValue ?? 0.0
            if let hit = hitTestPayload(
                x: x,
                y: y,
                extraBrowsers: parseBundleSet(params, key: "extra_browser_bundle_ids"),
                extraForbidden: parseBundleSet(params, key: "extra_forbidden_bundle_ids")
            ) {
                response = ["ok": true, "result": ["window": hit]]
            } else {
                response = ["ok": true, "result": ["window": NSNull()]]
            }
        case "observe":
            response = state.observe(params: params)
        case "get_app_state":
            response = state.getAppState(params: params)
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
