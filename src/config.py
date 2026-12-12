import os
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

# Resolve configuration independently of the process's working directory.
# Real environment variables take precedence over .env.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env", override=False)

# Global static config
APP_URL = os.getenv("APP_URL", "https://www.ea.com/ea-sports-fc/ultimate-team/web-app/")
EMAIL = os.getenv("EMAIL")
PASSWORD = os.getenv("PASSWORD")
# Optional, local-only Gmail delegation. Sender must be configured explicitly.
GMAIL_EA_VERIFICATION = os.getenv("GMAIL_EA_VERIFICATION", "false").lower() in ("true", "1", "t")
GMAIL_EA_SENDER = os.getenv("GMAIL_EA_SENDER", "")
GMAIL_EA_RECIPIENT = os.getenv("GMAIL_EA_RECIPIENT", "")
GMAIL_EA_HELPER = os.getenv(
    "GMAIL_EA_HELPER", str(Path.home() / "Git" / "second-brain" / "bin" / "gmail-ea-verification")
)
DEFAULT_WAIT_DURATION = int(os.getenv("DEFAULT_WAIT_DURATION", 10))
LONGER_WAIT_DURATION = int(os.getenv("LONGER_WAIT_DURATION", DEFAULT_WAIT_DURATION + 15))
APP_ORIGIN = f"{urlsplit(APP_URL).scheme}://{urlsplit(APP_URL).netloc}"
AUTH_ORIGINS = (APP_ORIGIN,)
if urlsplit(APP_URL).hostname in ("ea.com", "www.ea.com"):
    AUTH_ORIGINS += ("https://accounts.ea.com", "https://signin.ea.com")

STATE_DIRECTORY = Path(
    os.getenv("XDG_STATE_HOME", str(Path.home() / ".local" / "state"))
).expanduser() / "automatic-umbrella"
_cookies_file = os.getenv("COOKIES_FILE", "cookies.json")
# Keep old .env files working without continuing to store sessions in the repo.
COOKIES_FILE = (
    STATE_DIRECTORY / "cookies.json"
    if _cookies_file == "cookies.json"
    else Path(_cookies_file).expanduser()
)
if not COOKIES_FILE.is_absolute():
    COOKIES_FILE = PROJECT_ROOT / COOKIES_FILE
LEGACY_COOKIES_FILE = PROJECT_ROOT / "cookies.json"
DAILY_SIMPLE_BRONZE_SBC_NAMES = os.getenv("DAILY_SIMPLE_BRONZE_SBC_NAMES", "Daily Bronze Upgrade").split(',')
DAILY_SIMPLE_SILVER_SBC_NAMES = os.getenv("DAILY_SIMPLE_SILVER_SBC_NAMES", "Daily Silver Upgrade").split(',')
PACK_NAMES = os.getenv("PACK_NAMES", "BRONZE PLAYERS PREMIUM,SMALL BRONZE PLAYERS,SILVER PLAYERS PREMIUM,Small Silver Players Pack,Super Bronze Pack").split(',')
GOLD_PACK_NAMES = os.getenv("GOLD_PACK_NAMES", "x11 Gold Players Pack").split(',')
OPEN_GOLD_PACKS = os.getenv("OPEN_GOLD_PACKS", "false").lower() in ("true", "1", "t")
OPEN_CHEAP_PACKS = os.getenv("OPEN_CHEAP_PACKS", "false").lower() in ("true", "1", "t")
SOLVE_DAILY_CHALLENGES = os.getenv("SOLVE_DAILY_CHALLENGES", "true").lower() in ("true", "1", "t")
GOLD_UPGRADE = os.getenv("GOLD_UPGRADE", "false").lower() in ("true", "1", "t")
GOLD_UPGRADE_COUNT = int(os.getenv("GOLD_UPGRADE_COUNT", 1))
GOLD_UPGRADE_USE_SBC_STORAGE = os.getenv("GOLD_UPGRADE_USE_SBC_STORAGE", "false").lower() in ("true", "1", "t")
SPECIAL_UPGRADE = os.getenv("SPECIAL_UPGRADE", "false").lower() in ("true", "1", "t")
SPECIAL_UPGRADE_NAME = os.getenv("SPECIAL_UPGRADE_NAME", "82+ Combo Upgrade")
SPECIAL_UPGRADE_COUNT = int(os.getenv("SPECIAL_UPGRADE_COUNT", 1))
SPECIAL_UPGRADE_RARE_COUNT = int(os.getenv("SPECIAL_UPGRADE_RARE_COUNT", 1))
SPECIAL_UPGRADE_USE_SBC_STORAGE = os.getenv("SPECIAL_UPGRADE_USE_SBC_STORAGE", "false").lower() in ("true", "1", "t")
SPECIAL_CRAFTING_UPGRADE = os.getenv("SPECIAL_CRAFTING_UPGRADE", "false").lower() in ("true", "1", "t")
SPECIAL_CRAFTING_UPGRADE_USE_SBC_STORAGE = os.getenv("SPECIAL_CRAFTING_UPGRADE_USE_SBC_STORAGE", "false").lower() in ("true", "1", "t")

# OpenAI Config
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o")
