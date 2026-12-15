import Foundation
import Testing
@testable import LooperKit

@Suite("M5 Live Activities, File Quick-Edit, Diff Comments & Fast Bootstrap")
struct M5FeaturesTests {
    private func makeProfileAndStore(
        deviceId: String = "dev-m5device01",
        scope: DeviceScope = .full,
        token: String = "looper_dev_m5token"
    ) throws -> (ServerProfile, InMemoryTokenStore) {
        let profile = try ServerProfile(
            name: "Studio Mac",
            baseURL: URL(string: "https://looper.example.com")!,
            deviceId: deviceId,
            scope: scope
        )
        let store = InMemoryTokenStore()
        try store.save(token: token, forKey: profile.tokenKey)
        return (profile, store)
    }

    // MARK: - 1. Live Activity Attributes & APNs ContentState Contract

    @Test("LooperTaskActivityAttributes.ContentState decodes APNs liveactivity content-state JSON")
    func liveActivityContentStateDecoding() throws {
        let json = """
        {
          "stepLabel": "Running Simulator smoke",
          "progress": 0.72,
          "statusText": "Needs You",
          "needsYou": true,
          "updatedAt": 1700000500
        }
        """
        let state = try JSONDecoder().decode(
            LooperTaskActivityAttributes.ContentState.self,
            from: Data(json.utf8)
        )
        #expect(state.stepLabel == "Running Simulator smoke")
        #expect(state.progress == 0.72)
        #expect(state.percentComplete == 72)
        #expect(state.statusText == "Needs You")
        #expect(state.needsYou == true)
        #expect(state.updatedAt == 1_700_000_500)

        let attributes = LooperTaskActivityAttributes(
            taskId: "task-m5",
            taskName: "Ship iOS M5",
            projectName: "Looper"
        )
        #expect(attributes.taskId == "task-m5")
        #expect(attributes.taskName == "Ship iOS M5")
        #expect(attributes.projectName == "Looper")
    }

    // MARK: - 2. File Quick-Edit & 409 Conflict SHA-256 Handling

    @Test("writeTaskFile sends POST /api/v1/tasks/file_write and decodes updated sha256")
    func writeTaskFileSuccess() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            { request in
                #expect(request.httpMethod == "POST")
                #expect(request.url?.path == "/api/v1/tasks/file_write")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["task_id"] as? String == "task-1")
                #expect(body?["path"] as? String == "Sources/App.swift")
                #expect(body?["content"] as? String == "let x = 2\n")
                #expect(body?["expected_sha256"] as? String == "aaa111")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"path":"Sources/App.swift","sha256":"bbb222","bytes_written":10}}"#
                )
            },
        ])
        let client = LooperAPIClient(profile: profile, tokenStore: tokenStore, session: mock)
        let result = try await client.writeTaskFile(
            taskId: "task-1",
            path: "Sources/App.swift",
            content: "let x = 2\n",
            expectedSha256: "aaa111"
        )
        #expect(result == TaskFileWriteResponse(path: "Sources/App.swift", sha256: "bbb222", bytesWritten: 10))
    }

    @Test("writeTaskFile maps HTTP 409 conflict + details.state into typed fileConflict error")
    func writeTaskFile409Conflict() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            { request in
                #expect(request.url?.path == "/api/v1/tasks/file_write")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 409,
                    json: """
                    {
                      "status": "error",
                      "error": {
                        "code": "conflict",
                        "message": "file has changed since it was loaded; reload before saving",
                        "details": {
                          "reason": "sha256_mismatch",
                          "state": "latest_sha_999"
                        }
                      }
                    }
                    """
                )
            },
        ])
        let client = LooperAPIClient(profile: profile, tokenStore: tokenStore, session: mock)
        do {
            _ = try await client.writeTaskFile(
                taskId: "task-1",
                path: "README.md",
                content: "edited",
                expectedSha256: "stale_sha_000"
            )
            Issue.record("Expected LooperAPIError.fileConflict to be thrown")
        } catch let error as LooperAPIError {
            #expect(
                error == .fileConflict(
                    currentSha256: "latest_sha_999",
                    message: "file has changed since it was loaded; reload before saving"
                )
            )
        }
    }

    @Test("TaskFileContentResponse decodes both sha256-present and legacy payloads")
    func taskFileReadBackwardCompatibility() throws {
        let newPayload = """
        {
          "task_id": "t1",
          "kind": "ok",
          "path": "a.txt",
          "encoding": "utf-8",
          "mime_type": "text/plain",
          "content": "hello",
          "size": 5,
          "truncated": false,
          "binary": false,
          "sha256": "deadbeef"
        }
        """
        let decodedNew = try JSONDecoder().decode(TaskFileContentResponse.self, from: Data(newPayload.utf8))
        #expect(decodedNew.sha256 == "deadbeef")

        let legacyPayload = """
        {
          "task_id": "t1",
          "kind": "ok",
          "path": "a.txt",
          "content": "hello",
          "size": 5,
          "truncated": false,
          "binary": false
        }
        """
        let decodedLegacy = try JSONDecoder().decode(TaskFileContentResponse.self, from: Data(legacyPayload.utf8))
        #expect(decodedLegacy.sha256 == nil)
        #expect(decodedLegacy.content == "hello")
    }

    // MARK: - 3. Diff Line-Comment Dispatch

    @Test("sendTaskDiffComment dispatches formatted file:line instruction to /api/v1/ops/task_instruct")
    func sendTaskDiffCommentDispatchesInstruct() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            { request in
                #expect(request.httpMethod == "POST")
                #expect(request.url?.path == "/api/v1/ops/task_instruct")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["task_id"] as? String == "task-42")
                #expect(body?["text"] as? String == "[Diff comment looper/app.py:88] Guard nil branch here")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"task_id":"task-42","supplement_id":7,"note":"queued"}}"#
                )
            },
        ])
        let client = LooperAPIClient(profile: profile, tokenStore: tokenStore, session: mock)
        let response = try await client.sendTaskDiffComment(
            taskId: "task-42",
            path: "looper/app.py",
            line: 88,
            comment: "  Guard nil branch here  "
        )
        #expect(response == TaskInstructResponse(taskId: "task-42", supplementId: "7", note: "queued"))
    }

    // MARK: - 4. Enriched Fast-Boot Bootstrap Payload & Backward Compatibility

    @Test("MobileBootstrapResponse decodes enriched fields and stays backward-compatible with older servers")
    func enrichedAndLegacyBootstrapDecoding() throws {
        let enrichedJSON = """
        {
          "server_version": "2.17.0",
          "server_name": "Studio Mac",
          "device_id": "dev-1",
          "event_seq": "e:10",
          "pending_desktop_approvals_count": 2,
          "managers_count": 2,
          "managers": [
            {"id": "manager", "name": "Main Manager", "state": "enabled"},
            {"id": "ios", "name": "iOS Lead", "state": "disabled"}
          ],
          "active_tasks": [
            {
              "task_id": "task-9",
              "name": "Ship M5",
              "status": "running",
              "group": "in_progress",
              "has_pr": true,
              "changed_files_count": 6
            }
          ],
          "pending_gates": [],
          "pending_client_requests": [],
          "unread_attention": {"total": 1},
          "routing_mode": "global"
        }
        """
        let enriched = try JSONDecoder().decode(MobileBootstrapResponse.self, from: Data(enrichedJSON.utf8))
        #expect(enriched.pendingDesktopApprovalsCount == 2)
        #expect(enriched.managers.count == 2)
        #expect(enriched.managers[0] == BootstrapManagerSummary(id: "manager", name: "Main Manager", state: "enabled"))
        #expect(enriched.managers[1] == BootstrapManagerSummary(id: "ios", name: "iOS Lead", state: "disabled"))
        #expect(enriched.activeTasks.first?.hasPR == true)
        #expect(enriched.activeTasks.first?.changedFilesCount == 6)
        #expect(enriched.totalInboxCount == 2)

        let legacyJSON = """
        {
          "server_version": "2.15.0",
          "event_seq": "e:1",
          "active_tasks": [
            {"task_id": "task-old", "name": "Legacy", "status": "running"}
          ],
          "pending_gates": [],
          "pending_client_requests": [],
          "unread_attention": 0,
          "managers_count": 1,
          "routing_mode": "explicit_only"
        }
        """
        let legacy = try JSONDecoder().decode(MobileBootstrapResponse.self, from: Data(legacyJSON.utf8))
        #expect(legacy.pendingDesktopApprovalsCount == 0)
        #expect(legacy.managers.isEmpty)
        #expect(legacy.activeTasks.first?.hasPR == nil)
        #expect(legacy.activeTasks.first?.changedFilesCount == nil)
    }
}
