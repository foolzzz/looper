import Foundation

/// Parsed Simulator-only launch arguments used by automated visual verification runs
/// (`scripts/ios/sim_mode_m.py`) to pair directly against a local loopback server and
/// open a deterministic tab.
///
/// NOTE: Runtime consumption of this config is strictly gated behind `#if targetEnvironment(simulator)`
/// so physical iOS builds expose zero test-hook surface.
public struct SimulatorLaunchConfig: Sendable, Equatable {
    public static let serverURLFlag = "--looper-sim-server-url"
    public static let deviceIdFlag = "--looper-sim-device-id"
    public static let deviceTokenFlag = "--looper-sim-device-token"
    public static let initialTabFlag = "--looper-sim-initial-tab"
    public static let localeFlag = "--looper-sim-locale"
    public static let openSwitcherFlag = "--looper-sim-open-switcher"
    public static let workbenchGroupingFlag = "--looper-sim-workbench-grouping"

    public let serverURL: URL?
    public let deviceId: String?
    public let deviceToken: String?
    public let initialTab: AppTab?
    public let localeOverride: LooperLanguagePreference?
    public let openSessionSwitcher: Bool
    public let workbenchGrouping: WorkbenchGroupingMode?

    public init(
        serverURL: URL? = nil,
        deviceId: String? = nil,
        deviceToken: String? = nil,
        initialTab: AppTab? = nil,
        localeOverride: LooperLanguagePreference? = nil,
        openSessionSwitcher: Bool = false,
        workbenchGrouping: WorkbenchGroupingMode? = nil
    ) {
        self.serverURL = serverURL
        self.deviceId = deviceId
        self.deviceToken = deviceToken
        self.initialTab = initialTab
        self.localeOverride = localeOverride
        self.openSessionSwitcher = openSessionSwitcher
        self.workbenchGrouping = workbenchGrouping
    }

    /// True when both loopback server URL and device token are provided for auto-pairing.
    public var hasServerPairing: Bool {
        guard serverURL != nil, let token = deviceToken, !token.isEmpty else {
            return false
        }
        return true
    }

    /// Parses Simulator verification launch arguments (`--looper-sim-*`) from `ProcessInfo.processInfo.arguments`.
    /// Returns `nil` when none of the recognized flags produce a valid configuration field.
    public static func parse(arguments: [String]) -> SimulatorLaunchConfig? {
        var rawServerURL: String?
        var rawDeviceId: String?
        var rawDeviceToken: String?
        var rawInitialTab: String?
        var rawLocale: String?
        var openSwitcher = false
        var rawWorkbenchGrouping: String?

        var index = 0
        while index < arguments.count {
            let arg = arguments[index]
            if let value = extractValue(flag: serverURLFlag, arguments: arguments, index: &index) {
                rawServerURL = value
            } else if let value = extractValue(flag: deviceIdFlag, arguments: arguments, index: &index) {
                rawDeviceId = value
            } else if let value = extractValue(flag: deviceTokenFlag, arguments: arguments, index: &index) {
                rawDeviceToken = value
            } else if let value = extractValue(flag: initialTabFlag, arguments: arguments, index: &index) {
                rawInitialTab = value
            } else if let value = extractValue(flag: localeFlag, arguments: arguments, index: &index) {
                rawLocale = value
            } else if let flagValue = extractBoolFlag(flag: openSwitcherFlag, arguments: arguments, index: &index) {
                openSwitcher = flagValue
            } else if let value = extractValue(flag: workbenchGroupingFlag, arguments: arguments, index: &index) {
                rawWorkbenchGrouping = value
            } else {
                _ = arg
                index += 1
            }
        }

        let validatedURL: URL?
        if let rawServerURL, !rawServerURL.isEmpty {
            validatedURL = try? ServerProfile.validateAndNormalizeURL(
                rawServerURL,
                allowLoopback: true
            )
        } else {
            validatedURL = nil
        }

        let cleanDeviceId = nonEmpty(rawDeviceId)
        let cleanToken = nonEmpty(rawDeviceToken)
        let parsedTab = rawInitialTab.flatMap(parseTab)
        let parsedLocale = rawLocale.flatMap(parseLocale)
        let parsedGrouping = rawWorkbenchGrouping.flatMap(parseWorkbenchGrouping)

        if validatedURL == nil
            && cleanDeviceId == nil
            && cleanToken == nil
            && parsedTab == nil
            && parsedLocale == nil
            && !openSwitcher
            && parsedGrouping == nil {
            return nil
        }

        return SimulatorLaunchConfig(
            serverURL: validatedURL,
            deviceId: cleanDeviceId,
            deviceToken: cleanToken,
            initialTab: parsedTab,
            localeOverride: parsedLocale,
            openSessionSwitcher: openSwitcher,
            workbenchGrouping: parsedGrouping
        )
    }

    private static func extractValue(flag: String, arguments: [String], index: inout Int) -> String? {
        let current = arguments[index]
        if current == flag {
            let nextIndex = index + 1
            if nextIndex < arguments.count {
                let candidate = arguments[nextIndex]
                if !candidate.hasPrefix("--") {
                    index += 2
                    return candidate.trimmingCharacters(in: .whitespacesAndNewlines)
                }
            }
            index += 1
            return nil
        }
        let prefix = flag + "="
        if current.hasPrefix(prefix) {
            index += 1
            return String(current.dropFirst(prefix.count)).trimmingCharacters(in: .whitespacesAndNewlines)
        }
        return nil
    }

    private static func extractBoolFlag(flag: String, arguments: [String], index: inout Int) -> Bool? {
        let current = arguments[index]
        if current == flag {
            let nextIndex = index + 1
            if nextIndex < arguments.count,
               let parsed = parseBoolLiteral(arguments[nextIndex]) {
                index += 2
                return parsed
            }
            index += 1
            return true
        }
        let prefix = flag + "="
        if current.hasPrefix(prefix) {
            index += 1
            let raw = String(current.dropFirst(prefix.count))
            return parseBoolLiteral(raw) ?? false
        }
        return nil
    }

    private static func parseBoolLiteral(_ raw: String) -> Bool? {
        switch raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "1", "true", "yes":
            return true
        case "0", "false", "no":
            return false
        default:
            return nil
        }
    }

    private static func nonEmpty(_ value: String?) -> String? {
        guard let trimmed = value?.trimmingCharacters(in: .whitespacesAndNewlines), !trimmed.isEmpty else {
            return nil
        }
        return trimmed
    }

    private static func parseTab(_ raw: String) -> AppTab? {
        switch raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "inbox":
            return .inbox
        case "chat", "manager", "managerchat", "manager_chat":
            return .managerChat
        case "workbench":
            return .workbench
        case "servers":
            return .servers
        default:
            return nil
        }
    }

    private static func parseLocale(_ raw: String) -> LooperLanguagePreference? {
        LooperLanguagePreference(rawValue: raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased())
    }

    private static func parseWorkbenchGrouping(_ raw: String) -> WorkbenchGroupingMode? {
        WorkbenchGroupingMode(rawValue: raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased())
    }
}
