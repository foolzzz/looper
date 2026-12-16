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
    @State private var dictationController = VoiceDictationController()
    @FocusState private var isComposerFocused: Bool

    var body: some View {
        NavigationStack {
            VStack(spacing: 0) {
                if store.activeServer == nil {
                    UnpairedPromptView {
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
                            .accessibilityLabel("Dismiss error")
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
                    chatTranscript
                    composerBar
                }
            }
            .background(LooperTheme.background)
            .navigationTitle(store.activeServer?.name ?? "Looper")
            .navigationBarTitleDisplayMode(.inline)
            .task(id: "\(store.activeServerId?.uuidString ?? "none"):\(store.chatSessionId)") {
                await store.loadChatHistoryIfNeeded()
            }
            .onAppear {
                consumePendingSharedDraft()
            }
            .onChange(of: store.pendingSharedDraft) { _, _ in
                consumePendingSharedDraft()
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
                        .accessibilityLabel("Switch Manager or Session")
                    }
                }
                ToolbarItem(placement: .principal) {
                    VStack(spacing: 1) {
                        Text(store.activeServer?.name ?? "Looper")
                            .font(.headline)
                        if let snapshot = store.snapshot {
                            HStack(spacing: 4) {
                                Text("\(store.activeManagerName) · \(store.activeSessionTitle)")
                                    .font(.caption2)
                                    .foregroundStyle(.secondary)
                                    .lineLimit(1)
                                Text("· \(store.activeTransportLabel)")
                                    .font(.caption2.weight(.medium))
                                    .foregroundStyle(transportSubtitleColor)
                            }
                        } else if store.activeServer != nil {
                            Text(connectionSubtitle)
                                .font(.caption2)
                                .foregroundStyle(transportSubtitleColor)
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
                                    forkStatusNotice = "已分叉为新会话「\(forked.title)」(\(forked.copiedCount) 条消息)"
                                }
                            }
                        } label: {
                            Image(systemName: "arrow.triangle.branch")
                        }
                        .disabled(store.activeServer?.scope.allowsWrites == false)
                        .accessibilityLabel("Fork session")

                        Button {
                            LooperHaptics.impactLight()
                            store.startNewConversation()
                        } label: {
                            Image(systemName: "square.and.pencil")
                        }
                        .accessibilityLabel("New conversation")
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
            .alert("Attachment Error", isPresented: Binding(
                get: { attachmentError != nil },
                set: { if !$0 { attachmentError = nil } }
            )) {
                Button("OK", role: .cancel) {}
            } message: {
                Text(attachmentError ?? "")
            }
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
        case .connected: return "Connected · \(store.activeTransportLabel)"
        case .connecting: return "Connecting..."
        case .hostOffline: return "Host Offline"
        case .disconnected: return "Not connected"
        case .reauthRequired: return "Re-pairing required"
        case .error: return "Connection issue"
        }
    }

    private var chatTranscript: some View {
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 14) {
                    if store.messages.isEmpty {
                        ManagerEmptyStateView(
                            routingMode: store.snapshot?.routingMode ?? "global",
                            onSelectPrompt: { prompt in
                                draftText = prompt
                                isComposerFocused = true
                            }
                        )
                        .padding(.top, 36)
                    } else {
                        ForEach(store.messages) { item in
                            ChatBubbleRow(item: item)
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
                Label("Read-only device pairing. Sending messages is disabled.", systemImage: "lock.fill")
                    .font(.caption)
                    .foregroundStyle(LooperTheme.warning)
                    .padding(.horizontal, 16)
            }

            VoiceDictationStatusStrip(controller: dictationController)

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
                            isSteerModeActive ? "Steer (中段纠偏) · 开启" : "Steer (中段纠偏)",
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
                    .accessibilityLabel("Toggle mid-turn steer")

                    Text(isSteerModeActive ? "发送后将立即注入当前推理轮次" : "开启后可在流式输出中途发送纠偏指令")
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                    Spacer()
                }
                .padding(.horizontal, 14)
            }

            HStack(alignment: .bottom, spacing: 10) {
                Menu {
                    PhotosPicker(selection: $selectedPhotoItem, matching: .images) {
                        Label("Photo Library", systemImage: "photo")
                    }
                    Button {
                        isShowingFileImporter = true
                    } label: {
                        Label("Choose File", systemImage: "doc")
                    }
                } label: {
                    Image(systemName: "plus.circle.fill")
                        .font(.title2)
                        .foregroundStyle(.secondary)
                }
                .disabled(store.isSendingMessage || store.activeServer?.scope.allowsWrites == false)

                TextField(
                    isSteerModeActive ? "输入中段纠偏指令..." : "Ask Looper...",
                    text: $draftText,
                    axis: .vertical
                )
                    .lineLimit(1 ... 6)
                    .textFieldStyle(.plain)
                    .padding(.horizontal, 12)
                    .padding(.vertical, 8)
                    .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 18, style: .continuous))
                    .focused($isComposerFocused)

                VoiceDictationPill(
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
                        .accessibilityLabel("Send steer message")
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
                    .accessibilityLabel("Stop reply")
                } else {
                    Button {
                        sendDraft()
                    } label: {
                        Image(systemName: "arrow.up.circle.fill")
                            .font(.title2)
                            .foregroundStyle(canSend ? LooperTheme.accent : Color.secondary.opacity(0.4))
                    }
                    .disabled(!canSend)
                    .accessibilityLabel("Send message")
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
        dictationController.stopRecording()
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
        dictationController.stopRecording()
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
                attachmentError = "Unable to load the selected photo."
                return
            }
            let payloadData: Data
            #if canImport(UIKit)
            guard let image = UIImage(data: rawData),
                  let jpegData = image.jpegData(compressionQuality: 0.85) else {
                attachmentError = "Selected photo could not be converted to JPEG."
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
            attachmentError = "You can attach at most \(ChatAttachmentUpload.maxAttachmentsPerMessage) files per message."
            return
        }
        let existingBytes = stagedAttachments.reduce(0) { $0 + $1.decodedByteCount }
        if existingBytes + data.count > ChatAttachmentUpload.maxTotalBytes {
            attachmentError = "Total attachment size cannot exceed 6 MB."
            return
        }
        stagedAttachments.append(ChatAttachmentUpload(filename: filename, data: data))
    }
}

// MARK: - Subviews

private struct ChatBubbleRow: View {
    let item: ChatTurnItem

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
                            if let tool = item.activeTool {
                                Text("· \(tool)")
                                    .font(.caption.monospaced())
                                    .foregroundStyle(.secondary)
                            }
                        }
                    }

                    if !item.content.isEmpty {
                        MarkdownMessageContent(markdown: item.content)
                    } else if item.isStreaming {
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

/// Renders Markdown prose interleaved with fenced code blocks that feature a one-tap copy button.
struct MarkdownMessageContent: View {
    let markdown: String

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
                    CodeBlockCard(language: language, code: code)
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
                    Label(copied ? "Copied" : "Copy", systemImage: copied ? "checkmark" : "doc.on.doc")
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
    let routingMode: String
    let onSelectPrompt: (String) -> Void

    private let suggestions = [
        "Summarize running tasks and blockers",
        "Check if any PR reviews need my approval",
        "Show today's agent spend and health",
    ]

    var body: some View {
        VStack(spacing: 16) {
            Image(systemName: "sparkles")
                .font(.system(size: 38, weight: .light))
                .foregroundStyle(LooperTheme.accent)

            Text("Looper Manager")
                .font(.title3.weight(.semibold))

            Text("Messages route automatically (\(routingMode)) to the right specialist agent.")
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
    let onPairTapped: () -> Void

    var body: some View {
        ContentUnavailableView {
            Label("No Looper Server Paired", systemImage: "qrcode.viewfinder")
        } description: {
            Text("Scan the 60-second pairing QR code from your desktop Looper Dashboard under Settings → Devices.")
        } actions: {
            Button("Pair a Server", action: onPairTapped)
                .buttonStyle(.borderedProminent)
        }
    }
}

/// Manager & Session Switcher sheet supporting switching Managers, creating/renaming/archiving sessions, and forking.
private struct ManagerSessionSwitcherSheet: View {
    @Bindable var store: LooperStore
    @Environment(\.dismiss) private var dismiss

    @State private var newSessionName: String = ""
    @State private var renamingSession: ManagerSessionInfo?
    @State private var renameDraft: String = ""
    @State private var isCreating: Bool = false

    private var isReadOnly: Bool {
        store.activeServer?.scope.allowsWrites == false
    }

    private var selectableSessions: [ManagerSessionInfo] {
        store.managerSessions.filter(\.isSelectableOperatorSession)
    }

    private var hasExplicitMainSession: Bool {
        selectableSessions.contains { ($0.sessionId ?? $0.key) == "main" }
    }

    var body: some View {
        NavigationStack {
            List {
                Section("Managers") {
                    if store.managers.isEmpty {
                        HStack {
                            Label("Default Manager", systemImage: "sparkles")
                            Spacer()
                            Image(systemName: "checkmark")
                                .foregroundStyle(LooperTheme.accent)
                        }
                    } else {
                        ForEach(store.managers) { manager in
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
                                            Text(manager.name)
                                                .font(.subheadline.weight(.semibold))
                                                .foregroundStyle(.primary)
                                            if manager.state?.busy == true {
                                                StatusPill("busy", color: LooperTheme.warning)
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
                            }
                        }
                    }
                }

                Section("Sessions") {
                    if !isReadOnly && store.selectedManagerId == "manager" {
                        HStack(spacing: 8) {
                            TextField("新会话名称...", text: $newSessionName)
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
                                    Text("新建")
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
                                        Text("Desktop Main")
                                            .font(.subheadline.weight(.medium))
                                            .foregroundStyle(.primary)
                                        StatusPill("main", color: LooperTheme.info)
                                    }
                                    Text("Primary desktop operator thread")
                                        .font(.caption2)
                                        .foregroundStyle(.secondary)
                                }
                                Spacer()
                                if store.chatSessionId == "main" {
                                    Image(systemName: "checkmark.circle.fill")
                                        .foregroundStyle(LooperTheme.accent)
                                }
                            }
                        }
                    }

                    ForEach(selectableSessions) { session in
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
                                            .foregroundStyle(session.isArchived ? .secondary : .primary)
                                        if session.resident {
                                            StatusPill("live", color: LooperTheme.success)
                                        }
                                        if session.isArchived {
                                            StatusPill("archived", color: .secondary)
                                        }
                                    }
                                    if let cost = session.costUsd {
                                        Text(String(format: "$%.2f · %@", cost, session.kind))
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
                        }
                        .swipeActions(edge: .trailing) {
                            if !isReadOnly, let sid = session.sessionId, !session.isArchived {
                                Button(role: .destructive) {
                                    Task { await store.archiveSession(sessionId: sid) }
                                } label: {
                                    Label("归档", systemImage: "archivebox")
                                }
                                Button {
                                    renamingSession = session
                                    renameDraft = session.name
                                } label: {
                                    Label("重命名", systemImage: "pencil")
                                }
                                .tint(LooperTheme.info)
                            }
                        }
                    }
                }
            }
            .navigationTitle("Managers & Sessions")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button {
                        Task { await store.loadManagersAndSessions() }
                    } label: {
                        Image(systemName: "arrow.clockwise")
                    }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                }
            }
            .alert(
                "重命名会话",
                isPresented: Binding(
                    get: { renamingSession != nil },
                    set: { if !$0 { renamingSession = nil } }
                )
            ) {
                TextField("会话名称", text: $renameDraft)
                Button("取消", role: .cancel) { renamingSession = nil }
                Button("保存") {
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
}
