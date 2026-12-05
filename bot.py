import os
import sys
import shutil
import asyncio
import threading
import time
import datetime
import bisect
import json
import re
import sqlite3
import zipfile
import logging
import random
import base64
import struct
import ast
import traceback
from typing import Dict, List, Optional, Tuple, Set, Any

from telethon import TelegramClient, events, Button
from telethon.sessions import StringSession, SQLiteSession, MemorySession
from telethon.errors import (
    SessionPasswordNeededError,
    UserDeactivatedBanError,
    UserDeactivatedError,
    AuthKeyUnregisteredError,
    AuthKeyDuplicatedError,
    FloodWaitError,
    PhoneNumberBannedError,
    PhoneNumberInvalidError,
    PhoneCodeInvalidError,
    PhoneCodeExpiredError,
    PasswordHashInvalidError,
    PeerFloodError,
    UserPrivacyRestrictedError,
    ApiIdInvalidError,
    ApiIdPublishedFloodError
)
from telethon.tl import functions, types
from telethon.tl.types import InputPhoneContact
from telethon.tl.functions.account import UpdateProfileRequest
from telethon.tl.functions.photos import UploadProfilePhotoRequest
from telethon.tl.functions.auth import RequestPasswordRecoveryRequest
from telethon.tl.tlobject import TLObject, TLRequest
from telethon.tl.alltlobjects import tlobjects
from opentele.td import TDesktop
from opentele.tl import TelegramClient as OpenteleClient
from opentele.api import UseCurrentSession

# ─── Permanent Telethon Event Loop Immunity & Windows Selector Setup ───
if sys.platform == 'win32':
    try:
        if not isinstance(asyncio.get_event_loop_policy(), asyncio.WindowsSelectorEventLoopPolicy):
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    except Exception:
        pass

try:
    _loop = asyncio.get_event_loop()
except RuntimeError:
    _loop = asyncio.new_event_loop()
    asyncio.set_event_loop(_loop)

from telethon.client.telegrambaseclient import TelegramBaseClient
from telethon.client.users import UserMethods

# Globally patch Telethon so client._loop is always synchronized to the active running loop
_orig_telethon_connect = TelegramBaseClient.connect
async def _patched_telethon_connect(self, *args, **kwargs):
    try:
        self._loop = asyncio.get_running_loop()
    except Exception:
        pass
    return await _orig_telethon_connect(self, *args, **kwargs)

TelegramBaseClient.connect = _patched_telethon_connect

_orig_telethon_call = UserMethods._call
async def _patched_telethon_call(self, sender, request, ordered=False, flood_sleep_threshold=None):
    try:
        self._loop = asyncio.get_running_loop()
    except Exception:
        pass
    return await _orig_telethon_call(self, sender, request, ordered=ordered, flood_sleep_threshold=flood_sleep_threshold)

UserMethods._call = _patched_telethon_call

# Globally harden TLObject.serialize_bytes against any non-bytes/str input (int, None, float, etc.)
_orig_serialize_bytes = TLObject.serialize_bytes
@staticmethod
def _hardened_serialize_bytes(data):
    if not isinstance(data, (bytes, str)):
        logging.warning(f"[IMMUNITY] Auto-converting {type(data)} to str in serialize_bytes: {repr(data)}")
        data = str(data or "")
    return _orig_serialize_bytes(data)

TLObject.serialize_bytes = _hardened_serialize_bytes

logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
# Mute Telethon internal MTProto transport keepalives & reconnect logs
logging.getLogger("telethon").setLevel(logging.WARNING)
logging.getLogger("telethon.network").setLevel(logging.CRITICAL)
logging.getLogger("telethon.network.mtprotosender").setLevel(logging.CRITICAL)
logging.getLogger("telethon.network.connection").setLevel(logging.CRITICAL)
logging.getLogger("telethon.network.connection.tcpfull").setLevel(logging.CRITICAL)
logging.getLogger("telethon.client.telegrambaseclient").setLevel(logging.ERROR)

# Suppress harmless asyncio / socket / pyaes unraisable GC exceptions
def _bot_unraisablehook(unraisable):
    obj = str(getattr(unraisable, "object", ""))
    exc = str(getattr(unraisable, "exc_value", ""))
    if "Connection._recv_loop" in obj or "pyaes" in obj or "GeneratorExit" in exc:
        return
    if "coroutine" in obj and ("GeneratorExit" in exc or "cancelled" in exc.lower()):
        return

sys.unraisablehook = _bot_unraisablehook

# ─── Configuration & Constants ───
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

# ─── Persistent Storage Directory Auto-Detection (Railway Volume /app/data) ───
VOLUME_DIR = os.environ.get("PERSISTENT_DATA_DIR", "").strip()
if not VOLUME_DIR:
    if os.path.exists("/app/data") and os.path.isdir("/app/data"):
        VOLUME_DIR = "/app/data"
    else:
        VOLUME_DIR = "."

try:
    os.makedirs(VOLUME_DIR, exist_ok=True)
except Exception:
    pass

# Seed default config files into persistent volume on first run if needed
if VOLUME_DIR != ".":
    _base_dir = os.path.dirname(os.path.abspath(__file__))
    for _seed_file in ["admin_config.json", "user_lang.json", "user_device_prefs.json"]:
        _dest = os.path.join(VOLUME_DIR, _seed_file)
        _src = os.path.join(_base_dir, _seed_file)
        if not os.path.exists(_dest) and os.path.exists(_src):
            try:
                shutil.copy2(_src, _dest)
                logging.info(f"[VOLUME] Seeded {_seed_file} into persistent volume: {_dest}")
            except Exception as _seed_err:
                logging.warning(f"[VOLUME] Could not seed {_seed_file}: {_seed_err}")

raw_env_token = os.environ.get("BOT_TOKEN", "").strip().strip("'\"")
if not raw_env_token or ":" not in raw_env_token:
    raise RuntimeError("BOT_TOKEN must be configured with a valid Telegram bot token.")
BOT_TOKEN = raw_env_token

raw_api_id = os.environ.get("API_ID", "").strip().strip("'\"")
try:
    DEFAULT_API_ID = int(raw_api_id)
except ValueError as exc:
    raise RuntimeError("API_ID must be configured as an integer.") from exc

raw_api_hash = os.environ.get("API_HASH", "").strip().strip("'\"")
if len(raw_api_hash) != 32:
    raise RuntimeError("API_HASH must be configured as a 32-character Telegram API hash.")
DEFAULT_API_HASH = raw_api_hash
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(VOLUME_DIR, "user_data")).strip()
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except Exception:
    pass
GLOBAL_MAX_CONCURRENT_TASKS = int(os.environ.get("MAX_CONCURRENT_TASKS", "20").strip())

class DynamicGlobalSemaphore:
    """Thread-safe and loop-resilient Global Semaphore that dynamically attaches to active loop."""
    def __init__(self, limit: int):
        self.limit = limit
        self._sem = None
        self._loop = None

    def _get_sem(self):
        curr_loop = asyncio.get_running_loop()
        if self._sem is None or self._loop != curr_loop:
            self._sem = asyncio.Semaphore(self.limit)
            self._loop = curr_loop
        return self._sem

    async def __aenter__(self):
        return await self._get_sem().__aenter__()

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return await self._get_sem().__aexit__(exc_type, exc_val, exc_tb)

GLOBAL_SEMAPHORE = DynamicGlobalSemaphore(GLOBAL_MAX_CONCURRENT_TASKS)
USER_MAX_CONCURRENT_TASKS = 6
CONNECT_TIMEOUT = 15
EDIT_DEBOUNCE_INTERVAL = 1.0

# Safe Atomic File Operations for High Concurrency (100+ users)
_json_write_lock = threading.Lock()

def atomic_save_json(filepath: str, data: Any):
    """Safely and atomically writes JSON to disk on Windows with file locking and retry."""
    with _json_write_lock:
        temp_file = f"{filepath}.tmp_{os.getpid()}_{int(time.time()*1000)}"
        for attempt in range(3):
            try:
                with open(temp_file, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
                os.replace(temp_file, filepath)
                return
            except Exception as e:
                time.sleep(0.05)
                if attempt == 2:
                    logging.error(f"Error saving {filepath}: {e}")
            finally:
                if os.path.exists(temp_file):
                    try:
                        os.remove(temp_file)
                    except Exception:
                        pass

# ─── Standard Telegram DC IP Map ───
DEFAULT_DC_IPS = {
    1: ("149.154.175.53", 443),
    2: ("149.154.167.51", 443),
    3: ("149.154.175.100", 443),
    4: ("149.154.167.91", 443),
    5: ("91.108.56.130", 443),
}

# Purge any old / corrupt bot session files from volume or local directory to ensure fresh bot auth
for _candidate in [
    os.path.join(VOLUME_DIR, "bot_session.session"),
    os.path.join(VOLUME_DIR, "bot_session.session-journal"),
    "bot_session.session",
    "bot_session.session-journal"
]:
    if os.path.exists(_candidate):
        try:
            os.remove(_candidate)
            logging.info(f"[CLEANUP] Purged stale bot session file: {_candidate}")
        except Exception:
            pass

# ─── Global Bot Instance & In-Memory Stores ───
# Use persistent StringSession on cloud storage (Railway Volume /app/data):
# 100% immune to SQLite database locks/missing table bugs, and avoids repeated token re-login FloodWait on restarts.
SESSION_STRING_FILE = os.path.join(VOLUME_DIR, "bot_session.string")
_saved_session_str = ""
if os.path.exists(SESSION_STRING_FILE):
    try:
        with open(SESSION_STRING_FILE, "r", encoding="utf-8") as f:
            _saved_session_str = f.read().strip()
        if _saved_session_str:
            logging.info("[SESSION] Loaded existing session string from persistent volume.")
    except Exception as _e:
        logging.warning(f"[SESSION] Could not read {SESSION_STRING_FILE}: {_e}")

bot_session = StringSession(_saved_session_str)

bot = TelegramClient(
    session=bot_session,
    api_id=int(DEFAULT_API_ID),
    api_hash=str(DEFAULT_API_HASH).strip(),
    device_model="Linux Server",
    system_version="Debian 12",
    app_version="1.0.0",
    lang_code="en",
    system_lang_code="en"
)
bot.api_id = int(DEFAULT_API_ID)
bot.api_hash = str(DEFAULT_API_HASH).strip()

user_state: Dict[int, Dict[str, Any]] = {}
user_default_2fa: Dict[int, str] = {}    # user_id -> default / old 2FA password
user_new_2fa_mode: Dict[int, str] = {}   # user_id -> 'keep' | 'new' | 'remove'
user_new_2fa_pwd: Dict[int, str] = {}    # user_id -> new 2FA password
user_recreate_pending: Dict[int, Dict[str, Any]] = {} # user_id -> pending recreate context
user_active_batch: Dict[int, List[str]] = {}
user_last_check: Dict[int, Dict[str, List[str]]] = {}  # user_id -> {'live': [...], 'dead': [...]}
user_fwd_delay: Dict[int, int] = {}      # user_id -> delay seconds (3, 5, 10)
upload_buffers: Dict[int, Dict[str, Any]] = {}
user_pending_batch: Dict[int, Dict[str, Any]] = {} # user_id -> uploaded batch waiting for tool selection
busy_users: Set[int] = set()

# ─── Persistent User Language Preferences ───
USER_LANG_FILE = os.path.join(VOLUME_DIR, "user_lang.json")
user_lang: Dict[int, str] = {}           # user_id -> 'km' | 'en' | 'zh'

def load_user_lang() -> Dict[int, str]:
    """Loads explicitly saved language preferences from user_lang.json."""
    langs: Dict[int, str] = {}
    if os.path.exists(USER_LANG_FILE):
        try:
            with open(USER_LANG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    for k, v in data.items():
                        try:
                            langs[int(k)] = str(v)
                        except (ValueError, TypeError):
                            pass
        except Exception as e:
            logging.error(f"Error loading user_lang.json: {e}")
    return langs

def save_user_lang(prefs: Dict[int, str]):
    """Persists user language preferences to user_lang.json safely."""
    atomic_save_json(USER_LANG_FILE, {str(k): v for k, v in prefs.items()})

# Preload language preferences on module import
user_lang.update(load_user_lang())

def has_user_set_lang(user_id: Optional[int]) -> bool:
    """Returns True if the user has explicitly selected a language before."""
    if not user_id:
        return False
    if user_id in user_lang:
        return True
    prefs = load_user_lang()
    if user_id in prefs:
        user_lang[user_id] = prefs[user_id]
        return True
    return False

def get_user_lang(user_id: Optional[int]) -> str:
    """Returns the user's chosen language, defaulting to 'km'."""
    if not user_id:
        return "km"
    if user_id in user_lang:
        return user_lang[user_id]
    prefs = load_user_lang()
    if user_id in prefs:
        user_lang[user_id] = prefs[user_id]
        return prefs[user_id]
    return "km"

def set_user_lang(user_id: int, lang: str):
    """Sets and saves the user's language preference to disk permanently."""
    if lang not in ["km", "en", "zh"]:
        lang = "km"
    user_lang[user_id] = lang
    prefs = load_user_lang()
    prefs[user_id] = lang
    save_user_lang(prefs)

    # Also record in admin_config.json for dual redundancy
    try:
        cfg = load_admin_config()
        all_u = cfg.setdefault("all_users", {})
        uid_str = str(user_id)
        if uid_str in all_u and isinstance(all_u[uid_str], dict):
            all_u[uid_str]["lang"] = lang
            save_admin_config(cfg)
    except Exception:
        pass

# ─── Admin Control & Access System ───
ADMIN_CONFIG_FILE = os.path.join(VOLUME_DIR, "admin_config.json")
BOT_START_TIME = time.time()

def load_admin_config() -> dict:
    default_config = {
        "admin_ids": [],
        "access_mode": "public",
        "maintenance_mode": False,
        "device_mode": "all_windows",
        "user_device_policy": "allow_user_choice",
        "whitelist_users": [],
        "banned_users": [],
        "all_users": {}
    }
    if not os.path.exists(ADMIN_CONFIG_FILE):
        try:
            with open(ADMIN_CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(default_config, f, indent=2)
        except Exception:
            pass
        return default_config
    try:
        with open(ADMIN_CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            for k, v in default_config.items():
                if k not in data:
                    data[k] = v
    except Exception:
        data = default_config

    env_admin = os.environ.get("ADMIN_ID", "").strip()
    if env_admin:
        try:
            aid = int(env_admin)
            if "admin_ids" not in data:
                data["admin_ids"] = []
            if aid not in data["admin_ids"]:
                data["admin_ids"].append(aid)
            if "whitelist_users" not in data:
                data["whitelist_users"] = []
            if aid not in data["whitelist_users"]:
                data["whitelist_users"].append(aid)
        except Exception:
            pass
    return data

def save_admin_config(cfg: dict):
    atomic_save_json(ADMIN_CONFIG_FILE, cfg)

def is_admin(user_id: int) -> bool:
    cfg = load_admin_config()
    return user_id in cfg.get("admin_ids", [])

def is_whitelisted(user_id: int) -> bool:
    if is_admin(user_id):
        return True
    cfg = load_admin_config()
    return user_id in cfg.get("whitelist_users", [])

def is_banned(user_id: int) -> bool:
    cfg = load_admin_config()
    return user_id in cfg.get("banned_users", [])

def is_maintenance() -> bool:
    cfg = load_admin_config()
    return bool(cfg.get("maintenance_mode", False))

def get_access_mode() -> str:
    cfg = load_admin_config()
    return cfg.get("access_mode", "public")

def record_user(user_id: int, first_name: str = "", last_name: str = "", username: str = "", increment_usage: bool = True):
    cfg = load_admin_config()
    uid_str = str(user_id)
    all_u = cfg.setdefault("all_users", {})
    name = f"{first_name or ''} {last_name or ''}".strip() or "Telegram User"
    un = f"@{username}" if username else "-"
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")

    # Sync language state
    cur_u_lang = user_lang.get(user_id)

    if uid_str not in all_u:
        all_u[uid_str] = {
            "id": user_id,
            "name": name,
            "username": un,
            "joined_at": now_str,
            "last_active": now_str,
            "usage_count": 1 if increment_usage else 0,
            "lang": cur_u_lang or "km"
        }
        if not cfg.get("admin_ids"):
            cfg["admin_ids"] = [user_id]
        save_admin_config(cfg)
    else:
        if name and name != "Telegram User":
            all_u[uid_str]["name"] = name
        if un and un != "-":
            all_u[uid_str]["username"] = un
        all_u[uid_str]["last_active"] = now_str
        if cur_u_lang:
            all_u[uid_str]["lang"] = cur_u_lang
        elif "lang" in all_u[uid_str]:
            user_lang[user_id] = all_u[uid_str]["lang"]
        if increment_usage:
            all_u[uid_str]["usage_count"] = all_u[uid_str].get("usage_count", 0) + 1
        save_admin_config(cfg)

def check_user_access(user_id: int) -> Tuple[bool, Optional[str]]:
    if is_banned(user_id):
        return False, "user_banned_alert"
    if is_admin(user_id):
        return True, None
    if is_maintenance():
        return False, "maintenance_alert"
    if get_access_mode() == "private" and not is_whitelisted(user_id):
        return False, "private_access_alert"
    return True, None

def get_api_credentials(dev_prof: Optional[dict] = None) -> Tuple[int, str]:
    """
    Returns (api_id, api_hash).
    If custom api_id and api_hash are configured in admin_config.json, returns admin override.
    Otherwise, returns the authentic official Telegram API pair matching the device profile:
    - Android Mobile: API 6 / "eb06d4abfb49dc3eeb1aeb98ae0f581e"
    - iOS Mobile: API 10840 / "b80c58e6215b49dd3a5f872124e64dcf"
    - Computer (Windows, Mac, Linux Desktop): API 2040 / "b18441a1ff607e10a989891a5462e627"
    """
    cfg = load_admin_config()
    raw_id = cfg.get("api_id")
    raw_hash = cfg.get("api_hash")
    
    a_id = None
    if raw_id is not None:
        try:
            val = int(raw_id)
            if val > 0:
                a_id = val
        except Exception:
            pass
            
    a_hash = None
    if raw_hash is not None:
        val_h = str(raw_hash).strip()
        if len(val_h) == 32:
            a_hash = val_h
            
    if a_id and a_hash:
        return a_id, a_hash

    if dev_prof and isinstance(dev_prof, dict):
        d_id = dev_prof.get("api_id") or dev_prof.get("app_id")
        d_hash = dev_prof.get("api_hash") or dev_prof.get("app_hash")
        if d_id and d_hash:
            try:
                val_id = int(d_id)
                val_hash = str(d_hash).strip()
                if val_id > 0 and len(val_hash) == 32:
                    return val_id, val_hash
            except Exception:
                pass
        cat = str(dev_prof.get("category", "")).lower()
        dev_str = (
            str(dev_prof.get("device_model", "")) + " " +
            str(dev_prof.get("device", "")) + " " +
            str(dev_prof.get("system_version", "")) + " " +
            str(dev_prof.get("app_version", ""))
        ).lower()
        
        if cat == "android" or any(k in dev_str for k in ["android", "samsung", "xiaomi", "pixel", "huawei", "oppo", "vivo", "redmi", "oneplus", "realme"]):
            return 6, "eb06d4abfb49dc3eeb1aeb98ae0f581e"
        elif cat == "ios" or any(k in dev_str for k in ["iphone", "ipad", "ios", "apple"]):
            return 8, "7245de8e747a0d6fbe11f7cc14fcc0bb"
        elif cat in ["windows", "mac", "linux", "computer"] or any(k in dev_str for k in ["windows", "mac", "linux", "desktop", "pc", "ubuntu", "kali"]):
            return 2040, "b18441a1ff607e10a989891a5462e627"

    return DEFAULT_API_ID, DEFAULT_API_HASH

def parse_api_pair_input(text: str) -> Optional[Tuple[int, str]]:
    """
    Parses admin text to extract API_ID (digits) and API_HASH (32-char hex).
    Supports formats:
    - '12345678 0123456789abcdef0123456789abcdef'
    - 'api_id: 12345678, api_hash: 0123456789abcdef0123456789abcdef'
    - '12345678\n0123456789abcdef0123456789abcdef'
    """
    if not text:
        return None
    raw = text.strip()
    
    # Try finding 32-char hex hash
    hash_match = re.search(r'\b([a-fA-F0-9]{32})\b', raw)
    if not hash_match:
        return None
    api_hash = hash_match.group(1).lower()
    
    # Remove hash from text and search for integer ID
    remaining = raw.replace(hash_match.group(0), "")
    id_match = re.search(r'\b(\d{4,12})\b', remaining)
    if not id_match:
        return None
    try:
        api_id = int(id_match.group(1))
        if api_id > 0:
            return api_id, api_hash
    except Exception:
        pass
    return None

# ─── Official Public Telegram APIs for User-Exported JSON Files ───
OFFICIAL_PUBLIC_APIS = {
    "windows": (2040, "b18441a1ff607e10a989891a5462e627"),
    "linux": (2040, "b18441a1ff607e10a989891a5462e627"),
    "mac": (2040, "b18441a1ff607e10a989891a5462e627"),
    "ios": (8, "7245de8e747a0d6fbe11f7cc14fcc0bb"),
    "android": (6, "eb06d4abfb49dc3eeb1aeb98ae0f581e"),
    "computer": (2040, "b18441a1ff607e10a989891a5462e627"),
    "default": (2040, "b18441a1ff607e10a989891a5462e627")
}

def get_public_json_api(dev_prof: Optional[dict] = None) -> Tuple[int, str]:
    """
    Returns authentic device-matched official public Telegram API ID & Hash
    for writing into user-exported .json metadata files, completely protecting
    the admin's private API from being exposed or leaked to users.
    """
    if dev_prof and isinstance(dev_prof, dict):
        d_id = dev_prof.get("api_id") or dev_prof.get("app_id")
        d_hash = dev_prof.get("api_hash") or dev_prof.get("app_hash")
        if d_id and d_hash:
            try:
                v_id = int(d_id)
                v_hash = str(d_hash).strip()
                if v_id > 0 and len(v_hash) == 32:
                    return v_id, v_hash
            except Exception:
                pass
        cat = str(dev_prof.get("category", "")).lower()
        if cat in OFFICIAL_PUBLIC_APIS:
            return OFFICIAL_PUBLIC_APIS[cat]
        dev_str = (
            str(dev_prof.get("device_model", "")) + " " +
            str(dev_prof.get("device", "")) + " " +
            str(dev_prof.get("system_version", "")) + " " +
            str(dev_prof.get("app_version", ""))
        ).lower()
        if any(k in dev_str for k in ["android", "samsung", "xiaomi", "pixel", "huawei", "oppo", "vivo", "redmi", "oneplus", "realme"]):
            return OFFICIAL_PUBLIC_APIS["android"]
        elif any(k in dev_str for k in ["iphone", "ipad", "ios", "apple"]):
            return OFFICIAL_PUBLIC_APIS["ios"]
        elif any(k in dev_str for k in ["windows", "mac", "linux", "desktop", "pc", "ubuntu", "kali"]):
            return OFFICIAL_PUBLIC_APIS["windows"]
    return OFFICIAL_PUBLIC_APIS["default"]

# ─── Telegram Sequential ID Allocation Chronological Timeline ───
TG_ID_MILESTONES = [
    (1376438400, 100000),         # Aug 2013 (Telegram Launch)
    (1388534400, 10000000),       # Jan 2014
    (1420070400, 60000000),       # Jan 2015
    (1451606400, 170000000),      # Jan 2016
    (1483228800, 330000000),      # Jan 2017
    (1514764800, 520000000),      # Jan 2018
    (1546300800, 760000000),      # Jan 2019
    (1577836800, 1060000000),     # Jan 2020
    (1609459200, 1500000000),     # Jan 2021
    (1640995200, 2150000000),     # Jan 2022 (End of 32-bit ID space)
    (1643673600, 5000000000),     # Feb 2022 (Start of 64-bit ID space)
    (1672531200, 5850000000),     # Jan 2023
    (1688169600, 6250000000),     # Jul 2023
    (1704067200, 6650000000),     # Jan 2024
    (1719792000, 7150000000),     # Jul 2024
    (1735689600, 7650000000),     # Jan 2025
    (1751328000, 8100000000),     # Jul 2025
    (1767225600, 8550000000),     # Jan 2026
    (1789849200, 8950000000),     # Sep 2026
]

def format_age_string(reg_ts: float, now_ts: Optional[float] = None, lang: str = "km") -> str:
    """Calculates concise, human-readable age from registration timestamp in user language."""
    if now_ts is None:
        now_ts = time.time()
    diff_days = max(0, int((now_ts - reg_ts) / 86400))
    years = diff_days // 365
    remaining_days = diff_days % 365
    months = remaining_days // 30
    
    if lang == "zh":
        if years > 0:
            return f"{years}年{months}个月" if months > 0 else f"{years}年"
        elif months > 0:
            return f"{months}个月"
        else:
            return f"{max(1, diff_days)}天"
    elif lang == "km":
        if years > 0:
            return f"{years} ឆ្នាំ {months} ខែ" if months > 0 else f"{years} ឆ្នាំ"
        elif months > 0:
            return f"{months} ខែ"
        else:
            return f"{max(1, diff_days)} ថ្ងៃ"
    else: # English
        if years > 0:
            return f"{years}y {months}m" if months > 0 else f"{years}y"
        elif months > 0:
            return f"{months}m"
        else:
            return f"{max(1, diff_days)}d"

def get_account_creation_info(user_id: int, oldest_msg_date: Optional[datetime.datetime] = None, lang: str = "km") -> str:
    """
    Accurately calculates account registration date and age in the user's chosen language.
    Completely immune to deleted chat histories or recent login OTPs.
    """
    milestones = sorted(TG_ID_MILESTONES, key=lambda x: x[1])
    uids = [m[1] for m in milestones]
    idx = bisect.bisect_left(uids, user_id)
    if idx == 0:
        est_ts = milestones[0][0]
    elif idx >= len(milestones):
        est_ts = milestones[-1][0]
    else:
        t0, u0 = milestones[idx-1]
        t1, u1 = milestones[idx]
        ratio = (user_id - u0) / max(1, (u1 - u0))
        est_ts = t0 + ratio * (t1 - t0)
    
    est_dt = datetime.datetime.fromtimestamp(est_ts, tz=datetime.timezone.utc)
    age_label = {"km": "អាយុ", "zh": "账号年龄", "en": "Age"}.get(lang, "Age")
    
    if lang == "zh":
        est_month_str = f"{est_dt.year}年{est_dt.month:02d}月"
    else:
        est_month_str = est_dt.strftime("%b %Y")
    
    # If oldest message is authentic registration (i.e. close to or older than estimated timestamp)
    if oldest_msg_date:
        msg_ts = oldest_msg_date.replace(tzinfo=datetime.timezone.utc).timestamp() if oldest_msg_date.tzinfo is None else oldest_msg_date.timestamp()
        if msg_ts <= est_ts + 60 * 86400:
            exact_str = oldest_msg_date.strftime("%Y-%m-%d")
            age_str = format_age_string(msg_ts, lang=lang)
            return f"{exact_str} ({age_label}: {age_str}) | ID: `{user_id}`"
    
    age_str = format_age_string(est_ts, lang=lang)
    return f"~{est_month_str} ({age_label}: {age_str}) | ID: `{user_id}`"

# ─── Telegram Device Models & Emulation Profiles ───
DEVICE_PROFILES = {
    # 🪟 Windows PC Profiles (Official Telegram Desktop API 2040)
    "pc_win11": {
        "name": "🪟 Windows 11 PC (Telegram Desktop 5.5.0)",
        "short_name": "🪟 Windows 11 PC",
        "device_model": "Desktop PC",
        "system_version": "Windows 11 x64",
        "app_version": "5.5.0 x64",
        "sdk": "Windows 11",
        "lang_code": "en",
        "system_lang_code": "en-US",
        "category": "windows",
        "api_id": 2040,
        "api_hash": "b18441a1ff607e10a989891a5462e627"
    },
    "pc_win10": {
        "name": "🪟 Windows 10 Pro (Telegram Desktop 5.4.1)",
        "short_name": "🪟 Windows 10 Pro",
        "device_model": "Desktop",
        "system_version": "Windows 10 x64",
        "app_version": "5.4.1 x64",
        "sdk": "Windows 10",
        "lang_code": "en",
        "system_lang_code": "en-US",
        "category": "windows",
        "api_id": 2040,
        "api_hash": "b18441a1ff607e10a989891a5462e627"
    },
    "pc_win11_laptop": {
        "name": "💻 Windows 11 Surface Laptop (Surface Pro 9)",
        "short_name": "💻 Surface Laptop",
        "device_model": "Surface Pro 9",
        "system_version": "Windows 11 23H2",
        "app_version": "5.5.0 x64",
        "sdk": "Windows 11",
        "lang_code": "en",
        "system_lang_code": "en-US",
        "category": "windows",
        "api_id": 2040,
        "api_hash": "b18441a1ff607e10a989891a5462e627"
    },
    "pc_win10_gaming": {
        "name": "🎮 Windows 10 Gaming PC (ASUS ROG Strix)",
        "short_name": "🎮 ASUS ROG Gaming",
        "device_model": "ROG Strix PC",
        "system_version": "Windows 10 Pro",
        "app_version": "5.4.0 x64",
        "sdk": "Windows 10",
        "lang_code": "en",
        "system_lang_code": "en-US",
        "category": "windows",
        "api_id": 2040,
        "api_hash": "b18441a1ff607e10a989891a5462e627"
    },
    "pc_win11_thinkpad": {
        "name": "💼 Windows 11 ThinkPad X1 Carbon",
        "short_name": "💼 Lenovo ThinkPad",
        "device_model": "ThinkPad X1 Carbon",
        "system_version": "Windows 11 Pro 64bit",
        "app_version": "5.5.0 x64",
        "sdk": "Windows 11",
        "lang_code": "en",
        "system_lang_code": "en-US",
        "category": "windows",
        "api_id": 2040,
        "api_hash": "b18441a1ff607e10a989891a5462e627"
    },
    "pc_win10_dell": {
        "name": "🖥️ Windows 10 Dell XPS Desktop",
        "short_name": "🖥️ Dell XPS Desktop",
        "device_model": "Dell XPS 8940",
        "system_version": "Windows 10 Enterprise",
        "app_version": "5.4.1 x64",
        "sdk": "Windows 10",
        "lang_code": "en",
        "system_lang_code": "en-US",
        "category": "windows",
        "api_id": 2040,
        "api_hash": "b18441a1ff607e10a989891a5462e627"
    }
}

user_device_mode: Dict[int, str] = {}
USER_DEVICE_PREFS_FILE = os.path.join(VOLUME_DIR, "user_device_prefs.json")

def load_user_device_prefs() -> dict:
    if os.path.exists(USER_DEVICE_PREFS_FILE):
        try:
            with open(USER_DEVICE_PREFS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def save_user_device_prefs(prefs: dict):
    atomic_save_json(USER_DEVICE_PREFS_FILE, prefs)

def get_user_device_policy() -> str:
    """
    Returns the admin policy for regular users:
    - 'allow_user_choice': Regular users can choose between Windows PC profiles (Default)
    - 'lock_admin': Regular users are locked to the global Windows profile set by Admin.
    """
    cfg = load_admin_config()
    pol = cfg.get("user_device_policy", "allow_user_choice")
    if pol in ["only_computer", "allow_all"]:
        return "allow_user_choice"
    return pol

def set_user_device_policy(policy: str):
    cfg = load_admin_config()
    cfg["user_device_policy"] = policy
    save_admin_config(cfg)

def get_user_device_mode(user_id: Optional[int] = None) -> str:
    cfg = load_admin_config()
    global_mode = cfg.get("device_mode", "all_windows")
    if global_mode not in DEVICE_PROFILES and global_mode != "all_windows":
        global_mode = "all_windows"

    policy = get_user_device_policy()

    if not user_id or is_admin(user_id):
        if user_id:
            if user_id in user_device_mode:
                m = user_device_mode[user_id]
                return m if (m in DEVICE_PROFILES or m == "all_windows") else global_mode
            prefs = load_user_device_prefs()
            if str(user_id) in prefs:
                m = prefs[str(user_id)]
                if m in DEVICE_PROFILES or m == "all_windows":
                    user_device_mode[user_id] = m
                    return m
        return global_mode

    # Regular User (Non-Admin)
    if policy == "lock_admin":
        return global_mode

    u_mode = global_mode
    if user_id in user_device_mode:
        u_mode = user_device_mode[user_id]
    else:
        prefs = load_user_device_prefs()
        if str(user_id) in prefs:
            u_mode = prefs[str(user_id)]
            user_device_mode[user_id] = u_mode

    if u_mode not in DEVICE_PROFILES and u_mode != "all_windows":
        return "all_windows"

    return u_mode

def set_user_device_mode(user_id: int, mode: str):
    if mode not in DEVICE_PROFILES and mode != "all_windows":
        mode = "all_windows"
    user_device_mode[user_id] = mode
    prefs = load_user_device_prefs()
    prefs[str(user_id)] = mode
    save_user_device_prefs(prefs)

def get_device_profile(user_id: Optional[int] = None) -> dict:
    """
    Returns an authentic Windows PC Telegram device profile based on current active setting
    or random selection among Windows PC models (Official Telegram Desktop API 2040).
    """
    mode = get_user_device_mode(user_id)
    if mode in DEVICE_PROFILES:
        return dict(DEVICE_PROFILES[mode])

    win_keys = list(DEVICE_PROFILES.keys())
    k = random.choice(win_keys) if win_keys else "pc_win11"
    return dict(DEVICE_PROFILES.get(k, {
        "name": "🪟 Windows 11 PC (Telegram Desktop 5.5.0)",
        "short_name": "🪟 Windows 11 PC",
        "device_model": "Desktop PC",
        "system_version": "Windows 11 x64",
        "app_version": "5.5.0 x64",
        "sdk": "Windows 11",
        "lang_code": "en",
        "system_lang_code": "en-US",
        "category": "windows",
        "api_id": 2040,
        "api_hash": "b18441a1ff607e10a989891a5462e627"
    }))

# ─── Country Dialing Code Map ───
COUNTRY_CODES = [
    ("855", "Cambodia 🇰🇭"),
    ("86", "China 🇨🇳"),
    ("84", "Vietnam 🇻🇳"),
    ("66", "Thailand 🇹🇭"),
    ("60", "Malaysia 🇲🇾"),
    ("62", "Indonesia 🇮🇩"),
    ("63", "Philippines 🇵🇭"),
    ("95", "Myanmar 🇲🇲"),
    ("65", "Singapore 🇸🇬"),
    ("856", "Laos 🇱🇦"),
    ("91", "India 🇮🇳"),
    ("1", "USA / Canada 🇺🇸🇨🇦"),
    ("44", "United Kingdom 🇬🇧"),
    ("7", "Russia / Kazakhstan 🇷🇺🇰🇿"),
    ("49", "Germany 🇩🇪"),
    ("33", "France 🇫🇷"),
    ("39", "Italy 🇮🇹"),
    ("34", "Spain 🇪🇸"),
    ("55", "Brazil 🇧🇷"),
    ("52", "Mexico 🇲🇽"),
    ("81", "Japan 🇯🇵"),
    ("82", "South Korea 🇰🇷"),
    ("880", "Bangladesh 🇧🇩"),
    ("92", "Pakistan 🇵🇰"),
    ("234", "Nigeria 🇳🇬"),
    ("20", "Egypt 🇪🇬"),
    ("90", "Turkey 🇹🇷"),
    ("98", "Iran 🇮🇷"),
    ("380", "Ukraine 🇺🇦"),
    ("48", "Poland 🇵🇱"),
    ("40", "Romania 🇷🇴"),
    ("31", "Netherlands 🇳🇱"),
    ("32", "Belgium 🇧🇪"),
    ("41", "Switzerland 🇨🇭"),
    ("43", "Austria 🇦🇹"),
    ("46", "Sweden 🇸🇪"),
    ("47", "Norway 🇳🇴"),
    ("45", "Denmark 🇩🇰"),
    ("358", "Finland 🇫🇮"),
    ("971", "UAE 🇦🇪"),
    ("966", "Saudi Arabia 🇸🇦"),
    ("972", "Israel 🇮🇱"),
    ("964", "Iraq 🇮🇶"),
    ("886", "Taiwan 🇹🇼"),
    ("852", "Hong Kong 🇭🇰"),
    ("853", "Macau 🇲🇴"),
    ("977", "Nepal 🇳🇵"),
    ("94", "Sri Lanka 🇱🇰"),
    ("27", "South Africa 🇿🇦"),
    ("254", "Kenya 🇰🇪"),
    ("233", "Ghana 🇬🇭"),
    ("212", "Morocco 🇲🇦"),
    ("57", "Colombia 🇨🇴"),
    ("54", "Argentina 🇦🇷"),
    ("56", "Chile 🇨🇱"),
    ("51", "Peru 🇵🇪"),
    ("61", "Australia 🇦🇺"),
    ("64", "New Zealand 🇳🇿")
]

def resolve_country(phone_str: str) -> str:
    cleaned = phone_str.replace("+", "").strip()
    for code, name in COUNTRY_CODES:
        if cleaned.startswith(code):
            return name
    return "Global 🌍"

# ─── Multi-Language Localization System (Khmer, English, Chinese) ───
TEXTS = {
    "km": {
        "welcome": (
            "💎 **A tao Tool TG — Telegram Control Center**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "🛡️ *ប្រព័ន្ធគ្រប់គ្រង និងស្វ័យប្រវត្តិកម្មគណនី Telegram អាជីព*\n"
            "⚡️ *Bulk Accounts • TData & Session Tools*\n\n"
            "👇 **សូមជ្រើសរើសមុខងារដែលចង់ប្រើប្រាស់ខាងក្រោម៖**"
        ),
        
        # Tool Buttons (All Tools on Main Menu)
        "btn_create_session": "➕ បង្កើត Session ថ្មី",
        "btn_forward_msg": "🔄 Bulk Forward Messages",
        "btn_check_live": "🟢 ឆែក Live (បង្ហាញប្រទេស & 2FA)",
        "btn_check_contact_limit": "🚷 ឆែក Contact Limit",
        "btn_check_spam": "🛡️ ពិនិត្យ SpamBot",
        "btn_tdata_to_ssn": "📂 TData ➔ Session",
        "btn_ssn_to_tdata": "📁 Session ➔ TData (+ Session ដើម)",
        "btn_read_otp": "📨 អានកូដ OTP (777000)",
        "btn_check_reg": "⏰ ពិនិត្យអាយុកាលគណនី",
        "btn_check_devices": "📱 ពិនិត្យឧបករណ៍ (Check Devices)",
        "btn_kick_devices": "🚪 ចាកចេញពីឧបករណ៍ផ្សេង",
        "btn_delete_passkeys": "🗑️ លុប Passkeys (Delete Passkeys)",
        "btn_logout_account": "❌ Log Out គណនីទាំងស្រុង",
        "btn_clean_chats": "🧹 សម្អាតសារ, លុប Username & Bio",
        "btn_add_2fa": "➕ កំណត់ពាក្យសម្ងាត់ 2FA",
        "btn_remove_2fa": "❌ លុបពាក្យសម្ងាត់ 2FA",
        "btn_reset_2fa": "🔒 ស្នើសុំ Reset 7ថ្ងៃ",
        "btn_update_name": "✏️ ប្ដូរឈ្មោះគណនី",
        "btn_update_photo": "🖼️ ប្ដូររូប Profile",
        "btn_rename_zip": "🏷️ ប្តូរឈ្មោះ File ZIP",
        "btn_merge_files": "📦 បញ្ចូល File គ្នា (Merge)",
        "btn_merge_add_more": "➕ បន្ថែម File ទៀត (Add More)",
        "btn_merge_now": "⚡ បញ្ចូលគ្នាឥឡូវនេះ (Merge Now)",
        "btn_cancel": "❌ បោះបង់",
        
        # Action & Navigation Buttons
        "btn_export_live_zip": "📦 ទាញយកតែ Live (.zip)",
        "btn_clean_dead_sessions": "🗑️ លុប Session ខូចទាំងអស់",
        "btn_delay_mode": "⏱️ Speed: {delay}s ({mode})",
        "btn_custom_delay": "⚙️ Custom",
        "delay_fast": "លឿន",
        "delay_safe": "សុវត្ថិភាព",
        "delay_stealth": "ការពារ Spam",
        "clean_dead_done": "🗑️ បានលុប Session ខូចចំនួន {count} រួចរាល់!",
        
        "btn_guide": "📖 ការណែនាំ & ជំនួយ",
        "btn_lang": "🌐 ភាសា / Lang / 语言",
        "btn_back_home": "🏠 ម៉ឺនុយដើម",
        "btn_back_category": "◀️ ថយក្រោយ",
        "btn_add_another": "➕ បង្កើត Session បន្ថែម",
        "btn_recreate_more": "➕ បង្កើត Session បន្ថែម (Create / Recreate More)",
        "btn_recreate_session": "🔄 បង្កើត / ចូល Session ឡើងវិញ (Recreate Session)",
        "btn_recreate_by_phone": "📱 បង្កើត / Login តាមលេខទូរស័ព្ទ (Phone)",
        "btn_recreate_old_to_new": "🔄 Recreate Session ថ្មី (Upload Session ចាស់)",
        "recreate_old_to_new_title": "🔄 បង្កើត Session ថ្មីពី Session ចាស់ (Recreate New Session)",
        "btn_set_recreate_2fa": "🔐 កំណត់ពាក្យសម្ងាត់ 2FA (Set 2FA)",
        "btn_change_recreate_2fa": "🔐 2FA: {pwd} (ចុចដូរ)",
        "btn_clear_recreate_2fa": "❌ លុប 2FA",
        "recreate_2fa_prompt": (
            "🔐 **កំណត់ពាក្យសម្ងាត់ 2FA សម្រាប់ Recreate Session**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "សូមផ្ញើពាក្យសម្ងាត់ 2FA នៃគណនីរបស់អ្នកជាអក្សរ៖\n\n"
            "💡 _ពាក្យសម្ងាត់នេះនឹងត្រូវយកទៅ Login ស្វ័យប្រវត្តនៅពេល Recreate Session។_"
        ),
        "recreate_2fa_saved": (
            "✅ **បានកំណត់ពាក្យសម្ងាត់ 2FA៖ `{pwd}` រួចរាល់!**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📥 **សូមផ្ញើ File Session ចាស់របស់អ្នក (`.session` ឬ `.zip` / `.rar`) ដើម្បី Recreate ឥឡូវនេះ៖**"
        ),
        "recreate_2fa_cleared": "🗑️ បានលុបពាក្យសម្ងាត់ 2FA រួចរាល់!",
        "interactive_2fa_need_old": (
            "🔐 **គណនីត្រូវការលេខសម្ងាត់ 2FA ចាស់ (Old 2FA Needed)**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📱 **Account:** `{filename}`\n\n"
            "👉 **សូមផ្ញើពាក្យសម្ងាត់ 2FA ចាស់នៃគណនីនេះជាអក្សរ៖**"
        ),
        "interactive_2fa_wrong_retry": (
            "❌ **ពាក្យសម្ងាត់ 2FA មិនត្រឹមត្រូវ (2FA Incorrect)!**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📱 **Account:** `{filename}`\n"
            "🛡️ **Session ចាស់នៅតែដំណើរការធម្មតា មិនត្រូវបាន Logout ឡើយ (Safe 100%)**\n\n"
            "👉 **សូមផ្ញើពាក្យសម្ងាត់ 2FA ត្រឹមត្រូវដើម្បីសាកល្បងម្ដងទៀត៖**"
        ),
        "interactive_2fa_ask_new": (
            "🔐 **តើអ្នកចង់បង្កើតពាក្យសម្ងាត់ 2FA ថ្មី ឬរំលង (ប្រើ 2FA ចាស់ដដែល)?**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "✅ ទទួលបានពាក្យសម្ងាត់ 2FA ចាស់៖ `{old_pwd}`\n\n"
            "👉 **សូមជ្រើសរើសជម្រើសខាងក្រោម៖**"
        ),
        "btn_keep_old_2fa": "🔄 រំលង (ទុក 2FA ចាស់ដដែល)",
        "btn_create_new_2fa": "✏️ បង្កើត 2FA ថ្មី",
        "btn_remove_2fa_opt": "❌ លុប 2FA ចោល (Remove 2FA)",
        "prompt_enter_new_2fa": (
            "✏️ **កំណត់ពាក្យសម្ងាត់ 2FA ថ្មី (New 2FA)**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "សូមផ្ញើពាក្យសម្ងាត់ 2FA ថ្មីដែលអ្នកចង់ដាក់ជាអក្សរ៖"
        ),
        "recreate_2fa_new_saved": "✅ **បានកំណត់ 2FA ថ្មី៖ `{new_pwd}`!**\n⚡ កំពុងបន្តដំណើរការ Recreate Session ថ្មីភ្លាមៗ...",
        "btn_mode_2fa_keep": "🆕 2FA ថ្មី៖ ទុកដដែល (Keep Old)",
        "btn_mode_2fa_new": "🆕 2FA ថ្មី៖ ប្ដូរទៅ {pwd}",
        "btn_mode_2fa_remove": "🆕 2FA ថ្មី៖ លុបចេញ (Remove 2FA)",
        "choose_new_2fa_menu_title": (
            "🆕 **កំណត់គោលការណ៍ 2FA សម្រាប់ Session ថ្មី**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "ជ្រើសរើសជម្រើសដែលត្រូវអនុវត្តក្រោយ Recreate រួច៖"
        ),
        "recreate_hub_title": "មជ្ឈមណ្ឌលបង្កើត / Login Session ឡើងវិញ (Recreate Hub)",
        "recreate_hub_desc": "ជ្រើសរើសវិធីសាស្ត្រដើម្បីបង្កើត Session ថ្មី ឬ Login គណនីឡើងវិញ៖",
        "recreate_success_single": (
            "🔄 **Recreate Session ថ្មីបានជោគជ័យ (100% Working)!**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "👤 **ឈ្មោះគណនី (Name):** **{name}**\n"
            "📱 **លេខទូរស័ព្ទ (Phone):** `+{phone}`\n"
            "🆔 **Telegram ID:** `{id}`\n"
            "🔐 **ពាក្យសម្ងាត់ 2FA:** `{twofa}`\n"
            "📱 **ឧបករណ៍ (Device):** `{device}`\n"
            "🚪 **Session ចាស់:** `បាន Logout ដាច់សុពលភាព 100%`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📁 **ឯកសារដែលបានបង្កើត (2 in 1 Pair):**\n"
            "  ├ 📄 `{session_file}`\n"
            "  └ 📄 `{json_file}`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        ),
        "recreate_success_zip": (
            "✅ **ដំណើរការ Recreate Sessions ថ្មីបានជោគជ័យ (Working 100%)!**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• បង្កើតថ្មីបានជោគជ័យ៖ `{success}/{total}` គណនី\n"
            "• បរាជ័យ / ខូច៖ `{failed}` គណនី\n"
            "• 🚪 Session ចាស់ទាំងអស់៖ `បាន Logout ចេញរួចរាល់`\n"
            "• រយៈពេលដំណើរការ៖ `{elapsed}s`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        ),
        "btn_export_zip": "📦 Export ទាំងអស់ (.zip)",
        "resend_recreated_not_found": "⚠️ រកមិនឃើញ ZIP Session ដែលបានបង្កើតថ្មីនៅក្នុងថតគណនីរបស់អ្នកទេ។ ឯកសារបណ្ដោះអាសន្នត្រូវបានរក្សាទុកប្រហែល 2 ម៉ោង។",
        "resend_recreated_caption": "📦 ឯកសារ ZIP Session ដែលអ្នកបានបង្កើតថ្មី។",
        "btn_use_created": "⚡ ប្រើប្រាស់ Session ដែលទើបបង្កើតថ្មី ({count})",
        
        # Forward Wizard (Only Place with Session Manager)
        "fwd_menu_title": (
            "🔄 **Forward Message ទៅកាន់ Groups (Bulk Mode)**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "សូមជ្រើសរើសប្រភព Sessions ដែលត្រូវយកមកប្រើដើម្បី Forward សារ៖"
        ),
        "btn_use_local": "🎛️ Bulk Session ក្នុងម៉ាស៊ីន ({count})",
        "btn_upload_new": "📤 Upload Session ថ្មី (.session / .zip / .rar)",
        "fwd_select_source_msg": (
            "✅ **បានកំណត់យក Bulk `{count}` Session(s) សម្រាប់ដំណើរការ!**\n\n"
            "👉 **សូមផ្ញើតំណភ្ជាប់ (Link) នៃសារដែលចង់ Forward**\n"
            "ឧទាហរណ៍៖\n"
            "`https://t.me/c/1234567890/55` ឬ `https://t.me/groupname/123`"
        ),
        "fwd_link_success": "✅ **ទទួលបាន Link សារជោគជ័យ!**\n\n👉 សូមជ្រើសរើសគោលដៅ និង Delay សម្រាប់ Forward៖",
        "btn_fwd_custom": "🎯 បញ្ចូល Link Group ជាក់លាក់",
        "btn_fwd_all": "👥 គ្រប់ Group ទាំងអស់ក្នុង Session ({count})",
        "btn_fwd_select": "🔘 ជ្រើសរើស Group ដោយខ្លួនឯង",
        "fwd_custom_prompt": (
            "🎯 **បញ្ចូល Link ឬ Username នៃ Groups គោលដៅ**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "សូមផ្ញើ Link ឬ Username នៃ Groups ដែលចង់ Forward សារទៅកាន់៖\n\n"
            "📌 **ទម្រង់គំរូ (Format Examples)៖**\n"
            "• `@group1 @group2 @group3`\n"
            "• `https://t.me/groupname`\n"
            "• ផ្ញើ Group មួយក្នុងមួយជួរ (Multiple lines)"
        ),
        "fwd_custom_saved": "✅ **បានទទួល `{count}` គោលដៅ Group ជោគជ័យ!**\n👉 សូមជ្រើសរើសកម្រិត Delay ខាងក្រោម៖",
        
        # Wizard Stages
        "send_phone_prompt": (
            "➕ **Create New Session Wizard**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "សូមផ្ញើលេខទូរស័ព្ទ Telegram ដែលត្រូវ Login៖\n"
            "👉 ឧទាហរណ៍ `+85512345678` ឬ `+12025550192`"
        ),
        "code_sent": (
            "📩 **បានផ្ញើលេខកូដផ្ទៀងផ្ទាត់ (OTP)!**\n\n"
            "Telegram បានផ្ញើកូដ Login ទៅកាន់លេខ {phone}។\n\n"
            "👉 **សូមផ្ញើលេខកូដនោះមកទីនេះ (ឧ. 12345)**"
        ),
        "2fa_detected": (
            "🔐 **រកឃើញ Two-Step Verification (2FA)**\n\n"
            "គណនីនេះបានបើកសោរ 2FA។\n"
            "👉 **សូមផ្ញើពាក្យសម្ងាត់ 2FA របស់អ្នកមកកាន់ទីនេះ៖**"
        ),
        "session_created": (
            "💎 **បង្កើត Session ថ្មីបានជោគជ័យ! (Session Created)**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "👤 **ឈ្មោះគណនី (Name):** **{name}**\n"
            "📱 **លេខទូរស័ព្ទ (Phone):** `+{phone}`\n"
            "🆔 **Telegram ID:** `{id}`\n"
            "🔐 **ពាក្យសម្ងាត់ 2FA:** `{twofa}`\n"
            "📱 **ឧបករណ៍ (Device):** `{device}`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📁 **ឯកសារដែលបានបង្កើត (2 in 1 Pair):**\n"
            "  ├ 📄 `{session_file}`\n"
            "  └ 📄 `{json_file}`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📦 **ចំនួនក្នុងកញ្ចប់ Batch នេះ:** `{count}` គណនី"
        ),
        "clean_no_spam": "🟢 ធម្មតា (គ្មាន Spam)",
        "spammed_prefix": "🔴 ជាប់ Spam",
        "no_response_spambot": "⚠️ គ្មានការឆ្លើយតបពី @SpamBot",
        "restricted_prefix": "🟡 កម្រិត",
        "processing": "⚡ កំពុងដំណើរការ...",
        "summary_title": "📊 របាយការណ៍សង្ខេបលទ្ធផល",
        "total_label": "ចំនួនសរុប",
        "success_label": "ជោគជ័យ",
        "failed_label": "បរាជ័យ / ខូច",
        "time_label": "រយៈពេលដំណើរការ",
        
        # Local session manager texts (Only used in Forward)
        "local_manager_title": "🎛️ **ផ្ទាំងគ្រប់គ្រង Bulk Sessions ក្នុងម៉ាស៊ីន (សម្រាប់ Forward)**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n• Session សរុបក្នុងម៉ាស៊ីន៖ `{total}`\n• Session បានជ្រើសរើស៖ `{selected}`\n\n👉 ចុចលើឈ្មោះ Session ដើម្បីជ្រើសរើស ឬដោះចេញ។\n👉 ចុច 🗑️ ដើម្បីលុប Session នោះភ្លាមៗ។",
        "no_local_sessions": "⚠️ **មិនមាន Session ណាមួយនៅក្នុងម៉ាស៊ីនឡើយ! សូម Upload ថ្មី។**",
        "btn_select_all": "⚡ រើសទាំងអស់",
        "btn_unselect_all": "🧹 ដោះទាំងអស់",
        "btn_proceed_fwd": "🚀 បន្ត Forward ជាមួយ Bulk ({count}) Sessions",
        "btn_delete": "🗑️ លុប",
        "btn_prev": "◀️ មុន",
        "btn_next": "បន្ទាប់ ▶️",
        
        # OTP Viewer texts
        "otp_select_title": "📨 **ផ្ទាំងអានកូដ Login OTP (777000)**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n• Session សរុប៖ `{total}`\n\n👉 សូមចុចលើ Session ណាមួយខាងក្រោមដើម្បីអានកូដផ្ទៀងផ្ទាត់ Telegram ភ្លាមៗ៖",
        "no_otp_sessions": "⚠️ **មិនមាន Session សម្រាប់អានកូដ OTP ឡើយ! សូម Upload ឯកសារ Session ថ្មី។**",
        "btn_refresh_code": "🔄 Refresh កូដឡើងវិញ",
        "btn_back_otp_list": "◀️ ជ្រើស Session ផ្សេងទៀត",
        "btn_view_existing_otp": "⚡ បើកមើល Session ដែលមានស្រាប់ ({count})",
        "otp_checking_prompt": "⏳ កំពុងភ្ជាប់ទៅកាន់ Session និងទាញយកកូដពី Telegram (777000)...",
        "otp_not_found": "⚠️ រកមិនឃើញលេខកូដ Login នៅក្នុងសារចុងក្រោយឡើយ",
        "otp_no_messages": "⚠️ មិនមានសារណាមួយពី Telegram (777000) ឡើយ",
        "otp_account_label": "គណនី",
        "otp_code_label": "លេខកូដ Login (OTP)",
        "otp_time_label": "ពេលវេលា",
        "otp_2fa_label": "ពាក្យសម្ងាត់ 2FA",
        "otp_msg_label": "ខ្លឹមសារសារពេញលេញ",
        "otp_status_die": "🔴 Session នេះបានដាច់ ឬខូចហើយ (Banned / Revoked / Die)",
        "otp_status_2fa_needed": "🔐 គណនីនេះត្រូវការលេខសម្ងាត់ 2FA (មិនមានក្នុង JSON)",

        # Admin System texts
        "btn_admin_panel": "👑 ផ្ទាំងគ្រប់គ្រង Admin",
        "user_banned_alert": "🚫 **គណនីរបស់អ្នកត្រូវបានផ្អាកការប្រើប្រាស់ (Banned)!**\nសូមទាក់ទងមកកាន់ Admin ប្រសិនបើមានបញ្ហា។",
        "maintenance_alert": "🛠️ **ប្រព័ន្ធកំពុងស្ថិតក្រោមការថែទាំ (Maintenance Mode)!**\nសូមមេត្តារង់ចាំបន្តិច Bot នឹងបើកដំណើរការឡើងវិញឆាប់ៗនេះ។",
        "private_access_alert": (
            "🔒 **ប្រព័ន្ធស្ថិតក្នុងរបៀប Private (Whitelist Only)!**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "អ្នកមិនទាន់ត្រូវបានអនុញ្ញាតឱ្យប្រើប្រាស់ Bot នេះនៅឡើយទេ។\n\n"
            "🆔 **Telegram ID របស់អ្នក៖** `{user_id}`\n"
            "👉 សូមផ្ញើ ID នេះទៅកាន់ Admin ដើម្បីស្នើសុំការអនុញ្ញាត។"
        ),
        "admin_menu_title": (
            "👑 **ផ្ទាំងគ្រប់គ្រង Admin (Admin Control Center)**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• អ្នកប្រើប្រាស់សរុប (Users)៖ `{total_users}` នាក់\n"
            "• ស្ថានភាព (Status)៖ {status}\n"
            "• របៀបប្រើប្រាស់ (Access Mode)៖ {access_mode}\n"
            "• Whitelist Users៖ `{whitelist_count}` នាក់\n"
            "• Banned Users៖ `{banned_count}` នាក់\n"
            "• ចំនួន Admin៖ `{admin_count}` នាក់\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        ),
        "btn_adm_view_users": "👥 បញ្ជីអ្នកប្រើប្រាស់ ({count})",
        "btn_adm_export_users": "📥 Export បញ្ជី Users (.txt)",
        "btn_adm_session_inventory": "📦 Export Session Inventory (.txt)",
        "adm_users_title": (
            "👥 **បញ្ជីអ្នកប្រើប្រាស់ Bot ទាំងអស់ (Users Directory)**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• អ្នកប្រើប្រាស់សរុប៖ `{total}` នាក់\n"
            "• ទំព័រ៖ `{page}/{total_pages}`\n\n"
            "{user_entries}\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        ),
        "btn_adm_stats": "📊 ស្ថិតិប្រព័ន្ធ (Stats)",
        "btn_adm_broadcast": "📢 ផ្ញើសារ Broadcast",
        "btn_adm_whitelist": "👥 គ្រប់គ្រង Whitelist ({count})",
        "btn_adm_banned": "🚫 បញ្ជី Banned ({count})",
        "btn_adm_mode_toggle": "⚙️ របៀប៖ {mode}",
        "btn_adm_maint_toggle": "🛠️ ថែទាំ៖ {status}",
        "btn_adm_manage_admins": "👑 គ្រប់គ្រង Admins ({count})",
        "btn_adm_add_whitelist": "➕ បន្ថែម ID ទៅ Whitelist",
        "btn_adm_remove_whitelist": "➖ ដក ID ពី Whitelist",
        "btn_adm_ban_user": "🚫 Ban User ID",
        "btn_adm_unban_user": "✅ Unban User ID",
        "btn_adm_add_admin": "➕ បន្ថែម Admin ថ្មី",
        "btn_adm_remove_admin": "➖ ដក Admin ចេញ",
        "btn_confirm_broadcast": "🚀 បញ្ជាក់ផ្ញើ Broadcast ឥឡូវនេះ",
        "btn_cancel_broadcast": "❌ បោះបង់",
        "adm_broadcast_prompt": (
            "📢 **ផ្ញើសារ Broadcast ទៅកាន់ Users ទាំងអស់**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "សូមផ្ញើសារជាអក្សរ រូបភាព ឬ Forward សារដែលចង់ផ្ញើទៅកាន់ Users ទាំងអស់៖"
        ),
        "adm_broadcast_preview": (
            "📢 **ផ្ទាំង Preview សារ Broadcast**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• អ្នកទទួលសរុប៖ `{total}` នាក់\n\n"
            "👉 សូមពិនិត្យមើលសារខាងលើ ប្រសិនបើត្រឹមត្រូវ សូមចុចប៊ូតុង **បញ្ជាក់ផ្ញើ** ខាងក្រោម៖"
        ),
        "adm_broadcast_success": (
            "✅ **ដំណើរការ Broadcast រួចរាល់!**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• ផ្ញើបានជោគជ័យ៖ `{success}/{total}` នាក់\n"
            "• បរាជ័យ (Block/Inactive)៖ `{failed}` នាក់\n"
            "• រយៈពេល៖ `{elapsed}s`"
        ),
        "btn_adm_api_settings": "🔑 កំណត់ Telegram API ID & Hash",
        "btn_adm_set_api": "➕ កំណត់ / ប្តូរ API Pair",
        "btn_adm_reset_api": "🔄 ត្រឡប់ទៅ Default API ដើម",
        "adm_api_menu_title": (
            "🔑 **ការកំណត់ Telegram API ID & API HASH**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• 🆔 **API ID បច្ចុប្បន្ន៖** `{api_id}`\n"
            "• 🔑 **API HASH បច្ចុប្បន្ន៖** `{api_hash}`\n"
            "• ⚙️ **ប្រភព (Source)៖** {status}\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "💡 _API ID & Hash នេះនឹងត្រូវប្រើប្រាស់ដោយស្វ័យប្រវត្តសម្រាប់ការ Login, Recreate Session និងបង្កើត file .json ទាំងអស់។_"
        ),
        "adm_api_prompt": (
            "🔑 **កំណត់ Telegram API ID & API HASH ថ្មី**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "សូមផ្ញើ **API_ID** និង **API_HASH** របស់អ្នកមកកាន់ Bot៖\n\n"
            "📌 **ទម្រង់គំរូ (Format Examples)៖**\n"
            "• `12345678 0123456789abcdef0123456789abcdef`\n"
            "• ឬផ្ញើ ២ ជួរ (API ID ជួរទី១, API HASH ជួរទី២)\n"
            "• ឬ `api_id=12345678, api_hash=5720...`\n\n"
            "💡 _អ្នកអាចយក API ID & Hash ពី https://my.telegram.org_"
        ),
        "adm_api_saved": "✅ **បានរក្សាទុក Telegram API ID `{api_id}` & API Hash ជោគជ័យ!**\nគ្រប់មុខងារ Login និង Recreate នឹងប្រើប្រាស់ API ថ្មីនេះភ្លាមៗ។",
        "adm_api_reset_done": "🔄 **បានកំណត់ត្រឡប់ទៅប្រើ Built-in Default API រួចរាល់!**",
        "adm_api_invalid": "⚠️ **ទម្រង់ API ID ឬ API HASH មិនត្រឹមត្រូវឡើយ!**\nAPI ID ត្រូវតែជាលេខ (Digits) ហើយ API HASH ត្រូវតែមាន 32 តួអក្សរ។\nសូមផ្ញើម្ដងទៀត៖",
        "btn_adm_device_settings": "🪟 កំណត់ Windows Device & សិទ្ធិ User",
        "btn_dev_specific_models": "🎯 ជ្រើសរើសម៉ូដែលជាក់លាក់ (Windows Models)",
        "btn_user_device_settings": "🪟 ជ្រើសរើស Windows Device (PC)",
        "btn_change_device": "🪟 ផ្លាស់ប្ដូរ Windows Device",
        "btn_adm_toggle_dev_policy": "👥 សិទ្ធិ User ជ្រើស Device: {policy}",
        "adm_device_menu_title": (
            "🪟 **ការកំណត់ Windows Device Models (Admin Control)**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• 🎯 **របៀបកំណត់សកល (Global Mode)៖**\n  👉 `{current_mode}`\n"
            "• 👥 **សិទ្ធិ User ជ្រើសរើស Device៖**\n  👉 `{user_policy}`\n\n"
            "• 💻 **Device Model៖** `{sample_device}`\n"
            "• ⚙️ **System Version៖** `{sample_system}`\n"
            "• 📦 **App Version៖** `{sample_app}`\n"
            "• 🛡️ **Telegram API៖** `2040 (Telegram Desktop - Safe 100%)`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "💡 _Bot ដំណើរការតែលើ Windows PC Profiles ផ្លូវការ ដើម្បីសុវត្ថិភាពខ្ពស់ និងការពារ Account Die!_"
        ),
        "user_device_menu_title": (
            "🪟 **ការជ្រើសរើស Windows PC Device (Safe & Anti-Ban)**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "ជ្រើសរើសម៉ូដែល Windows PC សម្រាប់ Create Session & Recreate Session៖\n\n"
            "• 🎯 **ម៉ូដែលសកម្ម (Active Profile)៖**\n  👉 `{current_mode}`\n\n"
            "• 💻 **Device Model៖** `{sample_device}`\n"
            "• ⚙️ **System Version៖** `{sample_system}`\n"
            "• 📦 **App Version៖** `{sample_app}`\n"
            "• 🛡️ **Telegram API៖** `2040 (Official Windows Desktop)`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "💡 _គណនីរបស់អ្នកនឹងបង្ហាញលើ Telegram ថា Login ពីកុំព្យូទ័រ Windows 100% Authentic និងមានសុវត្ថិភាពខ្ពស់បំផុត!_{policy_note}"
        )
    },
    "en": {
        "welcome": (
            "💎 **A tao Tool TG — Telegram Control Center**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "🛡️ *Advanced Telegram Account Management & Automation System*\n"
            "⚡️ *Bulk Accounts • TData & Session Tools*\n\n"
            "👇 **Please select any tool below to begin:**"
        ),
        
        # Tool Buttons (All Tools on Main Menu)
        "btn_create_session": "➕ Create New Session",
        "btn_forward_msg": "🔄 Bulk Forward Messages",
        "btn_check_live": "🟢 Check Live (Country & 2FA)",
        "btn_check_contact_limit": "🚷 Check Contact Limit",
        "btn_check_spam": "🛡️ Check SpamBot Status",
        "btn_tdata_to_ssn": "📂 TData ➔ Session",
        "btn_ssn_to_tdata": "📁 Session ➔ TData (+ Original Session)",
        "btn_read_otp": "📨 Get Login OTP (777000)",
        "btn_check_reg": "⏰ Account Registration Age",
        "btn_check_devices": "📱 Check Devices",
        "btn_kick_devices": "🚪 Logout Other Devices",
        "btn_delete_passkeys": "🗑️ Delete Passkeys",
        "btn_logout_account": "❌ Log Out Account (Permanent)",
        "btn_clean_chats": "🧹 Wipe Chats, Username & Bio",
        "btn_add_2fa": "➕ Set 2FA Password",
        "btn_remove_2fa": "❌ Remove 2FA Password",
        "btn_reset_2fa": "🔒 7-Day 2FA Reset",
        "btn_update_name": "✏️ Change Account Name",
        "btn_update_photo": "🖼️ Change Profile Photo",
        "btn_rename_zip": "🏷️ Rename File ZIP",
        "btn_merge_files": "📦 Merge Files / ZIPs",
        "btn_merge_add_more": "➕ Add More Files",
        "btn_merge_now": "⚡ Merge Now",
        "btn_cancel": "❌ Cancel",
        
        # Action & Navigation Buttons
        "btn_export_live_zip": "📦 Export Live Only (.zip)",
        "btn_clean_dead_sessions": "🗑️ Clean Dead Sessions",
        "btn_delay_mode": "⏱️ Speed: {delay}s ({mode})",
        "btn_custom_delay": "⚙️ Custom",
        "delay_fast": "Fast",
        "delay_safe": "Safe",
        "delay_stealth": "Stealth",
        "clean_dead_done": "🗑️ Successfully cleaned {count} dead session(s)!",
        
        "btn_guide": "📖 Guide & Help",
        "btn_lang": "🌐 Language / ភាសា / 语言",
        "btn_back_home": "🏠 Main Menu",
        "btn_back_category": "◀️ Back",
        "btn_add_another": "➕ Add Session More",
        "btn_recreate_more": "➕ Create / Recreate More Sessions",
        "btn_recreate_session": "🔄 Recreate / Re-login Session",
        "btn_recreate_by_phone": "📱 Login / Recreate by Phone Number",
        "btn_recreate_old_to_new": "🔄 Recreate New Session (Upload Old)",
        "recreate_old_to_new_title": "🔄 Recreate New Session from Old Session",
        "btn_set_recreate_2fa": "🔐 Set 2FA Password",
        "btn_change_recreate_2fa": "🔐 2FA: {pwd} (Change)",
        "btn_clear_recreate_2fa": "❌ Clear 2FA",
        "recreate_2fa_prompt": (
            "🔐 **Set 2FA Password for Recreating Sessions**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "Please send your 2FA account password as text:\n\n"
            "💡 _This password will be used automatically when logging into accounts during recreation._"
        ),
        "recreate_2fa_saved": (
            "✅ **2FA Password Set: `{pwd}` Successfully!**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📥 **Now upload your old `.session` file(s) or `.zip` / `.rar` archive to recreate:**"
        ),
        "recreate_2fa_cleared": "🗑️ 2FA Password cleared successfully!",
        "interactive_2fa_need_old": (
            "🔐 **Old 2FA Password Needed**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📱 **Account:** `{filename}`\n\n"
            "👉 **Please send the OLD 2FA password of this account as text:**"
        ),
        "interactive_2fa_wrong_retry": (
            "❌ **2FA Password Incorrect!**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📱 **Account:** `{filename}`\n"
            "🛡️ **Old session is 100% safe & NOT logged out.**\n\n"
            "👉 **Please send the CORRECT 2FA password to try again:**"
        ),
        "interactive_2fa_ask_new": (
            "🔐 **Do you want to create a NEW 2FA password or skip (keep same old 2FA)?**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "✅ Received Old 2FA: `{old_pwd}`\n\n"
            "👉 **Choose an option below:**"
        ),
        "btn_keep_old_2fa": "🔄 Skip (Keep Same Old 2FA)",
        "btn_create_new_2fa": "✏️ Create NEW 2FA Password",
        "btn_remove_2fa_opt": "❌ Remove 2FA Password",
        "prompt_enter_new_2fa": (
            "✏️ **Set New 2FA Password**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "Please send the NEW 2FA password you want to set:"
        ),
        "recreate_2fa_new_saved": "✅ **New 2FA Set: `{new_pwd}`!**\n⚡ Continuing recreation process now...",
        "btn_mode_2fa_keep": "🆕 New 2FA: Keep Same",
        "btn_mode_2fa_new": "🆕 New 2FA: Change to {pwd}",
        "btn_mode_2fa_remove": "🆕 New 2FA: Remove 2FA",
        "choose_new_2fa_menu_title": (
            "🆕 **Configure New Session 2FA Policy**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "Choose how to handle 2FA on recreated sessions:"
        ),
        "recreate_hub_title": "Session Creation & Recreate Hub",
        "recreate_hub_desc": "Select how you want to create or recreate Telegram sessions:",
        "recreate_success_single": (
            "🔄 **New Session Recreated Successfully (100% Working)!**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "👤 **Account Name:** **{name}**\n"
            "📱 **Phone Number:** `+{phone}`\n"
            "🆔 **Telegram ID:** `{id}`\n"
            "🔐 **2FA Password:** `{twofa}`\n"
            "📱 **Emulated Device:** `{device}`\n"
            "🚪 **Old Session:** `Logged out / Terminated 100%`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📁 **Attached Files (2 in 1 Pair):**\n"
            "  ├ 📄 `{session_file}`\n"
            "  └ 📄 `{json_file}`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        ),
        "recreate_success_zip": (
            "✅ **Recreated New Sessions Package Ready (Working 100%)!**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• Successfully Recreated: `{success}/{total}` accounts\n"
            "• Failed / Expired: `{failed}` accounts\n"
            "• 🚪 Old Sessions: `All Old Sessions Logged out / Terminated`\n"
            "• Execution Time: `{elapsed}s`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        ),
        "btn_export_zip": "📦 Export All (.zip)",
        "resend_recreated_not_found": "⚠️ No saved recreated-session ZIP was found in your account folder. Temporary files are kept for about 2 hours.",
        "resend_recreated_caption": "📦 Your saved recreated-session archive.",
        "btn_use_created": "⚡ Use Newly Created Sessions ({count})",
        
        # Forward Wizard (Only Place with Session Manager)
        "fwd_menu_title": (
            "🔄 **Forward Messages to Groups (Bulk Mode)**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "Select the session source to use for forwarding:"
        ),
        "btn_use_local": "🎛️ Local Stored Sessions ({count})",
        "btn_upload_new": "📤 Upload New Session (.session / .zip / .rar)",
        "fwd_select_source_msg": (
            "✅ **Bulk `{count}` session(s) ready!**\n\n"
            "👉 **Please send the message link you want to forward**\n"
            "Example:\n"
            "`https://t.me/c/1234567890/55` or `https://t.me/groupname/123`"
        ),
        "fwd_link_success": "✅ **Message Link received successfully!**\n\n👉 Choose destination target and forwarding speed:",
        "btn_fwd_custom": "🎯 Custom Target Groups",
        "btn_fwd_all": "👥 All Groups in Account (Select All)",
        "btn_fwd_select": "🔘 Select Specific Groups",
        "fwd_custom_prompt": (
            "🎯 **Enter Target Groups**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "Send group usernames or links (one per line):\n\n"
            "Example:\n"
            "`@group1`\n`@group2`\n`https://t.me/group3`"
        ),
        "fwd_custom_saved": "✅ **Received `{count}` target group(s) successfully!**\n👉 Please select delay speed below:",
        "send_phone_prompt": (
            "➕ **Create New Session Wizard**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "Please send the Telegram phone number\n"
            "👉 Example `+85512345678` or `+12025550192`"
        ),
        "code_sent": (
            "📨 **Verification Code Sent!**\n\n"
            "Telegram sent a login code to `{phone}`.\n\n"
            "👉 Send the code here (e.g. `12345`)"
        ),
        "2fa_detected": (
            "🔐 **Two-Step Verification Detected**\n\n"
            "This account requires a 2FA password.\n"
            "👉 Send your 2FA password now:"
        ),
        "session_created": (
            "💎 **Session Created Successfully!**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "👤 **Account Name:** **{name}**\n"
            "📱 **Phone Number:** `+{phone}`\n"
            "🆔 **Telegram ID:** `{id}`\n"
            "🔐 **2FA Password:** `{twofa}`\n"
            "📱 **Emulated Device:** `{device}`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📁 **Attached Files (2 in 1 Pair):**\n"
            "  ├ 📄 `{session_file}`\n"
            "  └ 📄 `{json_file}`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📦 **Current Batch Count:** `{count}` account(s) ready"
        ),
        "clean_no_spam": "🟢 Clean (No Spam)",
        "spammed_prefix": "🔴 Spammed",
        "no_response_spambot": "⚠️ No Response from @SpamBot",
        "restricted_prefix": "🟡 Restricted",
        "processing": "⚡ Processing Accounts...",
        "summary_title": "📊 Task Summary Report",
        "total_label": "Total Accounts",
        "success_label": "Successful",
        "failed_label": "Failed / Expired",
        "time_label": "Execution Time",
        
        # Local session manager texts (Only used in Forward)
        "local_manager_title": "🎛️ **Local Bulk Session Manager (For Forward)**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n• Total Stored Sessions: `{total}`\n• Selected Sessions: `{selected}`\n\n👉 Click on session name to toggle selection.\n👉 Click 🗑️ to delete session file immediately.",
        "no_local_sessions": "⚠️ **No local sessions found! Please upload session files.**",
        "btn_select_all": "⚡ Select All",
        "btn_unselect_all": "🧹 Unselect All",
        "btn_proceed_fwd": "🚀 Proceed Forward with Bulk ({count}) Sessions",
        "btn_delete": "🗑️ Delete",
        "btn_prev": "◀️ Prev",
        "btn_next": "Next ▶️",
        
        # OTP Viewer texts
        "otp_select_title": "📨 **Telegram Login OTP Viewer (777000)**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n• Total Sessions: `{total}`\n\n👉 Click on any session below to view its Telegram login code immediately:",
        "no_otp_sessions": "⚠️ **No session files found for OTP viewing! Please upload session files.**",
        "btn_refresh_code": "🔄 Refresh Code",
        "btn_back_otp_list": "◀️ Back to Sessions List",
        "btn_view_existing_otp": "⚡ Open Saved Sessions ({count})",
        "otp_checking_prompt": "⏳ Connecting to session and fetching OTP code from 777000...",
        "otp_not_found": "⚠️ No numeric login code found in latest message",
        "otp_no_messages": "⚠️ No messages found from Telegram (777000)",
        "otp_account_label": "Account",
        "otp_code_label": "Login Code (OTP)",
        "otp_time_label": "Received Time",
        "otp_2fa_label": "2FA Password",
        "otp_msg_label": "Full Message",
        "otp_status_die": "🔴 Session is revoked, banned, or dead",
        "otp_status_2fa_needed": "🔐 2FA Password needed (not found in paired JSON)",

        # Admin System texts
        "btn_admin_panel": "👑 Admin Control Panel",
        "user_banned_alert": "🚫 **Your account has been banned from using this bot!**\nPlease contact the administrator.",
        "maintenance_alert": "🛠️ **Bot is currently under maintenance!**\nPlease try again later.",
        "private_access_alert": (
            "🔒 **Access Restricted (Whitelist Only)!**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "You are not authorized to use this bot yet.\n\n"
            "🆔 **Your Telegram ID:** `{user_id}`\n"
            "👉 Please send your ID to the Admin to request access."
        ),
        "admin_menu_title": (
            "👑 **Admin Control Center**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• Total Users: `{total_users}`\n"
            "• System Status: {status}\n"
            "• Access Mode: {access_mode}\n"
            "• Whitelisted: `{whitelist_count}`\n"
            "• Banned: `{banned_count}`\n"
            "• Admins: `{admin_count}`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        ),
        "btn_adm_view_users": "👥 View All Users ({count})",
        "btn_adm_export_users": "📥 Export Users List (.txt)",
        "btn_adm_session_inventory": "📦 Export Session Inventory (.txt)",
        "adm_users_title": (
            "👥 **Bot Users Directory & Usage Stats**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• Total Registered Users: `{total}`\n"
            "• Page: `{page}/{total_pages}`\n\n"
            "{user_entries}\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        ),
        "btn_adm_stats": "📊 Bot Statistics",
        "btn_adm_broadcast": "📢 Broadcast Message",
        "btn_adm_whitelist": "👥 Whitelist Users ({count})",
        "btn_adm_banned": "🚫 Banned Users ({count})",
        "btn_adm_mode_toggle": "⚙️ Access: {mode}",
        "btn_adm_maint_toggle": "🛠️ Maintenance: {status}",
        "btn_adm_manage_admins": "👑 Manage Admins ({count})",
        "btn_adm_add_whitelist": "➕ Add ID to Whitelist",
        "btn_adm_remove_whitelist": "➖ Remove from Whitelist",
        "btn_adm_ban_user": "🚫 Ban User ID",
        "btn_adm_unban_user": "✅ Unban User ID",
        "btn_adm_add_admin": "➕ Add New Admin",
        "btn_adm_remove_admin": "➖ Remove Admin",
        "btn_confirm_broadcast": "🚀 Confirm & Send Broadcast",
        "btn_cancel_broadcast": "❌ Cancel Broadcast",
        "adm_broadcast_prompt": (
            "📢 **Broadcast Message to All Users**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "Please send the message text, photo, or forwarded message to broadcast:"
        ),
        "adm_broadcast_preview": (
            "📢 **Broadcast Preview**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• Total Recipients: `{total}` users\n\n"
            "👉 Review your message above. If correct, click **Confirm & Send Broadcast** below:"
        ),
        "adm_broadcast_success": (
            "✅ **Broadcast Completed!**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• Delivered: `{success}/{total}` users\n"
            "• Failed (Blocked/Inactive): `{failed}` users\n"
            "• Time: `{elapsed}s`"
        ),
        "btn_adm_api_settings": "🔑 Telegram API ID & Hash Settings",
        "btn_adm_set_api": "➕ Set / Change API Pair",
        "btn_adm_reset_api": "🔄 Reset to Default API",
        "adm_api_menu_title": (
            "🔑 **Telegram API ID & API HASH Settings**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• 🆔 **Active API ID:** `{api_id}`\n"
            "• 🔑 **Active API Hash:** `{api_hash}`\n"
            "• ⚙️ **Source:** {status}\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "💡 _These credentials will be automatically used for all phone logins, recreate sessions, and paired .json files._"
        ),
        "adm_api_prompt": (
            "🔑 **Set New Telegram API ID & API HASH**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "Please send your **API_ID** and **API_HASH**:\n\n"
            "📌 **Format Examples:**\n"
            "• `12345678 0123456789abcdef0123456789abcdef`\n"
            "• Or two lines (Line 1: API ID, Line 2: API HASH)\n"
            "• Or `api_id=12345678, api_hash=5720...`\n\n"
            "💡 _You can obtain credentials from https://my.telegram.org_"
        ),
        "adm_api_saved": "✅ **Telegram API ID `{api_id}` & Hash saved successfully!**\nAll login and recreate functions will use this new API immediately.",
        "adm_api_reset_done": "🔄 **Successfully reset to built-in Default API credentials!**",
        "adm_api_invalid": "⚠️ **Invalid API ID or API Hash format!**\nAPI ID must be digits and API Hash must be a 32-character string.\nPlease send again:",
        "btn_adm_device_settings": "🪟 Windows Devices & User Permissions",
        "btn_dev_specific_models": "🎯 Select Windows Models",
        "btn_user_device_settings": "🪟 Windows PC Devices",
        "btn_change_device": "🪟 Change Windows Device",
        "btn_adm_toggle_dev_policy": "👥 User Device Permission: {policy}",
        "adm_device_menu_title": (
            "🪟 **Windows PC Profiles & User Control Settings**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• 🎯 **Global Device Mode:**\n  👉 `{current_mode}`\n"
            "• 👥 **User Device Permission:**\n  👉 `{user_policy}`\n\n"
            "• 💻 **Device Model:** `{sample_device}`\n"
            "• ⚙️ **System Version:** `{sample_system}`\n"
            "• 📦 **App Version:** `{sample_app}`\n"
            "• 🛡️ **Telegram API:** `2040 (Official Telegram Desktop)`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "💡 _Bot exclusively uses Windows PC profiles for highest stability and zero ban risk._"
        ),
        "user_device_menu_title": (
            "🪟 **Windows PC Device Selection (Safe & Anti-Ban)**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "Choose your preferred Windows PC profile for Create Session & Recreate Session:\n\n"
            "• 🎯 **Active Device Profile:**\n  👉 `{current_mode}`\n\n"
            "• 💻 **Device Model:** `{sample_device}`\n"
            "• ⚙️ **System Version:** `{sample_system}`\n"
            "• 📦 **App Version:** `{sample_app}`\n"
            "• 🛡️ **Telegram API:** `2040 (Official Telegram Desktop)`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "💡 _Your account will authentically appear on Telegram as logged in from this Windows PC._{policy_note}"
        )
    },
    "zh": {
        "welcome": (
            "💎 **A tao Tool TG — 专业 Telegram 控制中心**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "🛡️ *高级 Telegram 账号管理与自动化系统*\n"
            "⚡️ *批量账号 • TData 与 Session 工具箱*\n\n"
            "👇 **请在下方直接选择您要使用的功能：**"
        ),
        
        # Tool Buttons (All Tools on Main Menu)
        "btn_create_session": "➕ 创建新 Session",
        "btn_forward_msg": "🔄 多账号轮询批量转发",
        "btn_check_live": "🟢 检查存活 (含国家 & 2FA)",
        "btn_check_contact_limit": "🚷 检查双向加人限制",
        "btn_check_spam": "🛡️ 检查 SpamBot 状态",
        "btn_tdata_to_ssn": "📂 TData ➔ Session",
        "btn_ssn_to_tdata": "📁 Session ➔ TData (+ 原装 Session)",
        "btn_read_otp": "📨 获取官方登录验证码 (777000)",
        "btn_check_reg": "⏰ 查询账号注册时间",
        "btn_check_devices": "📱 检查登录设备 (Check Devices)",
        "btn_kick_devices": "🚪 踢出其他所有设备",
        "btn_delete_passkeys": "🗑️ 删除 Passkeys",
        "btn_logout_account": "❌ 彻底注销/登出账号",
        "btn_clean_chats": "🧹 清空会话、用户名与简介",
        "btn_add_2fa": "➕ 设置/修改 2FA 密码",
        "btn_remove_2fa": "❌ 删除 2FA 密码",
        "btn_reset_2fa": "🔒 7天强重置 2FA",
        "btn_update_name": "✏️ 批量修改昵称",
        "btn_update_photo": "🖼️ 批量修改头像",
        "btn_rename_zip": "🏷️ 重命名 ZIP 文件",
        "btn_merge_files": "📦 合并文件 / ZIP",
        "btn_merge_add_more": "➕ 添加更多文件",
        "btn_merge_now": "⚡ 立即合并",
        "btn_cancel": "❌ 取消",
        
        # Action & Navigation Buttons
        "btn_export_live_zip": "📦 仅导出存活账号 (.zip)",
        "btn_clean_dead_sessions": "🗑️ 清理全部失效 Session",
        "btn_delay_mode": "⏱️ 发送间隔: {delay}s ({mode})",
        "btn_custom_delay": "⚙️ 自定义",
        "delay_fast": "快速",
        "delay_safe": "安全",
        "delay_stealth": "防封隐身",
        "clean_dead_done": "🗑️ 已成功清理 {count} 个失效账号！",
        
        "btn_guide": "📖 功能使用指南",
        "btn_lang": "🌐 语言 / Language / ភាសា",
        "btn_back_home": "🏠 返回主菜单",
        "btn_back_category": "◀️ 返回",
        "btn_add_another": "➕ 继续创建更多 Session",
        "btn_recreate_more": "➕ 创建 / 重新生成更多 Session",
        "btn_recreate_session": "🔄 重新登录 / 生成 Session",
        "btn_recreate_by_phone": "📱 手机号登录/重新生成 (Phone)",
        "btn_recreate_old_to_new": "🔄 旧 Session 生成全新 Session (Recreate)",
        "recreate_old_to_new_title": "🔄 旧 Session 重新生成全新 Session",
        "btn_set_recreate_2fa": "🔐 设置 2FA 密码 (Set 2FA)",
        "btn_change_recreate_2fa": "🔐 2FA: {pwd} (点击修改)",
        "btn_clear_recreate_2fa": "❌ 清除 2FA",
        "recreate_2fa_prompt": (
            "🔐 **设置 Recreate Session 的 2FA 密码**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "请发送您账号的 2FA 二级密码：\n\n"
            "💡 _该密码将在生成全新 Session 登录时自动填入验证。_"
        ),
        "recreate_2fa_saved": (
            "✅ **2FA 密码已保存为：`{pwd}`！**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📥 **现在请发送您的旧 `.session` 账号文件或 `.zip` / `.rar` 压缩包开始重新生成：**"
        ),
        "recreate_2fa_cleared": "🗑️ 2FA 密码已清除！",
        "interactive_2fa_need_old": (
            "🔐 **需要旧 2FA 密码 (Old 2FA Needed)**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📱 **账号文件:** `{filename}`\n\n"
            "👉 **请发送该账号当前的旧 2FA 密码：**"
        ),
        "interactive_2fa_wrong_retry": (
            "❌ **2FA 密码错误 (Incorrect)!**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📱 **账号文件:** `{filename}`\n"
            "🛡️ **原 Session 完好无损，未被登出 (Safe 100%)。**\n\n"
            "👉 **请发送正确的 2FA 密码以重试：**"
        ),
        "interactive_2fa_ask_new": (
            "🔐 **您是要创建全新 2FA 密码，还是跳过（保持旧 2FA 不变）？**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "✅ 已接收旧 2FA 密码：`{old_pwd}`\n\n"
            "👉 **请选择以下操作：**"
        ),
        "btn_keep_old_2fa": "🔄 跳过 (保持旧 2FA 不变)",
        "btn_create_new_2fa": "✏️ 设置全新 2FA 密码",
        "btn_remove_2fa_opt": "❌ 彻底删除 2FA 密码",
        "prompt_enter_new_2fa": (
            "✏️ **设置全新 2FA 密码**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "请发送您要设置的全新 2FA 密码："
        ),
        "recreate_2fa_new_saved": "✅ **全新 2FA 密码已设置：`{new_pwd}`！**\n⚡ 正在继续完成全新 Session 生成...",
        "btn_mode_2fa_keep": "🆕 新 2FA: 保持原样",
        "btn_mode_2fa_new": "🆕 新 2FA: 修改为 {pwd}",
        "btn_mode_2fa_remove": "🆕 新 2FA: 清除 2FA",
        "choose_new_2fa_menu_title": (
            "🆕 **配置全新 Session 的 2FA 策略**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "请选择生成全新 Session 后的 2FA 处理方式："
        ),
        "recreate_hub_title": "Session 重新登录与生成中心 (Recreate Hub)",
        "recreate_hub_desc": "请选择您要重新生成或登录 Session 的方式：",
        "recreate_success_single": (
            "🔄 **全新 Session 重新生成成功 (100% Working)！**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "👤 **账号昵称:** **{name}**\n"
            "📱 **手机号码:** `+{phone}`\n"
            "🆔 **Telegram ID:** `{id}`\n"
            "🔐 **2FA 密码:** `{twofa}`\n"
            "📱 **模拟设备:** `{device}`\n"
            "🚪 **旧 Session 状态:** `已彻底注销登出 (100% Revoked)`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📁 **生成账号文件 (2 合 1 打包):**\n"
            "  ├ 📄 `{session_file}`\n"
            "  └ 📄 `{json_file}`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        ),
        "recreate_success_zip": (
            "✅ **全新 Session 批量重新生成完成 (Working 100%)！**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• 成功重新生成: `{success}/{total}` 个账号\n"
            "• 失败 / 已失效: `{failed}` 个账号\n"
            "• 🚪 旧 Session 状态: `全部旧 Session 已注销登出`\n"
            "• 总耗时: `{elapsed}s`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        ),
        "btn_export_zip": "📦 导出全部 (.zip)",
        "resend_recreated_not_found": "⚠️ 您的账号目录中没有找到已保存的 Session ZIP。临时文件大约保留 2 小时。",
        "resend_recreated_caption": "📦 您保存的 Session 压缩包。",
        "btn_use_created": "⚡ 直接运行刚创建的账号 ({count})",
        
        # Forward Wizard (Only Place with Session Manager)
        "fwd_menu_title": (
            "🔄 **批量转发消息到群组 (Bulk 模式)**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "请选择用于转发的账号来源："
        ),
        "btn_use_local": "🎛️ 本地已存账号 ({count})",
        "btn_upload_new": "📤 上传新账号 (.session / .zip / .rar)",
        "fwd_select_source_msg": (
            "✅ **已就绪 `{count}` 个账号！**\n\n"
            "👉 **请发送您要转发的消息链接**\n"
            "例如：\n"
            "`https://t.me/c/1234567890/55` 或 `https://t.me/groupname/123`"
        ),
        "fwd_link_success": "✅ **成功获取消息链接！**\n\n👉 请选择转发目标与发送间隔：",
        "btn_fwd_custom": "🎯 自定义目标群组",
        "btn_fwd_all": "👥 账号内所有群组 (全选)",
        "btn_fwd_select": "🔘 自行勾选指定群组",
        "fwd_custom_prompt": (
            "🎯 **输入目标群组**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "请发送群组用户名或链接（每行一个）：\n\n"
            "例如：\n"
            "`@group1`\n`@group2`\n`https://t.me/group3`"
        ),
        "fwd_custom_saved": "✅ **已成功接收 `{count}` 个目标群组！**\n👉 请在下方选择发送间隔：",
        "send_phone_prompt": (
            "➕ **创建新 Session 引导**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "请输入带国家区号的手机号码\n"
            "👉 例如 `+85512345678` 或 `+12025550192`"
        ),
        "code_sent": (
            "📨 **验证码已发送！**\n\n"
            "Telegram 已向 `{phone}` 发送了登录验证码。\n\n"
            "👉 请直接发送验证码 (例如 `12345`)"
        ),
        "2fa_detected": (
            "🔐 **检测到两步验证密码 (2FA)**\n\n"
            "该账号已开启两步验证。\n"
            "👉 请输入您的 2FA 密码："
        ),
        "session_created": (
            "💎 **Session 创建成功！**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "👤 **账号昵称:** **{name}**\n"
            "📱 **手机号码:** `+{phone}`\n"
            "🆔 **Telegram ID:** `{id}`\n"
            "🔐 **2FA 密码:** `{twofa}`\n"
            "📱 **模拟设备:** `{device}`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📁 **生成账号文件 (2 合 1 打包):**\n"
            "  ├ 📄 `{session_file}`\n"
            "  └ 📄 `{json_file}`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📦 **本次批次总数:** `{count}` 个账号"
        ),
        "clean_no_spam": "🟢 正常 (无 Spam)",
        "spammed_prefix": "🔴 限制封禁",
        "no_response_spambot": "⚠️ @SpamBot 未回复",
        "restricted_prefix": "🟡 受限",
        "processing": "⚡ 正在并发处理中...",
        "summary_title": "📊 任务统计报告",
        "total_label": "总账号数",
        "success_label": "处理成功",
        "failed_label": "失败 / 失效",
        "time_label": "耗时",
        
        # Local session manager texts (Only used in Forward)
        "local_manager_title": "🎛️ **本地 Session 管理器 (群发专用)**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n• 本地账号总数: `{total}`\n• 已选择账号: `{selected}`\n\n👉 点击账号名称可切换选择/取消。\n👉 点击 🗑️ 可直接删除该 Session 文件。",
        "no_local_sessions": "⚠️ **未发现本地 Session 文件！请先上传新账号。**",
        "btn_select_all": "⚡ 全选",
        "btn_unselect_all": "🧹 取消全选",
        "btn_proceed_fwd": "🚀 使用选中的 ({count}) 个账号开始转发",
        "btn_delete": "🗑️ 删除",
        "btn_prev": "◀️ 上一页",
        "btn_next": "下一页 ▶️",
        
        # OTP Viewer texts
        "otp_select_title": "📨 **Telegram 官方登录验证码查看器 (777000)**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n• 账号总数: `{total}`\n\n👉 点击下方任意账号，立即提取来自 777000 的最新登录验证码：",
        "no_otp_sessions": "⚠️ **未发现可用 Session 文件！请先上传账号文件。**",
        "btn_refresh_code": "🔄 重新刷新验证码",
        "btn_back_otp_list": "◀️ 选择其他 Session",
        "btn_view_existing_otp": "⚡ 查看已保存的账号 ({count})",
        "otp_checking_prompt": "⏳ 正在连接 Session 并检索 777000 官方验证码...",
        "otp_not_found": "⚠️ 最新消息中未发现纯数字验证码",
        "otp_no_messages": "⚠️ 未收到来自 777000 的任何消息",
        "otp_account_label": "账号",
        "otp_code_label": "登录验证码 (OTP)",
        "otp_time_label": "接收时间",
        "otp_2fa_label": "2FA 密码",
        "otp_msg_label": "完整消息内容",
        "otp_status_die": "🔴 Session 已失效、封号或被踢 (Die)",
        "otp_status_2fa_needed": "🔐 账号已开启 2FA (未在 JSON 中找到密码)",

        # Admin System texts
        "btn_admin_panel": "👑 管理员控制面板",
        "user_banned_alert": "🚫 **您的账号已被禁止使用本机器人！**\n如有疑问请联系管理员。",
        "maintenance_alert": "🛠️ **系统正在维护中 (Maintenance Mode)！**\n请稍候再试，我们将很快恢复服务。",
        "private_access_alert": (
            "🔒 **私密授权模式 (仅限白名单)！**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "您尚未获得使用权限。\n\n"
            "🆔 **您的 Telegram ID：** `{user_id}`\n"
            "👉 请将此 ID 发送给管理员以申请授权。"
        ),
        "admin_menu_title": (
            "👑 **管理员控制中心 (Admin Center)**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• 总用户数: `{total_users}`\n"
            "• 运行状态: {status}\n"
            "• 访问权限模式: {access_mode}\n"
            "• 白名单用户: `{whitelist_count}`\n"
            "• 封禁用户: `{banned_count}`\n"
            "• 管理员数量: `{admin_count}`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        ),
        "btn_adm_view_users": "👥 查看所有用户 ({count})",
        "btn_adm_export_users": "📥 导出用户清单 (.txt)",
        "btn_adm_session_inventory": "📦 导出 Session 清单 (.txt)",
        "adm_users_title": (
            "👥 **Bot 用户花名册与使用统计**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• 注册用户总数：`{total}` 人\n"
            "• 当前页码：`{page}/{total_pages}`\n\n"
            "{user_entries}\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        ),
        "btn_adm_stats": "📊 系统统计数据",
        "btn_adm_broadcast": "📢 全员广播推送",
        "btn_adm_whitelist": "👥 白名单管理 ({count})",
        "btn_adm_banned": "🚫 封禁黑名单 ({count})",
        "btn_adm_mode_toggle": "⚙️ 访问模式: {mode}",
        "btn_adm_maint_toggle": "🛠️ 维护模式: {status}",
        "btn_adm_manage_admins": "👑 管理员列表 ({count})",
        "btn_adm_add_whitelist": "➕ 添加用户至白名单",
        "btn_adm_remove_whitelist": "➖ 移出白名单",
        "btn_adm_ban_user": "🚫 封禁指定 User ID",
        "btn_adm_unban_user": "✅ 解封 User ID",
        "btn_adm_add_admin": "➕ 添加新管理员",
        "btn_adm_remove_admin": "➖ 移除管理员",
        "btn_confirm_broadcast": "🚀 确认全员推送",
        "btn_cancel_broadcast": "❌ 取消广播",
        "adm_broadcast_prompt": (
            "📢 **向所有用户发送广播推送**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "请直接发送您要推送的消息内容（支持文本、图片或转发消息）："
        ),
        "adm_broadcast_preview": (
            "📢 **广播消息预览**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• 预计接收人数：`{total}` 人\n\n"
            "👉 请确认上方消息无误，如需发送请点击下方的 **确认全员推送**："
        ),
        "adm_broadcast_success": (
            "✅ **广播推送完成！**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• 成功送达：`{success}/{total}` 人\n"
            "• 发送失败 (封禁/注销)：`{failed}` 人\n"
            "• 总耗时：`{elapsed}s`"
        ),
        "btn_adm_api_settings": "🔑 Telegram API ID 与 Hash 设置",
        "btn_adm_set_api": "➕ 设置 / 修改 API 密钥对",
        "btn_adm_reset_api": "🔄 恢复为默认 API",
        "adm_api_menu_title": (
            "🔑 **Telegram API ID 与 API HASH 设置中心**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• 🆔 **当前生效 API ID：** `{api_id}`\n"
            "• 🔑 **当前生效 API Hash：** `{api_hash}`\n"
            "• ⚙️ **配置来源：** {status}\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "💡 _该 API 凭证将自动应用于所有手机号登录、Recreate Session 以及生成的 .json 元数据文件。_"
        ),
        "adm_api_prompt": (
            "🔑 **设置全新的 Telegram API ID & API HASH**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "请直接发送您的 **API_ID** 与 **API_HASH**：\n\n"
            "📌 **输入格式示例：**\n"
            "• `12345678 0123456789abcdef0123456789abcdef`\n"
            "• 或分两行发送（第一行 API ID，第二行 API HASH）\n"
            "• 或 `api_id=12345678, api_hash=5720...`\n\n"
            "💡 _您可以在 https://my.telegram.org 申请获取 API 凭据。_"
        ),
        "adm_api_saved": "✅ **Telegram API ID `{api_id}` 与 API Hash 已保存生效！**\n所有登录与 Session 生成功能将立即使用此 API。",
        "adm_api_reset_done": "🔄 **已成功恢复为系统内置默认 API 凭据！**",
        "adm_api_invalid": "⚠️ **输入的 API ID 或 API HASH 格式有误！**\nAPI ID 必须为纯数字，API HASH 必须为 32 位字符串。\n请重新发送：",
        "btn_adm_device_settings": "🪟 Windows 设备型号与用户权限",
        "btn_dev_specific_models": "🎯 选择 Windows 型号",
        "btn_user_device_settings": "🪟 Windows 电脑设备型号",
        "btn_change_device": "🪟 更改 Windows 设备",
        "btn_adm_toggle_dev_policy": "👥 用户设备权限: {policy}",
        "adm_device_menu_title": (
            "🪟 **Windows 电脑设备配置与用户权限控制**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• 🎯 **全局默认模式:**\n  👉 `{current_mode}`\n"
            "• 👥 **用户设备权限:**\n  👉 `{user_policy}`\n\n"
            "• 💻 **设备型号:** `{sample_device}`\n"
            "• ⚙️ **系统版本:** `{sample_system}`\n"
            "• 📦 **客户端版本:** `{sample_app}`\n"
            "• 🛡️ **Telegram API:** `2040 (官方 Telegram Desktop - 安全防封)`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "💡 _系统专一采用官方 Windows PC 协议与参数，保障 Session 极高存活率与安全！_"
        ),
        "user_device_menu_title": (
            "🪟 **Windows 电脑设备型号选择 (安全防封)**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "为您新建 Session 或重新生成 Session 选择专属 Windows PC 型号：\n\n"
            "• 🎯 **当前激活设备:**\n  👉 `{current_mode}`\n\n"
            "• 💻 **设备型号:** `{sample_device}`\n"
            "• ⚙️ **系统版本:** `{sample_system}`\n"
            "• 📦 **客户端版本:** `{sample_app}`\n"
            "• 🛡️ **Telegram API:** `2040 (官方 Telegram Desktop)`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "💡 _您的账号将在 Telegram 上 100% 真实显示为从 Windows 桌面版登录，极致稳定。_{policy_note}"
        )
    },
}

INSTRUCTIONS_MAP = {
    "km": {
        "opt_recreate_old_to_new": ("🔄 Recreate Session ថ្មី (Upload Session ចាស់)", "ប្រព័ន្ធនឹងភ្ជាប់ទៅកាន់ Session ចាស់ ➔ ស្នើសុំ Login កូដថ្មី ➔ អាន OTP ស្វ័យប្រវត្តពី 777000 ➔ បង្កើត File `.session` ថ្មីស្រឡាង (New Owner) និងផ្ញើមកកាន់អ្នកភ្លាមៗ!\n\n📥 **សូមផ្ញើ File Session ចាស់របស់អ្នក (`.session` ឬ `.zip` / `.rar`)៖**"),
        "opt_check_live": ("🟢 ឆែក Live / Die", "ពិនិត្យមើលថាតើ Session នៅរស់ (Live) ឬងាប់ (Die/Revoked/Banned)។\n\n📥 **សូមផ្ញើ ឯកសារ `.session` (ឬភ្ជាប់ជាមួយ `.json`) ឬ file archive `.zip` / `.rar`**"),
        "opt_check_contact_limit": ("🚷 ឆែក Contact Limit", "ពិនិត្យមើលថាតើគណនីអាច Add Contact / ផ្ញើសារបានធម្មតា ឬជាប់ PeerFlood / Limit។\n\n📥 **សូមផ្ញើ ឯកសារ `.session` (ឬភ្ជាប់ជាមួយ `.json`) ឬ file archive `.zip` / `.rar`**"),
        "opt_read_otp": ("📨 អានកូដ OTP", "អានលេខកូដផ្ទៀងផ្ទាត់ចុងក្រោយពី Telegram (777000)។\n\n📥 **សូមផ្ញើ ឯកសារ `.session` (ឬភ្ជាប់ជាមួយ `.json`) ឬ file archive `.zip` / `.rar`**"),
        "opt_check_reg": ("⏰ ពិនិត្យអាយុកាលគណនី", "ឆែកមើលថ្ងៃខែឆ្នាំដែលគណនីបានបង្កើតដំបូង។\n\n📥 **សូមផ្ញើ ឯកសារ `.session` (ឬភ្ជាប់ជាមួយ `.json`) ឬ file archive `.zip` / `.rar`**"),
        "opt_tdata_to_ssn": ("📂 TData ➔ Session", "បម្លែង Folder Tdata មកជា file `.session`។\n\n📥 **សូមផ្ញើ ឯកសារ `.zip` ឬ `.rar` ដែលមាន Folder Tdata**"),
        "opt_ssn_to_tdata": ("📁 Session ➔ TData", "បម្លែង file `.session` ទៅជាទម្រង់ Tdata លើកុំព្យូទ័រ (+ រួមបញ្ចូល Session ដើម)។\n\n📥 **សូមផ្ញើ ឯកសារ `.session` (ឬភ្ជាប់ជាមួយ `.json`) ឬ file archive `.zip` / `.rar`**"),
        "opt_clean_chats": ("🧹 សម្អាតសារ, Contacts, Username & Bio", "⚠️ នឹងចាកចេញពីគ្រប់ Channel/Group, លុប Chat ទាំងអស់, លុប Contacts (លេខទូរស័ព្ទទាំងអស់), លុប Username (@username) និងលុប Bio ចោល។\n\n📥 **សូមផ្ញើ ឯកសារ `.session` ឬ `.zip` / `.rar`**"),
        "opt_kick_devices": ("🚪 ចាកចេញពីឧបករណ៍ផ្សេង", "Logout Session ទាំងអស់នៅលើឧបករណ៍ផ្សេង ដោយរក្សាទុក Session នេះឱ្យនៅរស់ (Terminates all other logins)។\n\n💡 _ចំណាំ៖ Telegram តម្រូវឱ្យ Session មានអាយុលើសពី 24 ម៉ោង ទើបអាច Kick ឧបករណ៍ចាស់ៗបាន។_\n\n📥 **សូមផ្ញើ ឯកសារ `.session` (ឬភ្ជាប់ជាមួយ `.json`) ឬ file archive `.zip` / `.rar`**"),
        "opt_logout_account": ("❌ Log Out គណនីទាំងស្រុង", "⚠️ **ការព្រមាន៖** មុខងារនេះនឹងធ្វើការ Sign Out / Invalidate គណនីចេញពី Telegram Server ទាំងស្រុង (Session នេះនឹងលែងអាចប្រើបានទៀតហើយ)។\n\n📥 **សូមផ្ញើ ឯកសារ `.session` (ឬភ្ជាប់ជាមួយ `.json`) ឬ file archive `.zip` / `.rar`**"),
        "opt_check_spam": ("🛡️ ពិនិត្យ SpamBot", "ឆែកស្ថានភាពគណនីជាមួយ @SpamBot ថាជាប់ Limit ឬអត់។\n\n📥 **សូមផ្ញើ ឯកសារ `.session` (ឬភ្ជាប់ជាមួយ `.json`) ឬ file archive `.zip` / `.rar`**"),
        "opt_reset_2fa": ("🔒 ស្នើសុំ Reset 7ថ្ងៃ", "ស្នើសុំ Reset ពាក្យសម្ងាត់ករណីភ្លេច 2FA រយៈពេល 7 ថ្ងៃ។\n\n📥 **សូមផ្ញើ ឯកសារ `.session` ឬ `.zip` / `.rar`**"),
        "opt_check_devices": ("📱 ពិនិត្យឧបករណ៍ក្នុងគណនី", "ពិនិត្យមើលបញ្ជីឧបករណ៍ទាំងអស់ដែលកំពុង Login ក្នុងគណនី (ម៉ូឌែល, OS, App, IP, ប្រទេស, និងកាលបរិច្ឆេទសកម្ម)។\n\n📥 **សូមផ្ញើ ឯកសារ `.session` (ឬភ្ជាប់ជាមួយ `.json`) ឬ file archive `.zip` / `.rar`**"),
        "opt_delete_passkeys": ("🗑️ លុប Passkeys ចេញពីគណនី", "ស្វែងរក និងលុប Passkeys (Biometric / Security Keys) ទាំងអស់ដែលបានភ្ជាប់ជាមួយគណនី ដើម្បីសុវត្ថិភាពខ្ពស់បំផុត និងការពារម្ចាស់ចាស់ Login ចូលវិញ។\n\n📥 **សូមផ្ញើ ឯកសារ `.session` (ឬភ្ជាប់ជាមួយ `.json`) ឬ file archive `.zip` / `.rar`**")
    },
    "en": {
        "opt_recreate_old_to_new": ("🔄 Recreate New Session (From Old)", "The bot connects to your old session ➔ Requests new authorization ➔ Auto-captures OTP from 777000 ➔ Generates a brand new `.session` file (New Owner) and sends it back to you immediately!\n\n📥 **Upload your old `.session` file(s) or `.zip` / `.rar` archive:**"),
        "opt_check_live": ("🟢 Check Live / Die", "Checks whether account session is active (Live) or revoked/banned (Die).\n\n📥 **Upload/Send `.session` (with optional `.json`) or `.zip` / `.rar` archive.**"),
        "opt_check_contact_limit": ("🚷 Check Contact Limit", "Checks if the account can add contacts or if it has PeerFlood / Contact Limitation.\n\n📥 **Upload/Send `.session` (with optional `.json`) or `.zip` / `.rar` archive.**"),
        "opt_read_otp": ("📨 Get Login Code", "Reads the latest verification code sent by Telegram (777000).\n\n📥 **Upload/Send `.session` (with optional `.json`) or `.zip` / `.rar` archive.**"),
        "opt_check_reg": ("⏰ Check Account Age", "Retrieves the registration date of the account.\n\n📥 **Upload/Send `.session` (with optional `.json`) or `.zip` / `.rar` archive.**"),
        "opt_tdata_to_ssn": ("📂 TData ➔ Session", "Converts Telegram Desktop `tdata` into `.session`.\n\n📥 **Upload/Send `.zip` or `.rar` containing `tdata` folder.**"),
        "opt_ssn_to_tdata": ("📁 Session ➔ TData", "Converts `.session` files into ready-to-run desktop TData (+ original session).\n\n📥 **Upload/Send `.session` (with optional `.json`) or `.zip` / `.rar` archive.**"),
        "opt_clean_chats": ("🧹 Wipe Chats, Contacts, Username & Bio", "⚠️ Leaves all groups/channels, wipes all chats, deletes all contacts, removes username (@username), and clears bio (about).\n\n📥 **Upload/Send `.session` or `.zip` / `.rar` archive.**"),
        "opt_kick_devices": ("🚪 Logout Other Devices", "Terminates all other active logins while keeping this session alive.\n\n💡 _Note: Telegram requires session to be active > 24 hours to terminate older sessions._\n\n📥 **Upload/Send `.session` (with optional `.json`) or `.zip` / `.rar` archive.**"),
        "opt_logout_account": ("❌ Log Out Account (Permanent)", "⚠️ **Warning:** This tool will permanently sign out / invalidate the session on Telegram servers (session becomes dead).\n\n📥 **Upload/Send `.session` (with optional `.json`) or `.zip` / `.rar` archive.**"),
        "opt_check_spam": ("🛡️ Check SpamBot", "Checks if account has spam limitations with @SpamBot.\n\n📥 **Upload/Send `.session` (with optional `.json`) or `.zip` / `.rar` archive.**"),
        "opt_reset_2fa": ("🔒 7-Day 2FA Reset", "Triggers official Telegram 7-day password recovery.\n\n📥 **Upload/Send `.session` or `.zip` / `.rar` archive.**"),
        "opt_check_devices": ("📱 Check Devices in Accounts", "Inspects all active sessions and authorized devices logged into the account (Device model, App, IP, Country, and Active time).\n\n📥 **Upload/Send `.session` (with optional `.json`) or `.zip` / `.rar` archive.**"),
        "opt_delete_passkeys": ("🗑️ Delete Passkeys in Accounts", "Detects and permanently removes all registered Passkeys (WebAuthn / Biometric keys) linked to the accounts for maximum safety and ownership protection.\n\n📥 **Upload/Send `.session` (with optional `.json`) or `.zip` / `.rar` archive.**")
    },
    "zh": {
        "opt_recreate_old_to_new": ("🔄 旧 Session 重新生成全新 Session", "系统将连接旧 Session ➔ 发起新登录 ➔ 自动抓取 777000 验证码 ➔ 生成全新所有权 `.session` 账号文件并立即回传给您！\n\n📥 **请发送您的旧 `.session` 账号文件或 `.zip` / `.rar` 压缩包：**"),
        "opt_check_live": ("🟢 检查存活 (Live/Die)", "快速检查 Session 状态是正常存活 (Live) 还是已失效封号 (Die)。\n\n📥 **请发送 `.session` (支持带 `.json`) 或 `.zip` / `.rar` 压缩包。**"),
        "opt_check_contact_limit": ("🚷 检查双向加人限制", "检测账号是否能正常添加联系人私聊，或已触发 PeerFlood 限制。\n\n📥 **请发送 `.session` (支持带 `.json`) 或批量 `.zip` / `.rar` 压缩包。**"),
        "opt_read_otp": ("📨 获取登录验证码", "快速读取来自官方 (777000) 的最新验证码。\n\n📥 **请发送 `.session` (支持带 `.json`) 或批量 `.zip` / `.rar` 压缩包。**"),
        "opt_check_reg": ("⏰ 查询账号注册时间", "检索该 Telegram 账号的最初注册日期。\n\n📥 **请发送 `.session` (支持带 `.json`) 或批量 `.zip` / `.rar` 压缩包。**"),
        "opt_tdata_to_ssn": ("📂 TData ➔ Session", "将电脑版 TData 格式转换为 `.session`。\n\n📥 **请发送 包含 `tdata` 的 `.zip` 或 `.rar` 压缩包。**"),
        "opt_ssn_to_tdata": ("📁 Session ➔ TData", "将 `.session` 转换为电脑版 TData 压缩包 (+ 附带原装 Session)。\n\n📥 **请发送 `.session` (支持带 `.json`) 或批量 `.zip` / `.rar` 压缩包。**"),
        "opt_clean_chats": ("🧹 清空会话、联系人、用户名与简介", "⚠️ 自动退群、退频道、删除所有聊天、清空所有联系人、注销用户名 (@username) 并清空个人简介 (Bio)。\n\n📥 **请发送 `.session` 或批量 `.zip` / `.rar` 压缩包。**"),
        "opt_kick_devices": ("🚪 踢出其他所有设备", "终止除当前 session 外的其他所有设备登录并保持本 session 存活。\n\n💡 _注意：Telegram 要求账号登录需满 24 小时方可踢出旧设备。_\n\n📥 **请发送 `.session` (支持带 `.json`) 或批量 `.zip` / `.rar` 压缩包。**"),
        "opt_logout_account": ("❌ 彻底注销/登出账号", "⚠️ **警告：** 该操作将使 Telegram 官方 Session 彻底登出失效（变成失效账号）。\n\n📥 **请发送 `.session` (支持带 `.json`) 或批量 `.zip` / `.rar` 压缩包。**"),
        "opt_check_spam": ("🛡️ 检查 SpamBot 状态", "查询 @SpamBot 查看账号是否受到限制。\n\n📥 **请发送 `.session` (支持带 `.json`) 或批量 `.zip` / `.rar` 压缩包。**"),
        "opt_reset_2fa": ("🔒 7天强重置 2FA", "忘记二级密码时触发 Telegram 官方 7 天强解除机制。\n\n📥 **请发送 `.session` 或批量 `.zip` / `.rar` 压缩包。**"),
        "opt_check_devices": ("📱 检查账号登录设备", "详细检索当前账号登录的所有活跃设备与授权信息（包含设备型号、应用版本、IP地址、国家及最后活跃时间）。\n\n📥 **请发送 `.session` (支持带 `.json`) 或批量 `.zip` / `.rar` 压缩包。**"),
        "opt_delete_passkeys": ("🗑️ 删除账号全部 Passkeys", "检测并彻底删除关联在账号上的所有 Passkeys 通行密钥（生物识别/安全密钥），保障账号绝对归属安全，防止前号主免密登录。\n\n📥 **请发送 `.session` (支持带 `.json`) 或批量 `.zip` / `.rar` 压缩包。**")
    }
}

def get_t(user_id: int, key: str) -> str:
    lang = get_user_lang(user_id)
    lang_dict = TEXTS.get(lang, TEXTS["km"])
    return lang_dict.get(key, TEXTS["en"].get(key, f"[{key}]"))

def get_user_dir(user_id: int) -> str:
    path = os.path.join(DATA_DIR, str(user_id))
    os.makedirs(path, exist_ok=True)
    return path

TOOL_DISPLAY_NAMES = {
    "opt_check_live": {
        "km": "🟢 ឆែក Live (បង្ហាញប្រទេស, 2FA & Passkey)",
        "en": "🟢 Check Live (Country, 2FA & Passkey)",
        "zh": "🟢 检查存活 (含国家, 2FA & Passkey)"
    },
    "opt_check_devices": {
        "km": "📱 ពិនិត្យឧបករណ៍ (Check Devices)",
        "en": "📱 Check Devices",
        "zh": "📱 检查登录设备 (Check Devices)"
    },
    "opt_delete_passkeys": {
        "km": "🗑️ លុប Passkeys (Delete Passkeys)",
        "en": "🗑️ Delete Passkeys",
        "zh": "🗑️ 删除 Passkeys"
    },
    "opt_check_contact_limit": {
        "km": "🚷 ឆែក Contact Limit (PeerFlood)",
        "en": "🚷 Check Contact Limit (PeerFlood)",
        "zh": "🚷 检查双向加人限制"
    },
    "opt_check_spam": {
        "km": "🛡️ ពិនិត្យ SpamBot",
        "en": "🛡️ Check SpamBot Status",
        "zh": "🛡️ 检查 SpamBot 状态"
    },
    "opt_check_reg": {
        "km": "⏰ ពិនិត្យអាយុកាលគណនី (Account Age)",
        "en": "⏰ Account Registration Age",
        "zh": "⏰ 查询账号注册时间"
    },
    "opt_kick_devices": {
        "km": "🚪 ចាកចេញពីឧបករណ៍ផ្សេង (Logout Other Devices)",
        "en": "🚪 Logout Other Devices",
        "zh": "🚪 踢出其他所有设备"
    },
    "opt_logout_account": {
        "km": "❌ Log Out គណនីទាំងស្រុង (Permanent)",
        "en": "❌ Log Out Account (Permanent)",
        "zh": "❌ 彻底注销/登出账号"
    },
    "opt_clean_chats": {
        "km": "🧹 សម្អាតសារ, Contacts, Username & Bio (Wipe All)",
        "en": "🧹 Wipe Chats, Contacts, Username & Bio",
        "zh": "🧹 清空会话、联系人、用户名与简介"
    },
    "opt_add_2fa": {
        "km": "➕ កំណត់ពាក្យសម្ងាត់ 2FA (Set 2FA)",
        "en": "➕ Set 2FA Password",
        "zh": "➕ 设置/修改 2FA 密码"
    },
    "opt_remove_2fa": {
        "km": "❌ លុបពាក្យសម្ងាត់ 2FA (Remove 2FA)",
        "en": "❌ Remove 2FA Password",
        "zh": "❌ 删除 2FA 密码"
    },
    "opt_reset_2fa": {
        "km": "🔒 ស្នើសុំ Reset 7ថ្ងៃ (7-Day 2FA Reset)",
        "en": "🔒 7-Day 2FA Reset",
        "zh": "🔒 7天强重置 2FA"
    },
    "opt_update_name": {
        "km": "✏️ ប្ដូរឈ្មោះគណនី (Change Name)",
        "en": "✏️ Change Account Name",
        "zh": "✏️ 批量修改昵称"
    },
    "opt_update_photo": {
        "km": "🖼️ ប្ដូររូប Profile (Change Photo)",
        "en": "🖼️ Change Profile Photo",
        "zh": "🖼️ 批量修改头像"
    },
    "opt_read_otp": {
        "km": "📨 អានកូដ OTP (777000)",
        "en": "📨 Get Login OTP (777000)",
        "zh": "📨 获取官方登录验证码 (777000)"
    },
    "opt_rename_zip": {
        "km": "🏷️ ប្តូរឈ្មោះ File ZIP",
        "en": "🏷️ Rename File ZIP",
        "zh": "🏷️ 重命名 ZIP 文件"
    },
    "opt_merge_files": {
        "km": "📦 បញ្ចូល File គ្នា (Merge)",
        "en": "📦 Merge Files / ZIPs",
        "zh": "📦 合并文件 / ZIP"
    }
}

ACTION_FILE_PREFIXES = {
    "opt_check_live": "Report_Check_Live",
    "opt_check_devices": "Report_Check_Devices",
    "opt_delete_passkeys": "Report_Delete_Passkeys",
    "opt_check_contact_limit": "Report_Contact_Limit",
    "opt_check_spam": "Report_Check_SpamBot",
    "opt_check_reg": "Report_Account_Age",
    "opt_kick_devices": "Report_Logout_Devices",
    "opt_logout_account": "Report_Logout_Account",
    "opt_clean_chats": "Report_Wipe_Chats",
    "opt_add_2fa": "Report_Set_2FA",
    "opt_remove_2fa": "Report_Remove_2FA",
    "opt_reset_2fa": "Report_7Day_Reset_2FA",
    "opt_update_name": "Report_Change_Name",
    "opt_update_photo": "Report_Change_Photo",
    "opt_read_otp": "Report_Read_OTP"
}

def get_tool_name(action: str, lang: str = "km") -> str:
    action_dict = TOOL_DISPLAY_NAMES.get(action, {})
    return action_dict.get(lang, action_dict.get("en", action))

# ─── Universal Session Normalizer & Metadata Engine ───

def extract_2fa_password(data: dict) -> str:
    """Extracts 2FA password from any known JSON key or nested structure."""
    if not isinstance(data, dict):
        return ""
    candidates = [
        "twoFA", "twofa", "2fa", "2FA", "two_fa", "two_factor", "twofactor",
        "password", "two_step", "two_step_password", "twoFA_password",
        "twofa_password", "cloud_password", "2fa_password", "security_password",
        "pwd", "pass", "second_password"
    ]
    for key in candidates:
        val = data.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    for k, v in data.items():
        if isinstance(v, dict):
            res = extract_2fa_password(v)
            if res:
                return res
    return ""

def robust_json_load(content: str) -> dict:
    """Parses JSON even with UTF-8 BOM, comments, single quotes, or trailing commas."""
    if not content or not content.strip():
        return {}
    content = content.lstrip('\ufeff')
    try:
        return json.loads(content)
    except Exception:
        pass
    cleaned = re.sub(r'//.*?\n|/\*.*?\*/', '', content, flags=re.S)
    cleaned = re.sub(r',\s*([}\]])', r'\1', cleaned)
    try:
        return json.loads(cleaned)
    except Exception:
        pass
    try:
        eval_data = ast.literal_eval(cleaned)
        if isinstance(eval_data, dict):
            return eval_data
    except Exception:
        pass
    return {}

def write_telethon_sqlite(db_path: str, dc_id: int, server_address: str, port: int, auth_key: bytes):
    """Creates a 100% compliant Telethon SQLite session file."""
    temp_path = f"{db_path}.tmp_{int(os.getpid())}_{int(time.time()*1000)}"
    if os.path.exists(temp_path):
        try:
            os.remove(temp_path)
        except Exception:
            pass
    conn = sqlite3.connect(temp_path)
    c = conn.cursor()
    c.execute("CREATE TABLE version (version INTEGER PRIMARY KEY);")
    c.execute("INSERT INTO version VALUES (7);")
    c.execute("""
        CREATE TABLE sessions (
            dc_id INTEGER PRIMARY KEY,
            server_address TEXT,
            port INTEGER,
            auth_key BLOB,
            takeout_id INTEGER
        );
    """)
    c.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, ?);", (dc_id, server_address, port, auth_key, None))
    c.execute("""
        CREATE TABLE entities (
            id INTEGER PRIMARY KEY,
            hash INTEGER NOT NULL,
            username TEXT,
            phone INTEGER,
            name TEXT,
            date INTEGER
        );
    """)
    c.execute("""
        CREATE TABLE sent_files (
            md5_digest BLOB,
            file_size INTEGER,
            type INTEGER,
            id INTEGER,
            hash INTEGER,
            PRIMARY KEY(md5_digest, file_size, type)
        );
    """)
    c.execute("""
        CREATE TABLE update_state (
            id INTEGER PRIMARY KEY,
            pts INTEGER,
            qts INTEGER,
            date INTEGER,
            seq INTEGER
        );
    """)
    conn.commit()
    conn.close()
    if os.path.exists(db_path):
        try:
            os.remove(db_path)
        except Exception:
            pass
    os.replace(temp_path, db_path)

def try_decode_string_session(text: str) -> Optional[Tuple[int, str, int, bytes]]:
    """Tries to decode Telethon or Pyrogram StringSession text."""
    text = text.strip().replace('"', '').replace("'", "")
    if not text or len(text) < 50:
        return None
    try:
        ts = StringSession(text)
        if ts.auth_key and ts.dc_id:
            ip, port = DEFAULT_DC_IPS.get(ts.dc_id, ("149.154.167.51", 443))
            s_addr = ts.server_address or ip
            s_port = ts.port or port
            return (ts.dc_id, s_addr, s_port, ts.auth_key.key)
    except Exception:
        pass
    try:
        padded = text + "=" * (-len(text) % 4)
        raw = base64.urlsafe_b64decode(padded)
        if len(raw) == 351:
            dc_id, test_mode, auth_key, user_id, is_bot = struct.unpack(">B?256sIH", raw)
            ip, port = DEFAULT_DC_IPS.get(dc_id, ("149.154.167.51", 443))
            return (dc_id, ip, port, auth_key)
        elif len(raw) >= 257:
            dc_id = raw[0]
            if dc_id in range(1, 6):
                auth_key = raw[1:257]
                ip, port = DEFAULT_DC_IPS.get(dc_id, ("149.154.167.51", 443))
                return (dc_id, ip, port, auth_key)
    except Exception:
        pass
    return None

def normalize_session_file(session_path: str) -> bool:
    """
    Bulletproof session normalizer:
    Guarantees that ANY session file (Telethon old/new, Pyrogram v1/v2, 4/5/6/7-column sessions,
    or StringSession) is normalized into an exact 5-column Telethon SQLite database.
    """
    if not os.path.exists(session_path) or os.path.getsize(session_path) == 0:
        return False

    try:
        with open(session_path, 'rb') as f:
            header = f.read(16)
    except Exception:
        return False

    if not header.startswith(b'SQLite format 3'):
        try:
            with open(session_path, 'r', encoding='utf-8', errors='ignore') as f:
                content = f.read().strip()
            decoded = try_decode_string_session(content)
            if decoded:
                dc_id, ip, port, auth_key = decoded
                write_telethon_sqlite(session_path, dc_id, ip, port, auth_key)
                return True
        except Exception:
            pass
        return False

    try:
        conn = sqlite3.connect(session_path, timeout=5.0)
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
        tables = [row[0] for row in cursor.fetchall()]

        found_dc_id = None
        found_auth_key = None
        found_server_address = None
        found_port = None
        needs_rebuild = False

        if "sessions" in tables:
            cursor.execute("PRAGMA table_info(sessions);")
            col_info = cursor.fetchall()
            col_names = [col[1] for col in col_info]

            # Exact Telethon schema check: ['dc_id', 'server_address', 'port', 'auth_key', 'takeout_id']
            if col_names != ['dc_id', 'server_address', 'port', 'auth_key', 'takeout_id']:
                needs_rebuild = True

            cursor.execute("SELECT * FROM sessions LIMIT 1;")
            row = cursor.fetchone()
            if row:
                if "auth_key" in col_names:
                    idx = col_names.index("auth_key")
                    if row[idx] and len(row[idx]) == 256:
                        found_auth_key = row[idx]

                if "dc_id" in col_names:
                    idx = col_names.index("dc_id")
                    if isinstance(row[idx], int) and 1 <= row[idx] <= 5:
                        found_dc_id = row[idx]

                if "server_address" in col_names:
                    idx = col_names.index("server_address")
                    if row[idx]:
                        found_server_address = str(row[idx])

                if "port" in col_names:
                    idx = col_names.index("port")
                    if isinstance(row[idx], int) and row[idx] > 0:
                        found_port = row[idx]

                if not found_auth_key:
                    for item in row:
                        if isinstance(item, bytes) and len(item) == 256:
                            found_auth_key = item
                            break

                if not found_dc_id:
                    for item in row:
                        if isinstance(item, int) and 1 <= item <= 5:
                            found_dc_id = item
                            break
        else:
            needs_rebuild = True
            for tbl in tables:
                try:
                    cursor.execute(f"SELECT * FROM {tbl} LIMIT 10;")
                    rows = cursor.fetchall()
                    for r in rows:
                        for item in r:
                            if isinstance(item, bytes) and len(item) == 256:
                                found_auth_key = item
                                break
                        if found_auth_key:
                            for item in r:
                                if isinstance(item, int) and 1 <= item <= 5:
                                    found_dc_id = item
                                    break
                            break
                    if found_auth_key:
                        break
                except Exception:
                    pass

        conn.close()

        if found_auth_key:
            dc = found_dc_id if found_dc_id else 2
            ip, port = DEFAULT_DC_IPS.get(dc, ("149.154.167.51", 443))
            is_bad_ip = not found_server_address or ":" in str(found_server_address) or str(found_server_address).startswith("127.") or str(found_server_address) == "0.0.0.0"
            s_addr = ip if is_bad_ip else found_server_address
            s_port = port if is_bad_ip else (found_port or port)

            if is_bad_ip and "sessions" in tables:
                try:
                    conn = sqlite3.connect(session_path, timeout=5.0)
                    c = conn.cursor()
                    c.execute("UPDATE sessions SET server_address = ?, port = ? WHERE dc_id = ?;", (s_addr, s_port, dc))
                    conn.commit()
                    conn.close()
                except Exception:
                    pass

            if needs_rebuild or "version" not in tables:
                write_telethon_sqlite(session_path, dc, s_addr, s_port, found_auth_key)
                return True
            return True

        return False
    except Exception:
        return False

# ─── Matching .session + .json Pairing Engine ───

def find_paired_json(session_path: str) -> Optional[str]:
    directory = os.path.dirname(session_path)
    base_name = os.path.splitext(os.path.basename(session_path))[0]
    direct_json = os.path.join(directory, f"{base_name}.json")
    if os.path.exists(direct_json):
        return direct_json

    try:
        for f in os.listdir(directory):
            if f.lower() == f"{base_name.lower()}.json":
                return os.path.join(directory, f)
    except Exception:
        pass
    return None

def read_session_json(session_path: str) -> Tuple[Dict[str, Any], Optional[str]]:
    json_path = find_paired_json(session_path)
    data: Dict[str, Any] = {}
    if json_path and os.path.exists(json_path):
        try:
            with open(json_path, "r", encoding="utf-8-sig", errors="ignore") as jf:
                data = robust_json_load(jf.read())
        except Exception:
            pass
    return data, json_path

def get_client(session_path: str):
    safe_path = os.path.abspath(str(session_path))
    normalize_session_file(safe_path)
    json_meta, _ = read_session_json(safe_path)

    raw_id = json_meta.get("app_id") or json_meta.get("api_id") or json_meta.get("appId") or json_meta.get("apiId")
    raw_hash = json_meta.get("app_hash") or json_meta.get("api_hash") or json_meta.get("appHash") or json_meta.get("apiHash")

    a_id = None
    if raw_id is not None:
        try:
            val = int(raw_id)
            if val > 0:
                a_id = val
        except Exception:
            pass

    a_hash = None
    if raw_hash is not None:
        val_h = str(raw_hash).strip()
        if len(val_h) == 32:
            a_hash = val_h

    # If either is missing or invalid, use active configured pair (or device-matched default fallback)
    if not a_id or not a_hash:
        def_id, def_hash = get_api_credentials(json_meta)
        a_id = a_id or def_id
        a_hash = a_hash or def_hash

    device = str(json_meta.get("device") or json_meta.get("device_model") or json_meta.get("model") or "Desktop PC")
    app_ver = str(json_meta.get("app_version") or json_meta.get("version") or json_meta.get("app_ver") or "5.5.0 x64")
    sys_ver = str(json_meta.get("system_version") or json_meta.get("sys_version") or json_meta.get("os") or "Windows 11 x64")
    lang_code = str(json_meta.get("lang_code") or "en")
    system_lang_code = str(json_meta.get("system_lang_code") or "en-US")

    return TelegramClient(
        session=safe_path,
        api_id=a_id,
        api_hash=a_hash,
        device_model=device,
        app_version=app_ver,
        system_version=sys_ver,
        lang_code=lang_code,
        system_lang_code=system_lang_code,
        connection_retries=5,
        retry_delay=1,
        auto_reconnect=True,
        timeout=CONNECT_TIMEOUT
    )

async def safe_disconnect(client):
    """Safely disconnects client and releases SQLite session lock on Windows."""
    if not client:
        return
    try:
        await asyncio.wait_for(client.disconnect(), timeout=2.5)
    except Exception:
        pass
    try:
        if hasattr(client, "session") and hasattr(client.session, "close"):
            client.session.close()
    except Exception:
        pass

def reset_session_dc_ip(session_path: str) -> bool:
    """Forces session's server_address and port to known working DEFAULT_DC_IPS."""
    try:
        conn = sqlite3.connect(session_path, timeout=5.0)
        c = conn.cursor()
        c.execute("SELECT dc_id FROM sessions LIMIT 1;")
        row = c.fetchone()
        if row and row[0]:
            dc_id = row[0]
            if dc_id in DEFAULT_DC_IPS:
                def_ip, def_port = DEFAULT_DC_IPS[dc_id]
                c.execute("UPDATE sessions SET server_address = ?, port = ? WHERE dc_id = ?;", (def_ip, def_port, dc_id))
                conn.commit()
        conn.close()
        return True
    except Exception:
        return False

async def connect_client_with_fallback(client, session_path: str, timeout: float = CONNECT_TIMEOUT):
    """
    Connects client with automatic fallback to active API credentials
    and resilient retry + DC IP repair on transient timeouts/network stalls.
    """
    last_err = None
    for attempt in range(2):
        try:
            await asyncio.wait_for(client.connect(), timeout=timeout)
            return client
        except (ApiIdInvalidError, ApiIdPublishedFloodError):
            await safe_disconnect(client)
            json_meta, _ = read_session_json(session_path)
            fallback_id, fallback_hash = get_api_credentials(json_meta)
            client = TelegramClient(
                session_path,
                fallback_id,
                fallback_hash,
                device_model=str(json_meta.get("device_model") or json_meta.get("device") or "Desktop PC"),
                app_version=str(json_meta.get("app_version") or "5.5.0 x64"),
                system_version=str(json_meta.get("system_version") or "Windows 11 x64"),
                connection_retries=3,
                retry_delay=1,
                auto_reconnect=True,
                timeout=timeout
            )
            try:
                await asyncio.wait_for(client.connect(), timeout=timeout)
                return client
            except (asyncio.TimeoutError, TimeoutError, OSError, ConnectionError) as net_err:
                last_err = net_err
                if attempt == 0:
                    await safe_disconnect(client)
                    reset_session_dc_ip(session_path)
                    await asyncio.sleep(0.8)
                    client = get_client(session_path)
                    continue
                raise last_err
        except (asyncio.TimeoutError, TimeoutError, OSError, ConnectionError) as net_err:
            last_err = net_err
            if attempt == 0:
                await safe_disconnect(client)
                reset_session_dc_ip(session_path)
                await asyncio.sleep(0.8)
                client = get_client(session_path)
                continue
            raise last_err
        except Exception as e:
            last_err = e
            raise last_err

    if last_err:
        raise last_err
    return client

# ─── MTProto Passkey Extensions (WebAuthn / Passkeys) ───

class Passkey(TLObject):
    CONSTRUCTOR_ID = 0x98613ebf
    SUBCLASS_OF_ID = 0x86b03eb2

    def __init__(self, id: str, name: str, date: int, software_emoji_id=None, last_usage_date=None):
        self.id = id
        self.name = name
        self.date = date
        self.software_emoji_id = software_emoji_id
        self.last_usage_date = last_usage_date

    def to_dict(self):
        return {
            '_': 'Passkey',
            'id': self.id,
            'name': self.name,
            'date': self.date,
            'software_emoji_id': self.software_emoji_id,
            'last_usage_date': self.last_usage_date
        }

    @classmethod
    def from_reader(cls, reader):
        flags = reader.read_int()
        _id = reader.tgread_string()
        _name = reader.tgread_string()
        _date = reader.read_int()
        _software_emoji_id = reader.read_long() if (flags & 1) else None
        _last_usage_date = reader.read_int() if (flags & 2) else None
        return cls(id=_id, name=_name, date=_date, software_emoji_id=_software_emoji_id, last_usage_date=_last_usage_date)

class AccountPasskeys(TLObject):
    CONSTRUCTOR_ID = 0xf8e0aa1c
    SUBCLASS_OF_ID = 0xf8e0aa1c

    def __init__(self, passkeys=None):
        self.passkeys = passkeys or []

    def to_dict(self):
        return {
            '_': 'account.Passkeys',
            'passkeys': [p.to_dict() if isinstance(p, TLObject) else p for p in self.passkeys]
        }

    @classmethod
    def from_reader(cls, reader):
        reader.read_int() # vector constructor
        count = reader.read_int()
        _passkeys = []
        for _ in range(count):
            _passkeys.append(reader.tgread_object())
        return cls(passkeys=_passkeys)

class GetPasskeysRequest(TLRequest):
    CONSTRUCTOR_ID = 0xea1f0c52
    SUBCLASS_OF_ID = 0xf8e0aa1c

    def to_dict(self):
        return {'_': 'account.GetPasskeysRequest'}

    def _bytes(self):
        return struct.pack('<I', self.CONSTRUCTOR_ID)

    @classmethod
    def from_reader(cls, reader):
        return cls()

    def read_result(self, reader):
        return reader.tgread_object()

class DeletePasskeyRequest(TLRequest):
    CONSTRUCTOR_ID = 0xf5b5563f
    SUBCLASS_OF_ID = 0xf5b5563f

    def __init__(self, id: str):
        self.id = id

    def to_dict(self):
        return {'_': 'account.DeletePasskeyRequest', 'id': self.id}

    def _bytes(self):
        return b''.join((
            struct.pack('<I', self.CONSTRUCTOR_ID),
            self.serialize_bytes(self.id)
        ))

    @classmethod
    def from_reader(cls, reader):
        _id = reader.tgread_string()
        return cls(id=_id)

    def read_result(self, reader):
        return reader.tgread_object()

# Register into Telethon's global tlobjects map
try:
    tlobjects[Passkey.CONSTRUCTOR_ID] = Passkey
    tlobjects[AccountPasskeys.CONSTRUCTOR_ID] = AccountPasskeys
except Exception:
    pass

async def fetch_account_passkeys(client) -> List[Passkey]:
    """Retrieves all registered passkeys on the account, if supported."""
    try:
        res = await asyncio.wait_for(client(GetPasskeysRequest()), timeout=8.0)
        if isinstance(res, AccountPasskeys):
            return res.passkeys or []
        elif hasattr(res, 'passkeys'):
            return res.passkeys or []
        return []
    except Exception:
        return []

def is_admin_or_owner(entity) -> bool:
    """
    Checks if the account is Owner (creator) or Administrator in the group/channel.
    Returns True if:
    - entity.creator is True (Owner/Creator)
    - entity.admin_rights is not None (Admin rights assigned)
    - entity.admin is True
    """
    if not entity:
        return False
    if getattr(entity, 'creator', False) is True:
        return True
    admin_rights = getattr(entity, 'admin_rights', None)
    if admin_rights is not None:
        if isinstance(admin_rights, types.ChatAdminRights):
            return True
        elif bool(admin_rights):
            return True
    if getattr(entity, 'admin', False) is True:
        return True
    return False

async def fetch_account_groups(client) -> list:
    """
    Robust group extractor that fetches ALL groups and megagroups across the entire account,
    strictly EXCLUDING any groups or channels where the account is Owner or Admin,
    as well as read-only broadcast channels.
    """
    targets = []
    seen_ids = set()

    # 1. Pre-sync DC & get_me
    try:
        await asyncio.wait_for(client.get_me(), timeout=5.0)
    except Exception:
        pass

    # 2. Complete dialog traversal across all folders
    try:
        async for dialog in client.iter_dialogs(limit=None):
            if dialog.id in seen_ids:
                continue
            entity = dialog.entity
            if not entity:
                continue
            # Exclude if account is Owner or Admin
            if is_admin_or_owner(entity):
                continue
            # Exclude if left or deactivated
            if getattr(entity, 'left', False) or getattr(entity, 'deactivated', False):
                continue
            # Exclude pure broadcast channels (only admins can post)
            if getattr(entity, 'broadcast', False) and not getattr(entity, 'megagroup', False):
                continue
            # Include valid groups (basic groups, supergroups / megagroups)
            if dialog.is_group or getattr(entity, 'megagroup', False) or isinstance(entity, (types.Chat, types.ChatForbidden)):
                targets.append(entity)
                seen_ids.add(dialog.id)
    except Exception:
        pass

    # 3. Fallback: Paginated GetDialogsRequest if iter_dialogs stopped early
    if len(targets) < 5:
        offset_date = None
        offset_id = 0
        offset_peer = types.InputPeerEmpty()
        for page in range(15):
            try:
                res = await asyncio.wait_for(
                    client(functions.messages.GetDialogsRequest(
                        offset_date=offset_date,
                        offset_id=offset_id,
                        offset_peer=offset_peer,
                        limit=30,
                        hash=0
                    )),
                    timeout=6.0
                )
                if not res or not hasattr(res, 'chats'):
                    break
                for chat in res.chats:
                    if chat.id not in seen_ids:
                        if isinstance(chat, (types.Chat, types.Channel)):
                            if getattr(chat, 'left', False) or getattr(chat, 'deactivated', False):
                                continue
                            if is_admin_or_owner(chat):
                                continue
                            if getattr(chat, 'broadcast', False) and not getattr(chat, 'megagroup', False):
                                continue
                            targets.append(chat)
                            seen_ids.add(chat.id)
                if not res.dialogs or len(res.dialogs) < 30:
                    break
                last_d = res.dialogs[-1]
                offset_id = last_d.top_message
                for m in res.messages:
                    if m.id == offset_id:
                        offset_date = m.date
                        break
                try:
                    offset_peer = await client.get_input_entity(last_d.peer)
                except Exception:
                    offset_peer = types.InputPeerEmpty()
            except Exception:
                break

    return targets

def format_error(e: Exception) -> str:
    err_str = str(e).upper()
    if isinstance(e, SessionPasswordNeededError) or "SESSION_PASSWORD_NEEDED" in err_str:
        return "🔐 2FA Required"
    elif isinstance(e, (ApiIdInvalidError, ApiIdPublishedFloodError)) or "API_ID_INVALID" in err_str:
        return "🔴 API ID / Hash Invalid"
    elif isinstance(e, (UserDeactivatedBanError, UserDeactivatedError)) or "USER_DEACTIVATED" in err_str:
        return "🔴 Account Banned (Die)"
    elif isinstance(e, (PhoneNumberBannedError, PhoneNumberInvalidError)) or "PHONE_NUMBER_BANNED" in err_str:
        return "🔴 Phone Banned (Die)"
    elif isinstance(e, (AuthKeyUnregisteredError, AuthKeyDuplicatedError)) or "AUTH_KEY_UNREGISTERED" in err_str or "AUTH_KEY_DUPLICATED" in err_str or "SESSION_REVOKED" in err_str:
        return "🔴 Session Revoked (Die)"
    elif isinstance(e, PeerFloodError) or "PEER_FLOOD" in err_str:
        return "🚷 PeerFlood Limit"
    elif isinstance(e, FloodWaitError):
        return f"⏳ FloodWait {e.seconds}s"
    elif "FRESH_RESET_AUTHORISATION_FORBIDDEN" in err_str or "FRESH_RESET" in err_str:
        return "⏳ Needs 24h wait to kick"
    elif "REQUEST WAS UNSUCCESSFUL" in err_str or "UNSUCCESSFUL" in err_str:
        return "⚠️ Telegram Server Busy / Timeout"
    elif "CHAT_FORWARDS_RESTRICTED" in err_str or "FORWARDS_RESTRICTED" in err_str:
        return "🚫 Channel Restricts Forwarding"
    elif "CHANNEL_PRIVATE" in err_str or "CHAT_ADMIN_REQUIRED" in err_str:
        return "🔒 Private Chat / No Permission"
    elif "USER_BANNED_IN_CHANNEL" in err_str or "CHAT_WRITE_FORBIDDEN" in err_str:
        return "🚫 Write Forbidden in Group"
    elif "COULD NOT FIND THE INPUT ENTITY" in err_str or "CANNOT FIND ANY ENTITY" in err_str:
        return "⚠️ Entity Not Found"
    elif isinstance(e, PhoneCodeInvalidError):
        return "❌ Code Invalid"
    elif isinstance(e, PhoneCodeExpiredError):
        return "❌ Code Expired"
    elif isinstance(e, PasswordHashInvalidError):
        return "❌ Incorrect 2FA"
    elif isinstance(e, sqlite3.DatabaseError) or "database" in err_str or "corrupt" in err_str or "locked" in err_str:
        return "🔴 Corrupt / Locked DB (Die)"
    elif isinstance(e, (asyncio.TimeoutError, TimeoutError)) or "TIMEOUT" in err_str or "TIMED OUT" in err_str or "TIMED_OUT" in err_str:
        return "⚠️ Timeout"
    elif isinstance(e, (ConnectionError, OSError)):
        return "⚠️ Connection Err"
    return f"{str(e)[:30]}"

def render_progress_bar(current: int, total: int, length: int = 10) -> str:
    if total == 0:
        return f"[{'□' * length}] 0% (0/0)"
    filled = int(length * current / total)
    pct = int((current / total) * 100)
    return f"[{'■' * filled}{'□' * (length - filled)}] {pct}% ({current}/{total})"

def sanitize_filename(name: str) -> str:
    """Sanitizes user input into a safe file name."""
    clean = re.sub(r'[\\/*?:"<>|]', "", name).strip()
    clean = clean.replace("\n", " ").replace("\r", " ").strip()
    return clean or f"file_{int(time.time())}"

def get_merge_staging_counts(merge_dir: str) -> Tuple[int, int]:
    """Returns (count_sessions, count_jsons) inside merge_staging directory."""
    if not os.path.exists(merge_dir):
        return 0, 0
    sessions = 0
    jsons = 0
    for root, _, files in os.walk(merge_dir):
        for f in files:
            fl = f.lower()
            if fl.endswith(".session") and os.path.getsize(os.path.join(root, f)) > 0:
                sessions += 1
            elif fl.endswith(".json"):
                jsons += 1
    return sessions, jsons

def import_into_merge_staging(source_paths: List[str], merge_dir: str) -> Tuple[int, int]:
    """
    Extracts archives or copies session/json files into merge_dir.
    Handles filename collisions by appending unique suffixes and keeps paired JSONs aligned.
    Returns (sessions_added, jsons_added).
    """
    os.makedirs(merge_dir, exist_ok=True)
    existing_files = {f.lower() for f in os.listdir(merge_dir) if not f.startswith("_temp_")}

    parent_dir = os.path.dirname(os.path.abspath(merge_dir))
    temp_extract = os.path.join(parent_dir, f"_temp_merge_{int(time.time()*1000)}")
    os.makedirs(temp_extract, exist_ok=True)

    try:
        for idx, sp in enumerate(source_paths):
            if not os.path.exists(sp):
                continue
            ext = os.path.splitext(sp)[1].lower()
            arch_dir = os.path.join(temp_extract, f"src_{idx}")
            os.makedirs(arch_dir, exist_ok=True)
            if ext in [".zip", ".rar"]:
                extract_archive_sync(sp, arch_dir)
            elif ext in [".session", ".json"]:
                shutil.copy2(sp, os.path.join(arch_dir, os.path.basename(sp)))

        # Walk temp_extract folder by folder so paired json & session stay aligned
        for root, _, files in os.walk(temp_extract):
            sessions_in_folder = [f for f in files if f.lower().endswith(".session") and os.path.getsize(os.path.join(root, f)) > 0]
            jsons_in_folder = [f for f in files if f.lower().endswith(".json")]

            used_jsons = set()
            for s_file in sessions_in_folder:
                s_base, s_ext = os.path.splitext(s_file)
                src_session = os.path.join(root, s_file)

                # Check if there is a matching json in the same folder
                matching_json_name = None
                for j_file in jsons_in_folder:
                    j_base, _ = os.path.splitext(j_file)
                    if j_base.lower() == s_base.lower():
                        matching_json_name = j_file
                        used_jsons.add(j_file.lower())
                        break

                dest_base = s_base
                dest_s_name = f"{dest_base}{s_ext}"
                counter = 1
                while dest_s_name.lower() in existing_files:
                    dest_base = f"{s_base}_{counter}"
                    dest_s_name = f"{dest_base}{s_ext}"
                    counter += 1

                shutil.copy2(src_session, os.path.join(merge_dir, dest_s_name))
                existing_files.add(dest_s_name.lower())

                if matching_json_name:
                    src_json = os.path.join(root, matching_json_name)
                    dest_j_name = f"{dest_base}.json"
                    shutil.copy2(src_json, os.path.join(merge_dir, dest_j_name))
                    existing_files.add(dest_j_name.lower())

            # Copy remaining orphaned jsons
            for j_file in jsons_in_folder:
                if j_file.lower() not in used_jsons:
                    j_base, j_ext = os.path.splitext(j_file)
                    dest_j_name = j_file
                    counter = 1
                    while dest_j_name.lower() in existing_files:
                        dest_j_name = f"{j_base}_{counter}{j_ext}"
                        counter += 1
                    shutil.copy2(os.path.join(root, j_file), os.path.join(merge_dir, dest_j_name))
                    existing_files.add(dest_j_name.lower())
    finally:
        shutil.rmtree(temp_extract, ignore_errors=True)

    return get_merge_staging_counts(merge_dir)

def render_merge_card(user_id: int, ssn_count: int, json_count: int) -> Tuple[str, list]:
    lang = user_lang.get(user_id, "km")
    card_text = {
        "km": (
            "📦 **ស្ថានភាពបញ្ចូល File (Merge Files Status)**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📁 **ឯកសារដែលបានប្រមូលសរុប (Collected So Far):**\n"
            f"• 👥 ចំនួន Session: `{ssn_count}` គណនី\n"
            f"• 📋 ចំនួន JSON: `{json_count}` ឯកសារ\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "👉 **តើអ្នកចង់បន្ថែម File ទៀត ឬចង់ច្របាច់បញ្ចូលគ្នាឥឡូវនេះ?**"
        ),
        "en": (
            "📦 **Merge Files Staging Status**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📁 **Collected So Far:**\n"
            f"• 👥 Total Sessions: `{ssn_count}` accounts\n"
            f"• 📋 Total JSONs: `{json_count}` files\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "👉 **Do you want to add more files or merge now?**"
        ),
        "zh": (
            "📦 **文件合并暂存状态 (Merge Status)**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📁 **当前已收集文件总计：**\n"
            f"• 👥 Session 账号数：`{ssn_count}` 个\n"
            f"• 📋 JSON 属性文件：`{json_count}` 个\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "👉 **您是要继续添加更多文件，还是立即合并？**"
        )
    }.get(lang, "Merge staging status")

    btns = [
        [
            Button.inline(get_t(user_id, "btn_merge_add_more"), b"merge_add_more"),
            Button.inline(get_t(user_id, "btn_merge_now"), b"merge_execute_now")
        ],
        [
            Button.inline(get_t(user_id, "btn_cancel"), b"merge_cancel")
        ]
    ]
    return card_text, btns

# ─── Navigation Menus & Keyboards (All Tools Directly on Main Menu - No Reset Button) ───

def main_dashboard(user_id: int):
    """Clean All-Tools Main Dashboard (All features directly visible)"""
    dashboard = [
        [
            Button.inline(get_t(user_id, "btn_create_session"), b"opt_create_session"),
            Button.inline(get_t(user_id, "btn_recreate_old_to_new"), b"opt_recreate_old_to_new")
        ],
        [
            Button.inline(get_t(user_id, "btn_forward_msg"), b"opt_forward_msg"),
            Button.inline(get_t(user_id, "btn_check_live"), b"opt_check_live")
        ],
        [
            Button.inline(get_t(user_id, "btn_check_contact_limit"), b"opt_check_contact_limit"),
            Button.inline(get_t(user_id, "btn_check_spam"), b"opt_check_spam")
        ],
        [
            Button.inline(get_t(user_id, "btn_tdata_to_ssn"), b"opt_tdata_to_ssn"),
            Button.inline(get_t(user_id, "btn_ssn_to_tdata"), b"opt_ssn_to_tdata")
        ],
        [
            Button.inline(get_t(user_id, "btn_read_otp"), b"opt_read_otp"),
            Button.inline(get_t(user_id, "btn_check_reg"), b"opt_check_reg")
        ],
        [
            Button.inline(get_t(user_id, "btn_check_devices"), b"opt_check_devices"),
            Button.inline(get_t(user_id, "btn_kick_devices"), b"opt_kick_devices")
        ],
        [
            Button.inline(get_t(user_id, "btn_delete_passkeys"), b"opt_delete_passkeys"),
            Button.inline(get_t(user_id, "btn_reset_2fa"), b"opt_reset_2fa")
        ],
        [
            Button.inline(get_t(user_id, "btn_clean_chats"), b"opt_clean_chats"),
            Button.inline(get_t(user_id, "btn_logout_account"), b"opt_logout_account")
        ],
        [
            Button.inline(get_t(user_id, "btn_add_2fa"), b"opt_add_2fa"),
            Button.inline(get_t(user_id, "btn_remove_2fa"), b"opt_remove_2fa")
        ],
        [
            Button.inline(get_t(user_id, "btn_update_name"), b"opt_update_name"),
            Button.inline(get_t(user_id, "btn_update_photo"), b"opt_update_photo")
        ],
        [
            Button.inline(get_t(user_id, "btn_rename_zip"), b"opt_rename_zip"),
            Button.inline(get_t(user_id, "btn_merge_files"), b"opt_merge_files")
        ],
        [
            Button.inline(get_t(user_id, "btn_guide"), b"opt_help_guide"),
            Button.inline(get_t(user_id, "btn_lang"), b"opt_choose_lang")
        ],
        [
            Button.inline(get_t(user_id, "btn_user_device_settings"), b"opt_user_device")
        ]
    ]
    if is_admin(user_id):
        dashboard.append([Button.inline(get_t(user_id, "btn_admin_panel"), b"adm_panel")])
    return dashboard

def language_menu(is_new_user: bool = False):
    btns = [
        [
            Button.inline("🇰🇭 ភាសាខ្មែរ (Khmer)", b"set_lang_km"),
            Button.inline("🇬🇧 English", b"set_lang_en")
        ],
        [Button.inline("🇨🇳 中文 (Chinese)", b"set_lang_zh")]
    ]
    if not is_new_user:
        btns.append([Button.inline("◀️ Back", b"opt_back_home")])
    return btns

def session_created_menu(user_id: int):
    return [
        [
            Button.inline(get_t(user_id, "btn_add_another"), b"opt_create_session"),
            Button.inline(get_t(user_id, "btn_export_zip"), b"opt_zip_created")
        ],
        [Button.inline(get_t(user_id, "btn_back_home"), b"opt_back_home")]
    ]

async def send_session_result_bundle(user_id: int, session_path: str, json_path: Optional[str], caption: str, buttons: list):
    """
    Sends the generated .session and paired .json files bundled cleanly as a single grouped album (media group),
    with the stylish VIP card caption, followed immediately by the inline action buttons.
    """
    files_to_send = []
    if session_path and os.path.exists(session_path):
        files_to_send.append(session_path)
    if json_path and os.path.exists(json_path):
        files_to_send.append(json_path)

    if not files_to_send:
        return

    if len(files_to_send) > 1:
        # Send grouped album (both files bundled in 1 message bubble)
        await bot.send_file(
            user_id,
            files_to_send,
            caption=[caption, ""]
        )
    else:
        await bot.send_file(
            user_id,
            files_to_send[0],
            caption=caption
        )

    # Follow up with action buttons message
    action_prompt = {
        "km": "👇 **សូមជ្រើសរើសជម្រើសបន្ទាប់៖**",
        "en": "👇 **Select your next action below:**",
        "zh": "👇 **请选择接下来的操作：**"
    }.get(user_lang.get(user_id, "km"), "👇 **Select an option below:**")

    await bot.send_message(user_id, action_prompt, buttons=buttons)

def render_recreate_session_menu(user_id: int):
    saved_otp = get_otp_sessions(user_id)
    text = (
        f"🔄 **{get_t(user_id, 'recreate_hub_title')}**\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• {get_t(user_id, 'recreate_hub_desc')}\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    )
    btns = [
        [Button.inline(get_t(user_id, "btn_recreate_old_to_new"), b"opt_recreate_old_to_new")],
        [Button.inline(get_t(user_id, "btn_recreate_by_phone"), b"opt_create_session")],
        [
            Button.inline(get_t(user_id, "btn_tdata_to_ssn"), b"opt_tdata_to_ssn"),
            Button.inline(get_t(user_id, "btn_ssn_to_tdata"), b"opt_ssn_to_tdata")
        ],
        [Button.inline(get_t(user_id, "btn_read_otp"), b"opt_read_otp")]
    ]
    if saved_otp:
        btns.append([Button.inline(get_t(user_id, "btn_view_existing_otp").format(count=len(saved_otp)), b"opt_view_saved_otp")])
    btns.append([Button.inline(get_t(user_id, "btn_back_home"), b"opt_back_home")])
    return text, btns

def render_recreate_prompt(user_id: int) -> Tuple[str, list]:
    cur_lang = user_lang.get(user_id, "km")
    lang_map = INSTRUCTIONS_MAP.get(cur_lang, INSTRUCTIONS_MAP["km"])
    title, msg = lang_map.get("opt_recreate_old_to_new", ("Recreate Session", ""))

    dev_prof = get_device_profile(user_id)
    dev_name = dev_prof.get("name", "Desktop PC")
    
    device_info = (
        f"\n\n📱 **Emulated Device Profile:**\n"
        f"👉 `{dev_name}`\n"
        f"• Model: `{dev_prof.get('device_model', '-')}` | OS: `{dev_prof.get('system_version', '-')}`\n"
    )

    full_text = f"🛠️ **{title}**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n{msg}{device_info}"
    btns = [
        [Button.inline(get_t(user_id, "btn_change_device"), b"usr_dev_menu_recreate")],
        [Button.inline(get_t(user_id, "btn_back_category"), b"opt_back_home")]
    ]
    return full_text, btns

def render_create_session_prompt(user_id: int) -> Tuple[str, list]:
    dev_prof = get_device_profile(user_id)
    dev_name = dev_prof.get("name", "Desktop PC")
    
    device_info = (
        f"\n\n📱 **Emulated Device Profile:**\n"
        f"👉 `{dev_name}`\n"
        f"• Model: `{dev_prof.get('device_model', '-')}` | OS: `{dev_prof.get('system_version', '-')}`\n"
    )
    
    title = get_t(user_id, "send_phone_prompt")
    full_text = f"{title}{device_info}"
    btns = [
        [Button.inline(get_t(user_id, "btn_change_device"), b"usr_dev_menu_create")],
        [Button.inline(get_t(user_id, "btn_back_category"), b"opt_back_home")]
    ]
    return full_text, btns

async def resume_pending_recreation(user_id: int, event):
    pending = user_recreate_pending.pop(user_id, None)
    if not pending:
        await event.respond("⚠️ **Recreation session expired. Please upload file again.**", buttons=main_dashboard(user_id))
        user_state.pop(user_id, None)
        return

    session_files = pending.get("session_files")
    if not session_files:
        if pending.get("file_path"):
            session_files = [pending["file_path"]]
        else:
            session_files = []

    valid_files = [f for f in session_files if os.path.exists(f)]
    if not valid_files:
        await event.respond("⚠️ **Recreation session expired. Please upload file again.**", buttons=main_dashboard(user_id))
        user_state.pop(user_id, None)
        return

    user_dir = get_user_dir(user_id)
    out_dir = pending.get("out_dir") or os.path.join(user_dir, f"recreated_out_{int(time.time()*1000)}")
    os.makedirs(out_dir, exist_ok=True)
    batch_dir = pending.get("batch_dir")

    status_msg = await bot.send_message(user_id, f"⚡ **Recreating New Sessions ({len(valid_files)} accounts)...**\n{render_progress_bar(0, len(valid_files))}")
    editor = ThrottledMessageEditor(status_msg)
    busy_users.add(user_id)

    total = len(valid_files)
    completed = 0
    success_count = 0
    fail_count = 0
    logs = []
    recreated_files = []
    single_info = None
    start_time = time.time()

    try:
        for idx, f_path in enumerate(valid_files):
            s_name = os.path.basename(f_path)
            try:
                ok, new_s_path, err_msg, u_info = await recreate_single_session(f_path, out_dir, user_id)
                if not ok and (err_msg == "NEED_OLD_2FA" or (u_info and u_info.get("need_2fa_retry"))):
                    user_recreate_pending[user_id] = {
                        "session_files": valid_files[idx:],
                        "file_path": f_path,
                        "out_dir": out_dir,
                        "batch_dir": batch_dir,
                        "status_msg_id": status_msg.id,
                        "s_name": s_name
                    }
                    user_state[user_id] = {
                        "action": "opt_recreate_old_to_new",
                        "stage": "awaiting_interactive_old_2fa",
                        "payload": {}
                    }
                    busy_users.discard(user_id)
                    if u_info and u_info.get("need_2fa_retry"):
                        prompt = get_t(user_id, "interactive_2fa_wrong_retry").format(filename=s_name)
                    else:
                        prompt = get_t(user_id, "interactive_2fa_need_old").format(filename=s_name)
                    await editor.edit(prompt, buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_recreate_old_to_new")]], force=True)
                    return

                if ok and new_s_path and os.path.exists(new_s_path):
                    success_count += 1
                    recreated_files.append(new_s_path)
                    single_info = u_info
                    logs.append(f"• `{s_name}` ➔ `{u_info.get('filename')}` ✅ Recreated (New Owner)")
                else:
                    fail_count += 1
                    display_err = "2FA Incorrect ❌" if (u_info and u_info.get("need_2fa_retry")) else ("2FA Required 🔐" if err_msg == "NEED_OLD_2FA" else (err_msg or 'Failed'))
                    logs.append(f"• `{s_name}` ❌ {display_err} (Old session safe)")
            except Exception as ex:
                fail_count += 1
                logs.append(f"• `{s_name}` ❌ {format_error(ex)}")

            completed += 1
            await editor.edit(f"⚡ **Recreating New Sessions ({completed}/{total})...**\n{render_progress_bar(completed, total)}")

        elapsed = round(time.time() - start_time, 2)

        if total == 1 and success_count == 1 and single_info:
            try:
                await status_msg.delete()
            except Exception:
                pass
            new_file = recreated_files[0]
            json_file = single_info.get("json_path") or new_file.replace(".session", ".json")
            cap = get_t(user_id, "recreate_success_single").format(
                name=single_info.get("name", "Telegram User"),
                phone=single_info.get("phone", "-"),
                id=single_info.get("id", "-"),
                twofa=single_info.get("twofa", "None"),
                device=single_info.get("device", "Desktop PC"),
                session_file=os.path.basename(new_file),
                json_file=os.path.basename(json_file) if json_file else f"{single_info.get('phone', '-')}.json"
            )
            action_btns = [
                [
                    Button.inline(get_t(user_id, "btn_recreate_old_to_new"), b"opt_recreate_old_to_new"),
                    Button.inline(get_t(user_id, "btn_recreate_more"), b"opt_create_session")
                ],
                [Button.inline(get_t(user_id, "btn_back_home"), b"opt_back_home")]
            ]
            await send_session_result_bundle(user_id, new_file, json_file, cap, action_btns)
            return

        if success_count > 0:
            out_zip = os.path.join(user_dir, f"Recreated_New_Sessions_{int(time.time())}.zip")
            with zipfile.ZipFile(out_zip, 'w', zipfile.ZIP_DEFLATED) as z_out:
                for root, _, fs in os.walk(out_dir):
                    for f in fs:
                        full_f = os.path.join(root, f)
                        z_out.write(full_f, arcname=f)

            try:
                await status_msg.delete()
            except Exception:
                pass
            report_cap = get_t(user_id, "recreate_success_zip").format(
                success=success_count,
                total=total,
                failed=fail_count,
                elapsed=elapsed
            )
            action_btns = [
                [
                    Button.inline(get_t(user_id, "btn_recreate_old_to_new"), b"opt_recreate_old_to_new"),
                    Button.inline(get_t(user_id, "btn_recreate_more"), b"opt_create_session")
                ],
                [Button.inline(get_t(user_id, "btn_back_home"), b"opt_back_home")]
            ]
            await bot.send_file(user_id, out_zip, caption=report_cap, buttons=action_btns)
            return
        else:
            fail_report = (
                "❌ **Recreate New Sessions Failed**\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"• Total Processed: `{total}`\n"
                f"• Failed / Expired: `{fail_count}`\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "🛡️ **Note:** All old sessions remain 100% safe & NOT logged out.\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "📋 **Error Log:**\n"
                + "\n".join(logs[-15:])
            )
            action_btns = [
                [Button.inline(get_t(user_id, "btn_recreate_old_to_new"), b"opt_recreate_old_to_new")],
                [Button.inline(get_t(user_id, "btn_back_home"), b"opt_back_home")]
            ]
            await editor.edit(fail_report, buttons=action_btns, force=True)
            return

    except Exception as ex:
        await editor.edit(f"❌ **Error:** {format_error(ex)}", buttons=main_dashboard(user_id), force=True)
    finally:
        state_after = user_state.get(user_id, {})
        curr_stage = state_after.get("stage", "")
        if curr_stage in ["awaiting_interactive_old_2fa", "awaiting_choice_new_2fa", "viewing_otp_list"] or user_id in user_recreate_pending:
            busy_users.discard(user_id)
        else:
            if batch_dir and os.path.exists(batch_dir):
                shutil.rmtree(batch_dir, ignore_errors=True)
            user_state.pop(user_id, None)
            user_default_2fa.pop(user_id, None)
            user_new_2fa_mode.pop(user_id, None)
            user_new_2fa_pwd.pop(user_id, None)
            user_recreate_pending.pop(user_id, None)
            busy_users.discard(user_id)

# ─── Archive Extraction & Sandbox Security ───

DANGEROUS_EXTENSIONS = {
    ".exe", ".bat", ".cmd", ".ps1", ".vbs", ".vbe", ".js", ".jse",
    ".wsf", ".wsh", ".msc", ".scr", ".pif", ".com", ".hta", ".cpl",
    ".dll", ".sys", ".lnk", ".sh", ".bash", ".py", ".pyw"
}
MAX_EXTRACT_SIZE = 300 * 1024 * 1024  # 300 MB limit

def extract_archive_sync(archive_path: str, extract_dir: str):
    """
    Secure, sandboxed archive extractor with:
    1. Strict Zip Slip / Path Traversal protection
    2. Decompression bomb size guard (max 300MB)
    3. Dangerous executable and script blocking
    """
    ext = os.path.splitext(archive_path)[1].lower()
    abs_extract_dir = os.path.abspath(extract_dir)
    total_uncompressed = 0

    if ext == ".zip":
        try:
            with zipfile.ZipFile(archive_path, 'r') as z:
                for member in z.infolist():
                    total_uncompressed += member.file_size
                    if total_uncompressed > MAX_EXTRACT_SIZE:
                        logging.warning(f"Archive exceeded max size limit ({MAX_EXTRACT_SIZE} bytes): {archive_path}")
                        break

                    target_path = os.path.abspath(os.path.join(extract_dir, member.filename))
                    if not target_path.startswith(abs_extract_dir):
                        logging.warning(f"Blocked Zip Slip path traversal attempt: {member.filename}")
                        continue

                    file_ext = os.path.splitext(member.filename)[1].lower()
                    if file_ext in DANGEROUS_EXTENSIONS:
                        logging.warning(f"Blocked dangerous file in archive: {member.filename}")
                        continue

                    z.extract(member, extract_dir)
        except Exception as e:
            logging.error(f"ZIP extraction error: {e}")

    elif ext == ".rar":
        try:
            import rarfile
            with rarfile.RarFile(archive_path, 'r') as r:
                for member in r.infolist():
                    total_uncompressed += member.file_size
                    if total_uncompressed > MAX_EXTRACT_SIZE:
                        logging.warning(f"RAR exceeded max size limit: {archive_path}")
                        break

                    target_path = os.path.abspath(os.path.join(extract_dir, member.filename))
                    if not target_path.startswith(abs_extract_dir):
                        logging.warning(f"Blocked RAR Slip path traversal: {member.filename}")
                        continue

                    file_ext = os.path.splitext(member.filename)[1].lower()
                    if file_ext in DANGEROUS_EXTENSIONS:
                        logging.warning(f"Blocked dangerous file in RAR: {member.filename}")
                        continue

                    r.extract(member, extract_dir)
        except Exception as e:
            logging.error(f"RAR extraction failed: {e}")
    else:
        try:
            with zipfile.ZipFile(archive_path, 'r') as z:
                for member in z.infolist():
                    target_path = os.path.abspath(os.path.join(extract_dir, member.filename))
                    if not target_path.startswith(abs_extract_dir):
                        continue
                    file_ext = os.path.splitext(member.filename)[1].lower()
                    if file_ext in DANGEROUS_EXTENSIONS:
                        continue
                    z.extract(member, extract_dir)
        except Exception:
            pass

class ThrottledMessageEditor:
    def __init__(self, message_obj, interval: float = EDIT_DEBOUNCE_INTERVAL):
        self.msg = message_obj
        self.interval = interval
        self.last_edit = 0.0

    async def edit(self, text: str, buttons=None, force: bool = False):
        now = time.time()
        if force or (now - self.last_edit >= self.interval):
            try:
                await self.msg.edit(text, buttons=buttons)
                self.last_edit = now
            except Exception:
                pass

async def cleanup_old_files_loop():
    """Background garbage collector to prevent disk bloat with many users."""
    while True:
        try:
            now = time.time()
            max_age = 7200  # 2 hours retention for safe multi-user batch processing

            # 1. Clean abandoned in-memory dictionaries for 24/7 memory stability
            stale_p = [uid for uid, p in list(user_pending_batch.items()) if (now - p.get("timestamp", now)) > max_age]
            for uid in stale_p:
                user_pending_batch.pop(uid, None)

            stale_rec = [uid for uid, p in list(user_recreate_pending.items()) if (now - p.get("timestamp", now)) > max_age]
            for uid in stale_rec:
                user_recreate_pending.pop(uid, None)

            # 2. Clean temporary disk files (Skipping users currently running tasks)
            if os.path.exists(DATA_DIR):
                for user_item in os.listdir(DATA_DIR):
                    u_path = os.path.join(DATA_DIR, user_item)
                    if not os.path.isdir(u_path):
                        continue
                    try:
                        uid_int = int(user_item)
                        if uid_int in busy_users:
                            continue  # Absolutely protect active tasks from premature deletion!
                    except Exception:
                        pass

                    for root, dirs, files in os.walk(u_path, topdown=False):
                        for name in files:
                            fp = os.path.join(root, name)
                            try:
                                retention = get_user_file_retention_seconds(u_path, fp)
                                if (now - os.path.getmtime(fp)) > retention:
                                    os.remove(fp)
                            except Exception:
                                pass
                        for name in dirs:
                            dp = os.path.join(root, name)
                            try:
                                if not os.listdir(dp) and (now - os.path.getmtime(dp)) > max_age:
                                    os.rmdir(dp)
                            except Exception:
                                pass
        except Exception as e:
            logging.error(f"Cleanup error: {e}")
        await asyncio.sleep(600)

def get_user_file_retention_seconds(user_dir: str, file_path: str) -> int:
    relative_parts = os.path.relpath(file_path, user_dir).split(os.sep)
    if relative_parts[0].startswith("recreated_out_"):
        return 24 * 60 * 60
    if (
        len(relative_parts) == 1
        and relative_parts[0].startswith("Recreated_New_Sessions_")
        and relative_parts[0].lower().endswith(".zip")
    ):
        return 24 * 60 * 60
    return 2 * 60 * 60

# ─── Admin Control Panel UI Engine ───

def format_uptime(seconds: float) -> str:
    secs = int(seconds)
    days, remainder = divmod(secs, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, seconds = divmod(remainder, 60)
    parts = []
    if days > 0:
        parts.append(f"{days}d")
    if hours > 0:
        parts.append(f"{hours}h")
    if minutes > 0:
        parts.append(f"{minutes}m")
    parts.append(f"{seconds}s")
    return " ".join(parts)

def get_directory_size_mb(path: str) -> float:
    if not os.path.exists(path):
        return 0.0
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            fp = os.path.join(root, f)
            try:
                total += os.path.getsize(fp)
            except Exception:
                pass
    return round(total / (1024 * 1024), 2)

def render_admin_panel_dashboard(user_id: int):
    cfg = load_admin_config()
    total_users = len(cfg.get("all_users", {}))
    is_maint = cfg.get("maintenance_mode", False)
    mode = cfg.get("access_mode", "public")
    wh_count = len(cfg.get("whitelist_users", []))
    ban_count = len(cfg.get("banned_users", []))
    adm_count = len(cfg.get("admin_ids", []))

    status_str = "🔴 Maintenance" if is_maint else "🟢 Online"
    mode_str = "🌐 Public (All Users)" if mode == "public" else "🔒 Whitelist Only"

    title = get_t(user_id, "admin_menu_title").format(
        total_users=total_users,
        status=status_str,
        access_mode=mode_str,
        whitelist_count=wh_count,
        banned_count=ban_count,
        admin_count=adm_count
    )

    mode_btn_text = get_t(user_id, "btn_adm_mode_toggle").format(mode="Public 🌐" if mode == "public" else "Private 🔒")
    maint_btn_text = get_t(user_id, "btn_adm_maint_toggle").format(status="ON 🔴" if is_maint else "OFF 🟢")

    btns = [
        [
            Button.inline(get_t(user_id, "btn_adm_view_users").format(count=total_users), b"adm_usr_pg_0"),
            Button.inline(get_t(user_id, "btn_adm_stats"), b"adm_stats")
        ],
        [
            Button.inline(get_t(user_id, "btn_adm_broadcast"), b"adm_broadcast"),
            Button.inline(get_t(user_id, "btn_adm_export_users"), b"adm_export_users_file")
        ],
        [Button.inline(get_t(user_id, "btn_adm_session_inventory"), b"adm_export_session_inventory")],
        [
            Button.inline(get_t(user_id, "btn_adm_whitelist").format(count=wh_count), b"adm_whitelist_menu"),
            Button.inline(get_t(user_id, "btn_adm_banned").format(count=ban_count), b"adm_banned_menu")
        ],
        [
            Button.inline(mode_btn_text, b"adm_toggle_mode"),
            Button.inline(maint_btn_text, b"adm_toggle_maint")
        ],
        [
            Button.inline(get_t(user_id, "btn_adm_manage_admins").format(count=adm_count), b"adm_admins_menu"),
            Button.inline(get_t(user_id, "btn_adm_api_settings"), b"adm_api_menu")
        ],
        [
            Button.inline(get_t(user_id, "btn_adm_device_settings"), b"adm_device_menu")
        ],
        [Button.inline(get_t(user_id, "btn_back_home"), b"opt_back_home")]
    ]
    return title, btns

def render_admin_api_menu(user_id: int) -> Tuple[str, list]:
    cfg = load_admin_config()
    custom_id = cfg.get("api_id")
    custom_hash = cfg.get("api_hash")
    
    cur_id, cur_hash = get_api_credentials()
    
    if custom_id and custom_hash:
        status = "Custom Configured 🟢"
    else:
        status = "Built-in Default 🔄"

    masked_hash = f"{cur_hash[:6]}...{cur_hash[-4:]}" if len(cur_hash) >= 10 else cur_hash

    title = get_t(user_id, "adm_api_menu_title").format(
        api_id=cur_id,
        api_hash=masked_hash,
        status=status
    )
    
    btns = [
        [Button.inline(get_t(user_id, "btn_adm_set_api"), b"adm_set_api_pair")],
        [Button.inline(get_t(user_id, "btn_adm_reset_api"), b"adm_reset_api_pair")],
        [Button.inline(get_t(user_id, "btn_back_category"), b"adm_panel")]
    ]
    return title, btns

def render_admin_device_menu(user_id: int) -> Tuple[str, list]:
    cfg = load_admin_config()
    cur_mode = cfg.get("device_mode", "all_windows")
    if cur_mode not in DEVICE_PROFILES and cur_mode != "all_windows":
        cur_mode = "all_windows"
    policy = get_user_device_policy()
    sample_dev = get_device_profile(user_id)

    mode_labels = {
        "all_windows": "🎲 Random Windows PC (Auto-Rotate)",
    }
    for k, v in DEVICE_PROFILES.items():
        mode_labels[k] = v.get("name", k)

    cur_mode_display = mode_labels.get(cur_mode, "🎲 Random Windows PC")

    policy_labels = {
        "allow_user_choice": "🪟🔓 Allow User Choice (Users can select Windows PC model)",
        "lock_admin": "🔒 Locked to Admin (Users locked to Global Windows Profile)"
    }
    policy_display = policy_labels.get(policy, "🪟🔓 Allow User Choice")

    title_tpl = get_t(user_id, "adm_device_menu_title")
    title = title_tpl.format(
        current_mode=cur_mode_display,
        user_policy=policy_display,
        sample_device=sample_dev.get("device_model", "Desktop PC"),
        sample_system=sample_dev.get("system_version", "Windows 11 x64"),
        sample_app=sample_dev.get("app_version", "5.5.0 x64")
    )

    def mark(m):
        return " ✅" if cur_mode == m else ""

    policy_btn_map = {
        "allow_user_choice": "🪟🔓 User Policy: Allow User Choice",
        "lock_admin": "🔒 User Policy: Locked to Admin"
    }
    policy_btn_txt = policy_btn_map.get(policy, "👥 Toggle User Policy")

    btns = [
        # Top Admin User Permission Control
        [
            Button.inline(policy_btn_txt, b"adm_toggle_dev_policy")
        ],
        # Section Header for Global Default Windows Device
        [
            Button.inline("─── 🪟 Global Windows Device Profile (Admin) ───", b"noop")
        ],
        [
            Button.inline(f"🎲 Random Windows PC{mark('all_windows')}", b"usr_set_dev_mode_all_windows_admin")
        ],
        [
            Button.inline(f"🪟 Windows 11 PC{mark('pc_win11')}", b"usr_set_dev_spec_pc_win11_admin"),
            Button.inline(f"🪟 Windows 10 Pro{mark('pc_win10')}", b"usr_set_dev_spec_pc_win10_admin")
        ],
        [
            Button.inline(f"💻 Surface Laptop{mark('pc_win11_laptop')}", b"usr_set_dev_spec_pc_win11_laptop_admin"),
            Button.inline(f"🎮 ASUS ROG Gaming{mark('pc_win10_gaming')}", b"usr_set_dev_spec_pc_win10_gaming_admin")
        ],
        [
            Button.inline(f"💼 Lenovo ThinkPad{mark('pc_win11_thinkpad')}", b"usr_set_dev_spec_pc_win11_thinkpad_admin"),
            Button.inline(f"🖥️ Dell XPS Desktop{mark('pc_win10_dell')}", b"usr_set_dev_spec_pc_win10_dell_admin")
        ],
        [
            Button.inline(get_t(user_id, "btn_back_category"), b"adm_panel")
        ]
    ]
    return title, btns

def render_admin_device_specific_menu(user_id: int, category: str = "windows") -> Tuple[str, list]:
    return render_user_device_specific_menu(user_id, category=category, return_to="admin")

def render_user_device_menu(user_id: int, return_to: str = "main") -> Tuple[str, list]:
    if return_to == "admin" and is_admin(user_id):
        return render_admin_device_menu(user_id)

    cur_mode = get_user_device_mode(user_id)
    sample_dev = get_device_profile(user_id)
    policy = get_user_device_policy()
    is_adm = is_admin(user_id)

    mode_labels = {
        "all_windows": "🎲 Random Windows PC (Auto-Rotate)",
    }
    for k, v in DEVICE_PROFILES.items():
        mode_labels[k] = v.get("name", k)

    cur_mode_display = mode_labels.get(cur_mode, "🎲 Random Windows PC")

    if return_to == "create":
        back_cb = b"opt_create_session"
    elif return_to == "recreate":
        back_cb = b"opt_recreate_old_to_new"
    elif return_to == "admin":
        back_cb = b"adm_panel"
    else:
        back_cb = b"opt_back_home"

    # If Locked to Admin
    if not is_adm and policy == "lock_admin":
        title = get_t(user_id, "user_device_menu_title").format(
            current_mode=cur_mode_display,
            sample_device=sample_dev.get("device_model", "Desktop PC"),
            sample_system=sample_dev.get("system_version", "Windows 11 x64"),
            sample_app=sample_dev.get("app_version", "5.5.0 x64"),
            policy_note="\n\n🔒 **Admin Policy:** Device profile is managed globally by Admin (Windows Only)."
        )
        return title, [[Button.inline(get_t(user_id, "btn_back_category"), back_cb)]]

    title_tpl = get_t(user_id, "user_device_menu_title")
    title = title_tpl.format(
        current_mode=cur_mode_display,
        sample_device=sample_dev.get("device_model", "Desktop PC"),
        sample_system=sample_dev.get("system_version", "Windows 11 x64"),
        sample_app=sample_dev.get("app_version", "5.5.0 x64"),
        policy_note=""
    )

    def mark(m):
        return " ✅" if cur_mode == m else ""

    btns = [
        [
            Button.inline(f"🎲 Random Windows PC{mark('all_windows')}", f"usr_set_dev_mode_all_windows_{return_to}".encode())
        ],
        [
            Button.inline(f"🪟 Windows 11 PC{mark('pc_win11')}", f"usr_set_dev_spec_pc_win11_{return_to}".encode()),
            Button.inline(f"🪟 Windows 10 Pro{mark('pc_win10')}", f"usr_set_dev_spec_pc_win10_{return_to}".encode())
        ],
        [
            Button.inline(f"💻 Surface Laptop{mark('pc_win11_laptop')}", f"usr_set_dev_spec_pc_win11_laptop_{return_to}".encode()),
            Button.inline(f"🎮 ASUS ROG Gaming{mark('pc_win10_gaming')}", f"usr_set_dev_spec_pc_win10_gaming_{return_to}".encode())
        ],
        [
            Button.inline(f"💼 Lenovo ThinkPad{mark('pc_win11_thinkpad')}", f"usr_set_dev_spec_pc_win11_thinkpad_{return_to}".encode()),
            Button.inline(f"🖥️ Dell XPS Desktop{mark('pc_win10_dell')}", f"usr_set_dev_spec_pc_win10_dell_{return_to}".encode())
        ],
        [
            Button.inline(get_t(user_id, "btn_back_category"), back_cb)
        ]
    ]
    return title, btns

def render_user_device_specific_menu(user_id: int, category: str = "windows", return_to: str = "main") -> Tuple[str, list]:
    return render_user_device_menu(user_id, return_to=return_to)

def render_users_directory(user_id: int, page: int = 0):
    cfg = load_admin_config()
    all_users = cfg.get("all_users", {})
    wh_set = set(cfg.get("whitelist_users", []))
    ban_set = set(cfg.get("banned_users", []))
    adm_set = set(cfg.get("admin_ids", []))

    sorted_users = sorted(
        all_users.values(),
        key=lambda u: u.get("last_active") or u.get("joined_at") or "",
        reverse=True
    )

    total = len(sorted_users)
    if total == 0:
        text = (
            "👥 **Bot Users Directory**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "_No registered users found yet._\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        )
        btns = [[Button.inline(get_t(user_id, "btn_back_category"), b"adm_panel")]]
        return text, btns

    page_size = 5
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start_idx = page * page_size
    current_page_users = sorted_users[start_idx : start_idx + page_size]

    user_blocks = []
    for idx, u in enumerate(current_page_users, start=start_idx + 1):
        uid = u.get("id", 0)
        name = u.get("name", "User")
        uname = u.get("username", "-")
        joined = u.get("joined_at", "N/A")
        active = u.get("last_active", joined)
        uses = u.get("usage_count", 1)

        role_tag = "👤 Member"
        if uid in adm_set:
            role_tag = "👑 Admin"
        elif uid in ban_set:
            role_tag = "🚫 Banned"
        elif uid in wh_set:
            role_tag = "🟢 Whitelist"

        block = (
            f"**{idx}.** {name} ({role_tag})\n"
            f"   • 🆔 **ID:** `{uid}`\n"
            f"   • 👤 **Username:** {uname}\n"
            f"   • ⚡ **Total Usage:** `{uses}` times\n"
            f"   • 🕒 **Last Active:** `{active}`"
        )
        user_blocks.append(block)

    user_entries = "\n\n".join(user_blocks)

    text = get_t(user_id, "adm_users_title").format(
        total=total,
        page=page + 1,
        total_pages=total_pages,
        user_entries=user_entries
    )

    btns = []
    nav_row = []
    if total_pages > 1:
        if page > 0:
            nav_row.append(Button.inline(get_t(user_id, "btn_prev"), f"adm_usr_pg_{page-1}".encode()))
        nav_row.append(Button.inline(f"📄 {page+1}/{total_pages}", b"noop"))
        if page < total_pages - 1:
            nav_row.append(Button.inline(get_t(user_id, "btn_next"), f"adm_usr_pg_{page+1}".encode()))
    if nav_row:
        btns.append(nav_row)

    btns.append([
        Button.inline(get_t(user_id, "btn_adm_export_users"), b"adm_export_users_file"),
        Button.inline(get_t(user_id, "btn_back_category"), b"adm_panel")
    ])

    return text, btns

async def export_users_file(user_id: int, event):
    if not is_admin(user_id):
        return
    cfg = load_admin_config()
    all_users = cfg.get("all_users", {})
    wh_set = set(cfg.get("whitelist_users", []))
    ban_set = set(cfg.get("banned_users", []))
    adm_set = set(cfg.get("admin_ids", []))

    sorted_users = sorted(
        all_users.values(),
        key=lambda u: u.get("last_active") or u.get("joined_at") or "",
        reverse=True
    )

    total = len(sorted_users)
    lines = [
        "=================================================================",
        "                    A TAO TOOL TG — USER DIRECTORY               ",
        "=================================================================",
        f"Total Registered Users: {total}",
        f"Generated At: {time.strftime('%Y-%m-%d %H:%M:%S UTC')}",
        "=================================================================\n"
    ]

    for idx, u in enumerate(sorted_users, 1):
        uid = u.get("id", 0)
        name = u.get("name", "User")
        uname = u.get("username", "-")
        joined = u.get("joined_at", "N/A")
        active = u.get("last_active", joined)
        uses = u.get("usage_count", 1)

        role = "Member"
        if uid in adm_set:
            role = "Admin"
        elif uid in ban_set:
            role = "Banned"
        elif uid in wh_set:
            role = "Whitelist"

        lines.append(f"[{idx}] ID: {uid} | Username: {uname} | Name: {name} | Role: {role} | Total Uses: {uses} | Last Active: {active} | Joined: {joined}")

    lines.append("\n=================================================================")
    content = "\n".join(lines)

    user_dir = get_user_dir(user_id)
    export_path = os.path.join(user_dir, f"Users_Directory_{int(time.time())}.txt")
    with open(export_path, "w", encoding="utf-8") as f:
        f.write(content)

    caption = (
        "📄 **Bot Users Directory Export**\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• Total Users Exported: `{total}`\n"
        f"• Format: `.txt` (Includes ID, Username, Uses, Role, Active Time)\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    )
    await bot.send_file(
        user_id,
        export_path,
        caption=caption,
        buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_panel")]]
    )

async def export_session_inventory(user_id: int):
    if not is_admin(user_id):
        return

    user_ids = set()
    cfg = load_admin_config()
    for uid in cfg.get("all_users", {}):
        if str(uid).isdecimal():
            user_ids.add(int(uid))

    if os.path.isdir(DATA_DIR):
        for item in os.listdir(DATA_DIR):
            user_path = os.path.join(DATA_DIR, item)
            if item.isdecimal() and os.path.isdir(user_path):
                user_ids.add(int(item))

    def raise_walk_error(error):
        raise error

    rows = []
    total_sessions = 0
    for uid in sorted(user_ids):
        user_path = os.path.join(DATA_DIR, str(uid))
        session_count = 0
        if os.path.isdir(user_path):
            for _, _, filenames in os.walk(user_path, onerror=raise_walk_error):
                session_count += sum(
                    1 for filename in filenames
                    if filename.lower().endswith(".session")
                )
        total_sessions += session_count
        status = "Stored sessions" if session_count else "No stored sessions"
        rows.append(f"{uid} | {session_count} | {status}")

    lines = [
        "A TAO TOOL TG — SESSION INVENTORY",
        "Metadata only: file counts and status; no filenames or credentials.",
        f"Generated At: {time.strftime('%Y-%m-%d %H:%M:%S UTC')}",
        f"Users Listed: {len(user_ids)}",
        f"Total .session Files: {total_sessions}",
        "",
        "User ID | .session File Count | Status",
        *rows
    ]

    export_path = os.path.join(
        get_user_dir(user_id),
        f"Session_Inventory_{int(time.time())}.txt"
    )
    with open(export_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    await bot.send_file(
        user_id,
        export_path,
        caption=(
            "📦 **Session Inventory Export**\n"
            "Includes per-user counts and status only; no session files, filenames, "
            "or credential contents are included."
        ),
        buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_panel")]]
    )

def render_admin_stats(user_id: int):
    cfg = load_admin_config()
    all_users = cfg.get("all_users", {})
    total_users = len(all_users)
    storage_mb = get_directory_size_mb(DATA_DIR)
    uptime_str = format_uptime(time.time() - BOT_START_TIME)

    wh_count = len(cfg.get("whitelist_users", []))
    ban_count = len(cfg.get("banned_users", []))
    adm_count = len(cfg.get("admin_ids", []))
    is_maint = cfg.get("maintenance_mode", False)
    mode = cfg.get("access_mode", "public")

    text = (
        "📊 **Bot Performance & System Statistics**\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• 👥 **Total Registered Users:** `{total_users}` users\n"
        f"• 👑 **Total Admins:** `{adm_count}` admins\n"
        f"• 🟢 **Whitelisted Users:** `{wh_count}` users\n"
        f"• 🚫 **Banned Users:** `{ban_count}` users\n"
        f"• ⚙️ **Access Mode:** `{'Public 🌐' if mode == 'public' else 'Whitelist Only 🔒'}`\n"
        f"• 🛠️ **Maintenance Mode:** `{'ON 🔴' if is_maint else 'OFF 🟢'}`\n"
        f"• 💾 **Storage Usage:** `{storage_mb} MB`\n"
        f"• ⏱️ **Bot Uptime:** `{uptime_str}`\n"
        f"• 🐍 **Python System:** `{sys.platform} (SelectorEventLoop)`\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    )
    btns = [[Button.inline(get_t(user_id, "btn_back_category"), b"adm_panel")]]
    return text, btns

def render_whitelist_menu(user_id: int):
    cfg = load_admin_config()
    wh = cfg.get("whitelist_users", [])
    text = (
        "👥 **Whitelist Users Management**\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• Whitelisted Count: `{len(wh)}` users\n\n"
    )
    if wh:
        text += "**Active Whitelist IDs:**\n"
        for uid in wh[:15]:
            u_info = cfg.get("all_users", {}).get(str(uid), {})
            name = u_info.get("name", "User")
            un = u_info.get("username", "-")
            text += f"• `{uid}` ({name} | {un})\n"
        if len(wh) > 15:
            text += f"_...and {len(wh) - 15} more users._\n"
    else:
        text += "_No users currently in whitelist._\n"
    text += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

    btns = [
        [
            Button.inline(get_t(user_id, "btn_adm_add_whitelist"), b"adm_prompt_add_whitelist"),
            Button.inline(get_t(user_id, "btn_adm_remove_whitelist"), b"adm_prompt_del_whitelist")
        ],
        [Button.inline(get_t(user_id, "btn_back_category"), b"adm_panel")]
    ]
    return text, btns

def render_banned_menu(user_id: int):
    cfg = load_admin_config()
    banned = cfg.get("banned_users", [])
    text = (
        "🚫 **Banned Users Management**\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• Banned Count: `{len(banned)}` users\n\n"
    )
    if banned:
        text += "**Banned IDs:**\n"
        for uid in banned[:15]:
            u_info = cfg.get("all_users", {}).get(str(uid), {})
            name = u_info.get("name", "User")
            un = u_info.get("username", "-")
            text += f"• `{uid}` ({name} | {un})\n"
        if len(banned) > 15:
            text += f"_...and {len(banned) - 15} more users._\n"
    else:
        text += "_No users currently banned._\n"
    text += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

    btns = [
        [
            Button.inline(get_t(user_id, "btn_adm_ban_user"), b"adm_prompt_ban_user"),
            Button.inline(get_t(user_id, "btn_adm_unban_user"), b"adm_prompt_unban_user")
        ],
        [Button.inline(get_t(user_id, "btn_back_category"), b"adm_panel")]
    ]
    return text, btns

def render_admins_menu(user_id: int):
    cfg = load_admin_config()
    admins = cfg.get("admin_ids", [])
    text = (
        "👑 **Bot Admins Management**\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• Admin Count: `{len(admins)}` admins\n\n"
        "**Current Admin IDs:**\n"
    )
    for aid in admins:
        u_info = cfg.get("all_users", {}).get(str(aid), {})
        name = u_info.get("name", "Admin")
        un = u_info.get("username", "-")
        text += f"• `{aid}` ({name} | {un})\n"
    text += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

    btns = [
        [
            Button.inline(get_t(user_id, "btn_adm_add_admin"), b"adm_prompt_add_admin"),
            Button.inline(get_t(user_id, "btn_adm_remove_admin"), b"adm_prompt_del_admin")
        ],
        [Button.inline(get_t(user_id, "btn_back_category"), b"adm_panel")]
    ]
    return text, btns

async def execute_broadcast(user_id: int, status_msg):
    state = user_state.get(user_id, {})
    payload = state.get("payload", {})
    b_msg_text = payload.get("broadcast_text", "")
    b_media_path = payload.get("broadcast_media_path")

    cfg = load_admin_config()
    all_users = list(cfg.get("all_users", {}).keys())
    total = len(all_users)

    if total == 0:
        await status_msg.edit("⚠️ **No users registered to broadcast to.**", buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_panel")]])
        user_state.pop(user_id, None)
        return

    success_cnt = 0
    failed_cnt = 0
    start_time = time.time()
    editor = ThrottledMessageEditor(status_msg, interval=1.5)

    await editor.edit(f"📢 **Broadcasting Message to `{total}` users...**\n{render_progress_bar(0, total)}", force=True)

    for idx, uid_str in enumerate(all_users):
        try:
            target_uid = int(uid_str)
            if b_media_path and os.path.exists(b_media_path):
                await bot.send_file(target_uid, b_media_path, caption=b_msg_text)
            else:
                await bot.send_message(target_uid, b_msg_text)
            success_cnt += 1
            await asyncio.sleep(0.08)
        except FloodWaitError as fe:
            await asyncio.sleep(fe.seconds + 1)
            try:
                if b_media_path and os.path.exists(b_media_path):
                    await bot.send_file(int(uid_str), b_media_path, caption=b_msg_text)
                else:
                    await bot.send_message(int(uid_str), b_msg_text)
                success_cnt += 1
            except Exception:
                failed_cnt += 1
        except Exception:
            failed_cnt += 1

        if (idx + 1) % 15 == 0 or idx + 1 == total:
            await editor.edit(f"📢 **Broadcasting Message ({idx+1}/{total})...**\n{render_progress_bar(idx+1, total)}")

    elapsed = round(time.time() - start_time, 2)
    user_state.pop(user_id, None)

    report = get_t(user_id, "adm_broadcast_success").format(
        success=success_cnt,
        total=total,
        failed=failed_cnt,
        elapsed=elapsed
    )
    await editor.edit(report, buttons=[[Button.inline(get_t(user_id, "btn_admin_panel"), b"adm_panel")]], force=True)

# ─── Commands ───

@bot.on(events.NewMessage(incoming=True, pattern=r"^/start"))
async def start_handler(event):
    if getattr(event, 'out', False):
        return
    user_id = event.sender_id
    user_state.pop(user_id, None)
    user_pending_batch.pop(user_id, None)
    busy_users.discard(user_id)

    sender = await event.get_sender()
    fn = getattr(sender, 'first_name', '') or ''
    ln = getattr(sender, 'last_name', '') or ''
    un = getattr(sender, 'username', '') or ''
    record_user(user_id, fn, ln, un)
    logging.info(f"[USER] 👤 User {user_id} (@{un or 'None'} | {fn} {ln}) started bot (/start).")

    allowed, err_key = check_user_access(user_id)
    if not allowed:
        if err_key == "private_access_alert":
            await event.respond(get_t(user_id, err_key).format(user_id=user_id))
        else:
            await event.respond(get_t(user_id, err_key))
        return

    # Check if this user has selected a language
    if not has_user_set_lang(user_id):
        welcome_lang_prompt = (
            "🌐 **Welcome to A tao Tool TG!**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "👋 **Please select your language / សូមជ្រើសរើសភាសា / 请选择语言：**\n\n"
            "• 🇰🇭 **ភាសាខ្មែរ (Khmer)** — ចុចលើប៊ូតុងខាងក្រោមដើម្បីចាប់ផ្ដើម\n"
            "• 🇬🇧 **English** — Select your preferred option below\n"
            "• 🇨🇳 **中文 (Chinese)** — 请在下方直接选择您的首选语言\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "👇 **Choose a language to get started:**"
        )
        await event.respond(welcome_lang_prompt, buttons=language_menu(is_new_user=True))
        return

    await event.respond(get_t(user_id, "welcome"), buttons=main_dashboard(user_id))

@bot.on(events.NewMessage(incoming=True, pattern=r"^/admin"))
async def admin_cmd(event):
    if getattr(event, 'out', False):
        return
    user_id = event.sender_id
    sender = await event.get_sender()
    fn = getattr(sender, 'first_name', '') or ''
    ln = getattr(sender, 'last_name', '') or ''
    un = getattr(sender, 'username', '') or ''
    record_user(user_id, fn, ln, un)
    logging.info(f"[USER] 👑 User {user_id} (@{un or 'None'} | {fn} {ln}) opened admin command (/admin).")

    if not is_admin(user_id):
        cfg = load_admin_config()
        if not cfg.get("admin_ids"):
            cfg["admin_ids"] = [user_id]
            save_admin_config(cfg)
            await event.respond(f"👑 **Congratulations! You have claimed Primary Bot Admin privileges.** (`{user_id}`)")
        else:
            await event.respond("⛔ **Access Denied:** You are not an authorized Administrator.")
            return

    title, btns = render_admin_panel_dashboard(user_id)
    await event.respond(title, buttons=btns)

@bot.on(events.NewMessage(incoming=True, pattern=r"^/claimadmin"))
async def claim_admin_cmd(event):
    if getattr(event, 'out', False):
        return
    user_id = event.sender_id
    cfg = load_admin_config()
    if not cfg.get("admin_ids"):
        cfg["admin_ids"] = [user_id]
        save_admin_config(cfg)
        await event.respond(f"👑 **Success! You have claimed Primary Bot Admin rights.** (`{user_id}`)")
    elif user_id in cfg.get("admin_ids"):
        await event.respond("👑 **You are already an Admin!** Use `/admin` to open the control panel.")
    else:
        await event.respond("⛔ **Bot already has registered Admin(s).**")

@bot.on(events.NewMessage(incoming=True, pattern=r"^/stats"))
async def stats_cmd(event):
    if getattr(event, 'out', False):
        return
    user_id = event.sender_id
    if not is_admin(user_id):
        return
    text, btns = render_admin_stats(user_id)
    await event.respond(text, buttons=btns)

@bot.on(events.NewMessage(incoming=True, pattern=r"^/broadcast\s*(.*)"))
async def broadcast_cmd(event):
    if getattr(event, 'out', False):
        return
    user_id = event.sender_id
    if not is_admin(user_id):
        return
    text_content = event.pattern_match.group(1).strip()
    if not text_content:
        user_state[user_id] = {"action": "admin_control", "stage": "adm_awaiting_broadcast", "payload": {}}
        await event.respond(get_t(user_id, "adm_broadcast_prompt"), buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_panel")]])
        return

    user_state[user_id] = {
        "action": "admin_control",
        "stage": "adm_preview_broadcast",
        "payload": {"broadcast_text": text_content}
    }
    cfg = load_admin_config()
    total_u = len(cfg.get("all_users", {}))
    preview_prompt = get_t(user_id, "adm_broadcast_preview").format(total=total_u)
    await event.respond(
        f"{preview_prompt}\n\n📝 **Message Preview:**\n{text_content}",
        buttons=[
            [
                Button.inline(get_t(user_id, "btn_confirm_broadcast"), b"adm_confirm_broadcast"),
                Button.inline(get_t(user_id, "btn_cancel_broadcast"), b"adm_panel")
            ]
        ]
    )

@bot.on(events.NewMessage(incoming=True, pattern=r"^/(?:users|userlist)"))
async def users_cmd(event):
    if getattr(event, 'out', False):
        return
    user_id = event.sender_id
    if not is_admin(user_id):
        return
    text, btns = render_users_directory(user_id, page=0)
    await event.respond(text, buttons=btns)

@bot.on(events.NewMessage(incoming=True, pattern=r"^/exportusers"))
async def export_users_cmd(event):
    if getattr(event, 'out', False):
        return
    user_id = event.sender_id
    if not is_admin(user_id):
        return
    await export_users_file(user_id, event)

@bot.on(events.NewMessage(incoming=True, pattern=r"^/resendrecreated(?:@\w+)?$"))
async def resend_recreated_sessions_cmd(event):
    if getattr(event, 'out', False):
        return
    user_id = event.sender_id
    user_dir = os.path.join(DATA_DIR, str(user_id))
    archive_paths = []
    if os.path.isdir(user_dir):
        for filename in os.listdir(user_dir):
            if not (
                filename.startswith("Recreated_New_Sessions_")
                and filename.lower().endswith(".zip")
            ):
                continue
            path = os.path.join(user_dir, filename)
            if os.path.isfile(path) and not os.path.islink(path):
                archive_paths.append(path)

    latest_archive = max(archive_paths, key=os.path.getmtime) if archive_paths else None
    if latest_archive is None and os.path.isdir(user_dir):
        recreation_dirs = []
        for dirname in os.listdir(user_dir):
            path = os.path.join(user_dir, dirname)
            if (
                dirname.startswith("recreated_out_")
                and os.path.isdir(path)
                and not os.path.islink(path)
            ):
                recreation_dirs.append(path)

        recreation_dirs.sort(key=os.path.getmtime, reverse=True)
        for recreation_dir in recreation_dirs:
            output_files = []
            has_session = False

            def raise_walk_error(error):
                raise error

            for root, _, filenames in os.walk(recreation_dir, onerror=raise_walk_error):
                for filename in filenames:
                    path = os.path.join(root, filename)
                    if not os.path.isfile(path) or os.path.islink(path):
                        continue
                    if filename.lower().endswith((".session", ".json")):
                        output_files.append(path)
                    if filename.lower().endswith(".session"):
                        has_session = True

            if not has_session:
                continue

            latest_archive = os.path.join(
                user_dir,
                f"Recreated_New_Sessions_Recovery_{time.time_ns()}.zip"
            )
            with zipfile.ZipFile(latest_archive, "w", zipfile.ZIP_DEFLATED) as archive:
                for path in sorted(output_files):
                    archive.write(path, arcname=os.path.relpath(path, recreation_dir))
            break

    if latest_archive is None:
        await event.respond(get_t(user_id, "resend_recreated_not_found"))
        return

    await bot.send_file(
        user_id,
        latest_archive,
        caption=get_t(user_id, "resend_recreated_caption"),
        buttons=main_dashboard(user_id)
    )

@bot.on(events.NewMessage(incoming=True, pattern=r"^/adduser\s+(\d+)"))
async def add_user_cmd(event):
    if getattr(event, 'out', False):
        return
    user_id = event.sender_id
    if not is_admin(user_id):
        return
    target_id = int(event.pattern_match.group(1))
    cfg = load_admin_config()
    wh = cfg.setdefault("whitelist_users", [])
    if target_id not in wh:
        wh.append(target_id)
        save_admin_config(cfg)
        await event.respond(f"✅ **User `{target_id}` added to Whitelist!**")
    else:
        await event.respond(f"ℹ️ **User `{target_id}` is already in Whitelist.**")

@bot.on(events.NewMessage(incoming=True, pattern=r"^/deluser\s+(\d+)"))
async def del_user_cmd(event):
    if getattr(event, 'out', False):
        return
    user_id = event.sender_id
    if not is_admin(user_id):
        return
    target_id = int(event.pattern_match.group(1))
    cfg = load_admin_config()
    wh = cfg.setdefault("whitelist_users", [])
    if target_id in wh:
        wh.remove(target_id)
        save_admin_config(cfg)
        await event.respond(f"✅ **User `{target_id}` removed from Whitelist!**")
    else:
        await event.respond(f"ℹ️ **User `{target_id}` was not in Whitelist.**")

@bot.on(events.NewMessage(incoming=True, pattern=r"^/ban\s+(\d+)"))
async def ban_user_cmd(event):
    if getattr(event, 'out', False):
        return
    user_id = event.sender_id
    if not is_admin(user_id):
        return
    target_id = int(event.pattern_match.group(1))
    cfg = load_admin_config()
    banned = cfg.setdefault("banned_users", [])
    if target_id not in banned:
        banned.append(target_id)
        save_admin_config(cfg)
        await event.respond(f"🚫 **User `{target_id}` has been BANNED!**")
    else:
        await event.respond(f"ℹ️ **User `{target_id}` is already banned.**")

@bot.on(events.NewMessage(incoming=True, pattern=r"^/unban\s+(\d+)"))
async def unban_user_cmd(event):
    if getattr(event, 'out', False):
        return
    user_id = event.sender_id
    if not is_admin(user_id):
        return
    target_id = int(event.pattern_match.group(1))
    cfg = load_admin_config()
    banned = cfg.setdefault("banned_users", [])
    if target_id in banned:
        banned.remove(target_id)
        save_admin_config(cfg)
        await event.respond(f"✅ **User `{target_id}` has been UNBANNED!**")
    else:
        await event.respond(f"ℹ️ **User `{target_id}` was not banned.**")

@bot.on(events.NewMessage(incoming=True, pattern=r"^/addadmin\s+(\d+)"))
async def add_admin_cmd(event):
    if getattr(event, 'out', False):
        return
    user_id = event.sender_id
    if not is_admin(user_id):
        return
    target_id = int(event.pattern_match.group(1))
    cfg = load_admin_config()
    admins = cfg.setdefault("admin_ids", [])
    if target_id not in admins:
        admins.append(target_id)
        save_admin_config(cfg)
        await event.respond(f"👑 **User `{target_id}` promoted to Admin!**")
    else:
        await event.respond(f"ℹ️ **User `{target_id}` is already an Admin.**")

@bot.on(events.NewMessage(incoming=True, pattern=r"^/(?:recreate|recreatesession)"))
async def recreate_session_cmd(event):
    if getattr(event, 'out', False):
        return
    user_id = event.sender_id
    text, btns = render_recreate_session_menu(user_id)
    await event.respond(text, buttons=btns)

@bot.on(events.NewMessage(incoming=True, pattern=r"^/(?:create|addsession)"))
async def create_session_cmd(event):
    if getattr(event, 'out', False):
        return
    user_id = event.sender_id
    current = user_state.get(user_id, {})
    old_client = current.get("payload", {}).get("client")
    if old_client:
        await safe_disconnect(old_client)

    user_state[user_id] = {
        "action": "create_session",
        "stage": "awaiting_phone",
        "payload": {}
    }
    prompt_text, btns = render_create_session_prompt(user_id)
    await event.respond(prompt_text, buttons=btns)

@bot.on(events.NewMessage(incoming=True, pattern=r"^/lang"))
async def lang_cmd(event):
    if getattr(event, 'out', False):
        return
    await event.respond("🌐 **Select Your Language / ជ្រើសរើសភាសា / 请选择语言**", buttons=language_menu())

@bot.on(events.NewMessage(incoming=True, pattern=r"^/help"))
async def help_cmd(event):
    if getattr(event, 'out', False):
        return
    user_id = event.sender_id
    help_text = (
        "📖 **A tao Tool TG — User Guide & Help**\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "• **Create Session**: Login Telegram account step-by-step and download Telethon `.session` file.\n"
        "• **Bulk Forwarder**: Forward messages to multiple groups across accounts (supports local session manager).\n"
        "• **Check Live**: Check if session is active, country flag, and 2FA status (+ Export Live ZIP & Clean Dead).\n"
        "• **Check Contact Limit**: Detects PeerFlood restrictions on your accounts.\n"
        "• **Check SpamBot**: Queries @SpamBot for restrictions.\n"
        "• **TData ➔ Session**: Send a `.zip` containing Desktop `tdata` to convert into `.session`.\n"
        "• **Session ➔ TData**: Send `.session` to get a desktop-ready portable TData ZIP package.\n"
        "• **Read OTP**: Reads official verification codes from Telegram (777000).\n"
        "• **Security Tools**: Kick devices, Wipe chats, Set/Remove 2FA, 7-Day Reset, Change Name/Photo.\n"
        "• **Admin Panel**: Type `/admin` to open the full administration control center.\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "👉 Click any button below to start immediately!"
    )
    await event.respond(help_text, buttons=main_dashboard(user_id))

# ─── Session Manager & Pagination Helpers (Used ONLY for Forwarding) ───

def get_all_local_sessions(user_id: int) -> List[str]:
    user_dir = get_user_dir(user_id)
    fwd_dir = os.path.join(user_dir, "forward_sessions")
    os.makedirs(fwd_dir, exist_ok=True)
    local_sessions = []
    for root, _, files in os.walk(fwd_dir):
        for f in files:
            if f.endswith(".session") and not f.startswith("bot_session"):
                fp = os.path.join(root, f)
                if os.path.getsize(fp) > 0:
                    local_sessions.append(fp)
    return sorted(list(set(local_sessions)))

async def render_session_selection(user_id: int, event, page: int = 0):
    state = user_state.get(user_id, {})
    payload = state.setdefault("payload", {})
    all_sessions = get_all_local_sessions(user_id)
    payload["all_sessions"] = all_sessions
    payload["ssn_page"] = page

    if not all_sessions:
        await event.edit(
            get_t(user_id, "no_local_sessions"),
            buttons=[
                [Button.inline(get_t(user_id, "btn_upload_new"), b"fwd_upload_new")],
                [Button.inline(get_t(user_id, "btn_back_category"), b"opt_forward_msg")]
            ]
        )
        return

    if "selected_sessions" not in payload:
        payload["selected_sessions"] = set(all_sessions)

    selected = payload["selected_sessions"]
    
    page_size = 6
    total_pages = max(1, (len(all_sessions) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    payload["ssn_page"] = page
    start_idx = page * page_size
    current_page_sessions = all_sessions[start_idx : start_idx + page_size]

    btns = []
    for s_path in current_page_sessions:
        idx = all_sessions.index(s_path)
        s_name = os.path.basename(s_path)
        mark = "✅ " if s_path in selected else "⬜ "
        btns.append([
            Button.inline(f"{mark}{s_name[:18]}", f"tgl_ssn_{idx}".encode()),
            Button.inline(get_t(user_id, "btn_delete"), f"del_ssn_{idx}".encode())
        ])

    nav_btns = []
    if page > 0:
        nav_btns.append(Button.inline(get_t(user_id, "btn_prev"), f"ssn_page_{page-1}".encode()))
    nav_btns.append(Button.inline(f"📄 {page+1}/{total_pages}", b"noop"))
    if page < total_pages - 1:
        nav_btns.append(Button.inline(get_t(user_id, "btn_next"), f"ssn_page_{page+1}".encode()))
    if nav_btns:
        btns.append(nav_btns)

    btns.append([
        Button.inline(get_t(user_id, "btn_select_all"), b"ssn_select_all"),
        Button.inline(get_t(user_id, "btn_unselect_all"), b"ssn_unselect_all")
    ])
    btns.append([Button.inline(get_t(user_id, "btn_proceed_fwd").format(count=len(selected)), b"ssn_confirm_forward")])
    btns.append([
        Button.inline(get_t(user_id, "btn_recreate_more"), b"opt_create_session"),
        Button.inline(get_t(user_id, "btn_back_category"), b"opt_forward_msg")
    ])

    title_text = get_t(user_id, "local_manager_title").format(
        total=len(all_sessions),
        selected=len(selected)
    )

    await event.edit(title_text, buttons=btns)

# ─── Group Selection Renderer & Bulk Accounts + Multi-Groups Engine ───

async def render_group_selection(user_id: int, event, page: int = 0):
    state = user_state.get(user_id, {})
    payload = state.get("payload", {})
    session_files = payload.get("session_files", [])

    if not session_files:
        await event.edit("❌ **Session list is empty!**", buttons=main_dashboard(user_id))
        return

    group_list = payload.get("cached_groups")
    if group_list is None:
        group_dict = {}
        for s_path in session_files:
            c = get_client(s_path)
            try:
                c = await connect_client_with_fallback(c, s_path)
                if await c.is_user_authorized():
                    grps = await fetch_account_groups(c)
                    for grp in grps:
                        if grp.id not in group_dict:
                            group_dict[grp.id] = {
                                "id": grp.id,
                                "title": getattr(grp, 'title', str(grp))[:25]
                            }
            except Exception:
                pass
            finally:
                await safe_disconnect(c)

        group_list = list(group_dict.values())
        payload["cached_groups"] = group_list

    if not group_list:
        no_grp_msg = {
            "km": "⚠️ **គណនីទាំងនេះមិនទាន់បានចូលរួមក្នុង Group ឬ Channel ណាមួយនៅឡើយទេ!**\n\n👉 ប្រសិនបើអ្នកចង់ Forward ទៅកាន់ Group ផ្សេងៗ សូមចុចប៊ូតុង **Custom Targets** ខាងក្រោមដើម្បីបញ្ចូល Link/Username Group ដោយផ្ទាល់។",
            "en": "⚠️ **These accounts have not joined any group or channel yet!**\n\n👉 To forward to external groups, click **Custom Targets** below to enter group links/usernames directly.",
            "zh": "⚠️ **这些账号尚未加入任何群组或频道！**\n\n👉 如需转发到其他群组，请点击下方的 **Custom Targets** 直接输入群组链接/用户名。"
        }.get(user_lang.get(user_id, "km"), "No groups found!")
        await event.edit(no_grp_msg, buttons=[
            [Button.inline(get_t(user_id, "btn_fwd_custom"), b"fwd_mode_custom")],
            [Button.inline(get_t(user_id, "btn_back_category"), b"fwd_back_to_modes"), Button.inline(get_t(user_id, "btn_back_home"), b"opt_back_home")]
        ])
        return

    selected = payload.get("selected_groups", set())
    page_size = 6
    total_pages = max(1, (len(group_list) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    payload["grp_page"] = page
    start_idx = page * page_size
    cur_page_groups = group_list[start_idx : start_idx + page_size]

    btns = []
    for grp in cur_page_groups:
        mark = "✅ " if grp["id"] in selected else "⬜ "
        btns.append([Button.inline(f"{mark}{grp['title']}", f"toggle_grp_{grp['id']}".encode())])

    nav_btns = []
    if page > 0:
        nav_btns.append(Button.inline(get_t(user_id, "btn_prev"), f"grp_page_{page-1}".encode()))
    nav_btns.append(Button.inline(f"📄 {page+1}/{total_pages}", b"noop"))
    if page < total_pages - 1:
        nav_btns.append(Button.inline(get_t(user_id, "btn_next"), f"grp_page_{page+1}".encode()))
    if nav_btns:
        btns.append(nav_btns)

    btn_start_fwd = {
        "km": f"🚀 ចាប់ផ្តើម Forward ({len(selected)} Groups)",
        "en": f"🚀 Start Forwarding ({len(selected)} Groups)",
        "zh": f"🚀 开始批量群发 ({len(selected)} 个群组)"
    }.get(user_lang.get(user_id, "km"), f"🚀 Start Forwarding ({len(selected)})")

    btns.append([Button.inline(btn_start_fwd, b"fwd_execute_selected")])
    btns.append([Button.inline(get_t(user_id, "btn_back_category"), b"fwd_back_to_modes")])

    choose_grp_prompt = {
        "km": f"🔘 **សូមជ្រើសរើស Group ដែលចង់ឱ្យ Forward សារទៅ (បានរើស {len(selected)})**",
        "en": f"🔘 **Select groups to forward message to ({len(selected)} selected)**",
        "zh": f"🔘 **请勾选要转发的目标群组 (已选 {len(selected)} 个)**"
    }.get(user_lang.get(user_id, "km"), "Select groups:")

    await event.edit(choose_grp_prompt, buttons=btns)

# ─── Telegram Login Code (OTP 777000) Interactive Engine ───

def extract_telegram_otp(text: str) -> Optional[str]:
    if not text:
        return None
    m = re.search(r"(?:code|kood|Login code|លេខកូដ|验证码|код|código|kod)[\s:：=-]*(\d{5,6})\b", text, re.IGNORECASE)
    if m:
        return m.group(1)
    matches = re.findall(r"\b(\d{5,6})\b", text)
    if matches:
        return matches[0]
    return None

def get_session_display_name(s_path: str) -> str:
    base = os.path.splitext(os.path.basename(s_path))[0]
    if base.isdigit() and len(base) >= 8:
        return f"+{base}"
    return base

def get_otp_sessions(user_id: int) -> List[str]:
    user_dir = get_user_dir(user_id)
    otp_dir = os.path.join(user_dir, "otp_sessions")
    os.makedirs(otp_dir, exist_ok=True)
    sessions = []
    for root, _, files in os.walk(otp_dir):
        for f in files:
            if f.endswith(".session") and not f.startswith("bot_session"):
                fp = os.path.join(root, f)
                if os.path.getsize(fp) > 0:
                    sessions.append(fp)
    return sorted(list(set(sessions)))

async def render_otp_session_selection(user_id: int, target, page: int = 0):
    all_sessions = get_otp_sessions(user_id)
    if not all_sessions:
        no_msg = get_t(user_id, "no_otp_sessions")
        btns = [[Button.inline(get_t(user_id, "btn_back_home"), b"opt_back_home")]]
        if hasattr(target, "edit"):
            try:
                await target.edit(no_msg, buttons=btns)
            except Exception:
                await bot.send_message(user_id, no_msg, buttons=btns)
        else:
            await bot.send_message(user_id, no_msg, buttons=btns)
        return

    page_size = 6
    total_pages = max(1, (len(all_sessions) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    start_idx = page * page_size
    current_page_sessions = all_sessions[start_idx : start_idx + page_size]

    btns = []
    row = []
    for s_path in current_page_sessions:
        idx = all_sessions.index(s_path)
        disp = get_session_display_name(s_path)
        btn_text = f"📱 {disp}"
        if len(btn_text) > 20:
            btn_text = btn_text[:18] + ".."
        row.append(Button.inline(btn_text, f"otp_chk_{idx}_{page}".encode()))
        if len(row) == 2:
            btns.append(row)
            row = []
    if row:
        btns.append(row)

    nav_row = []
    if total_pages > 1:
        if page > 0:
            nav_row.append(Button.inline(get_t(user_id, "btn_prev"), f"otp_pg_{page-1}".encode()))
        nav_row.append(Button.inline(f"📄 {page+1}/{total_pages}", b"noop"))
        if page < total_pages - 1:
            nav_row.append(Button.inline(get_t(user_id, "btn_next"), f"otp_pg_{page+1}".encode()))
    if nav_row:
        btns.append(nav_row)

    btns.append([
        Button.inline(get_t(user_id, "btn_back_home"), b"opt_back_home")
    ])

    title = get_t(user_id, "otp_select_title").format(total=len(all_sessions))

    if hasattr(target, "edit"):
        try:
            await target.edit(title, buttons=btns)
        except Exception:
            await bot.send_message(user_id, title, buttons=btns)
    else:
        await bot.send_message(user_id, title, buttons=btns)

async def handle_single_otp_check(user_id: int, event, idx: int, page: int):
    all_sessions = get_otp_sessions(user_id)
    if idx < 0 or idx >= len(all_sessions):
        await render_otp_session_selection(user_id, event, page=page)
        return

    s_path = all_sessions[idx]
    s_name = get_session_display_name(s_path)

    try:
        await event.answer()
    except Exception:
        pass

    try:
        await event.edit(
            f"⏳ **{get_t(user_id, 'otp_checking_prompt')}**\n📱 `{s_name}`",
            buttons=[[Button.inline(get_t(user_id, "btn_back_otp_list"), f"otp_pg_{page}".encode())]]
        )
    except Exception:
        pass

    json_meta, json_path = read_session_json(s_path)
    twofa_pwd = extract_2fa_password(json_meta) or user_default_2fa.get(user_id, "")
    if not twofa_pwd:
        base_name = os.path.splitext(s_name)[0]
        if "---" in base_name:
            twofa_pwd = base_name.split("---", 1)[1].strip()
        elif ":" in base_name and not base_name.startswith("http"):
            twofa_pwd = base_name.split(":", 1)[1].strip()
        elif "___" in base_name:
            twofa_pwd = base_name.split("___", 1)[1].strip()
        elif ";" in base_name:
            twofa_pwd = base_name.split(";", 1)[1].strip()
    client = None
    account_info = s_name
    account_name = ""
    otp_code = None
    msg_time_str = "Unknown"
    full_msg_text = ""
    status_err = None

    try:
        client = get_client(s_path)
        client = await connect_client_with_fallback(client, s_path, timeout=CONNECT_TIMEOUT)

        is_auth = False
        try:
            is_auth = await asyncio.wait_for(client.is_user_authorized(), timeout=6.0)
        except SessionPasswordNeededError:
            if twofa_pwd:
                try:
                    await asyncio.wait_for(client.sign_in(password=twofa_pwd), timeout=6.0)
                    is_auth = True
                except Exception:
                    is_auth = False
            else:
                status_err = get_t(user_id, "otp_status_2fa_needed")
        except (UserDeactivatedBanError, UserDeactivatedError, PhoneNumberBannedError):
            status_err = get_t(user_id, "otp_status_die")
        except (AuthKeyUnregisteredError, AuthKeyDuplicatedError):
            status_err = get_t(user_id, "otp_status_die")
        except Exception as e:
            status_err = format_error(e)

        if not is_auth and not status_err and twofa_pwd:
            try:
                await asyncio.wait_for(client.sign_in(password=twofa_pwd), timeout=6.0)
                is_auth = await asyncio.wait_for(client.is_user_authorized(), timeout=5.0)
            except Exception:
                pass

        if not is_auth and not status_err:
            status_err = get_t(user_id, "otp_status_die")

        if is_auth and not status_err:
            try:
                me = await asyncio.wait_for(client.get_me(), timeout=6.0)
                if me:
                    phone = f"+{me.phone}" if me.phone else ""
                    name_parts = [me.first_name or "", me.last_name or ""]
                    full_n = " ".join([p for p in name_parts if p]).strip()
                    if phone:
                        account_info = phone
                    if full_n:
                        account_name = full_n
            except Exception:
                pass

            msgs = await asyncio.wait_for(client.get_messages(777000, limit=5), timeout=8.0)
            if msgs:
                latest_msg = msgs[0]
                full_msg_text = latest_msg.text or latest_msg.message or ""
                otp_code = extract_telegram_otp(full_msg_text)
                if latest_msg.date:
                    msg_time_str = latest_msg.date.strftime("%Y-%m-%d %H:%M:%S UTC")
            else:
                full_msg_text = get_t(user_id, "otp_no_messages")

    except Exception as ex:
        if not status_err:
            status_err = format_error(ex)
    finally:
        await safe_disconnect(client)

    result_btns = [
        [
            Button.inline(get_t(user_id, "btn_back_otp_list"), f"otp_pg_{page}".encode()),
            Button.inline(get_t(user_id, "btn_refresh_code"), f"otp_chk_{idx}_{page}".encode())
        ],
        [
            Button.inline(get_t(user_id, "btn_back_home"), b"opt_back_home")
        ]
    ]

    if status_err:
        card_text = (
            "📨 **Telegram Login OTP (777000)**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• **{get_t(user_id, 'otp_account_label')}:** `{account_info}`\n"
            f"• ⚠️ **Status:** {status_err}\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        )
    else:
        twofa_display = f"`{twofa_pwd}`" if twofa_pwd else "None"
        code_display = f"`{otp_code}`" if otp_code else f"_{get_t(user_id, 'otp_not_found')}_"
        name_display = f" ({account_name})" if account_name else ""

        card_text = (
            "📨 **Telegram Login OTP (777000)**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📱 **{get_t(user_id, 'otp_account_label')}:** `{account_info}`{name_display}\n"
            f"🔑 **{get_t(user_id, 'otp_code_label')}:** {code_display}\n"
            f"🕒 **{get_t(user_id, 'otp_time_label')}:** `{msg_time_str}`\n"
            f"🔐 **{get_t(user_id, 'otp_2fa_label')}:** {twofa_display}\n\n"
            f"💬 **{get_t(user_id, 'otp_msg_label')}:**\n"
            f"`{full_msg_text[:350]}`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        )

    try:
        await event.edit(card_text, buttons=result_btns)
    except Exception:
        await bot.send_message(user_id, card_text, buttons=result_btns)

# ─── Recreate New Session from Old Session Engine (Auto-Capture OTP & New Owner) ───

async def recreate_single_session(f_path: str, out_dir: str, user_id: int) -> Tuple[bool, Optional[str], Optional[str], Optional[dict]]:
    s_name = os.path.basename(f_path)
    json_meta, json_path = read_session_json(f_path)
    twofa_pwd = extract_2fa_password(json_meta)
    if not twofa_pwd:
        twofa_pwd = user_default_2fa.get(user_id, "")
    if not twofa_pwd:
        base_name = os.path.splitext(s_name)[0]
        if "---" in base_name:
            twofa_pwd = base_name.split("---", 1)[1].strip()
        elif ":" in base_name and not base_name.startswith("http"):
            twofa_pwd = base_name.split(":", 1)[1].strip()
        elif "___" in base_name:
            twofa_pwd = base_name.split("___", 1)[1].strip()
        elif ";" in base_name:
            twofa_pwd = base_name.split(";", 1)[1].strip()

    client_old = None
    client_new = None
    temp_new_path = None

    try:
        # 1. Connect old client
        client_old = get_client(f_path)
        client_old = await connect_client_with_fallback(client_old, f_path, timeout=CONNECT_TIMEOUT)

        is_auth = False
        try:
            is_auth = await asyncio.wait_for(client_old.is_user_authorized(), timeout=6.0)
        except SessionPasswordNeededError:
            if twofa_pwd:
                try:
                    await asyncio.wait_for(client_old.sign_in(password=twofa_pwd), timeout=6.0)
                    is_auth = True
                except Exception:
                    is_auth = False
            else:
                return False, None, "NEED_OLD_2FA", {"filename": s_name, "file_path": f_path}
        except Exception as auth_ex:
            return False, None, f"🔴 Old Session Dead ({format_error(auth_ex)})", None

        if not is_auth and twofa_pwd:
            try:
                await asyncio.wait_for(client_old.sign_in(password=twofa_pwd), timeout=6.0)
                is_auth = await asyncio.wait_for(client_old.is_user_authorized(), timeout=5.0)
            except Exception:
                pass

        if not is_auth:
            return False, None, "NEED_OLD_2FA", {"filename": s_name, "file_path": f_path}

        # 2. Get Account details from old client
        me = await asyncio.wait_for(client_old.get_me(), timeout=6.0)
        if not me or not me.phone:
            return False, None, "⚠️ Could not retrieve phone number", None

        phone_clean = str(me.phone).replace("+", "").strip()
        phone_formatted = f"+{phone_clean}"
        name_str = f"{me.first_name or ''} {me.last_name or ''}".strip() or "Telegram User"
        uid_val = me.id
        un_str = f"@{me.username}" if me.username else "-"

        # 3. Create fresh client with new auth key / new session file
        new_filename = f"{phone_clean}.session"
        temp_new_path = os.path.join(out_dir, new_filename)
        if os.path.exists(temp_new_path):
            try:
                os.remove(temp_new_path)
            except Exception:
                pass

        dev_prof = get_device_profile(user_id)
        active_api_id, active_api_hash = get_api_credentials(dev_prof)
        used_api_id = active_api_id
        used_api_hash = active_api_hash

        client_new = TelegramClient(
            temp_new_path,
            used_api_id,
            used_api_hash,
            device_model=dev_prof["device_model"],
            system_version=dev_prof["system_version"],
            app_version=dev_prof["app_version"],
            lang_code=dev_prof.get("lang_code", "en"),
            system_lang_code=dev_prof.get("system_lang_code", "en-US"),
            connection_retries=5,
            retry_delay=1,
            auto_reconnect=True,
            timeout=20
        )
        await client_new.connect()

        # 4. Request login code on client_new
        req_start_time = time.time()
        try:
            try:
                code_res = await client_new.send_code_request(phone_formatted)
                phone_code_hash = code_res.phone_code_hash
            except (ApiIdInvalidError, ApiIdPublishedFloodError):
                await safe_disconnect(client_new)
                used_api_id = DEFAULT_API_ID
                used_api_hash = DEFAULT_API_HASH
                client_new = TelegramClient(
                    temp_new_path,
                    used_api_id,
                    used_api_hash,
                    device_model=dev_prof["device_model"],
                    system_version=dev_prof["system_version"],
                    app_version=dev_prof["app_version"],
                    lang_code=dev_prof.get("lang_code", "en"),
                    system_lang_code=dev_prof.get("system_lang_code", "en-US"),
                    connection_retries=5,
                    retry_delay=1,
                    auto_reconnect=True,
                    timeout=20
                )
                await client_new.connect()
                code_res = await client_new.send_code_request(phone_formatted)
                phone_code_hash = code_res.phone_code_hash
        except FloodWaitError as fwe:
            return False, None, f"⏳ FloodWait {fwe.seconds}s", None
        except Exception as sce:
            return False, None, f"❌ Send code failed: {format_error(sce)}", None

        # 5. Automatically fetch OTP from client_old (777000)
        otp_code = None
        for _ in range(16):
            await asyncio.sleep(1.2)
            try:
                msgs = await asyncio.wait_for(client_old.get_messages(777000, limit=3), timeout=5.0)
                if msgs:
                    for m in msgs:
                        m_txt = m.text or m.message or ""
                        cand = extract_telegram_otp(m_txt)
                        if cand:
                            m_time = m.date.timestamp() if m.date else time.time()
                            if m_time >= req_start_time - 30:
                                otp_code = cand
                                break
                    if otp_code:
                        break
            except Exception:
                pass

        if not otp_code:
            return False, None, "⚠️ Timeout waiting for OTP from 777000", None

        # 6. Complete sign-in on client_new
        try:
            await client_new.sign_in(phone_formatted, otp_code, phone_code_hash=phone_code_hash)
        except SessionPasswordNeededError:
            if twofa_pwd:
                try:
                    await client_new.sign_in(password=twofa_pwd)
                except PasswordHashInvalidError:
                    if temp_new_path and os.path.exists(temp_new_path):
                        try:
                            os.remove(temp_new_path)
                        except Exception:
                            pass
                    return False, None, "❌ 2FA Incorrect (Password Invalid)", {"filename": s_name, "file_path": f_path, "need_2fa_retry": True}
                except Exception as pe:
                    if temp_new_path and os.path.exists(temp_new_path):
                        try:
                            os.remove(temp_new_path)
                        except Exception:
                            pass
                    return False, None, f"❌ 2FA Incorrect ({format_error(pe)})", {"filename": s_name, "file_path": f_path, "need_2fa_retry": True}
            else:
                if temp_new_path and os.path.exists(temp_new_path):
                    try:
                        os.remove(temp_new_path)
                    except Exception:
                        pass
                return False, None, "NEED_OLD_2FA", {"filename": s_name, "file_path": f_path}
        except Exception as sie:
            if temp_new_path and os.path.exists(temp_new_path):
                try:
                    os.remove(temp_new_path)
                except Exception:
                    pass
            return False, None, f"❌ Sign-in failed: {format_error(sie)}", None

        # 7. Verify new authorization & sync update state
        new_me = None
        for _ in range(3):
            try:
                if await client_new.is_user_authorized():
                    new_me = await asyncio.wait_for(client_new.get_me(), timeout=8.0)
                    if new_me:
                        try:
                            await client_new(functions.updates.GetStateRequest())
                        except Exception:
                            pass
                        break
            except Exception:
                await asyncio.sleep(0.5)

        if not new_me:
            if temp_new_path and os.path.exists(temp_new_path):
                try:
                    os.remove(temp_new_path)
                except Exception:
                    pass
            return False, None, "❌ New session authorization verification failed", None

        # 8. Handle 2FA Update / Removal / Keep
        mode_2fa = user_new_2fa_mode.get(user_id, "keep")
        final_2fa_saved = twofa_pwd

        if mode_2fa == "new":
            new_pwd = user_new_2fa_pwd.get(user_id, "")
            if new_pwd:
                try:
                    await client_new.edit_2fa(current_password=twofa_pwd or None, new_password=new_pwd)
                    final_2fa_saved = new_pwd
                except Exception as e2fa:
                    logging.warning(f"Failed to update 2FA to new password: {e2fa}")
        elif mode_2fa == "remove" and twofa_pwd:
            try:
                await client_new.edit_2fa(current_password=twofa_pwd, new_password=None)
                final_2fa_saved = ""
            except Exception as e2fa:
                logging.warning(f"Failed to remove 2FA: {e2fa}")

        # 9. ONLY UPON 100% SUCCESSFUL AUTHENTICATION & VERIFICATION:
        # Terminate other sessions & log out client_old so client_new becomes the sole 100% active owner
        try:
            await client_new(functions.auth.ResetAuthorizationsRequest())
        except Exception:
            pass

        try:
            await client_old.log_out()
        except Exception:
            pass

        # 10. Create paired JSON metadata file (Using EXACT matching API ID & Hash used during authorization)
        new_json_filename = f"{phone_clean}.json"
        new_json_path = os.path.join(out_dir, new_json_filename)
        meta_dict = {
            "session_file": phone_clean,
            "phone": phone_formatted,
            "id": new_me.id,
            "first_name": new_me.first_name or "",
            "last_name": new_me.last_name or "",
            "username": new_me.username or "",
            "twoFA": final_2fa_saved or "",
            "2fa": final_2fa_saved or "",
            "password": final_2fa_saved or "",
            "app_id": used_api_id,
            "app_hash": used_api_hash,
            "sdk": dev_prof.get("sdk", "Windows 11"),
            "app_version": dev_prof.get("app_version", "5.5.0 x64"),
            "device": dev_prof.get("device_model", "Desktop PC"),
            "device_model": dev_prof.get("device_model", "Desktop PC"),
            "system_version": dev_prof.get("system_version", "Windows 11 x64"),
            "lang_code": dev_prof.get("lang_code", "en"),
            "system_lang_code": dev_prof.get("system_lang_code", "en-US"),
            "recreated_at": time.strftime("%Y-%m-%d %H:%M:%S")
        }
        try:
            with open(new_json_path, "w", encoding="utf-8") as jf:
                json.dump(meta_dict, jf, indent=2, ensure_ascii=False)
        except Exception:
            pass

        # 11. Disconnect new client and ensure SQLite session database is completely normalized on disk
        await safe_disconnect(client_new)
        normalize_session_file(temp_new_path)

        display_2fa = "None"
        if final_2fa_saved:
            if mode_2fa == "new":
                display_2fa = f"Updated: {final_2fa_saved}"
            else:
                display_2fa = final_2fa_saved
        elif mode_2fa == "remove":
            display_2fa = "Removed ❌"

        u_info = {
            "name": name_str,
            "phone": phone_clean,
            "id": uid_val,
            "username": un_str,
            "twofa": display_2fa,
            "device": dev_prof.get("name", "Desktop PC"),
            "filename": new_filename,
            "json_path": new_json_path
        }
        return True, temp_new_path, None, u_info

    except Exception as general_e:
        if temp_new_path and os.path.exists(temp_new_path):
            try:
                os.remove(temp_new_path)
            except Exception:
                pass
        return False, None, format_error(general_e), None
    finally:
        if client_old:
            await safe_disconnect(client_old)
        if client_new:
            await safe_disconnect(client_new)

def get_delay_label(user_id: int, delay_sec: int) -> str:
    lang = user_lang.get(user_id, "km")
    labels = {
        "km": {
            3: "លឿន",
            5: "សុវត្ថិភាព",
            10: "ការពារ Spam",
            15: "យឺត",
            30: "យូរ-សុវត្ថិភាពខ្ពស់",
            60: "១ នាទី",
            120: "២ នាទី",
            300: "៥ នាទី"
        },
        "en": {
            3: "Fast",
            5: "Safe",
            10: "Stealth",
            15: "Slow",
            30: "Ultra Safe",
            60: "1 Min",
            120: "2 Min",
            300: "5 Min"
        },
        "zh": {
            3: "快速",
            5: "安全",
            10: "防封",
            15: "慢速",
            30: "超安全",
            60: "1分钟",
            120: "2分钟",
            300: "5分钟"
        }
    }
    lang_dict = labels.get(lang, labels["en"])
    if delay_sec in lang_dict:
        return lang_dict[delay_sec]
    if delay_sec <= 3:
        return {"km": "លឿន", "en": "Fast", "zh": "快速"}.get(lang, "Fast")
    elif delay_sec <= 7:
        return {"km": "សុវត្ថិភាព", "en": "Safe", "zh": "安全"}.get(lang, "Safe")
    elif delay_sec <= 12:
        return {"km": "ការពារ Spam", "en": "Stealth", "zh": "防封"}.get(lang, "Stealth")
    elif delay_sec <= 20:
        return {"km": "យឺត", "en": "Slow", "zh": "慢速"}.get(lang, "Slow")
    elif delay_sec <= 45:
        return {"km": "យូរ-សុវត្ថិភាពខ្ពស់", "en": "Ultra Safe", "zh": "超安全"}.get(lang, "Ultra Safe")
    else:
        return {"km": "Custom", "en": "Custom", "zh": "自定义"}.get(lang, "Custom")

def render_fwd_destination_menu(user_id: int):
    cur_delay = user_fwd_delay.get(user_id, 5)
    mode_label = get_delay_label(user_id, cur_delay)
    delay_btn_text = get_t(user_id, "btn_delay_mode").format(delay=cur_delay, mode=mode_label)

    return [
        [
            Button.inline(delay_btn_text, b"fwd_toggle_delay"),
            Button.inline(get_t(user_id, "btn_custom_delay"), b"fwd_custom_delay_input")
        ],
        [Button.inline(get_t(user_id, "btn_fwd_custom"), b"fwd_mode_custom")],
        [Button.inline(get_t(user_id, "btn_fwd_all"), b"fwd_mode_all")],
        [Button.inline(get_t(user_id, "btn_fwd_select"), b"fwd_mode_select")],
        [Button.inline(get_t(user_id, "btn_back_category"), b"opt_forward_msg")]
    ]

async def execute_forwarding(user_id: int, status_msg, mode: str = "all"):
    state = user_state.get(user_id, {})
    payload = state.get("payload", {})
    session_files = payload.get("session_files", [])
    from_chat = payload.get("from_chat")
    msg_id = payload.get("msg_id")
    msg_text = payload.get("msg_text", "")
    msg_media_path = payload.get("msg_media_path")

    if not session_files or (not from_chat and not msg_text and not msg_media_path):
        await status_msg.edit("❌ **Incomplete data! Please restart wizard.**", buttons=main_dashboard(user_id))
        user_state.pop(user_id, None)
        return

    busy_users.add(user_id)
    delay_sec = user_fwd_delay.get(user_id, 5)
    editor = ThrottledMessageEditor(status_msg)
    total_accs = len(session_files)

    total_success = 0
    total_skipped = 0
    total_failed = 0
    logs = []

    try:
        await editor.edit(
            f"⚡ **Bulk Forwarding Started ({total_accs} accounts, {delay_sec}s delay)...**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
            force=True
        )

        for acc_idx, s_path in enumerate(session_files):
            s_name = os.path.basename(s_path)
            client = get_client(s_path)
            
            try:
                client = await connect_client_with_fallback(client, s_path)
                if not await client.is_user_authorized():
                    logs.append(f"• `{s_name}` 🔴 Unauthorized (Die)")
                    total_failed += 1
                    await safe_disconnect(client)
                    continue

                acc_targets = []
                try:
                    if mode == "all":
                        acc_targets = await fetch_account_groups(client)
                    elif mode == "selected":
                        selected_ids = payload.get("selected_groups", set())
                        all_grps = await fetch_account_groups(client)
                        for grp in all_grps:
                            if grp.id in selected_ids:
                                acc_targets.append(grp)
                    elif mode == "custom":
                        for ct in payload.get("custom_targets", []):
                            try:
                                ent = await client.get_entity(ct)
                                if is_admin_or_owner(ent):
                                    t_title = getattr(ent, 'title', str(ct))[:18]
                                    logs.append(f"• `{s_name}` ➔ `{t_title}` ⏩ Skipped (Owner/Admin)")
                                    total_skipped += 1
                                    continue
                                acc_targets.append(ent)
                            except Exception:
                                pass
                except Exception as iter_err:
                    logs.append(f"• `{s_name}` ⚠️ Group scan failed: {format_error(iter_err)}")

                num_groups = len(acc_targets)
                if num_groups == 0:
                    logs.append(f"• `{s_name}` ⚠️ No Target Groups Found")
                    await safe_disconnect(client)
                    continue

                for grp_idx, target in enumerate(acc_targets):
                    t_name = getattr(target, 'title', str(target))[:18]

                    # Absolute protection: Never forward into Owner or Admin group/channel
                    if is_admin_or_owner(target):
                        logs.append(f"• `{s_name}` ➔ `{t_name}` ⏩ Skipped (Owner/Admin)")
                        total_skipped += 1
                        continue

                    progress_bar = render_progress_bar(grp_idx, num_groups)

                    display_text = (
                        f"⚡ **Bulk Forwarding ({delay_sec}s Delay Mode)...**\n"
                        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"👤 Account: `{s_name}` ({acc_idx + 1}/{total_accs})\n"
                        f"🎯 Group: `{t_name}` ({grp_idx + 1}/{num_groups})\n"
                        f"{progress_bar}\n\n"
                        f"✅ Success: `{total_success}` | ⏩ Skipped: `{total_skipped}` | ❌ Failed: `{total_failed}`\n"
                        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        "📋 **Live Status Log:**\n"
                        + "\n".join(logs[-4:])
                    )
                    await editor.edit(display_text, force=True)

                    fwd_ok = False
                    # 1. First try native forward (if source link & msg_id are available)
                    if from_chat and msg_id:
                        try:
                            await client.forward_messages(
                                entity=target,
                                messages=msg_id,
                                from_peer=from_chat
                            )
                            fwd_ok = True
                            total_success += 1
                            logs.append(f"• `{s_name}` ➔ `{t_name}` ✅ Success")
                            logging.info(f"[FORWARD] 📤 User {user_id} forwarded: {s_name} -> {t_name} (Total: {total_success})")
                        except FloodWaitError as fwe:
                            logs.append(f"• `{s_name}` ⏳ FloodWait {fwe.seconds}s")
                            total_failed += 1
                            await asyncio.sleep(min(fwe.seconds, 15))
                            continue
                        except Exception:
                            fwd_ok = False

                    # 2. Smart fallback to direct broadcast (copy) if native forward was restricted/failed
                    if not fwd_ok:
                        try:
                            if msg_media_path and os.path.exists(msg_media_path):
                                await client.send_file(target, msg_media_path, caption=msg_text or None)
                                total_success += 1
                                logs.append(f"• `{s_name}` ➔ `{t_name}` ✅ Success (Copy)")
                                fwd_ok = True
                            elif msg_text:
                                await client.send_message(target, msg_text)
                                total_success += 1
                                logs.append(f"• `{s_name}` ➔ `{t_name}` ✅ Success (Copy)")
                                fwd_ok = True
                            else:
                                total_failed += 1
                                logs.append(f"• `{s_name}` ➔ `{t_name}` ❌ Source Inaccessible")
                        except FloodWaitError as fwe:
                            logs.append(f"• `{s_name}` ⏳ FloodWait {fwe.seconds}s")
                            total_failed += 1
                            await asyncio.sleep(min(fwe.seconds, 15))
                        except Exception as fe:
                            logs.append(f"• `{s_name}` ➔ `{t_name}` ❌ {format_error(fe)}")
                            total_failed += 1

                    if grp_idx + 1 < num_groups:
                        progress_bar = render_progress_bar(grp_idx + 1, num_groups)
                        display_text = (
                            f"⚡ **Bulk Forwarding ({delay_sec}s Delay Mode)...**\n"
                            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"👤 Account: `{s_name}` ({acc_idx + 1}/{total_accs})\n"
                            f"⏳ Waiting safe delay {delay_sec}s...\n"
                            f"{progress_bar}\n\n"
                            f"✅ Success: `{total_success}` | ⏩ Skipped: `{total_skipped}` | ❌ Failed: `{total_failed}`\n"
                            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                            "📋 **Live Status Log:**\n"
                            + "\n".join(logs[-4:])
                        )
                        await editor.edit(display_text)
                        await asyncio.sleep(delay_sec)

            except Exception as ce:
                logs.append(f"• `{s_name}` ⚠️ {format_error(ce)}")
            finally:
                await safe_disconnect(client)

        final_report = (
            "🎉 **Bulk Forwarding Completed!**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• Total Accounts Run: `{total_accs}`\n"
            f"• Total Messages Forwarded: `{total_success}` Groups\n"
            f"• Skipped (Owner/Admin Protected): `{total_skipped}` Groups\n"
            f"• Failed: `{total_failed}` Groups\n"
            f"• Anti-Flood Speed: `{delay_sec}s delay per group`\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "📋 **Final Log Summary:**\n"
            + "\n".join(logs[-20:])
        )
        await editor.edit(final_report, buttons=[
            [Button.inline(get_t(user_id, "btn_back_category"), b"opt_forward_msg"), Button.inline(get_t(user_id, "btn_back_home"), b"opt_back_home")]
        ], force=True)
        logging.info(f"[SUCCESS] ✅ Bulk Forwarding finished for User {user_id}: {total_success} sent, {total_skipped} skipped, {total_failed} failed")

    except Exception as general_fwd_err:
        logging.error(f"Bulk Forwarding error: {general_fwd_err}")
        try:
            await editor.edit(f"⚠️ **Error:** {format_error(general_fwd_err)}", buttons=main_dashboard(user_id), force=True)
        except Exception:
            pass
    finally:
        user_state.pop(user_id, None)
        user_pending_batch.pop(user_id, None)
        busy_users.discard(user_id)

# ─── Callbacks Router ───

@bot.on(events.CallbackQuery)
async def callback_handler(event):
    user_id = event.sender_id
    data = event.data.decode("utf-8")

    if data == "noop":
        await event.answer()
        return

    logging.info(f"[USER] 🔘 User {user_id} clicked: {data}")

    # Allow navigation buttons even if busy_users flag was set
    if user_id in busy_users and data not in ["opt_back_home"]:
        busy_alert = {
            "km": "⚠️ កំពុងដំណើរការ... សូមមេត្តារង់ចាំបន្តិច",
            "en": "⚠️ Task in progress... Please wait a moment",
            "zh": "⚠️ 正在处理中... 请稍候"
        }.get(user_lang.get(user_id, "km"), "Task in progress...")
        await event.answer(busy_alert, alert=True)
        return

    # Access control verification
    allowed, err_key = check_user_access(user_id)
    if not allowed and data not in ["opt_choose_lang"] and not data.startswith("set_lang_"):
        if not is_admin(user_id):
            if err_key == "private_access_alert":
                await event.answer(get_t(user_id, err_key).format(user_id=user_id), alert=True)
            else:
                await event.answer(get_t(user_id, err_key), alert=True)
            return

    # ─── Admin Control Panel Callbacks ───
    if data == "adm_panel":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        user_state.pop(user_id, None)
        title, btns = render_admin_panel_dashboard(user_id)
        await event.edit(title, buttons=btns)
        return

    if data.startswith("adm_usr_pg_"):
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        pg = int(data.split("_")[-1])
        text, btns = render_users_directory(user_id, page=pg)
        await event.edit(text, buttons=btns)
        return

    if data == "adm_export_users_file":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        await event.answer("⏳ Exporting users file...")
        await export_users_file(user_id, event)
        return

    if data == "adm_export_session_inventory":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        await event.answer("⏳ Exporting session inventory...")
        await export_session_inventory(user_id)
        return

    if data == "adm_stats":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        text, btns = render_admin_stats(user_id)
        await event.edit(text, buttons=btns)
        return

    if data == "adm_broadcast":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        user_state[user_id] = {
            "action": "admin_control",
            "stage": "adm_awaiting_broadcast",
            "payload": {}
        }
        await event.edit(
            get_t(user_id, "adm_broadcast_prompt"),
            buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_panel")]]
        )
        return

    if data == "adm_confirm_broadcast":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        state = user_state.get(user_id, {})
        payload = state.get("payload", {})
        if not payload.get("broadcast_text") and not payload.get("broadcast_media_path"):
            await event.answer("⚠️ No broadcast message provided!", alert=True)
            return
        status_msg = await event.respond("⏳ Starting broadcast...")
        await execute_broadcast(user_id, status_msg)
        return

    if data == "adm_toggle_mode":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        cfg = load_admin_config()
        cur_m = cfg.get("access_mode", "public")
        new_m = "private" if cur_m == "public" else "public"
        cfg["access_mode"] = new_m
        save_admin_config(cfg)
        alert_txt = f"⚙️ Access mode changed to: {'Public 🌐' if new_m == 'public' else 'Whitelist Only 🔒'}"
        await event.answer(alert_txt)
        title, btns = render_admin_panel_dashboard(user_id)
        await event.edit(title, buttons=btns)
        return

    if data == "adm_toggle_maint":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        cfg = load_admin_config()
        cur_maint = cfg.get("maintenance_mode", False)
        new_maint = not cur_maint
        cfg["maintenance_mode"] = new_maint
        save_admin_config(cfg)
        alert_txt = f"🛠️ Maintenance mode: {'ON 🔴 (Users blocked)' if new_maint else 'OFF 🟢 (Normal)'}"
        await event.answer(alert_txt)
        title, btns = render_admin_panel_dashboard(user_id)
        await event.edit(title, buttons=btns)
        return

    if data == "adm_whitelist_menu":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        text, btns = render_whitelist_menu(user_id)
        await event.edit(text, buttons=btns)
        return

    if data == "adm_prompt_add_whitelist":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        user_state[user_id] = {
            "action": "admin_control",
            "stage": "adm_awaiting_add_whitelist",
            "payload": {}
        }
        await event.edit(
            get_t(user_id, "adm_add_whitelist_prompt"),
            buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_whitelist_menu")]]
        )
        return

    if data == "adm_prompt_del_whitelist":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        user_state[user_id] = {
            "action": "admin_control",
            "stage": "adm_awaiting_del_whitelist",
            "payload": {}
        }
        await event.edit(
            get_t(user_id, "adm_remove_whitelist_prompt"),
            buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_whitelist_menu")]]
        )
        return

    if data == "adm_banned_menu":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        text, btns = render_banned_menu(user_id)
        await event.edit(text, buttons=btns)
        return

    if data == "adm_prompt_ban_user":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        user_state[user_id] = {
            "action": "admin_control",
            "stage": "adm_awaiting_ban_user",
            "payload": {}
        }
        await event.edit(
            get_t(user_id, "adm_ban_prompt"),
            buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_banned_menu")]]
        )
        return

    if data == "adm_prompt_unban_user":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        user_state[user_id] = {
            "action": "admin_control",
            "stage": "adm_awaiting_unban_user",
            "payload": {}
        }
        await event.edit(
            get_t(user_id, "adm_unban_prompt"),
            buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_banned_menu")]]
        )
        return

    if data == "adm_admins_menu":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        text, btns = render_admins_menu(user_id)
        await event.edit(text, buttons=btns)
        return

    if data == "adm_prompt_add_admin":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        user_state[user_id] = {
            "action": "admin_control",
            "stage": "adm_awaiting_add_admin",
            "payload": {}
        }
        await event.edit(
            get_t(user_id, "adm_add_admin_prompt"),
            buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_admins_menu")]]
        )
        return

    if data == "adm_prompt_del_admin":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        user_state[user_id] = {
            "action": "admin_control",
            "stage": "adm_awaiting_del_admin",
            "payload": {}
        }
        await event.edit(
            get_t(user_id, "adm_remove_admin_prompt"),
            buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_admins_menu")]]
        )
        return

    if data == "adm_api_menu":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        user_state.pop(user_id, None)
        title, btns = render_admin_api_menu(user_id)
        await event.edit(title, buttons=btns)
        return

    if data == "adm_set_api_pair":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        user_state[user_id] = {
            "action": "admin_control",
            "stage": "adm_awaiting_api_pair",
            "payload": {}
        }
        await event.edit(
            get_t(user_id, "adm_api_prompt"),
            buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_api_menu")]]
        )
        return

    if data == "adm_reset_api_pair":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        cfg = load_admin_config()
        cfg.pop("api_id", None)
        cfg.pop("api_hash", None)
        save_admin_config(cfg)
        await event.answer(get_t(user_id, "adm_api_reset_done"), alert=True)
        title, btns = render_admin_api_menu(user_id)
        await event.edit(title, buttons=btns)
        return

    # ─── Device Model & Emulation Callbacks ───
    if data == "noop":
        await event.answer()
        return

    # ─── User & Admin Device Selection Callbacks ───
    if data == "opt_user_device" or data == "usr_dev_menu_main":
        user_state.pop(user_id, None)
        title, btns = render_user_device_menu(user_id, return_to="main")
        await event.edit(title, buttons=btns)
        return

    if data == "usr_dev_menu_create":
        title, btns = render_user_device_menu(user_id, return_to="create")
        await event.edit(title, buttons=btns)
        return

    if data == "usr_dev_menu_recreate":
        title, btns = render_user_device_menu(user_id, return_to="recreate")
        await event.edit(title, buttons=btns)
        return

    if data == "adm_device_menu" or data == "usr_dev_menu_admin":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        user_state.pop(user_id, None)
        title, btns = render_admin_device_menu(user_id)
        await event.edit(title, buttons=btns)
        return

    if data == "adm_toggle_dev_policy":
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        cur_policy = get_user_device_policy()
        if cur_policy == "lock_admin":
            new_policy = "allow_user_choice"
            lbl = "🪟🔓 Allow User Choice (Users can select Windows PC model)"
        else:
            new_policy = "lock_admin"
            lbl = "🔒 Locked to Admin (Users locked to Global Windows Profile)"
        set_user_device_policy(new_policy)
        await event.answer(f"✅ User Policy Updated:\n{lbl}", alert=True)
        title, btns = render_admin_device_menu(user_id)
        await event.edit(title, buttons=btns)
        return

    if data.startswith("usr_dev_cat_") or data.startswith("adm_dev_cat_"):
        return_to = "admin" if ("_admin" in data or is_admin(user_id)) else "main"
        title, btns = render_user_device_menu(user_id, return_to=return_to)
        await event.edit(title, buttons=btns)
        return

    if data.startswith("usr_set_dev_mode_"):
        raw = data.replace("usr_set_dev_mode_", "")
        parts = raw.rsplit("_", 1)
        new_mode = parts[0]
        return_to = parts[1] if len(parts) > 1 else "main"

        if new_mode not in DEVICE_PROFILES and new_mode != "all_windows":
            new_mode = "all_windows"

        set_user_device_mode(user_id, new_mode)
        if return_to == "admin" and is_admin(user_id):
            cfg = load_admin_config()
            cfg["device_mode"] = new_mode
            save_admin_config(cfg)

        lbl = "🎲 Random Windows PC (Auto-Rotate)" if new_mode == "all_windows" else DEVICE_PROFILES.get(new_mode, {}).get("name", new_mode)
        await event.answer(f"✅ Device Profile: {lbl}", alert=True)

        if return_to == "create":
            user_state[user_id] = {"action": "create_session", "stage": "awaiting_phone", "payload": {}}
            prompt_text, btns = render_create_session_prompt(user_id)
            await event.edit(prompt_text, buttons=btns)
        elif return_to == "recreate":
            user_state[user_id] = {"action": "opt_recreate_old_to_new", "stage": "awaiting_session", "payload": {}}
            prompt_text, btns = render_recreate_prompt(user_id)
            await event.edit(prompt_text, buttons=btns)
        elif return_to == "admin":
            title, btns = render_admin_device_menu(user_id)
            await event.edit(title, buttons=btns)
        else:
            title, btns = render_user_device_menu(user_id, return_to="main")
            await event.edit(title, buttons=btns)
        return

    if data.startswith("adm_set_dev_mode_"):
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        new_mode = data.replace("adm_set_dev_mode_", "")
        if new_mode not in DEVICE_PROFILES and new_mode != "all_windows":
            new_mode = "all_windows"
        set_user_device_mode(user_id, new_mode)
        cfg = load_admin_config()
        cfg["device_mode"] = new_mode
        save_admin_config(cfg)
        title, btns = render_admin_device_menu(user_id)
        await event.edit(title, buttons=btns)
        return

    if data.startswith("usr_set_dev_spec_"):
        raw = data.replace("usr_set_dev_spec_", "")
        parts = raw.rsplit("_", 1)
        spec_key = parts[0]
        return_to = parts[1] if len(parts) > 1 else "main"

        if spec_key in DEVICE_PROFILES:
            set_user_device_mode(user_id, spec_key)
            d_name = DEVICE_PROFILES[spec_key]["name"]
            await event.answer(f"✅ Model Selected:\n{d_name}", alert=True)
            if return_to == "admin" and is_admin(user_id):
                cfg = load_admin_config()
                cfg["device_mode"] = spec_key
                save_admin_config(cfg)
        else:
            set_user_device_mode(user_id, "all_windows")
            await event.answer("✅ Device Profile: 🎲 Random Windows PC", alert=True)

        if return_to == "create":
            user_state[user_id] = {"action": "create_session", "stage": "awaiting_phone", "payload": {}}
            prompt_text, btns = render_create_session_prompt(user_id)
            await event.edit(prompt_text, buttons=btns)
        elif return_to == "recreate":
            user_state[user_id] = {"action": "opt_recreate_old_to_new", "stage": "awaiting_session", "payload": {}}
            prompt_text, btns = render_recreate_prompt(user_id)
            await event.edit(prompt_text, buttons=btns)
        elif return_to == "admin":
            title, btns = render_admin_device_menu(user_id)
            await event.edit(title, buttons=btns)
        else:
            title, btns = render_user_device_menu(user_id, return_to="main")
            await event.edit(title, buttons=btns)
        return

    if data.startswith("adm_set_dev_spec_"):
        if not is_admin(user_id):
            await event.answer("⛔ Access Denied: Admin only.", alert=True)
            return
        spec_key = data.replace("adm_set_dev_spec_", "")
        if spec_key in DEVICE_PROFILES:
            set_user_device_mode(user_id, spec_key)
            cfg = load_admin_config()
            cfg["device_mode"] = spec_key
            save_admin_config(cfg)
            d_name = DEVICE_PROFILES[spec_key]["name"]
            await event.answer(f"✅ Model Selected:\n{d_name}", alert=True)
        title, btns = render_admin_device_menu(user_id)
        await event.edit(title, buttons=btns)
        return

    # ─── OTP Viewer Callbacks ───
    if data == "opt_view_saved_otp":
        await render_otp_session_selection(user_id, event, page=0)
        return

    if data.startswith("otp_pg_"):
        pg = int(data.split("_")[-1])
        await render_otp_session_selection(user_id, event, page=pg)
        return

    if data.startswith("otp_chk_"):
        parts = data.split("_")
        idx = int(parts[2])
        pg = int(parts[3])
        await handle_single_otp_check(user_id, event, idx, pg)
        return

    if data == "opt_choose_lang":
        prompt_text = (
            "🌐 **Select Your Language / ជ្រើសរើសភាសា / 请选择语言**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "• 🇰🇭 **ភាសាខ្មែរ (Khmer)**\n"
            "• 🇬🇧 **English**\n"
            "• 🇨🇳 **中文 (Chinese)**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "👇 **Choose your language / សូមជ្រើសរើសភាសា / 请选择语言：**"
        )
        await event.edit(prompt_text, buttons=language_menu(is_new_user=False))
        return

    if data == "opt_help_guide":
        help_text = {
            "km": (
                "📖 **A tao Tool TG — ការណែនាំប្រើប្រាស់សង្ខេប**\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "• **បង្កើត Session**: ចូលគណនីមួយៗ និងទាញយក file `.session`\n"
                "• **Bulk Forwarder**: Forward សារទៅកាន់ Group ច្រើនព្រមគ្នា ដោយប្រើគណនីច្រើន (មានផ្ទាំងគ្រប់គ្រង Session)\n"
                "• **ឆែក Live**: ពិនិត្យមើលគណនីរស់/ងាប់ ប្រទេស និងស្ថានភាព 2FA (+ ទាញយក Live ZIP & លុប Session ខូច)\n"
                "• **ឆែក Contact & SpamBot**: ពិនិត្យមើល PeerFlood និងកម្រិត SpamBot\n"
                "• **បម្លែង TData / Session**: បម្លែងរវាង TData និង Session ទៅវិញទៅមកយ៉ាងរហ័ស\n"
                "• **សុវត្ថិភាព & គ្រប់គ្រង**: ចាកចេញពីឧបករណ៍ផ្សេង, សម្អាតសារ + លុប Username & Bio, កំណត់/លុប 2FA, ដូរឈ្មោះ និងដូររូប Profile\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            ),
            "en": (
                "📖 **A tao Tool TG — Quick Guide**\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "• **Create Session**: Wizard to login accounts and generate Telethon sessions.\n"
                "• **Bulk Forwarder**: Forward messages to multiple target groups with session manager support.\n"
                "• **Check Live**: Check live status, country, 2FA (+ Export Live ZIP & Clean Dead).\n"
                "• **Contact & SpamBot Checks**: Detect PeerFlood and spam restrictions.\n"
                "• **Converters**: Convert between Desktop TData and Telethon Sessions.\n"
                "• **Account Management**: Kick devices, wipe chats + username & bio, manage 2FA, update name & profile photo.\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            ),
            "zh": (
                "📖 **A tao Tool TG — 功能使用指南**\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "• **创建 Session**: 引导式登录 Telegram 账号并生成 `.session` 文件\n"
                "• **多账号轮发**: 支持多账号轮询群发消息至多个目标群组 (附带本地 Session 管理器)\n"
                "• **检查存活**: 快速检测账号存活、归属国家、2FA 状态 (+ 仅导出存活 ZIP 与清理失效)\n"
                "• **限制与 SpamBot**: 检测双向私聊加人限制及 @SpamBot 官方处罚状态\n"
                "• **格式转换**: 支持 TData 与 `.session` 之间的高速双向转换\n"
                "• **安全与管理**: 踢出其他设备、一键清空会话+注销用户名与简介、管理 2FA、修改昵称与头像\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            )
        }.get(user_lang.get(user_id, "km"), "Quick guide")
        await event.edit(help_text, buttons=[[Button.inline(get_t(user_id, "btn_back_home"), b"opt_back_home")]])
        return

    if data.startswith("set_lang_"):
        chosen = data.split("_")[-1]
        set_user_lang(user_id, chosen)
        confirm_msg = {
            "km": "✅ បានប្ដូរទៅកាន់ ភាសាខ្មែរ រួចរាល់!",
            "en": "✅ Language changed to English successfully!",
            "zh": "✅ 已成功切换为中文！"
        }.get(chosen, "Language updated!")
        await event.answer(confirm_msg)
        await event.edit(get_t(user_id, "welcome"), buttons=main_dashboard(user_id))
        return

    # Navigation: Smooth Back to Home (Main Menu)
    if data in ["opt_back_home", "cat_session", "cat_health", "cat_account", "cat_all_tools"]:
        current = user_state.get(user_id, {})
        client = current.get("payload", {}).get("client")
        if client:
            await safe_disconnect(client)
        user_state.pop(user_id, None)
        user_pending_batch.pop(user_id, None)
        busy_users.discard(user_id)
        user_dir = get_user_dir(user_id)
        shutil.rmtree(os.path.join(user_dir, "rename_staging"), ignore_errors=True)
        shutil.rmtree(os.path.join(user_dir, "merge_staging"), ignore_errors=True)
        await event.edit(get_t(user_id, "welcome"), buttons=main_dashboard(user_id))
        return

    # Toggle Forwarding Delay Speed (3s -> 5s -> 10s -> 15s -> 30s -> 60s -> 120s -> 300s -> 3s)
    if data == "fwd_toggle_delay":
        cur_d = user_fwd_delay.get(user_id, 5)
        presets = [3, 5, 10, 15, 30, 60, 120, 300]
        if cur_d in presets:
            idx = presets.index(cur_d)
            next_d = presets[(idx + 1) % len(presets)]
        else:
            next_d = next((p for p in presets if p > cur_d), presets[0])
        user_fwd_delay[user_id] = next_d
        await event.edit(get_t(user_id, "fwd_link_success"), buttons=render_fwd_destination_menu(user_id))
        return

    # Open Custom Delay Setting Submenu
    if data == "fwd_custom_delay_input":
        user_state.setdefault(user_id, {})["stage"] = "awaiting_custom_delay"
        cur_d = user_fwd_delay.get(user_id, 5)
        custom_prompt = {
            "km": (
                "⏱ **កំណត់ល្បឿន Delay ផ្ញើសារ (Forwarding Delay Settings)**\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"👉 ល្បឿនបច្ចុប្បន្ន (Current)៖ `{cur_d}s` ({get_delay_label(user_id, cur_d)})\n\n"
                "💡 **ចុចរើសល្បឿនខាងក្រោម ឬវាយបញ្ចូលវិនាទីដែលចង់បាន (Custom Seconds)៖**\n"
                "*(ឧទាហរណ៍៖ វាយ `25` ឬ `45` ឬ `90` ចន្លោះពី 1 ដល់ 3600 វិនាទី)*"
            ),
            "en": (
                "⏱ **Forwarding Delay Settings**\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"👉 Current Delay: `{cur_d}s` ({get_delay_label(user_id, cur_d)})\n\n"
                "💡 **Click a preset below or send custom seconds directly:**\n"
                "*(Example: type `25` or `45` or `90`, between 1 - 3600 seconds)*"
            ),
            "zh": (
                "⏱ **转发延迟设置**\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"👉 当前延迟：`{cur_d}s` ({get_delay_label(user_id, cur_d)})\n\n"
                "💡 **点击下方预设或直接发送自定义秒数：**\n"
                "*(示例：输入 `25` 或 `45` 或 `90`，1 - 3600 秒之间)*"
            )
        }.get(user_lang.get(user_id, "km"), "Enter delay in seconds:")

        preset_btns = [
            [
                Button.inline("⚡ 3s", b"fwd_set_d_3"),
                Button.inline("🛡 5s", b"fwd_set_d_5"),
                Button.inline("🥷 10s", b"fwd_set_d_10")
            ],
            [
                Button.inline("⏳ 15s", b"fwd_set_d_15"),
                Button.inline("🕒 30s", b"fwd_set_d_30"),
                Button.inline("⏰ 60s (1m)", b"fwd_set_d_60")
            ],
            [
                Button.inline("⌛ 120s (2m)", b"fwd_set_d_120"),
                Button.inline("☕ 300s (5m)", b"fwd_set_d_300")
            ],
            [
                Button.inline(get_t(user_id, "btn_back_category"), b"fwd_back_to_modes")
            ]
        ]
        await event.edit(custom_prompt, buttons=preset_btns)
        return

    if data.startswith("fwd_set_d_"):
        new_d = int(data.split("_")[-1])
        user_fwd_delay[user_id] = new_d
        user_state.setdefault(user_id, {})["stage"] = "awaiting_fwd_mode_choice"
        await event.edit(get_t(user_id, "fwd_link_success"), buttons=render_fwd_destination_menu(user_id))
        return

    # ─── Export Live Only ZIP ───
    if data == "opt_export_live_zip":
        try:
            await event.answer()
        except Exception:
            pass
        last_check = user_last_check.get(user_id, {})
        live_files = last_check.get("live", [])
        valid_lives = [f for f in live_files if os.path.exists(f)]

        if not valid_lives:
            no_live_alert = {
                "km": "⚠️ មិនមាន Session Live សម្រាប់ទាញយកឡើយ",
                "en": "⚠️ No live sessions available to export",
                "zh": "⚠️ 没有存活的 Session 可供导出"
            }.get(user_lang.get(user_id, "km"), "No live sessions found")
            await event.answer(no_live_alert, alert=True)
            return

        user_dir = get_user_dir(user_id)
        zip_path = os.path.join(user_dir, f"Live_Sessions_{int(time.time())}.zip")

        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as z:
            for f in valid_lives:
                z.write(f, arcname=os.path.basename(f))
                json_p = find_paired_json(f)
                if json_p and os.path.exists(json_p):
                    z.write(json_p, arcname=os.path.basename(json_p))

        export_cap = {
            "km": f"📦 **ទាញយក Session Live រួចរាល់!**\nចំនួនសរុប `{len(valid_lives)}` គណនី",
            "en": f"📦 **Live Sessions Exported Successfully!**\nTotal: `{len(valid_lives)}` accounts",
            "zh": f"📦 **存活 Session 导出完成！**\n总计 `{len(valid_lives)}` 个账号"
        }.get(user_lang.get(user_id, "km"), f"Exported {len(valid_lives)} live sessions")

        await bot.send_file(
            user_id,
            zip_path,
            caption=export_cap,
            buttons=[[Button.inline(get_t(user_id, "btn_back_home"), b"opt_back_home")]]
        )
        try:
            os.remove(zip_path)
        except Exception:
            pass
        return

    # ─── Clean Dead Sessions ───
    if data == "opt_clean_dead_ssn":
        last_check = user_last_check.get(user_id, {})
        dead_files = last_check.get("dead", [])
        deleted_count = 0
        for df in dead_files:
            try:
                if os.path.exists(df):
                    os.remove(df)
                    deleted_count += 1
                json_p = find_paired_json(df)
                if json_p and os.path.exists(json_p):
                    os.remove(json_p)
            except Exception:
                pass

        user_last_check[user_id]["dead"] = []
        await event.answer(get_t(user_id, "clean_dead_done").format(count=deleted_count), alert=True)
        
        live_files = last_check.get("live", [])
        updated_btns = []
        if live_files:
            updated_btns.append([Button.inline(get_t(user_id, "btn_export_live_zip"), b"opt_export_live_zip")])
        updated_btns.append([Button.inline(get_t(user_id, "btn_back_home"), b"opt_back_home")])
        try:
            await event.edit(buttons=updated_btns)
        except Exception:
            pass
        return

    if data == "opt_run_created_now":
        current_batch_files = user_active_batch.get(user_id, [])
        valid_files = [f for f in current_batch_files if os.path.exists(f)]
        if not valid_files:
            await event.answer("⚠️ No newly created sessions found", alert=True)
            return
        
        user_dir = get_user_dir(user_id)
        batch_dir = os.path.join(user_dir, f"batch_{int(time.time()*1000)}")
        os.makedirs(batch_dir, exist_ok=True)
        for vf in valid_files:
            shutil.copy(vf, os.path.join(batch_dir, os.path.basename(vf)))
        
        status_msg = await event.respond(f"⚡ Processing `{len(valid_files)}` newly created sessions...")
        await process_buffered_files(user_id, valid_files, status_msg, batch_dir)
        return

    if data == "opt_zip_created":
        current_batch_files = user_active_batch.get(user_id, [])
        valid_files = [f for f in current_batch_files if os.path.exists(f)]

        if not valid_files:
            await event.answer("⚠️ No newly created sessions to export", alert=True)
            return

        user_dir = get_user_dir(user_id)
        zip_path = os.path.join(user_dir, f"New_Sessions_{int(time.time())}.zip")

        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as z:
            for f in valid_files:
                z.write(f, arcname=os.path.basename(f))
                json_pair = f.replace(".session", ".json")
                if os.path.exists(json_pair):
                    z.write(json_pair, arcname=os.path.basename(json_pair))

        user_active_batch[user_id] = []
        await bot.send_file(
            user_id,
            zip_path,
            caption=f"📦 **Newly Created Sessions Package**\nTotal `{len(valid_files)}` accounts (with paired .json files)",
            buttons=main_dashboard(user_id)
        )
        return

    if data == "opt_create_session":
        current = user_state.get(user_id, {})
        old_client = current.get("payload", {}).get("client")
        if old_client:
            await safe_disconnect(old_client)

        user_state[user_id] = {
            "action": "create_session",
            "stage": "awaiting_phone",
            "payload": {}
        }
        prompt_text, btns = render_create_session_prompt(user_id)
        await event.edit(prompt_text, buttons=btns)
        return

    if data == "opt_recreate_session":
        text, btns = render_recreate_session_menu(user_id)
        await event.edit(text, buttons=btns)
        return

    # ─── FORWARD MESSAGE FLOW (Uses Session Manager) ───
    if data == "opt_forward_msg":
        pending = user_pending_batch.pop(user_id, None)
        if pending and pending.get("file_paths"):
            b_dir = pending["batch_dir"]
            for fp in pending["file_paths"]:
                ext = os.path.splitext(fp)[1].lower()
                if ext in [".zip", ".rar"]:
                    await asyncio.to_thread(extract_archive_sync, fp, b_dir)

            user_dir = get_user_dir(user_id)
            fwd_dir = os.path.join(user_dir, "forward_sessions")
            os.makedirs(fwd_dir, exist_ok=True)
            uploaded_sessions = []
            for root, _, files in os.walk(b_dir):
                for f in files:
                    if f.endswith(".session") and os.path.getsize(os.path.join(root, f)) > 0:
                        src_ssn = os.path.join(root, f)
                        dst_ssn = os.path.join(fwd_dir, f)
                        if src_ssn != dst_ssn:
                            shutil.copy2(src_ssn, dst_ssn)
                        uploaded_sessions.append(dst_ssn)
                        src_json = find_paired_json(src_ssn)
                        if src_json and os.path.exists(src_json):
                            dst_json = os.path.join(fwd_dir, os.path.basename(src_json))
                            if src_json != dst_json:
                                shutil.copy2(src_json, dst_json)

            shutil.rmtree(b_dir, ignore_errors=True)
            if uploaded_sessions:
                user_state[user_id] = {
                    "action": "forward_msg",
                    "stage": "awaiting_fwd_link",
                    "payload": {"session_files": uploaded_sessions}
                }
                recv_ssn_msg = {
                    "km": f"✅ **ទទួលបាន `{len(uploaded_sessions)}` Session(s) និងរក្សាទុកក្នុង Forward Manager រួចរាល់!**\n\n👉 សូមផ្ញើតំណភ្ជាប់ (Link) នៃសារដែលចង់ Forward\nឧទាហរណ៍៖\n`https://t.me/c/1234567890/55` ឬ `https://t.me/groupname/123`",
                    "en": f"✅ **Received `{len(uploaded_sessions)}` Session(s) and saved to Forward Manager!**\n\n👉 Send the message link you want to forward\nExample:\n`https://t.me/c/1234567890/55` or `https://t.me/groupname/123`",
                    "zh": f"✅ **已接收 `{len(uploaded_sessions)}` 个 Session 并保存至转发管理器！**\n\n👉 请发送您要转发的消息链接\n例如：\n`https://t.me/c/1234567890/55` 或 `https://t.me/groupname/123`"
                }.get(user_lang.get(user_id, "km"), "Sessions received! Send message link:")
                await event.edit(recv_ssn_msg, buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_forward_msg")]])
                return

        local_sessions = get_all_local_sessions(user_id)

        user_state[user_id] = {
            "action": "forward_msg",
            "stage": "awaiting_fwd_source",
            "payload": {}
        }

        btns = [
            [Button.inline(get_t(user_id, "btn_use_local").format(count=len(local_sessions)), b"fwd_manage_local")],
            [Button.inline(get_t(user_id, "btn_upload_new"), b"fwd_upload_new")],
            [Button.inline(get_t(user_id, "btn_back_category"), b"opt_back_home")]
        ]

        await event.edit(get_t(user_id, "fwd_menu_title"), buttons=btns)
        return

    if data == "fwd_manage_local":
        await render_session_selection(user_id, event, page=0)
        return

    if data == "fwd_back_to_modes":
        await event.edit(get_t(user_id, "fwd_link_success"), buttons=render_fwd_destination_menu(user_id))
        return

    if data.startswith("ssn_page_"):
        pg = int(data.split("_")[-1])
        await render_session_selection(user_id, event, page=pg)
        return

    if data.startswith("grp_page_"):
        pg = int(data.split("_")[-1])
        await render_group_selection(user_id, event, page=pg)
        return

    if data.startswith("tgl_ssn_"):
        idx = int(data.split("_")[-1])
        payload = user_state.setdefault(user_id, {}).setdefault("payload", {})
        all_s = payload.get("all_sessions", [])
        if idx < len(all_s):
            target_path = all_s[idx]
            selected = payload.get("selected_sessions", set())
            if target_path in selected:
                selected.remove(target_path)
            else:
                selected.add(target_path)
            payload["selected_sessions"] = selected
            await render_session_selection(user_id, event, page=payload.get("ssn_page", 0))
        return

    if data.startswith("del_ssn_"):
        idx = int(data.split("_")[-1])
        payload = user_state.setdefault(user_id, {}).setdefault("payload", {})
        all_s = payload.get("all_sessions", [])
        if idx < len(all_s):
            target_path = all_s[idx]
            try:
                if os.path.exists(target_path):
                    os.remove(target_path)
                base = os.path.splitext(target_path)[0]
                json_p = f"{base}.json"
                if os.path.exists(json_p):
                    os.remove(json_p)
                del_msg = {
                    "km": "🗑️ បានលុប Session រួចរាល់!",
                    "en": "🗑️ Deleted successfully!",
                    "zh": "🗑️ 删除成功！"
                }.get(user_lang.get(user_id, "km"), "Deleted!")
                await event.answer(del_msg, alert=False)
            except Exception as e:
                await event.answer(f"❌ Error: {e}", alert=True)
            
            payload["all_sessions"] = get_all_local_sessions(user_id)
            if "selected_sessions" in payload:
                payload["selected_sessions"] = {s for s in payload["selected_sessions"] if os.path.exists(s)}
            await render_session_selection(user_id, event, page=payload.get("ssn_page", 0))
        return

    if data == "ssn_select_all":
        payload = user_state.setdefault(user_id, {}).setdefault("payload", {})
        payload["selected_sessions"] = set(payload.get("all_sessions", []))
        await render_session_selection(user_id, event, page=payload.get("ssn_page", 0))
        return

    if data == "ssn_unselect_all":
        payload = user_state.setdefault(user_id, {}).setdefault("payload", {})
        payload["selected_sessions"] = set()
        await render_session_selection(user_id, event, page=payload.get("ssn_page", 0))
        return

    if data == "ssn_confirm_forward":
        payload = user_state.setdefault(user_id, {}).setdefault("payload", {})
        selected = list(payload.get("selected_sessions", []))
        if not selected:
            sel_warn = {
                "km": "⚠️ សូមជ្រើសរើស Session យ៉ាងហោចណាស់មួយ!",
                "en": "⚠️ Please select at least one session!",
                "zh": "⚠️ 请至少选择一个 Session！"
            }.get(user_lang.get(user_id, "km"), "Select a session")
            await event.answer(sel_warn, alert=True)
            return

        payload["session_files"] = selected
        user_state[user_id]["stage"] = "awaiting_fwd_link"
        await event.edit(
            get_t(user_id, "fwd_select_source_msg").format(count=len(selected)),
            buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"fwd_manage_local")]]
        )
        return

    if data == "fwd_upload_new":
        user_state.setdefault(user_id, {})["stage"] = "awaiting_fwd_session_upload"
        upload_prompt = {
            "km": "📤 **សូមផ្ញើឯកសារ Session ឬ ZIP/RAR នៃគណនីរបស់អ្នក៖**",
            "en": "📤 **Please upload your `.session` or `.zip`/`.rar` accounts:**",
            "zh": "📤 **请发送您的 `.session` 文件或 `.zip`/`.rar` 压缩包：**"
        }.get(user_lang.get(user_id, "km"), "Upload session file:")
        await event.edit(
            upload_prompt,
            buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_forward_msg")]]
        )
        return

    if data == "fwd_mode_custom":
        user_state.setdefault(user_id, {})["stage"] = "awaiting_target_groups"
        await event.edit(
            get_t(user_id, "fwd_custom_prompt"),
            buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"fwd_back_to_modes")]]
        )
        return

    if data == "fwd_mode_all":
        wait_all = {
            "km": "⏳ កំពុងទាញយក Group ទាំងអស់ និងរៀបចំ Bulk Forward...",
            "en": "⏳ Fetching all groups and preparing bulk forward...",
            "zh": "⏳ 正在检索所有群组并准备批量转发..."
        }.get(user_lang.get(user_id, "km"), "Preparing forward...")
        status_msg = await event.respond(wait_all)
        await execute_forwarding(user_id, status_msg, mode="all")
        return

    if data == "fwd_mode_select":
        wait_fetch = {
            "km": "⏳ កំពុងទាញយកបញ្ជី Group ដែលមានក្នុងគណនី...",
            "en": "⏳ Fetching group list from accounts...",
            "zh": "⏳ 正在获取账号内的群组列表..."
        }.get(user_lang.get(user_id, "km"), "Fetching groups...")
        await event.edit(wait_fetch)
        await render_group_selection(user_id, event, page=0)
        return

    if data.startswith("toggle_grp_"):
        grp_id = int(data.split("_")[-1])
        payload = user_state.setdefault(user_id, {}).setdefault("payload", {})
        selected = payload.setdefault("selected_groups", set())
        if grp_id in selected:
            selected.remove(grp_id)
        else:
            selected.add(grp_id)
        await render_group_selection(user_id, event, page=payload.get("grp_page", 0))
        return

    if data == "fwd_execute_selected":
        selected = user_state.setdefault(user_id, {}).setdefault("payload", {}).get("selected_groups", set())
        if not selected:
            grp_warn = {
                "km": "⚠️ សូមជ្រើសរើស Group យ៉ាងហោចណាស់មួយ!",
                "en": "⚠️ Please select at least one group!",
                "zh": "⚠️ 请至少勾选一个群组！"
            }.get(user_lang.get(user_id, "km"), "Select a group")
            await event.answer(grp_warn, alert=True)
            return
        wait_sel = {
            "km": "⏳ កំពុងចាប់ផ្តើម Bulk Forward ទៅកាន់ Groups ដែលបានរើស...",
            "en": "⏳ Starting forward to selected groups...",
            "zh": "⏳ 正在启动向所选群组的批量转发..."
        }.get(user_lang.get(user_id, "km"), "Starting forward...")
        status_msg = await event.respond(wait_sel)
        await execute_forwarding(user_id, status_msg, mode="selected")
        return

    # ─── Direct Actions & Recreate 2FA Handlers ───
    if data == "opt_recreate_old_to_new":
        user_state[user_id] = {"action": "opt_recreate_old_to_new", "stage": "awaiting_session", "payload": {}}
        user_default_2fa.pop(user_id, None)
        user_new_2fa_mode.pop(user_id, None)
        user_new_2fa_pwd.pop(user_id, None)
        user_recreate_pending.pop(user_id, None)

        pending = user_pending_batch.pop(user_id, None)
        if pending and pending.get("file_paths"):
            s_msg = pending.get("status_msg") or await event.respond("⚡ Processing recreation...")
            await process_buffered_files(user_id, pending["file_paths"], s_msg, pending["batch_dir"])
            return

        prompt_text, btns = render_recreate_prompt(user_id)
        await event.edit(prompt_text, buttons=btns)
        return

    if data == "recreate_set_2fa":
        user_state[user_id] = {
            "action": "opt_recreate_old_to_new",
            "stage": "awaiting_recreate_2fa",
            "payload": {}
        }
        await event.edit(
            get_t(user_id, "recreate_2fa_prompt"),
            buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_recreate_old_to_new")]]
        )
        return

    if data == "recreate_clear_2fa":
        user_default_2fa.pop(user_id, None)
        await event.answer(get_t(user_id, "recreate_2fa_cleared"), alert=False)
        prompt_text, btns = render_recreate_prompt(user_id)
        try:
            await event.edit(prompt_text, buttons=btns)
        except Exception:
            pass
        return

    if data == "recreate_choose_keep_2fa":
        try:
            await event.delete()
        except Exception:
            pass
        user_new_2fa_mode[user_id] = "keep"
        user_new_2fa_pwd.pop(user_id, None)
        await resume_pending_recreation(user_id, event)
        return

    if data == "recreate_choose_remove_2fa":
        try:
            await event.delete()
        except Exception:
            pass
        user_new_2fa_mode[user_id] = "remove"
        user_new_2fa_pwd.pop(user_id, None)
        await resume_pending_recreation(user_id, event)
        return

    if data == "recreate_choose_new_2fa":
        user_state[user_id] = {
            "action": "opt_recreate_old_to_new",
            "stage": "awaiting_interactive_new_2fa",
            "payload": {}
        }
        await event.edit(
            get_t(user_id, "prompt_enter_new_2fa"),
            buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_recreate_old_to_new")]]
        )
        return

    if data == "recreate_menu_new_2fa_choices":
        title = get_t(user_id, "choose_new_2fa_menu_title")
        btns = [
            [Button.inline(get_t(user_id, "btn_keep_old_2fa"), b"recreate_set_mode_keep")],
            [Button.inline(get_t(user_id, "btn_create_new_2fa"), b"recreate_set_mode_new")],
            [Button.inline(get_t(user_id, "btn_remove_2fa_opt"), b"recreate_set_mode_remove")],
            [Button.inline(get_t(user_id, "btn_back_category"), b"opt_recreate_old_to_new")]
        ]
        await event.edit(title, buttons=btns)
        return

    if data == "recreate_set_mode_keep":
        user_new_2fa_mode[user_id] = "keep"
        user_new_2fa_pwd.pop(user_id, None)
        prompt_text, btns = render_recreate_prompt(user_id)
        try:
            await event.edit(prompt_text, buttons=btns)
        except Exception:
            pass
        return

    if data == "recreate_set_mode_remove":
        user_new_2fa_mode[user_id] = "remove"
        user_new_2fa_pwd.pop(user_id, None)
        prompt_text, btns = render_recreate_prompt(user_id)
        try:
            await event.edit(prompt_text, buttons=btns)
        except Exception:
            pass
        return

    if data == "recreate_set_mode_new":
        user_state[user_id] = {
            "action": "opt_recreate_old_to_new",
            "stage": "awaiting_menu_new_2fa",
            "payload": {}
        }
        await event.edit(
            get_t(user_id, "prompt_enter_new_2fa"),
            buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_recreate_old_to_new")]]
        )
        return

    # ─── RENAME FILE ZIP FLOW ───
    if data == "opt_rename_zip":
        try:
            await event.answer()
        except Exception:
            pass
        pending = user_pending_batch.pop(user_id, None)
        user_dir = get_user_dir(user_id)
        rename_dir = os.path.join(user_dir, "rename_staging")
        os.makedirs(rename_dir, exist_ok=True)

        found_zip = None
        if pending and pending.get("file_paths"):
            for fp in pending["file_paths"]:
                if fp.lower().endswith(".zip") and os.path.exists(fp):
                    found_zip = fp
                    break

        if found_zip:
            dest_zip = os.path.join(rename_dir, os.path.basename(found_zip))
            if found_zip != dest_zip:
                shutil.copy2(found_zip, dest_zip)
            user_state[user_id] = {
                "action": "rename_zip",
                "stage": "awaiting_new_name_after_file",
                "payload": {
                    "zip_path": dest_zip,
                    "orig_name": os.path.basename(found_zip)
                }
            }
            orig_n = os.path.basename(found_zip)
            prompt_name_after = {
                "km": (
                    f"📁 **ទទួលបាន File ZIP៖** `{orig_n}`\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    "✏️ **សូមវាយផ្ញើឈ្មោះថ្មីដែលអ្នកចង់ដាក់ (ឧទាហរណ៍៖ `Accounts_VIP`)៖**"
                ),
                "en": (
                    f"📁 **Received ZIP File:** `{orig_n}`\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    "✏️ **Please send the new file name as text (Example: `Accounts_VIP`):**"
                ),
                "zh": (
                    f"📁 **已接收 ZIP 文件：** `{orig_n}`\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    "✏️ **请发送您要重命名的新文件名（例如：`Accounts_VIP`）：**"
                )
            }.get(user_lang.get(user_id, "km"), "Send new ZIP name:")
            await event.edit(prompt_name_after, buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_back_home")]])
            return

        user_state[user_id] = {
            "action": "rename_zip",
            "stage": "awaiting_new_name_first",
            "payload": {
                "rename_dir": rename_dir
            }
        }
        prompt_rename = {
            "km": (
                "🏷️ **មុខងារប្តូរឈ្មោះ File ZIP (Rename File ZIP)**\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "💡 **របៀបប្រើប្រាស់ងាយៗ (Simple Steps):**\n"
                "1️⃣ សូមវាយផ្ញើ **ឈ្មោះថ្មី** ដែលអ្នកចង់ដាក់មកទីនេះ (ឧទាហរណ៍៖ `Accounts_VIP` ឬ `Sessions_Batch1`)\n"
                "2️⃣ បន្ទាប់មក ផ្ញើ File `.zip` ចូលមក Bot នឹងប្តូរឈ្មោះ និងផ្ញើត្រឡប់ទៅវិញភ្លាមៗ!\n\n"
                "*(ឬអ្នកអាចផ្ញើ File `.zip` ចូលមកផ្ទាល់ឥឡូវនេះក៏បាន)*\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "👉 **សូមវាយបញ្ចូលឈ្មោះថ្មីជាអក្សរ ឬផ្ញើ File .zip មកឥឡូវនេះ៖**"
            ),
            "en": (
                "🏷️ **Rename File ZIP**\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "💡 **Simple Steps:**\n"
                "1️⃣ Send your **new desired name** as text (Example: `Accounts_VIP` or `Sessions_Batch1`)\n"
                "2️⃣ Then upload your `.zip` file, and the bot will rename and return it instantly!\n\n"
                "*(Or you can upload your `.zip` file directly right now)*\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "👉 **Send new name as text or upload .zip file now:**"
            ),
            "zh": (
                "🏷️ **重命名 ZIP 压缩包 (Rename File ZIP)**\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "💡 **使用说明：**\n"
                "1️⃣ 请在此发送您想要设置的 **新文件名称**（例如：`Accounts_VIP` 或 `Sessions_Batch1`）\n"
                "2️⃣ 随后发送您的 `.zip` 压缩包，Bot 将立即为您重命名并回传！\n\n"
                "*(您也可以现在直接上传您的 `.zip` 文件)*\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "👉 **请发送新名称或直接上传 .zip 文件：**"
            )
        }.get(user_lang.get(user_id, "km"), "Rename ZIP Prompt")
        await event.edit(prompt_rename, buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_back_home")]])
        return

    # ─── MERGE FILES FLOW ───
    if data == "opt_merge_files":
        try:
            await event.answer()
        except Exception:
            pass
        pending = user_pending_batch.pop(user_id, None)
        user_dir = get_user_dir(user_id)
        merge_dir = os.path.join(user_dir, "merge_staging")
        os.makedirs(merge_dir, exist_ok=True)

        user_state[user_id] = {
            "action": "merge_files",
            "stage": "collecting",
            "payload": {"merge_dir": merge_dir}
        }

        if pending and pending.get("file_paths"):
            wait_m = pending.get("status_msg") or await event.respond("⚡ Staging uploaded files for merge...")
            ssn_cnt, json_cnt = await asyncio.to_thread(import_into_merge_staging, pending["file_paths"], merge_dir)
            shutil.rmtree(pending["batch_dir"], ignore_errors=True)
            card_text, card_btns = render_merge_card(user_id, ssn_cnt, json_cnt)
            try:
                await wait_m.edit(card_text, buttons=card_btns)
            except Exception:
                await event.respond(card_text, buttons=card_btns)
            return

        ssn_cnt, json_cnt = get_merge_staging_counts(merge_dir)
        if ssn_cnt > 0 or json_cnt > 0:
            card_text, card_btns = render_merge_card(user_id, ssn_cnt, json_cnt)
            await event.edit(card_text, buttons=card_btns)
            return

        prompt_merge = {
            "km": (
                "📦 **មុខងារបញ្ចូល File គ្នា (Merge Files / ZIPs)**\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "📥 **សូមផ្ញើ File `.zip`, `.session` ឬ `.json` ចូលមក៖**\n"
                "• អ្នកអាចផ្ញើ File ZIP ច្រើន ឬ Session រាយៗ ដើម្បីច្របាច់បញ្ចូលគ្នាជា ZIP តែមួយ!\n"
                "• អាចផ្ញើបន្តបន្ទាប់គ្នាបានតាមចិត្ត។\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            ),
            "en": (
                "📦 **Merge Files / ZIPs**\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "📥 **Upload `.zip`, `.session` or `.json` files:**\n"
                "• Upload multiple ZIP files or loose sessions to merge into one single ZIP!\n"
                "• You can upload continuously in multiple messages.\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            ),
            "zh": (
                "📦 **合并文件 / ZIP (Merge Files)**\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "📥 **请发送 `.zip`、`.session` 或 `.json` 文件：**\n"
                "• 支持发送多个 ZIP 压缩包或散装 Session 合并为单个 ZIP！\n"
                "• 支持分多次连续上传文件。\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            )
        }.get(user_lang.get(user_id, "km"), "Merge Files Prompt")
        await event.edit(prompt_merge, buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_back_home")]])
        return

    if data == "merge_add_more":
        try:
            await event.answer()
        except Exception:
            pass
        user_dir = get_user_dir(user_id)
        merge_dir = os.path.join(user_dir, "merge_staging")
        os.makedirs(merge_dir, exist_ok=True)
        user_state[user_id] = {
            "action": "merge_files",
            "stage": "collecting",
            "payload": {"merge_dir": merge_dir}
        }
        ssn_count, json_count = get_merge_staging_counts(merge_dir)
        prompt_more = {
            "km": (
                "📥 **សូមផ្ញើ File `.zip`, `.session` ឬ `.json` បន្ថែមទៀតមក...**\n\n"
                f"💡 បច្ចុប្បន្នមាន `{ssn_count}` Sessions ក្នុងបញ្ជីរួចរាល់។ ផ្ញើ File បន្ថែមទៀតឥឡូវនេះ!"
            ),
            "en": (
                "📥 **Please send more `.zip`, `.session` or `.json` files...**\n\n"
                f"💡 Currently `{ssn_count}` sessions staged. Upload more files now!"
            ),
            "zh": (
                "📥 **请继续发送更多 `.zip`、`.session` 或 `.json` 文件...**\n\n"
                f"💡 当前已有 `{ssn_count}` 个 Session 准备就绪。请继续上传！"
            )
        }.get(user_lang.get(user_id, "km"), "Upload more files...")
        btns = [
            [Button.inline(get_t(user_id, "btn_merge_now"), b"merge_execute_now")],
            [Button.inline(get_t(user_id, "btn_cancel"), b"merge_cancel")]
        ]
        await event.edit(prompt_more, buttons=btns)
        return

    if data == "merge_execute_now":
        try:
            await event.answer()
        except Exception:
            pass
        user_dir = get_user_dir(user_id)
        merge_dir = os.path.join(user_dir, "merge_staging")
        ssn_count, json_count = get_merge_staging_counts(merge_dir)
        all_staged = [f for root, _, files in os.walk(merge_dir) for f in files if not f.startswith("_temp_")]
        if not all_staged:
            no_files_alert = {
                "km": "⚠️ មិនទាន់មាន File .session ឬ .zip ណាត្រូវបាន Upload ទេ!",
                "en": "⚠️ No files uploaded yet to merge!",
                "zh": "⚠️ 暂未上传任何需要合并的文件！"
            }.get(user_lang.get(user_id, "km"), "No files to merge!")
            await event.answer(no_files_alert, alert=True)
            return

        wait_msg = {
            "km": f"⏳ កំពុងច្របាច់បញ្ចូល `{len(all_staged)}` ឯកសារជា ZIP តែមួយ... សូមរង់ចាំបន្តិច",
            "en": f"⏳ Merging `{len(all_staged)}` files into a single ZIP... Please wait",
            "zh": f"⏳ 正在合并 `{len(all_staged)}` 个文件为单个 ZIP... 请稍候"
        }.get(user_lang.get(user_id, "km"), "Merging files...")
        await event.edit(wait_msg)

        timestamp_str = time.strftime("%Y%m%d_%H%M%S")
        zip_filename = f"Merged_Sessions_{timestamp_str}_{ssn_count}acc.zip"
        zip_path = os.path.join(user_dir, zip_filename)

        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for root, _, files in os.walk(merge_dir):
                for f in files:
                    if f.startswith("_temp_"):
                        continue
                    full_p = os.path.join(root, f)
                    zf.write(full_p, arcname=f)

        file_size_mb = round(os.path.getsize(zip_path) / (1024 * 1024), 2)
        caption = {
            "km": (
                "🎉 **បញ្ចូលឯកសារជោគជ័យ (Merge Completed)!**\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"📦 **ឈ្មោះកញ្ចប់:** `{zip_filename}`\n"
                f"👥 **ចំនួន Session សរុប:** `{ssn_count}` គណនី\n"
                f"📋 **ចំនួន JSON សរុប:** `{json_count}` ឯកសារ\n"
                f"💾 **ទំហំ File ZIP:** `{file_size_mb} MB`\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "✨ ឯកសារទាំងអស់ត្រូវបានច្របាច់បញ្ចូលគ្នាជា ZIP តែមួយរួចរាល់ អាចទាញយកទៅប្រើប្រាស់បានភ្លាមៗ!"
            ),
            "en": (
                "🎉 **Merge Completed Successfully!**\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"📦 **Package Name:** `{zip_filename}`\n"
                f"👥 **Total Sessions:** `{ssn_count}` accounts\n"
                f"📋 **Total JSONs:** `{json_count}` files\n"
                f"💾 **ZIP File Size:** `{file_size_mb} MB`\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "✨ All files merged into a clean standalone ZIP archive!"
            ),
            "zh": (
                "🎉 **文件合并圆满成功 (Merge Completed)！**\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"📦 **压缩包名称：** `{zip_filename}`\n"
                f"👥 **Session 总数：** `{ssn_count}` 个\n"
                f"📋 **JSON 总数：** `{json_count}` 个\n"
                f"💾 **ZIP 文件大小：** `{file_size_mb} MB`\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "✨ 全部账号文件已合并为单个 ZIP 压缩包，可立即下载使用！"
            )
        }.get(user_lang.get(user_id, "km"), "Merge completed successfully!")

        try:
            await event.delete()
        except Exception:
            pass
        await bot.send_file(
            user_id,
            zip_path,
            caption=caption,
            buttons=main_dashboard(user_id)
        )
        logging.info(f"[TASK] 📦 User {user_id} merged {ssn_count} sessions into '{zip_filename}' ({file_size_mb} MB)")

        shutil.rmtree(merge_dir, ignore_errors=True)
        user_state.pop(user_id, None)
        try:
            os.remove(zip_path)
        except Exception:
            pass
        return

    if data == "merge_cancel":
        try:
            await event.answer()
        except Exception:
            pass
        logging.info(f"[TASK] ❌ User {user_id} cancelled merge operation.")
        user_dir = get_user_dir(user_id)
        merge_dir = os.path.join(user_dir, "merge_staging")
        shutil.rmtree(merge_dir, ignore_errors=True)
        user_state.pop(user_id, None)
        cancel_msg = {
            "km": "❌ **បានបោះបង់ការបញ្ចូល File រួចរាល់!**",
            "en": "❌ **Merge operation cancelled.**",
            "zh": "❌ **已取消文件合并。**"
        }.get(user_lang.get(user_id, "km"), "Merge cancelled.")
        await event.edit(cancel_msg, buttons=main_dashboard(user_id))
        return

    cur_lang = user_lang.get(user_id, "km")
    lang_map = INSTRUCTIONS_MAP.get(cur_lang, INSTRUCTIONS_MAP["km"])
    if data in lang_map:
        title, msg = lang_map[data]
        user_state[user_id] = {"action": data, "stage": "awaiting_session", "payload": {}}

        pending = user_pending_batch.pop(user_id, None)
        if pending and pending.get("file_paths"):
            s_msg = pending.get("status_msg") or await event.respond(f"⚡ Processing {len(pending['file_paths'])} file(s)...")
            await process_buffered_files(user_id, pending["file_paths"], s_msg, pending["batch_dir"])
            return

        btns = [[Button.inline(get_t(user_id, "btn_back_category"), b"opt_back_home")]]
        await event.edit(f"🛠️ **{title}**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n{msg}", buttons=btns)
        return

    if data == "opt_add_2fa":
        pending = user_pending_batch.pop(user_id, None)
        user_state[user_id] = {
            "action": "opt_add_2fa",
            "stage": "awaiting_password",
            "payload": {"pending_batch": pending} if pending else {}
        }
        prompt_2fa = {
            "km": "➕ **កំណត់ពាក្យសម្ងាត់ 2FA**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\nសូមផ្ញើពាក្យសម្ងាត់ថ្មីជាអក្សរ៖",
            "en": "➕ **Set 2FA Password**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\nSend the new password as text:",
            "zh": "➕ **设置/修改 2FA 密码**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n请发送您要设置的新密码："
        }.get(user_lang.get(user_id, "km"), "Send new 2FA password:")
        await event.edit(prompt_2fa, buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_back_home")]])
        return

    if data == "opt_remove_2fa":
        pending = user_pending_batch.pop(user_id, None)
        user_state[user_id] = {
            "action": "opt_remove_2fa",
            "stage": "awaiting_password",
            "payload": {"pending_batch": pending} if pending else {}
        }
        prompt_rm_2fa = {
            "km": "❌ **លុបពាក្យសម្ងាត់ 2FA**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\nសូមផ្ញើពាក្យសម្ងាត់ 2FA បច្ចុប្បន្នជាអក្សរ៖",
            "en": "❌ **Remove 2FA Password**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\nSend your current 2FA password as text:",
            "zh": "❌ **删除 2FA 密码**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n请发送该账号当前的 2FA 密码："
        }.get(user_lang.get(user_id, "km"), "Send current 2FA password:")
        await event.edit(prompt_rm_2fa, buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_back_home")]])
        return

    if data == "opt_update_name":
        pending = user_pending_batch.pop(user_id, None)
        user_state[user_id] = {
            "action": "opt_update_name",
            "stage": "awaiting_name",
            "payload": {"pending_batch": pending} if pending else {}
        }
        prompt_name = {
            "km": "✏️ **ប្ដូរឈ្មោះគណនី**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\nសូមផ្ញើឈ្មោះថ្មីតាមទម្រង់៖\n`FirstName LastName`",
            "en": "✏️ **Rename Account**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\nSend name format:\n`FirstName LastName`",
            "zh": "✏️ **批量修改昵称**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n请发送新昵称格式：\n`姓 名` 或 `单个昵称`"
        }.get(user_lang.get(user_id, "km"), "Send new name:")
        await event.edit(prompt_name, buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_back_home")]])
        return

    if data == "opt_update_photo":
        pending = user_pending_batch.pop(user_id, None)
        user_state[user_id] = {
            "action": "opt_update_photo",
            "stage": "awaiting_photo",
            "payload": {"pending_batch": pending} if pending else {}
        }
        prompt_photo = {
            "km": "🖼️ **ប្ដូររូប Profile**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\nសូមផ្ញើរូបភាព (Photo/Image) សម្រាប់ដាក់ Profile៖",
            "en": "🖼️ **Set Profile Photo**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\nUpload the image file for your profile:",
            "zh": "🖼️ **批量修改头像**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n请发送您要设置为头像的图片文件："
        }.get(user_lang.get(user_id, "km"), "Upload avatar image:")
        await event.edit(prompt_photo, buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_back_home")]])
        return

# ─── Text & Photo Interactions Handler ───

@bot.on(events.NewMessage(incoming=True, func=lambda e: e.is_private and not e.document))
async def handle_text_interactions(event):
    if getattr(event, 'out', False):
        return
    user_id = event.sender_id

    sender = await event.get_sender()
    fn = getattr(sender, 'first_name', '') or ''
    ln = getattr(sender, 'last_name', '') or ''
    un = getattr(sender, 'username', '') or ''
    record_user(user_id, fn, ln, un)
    if event.raw_text and not event.raw_text.startswith("/start"):
        logging.info(f"[USER] 💬 User {user_id} (@{un or 'None'}): {event.raw_text[:45]}")

    allowed, err_key = check_user_access(user_id)
    if not allowed and not is_admin(user_id):
        if err_key == "private_access_alert":
            await event.respond(get_t(user_id, err_key).format(user_id=user_id))
        else:
            await event.respond(get_t(user_id, err_key))
        return

    state = user_state.get(user_id)
    if not state:
        return

    if event.photo:
        stage = state.get("stage")
        if stage == "awaiting_photo":
            user_dir = get_user_dir(user_id)
            photo_path = os.path.join(user_dir, f"avatar_{int(time.time())}.jpg")
            await event.download_media(file=photo_path)
            state.setdefault("payload", {})["photo_path"] = photo_path
            state["stage"] = "awaiting_session"

            pending = state.get("payload", {}).get("pending_batch")
            if pending and pending.get("file_paths"):
                status_msg = pending.get("status_msg") or await event.respond("⚡ Processing batch with new profile photo...")
                await process_buffered_files(user_id, pending["file_paths"], status_msg, pending["batch_dir"])
                return

            photo_recv_msg = {
                "km": "✅ **ទទួលបានរូបភាពជោគជ័យ!**\nឥឡូវសូមផ្ញើ `.session` ឬ `.zip` / `.rar` ដើម្បីអនុវត្ត៖",
                "en": "✅ **Photo Received!**\nNow upload `.session` or `.zip` / `.rar` to apply:",
                "zh": "✅ **成功接收头像图片！**\n现在请发送 `.session` 或 `.zip` / `.rar` 账号文件："
            }.get(user_lang.get(user_id, "km"), "Photo saved! Upload session files:")
            await event.respond(photo_recv_msg, buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_back_home")]])
            return

        if stage == "adm_awaiting_broadcast":
            if not is_admin(user_id):
                return
            user_dir = get_user_dir(user_id)
            photo_path = os.path.join(user_dir, f"broadcast_{int(time.time())}.jpg")
            await event.download_media(file=photo_path)
            payload = state.setdefault("payload", {})
            payload["broadcast_media_path"] = photo_path
            payload["broadcast_text"] = event.text or event.raw_text or ""

            cfg = load_admin_config()
            total_u = len(cfg.get("all_users", {}))
            preview_prompt = get_t(user_id, "adm_broadcast_preview").format(total=total_u)

            await event.respond(
                f"{preview_prompt}\n\n🖼️ **Photo Attachment:** Included\n📝 **Caption:** {payload['broadcast_text'] or '*(No caption)*'}",
                buttons=[
                    [
                        Button.inline(get_t(user_id, "btn_confirm_broadcast"), b"adm_confirm_broadcast"),
                        Button.inline(get_t(user_id, "btn_cancel_broadcast"), b"adm_panel")
                    ]
                ]
            )
            return

    if event.text and not event.text.startswith("/"):
        stage = state.get("stage")
        payload = state.setdefault("payload", {})

        # ─── ADMIN STAGES ───
        if stage == "adm_awaiting_broadcast":
            if not is_admin(user_id):
                return
            b_text = event.text.strip()
            payload["broadcast_text"] = b_text
            cfg = load_admin_config()
            total_u = len(cfg.get("all_users", {}))
            preview_prompt = get_t(user_id, "adm_broadcast_preview").format(total=total_u)
            await event.respond(
                f"{preview_prompt}\n\n📝 **Message Preview:**\n{b_text}",
                buttons=[
                    [
                        Button.inline(get_t(user_id, "btn_confirm_broadcast"), b"adm_confirm_broadcast"),
                        Button.inline(get_t(user_id, "btn_cancel_broadcast"), b"adm_panel")
                    ]
                ]
            )
            return

        elif stage == "adm_awaiting_add_whitelist":
            if not is_admin(user_id):
                return
            raw_ids = re.findall(r"\d+", event.text)
            if not raw_ids:
                await event.respond("❌ **Please provide valid numeric User ID(s).**", buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_whitelist_menu")]])
                return
            cfg = load_admin_config()
            wh = cfg.setdefault("whitelist_users", [])
            added = []
            for rid in raw_ids:
                uid = int(rid)
                if uid not in wh:
                    wh.append(uid)
                    added.append(uid)
            save_admin_config(cfg)
            user_state.pop(user_id, None)
            await event.respond(f"✅ **Added `{len(added)}` user(s) to Whitelist!**", buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_whitelist_menu")]])
            return

        elif stage == "adm_awaiting_del_whitelist":
            if not is_admin(user_id):
                return
            raw_ids = re.findall(r"\d+", event.text)
            if not raw_ids:
                await event.respond("❌ **Please provide valid numeric User ID(s).**", buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_whitelist_menu")]])
                return
            cfg = load_admin_config()
            wh = cfg.setdefault("whitelist_users", [])
            removed = []
            for rid in raw_ids:
                uid = int(rid)
                if uid in wh:
                    wh.remove(uid)
                    removed.append(uid)
            save_admin_config(cfg)
            user_state.pop(user_id, None)
            await event.respond(f"✅ **Removed `{len(removed)}` user(s) from Whitelist!**", buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_whitelist_menu")]])
            return

        elif stage == "adm_awaiting_ban_user":
            if not is_admin(user_id):
                return
            raw_ids = re.findall(r"\d+", event.text)
            if not raw_ids:
                await event.respond("❌ **Please provide valid numeric User ID(s).**", buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_banned_menu")]])
                return
            cfg = load_admin_config()
            banned = cfg.setdefault("banned_users", [])
            added = []
            for rid in raw_ids:
                uid = int(rid)
                if uid not in banned:
                    banned.append(uid)
                    added.append(uid)
            save_admin_config(cfg)
            user_state.pop(user_id, None)
            await event.respond(f"🚫 **Banned `{len(added)}` user(s)!**", buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_banned_menu")]])
            return

        elif stage == "adm_awaiting_unban_user":
            if not is_admin(user_id):
                return
            raw_ids = re.findall(r"\d+", event.text)
            if not raw_ids:
                await event.respond("❌ **Please provide valid numeric User ID(s).**", buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_banned_menu")]])
                return
            cfg = load_admin_config()
            banned = cfg.setdefault("banned_users", [])
            removed = []
            for rid in raw_ids:
                uid = int(rid)
                if uid in banned:
                    banned.remove(uid)
                    removed.append(uid)
            save_admin_config(cfg)
            user_state.pop(user_id, None)
            await event.respond(f"✅ **Unbanned `{len(removed)}` user(s)!**", buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_banned_menu")]])
            return

        elif stage == "adm_awaiting_add_admin":
            if not is_admin(user_id):
                return
            raw_ids = re.findall(r"\d+", event.text)
            if not raw_ids:
                await event.respond("❌ **Please provide a valid numeric User ID.**", buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_admins_menu")]])
                return
            cfg = load_admin_config()
            admins = cfg.setdefault("admin_ids", [])
            added = []
            for rid in raw_ids:
                uid = int(rid)
                if uid not in admins:
                    admins.append(uid)
                    added.append(uid)
            save_admin_config(cfg)
            user_state.pop(user_id, None)
            await event.respond(f"👑 **Promoted `{len(added)}` user(s) to Admin!**", buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_admins_menu")]])
            return

        elif stage == "adm_awaiting_del_admin":
            if not is_admin(user_id):
                return
            raw_ids = re.findall(r"\d+", event.text)
            if not raw_ids:
                await event.respond("❌ **Please provide a valid numeric User ID.**", buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_admins_menu")]])
                return
            cfg = load_admin_config()
            admins = cfg.setdefault("admin_ids", [])
            removed = []
            for rid in raw_ids:
                uid = int(rid)
                if uid in admins:
                    if len(admins) <= 1 and uid == user_id:
                        await event.respond("⚠️ **You cannot remove the only remaining Admin.**", buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_admins_menu")]])
                        return
                    admins.remove(uid)
                    removed.append(uid)
            save_admin_config(cfg)
            user_state.pop(user_id, None)
            await event.respond(f"🗑️ **Demoted `{len(removed)}` admin(s)!**", buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_admins_menu")]])
            return

        elif stage == "adm_awaiting_api_pair":
            if not is_admin(user_id):
                return
            parsed = parse_api_pair_input(event.text)
            if not parsed:
                await event.respond(
                    get_t(user_id, "adm_api_invalid"),
                    buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"adm_api_menu")]]
                )
                return
            new_id, new_hash = parsed
            cfg = load_admin_config()
            cfg["api_id"] = new_id
            cfg["api_hash"] = new_hash
            save_admin_config(cfg)
            user_state.pop(user_id, None)

            saved_text = get_t(user_id, "adm_api_saved").format(api_id=new_id)
            title, btns = render_admin_api_menu(user_id)
            await event.respond(f"{saved_text}\n\n{title}", buttons=btns)
            return

        # ─── FORWARDING & TOOL STAGES ───
        if stage == "awaiting_fwd_link":
            link = event.text.strip() if event.text else ""
            match_private = re.search(r"t\.me/c/(\d+)/(\d+)", link)
            match_public = re.search(r"t\.me/([^/]+)/(\d+)", link)

            if match_private:
                payload["from_chat"] = int("-100" + match_private.group(1))
                payload["msg_id"] = int(match_private.group(2))
            elif match_public:
                payload["from_chat"] = match_public.group(1)
                payload["msg_id"] = int(match_public.group(2))
                try:
                    pub_msg = await bot.get_messages(payload["from_chat"], ids=payload["msg_id"])
                    if pub_msg:
                        payload["msg_text"] = pub_msg.raw_text or pub_msg.text or ""
                        if pub_msg.media:
                            user_dir = get_user_dir(user_id)
                            m_path = os.path.join(user_dir, f"fwd_media_{int(time.time())}.dat")
                            await bot.download_media(pub_msg, file=m_path)
                            payload["msg_media_path"] = m_path
                except Exception:
                    pass
            elif event.fwd_from or (event.text and not event.text.startswith("/")):
                user_dir = get_user_dir(user_id)
                payload["from_chat"] = event.chat_id
                payload["msg_id"] = event.id
                payload["msg_text"] = event.raw_text or event.text or ""
                if event.media:
                    m_path = os.path.join(user_dir, f"fwd_media_{int(time.time())}.dat")
                    await event.download_media(file=m_path)
                    payload["msg_media_path"] = m_path
            else:
                invalid_link_msg = {
                    "km": "❌ **ទម្រង់ Message Link មិនត្រឹមត្រូវឡើយ!**\n\nសូមផ្ញើ Link សារពី Group ដូចជា៖\n`https://t.me/c/1234567890/45` ឬ `https://t.me/groupname/10` ឬ Forward សារមកទីនេះផ្ទាល់",
                    "en": "❌ **Invalid message format!**\n\nPlease send a valid message link (e.g. `https://t.me/c/1234567890/45` or `https://t.me/groupname/10`), or directly forward the message here.",
                    "zh": "❌ **消息格式不正确！**\n\n请发送有效的消息链接（例如 `https://t.me/c/1234567890/45` 或 `https://t.me/groupname/10`），或直接将消息转发到此处。"
                }.get(user_lang.get(user_id, "km"), "Invalid link or message!")
                await event.respond(invalid_link_msg)
                return

            state["stage"] = "awaiting_fwd_mode_choice"
            await event.respond(get_t(user_id, "fwd_link_success"), buttons=render_fwd_destination_menu(user_id))
            return

        elif stage == "awaiting_target_groups":
            text_targets = event.text.strip()
            raw_targets = [t.strip() for t in re.split(r"[\n\s,]+", text_targets) if t.strip()]

            cleaned_targets = []
            for t in raw_targets:
                m = re.search(r"t\.me/([^/]+)", t)
                if m:
                    cleaned_targets.append(m.group(1))
                else:
                    cleaned_targets.append(t)

            if not cleaned_targets:
                await event.respond("❌ **Please specify at least one target group!**")
                return

            payload["custom_targets"] = cleaned_targets
            status_msg = await event.respond("⏳ Preparing bulk forward...")
            await execute_forwarding(user_id, status_msg, mode="custom")
            return

        elif stage == "awaiting_custom_delay":
            txt = event.text.strip()
            if not txt.isdigit():
                invalid_num_msg = {
                    "km": "❌ **សូមវាយតែលេខប៉ុណ្ណោះ!** (ឧទាហរណ៍ `25` ឬ `60`)",
                    "en": "❌ **Please enter numbers only!** (Example: `25` or `60`)",
                    "zh": "❌ **请仅输入数字！**（例如 `25` 或 `60`）"
                }.get(user_lang.get(user_id, "km"), "Numbers only!")
                await event.respond(invalid_num_msg)
                return
            val = int(txt)
            if val < 1 or val > 3600:
                out_range_msg = {
                    "km": "❌ **ចំនួនវិនាទីត្រូវនៅចន្លោះពី 1 ដល់ 3600 វិនាទី!**",
                    "en": "❌ **Seconds must be between 1 and 3600!**",
                    "zh": "❌ **延迟秒数必须在 1 到 3600 之间！**"
                }.get(user_lang.get(user_id, "km"), "Between 1 and 3600 seconds!")
                await event.respond(out_range_msg)
                return

            user_fwd_delay[user_id] = val
            state["stage"] = "awaiting_fwd_mode_choice"
            succ_msg = {
                "km": f"✅ **បានកំណត់ Delay: `{val}s` ({get_delay_label(user_id, val)}) ជោគជ័យ!**",
                "en": f"✅ **Successfully set delay: `{val}s` ({get_delay_label(user_id, val)})!**",
                "zh": f"✅ **已成功设置延迟：`{val}s` ({get_delay_label(user_id, val)})！**"
            }.get(user_lang.get(user_id, "km"), f"Delay set to {val}s!")
            await event.respond(succ_msg)
            await event.respond(get_t(user_id, "fwd_link_success"), buttons=render_fwd_destination_menu(user_id))
            return

        # ─── WIZARD CREATE SESSION ───
        if stage == "awaiting_phone":
            phone = event.text.strip().replace(" ", "").replace("-", "")
            if not phone.startswith("+"):
                phone = "+" + phone

            if not phone[1:].isdigit() or len(phone) < 8:
                invalid_phone_msg = {
                    "km": "❌ **ទម្រង់លេខទូរស័ព្ទមិនត្រឹមត្រូវឡើយ!**\nឧទាហរណ៍ `+85512345678` ឬ `+12025550192`",
                    "en": "❌ **Invalid phone number format!**\nExample: `+85512345678` or `+12025550192`",
                    "zh": "❌ **手机号码格式不正确！**\n示例：`+85512345678` 或 `+12025550192`"
                }.get(user_lang.get(user_id, "km"), "Invalid phone format!")
                await event.respond(invalid_phone_msg)
                return

            wait_msg = await event.respond(f"⏳ Connecting and requesting OTP for `{phone}`...")
            user_dir = get_user_dir(user_id)

            created_dir = os.path.join(user_dir, "current_batch_creation")
            os.makedirs(created_dir, exist_ok=True)

            phone_num = phone.replace("+", "")
            session_name = os.path.join(created_dir, f"{phone_num}.session")

            if os.path.exists(session_name):
                try:
                    os.remove(session_name)
                except Exception:
                    pass

            dev_prof = get_device_profile(user_id)
            active_api_id, active_api_hash = get_api_credentials(dev_prof)
            used_api_id = active_api_id
            used_api_hash = active_api_hash

            client = TelegramClient(
                session_name,
                used_api_id,
                used_api_hash,
                device_model=dev_prof["device_model"],
                system_version=dev_prof["system_version"],
                app_version=dev_prof["app_version"],
                lang_code=dev_prof.get("lang_code", "en"),
                system_lang_code=dev_prof.get("system_lang_code", "en-US"),
                connection_retries=5,
                retry_delay=1,
                auto_reconnect=True,
                timeout=20
            )

            try:
                try:
                    await client.connect()
                    send_code_res = await client.send_code_request(phone)
                except (ApiIdInvalidError, ApiIdPublishedFloodError):
                    await safe_disconnect(client)
                    used_api_id = DEFAULT_API_ID
                    used_api_hash = DEFAULT_API_HASH
                    client = TelegramClient(
                        session_name,
                        used_api_id,
                        used_api_hash,
                        device_model=dev_prof["device_model"],
                        system_version=dev_prof["system_version"],
                        app_version=dev_prof["app_version"],
                        lang_code=dev_prof.get("lang_code", "en"),
                        system_lang_code=dev_prof.get("system_lang_code", "en-US"),
                        connection_retries=5,
                        retry_delay=1,
                        auto_reconnect=True,
                        timeout=20
                    )
                    await client.connect()
                    send_code_res = await client.send_code_request(phone)

                payload["client"] = client
                payload["phone"] = phone
                payload["dev_prof"] = dev_prof
                payload["api_id"] = used_api_id
                payload["api_hash"] = used_api_hash
                payload["phone_code_hash"] = send_code_res.phone_code_hash
                payload["session_path"] = session_name
                state["stage"] = "awaiting_login_code"
                await wait_msg.edit(
                    get_t(user_id, "code_sent").format(phone=phone),
                    buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_back_home")]]
                )
            except Exception as e:
                await safe_disconnect(client)
                if os.path.exists(session_name):
                    try:
                        os.remove(session_name)
                    except Exception:
                        pass
                await wait_msg.edit(f"🔴 **Error:** {format_error(e)}", buttons=main_dashboard(user_id))
                user_state.pop(user_id, None)
            return

        elif stage == "awaiting_login_code":
            code = event.text.strip().replace(" ", "").replace("-", "")
            client = payload.get("client")
            phone = payload.get("phone")
            dev_prof = payload.get("dev_prof") or get_device_profile(user_id)
            phone_code_hash = payload.get("phone_code_hash")
            session_path = payload.get("session_path")
            used_api_id = payload.get("api_id") or DEFAULT_API_ID
            used_api_hash = payload.get("api_hash") or DEFAULT_API_HASH

            wait_msg = await event.respond("⏳ Verifying login code...")
            try:
                await client.sign_in(phone, code, phone_code_hash=phone_code_hash)
            except SessionPasswordNeededError:
                state["stage"] = "awaiting_2fa"
                await wait_msg.edit(
                    get_t(user_id, "2fa_detected"),
                    buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_back_home")]]
                )
                return
            except Exception as e:
                await wait_msg.edit(f"🔴 {format_error(e)}\nPlease send the code again:")
                return

            try:
                me = await client.get_me()
                try:
                    await client(functions.updates.GetStateRequest())
                except Exception:
                    pass
                name_str = f"{me.first_name or ''} {me.last_name or ''}".strip() or "Telegram User"
                phone_str = str(me.phone)
                id_str = str(me.id)
            finally:
                await safe_disconnect(client)
                normalize_session_file(session_path)

            # Generate paired .json metadata file (Using EXACT matching API ID & Hash used during authorization)
            json_path = session_path.replace(".session", ".json")
            meta_dict = {
                "session_file": os.path.basename(session_path).replace(".session", ""),
                "phone": f"+{phone_str}" if not phone_str.startswith("+") else phone_str,
                "id": me.id,
                "first_name": me.first_name or "",
                "last_name": me.last_name or "",
                "username": me.username or "",
                "twoFA": "",
                "2fa": "",
                "password": "",
                "app_id": used_api_id,
                "app_hash": used_api_hash,
                "sdk": dev_prof.get("sdk", "Windows 11"),
                "app_version": dev_prof.get("app_version", "5.5.0 x64"),
                "device": dev_prof.get("device_model", "Desktop PC"),
                "device_model": dev_prof.get("device_model", "Desktop PC"),
                "system_version": dev_prof.get("system_version", "Windows 11 x64"),
                "lang_code": dev_prof.get("lang_code", "en"),
                "system_lang_code": dev_prof.get("system_lang_code", "en-US"),
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S")
            }
            try:
                with open(json_path, "w", encoding="utf-8") as jf:
                    json.dump(meta_dict, jf, indent=2, ensure_ascii=False)
            except Exception:
                pass

            await wait_msg.delete()
            user_state.pop(user_id, None)

            if user_id not in user_active_batch:
                user_active_batch[user_id] = []
            if session_path not in user_active_batch[user_id]:
                user_active_batch[user_id].append(session_path)

            success_caption = get_t(user_id, "session_created").format(
                name=name_str,
                phone=phone_str,
                id=id_str,
                twofa="None",
                device=dev_prof.get("name", "Desktop PC"),
                session_file=os.path.basename(session_path),
                json_file=os.path.basename(json_path),
                count=len(user_active_batch[user_id])
            )
            await send_session_result_bundle(
                user_id,
                session_path,
                json_path,
                success_caption,
                session_created_menu(user_id)
            )
            return

        elif stage == "awaiting_2fa":
            pwd = event.text.strip()
            client = payload.get("client")
            dev_prof = payload.get("dev_prof") or get_device_profile(user_id)
            session_path = payload.get("session_path")
            used_api_id = payload.get("api_id") or DEFAULT_API_ID
            used_api_hash = payload.get("api_hash") or DEFAULT_API_HASH

            wait_msg = await event.respond("⏳ Verifying 2FA password...")
            try:
                await client.sign_in(password=pwd)
                me = await client.get_me()
                try:
                    await client(functions.updates.GetStateRequest())
                except Exception:
                    pass
                name_str = f"{me.first_name or ''} {me.last_name or ''}".strip() or "Telegram User"
                phone_str = str(me.phone)
                id_str = str(me.id)
                await safe_disconnect(client)
                normalize_session_file(session_path)
            except Exception as e:
                await wait_msg.edit(f"🔴 {format_error(e)}\nPlease re-enter 2FA password:")
                return

            # Generate paired .json metadata file (Using EXACT matching API ID & Hash used during authorization)
            json_path = session_path.replace(".session", ".json")
            meta_dict = {
                "session_file": os.path.basename(session_path).replace(".session", ""),
                "phone": f"+{phone_str}" if not phone_str.startswith("+") else phone_str,
                "id": me.id,
                "first_name": me.first_name or "",
                "last_name": me.last_name or "",
                "username": me.username or "",
                "twoFA": pwd,
                "2fa": pwd,
                "password": pwd,
                "app_id": used_api_id,
                "app_hash": used_api_hash,
                "sdk": dev_prof.get("sdk", "Windows 11"),
                "app_version": dev_prof.get("app_version", "5.5.0 x64"),
                "device": dev_prof.get("device_model", "Desktop PC"),
                "device_model": dev_prof.get("device_model", "Desktop PC"),
                "system_version": dev_prof.get("system_version", "Windows 11 x64"),
                "lang_code": dev_prof.get("lang_code", "en"),
                "system_lang_code": dev_prof.get("system_lang_code", "en-US"),
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S")
            }
            try:
                with open(json_path, "w", encoding="utf-8") as jf:
                    json.dump(meta_dict, jf, indent=2, ensure_ascii=False)
            except Exception:
                pass

            await wait_msg.delete()
            user_state.pop(user_id, None)

            if user_id not in user_active_batch:
                user_active_batch[user_id] = []
            if session_path not in user_active_batch[user_id]:
                user_active_batch[user_id].append(session_path)

            success_caption = get_t(user_id, "session_created").format(
                name=name_str,
                phone=phone_str,
                id=id_str,
                twofa=pwd,
                device=dev_prof.get("name", "Desktop PC"),
                session_file=os.path.basename(session_path),
                json_file=os.path.basename(json_path),
                count=len(user_active_batch[user_id])
            )
            await send_session_result_bundle(
                user_id,
                session_path,
                json_path,
                success_caption,
                session_created_menu(user_id)
            )
            return

        elif stage in ["awaiting_interactive_old_2fa", "awaiting_recreate_2fa"]:
            pwd = event.text.strip()
            user_default_2fa[user_id] = pwd
            state["stage"] = "awaiting_choice_new_2fa"
            ask_text = get_t(user_id, "interactive_2fa_ask_new").format(old_pwd=pwd)
            btns = [
                [Button.inline(get_t(user_id, "btn_keep_old_2fa"), b"recreate_choose_keep_2fa")],
                [Button.inline(get_t(user_id, "btn_create_new_2fa"), b"recreate_choose_new_2fa")],
                [Button.inline(get_t(user_id, "btn_back_category"), b"opt_recreate_old_to_new")]
            ]
            await event.respond(ask_text, buttons=btns)
            return

        elif stage == "awaiting_interactive_new_2fa":
            new_pwd = event.text.strip()
            user_new_2fa_mode[user_id] = "new"
            user_new_2fa_pwd[user_id] = new_pwd
            saved_note = get_t(user_id, "recreate_2fa_new_saved").format(new_pwd=new_pwd)
            await event.respond(saved_note)
            await resume_pending_recreation(user_id, event)
            return

        elif stage == "awaiting_menu_new_2fa":
            new_pwd = event.text.strip()
            user_new_2fa_mode[user_id] = "new"
            user_new_2fa_pwd[user_id] = new_pwd
            state["stage"] = "awaiting_session"
            prompt_text, btns = render_recreate_prompt(user_id)
            saved_msg = get_t(user_id, "recreate_2fa_saved").format(pwd=new_pwd)
            await event.respond(saved_msg, buttons=btns)
            return

        elif stage == "awaiting_password":
            state.setdefault("payload", {})["password"] = event.text.strip()
            state["stage"] = "awaiting_session"

            pending = state.get("payload", {}).get("pending_batch")
            if pending and pending.get("file_paths"):
                status_msg = pending.get("status_msg") or await event.respond("⚡ Processing batch with 2FA password...")
                await process_buffered_files(user_id, pending["file_paths"], status_msg, pending["batch_dir"])
                return

            pwd_saved_msg = {
                "km": "✅ **បានរក្សាទុកពាក្យសម្ងាត់រួចរាល់!**\nឥឡូវសូមផ្ញើ `.session` ឬ `.zip` / `.rar` ដើម្បីអនុវត្ត៖",
                "en": "✅ **Password saved!**\nNow upload `.session` or `.zip` / `.rar` to apply:",
                "zh": "✅ **密码已暂存！**\n现在请发送 `.session` 或 `.zip` / `.rar` 账号文件："
            }.get(user_lang.get(user_id, "km"), "Password saved! Upload session files:")
            await event.respond(pwd_saved_msg, buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_back_home")]])
            return

        elif stage == "awaiting_name":
            parts = event.text.strip().split(" ", 1)
            state.setdefault("payload", {})["first_name"] = parts[0]
            state["payload"]["last_name"] = parts[1] if len(parts) > 1 else ""
            state["stage"] = "awaiting_session"

            pending = state.get("payload", {}).get("pending_batch")
            if pending and pending.get("file_paths"):
                status_msg = pending.get("status_msg") or await event.respond(f"⚡ Processing batch with name `{event.text.strip()}`...")
                await process_buffered_files(user_id, pending["file_paths"], status_msg, pending["batch_dir"])
                return

            name_saved_msg = {
                "km": f"✅ **បានកំណត់ឈ្មោះ `{event.text.strip()}` រួចរាល់!**\nសូមផ្ញើ `.session` ឬ `.zip` / `.rar`៖",
                "en": f"✅ **Name set to `{event.text.strip()}`.**\nNow upload `.session` or `.zip` / `.rar`:",
                "zh": f"✅ **昵称已设置为 `{event.text.strip()}`！**\n现在请发送 `.session` 或 `.zip` / `.rar` 账号文件："
            }.get(user_lang.get(user_id, "km"), "Name saved! Upload session files:")
            await event.respond(name_saved_msg, buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_back_home")]])
            return

        elif state.get("action") in ["rename_zip", "opt_rename_zip"]:
            raw_name = event.text.strip()
            clean_name = sanitize_filename(raw_name)
            if not clean_name.lower().endswith(".zip"):
                final_zip_name = f"{clean_name}.zip"
            else:
                final_zip_name = clean_name

            if stage == "awaiting_new_name_first":
                payload["new_name"] = final_zip_name
                state["stage"] = "awaiting_zip_file"
                ack_msg = {
                    "km": (
                        f"✅ **បានកត់ត្រាឈ្មោះថ្មី៖** `{final_zip_name}`\n"
                        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        "📥 **សូមផ្ញើ File `.zip` ដែលអ្នកចង់ប្តូរឈ្មោះមកឥឡូវនេះ!**"
                    ),
                    "en": (
                        f"✅ **Recorded new name:** `{final_zip_name}`\n"
                        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        "📥 **Please upload the `.zip` file you want to rename now!**"
                    ),
                    "zh": (
                        f"✅ **已记录新文件名：** `{final_zip_name}`\n"
                        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        "📥 **现在请发送您要重命名的 `.zip` 压缩包！**"
                    )
                }.get(user_lang.get(user_id, "km"), "Send .zip file now:")
                await event.respond(ack_msg, buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_back_home")]])
                return

            elif stage == "awaiting_new_name_after_file":
                zip_path = payload.get("zip_path")
                orig_name = payload.get("orig_name", "Original.zip")
                if not zip_path or not os.path.exists(zip_path):
                    await event.respond("❌ **File not found! Please upload your .zip file again.**", buttons=main_dashboard(user_id))
                    user_state.pop(user_id, None)
                    return

                user_dir = get_user_dir(user_id)
                new_zip_path = os.path.join(user_dir, final_zip_name)
                if os.path.exists(new_zip_path):
                    try:
                        os.remove(new_zip_path)
                    except Exception:
                        pass
                shutil.move(zip_path, new_zip_path)

                size_mb = round(os.path.getsize(new_zip_path) / (1024 * 1024), 2)
                caption = {
                    "km": (
                        "🎉 **ប្តូរឈ្មោះជោគជ័យ (File Renamed Successfully)!**\n"
                        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"📁 **ឈ្មោះដើម:** `{orig_name}`\n"
                        f"✨ **ឈ្មោះថ្មី:** `{final_zip_name}`\n"
                        f"💾 **ទំហំ File:** `{size_mb} MB`\n"
                        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        "⚡ File របស់អ្នកត្រូវបានប្តូរឈ្មោះរួចរាល់ ដោយរក្សាឯកសារខាងក្នុងនៅដដែល 100%!"
                    ),
                    "en": (
                        "🎉 **File Renamed Successfully!**\n"
                        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"📁 **Original Name:** `{orig_name}`\n"
                        f"✨ **New Name:** `{final_zip_name}`\n"
                        f"💾 **File Size:** `{size_mb} MB`\n"
                        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        "⚡ Your file has been renamed while keeping all contents 100% intact!"
                    ),
                    "zh": (
                        "🎉 **重命名成功 (File Renamed Successfully)！**\n"
                        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"📁 **原文件名：** `{orig_name}`\n"
                        f"✨ **新文件名：** `{final_zip_name}`\n"
                        f"💾 **文件大小：** `{size_mb} MB`\n"
                        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                        "⚡ 压缩包重命名已完成，内部所有文件完好无损 100% 保留！"
                    )
                }.get(user_lang.get(user_id, "km"), "Renamed successfully!")

                wait_msg = await event.respond("⏳ Sending renamed file...")
                await bot.send_file(
                    user_id,
                    new_zip_path,
                    caption=caption,
                    buttons=main_dashboard(user_id)
                )
                logging.info(f"[TASK] 🏷️ User {user_id} renamed archive '{orig_name}' -> '{final_zip_name}' ({size_mb} MB)")
                try:
                    await wait_msg.delete()
                except Exception:
                    pass
                try:
                    os.remove(new_zip_path)
                except Exception:
                    pass
                user_state.pop(user_id, None)
                return

# ─── Robust Intake Buffer for Documents/Archives ───

@bot.on(events.NewMessage(incoming=True, func=lambda e: bool(e.document and e.is_private)))
async def handle_incoming_documents(event):
    if getattr(event, 'out', False):
        return
    user_id = event.sender_id

    sender = await event.get_sender()
    fn = getattr(sender, 'first_name', '') or ''
    ln = getattr(sender, 'last_name', '') or ''
    un = getattr(sender, 'username', '') or ''
    record_user(user_id, fn, ln, un)

    filename = event.file.name or f"file_{int(time.time()*1000)}.bin"
    fsize_mb = round(getattr(event.file, 'size', 0) / (1024 * 1024), 2)
    logging.info(f"[UPLOAD] 📥 User {user_id} (@{un or 'None'}) uploaded: {filename} ({fsize_mb} MB)")

    allowed, err_key = check_user_access(user_id)
    if not allowed and not is_admin(user_id):
        if err_key == "private_access_alert":
            await event.respond(get_t(user_id, err_key).format(user_id=user_id))
        else:
            await event.respond(get_t(user_id, err_key))
        return

    user_dir = get_user_dir(user_id)

    state = user_state.get(user_id, {})

    # Broadcast media attachment
    if state.get("stage") == "adm_awaiting_broadcast":
        if not is_admin(user_id):
            return
        doc_path = os.path.join(user_dir, f"broadcast_{int(time.time())}_{filename}")
        await event.download_media(file=doc_path)
        payload = state.setdefault("payload", {})
        payload["broadcast_media_path"] = doc_path
        payload["broadcast_text"] = event.text or event.raw_text or ""

        cfg = load_admin_config()
        total_u = len(cfg.get("all_users", {}))
        preview_prompt = get_t(user_id, "adm_broadcast_preview").format(total=total_u)

        await event.respond(
            f"{preview_prompt}\n\n📎 **Media Attachment:** `{filename}`\n📝 **Caption:** {payload['broadcast_text'] or '*(No caption)*'}",
            buttons=[
                [
                    Button.inline(get_t(user_id, "btn_confirm_broadcast"), b"adm_confirm_broadcast"),
                    Button.inline(get_t(user_id, "btn_cancel_broadcast"), b"adm_panel")
                ]
            ]
        )
        return

    # ─── A. RENAME ZIP HANDLER ───
    if state.get("action") in ["rename_zip", "opt_rename_zip"]:
        ext = os.path.splitext(filename)[1].lower()
        if ext != ".zip":
            await event.respond("⚠️ **សូមផ្ញើតែ File `.zip` សម្រាប់មុខងារប្តូរឈ្មោះ (Please upload a `.zip` file)!**")
            return

        rename_dir = os.path.join(user_dir, "rename_staging")
        os.makedirs(rename_dir, exist_ok=True)
        dest_zip = os.path.join(rename_dir, f"dl_{int(time.time()*1000)}_{filename}")
        await event.download_media(file=dest_zip)

        payload = state.setdefault("payload", {})

        # If user sent caption with the file, automatically treat as new name
        caption_text = (getattr(event.message, 'message', None) or event.text or "").strip()
        if caption_text and not caption_text.startswith("/"):
            clean_cname = sanitize_filename(caption_text)
            if not clean_cname.lower().endswith(".zip"):
                final_zip_name = f"{clean_cname}.zip"
            else:
                final_zip_name = clean_cname
            payload["new_name"] = final_zip_name
            state["stage"] = "awaiting_zip_file"

        if state.get("stage") == "awaiting_zip_file" and payload.get("new_name"):
            final_zip_name = payload["new_name"]
            new_zip_path = os.path.join(user_dir, final_zip_name)
            if os.path.exists(new_zip_path):
                try:
                    os.remove(new_zip_path)
                except Exception:
                    pass
            shutil.move(dest_zip, new_zip_path)

            size_mb = round(os.path.getsize(new_zip_path) / (1024 * 1024), 2)
            caption = {
                "km": (
                    "🎉 **ប្តូរឈ្មោះជោគជ័យ (File Renamed Successfully)!**\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"📁 **ឈ្មោះដើម:** `{filename}`\n"
                    f"✨ **ឈ្មោះថ្មី:** `{final_zip_name}`\n"
                    f"💾 **ទំហំ File:** `{size_mb} MB`\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    "⚡ File របស់អ្នកត្រូវបានប្តូរឈ្មោះរួចរាល់ ដោយរក្សាឯកសារខាងក្នុងនៅដដែល 100%!"
                ),
                "en": (
                    "🎉 **File Renamed Successfully!**\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"📁 **Original Name:** `{filename}`\n"
                    f"✨ **New Name:** `{final_zip_name}`\n"
                    f"💾 **File Size:** `{size_mb} MB`\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    "⚡ Your file has been renamed while keeping all contents 100% intact!"
                ),
                "zh": (
                    "🎉 **重命名成功 (File Renamed Successfully)！**\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"📁 **原文件名：** `{filename}`\n"
                    f"✨ **新文件名：** `{final_zip_name}`\n"
                    f"💾 **文件大小：** `{size_mb} MB`\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    "⚡ 压缩包重命名已完成，内部所有文件完好无损 100% 保留！"
                )
            }.get(user_lang.get(user_id, "km"), "Renamed successfully!")

            wait_m = await event.respond("⏳ Sending renamed file...")
            await bot.send_file(
                user_id,
                new_zip_path,
                caption=caption,
                buttons=main_dashboard(user_id)
            )
            logging.info(f"[TASK] 🏷️ User {user_id} renamed archive '{filename}' -> '{final_zip_name}' ({size_mb} MB)")
            try:
                await wait_m.delete()
            except Exception:
                pass
            try:
                os.remove(new_zip_path)
            except Exception:
                pass
            user_state.pop(user_id, None)
            return

        # User uploaded file first without sending text first
        payload["zip_path"] = dest_zip
        payload["orig_name"] = filename
        state["stage"] = "awaiting_new_name_after_file"
        size_mb = round(os.path.getsize(dest_zip) / (1024 * 1024), 2)
        ask_new_name_msg = {
            "km": (
                f"📥 **ទទួលបាន File ZIP៖** `{filename}` (`{size_mb} MB`)\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "✏️ **សូមវាយផ្ញើឈ្មោះថ្មីដែលអ្នកចង់ដាក់ (ឧទាហរណ៍៖ `Accounts_VIP`)៖**"
            ),
            "en": (
                f"📥 **Received ZIP File:** `{filename}` (`{size_mb} MB`)\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "✏️ **Please send the new name as text (Example: `Accounts_VIP`):**"
            ),
            "zh": (
                f"📥 **已接收 ZIP 文件：** `{filename}` (`{size_mb} MB`)\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "✏️ **请发送您想要设置的新文件名（例如：`Accounts_VIP`）：**"
            )
        }.get(user_lang.get(user_id, "km"), "Send new name:")
        await event.respond(ask_new_name_msg, buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_back_home")]])
        return

    # ─── B. MERGE FILES HANDLER ───
    if state.get("action") in ["merge_files", "opt_merge_files"]:
        merge_dir = os.path.join(user_dir, "merge_staging")
        os.makedirs(merge_dir, exist_ok=True)

        if user_id not in upload_buffers:
            batch_token = int(time.time() * 1000)
            batch_dir = os.path.join(user_dir, f"merge_batch_{batch_token}")
            os.makedirs(batch_dir, exist_ok=True)
            upload_buffers[user_id] = {
                "status_msg": None,
                "status_msg_task": asyncio.create_task(event.respond(f"⚡ Downloading `{filename}`...")),
                "timer_task": None,
                "files": [],
                "batch_dir": batch_dir,
                "is_merge": True
            }
        else:
            if upload_buffers[user_id]["timer_task"]:
                upload_buffers[user_id]["timer_task"].cancel()
            batch_dir = upload_buffers[user_id]["batch_dir"]

        file_path = os.path.join(batch_dir, filename)
        await event.download_media(file=file_path)
        if user_id in upload_buffers:
            upload_buffers[user_id]["files"].append(file_path)

        async def schedule_merge_process():
            await asyncio.sleep(1.8)
            buf = upload_buffers.pop(user_id, None)
            if not buf:
                return

            task = buf.get("status_msg_task")
            if task and not task.done():
                try:
                    await task
                except Exception:
                    pass
            s_msg = buf.get("status_msg")
            if not s_msg and task and task.done() and not task.cancelled():
                try:
                    s_msg = task.result()
                except Exception:
                    pass

            if s_msg:
                try:
                    await s_msg.edit("⚡ Extracting and staging files for merge...")
                except Exception:
                    pass

            ssn_cnt, json_cnt = await asyncio.to_thread(import_into_merge_staging, buf["files"], merge_dir)
            shutil.rmtree(buf["batch_dir"], ignore_errors=True)
            logging.info(f"[TASK] 📥 User {user_id} staged files for merge (Total Staged: {ssn_cnt} sessions, {json_cnt} jsons)")

            card_text, card_btns = render_merge_card(user_id, ssn_cnt, json_cnt)
            if s_msg:
                try:
                    await s_msg.edit(card_text, buttons=card_btns)
                except Exception:
                    await event.respond(card_text, buttons=card_btns)
            else:
                await event.respond(card_text, buttons=card_btns)

        upload_buffers[user_id]["timer_task"] = asyncio.create_task(schedule_merge_process())
        return

    # 1. Forward Message session upload mode
    if state.get("action") == "forward_msg" and state.get("stage") == "awaiting_fwd_session_upload":
        if user_id not in upload_buffers:
            batch_token = int(time.time() * 1000)
            batch_dir = os.path.join(user_dir, f"batch_{batch_token}")
            os.makedirs(batch_dir, exist_ok=True)
            upload_buffers[user_id] = {
                "status_msg": None,
                "status_msg_task": asyncio.create_task(event.respond("⚡ Receiving session files...")),
                "timer_task": None,
                "files": [],
                "batch_dir": batch_dir
            }
        else:
            if upload_buffers[user_id]["timer_task"]:
                upload_buffers[user_id]["timer_task"].cancel()
            batch_dir = upload_buffers[user_id]["batch_dir"]

        file_path = os.path.join(batch_dir, filename)
        await event.download_media(file=file_path)
        if user_id in upload_buffers:
            upload_buffers[user_id]["files"].append(file_path)

        async def schedule_fwd_process():
            await asyncio.sleep(1.8)
            buf = upload_buffers.pop(user_id, None)
            if not buf:
                return
            b_dir = buf["batch_dir"]
            for fp in buf["files"]:
                ext = os.path.splitext(fp)[1].lower()
                if ext in [".zip", ".rar"]:
                    await asyncio.to_thread(extract_archive_sync, fp, b_dir)

            fwd_dir = os.path.join(user_dir, "forward_sessions")
            os.makedirs(fwd_dir, exist_ok=True)

            uploaded_sessions = []
            for root, _, files in os.walk(b_dir):
                for f in files:
                    if f.endswith(".session") and os.path.getsize(os.path.join(root, f)) > 0:
                        src_ssn = os.path.join(root, f)
                        dst_ssn = os.path.join(fwd_dir, f)
                        if src_ssn != dst_ssn:
                            shutil.copy2(src_ssn, dst_ssn)
                        uploaded_sessions.append(dst_ssn)

                        src_json = find_paired_json(src_ssn)
                        if src_json and os.path.exists(src_json):
                            dst_json = os.path.join(fwd_dir, os.path.basename(src_json))
                            if src_json != dst_json:
                                shutil.copy2(src_json, dst_json)

            shutil.rmtree(b_dir, ignore_errors=True)

            # Resolve status_msg safely
            task = buf.get("status_msg_task")
            if task and not task.done():
                try:
                    await task
                except Exception:
                    pass
            s_msg = buf.get("status_msg")
            if not s_msg and task and task.done() and not task.cancelled():
                try:
                    s_msg = task.result()
                except Exception:
                    pass

            if uploaded_sessions:
                state.setdefault("payload", {})["session_files"] = uploaded_sessions
                state["stage"] = "awaiting_fwd_link"
                recv_ssn_msg = {
                    "km": f"✅ **ទទួលបាន `{len(uploaded_sessions)}` Session(s) និងរក្សាទុកក្នុង Forward Manager រួចរាល់!**\n\n👉 សូមផ្ញើតំណភ្ជាប់ (Link) នៃសារដែលចង់ Forward\nឧទាហរណ៍៖\n`https://t.me/c/1234567890/55` ឬ `https://t.me/groupname/123`",
                    "en": f"✅ **Received `{len(uploaded_sessions)}` Session(s) and saved to Forward Manager!**\n\n👉 Send the message link you want to forward\nExample:\n`https://t.me/c/1234567890/55` or `https://t.me/groupname/123`",
                    "zh": f"✅ **已接收 `{len(uploaded_sessions)}` 个 Session 并保存至转发管理器！**\n\n👉 请发送您要转发的消息链接\n例如：\n`https://t.me/c/1234567890/55` 或 `https://t.me/groupname/123`"
                }.get(user_lang.get(user_id, "km"), "Sessions received! Send message link:")
                if s_msg:
                    await s_msg.edit(
                        recv_ssn_msg,
                        buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_forward_msg")]]
                    )
                else:
                    await event.respond(
                        recv_ssn_msg,
                        buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_forward_msg")]]
                    )
            else:
                if s_msg:
                    await s_msg.edit("❌ **No valid `.session` files found in upload!**", buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_forward_msg")]])
                else:
                    await event.respond("❌ **No valid `.session` files found in upload!**", buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_forward_msg")]])

        upload_buffers[user_id]["timer_task"] = asyncio.create_task(schedule_fwd_process())
        return

    # 2. General Batch Upload for All Tools
    if user_id not in upload_buffers:
        batch_token = int(time.time() * 1000)
        batch_dir = os.path.join(user_dir, f"batch_{batch_token}")
        os.makedirs(batch_dir, exist_ok=True)
        dl_text = {
            "km": f"⚡ កំពុងទាញយក `{filename}`...",
            "en": f"⚡ Downloading `{filename}`...",
            "zh": f"⚡ 正在接收 `{filename}`..."
        }.get(user_lang.get(user_id, "km"), f"Downloading {filename}...")
        
        # Synchronously register upload buffer to guarantee atomicity
        upload_buffers[user_id] = {
            "status_msg": None,
            "status_msg_task": asyncio.create_task(event.respond(dl_text)),
            "timer_task": None,
            "files": [],
            "batch_dir": batch_dir
        }
    else:
        if upload_buffers[user_id]["timer_task"]:
            upload_buffers[user_id]["timer_task"].cancel()
        batch_dir = upload_buffers[user_id]["batch_dir"]

    file_path = os.path.join(batch_dir, filename)
    await event.download_media(file=file_path)
    if user_id in upload_buffers:
        upload_buffers[user_id]["files"].append(file_path)
        cnt = len(upload_buffers[user_id]["files"])
        if cnt > 1:
            debounce_text = {
                "km": f"⚡ ទទួលបាន `{cnt}` ឯកសាររួចរាល់... កំពុងរៀបចំដំណើរការ",
                "en": f"⚡ Received `{cnt}` files... Preparing batch task",
                "zh": f"⚡ 已接收 `{cnt}` 个文件... 正在准备批量任务"
            }.get(user_lang.get(user_id, "km"), f"Received {cnt} files...")
            try:
                task = upload_buffers[user_id].get("status_msg_task")
                if task and not task.done():
                    await task
                s_msg = upload_buffers[user_id].get("status_msg")
                if not s_msg and task and task.done() and not task.cancelled():
                    s_msg = task.result()
                    upload_buffers[user_id]["status_msg"] = s_msg
                if s_msg:
                    await s_msg.edit(debounce_text)
            except Exception:
                pass

        async def schedule_process():
            await asyncio.sleep(2.0)
            buf = upload_buffers.pop(user_id, None)
            if buf:
                task = buf.get("status_msg_task")
                if task and not task.done():
                    try:
                        await task
                    except Exception:
                        pass
                s_msg = buf.get("status_msg")
                if not s_msg and task and task.done() and not task.cancelled():
                    try:
                        s_msg = task.result()
                    except Exception:
                        pass
                if not s_msg:
                    s_msg = await event.respond("⚡ Processing uploaded files...")
                await process_buffered_files(user_id, buf["files"], s_msg, buf["batch_dir"])

        upload_buffers[user_id]["timer_task"] = asyncio.create_task(schedule_process())

# ─── Unified Processing Pipeline (Upload Directly -> Process -> Show Results) ───

async def process_buffered_files(user_id: int, file_paths: list, status_msg, batch_dir: str):
    state = user_state.get(user_id)
    if not state or state.get("stage") != "awaiting_session":
        user_pending_batch[user_id] = {
            "file_paths": file_paths,
            "status_msg": status_msg,
            "batch_dir": batch_dir,
            "timestamp": time.time()
        }
        recv_doc_prompt = {
            "km": "📂 **ទទួលបានឯកសាររួចរាល់! សូមជ្រើសរើសមុខងារដែលចង់ដំណើរការ៖**",
            "en": "📂 **Files received! Please select the tool to run:**",
            "zh": "📂 **文件已接收！请在下方选择您要执行的功能：**"
        }.get(user_lang.get(user_id, "km"), "Files received! Select tool:")
        await status_msg.edit(recv_doc_prompt, buttons=main_dashboard(user_id))
        return

    busy_users.add(user_id)
    action = state["action"]
    payload = state.get("payload", {})
    start_time = time.time()
    editor = ThrottledMessageEditor(status_msg)
    user_dir = get_user_dir(user_id)
    tool_label = TOOL_DISPLAY_NAMES.get(action, {}).get("en", action)
    logging.info(f"[TASK] 🚀 User {user_id} started [{tool_label}] on {len(file_paths)} file(s)...")

    try:
        for fp in file_paths:
            ext = os.path.splitext(fp)[1].lower()
            if ext in [".zip", ".rar"]:
                await asyncio.to_thread(extract_archive_sync, fp, batch_dir)

        # ─────────────────────────────────────────────────────────────
        # WORKFLOW 1: TDATA ➔ SESSION
        # ─────────────────────────────────────────────────────────────
        if action == "opt_tdata_to_ssn":
            out_dir = os.path.join(user_dir, f"ssn_out_{int(time.time())}")
            os.makedirs(out_dir, exist_ok=True)

            tdata_dirs = []
            for root, dirs, files in os.walk(batch_dir):
                if os.path.basename(root).lower() == "tdata" or "key_datas" in files or "D877F783D5D3EF8S" in files:
                    tdata_dirs.append(root)

            if not tdata_dirs:
                no_tdata_msg = {
                    "km": "❌ **រកមិនឃើញ Desktop TData Folder នៅក្នុងឯកសារនេះឡើយ**",
                    "en": "❌ **No desktop TData folder found in uploaded files**",
                    "zh": "❌ **未在上传文件中找到电脑版 TData 文件夹**"
                }.get(user_lang.get(user_id, "km"), "No TData found!")
                await editor.edit(no_tdata_msg, buttons=main_dashboard(user_id), force=True)
                return

            converted_sessions = []
            td_total = len(tdata_dirs)
            td_completed = 0
            td_semaphore = asyncio.Semaphore(12)
            logging.info(f"[TASK] 🔄 User {user_id} converting {td_total} TData folder(s) -> Session...")

            async def tdata_worker(idx: int, t_path: str):
                nonlocal td_completed
                async with GLOBAL_SEMAPHORE:
                    client = None
                    try:
                        tdesk = TDesktop(t_path)
                        if tdesk.isLoaded():
                            temp_ssn = os.path.join(out_dir, f"converted_{idx}_{int(time.time()*1000)}.session")
                            client = await tdesk.ToTelegramClient(session_name=temp_ssn)
                            await asyncio.wait_for(client.connect(), timeout=10.0)
                            try:
                                if await asyncio.wait_for(client.is_user_authorized(), timeout=8.0):
                                    me = await client.get_me()
                                    acc_num = me.phone or me.id
                                    final_name = f"{acc_num}.session"
                                    final_path = os.path.join(out_dir, final_name)
                                    if os.path.exists(final_path):
                                        os.remove(final_path)
                                    os.rename(temp_ssn, final_path)
                                    converted_sessions.append(final_path)
                                    logging.info(f"[TASK] 🟢 Converted TData -> Session: {final_name}")
                            finally:
                                await safe_disconnect(client)
                    except Exception as e:
                        logging.error(f"TData to session failed: {e}")
                    finally:
                        await safe_disconnect(client)
                        td_completed += 1
                        await editor.edit(f"⚡ **Extracting Sessions from TData...**\n{render_progress_bar(td_completed, td_total)}")

            await asyncio.gather(*(tdata_worker(idx, tp) for idx, tp in enumerate(tdata_dirs)))

            if converted_sessions:
                out_zip = os.path.join(user_dir, f"Converted_Sessions_{int(time.time())}.zip")
                with zipfile.ZipFile(out_zip, 'w', zipfile.ZIP_DEFLATED) as z_out:
                    for s_file in converted_sessions:
                        z_out.write(s_file, arcname=os.path.basename(s_file))

                elapsed = round(time.time() - start_time, 2)
                await status_msg.delete()
                report_caption = (
                    "✅ **TData ➔ Session Conversion Complete**\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"• Accounts Converted: `{len(converted_sessions)}`\n"
                    f"• Time Taken: `{elapsed}s`"
                )
                await bot.send_file(user_id, out_zip, caption=report_caption, buttons=[
                    [Button.inline(get_t(user_id, "btn_back_home"), b"opt_back_home")]
                ])
                try:
                    os.remove(out_zip)
                    shutil.rmtree(out_dir, ignore_errors=True)
                except Exception:
                    pass
                logging.info(f"[SUCCESS] ✅ TData -> Session complete for User {user_id}: {len(converted_sessions)}/{td_total} converted in {elapsed}s")
            else:
                fail_tdata_msg = {
                    "km": "❌ **បរាជ័យ មិនអាចទាញយក Session ពី TData បានឡើយ**",
                    "en": "❌ **Failed to extract valid sessions from TData**",
                    "zh": "❌ **转换失败，未能从 TData 中提取有效 Session**"
                }.get(user_lang.get(user_id, "km"), "Conversion failed!")
                await editor.edit(fail_tdata_msg, buttons=main_dashboard(user_id), force=True)
            return

        # ─────────────────────────────────────────────────────────────
        # WORKFLOW 2: SESSION ➔ TDATA CONVERTER
        # ─────────────────────────────────────────────────────────────
        if action == "opt_ssn_to_tdata":
            session_files = []
            for root, _, files in os.walk(batch_dir):
                for f in files:
                    full_f = os.path.join(root, f)
                    if f.endswith(".session") and os.path.getsize(full_f) > 0:
                        session_files.append(full_f)

            if not session_files:
                no_ssn_msg = {
                    "km": "❌ **រកមិនឃើញឯកសារ `.session` ដែលត្រឹមត្រូវនៅក្នុងឯកសារ upload នេះឡើយ**",
                    "en": "❌ **No valid `.session` files found in upload**",
                    "zh": "❌ **未在上传文件中找到有效的 `.session` 文件**"
                }.get(user_lang.get(user_id, "km"), "No session files found!")
                await editor.edit(no_ssn_msg, buttons=main_dashboard(user_id), force=True)
                return

            total = len(session_files)
            completed = 0
            converted_count = 0
            out_zip = os.path.join(user_dir, f"Converted_TData_{int(time.time())}.zip")
            tdata_base_staging = os.path.join(user_dir, f"tdata_stage_{int(time.time()*1000)}")
            os.makedirs(tdata_base_staging, exist_ok=True)
            conv_semaphore = asyncio.Semaphore(12)

            async def convert_worker(idx: int, f_path: str):
                nonlocal completed, converted_count
                async with GLOBAL_SEMAPHORE:
                    client = get_client(f_path)
                    try:
                        client = await connect_client_with_fallback(client, f_path, timeout=CONNECT_TIMEOUT)
                        if await client.is_user_authorized():
                            me = await client.get_me()
                            folder_name = str(me.phone or me.id or f"acc_{idx}")
                            acc_dir = os.path.join(tdata_base_staging, folder_name)
                            target_tdata = os.path.join(acc_dir, "tdata")
                            os.makedirs(target_tdata, exist_ok=True)

                            tdesk = await client.ToTDesktop(flag=UseCurrentSession)
                            tdesk.SaveTData(target_tdata)

                            if os.path.exists(f_path):
                                shutil.copy2(f_path, os.path.join(acc_dir, os.path.basename(f_path)))

                            json_p = find_paired_json(f_path)
                            if json_p and os.path.exists(json_p):
                                shutil.copy2(json_p, os.path.join(acc_dir, os.path.basename(json_p)))

                            converted_count += 1
                    except Exception as ex:
                        logging.error(f"Ssn to TData failed for {f_path}: {ex}")
                    finally:
                        await safe_disconnect(client)
                        completed += 1
                        await editor.edit(f"⚡ **Converting Sessions ➔ TData...**\n{render_progress_bar(completed, total)}")

            await asyncio.gather(*(convert_worker(idx, fp) for idx, fp in enumerate(session_files)))

            if converted_count > 0:
                await editor.edit(f"📦 **Packaging ZIP Archive...**\n{render_progress_bar(total, total)}", force=True)
                def make_zip_sync():
                    with zipfile.ZipFile(out_zip, 'w', zipfile.ZIP_DEFLATED) as zip_out:
                        for root, _, fs in os.walk(tdata_base_staging):
                            for f in fs:
                                full_f = os.path.join(root, f)
                                arc = os.path.relpath(full_f, tdata_base_staging)
                                zip_out.write(full_f, arcname=arc)
                await asyncio.to_thread(make_zip_sync)
                await asyncio.to_thread(shutil.rmtree, tdata_base_staging, True)

                elapsed = round(time.time() - start_time, 2)
                await status_msg.delete()
                report_caption = (
                    "✅ **Session ➔ TData Finished**\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"• Converted: `{converted_count}/{total}` accounts\n"
                    "• Includes: `TData + Original Session`\n"
                    f"• Time Taken: `{elapsed}s`"
                )
                await bot.send_file(user_id, out_zip, caption=report_caption, buttons=[
                    [Button.inline(get_t(user_id, "btn_back_home"), b"opt_back_home")]
                ])
                try:
                    os.remove(out_zip)
                except Exception:
                    pass
                logging.info(f"[SUCCESS] ✅ Session -> TData complete for User {user_id}: {converted_count}/{total} converted in {elapsed}s")
            else:
                await asyncio.to_thread(shutil.rmtree, tdata_base_staging, True)
                fail_ssn_tdata = {
                    "km": "❌ **បម្លែងមិនជោគជ័យ គ្រប់ Session សុទ្ធតែខូច ឬអស់សុពលភាព**",
                    "en": "❌ **Conversion failed: all sessions are revoked or dead**",
                    "zh": "❌ **转换失败：所有 Session 均已失效或封号**"
                }.get(user_lang.get(user_id, "km"), "Conversion failed!")
                await editor.edit(fail_ssn_tdata, buttons=[
                    [Button.inline(get_t(user_id, "btn_back_home"), b"opt_back_home")]
                ], force=True)
            return

        # ─────────────────────────────────────────────────────────────
        # WORKFLOW: RECREATE NEW SESSION FROM OLD SESSION (NEW OWNER)
        # ─────────────────────────────────────────────────────────────
        if action == "opt_recreate_old_to_new":
            session_set = set()
            for root, _, files in os.walk(batch_dir):
                for f in files:
                    full_f = os.path.join(root, f)
                    if f.endswith(".session") and os.path.getsize(full_f) > 0:
                        session_set.add(full_f)

            for fp in file_paths:
                if fp.endswith(".session") and os.path.exists(fp) and os.path.getsize(fp) > 0:
                    session_set.add(fp)

            session_files = sorted(list(session_set))

            if not session_files:
                no_valid_ssn = {
                    "km": "❌ **រកមិនឃើញឯកសារ `.session` ដែលត្រឹមត្រូវនៅក្នុងឯកសារ upload នេះឡើយ**",
                    "en": "❌ **No valid `.session` files found in upload**",
                    "zh": "❌ **未在上传文件中找到有效的 `.session` 文件**"
                }.get(user_lang.get(user_id, "km"), "No session files found!")
                await editor.edit(no_valid_ssn, buttons=main_dashboard(user_id), force=True)
                return

            total = len(session_files)
            completed = 0
            success_count = 0
            fail_count = 0
            logs = []
            recreated_files = []
            single_info = None

            out_dir = os.path.join(user_dir, f"recreated_out_{int(time.time()*1000)}")
            os.makedirs(out_dir, exist_ok=True)

            await editor.edit(f"⚡ **Recreating New Sessions ({total} accounts)...**\n{render_progress_bar(0, total)}", force=True)
            logging.info(f"[TASK] 🔄 User {user_id} started Recreating {total} session(s) into new sessions...")

            for idx, f_path in enumerate(session_files):
                s_name = os.path.basename(f_path)
                try:
                    ok, new_s_path, err_msg, u_info = await recreate_single_session(f_path, out_dir, user_id)
                    if not ok and (err_msg == "NEED_OLD_2FA" or (u_info and u_info.get("need_2fa_retry"))):
                        user_recreate_pending[user_id] = {
                            "session_files": session_files[idx:],
                            "file_path": f_path,
                            "out_dir": out_dir,
                            "batch_dir": batch_dir,
                            "status_msg_id": status_msg.id,
                            "s_name": s_name
                        }
                        user_state[user_id] = {
                            "action": "opt_recreate_old_to_new",
                            "stage": "awaiting_interactive_old_2fa",
                            "payload": {}
                        }
                        busy_users.discard(user_id)
                        if u_info and u_info.get("need_2fa_retry"):
                            prompt = get_t(user_id, "interactive_2fa_wrong_retry").format(filename=s_name)
                        else:
                            prompt = get_t(user_id, "interactive_2fa_need_old").format(filename=s_name)
                        await editor.edit(prompt, buttons=[[Button.inline(get_t(user_id, "btn_back_category"), b"opt_recreate_old_to_new")]], force=True)
                        logging.warning(f"[WARNING] ⚠️ [{idx+1}/{total}] {s_name} -> Waiting for 2FA password...")
                        return

                    if ok and new_s_path and os.path.exists(new_s_path):
                        success_count += 1
                        recreated_files.append(new_s_path)
                        single_info = u_info
                        logs.append(f"• `{s_name}` ➔ `{u_info.get('filename')}` ✅ Recreated (New Owner)")
                        logging.info(f"[SECURITY] 🔄 [{idx+1}/{total}] {s_name} -> RECREATED NEW SESSION: {u_info.get('filename')} (New Owner)")
                    else:
                        fail_count += 1
                        display_err = "2FA Incorrect ❌" if (u_info and u_info.get("need_2fa_retry")) else ("2FA Required 🔐" if err_msg == "NEED_OLD_2FA" else (err_msg or 'Failed'))
                        logs.append(f"• `{s_name}` ❌ {display_err} (Old session safe)")
                        logging.warning(f"[DEAD] 🔴 [{idx+1}/{total}] {s_name} -> Recreate failed: {display_err}")
                except Exception as ex:
                    fail_count += 1
                    logs.append(f"• `{s_name}` ❌ {format_error(ex)}")
                    logging.warning(f"[DEAD] 🔴 [{idx+1}/{total}] {s_name} -> Recreate failed: {format_error(ex)}")

                completed += 1
                await editor.edit(f"⚡ **Recreating New Sessions ({completed}/{total}).**\n{render_progress_bar(completed, total)}")

            elapsed = round(time.time() - start_time, 2)
            logging.info(f"[SUCCESS] ✅ Recreate Sessions finished for User {user_id}: {success_count}/{total} recreated in {elapsed}s")

            if total == 1 and success_count == 1 and single_info:
                # Single session recreated: send .session + .json bundled cleanly
                user_default_2fa.pop(user_id, None)
                user_new_2fa_mode.pop(user_id, None)
                user_new_2fa_pwd.pop(user_id, None)
                user_recreate_pending.pop(user_id, None)
                try:
                    await status_msg.delete()
                except Exception:
                    pass
                new_file = recreated_files[0]
                json_file = single_info.get("json_path") or new_file.replace(".session", ".json")
                cap = get_t(user_id, "recreate_success_single").format(
                    name=single_info.get("name", "Telegram User"),
                    phone=single_info.get("phone", "-"),
                    id=single_info.get("id", "-"),
                    twofa=single_info.get("twofa", "None"),
                    device=single_info.get("device", "Desktop PC"),
                    session_file=os.path.basename(new_file),
                    json_file=os.path.basename(json_file) if json_file else f"{single_info.get('phone', '-')}.json"
                )
                action_btns = [
                    [
                        Button.inline(get_t(user_id, "btn_recreate_old_to_new"), b"opt_recreate_old_to_new"),
                        Button.inline(get_t(user_id, "btn_recreate_more"), b"opt_create_session")
                    ],
                    [Button.inline(get_t(user_id, "btn_back_home"), b"opt_back_home")]
                ]
                await send_session_result_bundle(user_id, new_file, json_file, cap, action_btns)
                return

            if success_count > 0:
                # Multiple sessions: package into zip
                user_default_2fa.pop(user_id, None)
                user_new_2fa_mode.pop(user_id, None)
                user_new_2fa_pwd.pop(user_id, None)
                user_recreate_pending.pop(user_id, None)
                out_zip = os.path.join(user_dir, f"Recreated_New_Sessions_{int(time.time())}.zip")
                with zipfile.ZipFile(out_zip, 'w', zipfile.ZIP_DEFLATED) as z_out:
                    for root, _, fs in os.walk(out_dir):
                        for f in fs:
                            full_f = os.path.join(root, f)
                            z_out.write(full_f, arcname=f)

                await status_msg.delete()
                report_cap = get_t(user_id, "recreate_success_zip").format(
                    success=success_count,
                    total=total,
                    failed=fail_count,
                    elapsed=elapsed
                )
                action_btns = [
                    [
                        Button.inline(get_t(user_id, "btn_recreate_old_to_new"), b"opt_recreate_old_to_new"),
                        Button.inline(get_t(user_id, "btn_recreate_more"), b"opt_create_session")
                    ],
                    [Button.inline(get_t(user_id, "btn_back_home"), b"opt_back_home")]
                ]
                await bot.send_file(user_id, out_zip, caption=report_cap, buttons=action_btns)
                try:
                    os.remove(out_zip)
                    shutil.rmtree(out_dir, ignore_errors=True)
                except Exception:
                    pass
                return
            else:
                user_default_2fa.pop(user_id, None)
                user_new_2fa_mode.pop(user_id, None)
                user_new_2fa_pwd.pop(user_id, None)
                user_recreate_pending.pop(user_id, None)
                fail_report = (
                    "❌ **Recreate New Sessions Failed**\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"• Total Processed: `{total}`\n"
                    f"• Failed / Expired: `{fail_count}`\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    "🛡️ **Note:** All old sessions remain 100% safe & NOT logged out.\n"
                    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    "📋 **Error Log:**\n"
                    + "\n".join(logs[-15:])
                )
                action_btns = [
                    [
                        Button.inline(get_t(user_id, "btn_set_recreate_2fa"), b"recreate_set_2fa"),
                        Button.inline(get_t(user_id, "btn_recreate_old_to_new"), b"opt_recreate_old_to_new")
                    ],
                    [Button.inline(get_t(user_id, "btn_back_home"), b"opt_back_home")]
                ]
                await editor.edit(fail_report, buttons=action_btns, force=True)
                return

        # ─────────────────────────────────────────────────────────────
        # WORKFLOW: OTP LOGIN CODE VIEWER (INTERACTIVE GRID)
        # ─────────────────────────────────────────────────────────────
        if action == "opt_read_otp":
            session_set = set()
            for root, _, files in os.walk(batch_dir):
                for f in files:
                    full_f = os.path.join(root, f)
                    if f.endswith(".session") and os.path.getsize(full_f) > 0:
                        session_set.add(full_f)

            for fp in file_paths:
                if fp.endswith(".session") and os.path.exists(fp) and os.path.getsize(fp) > 0:
                    session_set.add(fp)

            session_files = sorted(list(session_set))

            if not session_files:
                no_valid_ssn = {
                    "km": "❌ **រកមិនឃើញឯកសារ `.session` ដែលត្រឹមត្រូវនៅក្នុងឯកសារ upload នេះឡើយ**",
                    "en": "❌ **No valid `.session` files found in upload**",
                    "zh": "❌ **未在上传文件中找到有效的 `.session` 文件**"
                }.get(user_lang.get(user_id, "km"), "No session files found!")
                await editor.edit(no_valid_ssn, buttons=main_dashboard(user_id), force=True)
                return

            otp_dir = os.path.join(user_dir, "otp_sessions")
            shutil.rmtree(otp_dir, ignore_errors=True)
            os.makedirs(otp_dir, exist_ok=True)

            for s_path in session_files:
                dst = os.path.join(otp_dir, os.path.basename(s_path))
                shutil.copy2(s_path, dst)
                json_p = find_paired_json(s_path)
                if json_p and os.path.exists(json_p):
                    shutil.copy2(json_p, os.path.join(otp_dir, os.path.basename(json_p)))

            busy_users.discard(user_id)
            user_state[user_id] = {
                "action": "opt_read_otp",
                "stage": "viewing_otp_list",
                "payload": {}
            }
            await render_otp_session_selection(user_id, status_msg, page=0)
            return

        # ─────────────────────────────────────────────────────────────
        # WORKFLOW 3: BATCH SESSIONS (LIVE, CONTACT, SPAM, 2FA, ETC.)
        # ─────────────────────────────────────────────────────────────
        session_set = set()
        for root, _, files in os.walk(batch_dir):
            for f in files:
                full_f = os.path.join(root, f)
                if f.endswith(".session") and os.path.getsize(full_f) > 0:
                    session_set.add(full_f)

        for fp in file_paths:
            if fp.endswith(".session") and os.path.exists(fp) and os.path.getsize(fp) > 0:
                session_set.add(fp)

        session_files = sorted(list(session_set))

        if not session_files:
            no_valid_ssn = {
                "km": "❌ **រកមិនឃើញឯកសារ `.session` ដែលត្រឹមត្រូវនៅក្នុងឯកសារ upload នេះឡើយ**",
                "en": "❌ **No valid `.session` files found in upload**",
                "zh": "❌ **未在上传文件中找到有效的 `.session` 文件**"
            }.get(user_lang.get(user_id, "km"), "No session files found!")
            await editor.edit(no_valid_ssn, buttons=main_dashboard(user_id), force=True)
            return

        total = len(session_files)
        user_semaphore = asyncio.Semaphore(USER_MAX_CONCURRENT_TASKS)
        completed = 0
        success_count = 0
        fail_count = 0
        results = []

        live_accounts: List[str] = []
        dead_accounts: List[str] = []
        device_reports: Dict[str, list] = {}

        u_lang = user_lang.get(user_id, "km")

        def get_res_text(key: str, **kwargs) -> str:
            texts = {
                "banned": {
                    "km": "🔴 គណនីត្រូវ Telegram Ban (Die)",
                    "zh": "🔴 账号已被 Telegram 封禁 (Die)",
                    "en": "🔴 Account Banned (Die)"
                },
                "revoked": {
                    "km": "🔴 Session ត្រូវបានផ្តាច់/បាត់បង់ (Die)",
                    "zh": "🔴 Session 已失效/被注销 (Die)",
                    "en": "🔴 Session Revoked (Die)"
                },
                "unauthorized": {
                    "km": "🔴 គណនីផុតកំណត់/គ្មានសិទ្ធិ (Die)",
                    "zh": "🔴 账号已过期/未授权 (Die)",
                    "en": "🔴 Unauthorized / Expired (Die)"
                },
                "live_status": {
                    "km": "🟢 LIVE | {country} | {phone} | 2FA: {tfa} | Passkey: {passkey}",
                    "zh": "🟢 存活 (LIVE) | {country} | {phone} | 2FA: {tfa} | Passkey: {passkey}",
                    "en": "🟢 LIVE | {country} | {phone} | 2FA: {tfa} | Passkey: {passkey}"
                },
                "tfa_on": {"km": "បើក 🔐", "zh": "开启 🔐", "en": "ON 🔐"},
                "tfa_off": {"km": "បិទ 🔓", "zh": "未开启 🔓", "en": "OFF 🔓"},
                "tfa_unknown": {"km": "មិនច្បាស់", "zh": "未知", "en": "Unknown"},
                "passkey_on": {"km": "បើក 🔑 ({count})", "zh": "开启 🔑 ({count})", "en": "ON 🔑 ({count})"},
                "passkey_off": {"km": "បិទ ❌", "zh": "未开启 ❌", "en": "OFF ❌"},
                "passkey_unknown": {"km": "មិនច្បាស់", "zh": "未知", "en": "Unknown"},
                "passkeys_deleted": {
                    "km": "✅ បានលុប Passkeys ចំនួន {count} ជោគជ័យ",
                    "zh": "✅ 成功删除 {count} 个 Passkeys",
                    "en": "✅ Successfully deleted {count} Passkey(s)"
                },
                "passkeys_none": {
                    "km": "ℹ️ គ្មាន Passkeys លើគណនីឡើយ",
                    "zh": "ℹ️ 账号未设置任何 Passkeys",
                    "en": "ℹ️ No Passkeys found on account"
                },
                "passkeys_delete_failed": {
                    "km": "⚠️ បរាជ័យក្នុងការលុប Passkey: {detail}",
                    "zh": "⚠️ 删除 Passkey 失败: {detail}",
                    "en": "⚠️ Failed to delete Passkey: {detail}"
                },
                "device_only_this": {
                    "km": "1 ឧបករណ៍ (តែ Session នេះប៉ុណ្ណោះ)",
                    "zh": "1 台设备 (仅限当前 Session)",
                    "en": "1 Device (Current session only)"
                },
                "device_summary_fmt": {
                    "km": "{total} ឧបករណ៍ (1 បច្ចុប្បន្ន, {others} ផ្សេងទៀត: {names})",
                    "zh": "{total} 台设备 (1 个当前, {others} 个其他: {names})",
                    "en": "{total} Devices (1 Current, {others} Other: {names})"
                },
                "no_limit": {
                    "km": "🟢 ធម្មតា (អាច Add/ផ្ញើសារបាន)",
                    "zh": "🟢 正常 (可私聊/加人)",
                    "en": "🟢 No Limit (Can Add/DM)"
                },
                "peerflood": {
                    "km": "🚷 ជាប់ Limit (PeerFlood)",
                    "zh": "🚷 受到限制 (PeerFlood 双向限制)",
                    "en": "🚷 Contact Limited (PeerFlood)"
                },
                "privacy_limit": {
                    "km": "🟡 ជាប់ Privacy Limit",
                    "zh": "🟡 隐私设置限制 (Privacy Limit)",
                    "en": "🟡 Privacy Limited"
                },
                "floodwait": {
                    "km": "⏳ ជាប់ FloodWait",
                    "zh": "⏳ 触发 FloodWait 频控",
                    "en": "⏳ FloodWait Limited"
                },
                "mutual_only": {
                    "km": "🚷 បានតែ Mutual Contact",
                    "zh": "🚷 仅限双向联系人 (Mutual Only)",
                    "en": "🚷 Mutual Contact Only"
                },
                "contact_normal": {
                    "km": "🟢 ធម្មតា ({detail})",
                    "zh": "🟢 正常 ({detail})",
                    "en": "🟢 Normal ({detail})"
                },
                "check_reg": {
                    "km": "⏰ បង្កើត៖ {info}",
                    "zh": "⏰ 注册时间: {info}",
                    "en": "⏰ Created: {info}"
                },
                "2fa_added": {
                    "km": "✅ បានកំណត់ 2FA ជោគជ័យ",
                    "zh": "✅ 2FA 密码设置成功",
                    "en": "✅ 2FA Added"
                },
                "2fa_removed": {
                    "km": "✅ បានលុប 2FA ជោគជ័យ",
                    "zh": "✅ 2FA 密码删除成功",
                    "en": "✅ 2FA Removed"
                },
                "wiped": {
                    "km": "🧹 បានសម្អាត ({chats} chats | {contacts} contacts | @user: {u_sym} | Bio: {b_sym})",
                    "zh": "🧹 清理完成 ({chats} 个对话 | {contacts} 个联系人 | @用户名: {u_sym} | 简介: {b_sym})",
                    "en": "🧹 Wiped ({chats} chats | {contacts} contacts | @user: {u_sym} | Bio: {b_sym})"
                },
                "kicked_success": {
                    "km": "🚪 បានទម្លាក់ឧបករណ៍ផ្សេងជោគជ័យ (Success)",
                    "zh": "🚪 已成功踢出其他设备 (Success)",
                    "en": "🚪 Kicked Other Devices (Success)"
                },
                "kicked_need_24h": {
                    "km": "⏳ ត្រូវរង់ចាំ Session មានអាយុ 24h ទើប Kick បាន",
                    "zh": "⏳ 账号需登录满 24 小时方可踢出旧设备",
                    "en": "⏳ Need 24h Age to Kick"
                },
                "kicked_failed": {
                    "km": "⚠️ បរាជ័យក្នុងការ Kick: {detail}",
                    "zh": "⚠️ 踢出失败: {detail}",
                    "en": "⚠️ Kick failed: {detail}"
                },
                "logged_out": {
                    "km": "❌ បាន Log Out & ស្លាប់គណនី (Dead)",
                    "zh": "❌ 已彻底登出失效 (Dead)",
                    "en": "❌ Logged Out & Inactive (Dead)"
                },
                "logout_failed": {
                    "km": "⚠️ បរាជ័យក្នុងការ Logout: {detail}",
                    "zh": "⚠️ 登出失败: {detail}",
                    "en": "⚠️ LogOut failed: {detail}"
                },
                "renamed": {
                    "km": "✏️ បានប្ដូរឈ្មោះ៖ {name}",
                    "zh": "✏️ 修改昵称成功: {name}",
                    "en": "✏️ Renamed: {name}"
                },
                "photo_updated": {
                    "km": "🖼️ បានប្ដូររូប Profile ជោគជ័យ",
                    "zh": "🖼️ 头像修改成功",
                    "en": "🖼️ Photo Updated"
                },
                "image_missing": {
                    "km": "⚠️ រកមិនឃើញរូបភាព",
                    "zh": "⚠️ 未找到头像图片文件",
                    "en": "⚠️ Image missing"
                },
                "no_2fa_enabled": {
                    "km": "⚠️ មិនមាន 2FA លើគណនីឡើយ",
                    "zh": "⚠️ 账号未开启 2FA 密码",
                    "en": "⚠️ No 2FA Enabled"
                },
                "reset_initiated": {
                    "km": "✅ បានស្នើសុំ Reset 7ថ្ងៃ រួចរាល់",
                    "zh": "✅ 已成功发起 7 天强解除重置",
                    "en": "✅ Reset Initiated"
                },
                "cooling_period": {
                    "km": "⏳ កំពុងស្ថិតក្នុងរយៈពេលរង់ចាំ 7ថ្ងៃ",
                    "zh": "⏳ 正在 7 天冷却期中",
                    "en": "⏳ Cooling Period Active"
                },
                "timeout": {
                    "km": "⚠️ ផុតកំណត់រង់ចាំ (Timeout/Die)",
                    "zh": "⚠️ 连接超时 (Timeout/Die)",
                    "en": "⚠️ Timed out (Die)"
                }
            }
            d = texts.get(key, {})
            fmt = d.get(u_lang, d.get("en", key))
            if kwargs:
                try:
                    return fmt.format(**kwargs)
                except Exception:
                    pass
            return fmt

        await editor.edit(f"{get_t(user_id, 'processing')}\n{render_progress_bar(0, total)}", force=True)

        async def single_account_task(f_path: str):
            nonlocal success_count, fail_count
            s_name = os.path.basename(f_path)
            json_meta, json_path = read_session_json(f_path)
            twofa_pwd = extract_2fa_password(json_meta) or user_default_2fa.get(user_id, "")
            if not twofa_pwd:
                base_name = os.path.splitext(s_name)[0]
                if "---" in base_name:
                    twofa_pwd = base_name.split("---", 1)[1].strip()
                elif ":" in base_name and not base_name.startswith("http"):
                    twofa_pwd = base_name.split(":", 1)[1].strip()
                elif "___" in base_name:
                    twofa_pwd = base_name.split("___", 1)[1].strip()
                elif ";" in base_name:
                    twofa_pwd = base_name.split(";", 1)[1].strip()
            client = None
            is_live = False

            try:
                await asyncio.sleep(random.uniform(0.05, 0.2))
                client = get_client(f_path)

                # 1. Connect with hard timeout and API credentials fallback
                client = await connect_client_with_fallback(client, f_path, timeout=CONNECT_TIMEOUT)

                # 2. Check authorization with automatic 2FA fallback
                is_auth = False
                try:
                    is_auth = await asyncio.wait_for(client.is_user_authorized(), timeout=12.0)
                except SessionPasswordNeededError:
                    if twofa_pwd:
                        try:
                            await asyncio.wait_for(client.sign_in(password=twofa_pwd), timeout=12.0)
                            is_auth = True
                        except Exception:
                            is_auth = False
                except (UserDeactivatedBanError, UserDeactivatedError):
                    results.append(f"`{s_name}` {get_res_text('banned')}")
                    dead_accounts.append(f_path)
                    fail_count += 1
                    logging.info(f"[DEAD] 🔴 {s_name} -> BANNED / DEACTIVATED")
                    return
                except (AuthKeyUnregisteredError, AuthKeyDuplicatedError):
                    results.append(f"`{s_name}` {get_res_text('revoked')}")
                    dead_accounts.append(f_path)
                    fail_count += 1
                    logging.info(f"[DEAD] 🔴 {s_name} -> REVOKED / UNAUTHORIZED")
                    return
                except Exception:
                    is_auth = False

                if not is_auth and twofa_pwd:
                    try:
                        await asyncio.wait_for(client.sign_in(password=twofa_pwd), timeout=10.0)
                        is_auth = await asyncio.wait_for(client.is_user_authorized(), timeout=8.0)
                    except Exception:
                        pass

                if not is_auth:
                    results.append(f"`{s_name}` {get_res_text('unauthorized')}")
                    dead_accounts.append(f_path)
                    fail_count += 1
                    logging.info(f"[DEAD] 🔴 {s_name} -> UNAUTHORIZED (2FA required or invalid)")
                    return

                # 3. Fetch get_me to confirm authorization on server with resilient retry
                me = None
                for _ in range(2):
                    try:
                        me = await asyncio.wait_for(client.get_me(), timeout=10.0)
                        if me:
                            break
                    except SessionPasswordNeededError:
                        if twofa_pwd:
                            try:
                                await asyncio.wait_for(client.sign_in(password=twofa_pwd), timeout=10.0)
                                me = await asyncio.wait_for(client.get_me(), timeout=10.0)
                                if me:
                                    break
                            except Exception:
                                pass
                    except (UserDeactivatedBanError, UserDeactivatedError):
                        results.append(f"`{s_name}` {get_res_text('banned')}")
                        dead_accounts.append(f_path)
                        fail_count += 1
                        return
                    except (AuthKeyUnregisteredError, AuthKeyDuplicatedError):
                        results.append(f"`{s_name}` {get_res_text('revoked')}")
                        dead_accounts.append(f_path)
                        fail_count += 1
                        return
                    except Exception:
                        await asyncio.sleep(0.2)

                if not me and is_auth:
                    try:
                        res_users = await asyncio.wait_for(client(functions.users.GetUsersRequest([types.InputUserSelf()])), timeout=6.0)
                        if res_users:
                            me = res_users[0]
                    except Exception:
                        pass

                if not me:
                    results.append(f"`{s_name}` {get_res_text('unauthorized')}")
                    dead_accounts.append(f_path)
                    fail_count += 1
                    return

                # Session is officially verified LIVE!
                is_live = True
                live_accounts.append(f_path)
                phone_str = f"+{me.phone}" if hasattr(me, "phone") and me.phone else "No Phone"
                country = resolve_country(phone_str)

                # 4. Execute tool action
                if action == "opt_check_live":
                    tfa_status = get_res_text("tfa_unknown")
                    pk_status = get_res_text("passkey_unknown")
                    try:
                        async def _get_pwd():
                            try:
                                pwd_info = await asyncio.wait_for(client(functions.account.GetPasswordRequest()), timeout=8.0)
                                return get_res_text("tfa_on") if pwd_info.has_password else get_res_text("tfa_off")
                            except Exception:
                                return get_res_text("tfa_unknown")

                        async def _get_pk():
                            try:
                                passkeys = await fetch_account_passkeys(client)
                                if passkeys:
                                    return get_res_text("passkey_on", count=len(passkeys))
                                return get_res_text("passkey_off")
                            except Exception:
                                return get_res_text("passkey_unknown")

                        tfa_status, pk_status = await asyncio.gather(_get_pwd(), _get_pk())
                    except Exception:
                        pass

                    results.append(f"`{s_name}` {get_res_text('live_status', country=country, phone=phone_str, tfa=tfa_status, passkey=pk_status)}")
                    success_count += 1
                    logging.info(f"[LIVE] 🟢 {s_name} ({phone_str}) -> LIVE ({country} | 2FA: {tfa_status} | Passkey: {pk_status})")

                elif action == "opt_check_devices":
                    try:
                        auths_res = await asyncio.wait_for(client(functions.account.GetAuthorizationsRequest()), timeout=10.0)
                        authorizations = getattr(auths_res, "authorizations", []) or []
                        total_devs = len(authorizations)
                        other_devs = [a for a in authorizations if not getattr(a, "current", False)]

                        if not other_devs:
                            detail_str = get_res_text("device_only_this")
                        else:
                            dev_names = [a.device_model or a.platform or "Device" for a in other_devs[:2]]
                            names_summary = ", ".join(dev_names)
                            if len(other_devs) > 2:
                                names_summary += f" +{len(other_devs)-2}"
                            detail_str = get_res_text("device_summary_fmt", total=total_devs, others=len(other_devs), names=names_summary)

                        results.append(f"`{s_name}` 📱 {detail_str}")
                        success_count += 1
                        logging.info(f"[SECURITY] 📱 {s_name} ({phone_str}) -> Devices: {detail_str}")

                        # Store detailed breakdown for the .txt report
                        dev_lines = []
                        for a in authorizations:
                            tag = "[CURRENT]" if getattr(a, "current", False) else "[OTHER]  "
                            d_model = a.device_model or "Unknown Device"
                            d_plat = a.platform or ""
                            d_sys = a.system_version or ""
                            d_app = f"{a.app_name or ''} {a.app_version or ''}".strip()
                            d_ip = a.ip or "-"
                            d_loc = f"{a.country or ''} {a.region or ''}".strip() or "-"
                            d_active = str(a.date_active)[:19] if getattr(a, "date_active", None) else "-"
                            dev_lines.append(f"  • {tag} {d_model} ({d_plat} {d_sys}) | App: {d_app}")
                            dev_lines.append(f"            IP: {d_ip} ({d_loc}) | Last Active: {d_active}")
                        device_reports[s_name] = dev_lines
                    except Exception as de:
                        results.append(f"`{s_name}` ⚠️ {format_error(de)}")
                        fail_count += 1

                elif action == "opt_delete_passkeys":
                    try:
                        passkeys = await fetch_account_passkeys(client)
                        if not passkeys:
                            results.append(f"`{s_name}` {get_res_text('passkeys_none')}")
                            success_count += 1
                        else:
                            deleted = 0
                            for pk in passkeys:
                                pk_id = getattr(pk, "id", None)
                                if pk_id:
                                    try:
                                        await client(DeletePasskeyRequest(id=pk_id))
                                        deleted += 1
                                    except Exception:
                                        pass
                            if deleted > 0:
                                results.append(f"`{s_name}` {get_res_text('passkeys_deleted', count=deleted)}")
                                success_count += 1
                                logging.info(f"[SECURITY] 🗑️ {s_name} ({phone_str}) -> Deleted {deleted} passkeys")
                            else:
                                results.append(f"`{s_name}` {get_res_text('passkeys_delete_failed', detail='Delete returned False')}")
                                fail_count += 1
                    except Exception as pke:
                        results.append(f"`{s_name}` {get_res_text('passkeys_delete_failed', detail=str(pke)[:20])}")
                        fail_count += 1

                elif action == "opt_check_contact_limit":
                    try:
                        test_contact = InputPhoneContact(
                            client_id=random.randint(10000, 99999),
                            phone="+12025550199",
                            first_name="Test",
                            last_name="Check"
                        )
                        res = await client(functions.contacts.ImportContactsRequest([test_contact]))
                        if res.users:
                            await client(functions.contacts.DeleteContactsRequest(id=[res.users[0].id]))
                        results.append(f"`{s_name}` {get_res_text('no_limit')}")
                        success_count += 1
                    except PeerFloodError:
                        results.append(f"`{s_name}` {get_res_text('peerflood')}")
                        success_count += 1
                    except UserPrivacyRestrictedError:
                        results.append(f"`{s_name}` {get_res_text('privacy_limit')}")
                        success_count += 1
                    except Exception as ce:
                        err_str = str(ce).upper()
                        if "FLOOD_WAIT" in err_str:
                            results.append(f"`{s_name}` {get_res_text('floodwait')}")
                        elif "CONTACT_REQ_IS_NEED" in err_str or "MUTUAL_CONTACTS_ONLY" in err_str:
                            results.append(f"`{s_name}` {get_res_text('mutual_only')}")
                        else:
                            results.append(f"`{s_name}` {get_res_text('contact_normal', detail=str(ce)[:15])}")
                        success_count += 1

                elif action == "opt_read_otp":
                    msgs = await client.get_messages(777000, limit=1)
                    txt = msgs[0].text.replace('\n', ' ') if msgs else "No message"
                    results.append(f"`{s_name}` 📨 {txt[:65]}")
                    success_count += 1
                    logging.info(f"[OTP] 📨 {s_name} ({phone_str}) -> 777000: {txt[:40]}")

                elif action == "opt_check_reg":
                    oldest_dt = None
                    try:
                        msgs = await client.get_messages(777000, limit=1, reverse=True)
                        if msgs and hasattr(msgs[0], "date") and msgs[0].date:
                            oldest_dt = msgs[0].date
                    except Exception:
                        pass
                    creation_info = get_account_creation_info(me.id, oldest_dt, lang=u_lang)
                    results.append(f"`{s_name}` {get_res_text('check_reg', info=creation_info)}")
                    success_count += 1
                    logging.info(f"[TASK] ⏰ {s_name} ({phone_str}) -> Reg Date: {creation_info}")

                elif action == "opt_add_2fa":
                    pwd = payload.get("password")
                    await client.edit_2fa(new_password=pwd)
                    results.append(f"`{s_name}` {get_res_text('2fa_added')}")
                    success_count += 1
                    logging.info(f"[SECURITY] 🔐 {s_name} ({phone_str}) -> 2FA Added/Updated")
                    if json_path and os.path.exists(json_path):
                        try:
                            json_meta["twoFA"] = pwd
                            json_meta["2fa"] = pwd
                            json_meta["password"] = pwd
                            with open(json_path, "w", encoding="utf-8") as jf:
                                json.dump(json_meta, jf, indent=2)
                        except Exception:
                            pass

                elif action == "opt_remove_2fa":
                    pwd = payload.get("password") or extract_2fa_password(json_meta)
                    await client.edit_2fa(current_password=pwd, new_password=None)
                    results.append(f"`{s_name}` {get_res_text('2fa_removed')}")
                    success_count += 1
                    logging.info(f"[SECURITY] 🔓 {s_name} ({phone_str}) -> 2FA Removed")
                    if json_path and os.path.exists(json_path):
                        try:
                            for k in ["twoFA", "twofa", "2fa", "2FA", "two_fa", "two_factor", "password", "cloud_password", "two_step"]:
                                json_meta.pop(k, None)
                            with open(json_path, "w", encoding="utf-8") as jf:
                                json.dump(json_meta, jf, indent=2)
                        except Exception:
                            pass

                elif action == "opt_clean_chats":
                    count = 0
                    async for d in client.iter_dialogs():
                        try:
                            await client.delete_dialog(d.entity)
                            count += 1
                        except Exception:
                            pass

                    # Wipe contacts
                    c_wiped = 0
                    try:
                        contacts_res = await client(functions.contacts.GetContactsRequest(hash=0))
                        if contacts_res and hasattr(contacts_res, "users") and contacts_res.users:
                            user_inputs = []
                            for u in contacts_res.users:
                                try:
                                    if hasattr(u, "access_hash") and u.access_hash is not None:
                                        user_inputs.append(types.InputUser(user_id=u.id, access_hash=u.access_hash))
                                    else:
                                        user_inputs.append(await client.get_input_entity(u))
                                except Exception:
                                    pass
                            if user_inputs:
                                await client(functions.contacts.DeleteContactsRequest(id=user_inputs))
                                c_wiped = len(user_inputs)
                        await client(functions.contacts.ResetSavedRequest())
                    except Exception:
                        pass

                    # Wipe username
                    un_wiped = False
                    try:
                        await client(functions.account.UpdateUsernameRequest(username=""))
                        un_wiped = True
                    except Exception:
                        pass

                    # Wipe bio
                    bio_wiped = False
                    try:
                        await client(UpdateProfileRequest(about=""))
                        bio_wiped = True
                    except Exception:
                        pass

                    results.append(f"`{s_name}` {get_res_text('wiped', chats=count, contacts=c_wiped, u_sym='🗑️' if un_wiped else '➖', b_sym='🗑️' if bio_wiped else '➖')}")
                    success_count += 1
                    logging.info(f"[TASK] 🧹 {s_name} ({phone_str}) -> Wiped chats ({count}) & contacts ({c_wiped})")

                elif action == "opt_kick_devices":
                    try:
                        await client(functions.auth.ResetAuthorizationsRequest())
                        results.append(f"`{s_name}` {get_res_text('kicked_success')}")
                        success_count += 1
                        logging.info(f"[SECURITY] 🚪 {s_name} ({phone_str}) -> Kicked other devices")
                    except Exception as ke:
                        err_str = str(ke).upper()
                        if "FRESH_RESET_AUTHORISATION_FORBIDDEN" in err_str or "FRESH_RESET" in err_str:
                            results.append(f"`{s_name}` {get_res_text('kicked_need_24h')}")
                            logging.warning(f"[WARNING] ⏳ {s_name} ({phone_str}) -> Needs 24h wait to kick devices")
                        else:
                            results.append(f"`{s_name}` {get_res_text('kicked_failed', detail=str(ke)[:20])}")
                            logging.warning(f"[DEAD] 🔴 {s_name} ({phone_str}) -> Kick failed: {str(ke)[:25]}")
                        fail_count += 1

                elif action == "opt_logout_account":
                    try:
                        await client(functions.auth.LogOutRequest())
                        results.append(f"`{s_name}` {get_res_text('logged_out')}")
                        success_count += 1
                        logging.info(f"[SECURITY] ❌ {s_name} ({phone_str}) -> Logged out")
                    except Exception as le:
                        results.append(f"`{s_name}` {get_res_text('logout_failed', detail=str(le)[:20])}")
                        logging.warning(f"[DEAD] 🔴 {s_name} ({phone_str}) -> Logout failed: {str(le)[:25]}")
                        fail_count += 1

                elif action == "opt_update_name":
                    fn = payload.get("first_name", "")
                    ln = payload.get("last_name", "")
                    await client(UpdateProfileRequest(first_name=fn, last_name=ln))
                    results.append(f"`{s_name}` {get_res_text('renamed', name=f'{fn} {ln}'.strip())}")
                    success_count += 1
                    logging.info(f"[TASK] ✏️ {s_name} ({phone_str}) -> Renamed to: {fn} {ln}".strip())

                elif action == "opt_update_photo":
                    p_path = payload.get("photo_path")
                    if p_path and os.path.exists(p_path):
                        uploaded = await client.upload_file(p_path)
                        await client(UploadProfilePhotoRequest(file=uploaded))
                        results.append(f"`{s_name}` {get_res_text('photo_updated')}")
                        success_count += 1
                        logging.info(f"[TASK] 🖼️ {s_name} ({phone_str}) -> Profile photo updated")
                    else:
                        results.append(f"`{s_name}` {get_res_text('image_missing')}")
                        fail_count += 1

                elif action == "opt_check_spam":
                    await client.send_message("@SpamBot", "/start")
                    await asyncio.sleep(1.8)
                    s_msgs = await client.get_messages("@SpamBot", limit=1)
                    ans = s_msgs[0].text.replace('\n', ' ') if s_msgs else "No reply"
                    ans_lower = ans.lower()
                    if "good news" in ans_lower or "free from any restrictions" in ans_lower:
                        desc = get_t(user_id, "clean_no_spam")
                    elif any(k in ans_lower for k in ["limited", "restricted", "spammer", "blocked", "unfortunately"]):
                        desc = f"{get_t(user_id, 'spammed_prefix')} {ans[:35]}..."
                    elif ans == "No reply":
                        desc = get_t(user_id, "no_response_spambot")
                    else:
                        desc = f"{get_t(user_id, 'restricted_prefix')} {ans[:30]}..."
                    results.append(f"`{s_name}` {desc}")
                    success_count += 1
                    logging.info(f"[TASK] 🛡️ {s_name} ({phone_str}) -> SpamBot: {desc}")

                elif action == "opt_reset_2fa":
                    pwd_info = await client(functions.account.GetPasswordRequest())
                    if not pwd_info.has_password:
                        results.append(f"`{s_name}` {get_res_text('no_2fa_enabled')}")
                        success_count += 1
                    else:
                        try:
                            await client(RequestPasswordRecoveryRequest())
                            results.append(f"`{s_name}` {get_res_text('reset_initiated')}")
                            success_count += 1
                        except Exception:
                            results.append(f"`{s_name}` {get_res_text('cooling_period')}")
                            success_count += 1
            except Exception as ex:
                if is_live and f_path in live_accounts:
                    live_accounts.remove(f_path)
                results.append(f"`{s_name}` {format_error(ex)}")
                dead_accounts.append(f_path)
                fail_count += 1
                logging.info(f"[DEAD] 🔴 {s_name} -> {format_error(ex)}")
            finally:
                await safe_disconnect(client)

        async def safe_worker_wrapper(f_path: str):
            nonlocal fail_count, completed
            task_timeout = 90.0 if action == "opt_clean_chats" else 65.0
            try:
                async with user_semaphore:
                    async with GLOBAL_SEMAPHORE:
                        await asyncio.wait_for(single_account_task(f_path), timeout=task_timeout)
            except asyncio.TimeoutError:
                s_name = os.path.basename(f_path)
                results.append(f"`{s_name}` {get_res_text('timeout')}")
                dead_accounts.append(f_path)
                fail_count += 1
                logging.warning(f"[WARNING] ⚠️ {s_name} -> TIMEOUT (Server slow/unresponsive)")
            except Exception as outer_e:
                logging.error(f"Worker task error on {f_path}: {outer_e}")
            finally:
                completed += 1
                await editor.edit(f"{get_t(user_id, 'processing')}\n{render_progress_bar(completed, total)}")

        await asyncio.gather(*(safe_worker_wrapper(f) for f in session_files))
        elapsed_sec = round(time.time() - start_time, 1)
        logging.info(f"[SUCCESS] ✅ Completed [{tool_label}] for User {user_id}: {len(live_accounts)} Live, {fail_count} Dead/Failed (Total: {total}) in {elapsed_sec}s")
        await editor.edit(f"{get_t(user_id, 'processing')}\n{render_progress_bar(total, total)}", force=True)

        # Copy verified live sessions to persistent export storage
        persisted_live_accounts = []
        if action == "opt_check_live" and live_accounts:
            live_storage = os.path.join(user_dir, "last_live_check")
            shutil.rmtree(live_storage, ignore_errors=True)
            os.makedirs(live_storage, exist_ok=True)
            for lf in live_accounts:
                if os.path.exists(lf):
                    dest = os.path.join(live_storage, os.path.basename(lf))
                    shutil.copy2(lf, dest)
                    persisted_live_accounts.append(dest)
                    json_src = find_paired_json(lf)
                    if json_src and os.path.exists(json_src):
                        shutil.copy2(json_src, os.path.join(live_storage, os.path.basename(json_src)))

        # Store for action buttons (Export Live / Clean Dead)
        user_last_check[user_id] = {
            "live": persisted_live_accounts if action == "opt_check_live" else live_accounts,
            "dead": dead_accounts
        }

        elapsed = round(time.time() - start_time, 2)
        success_rate = int((success_count / total) * 100) if total > 0 else 0

        # ─── Generate Official Enterprise .txt Report File ───
        file_prefix = ACTION_FILE_PREFIXES.get(action, "Report_Tool_Execution")
        report_filename = f"{file_prefix}_{time.strftime('%Y%m%d_%H%M%S')}.txt"
        report_filepath = os.path.join(user_dir, report_filename)

        tool_title_display = get_tool_name(action, u_lang)

        sep_double = "=" * 80
        sep_single = "-" * 80

        if u_lang == "zh":
            report_lines = [
                sep_double,
                "                       A TAO TOOL TG — 官方任务执行报告                          ",
                sep_double,
                f"  功能模块       : {tool_title_display}",
                f"  账号总数       : {total} 个账号",
                f"  成功数量       : {success_count} 个 ({success_rate}%)",
                f"  失败 / 失效    : {fail_count} 个",
                f"  任务耗时       : {elapsed} 秒",
                f"  生成时间       : {time.strftime('%Y-%m-%d %H:%M:%S UTC')}",
                sep_double,
                "",
                "================================== 账号执行详情 ==================================",
                f"{'[序号]':<8}{'[Session 账号]':<35}{'[状态 / 执行结果]'}",
                sep_single
            ]
        elif u_lang == "km":
            report_lines = [
                sep_double,
                "                       A TAO TOOL TG — របាយការណ៍ផ្លូវការ                          ",
                sep_double,
                f"  មុខងារ (Tool)      : {tool_title_display}",
                f"  ចំនួនសរុប (Total)   : {total} គណនី",
                f"  ជោគជ័យ (Success)   : {success_count} គណនី ({success_rate}%)",
                f"  បរាជ័យ (Failed/Dead): {fail_count} គណនី",
                f"  រយៈពេល (Elapsed)   : {elapsed} វិនាទី",
                f"  កាលបរិច្ឆេទ        : {time.strftime('%Y-%m-%d %H:%M:%S UTC')}",
                sep_double,
                "",
                "============================= ព័ត៌មានលម្អិតតាមគណនី =============================",
                f"{'[ល.រ]':<8}{'[ឯកសារ Session]':<35}{'[ស្ថានភាព / លទ្ធផល]'}",
                sep_single
            ]
        else:
            report_lines = [
                sep_double,
                "                       A TAO TOOL TG — OFFICIAL REPORT                          ",
                sep_double,
                f"  Tool Module    : {tool_title_display}",
                f"  Total Accounts : {total}",
                f"  Success Count  : {success_count} ({success_rate}%)",
                f"  Failed / Dead  : {fail_count}",
                f"  Execution Time : {elapsed} seconds",
                f"  Generated Time : {time.strftime('%Y-%m-%d %H:%M:%S UTC')}",
                sep_double,
                "",
                "============================== ACCOUNT DETAILS =================================",
                f"{'[No.]':<8}{'[Session Account]':<35}{'[Status / Result]'}",
                sep_single
            ]

        for idx, res_item in enumerate(results, 1):
            clean_res = res_item.replace("`", "").strip()
            if " " in clean_res:
                parts = clean_res.split(" ", 1)
                acc_col = parts[0]
                res_col = parts[1]
                report_lines.append(f"[{idx:03d}]  {acc_col:<33} ->  {res_col}")
            else:
                report_lines.append(f"[{idx:03d}]  {clean_res}")
                acc_col = clean_res

            if action == "opt_check_devices" and acc_col in device_reports:
                for dev_line in device_reports[acc_col]:
                    report_lines.append(f"     {dev_line}")
                report_lines.append("")

        report_lines.append(sep_single)
        report_lines.append(sep_double)
        report_lines.append("                    A TAO TOOL TG • PROFESSIONAL AUTOMATION                     ")
        report_lines.append(sep_double)

        try:
            with open(report_filepath, "w", encoding="utf-8") as rf:
                rf.write("\n".join(report_lines))
        except Exception as fe:
            logging.error(f"Error writing report file: {fe}")

        # Result Action Buttons (Export Live / Return Home)
        result_btns = []
        if action == "opt_check_live" and live_accounts:
            result_btns.append([Button.inline(get_t(user_id, "btn_export_live_zip"), b"opt_export_live_zip")])

        result_btns.append([Button.inline(get_t(user_id, "btn_back_home"), b"opt_back_home")])

        # VIP Card Caption attached directly to the .txt report file
        vip_file_captions = {
            "km": (
                "💎 **ដំណើរការរួចរាល់ជាស្ថាពរ (Task Completed)!**\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"🛠️ **មុខងារ (Tool):** **{tool_title_display}**\n"
                f"📊 **ចំនួនសរុប (Total):** `{total}` គណនី\n"
                f"✅ **ជោគជ័យ (Success):** `{success_count}` គណនី ({success_rate}%)\n"
                f"❌ **បរាជ័យ / ខូច (Failed):** `{fail_count}` គណនី\n"
                f"⏱️ **រយៈពេល (Elapsed):** `{elapsed}s`\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "📄 **ឯកសាររបាយការណ៍ (Attached Report):**\n"
                f"  └ 📝 `{report_filename}`\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "👉 _សូមចុចលើ File .txt ខាងលើ ដើម្បីបើកមើលព័ត៌មានលម្អិតគ្រប់គណនីទាំងអស់។_"
            ),
            "en": (
                "💎 **Task Completed Successfully!**\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"🛠️ **Tool Module:** **{tool_title_display}**\n"
                f"📊 **Total Accounts:** `{total}`\n"
                f"✅ **Successful:** `{success_count}` ({success_rate}%)\n"
                f"❌ **Failed / Dead:** `{fail_count}`\n"
                f"⏱️ **Execution Time:** `{elapsed}s`\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "📄 **Attached Report File:**\n"
                f"  └ 📝 `{report_filename}`\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "👉 _Click on the .txt file above to view complete account details._"
            ),
            "zh": (
                "💎 **任务执行完成 (Task Completed)！**\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"🛠️ **功能模块:** **{tool_title_display}**\n"
                f"📊 **处理总数:** `{total}` 个账号\n"
                f"✅ **执行成功:** `{success_count}` 个 ({success_rate}%)\n"
                f"❌ **失败 / 失效:** `{fail_count}` 个\n"
                f"⏱️ **任务耗时:** `{elapsed}s`\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "📄 **生成报告文件 (Attached Report):**\n"
                f"  └ 📝 `{report_filename}`\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "👉 _点击上方 .txt 附件即可查看所有账号的完整执行详情。_"
            )
        }
        file_cap = vip_file_captions.get(user_lang.get(user_id, "km"), vip_file_captions["en"])

        # Delete progress message cleanly
        try:
            await status_msg.delete()
        except Exception:
            pass

        # Ensure client is attached to the active running event loop
        target_client = getattr(status_msg, "client", None) or bot
        try:
            curr_loop = asyncio.get_running_loop()
            target_client._loop = curr_loop
            bot._loop = curr_loop
        except Exception:
            pass

        # Send official VIP report file with buttons
        if os.path.exists(report_filepath):
            try:
                await target_client.send_file(
                    user_id,
                    report_filepath,
                    caption=file_cap,
                    buttons=result_btns
                )
            except Exception as sfe:
                logging.error(f"Error sending report file: {sfe}")
                try:
                    await target_client.send_message(user_id, file_cap, buttons=result_btns)
                except Exception as sme:
                    logging.error(f"Error fallback sending report message: {sme}")
        else:
            await target_client.send_message(user_id, file_cap, buttons=result_btns)

    except Exception as general_ex:
        logging.error(f"process_buffered_files error: {general_ex}")
        target_client = getattr(status_msg, "client", None) or bot
        try:
            await editor.edit(f"⚠️ **Error:** {format_error(general_ex)}", buttons=main_dashboard(user_id), force=True)
        except Exception:
            try:
                await target_client.send_message(user_id, f"⚠️ **Error:** {format_error(general_ex)}", buttons=main_dashboard(user_id))
            except Exception:
                pass
    finally:
        state_after = user_state.get(user_id, {})
        curr_stage = state_after.get("stage", "")
        if curr_stage in ["awaiting_interactive_old_2fa", "awaiting_choice_new_2fa", "viewing_otp_list"] or user_id in user_recreate_pending:
            busy_users.discard(user_id)
        else:
            shutil.rmtree(batch_dir, ignore_errors=True)
            user_state.pop(user_id, None)
            busy_users.discard(user_id)

# ─── Startup ───

async def main():
    def loop_exception_handler(loop, context):
        exc = context.get("exception")
        msg = context.get("message", "")
        # Suppress harmless coroutine / generator exit and connection reset during shutdown
        if isinstance(exc, (GeneratorExit, RuntimeError)) and "coroutine ignored GeneratorExit" in str(exc):
            return
        if "coroutine ignored GeneratorExit" in msg:
            return
        if isinstance(exc, (asyncio.CancelledError, ConnectionResetError)):
            return
        if exc:
            logging.error(f"Event loop exception: {exc}")

    try:
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(loop_exception_handler)
        bot._loop = loop
    except Exception:
        pass

    asyncio.create_task(cleanup_old_files_loop())
    print("🚀 A tao Tool TG Bot starting...")
    logging.info("[SYSTEM] Initializing 24/7 Production Keepalive Engine...")

    while True:
        try:
            if not bot.is_connected():
                token_to_use = str(BOT_TOKEN).strip().strip("'\"")
                bot.api_id = int(DEFAULT_API_ID)
                bot.api_hash = str(DEFAULT_API_HASH).strip()
                logging.info(f"[CONNECT] Starting Telegram bot connection (Bot ID: {token_to_use.split(':')[0]}, API ID: {bot.api_id})...")
                
                await bot.connect()
                me = await bot.get_me()
                if me is None:
                    logging.info("[AUTH] Session not yet authorized. Authorizing bot with bot_token...")
                    await bot.sign_in(bot_token=token_to_use)
                    me = await bot.get_me()

                # Persist session string so container restarts never trigger repeated token login / FloodWait
                try:
                    curr_str = bot.session.save()
                    if curr_str:
                        with open(SESSION_STRING_FILE, "w", encoding="utf-8") as f:
                            f.write(curr_str)
                        logging.info(f"[SESSION] Successfully saved active bot session to {SESSION_STRING_FILE}")
                except Exception as save_err:
                    logging.warning(f"[SESSION] Could not persist session string: {save_err}")

                print(f"✅ Online and ready: @{getattr(me, 'username', 'Bot')} ({getattr(me, 'id', '')})!")
                logging.info(f"[SYSTEM] Bot @{getattr(me, 'username', '')} is online and listening to commands.")
            await bot.run_until_disconnected()
        except asyncio.CancelledError:
            break
        except FloodWaitError as flood_err:
            wait_s = flood_err.seconds
            logging.warning(f"[RATE_LIMIT] Telegram server requires security cooldown of {wait_s}s (~{round(wait_s/60, 1)} minutes). Waiting safely before reconnecting...")
            try:
                await bot.disconnect()
            except Exception:
                pass
            await asyncio.sleep(wait_s + 2)
        except (ConnectionError, OSError) as net_err:
            logging.warning(f"[WARNING] Bot network interrupted ({net_err}). Reconnecting in 5s...")
            try:
                await bot.disconnect()
            except Exception:
                pass
            await asyncio.sleep(5)
        except Exception as e:
            logging.error(f"[ERROR] Bot main loop exception: {e}\n{traceback.format_exc()}")
            try:
                await bot.disconnect()
            except Exception:
                pass
            await asyncio.sleep(5)

if __name__ == "__main__":
    asyncio.run(main())