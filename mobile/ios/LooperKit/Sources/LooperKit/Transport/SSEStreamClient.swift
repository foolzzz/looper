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
    private var lineBuffer: String = ""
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

    /// Feeds raw UTF-8 bytes into the parser and returns any completed events.
    public mutating func feed(_ bytes: Data) -> [SSEEvent] {
        guard !bytes.isEmpty else { return [] }
        let chunk = String(decoding: bytes, as: UTF8.self)
        return feed(chunk)
    }

    /// Feeds a string chunk into the parser and returns any completed events.
    public mutating func feed(_ chunk: String) -> [SSEEvent] {
        var events: [SSEEvent] = []
        var scalarIndex = chunk.unicodeScalars.startIndex
        let endIndex = chunk.unicodeScalars.endIndex

        if trailingCR {
            trailingCR = false
            if scalarIndex < endIndex && chunk.unicodeScalars[scalarIndex] == "\n" {
                scalarIndex = chunk.unicodeScalars.index(after: scalarIndex)
            }
        }

        while scalarIndex < endIndex {
            let scalar = chunk.unicodeScalars[scalarIndex]
            scalarIndex = chunk.unicodeScalars.index(after: scalarIndex)

            if scalar == "\r" {
                if scalarIndex < endIndex && chunk.unicodeScalars[scalarIndex] == "\n" {
                    scalarIndex = chunk.unicodeScalars.index(after: scalarIndex)
                } else if scalarIndex == endIndex {
                    trailingCR = true
                }
                if let event = processLine(lineBuffer) {
                    events.append(event)
                }
                lineBuffer.removeAll(keepingCapacity: true)
            } else if scalar == "\n" {
                if let event = processLine(lineBuffer) {
                    events.append(event)
                }
                lineBuffer.removeAll(keepingCapacity: true)
            } else {
                lineBuffer.unicodeScalars.append(scalar)
            }
        }

        return events
    }

    /// Flushes any pending buffered frame when the stream reaches EOF.
    public mutating func finish() -> [SSEEvent] {
        var events: [SSEEvent] = []
        if !lineBuffer.isEmpty {
            if let event = processLine(lineBuffer) {
                events.append(event)
            }
            lineBuffer.removeAll()
        }
        if let event = dispatchCurrentEvent() {
            events.append(event)
        }
        return events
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

        if hasIdField {
            lastEventId = currentId
        }

        guard !currentDataLines.isEmpty else {
            return nil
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

    public init(
        initialDelaySeconds: TimeInterval = 1.0,
        maxDelaySeconds: TimeInterval = 30.0,
        multiplier: Double = 2.0,
        maxAttempts: Int? = nil
    ) {
        self.initialDelaySeconds = max(0, initialDelaySeconds)
        self.maxDelaySeconds = max(initialDelaySeconds, maxDelaySeconds)
        self.multiplier = max(1.0, multiplier)
        self.maxAttempts = maxAttempts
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

/// Default `URLSession`-backed SSE transport.
public struct URLSessionSSETransport: SSETransport, Sendable {
    private let session: URLSession

    public init(session: URLSession = .shared) {
        self.session = session
    }

    public func openStream(for request: URLRequest) async throws -> AsyncThrowingStream<Data, any Error> {
        let (bytes, response) = try await session.bytes(for: request)
        guard let http = response as? HTTPURLResponse else {
            throw LooperAPIError.invalidResponse
        }
        if http.statusCode == 401 {
            throw LooperAPIError.unauthorized
        }
        if http.statusCode == 403 {
            throw LooperAPIError.forbidden(code: "forbidden", message: "SSE stream rejected (403)")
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
}

/// Reconnecting SSE client tracking `Last-Event-ID`, exponential backoff,
/// and `event: resync_required` bootstrap triggers.
public final class SSEStreamClient: Sendable {
    private let transport: any SSETransport
    private let reconnectPolicy: SSEReconnectPolicy
    private let sleep: @Sendable (TimeInterval) async throws -> Void

    public init(
        transport: any SSETransport = URLSessionSSETransport(),
        reconnectPolicy: SSEReconnectPolicy = SSEReconnectPolicy(),
        sleep: @escaping @Sendable (TimeInterval) async throws -> Void = { seconds in
            guard seconds > 0 else { return }
            try await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000))
        }
    ) {
        self.transport = transport
        self.reconnectPolicy = reconnectPolicy
        self.sleep = sleep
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
                    do {
                        var request = try makeRequest(lastEventId)
                        request.setValue("text/event-stream", forHTTPHeaderField: "Accept")
                        if let lastEventId, !lastEventId.isEmpty {
                            request.setValue(lastEventId, forHTTPHeaderField: "Last-Event-ID")
                        }

                        let byteStream = try await transport.openStream(for: request)
                        attempt = 0
                        var parser = SSEParser(lastEventId: lastEventId)

                        for try await chunk in byteStream {
                            if Task.isCancelled { break }
                            let events = parser.feed(chunk)
                            lastEventId = parser.lastEventId
                            for event in events {
                                if yieldEvent(event, to: continuation) {
                                    // Server signaled resync_required; end this stream so the caller
                                    // refreshes /api/mobile/bootstrap and reconnects with a fresh event_seq.
                                    continuation.finish()
                                    return
                                }
                            }
                        }

                        for event in parser.finish() {
                            if yieldEvent(event, to: continuation) {
                                continuation.finish()
                                return
                            }
                        }
                        lastEventId = parser.lastEventId

                        if !reconnectOnEOF || Task.isCancelled {
                            continuation.finish()
                            return
                        }

                        attempt += 1
                        if let maxAttempts = reconnectPolicy.maxAttempts, attempt > maxAttempts {
                            continuation.finish()
                            return
                        }
                        let delay = reconnectPolicy.delay(forAttempt: attempt)
                        continuation.yield(.reconnecting(attempt: attempt, delaySeconds: delay, lastEventId: lastEventId))
                        try await sleep(delay)
                    } catch let error as LooperAPIError where error.isFatalAuthError {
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
