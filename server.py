#!/usr/bin/env python3
"""Game download scheduler for Steam and Epic Games.

Runs a web UI and a background scheduler. At the configured start time it
opens Steam and the Epic Games Launcher so queued downloads run; at the
configured stop time it closes them and puts the PC to sleep.

Standard library only. No admin rights required: it binds to 127.0.0.1,
uses per-user paths, and is started at logon by a limited-privilege task.
"""

from __future__ import annotations

import base64
import ctypes
import hmac
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import winreg
from datetime import date, datetime, time as dtime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
STATE_FILE = BASE_DIR / "state.json"
LOG_FILE = BASE_DIR / "game-scheduler.log"
INDEX_FILE = BASE_DIR / "index.html"

DEFAULT_CONFIG = {
    "enabled": False,
    "start_time": "01:00",
    "stop_time": "07:00",
    "launch_steam": True,
    "launch_epic": True,
    "steam_apps": [],
    "steam_install_mode": "queue",
    "steamcmd_path": "",
    "steamcmd_username": "",
    "steamcmd_install_dir": "",
    "close_launchers_on_stop": True,
    "sleep_on_stop": True,
    "sleep_grace_minutes": 60,
    "bind_host": "127.0.0.1",
    "auth_user": "admin",
    "auth_password": "",
    "port": 8787,
}

LOCK = threading.RLock()
LOG_LINES: list[str] = []
MAX_LOG_LINES = 200
TICK_SECONDS = 15


# --------------------------------------------------------------------------- #
# Logging / persistence
# --------------------------------------------------------------------------- #
def log(msg: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    with LOCK:
        LOG_LINES.append(line)
        if len(LOG_LINES) > MAX_LOG_LINES:
            del LOG_LINES[: len(LOG_LINES) - MAX_LOG_LINES]
    try:
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                cfg.update(data)
        except (OSError, json.JSONDecodeError):
            pass
    return cfg


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {"phase": "idle", "window_key": None}


def save_state(state: dict) -> None:
    with LOCK:
        _atomic_write(STATE_FILE, json.dumps(state, indent=2))


def parse_hhmm(value) -> dtime | None:
    try:
        h, m = str(value).split(":")
        h, m = int(h), int(m)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return dtime(h, m)
    except (ValueError, AttributeError):
        pass
    return None


def normalize_config(data: dict) -> dict:
    out = dict(DEFAULT_CONFIG)
    if isinstance(data, dict):
        out.update(data)
    for key in ("start_time", "stop_time"):
        if parse_hhmm(out.get(key)) is None:
            raise ValueError(f"Invalid {key}: expected HH:MM (24h)")
    for key in (
        "enabled",
        "launch_steam",
        "launch_epic",
        "close_launchers_on_stop",
        "sleep_on_stop",
    ):
        out[key] = bool(out.get(key))
    apps = out.get("steam_apps", [])
    if isinstance(apps, str):
        apps = apps.replace("\n", ",").split(",")
    if not isinstance(apps, list):
        raise ValueError("steam_apps must be a list")
    cleaned: list[str] = []
    for app in apps:
        app = str(app).strip()
        if not app:
            continue
        if not app.isdigit():
            raise ValueError(f"Steam app id must be numeric: {app!r}")
        cleaned.append(app)
    out["steam_apps"] = cleaned
    mode = str(out.get("steam_install_mode", "queue")).strip().lower()
    if mode not in ("queue", "prompt", "steamcmd"):
        raise ValueError(
            "steam_install_mode must be 'queue', 'prompt' or 'steamcmd'"
        )
    out["steam_install_mode"] = mode
    for key in ("steamcmd_path", "steamcmd_username", "steamcmd_install_dir"):
        out[key] = str(out.get(key, "") or "").strip()
    try:
        grace = int(out.get("sleep_grace_minutes", 60))
        if grace < 0:
            raise ValueError
        out["sleep_grace_minutes"] = grace
    except (TypeError, ValueError):
        raise ValueError("sleep_grace_minutes must be a non-negative integer")
    try:
        port = int(out.get("port", 8787))
        if not (1 <= port <= 65535):
            raise ValueError
        out["port"] = port
    except (TypeError, ValueError):
        raise ValueError("port must be 1-65535")
    out["auth_user"] = str(out.get("auth_user", "admin")).strip() or "admin"
    out["auth_password"] = str(out.get("auth_password", "") or "")
    bind_host = str(out.get("bind_host", "127.0.0.1")).strip() or "127.0.0.1"
    if bind_host.lower() != "auto":
        try:
            ipaddress.ip_address(bind_host)
        except ValueError:
            raise ValueError("bind_host must be an IP address or 'auto'")
    out["bind_host"] = bind_host
    return out


def save_config(data: dict) -> dict:
    cfg = normalize_config(data)
    with LOCK:
        _atomic_write(CONFIG_FILE, json.dumps(cfg, indent=2))
    return cfg


# --------------------------------------------------------------------------- #
# Launcher discovery and process helpers
# --------------------------------------------------------------------------- #
def _reg_get(root, path: str, name: str):
    try:
        with winreg.OpenKey(root, path) as key:
            value, _ = winreg.QueryValueEx(key, name)
            return value
    except OSError:
        return None


def find_steam() -> str | None:
    candidates: list[str] = []
    exe = _reg_get(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamExe")
    if exe:
        candidates.append(str(exe).replace("/", "\\"))
    install = _reg_get(
        winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"
    )
    if install:
        candidates.append(os.path.join(str(install), "steam.exe"))
    candidates.append(r"C:\Program Files (x86)\Steam\steam.exe")
    candidates.append(r"C:\Program Files\Steam\steam.exe")
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand
    return None


def find_epic() -> str | None:
    candidates: list[str] = []
    cmd = _reg_get(
        winreg.HKEY_CLASSES_ROOT, r"com.epicgames.launcher\shell\open\command", ""
    )
    if cmd:
        text = str(cmd).strip()
        if text.startswith('"'):
            text = text[1:].split('"', 1)[0]
        else:
            text = text.split(" ", 1)[0]
        candidates.append(text)
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        candidates.append(
            os.path.join(local, r"Epic Games\Launcher\EpicGamesLauncher.exe")
        )
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand
    return None


def find_steamcmd(cfg: dict) -> str | None:
    candidates: list[str] = []
    configured = str(cfg.get("steamcmd_path") or "").strip()
    if configured:
        candidates.append(configured)
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        candidates.append(os.path.join(local, "steamcmd", "steamcmd.exe"))
    candidates.append(r"C:\steamcmd\steamcmd.exe")
    candidates.append(r"C:\Program Files\steamcmd\steamcmd.exe")
    candidates.append(r"C:\Program Files (x86)\steamcmd\steamcmd.exe")
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand
    return shutil.which("steamcmd.exe") or shutil.which("steamcmd")


def process_running(image_name: str) -> bool:
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/NH"],
            capture_output=True,
            text=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=15,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return image_name.lower() in out.lower()


def launch_detached(path: str) -> None:
    subprocess.Popen(
        [path],
        creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        close_fds=True,
    )


def open_uri(uri: str) -> None:
    os.startfile(uri)  # ShellExecute -> registered protocol handler


def _wait_gone(image_name: str, timeout: int) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not process_running(image_name):
            return True
        time.sleep(1)
    return not process_running(image_name)


def _taskkill(image_name: str) -> None:
    for args in (
        ["taskkill", "/IM", image_name],
        ["taskkill", "/F", "/IM", image_name],
    ):
        try:
            subprocess.run(
                args,
                capture_output=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        if not process_running(image_name):
            return
        time.sleep(1)


# --------------------------------------------------------------------------- #
# Actions
# --------------------------------------------------------------------------- #
STEAMCMD_LOCK = threading.RLock()
STEAMCMD_PROC: subprocess.Popen | None = None
STEAMCMD_BUSY = False


def _steamcmd_script(appid: str, install_dir: str, username: str) -> str:
    """SteamCMD commands, fed on stdin.

    No password is ever supplied here: SteamCMD reuses the session cached by
    its own one-time interactive login (or runs as 'anonymous').
    """
    lines: list[str] = []
    if install_dir:
        lines.append(f'force_install_dir "{install_dir}"')
    if username:
        lines.append(f"login {username}")
    else:
        lines.append("login anonymous")
    lines.append(f"app_update {appid} validate")
    lines.append("quit")
    return "\n".join(lines) + "\n"


def steamcmd_install(cfg: dict) -> None:
    """Install cfg['steam_apps'] unattended with SteamCMD (no drive dialog)."""
    global STEAMCMD_PROC, STEAMCMD_BUSY
    try:
        exe = find_steamcmd(cfg)
        if not exe:
            log("SteamCMD not found; set steamcmd_path or install SteamCMD.")
            return
        apps = [str(a) for a in cfg.get("steam_apps", []) if str(a).isdigit()]
        if not apps:
            log("SteamCMD mode: no Steam app IDs configured.")
            return
        username = str(cfg.get("steamcmd_username") or "").strip()
        base_dir = str(cfg.get("steamcmd_install_dir") or "").strip()
        for appid in apps:
            install_dir = os.path.join(base_dir, appid) if base_dir else ""
            log(
                f"SteamCMD: installing app {appid}"
                + (f" into {install_dir}" if install_dir else "")
                + "."
            )
            try:
                proc = subprocess.Popen(
                    [exe],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except OSError as exc:
                log(f"SteamCMD failed to start: {exc}")
                return
            with STEAMCMD_LOCK:
                STEAMCMD_PROC = proc
            try:
                proc.stdin.write(
                    _steamcmd_script(appid, install_dir, username)
                )
                proc.stdin.close()
            except OSError:
                pass
            try:
                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if not line:
                        continue
                    low = line.lower()
                    if any(
                        word in low
                        for word in ("success", "error", "failed", "logged in")
                    ):
                        log(f"SteamCMD: {line}")
            except (OSError, ValueError):
                pass
            try:
                code = proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                code = proc.wait()
            stopped = getattr(proc, "_stopped", False)
            with STEAMCMD_LOCK:
                if STEAMCMD_PROC is proc:
                    STEAMCMD_PROC = None
            if stopped:
                log("SteamCMD: stopped.")
                return
            if code == 0:
                log(f"SteamCMD: app {appid} finished.")
            else:
                log(f"SteamCMD: app {appid} exited with code {code}.")
    finally:
        with STEAMCMD_LOCK:
            STEAMCMD_BUSY = False


def start_steamcmd(cfg: dict) -> None:
    global STEAMCMD_BUSY
    with STEAMCMD_LOCK:
        if STEAMCMD_BUSY:
            log("SteamCMD already running.")
            return
        STEAMCMD_BUSY = True
    threading.Thread(target=steamcmd_install, args=(cfg,), daemon=True).start()


def stop_steamcmd() -> None:
    with STEAMCMD_LOCK:
        proc = STEAMCMD_PROC
    if proc and proc.poll() is None:
        proc._stopped = True
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log("Stopped SteamCMD.")


def start_downloads(cfg: dict) -> None:
    mode = str(cfg.get("steam_install_mode", "queue")).strip().lower()
    if cfg.get("launch_steam"):
        steam = find_steam()
        if not steam:
            log("Steam not found; skipping Steam.")
        else:
            if process_running("steam.exe"):
                log("Steam already running.")
            else:
                launch_detached(steam)
                log("Started Steam.")
                time.sleep(4)
            if mode == "prompt":
                for appid in cfg.get("steam_apps", []):
                    appid = str(appid).strip()
                    if appid.isdigit():
                        try:
                            open_uri(f"steam://install/{appid}")
                            log(f"Requested Steam install for app {appid}.")
                        except OSError as exc:
                            log(f"Could not open steam://install/{appid}: {exc}")
                        time.sleep(1)
            elif mode == "steamcmd":
                start_steamcmd(cfg)
            try:
                open_uri("steam://open/downloads")
            except OSError:
                pass
    if cfg.get("launch_epic"):
        epic = find_epic()
        if not epic:
            log("Epic Games Launcher not found; skipping Epic.")
        elif process_running("EpicGamesLauncher.exe"):
            log("Epic Games Launcher already running.")
        else:
            launch_detached(epic)
            log("Started Epic Games Launcher.")


def stop_launchers(cfg: dict) -> None:
    stop_steamcmd()
    if not cfg.get("close_launchers_on_stop", True):
        return
    steam = find_steam()
    if steam and process_running("steam.exe"):
        try:
            subprocess.Popen(
                [steam, "-shutdown"],
                creationflags=subprocess.DETACHED_PROCESS
                | subprocess.CREATE_NEW_PROCESS_GROUP,
                close_fds=True,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        if not _wait_gone("steam.exe", 12):
            _taskkill("steam.exe")
        log("Closed Steam.")
    if process_running("EpicGamesLauncher.exe"):
        _taskkill("EpicGamesLauncher.exe")
        _taskkill("EpicWebHelper.exe")
        log("Closed Epic Games Launcher.")


def sleep_now() -> None:
    log("Putting PC to sleep (S3 standby).")
    try:
        ctypes.windll.powrprof.SetSuspendState(False, False, False)
    except Exception as exc:  # noqa: BLE001 - report any ctypes failure
        log(f"Sleep call failed: {exc}")
        return
    log("Resumed from sleep.")


# --------------------------------------------------------------------------- #
# Scheduler
# --------------------------------------------------------------------------- #
def current_window(now: datetime, start_t: dtime, stop_t: dtime):
    """Return (window_key_date, active) for the window containing `now`."""
    t = now.time()
    if start_t < stop_t:
        if start_t <= t < stop_t:
            return now.date(), True
        return None, False
    if t >= start_t:
        return now.date(), True
    if t < stop_t:
        return now.date() - timedelta(days=1), True
    return None, False


def stop_boundary(window_date: date, start_t: dtime, stop_t: dtime) -> datetime:
    if start_t < stop_t:
        return datetime.combine(window_date, stop_t)
    return datetime.combine(window_date + timedelta(days=1), stop_t)


def launchers_down(cfg: dict) -> bool:
    if cfg.get("launch_steam") and find_steam() and not process_running("steam.exe"):
        return True
    if (
        cfg.get("launch_epic")
        and find_epic()
        and not process_running("EpicGamesLauncher.exe")
    ):
        return True
    return False


def tick(cfg: dict) -> None:
    start_t = parse_hhmm(cfg.get("start_time"))
    stop_t = parse_hhmm(cfg.get("stop_time"))
    if not start_t or not stop_t or start_t == stop_t:
        return
    now = datetime.now()
    key, active = current_window(now, start_t, stop_t)
    with LOCK:
        state = load_state()
    phase = state.get("phase", "idle")

    if active:
        if phase == "running" and state.get("window_key") == key.isoformat():
            if launchers_down(cfg):
                log("Launchers not running during active window; starting again.")
                start_downloads(cfg)
        else:
            log(
                f"Window open ({cfg['start_time']}-{cfg['stop_time']}); "
                "starting downloads."
            )
            start_downloads(cfg)
            save_state(
                {
                    "phase": "running",
                    "window_key": key.isoformat(),
                    "started_at": now.isoformat(timespec="seconds"),
                }
            )
        return

    if phase != "running":
        return

    log("Window closed; stopping downloads.")
    stop_launchers(cfg)
    wkey = state.get("window_key")
    stopped = {
        "phase": "stopped",
        "window_key": wkey,
        "stopped_at": now.isoformat(timespec="seconds"),
    }
    if cfg.get("sleep_on_stop", True) and wkey:
        try:
            boundary = stop_boundary(date.fromisoformat(wkey), start_t, stop_t)
            late_min = (now - boundary).total_seconds() / 60.0
        except ValueError:
            late_min = 0.0
        grace = int(cfg.get("sleep_grace_minutes", 60) or 0)
        if late_min <= grace:
            save_state(stopped)
            sleep_now()
            return
        log(
            f"Skipping sleep: {late_min:.0f} min past stop time "
            f"(grace {grace} min)."
        )
    save_state(stopped)


def scheduler_loop(stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        try:
            cfg = load_config()
            if cfg.get("enabled"):
                tick(cfg)
        except Exception as exc:  # noqa: BLE001 - keep the loop alive
            log(f"Scheduler error: {exc}")
        stop_event.wait(TICK_SECONDS)


# --------------------------------------------------------------------------- #
# HTTP API / web UI
# --------------------------------------------------------------------------- #
def build_state() -> dict:
    cfg = load_config()
    with LOCK:
        state = load_state()
        logs = list(LOG_LINES[-80:])
    now = datetime.now()
    start_t = parse_hhmm(cfg.get("start_time"))
    stop_t = parse_hhmm(cfg.get("stop_time"))
    active = False
    if start_t and stop_t and start_t != stop_t:
        _, active = current_window(now, start_t, stop_t)
    return {
        "config": public_config(cfg),
        "state": state,
        "now": now.isoformat(timespec="seconds"),
        "in_window": active,
        "steam_exe": find_steam(),
        "epic_exe": find_epic(),
        "steamcmd_exe": find_steamcmd(cfg),
        "steamcmd_running": STEAMCMD_BUSY,
        "steam_running": process_running("steam.exe"),
        "epic_running": process_running("EpicGamesLauncher.exe"),
        "lan_ip": detect_lan_ip(),
        "urls": web_urls(cfg),
        "log": logs,
    }


def public_config(cfg: dict) -> dict:
    """Config for the browser, with the password redacted."""
    out = dict(cfg)
    out["auth_password"] = ""
    out["auth_password_set"] = bool(cfg.get("auth_password"))
    return out


def detect_lan_ip() -> str | None:
    """Return this machine's primary outbound IPv4 address, if any."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("10.255.255.255", 1))
            return sock.getsockname()[0]
        finally:
            sock.close()
    except OSError:
        return None


def resolve_bind_host(cfg: dict) -> str:
    """Resolve the configured bind address, expanding 'auto' to the LAN IP."""
    bind_host = str(cfg.get("bind_host", "127.0.0.1")).strip()
    if bind_host.lower() == "auto":
        return detect_lan_ip() or "127.0.0.1"
    return bind_host or "127.0.0.1"


def web_urls(cfg: dict) -> list[str]:
    port = int(cfg.get("port", 8787))
    bind_host = resolve_bind_host(cfg)
    if bind_host in ("127.0.0.1", "0.0.0.0"):
        return [f"http://127.0.0.1:{port}/"]
    return [f"http://{bind_host}:{port}/"]


class Handler(BaseHTTPRequestHandler):
    server_version = "GameScheduler/1.0"

    def log_message(self, fmt, *args):  # silence per-request logging
        pass

    def _send(self, code: int, body, ctype: str = "application/json") -> None:
        data = body if isinstance(body, bytes) else str(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
        if host in ("", "127.0.0.1", "localhost", "::1"):
            return True
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local:
                return True
        except ValueError:
            pass
        if host == socket.gethostname().lower():
            return True
        return host.endswith((".home", ".local", ".lan", ".internal"))

    def _authorized(self) -> bool:
        cfg = load_config()
        password = cfg.get("auth_password") or ""
        if not password:
            return True
        header = self.headers.get("Authorization") or ""
        if not header.startswith("Basic "):
            return False
        try:
            raw = base64.b64decode(header[6:].strip()).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - any decode failure means unauthorized
            return False
        user, _, given = raw.partition(":")
        expected_user = cfg.get("auth_user") or "admin"
        return hmac.compare_digest(user, expected_user) and hmac.compare_digest(
            given, password
        )

    def _unauthorized(self) -> None:
        data = json.dumps({"error": "authentication required"}).encode("utf-8")
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Game Scheduler"')
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if not self._host_ok():
            self._send(403, json.dumps({"error": "forbidden"}))
            return
        if not self._authorized():
            self._unauthorized()
            return
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            try:
                self._send(200, INDEX_FILE.read_bytes(), "text/html; charset=utf-8")
            except OSError:
                self._send(500, "index.html missing", "text/plain")
        elif path == "/api/state":
            self._send(200, json.dumps(build_state()))
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def do_POST(self) -> None:
        if not self._host_ok():
            self._send(403, json.dumps({"error": "forbidden"}))
            return
        if not self._authorized():
            self._unauthorized()
            return
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            self._send(400, json.dumps({"error": "bad json"}))
            return
        if path == "/api/config":
            existing = load_config()
            data = dict(payload) if isinstance(payload, dict) else {}
            if not data.get("auth_password"):
                data["auth_password"] = existing.get("auth_password", "")
            if "auth_user" not in data:
                data["auth_user"] = existing.get("auth_user", "admin")
            try:
                cfg = save_config(data)
            except ValueError as exc:
                self._send(400, json.dumps({"error": str(exc)}))
                return
            log("Configuration saved from web UI.")
            self._send(200, json.dumps({"ok": True, "config": public_config(cfg)}))
        elif path == "/api/action":
            action = str(payload.get("action", ""))
            cfg = load_config()
            handlers = {
                "start": lambda: start_downloads(cfg),
                "stop": lambda: stop_launchers(cfg),
                "sleep": sleep_now,
            }
            fn = handlers.get(action)
            if not fn:
                self._send(400, json.dumps({"error": "unknown action"}))
                return
            threading.Thread(target=fn, daemon=True).start()
            self._send(200, json.dumps({"ok": True, "action": action}))
        else:
            self._send(404, json.dumps({"error": "not found"}))


class Server(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True


def main() -> None:
    cfg = load_config()
    port = int(cfg.get("port", 8787))
    if LOG_FILE.exists():
        try:
            lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
            LOG_LINES.extend(lines[-MAX_LOG_LINES:])
        except OSError:
            pass
    stop_event = threading.Event()
    threading.Thread(
        target=scheduler_loop, args=(stop_event,), daemon=True
    ).start()
    try:
        bind_host = resolve_bind_host(cfg)
        httpd = Server((bind_host, port), Handler)
    except OSError as exc:
        log(f"Could not bind {bind_host}:{port}: {exc}")
        sys.exit(1)
    for url in web_urls(cfg):
        log(f"Game scheduler web UI listening on {url}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        httpd.server_close()


if __name__ == "__main__":
    main()
