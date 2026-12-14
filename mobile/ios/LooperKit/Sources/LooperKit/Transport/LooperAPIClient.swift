import Foundation

/// Injectable HTTP transport protocol so `LooperAPIClient` is 100% unit-testable offline.
public protocol URLSessionProtocol: Sendable {
    func data(for request: URLRequest) async throws -> (Data, URLResponse)
}

extension URLSession: URLSessionProtocol {}

/// Typed errors produced by `LooperAPIClient`.
public enum LooperAPIError: Error, LocalizedError, Sendable, Equatable {
    case missingToken
    case unauthorized
    case invalidPairingCode(String)
    case httpsRequired(String)
    case deviceReadOnly(String)
    case forbidden(code: String, message: String)
    case apiError(code: String, message: String, statusCode: Int)
    case needsConfirmation(confirmationId: String, impact: String)
    case httpError(statusCode: Int, message: String)
    case invalidResponse
    case decodingError(String)
    case networkError(String)

    public var isFatalAuthError: Bool {
        switch self {
        case .unauthorized, .missingToken, .httpsRequired, .deviceReadOnly, .forbidden:
            return true
        default:
            return false
        }
    }

    /// True when the error represents an authentication or permission rejection
    /// that must never be masked by endpoint failover.
    public var isAuthOrPolicyError: Bool {
        switch self {
        case .unauthorized, .missingToken, .invalidPairingCode, .httpsRequired, .deviceReadOnly, .forbidden:
            return true
        default:
            return false
        }
    }

    /// True when trying an alternate endpoint (e.g. Tailscale/LAN fallback) may succeed.
    public var isRetryableEndpointError: Bool {
        switch self {
        case .networkError, .invalidResponse:
            return true
        case .httpError(let statusCode, _):
            return statusCode >= 500 || statusCode == 408
        default:
            return false
        }
    }

    public var errorDescription: String? {
        switch self {
        case .missingToken:
            return "No device token found for this server. Please pair again."
        case .unauthorized:
            return "This device token was revoked or is no longer valid. Please pair again."
        case .invalidPairingCode(let message):
            return message.isEmpty
                ? "Invalid or expired pairing code. Please generate a new code and try again."
                : message
        case .httpsRequired(let message):
            return message.isEmpty ? "HTTPS is required to connect to a remote Looper instance." : message
        case .deviceReadOnly(let message):
            return message.isEmpty ? "This device is paired with read-only access." : message
        case .forbidden(_, let message):
            return message.isEmpty ? "Action forbidden." : message
        case .apiError(_, let message, _):
            return message
        case .needsConfirmation(_, let impact):
            return "Operator confirmation required: \(impact)"
        case .httpError(let statusCode, let message):
            return "HTTP \(statusCode): \(message)"
        case .invalidResponse:
            return "Received an invalid HTTP response from Looper."
        case .decodingError(let detail):
            return "Failed to decode Looper response: \(detail)"
        case .networkError(let detail):
            return "Network error: \(detail)"
        }
    }
}

/// Typed events emitted while streaming a unified Manager chat reply.
public enum ManagerReplyEvent: Sendable, Equatable {
    case turnStarted(canStop: Bool, canSteer: Bool)
    case phase(label: String, activity: String?, tool: String?)
    case tool(name: String, isError: Bool)
    case delta(String)
    case final(text: String, outcome: String?)
    case resyncRequired(reason: String)
    case heartbeat
}

/// Client protocol used by `LooperStore` so tests can inject deterministic stubs.
public protocol LooperClientProtocol: Sendable {
    func exchangePairingCode(
        baseURL: URL,
        request: PairExchangeRequest
    ) async throws -> PairExchangeResponse

    func fetchBootstrap() async throws -> BootstrapSnapshot
    func fetchBootstrap(at baseURL: URL, bearerToken: String) async throws -> BootstrapSnapshot
    func resolveReachableEndpoint(for profile: ServerProfile) async throws -> (url: URL, snapshot: BootstrapSnapshot)
    func fetchTaskDetail(taskId: String) async throws -> TaskSummary
    func fetchChatHistory(sessionId: String, limit: Int) async throws -> ChatHistoryResponse
    func fetchHealth() async throws -> ServerHealthSummary

    func sendManagerMessage(
        text: String,
        sessionId: String?,
        messageId: String?,
        attachments: [ChatAttachmentUpload],
        language: String,
        delivery: String?
    ) async throws -> ChatSendResponse

    func streamManagerReply(correlationId: String) -> AsyncThrowingStream<ManagerReplyEvent, any Error>
    func stopManagerTurn(messageId: String) async throws

    func replyGate(
        taskId: String,
        gate: String,
        text: String,
        agendaItem: String?,
        option: String?
    ) async throws -> GateReplyResponse

    func endGate(taskId: String, gate: String, text: String?) async throws -> GateReplyResponse

    func confirmClientRequest(requestId: String) async throws -> ClientRequestDecisionResponse
    func declineClientRequest(requestId: String, reason: String?) async throws -> ClientRequestDecisionResponse

    func registerPushToken(_ registration: PushTokenRegistration) async throws
    func disconnect() async throws

    func streamServerEvents(lastEventId: String?) -> AsyncThrowingStream<SSEStreamOutput, any Error>
}

/// Async/await HTTP & SSE client for Looper's `/api/mobile/*` and `/api/v1/*` contracts.
public final class LooperAPIClient: LooperClientProtocol, Sendable {
    public let profile: ServerProfile?
    private let tokenStore: any TokenStore
    private let session: any URLSessionProtocol
    private let sseClient: SSEStreamClient
    private let onUnauthorized: (@Sendable () async -> Void)?

    public init(
        profile: ServerProfile?,
        tokenStore: any TokenStore,
        session: any URLSessionProtocol = URLSession.shared,
        sseClient: SSEStreamClient = SSEStreamClient(),
        onUnauthorized: (@Sendable () async -> Void)? = nil
    ) {
        self.profile = profile
        self.tokenStore = tokenStore
        self.session = session
        self.sseClient = sseClient
        self.onUnauthorized = onUnauthorized
    }

    // MARK: - Pairing (Unauthenticated)

    public func exchangePairingCode(
        baseURL: URL,
        request: PairExchangeRequest
    ) async throws -> PairExchangeResponse {
        let normalized = try ServerProfile.validateAndNormalizeURL(baseURL)
        let url = endpointURL(baseURL: normalized, path: "/api/mobile/pair/exchange")
        var urlRequest = URLRequest(url: url)
        urlRequest.httpMethod = "POST"
        urlRequest.setValue("application/json", forHTTPHeaderField: "Content-Type")
        urlRequest.setValue("application/json", forHTTPHeaderField: "Accept")
        urlRequest.httpBody = try JSONEncoder().encode(request)
        return try await execute(urlRequest, expecting: PairExchangeResponse.self, isAuthenticated: false)
    }

    // MARK: - Mobile Endpoints

    public func fetchBootstrap() async throws -> BootstrapSnapshot {
        let request = try authenticatedRequest(method: "GET", path: "/api/mobile/bootstrap")
        return try await execute(request, expecting: BootstrapSnapshot.self)
    }

    /// Fetches `/api/mobile/bootstrap` against an explicit URL and Bearer token (used by
    /// direct-token pairing and multi-endpoint failover probes).
    public func fetchBootstrap(at baseURL: URL, bearerToken: String) async throws -> BootstrapSnapshot {
        let normalized = try ServerProfile.validateAndNormalizeURL(baseURL)
        let trimmedToken = bearerToken.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedToken.isEmpty else {
            throw LooperAPIError.missingToken
        }
        var request = URLRequest(url: ServerProfile.endpointURL(baseURL: normalized, path: "/api/mobile/bootstrap"))
        request.httpMethod = "GET"
        request.setValue("Bearer \(trimmedToken)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        return try await execute(request, expecting: BootstrapSnapshot.self)
    }

    /// Probes `profile.candidateURLs` in order (primary first, then alternates), falling back
    /// only on network/transport or 5xx errors and never swallowing 401/403 auth errors.
    public func resolveReachableEndpoint(for profile: ServerProfile) async throws -> (url: URL, snapshot: BootstrapSnapshot) {
        guard let token = try? tokenStore.load(forKey: profile.tokenKey), !token.isEmpty else {
            throw LooperAPIError.missingToken
        }

        var lastError: (any Error)?
        for candidate in profile.candidateURLs {
            do {
                let snapshot = try await fetchBootstrap(at: candidate, bearerToken: token)
                return (candidate, snapshot)
            } catch let apiError as LooperAPIError {
                if apiError.isAuthOrPolicyError {
                    throw apiError
                }
                if apiError.isRetryableEndpointError {
                    lastError = apiError
                    continue
                }
                throw apiError
            } catch {
                lastError = error
                continue
            }
        }
        throw lastError ?? LooperAPIError.networkError("No reachable endpoint for \(profile.name).")
    }

    public func registerPushToken(_ registration: PushTokenRegistration) async throws {
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/mobile/push_token",
            body: registration
        )
        _ = try await executeAllowingEmpty(request)
    }

    public func disconnect() async throws {
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/mobile/disconnect",
            body: EmptyResult()
        )
        _ = try await executeAllowingEmpty(request)
    }

    // MARK: - V1 Operations

    public func fetchTaskDetail(taskId: String) async throws -> TaskSummary {
        struct Payload: Encodable {
            let task_id: String
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/tasks/detail",
            body: Payload(task_id: taskId)
        )
        return try await execute(request, expecting: TaskSummary.self)
    }

    public func fetchChatHistory(sessionId: String, limit: Int = 50) async throws -> ChatHistoryResponse {
        struct Payload: Encodable {
            let session_id: String
            let limit: Int
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/operator_chat/messages",
            body: Payload(session_id: sessionId, limit: limit)
        )
        return try await execute(request, expecting: ChatHistoryResponse.self)
    }

    public func fetchHealth() async throws -> ServerHealthSummary {
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/system/health",
            body: EmptyResult()
        )
        return try await execute(request, expecting: ServerHealthSummary.self)
    }

    public func sendManagerMessage(
        text: String,
        sessionId: String? = nil,
        messageId: String? = nil,
        attachments: [ChatAttachmentUpload] = [],
        language: String = "zh",
        delivery: String? = nil
    ) async throws -> ChatSendResponse {
        struct Payload: Encodable {
            let text: String
            let session_id: String?
            let message_id: String?
            let language: String
            let delivery: String?
            let attachments: [ChatAttachmentUpload]?
        }
        let payload = Payload(
            text: text,
            session_id: sessionId,
            message_id: messageId,
            language: language,
            delivery: delivery,
            attachments: attachments.isEmpty ? nil : attachments
        )
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/operator_chat/send",
            body: payload
        )
        return try await execute(request, expecting: ChatSendResponse.self)
    }

    public func streamManagerReply(correlationId: String) -> AsyncThrowingStream<ManagerReplyEvent, any Error> {
        struct Payload: Encodable {
            let correlation_id: String
        }
        let sse = sseClient
        let client = self
        return AsyncThrowingStream { continuation in
            let task = Task {
                do {
                    let stream = sse.stream(initialLastEventId: nil, reconnectOnEOF: false) { _ in
                        try client.authenticatedRequest(
                            method: "POST",
                            path: "/api/v1/operator_chat/reply_events",
                            body: Payload(correlation_id: correlationId)
                        )
                    }
                    for try await output in stream {
                        switch output {
                        case .resyncRequired(let reason):
                            continuation.yield(.resyncRequired(reason: reason))
                        case .reconnecting:
                            break
                        case .event(let sseEvent):
                            if let mapped = Self.mapManagerReplyEvent(sseEvent) {
                                continuation.yield(mapped)
                            }
                        }
                    }
                    continuation.finish()
                } catch let error as LooperAPIError where error == .unauthorized {
                    await client.onUnauthorized?()
                    continuation.finish(throwing: error)
                } catch {
                    continuation.finish(throwing: error)
                }
            }
            continuation.onTermination = { _ in
                task.cancel()
            }
        }
    }

    public func stopManagerTurn(messageId: String) async throws {
        struct Payload: Encodable {
            let message_id: String
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/operator_chat/stop",
            body: Payload(message_id: messageId)
        )
        _ = try await executeAllowingEmpty(request)
    }

    public func replyGate(
        taskId: String,
        gate: String,
        text: String,
        agendaItem: String? = nil,
        option: String? = nil
    ) async throws -> GateReplyResponse {
        struct Payload: Encodable {
            let task_id: String
            let gate: String
            let text: String
            let agenda_item: String?
            let option: String?
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/ops/gates/reply",
            body: Payload(
                task_id: taskId,
                gate: gate,
                text: text,
                agenda_item: agendaItem,
                option: option
            )
        )
        return try await execute(request, expecting: GateReplyResponse.self)
    }

    public func endGate(taskId: String, gate: String, text: String? = nil) async throws -> GateReplyResponse {
        struct Payload: Encodable {
            let task_id: String
            let gate: String
            let text: String?
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/ops/gates/end",
            body: Payload(task_id: taskId, gate: gate, text: text)
        )
        return try await execute(request, expecting: GateReplyResponse.self)
    }

    public func confirmClientRequest(requestId: String) async throws -> ClientRequestDecisionResponse {
        struct ConfirmRequestPayload: Encodable {
            let request_id: String
        }
        struct ConfirmTokenPayload: Encodable {
            let confirmation_id: String
        }

        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/client_requests/confirm",
            body: ConfirmRequestPayload(request_id: requestId)
        )
        do {
            return try await execute(request, expecting: ClientRequestDecisionResponse.self)
        } catch LooperAPIError.needsConfirmation(let confirmationId, _) {
            let confirmReq = try authenticatedRequest(
                method: "POST",
                path: "/api/v1/confirm",
                body: ConfirmTokenPayload(confirmation_id: confirmationId)
            )
            return try await execute(confirmReq, expecting: ClientRequestDecisionResponse.self)
        }
    }

    public func declineClientRequest(requestId: String, reason: String? = nil) async throws -> ClientRequestDecisionResponse {
        struct Payload: Encodable {
            let request_id: String
            let reason: String?
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/client_requests/decline",
            body: Payload(request_id: requestId, reason: reason)
        )
        return try await execute(request, expecting: ClientRequestDecisionResponse.self)
    }

    public func streamServerEvents(lastEventId: String?) -> AsyncThrowingStream<SSEStreamOutput, any Error> {
        let client = self
        return sseClient.stream(initialLastEventId: lastEventId, reconnectOnEOF: true) { _ in
            try client.authenticatedRequest(method: "GET", path: "/api/mobile/events")
        }
    }

    // MARK: - Internal Helpers

    private func authenticatedRequest(method: String, path: String) throws -> URLRequest {
        guard let profile else {
            throw LooperAPIError.missingToken
        }
        guard let token = try? tokenStore.load(forKey: profile.tokenKey), !token.isEmpty else {
            throw LooperAPIError.missingToken
        }
        var request = URLRequest(url: profile.endpointURL(path: path))
        request.httpMethod = method
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue("mobile-\(profile.deviceId)", forHTTPHeaderField: "X-Looper-Session")
        return request
    }

    private func authenticatedRequest<Body: Encodable>(
        method: String,
        path: String,
        body: Body
    ) throws -> URLRequest {
        var request = try authenticatedRequest(method: method, path: path)
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(body)
        return request
    }

    private func execute<T: Decodable & Sendable>(
        _ request: URLRequest,
        expecting type: T.Type,
        isAuthenticated: Bool = true
    ) async throws -> T {
        let (data, http) = try await performRaw(request)
        try await checkStatus(http, data: data, isAuthenticated: isAuthenticated)

        let decoder = JSONDecoder()
        if let jsonObject = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           jsonObject["status"] != nil {
            let envelope: APIEnvelope<T>
            do {
                envelope = try decoder.decode(APIEnvelope<T>.self, from: data)
            } catch {
                throw LooperAPIError.decodingError(String(describing: error))
            }
            switch envelope.status {
            case "ok":
                if let result = envelope.result {
                    return result
                }
                if T.self == EmptyResult.self, let empty = EmptyResult() as? T {
                    return empty
                }
                throw LooperAPIError.decodingError("Missing 'result' field in ok envelope.")
            case "needs_confirmation":
                throw LooperAPIError.needsConfirmation(
                    confirmationId: envelope.confirmationId ?? "",
                    impact: envelope.impact ?? ""
                )
            case "error":
                let code = envelope.error?.code ?? "error"
                let message = envelope.error?.message ?? "Unknown API error"
                throw Self.mapAPIError(
                    code: code,
                    message: message,
                    statusCode: http.statusCode,
                    reason: envelope.error?.details?.reason
                )
            default:
                throw LooperAPIError.decodingError("Unexpected API envelope status '\(envelope.status)'.")
            }
        }

        // Non-envelope flat JSON payloads returned by /api/mobile/* endpoints.
        do {
            return try decoder.decode(T.self, from: data)
        } catch {
            throw LooperAPIError.decodingError(error.localizedDescription)
        }
    }

    private func executeAllowingEmpty(_ request: URLRequest) async throws -> EmptyResult {
        let (data, http) = try await performRaw(request)
        try await checkStatus(http, data: data, isAuthenticated: true)
        if data.isEmpty {
            return EmptyResult()
        }
        if let envelope = try? JSONDecoder().decode(APIEnvelope<EmptyResult>.self, from: data),
           envelope.status == "error" {
            let code = envelope.error?.code ?? "error"
            let message = envelope.error?.message ?? "Unknown API error"
            throw Self.mapAPIError(
                code: code,
                message: message,
                statusCode: http.statusCode,
                reason: envelope.error?.details?.reason
            )
        }
        return EmptyResult()
    }

    private func performRaw(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await session.data(for: request)
        } catch {
            throw LooperAPIError.networkError(error.localizedDescription)
        }
        guard let http = response as? HTTPURLResponse else {
            throw LooperAPIError.invalidResponse
        }
        return (data, http)
    }

    private func checkStatus(
        _ http: HTTPURLResponse,
        data: Data,
        isAuthenticated: Bool
    ) async throws {
        if http.statusCode == 401 {
            let errorDetail = Self.decodeErrorDetail(from: data)
            if !isAuthenticated || errorDetail?.code == "invalid_pairing_code" {
                let rawMessage = errorDetail?.message ?? ""
                let cleaned = (rawMessage == "invalid_pairing_code" || rawMessage == "unauthorized") ? "" : rawMessage
                throw LooperAPIError.invalidPairingCode(cleaned)
            }
            await onUnauthorized?()
            throw LooperAPIError.unauthorized
        }
        if http.statusCode == 403 {
            let errorDetail = Self.decodeErrorDetail(from: data)
            let code = errorDetail?.code ?? "forbidden"
            let message = errorDetail?.message ?? "Access forbidden."
            throw Self.mapAPIError(
                code: code,
                message: message,
                statusCode: 403,
                reason: errorDetail?.details?.reason
            )
        }
        if http.statusCode == 202 {
            if let envelope = try? JSONDecoder().decode(APIEnvelope<EmptyResult>.self, from: data),
               envelope.status == "needs_confirmation",
               let confirmationId = envelope.confirmationId {
                throw LooperAPIError.needsConfirmation(
                    confirmationId: confirmationId,
                    impact: envelope.impact ?? ""
                )
            }
        }
        if !(200 ..< 300).contains(http.statusCode) {
            if let errorDetail = Self.decodeErrorDetail(from: data) {
                throw Self.mapAPIError(
                    code: errorDetail.code,
                    message: errorDetail.message,
                    statusCode: http.statusCode,
                    reason: errorDetail.details?.reason
                )
            }
            let rawText = String(data: data, encoding: .utf8) ?? ""
            throw LooperAPIError.httpError(statusCode: http.statusCode, message: rawText)
        }
    }

    static func decodeErrorDetail(from data: Data) -> APIErrorDetail? {
        guard !data.isEmpty else { return nil }
        let decoder = JSONDecoder()
        if let envelope = try? decoder.decode(APIEnvelope<EmptyResult>.self, from: data),
           let detail = envelope.error {
            return detail
        }
        struct FlatErrorPayload: Decodable {
            let error: String
            let message: String?
        }
        if let flat = try? decoder.decode(FlatErrorPayload.self, from: data) {
            return APIErrorDetail(code: flat.error, message: flat.message ?? flat.error)
        }
        return try? decoder.decode(APIErrorDetail.self, from: data)
    }

    static func mapAPIError(
        code: String,
        message: String,
        statusCode: Int,
        reason: String? = nil
    ) -> LooperAPIError {
        let normalizedReason = reason?.trimmingCharacters(in: .whitespacesAndNewlines)
        let primaryKey = (normalizedReason?.isEmpty == false) ? normalizedReason! : code

        func resolvedMessage(for key: String) -> String {
            message == key ? "" : message
        }

        switch primaryKey {
        case "https_required":
            return .httpsRequired(resolvedMessage(for: "https_required"))
        case "device_read_only":
            return .deviceReadOnly(resolvedMessage(for: "device_read_only"))
        case "invalid_pairing_code":
            return .invalidPairingCode(resolvedMessage(for: "invalid_pairing_code"))
        case "unauthorized":
            return .unauthorized
        case "forbidden", "blocked":
            if code == "https_required" {
                return .httpsRequired(resolvedMessage(for: "https_required"))
            }
            if code == "device_read_only" {
                return .deviceReadOnly(resolvedMessage(for: "device_read_only"))
            }
            return .forbidden(code: code, message: message)
        default:
            if code == "https_required" {
                return .httpsRequired(resolvedMessage(for: "https_required"))
            }
            if code == "device_read_only" {
                return .deviceReadOnly(resolvedMessage(for: "device_read_only"))
            }
            if statusCode == 403 {
                return .forbidden(code: primaryKey, message: message)
            }
            return .apiError(code: primaryKey, message: message, statusCode: statusCode)
        }
    }

    private func endpointURL(baseURL: URL, path: String) -> URL {
        let trimmed = path.hasPrefix("/") ? path : "/\(path)"
        guard var components = URLComponents(url: baseURL, resolvingAgainstBaseURL: false) else {
            return baseURL.appendingPathComponent(trimmed)
        }
        components.path = components.path + trimmed
        return components.url ?? baseURL.appendingPathComponent(trimmed)
    }

    // MARK: - SSE Reply Mapping

    private static func mapManagerReplyEvent(_ sseEvent: SSEEvent) -> ManagerReplyEvent? {
        struct DeltaDTO: Decodable { let text: String }
        struct FinalResponseDTO: Decodable { let message: String? }
        struct FinalDTO: Decodable {
            let text: String?
            let response: FinalResponseDTO?
            let outcome: String?
        }
        struct TurnStartedDTO: Decodable {
            let can_stop: Bool?
            let can_steer: Bool?
        }
        struct PhaseDTO: Decodable {
            let label: String
            let activity: String?
            let tool: String?
        }
        struct ToolDTO: Decodable {
            let name: String
            let is_error: Bool?
        }

        switch sseEvent.event {
        case "answer.delta", "delta":
            guard let dto = try? sseEvent.decodeJSON(DeltaDTO.self) else { return nil }
            return .delta(dto.text)
        case "answer.final", "final":
            guard let dto = try? sseEvent.decodeJSON(FinalDTO.self) else { return nil }
            let text = dto.text ?? dto.response?.message ?? ""
            return .final(text: text, outcome: dto.outcome)
        case "turn.started":
            let dto = try? sseEvent.decodeJSON(TurnStartedDTO.self)
            return .turnStarted(canStop: dto?.can_stop ?? false, canSteer: dto?.can_steer ?? false)
        case "agent.phase", "status":
            guard let dto = try? sseEvent.decodeJSON(PhaseDTO.self) else { return nil }
            return .phase(label: dto.label, activity: dto.activity, tool: dto.tool)
        case "agent.tool":
            guard let dto = try? sseEvent.decodeJSON(ToolDTO.self) else { return nil }
            return .tool(name: dto.name, isError: dto.is_error ?? false)
        case "heartbeat":
            return .heartbeat
        default:
            return nil
        }
    }
}
