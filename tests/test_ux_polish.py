"""Comprehensive UX polish tests for awdive Overlay HUD, Voice I/O, Instant Grammar, OS Control, and Daemon."""
from __future__ import annotations

import array
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gtk

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
from _pkg_isolation import REPO_ROOT, ensure_worktree_pkg  # noqa: E402

ensure_worktree_pkg()

from awdive import config as cfg_mod
from awdive import daemon as daemon_mod
from awdive import instant_grammar, os_control, overlay_hud, voice_io


def _make_pcm(amplitude: int, duration_s: float = 0.1, sample_rate: int = 16000) -> bytes:
    n = int(sample_rate * duration_s)
    if amplitude <= 0:
        return b"\x00\x00" * n
    samples = array.array(
        "h",
        (int(amplitude * math.sin(2.0 * math.pi * 440.0 * i / sample_rate)) for i in range(n)),
    )
    return samples.tobytes()


class _FakeWidget:
    def __init__(self, text: str = "") -> None:
        self._text = text
        self._label = text
        self._tooltip = ""
        self._active = False
        self._visible = True
        self._css: set[str] = set()

    def set_text(self, txt: str) -> None:
        self._text = txt

    def get_text(self) -> str:
        return self._text

    def set_label(self, lbl: str) -> None:
        self._label = lbl

    def get_label(self) -> str:
        return self._label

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


class _FakePopover:
    def __init__(self) -> None:
        self.popdowns = 0

    def popdown(self) -> None:
        self.popdowns += 1


class TestOverlayHudDarkGlassAndStates(unittest.TestCase):
    def test_darkglass_css_parses_cleanly_in_gtk4_across_all_tiers_and_reduced_motion(self) -> None:
        themes = [
            {},  # Obsidian DarkGlass fallbacks
            {"preset": "hearth", "accent": "#f5a642", "accent_alt": "#e07a5f", "bg_deep": "#07080b", "bg_base": "#0c0e13"},
            {"preset": "aitheros", "accent": "#38bdf8", "accent_alt": "#8b5cf6", "bg_deep": "#07080b", "bg_base": "#0c0e13"},
            {"preset": "uprizeos", "accent": "#34d399", "accent_alt": "#38bdf8", "bg_deep": "#07080b", "bg_base": "#0c0e13"},
            {"preset": "fairies", "accent": "#e8b04a", "accent_alt": "#38bdf8", "bg_deep": "#07080b", "bg_base": "#0c0e13"},
        ]
        for rm in (False, True):
            for th in themes:
                css_bytes = overlay_hud._build_hud_css(th, reduced_motion=rm)
                errs: list[tuple[str, str]] = []
                provider = Gtk.CssProvider()
                provider.connect("parsing-error", lambda _p, sec, err: errs.append((sec.to_string(), err.message)))
                overlay_hud._load_css_bytes(provider, css_bytes)
                self.assertEqual(errs, [], f"GTK4 CSS parse errors for {th} (rm={rm}): {errs}")

        default_css = overlay_hud._build_hud_css({}, reduced_motion=False).decode("utf-8")
        # Canonical Obsidian fallback tokens & radii (no 18/11/10px sprawl)
        self.assertIn("#38bdf8", default_css)
        self.assertIn("#8b5cf6", default_css)
        self.assertIn("#f5a642", default_css)
        self.assertIn("#f87171", default_css)
        self.assertIn("inset 0 1px 0 rgba(255, 255, 255, 0.08)", default_css)
        self.assertIn(":focus-visible", default_css)
        self.assertIn("cubic-bezier(0.22, 1, 0.36, 1)", default_css)
        self.assertIn("border-radius: 16px;", default_css)
        self.assertIn("border-radius: 12px;", default_css)
        self.assertIn("border-radius: 8px;", default_css)
        self.assertIn("border-radius: 999px;", default_css)
        for bad_radius in ("border-radius: 18px", "border-radius: 11px", "border-radius: 10px", "border-radius: 14px"):
            self.assertNotIn(bad_radius, default_css)
        # Hint alpha raised above 0.74 for WCAG AA+ readability
        hint_m = re.search(r"\.awdive-hint\s*\{([^}]+)\}", default_css)
        self.assertIsNotNone(hint_m)
        assert hint_m is not None
        self.assertNotIn("0.52", hint_m.group(1))
        self.assertIn("0.78", hint_m.group(1))
        # Reduced motion zeroes transition durations
        rm_css = overlay_hud._build_hud_css({}, reduced_motion=True).decode("utf-8")
        self.assertIn("transition: border-color 0ms", rm_css)
        # Zero Apple clichés
        for banned in ("SF Pro", "Spotlight", "macos-"):
            self.assertNotIn(banned, default_css)

    def test_resolve_hud_visual_state_all_six_canonical_states_and_priority(self) -> None:
        self.assertEqual(overlay_hud.resolve_hud_visual_state({"active": False, "phase": "idle"}), "idle")
        self.assertEqual(overlay_hud.resolve_hud_visual_state({"active": False, "phase": "idle"}, listening=True), "listening")
        self.assertEqual(overlay_hud.resolve_hud_visual_state({"active": True, "phase": "seeing"}), "thinking")
        self.assertEqual(overlay_hud.resolve_hud_visual_state({"active": True, "phase": "planning"}), "thinking")
        self.assertEqual(overlay_hud.resolve_hud_visual_state({"active": True, "phase": "acting"}), "acting")
        self.assertEqual(overlay_hud.resolve_hud_visual_state({"active": True, "phase": "streaming"}), "acting")
        self.assertEqual(
            overlay_hud.resolve_hud_visual_state({"active": False, "paused_takeover": True, "phase": "paused_takeover"}),
            "paused",
        )
        # Confirm takes highest priority even over paused/listening/acting
        self.assertEqual(
            overlay_hud.resolve_hud_visual_state({"active": True, "phase": "acting"}, listening=True, confirming=True),
            "confirm",
        )
        self.assertEqual(
            overlay_hud.resolve_hud_visual_state({"active": True, "phase": "awaiting_confirm"}),
            "confirm",
        )

    def test_headless_hud_state_transitions_spinner_cleanup_and_popover_dismiss(self) -> None:
        hud = overlay_hud.AwdiveHudWindow.__new__(overlay_hud.AwdiveHudWindow)
        hud._cfg = dict(cfg_mod.DEFAULT_CONFIG)
        hud._theme = {"kicker_glyph": "◆", "kicker_brand": "AITHEROS", "ui_shell": "aitheros"}
        hud._os_tier = "aitheros"
        hud._context_pins = {}
        hud._ledger_count = 0
        hud._syncing_ui = False
        hud._active = False
        hud._paused = False
        hud._listening = False
        hud._confirming = False
        hud._phase = "idle"
        hud._visual_state = "idle"
        hud._last_engine_state = {"active": False, "paused_takeover": False, "phase": "idle"}
        hud._spinner_id = 0
        hud._spinner_idx = 0
        hud._fade_id = 0
        hud._last_esc_ts = 0.0
        hud._visible_mock = True
        hud._is_global_submap_active = lambda: False

        confirmed: list[bool] = []
        hud._on_confirm = lambda ok: confirmed.append(ok)
        hud._on_stop = lambda: None
        hud._on_clear_annotations = lambda: None

        hud._shell = _FakeWidget()
        hud._brand_lbl = _FakeWidget()
        hud._mode_btn = _FakeWidget()
        hud._tier_btn = _FakeWidget()
        hud._mic_btn = _FakeWidget("🎙 Voice")
        hud._pause_btn = _FakeWidget("⏸ Pause")
        hud._resume_btn = _FakeWidget("▶ Resume")
        hud._stop_btn = _FakeWidget("✕ Close")
        hud._state_badge = _FakeWidget("● Ready")
        hud._status_lbl = _FakeWidget("Ready")
        hud._hint_lbl = _FakeWidget()
        hud._confirm_bar = _FakeWidget()
        hud._confirm_bar.set_visible(False)
        hud._confirm_lbl = _FakeWidget()
        hud._confirm_detail_lbl = _FakeWidget()
        hud._settings_popover = _FakePopover()
        hud.get_visible = lambda: hud._visible_mock  # type: ignore[assignment]
        hud.present = lambda: setattr(hud, "_visible_mock", True)  # type: ignore[assignment]

        removed_sources: list[int] = []
        next_src = {"id": 100}

        def _fake_timeout_add(_ms: int, _cb):
            next_src["id"] += 1
            return next_src["id"]

        def _fake_source_remove(sid: int) -> bool:
            removed_sources.append(sid)
            return True

        with mock.patch.dict(os.environ, {"AWDIVE_REDUCED_MOTION": "0"}, clear=False), \
             mock.patch.object(overlay_hud.GLib, "timeout_add", side_effect=_fake_timeout_add), \
             mock.patch.object(overlay_hud.GLib, "source_remove", side_effect=_fake_source_remove):
            # 1. Idle -> Listening
            hud.set_mic_state(True, 0.5)
            self.assertEqual(hud.visual_state, "listening")
            self.assertIn("state-listening", hud._shell._css)
            self.assertIn("Listening", hud._state_badge.get_text())
            self.assertEqual(hud._stop_btn.get_label(), "■ Stop")

            # 2. Listening -> Thinking (mic stops, engine sees screen)
            hud.set_mic_state(False, 0.0)
            hud.update_engine_state({"active": True, "phase": "seeing", "status_text": "Seeing screen"})
            self.assertEqual(hud.visual_state, "thinking")
            self.assertIn("state-thinking", hud._shell._css)
            self.assertTrue(hud._pause_btn.get_visible())
            self.assertFalse(hud._resume_btn.get_visible())
            self.assertGreater(hud._spinner_id, 0)

            # 3. Thinking -> Acting
            hud.update_engine_state({"active": True, "phase": "acting", "status_text": "Clicking button", "last_latency_ms": 180})
            self.assertEqual(hud.visual_state, "acting")
            self.assertIn("state-acting", hud._shell._css)
            self.assertIn("180ms", hud._status_lbl.get_text())

            # 4. Acting -> Confirm (plain-English card, dismisses settings popover, stops spinner!)
            spinner_before = hud._spinner_id
            hud.set_confirmation({
                "os_control": True,
                "control_id": "net.wifi.set",
                "os_tier": "aitheros",
                "action": {"type": "os_control", "control_id": "net.wifi.set", "params": {"enabled": False}},
                "reason": "OS control 'net.wifi.set' (high risk) requires confirmation in tier 'aitheros'",
            })
            self.assertEqual(hud.visual_state, "confirm")
            self.assertIn("state-confirm", hud._shell._css)
            self.assertTrue(hud._confirm_bar.get_visible())
            self.assertIn("Turn off Wi-Fi", hud._confirm_lbl.get_text())
            self.assertNotIn("net.wifi.set", hud._confirm_lbl.get_text())
            self.assertNotIn("net.wifi.set", hud._confirm_detail_lbl.get_text())
            self.assertIn("AitherOS", hud._confirm_detail_lbl.get_text())
            self.assertEqual(hud._spinner_id, 0)
            self.assertIn(spinner_before, removed_sources)
            self.assertGreaterEqual(hud._settings_popover.popdowns, 1)

            # Single Esc immediately cancels confirmation card
            handled = hud._on_key_pressed(None, Gdk.KEY_Escape, 0, Gdk.ModifierType(0))  # type: ignore[arg-type]
            self.assertTrue(handled)
            self.assertEqual(confirmed, [False])

            # Alt+Return approves confirmation card
            handled_ok = hud._on_key_pressed(None, Gdk.KEY_Return, 0, Gdk.ModifierType.ALT_MASK)  # type: ignore[arg-type]
            self.assertTrue(handled_ok)
            self.assertEqual(confirmed, [False, True])

            # Clear confirmation -> Paused takeover
            hud.set_confirmation(None)
            hud.update_engine_state({"active": False, "paused_takeover": True, "phase": "paused_takeover", "status_text": "Paused for manual takeover"})
            self.assertEqual(hud.visual_state, "paused")
            self.assertIn("state-paused", hud._shell._css)
            self.assertTrue(hud._resume_btn.get_visible())
            self.assertFalse(hud._pause_btn.get_visible())
            self.assertEqual(hud._spinner_id, 0)

            # Return to Idle
            hud.update_engine_state({"active": False, "paused_takeover": False, "phase": "idle", "status_text": "Ready"})
            self.assertEqual(hud.visual_state, "idle")
            self.assertIn("state-idle", hud._shell._css)
            self.assertEqual(hud._stop_btn.get_label(), "✕ Close")
            self.assertEqual(hud._spinner_id, 0)

    def test_overlay_click_through_safety_when_idle_and_label_edge_clamping(self) -> None:
        regions: list[Any] = []
        removed: list[int] = []

        class _Surf:
            def set_input_region(self, r: Any) -> None:
                regions.append(r)

        ov = overlay_hud.AnnotationOverlayWindow.__new__(overlay_hud.AnnotationOverlayWindow)
        ov._active_border = False
        ov._paused_border = False
        ov._visual_phase = "idle"
        ov._shapes = []
        ov._ripples = []
        ov._cursor_aura = None
        ov._tick_id = 42
        ov._theme = {}
        ov._mon_x = 0
        ov._mon_y = 0
        ov._t0 = time.monotonic()
        ov._visible_flag = True
        ov.get_focusable = lambda: False  # type: ignore[assignment]
        ov.get_can_target = lambda: False  # type: ignore[assignment]
        ov.get_visible = lambda: ov._visible_flag  # type: ignore[assignment]
        ov.get_surface = lambda: _Surf()  # type: ignore[assignment]

        # Idle while still visible & ticking is NOT click-through safe yet
        self.assertFalse(ov.is_click_through_safe())

        # Hiding cancels tick timer, applies empty input region, and makes idle state strictly safe
        with mock.patch.object(overlay_hud.GLib, "source_remove", side_effect=lambda sid: removed.append(sid) or True), \
             mock.patch.object(overlay_hud.Gtk.Window, "hide", side_effect=lambda *_a: setattr(ov, "_visible_flag", False)):
            ov.hide()

        self.assertEqual(ov._tick_id, 0)
        self.assertEqual(removed, [42])
        self.assertEqual(len(regions), 1)
        self.assertTrue(regions[0].is_empty())
        self.assertTrue(ov.is_click_through_safe())

        # _draw_label_pill clamps right/bottom edges cleanly without error
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 320, 200)
        cr = cairo.Context(surf)
        ov._draw_label_pill(cr, 318.0, 198.0, "Right edge annotation label", (0.22, 0.74, 0.97), canvas_w=320, canvas_h=200)
        ov._draw_label_pill(cr, 2.0, 4.0, "Top-left edge label", (0.22, 0.74, 0.97), canvas_w=320, canvas_h=200)


class TestForgivingEverydayGrammarAndOSControl(unittest.TestCase):
    def test_everyday_natural_phrases_match_cleanly(self) -> None:
        # 1. Friendly app opening ("open files", "open terminal", "open browser", "open wifi settings")
        with mock.patch.object(instant_grammar.shutil, "which", side_effect=lambda cmd: f"/usr/bin/{cmd}" if cmd in ("thunar", "foot", "awnix-browser", "awnix-settings") else None):
            m_files = instant_grammar.match_instant_command("open files")
            self.assertIsNotNone(m_files)
            assert m_files is not None
            self.assertEqual(m_files.actions, [{"type": "open_app", "command": "thunar"}])

            m_files_polite = instant_grammar.match_instant_command("Hey Aither, open my files please")
            self.assertIsNotNone(m_files_polite)
            assert m_files_polite is not None
            self.assertEqual(m_files_polite.actions, [{"type": "open_app", "command": "thunar"}])

            m_term = instant_grammar.match_instant_command("open terminal")
            self.assertIsNotNone(m_term)
            assert m_term is not None
            self.assertEqual(m_term.actions, [{"type": "open_app", "command": "foot"}])

            m_browser = instant_grammar.match_instant_command("open browser")
            self.assertIsNotNone(m_browser)
            assert m_browser is not None
            self.assertEqual(m_browser.actions, [{"type": "open_app", "command": "awnix-browser"}])

            m_wifi_cfg = instant_grammar.match_instant_command("open wifi settings")
            self.assertIsNotNone(m_wifi_cfg)
            assert m_wifi_cfg is not None
            self.assertEqual(m_wifi_cfg.actions[0]["control_id"], "control_center.show")
            self.assertEqual(m_wifi_cfg.actions[0]["params"], {"tab": "wifi"})

        # Fallback when no GUI file manager binary is on PATH -> xdg-open ~
        with mock.patch.object(instant_grammar.shutil, "which", return_value=None):
            m_fb = instant_grammar.match_instant_command("open files")
            self.assertIsNotNone(m_fb)
            assert m_fb is not None
            self.assertEqual(m_fb.actions, [{"type": "open_app", "command": "xdg-open ~"}])

        # 2. Everyday OS / agent / workspace / audio / brightness phrases
        os_cases = [
            ("dim the screen", "display.brightness.step", {"delta": -15}),
            ("make the screen dimmer", "display.brightness.step", {"delta": -15}),
            ("make it brighter", "display.brightness.step", {"delta": 15}),
            ("turn down the brightness", "display.brightness.step", {"delta": -15}),
            ("turn up the brightness", "display.brightness.step", {"delta": 15}),
            ("too bright", "display.brightness.step", {"delta": -15}),
            ("pause", "agent.pause", {}),
            ("pause awdive", "agent.pause", {}),
            ("hold on", "agent.pause", {}),
            ("resume", "agent.resume", {}),
            ("unpause", "agent.resume", {}),
            ("stop awdive", "agent.stop", {}),
            ("switch workspace", "workspace.switch", {"delta": 1}),
            ("next workspace", "workspace.switch", {"delta": 1}),
            ("previous workspace", "workspace.switch", {"delta": -1}),
            ("switch to workspace 2", "workspace.switch", {"workspace": 2}),
            ("go to workspace three", "workspace.switch", {"workspace": 3}),
            ("second workspace", "workspace.switch", {"workspace": 2}),
            ("mute", "audio.volume.mute", {"muted": True}),
            ("mute it", "audio.volume.mute", {"muted": True}),
            ("unmute", "audio.volume.mute", {"muted": False}),
            ("toggle mute", "audio.volume.mute", {"toggle": True}),
            ("turn down the volume", "audio.volume.step", {"delta": -10}),
            ("turn up the volume", "audio.volume.step", {"delta": 10}),
            ("a little quieter", "audio.volume.step", {"delta": -10}),
            ("mic off", "audio.mic.mute", {"muted": True}),
            ("mic on", "audio.mic.mute", {"muted": False}),
            ("stop talking", "audio.tts.stop", {}),
        ]
        for phrase, exp_cid, exp_params in os_cases:
            with self.subTest(phrase=phrase):
                m = instant_grammar.match_instant_command(phrase)
                self.assertIsNotNone(m, f"Expected instant match for {phrase!r}")
                assert m is not None
                self.assertEqual(m.actions[0]["type"], "os_control")
                self.assertEqual(m.actions[0]["control_id"], exp_cid)
                self.assertEqual(m.actions[0]["params"], exp_params)

        # 3. Undo that / Redo that
        m_undo = instant_grammar.match_instant_command("undo that")
        self.assertIsNotNone(m_undo)
        assert m_undo is not None
        self.assertEqual(m_undo.actions, [{"type": "key", "keys": "Ctrl+z"}])

        m_redo = instant_grammar.match_instant_command("redo that")
        self.assertIsNotNone(m_redo)
        assert m_redo is not None
        self.assertEqual(m_redo.actions, [{"type": "key", "keys": "Ctrl+Shift+z"}])

        # 4. Multi-clause / tasky prompts remain None
        for tasky in (
            "open files and delete old backups",
            "dim the screen because it hurts my eyes",
            "switch workspace then open terminal",
            "pause and explain what happened",
        ):
            self.assertIsNone(instant_grammar.match_instant_command(tasky), f"Must not match tasky: {tasky!r}")

    def test_os_control_plain_english_summaries_and_workspace_switch_readback(self) -> None:
        # Plain-English descriptions and confirmation replies never leak dotted control IDs
        self.assertEqual(os_control.describe_os_control("net.wifi.set", {"enabled": False}), "Turn off Wi-Fi")
        self.assertEqual(os_control.describe_os_control("power.reboot", {}), "Restart this computer")
        self.assertEqual(os_control.describe_os_control("workspace.switch", {"workspace": 3}), "Switch to workspace 3")

        res_conf = os_control.execute_os_control("net.wifi.set", {"enabled": False}, os_tier="aitheros", confirmations_enabled=True)
        self.assertTrue(res_conf["needs_confirmation"])
        self.assertEqual(res_conf["action_summary"], "Turn off Wi-Fi")
        self.assertNotIn("net.wifi.set", res_conf["spoken_reply"])
        self.assertIn("turn off Wi-Fi", res_conf["spoken_reply"])

        res_deny = os_control.execute_os_control("service.stop", {"service": "awdive"}, os_tier="hearth", confirmations_enabled=False)
        self.assertEqual(res_deny["decision"], "deny")
        self.assertIn("HomeOS", res_deny["spoken_reply"])
        self.assertNotIn("service.stop", res_deny["spoken_reply"])

        # Workspace switch transport reads back workspace ID and builds undo_action
        def _fake_cmd(argv: list[str], timeout_s: float = 1.5):
            if argv == ["hyprctl", "-j", "activeworkspace"]:
                return (True, json.dumps({"id": state["ws"]}), "")
            if argv == ["hyprctl", "dispatch", "workspace", "3"]:
                state["ws"] = 3
                return (True, "ok", "")
            return (False, "", "unexpected")

        state = {"ws": 1}
        with mock.patch.object(os_control, "_run_cmd", side_effect=_fake_cmd):
            res_ws = os_control.execute_os_control("workspace.switch", {"workspace": 3}, os_tier="aitheros")
        self.assertTrue(res_ws["ok"])
        self.assertTrue(res_ws["read_back_match"])
        self.assertEqual(res_ws["verified_state"]["workspace"], 3)
        self.assertIn("workspace 3", res_ws["spoken_reply"])

    def test_format_confirmation_card_plain_english_for_engine_actions(self) -> None:
        title_q, detail_q = overlay_hud.format_confirmation_card(
            {"action": {"type": "key", "keys": "Ctrl+q"}, "reason": "Close/quit key combo requires confirmation (ctrl+q)"}
        )
        self.assertIn("Close current window", title_q)
        self.assertIn("unsaved work", detail_q)

        title_del, _detail_del = overlay_hud.format_confirmation_card(
            {"action": {"type": "click", "label": "Delete repository"}, "reason": "Destructive action"}
        )
        self.assertIn("Delete repository", title_del)


class TestVoiceGracefulErrorsAndDaemonSync(unittest.TestCase):
    def test_voice_io_missing_pw_record_and_stt_offline_emit_clear_guidance(self) -> None:
        vio = voice_io.VoiceIO("http://127.0.0.1:1/stt", "http://127.0.0.1:1/tts")

        # 1. Missing pw-record emits plain-English guidance via on_error + last_error
        errs: list[str] = []
        done = threading.Event()
        with mock.patch.object(voice_io.shutil, "which", return_value=None):
            ok = vio.start_listening(
                on_level=lambda _l: None,
                on_transcript=lambda _t: None,
                on_done=done.set,
                on_error=errs.append,
            )
        self.assertFalse(ok)
        self.assertTrue(done.is_set())
        self.assertEqual(len(errs), 1)
        self.assertIn("Microphone unavailable", errs[0])
        self.assertEqual(vio.last_error, errs[0])

        # 2. Captured speech + offline STT emits actionable offline guidance instead of silent drop
        class _Stream:
            def __init__(self, chunks: list[bytes]) -> None:
                self._chunks = list(chunks)

            def read(self, _n: int = -1) -> bytes:
                return self._chunks.pop(0) if self._chunks else b""

            def close(self) -> None:
                pass

        class _Proc:
            def __init__(self, chunks: list[bytes]) -> None:
                self.stdout = _Stream(chunks)
                self._rc = 0

            def poll(self):
                return self._rc

            def terminate(self) -> None:
                self._rc = -15

            def wait(self, timeout=None) -> int:
                return self._rc

        speech = _make_pcm(6000, 0.1)
        silence = _make_pcm(0, 0.1)
        fake_proc = _Proc([speech] * 5 + [silence] * 5)
        errs2: list[str] = []
        done2 = threading.Event()

        with mock.patch.object(voice_io.shutil, "which", return_value="/usr/bin/pw-record"), \
             mock.patch.object(voice_io.subprocess, "Popen", return_value=fake_proc), \
             mock.patch.object(vio, "transcribe_wav", side_effect=ConnectionRefusedError("offline")):
            ok2 = vio.start_listening(
                on_level=lambda _l: None,
                on_transcript=lambda _t: None,
                on_done=done2.set,
                on_error=errs2.append,
                auto_stop_silence_s=0.35,
            )
            self.assertTrue(ok2)
            self.assertTrue(done2.wait(timeout=4.0))
        self.assertEqual(len(errs2), 1)
        self.assertIn("Voice transcription offline", errs2[0])

    def test_daemon_syncs_mic_error_stop_clears_confirm_and_undo_fallback(self) -> None:
        from tests.test_hud_click_audit import _make_headless_daemon

        with tempfile.TemporaryDirectory() as td:
            d = _make_headless_daemon(Path(td))
            d._mic_error_msg = ""
            d._pending_os_confirm = None

            # 1. Mic error guidance survives immediately following on_done()
            d._mic_session_gen = 5
            d._on_voice_error("Microphone unavailable — check audio input", gen=5)
            d._set_mic_ui(False, 0.0, gen=5)
            self.assertIn("Microphone unavailable", d.hud._status_lbl.get_text())

            # 2. HTTP/IPC os_control needing confirmation populates HUD confirm card, and _handle_stop clears it
            r_conf = d.dispatch_command({"action": "os_control", "control_id": "net.wifi.set", "params": {"enabled": False}, "os_tier": "aitheros"})
            self.assertTrue(r_conf["needs_confirmation"])
            self.assertIsNotNone(d._pending_os_confirm)
            self.assertTrue(isinstance(d.hud.confirmations[-1], dict))
            self.assertEqual(d.hud.confirmations[-1]["summary"], "Turn off Wi-Fi")

            # _handle_stop clears pending confirmation card (never stuck!)
            with mock.patch.object(daemon_mod, "reset_takeover_submap", return_value=True):
                d._handle_stop()
            self.assertIsNone(d._pending_os_confirm)
            self.assertIsNone(d.hud.confirmations[-1])

            # 3. Typed "pause" in _handle_submit pauses cleanly instead of launching a VLM task
            d.engine.pause_for_takeover = mock.MagicMock()
            with mock.patch.object(daemon_mod, "reset_takeover_submap", return_value=True):
                d._handle_submit("pause")
            d.engine.pause_for_takeover.assert_called_once()
            d.engine.start_task.assert_not_called()

            # 4. Voice "undo that" when no OS setting exists falls back cleanly to app Ctrl+Z
            executed_acts: list[dict] = []
            d.engine._exec_action = lambda act, _frame: (executed_acts.append(act), ("ok", False))[1]
            with mock.patch.object(os_control, "execute_os_control", return_value={"ok": False, "applied": False, "error": "nothing to undo", "control_id": "os.undo"}):
                d._on_voice_transcript("undo that", gen=d._mic_session_gen)
            self.assertEqual(executed_acts, [{"type": "key", "keys": "Ctrl+z"}])

    def test_strict_aither_spelling_in_user_facing_code(self) -> None:
        owned_files = [
            REPO_ROOT / "awdive" / "overlay_hud.py",
            REPO_ROOT / "awdive" / "os_control.py",
            REPO_ROOT / "awdive" / "daemon.py",
        ]
        for path in owned_files:
            content = path.read_text(encoding="utf-8")
            self.assertIsNone(
                re.search(r"aether", content, re.I),
                f"Unexpected 'Aether' spelling found in {path.name}",
            )


if __name__ == "__main__":
    unittest.main()
