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

Recording is provided by the separate [Record Flow project](../record-flow/README.md)
at `~/Git/record-flow`. Follow that project's installation instructions first,
including its own virtual environment and native app build. This repository
contains only a launcher and integration skill, not a recorder implementation.

```bash
./scripts/record-flow.sh record
# Optional name for the next Dock recording:
./scripts/record-flow.sh record --flow "Daily Bronze Upgrade"
```

The launcher uses Record Flow's interpreter and working directory, forwarding
arguments, output, and exit status unchanged. A missing checkout, interpreter,
or CLI produces setup guidance; it never installs dependencies or falls back
to an old local recorder.

`record` opens Chrome at `about:blank`, or reuses its existing session without
navigating, and opens the Dock app. It does not start capture. Navigate to EA
or another HTTP/HTTPS website in the original tab and sign in manually if needed,
before recording. Choose audio input and **New Recording** in the Dock menu;
use its **Pause**/**Resume** controls and the temporary menu-bar stop icon.
This does not run SBCs or open packs. Record Flow does not import this project's
credentials, cookies, or authenticated browser; no sign-in handback command is
needed.

```bash
./scripts/record-flow.sh status
./scripts/record-flow.sh verify "/absolute/path/to/recording"
# Only when finished with the browser session:
./scripts/record-flow.sh close
```

New recordings belong to `~/Git/record-flow/recordings/`; private state belongs
to Record Flow. Use absolute output paths when validating or referencing them
from this project. Old local recordings, private state, and build evidence are
left untouched and remain ignored.

Capture is limited to the dedicated page viewport. Video can show sensitive
content even though structured logs omit typed values; pause before sensitive
work. The user operates the browser, and a recording is not permission to replay
actions or change automation. Report partial results and capture gaps accurately.
See the external project's README for playback, supported browser surfaces,
native build/testing, experimental Codegen, and current validation limitations.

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
