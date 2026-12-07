import Foundation
import UserNotifications

/// One OS notification the runtime has authorized. The id is the notice id, so a repeat
/// request names the same banner.
public struct SystemNotice: Equatable, Sendable, Codable {
    public var id: String
    public var kind: String
    public var title: String
    public var body: String
}

/// Hands one authorized notice to the OS. The runtime already fenced the ack.
public protocol NoticePosting: Sendable {
    func post(_ notice: SystemNotice)
}

/// A fresh ack is the one authorization to post. A replay posts nothing, and a surface
/// that does not hold presence does not ask.
public enum NoticeGate {
    public static func mayAck(holdingPresence: Bool) -> Bool { holdingPresence }
    public static func shouldPost(replayed: Bool) -> Bool { !replayed }
}

/// Presents the banner while this app is frontmost. The center has a single delegate;
/// it is installed only when no other delegate is set. The method is nonisolated because
/// the center calls it off the main actor and its arguments are not Sendable.
private final class ForegroundBanners: NSObject, UNUserNotificationCenterDelegate, @unchecked Sendable {
    static let shared = ForegroundBanners()

    nonisolated func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        completionHandler([.banner, .list, .sound])
    }
}

/// macOS and iOS local notification. A denied permission posts nothing; the ack has
/// already consumed the notice, so it is not retried. The center is not Sendable, so the
/// call stays in one nonisolated task and never crosses into the main actor.
public struct UserNoticePoster: NoticePosting {
    public init() {}

    public func post(_ notice: SystemNotice) {
        Task { await Self.deliver(notice) }
    }

    private static func deliver(_ notice: SystemNotice) async {
        let center = UNUserNotificationCenter.current()
        if center.delegate == nil {
            center.delegate = ForegroundBanners.shared
        }
        let granted = (try? await center.requestAuthorization(options: [.alert, .sound])) ?? false
        guard granted else { return }
        let content = UNMutableNotificationContent()
        content.title = notice.title
        content.body = notice.body
        try? await center.add(UNNotificationRequest(identifier: notice.id, content: content,
                                                    trigger: nil))
    }
}
