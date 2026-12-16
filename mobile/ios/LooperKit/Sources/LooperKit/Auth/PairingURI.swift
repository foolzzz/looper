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
        endpointKinds: [EndpointKind?] = [],
        endpoints explicitEndpoints: [ServerEndpoint]? = nil,
        allowLoopback: Bool = ServerProfile.defaultAllowLoopback
    ) throws {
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

        let normalizedPrimary: URL
        do {
            normalizedPrimary = try ServerProfile.validateAndNormalizeURL(
                serverURL,
                preferHTTPS: normalizedPin != nil,
                allowLoopback: allowLoopback
            )
        } catch let error as ServerURLValidationError {
            throw PairingURIError.invalidServerURL(error)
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
                        pinnedCertSHA256: ep.pinnedCertSHA256,
                        allowLoopback: allowLoopback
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
            var normalizedEntries: [(url: URL, explicitKind: EndpointKind?)] = [
                (url: normalizedPrimary, explicitKind: endpointKinds.first ?? nil)
            ]
            for (idx, alt) in alternateURLs.enumerated() {
                let kindIndex = idx + 1
                let explicitKind: EndpointKind? = kindIndex < endpointKinds.count ? endpointKinds[kindIndex] : nil
                let candidate: URL
                do {
                    candidate = try ServerProfile.validateAndNormalizeURL(
                        alt,
                        preferHTTPS: normalizedPin != nil && explicitKind != .relay,
                        allowLoopback: allowLoopback
                    )
                } catch let error as ServerURLValidationError {
                    throw PairingURIError.invalidServerURL(error)
                }
                if !normalizedEntries.contains(where: { $0.url == candidate }) {
                    normalizedEntries.append((url: candidate, explicitKind: explicitKind))
                }
            }
            builtEndpoints = try Self.buildEndpoints(
                entries: normalizedEntries,
                topLevelFingerprint: normalizedPin,
                allowLoopback: allowLoopback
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
    public static func parse(
        url: URL,
        allowLoopback: Bool = ServerProfile.defaultAllowLoopback
    ) throws -> PairingURI {
        try parse(url.absoluteString, allowLoopback: allowLoopback)
    }

    /// Parses either:
    /// - a `looper://pair?url=<encoded>&code=<code>[&name=<label>][&alt=<url>][&ek=<kinds>][&fp=<sha256>]` URI, or
    /// - a pasted JSON object with `url`, `code`, optional `name`, `alt`/`endpoints`, `ek`, and `fp`/`cert_sha256`.
    public static func parse(
        _ rawString: String,
        allowLoopback: Bool = ServerProfile.defaultAllowLoopback
    ) throws -> PairingURI {
        let trimmed = rawString.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            throw PairingURIError.invalidURI
        }

        if trimmed.hasPrefix("{") {
            return try parseJSONPayload(trimmed, allowLoopback: allowLoopback)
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

        let rawFP = queryItems.first(where: { $0.name == "fp" || $0.name == "cert_sha256" })?.value
        let hasFP = rawFP?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty == false

        let rawEK = queryItems.first(where: { $0.name == "ek" })?.value
        let parsedKinds = parseEndpointKindsList(rawEK)

        let parsedURL: URL
        do {
            parsedURL = try ServerProfile.validateAndNormalizeURL(
                rawURL,
                preferHTTPS: hasFP && (parsedKinds.first ?? nil) != .relay,
                allowLoopback: allowLoopback
            )
        } catch let error as ServerURLValidationError {
            throw PairingURIError.invalidServerURL(error)
        }

        var altURLs: [URL] = []
        var altIndex = 1
        for item in queryItems where item.name == "alt" {
            let trimmedAlt = item.value?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            guard !trimmedAlt.isEmpty else { continue }
            let altExplicitKind: EndpointKind? = altIndex < parsedKinds.count ? parsedKinds[altIndex] : nil
            let parsedAlt: URL
            do {
                parsedAlt = try ServerProfile.validateAndNormalizeURL(
                    trimmedAlt,
                    preferHTTPS: hasFP && altExplicitKind != .relay,
                    allowLoopback: allowLoopback
                )
            } catch let error as ServerURLValidationError {
                throw PairingURIError.invalidServerURL(error)
            }
            altURLs.append(parsedAlt)
            altIndex += 1
        }

        let suggestedName = queryItems.first(where: { $0.name == "name" })?.value

        return try PairingURI(
            serverURL: parsedURL,
            code: rawCode,
            suggestedName: suggestedName,
            alternateURLs: altURLs,
            pinnedCertSHA256: rawFP,
            endpointKinds: parsedKinds,
            allowLoopback: allowLoopback
        )
    }

    private static func parseJSONPayload(
        _ rawJSON: String,
        allowLoopback: Bool
    ) throws -> PairingURI {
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
            let ek: StringOrArray?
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

        let jsonExplicitKinds: [EndpointKind?] = {
            guard let ekValues = dto.ek?.values else { return [] }
            if ekValues.count == 1 {
                return parseEndpointKindsList(ekValues[0])
            }
            return ekValues.map { raw in
                let cleaned = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                return cleaned.isEmpty ? nil : EndpointKind(rawValue: cleaned)
            }
        }()

        var specs: [RawEndpointSpec] = []
        func appendIfNew(_ spec: RawEndpointSpec?) {
            guard let spec else { return }
            if !specs.contains(where: { $0.url == spec.url }) {
                specs.append(spec)
            }
        }

        if let rawPrimary = (dto.url ?? dto.server_url)?.trimmingCharacters(in: .whitespacesAndNewlines),
           !rawPrimary.isEmpty {
            appendIfNew(try parseRawEndpointSpec(
                rawPrimary,
                kind: (jsonExplicitKinds.first ?? nil)?.rawValue,
                preferHTTPS: normalizedTopLevelFP != nil,
                allowLoopback: allowLoopback
            ))
        }

        if let endpointEntries = dto.endpoints {
            for entry in endpointEntries {
                switch entry {
                case .urlString(let str):
                    appendIfNew(try parseRawEndpointSpec(str, preferHTTPS: normalizedTopLevelFP != nil, allowLoopback: allowLoopback))
                case .object(let obj):
                    let objFP = obj.fp ?? obj.cert_sha256 ?? obj.pinned_cert_sha256
                    appendIfNew(
                        try parseRawEndpointSpec(
                            obj.url,
                            kind: obj.kind,
                            fp: objFP,
                            preferHTTPS: (objFP?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty == false),
                            allowLoopback: allowLoopback
                        )
                    )
                }
            }
        }

        var altCursor = 1
        if let altValues = dto.alt?.values {
            for alt in altValues {
                let kindHint: EndpointKind? = altCursor < jsonExplicitKinds.count ? jsonExplicitKinds[altCursor] : nil
                appendIfNew(try parseRawEndpointSpec(
                    alt,
                    kind: kindHint?.rawValue,
                    preferHTTPS: normalizedTopLevelFP != nil && kindHint != .relay,
                    allowLoopback: allowLoopback
                ))
                altCursor += 1
            }
        }
        if let altList = dto.alternate_urls {
            for alt in altList {
                let kindHint: EndpointKind? = altCursor < jsonExplicitKinds.count ? jsonExplicitKinds[altCursor] : nil
                appendIfNew(try parseRawEndpointSpec(
                    alt,
                    kind: kindHint?.rawValue,
                    preferHTTPS: normalizedTopLevelFP != nil && kindHint != .relay,
                    allowLoopback: allowLoopback
                ))
                altCursor += 1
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
                    kind: kind
                ) ? normalizedTopLevelFP : nil
            }
            builtEndpoints.append(try ServerEndpoint(
                url: spec.url,
                kind: kind,
                pinnedCertSHA256: effectiveFP,
                allowLoopback: allowLoopback
            ))
        }

        return try PairingURI(
            serverURL: builtEndpoints[0].url,
            code: rawCode,
            suggestedName: dto.name ?? dto.server_name,
            alternateURLs: Array(builtEndpoints.dropFirst().map(\.url)),
            pinnedCertSHA256: normalizedTopLevelFP,
            endpoints: builtEndpoints,
            allowLoopback: allowLoopback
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
        fp: String? = nil,
        preferHTTPS: Bool = false,
        allowLoopback: Bool = ServerProfile.defaultAllowLoopback
    ) throws -> RawEndpointSpec? {
        let trimmedURL = rawURLString.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedURL.isEmpty else { return nil }
        let normalized: URL
        do {
            normalized = try ServerProfile.validateAndNormalizeURL(
                trimmedURL,
                preferHTTPS: preferHTTPS,
                allowLoopback: allowLoopback
            )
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

    private static func parseEndpointKindsList(_ rawEK: String?) -> [EndpointKind?] {
        guard let rawEK = rawEK?.trimmingCharacters(in: .whitespacesAndNewlines),
              !rawEK.isEmpty else {
            return []
        }
        return rawEK
            .split(separator: ",", omittingEmptySubsequences: false)
            .map { segment in
                let cleaned = segment.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                return cleaned.isEmpty ? nil : EndpointKind(rawValue: cleaned)
            }
    }

    private static func buildEndpoints(
        entries: [(url: URL, explicitKind: EndpointKind?)],
        topLevelFingerprint: String?,
        allowLoopback: Bool
    ) throws -> [ServerEndpoint] {
        let hasDirectLAN = entries.contains { entry in
            if let explicitKind = entry.explicitKind {
                return explicitKind == .directLAN
            }
            return ServerProfile.isDirectLANHost(entry.url.host ?? "")
        }
        return try entries.map { entry in
            let kind = entry.explicitKind ?? ServerEndpoint.inferKind(for: entry.url, hasDirectLANPeer: hasDirectLAN)
            let boundFP = shouldBindTopLevelFingerprint(
                url: entry.url,
                kind: kind
            ) ? topLevelFingerprint : nil
            return try ServerEndpoint(
                url: entry.url,
                kind: kind,
                pinnedCertSHA256: boundFP,
                allowLoopback: allowLoopback
            )
        }
    }

    /// Binds a top-level `fp=` SHA-256 fingerprint to any `https://` direct endpoint (`.directLAN` or
    /// `.directPublic`, including custom domains and MagicDNS hosts paired with self-signed TLS),
    /// while omitting the pin on explicit `.relay` endpoints so standard CA verification applies.
    private static func shouldBindTopLevelFingerprint(
        url: URL,
        kind: EndpointKind
    ) -> Bool {
        guard url.scheme?.lowercased() == "https" else {
            return false
        }
        switch kind {
        case .directLAN, .directPublic:
            return true
        case .relay:
            return false
        }
    }

    private static func isValidCode(_ code: String) -> Bool {
        guard code.count >= 4, code.count <= 128 else { return false }
        let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-_"))
        return code.unicodeScalars.allSatisfy { allowed.contains($0) }
    }
}
