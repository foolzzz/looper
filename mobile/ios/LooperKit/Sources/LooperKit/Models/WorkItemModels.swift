import Foundation

// MARK: - Work Item Status & Priority

/// Typed status for a unified Work Item (`/api/v1/work_items/*`).
public enum WorkItemStatus: String, Codable, Sendable, Equatable, CaseIterable {
    case planned
    case inProgress = "in_progress"
    case waiting
    case needsYou = "needs_you"
    case done
    case cancelled
    case unknown

    public init(from decoder: any Decoder) throws {
        let raw = (try? decoder.singleValueContainer().decode(String.self)) ?? ""
        self = WorkItemStatus(rawValue: raw) ?? .unknown
    }

    public var isTerminal: Bool {
        self == .done || self == .cancelled
    }
}

/// Priority level for a unified Work Item.
public enum WorkItemPriority: String, Codable, Sendable, Equatable, CaseIterable {
    case low
    case normal
    case high
    case urgent
    case unknown

    public init(from decoder: any Decoder) throws {
        let raw = (try? decoder.singleValueContainer().decode(String.self)) ?? ""
        self = WorkItemPriority(rawValue: raw) ?? .unknown
    }
}

// MARK: - Needs You Ask & Answer Models

/// A selectable option presented inside a human-readable `Needs You` decision card.
public struct WorkItemAskOption: Identifiable, Codable, Sendable, Equatable {
    public var id: String { key }

    public let key: String
    public let label: String
    public let description: String?

    enum CodingKeys: String, CodingKey {
        case key
        case label
        case description
    }

    public init(
        key: String,
        label: String,
        description: String? = nil
    ) {
        self.key = key
        self.label = label
        self.description = description
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.key = (try? container.decodeIfPresent(String.self, forKey: .key)) ?? ""
        self.label = (try? container.decodeIfPresent(String.self, forKey: .label)) ?? self.key
        self.description = try? container.decodeIfPresent(String.self, forKey: .description)
    }
}

/// A structured question inside `WorkItem.asks`.
public struct WorkItemAsk: Identifiable, Codable, Sendable, Equatable {
    public let id: String
    public let question: String
    public let options: [WorkItemAskOption]
    public let recommendedIndex: Int?
    public let multiSelect: Bool
    public let allowFreeText: Bool

    enum CodingKeys: String, CodingKey {
        case id
        case question
        case options
        case recommendedIndex = "recommended_index"
        case multiSelect = "multi_select"
        case allowFreeText = "allow_free_text"
    }

    public init(
        id: String,
        question: String,
        options: [WorkItemAskOption] = [],
        recommendedIndex: Int? = nil,
        multiSelect: Bool = false,
        allowFreeText: Bool = true
    ) {
        self.id = id
        self.question = question
        self.options = options
        self.recommendedIndex = recommendedIndex
        self.multiSelect = multiSelect
        self.allowFreeText = allowFreeText
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.id = (try? container.decodeIfPresent(String.self, forKey: .id)) ?? ""
        self.question = (try? container.decodeIfPresent(String.self, forKey: .question)) ?? ""
        self.options = (try? container.decodeIfPresent([WorkItemAskOption].self, forKey: .options)) ?? []
        self.recommendedIndex = try? container.decodeIfPresent(Int.self, forKey: .recommendedIndex)
        self.multiSelect = (try? container.decodeIfPresent(Bool.self, forKey: .multiSelect)) ?? false
        self.allowFreeText = (try? container.decodeIfPresent(Bool.self, forKey: .allowFreeText)) ?? true
    }

    /// Returns the recommended option if `recommendedIndex` points to a valid element in `options`.
    public var recommendedOption: WorkItemAskOption? {
        guard let index = recommendedIndex, options.indices.contains(index) else { return nil }
        return options[index]
    }
}

/// Answer entry submitted via `POST /api/v1/work_items/answer` or read back from `WorkItem.answers`.
public struct WorkItemAnswer: Codable, Sendable, Equatable {
    public let askId: String
    public let selected: [String]
    public let freeText: String?

    enum CodingKeys: String, CodingKey {
        case askId = "ask_id"
        case selected
        case freeText = "free_text"
    }

    public init(
        askId: String,
        selected: [String] = [],
        freeText: String? = nil
    ) {
        self.askId = askId
        self.selected = selected
        self.freeText = freeText
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.askId = (try? container.decodeIfPresent(String.self, forKey: .askId)) ?? ""
        if let array = try? container.decode([String].self, forKey: .selected) {
            self.selected = array
        } else if let single = try? container.decode(String.self, forKey: .selected) {
            let trimmed = single.trimmingCharacters(in: .whitespacesAndNewlines)
            self.selected = trimmed.isEmpty ? [] : [trimmed]
        } else {
            self.selected = []
        }
        self.freeText = try? container.decodeIfPresent(String.self, forKey: .freeText)
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(askId, forKey: .askId)
        try container.encode(selected, forKey: .selected)
        if let freeText = freeText?.trimmingCharacters(in: .whitespacesAndNewlines), !freeText.isEmpty {
            try container.encode(freeText, forKey: .freeText)
        }
    }
}

// MARK: - Conflict Payload

/// Structured HTTP 409 conflict details returned by `/api/v1/work_items/*` write endpoints
/// when optimistic locking (`expected_version`) or state-machine guards reject a mutation.
public struct WorkItemConflict: Codable, Sendable, Equatable {
    public let reason: String
    public let currentVersion: Int?
    public let currentStatus: String?
    public let message: String

    enum CodingKeys: String, CodingKey {
        case reason
        case currentVersion = "current_version"
        case currentStatus = "state"
        case message
    }

    public init(
        reason: String = "conflict",
        currentVersion: Int? = nil,
        currentStatus: String? = nil,
        message: String = ""
    ) {
        self.reason = reason
        self.currentVersion = currentVersion
        self.currentStatus = currentStatus
        self.message = message
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.reason = (try? container.decodeIfPresent(String.self, forKey: .reason)) ?? "conflict"
        self.currentVersion = try? container.decodeIfPresent(Int.self, forKey: .currentVersion)
        self.currentStatus = try? container.decodeIfPresent(String.self, forKey: .currentStatus)
        self.message = (try? container.decodeIfPresent(String.self, forKey: .message)) ?? ""
    }
}

// MARK: - Work Item, Event & Link Models

/// Unified Work Item ledger record returned by `/api/v1/work_items/*`.
public struct WorkItem: Identifiable, Codable, Sendable, Equatable {
    public var id: String { itemId }

    public let itemId: String
    public let title: String
    public let summary: String
    public let status: String
    public let priority: String
    public let managerId: String
    public let projectId: String?
    public let sessionKey: String?
    public let workerDispatchId: String?
    public let sourceKind: String?
    public let sourceRef: String?
    public let asks: [WorkItemAsk]
    public let answers: [WorkItemAnswer]
    public let needsYouSince: String?
    public let wakeSourceKind: String?
    public let wakeSourceId: String?
    public let wakeAt: String?
    public let wakeReason: String
    public let wakeFiredAt: String?
    public let version: Int
    public let createdBy: String
    public let createdAt: String?
    public let updatedAt: String?
    public let closedAt: String?

    enum CodingKeys: String, CodingKey {
        case itemId = "item_id"
        case title
        case summary
        case status
        case priority
        case managerId = "manager_id"
        case projectId = "project_id"
        case sessionKey = "session_key"
        case workerDispatchId = "worker_dispatch_id"
        case sourceKind = "source_kind"
        case sourceRef = "source_ref"
        case asks
        case answers
        case needsYouSince = "needs_you_since"
        case wakeSourceKind = "wake_source_kind"
        case wakeSourceId = "wake_source_id"
        case wakeAt = "wake_at"
        case wakeReason = "wake_reason"
        case wakeFiredAt = "wake_fired_at"
        case version
        case createdBy = "created_by"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
        case closedAt = "closed_at"
    }

    public var parsedStatus: WorkItemStatus {
        WorkItemStatus(rawValue: status) ?? .unknown
    }

    public var parsedPriority: WorkItemPriority {
        WorkItemPriority(rawValue: priority) ?? .unknown
    }

    public init(
        itemId: String,
        title: String,
        summary: String = "",
        status: String = "planned",
        priority: String = "normal",
        managerId: String = "manager",
        projectId: String? = nil,
        sessionKey: String? = nil,
        workerDispatchId: String? = nil,
        sourceKind: String? = nil,
        sourceRef: String? = nil,
        asks: [WorkItemAsk] = [],
        answers: [WorkItemAnswer] = [],
        needsYouSince: String? = nil,
        wakeSourceKind: String? = nil,
        wakeSourceId: String? = nil,
        wakeAt: String? = nil,
        wakeReason: String = "",
        wakeFiredAt: String? = nil,
        version: Int = 1,
        createdBy: String = "system",
        createdAt: String? = nil,
        updatedAt: String? = nil,
        closedAt: String? = nil
    ) {
        self.itemId = itemId
        self.title = title
        self.summary = summary
        self.status = status
        self.priority = priority
        self.managerId = managerId
        self.projectId = projectId
        self.sessionKey = sessionKey
        self.workerDispatchId = workerDispatchId
        self.sourceKind = sourceKind
        self.sourceRef = sourceRef
        self.asks = asks
        self.answers = answers
        self.needsYouSince = needsYouSince
        self.wakeSourceKind = wakeSourceKind
        self.wakeSourceId = wakeSourceId
        self.wakeAt = wakeAt
        self.wakeReason = wakeReason
        self.wakeFiredAt = wakeFiredAt
        self.version = version
        self.createdBy = createdBy
        self.createdAt = createdAt
        self.updatedAt = updatedAt
        self.closedAt = closedAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.itemId = (try? container.decodeIfPresent(String.self, forKey: .itemId)) ?? ""
        self.title = (try? container.decodeIfPresent(String.self, forKey: .title)) ?? ""
        self.summary = (try? container.decodeIfPresent(String.self, forKey: .summary)) ?? ""
        self.status = (try? container.decodeIfPresent(String.self, forKey: .status)) ?? "planned"
        self.priority = (try? container.decodeIfPresent(String.self, forKey: .priority)) ?? "normal"
        self.managerId = (try? container.decodeIfPresent(String.self, forKey: .managerId)) ?? "manager"
        self.projectId = try? container.decodeIfPresent(String.self, forKey: .projectId)
        self.sessionKey = try? container.decodeIfPresent(String.self, forKey: .sessionKey)
        self.workerDispatchId = try? container.decodeIfPresent(String.self, forKey: .workerDispatchId)
        self.sourceKind = try? container.decodeIfPresent(String.self, forKey: .sourceKind)
        self.sourceRef = try? container.decodeIfPresent(String.self, forKey: .sourceRef)
        self.asks = (try? container.decodeIfPresent([WorkItemAsk].self, forKey: .asks)) ?? []
        self.answers = (try? container.decodeIfPresent([WorkItemAnswer].self, forKey: .answers)) ?? []
        self.needsYouSince = try? container.decodeIfPresent(String.self, forKey: .needsYouSince)
        self.wakeSourceKind = try? container.decodeIfPresent(String.self, forKey: .wakeSourceKind)
        self.wakeSourceId = try? container.decodeIfPresent(String.self, forKey: .wakeSourceId)
        self.wakeAt = try? container.decodeIfPresent(String.self, forKey: .wakeAt)
        self.wakeReason = (try? container.decodeIfPresent(String.self, forKey: .wakeReason)) ?? ""
        self.wakeFiredAt = try? container.decodeIfPresent(String.self, forKey: .wakeFiredAt)
        self.version = (try? container.decodeIfPresent(Int.self, forKey: .version)) ?? 1
        self.createdBy = (try? container.decodeIfPresent(String.self, forKey: .createdBy)) ?? "system"
        self.createdAt = try? container.decodeIfPresent(String.self, forKey: .createdAt)
        self.updatedAt = try? container.decodeIfPresent(String.self, forKey: .updatedAt)
        self.closedAt = try? container.decodeIfPresent(String.self, forKey: .closedAt)
    }
}

/// Immutable audit event attached to a Work Item (`work_item_events`).
public struct WorkItemEvent: Identifiable, Codable, Sendable, Equatable {
    public var id: Int { eventId }

    public let eventId: Int
    public let itemId: String
    public let eventType: String
    public let actorKind: String
    public let actorId: String
    public let via: String
    public let fromStatus: String?
    public let toStatus: String?
    public let payload: [String: SSEJSONValue]
    public let createdAt: String?

    enum CodingKeys: String, CodingKey {
        case eventId = "event_id"
        case itemId = "item_id"
        case eventType = "event_type"
        case actorKind = "actor_kind"
        case actorId = "actor_id"
        case via
        case fromStatus = "from_status"
        case toStatus = "to_status"
        case payload
        case createdAt = "created_at"
    }

    public init(
        eventId: Int = 0,
        itemId: String = "",
        eventType: String = "",
        actorKind: String = "system",
        actorId: String = "",
        via: String = "api",
        fromStatus: String? = nil,
        toStatus: String? = nil,
        payload: [String: SSEJSONValue] = [:],
        createdAt: String? = nil
    ) {
        self.eventId = eventId
        self.itemId = itemId
        self.eventType = eventType
        self.actorKind = actorKind
        self.actorId = actorId
        self.via = via
        self.fromStatus = fromStatus
        self.toStatus = toStatus
        self.payload = payload
        self.createdAt = createdAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.eventId = (try? container.decodeIfPresent(Int.self, forKey: .eventId)) ?? 0
        self.itemId = (try? container.decodeIfPresent(String.self, forKey: .itemId)) ?? ""
        self.eventType = (try? container.decodeIfPresent(String.self, forKey: .eventType)) ?? ""
        self.actorKind = (try? container.decodeIfPresent(String.self, forKey: .actorKind)) ?? "system"
        self.actorId = (try? container.decodeIfPresent(String.self, forKey: .actorId)) ?? ""
        self.via = (try? container.decodeIfPresent(String.self, forKey: .via)) ?? "api"
        self.fromStatus = try? container.decodeIfPresent(String.self, forKey: .fromStatus)
        self.toStatus = try? container.decodeIfPresent(String.self, forKey: .toStatus)
        self.payload = (try? container.decodeIfPresent([String: SSEJSONValue].self, forKey: .payload)) ?? [:]
        self.createdAt = try? container.decodeIfPresent(String.self, forKey: .createdAt)
    }
}

/// Polymorphic link attached to a Work Item (`work_item_links`).
public struct WorkItemLink: Identifiable, Codable, Sendable, Equatable {
    public var id: Int { linkId }

    public let linkId: Int
    public let itemId: String
    public let targetKind: String
    public let targetRef: String
    public let relation: String
    public let metadata: [String: SSEJSONValue]
    public let createdAt: String?

    enum CodingKeys: String, CodingKey {
        case linkId = "link_id"
        case itemId = "item_id"
        case targetKind = "target_kind"
        case targetRef = "target_ref"
        case relation
        case metadata
        case createdAt = "created_at"
    }

    public init(
        linkId: Int = 0,
        itemId: String = "",
        targetKind: String = "",
        targetRef: String = "",
        relation: String = "related",
        metadata: [String: SSEJSONValue] = [:],
        createdAt: String? = nil
    ) {
        self.linkId = linkId
        self.itemId = itemId
        self.targetKind = targetKind
        self.targetRef = targetRef
        self.relation = relation
        self.metadata = metadata
        self.createdAt = createdAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.linkId = (try? container.decodeIfPresent(Int.self, forKey: .linkId)) ?? 0
        self.itemId = (try? container.decodeIfPresent(String.self, forKey: .itemId)) ?? ""
        self.targetKind = (try? container.decodeIfPresent(String.self, forKey: .targetKind)) ?? ""
        self.targetRef = (try? container.decodeIfPresent(String.self, forKey: .targetRef)) ?? ""
        self.relation = (try? container.decodeIfPresent(String.self, forKey: .relation)) ?? "related"
        self.metadata = (try? container.decodeIfPresent([String: SSEJSONValue].self, forKey: .metadata)) ?? [:]
        self.createdAt = try? container.decodeIfPresent(String.self, forKey: .createdAt)
    }
}

// MARK: - Work Items Request & Response Wrappers

/// Result of `POST /api/v1/work_items/list`.
/// When connected to an older Looper server (404) or when feature is disabled (403), `supported` is `false`.
public struct WorkItemsListResult: Codable, Sendable, Equatable {
    public let items: [WorkItem]
    public let total: Int
    public let nextCursor: String?
    public let supported: Bool

    enum CodingKeys: String, CodingKey {
        case items
        case total
        case nextCursor = "next_cursor"
    }

    public init(
        items: [WorkItem] = [],
        total: Int? = nil,
        nextCursor: String? = nil,
        supported: Bool = true
    ) {
        self.items = items
        self.total = total ?? items.count
        self.nextCursor = nextCursor
        self.supported = supported
    }

    public static func unsupported() -> WorkItemsListResult {
        WorkItemsListResult(items: [], total: 0, nextCursor: nil, supported: false)
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let decodedItems = (try? container.decodeIfPresent([WorkItem].self, forKey: .items)) ?? []
        self.items = decodedItems
        self.total = (try? container.decodeIfPresent(Int.self, forKey: .total)) ?? decodedItems.count
        self.nextCursor = try? container.decodeIfPresent(String.self, forKey: .nextCursor)
        self.supported = true
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(items, forKey: .items)
        try container.encode(total, forKey: .total)
        try container.encodeIfPresent(nextCursor, forKey: .nextCursor)
    }
}

/// Result of `POST /api/v1/work_items/get`.
public struct WorkItemGetResult: Codable, Sendable, Equatable {
    public let item: WorkItem?
    public let events: [WorkItemEvent]
    public let links: [WorkItemLink]
    public let supported: Bool

    enum CodingKeys: String, CodingKey {
        case item
        case events
        case links
    }

    public init(
        item: WorkItem? = nil,
        events: [WorkItemEvent] = [],
        links: [WorkItemLink] = [],
        supported: Bool = true
    ) {
        self.item = item
        self.events = events
        self.links = links
        self.supported = supported
    }

    public static func unsupported() -> WorkItemGetResult {
        WorkItemGetResult(item: nil, events: [], links: [], supported: false)
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.item = try? container.decodeIfPresent(WorkItem.self, forKey: .item)
        self.events = (try? container.decodeIfPresent([WorkItemEvent].self, forKey: .events)) ?? []
        self.links = (try? container.decodeIfPresent([WorkItemLink].self, forKey: .links)) ?? []
        self.supported = true
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encodeIfPresent(item, forKey: .item)
        try container.encode(events, forKey: .events)
        try container.encode(links, forKey: .links)
    }
}

/// Request body for `POST /api/v1/work_items/answer`.
public struct WorkItemAnswerRequest: Codable, Sendable, Equatable {
    public let itemId: String
    public let answers: [WorkItemAnswer]
    public let expectedVersion: Int?
    public let nextStatus: String?
    public let via: String

    enum CodingKeys: String, CodingKey {
        case itemId = "item_id"
        case answers
        case expectedVersion = "expected_version"
        case nextStatus = "next_status"
        case via
    }

    public init(
        itemId: String,
        answers: [WorkItemAnswer],
        expectedVersion: Int? = nil,
        nextStatus: String? = nil,
        via: String = "ios"
    ) {
        self.itemId = itemId
        self.answers = answers
        self.expectedVersion = expectedVersion
        self.nextStatus = nextStatus
        self.via = via
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(itemId.trimmingCharacters(in: .whitespacesAndNewlines), forKey: .itemId)
        try container.encode(answers, forKey: .answers)
        if let expectedVersion {
            try container.encode(expectedVersion, forKey: .expectedVersion)
        }
        if let nextStatus = nextStatus?.trimmingCharacters(in: .whitespacesAndNewlines), !nextStatus.isEmpty {
            try container.encode(nextStatus, forKey: .nextStatus)
        }
        try container.encode(via.isEmpty ? "ios" : via, forKey: .via)
    }
}

/// Result of `POST /api/v1/work_items/answer`.
public struct WorkItemAnswerResult: Codable, Sendable, Equatable {
    public let item: WorkItem
    public let event: WorkItemEvent?
    public let woke: Bool

    enum CodingKeys: String, CodingKey {
        case item
        case event
        case woke
    }

    public init(item: WorkItem, event: WorkItemEvent? = nil, woke: Bool = false) {
        self.item = item
        self.event = event
        self.woke = woke
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.item = try container.decode(WorkItem.self, forKey: .item)
        self.event = try? container.decodeIfPresent(WorkItemEvent.self, forKey: .event)
        self.woke = (try? container.decodeIfPresent(Bool.self, forKey: .woke)) ?? false
    }
}

/// Result of `POST /api/v1/work_items/done` or `POST /api/v1/work_items/cancel`.
public struct WorkItemMutationResult: Codable, Sendable, Equatable {
    public let item: WorkItem
    public let event: WorkItemEvent?

    enum CodingKeys: String, CodingKey {
        case item
        case event
    }

    public init(item: WorkItem, event: WorkItemEvent? = nil) {
        self.item = item
        self.event = event
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.item = try container.decode(WorkItem.self, forKey: .item)
        self.event = try? container.decodeIfPresent(WorkItemEvent.self, forKey: .event)
    }
}

// MARK: - Automations Read-Only Summary (`/api/v1/automations/list`)

/// Summary record for an event-driven, cron, one-shot, or `watch_pr` automation.
public struct AutomationSummary: Identifiable, Codable, Sendable, Equatable {
    public var id: String { automationId }

    public let automationId: String
    public let name: String
    public let kind: String
    public let enabled: Bool
    public let managerId: String
    public let projectId: String?
    public let cron: String?
    public let timezone: String
    public let eventSource: String?
    public let precheckCommand: String?
    public let once: Bool
    public let deadlineAt: String?
    public let entityRef: String?
    public let maxFixAttempts: Int
    public let fixAttemptsUsed: Int
    public let ownerGate: Bool
    public let nextFireAt: String?
    public let lastFiredAt: String?
    public let createdAt: String?
    public let updatedAt: String?

    enum CodingKeys: String, CodingKey {
        case automationId = "automation_id"
        case name
        case kind
        case enabled
        case managerId = "manager_id"
        case projectId = "project_id"
        case cron
        case timezone
        case eventSource = "event_source"
        case precheckCommand = "precheck_command"
        case once
        case deadlineAt = "deadline_at"
        case entityRef = "entity_ref"
        case maxFixAttempts = "max_fix_attempts"
        case fixAttemptsUsed = "fix_attempts_used"
        case ownerGate = "owner_gate"
        case nextFireAt = "next_fire_at"
        case lastFiredAt = "last_fired_at"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
    }

    public init(
        automationId: String,
        name: String,
        kind: String = "event",
        enabled: Bool = true,
        managerId: String = "manager",
        projectId: String? = nil,
        cron: String? = nil,
        timezone: String = "UTC",
        eventSource: String? = nil,
        precheckCommand: String? = nil,
        once: Bool = false,
        deadlineAt: String? = nil,
        entityRef: String? = nil,
        maxFixAttempts: Int = 2,
        fixAttemptsUsed: Int = 0,
        ownerGate: Bool = true,
        nextFireAt: String? = nil,
        lastFiredAt: String? = nil,
        createdAt: String? = nil,
        updatedAt: String? = nil
    ) {
        self.automationId = automationId
        self.name = name
        self.kind = kind
        self.enabled = enabled
        self.managerId = managerId
        self.projectId = projectId
        self.cron = cron
        self.timezone = timezone
        self.eventSource = eventSource
        self.precheckCommand = precheckCommand
        self.once = once
        self.deadlineAt = deadlineAt
        self.entityRef = entityRef
        self.maxFixAttempts = maxFixAttempts
        self.fixAttemptsUsed = fixAttemptsUsed
        self.ownerGate = ownerGate
        self.nextFireAt = nextFireAt
        self.lastFiredAt = lastFiredAt
        self.createdAt = createdAt
        self.updatedAt = updatedAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.automationId = (try? container.decodeIfPresent(String.self, forKey: .automationId)) ?? ""
        self.name = (try? container.decodeIfPresent(String.self, forKey: .name)) ?? ""
        self.kind = (try? container.decodeIfPresent(String.self, forKey: .kind)) ?? "event"
        self.enabled = (try? container.decodeIfPresent(Bool.self, forKey: .enabled)) ?? true
        self.managerId = (try? container.decodeIfPresent(String.self, forKey: .managerId)) ?? "manager"
        self.projectId = try? container.decodeIfPresent(String.self, forKey: .projectId)
        self.cron = try? container.decodeIfPresent(String.self, forKey: .cron)
        self.timezone = (try? container.decodeIfPresent(String.self, forKey: .timezone)) ?? "UTC"
        self.eventSource = try? container.decodeIfPresent(String.self, forKey: .eventSource)
        self.precheckCommand = try? container.decodeIfPresent(String.self, forKey: .precheckCommand)
        self.once = (try? container.decodeIfPresent(Bool.self, forKey: .once)) ?? false
        self.deadlineAt = try? container.decodeIfPresent(String.self, forKey: .deadlineAt)
        self.entityRef = try? container.decodeIfPresent(String.self, forKey: .entityRef)
        self.maxFixAttempts = (try? container.decodeIfPresent(Int.self, forKey: .maxFixAttempts)) ?? 2
        self.fixAttemptsUsed = (try? container.decodeIfPresent(Int.self, forKey: .fixAttemptsUsed)) ?? 0
        self.ownerGate = (try? container.decodeIfPresent(Bool.self, forKey: .ownerGate)) ?? true
        self.nextFireAt = try? container.decodeIfPresent(String.self, forKey: .nextFireAt)
        self.lastFiredAt = try? container.decodeIfPresent(String.self, forKey: .lastFiredAt)
        self.createdAt = try? container.decodeIfPresent(String.self, forKey: .createdAt)
        self.updatedAt = try? container.decodeIfPresent(String.self, forKey: .updatedAt)
    }
}

/// Result of `POST /api/v1/automations/list`.
public struct AutomationsListResult: Codable, Sendable, Equatable {
    public let automations: [AutomationSummary]
    public let supported: Bool

    enum CodingKeys: String, CodingKey {
        case automations
    }

    public init(automations: [AutomationSummary] = [], supported: Bool = true) {
        self.automations = automations
        self.supported = supported
    }

    public static func unsupported() -> AutomationsListResult {
        AutomationsListResult(automations: [], supported: false)
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.automations = (try? container.decodeIfPresent([AutomationSummary].self, forKey: .automations)) ?? []
        self.supported = true
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(automations, forKey: .automations)
    }
}

// MARK: - Contract Gate Decision Ledger Summary (`/api/v1/contract_gates/decisions_list`)

/// Read-only audit entry from `POST /api/v1/contract_gates/decisions_list`.
public struct ContractGateSummary: Identifiable, Codable, Sendable, Equatable {
    public var id: String { decisionId }

    public let decisionId: String
    public let managerId: String
    public let sessionKey: String?
    public let workItemId: String?
    public let actionClass: String
    public let requestedLevel: String
    public let levelApplied: String
    public let basisKind: String
    public let basisRef: String
    public let demoted: Bool
    public let demoteReason: String
    public let outcome: String
    public let payloadSummary: [String: SSEJSONValue]
    public let createdAt: String?

    enum CodingKeys: String, CodingKey {
        case decisionId = "decision_id"
        case managerId = "manager_id"
        case sessionKey = "session_key"
        case workItemId = "work_item_id"
        case actionClass = "action_class"
        case requestedLevel = "requested_level"
        case levelApplied = "level_applied"
        case basisKind = "basis_kind"
        case basisRef = "basis_ref"
        case demoted
        case demoteReason = "demote_reason"
        case outcome
        case payloadSummary = "payload_summary"
        case createdAt = "created_at"
    }

    public init(
        decisionId: String,
        managerId: String = "manager",
        sessionKey: String? = nil,
        workItemId: String? = nil,
        actionClass: String = "",
        requestedLevel: String = "L1_confirm",
        levelApplied: String = "L1_confirm",
        basisKind: String = "none",
        basisRef: String = "",
        demoted: Bool = false,
        demoteReason: String = "",
        outcome: String = "pending",
        payloadSummary: [String: SSEJSONValue] = [:],
        createdAt: String? = nil
    ) {
        self.decisionId = decisionId
        self.managerId = managerId
        self.sessionKey = sessionKey
        self.workItemId = workItemId
        self.actionClass = actionClass
        self.requestedLevel = requestedLevel
        self.levelApplied = levelApplied
        self.basisKind = basisKind
        self.basisRef = basisRef
        self.demoted = demoted
        self.demoteReason = demoteReason
        self.outcome = outcome
        self.payloadSummary = payloadSummary
        self.createdAt = createdAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.decisionId = (try? container.decodeIfPresent(String.self, forKey: .decisionId)) ?? ""
        self.managerId = (try? container.decodeIfPresent(String.self, forKey: .managerId)) ?? "manager"
        self.sessionKey = try? container.decodeIfPresent(String.self, forKey: .sessionKey)
        self.workItemId = try? container.decodeIfPresent(String.self, forKey: .workItemId)
        self.actionClass = (try? container.decodeIfPresent(String.self, forKey: .actionClass)) ?? ""
        self.requestedLevel = (try? container.decodeIfPresent(String.self, forKey: .requestedLevel)) ?? "L1_confirm"
        self.levelApplied = (try? container.decodeIfPresent(String.self, forKey: .levelApplied)) ?? "L1_confirm"
        self.basisKind = (try? container.decodeIfPresent(String.self, forKey: .basisKind)) ?? "none"
        self.basisRef = (try? container.decodeIfPresent(String.self, forKey: .basisRef)) ?? ""
        self.demoted = (try? container.decodeIfPresent(Bool.self, forKey: .demoted)) ?? false
        self.demoteReason = (try? container.decodeIfPresent(String.self, forKey: .demoteReason)) ?? ""
        self.outcome = (try? container.decodeIfPresent(String.self, forKey: .outcome)) ?? "pending"
        self.payloadSummary = (try? container.decodeIfPresent([String: SSEJSONValue].self, forKey: .payloadSummary)) ?? [:]
        self.createdAt = try? container.decodeIfPresent(String.self, forKey: .createdAt)
    }
}

/// Result of `POST /api/v1/contract_gates/decisions_list`.
public struct ContractGateDecisionsListResult: Codable, Sendable, Equatable {
    public let decisions: [ContractGateSummary]
    public let supported: Bool

    enum CodingKeys: String, CodingKey {
        case decisions
    }

    public init(decisions: [ContractGateSummary] = [], supported: Bool = true) {
        self.decisions = decisions
        self.supported = supported
    }

    public static func unsupported() -> ContractGateDecisionsListResult {
        ContractGateDecisionsListResult(decisions: [], supported: false)
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.decisions = (try? container.decodeIfPresent([ContractGateSummary].self, forKey: .decisions)) ?? []
        self.supported = true
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(decisions, forKey: .decisions)
    }
}

// MARK: - M1 Realtime SSE Event Payloads

/// Real-time SSE payload for `work_item.updated`.
public struct WorkItemUpdatedEvent: Codable, Sendable, Equatable {
    public let itemId: String
    public let status: String
    public let version: Int
    public let managerId: String
    public let title: String
    public let needsYouCount: Int

    enum CodingKeys: String, CodingKey {
        case itemId = "item_id"
        case status
        case version
        case managerId = "manager_id"
        case title
        case needsYouCount = "needs_you_count"
    }

    public init(
        itemId: String = "",
        status: String = "",
        version: Int = 1,
        managerId: String = "manager",
        title: String = "",
        needsYouCount: Int = 0
    ) {
        self.itemId = itemId
        self.status = status
        self.version = version
        self.managerId = managerId
        self.title = title
        self.needsYouCount = needsYouCount
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.itemId = (try? container.decodeIfPresent(String.self, forKey: .itemId)) ?? ""
        self.status = (try? container.decodeIfPresent(String.self, forKey: .status)) ?? ""
        self.version = (try? container.decodeIfPresent(Int.self, forKey: .version)) ?? 1
        self.managerId = (try? container.decodeIfPresent(String.self, forKey: .managerId)) ?? "manager"
        self.title = (try? container.decodeIfPresent(String.self, forKey: .title)) ?? ""
        self.needsYouCount = (try? container.decodeIfPresent(Int.self, forKey: .needsYouCount)) ?? 0
    }
}

/// Real-time SSE payload for `work_item.needs_you`.
public struct WorkItemNeedsYouEvent: Codable, Sendable, Equatable {
    public let itemId: String
    public let title: String
    public let managerId: String
    public let asksCount: Int
    public let needsYouSince: String?

    enum CodingKeys: String, CodingKey {
        case itemId = "item_id"
        case title
        case managerId = "manager_id"
        case asksCount = "asks_count"
        case needsYouSince = "needs_you_since"
    }

    public init(
        itemId: String = "",
        title: String = "",
        managerId: String = "manager",
        asksCount: Int = 0,
        needsYouSince: String? = nil
    ) {
        self.itemId = itemId
        self.title = title
        self.managerId = managerId
        self.asksCount = asksCount
        self.needsYouSince = needsYouSince
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.itemId = (try? container.decodeIfPresent(String.self, forKey: .itemId)) ?? ""
        self.title = (try? container.decodeIfPresent(String.self, forKey: .title)) ?? ""
        self.managerId = (try? container.decodeIfPresent(String.self, forKey: .managerId)) ?? "manager"
        self.asksCount = (try? container.decodeIfPresent(Int.self, forKey: .asksCount)) ?? 0
        self.needsYouSince = try? container.decodeIfPresent(String.self, forKey: .needsYouSince)
    }
}

/// Real-time SSE payload for `automation.run_updated`.
public struct AutomationRunUpdatedEvent: Codable, Sendable, Equatable {
    public let automationId: String
    public let runId: String
    public let status: String
    public let subjectKey: String
    public let foldedCount: Int

    enum CodingKeys: String, CodingKey {
        case automationId = "automation_id"
        case runId = "run_id"
        case status
        case subjectKey = "subject_key"
        case foldedCount = "folded_count"
    }

    public init(
        automationId: String = "",
        runId: String = "",
        status: String = "",
        subjectKey: String = "",
        foldedCount: Int = 0
    ) {
        self.automationId = automationId
        self.runId = runId
        self.status = status
        self.subjectKey = subjectKey
        self.foldedCount = foldedCount
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.automationId = (try? container.decodeIfPresent(String.self, forKey: .automationId)) ?? ""
        self.runId = (try? container.decodeIfPresent(String.self, forKey: .runId)) ?? ""
        self.status = (try? container.decodeIfPresent(String.self, forKey: .status)) ?? ""
        self.subjectKey = (try? container.decodeIfPresent(String.self, forKey: .subjectKey)) ?? ""
        self.foldedCount = (try? container.decodeIfPresent(Int.self, forKey: .foldedCount)) ?? 0
    }
}

/// Real-time SSE payload for `contract_gate.blocked`.
public struct ContractGateBlockedEvent: Codable, Sendable, Equatable {
    public let packageId: String
    public let repo: String
    public let gateDecision: String
    public let gateReasons: [String]
    public let workItemId: String?

    enum CodingKeys: String, CodingKey {
        case packageId = "package_id"
        case repo
        case gateDecision = "gate_decision"
        case gateReasons = "gate_reasons"
        case workItemId = "work_item_id"
    }

    public init(
        packageId: String = "",
        repo: String = "",
        gateDecision: String = "blocked",
        gateReasons: [String] = [],
        workItemId: String? = nil
    ) {
        self.packageId = packageId
        self.repo = repo
        self.gateDecision = gateDecision
        self.gateReasons = gateReasons
        self.workItemId = workItemId
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.packageId = (try? container.decodeIfPresent(String.self, forKey: .packageId)) ?? ""
        self.repo = (try? container.decodeIfPresent(String.self, forKey: .repo)) ?? ""
        self.gateDecision = (try? container.decodeIfPresent(String.self, forKey: .gateDecision)) ?? "blocked"
        self.gateReasons = (try? container.decodeIfPresent([String].self, forKey: .gateReasons)) ?? []
        self.workItemId = try? container.decodeIfPresent(String.self, forKey: .workItemId)
    }
}
