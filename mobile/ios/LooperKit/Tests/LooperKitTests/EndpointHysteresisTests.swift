import Foundation
import Testing
@testable import LooperKit

@Suite("Endpoint Hysteresis Policy & Tracker")
struct EndpointHysteresisTests {

    private final class MutableClock: @unchecked Sendable {
        private let lock = NSLock()
        private var current: Date

        init(start: Date = Date(timeIntervalSince1970: 1_700_000_000)) {
            self.current = start
        }

        var now: Date {
            lock.withLock { current }
        }

        func advance(by seconds: TimeInterval) {
            lock.withLock {
                current = current.addingTimeInterval(seconds)
            }
        }
    }

    @Test("Default policy enforces 3 consecutive <400ms probes spaced >=10s apart and 60s fallback dwell")
    func defaultPolicyConstants() {
        let policy = EndpointHysteresisPolicy.default
        #expect(policy.requiredConsecutiveSuccesses == 3)
        #expect(policy.maxDirectLatencyMs == 400.0)
        #expect(policy.minProbeSpacingSeconds == 10.0)
        #expect(policy.fallbackDwellCooldownSeconds == 60.0)
    }

    @Test("Direct to relay fallback enforces 60s dwell cooldown before allowing promotion probes")
    func fallbackEnforcesDwellCooldown() {
        let clock = MutableClock()
        let tracker = EndpointHysteresisTracker(policy: .default, initialMode: .direct, now: { clock.now })

        tracker.recordFallbackToRelay()
        #expect(tracker.activeMode == .relay)
        #expect(tracker.isInDwellCooldown() == true)
        #expect(tracker.shouldAllowDirectAttempt() == false)

        // Probe at t+30s is rejected by dwell cooldown.
        clock.advance(by: 30)
        let midDecision = tracker.recordDirectProbe(succeeded: true, latencyMs: 80)
        if case .inDwellCooldown(let remaining) = midDecision {
            #expect(remaining == 30)
        } else {
            Issue.record("Expected inDwellCooldown, got \(midDecision)")
        }
        #expect(tracker.consecutiveDirectSuccesses == 0)

        // At t+60s dwell expires and first fast probe counts as 1/3.
        clock.advance(by: 30)
        #expect(tracker.isInDwellCooldown() == false)
        #expect(tracker.shouldAllowDirectAttempt() == true)
        #expect(tracker.recordDirectProbe(succeeded: true, latencyMs: 120) == .accumulating(consecutiveSuccesses: 1, required: 3))
    }

    @Test("Requires 3 consecutive <400ms probes spaced >=10s apart; too-soon probes do not increment and slow/failed probes reset")
    func promotionCriteriaSpacingAndReset() {
        let clock = MutableClock()
        let tracker = EndpointHysteresisTracker(policy: .default, initialMode: .relay, now: { clock.now })

        // Probe 1 at t=0 (150ms < 400ms) -> 1/3
        #expect(tracker.recordDirectProbe(succeeded: true, latencyMs: 150) == .accumulating(consecutiveSuccesses: 1, required: 3))

        // Probe at t+5s (< 10s spacing) -> probeTooSoon, streak stays at 1
        clock.advance(by: 5)
        let tooSoon = tracker.recordDirectProbe(succeeded: true, latencyMs: 100)
        if case .probeTooSoon(let remaining) = tooSoon {
            #expect(remaining == 5)
        } else {
            Issue.record("Expected probeTooSoon, got \(tooSoon)")
        }
        #expect(tracker.consecutiveDirectSuccesses == 1)

        // Probe 2 at t+10s -> 2/3
        clock.advance(by: 5)
        #expect(tracker.recordDirectProbe(succeeded: true, latencyMs: 399.9) == .accumulating(consecutiveSuccesses: 2, required: 3))

        // Slow probe (>= 400ms) at t+20s resets streak back to 0!
        clock.advance(by: 10)
        #expect(tracker.recordDirectProbe(succeeded: true, latencyMs: 400.0) == .probeRejectedReset)
        #expect(tracker.consecutiveDirectSuccesses == 0)

        // Restart streak: 3 clean fast probes spaced 10s apart promote to direct.
        clock.advance(by: 10)
        #expect(tracker.recordDirectProbe(succeeded: true, latencyMs: 90) == .accumulating(consecutiveSuccesses: 1, required: 3))
        clock.advance(by: 10)
        #expect(tracker.recordDirectProbe(succeeded: true, latencyMs: 110) == .accumulating(consecutiveSuccesses: 2, required: 3))

        // Failure resets streak.
        clock.advance(by: 10)
        #expect(tracker.recordDirectProbe(succeeded: false, latencyMs: 50) == .probeRejectedReset)
        #expect(tracker.consecutiveDirectSuccesses == 0)

        // Complete 3 consecutive fast probes spaced 10s apart.
        clock.advance(by: 10)
        #expect(tracker.recordDirectProbe(succeeded: true, latencyMs: 85) == .accumulating(consecutiveSuccesses: 1, required: 3))
        clock.advance(by: 10)
        #expect(tracker.recordDirectProbe(succeeded: true, latencyMs: 95) == .accumulating(consecutiveSuccesses: 2, required: 3))
        clock.advance(by: 10)
        #expect(tracker.recordDirectProbe(succeeded: true, latencyMs: 105) == .promoteToDirect)
    }

    @Test("ConnectionManager stays on relay during 60s dwell cooldown after fallback and promotes after 3 fast probes")
    func connectionManagerHysteresisIntegration() async throws {
        let clock = MutableClock()
        let tracker = EndpointHysteresisTracker(policy: .default, initialMode: .direct, now: { clock.now })
        let manager = ConnectionManager(
            lanProbeTimeoutSeconds: 0.2,
            remoteProbeTimeoutSeconds: 1.0,
            hysteresisTracker: tracker
        )

        let lanURL = URL(string: "https://192.168.1.20:8767")!
        let relayURL = URL(string: "https://mac.relay.example.com")!
        let profile = try ServerProfile(
            name: "Studio Mac",
            endpoints: [
                try ServerEndpoint(url: lanURL, kind: .directLAN),
                try ServerEndpoint(url: relayURL, kind: .relay),
            ],
            deviceId: "dev-hysteresis"
        )

        // 1. Initial resolve: direct LAN fails -> falls back to relay and starts 60s dwell cooldown.
        let first = try await manager.resolveReachableEndpoint(for: profile, network: .wifi) { endpoint, _ in
            if endpoint.kind == .directLAN {
                throw LooperAPIError.networkError("LAN unreachable")
            }
            return "via-relay"
        }
        #expect(first.endpoint.kind == .relay)
        #expect(tracker.activeMode == .relay)
        #expect(tracker.isInDwellCooldown() == true)

        // 2. At t+20s, even if LAN becomes reachable, resolve prefers relay during dwell cooldown (no flapping!).
        clock.advance(by: 20)
        let duringDwell = try await manager.resolveReachableEndpoint(for: profile, network: .wifi) { endpoint, _ in
            return endpoint.kind == .relay ? "still-relay" : "lan-should-not-flap"
        }
        #expect(duringDwell.endpoint.kind == .relay)
        #expect(duringDwell.snapshot == "still-relay")

        // Background promotion probe during dwell returns inDwellCooldown without probing.
        let dwellProbe = await manager.probeDirectForPromotion(for: profile, network: .wifi) { _, _ in
            Issue.record("Should not invoke probe during dwell cooldown")
            return "never"
        }
        if case .inDwellCooldown = dwellProbe.decision {
            // Expected
        } else {
            Issue.record("Expected inDwellCooldown, got \(dwellProbe.decision)")
        }

        // 3. After 60s dwell expires, normal resolveReachableEndpoint STILL routes directly to relay
        // without stalling on an unreachable LAN probe; promotion back to direct happens only via
        // evaluateDirectPromotionProbe (3 consecutive <400ms probes) or if relay itself fails.
        clock.advance(by: 40) // total t+60s
        let afterDwellResolve = try await manager.resolveReachableEndpoint(for: profile, network: .wifi) { endpoint, _ in
            #expect(endpoint.kind == .relay)
            return "relay-without-lan-stall"
        }
        #expect(afterDwellResolve.endpoint.kind == .relay)
        #expect(afterDwellResolve.snapshot == "relay-without-lan-stall")
        #expect(tracker.activeMode == .relay)

        let p1 = await manager.evaluateDirectPromotionProbe(for: profile, network: .wifi) { _, _ in
            clock.advance(by: 0.05) // 50ms latency
            return "lan-1"
        }
        #expect(p1.decision == .accumulating(consecutiveSuccesses: 1, required: 3))
        #expect(tracker.activeMode == .relay)

        clock.advance(by: 10)
        let p2 = await manager.evaluateDirectPromotionProbe(for: profile, network: .wifi) { _, _ in
            clock.advance(by: 0.08) // 80ms latency
            return "lan-2"
        }
        #expect(p2.decision == .accumulating(consecutiveSuccesses: 2, required: 3))
        #expect(tracker.activeMode == .relay)

        clock.advance(by: 10)
        let p3 = await manager.evaluateDirectPromotionProbe(for: profile, network: .wifi) { _, _ in
            clock.advance(by: 0.06) // 60ms latency
            return "lan-3"
        }
        #expect(p3.decision == .promoteToDirect)
        #expect(p3.endpoint?.kind == .directLAN)
        #expect(p3.snapshot == "lan-3")
        #expect(tracker.activeMode == .direct)
    }

    @Test("Default LAN probe timeout is 3.5s and relay failure falls back to direct LAN")
    func defaultTimeoutAndRelayFailureFallback() async throws {
        #expect(ConnectionManager.defaultLANProbeTimeoutSeconds == 3.5)

        let clock = MutableClock()
        let tracker = EndpointHysteresisTracker(policy: .default, initialMode: .relay, now: { clock.now })
        let manager = ConnectionManager(
            lanProbeTimeoutSeconds: 0.2,
            remoteProbeTimeoutSeconds: 1.0,
            hysteresisTracker: tracker
        )

        let lanURL = URL(string: "https://192.168.1.20:8767")!
        let relayURL = URL(string: "https://mac.relay.example.com")!
        let profile = try ServerProfile(
            name: "Studio Mac",
            endpoints: [
                try ServerEndpoint(url: lanURL, kind: .directLAN),
                try ServerEndpoint(url: relayURL, kind: .relay),
            ],
            deviceId: "dev-relay-fail"
        )

        // When relay itself fails while active on relay, resolve falls back to directLAN and promotes to .direct.
        final class KindRecorder: @unchecked Sendable {
            private let lock = NSLock()
            private var items: [EndpointKind] = []
            func append(_ kind: EndpointKind) { lock.withLock { items.append(kind) } }
            var values: [EndpointKind] { lock.withLock { items } }
        }
        let probedKinds = KindRecorder()
        let resolved = try await manager.resolveReachableEndpoint(for: profile, network: .wifi) { endpoint, _ in
            probedKinds.append(endpoint.kind)
            if endpoint.kind == .relay {
                throw LooperAPIError.networkError("Relay unreachable")
            }
            return "recovered-via-lan"
        }
        #expect(resolved.endpoint.kind == .directLAN)
        #expect(resolved.snapshot == "recovered-via-lan")
        #expect(probedKinds.values == [.relay, .directLAN])
        #expect(tracker.activeMode == .direct)
    }
}
