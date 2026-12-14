import Foundation
#if canImport(Network)
import Network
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

    /// Suggested HTTPS URL (from TXT `url` record when advertised, otherwise derived from host/port).
    public var suggestedURL: URL? {
        if let advertised = txtRecord["url"]?.trimmingCharacters(in: .whitespacesAndNewlines),
           !advertised.isEmpty,
           let parsed = URL(string: advertised),
           let normalized = try? ServerProfile.validateAndNormalizeURL(parsed) {
            return normalized
        }

        let resolvedHost = (host ?? txtRecord["host"] ?? "\(name).local")
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .trimmingCharacters(in: CharacterSet(charactersIn: "."))
        guard !resolvedHost.isEmpty else { return nil }

        let resolvedPort = port ?? txtRecord["port"].flatMap(Int.init)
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

    /// Optional certificate fingerprint hint advertised via Bonjour TXT `fp` record.
    public var certFingerprintHint: String? {
        let raw = txtRecord["fp"]?.trimmingCharacters(in: .whitespacesAndNewlines)
        return (raw?.isEmpty == false) ? raw : nil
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
/// Real Bonjour / mDNS browser discovering `_looper._tcp` services on the local network.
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

            browser.browseResultsChangedHandler = { results, _ in
                let services: [DiscoveredLooperService] = results.compactMap { result in
                    guard case .service(let name, _, let domain, _) = result.endpoint else {
                        return nil
                    }
                    var txt: [String: String] = [:]
                    if case .bonjour(let record) = result.metadata {
                        for (key, entry) in record.dictionary {
                            txt[key] = entry
                        }
                    }
                    return DiscoveredLooperService(
                        name: name,
                        domain: domain,
                        host: txt["host"],
                        port: txt["port"].flatMap(Int.init),
                        txtRecord: txt
                    )
                }
                .sorted { $0.name.localizedCaseInsensitiveCompare($1.name) == .orderedAscending }
                continuation.yield(services)
            }

            browser.stateUpdateHandler = { state in
                switch state {
                case .failed, .cancelled:
                    continuation.finish()
                default:
                    break
                }
            }

            continuation.onTermination = { _ in
                browser.cancel()
            }

            browser.start(queue: queue)
        }
    }
}
#endif
