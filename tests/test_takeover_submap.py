"""Unit tests for awdive v1.1 Global Esc×2 Takeover Submap + Privacy Shield / Window Scope controls."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import sys
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

LIB_DIR = (Path.home() / ".local" / "lib").resolve()


def _ensure_live_pkg() -> None:
    """Force ~/.local/lib ahead of scratch repo and purge stale cached awdive modules."""
    lib_str = str(LIB_DIR)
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
from awdive import wayland_input as wi_mod


class _DummyLabel:
    def __init__(self) -> None:
        self.text = ""

    def set_text(self, text: str) -> None:
        self.text = text


class _DummyHud:
    def __init__(self) -> None:
        self._status_lbl = _DummyLabel()
        self.visible = True
        self.notices: List[str] = []
        self.hide_count = 0
        self.present_count = 0
        self.applied_cfgs: List[Dict[str, Any]] = []
        self.engine_states: List[Dict[str, Any]] = []
        self.mic_states: List[tuple] = []

    def get_visible(self) -> bool:
        return self.visible

    def hide(self) -> None:
        self.visible = False
        self.hide_count += 1

    def present(self) -> None:
        self.visible = True
        self.present_count += 1

    def show_notice(self, text: str) -> None:
        self._status_lbl.set_text(text)
        self.notices.append(text)
        self.visible = True

    def apply_theme(self, _theme: Dict[str, Any], cfg: Dict[str, Any]) -> None:
        self.applied_cfgs.append(dict(cfg))

    def update_engine_state(self, st: Dict[str, Any]) -> None:
        self.engine_states.append(dict(st))

    def set_mic_state(self, listening: bool, level: float = 0.0) -> None:
        self.mic_states.append((listening, level))


class _DummyOverlay:
    def __init__(self) -> None:
        self.annotations_history: List[List[Dict[str, Any]]] = []
        self.driving_states: List[tuple] = []
        self.themes: List[Dict[str, Any]] = []

    def set_annotations(self, shapes: List[Dict[str, Any]]) -> None:
        self.annotations_history.append(list(shapes))

    def set_driving_state(self, active: bool, paused: bool = False) -> None:
        self.driving_states.append((active, paused))

    def set_theme(self, theme: Dict[str, Any]) -> None:
        self.themes.append(dict(theme))


class _DummyStreamModern:
    def __init__(self) -> None:
        self.privacy_calls: List[bool] = []
        self.scope_calls: List[Optional[str]] = []

    def set_privacy_mask(self, enabled: bool) -> None:
        self.privacy_calls.append(bool(enabled))

    def set_scope(self, window_class_or_none: Optional[str]) -> None:
        self.scope_calls.append(window_class_or_none)

    def stats(self) -> Dict[str, Any]:
        return {"running": False, "capture_backend": "grim"}


class _DummyStreamLegacy:
    """Simulates pre-v1.1 LiveScreenStream without set_privacy_mask / set_scope."""

    def stats(self) -> Dict[str, Any]:
        return {"running": False}


class _DummyEngine:
    def __init__(self, stream: Any = None, active: bool = False, mode: str = "drive", phase: str = "idle") -> None:
        self.stream = stream if stream is not None else _DummyStreamModern()
        self.active = active
        self.mode = mode
        self.phase = phase
        self.stop_calls: List[str] = []
        self.config_updates: List[Dict[str, Any]] = []
        self.partial_transcripts: List[str] = []
        self.stop_raises = False

    def get_status(self) -> Dict[str, Any]:
        return {
            "active": self.active,
            "mode": self.mode,
            "phase": self.phase,
            "paused_takeover": self.phase == "paused_takeover",
            "vision_url": "http://127.0.0.1:10000/v1/chat/completions",
            "vision_model": "test-vlm",
            "stream": self.stream.stats(),
        }

    def stop(self, reason: str = "Stopped") -> None:
        self.stop_calls.append(reason)
        if self.stop_raises:
            raise RuntimeError("simulated stop failure")
        self.active = False
        self.phase = "idle"

    def update_config(self, updates: Dict[str, Any]) -> None:
        self.config_updates.append(dict(updates))
        if "mode" in updates:
            self.mode = str(updates["mode"])

    def accept_partial_transcript(self, text: str) -> None:
        self.partial_transcripts.append(text)


class _DummyVoiceLegacy:
    def __init__(self) -> None:
        self.is_listening = False
        self.listen_calls: List[Dict[str, Any]] = []
        self.stop_listening_count = 0
        self.stop_speaking_count = 0

    def start_listening(self, *, on_level, on_transcript, on_done) -> bool:
        self.is_listening = True
        self.listen_calls.append({"on_level": on_level, "on_transcript": on_transcript, "on_done": on_done})
        return True

    def stop_listening(self) -> None:
        self.is_listening = False
        self.stop_listening_count += 1

    def stop_speaking(self) -> None:
        self.stop_speaking_count += 1


class _DummyVoiceDuplex(_DummyVoiceLegacy):
    def __init__(self) -> None:
        super().__init__()
        self.barge_watch_stopped = 0

    def start_listening(
        self,
        *,
        on_level,
        on_transcript,
        on_done,
        on_partial_transcript=None,
        on_barge_in=None,
    ) -> bool:
        self.is_listening = True
        self.listen_calls.append({
            "on_level": on_level,
            "on_transcript": on_transcript,
            "on_done": on_done,
            "on_partial_transcript": on_partial_transcript,
            "on_barge_in": on_barge_in,
        })
        return True

    def stop_barge_in_watch(self) -> None:
        self.barge_watch_stopped += 1


def _make_test_daemon(
    *,
    stream: Any = None,
    voice: Any = None,
    active: bool = False,
    mode: str = "drive",
    phase: str = "idle",
) -> daemon_mod.AwdiveDaemon:
    """Construct an AwdiveDaemon with mocked engine/voice/HUD/overlay and zero disk/hyprctl side-effects."""
    d = daemon_mod.AwdiveDaemon.__new__(daemon_mod.AwdiveDaemon)
    d.cfg = {
        "mode": mode,
        "privacy_mask": True,
        "scope_window": "",
        "voice_feedback": True,
    }
    d.theme = {"preset": "aitheros", "brand_name": "AitherOS", "accent": "#00e5ff"}
    d._theme_mtime = 0.0
    d._started_at = 1000.0
    d._submap_lock = threading.Lock()
    d._submap_active = False
    d._last_esc_ts = 0.0
    d._esc_window_s = daemon_mod.ESC_DOUBLE_TAP_WINDOW_S
    d._ui_ready = False
    d.voice = voice if voice is not None else _DummyVoiceDuplex()
    d.engine = _DummyEngine(stream=stream, active=active, mode=mode, phase=phase)
    d.overlay = _DummyOverlay()
    d.hud = _DummyHud()
    d._http_server = None
    d._sock_server = None
    d._stop = threading.Event()
    d._apply_stream_controls()
    return d


class TestTakeoverSubmapAndEscTap(unittest.TestCase):
    def test_double_esc_within_550ms_aborts_and_resets_submap(self) -> None:
        d = _make_test_daemon(active=True, mode="drive", phase="acting")
        with mock.patch.object(daemon_mod, "enter_takeover_submap", return_value=True) as m_enter, \
             mock.patch.object(daemon_mod, "reset_takeover_submap", return_value=True) as m_reset:
            # Enter drive submap on active drive state
            d._on_engine_state(d.engine.get_status())
            self.assertTrue(d.submap_active)
            m_enter.assert_called_once()

            # First Escape tap at t=10.00 -> notice only, NOT aborted
            r1 = d.handle_esc_tap(now=10.00)
            self.assertTrue(r1["ok"])
            self.assertFalse(r1["aborted"])
            self.assertTrue(r1["armed"])
            self.assertEqual(r1["notice"], "Press Esc again to abort")
            self.assertEqual(d.hud.notices[-1], "Press Esc again to abort")
            self.assertEqual(d.engine.stop_calls, [])
            self.assertTrue(d.submap_active)
            self.assertEqual(m_reset.call_count, 0)

            # Second Escape tap 300ms later (<= 550ms) -> abort + reset + clear + hide
            r2 = d.handle_esc_tap(now=10.30)
            self.assertTrue(r2["ok"])
            self.assertTrue(r2["aborted"])
            self.assertTrue(r2["submap_reset"])
            self.assertFalse(d.submap_active)
            self.assertEqual(len(d.engine.stop_calls), 1)
            self.assertGreaterEqual(m_reset.call_count, 1)
            self.assertEqual(d.overlay.annotations_history[-1], [])
            self.assertFalse(d.hud.visible)
            self.assertEqual(d.hud.hide_count, 1)

    def test_esc_boundary_550ms_and_expiry_after_550ms(self) -> None:
        d = _make_test_daemon(active=True, mode="drive", phase="seeing")
        with mock.patch.object(daemon_mod, "reset_takeover_submap", return_value=True) as m_reset:
            # Tap 1 at t=1.00
            r1 = d.handle_esc_tap(now=1.00)
            self.assertFalse(r1["aborted"])
            # Tap 2 at t=1.60 (600ms > 550ms) -> expired, re-arms as fresh tap 1
            r2 = d.handle_esc_tap(now=1.60)
            self.assertFalse(r2["aborted"])
            self.assertTrue(r2["armed"])
            self.assertEqual(d.engine.stop_calls, [])
            self.assertEqual(m_reset.call_count, 0)

            # Tap 3 at t=2.15 (exact 550ms boundary from t=1.60) -> aborts!
            r3 = d.handle_esc_tap(now=2.15)
            self.assertTrue(r3["aborted"])
            self.assertEqual(len(d.engine.stop_calls), 1)
            self.assertGreaterEqual(m_reset.call_count, 1)

    def test_esc_tap_when_idle_always_resets_stale_submap(self) -> None:
        d = _make_test_daemon(active=False, mode="drive", phase="idle")
        d._submap_active = True  # Simulate stale submap
        with mock.patch.object(daemon_mod, "reset_takeover_submap", return_value=True) as m_reset:
            r = d.handle_esc_tap(now=5.0)
            self.assertTrue(r["ok"])
            self.assertFalse(r["aborted"])
            self.assertTrue(r["submap_reset"])
            self.assertFalse(d.submap_active)
            m_reset.assert_called_once()
            self.assertEqual(d.engine.stop_calls, [])

    def test_submap_only_active_in_drive_mode_and_resets_on_all_exit_phases(self) -> None:
        d = _make_test_daemon(active=True, mode="guide", phase="seeing")
        with mock.patch.object(daemon_mod, "enter_takeover_submap", return_value=True) as m_enter, \
             mock.patch.object(daemon_mod, "reset_takeover_submap", return_value=True) as m_reset:
            # Guide mode must NOT enter awdive_active submap
            d._on_engine_state({"active": True, "mode": "guide", "phase": "seeing"})
            self.assertFalse(d.submap_active)
            m_enter.assert_not_called()

            # Drive mode active -> enters submap
            d._on_engine_state({"active": True, "mode": "drive", "phase": "acting"})
            self.assertTrue(d.submap_active)
            self.assertEqual(m_enter.call_count, 1)

            # Transitions to done, paused_takeover, error, idle all reset submap
            for exit_st in (
                {"active": False, "mode": "drive", "phase": "done"},
                {"active": False, "mode": "drive", "phase": "paused_takeover", "paused_takeover": True},
                {"active": False, "mode": "drive", "phase": "error"},
                {"active": False, "mode": "drive", "phase": "idle"},
            ):
                d._submap_active = True
                m_reset.reset_mock()
                d._on_engine_state(exit_st)
                self.assertFalse(d.submap_active, f"submap stayed active on {exit_st}")
                m_reset.assert_called_once()

    def test_handle_stop_resets_submap_even_if_engine_stop_raises(self) -> None:
        d = _make_test_daemon(active=True, mode="drive", phase="acting")
        d._submap_active = True
        d.engine.stop_raises = True
        with mock.patch.object(daemon_mod, "reset_takeover_submap", return_value=True) as m_reset:
            with self.assertRaises(RuntimeError):
                d._handle_stop()
            self.assertFalse(d.submap_active)
            m_reset.assert_called_once()

    def test_wayland_input_submap_helpers_invoke_hyprctl(self) -> None:
        with mock.patch.object(wi_mod, "hyprctl", return_value="ok") as m_hc:
            self.assertTrue(wi_mod.enter_takeover_submap())
            m_hc.assert_called_with("dispatch", "submap", "awdive_active")
            self.assertTrue(wi_mod.reset_takeover_submap())
            m_hc.assert_called_with("dispatch", "submap", "reset")


class TestPrivacyAndScopeControls(unittest.TestCase):
    def test_privacy_and_scope_ipc_and_stream_duck_typing(self) -> None:
        stream = _DummyStreamModern()
        d = _make_test_daemon(stream=stream)
        # Initial apply pushed defaults: privacy_mask=True, scope=None
        self.assertEqual(stream.privacy_calls, [True])
        self.assertEqual(stream.scope_calls, [None])

        with mock.patch.object(daemon_mod, "save_config", side_effect=lambda c: dict(c)), \
             mock.patch.object(daemon_mod, "load_os_theme", return_value=d.theme), \
             mock.patch.object(daemon_mod, "get_active_window_info", return_value={"class": "chromium", "title": "Docs"}):
            # Disable privacy mask
            r1 = d.dispatch_command({"action": "privacy", "enabled": False})
            self.assertTrue(r1["ok"])
            self.assertFalse(r1["privacy_mask"])
            self.assertEqual(stream.privacy_calls[-1], False)

            # Toggle privacy mask back on
            r2 = d.dispatch_command({"action": "privacy", "toggle": True})
            self.assertTrue(r2["ok"])
            self.assertTrue(r2["privacy_mask"])
            self.assertEqual(stream.privacy_calls[-1], True)

            # Scope to explicit window
            r3 = d.dispatch_command({"action": "scope", "window": "firefox"})
            self.assertTrue(r3["ok"])
            self.assertEqual(r3["scope_window"], "firefox")
            self.assertEqual(stream.scope_calls[-1], "firefox")

            # Scope to active window via Hyprland activewindow
            r4 = d.dispatch_command({"action": "scope", "active": True})
            self.assertTrue(r4["ok"])
            self.assertEqual(r4["scope_window"], "chromium")
            self.assertEqual(stream.scope_calls[-1], "chromium")

            # Clear scope
            r5 = d.dispatch_command({"action": "scope", "clear": True})
            self.assertTrue(r5["ok"])
            self.assertEqual(r5["scope_window"], "")
            self.assertIsNone(stream.scope_calls[-1])

    def test_legacy_stream_and_voice_duck_typing_never_crashes(self) -> None:
        d_legacy = _make_test_daemon(stream=_DummyStreamLegacy(), voice=_DummyVoiceLegacy())
        with mock.patch.object(daemon_mod, "save_config", side_effect=lambda c: dict(c)), \
             mock.patch.object(daemon_mod, "load_os_theme", return_value=d_legacy.theme):
            r = d_legacy.dispatch_command({"action": "privacy", "enabled": False})
            self.assertTrue(r["ok"])
            r2 = d_legacy.dispatch_command({"action": "scope", "window": "foot"})
            self.assertTrue(r2["ok"])

        # Legacy voice start_listening should NOT receive unsupported kwargs
        d_legacy._handle_mic_toggle()
        self.assertEqual(len(d_legacy.voice.listen_calls), 1)
        self.assertNotIn("on_partial_transcript", d_legacy.voice.listen_calls[0])
        self.assertNotIn("on_barge_in", d_legacy.voice.listen_calls[0])

        # Modern duplex voice SHOULD receive on_partial_transcript & on_barge_in
        d_duplex = _make_test_daemon(stream=_DummyStreamModern(), voice=_DummyVoiceDuplex())
        d_duplex._handle_mic_toggle()
        self.assertEqual(len(d_duplex.voice.listen_calls), 1)
        call = d_duplex.voice.listen_calls[0]
        self.assertIsNotNone(call["on_partial_transcript"])
        self.assertIsNotNone(call["on_barge_in"])

        # Partial transcript forwards to engine.accept_partial_transcript
        call["on_partial_transcript"]("open settings please")
        self.assertEqual(d_duplex.engine.partial_transcripts, ["open settings please"])
        self.assertIn("open settings please", d_duplex.hud._status_lbl.text)

        # Barge-in stops TTS immediately
        call["on_barge_in"]()
        self.assertEqual(d_duplex.voice.stop_speaking_count, 1)

    def test_http_privacy_scope_and_esc_tap_endpoints(self) -> None:
        stream = _DummyStreamModern()
        d = _make_test_daemon(stream=stream, active=True, mode="drive", phase="acting")

        with mock.patch.object(daemon_mod, "HTTP_HOST", "127.0.0.1"), \
             mock.patch.object(daemon_mod, "HTTP_PORT", 0), \
             mock.patch.object(daemon_mod, "save_config", side_effect=lambda c: dict(c)), \
             mock.patch.object(daemon_mod, "load_os_theme", return_value=d.theme), \
             mock.patch.object(daemon_mod, "reset_takeover_submap", return_value=True):
            d._start_http_server()
            assert d._http_server is not None
            port = d._http_server.server_address[1]
            try:
                def _post(path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}{path}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=3.0) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                def _get(path: str) -> Dict[str, Any]:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=3.0) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                h = _get("/health")
                self.assertTrue(h["ok"])
                self.assertTrue(h["privacy_mask"])
                self.assertEqual(h["scope_window"], "")

                p_off = _post("/privacy", {"enabled": False})
                self.assertTrue(p_off["ok"])
                self.assertFalse(p_off["privacy_mask"])
                self.assertFalse(_get("/privacy")["privacy_mask"])

                sc = _post("/scope", {"window": "foot"})
                self.assertTrue(sc["ok"])
                self.assertEqual(sc["scope_window"], "foot")
                self.assertEqual(_get("/scope")["scope_window"], "foot")

                # Double Esc via POST /esc-tap
                t1 = _post("/esc-tap", {})
                self.assertTrue(t1["ok"])
                self.assertFalse(t1["aborted"])
                t2 = _post("/esc-tap", {})
                self.assertTrue(t2["ok"])
                self.assertTrue(t2["aborted"])
                self.assertTrue(t2["submap_reset"])
            finally:
                d._http_server.shutdown()
                d._http_server.server_close()


class TestHyprlandConfAndCliVerbs(unittest.TestCase):
    def test_hyprland_conf_has_awdive_active_submap(self) -> None:
        conf_path = Path.home() / ".config/hypr/conf.d/75-awdive.conf"
        if not conf_path.is_file():
            conf_path = Path(__file__).resolve().parents[1] / "hyprland/75-awdive.conf"
        text = conf_path.read_text(encoding="utf-8")
        self.assertIn("submap = awdive_active", text)
        self.assertIn("Escape", text)
        self.assertIn("awdive esc-tap", text)
        self.assertIn("awdive stop", text)
        self.assertIn("submap = reset", text)
        self.assertLess(text.index("submap = awdive_active"), text.rindex("submap = reset"))

    def test_cli_esc_tap_failsafe_resets_submap_when_daemon_offline(self) -> None:
        _ensure_live_pkg()
        cli_path = Path.home() / ".local/bin/awdive"
        if not cli_path.is_file():
            cli_path = Path(__file__).resolve().parents[1] / "bin/awdive"
        loader = importlib.machinery.SourceFileLoader("awdive_cli", str(cli_path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        cli_mod = importlib.util.module_from_spec(spec)
        loader.exec_module(cli_mod)

        with mock.patch.object(cli_mod, "_send_ipc", side_effect=ConnectionRefusedError("offline")), \
             mock.patch.object(cli_mod, "reset_takeover_submap", return_value=True) as m_reset:
            rc = cli_mod.main(["esc-tap"])
            self.assertEqual(rc, 0)
            m_reset.assert_called_once()

    def test_cli_privacy_and_scope_verbs_dispatch_payloads(self) -> None:
        _ensure_live_pkg()
        cli_path = Path.home() / ".local/bin/awdive"
        if not cli_path.is_file():
            cli_path = Path(__file__).resolve().parents[1] / "bin/awdive"
        loader = importlib.machinery.SourceFileLoader("awdive_cli2", str(cli_path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        cli_mod = importlib.util.module_from_spec(spec)
        loader.exec_module(cli_mod)

        with mock.patch.object(cli_mod, "_ensure_daemon_or_send", return_value={"ok": True}) as m_send:
            self.assertEqual(cli_mod.main(["privacy", "off"]), 0)
            m_send.assert_called_with({"action": "privacy", "enabled": False})

            self.assertEqual(cli_mod.main(["privacy", "on"]), 0)
            m_send.assert_called_with({"action": "privacy", "enabled": True})

            self.assertEqual(cli_mod.main(["scope", "active"]), 0)
            m_send.assert_called_with({"action": "scope", "active": True})

            self.assertEqual(cli_mod.main(["scope", "clear"]), 0)
            m_send.assert_called_with({"action": "scope", "window": ""})

            self.assertEqual(cli_mod.main(["scope", "chromium"]), 0)
            m_send.assert_called_with({"action": "scope", "window": "chromium"})


if __name__ == "__main__":
    unittest.main()
