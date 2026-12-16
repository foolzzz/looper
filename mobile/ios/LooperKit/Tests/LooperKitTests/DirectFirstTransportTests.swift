import Foundation
import Testing
@testable import LooperKit

@Suite("Direct-First Transport, Cert Pinning & Tunnel Offline")
struct DirectFirstTransportTests {

    // MARK: - Minimal ASN.1 DER X.509 Certificate Builder for Pinning Tests

    private static func derTLV(tag: UInt8, content: [UInt8]) -> [UInt8] {
        var bytes: [UInt8] = [tag]
        let length = content.count
        if length < 0x80 {
            bytes.append(UInt8(length))
        } else if length <= 0xFF {
            bytes.append(0x81)
            bytes.append(UInt8(length))
        } else {
            bytes.append(0x82)
            bytes.append(UInt8((length >> 8) & 0xFF))
            bytes.append(UInt8(length & 0xFF))
        }
        bytes.append(contentsOf: content)
        return bytes
    }

    /// Constructs a syntactically valid X.509 DER structure with an explicit `SubjectPublicKeyInfo`
    /// so tests can verify both leaf DER SHA-256 and SPKI DER SHA-256 pinning offline.
    private static func makeSyntheticX509CertDER(spkiBody: [UInt8] = Array("synthetic-ec-p256-pubkey-material".utf8)) -> (certDER: Data, spkiDER: Data) {
        let version = derTLV(tag: 0xA0, content: derTLV(tag: 0x02, content: [0x02])) // v3
        let serial = derTLV(tag: 0x02, content: [0x01, 0x23, 0x45])
        let sigAlg = derTLV(tag: 0x30, content: derTLV(tag: 0x06, content: [0x2A, 0x86, 0x48, 0xCE, 0x3D, 0x04, 0x03, 0x02]))
        let issuer = derTLV(tag: 0x30, content: derTLV(tag: 0x31, content: [0x30, 0x00]))
        let validity = derTLV(tag: 0x30, content: [0x17, 0x00, 0x17, 0x00])
        let subject = derTLV(tag: 0x30, content: derTLV(tag: 0x31, content: [0x30, 0x00]))
        let spki = derTLV(tag: 0x30, content: spkiBody)

        let tbsContent = version + serial + sigAlg + issuer + validity + subject + spki
        let tbs = derTLV(tag: 0x30, content: tbsContent)
        let sigValue = derTLV(tag: 0x03, content: [0x00, 0xDE, 0xAD, 0xBE, 0xEF])
        let cert = derTLV(tag: 0x30, content: tbs + sigAlg + sigValue)
        return (Data(cert), Data(spki))
    }

    // MARK: - Certificate Pinning Tests

    @Test("CertificatePinEvaluator matches leaf DER SHA-256 and SPKI SHA-256, and rejects mismatches")
    func certificatePinEvaluation() {
        let (certDER, spkiDER) = Self.makeSyntheticX509CertDER()
        let leafHash = CertificatePinEvaluator.leafCertificateSHA256(der: certDER)
        let spkiHash = CertificatePinEvaluator.spkiSHA256(certificateDER: certDER)

        #expect(leafHash.count == 64)
        #expect(spkiHash == CertificatePinEvaluator.leafCertificateSHA256(der: spkiDER))
        #expect(leafHash != spkiHash)

        // Exact leaf DER match (including uppercase / sha256: prefix / colons).
        #expect(CertificatePinEvaluator.matches(certificateDER: certDER, pinnedSHA256: leafHash) == true)
        #expect(CertificatePinEvaluator.matches(certificateDER: certDER, pinnedSHA256: "SHA256:\(leafHash.uppercased())") == true)

        // SPKI SHA-256 compatibility match.
        #expect(CertificatePinEvaluator.matches(certificateDER: certDER, pinnedSHA256: spkiHash!) == true)

        // Single-character tampered fingerprint MUST be rejected.
        let tamperedChar = leafHash.hasPrefix("a") ? "b" : "a"
        let wrongHash = tamperedChar + String(leafHash.dropFirst())
        #expect(CertificatePinEvaluator.matches(certificateDER: certDER, pinnedSHA256: wrongHash) == false)

        // Empty or malformed inputs MUST be rejected.
        #expect(CertificatePinEvaluator.matches(certificateDER: Data(), pinnedSHA256: leafHash) == false)
        #expect(CertificatePinEvaluator.matches(certificateDER: certDER, pinnedSHA256: "short") == false)
        #expect(CertificatePinEvaluator.constantTimeEquals("abcd", "abcd") == true)
        #expect(CertificatePinEvaluator.constantTimeEquals("abcd", "abce") == false)
        #expect(CertificatePinEvaluator.constantTimeEquals("abcd", "abc") == false)
    }

    @Test("PinnedCertSessionPool returns dedicated pinned URLSession for pinned HTTPS and default for unpinned/HTTP")
    func pinnedSessionPoolIsolation() {
        let pool = PinnedCertSessionPool(defaultSession: .shared)
        defer { pool.invalidateAll() }

        let pin = String(repeating: "a", count: 64)
        let lanHTTPS = URL(string: "https://192.168.1.50:8767")!
        let relayHTTPS = URL(string: "https://alice.relay.example.com")!
        let lanHTTP = URL(string: "http://192.168.1.50:8767")!

        let pinnedSession = pool.urlSession(for: lanHTTPS, pinnedCertSHA256: pin)
        #expect(pinnedSession !== URLSession.shared)
        #expect(pinnedSession.delegate is PinnedCertSessionDelegate)

        // Same endpoint + pin reuses cached URLSession (no leak).
        let cachedAgain = pool.urlSession(for: lanHTTPS, pinnedCertSHA256: pin)
        #expect(pinnedSession === cachedAgain)

        // Unpinned Relay and plaintext HTTP use default URLSession (standard OS CA / plain).
        #expect(pool.urlSession(for: relayHTTPS, pinnedCertSHA256: nil) === URLSession.shared)
        #expect(pool.urlSession(for: lanHTTP, pinnedCertSHA256: pin) === URLSession.shared)
    }

    // MARK: - 503 tunnel_offline Handling & Failover

    @Test("503 tunnel_offline throws .tunnelOffline without calling onUnauthorized and fails over to reachable alternate")
    func tunnelOfflinePreservesAuthAndFailsOver() async throws {
        let relayURL = URL(string: "https://alice-mac.relay.example.com")!
        let directPublicURL = URL(string: "https://direct.example.com")!
        let profile = try ServerProfile(
            name: "Alice Mac",
            endpoints: [
                try ServerEndpoint(url: relayURL, kind: .relay),
                try ServerEndpoint(url: directPublicURL, kind: .directPublic),
            ],
            deviceId: "dev-alice"
        )
        let tokenStore = InMemoryTokenStore(initial: [profile.tokenKey: "looper_dev_keepme"])
        let unauthorizedRecorder = FlagRecorder()

        // 1) Direct call returning 503 tunnel_offline must NOT trigger onUnauthorized.
        let singleMock = MockURLSession(handlers: [
            { request in
                MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 503,
                    json: #"{"error":"tunnel_offline","slug":"alice-mac"}"#
                )
            },
        ])
        let singleClient = LooperAPIClient(
            profile: profile,
            tokenStore: tokenStore,
            session: singleMock,
            onUnauthorized: { await unauthorizedRecorder.record() }
        )

        await #expect(throws: LooperAPIError.tunnelOffline(slug: "alice-mac")) {
            _ = try await singleClient.fetchBootstrap()
        }
        #expect(await unauthorizedRecorder.triggeredCount == 0)
        #expect(try tokenStore.load(forKey: profile.tokenKey) == "looper_dev_keepme")

        // 2) Failover across endpoints: first endpoint returns 503 tunnel_offline, alternate succeeds.
        let failoverProfile = try ServerProfile(
            name: "Alice Mac",
            endpoints: [
                try ServerEndpoint(url: URL(string: "https://relay-a.example.com")!, kind: .relay),
                try ServerEndpoint(url: URL(string: "https://relay-b.example.com")!, kind: .relay),
            ],
            deviceId: "dev-alice"
        )
        try tokenStore.save(token: "looper_dev_keepme", forKey: failoverProfile.tokenKey)

        let failoverMock = MockURLSession(handlers: [
            { request in
                #expect(request.url?.host == "relay-a.example.com")
                #expect(request.url?.path == "/api/mobile/ping")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 503,
                    json: #"{"error":"tunnel_offline","slug":"alice-mac"}"#
                )
            },
            { request in
                #expect(request.url?.host == "relay-b.example.com")
                #expect(request.url?.path == "/api/mobile/ping")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"ok":true}"#
                )
            },
            { request in
                #expect(request.url?.host == "relay-b.example.com")
                #expect(request.url?.path == "/api/mobile/bootstrap")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"server_version":"2.16.0","event_seq":"e1:5"}}"#
                )
            },
        ])

        let failoverClient = LooperAPIClient(
            profile: failoverProfile,
            tokenStore: tokenStore,
            session: failoverMock,
            onUnauthorized: { await unauthorizedRecorder.record() }
        )
        let resolved = try await failoverClient.resolveReachableEndpoint(
            for: failoverProfile,
            networkInterface: .cellular
        )
        #expect(resolved.endpoint.url.host == "relay-b.example.com")
        #expect(resolved.snapshot.eventSeq == "e1:5")
        #expect(await unauthorizedRecorder.triggeredCount == 0)
    }

    @Test("SSEStreamClient surfaces 503 tunnel_offline immediately instead of looping")
    func sseSurfacesTunnelOfflineImmediately() async {
        final class TunnelOfflineSSETransport: SSETransport, @unchecked Sendable {
            private let lock = NSLock()
            private var attempts = 0
            var openCount: Int { lock.withLock { attempts } }

            func openStream(for request: URLRequest) async throws -> AsyncThrowingStream<Data, any Error> {
                lock.withLock { attempts += 1 }
                throw LooperAPIError.tunnelOffline(slug: "studio-mac")
            }
        }

        let transport = TunnelOfflineSSETransport()
        let client = SSEStreamClient(
            transport: transport,
            reconnectPolicy: SSEReconnectPolicy(initialDelaySeconds: 0.01, maxDelaySeconds: 0.1, maxAttempts: 5),
            sleep: { _ in }
        )
        let stream = client.stream(initialLastEventId: "e1:42", reconnectOnEOF: true) { _ in
            URLRequest(url: URL(string: "https://studio-mac.relay.example.com/api/mobile/events")!)
        }

        await #expect(throws: LooperAPIError.tunnelOffline(slug: "studio-mac")) {
            for try await _ in stream {}
        }
        #expect(transport.openCount == 1)
    }

    // MARK: - ConnectionManager Direct-First & Cellular Skip Policies

    @Test("Wi-Fi prioritizes Direct LAN first even when Relay is listed first, and fails over quickly on LAN timeout")
    func wifiDirectFirstAndTimeoutFailover() async throws {
        let relayEP = try ServerEndpoint(url: URL(string: "https://mac.relay.example.com")!, kind: .relay)
        let lanEP = try ServerEndpoint(url: URL(string: "https://192.168.1.50:8767")!, kind: .directLAN)
        let profile = try ServerProfile(name: "Home Mac", endpoints: [relayEP, lanEP], deviceId: "dev-cm-1")

        // Ordering check: Wi-Fi puts .directLAN first; Cellular skips .directLAN completely.
        #expect(ConnectionManager.orderedEndpoints(for: profile, network: .wifi).map(\.url) == [lanEP.url, relayEP.url])
        #expect(ConnectionManager.orderedEndpoints(for: profile, network: .wiredEthernet).map(\.url) == [lanEP.url, relayEP.url])
        #expect(ConnectionManager.orderedEndpoints(for: profile, network: .cellular).map(\.url) == [relayEP.url])

        // 1) Wi-Fi with reachable LAN -> connects directly without touching Relay.
        let manager = ConnectionManager(lanProbeTimeoutSeconds: 0.15, remoteProbeTimeoutSeconds: 1.0)
        let probedWiFi = LockedArray<URL>()
        let wifiResolved = try await manager.resolveReachableEndpoint(for: profile, network: .wifi) { endpoint, _ in
            probedWiFi.append(endpoint.url)
            return endpoint.url.absoluteString
        }
        #expect(wifiResolved.endpoint == lanEP)
        #expect(probedWiFi.values == [lanEP.url])

        // 2) Wi-Fi where LAN hangs past timeout -> quickly falls back to Relay.
        let probedTimeout = LockedArray<URL>()
        let fallbackResolved = try await manager.resolveReachableEndpoint(for: profile, network: .wifi) { endpoint, _ in
            probedTimeout.append(endpoint.url)
            if endpoint.kind == .directLAN {
                try await Task.sleep(nanoseconds: 2_000_000_000) // hangs beyond 150ms probe budget
            }
            return "via-relay"
        }
        #expect(fallbackResolved.endpoint == relayEP)
        #expect(fallbackResolved.snapshot == "via-relay")
        #expect(probedTimeout.values == [lanEP.url, relayEP.url])

        // 3) Cellular 5G skips LAN completely and hits Relay immediately.
        let probedCellular = LockedArray<URL>()
        let cellularResolved = try await manager.resolveReachableEndpoint(for: profile, network: .cellular) { endpoint, _ in
            probedCellular.append(endpoint.url)
            return "via-5g-relay"
        }
        #expect(cellularResolved.endpoint == relayEP)
        #expect(probedCellular.values == [relayEP.url])
    }

    @Test("Wi-Fi probes multiple LAN endpoints in parallel and returns fastest reachable one")
    func wifiParallelLANProbeReturnsFastest() async throws {
        let slowLAN = try ServerEndpoint(url: URL(string: "https://192.168.1.50:8767")!, kind: .directLAN)
        let fastLAN = try ServerEndpoint(url: URL(string: "http://my-mac.local:8767")!, kind: .directLAN)
        let relay = try ServerEndpoint(url: URL(string: "https://mac.relay.example.com")!, kind: .relay)
        let profile = try ServerProfile(name: "Studio", endpoints: [slowLAN, fastLAN, relay], deviceId: "dev-cm-2")

        let manager = ConnectionManager(lanProbeTimeoutSeconds: 0.4, remoteProbeTimeoutSeconds: 1.0)
        let resolved = try await manager.resolveReachableEndpoint(for: profile, network: .wifi) { endpoint, _ in
            if endpoint == slowLAN {
                try await Task.sleep(nanoseconds: 1_000_000_000)
                return "slow"
            }
            return "fast-bonjour"
        }

        #expect(resolved.endpoint == fastLAN)
        #expect(resolved.snapshot == "fast-bonjour")
    }

    @Test("When LAN is unreachable and Relay returns 503 tunnel_offline, final error is .tunnelOffline")
    func preservesTunnelOfflineErrorAfterLANFailure() async throws {
        let lanEP = try ServerEndpoint(url: URL(string: "https://192.168.1.50:8767")!, kind: .directLAN)
        let relayEP = try ServerEndpoint(url: URL(string: "https://mac.relay.example.com")!, kind: .relay)
        let profile = try ServerProfile(name: "Mac", endpoints: [lanEP, relayEP], deviceId: "dev-cm-3")

        let manager = ConnectionManager(lanProbeTimeoutSeconds: 0.15, remoteProbeTimeoutSeconds: 1.0)
        await #expect(throws: LooperAPIError.tunnelOffline(slug: "mac")) {
            _ = try await manager.resolveReachableEndpoint(for: profile, network: .wifi) { endpoint, _ in
                if endpoint.kind == .directLAN {
                    throw LooperAPIError.networkError("LAN unreachable")
                }
                throw LooperAPIError.tunnelOffline(slug: "mac")
            }
        }
    }

    @Test("LAN-only profiles use the full remote timeout budget instead of aborting at the fast failover ceiling")
    func lanOnlyProfileUsesRemoteTimeoutBudget() async throws {
        let lanEP = try ServerEndpoint(url: URL(string: "http://192.168.1.50:8767")!, kind: .directLAN)
        let tailscaleEP = try ServerEndpoint(url: URL(string: "http://100.64.0.5:8767")!, kind: .directLAN)
        let profile = try ServerProfile(
            name: "LAN Only Mac",
            endpoints: [lanEP, tailscaleEP],
            deviceId: "dev-cm-lan-only"
        )

        let manager = ConnectionManager(lanProbeTimeoutSeconds: 0.08, remoteProbeTimeoutSeconds: 0.6)
        let observedTimeouts = LockedArray<TimeInterval>()

        // 1) Slow LAN bootstrap (200ms > 80ms fast failover ceiling, < 600ms remote budget) must succeed.
        let resolved = try await manager.resolveReachableEndpoint(for: profile, network: .wifi) { endpoint, timeout in
            observedTimeouts.append(timeout)
            if endpoint == tailscaleEP {
                try await Task.sleep(nanoseconds: 500_000_000)
                return "via-tailscale"
            }
            try await Task.sleep(nanoseconds: 200_000_000)
            return "via-lan"
        }
        #expect(resolved.endpoint == lanEP)
        #expect(resolved.snapshot == "via-lan")
        #expect(!observedTimeouts.values.isEmpty)
        #expect(observedTimeouts.values.allSatisfy { $0 == 0.6 })

        // 2) Negative case: LAN-only probe hanging past remoteProbeTimeoutSeconds must still time out.
        let strictManager = ConnectionManager(lanProbeTimeoutSeconds: 0.05, remoteProbeTimeoutSeconds: 0.15)
        do {
            _ = try await strictManager.resolveReachableEndpoint(for: profile, network: .wifi) { _, _ in
                try await Task.sleep(nanoseconds: 1_000_000_000)
                return "too-late"
            }
            Issue.record("Expected LAN-only probe to time out after remoteProbeTimeoutSeconds")
        } catch let error as LooperAPIError {
            guard case .networkError(let message) = error else {
                Issue.record("Expected networkError timeout, got \(error)")
                return
            }
            #expect(message.contains("150ms"))
        }
    }

    // MARK: - LooperStore Network Switching & Host Offline UX

    @Test("LooperStore switches from Relay on Cellular to Direct LAN on Wi-Fi while preserving deviceId, token, and lastEventId")
    @MainActor
    func storeNetworkSwitchReprobesDirectLANAndPreservesSession() async throws {
        let lanEP = try ServerEndpoint(
            url: URL(string: "https://192.168.1.50:8767")!,
            kind: .directLAN,
            pinnedCertSHA256: String(repeating: "c", count: 64)
        )
        let relayEP = try ServerEndpoint(url: URL(string: "https://mac.relay.example.com")!, kind: .relay)
        let profile = try ServerProfile(name: "Home Mac", endpoints: [lanEP, relayEP], deviceId: "dev-switch")
        let tokenStore = InMemoryTokenStore(initial: [profile.tokenKey: "looper_dev_switchtok"])
        let profileStore = InMemoryServerProfileStore(profiles: [profile], activeId: profile.id)
        let networkMonitor = StubNetworkPathMonitor(initialInterface: .cellular)

        let stub = NetworkAwareStubClient(
            lanEndpoint: lanEP,
            relayEndpoint: relayEP,
            eventSeqOnCellular: "e1:10",
            eventSeqOnWiFi: "e1:10"
        )

        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            networkMonitor: networkMonitor,
            clientFactory: { _, _ in stub }
        )

        // Start on cellular -> connects via Relay.
        await store.refreshBootstrap()
        store.startEventStream()
        store.startNetworkMonitoring()
        try await Task.sleep(nanoseconds: 30_000_000)

        #expect(store.activeEndpointURL == relayEP.url)
        #expect(store.activeTransportLabel == "Relay")
        #expect(store.lastEventId == "e1:10")
        #expect(store.currentNetworkInterface == .cellular)

        // Transition back to Wi-Fi -> automatically re-probes Direct LAN & reconnects SSE preserving lastEventId.
        networkMonitor.emit(.wifi)
        try await Task.sleep(nanoseconds: 80_000_000)

        #expect(store.currentNetworkInterface == .wifi)
        #expect(store.activeEndpointURL == lanEP.url)
        #expect(store.activeTransportLabel == "Direct LAN")
        #expect(store.activePinnedFingerprintPrefix == String(repeating: "c", count: 12))
        #expect(store.activeServer?.deviceId == "dev-switch")
        #expect(try tokenStore.load(forKey: profile.tokenKey) == "looper_dev_switchtok")
        #expect(store.lastEventId == "e1:10")
        #expect(stub.streamStartCursors.last == "e1:10")

        store.stopNetworkMonitoring()
        store.stopEventStream()
    }

    @Test("LooperStore enters .hostOffline on 503 tunnel_offline without clearing Keychain token and recovers on Retry")
    @MainActor
    func storeHostOfflinePreservesTokenAndRecoversOnRetry() async throws {
        let relayEP = try ServerEndpoint(url: URL(string: "https://alice.relay.example.com")!, kind: .relay)
        let profile = try ServerProfile(name: "Alice Mac", endpoints: [relayEP], deviceId: "dev-offline")
        let tokenStore = InMemoryTokenStore(initial: [profile.tokenKey: "looper_dev_preserved"])
        let profileStore = InMemoryServerProfileStore(profiles: [profile], activeId: profile.id)

        let stub = StubLooperClient(
            deviceId: profile.deviceId,
            bootstrapSnapshot: BootstrapSnapshot(serverVersion: "2.16.0", eventSeq: "e1:1")
        )
        stub.bootstrapResult = .failure(LooperAPIError.tunnelOffline(slug: "alice"))

        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            networkMonitor: StubNetworkPathMonitor(initialInterface: .cellular),
            clientFactory: { _, _ in stub }
        )

        await store.refreshBootstrap()
        #expect(store.connectionState.isHostOffline == true)
        #expect(store.activeTransportLabel == "Host Offline")
        #expect(store.lastErrorMessage == nil)
        // Token MUST remain intact in Keychain.
        #expect(try tokenStore.load(forKey: profile.tokenKey) == "looper_dev_preserved")

        // Host comes back online -> Retry reconnects seamlessly using the preserved token.
        stub.bootstrapResult = .success(BootstrapSnapshot(serverVersion: "2.16.0", eventSeq: "e1:2"))
        await store.refreshBootstrap()
        #expect(store.connectionState == .connected)
        #expect(store.activeTransportLabel == "Relay")
        #expect(store.lastEventId == "e1:2")
    }
}

// MARK: - Test Helpers

private final class LockedArray<Element: Sendable>: @unchecked Sendable {
    private let lock = NSLock()
    private var storage: [Element] = []

    func append(_ element: Element) {
        lock.withLock { storage.append(element) }
    }

    var values: [Element] {
        lock.withLock { storage }
    }
}

private final class NetworkAwareStubClient: LooperClientProtocol, @unchecked Sendable {
    private let lock = NSLock()
    let lanEndpoint: ServerEndpoint
    let relayEndpoint: ServerEndpoint
    let eventSeqOnCellular: String
    let eventSeqOnWiFi: String
    private(set) var streamStartCursors: [String?] = []

    init(
        lanEndpoint: ServerEndpoint,
        relayEndpoint: ServerEndpoint,
        eventSeqOnCellular: String,
        eventSeqOnWiFi: String
    ) {
        self.lanEndpoint = lanEndpoint
        self.relayEndpoint = relayEndpoint
        self.eventSeqOnCellular = eventSeqOnCellular
        self.eventSeqOnWiFi = eventSeqOnWiFi
    }

    func exchangePairingCode(baseURL: URL, request: PairExchangeRequest) async throws -> PairExchangeResponse {
        PairExchangeResponse(deviceId: "dev-switch", deviceToken: "looper_dev_switchtok")
    }

    func fetchBootstrap() async throws -> BootstrapSnapshot {
        BootstrapSnapshot(serverVersion: "2.16.0", eventSeq: eventSeqOnWiFi)
    }

    func fetchBootstrap(at baseURL: URL, bearerToken: String) async throws -> BootstrapSnapshot {
        BootstrapSnapshot(serverVersion: "2.16.0", eventSeq: eventSeqOnWiFi)
    }

    func resolveReachableEndpoint(for profile: ServerProfile) async throws -> (url: URL, snapshot: BootstrapSnapshot) {
        let resolved = try await resolveReachableEndpoint(for: profile, networkInterface: .wifi)
        return (resolved.endpoint.url, resolved.snapshot)
    }

    func resolveReachableEndpoint(
        for profile: ServerProfile,
        networkInterface: NetworkInterfaceClass
    ) async throws -> (endpoint: ServerEndpoint, snapshot: BootstrapSnapshot) {
        if networkInterface == .cellular {
            return (relayEndpoint, BootstrapSnapshot(serverVersion: "2.16.0", eventSeq: eventSeqOnCellular))
        }
        return (lanEndpoint, BootstrapSnapshot(serverVersion: "2.16.0", eventSeq: eventSeqOnWiFi))
    }

    func fetchTaskDetail(taskId: String) async throws -> TaskSummary {
        TaskSummary(taskId: taskId, name: "Task", status: "running")
    }

    func fetchChatHistory(sessionId: String, limit: Int) async throws -> ChatHistoryResponse {
        ChatHistoryResponse(messages: [], hasMore: false, nextBefore: nil)
    }

    func fetchHealth() async throws -> ServerHealthSummary {
        ServerHealthSummary(status: "ok", version: "2.16.0")
    }

    func sendManagerMessage(
        text: String,
        sessionId: String?,
        messageId: String?,
        attachments: [ChatAttachmentUpload],
        language: String,
        delivery: String?
    ) async throws -> ChatSendResponse {
        ChatSendResponse(correlationId: "corr-1")
    }

    func streamManagerReply(correlationId: String) -> AsyncThrowingStream<ManagerReplyEvent, any Error> {
        AsyncThrowingStream { $0.finish() }
    }

    func stopManagerTurn(messageId: String) async throws {}

    func replyGate(taskId: String, gate: String, text: String, agendaItem: String?, option: String?) async throws -> GateReplyResponse {
        GateReplyResponse(taskId: taskId, delivered: "ok")
    }

    func endGate(taskId: String, gate: String, text: String?) async throws -> GateReplyResponse {
        GateReplyResponse(taskId: taskId, delivered: "ok")
    }

    func confirmClientRequest(requestId: String) async throws -> ClientRequestDecisionResponse {
        ClientRequestDecisionResponse(requestId: requestId, state: "applied")
    }

    func declineClientRequest(requestId: String, reason: String?) async throws -> ClientRequestDecisionResponse {
        ClientRequestDecisionResponse(requestId: requestId, state: "declined")
    }

    func registerPushToken(_ registration: PushTokenRegistration) async throws {}
    func disconnect() async throws {}

    func streamServerEvents(lastEventId: String?) -> AsyncThrowingStream<SSEStreamOutput, any Error> {
        lock.withLock {
            streamStartCursors.append(lastEventId)
        }
        return AsyncThrowingStream { continuation in
            continuation.onTermination = { _ in }
        }
    }
}
