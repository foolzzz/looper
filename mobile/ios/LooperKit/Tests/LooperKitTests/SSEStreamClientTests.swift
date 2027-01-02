import Foundation
import Testing
@testable import LooperKit

final class MockSSETransport: SSETransport, @unchecked Sendable {
    private let lock = NSLock()
    private var scriptedStreams: [[Data]]
    private var capturedRequests: [URLRequest] = []

    init(scriptedStreams: [[Data]]) {
        self.scriptedStreams = scriptedStreams
    }

    var requests: [URLRequest] {
        lock.lock()
        defer { lock.unlock() }
        return capturedRequests
    }

    func openStream(for request: URLRequest) async throws -> AsyncThrowingStream<Data, any Error> {
        let chunks: [Data] = lock.withLock {
            capturedRequests.append(request)
            if scriptedStreams.isEmpty {
                return []
            }
            return scriptedStreams.removeFirst()
        }
        return AsyncThrowingStream { continuation in
            for chunk in chunks {
                continuation.yield(chunk)
            }
            continuation.finish()
        }
    }
}

@Suite("SSEParser & SSEStreamClient")
struct SSEStreamClientTests {
    @Test("Parses multi-chunk frames, multi-line data, comments, and CRLF line endings")
    func multiChunkAndMultilineParsing() {
        var parser = SSEParser()
        let chunks = [
            ": ping keepalive\r\n",
            "id: epoch1:10\r\nevent: answer.",
            "delta\r\ndata: line 1\r",
            "\ndata: line 2\r\n\r\n",
            "id: epoch1:11\nevent: answer.final\ndata: {\"text\":\"done\"}\n\n",
        ]

        var allEvents: [SSEEvent] = []
        for chunk in chunks {
            allEvents.append(contentsOf: parser.feed(Data(chunk.utf8)))
        }
        allEvents.append(contentsOf: parser.finish())

        #expect(allEvents.count == 2)
        #expect(allEvents[0].id == "epoch1:10")
        #expect(allEvents[0].event == "answer.delta")
        #expect(allEvents[0].data == "line 1\nline 2")

        #expect(allEvents[1].id == "epoch1:11")
        #expect(allEvents[1].event == "answer.final")
        #expect(allEvents[1].data == #"{"text":"done"}"#)
        #expect(parser.lastEventId == "epoch1:11")
    }

    @Test("Sends Last-Event-ID on reconnect and emits resyncRequired when server signals resync_required")
    func reconnectLastEventIdAndResyncRequired() async throws {
        let transport = MockSSETransport(scriptedStreams: [
            // Connection 1 delivers event epoch1:5 then drops (EOF).
            [
                Data("id: epoch1:5\nevent: task.updated\ndata: {\"task_id\":\"t-1\"}\n\n".utf8),
            ],
            // Connection 2 receives Last-Event-ID: epoch1:5, server sends resync_required.
            [
                Data("event: resync_required\ndata: {\"reason\":\"ring_buffer_overflow\"}\n\n".utf8),
            ],
        ])

        let client = SSEStreamClient(
            transport: transport,
            reconnectPolicy: SSEReconnectPolicy(initialDelaySeconds: 0.5, maxDelaySeconds: 4.0, multiplier: 2.0, maxAttempts: 1),
            sleep: { _ in }
        )

        var outputs: [SSEStreamOutput] = []
        let stream = client.stream(initialLastEventId: "epoch1:1", reconnectOnEOF: true) { _ in
            URLRequest(url: URL(string: "https://looper.example.com/api/mobile/events")!)
        }

        for try await output in stream {
            outputs.append(output)
            if case .resyncRequired = output {
                break
            }
        }

        #expect(transport.requests.count == 2)
        #expect(transport.requests[0].value(forHTTPHeaderField: "Last-Event-ID") == "epoch1:1")
        #expect(transport.requests[1].value(forHTTPHeaderField: "Last-Event-ID") == "epoch1:5")

        #expect(outputs.count == 3)
        if case .event(let first) = outputs[0] {
            #expect(first.id == "epoch1:5")
            #expect(first.event == "task.updated")
        } else {
            Issue.record("Expected first output to be .event")
        }
        #expect(outputs[1] == .reconnecting(attempt: 1, delaySeconds: 0.5, lastEventId: "epoch1:5"))
        #expect(outputs[2] == .resyncRequired(reason: "ring_buffer_overflow"))
    }

    @Test("Exponential backoff policy caps at maxDelaySeconds")
    func backoffCalculation() {
        let policy = SSEReconnectPolicy(initialDelaySeconds: 1.0, maxDelaySeconds: 10.0, multiplier: 2.0)
        #expect(policy.delay(forAttempt: 1) == 1.0)
        #expect(policy.delay(forAttempt: 2) == 2.0)
        #expect(policy.delay(forAttempt: 3) == 4.0)
        #expect(policy.delay(forAttempt: 4) == 8.0)
        #expect(policy.delay(forAttempt: 5) == 10.0)
    }

    @Test("Preserves multi-byte UTF-8 Chinese characters split across the 1024-byte chunk boundary")
    func preservesMultibyteUTF8Across1024ByteBoundary() throws {
        // Construct a single SSE data line where a 3-byte Chinese UTF-8 character straddles byte offset 1024.
        let prefix = "id: epoch1:77\nevent: answer.delta\ndata: "
        let chinesePhrase = String(repeating: "中文测试边界字符", count: 80) // 640 chars * 3 bytes = 1920 bytes
        let frame = "\(prefix)\(chinesePhrase)\n\n"
        let fullData = Data(frame.utf8)
        #expect(fullData.count > 1024)

        // Ensure byte 1023/1024 splits a multi-byte UTF-8 sequence (not an ASCII boundary).
        var splitIndex = 1024
        if (fullData[splitIndex] & 0b1100_0000) != 0b1000_0000 {
            splitIndex += 1
        }
        #expect((fullData[splitIndex] & 0b1100_0000) == 0b1000_0000)

        let chunk1 = fullData.subdata(in: 0 ..< splitIndex)
        let chunk2 = fullData.subdata(in: splitIndex ..< fullData.count)

        var parser = SSEParser()
        var events = parser.feed(chunk1)
        events.append(contentsOf: parser.feed(chunk2))
        events.append(contentsOf: parser.finish())

        #expect(events.count == 1)
        let event = try #require(events.first)
        #expect(event.id == "epoch1:77")
        #expect(event.event == "answer.delta")
        #expect(!event.data.contains("\u{FFFD}"))
        #expect(event.data == chinesePhrase)
    }

    @Test("Stops reconnecting immediately on HTTP 403 policy errors instead of looping")
    func stopsReconnectingOn403() async {
        final class FailingSSETransport: SSETransport, @unchecked Sendable {
            private let lock = NSLock()
            private let error: any Error
            private var attempts = 0

            init(error: any Error) {
                self.error = error
            }

            var openCount: Int {
                lock.withLock { attempts }
            }

            func openStream(for request: URLRequest) async throws -> AsyncThrowingStream<Data, any Error> {
                lock.withLock { attempts += 1 }
                throw error
            }
        }

        let transport = FailingSSETransport(error: LooperAPIError.forbidden(code: "forbidden", message: "blocked"))
        let client = SSEStreamClient(
            transport: transport,
            reconnectPolicy: SSEReconnectPolicy(initialDelaySeconds: 0.01, maxDelaySeconds: 0.1, multiplier: 2.0, maxAttempts: 5),
            sleep: { _ in }
        )

        let stream = client.stream(initialLastEventId: nil, reconnectOnEOF: true) { _ in
            URLRequest(url: URL(string: "https://looper.example.com/api/mobile/events")!)
        }

        await #expect(throws: LooperAPIError.forbidden(code: "forbidden", message: "blocked")) {
            for try await _ in stream {}
        }
        #expect(transport.openCount == 1)
    }

    @Test("Short-lived empty EOF streams escalate backoff and honor maxAttempts without resetting attempt count")
    func shortLivedEOFStreamsEscalateBackoffAndHonorMaxAttempts() async throws {
        let transport = MockSSETransport(scriptedStreams: [
            [],
            [],
            [],
            [],
        ])

        final class SleepRecorder: @unchecked Sendable {
            private let lock = NSLock()
            private var recorded: [TimeInterval] = []
            func append(_ seconds: TimeInterval) {
                lock.withLock { recorded.append(seconds) }
            }
            var values: [TimeInterval] {
                lock.withLock { recorded }
            }
        }
        let recorder = SleepRecorder()
        let client = SSEStreamClient(
            transport: transport,
            reconnectPolicy: SSEReconnectPolicy(
                initialDelaySeconds: 0.5,
                maxDelaySeconds: 10.0,
                multiplier: 2.0,
                maxAttempts: 2,
                healthyWindowSeconds: 30.0
            ),
            sleep: { delay in recorder.append(delay) },
            now: { 100.0 }
        )

        var outputs: [SSEStreamOutput] = []
        let stream = client.stream(initialLastEventId: "epoch1:1", reconnectOnEOF: true) { _ in
            URLRequest(url: URL(string: "https://looper.example.com/api/mobile/events")!)
        }

        for try await output in stream {
            outputs.append(output)
        }

        // Initial open + 2 retries = 3 opens total, then stops because attempt 3 > maxAttempts (2).
        #expect(transport.requests.count == 3)
        #expect(recorder.values == [0.5, 1.0])
        #expect(outputs == [
            .reconnecting(attempt: 1, delaySeconds: 0.5, lastEventId: "epoch1:1"),
            .reconnecting(attempt: 2, delaySeconds: 1.0, lastEventId: "epoch1:1"),
        ])
    }

    @Test("Backoff attempt counter resets after surviving past healthyWindowSeconds even on comment-only streams")
    func healthyWindowResetsBackoffCounter() async throws {
        let transport = MockSSETransport(scriptedStreams: [
            [Data(": keepalive\n".utf8)],
            [Data(": keepalive\n".utf8)],
            [Data("event: resync_required\ndata: {\"reason\":\"done\"}\n\n".utf8)],
        ])

        final class ClockBox: @unchecked Sendable {
            private let lock = NSLock()
            private var tick: TimeInterval = 0
            func next() -> TimeInterval {
                lock.withLock {
                    tick += 20.0
                    return tick
                }
            }
        }
        let clock = ClockBox()

        let client = SSEStreamClient(
            transport: transport,
            reconnectPolicy: SSEReconnectPolicy(
                initialDelaySeconds: 0.5,
                maxDelaySeconds: 8.0,
                multiplier: 2.0,
                maxAttempts: 1,
                healthyWindowSeconds: 15.0
            ),
            sleep: { _ in },
            now: { clock.next() }
        )

        var reconnectAttempts: [Int] = []
        let stream = client.stream(initialLastEventId: "epoch1:1", reconnectOnEOF: true) { _ in
            URLRequest(url: URL(string: "https://looper.example.com/api/mobile/events")!)
        }

        for try await output in stream {
            if case .reconnecting(let attempt, _, _) = output {
                reconnectAttempts.append(attempt)
            }
        }

        // Each connection lasted 20s >= 15s healthy window, so attempt reset to 0 before each reconnect.
        #expect(reconnectAttempts == [1, 1])
    }

    @Test("Incomplete EOF frames never dispatch or commit partial Last-Event-ID cursors")
    func incompleteEOFFramesDoNotCommitEventId() async throws {
        // 1. Truncated in the middle of the id: line
        do {
            var parser = SSEParser(lastEventId: "e:1")
            #expect(parser.feed("id: e:2").isEmpty)
            #expect(parser.finish().isEmpty)
            #expect(parser.lastEventId == "e:1")
        }

        // 2. Truncated in the middle of JSON data payload
        do {
            var parser = SSEParser(lastEventId: "e:1")
            #expect(parser.feed("id: e:2\nevent: task.changed\ndata: {\"partial").isEmpty)
            #expect(parser.finish().isEmpty)
            #expect(parser.lastEventId == "e:1")
        }

        // 3. Complete data line but missing terminating blank line before EOF
        do {
            var parser = SSEParser(lastEventId: "e:1")
            #expect(parser.feed("id: e:2\nevent: task.changed\ndata: {\"ok\":true}\n").isEmpty)
            #expect(parser.finish().isEmpty)
            #expect(parser.lastEventId == "e:1")
        }

        // 4. Blank-line frame with id: only and no data: lines does not commit lastEventId
        do {
            var parser = SSEParser(lastEventId: "e:1")
            #expect(parser.feed("id: e:2\n\n").isEmpty)
            #expect(parser.lastEventId == "e:1")
        }

        // 5. End-to-end reconnect preserves the last committed ID across a truncated EOF
        let transport = MockSSETransport(scriptedStreams: [
            [
                Data("id: e:2\nevent: task.changed\ndata: {\"ok\":true}\n\n".utf8),
                Data("id: e:3\nevent: task.changed\ndata: {\"truncated".utf8),
            ],
            [
                Data("event: resync_required\ndata: {\"reason\":\"done\"}\n\n".utf8),
            ],
        ])
        let client = SSEStreamClient(
            transport: transport,
            reconnectPolicy: SSEReconnectPolicy(initialDelaySeconds: 0.1, maxDelaySeconds: 1.0, multiplier: 2.0, maxAttempts: 2),
            sleep: { _ in }
        )

        let stream = client.stream(initialLastEventId: "e:1", reconnectOnEOF: true) { _ in
            URLRequest(url: URL(string: "https://looper.example.com/api/mobile/events")!)
        }
        for try await _ in stream {}

        #expect(transport.requests.count == 2)
        #expect(transport.requests[0].value(forHTTPHeaderField: "Last-Event-ID") == "e:1")
        #expect(transport.requests[1].value(forHTTPHeaderField: "Last-Event-ID") == "e:2")
    }
}
