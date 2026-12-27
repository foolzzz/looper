import Foundation

/// Outcome of executing an interactive lock-screen APNs decision in the background.
public enum BackgroundDecisionOutcome: Sendable, Equatable {
    case executed(InteractiveNotificationDecision)
    case skippedNoMatchingServer
    case skippedReadOnlyDevice
    case failed(String)
}

/// Executes Face ID-authenticated lock-screen notification actions (`APPROVE_GATE`, `REJECT_GATE`,
/// `APPROVE_DESKTOP_ONCE`, `DENY_DESKTOP`) directly against the paired Looper server using stored
/// `ServerProfile` + `TokenStore` credentials, without launching the UI to foreground.
public struct PushNotificationDecisionRouter: Sendable {
    public typealias ClientFactory = @Sendable (ServerProfile, any TokenStore) -> any LooperClientProtocol

    private let profileStore: any ServerProfileStore
    private let tokenStore: any TokenStore
    private let clientFactory: ClientFactory

    public init(
        profileStore: any ServerProfileStore = UserDefaultsServerProfileStore(),
        tokenStore: any TokenStore,
        clientFactory: ClientFactory? = nil
    ) {
        self.profileStore = profileStore
        self.tokenStore = tokenStore
        self.clientFactory = clientFactory ?? { profile, store in
            LooperAPIClient(profile: profile, tokenStore: store)
        }
    }

    /// Resolves the target paired `ServerProfile` for `deviceId` (or the active server when omitted).
    public func resolveProfile(forDeviceId deviceId: String?) -> ServerProfile? {
        let profiles = profileStore.loadProfiles()
        guard !profiles.isEmpty else { return nil }
        if let deviceId, !deviceId.isEmpty {
            return profiles.first(where: { $0.deviceId == deviceId })
        }
        if let activeId = profileStore.loadActiveServerId(),
           let active = profiles.first(where: { $0.id == activeId }) {
            return active
        }
        return profiles.first
    }

    /// Parses and executes an interactive notification action if recognized; returns `nil` for non-decision actions.
    public func handleAction(
        actionIdentifier: String,
        userInfo: [AnyHashable: Any]
    ) async -> BackgroundDecisionOutcome? {
        guard let decision = InteractiveNotificationDecision.parse(
            actionIdentifier: actionIdentifier,
            userInfo: userInfo
        ) else {
            return nil
        }
        return await execute(decision)
    }

    /// Executes a parsed lock-screen decision against the matching paired server, attempting endpoint
    /// failover when multiple endpoints are configured.
    public func execute(_ decision: InteractiveNotificationDecision) async -> BackgroundDecisionOutcome {
        guard let profile = resolveProfile(forDeviceId: decision.deviceId) else {
            return .skippedNoMatchingServer
        }
        guard profile.scope.allowsWrites else {
            return .skippedReadOnlyDevice
        }

        let effectiveProfile = await resolvedProfile(for: profile)
        let client = clientFactory(effectiveProfile, tokenStore)

        do {
            switch decision {
            case .approveGate(let taskId, let gate, _, _, let agendaItem):
                let cleanedAgenda = agendaItem?.trimmingCharacters(in: .whitespacesAndNewlines)
                let resolvedAgenda = (cleanedAgenda?.isEmpty == false) ? cleanedAgenda : nil
                _ = try await client.replyGate(
                    taskId: taskId,
                    gate: gate,
                    text: "Approved from lock screen",
                    agendaItem: resolvedAgenda,
                    option: resolvedAgenda != nil ? "approve" : nil
                )
            case .rejectGate(let taskId, let gate, _, _, let agendaItem):
                let cleanedAgenda = agendaItem?.trimmingCharacters(in: .whitespacesAndNewlines)
                let resolvedAgenda = (cleanedAgenda?.isEmpty == false) ? cleanedAgenda : nil
                _ = try await client.replyGate(
                    taskId: taskId,
                    gate: gate,
                    text: "Rejected from lock screen",
                    agendaItem: resolvedAgenda,
                    option: resolvedAgenda != nil ? "reject" : nil
                )
            case .approveDesktopOnce(let id, let kind, let bindingHash, _):
                _ = try await client.approveDesktopApproval(
                    id: id,
                    scope: .once,
                    kind: kind,
                    bindingHash: bindingHash
                )
            case .denyDesktop(let id, let kind, let bindingHash, _):
                _ = try await client.denyDesktopApproval(
                    id: id,
                    kind: kind,
                    bindingHash: bindingHash
                )
            }
            return .executed(decision)
        } catch {
            return .failed(error.localizedDescription)
        }
    }

    /// Builds candidate notification identifiers that should be cleared when an entity is decided or dismissed.
    public static func dismissCandidateIdentifiers(forEntityId entityId: String, collapseId: String? = nil) -> [String] {
        var ids: [String] = []
        func appendUnique(_ value: String?) {
            guard let trimmed = value?.trimmingCharacters(in: .whitespacesAndNewlines),
                  !trimmed.isEmpty,
                  !ids.contains(trimmed) else {
                return
            }
            ids.append(trimmed)
        }
        appendUnique(entityId)
        appendUnique(collapseId)
        appendUnique("gate:\(entityId)")
        appendUnique("work_item:\(entityId)")
        appendUnique("desktop:\(entityId)")
        appendUnique("cost_hold:\(entityId)")
        appendUnique("client_confirm:\(entityId)")
        return ids
    }

    private func resolvedProfile(for profile: ServerProfile) async -> ServerProfile {
        guard profile.endpoints.count > 1 else {
            return profile
        }
        let probeClient = clientFactory(profile, tokenStore)
        if let resolved = try? await probeClient.resolveReachableEndpoint(for: profile),
           let adjusted = try? profile.usingEndpoint(resolved.url) {
            return adjusted
        }
        return profile
    }
}
