"""Exhaustive click-everything audit tests for awdive Overlay HUD & Daemon endpoints."""
from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from awdive import config as cfg_mod
from awdive import daemon as daemon_mod
from awdive import overlay_hud as hud_mod


class _FakeWidget:
    def __init__(self, label: str = "") -> None:
        self._label = label
        self._tooltip = ""
        self._active = False
        self._visible = True
        self._text = label
        self._css: set[str] = set()

    def set_label(self, lbl: str) -> None:
        self._label = lbl

    def get_label(self) -> str:
        return self._label

    def set_text(self, txt: str) -> None:
        self._text = txt

    def get_text(self) -> str:
        return self._text

    def set_tooltip_text(self, tip: str) -> None:
        self._tooltip = tip

    def set_active(self, val: bool) -> None:
        self._active = bool(val)

    def get_active(self) -> bool:
        return self._active

    def set_visible(self, val: bool) -> None:
        self._visible = bool(val)

    def get_visible(self) -> bool:
        return self._visible

    def add_css_class(self, cls: str) -> None:
        self._css.add(cls)

    def remove_css_class(self, cls: str) -> None:
        self._css.discard(cls)


class _FakeHud:
    def __init__(self) -> None:
        self.visible = False
        self.is_mic_active = False
        self.notices: List[str] = []
        self.applied: List[Dict[str, Any]] = []
        self.confirmations: List[Any] = []
        self._status_lbl = _FakeWidget("Ready")

    def get_visible(self) -> bool:
        return self.visible

    def present(self) -> None:
        self.visible = True

    def hide(self) -> None:
        self.visible = False

    def show_and_focus(self) -> None:
        self.visible = True

    def show_notice(self, text: str) -> None:
        self.notices.append(str(text))
        self._status_lbl.set_text(str(text))

    def set_mic_state(self, listening: bool, _level: float = 0.0) -> None:
        self.is_mic_active = bool(listening)

    def apply_theme(self, theme: Dict[str, Any], cfg: Dict[str, Any]) -> None:
        self.applied.append({"theme": dict(theme), "cfg": dict(cfg)})

    def set_confirmation(self, info: Any) -> None:
        self.confirmations.append(info)


def _make_headless_daemon(tmp_dir: Path) -> daemon_mod.AwdiveDaemon:
    d = object.__new__(daemon_mod.AwdiveDaemon)
    d.cfg = dict(cfg_mod.DEFAULT_CONFIG)
    d.theme = cfg_mod.load_os_theme(d.cfg, darkglass_path=tmp_dir / "missing.json", desktop_path=tmp_dir / "missing2.json")
    d._theme_mtime = (0.0, 0.0)
    d._started_at = 0.0
    d._submap_lock = __import__("threading").Lock()
    d._submap_active = False
    d._last_esc_ts = 0.0
    d._esc_window_s = 0.55
    d._ui_ready = False
    d._mic_session_gen = 0
    d._last_bridge_sig = None
    d._last_instant_scroll = None
    d._sandbox_auto_owned = False
    d.bridge = None
    d.overlay = mock.MagicMock()
    d.hud = _FakeHud()

    d.voice = mock.MagicMock()
    d.voice.is_listening = False
    d.voice.start_listening.return_value = True

    d.engine = mock.MagicMock()
    d.engine.stream = mock.MagicMock()
    d.engine.get_status.return_value = {
        "active": False,
        "paused_takeover": False,
        "phase": "idle",
        "mode": "drive",
        "step": 0,
        "goal": "",
        "status_text": "Ready",
    }
    d.engine.start_task.return_value = {"ok": True, "started": True}

    from awdive.context_manager import ContextManager

    d.context_mgr = ContextManager(bridge=None, cfg=d.cfg)
    d.sandbox = mock.MagicMock()
    d.sandbox._session = None
    d.sandbox.status.return_value = {"ok": True, "active": False}
    return d


class TestHudClickAudit(unittest.TestCase):
    def test_hud_mode_cycle_and_submap_reset_on_mode_change(self) -> None:
        self.assertEqual(hud_mod.next_hud_mode("drive"), "guide")
        self.assertEqual(hud_mod.next_hud_mode("guide"), "background")
        self.assertEqual(hud_mod.next_hud_mode("background"), "drive")
        self.assertEqual(hud_mod.next_hud_mode("unknown"), "drive")

        with tempfile.TemporaryDirectory() as td:
            d = _make_headless_daemon(Path(td))
            d._submap_active = True
            with mock.patch.object(daemon_mod, "save_config", side_effect=lambda c: dict(c)), \
                 mock.patch.object(daemon_mod, "reset_takeover_submap", return_value=True) as mock_reset:
                d._handle_settings_change({"mode": "guide"})
            self.assertFalse(d.submap_active)
            mock_reset.assert_called_once()

    def test_hud_refresh_labels_syncs_all_popover_controls_and_stop_label(self) -> None:
        from types import SimpleNamespace

        hud = SimpleNamespace(
            _cfg={
                **cfg_mod.DEFAULT_CONFIG,
                "mode": "guide",
                "speed_tier": "balanced",
                "cursor_speed": "instant",
                "overlay_color": "fairies",
                "voice_feedback": False,
                "require_confirm_high_risk": False,
                "privacy_mask": False,
                "scope_window": "antigravity",
                "context_pin_window": "antigravity",
            },
            _theme={"kicker_glyph": "✦", "kicker_brand": "FAIRIES"},
            _active=False,
            _listening=False,
            _syncing_ui=False,
            _brand_lbl=_FakeWidget(),
            _mode_btn=_FakeWidget(),
            _tier_btn=_FakeWidget(),
            _stop_btn=_FakeWidget("■ Stop"),
            _hint_lbl=_FakeWidget(),
            _cursor_btns={k: _FakeWidget(k) for k in ("smooth", "fast", "instant")},
            _aura_btns={k: _FakeWidget(k) for k in cfg_mod.OVERLAY_COLOR_PRESETS},
            _vf_chk=_FakeWidget(),
            _hr_chk=_FakeWidget(),
            _privacy_chk=_FakeWidget(),
            _scope_btn=_FakeWidget(),
            _pin_btn=_FakeWidget(),
        )

        hud_mod.AwdiveHudWindow._refresh_labels(hud)

        self.assertEqual(hud._brand_lbl.get_text(), "✦ FAIRIES · AWDIVE")
        self.assertEqual(hud._mode_btn.get_label(), "◎ Guide")
        self.assertEqual(hud._tier_btn.get_label(), "Balanced")
        self.assertIn("accent", hud._cursor_btns["instant"]._css)
        self.assertNotIn("accent", hud._cursor_btns["fast"]._css)
        self.assertIn("accent", hud._aura_btns["fairies"]._css)
        self.assertFalse(hud._vf_chk.get_active())
        self.assertFalse(hud._hr_chk.get_active())
        self.assertFalse(hud._privacy_chk.get_active())
        self.assertTrue(hud._scope_btn.get_active())
        self.assertTrue(hud._pin_btn.get_active())
        self.assertIn("Pinned: antigravity", hud._pin_btn.get_label())
        # Idle HUD shows "✕ Close", NOT "■ Stop"
        self.assertEqual(hud._stop_btn.get_label(), "✕ Close")

        # When active, switches to "■ Stop"
        hud._active = True
        hud_mod.AwdiveHudWindow._refresh_labels(hud)
        self.assertEqual(hud._stop_btn.get_label(), "■ Stop")

    def test_scope_and_pin_empty_window_guards_and_reset_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = _make_headless_daemon(Path(td))
            with mock.patch.object(daemon_mod, "save_config", side_effect=lambda c: dict(c)):
                # Empty active window when toggling Scope ON -> shows notice instead of silent no-op
                with mock.patch.object(d, "_detect_active_window_scope", return_value=""):
                    d._handle_scope_toggle_ui(True)
                    self.assertTrue(any("No active target window" in n for n in d.hud.notices))

                    d.hud.notices.clear()
                    d._handle_context_pin_ui(True)
                    self.assertEqual(d.cfg.get("context_pin_window"), "")
                    self.assertTrue(any("No active target window" in n for n in d.hud.notices))

                # Valid active window -> pins & scopes cleanly, then Reset clears both
                with mock.patch.object(d, "_detect_active_window_scope", return_value="chromium"):
                    d._handle_context_pin_ui(True)
                    self.assertEqual(d.cfg.get("context_pin_window"), "chromium")
                    self.assertEqual(d.cfg.get("scope_window"), "chromium")
                    self.assertTrue(any("Pinned context: chromium" in n for n in d.hud.notices))

                d._handle_context_reset_ui()
                self.assertEqual(d.cfg.get("context_pin_window"), "")
                self.assertEqual(d.cfg.get("scope_window"), "")

    def test_every_hud_button_has_working_daemon_command_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = _make_headless_daemon(Path(td))
            with mock.patch.object(daemon_mod, "save_config", side_effect=lambda c: dict(c)), \
                 mock.patch.object(daemon_mod, "reset_takeover_submap", return_value=True), \
                 mock.patch.object(daemon_mod.GLib, "idle_add", side_effect=lambda fn, *a: fn(*a)):
                # Drive / Guide / Background
                for mode in ("drive", "guide", "background"):
                    r = d.dispatch_command({"action": mode, "goal": "test goal"})
                    self.assertTrue(r.get("ok"), f"action={mode} failed: {r}")

                # Pause / Resume / Confirm / Stop
                r_pause = d.dispatch_command({"action": "pause", "reason": "user pause"})
                self.assertTrue(r_pause.get("ok"))
                r_resume = d.dispatch_command({"action": "resume"})
                self.assertTrue(r_resume.get("ok"))
                d.engine.resume_after_takeover.assert_called_once()

                r_conf = d.dispatch_command({"action": "confirm", "approved": True})
                self.assertTrue(r_conf.get("ok") and r_conf.get("approved") is True)
                d.engine.resolve_confirmation.assert_called_with(True)

                r_stop = d.dispatch_command({"action": "stop", "clear_annotations": True})
                self.assertTrue(r_stop.get("ok") and r_stop.get("annotations_cleared") is True)

                # Mic toggle on/off
                r_v_on = d.dispatch_command({"action": "voice", "state": "on"})
                self.assertTrue(r_v_on.get("ok") and r_v_on.get("listening") is True)
                r_v_off = d.dispatch_command({"action": "voice_stop"})
                self.assertTrue(r_v_off.get("ok") and r_v_off.get("listening") is False)

                # Privacy / Scope / Context Pin / Reset / Rollback / Clear / Sync-Theme / Settings / Hide
                for payload in (
                    {"action": "privacy", "toggle": True},
                    {"action": "scope", "window": "foot"},
                    {"action": "context_pin", "window": "foot", "frozen": True},
                    {"action": "context_reset", "clear_pins": True},
                    {"action": "clear"},
                    {"action": "sync-theme"},
                    {"action": "settings", "updates": {"cursor_speed": "smooth", "overlay_color": "hearth"}},
                    {"action": "hide"},
                ):
                    r = d.dispatch_command(payload)
                    self.assertTrue(r.get("ok"), f"payload={payload} failed: {r}")

                # Undo / Rollback (empty ledger returns ok=False cleanly without throwing)
                r_rb = d.dispatch_command({"action": "rollback"})
                self.assertIn("action", r_rb)

    def test_hud_build_ui_wires_every_declared_callback(self) -> None:
        hud_src = (REPO_ROOT / "awdive" / "overlay_hud.py").read_text(encoding="utf-8")
        daemon_src = (REPO_ROOT / "awdive" / "daemon.py").read_text(encoding="utf-8")
        # Every callback parameter in AwdiveHudWindow.__init__ must be passed by daemon._build_ui
        init_m = re.search(r"class AwdiveHudWindow.*?def __init__\((.*?)\)\s*->\s*None:", hud_src, re.S)
        self.assertIsNotNone(init_m)
        callbacks = re.findall(r"\b(on_[a-z_]+)\s*:", init_m.group(1))
        self.assertGreaterEqual(len(callbacks), 10)
        for cb in callbacks:
            self.assertIn(f"{cb}=", daemon_src, f"Daemon._build_ui missing callback wiring for {cb}")
        # Verify all 8 aura presets from config.OVERLAY_COLOR_PRESETS appear in HUD popover
        for key in cfg_mod.OVERLAY_COLOR_PRESETS:
            self.assertIn(f'"{key}"', hud_src)


if __name__ == "__main__":
    unittest.main()
