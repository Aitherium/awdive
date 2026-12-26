"""Unit tests for OmniVision + Neuron Swarms bridge, daemon wiring, and moat guard."""
from __future__ import annotations

import json
import os
import re
import socket
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
LIB_DIR = Path.home() / ".local" / "lib"


def _ensure_pkg() -> None:
    if (REPO_ROOT / "awdive" / "omnivision_neurons.py").is_file():
        root_str = str(REPO_ROOT)
        if root_str in sys.path:
            sys.path.remove(root_str)
        sys.path.insert(0, root_str)
        for mod_name in list(sys.modules):
            if mod_name == "awdive" or mod_name.startswith("awdive."):
                mod = sys.modules.get(mod_name)
                mod_file = getattr(mod, "__file__", None) or ""
                try:
                    resolved = str(Path(mod_file).resolve()) if mod_file else ""
                except OSError:
                    resolved = ""
                if not resolved.startswith(root_str + "/"):
                    sys.modules.pop(mod_name, None)
    elif str(LIB_DIR) not in sys.path:
        sys.path.insert(0, str(LIB_DIR))


_ensure_pkg()

from awdive import daemon as daemon_mod
from awdive import omnivision_neurons as omnivision_neurons_mod
from awdive.omnivision_neurons import (
    OmniVisionNeuronBridge,
    _resolve_pillar_neuron,
)


def _unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _MockServiceServer:
    """Reusable loopback HTTP server capturing all incoming requests."""

    def __init__(self, routes: Dict[Tuple[str, str], Any]) -> None:
        self.routes = routes
        self.requests: List[Dict[str, Any]] = []
        self._lock = threading.Lock()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

            def _handle(self, method: str) -> None:
                path = self.path.split("?", 1)[0]
                n = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(n) if n > 0 else b""
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    body = {"raw": raw.decode("utf-8", errors="replace")}
                rec = {
                    "method": method,
                    "path": path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
                with parent._lock:
                    parent.requests.append(rec)

                handler_spec = parent.routes.get((method, path))
                if handler_spec is None:
                    self._send(404, {"ok": False, "error": f"not found: {method} {path}"})
                    return
                if callable(handler_spec):
                    code, resp = handler_spec(rec)
                else:
                    code, resp = handler_spec
                self._send(code, resp)

            def _send(self, code: int, obj: Dict[str, Any]) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                self._handle("GET")

            def do_POST(self) -> None:
                self._handle("POST")

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._srv.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()

    def snapshot_requests(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self.requests)


class _StubEngine:
    def __init__(self, status: Dict[str, Any]) -> None:
        self._status = dict(status)

    def get_status(self) -> Dict[str, Any]:
        return dict(self._status)


class TestOmniVisionNeuronBridge(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.obs_path = self.root / "vision" / "observations.jsonl"
        self.state_path = self.root / "runtime" / "state.json"
        self.tok_path = self.root / "daemon-token"
        self.tok_path.write_text("test-local-token-xyz\n", encoding="utf-8")

        self.a2a_should_fail = False

        def _handle_a2a(rec: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
            if self.a2a_should_fail:
                return 503, {"jsonrpc": "2.0", "id": rec["body"].get("id"), "error": {"code": -32000, "message": "busy"}}
            return 200, {
                "jsonrpc": "2.0",
                "id": rec["body"].get("id"),
                "result": {
                    "id": "task-123",
                    "status": {
                        "state": "completed",
                        "message": {
                            "role": "agent",
                            "parts": [{"kind": "text", "text": "Swarm A2A plan ready."}],
                        },
                    },
                    "metadata": {
                        "mode": "a2a_mesh",
                        "node": "local_5070",
                        "model": "Ternary-Bonsai-2-4B-PTQ1_0",
                        "tag": "a2a->5070",
                        "turns": [{"spirit": "aither", "text": "Swarm A2A plan ready."}],
                    },
                },
            }

        def _handle_agent_chat(rec: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
            tok = rec["headers"].get("x-aither-local-token", "")
            if tok != "test-local-token-xyz":
                return 401, {"error": "unauthorized"}
            return 200, {
                "response": "Agent spine completed research.",
                "model": "local-agent-v4",
                "tool_calls": ["web_search"],
                "session_id": rec["body"].get("session_id", "awdive-swarm"),
            }

        self.ctx_srv = _MockServiceServer(
            {
                ("GET", "/health"): (200, {"ok": True, "service": "awnix-contextd", "uptime_s": 12.3, "subscribers": 2}),
                ("GET", "/context"): (200, {"ok": True, "active_app": "foot", "workspace": 1, "mic_busy": False}),
                ("POST", "/event"): (200, {"ok": True, "event": {"seq": 1}}),
            }
        )
        self.mc_srv = _MockServiceServer(
            {
                ("GET", "/health"): (200, {"ok": True, "service": "awnix-mission-control", "port": 9446, "mode": "a2a_mesh"}),
                ("GET", "/api/cognitive/state"): (
                    200,
                    {
                        "ok": True,
                        "model": {"real_gguf": "Ternary-Bonsai-2-4B-PTQ1_0.gguf"},
                        "pillars": {"p1_intent": {"domain": "code"}},
                        "neurons": [
                            {"id": "window_context", "hot": True},
                            {"id": "aither", "hot": True},
                            {"id": "decision_gate", "hot": False},
                        ],
                    },
                ),
                ("POST", "/api/cognitive/event"): (200, {"ok": True}),
                ("POST", "/a2a"): _handle_a2a,
            }
        )
        self.agent_srv = _MockServiceServer(
            {
                ("GET", "/health"): (200, {"status": "healthy", "agent": "aither", "version": "4.2.2", "llm_backend": "vllm"}),
                ("POST", "/chat"): _handle_agent_chat,
            }
        )
        self.desk_srv = _MockServiceServer(
            {
                ("GET", "/health"): (200, {"ok": True, "lastState": {"phase": "active", "activity": "idle"}}),
                ("POST", "/events"): (200, {"ok": True}),
            }
        )

        self.bridge = OmniVisionNeuronBridge(
            contextd_url=self.ctx_srv.url,
            mission_control_url=self.mc_srv.url,
            agent_url=self.agent_srv.url,
            awdesk_url=self.desk_srv.url,
            observations_path=self.obs_path,
            state_path=self.state_path,
            daemon_token_path=self.tok_path,
            http_timeout_s=1.0,
            swarm_timeout_s=3.0,
        )

    def tearDown(self) -> None:
        self.bridge.close()
        self.ctx_srv.close()
        self.mc_srv.close()
        self.agent_srv.close()
        self.desk_srv.close()
        self.td.cleanup()

    def test_omnivision_read_and_write_roundtrip(self) -> None:
        self.obs_path.parent.mkdir(parents=True, exist_ok=True)
        self.obs_path.write_text(
            "\n".join(
                [
                    json.dumps({"ts": "2026-12-15T10:00:00Z", "source": "screen", "observation": "Terminal open"}),
                    "not-valid-json",
                    json.dumps({"ts": "2026-12-15T10:01:00Z", "source": "camera", "observation": "Desk clear"}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps({"state": "watching", "interval_s": 5}), encoding="utf-8")

        ctx = self.bridge.read_omnivision_context(limit=5)
        self.assertTrue(ctx["ok"])
        self.assertEqual(ctx["count"], 2)
        self.assertTrue(ctx["watching"])
        self.assertEqual(ctx["latest"]["observation"], "Desk clear")

        emitted = self.bridge.emit_omnivision_observation(
            "annotation",
            "Highlighted Save button",
            {"count": 1},
        )
        self.assertTrue(emitted["ok"])
        self.assertTrue(emitted["file_ok"])
        self.assertTrue(emitted["contextd_ok"])
        self.assertEqual(emitted["event_type"], "awdive.annotation")

        ctx2 = self.bridge.read_omnivision_context(limit=2)
        self.assertEqual(ctx2["count"], 2)
        self.assertEqual(ctx2["latest"]["source"], "awdive")
        self.assertEqual(ctx2["latest"]["kind"], "annotation")
        self.assertEqual(ctx2["latest"]["observation"], "Highlighted Save button")

        ctx_posts = [r for r in self.ctx_srv.snapshot_requests() if r["method"] == "POST" and r["path"] == "/event"]
        self.assertEqual(len(ctx_posts), 1)
        self.assertEqual(ctx_posts[0]["body"]["type"], "awdive.annotation")
        self.assertEqual(ctx_posts[0]["body"]["source"], "awdive")

    def test_neuron_pulse_routes_to_contextd_mission_control_and_awdesk(self) -> None:
        self.assertEqual(_resolve_pillar_neuron("vision", "screen"), ("P1", "window_context"))
        self.assertEqual(_resolve_pillar_neuron("motor", "click"), ("P5", "skill_adapter"))
        self.assertEqual(_resolve_pillar_neuron("voice", "mic"), ("P4", "fairy_voice"))
        self.assertEqual(_resolve_pillar_neuron("safety", "takeover"), ("P6", "decision_gate"))
        self.assertEqual(_resolve_pillar_neuron("executive", "done"), ("P4", "aither"))

        res = self.bridge.emit_neuron_pulse("safety", "takeover", 1.5, "Physical mouse takeover pause")
        self.assertTrue(res["ok"])
        self.assertEqual(res["pulse"]["intensity"], 1.0)
        self.assertEqual(res["pulse"]["canonical_pillar"], "P6")
        self.assertEqual(res["pulse"]["spine_neuron"], "decision_gate")
        self.assertTrue(res["targets"]["contextd"]["ok"])
        self.assertTrue(res["targets"]["mission_control"]["ok"])
        self.assertTrue(res["targets"]["awdesk"]["ok"])

        ctx_posts = [r for r in self.ctx_srv.snapshot_requests() if r["path"] == "/event"]
        mc_posts = [r for r in self.mc_srv.snapshot_requests() if r["path"] == "/api/cognitive/event"]
        desk_posts = [r for r in self.desk_srv.snapshot_requests() if r["path"] == "/events"]
        self.assertEqual(ctx_posts[-1]["body"]["type"], "neuron.pulse")
        self.assertEqual(mc_posts[-1]["body"]["neuron"], "decision_gate")
        self.assertEqual(mc_posts[-1]["body"]["pillar"], "P6")
        self.assertEqual(desk_posts[-1]["body"]["type"], "state")
        self.assertEqual(desk_posts[-1]["body"]["state"]["phase"], "inactive")

    def test_swarm_dispatch_a2a_and_agent_failover(self) -> None:
        res = self.bridge.dispatch_neuron_swarm(
            "Summarize open services",
            context={"active_app": "foot"},
            spirit="atlas",
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["backend"], "mission_control_a2a")
        self.assertEqual(res["response"], "Swarm A2A plan ready.")
        self.assertEqual(res["node"], "local_5070")

        a2a_reqs = [r for r in self.mc_srv.snapshot_requests() if r["path"] == "/a2a"]
        self.assertEqual(len(a2a_reqs), 1)
        self.assertEqual(a2a_reqs[0]["body"]["method"], "message/send")
        self.assertEqual(a2a_reqs[0]["body"]["params"]["metadata"]["spirit"], "atlas")

        # Now force A2A failure -> automatic failover to awsh-agent with daemon token
        self.a2a_should_fail = True
        res2 = self.bridge.dispatch_neuron_swarm("Research kernel patch", context={"workspace": 2})
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["backend"], "awsh_agent")
        self.assertEqual(res2["response"], "Agent spine completed research.")
        self.assertEqual(res2["tool_calls"], ["web_search"])

        agent_reqs = [r for r in self.agent_srv.snapshot_requests() if r["path"] == "/chat"]
        self.assertEqual(len(agent_reqs), 1)
        self.assertEqual(agent_reqs[0]["headers"]["x-aither-local-token"], "test-local-token-xyz")

    def test_probe_integrations_online_and_offline_fail_soft(self) -> None:
        self.obs_path.parent.mkdir(parents=True, exist_ok=True)
        self.obs_path.write_text(json.dumps({"ts": "2026-12-15T10:00:00Z", "source": "awdive", "observation": "ok"}) + "\n", encoding="utf-8")

        live = self.bridge.probe_integrations()
        self.assertTrue(live["ok"])
        self.assertTrue(live["any_online"])
        self.assertEqual(live["online_count"], 5)
        self.assertEqual(live["services"]["mission_control"]["neurons_hot"], 2)
        self.assertEqual(live["services"]["mission_control"]["neurons_total"], 3)
        self.assertTrue(live["services"]["awsh_agent"]["token_present"])

        # Offline fail-soft behavior against closed ports
        dead_port = _unused_port()
        dead_url = f"http://127.0.0.1:{dead_port}"
        offline_bridge = OmniVisionNeuronBridge(
            contextd_url=dead_url,
            mission_control_url=dead_url,
            agent_url=dead_url,
            awdesk_url=dead_url,
            observations_path=self.root / "missing" / "observations.jsonl",
            state_path=self.root / "missing" / "state.json",
            daemon_token_path=self.root / "missing" / "token",
            http_timeout_s=0.25,
            swarm_timeout_s=1.0,
        )
        try:
            probe = offline_bridge.probe_integrations()
            self.assertTrue(probe["ok"])
            self.assertFalse(probe["services"]["contextd"]["online"])
            self.assertFalse(probe["services"]["mission_control"]["online"])
            self.assertFalse(probe["services"]["awsh_agent"]["online"])
            self.assertFalse(probe["services"]["awdesk"]["online"])

            pulse = offline_bridge.emit_neuron_pulse("vision", "window_context", 0.7, "offline test")
            self.assertFalse(pulse["ok"])

            sw = offline_bridge.dispatch_neuron_swarm("test offline swarm")
            self.assertFalse(sw["ok"])
            self.assertEqual(len(sw["attempts"]), 2)
        finally:
            offline_bridge.close()

    def test_env_var_configurability(self) -> None:
        env = {
            "AWDIVE_CONTEXTD_URL": self.ctx_srv.url,
            "AWDIVE_MISSION_CONTROL_URL": self.mc_srv.url,
            "AWDIVE_AGENT_URL": self.agent_srv.url,
            "AWDIVE_AWDESK_URL": self.desk_srv.url,
            "AWDIVE_OMNIVISION_LOG": str(self.obs_path),
            "AWDIVE_OMNIVISION_STATE": str(self.state_path),
            "AWDIVE_DAEMON_TOKEN_PATH": str(self.tok_path),
        }
        with mock.patch.dict(os.environ, env, clear=False):
            br = OmniVisionNeuronBridge()
            try:
                self.assertEqual(br.contextd_url, self.ctx_srv.url)
                self.assertEqual(br.mission_control_url, self.mc_srv.url)
                self.assertEqual(br.agent_url, self.agent_srv.url)
                self.assertEqual(br.awdesk_url, self.desk_srv.url)
                self.assertEqual(br.observations_path, self.obs_path)
                self.assertEqual(br.state_path, self.state_path)
                self.assertEqual(br.daemon_token_path, self.tok_path)
            finally:
                br.close()

    def test_daemon_wiring_state_pulses_and_dispatch_commands(self) -> None:
        d = daemon_mod.AwdiveDaemon.__new__(daemon_mod.AwdiveDaemon)
        d.cfg = {"mode": "drive", "privacy_mask": True, "scope_window": ""}
        d.theme = {"preset": "aitheros", "brand_name": "AitherOS", "accent": "#00e5ff"}
        d._started_at = time.time()
        d._submap_lock = threading.Lock()
        d._submap_active = False
        d._last_esc_ts = 0.0
        d._esc_window_s = 0.55
        d._ui_ready = False
        d._last_bridge_sig = None
        d.hud = None
        d.overlay = None
        d.sandbox = None
        d.voice = mock.Mock()
        d.engine = _StubEngine({"active": True, "mode": "drive", "phase": "seeing", "goal": "Open browser", "step": 1})
        d.bridge = self.bridge

        with mock.patch.object(daemon_mod, "enter_takeover_submap", return_value=True), \
             mock.patch.object(daemon_mod, "reset_takeover_submap", return_value=True):
            d._on_engine_state({"active": True, "mode": "drive", "phase": "seeing", "goal": "Open browser", "step": 1})
            d._on_engine_state({"active": True, "mode": "drive", "phase": "acting", "goal": "Open browser", "step": 1, "last_action": "click"})
            d._on_engine_state({"active": False, "mode": "drive", "phase": "paused_takeover", "paused_takeover": True, "goal": "Open browser", "step": 1})
            d._on_annotations([{"type": "circle", "label": "Menu"}])
            d._on_confirm({"reason": "Delete files", "high_risk": True})

        # Wait briefly for background thread pool to drain
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            mc_events = [r for r in self.mc_srv.snapshot_requests() if r["path"] == "/api/cognitive/event"]
            if len(mc_events) >= 5:
                break
            time.sleep(0.05)

        mc_neurons = [r["body"]["neuron"] for r in self.mc_srv.snapshot_requests() if r["path"] == "/api/cognitive/event"]
        self.assertIn("window_context", mc_neurons)
        self.assertIn("skill_adapter", mc_neurons)
        self.assertIn("decision_gate", mc_neurons)
        self.assertIn("iris", mc_neurons)

        # Dispatch commands: integrations, omnivision read/push, swarm, status
        r_int = d.dispatch_command({"action": "integrations"})
        self.assertTrue(r_int["ok"])
        self.assertEqual(r_int["online_count"], 5)

        r_push = d.dispatch_command({"action": "omnivision", "push": True, "kind": "test", "summary": "Smoke obs"})
        self.assertTrue(r_push["ok"])
        self.assertTrue(r_push["file_ok"])

        r_read = d.dispatch_command({"action": "omnivision", "limit": 3})
        self.assertTrue(r_read["ok"])
        self.assertGreaterEqual(r_read["count"], 1)

        r_swarm = d.dispatch_command({"action": "swarm", "goal": "Check cluster health"})
        self.assertTrue(r_swarm["ok"])
        self.assertEqual(r_swarm["backend"], "mission_control_a2a")

        r_status = d.dispatch_command({"action": "status"})
        self.assertTrue(r_status["ok"])
        self.assertIn("integrations", r_status)
        self.assertTrue(r_status["integrations"]["probed"])
        self.assertGreaterEqual(r_status["integrations"]["stats"]["pulses_emitted"], 5)

    def test_contextd_unix_socket_fallback_and_event_post(self) -> None:
        uds_requests: List[Dict[str, Any]] = []
        uds_lock = threading.Lock()
        uds_context_ok = True

        class UnixHandler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

            def _handle(self, method: str) -> None:
                path = self.path.split("?", 1)[0]
                n = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(n) if n > 0 else b""
                body = json.loads(raw.decode("utf-8")) if raw else {}
                with uds_lock:
                    uds_requests.append({"method": method, "path": path, "body": body})
                if method == "GET" and path == "/health":
                    self._send(200, {"status": "healthy", "service": "aitherd-user", "uptime_s": 42.0, "subscribers": 1})
                elif method == "GET" and path == "/context":
                    self._send(
                        200,
                        {
                            "ok": uds_context_ok,
                            "retired_tcp_port": 9447,
                            "subscribers": 1,
                            "state": {"active_window": "foot", "workspace": "2", "mic_busy": True},
                        },
                    )
                elif method == "POST" and path == "/context/event":
                    self._send(200, {"ok": True, "event": {"seq": len(uds_requests)}})
                else:
                    self._send(404, {"ok": False})

            def _send(self, code: int, obj: Dict[str, Any]) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                self._handle("GET")

            def do_POST(self) -> None:
                self._handle("POST")

        class UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        sock_path = self.root / "user.sock"
        srv = UnixHTTPServer(str(sock_path), UnixHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        dead_port = _unused_port()
        dead_url = f"http://127.0.0.1:{dead_port}"
        try:
            with mock.patch.object(omnivision_neurons_mod, "DEFAULT_CONTEXTD_URL", dead_url), \
                 mock.patch.dict(os.environ, {"AITHERD_USER_SOCK": str(sock_path)}, clear=False):
                br = OmniVisionNeuronBridge(
                    contextd_url=dead_url,
                    mission_control_url=self.mc_srv.url,
                    agent_url=self.agent_srv.url,
                    awdesk_url=self.desk_srv.url,
                    observations_path=self.obs_path,
                    state_path=self.state_path,
                    daemon_token_path=self.tok_path,
                    http_timeout_s=0.5,
                )
                try:
                    probe = br.probe_integrations()
                    self.assertTrue(probe["ok"])
                    ctx_svc = probe["services"]["contextd"]
                    self.assertTrue(ctx_svc["online"])
                    self.assertEqual(ctx_svc["service"], "aitherd-user")
                    self.assertEqual(ctx_svc["retired_tcp_port"], 9447)
                    self.assertEqual(ctx_svc["active_app"], "foot")
                    self.assertEqual(ctx_svc["workspace"], "2")
                    self.assertTrue(ctx_svc["mic_busy"])

                    obs_res = br.emit_omnivision_observation("vision", "UDS contextd check")
                    self.assertTrue(obs_res["contextd_ok"])
                    pulse_res = br.emit_neuron_pulse("vision", "window_context", 0.7, "UDS pulse")
                    self.assertTrue(pulse_res["targets"]["contextd"]["ok"])

                    uds_context_ok = False
                    bad_probe = br._probe_contextd()
                    self.assertFalse(bad_probe["online"])
                finally:
                    br.close()
        finally:
            srv.shutdown()
            srv.server_close()

        posted = [r for r in uds_requests if r["method"] == "POST" and r["path"] == "/context/event"]
        self.assertEqual(len(posted), 2)

    def test_moat_guard_no_private_ips_or_hardcoded_user_paths(self) -> None:
        private_ip_re = re.compile(r"\b100\.64\.\d+\.\d+\b")
        hardcoded_home_re = re.compile(r"/(?:var/)?home/[a-zA-Z0-9._-]+")

        pkg_dir = REPO_ROOT / "awdive" if (REPO_ROOT / "awdive" / "omnivision_neurons.py").is_file() else (LIB_DIR / "awdive")
        files = [
            pkg_dir / "omnivision_neurons.py",
            pkg_dir / "daemon.py",
            (REPO_ROOT / "bin" / "awdive") if (REPO_ROOT / "bin" / "awdive").is_file() else (Path.home() / ".local" / "bin" / "awdive"),
            Path(__file__).resolve(),
        ]
        for path in files:
            self.assertTrue(path.is_file(), f"missing file: {path}")
            txt = path.read_text(encoding="utf-8", errors="ignore")
            self.assertIsNone(private_ip_re.search(txt), f"private Tailnet IP leaked in {path.name}")
            self.assertIsNone(hardcoded_home_re.search(txt), f"hardcoded user home path leaked in {path.name}")


if __name__ == "__main__":
    unittest.main()
