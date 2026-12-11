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

### Setting Up Visual Studio Code
1. Open the project folder in Visual Studio Code.
2. Press `Cmd+Shift+P` (or `Ctrl+Shift+P`), run `Python: Select Interpreter`, and select `.venv/bin/python`.

## .env
This file will be used to store sensitive information such as email and password, as well as user configuration settings. Create this file, and here are the minimum expected variables:
```
APP_URL=https://www.ea.com/ea-sports-fc/ultimate-team/web-app/
EMAIL = "your_email@example.com"
PASSWORD = "your_password"
COOKIES_FILE=cookies.json
DAILY_SIMPLE_BRONZE_SBC_NAMES=Daily Bronze Upgrade,Daily Login Upgrade
DAILY_SIMPLE_SILVER_SBC_NAMES=Daily Silver Upgrade
PACK_NAMES=BRONZE PLAYERS PREMIUM,SMALL BRONZE PLAYERS,SILVER PLAYERS PREMIUM,Small Silver Players Pack,Super Bronze Pack
GOLD_PACK_NAMES=x11 Gold Players Pack
```
<br>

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

## setup.py
This script was written when moving code to a new machine. It will help resolve issues with webdriver-manager. On macOS there may be an additional step outside of the IDE to allow execution of the binaries through the operating system | Security settings.