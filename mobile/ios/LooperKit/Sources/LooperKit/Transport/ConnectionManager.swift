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

/// Direct-first multi-endpoint selector and prober.
///
/// - On Wi-Fi / wired / VPN networks: probes `.directLAN` endpoints first (in parallel when multiple
///   exist) with a short timeout (`800 ms` by default), immediately failing over to `.directPublic`
///   and `.relay` when unreachable.
/// - On Cellular (5G/LTE): skips `.directLAN` when `.directPublic` or `.relay` endpoints exist,
///   connecting directly to remote endpoints without wasting probe time.
/// - Never swallows authentication or policy errors (`401` / `403`).
public struct ConnectionManager: Sendable {
    public static let defaultLANProbeTimeoutSeconds: TimeInterval = 0.8
    public static let defaultRemoteProbeTimeoutSeconds: TimeInterval = 10.0

    public let lanProbeTimeoutSeconds: TimeInterval
    public let remoteProbeTimeoutSeconds: TimeInterval

    public init(
        lanProbeTimeoutSeconds: TimeInterval = ConnectionManager.defaultLANProbeTimeoutSeconds,
        remoteProbeTimeoutSeconds: TimeInterval = ConnectionManager.defaultRemoteProbeTimeoutSeconds
    ) {
        self.lanProbeTimeoutSeconds = max(0.05, lanProbeTimeoutSeconds)
        self.remoteProbeTimeoutSeconds = max(0.1, remoteProbeTimeoutSeconds)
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
        let remoteCandidates = ordered.filter { $0.kind != .directLAN }

        var lastError: (any Error)?
        var tunnelOfflineError: LooperAPIError?

        // 1. Direct LAN fast probe (800ms ceiling, parallel when multiple LAN endpoints exist).
        if !lanCandidates.isEmpty {
            let lanResult = await probeLANCandidates(lanCandidates, probe: probe)
            switch lanResult {
            case .success(let endpoint, let snapshot):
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

        // 2. Fallback to Direct HTTPS and Relay endpoints in priority order.
        for candidate in remoteCandidates {
            do {
                let snapshot = try await runWithTimeout(seconds: remoteProbeTimeoutSeconds) {
                    try await probe(candidate, remoteProbeTimeoutSeconds)
                }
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

    private func probeLANCandidates<Snapshot: Sendable>(
        _ candidates: [ServerEndpoint],
        probe: @escaping @Sendable (ServerEndpoint, TimeInterval) async throws -> Snapshot
    ) async -> LANProbeOutcome<Snapshot> {
        let timeout = lanProbeTimeoutSeconds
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
