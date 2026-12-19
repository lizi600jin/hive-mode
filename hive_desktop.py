#!/usr/bin/env python3
"""Doubao Desktop adaptation helpers.

The Doubao desktop app can load and run this skill, but its GUI does not expose a
headless model interface. Desktop users therefore get a zero-config bridge here:

1. detect the installed desktop app and the profile that loaded the skill;
2. reuse the desktop-bundled Python / Node.js runtimes (sandbox_runtime);
3. auto-provision the official Doubao CLI (@bytedance/doubao-cli) through the
   bundled Node.js when no CLI is present, so parallel workers can be dispatched;
4. check login state and drive the one-time QR login flow (`hive login`).
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

NPM_PACKAGE = "@bytedance/doubao-cli"
NPM_REGISTRIES = ("https://registry.npmjs.org/", "https://registry.npmmirror.com/")
STATE_FILE = Path.home() / ".hive-mode" / "cli-state.json"

DESKTOP_ENV_KEYS = (
    "DOUBAO_SANDBOX_TYPE",
    "DOUBAO_OFFICE_AGENT_NAME",
    "DOUBAO_OFFICE_PLATFORM_APP_ID",
    "DOUBAO_OFFICE_USER_ACCESS_TOKEN",
    "CUA_BASE_PACK_DIR",
    "MCP_VM_CONVERSATION_ID",
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _run_version(cmd: list[str], timeout: float = 8.0) -> str:
    try:
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, encoding="utf-8", errors="replace", timeout=timeout)
        return r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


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
                candidates.append(Path(os.environ[key]) / "doubao_cli" / "app" / "current")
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
    """Desktop profile `.user_skills` directories that exist for this user."""
    roots: list[Path] = []
    for ud in desktop_user_data_dirs():
        try:
            profiles = [c for c in ud.iterdir() if c.is_dir() and (c / ".doubao" / "agent_mode" / "workspace").is_dir()]
        except OSError:
            continue
        for prof in profiles:
            roots.append(prof / ".doubao" / "agent_mode" / "workspace" / ".user_skills")
    return roots


def _windows_desktop_install() -> tuple[str | None, str | None]:
    """Return (app_dir, version) for the installed Doubao desktop app on Windows."""
    import winreg  # stdlib, Windows only

    found: list[tuple[str, str]] = []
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
                        disp = str(winreg.QueryValueEx(sub, "DisplayName")[0])
                        if "豆包" not in disp and "doubao" not in disp.lower():
                            continue
                        loc = ""
                        try:
                            loc = str(winreg.QueryValueEx(sub, "UninstallString")[0])
                        except OSError:
                            pass
                        if loc:
                            app_dir = Path(loc.strip('"')).parent
                            if app_dir.is_dir():
                                found.append((str(app_dir), disp))
                    except OSError:
                        continue
            finally:
                try:
                    winreg.CloseKey(base)
                except OSError:
                    pass
    if found:
        return found[0][0], None
    return None, None


def desktop_app_info() -> dict[str, Any]:
    """Detect the installed Doubao desktop app (best-effort, never raises)."""
    app_dir: Path | None = None
    if os.name == "nt":
        loc, _ = _windows_desktop_install()
        if loc:
            app_dir = Path(loc)
    elif sys.platform == "darwin":
        cand = Path("/Applications/Doubao.app")
        if cand.is_dir():
            app_dir = cand
    else:
        for name in ("doubao-desktop", "doubao"):
            w = shutil.which(name)
            if w:
                app_dir = Path(w).resolve().parent
                break
    version: str | None = None
    if app_dir:
        for manifest in (app_dir / "app" / "manifest.json", app_dir / "Contents" / "Resources" / "manifest.json"):
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("version"):
                    version = str(data["version"])
                    break
            except (OSError, ValueError):
                continue
    return {"installed": app_dir is not None, "app_dir": str(app_dir) if app_dir else None, "version": version}


def _runtime_bases() -> list[Path]:
    bases: list[Path] = []
    for ud in desktop_user_data_dirs():
        root = ud / "sandbox_runtime" / "bases"
        if not root.is_dir():
            continue
        try:
            entries = [p for p in root.iterdir() if p.is_dir()]
        except OSError:
            continue
        entries.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
        bases.extend(entries)
    return bases


def find_bundled_python() -> Path | None:
    """Desktop-bundled Python 3.10+ runtime (sandbox_runtime/bases/*/python)."""
    for base in _runtime_bases():
        exe = base / ("python/python.exe" if os.name == "nt" else "python/bin/python3")
        if not exe.is_file():
            continue
        ver = _run_version([str(exe), "-c", "import sys; print('%d.%d' % sys.version_info[:2])"])
        try:
            major, minor = (int(x) for x in ver.splitlines()[-1].strip().split("."))
        except (ValueError, IndexError):
            continue
        if (major, minor) >= (3, 10):
            return exe
    return None


def find_node_runtime() -> dict[str, Any] | None:
    """Return {'node': path, 'version': str, 'source': 'desktop'|'system', 'npm': list[cmd]} or None."""
    candidates: list[tuple[Path, list[list[str]], str]] = []
    for base in _runtime_bases():
        if os.name == "nt":
            node_exe = base / "node" / "node.exe"
            npm_cli = base / "node" / "node_modules" / "npm" / "bin" / "npm-cli.js"
        else:
            node_exe = base / "node" / "bin" / "node"
            npm_cli = base / "node" / "lib" / "node_modules" / "npm" / "bin" / "npm-cli.js"
            if not npm_cli.is_file():
                npm_cli = base / "node" / "node_modules" / "npm" / "bin" / "npm-cli.js"
        if node_exe.is_file():
            cmds: list[list[str]] = []
            if npm_cli.is_file():
                cmds.append([str(node_exe), str(npm_cli)])
            candidates.append((node_exe, cmds, "desktop"))
    sys_node = shutil.which("node")
    if sys_node:
        cmds = []
        npm_exe = shutil.which("npm.cmd") if os.name == "nt" else shutil.which("npm")
        if not npm_exe:
            npm_exe = shutil.which("npm")
        if npm_exe:
            cmds.append([npm_exe])
        candidates.append((Path(sys_node), cmds, "system"))
    for node_exe, cmds, source in candidates:
        if not cmds:
            continue
        ver = _run_version([str(node_exe), "--version"])
        try:
            major = int(ver.lstrip("v").split(".")[0])
        except (ValueError, IndexError):
            continue
        if major >= 18:
            return {"node": str(node_exe), "version": ver, "source": source, "npm": cmds[0]}
    return None


def cli_runtime_exe() -> Path | None:
    """Native Doubao CLI binary installed by the npm postinstall script."""
    home = Path.home()
    candidates: list[Path] = []
    if os.name == "nt":
        for key in ("LOCALAPPDATA", "APPDATA"):
            if os.environ.get(key):
                exe = Path(os.environ[key]) / "doubao_cli" / "app" / "current" / "doubao.exe"
                candidates.append(exe)
    elif sys.platform == "darwin":
        support = home / "Library" / "Application Support"
        candidates.append(support / "doubao_cli" / "app" / "current" / "doubao")
    else:
        data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share")
        candidates.append(data / "doubao_cli" / "app" / "current" / "doubao")
    for p in candidates:
        if p.is_file() and (os.name == "nt" or os.access(p, os.X_OK)):
            return p
    return None


def cli_env(binary: str) -> dict[str, str]:
    env = os.environ.copy()
    env.update(DOUBAO_CLI_NO_UPDATE_CHECK="1", PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    env["PATH"] = str(Path(binary).parent) + os.pathsep + env.get("PATH", "")
    return env


def _popup_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def auth_status(binary: str, timeout: float = 30.0) -> dict[str, Any]:
    """Inspect Doubao CLI login state via `doubao auth status --verify`."""
    try:
        r = subprocess.run([binary, "auth", "status", "--verify"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout, env=cli_env(binary), **_popup_kwargs())
    except (OSError, subprocess.SubprocessError) as exc:
        return {"state": "unknown", "returncode": -1, "message": str(exc)}
    out = r.stdout.strip()
    message = out.splitlines()[-1].strip() if out else ""
    if r.returncode == 0:
        state = "logged_in"
    elif r.returncode == 4 or "login_required" in out:
        state = "login_required"
    else:
        state = "unknown"
    return {"state": state, "returncode": r.returncode, "message": message}


def login_with_qr(binary: str, timeout_sec: int = 300,
                  on_qr: Callable[[str], None] | None = None,
                  on_line: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Run `doubao login --qr=png`, reporting QR_IMAGE=<path> as soon as it appears, and wait for the scan.

    Doubao login QR codes expire quickly; when the CLI reports an expired/unavailable QR
    we transparently request a fresh one until the overall timeout is reached, calling
    ``on_qr`` again with the new image path each time.
    """
    def emit(msg: str) -> None:
        if on_line and msg:
            on_line(msg)

    deadline = time.monotonic() + max(5, int(timeout_sec))
    last_qr: str | None = None
    last_message = ""
    attempt = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"ok": False, "state": "timeout", "message": last_message or f"等待扫码超时（{timeout_sec} 秒）", "qr": last_qr}
        attempt += 1
        try:
            proc = subprocess.Popen([binary, "login", "--qr=png"], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    encoding="utf-8", errors="replace", env=cli_env(binary), **_popup_kwargs())
        except OSError as exc:
            return {"ok": False, "state": "error", "message": str(exc), "qr": last_qr}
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
        tail: list[str] = []
        expired = False
        interrupted = False
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    line = lines.get(timeout=min(0.5, remaining))
                except queue.Empty:
                    if proc.poll() is not None:
                        break
                    continue
                if line is None:
                    break
                tail.append(line)
                if line.startswith("QR_IMAGE="):
                    last_qr = line.split("=", 1)[1].strip()
                    if on_qr:
                        on_qr(last_qr)
                elif line.strip():
                    if any(k in line for k in ("已过期", "expired", "auth_unavailable", "无法连接登录服务")):
                        expired = True
                    emit(line.strip())
        except KeyboardInterrupt:
            interrupted = True
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.SubprocessError:
                    proc.kill()
        if interrupted:
            return {"ok": False, "state": "cancelled", "message": "已取消登录", "qr": last_qr}
        if proc.returncode == 0 and time.monotonic() < deadline:
            return {"ok": True, "state": "logged_in", "message": "扫码登录成功", "qr": last_qr}
        if time.monotonic() >= deadline:
            return {"ok": False, "state": "timeout", "message": last_message or f"等待扫码超时（{timeout_sec} 秒）", "qr": last_qr}
        last_message = next((ln for ln in reversed(tail) if ln.strip()), "") or f"login 退出码 {proc.returncode}"
        if expired:
            # Rotate the QR code automatically and keep waiting.
            emit(f"[hive] 二维码已失效，正在刷新二维码（第 {attempt + 1} 次）…")
            time.sleep(1.0)
            continue
        # Unknown failure (e.g. transient network hiccup): one short backoff, then retry until timeout.
        emit(f"[hive] 登录未完成：{last_message}；2 秒后重试…")
        time.sleep(2.0)


def _write_state(obj: dict[str, Any]) -> None:
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def bootstrap_doubao_cli(progress: Callable[[str], None] | None = None,
                         timeout_sec: int = 300) -> dict[str, Any]:
    """Install the official Doubao CLI through the desktop-bundled (or system) Node.js.

    Returns {'ok': bool, 'path': str|None, 'message': str, 'version': str|None}.
    """
    def say(msg: str) -> None:
        if progress:
            progress(msg)

    existing = cli_runtime_exe()
    if existing:
        ver = _run_version([str(existing), "--version"])
        return {"ok": True, "path": str(existing), "version": ver or None, "message": "Doubao CLI 已安装"}

    node = find_node_runtime()
    if not node:
        return {"ok": False, "path": None, "version": None,
                "message": "未找到可用的 Node.js 18+（豆包桌面版自带运行时或系统 Node 均不可用），无法自动安装 Doubao CLI。"}

    prefix = Path.home() / ".hive-mode" / "doubao-cli"
    prefix.mkdir(parents=True, exist_ok=True)
    pkg_json = prefix / "package.json"
    if not pkg_json.exists():
        pkg_json.write_text(json.dumps({"name": "hive-mode-doubao-cli", "private": True}, ensure_ascii=False, indent=2), encoding="utf-8")

    env = cli_env(node["node"])
    env["npm_config_audit"] = "false"
    env["npm_config_fund"] = "false"
    env["npm_config_loglevel"] = "error"
    if env.get("NPM_CONFIG_PREFIX") == "":
        env.pop("NPM_CONFIG_PREFIX", None)

    override = (os.environ.get("HIVE_NPM_REGISTRY") or "").strip()
    registries = (override,) if override else NPM_REGISTRIES
    logs: list[str] = []
    say(f"使用 Node.js {node['version']}（{'桌面版内置' if node['source'] == 'desktop' else '系统'}）安装 {NPM_PACKAGE}…")
    for reg in registries:
        cmd = list(node["npm"]) + ["install", NPM_PACKAGE, "--registry", reg, "--no-audit", "--no-fund", "--loglevel=error"]
        say(f"npm registry: {reg}")
        try:
            r = subprocess.run(cmd, cwd=str(prefix), env=env, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                               encoding="utf-8", errors="replace", timeout=timeout_sec, **_popup_kwargs())
            logs = [ln for ln in r.stdout.splitlines() if ln.strip()][-12:]
        except (OSError, subprocess.SubprocessError) as exc:
            logs = [str(exc)]
            say(f"安装失败：{logs[-1]}")
            continue
        exe = cli_runtime_exe()
        if not exe:
            # npm may skip postinstall on a cached package; run it explicitly once.
            inst = prefix / "node_modules" / "@bytedance" / "doubao-cli" / "scripts" / "install.cjs"
            if inst.is_file():
                say("原生运行时缺失，执行 postinstall 安装脚本…")
                try:
                    subprocess.run([node["node"], str(inst)], cwd=str(inst.parent.parent), env=env,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, encoding="utf-8", errors="replace", timeout=timeout_sec, **_popup_kwargs())
                except (OSError, subprocess.SubprocessError):
                    pass
                exe = cli_runtime_exe()
        if exe:
            ver = _run_version([str(exe), "--version"])
            _write_state({"installed_at": _now_iso(), "version": ver, "method": "npm", "registry": reg,
                          "node": node["node"], "node_source": node["source"], "prefix": str(prefix), "path": str(exe)})
            say(f"Doubao CLI 安装完成：{ver or 'ok'}（{exe}）")
            return {"ok": True, "path": str(exe), "version": ver or None, "message": "安装完成"}
        say(f"该源未得到可用的 Doubao CLI：{' | '.join(logs[-2:]) if logs else '未知错误'}")

    return {"ok": False, "path": None, "version": None,
            "message": "自动安装失败：" + (" | ".join(logs[-3:]) if logs else "所有 npm 源均不可用")}


def read_state() -> dict[str, Any]:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}