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
    @State private var attachmentError: String?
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
            .toolbar {
                ToolbarItem(placement: .principal) {
                    VStack(spacing: 1) {
                        Text(store.activeServer?.name ?? "Looper")
                            .font(.headline)
                    if let snapshot = store.snapshot {
                        HStack(spacing: 4) {
                            Text("Manager · \(snapshot.routingMode.capitalized) (\(snapshot.managersCount))")
                                .font(.caption2)
                                .foregroundStyle(.secondary)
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
                ToolbarItem(placement: .topBarTrailing) {
                    if !store.messages.isEmpty {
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

                TextField("Ask Looper...", text: $draftText, axis: .vertical)
                    .lineLimit(1 ... 6)
                    .textFieldStyle(.plain)
                    .padding(.horizontal, 12)
                    .padding(.vertical, 8)
                    .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 18, style: .continuous))
                    .focused($isComposerFocused)

                if store.isSendingMessage {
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
