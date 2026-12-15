import Foundation
#if os(iOS) && canImport(ActivityKit)
import ActivityKit
#endif

/// Live Activity content state synchronized via APNs `liveactivity` push updates.
/// Keys match `looper.agents.mobile_push.build_live_activity_payload()["aps"]["content-state"]`.
public struct LooperTaskActivityContentState: Codable, Hashable, Sendable {
    public let stepLabel: String
    public let progress: Double
    public let statusText: String
    public let needsYou: Bool
    public let updatedAt: Int

    public init(
        stepLabel: String,
        progress: Double,
        statusText: String,
        needsYou: Bool = false,
        updatedAt: Int = Int(Date().timeIntervalSince1970)
    ) {
        self.stepLabel = stepLabel
        self.progress = min(max(progress, 0.0), 1.0)
        self.statusText = statusText
        self.needsYou = needsYou
        self.updatedAt = updatedAt
    }

    public var clampedProgress: Double {
        min(max(progress, 0.0), 1.0)
    }

    public var percentComplete: Int {
        Int((clampedProgress * 100.0).rounded())
    }

    public var updatedDate: Date {
        Date(timeIntervalSince1970: TimeInterval(updatedAt))
    }
}

#if os(iOS) && canImport(ActivityKit)
/// Shared ActivityKit attributes for Looper Lock Screen Live Activities & Dynamic Island.
@available(iOS 16.1, *)
public struct LooperTaskActivityAttributes: ActivityAttributes, Sendable {
    public typealias ContentState = LooperTaskActivityContentState

    public let taskId: String
    public let taskName: String
    public let projectName: String?

    public init(
        taskId: String,
        taskName: String,
        projectName: String? = nil
    ) {
        self.taskId = taskId
        self.taskName = taskName
        self.projectName = projectName
    }
}
#else
/// Non-iOS mirror so `LooperKit` unit tests can verify ActivityKit state encoding/decoding on macOS.
public struct LooperTaskActivityAttributes: Codable, Hashable, Sendable {
    public typealias ContentState = LooperTaskActivityContentState

    public let taskId: String
    public let taskName: String
    public let projectName: String?

    public init(
        taskId: String,
        taskName: String,
        projectName: String? = nil
    ) {
        self.taskId = taskId
        self.taskName = taskName
        self.projectName = projectName
    }
}
#endif
