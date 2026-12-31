"""Unit tests for awdive v1.2 P1: multi-monitor coordinates, per-monitor overlays, and streaming WebSocket ASR."""
from __future__ import annotations

import array
import inspect
import json
import math
import os
import struct
import sys
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from unittest import mock

try:
    import cairo
except ImportError:
    cairo = None  # type: ignore[assignment]

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
from _pkg_isolation import ensure_worktree_pkg  # noqa: E402

ensure_worktree_pkg()

from awdive import overlay_hud, voice_io, wayland_input


def _make_pcm_chunk(amplitude: int, duration_s: float = 0.1, sample_rate: int = 16000) -> bytes:
    """Generate a synthetic s16le mono PCM sine wave (or silence when amplitude=0)."""
    n = int(sample_rate * duration_s)
    if amplitude <= 0:
        return b"\x00\x00" * n
    samples = array.array(
        "h",
        (int(amplitude * math.sin(2.0 * math.pi * 440.0 * i / sample_rate)) for i in range(n)),
    )
    return samples.tobytes()


class _FakeStdout:
    def __init__(self, chunks: List[bytes], delay_s: float = 0.0) -> None:
        self._chunks = list(chunks)
        self._delay_s = delay_s
        self._idx = 0
        self._closed = False
        self._lock = threading.Lock()

    def read(self, _n: int = -1) -> bytes:
        if self._delay_s > 0:
            time.sleep(self._delay_s)
        with self._lock:
            if self._closed or self._idx >= len(self._chunks):
                return b""
            data = self._chunks[self._idx]
            self._idx += 1
            return data

    def close(self) -> None:
        with self._lock:
            self._closed = True


class _FakeProc:
    def __init__(self, chunks: Optional[List[bytes]] = None, delay_s: float = 0.0) -> None:
        self.stdout = _FakeStdout(chunks or [], delay_s=delay_s) if chunks is not None else None
        self.terminated = False
        self._rc: Optional[int] = None

    def poll(self) -> Optional[int]:
        return self._rc

    def terminate(self) -> None:
        self.terminated = True
        self._rc = -15
        if self.stdout is not None:
            self.stdout.close()

    def kill(self) -> None:
        self._rc = -9
        if self.stdout is not None:
            self.stdout.close()

    def wait(self, timeout: Optional[float] = None) -> int:
        if self._rc is None:
            self._rc = 0
        return self._rc


class _FakeSocket:
    """Captures raw Wayland wire messages sent by WaylandVirtualInput."""

    def __init__(self) -> None:
        self.sent: List[bytes] = []

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)

    def setblocking(self, _flag: bool) -> None:
        pass

    def settimeout(self, _t: float) -> None:
        pass

    def recv(self, _n: int) -> bytes:
        raise BlockingIOError()

    def close(self) -> None:
        pass


class _FakeRect:
    def __init__(self, x: int, y: int, width: int, height: int) -> None:
        self.x = x
        self.y = y
        self.width = width
        self.height = height


class _FakeGdkMonitor:
    """Duck-typed Gdk.Monitor supporting geometry, notify::geometry, and invalidate signals."""

    def __init__(self, name: str, x: int, y: int, width: int, height: int) -> None:
        self.name = name
        self._geo = _FakeRect(x, y, width, height)
        self._next_sig = 1
        self._handlers: Dict[int, Tuple[str, Callable[..., Any]]] = {}

    def get_connector(self) -> str:
        return self.name

    def get_geometry(self) -> _FakeRect:
        return self._geo

    def connect(self, signal_name: str, callback: Callable[..., Any]) -> int:
        sid = self._next_sig
        self._next_sig += 1
        self._handlers[sid] = (signal_name, callback)
        return sid

    def disconnect(self, sig_id: int) -> None:
        self._handlers.pop(sig_id, None)

    def set_geometry(self, x: int, y: int, width: int, height: int) -> None:
        self._geo = _FakeRect(x, y, width, height)
        for sig, cb in list(self._handlers.values()):
            if sig == "notify::geometry":
                cb(self)

    def emit_invalidate(self) -> None:
        for sig, cb in list(self._handlers.values()):
            if sig == "invalidate":
                cb(self)


class _FakeMonitorListModel:
    """Duck-typed Gio.ListModel of Gdk.Monitor objects emitting items-changed."""

    def __init__(self, monitors: List[_FakeGdkMonitor]) -> None:
        self._monitors = list(monitors)
        self._next_sig = 1
        self._handlers: Dict[int, Tuple[str, Callable[..., Any]]] = {}

    def get_n_items(self) -> int:
        return len(self._monitors)

    def get_item(self, idx: int) -> Optional[_FakeGdkMonitor]:
        if 0 <= idx < len(self._monitors):
            return self._monitors[idx]
        return None

    def connect(self, signal_name: str, callback: Callable[..., Any]) -> int:
        sid = self._next_sig
        self._next_sig += 1
        self._handlers[sid] = (signal_name, callback)
        return sid

    def disconnect(self, sig_id: int) -> None:
        self._handlers.pop(sig_id, None)

    def add_monitor(self, mon: _FakeGdkMonitor) -> None:
        pos = len(self._monitors)
        self._monitors.append(mon)
        self._emit_items_changed(pos, 0, 1)

    def remove_monitor(self, mon: _FakeGdkMonitor) -> None:
        pos = self._monitors.index(mon)
        self._monitors.pop(pos)
        self._emit_items_changed(pos, 1, 0)

    def _emit_items_changed(self, pos: int, removed: int, added: int) -> None:
        for sig, cb in list(self._handlers.values()):
            if sig == "items-changed":
                cb(self, pos, removed, added)


class _FakeDisplay:
    def __init__(self, model: _FakeMonitorListModel) -> None:
        self._model = model

    def get_monitors(self) -> _FakeMonitorListModel:
        return self._model


class _FakeOverlayWindow:
    """Records all calls delegated from MultiMonitorOverlay."""

    def __init__(
        self,
        theme: Dict[str, Any],
        *,
        monitor: Optional[Any] = None,
        monitor_origin: Optional[Tuple[int, int]] = None,
        monitor_size: Optional[Tuple[int, int]] = None,
    ) -> None:
        self.theme = theme
        self.monitor = monitor
        self.origin = monitor_origin or (0, 0)
        self.size = monitor_size or (1920, 1080)
        self.active = False
        self.paused = False
        self.annotations: List[Dict[str, Any]] = []
        self.ripples: List[Tuple[int, int, str]] = []
        self.cursor_aura: Optional[Tuple[int, int, bool]] = None
        self.hidden_calls = 0
        self.closed = False
        self._visible = False

    def set_monitor_geometry(self, x: int, y: int, w: int = 0, h: int = 0) -> None:
        self.origin = (x, y)
        if w > 0 and h > 0:
            self.size = (w, h)

    def to_local(self, lx: float, ly: float) -> Tuple[float, float]:
        return overlay_hud.translate_point_to_monitor(lx, ly, self.origin[0], self.origin[1])

    def set_theme(self, theme: Dict[str, Any]) -> None:
        self.theme = theme

    def set_driving_state(self, active: bool, paused: bool = False) -> None:
        self.active = active
        self.paused = paused
        self._visible = bool(active or paused or self.annotations or self.ripples or (self.cursor_aura and self.cursor_aura[2]))

    def set_annotations(self, shapes: List[Dict[str, Any]]) -> None:
        self.annotations = list(shapes)
        if shapes:
            self._visible = True

    def add_ripple(self, lx: int, ly: int, label: str = "") -> None:
        self.ripples.append((lx, ly, label))
        self._visible = True

    def set_cursor_aura(self, lx: int, ly: int, visible: bool) -> None:
        self.cursor_aura = (lx, ly, visible)
        if visible:
            self._visible = True

    def hide(self) -> None:
        self.hidden_calls += 1
        self._visible = False

    def get_visible(self) -> bool:
        return self._visible

    def close(self) -> None:
        self.closed = True


def _decode_motion_absolute(wire_bytes: bytes) -> Tuple[int, int, int, int, int]:
    """Decode (time_ms, rel_x, rel_y, x_extent, y_extent) from first zwlr_virtual_pointer motion_absolute."""
    _obj, sz_op = struct.unpack_from("<II", wire_bytes, 0)
    op = sz_op & 0xFFFF
    assert op == 1, f"expected motion_absolute opcode 1, got {op}"
    return struct.unpack_from("<IIIII", wire_bytes, 8)


class TestMultiMonitorWaylandCoordinates(unittest.TestCase):
    def test_get_all_monitors_filters_disabled_and_falls_back(self) -> None:
        mons = [
            {"name": "eDP-1", "x": 0, "y": 0, "width": 2560, "height": 1600, "scale": 1.6, "focused": True},
            {"name": "DP-1", "x": 1600, "y": 0, "width": 1920, "height": 1080, "scale": 1.0, "disabled": False},
            {"name": "HDMI-A-1", "x": 3520, "y": 0, "width": 1920, "height": 1080, "scale": 1.0, "disabled": True},
        ]
        with mock.patch.object(wayland_input, "hyprctl", return_value=json.dumps(mons)):
            res = wayland_input.get_all_monitors()
        self.assertEqual([m["name"] for m in res], ["eDP-1", "DP-1"])

        with mock.patch.object(wayland_input, "hyprctl", return_value=""):
            fb = wayland_input.get_all_monitors()
        self.assertEqual(len(fb), 1)
        self.assertEqual(fb[0]["name"], "eDP-1")

    def test_virtual_desktop_bounds_single_scaled_negative_and_rotated(self) -> None:
        # Single monitor preserves exact logical bounds
        single = [{"name": "eDP-1", "x": 0, "y": 0, "width": 1920, "height": 1080, "scale": 1.0, "focused": True}]
        self.assertEqual(wayland_input.virtual_desktop_bounds(single), (0, 0, 1920, 1080))

        # Negative left monitor + scaled center + rotated right portrait monitor
        multi = [
            {"name": "DP-LEFT", "x": -1920, "y": 0, "width": 1920, "height": 1080, "scale": 1.0},
            {"name": "eDP-1", "x": 0, "y": 0, "width": 2560, "height": 1600, "scale": 1.6, "focused": True},
            {"name": "DP-VERT", "x": 1600, "y": -400, "width": 1920, "height": 1080, "scale": 1.0, "transform": 1},
        ]
        # DP-LEFT: [-1920, 0] x [0, 1080]
        # eDP-1:   [0, 1600] x [0, 1000]
        # DP-VERT: [1600, 2680] x [-400, 1520] (rotated: logical 1080x1920)
        # Union: min_x=-1920, min_y=-400, max_x=2680 (w=4600), max_y=1520 (h=1920)
        self.assertEqual(wayland_input.virtual_desktop_bounds(multi), (-1920, -400, 4600, 1920))

    def test_norm_to_logical_single_named_and_span_all(self) -> None:
        mons = [
            {"name": "DP-1", "x": -1920, "y": 0, "width": 1920, "height": 1080, "scale": 1.0, "focused": False},
            {"name": "eDP-1", "x": 0, "y": 0, "width": 2560, "height": 1600, "scale": 1.6, "focused": True},
        ]
        inp = wayland_input.WaylandVirtualInput()
        with mock.patch.object(wayland_input, "hyprctl", return_value=json.dumps(mons)):
            # Default backwards-compatible behavior: focused monitor (eDP-1: 0,0 1600x1000)
            self.assertEqual(inp.norm_to_logical(500, 500), (800, 500))
            # Specific monitor DP-1 (-1920, 0, 1920x1080)
            self.assertEqual(inp.norm_to_logical(500, 500, monitor_name="DP-1"), (-960, 540))
            self.assertEqual(inp.norm_to_logical(0, 0, monitor_name="DP-1"), (-1920, 0))
            # Span all monitors: union (-1920, 0, 3520, 1080)
            self.assertEqual(inp.norm_to_logical(0, 0, span_all_monitors=True), (-1920, 0))
            self.assertEqual(inp.norm_to_logical(500, 500, span_all_monitors=True), (-160, 540))
            self.assertEqual(inp.norm_to_logical(1000, 1000, span_all_monitors=True), (1600, 1080))

    def test_move_raw_wire_coords_single_vs_multimonitor(self) -> None:
        # 1. Single monitor preserves exact legacy motion_absolute extent
        single = [{"name": "eDP-1", "x": 0, "y": 0, "width": 1920, "height": 1080, "scale": 1.0, "focused": True}]
        inp = wayland_input.WaylandVirtualInput()
        sock = _FakeSocket()
        inp._sock = sock  # type: ignore[assignment]
        inp._connected = True
        inp._vp_id = 10

        with mock.patch.object(wayland_input, "hyprctl", return_value=json.dumps(single)):
            pos = inp._move_raw(960, 540)
        self.assertEqual(pos, (960, 540))
        _t, rx, ry, vw, vh = _decode_motion_absolute(sock.sent[-1])
        self.assertEqual((rx, ry, vw, vh), (960, 540, 1920, 1080))

        # 2. Dual monitors with negative origin: [-1920..0] (DP-1) and [0..1920] (eDP-1, focused)
        dual = [
            {"name": "DP-1", "x": -1920, "y": 0, "width": 1920, "height": 1080, "scale": 1.0, "focused": False},
            {"name": "eDP-1", "x": 0, "y": 0, "width": 1920, "height": 1080, "scale": 1.0, "focused": True},
        ]
        with mock.patch.object(wayland_input, "hyprctl", return_value=json.dumps(dual)):
            # Default: clamps to focused eDP-1 (0..1919), maps against full 3840 virtual width
            pos_focus = inp._move_raw(960, 540)
            self.assertEqual(pos_focus, (960, 540))
            _t, rx, ry, vw, vh = _decode_motion_absolute(sock.sent[-1])
            self.assertEqual((rx, ry, vw, vh), (2880, 540, 3840, 1080))

            # Explicit monitor_name="DP-1": reaches negative logical x=-1000 cleanly
            pos_dp1 = inp._move_raw(-1000, 300, monitor_name="DP-1")
            self.assertEqual(pos_dp1, (-1000, 300))
            _t, rx, ry, vw, vh = _decode_motion_absolute(sock.sent[-1])
            self.assertEqual((rx, ry, vw, vh), (920, 300, 3840, 1080))

            # span_all_monitors=True: reaches any coordinate across full union
            pos_span = inp._move_raw(-1900, 100, span_all_monitors=True)
            self.assertEqual(pos_span, (-1900, 100))
            _t, rx, ry, vw, vh = _decode_motion_absolute(sock.sent[-1])
            self.assertEqual((rx, ry, vw, vh), (20, 100, 3840, 1080))

            # Clamps outside union cleanly
            pos_clamp = inp._move_raw(9999, 9999, span_all_monitors=True)
            self.assertEqual(pos_clamp, (1919, 1079))
            _t, rx, ry, vw, vh = _decode_motion_absolute(sock.sent[-1])
            self.assertEqual((rx, ry, vw, vh), (3839, 1079, 3840, 1080))


class TestMultiMonitorOverlay(unittest.TestCase):
    def test_api_parity_with_annotation_overlay_window(self) -> None:
        python_methods = (
            "set_theme",
            "set_driving_state",
            "set_annotations",
            "add_ripple",
            "set_cursor_aura",
        )
        for name in python_methods:
            with self.subTest(method=name):
                self.assertTrue(hasattr(overlay_hud.AnnotationOverlayWindow, name))
                self.assertTrue(hasattr(overlay_hud.MultiMonitorOverlay, name))
                self.assertTrue(callable(getattr(overlay_hud.MultiMonitorOverlay, name)))
                sig_single = list(inspect.signature(getattr(overlay_hud.AnnotationOverlayWindow, name)).parameters)[1:]
                sig_multi = list(inspect.signature(getattr(overlay_hud.MultiMonitorOverlay, name)).parameters)[1:]
                self.assertEqual(sig_single, sig_multi)
        # hide() is inherited from Gtk.Window (GI wrapper); ensure both expose callable zero-arg hide()
        self.assertTrue(callable(getattr(overlay_hud.AnnotationOverlayWindow, "hide", None)))
        self.assertTrue(callable(getattr(overlay_hud.MultiMonitorOverlay, "hide", None)))
        self.assertEqual(list(inspect.signature(overlay_hud.MultiMonitorOverlay.hide).parameters), ["self"])

    def test_coordinate_translation_and_intersection_helpers(self) -> None:
        self.assertEqual(overlay_hud.translate_point_to_monitor(2400, 520, 1920, 0), (480.0, 520.0))
        self.assertEqual(overlay_hud.translate_point_to_monitor(-960, 540, -1920, 0), (960.0, 540.0))

        arrow = {"kind": "arrow", "lx": 1800, "ly": 400, "lx2": 2100, "ly2": 600, "label": "Drag here"}
        shifted = overlay_hud.translate_shape_to_monitor(arrow, 1920, 0)
        self.assertEqual((shifted["lx"], shifted["ly"], shifted["lx2"], shifted["ly2"]), (-120.0, 400.0, 180.0, 600.0))
        # Original shape dict must not be mutated
        self.assertEqual(arrow["lx"], 1800)

        # Cross-monitor arrow intersects BOTH monitor 1 (0..1920) and monitor 2 (1920..3840)
        self.assertTrue(overlay_hud.shape_intersects_monitor(arrow, 0, 0, 1920, 1080))
        self.assertTrue(overlay_hud.shape_intersects_monitor(arrow, 1920, 0, 1920, 1080))

        # Circle far on monitor 2 does NOT intersect monitor 1
        c2 = {"kind": "circle", "lx": 2800, "ly": 500, "r": 28}
        self.assertFalse(overlay_hud.shape_intersects_monitor(c2, 0, 0, 1920, 1080))
        self.assertTrue(overlay_hud.shape_intersects_monitor(c2, 1920, 0, 1920, 1080))

    def test_multimonitor_overlay_delegation_and_hotplug(self) -> None:
        mon1 = _FakeGdkMonitor("DP-1", 0, 0, 1920, 1080)
        mon2 = _FakeGdkMonitor("DP-2", 1920, 0, 1920, 1080)
        model = _FakeMonitorListModel([mon1, mon2])
        display = _FakeDisplay(model)
        theme = {"accent": "#10b981", "accent_rgb": (0.06, 0.72, 0.50)}

        ctrl = overlay_hud.MultiMonitorOverlay(
            theme,
            display=display,
            window_factory=_FakeOverlayWindow,
        )
        self.assertEqual(len(ctrl.windows), 2)
        w1, w2 = ctrl._windows[mon1], ctrl._windows[mon2]
        self.assertEqual(w1.origin, (0, 0))
        self.assertEqual(w2.origin, (1920, 0))
        self.assertIs(w1.monitor, mon1)
        self.assertIs(w2.monitor, mon2)

        # Theme & driving state broadcast to every monitor
        new_theme = {"accent": "#00e5ff"}
        ctrl.set_theme(new_theme)
        self.assertIs(w1.theme, new_theme)
        self.assertIs(w2.theme, new_theme)

        ctrl.set_driving_state(True, False)
        self.assertTrue(w1.active and w2.active)
        self.assertFalse(w1.paused or w2.paused)

        # Cursor aura activates only on the monitor containing the cursor
        ctrl.set_cursor_aura(2500, 500, True)
        self.assertEqual(w1.cursor_aura, (2500, 500, False))
        self.assertEqual(w2.cursor_aura, (2500, 500, True))
        self.assertEqual(w2.to_local(2500, 500), (580.0, 500.0))

        # Ripple routes to target monitor
        ctrl.add_ripple(2600, 400, "Click")
        self.assertEqual(w1.ripples, [])
        self.assertEqual(w2.ripples, [(2600, 400, "Click")])

        # Annotations route per-monitor, and cross-monitor arrows go to both
        shapes = [
            {"kind": "circle", "lx": 400, "ly": 300, "r": 25},
            {"kind": "box", "lx": 2800, "ly": 600, "lw": 100, "lh": 40},
            {"kind": "arrow", "lx": 1850, "ly": 500, "lx2": 2050, "ly2": 500},
        ]
        ctrl.set_annotations(shapes)
        self.assertEqual([s["kind"] for s in w1.annotations], ["circle", "arrow"])
        self.assertEqual([s["kind"] for s in w2.annotations], ["box", "arrow"])

        # Dynamic hotplug ADD: new monitor immediately receives active driving state + matching annotations
        mon3 = _FakeGdkMonitor("DP-3", -1920, 0, 1920, 1080)
        model.add_monitor(mon3)
        self.assertEqual(len(ctrl.windows), 3)
        w3 = ctrl._windows[mon3]
        self.assertEqual(w3.origin, (-1920, 0))
        self.assertTrue(w3.active)

        # Geometry update via notify::geometry updates window offset
        mon3.set_geometry(-2560, 100, 2560, 1440)
        self.assertEqual(w3.origin, (-2560, 100))
        self.assertEqual(w3.size, (2560, 1440))
        self.assertEqual(w3.to_local(-1560, 400), (1000.0, 300.0))

        # Dynamic hotplug REMOVE: stale monitor window is hidden, closed, and removed
        model.remove_monitor(mon2)
        self.assertEqual(len(ctrl.windows), 2)
        self.assertNotIn(mon2, ctrl._windows)
        self.assertTrue(w2.closed)
        self.assertGreaterEqual(w2.hidden_calls, 1)

        # Clear annotations & hide propagate to all remaining windows
        ctrl.set_annotations([])
        self.assertEqual(w1.annotations, [])
        self.assertEqual(w3.annotations, [])
        ctrl.hide()
        self.assertGreaterEqual(w1.hidden_calls, 1)
        self.assertGreaterEqual(w3.hidden_calls, 1)
        ctrl.close()
        self.assertEqual(len(ctrl.windows), 0)

    @unittest.skipIf(cairo is None, "pycairo not installed in headless environment")
    def test_annotation_overlay_cairo_draw_translates_global_coords(self) -> None:
        # Exercise AnnotationOverlayWindow._on_draw and _apply_click_through directly on an
        # offscreen Cairo ImageSurface without requiring a live compositor, proving monitor-local
        # coordinate translation and empty cairo.Region() click-through setup.
        installed_regions: List[Any] = []

        class _FakeSurface:
            def set_input_region(self, reg: Any) -> None:
                installed_regions.append(reg)

        class _DrawHarness:
            _theme = {
                "accent_rgb": (0.063, 0.725, 0.506),
                "accent_alt_rgb": (0.976, 0.451, 0.086),
                "warn_rgb": (0.96, 0.62, 0.04),
            }
            _mon_x = 1920
            _mon_y = 100
            _mon_w = 640
            _mon_h = 480
            _active_border = True
            _paused_border = False
            _t0 = time.monotonic() - 1.0
            _cursor_aura = (2120, 300)  # monitor-local (200, 200)
            _ripples = [{"x": 2220, "y": 350, "label": "Click", "born": time.monotonic() - 0.1}]
            _shapes = [
                {"kind": "circle", "lx": 2240, "ly": 340, "r": 24, "label": "Target"},
                {"kind": "box", "lx": 2020, "ly": 220, "lw": 80, "lh": 40, "label": "Box"},
                {"kind": "arrow", "lx": 1950, "ly": 150, "lx2": 2100, "ly2": 260, "label": "Go"},
                {"kind": "text", "lx": 2240, "ly": 450, "label": "Step 1"},
            ]

            to_local = overlay_hud.AnnotationOverlayWindow.to_local
            _draw_label_pill = overlay_hud.AnnotationOverlayWindow._draw_label_pill

            def get_surface(self) -> _FakeSurface:
                return _FakeSurface()

        harness = _DrawHarness()
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 640, 480)
        cr = cairo.Context(surf)
        overlay_hud.AnnotationOverlayWindow._on_draw(harness, None, cr, 640, 480)  # type: ignore[arg-type]

        # Verify pixels were actually drawn around local (200, 200) where cursor aura landed
        buf = bytes(surf.get_data())
        stride = surf.get_stride()
        non_zero = False
        for py in range(190, 211):
            row_start = py * stride + 190 * 4
            if any(buf[row_start : row_start + 21 * 4]):
                non_zero = True
                break
        self.assertTrue(non_zero, "Expected cursor aura to render at monitor-local (200, 200)")

        overlay_hud.AnnotationOverlayWindow._apply_click_through(harness)  # type: ignore[arg-type]
        self.assertEqual(len(installed_regions), 1)
        self.assertTrue(installed_regions[0].is_empty())


class TestLowLatencyStreamingASR(unittest.TestCase):
    def test_default_cadence_and_frame_constants(self) -> None:
        self.assertAlmostEqual(voice_io.DEFAULT_PARTIAL_INTERVAL_S, 0.45, places=3)
        self.assertEqual(voice_io.CHUNK_BYTES, 3200)        # 100ms RMS ticks for <100ms barge-in
        self.assertEqual(voice_io.STREAM_FRAME_BYTES, 8000) # 250ms PCM frames for WS streaming
        sig = inspect.signature(voice_io.VoiceIO.start_listening)
        self.assertAlmostEqual(sig.parameters["partial_interval_s"].default, 0.45, places=3)

    def test_tuned_045s_partial_cadence_and_100ms_barge_in(self) -> None:
        # 1.6s speech (16 chunks @ 100ms) + 0.6s silence (6 chunks @ 100ms)
        speech = _make_pcm_chunk(amplitude=6500, duration_s=0.1)
        silence = _make_pcm_chunk(amplitude=0, duration_s=0.1)
        fake_rec = _FakeProc(chunks=[speech] * 16 + [silence] * 6, delay_s=0.012)
        fake_tts = _FakeProc()

        vio = voice_io.VoiceIO(
            "http://127.0.0.1:10004/v1/audio/transcriptions",
            "http://127.0.0.1:10004/v1/audio/speech",
            stt_ws_url="",  # explicit HTTP mode
        )
        with vio._lock:
            vio._tts_proc = fake_tts
            vio._speaking = True

        partial_responses = [
            "open aether",
            "open awdive now",
            "open awdive settings",
            "open awdive settings please",
        ]
        call_n = {"i": 0}

        def fake_transcribe(_wav: bytes, *, timeout: float = 20.0) -> str:
            idx = call_n["i"]
            call_n["i"] += 1
            return voice_io._polish_transcript(partial_responses[min(idx, len(partial_responses) - 1)])

        levels: List[float] = []
        partials: List[str] = []
        finals: List[str] = []
        barge_tick_index: List[int] = []
        done_ev = threading.Event()

        with mock.patch.object(voice_io.shutil, "which", return_value="/usr/bin/pw-record"), \
             mock.patch.object(voice_io.subprocess, "Popen", return_value=fake_rec), \
             mock.patch.object(vio, "transcribe_wav", side_effect=fake_transcribe):
            ok = vio.start_listening(
                on_level=levels.append,
                on_transcript=finals.append,
                on_done=done_ev.set,
                on_partial_transcript=partials.append,
                on_barge_in=lambda: barge_tick_index.append(len(levels)),
                auto_stop_silence_s=0.5,
            )
            self.assertTrue(ok)
            self.assertTrue(done_ev.wait(timeout=5.0))

        # Barge-in fired on the very first 100ms speech chunk!
        self.assertEqual(barge_tick_index, [1])
        self.assertTrue(fake_tts.terminated)
        # 1.6s of speech at default 0.45s cadence should dispatch >= 3 partials (at 0.5s, 1.0s, 1.5s)
        self.assertGreaterEqual(len(partials), 3)
        self.assertEqual(vio.last_stt_transport, "http")
        self.assertTrue(bool(finals))

    def test_live_websocket_streaming_250ms_frames_and_env_config(self) -> None:
        from websockets.sync.server import serve

        received_frames: List[bytes] = []
        eof_seen = threading.Event()

        def ws_handler(ws: Any) -> None:
            idx = 0
            for msg in ws:
                if isinstance(msg, bytes):
                    received_frames.append(msg)
                    idx += 1
                    if idx == 1:
                        ws.send(json.dumps({"type": "partial", "partial": "open aether dive"}))
                    elif idx == 2:
                        ws.send(json.dumps({"type": "partial", "partial": "open awdive settings"}))
                else:
                    payload = json.loads(msg)
                    if payload.get("type") == "eof" or payload.get("eof"):
                        eof_seen.set()
                        ws.send(json.dumps({"type": "final", "is_final": True, "text": "open aether dive settings now"}))
                        break

        with serve(ws_handler, "127.0.0.1", 0) as server:
            port = server.socket.getsockname()[1]
            serve_thread = threading.Thread(target=server.serve_forever, daemon=True)
            serve_thread.start()
            try:
                ws_url = f"ws://127.0.0.1:{port}"
                # 1.0s speech (10 x 100ms = 32000 bytes -> 4 x 8000-byte 250ms frames) + 0.5s silence (16000 bytes -> 2 frames)
                speech = _make_pcm_chunk(amplitude=6000, duration_s=0.1)
                silence = _make_pcm_chunk(amplitude=0, duration_s=0.1)
                fake_rec = _FakeProc(chunks=[speech] * 10 + [silence] * 5, delay_s=0.008)

                partials: List[str] = []
                finals: List[str] = []
                done_ev = threading.Event()
                http_calls: List[int] = []

                with mock.patch.dict(os.environ, {"AWDIVE_STT_WS_URL": ws_url}, clear=False):
                    vio = voice_io.VoiceIO(
                        "http://127.0.0.1:10004/v1/audio/transcriptions",
                        "http://127.0.0.1:10004/v1/audio/speech",
                    )
                    self.assertEqual(vio.stt_ws_url, ws_url)

                    with mock.patch.object(voice_io.shutil, "which", return_value="/usr/bin/pw-record"), \
                         mock.patch.object(voice_io.subprocess, "Popen", return_value=fake_rec), \
                         mock.patch.object(vio, "transcribe_wav", side_effect=lambda *_a, **_k: (http_calls.append(1), "http")[1]):
                        ok = vio.start_listening(
                            on_level=lambda _lv: None,
                            on_transcript=finals.append,
                            on_done=done_ev.set,
                            on_partial_transcript=partials.append,
                            auto_stop_silence_s=0.45,
                        )
                        self.assertTrue(ok)
                        self.assertTrue(done_ev.wait(timeout=5.0))

                self.assertTrue(eof_seen.is_set())
                # All full frames must be exact 250ms (8000 bytes)
                self.assertGreaterEqual(len(received_frames), 5)
                for frame in received_frames[:-1]:
                    self.assertEqual(len(frame), voice_io.STREAM_FRAME_BYTES)
                self.assertEqual(partials, ["open awdive", "open awdive settings", "open awdive settings now"])
                self.assertEqual(finals, ["open awdive settings now"])
                self.assertEqual(http_calls, [])
                self.assertEqual(vio.last_stt_transport, "ws")
            finally:
                server.shutdown()
                serve_thread.join(timeout=2.0)

    def test_ws_unreachable_falls_back_transparently_to_http(self) -> None:
        speech = _make_pcm_chunk(amplitude=6000, duration_s=0.1)
        silence = _make_pcm_chunk(amplitude=0, duration_s=0.1)
        fake_rec = _FakeProc(chunks=[speech] * 10 + [silence] * 5, delay_s=0.01)

        def failing_connector(_url: str, **_kw: Any) -> Any:
            raise ConnectionRefusedError("ws offline")

        vio = voice_io.VoiceIO(
            "http://127.0.0.1:10004/v1/audio/transcriptions",
            "http://127.0.0.1:10004/v1/audio/speech",
            stt_ws_url="ws://127.0.0.1:19999/stream",
            ws_connector=failing_connector,
        )

        partials: List[str] = []
        finals: List[str] = []
        done_ev = threading.Event()
        responses = ["check aether mesh", "check aether mesh nodes", "check aether mesh nodes now"]
        idx = {"n": 0}

        def fake_http(_wav: bytes, *, timeout: float = 20.0) -> str:
            r = responses[min(idx["n"], len(responses) - 1)]
            idx["n"] += 1
            return voice_io._polish_transcript(r)

        with mock.patch.object(voice_io.shutil, "which", return_value="/usr/bin/pw-record"), \
             mock.patch.object(voice_io.subprocess, "Popen", return_value=fake_rec), \
             mock.patch.object(vio, "transcribe_wav", side_effect=fake_http):
            ok = vio.start_listening(
                on_level=lambda _lv: None,
                on_transcript=finals.append,
                on_done=done_ev.set,
                on_partial_transcript=partials.append,
                auto_stop_silence_s=0.45,
            )
            self.assertTrue(ok)
            self.assertTrue(done_ev.wait(timeout=5.0))

        self.assertEqual(vio.last_stt_transport, "ws->http-fallback")
        self.assertGreaterEqual(len(partials), 1)
        self.assertEqual(finals, ["check AitherMesh nodes now"])

    def test_ws_midstream_drop_falls_back_transparently_without_losing_audio(self) -> None:
        speech = _make_pcm_chunk(amplitude=6000, duration_s=0.1)
        silence = _make_pcm_chunk(amplitude=0, duration_s=0.1)
        fake_rec = _FakeProc(chunks=[speech] * 12 + [silence] * 5, delay_s=0.01)

        class _FlakyWs:
            def __init__(self) -> None:
                self.sends = 0
                self.closed = False
                self._emitted = False

            def send(self, _data: Any) -> None:
                self.sends += 1
                if self.sends >= 2:
                    raise BrokenPipeError("ws dropped mid-stream")

            def recv(self, timeout: float = 0.1) -> Any:
                if not self._emitted:
                    self._emitted = True
                    return json.dumps({"type": "partial", "text": "open aether dive"})
                time.sleep(min(timeout, 0.02))
                raise TimeoutError()

            def close(self) -> None:
                self.closed = True

        flaky = _FlakyWs()
        vio = voice_io.VoiceIO(
            "http://127.0.0.1:10004/v1/audio/transcriptions",
            "http://127.0.0.1:10004/v1/audio/speech",
            stt_ws_url="ws://127.0.0.1:19998/stream",
            ws_connector=lambda _url, **_kw: flaky,
        )

        partials: List[str] = []
        finals: List[str] = []
        http_wav_sizes: List[int] = []
        done_ev = threading.Event()

        def fake_http(wav_bytes: bytes, *, timeout: float = 20.0) -> str:
            http_wav_sizes.append(len(wav_bytes))
            return "open awdive fallback"

        with mock.patch.object(voice_io.shutil, "which", return_value="/usr/bin/pw-record"), \
             mock.patch.object(voice_io.subprocess, "Popen", return_value=fake_rec), \
             mock.patch.object(vio, "transcribe_wav", side_effect=fake_http):
            ok = vio.start_listening(
                on_level=lambda _lv: None,
                on_transcript=finals.append,
                on_done=done_ev.set,
                on_partial_transcript=partials.append,
                auto_stop_silence_s=0.45,
            )
            self.assertTrue(ok)
            self.assertTrue(done_ev.wait(timeout=5.0))

        self.assertTrue(flaky.closed)
        self.assertEqual(vio.last_stt_transport, "ws->http-fallback")
        # Both WS partial and HTTP fallback partial delivered, and full PCM (17 * 3200 = 54400B) reached final HTTP STT
        self.assertIn("open awdive fallback", partials)
        self.assertEqual(finals, ["open awdive fallback"])
        self.assertGreaterEqual(http_wav_sizes[-1], 17 * 3200)


class TestOpenCoreCleanliness(unittest.TestCase):
    def test_no_private_ips_or_user_home_paths(self) -> None:
        cgnat_prefix = ".".join(("100", "64")) + "."
        private_home = str(Path.home())
        targets = [
            Path(wayland_input.__file__),
            Path(overlay_hud.__file__),
            Path(voice_io.__file__),
            Path(__file__),
        ]
        for path in targets:
            src = path.read_text(encoding="utf-8")
            with self.subTest(file=path.name):
                self.assertNotIn(cgnat_prefix, src)
                self.assertNotIn(private_home, src)


if __name__ == "__main__":
    unittest.main()
