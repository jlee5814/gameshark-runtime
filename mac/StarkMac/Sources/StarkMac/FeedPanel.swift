import AppKit
import StarkKit
import SwiftUI

/// Stark's updates inside the chat card (Phase 4.5A): the runtime's unread list, Mark All
/// Read, and what may interrupt. Nothing here decides anything; every control is a typed
/// command, and the list is whatever the runtime last sent.
struct FeedPanel: View {
    @Bindable var model: StarkModel

    var body: some View {
        let feed = model.state.feed
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Label("Updates", systemImage: "bell").font(.subheadline.weight(.semibold))
                Spacer()
                AttentionMenu(model: model)
                Button("Done") { model.showFeed = false }.controlSize(.small)
            }
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 8) {
                    if feed.items.isEmpty {
                        Text("Nothing new.").font(.caption).foregroundStyle(.secondary)
                    }
                    // The runtime sends oldest first; the newest belongs at the top.
                    ForEach(feed.items.reversed()) { item in FeedRow(item: item) }
                }
            }
            if feed.unread > feed.items.count {
                Text("Showing the newest \(feed.items.count) of \(feed.unread).")
                    .font(.caption2).foregroundStyle(.secondary)
            }
            HStack {
                if !model.state.canAckFeed {
                    Text("Only the surface Stark is on can mark updates read.")
                        .font(.caption2).foregroundStyle(.secondary)
                }
                Spacer()
                Button("Mark All Read") { model.ackFeed() }
                    .controlSize(.small)
                    .disabled(!model.state.canAckFeed || feed.unread == 0)
            }
        }
    }
}

/// One update. The summary may carry a stranger's words: it is drawn verbatim, as plain
/// text, and never spoken.
struct FeedRow: View {
    let item: FeedItem

    var body: some View {
        HStack(alignment: .top, spacing: 6) {
            Image(systemName: item.isUrgent ? "exclamationmark.circle.fill" : "circle")
                .foregroundStyle(item.isUrgent ? Color.red : Color.secondary)
                .accessibilityLabel(item.isUrgent ? "Urgent" : "Update")
            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 6) {
                    Text(verbatim: FeedText.title(item)).font(.caption.weight(.semibold))
                    Text(Date(timeIntervalSince1970: item.created), style: .time)
                        .font(.caption2).foregroundStyle(.secondary)
                }
                Text(verbatim: item.summary).font(.callout).lineLimit(3)
                    .textSelection(.enabled)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Spacer(minLength: 0)
            if let link = item.link, link.scheme == "https" {
                Button { NSWorkspace.shared.open(link) } label: {
                    Image(systemName: "arrow.up.right.square")
                }
                .buttonStyle(.borderless)
                .foregroundStyle(.secondary)
                .help("Open in the browser")
                .accessibilityLabel("Open in the browser")
            }
        }
    }
}

/// What may interrupt: the standing mode, or a timed quiet over it. Choosing a mode also
/// ends a timed quiet. Any surface may set it, whoever holds Stark.
struct AttentionMenu: View {
    let model: StarkModel

    var body: some View {
        let state = model.state
        let now = state.feed.attention
        HStack(spacing: 4) {
            if state.attentionOp != nil { ProgressView().controlSize(.mini) }
            Menu {
                ForEach(AttentionMode.allCases, id: \.self) { mode in
                    Button { model.setAttention(mode) } label: {
                        if now.mode == mode && !now.isTimedQuiet {
                            Label(mode.label, systemImage: "checkmark")
                        } else {
                            Text(mode.label)
                        }
                    }
                }
                Divider()
                Button("Quiet for 1 Hour") { model.quiet(for: 3600) }
                Button("Quiet for 8 Hours") { model.quiet(for: 8 * 3600) }
            } label: {
                Label(FeedText.attention(now),
                      systemImage: now.effective == .quiet ? "bell.slash" : "bell.badge")
            }
            .menuStyle(.borderlessButton)
            .fixedSize()
            .controlSize(.small)
            .disabled(!state.connection.isLive)
            .help("What may interrupt you. Under Quiet, updates wait here in silence.")
        }
    }
}

/// The unread count on Stark himself, red when something urgent waits.
struct FeedBadge: View {
    let feed: FeedView

    var body: some View {
        if let count = FeedText.badge(feed) {
            Text(count)
                .font(.caption2.weight(.bold).monospacedDigit())
                .foregroundStyle(.white)
                .padding(.horizontal, 5).padding(.vertical, 1)
                .background(feed.urgent > 0 ? Color.red : Color.gray, in: Capsule())
                .accessibilityLabel("\(feed.unread) unread updates")
        }
    }
}
