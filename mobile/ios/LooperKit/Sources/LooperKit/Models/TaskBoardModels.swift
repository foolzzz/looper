import Foundation

// MARK: - Compact Linear-Style Task Board Column & Counts

/// Linear-style task progress column returned by `POST /api/v1/dashboard/task_board`.
/// Display order pins `needsYou` at the top, followed by `inProgress`, `waiting`, `planned`, and `done`.
public enum TaskBoardColumn: String, Codable, Sendable, Equatable, CaseIterable, Identifiable {
    case needsYou = "needs_you"
    case inProgress = "in_progress"
    case waiting = "waiting"
    case planned = "planned"
    case done = "done"

    public var id: String { rawValue }

    /// Canonical mobile display order: Needs You pinned at top -> In Progress -> Waiting -> Planned -> Done.
    public static let displayOrder: [TaskBoardColumn] = [
        .needsYou,
        .inProgress,
        .waiting,
        .planned,
        .done,
    ]

    public init(from decoder: any Decoder) throws {
        let raw = ((try? decoder.singleValueContainer().decode(String.self)) ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
        self = TaskBoardColumn.from(rawStatus: raw)
    }

    /// Maps either a canonical `board_column` or a legacy task/work-item status string into a `TaskBoardColumn`.
    public static func from(rawStatus: String) -> TaskBoardColumn {
        switch rawStatus.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "needs_you", "waiting_user", "awaiting_budget", "cost_hold":
            return .needsYou
        case "in_progress", "running", "init", "starting", "working", "active":
            return .inProgress
        case "waiting", "paused", "blocked":
            return .waiting
        case "planned", "draft", "pending", "ready":
            return .planned
        case "done", "completed", "failed", "cancelled", "stopped", "archived":
            return .done
        default:
            return .planned
        }
    }
}

/// Per-column item counts returned alongside `POST /api/v1/dashboard/task_board`.
public struct TaskBoardColumnCounts: Codable, Sendable, Equatable {
    public let needsYou: Int
    public let inProgress: Int
    public let waiting: Int
    public let planned: Int
    public let done: Int

    enum CodingKeys: String, CodingKey {
        case needsYou = "needs_you"
        case inProgress = "in_progress"
        case waiting
        case planned
        case done
    }

    public init(
        needsYou: Int = 0,
        inProgress: Int = 0,
        waiting: Int = 0,
        planned: Int = 0,
        done: Int = 0
    ) {
        self.needsYou = needsYou
        self.inProgress = inProgress
        self.waiting = waiting
        self.planned = planned
        self.done = done
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.needsYou = (try? container.decodeIfPresent(Int.self, forKey: .needsYou)) ?? 0
        self.inProgress = (try? container.decodeIfPresent(Int.self, forKey: .inProgress)) ?? 0
        self.waiting = (try? container.decodeIfPresent(Int.self, forKey: .waiting)) ?? 0
        self.planned = (try? container.decodeIfPresent(Int.self, forKey: .planned)) ?? 0
        self.done = (try? container.decodeIfPresent(Int.self, forKey: .done)) ?? 0
    }

    public func count(for column: TaskBoardColumn) -> Int {
        switch column {
        case .needsYou: return needsYou
        case .inProgress: return inProgress
        case .waiting: return waiting
        case .planned: return planned
        case .done: return done
        }
    }

    public static func from(items: [TaskBoardItem]) -> TaskBoardColumnCounts {
        var needsYou = 0
        var inProgress = 0
        var waiting = 0
        var planned = 0
        var done = 0
        for item in items {
            switch item.column {
            case .needsYou: needsYou += 1
            case .inProgress: inProgress += 1
            case .waiting: waiting += 1
            case .planned: planned += 1
            case .done: done += 1
            }
        }
        return TaskBoardColumnCounts(
            needsYou: needsYou,
            inProgress: inProgress,
            waiting: waiting,
            planned: planned,
            done: done
        )
    }
}

// MARK: - Task Board Item Sub-Models

/// Active Worker micro-status shown inline on a task board card.
public struct TaskBoardActiveWorker: Identifiable, Codable, Sendable, Equatable {
    public var id: String { dispatchId.isEmpty ? "\(role)-\(label)" : dispatchId }

    public let dispatchId: String
    public let role: String
    public let label: String
    public let state: String
    public let toolName: String?
    public let argsSummary: String?
    public let elapsedSeconds: Double?

    enum CodingKeys: String, CodingKey {
        case dispatchId = "dispatch_id"
        case role
        case roleKind = "role_kind"
        case roleKey = "role_key"
        case seatKey = "seat_key"
        case label
        case title
        case state
        case toolName = "tool_name"
        case argsSummary = "args_summary"
        case elapsedSeconds = "elapsed_seconds"
    }

    public init(
        dispatchId: String = "",
        role: String = "worker",
        label: String = "",
        state: String = "working",
        toolName: String? = nil,
        argsSummary: String? = nil,
        elapsedSeconds: Double? = nil
    ) {
        self.dispatchId = dispatchId
        self.role = role
        self.label = label
        self.state = state
        self.toolName = toolName
        self.argsSummary = argsSummary
        self.elapsedSeconds = elapsedSeconds
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        func firstNonEmpty(_ values: String?...) -> String? {
            for value in values {
                if let trimmed = value?.trimmingCharacters(in: .whitespacesAndNewlines), !trimmed.isEmpty {
                    return trimmed
                }
            }
            return nil
        }

        self.dispatchId = (try? container.decodeIfPresent(String.self, forKey: .dispatchId)) ?? ""
        let explicitRole = try? container.decodeIfPresent(String.self, forKey: .role)
        let roleKey = try? container.decodeIfPresent(String.self, forKey: .roleKey)
        let roleKind = try? container.decodeIfPresent(String.self, forKey: .roleKind)
        let seatKey = try? container.decodeIfPresent(String.self, forKey: .seatKey)
        let explicitLabel = try? container.decodeIfPresent(String.self, forKey: .label)
        let title = try? container.decodeIfPresent(String.self, forKey: .title)

        let resolvedRole = firstNonEmpty(explicitRole, roleKey, seatKey, roleKind) ?? "worker"
        self.role = resolvedRole
        self.label = firstNonEmpty(explicitLabel, title, roleKey, seatKey, explicitRole, roleKind) ?? resolvedRole
        self.state = (try? container.decodeIfPresent(String.self, forKey: .state)) ?? "working"
        self.toolName = try? container.decodeIfPresent(String.self, forKey: .toolName)
        self.argsSummary = try? container.decodeIfPresent(String.self, forKey: .argsSummary)
        self.elapsedSeconds = try? container.decodeIfPresent(Double.self, forKey: .elapsedSeconds)
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(dispatchId, forKey: .dispatchId)
        try container.encode(role, forKey: .role)
        try container.encode(label, forKey: .label)
        try container.encode(state, forKey: .state)
        try container.encodeIfPresent(toolName, forKey: .toolName)
        try container.encodeIfPresent(argsSummary, forKey: .argsSummary)
        try container.encodeIfPresent(elapsedSeconds, forKey: .elapsedSeconds)
    }

    /// Preferred display name for a single active seat on a task board card.
    public var displayName: String {
        let trimmedLabel = label.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmedLabel.isEmpty { return trimmedLabel }
        let trimmedRole = role.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmedRole.isEmpty { return trimmedRole }
        return dispatchId.isEmpty ? "worker" : dispatchId
    }

    /// Compact micro-status line such as `rg_search · 14s` or `working`.
    public var microStatusText: String {
        var parts: [String] = []
        if let tool = toolName?.trimmingCharacters(in: .whitespacesAndNewlines), !tool.isEmpty {
            parts.append(tool)
        } else if !state.isEmpty {
            parts.append(state)
        }
        if let summary = argsSummary?.trimmingCharacters(in: .whitespacesAndNewlines), !summary.isEmpty {
            parts.append(String(summary.prefix(36)))
        }
        if let elapsed = elapsedSeconds, elapsed >= 1 {
            let secs = Int(elapsed.rounded())
            if secs < 60 {
                parts.append("\(secs)s")
            } else {
                parts.append("\(secs / 60)m\(secs % 60)s")
            }
        }
        return parts.joined(separator: " · ")
    }
}

/// Compact Pull Request & CI status badge attached to a task board card.
public struct TaskBoardPRStatus: Codable, Sendable, Equatable {
    public let number: Int?
    public let title: String?
    public let state: String
    public let ciStatus: String?
    public let url: String?

    enum CodingKeys: String, CodingKey {
        case number
        case title
        case state
        case ciStatus = "ci_status"
        case checksStatus = "checks_status"
        case url
    }

    public init(
        number: Int? = nil,
        title: String? = nil,
        state: String = "open",
        ciStatus: String? = nil,
        url: String? = nil
    ) {
        self.number = number
        self.title = title
        self.state = state
        self.ciStatus = ciStatus
        self.url = url
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.number = try? container.decodeIfPresent(Int.self, forKey: .number)
        self.title = try? container.decodeIfPresent(String.self, forKey: .title)
        self.state = (try? container.decodeIfPresent(String.self, forKey: .state)) ?? "open"
        self.ciStatus = (try? container.decodeIfPresent(String.self, forKey: .ciStatus))
            ?? (try? container.decodeIfPresent(String.self, forKey: .checksStatus))
        self.url = try? container.decodeIfPresent(String.self, forKey: .url)
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encodeIfPresent(number, forKey: .number)
        try container.encodeIfPresent(title, forKey: .title)
        try container.encode(state, forKey: .state)
        try container.encodeIfPresent(ciStatus, forKey: .ciStatus)
        try container.encodeIfPresent(url, forKey: .url)
    }
}

/// Selectable 1-tap option for an inline `Needs You` decision on a task board card.
public struct TaskBoardNeedsYouOption: Identifiable, Codable, Sendable, Equatable {
    public var id: String { key }

    public let key: String
    public let label: String
    public let description: String?
    public let isRecommended: Bool

    enum CodingKeys: String, CodingKey {
        case key
        case id
        case label
        case description
        case isRecommended = "is_recommended"
        case recommended
    }

    public init(
        key: String,
        label: String,
        description: String? = nil,
        isRecommended: Bool = false
    ) {
        self.key = key
        self.label = label
        self.description = description
        self.isRecommended = isRecommended
    }

    public init(from decoder: any Decoder) throws {
        if let single = try? decoder.singleValueContainer(),
           let rawString = try? single.decode(String.self) {
            self.key = rawString
            self.label = rawString
            self.description = nil
            self.isRecommended = false
            return
        }
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let decodedKey = (try? container.decodeIfPresent(String.self, forKey: .key))
            ?? (try? container.decodeIfPresent(String.self, forKey: .id))
            ?? ""
        self.key = decodedKey
        self.label = (try? container.decodeIfPresent(String.self, forKey: .label)) ?? decodedKey
        self.description = try? container.decodeIfPresent(String.self, forKey: .description)
        self.isRecommended = (try? container.decodeIfPresent(Bool.self, forKey: .isRecommended))
            ?? (try? container.decodeIfPresent(Bool.self, forKey: .recommended))
            ?? false
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(key, forKey: .key)
        try container.encode(label, forKey: .label)
        try container.encodeIfPresent(description, forKey: .description)
        try container.encode(isRecommended, forKey: .isRecommended)
    }
}

/// Inline `Needs You` decision payload enabling 1-tap approval/resolution from the board or task sheet.
public struct TaskBoardNeedsYouAction: Codable, Sendable, Equatable {
    public let itemId: String
    public let askId: String
    public let question: String
    public let options: [TaskBoardNeedsYouOption]
    public let recommendedIndex: Int?
    public let expectedVersion: Int?
    public let multiSelect: Bool
    public let allowFreeText: Bool
    public let source: String?

    enum CodingKeys: String, CodingKey {
        case itemId = "item_id"
        case askId = "ask_id"
        case question
        case options
        case asks
        case recommendedIndex = "recommended_index"
        case expectedVersion = "expected_version"
        case version
        case multiSelect = "multi_select"
        case allowFreeText = "allow_free_text"
        case source
    }

    private struct NestedAskDTO: Decodable {
        let id: String?
        let askId: String?
        let question: String?
        let text: String?
        let title: String?
        let options: [TaskBoardNeedsYouOption]?
        let recommendedIndex: Int?
        let multiSelect: Bool?
        let allowFreeText: Bool?

        enum CodingKeys: String, CodingKey {
            case id
            case askId = "ask_id"
            case question
            case text
            case title
            case options
            case recommendedIndex = "recommended_index"
            case multiSelect = "multi_select"
            case allowFreeText = "allow_free_text"
        }
    }

    public init(
        itemId: String,
        askId: String = "ask-1",
        question: String = "",
        options: [TaskBoardNeedsYouOption] = [],
        recommendedIndex: Int? = nil,
        expectedVersion: Int? = nil,
        multiSelect: Bool = false,
        allowFreeText: Bool = true,
        source: String? = nil
    ) {
        self.itemId = itemId
        self.askId = askId
        self.question = question
        self.options = options
        self.recommendedIndex = recommendedIndex
        self.expectedVersion = expectedVersion
        self.multiSelect = multiSelect
        self.allowFreeText = allowFreeText
        self.source = source
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.itemId = (try? container.decodeIfPresent(String.self, forKey: .itemId)) ?? ""
        self.source = try? container.decodeIfPresent(String.self, forKey: .source)

        // Decode nested question object if `question` is an object with nested options,
        // or plain string when `question` is a top-level string.
        let nestedQuestionObj = try? container.decodeIfPresent(NestedAskDTO.self, forKey: .question)
        let topLevelQuestionStr = try? container.decodeIfPresent(String.self, forKey: .question)
        let nestedAsks = (try? container.decodeIfPresent([NestedAskDTO].self, forKey: .asks)) ?? []
        let firstAsk = nestedAsks.first

        let topLevelAskId: String? = (try? container.decodeIfPresent(String.self, forKey: .askId)) ?? nil
        let askIdCandidates: [String?] = [
            topLevelAskId,
            nestedQuestionObj?.id,
            nestedQuestionObj?.askId,
            firstAsk?.id,
            firstAsk?.askId,
        ]
        let resolvedAskId: String = askIdCandidates
            .compactMap { $0?.trimmingCharacters(in: .whitespacesAndNewlines) }
            .first(where: { !$0.isEmpty }) ?? "ask-1"
        self.askId = resolvedAskId

        let questionCandidates: [String?] = [
            topLevelQuestionStr,
            nestedQuestionObj?.question,
            nestedQuestionObj?.text,
            nestedQuestionObj?.title,
            firstAsk?.question,
            firstAsk?.text,
        ]
        self.question = questionCandidates.compactMap { $0 }.first(where: { !$0.isEmpty }) ?? ""

        let topLevelOptions = (try? container.decodeIfPresent([TaskBoardNeedsYouOption].self, forKey: .options)) ?? []
        let questionOptions = nestedQuestionObj?.options ?? []
        let askOptions = firstAsk?.options ?? []
        let rawOptions: [TaskBoardNeedsYouOption]
        if !topLevelOptions.isEmpty {
            rawOptions = topLevelOptions
        } else if !questionOptions.isEmpty {
            rawOptions = questionOptions
        } else {
            rawOptions = askOptions
        }

        let topRecIdx: Int? = (try? container.decodeIfPresent(Int.self, forKey: .recommendedIndex)) ?? nil
        let recIdx: Int? = topRecIdx ?? nestedQuestionObj?.recommendedIndex ?? firstAsk?.recommendedIndex
        self.recommendedIndex = recIdx
        if let recIdx, rawOptions.indices.contains(recIdx), !rawOptions[recIdx].isRecommended {
            self.options = rawOptions.enumerated().map { idx, opt in
                TaskBoardNeedsYouOption(
                    key: opt.key,
                    label: opt.label,
                    description: opt.description,
                    isRecommended: opt.isRecommended || idx == recIdx
                )
            }
        } else {
            self.options = rawOptions
        }

        let explicitVersion: Int? = (try? container.decodeIfPresent(Int.self, forKey: .expectedVersion)) ?? nil
        let fallbackVersion: Int? = (try? container.decodeIfPresent(Int.self, forKey: .version)) ?? nil
        self.expectedVersion = explicitVersion ?? fallbackVersion

        let topMultiSelect: Bool? = (try? container.decodeIfPresent(Bool.self, forKey: .multiSelect)) ?? nil
        self.multiSelect = topMultiSelect ?? nestedQuestionObj?.multiSelect ?? firstAsk?.multiSelect ?? false

        let topAllowFreeText: Bool? = (try? container.decodeIfPresent(Bool.self, forKey: .allowFreeText)) ?? nil
        self.allowFreeText = topAllowFreeText ?? nestedQuestionObj?.allowFreeText ?? firstAsk?.allowFreeText ?? true
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(itemId, forKey: .itemId)
        try container.encode(askId, forKey: .askId)
        try container.encode(question, forKey: .question)
        try container.encode(options, forKey: .options)
        try container.encodeIfPresent(recommendedIndex, forKey: .recommendedIndex)
        try container.encodeIfPresent(expectedVersion, forKey: .expectedVersion)
        try container.encode(multiSelect, forKey: .multiSelect)
        try container.encode(allowFreeText, forKey: .allowFreeText)
        try container.encodeIfPresent(source, forKey: .source)
    }

    /// True when this action can be resolved directly via 1-tap option buttons on a Work Item.
    public var canSubmitOneTap: Bool {
        !itemId.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && source != "user_gate"
            && !options.isEmpty
    }

    /// Returns the recommended option, preferring explicit `isRecommended` or `recommendedIndex`.
    public var recommendedOption: TaskBoardNeedsYouOption? {
        if let explicit = options.first(where: \.isRecommended) {
            return explicit
        }
        if let idx = recommendedIndex, options.indices.contains(idx) {
            return options[idx]
        }
        return nil
    }
}

// MARK: - Unified Task Board Item & Response

/// Unified card returned by `POST /api/v1/dashboard/task_board` (or synthesized via fallback on server < 2.20.1).
public struct TaskBoardItem: Identifiable, Codable, Sendable, Equatable {
    public var id: String {
        if let cardId, !cardId.isEmpty { return cardId }
        if !taskId.isEmpty { return taskId }
        if let workItemId, !workItemId.isEmpty { return "work_item:\(workItemId)" }
        return title
    }

    /// True when this card is linked to a concrete task with a non-empty `taskId`.
    public var hasTask: Bool {
        !taskId.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    /// True when this card represents a standalone Work Item without an associated task.
    public var isStandaloneWorkItem: Bool {
        !hasTask && !(workItemId?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ?? true)
    }

    public let cardId: String?
    public let taskId: String
    public let workItemId: String?
    public let title: String
    public let status: String
    public let column: TaskBoardColumn
    public let projectTag: String?
    public let botTag: String?
    public let managerId: String?
    public let activeWorkers: [TaskBoardActiveWorker]
    public let prStatus: TaskBoardPRStatus?
    public let diffChangedFiles: Int
    public let openCommentCount: Int
    public let openCommentFiles: Int
    public let needsYou: TaskBoardNeedsYouAction?
    public let elapsedSeconds: Double?
    public let costUsd: Double?
    public let latestProgress: String?
    public let updatedAt: String?

    enum CodingKeys: String, CodingKey {
        case cardId = "card_id"
        case taskId = "task_id"
        case workItemId = "work_item_id"
        case title
        case name
        case status
        case taskStatus = "task_status"
        case workItemStatus = "work_item_status"
        case column = "board_column"
        case columnAlt = "column"
        case projectTag = "project_tag"
        case projectName = "project_name"
        case botTag = "bot_tag"
        case botId = "bot_id"
        case managerId = "manager_id"
        case activeWorkers = "active_workers"
        case prStatus = "pr_status"
        case diffChangedFiles = "diff_changed_files"
        case openCommentCount = "open_comment_count"
        case openCommentFiles = "open_comment_files"
        case needsYou = "needs_you"
        case elapsedSeconds = "elapsed_seconds"
        case costUsd = "cost_usd"
        case latestProgress = "latest_progress"
        case summary
        case updatedAt = "updated_at"
    }

    public init(
        cardId: String? = nil,
        taskId: String,
        workItemId: String? = nil,
        title: String,
        status: String = "running",
        column: TaskBoardColumn? = nil,
        projectTag: String? = nil,
        botTag: String? = nil,
        managerId: String? = nil,
        activeWorkers: [TaskBoardActiveWorker] = [],
        prStatus: TaskBoardPRStatus? = nil,
        diffChangedFiles: Int = 0,
        openCommentCount: Int = 0,
        openCommentFiles: Int = 0,
        needsYou: TaskBoardNeedsYouAction? = nil,
        elapsedSeconds: Double? = nil,
        costUsd: Double? = nil,
        latestProgress: String? = nil,
        updatedAt: String? = nil
    ) {
        self.cardId = cardId
        self.taskId = taskId
        self.workItemId = workItemId
        self.title = title
        self.status = status
        if let column {
            self.column = column
        } else if needsYou != nil {
            self.column = .needsYou
        } else if !activeWorkers.isEmpty {
            self.column = .inProgress
        } else {
            self.column = TaskBoardColumn.from(rawStatus: status)
        }
        self.projectTag = projectTag
        self.botTag = botTag
        self.managerId = managerId
        self.activeWorkers = activeWorkers
        self.prStatus = prStatus
        self.diffChangedFiles = max(0, diffChangedFiles)
        self.openCommentCount = max(0, openCommentCount)
        self.openCommentFiles = max(0, openCommentFiles)
        self.needsYou = needsYou
        self.elapsedSeconds = elapsedSeconds
        self.costUsd = costUsd
        self.latestProgress = latestProgress
        self.updatedAt = updatedAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.cardId = try? container.decodeIfPresent(String.self, forKey: .cardId)
        let decodedTaskId = (try? container.decodeIfPresent(String.self, forKey: .taskId)) ?? ""
        self.taskId = decodedTaskId
        self.workItemId = try? container.decodeIfPresent(String.self, forKey: .workItemId)
        self.title = (try? container.decodeIfPresent(String.self, forKey: .title))
            ?? (try? container.decodeIfPresent(String.self, forKey: .name))
            ?? (decodedTaskId.isEmpty ? (self.workItemId ?? "") : decodedTaskId)
        let explicitStatus: String? = (try? container.decodeIfPresent(String.self, forKey: .status)) ?? nil
        let taskStatusVal: String? = (try? container.decodeIfPresent(String.self, forKey: .taskStatus)) ?? nil
        let workItemStatusVal: String? = (try? container.decodeIfPresent(String.self, forKey: .workItemStatus)) ?? nil
        let decodedStatus = explicitStatus ?? taskStatusVal ?? workItemStatusVal ?? "planned"
        self.status = decodedStatus
        let decodedNeedsYou = try? container.decodeIfPresent(TaskBoardNeedsYouAction.self, forKey: .needsYou)
        self.needsYou = decodedNeedsYou
        let decodedWorkers = (try? container.decodeIfPresent([TaskBoardActiveWorker].self, forKey: .activeWorkers)) ?? []
        self.activeWorkers = decodedWorkers
        if let explicitCol = (try? container.decodeIfPresent(TaskBoardColumn.self, forKey: .column))
            ?? (try? container.decodeIfPresent(TaskBoardColumn.self, forKey: .columnAlt)) {
            self.column = explicitCol
        } else if decodedNeedsYou != nil {
            self.column = .needsYou
        } else if !decodedWorkers.isEmpty {
            self.column = .inProgress
        } else {
            self.column = TaskBoardColumn.from(rawStatus: decodedStatus)
        }
        self.projectTag = (try? container.decodeIfPresent(String.self, forKey: .projectTag))
            ?? (try? container.decodeIfPresent(String.self, forKey: .projectName))
        self.botTag = try? container.decodeIfPresent(String.self, forKey: .botTag)
        let decodedManagerId: String? = (try? container.decodeIfPresent(String.self, forKey: .managerId)) ?? nil
        let decodedBotId: String? = (try? container.decodeIfPresent(String.self, forKey: .botId)) ?? nil
        self.managerId = decodedManagerId ?? decodedBotId ?? self.botTag
        self.prStatus = try? container.decodeIfPresent(TaskBoardPRStatus.self, forKey: .prStatus)
        self.diffChangedFiles = max(0, (try? container.decodeIfPresent(Int.self, forKey: .diffChangedFiles)) ?? 0)
        self.openCommentCount = max(0, (try? container.decodeIfPresent(Int.self, forKey: .openCommentCount)) ?? 0)
        self.openCommentFiles = max(0, (try? container.decodeIfPresent(Int.self, forKey: .openCommentFiles)) ?? 0)
        self.elapsedSeconds = try? container.decodeIfPresent(Double.self, forKey: .elapsedSeconds)
        self.costUsd = try? container.decodeIfPresent(Double.self, forKey: .costUsd)
        let explicitProgress = try? container.decodeIfPresent(String.self, forKey: .latestProgress)
        if let explicitProgress, !explicitProgress.isEmpty {
            self.latestProgress = explicitProgress
        } else {
            let summaryText = try? container.decodeIfPresent(String.self, forKey: .summary)
            self.latestProgress = (summaryText?.isEmpty == false) ? summaryText : nil
        }
        self.updatedAt = try? container.decodeIfPresent(String.self, forKey: .updatedAt)
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encodeIfPresent(cardId, forKey: .cardId)
        try container.encode(taskId, forKey: .taskId)
        try container.encodeIfPresent(workItemId, forKey: .workItemId)
        try container.encode(title, forKey: .title)
        try container.encode(status, forKey: .status)
        try container.encode(column, forKey: .column)
        try container.encodeIfPresent(projectTag, forKey: .projectTag)
        try container.encodeIfPresent(botTag, forKey: .botTag)
        try container.encodeIfPresent(managerId, forKey: .managerId)
        try container.encode(activeWorkers, forKey: .activeWorkers)
        try container.encodeIfPresent(prStatus, forKey: .prStatus)
        try container.encode(diffChangedFiles, forKey: .diffChangedFiles)
        try container.encode(openCommentCount, forKey: .openCommentCount)
        try container.encode(openCommentFiles, forKey: .openCommentFiles)
        try container.encodeIfPresent(needsYou, forKey: .needsYou)
        try container.encodeIfPresent(elapsedSeconds, forKey: .elapsedSeconds)
        try container.encodeIfPresent(costUsd, forKey: .costUsd)
        try container.encodeIfPresent(latestProgress, forKey: .latestProgress)
        try container.encodeIfPresent(updatedAt, forKey: .updatedAt)
    }

    /// Converts this board card into a `TaskSummary` so tapping opens the unified `TaskWorkspaceDetailView`.
    public func toTaskSummary() -> TaskSummary {
        TaskSummary(
            taskId: taskId,
            name: title,
            status: status,
            group: column.rawValue,
            projectName: projectTag,
            managerId: managerId ?? botTag,
            managerName: botTag,
            latestProgress: latestProgress,
            costUsd: costUsd,
            updatedAt: updatedAt
        )
    }

    /// Returns a copy with `column` and `needsYou` updated (used for optimistic 1-tap resolution).
    public func resolvingNeedsYou(nextColumn: TaskBoardColumn = .inProgress) -> TaskBoardItem {
        TaskBoardItem(
            cardId: cardId,
            taskId: taskId,
            workItemId: workItemId,
            title: title,
            status: nextColumn == .inProgress ? "running" : status,
            column: nextColumn,
            projectTag: projectTag,
            botTag: botTag,
            managerId: managerId,
            activeWorkers: activeWorkers,
            prStatus: prStatus,
            diffChangedFiles: diffChangedFiles,
            openCommentCount: openCommentCount,
            openCommentFiles: openCommentFiles,
            needsYou: nil,
            elapsedSeconds: elapsedSeconds,
            costUsd: costUsd,
            latestProgress: latestProgress,
            updatedAt: updatedAt
        )
    }
}

/// Response wrapper for `POST /api/v1/dashboard/task_board`.
/// When connected to a server older than `2.20.1` (`404` / `501`), `supported` is `false`.
public struct TaskBoardResponse: Codable, Sendable, Equatable {
    public let columns: TaskBoardColumnCounts
    public let items: [TaskBoardItem]
    public let supported: Bool

    enum CodingKeys: String, CodingKey {
        case columns
        case items
    }

    public init(
        columns: TaskBoardColumnCounts? = nil,
        items: [TaskBoardItem] = [],
        supported: Bool = true
    ) {
        self.items = items
        self.columns = columns ?? TaskBoardColumnCounts.from(items: items)
        self.supported = supported
    }

    public static func unsupported() -> TaskBoardResponse {
        TaskBoardResponse(columns: TaskBoardColumnCounts(), items: [], supported: false)
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let decodedItems = (try? container.decodeIfPresent([TaskBoardItem].self, forKey: .items)) ?? []
        self.items = decodedItems
        self.columns = (try? container.decodeIfPresent(TaskBoardColumnCounts.self, forKey: .columns))
            ?? TaskBoardColumnCounts.from(items: decodedItems)
        self.supported = true
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(columns, forKey: .columns)
        try container.encode(items, forKey: .items)
    }
}

// MARK: - SSE Event: `dashboard.task_board.updated`

/// Real-time SSE payload for `dashboard.task_board.updated`.
public struct TaskBoardUpdatedEvent: Codable, Sendable, Equatable {
    public let type: String
    public let taskId: String
    public let prevColumn: TaskBoardColumn?
    public let nextColumn: TaskBoardColumn?
    public let needsYouCount: Int?
    public let activeWorkerCount: Int?
    public let ts: String?

    enum CodingKeys: String, CodingKey {
        case type
        case taskId = "task_id"
        case prevColumn = "prev_column"
        case nextColumn = "next_column"
        case needsYouCount = "needs_you_count"
        case activeWorkerCount = "active_worker_count"
        case ts
    }

    public init(
        type: String = "dashboard.task_board.updated",
        taskId: String = "",
        prevColumn: TaskBoardColumn? = nil,
        nextColumn: TaskBoardColumn? = nil,
        needsYouCount: Int? = nil,
        activeWorkerCount: Int? = nil,
        ts: String? = nil
    ) {
        self.type = type
        self.taskId = taskId
        self.prevColumn = prevColumn
        self.nextColumn = nextColumn
        self.needsYouCount = needsYouCount
        self.activeWorkerCount = activeWorkerCount
        self.ts = ts
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.type = (try? container.decodeIfPresent(String.self, forKey: .type)) ?? "dashboard.task_board.updated"
        self.taskId = (try? container.decodeIfPresent(String.self, forKey: .taskId)) ?? ""
        self.prevColumn = try? container.decodeIfPresent(TaskBoardColumn.self, forKey: .prevColumn)
        self.nextColumn = try? container.decodeIfPresent(TaskBoardColumn.self, forKey: .nextColumn)
        self.needsYouCount = try? container.decodeIfPresent(Int.self, forKey: .needsYouCount)
        self.activeWorkerCount = try? container.decodeIfPresent(Int.self, forKey: .activeWorkerCount)
        self.ts = try? container.decodeIfPresent(String.self, forKey: .ts)
    }
}

// MARK: - Quick Mid-Turn Steer / Queue Receipt

/// Delivery mode for mobile Quick Mid-Turn Steer on active workers.
public enum MidTurnSteerDeliveryMode: String, Codable, Sendable, Equatable, CaseIterable {
    case steer
    case queued

    /// Wire value sent to `/api/v1/live_workers/send` (`"steer"` vs `"queue"`).
    public var wireDeliveryValue: String {
        switch self {
        case .steer: return "steer"
        case .queued: return "queue"
        }
    }

    public init(fromWire raw: String) {
        switch raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "steer", "steered", "woken", "soft_preempted", "dispatched_idle", "resumed", "interrupt", "interrupted", "immediate":
            self = .steer
        default:
            self = .queued
        }
    }
}

/// Receipt returned when steering or queuing a mid-turn instruction to a running worker.
public struct MidTurnSteerReceipt: Codable, Sendable, Equatable {
    public let taskId: String
    public let dispatchId: String
    public let deliveryMode: MidTurnSteerDeliveryMode
    public let rawDeliveryMode: String
    public let fallbackReason: String?
    public let interruptStatus: String
    public let messageId: Int?

    public init(
        taskId: String,
        dispatchId: String,
        deliveryMode: MidTurnSteerDeliveryMode,
        rawDeliveryMode: String? = nil,
        fallbackReason: String? = nil,
        interruptStatus: String = "none",
        messageId: Int? = nil
    ) {
        self.taskId = taskId
        self.dispatchId = dispatchId
        self.deliveryMode = deliveryMode
        let cleanedRaw = rawDeliveryMode?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        self.rawDeliveryMode = cleanedRaw.isEmpty ? deliveryMode.rawValue : cleanedRaw
        let cleanedReason = fallbackReason?.trimmingCharacters(in: .whitespacesAndNewlines)
        self.fallbackReason = (cleanedReason?.isEmpty == false) ? cleanedReason : nil
        self.interruptStatus = interruptStatus
        self.messageId = messageId
    }

    public var wasSteered: Bool {
        let normalized = rawDeliveryMode.lowercased()
        return normalized == "steer" || normalized == "steered"
    }

    public var wasWokenOrResumed: Bool {
        let normalized = rawDeliveryMode.lowercased()
        return normalized == "woken" || normalized == "dispatched_idle" || normalized == "resumed"
    }

    public var wasPreempted: Bool {
        let normalized = rawDeliveryMode.lowercased()
        return normalized == "soft_preempted" || normalized == "interrupt" || normalized == "interrupted" || normalized == "immediate"
    }

    public var isMixed: Bool {
        rawDeliveryMode.lowercased() == "mixed"
    }
}

// MARK: - Read-Only Magpie Trace Summary (`/api/v1/llm_traces/*`, RFC 0003)

/// Single span in `POST /api/v1/llm_traces/waterfall`.
public struct LLMTraceWaterfallSpan: Identifiable, Codable, Sendable, Equatable {
    public var id: Int { requestId }

    public let requestId: Int
    public let turnIndex: Int
    public let startedAt: String?
    public let offsetMs: Int
    public let durationMs: Int
    public let ttfbMs: Int?
    public let model: String
    public let outcome: String
    public let hasError: Bool
    public let toolNames: [String]
    public let inputTokens: Int
    public let outputTokens: Int
    public let cacheReadTokens: Int
    public let cacheWriteTokens: Int
    public let cacheMiss: Bool
    public let costUsd: Double?

    enum CodingKeys: String, CodingKey {
        case requestId = "request_id"
        case turnIndex = "turn_index"
        case startedAt = "started_at"
        case offsetMs = "offset_ms"
        case durationMs = "duration_ms"
        case ttfbMs = "ttfb_ms"
        case model
        case outcome
        case hasError = "has_error"
        case toolNames = "tool_names"
        case inputTokens = "input_tokens"
        case outputTokens = "output_tokens"
        case cacheReadTokens = "cache_read_tokens"
        case cacheWriteTokens = "cache_write_tokens"
        case cacheMiss = "cache_miss"
        case costUsd = "cost_usd"
    }

    public init(
        requestId: Int,
        turnIndex: Int = 0,
        startedAt: String? = nil,
        offsetMs: Int = 0,
        durationMs: Int = 0,
        ttfbMs: Int? = nil,
        model: String = "",
        outcome: String = "ok",
        hasError: Bool = false,
        toolNames: [String] = [],
        inputTokens: Int = 0,
        outputTokens: Int = 0,
        cacheReadTokens: Int = 0,
        cacheWriteTokens: Int = 0,
        cacheMiss: Bool = false,
        costUsd: Double? = nil
    ) {
        self.requestId = requestId
        self.turnIndex = turnIndex
        self.startedAt = startedAt
        self.offsetMs = offsetMs
        self.durationMs = durationMs
        self.ttfbMs = ttfbMs
        self.model = model
        self.outcome = outcome
        self.hasError = hasError
        self.toolNames = toolNames
        self.inputTokens = inputTokens
        self.outputTokens = outputTokens
        self.cacheReadTokens = cacheReadTokens
        self.cacheWriteTokens = cacheWriteTokens
        self.cacheMiss = cacheMiss
        self.costUsd = costUsd
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.requestId = (try? container.decodeIfPresent(Int.self, forKey: .requestId)) ?? 0
        self.turnIndex = (try? container.decodeIfPresent(Int.self, forKey: .turnIndex)) ?? 0
        self.startedAt = try? container.decodeIfPresent(String.self, forKey: .startedAt)
        self.offsetMs = (try? container.decodeIfPresent(Int.self, forKey: .offsetMs)) ?? 0
        self.durationMs = (try? container.decodeIfPresent(Int.self, forKey: .durationMs)) ?? 0
        self.ttfbMs = try? container.decodeIfPresent(Int.self, forKey: .ttfbMs)
        self.model = (try? container.decodeIfPresent(String.self, forKey: .model)) ?? ""
        self.outcome = (try? container.decodeIfPresent(String.self, forKey: .outcome)) ?? "ok"
        self.hasError = (try? container.decodeIfPresent(Bool.self, forKey: .hasError)) ?? false
        self.toolNames = (try? container.decodeIfPresent([String].self, forKey: .toolNames)) ?? []
        self.inputTokens = (try? container.decodeIfPresent(Int.self, forKey: .inputTokens)) ?? 0
        self.outputTokens = (try? container.decodeIfPresent(Int.self, forKey: .outputTokens)) ?? 0
        self.cacheReadTokens = (try? container.decodeIfPresent(Int.self, forKey: .cacheReadTokens)) ?? 0
        self.cacheWriteTokens = (try? container.decodeIfPresent(Int.self, forKey: .cacheWriteTokens)) ?? 0
        self.cacheMiss = (try? container.decodeIfPresent(Bool.self, forKey: .cacheMiss)) ?? false
        self.costUsd = try? container.decodeIfPresent(Double.self, forKey: .costUsd)
    }
}

/// Agent lane in `POST /api/v1/llm_traces/waterfall`.
public struct LLMTraceWaterfallLane: Identifiable, Codable, Sendable, Equatable {
    public var id: String { agentId.isEmpty ? label : agentId }

    public let agentId: String
    public let role: String
    public let label: String
    public let parentAgentId: String?
    public let spans: [LLMTraceWaterfallSpan]

    enum CodingKeys: String, CodingKey {
        case agentId = "agent_id"
        case role
        case label
        case parentAgentId = "parent_agent_id"
        case spans
    }

    public init(
        agentId: String = "",
        role: String = "worker",
        label: String = "",
        parentAgentId: String? = nil,
        spans: [LLMTraceWaterfallSpan] = []
    ) {
        self.agentId = agentId
        self.role = role
        self.label = label
        self.parentAgentId = parentAgentId
        self.spans = spans
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.agentId = (try? container.decodeIfPresent(String.self, forKey: .agentId)) ?? ""
        self.role = (try? container.decodeIfPresent(String.self, forKey: .role)) ?? "worker"
        self.label = (try? container.decodeIfPresent(String.self, forKey: .label)) ?? self.role
        self.parentAgentId = try? container.decodeIfPresent(String.self, forKey: .parentAgentId)
        self.spans = (try? container.decodeIfPresent([LLMTraceWaterfallSpan].self, forKey: .spans)) ?? []
    }
}

/// Deduplication statistics returned by `POST /api/v1/llm_traces/waterfall`.
public struct LLMTraceDedupStats: Codable, Sendable, Equatable {
    public let logicalBytes: Int
    public let compressedBytes: Int
    public let savingRatio: Double

    enum CodingKeys: String, CodingKey {
        case logicalBytes = "logical_bytes"
        case compressedBytes = "compressed_bytes"
        case savingRatio = "saving_ratio"
    }

    public init(logicalBytes: Int = 0, compressedBytes: Int = 0, savingRatio: Double = 0) {
        self.logicalBytes = logicalBytes
        self.compressedBytes = compressedBytes
        self.savingRatio = savingRatio
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.logicalBytes = (try? container.decodeIfPresent(Int.self, forKey: .logicalBytes)) ?? 0
        self.compressedBytes = (try? container.decodeIfPresent(Int.self, forKey: .compressedBytes)) ?? 0
        self.savingRatio = (try? container.decodeIfPresent(Double.self, forKey: .savingRatio)) ?? 0
    }
}

/// Response from `POST /api/v1/llm_traces/waterfall`.
public struct LLMTraceWaterfallResponse: Codable, Sendable, Equatable {
    public let taskId: String
    public let totalDurationMs: Int
    public let lanes: [LLMTraceWaterfallLane]
    public let dedupStats: LLMTraceDedupStats?

    enum CodingKeys: String, CodingKey {
        case taskId = "task_id"
        case totalDurationMs = "total_duration_ms"
        case lanes
        case dedupStats = "dedup_stats"
    }

    public init(
        taskId: String = "",
        totalDurationMs: Int = 0,
        lanes: [LLMTraceWaterfallLane] = [],
        dedupStats: LLMTraceDedupStats? = nil
    ) {
        self.taskId = taskId
        self.totalDurationMs = totalDurationMs
        self.lanes = lanes
        self.dedupStats = dedupStats
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.taskId = (try? container.decodeIfPresent(String.self, forKey: .taskId)) ?? ""
        self.totalDurationMs = (try? container.decodeIfPresent(Int.self, forKey: .totalDurationMs)) ?? 0
        self.lanes = (try? container.decodeIfPresent([LLMTraceWaterfallLane].self, forKey: .lanes)) ?? []
        self.dedupStats = try? container.decodeIfPresent(LLMTraceDedupStats.self, forKey: .dedupStats)
    }
}

/// Lightweight parser for `POST /api/v1/llm_traces/request_detail` to extract sanitized system prompt preview.
public struct LLMTraceRequestDetailPreview: Decodable, Sendable, Equatable {
    public let systemPromptPreview: String?
    public let cacheHitRatio: Double?
    public let bodySanitized: Bool

    private struct RequestEnvelope: Decodable {
        let request: RequestBody?
        let systemBlocks: [SSEJSONValue]?
        let cache: CacheBox?
        let bodySanitized: Bool?

        enum CodingKeys: String, CodingKey {
            case request
            case systemBlocks = "system_blocks"
            case cache
            case bodySanitized = "body_sanitized"
        }
    }

    private struct RequestBody: Decodable {
        let systemBlocks: [SSEJSONValue]?
        let cache: CacheBox?
        let bodySanitized: Bool?

        enum CodingKeys: String, CodingKey {
            case systemBlocks = "system_blocks"
            case cache
            case bodySanitized = "body_sanitized"
        }
    }

    private struct CacheBox: Decodable {
        let hitRatio: Double?

        enum CodingKeys: String, CodingKey {
            case hitRatio = "hit_ratio"
        }
    }

    public init(
        systemPromptPreview: String? = nil,
        cacheHitRatio: Double? = nil,
        bodySanitized: Bool = true
    ) {
        self.systemPromptPreview = systemPromptPreview
        self.cacheHitRatio = cacheHitRatio
        self.bodySanitized = bodySanitized
    }

    public init(from decoder: any Decoder) throws {
        let env = try RequestEnvelope(from: decoder)
        let blocks = env.request?.systemBlocks ?? env.systemBlocks ?? []
        self.cacheHitRatio = env.request?.cache?.hitRatio ?? env.cache?.hitRatio
        self.bodySanitized = env.request?.bodySanitized ?? env.bodySanitized ?? true
        let extracted = Self.extractSystemPreview(from: blocks)
        self.systemPromptPreview = extracted.isEmpty ? nil : extracted
    }

    private static func extractSystemPreview(from blocks: [SSEJSONValue]) -> String {
        var snippets: [String] = []
        for block in blocks {
            switch block {
            case .string(let text):
                let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
                if !trimmed.isEmpty { snippets.append(trimmed) }
            case .object(let dict):
                if case .string(let text) = dict["text"] ?? dict["content"] ?? .null {
                    let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
                    if !trimmed.isEmpty { snippets.append(trimmed) }
                }
            default:
                break
            }
            if snippets.joined(separator: "\n").count >= 320 {
                break
            }
        }
        let combined = snippets.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
        if combined.count <= 320 {
            return combined
        }
        return String(combined.prefix(320)) + "…"
    }
}

/// Read-only Magpie trace summary card snapshot rendered inside `TaskWorkspaceDetailView`.
public struct LLMTraceSummarySnapshot: Codable, Sendable, Equatable {
    public let taskId: String
    public let turnCount: Int
    public let errorTurnCount: Int
    public let cacheHitRatio: Double
    public let totalInputTokens: Int
    public let totalOutputTokens: Int
    public let totalCacheReadTokens: Int
    public let totalCacheWriteTokens: Int
    public let totalCostUsd: Double?
    public let dedupSavingRatio: Double?
    public let latestModel: String?
    public let latestSystemPromptPreview: String?
    public let latestRequestId: Int?
    public let lanesCount: Int

    public init(
        taskId: String,
        turnCount: Int = 0,
        errorTurnCount: Int = 0,
        cacheHitRatio: Double = 0,
        totalInputTokens: Int = 0,
        totalOutputTokens: Int = 0,
        totalCacheReadTokens: Int = 0,
        totalCacheWriteTokens: Int = 0,
        totalCostUsd: Double? = nil,
        dedupSavingRatio: Double? = nil,
        latestModel: String? = nil,
        latestSystemPromptPreview: String? = nil,
        latestRequestId: Int? = nil,
        lanesCount: Int = 0
    ) {
        self.taskId = taskId
        self.turnCount = turnCount
        self.errorTurnCount = errorTurnCount
        self.cacheHitRatio = min(max(cacheHitRatio, 0), 1)
        self.totalInputTokens = totalInputTokens
        self.totalOutputTokens = totalOutputTokens
        self.totalCacheReadTokens = totalCacheReadTokens
        self.totalCacheWriteTokens = totalCacheWriteTokens
        self.totalCostUsd = totalCostUsd
        self.dedupSavingRatio = dedupSavingRatio
        self.latestModel = latestModel
        self.latestSystemPromptPreview = latestSystemPromptPreview
        self.latestRequestId = latestRequestId
        self.lanesCount = lanesCount
    }

    public var totalTokens: Int {
        totalInputTokens + totalOutputTokens + totalCacheReadTokens + totalCacheWriteTokens
    }

    /// Builds a summary snapshot from a `LLMTraceWaterfallResponse` and optional latest request detail preview.
    public static func from(
        waterfall: LLMTraceWaterfallResponse,
        latestPreview: LLMTraceRequestDetailPreview? = nil,
        fallbackTaskId: String = ""
    ) -> LLMTraceSummarySnapshot {
        let allSpans = waterfall.lanes.flatMap(\.spans)
        let turnCount = allSpans.count
        let errorTurnCount = allSpans.filter(\.hasError).count
        let inputTokens = allSpans.reduce(0) { $0 + $1.inputTokens }
        let outputTokens = allSpans.reduce(0) { $0 + $1.outputTokens }
        let cacheRead = allSpans.reduce(0) { $0 + $1.cacheReadTokens }
        let cacheWrite = allSpans.reduce(0) { $0 + $1.cacheWriteTokens }

        let cacheDenominator = inputTokens + cacheRead + cacheWrite
        let computedHitRatio: Double
        if cacheDenominator > 0 {
            computedHitRatio = Double(cacheRead) / Double(cacheDenominator)
        } else if let previewRatio = latestPreview?.cacheHitRatio {
            computedHitRatio = previewRatio
        } else {
            computedHitRatio = 0
        }

        let costs = allSpans.compactMap(\.costUsd)
        let totalCost: Double? = costs.isEmpty ? nil : costs.reduce(0, +)
        let latestSpan = allSpans.max { lhs, rhs in
            if lhs.requestId != rhs.requestId { return lhs.requestId < rhs.requestId }
            return lhs.turnIndex < rhs.turnIndex
        }

        return LLMTraceSummarySnapshot(
            taskId: waterfall.taskId.isEmpty ? fallbackTaskId : waterfall.taskId,
            turnCount: turnCount,
            errorTurnCount: errorTurnCount,
            cacheHitRatio: computedHitRatio,
            totalInputTokens: inputTokens,
            totalOutputTokens: outputTokens,
            totalCacheReadTokens: cacheRead,
            totalCacheWriteTokens: cacheWrite,
            totalCostUsd: totalCost,
            dedupSavingRatio: waterfall.dedupStats?.savingRatio,
            latestModel: latestSpan?.model.isEmpty == false ? latestSpan?.model : nil,
            latestSystemPromptPreview: latestPreview?.systemPromptPreview,
            latestRequestId: latestSpan?.requestId,
            lanesCount: waterfall.lanes.count
        )
    }
}
