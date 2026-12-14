import Foundation

/// Errors thrown while parsing a `looper://pair?url=...&code=...` URI or pasted JSON pairing payload.
public enum PairingURIError: Error, LocalizedError, Sendable, Equatable {
    case invalidURI
    case unsupportedScheme(String?)
    case unsupportedAction(String?)
    case missingServerURL
    case missingCode
    case invalidCodeFormat
    case invalidFingerprint(String)
    case invalidServerURL(ServerURLValidationError)

    public var errorDescription: String? {
        switch self {
        case .invalidURI:
            return "The pairing payload is not a valid Looper pairing URI or JSON object."
        case .unsupportedScheme(let scheme):
            return "Expected 'looper://' URI scheme, got '\(scheme ?? "none")'."
        case .unsupportedAction(let action):
            return "Expected 'pair' pairing action, got '\(action ?? "none")'."
        case .missingServerURL:
            return "Pairing payload is missing the 'url' parameter."
        case .missingCode:
            return "Pairing payload is missing the 'code' parameter."
        case .invalidCodeFormat:
            return "Pairing code is empty or contains invalid characters."
        case .invalidFingerprint(let raw):
            return "Invalid TLS certificate fingerprint '\(raw)'. Expected a 64-character SHA-256 hex digest."
        case .invalidServerURL(let underlying):
            return underlying.localizedDescription
        }
    }
}

/// Parsed payload from a desktop pairing QR code, `looper://pair?...` deep link (v1.0 & v1.1),
/// or pasted JSON object (`{"url": "...", "code": "...", "name": "...", "alt": [...], "fp": "..."}`).
public struct PairingURI: Identifiable, Sendable, Equatable {
    public var id: String { "\(serverURL.absoluteString)#\(code)" }

    public let serverURL: URL
    public let code: String
    public let suggestedName: String?
    public let alternateURLs: [URL]
    public let pinnedCertSHA256: String?
    public let endpoints: [ServerEndpoint]

    public init(
        serverURL: URL,
        code: String,
        suggestedName: String? = nil,
        alternateURLs: [URL] = [],
        pinnedCertSHA256: String? = nil,
        endpoints explicitEndpoints: [ServerEndpoint]? = nil
    ) throws {
        let normalizedPrimary: URL
        do {
            normalizedPrimary = try ServerProfile.validateAndNormalizeURL(serverURL)
        } catch let error as ServerURLValidationError {
            throw PairingURIError.invalidServerURL(error)
        }

        let trimmedCode = code.trimmingCharacters(in: .whitespacesAndNewlines)
        guard Self.isValidCode(trimmedCode) else {
            throw PairingURIError.invalidCodeFormat
        }

        let normalizedPin: String?
        if let rawPin = pinnedCertSHA256?.trimmingCharacters(in: .whitespacesAndNewlines),
           !rawPin.isEmpty {
            do {
                normalizedPin = try ServerEndpoint.normalizeCertSHA256(rawPin)
            } catch {
                throw PairingURIError.invalidFingerprint(rawPin)
            }
        } else {
            normalizedPin = nil
        }

        let builtEndpoints: [ServerEndpoint]
        if let explicitEndpoints, !explicitEndpoints.isEmpty {
            var deduped: [ServerEndpoint] = []
            for ep in explicitEndpoints {
                let validated: ServerEndpoint
                do {
                    validated = try ServerEndpoint(
                        url: ep.url,
                        kind: ep.kind,
                        pinnedCertSHA256: ep.pinnedCertSHA256
                    )
                } catch ServerURLValidationError.invalidCertificateFingerprint(let raw) {
                    throw PairingURIError.invalidFingerprint(raw)
                } catch let error as ServerURLValidationError {
                    throw PairingURIError.invalidServerURL(error)
                }
                if !deduped.contains(where: { $0.url == validated.url }) {
                    deduped.append(validated)
                }
            }
            builtEndpoints = deduped
        } else {
            var normalizedURLs: [URL] = [normalizedPrimary]
            for alt in alternateURLs {
                let candidate: URL
                do {
                    candidate = try ServerProfile.validateAndNormalizeURL(alt)
                } catch let error as ServerURLValidationError {
                    throw PairingURIError.invalidServerURL(error)
                }
                if !normalizedURLs.contains(candidate) {
                    normalizedURLs.append(candidate)
                }
            }
            builtEndpoints = try Self.buildEndpoints(
                urls: normalizedURLs,
                topLevelFingerprint: normalizedPin
            )
        }

        self.serverURL = builtEndpoints[0].url
        self.alternateURLs = Array(builtEndpoints.dropFirst().map(\.url))
        self.endpoints = builtEndpoints
        self.code = trimmedCode
        self.pinnedCertSHA256 = normalizedPin
        let trimmedName = suggestedName?.trimmingCharacters(in: .whitespacesAndNewlines)
        self.suggestedName = (trimmedName?.isEmpty == false) ? trimmedName : nil
    }

    /// Parses a deep-link `URL` delivered by iOS `.onOpenURL`.
    public static func parse(url: URL) throws -> PairingURI {
        try parse(url.absoluteString)
    }

    /// Parses either:
    /// - a `looper://pair?url=<encoded>&code=<code>[&name=<label>][&alt=<url>][&fp=<sha256>]` URI, or
    /// - a pasted JSON object with `url`, `code`, optional `name`, `alt`/`endpoints`, and `fp`/`cert_sha256`.
    public static func parse(_ rawString: String) throws -> PairingURI {
        let trimmed = rawString.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            throw PairingURIError.invalidURI
        }

        if trimmed.hasPrefix("{") {
            return try parseJSONPayload(trimmed)
        }

        guard let components = URLComponents(string: trimmed) else {
            throw PairingURIError.invalidURI
        }

        let scheme = components.scheme?.lowercased()
        guard scheme == "looper" else {
            throw PairingURIError.unsupportedScheme(components.scheme)
        }

        let action = (components.host ?? "").lowercased()
        guard action == "pair" else {
            throw PairingURIError.unsupportedAction(components.host)
        }

        let queryItems = components.queryItems ?? []
        guard let rawURL = queryItems.first(where: { $0.name == "url" })?.value,
              !rawURL.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            throw PairingURIError.missingServerURL
        }

        guard let rawCode = queryItems.first(where: { $0.name == "code" })?.value,
              !rawCode.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            throw PairingURIError.missingCode
        }

        guard let parsedURL = URL(string: rawURL.trimmingCharacters(in: .whitespacesAndNewlines)) else {
            throw PairingURIError.invalidServerURL(.invalidURL(rawURL))
        }

        var altURLs: [URL] = []
        for item in queryItems where item.name == "alt" {
            let trimmedAlt = item.value?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            guard !trimmedAlt.isEmpty else { continue }
            guard let parsedAlt = URL(string: trimmedAlt) else {
                throw PairingURIError.invalidServerURL(.invalidURL(trimmedAlt))
            }
            altURLs.append(parsedAlt)
        }

        let rawFP = queryItems.first(where: { $0.name == "fp" || $0.name == "cert_sha256" })?.value
        let suggestedName = queryItems.first(where: { $0.name == "name" })?.value

        return try PairingURI(
            serverURL: parsedURL,
            code: rawCode,
            suggestedName: suggestedName,
            alternateURLs: altURLs,
            pinnedCertSHA256: rawFP
        )
    }

    private static func parseJSONPayload(_ rawJSON: String) throws -> PairingURI {
        enum StringOrArray: Decodable {
            case single(String)
            case many([String])

            init(from decoder: any Decoder) throws {
                let container = try decoder.singleValueContainer()
                if let list = try? container.decode([String].self) {
                    self = .many(list)
                } else {
                    self = .single(try container.decode(String.self))
                }
            }

            var values: [String] {
                switch self {
                case .single(let value): return [value]
                case .many(let list): return list
                }
            }
        }

        struct EndpointObjectDTO: Decodable {
            let url: String
            let kind: String?
            let fp: String?
            let cert_sha256: String?
            let pinned_cert_sha256: String?
        }

        enum EndpointEntryDTO: Decodable {
            case urlString(String)
            case object(EndpointObjectDTO)

            init(from decoder: any Decoder) throws {
                let container = try decoder.singleValueContainer()
                if let urlStr = try? container.decode(String.self) {
                    self = .urlString(urlStr)
                } else {
                    self = .object(try container.decode(EndpointObjectDTO.self))
                }
            }
        }

        struct JSONPairingDTO: Decodable {
            let url: String?
            let server_url: String?
            let code: String?
            let pairing_code: String?
            let name: String?
            let server_name: String?
            let alt: StringOrArray?
            let alternate_urls: [String]?
            let endpoints: [EndpointEntryDTO]?
            let fp: String?
            let cert_sha256: String?
            let pinned_cert_sha256: String?
        }

        guard let data = rawJSON.data(using: .utf8),
              let dto = try? JSONDecoder().decode(JSONPairingDTO.self, from: data) else {
            throw PairingURIError.invalidURI
        }

        let rawCode = (dto.code ?? dto.pairing_code)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        guard !rawCode.isEmpty else {
            throw PairingURIError.missingCode
        }

        let topLevelRawFP = (dto.fp ?? dto.cert_sha256 ?? dto.pinned_cert_sha256)?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let normalizedTopLevelFP: String?
        if let topLevelRawFP, !topLevelRawFP.isEmpty {
            do {
                normalizedTopLevelFP = try ServerEndpoint.normalizeCertSHA256(topLevelRawFP)
            } catch {
                throw PairingURIError.invalidFingerprint(topLevelRawFP)
            }
        } else {
            normalizedTopLevelFP = nil
        }

        var specs: [RawEndpointSpec] = []
        func appendIfNew(_ spec: RawEndpointSpec?) {
            guard let spec else { return }
            if !specs.contains(where: { $0.url == spec.url }) {
                specs.append(spec)
            }
        }

        if let rawPrimary = (dto.url ?? dto.server_url)?.trimmingCharacters(in: .whitespacesAndNewlines),
           !rawPrimary.isEmpty {
            appendIfNew(try parseRawEndpointSpec(rawPrimary))
        }

        if let endpointEntries = dto.endpoints {
            for entry in endpointEntries {
                switch entry {
                case .urlString(let str):
                    appendIfNew(try parseRawEndpointSpec(str))
                case .object(let obj):
                    appendIfNew(
                        try parseRawEndpointSpec(
                            obj.url,
                            kind: obj.kind,
                            fp: obj.fp ?? obj.cert_sha256 ?? obj.pinned_cert_sha256
                        )
                    )
                }
            }
        }

        if let altValues = dto.alt?.values {
            for alt in altValues {
                appendIfNew(try parseRawEndpointSpec(alt))
            }
        }
        if let altList = dto.alternate_urls {
            for alt in altList {
                appendIfNew(try parseRawEndpointSpec(alt))
            }
        }

        guard !specs.isEmpty else {
            throw PairingURIError.missingServerURL
        }

        let hasDirectLAN = specs.contains { spec in
            if let kind = spec.explicitKind {
                return kind == .directLAN
            }
            return ServerProfile.isDirectLANHost(spec.url.host ?? "")
        }

        var builtEndpoints: [ServerEndpoint] = []
        for spec in specs {
            let kind = spec.explicitKind ?? ServerEndpoint.inferKind(for: spec.url, hasDirectLANPeer: hasDirectLAN)
            let effectiveFP: String?
            if let explicitFP = spec.explicitFP {
                effectiveFP = (spec.url.scheme?.lowercased() == "https" && kind != .relay) ? explicitFP : nil
            } else {
                effectiveFP = Self.shouldBindTopLevelFingerprint(
                    url: spec.url,
                    kind: kind,
                    hasDirectLANInSet: hasDirectLAN,
                    totalEndpoints: specs.count
                ) ? normalizedTopLevelFP : nil
            }
            builtEndpoints.append(try ServerEndpoint(url: spec.url, kind: kind, pinnedCertSHA256: effectiveFP))
        }

        return try PairingURI(
            serverURL: builtEndpoints[0].url,
            code: rawCode,
            suggestedName: dto.name ?? dto.server_name,
            alternateURLs: Array(builtEndpoints.dropFirst().map(\.url)),
            pinnedCertSHA256: normalizedTopLevelFP,
            endpoints: builtEndpoints
        )
    }

    private struct RawEndpointSpec {
        let url: URL
        let explicitKind: EndpointKind?
        let explicitFP: String?
    }

    private static func parseRawEndpointSpec(
        _ rawURLString: String,
        kind: String? = nil,
        fp: String? = nil
    ) throws -> RawEndpointSpec? {
        let trimmedURL = rawURLString.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedURL.isEmpty else { return nil }
        guard let parsed = URL(string: trimmedURL) else {
            throw PairingURIError.invalidServerURL(.invalidURL(trimmedURL))
        }
        let normalized: URL
        do {
            normalized = try ServerProfile.validateAndNormalizeURL(parsed)
        } catch let error as ServerURLValidationError {
            throw PairingURIError.invalidServerURL(error)
        }
        let parsedKind = kind.flatMap {
            EndpointKind(rawValue: $0.trimmingCharacters(in: .whitespacesAndNewlines).lowercased())
        }
        var normalizedFP: String?
        if let fp = fp?.trimmingCharacters(in: .whitespacesAndNewlines), !fp.isEmpty {
            do {
                normalizedFP = try ServerEndpoint.normalizeCertSHA256(fp)
            } catch {
                throw PairingURIError.invalidFingerprint(fp)
            }
        }
        return RawEndpointSpec(url: normalized, explicitKind: parsedKind, explicitFP: normalizedFP)
    }

    private static func buildEndpoints(
        urls: [URL],
        topLevelFingerprint: String?
    ) throws -> [ServerEndpoint] {
        let hasDirectLAN = urls.contains { ServerProfile.isDirectLANHost($0.host ?? "") }
        return try urls.map { url in
            let kind = ServerEndpoint.inferKind(for: url, hasDirectLANPeer: hasDirectLAN)
            let boundFP = shouldBindTopLevelFingerprint(
                url: url,
                kind: kind,
                hasDirectLANInSet: hasDirectLAN,
                totalEndpoints: urls.count
            ) ? topLevelFingerprint : nil
            return try ServerEndpoint(url: url, kind: kind, pinnedCertSHA256: boundFP)
        }
    }

    /// Binds a top-level `fp=` SHA-256 fingerprint only to `https://` direct endpoints,
    /// never overriding standard CA verification on public Relay endpoints.
    private static func shouldBindTopLevelFingerprint(
        url: URL,
        kind: EndpointKind,
        hasDirectLANInSet: Bool,
        totalEndpoints: Int
    ) -> Bool {
        guard url.scheme?.lowercased() == "https" else {
            return false
        }
        switch kind {
        case .directLAN:
            return true
        case .relay:
            return false
        case .directPublic:
            if let host = url.host, ServerProfile.isIPAddressLiteral(host) {
                return true
            }
            return !hasDirectLANInSet && totalEndpoints == 1
        }
    }

    private static func isValidCode(_ code: String) -> Bool {
        guard code.count >= 4, code.count <= 128 else { return false }
        let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-_"))
        return code.unicodeScalars.allSatisfy { allowed.contains($0) }
    }
}
