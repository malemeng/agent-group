"""Silent Windows system-tray and standalone app-window launcher for agent-group."""

from __future__ import annotations

import atexit
import ctypes
from ctypes import wintypes
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import IO, Any
import urllib.error
import urllib.request
import webbrowser

from .config import AppSettings, PROJECT_ROOT

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
FALLBACK_PORTS = range(8788, 8800)
WINDOW_SIZE = "1220,780"
HEALTH_TIMEOUT_SEC = 15.0
MUTEX_NAME = "Local\\AgentGroupQQLauncherMutex"
ERROR_ALREADY_EXISTS = 183

# Windows process creation flags
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)

logger = logging.getLogger("agent_group.launcher")


def _settings_paths(settings: AppSettings | None = None) -> dict[str, Path]:
    cfg = settings or AppSettings()
    data_dir = cfg.data_dir
    return {
        "project_root": PROJECT_ROOT,
        "data_dir": data_dir,
        "runtime_dir": cfg.runtime_dir,
        "state_path": cfg.runtime_dir / "launcher_state.json",
        "launcher_log": data_dir / "launcher.log",
        "server_log": data_dir / "server.log",
        "browser_profile": data_dir / "browser_profile",
        "icon_path": cfg.web_dir / "avatars" / "app_icon.ico",
    }


def setup_logging(log_path: Path) -> None:
    """Configure UTF-8 file logging safe under pythonw.exe (where stdout/stderr are None)."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for h in list(logger.handlers):
        logger.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass
    handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
    handler.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    logger.addHandler(handler)


def is_frozen() -> bool:
    """Return True when running from a PyInstaller-frozen executable."""
    return bool(getattr(sys, "frozen", False))


def resolve_cli_exe() -> Path:
    """Return the console CLI executable beside a frozen GUI exe (for serve/mcp stdio)."""
    exe = Path(sys.executable).resolve()
    cli_name = "agent-group.exe" if sys.platform == "win32" else "agent-group"
    sibling = exe.with_name(cli_name)
    if sibling.is_file():
        return sibling
    return exe


def resolve_python_exe() -> Path:
    """Return console python.exe from the same environment (never pythonw.exe for uvicorn)."""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        sibling = exe.with_name("python.exe")
        if sibling.is_file():
            return sibling
    venv_py = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
    if venv_py.is_file():
        return venv_py
    return exe


def build_server_command(host: str, port: int, *, python_exe: Path | None = None) -> list[str]:
    """Build argv to launch the background FastAPI/Uvicorn server."""
    if python_exe is None and is_frozen():
        return [str(resolve_cli_exe()), "serve", "--host", host, "--port", str(port)]
    py = str(python_exe or resolve_python_exe())
    return [py, "-m", "agent_group", "serve", "--host", host, "--port", str(port)]


def build_base_url(host: str, port: int) -> str:
    return f"http://{host}:{port}"


def build_qoder_mcp_snippet(port: int, *, python_exe: Path | None = None) -> str:
    """Build JSON MCP configuration snippet pointing to the running server port."""
    if python_exe is None and is_frozen():
        cmd = str(resolve_cli_exe())
        args = ["mcp"]
    else:
        cmd = str(python_exe or resolve_python_exe())
        args = ["-m", "agent_group", "mcp"]
    payload = {
        "mcpServers": {
            "agent-group": {
                "command": cmd,
                "args": args,
                "env": {
                    "AGENT_GROUP_URL": build_base_url(DEFAULT_HOST, port),
                },
            }
        }
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


# ── State persistence & health probes ────────────────────────────────────────


def load_launcher_state(state_path: Path) -> dict[str, Any] | None:
    if not state_path.is_file():
        return None
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception as exc:
        logger.warning("Failed to read launcher state %s: %s", state_path, exc)
        return None


def save_launcher_state(
    state_path: Path,
    *,
    host: str,
    port: int,
    server_pid: int | None,
    launcher_pid: int | None = None,
) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "pid": launcher_pid if launcher_pid is not None else os.getpid(),
        "server_pid": server_pid,
        "host": host,
        "port": port,
        "url": build_base_url(host, port),
        "started_at": datetime.now().isoformat(timespec="seconds"),
    }
    fd, tmp_name = tempfile.mkstemp(prefix=".launcher_state_", suffix=".tmp", dir=str(state_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_name, state_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def remove_launcher_state(state_path: Path, *, owner_pid: int | None = None) -> None:
    try:
        if not state_path.is_file():
            return
        if owner_pid is not None:
            data = load_launcher_state(state_path)
            if data is not None and data.get("pid") not in (None, owner_pid):
                return
        state_path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Failed to remove state file %s: %s", state_path, exc)


def probe_health(url: str, timeout: float = 1.0) -> bool:
    """Return True if url responds with JSON {'ok': true} at /api/health (bypasses system proxy)."""
    health_url = f"{url.rstrip('/')}/api/health"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(health_url, headers={"Accept": "application/json"})
    try:
        with opener.open(req, timeout=timeout) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return isinstance(data, dict) and data.get("ok") is True
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError):
        return False


def find_running_server_url(
    state_path: Path,
    *,
    host: str = DEFAULT_HOST,
    default_port: int = DEFAULT_PORT,
    timeout: float = 1.0,
) -> str | None:
    """Probe saved port and default port; return URL if an agent-group server is already alive."""
    candidates: list[str] = []
    state = load_launcher_state(state_path)
    if state:
        saved_port = state.get("port")
        saved_host = state.get("host") or host
        if isinstance(saved_port, int) and 1 <= saved_port <= 65535:
            candidates.append(build_base_url(str(saved_host), saved_port))
    default_url = build_base_url(host, default_port)
    if default_url not in candidates:
        candidates.append(default_url)

    for url in candidates:
        if probe_health(url, timeout=timeout):
            return url
    return None


def is_port_free(host: str, port: int) -> bool:
    """Accurately check whether TCP port is free on Windows (avoids SO_REUSEADDR false positives)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.25)
        try:
            if probe.connect_ex((host, port)) == 0:
                return False
        except OSError:
            pass

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        try:
            sock.bind((host, port))
            return True
        except OSError:
            return False


def pick_port(
    host: str = DEFAULT_HOST,
    *,
    preferred_port: int = DEFAULT_PORT,
    fallback_ports: range = FALLBACK_PORTS,
) -> int:
    """Use preferred_port if free, otherwise first free port in fallback_ports."""
    if is_port_free(host, preferred_port):
        return preferred_port
    for port in fallback_ports:
        if port != preferred_port and is_port_free(host, port):
            return port
    raise RuntimeError(f"无可用端口 (已尝试 {preferred_port} 与 {fallback_ports.start}-{fallback_ports.stop - 1})")


# ── Single-instance Windows named mutex ──────────────────────────────────────


class _SingleInstanceMutex:
    def __init__(self, name: str = MUTEX_NAME) -> None:
        self._name = name
        self._handle: int | None = None
        self.already_exists = False

    def acquire(self) -> bool:
        if sys.platform != "win32":
            return True
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        handle = kernel32.CreateMutexW(None, False, self._name)
        err = ctypes.get_last_error()
        if not handle:
            logger.warning("CreateMutexW failed with error %s", err)
            return True
        self._handle = int(handle)
        if err == ERROR_ALREADY_EXISTS:
            self.already_exists = True
            return False
        return True

    def release(self) -> None:
        if sys.platform != "win32" or not self._handle:
            return
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            kernel32.CloseHandle(wintypes.HANDLE(self._handle))
        except Exception:
            pass
        finally:
            self._handle = None


# ── Server subprocess management ─────────────────────────────────────────────


def start_server_process(
    host: str,
    port: int,
    *,
    server_log_path: Path,
    vault_session: str | None = None,
    python_exe: Path | None = None,
    cwd: Path | None = None,
) -> tuple[subprocess.Popen[bytes], IO[str]]:
    """Spawn `python -m agent_group serve` silently, redirecting stdout+stderr to server_log_path."""
    server_log_path.parent.mkdir(parents=True, exist_ok=True)
    log_fh = open(server_log_path, "a", encoding="utf-8", errors="replace", buffering=1)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log_fh.write(f"\n===== [{stamp}] 启动 agent-group 服务 {host}:{port} =====\n")
    log_fh.flush()

    cmd = build_server_command(host, port, python_exe=python_exe)
    env = os.environ.copy()
    if vault_session:
        env["AGENT_GROUP_VAULT_ADMIN_TOKEN"] = vault_session
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"

    creationflags = (CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP) if sys.platform == "win32" else 0
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd or PROJECT_ROOT),
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=creationflags,
            close_fds=False,
        )
    except Exception:
        log_fh.close()
        raise
    logger.info("Started server subprocess pid=%s on %s:%s", proc.pid, host, port)
    return proc, log_fh


def wait_for_health(
    url: str,
    *,
    timeout: float = HEALTH_TIMEOUT_SEC,
    interval: float = 0.25,
    proc: subprocess.Popen[bytes] | None = None,
) -> bool:
    """Poll /api/health until ready, timeout expires, or subprocess exits early."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            logger.error("Server subprocess exited early with code %s", proc.returncode)
            return False
        if probe_health(url, timeout=0.8):
            return True
        time.sleep(interval)
    return probe_health(url, timeout=0.8)


def stop_server_process(
    proc: subprocess.Popen[bytes] | None,
    log_fh: IO[str] | None = None,
    *,
    timeout: float = 2.0,
) -> None:
    """Terminate server subprocess tree cleanly on Windows (taskkill /T /F) and close log file."""
    try:
        if proc is not None and proc.poll() is None:
            pid = proc.pid
            logger.info("Stopping server subprocess pid=%s", pid)
            if sys.platform == "win32":
                # On Windows, Popen.terminate() kills only the parent; taskkill /T /F kills the tree cleanly.
                _force_kill_tree(pid)
                try:
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    logger.warning("Server pid=%s still alive after taskkill; calling terminate()", pid)
                    try:
                        proc.terminate()
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass
            else:
                try:
                    proc.terminate()
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    _force_kill_tree(pid)
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
            logger.info("Server subprocess pid=%s stopped (rc=%s)", pid, proc.poll())
    finally:
        if log_fh is not None:
            try:
                stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                log_fh.write(f"===== [{stamp}] 服务进程已停止 =====\n")
                log_fh.flush()
            except Exception:
                pass
            try:
                log_fh.close()
            except Exception:
                pass


def _force_kill_tree(pid: int) -> None:
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=CREATE_NO_WINDOW,
                check=False,
            )
        except Exception as exc:
            logger.warning("taskkill failed for pid=%s: %s", pid, exc)
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


# ── Standalone app window & browser launch ───────────────────────────────────


def _find_app_path_registry(exe_name: str) -> Path | None:
    if sys.platform != "win32":
        return None
    try:
        import winreg

        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                try:
                    with winreg.OpenKey(
                        hive,
                        rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}",
                        0,
                        winreg.KEY_READ | view,
                    ) as key:
                        val, _ = winreg.QueryValueEx(key, None)
                        if val and Path(val).is_file():
                            return Path(val)
                except OSError:
                    continue
    except Exception:
        pass
    return None


def discover_app_browser() -> tuple[str, Path] | None:
    """Locate Microsoft Edge or Google Chrome for `--app=` standalone window mode."""
    prog_x86 = os.environ.get("ProgramFiles(x86)", "")
    prog = os.environ.get("ProgramFiles", "")
    local_app = os.environ.get("LOCALAPPDATA", "")

    candidates: list[tuple[str, Path]] = []
    which_edge = shutil.which("msedge")
    if which_edge:
        candidates.append(("edge", Path(which_edge)))
    for base in (prog_x86, prog, local_app):
        if base:
            candidates.append(("edge", Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"))
    reg_edge = _find_app_path_registry("msedge.exe")
    if reg_edge:
        candidates.append(("edge", reg_edge))

    which_chrome = shutil.which("chrome")
    if which_chrome:
        candidates.append(("chrome", Path(which_chrome)))
    for base in (prog, prog_x86, local_app):
        if base:
            candidates.append(("chrome", Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"))
    reg_chrome = _find_app_path_registry("chrome.exe")
    if reg_chrome:
        candidates.append(("chrome", reg_chrome))

    for kind, path in candidates:
        if path.is_file():
            return kind, path
    return None


def open_app_window(url: str, profile_dir: Path, *, window_size: str = WINDOW_SIZE) -> bool:
    """Open URL in standalone Edge/Chrome --app window; fall back to default browser."""
    found = discover_app_browser()
    if found is not None:
        kind, exe = found
        profile_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            str(exe),
            f"--app={url}",
            f"--window-size={window_size}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        try:
            subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            logger.info("Opened standalone %s window to %s", kind, url)
            return True
        except Exception as exc:
            logger.warning("Failed to launch %s app window: %s; falling back to webbrowser", exe, exc)

    logger.info("Opening default browser to %s", url)
    return bool(webbrowser.open(url))


def open_in_browser(url: str) -> bool:
    logger.info("Opening URL in default browser: %s", url)
    return bool(webbrowser.open(url))


# ── Windows clipboard helper ─────────────────────────────────────────────────


def _copy_clipboard_win32(text: str) -> bool:
    if sys.platform != "win32":
        return False
    GMEM_MOVEABLE = 0x0002
    CF_UNICODETEXT = 13

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    encoded = text.encode("utf-16-le") + b"\x00\x00"
    opened = False
    for _ in range(5):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.05)
    if not opened:
        return False

    h_mem = None
    try:
        if not user32.EmptyClipboard():
            return False
        h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
        if not h_mem:
            return False
        ptr = kernel32.GlobalLock(h_mem)
        if not ptr:
            kernel32.GlobalFree(h_mem)
            h_mem = None
            return False
        try:
            ctypes.memmove(ptr, encoded, len(encoded))
        finally:
            kernel32.GlobalUnlock(h_mem)
        if not user32.SetClipboardData(CF_UNICODETEXT, h_mem):
            kernel32.GlobalFree(h_mem)
            h_mem = None
            return False
        h_mem = None  # Ownership transferred to the OS clipboard
        return True
    finally:
        if h_mem:
            kernel32.GlobalFree(h_mem)
        user32.CloseClipboard()


def copy_to_clipboard(text: str) -> bool:
    """Copy Unicode text to Windows clipboard using Win32 API with PowerShell Set-Clipboard fallback."""
    try:
        if _copy_clipboard_win32(text):
            return True
    except Exception as exc:
        logger.warning("Win32 clipboard copy failed: %s; trying PowerShell fallback", exc)

    if sys.platform == "win32":
        try:
            res = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "[Console]::InputEncoding=[System.Text.Encoding]::UTF8; "
                    "$t=[Console]::In.ReadToEnd(); Set-Clipboard -Value $t",
                ],
                input=text.encode("utf-8"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
                creationflags=CREATE_NO_WINDOW,
                check=False,
            )
            return res.returncode == 0
        except Exception as exc:
            logger.error("PowerShell clipboard fallback failed: %s", exc)
    return False


# ── Tray controller ──────────────────────────────────────────────────────────


def _load_tray_image(icon_path: Path):
    from PIL import Image, ImageDraw

    if icon_path.is_file():
        with Image.open(icon_path) as im:
            im.load()
            return im.convert("RGBA").copy()

    fallback = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(fallback)
    draw.rounded_rectangle([2, 2, 61, 61], radius=14, fill=(18, 150, 219, 255))
    draw.ellipse([18, 18, 46, 46], fill=(255, 255, 255, 255))
    return fallback


def _ask_vault_token() -> str | None:
    """Explicit desktop launch only; do not use the clipboard, argv or token files."""
    from tkinter import Tk, simpledialog, messagebox
    root = Tk()
    root.withdraw()
    try:
        while True:
            value = simpledialog.askstring("Agent QQ 群 · 凭证管理", "设置本次运行的临时管理令牌（至少 20 位可见英文字符或数字）。"
                "\n稍后在设置页输入同一令牌。请勿使用业务密码或 API Key。"
                "\n退出托盘程序后失效，取消则不启动。", show="*", parent=root)
            if value is None:
                return None
            if not (20 <= len(value) <= 128 and value.isascii() and value.isprintable() and " " not in value):
                messagebox.showwarning("格式不符","请输入 20–128 个非空格 ASCII 可见字符。", parent=root)
                continue
            again = simpledialog.askstring("确认管理令牌","请再次输入本次临时管理令牌",show="*",parent=root)
            if again is None:
                return None
            if value == again:
                return value
            messagebox.showwarning("令牌不一致","两次输入不同，请重试。",parent=root)
    finally:
        root.destroy()


class AgentGroupTrayApp:
    def __init__(self, settings: AppSettings | None = None, *, host: str = DEFAULT_HOST) -> None:
        self.settings = settings or AppSettings(host=host)
        self.paths = _settings_paths(self.settings)
        self.host = host
        self.port: int = DEFAULT_PORT
        self.proc: subprocess.Popen[bytes] | None = None
        self.log_fh: IO[str] | None = None
        self._lock = threading.Lock()
        self._restart_lock = threading.Lock()
        self._shutting_down = False
        self._icon: Any = None
        self._mutex = _SingleInstanceMutex()
        self._vault_session = None

    @property
    def url(self) -> str:
        return build_base_url(self.host, self.port)

    def _tooltip(self) -> str:
        return f"Agent QQ 群 ({self.url})"

    def _notify(self, message: str, title: str = "Agent QQ 群") -> None:
        if self._icon is None:
            return
        try:
            self._icon.notify(message, title)
        except Exception:
            pass

    def _start_server(self, *, preferred_port: int = DEFAULT_PORT) -> bool:
        with self._lock:
            if self._shutting_down:
                return False
            self.port = pick_port(self.host, preferred_port=preferred_port)
            self.proc, self.log_fh = start_server_process(
                self.host,
                self.port,
                server_log_path=self.paths["server_log"],
                vault_session=self._vault_session,
                cwd=self.paths["project_root"],
            )
            save_launcher_state(
                self.paths["state_path"],
                host=self.host,
                port=self.port,
                server_pid=self.proc.pid,
            )
            if self._icon is not None:
                self._icon.title = self._tooltip()
            url = self.url
            proc = self.proc

        ready = wait_for_health(url, timeout=HEALTH_TIMEOUT_SEC, proc=proc)
        if ready:
            logger.info("Server ready at %s", url)
        else:
            logger.error("Server failed to become healthy at %s within %.1fs", url, HEALTH_TIMEOUT_SEC)
        return ready

    def _stop_server(self) -> None:
        with self._lock:
            proc = self.proc
            log_fh = self.log_fh
            self.proc = None
            self.log_fh = None
        stop_server_process(proc, log_fh)

    def _on_open_window(self, _icon=None, _item=None) -> None:
        open_app_window(self.url, self.paths["browser_profile"])

    def _on_open_browser(self, _icon=None, _item=None) -> None:
        open_in_browser(self.url)

    def _on_copy_mcp(self, _icon=None, _item=None) -> None:
        snippet = build_qoder_mcp_snippet(self.port)
        if copy_to_clipboard(snippet):
            logger.info("Copied Qoder MCP config for port %s", self.port)
            self._notify(f"已复制 Qoder MCP 配置 ({self.url})")
        else:
            logger.error("Failed to copy Qoder MCP config to clipboard")
            self._notify("复制 MCP 配置失败，请查看 launcher.log")

    def _on_open_log(self, _icon=None, _item=None) -> None:
        log_path = self.paths["server_log"]
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if not log_path.exists():
            log_path.touch()
        try:
            os.startfile(str(log_path))  # type: ignore[attr-defined]
        except Exception as exc:
            logger.error("Failed to open server log %s: %s", log_path, exc)

    def _on_open_data_dir(self, _icon=None, _item=None) -> None:
        data_dir = self.paths["data_dir"]
        data_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(data_dir))  # type: ignore[attr-defined]
        except Exception as exc:
            logger.error("Failed to open data dir %s: %s", data_dir, exc)

    def _on_restart(self, _icon=None, _item=None) -> None:
        if not self._restart_lock.acquire(blocking=False):
            logger.info("Restart already in progress; ignoring duplicate click")
            return

        def _worker() -> None:
            try:
                if self._shutting_down:
                    return
                logger.info("Restart requested by user")
                prev_port = self.port
                self._notify("正在重启后台服务…")
                self._stop_server()
                if self._shutting_down:
                    return
                ready = self._start_server(preferred_port=prev_port)
                if self._shutting_down:
                    self._stop_server()
                    return
                if ready:
                    self._notify(f"服务已重启 ({self.url})")
                else:
                    self._notify("服务重启超时，请打开运行日志排查")
            finally:
                self._restart_lock.release()

        threading.Thread(target=_worker, name="agent-group-restart", daemon=True).start()

    def _on_quit(self, icon=None, _item=None) -> None:
        logger.info("Quit requested by user")
        self.shutdown()
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass

    def shutdown(self) -> None:
        with self._lock:
            if self._shutting_down:
                return
            self._shutting_down = True
        self._stop_server()
        remove_launcher_state(self.paths["state_path"], owner_pid=os.getpid())
        self._mutex.release()

    def run(self) -> int:
        self.settings.ensure_dirs()
        setup_logging(self.paths["launcher_log"])
        logger.info("Launcher started (pid=%s, executable=%s)", os.getpid(), sys.executable)

        # 1. Fast single-instance check against already-healthy server
        existing_url = find_running_server_url(self.paths["state_path"], host=self.host)
        if existing_url:
            if "--vault-admin" in sys.argv:
                from tkinter import messagebox
                messagebox.showinfo("凭证管理", "检测到已有服务。请先等待任务完成，右键托盘图标选择退出，再启动凭证管理。")
                return 1
            logger.info("Existing server detected at %s; opening window and exiting", existing_url)
            open_app_window(existing_url, self.paths["browser_profile"])
            return 0

        # 2. Prevent concurrent startup race via Windows named mutex
        if not self._mutex.acquire():
            logger.info("Another launcher instance is already starting; waiting for health")
            deadline = time.monotonic() + HEALTH_TIMEOUT_SEC
            while time.monotonic() < deadline:
                existing_url = find_running_server_url(self.paths["state_path"], host=self.host, timeout=0.8)
                if existing_url:
                    logger.info("Primary launcher became healthy at %s; opening window", existing_url)
                    open_app_window(existing_url, self.paths["browser_profile"])
                    return 0
                time.sleep(0.3)
            logger.warning("Timed out waiting for primary launcher instance; exiting")
            return 1

        atexit.register(self.shutdown)
        try:
            if "--vault-admin" in sys.argv and not self.settings.vault_admin_token:
                self._vault_session = _ask_vault_token()
                if self._vault_session is None:
                    return 0
            ready = self._start_server(preferred_port=DEFAULT_PORT)
            if ready:
                open_app_window(self.url, self.paths["browser_profile"])

            import pystray

            menu = pystray.Menu(
                pystray.MenuItem("打开 QQ 群窗口", self._on_open_window, default=True),
                pystray.MenuItem("在浏览器中打开", self._on_open_browser),
                pystray.MenuItem("复制 Qoder MCP 配置", self._on_copy_mcp),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("打开运行日志", self._on_open_log),
                pystray.MenuItem("打开数据目录", self._on_open_data_dir),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("重启服务", self._on_restart),
                pystray.MenuItem("退出并停止后台", self._on_quit),
            )
            icon_img = _load_tray_image(self.paths["icon_path"])
            self._icon = pystray.Icon("agent-group", icon_img, self._tooltip(), menu)

            def _after_start(icon: Any) -> None:
                icon.visible = True
                if not ready:
                    self._notify("后台服务启动失败或超时，请点击“打开运行日志”排查")

            self._icon.run(setup=_after_start)
            return 0
        except Exception:
            logger.exception("Unhandled error in tray launcher")
            return 1
        finally:
            self.shutdown()


def main() -> None:
    app = AgentGroupTrayApp()
    raise SystemExit(app.run())


if __name__ == "__main__":
    main()
