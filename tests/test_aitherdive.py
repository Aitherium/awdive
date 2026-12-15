"""Unit tests for AitherDive (config, theme sync, JSON planner parsing, safety guardrails, Wayland wire packing)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from awnix_aitherdive.agent_engine import _extract_json_obj, is_high_risk_action
from awnix_aitherdive.config import hex_to_rgb01, load_config, load_os_theme, save_config
from awnix_aitherdive.voice_io import _polish_transcript
from awnix_aitherdive.wayland_input import _generate_xkb_keymap_bytes, _pack_wl_str, _wl_msg


class TestAitherDiveCore(unittest.TestCase):
    def test_config_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "aitherdive.json"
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
        self.assertEqual(_polish_transcript("open aether dive on uprise os"), "open AitherDive on UprizeOS")
        self.assertEqual(_polish_transcript("Thank you."), "")

    def test_wayland_wire_packing(self) -> None:
        packed = _pack_wl_str("wl_seat")
        self.assertEqual(len(packed) % 4, 0)
        msg = _wl_msg(1, 0, b"\x02\x00\x00\x00")
        self.assertEqual(len(msg), 12)
        kmap = _generate_xkb_keymap_bytes()
        if kmap is not None:
            self.assertIn(b"xkb_keymap", kmap)


if __name__ == "__main__":
    unittest.main()
