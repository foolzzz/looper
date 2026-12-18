import LooperKit
import PhotosUI
import SwiftUI
import UniformTypeIdentifiers
#if canImport(UIKit)
import UIKit
#endif

/// Primary Tab 1: Unified Manager streaming chat with Markdown, code block copy,
/// stop-turn control, and photo/file attachments.
struct ManagerChatView: View {
    @Bindable var store: LooperStore

    @State private var draftText: String = ""
    @State private var stagedAttachments: [ChatAttachmentUpload] = []
    @State private var selectedPhotoItem: PhotosPickerItem?
    @State private var isShowingFileImporter: Bool = false
    @State private var isShowingSessionSwitcher: Bool = false
    @State private var isSteerModeActive: Bool = false
    @State private var forkStatusNotice: String?
    @State private var attachmentError: String?
    @State private var dictationController = SpeechDictationController()
    @FocusState private var isComposerFocused: Bool

    var body: some View {
        NavigationStack {
            VStack(spacing: 0) {
                if store.activeServer == nil {
                    UnpairedPromptView(store: store) {
                        store.selectedTab = .servers
                    }
                } else {
                    if let errorMessage = store.lastErrorMessage, !errorMessage.isEmpty {
                        HStack(spacing: 8) {
                            Image(systemName: "exclamationmark.triangle.fill")
                                .foregroundStyle(LooperTheme.danger)
                            Text(errorMessage)
                                .font(.footnote)
                                .foregroundStyle(LooperTheme.danger)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .lineLimit(3)
                            Button {
                                store.lastErrorMessage = nil
                            } label: {
                                Image(systemName: "xmark.circle.fill")
                                    .foregroundStyle(.secondary)
                            }
                            .buttonStyle(.plain)
                            .accessibilityLabel(store.tx("关闭错误提示", "Dismiss error"))
                        }
                        .padding(.horizontal, 14)
                        .padding(.vertical, 8)
                        .background(LooperTheme.danger.opacity(0.1))
                    }
                    if let forkStatusNotice {
                        HStack(spacing: 8) {
                            Image(systemName: "arrow.triangle.branch")
                                .foregroundStyle(LooperTheme.accent)
                            Text(forkStatusNotice)
                                .font(.caption)
                                .foregroundStyle(.primary)
                                .frame(maxWidth: .infinity, alignment: .leading)
                            Button {
                                self.forkStatusNotice = nil
                            } label: {
                                Image(systemName: "xmark.circle.fill")
                                    .foregroundStyle(.secondary)
                            }
                            .buttonStyle(.plain)
                        }
                        .padding(.horizontal, 14)
                        .padding(.vertical, 6)
                        .background(LooperTheme.accent.opacity(0.1))
                    }
                    if !store.isCurrentTargetFrontDeskSecretary {
                        directEmployeeReturnBanner
                    }
                    chatTranscript
                    composerBar
                }
            }
            .background(LooperTheme.background)
            .navigationTitle(store.activeServer?.name ?? "Looper")
            .navigationBarTitleDisplayMode(.inline)
            .task(id: "\(store.activeServerId?.uuidString ?? "none"):\(store.chatSessionId)") {
                if store.managers.isEmpty && store.activeServer != nil {
                    await store.loadManagersAndSessions()
                }
                await store.loadChatHistoryIfNeeded()
            }
            .onAppear {
                consumePendingSharedDraft()
                openSwitcherIfRequestedBySimulator()
            }
            .onChange(of: store.pendingSharedDraft) { _, _ in
                consumePendingSharedDraft()
            }
            .onChange(of: store.simulatorShouldOpenSwitcherOnAppear) { _, _ in
                openSwitcherIfRequestedBySimulator()
            }
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    if store.activeServer != nil {
                        Button {
                            LooperHaptics.impactLight()
                            isShowingSessionSwitcher = true
                            Task { await store.loadManagersAndSessions() }
                        } label: {
                            Image(systemName: "line.3.horizontal")
                        }
                        .accessibilityLabel(store.tx("切换角色或会话", "Switch Role or Session"))
                    }
                }
                ToolbarItem(placement: .principal) {
                    VStack(spacing: 2) {
                        Text(store.activeServer?.name ?? "Looper")
                            .font(.headline)
                            .lineLimit(1)
                        if store.activeServer != nil {
                            HStack(spacing: 4) {
                                Text(
                                    store.isCurrentTargetFrontDeskSecretary
                                        ? store.tx("前台秘书", "Secretary")
                                        : store.tx("后台员工", "Employee")
                                )
                                    .font(.system(size: 9, weight: .semibold))
                                    .foregroundStyle(
                                        store.isCurrentTargetFrontDeskSecretary ? LooperTheme.accent : Color.indigo
                                    )
                                    .padding(.horizontal, 5)
                                    .padding(.vertical, 1.5)
                                    .background(
                                        (store.isCurrentTargetFrontDeskSecretary ? LooperTheme.accent : Color.indigo)
                                            .opacity(0.14),
                                        in: Capsule()
                                    )
                                    .fixedSize(horizontal: true, vertical: false)

                                if !store.isCurrentTargetFrontDeskSecretary
                                    || (store.activeManagerDisplayName != store.tx("前台秘书", "Front-Desk Secretary")
                                        && store.activeManagerDisplayName != "Front-Desk Secretary") {
                                    Text(store.activeManagerDisplayName)
                                        .font(.caption2.weight(.medium))
                                        .foregroundStyle(.primary)
                                        .lineLimit(1)
                                }

                                if store.snapshot != nil {
                                    Text("· \(localizedActiveSessionTitle)")
                                        .font(.caption2)
                                        .foregroundStyle(.secondary)
                                        .lineLimit(1)
                                    Text("· \(store.localizedTransportLabel)")
                                        .font(.caption2.weight(.medium))
                                        .foregroundStyle(transportSubtitleColor)
                                        .lineLimit(1)
                                } else {
                                    Text("· \(connectionSubtitle)")
                                        .font(.caption2)
                                        .foregroundStyle(transportSubtitleColor)
                                        .lineLimit(1)
                                }
                            }
                        }
                    }
                }
                ToolbarItemGroup(placement: .topBarTrailing) {
                    if store.activeServer != nil && !store.messages.isEmpty {
                        Button {
                            LooperHaptics.impactLight()
                            Task {
                                if let forked = await store.forkCurrentSession() {
                                    LooperHaptics.success()
                                    forkStatusNotice = store.tx(
                                        "已分叉为新会话「\(forked.title)」(\(forked.copiedCount) 条消息)",
                                        "Forked to \"\(forked.title)\" (\(forked.copiedCount) messages)"
                                    )
                                }
                            }
                        } label: {
                            Image(systemName: "arrow.triangle.branch")
                        }
                        .disabled(store.activeServer?.scope.allowsWrites == false)
                        .accessibilityLabel(store.tx("分叉会话", "Fork session"))

                        Button {
                            LooperHaptics.impactLight()
                            store.startNewConversation()
                        } label: {
                            Image(systemName: "square.and.pencil")
                        }
                        .accessibilityLabel(store.tx("新建对话", "New conversation"))
                    }
                }
            }
            .sheet(isPresented: $isShowingSessionSwitcher) {
                ManagerSessionSwitcherSheet(store: store)
            }
            .fileImporter(
                isPresented: $isShowingFileImporter,
                allowedContentTypes: [.data, .text, .pdf, .image],
                allowsMultipleSelection: false
            ) { result in
                handleFileImport(result)
            }
            .onChange(of: selectedPhotoItem) { _, newItem in
                guard let newItem else { return }
                Task { await loadPhotoAttachment(newItem) }
            }
            .alert(store.tx("附件错误", "Attachment Error"), isPresented: Binding(
                get: { attachmentError != nil },
                set: { if !$0 { attachmentError = nil } }
            )) {
                Button(store.tx("好", "OK"), role: .cancel) {}
            } message: {
                Text(attachmentError ?? "")
            }
        }
    }

    private var directEmployeeReturnBanner: some View {
        HStack(spacing: 8) {
            Image(systemName: "person.badge.shield.checkmark")
                .font(.caption)
                .foregroundStyle(Color.indigo)
            Text(
                store.tx(
                    "当前直连后台数字员工「\(store.activeManagerDisplayName)」",
                    "Direct chat with \(store.activeManagerDisplayName)"
                )
            )
            .font(.caption.weight(.medium))
            .foregroundStyle(.primary)
            .lineLimit(1)
            Spacer(minLength: 6)
            Button {
                LooperHaptics.impactLight()
                Task { await store.returnToFrontDeskSecretary() }
            } label: {
                Text(store.tx("返回前台秘书", "Back to Secretary"))
                    .font(.caption.weight(.semibold))
            }
            .buttonStyle(.bordered)
            .tint(LooperTheme.accent)
            .controlSize(.mini)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 7)
        .background(Color.indigo.opacity(0.08))
        .overlay(alignment: .bottom) {
            Divider()
        }
    }

    private func openSwitcherIfRequestedBySimulator() {
        guard store.simulatorShouldOpenSwitcherOnAppear else { return }
        store.simulatorShouldOpenSwitcherOnAppear = false
        Task { await store.loadManagersAndSessions() }
        isShowingSessionSwitcher = true
    }

    private var localizedActiveSessionTitle: String {
        switch store.activeSessionTitle {
        case "Main Session":
            return store.tx("主会话", "Main")
        case "Desktop Main":
            return store.tx("桌面主会话", "Desktop Main")
        default:
            return store.activeSessionTitle
        }
    }

    private var transportSubtitleColor: Color {
        if store.connectionState.isHostOffline || store.isUsingPlaintextLAN {
            return LooperTheme.warning
        }
        return .secondary
    }

    private var connectionSubtitle: String {
        switch store.connectionState {
        case .connected: return store.tx("已连接 · \(store.activeTransportLabel)", "Connected · \(store.activeTransportLabel)")
        case .connecting: return store.tx("连接中...", "Connecting...")
        case .hostOffline: return store.tx("主机离线", "Host Offline")
        case .disconnected: return store.tx("未连接", "Not connected")
        case .reauthRequired: return store.tx("需要重新配对", "Re-pairing required")
        case .error: return store.tx("连接异常", "Connection issue")
        }
    }

    private var chatTranscript: some View {
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 14) {
                    if store.messages.isEmpty {
                        ManagerEmptyStateView(
                            isFrontDeskSecretary: store.isCurrentTargetFrontDeskSecretary,
                            managerName: store.activeManagerDisplayName,
                            managerDescription: store.activeManagerInfo?.description ?? "",
                            store: store,
                            onSelectPrompt: { prompt in
                                draftText = prompt
                                isComposerFocused = true
                            }
                        )
                        .padding(.top, 36)
                    } else {
                        ForEach(store.messages) { item in
                            ChatBubbleRow(item: item, store: store)
                                .id(item.id)
                        }
                    }
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 12)
            }
            .refreshable {
                await store.loadChatHistoryIfNeeded(force: true)
            }
            .scrollDismissesKeyboard(.interactively)
            .onChange(of: store.messages.count) { _, _ in
                if let last = store.messages.last {
                    withAnimation(.easeOut(duration: 0.2)) {
                        proxy.scrollTo(last.id, anchor: .bottom)
                    }
                }
            }
            .onChange(of: store.messages.last?.content) { _, _ in
                if let last = store.messages.last, last.isStreaming {
                    proxy.scrollTo(last.id, anchor: .bottom)
                }
            }
            .onChange(of: store.messages.last?.thinkingText) { _, _ in
                if let last = store.messages.last, last.isStreaming {
                    proxy.scrollTo(last.id, anchor: .bottom)
                }
            }
            .onChange(of: store.messages.last?.toolActivities.count) { _, _ in
                if let last = store.messages.last, last.isStreaming {
                    proxy.scrollTo(last.id, anchor: .bottom)
                }
            }
            .onChange(of: store.isSendingMessage) { wasSending, isNowSending in
                if wasSending && !isNowSending {
                    isSteerModeActive = false
                    LooperHaptics.success()
                }
            }
        }
    }

    private var composerBar: some View {
        VStack(spacing: 8) {
            Divider()

            if !stagedAttachments.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 8) {
                        ForEach(Array(stagedAttachments.enumerated()), id: \.offset) { index, attachment in
                            HStack(spacing: 6) {
                                Image(systemName: "paperclip")
                                    .font(.caption)
                                Text(attachment.filename)
                                    .font(.caption)
                                    .lineLimit(1)
                                Button {
                                    stagedAttachments.remove(at: index)
                                } label: {
                                    Image(systemName: "xmark.circle.fill")
                                        .font(.caption)
                                        .foregroundStyle(.secondary)
                                }
                            }
                            .padding(.horizontal, 10)
                            .padding(.vertical, 6)
                            .background(LooperTheme.secondaryBackground, in: Capsule())
                        }
                    }
                    .padding(.horizontal, 14)
                }
            }

            if let server = store.activeServer, !server.scope.allowsWrites {
                Label(
                    store.tx("只读配对设备，已禁用消息发送。", "Read-only device pairing. Sending messages is disabled."),
                    systemImage: "lock.fill"
                )
                    .font(.caption)
                    .foregroundStyle(LooperTheme.warning)
                    .padding(.horizontal, 16)
            }

            SpeechDictationStatusBanner(controller: dictationController)

            if store.isSendingMessage && store.activeServer?.scope.allowsWrites == true {
                HStack(spacing: 8) {
                    Button {
                        LooperHaptics.impactLight()
                        isSteerModeActive.toggle()
                        if isSteerModeActive {
                            isComposerFocused = true
                        }
                    } label: {
                        Label(
                            isSteerModeActive
                                ? store.tx("中段纠偏 · 开启", "Steer · On")
                                : store.tx("中段纠偏", "Steer"),
                            systemImage: isSteerModeActive ? "bolt.circle.fill" : "bolt.circle"
                        )
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(isSteerModeActive ? .white : LooperTheme.warning)
                        .padding(.horizontal, 12)
                        .padding(.vertical, 6)
                        .background(
                            isSteerModeActive ? LooperTheme.warning : LooperTheme.warning.opacity(0.14),
                            in: Capsule()
                        )
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel(store.tx("切换中段纠偏", "Toggle mid-turn steer"))

                    Text(
                        isSteerModeActive
                            ? store.tx("发送后将立即注入当前推理轮次", "Sent text injects into the active turn immediately")
                            : store.tx("开启后可在流式输出中途发送纠偏指令", "Enable to steer the active streaming response")
                    )
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                    Spacer()
                }
                .padding(.horizontal, 14)
            }

            HStack(alignment: .bottom, spacing: 10) {
                let photoLibraryLabel = store.tx("相册图片", "Photo Library")
                Menu {
                    PhotosPicker(selection: $selectedPhotoItem, matching: .images) {
                        Label(photoLibraryLabel, systemImage: "photo")
                    }
                    Button {
                        isShowingFileImporter = true
                    } label: {
                        Label(store.tx("选择文件", "Choose File"), systemImage: "doc")
                    }
                } label: {
                    Image(systemName: "plus.circle.fill")
                        .font(.title2)
                        .foregroundStyle(.secondary)
                }
                .disabled(store.isSendingMessage || store.activeServer?.scope.allowsWrites == false)

                TextField(
                    isSteerModeActive
                        ? store.tx("输入中段纠偏指令...", "Enter mid-turn steer...")
                        : (store.isCurrentTargetFrontDeskSecretary
                            ? store.tx("给前台秘书发消息...", "Ask Front-Desk Secretary...")
                            : store.tx("发消息给 \(store.activeManagerDisplayName)...", "Message \(store.activeManagerDisplayName)...")),
                    text: $draftText,
                    axis: .vertical
                )
                    .lineLimit(1 ... 6)
                    .textFieldStyle(.plain)
                    .padding(.horizontal, 12)
                    .padding(.vertical, 8)
                    .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 18, style: .continuous))
                    .focused($isComposerFocused)

                SpeechDictationButton(
                    controller: dictationController,
                    text: $draftText,
                    isDisabled: store.activeServer?.scope.allowsWrites == false
                )

                if store.isSendingMessage {
                    if isSteerModeActive && canSend {
                        Button {
                            sendSteerDraft()
                        } label: {
                            Image(systemName: "bolt.circle.fill")
                                .font(.title2)
                                .foregroundStyle(LooperTheme.warning)
                        }
                        .accessibilityLabel(store.tx("发送纠偏指令", "Send steer message"))
                    }

                    Button {
                        LooperHaptics.impactMedium()
                        Task { await store.stopCurrentTurn() }
                    } label: {
                        Image(systemName: "stop.circle.fill")
                            .font(.title2)
                            .foregroundStyle(
                                store.canStopActiveTurn ? LooperTheme.danger : Color.secondary.opacity(0.4)
                            )
                    }
                    .disabled(!store.canStopActiveTurn)
                    .accessibilityLabel(store.tx("停止回复", "Stop reply"))
                } else {
                    Button {
                        sendDraft()
                    } label: {
                        Image(systemName: "arrow.up.circle.fill")
                            .font(.title2)
                            .foregroundStyle(canSend ? LooperTheme.accent : Color.secondary.opacity(0.4))
                    }
                    .disabled(!canSend)
                    .accessibilityLabel(store.tx("发送消息", "Send message"))
                }
            }
            .padding(.horizontal, 12)
            .padding(.bottom, 10)
        }
        .background(LooperTheme.background)
    }

    private var canSend: Bool {
        guard store.activeServer?.scope.allowsWrites == true else { return false }
        return !draftText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    private func sendDraft() {
        dictationController.cancel()
        let text = draftText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return }
        let attachments = stagedAttachments
        draftText = ""
        stagedAttachments = []
        isComposerFocused = false
        LooperHaptics.impactLight()
        Task {
            await store.sendMessage(text: text, attachments: attachments)
        }
    }

    private func sendSteerDraft() {
        dictationController.cancel()
        let text = draftText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return }
        draftText = ""
        isComposerFocused = false
        LooperHaptics.impactMedium()
        Task {
            await store.steerCurrentTurn(text: text)
        }
    }

    private func consumePendingSharedDraft() {
        guard let shared = store.pendingSharedDraft?.trimmingCharacters(in: .whitespacesAndNewlines),
              !shared.isEmpty else {
            return
        }
        if draftText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            draftText = shared
        } else {
            draftText += "\n\(shared)"
        }
        store.pendingSharedDraft = nil
        isComposerFocused = true
    }

    private func loadPhotoAttachment(_ item: PhotosPickerItem) async {
        defer { selectedPhotoItem = nil }
        do {
            guard let rawData = try await item.loadTransferable(type: Data.self) else {
                attachmentError = store.tx("无法读取所选图片。", "Unable to load the selected photo.")
                return
            }
            let payloadData: Data
            #if canImport(UIKit)
            guard let image = UIImage(data: rawData),
                  let jpegData = image.jpegData(compressionQuality: 0.85) else {
                attachmentError = store.tx("所选图片无法转换为 JPEG。", "Selected photo could not be converted to JPEG.")
                return
            }
            payloadData = jpegData
            #else
            payloadData = rawData
            #endif
            let name = "photo-\(Int(Date().timeIntervalSince1970)).jpg"
            appendValidatedAttachment(filename: name, data: payloadData)
        } catch {
            attachmentError = error.localizedDescription
        }
    }

    private func handleFileImport(_ result: Result<[URL], any Error>) {
        switch result {
        case .failure(let error):
            attachmentError = error.localizedDescription
        case .success(let urls):
            guard let url = urls.first else { return }
            let accessed = url.startAccessingSecurityScopedResource()
            defer {
                if accessed { url.stopAccessingSecurityScopedResource() }
            }
            do {
                let data = try Data(contentsOf: url)
                appendValidatedAttachment(filename: url.lastPathComponent, data: data)
            } catch {
                attachmentError = error.localizedDescription
            }
        }
    }

    private func appendValidatedAttachment(filename: String, data: Data) {
        if stagedAttachments.count >= ChatAttachmentUpload.maxAttachmentsPerMessage {
            attachmentError = store.tx(
                "每条消息最多附加 \(ChatAttachmentUpload.maxAttachmentsPerMessage) 个文件。",
                "You can attach at most \(ChatAttachmentUpload.maxAttachmentsPerMessage) files per message."
            )
            return
        }
        let existingBytes = stagedAttachments.reduce(0) { $0 + $1.decodedByteCount }
        if existingBytes + data.count > ChatAttachmentUpload.maxTotalBytes {
            attachmentError = store.tx("附件总大小不能超过 6 MB。", "Total attachment size cannot exceed 6 MB.")
            return
        }
        stagedAttachments.append(ChatAttachmentUpload(filename: filename, data: data))
    }
}

// MARK: - Subviews

private struct ChatBubbleRow: View {
    let item: ChatTurnItem
    let store: LooperStore

    @State private var isThinkingExpanded: Bool = false

    var body: some View {
        HStack {
            if item.role == .user {
                Spacer(minLength: 48)
                VStack(alignment: .trailing, spacing: 6) {
                    if !item.attachmentNames.isEmpty {
                        HStack(spacing: 4) {
                            ForEach(item.attachmentNames, id: \.self) { name in
                                Label(name, systemImage: "paperclip")
                                    .font(.caption2)
                                    .padding(.horizontal, 8)
                                    .padding(.vertical, 3)
                                    .background(LooperTheme.accent.opacity(0.18), in: Capsule())
                            }
                        }
                    }
                    Text(item.content)
                        .font(.body)
                        .foregroundStyle(.white)
                        .padding(.horizontal, 14)
                        .padding(.vertical, 10)
                        .background(LooperTheme.accent, in: RoundedRectangle(cornerRadius: 18, style: .continuous))
                }
            } else {
                VStack(alignment: .leading, spacing: 8) {
                    if let phase = item.phaseLabel, item.isStreaming {
                        HStack(spacing: 6) {
                            ProgressView()
                                .controlSize(.mini)
                            Text(phase)
                                .font(.caption)
                                .foregroundStyle(.secondary)
                            if let tool = item.activeTool, item.toolActivities.isEmpty {
                                Text("· \(tool)")
                                    .font(.caption.monospaced())
                                    .foregroundStyle(.secondary)
                            }
                        }
                    }

                    let hasVisibleThinking = !item.thinkingText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                    if hasVisibleThinking {
                        ThinkingDisclosureStrip(
                            text: item.thinkingText,
                            isStreaming: item.isStreaming && item.content.isEmpty,
                            isExpanded: $isThinkingExpanded,
                            store: store
                        )
                    }

                    if !item.toolActivities.isEmpty {
                        ToolActivityChipStrip(tools: item.toolActivities)
                    }

                    if !item.content.isEmpty {
                        if item.role == .assistant {
                            let extracted = DelegationReceiptParser.extract(from: item.content)
                            if !extracted.prose.isEmpty {
                                MarkdownMessageContent(markdown: extracted.prose, store: store)
                            }
                            if !extracted.capsules.isEmpty {
                                VStack(alignment: .leading, spacing: 8) {
                                    ForEach(extracted.capsules) { capsule in
                                        switch capsule {
                                        case .delegation(let delegation):
                                            DelegationCapsuleCard(capsule: delegation, store: store)
                                        case .task(let taskCapsule):
                                            TaskReceiptCapsuleCard(capsule: taskCapsule, store: store)
                                        }
                                    }
                                }
                            }
                        } else {
                            MarkdownMessageContent(markdown: item.content, store: store)
                        }
                    } else if item.isStreaming && !hasVisibleThinking && item.toolActivities.isEmpty {
                        Text("...")
                            .font(.body)
                            .foregroundStyle(.secondary)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.vertical, 4)
            }
        }
    }
}

/// Compact collapsible thinking strip for `answer.thinking` SSE deltas (collapsed by default).
private struct ThinkingDisclosureStrip: View {
    let text: String
    let isStreaming: Bool
    @Binding var isExpanded: Bool
    let store: LooperStore

    private var latestPreviewLine: String? {
        for rawLine in text.split(whereSeparator: \.isNewline).reversed() {
            let trimmed = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty {
                return trimmed
            }
        }
        return nil
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Button {
                LooperHaptics.impactLight()
                withAnimation(.easeInOut(duration: 0.18)) {
                    isExpanded.toggle()
                }
            } label: {
                HStack(spacing: 6) {
                    if isStreaming {
                        ProgressView()
                            .controlSize(.mini)
                    } else {
                        Image(systemName: "sparkles")
                            .font(.caption2)
                            .foregroundStyle(LooperTheme.accent)
                    }

                    Text(
                        isStreaming
                            ? store.tx("思考中…", "Thinking…")
                            : store.tx("思考过程", "Thought process")
                    )
                    .font(.caption.weight(.medium))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: true, vertical: false)

                    if !isExpanded, let preview = latestPreviewLine {
                        Text(preview)
                            .font(.caption2)
                            .foregroundStyle(.tertiary)
                            .lineLimit(1)
                            .truncationMode(.tail)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    } else {
                        Text(store.tx("\(text.count) 字", "\(text.count) chars"))
                            .font(.caption2.monospacedDigit())
                            .foregroundStyle(.tertiary)
                        Spacer(minLength: 4)
                    }

                    Image(systemName: isExpanded ? "chevron.up" : "chevron.down")
                        .font(.caption2.weight(.semibold))
                        .foregroundStyle(.tertiary)
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)

            if isExpanded {
                Divider()
                ScrollView {
                    Text(text)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .textSelection(.enabled)
                }
                .frame(maxHeight: 160)
            }
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 7)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .stroke(LooperTheme.separator.opacity(0.45), lineWidth: 0.6)
        )
        .onChange(of: isStreaming) { wasStreaming, isNowStreaming in
            if wasStreaming && !isNowStreaming && isExpanded {
                withAnimation(.easeInOut(duration: 0.18)) {
                    isExpanded = false
                }
            }
        }
    }
}

/// Compact horizontal strip of live running and completed tool badges (`agent.tool.start` -> `agent.tool`).
private struct ToolActivityChipStrip: View {
    let tools: [ChatToolActivity]

    var body: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 6) {
                ForEach(tools) { tool in
                    HStack(spacing: 5) {
                        if tool.isRunning {
                            ProgressView()
                                .controlSize(.mini)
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
                            .foregroundStyle(chipForeground(for: tool))
                            .lineLimit(1)
                    }
                    .padding(.horizontal, 8)
                    .padding(.vertical, 4)
                    .background(chipBackground(for: tool), in: Capsule())
                    .overlay(
                        Capsule()
                            .stroke(chipBorder(for: tool), lineWidth: 0.6)
                    )
                }
            }
        }
    }

    private func chipForeground(for tool: ChatToolActivity) -> Color {
        if tool.isRunning { return LooperTheme.accent }
        if tool.isError { return LooperTheme.danger }
        return .secondary
    }

    private func chipBackground(for tool: ChatToolActivity) -> Color {
        if tool.isRunning { return LooperTheme.accent.opacity(0.12) }
        if tool.isError { return LooperTheme.danger.opacity(0.12) }
        return LooperTheme.secondaryBackground
    }

    private func chipBorder(for tool: ChatToolActivity) -> Color {
        if tool.isRunning { return LooperTheme.accent.opacity(0.32) }
        if tool.isError { return LooperTheme.danger.opacity(0.32) }
        return LooperTheme.separator.opacity(0.4)
    }
}

/// Collapsed-by-default delegation receipt capsule with lazy handoff status fetch
/// (`POST /api/v1/employee_collab/list`) and one-tap jumps to the Digital Employee or Workbench task.
private struct DelegationCapsuleCard: View {
    let capsule: DelegationReceiptCapsule
    let store: LooperStore

    @State private var isExpanded: Bool = false
    @State private var isLoadingDetail: Bool = false
    @State private var fetchedDetail: EmployeeCollabRequest?
    @State private var didAttemptFetch: Bool = false
    @State private var presentedTask: TaskSummary?

    private var resolvedDetail: EmployeeCollabRequest? {
        fetchedDetail ?? store.collabRequestsById[capsule.collabId]
    }

    private func openTaskWorkspace(taskId: String) {
        LooperHaptics.impactLight()
        if let existing = store.workbenchTasks.first(where: { $0.taskId == taskId })
            ?? store.snapshot?.activeTasks.first(where: { $0.taskId == taskId }) {
            presentedTask = existing
        } else {
            presentedTask = TaskSummary(
                taskId: taskId,
                name: capsule.subject.isEmpty ? taskId : capsule.subject,
                status: "running",
                managerId: capsule.managerId,
                managerName: capsule.targetName
            )
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 6) {
                Image(systemName: "bolt.fill")
                    .font(.caption)
                    .foregroundStyle(LooperTheme.accent)

                Text(store.tx("已转交", "Delegated"))
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(.secondary)

                Button {
                    LooperHaptics.impactLight()
                    Task { await store.openBackOfficeEmployeeChat(capsule.managerId) }
                } label: {
                    HStack(spacing: 3) {
                        Text(capsule.targetName)
                            .font(.caption.weight(.semibold))
                            .lineLimit(1)
                        Image(systemName: "chevron.right")
                            .font(.system(size: 8, weight: .bold))
                    }
                    .foregroundStyle(LooperTheme.accent)
                    .padding(.horizontal, 7)
                    .padding(.vertical, 2)
                    .background(LooperTheme.accent.opacity(0.12), in: Capsule())
                }
                .buttonStyle(.plain)

                Text("#\(capsule.collabId)")
                    .font(.caption2.monospaced())
                    .foregroundStyle(.secondary)
                    .padding(.horizontal, 6)
                    .padding(.vertical, 2)
                    .background(LooperTheme.separator.opacity(0.22), in: Capsule())

                Spacer(minLength: 4)

                Button {
                    LooperHaptics.impactLight()
                    withAnimation(.easeInOut(duration: 0.2)) {
                        isExpanded.toggle()
                    }
                    if isExpanded && !didAttemptFetch && resolvedDetail == nil {
                        loadDetailLazily()
                    }
                } label: {
                    HStack(spacing: 3) {
                        Text(store.tx("详情", "Details"))
                            .font(.caption2.weight(.medium))
                        Image(systemName: isExpanded ? "chevron.up" : "chevron.down")
                            .font(.caption2.weight(.semibold))
                    }
                    .foregroundStyle(.secondary)
                }
                .buttonStyle(.plain)
            }

            if !capsule.subject.isEmpty {
                Text(capsule.subject)
                    .font(.footnote)
                    .foregroundStyle(.primary)
                    .lineLimit(isExpanded ? 6 : 2)
            }

            if let taskId = capsule.taskId, !taskId.isEmpty {
                HStack(spacing: 8) {
                    Button {
                        openTaskWorkspace(taskId: taskId)
                    } label: {
                        Label(
                            store.tx("打开任务", "Open Task"),
                            systemImage: "arrow.up.right.square"
                        )
                        .font(.caption.weight(.semibold))
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(LooperTheme.accent)
                    .controlSize(.small)

                    Text("#\(shortTaskId(taskId))")
                        .font(.caption2.monospaced())
                        .foregroundStyle(.secondary)
                        .lineLimit(1)

                    Spacer(minLength: 0)
                }
            }

            if isExpanded {
                Divider()

                if isLoadingDetail && resolvedDetail == nil {
                    HStack(spacing: 8) {
                        ProgressView()
                            .controlSize(.mini)
                        Text(store.tx("正在获取协作单状态...", "Loading handoff status..."))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                } else if let detail = resolvedDetail {
                    VStack(alignment: .leading, spacing: 8) {
                        HStack(spacing: 6) {
                            StatusPill(
                                localizedCollabState(detail.state),
                                color: colorForCollabState(detail.state)
                            )
                            Spacer()
                            Button {
                                loadDetailLazily()
                            } label: {
                                Image(systemName: "arrow.clockwise")
                                    .font(.caption2)
                                    .foregroundStyle(.secondary)
                            }
                            .buttonStyle(.plain)
                            .disabled(isLoadingDetail)
                            .accessibilityLabel(store.tx("刷新协作单", "Refresh handoff"))
                        }

                        let trimmedResponse = detail.responseText.trimmingCharacters(in: .whitespacesAndNewlines)
                        if !trimmedResponse.isEmpty {
                            Text(trimmedResponse)
                                .font(.caption)
                                .foregroundStyle(.secondary)
                                .textSelection(.enabled)
                                .lineLimit(6)
                                .padding(8)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .background(LooperTheme.background, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                        }

                        if !detail.taskIds.isEmpty {
                            ScrollView(.horizontal, showsIndicators: false) {
                                HStack(spacing: 6) {
                                    ForEach(detail.taskIds, id: \.self) { taskId in
                                        Button {
                                            LooperHaptics.impactLight()
                                            store.jumpToWorkbenchTask(taskId)
                                        } label: {
                                            Label(
                                                "\(store.tx("查看任务", "Open Task")) \(shortTaskId(taskId))",
                                                systemImage: "hammer.fill"
                                            )
                                            .font(.caption2.weight(.semibold))
                                        }
                                        .buttonStyle(.bordered)
                                        .controlSize(.mini)
                                    }
                                }
                            }
                        }

                        openEmployeeChatButton
                    }
                } else {
                    VStack(alignment: .leading, spacing: 8) {
                        Text(
                            store.tx(
                                "暂未获取到协作单实时状态，可直接进入该数字员工会话查看。",
                                "Live handoff details are unavailable. Open the Digital Employee thread directly."
                            )
                        )
                        .font(.caption)
                        .foregroundStyle(.secondary)

                        openEmployeeChatButton
                    }
                }
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 12, style: .continuous)
                .stroke(LooperTheme.accent.opacity(0.25), lineWidth: 0.8)
        )
        .sheet(item: $presentedTask) { task in
            TaskWorkspaceDetailView(task: task, store: store)
        }
    }

    private var openEmployeeChatButton: some View {
        Button {
            LooperHaptics.impactLight()
            Task { await store.openBackOfficeEmployeeChat(capsule.managerId) }
        } label: {
            Label(
                store.tx("直达员工会话", "Open Employee Chat"),
                systemImage: "bubble.left.and.bubble.right.fill"
            )
            .font(.caption.weight(.semibold))
        }
        .buttonStyle(.borderedProminent)
        .tint(Color.indigo)
        .controlSize(.small)
    }

    private func loadDetailLazily() {
        didAttemptFetch = true
        isLoadingDetail = true
        Task {
            defer { isLoadingDetail = false }
            if let loaded = await store.loadCollabRequestDetail(
                collabId: capsule.collabId,
                managerId: capsule.managerId
            ) {
                fetchedDetail = loaded
            }
        }
    }

    private func shortTaskId(_ taskId: String) -> String {
        if taskId.count <= 10 { return taskId }
        return String(taskId.prefix(10))
    }

    private func localizedCollabState(_ state: String) -> String {
        switch state.lowercased() {
        case "open": return store.tx("待接单", "Open")
        case "accepted": return store.tx("处理中", "Accepted")
        case "answered": return store.tx("已回复", "Answered")
        case "rejected": return store.tx("已拒绝", "Rejected")
        default: return state
        }
    }

    private func colorForCollabState(_ state: String) -> Color {
        switch state.lowercased() {
        case "open": return LooperTheme.warning
        case "accepted": return LooperTheme.info
        case "answered": return LooperTheme.success
        case "rejected": return LooperTheme.danger
        default: return .secondary
        }
    }
}

/// Compact capsule card for machine-generated task creation receipts in assistant messages.
private struct TaskReceiptCapsuleCard: View {
    let capsule: TaskReceiptCapsule
    let store: LooperStore

    @State private var isDetailsExpanded: Bool = false

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 6) {
                Image(systemName: "sparkles")
                    .font(.caption)
                    .foregroundStyle(LooperTheme.accent)

                StatusPill(
                    capsule.started
                        ? store.tx("任务已启动", "Task Started")
                        : store.tx("任务草稿", "Task Draft"),
                    color: capsule.started ? LooperTheme.success : LooperTheme.info
                )

                if let project = capsule.project, !project.isEmpty {
                    Label(project, systemImage: "folder")
                        .font(.caption2.weight(.medium))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }

                Spacer(minLength: 4)
            }

            if !capsule.title.isEmpty {
                Text(capsule.title)
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(.primary)
            }

            if let startQuestion = capsule.startQuestion, !startQuestion.isEmpty {
                Text(startQuestion)
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }

            if !capsule.details.isEmpty {
                DisclosureGroup(
                    store.tx("配置与详情 (\(capsule.details.count))", "Details (\(capsule.details.count))"),
                    isExpanded: $isDetailsExpanded
                ) {
                    VStack(alignment: .leading, spacing: 5) {
                        ForEach(Array(capsule.details.enumerated()), id: \.offset) { _, detail in
                            if detail.label.isEmpty {
                                Text(detail.value)
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                            } else {
                                HStack(alignment: .top, spacing: 6) {
                                    Text(detail.label)
                                        .font(.caption.weight(.medium))
                                        .foregroundStyle(.secondary)
                                    Text(detail.value)
                                        .font(.caption)
                                        .foregroundStyle(.primary)
                                        .textSelection(.enabled)
                                }
                            }
                        }
                    }
                    .padding(.top, 4)
                }
                .font(.caption.weight(.medium))
                .tint(.secondary)
            }

            if let taskId = capsule.taskId, !taskId.isEmpty {
                Button {
                    LooperHaptics.impactLight()
                    store.jumpToWorkbenchTask(taskId)
                } label: {
                    Label(store.tx("查看任务", "Open Task"), systemImage: "arrow.up.right.square")
                        .font(.caption.weight(.semibold))
                }
                .buttonStyle(.borderedProminent)
                .tint(LooperTheme.accent)
                .controlSize(.small)
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 12, style: .continuous)
                .stroke(LooperTheme.separator.opacity(0.4), lineWidth: 0.6)
        )
    }
}

/// Renders Markdown prose interleaved with fenced code blocks that feature a one-tap copy button.
struct MarkdownMessageContent: View {
    let markdown: String
    var store: LooperStore? = nil

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            ForEach(Array(MarkdownSegment.parse(markdown).enumerated()), id: \.offset) { _, segment in
                switch segment {
                case .prose(let text):
                    if let attributed = try? AttributedString(
                        markdown: text,
                        options: .init(interpretedSyntax: .inlineOnlyPreservingWhitespace)
                    ) {
                        Text(attributed)
                            .font(.body)
                            .textSelection(.enabled)
                    } else {
                        Text(text)
                            .font(.body)
                            .textSelection(.enabled)
                    }
                case .code(let language, let code):
                    CodeBlockCard(language: language, code: code, store: store)
                }
            }
        }
    }
}

private enum MarkdownSegment: Equatable {
    case prose(String)
    case code(language: String, code: String)

    static func parse(_ source: String) -> [MarkdownSegment] {
        var segments: [MarkdownSegment] = []
        var proseLines: [String] = []
        var codeLines: [String] = []
        var inCodeBlock = false
        var codeLanguage = ""

        for rawLine in source.components(separatedBy: "\n") {
            if rawLine.hasPrefix("```") {
                if inCodeBlock {
                    segments.append(.code(language: codeLanguage, code: codeLines.joined(separator: "\n")))
                    codeLines.removeAll()
                    codeLanguage = ""
                    inCodeBlock = false
                } else {
                    let prose = proseLines.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
                    if !prose.isEmpty {
                        segments.append(.prose(prose))
                    }
                    proseLines.removeAll()
                    codeLanguage = String(rawLine.dropFirst(3)).trimmingCharacters(in: .whitespaces)
                    inCodeBlock = true
                }
            } else if inCodeBlock {
                codeLines.append(rawLine)
            } else {
                proseLines.append(rawLine)
            }
        }

        if inCodeBlock {
            segments.append(.code(language: codeLanguage, code: codeLines.joined(separator: "\n")))
        } else {
            let prose = proseLines.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
            if !prose.isEmpty {
                segments.append(.prose(prose))
            }
        }
        return segments
    }
}

private struct CodeBlockCard: View {
    let language: String
    let code: String
    var store: LooperStore? = nil
    @State private var copied: Bool = false

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                Text(language.isEmpty ? "code" : language)
                    .font(.caption2.monospaced().weight(.medium))
                    .foregroundStyle(.secondary)
                Spacer()
                Button {
                    #if canImport(UIKit)
                    UIPasteboard.general.string = code
                    #endif
                    LooperHaptics.impactLight()
                    copied = true
                    Task {
                        try? await Task.sleep(nanoseconds: 1_500_000_000)
                        copied = false
                    }
                } label: {
                    Label(
                        copied
                            ? (store?.tx("已复制", "Copied") ?? "Copied")
                            : (store?.tx("复制", "Copy") ?? "Copy"),
                        systemImage: copied ? "checkmark" : "doc.on.doc"
                    )
                        .font(.caption2.weight(.medium))
                }
                .buttonStyle(.plain)
                .foregroundStyle(copied ? LooperTheme.success : .secondary)
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 6)
            .background(LooperTheme.separator.opacity(0.25))

            ScrollView(.horizontal, showsIndicators: false) {
                Text(code)
                    .font(.footnote.monospaced())
                    .textSelection(.enabled)
                    .padding(12)
            }
        }
        .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 12, style: .continuous)
                .stroke(LooperTheme.separator.opacity(0.4), lineWidth: 0.5)
        )
    }
}

private struct ManagerEmptyStateView: View {
    let isFrontDeskSecretary: Bool
    let managerName: String
    let managerDescription: String
    let store: LooperStore
    let onSelectPrompt: (String) -> Void

    private var suggestions: [String] {
        if isFrontDeskSecretary {
            return [
                store.tx("汇总当前运行中的任务和阻塞项", "Summarize running tasks and blockers"),
                store.tx("查看是否有需要我审批的事项或 PR", "Check if any approvals or PR reviews need me"),
                store.tx("展示今日各数字员工开销与系统健康状态", "Show today's Digital Employee spend and health"),
            ]
        }
        return [
            store.tx("汇报你当前负责任务的最新进展", "Report latest progress on your active tasks"),
            store.tx("列出当前待解决的风险与阻塞点", "List current risks and blockers in your domain"),
            store.tx("梳理接下来优先推进的工作计划", "Outline the next priority plan for this domain"),
        ]
    }

    private var displayTitle: String {
        if isFrontDeskSecretary {
            let trimmed = managerName.trimmingCharacters(in: .whitespacesAndNewlines)
            return trimmed.isEmpty ? store.tx("前台秘书", "Front-Desk Secretary") : trimmed
        }
        return managerName
    }

    private var displaySubtitle: String {
        if isFrontDeskSecretary {
            return store.tx(
                "统一接待你的日常需求，可直接回复或委派给对应领域的后台数字员工跟进。",
                "Your unified front desk — answers directly or delegates domain work to back-office Digital Employees."
            )
        }
        let trimmed = managerDescription.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.isEmpty {
            return trimmed
        }
        return store.tx(
            "正在与该领域数字员工直接对话（后台直连会话）。",
            "Direct domain conversation with this Digital Employee."
        )
    }

    var body: some View {
        VStack(spacing: 16) {
            Image(systemName: isFrontDeskSecretary ? "sparkles" : "person.badge.shield.checkmark")
                .font(.system(size: 38, weight: .light))
                .foregroundStyle(isFrontDeskSecretary ? LooperTheme.accent : Color.indigo)

            VStack(spacing: 6) {
                Text(displayTitle)
                    .font(.title3.weight(.semibold))

                StatusPill(
                    isFrontDeskSecretary
                        ? store.tx("统一入口", "Reception")
                        : store.tx("后台数字员工", "Digital Employee"),
                    color: isFrontDeskSecretary ? LooperTheme.accent : Color.indigo
                )
            }

            Text(displaySubtitle)
                .font(.subheadline)
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
                .padding(.horizontal, 24)

            VStack(spacing: 8) {
                ForEach(suggestions, id: \.self) { prompt in
                    Button {
                        onSelectPrompt(prompt)
                    } label: {
                        HStack {
                            Text(prompt)
                                .font(.subheadline)
                                .foregroundStyle(.primary)
                                .multilineTextAlignment(.leading)
                            Spacer()
                            Image(systemName: "arrow.up.right")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                        .padding(.horizontal, 14)
                        .padding(.vertical, 10)
                        .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                    }
                    .buttonStyle(.plain)
                }
            }
            .padding(.top, 8)
        }
        .frame(maxWidth: .infinity)
    }
}

struct UnpairedPromptView: View {
    var store: LooperStore? = nil
    let onPairTapped: () -> Void

    var body: some View {
        ContentUnavailableView {
            Label(
                store?.tx("尚未配对 Looper 服务器", "No Looper Server Paired") ?? "No Looper Server Paired",
                systemImage: "qrcode.viewfinder"
            )
        } description: {
            Text(
                store?.tx(
                    "请在桌面端 Looper 控制台的「设置 → 设备」中扫描 60 秒配对二维码。",
                    "Scan the 60-second pairing QR code from your desktop Looper Dashboard under Settings → Devices."
                ) ?? "Scan the 60-second pairing QR code from your desktop Looper Dashboard under Settings → Devices."
            )
        } actions: {
            Button(
                store?.tx("配对服务器", "Pair a Server") ?? "Pair a Server",
                action: onPairTapped
            )
                .buttonStyle(.borderedProminent)
        }
    }
}

/// Partitioned Roles & Sessions Switcher sheet distinguishing Front-Desk Secretary,
/// active back-office Digital Employees, collapsed archived/disabled employees, and sessions.
private struct ManagerSessionSwitcherSheet: View {
    @Bindable var store: LooperStore
    @Environment(\.dismiss) private var dismiss

    @State private var newSessionName: String = ""
    @State private var renamingSession: ManagerSessionInfo?
    @State private var renameDraft: String = ""
    @State private var isCreating: Bool = false
    @State private var isShowingArchivedEmployees: Bool = false

    private var isReadOnly: Bool {
        store.activeServer?.scope.allowsWrites == false
    }

    private var selectableSessions: [ManagerSessionInfo] {
        store.managerSessions.filter(\.isSelectableOperatorSession)
    }

    private var taskSessions: [ManagerSessionInfo] {
        selectableSessions.filter(\.isTaskSession)
    }

    private var operatorSessions: [ManagerSessionInfo] {
        selectableSessions.filter { !$0.isTaskSession }
    }

    private var hasExplicitMainSession: Bool {
        operatorSessions.contains { ($0.sessionId ?? $0.key) == "main" }
    }

    var body: some View {
        NavigationStack {
            List {
                // Section 1: Front-Desk Secretary
                Section(store.tx("前台接待", "Front-Desk Secretary")) {
                    if store.frontDeskManagers.isEmpty {
                        Button {
                            LooperHaptics.impactLight()
                            Task {
                                await store.returnToFrontDeskSecretary()
                                dismiss()
                            }
                        } label: {
                            HStack(spacing: 10) {
                                VStack(alignment: .leading, spacing: 2) {
                                    HStack(spacing: 6) {
                                        Text(store.tx("前台秘书", "Front-Desk Secretary"))
                                            .font(.subheadline.weight(.semibold))
                                            .foregroundStyle(.primary)
                                        StatusPill(store.tx("统一入口", "Reception"), color: LooperTheme.accent)
                                    }
                                }
                                Spacer()
                                if store.isCurrentTargetFrontDeskSecretary {
                                    Image(systemName: "checkmark.circle.fill")
                                        .foregroundStyle(LooperTheme.accent)
                                }
                            }
                            .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                    } else {
                        ForEach(store.frontDeskManagers) { manager in
                            Button {
                                LooperHaptics.impactLight()
                                Task {
                                    await store.selectManager(manager.id)
                                    dismiss()
                                }
                            } label: {
                                HStack(spacing: 10) {
                                    VStack(alignment: .leading, spacing: 2) {
                                        HStack(spacing: 6) {
                                            Text(store.displayName(for: manager))
                                                .font(.subheadline.weight(.semibold))
                                                .foregroundStyle(Color.primary)
                                            StatusPill(store.tx("统一入口", "Reception"), color: LooperTheme.accent)
                                            if manager.state?.busy == true {
                                                StatusPill(store.tx("忙碌", "busy"), color: LooperTheme.warning)
                                            }
                                        }
                                        if !manager.description.isEmpty {
                                            Text(manager.description)
                                                .font(.caption)
                                                .foregroundStyle(.secondary)
                                                .lineLimit(1)
                                        }
                                    }
                                    Spacer()
                                    if store.selectedManagerId == manager.id {
                                        Image(systemName: "checkmark.circle.fill")
                                            .foregroundStyle(LooperTheme.accent)
                                    }
                                }
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                        }
                    }
                }

                // Section 2: Back-Office Digital Employees (Domain Leaders)
                Section(store.tx("后台数字员工（领域负责人）", "Digital Employees (Domain Leaders)")) {
                    if store.activeBackOfficeEmployees.isEmpty && store.archivedOrDisabledEmployees.isEmpty {
                        Text(store.tx("暂未配置后台数字员工", "No back-office Digital Employees configured"))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    } else {
                        ForEach(store.activeBackOfficeEmployees) { manager in
                            let activeCount = store.activeTaskCount(forManagerId: manager.id)
                            Button {
                                LooperHaptics.impactLight()
                                Task {
                                    await store.openBackOfficeEmployeeChat(manager.id)
                                    dismiss()
                                }
                            } label: {
                                HStack(spacing: 10) {
                                    VStack(alignment: .leading, spacing: 2) {
                                        HStack(spacing: 6) {
                                            Text(manager.name)
                                                .font(.subheadline.weight(.semibold))
                                                .foregroundStyle(Color.primary)
                                            if manager.state?.busy == true {
                                                StatusPill(store.tx("忙碌", "busy"), color: LooperTheme.warning)
                                            }
                                            if activeCount > 0 {
                                                Text(store.tx("\(activeCount) 进行中", "\(activeCount) active"))
                                                    .font(.caption2.monospacedDigit().weight(.semibold))
                                                    .foregroundStyle(Color.indigo)
                                                    .padding(.horizontal, 6)
                                                    .padding(.vertical, 2)
                                                    .background(Color.indigo.opacity(0.12), in: Capsule())
                                            }
                                        }
                                        if !manager.description.isEmpty {
                                            Text(manager.description)
                                                .font(.caption)
                                                .foregroundStyle(.secondary)
                                                .lineLimit(1)
                                        }
                                    }
                                    Spacer()
                                    if store.selectedManagerId == manager.id {
                                        Image(systemName: "checkmark.circle.fill")
                                            .foregroundStyle(LooperTheme.accent)
                                    }
                                }
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                        }

                        if !store.archivedOrDisabledEmployees.isEmpty {
                            DisclosureGroup(
                                store.tx(
                                    "已停用 / 已归档 (\(store.archivedOrDisabledEmployees.count))",
                                    "Disabled / Archived (\(store.archivedOrDisabledEmployees.count))"
                                ),
                                isExpanded: $isShowingArchivedEmployees
                            ) {
                                ForEach(store.archivedOrDisabledEmployees) { manager in
                                    HStack(spacing: 10) {
                                        VStack(alignment: .leading, spacing: 2) {
                                            HStack(spacing: 6) {
                                                Text(manager.name)
                                                    .font(.subheadline.weight(.medium))
                                                    .foregroundStyle(.secondary)
                                                StatusPill(
                                                    manager.archived
                                                        ? store.tx("已归档", "archived")
                                                        : store.tx("已停用", "disabled"),
                                                    color: .secondary
                                                )
                                            }
                                            if !manager.description.isEmpty {
                                                Text(manager.description)
                                                    .font(.caption)
                                                    .foregroundStyle(.tertiary)
                                                    .lineLimit(1)
                                            }
                                        }
                                        Spacer()
                                    }
                                    .opacity(0.7)
                                }
                            }
                            .font(.caption.weight(.medium))
                            .foregroundStyle(.secondary)
                        }
                    }
                }

                // Section 3: Per-Task Sessions (Digital Employee task:web:<task_id> threads)
                if !taskSessions.isEmpty {
                    Section(store.tx("任务会话", "Task Sessions")) {
                        ForEach(taskSessions) { session in
                            let targetId = session.sessionId ?? session.key
                            let activeWorkers = session.activeWorkerCount ?? 0
                            Button {
                                LooperHaptics.impactLight()
                                Task {
                                    await store.selectSession(targetId)
                                    dismiss()
                                }
                            } label: {
                                HStack(spacing: 10) {
                                    VStack(alignment: .leading, spacing: 3) {
                                        HStack(spacing: 6) {
                                            Image(systemName: "hammer.fill")
                                                .font(.caption2)
                                                .foregroundStyle(Color.indigo)
                                            Text(session.name)
                                                .font(.subheadline.weight(.medium))
                                                .foregroundStyle(session.isArchived ? Color.secondary : Color.primary)
                                                .lineLimit(1)
                                            if activeWorkers > 0 {
                                                Text(store.tx("\(activeWorkers) 席位", "\(activeWorkers) active"))
                                                    .font(.caption2.monospacedDigit().weight(.semibold))
                                                    .foregroundStyle(Color.indigo)
                                                    .padding(.horizontal, 6)
                                                    .padding(.vertical, 2)
                                                    .background(Color.indigo.opacity(0.14), in: Capsule())
                                            }
                                            if let status = session.taskStatus, !status.isEmpty {
                                                StatusPill(
                                                    store.localizedStatusLabel(status),
                                                    color: LooperTheme.statusColor(for: status)
                                                )
                                            }
                                            if session.resident {
                                                StatusPill(store.tx("活跃", "live"), color: LooperTheme.success)
                                            }
                                        }
                                        HStack(spacing: 6) {
                                            if let taskId = session.taskId, !taskId.isEmpty {
                                                Text("#\(taskId.count > 12 ? String(taskId.prefix(12)) : taskId)")
                                                    .font(.caption2.monospaced())
                                                    .foregroundStyle(.secondary)
                                            }
                                            if let total = session.totalWorkerCount, total > 0 {
                                                Text(store.tx("共 \(total) 席位", "\(total) workers"))
                                                    .font(.caption2.monospacedDigit())
                                                    .foregroundStyle(.secondary)
                                            }
                                            if let cost = session.costUsd {
                                                Text(String(format: "$%.2f", cost))
                                                    .font(.caption2.monospacedDigit())
                                                    .foregroundStyle(.secondary)
                                            }
                                        }
                                    }
                                    Spacer()
                                    if store.chatSessionId == targetId {
                                        Image(systemName: "checkmark.circle.fill")
                                            .foregroundStyle(LooperTheme.accent)
                                    }
                                }
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                            .swipeActions(edge: .trailing) {
                                if let taskId = session.taskId, !taskId.isEmpty {
                                    Button {
                                        LooperHaptics.impactLight()
                                        dismiss()
                                        store.jumpToWorkbenchTask(taskId)
                                    } label: {
                                        Label(store.tx("打开任务", "Open Task"), systemImage: "arrow.up.right.square")
                                    }
                                    .tint(LooperTheme.accent)
                                }
                            }
                        }
                    }
                }

                // Section 4: Sessions
                Section(store.tx("会话", "Sessions")) {
                    if store.isCurrentTargetFrontDeskSecretary {
                        if !isReadOnly {
                            HStack(spacing: 8) {
                                TextField(store.tx("新会话名称...", "New session name..."), text: $newSessionName)
                                    .textFieldStyle(.plain)
                                Button {
                                    let name = newSessionName.trimmingCharacters(in: .whitespacesAndNewlines)
                                    guard !name.isEmpty else { return }
                                    isCreating = true
                                    Task {
                                        defer { isCreating = false }
                                        if await store.createSession(name: name) != nil {
                                            newSessionName = ""
                                            LooperHaptics.success()
                                            dismiss()
                                        }
                                    }
                                } label: {
                                    if isCreating {
                                        ProgressView().controlSize(.small)
                                    } else {
                                        Text(store.tx("新建", "Create"))
                                    }
                                }
                                .buttonStyle(.borderedProminent)
                                .controlSize(.small)
                                .disabled(newSessionName.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || isCreating)
                            }
                        }

                        if !hasExplicitMainSession {
                            Button {
                                LooperHaptics.impactLight()
                                Task {
                                    await store.selectSession("main")
                                    dismiss()
                                }
                            } label: {
                                HStack(spacing: 10) {
                                    VStack(alignment: .leading, spacing: 2) {
                                        HStack(spacing: 6) {
                                            Text(store.tx("桌面主会话", "Desktop Main"))
                                                .font(.subheadline.weight(.medium))
                                                .foregroundStyle(.primary)
                                            StatusPill(store.tx("主会话", "main"), color: LooperTheme.info)
                                        }
                                        Text(store.tx("主控制台默认对话线程", "Primary desktop operator thread"))
                                            .font(.caption2)
                                            .foregroundStyle(.secondary)
                                    }
                                    Spacer()
                                    if store.chatSessionId == "main" {
                                        Image(systemName: "checkmark.circle.fill")
                                            .foregroundStyle(LooperTheme.accent)
                                    }
                                }
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                        }

                        ForEach(operatorSessions) { session in
                            operatorSessionRow(session)
                        }
                    } else if !operatorSessions.isEmpty {
                        ForEach(operatorSessions) { session in
                            operatorSessionRow(session)
                        }
                    } else {
                        if taskSessions.isEmpty {
                            Label(
                                store.tx(
                                    "后台数字员工通过直连领域会话接收委派与指令；多会话管理请切换回前台秘书。",
                                    "Digital Employees use a direct domain thread for handoffs and instructions. Switch to Front-Desk Secretary for multi-session management."
                                ),
                                systemImage: "info.circle"
                            )
                            .font(.caption)
                            .foregroundStyle(.secondary)
                        }

                        HStack(spacing: 10) {
                            VStack(alignment: .leading, spacing: 2) {
                                HStack(spacing: 6) {
                                    Text(store.activeManagerDisplayName)
                                        .font(.subheadline.weight(.medium))
                                        .foregroundStyle(.primary)
                                    StatusPill(store.tx("直连会话", "Direct"), color: Color.indigo)
                                }
                                Text(store.activeSessionTitle)
                                    .font(.caption2)
                                    .foregroundStyle(.secondary)
                            }
                            Spacer()
                            Image(systemName: "checkmark.circle.fill")
                                .foregroundStyle(LooperTheme.accent)
                        }
                    }
                }
            }
            .navigationTitle(store.tx("角色与会话", "Roles & Sessions"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button {
                        Task { await store.loadManagersAndSessions() }
                    } label: {
                        Image(systemName: "arrow.clockwise")
                    }
                    .accessibilityLabel(store.tx("刷新", "Refresh"))
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button(store.tx("完成", "Done")) { dismiss() }
                }
            }
            .alert(
                store.tx("重命名会话", "Rename Session"),
                isPresented: Binding(
                    get: { renamingSession != nil },
                    set: { if !$0 { renamingSession = nil } }
                )
            ) {
                TextField(store.tx("会话名称", "Session name"), text: $renameDraft)
                Button(store.tx("取消", "Cancel"), role: .cancel) { renamingSession = nil }
                Button(store.tx("保存", "Save")) {
                    if let sid = renamingSession?.sessionId {
                        let cleaned = renameDraft.trimmingCharacters(in: .whitespacesAndNewlines)
                        if !cleaned.isEmpty {
                            Task { await store.renameSession(sessionId: sid, name: cleaned) }
                        }
                    }
                    renamingSession = nil
                }
            }
        }
        .presentationDetents([.medium, .large])
    }

    @ViewBuilder
    private func operatorSessionRow(_ session: ManagerSessionInfo) -> some View {
        let targetId = session.sessionId ?? session.key
        Button {
            LooperHaptics.impactLight()
            Task {
                await store.selectSession(targetId)
                dismiss()
            }
        } label: {
            HStack(spacing: 10) {
                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 6) {
                        Text(session.name)
                            .font(.subheadline.weight(.medium))
                            .foregroundStyle(session.isArchived ? Color.secondary : Color.primary)
                        if session.resident {
                            StatusPill(store.tx("活跃", "live"), color: LooperTheme.success)
                        }
                        if session.isArchived {
                            StatusPill(store.tx("已归档", "archived"), color: .secondary)
                        }
                    }
                    if let cost = session.costUsd {
                        Text(String(format: "$%.2f", cost))
                            .font(.caption2.monospacedDigit())
                            .foregroundStyle(.secondary)
                    }
                }
                Spacer()
                if store.chatSessionId == targetId {
                    Image(systemName: "checkmark.circle.fill")
                        .foregroundStyle(LooperTheme.accent)
                }
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .swipeActions(edge: .trailing) {
            if !isReadOnly, let sid = session.sessionId {
                if session.isArchived {
                    Button {
                        Task { await store.restoreSession(sessionId: sid) }
                    } label: {
                        Label(store.tx("恢复", "Restore"), systemImage: "arrow.uturn.backward")
                    }
                    .tint(LooperTheme.success)
                } else {
                    Button(role: .destructive) {
                        Task { await store.archiveSession(sessionId: sid) }
                    } label: {
                        Label(store.tx("归档", "Archive"), systemImage: "archivebox")
                    }
                    Button {
                        renamingSession = session
                        renameDraft = session.name
                    } label: {
                        Label(store.tx("重命名", "Rename"), systemImage: "pencil")
                    }
                    .tint(LooperTheme.info)
                }
            }
        }
    }
}
