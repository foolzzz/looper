import Foundation

/// Represents the read-only fetch state of an optional or version-gated server capability.
public enum OptionalCapabilityResult<Value: Sendable & Equatable>: Sendable, Equatable {
    case available(Value)
    case unsupported
    case failed(String)

    public var value: Value? {
        if case .available(let value) = self {
            return value
        }
        return nil
    }

    public var isUnsupported: Bool {
        if case .unsupported = self {
            return true
        }
        return false
    }

    public var errorMessage: String? {
        if case .failed(let message) = self {
            return message
        }
        return nil
    }
}

// MARK: - Intelligence Loop Snapshot (`/api/v1/metrics/intelligence_loop`)

public struct IntelligenceTaskQuality: Codable, Sendable, Equatable {
    public let firstPassRate: Double?
    public let meanAttemptsPerAccepted: Double?
    public let costPerCompletedTaskUsd: Double?
    public let costStatus: String
    public let unpricedRunsTotal: Int
    public let unpricedRunsRate: Double
    public let unpricedByCause: [String: Int]

    public init(
        firstPassRate: Double? = nil,
        meanAttemptsPerAccepted: Double? = nil,
        costPerCompletedTaskUsd: Double? = nil,
        costStatus: String = "unknown",
        unpricedRunsTotal: Int = 0,
        unpricedRunsRate: Double = 0,
        unpricedByCause: [String: Int] = [:]
    ) {
        self.firstPassRate = firstPassRate
        self.meanAttemptsPerAccepted = meanAttemptsPerAccepted
        self.costPerCompletedTaskUsd = costPerCompletedTaskUsd
        self.costStatus = costStatus
        self.unpricedRunsTotal = unpricedRunsTotal
        self.unpricedRunsRate = unpricedRunsRate
        self.unpricedByCause = unpricedByCause
    }

    private enum CodingKeys: String, CodingKey {
        case firstPassRate = "first_pass_rate"
        case meanAttemptsPerAccepted = "mean_attempts_per_accepted"
        case costPerCompletedTask = "cost_per_completed_task"
        case unpricedRuns = "unpriced_runs"
    }

    private struct FirstPassBox: Decodable {
        let insufficient: Bool?
        let n: Int?
        let rate: Double?
        let value: Double?
        let ratio: Double?
    }

    private struct AttemptsBox: Decodable {
        let n: Int?
        let mean: Double?
    }

    private struct CostBasisBox: Decodable {
        let mean_usd: Double?
        let cost_status: String?
    }

    private struct CostMapBox: Decodable {
        let provider_priced: CostBasisBox?
        let equivalent: CostBasisBox?
    }

    private struct UnpricedBox: Decodable {
        let total: Int?
        let rate: Double?
        let by_cause: [String: Int]?
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)

        if let directRate = try? container.decodeIfPresent(Double.self, forKey: .firstPassRate) {
            self.firstPassRate = directRate
        } else if let box = try? container.decodeIfPresent(FirstPassBox.self, forKey: .firstPassRate) {
            if box.insufficient == true || (box.n ?? 0) <= 0 {
                self.firstPassRate = nil
            } else {
                self.firstPassRate = box.rate ?? box.value ?? box.ratio
            }
        } else {
            self.firstPassRate = nil
        }

        if let directMean = try? container.decodeIfPresent(Double.self, forKey: .meanAttemptsPerAccepted) {
            self.meanAttemptsPerAccepted = directMean
        } else if let box = try? container.decodeIfPresent(AttemptsBox.self, forKey: .meanAttemptsPerAccepted) {
            self.meanAttemptsPerAccepted = box.mean
        } else {
            self.meanAttemptsPerAccepted = nil
        }

        if let directCost = try? container.decodeIfPresent(Double.self, forKey: .costPerCompletedTask) {
            self.costPerCompletedTaskUsd = directCost
            self.costStatus = "known"
        } else if let costMap = try? container.decodeIfPresent(CostMapBox.self, forKey: .costPerCompletedTask) {
            let primary = costMap.provider_priced ?? costMap.equivalent
            self.costPerCompletedTaskUsd = primary?.mean_usd
            self.costStatus = primary?.cost_status ?? (primary?.mean_usd != nil ? "known" : "unknown")
        } else {
            self.costPerCompletedTaskUsd = nil
            self.costStatus = "unknown"
        }

        if let unpriced = try? container.decodeIfPresent(UnpricedBox.self, forKey: .unpricedRuns) {
            self.unpricedRunsTotal = max(0, unpriced.total ?? 0)
            self.unpricedRunsRate = max(0, unpriced.rate ?? 0)
            self.unpricedByCause = unpriced.by_cause ?? [:]
        } else {
            self.unpricedRunsTotal = 0
            self.unpricedRunsRate = 0
            self.unpricedByCause = [:]
        }
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encodeIfPresent(firstPassRate, forKey: .firstPassRate)
        try container.encodeIfPresent(meanAttemptsPerAccepted, forKey: .meanAttemptsPerAccepted)
        try container.encodeIfPresent(costPerCompletedTaskUsd, forKey: .costPerCompletedTask)
    }
}

public struct IntelligenceBotMemory: Codable, Sendable, Equatable {
    public let hitRate: Double?
    public let eligibleTurns: Int
    public let injectedTurns: Int
    public let guardrailBlockedTotal: Int
    public let tidyUndoRate: Double

    public init(
        hitRate: Double? = nil,
        eligibleTurns: Int = 0,
        injectedTurns: Int = 0,
        guardrailBlockedTotal: Int = 0,
        tidyUndoRate: Double = 0
    ) {
        self.hitRate = hitRate
        self.eligibleTurns = eligibleTurns
        self.injectedTurns = injectedTurns
        self.guardrailBlockedTotal = guardrailBlockedTotal
        self.tidyUndoRate = tidyUndoRate
    }

    private enum CodingKeys: String, CodingKey {
        case hitRate = "hit_rate"
        case guardrails
        case guardrailCounts = "guardrail_counts"
        case tidyUp = "tidy_up"
        case tidyUndoRate = "tidy_undo_rate"
    }

    private struct HitRateBox: Decodable {
        let eligible_turns: Int?
        let injected_turns: Int?
        let ratio: Double?
        let rate: Double?
    }

    private struct GuardrailsBox: Decodable {
        let total_events: Int?
    }

    private struct TidyUpBox: Decodable {
        let undo_rate: Double?
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)

        if let directHit = try? container.decodeIfPresent(Double.self, forKey: .hitRate) {
            self.hitRate = directHit
            self.eligibleTurns = 0
            self.injectedTurns = 0
        } else if let box = try? container.decodeIfPresent(HitRateBox.self, forKey: .hitRate) {
            let eligible = max(0, box.eligible_turns ?? 0)
            let injected = max(0, box.injected_turns ?? 0)
            self.eligibleTurns = eligible
            self.injectedTurns = injected
            self.hitRate = eligible > 0 ? (box.ratio ?? box.rate) : nil
        } else {
            self.hitRate = nil
            self.eligibleTurns = 0
            self.injectedTurns = 0
        }

        if let gBox = try? container.decodeIfPresent(GuardrailsBox.self, forKey: .guardrails) {
            self.guardrailBlockedTotal = max(0, gBox.total_events ?? 0)
        } else if let counts = try? container.decodeIfPresent([String: Int].self, forKey: .guardrailCounts) {
            self.guardrailBlockedTotal = counts.values.reduce(0, +)
        } else {
            self.guardrailBlockedTotal = 0
        }

        if let tidyBox = try? container.decodeIfPresent(TidyUpBox.self, forKey: .tidyUp) {
            self.tidyUndoRate = max(0, tidyBox.undo_rate ?? 0)
        } else {
            self.tidyUndoRate = max(0, (try? container.decodeIfPresent(Double.self, forKey: .tidyUndoRate)) ?? 0)
        }
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encodeIfPresent(hitRate, forKey: .hitRate)
        try container.encode(tidyUndoRate, forKey: .tidyUndoRate)
    }
}

public struct IntelligenceSmartRoutingHealth: Codable, Sendable, Equatable {
    public let routedTurns: Int
    public let fastShare: Double
    public let activeOpenCircuits: Int
    public let circuitBreaksInWindow: Int
    public let estimatedSavingsUsd: Double

    public init(
        routedTurns: Int = 0,
        fastShare: Double = 0,
        activeOpenCircuits: Int = 0,
        circuitBreaksInWindow: Int = 0,
        estimatedSavingsUsd: Double = 0
    ) {
        self.routedTurns = routedTurns
        self.fastShare = fastShare
        self.activeOpenCircuits = activeOpenCircuits
        self.circuitBreaksInWindow = circuitBreaksInWindow
        self.estimatedSavingsUsd = estimatedSavingsUsd
    }

    private enum CodingKeys: String, CodingKey {
        case routedTurns = "routed_turns"
        case fastShare = "fast_share"
        case activeOpenCircuits = "active_open_circuits"
        case circuitBreaksInWindow = "circuit_breaks_in_window"
        case estimatedSavingsUsd = "estimated_savings_usd"
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.routedTurns = max(0, (try? container.decodeIfPresent(Int.self, forKey: .routedTurns)) ?? 0)
        self.fastShare = max(0, (try? container.decodeIfPresent(Double.self, forKey: .fastShare)) ?? 0)
        self.activeOpenCircuits = max(0, (try? container.decodeIfPresent(Int.self, forKey: .activeOpenCircuits)) ?? 0)
        self.circuitBreaksInWindow = max(0, (try? container.decodeIfPresent(Int.self, forKey: .circuitBreaksInWindow)) ?? 0)
        self.estimatedSavingsUsd = max(0, (try? container.decodeIfPresent(Double.self, forKey: .estimatedSavingsUsd)) ?? 0)
    }
}

public struct IntelligenceLoopSnapshot: Codable, Sendable, Equatable {
    public let days: Int
    public let taskQuality: IntelligenceTaskQuality
    public let botMemory: IntelligenceBotMemory
    public let smartRoutingHealth: IntelligenceSmartRoutingHealth

    public init(
        days: Int = 7,
        taskQuality: IntelligenceTaskQuality = IntelligenceTaskQuality(),
        botMemory: IntelligenceBotMemory = IntelligenceBotMemory(),
        smartRoutingHealth: IntelligenceSmartRoutingHealth = IntelligenceSmartRoutingHealth()
    ) {
        self.days = days
        self.taskQuality = taskQuality
        self.botMemory = botMemory
        self.smartRoutingHealth = smartRoutingHealth
    }

    private enum CodingKeys: String, CodingKey {
        case days
        case taskQuality = "task_quality"
        case botMemory = "bot_memory"
        case smartRoutingHealth = "smart_routing_health"
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.days = max(1, (try? container.decodeIfPresent(Int.self, forKey: .days)) ?? 7)
        self.taskQuality = (try? container.decodeIfPresent(IntelligenceTaskQuality.self, forKey: .taskQuality)) ?? IntelligenceTaskQuality()
        self.botMemory = (try? container.decodeIfPresent(IntelligenceBotMemory.self, forKey: .botMemory)) ?? IntelligenceBotMemory()
        self.smartRoutingHealth = (try? container.decodeIfPresent(IntelligenceSmartRoutingHealth.self, forKey: .smartRoutingHealth)) ?? IntelligenceSmartRoutingHealth()
    }
}

// MARK: - Mode C Desktop Doctor Snapshot (`/api/v1/browser/desktop_doctor`)

public struct DesktopDoctorCheckItem: Identifiable, Codable, Sendable, Equatable {
    public let id: String
    public let status: String
    public let ok: Bool
    public let detail: String
    public let remediation: String?

    public init(
        id: String,
        status: String,
        ok: Bool,
        detail: String = "",
        remediation: String? = nil
    ) {
        self.id = id
        self.status = status
        self.ok = ok
        self.detail = detail
        self.remediation = remediation
    }

    private enum CodingKeys: String, CodingKey {
        case id
        case status
        case ok
        case detail
        case remediation
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.id = (try? container.decodeIfPresent(String.self, forKey: .id)) ?? "unknown"
        let decodedOk = (try? container.decodeIfPresent(Bool.self, forKey: .ok)) ?? false
        self.ok = decodedOk
        self.status = (try? container.decodeIfPresent(String.self, forKey: .status)) ?? (decodedOk ? "pass" : "fail")
        self.detail = (try? container.decodeIfPresent(String.self, forKey: .detail)) ?? ""
        self.remediation = try? container.decodeIfPresent(String.self, forKey: .remediation)
    }
}

public struct DesktopDoctorSnapshot: Codable, Sendable, Equatable {
    public let ok: Bool
    public let label: String
    public let platform: String
    public let checks: [DesktopDoctorCheckItem]
    public let remediation: [String]

    public var passedCount: Int {
        checks.filter(\.ok).count
    }

    public var totalCount: Int {
        checks.count
    }

    public var failedChecks: [DesktopDoctorCheckItem] {
        checks.filter { !$0.ok }
    }

    public init(
        ok: Bool,
        label: String = "",
        platform: String = "",
        checks: [DesktopDoctorCheckItem] = [],
        remediation: [String] = []
    ) {
        self.ok = ok
        self.label = label
        self.platform = platform
        self.checks = checks
        self.remediation = remediation
    }

    private enum CodingKeys: String, CodingKey {
        case ok
        case label
        case platform
        case checks
        case remediation
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.ok = (try? container.decodeIfPresent(Bool.self, forKey: .ok)) ?? false
        self.label = (try? container.decodeIfPresent(String.self, forKey: .label)) ?? ""
        self.platform = (try? container.decodeIfPresent(String.self, forKey: .platform)) ?? ""
        self.checks = (try? container.decodeIfPresent([DesktopDoctorCheckItem].self, forKey: .checks)) ?? []
        self.remediation = (try? container.decodeIfPresent([String].self, forKey: .remediation)) ?? []
    }
}
