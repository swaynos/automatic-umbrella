# automatic-umbrella
Web automation for EA FC25.

## Setup

Requires Python `3.15.2` (managed via [pyenv](https://github.com/pyenv/pyenv) and pinned in `.python-version`).

### Create virtual environment and install dependencies

```bash
pyenv install 3.15.2
pyenv local 3.15.2
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
```

### Run

```bash
source .venv/bin/activate
python src/main.py
```

### Sign in and verify cookie preservation only

```bash
.venv/bin/python src/login.py --verify-session
```

This does **not** run SBCs or open packs. It signs in, closes Chrome, then
requires a cookie-only login in a fresh Chrome profile. Complete any EA
verification step in the browser, then press Enter in the terminal when prompted.
The automation pauses while you complete that step.

To test an existing session without ever entering credentials:

```bash
.venv/bin/python src/login.py --cookies-only --verify-session
```

### Record a browser flow

Use the project skill to start or reuse the dedicated, visible Chrome session
and show one native macOS **Record Flow** app. It never runs SBCs or opens
packs. Start the service and app with:

```bash
.venv/bin/python src/record_flow.py record
# Optional explicit name:
.venv/bin/python src/record_flow.py record --flow "Daily Bronze Upgrade"
```

This command does not start capture. If EA needs manual verification, complete
it in the visible browser and run the command again. Then right-click the
Record Flow Dock icon and choose **New Recording**. Without `--flow`, a
timestamped name is generated; an explicit `--flow` name is used on the next
Dock start.

Before starting, choose **Audio Input** from the Dock menu:

- **None — video only** records the browser viewport, actions, and structure
  snapshots without requesting microphone permission, activating an input, or
  creating audio files.
- **System Default** (the initial selection) resolves macOS's current default
  input once when each recording starts.
- Named input devices select that specific microphone.

The selection is remembered for this macOS user. A selected device that is
missing stays visibly unavailable; Record Flow never silently switches to a
different input. Audio selection is disabled from Start through Stop, including
while paused. A selected input is held constant across Pause/Resume. Choose
another input after stopping. Microphone permission is requested only when an
audio-enabled recording starts; video-only capture does not activate audio
hardware.

During a recording, one monochrome circular stop icon appears in the menu bar.
The cleaned black template uses macOS's adaptive label color, so it appears dark
on light menu bars and light on dark ones. Click it once to stop and save; the
icon is removed afterward. Use **Pause** and **Resume** in the Dock context
menu. That menu reports **Saved**, **Saved — video only**, or **Partial**, and
offers **Show recording in Finder**. There is no idle menu-bar item or
persistent control panel. Keep the app in the Dock with **Options → Keep in
Dock** if desired.

The recorder saves separate named flows under the ignored `recordings/`
directory. Every flow includes `browser.mp4`, `actions.jsonl`, sanitized
structure snapshots, and a manifest. Microphone recordings also include
`commentary.wav`; intentional video-only recordings contain no audio files.
The manifest records the requested mode, selection, and resolved input device.
Files are created with owner-only permissions. To check session status or
validate a recording:

```bash
.venv/bin/python src/record_flow.py status
.venv/bin/python src/record_flow.py verify "recordings/RECORDING DIRECTORY"
```

Capture is limited to the dedicated Chrome **page viewport**. It does not
record the desktop, browser toolbar, or system audio. If the selected input
stops producing samples during a recording, Record Flow stops and preserves the
available output as partial rather than switching devices. Structured logs omit
typed input values, URL query strings, and fragments. The video can show visible
page content, so pause before entering sensitive information. The first
release reports embedded frames that it cannot inspect. The authenticated
browser service stays open between flows; choose **Close Browser Session** in
the Dock menu (or run `record_flow.py close`) only when finished.

### Build and verify the native macOS app

The app uses the supplied **Glossy Ruby Record Glass** Dock artwork from
`native/RecordFlow/Resources/Glossy Ruby Record Glass Icon.png`. The menu-bar
stop control uses a cleaned transparent master derived from the supplied black
stop artwork, with monochrome template resources in
`native/RecordFlow/Resources/RecordFlowStopTemplate*.png`; the 18 px and 36 px
images provide standard and Retina representations. The build script packages
these resources and creates the native multi-resolution `RecordFlow.icns`:

```bash
./scripts/build-record-flow.sh
```

Run the dedicated UI test on macOS to exercise the actual Dock and menu-bar
controls against an isolated local Selenium fixture:

```bash
.venv/bin/python -B tests/macos/test_record_flow_ui.py
```

The UI test requires user-authorized Accessibility, input-event, and screen
capture access, plus microphone access for the app. It checks template alpha,
Retina dimensions, and native light/dark rendering, then exercises the actual
Dock and menu-bar controls against a local fixture. It never uses EA or account
credentials, limits the disposable capture with an independent 90-second
watchdog, validates complete and interrupted output, and leaves screenshots and
recordings under the ignored `.build/record-flow-ui-*` evidence directory.
The test exercises denial handling with an explicit test-only override; it does
not change the app's TCC grant. Any real macOS privacy prompt remains under the
user's control.

### Experimental Playwright Codegen flow prototype

The Codegen prototype is separate from the narrated Selenium recorder. It uses
the installed Playwright Codegen CLI, requires an explicit initial-origin
allowlist, and accepts only loopback origins. Do not use it with EA, credentials,
or private data while the prototype is under evaluation. For a disposable local page:

```bash
.venv/bin/python src/record_flow.py codegen \
  --flow "Local fixture" \
  --url "http://127.0.0.1:18765/" \
  --allow-origin "http://127.0.0.1:18765"
```

Operate the visible Playwright Codegen browser yourself, then close it to
sanitize and save the generated actions. Raw generated source is temporary,
owner-only, and removed after parsing. The separate Codegen profile is stored
under the private state directory; it does not import the Selenium login.
Validate a saved prototype with:

```bash
.venv/bin/python src/record_flow.py verify-codegen "recordings/CODEGEN DIRECTORY"
```

This prototype records ordered generated actions and supported locators only.
It does not provide timestamps, page snapshots, observed action outcomes, or
synchronized microphone controls. A clean result is not proof that an action
succeeded. Keep using the existing `record` flow for narrated capture. The
local blind-recall check used browser-tool interaction, not a Codegen session;
see [`docs/codegen-prototype.md`](docs/codegen-prototype.md) for the current
gate status and known limits.

Use `.venv/bin/python` (or activate `.venv`); the system Python may not have the
required dependencies.

### Setting Up Visual Studio Code
1. Open the project folder in Visual Studio Code.
2. Press `Cmd+Shift+P` (or `Ctrl+Shift+P`), run `Python: Select Interpreter`, and select `.venv/bin/python`.

## .env
Create `.env` in the repository root using `.env.example` as a template.
It is loaded regardless of the working directory; existing environment variables
take precedence. Keep it private (`chmod 600 .env`) and never commit credentials.

The login variables are:
```
APP_URL=https://www.ea.com/ea-sports-fc/ultimate-team/web-app/
EMAIL=your_email@example.com
PASSWORD="your_password"
```

Other optional settings include:
```
DAILY_SIMPLE_BRONZE_SBC_NAMES=Daily Bronze Upgrade,Daily Login Upgrade
DAILY_SIMPLE_SILVER_SBC_NAMES=Daily Silver Upgrade
PACK_NAMES=BRONZE PLAYERS PREMIUM,SMALL BRONZE PLAYERS,SILVER PLAYERS PREMIUM,Small Silver Players Pack,Super Bronze Pack
GOLD_PACK_NAMES=x11 Gold Players Pack
```
<br>

### Saved sessions

Cookies are saved only after the authenticated app navigation is visible.
The default location is
`~/.local/state/automatic-umbrella/cookies.json` (or beneath `XDG_STATE_HOME`).
To override it, set `COOKIES_FILE` to an absolute path **outside the repository**.
Cookie files are written atomically with owner-only permissions (`0600`).

An existing `COOKIES_FILE=cookies.json` setting uses the new private location.
An old repository-root `cookies.json` is read as a migration fallback and
restricted to owner-only access, but is not overwritten or deleted.
Cookie domains are preserved; only cookies scoped to the EA app and its
approved sign-in hosts are restored. Missing, malformed, and expired cookies
fall back to sign-in. EA can revoke sessions or require verification again.

### Optional Gmail verification

For email verification, an optional helper delegates to your existing
`~/Git/second-brain` and `~/Git/gmail-scanner` installations. This project
does not need Gmail packages or Gmail credentials. The `second-brain` Gmail
credentials must already be configured as described in its `systems/gmail.md`.
To opt in, add the following to this project's `.env`:

```dotenv
GMAIL_EA_VERIFICATION=true
# Exact sender and recipient from your EA verification email; no wildcards.
GMAIL_EA_SENDER=your-confirmed-ea-sender@ea.com
GMAIL_EA_RECIPIENT=your-gmail-address@example.com
# Optional when second-brain is installed elsewhere:
# GMAIL_EA_HELPER=/absolute/path/to/second-brain/bin/gmail-ea-verification
```

The sender must be an exact address at `ea.com` or `e.ea.com`; configure the
actual sender independently, rather than copying the placeholder above. The
recipient is the address on the verification message, which can differ from
your EA login email.

The helper reads Inbox and Gmail Spam in read-only mode, searches only mail
received after the current login attempt, and requires the exact addresses,
an EA-aligned Gmail DKIM pass, and a single six-digit code. It does not cache
mail or change message flags. Codes travel only through local process pipes and
are not printed or logged. Lookup is bounded; if it fails or the code screen
is not recognized, complete verification manually. CAPTCHA and the choice to
send a code are always manual. EA may change its email or login form, so this
optional path is intentionally conservative.
The app can request fresh authentication (`prompt=login`) even with saved
cookies. Normal startup honors that request using this project's Selenium
EA login adapter, configured credentials, and optional email verification.
It does not depend on `prometheus-browser` or replace interactive sign-in
with a silent OAuth probe. Only the explicit cookie-only verification mode
uses EA's existing OAuth request with `prompt=none`, preserving the original
client and approved callback.

If a challenge or unfamiliar login page needs you, Record Flow leaves its
dedicated Chrome window open with capture and microphone off. Complete the
manual step, then run `.venv/bin/python src/record_flow.py record` again to
hand control back and verify access. The recorder does not poll the browser
during manual sign-in or replay failed submissions. It requires visible app
navigation with no visible sign-in/verification controls before saving a
session or allowing capture; a redirect alone is not success.

These variables can be used to toggle the flow control of the application:
```
# Step 1. Solve SBC's
SOLVE_DAILY_CHALLENGES=True
GOLD_UPGRADE=False
SPECIAL_UPGRADE=False
TOTY_CRAFTING_UPGRADE=False

# Step 2. Open Packs
OPEN_CHEAP_PACKS=False
OPEN_GOLD_PACKS=False

# Gold Upgrade Parameters
GOLD_UPGRADE_COUNT=1
GOLD_UPGRADE_USE_SBC_STORAGE=True

# Special Upgrade Parameters
SPECIAL_UPGRADE_NAME="82+ Combo Upgrade"
SPECIAL_UPGRADE_COUNT=2
SPECIAL_UPGRADE_RARE_COUNT=0
SPECIAL_UPGRADE_USE_SBC_STORAGE=True
```

Please see ```config.py``` for other configuration options.

## Tests

```bash
.venv/bin/python -B -m unittest discover -s tests -v
```

## setup.py
This script was written when moving code to a new machine. It will help resolve issues with webdriver-manager. On macOS there may be an additional step outside of the IDE to allow execution of the binaries through the operating system | Security settings.
