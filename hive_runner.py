#!/usr/bin/env python3
"""v2 Hive Runner: DAG pool, real @mention wake-up router, dynamic spawn, resume, and tiered GLM-5.4 final audit."""
from __future__ import annotations
import concurrent.futures, hashlib, json, subprocess, sys, threading, time
from pathlib import Path
from typing import Any
from hive_board import (
    DEFAULT_MAX_REWORKS, DEFAULT_TIMEOUT_SEC,
    append_board, build_board_context, check_path_violations, drain_spawns,
    hive_paths, is_git_repo, load_state, effective_config, now_iso, read_board, save_state,
)
from hive_doubao import call_doubao, commit_worktree, create_worktree, get_changed_files, get_diff_preview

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
                 worker_reply: str, v_model: str, v_effort: str, timeout_sec: int, dry_run: bool) -> tuple[bool, str]:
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
    res = call_doubao(work_dir, prompt, v_model, v_effort, "ask_risky", None, min(timeout_sec, 300), logf)
    reply = res["reply"]
    ok, summary = False, reply
    try:
        s, e = reply.find("{"), reply.rfind("}")
        if s != -1 and e > s:
            vj = json.loads(reply[s : e + 1])
            ok = str(vj.get("verdict", "")).upper() == "PASS"
            issues = vj.get("issues") or []
            summary = vj.get("summary", "") + (("\n问题:\n" + "\n".join(f"- {i}" for i in issues)) if issues else "")
    except Exception:
        ok = ("PASS" in reply.upper()) and ("FAIL" not in reply.upper())
    return ok and res["ok"], summary.strip() or reply

def run_final_integration_audit(project_dir: Path, goal: str, state: dict, f_model: str, f_effort: str, dry_run: bool) -> None:
    tasks = state.get("tasks", {})
    done_tasks = [t for t in tasks.values() if t.get("status") == "done"]
    if not done_tasks:
        return
    if dry_run:
        append_board(project_dir, "@verifier", "final_audit", f"[模拟运行] 跨模块总装终审({f_model})通过：共 {len(done_tasks)} 个模块接口一致。", ["@all"])
        return
    digest = "\n".join(f"- [{t['id']}] {t['worker']} ({t.get('branch') or 'shared'}): {t.get('summary','')[:260]}" for t in done_tasks)
    prompt = (
        f"你是蜂巢总装联调终审者 @verifier（模型:{f_model}），严禁改代码。\n"
        f"【总目标】: {goal}\n【各模块交付摘要】:\n{digest}\n\n"
        f"请审查：1) 各模块接口/数据契约是否一致；2) 合并分支是否存在明显冲突或遗漏；3) 给出简明中文终审结论与合并前注意事项。"
    )
    logf = hive_paths(project_dir)["logs"] / f"final_audit_{int(time.time())}.log"
    res = call_doubao(project_dir, prompt, f_model, f_effort, "ask_risky", None, 240, logf)
    event = "final_audit" if res["ok"] else "alert"
    title = "跨模块终审" if res["ok"] else "终审调用失败"
    append_board(project_dir, "@verifier", event, f"{title}（{f_model}）：{res['reply'][:1200]}", ["@coordinator", "@all"])

def wake_member_for_mention(project_dir: Path, state: dict, lock: threading.Lock,
                            target: str, post: dict[str, Any], dry_run: bool) -> None:
    t = next((x for x in state.get("tasks", {}).values() if x.get("worker") == target and x.get("session_id")), None)
    if not t: return
    work_dir = Path(t["worktree"]) if (t.get("worktree") and Path(t["worktree"]).exists()) else project_dir
    members = state.get("members", {})
    with lock:
        prev_st = members.get(target, {}).get("status", "done")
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
        res = call_doubao(work_dir, prompt, t["model"], t.get("effort") or "high", "always_allow", t["session_id"], 240, logf)
        reply = res["reply"][:1000]
        if res.get("session_id"): t["session_id"] = res["session_id"]
    append_board(project_dir, target, "answer", reply, [post.get("from", "@coordinator")], post.get("task_id"), {"reply_to_seq": post.get("seq")})
    with lock:
        if target in members: members[target]["status"] = prev_st
        save_state(project_dir, state)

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
    use_git = not dry_run and not no_worktree and is_git_repo(project_dir)

    state = load_state(project_dir)
    prev_tasks = state.get("tasks", {}) if resume_mode else {}
    state.update({"project": str(project_dir), "goal": goal, "status": "running", "preset": cfg["preset"],
                  "worker_effort": w_eff, "verifier_effort": v_eff, "final_verifier_effort": fv_eff,
                  "started_at": state.get("started_at") if resume_mode else now_iso(),
                  "worker_model": w_model, "verifier_model": v_model, "final_verifier_model": fv_model,
                  "max_workers": pool_size, "use_worktree": use_git})
    members = state.setdefault("members", {})
    members["@coordinator"] = {"role": "coordinator", "status": "coordinating", "model": fv_model}
    members["@verifier"] = {"role": "verifier", "status": "idle", "model": v_model}
    members["@monitor"] = {"role": "monitor", "status": "watching", "model": "builtin"}
    task_map: dict[str, dict[str, Any]] = {}
    for t in plan.get("tasks", []):
        tid = t["id"]
        if resume_mode and tid in prev_tasks and prev_tasks[tid].get("status") == "done":
            task_map[tid] = prev_tasks[tid]
            wn = task_map[tid]["worker"]
            members[wn] = {"role": "worker", "status": "done", "model": task_map[tid]["model"], "task_id": tid, "reworks": task_map[tid].get("reworks", 0), "elapsed": task_map[tid].get("elapsed", 0)}
            continue
        wn = t["worker"] if t["worker"].startswith("@") else f"@{t['worker']}"
        t["worker"] = wn
        tm = t.get("model") or w_model
        task_map[tid] = {**t, "model": tm, "effort": t.get("effort") or w_eff, "status": "pending", "depends_on": t.get("depends_on", []),
                         "reworks": 0, "session_id": None, "branch": None, "worktree": None, "elapsed": 0.0, "summary": ""}
        members[wn] = {"role": "worker", "status": "parked", "model": tm, "task_id": tid, "reworks": 0, "elapsed": 0.0}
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
        if not wt.exists():
            ok_wt, wt_msg = create_worktree(project_dir, wt, branch)
            if not ok_wt:
                append_board(project_dir, "@monitor", "error", f"{wname} 创建工作树失败:{wt_msg}", ["@coordinator"], tid)
                with lock: t["status"] = members[wname]["status"] = "failed"; save_state(project_dir, state)
                return False
        work_dir = wt
        with lock: t["branch"], t["worktree"] = branch, str(wt)
    with lock: t["status"], members[wname]["status"] = "running", "working"; save_state(project_dir, state)
    append_board(project_dir, wname, "claim", f"认领 [{tid}] {t['title']} ({t['model']})", ["@coordinator"], tid, {"branch": branch})
    return _exec_attempts(project_dir, goal, state, lock, t, members, work_dir, slug, v_model, v_eff, fv_model, fv_eff, w_eff, max_rw, timeout_sec, use_git, no_verify, dry_run)

def _exec_attempts(project_dir: Path, goal: str, state: dict, lock: threading.Lock, t: dict, members: dict,
                   work_dir: Path, slug: str, v_model: str, v_eff: str, fv_model: str, fv_eff: str,
                   w_eff: str, max_rw: int, timeout_sec: int, use_git: bool, no_verify: bool, dry_run: bool) -> bool:
    paths, tid, wname = hive_paths(project_dir), t["id"], t["worker"]
    sid, elapsed, fb = t.get("session_id"), float(t.get("elapsed", 0.0)), ""
    for att in range(max_rw + 1):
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
            res = call_doubao(work_dir, prompt, t["model"], t.get("effort") or w_eff, "always_allow", sid if att > 0 else None, timeout_sec, logf)
        elapsed += float(res.get("elapsed", 0.0)); sid = res.get("session_id") or sid
        if not res["ok"]:
            append_board(project_dir, "@monitor", "alert", f"{wname} [{tid}] 异常: {res['reply'][:260]}", ["@coordinator", wname], tid)
            fb = f"执行异常: {res['reply'][:450]}"; continue
        append_board(project_dir, wname, "deliver", res["reply"][:950], ["@verifier", "@coordinator"], tid, {"attempt": att+1, "elapsed": res["elapsed"], "session_id": sid})
        cur_vm, cur_ve = (fv_model, fv_eff) if (att == max_rw and max_rw > 0) else (v_model, v_eff)
        if no_verify: ok_v, v_msg = True, "跳过验收"
        else:
            with lock:
                t["status"], members[wname]["status"], members["@verifier"]["status"] = "verifying", "parked", "verifying"
                members["@verifier"]["model"] = cur_vm; save_state(project_dir, state)
            ok_v, v_msg = run_verifier(project_dir, goal, t, work_dir, res["reply"], cur_vm, cur_ve, timeout_sec, dry_run)
            with lock: members["@verifier"]["status"] = "idle"; save_state(project_dir, state)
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
        with lock:
            task_map[tid] = {**sp, "id": tid, "worker": wn, "model": sp.get("model") or w_model, "effort": sp.get("effort") or state["worker_effort"], "status": "pending",
                             "depends_on": sp.get("depends_on", []), "reworks": 0, "session_id": None, "branch": None, "worktree": None, "elapsed": 0.0, "summary": ""}
            members[wn] = {"role": "worker", "status": "parked", "model": task_map[tid]["model"], "task_id": tid, "reworks": 0, "elapsed": 0.0}
            save_state(project_dir, state)
        append_board(project_dir, "@coordinator", "spawn", f"动态吸纳 [{tid}] -> {wn}: {sp.get('title','')}", [wn, "@all"], tid)
    for post in read_board(project_dir):
        seq = post.get("seq", 0)
        if seq in handled: continue
        if post.get("type") == "steer" and not post.get("meta", {}).get("wake", True): continue
        if post.get("type") in ("question", "steer"):
            for target in post.get("to", []):
                if target in members and members[target].get("role") == "worker" and members[target].get("status") in ("done", "parked"):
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
                    in_flight[tid] = pool.submit(_exec_task, project_dir, goal, state, lock, t, members,
                                                 v_model, v_eff, fv_model, fv_eff, w_eff, max_rw, timeout_sec, use_git, no_verify, dry_run)
                    progressed = True
            if not in_flight:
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
                    (done_ids if ok else fail_ids).add(tid)
    if not no_verify and done_ids:
        with lock: members["@verifier"]["status"] = "verifying"; members["@verifier"]["model"] = fv_model; save_state(project_dir, state)
        run_final_integration_audit(project_dir, goal, state, fv_model, fv_eff, dry_run)
        with lock: members["@verifier"]["status"] = "idle"; save_state(project_dir, state)
    with lock:
        state["status"] = "completed" if not fail_ids else "completed_with_failures"
        state["finished_at"] = now_iso()
        members["@coordinator"]["status"], members["@monitor"]["status"] = "done", "idle"; save_state(project_dir, state)
    append_board(project_dir, "@coordinator", "summary", f"蜂巢完成：通过 {len(done_ids)}/{len(task_map)}，失败/阻塞 {len(fail_ids)}。", ["@all"])
    print(f"Hive finished: {len(done_ids)}/{len(task_map)} passed, {len(fail_ids)} failed.")
    return 0 if not fail_ids else 1
