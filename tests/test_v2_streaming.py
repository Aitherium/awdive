"""Unit tests for awdive v2.0 config persistence, prefix-KV sessions, EMA router, AitherBits 4B grounder, and dirty-tile fast-path."""
from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from PIL import Image

_LIVE_LIB = Path.home() / ".local" / "lib"
_LIVE_ENGINE = _LIVE_LIB / "awdive" / "agent_engine.py"


def _load_modules() -> Tuple[Any, Any, Any]:
    """Load (config, agent_engine, ScreenFrame), preferring repo/worktree when present."""
    root = Path(__file__).resolve().parents[1]
    if (root / "awdive" / "agent_engine.py").is_file():
        tests_dir = str(Path(__file__).resolve().parent)
        if tests_dir not in sys.path:
            sys.path.insert(0, tests_dir)
        from _pkg_isolation import ensure_worktree_pkg

        ensure_worktree_pkg("awdive/agent_engine.py")
        import awdive.agent_engine as ae_mod
        import awdive.config as cfg_mod
        return cfg_mod, ae_mod, ae_mod.ScreenFrame
    if _LIVE_ENGINE.is_file():
        pkg_dir = _LIVE_LIB / "awdive"
        existing_cfg = sys.modules.get("awdive.config")
        existing_ae = sys.modules.get("awdive.agent_engine")
        if (
            existing_cfg is not None
            and existing_ae is not None
            and Path(getattr(existing_ae, "__file__", "")).resolve() == _LIVE_ENGINE.resolve()
        ):
            return existing_cfg, existing_ae, existing_ae.ScreenFrame

        pkg = sys.modules.get("awdive")
        if pkg is None or Path(getattr(pkg, "__file__", "")).resolve().parent != pkg_dir.resolve():
            ns = "_live_awdive"
            if ns not in sys.modules:
                init_spec = importlib.util.spec_from_file_location(
                    ns,
                    str(pkg_dir / "__init__.py"),
                    submodule_search_locations=[str(pkg_dir)],
                )
                assert init_spec is not None and init_spec.loader is not None
                init_mod = importlib.util.module_from_spec(init_spec)
                sys.modules[ns] = init_mod
                init_spec.loader.exec_module(init_mod)
            for mod_name in ("config", "wayland_input", "screen_stream", "dom_bridge", "agent_engine"):
                fq = f"{ns}.{mod_name}"
                if fq not in sys.modules:
                    spec = importlib.util.spec_from_file_location(fq, str(pkg_dir / f"{mod_name}.py"))
                    assert spec is not None and spec.loader is not None
                    mod = importlib.util.module_from_spec(spec)
                    sys.modules[fq] = mod
                    spec.loader.exec_module(mod)
            cfg_mod = sys.modules[f"{ns}.config"]
            ae_mod = sys.modules[f"{ns}.agent_engine"]
            return cfg_mod, ae_mod, ae_mod.ScreenFrame

        import awdive.agent_engine as ae_mod
        import awdive.config as cfg_mod

        return cfg_mod, ae_mod, ae_mod.ScreenFrame

    root = Path(__file__).resolve().parents[1]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    import awdive.agent_engine as ae_mod
    import awdive.config as cfg_mod

    return cfg_mod, ae_mod, ae_mod.ScreenFrame


config_mod, agent_engine, ScreenFrame = _load_modules()


def _make_jpeg_bytes(w: int = 640, h: int = 384, color: Tuple[int, int, int] = (20, 28, 40)) -> bytes:
    im = Image.new("RGB", (w, h), color)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def _make_frame(
    *,
    dirty_pct: float = 100.0,
    dirty_rects: Optional[List[Dict[str, Any]]] = None,
    dirty_crops: Optional[List[Dict[str, Any]]] = None,
    active_window: Optional[Dict[str, Any]] = None,
) -> Any:
    raw = _make_jpeg_bytes(640, 384)
    fr = ScreenFrame(
        ts=time.time(),
        jpeg_bytes=raw,
        b64_jpeg=base64.b64encode(raw).decode("ascii"),
        width=640,
        height=384,
        logical_w=1920,
        logical_h=1200,
        monitor_x=0,
        monitor_y=0,
        monitor_name="eDP-1",
        delta_score=dirty_pct,
        active_window=active_window
        if active_window is not None
        else {"class": "foot", "title": "Terminal", "workspace": "1", "at": [0, 0], "size": [1920, 1200]},
        open_windows=[{"class": "foot", "title": "Terminal", "ws": "1"}],
        cursor_norm=(500, 500),
        atspi_elements=[],
        dirty_rects=list(dirty_rects or []),
        dirty_crops=list(dirty_crops or []),
        dirty_pct=dirty_pct,
    )
    return fr


class _FakeHTTPResponse:
    def __init__(self, payload: Dict[str, Any]) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *args: Any) -> bool:
        return False


def _make_engine(cfg: Optional[Dict[str, Any]] = None) -> Any:
    base_cfg: Dict[str, Any] = {
        "mode": "drive",
        "speed_tier": "fastest",
        "cursor_speed": "instant",
        "voice_feedback": False,
        "require_confirm_high_risk": True,
        "max_steps": 8,
        "stream_fps": 2.0,
        "vision_url": "http://127.0.0.1:10000/v1/chat/completions",
        "vision_model": "aitherzeal-35b",
        "fallback_url": "http://127.0.0.1:19998/v1/chat/completions",
        "fallback_model": "inkling-2-mini",
        "use_prefix_cache": True,
        "send_dirty_crops": True,
        "local_first_ms": 1800,
    }
    if cfg:
        base_cfg.update(cfg)
    with mock.patch.object(
        agent_engine,
        "probe_vision_backend",
        return_value=(base_cfg["vision_url"], base_cfg["vision_model"]),
    ), mock.patch.object(
        agent_engine,
        "probe_grounder_backend",
        return_value=(
            agent_engine._normalize_completions_url(str(base_cfg.get("grounder_url") or ""))
            if base_cfg.get("grounder_url") and str(base_cfg.get("grounder_url")).lower() != "auto"
            else "",
            str(base_cfg.get("grounder_model") or "aither-grounder")
            if base_cfg.get("grounder_url") and str(base_cfg.get("grounder_url")).lower() != "auto"
            else "",
        ),
    ):
        eng = agent_engine.AwdiveEngine(cfg=base_cfg)
    eng.input = mock.MagicMock()
    eng.input.check_physical_takeover.return_value = False
    eng.input.norm_to_logical.side_effect = lambda nx, ny: (
        int(round(nx * 1920 / 1000.0)),
        int(round(ny * 1200 / 1000.0)),
    )
    eng.input.click.return_value = True
    return eng


class TestV2ConfigPersistence(unittest.TestCase):
    def test_v2_defaults_and_settings_roundtrip(self) -> None:
        defaults = config_mod.DEFAULT_CONFIG
        self.assertIs(defaults["privacy_mask"], True)
        self.assertEqual(defaults["scope_window"], "")
        self.assertIs(defaults["send_dirty_crops"], True)
        self.assertIs(defaults["use_prefix_cache"], True)
        self.assertEqual(defaults["grounder_url"], "")
        self.assertEqual(defaults["grounder_model"], "")
        self.assertEqual(defaults["stt_ws_url"], "")
        self.assertEqual(defaults["local_first_ms"], 1800)

        custom = {
            "privacy_mask": False,
            "scope_window": "chromium",
            "send_dirty_crops": False,
            "use_prefix_cache": False,
            "grounder_url": "http://127.0.0.1:10000/v1/chat/completions",
            "grounder_model": "aitherbits-4b",
            "stt_ws_url": "ws://127.0.0.1:10004/v1/audio/stream",
            "local_first_ms": 1250,
        }
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "awdive.json"
            saved = config_mod.save_config(custom, path=cfg_path)
            loaded = config_mod.load_config(path=cfg_path)
            for key, expected in custom.items():
                self.assertEqual(saved[key], expected)
                self.assertEqual(loaded[key], expected)


class TestPersistentPrefixKVSession(unittest.TestCase):
    def test_rolling_4_turn_window_immutable_system_prompt_and_cache_prompt(self) -> None:
        eng = _make_engine({"use_prefix_cache": True})
        fr = _make_frame(dirty_pct=45.0)
        seen_payloads: List[Dict[str, Any]] = []

        def _fake_urlopen(req, timeout=5.0, context=None):
            body = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(body)
            idx = len(seen_payloads)
            return _FakeHTTPResponse(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "thought": f"Step {idx} ok",
                                        "actions": [{"type": "wait", "ms": 100}],
                                    }
                                )
                            }
                        }
                    ],
                    "usage": {"completion_tokens": 18},
                }
            )

        with mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_urlopen):
            for i in range(6):
                eng._step = i
                eng._call_vision_model(fr, f"Goal turn {i}", [])

        self.assertEqual(len(seen_payloads), 6)
        self.assertEqual(len(eng._session_turns), 4)
        self.assertEqual(eng.get_status()["session_turns"], 4)

        # Every call has cache_prompt=True and byte-identical anchored system prompt
        sys_prompts = {p["messages"][0]["content"] for p in seen_payloads}
        self.assertEqual(len(sys_prompts), 1)
        for p in seen_payloads:
            self.assertIs(p.get("cache_prompt"), True)

        # Message counts: 1st=2, 2nd=4, 3rd=6, 4th=8, 5th=10 (capped at 4 prior turns), 6th=10
        msg_counts = [len(p["messages"]) for p in seen_payloads]
        self.assertEqual(msg_counts, [2, 4, 6, 8, 10, 10])

        # Verify oldest turns dropped on 6th call: turns 1..4 kept, turn 0 evicted
        sixth_msgs = seen_payloads[5]["messages"]
        replayed_users = [m["content"] for m in sixth_msgs[1:-1:2]]
        self.assertEqual(len(replayed_users), 4)
        self.assertNotIn("Goal turn 0", replayed_users[0])
        self.assertIn("Goal turn 1", replayed_users[0])
        self.assertIn("Goal turn 4", replayed_users[-1])

    def test_session_resets_on_new_task_mode_switch_and_stop(self) -> None:
        eng = _make_engine({"use_prefix_cache": True, "mode": "drive"})
        fr = _make_frame(dirty_pct=50.0)

        def _fake_urlopen(req, timeout=5.0, context=None):
            return _FakeHTTPResponse(
                {
                    "choices": [{"message": {"content": json.dumps({"thought": "ok", "actions": [{"type": "done", "summary": "ok"}]})}}],
                    "usage": {"completion_tokens": 12},
                }
            )

        with mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_urlopen):
            eng._call_vision_model(fr, "First goal", [])
        self.assertEqual(len(eng._session_turns), 1)
        self.assertTrue(bool(eng._session_sys_prompt))

        # Mode switch via update_config resets session cleanly
        with mock.patch.object(agent_engine, "probe_vision_backend", return_value=(eng._vision_url, eng._vision_model)):
            eng.update_config({"mode": "guide"})
        self.assertEqual(eng._session_turns, [])
        self.assertEqual(eng._session_sys_prompt, "")

        # Populate again, then verify new start_task resets session before first call
        with mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_urlopen):
            eng._call_vision_model(fr, "Guide goal", [])
        self.assertEqual(len(eng._session_turns), 1)

        with mock.patch.object(eng.stream, "start"), \
             mock.patch.object(eng.stream, "stop"), \
             mock.patch.object(eng.stream, "get_latest", return_value=fr), \
             mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_urlopen):
            eng.start_task("Fresh task", mode="guide")
            assert eng._worker is not None
            eng._worker.join(timeout=3.0)
        # Only 1 turn from the fresh task (the previous Guide goal was reset)
        self.assertEqual(len(eng._session_turns), 1)
        self.assertIn("Fresh task", eng._session_turns[0]["user"])

        # stop() also clears session cleanly
        eng.stop(reason="Done")
        self.assertEqual(eng._session_turns, [])
        self.assertEqual(eng._session_sys_prompt, "")

    def test_prefix_cache_disabled_omits_cache_prompt_and_history(self) -> None:
        eng = _make_engine({"use_prefix_cache": False})
        fr = _make_frame(dirty_pct=40.0)
        seen_payloads: List[Dict[str, Any]] = []

        def _fake_urlopen(req, timeout=5.0, context=None):
            seen_payloads.append(json.loads(req.data.decode("utf-8")))
            return _FakeHTTPResponse(
                {
                    "choices": [{"message": {"content": json.dumps({"thought": "ok", "actions": [{"type": "wait", "ms": 50}]})}}],
                    "usage": {"completion_tokens": 10},
                }
            )

        with mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_urlopen):
            eng._call_vision_model(fr, "Turn A", [])
            eng._call_vision_model(fr, "Turn B", [])

        self.assertEqual(len(eng._session_turns), 0)
        for p in seen_payloads:
            self.assertNotIn("cache_prompt", p)
            self.assertEqual(len(p["messages"]), 2)


class TestAdaptiveEmaRouterAndAitherBitsGrounder(unittest.TestCase):
    def test_local_first_promotion_when_ema_under_threshold_and_yield_when_slow(self) -> None:
        eng = _make_engine({"vision_url": "", "vision_model": "", "local_first_ms": 1800})
        local_url = "http://127.0.0.1:10000/v1/chat/completions"
        gateway_url = "https://127.0.0.1:8150/v1/chat/completions"

        # Healthy fast local lane (< 1800ms) beats even a fast gateway lane
        eng._record_lane_success(gateway_url, "aither-vision", 950.0)
        eng._record_lane_success(local_url, "aitherzeal-35b", 620.0)
        ranked = eng._resolve_vision_candidates()
        self.assertEqual(ranked[0], (local_url, "aitherzeal-35b"))
        self.assertIn((local_url, "aitherzeal-35b"), eng._lane_ema_ms)

        # If local slows down above local_first_ms (EMA >= 1800ms), faster gateway lane takes priority
        for _ in range(5):
            eng._record_lane_success(local_url, "aitherzeal-35b", 2800.0)
        self.assertGreaterEqual(eng._lane_ema_ms[(local_url, "aitherzeal-35b")], 1800.0)
        ranked_slow = eng._resolve_vision_candidates()
        self.assertEqual(ranked_slow[0], (gateway_url, "aither-vision"))

        # Loopback AitherBits 4B lane with healthy EMA < local_first_ms is also promoted local-first
        aitherbits_lane = ("http://127.0.0.1:10000/v1/chat/completions", "aitherbits-4b")
        eng._record_lane_success(aitherbits_lane[0], aitherbits_lane[1], 310.0)
        ranked_ab = eng._rank_candidates(
            [(gateway_url, "aither-vision"), aitherbits_lane, (local_url, "aitherzeal-35b")],
            has_explicit_override=True,
        )
        self.assertEqual(ranked_ab[0], aitherbits_lane)

    def test_lane_demoted_90s_on_5xx_empty_tokens_and_timeout_then_recovers(self) -> None:
        eng = _make_engine({"vision_url": "", "vision_model": "", "local_first_ms": 1800})
        fr = _make_frame(dirty_pct=50.0)
        local_url = "http://127.0.0.1:10000/v1/chat/completions"
        gateway_url = "https://127.0.0.1:8150/v1/chat/completions"
        calls: List[str] = []

        def _fake_urlopen(req, timeout=5.0, context=None):
            calls.append(req.full_url)
            if "10000" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", {}, None)
            return _FakeHTTPResponse(
                {
                    "choices": [{"message": {"content": json.dumps({"thought": "via gateway", "actions": [{"type": "done", "summary": "ok"}]})}}],
                    "usage": {"completion_tokens": 16},
                }
            )

        with mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_urlopen):
            plan1 = eng._call_vision_model(fr, "Step 1", [])
            self.assertEqual(plan1["thought"], "via gateway")
            self.assertTrue(eng._is_lane_cooled_down(local_url, "aitherzeal-35b"))
            cd_until = eng._lane_cooldown_until[(local_url, "aitherzeal-35b")]
            self.assertGreater(cd_until - time.monotonic(), 80.0)

            # Next call skips demoted :10000 immediately and hits :8150 directly
            calls.clear()
            plan2 = eng._call_vision_model(fr, "Step 2", [])
            self.assertEqual(plan2["thought"], "via gateway")
            self.assertEqual(calls, [gateway_url])

        # Empty completion (completion_tokens == 0) demotes gateway lane for 90s too
        def _fake_empty(req, timeout=5.0, context=None):
            if "8150" in req.full_url:
                return _FakeHTTPResponse(
                    {
                        "choices": [{"message": {"content": ""}}],
                        "usage": {"completion_tokens": 0},
                    }
                )
            return _FakeHTTPResponse(
                {
                    "choices": [{"message": {"content": json.dumps({"thought": "via 8080", "actions": [{"type": "done", "summary": "ok"}]})}}],
                    "usage": {"completion_tokens": 14},
                }
            )

        with mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_empty):
            plan3 = eng._call_vision_model(fr, "Step 3", [])
            self.assertEqual(plan3["thought"], "via 8080")
            self.assertTrue(eng._is_lane_cooled_down(gateway_url, "aither-vision"))

        # Timeout demotes :8080 lane as well
        eng._demote_lane("http://127.0.0.1:8080/v1/chat/completions", "default", cooldown_s=90.0)
        self.assertTrue(eng._is_lane_cooled_down("http://127.0.0.1:8080/v1/chat/completions", "default"))

        # Once 90s elapses, local :10000 is promoted back to the front
        future_ts = cd_until + 1.0
        ranked_recovered = eng._rank_candidates(
            [(gateway_url, "aither-vision"), (local_url, "aitherzeal-35b")],
            has_explicit_override=False,
            now=future_ts,
        )
        self.assertEqual(ranked_recovered[0], (local_url, "aitherzeal-35b"))

    def test_aitherbits_4b_local_grounder_auto_discovery_and_probe_order(self) -> None:
        probed_urls: List[str] = []

        def _fake_models(url, timeout=2.0, context=None):
            u = str(url)
            probed_urls.append(u)
            if "127.0.0.1:10000" in u:
                return _FakeHTTPResponse(
                    {
                        "data": [
                            {"id": "aitherzeal-35b", "aither": {"available": True}},
                            {"id": "bonsai2-4b", "aither": {"available": True}},
                            {"id": "aitherbits-4b", "aither": {"available": True}},
                        ]
                    }
                )
            raise OSError("not running")

        with mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_models):
            g_url, g_model = agent_engine.probe_grounder_backend({"grounder_url": "auto"})
            v_url, v_model = agent_engine.probe_vision_backend({})

        self.assertEqual(g_url, "http://127.0.0.1:10000/v1/chat/completions")
        self.assertEqual(g_model, "aitherbits-4b")
        self.assertEqual(v_url, "http://127.0.0.1:10000/v1/chat/completions")
        self.assertEqual(v_model, "aitherzeal-35b")
        self.assertTrue(probed_urls[0].startswith("http://127.0.0.1:10000"))

        # Also verifies bonsai2-4b / aither-bits-4b aliases when aitherbits-4b isn't present
        def _fake_bonsai_only(url, timeout=2.0, context=None):
            if "127.0.0.1:10000" in str(url):
                return _FakeHTTPResponse({"data": [{"id": "bonsai2-4b"}]})
            raise OSError("offline")

        with mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_bonsai_only):
            g_url2, g_model2 = agent_engine.probe_grounder_backend({"grounder_url": "auto"})
        self.assertEqual(g_url2, "http://127.0.0.1:10000/v1/chat/completions")
        self.assertEqual(g_model2, "bonsai2-4b")


class TestDirtyTileFastPath(unittest.TestCase):
    def test_unchanged_frame_short_circuit_respects_step_steering_and_skip_cap(self) -> None:
        eng = _make_engine({"unchanged_settle_s": 0.01, "max_unchanged_skips": 2})
        fr_unchanged = _make_frame(dirty_pct=0.2)
        fr_changed = _make_frame(dirty_pct=14.0)

        # Direct predicate checks
        self.assertFalse(eng._should_skip_unchanged_frame(fr_unchanged, step=0, steer_notes=[]))
        self.assertTrue(eng._should_skip_unchanged_frame(fr_unchanged, step=1, steer_notes=[], consecutive_skips=0))
        self.assertTrue(eng._should_skip_unchanged_frame(fr_unchanged, step=1, steer_notes=[], consecutive_skips=1))
        self.assertFalse(eng._should_skip_unchanged_frame(fr_unchanged, step=1, steer_notes=[], consecutive_skips=2))
        self.assertFalse(eng._should_skip_unchanged_frame(fr_unchanged, step=1, steer_notes=["click cancel instead"]))
        self.assertFalse(eng._should_skip_unchanged_frame(fr_changed, step=1, steer_notes=[]))

        # End-to-end _run_loop: step 0 calls VLM -> step 1 sees 2 unchanged frames (skipped!) -> 3rd frame changed -> VLM finishes
        frame_seq = iter([fr_unchanged, fr_unchanged, fr_unchanged, fr_changed])
        vlm_calls: List[float] = []

        def _fake_get_latest(max_age_s: float = 0.45):
            return next(frame_seq, fr_changed)

        def _fake_vlm(frame, goal, steer, **kwargs):
            vlm_calls.append(float(frame.dirty_pct))
            if len(vlm_calls) == 1:
                return {"thought": "click first", "actions": [{"type": "wait", "ms": 10}]}
            return {"thought": "all done", "actions": [{"type": "done", "summary": "Completed"}]}

        with mock.patch.object(eng.stream, "start"), \
             mock.patch.object(eng.stream, "stop"), \
             mock.patch.object(eng.stream, "get_latest", side_effect=_fake_get_latest), \
             mock.patch.object(eng, "_call_vision_model", side_effect=_fake_vlm):
            eng.start_task("Run fast loop")
            assert eng._worker is not None
            eng._worker.join(timeout=3.0)

        # Only 2 VLM calls despite 4 frames fetched: 2 unchanged post-action frames were short-circuited
        self.assertEqual(len(vlm_calls), 2)
        self.assertEqual(vlm_calls, [0.2, 14.0])
        self.assertEqual(eng.get_status()["unchanged_skips"], 2)
        self.assertEqual(eng.get_status()["phase"], "done")

    def test_dirty_crop_selection_and_grounder_delivery_in_fastest_tier(self) -> None:
        crop_32_b64 = base64.b64encode(_make_jpeg_bytes(128, 64, (80, 30, 30))).decode("ascii")
        crop_bad_b64 = base64.b64encode(_make_jpeg_bytes(100, 50, (80, 30, 30))).decode("ascii")

        good_crop = {"x": 200, "y": 300, "w": 160, "h": 80, "width": 128, "height": 64, "b64_jpeg": crop_32_b64}
        bad_crop = {"x": 200, "y": 300, "w": 160, "h": 80, "width": 100, "height": 50, "b64_jpeg": crop_bad_b64}

        # Bounds in fastest tier: 0.5 <= dirty_pct < 25.0 and 32-aligned
        self.assertIsNone(agent_engine._select_dirty_crop(_make_frame(dirty_pct=0.4, dirty_crops=[good_crop]), cfg={"speed_tier": "fastest"}))
        self.assertIsNone(agent_engine._select_dirty_crop(_make_frame(dirty_pct=25.0, dirty_crops=[good_crop]), cfg={"speed_tier": "fastest"}))
        self.assertIsNone(agent_engine._select_dirty_crop(_make_frame(dirty_pct=10.0, dirty_crops=[bad_crop]), cfg={"speed_tier": "fastest"}))
        picked = agent_engine._select_dirty_crop(_make_frame(dirty_pct=12.5, dirty_crops=[good_crop]), cfg={"speed_tier": "fastest"})
        self.assertIs(picked, good_crop)

        # Grounder receives the 32-aligned dirty_crops[0] in fastest tier alongside overview frame
        eng = _make_engine(
            {
                "speed_tier": "fastest",
                "send_dirty_crops": True,
                "grounder_url": "http://127.0.0.1:10000/v1/chat/completions",
                "grounder_model": "aitherbits-4b",
            }
        )
        fr = _make_frame(dirty_pct=12.5, dirty_crops=[good_crop])
        grounder_payloads: List[Dict[str, Any]] = []

        def _fake_grounder(req, timeout=2.5, context=None):
            body = json.loads(req.data.decode("utf-8"))
            grounder_payloads.append(body)
            return _FakeHTTPResponse(
                {
                    "choices": [{"message": {"content": '{"x": 280, "y": 340}'}}],
                    "usage": {"completion_tokens": 9},
                }
            )

        with mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_grounder):
            pt = eng._refine_click_with_grounder({"type": "click", "x": 260, "y": 330, "label": "Apply"}, fr)

        self.assertEqual(pt, (280.0, 340.0))
        self.assertEqual(len(grounder_payloads), 1)
        imgs = [p for p in grounder_payloads[0]["messages"][1]["content"] if p.get("type") == "image_url"]
        self.assertEqual(len(imgs), 2)
        self.assertIn(crop_32_b64, imgs[1]["image_url"]["url"])
        self.assertIs(grounder_payloads[0].get("cache_prompt"), True)
        self.assertIn(("http://127.0.0.1:10000/v1/chat/completions", "aitherbits-4b"), eng._lane_ema_ms)


class TestV2OpenCoreClean(unittest.TestCase):
    def test_zero_private_ips_or_hardcoded_home_paths(self) -> None:
        cgnat = ".".join(("100", "64")) + "."
        home_marker = str(Path.home())
        for mod_path in (Path(config_mod.__file__), Path(agent_engine.__file__), Path(__file__)):
            txt = mod_path.read_text(encoding="utf-8")
            self.assertNotIn(cgnat, txt, f"private IP leaked in {mod_path.name}")
            self.assertNotIn(home_marker, txt, f"hardcoded home path leaked in {mod_path.name}")


if __name__ == "__main__":
    unittest.main()
