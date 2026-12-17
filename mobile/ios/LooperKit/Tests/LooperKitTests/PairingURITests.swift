import Foundation
import Testing
@testable import LooperKit

@Suite("PairingURI & ServerProfile Validation")
struct PairingURITests {
    @Test("Parses valid HTTPS pairing URI with optional name")
    func validHTTPSPairingURI() throws {
        let raw = "looper://pair?url=https%3A%2F%2Flooper.example.com%2F&code=PAIR-9876_AB&name=Home%20Mac"
        let parsed = try PairingURI.parse(raw)

        #expect(parsed.serverURL.absoluteString == "https://looper.example.com")
        #expect(parsed.code == "PAIR-9876_AB")
        #expect(parsed.suggestedName == "Home Mac")
    }

    @Test("Allows plain HTTP for localhost and 127.0.0.1 Simulator development")
    func allowsLocalhostSimulatorHTTP() throws {
        let loopback = try PairingURI.parse("looper://pair?url=http%3A%2F%2F127.0.0.1%3A8767&code=SIM-1234")
        #expect(loopback.serverURL.absoluteString == "http://127.0.0.1:8767")
        #expect(loopback.code == "SIM-1234")

        let localhost = try PairingURI.parse("looper://pair?url=http%3A%2F%2Flocalhost%3A8767%2F&code=SIM-5678")
        #expect(localhost.serverURL.absoluteString == "http://localhost:8767")
    }

    @Test("Rejects non-HTTPS remote URL")
    func rejectsInsecureRemoteURL() {
        let raw = "looper://pair?url=http%3A%2F%2Flooper.example.com%3A8767&code=ABCD1234"
        #expect(throws: PairingURIError.invalidServerURL(.insecureScheme("looper.example.com"))) {
            _ = try PairingURI.parse(raw)
        }
    }

    @Test("Rejects unsupported URI schemes and actions")
    func rejectsMalformedSchemeAndAction() {
        #expect(throws: PairingURIError.unsupportedScheme("https")) {
            _ = try PairingURI.parse("https://pair?url=https://looper.example.com&code=ABCD1234")
        }
        #expect(throws: PairingURIError.unsupportedAction("open")) {
            _ = try PairingURI.parse("looper://open?url=https://looper.example.com&code=ABCD1234")
        }
    }

    @Test("Rejects missing url, missing code, and malformed code")
    func rejectsMissingParameters() {
        #expect(throws: PairingURIError.missingServerURL) {
            _ = try PairingURI.parse("looper://pair?code=ABCD1234")
        }
        #expect(throws: PairingURIError.missingCode) {
            _ = try PairingURI.parse("looper://pair?url=https%3A%2F%2Flooper.example.com")
        }
        #expect(throws: PairingURIError.invalidCodeFormat) {
            _ = try PairingURI.parse("looper://pair?url=https%3A%2F%2Flooper.example.com&code=ab")
        }
        #expect(throws: PairingURIError.invalidCodeFormat) {
            _ = try PairingURI.parse("looper://pair?url=https%3A%2F%2Flooper.example.com&code=bad%20space")
        }
    }

    @Test("ServerProfile rejects embedded URL credentials and normalizes trailing slashes")
    func serverProfileNormalization() throws {
        let withCreds = URL(string: "https://user:pass@looper.example.com")!
        #expect(throws: ServerURLValidationError.credentialsNotAllowed) {
            _ = try ServerProfile(name: "Bad", baseURL: withCreds, deviceId: "dev-1")
        }

        let valid = try ServerProfile(
            name: "  Workstation  ",
            baseURL: URL(string: "https://LOOPER.Example.com:8443/sub///")!,
            deviceId: "dev-abc123"
        )
        #expect(valid.name == "Workstation")
        #expect(valid.baseURL.absoluteString == "https://looper.example.com:8443/sub")
        #expect(valid.endpointURL(path: "/api/mobile/bootstrap").absoluteString == "https://looper.example.com:8443/sub/api/mobile/bootstrap")
    }

    @Test("Parses deep-link URL and pasted JSON pairing payloads")
    func deepLinkAndJSONPasteParsing() throws {
        let deepLink = URL(string: "looper://pair?url=https%3A%2F%2Fdevbox.example.com&code=DEEP-4242&name=Devbox")!
        let fromURL = try PairingURI.parse(url: deepLink)
        #expect(fromURL.serverURL.absoluteString == "https://devbox.example.com")
        #expect(fromURL.code == "DEEP-4242")
        #expect(fromURL.suggestedName == "Devbox")

        let jsonPayload = """
        {"url": "https://home.example.com/", "code": "JSON-9999", "name": "Home Mac"}
        """
        let fromJSON = try PairingURI.parse(jsonPayload)
        #expect(fromJSON.serverURL.absoluteString == "https://home.example.com")
        #expect(fromJSON.code == "JSON-9999")
        #expect(fromJSON.suggestedName == "Home Mac")

        #expect(throws: PairingURIError.missingCode) {
            _ = try PairingURI.parse(#"{"url": "https://home.example.com"}"#)
        }
        #expect(throws: PairingURIError.invalidServerURL(.insecureScheme("home.example.com"))) {
            _ = try PairingURI.parse(#"{"url": "http://home.example.com", "code": "JSON-1234"}"#)
        }
    }

    @Test("ServerProfile decodes legacy JSON without alternateURLs and deduplicates candidateURLs")
    func serverProfileBackwardCompatibleDecodingAndAlternates() throws {
        let legacyJSON = """
        {
          "id": "11111111-2222-3333-4444-555555555555",
          "name": "Legacy Mac",
          "baseURL": "https://looper.example.com",
          "deviceId": "dev-legacy01",
          "scope": "full",
          "createdAt": 0
        }
        """
        var decoded = try JSONDecoder().decode(ServerProfile.self, from: Data(legacyJSON.utf8))
        #expect(decoded.alternateURLs.isEmpty)
        #expect(decoded.candidateURLs == [URL(string: "https://looper.example.com")!])

        try decoded.addAlternateURL(URL(string: "https://mac.tailnet.ts.net/")!)
        try decoded.addAlternateURL(URL(string: "https://looper.example.com")!) // duplicate of primary ignored
        #expect(decoded.alternateURLs == [URL(string: "https://mac.tailnet.ts.net")!])
        #expect(decoded.candidateURLs == [
            URL(string: "https://looper.example.com")!,
            URL(string: "https://mac.tailnet.ts.net")!,
        ])

        // Private LAN HTTP (RFC1918) is permitted for direct LAN access and classified as .directLAN.
        try decoded.addAlternateURL(URL(string: "http://192.168.1.50:8767")!)
        let lanEndpoint = try #require(decoded.endpoint(for: URL(string: "http://192.168.1.50:8767")!))
        #expect(lanEndpoint.kind == .directLAN)
        #expect(lanEndpoint.isPlaintextLAN == true)
        #expect(lanEndpoint.transportLabel == "LAN HTTP")

        // Public plaintext HTTP remains strictly rejected.
        #expect(throws: ServerURLValidationError.insecureScheme("203.0.113.10")) {
            try decoded.addAlternateURL(URL(string: "http://203.0.113.10:8767")!)
        }
    }

    @Test("Allows plaintext HTTP for loopback, RFC1918, CGNAT, IPv6 ULA/link-local, and .local while rejecting public HTTP")
    func privateLANHTTPPolicyAndPublicRejection() throws {
        let allowedPlaintext = [
            "http://127.0.0.1:8767",
            "http://localhost:8767",
            "http://[::1]:8767",
            "http://10.0.0.12:8767",
            "http://172.16.0.1:8767",
            "http://172.31.255.254:8767",
            "http://192.168.1.50:8767",
            "http://100.64.0.1:8767",
            "http://100.100.42.9:8767",
            "http://100.127.255.254:8767",
            "http://[fc00::1]:8767",
            "http://[fd12:3456:789a::1]:8767",
            "http://[fe80::1]:8767",
            "http://my-mac.local:8767",
        ]
        for raw in allowedPlaintext {
            let url = try #require(URL(string: raw))
            let normalized = try ServerProfile.validateAndNormalizeURL(url)
            let endpoint = try ServerEndpoint(url: normalized)
            #expect(endpoint.kind == .directLAN)
        }

        let rejectedPublicPlaintext: [(String, String)] = [
            ("http://looper.example.com:8767", "looper.example.com"),
            ("http://8.8.8.8:8767", "8.8.8.8"),
            ("http://203.0.113.10:8767", "203.0.113.10"),
            ("http://172.15.255.255:8767", "172.15.255.255"),
            ("http://172.32.0.1:8767", "172.32.0.1"),
            ("http://100.63.255.255:8767", "100.63.255.255"),
            ("http://100.128.0.1:8767", "100.128.0.1"),
            ("http://192.169.0.1:8767", "192.169.0.1"),
            ("http://[2001:db8::1]:8767", "[2001:db8::1]"),
            ("http://.local:8767", ".local"),
        ]
        for (raw, expectedHost) in rejectedPublicPlaintext {
            let url = try #require(URL(string: raw))
            #expect(throws: ServerURLValidationError.insecureScheme(expectedHost)) {
                _ = try ServerProfile.validateAndNormalizeURL(url)
            }
        }
    }

    @Test("Parses looper://pair v1.1 repeatable alt= and fp= binding pin only to direct HTTPS endpoints")
    func parsesV11MultiEndpointAndFingerprintPinning() throws {
        let rawFP = "SHA256:AA:BB:CC:DD:00:11:22:33:44:55:66:77:88:99:aa:bb:cc:dd:ee:ff:01:23:45:67:89:ab:cd:ef:fe:dc:ba:98"
        let expectedFP = "aabbccdd00112233445566778899aabbccddeeff0123456789abcdeffedcba98"

        let uriString =
            "looper://pair?url=https%3A%2F%2F192.168.1.50%3A8767"
            + "&code=PAIR-V11"
            + "&name=Studio%20Mac"
            + "&alt=https%3A%2F%2Fstudio-mac.looper.example.com"
            + "&alt=http%3A%2F%2Fstudio-mac.local%3A8767"
            + "&fp=\(rawFP.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed)!)"

        let parsed = try PairingURI.parse(uriString)
        #expect(parsed.serverURL.absoluteString == "https://192.168.1.50:8767")
        #expect(parsed.alternateURLs.map(\.absoluteString) == [
            "https://studio-mac.looper.example.com",
            "http://studio-mac.local:8767",
        ])
        #expect(parsed.pinnedCertSHA256 == expectedFP)
        #expect(parsed.endpoints.count == 3)

        // Direct LAN HTTPS receives the self-signed pin.
        #expect(parsed.endpoints[0].kind == .directLAN)
        #expect(parsed.endpoints[0].pinnedCertSHA256 == expectedFP)
        #expect(parsed.endpoints[0].fingerprintPrefix == "aabbccdd0011")

        // Public Relay keeps standard CA verification (pin MUST NOT override Relay CA).
        #expect(parsed.endpoints[1].kind == .relay)
        #expect(parsed.endpoints[1].pinnedCertSHA256 == nil)

        // Plaintext LAN HTTP cannot carry a TLS pin.
        #expect(parsed.endpoints[2].kind == .directLAN)
        #expect(parsed.endpoints[2].isPlaintextLAN == true)
        #expect(parsed.endpoints[2].pinnedCertSHA256 == nil)

        // Invalid fingerprint fails fast.
        #expect(throws: PairingURIError.invalidFingerprint("not-hex-64")) {
            _ = try PairingURI.parse("looper://pair?url=https%3A%2F%2F192.168.1.50%3A8767&code=PAIR-BADFP&fp=not-hex-64")
        }
    }

    @Test("Parses JSON pairing payloads with endpoints, alt, and cert_sha256 / fp")
    func parsesJSONPayloadWithEndpointsAndFingerprint() throws {
        let validFP = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        let json = """
        {
          "url": "https://192.168.1.50:8767",
          "code": "JSON-V11",
          "name": "Office Mac",
          "alt": ["https://office.relay.example.com"],
          "cert_sha256": "sha256:\(validFP)"
        }
        """
        let parsed = try PairingURI.parse(json)
        #expect(parsed.endpoints.count == 2)
        #expect(parsed.endpoints[0].kind == .directLAN)
        #expect(parsed.endpoints[0].pinnedCertSHA256 == validFP)
        #expect(parsed.endpoints[1].kind == .relay)
        #expect(parsed.endpoints[1].pinnedCertSHA256 == nil)

        let richJSON = """
        {
          "code": "JSON-RICH",
          "endpoints": [
            {"url": "https://10.0.0.5:8767", "kind": "direct_lan", "fp": "\(validFP)"},
            {"url": "https://direct.example.com", "kind": "direct_public"},
            {"url": "https://host.relay.example.com", "kind": "relay"}
          ]
        }
        """
        let rich = try PairingURI.parse(richJSON)
        #expect(rich.endpoints.count == 3)
        #expect(rich.endpoints[0].kind == .directLAN)
        #expect(rich.endpoints[0].pinnedCertSHA256 == validFP)
        #expect(rich.endpoints[1].kind == .directPublic)
        #expect(rich.endpoints[1].pinnedCertSHA256 == nil)
        #expect(rich.endpoints[2].kind == .relay)
        #expect(rich.endpoints[2].pinnedCertSHA256 == nil)
    }

    @Test("ServerProfile round-trips rich endpoints with kind and pinnedCertSHA256")
    func serverProfileCodableRoundTripWithPins() throws {
        let pin = "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
        let lan = try ServerEndpoint(url: URL(string: "https://192.168.1.20:8767")!, kind: .directLAN, pinnedCertSHA256: pin)
        let relay = try ServerEndpoint(url: URL(string: "https://alice.relay.example.com")!, kind: .relay)
        let profile = try ServerProfile(name: "Alice Mac", endpoints: [lan, relay], deviceId: "dev-alice")

        let data = try JSONEncoder().encode(profile)
        let decoded = try JSONDecoder().decode(ServerProfile.self, from: data)
        #expect(decoded == profile)
        #expect(decoded.endpoints[0].pinnedCertSHA256 == pin)
        #expect(decoded.endpoints[1].kind == .relay)
        #expect(decoded.endpoints[1].pinnedCertSHA256 == nil)

        // usingEndpoint preserves pin & kind metadata.
        let switched = try decoded.usingEndpoint(relay.url)
        #expect(switched.baseURL == relay.url)
        #expect(switched.endpoint(for: lan.url)?.pinnedCertSHA256 == pin)
        #expect(switched.endpoint(for: relay.url)?.kind == .relay)
    }

    @Test("Bonjour discovery builds suggested URLs from TXT records and streams results")
    func bonjourDiscoveryStream() async {
        let service = DiscoveredLooperService(
            name: "Studio Mac",
            domain: "local.",
            txtRecord: ["url": "https://studio-mac.tailnet.ts.net/"]
        )
        #expect(service.suggestedURL?.absoluteString == "https://studio-mac.tailnet.ts.net")

        let browser = StubBonjourBrowser(snapshots: [[service]])
        var received: [[DiscoveredLooperService]] = []
        for await batch in browser.discover() {
            received.append(batch)
        }
        #expect(received.count == 1)
        #expect(received[0].first?.name == "Studio Mac")
    }

    @Test("Smart URL normalization supports scheme-less LAN, .local, CGNAT, and public hosts and blocks loopback on physical devices")
    func smartURLNormalizationAndPhysicalDeviceLoopbackGuard() throws {
        // Scheme-less private LAN, .local, CGNAT, and public domains.
        #expect(try ServerProfile.validateAndNormalizeURL("192.168.1.238:8767").absoluteString == "http://192.168.1.238:8767")
        #expect(try ServerProfile.validateAndNormalizeURL("192.168.1.238:8767", preferHTTPS: true).absoluteString == "https://192.168.1.238:8767")
        #expect(try ServerProfile.validateAndNormalizeURL("my-mac.local:8767").absoluteString == "http://my-mac.local:8767")
        #expect(try ServerProfile.validateAndNormalizeURL("my-mac.local:8767", preferHTTPS: true).absoluteString == "https://my-mac.local:8767")
        #expect(try ServerProfile.validateAndNormalizeURL("100.64.1.2:8767").absoluteString == "http://100.64.1.2:8767")
        #expect(try ServerProfile.validateAndNormalizeURL("looper.example.com").absoluteString == "https://looper.example.com")
        #expect(try ServerProfile.validateAndNormalizeURL("looper.example.com:8443/sub///").absoluteString == "https://looper.example.com:8443/sub")

        // RFC 3986 URL(string: "my-mac.local:8767") parses scheme="my-mac.local", host=nil; URL overload must still normalize cleanly.
        let rfcParsed = try #require(URL(string: "my-mac.local:8767"))
        #expect(rfcParsed.host == nil)
        #expect(try ServerProfile.validateAndNormalizeURL(rfcParsed).absoluteString == "http://my-mac.local:8767")

        // Invalid bare strings are still rejected.
        #expect(throws: ServerURLValidationError.invalidURL("")) {
            _ = try ServerProfile.validateAndNormalizeURL("")
        }
        #expect(throws: ServerURLValidationError.invalidURL("http:")) {
            _ = try ServerProfile.validateAndNormalizeURL("http:")
        }

        // Physical iOS device policy (allowLoopback: false) rejects 127.0.0.1, localhost, and ::1 with actionable error.
        for loopbackInput in [
            "http://127.0.0.1:8767",
            "https://127.0.0.1:8767",
            "127.0.0.1:8767",
            "http://localhost:8767",
            "localhost:8767",
            "http://[::1]:8767",
            "[::1]:8767",
        ] {
            do {
                _ = try ServerProfile.validateAndNormalizeURL(loopbackInput, allowLoopback: false)
                Issue.record("Expected loopbackNotAllowedOnDevice for \(loopbackInput)")
            } catch let error as ServerURLValidationError {
                if case .loopbackNotAllowedOnDevice = error {
                    #expect(error.localizedDescription.contains("127.0.0.1"))
                    #expect(error.localizedDescription.contains("LAN IP"))
                } else {
                    Issue.record("Expected loopbackNotAllowedOnDevice, got \(error)")
                }
            }
        }

        // Non-loopback LAN and public HTTPS remain allowed when allowLoopback == false.
        #expect(try ServerProfile.validateAndNormalizeURL("192.168.1.238:8767", allowLoopback: false).absoluteString == "http://192.168.1.238:8767")
        #expect(try ServerProfile.validateAndNormalizeURL("100.64.1.2:8767", allowLoopback: false).absoluteString == "http://100.64.1.2:8767")
        #expect(try ServerProfile.validateAndNormalizeURL("looper.example.com", allowLoopback: false).absoluteString == "https://looper.example.com")
    }

    @Test("Parses explicit ek= endpoint kinds and preserves self-signed TLS cert pins on direct_public domains")
    func parsesExplicitEndpointKindsAndPreservesDirectPublicPin() throws {
        let fp = "11223344556677889900aabbccddeeff11223344556677889900aabbccddeeff"
        let uriString =
            "looper://pair?url=https%3A%2F%2Fmy-mac.tailnet.ts.net%3A8767"
            + "&alt=https%3A%2F%2F192.168.1.50%3A8767"
            + "&alt=https%3A%2F%2Fmy-mac.relay.example.com"
            + "&ek=direct_public,direct_lan,relay"
            + "&fp=\(fp)"
            + "&code=PAIR-EK01"

        let parsed = try PairingURI.parse(uriString)
        #expect(parsed.endpoints.count == 3)

        // Direct public domain / MagicDNS host keeps self-signed TLS cert pin.
        #expect(parsed.endpoints[0].url.absoluteString == "https://my-mac.tailnet.ts.net:8767")
        #expect(parsed.endpoints[0].kind == .directPublic)
        #expect(parsed.endpoints[0].pinnedCertSHA256 == fp)

        // Direct LAN IP keeps self-signed TLS cert pin.
        #expect(parsed.endpoints[1].url.absoluteString == "https://192.168.1.50:8767")
        #expect(parsed.endpoints[1].kind == .directLAN)
        #expect(parsed.endpoints[1].pinnedCertSHA256 == fp)

        // Explicit relay endpoint omits self-signed cert pin (uses OS CA).
        #expect(parsed.endpoints[2].url.absoluteString == "https://my-mac.relay.example.com")
        #expect(parsed.endpoints[2].kind == .relay)
        #expect(parsed.endpoints[2].pinnedCertSHA256 == nil)
    }

    @Test("Bonjour DiscoveredLooperService avoids .local.local, uses SRV/TXT host & port, and preserves 64-hex fp")
    func bonjourSuggestedURLAndFullCertPin() {
        let fullFP = "AA:BB:CC:DD:EE:FF:00:11:22:33:44:55:66:77:88:99:aa:bb:cc:dd:ee:ff:00:11:22:33:44:55:66:77:88:99"
        let expectedFP = "aabbccddeeff00112233445566778899aabbccddeeff00112233445566778899"

        // Name ending with .local must never produce .local.local.
        let dotLocalNamed = DiscoveredLooperService(
            name: "my-mac.local.",
            domain: "local.",
            txtRecord: ["port": "8767", "scheme": "http"]
        )
        #expect(dotLocalNamed.suggestedURL?.absoluteString == "http://my-mac.local:8767")

        // SRV-resolved host and port take precedence over name fallback and preserve full 64-hex fp.
        let srvResolved = DiscoveredLooperService(
            name: "Studio Looper",
            domain: "local.",
            host: "studio-mac.local.",
            port: 8767,
            txtRecord: ["fp": "sha256:\(fullFP)"]
        )
        #expect(srvResolved.suggestedURL?.absoluteString == "https://studio-mac.local:8767")
        #expect(srvResolved.certFingerprintHint == expectedFP)
        #expect(srvResolved.certFingerprintHint?.count == 64)

        // TXT host & port fallback when SRV host/port are nil.
        let txtOnly = DiscoveredLooperService(
            name: "Office",
            domain: "local.",
            txtRecord: ["host": "192.168.1.88", "port": "8767", "scheme": "http"]
        )
        #expect(txtOnly.suggestedURL?.absoluteString == "http://192.168.1.88:8767")
    }

    @Test("ServerProfile.endpointURL preserves custom base path prefixes and splits query parameters")
    func endpointURLPreservesCustomPathAndQuery() {
        let baseNoSlash = URL(string: "https://gateway.example.com/_apps/looper-relay/s/studio-mac")!
        let pingURL = ServerProfile.endpointURL(baseURL: baseNoSlash, path: "/api/mobile/ping")
        #expect(pingURL.absoluteString == "https://gateway.example.com/_apps/looper-relay/s/studio-mac/api/mobile/ping")

        let baseWithSlash = URL(string: "https://gateway.example.com/_apps/looper-relay/s/studio-mac/")!
        let sseURL = ServerProfile.endpointURL(baseURL: baseWithSlash, path: "/api/mobile/events?cursor=42&limit=10")
        #expect(sseURL.absoluteString == "https://gateway.example.com/_apps/looper-relay/s/studio-mac/api/mobile/events?cursor=42&limit=10")
    }
}
