import json, subprocess, sys, tempfile, threading, time, unittest, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import hive_board, hive_runner, hive_cli

def _git(cwd: Path, *args: str):
    return subprocess.run(["git", "-C", str(cwd), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)

class HiveV2GuardsTests(unittest.TestCase):
    def test_error_classification_and_backoff(self):
        self.assertEqual(hive_runner.classify_call_error("", "HTTP 401 unauthorized"), "fatal")
        self.assertEqual(hive_runner.classify_call_error("invalid api key", ""), "fatal")
        self.assertEqual(hive_runner.classify_call_error("", "HTTP 429 rate limit exceeded"), "transient")
        self.assertEqual(hive_runner.classify_call_error("connection timeout", ""), "transient")
        self.assertEqual(hive_runner.classify_call_error("syntax error in foo.py", ""), "execution")
        b1, b2, b5 = hive_runner._backoff_seconds(1), hive_runner._backoff_seconds(2), hive_runner._backoff_seconds(5)
        self.assertGreaterEqual(b1, 1.0); self.assertLessEqual(b5, 16.6); self.assertGreater(b2, b1 * 0.8)

    def test_budget_cap_and_worker_pause_control(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            ctrl = hive_board.set_worker_paused(pdir, "@worker-1", True)
            self.assertIn("@worker-1", ctrl["paused_workers"])
            ctrl = hive_board.set_worker_paused(pdir, "@worker-1", False)
            self.assertNotIn("@worker-1", ctrl["paused_workers"])
            st = {"budget_cap": 0.1, "est_cost": 0.0, "tasks": {"T1": {"est_cost": 0.0}}}
            self.assertFalse(hive_runner._budget_exceeded(st))
            hive_runner._record_cost(st, threading.Lock(), "kimi-k2.5", 300.0, st["tasks"]["T1"])
            self.assertTrue(hive_runner._budget_exceeded(st))

    def test_merge_preflight_conflict_and_safe_clean(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            _git(pdir, "init", "-b", "main")
            _git(pdir, "config", "user.email", "t@example.com")
            _git(pdir, "config", "user.name", "Tester")
            (pdir / "a.txt").write_text("base\n", encoding="utf-8")
            _git(pdir, "add", "a.txt"); _git(pdir, "commit", "-m", "init")
            _git(pdir, "checkout", "-b", "hive/T1")
            (pdir / "a.txt").write_text("branch\n", encoding="utf-8")
            _git(pdir, "commit", "-am", "t1")
            _git(pdir, "checkout", "main")
            (pdir / "a.txt").write_text("main\n", encoding="utf-8")
            _git(pdir, "commit", "-am", "main-chg")
            hive_board.save_state(pdir, {"tasks": {"T1": {"status": "done", "branch": "hive/T1", "worker": "@worker-1"}}})
            pf = hive_cli.preflight_merge_conflicts(pdir)
            self.assertFalse(pf["ok"]); self.assertEqual(len(pf["conflicts"]), 1)
            ok, msg = hive_cli._do_merge(pdir)
            self.assertFalse(ok); self.assertIn("冲突", msg)
            msg_safe = hive_cli._do_clean(pdir, purge=False, force=False)
            self.assertIn("hive/T1", msg_safe)
            self.assertIn("hive/T1", _git(pdir, "branch", "--list", "hive/T1").stdout)
            hive_cli._do_clean(pdir, purge=False, force=True)
            self.assertEqual(_git(pdir, "branch", "--list", "hive/T1").stdout.strip(), "")

    @patch.object(hive_cli, "list_available_models", lambda catalog: catalog)
    def test_validate_config_budget_cap(self):
        cur = hive_board.effective_config(Path("."), {})
        cfg = hive_cli.validate_config({"preset": "balanced", "max_workers": 2, "budget_cap": 12.5}, cur)
        self.assertEqual(cfg["budget_cap"], 12.5)
        with self.assertRaises(ValueError):
            hive_cli.validate_config({"preset": "balanced", "max_workers": 2, "budget_cap": -1}, cur)


    def test_small_budget_and_invalid_values(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            self.assertEqual(hive_board.effective_config(p, {"budget_cap": 0.001})["budget_cap"], 0.001)
            for value in (True, -1, 1e-6, float("nan"), float("inf"), 10001, "1"):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    hive_board.effective_config(p, {"budget_cap": value})

    def test_budget_caps_parallel_calls(self):
        state = {"budget_cap": 0.0048}
        lock = threading.Lock()
        def dispatch():
            try:
                hive_runner._budgeted_call(state, lock, None, Path("."), "", "v4-1-flash")
                return True
            except hive_runner.BudgetStop:
                return False
        def fake(*args):
            time.sleep(0.03)
            return {"ok": True, "elapsed": 120.0}
        with patch.object(hive_runner, "call_doubao", side_effect=fake) as backend, ThreadPoolExecutor(4) as pool:
            results = [pool.submit(dispatch) for _ in range(4)]
            self.assertEqual(sum(f.result(timeout=3) for f in results), 1)
            self.assertEqual(backend.call_count, 1)
        self.assertEqual(state["total_calls"], 1)
        self.assertEqual(state["est_cost"], state["budget_cap"])
        self.assertEqual(state["reserved_cost"], 0)

    def test_final_audit_timeout_configurable_and_long_enough(self):
        self.assertGreaterEqual(hive_board.DEFAULT_FINAL_AUDIT_TIMEOUT_SEC, 900)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            cfg = hive_board.effective_config(p, {})
            self.assertEqual(cfg["final_audit_timeout_sec"], hive_board.DEFAULT_FINAL_AUDIT_TIMEOUT_SEC)
            cfg = hive_board.effective_config(p, {"final_audit_timeout_sec": 1800})
            self.assertEqual(cfg["final_audit_timeout_sec"], 1800)
            for bad in (True, 0, -10, "bad"):
                with self.subTest(value=bad):
                    cfg = hive_board.effective_config(p, {"final_audit_timeout_sec": bad})
                    self.assertEqual(cfg["final_audit_timeout_sec"], hive_board.DEFAULT_FINAL_AUDIT_TIMEOUT_SEC)

    def test_final_audit_and_verifier_do_not_use_short_hardcoded_timeouts(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            plan = p / "plan.json"
            hive_board.write_json(plan, {"preset": "balanced", "timeout_sec": 700, "final_audit_timeout_sec": 1500,
                "tasks": [{"worker": "w", "id": "a", "title": "a", "instructions": "test"}]})
            timeouts = []
            def fake(work_dir, prompt, model, *args):
                timeouts.append(args[3])
                return {"elapsed": 10, "ok": True, "reply": '{"verdict":"PASS","summary":"ok"}', "session_id": None}
            with patch.object(hive_runner, "call_doubao", side_effect=fake):
                rc = hive_runner.run_hive_plan(p, plan, no_worktree=True)
            self.assertEqual(rc, 0)
            self.assertEqual(timeouts, [700, 700, 1500])
            st = hive_board.load_state(p)
            self.assertEqual(st["timeout_sec"], 700)
            self.assertEqual(st["final_audit_timeout_sec"], 1500)
            self.assertEqual(st["final_audit"], "completed")

    def test_final_audit_default_timeout_not_240(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / ".hive" / "logs").mkdir(parents=True, exist_ok=True)
            seen = []
            def fake(work_dir, prompt, model, *args):
                seen.append(args[3])
                return {"ok": True, "reply": "PASS", "elapsed": 1, "session_id": None}
            state = {"tasks": {"T1": {"id": "T1", "worker": "@w", "status": "done", "summary": "ok", "diff_preview": ""}}, "use_worktree": False}
            ok = hive_runner.run_final_integration_audit(p, "goal", state, "person-kimi-k3-1-pro-261111", "high", False, call=fake)
            self.assertTrue(ok)
            self.assertEqual(seen, [hive_runner.DEFAULT_FINAL_AUDIT_TIMEOUT_SEC])
            self.assertNotEqual(seen[0], 240)

    def test_budget_applies_to_verifier_and_final(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            plan = p / "plan.json"
            for cap, calls in [(0.0048, 1), (0.0096, 2), (1.0, 3)]:
                hive_board.write_json(plan, {"budget_cap": cap, "preset": "balanced", "tasks": [
                    {"worker":"w", "id":"a", "title":"a", "instructions":"test"}]})
                with patch.object(hive_runner, "call_doubao", return_value={
                        "elapsed": 120, "ok": True, "reply": '{"verdict":"PASS"}'}) as cli:
                    rc = hive_runner.run_hive_plan(p, plan, no_worktree=True)
                    self.assertEqual(cli.call_count, calls)
                    self.assertEqual(rc, 0 if calls == 3 else 1)
                state = hive_board.load_state(p)
                self.assertLessEqual(state["est_cost"], cap)
                self.assertEqual(state["total_calls"], calls)

    def test_pause_keeps_dependencies_waiting(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            plan = p / "plan.json"
            hive_board.write_json(plan, {"max_workers": 1, "tasks": [
                dict(worker="a", id="A", title="a", instructions="test"),
                dict(worker="b", id="B", title="b", instructions="test"),
                dict(worker="c", id="C", title="c", instructions="test", depends_on=["A"])]})
            hive_board.set_worker_paused(p, "a", True)
            with ThreadPoolExecutor(1) as pool:
                future = pool.submit(hive_runner.run_hive_plan, p, plan, dry_run=True)
                try:
                    deadline = time.monotonic()+4
                    while time.monotonic()<deadline:
                        tasks = hive_board.load_state(p).get("tasks", {})
                        if tasks.get("B",{}).get("status")=="done":
                            break
                        time.sleep(0.025)
                    self.assertEqual(tasks["B"]["status"], "done")
                    self.assertEqual(tasks["A"]["status"], "paused")
                    self.assertEqual(tasks["C"]["status"], "pending")
                    self.assertIn("忙", hive_cli._do_clean(p))
                finally:
                    hive_board.set_worker_paused(p, "a", False)
                self.assertEqual(future.result(timeout=5), 0)
            state = hive_board.load_state(p)
            self.assertEqual(state["tasks"]["C"]["status"], "done")
            self.assertEqual(state["total_calls"], 0)

    def make_repo(self, p):
        _git(p, "init", "-b", "main")
        _git(p, "config", "user.email", "t@example.com")
        _git(p, "config", "user.name", "Tester")
        (p / "file").write_text("base")
        _git(p, "add", "file")
        _git(p, "commit", "-m", "initial")

    def test_preflight_between_sibling_branches(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            self.make_repo(p)
            for name in ("A", "B"):
                _git(p, "checkout", "-b", "hive/" + name)
                (p / "file").write_text(name)
                _git(p, "commit", "-am", name)
                _git(p, "checkout", "main")
            hive_board.save_state(p, {"tasks": {name:dict(branch="hive/"+name, status="done") for name in ("A","B")}})
            head = _git(p, "rev-parse", "HEAD").stdout
            self.assertFalse(hive_cli.preflight_merge_conflicts(p)["ok"])
            self.assertFalse(hive_cli._do_merge(p)[0])
            self.assertEqual(_git(p, "rev-parse", "HEAD").stdout, head)
            self.assertEqual((p/"file").read_text(), "base")

    def test_safe_clean_retains_dirty_and_foreign_worktrees(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            self.make_repo(p)
            wt = p/".hive/worktrees/A"
            _git(p, "worktree", "add", "-b", "hive/A", str(wt))
            dirty = wt/"未提交"
            dirty.write_text("keep")
            hive_board.save_state(p, {"tasks": {"A": dict(branch="hive/A",worktree=str(wt))}})
            self.assertIn("hive/A",hive_cli._do_clean(p,purge=True))
            self.assertEqual(dirty.read_text(), "keep")
            dirty.unlink()
            hive_cli._do_clean(p)
            self.assertFalse(wt.exists())
            foreign = p/"other"
            _git(p, "worktree", "add", "-b", "hive/B", str(foreign))
            hive_board.save_state(p, {"tasks": {"B":dict(branch="hive/B",worktree=str(foreign))}})
            hive_cli._do_clean(p,force=True)
            self.assertTrue(foreign.exists())

    def test_linked_queue_and_dashboard_cannot_overwrite_other_files(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            project = p / "project"
            paths = hive_board.hive_paths(project)
            paths["base"].mkdir(parents=True)
            other = p / "unrelated.txt"
            other.write_bytes(b"keep this data")
            try:
                paths["spawns"].hardlink_to(other)
                paths["dashboard"].hardlink_to(other)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(str(exc))
            with self.assertRaises(ValueError):
                hive_board.drain_spawns(project)
            with self.assertRaises(ValueError):
                hive_cli._install_dashboard(paths["dashboard"])
            self.assertEqual(other.read_bytes(), b"keep this data")

    def test_service_control_diff_and_avatars(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            entry = [sys.executable, str(hive_board.SKILL_DIR/"hive_cli.py")]
            try:
                subprocess.run(entry+["serve","-p",td,"--port","0","--daemon"], check=True, capture_output=True, timeout=15)
                url = hive_board.read_object(p/".hive/server.json")["url"].rsplit("/",1)[0]
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                def request(path, body=None):
                    r = urllib.request.Request(url+path, json.dumps(body).encode() if body is not None else None,
                                               headers={"Content-Type":"application/json"})
                    return opener.open(r,timeout=5)
                st = hive_board.load_state(p)
                st["members"]["@dev"] = dict(role="worker")
                st["tasks"]["a"] = dict(worker="@dev",worktree=str(p.parent),branch="hive/a")
                hive_board.save_state(p, st)
                with request("/api/action",dict(action="pause_worker",worker="@dev")) as r:
                    self.assertTrue(json.load(r)["ok"])
                with request("/api/control") as r:
                    self.assertEqual(json.load(r)["control"]["paused_workers"],["@dev"])
                with request("/api/diff?task=a") as r:
                    self.assertEqual(json.load(r)["diff_preview"],"")
                with self.assertRaises(urllib.error.HTTPError) as e:
                    request("/api/action",dict(action="clean",force="false"))
                e.exception.close()
                self.assertEqual(e.exception.code,400)
                for name in ("deepseek","qwen","kimi","glm","doubao"):
                    with request(f"/assets/avatars/{name}.png") as r:
                        self.assertEqual(r.headers.get_content_type(),"image/png")
                        data = r.read()
                        self.assertEqual(data[:8],bytes.fromhex("89504e470d0a1a0a"))
                        self.assertEqual(data[16:20],data[20:24])
            finally:
                subprocess.run(entry+["stop","-p",td],capture_output=True,timeout=10)


    def test_real_worktree_audit_and_merge(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td).resolve()
            self.make_repo(p)
            hive_board.ensure_git_exclude(p)
            plan = p/".hive/plan.json"
            hive_board.write_json(plan, {"preset":"balanced","tasks":[
                dict(worker=id,id=id,title=id,instructions="write",owned_paths=[id+".txt"]) for id in ("A","B")]})
            audits = []
            def model(work_dir,prompt,*args):
                reply = '{"verdict":"PASS","summary":"ok"}'
                if "总装联调终审者" in prompt:
                    audits.append(prompt)
                elif "独立对抗式验证者" not in prompt:
                    name = work_dir.name.split("-")[0]
                    (work_dir/(name+".txt")).write_text("audit-token-"+name,encoding="utf-8")
                return {"ok":True,"reply":reply,"elapsed":1}
            with patch.object(hive_runner,"call_doubao",side_effect=model):
                self.assertEqual(hive_runner.run_hive_plan(p,plan),0)
            self.assertEqual(len(audits),1)
            self.assertIn("audit-token-A",audits[0])
            self.assertIn("audit-token-B",audits[0])
            self.assertEqual(hive_board.load_state(p)["total_calls"],5)
            pf = hive_cli.preflight_merge_conflicts(p)
            if not pf["ok"] and "Git 版本" in pf.get("error",""):
                self.skipTest("Installed Git lacks merge-tree --merge-base")
            self.assertTrue(pf["ok"],pf)
            ok, detail = hive_cli._do_merge(p)
            self.assertTrue(ok,detail)
            self.assertEqual((p/"B.txt").read_text(),"audit-token-B")
            self.assertEqual((p/"A.txt").read_text(),"audit-token-A")
            self.assertFalse(hive_cli.preflight_merge_conflicts(p)["ready"])
            hive_cli._do_clean(p)
            self.assertEqual(_git(p,"branch","--list","hive/*").stdout.strip(),"")

    def test_fatal_and_transient_dispatch(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            plan = p/"plan.json"
            hive_board.write_json(plan, {"tasks":[dict(worker="a",id="A",title="A",instructions="test")]})
            for error,expected in (("HTTP 401 unauthorized",1),("调用超时（60 秒）",2)):
                with patch.object(hive_runner, "call_doubao", side_effect=[
                    {"ok":False,"reply":error,"elapsed":1},{"ok":True,"reply":"ok","elapsed":1}
                ]) as call, patch.object(hive_runner, "_backoff_seconds", return_value=0) as delay:
                    rc = hive_runner.run_hive_plan(p,plan,no_worktree=True,no_verify=True)
                    self.assertEqual(call.call_count,expected)
                    self.assertEqual(delay.call_count,expected-1)
                    self.assertEqual(rc,2-expected)

if __name__ == "__main__":
    unittest.main()
