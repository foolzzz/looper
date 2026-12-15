import AppIntents
import Foundation
import LooperKit

/// Shared helper resolving the currently active paired Looper server and authenticated client
/// for Siri, Shortcuts, and iPhone Action Button App Intents.
private enum LooperIntentClientResolver {
    private static let tokenStoreService = "dev.looper.ios.device-tokens"

    static func resolveActiveClient() async -> (profile: ServerProfile, client: LooperAPIClient)? {
        let profileStore = UserDefaultsServerProfileStore()
        let tokenStore = KeychainTokenStore(service: tokenStoreService)
        let profiles = profileStore.loadProfiles()
        guard !profiles.isEmpty else { return nil }

        let active: ServerProfile
        if let activeId = profileStore.loadActiveServerId(),
           let matched = profiles.first(where: { $0.id == activeId }) {
            active = matched
        } else {
            active = profiles[0]
        }

        let probeClient = LooperAPIClient(profile: active, tokenStore: tokenStore)
        if active.endpoints.count > 1,
           let resolved = try? await probeClient.resolveReachableEndpoint(for: active),
           let adjusted = try? active.usingEndpoint(resolved.url) {
            return (adjusted, LooperAPIClient(profile: adjusted, tokenStore: tokenStore))
        }
        return (active, probeClient)
    }
}

/// Sends a prompt directly to the active Looper Manager from Siri, Shortcuts, or iPhone Action Button.
struct AskLooperIntent: AppIntent {
    static let title: LocalizedStringResource = "Ask Looper"
    static let description = IntentDescription(
        "Send a prompt or instruction directly to your active Looper Manager.",
        categoryName: "Manager"
    )
    static let openAppWhenRun: Bool = false

    @Parameter(
        title: "Prompt",
        description: "The instruction or question to send to Looper.",
        requestValueDialog: IntentDialog("What would you like Looper to do?")
    )
    var prompt: String

    static var parameterSummary: some ParameterSummary {
        Summary("Ask Looper \(\.$prompt)")
    }

    func perform() async throws -> some IntentResult & ProvidesDialog {
        let trimmed = prompt.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            return .result(dialog: IntentDialog("Please provide a prompt to send to Looper."))
        }

        guard let (profile, client) = await LooperIntentClientResolver.resolveActiveClient() else {
            return .result(
                dialog: IntentDialog("No Looper server is paired yet. Open Looper to pair your desktop instance.")
            )
        }

        guard profile.scope.allowsWrites else {
            return .result(
                dialog: IntentDialog("\(profile.name) is paired in read-only mode. Pair with full access to send prompts.")
            )
        }

        do {
            let messageId = "intent-\(UUID().uuidString.prefix(12).lowercased())"
            _ = try await client.sendOperatorMessage(
                text: trimmed,
                sessionId: "mobile-main",
                managerId: nil,
                messageId: messageId,
                attachments: [],
                language: "zh",
                delivery: .queue
            )
            return .result(
                dialog: IntentDialog("Sent to \(profile.name). Your Looper Manager is on it.")
            )
        } catch {
            return .result(
                dialog: IntentDialog("Could not reach \(profile.name): \(error.localizedDescription)")
            )
        }
    }
}

/// Queries the active Looper server for pending Gates, Desktop Approvals, Client Requests, and Cost Holds.
struct CheckPendingGatesIntent: AppIntent {
    static let title: LocalizedStringResource = "Check Pending Looper Gates"
    static let description = IntentDescription(
        "Summarize pending user gates, desktop approvals, and cost holds waiting for your decision.",
        categoryName: "Approvals"
    )
    static let openAppWhenRun: Bool = false

    func perform() async throws -> some IntentResult & ProvidesDialog {
        guard let (profile, client) = await LooperIntentClientResolver.resolveActiveClient() else {
            return .result(
                dialog: IntentDialog("No Looper server is paired yet. Open Looper to pair your desktop instance.")
            )
        }

        do {
            let snapshot = try await client.fetchBootstrap()
            let desktopApprovals = (try? await client.listDesktopApprovals()) ?? []

            let gateCount = snapshot.pendingGates.count
            let clientReqCount = snapshot.pendingClientRequests.count
            let costHoldCount = snapshot.costHoldTasks.count
            let desktopCount = desktopApprovals.count
            let total = gateCount + clientReqCount + costHoldCount + desktopCount

            guard total > 0 else {
                return .result(
                    dialog: IntentDialog("All clear on \(profile.name). No gates or approvals are waiting for you.")
                )
            }

            var parts: [String] = []
            if gateCount > 0 {
                parts.append(gateCount == 1 ? "1 pending gate" : "\(gateCount) pending gates")
            }
            if desktopCount > 0 {
                parts.append(desktopCount == 1 ? "1 desktop approval" : "\(desktopCount) desktop approvals")
            }
            if clientReqCount > 0 {
                parts.append(clientReqCount == 1 ? "1 client request" : "\(clientReqCount) client requests")
            }
            if costHoldCount > 0 {
                parts.append(costHoldCount == 1 ? "1 cost hold" : "\(costHoldCount) cost holds")
            }

            var summary = "On \(profile.name), you have \(parts.joined(separator: ", "))."
            let topTopics = snapshot.pendingGates.prefix(2).map(\.topic).filter { !$0.isEmpty }
            if !topTopics.isEmpty {
                summary += " Top gates: \(topTopics.joined(separator: "; "))."
            }
            return .result(dialog: IntentDialog(stringLiteral: summary))
        } catch {
            return .result(
                dialog: IntentDialog("Could not check \(profile.name): \(error.localizedDescription)")
            )
        }
    }
}

/// Exposes Looper intents in the Shortcuts app, Siri, and iPhone Action Button picker.
struct LooperAppShortcuts: AppShortcutsProvider {
    static var appShortcuts: [AppShortcut] {
        AppShortcut(
            intent: AskLooperIntent(),
            phrases: [
                "Ask \(.applicationName)",
                "Tell \(.applicationName) to do something",
            ],
            shortTitle: "Ask Looper",
            systemImageName: "sparkles"
        )
        AppShortcut(
            intent: CheckPendingGatesIntent(),
            phrases: [
                "Check pending gates in \(.applicationName)",
                "What needs my approval in \(.applicationName)",
            ],
            shortTitle: "Pending Gates",
            systemImageName: "checkmark.shield"
        )
    }
}
