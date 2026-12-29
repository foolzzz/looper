import LooperKit
import SwiftUI

// MARK: - Workbench Collapsed Section (Bot Mail & Multi-Bot Group Rooms)

/// Low-frequency, collapsed-by-default read-only summary for v2.19 Async Bot Mail
/// threads and Multi-Bot Group Rooms inside Workbench. Degrades silently when the
/// connected server does not expose `/api/v1/bot_mail/*` or `/api/v1/bot_rooms/*`.
struct BotCollabSummarySection: View {
    @Bindable var store: LooperStore
    var onOpenWorkItem: ((WorkItem) -> Void)? = nil

    @State private var isMailExpanded = false
    @State private var isRoomsExpanded = false
    @State private var selectedThreadId: String?
    @State private var selectedRoomId: String?

    private var filteredThreads: [BotMailThread] {
        guard store.botMailSupported else { return [] }
        guard let botFilter = store.selectedWorkbenchManagerFilter else {
            return store.botMailThreads
        }
        return store.botMailThreads.filter {
            $0.initiatorBotId == botFilter || $0.currentOwnerBotId == botFilter
        }
    }

    private var filteredRooms: [BotGroupRoom] {
        guard store.botRoomsSupported else { return [] }
        return store.botGroupRooms
    }

    private var circuitBrokenCount: Int {
        filteredThreads.filter { $0.parsedStatus == .circuitBroken }.count
    }

    var body: some View {
        if store.botMailSupported && !filteredThreads.isEmpty {
            Section {
                DisclosureGroup(isExpanded: $isMailExpanded) {
                    ForEach(filteredThreads.prefix(15)) { thread in
                        Button {
                            selectedThreadId = thread.threadId
                        } label: {
                            botMailRow(thread)
                        }
                        .buttonStyle(.plain)
                    }
                } label: {
                    HStack(spacing: 6) {
                        Image(systemName: "envelope.badge")
                            .foregroundStyle(circuitBrokenCount > 0 ? LooperTheme.warning : LooperTheme.info)
                        Text(store.tx("跨 Bot 邮件", "Bot Mail"))
                            .font(.subheadline.weight(.medium))
                        Spacer()
                        if circuitBrokenCount > 0 {
                            StatusPill(
                                store.tx("\(circuitBrokenCount) 熔断", "\(circuitBrokenCount) broken"),
                                color: LooperTheme.warning
                            )
                        }
                        Text("\(filteredThreads.count)")
                            .font(.caption.monospacedDigit())
                            .foregroundStyle(.secondary)
                    }
                }
            }
            .sheet(isPresented: Binding(
                get: { selectedThreadId != nil },
                set: { if !$0 { selectedThreadId = nil } }
            )) {
                if let threadId = selectedThreadId {
                    BotMailThreadDetailSheet(
                        threadId: threadId,
                        initialThread: filteredThreads.first(where: { $0.threadId == threadId }),
                        store: store,
                        onOpenWorkItem: onOpenWorkItem
                    )
                }
            }
        }

        if store.botRoomsSupported && !filteredRooms.isEmpty {
            Section {
                DisclosureGroup(isExpanded: $isRoomsExpanded) {
                    ForEach(filteredRooms.prefix(15)) { room in
                        Button {
                            selectedRoomId = room.roomId
                        } label: {
                            botRoomRow(room)
                        }
                        .buttonStyle(.plain)
                    }
                } label: {
                    HStack(spacing: 6) {
                        Image(systemName: "person.3.sequence.fill")
                            .foregroundStyle(LooperTheme.accent)
                        Text(store.tx("多 Bot 协作群", "Bot Group Rooms"))
                            .font(.subheadline.weight(.medium))
                        Spacer()
                        Text("\(filteredRooms.count)")
                            .font(.caption.monospacedDigit())
                            .foregroundStyle(.secondary)
                    }
                }
            }
            .sheet(isPresented: Binding(
                get: { selectedRoomId != nil },
                set: { if !$0 { selectedRoomId = nil } }
            )) {
                if let roomId = selectedRoomId {
                    BotGroupRoomDetailSheet(
                        roomId: roomId,
                        initialRoom: filteredRooms.first(where: { $0.roomId == roomId }),
                        store: store,
                        onOpenWorkItem: onOpenWorkItem
                    )
                }
            }
        }
    }

    private func botMailRow(_ thread: BotMailThread) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(alignment: .top, spacing: 6) {
                Text(thread.subject.isEmpty ? thread.threadId : thread.subject)
                    .font(.subheadline.weight(.medium))
                    .foregroundStyle(.primary)
                    .lineLimit(2)
                Spacer(minLength: 6)
                StatusPill(
                    botMailStatusLabel(thread.parsedStatus, store: store),
                    color: botMailStatusColor(thread.parsedStatus)
                )
            }
            HStack(spacing: 8) {
                StatusPill(
                    botMailKindLabel(thread.parsedKind, store: store),
                    color: thread.parsedKind == .handoff ? LooperTheme.accent : LooperTheme.info
                )
                Text("\(thread.initiatorBotId) → \(thread.currentOwnerBotId)")
                    .font(.caption2.monospaced())
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                Spacer(minLength: 4)
                Text("\(thread.hopCount)/\(thread.maxHops)")
                    .font(.caption2.monospacedDigit())
                    .foregroundStyle(thread.parsedStatus == .circuitBroken ? LooperTheme.warning : .secondary)
            }
            if let workItemId = thread.workItemId, !workItemId.isEmpty {
                Label(workItemId, systemImage: "link")
                    .font(.caption2.monospaced())
                    .foregroundStyle(.secondary)
            }
        }
        .padding(.vertical, 3)
        .contentShape(Rectangle())
    }

    private func botRoomRow(_ room: BotGroupRoom) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(alignment: .top, spacing: 6) {
                Text(room.name.isEmpty ? room.roomId : room.name)
                    .font(.subheadline.weight(.medium))
                    .foregroundStyle(.primary)
                    .lineLimit(1)
                Spacer(minLength: 6)
                StatusPill(
                    room.parsedStatus == .archived
                        ? store.tx("已归档", "Archived")
                        : store.tx("活跃", "Active"),
                    color: room.parsedStatus == .archived ? .secondary : LooperTheme.success
                )
            }
            if !room.topic.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                Text(room.topic)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
            }
            HStack(spacing: 10) {
                Text(
                    store.tx(
                        "自动轮次 \(room.autoRoundCount)/\(room.maxAutoRounds)",
                        "Rounds \(room.autoRoundCount)/\(room.maxAutoRounds)"
                    )
                )
                .font(.caption2.monospacedDigit())
                .foregroundStyle(.secondary)
                if let workItemId = room.workItemId, !workItemId.isEmpty {
                    Label(workItemId, systemImage: "link")
                        .font(.caption2.monospaced())
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
            }
        }
        .padding(.vertical, 3)
        .contentShape(Rectangle())
    }
}

// MARK: - Bot Mail Thread Read-Only Timeline Sheet

/// Read-only timeline view for an Async Bot Mail thread with linked Work Item navigation
/// and an operator close action when the thread is `circuit_broken`.
struct BotMailThreadDetailSheet: View {
    let threadId: String
    let initialThread: BotMailThread?
    @Bindable var store: LooperStore
    var onOpenWorkItem: ((WorkItem) -> Void)? = nil

    @Environment(\.dismiss) private var dismiss

    @State private var thread: BotMailThread?
    @State private var messages: [BotMailMessage] = []
    @State private var isLoading = false
    @State private var isClosing = false
    @State private var isUnavailable = false
    @State private var errorMessage: String?
    @State private var linkedWorkItem: WorkItem?
    @State private var isLoadingWorkItem = false

    private var isReadOnly: Bool {
        store.activeServer?.scope.allowsWrites == false
    }

    init(
        threadId: String,
        initialThread: BotMailThread? = nil,
        store: LooperStore,
        onOpenWorkItem: ((WorkItem) -> Void)? = nil
    ) {
        self.threadId = threadId
        self.initialThread = initialThread
        self.store = store
        self.onOpenWorkItem = onOpenWorkItem
        _thread = State(initialValue: initialThread)
    }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    if let errorMessage {
                        dismissibleErrorBanner(errorMessage)
                    }

                    if isUnavailable {
                        unavailablePlaceholder(
                            title: store.tx("跨 Bot 邮件不可用", "Bot Mail Unavailable"),
                            subtitle: store.tx(
                                "当前服务端未开启跨 Bot 邮件功能或版本不支持。",
                                "Async Bot Mail is disabled or not supported by this server."
                            )
                        )
                    } else if let thread {
                        threadOverviewCard(thread)

                        if thread.parsedStatus == .circuitBroken {
                            circuitBrokenBanner(thread)
                        }

                        if messages.isEmpty && !isLoading {
                            Text(store.tx("暂无邮件消息。", "No messages in this thread."))
                                .font(.subheadline)
                                .foregroundStyle(.secondary)
                                .frame(maxWidth: .infinity, alignment: .center)
                                .padding(.vertical, 24)
                        } else {
                            VStack(alignment: .leading, spacing: 10) {
                                Text(store.tx("消息时间线 (\(messages.count))", "Timeline (\(messages.count))"))
                                    .font(.subheadline.weight(.semibold))
                                    .foregroundStyle(.secondary)
                                ForEach(messages) { message in
                                    mailMessageCard(message)
                                }
                            }
                        }
                    } else if isLoading {
                        ProgressView(store.tx("正在加载邮件线程...", "Loading thread..."))
                            .frame(maxWidth: .infinity)
                            .padding(.top, 48)
                    }
                }
                .padding(16)
            }
            .background(LooperTheme.groupedBackground)
            .navigationTitle(store.tx("跨 Bot 邮件", "Bot Mail Thread"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button(store.tx("完成", "Done")) {
                        dismiss()
                    }
                }
                ToolbarItem(placement: .topBarTrailing) {
                    Button {
                        Task { await loadDetail() }
                    } label: {
                        if isLoading {
                            ProgressView().controlSize(.small)
                        } else {
                            Image(systemName: "arrow.clockwise")
                        }
                    }
                    .disabled(isLoading)
                    .accessibilityLabel(store.tx("刷新线程", "Refresh thread"))
                }
            }
            .task(id: threadId) {
                await loadDetail()
            }
            .sheet(item: $linkedWorkItem) { item in
                WorkItemDetailSheet(initialItem: item, store: store)
            }
        }
        .presentationDetents([.large])
    }

    private func threadOverviewCard(_ thread: BotMailThread) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .top, spacing: 8) {
                Text(thread.subject.isEmpty ? thread.threadId : thread.subject)
                    .font(.headline)
                Spacer(minLength: 8)
                StatusPill(
                    botMailStatusLabel(thread.parsedStatus, store: store),
                    color: botMailStatusColor(thread.parsedStatus)
                )
            }

            HStack(spacing: 8) {
                StatusPill(
                    botMailKindLabel(thread.parsedKind, store: store),
                    color: thread.parsedKind == .handoff ? LooperTheme.accent : LooperTheme.info
                )
                Text(store.tx("跳数 \(thread.hopCount)/\(thread.maxHops)", "Hops \(thread.hopCount)/\(thread.maxHops)"))
                    .font(.caption.monospacedDigit())
                    .foregroundStyle(.secondary)
            }

            HStack(spacing: 8) {
                Label(thread.initiatorBotId, systemImage: "paperplane")
                Image(systemName: "arrow.right")
                    .font(.caption2)
                Label(thread.currentOwnerBotId, systemImage: "person.fill")
            }
            .font(.caption.monospaced())
            .foregroundStyle(.secondary)

            if let workItemId = thread.workItemId, !workItemId.isEmpty {
                Button {
                    Task { await openLinkedWorkItem(itemId: workItemId) }
                } label: {
                    HStack(spacing: 6) {
                        if isLoadingWorkItem {
                            ProgressView().controlSize(.mini)
                        } else {
                            Image(systemName: "checklist")
                        }
                        Text(store.tx("关联工作项：\(workItemId)", "Work Item: \(workItemId)"))
                            .font(.caption.weight(.medium).monospaced())
                        Spacer()
                        Image(systemName: "chevron.right")
                            .font(.caption2)
                    }
                    .padding(10)
                    .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                }
                .buttonStyle(.plain)
                .disabled(isLoadingWorkItem)
            }
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(LooperTheme.cardBackground, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
    }

    private func circuitBrokenBanner(_ thread: BotMailThread) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 8) {
                Image(systemName: "exclamationmark.triangle.fill")
                    .foregroundStyle(LooperTheme.warning)
                Text(store.tx("已触发跳数熔断", "Hop Limit Circuit Breaker Triggered"))
                    .font(.subheadline.weight(.semibold))
            }
            Text(
                thread.circuitBreakReason ?? store.tx(
                    "该线程已达到最大自动跳转次数，系统已停止自动唤醒，请人工接管或关闭。",
                    "This thread reached its max hop limit and stopped auto-waking. Review or close it."
                )
            )
            .font(.caption)
            .foregroundStyle(.secondary)

            if !isReadOnly {
                Button {
                    Task { await closeThread(thread) }
                } label: {
                    HStack(spacing: 6) {
                        if isClosing {
                            ProgressView().controlSize(.small)
                        } else {
                            Image(systemName: "checkmark.circle")
                        }
                        Text(store.tx("关闭此线程", "Close Thread"))
                    }
                    .frame(maxWidth: .infinity)
                }
                .buttonStyle(.borderedProminent)
                .tint(LooperTheme.warning)
                .disabled(isClosing)
            } else {
                Label(
                    store.tx("只读设备无法关闭线程。", "Read-only device cannot close threads."),
                    systemImage: "lock.fill"
                )
                .font(.caption2)
                .foregroundStyle(.secondary)
            }
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(LooperTheme.warning.opacity(0.12), in: RoundedRectangle(cornerRadius: 14, style: .continuous))
    }

    private func mailMessageCard(_ message: BotMailMessage) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 6) {
                Text("\(message.fromBotId) → \(message.toBotId)")
                    .font(.caption.weight(.semibold).monospaced())
                    .lineLimit(1)
                Spacer(minLength: 4)
                StatusPill(
                    botMailKindLabel(message.parsedKind, store: store),
                    color: message.parsedKind == .handoff ? LooperTheme.accent : LooperTheme.info
                )
                Text("#\(message.hopNo)")
                    .font(.caption2.monospacedDigit())
                    .foregroundStyle(.secondary)
            }

            Text(message.body)
                .font(.subheadline)
                .foregroundStyle(.primary)
                .textSelection(.enabled)

            HStack(spacing: 8) {
                if let reason = message.wakeSuppressedReason, !reason.isEmpty {
                    StatusPill(
                        store.tx("已抑制唤醒：\(reason)", "Suppressed: \(reason)"),
                        color: LooperTheme.warning
                    )
                } else if message.wakesTarget {
                    Label(store.tx("已唤醒接收方", "Woke target"), systemImage: "bolt.fill")
                        .font(.caption2)
                        .foregroundStyle(LooperTheme.success)
                }
                Spacer()
                if let createdAt = message.createdAt, !createdAt.isEmpty {
                    Text(createdAt)
                        .font(.caption2.monospaced())
                        .foregroundStyle(.tertiary)
                        .lineLimit(1)
                }
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(LooperTheme.cardBackground, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
    }

    private func dismissibleErrorBanner(_ text: String) -> some View {
        HStack(spacing: 8) {
            Image(systemName: "exclamationmark.octagon.fill")
                .foregroundStyle(LooperTheme.danger)
            Text(text)
                .font(.caption)
                .foregroundStyle(LooperTheme.danger)
                .frame(maxWidth: .infinity, alignment: .leading)
            Button {
                errorMessage = nil
            } label: {
                Image(systemName: "xmark.circle.fill")
                    .foregroundStyle(.secondary)
            }
            .buttonStyle(.plain)
        }
        .padding(12)
        .background(LooperTheme.danger.opacity(0.1), in: RoundedRectangle(cornerRadius: 12))
    }

    private func unavailablePlaceholder(title: String, subtitle: String) -> some View {
        VStack(spacing: 8) {
            Image(systemName: "envelope.badge.shield.half.filled")
                .font(.largeTitle)
                .foregroundStyle(.secondary)
            Text(title)
                .font(.headline)
            Text(subtitle)
                .font(.subheadline)
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, 36)
    }

    private func loadDetail() async {
        isLoading = true
        errorMessage = nil
        defer { isLoading = false }
        do {
            let result = try await store.getBotMailThreadDetail(threadId: threadId)
            isUnavailable = !result.supported
            if let loaded = result.thread {
                thread = loaded
            }
            messages = result.messages
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    private func closeThread(_ current: BotMailThread) async {
        isClosing = true
        errorMessage = nil
        defer { isClosing = false }
        let res = await store.closeBotMailThread(current, reason: "operator_closed_from_ios")
        switch res {
        case .success(let payload):
            if let updated = payload.thread {
                thread = updated
            }
            LooperHaptics.success()
        case .failure(let err):
            errorMessage = err.localizedDescription
        }
    }

    private func openLinkedWorkItem(itemId: String) async {
        if let cached = store.workItems.first(where: { $0.itemId == itemId }) {
            if let onOpenWorkItem {
                dismiss()
                onOpenWorkItem(cached)
            } else {
                linkedWorkItem = cached
            }
            return
        }
        isLoadingWorkItem = true
        defer { isLoadingWorkItem = false }
        do {
            let detail = try await store.getWorkItemDetail(itemId: itemId, includeEvents: false, includeLinks: false)
            if let fetched = detail.item {
                if let onOpenWorkItem {
                    dismiss()
                    onOpenWorkItem(fetched)
                } else {
                    linkedWorkItem = fetched
                }
            }
        } catch {
            errorMessage = error.localizedDescription
        }
    }
}

// MARK: - Bot Group Room Read-Only Timeline Sheet

/// Read-only timeline view for a Multi-Bot Group Room showing compact members,
/// `@mentions`, woken/suppressed bots, and linked Work Item navigation.
struct BotGroupRoomDetailSheet: View {
    let roomId: String
    let initialRoom: BotGroupRoom?
    @Bindable var store: LooperStore
    var onOpenWorkItem: ((WorkItem) -> Void)? = nil

    @Environment(\.dismiss) private var dismiss

    @State private var room: BotGroupRoom?
    @State private var members: [BotGroupRoomMember] = []
    @State private var messages: [BotGroupRoomMessage] = []
    @State private var isLoading = false
    @State private var isUnavailable = false
    @State private var errorMessage: String?
    @State private var linkedWorkItem: WorkItem?
    @State private var isLoadingWorkItem = false

    init(
        roomId: String,
        initialRoom: BotGroupRoom? = nil,
        store: LooperStore,
        onOpenWorkItem: ((WorkItem) -> Void)? = nil
    ) {
        self.roomId = roomId
        self.initialRoom = initialRoom
        self.store = store
        self.onOpenWorkItem = onOpenWorkItem
        _room = State(initialValue: initialRoom)
    }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    if let errorMessage {
                        HStack(spacing: 8) {
                            Image(systemName: "exclamationmark.octagon.fill")
                                .foregroundStyle(LooperTheme.danger)
                            Text(errorMessage)
                                .font(.caption)
                                .foregroundStyle(LooperTheme.danger)
                                .frame(maxWidth: .infinity, alignment: .leading)
                            Button {
                                self.errorMessage = nil
                            } label: {
                                Image(systemName: "xmark.circle.fill")
                                    .foregroundStyle(.secondary)
                            }
                            .buttonStyle(.plain)
                        }
                        .padding(12)
                        .background(LooperTheme.danger.opacity(0.1), in: RoundedRectangle(cornerRadius: 12))
                    }

                    if isUnavailable {
                        VStack(spacing: 8) {
                            Image(systemName: "person.3.sequence")
                                .font(.largeTitle)
                                .foregroundStyle(.secondary)
                            Text(store.tx("多 Bot 协作群不可用", "Bot Group Rooms Unavailable"))
                                .font(.headline)
                            Text(
                                store.tx(
                                    "当前服务端未开启多 Bot 协作群功能或版本不支持。",
                                    "Multi-Bot Group Rooms are disabled or not supported by this server."
                                )
                            )
                            .font(.subheadline)
                            .foregroundStyle(.secondary)
                            .multilineTextAlignment(.center)
                        }
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 36)
                    } else if let room {
                        roomOverviewCard(room)

                        if !members.isEmpty {
                            membersStrip
                        }

                        if messages.isEmpty && !isLoading {
                            Text(store.tx("暂无群消息。", "No messages in this room."))
                                .font(.subheadline)
                                .foregroundStyle(.secondary)
                                .frame(maxWidth: .infinity, alignment: .center)
                                .padding(.vertical, 24)
                        } else {
                            VStack(alignment: .leading, spacing: 10) {
                                Text(store.tx("群聊时间线 (\(messages.count))", "Room Timeline (\(messages.count))"))
                                    .font(.subheadline.weight(.semibold))
                                    .foregroundStyle(.secondary)
                                ForEach(messages) { message in
                                    roomMessageCard(message)
                                }
                            }
                        }
                    } else if isLoading {
                        ProgressView(store.tx("正在加载协作群...", "Loading room..."))
                            .frame(maxWidth: .infinity)
                            .padding(.top, 48)
                    }
                }
                .padding(16)
            }
            .background(LooperTheme.groupedBackground)
            .navigationTitle(room?.name.isEmpty == false ? (room?.name ?? "") : store.tx("多 Bot 协作群", "Bot Group Room"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button(store.tx("完成", "Done")) {
                        dismiss()
                    }
                }
                ToolbarItem(placement: .topBarTrailing) {
                    Button {
                        Task { await loadDetail() }
                    } label: {
                        if isLoading {
                            ProgressView().controlSize(.small)
                        } else {
                            Image(systemName: "arrow.clockwise")
                        }
                    }
                    .disabled(isLoading)
                    .accessibilityLabel(store.tx("刷新群聊", "Refresh room"))
                }
            }
            .task(id: roomId) {
                await loadDetail()
            }
            .sheet(item: $linkedWorkItem) { item in
                WorkItemDetailSheet(initialItem: item, store: store)
            }
        }
        .presentationDetents([.large])
    }

    private func roomOverviewCard(_ room: BotGroupRoom) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .top, spacing: 8) {
                Text(room.name.isEmpty ? room.roomId : room.name)
                    .font(.headline)
                Spacer(minLength: 8)
                StatusPill(
                    room.parsedStatus == .archived
                        ? store.tx("已归档", "Archived")
                        : store.tx("活跃", "Active"),
                    color: room.parsedStatus == .archived ? .secondary : LooperTheme.success
                )
            }

            if !room.topic.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                Text(room.topic)
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            }

            HStack(spacing: 12) {
                Text(
                    store.tx(
                        "自动轮次 \(room.autoRoundCount)/\(room.maxAutoRounds)",
                        "Auto rounds \(room.autoRoundCount)/\(room.maxAutoRounds)"
                    )
                )
                Text(
                    store.tx(
                        "扇出上限 \(room.maxWakesPerMessage)",
                        "Fanout cap \(room.maxWakesPerMessage)"
                    )
                )
            }
            .font(.caption.monospacedDigit())
            .foregroundStyle(.secondary)

            if let workItemId = room.workItemId, !workItemId.isEmpty {
                Button {
                    Task { await openLinkedWorkItem(itemId: workItemId) }
                } label: {
                    HStack(spacing: 6) {
                        if isLoadingWorkItem {
                            ProgressView().controlSize(.mini)
                        } else {
                            Image(systemName: "checklist")
                        }
                        Text(store.tx("关联工作项：\(workItemId)", "Work Item: \(workItemId)"))
                            .font(.caption.weight(.medium).monospaced())
                        Spacer()
                        Image(systemName: "chevron.right")
                            .font(.caption2)
                    }
                    .padding(10)
                    .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                }
                .buttonStyle(.plain)
                .disabled(isLoadingWorkItem)
            }
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(LooperTheme.cardBackground, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
    }

    private var membersStrip: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 8) {
                ForEach(members) { member in
                    HStack(spacing: 5) {
                        Image(systemName: member.parsedRole == .coordinator ? "star.fill" : "cpu")
                            .font(.caption2)
                            .foregroundStyle(member.parsedRole == .coordinator ? LooperTheme.accent : .secondary)
                        Text(member.displayName)
                            .font(.caption.weight(.medium))
                        if member.muted {
                            Image(systemName: "speaker.slash.fill")
                                .font(.caption2)
                                .foregroundStyle(.secondary)
                        }
                    }
                    .padding(.horizontal, 10)
                    .padding(.vertical, 6)
                    .background(LooperTheme.cardBackground, in: Capsule())
                }
            }
        }
    }

    private func roomMessageCard(_ message: BotGroupRoomMessage) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 6) {
                Text(message.senderId)
                    .font(.caption.weight(.semibold).monospaced())
                StatusPill(
                    senderKindLabel(message.parsedSenderKind, store: store),
                    color: message.parsedSenderKind == .operatorUser ? LooperTheme.accent : LooperTheme.info
                )
                Spacer()
                Text("R\(message.roundNo)")
                    .font(.caption2.monospacedDigit())
                    .foregroundStyle(.secondary)
            }

            Text(message.body)
                .font(.subheadline)
                .foregroundStyle(.primary)
                .textSelection(.enabled)

            if !message.wokenBots.isEmpty || !message.suppressedBots.isEmpty || message.wakeSuppressedReason != nil {
                VStack(alignment: .leading, spacing: 4) {
                    if !message.wokenBots.isEmpty {
                        Label(
                            store.tx(
                                "已唤醒：\(message.wokenBots.joined(separator: ", "))",
                                "Woken: \(message.wokenBots.joined(separator: ", "))"
                            ),
                            systemImage: "bolt.fill"
                        )
                        .font(.caption2)
                        .foregroundStyle(LooperTheme.success)
                    }
                    if let reason = message.wakeSuppressedReason, !reason.isEmpty {
                        let extra = message.suppressedBots.isEmpty ? "" : " (\(message.suppressedBots.joined(separator: ", ")))"
                        Label(
                            store.tx("抑制：\(reason)\(extra)", "Suppressed: \(reason)\(extra)"),
                            systemImage: "hand.raised.fill"
                        )
                        .font(.caption2)
                        .foregroundStyle(LooperTheme.warning)
                    }
                }
            }

            if let createdAt = message.createdAt, !createdAt.isEmpty {
                Text(createdAt)
                    .font(.caption2.monospaced())
                    .foregroundStyle(.tertiary)
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(LooperTheme.cardBackground, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
    }

    private func loadDetail() async {
        isLoading = true
        errorMessage = nil
        defer { isLoading = false }
        do {
            let result = try await store.getBotGroupRoomDetail(roomId: roomId)
            isUnavailable = !result.supported
            if let loaded = result.room {
                room = loaded
            }
            members = result.members
            messages = result.messages
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    private func openLinkedWorkItem(itemId: String) async {
        if let cached = store.workItems.first(where: { $0.itemId == itemId }) {
            if let onOpenWorkItem {
                dismiss()
                onOpenWorkItem(cached)
            } else {
                linkedWorkItem = cached
            }
            return
        }
        isLoadingWorkItem = true
        defer { isLoadingWorkItem = false }
        do {
            let detail = try await store.getWorkItemDetail(itemId: itemId, includeEvents: false, includeLinks: false)
            if let fetched = detail.item {
                if let onOpenWorkItem {
                    dismiss()
                    onOpenWorkItem(fetched)
                } else {
                    linkedWorkItem = fetched
                }
            }
        } catch {
            errorMessage = error.localizedDescription
        }
    }
}

// MARK: - Formatting Helpers

@MainActor
private func botMailKindLabel(_ kind: BotMailKind, store: LooperStore) -> String {
    switch kind {
    case .question: return store.tx("提问", "Question")
    case .handoff: return store.tx("交接", "Handoff")
    case .reply: return store.tx("回复", "Reply")
    case .unknown: return store.tx("邮件", "Mail")
    }
}

@MainActor
private func botMailStatusLabel(_ status: BotMailThreadStatus, store: LooperStore) -> String {
    switch status {
    case .open: return store.tx("进行中", "Open")
    case .answered: return store.tx("已回复", "Answered")
    case .accepted: return store.tx("已接手", "Accepted")
    case .closed: return store.tx("已关闭", "Closed")
    case .circuitBroken: return store.tx("已熔断", "Circuit Broken")
    case .unknown: return store.tx("未知", "Unknown")
    }
}

private func botMailStatusColor(_ status: BotMailThreadStatus) -> Color {
    switch status {
    case .open: return LooperTheme.info
    case .answered, .accepted: return LooperTheme.success
    case .closed: return .secondary
    case .circuitBroken: return LooperTheme.warning
    case .unknown: return .secondary
    }
}

@MainActor
private func senderKindLabel(_ kind: BotGroupRoomSenderKind, store: LooperStore) -> String {
    switch kind {
    case .operatorUser: return store.tx("操作者", "Operator")
    case .bot: return "Bot"
    case .system: return store.tx("系统", "System")
    case .unknown: return store.tx("成员", "Member")
    }
}
