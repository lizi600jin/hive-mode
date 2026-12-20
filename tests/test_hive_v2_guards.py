import json, os, subprocess, sys, tempfile, threading, time, unittest, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import hive_board, hive_runner, hive_cli

def _git(cwd: Path, *args: str):
    return subprocess.run(["git", "-C", str(cwd), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)

def _approved_state(repo, tasks):
    revisions = {t["branch"]: _git(repo, "rev-parse", t["branch"]).stdout.strip() for t in tasks.values()}
    return dict(status="completed", tasks=tasks, final_audit="completed", final_audit_verdict="PASS",
                audited_branches=revisions, cross_verify=False)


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
            hive_board.save_state(pdir, _approved_state(pdir, {"T1": {"status": "done", "branch": "hive/T1", "worker": "@worker-1"}}))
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
                return {"ok": True, "reply": '{"verdict":"PASS"}', "elapsed": 1, "session_id": None}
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
            hive_board.save_state(p, _approved_state(p, {name: dict(branch="hive/"+name, status="done") for name in ("A","B")}))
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

    def test_old_quota_is_ignored_and_estimates_are_separate(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {"HIVE_FREE_QUOTA": "0.2"}):
                cfg = hive_board.effective_config(Path(td), {"free_quota": 0.05})
                self.assertNotIn("free_quota", cfg)
        q = hive_board.estimate_call_quota("person-deepseek-v4-1-flash-261017", 30.0)
        self.assertEqual(q["multiplier"], 0.01)
        self.assertEqual(q["credits"], 0.0012)
        self.assertIn("倍率", q["formula"])
        self.assertEqual(hive_board.estimate_call_cost("person-deepseek-v4-1-flash-261017", 30.0), 0.0012)

    @patch.object(hive_cli, "list_available_models", lambda catalog: catalog)
    def test_config_validation_and_cross_verify_ack(self):
        cur = {"preset": "balanced", "max_workers": 2, "budget_cap": 0.0,
               "cross_verify": False, "lane_count": 1,
               "final_audit_timeout_sec": hive_board.DEFAULT_FINAL_AUDIT_TIMEOUT_SEC}
        cfg = hive_cli.validate_config({"preset": "balanced", "max_workers": 2, "budget_cap": 1.0}, cur)
        self.assertNotIn("free_quota", cfg)
        self.assertFalse(cfg["cross_verify"])
        with self.assertRaises(ValueError):
            hive_cli.validate_config({"preset": "balanced", "max_workers": 2, "free_quota": -0.1}, cur)
        with self.assertRaises(ValueError):
            hive_cli.validate_config({"preset": "balanced", "max_workers": 2, "cross_verify": True, "lane_count": 2}, cur)
        cfg = hive_cli.validate_config({"preset": "balanced", "max_workers": 2, "cross_verify": True,
                                        "cross_verify_ack": True, "lane_count": 3}, cur)
        self.assertTrue(cfg["cross_verify"])
        self.assertEqual(cfg["lane_count"], 3)
        with self.assertRaises(ValueError):
            hive_cli.validate_config({"preset": "balanced", "max_workers": 2, "cross_verify": True,
                                      "cross_verify_ack": True, "lane_count": 5}, cur)

    def test_actual_debits_only_and_pending_budget(self):
        task = {"id": "A"}
        state = {"tasks": {"A": task}}
        for model in ("deepseek-v4-1-flash", "seed-lite-7b", "deepseek-v4-1-flash"):
            hive_runner._record_cost(state, threading.Lock(), model, 30, task)
        self.assertEqual(state["credits_used"], 0.0)
        self.assertEqual(state["budget_used"], 0.0036)
        self.assertEqual(state["billed_calls"], 0)
        entries = state["billing_entries"]
        self.assertTrue(all(e["charged"] is None for e in entries))
        entries[0]["charged"] = 0
        entries[1]["charged"] = 15.73
        for _ in range(2):
            hive_board.refresh_billing(state)
            self.assertEqual(state["credits_used"], 15.73)
            self.assertEqual(state["credits_by_model"], {"deepseek-v4-1-flash": 0, "seed-lite-7b": 15.73})
            self.assertEqual(state["billed_calls"], 2)
            self.assertEqual(state["budget_used"], 15.7312)
            self.assertEqual(task["credits_used"], 15.73)
            self.assertEqual(task["pending_calls"], 1)
        for bad in (True, -1, 1e-6, float("nan"), float("inf"), "1"):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                hive_board.validate_charge(bad)

    def test_unconfirmed_plan_never_dispatches(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            plan = p / "plan.json"
            for extra in ({}, *({"cross_verify_ack": v} for v in (None, False, 1, "true"))):
                hive_board.write_json(plan, {"cross_verify": True, "tasks": [], **extra})
                with self.assertRaisesRegex(ValueError, "cross_verify_ack"):
                    hive_runner.run_hive_plan(p, plan, dry_run=True)
            self.assertFalse(hive_board.load_state(p))

    def test_cross_lane_parallel_hive_and_dashboard_markers(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            plan = p / "plan.json"
            hive_board.write_json(plan, {"preset": "balanced", "cross_verify": True, "cross_verify_ack": True, "lane_count": 2, "tasks": [
                dict(worker="a", id="A", title="A", instructions="test"),
                dict(worker="b", id="B", title="B", instructions="test")]})
            prompts = []
            def fake(work_dir, prompt, model, *args):
                prompts.append(prompt)
                return {"ok": True, "reply": '{"verdict":"PASS","summary":"ok"}', "elapsed": 30.0, "session_id": None}
            with patch.object(hive_runner, "call_doubao", side_effect=fake):
                rc = hive_runner.run_hive_plan(p, plan, no_worktree=True)
            self.assertEqual(rc, 0)
            st = hive_board.load_state(p)
            self.assertTrue(st["cross_verify"])
            self.assertEqual(set(st["lanes"].keys()), {"L1", "L2"})
            self.assertTrue(st["lanes"]["L1"]["cross_verify"])
            self.assertIn("A", st["lanes"]["L1"]["tasks"])
            self.assertIn("B", st["lanes"]["L2"]["tasks"])
            self.assertEqual(st["cross_verify_status"], "passed")
            self.assertEqual(len(st["cross_verify_reports"]), 2)
            self.assertEqual(sum("多线并行交叉核验者" in x for x in prompts), 2)
            self.assertTrue(any(e["type"] == "cross_verify" for e in hive_board.read_board(p)))
            self.assertGreaterEqual(st["credits_used"], 0.0)
        html = (hive_board.SKILL_DIR / "dashboard.html").read_text(encoding="utf-8")
        for token in ("billBtn", "billDrawer", "flight-bee", "hive-cell", "honeycomb", "drawLaneLinks",
                      "lane-link", "cCrossVerify", "cCrossAck", "cLanes", "toFixed(4)", "已核对实扣"):
            self.assertIn(token, html)

    def test_service_config_guard_recovery_and_billing(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            entry = [sys.executable, str(hive_board.SKILL_DIR / "hive_cli.py")]
            try:
                subprocess.run(entry + ["serve", "-p", td, "--port", "0", "--daemon"], check=True, capture_output=True, timeout=15)
                base = hive_board.read_object(p / ".hive/server.json")["url"].rsplit("/", 1)[0]
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                def request(path, body=None):
                    r = urllib.request.Request(base + path, json.dumps(body).encode() if body is not None else None,
                                               headers={"Content-Type": "application/json"})
                    return opener.open(r, timeout=8)
                with request("/api/config") as r:
                    cfg = json.load(r)
                self.assertTrue(cfg["catalog"])
                self.assertTrue(all("est_credits" in m and "mult_num" in m for m in cfg["catalog"]))
                cur = cfg["current"]
                self.assertEqual(cur["lane_count"], 1)
                body = {"preset": "balanced", "max_workers": 2, "budget_cap": 1.0,
                        **{k: cur[k] for k in cur if k.endswith("_model") or k.endswith("_effort")}}
                with request("/api/config", {**body, "cross_verify": False, "lane_count": 1, "light_steps": True}) as r:
                    roundtrip = json.load(r)
                self.assertEqual(roundtrip["current"]["lane_count"], 1)
                self.assertTrue(roundtrip["current"]["light_steps"])
                self.assertTrue(hive_board.effective_config(p, {})["light_steps"])
                with self.assertRaises(urllib.error.HTTPError) as e:
                    request("/api/config", {**body, "cross_verify": True, "lane_count": 2})
                e.exception.close(); self.assertEqual(e.exception.code, 400)
                with request("/api/config", {**body, "cross_verify": True, "cross_verify_ack": True, "lane_count": 3}) as r:
                    data = json.load(r)
                self.assertTrue(data["current"]["cross_verify"])
                self.assertEqual(data["current"]["lane_count"], 3)
                self.assertTrue(data["current"]["cross_verify_ack"])
                self.assertTrue(all("free_eligible" not in m for m in cfg["catalog"]))
                st = hive_board.load_state(p)
                self.assertTrue(st["cross_verify"])
                self.assertEqual(st["lane_count"], 3)
                self.assertTrue(hive_board.effective_config(p, {})["cross_verify_ack"])

                def rejected(path, data, code):
                    with self.assertRaises(urllib.error.HTTPError) as e:
                        request(path, data)
                    e.exception.close()
                    self.assertEqual(e.exception.code, code)

                rejected("/api/quota", {"free_remaining": 1}, 410)
                hive_runner._record_cost(st, threading.Lock(), "seed-lite-7b", 30)
                billing = {"id": st["billing_entries"][0]["id"], "previous": None, "charged": 1.75}
                with hive_board.project_lock(p):
                    rejected("/api/config", body, 409)
                    rejected("/api/billing", billing, 409)
                    st.update(status="running", reserved_cost=0.1)
                    hive_board.save_state(p, st)
                    with request("/state.json") as r:
                        self.assertEqual(json.load(r)["status"], "running")
                    rejected("/api/billing", billing, 409)
                    with request("/api/config", {**body, "cross_verify": False}) as r:
                        self.assertIn("续跑", json.load(r)["note"])
                    self.assertEqual(hive_board.load_state(p), st)
                with request("/state.json") as r:
                    paused = json.load(r)
                self.assertEqual(paused["status"], "paused")
                self.assertTrue(paused["finished_at"])
                self.assertEqual(paused["reserved_cost"], 0)
                self.assertEqual(hive_board.load_state(p)["status"], "paused")
                with request("/api/config", {**body, "cross_verify": False}) as r:
                    self.assertIn("续跑", json.load(r)["note"])
                configured = hive_board.load_state(p)
                self.assertEqual(configured["lane_count"], 3)
                self.assertEqual(configured["next_run_config"]["lane_count"], 1)
                with request("/api/billing", billing) as r:
                    self.assertEqual(json.load(r)["credits_used"], 1.75)
                rejected("/api/billing", billing, 409)
                rejected("/api/billing", {**billing, "charged": True}, 400)
                with request("/api/billing", {**billing, "previous": 1.75, "charged": 0}) as r:
                    self.assertEqual(json.load(r)["credits_used"], 0)
                self.assertEqual(hive_board.load_state(p)["billed_calls"], 1)
                with request("/api/billing", {**billing, "previous": 0, "charged": None}) as r:
                    self.assertEqual(json.load(r)["credits_used"], 0)
                self.assertEqual(hive_board.load_state(p)["billed_calls"], 0)
            finally:
                subprocess.run(entry + ["stop", "-p", td], capture_output=True, timeout=10)

    def test_killed_runner_is_recovered_once(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            plan = p / "plan.json"
            hive_board.write_json(plan, {"tasks": [{"id":"A","worker":"a","title":"A","instructions":"x"}]})
            code = """
import hive_runner, time, sys
from pathlib import Path
def wait(*args):
    print('locked', flush=True)
    time.sleep(30)
hive_runner._schedule_loop = wait
hive_runner.run_hive_plan(Path(sys.argv[1]), Path(sys.argv[1])/'plan.json', dry_run=True)
"""
            proc = subprocess.Popen([sys.executable, "-c", code, td], cwd=hive_board.SKILL_DIR,
                                    stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(proc.stdout.readline().strip(), "locked")
                self.assertIn("(running)", hive_cli.render_board(p))
            finally:
                proc.kill()
                proc.wait(timeout=5)
                proc.stdout.close()
            self.assertIn("(paused)", hive_cli.render_board(p))
            self.assertIn("(paused)", hive_cli.render_board(p))
            self.assertEqual(sum(e["type"] == "alert" for e in hive_board.read_board(p)), 1)
            self.assertEqual(hive_runner.run_hive_plan(p, plan, dry_run=True, resume_mode=True), 0)

    def test_resume_preserves_confirmed_entries_only(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            plan = p / "plan.json"
            fake = {"ok": True, "reply": "ok", "elapsed": 30.0, "session_id": None}
            tasks = []
            for i in range(3):
                tasks.append(dict(worker=str(i), id=str(i), title="A", instructions="test"))
                hive_board.write_json(plan, {"preset": "balanced", "free_quota": 100, "tasks": tasks})
                with patch.object(hive_runner, "call_doubao", return_value=fake):
                    rc = hive_runner.run_hive_plan(p, plan, no_worktree=True, no_verify=True, resume_mode=i>0)
                self.assertEqual(rc, 0)
                st = hive_board.load_state(p)
                self.assertNotIn("free_quota", st)
                self.assertEqual(st["credits_used"], 1.2 if i==2 else 0.0)
                if i==0:
                    st.pop("billing_entries")
                    st.update(credits_used=999, free_quota_total=100, paid_credits_used=888)
                elif i==1:
                    self.assertEqual(st["tasks"]["0"]["credits_used"], 0.0)
                    st["billing_entries"][0]["charged"] = 1.2
                else:
                    self.assertEqual(st["billed_calls"], 1)
                    self.assertEqual(st["total_calls"], 3)
                    self.assertEqual(st["budget_used"], 1.2024)
                hive_board.save_state(p, st)

    def test_cross_verify_rejects_non_json_pass_substring(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / ".hive").mkdir(parents=True, exist_ok=True)
            model = "person-deepseek-v4-1-flash-261017"
            state = {"tasks": {
                "A": {"id": "A", "worker": "@a", "status": "done", "title": "A", "model": model, "summary": "ok", "diff_preview": ""},
                "B": {"id": "B", "worker": "@b", "status": "done", "title": "B", "model": model, "summary": "ok", "diff_preview": ""}}}
            def fake(*args, **kwargs):
                return {"ok": True, "reply": "核验结论：FAIL。工作流 L1 声称 PASS，但缺少任何测试证据，不能判定通过。", "elapsed": 30.0}
            ok = hive_runner.run_cross_lane_audit(p, "goal", state, threading.Lock(),
                                                  {"L1": ["A"], "L2": ["B"]}, 60, False, call=fake)
            self.assertFalse(ok)
            self.assertEqual(state["cross_verify_status"], "failed")
            self.assertTrue(all(r["verdict"] == "FAIL" for r in state["cross_verify_reports"]))
            def boom(*args, **kwargs):
                raise RuntimeError("boom")
            state2 = {"tasks": state["tasks"]}
            ok2 = hive_runner.run_cross_lane_audit(p, "goal", state2, threading.Lock(),
                                                   {"L1": ["A"], "L2": ["B"]}, 60, False, call=boom)
            self.assertFalse(ok2)
            self.assertEqual(state2["cross_verify_status"], "failed")
            self.assertIn("异常", state2["cross_verify_reports"][0]["summary"])

    def test_resume_enables_cross_verify_relanes_and_no_verify_skips(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            plan = p / "plan.json"
            tasks = [dict(worker="a", id="A", title="A", instructions="test"),
                     dict(worker="b", id="B", title="B", instructions="test")]
            hive_board.write_json(plan, {"preset": "balanced", "cross_verify": False, "tasks": tasks})
            with patch.object(hive_runner, "call_doubao", return_value={
                    "ok": True, "reply": "ok", "elapsed": 30.0, "session_id": None}):
                rc = hive_runner.run_hive_plan(p, plan, no_worktree=True, no_verify=True)
            self.assertEqual(rc, 0)
            st = hive_board.load_state(p)
            self.assertEqual(set(st["lanes"]["L1"]["tasks"]), {"A", "B"})
            hive_board.write_json(plan, {"preset": "balanced", "cross_verify": True, "cross_verify_ack": True, "lane_count": 2, "tasks": tasks})
            prompts = []
            def fake(work_dir, prompt, model, *args):
                prompts.append(prompt)
                return {"ok": True, "reply": '{"verdict":"PASS","summary":"ok"}', "elapsed": 30.0, "session_id": None}
            with patch.object(hive_runner, "call_doubao", side_effect=fake):
                rc = hive_runner.run_hive_plan(p, plan, no_worktree=True, resume_mode=True)
            self.assertEqual(rc, 0)
            st = hive_board.load_state(p)
            self.assertFalse(st["lanes"]["L1"]["tasks"] == ["A", "B"] and not st["lanes"]["L2"]["tasks"])
            self.assertEqual(len(st["lanes"]["L1"]["tasks"]), 1)
            self.assertEqual(len(st["lanes"]["L2"]["tasks"]), 1)
            self.assertEqual(st["cross_verify_status"], "passed")
            self.assertEqual(len(prompts), 3)  # two cross-verifications + final audit
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            plan = p / "plan.json"
            hive_board.write_json(plan, {"preset": "balanced", "cross_verify": True, "cross_verify_ack": True, "lane_count": 2, "tasks": [
                dict(worker="a", id="A", title="A", instructions="test"),
                dict(worker="b", id="B", title="B", instructions="test")]})
            with patch.object(hive_runner, "call_doubao", return_value={
                    "ok": True, "reply": "ok", "elapsed": 30.0, "session_id": None}) as call:
                rc = hive_runner.run_hive_plan(p, plan, no_worktree=True, no_verify=True)
            self.assertEqual(rc, 0)
            self.assertEqual(call.call_count, 2)
            self.assertEqual(hive_board.load_state(p)["cross_verify_status"], "skipped")

    def test_cross_verify_budget_exhausted(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            plan = p / "plan.json"
            hive_board.write_json(plan, {"preset": "balanced", "budget_cap": 0.0084, "cross_verify": True, "cross_verify_ack": True, "lane_count": 2, "tasks": [
                dict(worker="a", id="A", title="A", instructions="test"),
                dict(worker="b", id="B", title="B", instructions="test")]})
            with patch.object(hive_runner, "call_doubao", return_value={
                    "ok": True, "reply": '{"verdict":"PASS","summary":"ok"}', "elapsed": 30.0, "session_id": None}):
                rc = hive_runner.run_hive_plan(p, plan, no_worktree=True)
            self.assertNotEqual(rc, 0)
            st = hive_board.load_state(p)
            self.assertEqual(st["cross_verify_status"], "budget_exceeded")
            self.assertTrue(st["budget_exceeded"])
            alerts = [e for e in hive_board.read_board(p) if "剩余预算不足，已停止" in e["message"]]
            self.assertEqual(len(alerts), 1)
            events = [e for e in hive_board.read_board(p) if e["type"] == "cross_verify"]
            self.assertEqual(events[-1]["from"], "@monitor")
            self.assertIn("预算不足", events[-1]["message"])

    def test_final_audit_rejects_failed_and_ambiguous_replies(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            plan = p / "plan.json"
            hive_board.write_json(plan, {"tasks": [dict(id="A", worker="dev", title="A", instructions="x")]})
            passed = dict(ok=True, elapsed=1, reply='{"verdict":"PASS"}')
            cases = [
                (True, '{"verdict":"FAIL","summary":"拒绝合并"}'),
                (True, 'FAIL, not PASS'), (True, 'PASS'), (True, '{}'), (True, '[]'),
                (True, '{"verdict":"FAIL","verdict":"PASS"}'),
                (True, '说明 {"verdict":"PASS"}'),
                (True, '{"verdict":"PASS","issues":["blocking"]}'),
                (True, '{"verdict":"PASS","issues":false}'),
                (False, '{"verdict":"PASS"}'),
            ]
            for ok, reply in cases:
                with self.subTest(reply=reply), patch.object(hive_runner, "call_doubao",
                        side_effect=[passed, passed, dict(ok=ok, reply=reply, elapsed=1)]):
                    self.assertEqual(hive_runner.run_hive_plan(p, plan, no_worktree=True), 1)
                    st = hive_board.load_state(p)
                    self.assertEqual(st["final_audit"], "failed")
                    self.assertEqual(st["final_audit_verdict"], "FAIL")
                    self.assertEqual(st["status"], "completed_with_failures")
                    self.assertEqual(st["audited_branches"], {})
                    self.assertEqual(hive_board.read_board(p)[-2]["meta"]["verdict"], "FAIL")
            with patch.object(hive_runner, "call_doubao", return_value=passed) as call:
                self.assertEqual(hive_runner.run_hive_plan(p, plan, no_worktree=True, resume_mode=True), 0)
                self.assertEqual(call.call_count, 1)
                self.assertEqual(hive_board.load_state(p)["final_audit_verdict"], "PASS")

    def test_merge_requires_audited_commit_and_completed_checks(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            self.make_repo(p)
            hive_board.ensure_git_exclude(p)
            _git(p, "checkout", "-b", "hive/A")
            (p / "file").write_text("delivery")
            _git(p, "commit", "-am", "delivery")
            _git(p, "checkout", "main")
            head = _git(p, "rev-parse", "HEAD").stdout
            approved = _approved_state(p, {"A": dict(status="done", branch="hive/A")})
            for change in (dict(status="paused"), dict(status="completed_with_failures"),
                           dict(status="budget_exceeded"), dict(dry_run=True), dict(audited_branches={}),
                           dict(final_audit="failed"), dict(final_audit="skipped"), dict(final_audit="pending"),
                           dict(final_audit_verdict=None), dict(final_audit_verdict="FAIL"),
                           dict(final_audit="budget_exceeded"), dict(cross_verify=True, cross_verify_status="failed"),
                           dict(cross_verify=True, cross_verify_status="skipped"),
                           dict(cross_verify=True, cross_verify_status="budget_exceeded")):
                with self.subTest(change=change):
                    hive_board.save_state(p, {**approved, **change})
                    pf = hive_cli.preflight_merge_conflicts(p)
                    self.assertFalse(pf["ok"])
                    self.assertFalse(pf["ready"])
                    self.assertFalse(hive_cli._do_merge(p)[0])
            hive_board.save_state(p, {**approved, "cross_verify": True, "cross_verify_status": "passed"})
            self.assertTrue(hive_cli.preflight_merge_conflicts(p)["ready"])
            _git(p, "checkout", "hive/A")
            (p / "file").write_text("new version")
            _git(p, "commit", "-am", "changed after audit")
            _git(p, "checkout", "main")
            self.assertFalse(hive_cli._do_merge(p)[0])
            self.assertEqual(_git(p, "rev-parse", "HEAD").stdout, head)

    def test_merge_rejection_is_shared_by_cli_and_http(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            self.make_repo(p)
            _git(p, "branch", "hive/A")
            state = _approved_state(p, {"A": dict(status="done", branch="hive/A")})
            state.update(cross_verify=True, cross_verify_status="failed")
            entry = [sys.executable, str(hive_board.SKILL_DIR / "hive_cli.py")]
            try:
                subprocess.run(entry + ["serve", "-p", td, "--port", "0", "--daemon"], check=True, capture_output=True, timeout=15)
                hive_board.save_state(p, state)
                url = hive_board.read_object(p / ".hive/server.json")["url"].rsplit("/", 1)[0]
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                for reason in ("交叉核验", "终审"):
                    cli = subprocess.run(entry + ["merge", "-p", td], capture_output=True, timeout=10)
                    self.assertEqual(cli.returncode, 1)
                    with opener.open(url + "/api/merge_preflight", timeout=5) as response:
                        pf = json.load(response)
                    self.assertFalse(pf["ok"])
                    self.assertIn(reason, pf["error"])
                    req = urllib.request.Request(url + "/api/action", b'{"action":"merge"}',
                                                 headers={"Content-Type": "application/json"})
                    with self.assertRaises(urllib.error.HTTPError) as e:
                        opener.open(req, timeout=5)
                    with e.exception as response:
                        self.assertEqual(response.code, 409)
                        self.assertIn(reason, json.load(response)["msg"])
                    state.update(cross_verify_status="passed", final_audit="failed", final_audit_verdict="FAIL")
                    hive_board.save_state(p, state)
            finally:
                subprocess.run(entry + ["stop", "-p", td], capture_output=True, timeout=10)

    def test_spawn_survives_failure_and_resume_with_worktree(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td).resolve()
            self.make_repo(p)
            hive_board.ensure_git_exclude(p)
            plan = hive_board.hive_paths(p)["plan"]
            hive_board.write_json(plan, dict(cross_verify=True, cross_verify_ack=True, lane_count=2,
                max_reworks=0, tasks=[dict(worker="a", id="A", title="A", instructions="A")]))
            extra = dict(worker="@b", id="B", title="B", instructions="B", depends_on=["A"], owned_paths=["b.txt"])
            attempts = []
            def fake(workdir, prompt, model, *args):
                name = args[-1].name
                if name.startswith("worker_A-"):
                    hive_board.enqueue_spawn(p, extra)
                    (workdir / "a.txt").write_text("a")
                if name.startswith("worker_B-"):
                    attempts.append(workdir)
                    if len(attempts) == 1:
                        (workdir / "b.txt").write_text("work in progress")
                        return dict(ok=False, reply="failed", elapsed=1)
                    self.assertEqual((workdir / "b.txt").read_text(), "work in progress")
                    (workdir / "b.txt").write_text("done")
                return dict(ok=True, reply='{"verdict":"PASS"}', elapsed=1)
            with patch.object(hive_runner, "call_doubao", side_effect=fake):
                self.assertEqual(hive_runner.run_hive_plan(p, plan), 1)
                first = hive_board.load_state(p)
                self.assertEqual(first["tasks"]["B"]["status"], "failed")
                self.assertEqual(first["spawned_tasks"]["B"], extra)
                self.assertEqual(first["cross_verify_status"], "failed")
                self.assertEqual(hive_runner.run_hive_plan(p, plan, resume_mode=True), 0)
                st = hive_board.load_state(p)
                self.assertEqual(st["tasks"]["B"]["status"], "done")
                self.assertEqual(st["tasks"]["B"]["depends_on"], ["A"])
                self.assertEqual(st["lanes"]["L2"]["tasks"], ["B"])
                self.assertEqual(st["cross_verify_status"], "passed")
                self.assertEqual(st["billing_entries"][:first["total_calls"]], first["billing_entries"])
                self.assertEqual(attempts, [Path(first["tasks"]["B"]["worktree"])] * 2)
                # Simulate a pre-upgrade state with only the spawn event and task.
                st.pop("spawned_tasks")
                hive_board.save_state(p, st)
                self.assertEqual(hive_runner.run_hive_plan(p, plan, resume_mode=True), 0)
                self.assertIn("B", hive_board.load_state(p)["tasks"])
                self.assertEqual(len(attempts), 2)

    def test_spawn_queue_ack_follows_state_write(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            extra = dict(id="B", worker="b", title="B", instructions="test")
            hive_board.enqueue_spawn(p, extra)
            with self.assertRaises(OSError):
                with hive_board.pending_spawns(p) as batch:
                    self.assertEqual(batch, [extra])
                    raise OSError("save failed")
            self.assertEqual(hive_board.drain_spawns(p), [extra])
            self.assertEqual(hive_board.drain_spawns(p), [])
            plan = p / "plan.json"
            hive_board.write_json(plan, {"tasks": [dict(id="A", worker="a", title="A", instructions="test")]})
            self.assertEqual(hive_runner.run_hive_plan(p, plan, dry_run=True), 0)
            hive_board.enqueue_spawn(p, extra)
            self.assertEqual(hive_runner.run_hive_plan(p, plan, dry_run=True, resume_mode=True), 0)
            self.assertEqual(hive_board.load_state(p)["tasks"]["B"]["status"], "done")

    def test_light_steps_are_opt_in_and_share_verification(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            plan = p / "plan.json"
            task = dict(worker="a", id="A", title="A", instructions="common", steps=["first-only", "second-only"],
                        owned_paths=["a.txt"], forbidden_paths=["b.txt"])
            hive_board.write_json(plan, {"tasks": [task]})
            seen = []
            def fake(workdir, prompt, model, effort, permission, sid, timeout, log):
                seen.append((workdir, prompt, sid))
                return dict(ok=True, elapsed=1, reply='{"verdict":"PASS"}', session_id="sid")
            with patch.object(hive_runner, "call_doubao", side_effect=fake):
                self.assertEqual(hive_runner.run_hive_plan(p, plan, no_worktree=True), 0)
                self.assertEqual(len(seen), 3)
                self.assertIn("second-only", seen[0][1])
                seen.clear()
                self.assertEqual(hive_runner.run_hive_plan(p, plan, no_worktree=True, light_steps=True), 0)
            st = hive_board.load_state(p)
            self.assertEqual([e["phase"] for e in st["billing_entries"]], ["分步 1/2","分步 2/2","验收","终审"])
            self.assertEqual(len(st["tasks"]["A"]["step_reports"]), 2)
            self.assertEqual(seen[0][0], seen[1][0])
            self.assertIsNone(seen[1][2])
            self.assertNotIn("second-only", seen[0][1])
            self.assertIn("second-only", seen[1][1])
            self.assertIn("b.txt", seen[1][1])
            self.assertIn("first-only", seen[2][1])
            self.assertIn("second-only", seen[2][1])
            with self.assertRaises(ValueError):
                hive_board.effective_config(p, {"light_steps": "true"})
            with self.assertRaises(ValueError):
                hive_cli.validate_config({"light_steps": 1}, hive_board.effective_config(p, {}))
            for steps in ("one", [""], [3]):
                hive_board.write_json(plan, {"light_steps": True, "tasks": [{**task, "steps": steps}]})
                with self.assertRaises(ValueError):
                    hive_runner.run_hive_plan(p, plan, dry_run=True)

    def test_light_steps_resume_at_first_unfinished_step_after_budget_stop(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            plan = p / "plan.json"
            data = dict(preset="balanced", budget_cap=0.005, light_steps=True, tasks=[
                dict(id="A", worker="a", title="A", instructions="common", steps=["step-a", "step-b"])])
            hive_board.write_json(plan, data)
            with patch.object(hive_runner, "call_doubao", return_value=dict(
                    ok=True, reply='{"verdict":"PASS"}', elapsed=30)) as call:
                self.assertEqual(hive_runner.run_hive_plan(p, plan, no_worktree=True), 1)
                state = hive_board.load_state(p)
                self.assertEqual(state["status"], "budget_exceeded")
                self.assertEqual(call.call_count, 1)
                self.assertEqual(len(state["tasks"]["A"]["step_reports"]), 1)
                hive_board.write_json(plan, {**data, "budget_cap": 1})
                self.assertEqual(hive_runner.run_hive_plan(p, plan, no_worktree=True, resume_mode=True), 0)
                self.assertEqual(call.call_count, 4)
                self.assertIn("step-b", call.call_args_list[1].args[1])
                self.assertNotIn("step-a", call.call_args_list[1].args[1])
                state = hive_board.load_state(p)
                self.assertEqual(state["tasks"]["A"]["billed_calls"], 0)
                self.assertEqual(state["tasks"]["A"]["pending_calls"], 3)

    def test_light_steps_rework_after_resume_does_not_replay_steps(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            plan = p / "plan.json"
            hive_board.write_json(plan, dict(max_reworks=0, tasks=[
                dict(id="A", worker="w", title="delivery", instructions="common",
                     steps=["implement", "test"])]))
            success = dict(ok=True, elapsed=1, reply='{"verdict":"PASS"}')
            rejected = dict(ok=True, elapsed=1, reply='{"verdict":"FAIL","summary":"missing edge case"}')
            with patch.object(hive_runner, "call_doubao", side_effect=[success, success, rejected]):
                self.assertEqual(hive_runner.run_hive_plan(p, plan, no_worktree=True, light_steps=True), 1)
            with patch.object(hive_runner, "call_doubao", return_value=success) as calls:
                self.assertEqual(hive_runner.run_hive_plan(p, plan, no_worktree=True, resume_mode=True), 0)
                self.assertEqual(calls.call_count, 3)
                self.assertIn("missing edge case", calls.call_args_list[0].args[1])
            state = hive_board.load_state(p)
            self.assertEqual([entry["phase"] for entry in state["billing_entries"]],
                             ["分步 1/2", "分步 2/2", "验收", "分步返工", "验收", "终审"])
            self.assertNotIn("step_feedback", state["tasks"]["A"])

    def test_light_steps_cli_spawn_and_resume(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            hive_board.write_json(hive_board.hive_paths(p)["plan"], dict(tasks=[
                dict(id="A", worker="a", title="start", instructions="initial")]))
            entry = [sys.executable, str(hive_board.SKILL_DIR / "hive_cli.py")]
            for args in (["spawn", "--id", "B", "--worker", "b", "--title", "test", "--instructions", "check",
                          "--step", "first", "--step", "second", "--depends", "A"],
                         ["run", "--light-steps", "--dry-run"], ["resume", "--dry-run"]):
                subprocess.run(entry + args + ["-p", td], check=True, capture_output=True, timeout=10)
            st = hive_board.load_state(p)
            self.assertTrue(st["light_steps"])
            self.assertEqual(len(st["tasks"]["A"]["step_reports"]), 1)
            self.assertEqual(len(st["tasks"]["B"]["step_reports"]), 2)
            self.assertEqual(st["total_calls"], 0)
            self.assertFalse(st["final_audit_verdict"])

    def test_dashboard_security_and_billing_markers(self):
        html = (hive_board.SKILL_DIR / "dashboard.html").read_text(encoding="utf-8")
        for token in ('class="hive-cell ${esc(cls)}"', "/^(task|role)$/", "function honeycomb(",
                      "label.querySelector('input,select,textarea,button')", "S.cfg.current=r.data.current",
                      "cross_verify_ack===true", "/api/billing", "待核对", "waxHexSvg", "分工巢穴", "selectLint"):
            self.assertIn(token, html)
        for token in ("免费额度", "free_quota", "free_eligible", "cFreeQuota"):
            self.assertNotIn(token, html)
        self.assertNotIn("m.role==='coordinator'?'doubao'", html)

    def test_colonies_and_plan_lint_guards(self):
        tasks = {
            "S1": {"id": "S1", "title": "调研鉴权流程", "owned_paths": ["docs/auth.md"]},
            "B1": {"id": "B1", "title": "实现蜂巢看板", "owned_paths": ["dashboard.html"]},
            "B2": {"id": "B2", "title": "调整样式", "owned_paths": ["dashboard.html"], "verify_cmd": "echo ok"},
            "T1": {"id": "T1", "title": "补充回归测试", "owned_paths": ["tests/test_auth.py"]},
            "X1": {"id": "X1", "title": "自定义模块", "colony": "工蜂巢 · 网关", "division": "build", "owned_paths": ["gw/"]},
        }
        colonies = hive_board.build_colonies(tasks)
        self.assertIn("侦察巢 · 调研", colonies)
        self.assertIn("工蜂巢 · 界面", colonies)
        self.assertIn("守卫巢 · 测试", colonies)
        self.assertIn("工蜂巢 · 网关", colonies)
        self.assertEqual(colonies["工蜂巢 · 网关"]["kind"], "build")
        # S1 matches docs/*.md or 调研; check explicit division overrides cleanly.
        self.assertEqual(hive_board.infer_colony({"title": "调研", "division": "scout"})["colony_kind"], "scout")

        # Parallel overlap flagged when no dependency orders B1 and B2.
        rep = hive_board.analyze_plan(tasks, max_workers=3, cross_verify=False)
        codes = {w["code"] for w in rep["warnings"]}
        self.assertIn("overlap", codes)
        self.assertIn("missing_verify_cmd", codes)

        # Adding depends_on clears the overlap warning.
        ordered = {**tasks, "B2": {**tasks["B2"], "depends_on": ["B1"]}}
        rep2 = hive_board.analyze_plan(ordered, max_workers=3, cross_verify=False)
        self.assertNotIn("overlap", {w["code"] for w in rep2["warnings"]})

        # Solo fast-path & serial chain & over-stacking warnings.
        solo = hive_board.analyze_plan([{"id": "A", "title": "修一个小问题", "owned_paths": ["a.py"], "verify_cmd": "pytest"}], max_workers=3, cross_verify=True)
        self.assertEqual(solo["recommended_workers"], 1)
        self.assertIn("solo_fastpath", {w["code"] for w in solo["warnings"]})

        chain = hive_board.analyze_plan([
            {"id": "A", "title": "A", "owned_paths": ["a.py"], "verify_cmd": "ok"},
            {"id": "B", "title": "B", "depends_on": ["A"], "owned_paths": ["b.py"], "verify_cmd": "ok"},
            {"id": "C", "title": "C", "depends_on": ["B"], "owned_paths": ["c.py"], "verify_cmd": "ok"},
        ], max_workers=3)
        self.assertIn("serial_chain", {w["code"] for w in chain["warnings"]})
        self.assertEqual(chain["max_parallel"], 1)

        huge = hive_board.analyze_plan([{"id": f"T{i}", "title": f"子任务 {i}", "owned_paths": [f"m{i}.py"], "verify_cmd": "ok"} for i in range(15)], max_workers=3)
        self.assertIn("over_stack", {w["code"] for w in huge["warnings"]})
        self.assertEqual(huge["grade"], "bloated")

    def test_scoped_board_context_isolates_unrelated_colony_noise(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            hive_board.append_board(p, "@coordinator", "kickoff", "启动总目标", ["@all"])
            hive_board.append_board(p, "@w2", "claim", "无关模块噪声" * 10, ["@coordinator"], "OTHER", {"colony": "工蜂巢 · 后端"})
            hive_board.append_board(p, "@w2", "note", "前端接口契约已更新", ["@all"], "DEP", {"colony": "工蜂巢 · 界面"})
            hive_board.append_board(p, "@w1", "question", "请问字段名", ["@w2"], "T1", {"colony": "工蜂巢 · 界面"})
            scoped = hive_board.build_board_context(p, "@w1", task_id="T1", depends_on=["DEP"], colony="工蜂巢 · 界面", max_chars=2400)
            self.assertIn("启动总目标", scoped)
            self.assertIn("前端接口契约已更新", scoped)
            self.assertIn("请问字段名", scoped)
            self.assertNotIn("无关模块噪声", scoped)
            # Legacy unscoped call still includes everything.
            legacy = hive_board.build_board_context(p, "@w1")
            self.assertIn("无关模块噪声", legacy)

    def test_wake_cap_and_lint_cli(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / ".hive").mkdir(parents=True, exist_ok=True)
            state = {
                "tasks": {"A": {"id": "A", "worker": "@a", "status": "done", "session_id": "s1", "model": "m", "effort": "high"}},
                "members": {"@a": {"role": "worker", "status": "done", "model": "m"}},
                "wake_counts": {},
            }
            lock = threading.Lock()
            with patch.object(hive_runner, "DEFAULT_MAX_WAKE_PER_MEMBER", 2):
                for i in range(3):
                    hive_runner.wake_member_for_mention(p, state, lock, "@a", {"from": "@b", "seq": i + 1, "type": "question", "message": "hi"}, dry_run=True)
            self.assertEqual(state["wake_counts"]["@a"], 2)
            board = hive_board.read_board(p)
            self.assertEqual(sum(e["type"] == "answer" for e in board), 2)
            self.assertTrue(any("唤醒上限" in e["message"] for e in board if e["type"] == "alert"))

            plan = p / ".hive" / "plan.json"
            hive_board.write_json(plan, {"tasks": [
                {"id": "A", "worker": "a", "title": "实现看板", "owned_paths": ["dashboard.html"]},
                {"id": "B", "worker": "b", "title": "修改看板", "owned_paths": ["dashboard.html"]},
            ]})
            entry = [sys.executable, str(hive_board.SKILL_DIR / "hive_cli.py"), "lint", "-p", td, "--json"]
            res = subprocess.run(entry, check=True, capture_output=True, text=True, encoding="utf-8", timeout=10)
            rep = json.loads(res.stdout)
            self.assertIn("overlap", {w["code"] for w in rep["warnings"]})
            enriched = hive_cli._enrich_state_for_view({"tasks": {"A": {"id": "A", "title": "补充单测"}}})
            self.assertIn("守卫巢 · 测试", enriched["colonies"])
            self.assertIn("plan_lint", enriched)


if __name__ == "__main__":
    unittest.main()
