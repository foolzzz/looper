import Foundation
import LooperKit
import UserNotifications
#if canImport(UIKit)
import UIKit

/// Bridges APNs device token registration, Face ID-authenticated lock-screen interactive approvals,
/// silent cross-device dismissal, and notification tap deep-links into `LooperStore`.
final class AppDelegate: NSObject, UIApplicationDelegate, UNUserNotificationCenterDelegate, @unchecked Sendable {
    @MainActor var onDeviceToken: ((String, Bool) -> Void)?
    @MainActor var onPushRoute: ((PushNotificationRoute) -> Void)?

    @MainActor private var bufferedToken: (token: String, sandbox: Bool)?
    @MainActor private var bufferedRoute: PushNotificationRoute?

    nonisolated private static let tokenStoreService = "dev.looper.ios.device-tokens"

    func application(
        _ application: UIApplication,
        didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]? = nil
    ) -> Bool {
        let center = UNUserNotificationCenter.current()
        center.delegate = self
        registerNotificationCategories(center: center)
        requestPushAuthorizationIfNeeded(application: application, center: center)
        return true
    }

    @MainActor
    func attachStore(_ store: LooperStore) {
        onDeviceToken = { [weak store] hexToken, isSandbox in
            guard let store else { return }
            Task { @MainActor in
                await store.registerAPNsToken(hexToken, sandbox: isSandbox)
            }
        }
        onPushRoute = { [weak store] route in
            guard let store else { return }
            Task { @MainActor in
                await store.handlePushNotification(route)
            }
        }

        if let buffered = bufferedToken {
            bufferedToken = nil
            onDeviceToken?(buffered.token, buffered.sandbox)
        }
        if let route = bufferedRoute {
            bufferedRoute = nil
            onPushRoute?(route)
        }
    }

    func application(
        _ application: UIApplication,
        didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data
    ) {
        let hexToken = deviceToken.map { String(format: "%02x", $0) }.joined()
        #if DEBUG
        let isSandbox = true
        #else
        let isSandbox = false
        #endif
        Task { @MainActor [weak self] in
            guard let self else { return }
            if let handler = self.onDeviceToken {
                handler(hexToken, isSandbox)
            } else {
                self.bufferedToken = (hexToken, isSandbox)
            }
        }
    }

    func application(
        _ application: UIApplication,
        didFailToRegisterForRemoteNotificationsWithError error: any Error
    ) {
        // Simulator and declined permissions reach here safely without crashing.
    }

    func application(
        _ application: UIApplication,
        didReceiveRemoteNotification userInfo: [AnyHashable: Any],
        fetchCompletionHandler completionHandler: @escaping (UIBackgroundFetchResult) -> Void
    ) {
        guard let route = PushNotificationRoute.parse(userInfo: userInfo) else {
            completionHandler(.noData)
            return
        }
        if case .dismiss(let entityId) = route.destination {
            let collapseId = route.collapseId
            let completion = SendableBox(completionHandler)
            Task { @MainActor [weak self] in
                await Self.clearNotificationsAndSyncBadge(
                    entityId: entityId,
                    collapseId: collapseId
                )
                self?.onPushRoute?(route)
                completion.value(.newData)
            }
            return
        }
        completionHandler(.noData)
    }

    // MARK: - UNUserNotificationCenterDelegate

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification
    ) async -> UNNotificationPresentationOptions {
        [.banner, .sound, .badge]
    }

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping () -> Void
    ) {
        let actionIdentifier = response.actionIdentifier
        let requestIdentifier = response.notification.request.identifier
        let userInfo = response.notification.request.content.userInfo
        let decision = InteractiveNotificationDecision.parse(
            actionIdentifier: actionIdentifier,
            userInfo: userInfo
        )
        let route = PushNotificationRoute.parse(userInfo: userInfo)
        let completion = SendableBox(completionHandler)

        if let decision {
            let router = PushNotificationDecisionRouter(
                profileStore: UserDefaultsServerProfileStore(),
                tokenStore: KeychainTokenStore(service: Self.tokenStoreService)
            )
            let collapseId = route?.collapseId
            Task { @MainActor [weak self] in
                let outcome = await router.execute(decision)
                switch outcome {
                case .executed:
                    await Self.clearNotificationsAndSyncBadge(
                        entityId: decision.entityId,
                        collapseId: collapseId,
                        extraRequestIdentifier: requestIdentifier
                    )
                    let dismissRoute = PushNotificationRoute.dismiss(
                        entityId: decision.entityId,
                        deviceId: decision.deviceId,
                        collapseId: collapseId
                    )
                    self?.onPushRoute?(dismissRoute)
                case .failed(let message):
                    await Self.scheduleDecisionFailureNotification(
                        decision: decision,
                        message: message
                    )
                case .skippedNoMatchingServer, .skippedReadOnlyDevice:
                    break
                }
                completion.value()
            }
            return
        }

        guard let route else {
            completionHandler()
            return
        }
        Task { @MainActor [weak self] in
            if let self {
                if let handler = self.onPushRoute {
                    handler(route)
                } else {
                    self.bufferedRoute = route
                }
            }
            completion.value()
        }
    }

    @MainActor
    private static func clearNotificationsAndSyncBadge(
        entityId: String,
        collapseId: String?,
        extraRequestIdentifier: String? = nil
    ) async {
        let center = UNUserNotificationCenter.current()
        var ids = PushNotificationDecisionRouter.dismissCandidateIdentifiers(
            forEntityId: entityId,
            collapseId: collapseId
        )
        if let extra = extraRequestIdentifier, !extra.isEmpty, !ids.contains(extra) {
            ids.append(extra)
        }

        let (resolvedIds, remainingCount) = await resolveDeliveredNotificationCleanup(
            entityId: entityId,
            initialIds: ids
        )

        center.removeDeliveredNotifications(withIdentifiers: resolvedIds)
        center.removePendingNotificationRequests(withIdentifiers: resolvedIds)
        try? await center.setBadgeCount(remainingCount)
    }

    private nonisolated static func scheduleDecisionFailureNotification(
        decision: InteractiveNotificationDecision,
        message: String
    ) async {
        let content = UNMutableNotificationContent()
        content.title = "Looper Approval Failed"
        let trimmed = message.trimmingCharacters(in: .whitespacesAndNewlines)
        content.body = trimmed.isEmpty
            ? "Your lock-screen approval could not be delivered. Open Looper to retry."
            : trimmed
        content.sound = .default
        let request = UNNotificationRequest(
            identifier: "looper.decision_failed.\(decision.entityId).\(UUID().uuidString)",
            content: content,
            trigger: nil
        )
        try? await UNUserNotificationCenter.current().add(request)
    }

    private nonisolated static func resolveDeliveredNotificationCleanup(
        entityId: String,
        initialIds: [String]
    ) async -> ([String], Int) {
        await withCheckedContinuation { continuation in
            UNUserNotificationCenter.current().getDeliveredNotifications { delivered in
                var ids = initialIds
                var remainingCount = 0
                for notification in delivered {
                    let reqId = notification.request.identifier
                    let parsed = PushNotificationRoute.parse(userInfo: notification.request.content.userInfo)
                    let matchesEntity = parsed?.entityId == entityId || ids.contains(reqId)
                    if matchesEntity {
                        if !ids.contains(reqId) {
                            ids.append(reqId)
                        }
                    } else {
                        remainingCount += 1
                    }
                }
                continuation.resume(returning: (ids, remainingCount))
            }
        }
    }

    private func requestPushAuthorizationIfNeeded(
        application: UIApplication,
        center: UNUserNotificationCenter
    ) {
        #if targetEnvironment(simulator)
        if SimulatorLaunchConfig.parse(arguments: ProcessInfo.processInfo.arguments) != nil {
            return
        }
        #endif
        center.requestAuthorization(options: [.alert, .badge, .sound]) { granted, _ in
            guard granted else { return }
            DispatchQueue.main.async {
                application.registerForRemoteNotifications()
            }
        }
    }

    private func registerNotificationCategories(center: UNUserNotificationCenter) {
        let approveGate = UNNotificationAction(
            identifier: NotificationActionID.approveGate,
            title: "Approve",
            options: [.authenticationRequired]
        )
        let rejectGate = UNNotificationAction(
            identifier: NotificationActionID.rejectGate,
            title: "Reject",
            options: [.authenticationRequired, .destructive]
        )
        let approveDesktopOnce = UNNotificationAction(
            identifier: NotificationActionID.approveDesktopOnce,
            title: "Approve Once",
            options: [.authenticationRequired]
        )
        let denyDesktop = UNNotificationAction(
            identifier: NotificationActionID.denyDesktop,
            title: "Deny",
            options: [.authenticationRequired, .destructive]
        )
        let openAction = UNNotificationAction(
            identifier: NotificationActionID.openInLooper,
            title: "Open in Looper",
            options: [.foreground]
        )

        let categories: Set<UNNotificationCategory> = [
            UNNotificationCategory(
                identifier: NotificationCategoryID.gateDecision,
                actions: [approveGate, rejectGate],
                intentIdentifiers: [],
                options: [.customDismissAction]
            ),
            UNNotificationCategory(
                identifier: NotificationCategoryID.gateOpenedAlias,
                actions: [approveGate, rejectGate, openAction],
                intentIdentifiers: [],
                options: [.customDismissAction]
            ),
            UNNotificationCategory(
                identifier: NotificationCategoryID.desktopApproval,
                actions: [approveDesktopOnce, denyDesktop],
                intentIdentifiers: [],
                options: [.customDismissAction]
            ),
            UNNotificationCategory(
                identifier: NotificationCategoryID.desktopApprovalAlias,
                actions: [approveDesktopOnce, denyDesktop, openAction],
                intentIdentifiers: [],
                options: [.customDismissAction]
            ),
            UNNotificationCategory(
                identifier: NotificationCategoryID.clientConfirm,
                actions: [openAction],
                intentIdentifiers: [],
                options: []
            ),
            UNNotificationCategory(
                identifier: NotificationCategoryID.costHold,
                actions: [openAction],
                intentIdentifiers: [],
                options: []
            ),
            UNNotificationCategory(
                identifier: NotificationCategoryID.taskCompleted,
                actions: [openAction],
                intentIdentifiers: [],
                options: []
            ),
        ]
        center.setNotificationCategories(categories)
    }
}

/// Transfers non-Sendable UIKit/UserNotifications completion closures across structured concurrency boundaries.
private final class SendableBox<T>: @unchecked Sendable {
    let value: T
    init(_ value: T) {
        self.value = value
    }
}
#endif
