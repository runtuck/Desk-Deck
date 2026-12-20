// Desk Deck Helper: a small menu bar app with two jobs.
//
// 1. Menu bar app (launched with no arguments): turn Desk Deck on or off (the same as `desk-deck on` / `off`), and a
//    Settings window for pairing (QR code + code), paired phones, home network, buttons and Claude Code. Settings
//    talks to Desk Deck's local-only /admin/api on 127.0.0.1, so it works only while Desk Deck is on.
// 2. Window raiser (launched by Desk Deck as its own short-lived instance):
//      open -n -g "Desk Deck Helper.app" --args raise "<window title>" <result file>
//    brings one of the Claude app's windows forward by pressing its item in Claude's Window menu, which also
//    reaches project windows that are full screen in another Space. The result file gets "ok", "untrusted" or
//    "error: ..." so Desk Deck can fall back. Launching it with `open` makes macOS treat it as its own app, so the
//    Accessibility permission belongs to this helper alone, not to Python or anything else.
import AppKit
import ApplicationServices
import CoreImage
import ServiceManagement
import SwiftUI
import UniformTypeIdentifiers

let claudeBundle = "com.anthropic.claudefordesktop"
let agentLabel = "com.deskdeck.agent"
let agentPlist = NSHomeDirectory() + "/Library/LaunchAgents/\(agentLabel).plist"
let args = Array(CommandLine.arguments.dropFirst()).filter { !$0.hasPrefix("-psn_") }

// ---------- window raiser ----------

func finish(_ text: String, _ path: String?) -> Never {
    if let path = path, path.hasPrefix(NSTemporaryDirectory()) || path.hasPrefix("/private/tmp/") || path.hasPrefix("/tmp/") {
        try? text.write(toFile: path, atomically: true, encoding: .utf8)
    }
    exit(text == "ok" ? 0 : 1)
}

func attr(_ el: AXUIElement, _ name: String) -> AnyObject? {
    var value: AnyObject?
    return AXUIElementCopyAttributeValue(el, name as CFString, &value) == .success ? value : nil
}

func children(_ el: AXUIElement) -> [AXUIElement] {
    return (attr(el, kAXChildrenAttribute) as? [AXUIElement]) ?? []
}

func title(_ el: AXUIElement) -> String {
    return (attr(el, kAXTitleAttribute) as? String) ?? ""
}

func raise(_ window: String, _ resultPath: String?) -> Never {
    guard AXIsProcessTrusted() else { finish("untrusted", resultPath) }
    guard let app = NSRunningApplication.runningApplications(withBundleIdentifier: claudeBundle).first else {
        finish("error: Claude is not running", resultPath)
    }
    let appEl = AXUIElementCreateApplication(app.processIdentifier)
    guard let barObj = attr(appEl, kAXMenuBarAttribute) else { finish("error: no menu bar", resultPath) }
    let bar = barObj as! AXUIElement
    guard let windowMenu = children(bar).first(where: { title($0) == "Window" }),
          let menu = children(windowMenu).first else { finish("error: no Window menu", resultPath) }
    guard let item = children(menu).first(where: { title($0) == window }) else {
        finish("error: no window named \(window)", resultPath)
    }
    guard AXUIElementPerformAction(item, kAXPressAction as CFString) == .success else {
        finish("error: press failed", resultPath)
    }
    app.activate()
    finish("ok", resultPath)
}

if args.first == "raise" {
    guard args.count >= 2 else { finish("error: usage", nil) }
    raise(args[1], args.count >= 3 ? args[2] : nil)
}

// ---------- menu bar switch ----------

@discardableResult
func launchctl(_ arguments: [String]) -> Int32 {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/bin/launchctl")
    p.arguments = arguments
    p.standardOutput = FileHandle.nullDevice
    p.standardError = FileHandle.nullDevice
    do { try p.run(); p.waitUntilExit(); return p.terminationStatus } catch { return -1 }
}

let domain = "gui/\(getuid())"

func isRunning() -> Bool {
    return launchctl(["print", "\(domain)/\(agentLabel)"]) == 0
}

// ---------- Settings window (talks to Desk Deck's /admin/api, local only) ----------

let api = "http://127.0.0.1:8770/admin/api"

struct Device: Decodable, Identifiable {
    let id: String
    let name: String
    let created: Double
    let last_seen: Double?
}

struct Status: Decodable {
    let phone_url: String
    let ip_url: String?
    let code: String?
    let at_home: Bool
    let home_set: Bool
    let router: String?
    let devices: [Device]
    let problems: [String]
    let buttons: Int
    let config_path: String
    let hooks: Bool
    let sessions: Int
    let pair_url: String?
    let health: [Health]?
    let version: String?
    let macos: String?
    let update: UpdateInfo?
}

struct UpdateResult: Decodable, Equatable {
    let ok: Bool
    let message: String
    let at: Double?
}

/// Desk Deck's update state (see updates.py).
struct UpdateInfo: Decodable, Equatable {
    let current: String
    let latest: String
    let available: Bool
    let url: String
    let checked: Double
    let auto: Bool
    let error: String
    let checking: Bool
    let running: Bool
    let blocked: String
    let result: UpdateResult?
}

struct Health: Decodable, Hashable {
    let name: String
    let state: String      // ok / warn / off
    let detail: String
}

/// Where "Report Issue" goes: the GitHub issues page, set at build time from pyproject.toml's [project.urls] Issues.
let issuesURL = Bundle.main.object(forInfoDictionaryKey: "DDIssuesURL") as? String ?? ""

/// What a bug report needs, and nothing personal: no session titles, addresses, phone names or button targets.
func diagnostics(_ m: Model) -> String {
    let s = m.status
    let helperVersion = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "?"
    var lines = [
        "Desk Deck \(s?.version ?? "?") (helper \(helperVersion)), macOS \(s?.macos ?? ProcessInfo.processInfo.operatingSystemVersionString)",
        "Running: \(m.on ? "yes" : "no")",
    ]
    if let s = s {
        lines += [
            "Home network set: \(s.home_set ? "yes" : "no"), at home: \(s.at_home ? "yes" : "no")",
            "Paired phones: \(s.devices.count), buttons: \(s.buttons), config problems: \(s.problems.count)",
            "Sessions tracked: \(s.sessions)",
        ]
        for h in s.health ?? [] { lines.append("\(h.name): \(h.state) (\(h.detail))") }
    }
    lines.append("Helper Accessibility: \(m.trusted ? "allowed" : "not allowed")")
    let claude = NSRunningApplication.runningApplications(withBundleIdentifier: claudeBundle).first
    let claudeVersion = claude?.bundleURL.flatMap { Bundle(url: $0)?.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String }
    lines.append("Claude app: \(claudeVersion ?? (claude == nil ? "not running" : "?"))")
    return lines.joined(separator: "\n")
}

func reportIssue(_ m: Model) {
    NSPasteboard.general.clearContents()
    NSPasteboard.general.setString(diagnostics(m), forType: .string)
    if let url = URL(string: issuesURL.hasSuffix("/") ? issuesURL + "new/choose" : issuesURL + "/new/choose"), !issuesURL.isEmpty {
        NSWorkspace.shared.open(url)
    }
}

func call(_ method: String, _ path: String, done: @escaping (Data?) -> Void) {
    var req = URLRequest(url: URL(string: api + path)!)
    req.httpMethod = method
    req.timeoutInterval = 3
    URLSession.shared.dataTask(with: req) { data, resp, _ in
        let ok = (resp as? HTTPURLResponse).map { (200..<300).contains($0.statusCode) } ?? false
        DispatchQueue.main.async { done(ok ? (data ?? Data()) : nil) }
    }.resume()
}

/// A request with an optional JSON body. done gets (data, nil) on success or (nil, Desk Deck's error message).
func send(_ method: String, _ path: String, json: Any? = nil, done: @escaping (Data?, String?) -> Void) {
    var req = URLRequest(url: URL(string: api + path)!)
    req.httpMethod = method
    req.timeoutInterval = 15
    if let json = json, let body = try? JSONSerialization.data(withJSONObject: json) {
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = body
    }
    URLSession.shared.dataTask(with: req) { data, resp, _ in
        let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
        var err: String? = nil
        if !(200..<300).contains(code) {
            let obj = data.flatMap { try? JSONSerialization.jsonObject(with: $0) } as? [String: Any]
            err = (obj?["error"] as? String) ?? (code == 0 ? "Desk Deck is not answering." : "Error \(code).")
        }
        DispatchQueue.main.async { done(err == nil ? (data ?? Data()) : nil, err) }
    }.resume()
}

/// One phone button as config.json writes it. `uid` is only for the editor's list.
struct Btn: Codable, Identifiable, Equatable {
    var uid = UUID()
    var label: String?
    var type: String
    var app: String?
    var url: String?
    var shortcut: String?
    var badge: Bool?
    var id: UUID { uid }
    enum CodingKeys: String, CodingKey { case label, type, app, url, shortcut, badge }

    var target: String { app ?? url ?? shortcut ?? "" }
    var json: [String: Any] {
        var d: [String: Any] = ["type": type, type: target]
        if let l = label, !l.trimmingCharacters(in: .whitespaces).isEmpty { d["label"] = l }
        if type == "app", badge == true { d["badge"] = true }
        return d
    }
}

struct Buttons: Codable { let buttons: [Btn] }

/// Find an app by name the way `open -a` does for the usual places.
func appPath(_ name: String) -> String? {
    let dirs = ["/Applications", "/System/Applications", "/System/Applications/Utilities", "/Applications/Utilities",
                NSHomeDirectory() + "/Applications", "/System/Library/CoreServices"]
    return dirs.map { "\($0)/\(name).app" }.first { FileManager.default.fileExists(atPath: $0) }
}

func appIcon(_ name: String) -> NSImage? {
    guard let path = appPath(name) else { return nil }
    return NSWorkspace.shared.icon(forFile: path)
}

func qrImage(_ text: String) -> NSImage? {
    guard let f = CIFilter(name: "CIQRCodeGenerator") else { return nil }
    f.setValue(Data(text.utf8), forKey: "inputMessage")
    f.setValue("M", forKey: "inputCorrectionLevel")
    guard let out = f.outputImage?.transformed(by: CGAffineTransform(scaleX: 8, y: 8)) else { return nil }
    let rep = NSCIImageRep(ciImage: out)
    let img = NSImage(size: rep.size)
    img.addRepresentation(rep)
    return img
}

extension NSFont {
    func withTraits(_ traits: NSFontDescriptor.SymbolicTraits) -> NSFont {
        NSFont(descriptor: fontDescriptor.withSymbolicTraits(traits), size: pointSize) ?? self
    }
}

/// A paired phone that hasn't opened the page for 7 days or more: likely replaced or lost, worth removing.
func isStale(_ t: Double?) -> Bool {
    guard let t = t, t > 0 else { return false }
    return Date().timeIntervalSince1970 - t >= 7 * 86400
}

func ago(_ t: Double?) -> String {
    guard let t = t, t > 0 else { return "never" }
    let s = Date().timeIntervalSince1970 - t
    if s < 90 { return "just now" }
    if s < 3600 { return "\(Int(s / 60)) min ago" }
    if s < 86400 { return "\(Int(s / 3600)) h ago" }
    return "\(Int(s / 86400)) d ago"
}

final class Model: ObservableObject {
    @Published var on = isRunning()
    @Published var status: Status?
    @Published var trusted = AXIsProcessTrusted()
    @Published var atLogin = SMAppService.mainApp.status == .enabled
    @Published var note = ""
    @Published var buttons: [Btn] = []
    @Published var buttonNote = ""
    @Published var shortcuts: [String]?
    private var timer: Timer?
    private var loaded = false        // never save before the real list has arrived
    var dirty = false                 // a rename typed but not yet saved
    static let maxButtons = 30

    func start() {
        refresh()
        loadButtons()
        timer?.invalidate()
        timer = Timer.scheduledTimer(withTimeInterval: 2, repeats: true) { [weak self] _ in self?.refresh() }
    }

    func stop() {
        timer?.invalidate(); timer = nil
        if dirty { saveButtons() }    // keeps a rename typed without Return
    }

    func refresh() {
        on = isRunning()
        trusted = AXIsProcessTrusted()
        atLogin = SMAppService.mainApp.status == .enabled
        guard on else { status = nil; return }
        call("GET", "/status") { data in
            self.status = data.flatMap { try? JSONDecoder().decode(Status.self, from: $0) }
        }
    }

    func setOn(_ want: Bool) {
        if want {
            launchctl(["enable", "\(domain)/\(agentLabel)"])
            launchctl(["bootstrap", domain, agentPlist])
        } else {
            launchctl(["disable", "\(domain)/\(agentLabel)"])
            launchctl(["bootout", "\(domain)/\(agentLabel)"])
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { self.refresh(); self.loadButtons() }
    }

    func newCode() { call("POST", "/code") { _ in self.refresh() } }

    // ----- updates -----
    @Published var updateNote = ""
    @Published var uninstallNote = ""
    @Published var checkingNow = false
    func checkForUpdates() {
        checkingNow = true
        updateNote = ""
        send("POST", "/update/check") { _, err in
            self.checkingNow = false
            if let err = err { self.updateNote = err }
            self.refresh()
        }
    }
    func setAutoUpdate(_ on: Bool) { send("PUT", "/update/auto", json: ["auto": on]) { _, _ in self.refresh() } }
    func installUpdate() {
        updateNote = ""
        send("POST", "/update/install") { _, err in
            self.updateNote = err ?? ""          // while it runs, the Updates section shows its own progress
            self.refresh()
        }
    }
    /// Starts `desk-deck uninstall` (with --all when deleteSetup). It stops Desk Deck and removes this helper,
    /// so this app quits partway through.
    func uninstall(deleteSetup: Bool) {
        updateNote = ""
        send("POST", "/uninstall", json: ["all": deleteSetup]) { _, err in
            self.uninstallNote = err.map { "Couldn't uninstall: \($0)" } ?? "Uninstalling… Desk Deck and this helper will close."
        }
    }
    func setHome() {
        call("POST", "/home") { data in
            self.note = data == nil ? "No network found right now." : "This network is now home."
            self.refresh()
        }
    }
    func openConfig() { call("POST", "/open-config") { _ in } }

    // ----- button editor -----
    func loadButtons() {
        guard isRunning() else { return }
        send("GET", "/buttons") { data, _ in
            if let data = data, let b = try? JSONDecoder().decode(Buttons.self, from: data) {
                self.buttons = b.buttons
                self.loaded = true
                self.dirty = false
            }
        }
    }

    func saveButtons() {
        guard loaded else { return }
        dirty = false
        send("PUT", "/buttons", json: ["buttons": buttons.map { $0.json }]) { _, err in
            self.buttonNote = err ?? ""
            if err != nil { self.loadButtons() }          // show what is really saved
            self.refresh()
        }
    }

    private func add(_ new: [Btn]) {
        let room = Model.maxButtons - buttons.count
        guard room > 0 else { buttonNote = "That's the most buttons the phone can show (\(Model.maxButtons))."; return }
        buttons += new.prefix(room)
        saveButtons()
    }

    func addApps() {
        let panel = NSOpenPanel()
        panel.directoryURL = URL(fileURLWithPath: "/Applications")
        panel.allowedContentTypes = [.application]
        panel.allowsMultipleSelection = true
        panel.prompt = "Add"
        panel.message = "Choose the apps to put on your phone."
        NSApp.activate(ignoringOtherApps: true)
        guard panel.runModal() == .OK else { return }
        let have = Set(buttons.compactMap { $0.app })
        let names = panel.urls.map { $0.deletingPathExtension().lastPathComponent }.filter { !have.contains($0) }
        add(names.map { Btn(label: String($0.prefix(24)), type: "app", app: $0, badge: true) })
    }

    func addURL(_ label: String, _ url: String) {
        var u = url.trimmingCharacters(in: .whitespaces)
        if !u.isEmpty, !u.lowercased().hasPrefix("http://"), !u.lowercased().hasPrefix("https://") { u = "https://" + u }
        add([Btn(label: label.isEmpty ? nil : String(label.prefix(24)), type: "url", url: u)])
    }

    func addShortcut(_ name: String) { add([Btn(label: String(name.prefix(24)), type: "shortcut", shortcut: name)]) }

    func loadShortcuts() {
        shortcuts = nil
        send("GET", "/shortcuts") { data, _ in
            let obj = data.flatMap { try? JSONSerialization.jsonObject(with: $0) } as? [String: Any]
            self.shortcuts = (obj?["shortcuts"] as? [String]) ?? []
        }
    }

    func move(_ b: Btn, by step: Int) {
        guard let i = buttons.firstIndex(of: b), buttons.indices.contains(i + step) else { return }
        buttons.swapAt(i, i + step)
        saveButtons()
    }

    func delete(_ b: Btn) {
        buttons.removeAll { $0.id == b.id }
        saveButtons()
    }
    func remove(_ d: Device) { call("DELETE", "/devices/\(d.id)") { _ in self.refresh() } }

    func setLogin(_ want: Bool) {
        do { if want { try SMAppService.mainApp.register() } else { try SMAppService.mainApp.unregister() } }
        catch { note = "Could not change Open at Login." }
        refresh()
    }

    func askAccess() {
        let opts = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
        _ = AXIsProcessTrustedWithOptions(opts)
    }
}

struct Section<Content: View>: View {
    let title: String
    @ViewBuilder let content: Content
    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(title).font(.headline)
            content
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(14)
        .background(RoundedRectangle(cornerRadius: 10).fill(Color(nsColor: .controlBackgroundColor)))
    }
}

struct ButtonRow: View {
    @ObservedObject var m: Model
    @Binding var b: Btn
    let first: Bool
    let last: Bool

    var body: some View {
        HStack(spacing: 8) {
            Group {
                if b.type == "app", let icon = appIcon(b.target) {
                    Image(nsImage: icon).resizable()
                } else {
                    Image(systemName: b.type == "url" ? "link" : b.type == "shortcut" ? "square.stack.3d.up.fill" : "app")
                        .resizable().scaledToFit().padding(3)
                }
            }
            .frame(width: 26, height: 26)
            VStack(alignment: .leading, spacing: 1) {
                TextField(b.target, text: Binding(get: { b.label ?? "" }, set: { b.label = String($0.prefix(24)); m.dirty = true }))
                    .textFieldStyle(.plain)
                    .onSubmit { m.saveButtons() }
                Text(b.type == "app" ? "App" : b.type == "url" ? b.target : "Shortcut: \(b.target)")
                    .font(.caption).foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
            }
            Spacer()
            if b.type == "app" {
                Toggle("Badge", isOn: Binding(get: { b.badge == true }, set: { b.badge = $0; m.saveButtons() }))
                    .toggleStyle(.checkbox).font(.caption)
                    .help("Show the app's unread count, the same as its Dock badge")
            }
            Button { m.move(b, by: -1) } label: { Image(systemName: "chevron.up") }.disabled(first)
            Button { m.move(b, by: 1) } label: { Image(systemName: "chevron.down") }.disabled(last)
            Button { m.delete(b) } label: { Image(systemName: "minus.circle") }.help("Remove from the phone")
        }
        .buttonStyle(.borderless)
    }
}

struct ButtonEditor: View {
    @ObservedObject var m: Model
    let problems: [String]
    @State private var addingURL = false
    @State private var addingShortcut = false
    @State private var label = ""
    @State private var url = ""
    @State private var pick = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if m.buttons.isEmpty { Text("No buttons yet.").foregroundStyle(.secondary) }
            ForEach($m.buttons) { $b in
                ButtonRow(m: m, b: $b, first: b.id == m.buttons.first?.id, last: b.id == m.buttons.last?.id)
                if b.id != m.buttons.last?.id { Divider() }
            }
            HStack {
                Button("Add Apps…") { m.addApps() }
                Button("Add Website…") { label = ""; url = ""; addingURL = true }
                Button("Add Shortcut…") { pick = ""; m.loadShortcuts(); addingShortcut = true }
            }
            .disabled(m.buttons.count >= Model.maxButtons)
            Text("Click a name to rename it (Return saves). Changes reach the phone in a few seconds.")
                .font(.caption).foregroundStyle(.secondary)
            if !m.buttonNote.isEmpty { Text(m.buttonNote).font(.caption).foregroundStyle(.red) }
            ForEach(problems, id: \.self) { Text($0).font(.caption).foregroundStyle(.red) }
            Button("Open config file") { m.openConfig() }.buttonStyle(.link).font(.caption)
        }
        .sheet(isPresented: $addingURL) {
            VStack(alignment: .leading, spacing: 10) {
                Text("Add a website").font(.headline)
                TextField("Name (optional)", text: $label)
                TextField("https://example.com", text: $url)
                HStack {
                    Spacer()
                    Button("Cancel") { addingURL = false }.keyboardShortcut(.cancelAction)
                    Button("Add") { m.addURL(label, url); addingURL = false }
                        .keyboardShortcut(.defaultAction).disabled(url.trimmingCharacters(in: .whitespaces).isEmpty)
                }
            }
            .padding(18).frame(width: 340)
        }
        .sheet(isPresented: $addingShortcut) {
            VStack(alignment: .leading, spacing: 10) {
                Text("Add a Shortcut").font(.headline)
                if let list = m.shortcuts {
                    if list.isEmpty {
                        Text("No Shortcuts found. Make one in the Shortcuts app first.").foregroundStyle(.secondary)
                    } else {
                        Picker("Shortcut", selection: $pick) {
                            Text("Choose…").tag("")
                            ForEach(list, id: \.self) { Text($0).tag($0) }
                        }
                    }
                } else {
                    ProgressView().controlSize(.small)
                }
                HStack {
                    Spacer()
                    Button("Cancel") { addingShortcut = false }.keyboardShortcut(.cancelAction)
                    Button("Add") { m.addShortcut(pick); addingShortcut = false }
                        .keyboardShortcut(.defaultAction).disabled(pick.isEmpty)
                }
            }
            .padding(18).frame(width: 340)
        }
    }
}

struct HealthRow: View {
    let name: String
    let state: String
    let detail: String
    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Image(systemName: state == "ok" ? "checkmark.circle.fill" : state == "warn" ? "exclamationmark.triangle.fill" : "minus.circle")
                .foregroundStyle(state == "ok" ? Color.green : state == "warn" ? Color.orange : Color.secondary)
            VStack(alignment: .leading, spacing: 1) {
                Text(name)
                Text(detail).font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
        }
    }
}

/// First-run steps. Hidden once everything is done.
struct SetupChecklist: View {
    @ObservedObject var m: Model
    let s: Status
    var body: some View {
        let steps: [(String, Bool, String, (() -> Void)?)] = [
            ("Set your home network", s.home_set, "Use this network", { m.setHome() }),
            ("Pair a phone", !s.devices.isEmpty, s.code == nil ? "New pairing code" : "", s.code == nil ? { m.newCode() } : nil),
            ("Track Claude Code sessions", s.hooks, "", nil),
            ("Let a tap open project windows", m.trusted, "Allow…", { m.askAccess() }),
        ]
        if steps.contains(where: { !$0.1 }) {
            Section(title: "Set up") {
                ForEach(steps, id: \.0) { step in
                    HStack {
                        Image(systemName: step.1 ? "checkmark.circle.fill" : "circle")
                            .foregroundStyle(step.1 ? Color.green : Color.secondary)
                        Text(step.0).strikethrough(step.1, color: .secondary).foregroundStyle(step.1 ? .secondary : .primary)
                        Spacer()
                        if !step.1, let act = step.3, !step.2.isEmpty { Button(step.2, action: act) }
                        if !step.1, step.0 == "Track Claude Code sessions" {
                            Text("Run desk-deck install").font(.caption).foregroundStyle(.secondary)
                        }
                    }
                }
            }
        }
    }
}


/// Version, update check (automatic or Check Now) and one-click update.
struct UpdatesSection: View {
    @ObservedObject var m: Model
    let u: UpdateInfo
    @State private var confirming = false

    var body: some View {
        Section(title: "Updates") {
            HStack(alignment: .firstTextBaseline) {
                VStack(alignment: .leading, spacing: 2) {
                    Text("Desk Deck \(u.current)")
                    Text(line).font(.caption).foregroundStyle(u.available ? Color.accentColor : .secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Spacer()
                if m.checkingNow || u.checking { ProgressView().controlSize(.small) }
                Button("Check Now") { m.checkForUpdates() }.disabled(m.checkingNow || u.checking || u.running)
            }
            if u.available {
                HStack {
                    Button("Update to \(u.latest)…") { confirming = true }.disabled(u.running || !u.blocked.isEmpty)
                    if let url = URL(string: u.url), !u.url.isEmpty { Link("What's new", destination: url).font(.caption) }
                    if u.running { ProgressView().controlSize(.small); Text("Updating… Desk Deck restarts when it's done.").font(.caption) }
                }
                if !u.blocked.isEmpty { Text(u.blocked).font(.caption).foregroundStyle(.orange).fixedSize(horizontal: false, vertical: true) }
            }
            if let r = u.result, Date().timeIntervalSince1970 - (r.at ?? 0) < 86400 {
                Text(r.message).font(.caption).foregroundStyle(r.ok ? Color.secondary : Color.red)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if !m.updateNote.isEmpty { Text(m.updateNote).font(.caption).foregroundStyle(.secondary) }
            Toggle("Check for updates automatically (once a day)", isOn: Binding(get: { u.auto }, set: { m.setAutoUpdate($0) }))
            Text("Asks GitHub for the latest release. Nothing about you or this Mac is sent.")
                .font(.caption).foregroundStyle(.secondary)
        }
        .confirmationDialog("Update Desk Deck to \(u.latest)?", isPresented: $confirming) {
            Button("Update") { m.installUpdate() }
        } message: {
            Text("Desk Deck downloads the new version, rebuilds this helper and restarts. It takes about a minute. If macOS asks, switch Desk Deck Helper on again under Accessibility.")
        }
    }

    var line: String {
        if u.available { return "Version \(u.latest) is available." }
        if !u.error.isEmpty { return u.error }
        if u.checked <= 0 { return u.auto ? "Not checked yet." : "Automatic checks are off." }
        return "Up to date (checked \(ago(u.checked)))."
    }
}

struct UninstallSection: View {
    @ObservedObject var m: Model
    @State private var confirming = false

    var body: some View {
        Section(title: "Uninstall") {
            HStack(alignment: .firstTextBaseline) {
                Text("Remove Desk Deck from this Mac.").font(.caption).foregroundStyle(.secondary)
                Spacer()
                Button("Uninstall Desk Deck…", role: .destructive) { confirming = true }
            }
            if !m.uninstallNote.isEmpty {
                Text(m.uninstallNote).font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
        }
        .confirmationDialog("Are you sure you want to uninstall Desk Deck?", isPresented: $confirming,
                            titleVisibility: .visible) {
            Button("Uninstall, keep my setup", role: .destructive) { m.uninstall(deleteSetup: false) }
            Button("Uninstall and delete my setup", role: .destructive) { m.uninstall(deleteSetup: true) }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("This stops Desk Deck and removes its Claude Code hooks, its login item, this helper and its signing certificate. Your phone stops updating.\n\nKeep my setup: your buttons and paired phones stay, so reinstalling picks up where you left off.\nDelete my setup: removes those too.\n\nThe Desk Deck folder itself stays; delete it to remove the code.")
        }
    }
}

struct SettingsView: View {
    @ObservedObject var m: Model
    @State private var removing: Device?
    @State private var reported = false

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                HStack {
                    Image(systemName: m.on ? "iphone.gen3" : "iphone.gen3.slash").font(.title2)
                    Text(m.on ? "Desk Deck is on" : "Desk Deck is off").font(.title3).bold()
                    Spacer()
                    Toggle("", isOn: Binding(get: { m.on }, set: { m.setOn($0) })).toggleStyle(.switch).labelsHidden()
                }
                if !m.on {
                    Text("Turn it on to pair a phone or change settings. Paired phones stay paired while it is off.")
                        .foregroundStyle(.secondary)
                } else if let s = m.status {
                    SetupChecklist(m: m, s: s)
                    Section(title: "Pair your iPhone") {
                        HStack(alignment: .top, spacing: 16) {
                            if let img = qrImage(s.code != nil ? (s.pair_url ?? s.phone_url) : s.phone_url) {
                                Image(nsImage: img).interpolation(.none).resizable().frame(width: 132, height: 132)
                            }
                            VStack(alignment: .leading, spacing: 6) {
                                Text(s.code != nil
                                     ? "Scan with the phone's camera. On iPhone, add the page to the Home Screen and open it from there: it pairs itself."
                                     : "Press New pairing code, then scan the QR code with the phone's camera.")
                                    .fixedSize(horizontal: false, vertical: true)
                                Text(s.phone_url).font(.system(.body, design: .monospaced)).textSelection(.enabled)
                                if let ip = s.ip_url, ip != s.phone_url {
                                    Text("If that name doesn't open on the phone: \(ip)").font(.caption).foregroundStyle(.secondary)
                                        .textSelection(.enabled)
                                }
                                if let code = s.code {
                                    Text(code).font(.system(size: 30, weight: .bold, design: .monospaced))
                                        .textSelection(.enabled)
                                    Text("Works once, for 10 minutes.").font(.caption).foregroundStyle(.secondary)
                                } else {
                                    Button("New pairing code") { m.newCode() }
                                }
                            }
                        }
                    }
                    Section(title: "Paired phones") {
                        if s.devices.isEmpty { Text("None yet.").foregroundStyle(.secondary) }
                        ForEach(s.devices) { d in
                            HStack {
                                Image(systemName: "iphone")
                                VStack(alignment: .leading) {
                                    Text(d.name)
                                    Text("Added \(ago(d.created)), last seen \(ago(d.last_seen))")
                                        .font(.caption).foregroundStyle(.secondary)
                                    if isStale(d.last_seen) {
                                        Label("Not seen for a week or more. Remove it if it's no longer used.",
                                              systemImage: "exclamationmark.triangle.fill")
                                            .font(.caption).foregroundStyle(.orange)
                                    }
                                }
                                Spacer()
                                Button("Remove") { removing = d }
                            }
                        }
                    }
                    Section(title: "Home network") {
                        Text(!s.home_set ? "No home network set: phones are not served until you set one."
                             : s.at_home ? "On the home network: phones can connect."
                             : "Away from home: phones are not served here.")
                        HStack {
                            Button("Use this network as home") { m.setHome() }
                            if !m.note.isEmpty { Text(m.note).font(.caption).foregroundStyle(.secondary) }
                        }
                    }
                    Section(title: "Buttons") {
                        ButtonEditor(m: m, problems: s.problems)
                    }
                    Section(title: "Claude") {
                        Text(s.hooks ? "Tracking \(s.sessions) session\(s.sessions == 1 ? "" : "s")." : "Claude Code hooks are off: run desk-deck install.")
                            .foregroundStyle(.secondary)
                        ForEach(s.health ?? [], id: \.self) { h in HealthRow(name: h.name, state: h.state, detail: h.detail) }
                        HStack {
                            HealthRow(name: "Opening project windows", state: m.trusted ? "ok" : "warn",
                                      detail: m.trusted ? "Allowed in Accessibility" : "Needs Accessibility access for this helper")
                            if !m.trusted { Button("Allow…") { m.askAccess() } }
                        }
                        if (s.health ?? []).contains(where: { $0.state == "warn" }) {
                            Text("Something Desk Deck reads from Claude looks different. If it stays like this, please report it.")
                                .font(.caption).foregroundStyle(.orange)
                        }
                    }
                    if let u = s.update { UpdatesSection(m: m, u: u) }
                    UninstallSection(m: m)
                } else {
                    Text("Waiting for Desk Deck…").foregroundStyle(.secondary)
                }
                Toggle("Open Desk Deck Helper at login", isOn: Binding(get: { m.atLogin }, set: { m.setLogin($0) }))
                if !issuesURL.isEmpty {
                    HStack {
                        Button("Report an Issue…") { reportIssue(m); m.note = "" ; reported = true }
                        if reported {
                            Text("Details copied. Paste them into the issue form.").font(.caption).foregroundStyle(.secondary)
                        }
                    }
                }
            }
            .padding(18)
        }
        .frame(width: 480, height: 720)
        .confirmationDialog("Remove \(removing?.name ?? "this phone")?", isPresented: Binding(
            get: { removing != nil }, set: { if !$0 { removing = nil } })) {
            Button("Remove", role: .destructive) { if let d = removing { m.remove(d) }; removing = nil }
        } message: {
            Text("It will need a new pairing code to connect again.")
        }
    }
}

// ---------- which Project or cloud chat is on screen ----------
// Code-tab sessions are tracked from Claude's own log. Projects and cloud chats log nothing, so while Claude is in
// front the helper reports the focused window's title and the address of the page it shows (it holds the Project's
// or session's id), and Desk Deck counts that chat as read. Runs only while Claude is the frontmost app, every 3 s,
// re-sending every 10 s; sends an empty report when Claude goes to the background. Needs Accessibility.

final class Watcher {
    private var timer: Timer?
    private var last = ""
    private var lastAt = Date.distantPast

    func start() {
        let nc = NSWorkspace.shared.notificationCenter
        nc.addObserver(forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: .main) {
            [weak self] note in
            let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication
            if app?.bundleIdentifier == claudeBundle { self?.run() } else { self?.pause() }
        }
        if NSWorkspace.shared.frontmostApplication?.bundleIdentifier == claudeBundle { run() }
    }

    private func run() {
        guard timer == nil else { return }
        tick()
        let t = Timer.scheduledTimer(withTimeInterval: 3, repeats: true) { [weak self] _ in self?.tick() }
        t.tolerance = 1
        timer = t
    }

    private func pause() {
        let wasRunning = timer != nil
        timer?.invalidate()
        timer = nil
        last = ""
        if wasRunning { send(window: "", url: "") }          // nothing of Claude's is on screen now
    }

    /// The address of the page in the window: the first web area's AXURL. Does not look inside web pages.
    private func pageURL(_ el: AXUIElement, _ depth: Int = 0) -> String? {
        if depth > 16 { return nil }
        if (attr(el, kAXRoleAttribute) as? String) == "AXWebArea" {
            if let u = attr(el, "AXURL") as? URL { return u.absoluteString }
            return attr(el, "AXURL") as? String
        }
        for c in children(el) {
            if let u = pageURL(c, depth + 1) { return u }
        }
        return nil
    }

    private func send(window: String, url: String) {
        guard let body = try? JSONSerialization.data(withJSONObject: ["window": window, "url": url]) else { return }
        var req = URLRequest(url: URL(string: api + "/viewing")!)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = body
        req.timeoutInterval = 2
        URLSession.shared.dataTask(with: req).resume()
    }

    private func tick() {
        guard AXIsProcessTrusted(),
              let front = NSWorkspace.shared.frontmostApplication, front.bundleIdentifier == claudeBundle else { return }
        let appEl = AXUIElementCreateApplication(front.processIdentifier)
        guard let winObj = attr(appEl, kAXFocusedWindowAttribute) else { return }
        let win = winObj as! AXUIElement
        let window = title(win)
        let url = pageURL(win) ?? ""
        let key = window + "\n" + url
        if key == last && Date().timeIntervalSince(lastAt) < 10 { return }
        last = key
        lastAt = Date()
        send(window: window, url: url)
    }
}

/// The menu bar icon: the phone app's 2x2 grid (one bright square), dimmed when Desk Deck is off. When a newer
/// release is out, the bright square turns the app's orange. Drawn at draw time so it follows the menu bar's light or
/// dark look.
let accent = NSColor(srgbRed: 0.85, green: 0.45, blue: 0.30, alpha: 1)

func menuIcon(on: Bool, update: Bool) -> NSImage {
    let img = NSImage(size: NSSize(width: 18, height: 18), flipped: false) { _ in
        let ink = NSColor.labelColor
        let cells: [(CGFloat, CGFloat)] = [(2, 10), (10, 10), (2, 2), (10, 2)]          // top left first
        for (i, (x, y)) in cells.enumerated() {
            let a: CGFloat = on ? (i == 0 ? 1 : 0.45) : (i == 0 ? 0.4 : 0.18)
            (i == 0 && update ? accent.withAlphaComponent(on ? 1 : 0.6) : ink.withAlphaComponent(a)).setFill()
            NSBezierPath(roundedRect: NSRect(x: x, y: y, width: 6, height: 6), xRadius: 1.6, yRadius: 1.6).fill()
        }
        return true
    }
    img.isTemplate = false
    img.accessibilityDescription = on ? (update ? "Desk Deck on, update available" : "Desk Deck on") : "Desk Deck off"
    return img
}

final class Menu: NSObject, NSApplicationDelegate, NSMenuDelegate {
    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    let menu = NSMenu()
    let state = NSMenuItem(title: "", action: nil, keyEquivalent: "")
    let toggle = NSMenuItem(title: "", action: #selector(flip), keyEquivalent: "")
    let login = NSMenuItem(title: "Open Helper at Login", action: #selector(flipLogin), keyEquivalent: "")
    let access = NSMenuItem(title: "Allow Opening Project Windows…", action: #selector(askAccess), keyEquivalent: "")
    let settings = NSMenuItem(title: "Settings…", action: #selector(showSettings), keyEquivalent: ",")
    let updateItem = NSMenuItem(title: "", action: #selector(showSettings), keyEquivalent: "")
    let checkItem = NSMenuItem(title: "Check for Updates…", action: #selector(checkUpdates), keyEquivalent: "")
    var updateTimer: Timer?
    var updateReady = false          // a newer release is out: the menu bar icon turns yellow
    let model = Model()
    let watcher = Watcher()
    var window: NSWindow?

    func applicationDidFinishLaunching(_ note: Notification) {
        state.isEnabled = false
        for i in [toggle, login, access, settings, updateItem, checkItem] { i.target = self }
        updateItem.isHidden = true
        menu.addItem(state)
        menu.addItem(toggle)
        menu.addItem(updateItem)
        menu.addItem(.separator())
        menu.addItem(settings)
        menu.addItem(checkItem)
        menu.addItem(access)
        menu.addItem(login)
        menu.addItem(.separator())
        menu.addItem(NSMenuItem(title: "Quit Helper", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q"))
        menu.delegate = self
        item.menu = menu
        refresh()
        watcher.start()
        loadUpdate()
        updateTimer = Timer.scheduledTimer(withTimeInterval: 60, repeats: true) { [weak self] _ in self?.loadUpdate() }
        if args.first == "settings" { showSettings() }
    }

    func menuNeedsUpdate(_ menu: NSMenu) { refresh(); loadUpdate() }

    /// Shows "Update Available" in the menu when Desk Deck knows of a newer release.
    func loadUpdate() {
        guard isRunning() else { updateItem.isHidden = true; updateReady = false; refresh(); return }
        call("GET", "/update") { data in
            let u = data.flatMap { try? JSONDecoder().decode(UpdateInfo.self, from: $0) }
            self.updateItem.isHidden = !(u?.available ?? false)
            if self.updateReady != (u?.available ?? false) {
                self.updateReady = u?.available ?? false
                self.refresh()
            }
            if let u = u, u.available {
                self.updateItem.attributedTitle = NSAttributedString(string: "Update Available: \(u.latest)…",
                    attributes: [.font: NSFont.menuFont(ofSize: 0).withTraits(.bold)])
            }
        }
    }

    @objc func checkUpdates() {
        showSettings()
        model.checkForUpdates()
    }

    func refresh() {
        let on = isRunning()
        item.button?.image = menuIcon(on: on, update: updateReady)
        state.title = on ? "Desk Deck is on" : "Desk Deck is off"
        toggle.title = on ? "Turn Off" : "Turn On"
        login.state = SMAppService.mainApp.status == .enabled ? .on : .off
        access.isHidden = AXIsProcessTrusted()
    }

    @objc func flip() {
        if isRunning() {
            launchctl(["disable", "\(domain)/\(agentLabel)"])
            launchctl(["bootout", "\(domain)/\(agentLabel)"])
        } else {
            launchctl(["enable", "\(domain)/\(agentLabel)"])
            launchctl(["bootstrap", domain, agentPlist])
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.0) { self.refresh() }
    }

    @objc func flipLogin() {
        do {
            if SMAppService.mainApp.status == .enabled { try SMAppService.mainApp.unregister() }
            else { try SMAppService.mainApp.register() }
        } catch {
            NSSound.beep()
        }
        refresh()
    }

    @objc func showSettings() {
        if window == nil {
            let w = NSWindow(contentViewController: NSHostingController(rootView: SettingsView(m: model)))
            w.title = "Desk Deck"
            w.styleMask = [.titled, .closable, .miniaturizable]
            w.isReleasedWhenClosed = false
            w.collectionBehavior = [.managed, .participatesInCycle, .fullScreenNone]
            NotificationCenter.default.addObserver(forName: NSWindow.willCloseNotification, object: w, queue: .main) {
                [weak self] _ in
                self?.model.stop()
                NSApp.setActivationPolicy(.accessory)            // back to menu bar only: the Dock icon goes away
            }
            window = w
        }
        model.start()
        // A menu bar-only app's window floats over full-screen apps. While Settings is open the helper is a normal
        // app instead, so macOS opens the window on a desktop (switching there from a full-screen app), like Finder.
        NSApp.setActivationPolicy(.regular)
        DispatchQueue.main.async { [weak self] in
            self?.window?.center()
            NSApp.activate(ignoringOtherApps: true)
            self?.window?.makeKeyAndOrderFront(nil)
        }
    }

    @objc func askAccess() {
        let opts = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
        _ = AXIsProcessTrustedWithOptions(opts)
    }
}

let app = NSApplication.shared
let delegate = Menu()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
