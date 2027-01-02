import Foundation

/// Lightweight `Sendable`, `Codable`, `Equatable` JSON value used for dynamic `meta`
/// dictionaries inside SSE payloads without failing decoding on arbitrary nested types.
public enum SSEJSONValue: Codable, Sendable, Equatable {
    case string(String)
    case int(Int)
    case double(Double)
    case bool(Bool)
    case array([SSEJSONValue])
    case object([String: SSEJSONValue])
    case null

    public var stringValue: String? {
        switch self {
        case .string(let v): return v
        case .int(let v): return String(v)
        case .double(let v): return String(v)
        case .bool(let v): return v ? "true" : "false"
        default: return nil
        }
    }

    public var intValue: Int? {
        switch self {
        case .int(let v): return v
        case .double(let v): return Int(v)
        case .string(let v): return Int(v)
        default: return nil
        }
    }

    public var boolValue: Bool? {
        switch self {
        case .bool(let v): return v
        case .int(let v): return v != 0
        case .string(let v):
            switch v.lowercased() {
            case "true", "1", "yes": return true
            case "false", "0", "no": return false
            default: return nil
            }
        default: return nil
        }
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.singleValueContainer()
        if container.decodeNil() {
            self = .null
        } else if let boolVal = try? container.decode(Bool.self) {
            self = .bool(boolVal)
        } else if let intVal = try? container.decode(Int.self) {
            self = .int(intVal)
        } else if let doubleVal = try? container.decode(Double.self) {
            self = .double(doubleVal)
        } else if let stringVal = try? container.decode(String.self) {
            self = .string(stringVal)
        } else if let arrayVal = try? container.decode([SSEJSONValue].self) {
            self = .array(arrayVal)
        } else if let objectVal = try? container.decode([String: SSEJSONValue].self) {
            self = .object(objectVal)
        } else {
            self = .null
        }
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.singleValueContainer()
        switch self {
        case .string(let v): try container.encode(v)
        case .int(let v): try container.encode(v)
        case .double(let v): try container.encode(v)
        case .bool(let v): try container.encode(v)
        case .array(let v): try container.encode(v)
        case .object(let v): try container.encode(v)
        case .null: try container.encodeNil()
        }
    }
}

/// A live or completed tool execution badge attached to a streaming chat turn or live worker buffer.
public struct ChatToolActivity: Identifiable, Codable, Sendable, Equatable {
    public let id: String
    public let name: String
    public var label: String
    public var isRunning: Bool
    public var isError: Bool

    public init(
        id: String = UUID().uuidString,
        name: String,
        label: String? = nil,
        isRunning: Bool = true,
        isError: Bool = false
    ) {
        self.id = id
        self.name = name
        let trimmedLabel = label?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        self.label = trimmedLabel.isEmpty ? name : trimmedLabel
        self.isRunning = isRunning
        self.isError = isError
    }
}

/// Real-time incremental delta emitted over SSE `live_worker.delta`.
public struct LiveWorkerDeltaEvent: Codable, Sendable, Equatable {
    public let type: String
    public let taskId: String
    public let dispatchId: String
    public let seatKey: String
    public let kind: String
    public let text: String
    public let meta: [String: SSEJSONValue]
    public let ts: String

    enum CodingKeys: String, CodingKey {
        case type
        case taskId = "task_id"
        case dispatchId = "dispatch_id"
        case seatKey = "seat_key"
        case kind
        case text
        case meta
        case ts
    }

    public init(
        type: String = "live_worker.delta",
        taskId: String,
        dispatchId: String,
        seatKey: String,
        kind: String,
        text: String,
        meta: [String: SSEJSONValue] = [:],
        ts: String = ""
    ) {
        self.type = type
        self.taskId = taskId
        self.dispatchId = dispatchId
        self.seatKey = seatKey
        self.kind = kind
        self.text = text
        self.meta = meta
        self.ts = ts
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.type = try container.decodeIfPresent(String.self, forKey: .type) ?? "live_worker.delta"
        self.taskId = try container.decodeIfPresent(String.self, forKey: .taskId) ?? ""
        let rawDispatchId = try container.decodeIfPresent(String.self, forKey: .dispatchId) ?? ""
        let rawSeatKey = try container.decodeIfPresent(String.self, forKey: .seatKey) ?? ""
        self.dispatchId = rawDispatchId.isEmpty ? rawSeatKey : rawDispatchId
        self.seatKey = rawSeatKey.isEmpty ? rawDispatchId : rawSeatKey
        self.kind = try container.decodeIfPresent(String.self, forKey: .kind) ?? "assistant"
        self.text = try container.decodeIfPresent(String.self, forKey: .text) ?? ""
        self.meta = try container.decodeIfPresent([String: SSEJSONValue].self, forKey: .meta) ?? [:]
        self.ts = try container.decodeIfPresent(String.self, forKey: .ts) ?? ""
    }
}

/// Real-time worker seat state change emitted over SSE `live_worker.state`.
public struct LiveWorkerStateEvent: Codable, Sendable, Equatable {
    public let type: String
    public let taskId: String
    public let dispatchId: String
    public let seatKey: String
    public let state: String
    public let reviewEnabled: Bool?
    public let reviewVerdict: String?
    public let hasReviewVerdictField: Bool
    public let worker: LiveWorkerSummary?
    public let ts: String

    enum CodingKeys: String, CodingKey {
        case type
        case taskId = "task_id"
        case dispatchId = "dispatch_id"
        case seatKey = "seat_key"
        case state
        case reviewEnabled = "review_enabled"
        case reviewVerdict = "review_verdict"
        case worker
        case ts
    }

    public init(
        type: String = "live_worker.state",
        taskId: String,
        dispatchId: String,
        seatKey: String,
        state: String,
        reviewEnabled: Bool? = nil,
        reviewVerdict: String? = nil,
        hasReviewVerdictField: Bool = false,
        worker: LiveWorkerSummary? = nil,
        ts: String = ""
    ) {
        self.type = type
        self.taskId = taskId
        self.dispatchId = dispatchId
        self.seatKey = seatKey
        self.state = state
        self.reviewEnabled = reviewEnabled
        self.reviewVerdict = reviewVerdict
        self.hasReviewVerdictField = hasReviewVerdictField || reviewVerdict != nil
        self.worker = worker
        self.ts = ts
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.type = try container.decodeIfPresent(String.self, forKey: .type) ?? "live_worker.state"
        self.worker = try? container.decodeIfPresent(LiveWorkerSummary.self, forKey: .worker)
        let decodedTaskId = try container.decodeIfPresent(String.self, forKey: .taskId) ?? ""
        self.taskId = decodedTaskId.isEmpty ? (self.worker?.taskId ?? "") : decodedTaskId
        let decodedDispatchId = try container.decodeIfPresent(String.self, forKey: .dispatchId) ?? ""
        let decodedSeatKey = try container.decodeIfPresent(String.self, forKey: .seatKey) ?? ""
        self.dispatchId = decodedDispatchId.isEmpty ? (self.worker?.dispatchId ?? decodedSeatKey) : decodedDispatchId
        self.seatKey = decodedSeatKey.isEmpty ? (self.worker?.seatKey ?? decodedDispatchId) : decodedSeatKey
        self.state = try container.decodeIfPresent(String.self, forKey: .state) ?? self.worker?.state ?? "idle"
        self.reviewEnabled = try container.decodeIfPresent(Bool.self, forKey: .reviewEnabled)
        self.hasReviewVerdictField = container.contains(.reviewVerdict)
        self.reviewVerdict = try container.decodeIfPresent(String.self, forKey: .reviewVerdict)
        self.ts = try container.decodeIfPresent(String.self, forKey: .ts) ?? ""
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(type, forKey: .type)
        try container.encode(taskId, forKey: .taskId)
        try container.encode(dispatchId, forKey: .dispatchId)
        try container.encode(seatKey, forKey: .seatKey)
        try container.encode(state, forKey: .state)
        try container.encodeIfPresent(reviewEnabled, forKey: .reviewEnabled)
        if hasReviewVerdictField {
            try container.encode(reviewVerdict, forKey: .reviewVerdict)
        }
        try container.encodeIfPresent(worker, forKey: .worker)
        try container.encode(ts, forKey: .ts)
    }
}

/// Real-time inter-worker / operator room message emitted over SSE `room.message`.
public struct RoomMessageEvent: Codable, Sendable, Equatable {
    public let type: String
    public let taskId: String
    public let messageId: String
    public let sender: String
    public let kind: String
    public let body: String
    public let ts: String

    enum CodingKeys: String, CodingKey {
        case type
        case taskId = "task_id"
        case messageId = "message_id"
        case id
        case sender
        case senderSeat = "sender_seat"
        case kind
        case body
        case ts
        case createdAt = "created_at"
    }

    public var numericMessageId: Int? {
        Int(messageId)
    }

    public init(
        type: String = "room.message",
        taskId: String,
        messageId: String,
        sender: String,
        kind: String = "message",
        body: String = "",
        ts: String = ""
    ) {
        self.type = type
        self.taskId = taskId
        self.messageId = messageId
        self.sender = sender
        self.kind = kind
        self.body = body
        self.ts = ts
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.type = try container.decodeIfPresent(String.self, forKey: .type) ?? "room.message"
        self.taskId = try container.decodeIfPresent(String.self, forKey: .taskId) ?? ""
        if let strId = try? container.decode(String.self, forKey: .messageId) {
            self.messageId = strId
        } else if let intId = try? container.decode(Int.self, forKey: .messageId) {
            self.messageId = String(intId)
        } else if let strId = try? container.decode(String.self, forKey: .id) {
            self.messageId = strId
        } else if let intId = try? container.decode(Int.self, forKey: .id) {
            self.messageId = String(intId)
        } else {
            self.messageId = ""
        }
        let rawSender = try container.decodeIfPresent(String.self, forKey: .sender)
            ?? container.decodeIfPresent(String.self, forKey: .senderSeat)
            ?? ""
        self.sender = rawSender
        self.kind = try container.decodeIfPresent(String.self, forKey: .kind) ?? "message"
        self.body = try container.decodeIfPresent(String.self, forKey: .body) ?? ""
        self.ts = try container.decodeIfPresent(String.self, forKey: .ts)
            ?? container.decodeIfPresent(String.self, forKey: .createdAt)
            ?? ""
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(type, forKey: .type)
        try container.encode(taskId, forKey: .taskId)
        try container.encode(messageId, forKey: .messageId)
        try container.encode(sender, forKey: .sender)
        try container.encode(kind, forKey: .kind)
        try container.encode(body, forKey: .body)
        try container.encode(ts, forKey: .ts)
    }

    public func toLiveWorkerRoomMessage(fallbackId: Int) -> LiveWorkerRoomMessage {
        LiveWorkerRoomMessage(
            id: numericMessageId ?? fallbackId,
            senderSeat: sender,
            kind: kind,
            body: body,
            createdAt: ts
        )
    }
}

/// Per-`dispatch_id` incremental streaming buffer maintained by `LooperStore` from SSE `live_worker.delta`.
public struct LiveWorkerStreamBuffer: Sendable, Equatable {
    public static let maxBufferedTextCharacters: Int = 32_000

    public static func appendBoundedText(
        _ current: String,
        delta: String,
        maxCharacters: Int = maxBufferedTextCharacters
    ) -> String {
        guard !delta.isEmpty else { return current }
        let combined = current + delta
        guard combined.count > maxCharacters else { return combined }
        let prefix = "…\n"
        let keepCount = max(0, maxCharacters - prefix.count)
        return prefix + String(combined.suffix(keepCount))
    }

    public let taskId: String
    public let dispatchId: String
    public var seatKey: String
    public var assistantText: String
    public var thinkingText: String
    public var activeTools: [ChatToolActivity]
    public var liveEvents: [LiveWorkerEvent]
    public var lastError: String?
    public var isDone: Bool
    public var updatedAt: String
    public var nextSyntheticSeq: Int

    public init(
        taskId: String,
        dispatchId: String,
        seatKey: String,
        assistantText: String = "",
        thinkingText: String = "",
        activeTools: [ChatToolActivity] = [],
        liveEvents: [LiveWorkerEvent] = [],
        lastError: String? = nil,
        isDone: Bool = false,
        updatedAt: String = "",
        nextSyntheticSeq: Int = 10_000
    ) {
        self.taskId = taskId
        self.dispatchId = dispatchId
        self.seatKey = seatKey
        self.assistantText = assistantText
        self.thinkingText = thinkingText
        self.activeTools = activeTools
        self.liveEvents = liveEvents
        self.lastError = lastError
        self.isDone = isDone
        self.updatedAt = updatedAt
        self.nextSyntheticSeq = nextSyntheticSeq
    }

    /// Applies one incremental `live_worker.delta` frame in place without any HTTP refetch.
    public mutating func apply(_ delta: LiveWorkerDeltaEvent, maxBufferedEvents: Int = 200) {
        if !delta.seatKey.isEmpty {
            seatKey = delta.seatKey
        }
        if !delta.ts.isEmpty {
            updatedAt = delta.ts
        }

        let seqFromMeta = delta.meta["seq"]?.intValue
        let assignedSeq: Int
        if let seqFromMeta, seqFromMeta > 0 {
            assignedSeq = seqFromMeta
            nextSyntheticSeq = max(nextSyntheticSeq, seqFromMeta + 1)
        } else {
            assignedSeq = nextSyntheticSeq
            nextSyntheticSeq += 1
        }

        switch delta.kind.lowercased() {
        case "assistant":
            isDone = false
            guard !delta.text.isEmpty else { break }
            assistantText = Self.appendBoundedText(assistantText, delta: delta.text)
            if let last = liveEvents.last, last.kind == "assistant", seqFromMeta == nil {
                liveEvents[liveEvents.count - 1] = LiveWorkerEvent(
                    seq: last.seq,
                    kind: "assistant",
                    text: Self.appendBoundedText(last.text, delta: delta.text),
                    createdAt: delta.ts.isEmpty ? last.createdAt : delta.ts
                )
            } else {
                liveEvents.append(
                    LiveWorkerEvent(seq: assignedSeq, kind: "assistant", text: delta.text, createdAt: delta.ts)
                )
            }
        case "thinking":
            isDone = false
            guard !delta.text.isEmpty else { break }
            thinkingText = Self.appendBoundedText(thinkingText, delta: delta.text)
        case "tool_start":
            isDone = false
            let toolUseId = delta.meta["tool_use_id"]?.stringValue ?? "tool-\(assignedSeq)"
            let toolName = delta.meta["name"]?.stringValue ?? (delta.text.isEmpty ? "tool" : delta.text)
            let toolLabel = delta.meta["label"]?.stringValue ?? (delta.text.isEmpty ? toolName : delta.text)
            if let existingIndex = activeTools.firstIndex(where: { $0.id == toolUseId }) {
                activeTools[existingIndex].label = toolLabel
                activeTools[existingIndex].isRunning = true
                activeTools[existingIndex].isError = false
            } else {
                activeTools.append(
                    ChatToolActivity(id: toolUseId, name: toolName, label: toolLabel, isRunning: true, isError: false)
                )
            }
            liveEvents.append(
                LiveWorkerEvent(seq: assignedSeq, kind: "tool_start", text: toolLabel, createdAt: delta.ts)
            )
        case "tool_end":
            let toolUseId = delta.meta["tool_use_id"]?.stringValue
            let toolName = delta.meta["name"]?.stringValue ?? delta.text
            let isError = delta.meta["is_error"]?.boolValue ?? false
            if let toolUseId, let idx = activeTools.firstIndex(where: { $0.id == toolUseId }) {
                activeTools[idx].isRunning = false
                activeTools[idx].isError = isError
            } else if let idx = activeTools.lastIndex(where: { $0.isRunning && $0.name == toolName }) {
                activeTools[idx].isRunning = false
                activeTools[idx].isError = isError
            } else if !toolName.isEmpty {
                activeTools.append(
                    ChatToolActivity(
                        id: toolUseId ?? "tool-end-\(assignedSeq)",
                        name: toolName,
                        label: delta.meta["label"]?.stringValue ?? toolName,
                        isRunning: false,
                        isError: isError
                    )
                )
            }
            let summaryText = delta.text.isEmpty ? toolName : delta.text
            liveEvents.append(
                LiveWorkerEvent(
                    seq: assignedSeq,
                    kind: isError ? "error" : "tool",
                    text: summaryText,
                    createdAt: delta.ts
                )
            )
        case "steer":
            liveEvents.append(
                LiveWorkerEvent(seq: assignedSeq, kind: "steer", text: delta.text, createdAt: delta.ts)
            )
        case "done":
            isDone = true
            for idx in activeTools.indices where activeTools[idx].isRunning {
                activeTools[idx].isRunning = false
            }
            if !delta.text.isEmpty {
                liveEvents.append(
                    LiveWorkerEvent(seq: assignedSeq, kind: "done", text: delta.text, createdAt: delta.ts)
                )
            }
        case "error":
            lastError = delta.text
            for idx in activeTools.indices where activeTools[idx].isRunning {
                activeTools[idx].isRunning = false
            }
            liveEvents.append(
                LiveWorkerEvent(seq: assignedSeq, kind: "error", text: delta.text, createdAt: delta.ts)
            )
        default:
            if !delta.text.isEmpty {
                liveEvents.append(
                    LiveWorkerEvent(seq: assignedSeq, kind: delta.kind, text: delta.text, createdAt: delta.ts)
                )
            }
        }

        if liveEvents.count > maxBufferedEvents {
            liveEvents.removeFirst(liveEvents.count - maxBufferedEvents)
        }
    }
}

/// Typed classification of events arriving on `/api/mobile/events` (and `/api/v1/events/stream`).
public enum ServerRealtimeEvent: Sendable, Equatable {
    case connected(eventId: String?)
    case liveWorkerDelta(LiveWorkerDeltaEvent)
    case liveWorkerState(LiveWorkerStateEvent)
    case roomMessage(RoomMessageEvent)
    case taskChanged
    case sessionChanged
    case gateChanged
    case attentionChanged
    case desktopApprovalChanged
    case scheduleChanged
    case systemChanged
    case activity
    case workItemUpdated(WorkItemUpdatedEvent)
    case workItemNeedsYou(WorkItemNeedsYouEvent)
    case automationRunUpdated(AutomationRunUpdatedEvent)
    case contractGateBlocked(ContractGateBlockedEvent)
    case botMailUpdated(BotMailUpdatedEvent)
    case botRoomMessage(BotRoomMessageEvent)
    case taskBoardUpdated(TaskBoardUpdatedEvent)
    case unknown(String)

    private struct EnvelopeTypeDTO: Decodable {
        let type: String?
        let event_id: String?
    }

    public static func decode(from sseEvent: SSEEvent) -> ServerRealtimeEvent {
        let envelope = try? sseEvent.decodeJSON(EnvelopeTypeDTO.self)
        let outerEvent = sseEvent.event.trimmingCharacters(in: .whitespacesAndNewlines)
        let innerType = envelope?.type?.trimmingCharacters(in: .whitespacesAndNewlines)

        // `/api/mobile/events` wraps every replayed and live frame in `event: activity`,
        // placing the actual topic inside the JSON `type` field. Unwrap known business
        // topics while preserving `.activity` fallback for generic activity frames.
        if outerEvent == "activity" {
            if let innerType, !innerType.isEmpty, innerType != "activity",
               let decoded = decodeKnownTopic(innerType, from: sseEvent, envelope: envelope) {
                return decoded
            }
            return .activity
        }

        let topic: String
        if !outerEvent.isEmpty && outerEvent != "message" {
            topic = outerEvent
        } else if let innerType, !innerType.isEmpty {
            topic = innerType
        } else {
            topic = outerEvent
        }

        if topic == "activity" {
            return .activity
        }
        if let decoded = decodeKnownTopic(topic, from: sseEvent, envelope: envelope) {
            return decoded
        }
        return .unknown(topic)
    }

    private static func decodeKnownTopic(
        _ topic: String,
        from sseEvent: SSEEvent,
        envelope: EnvelopeTypeDTO?
    ) -> ServerRealtimeEvent? {
        switch topic {
        case "connected":
            return .connected(eventId: envelope?.event_id ?? sseEvent.id)
        case "live_worker.delta":
            if let decoded = try? sseEvent.decodeJSON(LiveWorkerDeltaEvent.self) {
                return .liveWorkerDelta(decoded)
            }
            return .unknown(topic)
        case "live_worker.state":
            if let decoded = try? sseEvent.decodeJSON(LiveWorkerStateEvent.self) {
                return .liveWorkerState(decoded)
            }
            return .unknown(topic)
        case "room.message":
            if let decoded = try? sseEvent.decodeJSON(RoomMessageEvent.self) {
                return .roomMessage(decoded)
            }
            return .unknown(topic)
        case "task.changed":
            return .taskChanged
        case "session.changed", "session_routing.changed", "fleet.changed":
            return .sessionChanged
        case "gate.changed":
            return .gateChanged
        case "attention.changed":
            return .attentionChanged
        case "desktop_approval.changed":
            return .desktopApprovalChanged
        case "schedule.changed":
            return .scheduleChanged
        case "system.changed":
            return .systemChanged
        case "work_item.updated":
            let decoded = (try? sseEvent.decodeJSON(WorkItemUpdatedEvent.self)) ?? WorkItemUpdatedEvent()
            return .workItemUpdated(decoded)
        case "work_item.needs_you":
            let decoded = (try? sseEvent.decodeJSON(WorkItemNeedsYouEvent.self)) ?? WorkItemNeedsYouEvent()
            return .workItemNeedsYou(decoded)
        case "automation.run_updated":
            let decoded = (try? sseEvent.decodeJSON(AutomationRunUpdatedEvent.self)) ?? AutomationRunUpdatedEvent()
            return .automationRunUpdated(decoded)
        case "contract_gate.blocked":
            let decoded = (try? sseEvent.decodeJSON(ContractGateBlockedEvent.self)) ?? ContractGateBlockedEvent()
            return .contractGateBlocked(decoded)
        case "bot_mail.updated":
            let decoded = sseEvent.decodeBotMailUpdatedEvent() ?? BotMailUpdatedEvent()
            return .botMailUpdated(decoded)
        case "bot_room.message":
            let decoded = sseEvent.decodeBotRoomMessageEvent() ?? BotRoomMessageEvent()
            return .botRoomMessage(decoded)
        case "dashboard.task_board.updated":
            let decoded = sseEvent.decodeTaskBoardUpdatedEvent() ?? TaskBoardUpdatedEvent()
            return .taskBoardUpdated(decoded)
        default:
            return nil
        }
    }
}
