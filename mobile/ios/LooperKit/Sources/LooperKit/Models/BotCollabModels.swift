import Foundation

// MARK: - Bot Mail Enums

/// Kind of a Bot Mail thread or message (`/api/v1/bot_mail/*`).
public enum BotMailKind: String, Codable, Sendable, Equatable, CaseIterable {
    case question
    case handoff
    case reply
    case unknown

    public init(from decoder: any Decoder) throws {
        let raw = (try? decoder.singleValueContainer().decode(String.self)) ?? ""
        self = BotMailKind(rawValue: raw) ?? .unknown
    }
}

/// Lifecycle status of a Bot Mail thread.
public enum BotMailThreadStatus: String, Codable, Sendable, Equatable, CaseIterable {
    case open
    case answered
    case accepted
    case closed
    case circuitBroken = "circuit_broken"
    case unknown

    public init(from decoder: any Decoder) throws {
        let raw = (try? decoder.singleValueContainer().decode(String.self)) ?? ""
        self = BotMailThreadStatus(rawValue: raw) ?? .unknown
    }

    public var isTerminal: Bool {
        self == .closed
    }

    public var isCircuitBroken: Bool {
        self == .circuitBroken
    }
}

/// Reason a Bot Mail reply did not trigger a target wake.
public enum BotMailWakeSuppressedReason: String, Codable, Sendable, Equatable, CaseIterable {
    case politeAckEcho = "polite_ack_echo"
    case hopLimitReached = "hop_limit_reached"
    case threadClosed = "thread_closed"
    case handoffTerminal = "handoff_terminal"
    case unknown

    public init(from decoder: any Decoder) throws {
        let raw = (try? decoder.singleValueContainer().decode(String.self)) ?? ""
        self = BotMailWakeSuppressedReason(rawValue: raw) ?? .unknown
    }
}

// MARK: - Bot Group Room Enums

/// Lifecycle status of a Multi-Bot Group Room (`/api/v1/bot_rooms/*`).
public enum BotGroupRoomStatus: String, Codable, Sendable, Equatable, CaseIterable {
    case active
    case archived
    case unknown

    public init(from decoder: any Decoder) throws {
        let raw = (try? decoder.singleValueContainer().decode(String.self)) ?? ""
        self = BotGroupRoomStatus(rawValue: raw) ?? .unknown
    }
}

/// Role of a bot member inside a Multi-Bot Group Room.
public enum BotGroupRoomMemberRole: String, Codable, Sendable, Equatable, CaseIterable {
    case coordinator
    case member
    case observer
    case unknown

    public init(from decoder: any Decoder) throws {
        let raw = (try? decoder.singleValueContainer().decode(String.self)) ?? ""
        self = BotGroupRoomMemberRole(rawValue: raw) ?? .unknown
    }
}

/// Sender kind of a Multi-Bot Group Room message.
public enum BotGroupRoomSenderKind: String, Codable, Sendable, Equatable, CaseIterable {
    case operatorUser = "operator"
    case bot
    case system
    case unknown

    public init(from decoder: any Decoder) throws {
        let raw = (try? decoder.singleValueContainer().decode(String.self)) ?? ""
        self = BotGroupRoomSenderKind(rawValue: raw) ?? .unknown
    }
}

/// Reason a Multi-Bot Group Room message suppressed one or all wakes.
public enum BotGroupRoomWakeSuppressedReason: String, Codable, Sendable, Equatable, CaseIterable {
    case politeAckEcho = "polite_ack_echo"
    case noExplicitMention = "no_explicit_mention"
    case fanoutCapped = "fanout_capped"
    case autoRoundLimit = "auto_round_limit"
    case observerOrMuted = "observer_or_muted"
    case unknown

    public init(from decoder: any Decoder) throws {
        let raw = (try? decoder.singleValueContainer().decode(String.self)) ?? ""
        self = BotGroupRoomWakeSuppressedReason(rawValue: raw) ?? .unknown
    }
}

// MARK: - Bot Mail Models

/// Async Bot Mail thread returned by `/api/v1/bot_mail/threads/list` and `/api/v1/bot_mail/threads/get`.
public struct BotMailThread: Identifiable, Codable, Sendable, Equatable {
    public var id: String { threadId }

    public let threadId: String
    public let subject: String
    public let kind: String
    public let status: String
    public let initiatorBotId: String
    public let currentOwnerBotId: String
    public let workItemId: String?
    public let targetHostId: String?
    public let hopCount: Int
    public let maxHops: Int
    public let effectiveCapabilities: [String]
    public let circuitBreakReason: String?
    public let createdAt: String?
    public let updatedAt: String?
    public let closedAt: String?

    enum CodingKeys: String, CodingKey {
        case threadId = "thread_id"
        case subject
        case kind
        case status
        case initiatorBotId = "initiator_bot_id"
        case currentOwnerBotId = "current_owner_bot_id"
        case workItemId = "work_item_id"
        case targetHostId = "target_host_id"
        case hopCount = "hop_count"
        case maxHops = "max_hops"
        case effectiveCapabilities = "effective_capabilities"
        case effectiveCapabilitiesJSON = "effective_capabilities_json"
        case circuitBreakReason = "circuit_break_reason"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
        case closedAt = "closed_at"
    }

    public var parsedKind: BotMailKind {
        BotMailKind(rawValue: kind) ?? .unknown
    }

    public var parsedStatus: BotMailThreadStatus {
        BotMailThreadStatus(rawValue: status) ?? .unknown
    }

    public init(
        threadId: String,
        subject: String = "",
        kind: String = "question",
        status: String = "open",
        initiatorBotId: String = "",
        currentOwnerBotId: String = "",
        workItemId: String? = nil,
        targetHostId: String? = nil,
        hopCount: Int = 1,
        maxHops: Int = 3,
        effectiveCapabilities: [String] = [],
        circuitBreakReason: String? = nil,
        createdAt: String? = nil,
        updatedAt: String? = nil,
        closedAt: String? = nil
    ) {
        self.threadId = threadId
        self.subject = subject
        self.kind = kind
        self.status = status
        self.initiatorBotId = initiatorBotId
        self.currentOwnerBotId = currentOwnerBotId
        self.workItemId = workItemId
        self.targetHostId = targetHostId
        self.hopCount = hopCount
        self.maxHops = maxHops
        self.effectiveCapabilities = effectiveCapabilities
        self.circuitBreakReason = circuitBreakReason
        self.createdAt = createdAt
        self.updatedAt = updatedAt
        self.closedAt = closedAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.threadId = (try? container.decodeIfPresent(String.self, forKey: .threadId)) ?? ""
        self.subject = (try? container.decodeIfPresent(String.self, forKey: .subject)) ?? ""
        self.kind = (try? container.decodeIfPresent(String.self, forKey: .kind)) ?? "question"
        self.status = (try? container.decodeIfPresent(String.self, forKey: .status)) ?? "open"
        self.initiatorBotId = (try? container.decodeIfPresent(String.self, forKey: .initiatorBotId)) ?? ""
        self.currentOwnerBotId = (try? container.decodeIfPresent(String.self, forKey: .currentOwnerBotId)) ?? ""
        self.workItemId = try? container.decodeIfPresent(String.self, forKey: .workItemId)
        self.targetHostId = try? container.decodeIfPresent(String.self, forKey: .targetHostId)
        self.hopCount = (try? container.decodeIfPresent(Int.self, forKey: .hopCount)) ?? 0
        self.maxHops = (try? container.decodeIfPresent(Int.self, forKey: .maxHops)) ?? 3
        if let caps = try? container.decodeIfPresent([String].self, forKey: .effectiveCapabilities) {
            self.effectiveCapabilities = caps
        } else if let caps = try? container.decodeIfPresent([String].self, forKey: .effectiveCapabilitiesJSON) {
            self.effectiveCapabilities = caps
        } else {
            self.effectiveCapabilities = []
        }
        self.circuitBreakReason = try? container.decodeIfPresent(String.self, forKey: .circuitBreakReason)
        self.createdAt = try? container.decodeIfPresent(String.self, forKey: .createdAt)
        self.updatedAt = try? container.decodeIfPresent(String.self, forKey: .updatedAt)
        self.closedAt = try? container.decodeIfPresent(String.self, forKey: .closedAt)
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(threadId, forKey: .threadId)
        try container.encode(subject, forKey: .subject)
        try container.encode(kind, forKey: .kind)
        try container.encode(status, forKey: .status)
        try container.encode(initiatorBotId, forKey: .initiatorBotId)
        try container.encode(currentOwnerBotId, forKey: .currentOwnerBotId)
        try container.encodeIfPresent(workItemId, forKey: .workItemId)
        try container.encodeIfPresent(targetHostId, forKey: .targetHostId)
        try container.encode(hopCount, forKey: .hopCount)
        try container.encode(maxHops, forKey: .maxHops)
        try container.encode(effectiveCapabilities, forKey: .effectiveCapabilities)
        try container.encodeIfPresent(circuitBreakReason, forKey: .circuitBreakReason)
        try container.encodeIfPresent(createdAt, forKey: .createdAt)
        try container.encodeIfPresent(updatedAt, forKey: .updatedAt)
        try container.encodeIfPresent(closedAt, forKey: .closedAt)
    }
}

/// Single message inside a Bot Mail thread (`bot_mail_messages`).
public struct BotMailMessage: Identifiable, Codable, Sendable, Equatable {
    public var id: String { messageId }

    public let messageId: String
    public let threadId: String
    public let parentMessageId: String?
    public let fromBotId: String
    public let toBotId: String
    public let messageKind: String
    public let callerTier: String
    public let body: String
    public let hopNo: Int
    public let targetHostId: String?
    public let idempotencyKey: String?
    public let wakesTarget: Bool
    public let wakeSuppressedReason: String?
    public let readAt: String?
    public let createdAt: String?

    enum CodingKeys: String, CodingKey {
        case messageId = "message_id"
        case threadId = "thread_id"
        case parentMessageId = "parent_message_id"
        case fromBotId = "from_bot_id"
        case toBotId = "to_bot_id"
        case messageKind = "message_kind"
        case kind
        case callerTier = "caller_tier"
        case body
        case hopNo = "hop_no"
        case targetHostId = "target_host_id"
        case idempotencyKey = "idempotency_key"
        case wakesTarget = "wakes_target"
        case wakeSuppressedReason = "wake_suppressed_reason"
        case readAt = "read_at"
        case createdAt = "created_at"
    }

    public var parsedKind: BotMailKind {
        BotMailKind(rawValue: messageKind) ?? .unknown
    }

    public var parsedWakeSuppressedReason: BotMailWakeSuppressedReason? {
        guard let reason = wakeSuppressedReason, !reason.isEmpty else { return nil }
        return BotMailWakeSuppressedReason(rawValue: reason) ?? .unknown
    }

    public init(
        messageId: String,
        threadId: String = "",
        parentMessageId: String? = nil,
        fromBotId: String = "",
        toBotId: String = "",
        messageKind: String = "question",
        callerTier: String = "manager",
        body: String = "",
        hopNo: Int = 1,
        targetHostId: String? = nil,
        idempotencyKey: String? = nil,
        wakesTarget: Bool = true,
        wakeSuppressedReason: String? = nil,
        readAt: String? = nil,
        createdAt: String? = nil
    ) {
        self.messageId = messageId
        self.threadId = threadId
        self.parentMessageId = parentMessageId
        self.fromBotId = fromBotId
        self.toBotId = toBotId
        self.messageKind = messageKind
        self.callerTier = callerTier
        self.body = body
        self.hopNo = hopNo
        self.targetHostId = targetHostId
        self.idempotencyKey = idempotencyKey
        self.wakesTarget = wakesTarget
        self.wakeSuppressedReason = wakeSuppressedReason
        self.readAt = readAt
        self.createdAt = createdAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.messageId = (try? container.decodeIfPresent(String.self, forKey: .messageId)) ?? ""
        self.threadId = (try? container.decodeIfPresent(String.self, forKey: .threadId)) ?? ""
        self.parentMessageId = try? container.decodeIfPresent(String.self, forKey: .parentMessageId)
        self.fromBotId = (try? container.decodeIfPresent(String.self, forKey: .fromBotId)) ?? ""
        self.toBotId = (try? container.decodeIfPresent(String.self, forKey: .toBotId)) ?? ""
        if let kind = try? container.decodeIfPresent(String.self, forKey: .messageKind), !kind.isEmpty {
            self.messageKind = kind
        } else if let kind = try? container.decodeIfPresent(String.self, forKey: .kind), !kind.isEmpty {
            self.messageKind = kind
        } else {
            self.messageKind = "question"
        }
        self.callerTier = (try? container.decodeIfPresent(String.self, forKey: .callerTier)) ?? "manager"
        self.body = (try? container.decodeIfPresent(String.self, forKey: .body)) ?? ""
        self.hopNo = (try? container.decodeIfPresent(Int.self, forKey: .hopNo)) ?? 1
        self.targetHostId = try? container.decodeIfPresent(String.self, forKey: .targetHostId)
        self.idempotencyKey = try? container.decodeIfPresent(String.self, forKey: .idempotencyKey)
        self.wakesTarget = (try? container.decodeIfPresent(Bool.self, forKey: .wakesTarget)) ?? true
        self.wakeSuppressedReason = try? container.decodeIfPresent(String.self, forKey: .wakeSuppressedReason)
        self.readAt = try? container.decodeIfPresent(String.self, forKey: .readAt)
        self.createdAt = try? container.decodeIfPresent(String.self, forKey: .createdAt)
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(messageId, forKey: .messageId)
        try container.encode(threadId, forKey: .threadId)
        try container.encodeIfPresent(parentMessageId, forKey: .parentMessageId)
        try container.encode(fromBotId, forKey: .fromBotId)
        try container.encode(toBotId, forKey: .toBotId)
        try container.encode(messageKind, forKey: .messageKind)
        try container.encode(callerTier, forKey: .callerTier)
        try container.encode(body, forKey: .body)
        try container.encode(hopNo, forKey: .hopNo)
        try container.encodeIfPresent(targetHostId, forKey: .targetHostId)
        try container.encodeIfPresent(idempotencyKey, forKey: .idempotencyKey)
        try container.encode(wakesTarget, forKey: .wakesTarget)
        try container.encodeIfPresent(wakeSuppressedReason, forKey: .wakeSuppressedReason)
        try container.encodeIfPresent(readAt, forKey: .readAt)
        try container.encodeIfPresent(createdAt, forKey: .createdAt)
    }
}

/// Response from `POST /api/v1/bot_mail/threads/list`.
public struct BotMailThreadsListResult: Codable, Sendable, Equatable {
    public let threads: [BotMailThread]
    public let nextCursor: String?
    public let supported: Bool

    enum CodingKeys: String, CodingKey {
        case threads
        case nextCursor = "next_cursor"
    }

    public init(
        threads: [BotMailThread] = [],
        nextCursor: String? = nil,
        supported: Bool = true
    ) {
        self.threads = threads
        self.nextCursor = nextCursor
        self.supported = supported
    }

    public static func unsupported() -> BotMailThreadsListResult {
        BotMailThreadsListResult(threads: [], nextCursor: nil, supported: false)
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.threads = (try? container.decodeIfPresent([BotMailThread].self, forKey: .threads)) ?? []
        self.nextCursor = try? container.decodeIfPresent(String.self, forKey: .nextCursor)
        self.supported = true
    }
}

/// Response from `POST /api/v1/bot_mail/threads/get`.
public struct BotMailThreadGetResult: Codable, Sendable, Equatable {
    public let thread: BotMailThread?
    public let messages: [BotMailMessage]
    public let supported: Bool

    enum CodingKeys: String, CodingKey {
        case thread
        case messages
    }

    public init(
        thread: BotMailThread? = nil,
        messages: [BotMailMessage] = [],
        supported: Bool = true
    ) {
        self.thread = thread
        self.messages = messages
        self.supported = supported
    }

    public static func unsupported() -> BotMailThreadGetResult {
        BotMailThreadGetResult(thread: nil, messages: [], supported: false)
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.thread = try? container.decodeIfPresent(BotMailThread.self, forKey: .thread)
        self.messages = (try? container.decodeIfPresent([BotMailMessage].self, forKey: .messages)) ?? []
        self.supported = true
    }
}

/// Response from `POST /api/v1/bot_mail/threads/close`.
public struct BotMailThreadCloseResult: Codable, Sendable, Equatable {
    public let thread: BotMailThread?
    public let supported: Bool

    enum CodingKeys: String, CodingKey {
        case thread
    }

    public init(
        thread: BotMailThread? = nil,
        supported: Bool = true
    ) {
        self.thread = thread
        self.supported = supported
    }

    public static func unsupported() -> BotMailThreadCloseResult {
        BotMailThreadCloseResult(thread: nil, supported: false)
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.thread = try? container.decodeIfPresent(BotMailThread.self, forKey: .thread)
        self.supported = true
    }
}

// MARK: - Bot Group Room Models

/// Multi-Bot Group Room metadata (`bot_group_rooms`).
public struct BotGroupRoom: Identifiable, Codable, Sendable, Equatable {
    public var id: String { roomId }

    public let roomId: String
    public let name: String
    public let topic: String
    public let status: String
    public let workItemId: String?
    public let targetHostId: String?
    public let maxWakesPerMessage: Int
    public let maxAutoRounds: Int
    public let autoRoundCount: Int
    public let createdBy: String
    public let createdAt: String?
    public let updatedAt: String?
    public let archivedAt: String?
    public let memberCount: Int?

    enum CodingKeys: String, CodingKey {
        case roomId = "room_id"
        case name
        case topic
        case status
        case workItemId = "work_item_id"
        case targetHostId = "target_host_id"
        case maxWakesPerMessage = "max_wakes_per_message"
        case maxAutoRounds = "max_auto_rounds"
        case autoRoundCount = "auto_round_count"
        case createdBy = "created_by"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
        case archivedAt = "archived_at"
        case memberCount = "member_count"
    }

    public var parsedStatus: BotGroupRoomStatus {
        BotGroupRoomStatus(rawValue: status) ?? .unknown
    }

    public init(
        roomId: String,
        name: String = "",
        topic: String = "",
        status: String = "active",
        workItemId: String? = nil,
        targetHostId: String? = nil,
        maxWakesPerMessage: Int = 2,
        maxAutoRounds: Int = 6,
        autoRoundCount: Int = 0,
        createdBy: String = "operator",
        createdAt: String? = nil,
        updatedAt: String? = nil,
        archivedAt: String? = nil,
        memberCount: Int? = nil
    ) {
        self.roomId = roomId
        self.name = name
        self.topic = topic
        self.status = status
        self.workItemId = workItemId
        self.targetHostId = targetHostId
        self.maxWakesPerMessage = maxWakesPerMessage
        self.maxAutoRounds = maxAutoRounds
        self.autoRoundCount = autoRoundCount
        self.createdBy = createdBy
        self.createdAt = createdAt
        self.updatedAt = updatedAt
        self.archivedAt = archivedAt
        self.memberCount = memberCount
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.roomId = (try? container.decodeIfPresent(String.self, forKey: .roomId)) ?? ""
        self.name = (try? container.decodeIfPresent(String.self, forKey: .name)) ?? ""
        self.topic = (try? container.decodeIfPresent(String.self, forKey: .topic)) ?? ""
        self.status = (try? container.decodeIfPresent(String.self, forKey: .status)) ?? "active"
        self.workItemId = try? container.decodeIfPresent(String.self, forKey: .workItemId)
        self.targetHostId = try? container.decodeIfPresent(String.self, forKey: .targetHostId)
        self.maxWakesPerMessage = (try? container.decodeIfPresent(Int.self, forKey: .maxWakesPerMessage)) ?? 2
        self.maxAutoRounds = (try? container.decodeIfPresent(Int.self, forKey: .maxAutoRounds)) ?? 6
        self.autoRoundCount = (try? container.decodeIfPresent(Int.self, forKey: .autoRoundCount)) ?? 0
        self.createdBy = (try? container.decodeIfPresent(String.self, forKey: .createdBy)) ?? "operator"
        self.createdAt = try? container.decodeIfPresent(String.self, forKey: .createdAt)
        self.updatedAt = try? container.decodeIfPresent(String.self, forKey: .updatedAt)
        self.archivedAt = try? container.decodeIfPresent(String.self, forKey: .archivedAt)
        self.memberCount = try? container.decodeIfPresent(Int.self, forKey: .memberCount)
    }
}

/// Bot member belonging to a Multi-Bot Group Room (`bot_group_room_members`).
public struct BotGroupRoomMember: Identifiable, Codable, Sendable, Equatable {
    public var id: String { roomId.isEmpty ? botId : "\(roomId):\(botId)" }

    public let roomId: String
    public let botId: String
    public let name: String?
    public let role: String
    public let muted: Bool
    public let enabled: Bool?
    public let joinedAt: String?

    enum CodingKeys: String, CodingKey {
        case roomId = "room_id"
        case botId = "bot_id"
        case name
        case role
        case muted
        case enabled
        case joinedAt = "joined_at"
    }

    public var parsedRole: BotGroupRoomMemberRole {
        BotGroupRoomMemberRole(rawValue: role) ?? .unknown
    }

    public var displayName: String {
        let trimmed = name?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        return trimmed.isEmpty ? botId : trimmed
    }

    public init(
        roomId: String = "",
        botId: String,
        name: String? = nil,
        role: String = "member",
        muted: Bool = false,
        enabled: Bool? = nil,
        joinedAt: String? = nil
    ) {
        self.roomId = roomId
        self.botId = botId
        self.name = name
        self.role = role
        self.muted = muted
        self.enabled = enabled
        self.joinedAt = joinedAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.roomId = (try? container.decodeIfPresent(String.self, forKey: .roomId)) ?? ""
        self.botId = (try? container.decodeIfPresent(String.self, forKey: .botId)) ?? ""
        self.name = try? container.decodeIfPresent(String.self, forKey: .name)
        self.role = (try? container.decodeIfPresent(String.self, forKey: .role)) ?? "member"
        self.muted = (try? container.decodeIfPresent(Bool.self, forKey: .muted)) ?? false
        self.enabled = try? container.decodeIfPresent(Bool.self, forKey: .enabled)
        self.joinedAt = try? container.decodeIfPresent(String.self, forKey: .joinedAt)
    }
}

/// Message posted in a Multi-Bot Group Room (`bot_group_room_messages`).
public struct BotGroupRoomMessage: Identifiable, Codable, Sendable, Equatable {
    public var id: String { messageId }

    public let messageId: String
    public let roomId: String
    public let senderKind: String
    public let senderId: String
    public let body: String
    public let mentions: [String]
    public let wokenBots: [String]
    public let suppressedBots: [String]
    public let wakeSuppressedReason: String?
    public let replyToMessageId: String?
    public let idempotencyKey: String?
    public let roundNo: Int
    public let createdAt: String?

    enum CodingKeys: String, CodingKey {
        case messageId = "message_id"
        case roomId = "room_id"
        case senderKind = "sender_kind"
        case senderId = "sender_id"
        case body
        case mentions
        case mentionsJSON = "mentions_json"
        case wokenBots = "woken_bots"
        case wokenBotsJSON = "woken_bots_json"
        case suppressedBots = "suppressed_bots"
        case suppressedBotsJSON = "suppressed_bots_json"
        case wakeSuppressedReason = "wake_suppressed_reason"
        case replyToMessageId = "reply_to_message_id"
        case idempotencyKey = "idempotency_key"
        case roundNo = "round_no"
        case createdAt = "created_at"
    }

    public var parsedSenderKind: BotGroupRoomSenderKind {
        BotGroupRoomSenderKind(rawValue: senderKind) ?? .unknown
    }

    public var parsedWakeSuppressedReason: BotGroupRoomWakeSuppressedReason? {
        guard let reason = wakeSuppressedReason, !reason.isEmpty else { return nil }
        return BotGroupRoomWakeSuppressedReason(rawValue: reason) ?? .unknown
    }

    public init(
        messageId: String,
        roomId: String = "",
        senderKind: String = "bot",
        senderId: String = "",
        body: String = "",
        mentions: [String] = [],
        wokenBots: [String] = [],
        suppressedBots: [String] = [],
        wakeSuppressedReason: String? = nil,
        replyToMessageId: String? = nil,
        idempotencyKey: String? = nil,
        roundNo: Int = 1,
        createdAt: String? = nil
    ) {
        self.messageId = messageId
        self.roomId = roomId
        self.senderKind = senderKind
        self.senderId = senderId
        self.body = body
        self.mentions = mentions
        self.wokenBots = wokenBots
        self.suppressedBots = suppressedBots
        self.wakeSuppressedReason = wakeSuppressedReason
        self.replyToMessageId = replyToMessageId
        self.idempotencyKey = idempotencyKey
        self.roundNo = roundNo
        self.createdAt = createdAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.messageId = (try? container.decodeIfPresent(String.self, forKey: .messageId)) ?? ""
        self.roomId = (try? container.decodeIfPresent(String.self, forKey: .roomId)) ?? ""
        self.senderKind = (try? container.decodeIfPresent(String.self, forKey: .senderKind)) ?? "bot"
        self.senderId = (try? container.decodeIfPresent(String.self, forKey: .senderId)) ?? ""
        self.body = (try? container.decodeIfPresent(String.self, forKey: .body)) ?? ""
        if let list = try? container.decodeIfPresent([String].self, forKey: .mentions) {
            self.mentions = list
        } else if let list = try? container.decodeIfPresent([String].self, forKey: .mentionsJSON) {
            self.mentions = list
        } else {
            self.mentions = []
        }
        if let list = try? container.decodeIfPresent([String].self, forKey: .wokenBots) {
            self.wokenBots = list
        } else if let list = try? container.decodeIfPresent([String].self, forKey: .wokenBotsJSON) {
            self.wokenBots = list
        } else {
            self.wokenBots = []
        }
        if let list = try? container.decodeIfPresent([String].self, forKey: .suppressedBots) {
            self.suppressedBots = list
        } else if let list = try? container.decodeIfPresent([String].self, forKey: .suppressedBotsJSON) {
            self.suppressedBots = list
        } else {
            self.suppressedBots = []
        }
        self.wakeSuppressedReason = try? container.decodeIfPresent(String.self, forKey: .wakeSuppressedReason)
        self.replyToMessageId = try? container.decodeIfPresent(String.self, forKey: .replyToMessageId)
        self.idempotencyKey = try? container.decodeIfPresent(String.self, forKey: .idempotencyKey)
        self.roundNo = (try? container.decodeIfPresent(Int.self, forKey: .roundNo)) ?? 1
        self.createdAt = try? container.decodeIfPresent(String.self, forKey: .createdAt)
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(messageId, forKey: .messageId)
        try container.encode(roomId, forKey: .roomId)
        try container.encode(senderKind, forKey: .senderKind)
        try container.encode(senderId, forKey: .senderId)
        try container.encode(body, forKey: .body)
        try container.encode(mentions, forKey: .mentions)
        try container.encode(wokenBots, forKey: .wokenBots)
        try container.encode(suppressedBots, forKey: .suppressedBots)
        try container.encodeIfPresent(wakeSuppressedReason, forKey: .wakeSuppressedReason)
        try container.encodeIfPresent(replyToMessageId, forKey: .replyToMessageId)
        try container.encodeIfPresent(idempotencyKey, forKey: .idempotencyKey)
        try container.encode(roundNo, forKey: .roundNo)
        try container.encodeIfPresent(createdAt, forKey: .createdAt)
    }
}

/// Response from `POST /api/v1/bot_rooms/list`.
public struct BotGroupRoomsListResult: Codable, Sendable, Equatable {
    public let rooms: [BotGroupRoom]
    public let supported: Bool

    enum CodingKeys: String, CodingKey {
        case rooms
    }

    public init(rooms: [BotGroupRoom] = [], supported: Bool = true) {
        self.rooms = rooms
        self.supported = supported
    }

    public static func unsupported() -> BotGroupRoomsListResult {
        BotGroupRoomsListResult(rooms: [], supported: false)
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.rooms = (try? container.decodeIfPresent([BotGroupRoom].self, forKey: .rooms)) ?? []
        self.supported = true
    }
}

/// Response from `POST /api/v1/bot_rooms/get`.
public struct BotGroupRoomGetResult: Codable, Sendable, Equatable {
    public let room: BotGroupRoom?
    public let members: [BotGroupRoomMember]
    public let messages: [BotGroupRoomMessage]
    public let supported: Bool

    enum CodingKeys: String, CodingKey {
        case room
        case members
        case messages
    }

    public init(
        room: BotGroupRoom? = nil,
        members: [BotGroupRoomMember] = [],
        messages: [BotGroupRoomMessage] = [],
        supported: Bool = true
    ) {
        self.room = room
        self.members = members
        self.messages = messages
        self.supported = supported
    }

    public static func unsupported() -> BotGroupRoomGetResult {
        BotGroupRoomGetResult(room: nil, members: [], messages: [], supported: false)
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.room = try? container.decodeIfPresent(BotGroupRoom.self, forKey: .room)
        self.members = (try? container.decodeIfPresent([BotGroupRoomMember].self, forKey: .members)) ?? []
        self.messages = (try? container.decodeIfPresent([BotGroupRoomMessage].self, forKey: .messages)) ?? []
        self.supported = true
    }
}

/// Response from `POST /api/v1/bot_rooms/post`.
public struct BotGroupRoomPostResult: Codable, Sendable, Equatable {
    public let message: BotGroupRoomMessage?
    public let wokenBots: [String]
    public let suppressedBots: [String]

    enum CodingKeys: String, CodingKey {
        case message
        case wokenBots = "woken_bots"
        case suppressedBots = "suppressed_bots"
    }

    public init(
        message: BotGroupRoomMessage? = nil,
        wokenBots: [String] = [],
        suppressedBots: [String] = []
    ) {
        self.message = message
        self.wokenBots = wokenBots
        self.suppressedBots = suppressedBots
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.message = try? container.decodeIfPresent(BotGroupRoomMessage.self, forKey: .message)
        self.wokenBots = (try? container.decodeIfPresent([String].self, forKey: .wokenBots)) ?? []
        self.suppressedBots = (try? container.decodeIfPresent([String].self, forKey: .suppressedBots)) ?? []
    }
}

// MARK: - SSE Event Payloads

/// Real-time SSE payload for `bot_mail.updated`.
public struct BotMailUpdatedEvent: Codable, Sendable, Equatable {
    public let type: String
    public let threadId: String
    public let messageId: String
    public let kind: String
    public let status: String
    public let fromBotId: String
    public let toBotId: String
    public let workItemId: String?
    public let wakesTarget: Bool
    public let wakeSuppressedReason: String?
    public let updatedAt: String?

    enum CodingKeys: String, CodingKey {
        case type
        case threadId = "thread_id"
        case messageId = "message_id"
        case kind
        case status
        case fromBotId = "from_bot_id"
        case toBotId = "to_bot_id"
        case workItemId = "work_item_id"
        case wakesTarget = "wakes_target"
        case wakeSuppressedReason = "wake_suppressed_reason"
        case updatedAt = "updated_at"
    }

    public init(
        type: String = "bot_mail.updated",
        threadId: String = "",
        messageId: String = "",
        kind: String = "question",
        status: String = "open",
        fromBotId: String = "",
        toBotId: String = "",
        workItemId: String? = nil,
        wakesTarget: Bool = true,
        wakeSuppressedReason: String? = nil,
        updatedAt: String? = nil
    ) {
        self.type = type
        self.threadId = threadId
        self.messageId = messageId
        self.kind = kind
        self.status = status
        self.fromBotId = fromBotId
        self.toBotId = toBotId
        self.workItemId = workItemId
        self.wakesTarget = wakesTarget
        self.wakeSuppressedReason = wakeSuppressedReason
        self.updatedAt = updatedAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.type = (try? container.decodeIfPresent(String.self, forKey: .type)) ?? "bot_mail.updated"
        self.threadId = (try? container.decodeIfPresent(String.self, forKey: .threadId)) ?? ""
        self.messageId = (try? container.decodeIfPresent(String.self, forKey: .messageId)) ?? ""
        self.kind = (try? container.decodeIfPresent(String.self, forKey: .kind)) ?? "question"
        self.status = (try? container.decodeIfPresent(String.self, forKey: .status)) ?? "open"
        self.fromBotId = (try? container.decodeIfPresent(String.self, forKey: .fromBotId)) ?? ""
        self.toBotId = (try? container.decodeIfPresent(String.self, forKey: .toBotId)) ?? ""
        self.workItemId = try? container.decodeIfPresent(String.self, forKey: .workItemId)
        self.wakesTarget = (try? container.decodeIfPresent(Bool.self, forKey: .wakesTarget)) ?? true
        self.wakeSuppressedReason = try? container.decodeIfPresent(String.self, forKey: .wakeSuppressedReason)
        self.updatedAt = try? container.decodeIfPresent(String.self, forKey: .updatedAt)
    }
}

/// Real-time SSE payload for `bot_room.message`.
public struct BotRoomMessageEvent: Codable, Sendable, Equatable {
    public let type: String
    public let roomId: String
    public let messageId: String
    public let senderKind: String
    public let senderId: String
    public let mentions: [String]
    public let wokenBots: [String]
    public let suppressedBots: [String]
    public let wakeSuppressedReason: String?
    public let autoRoundCount: Int
    public let createdAt: String?

    enum CodingKeys: String, CodingKey {
        case type
        case roomId = "room_id"
        case messageId = "message_id"
        case senderKind = "sender_kind"
        case senderId = "sender_id"
        case mentions
        case wokenBots = "woken_bots"
        case suppressedBots = "suppressed_bots"
        case wakeSuppressedReason = "wake_suppressed_reason"
        case autoRoundCount = "auto_round_count"
        case createdAt = "created_at"
    }

    public init(
        type: String = "bot_room.message",
        roomId: String = "",
        messageId: String = "",
        senderKind: String = "bot",
        senderId: String = "",
        mentions: [String] = [],
        wokenBots: [String] = [],
        suppressedBots: [String] = [],
        wakeSuppressedReason: String? = nil,
        autoRoundCount: Int = 0,
        createdAt: String? = nil
    ) {
        self.type = type
        self.roomId = roomId
        self.messageId = messageId
        self.senderKind = senderKind
        self.senderId = senderId
        self.mentions = mentions
        self.wokenBots = wokenBots
        self.suppressedBots = suppressedBots
        self.wakeSuppressedReason = wakeSuppressedReason
        self.autoRoundCount = autoRoundCount
        self.createdAt = createdAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.type = (try? container.decodeIfPresent(String.self, forKey: .type)) ?? "bot_room.message"
        self.roomId = (try? container.decodeIfPresent(String.self, forKey: .roomId)) ?? ""
        self.messageId = (try? container.decodeIfPresent(String.self, forKey: .messageId)) ?? ""
        self.senderKind = (try? container.decodeIfPresent(String.self, forKey: .senderKind)) ?? "bot"
        self.senderId = (try? container.decodeIfPresent(String.self, forKey: .senderId)) ?? ""
        self.mentions = (try? container.decodeIfPresent([String].self, forKey: .mentions)) ?? []
        self.wokenBots = (try? container.decodeIfPresent([String].self, forKey: .wokenBots)) ?? []
        self.suppressedBots = (try? container.decodeIfPresent([String].self, forKey: .suppressedBots)) ?? []
        self.wakeSuppressedReason = try? container.decodeIfPresent(String.self, forKey: .wakeSuppressedReason)
        self.autoRoundCount = (try? container.decodeIfPresent(Int.self, forKey: .autoRoundCount)) ?? 0
        self.createdAt = try? container.decodeIfPresent(String.self, forKey: .createdAt)
    }
}
