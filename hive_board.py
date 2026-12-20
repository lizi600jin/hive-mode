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
DEFAULT_MAX_WAKE_PER_MEMBER = _env_int("HIVE_MAX_WAKE_PER_MEMBER", 2, 0, 10)
DEFAULT_MAX_DYNAMIC_SPAWNS = _env_int("HIVE_MAX_DYNAMIC_SPAWNS", 8, 1, 30)

COLONY_KINDS: dict[str, str] = {
    "core": "统筹中枢",
    "scout": "侦察巢",
    "build": "工蜂巢",
    "guard": "守卫巢",
    "audit": "酿蜜巢",
}

def infer_colony(task: dict[str, Any]) -> dict[str, str]:
    """Classify a task into a functional beehive colony chamber without LLM calls."""
    explicit_kind = str(task.get("division") or task.get("colony_kind") or "").strip().lower()
    explicit_name = str(task.get("colony") or "").strip()
    title = str(task.get("title") or "").lower()
    inst = str(task.get("instructions") or "").lower()
    owned = [str(p).replace("\\", "/").lower() for p in (task.get("owned_paths") or [])]
    blob = " ".join([explicit_name.lower(), title, inst[:180], *owned])

    def guess_kind() -> str:
        if explicit_kind in ("scout", "build", "guard", "audit"):
            return explicit_kind
        if any(k in blob for k in ("tests/", "test_", ".test.", ".spec.", "pytest", "unittest", "回归测试", "单测", "测试", "验收", "审查", "巡检", "安全检查", "守卫")):
            return "guard"
        if any(k in blob for k in ("调研", "探查", "梳理", "盘点", "侦察", "research", "survey", "explore", "inventory", "read-only", "只读")):
            return "scout"
        if any(k in blob for k in ("readme", "changelog", "docs/", ".md", "文档", "发布", "战报", "汇总", "终审", "酿蜜", "总装")):
            return "audit"
        return "build"

    kind = guess_kind()
    if explicit_name:
        return {"colony": explicit_name[:28], "colony_kind": kind}
    if kind == "guard":
        return {"colony": "守卫巢 · 测试", "colony_kind": "guard"}
    if kind == "audit":
        return {"colony": "酿蜜巢 · 文档", "colony_kind": "audit"}
    if kind == "scout":
        return {"colony": "侦察巢 · 调研", "colony_kind": "scout"}
    if any(k in blob for k in ("dashboard", "frontend", "styles", ".html", ".css", ".vue", ".tsx", ".jsx", "界面", "看板", "前端", "ui", "样式", "拓扑")):
        return {"colony": "工蜂巢 · 界面", "colony_kind": "build"}
    return {"colony": "工蜂巢 · 核心", "colony_kind": "build"}

def build_colonies(tasks: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Group tasks into ordered colony chambers for display and diagnostics."""
    order = {"scout": 0, "build": 1, "guard": 2, "audit": 3}
    groups: dict[str, dict[str, Any]] = {}
    for tid, t in tasks.items():
        info = infer_colony(t)
        name = str(t.get("colony") or info["colony"])
        kind = str(t.get("colony_kind") or info["colony_kind"])
        if kind not in order:
            kind = info["colony_kind"]
        g = groups.setdefault(name, {"name": name, "kind": kind, "tasks": []})
        g["tasks"].append(tid)
    return dict(sorted(groups.items(), key=lambda kv: (order.get(kv[1]["kind"], 9), kv[0])))

def _norm_path_prefix(pattern: str) -> tuple[str, str]:
    p = os.path.normcase(str(pattern or "").strip().replace("\\", "/")).lstrip("./").rstrip("/")
    if not p or p == ".":
        return "", ""
    wild = min((p.find(ch) for ch in "*?[" if ch in p), default=-1)
    if wild == -1:
        return p, ""
    head = p[:wild].rstrip("/")
    tail = p[wild:]
    return head, tail

def _paths_overlap(a: str, b: str) -> bool:
    ha, ta = _norm_path_prefix(a)
    hb, tb = _norm_path_prefix(b)
    if not ha or not hb:
        return True
    if ha == hb:
        if ta and tb and ta.startswith("*.") and tb.startswith("*.") and ta != tb:
            return False
        return True
    if ta and hb.startswith(ha + "/"):
        return True
    if tb and ha.startswith(hb + "/"):
        return True
    if not ta and not tb and (ha.startswith(hb + "/") or hb.startswith(ha + "/")):
        return True
    return False

def analyze_plan(tasks: dict[str, Any] | list[dict[str, Any]], max_workers: int = 3,
                 cross_verify: bool = False, light_steps: bool = False) -> dict[str, Any]:
    """Zero-token pre-flight lint against over-stacking, path collisions, and missing gates."""
    items = list(tasks.values()) if isinstance(tasks, dict) else list(tasks)
    tmap = {str(t.get("id") or f"T{i+1}"): t for i, t in enumerate(items) if isinstance(t, dict)}
    n = len(tmap)
    pool = max(1, min(5, int(max_workers or 3)))
    warnings: list[dict[str, Any]] = []
    penalty = 0

    def add_warn(code: str, severity: str, message: str, task_ids: list[str], cost: int) -> None:
        nonlocal penalty
        warnings.append({"code": code, "severity": severity, "message": message, "tasks": task_ids})
        penalty += cost

    # Build transitive dependency map so sequential tasks sharing a file are not flagged.
    deps_map: dict[str, set[str]] = {
        tid: {str(d) for d in (t.get("depends_on") or []) if str(d) in tmap}
        for tid, t in tmap.items()
    }
    ancestors: dict[str, set[str]] = {}
    def get_anc(tid: str, visiting: set[str]) -> set[str]:
        if tid in ancestors:
            return ancestors[tid]
        if tid in visiting:
            return set()
        visiting.add(tid)
        out = set(deps_map[tid])
        for d in deps_map[tid]:
            out |= get_anc(d, visiting)
        visiting.discard(tid)
        ancestors[tid] = out
        return out
    for tid in tmap:
        get_anc(tid, set())

    # DAG level widths & longest chain (handles cycles safely).
    depth: dict[str, int] = {}
    def get_depth(tid: str, visiting: set[str]) -> int:
        if tid in depth:
            return depth[tid]
        if tid in visiting:
            return 0
        visiting.add(tid)
        d = 0 if not deps_map[tid] else 1 + max(get_depth(x, visiting) for x in deps_map[tid])
        visiting.discard(tid)
        depth[tid] = d
        return d
    level_counts: dict[int, int] = {}
    for tid in tmap:
        d = get_depth(tid, set())
        level_counts[d] = level_counts.get(d, 0) + 1
    max_parallel = max(level_counts.values(), default=0)
    longest_chain = (max(depth.values(), default=-1) + 1) if tmap else 0

    colonies = build_colonies(tmap)
    colony_counts = {name: len(info["tasks"]) for name, info in colonies.items()}

    # 1) Parallel owned_paths overlap check (catches "stepping on toes" before dispatch).
    ids = list(tmap.keys())
    overlap_pairs: list[tuple[str, str, str, str]] = []
    for i in range(len(ids)):
        a_id, ta = ids[i], tmap[ids[i]]
        pa = [str(x) for x in (ta.get("owned_paths") or []) if str(x).strip()]
        if not pa:
            continue
        for j in range(i + 1, len(ids)):
            b_id, tb = ids[j], tmap[ids[j]]
            if b_id in ancestors[a_id] or a_id in ancestors[b_id]:
                continue
            pb = [str(x) for x in (tb.get("owned_paths") or []) if str(x).strip()]
            if not pb:
                continue
            hit = next(((x, y) for x in pa for y in pb if _paths_overlap(x, y)), None)
            if hit:
                overlap_pairs.append((a_id, b_id, hit[0], hit[1]))
    for a_id, b_id, pa, pb in overlap_pairs[:6]:
        add_warn("overlap", "high",
                 f"并行任务 {a_id} 与 {b_id} 的目录边界重叠（{pa} ↔ {pb}），请补充 depends_on 或拆分文件避免冲突。",
                 [a_id, b_id], 22)

    # 2) Anti-inflation / Brooks's Law checks.
    if n == 1 and (cross_verify or pool > 1):
        add_warn("solo_fastpath", "low",
                 "仅 1 个子任务，建议走单蜂快轨（并发 1、关闭交叉核验），避免额外协调与复审开销。",
                 ids, 8)
    if n > max(12, pool * 4):
        add_warn("over_stack", "high",
                 f"共拆出 {n} 个任务（远超并发池 {pool}），容易引入过多上下文与验收成本；建议合并同类小任务至 4–8 项。",
                 [], 38)
    elif len(colonies) > 4:
        add_warn("too_many_colonies", "medium",
                 f"当前分出 {len(colonies)} 个功能巢穴，建议收敛到 2–4 个巢穴（侦察/工蜂/守卫/酿蜜），降低沟通税。",
                 [], 12)
    if cross_verify and n < 4:
        add_warn("cross_verify_heavy", "medium",
                 f"仅 {n} 个任务却开启多线交叉核验，会额外增加多轮 LLM 复审调用；低风险任务可关闭以提速省分。",
                 ids, 10)
    if n >= 3 and longest_chain == n:
        add_warn("serial_chain", "medium",
                 f"全部 {n} 个任务形成串行依赖链，叠加并发工蜂无法提速；可拆出独立边界或直接单蜂顺序推进。",
                 ids, 12)

    # 3) Missing path boundaries on multi-task parallel plans.
    unscoped = [tid for tid, t in tmap.items() if not (t.get("owned_paths") or [])]
    if n >= 2 and max_parallel >= 2 and unscoped:
        add_warn("unscoped", "medium",
                 f"{len(unscoped)} 个并行任务未声明 owned_paths（{', '.join(unscoped[:5])}），易发生逻辑漂移与冲突。",
                 unscoped[:6], min(18, 6 * len(unscoped)))

    # 4) Missing 0-token deterministic verify_cmd on build tasks.
    no_gate = [tid for tid, t in tmap.items()
               if infer_colony(t)["colony_kind"] == "build" and not str(t.get("verify_cmd") or "").strip()]
    if no_gate:
        add_warn("missing_verify_cmd", "low",
                 f"{len(no_gate)} 个工蜂任务缺少 verify_cmd 确定性自检（{', '.join(no_gate[:5])}），先跑本地单测可省去大量 LLM 返工。",
                 no_gate[:6], min(10, 3 * len(no_gate)))

    score = max(0, min(100, 100 - penalty))
    if score >= 85:
        grade, grade_label = "compact", "精简高效"
    elif score >= 65:
        grade, grade_label = "balanced", "均衡可控"
    else:
        grade, grade_label = "bloated", "偏臃肿"
    recommended = 1 if n <= 1 else max(1, min(pool, max_parallel, 4))
    return {
        "score": score,
        "grade": grade,
        "grade_label": grade_label,
        "recommended_workers": recommended,
        "task_count": n,
        "max_parallel": max_parallel,
        "longest_chain": longest_chain,
        "colony_counts": colony_counts,
        "light_steps": bool(light_steps),
        "cross_verify": bool(cross_verify),
        "warnings": warnings,
    }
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

def build_board_context(project_dir: Path, worker_name: str, limit: int = 30, *,
                        task_id: str | None = None, depends_on: list[str] | None = None,
                        colony: str | None = None, max_chars: int | None = None) -> str:
    entries = read_board(project_dir, limit=limit)
    if not entries: return "(Board is empty.)"
    scoped = any(x is not None for x in (task_id, depends_on, colony))
    related_ids = {str(x) for x in ([task_id] if task_id else []) + list(depends_on or []) if x}
    keep_types = {"kickoff", "steer", "config", "alert", "summary", "answer", "question", "verify_fail", "verify_pass", "note"}
    lines: list[str] = []
    for e in entries:
        to_list = e.get("to", [])
        et = str(e.get("type") or "")
        tid = e.get("task_id")
        meta = e.get("meta") if isinstance(e.get("meta"), dict) else {}
        direct = worker_name in to_list
        if scoped:
            same_colony = bool(colony and meta.get("colony") == colony)
            in_scope_task = bool(tid and str(tid) in related_ids)
            is_broadcast = "@all" in to_list and et in ("kickoff", "steer", "config", "alert", "summary", "note")
            if not (direct or in_scope_task or same_colony or is_broadcast):
                continue
            if not direct and not in_scope_task and et not in keep_types:
                continue
        tag = " [TO YOU]" if (direct or "@all" in to_list) else ""
        msg = str(e.get("message") or "")
        if scoped and len(msg) > 420:
            msg = msg[:420] + "…"
        lines.append(f"#{e.get('seq')} [{e.get('ts')}] {e.get('from')} -> {','.join(to_list)} ({et}){tag}: {msg}")
    if not lines:
        return "(No relevant board messages for this colony.)"
    cap = 2400 if (scoped and max_chars is None) else max_chars
    if cap and cap > 0:
        kept: list[str] = []
        total = 0
        for ln in reversed(lines):
            need = len(ln) + (1 if kept else 0)
            if kept and total + need > cap:
                break
            kept.append(ln if len(ln) <= cap else ln[:cap - 1] + "…")
            total += need
        lines = list(reversed(kept))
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
