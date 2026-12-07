import Foundation
import Testing
@testable import StarkKit

/// Against the real runtime: `uv run python stark.py run` on a fresh database, driven over
/// the real Unix socket. Enabled by STARK_INTEGRATION=1 (needs uv); CI's swift job sets it.
@Suite(.serialized, .enabled(if: ProcessInfo.processInfo.environment["STARK_INTEGRATION"] == "1"))
final class IntegrationTests {
    let dir: URL
    let prototype: URL
    var daemon: Process?

    init() throws {
        // A short directory: sun_path holds 104 bytes on macOS.
        dir = URL(fileURLWithPath: "/tmp/stark-it-\(getpid())-\(UInt32.random(in: 0...UInt32.max))")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true,
                                                attributes: [.posixPermissions: 0o700])
        prototype = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("prototype")
    }

    deinit {
        daemon?.terminate()
        daemon?.waitUntilExit()
        try? FileManager.default.removeItem(at: dir)
    }

    static let fake = ["--fake-model", "--fake-delay", "0.3"]

    func startDaemon(_ extra: [String] = [], model: [String] = IntegrationTests.fake) throws {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        p.arguments = ["uv", "run", "python", "stark.py", "--db", dir.appendingPathComponent("runtime.db").path,
                       "--interval", "1", "run"] + model + extra
        p.currentDirectoryURL = prototype
        var env = Self.cleanEnvironment()
        env["GAMESHARK_TRANSPORT"] = "tests.file_transport:make"
        env["GAMESHARK_FIXTURE"] = dir.appendingPathComponent("github.json").path
        p.environment = env
        p.standardOutput = FileHandle(forWritingAtPath: "/dev/null")
        p.standardError = p.standardOutput
        try p.run()
        daemon = p
        #expect(eventually(30) { FileManager.default.fileExists(atPath: sockPath) })
    }

    /// The shell's environment without settings that would contradict a test's own: each
    /// test names its model, and its socket belongs beside its own database.
    static func cleanEnvironment() -> [String: String] {
        ProcessInfo.processInfo.environment.filter { key, _ in
            !key.hasPrefix("GAMESHARK_INFERENCE_")
                && !["GITHUB_TOKEN", "STARK_SOCKET", "STARK_TOKEN", "GAMESHARK_DB"].contains(key)
        }
    }

    func stopDaemon() {
        daemon?.terminate()               // SIGTERM: drain and release the lease
        daemon?.waitUntilExit()
        daemon = nil
    }

    /// The daemon's default: gateway/stark.sock beside the database.
    var sockPath: String { dir.appendingPathComponent("gateway/stark.sock").path }

    func client() -> GatewayClient {
        // Told only the socket, the client finds the token beside it, as stark.py writes it.
        var cfg = ClientConfig.fromEnvironment(["STARK_SOCKET": sockPath])
        cfg.backoff = Backoff(base: 0.05, cap: 0.5)
        return GatewayClient(config: cfg)
    }

    func rows(_ c: GatewayClient, role: String) -> [Row] { c.state.rows.filter { $0.role == role } }

    @Test func conversationSurvivesDisconnectRestartAndRejectsObsoleteWrites() throws {
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        try Data("{}".utf8).write(to: dir.appendingPathComponent("github.json"))
        try startDaemon()
        let c = client()
        c.start()
        defer { c.stop() }
        #expect(eventually(15) { c.state.connection == .live })
        let uuid = try #require(c.state.identity?.uuid)

        // Send; the inference reply lands while the client stays responsive.
        c.send("hello from swift")
        #expect(eventually(10) { self.rows(c, role: "assistant").count == 1 })

        // Disconnect and reconnect: same rows, no duplicates.
        let before = c.state.rows
        c.reconnectNow()
        #expect(eventually(10) { c.state.connection == .live })
        #expect(c.state.rows == before)

        // An obsolete presence generation writes nothing.
        c.send("from the past", presenceGen: 0)
        #expect(eventually(5) { c.state.outbox.contains { $0.status == .rejected(code: "stale_presence") } })

        // Restart the runtime: Stark comes back with the same identity and conversation.
        stopDaemon()
        #expect(eventually(10) { !c.state.connection.isLive })
        try startDaemon()
        #expect(eventually(30) { c.state.connection == .live })
        #expect(c.state.identity?.uuid == uuid)
        #expect(rows(c, role: "user").map(\.content) == ["hello from swift"])
        c.send("after restart")
        #expect(eventually(10) { self.rows(c, role: "assistant").count == 2 })
        let seqs = c.state.rows.map(\.seq)
        #expect(seqs == Array(0..<seqs.count))       // contiguous, no duplicate
        stopDaemon()
    }

    /// Phase 4.1: a model that never answers leaves no fabricated reply. The runtime says
    /// it is waiting for the model and why, and the Swift client reads it as such.
    @Test func anUnreachableModelShowsWaitingAndNoReply() throws {
        try Data("{}".utf8).write(to: dir.appendingPathComponent("github.json"))
        try startDaemon(model: ["--inference-url", "http://127.0.0.1:9/v1", "--model", "absent",
                                "--model-cooldown", "0.5"])
        let c = client()
        c.start()
        defer { c.stop() }
        #expect(eventually(15) { c.state.connection == .live })
        #expect(c.state.model == ModelInfo(provider: "local", model: "absent", locality: "local",
                                           fake: false))
        c.send("is anyone there?")
        #expect(eventually(30) { c.state.reply?.state == "waiting" })
        #expect(c.state.reply?.caption.hasPrefix("Waiting for the model") == true)
        #expect(rows(c, role: "assistant").isEmpty)
        #expect(!c.state.canRetryReply)                    // waiting retries by itself
        stopDaemon()
    }

    /// Phase 4.2: a fact saved with a typed command survives a runtime restart, never
    /// becomes a chat row, and a forget keeps it gone after the next restart too.
    @Test func savedMemorySurvivesRestartAndForgetSticks() throws {
        try Data("{}".utf8).write(to: dir.appendingPathComponent("github.json"))
        try startDaemon()
        let c = client()
        c.start()
        defer { c.stop() }
        #expect(eventually(15) { c.state.connection == .live && c.state.memoryAvailable })
        if let cmd = MemoryCommand.parse("/remember Parked on level 3"),
           case .remember(let fact) = cmd {
            c.remember(fact)
        }
        #expect(eventually(10) { c.state.memories.map(\.content) == ["Parked on level 3"] })
        #expect(!c.state.rows.contains { $0.content.contains("Parked") })

        stopDaemon()
        try startDaemon()
        #expect(eventually(30) { c.state.connection == .live })
        #expect(eventually(10) { c.state.memories.map(\.content) == ["Parked on level 3"] })
        let m = c.state.memories[0]
        c.correctMemory(id: m.id, revision: m.revision, text: "Parked on level 4")
        #expect(eventually(10) { c.state.memories.first?.revision == 2 })
        c.forgetMemory(id: m.id)
        #expect(eventually(10) { c.state.memories.isEmpty })
        #expect(c.state.memoryNotice == MemoryText.forgotten(historyMentions: 0))

        stopDaemon()
        try startDaemon()
        #expect(eventually(30) { c.state.connection == .live })
        Thread.sleep(forTimeInterval: 0.3)
        #expect(c.state.memories.isEmpty)
        stopDaemon()
    }

    @Test func theGymLoadoutFollowsChatAndSurvivesRestart() throws {
        try Data("{}".utf8).write(to: dir.appendingPathComponent("github.json"))
        try startDaemon()
        let c = client()
        c.start()
        defer { c.stop() }
        #expect(eventually(15) { c.state.connection == .live && c.state.loadoutAvailable })
        #expect(c.state.shownLoadout == .standard)
        c.send("I'll be at the gym later")
        #expect(eventually(10) { self.rows(c, role: "assistant").count == 1 })
        #expect(c.state.shownLoadout == .standard)
        c.send("I'm at the gym")
        #expect(eventually(10) { c.state.shownLoadout == .gym })
        c.setLoadout(.standard)
        #expect(eventually(10) { c.state.loadout.pinned == .standard && c.state.loadoutOp == nil })

        stopDaemon()
        try startDaemon()
        #expect(eventually(30) { c.state.connection == .live })
        #expect(eventually(10) {
            c.state.loadout == LoadoutState(effective: .standard, inferred: .gym, pinned: .standard,
                                            inferredSeq: c.state.loadout.inferredSeq)
        })
        c.setLoadout(nil)
        #expect(eventually(10) { c.state.shownLoadout == .gym && c.state.loadoutOp == nil })
        stopDaemon()
    }

    /// `stark.py <args>` against this test's database, as an operator runs it.
    func stark(_ args: [String]) throws {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        p.arguments = ["uv", "run", "python", "stark.py", "--db",
                       dir.appendingPathComponent("runtime.db").path] + args
        p.currentDirectoryURL = prototype
        var env = Self.cleanEnvironment()
        env["GAMESHARK_TRANSPORT"] = "tests.file_transport:make"
        env["GAMESHARK_FIXTURE"] = dir.appendingPathComponent("github.json").path
        p.environment = env
        p.standardOutput = FileHandle(forWritingAtPath: "/dev/null")
        p.standardError = p.standardOutput
        try p.run()
        p.waitUntilExit()
        #expect(p.terminationStatus == 0)
    }

    /// The feed end to end (Phase 4.5A): the real monitor files two updates, the real
    /// runtime offers one for interruption and grants it to this surface once, and none of
    /// it enters the conversation.
    @Test func aFailedCheckIsClaimedOnceStaysOutOfTheChatAndSurvivesRestart() throws {
        let stamp = ISO8601DateFormatter().string(from: Date())
        let github: [String: Any] = [
            "check_runs": [["id": 1, "name": "test", "status": "completed",
                            "conclusion": "failure", "completed_at": stamp,
                            "html_url": "https://github.test/ci/1"]],
            "reviews": [["id": 1, "state": "APPROVED", "body": "", "submitted_at": stamp,
                         "user": ["login": "alice", "type": "User"]]]]
        try JSONSerialization.data(withJSONObject: github)
            .write(to: dir.appendingPathComponent("github.json"))
        try stark(["watch", "acme/widget#42", "--backfill"])
        try startDaemon()
        let c = client()
        c.setInterruptible(true)                  // this surface's voice is ready
        c.start()
        defer { c.stop() }
        #expect(eventually(15) { c.state.connection == .live && c.state.feedAvailable })
        #expect(eventually(15) { c.state.feed.unread == 2 && c.state.feed.urgent == 1 })
        // Under the standing mode only the failure may interrupt.
        #expect(eventually(10) { c.state.announcement != nil })
        let a = try #require(c.state.announcement)
        #expect(a.count == 1 && a.items.map(\.kind) == ["ci_failure"])
        #expect(FeedText.line(a) == "widget 42: CI test concluded failure.")
        #expect(eventually(10) {
            c.state.feed.items.first(where: { $0.kind == "ci_failure" })?.announced == true
        })
        #expect(c.state.feed.offered.isEmpty)
        #expect(c.state.rows.allSatisfy { $0.role == "system" })   // an update is not a message

        stopDaemon()
        try startDaemon()
        #expect(eventually(30) { c.state.connection == .live })
        Thread.sleep(forTimeInterval: 2.5)        // more polls: nothing is filed or offered again
        #expect(c.state.connection == .live && c.state.feed.unread == 2)
        #expect(c.state.feed.offered.isEmpty && c.state.announcement?.id == a.id)

        c.ackFeed()
        #expect(eventually(10) { c.state.feed.unread == 0 && c.state.feed.items.isEmpty })
        c.quiet(for: 3600)
        #expect(eventually(10) {
            c.state.feed.attention.effective == .quiet && c.state.attentionOp == nil
        })
        #expect(c.state.feed.attention.mode == .urgent)
        #expect(c.state.feed.attention.quietUntil != nil)
        stopDaemon()
    }

    // MARK: paired device over the LAN gateway

    var lanInfo: URL { dir.appendingPathComponent("gateway/stark.sock.lan.json") }

    func lanPort() throws -> UInt16 {
        struct Info: Decodable { var port: UInt16 }
        return try JSONDecoder().decode(Info.self, from: Data(contentsOf: lanInfo)).port
    }

    /// `stark.py pair --json`, exactly as an operator runs it.
    func pairingLink() throws -> PairingLink {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        p.arguments = ["uv", "run", "python", "stark.py", "--db",
                       dir.appendingPathComponent("runtime.db").path, "pair", "--name",
                       "Swift Phone", "--json", "--address", "127.0.0.1"]
        p.currentDirectoryURL = prototype
        p.environment = Self.cleanEnvironment()
        let out = Pipe()
        p.standardOutput = out
        p.standardError = FileHandle(forWritingAtPath: "/dev/null")
        try p.run()
        p.waitUntilExit()
        struct Printed: Decodable { var link: String }
        let printed = try JSONDecoder().decode(Printed.self,
                                               from: out.fileHandleForReading.readDataToEndOfFile())
        return try #require(PairingLink(printed.link))
    }

    /// A runtime that stops reading (frozen with SIGSTOP, as a peer behind a vanished
    /// interface looks from the phone) fills the socket buffers. A send must then give up
    /// within the transport's timeout instead of holding its caller forever.
    @Test func aSendToARuntimeThatStopsReadingGivesUpWithinItsTimeout() throws {
        try Data("{}".utf8).write(to: dir.appendingPathComponent("github.json"))
        try startDaemon(["--lan", "--lan-port", "0"])
        #expect(eventually(30) { FileManager.default.fileExists(atPath: self.lanInfo.path) })
        struct Info: Decodable { var port: UInt16; var pin: String; var pid: Int32 }
        let info = try JSONDecoder().decode(Info.self, from: Data(contentsOf: lanInfo))
        let pin = try #require(Data(hex: info.pin))
        let t = try TLSTransport(host: "127.0.0.1", port: info.port, pin: pin, timeout: 2)
        #expect(kill(info.pid, SIGSTOP) == 0)               // the runtime, not uv
        defer {
            t.close()
            kill(info.pid, SIGCONT)
        }

        let outcome = Locked<Error?>(nil)
        let done = DispatchSemaphore(value: 0)
        let frame = Data(count: 256 * 1024)
        Thread {
            do {
                for _ in 0..<1024 { try t.send(frame) }     // 256 MiB: far past any buffer
            } catch {
                outcome.value = error
            }
            done.signal()
        }.start()
        #expect(done.wait(timeout: .now() + 15) == .success,
                "send waited past its timeout on a runtime that stopped reading")
        #expect(outcome.value as? TransportFailure == .io(ETIMEDOUT))
    }

    @Test func pairedPhoneJacksInAndOutOverPinnedTLS() throws {
        try Data("{}".utf8).write(to: dir.appendingPathComponent("github.json"))
        try startDaemon(["--lan", "--lan-port", "0"])
        #expect(eventually(30) { FileManager.default.fileExists(atPath: self.lanInfo.path) })
        let link = try pairingLink()
        #expect(link.port == (try lanPort()))

        // A wrong pin fails the TLS handshake before any frame.
        #expect(throws: TransportFailure.pinMismatch) {
            try TLSTransport(host: "127.0.0.1", port: link.port, pin: Data(count: 32))
        }

        let signer = SoftwareSigner()
        let cred = try Pairing.run(link: link, name: "Swift Phone", signer: signer)
        #expect(cred.surface.hasPrefix("pocket-"))
        #expect(throws: Pairing.Failure.refused("auth_failed")) {     // a link works once
            try Pairing.run(link: link, name: "Again", signer: SoftwareSigner())
        }

        let mac = client()
        let phone = GatewayClient(config: ClientConfig(
            device: DeviceEndpoint(credential: cred, signer: signer),
            backoff: Backoff(base: 0.05, cap: 0.5), clientName: "StarkKitTests"))
        mac.start()
        phone.start()
        defer { mac.stop(); phone.stop() }
        #expect(eventually(15) { mac.state.connection == .live && phone.state.connection == .live })
        #expect(phone.state.identity?.uuid == mac.state.identity?.uuid)
        #expect(!phone.state.isActiveSurface)

        // Jack In from the phone: the Mac plays ready_out, the phone acks, both see it.
        phone.jack(.here)
        #expect(eventually(10) {
            phone.state.isActiveSurface && phone.state.handoff == nil && !mac.state.isActiveSurface
        })
        phone.send("from my pocket")
        #expect(eventually(10) { self.rows(mac, role: "assistant").count == 1 })
        #expect(eventually(5) { phone.state.rows == mac.state.rows })

        // Jack Out: Stark goes home; the Mac writes again under the new generation.
        phone.jack(.home)
        #expect(eventually(10) {
            mac.state.isActiveSurface && mac.state.handoff == nil && !phone.state.isActiveSurface
        })
        mac.send("back on the Mac")
        #expect(eventually(10) { self.rows(phone, role: "assistant").count == 2 })
        #expect(eventually(5) { phone.state.rows == mac.state.rows })
        #expect(rows(mac, role: "user").map(\.content) == ["from my pocket", "back on the Mac"])
        stopDaemon()
    }
}
