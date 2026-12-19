#!/usr/bin/env python3
from __future__ import annotations
import json, os, shutil, subprocess, time, tempfile, threading
from pathlib import Path
from typing import Any
from hive_board import DEFAULT_TIMEOUT_SEC, checked_file, estimate_call_cost, model_multiplier
from hive_desktop import cli_runtime_exe, minimal_env


class DoubaoBinEnvError(ValueError):
    """An explicitly configured CLI path (HIVE_DOUBAO_BIN / DOUBAO_BIN / DOUBAO_EXE) is invalid.

    Distinct from FileNotFoundError ("no CLI detected"): callers must report it
    directly and must NOT trigger an automatic npm install.
    """


def find_doubao_bin() -> str:
    def usable(path: Path) -> bool:
        return path.is_file() and (os.name == "nt" or os.access(path, os.X_OK))

    for key in ("HIVE_DOUBAO_BIN", "DOUBAO_BIN", "DOUBAO_EXE"):
        value = os.environ.get(key, "").strip().strip('"')
        if value:
            path = Path(os.path.expandvars(value)).expanduser().absolute()
            if usable(path):
                return str(path)
            raise DoubaoBinEnvError(
                f"环境变量 {key} 指向的路径不可执行：{path}（请修正该变量，或清空它后改用自动检测/`hive doctor --fix`）"
            )

    candidates: list[Path] = []
    # 1) Native runtime laid down by the official npm installer (also auto-provisioned
    #    by `hive doctor --fix` through the Doubao desktop's bundled Node.js).
    native = cli_runtime_exe()
    if native:
        candidates.append(native)
    # 2) Global npm shims / PATH.
    if os.name == "nt":
        candidates.extend(Path(p) for n in ("doubao.exe", "doubao.cmd", "doubao.bat")
                          if (p := shutil.which(n)))
        for key in ("LOCALAPPDATA", "APPDATA"):
            if os.environ.get(key):
                root = Path(os.environ[key])
                candidates.append(root / "doubao_cli/app/current/doubao.exe")
        if os.environ.get("APPDATA"):
            candidates.append(Path(os.environ["APPDATA"]) / "npm/doubao.cmd")
    else:
        found = shutil.which("doubao")
        if found:
            candidates.append(Path(found))
        home = Path.home()
        # 3) Legacy locations.
        candidates.extend([home / ".local/bin/doubao", home / ".npm-global/bin/doubao",
                           Path("/opt/homebrew/bin/doubao"), Path("/usr/local/bin/doubao")])
        nvm = Path(os.environ.get("NVM_DIR") or home / ".nvm") / "versions/node"
        candidates.extend(sorted(nvm.glob("*/bin/doubao"), reverse=True))
    for path in candidates:
        if usable(path):
            return str(path.absolute())
    raise FileNotFoundError(
        "未检测到 Doubao CLI。豆包桌面版内可运行 `hive doctor --fix` 自动安装（复用桌面版自带 Node.js 安装官方 "
        "@bytedance/doubao-cli），再用 `hive login` 扫码登录；也可手动执行 `npm install -g @bytedance/doubao-cli@2.41.1`，"
        "或设置 HIVE_DOUBAO_BIN（兼容 DOUBAO_BIN / DOUBAO_EXE）指向 CLI 可执行文件。"
    )

def _command(binary: str, args: list[str]) -> tuple[list[str] | str, dict[str, str]]:
    env = minimal_env(binary)
    if os.name == "nt" and Path(binary).suffix.lower() in (".cmd", ".bat"):
        # Pass each argument as a quoted variable, with delayed expansion disabled.
        refs = []
        for i, value in enumerate([binary, *args]):
            if any(c in value for c in '"\r\n'):
                raise ValueError("批处理启动参数不能包含双引号或换行")
            env[f"HIVE_ARG_{i}"] = value
            refs.append(f'"%HIVE_ARG_{i}%"')
        shell = os.environ.get("COMSPEC", "cmd.exe")
        return f'"{shell}" /d /v:off /s /c "{" ".join(refs)}"', env
    return [binary, *args], env

def parse_doubao_json(raw_stdout: str) -> dict[str, Any]:
    try:
        obj = json.loads(raw_stdout.lstrip("\ufeff"))
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    parsed, fallback = None, None
    for line in reversed(raw_stdout.splitlines()):
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            if obj.get("type") == "result":
                parsed = obj
                break
            if fallback is None:
                fallback = obj
    return parsed or fallback or {"type": "raw", "is_error": False, "result": raw_stdout.strip()}

def extract_reply_and_session(parsed: dict[str, Any]) -> tuple[str, str | None, bool]:
    is_err = bool(parsed.get("is_error", False))
    sid = parsed.get("session_id") or parsed.get("sessionId")
    if not sid and isinstance(parsed.get("meta"), dict):
        sid = parsed["meta"].get("session_id")
    res = parsed.get("result")
    if isinstance(res, dict):
        sid = sid or res.get("session_id") or res.get("sessionId")
        text = res.get("text") or res.get("response") or res.get("content") or res.get("message") or json.dumps(res, ensure_ascii=False)
    elif isinstance(res, str):
        text = res
    else:
        text = json.dumps(parsed, ensure_ascii=False)
    return str(text).strip(), sid, is_err

def call_doubao(work_dir: Path, prompt: str, model: str, effort: str,
                permission_mode: str = "always_allow", resume_session: str | None = None,
                timeout_sec: int = DEFAULT_TIMEOUT_SEC, log_file: Path | None = None) -> dict[str, Any]:
    args = ["-C", str(work_dir), "--model", model, "--effort", effort,
            "--permission-mode", permission_mode, "--output-format", "json"]
    if resume_session:
        args.extend(["--resume", resume_session])
    # CLI stdin mode avoids Windows command length limits and shell expansion.
    args.extend(["-p", "-"])
    start = time.time()
    out_chunks: list[str] = []
    err_chunks: list[str] = []
    lf = None
    try:
        cmd, env = _command(find_doubao_bin(), args)
        if log_file:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            lf = checked_file(log_file).open("w", encoding="utf-8", buffering=1)
            lf.write(f"[开始] 模型={model} 推理强度={effort} 工作目录={work_dir}\n")
        pkw: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
                               "text": True, "encoding": "utf-8", "errors": "replace", "env": env}
        if os.name == "nt":
            pkw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        else:
            pkw["start_new_session"] = True
        with tempfile.TemporaryFile() as source:
            source.write(prompt.encode("utf-8"))
            source.seek(0)
            pkw["stdin"] = source
            proc = subprocess.Popen(cmd, **pkw)
        def _pump(stream, buf, tag):
            for ln in stream:
                buf.append(ln)
                if lf:
                    try: lf.write(f"{tag}{ln}")
                    except Exception: pass
        t1 = threading.Thread(target=_pump, args=(proc.stdout, out_chunks, ""), daemon=True)
        t2 = threading.Thread(target=_pump, args=(proc.stderr, err_chunks, "[错误] "), daemon=True)
        t1.start(); t2.start()
        try:
            proc.wait(timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            try:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                else:
                    import signal as _sig
                    os.killpg(os.getpgid(proc.pid), _sig.SIGKILL)
            except Exception:
                proc.kill()
            t1.join(1); t2.join(1)
            proc.wait(timeout=3)
            raise
        t1.join(2); t2.join(2)
        elapsed = round(time.time() - start, 2)
        stdout_s, stderr_s = "".join(out_chunks), "".join(err_chunks)
        if lf:
            lf.write(f"\n[结束] 退出码={proc.returncode} 耗时={elapsed}秒\n")
        parsed = parse_doubao_json(stdout_s)
        reply, sid, is_err = extract_reply_and_session(parsed)
        if not reply:
            is_err = True
            reply = stderr_s.strip() or "豆包命令行未返回内容，请检查登录状态和版本。"
        return {"ok": (proc.returncode == 0 and not is_err), "returncode": proc.returncode, "elapsed": elapsed,
                "reply": reply, "session_id": sid, "stderr": stderr_s.strip()}
    except (ValueError, OSError) as exc:
        return {"ok": False, "returncode": -1, "elapsed": round(time.time() - start, 2),
                "reply": str(exc), "session_id": resume_session, "stderr": str(exc)}
    except subprocess.TimeoutExpired:
        return {"ok": False, "returncode": -1, "elapsed": round(time.time() - start, 2),
                "reply": f"调用超时（{timeout_sec} 秒）", "session_id": resume_session, "stderr": "TimeoutExpired"}

    finally:
        if lf: lf.close()

def create_worktree(repo_dir: Path, wt_path: Path, branch: str) -> tuple[bool, str]:
    # Never discard a retained branch or an existing worktree on a fresh run.
    if wt_path.exists() or wt_path.is_symlink():
        return False, "工作树已存在，请先确认并处理原有改动"
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(["git", "-C", str(repo_dir), "worktree", "add", "-b", branch, str(wt_path)],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    return r.returncode == 0, (r.stderr or r.stdout).strip()

def get_changed_files(wt_path: Path) -> list[str]:
    r = subprocess.run(["git", "-C", str(wt_path), "status", "--porcelain", "-z", "-uall"],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
    entries = iter(r.stdout.decode("utf-8", errors="replace").split("\0"))
    out = []
    for entry in entries:
        if not entry:
            continue
        out.append(entry[3:])
        if "R" in entry[:2] or "C" in entry[:2]:
            out.append(next(entries))
    return out

def get_diff_preview(wt_path: Path, max_chars: int = 10000) -> str:
    diff = subprocess.run(["git", "-C", str(wt_path), "diff", "HEAD"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace").stdout
    untracked = subprocess.run(["git", "-C", str(wt_path), "ls-files", "-z", "--others", "--exclude-standard"],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace").stdout.rstrip("\0").split("\0")
    if untracked != [""]:
        diff += "\n--- NEW FILES ---\n"
        for uf in untracked[:15]:
            p = wt_path / uf
            if not p.is_symlink() and p.is_file() and p.stat().st_size < 30000:
                diff += f"\n+++ {uf} +++\n" + p.read_text(encoding="utf-8", errors="replace")[:2500]
            else:
                diff += f"\n+++ {uf} (binary/large) +++\n"
    return diff[:max_chars] + ("\n...[truncated]" if len(diff) > max_chars else "")

def commit_worktree(wt_path: Path, msg: str) -> tuple[bool, str]:
    added = subprocess.run(["git", "-C", str(wt_path), "add", "-A"], capture_output=True, encoding="utf-8", errors="replace")
    if added.returncode:
        return False, added.stderr.strip()
    st = subprocess.run(["git", "-C", str(wt_path), "status", "--porcelain"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    if st.returncode:
        return False, st.stderr.strip()
    if not st.stdout.strip():
        return True, "no-changes"
    r = subprocess.run(["git", "-C", str(wt_path), "commit", "-m", msg], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    return r.returncode == 0, (r.stdout + "\n" + r.stderr).strip()

_MODEL_CACHE: tuple[float, list[dict[str, Any]]] | None = None

_MODEL_LOCK = threading.Lock()

def list_available_models(catalog: list[dict[str, Any]]) -> list[dict[str, Any]]:
    global _MODEL_CACHE
    with _MODEL_LOCK:
        if _MODEL_CACHE and time.monotonic() < _MODEL_CACHE[0]:
            return _MODEL_CACHE[1]
        by_id = {m["id"]: m for m in catalog}
        found = {}
        try:
            cmd, env = _command(find_doubao_bin(), ["model", "list", "--output-format", "json"])
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, check=True,
                               encoding="utf-8", errors="replace", timeout=5, env=env)
            parsed = parse_doubao_json(r.stdout)
            result = parsed.get("result", parsed)
            models = result.get("models") if isinstance(result, dict) else result
            for m in models if isinstance(models, list) else []:
                mid = m.get("id") if isinstance(m, dict) else None
                if not isinstance(mid, str) or not mid or mid in found:
                    continue
                item = dict(by_id.get(mid, {"id": mid, "name": m.get("name") or mid,
                                            "mult": "", "tag": "本机可用"}))
                levels = m.get("efforts", item.get("efforts", []))
                if not isinstance(levels, list):
                    levels = []
                item["efforts"] = list(dict.fromkeys(x for x in levels if isinstance(x, str) and x.strip()))
                found[mid] = item
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        out = list(found.values()) or [dict(m, fallback=True) for m in catalog]
        for item in out:
            mid = item.get("id", "")
            item["mult_num"] = model_multiplier(mid)
            item["est_credits"] = estimate_call_cost(mid, 30.0)
            item["est_credits_typical"] = estimate_call_cost(mid, 120.0)
        _MODEL_CACHE = (time.monotonic() + (300 if found else 15), out)
        return out
