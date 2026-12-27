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
    let executablePath = Bundle.main.executablePath ?? CommandLine.arguments.first ?? ""
    let bundlePath = Bundle.main.bundlePath
    return [
        "ok": true,
        "status": (axTrusted && screenTrusted) ? "ok" : "permissions_missing",
        "platform": "darwin",
        "accessibility_trusted": axTrusted,
        "screen_recording_trusted": screenTrusted,
        "pid": Int(ProcessInfo.processInfo.processIdentifier),
        "bundle_id": selfBundle,
        "executable_path": executablePath,
        "bundle_path": bundlePath,
        "frontmost_bundle_id": frontmost,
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
        let requestedWindowId = (params["window_id"] as? NSNumber)?.intValue
        var targetPid = (params["pid"] as? NSNumber)?.int32Value ?? 0
        var resolvedBundle = requestedBundle
        var appWindows: [[String: Any]] = []
        var chosenWindow: [String: Any]? = nil

        for win in listWindowsPayload(extraBrowsers: extraBrowsers, extraForbidden: extraForbidden) {
            let bid = (win["bundle_id"] as? String) ?? ""
            let wid = (win["window_id"] as? Int) ?? 0
            let wpid = Int32((win["pid"] as? Int) ?? 0)
            if !requestedBundle.isEmpty && bid.lowercased() != requestedBundle.lowercased() {
                continue
            }
            if targetPid > 0 && wpid != targetPid {
                continue
            }
            if isBrowserBundle(bid, extra: extraBrowsers) {
                return ["ok": false, "code": "browser_app", "error": "browser windows are excluded"]
            }
            if isForbiddenBundle(bid, extra: extraForbidden) {
                return ["ok": false, "code": "forbidden", "error": "forbidden application"]
            }
            if targetPid == 0 {
                targetPid = wpid
            }
            if resolvedBundle.isEmpty {
                resolvedBundle = bid
            }
            let summary: [String: Any] = [
                "window_id": wid,
                "pid": Int(wpid),
                "bundle_id": bid,
                "title": (win["title"] as? String) ?? "",
                "bounds": (win["bounds"] as? [String: Double]) ?? [:],
                "layer": (win["layer"] as? Int) ?? 0,
            ]
            appWindows.append(summary)
            if let wantWid = requestedWindowId {
                if wid == wantWid {
                    chosenWindow = win
                }
            } else if chosenWindow == nil {
                chosenWindow = win
            }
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

        // Background AX inspection without bringing the target application to foreground.
        let appEl = AXUIElementCreateApplication(targetPid)
        var focusedPayload: [String: Any] = [:]
        var focusedRef: CFTypeRef?
        if AXUIElementCopyAttributeValue(appEl, kAXFocusedUIElementAttribute as CFString, &focusedRef) == .success,
           let rawFocused = focusedRef,
           CFGetTypeID(rawFocused) == AXUIElementGetTypeID() {
            focusedPayload = serializeAXElement(rawFocused as! AXUIElement, ref: "focused")
        }

        var menuTitles: [String] = []
        var menuBarRef: CFTypeRef?
        if AXUIElementCopyAttributeValue(appEl, kAXMenuBarAttribute as CFString, &menuBarRef) == .success,
           let rawMenuBar = menuBarRef,
           CFGetTypeID(rawMenuBar) == AXUIElementGetTypeID() {
            var menuChildrenRef: CFTypeRef?
            if AXUIElementCopyAttributeValue(rawMenuBar as! AXUIElement, kAXChildrenAttribute as CFString, &menuChildrenRef) == .success,
               let menuChildren = menuChildrenRef as? [AXUIElement] {
                for child in menuChildren.prefix(24) {
                    let t = axCopyString(child, kAXTitleAttribute)
                    if !t.isEmpty {
                        menuTitles.append(t)
                    }
                }
            }
        }

        var observeParams = params
        observeParams["bundle_id"] = resolvedBundle
        observeParams["pid"] = Int(targetPid)
        if let cw = chosenWindow, let wid = cw["window_id"] as? Int {
            observeParams["window_id"] = wid
        }
        let observed = observe(params: observeParams)
        guard (observed["ok"] as? Bool) == true,
              let obsResult = observed["result"] as? [String: Any] else {
            return observed
        }
        let frontmostBundle = NSWorkspace.shared.frontmostApplication?.bundleIdentifier ?? ""
        return [
            "ok": true,
            "result": [
                "bundle_id": obsResult["bundle_id"] ?? resolvedBundle,
                "pid": obsResult["pid"] ?? Int(targetPid),
                "window_id": obsResult["window_id"] ?? 0,
                "title": obsResult["title"] ?? "",
                "elements": obsResult["elements"] ?? [],
                "windows": appWindows,
                "focused_element": focusedPayload.isEmpty ? NSNull() : focusedPayload,
                "menu_bar_summary": menuTitles,
                "frontmost_bundle_id": frontmostBundle,
                "is_frontmost": frontmostBundle.lowercased() == resolvedBundle.lowercased(),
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
            if AXUIElementPerformAction(element, kAXConfirmAction as CFString) == .success
                || AXUIElementPerformAction(element, kAXPickAction as CFString) == .success {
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
                    // Stage 2: process-targeted CGEvent.postToPid without activating foreground or moving cursor.
                    if pid > 0,
                       let down = CGEvent(keyboardEventSource: nil, virtualKey: keyCode, keyDown: true),
                       let up = CGEvent(keyboardEventSource: nil, virtualKey: keyCode, keyDown: false) {
                        _ = AXUIElementSetAttributeValue(element, kAXFocusedAttribute as CFString, kCFBooleanTrue)
                        down.postToPid(pid)
                        up.postToPid(pid)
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
                if pid > 0,
                   let down = CGEvent(keyboardEventSource: nil, virtualKey: keyCode, keyDown: true),
                   let up = CGEvent(keyboardEventSource: nil, virtualKey: keyCode, keyDown: false) {
                    _ = AXUIElementSetAttributeValue(element, kAXFocusedAttribute as CFString, kCFBooleanTrue)
                    down.postToPid(pid)
                    up.postToPid(pid)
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
            // Stage 2: process-targeted unicode keyboard events via postToPid (no foreground steal, no cursor move).
            if pid > 0 && !text.isEmpty {
                let beforeVal = axCopyString(element, kAXValueAttribute)
                _ = AXUIElementSetAttributeValue(element, kAXFocusedAttribute as CFString, kCFBooleanTrue)
                var postedAny = false
                for scalar in text.utf16 {
                    var unit = scalar
                    if let down = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: true),
                       let up = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: false) {
                        down.keyboardSetUnicodeString(stringLength: 1, unicodeString: &unit)
                        up.keyboardSetUnicodeString(stringLength: 1, unicodeString: &unit)
                        down.postToPid(pid)
                        up.postToPid(pid)
                        postedAny = true
                    }
                }
                if postedAny {
                    let afterVal = axCopyString(element, kAXValueAttribute)
                    if afterVal != beforeVal {
                        return ["ok": true, "result": ["ok": true, "changed": true, "delivery_path": "post_to_pid"]]
                    }
                }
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
