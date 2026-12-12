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

        #expect(throws: ServerURLValidationError.insecureScheme("192.168.1.50")) {
            try decoded.addAlternateURL(URL(string: "http://192.168.1.50:8767")!)
        }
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
}
