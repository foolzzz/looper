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
}
