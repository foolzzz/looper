import Foundation

/// User-selected UI and operator-chat language preference.
public enum LooperLanguagePreference: String, Codable, CaseIterable, Sendable, Equatable {
    case system
    case zh
    case en

    /// Resolves this preference into a canonical `"zh"` or `"en"` language code.
    public func resolvedCode(preferredLanguages: [String] = Locale.preferredLanguages) -> String {
        switch self {
        case .zh:
            return "zh"
        case .en:
            return "en"
        case .system:
            return (preferredLanguages.first?.lowercased().hasPrefix("zh") == true) ? "zh" : "en"
        }
    }

    /// True when the effective resolved language is Chinese (`"zh"`).
    public func isChinese(preferredLanguages: [String] = Locale.preferredLanguages) -> Bool {
        resolvedCode(preferredLanguages: preferredLanguages) == "zh"
    }
}

/// Grouping strategy for the mobile Workbench task & Fleet Pulse list.
public enum WorkbenchGroupingMode: String, Codable, CaseIterable, Sendable, Equatable {
    case status
    case project
    case bot
}
