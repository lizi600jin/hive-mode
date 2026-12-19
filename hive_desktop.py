#!/usr/bin/env python3
"""Doubao Desktop adaptation helpers.

The Doubao desktop app can load and run this skill, but its GUI does not expose a
headless model interface. Desktop users therefore get a zero-config bridge here:

1. detect the installed desktop app and the profile that loaded the skill;
2. reuse the desktop-bundled Python / Node.js runtimes (sandbox_runtime);
3. auto-provision the official Doubao CLI (@bytedance/doubao-cli, pinned version)
   through the bundled Node.js when no CLI is present, so parallel workers can
   be dispatched;
4. check login state and drive the one-time QR login flow (`hive login`).

Security notes:
- Every child process started here (official CLI, npm/node install, version
  probes) receives a minimized whitelist environment: desktop session tokens
  (DOUBAO_OFFICE_* etc.) and any variable whose name contains TOKEN / SECRET /
  KEY / COOKIE / PASSWORD / CREDENTIAL is never inherited.
- CLI auto-installation only talks to the official npm registry over HTTPS
  (https://registry.npmjs.org/). A custom registry is used only when the user
  explicitly sets HIVE_NPM_REGISTRY to a valid https:// URL; third-party mirrors
  are never used implicitly, and lifecycle scripts are not bypassed.
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

NPM_PACKAGE = "@bytedance/doubao-cli"
PINNED_CLI_VERSION = "2.41.1"
NPM_PACKAGE_SPEC = f"{NPM_PACKAGE}@{PINNED_CLI_VERSION}"
NPM_REGISTRY = "https://registry.npmjs.org/"
STATE_FILE = Path.home() / ".hive-mode" / "cli-state.json"

DESKTOP_ENV_KEYS = (
    "DOUBAO_SANDBOX_TYPE",
    "DOUBAO_OFFICE_AGENT_NAME",
    "DOUBAO_OFFICE_PLATFORM_APP_ID",
    "DOUBAO_OFFICE_USER_ACCESS_TOKEN",
    "CUA_BASE_PACK_DIR",
    "MCP_VM_CONVERSATION_ID",
)
_DESKTOP_ENV_KEYS_UPPER = frozenset(k.upper() for k in DESKTOP_ENV_KEYS)

# Exact whitelist (upper-case names) of host variables that child processes may inherit.
_ENV_WHITELIST_UPPER = frozenset({
    "PATH", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "USERNAME", "USER", "LOGNAME",
    "TEMP", "TMP", "TMPDIR", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES",
    "OS", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER",
    "LANG", "LC_ALL", "LC_CTYPE", "TERM", "SHELL", "TZ",
    "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
})
# Even if a name ever lands in the whitelist above, never pass credential-looking variables.
_SENSITIVE_KEY_RE = re.compile(r"(TOKEN|SECRET|KEY|COOKIE|PASSWORD|PASSWD|CREDENTIAL|TICKET|AUTH)", re.I)

_EXPIRED_HINTS = ("已过期", "过期", "expired")
_TRANSIENT_HINTS = ("auth_unavailable", "无法连接登录服务", "连接失败", "connection", "timeout", "超时",
                    "network", "502", "503", "504")


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def popup_kwargs() -> dict[str, Any]:
    """Hide console windows for child processes on Windows."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


# Backwards-compatible private alias.
_popup_kwargs = popup_kwargs


def sanitize_message(text: str) -> str:
    """Mask device/user IDs and credential-looking fragments before display."""
    s = str(text or "")
    s = re.sub(r"(用户\s*ID|设备\s*ID|user[ _-]?id|device[ _-]?id)\s*[：:]\s*[A-Za-z0-9_-]+",
               lambda m: f"{m.group(1)}：<已隐藏>", s, flags=re.I)
    s = re.sub(r"(?i)\b(token|secret|key|cookie|ticket)=([^\s&]+)", r"\1=<已隐藏>", s)
    return s.strip()


def minimal_env(binary: str | None = None, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build a whitelisted child environment with desktop credentials and secrets stripped."""
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if upper in _DESKTOP_ENV_KEYS_UPPER or upper not in _ENV_WHITELIST_UPPER:
            continue
        if _SENSITIVE_KEY_RE.search(key):
            continue
        env[key] = value
    env["DOUBAO_CLI_NO_UPDATE_CHECK"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if binary:
        old = env.get("PATH", "")
        bin_dir = str(Path(binary).parent)
        env["PATH"] = bin_dir + (os.pathsep + old if old else "")
    if extra:
        for key, value in extra.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
    return env


def cli_env(binary: str) -> dict[str, str]:
    """Environment for official Doubao CLI child processes."""
    return minimal_env(binary)


def _run_version(cmd: list[str], timeout: float = 8.0) -> str:
    try:
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, encoding="utf-8", errors="replace", timeout=timeout,
                           env=minimal_env(cmd[0]), **popup_kwargs())
        return r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _parse_version_tuple(text: str) -> tuple[int, ...] | None:
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    if not m:
        return None
    return tuple(int(g) for g in m.groups() if g is not None)


def is_desktop_session() -> bool:
    """True when this process was spawned inside the Doubao desktop app sandbox."""
    return any(os.environ.get(k) for k in DESKTOP_ENV_KEYS)


def desktop_user_data_dirs() -> list[Path]:
    """Candidate Doubao desktop `User Data` directories that actually exist."""
    candidates: list[Path] = []
    home = Path.home()
    if os.name == "nt":
        for key in ("LOCALAPPDATA", "APPDATA"):
            if os.environ.get(key):
                candidates.append(Path(os.environ[key]) / "Doubao" / "User Data")
    elif sys.platform == "darwin":
        support = home / "Library" / "Application Support"
        candidates.append(support / "Doubao" / "User Data")
        candidates.append(support / "Doubao")
    else:
        data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share")
        candidates.append(data / "Doubao" / "User Data")
        candidates.append(home / ".config" / "Doubao" / "User Data")
    out: list[Path] = []
    for p in candidates:
        if p.is_dir() and p not in out:
            out.append(p)
    return out


def desktop_user_data() -> Path | None:
    """Return the primary desktop `User Data` dir (the one holding agent profile data)."""
    for p in desktop_user_data_dirs():
        if (p / "Default" / ".doubao").is_dir() or (p / "Default" / "agent_infra").is_dir():
            return p
        try:
            if any(c.is_dir() and (c / ".doubao").is_dir() for c in p.iterdir()):
                return p
        except OSError:
            continue
    return None


def desktop_skill_roots() -> list[Path]:
    """Desktop profile `.user_skills` parent directories for existing workspaces."""
    roots: list[Path] = []
    for ud in desktop_user_data_dirs():
        try:
            profiles = [c for c in ud.iterdir() if c.is_dir() and (c / ".doubao" / "agent_mode" / "workspace").is_dir()]
        except OSError:
            continue
        for prof in profiles:
            roots.append(prof / ".doubao" / "agent_mode" / "workspace" / ".user_skills")
    return roots


def _looks_like_desktop_app_dir(path: Path) -> bool:
    if not path or not path.is_dir():
        return False
    try:
        if path.resolve() == Path(path.anchor):
            return False
    except OSError:
        return False
    for manifest in (path / "app" / "manifest.json", path / "resources" / "app" / "manifest.json",
                     path / "Contents" / "Resources" / "manifest.json"):
        if manifest.is_file():
            return True
    exe = path / ("app/Doubao.exe" if os.name == "nt" else "Contents/MacOS/Doubao")
    return exe.is_file()


def _windows_desktop_install() -> tuple[str | None, str | None]:
    """Return (app_dir, display_version) for the installed Doubao desktop app on Windows."""
    import winreg  # stdlib, Windows only

    exact = re.compile(r"^(豆包|doubao)(\s*桌面版|\s*desktop)?$", re.I)
    loose = re.compile(r"(豆包|doubao)", re.I)
    found: list[tuple[int, str, str | None]] = []
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                base = winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", 0, winreg.KEY_READ | view)
            except OSError:
                continue
            try:
                i = 0
                while True:
                    try:
                        name = winreg.EnumKey(base, i)
                    except OSError:
                        break
                    i += 1
                    try:
                        sub = winreg.OpenKey(base, name)

                        def _q(field: str) -> str:
                            try:
                                return str(winreg.QueryValueEx(sub, field)[0])
                            except OSError:
                                return ""

                        disp = _q("DisplayName")
                        if not loose.search(disp):
                            continue
                        candidates = [_q("InstallLocation"), _q("DisplayIcon"), _q("UninstallString")]
                        app_dir = _guess_windows_app_dir(candidates)
                        if app_dir and _looks_like_desktop_app_dir(app_dir):
                            rank = 0 if exact.match(disp.strip()) else 1
                            found.append((rank, str(app_dir), _q("DisplayVersion") or None))
                    except OSError:
                        continue
            finally:
                try:
                    winreg.CloseKey(base)
                except OSError:
                    pass
    if found:
        found.sort(key=lambda x: x[0])
        return found[0][1], found[0][2]
    return None, None


def _guess_windows_app_dir(raw_candidates: list[str]) -> Path | None:
    """Extract an absolute install directory from InstallLocation/DisplayIcon/UninstallString."""
    for raw in raw_candidates:
        value = (raw or "").strip()
        if not value:
            continue
        # Quoted executable path, possibly followed by args (e.g. "C:\App\uninstall.exe" /S).
        m = re.match(r'^"([^"]+)"', value)
        if m:
            p = Path(m.group(1))
        else:
            if "," in value and value.lower().split(",")[-1].strip().isdigit():
                value = value.rsplit(",", 1)[0].strip()  # DisplayIcon "path.exe,0"
            m = re.match(r"^([A-Za-z]:\\[^ ]+\.exe)\b", value, re.I)
            if m:
                p = Path(m.group(1))
            elif value.lower().endswith(".exe") and " " not in value:
                p = Path(value)
            else:
                # Treat as plain directory (InstallLocation).
                p = Path(value) if os.path.isabs(value) else None
        if not p or not p.is_absolute():
            continue
        d = p if p.is_dir() and p.suffix == "" else p.parent
        if d.is_dir() and d != Path(d.anchor):
            return d
    return None


def _linux_desktop_install() -> tuple[str | None, str | None]:
    """Detect Linux Doubao desktop app without confusing the standalone `doubao` CLI."""
    candidates: list[Path] = []
    for desktop_file in (Path("/usr/share/applications/doubao.desktop"),
                         Path.home() / ".local/share/applications/doubao.desktop"):
        try:
            for line in desktop_file.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("Exec="):
                    exe = line.split("=", 1)[1].strip().split()[0].strip('"')
                    if exe and os.path.isabs(exe):
                        candidates.append(Path(exe).parent)
        except OSError:
            continue
    candidates.extend([Path("/opt/Doubao"), Path("/opt/doubao"), Path("/usr/lib/doubao"), Path("/usr/share/doubao")])
    for c in candidates:
        if _looks_like_desktop_app_dir(c):
            return str(c), None
    return None, None


def desktop_app_info() -> dict[str, Any]:
    """Detect the installed Doubao desktop app (best-effort, never raises)."""
    app_dir: Path | None = None
    display_version: str | None = None
    try:
        if os.name == "nt":
            loc, display_version = _windows_desktop_install()
            if loc:
                app_dir = Path(loc)
        elif sys.platform == "darwin":
            cand = Path("/Applications/Doubao.app")
            if cand.is_dir():
                app_dir = cand
        else:
            loc, display_version = _linux_desktop_install()
            if loc:
                app_dir = Path(loc)
    except Exception:
        app_dir = None
    version: str | None = None
    if app_dir:
        for manifest in (app_dir / "app" / "manifest.json", app_dir / "Contents" / "Resources" / "manifest.json",
                         app_dir / "resources" / "app" / "manifest.json"):
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("version"):
                    version = str(data["version"])
                    break
            except (OSError, ValueError):
                continue
    return {"installed": app_dir is not None, "app_dir": str(app_dir) if app_dir else None,
            "version": version or display_version}


def _runtime_base_roots() -> list[Path]:
    """All sandbox_runtime/bases roots: desktop app User Data + standalone CLI sandbox_envs_dir."""
    roots: list[Path] = []
    home = Path.home()
    for ud in desktop_user_data_dirs():
        roots.append(ud / "sandbox_runtime" / "bases")
    if os.name == "nt":
        for key in ("LOCALAPPDATA", "APPDATA"):
            if os.environ.get(key):
                roots.append(Path(os.environ[key]) / "doubao_cli" / "sandbox_envs_dir" / "sandbox_runtime" / "bases")
    elif sys.platform == "darwin":
        support = home / "Library" / "Application Support"
        roots.append(support / "doubao_cli" / "sandbox_envs_dir" / "sandbox_runtime" / "bases")
        data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share")
        roots.append(data / "doubao_cli" / "sandbox_envs_dir" / "sandbox_runtime" / "bases")
    else:
        data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share")
        roots.append(data / "doubao_cli" / "sandbox_envs_dir" / "sandbox_runtime" / "bases")
        roots.append(home / ".config" / "Doubao" / "User Data" / "sandbox_runtime" / "bases")
    out: list[Path] = []
    for r in roots:
        if r.is_dir() and r not in out:
            out.append(r)
    return out


def _runtime_bases() -> list[Path]:
    bases: list[Path] = []
    for root in _runtime_base_roots():
        try:
            entries = [p for p in root.iterdir() if p.is_dir()]
        except OSError:
            continue
        entries.sort(key=_safe_mtime, reverse=True)
        bases.extend(entries)
    return bases


def _safe_mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def find_bundled_python() -> Path | None:
    """Desktop/CLI bundled Python 3.10+ runtime, preferring the highest version."""
    best: tuple[tuple[int, ...], Path] | None = None
    for base in _runtime_bases():
        exes = [base / "python/python.exe"] if os.name == "nt" else [base / "python/bin/python3", base / "python/bin/python"]
        for exe in exes:
            if not exe.is_file():
                continue
            ver = _run_version([str(exe), "-c", "import sys; print('%d.%d.%d' % sys.version_info[:3])"])
            tup = _parse_version_tuple(ver)
            if not tup or tup < (3, 10, 0):
                continue
            if best is None or tup > best[0]:
                best = (tup, exe)
            break
    return best[1] if best else None


def find_node_runtime() -> dict[str, Any] | None:
    """Return {'node': path, 'version': str, 'source': 'desktop'|'system', 'npm': list[str] argv prefix} or None."""
    desktop_candidates: list[tuple[tuple[int, ...], dict[str, Any]]] = []
    for base in _runtime_bases():
        if os.name == "nt":
            node_exe = base / "node" / "node.exe"
            npm_cli = base / "node" / "node_modules" / "npm" / "bin" / "npm-cli.js"
        else:
            node_exe = base / "node" / "bin" / "node"
            npm_cli = base / "node" / "lib" / "node_modules" / "npm" / "bin" / "npm-cli.js"
            if not npm_cli.is_file():
                npm_cli = base / "node" / "node_modules" / "npm" / "bin" / "npm-cli.js"
        if not (node_exe.is_file() and npm_cli.is_file()):
            continue
        ver = _run_version([str(node_exe), "--version"])
        tup = _parse_version_tuple(ver)
        if not tup or tup[0] < 18:
            continue
        desktop_candidates.append((tup, {"node": str(node_exe), "version": ver, "source": "desktop",
                                         "npm": [str(node_exe), str(npm_cli)]}))
    if desktop_candidates:
        desktop_candidates.sort(key=lambda x: x[0], reverse=True)
        return desktop_candidates[0][1]
    sys_node = shutil.which("node")
    npm_exe = shutil.which("npm.cmd") if os.name == "nt" else shutil.which("npm")
    if sys_node and npm_exe:
        ver = _run_version([sys_node, "--version"])
        tup = _parse_version_tuple(ver)
        if tup and tup[0] >= 18:
            return {"node": str(sys_node), "version": ver, "source": "system", "npm": [str(npm_exe)]}
    return None


def cli_runtime_exe() -> Path | None:
    """Native Doubao CLI binary installed by the official npm package."""
    home = Path.home()
    candidates: list[Path] = []
    if os.name == "nt":
        for key in ("LOCALAPPDATA", "APPDATA"):
            if os.environ.get(key):
                candidates.append(Path(os.environ[key]) / "doubao_cli" / "app" / "current" / "doubao.exe")
    else:
        xdg = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share")
        candidates.append(xdg / "doubao_cli" / "app" / "current" / "doubao")
        if sys.platform == "darwin":
            candidates.append(home / "Library" / "Application Support" / "doubao_cli" / "app" / "current" / "doubao")
    for p in candidates:
        if p.is_file() and (os.name == "nt" or os.access(p, os.X_OK)):
            return p
    return None


def auth_status(binary: str, timeout: float = 30.0) -> dict[str, Any]:
    """Inspect Doubao CLI login state via `doubao auth status --verify`."""
    try:
        r = subprocess.run([binary, "auth", "status", "--verify"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout,
                           env=cli_env(binary), **popup_kwargs())
    except (OSError, subprocess.SubprocessError) as exc:
        return {"state": "unknown", "returncode": -1, "message": sanitize_message(str(exc))}
    out = (r.stdout or "").strip()
    lines = [ln.strip() for ln in out.splitlines() if ln.strip() and ln.strip() not in "{}[]"]
    message = sanitize_message(lines[-1]) if lines else ""
    if r.returncode == 0:
        state = "logged_in"
    elif r.returncode == 4 or any(re.match(r"^\s*(login_required|not_logged_in)\b", ln) for ln in lines):
        state = "login_required"
    else:
        state = "unknown"
    return {"state": state, "returncode": r.returncode, "message": message}


def _valid_qr_path(raw: str) -> str | None:
    """Only accept real image files located under the system temp directory."""
    try:
        p = Path(raw).expanduser().resolve()
        tmp = Path(tempfile.gettempdir()).resolve()
        p.relative_to(tmp)
        if p.is_file() and p.stat().st_size > 0 and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".bmp", ".gif"):
            return str(p)
    except (OSError, ValueError):
        pass
    return None


def _cleanup_qr(path: str | None) -> None:
    if not path:
        return
    try:
        p = Path(path).resolve()
        p.relative_to(Path(tempfile.gettempdir()).resolve())
        if p.is_file():
            p.unlink()
    except (OSError, ValueError):
        pass


def _safe_call(cb: Callable[[str], None] | None, text: str) -> None:
    if not cb:
        return
    try:
        cb(text)
    except Exception:
        pass


def _interruptible_sleep(seconds: float, deadline: float) -> bool:
    """Sleep up to `seconds` (clipped to deadline). Returns True if interrupted by Ctrl+C."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False
    try:
        time.sleep(min(seconds, remaining))
        return False
    except KeyboardInterrupt:
        return True


def _classify_login_failure(lines: list[str]) -> str:
    text = "\n".join(lines)
    low = text.lower()
    if any(h in text for h in ("已过期", "过期")) or "expired" in low:
        return "expired"
    if any(h.lower() in low for h in _TRANSIENT_HINTS):
        return "transient"
    return "unknown"


def _confirm_logged_in(binary: str) -> dict[str, Any]:
    """Re-verify login state after the CLI reports success."""
    st: dict[str, Any] = {"state": "unknown", "returncode": -1, "message": ""}
    for i in range(3):
        st = auth_status(binary)
        if st.get("state") == "logged_in":
            return st
        if i < 2:
            time.sleep(1.0)
    return st


def login_with_qr(binary: str, timeout_sec: int = 300,
                  on_qr: Callable[[str], None] | None = None,
                  on_line: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Run `doubao login --qr=png`, reporting QR_IMAGE=<path> as soon as it appears, and wait for the scan.

    Doubao login QR codes expire quickly; the QR is refreshed automatically until
    the overall timeout. Failures are classified (expired / transient / unknown)
    with backoff, and success from the CLI is always re-verified via auth_status.
    """
    deadline = time.monotonic() + max(5, int(timeout_sec))
    last_qr: str | None = None
    last_message = ""
    attempt = 0
    expired_delay = 1.0
    transient_delay = 1.0
    unknown_delay = 2.0
    fast_failures = 0
    while True:
        if deadline - time.monotonic() <= 0:
            return {"ok": False, "state": "timeout", "message": last_message or f"等待扫码超时（{timeout_sec} 秒）", "qr": last_qr}
        attempt += 1
        started = time.monotonic()
        try:
            proc = subprocess.Popen([binary, "login", "--qr=png"], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    encoding="utf-8", errors="replace", env=cli_env(binary), **popup_kwargs())
        except OSError as exc:
            return {"ok": False, "state": "error", "message": sanitize_message(str(exc)), "qr": last_qr}
        lines: "queue.Queue[str | None]" = queue.Queue()

        def _pump(p: "subprocess.Popen[str]" = proc, q: "queue.Queue[str | None]" = lines) -> None:
            try:
                assert p.stdout is not None
                for ln in p.stdout:
                    q.put(ln.rstrip("\r\n"))
            except (OSError, ValueError):
                pass
            finally:
                q.put(None)

        threading.Thread(target=_pump, daemon=True).start()
        tail: deque[str] = deque(maxlen=20)
        attempt_qr: str | None = None
        saw_qr = False
        interrupted = False
        timed_out_attempt = False
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out_attempt = True
                    break
                try:
                    line = lines.get(timeout=min(0.25, remaining))
                except queue.Empty:
                    continue  # the pump's None sentinel always ends the loop after the pipe is drained
                if line is None:
                    break
                tail.append(line)
                if line.startswith("QR_IMAGE="):
                    raw = line.split("=", 1)[1].strip()
                    valid = _valid_qr_path(raw)
                    if valid:
                        attempt_qr = valid
                        last_qr = valid
                        saw_qr = True
                        _safe_call(on_qr, valid)
                    else:
                        _safe_call(on_line, "[hive] 忽略不在临时目录内的无效二维码路径")
                elif line.strip():
                    _safe_call(on_line, sanitize_message(line.strip()))
        except KeyboardInterrupt:
            interrupted = True
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.SubprocessError:
                    proc.kill()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.SubprocessError:
                        pass
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except OSError:
                pass
            _cleanup_qr(attempt_qr)
        if interrupted:
            return {"ok": False, "state": "cancelled", "message": "已取消登录", "qr": last_qr}
        if timed_out_attempt:
            return {"ok": False, "state": "timeout", "message": last_message or f"等待扫码超时（{timeout_sec} 秒）", "qr": last_qr}

        failure_lines = [ln for ln in tail if ln.strip() and not ln.startswith("QR_IMAGE=")]
        kind = _classify_login_failure(failure_lines)
        detail = sanitize_message(failure_lines[-1]) if failure_lines else f"login 退出码 {proc.returncode}"

        if proc.returncode == 0 and kind != "expired":
            st = _confirm_logged_in(binary)
            if st.get("state") == "logged_in":
                return {"ok": True, "state": "logged_in", "message": "扫码登录成功", "qr": last_qr}
            kind = "unknown"
            detail = f"CLI 返回成功但登录态复核未通过：{st.get('message') or st.get('state')}"

        elapsed = time.monotonic() - started
        if not saw_qr and elapsed < 2.0:
            fast_failures += 1
        else:
            fast_failures = 0
        if kind == "unknown" and fast_failures >= 3:
            return {"ok": False, "state": "failed", "message": f"登录失败：{detail}", "qr": last_qr}

        last_message = detail
        if kind == "expired":
            delay = expired_delay
            note = "二维码已失效，正在刷新二维码"
        elif kind == "transient":
            delay = transient_delay
            transient_delay = min(15.0, transient_delay * 2)
            note = "登录服务暂不可用，稍后重试"
        else:
            delay = unknown_delay
            unknown_delay = min(20.0, unknown_delay * 2)
            note = "登录未完成，稍后重试"
        if saw_qr:
            transient_delay, unknown_delay = 1.0, 2.0
        _safe_call(on_line, f"[hive] {note}：{detail}")
        if deadline - time.monotonic() <= 0:
            return {"ok": False, "state": "timeout", "message": last_message, "qr": last_qr}
        if _interruptible_sleep(delay, deadline):
            return {"ok": False, "state": "cancelled", "message": "已取消登录", "qr": last_qr}


def _write_state(obj: dict[str, Any]) -> bool:
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(STATE_FILE.parent, 0o700)
            except OSError:
                pass
        tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
        if os.name != "nt":
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        os.replace(tmp, STATE_FILE)
        return True
    except OSError:
        return False


def read_state() -> dict[str, Any]:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def validate_registry(value: str) -> str:
    """Validate HIVE_NPM_REGISTRY: must be a plain https:// registry URL."""
    raw = (value or "").strip()
    if not raw:
        raise ValueError("HIVE_NPM_REGISTRY 不能为空")
    if len(raw) > 512 or raw.startswith("-") or any(ch.isspace() for ch in raw):
        raise ValueError("HIVE_NPM_REGISTRY 必须是合法的 https:// URL，且不能以 '-' 开头或包含空白字符")
    parsed = urlparse(raw)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("HIVE_NPM_REGISTRY 必须使用 https:// 且包含有效主机名")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("HIVE_NPM_REGISTRY 不允许包含用户名或密码")
    if parsed.query or parsed.fragment:
        raise ValueError("HIVE_NPM_REGISTRY 不允许包含查询参数或片段")
    return raw if raw.endswith("/") else raw + "/"


def _kill_tree(proc: "subprocess.Popen[str]") -> None:
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, **popup_kwargs())
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.SubprocessError:
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=5)
        except subprocess.SubprocessError:
            pass


def _run_process_tree(cmd: list[str], cwd: str, env: dict[str, str], timeout: int) -> tuple[int, str]:
    kw: dict[str, Any] = dict(cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    if os.name == "nt":
        proc = subprocess.Popen(cmd, creationflags=subprocess.CREATE_NO_WINDOW, **kw)
    else:
        proc = subprocess.Popen(cmd, start_new_session=True, **kw)
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out or ""
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            out, _ = proc.communicate(timeout=5)
        except (OSError, subprocess.SubprocessError):
            out = ""
        return -9, (out or "") + f"\n[hive] 安装超时（{timeout} 秒），已终止安装进程树"


def bootstrap_doubao_cli(progress: Callable[[str], None] | None = None,
                         timeout_sec: int = 300) -> dict[str, Any]:
    """Install the pinned official Doubao CLI through the desktop-bundled (or system) Node.js.

    Returns {'ok': bool, 'path': str|None, 'message': str, 'version': str|None, 'registry': str|None}.
    Never raises: all OSError / validation problems are returned as a structured failure.
    """
    def say(msg: str) -> None:
        if progress:
            try:
                progress(msg)
            except Exception:
                pass

    def fail(message: str, registry: str | None = None) -> dict[str, Any]:
        return {"ok": False, "path": None, "version": None, "message": message, "registry": registry}

    try:
        existing = cli_runtime_exe()
        if existing:
            ver = _run_version([str(existing), "--version"])
            if ver:
                return {"ok": True, "path": str(existing), "version": ver, "message": "Doubao CLI 已安装", "registry": None}
            say("检测到原生运行时但无法执行版本探测，尝试重新安装…")

        override = os.environ.get("HIVE_NPM_REGISTRY")
        registry = validate_registry(override) if override else NPM_REGISTRY

        node = find_node_runtime()
        if not node:
            return fail("未找到可用的 Node.js 18+（豆包桌面版自带运行时或系统 Node 均不可用），无法自动安装 Doubao CLI。", registry)

        prefix = Path.home() / ".hive-mode" / "doubao-cli"
        npmrc = prefix / ".npmrc"
        try:
            prefix.mkdir(parents=True, exist_ok=True)
            pkg_json = prefix / "package.json"
            if not pkg_json.exists():
                pkg_json.write_text(json.dumps({"name": "hive-mode-doubao-cli", "private": True}, ensure_ascii=False, indent=2), encoding="utf-8")
            # Empty, controlled user config so a user-level .npmrc cannot silently redirect or disable scripts.
            npmrc.write_text("", encoding="utf-8")
        except OSError as exc:
            return fail(f"无法准备安装目录 {prefix}：{exc}", registry)

        env = minimal_env(node["node"])
        env.update({
            "npm_config_audit": "false",
            "npm_config_fund": "false",
            "npm_config_loglevel": "error",
            "npm_config_update_notifier": "false",
        })
        cmd = list(node["npm"]) + ["install", NPM_PACKAGE_SPEC, f"--registry={registry}",
                                   f"--userconfig={npmrc}", "--no-audit", "--no-fund", "--loglevel=error"]
        say(f"使用 Node.js {node['version']}（{'桌面版内置' if node['source'] == 'desktop' else '系统'}）安装 {NPM_PACKAGE_SPEC}…")
        say(f"npm registry: {registry}")
        rc, out = _run_process_tree(cmd, cwd=str(prefix), env=env, timeout=timeout_sec)
        logs = [ln for ln in (out or "").splitlines() if ln.strip()][-12:]
        exe = cli_runtime_exe()
        if not exe:
            detail = logs[-1] if logs else f"npm 退出码 {rc}"
            return fail(
                f"自动安装未得到原生运行时（{detail}）。若 npm 限制了生命周期脚本（例如 ignore-scripts=true），"
                f"官方包无法下载原生二进制；请调整该配置后重试，或手动安装 {NPM_PACKAGE_SPEC}。", registry)
        ver = _run_version([str(exe), "--version"])
        if not ver:
            return fail(f"已安装到 {exe}，但无法执行版本探测，请检查安装完整性后重试。", registry)
        _write_state({"installed_at": _now_iso(), "version": ver, "package": NPM_PACKAGE_SPEC, "method": "npm",
                      "registry": registry, "node": node["node"], "node_source": node["source"],
                      "prefix": str(prefix), "path": str(exe)})
        say(f"Doubao CLI 安装完成：{ver}（{exe}）")
        return {"ok": True, "path": str(exe), "version": ver, "message": "安装完成", "registry": registry}
    except OSError as exc:
        return fail(f"自动安装失败：{exc}")
    except ValueError as exc:
        return fail(str(exc))
    except Exception as exc:  # defensive: bootstrap is best-effort and must not crash callers
        return fail(f"自动安装失败：{exc}")