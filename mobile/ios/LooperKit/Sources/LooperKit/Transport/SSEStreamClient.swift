import Foundation

/// A single parsed Server-Sent Event frame (RFC 8895 / WHATWG EventSource).
public struct SSEEvent: Sendable, Equatable {
    public let id: String?
    public let event: String
    public let data: String
    public let retryMilliseconds: Int?

    public init(id: String? = nil, event: String = "message", data: String, retryMilliseconds: Int? = nil) {
        self.id = id
        self.event = event
        self.data = data
        self.retryMilliseconds = retryMilliseconds
    }

    /// Decodes the event's UTF-8 JSON `data` field into a typed value.
    public func decodeJSON<T: Decodable>(_ type: T.Type, decoder: JSONDecoder = JSONDecoder()) throws -> T {
        guard let raw = data.data(using: .utf8) else {
            throw DecodingError.dataCorrupted(.init(codingPath: [], debugDescription: "SSE data is not valid UTF-8"))
        }
        return try decoder.decode(type, from: raw)
    }

    /// Parses a `bot_mail.updated` SSE frame (matching either `event: bot_mail.updated`
    /// or a `message`/`activity` JSON envelope with `"type": "bot_mail.updated"`).
    public func decodeBotMailUpdatedEvent(decoder: JSONDecoder = JSONDecoder()) -> BotMailUpdatedEvent? {
        if event == "bot_mail.updated" {
            return (try? decodeJSON(BotMailUpdatedEvent.self, decoder: decoder)) ?? BotMailUpdatedEvent()
        }
        guard event.isEmpty || event == "message" || event == "activity" else { return nil }
        struct TypeProbe: Decodable { let type: String? }
        guard let probe = try? decodeJSON(TypeProbe.self, decoder: decoder),
              probe.type == "bot_mail.updated" else {
            return nil
        }
        return (try? decodeJSON(BotMailUpdatedEvent.self, decoder: decoder)) ?? BotMailUpdatedEvent()
    }

    /// Parses a `bot_room.message` SSE frame (matching either `event: bot_room.message`
    /// or a `message`/`activity` JSON envelope with `"type": "bot_room.message"`).
    public func decodeBotRoomMessageEvent(decoder: JSONDecoder = JSONDecoder()) -> BotRoomMessageEvent? {
        if event == "bot_room.message" {
            return (try? decodeJSON(BotRoomMessageEvent.self, decoder: decoder)) ?? BotRoomMessageEvent()
        }
        guard event.isEmpty || event == "message" || event == "activity" else { return nil }
        struct TypeProbe: Decodable { let type: String? }
        guard let probe = try? decodeJSON(TypeProbe.self, decoder: decoder),
              probe.type == "bot_room.message" else {
            return nil
        }
        return (try? decodeJSON(BotRoomMessageEvent.self, decoder: decoder)) ?? BotRoomMessageEvent()
    }

    /// Parses a `dashboard.task_board.updated` SSE frame (matching either `event: dashboard.task_board.updated`
    /// or a `message`/`activity` JSON envelope with `"type": "dashboard.task_board.updated"`).
    public func decodeTaskBoardUpdatedEvent(decoder: JSONDecoder = JSONDecoder()) -> TaskBoardUpdatedEvent? {
        if event == "dashboard.task_board.updated" {
            return (try? decodeJSON(TaskBoardUpdatedEvent.self, decoder: decoder)) ?? TaskBoardUpdatedEvent()
        }
        guard event.isEmpty || event == "message" || event == "activity" else { return nil }
        struct TypeProbe: Decodable { let type: String? }
        guard let probe = try? decodeJSON(TypeProbe.self, decoder: decoder),
              probe.type == "dashboard.task_board.updated" else {
            return nil
        }
        return (try? decodeJSON(TaskBoardUpdatedEvent.self, decoder: decoder)) ?? TaskBoardUpdatedEvent()
    }
}

/// High-level output emitted by `SSEStreamClient`.
public enum SSEStreamOutput: Sendable, Equatable {
    case event(SSEEvent)
    case resyncRequired(reason: String)
    case reconnecting(attempt: Int, delaySeconds: TimeInterval, lastEventId: String?)
}

/// Incremental RFC-compliant SSE parser that handles arbitrary chunk boundaries,
/// `\r\n` / `\n` / `\r` line endings, comments (`: ...`), `id:`, `event:`, multi-line `data:`, and `retry:`.
public struct SSEParser: Sendable {
    private var lineBuffer: Data = Data()
    private var trailingCR: Bool = false

    private var currentEvent: String?
    private var currentDataLines: [String] = []
    private var currentId: String?
    private var currentRetry: Int?
    private var hasIdField: Bool = false

    public private(set) var lastEventId: String?

    public init(lastEventId: String? = nil) {
        self.lastEventId = lastEventId
    }

    /// Feeds raw UTF-8 bytes into the parser, buffering incomplete lines as raw `Data`
    /// so multi-byte UTF-8 sequences split across arbitrary chunk boundaries never corrupt.
    public mutating func feed(_ bytes: Data) -> [SSEEvent] {
        guard !bytes.isEmpty else { return [] }
        var events: [SSEEvent] = []
        var index = bytes.startIndex
        let endIndex = bytes.endIndex

        if trailingCR {
            trailingCR = false
            if index < endIndex && bytes[index] == 0x0A {
                index = bytes.index(after: index)
            }
        }

        var segmentStart = index
        while index < endIndex {
            let byte = bytes[index]
            if byte == 0x0D || byte == 0x0A {
                if segmentStart < index {
                    lineBuffer.append(bytes[segmentStart ..< index])
                }
                index = bytes.index(after: index)
                if byte == 0x0D {
                    if index < endIndex && bytes[index] == 0x0A {
                        index = bytes.index(after: index)
                    } else if index == endIndex {
                        trailingCR = true
                    }
                }
                let line = String(decoding: lineBuffer, as: UTF8.self)
                lineBuffer.removeAll(keepingCapacity: true)
                if let event = processLine(line) {
                    events.append(event)
                }
                segmentStart = index
            } else {
                index = bytes.index(after: index)
            }
        }

        if segmentStart < endIndex {
            lineBuffer.append(bytes[segmentStart ..< endIndex])
        }

        return events
    }

    /// Feeds a string chunk into the parser and returns any completed events.
    public mutating func feed(_ chunk: String) -> [SSEEvent] {
        guard !chunk.isEmpty else { return [] }
        return feed(Data(chunk.utf8))
    }

    /// Discards any incomplete buffered frame when the stream reaches EOF.
    /// Per WHATWG EventSource, an event frame is only complete and its `id:` cursor
    /// only committed when terminated by a blank line.
    public mutating func finish() -> [SSEEvent] {
        trailingCR = false
        lineBuffer.removeAll()
        currentEvent = nil
        currentDataLines.removeAll(keepingCapacity: true)
        currentId = nil
        currentRetry = nil
        hasIdField = false
        return []
    }

    private mutating func processLine(_ line: String) -> SSEEvent? {
        if line.isEmpty {
            return dispatchCurrentEvent()
        }
        // Lines beginning with ':' are SSE comments / keep-alive pings.
        if line.hasPrefix(":") {
            return nil
        }

        let field: String
        var value: String
        if let colonIndex = line.firstIndex(of: ":") {
            field = String(line[..<colonIndex])
            let afterColon = line.index(after: colonIndex)
            value = String(line[afterColon...])
            if value.hasPrefix(" ") {
                value.removeFirst()
            }
        } else {
            field = line
            value = ""
        }

        switch field {
        case "event":
            currentEvent = value
        case "data":
            currentDataLines.append(value)
        case "id":
            // Per WHATWG spec, id must not contain NUL (\0).
            if !value.unicodeScalars.contains("\0") {
                currentId = value
                hasIdField = true
            }
        case "retry":
            if !value.isEmpty, value.allSatisfy(\.isASCII), let ms = Int(value), ms >= 0 {
                currentRetry = ms
            }
        default:
            break
        }
        return nil
    }

    private mutating func dispatchCurrentEvent() -> SSEEvent? {
        defer {
            currentEvent = nil
            currentDataLines.removeAll(keepingCapacity: true)
            currentId = nil
            currentRetry = nil
            hasIdField = false
        }

        guard !currentDataLines.isEmpty else {
            return nil
        }

        if hasIdField {
            lastEventId = currentId
        }

        let eventName = (currentEvent?.isEmpty == false) ? currentEvent! : "message"
        let payload = currentDataLines.joined(separator: "\n")
        return SSEEvent(
            id: hasIdField ? currentId : lastEventId,
            event: eventName,
            data: payload,
            retryMilliseconds: currentRetry
        )
    }
}

/// Configuration for `SSEStreamClient` reconnect backoff.
public struct SSEReconnectPolicy: Sendable, Equatable {
    public let initialDelaySeconds: TimeInterval
    public let maxDelaySeconds: TimeInterval
    public let multiplier: Double
    public let maxAttempts: Int?
    public let healthyWindowSeconds: TimeInterval

    public init(
        initialDelaySeconds: TimeInterval = 1.0,
        maxDelaySeconds: TimeInterval = 30.0,
        multiplier: Double = 2.0,
        maxAttempts: Int? = nil,
        healthyWindowSeconds: TimeInterval = 30.0
    ) {
        self.initialDelaySeconds = max(0, initialDelaySeconds)
        self.maxDelaySeconds = max(initialDelaySeconds, maxDelaySeconds)
        self.multiplier = max(1.0, multiplier)
        self.maxAttempts = maxAttempts
        self.healthyWindowSeconds = max(0, healthyWindowSeconds)
    }

    public func delay(forAttempt attempt: Int) -> TimeInterval {
        guard attempt > 0 else { return initialDelaySeconds }
        let raw = initialDelaySeconds * pow(multiplier, Double(attempt - 1))
        return min(raw, maxDelaySeconds)
    }
}

/// Pluggable byte-stream transport for `SSEStreamClient`, allowing deterministic unit tests.
public protocol SSETransport: Sendable {
    func openStream(for request: URLRequest) async throws -> AsyncThrowingStream<Data, any Error>
}

/// Default `URLSession`-backed SSE transport supporting per-endpoint SHA-256 certificate pinning.
public struct URLSessionSSETransport: SSETransport, Sendable {
    private let explicitSession: URLSession?
    private let sessionProvider: any EndpointSessionProvider
    private let pinProvider: (@Sendable (URL) -> String?)?

    public init(session: URLSession = .shared) {
        self.explicitSession = session
        self.sessionProvider = PinnedCertSessionPool.shared
        self.pinProvider = nil
    }

    public init(
        sessionProvider: any EndpointSessionProvider = PinnedCertSessionPool.shared,
        pinProvider: (@Sendable (URL) -> String?)? = nil
    ) {
        self.explicitSession = nil
        self.sessionProvider = sessionProvider
        self.pinProvider = pinProvider
    }

    public func openStream(for request: URLRequest) async throws -> AsyncThrowingStream<Data, any Error> {
        let activeSession: URLSession
        if let explicitSession {
            activeSession = explicitSession
        } else if let url = request.url {
            activeSession = sessionProvider.urlSession(for: url, pinnedCertSHA256: pinProvider?(url))
        } else {
            activeSession = .shared
        }

        let (bytes, response) = try await activeSession.bytes(for: request)
        guard let http = response as? HTTPURLResponse else {
            throw LooperAPIError.invalidResponse
        }
        if http.statusCode == 401 {
            throw LooperAPIError.unauthorized
        }
        if http.statusCode == 403 {
            let errorBody = try await readErrorSnippet(from: bytes)
            if let detail = LooperAPIClient.decodeErrorDetail(from: errorBody) {
                throw LooperAPIClient.mapAPIError(
                    code: detail.code,
                    message: detail.message,
                    statusCode: 403,
                    reason: detail.details?.reason
                )
            }
            let rawText = String(data: errorBody, encoding: .utf8)?
                .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            throw LooperAPIError.forbidden(
                code: "forbidden",
                message: rawText.isEmpty ? "SSE stream rejected (403)" : rawText
            )
        }
        if http.statusCode == 503 {
            let errorBody = try await readErrorSnippet(from: bytes)
            if let tunnelOffline = LooperAPIClient.decodeTunnelOffline(from: errorBody) {
                throw tunnelOffline
            }
            let rawText = String(data: errorBody, encoding: .utf8)?
                .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            throw LooperAPIError.httpError(
                statusCode: 503,
                message: rawText.isEmpty ? "Service unavailable" : rawText
            )
        }
        guard (200 ..< 300).contains(http.statusCode) else {
            throw LooperAPIError.httpError(statusCode: http.statusCode, message: "SSE stream failed")
        }

        return AsyncThrowingStream { continuation in
            let task = Task {
                var chunk = Data()
                chunk.reserveCapacity(1024)
                do {
                    for try await byte in bytes {
                        chunk.append(byte)
                        if byte == 0x0A || chunk.count >= 1024 {
                            continuation.yield(chunk)
                            chunk.removeAll(keepingCapacity: true)
                        }
                    }
                    if !chunk.isEmpty {
                        continuation.yield(chunk)
                    }
                    continuation.finish()
                } catch {
                    continuation.finish(throwing: error)
                }
            }
            continuation.onTermination = { _ in
                task.cancel()
            }
        }
    }

    private func readErrorSnippet(from bytes: URLSession.AsyncBytes) async throws -> Data {
        var errorBody = Data()
        errorBody.reserveCapacity(512)
        for try await byte in bytes {
            errorBody.append(byte)
            if errorBody.count >= 8192 {
                break
            }
        }
        return errorBody
    }
}

/// Reconnecting SSE client tracking `Last-Event-ID`, exponential backoff,
/// and `event: resync_required` bootstrap triggers.
public final class SSEStreamClient: Sendable {
    private let transport: any SSETransport
    private let reconnectPolicy: SSEReconnectPolicy
    private let sleep: @Sendable (TimeInterval) async throws -> Void
    private let now: @Sendable () -> TimeInterval

    public init(
        transport: any SSETransport = URLSessionSSETransport(),
        reconnectPolicy: SSEReconnectPolicy = SSEReconnectPolicy(),
        sleep: @escaping @Sendable (TimeInterval) async throws -> Void = { seconds in
            guard seconds > 0 else { return }
            try await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000))
        },
        now: @escaping @Sendable () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }
    ) {
        self.transport = transport
        self.reconnectPolicy = reconnectPolicy
        self.sleep = sleep
        self.now = now
    }

    /// Streams events from `makeRequest`, automatically attaching `Last-Event-ID` on reconnect
    /// when `reconnectOnEOF` is true. For single-turn reply streams (`operator_chat.reply_events`),
    /// set `reconnectOnEOF = false`.
    public func stream(
        initialLastEventId: String? = nil,
        reconnectOnEOF: Bool = true,
        makeRequest: @escaping @Sendable (_ lastEventId: String?) throws -> URLRequest
    ) -> AsyncThrowingStream<SSEStreamOutput, any Error> {
        AsyncThrowingStream { continuation in
            let task = Task {
                var lastEventId = initialLastEventId
                var attempt = 0

                while !Task.isCancelled {
                    var openedAt: TimeInterval?
                    var receivedValidEvent = false
                    do {
                        var request = try makeRequest(lastEventId)
                        request.setValue("text/event-stream", forHTTPHeaderField: "Accept")
                        if let lastEventId, !lastEventId.isEmpty {
                            request.setValue(lastEventId, forHTTPHeaderField: "Last-Event-ID")
                        }

                        let byteStream = try await transport.openStream(for: request)
                        openedAt = now()
                        var parser = SSEParser(lastEventId: lastEventId)

                        for try await chunk in byteStream {
                            if Task.isCancelled { break }
                            let events = parser.feed(chunk)
                            lastEventId = parser.lastEventId
                            if !events.isEmpty {
                                receivedValidEvent = true
                                attempt = 0
                            }
                            for event in events {
                                if yieldEvent(event, to: continuation) {
                                    // Server signaled resync_required; end this stream so the caller
                                    // refreshes /api/mobile/bootstrap and reconnects with a fresh event_seq.
                                    continuation.finish()
                                    return
                                }
                            }
                        }

                        _ = parser.finish()
                        lastEventId = parser.lastEventId

                        if !reconnectOnEOF || Task.isCancelled {
                            continuation.finish()
                            return
                        }

                        if receivedValidEvent
                            || (reconnectPolicy.healthyWindowSeconds > 0
                                && openedAt.map({ now() - $0 >= reconnectPolicy.healthyWindowSeconds }) == true)
                        {
                            attempt = 0
                        }

                        attempt += 1
                        if let maxAttempts = reconnectPolicy.maxAttempts, attempt > maxAttempts {
                            continuation.finish()
                            return
                        }
                        let delay = reconnectPolicy.delay(forAttempt: attempt)
                        continuation.yield(.reconnecting(attempt: attempt, delaySeconds: delay, lastEventId: lastEventId))
                        try await sleep(delay)
                    } catch let error as LooperAPIError where error.isFatalAuthError || error.isAuthOrPolicyError {
                        continuation.finish(throwing: error)
                        return
                    } catch let error as LooperAPIError where error.isTunnelOffline {
                        // Surface relay host-offline immediately so LooperStore can fail over
                        // to a direct endpoint or display the host-offline banner without clearing tokens.
                        continuation.finish(throwing: error)
                        return
                    } catch is CancellationError {
                        continuation.finish()
                        return
                    } catch {
                        if !reconnectOnEOF {
                            continuation.finish(throwing: error)
                            return
                        }
                        if receivedValidEvent
                            || (reconnectPolicy.healthyWindowSeconds > 0
                                && openedAt.map({ now() - $0 >= reconnectPolicy.healthyWindowSeconds }) == true)
                        {
                            attempt = 0
                        }
                        attempt += 1
                        if let maxAttempts = reconnectPolicy.maxAttempts, attempt > maxAttempts {
                            continuation.finish(throwing: error)
                            return
                        }
                        let delay = reconnectPolicy.delay(forAttempt: attempt)
                        continuation.yield(.reconnecting(attempt: attempt, delaySeconds: delay, lastEventId: lastEventId))
                        do {
                            try await sleep(delay)
                        } catch {
                            continuation.finish()
                            return
                        }
                    }
                }
                continuation.finish()
            }

            continuation.onTermination = { _ in
                task.cancel()
            }
        }
    }

    /// Yields a parsed event and returns `true` when `resync_required` terminates the stale cursor stream.
    private func yieldEvent(
        _ event: SSEEvent,
        to continuation: AsyncThrowingStream<SSEStreamOutput, any Error>.Continuation
    ) -> Bool {
        if event.event == "resync_required" {
            let reason = parseResyncReason(event.data)
            continuation.yield(.resyncRequired(reason: reason))
            return true
        } else {
            continuation.yield(.event(event))
            return false
        }
    }

    private func parseResyncReason(_ data: String) -> String {
        struct ResyncPayload: Decodable {
            let reason: String?
        }
        if let raw = data.data(using: .utf8),
           let decoded = try? JSONDecoder().decode(ResyncPayload.self, from: raw),
           let reason = decoded.reason, !reason.isEmpty {
            return reason
        }
        return data.isEmpty ? "resync_required" : data
    }
}
