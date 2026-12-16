import Foundation
#if canImport(Network)
import Network
#endif

/// High-level network interface classification used for direct-first endpoint routing.
public enum NetworkInterfaceClass: String, Sendable, Equatable, Hashable {
    case wifi
    case wiredEthernet = "wired_ethernet"
    case cellular
    case other
    case offline

    /// True when local/private LAN endpoints (`.directLAN`) should be probed first.
    /// Cellular (5G/LTE) skips `.directLAN` when remote endpoints exist to avoid unnecessary wait.
    public var supportsDirectLAN: Bool {
        switch self {
        case .wifi, .wiredEthernet, .other:
            return true
        case .cellular, .offline:
            return false
        }
    }

    public var displayName: String {
        switch self {
        case .wifi:
            return "Wi-Fi"
        case .wiredEthernet:
            return "Ethernet"
        case .cellular:
            return "Cellular"
        case .other:
            return "Network"
        case .offline:
            return "Offline"
        }
    }
}

/// Abstract network path monitor so `LooperStore` and `ConnectionManager` are unit-testable offline.
public protocol NetworkPathMonitoring: Sendable {
    var currentInterface: NetworkInterfaceClass { get }
    func pathUpdates() -> AsyncStream<NetworkInterfaceClass>
}

/// Deterministic network path monitor for unit tests and SwiftUI previews.
public final class StubNetworkPathMonitor: NetworkPathMonitoring, @unchecked Sendable {
    private let lock = NSLock()
    private var interface: NetworkInterfaceClass
    private var continuations: [UUID: AsyncStream<NetworkInterfaceClass>.Continuation] = [:]

    public init(initialInterface: NetworkInterfaceClass = .wifi) {
        self.interface = initialInterface
    }

    public var currentInterface: NetworkInterfaceClass {
        lock.withLock { interface }
    }

    public func emit(_ newInterface: NetworkInterfaceClass) {
        let targets: [AsyncStream<NetworkInterfaceClass>.Continuation] = lock.withLock {
            guard newInterface != interface else { return [] }
            interface = newInterface
            return Array(continuations.values)
        }
        for continuation in targets {
            continuation.yield(newInterface)
        }
    }

    public func pathUpdates() -> AsyncStream<NetworkInterfaceClass> {
        let id = UUID()
        return AsyncStream { continuation in
            let initial = lock.withLock { () -> NetworkInterfaceClass in
                continuations[id] = continuation
                return interface
            }
            continuation.yield(initial)
            continuation.onTermination = { [weak self] _ in
                self?.removeContinuation(id: id)
            }
        }
    }

    private func removeContinuation(id: UUID) {
        _ = lock.withLock {
            continuations.removeValue(forKey: id)
        }
    }
}

#if canImport(Network)
/// Real `Network.NWPathMonitor` adapter tracking Wi-Fi / wired / cellular transitions.
public final class NWPathMonitorAdapter: NetworkPathMonitoring, @unchecked Sendable {
    private let lock = NSLock()
    private var latestInterface: NetworkInterfaceClass = .wifi

    public init() {}

    public var currentInterface: NetworkInterfaceClass {
        lock.withLock { latestInterface }
    }

    public func pathUpdates() -> AsyncStream<NetworkInterfaceClass> {
        AsyncStream { continuation in
            let monitor = NWPathMonitor()
            let queue = DispatchQueue(label: "dev.looper.ios.network-path-monitor")

            monitor.pathUpdateHandler = { [weak self] path in
                let classified = Self.classify(path)
                guard let self else { return }
                let changed: Bool = self.lock.withLock {
                    if self.latestInterface == classified {
                        return false
                    }
                    self.latestInterface = classified
                    return true
                }
                if changed {
                    continuation.yield(classified)
                }
            }

            continuation.onTermination = { _ in
                monitor.cancel()
            }

            monitor.start(queue: queue)
        }
    }

    static func classify(_ path: NWPath) -> NetworkInterfaceClass {
        guard path.status == .satisfied else {
            return .offline
        }
        if path.usesInterfaceType(.wifi) {
            return .wifi
        }
        if path.usesInterfaceType(.wiredEthernet) {
            return .wiredEthernet
        }
        if path.usesInterfaceType(.cellular) {
            return .cellular
        }
        return .other
    }
}
#endif

/// Configurable hysteresis thresholds preventing direct ↔ relay endpoint flapping on edge Wi-Fi.
public struct EndpointHysteresisPolicy: Sendable, Equatable, Hashable {
    /// Consecutive fast direct probes required before recommending silent promotion back to direct.
    public let requiredConsecutiveSuccesses: Int
    /// Maximum direct probe latency (in milliseconds) eligible to count toward promotion.
    public let maxDirectLatencyMs: Double
    /// Minimum interval (in seconds) between counted direct probes.
    public let minProbeSpacingSeconds: TimeInterval
    /// Minimum dwell cooldown (in seconds) on relay after falling back from direct.
    public let fallbackDwellCooldownSeconds: TimeInterval

    public static let `default` = EndpointHysteresisPolicy(
        requiredConsecutiveSuccesses: 3,
        maxDirectLatencyMs: 400.0,
        minProbeSpacingSeconds: 10.0,
        fallbackDwellCooldownSeconds: 60.0
    )

    public init(
        requiredConsecutiveSuccesses: Int = 3,
        maxDirectLatencyMs: Double = 400.0,
        minProbeSpacingSeconds: TimeInterval = 10.0,
        fallbackDwellCooldownSeconds: TimeInterval = 60.0
    ) {
        self.requiredConsecutiveSuccesses = max(1, requiredConsecutiveSuccesses)
        self.maxDirectLatencyMs = max(1.0, maxDirectLatencyMs)
        self.minProbeSpacingSeconds = max(0.0, minProbeSpacingSeconds)
        self.fallbackDwellCooldownSeconds = max(0.0, fallbackDwellCooldownSeconds)
    }
}

/// High-level active transport mode tracked for direct/relay hysteresis.
public enum ActiveEndpointMode: String, Sendable, Equatable, Hashable {
    case direct
    case relay

    public init(endpointKind: EndpointKind) {
        switch endpointKind {
        case .directLAN, .directPublic:
            self = .direct
        case .relay:
            self = .relay
        }
    }
}

/// Decision returned when evaluating a direct probe while currently active on relay.
public enum DirectPromotionDecision: Sendable, Equatable {
    case alreadyDirect
    case inDwellCooldown(remainingSeconds: TimeInterval)
    case probeTooSoon(remainingSeconds: TimeInterval)
    case probeRejectedReset
    case accumulating(consecutiveSuccesses: Int, required: Int)
    case promoteToDirect
}

/// Pure, deterministic, thread-safe hysteresis state machine with an injectable clock.
public final class EndpointHysteresisTracker: @unchecked Sendable {
    public let policy: EndpointHysteresisPolicy
    private let clock: @Sendable () -> Date
    private let lock = NSLock()

    private var _activeMode: ActiveEndpointMode
    private var _dwellUntil: Date?
    private var _consecutiveDirectSuccesses: Int = 0
    private var _lastCountedProbeAt: Date?

    public init(
        policy: EndpointHysteresisPolicy = .default,
        initialMode: ActiveEndpointMode = .direct,
        now: @escaping @Sendable () -> Date = { Date() }
    ) {
        self.policy = policy
        self._activeMode = initialMode
        self.clock = now
    }

    public func currentTime() -> Date {
        clock()
    }

    public var activeMode: ActiveEndpointMode {
        lock.withLock { _activeMode }
    }

    public var consecutiveDirectSuccesses: Int {
        lock.withLock { _consecutiveDirectSuccesses }
    }

    public func remainingDwellSeconds(at date: Date? = nil) -> TimeInterval {
        let now = date ?? clock()
        return lock.withLock {
            guard _activeMode == .relay, let until = _dwellUntil else { return 0 }
            return max(0, until.timeIntervalSince(now))
        }
    }

    public func isInDwellCooldown(at date: Date? = nil) -> Bool {
        remainingDwellSeconds(at: date) > 0
    }

    public func shouldAllowDirectAttempt(at date: Date? = nil) -> Bool {
        let now = date ?? clock()
        return lock.withLock {
            if _activeMode == .direct {
                return true
            }
            guard let until = _dwellUntil else { return true }
            return until.timeIntervalSince(now) <= 0
        }
    }

    /// True when foreground `resolveReachableEndpoint` calls should route directly to `.relay`
    /// without stalling on unreachable LAN probes. Once active on `.relay`, normal resolves stay
    /// on relay even after the 60s dwell expires; promotion back to `.direct` happens only via
    /// background promotion probes (`evaluateDirectPromotionProbe` / `probeDirectForPromotion`)
    /// or when the relay endpoint itself fails.
    public func shouldPreferRelayForResolve(at date: Date? = nil) -> Bool {
        let inDwell = !shouldAllowDirectAttempt(at: date)
        return lock.withLock {
            _activeMode == .relay || inDwell
        }
    }

    /// Resets the tracker back to `.direct` mode (for example after a Cellular → Wi-Fi transition
    /// or explicit endpoint list mutation).
    public func resetToDirect() {
        lock.withLock {
            _activeMode = .direct
            _dwellUntil = nil
            _consecutiveDirectSuccesses = 0
            _lastCountedProbeAt = nil
        }
    }

    /// Transitions to relay mode and starts the post-fallback dwell cooldown (`60s` by default).
    public func recordFallbackToRelay(at date: Date? = nil) {
        let now = date ?? clock()
        lock.withLock {
            _activeMode = .relay
            _dwellUntil = now.addingTimeInterval(policy.fallbackDwellCooldownSeconds)
            _consecutiveDirectSuccesses = 0
            _lastCountedProbeAt = nil
        }
    }

    /// Records the currently active endpoint; triggers dwell cooldown when transitioning direct → relay.
    public func recordActiveEndpoint(_ endpoint: ServerEndpoint, at date: Date? = nil) {
        recordActiveMode(ActiveEndpointMode(endpointKind: endpoint.kind), at: date)
    }

    /// Records the active mode; triggers dwell cooldown when transitioning direct → relay.
    public func recordActiveMode(_ mode: ActiveEndpointMode, at date: Date? = nil) {
        let now = date ?? clock()
        lock.withLock {
            if _activeMode == .direct && mode == .relay {
                _activeMode = .relay
                _dwellUntil = now.addingTimeInterval(policy.fallbackDwellCooldownSeconds)
                _consecutiveDirectSuccesses = 0
                _lastCountedProbeAt = nil
            } else if mode == .direct {
                _activeMode = .direct
                _dwellUntil = nil
                _consecutiveDirectSuccesses = 0
                _lastCountedProbeAt = nil
            }
        }
    }

    /// Evaluates a direct probe observed while active on relay.
    public func recordDirectProbe(
        succeeded: Bool,
        latencyMs: Double,
        at date: Date? = nil
    ) -> DirectPromotionDecision {
        let now = date ?? clock()
        return lock.withLock {
            if _activeMode == .direct {
                return .alreadyDirect
            }
            if let until = _dwellUntil {
                let remaining = until.timeIntervalSince(now)
                if remaining > 0 {
                    _consecutiveDirectSuccesses = 0
                    _lastCountedProbeAt = nil
                    return .inDwellCooldown(remainingSeconds: remaining)
                }
            }
            guard succeeded, latencyMs.isFinite, latencyMs >= 0, latencyMs < policy.maxDirectLatencyMs else {
                _consecutiveDirectSuccesses = 0
                _lastCountedProbeAt = nil
                return .probeRejectedReset
            }
            if let last = _lastCountedProbeAt {
                let elapsed = now.timeIntervalSince(last)
                if elapsed < policy.minProbeSpacingSeconds {
                    return .probeTooSoon(remainingSeconds: policy.minProbeSpacingSeconds - elapsed)
                }
            }
            _consecutiveDirectSuccesses += 1
            _lastCountedProbeAt = now
            if _consecutiveDirectSuccesses >= policy.requiredConsecutiveSuccesses {
                return .promoteToDirect
            }
            return .accumulating(
                consecutiveSuccesses: _consecutiveDirectSuccesses,
                required: policy.requiredConsecutiveSuccesses
            )
        }
    }
}

/// Direct-first multi-endpoint selector and prober.
///
/// - On Wi-Fi / wired / VPN networks: probes `.directLAN` endpoints first (in parallel when multiple
///   exist) with a realistic LAN timeout (`3.5 s` by default to accommodate TLS handshakes and iOS
///   Local Network prompts) when remote fallback endpoints exist, failing over to `.directPublic`
///   and `.relay` when unreachable. When `.directLAN` endpoints are the only configured endpoints
///   (for example LAN-only or Tailscale CGNAT setups with no remote fallback), uses the full remote
///   probe timeout budget (`10 s` by default) so probes are not aborted prematurely.
/// - On Cellular (5G/LTE): skips `.directLAN` when `.directPublic` or `.relay` endpoints exist,
///   connecting directly to remote endpoints without wasting probe time.
/// - Enforces direct/relay hysteresis via `EndpointHysteresisTracker`: once active on `.relay`,
///   normal resolves route straight to `.relay` without stalling on unreachable LAN probes, and
///   promote back to `.direct` only after 3 consecutive fast (`<400ms`) background probes or if
///   `.relay` itself fails.
/// - Never swallows authentication or policy errors (`401` / `403`).
public struct ConnectionManager: Sendable {
    public static let defaultLANProbeTimeoutSeconds: TimeInterval = 3.5
    public static let defaultRemoteProbeTimeoutSeconds: TimeInterval = 10.0

    public let lanProbeTimeoutSeconds: TimeInterval
    public let remoteProbeTimeoutSeconds: TimeInterval
    public let hysteresisPolicy: EndpointHysteresisPolicy
    public let hysteresisTracker: EndpointHysteresisTracker

    public init(
        lanProbeTimeoutSeconds: TimeInterval = ConnectionManager.defaultLANProbeTimeoutSeconds,
        remoteProbeTimeoutSeconds: TimeInterval = ConnectionManager.defaultRemoteProbeTimeoutSeconds,
        hysteresisPolicy: EndpointHysteresisPolicy = .default,
        hysteresisTracker: EndpointHysteresisTracker? = nil,
        clock: @escaping @Sendable () -> Date = { Date() }
    ) {
        self.lanProbeTimeoutSeconds = max(0.05, lanProbeTimeoutSeconds)
        self.remoteProbeTimeoutSeconds = max(0.1, remoteProbeTimeoutSeconds)
        self.hysteresisPolicy = hysteresisTracker?.policy ?? hysteresisPolicy
        self.hysteresisTracker = hysteresisTracker ?? EndpointHysteresisTracker(
            policy: hysteresisPolicy,
            initialMode: .direct,
            now: clock
        )
    }

    /// Computes the ordered list of candidate endpoints for a given network interface.
    public static func orderedEndpoints(
        for profile: ServerProfile,
        network: NetworkInterfaceClass
    ) -> [ServerEndpoint] {
        orderedEndpoints(from: profile.endpoints, network: network)
    }

    /// Computes direct-first candidate order from an arbitrary list of endpoints.
    public static func orderedEndpoints(
        from endpoints: [ServerEndpoint],
        network: NetworkInterfaceClass
    ) -> [ServerEndpoint] {
        let lan = endpoints.filter { $0.kind == .directLAN }
        let directPublic = endpoints.filter { $0.kind == .directPublic }
        let relay = endpoints.filter { $0.kind == .relay }

        if network == .cellular {
            let remote = directPublic + relay
            if !remote.isEmpty {
                return remote
            }
            return lan
        }
        return lan + directPublic + relay
    }

    private enum TimeoutRaceOutcome<T: Sendable>: Sendable {
        case completed(Result<T, any Error>)
        case timedOut
    }

    private enum LANProbeOutcome<T: Sendable>: Sendable {
        case success(ServerEndpoint, T)
        case authFailure(LooperAPIError)
        case retryableFailure(any Error)
        case nonRetryableFailure(any Error)
    }

    /// Probes candidate endpoints using direct-first routing and returns the first reachable endpoint
    /// together with its probe payload.
    public func resolveReachableEndpoint<Snapshot: Sendable>(
        for profile: ServerProfile,
        network: NetworkInterfaceClass,
        probe: @escaping @Sendable (ServerEndpoint, TimeInterval) async throws -> Snapshot
    ) async throws -> (endpoint: ServerEndpoint, snapshot: Snapshot) {
        let ordered = Self.orderedEndpoints(for: profile, network: network)
        guard !ordered.isEmpty else {
            throw LooperAPIError.networkError("No configured endpoints for \(profile.name).")
        }

        let lanCandidates = ordered.filter { $0.kind == .directLAN }
        let directPublicCandidates = ordered.filter { $0.kind == .directPublic }
        let relayCandidates = ordered.filter { $0.kind == .relay }
        let remoteCandidates = directPublicCandidates + relayCandidates

        var lastError: (any Error)?
        var tunnelOfflineError: LooperAPIError?
        var alreadyProbedRelay = false

        // While active on relay (both during and after the 60s dwell cooldown), route directly to
        // relay without stalling on unreachable LAN probes. Promotion back to direct happens only via
        // background promotion probes (`evaluateDirectPromotionProbe`) or if relay itself fails.
        if hysteresisTracker.shouldPreferRelayForResolve(), !relayCandidates.isEmpty {
            alreadyProbedRelay = true
            for candidate in relayCandidates {
                do {
                    let snapshot = try await runWithTimeout(seconds: remoteProbeTimeoutSeconds) {
                        try await probe(candidate, remoteProbeTimeoutSeconds)
                    }
                    hysteresisTracker.recordActiveEndpoint(candidate)
                    return (candidate, snapshot)
                } catch let apiError as LooperAPIError {
                    if apiError.isAuthOrPolicyError {
                        throw apiError
                    }
                    if case .tunnelOffline = apiError {
                        tunnelOfflineError = apiError
                        lastError = apiError
                        continue
                    }
                    if apiError.isRetryableEndpointError {
                        lastError = apiError
                        continue
                    }
                    throw apiError
                } catch {
                    lastError = error
                    continue
                }
            }
        }

        // 1. Direct LAN probe (3.5s default failover ceiling when remote fallbacks exist; full remote
        //    timeout budget when LAN/CGNAT endpoints are the only configured candidates).
        if !lanCandidates.isEmpty {
            let lanTimeout = remoteCandidates.isEmpty
                ? max(lanProbeTimeoutSeconds, remoteProbeTimeoutSeconds)
                : lanProbeTimeoutSeconds
            let lanResult = await probeLANCandidates(lanCandidates, timeout: lanTimeout, probe: probe)
            switch lanResult {
            case .success(let endpoint, let snapshot):
                hysteresisTracker.recordActiveEndpoint(endpoint)
                return (endpoint, snapshot)
            case .authFailure(let authError):
                throw authError
            case .nonRetryableFailure(let error):
                throw error
            case .retryableFailure(let error):
                if let apiError = error as? LooperAPIError, case .tunnelOffline = apiError {
                    tunnelOfflineError = apiError
                }
                lastError = error
            }
        }

        // 2. Fallback to Direct HTTPS and (if not already tried above) Relay endpoints in priority order.
        let fallbackRemoteCandidates = alreadyProbedRelay ? directPublicCandidates : remoteCandidates
        for candidate in fallbackRemoteCandidates {
            do {
                let snapshot = try await runWithTimeout(seconds: remoteProbeTimeoutSeconds) {
                    try await probe(candidate, remoteProbeTimeoutSeconds)
                }
                hysteresisTracker.recordActiveEndpoint(candidate)
                return (candidate, snapshot)
            } catch let apiError as LooperAPIError {
                if apiError.isAuthOrPolicyError {
                    throw apiError
                }
                if case .tunnelOffline = apiError {
                    tunnelOfflineError = apiError
                    lastError = apiError
                    continue
                }
                if apiError.isRetryableEndpointError {
                    lastError = apiError
                    continue
                }
                throw apiError
            } catch {
                lastError = error
                continue
            }
        }

        if let tunnelOfflineError {
            throw tunnelOfflineError
        }
        throw lastError ?? LooperAPIError.networkError("No reachable endpoint for \(profile.name).")
    }

    /// Evaluates a background direct probe while active on relay using `hysteresisTracker`.
    /// Alias for `probeDirectForPromotion(for:network:probe:)`.
    public func evaluateDirectPromotionProbe<Snapshot: Sendable>(
        for profile: ServerProfile,
        network: NetworkInterfaceClass,
        probe: @escaping @Sendable (ServerEndpoint, TimeInterval) async throws -> Snapshot
    ) async -> (decision: DirectPromotionDecision, endpoint: ServerEndpoint?, snapshot: Snapshot?) {
        await probeDirectForPromotion(for: profile, network: network, probe: probe)
    }

    /// Evaluates a background direct probe while active on relay using `hysteresisTracker`.
    /// Promotes back to direct only after `requiredConsecutiveSuccesses` fast probes (`< maxDirectLatencyMs`)
    /// spaced at least `minProbeSpacingSeconds` apart outside the post-fallback dwell cooldown.
    public func probeDirectForPromotion<Snapshot: Sendable>(
        for profile: ServerProfile,
        network: NetworkInterfaceClass,
        probe: @escaping @Sendable (ServerEndpoint, TimeInterval) async throws -> Snapshot
    ) async -> (decision: DirectPromotionDecision, endpoint: ServerEndpoint?, snapshot: Snapshot?) {
        if hysteresisTracker.activeMode == .direct {
            return (.alreadyDirect, nil, nil)
        }
        let remainingDwell = hysteresisTracker.remainingDwellSeconds()
        if remainingDwell > 0 {
            return (.inDwellCooldown(remainingSeconds: remainingDwell), nil, nil)
        }
        let directCandidates = Self.orderedEndpoints(for: profile, network: network).filter { $0.kind != .relay }
        guard !directCandidates.isEmpty else {
            return (hysteresisTracker.recordDirectProbe(succeeded: false, latencyMs: .infinity), nil, nil)
        }

        let startedAt = hysteresisTracker.currentTime()
        for candidate in directCandidates {
            let timeout = candidate.kind == .directLAN ? lanProbeTimeoutSeconds : remoteProbeTimeoutSeconds
            do {
                let snapshot = try await runWithTimeout(seconds: timeout) {
                    try await probe(candidate, timeout)
                }
                let finishedAt = hysteresisTracker.currentTime()
                let latencyMs = max(0, finishedAt.timeIntervalSince(startedAt) * 1000.0)
                let decision = hysteresisTracker.recordDirectProbe(
                    succeeded: true,
                    latencyMs: latencyMs,
                    at: finishedAt
                )
                if decision == .promoteToDirect {
                    hysteresisTracker.recordActiveEndpoint(candidate, at: finishedAt)
                    return (.promoteToDirect, candidate, snapshot)
                }
                return (decision, candidate, snapshot)
            } catch {
                continue
            }
        }

        let decision = hysteresisTracker.recordDirectProbe(succeeded: false, latencyMs: .infinity)
        return (decision, nil, nil)
    }

    private func probeLANCandidates<Snapshot: Sendable>(
        _ candidates: [ServerEndpoint],
        timeout: TimeInterval,
        probe: @escaping @Sendable (ServerEndpoint, TimeInterval) async throws -> Snapshot
    ) async -> LANProbeOutcome<Snapshot> {
        if candidates.count == 1, let single = candidates.first {
            return await runSingleLANProbe(single, timeout: timeout, probe: probe)
        }

        return await withTaskGroup(of: LANProbeOutcome<Snapshot>.self) { group in
            for candidate in candidates {
                group.addTask {
                    await self.runSingleLANProbe(candidate, timeout: timeout, probe: probe)
                }
            }

            var lastFailure: (any Error)?
            var nonRetryable: (any Error)?

            for await outcome in group {
                switch outcome {
                case .success(let endpoint, let snapshot):
                    group.cancelAll()
                    return .success(endpoint, snapshot)
                case .authFailure(let authError):
                    group.cancelAll()
                    return .authFailure(authError)
                case .nonRetryableFailure(let error):
                    if nonRetryable == nil {
                        nonRetryable = error
                    }
                case .retryableFailure(let error):
                    lastFailure = error
                }
            }

            if let nonRetryable {
                return .nonRetryableFailure(nonRetryable)
            }
            return .retryableFailure(lastFailure ?? LooperAPIError.networkError("LAN endpoints unreachable."))
        }
    }

    private func runSingleLANProbe<Snapshot: Sendable>(
        _ candidate: ServerEndpoint,
        timeout: TimeInterval,
        probe: @escaping @Sendable (ServerEndpoint, TimeInterval) async throws -> Snapshot
    ) async -> LANProbeOutcome<Snapshot> {
        do {
            let snapshot = try await runWithTimeout(seconds: timeout) {
                try await probe(candidate, timeout)
            }
            return .success(candidate, snapshot)
        } catch let apiError as LooperAPIError {
            if apiError.isAuthOrPolicyError {
                return .authFailure(apiError)
            }
            if apiError.isRetryableEndpointError {
                return .retryableFailure(apiError)
            }
            return .nonRetryableFailure(apiError)
        } catch {
            return .retryableFailure(error)
        }
    }

    private func runWithTimeout<T: Sendable>(
        seconds: TimeInterval,
        operation: @escaping @Sendable () async throws -> T
    ) async throws -> T {
        guard seconds > 0 else {
            return try await operation()
        }
        let outcome: TimeoutRaceOutcome<T>? = await withTaskGroup(of: TimeoutRaceOutcome<T>.self) { group in
            group.addTask {
                do {
                    let value = try await operation()
                    return .completed(.success(value))
                } catch {
                    return .completed(.failure(error))
                }
            }
            group.addTask {
                let ns = UInt64(seconds * 1_000_000_000)
                try? await Task.sleep(nanoseconds: ns)
                return .timedOut
            }

            let first = await group.next()
            group.cancelAll()
            return first
        }

        switch outcome {
        case .completed(let result):
            return try result.get()
        case .timedOut, .none:
            throw LooperAPIError.networkError("Probe timed out after \(Int(seconds * 1000))ms.")
        }
    }
}
