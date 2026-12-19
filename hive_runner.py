#!/usr/bin/env python3
"""v2 Hive Runner: DAG pool, real @mention wake-up router, dynamic spawn, resume, and tiered GLM-5.4 final audit."""
from __future__ import annotations
import random, re, functools
import concurrent.futures, hashlib, json, subprocess, sys, threading, time
from pathlib import Path
from typing import Any
from hive_board import (
    load_control, project_lock, safe_worktree,
    estimate_call_cost,
    DEFAULT_MAX_REWORKS, DEFAULT_TIMEOUT_SEC, DEFAULT_FINAL_AUDIT_TIMEOUT_SEC,
    append_board, build_board_context, check_path_violations, drain_spawns,
    hive_paths, is_git_repo, load_state, effective_config, now_iso, read_board, save_state,
)
from hive_doubao import call_doubao, commit_worktree, create_worktree, get_changed_files, get_diff_preview

_FATAL_ERR_HINTS = ("未登录", "unauthorized", "http 401", "http 403", "invalid api key", "prompt is too long", "context_length_exceeded", "http 400", "invalid_request", "model not found", "invalid cli", "login_required", "not logged in", "invalid model", "未检测到 doubao cli")
_TRANSIENT_ERR_HINTS = ("调用超时", "rate limit", "resource_exhausted", "too many requests", "timeout", "timed out", "bad record mac", "connection reset", "overloaded")

def classify_call_error(reply: str, stderr: str = "") -> str:
    blob = f"{reply}\n{stderr}".lower()
    if any(k in blob for k in _FATAL_ERR_HINTS): return "fatal"
    if re.search(r"\b(?:429|50[234])\b", blob) or any(k in blob for k in _TRANSIENT_ERR_HINTS): return "transient"
    return "execution"

def _backoff_seconds(attempt: int) -> float:
    return min(16.0, round(2.0 * (2 ** min(4, max(0, attempt))) + random.uniform(0.1, 0.75), 2))

def _record_cost(state: dict[str, Any], lock: threading.Lock, model_id: str, elapsed_sec: float, task: dict[str, Any] | None = None) -> float:
    delta = estimate_call_cost(model_id, elapsed_sec)
    with lock:
        state["est_cost"] = round(float(state.get("est_cost", 0.0)) + delta, 4)
        state["total_calls"] = int(state.get("total_calls", 0)) + 1
        if task is not None:
            task["est_cost"] = round(float(task.get("est_cost", 0.0)) + delta, 4)
    return delta

def _budget_exceeded(state: dict[str, Any]) -> bool:
    cap = float(state.get("budget_cap", 0.0) or 0.0)
    return cap > 0.0 and float(state.get("est_cost", 0.0) or 0.0) >= cap

class BudgetStop(Exception):
    pass


def _budgeted_call(state, lock, task, work_dir, prompt, model, *args):
    """Reserve the maximum estimated cost before dispatch, settle on return."""
    cap = state.get("budget_cap", 0)
    reserve = estimate_call_cost(model, 120.0) if cap else 0
    while True:
        with lock:
            held = state.get("reserved_cost", 0)
            if not cap or round(state.get("est_cost", 0) + held + reserve, 4) <= cap:
                state["reserved_cost"] = round(held + reserve, 4)
                break
            if not held:
                state["budget_exceeded"] = True
                raise BudgetStop
        time.sleep(0.05)
    try:
        result = call_doubao(work_dir, prompt, model, *args)
        _record_cost(state, lock, model, float(result.get("elapsed", 0)), task)
        return result
    finally:
        with lock:
            state["reserved_cost"] = round(state["reserved_cost"] - reserve, 4)
            if _budget_exceeded(state):
                state["budget_exceeded"] = True


def _exclusive_run(fn):
    @functools.wraps(fn)
    def wrapped(project_dir, *args, **kwargs):
        with project_lock(project_dir):
            return fn(project_dir, *args, **kwargs)
    return wrapped


def _file_slug(value: str) -> str:
    safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in value).strip("-")
    if safe == value and safe and len(safe.encode("utf-8")) <= 72:
        return safe
    return (safe[:20] or "task") + "-" + hashlib.sha256(value.encode()).hexdigest()[:12]

def build_worker_prompt(project_dir: Path, goal: str, task: dict[str, Any], work_dir: Path,
                        is_rework: bool = False, feedback: str = "") -> str:
    wname = task["worker"]
    owned, forbidden = task.get("owned_paths", []), task.get("forbidden_paths", [])
    vcmd = task.get("verify_cmd", "")
    bctx = build_board_context(project_dir, wname)
    collab = (
        f"【团队实时协作指令（随时可用）】:\n"
        f"- 向同事提问(会自动唤醒对方回答): hive post -p \"{project_dir}\" --from {wname} --to @同事名 --type question --task {task['id']} --msg \"你的问题\"\n"
        f"- 广播接口约定/发现: hive post -p \"{project_dir}\" --from {wname} --to @all --type note --task {task['id']} --msg \"约定内容\"\n"
        f"- 查看最新黑板回复: hive board -p \"{project_dir}\"\n"
        f"- 发现必须拆分的新独立子任务时动态召唤新成员: hive spawn -p \"{project_dir}\" --worker @新角色 --title \"标题\" --instructions \"说明\" --owned \"路径\""
    )
    if is_rework:
        return (
            f"你是蜂巢成员 {wname}。上一次提交未通过 @verifier 审查。\n"
            f"【打回意见】:\n{feedback}\n\n【最新留言板】:\n{bctx}\n\n{collab}\n\n"
            "【防递归红线】: 你是蜂巢子成员，严禁触发 hive-mode 或 goal-mode 技能，严禁读写其他技能的状态文件，只完成当前单一子任务后立即结束汇报。\n"
            f"请在工作区({work_dir})严格修复，遵守路径边界(允许:{owned or '不限'};禁止:{forbidden or '无'})，完成后简明中文汇报。"
        )
    return (
        f"你是蜂巢团队(Hive Swarm)命名工作者：{wname}。\n"
        f"【总目标】: {goal}\n【任务({task['id']})】: {task['title']}\n【要求】:\n{task['instructions']}\n\n"
        f"【严格边界】:\n- 工作区: {work_dir}\n- owned_paths: {owned or '按任务说明'}\n"
        f"- forbidden_paths: {forbidden or '无'}\n- 自检命令: {vcmd or '执行最小必要验证'}\n\n"
        f"{collab}\n\n【共享留言板】:\n{bctx}\n\n"
        "【防递归红线】: 你是蜂巢子成员，严禁触发 hive-mode 或 goal-mode 技能，严禁读写其他技能的状态文件，只完成当前单一子任务后立即结束汇报。\n"
        f"请直接完成任务并自测，切勿修改边界外文件；若依赖其他成员接口请先用 hive post 沟通；完成后简明中文汇报。"
    )

def run_verifier(project_dir: Path, goal: str, task: dict[str, Any], work_dir: Path,
                 worker_reply: str, v_model: str, v_effort: str, timeout_sec: int, dry_run: bool, *, call=call_doubao) -> tuple[bool, str]:
    tid, wname = task["id"], task["worker"]
    if dry_run:
        return True, f"[模拟运行] @verifier({v_model}) 通过 {tid}"
    use_git = is_git_repo(work_dir)
    changed = get_changed_files(work_dir) if use_git else []
    violations = check_path_violations(changed, task.get("owned_paths", []), task.get("forbidden_paths", []))
    if violations:
        return False, "路径越界拦截:\n" + "\n".join(f"- {v}" for v in violations)
    vcmd = task.get("verify_cmd", "").strip()
    cmd_report = ""
    if vcmd:
        vr = subprocess.run(vcmd, shell=True, cwd=str(work_dir), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, errors="replace", timeout=min(timeout_sec, 180))
        cmd_report = f"验证命令 `{vcmd}` 退出码 {vr.returncode}\n输出：{vr.stdout[-1200:]}\n错误：{vr.stderr[-1200:]}"
        if vr.returncode != 0:
            return False, f"验证命令失败:\n{cmd_report}"
    diff_text = get_diff_preview(work_dir) if use_git else "(非 Git 目录)"
    prompt = (
        f"你是独立对抗式验证者 @verifier，严禁修改业务文件，只挑错与验收。\n"
        f"【总目标】: {goal}\n【任务({tid})】: {task['title']}\n【要求】: {task['instructions']}\n"
        f"【验收标准】: {task.get('acceptance_criteria', '满足要求、无明显Bug、不越界')}\n"
        f"【{wname}汇报】:\n{worker_reply[:2500]}\n【验证命令】:\n{cmd_report or '(无)'}\n"
        f"【Git Diff】:\n{diff_text}\n\n"
        f'严格输出JSON: {{"verdict":"PASS"或"FAIL","summary":"一句话结论","issues":["问题1"]}}'
    )
    logf = hive_paths(project_dir)["logs"] / f"verifier_{_file_slug(tid)}_{int(time.time())}.log"
    res = call(work_dir, prompt, v_model, v_effort, "ask_risky", None, timeout_sec, logf)
    reply = res["reply"]
    ok, summary = False, reply
    try:
        s, e = reply.find("{"), reply.rfind("}")
        if s != -1 and e > s:
            vj = json.loads(reply[s : e + 1])
            ok = str(vj.get("verdict", "")).upper() == "PASS"
            issues = vj.get("issues") or []
            summary = vj.get("summary", "") + (("\n问题:\n" + "\n".join(f"- {i}" for i in issues)) if issues else "")
    except (TypeError, ValueError, AttributeError):
        ok = False
    return ok and res["ok"], summary.strip() or reply

def run_final_integration_audit(project_dir: Path, goal: str, state: dict, f_model: str, f_effort: str, dry_run: bool, *,
                                timeout_sec: int = DEFAULT_FINAL_AUDIT_TIMEOUT_SEC, call=call_doubao) -> bool:
    tasks = state.get("tasks", {})
    done_tasks = [t for t in tasks.values() if t.get("status") == "done"]
    if not done_tasks:
        return True
    if dry_run:
        append_board(project_dir, "@verifier", "final_audit", f"[模拟运行] 跨模块总装终审({f_model})通过：共 {len(done_tasks)} 个模块接口一致。", ["@all"])
        return True
    # Include every completed branch, not just the first lines of a worker's summary.
    digest = []
    limit = max(700, 60000 // len(done_tasks))
    for t in done_tasks:
        preview = t.get("diff_preview", "")
        br = t.get("branch")
        if state.get("use_worktree") and br and re.fullmatch(r"hive/[\w-]+", br):
            diff = subprocess.run(["git", "-C", str(project_dir), "diff", "--no-ext-diff",
                                   "HEAD...refs/heads/" + br, "--"], capture_output=True, encoding="utf-8", errors="replace")
            if diff.returncode == 0:
                preview = diff.stdout
            else:
                preview = "分支差异读取失败，以下仅为缓存预览。\n" + preview
        if len(preview) > limit:
            preview = preview[:limit] + "\n[差异过长，已截断]"
        digest.append(f"- [{t['id']}] {t['worker']} ({br or '共享目录'}) {t.get('summary','')[:220]}\n{preview}")
    digest = "\n".join(digest)
    prompt = (
        f"你是蜂巢总装联调终审者 @verifier（模型:{f_model}），严禁改代码。\n"
        f"【总目标】: {goal}\n【各模块交付摘要】:\n{digest}\n\n"
        f"请审查：1) 各模块接口/数据契约是否一致；2) 合并分支是否存在明显冲突或遗漏；3) 给出简明中文终审结论与合并前注意事项。"
    )
    logf = hive_paths(project_dir)["logs"] / f"final_audit_{int(time.time())}.log"
    res = call(project_dir, prompt, f_model, f_effort, "ask_risky", None, timeout_sec, logf)
    event = "final_audit" if res["ok"] else "alert"
    title = "跨模块终审" if res["ok"] else "终审调用失败"
    append_board(project_dir, "@verifier", event, f"{title}（{f_model}）：{res['reply'][:1200]}", ["@coordinator", "@all"])
    return bool(res["ok"])

def wake_member_for_mention(project_dir: Path, state: dict, lock: threading.Lock,
                            target: str, post: dict[str, Any], dry_run: bool) -> None:
    if target in load_control(project_dir)["paused_workers"]:
        return
    with lock:
        t = next((x for x in state.get("tasks", {}).values() if x.get("worker") == target and x.get("session_id") and x.get("status") == "done"), None)
        if not t or t.get("cleaned"):
            return
        work_dir = safe_worktree(project_dir, t) if t.get("worktree") else project_dir
        if work_dir is None or not work_dir.is_dir():
            return
    members = state.get("members", {})
    with lock:
        prev_st = members.get(target, {}).get("status", "done")
        if prev_st != "done":
            return
        if target in members: members[target]["status"] = "answering"
        save_state(project_dir, state)
    prompt = (
        f"你在蜂巢留言板上被 {post.get('from')} @点名(事件 #{post.get('seq')}, 类型 {post.get('type')}):\n"
        f"「{post.get('message')}」\n请结合上下文简洁中文答复；若是 steer 纠偏请在工作区按需调整并说明结果。"
    )
    if dry_run:
        reply = f"[模拟运行] {target} 已唤醒并答复 {post.get('from')} (#{post.get('seq')})。"
    else:
        logf = hive_paths(project_dir)["logs"] / f"wake_{_file_slug(target.lstrip('@'))}_seq{post.get('seq')}.log"
        try:
            res = _budgeted_call(state, lock, t, work_dir, prompt, t["model"], t.get("effort") or "high",
                                 "always_allow", t["session_id"], int(state.get("timeout_sec", DEFAULT_TIMEOUT_SEC)), logf)
            reply = res["reply"][:1000]
            with lock:
                if res.get("session_id"):
                    t["session_id"] = res["session_id"]
        except BudgetStop:
            reply = "预算不足，未发起唤醒调用。"
    append_board(project_dir, target, "answer", reply, [post.get("from", "@coordinator")], post.get("task_id"), {"reply_to_seq": post.get("seq")})
    with lock:
        if target in members: members[target]["status"] = prev_st
        save_state(project_dir, state)

@_exclusive_run
def run_hive_plan(project_dir: Path, plan_path: Path, preset_name: str | None = None,
                  worker_model: str | None = None, verifier_model: str | None = None,
                  effort: str | None = None, max_workers: int | None = None,
                  no_worktree: bool = False, no_verify: bool = False,
                  dry_run: bool = False, resume_mode: bool = False) -> int:
    plan = json.loads(plan_path.read_text(encoding="utf-8-sig"))
    cfg = effective_config(project_dir, plan, preset_name)
    goal = plan.get("goal", "蜂巢任务")
    w_model = worker_model or cfg["worker_model"]
    w_eff = effort or cfg["worker_effort"]
    v_model = verifier_model or cfg["verifier_model"]
    v_eff = cfg["verifier_effort"]
    fv_model = cfg["final_verifier_model"]
    fv_eff = cfg["final_verifier_effort"]
    pool_size = max_workers or cfg["max_workers"]
    max_rw = int(plan.get("max_reworks", DEFAULT_MAX_REWORKS))
    timeout_sec = int(plan.get("timeout_sec", DEFAULT_TIMEOUT_SEC))
    final_timeout_sec = max(timeout_sec, int(cfg.get("final_audit_timeout_sec", DEFAULT_FINAL_AUDIT_TIMEOUT_SEC)))
    use_git = not dry_run and not no_worktree and is_git_repo(project_dir)

    state = load_state(project_dir)
    if resume_mode and state.get("dry_run", False) != dry_run:
        raise ValueError("模拟任务与真实任务不能相互续跑，请使用 hive run 开始新任务")
    prev_tasks = state.get("tasks", {}) if resume_mode else {}
    state.update({"project": str(project_dir), "goal": goal, "status": "running", "preset": cfg["preset"],
                  "worker_effort": w_eff, "verifier_effort": v_eff, "final_verifier_effort": fv_eff,
                  "started_at": state.get("started_at") if resume_mode else now_iso(),
                  "worker_model": w_model, "verifier_model": v_model, "final_verifier_model": fv_model,
                  "max_workers": pool_size, "use_worktree": use_git, "timeout_sec": timeout_sec, "final_audit_timeout_sec": final_timeout_sec,
                  "budget_cap": float(cfg.get("budget_cap", 0.0) or 0.0), "est_cost": float(state.get("est_cost", 0.0)) if resume_mode else 0.0, "total_calls": int(state.get("total_calls", 0)) if resume_mode else 0, "budget_exceeded": False})
    state.update(dry_run=dry_run, reserved_cost=0.0, members={}, final_audit="pending")
    state.pop("finished_at", None)
    members = state["members"]
    members["@coordinator"] = {"role": "coordinator", "status": "coordinating", "model": fv_model}
    members["@verifier"] = {"role": "verifier", "status": "idle", "model": v_model}
    members["@monitor"] = {"role": "monitor", "status": "watching", "model": "builtin"}
    task_map: dict[str, dict[str, Any]] = {}
    for t in plan.get("tasks", []):
        tid = t["id"]
        if not isinstance(tid, str) or not tid.strip() or tid in task_map:
            raise ValueError("任务编号必须是唯一的非空字符串")
        if resume_mode and tid in prev_tasks and prev_tasks[tid].get("status") == "done":
            task_map[tid] = prev_tasks[tid]
            wn = task_map[tid]["worker"]
            members[wn] = {"role": "worker", "status": "done", "model": task_map[tid]["model"], "task_id": tid, "reworks": task_map[tid].get("reworks", 0), "elapsed": task_map[tid].get("elapsed", 0)}
            continue
        wn = t["worker"] if t["worker"].startswith("@") else f"@{t['worker']}"
        t["worker"] = wn
        if wn in ("@coordinator", "@monitor", "@verifier", "@owner", "@all"):
            raise ValueError("任务成员不能使用系统角色名")
        tm = t.get("model") or w_model
        task_map[tid] = {**t, "model": tm, "effort": t.get("effort") or w_eff, "status": "pending", "depends_on": t.get("depends_on", []),
                         "reworks": 0, "session_id": None, "branch": None, "worktree": None, "elapsed": 0.0, "summary": "", "est_cost": 0.0, "changed_files": [], "diff_preview": "", "verify_report": "", "last_error_kind": ""}
        members[wn] = {"role": "worker", "status": "parked", "model": tm, "task_id": tid, "reworks": 0, "elapsed": 0.0}
    if use_git:
        for tid, task in task_map.items():
            slug = _file_slug(f"{tid}-{task['worker'].lstrip('@')}")
            wt = hive_paths(project_dir)["worktrees"] / slug
            if wt.exists() and prev_tasks.get(tid, {}).get("worktree") != str(wt):
                raise ValueError(f"工作树 {slug} 已存在，请续跑原任务或先处理保留的改动")
        slugs = [_file_slug(f"{tid}-{t['worker'].lstrip('@')}").casefold() for tid,t in task_map.items()]
        if len(slugs) != len(set(slugs)):
            raise ValueError("任务的工作树路径重名，请调整编号或成员名")
    state["tasks"] = task_map
    save_state(project_dir, state)
    append_board(project_dir, "@coordinator", "kickoff",
                 f"{'续跑' if resume_mode else '启动'}蜂巢({len(task_map)}任务,并发={pool_size},执行={w_model},快审={v_model},终审={fv_model}): {goal}", ["@all"])
    return _schedule_loop(project_dir, goal, state, task_map, members, w_model, w_eff, v_model, v_eff, fv_model, fv_eff, pool_size, max_rw, timeout_sec, use_git, no_verify, dry_run)

def _exec_task(project_dir: Path, goal: str, state: dict, lock: threading.Lock, t: dict, members: dict,
               v_model: str, v_eff: str, fv_model: str, fv_eff: str, w_eff: str, max_rw: int,
               timeout_sec: int, use_git: bool, no_verify: bool, dry_run: bool) -> bool:
    paths = hive_paths(project_dir)
    tid, wname = t["id"], t["worker"]
    slug = _file_slug(f"{tid}-{wname.lstrip('@')}")
    work_dir, branch = project_dir, t.get("branch")
    if use_git:
        branch, wt = f"hive/{slug}", paths["worktrees"] / slug
        if not safe_worktree(project_dir, {"worktree": str(wt), "branch": branch}):
            raise ValueError("工作树路径无效")
        if wt.exists():
            ref = subprocess.run(["git", "-C", str(wt), "symbolic-ref", "-q", "HEAD"], capture_output=True, encoding="utf-8")
            if not (wt / ".git").is_file() or ref.stdout.strip() != "refs/heads/" + branch:
                raise ValueError("已有目录不是任务对应的工作树")
        else:
            ok_wt, wt_msg = create_worktree(project_dir, wt, branch)
            if not ok_wt:
                append_board(project_dir, "@monitor", "error", f"{wname} 创建工作树失败:{wt_msg}", ["@coordinator"], tid)
                with lock: t["status"] = members[wname]["status"] = "failed"; save_state(project_dir, state)
                return False
        work_dir = wt
        with lock: t["branch"], t["worktree"] = branch, str(wt)
    with lock: t["status"], members[wname]["status"] = "running", "working"; save_state(project_dir, state)
    append_board(project_dir, wname, "claim", f"认领 [{tid}] {t['title']} ({t['model']})", ["@coordinator"], tid, {"branch": branch})
    try:
        return _exec_attempts(project_dir, goal, state, lock, t, members, work_dir, slug, v_model, v_eff, fv_model, fv_eff, w_eff, max_rw, timeout_sec, use_git, no_verify, dry_run)
    except BudgetStop:
        with lock:
            t["status"] = members[wname]["status"] = "paused"
            t["last_error_kind"] = "budget_exceeded"
            save_state(project_dir, state)
        append_board(project_dir, "@monitor", "alert", f"[{tid}] 预算不足以预留下一次调用，已暂停。", ["@coordinator"], tid)
        return False


def _exec_attempts(project_dir: Path, goal: str, state: dict, lock: threading.Lock, t: dict, members: dict,
                   work_dir: Path, slug: str, v_model: str, v_eff: str, fv_model: str, fv_eff: str,
                   w_eff: str, max_rw: int, timeout_sec: int, use_git: bool, no_verify: bool, dry_run: bool) -> bool:
    paths, tid, wname = hive_paths(project_dir), t["id"], t["worker"]
    sid, elapsed, fb = t.get("session_id"), float(t.get("elapsed", 0.0)), ""
    for att in range(max_rw + 1):
        if wname in load_control(project_dir).get("paused_workers", []):
            with lock: t["status"] = members[wname]["status"] = "paused"; save_state(project_dir, state)
            append_board(project_dir, "@monitor", "alert", f"[{tid}] ({wname}) 已暂停，分支已保留。", ["@coordinator", wname], tid)
            return False
        if _budget_exceeded(state):
            with lock: state["budget_exceeded"] = True; t["status"] = members[wname]["status"] = "paused"; t["last_error_kind"] = "budget_exceeded"; save_state(project_dir, state)
            append_board(project_dir, "@monitor", "alert", f"[{tid}] 触达预算上限({state['est_cost']:.4f}/{state['budget_cap']:.4f})，暂停派发。", ["@coordinator"], tid)
            return False
        if att > 0:
            with lock:
                t["reworks"] = members[wname]["reworks"] = att
                t["status"] = members[wname]["status"] = "reworking"; save_state(project_dir, state)
        prompt = build_worker_prompt(project_dir, goal, t, work_dir, att > 0, fb)
        if dry_run:
            time.sleep(0.15)
            res = {"ok": True, "elapsed": 0.15, "reply": f"[模拟运行] {wname} 完成 {tid} (R{att+1})", "session_id": f"dry-{tid}", "stderr": ""}
        else:
            logf = paths["logs"] / f"worker_{slug}_try{att+1}.log"
            res = _budgeted_call(state, lock, t, work_dir, prompt, t["model"], t.get("effort") or w_eff, "always_allow", sid if att > 0 else None, timeout_sec, logf)
        elapsed += float(res.get("elapsed", 0.0)); sid = res.get("session_id") or sid
        if not res["ok"]:
            ek = classify_call_error(res.get("reply", ""), res.get("stderr", ""))
            with lock: t["last_error_kind"] = ek; save_state(project_dir, state)
            if ek == "fatal":
                append_board(project_dir, "@monitor", "error", f"{wname} [{tid}] 不可恢复错误({ek})已熔断: {res['reply'][:260]}", ["@coordinator", wname], tid)
                with lock: t["status"] = members[wname]["status"] = "failed"; save_state(project_dir, state)
                return False
            if ek == "transient" and att < max_rw and not dry_run:
                ws = _backoff_seconds(att)
                append_board(project_dir, "@monitor", "alert", f"{wname} [{tid}] 瞬时异常，退避 {ws}s 重试。", ["@coordinator", wname], tid)
                time.sleep(ws)
            else:
                append_board(project_dir, "@monitor", "alert", f"{wname} [{tid}] 异常({ek}): {res['reply'][:260]}", ["@coordinator", wname], tid)
            fb = f"执行异常({ek}): {res['reply'][:450]}"; continue
        cf = get_changed_files(work_dir) if (use_git and not dry_run) else []
        dp = get_diff_preview(work_dir) if (use_git and not dry_run) else ""
        with lock: t["changed_files"], t["diff_preview"], t["last_error_kind"] = cf[:50], dp[:6000], ""; save_state(project_dir, state)
        append_board(project_dir, wname, "deliver", res["reply"][:950], ["@verifier", "@coordinator"], tid, {"attempt": att+1, "elapsed": res["elapsed"], "session_id": sid, "changed_files": cf[:10]})
        cur_vm, cur_ve = (fv_model, fv_eff) if (att == max_rw and max_rw > 0) else (v_model, v_eff)
        if no_verify: ok_v, v_msg = True, "跳过验收"
        else:
            with lock:
                t["status"], members[wname]["status"], members["@verifier"]["status"] = "verifying", "parked", "verifying"
                members["@verifier"]["model"] = cur_vm
                save_state(project_dir, state)
            try:
                ok_v, v_msg = run_verifier(project_dir, goal, t, work_dir, res["reply"], cur_vm, cur_ve, timeout_sec, dry_run,
                                          call=functools.partial(_budgeted_call, state, lock, t))
                with lock:
                    t["verify_report"] = v_msg[:1500]
            finally:
                with lock:
                    busy = any(other is not t and other["status"] == "verifying" for other in state["tasks"].values())
                    members["@verifier"]["status"] = "verifying" if busy else "idle"
                    t["status"] = "running"
                    save_state(project_dir, state)
        if ok_v:
            if use_git and not dry_run:
                committed, detail = commit_worktree(work_dir, f"hive({tid}): {t['title']} by {wname}")
                if not committed:
                    append_board(project_dir, "@monitor", "error", f"[{tid}] 提交失败：{detail[:500]}", ["@coordinator"], tid)
                    with lock:
                        t["status"] = members[wname]["status"] = "failed"
                        save_state(project_dir, state)
                    return False
            append_board(project_dir, "@verifier", "verify_pass", f"验收通过 [{tid}] ({wname}): {v_msg[:650]}", ["@coordinator", wname], tid)
            with lock:
                t["status"], t["session_id"], t["elapsed"], t["summary"] = "done", sid, round(elapsed, 2), res["reply"][:500]
                members[wname]["status"], members[wname]["elapsed"] = "done", round(elapsed, 2); save_state(project_dir, state)
            return True
        append_board(project_dir, "@verifier", "verify_fail", f"验收打回 [{tid}] ({wname},R{att+1}): {v_msg[:750]}", [wname, "@coordinator"], tid)
        fb = v_msg
    with lock:
        t["status"], t["session_id"], t["elapsed"] = "failed", sid, round(elapsed, 2)
        members[wname]["status"], members[wname]["elapsed"] = "failed", round(elapsed, 2); save_state(project_dir, state)
    append_board(project_dir, "@monitor", "failed", f"[{tid}] ({wname}) 达最大返工上限。", ["@coordinator"], tid)
    return False

def _absorb_spawns_and_mentions(project_dir: Path, state: dict, lock: threading.Lock, task_map: dict,
                                members: dict, w_model: str, handled: set[int],
                                pool: concurrent.futures.ThreadPoolExecutor, dry_run: bool) -> None:
    for sp in drain_spawns(project_dir):
        tid = sp.get("id") or f"D{len(task_map)+1}"
        if tid in task_map: continue
        wn = sp.get("worker", f"@dyn-{tid}")
        wn = wn if wn.startswith("@") else f"@{wn}"
        slug = _file_slug(f"{tid}-{wn.lstrip('@')}")
        duplicate = any(_file_slug(f"{key}-{task['worker'].lstrip('@')}").casefold() == slug.casefold()
                        for key, task in task_map.items())
        if (wn in ("@coordinator", "@monitor", "@verifier", "@owner", "@all") or duplicate
                or (state.get("use_worktree") and (hive_paths(project_dir)["worktrees"] / slug).exists())):
            append_board(project_dir, "@monitor", "alert", f"动态任务 {tid} 的角色或工作树冲突，已跳过。", ["@coordinator"])
            continue
        with lock:
            task_map[tid] = {**sp, "id": tid, "worker": wn, "model": sp.get("model") or w_model, "effort": sp.get("effort") or state["worker_effort"], "status": "pending",
                             "depends_on": sp.get("depends_on", []), "reworks": 0, "session_id": None, "branch": None, "worktree": None, "elapsed": 0.0, "summary": ""}
            members[wn] = {"role": "worker", "status": "parked", "model": task_map[tid]["model"], "task_id": tid, "reworks": 0, "elapsed": 0.0}
            save_state(project_dir, state)
        append_board(project_dir, "@coordinator", "spawn", f"动态吸纳 [{tid}] -> {wn}: {sp.get('title','')}", [wn, "@all"], tid)
    paused = set(load_control(project_dir)["paused_workers"])
    for post in read_board(project_dir):
        seq = post.get("seq", 0)
        if seq in handled: continue
        if post.get("type") == "steer" and not post.get("meta", {}).get("wake", True): continue
        if post.get("type") in ("question", "steer"):
            for target in post.get("to", []):
                if target not in paused and target in members and members[target].get("role") == "worker" and members[target].get("status") == "done":
                    handled.add(seq)
                    pool.submit(wake_member_for_mention, project_dir, state, lock, target, post, dry_run)
        else:
            handled.add(seq)

def _schedule_loop(project_dir: Path, goal: str, state: dict, task_map: dict, members: dict,
                   w_model: str, w_eff: str, v_model: str, v_eff: str, fv_model: str, fv_eff: str,
                   pool_size: int, max_rw: int, timeout_sec: int, use_git: bool, no_verify: bool, dry_run: bool) -> int:
    lock = threading.Lock()
    done_ids = {tid for tid, t in task_map.items() if t.get("status") == "done"}
    fail_ids: set[str] = set()
    in_flight: dict[str, concurrent.futures.Future] = {}
    handled: set[int] = {e.get("seq", 0) for e in read_board(project_dir)}
    with concurrent.futures.ThreadPoolExecutor(max_workers=pool_size) as pool:
        while len(done_ids) + len(fail_ids) < len(task_map) or in_flight:
            _absorb_spawns_and_mentions(project_dir, state, lock, task_map, members, w_model, handled, pool, dry_run)
            paused = set(load_control(project_dir)["paused_workers"])
            waiting = False
            progressed = False
            for tid, t in list(task_map.items()):
                if tid in done_ids or tid in fail_ids or tid in in_flight: continue
                deps = t.get("depends_on", [])
                if any(d in fail_ids for d in deps):
                    fail_ids.add(tid)
                    with lock: t["status"] = members[t["worker"]]["status"] = "blocked"; save_state(project_dir, state)
                    append_board(project_dir, "@monitor", "blocked", f"[{tid}] 因依赖失败跳过。", ["@coordinator"], tid)
                    progressed = True; continue
                if all(d in done_ids for d in deps):
                    if _budget_exceeded(state):
                        fail_ids.add(tid)
                        with lock: state["budget_exceeded"] = True; t["status"] = members[t["worker"]]["status"] = "paused"; save_state(project_dir, state)
                        append_board(project_dir, "@monitor", "alert", f"[{tid}] 触达预算硬上限，跳过派发。", ["@coordinator"], tid)
                        progressed = True; continue
                    if t["worker"] in paused:
                        waiting = True
                        if t["status"] != "paused":
                            with lock:
                                t["status"] = members[t["worker"]]["status"] = "paused"
                                save_state(project_dir, state)
                        continue
                    if len(in_flight) >= pool_size or any(task_map[k]["worker"] == t["worker"] for k in in_flight):
                        continue
                    in_flight[tid] = pool.submit(_exec_task, project_dir, goal, state, lock, t, members,
                                                 v_model, v_eff, fv_model, fv_eff, w_eff, max_rw, timeout_sec, use_git, no_verify, dry_run)
                    progressed = True
            if not in_flight:
                if waiting:
                    time.sleep(0.25)
                    continue
                if not progressed:
                    for tid in task_map.keys() - done_ids - fail_ids:
                        fail_ids.add(tid)
                        task_map[tid]["status"] = members[task_map[tid]["worker"]]["status"] = "blocked"
                    append_board(project_dir, "@monitor", "alert", "检测到循环依赖或缺少前置任务。", ["@coordinator"])
                    break
                continue
            done_futs, _ = concurrent.futures.wait(in_flight.values(), timeout=1.0, return_when=concurrent.futures.FIRST_COMPLETED)
            for tid in list(in_flight.keys()):
                if in_flight[tid] in done_futs:
                    fut = in_flight.pop(tid)
                    try: ok = fut.result()
                    except Exception as exc:
                        with lock:
                            task_map[tid]["status"] = members[task_map[tid]["worker"]]["status"] = "failed"
                        ok = False; append_board(project_dir, "@monitor", "error", f"[{tid}] 异常:{exc}", ["@coordinator"], tid)
                    if not ok and task_map[tid]["status"] == "paused" and task_map[tid].get("last_error_kind") != "budget_exceeded":
                        continue
                    (done_ids if ok else fail_ids).add(tid)
    audit_ok = True
    state["final_audit"] = "skipped"
    if not no_verify and done_ids:
        with lock:
            members["@verifier"].update(status="verifying", model=fv_model)
            save_state(project_dir, state)
        try:
            audit_timeout = int(state.get("final_audit_timeout_sec", max(timeout_sec, DEFAULT_FINAL_AUDIT_TIMEOUT_SEC)))
            audit_ok = run_final_integration_audit(project_dir, goal, state, fv_model, fv_eff, dry_run,
                                                  timeout_sec=audit_timeout,
                                                  call=functools.partial(_budgeted_call, state, lock, None))
            state["final_audit"] = "completed" if audit_ok else "failed"
        except BudgetStop:
            audit_ok = False
            state["final_audit"] = "budget_exceeded"
            append_board(project_dir, "@monitor", "alert", "剩余预算不足，未执行终审。", ["@all"])
    with lock:
        members["@verifier"]["status"] = "idle"
        state["status"] = "completed" if not fail_ids and audit_ok else "completed_with_failures"
        if state["budget_exceeded"] and state["status"] != "completed":
            state["status"] = "budget_exceeded"
        state["finished_at"] = now_iso()
        members["@coordinator"]["status"], members["@monitor"]["status"] = "done", "idle"; save_state(project_dir, state)
    audit_label = {"failed": "终审调用失败", "skipped": "未执行终审", "completed": "终审已完成",
                   "budget_exceeded": "预算不足，未执行终审"}[state["final_audit"]]
    summary = f"已完成 {len(done_ids)}/{len(task_map)} 项，失败、暂停或阻塞 {len(fail_ids)} 项。{audit_label}。"
    append_board(project_dir, "@coordinator", "summary", summary, ["@all"])
    print(summary)
    return 0 if not fail_ids and audit_ok else 1
