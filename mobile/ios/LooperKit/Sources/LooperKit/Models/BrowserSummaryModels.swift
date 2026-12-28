import Foundation

// MARK: - Embedded Browser Tab Summary (`/api/v1/browser/embedded_tabs_list`)

public struct EmbeddedBrowserTabSummary: Identifiable, Codable, Sendable, Equatable {
    public var id: String { tabId }

    public let tabId: String
    public let worktreeKey: String
    public let taskId: String?
    public let url: String
    public let title: String
    public let ownerMode: String
    public let state: String
    public let updatedAt: String?

    public init(
        tabId: String,
        worktreeKey: String = "",
        taskId: String? = nil,
        url: String = "",
        title: String = "",
        ownerMode: String = "agent",
        state: String = "open",
        updatedAt: String? = nil
    ) {
        self.tabId = tabId
        self.worktreeKey = worktreeKey
        self.taskId = taskId
        self.url = url
        self.title = title
        self.ownerMode = ownerMode
        self.state = state
        self.updatedAt = updatedAt
    }

    private enum CodingKeys: String, CodingKey {
        case tabId = "tab_id"
        case worktreeKey = "worktree_key"
        case taskId = "task_id"
        case currentUrl = "current_url"
        case url
        case pageTitle = "page_title"
        case title
        case ownerMode = "owner_mode"
        case humanControl = "human_control"
        case state
        case updatedAt = "updated_at"
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.tabId = (try? container.decodeIfPresent(String.self, forKey: .tabId)) ?? ""
        self.worktreeKey = (try? container.decodeIfPresent(String.self, forKey: .worktreeKey)) ?? ""
        self.taskId = try? container.decodeIfPresent(String.self, forKey: .taskId)
        let currentUrl = try? container.decodeIfPresent(String.self, forKey: .currentUrl)
        let fallbackUrl = try? container.decodeIfPresent(String.self, forKey: .url)
        self.url = currentUrl ?? fallbackUrl ?? ""
        let pageTitle = try? container.decodeIfPresent(String.self, forKey: .pageTitle)
        let fallbackTitle = try? container.decodeIfPresent(String.self, forKey: .title)
        self.title = pageTitle ?? fallbackTitle ?? ""
        if let mode = try? container.decodeIfPresent(String.self, forKey: .ownerMode), !mode.isEmpty {
            self.ownerMode = mode
        } else if let human = try? container.decodeIfPresent(Bool.self, forKey: .humanControl) {
            self.ownerMode = human ? "human" : "agent"
        } else {
            self.ownerMode = "agent"
        }
        self.state = (try? container.decodeIfPresent(String.self, forKey: .state)) ?? "open"
        self.updatedAt = try? container.decodeIfPresent(String.self, forKey: .updatedAt)
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(tabId, forKey: .tabId)
        try container.encode(worktreeKey, forKey: .worktreeKey)
        try container.encodeIfPresent(taskId, forKey: .taskId)
        try container.encode(url, forKey: .currentUrl)
        try container.encode(title, forKey: .pageTitle)
        try container.encode(ownerMode, forKey: .ownerMode)
        try container.encode(state, forKey: .state)
        try container.encodeIfPresent(updatedAt, forKey: .updatedAt)
    }
}

// MARK: - Browser Annotation Summary (`/api/v1/browser/annotation_list`)

public struct BrowserAnnotationSummary: Identifiable, Codable, Sendable, Equatable {
    public var id: String { annotationId }

    public let annotationId: String
    public let tabId: String
    public let worktreeKey: String
    public let status: String
    public let severity: String
    public let selector: String
    public let note: String
    public let pageUrl: String
    public let createdAt: String?

    public var isOpen: Bool {
        status == "open"
    }

    public init(
        annotationId: String,
        tabId: String = "",
        worktreeKey: String = "",
        status: String = "open",
        severity: String = "ux",
        selector: String = "",
        note: String = "",
        pageUrl: String = "",
        createdAt: String? = nil
    ) {
        self.annotationId = annotationId
        self.tabId = tabId
        self.worktreeKey = worktreeKey
        self.status = status
        self.severity = severity
        self.selector = selector
        self.note = note
        self.pageUrl = pageUrl
        self.createdAt = createdAt
    }

    private enum CodingKeys: String, CodingKey {
        case annotationId = "annotation_id"
        case tabId = "tab_id"
        case worktreeKey = "worktree_key"
        case status
        case severity
        case cssSelector = "css_selector"
        case selector
        case commentText = "comment_text"
        case note
        case pageUrl = "page_url"
        case createdAt = "created_at"
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.annotationId = (try? container.decodeIfPresent(String.self, forKey: .annotationId)) ?? ""
        self.tabId = (try? container.decodeIfPresent(String.self, forKey: .tabId)) ?? ""
        self.worktreeKey = (try? container.decodeIfPresent(String.self, forKey: .worktreeKey)) ?? ""
        self.status = (try? container.decodeIfPresent(String.self, forKey: .status)) ?? "open"
        self.severity = (try? container.decodeIfPresent(String.self, forKey: .severity)) ?? "ux"
        let cssSelector = try? container.decodeIfPresent(String.self, forKey: .cssSelector)
        let fallbackSelector = try? container.decodeIfPresent(String.self, forKey: .selector)
        self.selector = cssSelector ?? fallbackSelector ?? ""
        let commentText = try? container.decodeIfPresent(String.self, forKey: .commentText)
        let fallbackNote = try? container.decodeIfPresent(String.self, forKey: .note)
        self.note = commentText ?? fallbackNote ?? ""
        self.pageUrl = (try? container.decodeIfPresent(String.self, forKey: .pageUrl)) ?? ""
        self.createdAt = try? container.decodeIfPresent(String.self, forKey: .createdAt)
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(annotationId, forKey: .annotationId)
        try container.encode(tabId, forKey: .tabId)
        try container.encode(worktreeKey, forKey: .worktreeKey)
        try container.encode(status, forKey: .status)
        try container.encode(severity, forKey: .severity)
        try container.encode(selector, forKey: .cssSelector)
        try container.encode(note, forKey: .commentText)
        try container.encode(pageUrl, forKey: .pageUrl)
        try container.encodeIfPresent(createdAt, forKey: .createdAt)
    }
}

// MARK: - Browser Verification Summary (`/api/v1/browser/verify_list` & `verify_get`)

public struct BrowserVerificationSummary: Identifiable, Codable, Sendable, Equatable {
    public var id: String { runId }

    public let runId: String
    public let tabId: String
    public let taskId: String?
    public let verdict: String
    public let consoleErrorCount: Int
    public let network5xxCount: Int
    public let assertionsTotal: Int
    public let assertionsPassed: Int
    public let verifiedAt: String?

    public var isPassing: Bool {
        verdict == "pass"
    }

    public init(
        runId: String,
        tabId: String = "",
        taskId: String? = nil,
        verdict: String = "error",
        consoleErrorCount: Int = 0,
        network5xxCount: Int = 0,
        assertionsTotal: Int = 0,
        assertionsPassed: Int = 0,
        verifiedAt: String? = nil
    ) {
        self.runId = runId
        self.tabId = tabId
        self.taskId = taskId
        self.verdict = verdict
        self.consoleErrorCount = consoleErrorCount
        self.network5xxCount = network5xxCount
        self.assertionsTotal = assertionsTotal
        self.assertionsPassed = assertionsPassed
        self.verifiedAt = verifiedAt
    }

    private enum CodingKeys: String, CodingKey {
        case runId = "run_id"
        case tabId = "tab_id"
        case taskId = "task_id"
        case verdict
        case consoleErrorCount = "console_error_cnt"
        case network5xxCount = "network_5xx_cnt"
        case networkErrorCount = "network_error_cnt"
        case assertionsTotal = "assertions_total"
        case assertionsPassed = "assertions_passed"
        case summaryJson = "summary_json"
        case verifiedAt = "verified_at"
        case createdAt = "created_at"
    }

    private struct SummaryJsonBox: Decodable {
        let network_5xx_cnt: Int?
        let assertions_total: Int?
        let assertions_passed: Int?
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let summaryBox = try? container.decodeIfPresent(SummaryJsonBox.self, forKey: .summaryJson)

        self.runId = (try? container.decodeIfPresent(String.self, forKey: .runId)) ?? ""
        self.tabId = (try? container.decodeIfPresent(String.self, forKey: .tabId)) ?? ""
        self.taskId = try? container.decodeIfPresent(String.self, forKey: .taskId)
        self.verdict = (try? container.decodeIfPresent(String.self, forKey: .verdict)) ?? "error"
        self.consoleErrorCount = max(0, (try? container.decodeIfPresent(Int.self, forKey: .consoleErrorCount)) ?? 0)
        let direct5xx = try? container.decodeIfPresent(Int.self, forKey: .network5xxCount)
        let fallbackNet = try? container.decodeIfPresent(Int.self, forKey: .networkErrorCount)
        self.network5xxCount = max(0, direct5xx ?? summaryBox?.network_5xx_cnt ?? fallbackNet ?? 0)
        let directTotal = try? container.decodeIfPresent(Int.self, forKey: .assertionsTotal)
        let directPassed = try? container.decodeIfPresent(Int.self, forKey: .assertionsPassed)
        self.assertionsTotal = max(0, directTotal ?? summaryBox?.assertions_total ?? 0)
        self.assertionsPassed = max(0, directPassed ?? summaryBox?.assertions_passed ?? 0)
        let vAt = try? container.decodeIfPresent(String.self, forKey: .verifiedAt)
        let cAt = try? container.decodeIfPresent(String.self, forKey: .createdAt)
        self.verifiedAt = vAt ?? cAt
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(runId, forKey: .runId)
        try container.encode(tabId, forKey: .tabId)
        try container.encodeIfPresent(taskId, forKey: .taskId)
        try container.encode(verdict, forKey: .verdict)
        try container.encode(consoleErrorCount, forKey: .consoleErrorCount)
        try container.encode(network5xxCount, forKey: .network5xxCount)
        try container.encode(assertionsTotal, forKey: .assertionsTotal)
        try container.encode(assertionsPassed, forKey: .assertionsPassed)
        try container.encodeIfPresent(verifiedAt, forKey: .verifiedAt)
    }
}

// MARK: - Internal API Response Wrappers

struct EmbeddedBrowserTabsListEnvelope: Decodable, Sendable {
    let tabs: [EmbeddedBrowserTabSummary]

    private enum CodingKeys: String, CodingKey {
        case tabs
    }

    init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.tabs = (try? container.decodeIfPresent([EmbeddedBrowserTabSummary].self, forKey: .tabs)) ?? []
    }
}

struct BrowserAnnotationsListEnvelope: Decodable, Sendable {
    let annotations: [BrowserAnnotationSummary]

    private enum CodingKeys: String, CodingKey {
        case annotations
    }

    init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.annotations = (try? container.decodeIfPresent([BrowserAnnotationSummary].self, forKey: .annotations)) ?? []
    }
}

struct BrowserVerificationListEnvelope: Decodable, Sendable {
    let runs: [BrowserVerificationSummary]

    private enum CodingKeys: String, CodingKey {
        case runs
    }

    init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.runs = (try? container.decodeIfPresent([BrowserVerificationSummary].self, forKey: .runs)) ?? []
    }
}
