import Foundation
import Testing
@testable import LooperKit

@Suite("N4 Client Parity — Intelligence Loop, Mode C Doctor & Browser Summaries")
struct N4ClientParityTests {
    private struct StubSession: URLSessionProtocol, Sendable {
        let handler: @Sendable (URLRequest) throws -> (Data, URLResponse)

        func data(for request: URLRequest) async throws -> (Data, URLResponse) {
            try handler(request)
        }
    }

    private func makeProfileAndStore(
        deviceId: String = "dev-n4-01",
        token: String = "looper_dev_n4parity"
    ) throws -> (ServerProfile, InMemoryTokenStore) {
        let profile = try ServerProfile(
            name: "Studio Mac",
            baseURL: URL(string: "https://looper.example.com")!,
            deviceId: deviceId,
            scope: .full
        )
        let store = InMemoryTokenStore()
        try store.save(token: token, forKey: profile.tokenKey)
        return (profile, store)
    }

    private func httpResponse(url: URL, statusCode: Int) -> HTTPURLResponse {
        HTTPURLResponse(url: url, statusCode: statusCode, httpVersion: nil, headerFields: nil)!
    }

    // MARK: - 1. Full Payload Decoding

    @Test("Decodes full IntelligenceLoopSnapshot and DesktopDoctorSnapshot payloads")
    func decodesFullIntelligenceAndDoctorPayloads() throws {
        let ilJSON = #"""
        {
          "days": 7,
          "task_quality": {
            "first_pass_rate": { "insufficient": false, "n": 14, "rate": 0.857 },
            "mean_attempts_per_accepted": { "n": 14, "mean": 1.2 },
            "cost_per_completed_task": {
              "provider_priced": { "mean_usd": 0.42, "n_known": 12, "unknown": 2, "cost_status": "unknown" }
            },
            "unpriced_runs": {
              "total": 2,
              "rate": 0.14,
              "by_cause": { "subscription_oauth": 2 }
            }
          },
          "bot_memory": {
            "hit_rate": { "eligible_turns": 25, "injected_turns": 20, "ratio": 0.8 },
            "guardrails": { "total_events": 3 },
            "tidy_up": { "undo_rate": 0.05 }
          },
          "smart_routing_health": {
            "routed_turns": 40,
            "fast_share": 0.65,
            "active_open_circuits": 1,
            "circuit_breaks_in_window": 2,
            "estimated_savings_usd": 3.75
          }
        }
        """#

        let il = try JSONDecoder().decode(IntelligenceLoopSnapshot.self, from: Data(ilJSON.utf8))
        #expect(il.days == 7)
        #expect(il.taskQuality.firstPassRate == 0.857)
        #expect(il.taskQuality.meanAttemptsPerAccepted == 1.2)
        #expect(il.taskQuality.costPerCompletedTaskUsd == 0.42)
        #expect(il.taskQuality.costStatus == "unknown")
        #expect(il.taskQuality.unpricedRunsTotal == 2)
        #expect(il.taskQuality.unpricedByCause["subscription_oauth"] == 2)
        #expect(il.botMemory.hitRate == 0.8)
        #expect(il.botMemory.eligibleTurns == 25)
        #expect(il.botMemory.guardrailBlockedTotal == 3)
        #expect(il.botMemory.tidyUndoRate == 0.05)
        #expect(il.smartRoutingHealth.routedTurns == 40)
        #expect(il.smartRoutingHealth.activeOpenCircuits == 1)
        #expect(il.smartRoutingHealth.estimatedSavingsUsd == 3.75)

        let doctorJSON = #"""
        {
          "ok": false,
          "label": "com.looper.desktop",
          "platform": "darwin",
          "checks": [
            { "id": "launchagent", "status": "pass", "ok": true, "detail": "loaded" },
            { "id": "accessibility", "status": "fail", "ok": false, "detail": "missing", "remediation": "enable in settings" }
          ],
          "remediation": ["enable in settings"]
        }
        """#
        let doctor = try JSONDecoder().decode(DesktopDoctorSnapshot.self, from: Data(doctorJSON.utf8))
        #expect(doctor.ok == false)
        #expect(doctor.passedCount == 1)
        #expect(doctor.totalCount == 2)
        #expect(doctor.failedChecks.map(\.id) == ["accessibility"])
    }

    @Test("Decodes minimal/empty legacy payloads without throwing")
    func decodesMinimalLegacyPayloads() throws {
        let il = try JSONDecoder().decode(IntelligenceLoopSnapshot.self, from: Data("{}".utf8))
        #expect(il.days == 7)
        #expect(il.taskQuality.firstPassRate == nil)
        #expect(il.taskQuality.unpricedRunsTotal == 0)
        #expect(il.botMemory.hitRate == nil)
        #expect(il.smartRoutingHealth.activeOpenCircuits == 0)

        let doctor = try JSONDecoder().decode(DesktopDoctorSnapshot.self, from: Data("{}".utf8))
        #expect(doctor.ok == false)
        #expect(doctor.checks.isEmpty)

        let tab = try JSONDecoder().decode(EmbeddedBrowserTabSummary.self, from: Data("{}".utf8))
        #expect(tab.tabId == "")
        #expect(tab.ownerMode == "agent")

        let annotation = try JSONDecoder().decode(BrowserAnnotationSummary.self, from: Data("{}".utf8))
        #expect(annotation.isOpen == true)

        let verification = try JSONDecoder().decode(BrowserVerificationSummary.self, from: Data("{}".utf8))
        #expect(verification.isPassing == false)
        #expect(verification.consoleErrorCount == 0)
    }

    @Test("Decodes browser tabs, annotations, and verification summaries from server schema")
    func decodesBrowserSummaries() throws {
        let tabJSON = #"""
        {
          "tab_id": "tab_01",
          "worktree_key": "wt_demo",
          "task_id": "task_123",
          "current_url": "http://127.0.0.1:5173/#work",
          "page_title": "Looper Workbench",
          "human_control": true,
          "state": "open",
          "updated_at": "2026-12-28T01:00:00Z"
        }
        """#
        let tab = try JSONDecoder().decode(EmbeddedBrowserTabSummary.self, from: Data(tabJSON.utf8))
        #expect(tab.tabId == "tab_01")
        #expect(tab.taskId == "task_123")
        #expect(tab.url == "http://127.0.0.1:5173/#work")
        #expect(tab.title == "Looper Workbench")
        #expect(tab.ownerMode == "human")

        let annJSON = #"""
        {
          "annotation_id": "ann_01",
          "tab_id": "tab_01",
          "worktree_key": "wt_demo",
          "status": "open",
          "severity": "bug",
          "css_selector": "button.submit",
          "comment_text": "Button overlaps footer on narrow viewport",
          "page_url": "http://127.0.0.1:5173/#work"
        }
        """#
        let ann = try JSONDecoder().decode(BrowserAnnotationSummary.self, from: Data(annJSON.utf8))
        #expect(ann.annotationId == "ann_01")
        #expect(ann.isOpen == true)
        #expect(ann.selector == "button.submit")
        #expect(ann.note.contains("overlaps"))

        let verJSON = #"""
        {
          "run_id": "vr_01",
          "tab_id": "tab_01",
          "task_id": "task_123",
          "verdict": "pass",
          "console_error_cnt": 0,
          "network_error_cnt": 0,
          "summary_json": {
            "network_5xx_cnt": 0,
            "assertions_total": 5,
            "assertions_passed": 5
          },
          "created_at": "2026-12-28T01:05:00Z"
        }
        """#
        let ver = try JSONDecoder().decode(BrowserVerificationSummary.self, from: Data(verJSON.utf8))
        #expect(ver.isPassing == true)
        #expect(ver.assertionsTotal == 5)
        #expect(ver.assertionsPassed == 5)
        #expect(ver.consoleErrorCount == 0)
        #expect(ver.verifiedAt == "2026-12-28T01:05:00Z")
    }

    // MARK: - 2. HTTP 404 / 501 Graceful Degradation

    @Test("All five N4 client endpoints gracefully degrade to .unsupported on HTTP 404")
    func degradesToUnsupportedOn404() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let session = StubSession { request in
            let url = request.url!
            let body = Data(#"{"ok":false,"error":{"code":"not_found","message":"disabled"}}"#.utf8)
            return (body, httpResponse(url: url, statusCode: 404))
        }
        let client = LooperAPIClient(profile: profile, tokenStore: tokenStore, session: session)

        let il = await client.fetchIntelligenceLoop(days: 7)
        let doc = await client.fetchDesktopDoctor()
        let tabs = await client.fetchEmbeddedBrowserTabs(taskId: "t1")
        let anns = await client.fetchBrowserAnnotations(taskId: "t1", tabId: "tab1", limit: 20)
        let ver = await client.fetchLatestBrowserVerification(taskId: "t1", tabId: "tab1")

        #expect(il == .unsupported)
        #expect(doc == .unsupported)
        #expect(tabs == .unsupported)
        #expect(anns == .unsupported)
        #expect(ver == .unsupported)
    }

    // MARK: - 3. LooperStore Concurrent Refresh

    @Test("LooperStore refreshes intelligence loop, Mode C doctor, and task browser summary concurrently")
    @MainActor
    func storeRefreshesParityState() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let profileStore = InMemoryServerProfileStore(profiles: [profile], activeId: profile.id)

        let session = StubSession { request in
            let url = request.url!
            let path = url.path
            switch path {
            case "/api/v1/provider_pool/list":
                return (Data(#"{"status":"ok","result":{"accounts":[]}}"#.utf8), httpResponse(url: url, statusCode: 200))
            case "/api/v1/schedules/list":
                return (Data(#"{"status":"ok","result":{"schedules":[]}}"#.utf8), httpResponse(url: url, statusCode: 200))
            case "/api/v1/webhooks/list":
                return (Data(#"{"status":"ok","result":{"endpoints":[]}}"#.utf8), httpResponse(url: url, statusCode: 200))
            case "/api/v1/metrics/intelligence_loop":
                let json = #"""
                {"status":"ok","result":{"days":7,"task_quality":{"first_pass_rate":{"insufficient":false,"n":10,"rate":0.9},"unpriced_runs":{"total":0,"rate":0}},"bot_memory":{"hit_rate":{"eligible_turns":10,"injected_turns":8,"ratio":0.8}},"smart_routing_health":{"routed_turns":12,"fast_share":0.5,"active_open_circuits":0,"circuit_breaks_in_window":0,"estimated_savings_usd":1.25}}}
                """#
                return (Data(json.utf8), httpResponse(url: url, statusCode: 200))
            case "/api/v1/browser/desktop_doctor":
                let json = #"""
                {"status":"ok","result":{"ok":true,"label":"com.looper.desktop","platform":"darwin","checks":[{"id":"launchagent","status":"pass","ok":true,"detail":"ok"}],"remediation":[]}}
                """#
                return (Data(json.utf8), httpResponse(url: url, statusCode: 200))
            case "/api/v1/browser/embedded_tabs_list":
                let json = #"""
                {"status":"ok","result":{"tabs":[{"tab_id":"tab_42","worktree_key":"wt1","task_id":"task_42","current_url":"http://127.0.0.1:5173","page_title":"Preview","human_control":false,"state":"open"}]}}
                """#
                return (Data(json.utf8), httpResponse(url: url, statusCode: 200))
            case "/api/v1/browser/annotation_list":
                let json = #"""
                {"status":"ok","result":{"annotations":[{"annotation_id":"ann_1","tab_id":"tab_42","worktree_key":"wt1","status":"open","severity":"ux","css_selector":"h1","comment_text":"Check spacing","page_url":"http://127.0.0.1:5173"}]}}
                """#
                return (Data(json.utf8), httpResponse(url: url, statusCode: 200))
            case "/api/v1/browser/verify_list":
                let json = #"""
                {"status":"ok","result":{"runs":[{"run_id":"vr_42","tab_id":"tab_42","task_id":"task_42","verdict":"pass","console_error_cnt":0,"network_error_cnt":0}]}}
                """#
                return (Data(json.utf8), httpResponse(url: url, statusCode: 200))
            default:
                return (Data(#"{"ok":false,"error":{"code":"not_found","message":"unknown"}}"#.utf8), httpResponse(url: url, statusCode: 404))
            }
        }

        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            clientFactory: { server, tokens in
                LooperAPIClient(profile: server, tokenStore: tokens, session: session)
            }
        )

        await store.refreshOpsIntelligenceAndDoctor()
        #expect(store.intelligenceLoopState?.value?.taskQuality.firstPassRate == 0.9)
        #expect(store.intelligenceLoopState?.value?.botMemory.hitRate == 0.8)
        #expect(store.desktopDoctorState?.value?.ok == true)
        #expect(store.desktopDoctorState?.value?.passedCount == 1)

        await store.refreshTaskBrowserSummary(taskId: "task_42")
        #expect(store.taskBrowserTabs["task_42"]?.value?.count == 1)
        #expect(store.taskBrowserAnnotations["task_42"]?.value?.count == 1)
        #expect(store.taskBrowserVerification["task_42"]?.value??.verdict == "pass")
    }
}
