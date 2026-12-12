import LooperKit
import SwiftUI
#if canImport(UIKit)
import UIKit
#endif

/// Primary Tab 2: Active & recent tasks with live progress indicators and Markdown result reader.
struct WorkbenchView: View {
    @Bindable var store: LooperStore
    @State private var selectedTask: TaskSummary?

    var body: some View {
        NavigationStack {
            Group {
                if store.activeServer == nil {
                    UnpairedPromptView {
                        store.selectedTab = .servers
                    }
                } else if let tasks = store.snapshot?.activeTasks, !tasks.isEmpty {
                    List {
                        let attentionTasks = tasks.filter { $0.group == "needs_you" || $0.hasCostHold }
                        let runningTasks = tasks.filter { $0.group == "in_progress" && !$0.hasCostHold }
                        let otherTasks = tasks.filter { $0.group != "needs_you" && $0.group != "in_progress" && !$0.hasCostHold }

                        if !attentionTasks.isEmpty {
                            Section("Needs Attention") {
                                ForEach(attentionTasks) { task in
                                    TaskRowButton(task: task, isHighlighted: store.highlightedTaskId == task.taskId) {
                                        selectedTask = task
                                    }
                                }
                            }
                        }

                        if !runningTasks.isEmpty {
                            Section("In Progress") {
                                ForEach(runningTasks) { task in
                                    TaskRowButton(task: task, isHighlighted: store.highlightedTaskId == task.taskId) {
                                        selectedTask = task
                                    }
                                }
                            }
                        }

                        if !otherTasks.isEmpty {
                            Section("Recent") {
                                ForEach(otherTasks) { task in
                                    TaskRowButton(task: task, isHighlighted: store.highlightedTaskId == task.taskId) {
                                        selectedTask = task
                                    }
                                }
                            }
                        }
                    }
                    .listStyle(.insetGrouped)
                    .refreshable {
                        await store.refreshBootstrap()
                    }
                } else {
                    ScrollView {
                        ContentUnavailableView(
                            "No Active Tasks",
                            systemImage: "checkmark.circle",
                            description: Text("Tasks started from the Manager or schedules will appear here in real time.")
                        )
                        .padding(.top, 80)
                    }
                    .refreshable {
                        await store.refreshBootstrap()
                    }
                }
            }
            .navigationTitle("Workbench")
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    if store.isRefreshing {
                        ProgressView()
                    } else {
                        Button {
                            Task { await store.refreshBootstrap() }
                        } label: {
                            Image(systemName: "arrow.clockwise")
                        }
                    }
                }
            }
            .sheet(item: $selectedTask) { task in
                TaskDetailSheet(task: task)
            }
            .onChange(of: store.highlightedTaskId) { _, targetId in
                openHighlightedTaskIfPresent(targetId)
            }
            .onAppear {
                openHighlightedTaskIfPresent(store.highlightedTaskId)
            }
        }
    }

    private func openHighlightedTaskIfPresent(_ targetId: String?) {
        guard let targetId,
              let match = store.snapshot?.activeTasks.first(where: { $0.taskId == targetId }) else {
            return
        }
        selectedTask = match
    }
}

private struct TaskRowButton: View {
    let task: TaskSummary
    let isHighlighted: Bool
    let onTap: () -> Void

    var body: some View {
        Button(action: onTap) {
            VStack(alignment: .leading, spacing: 8) {
                HStack(alignment: .top, spacing: 8) {
                    Text(task.name)
                        .font(.headline)
                        .foregroundStyle(.primary)
                        .lineLimit(2)
                    Spacer(minLength: 6)
                    StatusPill(task.hasCostHold ? "cost_hold" : task.status)
                }

                HStack(spacing: 10) {
                    if let project = task.projectName, !project.isEmpty {
                        Label(project, systemImage: "folder")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                    if let phase = task.phase, !phase.isEmpty {
                        Text(phase)
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                    }
                    Spacer()
                    if let cost = task.costUsd {
                        Text(String(format: "$%.2f", cost))
                            .font(.caption.monospacedDigit())
                            .foregroundStyle(.secondary)
                    }
                }

                if let progress = task.progressFraction {
                    HStack(spacing: 8) {
                        ProgressView(value: progress)
                            .tint(LooperTheme.statusColor(for: task.status))
                        if let completed = task.completedSteps, let total = task.totalSteps {
                            Text("\(completed)/\(total)")
                                .font(.caption2.monospacedDigit())
                                .foregroundStyle(.secondary)
                        }
                    }
                }
            }
            .padding(.vertical, 4)
        }
        .listRowBackground(
            isHighlighted ? LooperTheme.accent.opacity(0.08) : nil
        )
    }
}

struct TaskDetailSheet: View {
    let task: TaskSummary
    @Environment(\.dismiss) private var dismiss
    @State private var copiedResult = false

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 18) {
                    VStack(alignment: .leading, spacing: 8) {
                        HStack {
                            StatusPill(task.hasCostHold ? "cost_hold" : task.status)
                            if let project = task.projectName, !project.isEmpty {
                                Label(project, systemImage: "folder")
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                            }
                            Spacer()
                            if let cost = task.costUsd {
                                Text(String(format: "$%.2f", cost))
                                    .font(.footnote.monospacedDigit().weight(.medium))
                                    .foregroundStyle(.secondary)
                            }
                        }

                        Text(task.name)
                            .font(.title3.weight(.semibold))

                        Text("Task ID: \(task.taskId)")
                            .font(.caption.monospaced())
                            .foregroundStyle(.secondary)
                    }
                    .padding(14)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 14, style: .continuous))

                    if let progress = task.latestProgress, !progress.isEmpty {
                        detailSection(title: "Latest Progress") {
                            Text(progress)
                                .font(.subheadline)
                                .textSelection(.enabled)
                        }
                    }

                    if !task.steps.isEmpty {
                        detailSection(title: "Steps") {
                            VStack(alignment: .leading, spacing: 10) {
                                ForEach(task.steps) { step in
                                    HStack(alignment: .top, spacing: 10) {
                                        Image(systemName: iconForStepStatus(step.status))
                                            .foregroundStyle(LooperTheme.statusColor(for: step.status))
                                        VStack(alignment: .leading, spacing: 2) {
                                            Text(step.stepKey ?? step.id)
                                                .font(.subheadline.weight(.medium))
                                            if let instruction = step.instruction, !instruction.isEmpty {
                                                Text(instruction)
                                                    .font(.caption)
                                                    .foregroundStyle(.secondary)
                                                    .lineLimit(3)
                                            }
                                        }
                                        Spacer()
                                        StatusPill(step.status)
                                    }
                                }
                            }
                        }
                    }

                    if let result = task.resultSummary, !result.isEmpty {
                        detailSection(title: "Result", trailing: {
                            Button {
                                #if canImport(UIKit)
                                UIPasteboard.general.string = result
                                #endif
                                LooperHaptics.impactLight()
                                copiedResult = true
                            } label: {
                                Label(copiedResult ? "Copied" : "Copy", systemImage: copiedResult ? "checkmark" : "doc.on.doc")
                                    .font(.caption)
                            }
                        }) {
                            MarkdownMessageContent(markdown: result)
                        }
                    } else if let requirement = task.requirement, !requirement.isEmpty {
                        detailSection(title: "Requirement") {
                            MarkdownMessageContent(markdown: requirement)
                        }
                    }
                }
                .padding(16)
            }
            .navigationTitle("Task Detail")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                }
            }
        }
    }

    @ViewBuilder
    private func detailSection<Content: View>(
        title: String,
        @ViewBuilder content: () -> Content
    ) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(title)
                .font(.footnote.weight(.semibold))
                .foregroundStyle(.secondary)
                .textCase(.uppercase)
            content()
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(14)
                .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
        }
    }

    @ViewBuilder
    private func detailSection<Trailing: View, Content: View>(
        title: String,
        @ViewBuilder trailing: () -> Trailing,
        @ViewBuilder content: () -> Content
    ) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text(title)
                    .font(.footnote.weight(.semibold))
                    .foregroundStyle(.secondary)
                    .textCase(.uppercase)
                Spacer()
                trailing()
            }
            content()
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(14)
                .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
        }
    }

    private func iconForStepStatus(_ status: String) -> String {
        switch status.lowercased() {
        case "completed", "accepted", "done":
            return "checkmark.circle.fill"
        case "running", "in_progress":
            return "arrow.triangle.2.circlepath.circle.fill"
        case "failed", "error":
            return "xmark.circle.fill"
        default:
            return "circle"
        }
    }
}
