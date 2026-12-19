#!/usr/bin/env python3
"""v2 Hive CLI: init, doctor, run, resume, spawn, post, board, merge, clean, interactive serve."""
from __future__ import annotations
import argparse, errno, http.server, json, os, shutil, signal, subprocess, sys, threading, time, urllib.request, webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from hive_board import (
    MODEL_CATALOG, MODEL_PRESETS, SKILL_DIR, append_board, enqueue_spawn,
    ensure_git_exclude, hive_paths, is_git_repo, load_state, load_user_config, read_board, effective_config, read_object, write_json, save_state, save_user_config,
)
from hive_doubao import find_doubao_bin, list_available_models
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

def cmd_doctor(args: argparse.Namespace) -> None:
    pdir = Path(args.project).resolve()
    mem_gb = _system_ram_gb()
    rec_pool = 2 if mem_gb < 6 else (3 if mem_gb < 12 else 5)
    try:
        print(f"Doubao CLI : {find_doubao_bin()}")
    except FileNotFoundError as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)
    print(f"System RAM : {mem_gb} GiB | Recommended max_workers: {rec_pool}")
    print(f"Git repo   : {is_git_repo(pdir)} ({pdir})")
    print("Model Presets (Dec 2026 cost-optimized):")
    for k, v in MODEL_PRESETS.items():
        print(f"  - {k:<9}: Worker={v['worker_model']} | FastVerify={v['verifier_model']} | FinalAudit={v['final_verifier_model']}")

def _install_dashboard(dest: Path) -> None:
    if dest.is_symlink():
        sys.exit("看板目标不能是符号链接")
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
            "members": {
                "@coordinator": {"role": "coordinator", "status": "active", "model": pr["final_verifier_model"]},
                "@verifier": {"role": "verifier", "status": "idle", "model": pr["verifier_model"]},
                "@monitor": {"role": "monitor", "status": "watching", "model": "builtin"},
            }, "tasks": {},
        })
    print(f"Initialized Hive v2 at {paths['base']}")

def cmd_post(args: argparse.Namespace) -> None:
    pdir = Path(args.project).resolve()
    mentions = [m.strip() for m in args.to.split(",") if m.strip()] if args.to else ["@all"]
    print(json.dumps(append_board(pdir, args.sender, args.type, args.message, mentions, args.task), ensure_ascii=False))

def cmd_spawn(args: argparse.Namespace) -> None:
    pdir = Path(args.project).resolve()
    task_obj = {
        "id": args.id or f"D{int(time.time()) % 10000}",
        "worker": args.worker if args.worker.startswith("@") else f"@{args.worker}",
        "title": args.title, "instructions": args.instructions,
        "owned_paths": [x.strip() for x in args.owned.split(",") if x.strip()] if args.owned else [],
        "forbidden_paths": [x.strip() for x in args.forbidden.split(",") if x.strip()] if args.forbidden else [],
        "depends_on": [x.strip() for x in args.depends.split(",") if x.strip()] if args.depends else [],
    }
    enqueue_spawn(pdir, task_obj)
    print(json.dumps({"queued": True, "task": task_obj}, ensure_ascii=False))

def cmd_run(args: argparse.Namespace, resume: bool = False) -> None:
    pdir = Path(args.project).resolve()
    plan_path = Path(args.plan).resolve() if getattr(args, "plan", None) else hive_paths(pdir)["plan"]
    if not plan_path.exists(): sys.exit(f"Plan not found: {plan_path}")
    cmd_init(argparse.Namespace(project=str(pdir)))
    live = _probe_server(pdir)
    if live:
        print(f"HIVE_DASHBOARD_URL={live['url']}", flush=True)
    sys.exit(run_hive_plan(pdir, plan_path, getattr(args, "preset", None), getattr(args, "worker_model", None),
                           getattr(args, "verifier_model", None), getattr(args, "effort", None),
                           getattr(args, "max_workers", None), getattr(args, "no_worktree", False),
                           getattr(args, "no_verify", False), getattr(args, "dry_run", False), resume))

def render_board(pdir: Path) -> str:
    st, posts = load_state(pdir), read_board(pdir, limit=20)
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

def cmd_board(args: argparse.Namespace) -> None:
    pdir = Path(args.project).resolve()
    if not args.watch: print(render_board(pdir)); return
    try:
        while True: os.system("cls" if os.name == "nt" else "clear"); print(render_board(pdir)); time.sleep(args.interval)
    except KeyboardInterrupt: pass

def _do_merge(pdir: Path) -> tuple[bool, str]:
    if not is_git_repo(pdir): return False, "当前项目不是 Git 仓库。"
    merged = []
    for tid, t in load_state(pdir).get("tasks", {}).items():
        if t.get("status") != "done" or not t.get("branch"): continue
        br = t["branch"]
        r = subprocess.run(["git", "-C", str(pdir), "merge", "--no-ff", br, "-m", f"Merge {br} ({tid})"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if r.returncode != 0:
            subprocess.run(["git", "-C", str(pdir), "merge", "--abort"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            return False, f"合并 {br} 失败，已尝试中止。"
        merged.append(br)
        append_board(pdir, "@coordinator", "merge", f"已合并分支 {br} ({tid})", ["@all"], tid)
    return True, f"已合并 {len(merged)} 个分支。{'、'.join(merged)}"

def _do_clean(pdir: Path, purge: bool = False) -> str:
    paths = hive_paths(pdir)
    if is_git_repo(pdir):
        for t in load_state(pdir).get("tasks", {}).values():
            wt, br = t.get("worktree"), t.get("branch")
            if wt and Path(wt).exists(): subprocess.run(["git", "-C", str(pdir), "worktree", "remove", "--force", wt], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if br: subprocess.run(["git", "-C", str(pdir), "branch", "-D", br], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        subprocess.run(["git", "-C", str(pdir), "worktree", "prune"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if purge and paths["base"].exists():
        shutil.rmtree(paths["base"]); return "Purged .hive directory."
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
    models = {m["id"]: m["efforts"] for m in list_available_models(MODEL_CATALOG)}
    base = MODEL_PRESETS.get(name, current)
    cfg = {"preset": name, "max_workers": pool}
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
        with log_f.open("ab") as lf:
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
            except (ValueError, OSError):
                self._json(500, {"error": "读取失败，请检查项目文件和权限"})

        def _get(self) -> None:
            u = urlparse(self.path)
            if u.path == "/api/health":
                return self._json(200, {"ok": True, "pid": os.getpid(), "project_root": os.path.realpath(str(pdir)), "port": port})
            if u.path == "/api/config":
                with api_lock:
                    cur = effective_config(pdir, read_object(paths["plan"]))
                mem = _system_ram_gb()
                return self._json(200, {"ok": True, "presets": MODEL_PRESETS, "current": cur,
                                        "catalog": list_available_models(MODEL_CATALOG),
                                        "global_config": load_user_config(), "ram_gb": mem,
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
            if u.path == "/":
                self.path = "/dashboard.html"
            elif u.path not in ("/dashboard.html", "/state.json", "/board.jsonl"):
                return self._json(404, {"error": "页面不存在"})
            if Path(self.translate_path(self.path)).is_symlink():
                return self._json(403, {"error": "不支持符号链接"})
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
                with api_lock:
                    plan = read_object(paths["plan"])
                    cfg = validate_config(body, effective_config(pdir, plan))
                    if paths["plan"].exists():
                        plan.update(cfg)
                        plan.pop("effort", None)
                        write_json(paths["plan"], plan)
                    write_json(paths["config"], cfg)
                    if body.get("save_global"):
                        save_user_config(cfg)
                    st = load_state(pdir)
                    if st.get("status") == "initialized":
                        st.update(cfg)
                        for member, key in (("@verifier", "verifier_model"), ("@coordinator", "final_verifier_model")):
                            if member in st.get("members", {}):
                                st["members"][member]["model"] = cfg[key]
                        save_state(pdir, st)
                append_board(pdir, "@owner", "config",
                             f"已保存下次运行的模型分工，并发上限为 {cfg['max_workers']}。"
                             + ("已设为全局默认。" if body.get("save_global") else ""), ["@all"])
                return self._json(200, {"ok": True, "current": cfg})
            if self.path == "/api/steer":
                to, msg = body.get("to") or "@all", body.get("msg") or body.get("message")
                if not isinstance(to, str) or not isinstance(msg, str):
                    raise ValueError("指令和接收人必须是文本")
                msg = msg.strip()
                if not msg: return self._json(400, {"error": "指令不能为空"})
                st = load_state(pdir)
                wake = bool(body.get("wake")) and to != "@all"
                rec = append_board(pdir, "@owner", "steer", msg, [to], meta={"wake": wake})
                # During a run the scheduler owns state and handles mentions itself.
                if wake and st.get("status") != "running":
                    threading.Thread(target=wake_member_for_mention, args=(pdir, st, api_lock, to, rec, False), daemon=True).start()
                return self._json(200, {"ok": True, "seq": rec["seq"]})
            if self.path == "/api/action":
                if body.get("action") == "merge":
                    ok, m = _do_merge(pdir); return self._json(200 if ok else 409, {"ok": ok, "msg": m})
                if body.get("action") == "clean":
                    return self._json(200, {"ok": True, "msg": _do_clean(pdir, False)})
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
    ap = argparse.ArgumentParser(description="Hive Mode v2 CLI for Doubao CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in [("init", cmd_init), ("doctor", cmd_doctor)]:
        sp = sub.add_parser(name); sp.add_argument("-p", "--project", default="."); sp.set_defaults(fn=fn)
    sp = sub.add_parser("merge"); sp.add_argument("-p", "--project", default=".")
    sp.set_defaults(fn=lambda a: (lambda ok, m: (print(m), sys.exit(0 if ok else 1)))(*_do_merge(Path(a.project).resolve())))
    sp = sub.add_parser("clean"); sp.add_argument("-p", "--project", default="."); sp.add_argument("--purge", action="store_true")
    sp.set_defaults(fn=lambda a: print(_do_clean(Path(a.project).resolve(), a.purge)))
    sp = sub.add_parser("post"); sp.add_argument("-p", "--project", default=".")
    sp.add_argument("--from", dest="sender", required=True); sp.add_argument("--to", default="@all")
    sp.add_argument("--type", default="note"); sp.add_argument("--task", default=None)
    sp.add_argument("--msg", dest="message", required=True); sp.set_defaults(fn=cmd_post)
    sp = sub.add_parser("spawn"); sp.add_argument("-p", "--project", default="."); sp.add_argument("--id", default=None)
    sp.add_argument("--worker", required=True); sp.add_argument("--title", required=True)
    sp.add_argument("--instructions", required=True); sp.add_argument("--owned", default="")
    sp.add_argument("--forbidden", default=""); sp.add_argument("--depends", default=""); sp.set_defaults(fn=cmd_spawn)
    for cname, rflag in [("run", False), ("resume", True)]:
        sp = sub.add_parser(cname); sp.add_argument("-p", "--project", default="."); sp.add_argument("--plan", default=None)
        sp.add_argument("--preset", choices=["balanced", "eco", "max"], default=None)
        sp.add_argument("--worker-model", default=None); sp.add_argument("--verifier-model", default=None)
        sp.add_argument("--effort", default=None); sp.add_argument("--max-workers", type=int, choices=range(1, 6), default=None)
        sp.add_argument("--no-worktree", action="store_true"); sp.add_argument("--no-verify", action="store_true")
        sp.add_argument("--dry-run", action="store_true"); sp.set_defaults(fn=lambda a, rf=rflag: cmd_run(a, rf))
    sp = sub.add_parser("board"); sp.add_argument("-p", "--project", default=".")
    sp.add_argument("--watch", action="store_true"); sp.add_argument("--interval", type=float, default=2.0); sp.set_defaults(fn=cmd_board)
    sp = sub.add_parser("serve"); sp.add_argument("-p", "--project", default="."); sp.add_argument("--port", type=int, default=8765)
    sp.add_argument("--daemon", action="store_true"); sp.add_argument("--open", action="store_true"); sp.set_defaults(fn=cmd_serve)
    sp = sub.add_parser("stop"); sp.add_argument("-p", "--project", default="."); sp.set_defaults(fn=cmd_stop)
    args = ap.parse_args(); args.fn(args)

if __name__ == "__main__":
    main()
