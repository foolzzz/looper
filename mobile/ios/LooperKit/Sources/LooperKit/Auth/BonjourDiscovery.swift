import Foundation
#if canImport(Network)
import Network
#endif
#if canImport(dnssd)
import dnssd
#endif

/// A nearby Looper instance discovered via Bonjour / mDNS (`_looper._tcp`).
public struct DiscoveredLooperService: Identifiable, Sendable, Equatable, Hashable {
    public let id: String
    public let name: String
    public let domain: String
    public let host: String?
    public let port: Int?
    public let txtRecord: [String: String]

    public init(
        name: String,
        domain: String = "local.",
        host: String? = nil,
        port: Int? = nil,
        txtRecord: [String: String] = [:]
    ) {
        self.id = "\(name).\(domain)"
        self.name = name
        self.domain = domain
        self.host = host
        self.port = port
        self.txtRecord = txtRecord
    }

    /// Suggested HTTPS/HTTP URL (from TXT `url` record when advertised, otherwise derived from
    /// SRV-resolved host/port or TXT `host`/`port` records without duplicating `.local`).
    public var suggestedURL: URL? {
        if let advertised = txtRecord["url"]?.trimmingCharacters(in: .whitespacesAndNewlines),
           !advertised.isEmpty,
           let normalized = try? ServerProfile.validateAndNormalizeURL(advertised) {
            return normalized
        }

        let resolvedHost = Self.normalizeHostCandidate(host)
            ?? Self.normalizeHostCandidate(txtRecord["host"])
            ?? Self.fallbackBonjourHost(fromName: name)
        guard !resolvedHost.isEmpty else { return nil }

        let txtPort = txtRecord["port"]
            .flatMap { Int($0.trimmingCharacters(in: .whitespacesAndNewlines)) }
            .flatMap { $0 > 0 ? $0 : nil }
        let resolvedPort = (port.flatMap { $0 > 0 ? $0 : nil }) ?? txtPort
        let scheme = (txtRecord["scheme"]?.lowercased() == "http" && ServerProfile.isAllowedPlaintextHost(resolvedHost))
            ? "http"
            : "https"

        var components = URLComponents()
        components.scheme = scheme
        components.host = resolvedHost
        components.port = resolvedPort
        guard let url = components.url else { return nil }
        return try? ServerProfile.validateAndNormalizeURL(url)
    }

    /// Optional certificate fingerprint advertised via Bonjour TXT `fp` (or `cert_sha256`) record.
    /// Preserves the full normalized 64-hex SHA-256 digest when valid so tapping a service
    /// can auto-fill TLS certificate pinning without truncation.
    public var certFingerprintHint: String? {
        let raw = (txtRecord["fp"] ?? txtRecord["cert_sha256"])?.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let raw, !raw.isEmpty else { return nil }
        if let normalized = try? ServerEndpoint.normalizeCertSHA256(raw) {
            return normalized
        }
        return raw
    }

    /// Normalizes a raw host candidate by trimming whitespace and trailing DNS root dots.
    static func normalizeHostCandidate(_ raw: String?) -> String? {
        guard let raw else { return nil }
        let cleaned = raw
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .trimmingCharacters(in: CharacterSet(charactersIn: "."))
        return cleaned.isEmpty ? nil : cleaned
    }

    /// Builds a `<name>.local` fallback hostname without ever producing `.local.local`.
    static func fallbackBonjourHost(fromName name: String) -> String {
        var base = name
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .trimmingCharacters(in: CharacterSet(charactersIn: "."))
        while base.lowercased().hasSuffix(".local") {
            base = String(base.dropLast(".local".count))
                .trimmingCharacters(in: CharacterSet(charactersIn: "."))
        }
        guard !base.isEmpty else { return "" }
        return "\(base).local"
    }
}

/// Abstract Bonjour discovery interface so views and tests are decoupled from `Network.framework`.
public protocol BonjourServiceBrowser: Sendable {
    func discover() -> AsyncStream<[DiscoveredLooperService]>
}

/// Deterministic Bonjour browser stub for unit tests and SwiftUI previews.
public final class StubBonjourBrowser: BonjourServiceBrowser, @unchecked Sendable {
    private let snapshots: [[DiscoveredLooperService]]

    public init(snapshots: [[DiscoveredLooperService]]) {
        self.snapshots = snapshots
    }

    public func discover() -> AsyncStream<[DiscoveredLooperService]> {
        let emitted = snapshots
        return AsyncStream { continuation in
            for batch in emitted {
                continuation.yield(batch)
            }
            continuation.finish()
        }
    }
}

#if canImport(Network)
/// Real Bonjour / mDNS browser discovering `_looper._tcp` services on the local network
/// and resolving mDNS SRV records (`host` + `port`) via `DNSServiceResolve`.
public final class NetworkBonjourBrowser: BonjourServiceBrowser, @unchecked Sendable {
    public static let serviceType = "_looper._tcp"

    private let serviceType: String
    private let domain: String?

    public init(serviceType: String = NetworkBonjourBrowser.serviceType, domain: String? = nil) {
        self.serviceType = serviceType
        self.domain = domain
    }

    public func discover() -> AsyncStream<[DiscoveredLooperService]> {
        let type = serviceType
        let searchDomain = domain

        return AsyncStream { continuation in
            let descriptor = NWBrowser.Descriptor.bonjourWithTXTRecord(type: type, domain: searchDomain)
            let parameters = NWParameters()
            parameters.includePeerToPeer = true
            let browser = NWBrowser(for: descriptor, using: parameters)
            let queue = DispatchQueue(label: "dev.looper.ios.bonjour-browser")
            let coordinator = BonjourBrowseCoordinator(queue: queue, continuation: continuation)

            browser.browseResultsChangedHandler = { results, _ in
                coordinator.handleBrowseResults(results)
            }

            browser.stateUpdateHandler = { state in
                switch state {
                case .failed, .cancelled:
                    coordinator.cancelAll()
                    continuation.finish()
                default:
                    break
                }
            }

            continuation.onTermination = { _ in
                browser.cancel()
                queue.async {
                    coordinator.cancelAll()
                }
            }

            browser.start(queue: queue)
        }
    }
}

private struct BrowseRecord {
    let key: String
    let name: String
    let type: String
    let domain: String
    let interfaceIndex: UInt32
    let txtRecord: [String: String]
}

/// Manages discovered Bonjour records and active SRV resolution queries exclusively on `queue`.
private final class BonjourBrowseCoordinator: @unchecked Sendable {
    private let queue: DispatchQueue
    private let continuation: AsyncStream<[DiscoveredLooperService]>.Continuation
    private var latestRecords: [String: BrowseRecord] = [:]
    private var resolvedEndpoints: [String: (host: String?, port: Int?)] = [:]
    #if canImport(dnssd)
    var activeResolvers: [String: BonjourSRVResolver] = [:]
    #endif
    private var isCancelled = false

    init(
        queue: DispatchQueue,
        continuation: AsyncStream<[DiscoveredLooperService]>.Continuation
    ) {
        self.queue = queue
        self.continuation = continuation
    }

    func handleBrowseResults(_ results: Set<NWBrowser.Result>) {
        guard !isCancelled else { return }
        var updatedRecords: [String: BrowseRecord] = [:]

        for result in results {
            guard case .service(let name, let type, let domain, let interface) = result.endpoint else {
                continue
            }
            var txt: [String: String] = [:]
            if case .bonjour(let record) = result.metadata {
                for (key, entry) in record.dictionary {
                    txt[key] = entry
                }
            }
            let key = "\(name).\(type).\(domain)"
            let ifaceIndex = UInt32(max(0, interface?.index ?? 0))
            updatedRecords[key] = BrowseRecord(
                key: key,
                name: name,
                type: type,
                domain: domain,
                interfaceIndex: ifaceIndex,
                txtRecord: txt
            )
        }

        // Clean up resolvers/cache for services that disappeared.
        let removedKeys = Set(latestRecords.keys).subtracting(updatedRecords.keys)
        for key in removedKeys {
            resolvedEndpoints.removeValue(forKey: key)
            #if canImport(dnssd)
            activeResolvers[key]?.finish()
            #endif
        }

        latestRecords = updatedRecords
        emitSnapshot()

        #if canImport(dnssd)
        for record in updatedRecords.values {
            if resolvedEndpoints[record.key] == nil && activeResolvers[record.key] == nil {
                startSRVResolution(for: record)
            }
        }
        #endif
    }

    func didResolve(key: String, host: String?, port: Int?) {
        guard !isCancelled, latestRecords[key] != nil else { return }
        resolvedEndpoints[key] = (host: host, port: port)
        emitSnapshot()
    }

    func cancelAll() {
        isCancelled = true
        #if canImport(dnssd)
        let resolvers = Array(activeResolvers.values)
        for resolver in resolvers {
            resolver.finish()
        }
        activeResolvers.removeAll()
        #endif
        latestRecords.removeAll()
        resolvedEndpoints.removeAll()
    }

    private func emitSnapshot() {
        let services: [DiscoveredLooperService] = latestRecords.values.map { record in
            let resolved = resolvedEndpoints[record.key]
            let effectiveHost = resolved?.host ?? DiscoveredLooperService.normalizeHostCandidate(record.txtRecord["host"])
            let txtPort = record.txtRecord["port"]
                .flatMap { Int($0.trimmingCharacters(in: .whitespacesAndNewlines)) }
                .flatMap { $0 > 0 ? $0 : nil }
            let effectivePort = resolved?.port ?? txtPort
            return DiscoveredLooperService(
                name: record.name,
                domain: record.domain,
                host: effectiveHost,
                port: effectivePort,
                txtRecord: record.txtRecord
            )
        }
        .sorted { $0.name.localizedCaseInsensitiveCompare($1.name) == .orderedAscending }
        continuation.yield(services)
    }

    #if canImport(dnssd)
    private func startSRVResolution(for record: BrowseRecord) {
        let resolver = BonjourSRVResolver(key: record.key, coordinator: self)
        let rawContext = Unmanaged.passRetained(resolver).toOpaque()
        var sdRef: DNSServiceRef?

        let status = DNSServiceResolve(
            &sdRef,
            0,
            record.interfaceIndex,
            record.name,
            record.type,
            record.domain,
            bonjourSRVResolveCallback,
            rawContext
        )

        guard status == kDNSServiceErr_NoError, let sdRef else {
            Unmanaged<BonjourSRVResolver>.fromOpaque(rawContext).release()
            return
        }

        resolver.sdRef = sdRef
        resolver.retainedContext = rawContext
        activeResolvers[record.key] = resolver

        let queueStatus = DNSServiceSetDispatchQueue(sdRef, queue)
        if queueStatus != kDNSServiceErr_NoError {
            resolver.finish()
            return
        }

        queue.asyncAfter(deadline: .now() + 5.0) { [weak resolver] in
            resolver?.finish()
        }
    }
    #endif
}

#if canImport(dnssd)
private final class BonjourSRVResolver: @unchecked Sendable {
    let key: String
    weak var coordinator: BonjourBrowseCoordinator?
    var sdRef: DNSServiceRef?
    var retainedContext: UnsafeMutableRawPointer?
    private(set) var isFinished = false

    init(key: String, coordinator: BonjourBrowseCoordinator) {
        self.key = key
        self.coordinator = coordinator
    }

    func finish() {
        guard !isFinished else { return }
        isFinished = true
        if let ref = sdRef {
            sdRef = nil
            DNSServiceRefDeallocate(ref)
        }
        coordinator?.activeResolvers.removeValue(forKey: key)
        if let ctx = retainedContext {
            retainedContext = nil
            Unmanaged<BonjourSRVResolver>.fromOpaque(ctx).release()
        }
    }
}

private let bonjourSRVResolveCallback: DNSServiceResolveReply = {
    _, _, _, errorCode, _, hostTarget, portBigEndian, _, _, context in
    guard let context else { return }
    let resolver = Unmanaged<BonjourSRVResolver>.fromOpaque(context).takeUnretainedValue()
    guard !resolver.isFinished else { return }

    if errorCode == kDNSServiceErr_NoError {
        let resolvedHost = hostTarget
            .map { String(cString: $0) }
            .flatMap { DiscoveredLooperService.normalizeHostCandidate($0) }
        let hostPort = Int(UInt16(bigEndian: portBigEndian))
        resolver.coordinator?.didResolve(
            key: resolver.key,
            host: resolvedHost,
            port: hostPort > 0 ? hostPort : nil
        )
    }
    resolver.finish()
}
#endif
#endif
