#!/usr/bin/env python3
"""Automated regression tests for the Doubao Desktop adaptation (stdlib unittest, zero deps)."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive_desktop  # noqa: E402
import hive_doubao  # noqa: E402
import hive_cli  # noqa: E402


class _EnvPatch:
    """Temporarily replace os.environ with a controlled mapping."""

    def __init__(self, mapping):
        self.mapping = mapping

    def __enter__(self):
        self.old = dict(os.environ)
        os.environ.clear()
        os.environ.update(self.mapping)

    def __exit__(self, *exc):
        os.environ.clear()
        os.environ.update(self.old)


class MinimalEnvTests(unittest.TestCase):
    def test_strips_desktop_credentials_and_sensitive_variables(self):
        fake = {
            "PATH": "/usr/bin",
            "HOME": "/home/tester",
            "USERPROFILE": "C:\\Users\\tester",
            "TEMP": "/tmp",
            "TMP": "/tmp",
            "SystemRoot": "C:\\Windows",
            "APPDATA": "C:\\Users\\tester\\AppData\\Roaming",
            "LOCALAPPDATA": "C:\\Users\\tester\\AppData\\Local",
            "HTTP_PROXY": "http://127.0.0.1:7890",
            "HTTPS_PROXY": "http://127.0.0.1:7890",
            "NO_PROXY": "localhost",
            "DOUBAO_OFFICE_USER_ACCESS_TOKEN": "super-secret-desktop-token",
            "DOUBAO_SANDBOX_TYPE": "desktop",
            "DOUBAO_OFFICE_AGENT_NAME": "agent",
            "CUA_BASE_PACK_DIR": "C:\\cua",
            "MCP_VM_CONVERSATION_ID": "conv-1",
            "GITHUB_TOKEN": "ghp_xxx",
            "AWS_SECRET_ACCESS_KEY": "aws",
            "SOME_COOKIE": "cookie",
            "MY_API_KEY": "key",
            "HIVE_DOUBAO_BIN": "/opt/doubao",
            "RANDOM_HOST_VAR": "should-not-leak",
        }
        with _EnvPatch(fake):
            env = hive_desktop.minimal_env()
        self.assertNotIn("DOUBAO_OFFICE_USER_ACCESS_TOKEN", env)
        for key in ("DOUBAO_SANDBOX_TYPE", "DOUBAO_OFFICE_AGENT_NAME", "CUA_BASE_PACK_DIR",
                    "MCP_VM_CONVERSATION_ID", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "SOME_COOKIE",
                    "MY_API_KEY", "HIVE_DOUBAO_BIN", "RANDOM_HOST_VAR"):
            self.assertNotIn(key, env)
        self.assertNotIn("super-secret-desktop-token", json.dumps(env))
        lower_env = {k.upper(): v for k, v in env.items()}
        for key in ("PATH", "HOME", "USERPROFILE", "TEMP", "TMP", "SystemRoot", "APPDATA",
                    "LOCALAPPDATA", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"):
            self.assertEqual(lower_env.get(key.upper()), fake[key])
        self.assertEqual(env.get("PYTHONUTF8"), "1")

    def test_binary_prepends_path_without_trailing_separator(self):
        with tempfile.TemporaryDirectory() as td:
            binary = os.path.join(td, "doubao")
            with _EnvPatch({"PATH": "/usr/bin"}):
                env = hive_desktop.minimal_env(binary)
            self.assertEqual(env["PATH"], td + os.pathsep + "/usr/bin")
            self.assertFalse(env["PATH"].endswith(os.pathsep))

    def test_binary_without_path_has_no_trailing_separator(self):
        with tempfile.TemporaryDirectory() as td:
            binary = os.path.join(td, "doubao")
            with _EnvPatch({}):
                env = hive_desktop.minimal_env(binary)
            self.assertEqual(env["PATH"], td)

    def test_cli_env_is_minimal(self):
        with tempfile.TemporaryDirectory() as td:
            binary = os.path.join(td, "doubao")
            with _EnvPatch({"PATH": "/usr/bin", "DOUBAO_OFFICE_USER_ACCESS_TOKEN": "x"}):
                env = hive_desktop.cli_env(binary)
            self.assertNotIn("DOUBAO_OFFICE_USER_ACCESS_TOKEN", env)
            self.assertTrue(env["PATH"].startswith(td))


class RegistryValidationTests(unittest.TestCase):
    def test_accepts_official_and_custom_https(self):
        self.assertEqual(hive_desktop.validate_registry("https://registry.npmjs.org"),
                         "https://registry.npmjs.org/")
        self.assertEqual(hive_desktop.validate_registry("https://npm.example.com/mirror"),
                         "https://npm.example.com/mirror/")

    def test_rejects_insecure_or_injected_values(self):
        bad = [
            "", "   ", "http://registry.npmjs.org/", "-https://registry.npmjs.org/", "--registry=https://x/",
            "https://registry.npmjs.org/ --foo", "https://user:pass@registry.npmjs.org/",
            "https://registry.npmjs.org/?x=1", "https://registry.npmjs.org/#frag",
            "https://registry.npmjs.org/\nhttps://evil/", "ftp://registry.npmjs.org/",
            "https://" + "a" * 600 + ".com/",
        ]
        for value in bad:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    hive_desktop.validate_registry(value)


class AuthStatusTests(unittest.TestCase):
    def _run_auth(self, returncode=0, stdout="", side_effect=None):
        with _EnvPatch({"PATH": "/usr/bin", "DOUBAO_OFFICE_USER_ACCESS_TOKEN": "tok"}):
            with mock.patch.object(hive_desktop.subprocess, "run") as m:
                if side_effect is not None:
                    m.side_effect = side_effect
                else:
                    m.return_value = subprocess.CompletedProcess(["doubao"], returncode, stdout=stdout)
                st = hive_desktop.auth_status("/opt/doubao")
                captured = m.call_args
        return st, captured

    def test_logged_in_masks_ids(self):
        st, call = self._run_auth(0, "状态：已登录\n用户 ID：12345678\n设备 ID：102677189516384\n")
        self.assertEqual(st["state"], "logged_in")
        self.assertNotIn("102677189516384", st["message"])
        self.assertNotIn("12345678", st["message"])
        env = call.kwargs.get("env") or {}
        self.assertNotIn("DOUBAO_OFFICE_USER_ACCESS_TOKEN", env)

    def test_login_required_by_code_or_text(self):
        st, _ = self._run_auth(4, "login_required\n")
        self.assertEqual(st["state"], "login_required")
        st, _ = self._run_auth(2, "not_logged_in: please login\n")
        self.assertEqual(st["state"], "login_required")

    def test_unknown_errors_are_distinct_from_logged_out(self):
        st, _ = self._run_auth(1, "request timeout while contacting service\n")
        self.assertEqual(st["state"], "unknown")
        st, _ = self._run_auth(side_effect=OSError("boom"))
        self.assertEqual(st["state"], "unknown")
        self.assertEqual(st["returncode"], -1)


def _write_fake_cli(tmpdir: Path) -> Path:
    """A fake `doubao` implemented as a Python script (invoked through sys.executable in tests)."""
    script = tmpdir / "fake_cli.py"
    script.write_text(
        ("import json, os, sys, time\nfrom pathlib import Path\n"
         "base = Path(" + json.dumps(str(tmpdir)) + ")\n"
         "count_file = base / \"count.txt\"\n"
         "n = int(count_file.read_text()) + 1 if count_file.exists() else 1\n"
         "count_file.write_text(str(n))\n"
         "scenario_file = base / \"scenario.txt\"\n"
         "scenario = scenario_file.read_text().strip() if scenario_file.exists() else \"expired_then_ok\"\n")
        + r'''
args = sys.argv[1:]
if args[:2] == ["auth", "status"]:
    logged = (base / "logged_in").exists()
    if logged:
        print("状态：已登录")
        print("设备 ID：102677189516384")
        sys.exit(0)
    print("login_required")
    sys.exit(4)
if args[:1] == ["login"]:
    if scenario == "expired_then_ok":
        if n == 1:
            qr = base / f"qr{n}.png"; qr.write_bytes(b"\x89PNG fake")
            print(f"QR_IMAGE={qr}")
            print("二维码已过期，请重新获取")
            sys.exit(1)
        qr = base / f"qr{n}.png"; qr.write_bytes(b"\x89PNG fake")
        print(f"QR_IMAGE={qr}")
        print("登录成功")
        (base / "logged_in").write_text("1")
        sys.exit(0)
    if scenario == "transient_then_ok":
        if n <= 3:
            print("auth_unavailable: 无法连接登录服务")
            sys.exit(1)
        qr = base / f"qr{n}.png"; qr.write_bytes(b"\x89PNG fake")
        print(f"QR_IMAGE={qr}")
        (base / "logged_in").write_text("1")
        sys.exit(0)
    if scenario == "rc0_not_logged_in":
        print("登录成功")
        sys.exit(0)
    if scenario == "invalid_qr":
        bad = Path((base / "bad_qr.txt").read_text().strip())
        print(f"QR_IMAGE={bad}")
        print("failed to render qr")
        sys.exit(1)
sys.exit(1)
''',
        encoding="utf-8",
    )
    return script


class LoginWithQrTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hive-login-test-"))
        self.script = _write_fake_cli(self.tmp)
        self.slept: list[float] = []
        self._real_popen = subprocess.Popen
        self._real_run = subprocess.run

        def fake_popen(cmd, *a, **kw):
            if len(cmd) > 1 and str(cmd[0]) == sys.executable and str(cmd[1]) == str(self.script):
                return self._real_popen(cmd, *a, **kw)
            new_cmd = [sys.executable, str(self.script), *cmd[1:]]
            return self._real_popen(new_cmd, *a, **kw)

        def fake_run(cmd, *a, **kw):
            new_cmd = [sys.executable, str(self.script), *cmd[1:]]
            return self._real_run(new_cmd, *a, **kw)

        self.patches = [
            mock.patch.object(hive_desktop.subprocess, "Popen", side_effect=fake_popen),
            mock.patch.object(hive_desktop.subprocess, "run", side_effect=fake_run),
            # Keep subprocess.wait() polling sleeps out of the login backoff assertions.
            mock.patch.object(hive_desktop, "time",
                              mock.Mock(wraps=hive_desktop.time, sleep=self.slept.append)),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_expired_qr_is_refreshed_and_tail_lines_are_not_lost(self):
        (self.tmp / "scenario.txt").write_text("expired_then_ok")
        qrs: list[str] = []
        lines: list[str] = []
        res = hive_desktop.login_with_qr("doubao", timeout_sec=30, on_qr=qrs.append, on_line=lines.append)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["state"], "logged_in")
        self.assertEqual(len(qrs), 2)
        # First QR cleaned up, second kept as the final QR path.
        self.assertFalse(Path(qrs[0]).exists())
        self.assertEqual(res["qr"], qrs[1])
        self.assertIn(1.0, self.slept)
        self.assertTrue(any("二维码已过期" in ln for ln in lines))

    def test_transient_errors_use_exponential_backoff(self):
        (self.tmp / "scenario.txt").write_text("transient_then_ok")
        res = hive_desktop.login_with_qr("doubao", timeout_sec=30)
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.slept[:3], [1.0, 2.0, 4.0])

    def test_rc0_without_verified_login_is_not_success(self):
        (self.tmp / "scenario.txt").write_text("rc0_not_logged_in")
        qrs: list[str] = []
        # Exercise the three fast failures branch independently of process startup time.
        with mock.patch.object(hive_desktop.time, "monotonic", side_effect=(i / 100 for i in range(3100))):
            res = hive_desktop.login_with_qr("doubao", timeout_sec=30, on_qr=qrs.append)
        self.assertFalse(res["ok"])
        self.assertEqual(res["state"], "failed")
        self.assertEqual(qrs, [])

    def test_qr_outside_tempdir_is_rejected(self):
        (self.tmp / "scenario.txt").write_text("invalid_qr")
        # Isolate the allowed directory without writing to / or a shared filename.
        allowed = self.tmp / "allowed"
        allowed.mkdir()
        bad = self.tmp / "outside.png"
        bad.write_bytes(b"\x89PNG fake")
        (self.tmp / "bad_qr.txt").write_text(str(bad))
        qrs: list[str] = []
        lines: list[str] = []
        with mock.patch.object(hive_desktop.tempfile, "gettempdir", return_value=str(allowed)):
            res = hive_desktop.login_with_qr("doubao", timeout_sec=30, on_qr=qrs.append, on_line=lines.append)
        self.assertFalse(res["ok"])
        self.assertEqual(qrs, [])
        self.assertTrue(bad.exists(), "paths outside the temp directory must never be deleted")

    def test_callback_exceptions_are_isolated(self):
        (self.tmp / "scenario.txt").write_text("expired_then_ok")

        def boom(_):
            raise RuntimeError("callback exploded")

        res = hive_desktop.login_with_qr("doubao", timeout_sec=30, on_qr=boom, on_line=boom)
        self.assertTrue(res["ok"], res)


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hive-bootstrap-test-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.fake_exe = self.tmp / "doubao.exe"
        self.fake_exe.write_bytes(b"MZ")
        self.state_file = self.home / ".hive-mode" / "cli-state.json"
        self.node = {"node": str(self.tmp / "node.exe"), "version": "v22.23.2", "source": "desktop",
                     "npm": [str(self.tmp / "node.exe"), str(self.tmp / "npm-cli.js")]}

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_bootstrap(self, env_extra=None, runtime_exists_after=True):
        env = {"PATH": "/usr/bin", "HOME": str(self.home), "USERPROFILE": str(self.home),
               "DOUBAO_OFFICE_USER_ACCESS_TOKEN": "secret-token", "GITHUB_TOKEN": "ghp_x"}
        if env_extra:
            env.update(env_extra)
        captured = {}
        existing_calls = {"n": 0}

        def fake_cli_exe():
            existing_calls["n"] += 1
            if existing_calls["n"] == 1:
                return None
            return self.fake_exe if runtime_exists_after else None

        def fake_tree(cmd, cwd, env, timeout):
            captured.update(cmd=cmd, cwd=cwd, env=env, timeout=timeout)
            return 0, "added 1 package"

        with _EnvPatch(env), \
                mock.patch.object(hive_desktop, "find_node_runtime", return_value=self.node), \
                mock.patch.object(hive_desktop, "cli_runtime_exe", side_effect=fake_cli_exe), \
                mock.patch.object(hive_desktop, "_run_version", return_value="doubao 2.41.1"), \
                mock.patch.object(hive_desktop, "_run_process_tree", side_effect=fake_tree), \
                mock.patch.object(hive_desktop, "STATE_FILE", self.state_file):
            res = hive_desktop.bootstrap_doubao_cli()
        return res, captured

    def test_bootstrap_uses_pinned_spec_official_registry_and_clean_env(self):
        res, cap = self._run_bootstrap()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["registry"], "https://registry.npmjs.org/")
        self.assertEqual(res["path"], str(self.fake_exe))
        cmd = cap["cmd"]
        self.assertIn("@bytedance/doubao-cli@2.41.1", cmd)
        self.assertIn("--registry=https://registry.npmjs.org/", cmd)
        self.assertFalse(any("install.cjs" in part for part in cmd))
        self.assertNotIn("--ignore-scripts", cmd)
        env = cap["env"]
        self.assertNotIn("DOUBAO_OFFICE_USER_ACCESS_TOKEN", env)
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertIn("PATH", env)
        self.assertEqual(env.get("npm_config_audit"), "false")
        # npm must not inherit arbitrary user npm config via env.
        self.assertFalse(any(k.lower().startswith("npm_config_") and k.lower() not in {
            "npm_config_audit", "npm_config_fund", "npm_config_loglevel", "npm_config_update_notifier"}
            for k in env))
        state = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(state["package"], "@bytedance/doubao-cli@2.41.1")
        self.assertEqual(state["registry"], "https://registry.npmjs.org/")

    def test_bootstrap_rejects_invalid_registry_without_running_npm(self):
        for bad in ("http://registry.npmjs.org/", "-https://evil/", "https://u:p@registry.npmjs.org/"):
            with self.subTest(bad=bad):
                res, cap = self._run_bootstrap(env_extra={"HIVE_NPM_REGISTRY": bad})
                self.assertFalse(res["ok"])
                self.assertEqual(cap, {}, "npm must not be invoked with an invalid registry")

    def test_bootstrap_uses_explicit_valid_registry(self):
        res, cap = self._run_bootstrap(env_extra={"HIVE_NPM_REGISTRY": "https://npm.example.com/"})
        self.assertTrue(res["ok"], res)
        self.assertIn("--registry=https://npm.example.com/", cap["cmd"])

    def test_bootstrap_reports_prefix_oserror_without_raising(self):
        prefix = self.home / ".hive-mode" / "doubao-cli"
        prefix.parent.mkdir(parents=True, exist_ok=True)
        prefix.write_text("not a directory", encoding="utf-8")
        res, cap = self._run_bootstrap()
        self.assertFalse(res["ok"])
        self.assertIn("无法准备安装目录", res["message"])
        self.assertEqual(cap, {})

    def test_bootstrap_reports_missing_native_runtime_after_npm(self):
        res, cap = self._run_bootstrap(runtime_exists_after=False)
        self.assertFalse(res["ok"])
        self.assertIn("ignore-scripts", res["message"])


class RunVersionTests(unittest.TestCase):
    def test_run_version_uses_minimal_env(self):
        with _EnvPatch({"PATH": "/usr/bin", "DOUBAO_OFFICE_USER_ACCESS_TOKEN": "tok"}), \
                mock.patch.object(hive_desktop.subprocess, "run",
                                  return_value=subprocess.CompletedProcess(["node"], 0, stdout="v22.0.0\n")) as m:
            out = hive_desktop._run_version(["/opt/node", "--version"])
        self.assertEqual(out, "v22.0.0")
        self.assertNotIn("DOUBAO_OFFICE_USER_ACCESS_TOKEN", m.call_args.kwargs.get("env") or {})


def _rep(cli=True, auth_state="logged_in", ready=True, message="", version="doubao 2.41.1", source="native"):
    return {
        "project": "C:\\proj", "git_repo": True, "session": "terminal",
        "desktop": {"installed": True, "version": "2.40.20", "app_dir": "E:\\Doubao", "user_data": "C:\\ud",
                    "skill_roots": ["C:\\skills"], "session": False},
        "python": {"path": "D:\\Python\\python.exe", "version": "3.13.9", "bundled_in_desktop": False},
        "node": {"node": "E:\\node.exe", "version": "v22.23.2", "source": "desktop"},
        "cli": ({"path": "C:\\doubao.exe", "version": version, "native": source == "native", "source": source}
                if cli else None),
        "auth": {"state": auth_state, "returncode": 0 if auth_state == "logged_in" else 1, "message": message},
        "ram_gb": 16.0, "recommended_max_workers": 5, "ready": ready,
        "presets": hive_cli.MODEL_PRESETS,
    }


class DoctorFormatAndExitCodeTests(unittest.TestCase):
    def test_exit_code_mapping(self):
        self.assertEqual(hive_cli._doctor_exit_code(_rep(ready=True)), 0)
        self.assertEqual(hive_cli._doctor_exit_code(_rep(cli=False, auth_state="cli_missing", ready=False)), 1)
        self.assertEqual(hive_cli._doctor_exit_code(_rep(cli=False, auth_state="env_invalid", ready=False)), 4)
        self.assertEqual(hive_cli._doctor_exit_code(_rep(auth_state="login_required", ready=False)), 2)
        self.assertEqual(hive_cli._doctor_exit_code(_rep(auth_state="unknown", ready=False)), 3)
        self.assertEqual(hive_cli._doctor_exit_code(_rep(source="env", auth_state="unknown", ready=False)), 3)

    def test_fullwidth_labels_and_unknown_distinct_from_logged_out(self):
        text = hive_cli._fmt_doctor(_rep(auth_state="login_required", ready=False, message="login_required"))
        self.assertIn("运行环境：", text)
        self.assertIn("豆包桌面版：", text)
        self.assertIn("Doubao CLI：", text)
        self.assertIn("登录状态：未登录", text)
        self.assertIn("状态：未登录，请运行 `hive login` 扫码", text)
        self.assertRegex(text, r"(?m)^Python：3\.13\.9")
        unknown = hive_cli._fmt_doctor(_rep(auth_state="unknown", ready=False, message="timeout"))
        self.assertIn("登录状态：无法确认", unknown)
        self.assertIn("状态：登录态无法确认", unknown)
        self.assertNotIn("登录状态：未登录", unknown)

    def test_fmt_doctor_hides_device_id_and_shows_env_invalid(self):
        txt = hive_cli._fmt_doctor(_rep(auth_state="unknown", ready=False, message="设备 ID：102677189516384"))
        self.assertNotIn("102677189516384", txt)
        self.assertIn("设备 ID：<已隐藏>", txt)
        inv = hive_cli._fmt_doctor(_rep(cli=False, auth_state="env_invalid", ready=False,
                                        message="环境变量 HIVE_DOUBAO_BIN 指向的路径不可执行：C:\\bad"))
        self.assertIn("Doubao CLI：配置无效", inv)
        self.assertIn("状态：CLI 路径配置无效", inv)


class EnsureBackendTests(unittest.TestCase):
    def test_explicit_invalid_bin_errors_without_auto_install(self):
        with mock.patch.object(hive_cli, "find_doubao_bin",
                               side_effect=hive_doubao.DoubaoBinEnvError("bad env path")), \
                mock.patch.object(hive_cli, "bootstrap_doubao_cli") as boot:
            with self.assertRaises(SystemExit) as cm:
                hive_cli._ensure_backend()
        self.assertIn("bad env path", str(cm.exception))
        boot.assert_not_called()

    def test_missing_cli_bootstraps_and_pins_resolved_path(self):
        saved = os.environ.pop("HIVE_DOUBAO_BIN", None)
        try:
            calls = {"n": 0}

            def find():
                calls["n"] += 1
                if calls["n"] == 1:
                    raise FileNotFoundError("no cli")
                return os.environ.get("HIVE_DOUBAO_BIN")

            with mock.patch.object(hive_cli, "find_doubao_bin", side_effect=find), \
                    mock.patch.object(hive_cli, "bootstrap_doubao_cli",
                                      return_value={"ok": True, "path": "/opt/new/doubao", "message": "ok"}), \
                    mock.patch.object(hive_cli, "auth_status", return_value={"state": "logged_in"}):
                hive_cli._ensure_backend()
            self.assertEqual(os.environ.get("HIVE_DOUBAO_BIN"), "/opt/new/doubao")
        finally:
            if saved is not None:
                os.environ["HIVE_DOUBAO_BIN"] = saved
            else:
                os.environ.pop("HIVE_DOUBAO_BIN", None)

    def test_unknown_auth_state_blocks_dispatch_with_distinct_message(self):
        with mock.patch.object(hive_cli, "find_doubao_bin", return_value="/opt/doubao"), \
                mock.patch.object(hive_cli, "auth_status", return_value={"state": "unknown", "message": "timeout"}):
            with self.assertRaises(SystemExit) as cm:
                hive_cli._ensure_backend()
        self.assertIn("无法确认", str(cm.exception))


class DoctorCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hive-doctor-test-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_doctor(self, rep_seq, **flags):
        args = mock.Mock(project=str(self.tmp), json=flags.get("json", False), fix=flags.get("fix", False),
                         login=flags.get("login", False), timeout=5)
        out, err = io.StringIO(), io.StringIO()
        reps = list(rep_seq)
        side_effect = lambda pdir: reps.pop(0) if len(reps) > 1 else reps[0]
        with mock.patch.object(hive_cli, "_collect_doctor", side_effect=side_effect), \
                redirect_stdout(out), redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                hive_cli.cmd_doctor(args)
        return cm.exception.code, out.getvalue(), err.getvalue()

    def test_json_login_keeps_stdout_pure_and_streams_interaction_to_stderr(self):
        calls = []

        def fake_login(timeout, out=None):
            calls.append(out is sys.stderr)
            print("正在请求登录二维码…", file=out, flush=True)
            print("QR_IMAGE=C:\\Temp\\qr.png", file=out, flush=True)
            return True

        with mock.patch.object(hive_cli, "_run_login_flow", side_effect=fake_login):
            code, out, err = self._run_doctor([
                _rep(auth_state="login_required", ready=False),
                _rep(auth_state="logged_in", ready=True),
            ], json=True, login=True)
        self.assertEqual(code, 0)
        data = json.loads(out)  # entire stdout must be one valid JSON document
        self.assertTrue(data["ready"])
        self.assertNotIn("QR_IMAGE=", out)
        self.assertIn("QR_IMAGE=", err)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0], "login interaction must be written to stderr in --json mode")

    def test_text_login_prints_report_once_and_login_goes_to_stdout(self):
        calls = []

        def fake_login(timeout, out=None):
            calls.append(out is sys.stdout)
            return True

        with mock.patch.object(hive_cli, "_run_login_flow", side_effect=fake_login):
            code, out, err = self._run_doctor([
                _rep(auth_state="login_required", ready=False),
                _rep(auth_state="logged_in", ready=True),
            ], login=True)
        self.assertEqual(code, 0)
        self.assertEqual(out.count("Hive Mode Doctor"), 1)
        self.assertTrue(calls[0], "text mode login interaction goes to stdout")
        self.assertNotIn("Hive Mode Doctor", err)

    def test_json_ready_short_circuits_login(self):
        with mock.patch.object(hive_cli, "_run_login_flow") as login:
            code, out, _ = self._run_doctor([_rep(ready=True)], json=True, login=True)
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["ready"])
        login.assert_not_called()

    def test_fix_with_invalid_env_reports_error_and_never_bootstraps(self):
        with mock.patch.object(hive_cli, "find_doubao_bin",
                               side_effect=hive_doubao.DoubaoBinEnvError("HIVE_DOUBAO_BIN 无效")), \
                mock.patch.object(hive_cli, "bootstrap_doubao_cli") as boot:
            code, out, err = self._run_doctor(
                [_rep(cli=False, auth_state="env_invalid", ready=False, message="HIVE_DOUBAO_BIN 无效")],
                json=True, fix=True)
        self.assertEqual(code, 4)
        self.assertTrue(json.loads(out)["auth"]["state"] == "env_invalid")
        self.assertIn("HIVE_DOUBAO_BIN 无效", err)
        boot.assert_not_called()

    def test_unknown_state_exits_3(self):
        code, out, _ = self._run_doctor([_rep(auth_state="unknown", ready=False)], json=True)
        self.assertEqual(code, 3)
        self.assertTrue(json.loads(out)["auth"]["state"] == "unknown")


class LoginFlowStreamTests(unittest.TestCase):
    def test_on_qr_goes_to_given_stream_only(self):
        out, err = io.StringIO(), io.StringIO()

        def fake_login_with_qr(binary, timeout_sec=0, on_qr=None, on_line=None):
            on_qr("C:\\Temp\\qr.png")
            return {"ok": True, "state": "logged_in"}

        with mock.patch.object(hive_cli, "find_doubao_bin", return_value="/opt/doubao"), \
                mock.patch.object(hive_cli, "auth_status", return_value={"state": "login_required"}), \
                mock.patch.object(hive_cli, "login_with_qr", side_effect=fake_login_with_qr), \
                redirect_stdout(out), redirect_stderr(err):
            ok = hive_cli._run_login_flow(5, out=sys.stderr)
        self.assertTrue(ok)
        self.assertIn("QR_IMAGE=C:\\Temp\\qr.png", err.getvalue())
        self.assertEqual(out.getvalue(), "")


class WindowsCodePageTests(unittest.TestCase):
    """Ensure the CLI never crashes with UnicodeEncodeError under a legacy code page (GBK)."""

    def _run(self, args, env_extra):
        env = dict(os.environ)
        env.pop("PYTHONUTF8", None)
        env["PYTHONIOENCODING"] = "gbk"
        env.update(env_extra)
        return subprocess.run([sys.executable, str(ROOT / "hive_cli.py"), *args],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=60, env=env)

    def test_json_output_is_parseable_and_never_tracebacks_under_gbk(self):
        tmp = Path(tempfile.mkdtemp(prefix="hive-gbk-test-"))
        try:
            r = self._run(["doctor", "-p", str(tmp), "--json"],
                          {"HIVE_DOUBAO_BIN": str(tmp / "missing-doubao.exe")})
            self.assertNotIn(b"Traceback", r.stderr)
            data = json.loads(r.stdout.decode("utf-8"))
            self.assertEqual(data["auth"]["state"], "env_invalid")
            self.assertEqual(r.returncode, 4)
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)

    def test_text_output_never_tracebacks_under_gbk(self):
        tmp = Path(tempfile.mkdtemp(prefix="hive-gbk-test-"))
        try:
            r = self._run(["doctor", "-p", str(tmp)],
                          {"HIVE_DOUBAO_BIN": str(tmp / "missing-doubao.exe")})
            self.assertNotIn(b"Traceback", r.stderr)
            self.assertEqual(r.returncode, 4)
            r.stdout.decode("gbk", errors="replace")
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)