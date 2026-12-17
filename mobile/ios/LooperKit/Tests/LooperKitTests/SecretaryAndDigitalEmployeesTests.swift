import Foundation
import Testing
@testable import LooperKit

@Suite("Front-Desk Secretary, Digital Employees, Workbench Projects & Localization")
struct SecretaryAndDigitalEmployeesTests {
    private func makeProfileAndStore(
        deviceId: String = "dev-w25-01",
        scope: DeviceScope = .full,
        token: String = "looper_dev_w25token"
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

    private func makeIsolatedDefaults() -> UserDefaults {
        let suiteName = "looper.tests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suiteName)!
        defaults.removePersistentDomain(forName: suiteName)
        return defaults
    }

    // MARK: - 1. Localization & Grouping Models

    @Test("LooperLanguagePreference resolves explicit and system languages accurately")
    func languagePreferenceResolution() throws {
        #expect(LooperLanguagePreference.zh.resolvedCode(preferredLanguages: ["en-US"]) == "zh")
        #expect(LooperLanguagePreference.zh.isChinese(preferredLanguages: ["en-US"]) == true)
        #expect(LooperLanguagePreference.en.resolvedCode(preferredLanguages: ["zh-Hans-CN"]) == "en")
        #expect(LooperLanguagePreference.en.isChinese(preferredLanguages: ["zh-Hans-CN"]) == false)

        #expect(LooperLanguagePreference.system.resolvedCode(preferredLanguages: ["zh-Hans-CN", "en-US"]) == "zh")
        #expect(LooperLanguagePreference.system.isChinese(preferredLanguages: ["zh-Hant-TW"]) == true)
        #expect(LooperLanguagePreference.system.resolvedCode(preferredLanguages: ["en-US", "zh-Hans"]) == "en")
        #expect(LooperLanguagePreference.system.isChinese(preferredLanguages: ["fr-FR"]) == false)
        #expect(LooperLanguagePreference.system.resolvedCode(preferredLanguages: []) == "en")

        let encodedPref = try JSONEncoder().encode(LooperLanguagePreference.zh)
        #expect(try JSONDecoder().decode(LooperLanguagePreference.self, from: encodedPref) == .zh)

        let encodedGrouping = try JSONEncoder().encode(WorkbenchGroupingMode.project)
        #expect(try JSONDecoder().decode(WorkbenchGroupingMode.self, from: encodedGrouping) == .project)
    }

    // MARK: - 2. SimulatorLaunchConfig Extended Flags

    @Test("SimulatorLaunchConfig parses locale, open-switcher, and workbench-grouping flags in space and equals forms")
    func simulatorLaunchConfigNewFlags() {
        let spaceParsed = SimulatorLaunchConfig.parse(arguments: [
            "Looper",
            "--looper-sim-locale", "en",
            "--looper-sim-open-switcher",
            "--looper-sim-workbench-grouping", "project",
        ])
        #expect(spaceParsed != nil)
        #expect(spaceParsed?.localeOverride == .en)
        #expect(spaceParsed?.openSessionSwitcher == true)
        #expect(spaceParsed?.workbenchGrouping == .project)
        #expect(spaceParsed?.hasServerPairing == false)

        let equalsParsed = SimulatorLaunchConfig.parse(arguments: [
            "Looper",
            "--looper-sim-locale=zh",
            "--looper-sim-open-switcher=1",
            "--looper-sim-workbench-grouping=status",
        ])
        #expect(equalsParsed?.localeOverride == .zh)
        #expect(equalsParsed?.openSessionSwitcher == true)
        #expect(equalsParsed?.workbenchGrouping == .status)

        let disabledSwitcherWithLocale = SimulatorLaunchConfig.parse(arguments: [
            "Looper",
            "--looper-sim-locale=system",
            "--looper-sim-open-switcher=false",
        ])
        #expect(disabledSwitcherWithLocale?.localeOverride == .system)
        #expect(disabledSwitcherWithLocale?.openSessionSwitcher == false)

        // When only false/invalid values are passed, parse must return nil.
        let allDisabledOrUnknown = SimulatorLaunchConfig.parse(arguments: [
            "Looper",
            "--looper-sim-open-switcher=0",
            "--looper-sim-locale=jp",
            "--looper-sim-workbench-grouping=unknown",
        ])
        #expect(allDisabledOrUnknown == nil)
    }

    // MARK: - 3. MobileModels Additions (ManagerInfo, TaskSummary, Collab, Archive, TasksPage)

    @Test("ManagerInfo decodes archived flag and computes front-desk vs back-office roles")
    func managerInfoRolesAndArchivedFlag() throws {
        let json = #"""
        [
          {"id": "manager", "name": "Secretary", "enabled": true, "builtin": true, "routing_mode": "global"},
          {"id": "ios-lead", "name": "iOS Engineer", "enabled": true, "routing_mode": "explicit_only", "archived": false},
          {"id": "legacy-bot", "name": "Legacy Bot", "enabled": true, "routing_mode": "explicit_only", "archived": true},
          {"id": "paused-bot", "name": "Paused Bot", "enabled": false, "routing_mode": "explicit_only"}
        ]
        """#
        let decoded = try JSONDecoder().decode([ManagerInfo].self, from: Data(json.utf8))
        #expect(decoded.count == 4)

        #expect(decoded[0].archived == false)
        #expect(decoded[0].isFrontDeskSecretary == true)
        #expect(decoded[0].isBackOfficeEmployee == false)
        #expect(decoded[0].isActiveForSelection == true)

        #expect(decoded[1].isFrontDeskSecretary == false)
        #expect(decoded[1].isBackOfficeEmployee == true)
        #expect(decoded[1].isActiveForSelection == true)

        #expect(decoded[2].archived == true)
        #expect(decoded[2].isBackOfficeEmployee == true)
        #expect(decoded[2].isActiveForSelection == false)

        #expect(decoded[3].archived == false)
        #expect(decoded[3].enabled == false)
        #expect(decoded[3].isActiveForSelection == false)
    }

    @Test("TaskSummary decodes project_id and computes isArchivable across statuses and cost holds")
    func taskSummaryProjectIdAndArchivability() throws {
        let json = #"""
        {
          "task_id": "task-arch-1",
          "name": "Ship Feature",
          "status": "completed",
          "group": "done",
          "project_id": "proj-mobile",
          "project_name": "Mobile"
        }
        """#
        let decoded = try JSONDecoder().decode(TaskSummary.self, from: Data(json.utf8))
        #expect(decoded.projectId == "proj-mobile")
        #expect(decoded.isArchivable == true)

        let roundTripped = try JSONDecoder().decode(TaskSummary.self, from: JSONEncoder().encode(decoded))
        #expect(roundTripped.projectId == "proj-mobile")

        for status in ["stopped", "draft", "init", "failed", "cancelled", "completed", "COMPLETED"] {
            let t = TaskSummary(taskId: "t-\(status)", name: "T", status: status)
            #expect(t.isArchivable == true)
        }
        for activeStatus in ["running", "queued", "planning", "awaiting_budget"] {
            let t = TaskSummary(taskId: "t-\(activeStatus)", name: "T", status: activeStatus)
            #expect(t.isArchivable == false)
        }
        let costHeldStopped = TaskSummary(taskId: "t-hold", name: "Held", status: "stopped", hasCostHold: true)
        #expect(costHeldStopped.isArchivable == false)
    }

    @Test("EmployeeCollabRequest safely extracts payload.task_ids while ignoring unknown payload fields")
    func employeeCollabRequestDecodingAndRoundTrip() throws {
        let json = #"""
        {
          "collab_id": "col-99",
          "from_manager_id": "manager",
          "to_manager_id": "ios-lead",
          "collab_kind": "handoff",
          "caller_tier": "front_desk",
          "hop_depth": 1,
          "subject": "Implement Workbench grouping",
          "payload": {
            "task_ids": ["task-101", 42, "", "task-102"],
            "extra_nested": {"foo": "bar"},
            "priority": 3
          },
          "effective_capabilities": ["repo.read", "repo.write"],
          "state": "accepted",
          "response_text": "Picked up and started two tasks.",
          "created_at": "2026-12-17T08:00:00Z",
          "updated_at": "2026-12-17T08:05:00Z"
        }
        """#
        let decoded = try JSONDecoder().decode(EmployeeCollabRequest.self, from: Data(json.utf8))
        #expect(decoded.id == "col-99")
        #expect(decoded.fromManagerId == "manager")
        #expect(decoded.toManagerId == "ios-lead")
        #expect(decoded.collabKind == "handoff")
        #expect(decoded.hopDepth == 1)
        #expect(decoded.taskIds == ["task-101", "task-102"])
        #expect(decoded.effectiveCapabilities == ["repo.read", "repo.write"])
        #expect(decoded.state == "accepted")
        #expect(decoded.responseText == "Picked up and started two tasks.")

        let reEncoded = try JSONEncoder().encode(decoded)
        let reDecoded = try JSONDecoder().decode(EmployeeCollabRequest.self, from: reEncoded)
        #expect(reDecoded == decoded)
    }

    // MARK: - 4. DelegationReceiptParser

    @Test("DelegationReceiptParser leaves plain prose untouched")
    func parserIgnoresPlainProse() {
        let content = "Everything is green.\n\nNo delegations or background tasks were triggered."
        let extracted = DelegationReceiptParser.extract(from: content)
        #expect(extracted.prose == content)
        #expect(extracted.capsules.isEmpty)
    }

    @Test("DelegationReceiptParser extracts single and multi-line delegation capsules in order")
    func parserExtractsDelegationLines() throws {
        let content = """
        好的，我已经同步给对应负责同事跟进。

        ⚡ 已转交 iOS 负责人（ios-lead）跟进：完善首页导航（协作单 #col-101）
        ⚡ 已转交 Backend Specialist(backend_eng)跟进: 排查队列积压(协作单 #col_202)
        """
        let extracted = DelegationReceiptParser.extract(from: content)
        #expect(extracted.prose == "好的，我已经同步给对应负责同事跟进。")
        #expect(extracted.capsules.count == 2)

        guard case .delegation(let first) = extracted.capsules[0],
              case .delegation(let second) = extracted.capsules[1] else {
            Issue.record("Expected two delegation capsules")
            return
        }
        #expect(first.targetName == "iOS 负责人")
        #expect(first.managerId == "ios-lead")
        #expect(first.subject == "完善首页导航")
        #expect(first.collabId == "col-101")

        #expect(second.targetName == "Backend Specialist")
        #expect(second.managerId == "backend_eng")
        #expect(second.subject == "排查队列积压")
        #expect(second.collabId == "col_202")
    }

    @Test("DelegationReceiptParser extracts task blocks with inline IDs, explicit ID lines, and separated start questions")
    func parserExtractsTaskCapsulesAndMixedTrailingBlocks() throws {
        let startedContent = """
        已经为你建好任务并启动执行。\r\n\r\n任务已创建并启动：\r\n- 任务：重构移动端工作台（task-wb-42）\r\n- 项目：looper-ios\r\n- 负责人：ios-lead
        """
        let startedResult = DelegationReceiptParser.extract(from: startedContent)
        #expect(startedResult.prose == "已经为你建好任务并启动执行。")
        #expect(startedResult.capsules.count == 1)
        if case .task(let capsule) = startedResult.capsules[0] {
            #expect(capsule.started == true)
            #expect(capsule.title == "重构移动端工作台")
            #expect(capsule.taskId == "task-wb-42")
            #expect(capsule.project == "looper-ios")
            #expect(capsule.details.count == 3)
            #expect(capsule.startQuestion == nil)
        } else {
            Issue.record("Expected started task capsule")
        }

        let readyWithSeparatedQuestion = """
        任务配置如下，请确认。

        任务已创建，还没有开始：
        - 标题：清理历史归档任务
        - 任务 ID：`t-clean-9`
        - 项目：core

        现在开始执行吗？

        ⚡ 已转交 Ops Bot（ops-bot）跟进：同步归档状态（协作单 #col-77）
        """
        let mixedResult = DelegationReceiptParser.extract(from: readyWithSeparatedQuestion)
        #expect(mixedResult.prose == "任务配置如下，请确认。")
        #expect(mixedResult.capsules.count == 2)

        if case .task(let taskCapsule) = mixedResult.capsules[0] {
            #expect(taskCapsule.started == false)
            #expect(taskCapsule.title == "清理历史归档任务")
            #expect(taskCapsule.taskId == "t-clean-9")
            #expect(taskCapsule.project == "core")
            #expect(taskCapsule.startQuestion == "现在开始执行吗？")
        } else {
            Issue.record("Expected task capsule first")
        }

        if case .delegation(let delCapsule) = mixedResult.capsules[1] {
            #expect(delCapsule.collabId == "col-77")
            #expect(delCapsule.managerId == "ops-bot")
        } else {
            Issue.record("Expected delegation capsule second")
        }
    }

    // MARK: - 5. LooperAPIClient New Endpoints

    @Test("LooperAPIClient calls tasks/page, tasks/archive, tasks/unarchive, tasks/archived_list, and employee_collab/list with exact schemas")
    func apiClientNewEndpoints() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            // 1. tasks/page without optional filters -> omits manager_id and project_id
            { request in
                #expect(request.httpMethod == "POST")
                #expect(request.url?.path == "/api/v1/tasks/page")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["limit"] as? Int == 50)
                #expect(body?["manager_id"] == nil)
                #expect(body?["project_id"] == nil)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "tasks": [
                          {
                            "task_id": "t-1",
                            "name": "Build Localization",
                            "status": "completed",
                            "group": "done",
                            "project_id": "proj-1",
                            "project_name": "Looper iOS",
                            "manager_id": "ios-lead"
                          }
                        ],
                        "counts": {"done": 1},
                        "next_before": "2026-12-17T00:00:00Z"
                      }
                    }
                    """#
                )
            },
            // 2. tasks/page with filters
            { request in
                #expect(request.url?.path == "/api/v1/tasks/page")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["limit"] as? Int == 20)
                #expect(body?["manager_id"] as? String == "ios-lead")
                #expect(body?["project_id"] as? String == "proj-1")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"tasks":[],"counts":{},"next_before":null}}"#
                )
            },
            // 3. tasks/archive
            { request in
                #expect(request.url?.path == "/api/v1/tasks/archive")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["task_id"] as? String == "t-1")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"task_id":"t-1","status":"completed","archived":true,"archived_at":"2026-12-17T09:00:00Z"}}"#
                )
            },
            // 4. tasks/unarchive
            { request in
                #expect(request.url?.path == "/api/v1/tasks/unarchive")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["task_id"] as? String == "t-1")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"task_id":"t-1","status":"completed","archived":false}}"#
                )
            },
            // 5. tasks/archived_list
            { request in
                #expect(request.url?.path == "/api/v1/tasks/archived_list")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?.isEmpty == true)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "items": [
                          {
                            "task_id": "t-old",
                            "title": "Old Task",
                            "project_id": "proj-1",
                            "project_name": "Looper iOS",
                            "status": "stopped",
                            "archived_at": "2026-12-16T10:00:00Z"
                          }
                        ],
                        "count": 1
                      }
                    }
                    """#
                )
            },
            // 6. employee_collab/list
            { request in
                #expect(request.url?.path == "/api/v1/employee_collab/list")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["manager_id"] == nil)
                #expect(body?["collab_kind"] as? String == "handoff")
                #expect(body?["limit"] as? Int == 30)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "requests": [
                          {
                            "collab_id": "col-5",
                            "from_manager_id": "manager",
                            "to_manager_id": "ios-lead",
                            "collab_kind": "handoff",
                            "caller_tier": "front_desk",
                            "hop_depth": 1,
                            "subject": "Fix simulator tests",
                            "payload": {"task_ids": ["t-1"]},
                            "effective_capabilities": ["repo.read"],
                            "state": "accepted",
                            "response_text": "On it"
                          }
                        ]
                      }
                    }
                    """#
                )
            },
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: tokenStore, session: mock)

        let page1 = try await client.fetchTasksPage(limit: 50, managerId: nil, projectId: "  ")
        #expect(page1.tasks.count == 1)
        #expect(page1.tasks[0].projectId == "proj-1")
        #expect(page1.counts["done"] == 1)
        #expect(page1.nextBefore == "2026-12-17T00:00:00Z")

        let page2 = try await client.fetchTasksPage(limit: 20, managerId: "ios-lead", projectId: "proj-1")
        #expect(page2.tasks.isEmpty)

        let archived = try await client.archiveTask(taskId: "t-1")
        #expect(archived.archived == true)
        #expect(archived.archivedAt == "2026-12-17T09:00:00Z")

        let unarchived = try await client.unarchiveTask(taskId: "t-1")
        #expect(unarchived.archived == false)
        #expect(unarchived.archivedAt == nil)

        let archivedItems = try await client.listArchivedTasks()
        #expect(archivedItems.count == 1)
        #expect(archivedItems[0].taskId == "t-old")
        #expect(archivedItems[0].projectName == "Looper iOS")

        let collabs = try await client.listEmployeeCollabRequests(managerId: nil, collabKind: "handoff", limit: 30)
        #expect(collabs.count == 1)
        #expect(collabs[0].collabId == "col-5")
        #expect(collabs[0].taskIds == ["t-1"])
    }

    // MARK: - 6. LooperStore Workbench Merge, Archival Rollback, Roles & Navigation

    @Test("LooperStore merges snapshot and tasks.page, excludes archived tasks, and partitions managers by role")
    @MainActor
    func storeWorkbenchMergeAndManagerRoles() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let profileStore = InMemoryServerProfileStore(profiles: [profile], activeId: profile.id)
        let defaults = makeIsolatedDefaults()

        let stub = WorkbenchStubClient(
            bootstrapSnapshot: BootstrapSnapshot(
                serverVersion: "2.25.0",
                eventSeq: "w25:1",
                activeTasks: [
                    TaskSummary(
                        taskId: "t-active",
                        name: "Build iOS Wave 25",
                        status: "running",
                        group: "in_progress",
                        phase: "Testing",
                        hasPR: true,
                        changedFilesCount: 5
                    ),
                ]
            ),
            managers: [
                ManagerInfo(id: "manager", name: "前台总秘", enabled: true, builtin: true, routingMode: "global"),
                ManagerInfo(id: "ios-lead", name: "iOS 专家", enabled: true, routingMode: "explicit_only"),
                ManagerInfo(id: "old-emp", name: "归档员工", enabled: true, routingMode: "explicit_only", archived: true),
                ManagerInfo(id: "off-emp", name: "停用员工", enabled: false, routingMode: "explicit_only"),
            ],
            tasksPage: TasksPageResponse(
                tasks: [
                    TaskSummary(
                        taskId: "t-active",
                        name: "Build iOS Wave 25",
                        status: "running",
                        group: "in_progress",
                        projectName: "Looper Mobile",
                        managerId: "ios-lead",
                        managerName: "iOS 专家",
                        costUsd: 1.2,
                        projectId: "proj-ios"
                    ),
                    TaskSummary(
                        taskId: "t-done",
                        name: "Finish Docs",
                        status: "completed",
                        group: "done",
                        projectName: "Looper Mobile",
                        managerId: "ios-lead",
                        projectId: "proj-ios"
                    ),
                    TaskSummary(
                        taskId: "t-archived",
                        name: "Already Archived",
                        status: "stopped",
                        group: "done",
                        projectName: "Legacy",
                        managerId: "manager",
                        projectId: "proj-legacy"
                    ),
                ],
                counts: ["in_progress": 1, "done": 2]
            ),
            archivedItems: [
                ArchivedTaskItem(taskId: "t-archived", title: "Already Archived", projectId: "proj-legacy", projectName: "Legacy", status: "stopped", archivedAt: "2026-12-16T00:00:00Z"),
            ],
            handoffs: [
                EmployeeCollabRequest(collabId: "col-1", fromManagerId: "manager", toManagerId: "ios-lead", subject: "Ship Wave 25", taskIds: ["t-active"], state: "accepted"),
            ]
        )

        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            userDefaults: defaults,
            clientFactory: { _, _ in stub }
        )

        // Language preference persistence & tx helper
        store.languagePreference = .en
        #expect(store.effectiveLanguageCode == "en")
        #expect(store.isChineseLocale == false)
        #expect(store.tx("前台秘书", "Front-Desk Secretary") == "Front-Desk Secretary")
        #expect(store.activeManagerDisplayName == "Front-Desk Secretary")
        #expect(store.activeRoleBadgeText == "Front-Desk Secretary")

        let reloadedStore = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            userDefaults: defaults,
            clientFactory: { _, _ in stub }
        )
        #expect(reloadedStore.languagePreference == .en)

        await store.refreshBootstrap()
        // Immediately synchronized from snapshot before refreshWorkbenchData.
        #expect(store.workbenchTasks.map(\.taskId) == ["t-active"])

        await store.refreshWorkbenchData()
        #expect(store.archivedTaskIds == Set(["t-archived"]))
        #expect(store.workbenchTasks.map(\.taskId) == ["t-active", "t-done"])

        // Merged task keeps rich fields from BOTH bootstrap (hasPR, changedFilesCount) and tasks.page (projectId, managerId, costUsd).
        let activeMerged = try #require(store.workbenchTasks.first(where: { $0.taskId == "t-active" }))
        #expect(activeMerged.projectId == "proj-ios")
        #expect(activeMerged.projectName == "Looper Mobile")
        #expect(activeMerged.managerId == "ios-lead")
        #expect(activeMerged.hasPR == true)
        #expect(activeMerged.changedFilesCount == 5)
        #expect(activeMerged.costUsd == 1.2)

        // Manager role partitioning and active task count
        #expect(store.frontDeskManagers.map(\.id) == ["manager"])
        #expect(store.activeBackOfficeEmployees.map(\.id) == ["ios-lead"])
        #expect(store.archivedOrDisabledEmployees.map(\.id) == ["old-emp", "off-emp"])
        #expect(store.activeTaskCount(forManagerId: "ios-lead") == 1)
        #expect(store.activeTaskCount(forManagerId: "manager") == 0)
        #expect(store.activeHandoffs.count == 1)
        #expect(store.collabRequestsById["col-1"]?.subject == "Ship Wave 25")

        // Navigation helpers
        await store.openBackOfficeEmployeeChat("ios-lead")
        #expect(store.selectedTab == .managerChat)
        #expect(store.selectedManagerId == "ios-lead")
        #expect(store.isCurrentTargetFrontDeskSecretary == false)
        #expect(store.activeManagerDisplayName == "iOS 专家")
        #expect(store.activeRoleBadgeText == "Digital Employee")

        await store.returnToFrontDeskSecretary()
        #expect(store.selectedManagerId == "manager")
        #expect(store.isCurrentTargetFrontDeskSecretary == true)

        store.jumpToWorkbenchTask("t-active")
        #expect(store.selectedTab == .workbench)
        #expect(store.highlightedTaskId == "t-active")
        store.stopEventStream()
    }

    @Test("LooperStore archiveWorkbenchTask handles optimistic removal, rollback on error, and collab detail fallback")
    @MainActor
    func storeArchiveRollbackAndCollabFallback() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let profileStore = InMemoryServerProfileStore(profiles: [profile], activeId: profile.id)
        let defaults = makeIsolatedDefaults()

        let stub = WorkbenchStubClient(
            bootstrapSnapshot: BootstrapSnapshot(serverVersion: "2.25.0", eventSeq: "w25:2"),
            tasksPage: TasksPageResponse(
                tasks: [
                    TaskSummary(taskId: "t-done-1", name: "Done 1", status: "completed", group: "done"),
                    TaskSummary(taskId: "t-running-1", name: "Running 1", status: "running", group: "in_progress"),
                ]
            ),
            handoffs: [],
            unfilteredFallbackHandoffs: [
                EmployeeCollabRequest(collabId: "col-fallback", fromManagerId: "manager", toManagerId: "qa-lead", subject: "Verify build", state: "open"),
            ]
        )
        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            userDefaults: defaults,
            clientFactory: { _, _ in stub }
        )

        await store.refreshWorkbenchData()
        #expect(store.workbenchTasks.count == 2)

        // Failure -> rolls back archivedTaskIds and workbenchTasks, sets lastErrorMessage.
        stub.archiveError = LooperAPIError.apiError(code: "conflict", message: "task is active", statusCode: 409)
        let failedOk = await store.archiveWorkbenchTask("t-running-1")
        #expect(failedOk == false)
        #expect(store.archivedTaskIds.contains("t-running-1") == false)
        #expect(store.workbenchTasks.contains(where: { $0.taskId == "t-running-1" }) == true)
        #expect(store.lastErrorMessage == "task is active")

        // Success -> removes task from workbenchTasks and adds to archivedTaskIds.
        stub.archiveError = nil
        let succeededOk = await store.archiveWorkbenchTask("t-done-1")
        #expect(succeededOk == true)
        #expect(store.archivedTaskIds.contains("t-done-1") == true)
        #expect(store.workbenchTasks.contains(where: { $0.taskId == "t-done-1" }) == false)
        #expect(store.lastErrorMessage == nil)

        // Collab detail lookup falls back to unfiltered list when manager-filtered list misses the collabId.
        let found = await store.loadCollabRequestDetail(collabId: "col-fallback", managerId: "wrong-mgr")
        #expect(found?.collabId == "col-fallback")
        #expect(store.collabRequestsById["col-fallback"]?.toManagerId == "qa-lead")

        // sendMessage and steerCurrentTurn automatically pass effectiveLanguageCode when language is omitted.
        store.languagePreference = .en
        await store.sendMessage(text: "Check build")
        await store.steerCurrentTurn(text: "Prioritize tests")
        #expect(stub.recordedLanguages == ["en", "en"])
    }
}

/// Deterministic stub client tailored for Wave 25 Workbench & Employee Collab tests.
private final class WorkbenchStubClient: LooperClientProtocol, @unchecked Sendable {
    private let lock = NSLock()
    let bootstrapSnapshot: BootstrapSnapshot
    let managers: [ManagerInfo]
    let tasksPage: TasksPageResponse
    let archivedItems: [ArchivedTaskItem]
    let handoffs: [EmployeeCollabRequest]
    let unfilteredFallbackHandoffs: [EmployeeCollabRequest]
    var archiveError: (any Error)?
    private(set) var recordedLanguages: [String] = []

    init(
        bootstrapSnapshot: BootstrapSnapshot,
        managers: [ManagerInfo] = [],
        tasksPage: TasksPageResponse = TasksPageResponse(),
        archivedItems: [ArchivedTaskItem] = [],
        handoffs: [EmployeeCollabRequest] = [],
        unfilteredFallbackHandoffs: [EmployeeCollabRequest] = []
    ) {
        self.bootstrapSnapshot = bootstrapSnapshot
        self.managers = managers
        self.tasksPage = tasksPage
        self.archivedItems = archivedItems
        self.handoffs = handoffs
        self.unfilteredFallbackHandoffs = unfilteredFallbackHandoffs
    }

    func exchangePairingCode(baseURL: URL, request: PairExchangeRequest) async throws -> PairExchangeResponse {
        PairExchangeResponse(deviceId: "dev-w25", deviceToken: "looper_dev_w25")
    }

    func fetchBootstrap() async throws -> BootstrapSnapshot { bootstrapSnapshot }
    func fetchBootstrap(at baseURL: URL, bearerToken: String) async throws -> BootstrapSnapshot { bootstrapSnapshot }
    func resolveReachableEndpoint(for profile: ServerProfile) async throws -> (url: URL, snapshot: BootstrapSnapshot) {
        (profile.baseURL, bootstrapSnapshot)
    }
    func fetchTaskDetail(taskId: String) async throws -> TaskSummary {
        TaskSummary(taskId: taskId, name: taskId, status: "running")
    }
    func fetchChatHistory(sessionId: String, limit: Int) async throws -> ChatHistoryResponse {
        ChatHistoryResponse(messages: [], hasMore: false, nextBefore: nil)
    }
    func fetchHealth() async throws -> ServerHealthSummary {
        ServerHealthSummary(status: "ok", version: "2.25.0")
    }
    func listManagers() async throws -> [ManagerInfo] { managers }
    func fetchTasksPage(limit: Int, managerId: String?, projectId: String?) async throws -> TasksPageResponse {
        tasksPage
    }
    func listArchivedTasks() async throws -> [ArchivedTaskItem] { archivedItems }
    func archiveTask(taskId: String) async throws -> TaskArchiveResponse {
        if let err = lock.withLock({ archiveError }) {
            throw err
        }
        return TaskArchiveResponse(taskId: taskId, status: "completed", archived: true, archivedAt: "2026-12-17T09:00:00Z")
    }
    func unarchiveTask(taskId: String) async throws -> TaskArchiveResponse {
        TaskArchiveResponse(taskId: taskId, status: "completed", archived: false)
    }
    func listEmployeeCollabRequests(managerId: String?, collabKind: String?, limit: Int) async throws -> [EmployeeCollabRequest] {
        if managerId == nil && !unfilteredFallbackHandoffs.isEmpty {
            return unfilteredFallbackHandoffs
        }
        return handoffs
    }
    func sendManagerMessage(
        text: String,
        sessionId: String?,
        messageId: String?,
        attachments: [ChatAttachmentUpload],
        language: String,
        delivery: String?
    ) async throws -> ChatSendResponse {
        lock.withLock { recordedLanguages.append(language) }
        return ChatSendResponse(correlationId: "corr-w25")
    }
    func streamManagerReply(correlationId: String) -> AsyncThrowingStream<ManagerReplyEvent, any Error> {
        AsyncThrowingStream { continuation in
            continuation.yield(.final(text: "Done", outcome: "ok"))
            continuation.finish()
        }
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
        AsyncThrowingStream { $0.finish() }
    }
}
