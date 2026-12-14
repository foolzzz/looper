import SwiftUI
#if canImport(UIKit)
import UIKit
#endif

/// Adaptive Apple HIG visual tokens for Looper iOS.
public enum LooperTheme {
    public static let accent = Color.accentColor
    public static let success = Color(red: 0.16, green: 0.69, blue: 0.44)
    public static let warning = Color(red: 0.92, green: 0.58, blue: 0.11)
    public static let danger = Color(red: 0.87, green: 0.25, blue: 0.27)
    public static let info = Color(red: 0.22, green: 0.52, blue: 0.96)

    public static var background: Color {
        #if canImport(UIKit)
        Color(uiColor: .systemBackground)
        #else
        Color.clear
        #endif
    }

    public static var secondaryBackground: Color {
        #if canImport(UIKit)
        Color(uiColor: .secondarySystemBackground)
        #else
        Color.gray.opacity(0.12)
        #endif
    }

    public static var groupedBackground: Color {
        #if canImport(UIKit)
        Color(uiColor: .systemGroupedBackground)
        #else
        Color.gray.opacity(0.08)
        #endif
    }

    public static var cardBackground: Color {
        #if canImport(UIKit)
        Color(uiColor: .secondarySystemGroupedBackground)
        #else
        Color.gray.opacity(0.14)
        #endif
    }

    public static var separator: Color {
        #if canImport(UIKit)
        Color(uiColor: .separator)
        #else
        Color.gray.opacity(0.25)
        #endif
    }

    public static func statusColor(for status: String) -> Color {
        switch status.lowercased() {
        case "running", "in_progress", "active", "connected", "ok":
            return info
        case "completed", "accepted", "applied", "done":
            return success
        case "waiting", "waiting_user", "needs_you", "pending", "cost_hold", "awaiting_budget", "paused":
            return warning
        case "failed", "error", "revoked", "declined", "cancelled", "stopped":
            return danger
        default:
            return .secondary
        }
    }
}

/// Compact capsule badge for task, gate, and server status.
struct StatusPill: View {
    let text: String
    let color: Color

    init(_ text: String, color: Color? = nil) {
        self.text = text
        self.color = color ?? LooperTheme.statusColor(for: text)
    }

    var body: some View {
        Text(text.replacingOccurrences(of: "_", with: " ").capitalized)
            .font(.caption2.weight(.semibold))
            .foregroundStyle(color)
            .padding(.horizontal, 8)
            .padding(.vertical, 3)
            .background(color.opacity(0.14), in: Capsule())
    }
}

/// Subtle haptic feedback helper for thumb-zone actions and streaming completions.
@MainActor
enum LooperHaptics {
    static func impactLight() {
        #if canImport(UIKit)
        UIImpactFeedbackGenerator(style: .light).impactOccurred()
        #endif
    }

    static func impactMedium() {
        #if canImport(UIKit)
        UIImpactFeedbackGenerator(style: .medium).impactOccurred()
        #endif
    }

    static func success() {
        #if canImport(UIKit)
        UINotificationFeedbackGenerator().notificationOccurred(.success)
        #endif
    }

    static func warning() {
        #if canImport(UIKit)
        UINotificationFeedbackGenerator().notificationOccurred(.warning)
        #endif
    }

    static func error() {
        #if canImport(UIKit)
        UINotificationFeedbackGenerator().notificationOccurred(.error)
        #endif
    }
}
