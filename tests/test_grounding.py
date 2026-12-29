"""Unit tests for awdive v1.1 grounding performance, AT-SPI fusion, partial steering, failover, and 32-aligned VL dims."""
from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import sys
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

from PIL import Image

_LIVE_LIB = Path.home() / ".local" / "lib"
_LIVE_ENGINE = _LIVE_LIB / "awdive" / "agent_engine.py"


def _load_live_agent_engine():
    """Always exercise the repo/worktree awdive/agent_engine.py when present, else ~/.local/lib."""
    root = Path(__file__).resolve().parents[1]
    if (root / "awdive" / "agent_engine.py").is_file():
        tests_dir = str(Path(__file__).resolve().parent)
        if tests_dir not in sys.path:
            sys.path.insert(0, tests_dir)
        from _pkg_isolation import ensure_worktree_pkg

        ensure_worktree_pkg("awdive/agent_engine.py")
        import awdive.agent_engine as ae
        return ae
    if _LIVE_ENGINE.is_file():
        if str(_LIVE_LIB) not in sys.path:
            sys.path.insert(0, str(_LIVE_LIB))
        existing = sys.modules.get("awdive.agent_engine")
        if existing is not None and Path(getattr(existing, "__file__", "")).resolve() == _LIVE_ENGINE.resolve():
            return existing
        # Ensure sibling package imports resolve from ~/.local/lib/awdive if needed
        pkg_dir = _LIVE_LIB / "awdive"
        pkg = sys.modules.get("awdive")
        if pkg is None or Path(getattr(pkg, "__file__", "")).resolve().parent != pkg_dir.resolve():
            # Load under a clean live namespace so we don't clobber other test modules
            for mod_name in ("config", "wayland_input", "screen_stream", "agent_engine"):
                fq = f"_live_awdive.{mod_name}"
                if "_live_awdive" not in sys.modules:
                    init_spec = importlib.util.spec_from_file_location(
                        "_live_awdive",
                        str(pkg_dir / "__init__.py"),
                        submodule_search_locations=[str(pkg_dir)],
                    )
                    assert init_spec is not None and init_spec.loader is not None
                    init_mod = importlib.util.module_from_spec(init_spec)
                    sys.modules["_live_awdive"] = init_mod
                    init_spec.loader.exec_module(init_mod)
                if fq not in sys.modules:
                    spec = importlib.util.spec_from_file_location(fq, str(pkg_dir / f"{mod_name}.py"))
                    assert spec is not None and spec.loader is not None
                    mod = importlib.util.module_from_spec(spec)
                    sys.modules[fq] = mod
                    spec.loader.exec_module(mod)
            return sys.modules["_live_awdive.agent_engine"]
        import awdive.agent_engine as ae
        return ae

    root = Path(__file__).resolve().parents[1]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    import awdive.agent_engine as ae
    return ae


agent_engine = _load_live_agent_engine()
ScreenFrame = agent_engine.ScreenFrame


def _make_jpeg_bytes(w: int, h: int, color=(30, 40, 55)) -> bytes:
    im = Image.new("RGB", (w, h), color)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def _make_frame(
    w: int = 800,
    h: int = 500,
    *,
    atspi_elements: Any = None,
    include_atspi_attr: bool = True,
) -> Any:
    raw = _make_jpeg_bytes(w, h)
    fr = ScreenFrame(
        ts=time.time(),
        jpeg_bytes=raw,
        b64_jpeg=base64.b64encode(raw).decode("ascii"),
        width=w,
        height=h,
        logical_w=1920,
        logical_h=1200,
        monitor_x=0,
        monitor_y=0,
        monitor_name="eDP-1",
        delta_score=12.4,
        active_window={"class": "firefox", "title": "AitherOS Dashboard", "workspace": "1", "at": [0, 0], "size": [1920, 1200]},
        open_windows=[{"class": "firefox", "title": "AitherOS Dashboard", "ws": "1"}],
        cursor_norm=(512, 340),
    )
    if include_atspi_attr:
        setattr(fr, "atspi_elements", atspi_elements if atspi_elements is not None else [])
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


def _make_engine(cfg: Dict[str, Any] | None = None) -> Any:
    base_cfg = {
        "mode": "drive",
        "speed_tier": "fastest",
        "stream_fps": 4.0,
        "max_steps": 12,
        "vision_url": "http://127.0.0.1:10000/v1/chat/completions",
        "vision_model": "aitherzeal-35b",
        "fallback_url": "http://127.0.0.1:10000/v1/chat/completions",
        "fallback_model": "inkling-2-mini",
    }
    if cfg:
        base_cfg.update(cfg)
    with mock.patch.object(agent_engine, "probe_vision_backend", return_value=(base_cfg["vision_url"], base_cfg["vision_model"])):
        return agent_engine.AwdiveEngine(cfg=base_cfg)


class TestAtspiPromptFusion(unittest.TestCase):
    def test_format_atspi_elements_canonical_and_sanitized(self) -> None:
        raw = [
            {"role": "push-button", "name": '  Save "Draft"\nNow ', "x": 820.4, "y": 44.6, "w": 64, "h": 28},
            {"role": "push-button", "name": 'Save "Draft" Now', "x": 820, "y": 45, "w": 64, "h": 28},  # duplicate
            {"role": "text", "name": "Search", "x": -10, "y": 1020, "w": 200, "h": 30},  # clamped
            {"role": "panel", "name": "EmptyBox", "x": 10, "y": 10, "w": 0, "h": 20},  # zero width filtered
            {"role": "broken", "name": "BadCoords", "x": "NaN", "y": 10, "w": 10, "h": 10},  # bad numeric filtered
            "not-a-dict",
        ]
        items = agent_engine.format_atspi_elements(raw, max_items=10)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0], "[push-button] \"Save 'Draft' Now\"@(820,45,64,28)")
        self.assertEqual(items[1], '[text] "Search"@(0,1000,200,30)')

    def test_format_atspi_elements_caps_and_fails_soft(self) -> None:
        self.assertEqual(agent_engine.format_atspi_elements(None), [])
        self.assertEqual(agent_engine.format_atspi_elements([]), [])
        many = [{"role": "push-button", "name": f"Btn {i}", "x": i * 10, "y": 10, "w": 20, "h": 20} for i in range(60)]
        self.assertEqual(len(agent_engine.format_atspi_elements(many, max_items=35)), 35)

    def test_build_planner_context_fuses_atspi_and_ocr(self) -> None:
        fr = _make_frame(
            atspi_elements=[
                {"role": "push-button", "name": "Submit", "x": 450, "y": 600, "w": 100, "h": 40},
                {"role": "entry", "name": "URL", "x": 120, "y": 40, "w": 600, "h": 30},
            ]
        )
        lines = agent_engine.build_planner_context(
            fr,
            "Click Submit",
            step=1,
            max_steps=10,
            history=["open_app(firefox)"],
            steer_notes=["use dark tab"],
            speed_tier="fastest",
            ocr_items=['"Submit"@(500,620)'],
        )
        joined = "\n".join(lines)
        self.assertIn('[push-button] "Submit"@(450,600,100,40)', joined)
        self.assertIn('[entry] "URL"@(120,40,600,30)', joined)
        self.assertIn('"Submit"@(500,620)', joined)
        self.assertIn("REDIRECT NOW", joined)
        self.assertIn("Recent: open_app(firefox)", joined)

    def test_build_planner_context_handles_missing_atspi_attr(self) -> None:
        fr = _make_frame(include_atspi_attr=False)
        if hasattr(fr, "atspi_elements"):
            delattr(fr, "atspi_elements")
        lines = agent_engine.build_planner_context(fr, "Inspect screen", step=1, max_steps=5)
        self.assertFalse(any("AT-SPI" in ln for ln in lines))

    def test_fastest_system_prompt_is_compact_and_mentions_atspi(self) -> None:
        eng_fast = _make_engine({"speed_tier": "fastest"})
        eng_bal = _make_engine({"speed_tier": "balanced"})
        p_fast = eng_fast._build_system_prompt()
        p_bal = eng_bal._build_system_prompt()
        self.assertIn("AT-SPI", p_fast)
        self.assertIn("(x,y,w,h)", p_fast)
        self.assertIn('"type":"annotate"', p_fast)
        self.assertIn('"type":"click"', p_fast)
        self.assertIn('"type":"done"', p_fast)
        self.assertLess(len(p_fast), len(p_bal) * 0.75)

    def test_shorthand_action_unwrapping_and_guide_exec(self) -> None:
        self.assertEqual(
            agent_engine._normalize_action({"annotate": {"shapes": [{"kind": "circle", "x": 100, "y": 200}]}}),
            {"type": "annotate", "shapes": [{"kind": "circle", "x": 100, "y": 200}]},
        )
        self.assertEqual(
            agent_engine._normalize_action({"annotate": [{"kind": "box", "x": 10, "y": 20}]}),
            {"type": "annotate", "shapes": [{"kind": "box", "x": 10, "y": 20}]},
        )
        self.assertEqual(
            agent_engine._normalize_action({"done": {"summary": "Finished"}}),
            {"type": "done", "summary": "Finished"},
        )
        self.assertEqual(
            agent_engine._normalize_action({"done": "Circled Save"}),
            {"type": "done", "summary": "Circled Save"},
        )
        self.assertEqual(
            agent_engine._normalize_action({"type": {"text": "hello", "submit": True}}),
            {"type": "type", "text": "hello", "submit": True},
        )
        self.assertEqual(
            agent_engine._normalize_action({"action": "key", "keys": "Return"}),
            {"type": "key", "keys": "Return"},
        )
        self.assertEqual(
            agent_engine._normalize_action({"wait": 250}),
            {"type": "wait", "ms": 250},
        )
        # Shorthand high-risk click is still caught by guardrail
        self.assertIsNotNone(agent_engine.is_high_risk_action({"click": {"label": "Delete all files", "x": 50, "y": 50}}))

        # End-to-end Guide Mode execution of shorthand annotate + done dicts
        eng = _make_engine({"mode": "guide", "voice_feedback": False})
        fr = _make_frame(640, 384)
        anns: List[List[Dict[str, Any]]] = []
        eng.on_annotations = anns.append
        with mock.patch.object(eng.input, "norm_to_logical", return_value=(320, 240)):
            s1, d1 = eng._exec_action({"annotate": {"shapes": [{"kind": "circle", "x": 200, "y": 200, "r": 24}]}}, fr)
            s2, d2 = eng._exec_action({"done": "Circled target"}, fr)
        self.assertEqual(s1, "annotate(1 shapes)")
        self.assertFalse(d1)
        self.assertEqual(len(anns), 1)
        self.assertEqual(s2, "done: Circled target")
        self.assertTrue(d2)
        self.assertEqual(eng.get_status()["phase"], "done")


class TestPartialTranscriptSteering(unittest.TestCase):
    def test_idle_partial_triggers_speculative_capture_without_worker(self) -> None:
        eng = _make_engine()
        states: List[Dict[str, Any]] = []
        eng.on_state = states.append

        warm_ev = threading.Event()
        start_calls = []

        def _fake_start() -> None:
            start_calls.append(1)

        def _fake_get_latest(max_age_s: float = 0.35) -> Any:
            warm_ev.set()
            return _make_frame(640, 384)

        with mock.patch.object(eng.stream, "start", side_effect=_fake_start), \
             mock.patch.object(eng.stream, "get_latest", side_effect=_fake_get_latest):
            res1 = eng.accept_partial_transcript("open settings")
            self.assertTrue(res1["ok"])
            self.assertFalse(res1["active"])
            self.assertTrue(res1["speculative_capture"])
            self.assertIsNone(eng._worker)
            self.assertTrue(warm_ev.wait(timeout=2.0))
            self.assertEqual(eng.get_status()["partial_transcript"], "open settings")
            self.assertIn("Hearing: open settings", eng.get_status()["status_text"])

            # Duplicate partial ignored cleanly
            dup = eng.accept_partial_transcript("  open   settings  ")
            self.assertTrue(dup.get("ignored"))
            self.assertEqual(dup.get("reason"), "duplicate")

            # Empty partial ignored cleanly
            empty = eng.accept_partial_transcript("   ")
            self.assertTrue(empty.get("ignored"))
            self.assertEqual(empty.get("reason"), "empty")

    def test_active_partial_coalesces_redirection_and_spawns_no_duplicate_worker(self) -> None:
        eng = _make_engine()
        gate = threading.Event()
        worker = threading.Thread(target=gate.wait, args=(5.0,), daemon=True)
        worker.start()
        try:
            with eng._lock:
                eng._worker = worker
                eng._phase = "acting"
                eng._goal = "open browser"

            r1 = eng.accept_partial_transcript("actually open")
            self.assertTrue(r1["active"])
            self.assertTrue(r1["queued_redirect"])
            self.assertIs(eng._worker, worker)
            self.assertEqual(eng._steering_queue, ["actually open"])

            # Incremental refinement coalesces instead of duplicating entries
            r2 = eng.accept_partial_transcript("actually open terminal instead")
            self.assertTrue(r2["queued_redirect"])
            self.assertIs(eng._worker, worker)
            self.assertEqual(eng._steering_queue, ["actually open terminal instead"])

            # Final transcript via start_task replaces pending partial cleanly without spawning new thread
            r3 = eng.start_task("actually open terminal instead and run htop")
            self.assertTrue(r3["redirected"])
            self.assertIs(eng._worker, worker)
            self.assertEqual(eng._steering_queue, ["actually open terminal instead and run htop"])
        finally:
            gate.set()
            worker.join(timeout=2.0)

    def test_stop_clears_partial_state(self) -> None:
        eng = _make_engine()
        with mock.patch.object(eng.stream, "start"), mock.patch.object(eng.stream, "get_latest", return_value=None):
            eng.accept_partial_transcript("draft command")
        eng.stop(reason="Cancelled")
        self.assertEqual(eng.get_status()["partial_transcript"], "")
        self.assertEqual(eng._last_partial_transcript, "")
        self.assertFalse(eng._partial_steer_pending)


class TestHighRiskGuardrails(unittest.TestCase):
    def test_high_risk_detection_and_safe_actions(self) -> None:
        self.assertIsNotNone(agent_engine.is_high_risk_action({"type": "confirm", "reason": "Verify wire"}))
        self.assertIsNotNone(agent_engine.is_high_risk_action({"type": "click", "label": "Confirm Payment"}))
        self.assertIsNotNone(agent_engine.is_high_risk_action({"type": "type", "text": "rm -rf /var/data"}))
        self.assertIsNotNone(agent_engine.is_high_risk_action({"type": "open_app", "command": "shutdown now"}))
        self.assertIsNotNone(agent_engine.is_high_risk_action({"type": "key", "keys": "Return", "high_risk": True}))
        self.assertIsNone(agent_engine.is_high_risk_action({"type": "click", "label": "Next Page"}))
        self.assertIsNone(agent_engine.is_high_risk_action({"type": "annotate", "label": "Delete button"}))


class TestDimensionAlignmentAndImagePrep(unittest.TestCase):
    def test_tier_target_dims(self) -> None:
        self.assertEqual(agent_engine.tier_target_dims("fastest"), (640, 384))
        self.assertEqual(agent_engine.tier_target_dims("balanced"), (1024, 640))
        for tier in ("fastest", "balanced"):
            w, h = agent_engine.tier_target_dims(tier)
            self.assertEqual(w % 32, 0)
            self.assertEqual(h % 32, 0)

    def test_align_vl_dims_invariants(self) -> None:
        cases = [
            (1920, 1200, 640, 384),
            (1920, 1080, 640, 384),
            (2560, 1440, 640, 384),
            (640, 384, 640, 384),
            (800, 500, 640, 384),
            (3840, 2160, 1024, 640),
            (100, 50, 640, 384),
            (1, 1, 640, 384),
        ]
        for sw, sh, mw, mh in cases:
            ow, oh = agent_engine.align_vl_dims(sw, sh, max_w=mw, max_h=mh)
            self.assertEqual(ow % 32, 0, f"{sw}x{sh} -> {ow}x{oh} not 32-aligned")
            self.assertEqual(oh % 32, 0, f"{sw}x{sh} -> {ow}x{oh} not 32-aligned")
            self.assertGreaterEqual(ow, 32)
            self.assertGreaterEqual(oh, 32)
            self.assertLessEqual(ow, mw)
            self.assertLessEqual(oh, mh)
        # Exact 640x384 stays 640x384 (240 VL tokens)
        self.assertEqual(agent_engine.align_vl_dims(640, 384, max_w=640, max_h=384), (640, 384))
        # 1920x1200 in fastest -> 608x384 (exact 16:10 aspect, 32-aligned)
        self.assertEqual(agent_engine.align_vl_dims(1920, 1200, max_w=640, max_h=384), (608, 384))

    def test_prepare_vlm_image_resizes_unaligned_and_fastpaths_aligned(self) -> None:
        unaligned = _make_frame(800, 500)
        b64_out, ow, oh = agent_engine._prepare_vlm_image_b64(unaligned, speed_tier="fastest")
        self.assertEqual((ow % 32, oh % 32), (0, 0))
        self.assertLessEqual(ow, 640)
        self.assertLessEqual(oh, 384)
        decoded = Image.open(io.BytesIO(base64.b64decode(b64_out)))
        self.assertEqual(decoded.size, (ow, oh))

        aligned = _make_frame(640, 384)
        b64_fast, fw, fh = agent_engine._prepare_vlm_image_b64(aligned, speed_tier="fastest")
        self.assertEqual((fw, fh), (640, 384))
        self.assertEqual(b64_fast, aligned.b64_jpeg)


class TestVlmToOcrFailoverAndBenchmark(unittest.TestCase):
    def test_vlm_500_and_empty_completion_failover_to_ocr_with_atspi(self) -> None:
        eng = _make_engine({
            "vision_url": "http://127.0.0.1:10000/v1/chat/completions",
            "vision_model": "aitherzeal-35b",
            "fallback_url": "http://127.0.0.1:19999/v1/chat/completions",
            "fallback_model": "inkling-2-mini",
        })
        fr = _make_frame(
            800,
            500,
            atspi_elements=[{"role": "push-button", "name": "Connect", "x": 300, "y": 400, "w": 120, "h": 44}],
        )
        seen_requests: List[Dict[str, Any]] = []

        def _fake_urlopen(req, timeout=5.0, context=None):
            body = json.loads(req.data.decode("utf-8"))
            seen_requests.append({"url": req.full_url, "body": body})
            user_content = body["messages"][1]["content"]
            is_vlm = isinstance(user_content, list)
            if is_vlm:
                if "10000" in req.full_url:
                    raise urllib.error.HTTPError(
                        req.full_url, 500, "Internal Server Error", {}, io.BytesIO(b"q4_mmproj_encode_rgb failed rc=-3")
                    )
                # Simulate wedged HTTP 200 with completion_tokens=0 empty content!
                return _FakeHTTPResponse({
                    "choices": [{"message": {"content": ""}}],
                    "usage": {"completion_tokens": 0},
                })
            # Fallback structured AT-SPI + OCR call succeeds on configured fallback_url
            if "19999" in req.full_url:
                return _FakeHTTPResponse({
                    "choices": [{
                        "message": {
                            "content": json.dumps({
                                "thought": "Clicking Connect button via AT-SPI + OCR",
                                "speak": "Clicking Connect",
                                "actions": [{"type": "click", "x": 360, "y": 422, "label": "Connect"}],
                            })
                        }
                    }],
                    "usage": {"completion_tokens": 38},
                })
            raise OSError("unexpected fallback url")

        with mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_urlopen), \
             mock.patch.object(agent_engine, "_extract_ocr_boxes", return_value=['"Connect"@(360,422)']):
            plan = eng._call_vision_model(fr, "Click Connect", [])

        self.assertEqual(plan["actions"][0]["type"], "click")
        self.assertEqual(plan["actions"][0]["x"], 360)
        self.assertTrue(eng._vision_model.endswith("+ocr"))
        self.assertGreater(eng._vlm_cooldown_until, time.monotonic())

        # Verify fallback prompt fused BOTH AT-SPI widget and dark-mode OCR label
        fb_req = [r for r in seen_requests if "19999" in r["url"]]
        self.assertEqual(len(fb_req), 1)
        fb_text = fb_req[0]["body"]["messages"][1]["content"]
        self.assertIn('[push-button] "Connect"@(300,400,120,44)', fb_text)
        self.assertIn('"Connect"@(360,422)', fb_text)

    def test_benchmark_grounding_reports_latency_and_json_validity(self) -> None:
        eng = _make_engine()
        fr = _make_frame(
            800,
            500,
            atspi_elements=[{"role": "push-button", "name": "Launch", "x": 400, "y": 500, "w": 100, "h": 40}],
        )

        def _fake_urlopen(req, timeout=5.0, context=None):
            if "10000" in req.full_url:
                return _FakeHTTPResponse({
                    "choices": [{"message": {"content": ""}}],
                    "usage": {"completion_tokens": 0},
                })
            return _FakeHTTPResponse({
                "choices": [{
                    "message": {
                        "content": json.dumps({
                            "thought": "Highlighting Launch button",
                            "actions": [
                                {"type": "annotate", "shapes": [{"kind": "circle", "x": 450, "y": 520, "r": 28, "label": "Launch"}]},
                                {"type": "done", "summary": "Circled Launch button"},
                            ],
                        })
                    }
                }],
                "usage": {"completion_tokens": 42},
            })

        with mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_urlopen), \
             mock.patch.object(agent_engine, "_extract_ocr_boxes", return_value=['"Launch"@(450,520)']):
            report = eng.benchmark_grounding(
                frame=fr,
                lanes=[
                    ("vlm", "http://127.0.0.1:10000/v1/chat/completions", "aitherzeal-35b"),
                    ("structured_ocr", "http://127.0.0.1:18888/v1/chat/completions", "inkling-2-mini"),
                ],
                timeout_s=2.0,
            )

        self.assertTrue(report["ok"])
        self.assertTrue(report["aligned_32"])
        self.assertEqual(report["atspi_count"], 1)
        self.assertEqual(report["ocr_count"], 1)
        self.assertEqual(len(report["lanes"]), 2)
        self.assertFalse(report["lanes"][0]["json_valid"])
        self.assertIn("empty completion", report["lanes"][0]["error"])
        self.assertTrue(report["lanes"][1]["json_valid"])
        self.assertEqual(report["lanes"][1]["action_types"], ["annotate", "done"])
        self.assertIn("inkling-2-mini", report["best_lane"])
        self.assertIsInstance(report["best_latency_ms"], float)

    def test_open_core_clean_no_private_ips(self) -> None:
        src = Path(agent_engine.__file__).read_text(encoding="utf-8")
        cgnat_prefix = ".".join(("100", "64")) + "."
        self.assertNotIn(cgnat_prefix, src)

        with mock.patch.dict(
            os.environ,
            {
                "AWDIVE_VISION_URL": "http://127.0.0.1:18150",
                "AWDIVE_FALLBACK_URL": "http://127.0.0.1:18151/v1",
                "AWDIVE_FALLBACK_MODEL": "local-fast-mini",
            },
            clear=False,
        ):
            eng = _make_engine({"vision_url": "", "fallback_url": "", "fallback_model": ""})
            vc = eng._resolve_vision_candidates()
            fc = eng._resolve_fallback_candidates()
            self.assertTrue(any(u == "http://127.0.0.1:18150/v1/chat/completions" for u, _ in vc))
            self.assertEqual(fc[0], ("http://127.0.0.1:18151/v1/chat/completions", "local-fast-mini"))


class TestGuideTakeoverAndWorkerIsolation(unittest.TestCase):
    def test_guide_mode_ignores_physical_mouse_takeover(self) -> None:
        eng = _make_engine({"mode": "guide", "voice_feedback": False})
        fr = _make_frame(
            640,
            384,
            atspi_elements=[{"role": "push-button", "name": "Menu", "x": 10, "y": 10, "w": 60, "h": 30}],
        )
        annotations_seen: List[List[Dict[str, Any]]] = []
        eng.on_annotations = annotations_seen.append

        def _fake_urlopen(req, timeout=5.0, context=None):
            return _FakeHTTPResponse({
                "choices": [{
                    "message": {
                        "content": json.dumps({
                            "thought": "Highlighting Menu button",
                            "actions": [
                                {"type": "annotate", "shapes": [{"kind": "circle", "x": 40, "y": 25, "r": 24, "label": "Menu"}]},
                                {"type": "done", "summary": "Circled Menu button"},
                            ],
                        })
                    }
                }],
                "usage": {"completion_tokens": 35},
            })

        with mock.patch.object(eng.input, "connect"), \
             mock.patch.object(eng.input, "reset_takeover"), \
             mock.patch.object(eng.input, "check_physical_takeover", return_value=True) as mock_takeover, \
             mock.patch.object(eng.input, "norm_to_logical", return_value=(76, 30)), \
             mock.patch.object(eng.stream, "start"), \
             mock.patch.object(eng.stream, "stop"), \
             mock.patch.object(eng.stream, "get_latest", return_value=fr), \
             mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_urlopen):
            res = eng.start_task("Highlight Menu", mode="guide")
            self.assertTrue(res["started"])
            assert eng._worker is not None
            eng._worker.join(timeout=3.0)

        st = eng.get_status()
        self.assertEqual(st["phase"], "done")
        self.assertFalse(st["paused_takeover"])
        self.assertEqual(st["status_text"], "Circled Menu button")
        self.assertEqual(len(annotations_seen), 1)
        mock_takeover.assert_not_called()

    def test_stale_worker_after_stop_and_restart_never_stomps_new_run(self) -> None:
        eng = _make_engine({"mode": "guide", "voice_feedback": False})
        fr = _make_frame(640, 384)
        run1_entered = threading.Event()
        run1_release = threading.Event()

        def _fake_urlopen(req, timeout=5.0, context=None):
            body = json.loads(req.data.decode("utf-8"))
            user_txt = body["messages"][1]["content"][0]["text"]
            if "OLD_RUN_GOAL" in user_txt:
                run1_entered.set()
                run1_release.wait(timeout=4.0)
                # Return a stale completion that would overwrite phase/status/latency if unguarded
                return _FakeHTTPResponse({
                    "choices": [{
                        "message": {
                            "content": json.dumps({
                                "thought": "Stale run 1 finished",
                                "actions": [{"type": "done", "summary": "STALE_OVERWRITE"}],
                            })
                        }
                    }],
                    "usage": {"completion_tokens": 20},
                })
            # Run 2 finishes rapidly with distinct summary and latency
            time.sleep(0.01)
            return _FakeHTTPResponse({
                "choices": [{
                    "message": {
                        "content": json.dumps({
                            "thought": "New run 2 finished",
                            "actions": [{"type": "done", "summary": "NEW_RUN_DONE"}],
                        })
                    }
                }],
                "usage": {"completion_tokens": 22},
            })

        with mock.patch.object(eng.input, "connect"), \
             mock.patch.object(eng.input, "reset_takeover"), \
             mock.patch.object(eng.stream, "start"), \
             mock.patch.object(eng.stream, "stop"), \
             mock.patch.object(eng.stream, "get_latest", return_value=fr), \
             mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_urlopen):
            eng.start_task("OLD_RUN_GOAL", mode="guide")
            w1 = eng._worker
            self.assertIsNotNone(w1)
            self.assertTrue(run1_entered.wait(timeout=2.0))

            # Stop run 1 while it is blocked in urlopen, then start run 2
            eng.stop(reason="User aborted")
            eng.start_task("NEW_RUN_GOAL", mode="guide")
            w2 = eng._worker
            self.assertIsNotNone(w2)
            assert w2 is not None
            w2.join(timeout=3.0)

            st_after_w2 = eng.get_status()
            self.assertEqual(st_after_w2["phase"], "done")
            self.assertEqual(st_after_w2["status_text"], "NEW_RUN_DONE")
            run2_latency = st_after_w2["last_latency_ms"]
            self.assertGreater(run2_latency, 0.0)

            # Now unblock stale worker 1 and confirm it exits without touching run 2 state
            run1_release.set()
            assert w1 is not None
            w1.join(timeout=3.0)

            st_final = eng.get_status()
            self.assertEqual(st_final["phase"], "done")
            self.assertEqual(st_final["status_text"], "NEW_RUN_DONE")
            self.assertEqual(st_final["last_latency_ms"], run2_latency)
            self.assertNotIn("STALE_OVERWRITE", " ".join(st_final["history"]))


class TestPostActionVerifyAndContextFusion(unittest.TestCase):
    def test_drive_mode_defers_done_bundled_with_mutating_actions_until_verified(self) -> None:
        eng = _make_engine({"mode": "drive", "speed_tier": "fastest", "voice_feedback": False, "max_steps": 4})
        fr = _make_frame(640, 384)
        calls = {"n": 0}
        clip_values = ["old clip", "old clip", "First paragraph copied!"]

        def _fake_clip(*_a, **_kw) -> str:
            return clip_values.pop(0) if len(clip_values) > 1 else clip_values[0]

        def _fake_vlm(frame, goal, steer, **_kw):
            calls["n"] += 1
            if calls["n"] == 1:
                # Model tries to blindly declare done right after click+Ctrl+c
                return {
                    "thought": "selecting paragraph",
                    "actions": [
                        {"type": "click", "x": 400, "y": 250, "clicks": 3, "label": "paragraph"},
                        {"type": "key", "keys": "Ctrl+c"},
                        {"type": "done", "summary": "Blind done"},
                    ],
                }
            return {
                "thought": "verified clipboard updated",
                "actions": [{"type": "done", "summary": "Verified copied paragraph"}],
            }

        with mock.patch.object(agent_engine, "_try_awxr_spatial_command", return_value=None), \
             mock.patch.object(agent_engine, "_read_clipboard_text", side_effect=_fake_clip), \
             mock.patch.object(eng.input, "connect"), \
             mock.patch.object(eng.input, "reset_takeover"), \
             mock.patch.object(eng.input, "check_physical_takeover", return_value=False), \
             mock.patch.object(eng.input, "click", return_value=True) as m_click, \
             mock.patch.object(eng.input, "press_key_combo", return_value=True), \
             mock.patch.object(eng.stream, "start"), \
             mock.patch.object(eng.stream, "stop"), \
             mock.patch.object(eng.stream, "get_latest", return_value=fr), \
             mock.patch.object(eng, "_call_vision_model", side_effect=_fake_vlm):
            eng.start_task("select the first paragraph and copy it", mode="drive")
            assert eng._worker is not None
            eng._worker.join(timeout=3.0)

        self.assertEqual(calls["n"], 2, "must not finish on turn 1 when done is bundled with mutating click/key")
        m_click.assert_called_once()
        self.assertEqual(m_click.call_args.kwargs.get("clicks"), 3)
        st = eng.get_status()
        self.assertEqual(st["phase"], "done")
        self.assertEqual(st["status_text"], "Verified copied paragraph")
        self.assertTrue(any("deferred done" in h for h in st["history"]))

    def test_vlm_payload_disables_thinking_and_fuses_omnivision_and_clipboard(self) -> None:
        eng = _make_engine({
            "vision_url": "http://127.0.0.1:10000/v1/chat/completions",
            "vision_model": "aither-vision",
            "speed_tier": "fastest",
        })
        eng._omnivision_reader = lambda: ["User reading article in browser"]
        fr = _make_frame(640, 384)
        captured_payloads = []

        def _fake_urlopen(req, timeout=None, context=None):
            captured_payloads.append((json.loads(req.data.decode("utf-8")), timeout))
            return _FakeHTTPResponse({"choices": [{"message": {"content": '{"thought":"ok","actions":[{"type":"done","summary":"ok"}]}'}}]})

        with mock.patch.object(agent_engine, "_read_clipboard_text", return_value="Copied text sample"), \
             mock.patch.object(agent_engine, "_extract_ocr_boxes", return_value=['"First line"@(300,200 [100..500,190..210])']), \
             mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_urlopen):
            plan = eng._call_vision_model(fr, "select the first paragraph and copy it", [])

        self.assertEqual(plan["actions"][0]["type"], "done")
        self.assertEqual(len(captured_payloads), 1)
        payload, timeout_used = captured_payloads[0]
        self.assertEqual(payload.get("chat_template_kwargs"), {"enable_thinking": False})
        self.assertGreaterEqual(timeout_used, 8.0)
        user_text = payload["messages"][-1]["content"][0]["text"]
        self.assertIn("OmniVision: User reading article in browser", user_text)
        self.assertIn('Clipboard: "Copied text sample"', user_text)
        self.assertIn("First line", user_text)

    def test_line_parser_supports_triple_click_verb(self) -> None:
        act, err = agent_engine.parse_action_line("triple 420 260")
        self.assertIsNone(err)
        self.assertEqual(act["type"], "click")
        self.assertEqual(act["clicks"], 3)
        self.assertEqual((act["x"], act["y"]), (420, 260))

    def test_parse_plan_content_wraps_bare_single_action_json(self) -> None:
        eng = _make_engine({"mode": "guide"})
        fr = _make_frame(640, 384)
        bare = '{"type":"annotate","shapes":[{"kind":"box","x":400,"y":250,"w":300,"h":80,"label":"first paragraph"}]}'
        plan = eng._parse_plan_content(bare, frame=fr)
        self.assertIsNotNone(plan)
        assert plan is not None
        self.assertEqual(len(plan["actions"]), 1)
        self.assertEqual(plan["actions"][0]["type"], "annotate")


if __name__ == "__main__":
    unittest.main()
