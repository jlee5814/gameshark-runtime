import Foundation

/// Stark's updates on a surface (Phase 4.5A). The runtime owns all of it: what is in the
/// feed, what may interrupt, and whether an interruption already happened. A surface
/// renders the view, claims an offer only through feed_announce, and speaks only what
/// that claim returns.
public struct FeedItem: Codable, Equatable, Sendable, Identifiable {
    public var id: Int
    public var kind: String
    /// urgent or normal; the runtime fixes it per kind.
    public var priority: String
    public var repo: String
    public var pr: Int
    /// For the eye only: it may carry text a third party wrote. Never spoken.
    public var summary: String
    /// A short phrase the runtime composed, such as "CI test concluded failure".
    public var reason: String
    /// Empty or absent when the update has no page of its own; see link.
    public var url: String?
    public var created: Double
    public var read: Bool
    /// Some surface already claimed this update's one interruption.
    public var announced: Bool
    /// The runtime's offer: may interrupt, unread, unclaimed, and not lapsed. It does not
    /// say who may take the offer; feed_announce decides.
    public var interrupt: Bool

    public var isUrgent: Bool { priority == "urgent" }
    /// Where the update points, when it points anywhere: the runtime sends "" for none.
    public var link: URL? { url.flatMap { $0.isEmpty ? nil : URL(string: $0) } }

    public init(id: Int, kind: String, priority: String, repo: String, pr: Int,
                summary: String, reason: String, url: String? = nil, created: Double = 0,
                read: Bool = false, announced: Bool = false, interrupt: Bool = false) {
        self.id = id
        self.kind = kind
        self.priority = priority
        self.repo = repo
        self.pr = pr
        self.summary = summary
        self.reason = reason
        self.url = url
        self.created = created
        self.read = read
        self.announced = announced
        self.interrupt = interrupt
    }
}

/// How much of the feed may interrupt.
public enum AttentionMode: String, Codable, Equatable, Sendable, CaseIterable {
    case all, urgent, quiet

    /// An unknown mode from a newer runtime reads as quiet: when in doubt, stay silent.
    public init(from decoder: Decoder) throws {
        let raw = try decoder.singleValueContainer().decode(String.self)
        self = AttentionMode(rawValue: raw) ?? .quiet
    }

    /// What a control calls the mode.
    public var label: String {
        switch self {
        case .all: "Everything"
        case .urgent: "Urgent only"
        case .quiet: "Quiet"
        }
    }
}

/// The runtime's attention row: the standing mode, and what applies now (a timed quiet
/// lies over the standing mode until quietUntil).
public struct AttentionState: Codable, Equatable, Sendable {
    public var mode: AttentionMode
    public var effective: AttentionMode
    /// Wall clock seconds when a timed quiet ends; nil when none is in force.
    public var quietUntil: Double?

    public static let standard = AttentionState(mode: .urgent, effective: .urgent)

    /// A timed quiet lies over the standing mode right now.
    public var isTimedQuiet: Bool { quietUntil != nil && effective == .quiet }

    public init(mode: AttentionMode, effective: AttentionMode, quietUntil: Double? = nil) {
        self.mode = mode
        self.effective = effective
        self.quietUntil = quietUntil
    }
}

/// The whole feed view, as feed returns it and feed pushes carry it. Counts cover every
/// unread update; items hold at most the newest 50, oldest first.
public struct FeedView: Codable, Equatable, Sendable {
    public var unread: Int
    public var urgent: Int
    public var items: [FeedItem]
    public var attention: AttentionState

    public static let empty = FeedView(unread: 0, urgent: 0, items: [], attention: .standard)

    public init(unread: Int, urgent: Int, items: [FeedItem], attention: AttentionState) {
        self.unread = unread
        self.urgent = urgent
        self.items = items
        self.attention = attention
    }

    /// The ids the runtime offers for interruption right now.
    public var offered: [Int] { items.filter(\.interrupt).map(\.id) }
}

/// The snapshot's feed summary: counts only.
struct FeedCounts: Decodable, Equatable, Sendable {
    var unread: Int
    var urgent: Int
}

/// One interruption this surface won: the updates feed_announce returned for one claim.
/// The runtime grants each update to one claim only, so this is spoken once or never.
public struct Announcement: Equatable, Sendable, Identifiable {
    /// The claim's op id.
    public var id: String
    /// The claimed updates that are in the current view, oldest first.
    public var items: [FeedItem]
    /// How many updates the claim returned; it can exceed items when the view is cut.
    public var count: Int

    public init(id: String, items: [FeedItem], count: Int) {
        self.id = id
        self.items = items
        self.count = count
    }
}

/// A mode change waiting for the runtime's answer. One at a time: a newer choice replaces
/// an unsent one.
public struct AttentionOp: Equatable, Sendable {
    public enum Change: Equatable, Sendable {
        case mode(AttentionMode)
        /// A timed quiet over the standing mode, in seconds.
        case quiet(seconds: Double)
    }

    public var id: String
    public var change: Change
}

struct FeedAckResult: Decodable {
    var acked: Int
    var unread: Int
    var urgent: Int
}

struct FeedAnnounceResult: Decodable {
    var announce: [Int]
    var replayed: Bool
}

struct AttentionSetResult: Decodable {
    var attention: AttentionState
    var replayed: Bool
}

public enum FeedText {
    /// What Stark says for one interruption. Built from repo, pr, and reason only: summary
    /// may hold a stranger's words, and those are never read aloud.
    public static func line(_ a: Announcement) -> String {
        guard let lead = a.items.first(where: \.isUrgent) ?? a.items.last else {
            return a.count == 1 ? "One new update." : "\(a.count) new updates."
        }
        let one = "\(name(lead.repo)) \(lead.pr): \(lead.reason)."
        if a.count <= 1 { return one }
        return "\(a.count) updates. \(lead.isUrgent ? "Most urgent" : "Latest"): \(one)"
    }

    /// owner/name reads as name.
    static func name(_ repo: String) -> String {
        repo.split(separator: "/").last.map(String.init) ?? repo
    }

    public static func badge(_ v: FeedView) -> String? {
        v.unread == 0 ? nil : (v.unread > 99 ? "99+" : "\(v.unread)")
    }

    /// A row's heading: where the update came from.
    public static func title(_ item: FeedItem) -> String {
        "\(name(item.repo)) #\(item.pr)"
    }

    /// What may interrupt now, for a control's label: the standing mode, or the hour a
    /// timed quiet ends.
    public static func attention(_ a: AttentionState) -> String {
        guard a.isTimedQuiet, let until = a.quietUntil else { return a.effective.label }
        let end = Date(timeIntervalSince1970: until)
        return "Quiet until " + end.formatted(date: .omitted, time: .shortened)
    }
}
