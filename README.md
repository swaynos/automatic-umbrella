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

### Record a narrated browser flow

Use the project skill by asking to **record** a named flow. The skill opens or
reuses a dedicated, visible Chrome session, verifies EA login, then shows a
native macOS **Record Flow** panel. It never runs SBCs or opens packs.

You operate the browser and narrate. Click **Start** when ready. Use **Pause**
before sensitive work, **Resume** when ready, and **Stop** to save. The menu
bar shows a red recording state only while the microphone is capturing. The
panel also shows the microphone input level. macOS may show its own microphone
privacy indicator.

Manual start is available with:

```bash
.venv/bin/python src/record_flow.py record --flow "Daily Bronze Upgrade"
```

The first run builds the native panel. If EA needs manual verification, complete
it in the visible browser and run the command again. The microphone permission
request appears only after you click **Start**.

The recorder saves separate named flows under the ignored `recordings/`
directory. Each flow includes `browser.mp4`, `commentary.wav`,
`actions.jsonl`, sanitized structure snapshots, and a manifest. Files are
created with owner-only permissions. To check session status or validate a
recording:

```bash
.venv/bin/python src/record_flow.py status
.venv/bin/python src/record_flow.py verify "recordings/RECORDING DIRECTORY"
```

Capture is limited to the dedicated Chrome **page viewport**. It does not
record the desktop, browser toolbar, or system audio. Structured logs omit
typed input values, URL query strings, and fragments. The video can show visible
page content, so pause before entering sensitive information. The first
release reports embedded frames that it cannot inspect. Keep the recorder
open between flows to reuse the authenticated browser; select **Close session**
when finished.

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
The app currently requests forced authentication (`prompt=login`), even with
valid cookies. When restoring cookies, the adapter uses EA's existing OAuth
request with `prompt=none` to check SSO, preserving the original client and
approved callback. It never treats a redirect alone as a successful login.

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
