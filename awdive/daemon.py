"""Pre-warmed awdive daemon: GTK4 HUD + Click-Through Overlay + Unix Socket + HTTP API (:9452)."""
from __future__ import annotations

import atexit
import inspect
import json
import os
import signal
import socket
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import __version__
from . import overlay_hud as _overlay_hud
from .overlay_hud import AnnotationOverlayWindow, AwdiveHudWindow
from gi.repository import GLib, Gtk

from .agent_engine import AwdiveEngine, probe_vision_backend
from .config import (
    AWDIVE_CFG_PATH,
    DARKGLASS_LIVE_PATH,
    DESKTOP_CFG_PATH,
    HTTP_HOST,
    HTTP_PORT,
    PID_PATH,
    SOCK_PATH,
    load_config,
    load_os_theme,
    save_config,
)
from .omnivision_neurons import OmniVisionNeuronBridge
from .sandbox_dive import SandboxManager
from .voice_io import VoiceIO
from .wayland_input import (
    enter_takeover_submap,
    get_active_window_info,
    reset_takeover_submap,
)

ESC_DOUBLE_TAP_WINDOW_S = 0.55


def _parse_bool(val: Any, default: bool = True) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("true", "1", "yes", "on", "enable", "enabled"):
            return True
        if s in ("false", "0", "no", "off", "disable", "disabled"):
            return False
    return default


class AwdiveDaemon:
    """Owns the GTK4 main loop, HUD/Overlay windows, multimodal engine, voice I/O, and IPC."""

    def __init__(self) -> None:
        self.cfg = self._load_full_config()
        self.theme = load_os_theme(self.cfg)
        self._theme_mtime = self._current_theme_mtime()
        self._started_at = time.time()

        self._submap_lock = threading.Lock()
        self._submap_active = False
        self._last_esc_ts = 0.0
        self._esc_window_s = ESC_DOUBLE_TAP_WINDOW_S
        self._ui_ready = False

        self.voice = VoiceIO(
            stt_url=str(self.cfg.get("stt_url")),
            tts_url=str(self.cfg.get("tts_url")),
        )
        self.engine = AwdiveEngine(
            cfg=self.cfg,
            on_state=lambda st: GLib.idle_add(self._on_engine_state, st),
            on_annotations=lambda sh: GLib.idle_add(self._on_annotations, sh),
            on_ripple=lambda x, y, lbl: GLib.idle_add(self._on_ripple, x, y, lbl),
            on_cursor=lambda x, y, vis: GLib.idle_add(self._on_cursor, x, y, vis),
            on_confirm=lambda info: GLib.idle_add(self._on_confirm, info),
            on_speak=lambda txt: self.voice.speak(txt, enabled=bool(self.cfg.get("voice_feedback", True))),
        )
        self._apply_stream_controls()
        self.sandbox = SandboxManager()
        self._sandbox_auto_owned = False
        self.bridge = OmniVisionNeuronBridge()
        self._last_bridge_sig: Optional[Tuple[str, bool, Any, str]] = None
        self.overlay: Optional[Any] = None
        self.hud: Optional[AwdiveHudWindow] = None
        self._http_server: Optional[ThreadingHTTPServer] = None
        self._sock_server: Optional[socket.socket] = None
        self._stop = threading.Event()

    def _get_bridge(self) -> OmniVisionNeuronBridge:
        br = getattr(self, "bridge", None)
        if br is None:
            br = OmniVisionNeuronBridge()
            self.bridge = br
        return br

    def _maybe_bridge(self) -> Optional[OmniVisionNeuronBridge]:
        return getattr(self, "bridge", None)

    def _emit_state_telemetry(self, st: Dict[str, Any]) -> None:
        bridge = self._maybe_bridge()
        if bridge is None or not isinstance(st, dict):
            return
        phase = str(st.get("phase") or "idle").strip().lower()
        mode = str(st.get("mode") or self.cfg.get("mode") or "drive").strip().lower()
        paused = bool(st.get("paused_takeover"))
        goal = str(st.get("goal") or "").strip()
        last_action = str(st.get("last_action") or "").strip()
        step = st.get("step")
        sig = (phase, paused, step, last_action)
        if getattr(self, "_last_bridge_sig", None) == sig:
            return
        self._last_bridge_sig = sig

        if paused or phase == "paused_takeover":
            detail = f"Takeover pause ({mode}): {goal[:90]}" if goal else f"Takeover pause ({mode})"
            bridge.emit_neuron_pulse_async("safety", "decision_gate", 0.95, detail)
            bridge.emit_omnivision_observation_async(
                "takeover",
                detail,
                {"mode": mode, "step": step},
            )
            return

        if phase in ("seeing", "capturing", "observing", "perceiving"):
            detail = f"Seeing ({mode}, step {step}): {goal[:90]}" if goal else f"Seeing ({mode})"
            bridge.emit_neuron_pulse_async("vision", "window_context", 0.75, detail)
        elif phase in ("thinking", "planning", "grounding"):
            detail = f"Planning ({mode}, step {step}): {goal[:90]}" if goal else f"Planning ({mode})"
            bridge.emit_neuron_pulse_async("executive", "intent_effort", 0.8, detail)
        elif phase in ("acting", "driving", "executing", "clicking", "typing"):
            act_txt = last_action or goal[:90]
            detail = f"Acting ({mode}): {act_txt}" if act_txt else f"Acting ({mode})"
            bridge.emit_neuron_pulse_async("motor", "skill_adapter", 0.9, detail)
        elif phase in ("listening", "voice", "hearing"):
            detail = f"Listening: {goal[:90]}" if goal else "Voice listening"
            bridge.emit_neuron_pulse_async("voice", "fairy_voice", 0.85, detail)
        elif phase in ("confirming", "awaiting_confirm", "guardrail"):
            detail = f"Guardrail confirmation: {(last_action or goal)[:90]}"
            bridge.emit_neuron_pulse_async("safety", "decision_gate", 1.0, detail)
        elif phase == "done":
            detail = f"Completed ({mode}): {goal[:90]}" if goal else f"Task completed ({mode})"
            bridge.emit_neuron_pulse_async("executive", "aither", 0.85, detail)
            bridge.emit_omnivision_observation_async(
                "task_done",
                detail,
                {"mode": mode, "step": step},
            )
        elif phase == "error":
            err_txt = str(st.get("error") or goal or "engine error")[:100]
            detail = f"Error ({mode}): {err_txt}"
            bridge.emit_neuron_pulse_async("safety", "decision_gate", 0.7, detail)
            bridge.emit_omnivision_observation_async(
                "error",
                detail,
                {"mode": mode, "step": step},
            )

    def _get_sandbox(self) -> SandboxManager:
        sb = getattr(self, "sandbox", None)
        if sb is None:
            sb = SandboxManager()
            self.sandbox = sb
        return sb

    def _is_sandbox_active(self) -> bool:
        sb = getattr(self, "sandbox", None)
        if sb is None:
            return False
        sess = getattr(sb, "_session", None)
        return bool(sess is not None and getattr(sess, "active", False))

    def _load_full_config(self) -> Dict[str, Any]:
        cfg = load_config()
        cfg.setdefault("privacy_mask", True)
        cfg.setdefault("scope_window", "")
        try:
            if AWDIVE_CFG_PATH.is_file():
                raw = json.loads(AWDIVE_CFG_PATH.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(raw, dict):
                    if "privacy_mask" in raw:
                        cfg["privacy_mask"] = _parse_bool(raw["privacy_mask"], True)
                    if "scope_window" in raw and raw["scope_window"] is not None:
                        cfg["scope_window"] = str(raw["scope_window"]).strip()
        except Exception:
            pass
        return cfg

    def _ui_call(self, fn: Callable[[], Any]) -> None:
        if self._ui_ready:
            GLib.idle_add(lambda: (fn(), False)[1])
        else:
            fn()

    @property
    def submap_active(self) -> bool:
        with self._submap_lock:
            return self._submap_active

    def _enter_drive_submap(self) -> bool:
        with self._submap_lock:
            if self._submap_active:
                return True
            ok = False
            try:
                ok = bool(enter_takeover_submap())
            except Exception:
                ok = False
            if ok:
                self._submap_active = True
            return ok

    def _reset_drive_submap(self, *, force: bool = False) -> bool:
        with self._submap_lock:
            was_active = self._submap_active
            self._submap_active = False
            self._last_esc_ts = 0.0
        if was_active or force:
            try:
                return bool(reset_takeover_submap())
            except Exception:
                return False
        return True

    def _sync_drive_submap(self, st: Dict[str, Any]) -> None:
        is_active = bool(st.get("active"))
        mode = str(st.get("mode") or self.cfg.get("mode") or "drive").strip().lower()
        phase = str(st.get("phase") or "").strip().lower()
        if is_active and mode == "drive" and phase not in ("done", "idle", "paused_takeover", "error"):
            self._enter_drive_submap()
        else:
            self._reset_drive_submap()

    def _apply_stream_controls(self) -> None:
        stream = getattr(self.engine, "stream", None)
        if stream is None:
            return
        privacy_on = bool(self.cfg.get("privacy_mask", True))
        scope = str(self.cfg.get("scope_window") or "").strip()
        scope_arg: Optional[str] = scope or None

        set_pm = getattr(stream, "set_privacy_mask", None)
        if callable(set_pm):
            try:
                set_pm(privacy_on)
            except Exception:
                pass
        elif hasattr(stream, "privacy_mask"):
            try:
                setattr(stream, "privacy_mask", privacy_on)
            except Exception:
                pass

        set_sc = getattr(stream, "set_scope", None)
        if callable(set_sc):
            try:
                set_sc(scope_arg)
            except Exception:
                pass
        elif hasattr(stream, "scope_window"):
            try:
                setattr(stream, "scope_window", scope_arg)
            except Exception:
                pass

    def _stop_barge_in_watch(self) -> None:
        stop_watch = getattr(self.voice, "stop_barge_in_watch", None)
        if callable(stop_watch):
            try:
                stop_watch()
            except Exception:
                pass

    def _detect_active_window_scope(self) -> str:
        info = get_active_window_info()
        cls = str(info.get("class") or info.get("initialClass") or "").strip()
        if cls and not cls.lower().startswith("awdive"):
            return cls
        title = str(info.get("title") or "").strip()
        if title and "awdive" not in title.lower():
            return title[:64]
        return ""

    def _current_theme_mtime(self) -> tuple[float, float]:
        try:
            dg_mt = DARKGLASS_LIVE_PATH.stat().st_mtime
        except OSError:
            dg_mt = 0.0
        try:
            dc_mt = DESKTOP_CFG_PATH.stat().st_mtime
        except OSError:
            dc_mt = 0.0
        return (dg_mt, dc_mt)

    def _reload_os_theme(self) -> Dict[str, Any]:
        self._theme_mtime = self._current_theme_mtime()
        self.theme = load_os_theme(self.cfg)
        theme_snap = dict(self.theme)
        cfg_snap = dict(self.cfg)

        def _apply() -> None:
            if self.overlay:
                self.overlay.set_theme(theme_snap)
            if self.hud:
                self.hud.apply_theme(theme_snap, cfg_snap)

        self._ui_call(_apply)
        return theme_snap

    def _build_ui(self) -> None:
        overlay_cls = getattr(_overlay_hud, "MultiMonitorOverlay", AnnotationOverlayWindow)
        self.overlay = overlay_cls(self.theme)
        self.hud = AwdiveHudWindow(
            cfg=self.cfg,
            theme=self.theme,
            on_submit=self._handle_submit,
            on_mic_toggle=self._handle_mic_toggle,
            on_stop=self._handle_stop,
            on_resume=self._handle_resume,
            on_confirm=self._handle_confirm,
            on_settings_change=self._handle_settings_change,
            on_clear_annotations=self._handle_clear_annotations,
            on_scope_toggle=self._handle_scope_toggle_ui,
            is_global_submap_active=lambda: self.submap_active,
        )
        self._ui_ready = True
        # Poll DarkGlass/UprizeOS/AitherOS theme changes every 2.5s
        GLib.timeout_add(2500, self._poll_theme_sync)

    def _poll_theme_sync(self) -> bool:
        mt = self._current_theme_mtime()
        if mt != self._theme_mtime:
            self._reload_os_theme()
        return True

    def _on_engine_state(self, st: Dict[str, Any]) -> bool:
        self._sync_drive_submap(st)
        self._emit_state_telemetry(st)
        if not bool(st.get("active")):
            self._stop_barge_in_watch()
        if self.hud:
            self.hud.update_engine_state(st)
        if self.overlay:
            self.overlay.set_driving_state(bool(st.get("active")), bool(st.get("paused_takeover")))
        return False

    def _on_annotations(self, shapes: List[Dict[str, Any]]) -> bool:
        if self.overlay:
            self.overlay.set_annotations(shapes)
        bridge = self._maybe_bridge()
        if bridge is not None and shapes:
            labels = [
                str(s.get("label") or s.get("text") or s.get("type") or "").strip()
                for s in shapes
                if isinstance(s, dict)
            ]
            labels = [lb for lb in labels if lb][:4]
            summary = (
                f"Annotated {len(shapes)} overlay target(s): {', '.join(labels)}"
                if labels
                else f"Annotated {len(shapes)} overlay target(s)"
            )
            bridge.emit_neuron_pulse_async("vision", "iris", 0.8, summary)
            bridge.emit_omnivision_observation_async(
                "annotation",
                summary,
                {"count": len(shapes), "labels": labels},
            )
        return False

    def _on_ripple(self, lx: int, ly: int, label: str) -> bool:
        if self.overlay:
            self.overlay.add_ripple(lx, ly, label)
        return False

    def _on_cursor(self, lx: int, ly: int, vis: bool) -> bool:
        if self.overlay:
            self.overlay.set_cursor_aura(lx, ly, vis)
        return False

    def _on_confirm(self, info: Optional[Dict[str, Any]]) -> bool:
        if self.hud:
            self.hud.set_confirmation(info)
        bridge = self._maybe_bridge()
        if bridge is not None and isinstance(info, dict):
            reason = str(
                info.get("reason") or info.get("label") or info.get("action") or "high-risk action"
            ).strip()
            detail = f"High-risk confirmation: {reason[:120]}"
            bridge.emit_neuron_pulse_async("safety", "decision_gate", 1.0, detail)
            bridge.emit_omnivision_observation_async(
                "guardrail",
                detail,
                {"high_risk": True, "reason": reason[:160]},
            )
        return False

    def _handle_submit(self, text: str) -> None:
        self.engine.start_task(text)

    def _on_voice_partial(self, txt: str) -> None:
        clean = " ".join(str(txt or "").split()).strip()
        if not clean:
            return
        self._ui_call(
            lambda: self.hud._status_lbl.set_text(f"Hearing: {clean[:66]}…")
            if self.hud and hasattr(self.hud, "_status_lbl")
            else None
        )
        accept_partial = getattr(self.engine, "accept_partial_transcript", None)
        if callable(accept_partial):
            try:
                accept_partial(clean)
            except Exception:
                pass

    def _on_voice_barge_in(self) -> None:
        self.voice.stop_speaking()
        self._ui_call(
            lambda: self.hud._status_lbl.set_text("Listening (barge-in)…")
            if self.hud and hasattr(self.hud, "_status_lbl")
            else None
        )

    def _handle_mic_toggle(self) -> None:
        if self.voice.is_listening:
            self.voice.stop_listening()
            if self.hud:
                self.hud.set_mic_state(False, 0.0)
            return

        self._stop_barge_in_watch()
        if self.hud:
            self.hud.set_mic_state(True, 0.1)
            self.hud._status_lbl.set_text("Listening… speak naturally (auto-sends on pause)")

        listen_kwargs: Dict[str, Any] = {
            "on_level": lambda lv: self._ui_call(lambda: self._set_mic_ui(True, lv)),
            "on_transcript": lambda txt: self._ui_call(lambda: self._on_voice_transcript(txt)),
            "on_done": lambda: self._ui_call(lambda: self._set_mic_ui(False, 0.0)),
        }
        try:
            sig = inspect.signature(self.voice.start_listening)
            params = sig.parameters
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if has_varkw or "on_partial_transcript" in params:
                listen_kwargs["on_partial_transcript"] = self._on_voice_partial
            if has_varkw or "on_barge_in" in params:
                listen_kwargs["on_barge_in"] = self._on_voice_barge_in
        except (TypeError, ValueError):
            pass

        self.voice.start_listening(**listen_kwargs)
        bridge = self._maybe_bridge()
        if bridge is not None:
            bridge.emit_neuron_pulse_async("voice", "fairy_voice", 0.85, "Voice listening started")

    def _set_mic_ui(self, listening: bool, lv: float) -> bool:
        if self.hud:
            self.hud.set_mic_state(listening, lv)
        return False

    def _on_voice_transcript(self, txt: str) -> bool:
        if self.hud:
            self.hud._status_lbl.set_text(f"Heard: {txt[:70]}")
        bridge = self._maybe_bridge()
        if bridge is not None and txt:
            bridge.emit_neuron_pulse_async("voice", "fairy_voice", 0.9, f"Voice command: {txt[:90]}")
        self.engine.start_task(txt)
        return False

    def _handle_stop(self, reason: str = "Stopped by user") -> None:
        try:
            self._stop_barge_in_watch()
            self.voice.stop_listening()
            self.voice.stop_speaking()
            self.engine.stop(reason=reason)
            if getattr(self, "_sandbox_auto_owned", False):
                self._sandbox_auto_owned = False
                try:
                    self._get_sandbox().stop()
                except Exception:
                    pass
        finally:
            self._reset_drive_submap(force=True)

    def _handle_resume(self) -> None:
        self.engine.resume_after_takeover()

    def _handle_confirm(self, approved: bool) -> None:
        self.engine.resolve_confirmation(approved)

    def _handle_scope_toggle_ui(self, enabled: bool) -> None:
        target = self._detect_active_window_scope() if enabled else ""
        self._handle_settings_change({"scope_window": target})

    def _handle_settings_change(self, updates: Dict[str, Any]) -> None:
        clean_updates = dict(updates or {})
        if "privacy_mask" in clean_updates:
            clean_updates["privacy_mask"] = _parse_bool(clean_updates["privacy_mask"], True)
        if "scope_window" in clean_updates:
            raw_sc = clean_updates["scope_window"]
            clean_updates["scope_window"] = "" if raw_sc is None else str(raw_sc).strip()

        self.cfg = save_config({**self.cfg, **clean_updates})
        self.cfg.setdefault("privacy_mask", True)
        self.cfg.setdefault("scope_window", "")
        self.engine.update_config(clean_updates)
        self._apply_stream_controls()
        self.theme = load_os_theme(self.cfg)
        theme_snap = dict(self.theme)
        cfg_snap = dict(self.cfg)

        def _sync_ui() -> None:
            if self.overlay:
                self.overlay.set_theme(theme_snap)
            if self.hud:
                self.hud.apply_theme(theme_snap, cfg_snap)

        self._ui_call(_sync_ui)

    def _handle_clear_annotations(self) -> None:
        if self.overlay:
            self.overlay.set_annotations([])

    def handle_esc_tap(self, *, now: Optional[float] = None) -> Dict[str, Any]:
        """Handle global Esc tap from Hyprland awdive_active submap (550ms double-tap abort)."""
        ts = time.monotonic() if now is None else float(now)
        st = self.engine.get_status()
        is_active = bool(st.get("active"))

        if not is_active:
            # Fail-safe: never leave Hyprland stuck in awdive_active if engine is not active
            self._reset_drive_submap(force=True)
            return {
                "ok": True,
                "action": "esc-tap",
                "aborted": False,
                "active": False,
                "submap_reset": True,
            }

        with self._submap_lock:
            prev = self._last_esc_ts
            is_double = prev > 0.0 and 0.0 <= (ts - prev) <= self._esc_window_s
            if is_double:
                self._last_esc_ts = 0.0
            else:
                self._last_esc_ts = ts

        if is_double:
            bridge = self._maybe_bridge()
            if bridge is not None:
                bridge.emit_neuron_pulse_async("safety", "decision_gate", 0.95, "Aborted by Esc×2")
            try:
                self._handle_stop(reason="Aborted by Esc×2")
            finally:
                self._reset_drive_submap(force=True)

            def _cleanup_ui() -> None:
                self._handle_clear_annotations()
                if self.hud:
                    self.hud.hide()

            self._ui_call(_cleanup_ui)
            return {
                "ok": True,
                "action": "esc-tap",
                "aborted": True,
                "submap_reset": True,
            }

        def _show_notice() -> None:
            if self.hud:
                if hasattr(self.hud, "show_notice"):
                    self.hud.show_notice("Press Esc again to abort")
                elif hasattr(self.hud, "_status_lbl"):
                    self.hud._status_lbl.set_text("Press Esc again to abort")

        self._ui_call(_show_notice)
        return {
            "ok": True,
            "action": "esc-tap",
            "aborted": False,
            "armed": True,
            "notice": "Press Esc again to abort",
        }

    def _handle_privacy(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        current = bool(self.cfg.get("privacy_mask", True))
        if "enabled" in cmd:
            target = _parse_bool(cmd["enabled"], current)
        elif "privacy_mask" in cmd:
            target = _parse_bool(cmd["privacy_mask"], current)
        elif "value" in cmd:
            target = _parse_bool(cmd["value"], current)
        elif cmd.get("toggle"):
            target = not current
        else:
            return {"ok": True, "action": "privacy", "privacy_mask": current}

        self._handle_settings_change({"privacy_mask": target})
        return {"ok": True, "action": "privacy", "privacy_mask": bool(self.cfg.get("privacy_mask", True))}

    def _handle_scope(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        current = str(self.cfg.get("scope_window") or "").strip()
        if cmd.get("clear"):
            target = ""
        elif cmd.get("toggle"):
            target = "" if current else self._detect_active_window_scope()
        elif cmd.get("active"):
            target = self._detect_active_window_scope()
        elif any(k in cmd for k in ("window", "scope_window", "class", "target")):
            raw = next(cmd[k] for k in ("window", "scope_window", "class", "target") if k in cmd)
            if raw is None:
                target = ""
            else:
                s = str(raw).strip()
                if s.lower() in ("", "none", "null", "all", "clear", "off", "reset"):
                    target = ""
                elif s.lower() == "active":
                    target = self._detect_active_window_scope()
                else:
                    target = s
        else:
            return {"ok": True, "action": "scope", "scope_window": current}

        self._handle_settings_change({"scope_window": target})
        return {"ok": True, "action": "scope", "scope_window": str(self.cfg.get("scope_window") or "")}

    def _handle_omnivision(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        bridge = self._get_bridge()
        is_push = bool(
            cmd.get("push")
            or cmd.get("op") == "push"
            or "summary" in cmd
            or "observation" in cmd
        )
        if is_push:
            kind = str(cmd.get("kind") or "observation")
            summary = str(cmd.get("summary") or cmd.get("observation") or "").strip()
            meta = cmd.get("meta") if isinstance(cmd.get("meta"), dict) else None
            res = bridge.emit_omnivision_observation(kind, summary, meta)
            return {"action": "omnivision", "op": "push", **res}
        try:
            limit = int(cmd.get("limit") or 5)
        except (TypeError, ValueError):
            limit = 5
        res = bridge.read_omnivision_context(limit=limit)
        return {"action": "omnivision", "op": "read", **res}

    def _handle_swarm(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        goal = str(cmd.get("goal") or cmd.get("prompt") or cmd.get("message") or "").strip()
        if not goal:
            return {"ok": False, "action": "swarm", "error": "goal required"}
        bridge = self._get_bridge()
        ctx = dict(cmd.get("context")) if isinstance(cmd.get("context"), dict) else {}
        if _parse_bool(cmd.get("include_omnivision"), True) and "omnivision_latest" not in ctx:
            try:
                ov = bridge.read_omnivision_context(limit=1)
                latest = ov.get("latest") if isinstance(ov, dict) else None
                if isinstance(latest, dict) and latest.get("observation"):
                    ctx["omnivision_latest"] = str(latest.get("observation"))[:220]
            except Exception:
                pass
        res = bridge.dispatch_neuron_swarm(
            goal,
            context=ctx or None,
            route=str(cmd.get("route") or "auto"),
            spirit=cmd.get("spirit"),
            mode=cmd.get("mode"),
            session_id=cmd.get("session_id"),
            timeout_s=cmd.get("timeout_s"),
        )
        return {"action": "swarm", **res}

    def _handle_sandbox(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        sb = self._get_sandbox()
        op = str(
            cmd.get("op")
            or cmd.get("subaction")
            or cmd.get("command")
            or "status"
        ).strip().lower()

        if op == "probe":
            res = sb.probe_backends(preferred=cmd.get("backend"))
            return {"action": "sandbox", "op": "probe", **res}
        if op == "start":
            self._sandbox_auto_owned = False
            res = sb.start(
                goal=str(cmd.get("goal") or "").strip(),
                backend=cmd.get("backend"),
                resolution=str(cmd.get("resolution") or "1280x800"),
                dry_run=_parse_bool(cmd.get("dry_run"), False),
                output_name=cmd.get("output_name"),
            )
            return {"action": "sandbox", "op": "start", **res}
        if op == "stop":
            self._sandbox_auto_owned = False
            res = sb.stop()
            return {"action": "sandbox", "op": "stop", **res}
        if op == "status":
            res = sb.status()
            return {"action": "sandbox", "op": "status", **res}
        return {"ok": False, "action": "sandbox", "error": f"unknown sandbox op: {op}"}

    def dispatch_command(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        action = str(cmd.get("action") or "status").strip().lower()

        if action == "health":
            st = self.engine.get_status()
            return {
                "ok": True,
                "service": "awdive",
                "version": __version__,
                "port": HTTP_PORT,
                "uptime_s": round(time.time() - self._started_at, 1),
                "os_preset": self.theme.get("preset"),
                "os_brand": self.theme.get("brand_name"),
                "ui_shell": self.theme.get("ui_shell", "aitheros"),
                "layout_mode": self.theme.get("layout_mode", "command"),
                "kicker_brand": self.theme.get("kicker_brand", "AITHEROS"),
                "kicker_glyph": self.theme.get("kicker_glyph", "◆"),
                "accent": self.theme.get("accent"),
                "vision_url": st.get("vision_url"),
                "vision_model": st.get("vision_model"),
                "privacy_mask": bool(self.cfg.get("privacy_mask", True)),
                "scope_window": str(self.cfg.get("scope_window") or ""),
                "submap_active": self.submap_active,
                "sandbox_active": self._is_sandbox_active(),
            }

        if action == "status":
            st = self.engine.get_status()
            bridge = self._maybe_bridge()
            integ_summary = (
                bridge.status_summary()
                if bridge is not None
                else self._get_bridge().status_summary(refresh_if_stale_s=0.0)
            )
            st.update({
                "ok": True,
                "version": __version__,
                "hud_visible": bool(self.hud and self.hud.get_visible()),
                "os_preset": self.theme.get("preset"),
                "os_brand": self.theme.get("brand_name"),
                "ui_shell": self.theme.get("ui_shell", "aitheros"),
                "layout_mode": self.theme.get("layout_mode", "command"),
                "kicker_brand": self.theme.get("kicker_brand", "AITHEROS"),
                "kicker_glyph": self.theme.get("kicker_glyph", "◆"),
                "accent": self.theme.get("accent"),
                "privacy_mask": bool(self.cfg.get("privacy_mask", True)),
                "scope_window": str(self.cfg.get("scope_window") or ""),
                "submap_active": self.submap_active,
                "sandbox_active": self._is_sandbox_active(),
                "integrations": integ_summary,
                "config": dict(self.cfg),
            })
            return st

        if action == "integrations":
            return {"action": "integrations", **self._get_bridge().probe_integrations()}

        if action == "omnivision":
            return self._handle_omnivision(cmd)

        if action == "swarm":
            return self._handle_swarm(cmd)

        if action == "pulse":
            try:
                intensity = float(cmd.get("intensity")) if cmd.get("intensity") is not None else 0.8
            except (TypeError, ValueError):
                intensity = 0.8
            res = self._get_bridge().emit_neuron_pulse(
                str(cmd.get("pillar") or "executive"),
                str(cmd.get("neuron") or "aither"),
                intensity,
                str(cmd.get("detail") or ""),
            )
            return {"action": "pulse", **res}

        if action in ("sync-theme", "sync_theme", "reload-theme", "reload_theme"):
            t = self._reload_os_theme()
            return {
                "ok": True,
                "action": "sync-theme",
                "os_preset": t.get("preset"),
                "os_brand": t.get("brand_name"),
                "ui_shell": t.get("ui_shell", "aitheros"),
                "layout_mode": t.get("layout_mode", "command"),
                "kicker_brand": t.get("kicker_brand", "AITHEROS"),
                "kicker_glyph": t.get("kicker_glyph", "◆"),
                "accent": t.get("accent"),
            }

        if action in ("esc-tap", "esc_tap"):
            return self.handle_esc_tap()

        if action == "privacy":
            return self._handle_privacy(cmd)

        if action == "scope":
            return self._handle_scope(cmd)

        if action == "sandbox":
            return self._handle_sandbox(cmd)

        if action == "toggle":
            def _do() -> bool:
                if not self.hud:
                    return False
                if self.engine.get_status().get("active"):
                    # awdive Ctrl+Space while active = instant stop!
                    self._handle_stop()
                    return False
                if self.hud.get_visible():
                    self.hud.hide()
                else:
                    self.theme = load_os_theme(self.cfg)
                    self.hud.apply_theme(self.theme, self.cfg)
                    self.hud.show_and_focus()
                    if self.cfg.get("auto_listen"):
                        self._handle_mic_toggle()
                return False
            GLib.idle_add(_do)
            return {"ok": True, "action": "toggle"}

        if action == "show":
            mode = cmd.get("mode")
            def _do_show() -> bool:
                if mode in ("drive", "guide"):
                    self._handle_settings_change({"mode": mode})
                if self.hud:
                    self.hud.show_and_focus()
                return False
            GLib.idle_add(_do_show)
            return {"ok": True, "action": "show", "mode": mode}

        if action == "hide":
            GLib.idle_add(lambda: (self.hud.hide() if self.hud else None, False)[1])
            return {"ok": True, "action": "hide"}

        if action in ("run", "guide"):
            goal = str(cmd.get("goal") or cmd.get("prompt") or "").strip()
            mode = "guide" if action == "guide" else str(cmd.get("mode") or "drive")
            use_sandbox = _parse_bool(cmd.get("sandbox"), False)
            if not goal:
                GLib.idle_add(lambda: (self._handle_settings_change({"mode": mode}), self.hud.show_and_focus() if self.hud else None, False)[2])
                return {"ok": True, "action": action, "hud": "opened"}
            if use_sandbox:
                dry_run = _parse_bool(cmd.get("dry_run"), False)
                sb_res = self._get_sandbox().start(
                    goal=goal,
                    backend=cmd.get("sandbox_backend") or cmd.get("backend"),
                    resolution=str(cmd.get("sandbox_resolution") or cmd.get("resolution") or "1280x800"),
                    dry_run=dry_run,
                    output_name=cmd.get("output_name"),
                )
                if not sb_res.get("ok"):
                    return {"ok": False, "action": action, "sandbox": sb_res, "error": sb_res.get("error", "sandbox start failed")}
                self._sandbox_auto_owned = True
                if dry_run:
                    return {
                        "ok": True,
                        "action": action,
                        "mode": mode,
                        "goal": goal,
                        "dry_run": True,
                        "sandbox": sb_res,
                    }
                self._ui_call(lambda: (self._handle_settings_change({"mode": mode}), self.hud.present() if self.hud else None))
                eng_res = self.engine.start_task(goal, mode=mode)
                return {**eng_res, "sandbox": sb_res}
            GLib.idle_add(lambda: (self._handle_settings_change({"mode": mode}), self.hud.present() if self.hud else None, False)[2])
            return self.engine.start_task(goal, mode=mode)

        if action == "annotate":
            shapes = cmd.get("shapes") if isinstance(cmd.get("shapes"), list) else []
            # Convert normalized coordinates to logical if lx/ly not already provided
            conv = []
            from .wayland_input import monitor_logical_bounds
            _ox, _oy, lw, lh, _sc = monitor_logical_bounds()
            for sh in shapes:
                if not isinstance(sh, dict):
                    continue
                item = dict(sh)
                if "lx" not in item and "x" in item and "y" in item:
                    item["lx"], item["ly"] = self.engine.input.norm_to_logical(float(item["x"]), float(item["y"]))
                if "lx2" not in item and "x2" in item and "y2" in item:
                    item["lx2"], item["ly2"] = self.engine.input.norm_to_logical(float(item["x2"]), float(item["y2"]))
                if "lw" not in item and "w" in item and "h" in item:
                    item["lw"] = max(12, int(round(float(item["w"]) * lw / 1000.0)))
                    item["lh"] = max(12, int(round(float(item["h"]) * lh / 1000.0)))
                conv.append(item)
            GLib.idle_add(self._on_annotations, conv)
            return {"ok": True, "action": "annotate", "count": len(conv)}

        if action == "clear":
            GLib.idle_add(self._handle_clear_annotations)
            return {"ok": True, "action": "clear"}

        if action == "stop":
            self._handle_stop()
            return {"ok": True, "action": "stop", "submap_reset": True}

        if action == "voice":
            self._ui_call(lambda: (self.hud.present() if self.hud else None, self._handle_mic_toggle()))
            return {"ok": True, "action": "voice"}

        if action == "settings":
            updates = cmd.get("updates") if isinstance(cmd.get("updates"), dict) else {}
            if updates:
                self._handle_settings_change(updates)
            return {"ok": True, "config": dict(self.cfg)}

        return {"ok": False, "error": f"unknown action: {action}"}

    def _start_unix_socket(self) -> None:
        SOCK_PATH.unlink(missing_ok=True)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(SOCK_PATH))
        os.chmod(SOCK_PATH, 0o600)
        srv.listen(16)
        srv.settimeout(1.0)
        self._sock_server = srv

        def _accept_loop() -> None:
            while not self._stop.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    conn.settimeout(2.0)
                    raw = conn.recv(65536).decode("utf-8", errors="ignore").strip()
                    if not raw:
                        resp = {"ok": False, "error": "empty"}
                    elif raw.startswith("{"):
                        resp = self.dispatch_command(json.loads(raw))
                    else:
                        resp = self.dispatch_command({"action": raw})
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                except Exception as exc:
                    try:
                        conn.sendall((json.dumps({"ok": False, "error": str(exc)}) + "\n").encode("utf-8"))
                    except OSError:
                        pass
                finally:
                    conn.close()

        threading.Thread(target=_accept_loop, name="awdive-sock", daemon=True).start()

    def _start_http_server(self) -> None:
        daemon = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

            def _send(self, code: int, obj: Dict[str, Any]) -> None:
                body = (json.dumps(obj) + "\n").encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Private-Network", "true")
                self.end_headers()
                self.wfile.write(body)

            def do_OPTIONS(self) -> None:
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Private-Network", "true")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.end_headers()

            def do_GET(self) -> None:
                raw_path, _, query = self.path.partition("?")
                p = raw_path.rstrip("/") or "/health"
                if p == "/health":
                    self._send(200, daemon.dispatch_command({"action": "health"}))
                elif p == "/status":
                    self._send(200, daemon.dispatch_command({"action": "status"}))
                elif p == "/settings":
                    self._send(200, daemon.dispatch_command({"action": "settings"}))
                elif p == "/privacy":
                    self._send(200, daemon.dispatch_command({"action": "privacy"}))
                elif p == "/scope":
                    self._send(200, daemon.dispatch_command({"action": "scope"}))
                elif p == "/integrations":
                    self._send(200, daemon.dispatch_command({"action": "integrations"}))
                elif p == "/omnivision":
                    qs = urllib.parse.parse_qs(query)
                    raw_lim = (qs.get("limit") or ["5"])[0]
                    try:
                        lim = int(raw_lim)
                    except ValueError:
                        lim = 5
                    self._send(200, daemon.dispatch_command({"action": "omnivision", "limit": lim}))
                elif p == "/sandbox" or p.startswith("/sandbox/"):
                    sub_op = p.split("/", 2)[2] if p.startswith("/sandbox/") else ""
                    if not sub_op and "op=probe" in query:
                        sub_op = "probe"
                    op = sub_op if sub_op in ("probe", "status") else "status"
                    res = daemon.dispatch_command({"action": "sandbox", "op": op})
                    self._send(200 if res.get("ok") else 400, res)
                else:
                    self._send(404, {"ok": False, "error": f"not found: {p}"})

            def do_POST(self) -> None:
                p = self.path.split("?", 1)[0].strip("/")
                n = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(min(n, 262144)) if n > 0 else b"{}"
                try:
                    data = json.loads(raw.decode("utf-8", errors="ignore") or "{}")
                    if not isinstance(data, dict):
                        data = {}
                except Exception:
                    data = {}
                if p.startswith("sandbox/"):
                    sub_op = p.split("/", 1)[1].strip("/")
                    data["action"] = "sandbox"
                    data.setdefault("op", sub_op)
                elif p == "omnivision":
                    data["action"] = "omnivision"
                    data["push"] = True
                elif p == "swarm":
                    data["action"] = "swarm"
                else:
                    action = p or str(data.get("action") or "status")
                    if action == "settings" and "updates" not in data:
                        data = {"action": "settings", "updates": data}
                    else:
                        data["action"] = action
                res = daemon.dispatch_command(data)
                self._send(200 if res.get("ok") else 400, res)

        srv = ThreadingHTTPServer((HTTP_HOST, HTTP_PORT), Handler)
        self._http_server = srv
        threading.Thread(target=srv.serve_forever, name="awdive-http", daemon=True).start()

    def run(self) -> int:
        PID_PATH.write_text(f"{os.getpid()}\n", encoding="utf-8")
        atexit.register(self._reset_drive_submap, force=True)
        atexit.register(self._get_sandbox().cleanup_all)
        app = Gtk.Application(application_id="com.aitherium.awnix.awdive")

        def _on_activate(_app: Gtk.Application) -> None:
            app.hold()  # Stay pre-warmed even when HUD is hidden
            # Guarantee clean submap state on startup (recovers from any prior crash)
            self._reset_drive_submap(force=True)
            self._build_ui()
            self._start_unix_socket()
            self._start_http_server()
            bridge = self._maybe_bridge()
            if bridge is not None:
                bridge.probe_integrations_async()
                bridge.emit_neuron_pulse_async("executive", "aither", 0.5, "awdive daemon ready")

        app.connect("activate", _on_activate)

        def _shutdown(*_a: Any) -> bool:
            try:
                self._stop.set()
                self._stop_barge_in_watch()
                self.voice.stop_listening()
                self.voice.stop_speaking()
                self.engine.stop(reason="Daemon shutdown")
                self._get_sandbox().cleanup_all()
                bridge = self._maybe_bridge()
                if bridge is not None:
                    bridge.close()
            finally:
                self._reset_drive_submap(force=True)
            if self._http_server:
                threading.Thread(target=self._http_server.shutdown, daemon=True).start()
            if self._sock_server:
                try:
                    self._sock_server.close()
                except OSError:
                    pass
            SOCK_PATH.unlink(missing_ok=True)
            PID_PATH.unlink(missing_ok=True)
            app.quit()
            return False

        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, _shutdown)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, _shutdown)
        try:
            return app.run(None)
        finally:
            self._reset_drive_submap(force=True)
