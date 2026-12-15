import ActivityKit
import LooperKit
import SwiftUI
import WidgetKit

@main
struct LooperWidgetsBundle: WidgetBundle {
    var body: some Widget {
        LooperLiveActivityWidget()
    }
}

struct LooperLiveActivityWidget: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for: LooperTaskActivityAttributes.self) { context in
            LockScreenTaskActivityView(context: context)
                .activityBackgroundTint(Color.black.opacity(0.84))
                .activitySystemActionForegroundColor(.white)
                .widgetURL(URL(string: "looper://task/\(context.attributes.taskId)"))
        } dynamicIsland: { context in
            DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    HStack(spacing: 6) {
                        Image(systemName: context.state.needsYou ? "exclamationmark.circle.fill" : "hammer.fill")
                            .foregroundStyle(context.state.needsYou ? Color.orange : Color.blue)
                        Text(context.attributes.projectName ?? "Looper")
                            .font(.caption2.weight(.semibold))
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                    }
                }
                DynamicIslandExpandedRegion(.trailing) {
                    if context.state.needsYou {
                        NeedsYouBadge()
                    } else {
                        Text("\(context.state.percentComplete)%")
                            .font(.caption.monospacedDigit().weight(.semibold))
                            .foregroundStyle(.primary)
                    }
                }
                DynamicIslandExpandedRegion(.center) {
                    Text(context.attributes.taskName)
                        .font(.subheadline.weight(.semibold))
                        .lineLimit(1)
                }
                DynamicIslandExpandedRegion(.bottom) {
                    VStack(alignment: .leading, spacing: 6) {
                        HStack {
                            Text(context.state.stepLabel)
                                .font(.caption)
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                            Spacer()
                            Text(context.state.statusText)
                                .font(.caption2.weight(.medium))
                                .foregroundStyle(context.state.needsYou ? Color.orange : .secondary)
                                .lineLimit(1)
                        }
                        ProgressView(value: context.state.clampedProgress)
                            .tint(context.state.needsYou ? Color.orange : Color.blue)
                    }
                    .padding(.top, 2)
                }
            } compactLeading: {
                Image(systemName: context.state.needsYou ? "exclamationmark.triangle.fill" : "hammer.fill")
                    .foregroundStyle(context.state.needsYou ? Color.orange : Color.blue)
            } compactTrailing: {
                if context.state.needsYou {
                    Text("Needs You")
                        .font(.caption2.weight(.bold))
                        .foregroundStyle(Color.orange)
                } else {
                    Text("\(context.state.percentComplete)%")
                        .font(.caption2.monospacedDigit().weight(.semibold))
                }
            } minimal: {
                if context.state.needsYou {
                    Image(systemName: "exclamationmark.circle.fill")
                        .foregroundStyle(Color.orange)
                } else {
                    Gauge(value: context.state.clampedProgress) {
                        EmptyView()
                    }
                    .gaugeStyle(.accessoryCircularCapacity)
                    .tint(Color.blue)
                }
            }
            .widgetURL(URL(string: "looper://task/\(context.attributes.taskId)"))
            .keylineTint(context.state.needsYou ? Color.orange : Color.blue)
        }
    }
}

private struct LockScreenTaskActivityView: View {
    let context: ActivityViewContext<LooperTaskActivityAttributes>

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .center, spacing: 8) {
                Image(systemName: context.state.needsYou ? "exclamationmark.triangle.fill" : "sparkles")
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(context.state.needsYou ? Color.orange : Color.blue)

                VStack(alignment: .leading, spacing: 1) {
                    Text(context.attributes.taskName)
                        .font(.subheadline.weight(.semibold))
                        .foregroundStyle(.white)
                        .lineLimit(1)
                    if let project = context.attributes.projectName, !project.isEmpty {
                        Text(project)
                            .font(.caption2)
                            .foregroundStyle(.white.opacity(0.7))
                            .lineLimit(1)
                    }
                }

                Spacer(minLength: 6)

                if context.state.needsYou {
                    NeedsYouBadge()
                } else {
                    Text("\(context.state.percentComplete)%")
                        .font(.subheadline.monospacedDigit().weight(.semibold))
                        .foregroundStyle(.white)
                }
            }

            ProgressView(value: context.state.clampedProgress)
                .tint(context.state.needsYou ? Color.orange : Color.blue)

            HStack {
                Text(context.state.stepLabel)
                    .font(.caption)
                    .foregroundStyle(.white.opacity(0.85))
                    .lineLimit(1)
                Spacer()
                Text(context.state.statusText)
                    .font(.caption2.weight(.medium))
                    .foregroundStyle(context.state.needsYou ? Color.orange : .white.opacity(0.7))
                    .lineLimit(1)
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 14)
    }
}

private struct NeedsYouBadge: View {
    var body: some View {
        Label("Needs You", systemImage: "hand.raised.fill")
            .font(.caption2.weight(.bold))
            .foregroundStyle(Color.black)
            .padding(.horizontal, 8)
            .padding(.vertical, 3)
            .background(Color.orange, in: Capsule())
    }
}
