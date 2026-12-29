"""Unit tests for awdive (config, theme sync, JSON planner parsing, safety guardrails, Wayland wire packing)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
from _pkg_isolation import ensure_worktree_pkg  # noqa: E402

ensure_worktree_pkg()

from awdive.agent_engine import _extract_json_obj, is_high_risk_action
from awdive.config import hex_to_rgb01, load_config, load_os_theme, save_config
from awdive.voice_io import _polish_transcript
from awdive.wayland_input import _generate_xkb_keymap_bytes, _pack_wl_str, _wl_msg


class TestAwdiveCore(unittest.TestCase):
    def test_config_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "awdive.json"
            save_config({"cursor_speed": "smooth", "mode": "guide"}, path=p)
            loaded = load_config(path=p)
            self.assertEqual(loaded["cursor_speed"], "smooth")
            self.assertEqual(loaded["mode"], "guide")
            self.assertIn("takeover_threshold_px", loaded)

    def test_hex_and_theme_override(self) -> None:
        r, g, b = hex_to_rgb01("#10b981")
        self.assertAlmostEqual(r, 16 / 255.0, places=3)
        self.assertAlmostEqual(g, 185 / 255.0, places=3)
        self.assertAlmostEqual(b, 129 / 255.0, places=3)
        t = load_os_theme({"overlay_color": "aither"})
        self.assertEqual(t["accent"], "#00e5ff")

    def test_three_ui_modes_theme_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dg = Path(td) / "darkglass-live.json"
            dc = Path(td) / "desktop.json"

            # 1. Classic AitherOS
            dg.write_text(json.dumps({"preset": "aitheros", "accent": "#00e5ff"}), encoding="utf-8")
            dc.write_text(json.dumps({"ui_shell": "aitheros", "layout_mode": "command"}), encoding="utf-8")
            t_aither = load_os_theme(darkglass_path=dg, desktop_path=dc)
            self.assertEqual(t_aither["ui_shell"], "aitheros")
            self.assertEqual(t_aither["layout_mode"], "command")
            self.assertEqual(t_aither["kicker_brand"], "AITHEROS")
            self.assertEqual(t_aither["accent"], "#00e5ff")

            # 2. Zen Mode (keeps active palette, updates kicker to ✦ ZEN)
            dc.write_text(json.dumps({"ui_shell": "aitheros", "layout_mode": "minimal"}), encoding="utf-8")
            t_zen = load_os_theme(darkglass_path=dg, desktop_path=dc)
            self.assertEqual(t_zen["ui_shell"], "aitheros")
            self.assertEqual(t_zen["layout_mode"], "zen")
            self.assertEqual(t_zen["kicker_brand"], "ZEN")
            self.assertEqual(t_zen["kicker_glyph"], "✦")

            # 3. UprizeOS (emerald/orange full OS theme)
            dg.write_text(json.dumps({"preset": "uprizeos", "accent": "#10b981", "accent_alt": "#f97316"}), encoding="utf-8")
            dc.write_text(json.dumps({"ui_shell": "uprizeos", "layout_mode": "command"}), encoding="utf-8")
            t_uprize = load_os_theme(darkglass_path=dg, desktop_path=dc)
            self.assertEqual(t_uprize["ui_shell"], "uprizeos")
            self.assertEqual(t_uprize["layout_mode"], "command")
            self.assertEqual(t_uprize["kicker_brand"], "UPRIZEOS")
            self.assertEqual(t_uprize["kicker_glyph"], "▲")
            self.assertEqual(t_uprize["accent"], "#10b981")

            # 4. Returning from UprizeOS -> AitherOS snaps cleanly even if darkglass lags
            dc.write_text(json.dumps({"ui_shell": "aitheros", "layout_mode": "command"}), encoding="utf-8")
            t_back = load_os_theme(darkglass_path=dg, desktop_path=dc)
            self.assertEqual(t_back["ui_shell"], "aitheros")
            self.assertEqual(t_back["preset"], "aitheros")
            self.assertEqual(t_back["kicker_brand"], "AITHEROS")
            self.assertEqual(t_back["accent"], "#00e5ff")

            # 5. Hearth (Family Seed) warm amber/terracotta OLED, never misclassified as Zen
            dc.write_text(
                json.dumps({
                    "ui_shell": "hearth",
                    "layout_mode": "command",
                    "modules": {"left_rail": False, "mmo_hotbar": False, "canvas": True},
                }),
                encoding="utf-8",
            )
            t_hearth = load_os_theme(darkglass_path=dg, desktop_path=dc)
            self.assertEqual(t_hearth["ui_shell"], "hearth")
            self.assertEqual(t_hearth["preset"], "hearth")
            self.assertEqual(t_hearth["layout_mode"], "command")
            self.assertEqual(t_hearth["brand_name"], "Hearth")
            self.assertEqual(t_hearth["kicker_brand"], "HEARTH")
            self.assertEqual(t_hearth["kicker_glyph"], "✿")
            self.assertEqual(t_hearth["accent"], "#f4a261")
            self.assertEqual(t_hearth["accent_alt"], "#e07a5f")
            self.assertEqual(t_hearth["bg_deep"], "#050404")

            # 6. Returning from Hearth -> AitherOS snaps cleanly even if darkglass lags
            dg.write_text(json.dumps({"preset": "hearth", "accent": "#f4a261"}), encoding="utf-8")
            dc.write_text(json.dumps({"ui_shell": "aitheros", "layout_mode": "command"}), encoding="utf-8")
            t_back2 = load_os_theme(darkglass_path=dg, desktop_path=dc)
            self.assertEqual(t_back2["ui_shell"], "aitheros")
            self.assertEqual(t_back2["preset"], "aitheros")
            self.assertEqual(t_back2["accent"], "#00e5ff")

    def test_json_extractor(self) -> None:
        raw = '<think>plan</think>\n```json\n{"thought":"ok","actions":[{"type":"done","summary":"hi"}]}\n```'
        parsed = _extract_json_obj(raw)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["thought"], "ok")
        self.assertEqual(parsed["actions"][0]["type"], "done")

    def test_safety_guardrails(self) -> None:
        self.assertIsNotNone(is_high_risk_action({"type": "click", "label": "Delete project permanently"}))
        self.assertIsNotNone(is_high_risk_action({"type": "type", "text": "rm -rf /tmp/foo"}))
        self.assertIsNotNone(is_high_risk_action({"type": "click", "label": "Send Email"}))
        self.assertIsNotNone(is_high_risk_action({"type": "click", "label": "Confirm", "high_risk": True}))
        self.assertIsNone(is_high_risk_action({"type": "click", "label": "Open Settings"}))
        self.assertIsNone(is_high_risk_action({"type": "annotate", "shapes": []}))

    def test_voice_lexicon_polish(self) -> None:
        self.assertEqual(_polish_transcript("open aether dive on uprise os"), "open awdive on UprizeOS")
        self.assertEqual(_polish_transcript("Thank you."), "")

    def test_wayland_wire_packing(self) -> None:
        packed = _pack_wl_str("wl_seat")
        self.assertEqual(len(packed) % 4, 0)
        msg = _wl_msg(1, 0, b"\x02\x00\x00\x00")
        self.assertEqual(len(msg), 12)
        kmap = _generate_xkb_keymap_bytes()
        if kmap is not None:
            self.assertIn(b"xkb_keymap", kmap)

    def test_vision_backend_custom_url_fails_over_to_live_endpoint(self) -> None:
        from unittest import mock
        from awdive import agent_engine

        class _Resp:
            def __init__(self, payload: dict) -> None:
                self._raw = json.dumps(payload).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_urlopen(url, timeout=2.0, context=None):
            u = str(url)
            if "127.0.0.1:10000" in u:
                raise OSError("local model offline")
            if "127.0.0.1:18150" in u:
                return _Resp({"data": [{"id": "aitherzeal-35b", "aither": {"available": True}}]})
            raise OSError("offline")

        with mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_urlopen):
            v_url, v_model = agent_engine.probe_vision_backend({
                "vision_url": "http://127.0.0.1:10000/v1/chat/completions",
                "vision_model": "bonsai2.5-27b-5070",
                "vision_endpoints": ["https://127.0.0.1:18150/v1/chat/completions"],
            })
        self.assertEqual(v_url, "https://127.0.0.1:18150/v1/chat/completions")
        self.assertEqual(v_model, "aitherzeal-35b")

    def test_ensure_wayland_env_discovers_socket(self) -> None:
        import os
        import socket as _sock
        from unittest import mock
        from awdive.daemon import _ensure_wayland_env

        with tempfile.TemporaryDirectory() as td:
            sock_path = Path(td) / "wayland-7"
            s = _sock.socket(_sock.AF_UNIX, _sock.SOCK_STREAM)
            try:
                s.bind(str(sock_path))
                with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": td, "WAYLAND_DISPLAY": ""}, clear=False):
                    found = _ensure_wayland_env()
                    self.assertEqual(found, "wayland-7")
                    self.assertEqual(os.environ["WAYLAND_DISPLAY"], "wayland-7")
            finally:
                s.close()

    def test_swarm_harness_and_fusion_sovereign_routes(self) -> None:
        from unittest import mock
        from awdive.omnivision_neurons import OmniVisionNeuronBridge

        br = OmniVisionNeuronBridge(
            contextd_url="",
            mission_control_url="",
            agent_url="",
            awdesk_url="",
            harness_url="http://127.0.0.1:8362",
            fusion_url="https://127.0.0.1:8150",
        )
        seen: list[tuple[str, str, dict]] = []

        def _fake_http(method, url, payload=None, headers=None, timeout_s=None):
            seen.append((method, url, payload or {}))
            if url.endswith("/solve"):
                return (True, 200, {"session_id": "sess-99", "summary": "Harness solved"}, "")
            if url.endswith("/v1/fusion/run"):
                return (True, 200, {"ok": True, "summary": "Fusion sovereign done"}, "")
            return (False, 404, None, "not found")

        try:
            with mock.patch.object(br, "_http_json", side_effect=_fake_http):
                r_h = br.dispatch_neuron_swarm("fix bug", route="harness")
                r_f = br.dispatch_neuron_swarm("refactor engine", route="fusion")
            self.assertTrue(r_h["ok"])
            self.assertEqual(r_h["backend"], "adk_harness")
            self.assertEqual(r_h["session_id"], "sess-99")
            self.assertTrue(r_f["ok"])
            self.assertEqual(r_f["backend"], "copilot_fusion")
            self.assertEqual(r_f["preset"], "sovereign")
            fusion_payload = [p for _m, u, p in seen if u.endswith("/v1/fusion/run")][0]
            self.assertEqual(fusion_payload["preset"], "sovereign")
        finally:
            br.close()

    def test_vision_backend_fails_over_to_local_http_8150_when_10000_down(self) -> None:
        from unittest import mock
        from awdive import agent_engine

        class _Resp:
            def __init__(self, payload: dict) -> None:
                self._raw = json.dumps(payload).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        called_urls: list[str] = []

        def _fake_urlopen(url, timeout=2.0, context=None):
            u = str(url)
            called_urls.append(u)
            if u.startswith("http://127.0.0.1:8150/v1/models"):
                return _Resp({"data": [{"id": "aitherzeal-35b", "aither": {"available": True}}, {"id": "aither-vision", "aither": {"available": True}}]})
            raise OSError("connection refused")

        with mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_urlopen):
            v_url, v_model = agent_engine.probe_vision_backend({
                "vision_url": "http://127.0.0.1:10000/v1/chat/completions",
                "vision_model": "aitherbits-4b-v3-omni",
                "vision_endpoints": [
                    "https://100.64.0.2:8150/v1/chat/completions",
                    "http://100.64.0.1:8124/v1/chat/completions",
                ],
            })
        self.assertEqual(v_url, "http://127.0.0.1:8150/v1/chat/completions")
        self.assertEqual(v_model, "aitherzeal-35b")
        # Local :8150 must be probed BEFORE remote 100.64.x.x peers (zero multi-second stall!)
        self.assertFalse(any("100.64." in u for u in called_urls))

    def test_vision_backend_selects_advertised_model_over_stale_custom_model(self) -> None:
        from unittest import mock
        from awdive import agent_engine

        class _Resp:
            def __init__(self, payload: dict) -> None:
                self._raw = json.dumps(payload).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_urlopen(url, timeout=2.0, context=None):
            if str(url).startswith("http://127.0.0.1:10000/v1/models"):
                return _Resp({"data": [{"id": "aitherzeal-35b-5070"}, {"id": "aitherzeal-35b"}]})
            raise OSError("offline")

        with mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_urlopen):
            v_url, v_model = agent_engine.probe_vision_backend({
                "vision_url": "http://127.0.0.1:10000/v1/chat/completions",
                "vision_model": "aitherbits-4b-v3-omni",
            })
        self.assertEqual(v_url, "http://127.0.0.1:10000/v1/chat/completions")
        self.assertEqual(v_model, "aitherzeal-35b")

    def test_awsh_agent_probe_normalizes_chat_suffix_and_retries_transient_timeout(self) -> None:
        from unittest import mock
        from awdive.omnivision_neurons import OmniVisionNeuronBridge

        br = OmniVisionNeuronBridge(
            contextd_url="",
            mission_control_url="",
            agent_url="http://127.0.0.1:10001/chat",
            awdesk_url="",
        )
        self.assertEqual(br.agent_url, "http://127.0.0.1:10001")
        calls = {"n": 0}

        def _flaky_http(method, url, payload=None, headers=None, timeout_s=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return (False, 0, None, "timed out")
            return (True, 200, {"status": "healthy", "agent": "aither", "version": "4.2.8"}, "")

        try:
            with mock.patch.object(br, "_http_json", side_effect=_flaky_http):
                res = br._probe_agent()
            self.assertTrue(res["online"])
            self.assertEqual(res["agent"], "aither")
            self.assertEqual(calls["n"], 2)
        finally:
            br.close()


if __name__ == "__main__":
    unittest.main()
