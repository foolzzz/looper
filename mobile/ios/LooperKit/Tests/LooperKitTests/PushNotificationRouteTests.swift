import Foundation
import Testing
@testable import LooperKit

@Suite("PushNotificationRoute APNs Parsing")
struct PushNotificationRouteTests {
    @Test("Parses gate_opened with nested looper dict and device_id")
    func gateOpenedPayload() {
        let userInfo: [AnyHashable: Any] = [
            "aps": ["alert": ["title": "Gate 待批", "body": "MR !3198"]],
            "looper": [
                "device_id": "dev-workmac0001",
                "event_kind": "gate_opened",
                "entity_id": "t-42:release-gate",
            ],
        ]
        let route = PushNotificationRoute.parse(userInfo: userInfo)
        #expect(route == PushNotificationRoute.gate(id: "t-42:release-gate", deviceId: "dev-workmac0001"))
    }

    @Test("Parses client_confirm payload")
    func clientConfirmPayload() {
        let userInfo: [AnyHashable: Any] = [
            "looper": [
                "device_id": "dev-homemac0002",
                "event_kind": "client_confirm",
                "entity_id": "cr-00112233445566778899aabb",
            ],
        ]
        let route = PushNotificationRoute.parse(userInfo: userInfo)
        #expect(route == PushNotificationRoute.clientRequest(id: "cr-00112233445566778899aabb", deviceId: "dev-homemac0002"))
    }

    @Test("Parses task_completed and cost_hold payloads")
    func taskCompletedAndCostHoldPayloads() {
        let completed: [AnyHashable: Any] = [
            "looper": [
                "device_id": "dev-111",
                "event_kind": "task_completed",
                "entity_id": "t-900",
            ],
        ]
        #expect(
            PushNotificationRoute.parse(userInfo: completed)
                == PushNotificationRoute.task(id: "t-900", deviceId: "dev-111")
        )

        let costHold: [AnyHashable: Any] = [
            "looper": [
                "device_id": "dev-222",
                "event_kind": "cost_hold",
                "entity_id": "t-901",
            ],
        ]
        #expect(
            PushNotificationRoute.parse(userInfo: costHold)
                == PushNotificationRoute.costHold(taskId: "t-901", deviceId: "dev-222")
        )
    }

    @Test("Returns nil for non-Looper APNs payloads or missing entity_id on entity routes")
    func invalidPayloads() {
        #expect(PushNotificationRoute.parse(userInfo: ["aps": ["badge": 1]]) == nil)
        #expect(
            PushNotificationRoute.parse(userInfo: [
                "looper": ["event_kind": "gate_opened", "entity_id": ""],
            ]) == nil
        )
    }
}
