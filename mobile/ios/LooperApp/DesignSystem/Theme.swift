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
        case "running", "in_progress", "working", "active", "connected", "ok":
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

/// Capsule badge indicating the active or configured transport path
/// (`Direct LAN`, `LAN HTTP` warning, `Direct HTTPS`, `Relay`, or `Host Offline`).
struct TransportBadge: View {
    let label: String
    let isPlaintextLAN: Bool
    let isOffline: Bool

    init(label: String, isPlaintextLAN: Bool = false, isOffline: Bool = false) {
        self.label = label
        self.isPlaintextLAN = isPlaintextLAN
        self.isOffline = isOffline
    }

    private var iconName: String {
        if isOffline || label == "Host Offline" {
            return "desktopcomputer.trianglebadge.exclamationmark"
        }
        if isPlaintextLAN || label == "LAN HTTP" {
            return "exclamationmark.shield.fill"
        }
        switch label {
        case "Direct LAN":
            return "wifi"
        case "Direct HTTPS":
            return "lock.fill"
        case "Relay":
            return "arrow.triangle.branch"
        default:
            return "network"
        }
    }

    private var color: Color {
        if isOffline || label == "Host Offline" {
            return LooperTheme.warning
        }
        if isPlaintextLAN || label == "LAN HTTP" {
            return LooperTheme.warning
        }
        switch label {
        case "Direct LAN":
            return LooperTheme.success
        case "Direct HTTPS":
            return LooperTheme.info
        case "Relay":
            return LooperTheme.accent
        default:
            return .secondary
        }
    }

    var body: some View {
        Label(label, systemImage: iconName)
            .font(.caption2.weight(.semibold))
            .foregroundStyle(color)
            .padding(.horizontal, 8)
            .padding(.vertical, 3)
            .background(color.opacity(0.14), in: Capsule())
    }
}

/// Non-destructive banner displayed when Relay reports `503 tunnel_offline` and no direct
/// endpoint is reachable. Preserves device pairing and offers a one-tap retry action.
struct HostOfflineBanner: View {
    let slug: String?
    let message: String
    let title: String?
    let retryTitle: String
    let isRetrying: Bool
    let onRetry: () -> Void

    init(
        slug: String?,
        message: String,
        title: String? = nil,
        retryTitle: String = "Retry",
        isRetrying: Bool,
        onRetry: @escaping () -> Void
    ) {
        self.slug = slug
        self.message = message
        self.title = title
        self.retryTitle = retryTitle
        self.isRetrying = isRetrying
        self.onRetry = onRetry
    }

    var body: some View {
        HStack(spacing: 10) {
            Image(systemName: "desktopcomputer.trianglebadge.exclamationmark")
                .foregroundStyle(LooperTheme.warning)
            VStack(alignment: .leading, spacing: 2) {
                Text(title ?? (slug.map { "Host '\($0)' Offline" } ?? "Host Offline"))
                    .font(.caption.weight(.semibold))
                Text(message)
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
            }
            Spacer(minLength: 4)
            Button {
                onRetry()
            } label: {
                if isRetrying {
                    ProgressView()
                        .controlSize(.mini)
                } else {
                    Text(retryTitle)
                }
            }
            .font(.caption.weight(.semibold))
            .buttonStyle(.borderedProminent)
            .tint(LooperTheme.warning)
            .controlSize(.mini)
            .disabled(isRetrying)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 8)
        .background(.ultraThinMaterial)
        .overlay(alignment: .bottom) {
            Divider()
        }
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
