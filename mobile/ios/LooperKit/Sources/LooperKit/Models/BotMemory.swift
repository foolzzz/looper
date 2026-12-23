import Foundation

// MARK: - Generic JSON Value for Guardrail / Tidy Metadata

/// Lossless `Sendable` JSON value used for unstructured metadata in Bot Memory payloads
/// (`writers`, `tombstones`, `guardrail_events`, `actions`, `skipped_actions`).
public enum BotMemoryJSONValue: Codable, Sendable, Equatable {
    case string(String)
    case int(Int)
    case double(Double)
    case bool(Bool)
    case array([BotMemoryJSONValue])
    case object([String: BotMemoryJSONValue])
    case null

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
        } else if let arrayVal = try? container.decode([BotMemoryJSONValue].self) {
            self = .array(arrayVal)
        } else if let objectVal = try? container.decode([String: BotMemoryJSONValue].self) {
            self = .object(objectVal)
        } else {
            self = .null
        }
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.singleValueContainer()
        switch self {
        case .string(let value):
            try container.encode(value)
        case .int(let value):
            try container.encode(value)
        case .double(let value):
            try container.encode(value)
        case .bool(let value):
            try container.encode(value)
        case .array(let value):
            try container.encode(value)
        case .object(let value):
            try container.encode(value)
        case .null:
            try container.encodeNil()
        }
    }

    public var stringValue: String? {
        if case .string(let value) = self { return value }
        return nil
    }

    public var intValue: Int? {
        if case .int(let value) = self { return value }
        return nil
    }

    public var boolValue: Bool? {
        if case .bool(let value) = self { return value }
        return nil
    }

    public var arrayValue: [BotMemoryJSONValue]? {
        if case .array(let value) = self { return value }
        return nil
    }

    public var objectValue: [String: BotMemoryJSONValue]? {
        if case .object(let value) = self { return value }
        return nil
    }

    /// Compact single-line representation for UI summaries and disclosures.
    public var compactDescription: String {
        switch self {
        case .string(let value):
            return value
        case .int(let value):
            return String(value)
        case .double(let value):
            return String(value)
        case .bool(let value):
            return value ? "true" : "false"
        case .array(let items):
            return items.map(\.compactDescription).joined(separator: ", ")
        case .object(let map):
            return map.keys.sorted().map { key in
                "\(key)=\(map[key]?.compactDescription ?? "null")"
            }.joined(separator: " · ")
        case .null:
            return "null"
        }
    }
}

// MARK: - 4-Tier Classification & Conflict Payload

/// Logical memory tier for a Bot operational memory document.
public enum BotMemoryTier: String, Codable, Sendable, Equatable, CaseIterable {
    case tier1Soul = "tier1_soul"
    case tier2HotMemory = "tier2_hot_memory"
    case tier3Topic = "tier3_topic"
    case tier4Archive = "tier4_archive"
    case unknown

    public init(from decoder: any Decoder) throws {
        let raw = (try? decoder.singleValueContainer().decode(String.self)) ?? ""
        self = BotMemoryTier(rawValue: raw) ?? .unknown
    }

    public var isReadOnly: Bool {
        self == .tier1Soul
    }

    public static func infer(fromDocKey docKey: String) -> BotMemoryTier {
        switch docKey {
        case "SOUL.md":
            return .tier1Soul
        case "MEMORY.md":
            return .tier2HotMemory
        case "memory/archive.md":
            return .tier4Archive
        default:
            if docKey.hasPrefix("memory/") && docKey.hasSuffix(".md") {
                return .tier3Topic
            }
            return .unknown
        }
    }
}

/// Structured HTTP 409 conflict details returned by `POST /api/v1/bots/memories/update`
/// when optimistic locking (`expected_version` / `expected_sha256`) or burst barrier rejects a write.
public struct BotMemoryConflict: Codable, Sendable, Equatable {
    public let reason: String
    public let currentVersion: Int?
    public let currentSha256: String?
    public let lastWriter: String?
    public let message: String

    enum CodingKeys: String, CodingKey {
        case reason
        case currentVersion = "current_version"
        case currentSha256 = "current_sha256"
        case lastWriter = "last_writer"
        case message
    }

    public init(
        reason: String = "conflict",
        currentVersion: Int? = nil,
        currentSha256: String? = nil,
        lastWriter: String? = nil,
        message: String = ""
    ) {
        self.reason = reason
        self.currentVersion = currentVersion
        self.currentSha256 = currentSha256
        self.lastWriter = lastWriter
        self.message = message
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.reason = (try? container.decodeIfPresent(String.self, forKey: .reason)) ?? "conflict"
        self.currentVersion = try? container.decodeIfPresent(Int.self, forKey: .currentVersion)
        self.currentSha256 = try? container.decodeIfPresent(String.self, forKey: .currentSha256)
        self.lastWriter = try? container.decodeIfPresent(String.self, forKey: .lastWriter)
        self.message = (try? container.decodeIfPresent(String.self, forKey: .message)) ?? ""
    }
}

// MARK: - List (`POST /api/v1/bots/memories/list`)

/// Summary row for a Bot operational memory document.
public struct BotMemorySummary: Identifiable, Codable, Sendable, Equatable {
    public var id: String { "\(botId):\(docKey)" }

    public let botId: String
    public let docKey: String
    public let tier: String
    public let sha256: String
    public let version: Int
    public let chars: Int
    public let lineCount: Int
    public let updatedAt: String?

    enum CodingKeys: String, CodingKey {
        case botId = "bot_id"
        case docKey = "doc_key"
        case tier
        case sha256
        case version
        case chars
        case lineCount = "line_count"
        case updatedAt = "updated_at"
    }

    public var parsedTier: BotMemoryTier {
        BotMemoryTier(rawValue: tier) ?? BotMemoryTier.infer(fromDocKey: docKey)
    }

    public var isReadOnly: Bool {
        docKey == "SOUL.md" || parsedTier.isReadOnly
    }

    public init(
        botId: String,
        docKey: String,
        tier: String = "",
        sha256: String = "",
        version: Int = 0,
        chars: Int = 0,
        lineCount: Int = 0,
        updatedAt: String? = nil
    ) {
        self.botId = botId
        self.docKey = docKey
        self.tier = tier.isEmpty ? BotMemoryTier.infer(fromDocKey: docKey).rawValue : tier
        self.sha256 = sha256
        self.version = version
        self.chars = chars
        self.lineCount = lineCount
        self.updatedAt = updatedAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.botId = (try? container.decodeIfPresent(String.self, forKey: .botId)) ?? ""
        let key = (try? container.decodeIfPresent(String.self, forKey: .docKey)) ?? ""
        self.docKey = key
        let decodedTier = (try? container.decodeIfPresent(String.self, forKey: .tier)) ?? ""
        self.tier = decodedTier.isEmpty ? BotMemoryTier.infer(fromDocKey: key).rawValue : decodedTier
        self.sha256 = (try? container.decodeIfPresent(String.self, forKey: .sha256)) ?? ""
        self.version = (try? container.decodeIfPresent(Int.self, forKey: .version)) ?? 0
        self.chars = (try? container.decodeIfPresent(Int.self, forKey: .chars)) ?? 0
        self.lineCount = (try? container.decodeIfPresent(Int.self, forKey: .lineCount)) ?? 0
        self.updatedAt = try? container.decodeIfPresent(String.self, forKey: .updatedAt)
    }
}

/// Result of `POST /api/v1/bots/memories/list`.
/// When connected to an older Looper server returning HTTP 404 / `not_found`, `supported` is `false`.
public struct BotMemoryListResult: Codable, Sendable, Equatable {
    public let botId: String
    public let mirrorDir: String
    public let documents: [BotMemorySummary]
    public let supported: Bool

    enum CodingKeys: String, CodingKey {
        case botId = "bot_id"
        case mirrorDir = "mirror_dir"
        case documents
    }

    public init(
        botId: String = "",
        mirrorDir: String = "",
        documents: [BotMemorySummary] = [],
        supported: Bool = true
    ) {
        self.botId = botId
        self.mirrorDir = mirrorDir
        self.documents = documents
        self.supported = supported
    }

    public static func unsupported(botId: String) -> BotMemoryListResult {
        BotMemoryListResult(botId: botId, mirrorDir: "", documents: [], supported: false)
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.botId = (try? container.decodeIfPresent(String.self, forKey: .botId)) ?? ""
        self.mirrorDir = (try? container.decodeIfPresent(String.self, forKey: .mirrorDir)) ?? ""
        self.documents = (try? container.decodeIfPresent([BotMemorySummary].self, forKey: .documents)) ?? []
        self.supported = true
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(botId, forKey: .botId)
        try container.encode(mirrorDir, forKey: .mirrorDir)
        try container.encode(documents, forKey: .documents)
    }
}

// MARK: - Get (`POST /api/v1/bots/memories/get`)

/// Full Bot operational memory document including guardrail metadata (`writers`, `tombstones`).
public struct BotMemoryDocument: Identifiable, Codable, Sendable, Equatable {
    public var id: String { "\(botId):\(docKey)" }

    public let botId: String
    public let docKey: String
    public let tier: String
    public let content: String
    public let sha256: String
    public let version: Int
    public let chars: Int
    public let lineCount: Int
    public let writers: [String: BotMemoryJSONValue]
    public let tombstones: [[String: BotMemoryJSONValue]]
    public let lastWriteAt: String?
    public let updatedAt: String?

    enum CodingKeys: String, CodingKey {
        case botId = "bot_id"
        case docKey = "doc_key"
        case tier
        case content
        case sha256
        case version
        case chars
        case lineCount = "line_count"
        case writers
        case tombstones
        case lastWriteAt = "last_write_at"
        case updatedAt = "updated_at"
    }

    public var parsedTier: BotMemoryTier {
        BotMemoryTier(rawValue: tier) ?? BotMemoryTier.infer(fromDocKey: docKey)
    }

    public var isReadOnly: Bool {
        docKey == "SOUL.md" || parsedTier.isReadOnly
    }

    public init(
        botId: String = "",
        docKey: String = "MEMORY.md",
        tier: String = "",
        content: String = "",
        sha256: String = "",
        version: Int = 0,
        chars: Int = 0,
        lineCount: Int = 0,
        writers: [String: BotMemoryJSONValue] = [:],
        tombstones: [[String: BotMemoryJSONValue]] = [],
        lastWriteAt: String? = nil,
        updatedAt: String? = nil
    ) {
        self.botId = botId
        self.docKey = docKey
        self.tier = tier.isEmpty ? BotMemoryTier.infer(fromDocKey: docKey).rawValue : tier
        self.content = content
        self.sha256 = sha256
        self.version = version
        self.chars = chars
        self.lineCount = lineCount
        self.writers = writers
        self.tombstones = tombstones
        self.lastWriteAt = lastWriteAt
        self.updatedAt = updatedAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.botId = (try? container.decodeIfPresent(String.self, forKey: .botId)) ?? ""
        let key = (try? container.decodeIfPresent(String.self, forKey: .docKey)) ?? ""
        self.docKey = key
        let decodedTier = (try? container.decodeIfPresent(String.self, forKey: .tier)) ?? ""
        self.tier = decodedTier.isEmpty ? BotMemoryTier.infer(fromDocKey: key).rawValue : decodedTier
        self.content = (try? container.decodeIfPresent(String.self, forKey: .content)) ?? ""
        self.sha256 = (try? container.decodeIfPresent(String.self, forKey: .sha256)) ?? ""
        self.version = (try? container.decodeIfPresent(Int.self, forKey: .version)) ?? 0
        self.chars = (try? container.decodeIfPresent(Int.self, forKey: .chars)) ?? self.content.count
        self.lineCount = (try? container.decodeIfPresent(Int.self, forKey: .lineCount)) ?? 0
        self.writers = (try? container.decodeIfPresent([String: BotMemoryJSONValue].self, forKey: .writers)) ?? [:]
        self.tombstones = (try? container.decodeIfPresent([[String: BotMemoryJSONValue]].self, forKey: .tombstones)) ?? []
        self.lastWriteAt = try? container.decodeIfPresent(String.self, forKey: .lastWriteAt)
        self.updatedAt = try? container.decodeIfPresent(String.self, forKey: .updatedAt)
    }
}

/// Revision audit entry returned alongside a Bot memory document.
public struct BotMemoryHistoryEntry: Identifiable, Codable, Sendable, Equatable {
    public var id: String { "\(botId):\(docKey):v\(version):\(newSha256)" }

    public let botId: String
    public let docKey: String
    public let version: Int
    public let batchId: String?
    public let prevSha256: String
    public let newSha256: String
    public let actor: String
    public let sourceSession: String?
    public let reason: String
    public let guardrailEvents: [[String: BotMemoryJSONValue]]
    public let undoneAt: String?
    public let createdAt: String?

    enum CodingKeys: String, CodingKey {
        case botId = "bot_id"
        case docKey = "doc_key"
        case version
        case batchId = "batch_id"
        case prevSha256 = "prev_sha256"
        case newSha256 = "new_sha256"
        case actor
        case sourceSession = "source_session"
        case reason
        case guardrailEvents = "guardrail_events"
        case undoneAt = "undone_at"
        case createdAt = "created_at"
    }

    public var isUndone: Bool {
        guard let undoneAt else { return false }
        return !undoneAt.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    public init(
        botId: String = "",
        docKey: String = "",
        version: Int = 0,
        batchId: String? = nil,
        prevSha256: String = "",
        newSha256: String = "",
        actor: String = "system",
        sourceSession: String? = nil,
        reason: String = "",
        guardrailEvents: [[String: BotMemoryJSONValue]] = [],
        undoneAt: String? = nil,
        createdAt: String? = nil
    ) {
        self.botId = botId
        self.docKey = docKey
        self.version = version
        self.batchId = batchId
        self.prevSha256 = prevSha256
        self.newSha256 = newSha256
        self.actor = actor
        self.sourceSession = sourceSession
        self.reason = reason
        self.guardrailEvents = guardrailEvents
        self.undoneAt = undoneAt
        self.createdAt = createdAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.botId = (try? container.decodeIfPresent(String.self, forKey: .botId)) ?? ""
        self.docKey = (try? container.decodeIfPresent(String.self, forKey: .docKey)) ?? ""
        self.version = (try? container.decodeIfPresent(Int.self, forKey: .version)) ?? 0
        self.batchId = try? container.decodeIfPresent(String.self, forKey: .batchId)
        self.prevSha256 = (try? container.decodeIfPresent(String.self, forKey: .prevSha256)) ?? ""
        self.newSha256 = (try? container.decodeIfPresent(String.self, forKey: .newSha256)) ?? ""
        self.actor = (try? container.decodeIfPresent(String.self, forKey: .actor)) ?? "system"
        self.sourceSession = try? container.decodeIfPresent(String.self, forKey: .sourceSession)
        self.reason = (try? container.decodeIfPresent(String.self, forKey: .reason)) ?? ""
        self.guardrailEvents = (try? container.decodeIfPresent([[String: BotMemoryJSONValue]].self, forKey: .guardrailEvents)) ?? []
        self.undoneAt = try? container.decodeIfPresent(String.self, forKey: .undoneAt)
        self.createdAt = try? container.decodeIfPresent(String.self, forKey: .createdAt)
    }
}

/// Result of `POST /api/v1/bots/memories/get`.
public struct BotMemoryGetResult: Codable, Sendable, Equatable {
    public let exists: Bool
    public let document: BotMemoryDocument
    public let history: [BotMemoryHistoryEntry]
    public let supported: Bool

    enum CodingKeys: String, CodingKey {
        case exists
        case document
        case history
    }

    public init(
        exists: Bool = false,
        document: BotMemoryDocument = BotMemoryDocument(),
        history: [BotMemoryHistoryEntry] = [],
        supported: Bool = true
    ) {
        self.exists = exists
        self.document = document
        self.history = history
        self.supported = supported
    }

    public static func unsupported(botId: String, docKey: String) -> BotMemoryGetResult {
        BotMemoryGetResult(
            exists: false,
            document: BotMemoryDocument(botId: botId, docKey: docKey),
            history: [],
            supported: false
        )
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.exists = (try? container.decodeIfPresent(Bool.self, forKey: .exists)) ?? false
        self.document = (try? container.decodeIfPresent(BotMemoryDocument.self, forKey: .document)) ?? BotMemoryDocument()
        self.history = (try? container.decodeIfPresent([BotMemoryHistoryEntry].self, forKey: .history)) ?? []
        self.supported = true
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(exists, forKey: .exists)
        try container.encode(document, forKey: .document)
        try container.encode(history, forKey: .history)
    }
}

// MARK: - Update (`POST /api/v1/bots/memories/update`)

/// Request body for `POST /api/v1/bots/memories/update`.
public struct BotMemoryUpdateRequest: Codable, Sendable, Equatable {
    public let botId: String
    public let docKey: String
    public let content: String
    public let expectedVersion: Int?
    public let expectedSha256: String?
    public let reason: String?

    enum CodingKeys: String, CodingKey {
        case botId = "bot_id"
        case docKey = "doc_key"
        case content
        case expectedVersion = "expected_version"
        case expectedSha256 = "expected_sha256"
        case reason
    }

    public init(
        botId: String,
        docKey: String,
        content: String,
        expectedVersion: Int? = nil,
        expectedSha256: String? = nil,
        reason: String? = nil
    ) {
        self.botId = botId
        self.docKey = docKey
        self.content = content
        self.expectedVersion = expectedVersion
        self.expectedSha256 = expectedSha256
        self.reason = reason
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(botId.trimmingCharacters(in: .whitespacesAndNewlines), forKey: .botId)
        try container.encode(docKey.trimmingCharacters(in: .whitespacesAndNewlines), forKey: .docKey)
        try container.encode(content, forKey: .content)
        if let expectedVersion {
            try container.encode(expectedVersion, forKey: .expectedVersion)
        }
        if let sha = expectedSha256?.trimmingCharacters(in: .whitespacesAndNewlines), !sha.isEmpty {
            try container.encode(sha, forKey: .expectedSha256)
        }
        if let reason = reason?.trimmingCharacters(in: .whitespacesAndNewlines), !reason.isEmpty {
            try container.encode(reason, forKey: .reason)
        }
    }
}

/// Result of `POST /api/v1/bots/memories/update`.
public struct BotMemoryUpdateResult: Codable, Sendable, Equatable {
    public let document: BotMemoryDocument
    public let guardrailEvents: [[String: BotMemoryJSONValue]]

    enum CodingKeys: String, CodingKey {
        case document
        case guardrailEvents = "guardrail_events"
    }

    public init(
        document: BotMemoryDocument = BotMemoryDocument(),
        guardrailEvents: [[String: BotMemoryJSONValue]] = []
    ) {
        self.document = document
        self.guardrailEvents = guardrailEvents
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.document = (try? container.decodeIfPresent(BotMemoryDocument.self, forKey: .document)) ?? BotMemoryDocument()
        self.guardrailEvents = (try? container.decodeIfPresent([[String: BotMemoryJSONValue]].self, forKey: .guardrailEvents)) ?? []
    }
}

// MARK: - Undo (`POST /api/v1/bots/memories/undo`)

/// Request body for `POST /api/v1/bots/memories/undo`.
public struct BotMemoryUndoRequest: Codable, Sendable, Equatable {
    public let botId: String
    public let docKey: String?
    public let targetVersion: Int?
    public let batchId: String?
    public let reason: String?

    enum CodingKeys: String, CodingKey {
        case botId = "bot_id"
        case docKey = "doc_key"
        case targetVersion = "target_version"
        case batchId = "batch_id"
        case reason
    }

    public init(
        botId: String,
        docKey: String? = nil,
        targetVersion: Int? = nil,
        batchId: String? = nil,
        reason: String? = nil
    ) {
        self.botId = botId
        self.docKey = docKey
        self.targetVersion = targetVersion
        self.batchId = batchId
        self.reason = reason
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(botId.trimmingCharacters(in: .whitespacesAndNewlines), forKey: .botId)
        if let docKey = docKey?.trimmingCharacters(in: .whitespacesAndNewlines), !docKey.isEmpty {
            try container.encode(docKey, forKey: .docKey)
        }
        if let targetVersion, targetVersion >= 1 {
            try container.encode(targetVersion, forKey: .targetVersion)
        }
        if let batchId = batchId?.trimmingCharacters(in: .whitespacesAndNewlines), !batchId.isEmpty {
            try container.encode(batchId, forKey: .batchId)
        }
        if let reason = reason?.trimmingCharacters(in: .whitespacesAndNewlines), !reason.isEmpty {
            try container.encode(reason, forKey: .reason)
        }
    }
}

/// Result of `POST /api/v1/bots/memories/undo`.
public struct BotMemoryUndoResult: Codable, Sendable, Equatable {
    public let restoredDocuments: [BotMemoryDocument]
    public let undoneBatchId: String?

    enum CodingKeys: String, CodingKey {
        case restoredDocuments = "restored_documents"
        case undoneBatchId = "undone_batch_id"
    }

    public init(
        restoredDocuments: [BotMemoryDocument] = [],
        undoneBatchId: String? = nil
    ) {
        self.restoredDocuments = restoredDocuments
        self.undoneBatchId = undoneBatchId
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.restoredDocuments = (try? container.decodeIfPresent([BotMemoryDocument].self, forKey: .restoredDocuments)) ?? []
        self.undoneBatchId = try? container.decodeIfPresent(String.self, forKey: .undoneBatchId)
    }
}

// MARK: - Tidy (`POST /api/v1/bots/memories/tidy`)

/// Result of `POST /api/v1/bots/memories/tidy` (preview when `dryRun == true`, or applied batch).
public struct BotMemoryTidyResult: Codable, Sendable, Equatable {
    public let botId: String
    public let dryRun: Bool
    public let applied: Bool
    public let batchId: String?
    public let actions: [[String: BotMemoryJSONValue]]
    public let skippedActions: [[String: BotMemoryJSONValue]]
    public let removedLines: Int
    public let totalLinesBefore: Int
    public let reason: String
    public let supported: Bool

    enum CodingKeys: String, CodingKey {
        case botId = "bot_id"
        case dryRun = "dry_run"
        case applied
        case batchId = "batch_id"
        case actions
        case skippedActions = "skipped_actions"
        case removedLines = "removed_lines"
        case totalLinesBefore = "total_lines_before"
        case reason
    }

    public init(
        botId: String = "",
        dryRun: Bool = true,
        applied: Bool = false,
        batchId: String? = nil,
        actions: [[String: BotMemoryJSONValue]] = [],
        skippedActions: [[String: BotMemoryJSONValue]] = [],
        removedLines: Int = 0,
        totalLinesBefore: Int = 0,
        reason: String = "",
        supported: Bool = true
    ) {
        self.botId = botId
        self.dryRun = dryRun
        self.applied = applied
        self.batchId = batchId
        self.actions = actions
        self.skippedActions = skippedActions
        self.removedLines = removedLines
        self.totalLinesBefore = totalLinesBefore
        self.reason = reason
        self.supported = supported
    }

    public static func unsupported(botId: String) -> BotMemoryTidyResult {
        BotMemoryTidyResult(
            botId: botId,
            dryRun: true,
            applied: false,
            batchId: nil,
            actions: [],
            skippedActions: [],
            removedLines: 0,
            totalLinesBefore: 0,
            reason: "unsupported",
            supported: false
        )
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.botId = (try? container.decodeIfPresent(String.self, forKey: .botId)) ?? ""
        self.dryRun = (try? container.decodeIfPresent(Bool.self, forKey: .dryRun)) ?? true
        self.applied = (try? container.decodeIfPresent(Bool.self, forKey: .applied)) ?? false
        self.batchId = try? container.decodeIfPresent(String.self, forKey: .batchId)
        self.actions = (try? container.decodeIfPresent([[String: BotMemoryJSONValue]].self, forKey: .actions)) ?? []
        self.skippedActions = (try? container.decodeIfPresent([[String: BotMemoryJSONValue]].self, forKey: .skippedActions)) ?? []
        self.removedLines = (try? container.decodeIfPresent(Int.self, forKey: .removedLines)) ?? 0
        self.totalLinesBefore = (try? container.decodeIfPresent(Int.self, forKey: .totalLinesBefore)) ?? 0
        self.reason = (try? container.decodeIfPresent(String.self, forKey: .reason)) ?? ""
        self.supported = true
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(botId, forKey: .botId)
        try container.encode(dryRun, forKey: .dryRun)
        try container.encode(applied, forKey: .applied)
        try container.encodeIfPresent(batchId, forKey: .batchId)
        try container.encode(actions, forKey: .actions)
        try container.encode(skippedActions, forKey: .skippedActions)
        try container.encode(removedLines, forKey: .removedLines)
        try container.encode(totalLinesBefore, forKey: .totalLinesBefore)
        try container.encode(reason, forKey: .reason)
    }
}

// MARK: - Converge (`POST /api/v1/bots/memories/converge`)

/// Result of `POST /api/v1/bots/memories/converge`.
public struct BotMemoryConvergeResult: Codable, Sendable, Equatable {
    public let migratedSpecialists: Int
    public let migratedLessons: Int
    public let migratedScratchpads: Int
    public let botsUpdated: [String]
    public let supported: Bool

    enum CodingKeys: String, CodingKey {
        case migratedSpecialists = "migrated_specialists"
        case migratedLessons = "migrated_lessons"
        case migratedScratchpads = "migrated_scratchpads"
        case botsUpdated = "bots_updated"
    }

    public init(
        migratedSpecialists: Int = 0,
        migratedLessons: Int = 0,
        migratedScratchpads: Int = 0,
        botsUpdated: [String] = [],
        supported: Bool = true
    ) {
        self.migratedSpecialists = migratedSpecialists
        self.migratedLessons = migratedLessons
        self.migratedScratchpads = migratedScratchpads
        self.botsUpdated = botsUpdated
        self.supported = supported
    }

    public static func unsupported() -> BotMemoryConvergeResult {
        BotMemoryConvergeResult(supported: false)
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.migratedSpecialists = (try? container.decodeIfPresent(Int.self, forKey: .migratedSpecialists)) ?? 0
        self.migratedLessons = (try? container.decodeIfPresent(Int.self, forKey: .migratedLessons)) ?? 0
        self.migratedScratchpads = (try? container.decodeIfPresent(Int.self, forKey: .migratedScratchpads)) ?? 0
        self.botsUpdated = (try? container.decodeIfPresent([String].self, forKey: .botsUpdated)) ?? []
        self.supported = true
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(migratedSpecialists, forKey: .migratedSpecialists)
        try container.encode(migratedLessons, forKey: .migratedLessons)
        try container.encode(migratedScratchpads, forKey: .migratedScratchpads)
        try container.encode(botsUpdated, forKey: .botsUpdated)
    }
}
