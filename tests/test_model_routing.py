"""Unit tests for awdive Phase 2 model routing, schema v2 migration, 4-tier OS theme, and single-slot grounder dedup."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
from _pkg_isolation import ensure_worktree_pkg  # noqa: E402

ensure_worktree_pkg()

from awdive import agent_engine, config as awconfig


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self, _n: int = -1) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _make_engine(cfg: dict) -> agent_engine.AwdiveEngine:
    base_cfg = {
        "mode": "drive",
        "speed_tier": "fastest",
        "cursor_speed": "instant",
        "voice_feedback": False,
        "local_first_ms": 1800,
    }
    base_cfg.update(cfg)
    with mock.patch.object(
        agent_engine,
        "probe_vision_backend",
        return_value=(base_cfg.get("vision_url", ""), base_cfg.get("vision_model", "")),
    ), mock.patch.object(
        agent_engine,
        "probe_grounder_backend",
        return_value=(base_cfg.get("grounder_url", ""), base_cfg.get("grounder_model", "")),
    ):
        eng = agent_engine.AwdiveEngine(cfg=base_cfg)
    eng.input = mock.MagicMock()
    return eng


class TestAwdiveConfigMigrationAndTiers(unittest.TestCase):
    def test_v1_to_v2_migration_clears_stale_4b_pin_and_clamps_local_first_ms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_file = Path(td) / "awdive.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "vision_url": "http://127.0.0.1:10000/v1/chat/completions",
                        "vision_model": "aitherbits-4b-v3-omni",
                        "grounder_url": "http://127.0.0.1:10000/v1/chat/completions",
                        "grounder_model": "aitherbits-4b-v3-omni",
                        "local_first_ms": 8000,
                    }
                ),
                encoding="utf-8",
            )
            loaded = awconfig.load_config(path=cfg_file)
            self.assertEqual(loaded["schema"], awconfig.CONFIG_SCHEMA_VERSION)
            self.assertEqual(loaded["vision_model"], "")
            self.assertEqual(loaded["grounder_url"], "auto")
            self.assertEqual(loaded["grounder_model"], "")
            self.assertEqual(loaded["local_first_ms"], 1800)

            # Persisted v2 file preserves subsequent explicit user opt-in
            persisted = json.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertEqual(persisted["schema"], 2)
            persisted["vision_model"] = "aitherbits-4b-v3-omni"
            persisted["local_first_ms"] = 6000
            cfg_file.write_text(json.dumps(persisted), encoding="utf-8")
            loaded2 = awconfig.load_config(path=cfg_file)
            self.assertEqual(loaded2["vision_model"], "aitherbits-4b-v3-omni")
            self.assertEqual(loaded2["local_first_ms"], 6000)

    def test_load_os_theme_supports_all_four_tiers_and_both_desktop_json_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            aither_desk = home / ".config" / "aither" / "desktop.json"
            awnix_desk = home / ".config" / "awnix" / "desktop.json"
            awnix_desk.parent.mkdir(parents=True, exist_ok=True)
            awnix_desk.write_text(json.dumps({"ui_shell": "fairies"}), encoding="utf-8")
            missing_dg = home / ".config" / "awnix" / "theme" / "missing.json"

            with mock.patch.object(awconfig, "DESKTOP_CFG_PATH", aither_desk), mock.patch.object(
                awconfig, "LEGACY_DESKTOP_CFG_PATH", awnix_desk
            ):
                theme_fairies = awconfig.load_os_theme(
                    darkglass_path=missing_dg, desktop_path=aither_desk
                )
            self.assertEqual(theme_fairies["ui_shell"], "fairies")
            self.assertIn("FAIRIES", theme_fairies["brand_name"])

            # Canonical ~/.config/aither/desktop.json overrides legacy path when present
            aither_desk.parent.mkdir(parents=True, exist_ok=True)
            aither_desk.write_text(json.dumps({"ui_shell": "homeos"}), encoding="utf-8")
            with mock.patch.object(awconfig, "DESKTOP_CFG_PATH", aither_desk), mock.patch.object(
                awconfig, "LEGACY_DESKTOP_CFG_PATH", awnix_desk
            ):
                theme_hearth = awconfig.load_os_theme(
                    darkglass_path=missing_dg, desktop_path=aither_desk
                )
            self.assertEqual(theme_hearth["ui_shell"], "hearth")


class TestAwdiveOmniDiscoveryAndGrounderDedup(unittest.TestCase):
    def setUp(self) -> None:
        agent_engine._ENDPOINT_HEALTH_CACHE.clear()

    def test_probe_vision_backend_prefers_aithercore_14b_omni_on_local_port(self) -> None:
        def _fake_urlopen(url, timeout=2.0, context=None):
            if str(url).startswith("http://127.0.0.1:10000/v1/models"):
                return _FakeHTTPResponse(
                    {"data": [{"id": "aithercore-14b-omni"}, {"id": "aithercore-14b"}]}
                )
            raise OSError("offline")

        with mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_urlopen):
            url, model = agent_engine.probe_vision_backend({})
        self.assertEqual(url, "http://127.0.0.1:10000/v1/chat/completions")
        self.assertEqual(model, "aithercore-14b-omni")

    def test_probe_grounder_backend_verifies_models_when_model_empty_or_flag_set(self) -> None:
        def _fake_urlopen(url, timeout=1.0, context=None):
            if str(url).endswith("/v1/models"):
                return _FakeHTTPResponse({"data": [{"id": "aithercore-14b-omni"}]})
            raise OSError("offline")

        with mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_urlopen):
            g_url, g_model = agent_engine.probe_grounder_backend(
                {"grounder_url": "http://127.0.0.1:10000", "grounder_model": ""}
            )
            self.assertEqual(g_url, "http://127.0.0.1:10000/v1/chat/completions")
            self.assertEqual(g_model, "aithercore-14b-omni")

            g_url2, g_model2 = agent_engine.probe_grounder_backend(
                {
                    "grounder_url": "http://127.0.0.1:10000",
                    "grounder_model": "stale-missing-model",
                    "verify_grounder_models": True,
                }
            )
            self.assertEqual(g_url2, "http://127.0.0.1:10000/v1/chat/completions")
            self.assertEqual(g_model2, "aithercore-14b-omni")

    def test_single_slot_grounder_dedup_skips_same_endpoint_and_keeps_distinct_endpoint(self) -> None:
        eng = _make_engine(
            {
                "vision_url": "http://127.0.0.1:10000/v1/chat/completions",
                "vision_model": "aithercore-14b-omni",
                "grounder_url": "http://127.0.0.1:10000/v1/chat/completions",
                "grounder_model": "aithercore-14b-omni",
            }
        )
        eng._vision_url = "http://127.0.0.1:10000/v1/chat/completions"
        eng._vision_model = "aithercore-14b-omni"

        # Same (url, model) -> redundant, skip duplicate click refinement
        self.assertFalse(eng._should_refine_click({"type": "click", "x": 500, "y": 500, "label": "Submit"}))

        # Distinct grounder port -> NOT redundant, refine normally
        eng.cfg["grounder_url"] = "http://127.0.0.1:19995/v1/chat/completions"
        eng.cfg["grounder_model"] = "aitherbits-4b-v3-omni"
        self.assertTrue(eng._should_refine_click({"type": "click", "x": 500, "y": 500, "label": "Submit"}))

    def test_resolve_vision_candidates_does_not_duplicate_discovered_local_10000(self) -> None:
        eng = _make_engine({"vision_url": "", "vision_model": ""})
        eng._vision_url = "http://127.0.0.1:10000/v1/chat/completions"
        eng._vision_model = "aithercore-14b-omni"
        cands = eng._resolve_vision_candidates()
        local_entries = [pair for pair in cands if "127.0.0.1:10000" in pair[0]]
        self.assertEqual(local_entries, [("http://127.0.0.1:10000/v1/chat/completions", "aithercore-14b-omni")])

    def test_task_complexity_os_tier_awzeal_capacity_and_route_emission(self) -> None:
        from awdive import model_router
        from awdive.screen_stream import ScreenFrame

        self.assertEqual(model_router.classify_task_complexity("click Save", has_frame=True)[0], "quick_control")
        self.assertEqual(model_router.classify_task_complexity("turn volume down", is_voice=True)[0], "voice_turn")
        self.assertEqual(model_router.classify_task_complexity("design a new settings dashboard panel")[0], "ui_synthesis")
        self.assertEqual(model_router.classify_task_complexity("analyze and compare why the build failed")[0], "deep_reasoning")
        self.assertEqual(model_router.classify_task_complexity("click the blue submit button in the dialog")[0], "vision_grounding")

        with tempfile.TemporaryDirectory() as td:
            tf = Path(td) / "os-tier.json"
            tf.write_text(json.dumps({"version": 1, "tier": "hearth"}), encoding="utf-8")
            dp = Path(td) / "missing-desktop.json"
            self.assertEqual(model_router.read_os_tier(desktop_path=dp, legacy_desktop_path=dp, tier_file=tf), "homeos")

        # awzeal draining/leased demotes :10000 behind healthy :8150
        eng = _make_engine({
            "vision_url": "http://127.0.0.1:10000/v1/chat/completions",
            "vision_model": "aitherzeal-35b",
        })
        cands_busy = eng._resolve_vision_candidates(
            task_class="quick_control",
            os_tier="homeos",
            awzeal_cap={"online": True, "draining": True, "leased": False},
        )
        self.assertFalse("127.0.0.1:10000" in cands_busy[0][0])

        # set_model_route_preference & read-back
        route = eng.set_model_route_preference("fast")
        self.assertEqual(route["schema"], "aither.model_route.v1")
        self.assertEqual(route["preference"], "fast")
        self.assertEqual(eng.get_status()["model_route"]["schema"], "aither.model_route.v1")

        # _call_vision_model emits aither.model_route.v1 and fallback_used=True on failover
        fr = ScreenFrame(ts=1.0, width=320, height=200, logical_w=320, logical_h=200, monitor_x=0, monitor_y=0, monitor_name="eDP-1", jpeg_bytes=b"\xff\xd8\xff\xd9", b64_jpeg="AAAA")
        call_urls = []

        def _fake_urlopen(req, timeout=5.0, context=None):
            call_urls.append(req.full_url)
            if "127.0.0.1:10000" in req.full_url:
                raise OSError("local busy")
            return _FakeHTTPResponse({
                "choices": [{"message": {"content": '{"thought":"ok","actions":[{"type":"done","summary":"done"}]}'}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
            })

        with mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_urlopen):
            plan = eng._call_vision_model(fr, "analyze why tests failed", [])
        self.assertEqual(plan["actions"][0]["type"], "done")
        st_route = eng.get_model_route()
        self.assertEqual(st_route["schema"], "aither.model_route.v1")
        self.assertTrue(st_route["fallback_used"])
        self.assertEqual(st_route["task_class"], "deep_reasoning")

    def test_probe_awzeal_capacity_http_client_and_vlm_urlopen_isolation(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        from awdive import model_router
        from awdive.screen_stream import ScreenFrame

        class _CapHandler(BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/v1/gpu/lease":
                    body = json.dumps({"leased": False, "draining": True, "vram_free_mib": 4096}).encode("utf-8")
                elif self.path == "/health":
                    body = json.dumps({"ok": True, "active_slots": 1, "n_slots": 2}).encode("utf-8")
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _CapHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            cap = model_router.probe_awzeal_capacity(f"http://127.0.0.1:{srv.server_address[1]}", allow_in_tests=True)
            self.assertTrue(cap["online"])
            self.assertTrue(cap["draining"])
            self.assertEqual(cap["vram_free_mib"], 4096.0)
        finally:
            srv.shutdown()
            srv.server_close()

        eng = _make_engine({
            "vision_url": "http://127.0.0.1:10000/v1/chat/completions",
            "vision_model": "aithercore-14b-omni",
        })
        fr = ScreenFrame(ts=1.0, width=320, height=200, logical_w=320, logical_h=200, monitor_x=0, monitor_y=0, monitor_name="eDP-1", jpeg_bytes=b"\xff\xd8\xff\xd9", b64_jpeg="AAAA")
        fake_resp = _FakeHTTPResponse({
            "choices": [{"message": {"content": '{"thought":"ok","actions":[{"type":"done","summary":"ok"}]}'}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 4, "total_tokens": 9},
        })
        with mock.patch.object(agent_engine.urllib.request, "urlopen", return_value=fake_resp) as mock_open:
            plan = eng._call_vision_model(fr, "click Save", [])
        self.assertEqual(plan["actions"][0]["type"], "done")
        self.assertEqual(mock_open.call_count, 1)

    def test_d4_policy_draining_fairies_reasoning_and_cooldown_route(self) -> None:
        from awdive import model_router

        cands = [
            ("http://127.0.0.1:10000/v1/chat/completions", "aithercore-14b-omni"),
            ("http://127.0.0.1:8150/v1/chat/completions", "aitherzeal-35b"),
        ]
        ordered = model_router.order_candidates_by_policy(
            cands,
            task_class="quick_control",
            os_tier="homeos",
            preference="fast",
            awzeal_cap={"online": True, "draining": True, "leased": False},
        )
        self.assertEqual(ordered[0][0], "http://127.0.0.1:8150/v1/chat/completions")

        eng = _make_engine({
            "vision_url": "http://127.0.0.1:10000/v1/chat/completions",
            "vision_model": "aithercore-14b-omni",
            "vision_endpoints": ["http://127.0.0.1:8150/v1/chat/completions"],
        })
        # Add explicit :8150 aitherzeal-35b candidate via VISION_CANDIDATES or engine config
        fairies_cands = eng._resolve_vision_candidates(task_class="deep_reasoning", os_tier="fairies")
        self.assertNotIn("127.0.0.1:10000", fairies_cands[0][0])

        eng._record_lane_success("http://127.0.0.1:10000/v1/chat/completions", "aithercore-14b-omni", 250.0)
        eng._record_lane_success("http://127.0.0.1:8150/v1/chat/completions", "aither-vision", 900.0)
        route_reason = eng.set_model_route_preference("reasoning")
        self.assertNotIn("127.0.0.1:10000", route_reason["selected_endpoint"])

        route_fast = eng.set_model_route_preference("fast")
        sel_u = route_fast["selected_endpoint"]
        sel_m = route_fast["selected_model"]
        eng._demote_lane(sel_u, sel_m, cooldown_s=90.0)
        refreshed = eng.get_model_route()
        self.assertTrue(refreshed["fallback_used"])
        self.assertNotEqual((refreshed["selected_endpoint"], refreshed["selected_model"]), (sel_u, sel_m))


if __name__ == "__main__":
    unittest.main()
