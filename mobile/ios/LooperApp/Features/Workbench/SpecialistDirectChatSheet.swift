import LooperKit
import SwiftUI

/// Dedicated 1:1 streaming direct-chat sheet for a Global or Project Resident Specialist,
/// with steer/queue delivery control and safe 409 dirty-worktree close confirmation.
struct SpecialistDirectChatSheet: View {
    let initialSpecialist: WorkerSpecialist
    @Bindable var store: LooperStore
    @Environment(\.dismiss) private var dismiss

    @State private var detail: SpecialistDetailResponse?
    @State private var isLoadingDetail = false
    @State private var errorMessage: String?
    @State private var noticeMessage: String?

    @State private var turns: [ChatTurnItem] = []
    @State private var draft = ""
    @State private var deliveryMode: ChatDeliveryMode = .steer
    @State private var isSending = false
    @State private var streamTask: Task<Void, Never>?
    @State private var isMemoryExpanded = false
    @State private var expandedThinkingTurnIds: Set<String> = []

    @State private var isClosingSession = false
    @State private var dirtyConflict: WorktreeDirtyConflict?

    @State private var dictationController = VoiceDictationController()
    @FocusState private var isComposerFocused: Bool

    private var specialist: WorkerSpecialist {
        detail?.specialist ?? initialSpecialist
    }

    private var activeDispatchId: String? {
        detail?.activeDirectChatDispatchId ?? initialSpecialist.activeDirectChatDispatchId
    }

    private var activeSessionId: String? {
        detail?.activeDirectChatSessionId ?? initialSpecialist.activeDirectChatSessionId
    }

    private var isReadOnly: Bool {
        store.activeServer?.scope.allowsWrites == false
    }

    private var canSend: Bool {
        !isReadOnly && !isSending && !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    var body: some View {
        NavigationStack {
            VStack(spacing: 0) {
                ScrollViewReader { proxy in
                    ScrollView {
                        VStack(alignment: .leading, spacing: 14) {
                            specialistHeaderCard

                            if let error = errorMessage {
                                inlineBanner(
                                    text: error,
                                    color: LooperTheme.danger,
                                    icon: "exclamationmark.triangle.fill"
                                ) {
                                    errorMessage = nil
                                }
                            }

                            if let notice = noticeMessage {
                                inlineBanner(
                                    text: notice,
                                    color: LooperTheme.success,
                                    icon: "checkmark.circle.fill"
                                ) {
                                    noticeMessage = nil
                                }
                            }

                            if turns.isEmpty && !isLoadingDetail {
                                ContentUnavailableView(
                                    store.tx("与专岗直连对话", "Direct Specialist Chat"),
                                    systemImage: specialist.isReviewer
                                        ? "magnifyingglass.circle"
                                        : "cpu",
                                    description: Text(
                                        store.tx(
                                            "向「\(specialist.displayName)」发送指令，支持实时流式思考、工具进度与柔顺转向。",
                                            "Send instructions directly to \(specialist.displayName) with live streaming thinking, tool activity, and steer delivery."
                                        )
                                    )
                                )
                                .padding(.top, 24)
                            } else {
                                LazyVStack(alignment: .leading, spacing: 12) {
                                    ForEach(turns) { turn in
                                        turnBubble(turn)
                                            .id(turn.id)
                                    }
                                }
                            }
                        }
                        .padding(16)
                    }
                    .onChange(of: turns.count) { _, _ in
                        if let lastId = turns.last?.id {
                            withAnimation(.easeOut(duration: 0.18)) {
                                proxy.scrollTo(lastId, anchor: .bottom)
                            }
                        }
                    }
                }

                composerBar
            }
            .navigationTitle(specialist.displayName)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button {
                        LooperHaptics.impactLight()
                        Task { await loadSpecialistDetail() }
                    } label: {
                        Image(systemName: "arrow.clockwise")
                    }
                    .disabled(isLoadingDetail)
                    .accessibilityLabel(store.tx("刷新专岗状态", "Refresh specialist"))
                }

                if activeDispatchId != nil && !isReadOnly {
                    ToolbarItem(placement: .topBarTrailing) {
                        Button(role: .destructive) {
                            LooperHaptics.warning()
                            Task { await requestCloseSession(force: false) }
                        } label: {
                            if isClosingSession {
                                ProgressView().controlSize(.mini)
                            } else {
                                Label(
                                    store.tx("关闭会话", "Close Session"),
                                    systemImage: "xmark.circle"
                                )
                                .font(.caption.weight(.semibold))
                            }
                        }
                        .disabled(isClosingSession)
                    }
                }

                ToolbarItem(placement: .confirmationAction) {
                    Button(store.tx("完成", "Done")) {
                        dismiss()
                    }
                }
            }
            .task(id: initialSpecialist.id) {
                await loadSpecialistDetail()
            }
            .onDisappear {
                streamTask?.cancel()
                streamTask = nil
                dictationController.stopRecording()
            }
            .sheet(item: dirtyConflictBinding) { wrapper in
                WorktreeDirtyConflictSheet(
                    conflict: wrapper.conflict,
                    store: store,
                    isForcing: isClosingSession,
                    onCancel: {
                        dirtyConflict = nil
                    },
                    onForceClose: {
                        Task { await requestCloseSession(force: true) }
                    }
                )
            }
        }
    }

    private struct DirtyConflictWrapper: Identifiable {
        let id = UUID()
        let conflict: WorktreeDirtyConflict
    }

    private var dirtyConflictBinding: Binding<DirtyConflictWrapper?> {
        Binding(
            get: { dirtyConflict.map { DirtyConflictWrapper(conflict: $0) } },
            set: { newValue in
                if newValue == nil {
                    dirtyConflict = nil
                }
            }
        )
    }

    // MARK: - Header & Memory Preview

    private var specialistHeaderCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 6) {
                StatusPill(
                    specialist.scope == "project"
                        ? store.tx("项目常驻", "Project")
                        : store.tx("全局常驻", "Global"),
                    color: LooperTheme.accent
                )
                StatusPill(
                    specialist.isReviewer
                        ? store.tx("同行质询者", "Peer Critic")
                        : store.tx("专岗执行", "Specialist"),
                    color: specialist.isReviewer ? Color.indigo : LooperTheme.info
                )
                if let version = detail?.memory?.version ?? specialist.memoryVersion {
                    StatusPill(
                        store.tx("记忆 v\(version)", "Memory v\(version)"),
                        color: LooperTheme.success
                    )
                }
                Spacer()
                if isLoadingDetail {
                    ProgressView().controlSize(.mini)
                }
            }

            if !specialist.charter.isEmpty {
                Text(specialist.charter)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(3)
            }

            let hasMemory = !(detail?.memory?.renderedMarkdown.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ?? true)
            if hasMemory || !specialist.ownedPaths.isEmpty {
                DisclosureGroup(
                    store.tx("模块记忆与归属路径", "Module Memory & Owned Paths"),
                    isExpanded: $isMemoryExpanded
                ) {
                    VStack(alignment: .leading, spacing: 8) {
                        if !specialist.ownedPaths.isEmpty {
                            VStack(alignment: .leading, spacing: 2) {
                                Text(store.tx("归属路径", "Owned Paths"))
                                    .font(.caption2.weight(.semibold))
                                    .foregroundStyle(.secondary)
                                Text(specialist.ownedPaths.joined(separator: ", "))
                                    .font(.caption2.monospaced())
                                    .foregroundStyle(.primary)
                                    .textSelection(.enabled)
                            }
                        }
                        if let md = detail?.memory?.renderedMarkdown,
                           !md.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                            MarkdownMessageContent(markdown: md, store: store)
                        }
                    }
                    .padding(.top, 6)
                }
                .font(.caption.weight(.semibold))
                .foregroundStyle(.secondary)
            }
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            LooperTheme.secondaryBackground,
            in: RoundedRectangle(cornerRadius: 14, style: .continuous)
        )
    }

    // MARK: - Turn Bubbles

    private func turnBubble(_ turn: ChatTurnItem) -> some View {
        let isUser = turn.role == .user
        return VStack(alignment: isUser ? .trailing : .leading, spacing: 6) {
            if !isUser && !turn.thinkingText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                let isExpanded = Binding<Bool>(
                    get: { expandedThinkingTurnIds.contains(turn.id) },
                    set: { open in
                        if open {
                            expandedThinkingTurnIds.insert(turn.id)
                        } else {
                            expandedThinkingTurnIds.remove(turn.id)
                        }
                    }
                )
                DisclosureGroup(
                    turn.isStreaming
                        ? store.tx("思考中…（\(turn.thinkingText.count) 字）", "Thinking… (\(turn.thinkingText.count) chars)")
                        : store.tx("思考过程（\(turn.thinkingText.count) 字）", "Thought process (\(turn.thinkingText.count) chars)"),
                    isExpanded: isExpanded
                ) {
                    Text(turn.thinkingText)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.top, 4)
                }
                .font(.caption2.weight(.medium))
                .foregroundStyle(.secondary)
                .padding(10)
                .background(
                    LooperTheme.secondaryBackground,
                    in: RoundedRectangle(cornerRadius: 10, style: .continuous)
                )
            }

            if !isUser && !turn.toolActivities.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 6) {
                        ForEach(turn.toolActivities) { tool in
                            HStack(spacing: 4) {
                                if tool.isRunning {
                                    ProgressView().controlSize(.mini)
                                } else if tool.isError {
                                    Image(systemName: "xmark.circle.fill")
                                        .font(.caption2)
                                        .foregroundStyle(LooperTheme.danger)
                                } else {
                                    Image(systemName: "checkmark.circle.fill")
                                        .font(.caption2)
                                        .foregroundStyle(LooperTheme.success)
                                }
                                Text(tool.label)
                                    .font(.caption2.monospaced().weight(.medium))
                                    .lineLimit(1)
                            }
                            .padding(.horizontal, 8)
                            .padding(.vertical, 4)
                            .background(LooperTheme.secondaryBackground, in: Capsule())
                        }
                    }
                }
            }

            HStack {
                if isUser { Spacer(minLength: 40) }
                VStack(alignment: .leading, spacing: 4) {
                    if let phase = turn.phaseLabel, turn.isStreaming, !phase.isEmpty {
                        HStack(spacing: 6) {
                            ProgressView().controlSize(.mini)
                            Text(phase)
                                .font(.caption2)
                                .foregroundStyle(.secondary)
                        }
                    }
                    if turn.content.isEmpty && turn.isStreaming {
                        Text(store.tx("等待专岗回复…", "Waiting for specialist…"))
                            .font(.subheadline)
                            .foregroundStyle(.secondary)
                    } else if isUser {
                        Text(turn.content)
                            .font(.subheadline)
                            .foregroundStyle(.white)
                            .textSelection(.enabled)
                    } else {
                        MarkdownMessageContent(markdown: turn.content, store: store)
                    }
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 10)
                .background(
                    isUser ? LooperTheme.accent : LooperTheme.secondaryBackground,
                    in: RoundedRectangle(cornerRadius: 14, style: .continuous)
                )
                if !isUser { Spacer(minLength: 24) }
            }
        }
        .frame(maxWidth: .infinity, alignment: isUser ? .trailing : .leading)
    }

    // MARK: - Composer

    private var composerBar: some View {
        VStack(spacing: 6) {
            Divider()
            if isReadOnly {
                Label(
                    store.tx("只读配对设备，已禁用直连发送。", "Read-only device pairing. Direct chat is disabled."),
                    systemImage: "lock.fill"
                )
                .font(.caption)
                .foregroundStyle(LooperTheme.warning)
                .padding(.horizontal, 16)
                .padding(.bottom, 10)
            } else {
                VoiceDictationStatusStrip(controller: dictationController)
                HStack(spacing: 8) {
                    Picker(store.tx("投递模式", "Delivery"), selection: $deliveryMode) {
                        Text(store.tx("柔顺转向", "Steer")).tag(ChatDeliveryMode.steer)
                        Text(store.tx("排队", "Queue")).tag(ChatDeliveryMode.queue)
                    }
                    .pickerStyle(.segmented)
                    .frame(maxWidth: 165)

                    Spacer()
                    if let dispatchId = activeDispatchId {
                        Text(String(dispatchId.prefix(12)))
                            .font(.caption2.monospaced())
                            .foregroundStyle(.tertiary)
                    }
                }
                .padding(.horizontal, 12)

                HStack(alignment: .bottom, spacing: 8) {
                    TextField(
                        store.tx(
                            "向 \(specialist.displayName) 发送指令…",
                            "Message \(specialist.displayName)…"
                        ),
                        text: $draft,
                        axis: .vertical
                    )
                    .lineLimit(1 ... 4)
                    .textFieldStyle(.plain)
                    .padding(.horizontal, 12)
                    .padding(.vertical, 8)
                    .background(
                        LooperTheme.secondaryBackground,
                        in: RoundedRectangle(cornerRadius: 16, style: .continuous)
                    )
                    .focused($isComposerFocused)
                    .disabled(isSending)

                    VoiceDictationPill(
                        controller: dictationController,
                        text: $draft,
                        isDisabled: isSending
                    )

                    Button {
                        sendDraft()
                    } label: {
                        Image(systemName: "arrow.up.circle.fill")
                            .font(.title2)
                            .foregroundStyle(canSend ? LooperTheme.accent : Color.secondary.opacity(0.4))
                    }
                    .disabled(!canSend)
                    .accessibilityLabel(store.tx("发送给专岗", "Send to specialist"))
                }
                .padding(.horizontal, 12)
                .padding(.bottom, 10)
            }
        }
        .background(LooperTheme.background)
    }

    private func inlineBanner(
        text: String,
        color: Color,
        icon: String,
        onDismiss: @escaping () -> Void
    ) -> some View {
        HStack(spacing: 8) {
            Image(systemName: icon)
                .foregroundStyle(color)
            Text(text)
                .font(.caption)
                .foregroundStyle(.primary)
                .frame(maxWidth: .infinity, alignment: .leading)
            Button(action: onDismiss) {
                Image(systemName: "xmark")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
            }
            .buttonStyle(.plain)
        }
        .padding(10)
        .background(color.opacity(0.12), in: RoundedRectangle(cornerRadius: 10, style: .continuous))
    }

    // MARK: - Actions

    private func loadSpecialistDetail(
        preserveError: Bool = false,
        preservingUnconfirmedTurns: [ChatTurnItem] = []
    ) async {
        isLoadingDetail = true
        if !preserveError {
            errorMessage = nil
        }
        defer { isLoadingDetail = false }
        do {
            let loaded = try await store.getSpecialist(specialistId: initialSpecialist.id, revisionsLimit: 10)
            detail = loaded
            if let sessionId = loaded.activeDirectChatSessionId ?? initialSpecialist.activeDirectChatSessionId,
               !sessionId.isEmpty {
                let history = try? await store.fetchDirectChatHistory(sessionId: sessionId, limit: 40)
                if let msgs = history?.messages, !msgs.isEmpty {
                    var loadedTurns = msgs.map { msg in
                        let role: ChatRole = (msg.role == "user" || msg.role == "operator") ? .user : .assistant
                        return ChatTurnItem(id: msg.messageId, role: role, content: msg.content)
                    }
                    if !preservingUnconfirmedTurns.isEmpty {
                        let lastAssistantContent = loadedTurns.last(where: { $0.role == .assistant })?.content
                            .trimmingCharacters(in: .whitespacesAndNewlines)
                        let unconfirmedAssistant = preservingUnconfirmedTurns.last(where: { $0.role == .assistant })
                        let expectedContent = unconfirmedAssistant?.content.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                        let historyAlreadyHasReply = !expectedContent.isEmpty && lastAssistantContent == expectedContent
                        if !historyAlreadyHasReply {
                            for pendingTurn in preservingUnconfirmedTurns {
                                if !loadedTurns.contains(where: { $0.id == pendingTurn.id }) {
                                    loadedTurns.append(pendingTurn)
                                }
                            }
                        }
                    }
                    turns = loadedTurns
                }
            }
        } catch {
            if !preserveError {
                errorMessage = error.localizedDescription
            }
        }
    }

    private func sendDraft() {
        dictationController.stopRecording()
        let text = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty, !isReadOnly, !isSending else { return }

        draft = ""
        isComposerFocused = false
        errorMessage = nil
        noticeMessage = nil
        isSending = true
        LooperHaptics.impactLight()

        let userTurn = ChatTurnItem(role: .user, content: text)
        let assistantId = UUID().uuidString
        let assistantTurn = ChatTurnItem(
            id: assistantId,
            role: .assistant,
            content: "",
            isStreaming: true,
            phaseLabel: store.tx("正在连线专岗…", "Connecting to specialist…")
        )
        turns.append(userTurn)
        turns.append(assistantTurn)

        streamTask?.cancel()
        streamTask = Task {
            defer { isSending = false }
            do {
                let sent = try await store.sendOperatorChat(
                    text: text,
                    target: .specialist(
                        specialistId: specialist.id,
                        projectId: specialist.projectId
                    ),
                    sessionId: activeSessionId,
                    delivery: deliveryMode
                )

                var receivedTerminalEvent = false
                var terminalOutcome: String?
                var incompleteReason: String?
                let stream = store.streamDirectChatReply(correlationId: sent.correlationId)
                for try await event in stream {
                    switch event {
                    case .final(_, let outcome):
                        receivedTerminalEvent = true
                        terminalOutcome = outcome
                    case .incompleteStream(let reason):
                        incompleteReason = reason
                    default:
                        break
                    }
                    applyStreamEvent(event, toAssistantId: assistantId)
                }
                finalizeAssistantTurn(id: assistantId)

                let finalLocalAssistant = turns.first(where: { $0.id == assistantId })
                let preservedTurns = [userTurn, finalLocalAssistant].compactMap { $0 }

                if !receivedTerminalEvent || incompleteReason != nil {
                    if let currentAssistant = finalLocalAssistant,
                       currentAssistant.content.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                        draft = text
                    }
                    errorMessage = store.tx(
                        "回复流在完成前意外中断，当前内容可能不完整，请刷新历史或重试。",
                        "Reply stream ended unexpectedly before completion. Content may be incomplete; refresh history or retry."
                    )
                    LooperHaptics.error()
                    await loadSpecialistDetail(preserveError: true, preservingUnconfirmedTurns: preservedTurns)
                    await store.refreshSpecialists()
                } else if ManagerReplyEvent.isUnsavedOutcome(terminalOutcome) {
                    errorMessage = store.tx(
                        "回复已生成，但服务端未能保存到历史记录，重新打开后可能丢失，请复制保存或重试。",
                        "Reply generated, but the server could not save it to history. Copy it or retry."
                    )
                    LooperHaptics.warning()
                    await loadSpecialistDetail(preserveError: true, preservingUnconfirmedTurns: preservedTurns)
                    await store.refreshSpecialists()
                } else if ManagerReplyEvent.isFailureOutcome(terminalOutcome) {
                    errorMessage = store.tx(
                        "专岗执行未能正常完成，请检查回复后重试。",
                        "Specialist turn ended with an error. Review the response and retry."
                    )
                    LooperHaptics.error()
                    await loadSpecialistDetail(preserveError: true, preservingUnconfirmedTurns: preservedTurns)
                    await store.refreshSpecialists()
                } else {
                    await loadSpecialistDetail(preservingUnconfirmedTurns: preservedTurns)
                    await store.refreshSpecialists()
                }
            } catch is CancellationError {
                finalizeAssistantTurn(id: assistantId)
            } catch {
                finalizeAssistantTurn(id: assistantId)
                errorMessage = error.localizedDescription
                LooperHaptics.error()
            }
        }
    }

    private func applyStreamEvent(_ event: ManagerReplyEvent, toAssistantId id: String) {
        guard let idx = turns.firstIndex(where: { $0.id == id }) else { return }
        switch event {
        case .turnStarted(let canStop, _):
            turns[idx].canStop = canStop
        case .phase(let label, _, let tool):
            turns[idx].phaseLabel = label
            turns[idx].activeTool = tool
        case .thinking(let delta):
            turns[idx].thinkingText.append(delta)
            if turns[idx].thinkingText.count > 32_000 {
                turns[idx].thinkingText = "…\n" + String(turns[idx].thinkingText.suffix(31_998))
            }
        case .toolStart(let toolUseId, let name, let label):
            if let existing = turns[idx].toolActivities.firstIndex(where: { $0.id == toolUseId }) {
                turns[idx].toolActivities[existing] = ChatToolActivity(
                    id: toolUseId,
                    name: name,
                    label: label,
                    isRunning: true,
                    isError: false
                )
            } else {
                turns[idx].toolActivities.append(
                    ChatToolActivity(
                        id: toolUseId,
                        name: name,
                        label: label,
                        isRunning: true,
                        isError: false
                    )
                )
            }
            turns[idx].phaseLabel = store.tx("运行工具：\(label)", "Running tool: \(label)")
        case .tool(let toolUseId, let name, let isError):
            if let toolUseId,
               let existing = turns[idx].toolActivities.firstIndex(where: { $0.id == toolUseId }) {
                let current = turns[idx].toolActivities[existing]
                turns[idx].toolActivities[existing] = ChatToolActivity(
                    id: current.id,
                    name: current.name,
                    label: current.label,
                    isRunning: false,
                    isError: isError
                )
            } else if let existing = turns[idx].toolActivities.lastIndex(where: { $0.isRunning && $0.name == name }) {
                let current = turns[idx].toolActivities[existing]
                turns[idx].toolActivities[existing] = ChatToolActivity(
                    id: current.id,
                    name: current.name,
                    label: current.label,
                    isRunning: false,
                    isError: isError
                )
            }
        case .delta(let chunk):
            turns[idx].content.append(chunk)
        case .final(let text, let outcome):
            if !text.isEmpty {
                turns[idx].content = text
            }
            turns[idx].isStreaming = false
            turns[idx].phaseLabel = ManagerReplyEvent.isUnsavedOutcome(outcome)
                ? store.tx("未保存到历史", "Not saved to history")
                : nil
            turns[idx].toolActivities = turns[idx].toolActivities.map {
                ChatToolActivity(
                    id: $0.id,
                    name: $0.name,
                    label: $0.label,
                    isRunning: false,
                    isError: $0.isError
                )
            }
            expandedThinkingTurnIds.remove(id)
            if !ManagerReplyEvent.isUnsavedOutcome(outcome) && !ManagerReplyEvent.isFailureOutcome(outcome) {
                LooperHaptics.success()
            }
        case .incompleteStream:
            turns[idx].isStreaming = false
            turns[idx].phaseLabel = store.tx("连接中断，未确认完成", "Stream interrupted before completion")
        case .resyncRequired, .heartbeat:
            break
        }
    }

    private func finalizeAssistantTurn(id: String) {
        guard let idx = turns.firstIndex(where: { $0.id == id }) else { return }
        turns[idx].isStreaming = false
        if turns[idx].phaseLabel == store.tx("正在连线专岗…", "Connecting to specialist…") {
            turns[idx].phaseLabel = nil
        }
    }

    private func requestCloseSession(force: Bool) async {
        guard let dispatchId = activeDispatchId, !isReadOnly else { return }
        isClosingSession = true
        errorMessage = nil
        noticeMessage = nil
        defer { isClosingSession = false }
        do {
            let res = try await store.closeSpecialistDirectChat(dispatchId: dispatchId, force: force)
            dirtyConflict = nil
            LooperHaptics.success()
            noticeMessage = res.worktreeRemoved
                ? store.tx("已关闭直聊会话并清理工作区。", "Direct chat closed and worktree cleaned.")
                : store.tx("已关闭直聊会话。", "Direct chat session closed.")
            await loadSpecialistDetail()
            await store.refreshSpecialists()
        } catch let apiError as LooperAPIError {
            if case .worktreeDirty(let conflict) = apiError {
                dirtyConflict = conflict
                LooperHaptics.warning()
            } else {
                errorMessage = apiError.localizedDescription
                LooperHaptics.error()
            }
        } catch {
            errorMessage = error.localizedDescription
            LooperHaptics.error()
        }
    }
}

/// Explicit confirmation sheet shown on HTTP 409 `worktree_dirty`.
private struct WorktreeDirtyConflictSheet: View {
    let conflict: WorktreeDirtyConflict
    @Bindable var store: LooperStore
    let isForcing: Bool
    let onCancel: () -> Void
    let onForceClose: () -> Void

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    HStack(alignment: .top, spacing: 10) {
                        Image(systemName: "exclamationmark.triangle.fill")
                            .font(.title3)
                            .foregroundStyle(LooperTheme.warning)
                        VStack(alignment: .leading, spacing: 4) {
                            Text(store.tx("检测到未提交改动或未合入提交", "Uncommitted Changes or Unmerged Commits"))
                                .font(.headline)
                            Text(
                                store.tx(
                                    "直接关闭会丢弃该直聊 worktree 内的本地改动。请确认是否强制关闭并清理。",
                                    "Closing this session will discard local changes in its direct-chat worktree. Confirm only if you want to force-close and remove it."
                                )
                            )
                            .font(.caption)
                            .foregroundStyle(.secondary)
                        }
                    }
                    .padding(12)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(LooperTheme.warning.opacity(0.12), in: RoundedRectangle(cornerRadius: 12, style: .continuous))

                    if !conflict.branch.isEmpty {
                        LabeledContent(store.tx("分支", "Branch")) {
                            Text(conflict.branch)
                                .font(.caption.monospaced())
                                .textSelection(.enabled)
                        }
                        .padding(12)
                        .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 10))
                    }

                    if !conflict.worktreePath.isEmpty {
                        VStack(alignment: .leading, spacing: 4) {
                            Text(store.tx("Worktree 路径", "Worktree Path"))
                                .font(.caption2.weight(.semibold))
                                .foregroundStyle(.secondary)
                            Text(conflict.worktreePath)
                                .font(.caption2.monospaced())
                                .textSelection(.enabled)
                        }
                        .padding(12)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 10))
                    }

                    if !conflict.dirtyFiles.isEmpty {
                        VStack(alignment: .leading, spacing: 6) {
                            Text(store.tx("未提交文件 (\(conflict.dirtyFiles.count))", "Dirty Files (\(conflict.dirtyFiles.count))"))
                                .font(.caption.weight(.semibold))
                                .foregroundStyle(.secondary)
                            ForEach(conflict.dirtyFiles.prefix(20), id: \.self) { file in
                                Text(file)
                                    .font(.caption2.monospaced())
                                    .foregroundStyle(LooperTheme.danger)
                            }
                        }
                        .padding(12)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 10))
                    }

                    if !conflict.unmergedCommits.isEmpty {
                        VStack(alignment: .leading, spacing: 6) {
                            Text(store.tx("未合入提交 (\(conflict.unmergedCommits.count))", "Unmerged Commits (\(conflict.unmergedCommits.count))"))
                                .font(.caption.weight(.semibold))
                                .foregroundStyle(.secondary)
                            ForEach(conflict.unmergedCommits.prefix(15), id: \.self) { commit in
                                Text(commit)
                                    .font(.caption2.monospaced())
                                    .foregroundStyle(LooperTheme.warning)
                            }
                        }
                        .padding(12)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 10))
                    }

                    VStack(spacing: 8) {
                        Button(role: .destructive) {
                            onForceClose()
                        } label: {
                            if isForcing {
                                ProgressView()
                                    .frame(maxWidth: .infinity)
                            } else {
                                Label(
                                    store.tx("确认强制关闭并丢弃改动", "Force Close & Discard Changes"),
                                    systemImage: "trash.fill"
                                )
                                .frame(maxWidth: .infinity)
                            }
                        }
                        .buttonStyle(.borderedProminent)
                        .tint(LooperTheme.danger)
                        .disabled(isForcing)

                        Button(store.tx("保留工作区并取消", "Keep Worktree & Cancel")) {
                            onCancel()
                        }
                        .buttonStyle(.bordered)
                        .frame(maxWidth: .infinity)
                        .disabled(isForcing)
                    }
                    .padding(.top, 4)
                }
                .padding(16)
            }
            .navigationTitle(store.tx("工作区有未保存改动", "Worktree Has Unsaved Changes"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button(store.tx("取消", "Cancel"), action: onCancel)
                }
            }
        }
        .presentationDetents([.medium, .large])
    }
}
