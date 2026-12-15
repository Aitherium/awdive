"""Pre-warmed awnix-aitherdive daemon: GTK4 HUD + Click-Through Overlay + Unix Socket + HTTP API (:9452)."""
from __future__ import annotations

import json
import os
import signal
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__
from .overlay_hud import AnnotationOverlayWindow, AitherDiveHudWindow
from gi.repository import GLib, Gtk

from .agent_engine import AitherDiveEngine, probe_vision_backend
from .config import (
    DARKGLASS_LIVE_PATH,
    HTTP_HOST,
    HTTP_PORT,
    PID_PATH,
    SOCK_PATH,
    load_config,
    load_os_theme,
    save_config,
)
from .voice_io import VoiceIO


class AitherDiveDaemon:
    """Owns the GTK4 main loop, HUD/Overlay windows, multimodal engine, voice I/O, and IPC."""

    def __init__(self) -> None:
        self.cfg = load_config()
        self.theme = load_os_theme(self.cfg)
        self._theme_mtime = self._current_theme_mtime()
        self._started_at = time.time()

        self.voice = VoiceIO(
            stt_url=str(self.cfg.get("stt_url")),
            tts_url=str(self.cfg.get("tts_url")),
        )
        self.engine = AitherDiveEngine(
            cfg=self.cfg,
            on_state=lambda st: GLib.idle_add(self._on_engine_state, st),
            on_annotations=lambda sh: GLib.idle_add(self._on_annotations, sh),
            on_ripple=lambda x, y, lbl: GLib.idle_add(self._on_ripple, x, y, lbl),
            on_cursor=lambda x, y, vis: GLib.idle_add(self._on_cursor, x, y, vis),
            on_confirm=lambda info: GLib.idle_add(self._on_confirm, info),
            on_speak=lambda txt: self.voice.speak(txt, enabled=bool(self.cfg.get("voice_feedback", True))),
        )
        self.overlay: Optional[AnnotationOverlayWindow] = None
        self.hud: Optional[AitherDiveHudWindow] = None
        self._http_server: Optional[ThreadingHTTPServer] = None
        self._sock_server: Optional[socket.socket] = None
        self._stop = threading.Event()

    def _current_theme_mtime(self) -> float:
        try:
            return DARKGLASS_LIVE_PATH.stat().st_mtime
        except OSError:
            return 0.0

    def _build_ui(self) -> None:
        self.overlay = AnnotationOverlayWindow(self.theme)
        self.hud = AitherDiveHudWindow(
            cfg=self.cfg,
            theme=self.theme,
            on_submit=self._handle_submit,
            on_mic_toggle=self._handle_mic_toggle,
            on_stop=self._handle_stop,
            on_resume=self._handle_resume,
            on_confirm=self._handle_confirm,
            on_settings_change=self._handle_settings_change,
            on_clear_annotations=self._handle_clear_annotations,
        )
        # Poll DarkGlass/UprizeOS/AitherOS theme changes every 2.5s
        GLib.timeout_add(2500, self._poll_theme_sync)

    def _poll_theme_sync(self) -> bool:
        mt = self._current_theme_mtime()
        if mt != self._theme_mtime:
            self._theme_mtime = mt
            self.theme = load_os_theme(self.cfg)
            if self.overlay:
                self.overlay.set_theme(self.theme)
            if self.hud:
                self.hud.apply_theme(self.theme, self.cfg)
        return True

    def _on_engine_state(self, st: Dict[str, Any]) -> bool:
        if self.hud:
            self.hud.update_engine_state(st)
        if self.overlay:
            self.overlay.set_driving_state(bool(st.get("active")), bool(st.get("paused_takeover")))
        return False

    def _on_annotations(self, shapes: List[Dict[str, Any]]) -> bool:
        if self.overlay:
            self.overlay.set_annotations(shapes)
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
        return False

    def _handle_submit(self, text: str) -> None:
        self.engine.start_task(text)

    def _handle_mic_toggle(self) -> None:
        if self.voice.is_listening:
            self.voice.stop_listening()
            if self.hud:
                self.hud.set_mic_state(False, 0.0)
            return

        if self.hud:
            self.hud.set_mic_state(True, 0.1)
            self.hud._status_lbl.set_text("Listening… speak naturally (auto-sends on pause)")

        self.voice.start_listening(
            on_level=lambda lv: GLib.idle_add(self._set_mic_ui, True, lv),
            on_transcript=lambda txt: GLib.idle_add(self._on_voice_transcript, txt),
            on_done=lambda: GLib.idle_add(self._set_mic_ui, False, 0.0),
        )

    def _set_mic_ui(self, listening: bool, lv: float) -> bool:
        if self.hud:
            self.hud.set_mic_state(listening, lv)
        return False

    def _on_voice_transcript(self, txt: str) -> bool:
        if self.hud:
            self.hud._status_lbl.set_text(f"Heard: {txt[:70]}")
        self.engine.start_task(txt)
        return False

    def _handle_stop(self) -> None:
        self.voice.stop_listening()
        self.voice.stop_speaking()
        self.engine.stop(reason="Stopped by user")

    def _handle_resume(self) -> None:
        self.engine.resume_after_takeover()

    def _handle_confirm(self, approved: bool) -> None:
        self.engine.resolve_confirmation(approved)

    def _handle_settings_change(self, updates: Dict[str, Any]) -> None:
        self.cfg = save_config({**self.cfg, **updates})
        self.engine.update_config(updates)
        self.theme = load_os_theme(self.cfg)
        if self.overlay:
            self.overlay.set_theme(self.theme)
        if self.hud:
            self.hud.apply_theme(self.theme, self.cfg)

    def _handle_clear_annotations(self) -> None:
        if self.overlay:
            self.overlay.set_annotations([])

    def dispatch_command(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        action = str(cmd.get("action") or "status").strip().lower()

        if action == "health":
            st = self.engine.get_status()
            return {
                "ok": True,
                "service": "awnix-aitherdive",
                "version": __version__,
                "port": HTTP_PORT,
                "uptime_s": round(time.time() - self._started_at, 1),
                "os_preset": self.theme.get("preset"),
                "os_brand": self.theme.get("brand_name"),
                "accent": self.theme.get("accent"),
                "vision_url": st.get("vision_url"),
                "vision_model": st.get("vision_model"),
            }

        if action == "status":
            st = self.engine.get_status()
            st.update({
                "ok": True,
                "version": __version__,
                "hud_visible": bool(self.hud and self.hud.get_visible()),
                "os_preset": self.theme.get("preset"),
                "os_brand": self.theme.get("brand_name"),
                "accent": self.theme.get("accent"),
                "config": dict(self.cfg),
            })
            return st

        if action == "toggle":
            def _do() -> bool:
                if not self.hud:
                    return False
                if self.engine.get_status().get("active"):
                    # AitherDive Ctrl+Space while active = instant stop!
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
            if not goal:
                GLib.idle_add(lambda: (self._handle_settings_change({"mode": mode}), self.hud.show_and_focus() if self.hud else None, False)[2])
                return {"ok": True, "action": action, "hud": "opened"}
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
            GLib.idle_add(self._handle_stop)
            return {"ok": True, "action": "stop"}

        if action == "voice":
            GLib.idle_add(lambda: (self.hud.present() if self.hud else None, self._handle_mic_toggle(), False)[2])
            return {"ok": True, "action": "voice"}

        if action == "settings":
            updates = cmd.get("updates") if isinstance(cmd.get("updates"), dict) else {}
            if updates:
                GLib.idle_add(self._handle_settings_change, updates)
            return {"ok": True, "config": {**self.cfg, **updates}}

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

        threading.Thread(target=_accept_loop, name="aitherdive-sock", daemon=True).start()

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
                self.end_headers()
                self.wfile.write(body)

            def do_OPTIONS(self) -> None:
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.end_headers()

            def do_GET(self) -> None:
                p = self.path.split("?", 1)[0].rstrip("/") or "/health"
                if p == "/health":
                    self._send(200, daemon.dispatch_command({"action": "health"}))
                elif p == "/status":
                    self._send(200, daemon.dispatch_command({"action": "status"}))
                elif p == "/settings":
                    self._send(200, daemon.dispatch_command({"action": "settings"}))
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
                action = p or str(data.get("action") or "status")
                if action == "settings" and "updates" not in data:
                    data = {"action": "settings", "updates": data}
                else:
                    data["action"] = action
                res = daemon.dispatch_command(data)
                self._send(200 if res.get("ok") else 400, res)

        srv = ThreadingHTTPServer((HTTP_HOST, HTTP_PORT), Handler)
        self._http_server = srv
        threading.Thread(target=srv.serve_forever, name="aitherdive-http", daemon=True).start()

    def run(self) -> int:
        PID_PATH.write_text(f"{os.getpid()}\n", encoding="utf-8")
        app = Gtk.Application(application_id="com.aitherium.awnix.aitherdive")

        def _on_activate(_app: Gtk.Application) -> None:
            app.hold()  # Stay pre-warmed even when HUD is hidden
            self._build_ui()
            self._start_unix_socket()
            self._start_http_server()

        app.connect("activate", _on_activate)

        def _shutdown(*_a: Any) -> bool:
            self._stop.set()
            self.engine.stop(reason="Daemon shutdown")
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
        return app.run(None)
