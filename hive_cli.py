#!/usr/bin/env python3
"""v2 Hive CLI: init, doctor, run, resume, spawn, post, board, merge, clean, interactive serve."""
from __future__ import annotations
import argparse, uuid, re, errno, http.server, json, os, platform, shutil, signal, subprocess, sys, threading, time, urllib.request, webbrowser
from contextlib import contextmanager, ExitStack
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlparse
from hive_board import (
    checked_file, project_lock, safe_worktree, validate_budget, now_iso, refresh_billing, validate_charge, load_control, set_worker_paused,
    infer_colony, build_colonies, analyze_plan,
    MODEL_CATALOG, MODEL_PRESETS, SKILL_DIR, DEFAULT_FINAL_AUDIT_TIMEOUT_SEC, DEFAULT_LANE_COUNT, append_board, enqueue_spawn,
    ensure_git_exclude, hive_paths, is_git_repo, load_state, load_user_config, read_board, effective_config, read_object, write_json, save_state, save_user_config,
)
from hive_doubao import get_changed_files, get_diff_preview, DoubaoBinEnvError, find_doubao_bin, list_available_models
from hive_desktop import (
    NPM_PACKAGE_SPEC, auth_status, bootstrap_doubao_cli, cli_env, cli_runtime_exe, desktop_app_info,
    desktop_skill_roots, desktop_user_data, find_bundled_python, find_node_runtime,
    is_desktop_session, login_with_qr, popup_kwargs, sanitize_message,
)
from hive_runner import _file_slug, run_hive_plan, wake_member_for_mention

LOOPBACK = "127.0.0.1"

def _system_ram_gb() -> float:
    if os.name == "nt":
        try:
            import ctypes
            class _M(ctypes.Structure):
                _fields_ = [("len", ctypes.c_ulong), ("load", ctypes.c_ulong),
                            ("total_phys", ctypes.c_ulonglong), ("avail_phys", ctypes.c_ulonglong),
                            ("tpf", ctypes.c_ulonglong), ("apf", ctypes.c_ulonglong),
                            ("tv", ctypes.c_ulonglong), ("av", ctypes.c_ulonglong), ("aev", ctypes.c_ulonglong)]
            m = _M(); m.len = ctypes.sizeof(_M)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
                return round(m.total_phys / (1024**3), 1)
        except Exception:
            return 8.0
    if sys.platform == "darwin":
        try:
            total = subprocess.check_output(["sysctl", "-n", "hw.memsize"], timeout=2)
            return round(int(total) / 1024**3, 1)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    try:
        return round(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / (1024**3), 1)
    except Exception:
        return 8.0

def _collect_doctor(pdir: Path) -> dict[str, Any]:
    """Gather desktop / runtime / Doubao CLI diagnostics (never raises on probe errors)."""
    desktop = desktop_app_info()
    ud = desktop_user_data()
    desktop["user_data"] = str(ud) if ud else None
    desktop["skill_roots"] = [str(p) for p in desktop_skill_roots()]
    desktop["session"] = is_desktop_session()

    bundled_py = find_bundled_python()
    cur_py = Path(sys.executable)
    bundled = False
    if bundled_py:
        try:
            bundled = bundled_py.resolve() == cur_py.resolve()
        except OSError:
            bundled = os.path.normcase(str(bundled_py)) == os.path.normcase(str(cur_py))
    python = {"path": str(cur_py), "version": platform.python_version(), "bundled_in_desktop": bundled}
    node = find_node_runtime()
    cli: dict[str, Any] | None = None
    try:
        bin_path = find_doubao_bin()
        native_exe = cli_runtime_exe()
        is_native = False
        if native_exe:
            try:
                is_native = Path(bin_path).resolve() == native_exe.resolve()
            except OSError:
                is_native = False
        explicit = any(os.environ.get(k, "").strip() for k in ("HIVE_DOUBAO_BIN", "DOUBAO_BIN", "DOUBAO_EXE"))
        source = "env" if explicit else ("native" if is_native else "path")
        cli = {"path": bin_path, "version": None, "native": is_native, "source": source}
        try:
            r = subprocess.run([bin_path, "--version"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", timeout=8,
                               env=cli_env(bin_path), **popup_kwargs())
            if r.returncode == 0 and r.stdout.strip():
                cli["version"] = sanitize_message(r.stdout.strip().splitlines()[-1])
        except (OSError, subprocess.SubprocessError):
            pass
        auth = auth_status(bin_path)
    except DoubaoBinEnvError as exc:
        auth = {"state": "env_invalid", "returncode": -1, "message": sanitize_message(str(exc))}
    except FileNotFoundError as exc:
        auth = {"state": "cli_missing", "returncode": -1, "message": sanitize_message(str(exc))}
    mem_gb = _system_ram_gb()
    rec_pool = 2 if mem_gb < 6 else (3 if mem_gb < 12 else 5)
    ready = bool(cli and auth.get("state") == "logged_in")
    return {
        "project": str(pdir), "git_repo": is_git_repo(pdir), "session": "desktop" if desktop["session"] else "terminal",
        "desktop": desktop, "python": python, "node": node, "cli": cli, "auth": auth,
        "ram_gb": mem_gb, "recommended_max_workers": rec_pool, "ready": ready, "presets": MODEL_PRESETS,
    }

# doctor exit codes (kept in sync with SKILL.md / README.md):
# 0 ready · 1 CLI missing · 2 not logged in (login_required / login incomplete)
# 3 login state unknown · 4 explicit CLI path env is invalid
def _doctor_exit_code(rep: dict[str, Any]) -> int:
    if rep.get("ready"):
        return 0
    cli = rep.get("cli")
    state = str((rep.get("auth") or {}).get("state") or "")
    if not cli:
        return 4 if state == "env_invalid" else 1
    if state == "login_required":
        return 2
    return 3

def _fmt_doctor(rep: dict[str, Any]) -> str:
    d, py, nd, cli, auth = rep["desktop"], rep["python"], rep["node"], rep["cli"], rep["auth"]
    state = str(auth.get("state") or "")
    lines = ["Hive Mode Doctor", "----------------"]
    lines.append(f"运行环境：{'豆包桌面版（助手沙箱会话）' if rep['session'] == 'desktop' else '系统终端 / 独立 CLI'}")
    if d.get("installed"):
        ver = f" {d['version']}" if d.get("version") else ""
        lines.append(f"豆包桌面版：已安装{ver}（{d.get('app_dir')}）")
    else:
        lines.append("豆包桌面版：未检测到（不影响独立 CLI 使用）")
    if d.get("user_data"):
        lines.append(f"桌面数据：{d['user_data']}")
    roots = d.get("skill_roots") or []
    lines.append(f"技能目录：{roots[0] if roots else SKILL_DIR}" + (" 等 %d 处" % len(roots) if len(roots) > 1 else ""))
    lines.append(f"Python：{py['version']}（{py['path']}）{' [桌面版内置]' if py.get('bundled_in_desktop') else ''}")
    if nd:
        lines.append(f"Node.js：{nd['version']}（{'桌面版内置' if nd['source'] == 'desktop' else '系统'}，用于自动安装 CLI）")
    else:
        lines.append("Node.js：未检测到（自动安装 CLI 需要桌面版内置 Node.js 18+ 或系统 Node.js 18+）")
    if cli:
        src_label = {"native": "原生运行时", "env": "环境变量指定"}.get(str(cli.get("source") or ""), "PATH")
        lines.append(f"Doubao CLI：{cli.get('version') or '已发现'}（{cli['path']}，{src_label}）")
        if state == "logged_in":
            lines.append("登录状态：已登录")
        elif state == "login_required":
            lines.append(f"登录状态：未登录（{sanitize_message(auth.get('message')) or '请运行 hive login 扫码'}）")
        else:
            lines.append(f"登录状态：无法确认（{sanitize_message(auth.get('message')) or 'auth 探测失败，请检查网络后重试'}）")
    else:
        if state == "env_invalid":
            lines.append(f"Doubao CLI：配置无效（{sanitize_message(auth.get('message')) or '请检查 HIVE_DOUBAO_BIN 等环境变量'}）")
        else:
            lines.append("Doubao CLI：未安装（运行 `hive doctor --fix` 可复用桌面版自带 Node.js 自动安装）")
    lines.append(f"系统内存：{rep['ram_gb']} GiB | Recommended max_workers: {rep['recommended_max_workers']}")
    lines.append(f"Git 仓库：{rep['git_repo']} ({rep['project']})")
    lines.append("模型分工预设:")
    for k, v in rep["presets"].items():
        lines.append(f"  - {k:<9}: Worker={v['worker_model']} | FastVerify={v['verifier_model']} | FinalAudit={v['final_verifier_model']}")
    code = _doctor_exit_code(rep)
    status_map = {
        0: "就绪，可执行 `hive run`",
        1: "未安装 Doubao CLI，请运行 `hive doctor --fix`",
        2: "未登录，请运行 `hive login` 扫码",
        3: "登录态无法确认，请检查网络后重新运行 `hive doctor`",
        4: "CLI 路径配置无效，请修正 HIVE_DOUBAO_BIN / DOUBAO_BIN / DOUBAO_EXE",
    }
    lines.append(f"状态：{status_map[code]}")
    return "\n".join(lines)

def _run_login_flow(timeout_sec: int, out=None) -> bool:
    """Interactive QR login. `out` receives human-readable/QR lines (stderr when --json is used)."""
    out = out or sys.stdout

    def emit(text: str = "") -> None:
        try:
            print(text, file=out, flush=True)
        except Exception:
            pass

    try:
        bin_path = find_doubao_bin()
    except (FileNotFoundError, DoubaoBinEnvError) as exc:
        print(exc, file=sys.stderr)
        return False
    st = auth_status(bin_path)
    if st["state"] == "logged_in":
        emit(f"豆包 CLI 已登录：{bin_path}")
        return True
    emit(f"豆包 CLI 尚未登录（{bin_path}），正在请求登录二维码…")

    def on_qr(path: str) -> None:
        emit(f"QR_IMAGE={path}")
        emit(f"HIVE_LOGIN_QR={path}")

    def on_line(text: str) -> None:
        if text and not text.startswith("QR_IMAGE="):
            emit(text)

    res = login_with_qr(bin_path, timeout_sec=timeout_sec, on_qr=on_qr, on_line=on_line)
    if res["ok"]:
        emit("登录成功，豆包 CLI 已就绪。")
        return True
    print(f"登录未完成：{res.get('message') or res.get('state')}", file=sys.stderr)
    return False

def _collect_and_print_doctor(pdir: Path, as_json: bool) -> dict[str, Any]:
    rep = _collect_doctor(pdir)
    if as_json:
        # ASCII-escaped JSON is valid regardless of the console code page.
        print(json.dumps(rep, ensure_ascii=True, indent=2), flush=True)
    else:
        print(_fmt_doctor(rep), flush=True)
    return rep

def cmd_doctor(args: argparse.Namespace) -> None:
    pdir = Path(args.project).resolve()
    as_json = bool(getattr(args, "json", False))
    progress_stream = sys.stderr if as_json else sys.stdout

    def say(msg: str) -> None:
        try:
            print(msg, file=progress_stream, flush=True)
        except Exception:
            pass

    if getattr(args, "fix", False):
        try:
            find_doubao_bin()
        except DoubaoBinEnvError as exc:
            # Explicit configuration is broken: report it and never trigger an automatic install.
            print(f"[hive] {exc}", file=sys.stderr, flush=True)
            rep = _collect_and_print_doctor(pdir, as_json)
            sys.exit(_doctor_exit_code(rep))
        except FileNotFoundError:
            say("[hive] 未检测到 Doubao CLI，尝试复用豆包桌面版自带 Node.js 自动安装…")
            res = bootstrap_doubao_cli(progress=(None if as_json else say))
            say(f"[hive] {res['message']}")
    if getattr(args, "login", False):
        if not as_json:
            # Text mode: login interaction happens before the single final report.
            pre = _collect_doctor(pdir)
            if pre["cli"] is not None and not pre["ready"]:
                _run_login_flow(getattr(args, "timeout", 300), out=sys.stdout)
        else:
            # JSON mode: keep stdout machine-readable; login prompts and QR lines go to stderr.
            pre = _collect_doctor(pdir)
            if pre["cli"] is not None and not pre["ready"]:
                _run_login_flow(getattr(args, "timeout", 300), out=sys.stderr)
    rep = _collect_and_print_doctor(pdir, as_json)
    sys.exit(_doctor_exit_code(rep))

def cmd_login(args: argparse.Namespace) -> None:
    if not _run_login_flow(getattr(args, "timeout", 300)):
        sys.exit(2)

def _ensure_backend() -> None:
    """Make sure a usable, logged-in Doubao CLI exists before dispatching workers."""
    try:
        bin_path = find_doubao_bin()
    except DoubaoBinEnvError as exc:
        sys.exit(f"[hive] {exc}\n[hive] 不执行自动安装：请先修正或清空该环境变量，再重新运行。")
    except FileNotFoundError as exc:
        print("[hive] 未检测到 Doubao CLI，尝试复用豆包桌面版自带 Node.js 自动安装…", flush=True)
        res = bootstrap_doubao_cli(progress=lambda m: print(f"[hive] {m}", flush=True))
        if not res["ok"]:
            sys.exit(f"{exc}\n[hive] 自动安装失败：{res['message']}\n[hive] 可执行 `hive doctor --fix` 重试，或手动 `npm install -g {NPM_PACKAGE_SPEC}` 后重跑。")
        bin_path = res["path"]
    # Pin the resolved binary for this process so the guard and every later dispatch use the same executable.
    os.environ["HIVE_DOUBAO_BIN"] = bin_path
    st = auth_status(bin_path)
    if st["state"] == "login_required":
        sys.exit("Doubao CLI 尚未登录：请先运行 `hive login`（豆包对话中可由助手执行并把二维码图片展示给你扫码），登录成功后再运行 `hive run`。")
    if st["state"] != "logged_in":
        sys.exit(f"无法确认 Doubao CLI 登录状态（{st.get('message') or 'auth 探测失败'}）：请检查网络后重试，或运行 `hive doctor` 查看详情。")

def _install_dashboard(dest: Path) -> None:
    checked_file(dest)
    src = SKILL_DIR / "dashboard.html"
    if not src.is_file():
        sys.exit("插件缺少 dashboard.html，请重新安装")
    if not dest.exists() or dest.read_bytes() != src.read_bytes():
        shutil.copyfile(src, dest)

def cmd_init(args: argparse.Namespace) -> None:
    pdir = Path(args.project).resolve()
    paths = hive_paths(pdir)
    for k in ("base", "worktrees", "logs"): paths[k].mkdir(parents=True, exist_ok=True)
    ensure_git_exclude(pdir)
    _install_dashboard(paths["dashboard"])
    if not paths["board"].exists():
        append_board(pdir, "@coordinator", "init", "蜂巢已初始化，等待任务。", ["@all"])
    if not paths["state"].exists():
        pr = effective_config(pdir, read_object(paths["plan"]))
        save_state(pdir, {
            "project": str(pdir), "goal": "", "status": "initialized", **pr,
            "est_cost": 0.0, "credits_used": 0.0, "total_calls": 0, "credits_by_model": {},
            "billing_entries": [], "budget_used": 0.0, "billed_calls": 0,
            "cross_verify_status": "pending" if pr.get("cross_verify") else "disabled",
            "members": {
                "@coordinator": {"role": "coordinator", "status": "active", "model": pr["final_verifier_model"]},
                "@verifier": {"role": "verifier", "status": "idle", "model": pr["verifier_model"]},
                "@monitor": {"role": "monitor", "status": "watching", "model": "builtin"},
            }, "tasks": {}, "lanes": {},
        })
    print(f"Initialized Hive v2 at {paths['base']}")

def cmd_post(args: argparse.Namespace) -> None:
    pdir = Path(args.project).resolve()
    mentions = [m.strip() for m in args.to.split(",") if m.strip()] if args.to else ["@all"]
    print(json.dumps(append_board(pdir, args.sender, args.type, args.message, mentions, args.task), ensure_ascii=False))

def cmd_spawn(args: argparse.Namespace) -> None:
    pdir = Path(args.project).resolve()
    task_obj = {
        "id": args.id or "D" + uuid.uuid4().hex[:12],
        "worker": args.worker if args.worker.startswith("@") else f"@{args.worker}",
        "title": args.title, "instructions": args.instructions,
        "owned_paths": [x.strip() for x in args.owned.split(",") if x.strip()] if args.owned else [],
        "forbidden_paths": [x.strip() for x in args.forbidden.split(",") if x.strip()] if args.forbidden else [],
        "depends_on": [x.strip() for x in args.depends.split(",") if x.strip()] if args.depends else [],
    }
    if getattr(args, "step", None):
        if any(not step.strip() for step in args.step):
            raise ValueError("轻量分步内容不能为空")
        task_obj["steps"] = args.step
    enqueue_spawn(pdir, task_obj)
    print(json.dumps({"queued": True, "task": task_obj}, ensure_ascii=False))

def cmd_run(args: argparse.Namespace, resume: bool = False) -> None:
    pdir = Path(args.project).resolve()
    plan_path = Path(args.plan).resolve() if getattr(args, "plan", None) else hive_paths(pdir)["plan"]
    if not plan_path.exists(): sys.exit(f"Plan not found: {plan_path}")
    if not getattr(args, "dry_run", False):
        _ensure_backend()
    cmd_init(argparse.Namespace(project=str(pdir)))
    live = _probe_server(pdir)
    if live:
        print(f"HIVE_DASHBOARD_URL={live['url']}", flush=True)
    sys.exit(run_hive_plan(pdir, plan_path, getattr(args, "preset", None), getattr(args, "worker_model", None),
                           getattr(args, "verifier_model", None), getattr(args, "effort", None),
                           getattr(args, "max_workers", None), getattr(args, "no_worktree", False),
                           getattr(args, "no_verify", False), getattr(args, "dry_run", False), resume, light_steps=getattr(args, "light_steps", None)))

@contextmanager
def _project_snapshot(pdir: Path) -> Iterator[tuple[dict[str, Any], bool]]:
    """The runner holds project_lock from before loading the plan through its final save."""
    with ExitStack() as stack:
        try:
            stack.enter_context(project_lock(pdir))
        except TimeoutError:
            yield load_state(pdir), False
            return
        st = load_state(pdir)
        if st.get("status") == "running":
            reason = "调度器已中断，已暂停任务。请检查工作区和账单后续跑。"
            st.update(status="paused", last_error=reason, finished_at=now_iso(), reserved_cost=0.0)
            for task in st.get("tasks", {}).values():
                if task.get("status") in ("running", "verifying", "reworking"):
                    task["status"] = "paused"
            for member in st.get("members", {}).values():
                if member.get("status") in ("working", "verifying", "reworking", "cross-verifying",
                                             "answering", "coordinating", "watching"):
                    member["status"] = "paused"
            save_state(pdir, st)
            append_board(pdir, "@monitor", "alert", reason, ["@coordinator", "@owner"])
        yield st, True


def _live_state(pdir: Path) -> dict[str, Any]:
    st = load_state(pdir)
    if st.get("status") == "running":
        with _project_snapshot(pdir) as (st, _):
            return st
    return st


def render_board(pdir: Path) -> str:
    st, posts = _live_state(pdir), read_board(pdir, limit=20)
    tasks = st.get("tasks", {})
    done = sum(1 for t in tasks.values() if t.get("status") == "done")
    lines = [
        f"=== HIVE SWARM v2 ({st.get('status','unknown')}) | {done}/{len(tasks)} | Preset: {st.get('preset','-')} ===",
        f"Goal: {st.get('goal','-')} | Pool: {st.get('max_workers','-')} | Worker: {st.get('worker_model','-')} | FinalAudit: {st.get('final_verifier_model','-')}",
        "\n[ROSTER]",
    ]
    for name, info in st.get("members", {}).items():
        lines.append(f"  {name:<16} role={info.get('role','-'):<11} status={info.get('status','-'):<11} rw={info.get('reworks',0)} {info.get('elapsed',0)}s")
    lines.append("\n[LIVE BOARD]")
    for e in posts:
        msg = e.get("message", "").replace("\n", " ")[:100]
        lines.append(f"  #{e.get('seq',0):<3} {e.get('ts','')[11:19]} {e.get('from',''):<14} -> {','.join(e.get('to',[])):<16} [{e.get('type','')}] {msg}")
    return "\n".join(lines)

def _enrich_state_for_view(st: dict[str, Any]) -> dict[str, Any]:
    """Attach inferred colonies and 0-token plan lint for both new and legacy snapshots."""
    tasks = st.get("tasks")
    if isinstance(tasks, dict) and tasks:
        out = dict(st)
        enriched: dict[str, Any] = {}
        for tid, t in tasks.items():
            if isinstance(t, dict) and (not t.get("colony") or not t.get("colony_kind")):
                enriched[tid] = {**t, **infer_colony(t)}
            else:
                enriched[tid] = t
        out["tasks"] = enriched
        if not out.get("colonies"):
            out["colonies"] = build_colonies(enriched)
        if not out.get("plan_lint"):
            out["plan_lint"] = analyze_plan(enriched, int(out.get("max_workers") or 3), bool(out.get("cross_verify")), bool(out.get("light_steps")))
        return out
    return st

def cmd_lint(args: argparse.Namespace) -> None:
    pdir = Path(args.project).resolve()
    plan_path = Path(args.plan).resolve() if getattr(args, "plan", None) else hive_paths(pdir)["plan"]
    if not plan_path.exists():
        sys.exit(f"Plan not found: {plan_path}")
    plan = read_object(plan_path)
    cfg = effective_config(pdir, plan)
    report = analyze_plan(plan.get("tasks") or [], int(cfg["max_workers"]), bool(cfg["cross_verify"]), bool(cfg["light_steps"]))
    if getattr(args, "json", False):
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    print(f"Hive Plan Lint | 评级: {report['grade_label']} ({report['score']}/100) | 任务: {report['task_count']} | 最大并行度: {report['max_parallel']} | 建议并发: {report['recommended_workers']}")
    if report["colony_counts"]:
        print("分工巢穴: " + " · ".join(f"{k}({v})" for k, v in report["colony_counts"].items()))
    if not report["warnings"]:
        print("体检通过：未发现路径重叠、过度拆分或串行瓶颈。")
    for w in report["warnings"]:
        print(f"- [{w['severity'].upper()}] {w['message']}")

def cmd_board(args: argparse.Namespace) -> None:
    pdir = Path(args.project).resolve()
    if not args.watch: print(render_board(pdir)); return
    try:
        while True: os.system("cls" if os.name == "nt" else "clear"); print(render_board(pdir)); time.sleep(args.interval)
    except KeyboardInterrupt: pass

def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), *args], stdin=subprocess.DEVNULL,
                          capture_output=True, encoding="utf-8", errors="replace")


def _hive_branch(branch: Any) -> bool:
    return isinstance(branch, str) and bool(re.fullmatch(r"hive/[\w-]+", branch))


def _merge_blocker(state: dict[str, Any]) -> str:
    if state.get("dry_run"):
        return "模拟运行不能合并"
    if not state.get("tasks"):
        return "没有通过审核的任务"
    if state.get("status") != "completed" or any(t.get("status") != "done" for t in state.get("tasks", {}).values()):
        return "项目尚未全部通过，请检查失败或暂停的任务后续跑"
    cross_status = state.get("cross_verify_status")
    if (state.get("cross_verify") or cross_status not in (None, "disabled")) and cross_status != "passed":
        return "交叉核验未通过，禁止合并"
    if state.get("final_audit") != "completed" or state.get("final_audit_verdict") != "PASS":
        return "缺少有效的终审 PASS，请使用 hive resume 重新审核"
    return ""


def preflight_merge_conflicts(pdir: Path) -> dict[str, Any]:
    ready, conflicts = [], []
    result = {"ok": False, "ready": ready, "conflicts": conflicts}
    if not is_git_repo(pdir):
        return {**result, "error": "当前项目不是 Git 仓库"}
    head = _git(pdir, "rev-parse", "--verify", "HEAD")
    if head.returncode:
        return {**result, "error": "仓库尚无初始提交"}
    dirty = _git(pdir, "status", "--porcelain", "--untracked-files=no")
    if dirty.returncode or dirty.stdout or _git(pdir, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
        return {**result, "error": "请先处理当前工作区的改动或未完成的合并"}
    # Fold each successful merge into the next probe without updating HEAD or the index.
    tree = head.stdout.strip()
    parents = [tree]
    state = load_state(pdir)
    tasks = state.get("tasks", {})
    if tasks or state.get("status") not in (None, "initialized"):
        blocker = _merge_blocker(state)
        if blocker:
            return {**result, "error": blocker}
    for tid, t in tasks.items():
        if t.get("status") != "done" or not t.get("branch") or t.get("cleaned"):
            continue
        br = t["branch"]
        if not _hive_branch(br):
            return {**result, "error": "任务分支名称无效"}
        ref = _git(pdir, "rev-parse", "--verify", "refs/heads/" + br)
        if ref.returncode:
            return {**result, "error": f"任务分支不存在：{br}"}
        oid = ref.stdout.strip()
        if state.get("audited_branches", {}).get(br) != oid:
            return {**result, "ready": [], "error": f"{br} 当前提交未经终审，请续跑后再合并"}
        if _git(pdir, "merge-base", "--is-ancestor", oid, "HEAD").returncode == 0 or oid in parents:
            continue
        if len(parents) == 1:
            args = [tree, oid]
        else:
            base = _git(pdir, "merge-base", "--all", oid, *parents)
            if base.returncode or len(base.stdout.splitlines()) != 1:
                return {**result, "error": f"{br} 缺少唯一的合并基点，请手动检查"}
            args = ["--merge-base=" + base.stdout.strip(), tree, oid]
        probe = _git(pdir, "merge-tree", "--write-tree", *args)
        item = {"task_id": tid, "branch": br, "worker": t.get("worker", ""), "oid": oid}
        if probe.returncode == 1:
            detail = " | ".join(probe.stdout.strip().splitlines()[1:5]) or "内容冲突"
            conflicts.append({**item, "detail": detail[:400]})
        elif probe.returncode or not probe.stdout.strip():
            return {**result, "error": f"无法预检 {br}，请检查 Git 版本与仓库状态。{probe.stderr[:180]}"}
        else:
            tree = probe.stdout.splitlines()[0]
            parents.append(oid)
            ready.append(item)
    return {**result, "ok": not conflicts, "head": parents[0], "tree": tree}


def _do_merge(pdir: Path) -> tuple[bool, str]:
    try:
        with project_lock(pdir):
            pf = preflight_merge_conflicts(pdir)
            if not pf["ok"]:
                return False, pf.get("error") or "合并预检发现冲突：" + "；".join(
                    f"{c['branch']}: {c['detail']}" for c in pf["conflicts"])
            merged = []
            head = pf["head"]
            for item in pf["ready"]:
                tid, br = item["task_id"], item["branch"]
                if (_git(pdir, "rev-parse", "HEAD").stdout.strip() != head or
                        _git(pdir, "rev-parse", "--verify", "refs/heads/" + br).stdout.strip() != item["oid"]):
                    return False, f"预检后分支发生变化，已停止。已合并 {len(merged)} 个分支。"
                r = _git(pdir, "merge", "--no-ff", "-m", f"Merge {br} ({tid})", item["oid"])
                if r.returncode:
                    return False, f"合并 {br} 失败，已合并 {len(merged)} 个分支。请检查 Git 状态。{r.stderr[:180]}"
                merged.append(br)
                head = _git(pdir, "rev-parse", "HEAD").stdout.strip()
                append_board(pdir, "@coordinator", "merge", f"已合并分支 {br} ({tid})", ["@all"], tid)
            return True, f"已合并 {len(merged)} 个分支。{'、'.join(merged)}"
    except TimeoutError:
        return False, "项目忙，请等运行、合并或清理结束后重试"


def _do_clean(pdir: Path, purge: bool = False, force: bool = False) -> str:
    try:
        with project_lock(pdir):
            return _clean_locked(pdir, purge, force)
    except TimeoutError:
        return "项目忙，未执行清理"


def _clean_locked(pdir: Path, purge: bool, force: bool) -> str:
    paths = hive_paths(pdir)
    state = load_state(pdir)
    preserved = []
    changed = False
    if is_git_repo(pdir):
        for tid, t in state.get("tasks", {}).items():
            br = t.get("branch")
            if not br or t.get("cleaned"):
                continue
            if not _hive_branch(br):
                preserved.append(str(tid))
                continue
            ref = "refs/heads/" + br
            if not force and _git(pdir, "merge-base", "--is-ancestor", ref, "HEAD").returncode:
                preserved.append(br)
                continue
            if t.get("worktree"):
                wt = safe_worktree(pdir, t)
                if wt is None:
                    preserved.append(br)
                    continue
                if wt.exists():
                    if _git(wt, "symbolic-ref", "-q", "HEAD").stdout.strip() != ref:
                        preserved.append(br)
                        continue
                    if not force:
                        dirty = _git(wt, "status", "--porcelain", "--ignored", "-uall")
                        if dirty.returncode or dirty.stdout:
                            preserved.append(br)
                            continue
                    flags = ["--force"] if force else []
                    if _git(pdir, "worktree", "remove", *flags, str(wt)).returncode:
                        preserved.append(br)
                        continue
            if _git(pdir, "branch", "-D" if force else "-d", "--", br).returncode:
                preserved.append(br)
                continue
            t["cleaned"] = True
            changed = True
    if changed:
        save_state(pdir, state)
    if preserved:
        return "已保留未合并、有本地改动或无法安全删除的任务：" + "、".join(preserved)
    if purge:
        root = paths["worktrees"]
        if root.is_symlink() or (root.exists() and any(root.iterdir())):
            return "仍有工作树，已跳过删除 .hive 目录。"
        if _probe_server(pdir):
            return "看板正在运行，请先执行 hive stop 再删除 .hive 目录。"
        # Keep the open lock inode stable, including on Windows.
        for path in paths["base"].iterdir():
            if path != paths["merge_lock"]:
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink()
        return "已清空 .hive 项目数据，保留项目锁。"
    return "已执行工作树和蜂巢分支清理。"

def _probe_server(pdir: Path) -> dict[str, Any] | None:
    sp = hive_paths(pdir)["server"]
    if not sp.exists():
        return None
    try:
        info = json.loads(sp.read_text(encoding="utf-8"))
        port = int(info.get("port", 0))
        if port <= 0:
            return None
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f"http://{LOOPBACK}:{port}/api/health", timeout=0.6) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            if (data.get("ok") and Path(data.get("project_root", "")).resolve() == pdir
                    and data.get("pid") == info.get("pid") and int(info["pid"]) > 1):
                info["url"] = f"http://{LOOPBACK}:{port}/dashboard.html"
                return info
    except Exception:
        pass
    return None

def _write_server_info(pdir: Path, port: int, pid: int) -> dict[str, Any]:
    sp = hive_paths(pdir)["server"]
    info = {"url": f"http://{LOOPBACK}:{port}/dashboard.html", "port": port, "pid": pid,
            "project_root": os.path.realpath(str(pdir)), "started_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    write_json(sp, info)
    return info

def cmd_stop(args: argparse.Namespace) -> None:
    pdir = Path(args.project).resolve()
    _live_state(pdir)
    info = _probe_server(pdir)
    if not info:
        print("No live hive serve instance for this project.")
        return
    pid = int(info.get("pid", 0))
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            os.kill(pid, signal.SIGTERM)
        hive_paths(pdir)["server"].unlink(missing_ok=True)
        print(f"Stopped hive serve (PID {pid}, port {info.get('port')}).")
    except Exception as exc:
        print(f"Failed to stop PID {pid}: {exc}")

def validate_config(body: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    name = body.get("preset", "custom")
    if not isinstance(name, str) or name not in (*MODEL_PRESETS, "custom"):
        raise ValueError("未知的模型预设")
    pool = body.get("max_workers", current["max_workers"])
    if type(pool) is not int or not 1 <= pool <= 5:
        raise ValueError("并发数必须是 1 到 5 的整数")
    if type(body.get("save_global", False)) is not bool:
        raise ValueError("全局默认选项必须为布尔值")
    bc = validate_budget(body.get("budget_cap", current.get("budget_cap", 0.0)))
    if "free_quota" in body:
        raise ValueError("已停用免费额度余额，请刷新看板并按账单核对实扣积分")
    light_steps = body.get("light_steps", current.get("light_steps", False))
    if type(light_steps) is not bool:
        raise ValueError("轻量分步开关必须为布尔值")
    if "cross_verify" in body and type(body["cross_verify"]) is not bool:
        raise ValueError("多线并行蜂巢开关必须为布尔值")
    was_cross = current.get("cross_verify") is True
    cross = bool(body.get("cross_verify", was_cross))
    if cross and body.get("cross_verify_ack", was_cross and current.get("cross_verify_ack")) is not True:
        raise ValueError("多线交叉核验可能增加调用次数和积分消耗，请先阅读提示并二次确认")
    lc_raw = body.get("lane_count", current.get("lane_count", DEFAULT_LANE_COUNT))
    if cross:
        if type(lc_raw) is not int or not 2 <= lc_raw <= 4:
            raise ValueError("多线并行工作流数量必须是 2 到 4 的整数")
        lane_count = lc_raw
    else:
        lane_count = 1
    models = {m["id"]: m["efforts"] for m in list_available_models(MODEL_CATALOG)}
    base = MODEL_PRESETS.get(name, current)
    cfg = {"preset": name, "max_workers": pool, "budget_cap": bc, "cross_verify_ack": cross,
           "cross_verify": cross, "lane_count": lane_count, "light_steps": light_steps,
           "final_audit_timeout_sec": current.get("final_audit_timeout_sec", DEFAULT_FINAL_AUDIT_TIMEOUT_SEC)}
    for role, label in (("worker", "执行"), ("verifier", "验收"), ("final_verifier", "终审")):
        mk, ek = role + "_model", role + "_effort"
        model, effort = body.get(mk, base[mk]), body.get(ek, base[ek])
        if not isinstance(model, str) or model not in models:
            raise ValueError(f"{label}模型不可用，请重新选择")
        if effort not in models[model]:
            raise ValueError(f"{label}模型不支持当前推理强度，请重新选择")
        cfg[mk], cfg[ek] = model, effort
        if model != base[mk] or effort != base[ek]:
            cfg["preset"] = "custom"
    return cfg

def cmd_serve(args: argparse.Namespace) -> None:
    pdir = Path(args.project).resolve()
    paths = hive_paths(pdir)
    if not 0 <= args.port <= 65535: sys.exit("端口必须在 0 到 65535 之间")
    if not paths["state"].exists() or not paths["board"].exists():
        cmd_init(argparse.Namespace(project=str(pdir)))
    else:
        _install_dashboard(paths["dashboard"])
    _live_state(pdir)
    live = _probe_server(pdir)
    if live:
        print(f"HIVE_DASHBOARD_URL={live['url']}", flush=True)
        print(f"Hive Interactive Console (reused): {live['url']}", flush=True)
        if getattr(args, "open", False):
            try: webbrowser.open(live["url"])
            except Exception: pass
        return
    if getattr(args, "daemon", False):
        log_f = paths["base"] / "serve.log"
        cmd = [sys.executable, str(Path(__file__).resolve()), "serve", "-p", str(pdir), "--port", str(args.port)]
        env = os.environ.copy(); env["PYTHONUTF8"] = "1"; env["PYTHONIOENCODING"] = "utf-8"
        with checked_file(log_f).open("ab") as lf:
            pkw: dict[str, Any] = {"cwd": str(pdir), "env": env, "stdin": subprocess.DEVNULL, "stdout": lf, "stderr": subprocess.STDOUT, "close_fds": True}
            if os.name == "nt":
                pkw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
            else:
                pkw["start_new_session"] = True
            subprocess.Popen(cmd, **pkw)
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            live = _probe_server(pdir)
            if live:
                print(f"HIVE_DASHBOARD_URL={live['url']}", flush=True)
                print(f"Hive Interactive Console (daemon PID {live['pid']}): {live['url']}", flush=True)
                if getattr(args, "open", False):
                    try: webbrowser.open(live["url"])
                    except Exception: pass
                return
            time.sleep(0.15)
        sys.exit(f"Failed to start hive serve daemon; check {log_f}")
    port = args.port
    api_lock = threading.Lock()
    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *ha: Any, **hk: Any) -> None:
            super().__init__(*ha, directory=str(paths["base"]), **hk)
        def log_message(self, fmt: str, *ha: Any) -> None: pass
        def _json(self, code: int, obj: Any) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code); self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
        def _local(self) -> bool:
            host = self.headers.get("Host", "").lower()
            origin = self.headers.get("Origin")
            return (host.split(":")[0] in ("localhost", LOOPBACK)
                    and (origin is None or origin == "http://" + host))

        def end_headers(self) -> None:
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            super().end_headers()

        def do_HEAD(self) -> None:
            self.send_error(405)

        def do_GET(self) -> None:
            if not self._local():
                return self._json(403, {"error": "仅允许本机同源请求"})
            try:
                self._get()
            except (ValueError, OSError, subprocess.SubprocessError):
                self._json(500, {"error": "读取失败，请检查项目文件和权限"})

        def _get(self) -> None:
            u = urlparse(self.path)
            if u.path == "/api/health":
                return self._json(200, {"ok": True, "pid": os.getpid(), "project_root": os.path.realpath(str(pdir)), "port": port})
            if u.path == "/api/config":
                with api_lock:
                    cur = effective_config(pdir, read_object(paths["plan"]))
                mem = _system_ram_gb()
                user_config = load_user_config()
                user_config.pop("free_quota", None)
                return self._json(200, {"ok": True, "presets": MODEL_PRESETS, "current": cur,
                                        "catalog": list_available_models(MODEL_CATALOG),
                                        "global_config": user_config, "ram_gb": mem,
                                        "recommended_max_workers": 2 if mem < 6 else (3 if mem < 12 else 5)})
            if u.path == "/api/log":
                w = parse_qs(u.query).get("worker", [""])[0].lstrip("@")
                stems = [f"wake_{_file_slug(w)}_seq"]
                if w == "verifier":
                    stems.extend(("verifier_", "final_audit_"))
                for task in load_state(pdir).get("tasks", {}).values():
                    if task.get("worker") == "@" + w:
                        slug = _file_slug(f"{task['id']}-{w}")
                        stems.append(f"worker_{slug}_try")
                logs = [p for p in paths["logs"].glob("*.log")
                        if w and p.name.startswith(tuple(stems)) and not p.is_symlink() and p.is_file()]
                logs.sort(key=lambda x: x.stat().st_mtime, reverse=True)
                txt = "暂无日志"
                if logs:
                    with logs[0].open("rb") as f:
                        f.seek(max(0, os.fstat(f.fileno()).st_size - 24000))
                        txt = f.read(24000).decode("utf-8", errors="replace")[-6000:]
                return self._json(200, {"file": logs[0].name if logs else "", "text": txt})
            if u.path == "/api/merge_preflight":
                return self._json(200, preflight_merge_conflicts(pdir))
            if u.path == "/api/control":
                return self._json(200, {"ok": True, "control": load_control(pdir)})
            if u.path == "/api/diff":
                tid = parse_qs(u.query).get("task", [""])[0].strip()
                st = _live_state(pdir)
                if "billing_entries" not in st:
                    refresh_billing(st)
                t = st.get("tasks", {}).get(tid)
                if not t: return self._json(404, {"error": "任务不存在"})
                wt = safe_worktree(pdir, t)
                files = t.get("changed_files") or (get_changed_files(wt) if wt and wt.exists() else [])
                diff = t.get("diff_preview") or (get_diff_preview(wt) if wt and wt.exists() else "")
                return self._json(200, {"ok": True, "task_id": tid, "worker": t.get("worker", ""), "status": t.get("status", ""),
                    "changed_files": files, "diff_preview": diff, "verify_report": t.get("verify_report", ""),
                    "est_cost": t.get("est_cost", 0.0), "credits_used": t.get("credits_used", 0.0),
                    "billed_calls": t.get("billed_calls", 0), "pending_calls": t.get("pending_calls", 0),
                    "last_error_kind": t.get("last_error_kind", "")})
            if u.path.startswith("/assets/avatars/"):
                name = u.path[len("/assets/avatars/"):]
                allowed = {f"{m}.{e}" for m in ("deepseek", "kimi", "qwen", "glm", "doubao") for e in ("png", "webp", "jpg")}
                if name not in allowed: return self._json(404, {"error": "头像资源不存在"})
                av_dir = SKILL_DIR / "assets" / "avatars"
                fp = av_dir / name
                if fp.resolve() != fp or fp.is_symlink() or not fp.is_file():
                    return self._json(404, {"error": "头像尚未生成"})
                ctype = {"png": "image/png", "webp": "image/webp", "jpg": "image/jpeg"}[name.rsplit(".", 1)[1]]
                raw = fp.read_bytes()
                self.send_response(200); self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-cache"); self.send_header("Content-Length", str(len(raw)))
                self.end_headers(); self.wfile.write(raw); return
            if u.path == "/":
                self.path = "/dashboard.html"
            elif u.path not in ("/dashboard.html", "/state.json", "/board.jsonl"):
                return self._json(404, {"error": "页面不存在"})
            if Path(self.translate_path(self.path)).is_symlink():
                return self._json(403, {"error": "不支持符号链接"})
            if u.path == "/state.json":
                st = _live_state(pdir)
                if "billing_entries" not in st:
                    refresh_billing(st)
                return self._json(200, _enrich_state_for_view(st))
            return super().do_GET()

        def do_POST(self) -> None:
            if not self._local() or self.headers.get_content_type() != "application/json":
                return self._json(403, {"error": "仅允许本机同源 JSON 请求"})
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if not 0 < n <= 1048576:
                    raise ValueError("请求为空或超过 1 MiB")
                body = json.loads(self.rfile.read(n))
                if not isinstance(body, dict):
                    raise ValueError("请求必须是 JSON 对象")
                self._post(body)
            except (json.JSONDecodeError, UnicodeError):
                self._json(400, {"error": "JSON 格式错误，请检查请求或项目计划"})
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
            except OSError:
                self._json(500, {"error": "写入失败，请检查目录权限并重新加载配置"})

        def _post(self, body: dict[str, Any]) -> None:
            if self.path == "/api/config":
                with api_lock, _project_snapshot(pdir) as (st, writable):
                    if not writable and st.get("status") != "running":
                        return self._json(409, {"error": "项目正在启动或执行其他操作，请稍后重试"})
                    plan = read_object(paths["plan"])
                    cfg = validate_config(body, effective_config(pdir, plan))
                    if paths["plan"].exists():
                        plan.update(cfg)
                        plan.pop("effort", None)
                        plan.pop("free_quota", None)
                        write_json(paths["plan"], plan)
                    write_json(paths["config"], cfg)
                    if body.get("save_global"):
                        save_user_config(cfg)
                    if writable and st.get("status") == "initialized":
                        st.update(cfg)
                        refresh_billing(st)
                        st["cross_verify_status"] = "pending" if cfg["cross_verify"] else "disabled"
                        for member, key in (("@verifier", "verifier_model"), ("@coordinator", "final_verifier_model")):
                            if member in st.get("members", {}):
                                st["members"][member]["model"] = cfg[key]
                        save_state(pdir, st)
                    elif writable and st:
                        # Leave the models and lanes of completed tasks intact.
                        st["next_run_config"] = cfg
                        save_state(pdir, st)
                note = "配置已保存。"
                if st.get("status") != "initialized":
                    note += "模型和工作流配置将在续跑或新运行时生效，当前看板保留本次记录。"
                append_board(pdir, "@owner", "config", note + f"并发上限 {cfg['max_workers']}，工作流 {cfg['lane_count']} 条。"
                             + ("已设为全局默认。" if body.get("save_global") else ""), ["@all"])
                return self._json(200, {"ok": True, "current": cfg, "note": note})
            if self.path == "/api/billing":
                if not isinstance(body.get("id"), str) or "charged" not in body or "previous" not in body:
                    raise ValueError("缺少调用编号或核对金额")
                amount = None if body["charged"] is None else validate_charge(body["charged"])
                previous = None if body["previous"] is None else validate_charge(body["previous"])
                with api_lock, _project_snapshot(pdir) as (st, writable):
                    if not writable:
                        return self._json(409, {"error": "项目正在执行任务，请在暂停或结束后核对"})
                    entry = next((e for e in st.get("billing_entries", []) if e["id"] == body["id"]), None)
                    if entry is None or entry["charged"] != previous:
                        return self._json(409, {"error": "调用记录已变动，请关闭并重新打开账单"})
                    entry["charged"] = amount
                    refresh_billing(st)
                    save_state(pdir, st)
                    return self._json(200, {"ok": True, "credits_used": st["credits_used"]})
            if self.path == "/api/quota":
                return self._json(410, {"error": "已停用免费额度余额，请刷新看板并按账单核对实扣积分"})
            if self.path == "/api/steer":
                to, msg = body.get("to") or "@all", body.get("msg") or body.get("message")
                if not isinstance(to, str) or not isinstance(msg, str):
                    raise ValueError("指令和接收人必须是文本")
                msg = msg.strip()
                if not msg: return self._json(400, {"error": "指令不能为空"})
                st = _live_state(pdir)
                if not isinstance(body.get("wake", False), bool):
                    raise ValueError("唤醒选项必须为布尔值")
                wake = body.get("wake", False) and to != "@all"
                rec = append_board(pdir, "@owner", "steer", msg, [to], meta={"wake": wake})
                # During a run the scheduler owns state and handles mentions itself.
                if wake and st.get("status") != "running":
                    def wake_idle() -> None:
                        try:
                            with project_lock(pdir):
                                latest = load_state(pdir)
                                wake_member_for_mention(pdir, latest, api_lock, to, rec, bool(latest.get("dry_run")))
                        except TimeoutError:
                            append_board(pdir, "@monitor", "alert", "项目忙，指令已记录，未额外唤醒。", [to])
                    threading.Thread(target=wake_idle, daemon=True).start()
                return self._json(200, {"ok": True, "seq": rec["seq"]})
            if self.path == "/api/action":
                act = body.get("action")
                if act == "merge_preflight":
                    return self._json(200, preflight_merge_conflicts(pdir))
                if act == "merge":
                    ok, m = _do_merge(pdir); return self._json(200 if ok else 409, {"ok": ok, "msg": m})
                if act == "clean":
                    if body.get("force", False) is not False:
                        raise ValueError("看板仅支持安全清理，强制删除请使用命令行")
                    return self._json(200, {"ok": True, "msg": _do_clean(pdir)})
                if act in ("pause_worker", "resume_worker"):
                    w = str(body.get("worker", "")).strip()
                    if load_state(pdir).get("members", {}).get(w, {}).get("role") != "worker":
                        return self._json(400, {"error": "worker 参数无效"})
                    paused = (act == "pause_worker")
                    ctrl = set_worker_paused(pdir, w, paused)
                    append_board(pdir, "@owner", "control", f"{'暂停' if paused else '恢复'} {w} 调度", [w])
                    return self._json(200, {"ok": True, "control": ctrl, "msg": f"已{'暂停' if paused else '恢复'} {w}"})
            return self._json(404, {"error": "接口不存在"})
    class Server(http.server.ThreadingHTTPServer):
        allow_reuse_address = os.name != "nt"

    while True:
        try:
            srv = Server((LOOPBACK, port), Handler)
            port = srv.server_port
            break
        except OSError as exc:
            if port == 65535 or (exc.errno != errno.EADDRINUSE and getattr(exc, "winerror", None) != 10013):
                raise
            port += 1
    info = _write_server_info(pdir, port, os.getpid())
    print(f"HIVE_DASHBOARD_URL={info['url']}", flush=True)
    print(f"Hive Interactive Console: {info['url']}", flush=True)
    if getattr(args, "open", False):
        try: webbrowser.open(info["url"])
        except Exception: pass
    try: srv.serve_forever()
    except KeyboardInterrupt: srv.shutdown()
    finally:
        try: paths["server"].unlink(missing_ok=True)
        except OSError: pass

def main() -> None:
    # Never crash on legacy Windows code pages (e.g. GBK) when printing non-encodable characters.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError, OSError):
            pass
    ap = argparse.ArgumentParser(description="Hive Mode v2 CLI for Doubao CLI & Desktop")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("init"); sp.add_argument("-p", "--project", default="."); sp.set_defaults(fn=cmd_init)
    sp = sub.add_parser("doctor"); sp.add_argument("-p", "--project", default=".")
    sp.add_argument("--fix", action="store_true", help="CLI 缺失时复用豆包桌面版自带 Node.js 自动安装")
    sp.add_argument("--login", action="store_true", help="未登录时直接进入扫码登录流程（--json 时交互输出走 stderr）")
    sp.add_argument("--json", action="store_true", help="stdout 仅输出机器可读 JSON")
    sp.add_argument("--timeout", type=int, default=300, help="扫码登录等待秒数")
    sp.set_defaults(fn=cmd_doctor)
    sp = sub.add_parser("login"); sp.add_argument("--timeout", type=int, default=300)
    sp.add_argument("-p", "--project", default=".", help="兼容习惯用法，登录流程不需要项目目录")
    sp.set_defaults(fn=cmd_login)
    sp = sub.add_parser("merge"); sp.add_argument("-p", "--project", default=".")
    sp.set_defaults(fn=lambda a: (lambda ok, m: (print(m), sys.exit(0 if ok else 1)))(*_do_merge(Path(a.project).resolve())))
    sp = sub.add_parser("clean"); sp.add_argument("-p", "--project", default="."); sp.add_argument("--purge", action="store_true"); sp.add_argument("--force", action="store_true")
    sp.set_defaults(fn=lambda a: print(_do_clean(Path(a.project).resolve(), a.purge, a.force)))
    sp = sub.add_parser("post"); sp.add_argument("-p", "--project", default=".")
    sp.add_argument("--from", dest="sender", required=True); sp.add_argument("--to", default="@all")
    sp.add_argument("--type", default="note"); sp.add_argument("--task", default=None)
    sp.add_argument("--msg", dest="message", required=True); sp.set_defaults(fn=cmd_post)
    sp = sub.add_parser("spawn"); sp.add_argument("-p", "--project", default="."); sp.add_argument("--id", default=None)
    sp.add_argument("--worker", required=True); sp.add_argument("--title", required=True)
    sp.add_argument("--instructions", required=True); sp.add_argument("--owned", default="")
    sp.add_argument("--step", action="append", help="轻量分步的单步指令，可重复")
    sp.add_argument("--forbidden", default=""); sp.add_argument("--depends", default=""); sp.set_defaults(fn=cmd_spawn)
    for cname, rflag in [("run", False), ("resume", True)]:
        sp = sub.add_parser(cname); sp.add_argument("-p", "--project", default="."); sp.add_argument("--plan", default=None)
        sp.add_argument("--preset", choices=["balanced", "eco", "max"], default=None)
        sp.add_argument("--worker-model", default=None); sp.add_argument("--verifier-model", default=None)
        sp.add_argument("--effort", default=None); sp.add_argument("--max-workers", type=int, choices=range(1, 6), default=None)
        sp.add_argument("--no-worktree", action="store_true"); sp.add_argument("--no-verify", action="store_true")
        sp.add_argument("--light-steps", action=argparse.BooleanOptionalAction, help="轻量分步执行计划中的 steps")
        sp.add_argument("--dry-run", action="store_true"); sp.set_defaults(fn=lambda a, rf=rflag: cmd_run(a, rf))
    sp = sub.add_parser("lint"); sp.add_argument("-p", "--project", default="."); sp.add_argument("--plan", default=None)
    sp.add_argument("--json", action="store_true"); sp.set_defaults(fn=cmd_lint)
    sp = sub.add_parser("board"); sp.add_argument("-p", "--project", default=".")
    sp.add_argument("--watch", action="store_true"); sp.add_argument("--interval", type=float, default=2.0); sp.set_defaults(fn=cmd_board)
    sp = sub.add_parser("serve"); sp.add_argument("-p", "--project", default="."); sp.add_argument("--port", type=int, default=8765)
    sp.add_argument("--daemon", action="store_true"); sp.add_argument("--open", action="store_true"); sp.set_defaults(fn=cmd_serve)
    sp = sub.add_parser("stop"); sp.add_argument("-p", "--project", default="."); sp.set_defaults(fn=cmd_stop)
    args = ap.parse_args()
    try:
        args.fn(args)
    except (ValueError, TimeoutError) as exc:
        sys.exit(str(exc))

if __name__ == "__main__":
    main()
