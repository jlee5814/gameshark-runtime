import Foundation
import Observation

/// Stark's voice on one surface: feeds published states to SpeechMachine and carries out
/// its effects on an engine and a store. It holds no GatewayClient, so speech can never
/// send a command, write memory, or start inference.
///
/// It also speaks the updates the runtime let this surface interrupt for (Phase 4.5A): a
/// ClientState.announcement, through NoticeMachine, fitted around replies. The claim
/// itself is the client's; the app forwards canAnnounce to GatewayClient.setInterruptible
/// so a surface that could not speak never claims.
@MainActor @Observable
public final class SpeechCoordinator {
    /// The row being read aloud; nil when Stark is silent.
    public private(set) var speakingSeq: Int?
    public private(set) var settings: VoiceSettings
    /// Replay is offered only where Stark could speak on his own.
    public private(set) var canReplay = false
    /// An update's line is being read aloud (never a row: speakingSeq stays nil for it).
    public private(set) var speakingNotice = false
    /// This surface could speak an update now: armed and not muted. The app forwards it
    /// to GatewayClient.setInterruptible, which gates the claim.
    public private(set) var canAnnounce = false
    /// Stark is talking: a reply or an update. What Stop and a tap on him act on.
    public var isSpeaking: Bool { speakingSeq != nil || speakingNotice }
    /// Called whenever canAnnounce changes, whatever changed it (presence, mute, the
    /// microphone, leaving the screen). The app's whole wiring is to hand the value to
    /// GatewayClient.setInterruptible.
    @ObservationIgnored public var onCanAnnounce: ((Bool) -> Void)?

    @ObservationIgnored private var machine: SpeechMachine
    @ObservationIgnored private var notices = NoticeMachine()
    @ObservationIgnored private let engine: any SpeechEngine
    @ObservationIgnored private let store: any SpeechStore
    /// Diagnostic lines (SpeechDiagnostic): ids and reasons, never a row's text.
    @ObservationIgnored private let trace: Trace?
    /// The last published state, re-applied when the microphone closes so replay returns
    /// at once instead of on the next publish.
    @ObservationIgnored private var lastState: ClientState?

    public init(engine: any SpeechEngine, store: any SpeechStore, trace: Trace? = nil) {
        self.engine = engine
        self.store = store
        self.trace = trace
        let saved = store.data(SpeechLedger.settingsKey)
            .flatMap { try? JSONDecoder().decode(VoiceSettings.self, from: $0) }
        let v = (saved ?? VoiceSettings()).clamped()
        settings = v
        machine = SpeechMachine(muted: v.muted)
        engine.onFinish = { [weak self] id in self?.apply(.finished(id)) }
        engine.onInterrupt = { [weak self] in self?.apply(.interrupted, cause: .audio) }
        log(.ready(muted: v.muted, voice: v.voiceIdentifier))
    }

    public func observe(_ s: ClientState) {
        // Keep the newest state only: a late, older one is ignored by the machine and must
        // not be what re-arms speech when the microphone closes.
        if s.revision >= lastState?.revision ?? Int.min { lastState = s }
        apply(.state(s))
    }

    public func setMuted(_ muted: Bool) {
        update { $0.muted = muted }
    }

    public func toggleMute() { setMuted(!settings.muted) }

    public func replay(seq: Int) { apply(.replay(seq)) }

    /// Off screen, Stark is silent; on return, replies that landed meanwhile stay unspoken.
    public func setSuspended(_ hidden: Bool) { apply(.setSuspended(hidden)) }

    /// Push to talk holds Stark silent while the microphone is open. Replies that arrive
    /// meanwhile are never spoken on their own afterwards; nothing resumes.
    public func setListening(_ on: Bool) {
        apply(.setListening(on))
        if !on, let s = lastState { apply(.state(s)) }
    }

    /// Stop button and avatar tap.
    public func stop() { apply(.stop, cause: .user) }

    /// The user sent another message: Stark stops talking over them.
    public func userSent() { apply(.stop, cause: .send) }

    /// The audio output went away outside the engine's view (the Mac going to sleep).
    public func interrupted() { apply(.interrupted, cause: .system) }

    public func update(_ change: (inout VoiceSettings) -> Void) {
        var v = settings
        change(&v)
        v = v.clamped()
        guard v != settings else { return }
        settings = v
        if let blob = try? JSONEncoder().encode(v) { store.setData(blob, SpeechLedger.settingsKey) }
        if v.muted != machine.muted { apply(.setMuted(v.muted)) }
    }

    private func apply(_ e: SpeechMachine.Event, cause: SpeechDiagnostic.Cause? = nil) {
        let store = self.store
        let before = machine
        let fx = machine.step(e, load: { store.integer($0) })
        if trace != nil { explain(e, before: before, cause: cause) }
        var replySpoke = false
        for f in fx {
            switch f {
            case .persist(let key, let seq):
                store.setInteger(seq, key)
            case .stopEngine:
                engine.stop()
            case .speak(let id, let text):
                if trace != nil {
                    let origin: SpeechDiagnostic.Origin
                    if case .replay = e { origin = .replay } else { origin = .auto }
                    log(.accepted(id, origin: origin, chars: text.count))
                }
                replySpoke = true
                engine.speak(Utterance(id: id, text: text, voice: settings))
            }
        }
        announce(e, replySpoke: replySpoke)
        speakingSeq = machine.speaking?.seq
        speakingNotice = notices.speaking != nil
        canReplay = machine.isArmed
        let could = machine.isArmed && !machine.muted
        if could != canAnnounce {
            canAnnounce = could
            onCanAnnounce?(could)
        }
    }

    /// The update line, after the reply machine has had the event: replies come first.
    private func announce(_ e: SpeechMachine.Event, replySpoke: Bool) {
        if replySpoke { notices.replyStarted() }        // the engine replaced the line
        let armed = machine.isArmed, muted = machine.muted, busy = machine.speaking != nil
        let fx: [NoticeMachine.Effect]
        switch e {
        case .state(let s):
            // A state older than one already seen is not news here either.
            guard s.revision >= lastState?.revision ?? Int.min else { return }
            fx = notices.observe(s.announcement, armed: armed, muted: muted, busy: busy)
        case .finished(let id):
            fx = notices.finished(id, armed: armed, muted: muted, busy: busy)
        case .stop, .interrupted:
            fx = notices.silence()
        case .setMuted(let on), .setSuspended(let on), .setListening(let on):
            fx = on ? notices.silence() : []
        case .replay:
            fx = []
        }
        if let why = notices.lastDrop { log(.noticeDropped(why)) }
        for f in fx {
            switch f {
            case .stopEngine:
                engine.stop()
            case .speak(let id, let text):
                log(.accepted(id, origin: .auto, chars: text.count))
                engine.speak(Utterance(id: id, text: text, voice: settings))
            }
        }
    }

    /// Logs what one step decided, comparing the machine before and after; gate lines
    /// appear only on a change, so a steady stream of states logs nothing.
    private func explain(_ e: SpeechMachine.Event, before: SpeechMachine,
                         cause: SpeechDiagnostic.Cause?) {
        if let cause { log(.stopped(cause, playing: before.speaking ?? notices.speaking)) }
        switch e {
        case .setMuted(let m) where m != before.muted:
            log(.muted(m))
        case .setSuspended(let s) where s != before.suspended:
            log(.suspended(s))
        case .setListening(let l) where l != before.listening:
            log(.listening(l))
        case .finished(let id):
            log(before.speaking == id || notices.speaking == id ? .finished(id) : .staleFinish(id))
        default:
            break
        }
        switch machine.lastDecision {
        case .skippedMuted(let seq): log(.skippedMuted(seq: seq))
        case .replayRejected(let seq, let why): log(.rejected(seq: seq, why))
        case nil: break
        }
        guard machine.gate != before.gate else { return }
        switch machine.gate {
        case .armed(let k):
            log(.armed(agent: k.uuid, surface: k.surface, generation: k.generation,
                       handled: machine.handled))
        case .disarmed(let why):
            log(.disarmed(why))
        }
    }

    private func log(_ d: SpeechDiagnostic) { trace?(d.line) }
}
