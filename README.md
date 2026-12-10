# Desk Deck

Turn an iPhone (or any phone on your Wi-Fi) into a desk panel for your Mac:

- **App buttons** with the same unread badges the Dock shows (Teams, Outlook, Slack, Mail...). Tap to bring the app forward, even into a full-screen Space.
- **Claude sessions at a glance**: every Claude Code session (terminal or the Claude desktop app) and every Claude app Project chat, shown as working, done (unread) or needs you. The phone chimes when one finishes or asks for you, and a tap takes you straight to it on the Mac.
- **A Pomodoro timer** that keeps running on the phone.

It runs entirely on your Mac and your home network. No account, no cloud service, nothing leaves the house.

> Desk Deck is an independent project, not made by or affiliated with Anthropic. Some features read files the Claude
> desktop app keeps for itself (see [Claude app sessions](#claude-app-sessions)); those are undocumented and may change
> with any Claude update.

## Requirements

- macOS 13 or later, with Xcode Command Line Tools (`xcode-select --install`) for the menu bar helper
- [uv](https://docs.astral.sh/uv/) (it installs Python 3.12 for you)
- A phone on the same Wi-Fi as the Mac

## Install

```sh
git clone https://github.com/runtuck/Desk-Deck.git desk-deck && cd desk-deck
./install.sh
```

The installer checks for Apple's Command Line Tools and [uv](https://docs.astral.sh/uv/), sets up Python, starts
Desk Deck at login, adds the Claude Code hooks, offers a local signing certificate (see
[Helper permissions](#helper-permissions)), and opens **Desk Deck Helper > Settings**. Then follow its **Set up** list:

1. Press **New pairing code** and scan the QR code with the phone's camera.
2. On iPhone: tap **Share > Add to Home Screen**, then open **Desk Deck** from the Home Screen. It pairs itself.
   (Other phones pair straight away in the browser.)
3. Press **Allow…** so a tap can bring a Claude Project's window forward.

No QR scanner handy? Open the address shown in Settings on the phone and type the 6-digit code.

The address uses your Mac's name (`http://<your-mac>.local:8770/`), not its network number, so the Home Screen app
keeps working when your router gives the Mac a new address. If the name doesn't open on your phone, Settings also
shows the number to use instead.

## Commands

| Command (`.venv/bin/python -m desk_deck ...`) | What it does |
|---|---|
| `install` | Add the Claude Code hooks, start at login, start now. Remembers the current Wi-Fi as home |
| `update` | Get the latest version (`git pull`), rebuild the helper and restart Desk Deck (also a button in Settings, see [Updates](#updates)) |
| `status` | Running? Hooks on? Config problems? |
| `on` / `off` | Start, or stop and keep it off across restarts. Phones stay paired |
| `run` | Run in this terminal instead of as a login item |
| `helper` | Build and open Desk Deck Helper (`~/Applications`) |
| `cert` | Make a local code signing certificate so helper rebuilds keep their permission |
| `uninstall` | Remove the hooks, the login item, Desk Deck Helper and its signing certificate. Config and paired phones are kept |
| `uninstall --all` | The same, and also delete config, paired phones and logs |

You can also uninstall from Desk Deck Helper: **Settings > Uninstall > Uninstall Desk Deck…**. It asks you to
confirm first, with a choice to keep your setup (buttons and paired phones) or delete it too. Either way the Desk Deck
folder itself stays; delete it to remove the code.

## Buttons

Open **Desk Deck Helper > Settings > Buttons**:

- **Add Apps…** picks apps from your Applications folder (several at once).
- **Add Website…** adds a link.
- **Add Shortcut…** lists your Shortcuts from the Shortcuts app. For anything more than opening something, build a
  Shortcut and add it here.
- Click a name to rename it, use the arrows to reorder, the minus to remove, and **Badge** to show an app's unread
  count. The phone updates in a few seconds.

Buttons can only be changed on the Mac; the phone can press them, never edit them. They are saved in
`~/Library/Application Support/DeskDeck/config.json`, which you can also edit by hand:

```json
{"label": "Teams",   "type": "app",      "app": "Microsoft Teams", "badge": true}
{"label": "Docs",    "type": "url",      "url": "https://example.com"}
{"label": "Standup", "type": "shortcut", "shortcut": "Name of a Shortcut in the Shortcuts app"}
```

## Claude sessions

- **Claude Code** (terminal and the desktop app's Code tab): from Claude Code's session files in `~/.claude/sessions`
  and from hooks that `install` adds to `~/.claude/settings.json` (UserPromptSubmit, Stop, Notification, SessionEnd).
- <a id="claude-app-sessions"></a>**Claude app Project chats and cloud sessions**: from the Claude desktop app's local
  claude.ai cache (`~/Library/Application Support/Claude/IndexedDB/...`), read only, decoded in pure Python. These
  run in the cloud, so this is the only place the Mac sees their status. A Project shows as one row: its coordinator
  chat plus every task it started, with the most urgent one (needs you, then done) on the second line. The app only
  saves a Project's news to this cache when it fetches it, which can be when you open the Project, so a Project task
  can show up on the phone later than a Code-tab session does.
  A Project task that runs on this Mac instead of the cloud joins the same row: the app marks it as a Project thread,
  and Desk Deck reads which Project from the top of its transcript.
- **Started on their own**: a Code-tab session that starts and finishes without you (a scheduled task, one started by
  a Project or another session) shows as done (unread) if you have not opened it since.
- **Seen**: a session you are looking at in the Claude app counts as seen (no chime, no unread), from the app's log
  (`~/Library/Logs/Claude/main.log`) and, for Projects and cloud sessions, from the helper, which reports the page
  Claude shows. Opening a Project counts for all its tasks.
- **Tap to open**: Claude Code sessions open in their terminal or the app. A Project opens its own window if it has one
  (the helper picks it from the app's Window menu), else its chat in the main window.

## Desk Deck Helper

A small Swift menu bar app (`src/desk_deck/helper/main.swift`, built locally with `swiftc`):

- Turns Desk Deck on and off.
- **Settings**: a set-up checklist, pairing (scan the QR code to pair), paired phones (remove one any time), home
  network, the button editor, and what Desk Deck can see from Claude.
- **Report an Issue…** copies diagnostics (versions and which Claude sources work; no session titles, addresses or
  phone names) and opens this repo's issue form.
- Brings a Claude Project's own window forward when you tap it on the phone, and, while Claude is in front, reports
  which page Claude shows (its address holds the Project's or session's id; nothing else is read). Both need **Accessibility** access: System Settings > Privacy & Security > Accessibility > Desk Deck Helper.

### Updates

**Settings > Updates** shows your version and whether a newer release is out. Desk Deck checks GitHub once a day
(switch **Check for updates automatically** off to stop that) or when you press **Check Now** (also **Check for
Updates…** in the menu bar menu, which shows **Update Available** when there is one). A check is one request to
GitHub's public releases page for this repo; nothing about you or your Mac is sent beyond the request itself.

**Update to…** runs `desk-deck update` in the background: it pulls the new version, installs its dependencies,
rebuilds the helper and restarts Desk Deck (about a minute). It only runs on a clean copy cloned from GitHub; if your
copy has local changes or is on another branch, Settings says so and leaves it alone. Without a signing certificate
(see below) macOS asks you to switch the helper on again under Accessibility after an update.

### Helper permissions

macOS ties the Accessibility permission to the app's signature. Without a certificate the helper is signed ad hoc,
which changes on every build, so each rebuild needs the permission again. `desk-deck cert` creates a self-signed
"Desk Deck Local Signing" certificate in your login keychain and later builds are signed with it, so the permission
sticks. It is only used to sign the helper on your Mac; delete it in Keychain Access whenever you like.
(`DESK_DECK_SIGN_IDENTITY` picks a different signing identity.)

### When Claude updates

Desk Deck reads a few files the Claude app keeps for itself. **Settings > Claude** shows each one with a green check,
or an orange warning when something looks different, which usually means a Claude update changed it. If a warning
stays, please use **Report an Issue…**.

## Security

- **Home network only.** Desk Deck remembers your home router. On any other network the phone API answers "away".
- **Pairing.** A phone needs a one-time 6-digit code shown only on the Mac (valid 10 minutes, rate limited), typed or
  carried in the QR code. Phones keep a random token; the Mac stores only its hash.
- **The phone can only press buttons you configured**: open an app, open an http(s) URL, or run a named Shortcut. It
  never sees what a button runs and can never run shell commands or approve anything in Claude.
- **Mac-only routes** (`/admin/api` for the helper, `/hook/claude` for the hooks) answer only to 127.0.0.1 with a local
  Host header, and refuse any change that comes from a web browser.
- Plain HTTP on your LAN. Anyone on your home Wi-Fi can reach the port but not use it without pairing.

## Files

- `~/Library/Application Support/DeskDeck/`: `config.json`, `state.json` (paired phones, token hashes), `seen.json`
  (Claude sessions you have read), `updates.json` (update check setting and last answer), `update-result.json` and
  `update.log` (the last update), icon cache, log.
- `~/Library/LaunchAgents/com.deskdeck.agent.plist`: the login item.
- `~/Applications/Desk Deck Helper.app`.

## Development

```sh
uv sync --python 3.12
uv run --python 3.12 pytest -q
.venv/bin/python -m desk_deck run          # foreground
launchctl kickstart -k gui/$(id -u)/com.deskdeck.agent   # restart the installed copy after code changes
```

| Path | |
|---|---|
| `src/desk_deck/server.py` | FastAPI app (port 8770): phone API, Mac-only admin API, hook endpoint |
| `src/desk_deck/claude.py` | Claude session state: session files, hooks, app records, focus log, hook installer |
| `src/desk_deck/projects.py` | Read-only decoder for the Claude app's claude.ai cache (Snappy + V8 values) |
| `src/desk_deck/mac.py` | Opening apps and URLs, Shortcuts, Dock badges, app icons, window raising |
| `src/desk_deck/config.py` | Config, buttons validation, paired devices |
| `src/desk_deck/web/` | The phone page (plain HTML/CSS/JS, no build step) |
| `src/desk_deck/helper/` | Desk Deck Helper (Swift) and its build |
| `src/tests/` | Tests |

## License

MIT, see [LICENSE](LICENSE).
