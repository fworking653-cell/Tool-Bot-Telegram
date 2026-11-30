import os
import sys
import time
import json
import re
import asyncio
import psutil
import shutil
import zipfile
import threading
import subprocess
import webbrowser
import queue
import winreg
from typing import Dict, List, Optional, Tuple, Any

import customtkinter as ctk
import tkinter as tk
from tkinter import messagebox, filedialog
from PIL import Image
import pystray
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

# Set CustomTkinter Appearance
ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("green")

# Suppress harmless asyncio / socket / pyaes unraisable GC exceptions
def _global_unraisablehook(unraisable):
    obj = str(getattr(unraisable, "object", ""))
    exc = str(getattr(unraisable, "exc_value", ""))
    if "Connection._recv_loop" in obj or "pyaes" in obj or "GeneratorExit" in exc:
        return
    if "coroutine" in obj and ("GeneratorExit" in exc or "cancelled" in exc.lower()):
        return

sys.unraisablehook = _global_unraisablehook

def find_project_root() -> str:
    candidates = []
    
    # Check saved settings if present
    settings_fallback = os.path.join(os.path.dirname(os.path.abspath(sys.executable if getattr(sys, 'frozen', False) else __file__)), "app_settings.json")
    if os.path.exists(settings_fallback):
        try:
            with open(settings_fallback, "r", encoding="utf-8") as f:
                s = json.load(f)
                if s.get("custom_bot_dir") and os.path.exists(os.path.join(s["custom_bot_dir"], "bot.py")):
                    return s["custom_bot_dir"]
        except Exception:
            pass

    # 1. Current working directory
    candidates.append(os.getcwd())

    # 2. Executable location and parent folders
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        candidates.append(exe_dir)
        candidates.append(os.path.abspath(os.path.join(exe_dir, "..")))
        candidates.append(os.path.abspath(os.path.join(exe_dir, "..", "..")))
        candidates.append(os.path.abspath(os.path.join(exe_dir, "..", "..", "..")))

    # 3. File location and parent folders
    try:
        cur_file_dir = os.path.dirname(os.path.abspath(__file__))
        candidates.append(cur_file_dir)
        candidates.append(os.path.abspath(os.path.join(cur_file_dir, "..")))
        candidates.append(os.path.abspath(os.path.join(cur_file_dir, "..", "..")))
        candidates.append(os.path.abspath(os.path.join(cur_file_dir, "..", "..", "..")))
    except Exception:
        pass

    for c in candidates:
        if c and os.path.isdir(c) and os.path.exists(os.path.join(c, "bot.py")):
            return c

    # Fallback to current working directory or executable dir
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))

def is_real_python(path: Optional[str]) -> bool:
    if not path or not os.path.isfile(path):
        return False
    if "windowsapps" in path.lower():
        return False
    try:
        res = subprocess.run(
            [path, "-c", "import sys, telethon; print('OK')"],
            capture_output=True,
            text=True,
            timeout=2.5
        )
        return res.returncode == 0 and "OK" in res.stdout
    except Exception:
        return False

def get_python_executable() -> Optional[str]:
    if not getattr(sys, "frozen", False):
        if is_real_python(sys.executable):
            return sys.executable

    # 1. Check standard Windows python locations
    candidates = [
        r"C:\Users\MY PC\AppData\Local\Programs\Python\Python311\python.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Python\Python311\python.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Python\Python312\python.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Python\Python310\python.exe"),
        r"C:\Python311\python.exe",
        r"C:\Python312\python.exe",
        r"C:\Python310\python.exe",
        r"C:\Program Files\Python311\python.exe",
        r"C:\Program Files\Python312\python.exe",
    ]
    for c in candidates:
        if is_real_python(c):
            return c

    # 2. Check system PATH (strictly skipping Microsoft Store fake stubs)
    for cmd in ["python", "python3", "py"]:
        p = shutil.which(cmd)
        if p and not p.lower().endswith("a_tao_tool_tg_manager.exe") and is_real_python(p):
            return p

    return None

# Constants & Paths
BASE_DIR = find_project_root()
BOT_SCRIPT = os.path.join(BASE_DIR, "bot.py")
CONFIG_FILE = os.path.join(BASE_DIR, "admin_config.json")
APP_SETTINGS_FILE = os.path.join(BASE_DIR, "app_settings.json")

def get_resource_path(filename: str) -> str:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        meipass_path = os.path.join(sys._MEIPASS, filename)
        if os.path.exists(meipass_path):
            return meipass_path
    base_path = os.path.join(BASE_DIR, filename)
    if os.path.exists(base_path):
        return base_path
    if getattr(sys, "frozen", False):
        exe_path = os.path.join(os.path.dirname(sys.executable), filename)
        if os.path.exists(exe_path):
            return exe_path
    return base_path

ICON_PATH = get_resource_path("app_icon.png")
ICON_ICO_PATH = get_resource_path("app_icon.ico")
DATA_DIR = os.path.join(BASE_DIR, "user_data")
REG_STARTUP_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
REG_APP_NAME = "A_tao_Tool_TG_Manager"

# ─── Settings & Registry Utilities ───

def load_app_settings() -> dict:
    defaults = {
        "auto_start_bot": False,
        "auto_restart_on_crash": True,
        "minimize_to_tray": True,
        "font_size": 12,
        "dark_theme": True
    }
    if not os.path.exists(APP_SETTINGS_FILE):
        try:
            with open(APP_SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump(defaults, f, indent=2)
        except Exception:
            pass
        return defaults
    try:
        with open(APP_SETTINGS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            for k, v in defaults.items():
                if k not in data:
                    data[k] = v
            return data
    except Exception:
        return defaults

_gui_json_lock = threading.Lock()

def atomic_save_json(filepath: str, data: Any):
    with _gui_json_lock:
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
                    print(f"Error saving {filepath}: {e}")
            finally:
                if os.path.exists(temp_file):
                    try:
                        os.remove(temp_file)
                    except Exception:
                        pass

def save_app_settings(settings: dict):
    atomic_save_json(APP_SETTINGS_FILE, settings)

def is_windows_startup_enabled() -> bool:
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_STARTUP_KEY, 0, winreg.KEY_READ)
        try:
            val, _ = winreg.QueryValueEx(key, REG_APP_NAME)
            winreg.CloseKey(key)
            return bool(val)
        except FileNotFoundError:
            winreg.CloseKey(key)
            return False
    except Exception:
        return False

def set_windows_startup(enabled: bool) -> bool:
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_STARTUP_KEY, 0, winreg.KEY_WRITE)
        if enabled:
            if getattr(sys, "frozen", False):
                app_path = f'"{sys.executable}"'
            else:
                py_exe = sys.executable.replace("python.exe", "pythonw.exe")
                app_path = f'"{py_exe}" "{os.path.abspath(__file__)}"'
            winreg.SetValueEx(key, REG_APP_NAME, 0, winreg.REG_SZ, app_path)
        else:
            try:
                winreg.DeleteValue(key, REG_APP_NAME)
            except FileNotFoundError:
                pass
        winreg.CloseKey(key)
        return True
    except Exception as e:
        print(f"Error setting startup: {e}")
        return False

def load_admin_config() -> dict:
    default_config = {
        "admin_ids": [8325031590],
        "access_mode": "public",
        "maintenance_mode": False,
        "device_mode": "all_computer",
        "whitelist_users": [8325031590],
        "banned_users": [],
        "all_users": {}
    }
    if not os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(default_config, f, indent=2)
        except Exception:
            pass
        return default_config
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            for k, v in default_config.items():
                if k not in data:
                    data[k] = v
            return data
    except Exception:
        return default_config

def save_admin_config(cfg: dict):
    atomic_save_json(CONFIG_FILE, cfg)

# ─── Standard Real-Time Terminal Log Classifier & Filter ───

def classify_and_filter_log_line(line: str) -> Optional[Tuple[str, str]]:
    if not line:
        return None
    line = line.strip()
    if not line:
        return None

    # Filter out Telethon routine keepalive reconnect noise, GeneratorExit & unraisable socket traces
    ignored_subs = (
        "Server closed the connection",
        "Connection closed while receiving data",
        "Closing current connection to begin reconnect",
        "TcpFull",
        "coroutine ignored GeneratorExit",
        "Task was destroyed but it is pending",
        "Event loop is closed",
        "Connection to 91.108.",
        "Exception ignored in:",
        "Connection._recv_loop",
        "pyaes",
    )
    if any(sub in line for sub in ignored_subs):
        return None

    # Clean redundant timestamp if already present at start of line
    line = re.sub(r'^\d{4}-\d{2}-\d{2}[\sT]\d{2}:\d{2}:\d{2}(?:[,\.]\d+)?\s*', '', line)

    clean_lower = line.lower()

    # Accurate level detection:
    if "[system]" in clean_lower:
        lvl = "SYSTEM"
    elif "[dead]" in clean_lower:
        lvl = "DEAD"
    elif "[live]" in clean_lower:
        lvl = "LIVE"
    elif "[error]" in clean_lower or "[critical]" in clean_lower or "traceback (most recent call last)" in clean_lower:
        lvl = "ERROR"
    elif "[warning]" in clean_lower or "[warn]" in clean_lower or "floodwait" in clean_lower:
        lvl = "WARNING"
    elif any(k in clean_lower for k in ["[task]", "[upload]", "[convert]", "[merge]", "[rename]"]):
        lvl = "TASK"
    elif any(k in clean_lower for k in ["[user]", "[action]"]):
        lvl = "USER"
    elif any(k in clean_lower for k in ["[security]", "[otp]", "[recreate]", "[forward]"]):
        lvl = "SECURITY"
    elif "[success]" in clean_lower or "✅" in line or "🚀" in line or "online and ready" in clean_lower or "started successfully" in clean_lower:
        lvl = "SUCCESS"
    elif "[info]" in clean_lower:
        lvl = "INFO"
    elif clean_lower.startswith("error:") or clean_lower.startswith("exception:") or "failed to " in clean_lower or "cannot " in clean_lower:
        lvl = "ERROR"
    elif clean_lower.startswith("warning:") or clean_lower.startswith("warn:"):
        lvl = "WARNING"
    elif "successfully" in clean_lower:
        lvl = "SUCCESS"
    else:
        lvl = "INFO"

    return (lvl, line)


class LogStreamRedirector:
    def __init__(self, q: queue.Queue):
        self.q = q
        self.buf = ""

    def write(self, s: str):
        if not s:
            return
        self.buf += s
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            classified = classify_and_filter_log_line(line)
            if classified:
                self.q.put(classified)

    def flush(self):
        if self.buf:
            classified = classify_and_filter_log_line(self.buf)
            if classified:
                self.q.put(classified)
            self.buf = ""

    def isatty(self):
        return False

# ─── Bot Process Manager Class ───

class BotProcessManager:
    def __init__(self, log_queue: queue.Queue, on_status_change):
        self.process: Optional[subprocess.Popen] = None
        self.log_queue = log_queue
        self.on_status_change = on_status_change
        self.is_running = False
        self.start_time: Optional[float] = None
        self.stop_requested = False
        self.reader_thread: Optional[threading.Thread] = None
        self.bot_thread: Optional[threading.Thread] = None
        self.bot_loop: Optional[asyncio.AbstractEventLoop] = None
        self.mode = "subprocess"

    def start(self) -> Tuple[bool, str]:
        global BASE_DIR, BOT_SCRIPT, CONFIG_FILE, DATA_DIR
        if self.is_running:
            return False, "Bot is already running."

        # Refresh project root dynamically
        if not os.path.exists(BOT_SCRIPT):
            BASE_DIR = find_project_root()
            BOT_SCRIPT = os.path.join(BASE_DIR, "bot.py")
            CONFIG_FILE = os.path.join(BASE_DIR, "admin_config.json")
            DATA_DIR = os.path.join(BASE_DIR, "user_data")

        # Set working directory to project root so all relative paths resolve cleanly
        try:
            os.chdir(BASE_DIR)
        except Exception:
            pass

        # If running from source and external python is available, use subprocess
        python_bin = get_python_executable()
        has_external_py = bool(python_bin and is_real_python(python_bin))

        if not getattr(sys, "frozen", False) and has_external_py and os.path.exists(BOT_SCRIPT):
            self.mode = "subprocess"
            self.stop_requested = False
            try:
                creationflags = 0
                if sys.platform == "win32":
                    creationflags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP

                env = os.environ.copy()
                env["PYTHONUNBUFFERED"] = "1"
                env["PYTHONIOENCODING"] = "utf-8"

                self.process = subprocess.Popen(
                    [python_bin, BOT_SCRIPT],
                    cwd=BASE_DIR,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    creationflags=creationflags,
                    env=env
                )
                self.is_running = True
                self.start_time = time.time()
                self.on_status_change(True)

                self.reader_thread = threading.Thread(target=self._stream_logs, daemon=True)
                self.reader_thread.start()

                self.log_queue.put(("SUCCESS", f"[SYSTEM] Bot started (Subprocess PID: {self.process.pid})"))
                return True, "Bot started successfully."
            except Exception as e:
                self.log_queue.put(("WARNING", f"[SYSTEM] Subprocess start failed ({e}). Switching to Embedded Engine..."))

        # Standalone Embedded Engine (Runs 100% on ANY computer without Python installed)
        self.mode = "embedded"
        self.stop_requested = False
        try:
            self.is_running = True
            self.start_time = time.time()
            self.on_status_change(True)
            self.bot_thread = threading.Thread(target=self._run_embedded_bot, daemon=True)
            self.bot_thread.start()
            return True, "Bot started successfully (Embedded Standalone Engine)."
        except Exception as e:
            self.is_running = False
            self.on_status_change(False)
            return False, f"Failed to start embedded bot: {e}"

    def _run_embedded_bot(self):
        old_stdout = sys.stdout
        old_stderr = sys.stderr
        try:
            if sys.platform == "win32":
                try:
                    if not isinstance(asyncio.get_event_loop_policy(), asyncio.WindowsSelectorEventLoopPolicy):
                        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
                except Exception:
                    pass

            self.bot_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.bot_loop)

            # Suppress harmless coroutine / generator exit and connection reset during shutdown
            def _loop_err_handler(loop, context):
                exc = context.get("exception")
                msg = context.get("message", "")
                if isinstance(exc, (GeneratorExit, RuntimeError)) and "coroutine ignored GeneratorExit" in str(exc):
                    return
                if "coroutine ignored GeneratorExit" in msg:
                    return
                if isinstance(exc, (asyncio.CancelledError, ConnectionResetError)):
                    return
                if exc:
                    classified = classify_and_filter_log_line(f"[ERROR] Event Loop: {exc}")
                    if classified:
                        self.log_queue.put(classified)

            self.bot_loop.set_exception_handler(_loop_err_handler)

            # Redirect stdout/stderr to standard line-buffered log classifier
            sys.stdout = LogStreamRedirector(self.log_queue)
            sys.stderr = LogStreamRedirector(self.log_queue)

            self.log_queue.put(("SUCCESS", "[SYSTEM] Standalone Bot Engine initializing..."))

            # Ensure all paths are present in sys.path
            if BASE_DIR and BASE_DIR not in sys.path:
                sys.path.insert(0, BASE_DIR)
            if getattr(sys, "frozen", False):
                exe_dir = os.path.dirname(os.path.abspath(sys.executable))
                if exe_dir not in sys.path:
                    sys.path.insert(0, exe_dir)
                internal_dir = os.path.join(exe_dir, "_internal")
                if os.path.isdir(internal_dir) and internal_dir not in sys.path:
                    sys.path.insert(0, internal_dir)

            # Guarantee event loop is registered before module import
            asyncio.set_event_loop(self.bot_loop)

            # Import or reload bot module
            if "bot" in sys.modules:
                import importlib
                bot_mod = importlib.reload(sys.modules["bot"])
            else:
                import bot as bot_mod

            # Ensure bot client attaches to current loop
            if hasattr(bot_mod, "bot") and bot_mod.bot:
                bot_mod.bot._loop = self.bot_loop

            self.log_queue.put(("SUCCESS", "[SYSTEM] Bot online and listening to commands!"))
            self.bot_loop.run_until_complete(bot_mod.main())

        except asyncio.CancelledError:
            self.log_queue.put(("INFO", "[SYSTEM] Bot loop stopped gracefully."))
        except Exception as e:
            if not self.stop_requested:
                self.log_queue.put(("ERROR", f"[SYSTEM] Bot runtime error: {e}"))
        finally:
            sys.stdout = old_stdout
            sys.stderr = old_stderr
            self.is_running = False
            self.on_status_change(False)
            try:
                if self.bot_loop and not self.bot_loop.is_closed():
                    self.bot_loop.close()
            except Exception:
                pass
            self.log_queue.put(("WARNING", "[SYSTEM] Bot is now offline."))

    def _stream_logs(self):
        while self.process and self.process.poll() is None:
            try:
                line = self.process.stdout.readline()
                if line:
                    classified = classify_and_filter_log_line(line)
                    if classified:
                        self.log_queue.put(classified)
                else:
                    time.sleep(0.05)
            except Exception:
                break

        return_code = self.process.poll() if self.process else -1
        self.is_running = False
        self.on_status_change(False)
        self.log_queue.put(("WARNING", f"[SYSTEM] Bot process exited with code {return_code}."))

    def stop(self) -> Tuple[bool, str]:
        if not self.is_running:
            self.is_running = False
            self.on_status_change(False)
            return True, "Bot is not running."

        self.stop_requested = True
        self.log_queue.put(("INFO", "[SYSTEM] Stopping bot gracefully..."))

        if self.mode == "embedded":
            try:
                if self.bot_loop and self.bot_loop.is_running():
                    if "bot" in sys.modules:
                        bot_instance = getattr(sys.modules["bot"], "bot", None)
                        if bot_instance:
                            asyncio.run_coroutine_threadsafe(bot_instance.disconnect(), self.bot_loop)
                    self.bot_loop.call_soon_threadsafe(self.bot_loop.stop)
            except Exception as e:
                print(f"Error stopping embedded bot: {e}")
            if self.bot_thread and self.bot_thread.is_alive():
                try:
                    self.bot_thread.join(timeout=2.0)
                except Exception:
                    pass
            self.is_running = False
            self.on_status_change(False)
            self.log_queue.put(("SUCCESS", "[SYSTEM] Embedded bot stopped."))
            return True, "Bot stopped."

        # Subprocess mode
        if self.process:
            try:
                parent = psutil.Process(self.process.pid)
                children = parent.children(recursive=True)
                for child in children:
                    try:
                        child.terminate()
                    except Exception:
                        pass
                parent.terminate()

                try:
                    self.process.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    for child in children:
                        try:
                            child.kill()
                        except Exception:
                            pass
                    parent.kill()
                    self.process.kill()

                self.is_running = False
                self.on_status_change(False)
                self.log_queue.put(("SUCCESS", "[SYSTEM] Bot process stopped cleanly."))
                return True, "Bot stopped."
            except Exception as e:
                self.is_running = False
                self.on_status_change(False)
                return False, f"Error stopping bot: {e}"

        self.is_running = False
        self.on_status_change(False)
        return True, "Bot stopped."

    def get_stats(self) -> Tuple[str, float, float]:
        if not self.is_running:
            return "00:00:00", 0.0, 0.0
        uptime_sec = int(time.time() - (self.start_time or time.time()))
        h = uptime_sec // 3600
        m = (uptime_sec % 3600) // 60
        s = uptime_sec % 60
        uptime_str = f"{h:02d}h : {m:02d}m : {s:02d}s"

        cpu = 0.0
        mem_mb = 0.0
        try:
            pid = self.process.pid if self.process else os.getpid()
            p = psutil.Process(pid)
            cpu = p.cpu_percent(interval=None)
            mem_mb = round(p.memory_info().rss / (1024 * 1024), 1)
        except Exception:
            pass
        return uptime_str, cpu, mem_mb

# ─── Main GUI Application Window ───

class TelegramBotManagerApp(ctk.CTk):
    def __init__(self):
        super().__init__()

        self.title("A tao Tool TG — Bot Control Center (v2.0)")
        self.geometry("1180x750")
        self.minsize(1050, 680)

        if os.path.exists(ICON_ICO_PATH):
            try:
                self.iconbitmap(ICON_ICO_PATH)
            except Exception:
                pass

        self.settings = load_app_settings()
        self.log_queue = queue.Queue()

        self.bot_mgr = BotProcessManager(self.log_queue, self.on_bot_status_changed)

        self.tray_icon = None
        self.is_minimized_to_tray = False

        self.current_tab = "dashboard"
        self.auto_scroll_logs = tk.BooleanVar(value=True)
        self.font_size = self.settings.get("font_size", 12)

        self._create_ui()
        self._start_loops()

        if self.settings.get("auto_start_bot", False):
            self.after(1000, self.start_bot_action)

        self.protocol("WM_DELETE_WINDOW", self.on_close_window)

    def _create_ui(self):
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        # 1. Left Navigation Sidebar
        self.sidebar = ctk.CTkFrame(self, width=220, corner_radius=0)
        self.sidebar.grid(row=0, column=0, sticky="nsew")
        self.sidebar.grid_rowconfigure(8, weight=1)

        self.logo_label = ctk.CTkLabel(
            self.sidebar,
            text="💎 A TAO TOOL TG",
            font=ctk.CTkFont(size=18, weight="bold", family="Segoe UI")
        )
        self.logo_label.grid(row=0, column=0, padx=20, pady=(20, 5))

        self.sub_logo = ctk.CTkLabel(
            self.sidebar,
            text="⚡ Bot Controller v2.0",
            font=ctk.CTkFont(size=11),
            text_color="#00e6b4"
        )
        self.sub_logo.grid(row=1, column=0, padx=20, pady=(0, 15))

        self.sidebar_status_frame = ctk.CTkFrame(self.sidebar, fg_color="#18222d", corner_radius=8)
        self.sidebar_status_frame.grid(row=2, column=0, padx=15, pady=(0, 20), sticky="ew")

        self.sidebar_status_dot = ctk.CTkLabel(
            self.sidebar_status_frame,
            text="● STOPPED",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color="#ff4757"
        )
        self.sidebar_status_dot.pack(pady=8)

        self.tab_buttons = {}
        nav_items = [
            ("dashboard", "🏠  Dashboard & Logs"),
            ("analytics", "📊  Live Stats & Health"),
            ("users", "👥  Users Directory"),
            ("broadcast", "📢  Broadcast Hub"),
            ("settings", "⚙️  Settings & Storage")
        ]

        for idx, (tab_key, tab_label) in enumerate(nav_items, start=3):
            btn = ctk.CTkButton(
                self.sidebar,
                text=tab_label,
                font=ctk.CTkFont(size=13, weight="bold"),
                anchor="w",
                height=42,
                corner_radius=8,
                fg_color="transparent",
                text_color="#a4b0be",
                hover_color="#1e2d3b",
                command=lambda k=tab_key: self.switch_tab(k)
            )
            btn.grid(row=idx, column=0, padx=12, pady=4, sticky="ew")
            self.tab_buttons[tab_key] = btn

        self.btn_open_data = ctk.CTkButton(
            self.sidebar,
            text="📂 Open User Data",
            height=32,
            font=ctk.CTkFont(size=11),
            fg_color="#2f3542",
            hover_color="#57606f",
            command=self.open_user_data_folder
        )
        self.btn_open_data.grid(row=9, column=0, padx=15, pady=(5, 5), sticky="ew")

        self.btn_open_tg = ctk.CTkButton(
            self.sidebar,
            text="📱 Open Telegram Bot",
            height=32,
            font=ctk.CTkFont(size=11),
            fg_color="#24a1de",
            hover_color="#0088cc",
            command=lambda: webbrowser.open("https://t.me/InfoCheckToolsBot")
        )
        self.btn_open_tg.grid(row=10, column=0, padx=15, pady=(0, 20), sticky="ew")

        # 2. Main Content Container
        self.main_container = ctk.CTkFrame(self, fg_color="#0f1722", corner_radius=0)
        self.main_container.grid(row=0, column=1, sticky="nsew")
        self.main_container.grid_rowconfigure(0, weight=1)
        self.main_container.grid_columnconfigure(0, weight=1)

        self.frames = {}

        self._create_dashboard_tab()
        self._create_analytics_tab()
        self._create_users_tab()
        self._create_broadcast_tab()
        self._create_settings_tab()

        self.switch_tab("dashboard")

    def _create_dashboard_tab(self):
        tab = ctk.CTkFrame(self.main_container, fg_color="transparent")
        self.frames["dashboard"] = tab

        tab.grid_rowconfigure(2, weight=1)
        tab.grid_columnconfigure(0, weight=1)

        top_bar = ctk.CTkFrame(tab, fg_color="#18222d", corner_radius=12)
        top_bar.grid(row=0, column=0, padx=20, pady=(20, 10), sticky="ew")
        top_bar.grid_columnconfigure(1, weight=1)

        status_box = ctk.CTkFrame(top_bar, fg_color="transparent")
        status_box.grid(row=0, column=0, padx=20, pady=15, sticky="w")

        self.lbl_dash_status = ctk.CTkLabel(
            status_box,
            text="● BOT IS STOPPED",
            font=ctk.CTkFont(size=16, weight="bold"),
            text_color="#ff4757"
        )
        self.lbl_dash_status.pack(anchor="w")

        self.lbl_dash_uptime = ctk.CTkLabel(
            status_box,
            text="⏱️ Uptime: 00:00:00   |   💾 RAM: 0.0 MB   |   ⚡ CPU: 0.0%",
            font=ctk.CTkFont(size=12),
            text_color="#747d8c"
        )
        self.lbl_dash_uptime.pack(anchor="w", pady=(2, 0))

        btn_box = ctk.CTkFrame(top_bar, fg_color="transparent")
        btn_box.grid(row=0, column=2, padx=20, pady=15, sticky="e")

        self.btn_start = ctk.CTkButton(
            btn_box,
            text="▶️  START BOT",
            font=ctk.CTkFont(size=14, weight="bold"),
            width=130,
            height=42,
            fg_color="#2ed573",
            hover_color="#26af5f",
            text_color="#ffffff",
            command=self.start_bot_action
        )
        self.btn_start.pack(side="left", padx=5)

        self.btn_stop = ctk.CTkButton(
            btn_box,
            text="⏹️  STOP BOT",
            font=ctk.CTkFont(size=14, weight="bold"),
            width=130,
            height=42,
            fg_color="#ff4757",
            hover_color="#d63031",
            text_color="#ffffff",
            state="disabled",
            command=self.stop_bot_action
        )
        self.btn_stop.pack(side="left", padx=5)

        self.btn_restart = ctk.CTkButton(
            btn_box,
            text="🔄  RESTART",
            font=ctk.CTkFont(size=14, weight="bold"),
            width=110,
            height=42,
            fg_color="#ffa502",
            hover_color="#e67e22",
            text_color="#ffffff",
            command=self.restart_bot_action
        )
        self.btn_restart.pack(side="left", padx=5)

        log_bar = ctk.CTkFrame(tab, fg_color="transparent")
        log_bar.grid(row=1, column=0, padx=20, pady=(5, 5), sticky="ew")

        ctk.CTkLabel(
            log_bar,
            text="📋 Real-Time Activity & Terminal Console:",
            font=ctk.CTkFont(size=13, weight="bold")
        ).pack(side="left")

        ctk.CTkCheckBox(
            log_bar,
            text="Auto-Scroll",
            variable=self.auto_scroll_logs,
            font=ctk.CTkFont(size=11),
            width=20
        ).pack(side="right", padx=(10, 0))

        ctk.CTkButton(
            log_bar,
            text="📋 Copy Logs",
            width=90,
            height=28,
            font=ctk.CTkFont(size=11),
            fg_color="#2f3542",
            hover_color="#57606f",
            command=self.copy_logs_action
        ).pack(side="right", padx=5)

        ctk.CTkButton(
            log_bar,
            text="💾 Export Log",
            width=90,
            height=28,
            font=ctk.CTkFont(size=11),
            fg_color="#2f3542",
            hover_color="#57606f",
            command=self.export_logs_action
        ).pack(side="right", padx=5)

        ctk.CTkButton(
            log_bar,
            text="🧹 Clear",
            width=70,
            height=28,
            font=ctk.CTkFont(size=11),
            fg_color="#2f3542",
            hover_color="#57606f",
            command=self.clear_logs_action
        ).pack(side="right", padx=5)

        self.txt_console = ctk.CTkTextbox(
            tab,
            font=ctk.CTkFont(family="Consolas", size=self.font_size),
            fg_color="#0b1118",
            text_color="#f1f2f6",
            corner_radius=10,
            wrap="none"
        )
        self.txt_console.grid(row=2, column=0, padx=20, pady=(0, 20), sticky="nsew")

        self.txt_console.tag_config("INFO", foreground="#70a1ff")
        self.txt_console.tag_config("SUCCESS", foreground="#2ed573")
        self.txt_console.tag_config("WARNING", foreground="#ffa502")
        self.txt_console.tag_config("ERROR", foreground="#ff4757")
        self.txt_console.tag_config("SYSTEM", foreground="#00e6b4")
        self.txt_console.tag_config("LIVE", foreground="#2ed573")
        self.txt_console.tag_config("DEAD", foreground="#ff4757")
        self.txt_console.tag_config("TASK", foreground="#a55eea")
        self.txt_console.tag_config("USER", foreground="#1e90ff")
        self.txt_console.tag_config("SECURITY", foreground="#eccc68")

        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        self.txt_console.insert("end", f"💎 [A TAO TOOL TG] Console initialized at {now_str}\n", "SYSTEM")

    def _create_analytics_tab(self):
        tab = ctk.CTkFrame(self.main_container, fg_color="transparent")
        self.frames["analytics"] = tab
        tab.grid_columnconfigure((0, 1, 2), weight=1)

        header = ctk.CTkFrame(tab, fg_color="#18222d", corner_radius=12)
        header.grid(row=0, column=0, columnspan=3, padx=20, pady=20, sticky="ew")

        ctk.CTkLabel(
            header,
            text="📊 Real-Time Analytics & System Health Monitor",
            font=ctk.CTkFont(size=16, weight="bold")
        ).pack(side="left", padx=20, pady=15)

        ctk.CTkButton(
            header,
            text="🔄 Refresh Stats",
            width=120,
            height=32,
            command=self.refresh_analytics_data
        ).pack(side="right", padx=20, pady=15)

        self.stat_cards = {}
        card_defs = [
            ("total_users", "👥 Total Users", "0", "#2ed573", 0, 0),
            ("active_today", "⚡ Active Users Today", "0", "#00d2d3", 0, 1),
            ("whitelist", "🔒 Whitelist Users", "0", "#70a1ff", 0, 2),
            ("banned", "🚫 Banned Users", "0", "#ff4757", 1, 0),
            ("admins", "👑 Bot Admins", "0", "#ffa502", 1, 1),
            ("storage_size", "💾 Storage Used", "0.0 MB", "#a55eea", 1, 2),
        ]

        cards_container = ctk.CTkFrame(tab, fg_color="transparent")
        cards_container.grid(row=1, column=0, columnspan=3, padx=20, pady=10, sticky="nsew")
        cards_container.grid_columnconfigure((0, 1, 2), weight=1)

        for key, title, def_val, color, r, c in card_defs:
            card = ctk.CTkFrame(cards_container, fg_color="#18222d", corner_radius=10)
            card.grid(row=r, column=c, padx=8, pady=8, sticky="nsew")

            ctk.CTkLabel(card, text=title, font=ctk.CTkFont(size=13), text_color="#a4b0be").pack(padx=15, pady=(15, 5), anchor="w")
            lbl_val = ctk.CTkLabel(card, text=def_val, font=ctk.CTkFont(size=24, weight="bold"), text_color=color)
            lbl_val.pack(padx=15, pady=(0, 15), anchor="w")
            self.stat_cards[key] = lbl_val

        health_card = ctk.CTkFrame(tab, fg_color="#18222d", corner_radius=10)
        health_card.grid(row=2, column=0, columnspan=3, padx=20, pady=(15, 20), sticky="ew")

        ctk.CTkLabel(health_card, text="🛡️ System & Gateway Health:", font=ctk.CTkFont(size=14, weight="bold")).pack(padx=20, pady=(15, 8), anchor="w")

        self.lbl_health_details = ctk.CTkLabel(
            health_card,
            text="• Telegram API: Configured & Ready\n• Python Environment: 3.11 Windows Selector EventLoop\n• Session Engine: OpenTele + Telethon SQLite (100% Windows Compatible)\n• Data Directory: user_data (Active)",
            font=ctk.CTkFont(size=12),
            justify="left"
        )
        self.lbl_health_details.pack(padx=20, pady=(0, 15), anchor="w")

    def _create_users_tab(self):
        tab = ctk.CTkFrame(self.main_container, fg_color="transparent")
        self.frames["users"] = tab
        tab.grid_rowconfigure(2, weight=1)
        tab.grid_columnconfigure(0, weight=1)

        top_bar = ctk.CTkFrame(tab, fg_color="#18222d", corner_radius=12)
        top_bar.grid(row=0, column=0, padx=20, pady=(20, 10), sticky="ew")

        ctk.CTkLabel(
            top_bar,
            text="👥 Users Directory & Access Control",
            font=ctk.CTkFont(size=16, weight="bold")
        ).pack(side="left", padx=20, pady=15)

        self.ent_user_search = ctk.CTkEntry(
            top_bar,
            placeholder_text="🔍 Search ID / Username / Name...",
            width=260,
            height=34
        )
        self.ent_user_search.pack(side="right", padx=20, pady=15)
        self.ent_user_search.bind("<KeyRelease>", lambda e: self.filter_users_table())

        actions_bar = ctk.CTkFrame(tab, fg_color="transparent")
        actions_bar.grid(row=1, column=0, padx=20, pady=5, sticky="ew")

        ctk.CTkButton(actions_bar, text="➕ Whitelist User", width=120, height=30, fg_color="#2ed573", hover_color="#26af5f", command=self.action_whitelist_selected).pack(side="left", padx=4)
        ctk.CTkButton(actions_bar, text="➖ Remove Whitelist", width=130, height=30, fg_color="#ffa502", hover_color="#e67e22", command=self.action_unwhitelist_selected).pack(side="left", padx=4)
        ctk.CTkButton(actions_bar, text="🚫 Ban User", width=90, height=30, fg_color="#ff4757", hover_color="#d63031", command=self.action_ban_selected).pack(side="left", padx=4)
        ctk.CTkButton(actions_bar, text="✅ Unban User", width=100, height=30, fg_color="#2ed573", hover_color="#26af5f", command=self.action_unban_selected).pack(side="left", padx=4)
        ctk.CTkButton(actions_bar, text="👑 Make Admin", width=110, height=30, fg_color="#3742fa", hover_color="#2f3542", command=self.action_make_admin_selected).pack(side="left", padx=4)
        ctk.CTkButton(actions_bar, text="🔄 Reload Table", width=110, height=30, fg_color="#2f3542", hover_color="#57606f", command=self.reload_users_table).pack(side="right", padx=4)

        self.users_scroll = ctk.CTkScrollableFrame(tab, fg_color="#18222d", corner_radius=10)
        self.users_scroll.grid(row=2, column=0, padx=20, pady=(5, 20), sticky="nsew")
        self.users_scroll.grid_columnconfigure(1, weight=1)

        self.selected_user_id = None
        self.user_row_widgets = {}

        self.reload_users_table()

    def _create_broadcast_tab(self):
        tab = ctk.CTkFrame(self.main_container, fg_color="transparent")
        self.frames["broadcast"] = tab
        tab.grid_columnconfigure(0, weight=1)

        card = ctk.CTkFrame(tab, fg_color="#18222d", corner_radius=12)
        card.grid(row=0, column=0, padx=20, pady=20, sticky="nsew")

        ctk.CTkLabel(
            card,
            text="📢 Direct Telegram Broadcast Center",
            font=ctk.CTkFont(size=16, weight="bold")
        ).pack(padx=20, pady=(20, 10), anchor="w")

        ctk.CTkLabel(
            card,
            text="Broadcast announcements, notifications, or updates directly to all registered bot users:",
            font=ctk.CTkFont(size=12),
            text_color="#a4b0be"
        ).pack(padx=20, pady=(0, 15), anchor="w")

        target_box = ctk.CTkFrame(card, fg_color="transparent")
        target_box.pack(padx=20, pady=(0, 10), fill="x")

        ctk.CTkLabel(target_box, text="🎯 Target Audience:", font=ctk.CTkFont(size=12, weight="bold")).pack(side="left", padx=(0, 10))

        self.cmb_broadcast_target = ctk.CTkComboBox(
            target_box,
            values=["All Registered Users", "Whitelisted Users Only", "Admins Only"],
            width=220
        )
        self.cmb_broadcast_target.set("All Registered Users")
        self.cmb_broadcast_target.pack(side="left")

        ctk.CTkLabel(card, text="📝 Message Content (Supports Markdown):", font=ctk.CTkFont(size=12, weight="bold")).pack(padx=20, pady=(10, 5), anchor="w")

        self.txt_broadcast = ctk.CTkTextbox(card, height=180, font=ctk.CTkFont(size=12), fg_color="#0b1118")
        self.txt_broadcast.pack(padx=20, pady=(0, 10), fill="x")
        self.txt_broadcast.insert("end", "📢 **System Announcement**\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\nHello everyone, our Telegram Bot has been upgraded with high-speed performance!")

        media_box = ctk.CTkFrame(card, fg_color="transparent")
        media_box.pack(padx=20, pady=5, fill="x")

        self.lbl_broadcast_media = ctk.CTkLabel(media_box, text="📎 Attachment: None", font=ctk.CTkFont(size=12), text_color="#747d8c")
        self.lbl_broadcast_media.pack(side="left", padx=(0, 10))

        self.broadcast_media_path = None

        ctk.CTkButton(
            media_box,
            text="🖼️ Attach Photo",
            width=120,
            height=28,
            fg_color="#2f3542",
            hover_color="#57606f",
            command=self.pick_broadcast_media
        ).pack(side="left", padx=5)

        ctk.CTkButton(
            media_box,
            text="❌ Clear Photo",
            width=100,
            height=28,
            fg_color="#2f3542",
            hover_color="#57606f",
            command=self.clear_broadcast_media
        ).pack(side="left", padx=5)

        self.progress_broadcast = ctk.CTkProgressBar(card, height=12)
        self.progress_broadcast.pack(padx=20, pady=(20, 10), fill="x")
        self.progress_broadcast.set(0)

        self.lbl_broadcast_status = ctk.CTkLabel(card, text="Ready to broadcast.", font=ctk.CTkFont(size=12), text_color="#70a1ff")
        self.lbl_broadcast_status.pack(padx=20, pady=(0, 15), anchor="w")

        self.btn_send_broadcast = ctk.CTkButton(
            card,
            text="🚀 SEND BROADCAST TO USERS",
            font=ctk.CTkFont(size=14, weight="bold"),
            height=42,
            fg_color="#3742fa",
            hover_color="#2f3542",
            command=self.execute_desktop_broadcast
        )
        self.btn_send_broadcast.pack(padx=20, pady=(0, 20), fill="x")

    def _create_settings_tab(self):
        tab = ctk.CTkScrollableFrame(self.main_container, fg_color="transparent")
        self.frames["settings"] = tab
        tab.grid_columnconfigure(0, weight=1)

        # 1. Telegram API Credentials Card
        card_api = ctk.CTkFrame(tab, fg_color="#18222d", corner_radius=12)
        card_api.pack(padx=20, pady=10, fill="x")

        ctk.CTkLabel(card_api, text="🔑 Telegram Bot & API Credentials:", font=ctk.CTkFont(size=15, weight="bold")).pack(padx=20, pady=(15, 10), anchor="w")

        cfg = load_admin_config()

        ctk.CTkLabel(card_api, text="Bot Token:", font=ctk.CTkFont(size=12, weight="bold")).pack(padx=20, pady=(5, 2), anchor="w")
        self.ent_bot_token = ctk.CTkEntry(card_api, placeholder_text="8695359274:AAHyt3ya79TJgx_umpOfLSfZhMmGKEWgS2s", show="*")
        self.ent_bot_token.pack(padx=20, pady=(0, 8), fill="x")
        self.ent_bot_token.insert(0, "8695359274:AAHyt3ya79TJgx_umpOfLSfZhMmGKEWgS2s")

        grid_pair = ctk.CTkFrame(card_api, fg_color="transparent")
        grid_pair.pack(padx=20, pady=(0, 10), fill="x")
        grid_pair.grid_columnconfigure((0, 1), weight=1)

        ctk.CTkLabel(grid_pair, text="API ID:", font=ctk.CTkFont(size=12, weight="bold")).grid(row=0, column=0, sticky="w", padx=(0, 5))
        self.ent_api_id = ctk.CTkEntry(grid_pair, placeholder_text="2040")
        self.ent_api_id.grid(row=1, column=0, sticky="ew", padx=(0, 5), pady=(2, 0))
        if cfg.get("api_id"):
            self.ent_api_id.insert(0, str(cfg.get("api_id")))
        else:
            self.ent_api_id.insert(0, "2040")

        ctk.CTkLabel(grid_pair, text="API Hash:", font=ctk.CTkFont(size=12, weight="bold")).grid(row=0, column=1, sticky="w", padx=(5, 0))
        self.ent_api_hash = ctk.CTkEntry(grid_pair, placeholder_text="b18441a1ff607e10a989891a5462e627", show="*")
        self.ent_api_hash.grid(row=1, column=1, sticky="ew", padx=(5, 0), pady=(2, 0))
        if cfg.get("api_hash"):
            self.ent_api_hash.insert(0, str(cfg.get("api_hash")))
        else:
            self.ent_api_hash.insert(0, "b18441a1ff607e10a989891a5462e627")

        btn_row_api = ctk.CTkFrame(card_api, fg_color="transparent")
        btn_row_api.pack(padx=20, pady=(10, 15), fill="x")

        self.btn_show_cred = ctk.CTkButton(
            btn_row_api,
            text="👁️ Show Secrets",
            width=120,
            height=30,
            fg_color="#2f3542",
            hover_color="#57606f",
            command=self.toggle_credentials_visibility
        )
        self.btn_show_cred.pack(side="left", padx=5)

        ctk.CTkButton(
            btn_row_api,
            text="💾 Save API Config",
            width=130,
            height=30,
            fg_color="#2ed573",
            hover_color="#26af5f",
            command=self.save_api_credentials_action
        ).pack(side="right", padx=5)

        ctk.CTkButton(
            btn_row_api,
            text="🔄 Reset to Default API",
            width=140,
            height=30,
            fg_color="#ffa502",
            hover_color="#e67e22",
            command=self.reset_api_credentials_action
        ).pack(side="right", padx=5)

        # 2. Access Mode & Maintenance Card
        card_modes = ctk.CTkFrame(tab, fg_color="#18222d", corner_radius=12)
        card_modes.pack(padx=20, pady=10, fill="x")

        ctk.CTkLabel(card_modes, text="🌐 Bot Access & Mode Configuration:", font=ctk.CTkFont(size=15, weight="bold")).pack(padx=20, pady=(15, 10), anchor="w")

        self.sw_access_mode = ctk.CTkSwitch(
            card_modes,
            text="Public Access Mode (Off = Whitelist Only 🔒)",
            font=ctk.CTkFont(size=13),
            command=self.toggle_access_mode_action
        )
        self.sw_access_mode.pack(padx=20, pady=8, anchor="w")
        if cfg.get("access_mode", "public") == "public":
            self.sw_access_mode.select()
        else:
            self.sw_access_mode.deselect()

        self.sw_maintenance = ctk.CTkSwitch(
            card_modes,
            text="Maintenance Mode 🛠️ (Only Admins Can Access)",
            font=ctk.CTkFont(size=13),
            command=self.toggle_maintenance_action
        )
        self.sw_maintenance.pack(padx=20, pady=8, anchor="w")
        if cfg.get("maintenance_mode", False):
            self.sw_maintenance.select()
        else:
            self.sw_maintenance.deselect()

        # 3. Device Profile & Emulation Card
        card_device = ctk.CTkFrame(tab, fg_color="#18222d", corner_radius=12)
        card_device.pack(padx=20, pady=10, fill="x")

        ctk.CTkLabel(card_device, text="📱/💻 Device Models & Emulation Settings:", font=ctk.CTkFont(size=15, weight="bold")).pack(padx=20, pady=(15, 6), anchor="w")

        ctk.CTkLabel(
            card_device,
            text="Choose device model emulation for session creation, recreation, and paired .json metadata:",
            font=ctk.CTkFont(size=12),
            text_color="#a4b0be"
        ).pack(padx=20, pady=(0, 10), anchor="w")

        dev_row = ctk.CTkFrame(card_device, fg_color="transparent")
        dev_row.pack(padx=20, pady=(0, 10), fill="x")

        ctk.CTkLabel(dev_row, text="Active Device Profile:", font=ctk.CTkFont(size=13, weight="bold")).pack(side="left", padx=(0, 15))

        self.device_options_map = {
            # 🌟 Categorized Random & Group Modes
            "💻 ALL Computers (Windows / Mac / Linux)": "all_computer",
            "🪟 ALL Windows PC (Random Win 10 / 11)": "all_windows",
            "🍎 ALL Apple Mac (Random macOS M2 / M3)": "all_mac",
            "🐧 ALL Linux (Random Ubuntu / Debian / Arch)": "all_linux",
            "🍏 ALL Apple iOS (Random iPhone / iPad)": "all_ios",
            "🤖 ALL Android (Random Flagships)": "all_android",
            "🔀 Mix ALL Devices (Random PC + Mobile)": "random_all",

            # 🪟 Windows PC Models
            "🪟 Windows 11 PC (Telegram Desktop 5.5.0)": "pc_win11",
            "🪟 Windows 10 Pro (Telegram Desktop 5.4.1)": "pc_win10",
            "🪟 Windows 11 Surface Laptop (Surface Pro 9)": "pc_win11_laptop",
            "🪟 Windows 10 ASUS ROG Gaming PC": "pc_win10_gaming",

            # 🍎 Apple Mac Models
            "🍎 MacBook Pro 16\" M3 Max (macOS Sonoma)": "mac_book_m3",
            "🍎 MacBook Air 15\" M2 (macOS Sonoma)": "mac_air_m2",
            "🍎 iMac 24\" M3 4.5K (macOS Sonoma)": "mac_imac_m3",
            "🍎 Mac Studio M2 Ultra (macOS Ventura)": "mac_studio",

            # 🐧 Linux Desktop Models
            "🐧 Linux Ubuntu 24.04 LTS (Noble Numbat)": "linux_ubuntu",
            "🐧 Linux Debian 12 (Bookworm)": "linux_debian",
            "🐧 Linux Fedora 40 (Workstation)": "linux_fedora",
            "🐧 Linux Arch Rolling Release": "linux_arch",
            "🐧 Linux Kali 2024.2 Rolling": "linux_kali",

            # 🍏 Apple iOS Models
            "🍏 iPhone 15 Pro Max (iOS 17.6.1)": "iphone_15_promax",
            "🍏 iPhone 15 Pro (iOS 17.5.1)": "iphone_15_pro",
            "🍏 iPhone 14 Pro Max (iOS 17.4.1)": "iphone_14_promax",
            "🍏 iPhone 13 Pro Max (iOS 16.7.2)": "iphone_13_promax",
            "🍏 iPhone 12 Pro Max (iOS 17.5.1)": "iphone_12_promax",
            "🍏 iPad Pro 12.9\" M2 (iPadOS 17.5)": "ipad_pro",
            "🍏 iPad Air 5th Gen (iPadOS 17.4)": "ipad_air",

            # 🤖 Android Flagship Models
            "🤖 Samsung Galaxy S24 Ultra (Android 14)": "samsung_s24_ultra",
            "🤖 Samsung Galaxy S23 Ultra (Android 14)": "samsung_s23_ultra",
            "🤖 Samsung Galaxy Z Fold 5 (Android 14)": "samsung_z_fold5",
            "🤖 Google Pixel 8 Pro (Android 14)": "google_pixel_8",
            "🤖 Google Pixel 7 Pro (Android 14)": "google_pixel_7",
            "🤖 Xiaomi 14 Ultra (HyperOS / Android 14)": "xiaomi_14_ultra",
            "🤖 Xiaomi 13 Pro (MIUI 14 / Android 13)": "xiaomi_13_pro",
            "🤖 OnePlus 12 5G (OxygenOS 14)": "oneplus_12",
        }

        self.device_reverse_map = {v: k for k, v in self.device_options_map.items()}

        current_dev_mode = cfg.get("device_mode", "all_computer")
        selected_display = self.device_reverse_map.get(current_dev_mode, "💻 ALL Computers (Windows / Mac / Linux)")

        self.device_combo = ctk.CTkOptionMenu(
            dev_row,
            values=list(self.device_options_map.keys()),
            width=420,
            height=32,
            font=ctk.CTkFont(size=12),
            command=self.on_device_mode_changed
        )
        self.device_combo.set(selected_display)
        self.device_combo.pack(side="left", padx=5)

        self.lbl_device_status = ctk.CTkLabel(
            card_device,
            text=f"Active Profile: {selected_display}",
            font=ctk.CTkFont(size=12, slant="italic"),
            text_color="#2ed573"
        )
        self.lbl_device_status.pack(padx=20, pady=(0, 15), anchor="w")

        # 4. Windows Startup & Automation Card
        card_auto = ctk.CTkFrame(tab, fg_color="#18222d", corner_radius=12)
        card_auto.pack(padx=20, pady=10, fill="x")

        ctk.CTkLabel(card_auto, text="🚀 Windows Startup & Automation:", font=ctk.CTkFont(size=15, weight="bold")).pack(padx=20, pady=(15, 10), anchor="w")

        self.sw_startup = ctk.CTkSwitch(
            card_auto,
            text="Run on Windows Startup (Auto-start App when PC boots)",
            font=ctk.CTkFont(size=13),
            command=self.toggle_windows_startup_action
        )
        self.sw_startup.pack(padx=20, pady=8, anchor="w")
        if is_windows_startup_enabled():
            self.sw_startup.select()
        else:
            self.sw_startup.deselect()

        self.sw_auto_bot = ctk.CTkSwitch(
            card_auto,
            text="Auto-Start Bot automatically when App opens",
            font=ctk.CTkFont(size=13),
            command=self.toggle_auto_start_bot_action
        )
        self.sw_auto_bot.pack(padx=20, pady=8, anchor="w")
        if self.settings.get("auto_start_bot", False):
            self.sw_auto_bot.select()

        self.sw_auto_restart = ctk.CTkSwitch(
            card_auto,
            text="Auto-Restart Bot on unexpected crash or disconnect",
            font=ctk.CTkFont(size=13),
            command=self.toggle_auto_restart_action
        )
        self.sw_auto_restart.pack(padx=20, pady=8, anchor="w")
        if self.settings.get("auto_restart_on_crash", True):
            self.sw_auto_restart.select()

        # 4. Storage & Backup Tools Card
        card_storage = ctk.CTkFrame(tab, fg_color="#18222d", corner_radius=12)
        card_storage.pack(padx=20, pady=(10, 20), fill="x")

        ctk.CTkLabel(card_storage, text="📦 Storage Maintenance & Data Backup:", font=ctk.CTkFont(size=15, weight="bold")).pack(padx=20, pady=(15, 10), anchor="w")

        btn_row_store = ctk.CTkFrame(card_storage, fg_color="transparent")
        btn_row_store.pack(padx=20, pady=(0, 15), fill="x")

        ctk.CTkButton(
            btn_row_store,
            text="🧹 Clean Temp & Cache Folders",
            width=200,
            height=34,
            fg_color="#ffa502",
            hover_color="#e67e22",
            command=self.clean_temp_cache_action
        ).pack(side="left", padx=5)

        ctk.CTkButton(
            btn_row_store,
            text="💾 1-Click Backup All (.zip)",
            width=200,
            height=34,
            fg_color="#2ed573",
            hover_color="#26af5f",
            command=self.backup_all_data_action
        ).pack(side="left", padx=5)

    def switch_tab(self, tab_key: str):
        self.current_tab = tab_key
        for key, btn in self.tab_buttons.items():
            if key == tab_key:
                btn.configure(fg_color="#1e2d3b", text_color="#00e6b4")
            else:
                btn.configure(fg_color="transparent", text_color="#a4b0be")

        for key, frame in self.frames.items():
            if key == tab_key:
                frame.grid(row=0, column=0, sticky="nsew")
            else:
                frame.grid_forget()

        if tab_key == "analytics":
            self.refresh_analytics_data()
        elif tab_key == "users":
            self.reload_users_table()

    def _start_loops(self):
        self._update_log_queue()
        self._update_stats_loop()

    def _update_log_queue(self):
        try:
            while not self.log_queue.empty():
                lvl, msg = self.log_queue.get_nowait()
                if not msg:
                    continue
                # If msg already has [HH:MM:SS] at the beginning, prevent duplicate timestamps
                if re.match(r'^\[\d{2}:\d{2}:\d{2}\]', msg):
                    log_line = f"{msg}\n"
                else:
                    ts = time.strftime("%H:%M:%S")
                    log_line = f"[{ts}] {msg}\n"
                self.txt_console.insert("end", log_line, lvl)
                # Cap console memory to prevent RAM bloat over 24/7 continuous operation
                try:
                    num_lines = int(self.txt_console.index('end-1c').split('.')[0])
                    if num_lines > 4000:
                        self.txt_console.delete("1.0", f"{num_lines - 3000}.0")
                except Exception:
                    pass
                if self.auto_scroll_logs.get():
                    self.txt_console.see("end")
        except Exception:
            pass
        self.after(80, self._update_log_queue)

    def _update_stats_loop(self):
        uptime_str, cpu, mem_mb = self.bot_mgr.get_stats()
        if self.bot_mgr.is_running:
            self.lbl_dash_uptime.configure(
                text=f"⏱️ Uptime: {uptime_str}   |   💾 RAM: {mem_mb} MB   |   ⚡ CPU: {cpu}%"
            )
        self.after(1000, self._update_stats_loop)

    def on_bot_status_changed(self, running: bool):
        def update_ui():
            if running:
                self.sidebar_status_dot.configure(text="● RUNNING", text_color="#2ed573")
                self.lbl_dash_status.configure(text="● BOT IS RUNNING (Online 🟢)", text_color="#2ed573")
                self.btn_start.configure(state="disabled")
                self.btn_stop.configure(state="normal")
            else:
                self.sidebar_status_dot.configure(text="● STOPPED", text_color="#ff4757")
                self.lbl_dash_status.configure(text="● BOT IS STOPPED (Offline 🔴)", text_color="#ff4757")
                self.lbl_dash_uptime.configure(text="⏱️ Uptime: 00:00:00   |   💾 RAM: 0.0 MB   |   ⚡ CPU: 0.0%")
                self.btn_start.configure(state="normal")
                self.btn_stop.configure(state="disabled")

                if not self.bot_mgr.stop_requested and self.settings.get("auto_restart_on_crash", True):
                    self.log_queue.put(("WARNING", "[SYSTEM] Bot unexpectedly stopped. Auto-restarting in 3s..."))
                    self.after(3000, self.start_bot_action)

        self.after(0, update_ui)

    def start_bot_action(self):
        ok, msg = self.bot_mgr.start()
        if not ok:
            messagebox.showerror("Error Starting Bot", msg)

    def stop_bot_action(self):
        ok, msg = self.bot_mgr.stop()
        if not ok:
            messagebox.showwarning("Warning", msg)

    def restart_bot_action(self):
        self.bot_mgr.stop()
        self.after(2000, self.start_bot_action)

    def clear_logs_action(self):
        self.txt_console.delete("1.0", "end")

    def copy_logs_action(self):
        text = self.txt_console.get("1.0", "end")
        self.clipboard_clear()
        self.clipboard_append(text)
        messagebox.showinfo("Copied", "Console logs copied to clipboard!")

    def export_logs_action(self):
        text = self.txt_console.get("1.0", "end")
        path = filedialog.asksaveasfilename(
            defaultextension=".txt",
            filetypes=[("Text file", "*.txt")],
            initialfile=f"bot_logs_{int(time.time())}.txt"
        )
        if path:
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
                messagebox.showinfo("Exported", f"Logs exported to {path}")
            except Exception as e:
                messagebox.showerror("Error", f"Failed to save: {e}")

    def refresh_analytics_data(self):
        cfg = load_admin_config()
        all_u = cfg.get("all_users", {})
        total_u = len(all_u)
        wh_count = len(cfg.get("whitelist_users", []))
        ban_count = len(cfg.get("banned_users", []))
        adm_count = len(cfg.get("admin_ids", []))

        today_str = time.strftime("%Y-%m-%d")
        active_today = sum(1 for u in all_u.values() if str(u.get("last_active", "")).startswith(today_str))

        storage_mb = 0.0
        if os.path.exists(DATA_DIR):
            for root, _, files in os.walk(DATA_DIR):
                for f in files:
                    try:
                        storage_mb += os.path.getsize(os.path.join(root, f))
                    except Exception:
                        pass
        storage_mb = round(storage_mb / (1024 * 1024), 2)

        self.stat_cards["total_users"].configure(text=str(total_u))
        self.stat_cards["active_today"].configure(text=str(active_today))
        self.stat_cards["whitelist"].configure(text=str(wh_count))
        self.stat_cards["banned"].configure(text=str(ban_count))
        self.stat_cards["admins"].configure(text=str(adm_count))
        self.stat_cards["storage_size"].configure(text=f"{storage_mb} MB")

    def reload_users_table(self):
        for widget in self.users_scroll.winfo_children():
            widget.destroy()

        cfg = load_admin_config()
        all_users = cfg.get("all_users", {})
        wh_set = set(cfg.get("whitelist_users", []))
        ban_set = set(cfg.get("banned_users", []))
        adm_set = set(cfg.get("admin_ids", []))

        query = self.ent_user_search.get().strip().lower() if hasattr(self, "ent_user_search") else ""

        header_row = ctk.CTkFrame(self.users_scroll, fg_color="#101721", corner_radius=6)
        header_row.pack(fill="x", padx=4, pady=(0, 4))
        header_row.grid_columnconfigure((0, 1, 2, 3, 4), weight=1)

        ctk.CTkLabel(header_row, text="User ID", font=ctk.CTkFont(size=12, weight="bold"), width=120).grid(row=0, column=0, padx=5, pady=6, sticky="w")
        ctk.CTkLabel(header_row, text="Name & Username", font=ctk.CTkFont(size=12, weight="bold")).grid(row=0, column=1, padx=5, pady=6, sticky="w")
        ctk.CTkLabel(header_row, text="Usage", font=ctk.CTkFont(size=12, weight="bold"), width=70).grid(row=0, column=2, padx=5, pady=6, sticky="w")
        ctk.CTkLabel(header_row, text="Role / Status", font=ctk.CTkFont(size=12, weight="bold"), width=110).grid(row=0, column=3, padx=5, pady=6, sticky="w")
        ctk.CTkLabel(header_row, text="Last Active", font=ctk.CTkFont(size=12, weight="bold"), width=140).grid(row=0, column=4, padx=5, pady=6, sticky="w")

        sorted_users = sorted(all_users.values(), key=lambda u: u.get("last_active") or "", reverse=True)

        count = 0
        for u in sorted_users:
            uid = u.get("id", 0)
            name = u.get("name", "User")
            uname = u.get("username", "-")
            uses = u.get("usage_count", 0)
            last_act = u.get("last_active", "N/A")

            if query and query not in str(uid) and query not in name.lower() and query not in uname.lower():
                continue

            count += 1
            role_tag = "Member"
            role_color = "#70a1ff"
            if uid in adm_set:
                role_tag = "👑 Admin"
                role_color = "#ffa502"
            elif uid in ban_set:
                role_tag = "🚫 Banned"
                role_color = "#ff4757"
            elif uid in wh_set:
                role_tag = "🔒 Whitelist"
                role_color = "#2ed573"

            row_frame = ctk.CTkFrame(self.users_scroll, fg_color="#1e2835" if count % 2 == 0 else "#16202c", corner_radius=6)
            row_frame.pack(fill="x", padx=4, pady=2)
            row_frame.grid_columnconfigure((0, 1, 2, 3, 4), weight=1)

            def select_this(e, user_id=uid, rf=row_frame):
                self.selected_user_id = user_id
                for c in self.users_scroll.winfo_children():
                    if isinstance(c, ctk.CTkFrame) and c != header_row:
                        c.configure(border_width=0)
                rf.configure(border_width=2, border_color="#00e6b4")

            row_frame.bind("<Button-1>", select_this)

            l1 = ctk.CTkLabel(row_frame, text=f"{uid}", font=ctk.CTkFont(size=12), width=120)
            l1.grid(row=0, column=0, padx=5, pady=6, sticky="w")
            l1.bind("<Button-1>", select_this)

            l2 = ctk.CTkLabel(row_frame, text=f"{name} ({uname})", font=ctk.CTkFont(size=12))
            l2.grid(row=0, column=1, padx=5, pady=6, sticky="w")
            l2.bind("<Button-1>", select_this)

            l3 = ctk.CTkLabel(row_frame, text=f"{uses}", font=ctk.CTkFont(size=12), width=70)
            l3.grid(row=0, column=2, padx=5, pady=6, sticky="w")
            l3.bind("<Button-1>", select_this)

            l4 = ctk.CTkLabel(row_frame, text=role_tag, font=ctk.CTkFont(size=12, weight="bold"), text_color=role_color, width=110)
            l4.grid(row=0, column=3, padx=5, pady=6, sticky="w")
            l4.bind("<Button-1>", select_this)

            l5 = ctk.CTkLabel(row_frame, text=f"{last_act}", font=ctk.CTkFont(size=11), text_color="#a4b0be", width=140)
            l5.grid(row=0, column=4, padx=5, pady=6, sticky="w")
            l5.bind("<Button-1>", select_this)

        if count == 0:
            ctk.CTkLabel(self.users_scroll, text="No users found.", font=ctk.CTkFont(size=13), text_color="#747d8c").pack(pady=30)

    def filter_users_table(self):
        self.reload_users_table()

    def action_whitelist_selected(self):
        if not self.selected_user_id:
            messagebox.showinfo("Select User", "Please click a user row in the table first.")
            return
        cfg = load_admin_config()
        wh = cfg.setdefault("whitelist_users", [])
        if self.selected_user_id not in wh:
            wh.append(self.selected_user_id)
            save_admin_config(cfg)
            self.reload_users_table()
            messagebox.showinfo("Whitelist", f"User {self.selected_user_id} added to Whitelist!")

    def action_unwhitelist_selected(self):
        if not self.selected_user_id:
            messagebox.showinfo("Select User", "Please click a user row in the table first.")
            return
        cfg = load_admin_config()
        wh = cfg.setdefault("whitelist_users", [])
        if self.selected_user_id in wh:
            wh.remove(self.selected_user_id)
            save_admin_config(cfg)
            self.reload_users_table()
            messagebox.showinfo("Whitelist", f"User {self.selected_user_id} removed from Whitelist.")

    def action_ban_selected(self):
        if not self.selected_user_id:
            messagebox.showinfo("Select User", "Please click a user row in the table first.")
            return
        cfg = load_admin_config()
        banned = cfg.setdefault("banned_users", [])
        if self.selected_user_id not in banned:
            banned.append(self.selected_user_id)
            save_admin_config(cfg)
            self.reload_users_table()
            messagebox.showwarning("Banned", f"User {self.selected_user_id} has been BANNED!")

    def action_unban_selected(self):
        if not self.selected_user_id:
            messagebox.showinfo("Select User", "Please click a user row in the table first.")
            return
        cfg = load_admin_config()
        banned = cfg.setdefault("banned_users", [])
        if self.selected_user_id in banned:
            banned.remove(self.selected_user_id)
            save_admin_config(cfg)
            self.reload_users_table()
            messagebox.showinfo("Unbanned", f"User {self.selected_user_id} unbanned successfully.")

    def action_make_admin_selected(self):
        if not self.selected_user_id:
            messagebox.showinfo("Select User", "Please click a user row in the table first.")
            return
        cfg = load_admin_config()
        adms = cfg.setdefault("admin_ids", [])
        if self.selected_user_id not in adms:
            adms.append(self.selected_user_id)
            save_admin_config(cfg)
            self.reload_users_table()
            messagebox.showinfo("Promoted", f"User {self.selected_user_id} promoted to Admin!")

    def pick_broadcast_media(self):
        path = filedialog.askopenfilename(filetypes=[("Image files", "*.jpg;*.png;*.jpeg;*.webp")])
        if path:
            self.broadcast_media_path = path
            self.lbl_broadcast_media.configure(text=f"📎 Attachment: {os.path.basename(path)}", text_color="#00e6b4")

    def clear_broadcast_media(self):
        self.broadcast_media_path = None
        self.lbl_broadcast_media.configure(text="📎 Attachment: None", text_color="#747d8c")

    def execute_desktop_broadcast(self):
        text = self.txt_broadcast.get("1.0", "end").strip()
        if not text and not self.broadcast_media_path:
            messagebox.showwarning("Warning", "Please write a message or select a photo to broadcast.")
            return

        target = self.cmb_broadcast_target.get()
        cfg = load_admin_config()
        all_u = cfg.get("all_users", {})

        if target == "Whitelisted Users Only":
            recipients = [uid for uid in all_u if int(uid) in cfg.get("whitelist_users", [])]
        elif target == "Admins Only":
            recipients = [uid for uid in all_u if int(uid) in cfg.get("admin_ids", [])]
        else:
            recipients = list(all_u.keys())

        if not recipients:
            messagebox.showwarning("Warning", "No recipients found for the selected target.")
            return

        if not messagebox.askyesno("Confirm Broadcast", f"Send this broadcast message to {len(recipients)} users?"):
            return

        self.btn_send_broadcast.configure(state="disabled")
        self.lbl_broadcast_status.configure(text=f"⏳ Broadcasting to {len(recipients)} users...", text_color="#ffa502")

        def _do_broadcast():
            self.log_queue.put(("INFO", f"[BROADCAST] Starting broadcast to {len(recipients)} recipients..."))
            try:
                if BASE_DIR and BASE_DIR not in sys.path:
                    sys.path.insert(0, BASE_DIR)

                async def run_b():
                    from telethon import TelegramClient
                    from bot import BOT_TOKEN, DEFAULT_API_ID, DEFAULT_API_HASH
                    client = TelegramClient(os.path.join(BASE_DIR, 'broadcast_runner_ssn'), DEFAULT_API_ID, DEFAULT_API_HASH)
                    await client.start(bot_token=BOT_TOKEN)
                    s = 0
                    f = 0
                    for uid in [int(u) for u in recipients]:
                        try:
                            if self.broadcast_media_path and os.path.exists(self.broadcast_media_path):
                                await client.send_file(uid, self.broadcast_media_path, caption=text)
                            else:
                                await client.send_message(uid, text)
                            s += 1
                            await asyncio.sleep(0.08)
                        except Exception:
                            f += 1
                    await client.disconnect()
                    return s, f

                if sys.platform == "win32":
                    try:
                        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
                    except Exception:
                        pass
                loop = asyncio.new_event_loop()
                s, f = loop.run_until_complete(run_b())
                loop.close()

                self.log_queue.put(("SUCCESS", f"[BROADCAST] Completed: {s} delivered, {f} failed."))
                self.after(0, lambda: self.lbl_broadcast_status.configure(
                    text=f"✅ Broadcast Done! Delivered: {s} | Failed: {f}",
                    text_color="#2ed573"
                ))
            except Exception as ex:
                self.log_queue.put(("ERROR", f"[BROADCAST] Failed: {ex}"))
                self.after(0, lambda: self.lbl_broadcast_status.configure(
                    text="❌ Broadcast error. Check logs.",
                    text_color="#ff4757"
                ))
            finally:
                self.after(0, lambda: self.btn_send_broadcast.configure(state="normal"))

        threading.Thread(target=_do_broadcast, daemon=True).start()

    def toggle_credentials_visibility(self):
        if self.ent_bot_token.cget("show") == "*":
            self.ent_bot_token.configure(show="")
            self.ent_api_hash.configure(show="")
            self.btn_show_cred.configure(text="🔒 Hide Secrets")
        else:
            self.ent_bot_token.configure(show="*")
            self.ent_api_hash.configure(show="*")
            self.btn_show_cred.configure(text="👁️ Show Secrets")

    def save_api_credentials_action(self):
        new_id_str = self.ent_api_id.get().strip()
        new_hash = self.ent_api_hash.get().strip()

        try:
            new_id = int(new_id_str)
        except ValueError:
            messagebox.showerror("Invalid Input", "API ID must be numeric digits.")
            return

        if len(new_hash) != 32:
            messagebox.showerror("Invalid Input", "API Hash must be 32 characters long.")
            return

        cfg = load_admin_config()
        cfg["api_id"] = new_id
        cfg["api_hash"] = new_hash
        save_admin_config(cfg)
        self.log_queue.put(("SUCCESS", f"[SETTINGS] Telegram API configured: ID {new_id}"))
        messagebox.showinfo("Saved", "API ID and API Hash saved successfully!")

    def reset_api_credentials_action(self):
        if messagebox.askyesno("Reset API", "Reset to built-in Default API ID & Hash?"):
            cfg = load_admin_config()
            cfg.pop("api_id", None)
            cfg.pop("api_hash", None)
            save_admin_config(cfg)
            self.ent_api_id.delete(0, "end")
            self.ent_api_id.insert(0, "2040")
            self.ent_api_hash.delete(0, "end")
            self.ent_api_hash.insert(0, "b18441a1ff607e10a989891a5462e627")
            self.log_queue.put(("INFO", "[SETTINGS] Reset to default API pair."))
            messagebox.showinfo("Reset", "Reverted to default API credentials.")

    def on_device_mode_changed(self, choice: str):
        mode_key = self.device_options_map.get(choice, "all_computer")
        cfg = load_admin_config()
        cfg["device_mode"] = mode_key
        save_admin_config(cfg)
        self.lbl_device_status.configure(text=f"Active Profile: {choice}")
        self.log_queue.put(("SUCCESS", f"[CONFIG] Device Profile updated to: {choice}"))

    def toggle_access_mode_action(self):
        is_public = self.sw_access_mode.get()
        cfg = load_admin_config()
        cfg["access_mode"] = "public" if is_public else "private"
        save_admin_config(cfg)
        self.log_queue.put(("INFO", f"[SETTINGS] Access mode set to: {cfg['access_mode']}"))

    def toggle_maintenance_action(self):
        is_maint = self.sw_maintenance.get()
        cfg = load_admin_config()
        cfg["maintenance_mode"] = bool(is_maint)
        save_admin_config(cfg)
        self.log_queue.put(("WARNING" if is_maint else "INFO", f"[SETTINGS] Maintenance mode: {'ON' if is_maint else 'OFF'}"))

    def toggle_windows_startup_action(self):
        enable = self.sw_startup.get()
        ok = set_windows_startup(bool(enable))
        if ok:
            status_text = "ENABLED" if enable else "DISABLED"
            self.log_queue.put(("SUCCESS", f"[WINDOWS] Run on Windows Startup: {status_text}"))
            messagebox.showinfo("Windows Startup", f"Windows Startup has been {status_text} successfully!")
        else:
            messagebox.showerror("Error", "Failed to update Windows Startup registry.")

    def toggle_auto_start_bot_action(self):
        self.settings["auto_start_bot"] = bool(self.sw_auto_bot.get())
        save_app_settings(self.settings)

    def toggle_auto_restart_action(self):
        self.settings["auto_restart_on_crash"] = bool(self.sw_auto_restart.get())
        save_app_settings(self.settings)

    def open_user_data_folder(self):
        os.makedirs(DATA_DIR, exist_ok=True)
        os.startfile(DATA_DIR)

    def clean_temp_cache_action(self):
        cleaned_count = 0
        cleaned_mb = 0.0
        if os.path.exists(DATA_DIR):
            for item in os.listdir(DATA_DIR):
                full_path = os.path.join(DATA_DIR, item)
                if os.path.isdir(full_path) and ("batch_" in item or "extract_" in item or "temp" in item.lower()):
                    try:
                        sz = sum(os.path.getsize(os.path.join(r, f)) for r, _, fl in os.walk(full_path) for f in fl)
                        shutil.rmtree(full_path, ignore_errors=True)
                        cleaned_count += 1
                        cleaned_mb += sz
                    except Exception:
                        pass
        mb_str = round(cleaned_mb / (1024 * 1024), 2)
        self.log_queue.put(("SUCCESS", f"[STORAGE] Cleaned {cleaned_count} temporary folders ({mb_str} MB freed)."))
        messagebox.showinfo("Cleaned", f"Cleaned {cleaned_count} temporary folders!\nFreed {mb_str} MB.")

    def backup_all_data_action(self):
        backup_name = f"A_tao_Backup_{time.strftime('%Y%m%d_%H%M%S')}.zip"
        dest_path = filedialog.asksaveasfilename(
            defaultextension=".zip",
            filetypes=[("Zip archive", "*.zip")],
            initialfile=backup_name
        )
        if not dest_path:
            return

        try:
            with zipfile.ZipFile(dest_path, "w", zipfile.ZIP_DEFLATED) as z:
                if os.path.exists(CONFIG_FILE):
                    z.write(CONFIG_FILE, arcname="admin_config.json")
                if os.path.exists(DATA_DIR):
                    for root, _, files in os.walk(DATA_DIR):
                        for f in files:
                            fp = os.path.join(root, f)
                            rel = os.path.relpath(fp, BASE_DIR)
                            z.write(fp, arcname=rel)
            self.log_queue.put(("SUCCESS", f"[BACKUP] Full backup saved to {dest_path}"))
            messagebox.showinfo("Backup Successful", f"Full backup successfully created at:\n{dest_path}")
        except Exception as e:
            messagebox.showerror("Backup Error", f"Failed to create backup: {e}")

    def on_close_window(self):
        if self.settings.get("minimize_to_tray", True):
            self.withdraw()
            self._show_tray_icon()
        else:
            self.quit_application()

    def _show_tray_icon(self):
        if self.tray_icon:
            return

        try:
            icon_img = Image.open(ICON_PATH) if os.path.exists(ICON_PATH) else Image.new("RGB", (64, 64), color="#24a1de")
            menu = pystray.Menu(
                pystray.MenuItem("💎 Show Dashboard", self._restore_from_tray, default=True),
                pystray.MenuItem("▶️ Start Bot", lambda: self.after(0, self.start_bot_action)),
                pystray.MenuItem("⏹️ Stop Bot", lambda: self.after(0, self.stop_bot_action)),
                pystray.MenuItem("🔄 Restart Bot", lambda: self.after(0, self.restart_bot_action)),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("❌ Exit App", self._exit_from_tray)
            )
            self.tray_icon = pystray.Icon("A_tao_Tool_TG", icon_img, "A tao Tool TG Bot Controller", menu)
            threading.Thread(target=self.tray_icon.run, daemon=True).start()
        except Exception as e:
            print(f"Tray error: {e}")
            self.deiconify()

    def _restore_from_tray(self, icon=None, item=None):
        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
            self.tray_icon = None
        self.after(0, self.deiconify)
        self.after(0, self.lift)

    def _exit_from_tray(self, icon=None, item=None):
        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
            self.tray_icon = None
        self.after(0, self.quit_application)

    def quit_application(self):
        if self.bot_mgr.is_running:
            self.bot_mgr.stop()
        self.destroy()
        sys.exit(0)

if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()
    app = TelegramBotManagerApp()
    app.mainloop()