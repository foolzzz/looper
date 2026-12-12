import Foundation

/// Errors thrown while parsing a `looper://pair?url=...&code=...` URI or pasted JSON pairing payload.
public enum PairingURIError: Error, LocalizedError, Sendable, Equatable {
    case invalidURI
    case unsupportedScheme(String?)
    case unsupportedAction(String?)
    case missingServerURL
    case missingCode
    case invalidCodeFormat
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
        case .invalidServerURL(let underlying):
            return underlying.localizedDescription
        }
    }
}

/// Parsed payload from a desktop pairing QR code, `looper://pair?...` deep link,
/// or pasted JSON object (`{"url": "...", "code": "...", "name": "..."}`).
public struct PairingURI: Identifiable, Sendable, Equatable {
    public var id: String { "\(serverURL.absoluteString)#\(code)" }

    public let serverURL: URL
    public let code: String
    public let suggestedName: String?

    public init(serverURL: URL, code: String, suggestedName: String? = nil) throws {
        let normalizedURL: URL
        do {
            normalizedURL = try ServerProfile.validateAndNormalizeURL(serverURL)
        } catch let error as ServerURLValidationError {
            throw PairingURIError.invalidServerURL(error)
        }
        let trimmedCode = code.trimmingCharacters(in: .whitespacesAndNewlines)
        guard Self.isValidCode(trimmedCode) else {
            throw PairingURIError.invalidCodeFormat
        }
        self.serverURL = normalizedURL
        self.code = trimmedCode
        let trimmedName = suggestedName?.trimmingCharacters(in: .whitespacesAndNewlines)
        self.suggestedName = (trimmedName?.isEmpty == false) ? trimmedName : nil
    }

    /// Parses a deep-link `URL` delivered by iOS `.onOpenURL`.
    public static func parse(url: URL) throws -> PairingURI {
        try parse(url.absoluteString)
    }

    /// Parses either:
    /// - a `looper://pair?url=<encoded>&code=<code>` URI, or
    /// - a pasted JSON object `{"url": "...", "code": "...", "name"?: "..."}`.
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

        let suggestedName = queryItems.first(where: { $0.name == "name" })?.value
        return try PairingURI(serverURL: parsedURL, code: rawCode, suggestedName: suggestedName)
    }

    private static func parseJSONPayload(_ rawJSON: String) throws -> PairingURI {
        struct JSONPairingDTO: Decodable {
            let url: String?
            let server_url: String?
            let code: String?
            let pairing_code: String?
            let name: String?
            let server_name: String?
        }

        guard let data = rawJSON.data(using: .utf8),
              let dto = try? JSONDecoder().decode(JSONPairingDTO.self, from: data) else {
            throw PairingURIError.invalidURI
        }

        let rawURL = (dto.url ?? dto.server_url)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        guard !rawURL.isEmpty else {
            throw PairingURIError.missingServerURL
        }

        let rawCode = (dto.code ?? dto.pairing_code)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        guard !rawCode.isEmpty else {
            throw PairingURIError.missingCode
        }

        guard let parsedURL = URL(string: rawURL) else {
            throw PairingURIError.invalidServerURL(.invalidURL(rawURL))
        }

        return try PairingURI(
            serverURL: parsedURL,
            code: rawCode,
            suggestedName: dto.name ?? dto.server_name
        )
    }

    private static func isValidCode(_ code: String) -> Bool {
        guard code.count >= 4, code.count <= 128 else { return false }
        let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-_"))
        return code.unicodeScalars.allSatisfy { allowed.contains($0) }
    }
}
