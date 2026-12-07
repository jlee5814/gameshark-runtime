import Foundation

/// When Stark speaks up about an update, as a pure state machine beside SpeechMachine.
///
/// It decides nothing about who may interrupt or how often: the runtime granted this
/// surface an Announcement (feed_announce), once, and that is the only thing this machine
/// ever speaks. It only fits the line around Stark's replies:
///
/// - an announcement is spoken once, when it first appears, and only while the reply
///   machine is armed and unmuted; one that appears otherwise is dropped, not kept;
/// - it never talks over a reply: it waits for the reply to end, and a reply that starts
///   while it is speaking replaces it;
/// - Stop, mute, a new user message, the microphone, leaving the screen, and losing
///   presence all end it and drop anything waiting. Nothing resumes.
///
/// Dropped means never spoken. The update itself stays unread in the feed.
public struct NoticeMachine: Sendable {
    /// The utterance channel for updates; a reply's channel is its conversation id.
    public static let channel = "stark:feed"

    public enum Effect: Equatable, Sendable {
        case stopEngine
        case speak(Utterance.ID, String)
    }

    /// Why an announcement was not spoken; read only by diagnostics.
    public enum Drop: Equatable, Sendable {
        case disarmed, muted, silenced
    }

    /// The announcement last seen, spoken or not. Never spoken again.
    public private(set) var seen: String?
    /// A line waiting for a reply to finish.
    public private(set) var held: String?
    public private(set) var speaking: Utterance.ID?
    public private(set) var lastDrop: Drop?
    private var token = 0

    public init() {}

    public static func isNotice(_ id: Utterance.ID) -> Bool { id.conversation == channel }

    /// A published state. armed and muted are the reply machine's; busy means a reply is
    /// being read now.
    public mutating func observe(_ a: Announcement?, armed: Bool, muted: Bool,
                                 busy: Bool) -> [Effect] {
        lastDrop = nil
        var fx: [Effect] = []
        if !armed { fx += silence(.disarmed) }
        guard let a, a.id != seen else { return fx }
        seen = a.id
        guard armed else {
            lastDrop = .disarmed
            return fx
        }
        guard !muted else {
            lastDrop = .muted
            return fx
        }
        let line = FeedText.line(a)
        if busy || speaking != nil {
            held = line                     // the newest waiting line wins
            return fx
        }
        return fx + say(line)
    }

    /// A reply began on the engine, which replaces whatever was playing.
    public mutating func replyStarted() {
        speaking = nil
    }

    /// An utterance ended. A waiting line goes out once nothing is playing.
    public mutating func finished(_ id: Utterance.ID, armed: Bool, muted: Bool,
                                  busy: Bool) -> [Effect] {
        lastDrop = nil
        if speaking == id { speaking = nil }
        guard let line = held, !busy, speaking == nil else { return [] }
        held = nil
        guard armed, !muted else {
            lastDrop = armed ? .muted : .disarmed
            return []
        }
        return say(line)
    }

    /// Stop, mute, a new user message, the microphone, or leaving the screen.
    public mutating func silence() -> [Effect] {
        lastDrop = nil
        return silence(.silenced)
    }

    private mutating func silence(_ why: Drop) -> [Effect] {
        if held != nil { lastDrop = why }
        held = nil
        guard speaking != nil else { return [] }
        speaking = nil
        return [.stopEngine]
    }

    private mutating func say(_ line: String) -> [Effect] {
        token += 1
        let id = Utterance.ID(conversation: Self.channel, seq: token, token: token)
        speaking = id
        return [.speak(id, line)]
    }
}
