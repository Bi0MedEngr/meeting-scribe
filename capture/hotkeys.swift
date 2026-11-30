// meeting-hotkeys — system-wide shortcuts for Meeting Scribe (Carbon RegisterEventHotKey: no
// Accessibility permission needed). Prints the action name on stdout when a hotkey is pressed;
// exits when stdin closes (the app quit).
//   ⌃⌥⌘R record/stop · ⌃⌥⌘P record in person · ⌃⌥⌘M mute · ⌃⌥⌘K flag · ⌃⌥⌘J catch up
import Carbon
import Cocoa

setvbuf(stdout, nil, _IOLBF, 0)

struct HotKey { let id: UInt32; let key: Int; let action: String }
let hotKeys = [
    HotKey(id: 1, key: kVK_ANSI_R, action: "record"),
    HotKey(id: 2, key: kVK_ANSI_P, action: "inperson"),
    HotKey(id: 3, key: kVK_ANSI_M, action: "mute"),
    HotKey(id: 4, key: kVK_ANSI_K, action: "flag"),
    HotKey(id: 5, key: kVK_ANSI_J, action: "catchup"),
]

let app = NSApplication.shared
app.setActivationPolicy(.accessory)

var spec = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
InstallEventHandler(GetApplicationEventTarget(), { _, event, _ in
    var hk = EventHotKeyID()
    GetEventParameter(event, EventParamName(kEventParamDirectObject), EventParamType(typeEventHotKeyID),
                      nil, MemoryLayout<EventHotKeyID>.size, nil, &hk)
    if let k = hotKeys.first(where: { $0.id == hk.id }) { print(k.action) }
    return noErr
}, 1, &spec, nil, nil)

let mods = UInt32(cmdKey | optionKey | controlKey)
var refs: [EventHotKeyRef?] = []
for k in hotKeys {
    var ref: EventHotKeyRef?
    let st = RegisterEventHotKey(UInt32(k.key), mods, EventHotKeyID(signature: OSType(0x4D534352), id: k.id),
                                 GetApplicationEventTarget(), 0, &ref)
    if st != noErr { print("unavailable \(k.action) \(st)") }
    refs.append(ref)
}
print("ready")

Thread.detachNewThread {
    while readLine() != nil {}
    exit(0)
}
app.run()
