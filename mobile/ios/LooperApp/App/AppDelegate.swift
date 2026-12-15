import Foundation
import LooperKit
import UserNotifications
#if canImport(UIKit)
import UIKit

/// Bridges APNs device token registration and notification tap deep-links into `LooperStore`.
final class AppDelegate: NSObject, UIApplicationDelegate, UNUserNotificationCenterDelegate, @unchecked Sendable {
    @MainActor var onDeviceToken: ((String, Bool) -> Void)?
    @MainActor var onPushRoute: ((PushNotificationRoute) -> Void)?

    @MainActor private var bufferedToken: (token: String, sandbox: Bool)?
    @MainActor private var bufferedRoute: PushNotificationRoute?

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
            UNUserNotificationCenter.current().removeDeliveredNotifications(withIdentifiers: [entityId])
            Task { @MainActor [weak self] in
                self?.onPushRoute?(route)
            }
            completionHandler(.newData)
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
        didReceive response: UNNotificationResponse
    ) async {
        let userInfo = response.notification.request.content.userInfo
        guard let route = PushNotificationRoute.parse(userInfo: userInfo) else { return }
        await MainActor.run { [weak self] in
            guard let self else { return }
            if let handler = self.onPushRoute {
                handler(route)
            } else {
                self.bufferedRoute = route
            }
        }
    }

    private func requestPushAuthorizationIfNeeded(
        application: UIApplication,
        center: UNUserNotificationCenter
    ) {
        center.requestAuthorization(options: [.alert, .badge, .sound]) { granted, _ in
            guard granted else { return }
            DispatchQueue.main.async {
                application.registerForRemoteNotifications()
            }
        }
    }

    private func registerNotificationCategories(center: UNUserNotificationCenter) {
        let openAction = UNNotificationAction(
            identifier: "LOOPER_OPEN",
            title: "Open in Looper",
            options: [.foreground]
        )
        let eventKinds = ["gate_opened", "client_confirm", "cost_hold", "desktop_approval", "task_completed"]
        let categories = Set(eventKinds.map { identifier in
            UNNotificationCategory(
                identifier: identifier,
                actions: [openAction],
                intentIdentifiers: [],
                options: []
            )
        })
        center.setNotificationCategories(categories)
    }
}
#endif
