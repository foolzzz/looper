import Foundation

/// Permission scope granted to a paired mobile device (`mobile_devices.scope`).
public enum DeviceScope: String, Codable, Sendable, Equatable, CaseIterable {
    case full
    case readOnly = "read_only"

    public var allowsWrites: Bool {
        self == .full
    }
}

/// Validation errors for server base URLs.
public enum ServerURLValidationError: Error, LocalizedError, Sendable, Equatable {
    case invalidURL(String)
    case insecureScheme(String)
    case missingHost
    case credentialsNotAllowed

    public var errorDescription: String? {
        switch self {
        case .invalidURL(let raw):
            return "Invalid server URL: \(raw)"
        case .insecureScheme(let host):
            return "HTTPS is required for remote server '\(host)'. Plain HTTP is only allowed for localhost or 127.0.0.1 during Simulator development."
        case .missingHost:
            return "Server URL must include a host."
        case .credentialsNotAllowed:
            return "Server URL must not contain embedded username or password."
        }
    }
}

/// Configuration for one paired Looper server instance, supporting a primary `baseURL`
/// plus optional ordered `alternateURLs` for automatic transport failover (e.g. Cloudflare Tunnel + Tailscale/LAN).
public struct ServerProfile: Identifiable, Codable, Sendable, Equatable, Hashable {
    public let id: UUID
    public var name: String
    public var baseURL: URL
    public var alternateURLs: [URL]
    public var deviceId: String
    public var scope: DeviceScope
    public let createdAt: Date

    enum CodingKeys: String, CodingKey {
        case id
        case name
        case baseURL
        case alternateURLs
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
        let normalized = try Self.validateAndNormalizeURL(baseURL)
        var normalizedAlternates: [URL] = []
        for alt in alternateURLs {
            let candidate = try Self.validateAndNormalizeURL(alt)
            if candidate != normalized && !normalizedAlternates.contains(candidate) {
                normalizedAlternates.append(candidate)
            }
        }
        self.id = id
        self.name = name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            ? (normalized.host ?? "Looper")
            : name.trimmingCharacters(in: .whitespacesAndNewlines)
        self.baseURL = normalized
        self.alternateURLs = normalizedAlternates
        self.deviceId = deviceId
        self.scope = scope
        self.createdAt = createdAt
    }

    /// Backward-compatible decoder defaulting `alternateURLs` to `[]` when absent.
    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.id = try container.decode(UUID.self, forKey: .id)
        self.name = try container.decode(String.self, forKey: .name)
        self.baseURL = try container.decode(URL.self, forKey: .baseURL)
        self.alternateURLs = try container.decodeIfPresent([URL].self, forKey: .alternateURLs) ?? []
        self.deviceId = try container.decode(String.self, forKey: .deviceId)
        self.scope = try container.decodeIfPresent(DeviceScope.self, forKey: .scope) ?? .full
        self.createdAt = try container.decodeIfPresent(Date.self, forKey: .createdAt) ?? Date()
    }

    /// Ordered candidate endpoints: primary `baseURL` first, followed by deduplicated `alternateURLs`.
    public var candidateURLs: [URL] {
        var result: [URL] = [baseURL]
        for alt in alternateURLs where !result.contains(alt) {
            result.append(alt)
        }
        return result
    }

    /// Returns a copy of this profile pointing at a specific reachable endpoint while preserving `id` & `tokenKey`.
    public func usingEndpoint(_ endpoint: URL) throws -> ServerProfile {
        let normalized = try Self.validateAndNormalizeURL(endpoint)
        return try ServerProfile(
            id: id,
            name: name,
            baseURL: normalized,
            alternateURLs: candidateURLs.filter { $0 != normalized },
            deviceId: deviceId,
            scope: scope,
            createdAt: createdAt
        )
    }

    /// Validates and appends a fallback URL if not already present.
    public mutating func addAlternateURL(_ url: URL) throws {
        let normalized = try Self.validateAndNormalizeURL(url)
        guard normalized != baseURL, !alternateURLs.contains(normalized) else { return }
        alternateURLs.append(normalized)
    }

    public mutating func removeAlternateURL(_ url: URL) {
        alternateURLs.removeAll { $0 == url }
    }

    /// Validates that remote servers use `https://`, while allowing `http://127.0.0.1`,
    /// `http://localhost`, and `http://[::1]` for local Simulator development only.
    public static func validateAndNormalizeURL(_ url: URL) throws -> URL {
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

        switch scheme {
        case "https":
            break
        case "http":
            guard isLocalDevelopmentHost(host) else {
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

    public static func isLocalDevelopmentHost(_ host: String) -> Bool {
        let normalized = host.lowercased()
        return normalized == "127.0.0.1"
            || normalized == "localhost"
            || normalized == "::1"
            || normalized == "[::1]"
    }

    /// Convenience for building an endpoint URL under any validated server `baseURL`.
    public static func endpointURL(baseURL: URL, path: String) -> URL {
        let trimmed = path.hasPrefix("/") ? path : "/\(path)"
        guard var components = URLComponents(url: baseURL, resolvingAgainstBaseURL: false) else {
            return baseURL.appendingPathComponent(trimmed)
        }
        components.path = components.path + trimmed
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
