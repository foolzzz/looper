import Foundation

/// Parsed receipt for a front-desk handoff to a back-office digital employee.
public struct DelegationReceiptCapsule: Identifiable, Sendable, Equatable {
    public var id: String { "\(collabId):\(managerId)" }

    public let targetName: String
    public let managerId: String
    public let subject: String
    public let collabId: String
    public let taskId: String?
    public let raw: String

    public init(
        targetName: String,
        managerId: String,
        subject: String,
        collabId: String,
        raw: String,
        taskId: String? = nil
    ) {
        self.targetName = targetName
        self.managerId = managerId
        self.subject = subject
        self.collabId = collabId
        self.taskId = taskId
        self.raw = raw
    }
}

/// Single key/value detail line extracted from a task-creation receipt block.
public struct TaskReceiptDetail: Sendable, Equatable {
    public let label: String
    public let value: String

    public init(label: String, value: String) {
        self.label = label
        self.value = value
    }
}

/// Parsed receipt for a background task creation block emitted by a manager/employee.
public struct TaskReceiptCapsule: Identifiable, Sendable, Equatable {
    public var id: String { taskId ?? title }

    public let started: Bool
    public let title: String
    public let taskId: String?
    public let project: String?
    public let details: [TaskReceiptDetail]
    public let startQuestion: String?
    public let raw: String

    public init(
        started: Bool,
        title: String,
        taskId: String? = nil,
        project: String? = nil,
        details: [TaskReceiptDetail] = [],
        startQuestion: String? = nil,
        raw: String = ""
    ) {
        self.started = started
        self.title = title
        self.taskId = taskId
        self.project = project
        self.details = details
        self.startQuestion = startQuestion
        self.raw = raw
    }
}

/// Machine-generated receipt capsule separated from assistant natural-language prose.
public enum WorkReceiptCapsule: Identifiable, Sendable, Equatable {
    case delegation(DelegationReceiptCapsule)
    case task(TaskReceiptCapsule)

    public var id: String {
        switch self {
        case .delegation(let capsule):
            return "delegation:\(capsule.id)"
        case .task(let capsule):
            return "task:\(capsule.id)"
        }
    }
}

/// Result of extracting trailing delegation and task receipts from an assistant reply.
public struct ExtractedAssistantReceipts: Sendable, Equatable {
    public let prose: String
    public let capsules: [WorkReceiptCapsule]

    public init(prose: String, capsules: [WorkReceiptCapsule]) {
        self.prose = prose
        self.capsules = capsules
    }
}

/// Separates trailing machine-generated delegation receipts and multi-line task
/// creation configuration blocks from natural-language assistant prose.
public enum DelegationReceiptParser {
    private static let blankLineSplitPattern = #"\n{2,}"#
    private static let delegationLinePattern =
        #"^⚡\s*已转交\s+(.+?)[（(]([A-Za-z0-9_-]+)[）)]跟进[：:]\s*(.+?)[（(]协作单\s*#([A-Za-z0-9_-]+)(?:\s*[·•]\s*任务\s*#([A-Za-z0-9_-]+))?[）)]\s*$"#
    private static let taskHeaderPattern = #"^(任务已创建并启动|任务已创建，还没有开始)[：:]\s*$"#
    private static let taskIdPattern = #"(?:^|\s|（|\()(task-[a-z0-9-]+|t-[a-z0-9-]+|[0-9a-f]{8,})(?:$|\s|）|\))"#
    private static let startQuestionPattern = #"^现在开始执行吗"#
    private static let bulletLinePattern = #"^-\s*([^：:]+)[：:]\s*(.+)$"#
    private static let trailingParenPattern = #"[（）()]\s*$"#

    public static func extract(from content: String) -> ExtractedAssistantReceipts {
        let normalized = content.replacingOccurrences(of: "\r\n", with: "\n")
        let blocks = splitBlocks(normalized)
        var trailing: [WorkReceiptCapsule] = []
        var end = blocks.count

        while end > 0 {
            let raw = blocks[end - 1].trimmingCharacters(in: .whitespacesAndNewlines)
            if raw.isEmpty {
                end -= 1
                continue
            }

            // Handle trailing start-question separated by a blank line right after a task block.
            if matchesStartQuestion(raw), end >= 2 {
                let previousBlock = blocks[end - 2].trimmingCharacters(in: .whitespacesAndNewlines)
                let merged = "\(previousBlock)\n\n\(raw)"
                if let taskCapsule = parseTaskBlock(merged) {
                    trailing.insert(.task(taskCapsule), at: 0)
                    end -= 2
                    continue
                }
            }

            let lines = raw
                .components(separatedBy: "\n")
                .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
                .filter { !$0.isEmpty }

            if !lines.isEmpty {
                let parsedDelegations = lines.compactMap(parseDelegationLine)
                if parsedDelegations.count == lines.count {
                    for capsule in parsedDelegations.reversed() {
                        trailing.insert(.delegation(capsule), at: 0)
                    }
                    end -= 1
                    continue
                }
            }

            if let taskCapsule = parseTaskBlock(raw) {
                trailing.insert(.task(taskCapsule), at: 0)
                end -= 1
                continue
            }

            break
        }

        if trailing.isEmpty {
            return ExtractedAssistantReceipts(prose: content, capsules: [])
        }

        let prose = blocks[0..<end]
            .joined(separator: "\n\n")
            .trimmingCharacters(in: .whitespacesAndNewlines)

        return ExtractedAssistantReceipts(prose: prose, capsules: trailing)
    }

    // MARK: - Private Parsing Helpers

    private static func splitBlocks(_ text: String) -> [String] {
        guard let regex = try? NSRegularExpression(pattern: blankLineSplitPattern) else {
            return [text]
        }
        let nsText = text as NSString
        let fullRange = NSRange(location: 0, length: nsText.length)
        let matches = regex.matches(in: text, range: fullRange)
        if matches.isEmpty {
            return [text]
        }
        var result: [String] = []
        var cursor = 0
        for match in matches {
            let range = NSRange(location: cursor, length: match.range.location - cursor)
            result.append(nsText.substring(with: range))
            cursor = match.range.location + match.range.length
        }
        let tailRange = NSRange(location: cursor, length: nsText.length - cursor)
        result.append(nsText.substring(with: tailRange))
        return result
    }

    private static func parseDelegationLine(_ line: String) -> DelegationReceiptCapsule? {
        guard let regex = try? NSRegularExpression(pattern: delegationLinePattern) else {
            return nil
        }
        let nsLine = line as NSString
        let range = NSRange(location: 0, length: nsLine.length)
        guard let match = regex.firstMatch(in: line, range: range),
              match.numberOfRanges >= 5 else {
            return nil
        }
        let targetName = nsLine.substring(with: match.range(at: 1)).trimmingCharacters(in: .whitespacesAndNewlines)
        let managerId = nsLine.substring(with: match.range(at: 2)).trimmingCharacters(in: .whitespacesAndNewlines)
        let subject = nsLine.substring(with: match.range(at: 3)).trimmingCharacters(in: .whitespacesAndNewlines)
        let collabId = nsLine.substring(with: match.range(at: 4)).trimmingCharacters(in: .whitespacesAndNewlines)
        var taskId: String?
        if match.numberOfRanges >= 6 {
            let taskRange = match.range(at: 5)
            if taskRange.location != NSNotFound {
                let cleaned = nsLine.substring(with: taskRange).trimmingCharacters(in: .whitespacesAndNewlines)
                if !cleaned.isEmpty {
                    taskId = cleaned
                }
            }
        }
        return DelegationReceiptCapsule(
            targetName: targetName,
            managerId: managerId,
            subject: subject,
            collabId: collabId,
            raw: line,
            taskId: taskId
        )
    }

    private static func matchesStartQuestion(_ text: String) -> Bool {
        guard let regex = try? NSRegularExpression(pattern: startQuestionPattern) else {
            return false
        }
        let range = NSRange(location: 0, length: (text as NSString).length)
        return regex.firstMatch(in: text, range: range) != nil
    }

    private static func parseTaskBlock(_ block: String) -> TaskReceiptCapsule? {
        let lines = block
            .components(separatedBy: "\n")
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        guard lines.count >= 2 else { return nil }

        guard let headerRegex = try? NSRegularExpression(pattern: taskHeaderPattern) else {
            return nil
        }
        let firstLine = lines[0]
        let nsFirst = firstLine as NSString
        guard let headerMatch = headerRegex.firstMatch(
            in: firstLine,
            range: NSRange(location: 0, length: nsFirst.length)
        ), headerMatch.numberOfRanges >= 2 else {
            return nil
        }

        let headerText = nsFirst.substring(with: headerMatch.range(at: 1))
        let started = headerText == "任务已创建并启动"

        let bulletRegex = try? NSRegularExpression(pattern: bulletLinePattern)
        let taskIdRegex = try? NSRegularExpression(pattern: taskIdPattern, options: [.caseInsensitive])
        let trailingParenRegex = try? NSRegularExpression(pattern: trailingParenPattern)

        var details: [TaskReceiptDetail] = []
        var title = ""
        var taskId: String?
        var project: String?
        var startQuestion: String?

        for line in lines.dropFirst() {
            if matchesStartQuestion(line) {
                startQuestion = line
                continue
            }
            let nsLine = line as NSString
            let fullRange = NSRange(location: 0, length: nsLine.length)
            guard let bulletRegex,
                  let bulletMatch = bulletRegex.firstMatch(in: line, range: fullRange),
                  bulletMatch.numberOfRanges >= 3 else {
                details.append(TaskReceiptDetail(label: "", value: line))
                continue
            }

            let label = nsLine.substring(with: bulletMatch.range(at: 1))
                .trimmingCharacters(in: .whitespacesAndNewlines)
            let value = nsLine.substring(with: bulletMatch.range(at: 2))
                .trimmingCharacters(in: .whitespacesAndNewlines)
            details.append(TaskReceiptDetail(label: label, value: value))

            if label == "任务" || label == "标题" {
                let nsValue = value as NSString
                let valRange = NSRange(location: 0, length: nsValue.length)
                if let taskIdRegex,
                   let idMatch = taskIdRegex.firstMatch(in: value, range: valRange),
                   idMatch.numberOfRanges >= 2 {
                    taskId = nsValue.substring(with: idMatch.range(at: 1))
                    let withoutMatch = nsValue.replacingCharacters(in: idMatch.range(at: 0), with: "")
                    let cleanedTitle: String
                    if let trailingParenRegex {
                        let nsWithout = withoutMatch as NSString
                        cleanedTitle = trailingParenRegex.stringByReplacingMatches(
                            in: withoutMatch,
                            range: NSRange(location: 0, length: nsWithout.length),
                            withTemplate: ""
                        ).trimmingCharacters(in: .whitespacesAndNewlines)
                    } else {
                        cleanedTitle = withoutMatch.trimmingCharacters(in: .whitespacesAndNewlines)
                    }
                    title = cleanedTitle.isEmpty ? value : cleanedTitle
                } else {
                    title = value
                }
            } else if label == "任务 ID" || label == "ID" {
                taskId = value
                    .replacingOccurrences(of: "`", with: "")
                    .trimmingCharacters(in: .whitespacesAndNewlines)
            } else if label == "项目" {
                project = value
            }
        }

        let resolvedTitle = !title.isEmpty ? title : (details.first?.value ?? "")
        return TaskReceiptCapsule(
            started: started,
            title: resolvedTitle,
            taskId: taskId,
            project: project,
            details: details,
            startQuestion: startQuestion,
            raw: block.trimmingCharacters(in: .whitespacesAndNewlines)
        )
    }
}
