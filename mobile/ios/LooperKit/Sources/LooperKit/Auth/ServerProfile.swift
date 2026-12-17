import Foundation
#if canImport(Darwin)
import Darwin
#elseif canImport(Glibc)
import Glibc
#endif

/// Permission scope granted to a paired mobile device (`mobile_devices.scope`).
public enum DeviceScope: String, Codable, Sendable, Equatable, CaseIterable {
    case full
    case readOnly = "read_only"

    public var allowsWrites: Bool {
        self == .full
    }
}

/// Transport classification for a paired Looper endpoint.
public enum EndpointKind: String, Codable, Sendable, Equatable, Hashable, CaseIterable {
    case directLAN = "direct_lan"
    case directPublic = "direct_public"
    case relay = "relay"

    public var displayName: String {
        switch self {
        case .directLAN:
            return "Direct LAN"
        case .directPublic:
            return "Direct HTTPS"
        case .relay:
            return "Relay"
        }
    }
}

/// Validation errors for server base URLs and TLS certificate pins.
public enum ServerURLValidationError: Error, LocalizedError, Sendable, Equatable {
    case invalidURL(String)
    case insecureScheme(String)
    case loopbackNotAllowedOnDevice(String)
    case missingHost
    case credentialsNotAllowed
    case invalidCertificateFingerprint(String)

    public var errorDescription: String? {
        switch self {
        case .invalidURL(let raw):
            return "Invalid server URL: \(raw)"
        case .insecureScheme(let host):
            return "HTTPS is required for public server '\(host)'. Plain HTTP is only allowed for localhost or private LAN addresses (RFC1918, CGNAT, ULA/link-local, or .local)."
        case .loopbackNotAllowedOnDevice(let host):
            return "Cannot connect to loopback address '\(host)' from a physical iOS device because your Looper server is listening on your Mac's local loopback 127.0.0.1. Use your Mac's LAN IP (e.g. 192.168.x.x:8767), Tailscale IP, or Tunnel HTTPS URL instead."
        case .missingHost:
            return "Server URL must include a host."
        case .credentialsNotAllowed:
            return "Server URL must not contain embedded username or password."
        case .invalidCertificateFingerprint(let raw):
            return "Invalid SHA-256 certificate fingerprint: '\(raw)'. Expected 64 hexadecimal characters."
        }
    }
}

/// A single reachable endpoint for a paired Looper server instance.
public struct ServerEndpoint: Identifiable, Codable, Sendable, Equatable, Hashable {
    public var id: String { url.absoluteString }

    public var url: URL
    public var kind: EndpointKind
    public var pinnedCertSHA256: String?

    enum CodingKeys: String, CodingKey {
        case url
        case kind
        case pinnedCertSHA256
    }

    public init(
        url: URL,
        kind: EndpointKind? = nil,
        pinnedCertSHA256: String? = nil,
        allowLoopback: Bool = ServerProfile.defaultAllowLoopback
    ) throws {
        let hasPin = pinnedCertSHA256?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty == false
        let normalizedURL = try ServerProfile.validateAndNormalizeURL(
            url,
            preferHTTPS: hasPin,
            allowLoopback: allowLoopback
        )
        let resolvedKind = kind ?? Self.inferKind(for: normalizedURL)

        let normalizedPin: String?
        if let rawPin = pinnedCertSHA256?.trimmingCharacters(in: .whitespacesAndNewlines),
           !rawPin.isEmpty {
            let validated = try Self.normalizeCertSHA256(rawPin)
            // Certificate pinning only applies to HTTPS endpoints.
            normalizedPin = normalizedURL.scheme?.lowercased() == "https" ? validated : nil
        } else {
            normalizedPin = nil
        }

        self.url = normalizedURL
        self.kind = resolvedKind
        self.pinnedCertSHA256 = normalizedPin
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let rawURL = try container.decode(URL.self, forKey: .url)
        let normalizedURL = (try? ServerProfile.validateAndNormalizeURL(rawURL)) ?? rawURL
        let decodedKind = try container.decodeIfPresent(EndpointKind.self, forKey: .kind)
            ?? Self.inferKind(for: normalizedURL)
        let rawPin = try container.decodeIfPresent(String.self, forKey: .pinnedCertSHA256)
        let normalizedPin: String?
        if let rawPin, !rawPin.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
           normalizedURL.scheme?.lowercased() == "https",
           let validated = try? Self.normalizeCertSHA256(rawPin) {
            normalizedPin = validated
        } else {
            normalizedPin = nil
        }
        self.url = normalizedURL
        self.kind = decodedKind
        self.pinnedCertSHA256 = normalizedPin
    }

    /// True when this endpoint uses plaintext HTTP over a non-loopback private LAN address.
    public var isPlaintextLAN: Bool {
        guard url.scheme?.lowercased() == "http",
              let host = url.host else {
            return false
        }
        return ServerProfile.isPrivateLANHost(host) && !ServerProfile.isLocalDevelopmentHost(host)
    }

    /// Short 12-character hex prefix for UI display when a self-signed TLS cert pin is configured.
    public var fingerprintPrefix: String? {
        guard let pin = pinnedCertSHA256, !pin.isEmpty else { return nil }
        return String(pin.prefix(12))
    }

    /// Human-readable transport label for status badges.
    public var transportLabel: String {
        switch kind {
        case .directLAN:
            return isPlaintextLAN ? "LAN HTTP" : "Direct LAN"
        case .directPublic:
            return "Direct HTTPS"
        case .relay:
            return "Relay"
        }
    }

    /// Infers `EndpointKind` from the URL host when not explicitly specified.
    public static func inferKind(for url: URL, hasDirectLANPeer: Bool = false) -> EndpointKind {
        guard let host = url.host?.lowercased(), !host.isEmpty else {
            return .directPublic
        }
        if ServerProfile.isDirectLANHost(host) {
            return .directLAN
        }
        if hasDirectLANPeer && !ServerProfile.isIPAddressLiteral(host) {
            return .relay
        }
        return .directPublic
    }

    /// Normalizes a SHA-256 fingerprint (stripping optional `sha256:` prefix, colons, and whitespace)
    /// and validates that it is exactly 64 lowercase hexadecimal characters.
    public static func normalizeCertSHA256(_ raw: String) throws -> String {
        var working = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        let lower = working.lowercased()
        if lower.hasPrefix("sha256:") {
            working = String(working.dropFirst("sha256:".count))
        } else if lower.hasPrefix("sha-256:") {
            working = String(working.dropFirst("sha-256:".count))
        }

        let cleaned = working
            .replacingOccurrences(of: ":", with: "")
            .replacingOccurrences(of: " ", with: "")
            .replacingOccurrences(of: "\t", with: "")
            .replacingOccurrences(of: "\n", with: "")
            .replacingOccurrences(of: "\r", with: "")
            .lowercased()

        guard cleaned.count == 64,
              cleaned.unicodeScalars.allSatisfy({ scalar in
                  (scalar.value >= 48 && scalar.value <= 57) // 0-9
                      || (scalar.value >= 97 && scalar.value <= 102) // a-f
              }) else {
            throw ServerURLValidationError.invalidCertificateFingerprint(raw)
        }
        return cleaned
    }
}

/// Configuration for one paired Looper server instance, supporting ordered multi-endpoint
/// direct-first routing (`Direct LAN` / `Direct HTTPS` / optional `Relay`) and per-endpoint
/// self-signed TLS SHA-256 certificate pinning.
public struct ServerProfile: Identifiable, Codable, Sendable, Equatable, Hashable {
    public let id: UUID
    public var name: String
    public var endpoints: [ServerEndpoint]
    public var deviceId: String
    public var scope: DeviceScope
    public let createdAt: Date

    /// Primary endpoint URL (first entry in `endpoints`).
    public var baseURL: URL {
        get {
            endpoints.first?.url ?? URL(string: "https://localhost")!
        }
        set {
            let normalized = (try? Self.validateAndNormalizeURL(newValue)) ?? newValue
            if endpoints.isEmpty {
                endpoints = [ServerEndpoint(uncheckedURL: normalized)]
            } else {
                let existing = endpoints[0]
                let updatedKind = existing.url == normalized
                    ? existing.kind
                    : ServerEndpoint.inferKind(for: normalized)
                let updatedPin = (existing.url == normalized && normalized.scheme?.lowercased() == "https")
                    ? existing.pinnedCertSHA256
                    : nil
                endpoints[0] = ServerEndpoint(
                    uncheckedURL: normalized,
                    kind: updatedKind,
                    pinnedCertSHA256: updatedPin
                )
                deduplicateEndpointsPreservingOrder()
            }
        }
    }

    /// Ordered fallback URLs (all endpoints after the primary `baseURL`).
    public var alternateURLs: [URL] {
        get {
            guard endpoints.count > 1 else { return [] }
            return endpoints.dropFirst().map(\.url)
        }
        set {
            guard let primary = endpoints.first else { return }
            let existingByURL = Dictionary(uniqueKeysWithValues: endpoints.map { ($0.url, $0) })
            var rebuilt: [ServerEndpoint] = [primary]
            for raw in newValue {
                let normalized = (try? Self.validateAndNormalizeURL(raw)) ?? raw
                guard !rebuilt.contains(where: { $0.url == normalized }) else { continue }
                if let existing = existingByURL[normalized] {
                    rebuilt.append(existing)
                } else {
                    rebuilt.append(ServerEndpoint(uncheckedURL: normalized))
                }
            }
            endpoints = rebuilt
        }
    }

    enum CodingKeys: String, CodingKey {
        case id
        case name
        case baseURL
        case alternateURLs
        case endpoints
        case deviceId
        case scope
        case createdAt
    }

    public init(
        id: UUID = UUID(),
        name: String,
        baseURL: URL,
        alternateURLs: [URL] = [],
        deviceId: String,
        scope: DeviceScope = .full,
        createdAt: Date = Date()
    ) throws {
        let primary = try ServerEndpoint(url: baseURL)
        var built: [ServerEndpoint] = [primary]
        for alt in alternateURLs {
            let candidate = try ServerEndpoint(url: alt)
            if !built.contains(where: { $0.url == candidate.url }) {
                built.append(candidate)
            }
        }
        try self.init(
            id: id,
            name: name,
            endpoints: built,
            deviceId: deviceId,
            scope: scope,
            createdAt: createdAt
        )
    }

    public init(
        id: UUID = UUID(),
        name: String,
        endpoints: [ServerEndpoint],
        deviceId: String,
        scope: DeviceScope = .full,
        createdAt: Date = Date()
    ) throws {
        guard !endpoints.isEmpty else {
            throw ServerURLValidationError.missingHost
        }

        var normalizedEndpoints: [ServerEndpoint] = []
        for endpoint in endpoints {
            let validated = try ServerEndpoint(
                url: endpoint.url,
                kind: endpoint.kind,
                pinnedCertSHA256: endpoint.pinnedCertSHA256
            )
            if !normalizedEndpoints.contains(where: { $0.url == validated.url }) {
                normalizedEndpoints.append(validated)
            }
        }

        let primaryURL = normalizedEndpoints[0].url
        self.id = id
        self.name = name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            ? (primaryURL.host ?? "Looper")
            : name.trimmingCharacters(in: .whitespacesAndNewlines)
        self.endpoints = normalizedEndpoints
        self.deviceId = deviceId
        self.scope = scope
        self.createdAt = createdAt
    }

    /// Backward-compatible decoder supporting both legacy JSON (`baseURL` + optional `alternateURLs`)
    /// and v1.1 JSON with rich `endpoints` (`kind` + `pinnedCertSHA256`).
    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.id = try container.decode(UUID.self, forKey: .id)
        self.name = try container.decode(String.self, forKey: .name)
        self.deviceId = try container.decode(String.self, forKey: .deviceId)
        self.scope = try container.decodeIfPresent(DeviceScope.self, forKey: .scope) ?? .full
        self.createdAt = try container.decodeIfPresent(Date.self, forKey: .createdAt) ?? Date()

        if let decodedEndpoints = try container.decodeIfPresent([ServerEndpoint].self, forKey: .endpoints),
           !decodedEndpoints.isEmpty {
            var deduped: [ServerEndpoint] = []
            for ep in decodedEndpoints where !deduped.contains(where: { $0.url == ep.url }) {
                deduped.append(ep)
            }
            self.endpoints = deduped
        } else {
            let decodedBase = try container.decode(URL.self, forKey: .baseURL)
            let decodedAlternates = try container.decodeIfPresent([URL].self, forKey: .alternateURLs) ?? []
            var built: [ServerEndpoint] = [ServerEndpoint(uncheckedURL: decodedBase)]
            for alt in decodedAlternates where !built.contains(where: { $0.url == alt }) {
                built.append(ServerEndpoint(uncheckedURL: alt))
            }
            self.endpoints = built
        }
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(id, forKey: .id)
        try container.encode(name, forKey: .name)
        try container.encode(baseURL, forKey: .baseURL)
        try container.encode(alternateURLs, forKey: .alternateURLs)
        try container.encode(endpoints, forKey: .endpoints)
        try container.encode(deviceId, forKey: .deviceId)
        try container.encode(scope, forKey: .scope)
        try container.encode(createdAt, forKey: .createdAt)
    }

    /// Ordered candidate URLs matching `endpoints`.
    public var candidateURLs: [URL] {
        endpoints.map(\.url)
    }

    /// Looks up the rich `ServerEndpoint` matching `url`.
    public func endpoint(for url: URL) -> ServerEndpoint? {
        let normalized = (try? Self.validateAndNormalizeURL(url)) ?? url
        return endpoints.first { $0.url == normalized }
    }

    /// Returns a copy of this profile pointing at a specific reachable endpoint while preserving
    /// `id`, `tokenKey`, and all endpoint metadata (`kind`, `pinnedCertSHA256`).
    public func usingEndpoint(_ endpointURL: URL) throws -> ServerProfile {
        let normalized = try Self.validateAndNormalizeURL(endpointURL)
        let promoted: ServerEndpoint
        if let existing = endpoint(for: normalized) {
            promoted = existing
        } else {
            promoted = try ServerEndpoint(url: normalized)
        }
        let remaining = endpoints.filter { $0.url != normalized }
        return try ServerProfile(
            id: id,
            name: name,
            endpoints: [promoted] + remaining,
            deviceId: deviceId,
            scope: scope,
            createdAt: createdAt
        )
    }

    /// Validates and appends a fallback URL if not already present.
    public mutating func addAlternateURL(_ url: URL) throws {
        let endpoint = try ServerEndpoint(url: url)
        try addEndpoint(endpoint)
    }

    public mutating func removeAlternateURL(_ url: URL) {
        let normalized = (try? Self.validateAndNormalizeURL(url)) ?? url
        guard endpoints.count > 1 else { return }
        if endpoints.first?.url == normalized {
            return
        }
        endpoints.removeAll { $0.url == normalized }
    }

    /// Validates and appends a rich endpoint if its normalized URL is not already present.
    public mutating func addEndpoint(_ endpoint: ServerEndpoint) throws {
        let validated = try ServerEndpoint(
            url: endpoint.url,
            kind: endpoint.kind,
            pinnedCertSHA256: endpoint.pinnedCertSHA256
        )
        guard !endpoints.contains(where: { $0.url == validated.url }) else { return }
        endpoints.append(validated)
    }

    /// Removes an endpoint by URL unless it is the only remaining endpoint.
    public mutating func removeEndpoint(url: URL) {
        guard endpoints.count > 1 else { return }
        let normalized = (try? Self.validateAndNormalizeURL(url)) ?? url
        endpoints.removeAll { $0.url == normalized }
    }

    /// Replaces metadata (kind / certificate pin) for an existing endpoint URL.
    public mutating func updateEndpoint(_ endpoint: ServerEndpoint) throws {
        let validated = try ServerEndpoint(
            url: endpoint.url,
            kind: endpoint.kind,
            pinnedCertSHA256: endpoint.pinnedCertSHA256
        )
        if let idx = endpoints.firstIndex(where: { $0.url == validated.url }) {
            endpoints[idx] = validated
        }
    }

    /// Reorders endpoints using SwiftUI `List.onMove` semantics.
    public mutating func moveEndpoints(fromOffsets source: IndexSet, toOffset destination: Int) {
        var reordered = endpoints
        let moving = source.sorted().map { reordered[$0] }
        for index in source.sorted(by: >) {
            reordered.remove(at: index)
        }
        let adjustedDestination = destination - source.filter { $0 < destination }.count
        let clampedDestination = max(0, min(adjustedDestination, reordered.count))
        reordered.insert(contentsOf: moving, at: clampedDestination)
        endpoints = reordered
    }

    private mutating func deduplicateEndpointsPreservingOrder() {
        var seen = Set<URL>()
        endpoints = endpoints.filter { seen.insert($0.url).inserted }
    }

    /// Default loopback policy: allowed on macOS tests and iOS Simulator, rejected on physical iOS devices
    /// where `127.0.0.1` / `localhost` / `::1` would resolve to the phone itself instead of the Mac host.
    public static var defaultAllowLoopback: Bool {
        #if !targetEnvironment(simulator) && os(iOS)
        return false
        #else
        return true
        #endif
    }

    /// Parses and normalizes a raw server URL string, supporting bare host/IP inputs without an explicit
    /// `http://` or `https://` scheme (e.g. `192.168.1.238:8767`, `my-mac.local:8767`, `100.64.1.2:8767`,
    /// `looper.example.com`).
    ///
    /// Scheme-less private LAN / `.local` / CGNAT / loopback hosts default to `http://` unless
    /// `preferHTTPS` is `true` (e.g. when a TLS certificate fingerprint is supplied); scheme-less
    /// public hosts always default to `https://`.
    public static func validateAndNormalizeURL(
        _ rawString: String,
        preferHTTPS: Bool = false,
        allowLoopback: Bool = ServerProfile.defaultAllowLoopback
    ) throws -> URL {
        let trimmed = rawString.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              trimmed.rangeOfCharacter(from: .whitespacesAndNewlines) == nil else {
            throw ServerURLValidationError.invalidURL(rawString)
        }

        if trimmed.contains("://") {
            guard let parsed = URL(string: trimmed) else {
                throw ServerURLValidationError.invalidURL(rawString)
            }
            return try validateAndNormalizeURL(parsed, preferHTTPS: preferHTTPS, allowLoopback: allowLoopback)
        }

        // Reject incomplete scheme-only inputs like "http:" or "https:" while allowing bare IPv6 literals like "fe80::".
        let isBareIPv6 = parseIPv6Bytes(trimmed) != nil
        if !isBareIPv6 && trimmed.hasSuffix(":") {
            throw ServerURLValidationError.invalidURL(rawString)
        }

        let authorityCandidate = isBareIPv6 ? "[\(trimmed)]" : trimmed
        guard var probeComponents = URLComponents(string: "http://\(authorityCandidate)"),
              let probeHost = probeComponents.host?.lowercased(),
              !probeHost.isEmpty else {
            throw ServerURLValidationError.invalidURL(rawString)
        }

        let chosenScheme: String
        if preferHTTPS {
            chosenScheme = "https"
        } else if isDirectLANHost(probeHost) {
            chosenScheme = "http"
        } else {
            chosenScheme = "https"
        }

        probeComponents.scheme = chosenScheme
        guard let builtURL = probeComponents.url else {
            throw ServerURLValidationError.invalidURL(rawString)
        }
        return try validateAndNormalizeURL(builtURL, preferHTTPS: preferHTTPS, allowLoopback: allowLoopback)
    }

    /// Validates that public servers use `https://`, while allowing `http://` for loopback
    /// (`127.0.0.1`, `localhost`, `[::1]`) and private LAN addresses (RFC1918, RFC6598 CGNAT
    /// `100.64.0.0/10`, IPv6 ULA `fc00::/7`, IPv6 link-local `fe80::/10`, and `.local` Bonjour names).
    /// Plaintext `http://` to public hosts is always rejected.
    ///
    /// Also handles scheme-less `URL` instances (e.g. `URL(string: "my-mac.local:8767")` where RFC 3986
    /// parses `"my-mac.local"` as `scheme` with `host == nil`) and rejects loopback hosts when
    /// `allowLoopback == false` (default on physical iOS devices).
    public static func validateAndNormalizeURL(
        _ url: URL,
        preferHTTPS: Bool = false,
        allowLoopback: Bool = ServerProfile.defaultAllowLoopback
    ) throws -> URL {
        if !url.absoluteString.contains("://") {
            return try validateAndNormalizeURL(
                url.absoluteString,
                preferHTTPS: preferHTTPS,
                allowLoopback: allowLoopback
            )
        }

        guard var components = URLComponents(url: url, resolvingAgainstBaseURL: false) else {
            throw ServerURLValidationError.invalidURL(url.absoluteString)
        }
        guard let scheme = components.scheme?.lowercased(), !scheme.isEmpty else {
            throw ServerURLValidationError.invalidURL(url.absoluteString)
        }
        guard let host = components.host?.lowercased(), !host.isEmpty else {
            throw ServerURLValidationError.missingHost
        }
        if components.user != nil || components.password != nil {
            throw ServerURLValidationError.credentialsNotAllowed
        }

        if !allowLoopback && isLocalDevelopmentHost(host) {
            throw ServerURLValidationError.loopbackNotAllowedOnDevice(host)
        }

        switch scheme {
        case "https":
            break
        case "http":
            guard isAllowedPlaintextHost(host) else {
                throw ServerURLValidationError.insecureScheme(host)
            }
        default:
            throw ServerURLValidationError.insecureScheme(host)
        }

        // Strip trailing slashes and query/fragment so path appending stays canonical.
        components.scheme = scheme
        components.host = host
        components.query = nil
        components.fragment = nil
        while components.path.hasSuffix("/") {
            components.path.removeLast()
        }

        guard let normalized = components.url else {
            throw ServerURLValidationError.invalidURL(url.absoluteString)
        }
        return normalized
    }

    /// True for loopback hosts (`localhost`, `127.0.0.0/8`, `::1`).
    public static func isLocalDevelopmentHost(_ host: String) -> Bool {
        let stripped = stripIPv6BracketsAndZone(host)
        if stripped == "localhost" || stripped == "::1" || stripped == "127.0.0.1" {
            return true
        }
        if let v4 = parseIPv4Octets(stripped) {
            return v4.0 == 127
        }
        if let v6 = parseIPv6Bytes(stripped) {
            // ::1
            if v6[0 ..< 15].allSatisfy({ $0 == 0 }) && v6[15] == 1 {
                return true
            }
            // IPv4-mapped loopback ::ffff:127.0.0.0/8
            if isIPv4MappedIPv6(v6), v6[12] == 127 {
                return true
            }
        }
        return false
    }

    /// True for private LAN / VPN hosts permitted for direct LAN routing:
    /// RFC1918 (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`),
    /// RFC6598 CGNAT (`100.64.0.0/10`), IPv6 ULA (`fc00::/7`),
    /// IPv6 link-local (`fe80::/10`), and Bonjour `.local` hostnames.
    public static func isPrivateLANHost(_ host: String) -> Bool {
        let stripped = stripIPv6BracketsAndZone(host)
        guard !stripped.isEmpty else { return false }

        // Bonjour / mDNS `.local` hostnames (must have a non-empty label before `.local`).
        let trimmedDot = stripped.hasSuffix(".") ? String(stripped.dropLast()) : stripped
        if trimmedDot.hasSuffix(".local"), trimmedDot.count > ".local".count {
            let prefix = trimmedDot.dropLast(".local".count)
            if !prefix.isEmpty && !prefix.hasSuffix(".") {
                return true
            }
        }

        if let v4 = parseIPv4Octets(stripped) {
            return isPrivateIPv4(v4)
        }

        if let v6 = parseIPv6Bytes(stripped) {
            // IPv4-mapped IPv6 ::ffff:a.b.c.d
            if isIPv4MappedIPv6(v6) {
                return isPrivateIPv4((v6[12], v6[13], v6[14], v6[15]))
            }
            // IPv6 ULA fc00::/7 (first byte 0xfc or 0xfd)
            if (v6[0] & 0xFE) == 0xFC {
                return true
            }
            // IPv6 link-local fe80::/10 (first byte 0xfe, top 2 bits of second byte == 0b10)
            if v6[0] == 0xFE && (v6[1] & 0xC0) == 0x80 {
                return true
            }
        }

        return false
    }

    /// True when the host is loopback or a private LAN / Bonjour host.
    public static func isDirectLANHost(_ host: String) -> Bool {
        isLocalDevelopmentHost(host) || isPrivateLANHost(host)
    }

    /// True when plaintext `http://` is permitted by Looper's transport security policy.
    public static func isAllowedPlaintextHost(_ host: String) -> Bool {
        isDirectLANHost(host)
    }

    /// True when `host` is a raw IPv4 or IPv6 address literal.
    public static func isIPAddressLiteral(_ host: String) -> Bool {
        let stripped = stripIPv6BracketsAndZone(host)
        return parseIPv4Octets(stripped) != nil || parseIPv6Bytes(stripped) != nil
    }

    // MARK: - IP Parsing Helpers

    private static func stripIPv6BracketsAndZone(_ host: String) -> String {
        var value = host.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if value.hasPrefix("[") && value.hasSuffix("]") {
            value = String(value.dropFirst().dropLast())
        }
        if let zoneIndex = value.firstIndex(of: "%") {
            value = String(value[..<zoneIndex])
        }
        return value
    }

    private static func isPrivateIPv4(_ octets: (UInt8, UInt8, UInt8, UInt8)) -> Bool {
        switch octets.0 {
        case 10:
            // RFC1918 10.0.0.0/8
            return true
        case 172:
            // RFC1918 172.16.0.0/12 (172.16.x.x - 172.31.x.x)
            return octets.1 >= 16 && octets.1 <= 31
        case 192:
            // RFC1918 192.168.0.0/16
            return octets.1 == 168
        case 100:
            // RFC6598 CGNAT 100.64.0.0/10 (100.64.x.x - 100.127.x.x, e.g. Tailscale)
            return octets.1 >= 64 && octets.1 <= 127
        default:
            return false
        }
    }

    private static func isIPv4MappedIPv6(_ bytes: [UInt8]) -> Bool {
        guard bytes.count == 16 else { return false }
        return bytes[0 ..< 10].allSatisfy { $0 == 0 } && bytes[10] == 0xFF && bytes[11] == 0xFF
    }

    private static func parseIPv4Octets(_ string: String) -> (UInt8, UInt8, UInt8, UInt8)? {
        var addr = in_addr()
        let result = string.withCString { inet_pton(AF_INET, $0, &addr) }
        guard result == 1 else { return nil }
        let raw = UInt32(bigEndian: addr.s_addr)
        return (
            UInt8((raw >> 24) & 0xFF),
            UInt8((raw >> 16) & 0xFF),
            UInt8((raw >> 8) & 0xFF),
            UInt8(raw & 0xFF)
        )
    }

    private static func parseIPv6Bytes(_ string: String) -> [UInt8]? {
        guard string.contains(":") else { return nil }
        var addr = in6_addr()
        let result = string.withCString { inet_pton(AF_INET6, $0, &addr) }
        guard result == 1 else { return nil }
        return withUnsafeBytes(of: &addr) { Array($0) }
    }

    /// Convenience for building an endpoint URL under any validated server `baseURL`.
    /// Preserves custom base path prefixes (e.g. `/apps/relay/s/mac`) without double slashes
    /// and cleanly splits optional `?query` suffixes passed inside `path`.
    public static func endpointURL(baseURL: URL, path: String) -> URL {
        let parts = path.split(separator: "?", maxSplits: 1, omittingEmptySubsequences: false)
        let rawPath = String(parts[0])
        let trimmed = rawPath.hasPrefix("/") ? rawPath : "/\(rawPath)"
        guard var components = URLComponents(url: baseURL, resolvingAgainstBaseURL: false) else {
            return baseURL.appendingPathComponent(trimmed)
        }
        var basePath = components.path
        while basePath.hasSuffix("/") {
            basePath.removeLast()
        }
        components.path = basePath + trimmed
        if parts.count == 2 {
            let querySuffix = String(parts[1])
            if let existing = components.percentEncodedQuery, !existing.isEmpty {
                components.percentEncodedQuery = "\(existing)&\(querySuffix)"
            } else {
                components.percentEncodedQuery = querySuffix
            }
        }
        return components.url ?? baseURL.appendingPathComponent(trimmed)
    }

    /// Convenience for building an endpoint URL under this server's `baseURL`.
    public func endpointURL(path: String) -> URL {
        Self.endpointURL(baseURL: baseURL, path: path)
    }

    /// Keychain lookup key scoped per server profile and device ID.
    public var tokenKey: String {
        "looper.device_token.\(id.uuidString).\(deviceId)"
    }
}

private extension ServerEndpoint {
    /// Internal initializer used during backward-compatible decoding where URLs were already persisted.
    init(uncheckedURL: URL, kind: EndpointKind? = nil, pinnedCertSHA256: String? = nil) {
        self.url = uncheckedURL
        self.kind = kind ?? Self.inferKind(for: uncheckedURL)
        self.pinnedCertSHA256 = uncheckedURL.scheme?.lowercased() == "https" ? pinnedCertSHA256 : nil
    }
}
