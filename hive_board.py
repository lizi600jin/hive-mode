#!/usr/bin/env python3
"""v2 Shared append-only board, model tier presets, dynamic spawn queue, and boundary checks."""
from __future__ import annotations
import errno, stat, math, fnmatch, json, os, subprocess, tempfile, threading, shutil, time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

if os.name == "nt":
    import msvcrt
else:
    import fcntl

SKILL_DIR = Path(__file__).resolve().parent

# Verified Dec 2026 Doubao Work model presets (cost-optimized & benchmark-ranked)
MODEL_PRESETS: dict[str, dict[str, Any]] = {
    "balanced": {
        "worker_model": "person-deepseek-v4-1-flash-261017",   # 0.01x, 1214版 TB4.1 57-61%
        "worker_effort": "high",
        "verifier_model": "person-deepseek-v4-1-flash-261017", # 0.01x 快速单任务验收
        "verifier_effort": "xhigh",
        "final_verifier_model": "person-kimi-k3-1-pro-261111", # 0.95x TB4.1 #14 / AI IQ 131 / 最低幻觉率
        "final_verifier_effort": "high",
    },
    "eco": {
        "worker_model": "person-deepseek-v4-1-flash-261017",
        "worker_effort": "high",
        "verifier_model": "person-deepseek-v4-1-flash-261017",
        "verifier_effort": "xhigh",
        "final_verifier_model": "person-deepseek-v4-1-flash-261017",
        "final_verifier_effort": "max",
    },
    "max": {
        "worker_model": "person-deepseek-v4-1-flash-261017",   # 0.01x
        "worker_effort": "xhigh",
        "verifier_model": "person-qwen4-max",                  # 0.47x AI IQ Reliability 134 最高
        "verifier_effort": "high",
        "final_verifier_model": "person-kimi-k3-1-pro-261111", # 0.95x 跨模块长上下文终审
        "final_verifier_effort": "max",
    },
}

DEFAULT_PRESET = os.environ.get("HIVE_PRESET", "balanced")

def _env_int(key: str, default: int, minimum: int, maximum: int = 2**31-1) -> int:
    try:
        value = int(os.environ.get(key, default))
        return value if minimum <= value <= maximum else default
    except ValueError:
        return default

DEFAULT_MAX_WORKERS = _env_int("HIVE_MAX_WORKERS", 3, 1, 5)
DEFAULT_MAX_REWORKS = _env_int("HIVE_MAX_REWORKS", 2, 0)
DEFAULT_TIMEOUT_SEC = _env_int("HIVE_TIMEOUT_SEC", 600, 1)
DEFAULT_FINAL_AUDIT_TIMEOUT_SEC = _env_int("HIVE_FINAL_AUDIT_TIMEOUT_SEC", 1200, 1)
DEFAULT_BUDGET_CAP = 0.0
DEFAULT_LANE_COUNT = 2
MODEL_COST_WEIGHT: dict[str, float] = {
    "v4-1-flash": 0.01, "lite-7b": 0.01, "qwen3-8-flash": 0.05,
    "flash": 0.08, "qwen4-max": 0.47, "glm-5-4": 0.80,
    "kimi-k3-1-pro-highspeed": 1.44, "kimi-k3-1-pro": 0.95,
}
def model_multiplier(model_id: str) -> float:
    m = (model_id or "").lower()
    return next((v for k, v in MODEL_COST_WEIGHT.items() if k in m), 0.25)

def estimate_call_quota(model_id: str, elapsed_sec: float = 0.0) -> dict[str, Any]:
    """Return an explainable per-call quota estimate (multiplier × time factor)."""
    elapsed = float(elapsed_sec) if elapsed_sec else 15.0
    w = model_multiplier(model_id)
    factor = max(0.35, min(4.0, elapsed / 30.0))
    return {"credits": round(w * factor * 0.12, 4), "multiplier": w,
            "time_factor": round(factor, 4), "elapsed_sec": elapsed,
            "formula": "模型倍率 × clamp(耗时秒/30, 0.35, 4) × 0.12"}

def estimate_call_cost(model_id: str, elapsed_sec: float = 0.0) -> float:
    return estimate_call_quota(model_id, elapsed_sec)["credits"]

_LOCK = threading.Lock()
_SPAWN_LOCK = threading.Lock()

def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

USER_CONFIG_PATH = Path.home() / ".hive-mode" / "config.json"

MODEL_CATALOG: list[dict[str, Any]] = [
    {"id": "person-deepseek-v4-1-flash-261017", "name": "DeepSeek V4.1 Flash 1214", "mult": "0.01x", "tag": "推荐主力", "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "person-kimi-k3-1-pro-261111", "name": "Kimi K3.1 Pro", "mult": "0.95x", "tag": "推荐终审", "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "person-qwen4-max", "name": "Qwen 4 Max", "mult": "0.47x", "tag": "最高可靠", "efforts": ["low", "high", "xhigh"]},
    {"id": "person-glm-5-4", "name": "GLM 5.4", "mult": "0.80x", "tag": "备选", "efforts": ["low", "high", "max"]},
    {"id": "person-glm-5-3-flash-261111", "name": "GLM 5.3 Flash", "mult": "0.08x", "tag": "低成本", "efforts": ["low", "high", "max"]},
    {"id": "person-qwen3-8-flash", "name": "Qwen 3.8 Flash", "mult": "0.05x", "tag": "低成本", "efforts": ["low", "high", "xhigh"]},
    {"id": "person-minimax-m4", "name": "MiniMax M4", "mult": "待定", "tag": "备选", "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "person-kimi-k3-1-pro-highspeed-261111", "name": "Kimi K3.1 Pro 高速", "mult": "1.44x", "tag": "高速", "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"id": "seed-2-2-preview", "name": "豆包 2.2 Turbo", "mult": "标准", "tag": "备选", "efforts": ["low", "medium", "high"]},
    {"id": "seed-lite-7b", "name": "豆包 2.1 Lite", "mult": "0.01x", "tag": "轻量", "efforts": ["low", "medium", "high"]},
]

def write_json(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
        for attempt in range(6):
            try:
                tmp.replace(path)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 5:
                    raise
                time.sleep(0.03)
    finally:
        tmp.unlink(missing_ok=True)

def read_object(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} 必须是 JSON 对象")
    return data

def load_user_config() -> dict[str, Any]:
    try:
        return read_object(USER_CONFIG_PATH)
    except (OSError, ValueError):
        return {}

def save_user_config(cfg: dict[str, Any]) -> None:
    write_json(USER_CONFIG_PATH, cfg)

def validate_budget(value: Any) -> float:
    if (type(value) not in (int, float) or not 0 <= value <= 10000
            or not math.isfinite(value) or round(value, 4) != value):
        raise ValueError("预算上限必须为 0 到 10000 的有限数字，最多四位小数，0 表示不限")
    return float(value)

def validate_charge(value: Any) -> float:
    if (type(value) not in (int, float) or not 0 <= value <= 1_000_000_000
            or not math.isfinite(value) or round(value, 4) != value):
        raise ValueError("实扣积分必须为非负数字，最多四位小数，上限为 10 亿")
    return float(value)


def refresh_billing(state: dict[str, Any]) -> None:
    """Rebuild confirmed totals from bills only. Older credits_used was an estimate."""
    entries = state.setdefault("billing_entries", [])
    tasks = state.get("tasks", {})
    for key in list(state):
        if key.startswith(("free_quota", "quota_low_", "quota_exhausted_")) or key == "paid_credits_used":
            del state[key]
    state.update(credits_used=0.0, credits_by_model={}, billed_calls=0)
    for task in tasks.values():
        task.update(credits_used=0.0, billed_calls=0, pending_calls=0)
    guard = state.get("est_cost", 0.0)
    for entry in entries:
        task = tasks.get(entry.get("task_id"))
        amount = entry["charged"]
        if amount is None:
            if task is not None:
                task["pending_calls"] += 1
            continue
        state["billed_calls"] += 1
        state["credits_used"] = round(state["credits_used"] + amount, 4)
        model = entry["model"]
        totals = state["credits_by_model"]
        totals[model] = round(totals.get(model, 0.0) + amount, 4)
        if task is not None:
            task["credits_used"] = round(task["credits_used"] + amount, 4)
            task["billed_calls"] += 1
        guard += amount - entry["estimate"]
    state["budget_used"] = max(0.0, round(guard, 4))


def effective_config(project_dir: Path, plan: dict[str, Any], preset: str | None = None) -> dict[str, Any]:
    user = load_user_config()
    local = read_object(hive_paths(project_dir)["config"])
    defaults = local or user
    name = preset or plan.get("preset") or defaults.get("preset") or DEFAULT_PRESET
    if not isinstance(name, str) or name not in (*MODEL_PRESETS, "custom"):
        name = "balanced"
    cfg = dict(MODEL_PRESETS.get(name, MODEL_PRESETS["balanced"]))
    if not defaults and not preset and not plan.get("preset"):
        for key in cfg:
            env_key = "HIVE_EFFORT" if key == "worker_effort" else "HIVE_" + key.upper()
            cfg[key] = os.environ.get(env_key) or cfg[key]
    if not preset:
        if not plan.get("preset") or name == "custom":
            for k in cfg:
                if isinstance(defaults.get(k), str) and defaults[k]:
                    cfg[k] = defaults[k]
        for k in cfg:
            if plan.get(k):
                cfg[k] = plan[k]
        if plan.get("effort") and not plan.get("worker_effort"):
            cfg["worker_effort"] = plan["effort"]
    pool = plan.get("max_workers", defaults.get("max_workers", DEFAULT_MAX_WORKERS))
    cfg["max_workers"] = pool if type(pool) is int and 1 <= pool <= 5 else DEFAULT_MAX_WORKERS
    if name in MODEL_PRESETS and any(cfg[k] != v for k, v in MODEL_PRESETS[name].items()):
        name = "custom"
    cfg["budget_cap"] = validate_budget(plan.get("budget_cap", defaults.get("budget_cap", DEFAULT_BUDGET_CAP)))
    ft_raw = plan.get("final_audit_timeout_sec", defaults.get("final_audit_timeout_sec", DEFAULT_FINAL_AUDIT_TIMEOUT_SEC))
    try:
        ft_val = DEFAULT_FINAL_AUDIT_TIMEOUT_SEC if type(ft_raw) is bool else int(ft_raw)
    except (TypeError, ValueError):
        ft_val = DEFAULT_FINAL_AUDIT_TIMEOUT_SEC
    cfg["final_audit_timeout_sec"] = ft_val if ft_val >= 1 else DEFAULT_FINAL_AUDIT_TIMEOUT_SEC
    cfg["light_steps"] = plan.get("light_steps", defaults.get("light_steps", False))
    if type(cfg["light_steps"]) is not bool:
        raise ValueError("轻量分步开关必须为布尔值")
    cv_raw = plan.get("cross_verify")
    if not isinstance(cv_raw, bool):
        cv_raw = defaults.get("cross_verify")
    if not isinstance(cv_raw, bool):
        env_cv = os.environ.get("HIVE_CROSS_VERIFY", "").strip().lower()
        cv_raw = env_cv in ("1", "true", "yes", "on")
    cfg["cross_verify"] = bool(cv_raw)
    # Keep unconfirmed plans editable in the dashboard, but never dispatch them.
    source = plan if type(plan.get("cross_verify")) is bool else defaults
    cfg["cross_verify_ack"] = cfg["cross_verify"] and plan.get("cross_verify_ack", source.get("cross_verify_ack")) is True
    lc_raw = plan.get("lane_count", defaults.get("lane_count", DEFAULT_LANE_COUNT))
    cfg["lane_count"] = (lc_raw if type(lc_raw) is int and 2 <= lc_raw <= 4 else DEFAULT_LANE_COUNT) if cfg["cross_verify"] else 1
    cfg["preset"] = name
    return cfg

def checked_file(path: Path) -> Path:
    """Do not overwrite linked files, devices or pipes in a shared project."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink > 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f"{path.name} 必须是未链接的普通文件")
    return path


def hive_paths(project_dir: Path) -> dict[str, Path]:
    base = project_dir / ".hive"
    if base.is_symlink() or base.resolve() != project_dir.resolve() / ".hive":
        raise ValueError("项目 .hive 必须是本地普通目录，不能使用符号链接或联接")
    for folder in (base / "logs", base / "worktrees"):
        if folder.is_symlink() or (os.name == "nt" and folder.resolve() != base.resolve() / folder.name):
            raise ValueError(f"{folder.name} 不能使用符号链接或联接")
    return {
        "base": base, "config": base / "config.json", "board": base / "board.jsonl", "state": base / "state.json",
        "plan": base / "plan.json", "spawns": base / "spawns.jsonl",
        "worktrees": base / "worktrees", "logs": base / "logs", "dashboard": base / "dashboard.html", "server": base / "server.json",
        "control": base / "control.json", "merge_lock": base / "merge.lock",
    }

def is_git_repo(repo_dir: Path) -> bool:
    if not shutil.which("git"): return False
    r = subprocess.run(["git", "-C", str(repo_dir), "rev-parse", "--is-inside-work-tree"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    return r.returncode == 0 and r.stdout.strip() == "true"

def ensure_git_exclude(repo_dir: Path) -> None:
    if not is_git_repo(repo_dir): return
    r = subprocess.run(["git", "-C", str(repo_dir), "rev-parse", "--git-path", "info/exclude"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0: return
    p = Path(r.stdout.strip())
    if not p.is_absolute(): p = repo_dir / p
    p.parent.mkdir(parents=True, exist_ok=True)
    text = p.read_text(encoding="utf-8") if p.exists() else ""
    if ".hive/" not in text.splitlines():
        with p.open("a", encoding="utf-8") as f:
            if text and not text.endswith("\n"): f.write("\n")
            f.write(".hive/\n")

@contextmanager
def _file_lock(f: Any, timeout: float = 15.0) -> Iterator[None]:
    if os.name == "nt":
        # Windows permits locking a byte beyond EOF. Keep it outside the JSON data.
        deadline, delay = time.monotonic() + timeout, 0.02
        while True:
            f.seek(0x7fffffff)
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1); break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK): raise
                if time.monotonic() >= deadline: raise TimeoutError("lock timeout") from exc
                time.sleep(delay); delay = min(0.2, delay * 1.5)
        try: yield
        finally:
            try: f.seek(0x7fffffff); msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError: pass
    else:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | (fcntl.LOCK_NB if timeout == 0 else 0))
        except BlockingIOError as exc:
            raise TimeoutError("项目正在执行其他操作") from exc
        try: yield
        finally: fcntl.flock(f.fileno(), fcntl.LOCK_UN)

@contextmanager
def project_lock(project_dir: Path) -> Iterator[None]:
    """Serialize run, merge, cleanup and post-run wakes across CLI and HTTP processes."""
    path = hive_paths(project_dir)["merge_lock"]
    path.parent.mkdir(parents=True, exist_ok=True)
    with checked_file(path).open("a+", encoding="utf-8") as f, _file_lock(f, timeout=0):
        yield


def safe_worktree(project_dir: Path, task: dict[str, Any]) -> Path | None:
    root = hive_paths(project_dir)["worktrees"]
    branch, value = task.get("branch"), task.get("worktree")
    if not isinstance(branch, str) or not branch.startswith("hive/") or not isinstance(value, str) or not value:
        return None
    wt = Path(value)
    if (wt.parent != root or wt.name in ("", ".", "..") or branch != "hive/" + wt.name
            or wt.is_symlink() or root.is_symlink() or root.parent.is_symlink()
            or wt.resolve().parent != root.resolve()):
        return None
    return wt


def append_board(project_dir: Path, sender: str, event_type: str, message: str,
                 mentions: list[str] | None = None, task_id: str | None = None, meta: dict[str, Any] | None = None) -> dict[str, Any]:
    paths = hive_paths(project_dir)
    paths["base"].mkdir(parents=True, exist_ok=True)
    rec = {"ts": now_iso(), "seq": 0, "from": sender, "to": mentions or ["@all"],
           "type": event_type, "task_id": task_id, "message": message, "meta": meta or {}}
    with _LOCK:
        with checked_file(paths["board"]).open("a+", encoding="utf-8") as f:
            with _file_lock(f):
                f.seek(0)
                rec["seq"] = sum(1 for ln in f if ln.strip()) + 1
                f.seek(0, os.SEEK_END)
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                f.flush()
    return rec

def read_board(project_dir: Path, limit: int | None = None) -> list[dict[str, Any]]:
    p = hive_paths(project_dir)["board"]
    if not p.exists(): return []
    out = []
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.strip():
            try: out.append(json.loads(line))
            except json.JSONDecodeError: pass
    return out[-limit:] if limit and limit > 0 else out

def enqueue_spawn(project_dir: Path, task_obj: dict[str, Any]) -> None:
    p = hive_paths(project_dir)["spawns"]
    p.parent.mkdir(parents=True, exist_ok=True)
    with _SPAWN_LOCK, checked_file(p).open("a+", encoding="utf-8") as f, _file_lock(f):
        f.seek(0, os.SEEK_END)
        f.write(json.dumps(task_obj, ensure_ascii=False) + "\n")
        f.flush()


@contextmanager
def pending_spawns(project_dir: Path) -> Iterator[list[dict[str, Any]]]:
    """Acknowledge the batch only after its consumer has persisted the tasks."""
    p = hive_paths(project_dir)["spawns"]
    if not p.exists():
        yield []
        return
    with _SPAWN_LOCK, checked_file(p).open("r+", encoding="utf-8") as f, _file_lock(f):
        f.seek(0)  # Windows file locking moves the cursor beyond EOF.
        items = [json.loads(line) for line in f if line.strip()]
        yield items
        if items:
            f.seek(0)
            f.truncate()


def drain_spawns(project_dir: Path) -> list[dict[str, Any]]:
    with pending_spawns(project_dir) as items:
        return items


def save_state(project_dir: Path, state: dict[str, Any]) -> None:
    paths = hive_paths(project_dir)
    paths["base"].mkdir(parents=True, exist_ok=True)
    state["updated_at"] = now_iso()
    with _LOCK:
        write_json(paths["state"], state)

def load_state(project_dir: Path) -> dict[str, Any]:
    return read_object(hive_paths(project_dir)["state"])

def build_board_context(project_dir: Path, worker_name: str, limit: int = 30) -> str:
    entries = read_board(project_dir, limit=limit)
    if not entries: return "(Board is empty.)"
    lines = []
    for e in entries:
        to_list = e.get("to", [])
        tag = " [TO YOU]" if (worker_name in to_list or "@all" in to_list) else ""
        lines.append(f"#{e.get('seq')} [{e.get('ts')}] {e.get('from')} -> {','.join(to_list)} ({e.get('type')}){tag}: {e.get('message')}")
    return "\n".join(lines)

def check_path_violations(changed_files: list[str], owned: list[str], forbidden: list[str]) -> list[str]:
    def matches(path: str, pattern: str) -> bool:
        pattern = os.path.normcase(pattern).replace("\\", "/")
        path = os.path.normcase(path).replace("\\", "/")
        return fnmatch.fnmatchcase(path, pattern) or path.startswith(pattern.rstrip("/") + "/") or path == pattern.rstrip("/")

    bad = []
    for f in changed_files:
        if f.startswith(".hive/"): continue
        for pat in forbidden:
            if matches(f, pat):
                bad.append(f"修改了禁止路径 {f}（规则 {pat}）")
        if owned and not any(matches(f, p) for p in owned):
            bad.append(f"修改超出分工范围的文件 {f}（允许 {owned}）")
    return bad


def load_control(project_dir: Path) -> dict[str, Any]:
    data = read_object(hive_paths(project_dir)["control"])
    paused = data.get("paused_workers")
    return {"paused_workers": [str(x) for x in paused]} if isinstance(paused, list) else {"paused_workers": []}

def set_worker_paused(project_dir: Path, worker: str, paused: bool) -> dict[str, Any]:
    w = worker if worker.startswith("@") else f"@{worker}"
    path = hive_paths(project_dir)["control"].with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK, checked_file(path).open("a+", encoding="utf-8") as f, _file_lock(f):
        cur = set(load_control(project_dir)["paused_workers"])
        cur.add(w) if paused else cur.discard(w)
        out = {"paused_workers": sorted(cur)}
        write_json(hive_paths(project_dir)["control"], out)
        return out
