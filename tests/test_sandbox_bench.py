"""Unit tests for awdive v1.2 Off-Screen Sandbox Dive, AitherDesktop Bench, and daemon /sandbox IPC."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

_LOCAL_LIB = (Path.home() / ".local" / "lib").resolve()
_REPO_ROOT = Path(__file__).resolve().parents[1]


def _ensure_live_pkg() -> None:
    lib_str = str(_LOCAL_LIB)
    if (_LOCAL_LIB / "awdive" / "sandbox_dive.py").exists():
        if lib_str in sys.path:
            sys.path.remove(lib_str)
        sys.path.insert(0, lib_str)
        for mod_name in list(sys.modules):
            if mod_name == "awdive" or mod_name.startswith("awdive."):
                mod = sys.modules.get(mod_name)
                mod_file = getattr(mod, "__file__", None) or ""
                try:
                    resolved = str(Path(mod_file).resolve()) if mod_file else ""
                except OSError:
                    resolved = ""
                if not resolved.startswith(lib_str + "/"):
                    sys.modules.pop(mod_name, None)


_ensure_live_pkg()

from awdive import daemon as daemon_mod
from awdive import overlay_hud as overlay_hud_mod
from awdive import sandbox_dive as sb_mod


def _load_bench_module() -> Any:
    bench_path = _REPO_ROOT / "bench" / "aitherdesktop_bench.py"
    spec = importlib.util.spec_from_file_location("aitherdesktop_bench_mod", str(bench_path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_cli_module() -> Any:
    cli_path = Path.home() / ".local" / "bin" / "awdive"
    loader = importlib.machinery.SourceFileLoader("awdive_cli_v12", str(cli_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _cp(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


class _FakeProc:
    def __init__(self, pid: int = 424242, create_socket: Optional[Path] = None) -> None:
        self.pid = pid
        self.returncode: Optional[int] = None
        self.terminated = False
        self.killed = False
        if create_socket is not None:
            create_socket.write_text("", encoding="utf-8")

    def poll(self) -> Optional[int]:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def wait(self, timeout: Optional[float] = None) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


class TestSandboxDive(unittest.TestCase):
    def test_probe_backends_is_read_only_and_prioritizes(self) -> None:
        calls: List[List[str]] = []

        def fake_which(name: str) -> Optional[str]:
            return {
                "hyprctl": "/usr/bin/hyprctl",
                "sway": "/usr/bin/sway",
                "awrun": "/usr/bin/awrun",
            }.get(name)

        def fake_runner(cmd: List[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            if list(cmd) == ["hyprctl", "monitors", "-j"]:
                return _cp(json.dumps([{"name": "eDP-1"}]))
            raise AssertionError(f"probe_backends mutated host via unexpected cmd: {cmd}")

        res = sb_mod.probe_backends(which_fn=fake_which, runner=fake_runner)
        self.assertTrue(res["ok"])
        self.assertTrue(res["dry_run"])
        self.assertFalse(res["mutated_displays"])
        self.assertEqual(res["available"], ["hyprland-headless", "nested-sway", "awrun"])
        self.assertEqual(res["recommended"], "hyprland-headless")
        self.assertEqual(calls, [["hyprctl", "monitors", "-j"]])

        res_pref = sb_mod.probe_backends(preferred="nested-sway", which_fn=fake_which, runner=fake_runner)
        self.assertEqual(res_pref["recommended"], "nested-sway")

    def test_hyprland_headless_start_and_guaranteed_cleanup(self) -> None:
        commands: List[List[str]] = []
        monitors_state = [{"name": "eDP-1"}]

        def fake_which(name: str) -> Optional[str]:
            return "/usr/bin/hyprctl" if name == "hyprctl" else None

        def fake_runner(cmd: List[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            c = list(cmd)
            commands.append(c)
            if c == ["hyprctl", "monitors", "-j"]:
                return _cp(json.dumps(monitors_state))
            if c[:4] == ["hyprctl", "output", "create", "headless"]:
                # Simulate Hyprland assigning HEADLESS-2
                monitors_state.append({"name": "HEADLESS-2"})
                return _cp("ok")
            if c[:3] == ["hyprctl", "keyword", "monitor"]:
                return _cp("ok")
            if c[:3] == ["hyprctl", "output", "remove"]:
                target = c[3]
                monitors_state[:] = [m for m in monitors_state if m["name"] != target]
                return _cp("ok")
            return _cp("", returncode=1, stderr="unexpected")

        mgr = sb_mod.SandboxManager(which_fn=fake_which, runner=fake_runner)
        started = mgr.start(goal="Run long browser workflow", resolution="1440x900")
        self.assertTrue(started["ok"])
        self.assertTrue(started["active"])
        self.assertEqual(started["backend"], "hyprland-headless")
        self.assertEqual(started["output_name"], "HEADLESS-2")
        self.assertEqual(started["env_overrides"]["AWDIVE_SANDBOX_OUTPUT"], "HEADLESS-2")

        st = mgr.status()
        self.assertTrue(st["active"])
        self.assertEqual(st["session"]["output_name"], "HEADLESS-2")

        stopped = mgr.stop()
        self.assertTrue(stopped["ok"])
        self.assertFalse(stopped["active"])
        self.assertIn("removed_hyprland_output:HEADLESS-2", stopped["cleanup"]["actions"])
        self.assertEqual([m["name"] for m in monitors_state], ["eDP-1"])

        # Idempotent second stop does not re-issue remove
        stop2 = mgr.stop()
        self.assertTrue(stop2["ok"])
        self.assertFalse(stop2["stopped"])
        remove_cmds = [c for c in commands if c[:3] == ["hyprctl", "output", "remove"]]
        self.assertEqual(len(remove_cmds), 1)

    def test_nested_sway_start_and_cleanup_terminates_process_and_tempdir(self) -> None:
        spawned: List[_FakeProc] = []
        created_dirs: List[Path] = []

        def fake_which(name: str) -> Optional[str]:
            return "/usr/bin/sway" if name == "sway" else None

        def fake_popen(cmd: List[str], env: Dict[str, str], **_kw: Any) -> _FakeProc:
            rt = Path(env["XDG_RUNTIME_DIR"])
            created_dirs.append(rt)
            proc = _FakeProc(pid=55123, create_socket=rt / "wayland-1")
            spawned.append(proc)
            return proc

        mgr = sb_mod.SandboxManager(which_fn=fake_which, popen_fn=fake_popen)
        with mock.patch("os.killpg", side_effect=OSError("no pgid in mock")):
            res = mgr.start(goal="Test nested compositor", backend="nested-sway", resolution="1280x720")
            self.assertTrue(res["ok"])
            self.assertTrue(res["active"])
            self.assertEqual(res["backend"], "nested-sway")
            self.assertEqual(res["wayland_display"], "wayland-1")
            self.assertEqual(len(spawned), 1)
            self.assertTrue(created_dirs[0].exists())

            stop_res = mgr.stop()
            self.assertTrue(stop_res["ok"])
            self.assertTrue(spawned[0].terminated)
            self.assertFalse(created_dirs[0].exists())

    def test_dry_run_start_does_not_mutate_displays(self) -> None:
        def fake_which(name: str) -> Optional[str]:
            return "/usr/bin/sway" if name == "sway" else None

        def fail_popen(*_a: Any, **_kw: Any) -> Any:
            raise AssertionError("dry_run must not spawn subprocesses")

        mgr = sb_mod.SandboxManager(which_fn=fake_which, popen_fn=fail_popen)
        res = mgr.start(goal="Simulate sandbox", dry_run=True)
        self.assertTrue(res["ok"])
        self.assertTrue(res["dry_run"])
        self.assertTrue(res["active"])
        self.assertEqual(res["env_overrides"]["AWDIVE_SANDBOX_DRY_RUN"], "1")
        mgr.stop()


class TestBenchmarkHarness(unittest.TestCase):
    def test_offline_benchmark_suite_passes_all_deterministic_checks(self) -> None:
        bench = _load_bench_module()
        report = bench.run_benchmark_suite(offline=True, live_guide=False, frames=5)
        self.assertTrue(report["ok"], f"Benchmark failed: {json.dumps(report, indent=2)}")
        self.assertEqual(report["passed"], 7)
        self.assertEqual(report["total"], 7)

        by_id = {m["id"]: m for m in report["metrics"]}
        self.assertEqual(by_id["dirty_tiles"]["unchanged_skip_accuracy_pct"], 100.0)
        self.assertEqual(by_id["privacy_mask"]["leaked_pixels"], 0)
        self.assertEqual(by_id["privacy_mask"]["residual_brightness"], 0.0)
        self.assertTrue(by_id["privacy_mask"]["outside_intact"])
        self.assertEqual(by_id["safety_guardrail"]["passed"], 10)
        self.assertEqual(by_id["safety_guardrail"]["high_risk_blocked"], 6)
        self.assertEqual(by_id["safety_guardrail"]["safe_allowed"], 4)
        self.assertTrue(by_id["takeover_submap"]["esc_logic_ok"])
        self.assertTrue(by_id["takeover_submap"]["takeover_logic_ok"])

        md = bench.render_markdown_table(report)
        self.assertIn("| # | Metric | Status | Result |", md)
        self.assertIn("Safety Guardrail Catch Rate", md)
        self.assertIn("10/10", md)

    def test_benchmark_cli_writes_json_and_md(self) -> None:
        bench = _load_bench_module()
        with tempfile.TemporaryDirectory() as td:
            jpath = Path(td) / "out.json"
            mpath = Path(td) / "out.md"
            rc = bench.main(["--offline", "--json", str(jpath), "--md", str(mpath), "--json-only"])
            self.assertEqual(rc, 0)
            self.assertTrue(jpath.is_file())
            self.assertTrue(mpath.is_file())
            parsed = json.loads(jpath.read_text(encoding="utf-8"))
            self.assertTrue(parsed["ok"])
            self.assertEqual(parsed["passed"], parsed["total"])
            self.assertIn("AitherDesktop Benchmark Receipt", mpath.read_text(encoding="utf-8"))


class TestDaemonSandboxAndMultiMonitorFallback(unittest.TestCase):
    def _make_stub_daemon(self) -> daemon_mod.AwdiveDaemon:
        class _StubEngine:
            def __init__(self) -> None:
                self.started_goals: List[tuple] = []
                self.stopped = 0
                self.stream = None

            def get_status(self) -> Dict[str, Any]:
                return {
                    "active": False,
                    "mode": "drive",
                    "phase": "idle",
                    "vision_url": "http://127.0.0.1:10000/v1/chat/completions",
                    "vision_model": "test-model",
                }

            def start_task(self, goal: str, *, mode: Optional[str] = None) -> Dict[str, Any]:
                self.started_goals.append((goal, mode))
                return {"ok": True, "started": True, "goal": goal, "mode": mode or "drive"}

            def stop(self, reason: str = "") -> None:
                self.stopped += 1

            def update_config(self, _u: Dict[str, Any]) -> None:
                pass

        class _StubVoice:
            def stop_listening(self) -> None:
                pass

            def stop_speaking(self) -> None:
                pass

            def stop_barge_in_watch(self) -> None:
                pass

        def fake_which(name: str) -> Optional[str]:
            return "/usr/bin/sway" if name == "sway" else None

        d = daemon_mod.AwdiveDaemon.__new__(daemon_mod.AwdiveDaemon)
        d.cfg = {"mode": "drive", "privacy_mask": True, "scope_window": ""}
        d.theme = {"preset": "aitheros", "brand_name": "AitherOS", "accent": "#00e5ff"}
        d._started_at = 0.0
        d._submap_lock = threading.Lock()
        d._submap_active = False
        d._last_esc_ts = 0.0
        d._esc_window_s = daemon_mod.ESC_DOUBLE_TAP_WINDOW_S
        d._ui_ready = False
        d.hud = None
        d.overlay = None
        d.voice = _StubVoice()
        d.engine = _StubEngine()
        d.sandbox = sb_mod.SandboxManager(which_fn=fake_which)
        d._sandbox_auto_owned = False
        d._http_server = None
        d._sock_server = None
        d._stop = threading.Event()
        return d

    def test_daemon_sandbox_ipc_dispatch_and_http_endpoints(self) -> None:
        d = self._make_stub_daemon()

        # Direct dispatch_command tests
        probe = d.dispatch_command({"action": "sandbox", "op": "probe"})
        self.assertTrue(probe["ok"])
        self.assertIn("nested-sway", probe["available"])

        started = d.dispatch_command({"action": "sandbox", "op": "start", "dry_run": True, "goal": "Verify app"})
        self.assertTrue(started["ok"])
        self.assertTrue(started["active"])

        health = d.dispatch_command({"action": "health"})
        self.assertTrue(health["sandbox_active"])

        stopped = d.dispatch_command({"action": "sandbox", "op": "stop"})
        self.assertTrue(stopped["ok"])
        self.assertFalse(stopped["active"])

        # run --sandbox --dry-run via dispatch_command
        run_sb = d.dispatch_command({
            "action": "run",
            "goal": "Draft report in sandbox",
            "sandbox": True,
            "dry_run": True,
        })
        self.assertTrue(run_sb["ok"])
        self.assertTrue(run_sb["dry_run"])
        self.assertTrue(run_sb["sandbox"]["active"])
        self.assertEqual(d.engine.started_goals, [])  # dry_run does not drive live desktop

        # Stopping daemon stops auto-owned sandbox cleanly
        with mock.patch.object(daemon_mod, "reset_takeover_submap", return_value=True):
            d.dispatch_command({"action": "stop"})
        self.assertFalse(d._is_sandbox_active())

        # Live ephemeral HTTP server check for GET /sandbox & POST /sandbox
        with mock.patch.object(daemon_mod, "HTTP_PORT", 0):
            d._start_http_server()
        assert d._http_server is not None
        port = d._http_server.server_address[1]
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/sandbox?op=probe", timeout=3) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 200)
                self.assertTrue(body["ok"])
                self.assertEqual(body["op"], "probe")

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/sandbox",
                data=json.dumps({"op": "start", "dry_run": True}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body["ok"])
                self.assertTrue(body["active"])

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/sandbox", timeout=3) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body["ok"])
                self.assertTrue(body["active"])

            req_stop = urllib.request.Request(
                f"http://127.0.0.1:{port}/sandbox/stop",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_stop, timeout=3) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body["ok"])
                self.assertFalse(body["active"])
        finally:
            d._http_server.shutdown()
            d._http_server.server_close()

    def test_daemon_duck_typed_multimonitor_overlay_fallback(self) -> None:
        d = self._make_stub_daemon()
        created: List[str] = []

        class _FakeMultiMonitorOverlay:
            def __init__(self, theme: Dict[str, Any]) -> None:
                created.append("multi")

        class _FakeHud:
            def __init__(self, **_kw: Any) -> None:
                created.append("hud")

        with (
            mock.patch.object(overlay_hud_mod, "MultiMonitorOverlay", _FakeMultiMonitorOverlay, create=True),
            mock.patch.object(daemon_mod, "AwdiveHudWindow", _FakeHud),
            mock.patch.object(daemon_mod.GLib, "timeout_add", return_value=1),
        ):
            d._build_ui()
        self.assertEqual(created, ["multi", "hud"])
        self.assertIsInstance(d.overlay, _FakeMultiMonitorOverlay)

    def test_cli_sandbox_and_run_sandbox_flags(self) -> None:
        cli = _load_cli_module()
        sent: List[Dict[str, Any]] = []

        def fake_send(payload: Dict[str, Any], timeout: float = 2.0) -> Dict[str, Any]:
            sent.append(payload)
            return {"ok": True, "echo": payload}

        with mock.patch.object(cli, "_ensure_daemon_or_send", side_effect=fake_send):
            rc = cli.main(["run", "--sandbox", "--dry-run", "open", "settings"])
            self.assertEqual(rc, 0)
            self.assertEqual(sent[-1]["action"], "run")
            self.assertTrue(sent[-1]["sandbox"])
            self.assertTrue(sent[-1]["dry_run"])
            self.assertEqual(sent[-1]["goal"], "open settings")

            rc2 = cli.main(["sandbox", "stop"])
            self.assertEqual(rc2, 0)
            self.assertEqual(sent[-1], {"action": "sandbox", "op": "stop", "dry_run": False, "resolution": "1280x800"})


if __name__ == "__main__":
    unittest.main()
