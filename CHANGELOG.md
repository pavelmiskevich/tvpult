# Changelog

All notable changes are listed here. Versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Fixed
- A TV that stops answering in the middle of the app probe no longer leaves the remote without its apps (#113). The
  probe used to wait out a timeout for every one of the ~20 catalog ids — up to a minute holding the status — and
  then remember the empty result for ten minutes, so the quick-launch buttons read "not found on this TV" after the
  TV came back. It now stops at the first failure and keeps the last good list (or asks again when it has none).
  The search at start-up no longer waits for a scan of the catalog either, so the first page does not queue behind it.
- The Windows desktop shortcut now writes its name, tooltip and paths as Unicode directly through `IShellLinkW`
  and `IPersistFile`, instead of `WScript.Shell` (`IShellLinkA`) via PowerShell (#124). On non-Cyrillic ANSI
  code pages (such as en-US Windows-1252), the Russian tooltip turned into `????? ??? ??????????? ? ?????????`.

## [0.1.0] - 2026-12-08

### Fixed
- The page no longer waits on a search behind the status (#69). While nothing the catalog knows was on screen —
  live TV or HDMI, which is most evenings — it asked every installed app "are you showing?" inside the status
  request, up to 17 of them and 1.5 s each: on a TV that answers slowly, most of the five seconds between two
  polls. The remote showed the old screen and ignored the real one, worst of all when the network was worst. Now
  the status answers straight away and the question is asked in the background, so the app appears one poll later.
  The command line, which asks once and prints what it got, still waits for the answer.
- A button on the remote no longer sends its command twice, and a request that never comes back is no longer
  waited on forever (#68). Each control now carries one command at a time: a second tap while the first is still
  on its way is dropped, so a double tap on POWER switches the TV off once instead of off and straight back on.
  Every request gives up after a limit — 15 s for a status poll, 45 s for a command, 90 s for connecting a TV,
  which waits for a person at the screen. A laptop that fell asleep, or a TV that caught dead Wi-Fi, used to leave
  the page with neither an answer nor an error: the button stayed stuck and the status never came back. Now the
  page says the computer did not answer in time and keeps asking.
- Two tvpult instances over one data dir no longer lose a phone that signed in at the same moment (#65, #86): every
  session operation re-reads the shared sessions file and writes it back in one atomic step, and a sign-in and a
  revoke now hold that file in a lock of its own while they do it, so both phones stay signed in and a revocation
  stays revoked. Before, each instance only waited for itself, and the write that landed last carried its own older
  copy of the list — the other phone was signed out without a word. The lock is taken after the PIN has been checked,
  so a store the other instance is slow about never changes the answer a wrong PIN gets: the phone still hears "wrong
  PIN", not nothing.
- One id no longer names a TV and a soundbar at once (#57): `devices.toml` is checked when read, so a file
  where both types claim the same id is now refused with a single message naming both sections
  (`[tv.room] = [soundbar.room]`). Before, the file loaded and one of the two devices stayed unreachable
  behind the other's id.
- The ARP check works on macOS and on Linux without `net-tools` (#28): MACs with one-digit octets
  (`8c:79:f5:a:1b:2c`) are understood, Linux reads `/proc/net/arp` or `ip neigh` first, and when no source of the
  table works the log and the setup wizard say so. A TV that got a new address is found at once even while its
  old ARP entry is still there (#29).
- A mistake in `devices.toml` no longer ends in a traceback — or, from the desktop shortcut, in nothing at all
  (#30). The file is checked when read; the message names the section and the key (`[tv.living] host: …`), in
  English and Russian. The command line prints it with the file path; the shortcut opens the remote, which shows
  the mistake and the file. A device id may only have `a-z`, `0-9`, `-` and `_`; `host` must be an IPv4 address of
  the home network. The setup wizard writes the file in one step, like the settings page.
- Far fewer requests to the TVs while the remote is open (#33): one status per device every 2.5 s at most,
  shared by every open page (callers arriving meanwhile wait for the same answer, so a slow TV can't make
  requests pile up); the app on screen is asked about the last one seen first, the rest every 15 s at once;
  the app list is refreshed in the background; the ARP check runs once a minute; the page waits for one poll
  before sending the next.
- A TV that is simply off no longer makes tvpult scan the networks every minute while the page is open (#34):
  the background search backs off per device (1 → 2 → 5 → 15 minutes), starts over when the device answers, a
  page opens, a button is pressed for it or the laptop moved to another network, and skips a TV switched off
  from the remote.
- No console window flashes while the remote runs from the desktop shortcut (#36): `arp`, `tailscale` and
  PowerShell are started with `CREATE_NO_WINDOW` (`tools.run_tool`). Started from `pythonw`, a console program
  otherwise gets a visible console window of its own — once a minute per TV for the ARP check.
- Rough edges of the command line and shortcut mode (#37): a busy port is one line naming it and suggesting
  `--port` (no traceback, nothing left listening; on Windows a second server can no longer share the port);
  starting faster (no reverse-DNS lookup of the listening address); `app --lan` on a remote already running
  without phone access says so; a TV dropping between two calls is "offline", not a traceback; a key sequence
  interrupted by a reconnect carries on from the failed key instead of sending the first ones again; `vol`
  explains a wrong value and asks which soundbar when there are several; a phone no longer keeps shortcut mode
  running after the window is closed; the computer's page says when the LAN address changed; Wake-on-LAN uses
  the network's real mask.
- The setup wizard can no longer connect a different TV after a second search (#53): a candidate id belongs to
  the search that handed it out, so an id an older page still holds is refused with a message asking to search
  again instead of connecting whichever TV now happens to hold that place in the list.
- Text typed into a TV arrives once when the connection drops mid-string (#56): when the "end of text" confirm is lost
  during a reconnect, the driver resumes at that confirm instead of typing the whole string again. A retry that starts
  the request over, after the page found the TV at another address, is #92.
- One device answering with unexpected JSON no longer hides every healthy TV from a search (#58): such answers
  are skipped field by field and the scan keeps walking the host list.
- A soundbar reachable only on its configured Cast port is found again after it changes address (#59): the scan and
  the retries at the last address knock on that port, and an ARP-only fallback accepts a host only when it answers
  there. The other half is #91: an address that does not answer there is not remembered at all.
- Keyboard shortcuts belong to the TV screen (#60): the hotkeys always reach the TV while the remote page keeps
  its own controls, and Enter activates the button it stands on instead of also sending the TV's Enter.
- Wake-on-LAN takes the `mac` in any form written in `devices.toml` (#61): uppercase, `aa-bb-cc-dd-ee-ff` or
  without separators are normalized when the config is read.
- `tvpult --config … --data-dir … shortcut` carries those paths into the shortcut (#62): opening it starts the same
  profile the command pointed at, not the default one. Both flags are global, so they belong before the command; #88
  made the same paths survive a folder with a space in its name or a relative path.
- A config path that can't be read gives one line naming the file instead of a traceback (#63): a folder instead
  of a file has its own message, other read failures keep the OS reason, and a missing file still means the
  first-run wizard.
- A `--port` outside 1-65535 stops with one line naming the port before any server, window or QR appears (#64): `0`
  used to quietly listen on another port while everything showed port 0, and huge values died in a traceback. From the
  windowless shortcut the same line goes into `tvpult.log` instead (#94).
- A failed soundbar status check no longer leaves its network connection open (#66): each Cast client is closed
  when its wait fails.
- Two pages that press **Search** at the same moment no longer get the same id for two different TVs (#87): a
  search now publishes its list and its id token in one step, so a page is either paired with a TV its own
  search showed or asked to search again. Before, the list of one search could be handed out under the token of
  the other, and the page that pressed **Connect** next got the TV nobody there had chosen.
- The shortcut of a second profile no longer shows the TVs of the first one (#89): when the port is already
  taken, the remote on it names the two places it works with — its `devices.toml` and its data folder, both
  spelled out fully by the process that opened them — and only a start that matches both gets that window
  back. A different profile is named instead: both of its places, in the console and in the log file, with a
  hint to give this one a port of its own, which `tvpult shortcut --port` now does. A profile chosen by name
  is not opened on a port that names nothing, rather than show you somebody else's TVs; the shared default
  one still gets its window back, as it did before.
- Access denied on the config file is a localized error too (#90): the loader asks the file itself instead of
  trusting `exists()`, which on Python 3.14 answers `False` both for a missing file and for one it may not
  read. A folder tvpult is not let into no longer opens the setup wizard over a config that is only locked:
  the OS reason is named — one line on the command line, the remote's error page from the shortcut — instead
  of a `PermissionError` traceback. A genuinely missing file still means the setup wizard.
- A soundbar is only reported as found where it can actually be driven (#91): when its UUID matches at a
  host that does not answer on the port configured for it, the address is not remembered and the log says
  the port stays closed — instead of a device that appears online for a moment and never obeys again.
- Typing into the TV's text field is sent once per request (#92): when the text got through but the confirming
  key did not, and the remote page found the TV at a new address, the repeated request typed the whole string a
  second time — the field ended up with it twice. A retry of the same request now repeats only the confirm.
- A TV that answers the search with something other than text in its name or model field is still offered
  in the setup wizard (#93) — with that field left empty instead of Python's spelling of the value
  (`['QE55Q70A']`, `None`), which used to land on the card as the TV's name.
- A bad `--port` from the desktop shortcut no longer dies in silence (#94): the windowless start writes the
  reason into `tvpult.log` itself, so it is on disk when the process ends with code 2. Checking the range
  stays ahead of every file operation, so a data folder that will not open never hides that reason behind its
  own error; with no console and no log to write, the exit code is all the start leaves behind.
- A profile typed as a relative path no longer breaks the shortcut (#88), whether it came from a flag or from
  `TVPULT_DATA_DIR`/`TVPULT_CONFIG`. The flag case: `tvpult --data-dir "profile data" shortcut` wrote that
  folder absolute in the launch command but relative as the shortcut's working folder, so the macOS launcher
  ran `cd 'profile data' || exit 1` from `/` and gave up before Python started, and the Windows .lnk and the
  Linux menu entry were told to work in a folder that depends on where they were opened from. The environment
  case: the variable was never written into the command, so the started process read it again — relatively,
  from the folder the shortcut works in, two levels deep where the config and the log are one level up — or,
  without the variable inherited, opened the default profile instead. The launch command, the working folder
  and the icon now name one absolute folder; a profile nobody named is still left unnamed, so a shortcut of
  the shared default follows it when the user moves it.

### Security
- PIN sign-in (`--lan`) has an overall limit that actually stops guessing (#31): 20 wrong PINs within an hour from
  all addresses together pause sign-in for everyone until **New PIN** is pressed on the computer, whose page says
  so and counts the wrong PINs. Before, a device using many addresses could make ~180,000 guesses a day, and
  replacing the PIN after 30 didn't slow it down. Old failures age out, the right PIN clears them, empty
  per-address entries and expired sessions are dropped.
- The HTTP server is harder to misuse (#32): no page may frame the remote (`X-Frame-Options: DENY`,
  `frame-ancestors 'none'` — a site could otherwise make you click it); the page gets a strict
  Content-Security-Policy with a fresh nonce for its one script; a client that stays silent for 10 seconds is
  dropped instead of holding a thread; an unexpected error answers a fixed text (`internal`) and logs the
  details; at most 20 keys per request; `true`/`false` are no longer taken as a volume level.
- A device is only trusted when something confirms it (#55): a TV without `mac` and a soundbar without both a
  Cast UUID and a backup MAC were believed on an open port alone, so if the address later served another device,
  commands and the pairing token went to whoever answered. Both stay closed until a confirmation exists, and the
  remote — page and command line — names the missing one.
- The sign-in PIN stays out of `tvpult.log` (#54): a windowless (shortcut) launch wrote the LAN line with the
  live PIN to the log the error page asks users to attach; the local page and an interactive console still show
  the PIN.
- A pairing token stays private (#67). The token is what a TV hands out when it answers "Allow?", and with it
  every command is available — yet `samsungtvws` logged each new token at INFO, and a shortcut start writes INFO
  into `tvpult.log`, the very file the bug form asks people to attach. The library is now only heard from
  WARNING up (also under `--verbose`; a dropped channel is still a warning). A token file is made readable by
  its owner alone — however it appeared: written by the library, left 0644 by an older version, or put back by
  a refused repair. Both issue forms now say never to paste a token.

### Changed
- Looser lower bounds for the dependencies (`platformdirs>=4.0`, `tomlkit>=0.12`, `pychromecast>=14.0`,
  `segno>=1.5`, `samsungtvws>=3.0.2`); CI runs the tests on exactly these versions, installs the built wheel in a
  clean environment and runs it, and checks the formatting. Dependabot keeps the actions and `uv.lock` current. (#38)

### Added
- Releases go to PyPI from a tag (#9): pushing `vX.Y.Z` checks the version and the CHANGELOG section, runs the
  tests, builds and checks the package, publishes it with Trusted Publishing (no stored token) and makes the
  GitHub release — [docs/releasing.md](docs/releasing.md). CI now installs the built wheel with `uv tool install`
  on Windows, Linux and macOS and makes the shortcut there: a `.lnk` pointing at the tool's `pythonw`, a
  `.desktop` entry that passes `desktop-file-validate`, an `.app` bundle with a valid `Info.plist`.
- `tvpult shortcut` on Linux and macOS (#35): on Linux a menu entry (`.desktop`, plus one on the desktop if there
  is a desktop folder), on macOS an app in `~/Applications`; both start the remote without a terminal. The remote
  opens as its own window with Chrome, Chromium, Edge or Brave on these systems too. Before, the command failed
  there with a message about `pythonw`.
- Error messages in English and Russian too (#25): every error tvpult raises has a code and parameters
  (`errors.py`), worded in the dictionaries (`err.<code>`); the API answers with the code, the page and the command
  line show it in their language. The setup wizard's reasons for not trusting a TV are translated as well.
- CONTRIBUTING.md (running the tests, adding an app, texts in both languages, what a driver for another brand
  will need, pull request rules) and issue forms: "My TV is not found" (model, year, the TV's `/api/v2/` answer
  without MACs and ids), "Add an app", bug report; vulnerabilities go to private reporting. `tvpult --version`.
  SECURITY.md now says what a signed-in phone may change; the TV menu path for removing tvpult is the same
  everywhere (it differs on 2022+ sets). (#10)
- The app catalog is a data file, `src/tvpult/apps.json` (alias, names in English/Russian, regions, ids with
  the model years they were confirmed on), checked against its schema when loaded and by a test. A TV tries the
  ids seen on its own model year first. `tvpult catalog` lists it; CONTRIBUTING.md explains how to add an app. (#5)
- English and Russian everywhere (#6): the page picks the browser's language, with a switch in **⚙ settings**
  (remembered per browser); the command line, its help and the desktop shortcut's name ("TV Remote" /
  «Пульт ТВ») follow the system language — `TVPULT_LANG=en|ru` overrides. Two JSON dictionaries in the package
  (`locales/`), embedded into the page by the server, so the PIN screen is translated too; a test checks both
  have the same keys and placeholders and that every key the code uses exists. Power results and "cable" are
  now translated on the page instead of shown in English.
- Settings page (the "⚙" tab): rename or remove TVs and soundbars, connect a TV again (the old pairing token comes
  back if the TV says no), forget its token with directions for removing tvpult from the TV's own device list,
  Wake-on-LAN on/off, "search again" for devices that moved, and pick and order the quick-launch apps from those
  the TVs have. `devices.toml` is edited in place with `tomlkit` — comments and layout stay — checked before
  writing and replaced in one step; removing a device also deletes its token and remembered address. (#4)
- Phone access over the home network with a PIN (`serve --lan`, `app --lan`, `shortcut --lan`): the computer shows
  the address, a QR code and a 6-digit PIN; a phone enters it once and stays signed in for 30 days (HttpOnly,
  SameSite=Strict cookie; only hashes stored); sessions listed with readable device names and revocable; wrong
  PINs rate-limited (5 per address / 10 min; 30 in total renew the PIN). `SECURITY.md` with the threat model;
  private vulnerability reporting enabled. (#7)
- First-run setup wizard in the remote page: with nothing configured it finds every Samsung TV, lets you name
  each one and connect it (press Allow on the TV); the TV is added to `devices.toml` only after the TV agreed,
  appending a section and leaving everything else in the file untouched. More TVs later via the "+ ТВ" tab.
  Pairing accepts only candidates from the server's own last scan, and only ARP-confirmed ones. (#3)
- `tvpult find --all` (and `find` with no config) lists every Samsung TV on the network — model, year, MAC,
  whether it is configured; TVs the ARP table does not confirm are shown with the reason. The laptop's network is
  scanned with its real mask (capped at /22); VPN, WSL and Hyper-V adapters are never scanned. (#2)
- Config and data (pairing tokens, addresses, log) live in the user's directories (`platformdirs`), not next
  to the code; `tvpult init` creates the config from the shipped example, `tvpult paths` shows where things are;
  `--config` / `--data-dir` and `TVPULT_CONFIG` / `TVPULT_DATA_DIR` override. (#1)
- The desktop shortcut runs `pythonw -m tvpult app` from the environment tvpult is installed in, so it works
  for source checkouts and installed tools alike. (#1)
- CI on Windows, Linux and macOS with Python 3.12 and 3.13, ruff lint, package check. (#8)
- Remote page and command line for Samsung Tizen TVs: keys, apps, text input, power, status.
- Google Cast soundbar/speaker volume and mute.
- Device discovery by MAC (TV) / Cast UUID, confirmed against the ARP table; address book.
- Desktop shortcut mode: starts without a console, opens the remote as an app window, stops when it closes.
- Safety: key allowlist (no service-menu keys), Host/Origin/custom-header checks, identity check before commands.
