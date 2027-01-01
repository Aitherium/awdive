"""Unit tests for fail-soft awscreen.omnivision.find_element precision fallback in awdive."""
from __future__ import annotations

import base64
import io
import sys
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from _pkg_isolation import ensure_worktree_pkg

ensure_worktree_pkg("awdive/agent_engine.py")
from awdive import agent_engine

ScreenFrame = agent_engine.ScreenFrame


def _make_frame(w: int = 800, h: int = 500, atspi_elements=None) -> ScreenFrame:
    im = Image.new("RGB", (w, h), (20, 24, 34))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=80)
    raw = buf.getvalue()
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
        delta_score=5.0,
        active_window={"class": "firefox", "title": "App", "workspace": "1", "at": [0, 0], "size": [1920, 1200]},
        open_windows=[],
        cursor_norm=(500, 500),
    )
    fr.atspi_elements = atspi_elements if atspi_elements is not None else []
    return fr


def _make_engine(cfg=None):
    base_cfg = {
        "mode": "drive",
        "speed_tier": "fastest",
        "voice_feedback": False,
        "vision_url": "http://127.0.0.1:10000/v1/chat/completions",
        "vision_model": "aithercore-14b-omni",
    }
    if cfg:
        base_cfg.update(cfg)
    with mock.patch.object(agent_engine, "probe_vision_backend", return_value=(base_cfg["vision_url"], base_cfg["vision_model"])):
        return agent_engine.AwdiveEngine(cfg=base_cfg)


class TestOmniVisionGrounderFallback(unittest.TestCase):
    def test_low_confidence_click_uses_omnivision_fallback_and_scales_to_norm_1000(self) -> None:
        eng = _make_engine()
        fr = _make_frame(
            800,
            500,
            atspi_elements=[{"role": "push-button", "name": "Deploy", "x": 150, "y": 200, "w": 100, "h": 40}],
        )
        seen_calls = []

        fake_ov = types.ModuleType("awscreen.omnivision")

        def fake_find_element(img, desc, **kwargs):
            seen_calls.append((img.size, desc, kwargs))
            return types.SimpleNamespace(
                found=True,
                click_target={"x": 200, "y": 125},  # 200/800=250.0, 125/500=250.0 in 0..1000
                tier_used="tier0",
            )

        fake_ov.find_element = fake_find_element
        fake_pkg = types.ModuleType("awscreen")
        fake_pkg.omnivision = fake_ov

        with mock.patch.dict(sys.modules, {"awscreen": fake_pkg, "awscreen.omnivision": fake_ov}), \
             mock.patch.object(eng.input, "norm_to_logical", side_effect=lambda nx, ny: (int(nx), int(ny))), \
             mock.patch.object(eng.input, "click", return_value=True) as m_click:
            desc, done = eng._exec_action(
                {"type": "click", "x": 500, "y": 500, "label": "Deploy", "confidence": 0.4},
                fr,
            )

        self.assertFalse(done)
        self.assertIn("[omnivision:tier0]", desc)
        m_click.assert_called_once()
        self.assertEqual(m_click.call_args.args[:2], (250, 250))
        self.assertEqual(len(seen_calls), 1)
        self.assertEqual(seen_calls[0][1], "Deploy")
        self.assertIsNotNone(seen_calls[0][2]["atspi"])
        self.assertEqual(seen_calls[0][2]["atspi"]["nodes"][0]["name"], "Deploy")

    def test_failed_whole_frame_grounder_falls_back_to_omnivision(self) -> None:
        eng = _make_engine({"grounder_url": "http://127.0.0.1:18099/v1/chat/completions"})
        fr = _make_frame(1000, 1000)

        fake_ov = types.ModuleType("awscreen.omnivision")
        fake_ov.find_element = lambda img, desc, **kw: types.SimpleNamespace(
            found=True, click_target={"x": 420, "y": 310}, tier_used="tier2_som"
        )
        fake_pkg = types.ModuleType("awscreen")
        fake_pkg.omnivision = fake_ov

        with mock.patch.dict(sys.modules, {"awscreen": fake_pkg, "awscreen.omnivision": fake_ov}), \
             mock.patch.object(eng, "_should_refine_click", return_value=True), \
             mock.patch.object(eng, "_refine_click_with_grounder", return_value=None), \
             mock.patch.object(eng.input, "norm_to_logical", side_effect=lambda nx, ny: (int(nx), int(ny))), \
             mock.patch.object(eng.input, "click", return_value=True) as m_click:
            desc, _ = eng._exec_action({"type": "click", "x": 100, "y": 100, "label": "Settings gear"}, fr)

        self.assertIn("[omnivision:tier2_som]", desc)
        self.assertEqual(m_click.call_args.args[:2], (420, 310))

    def test_high_confidence_click_skips_omnivision_and_missing_awscreen_fails_soft(self) -> None:
        eng = _make_engine()
        fr = _make_frame(800, 500)

        # High confidence skips OmniVision
        self.assertFalse(eng._should_omnivision_fallback(
            {"type": "click", "x": 200, "y": 200, "label": "Save", "high_confidence": True}
        ))
        # Normal click without low confidence or failed grounder skips OmniVision
        self.assertFalse(eng._should_omnivision_fallback(
            {"type": "click", "x": 200, "y": 200, "label": "Save"}
        ))
        # Missing coords on named target triggers OmniVision
        self.assertTrue(eng._should_omnivision_fallback(
            {"type": "click", "label": "Save"}
        ))
        # Explicit config disable turns it off
        eng_off = _make_engine({"omnivision_grounding_fallback": False})
        self.assertFalse(eng_off._should_omnivision_fallback({"type": "click", "label": "Save", "confidence": 0.2}))

        # Raising awscreen fails soft and falls back to original coords
        fake_ov = types.ModuleType("awscreen.omnivision")

        def _boom(*_a, **_kw):
            raise RuntimeError("mmproj unavailable")

        fake_ov.find_element = _boom
        fake_pkg = types.ModuleType("awscreen")
        fake_pkg.omnivision = fake_ov

        with mock.patch.dict(sys.modules, {"awscreen": fake_pkg, "awscreen.omnivision": fake_ov}), \
             mock.patch.object(eng.input, "norm_to_logical", side_effect=lambda nx, ny: (int(nx), int(ny))), \
             mock.patch.object(eng.input, "click", return_value=True) as m_click:
            desc, _ = eng._exec_action({"type": "click", "x": 333, "y": 444, "label": "Submit", "confidence": 0.3}, fr)

        self.assertNotIn("[omnivision:", desc)
        self.assertEqual(m_click.call_args.args[:2], (333, 444))


if __name__ == "__main__":
    unittest.main()
