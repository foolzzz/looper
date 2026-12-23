import Foundation
import Testing
@testable import LooperKit

@Suite("Per-Bot 4-Tier Operational Memory (`/api/v1/bots/memories/*`)")
struct BotMemoryTests {
    private func makeProfileAndStore(
        deviceId: String = "dev-mem-01",
        scope: DeviceScope = .full,
        token: String = "looper_dev_botmemory"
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

    // MARK: - 1. Model Decoding (Full & Minimal Backward-Compatible Payloads)

    @Test("BotMemory models decode full payloads with writers, tombstones, history, and guardrail events")
    func decodesFullPayloads() throws {
        let listJSON = #"""
        {
          "bot_id": "ios-lead",
          "mirror_dir": "~/looper-managers/ios-lead",
          "documents": [
            {
              "bot_id": "ios-lead",
              "doc_key": "SOUL.md",
              "tier": "tier1_soul",
              "sha256": "aaa111",
              "version": 1,
              "chars": 120,
              "line_count": 4,
              "updated_at": "2026-12-23T08:00:00Z"
            },
            {
              "bot_id": "ios-lead",
              "doc_key": "MEMORY.md",
              "tier": "tier2_hot_memory",
              "sha256": "bbb222",
              "version": 7,
              "chars": 540,
              "line_count": 14,
              "updated_at": "2026-12-23T09:15:00Z"
            },
            {
              "bot_id": "ios-lead",
              "doc_key": "memory/release.md",
              "tier": "tier3_topic",
              "sha256": "ccc333",
              "version": 2,
              "chars": 210,
              "line_count": 6,
              "updated_at": null
            },
            {
              "bot_id": "ios-lead",
              "doc_key": "memory/archive.md",
              "tier": "tier4_archive",
              "sha256": "ddd444",
              "version": 3,
              "chars": 890,
              "line_count": 25,
              "updated_at": "2026-12-23T03:00:00Z"
            }
          ]
        }
        """#

        let list = try JSONDecoder().decode(BotMemoryListResult.self, from: Data(listJSON.utf8))
        #expect(list.supported == true)
        #expect(list.botId == "ios-lead")
        #expect(list.mirrorDir == "~/looper-managers/ios-lead")
        #expect(list.documents.count == 4)
        #expect(list.documents[0].parsedTier == .tier1Soul)
        #expect(list.documents[0].isReadOnly == true)
        #expect(list.documents[1].parsedTier == .tier2HotMemory)
        #expect(list.documents[1].isReadOnly == false)
        #expect(list.documents[2].parsedTier == .tier3Topic)
        #expect(list.documents[2].updatedAt == nil)
        #expect(list.documents[3].parsedTier == .tier4Archive)

        let getJSON = #"""
        {
          "exists": true,
          "document": {
            "bot_id": "ios-lead",
            "doc_key": "MEMORY.md",
            "tier": "tier2_hot_memory",
            "content": "# Memory\n- Prefer Swift 6 strict concurrency [protected]\n",
            "sha256": "bbb222",
            "version": 7,
            "chars": 58,
            "line_count": 2,
            "writers": {
              "operator": {"count": 4, "last_at": "2026-12-23T09:15:00Z"}
            },
            "tombstones": [
              {"hash": "deadbeef", "removed_at": "2026-12-20T01:00:00Z", "reason": "operator_edit"}
            ],
            "last_write_at": "2026-12-23T09:15:00Z",
            "updated_at": "2026-12-23T09:15:00Z"
          },
          "history": [
            {
              "bot_id": "ios-lead",
              "doc_key": "MEMORY.md",
              "version": 7,
              "batch_id": "batch-tidy-1",
              "prev_sha256": "aaa000",
              "new_sha256": "bbb222",
              "actor": "tidy_up",
              "source_session": null,
              "reason": "nightly tidy",
              "guardrail_events": [
                {"kind": "provenance_stamped", "added": 1, "ok": true}
              ],
              "undone_at": null,
              "created_at": "2026-12-23T09:15:00Z"
            }
          ]
        }
        """#

        let fetched = try JSONDecoder().decode(BotMemoryGetResult.self, from: Data(getJSON.utf8))
        #expect(fetched.supported == true)
        #expect(fetched.exists == true)
        #expect(fetched.document.version == 7)
        #expect(fetched.document.writers["operator"]?.objectValue?["count"]?.intValue == 4)
        #expect(fetched.document.tombstones.count == 1)
        #expect(fetched.history.count == 1)
        #expect(fetched.history[0].batchId == "batch-tidy-1")
        #expect(fetched.history[0].isUndone == false)
        #expect(fetched.history[0].guardrailEvents.first?["ok"]?.boolValue == true)
        #expect(fetched.history[0].guardrailEvents.first?["added"]?.intValue == 1)
    }

    @Test("BotMemory models tolerate missing or null optional fields with safe defaults")
    func toleratesMinimalAndNullPayloads() throws {
        let minimalList = try JSONDecoder().decode(BotMemoryListResult.self, from: Data("{}".utf8))
        #expect(minimalList.supported == true)
        #expect(minimalList.botId == "")
        #expect(minimalList.documents.isEmpty)

        let minimalGet = try JSONDecoder().decode(
            BotMemoryGetResult.self,
            from: Data(#"{"document":{"doc_key":"memory/ci.md","writers":null,"tombstones":null},"history":null}"#.utf8)
        )
        #expect(minimalGet.exists == false)
        #expect(minimalGet.document.parsedTier == .tier3Topic)
        #expect(minimalGet.document.writers.isEmpty)
        #expect(minimalGet.document.tombstones.isEmpty)
        #expect(minimalGet.history.isEmpty)

        let minimalTidy = try JSONDecoder().decode(
            BotMemoryTidyResult.self,
            from: Data(#"{"bot_id":"manager","actions":null,"skipped_actions":null}"#.utf8)
        )
        #expect(minimalTidy.supported == true)
        #expect(minimalTidy.dryRun == true)
        #expect(minimalTidy.applied == false)
        #expect(minimalTidy.actions.isEmpty)
        #expect(minimalTidy.skippedActions.isEmpty)

        let minimalConverge = try JSONDecoder().decode(BotMemoryConvergeResult.self, from: Data("{}".utf8))
        #expect(minimalConverge.supported == true)
        #expect(minimalConverge.migratedSpecialists == 0)
        #expect(minimalConverge.botsUpdated.isEmpty)
    }

    // MARK: - 2. Client Serialization & All 6 Endpoints

    @Test("LooperAPIClient calls all 6 /api/v1/bots/memories/* endpoints with exact closed schemas")
    func apiClientAllSixBotMemoryEndpoints() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            // 1. list
            { request in
                #expect(request.httpMethod == "POST")
                #expect(request.url?.path == "/api/v1/bots/memories/list")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["bot_id"] as? String == "ios-lead")
                #expect(body?["reconcile_mirror"] as? Bool == true)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "bot_id": "ios-lead",
                        "mirror_dir": "/tmp/looper-managers/ios-lead",
                        "documents": [
                          {
                            "bot_id": "ios-lead",
                            "doc_key": "MEMORY.md",
                            "tier": "tier2_hot_memory",
                            "sha256": "sha-v1",
                            "version": 1,
                            "chars": 20,
                            "line_count": 1,
                            "updated_at": "2026-12-23T09:00:00Z"
                          }
                        ]
                      }
                    }
                    """#
                )
            },
            // 2. get (verifies history_limit clamping to 200)
            { request in
                #expect(request.url?.path == "/api/v1/bots/memories/get")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["bot_id"] as? String == "ios-lead")
                #expect(body?["doc_key"] as? String == "MEMORY.md")
                #expect(body?["history_limit"] as? Int == 200)
                #expect(body?["reconcile_mirror"] as? Bool == false)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "exists": true,
                        "document": {
                          "bot_id": "ios-lead",
                          "doc_key": "MEMORY.md",
                          "tier": "tier2_hot_memory",
                          "content": "- Build with Swift 6",
                          "sha256": "sha-v1",
                          "version": 1,
                          "chars": 20,
                          "line_count": 1,
                          "writers": {},
                          "tombstones": [],
                          "last_write_at": "2026-12-23T09:00:00Z",
                          "updated_at": "2026-12-23T09:00:00Z"
                        },
                        "history": []
                      }
                    }
                    """#
                )
            },
            // 3. update (verifies optimistic lock fields + reason)
            { request in
                #expect(request.url?.path == "/api/v1/bots/memories/update")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["bot_id"] as? String == "ios-lead")
                #expect(body?["doc_key"] as? String == "MEMORY.md")
                #expect(body?["content"] as? String == "- Build with Swift 6\n- Run swift test")
                #expect(body?["expected_version"] as? Int == 1)
                #expect(body?["expected_sha256"] as? String == "sha-v1")
                #expect(body?["reason"] as? String == "add test rule")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "document": {
                          "bot_id": "ios-lead",
                          "doc_key": "MEMORY.md",
                          "tier": "tier2_hot_memory",
                          "content": "- Build with Swift 6\n- Run swift test",
                          "sha256": "sha-v2",
                          "version": 2,
                          "chars": 37,
                          "line_count": 2,
                          "writers": {"operator": 1},
                          "tombstones": [],
                          "last_write_at": "2026-12-23T09:05:00Z",
                          "updated_at": "2026-12-23T09:05:00Z"
                        },
                        "guardrail_events": [{"kind": "provenance_stamped", "count": 1}]
                      }
                    }
                    """#
                )
            },
            // 4. undo (verifies empty optional keys are omitted for closed schema)
            { request in
                #expect(request.url?.path == "/api/v1/bots/memories/undo")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["bot_id"] as? String == "ios-lead")
                #expect(body?["doc_key"] as? String == "MEMORY.md")
                #expect(body?["target_version"] as? Int == 2)
                #expect(body?["batch_id"] == nil)
                #expect(body?["reason"] == nil)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "restored_documents": [
                          {
                            "bot_id": "ios-lead",
                            "doc_key": "MEMORY.md",
                            "tier": "tier2_hot_memory",
                            "content": "- Build with Swift 6",
                            "sha256": "sha-v3",
                            "version": 3,
                            "chars": 20,
                            "line_count": 1,
                            "writers": {},
                            "tombstones": []
                          }
                        ],
                        "undone_batch_id": null
                      }
                    }
                    """#
                )
            },
            // 5. tidy
            { request in
                #expect(request.url?.path == "/api/v1/bots/memories/tidy")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["bot_id"] as? String == "ios-lead")
                #expect(body?["dry_run"] as? Bool == true)
                #expect(body?["force"] as? Bool == true)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "bot_id": "ios-lead",
                        "dry_run": true,
                        "applied": false,
                        "batch_id": null,
                        "actions": [
                          {"op": "retire", "lines": ["L12#a3f9"]}
                        ],
                        "skipped_actions": [],
                        "removed_lines": 1,
                        "total_lines_before": 14,
                        "reason": "preview ready"
                      }
                    }
                    """#
                )
            },
            // 6. converge
            { request in
                #expect(request.url?.path == "/api/v1/bots/memories/converge")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["bot_id"] as? String == "ios-lead")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "migrated_specialists": 2,
                        "migrated_lessons": 5,
                        "migrated_scratchpads": 1,
                        "bots_updated": ["ios-lead"]
                      }
                    }
                    """#
                )
            },
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: tokenStore, session: mock)

        let listed = try await client.listBotMemories(botId: " ios-lead ", reconcileMirror: true)
        #expect(listed.supported == true)
        #expect(listed.documents.count == 1)

        let fetched = try await client.getBotMemory(
            botId: "ios-lead",
            docKey: "MEMORY.md",
            historyLimit: 999,
            reconcileMirror: false
        )
        #expect(fetched.exists == true)
        #expect(fetched.document.sha256 == "sha-v1")

        let updated = try await client.updateBotMemory(
            BotMemoryUpdateRequest(
                botId: "ios-lead",
                docKey: "MEMORY.md",
                content: "- Build with Swift 6\n- Run swift test",
                expectedVersion: 1,
                expectedSha256: "sha-v1",
                reason: "add test rule"
            )
        )
        #expect(updated.document.version == 2)
        #expect(updated.guardrailEvents.count == 1)

        let undone = try await client.undoBotMemory(
            BotMemoryUndoRequest(
                botId: "ios-lead",
                docKey: "MEMORY.md",
                targetVersion: 2,
                batchId: "   ",
                reason: ""
            )
        )
        #expect(undone.restoredDocuments.count == 1)
        #expect(undone.restoredDocuments[0].version == 3)

        let tidy = try await client.tidyBotMemory(botId: "ios-lead", dryRun: true, force: true)
        #expect(tidy.dryRun == true)
        #expect(tidy.applied == false)
        #expect(tidy.actions.count == 1)
        #expect(tidy.removedLines == 1)

        let converged = try await client.convergeBotMemories(botId: "ios-lead")
        #expect(converged.migratedSpecialists == 2)
        #expect(converged.migratedLessons == 5)
        #expect(converged.migratedScratchpads == 1)
        #expect(converged.botsUpdated == ["ios-lead"])
    }

    // MARK: - 3. Optimistic-Lock Conflict Handling (HTTP 409)

    @Test("updateBotMemory maps HTTP 409 conflict details into typed LooperAPIError.botMemoryConflict")
    func updateBotMemoryConflictMapping() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            { request in
                #expect(request.url?.path == "/api/v1/bots/memories/update")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 409,
                    json: #"""
                    {
                      "status": "error",
                      "error": {
                        "code": "conflict",
                        "message": "expected version 3 but current is 4",
                        "details": {
                          "reason": "version_mismatch",
                          "current_version": 4,
                          "current_sha256": "deadbeef1234",
                          "last_writer": "worker:session-9"
                        }
                      }
                    }
                    """#
                )
            },
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: tokenStore, session: mock)

        do {
            _ = try await client.updateBotMemory(
                BotMemoryUpdateRequest(
                    botId: "ios-lead",
                    docKey: "MEMORY.md",
                    content: "stale edit",
                    expectedVersion: 3,
                    expectedSha256: "oldsha"
                )
            )
            Issue.record("Expected LooperAPIError.botMemoryConflict to be thrown")
        } catch let error as LooperAPIError {
            guard case .botMemoryConflict(let conflict) = error else {
                Issue.record("Expected .botMemoryConflict, got \(error)")
                return
            }
            #expect(conflict.reason == "version_mismatch")
            #expect(conflict.currentVersion == 4)
            #expect(conflict.currentSha256 == "deadbeef1234")
            #expect(conflict.lastWriter == "worker:session-9")
            #expect(conflict.message == "expected version 3 but current is 4")
            #expect(error.botMemoryConflict == conflict)
        }
    }

    // MARK: - 4. Older-Server 404 / not_found Graceful Degradation

    @Test("Older Looper server returning 404 or not_found degrades cleanly with supported=false")
    func olderServer404DegradesGracefully() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            { request in
                MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 404,
                    json: #"{"status":"error","error":{"code":"not_found","message":"unknown path"}}"#
                )
            },
            { request in
                MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 404,
                    json: #"Not Found"#
                )
            },
            { request in
                MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 404,
                    json: #"{"status":"error","error":{"code":"not_found","message":"unknown operation"}}"#
                )
            },
            { request in
                MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 404,
                    json: #"{"status":"error","error":{"code":"not_found","message":"unknown operation"}}"#
                )
            },
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: tokenStore, session: mock)

        let list = try await client.listBotMemories(botId: "manager")
        #expect(list.supported == false)
        #expect(list.botId == "manager")
        #expect(list.documents.isEmpty)

        let doc = try await client.getBotMemory(botId: "manager", docKey: "MEMORY.md")
        #expect(doc.supported == false)
        #expect(doc.exists == false)
        #expect(doc.document.docKey == "MEMORY.md")

        let tidy = try await client.tidyBotMemory(botId: "manager", dryRun: true, force: true)
        #expect(tidy.supported == false)
        #expect(tidy.applied == false)

        let converge = try await client.convergeBotMemories(botId: "manager")
        #expect(converge.supported == false)
        #expect(convergedCount(converge) == 0)
    }

    private func convergedCount(_ result: BotMemoryConvergeResult) -> Int {
        result.migratedSpecialists + result.migratedLessons + result.migratedScratchpads
    }

    // MARK: - 5. LooperStore Read-Only Guard

    @Test("LooperStore blocks mutating Bot Memory calls on read_only paired devices")
    @MainActor
    func storeBlocksMutationsOnReadOnlyDevice() async throws {
        let (profile, tokenStore) = try makeProfileAndStore(scope: .readOnly)
        let profileStore = InMemoryServerProfileStore(profiles: [profile], activeId: profile.id)
        let mock = MockURLSession(handlers: [])
        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            clientFactory: { server, tokens in
                LooperAPIClient(profile: server, tokenStore: tokens, session: mock)
            }
        )

        do {
            _ = try await store.updateBotMemory(
                BotMemoryUpdateRequest(botId: "manager", docKey: "MEMORY.md", content: "blocked")
            )
            Issue.record("Expected deviceReadOnly error on updateBotMemory")
        } catch let error as LooperAPIError {
            #expect(error == .deviceReadOnly(""))
        }

        do {
            _ = try await store.undoBotMemory(
                BotMemoryUndoRequest(botId: "manager", docKey: "MEMORY.md", targetVersion: 1)
            )
            Issue.record("Expected deviceReadOnly error on undoBotMemory")
        } catch let error as LooperAPIError {
            #expect(error == .deviceReadOnly(""))
        }

        do {
            _ = try await store.tidyBotMemory(botId: "manager", dryRun: false, force: true)
            Issue.record("Expected deviceReadOnly error on tidyBotMemory(dryRun: false)")
        } catch let error as LooperAPIError {
            #expect(error == .deviceReadOnly(""))
        }

        do {
            _ = try await store.convergeBotMemories(botId: "manager")
            Issue.record("Expected deviceReadOnly error on convergeBotMemories")
        } catch let error as LooperAPIError {
            #expect(error == .deviceReadOnly(""))
        }
    }
}
