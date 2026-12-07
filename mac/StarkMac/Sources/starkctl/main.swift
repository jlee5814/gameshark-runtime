import Foundation

// Demo driver for a StarkMac launched with STARK_DEMO_CONTROL=1. It posts one distributed
// notification; the app runs the same panel and model code its own UI runs.
//
//   starkctl move X Y          panel origin, screen points, bottom left
//   starkctl chat open|close
//   starkctl say TEXT...       type TEXT into the chat field and send it
//   starkctl draft TEXT...     type TEXT into the chat field and leave it unsent
//   starkctl clickthrough on|off
//   starkctl reconnect
//   starkctl jackin            Jack In Here: pull Stark back from a paired device
//   starkctl mute on|off       Stark's voice on this Mac
//   starkctl hush              stop speaking now
//   starkctl replay SEQ        read an assistant row aloud again
//   starkctl updates open|close   Stark's updates in the chat card
//   starkctl ack               mark every update read (only where Stark is)
//   starkctl attention all|urgent|quiet|SECONDS   the mode, or a timed quiet
//   starkctl snapshot PATH
let args = Array(CommandLine.arguments.dropFirst())
guard let cmd = args.first else {
    FileHandle.standardError.write(Data("usage: starkctl move|chat|say|draft|memories|forget|updates|ack|attention|clickthrough|reconnect|jackin|mute|hush|replay|snapshot ...\n".utf8))
    exit(2)
}
DistributedNotificationCenter.default().postNotificationName(
    Notification.Name("dev.gameshark.starkmac.control"), object: nil,
    userInfo: ["cmd": cmd, "args": Array(args.dropFirst())], deliverImmediately: true)
