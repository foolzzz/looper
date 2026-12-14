import Foundation
#if canImport(CryptoKit)
import CryptoKit
#endif
#if canImport(Security)
import Security
#endif

/// Pure, zero-dependency X.509 certificate SHA-256 fingerprint evaluator for self-signed LAN TLS pinning.
///
/// Fingerprint matching priority:
/// 1. **Leaf certificate DER SHA-256** (primary, matching `openssl x509 -fingerprint -sha256` and `looper serve --tls-self-signed`).
/// 2. **SubjectPublicKeyInfo (SPKI) DER SHA-256** (secondary compatibility fallback).
public enum CertificatePinEvaluator {
    /// Computes the 64-character lowercase hexadecimal SHA-256 digest of a leaf certificate's DER bytes.
    public static func leafCertificateSHA256(der: Data) -> String {
        #if canImport(CryptoKit)
        let digest = SHA256.hash(data: der)
        return digest.map { String(format: "%02x", $0) }.joined()
        #else
        return ""
        #endif
    }

    /// Extracts the raw ASN.1 DER `SubjectPublicKeyInfo` TLV from an X.509 certificate and returns
    /// its 64-character lowercase hexadecimal SHA-256 digest, or `nil` if the DER cannot be parsed.
    public static func spkiSHA256(certificateDER: Data) -> String? {
        guard let spkiDER = extractSPKIDER(from: certificateDER) else {
            return nil
        }
        #if canImport(CryptoKit)
        let digest = SHA256.hash(data: spkiDER)
        return digest.map { String(format: "%02x", $0) }.joined()
        #else
        return nil
        #endif
    }

    /// Constant-time comparison for equal-length hex digests to prevent timing side-channels.
    public static func constantTimeEquals(_ lhs: String, _ rhs: String) -> Bool {
        let lhsBytes = Array(lhs.utf8)
        let rhsBytes = Array(rhs.utf8)
        guard lhsBytes.count == rhsBytes.count, !lhsBytes.isEmpty else {
            return false
        }
        var diff: UInt8 = 0
        for index in 0 ..< lhsBytes.count {
            diff |= lhsBytes[index] ^ rhsBytes[index]
        }
        return diff == 0
    }

    /// Evaluates whether a server's leaf certificate DER matches the expected pinned SHA-256 digest.
    /// Primary check: leaf certificate DER SHA-256; fallback check: SPKI DER SHA-256.
    public static func matches(certificateDER: Data, pinnedSHA256: String) -> Bool {
        guard !certificateDER.isEmpty,
              let normalizedExpected = try? ServerEndpoint.normalizeCertSHA256(pinnedSHA256) else {
            return false
        }
        let leafDigest = leafCertificateSHA256(der: certificateDER)
        if constantTimeEquals(leafDigest, normalizedExpected) {
            return true
        }
        if let spkiDigest = spkiSHA256(certificateDER: certificateDER),
           constantTimeEquals(spkiDigest, normalizedExpected) {
            return true
        }
        return false
    }

    // MARK: - Minimal ASN.1 DER SPKI Extractor

    private struct DERElement {
        let tag: UInt8
        let fullRange: Range<Int>
        let contentRange: Range<Int>
    }

    /// Walks X.509 `Certificate ::= SEQUENCE { tbsCertificate, ... }` ->
    /// `TBSCertificate ::= SEQUENCE { [0] version OPTIONAL, serial, sig, issuer, validity, subject, spki, ... }`
    /// to return the exact raw DER bytes of `SubjectPublicKeyInfo`.
    static func extractSPKIDER(from certDER: Data) -> Data? {
        let bytes = Array(certDER)
        guard let outer = readDERElement(bytes, at: 0), outer.tag == 0x30 else {
            return nil
        }
        guard let tbs = readDERElement(bytes, at: outer.contentRange.lowerBound), tbs.tag == 0x30 else {
            return nil
        }

        var cursor = tbs.contentRange.lowerBound
        let tbsEnd = tbs.contentRange.upperBound

        // Optional [0] EXPLICIT version (tag 0xA0)
        if cursor < tbsEnd, let first = readDERElement(bytes, at: cursor), first.tag == 0xA0 {
            cursor = first.fullRange.upperBound
        }

        // Skip 5 mandatory fields before subjectPublicKeyInfo:
        // serialNumber, signature, issuer, validity, subject
        for _ in 0 ..< 5 {
            guard cursor < tbsEnd,
                  let element = readDERElement(bytes, at: cursor),
                  element.fullRange.upperBound <= tbsEnd else {
                return nil
            }
            cursor = element.fullRange.upperBound
        }

        // Next element is SubjectPublicKeyInfo (SEQUENCE, tag 0x30)
        guard cursor < tbsEnd,
              let spki = readDERElement(bytes, at: cursor),
              spki.tag == 0x30,
              spki.fullRange.upperBound <= tbsEnd else {
            return nil
        }

        return Data(bytes[spki.fullRange])
    }

    private static func readDERElement(_ bytes: [UInt8], at offset: Int) -> DERElement? {
        guard offset + 2 <= bytes.count else { return nil }
        let tag = bytes[offset]
        let lengthByte = bytes[offset + 1]

        let contentLength: Int
        let contentStart: Int

        if (lengthByte & 0x80) == 0 {
            contentLength = Int(lengthByte)
            contentStart = offset + 2
        } else {
            let numLengthBytes = Int(lengthByte & 0x7F)
            guard numLengthBytes >= 1, numLengthBytes <= 4, offset + 2 + numLengthBytes <= bytes.count else {
                return nil
            }
            var parsedLength = 0
            for i in 0 ..< numLengthBytes {
                parsedLength = (parsedLength << 8) | Int(bytes[offset + 2 + i])
            }
            contentLength = parsedLength
            contentStart = offset + 2 + numLengthBytes
        }

        let contentEnd = contentStart + contentLength
        guard contentEnd <= bytes.count else { return nil }

        return DERElement(
            tag: tag,
            fullRange: offset ..< contentEnd,
            contentRange: contentStart ..< contentEnd
        )
    }
}

/// `URLSessionDelegate` enforcing strict SHA-256 certificate pinning for self-signed direct HTTPS endpoints.
/// Any certificate whose leaf DER SHA-256 (or SPKI SHA-256) does not match `expectedSHA256` is immediately
/// rejected with `.cancelAuthenticationChallenge` to prevent MITM attacks.
public final class PinnedCertSessionDelegate: NSObject, URLSessionDelegate, @unchecked Sendable {
    public let expectedSHA256: String
    public let expectedHost: String?

    public init(expectedSHA256: String, expectedHost: String? = nil) throws {
        self.expectedSHA256 = try ServerEndpoint.normalizeCertSHA256(expectedSHA256)
        self.expectedHost = expectedHost?.lowercased()
        super.init()
    }

    public func urlSession(
        _ session: URLSession,
        didReceive challenge: URLAuthenticationChallenge,
        completionHandler: @escaping @Sendable (URLSession.AuthChallengeDisposition, URLCredential?) -> Void
    ) {
        guard challenge.protectionSpace.authenticationMethod == NSURLAuthenticationMethodServerTrust else {
            completionHandler(.performDefaultHandling, nil)
            return
        }

        #if canImport(Security)
        guard let serverTrust = challenge.protectionSpace.serverTrust else {
            completionHandler(.cancelAuthenticationChallenge, nil)
            return
        }

        if let expectedHost, challenge.protectionSpace.host.lowercased() != expectedHost {
            completionHandler(.cancelAuthenticationChallenge, nil)
            return
        }

        guard let chain = SecTrustCopyCertificateChain(serverTrust) as? [SecCertificate],
              let leafCert = chain.first else {
            completionHandler(.cancelAuthenticationChallenge, nil)
            return
        }

        let certDER = SecCertificateCopyData(leafCert) as Data
        if CertificatePinEvaluator.matches(certificateDER: certDER, pinnedSHA256: expectedSHA256) {
            completionHandler(.useCredential, URLCredential(trust: serverTrust))
        } else {
            completionHandler(.cancelAuthenticationChallenge, nil)
        }
        #else
        completionHandler(.cancelAuthenticationChallenge, nil)
        #endif
    }
}

/// Resolves the appropriate `URLSession` for a given endpoint URL and optional SHA-256 pin.
public protocol EndpointSessionProvider: Sendable {
    func urlSession(for url: URL, pinnedCertSHA256: String?) -> URLSession
    func dataSession(for url: URL, pinnedCertSHA256: String?) -> any URLSessionProtocol
}

/// Thread-safe pool caching pinned `URLSession` instances per `(host, port, pinnedCertSHA256)`
/// and delegating unpinned endpoints to standard OS CA verification (`URLSession.shared`).
public final class PinnedCertSessionPool: EndpointSessionProvider, @unchecked Sendable {
    public static let shared = PinnedCertSessionPool()

    private struct CacheKey: Hashable {
        let host: String
        let port: Int
        let sha256: String
    }

    private let lock = NSLock()
    private let defaultSession: URLSession
    private var pinnedSessions: [CacheKey: URLSession] = [:]

    public init(defaultSession: URLSession = .shared) {
        self.defaultSession = defaultSession
    }

    public func urlSession(for url: URL, pinnedCertSHA256: String?) -> URLSession {
        guard url.scheme?.lowercased() == "https",
              let rawPin = pinnedCertSHA256?.trimmingCharacters(in: .whitespacesAndNewlines),
              !rawPin.isEmpty,
              let normalizedPin = try? ServerEndpoint.normalizeCertSHA256(rawPin),
              let host = url.host?.lowercased(), !host.isEmpty else {
            return defaultSession
        }

        let key = CacheKey(host: host, port: url.port ?? 443, sha256: normalizedPin)
        return lock.withLock {
            if let existing = pinnedSessions[key] {
                return existing
            }
            guard let delegate = try? PinnedCertSessionDelegate(
                expectedSHA256: normalizedPin,
                expectedHost: host
            ) else {
                return defaultSession
            }
            let configuration = URLSessionConfiguration.default
            configuration.waitsForConnectivity = false
            let session = URLSession(configuration: configuration, delegate: delegate, delegateQueue: nil)
            pinnedSessions[key] = session
            return session
        }
    }

    public func dataSession(for url: URL, pinnedCertSHA256: String?) -> any URLSessionProtocol {
        urlSession(for: url, pinnedCertSHA256: pinnedCertSHA256)
    }

    /// Invalidates all cached pinned sessions (useful for cleanup in tests).
    public func invalidateAll() {
        let sessions = lock.withLock {
            let current = Array(pinnedSessions.values)
            pinnedSessions.removeAll()
            return current
        }
        for session in sessions {
            session.invalidateAndCancel()
        }
    }
}
