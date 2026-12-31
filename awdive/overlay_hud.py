"""GTK4 + Gtk4LayerShell Dual-Layer Visual Engine for awdive.

Layer 1: Full-screen 100% click-through Cairo annotation & active-border overlay
         (circles, boxes, curved arrows, tutor text cards, click ripples, cursor aura).
Layer 2: Top-center Obsidian DarkGlass awdive HUD pill synced live to
         awnix / AitherOS / UprizeOS theme tokens (~/.config/awnix/theme/darkglass-live.json).
"""
from __future__ import annotations

import ctypes
import math
import os
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

os.environ.setdefault("GDK_DISABLE", "vulkan")
os.environ.setdefault("GSK_RENDERER", "cairo")

try:
    ctypes.CDLL("libgtk4-layer-shell.so.0", mode=ctypes.RTLD_GLOBAL)
except OSError:
    pass

try:
    import cairo
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    gi.require_version("Gtk4LayerShell", "1.0")
    from gi.repository import Gdk, GLib, Gtk, Gtk4LayerShell as LayerShell  # noqa: E402

    HAS_GTK = True
except Exception:  # pragma: no cover - headless Linux / non-GTK Python environments
    cairo = None  # type: ignore[assignment]
    gi = None  # type: ignore[assignment]
    Gdk = None  # type: ignore[assignment]
    LayerShell = None  # type: ignore[assignment]
    HAS_GTK = False

    class _HeadlessGLib:
        PRIORITY_DEFAULT = 0

        @staticmethod
        def idle_add(fn: Callable[..., Any], *args: Any) -> int:
            fn(*args)
            return 0

        @staticmethod
        def timeout_add(_ms: int, _fn: Callable[..., Any], *_args: Any) -> int:
            return 0

        @staticmethod
        def source_remove(_source_id: int) -> bool:
            return True

    class _HeadlessWindowBase:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError(
                "GTK4, pycairo, and Gtk4LayerShell are required to open awdive overlay windows"
            )

        def hide(self) -> None:
            return None

        def show(self) -> None:
            return None

        def present(self) -> None:
            return None

    class _HeadlessGtk:
        Window = _HeadlessWindowBase

        @staticmethod
        def init_check() -> bool:
            return False

    GLib = _HeadlessGLib  # type: ignore[assignment]
    Gtk = _HeadlessGtk  # type: ignore[assignment]

from .config import hex_to_rgb01

HUD_MODE_CYCLE: Tuple[str, ...] = ("drive", "guide", "background")
HUD_MODE_META: Dict[str, Tuple[str, str]] = {
    "drive": ("⚡ Drive", "accent"),
    "guide": ("◎ Guide", "guide"),
    "background": ("◌ Background", "background"),
}


def next_hud_mode(current: Optional[str]) -> str:
    """Cycle HUD mode cleanly: drive -> guide -> background -> drive."""
    norm = str(current or "drive").strip().lower()
    try:
        idx = HUD_MODE_CYCLE.index(norm)
    except ValueError:
        return HUD_MODE_CYCLE[0]
    return HUD_MODE_CYCLE[(idx + 1) % len(HUD_MODE_CYCLE)]


def _build_hud_css(theme: Dict[str, Any]) -> bytes:
    accent = str(theme.get("accent") or "#10b981")
    accent_alt = str(theme.get("accent_alt") or "#f97316")
    bg_deep = str(theme.get("bg_deep") or "#090c10")
    bg_base = str(theme.get("bg_base") or "#0c1016")
    fg = str(theme.get("fg") or "#f3f6f9")
    fg_dim = str(theme.get("fg_dim") or "#cbd5e1")
    urgent = str(theme.get("urgent") or "#fb7185")
    warn = str(theme.get("warn") or "#f59e0b")
    ar, ag, ab = hex_to_rgb01(accent)
    a2r, a2g, a2b = hex_to_rgb01(accent_alt)
    dr, dg, db = hex_to_rgb01(bg_deep, (9 / 255.0, 12 / 255.0, 16 / 255.0))
    br, bg_g, bb = hex_to_rgb01(bg_base, (12 / 255.0, 16 / 255.0, 22 / 255.0))
    shell_bg = f"rgba({int(dr*255)}, {int(dg*255)}, {int(db*255)}, 0.94)"
    pop_bg = f"rgba({int(br*255)}, {int(bg_g*255)}, {int(bb*255)}, 0.96)"
    acc_rgba = f"rgba({int(ar*255)}, {int(ag*255)}, {int(ab*255)}, 0.48)"
    acc_soft = f"rgba({int(ar*255)}, {int(ag*255)}, {int(ab*255)}, 0.16)"
    acc_alt_soft = f"rgba({int(a2r*255)}, {int(a2g*255)}, {int(a2b*255)}, 0.22)"

    css = f"""
window, .background {{
    background-color: transparent;
    background: none;
    color: {fg};
    font-family: "Inter", "JetBrains Mono", "Symbols Nerd Font Mono", sans-serif;
}}
.awdive-shell {{
    background: {shell_bg};
    border: 1px solid {acc_rgba};
    border-radius: 18px;
    padding: 8px 12px;
    box-shadow: 0 14px 44px rgba(0, 0, 0, 0.72);
}}
.awdive-shell.active {{
    border: 1.5px solid {accent};
    box-shadow: 0 0 24px {acc_soft}, 0 14px 44px rgba(0, 0, 0, 0.78);
}}
.awdive-shell.paused {{
    border: 1.5px solid {warn};
}}
.awdive-brand {{
    background: {acc_soft};
    color: {accent};
    border: 1px solid {acc_rgba};
    border-radius: 10px;
    padding: 4px 9px;
    font-size: 11px;
    font-weight: 800;
    letter-spacing: 0.7px;
}}
.awdive-entry {{
    background: rgba(255, 255, 255, 0.05);
    color: {fg};
    border: 1px solid rgba(255, 255, 255, 0.12);
    border-radius: 11px;
    padding: 6px 11px;
    min-width: 340px;
    font-size: 13px;
}}
.awdive-entry:focus-within {{
    border-color: {accent};
    background: rgba(255, 255, 255, 0.08);
}}
.awdive-btn {{
    background: rgba(255, 255, 255, 0.06);
    color: {fg_dim};
    border: 1px solid rgba(255, 255, 255, 0.10);
    border-radius: 10px;
    padding: 5px 10px;
    font-size: 11.5px;
    font-weight: 600;
    min-height: 28px;
}}
.awdive-btn:hover {{
    background: rgba(255, 255, 255, 0.12);
    color: {fg};
}}
.awdive-btn.accent {{
    background: {acc_soft};
    color: {accent};
    border-color: {acc_rgba};
}}
.awdive-btn.guide {{
    background: {acc_alt_soft};
    color: {accent_alt};
    border-color: {accent_alt};
}}
.awdive-btn.background {{
    background: rgba(168, 85, 247, 0.20);
    color: #c084fc;
    border-color: rgba(192, 132, 252, 0.72);
}}
.awdive-btn.mic-live {{
    background: rgba(251, 113, 133, 0.25);
    color: {urgent};
    border-color: {urgent};
}}
.awdive-btn.stop {{
    background: rgba(251, 113, 133, 0.16);
    color: {urgent};
    border-color: rgba(251, 113, 133, 0.45);
}}
.awdive-btn.resume {{
    background: rgba(245, 158, 11, 0.20);
    color: {warn};
    border-color: {warn};
}}
.awdive-status-row {{
    margin-top: 5px;
    padding: 0 4px;
}}
.awdive-status-text {{
    color: {fg_dim};
    font-size: 11.5px;
}}
.awdive-hint {{
    color: rgba(203, 213, 225, 0.52);
    font-size: 10.5px;
}}
.awdive-confirm-bar {{
    margin-top: 7px;
    padding: 8px 10px;
    background: rgba(245, 158, 11, 0.13);
    border: 1px solid rgba(245, 158, 11, 0.55);
    border-radius: 12px;
}}
.awdive-confirm-label {{
    color: #fde68a;
    font-size: 12px;
    font-weight: 600;
}}
popover > contents {{
    background: {pop_bg};
    border: 1px solid {acc_rgba};
    border-radius: 12px;
    padding: 10px;
    color: {fg};
}}
"""
    return css.encode("utf-8")


def _rounded_rect(cr: cairo.Context, x: float, y: float, w: float, h: float, r: float) -> None:
    r = max(0.0, min(r, w / 2.0, h / 2.0))
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def translate_point_to_monitor(
    lx: float, ly: float, mon_x: float, mon_y: float
) -> Tuple[float, float]:
    """Translate global logical coordinates (lx, ly) into monitor-local offsets."""
    return (float(lx) - float(mon_x), float(ly) - float(mon_y))


def translate_shape_to_monitor(
    shape: Dict[str, Any], mon_x: float, mon_y: float
) -> Dict[str, Any]:
    """Return a copy of an annotation shape with global logical coordinates shifted to monitor-local."""
    out = dict(shape)
    if out.get("lx") is not None:
        out["lx"] = float(out["lx"]) - float(mon_x)
    if out.get("ly") is not None:
        out["ly"] = float(out["ly"]) - float(mon_y)
    if out.get("lx2") is not None:
        out["lx2"] = float(out["lx2"]) - float(mon_x)
    if out.get("ly2") is not None:
        out["ly2"] = float(out["ly2"]) - float(mon_y)
    return out


def point_in_monitor(
    lx: float,
    ly: float,
    mon_x: float,
    mon_y: float,
    mon_w: float,
    mon_h: float,
    margin: float = 0.0,
) -> bool:
    """Return True if global logical point (lx, ly) falls within the monitor bounds (+ margin)."""
    x = float(lx)
    y = float(ly)
    return (
        (mon_x - margin) <= x <= (mon_x + max(1.0, float(mon_w)) + margin)
        and (mon_y - margin) <= y <= (mon_y + max(1.0, float(mon_h)) + margin)
    )


def shape_intersects_monitor(
    shape: Dict[str, Any],
    mon_x: float,
    mon_y: float,
    mon_w: float,
    mon_h: float,
    margin: float = 120.0,
) -> bool:
    """Return True if an annotation shape's bounding box intersects the monitor (+ margin)."""
    has_x = shape.get("lx") is not None
    has_y = shape.get("ly") is not None
    if not has_x and not has_y:
        return True
    x1 = float(shape["lx"]) if has_x else (mon_x + mon_w / 2.0)
    y1 = float(shape["ly"]) if has_y else (mon_y + mon_h / 2.0)
    kind = str(shape.get("kind") or "circle").lower()

    if kind == "arrow" or (shape.get("lx2") is not None or shape.get("ly2") is not None):
        x2 = float(shape.get("lx2", x1 + 90.0))
        y2 = float(shape.get("ly2", y1 + 40.0))
        min_x, max_x = min(x1, x2), max(x1, x2)
        min_y, max_y = min(y1, y2), max(y1, y2)
    elif kind == "box":
        half_w = max(24.0, float(shape.get("lw") or 120.0)) / 2.0
        half_h = max(20.0, float(shape.get("lh") or 48.0)) / 2.0
        min_x, max_x = x1 - half_w, x1 + half_w
        min_y, max_y = y1 - half_h, y1 + half_h
    elif kind == "circle":
        rad = max(16.0, float(shape.get("r") or 28.0)) + 12.0
        min_x, max_x = x1 - rad, x1 + rad
        min_y, max_y = y1 - rad, y1 + rad
    else:
        min_x = max_x = x1
        min_y = max_y = y1

    return not (
        max_x < (mon_x - margin)
        or min_x > (mon_x + max(1.0, float(mon_w)) + margin)
        or max_y < (mon_y - margin)
        or min_y > (mon_y + max(1.0, float(mon_h)) + margin)
    )


def _extract_monitor_geometry(mon: Any) -> Tuple[int, int, int, int]:
    """Read logical (x, y, width, height) from a Gdk.Monitor or duck-typed monitor object."""
    try:
        geo = mon.get_geometry()
        return (
            int(getattr(geo, "x", 0)),
            int(getattr(geo, "y", 0)),
            max(1, int(getattr(geo, "width", 1920))),
            max(1, int(getattr(geo, "height", 1080))),
        )
    except Exception:
        return (0, 0, 1920, 1080)


class AnnotationOverlayWindow(Gtk.Window):
    """Full-screen 100% click-through LayerShell overlay for awdive visuals & screen aura."""

    def __init__(
        self,
        theme: Dict[str, Any],
        *,
        monitor: Optional[Any] = None,
        monitor_origin: Optional[Tuple[int, int]] = None,
        monitor_size: Optional[Tuple[int, int]] = None,
    ) -> None:
        super().__init__()
        self._theme = theme
        self._monitor = monitor
        self._mon_x = 0
        self._mon_y = 0
        self._mon_w = 0
        self._mon_h = 0
        self._mon_sig_ids: List[int] = []
        self._shapes: List[Dict[str, Any]] = []
        self._ripples: List[Dict[str, Any]] = []
        self._active_border = False
        self._paused_border = False
        self._cursor_aura: Optional[Tuple[int, int]] = None
        self._tick_id: int = 0
        self._t0 = time.monotonic()

        self.set_decorated(False)
        self.set_resizable(True)
        self.set_focusable(False)
        self.set_can_target(False)
        self.set_title("AitherOS awdive Overlay")

        if monitor is not None:
            mx, my, mw, mh = _extract_monitor_geometry(monitor)
            self._mon_x, self._mon_y, self._mon_w, self._mon_h = mx, my, mw, mh
        else:
            try:
                from .wayland_input import monitor_logical_bounds
                ox, oy, lw, lh, _sc = monitor_logical_bounds()
                self._mon_x, self._mon_y, self._mon_w, self._mon_h = ox, oy, lw, lh
            except Exception:
                pass

        if monitor_origin is not None:
            self._mon_x, self._mon_y = int(monitor_origin[0]), int(monitor_origin[1])
        if monitor_size is not None:
            self._mon_w, self._mon_h = max(1, int(monitor_size[0])), max(1, int(monitor_size[1]))

        if self._mon_w > 0 and self._mon_h > 0:
            self.set_default_size(self._mon_w, self._mon_h)

        LayerShell.init_for_window(self)
        LayerShell.set_namespace(self, "awdive-overlay")
        LayerShell.set_layer(self, LayerShell.Layer.OVERLAY)
        LayerShell.set_keyboard_mode(self, LayerShell.KeyboardMode.NONE)
        LayerShell.set_exclusive_zone(self, -1)
        if monitor is not None:
            LayerShell.set_monitor(self, monitor)
        for edge in (LayerShell.Edge.TOP, LayerShell.Edge.BOTTOM, LayerShell.Edge.LEFT, LayerShell.Edge.RIGHT):
            LayerShell.set_anchor(self, edge, True)

        self._area = Gtk.DrawingArea()
        self._area.set_hexpand(True)
        self._area.set_vexpand(True)
        self._area.set_can_target(False)
        self._area.set_draw_func(self._on_draw)
        self.set_child(self._area)

        self.connect("map", self._apply_click_through)
        self.connect("realize", self._apply_click_through)
        self.connect("destroy", self._on_destroy)

        if monitor is not None and hasattr(monitor, "connect"):
            try:
                sig_id = monitor.connect("notify::geometry", self._on_monitor_geometry)
                if isinstance(sig_id, int):
                    self._mon_sig_ids.append(sig_id)
            except Exception:
                pass

    @property
    def monitor_origin(self) -> Tuple[int, int]:
        return (self._mon_x, self._mon_y)

    def set_monitor_geometry(self, mon_x: int, mon_y: int, mon_w: int = 0, mon_h: int = 0) -> None:
        self._mon_x = int(mon_x)
        self._mon_y = int(mon_y)
        if mon_w > 0 and mon_h > 0:
            self._mon_w = int(mon_w)
            self._mon_h = int(mon_h)
            try:
                self.set_default_size(self._mon_w, self._mon_h)
            except Exception:
                pass
        if self.get_visible():
            self._area.queue_draw()

    def to_local(self, lx: float, ly: float) -> Tuple[float, float]:
        """Translate global logical coordinates into this monitor's local coordinate space."""
        return translate_point_to_monitor(lx, ly, self._mon_x, self._mon_y)

    def _on_monitor_geometry(self, mon: Any, *_args: Any) -> None:
        mx, my, mw, mh = _extract_monitor_geometry(mon)
        self.set_monitor_geometry(mx, my, mw, mh)

    def _on_destroy(self, *_args: Any) -> None:
        if self._tick_id:
            try:
                GLib.source_remove(self._tick_id)
            except Exception:
                pass
            self._tick_id = 0
        if self._monitor is not None and hasattr(self._monitor, "disconnect"):
            for sig_id in self._mon_sig_ids:
                try:
                    self._monitor.disconnect(sig_id)
                except Exception:
                    pass
        self._mon_sig_ids.clear()

    def _apply_click_through(self, *_args: Any) -> None:
        try:
            surf = self.get_surface()
            if surf is not None:
                surf.set_input_region(cairo.Region())
        except Exception:
            pass

    def set_theme(self, theme: Dict[str, Any]) -> None:
        self._theme = theme
        if self.get_visible():
            self._area.queue_draw()

    def set_driving_state(self, active: bool, paused: bool = False) -> None:
        self._active_border = bool(active)
        self._paused_border = bool(paused)
        self._ensure_running()

    def set_annotations(self, shapes: List[Dict[str, Any]]) -> None:
        now = time.monotonic()
        self._shapes = [{**s, "_born": now} for s in (shapes or [])]
        self._ensure_running()

    def add_ripple(self, lx: int, ly: int, label: str = "") -> None:
        self._ripples.append({"x": lx, "y": ly, "label": label, "born": time.monotonic()})
        self._ensure_running()

    def set_cursor_aura(self, lx: int, ly: int, visible: bool) -> None:
        self._cursor_aura = (lx, ly) if visible else None
        self._ensure_running()

    def _has_visuals(self) -> bool:
        return bool(self._active_border or self._paused_border or self._shapes or self._ripples or self._cursor_aura)

    def _ensure_running(self) -> None:
        if self._has_visuals():
            if not self.get_visible():
                self.present()
                GLib.idle_add(lambda: (self._apply_click_through(), False)[1])
            if not self._tick_id:
                self._tick_id = GLib.timeout_add(24, self._on_tick)
            self._area.queue_draw()
        else:
            if self._tick_id:
                GLib.source_remove(self._tick_id)
                self._tick_id = 0
            if self.get_visible():
                self.hide()

    def _on_tick(self) -> bool:
        now = time.monotonic()
        # Expire ripples after 0.75s
        self._ripples = [r for r in self._ripples if (now - r["born"]) < 0.75]
        self._apply_click_through()
        if not self._has_visuals():
            self._tick_id = 0
            self.hide()
            return False
        self._area.queue_draw()
        return True

    def _draw_label_pill(
        self, cr: cairo.Context, x: float, y: float, text: str, rgb: Tuple[float, float, float]
    ) -> None:
        if not text:
            return
        cr.select_font_face("Inter", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(12.5)
        ext = cr.text_extents(text)
        pad_x, pad_y = 9.0, 5.0
        bw = ext.width + pad_x * 2
        bh = ext.height + pad_y * 2
        bx = max(12.0, x - bw / 2.0)
        by = max(12.0, y - bh - 8.0)

        _rounded_rect(cr, bx, by, bw, bh, 8.0)
        cr.set_source_rgba(0.05, 0.07, 0.10, 0.90)
        cr.fill_preserve()
        cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.92)
        cr.set_line_width(1.4)
        cr.stroke()

        cr.set_source_rgba(0.96, 0.98, 1.0, 0.98)
        cr.move_to(bx + pad_x, by + pad_y + ext.height - 1.0)
        cr.show_text(text)

    def _on_draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int) -> None:
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)

        now = time.monotonic()
        pulse = 0.5 + 0.5 * math.sin((now - self._t0) * 4.2)
        acc = self._theme.get("accent_rgb", (0.063, 0.725, 0.506))
        alt = self._theme.get("accent_alt_rgb", (0.976, 0.451, 0.086))
        warn = self._theme.get("warn_rgb", (0.96, 0.62, 0.04))

        # 1. Active awdive Screen Edge Glow
        if self._active_border or self._paused_border:
            c1 = warn if self._paused_border else acc
            c2 = warn if self._paused_border else alt
            alpha = 0.30 + 0.24 * pulse
            pat = cairo.LinearGradient(0, 0, width, height)
            pat.add_color_stop_rgba(0.0, c1[0], c1[1], c1[2], alpha)
            pat.add_color_stop_rgba(1.0, c2[0], c2[1], c2[2], alpha)
            cr.set_source(pat)
            cr.set_line_width(6.0)
            _rounded_rect(cr, 3, 3, width - 6, height - 6, 12.0)
            cr.stroke()

            # Inner crisp hairline
            cr.set_source_rgba(c1[0], c1[1], c1[2], 0.65)
            cr.set_line_width(1.5)
            _rounded_rect(cr, 1.5, 1.5, width - 3, height - 3, 12.0)
            cr.stroke()

        # 2. Agent Cursor Aura
        if self._cursor_aura:
            cx, cy = self.to_local(self._cursor_aura[0], self._cursor_aura[1])
            rad = 18.0 + 4.0 * pulse
            grad = cairo.RadialGradient(cx, cy, 2.0, cx, cy, rad)
            grad.add_color_stop_rgba(0.0, acc[0], acc[1], acc[2], 0.55)
            grad.add_color_stop_rgba(1.0, acc[0], acc[1], acc[2], 0.0)
            cr.set_source(grad)
            cr.arc(cx, cy, rad, 0, math.tau)
            cr.fill()
            cr.set_source_rgba(acc[0], acc[1], acc[2], 0.92)
            cr.set_line_width(2.0)
            cr.arc(cx, cy, 10.0, 0, math.tau)
            cr.stroke()

        # 3. Click Ripples
        for rip in self._ripples:
            age = (now - rip["born"]) / 0.75
            if age >= 1.0:
                continue
            rx, ry = self.to_local(rip["x"], rip["y"])
            rad = 10.0 + age * 46.0
            a = (1.0 - age) * 0.85
            cr.set_source_rgba(acc[0], acc[1], acc[2], a)
            cr.set_line_width(2.6 * (1.0 - 0.5 * age))
            cr.arc(rx, ry, rad, 0, math.tau)
            cr.stroke()
            if rip.get("label") and age < 0.7:
                self._draw_label_pill(cr, rx, ry - 18, str(rip["label"])[:36], acc)

        # 4. On-Screen awdive Visual Annotations (circle, box, arrow, text)
        for raw_sh in self._shapes:
            sh = translate_shape_to_monitor(raw_sh, self._mon_x, self._mon_y)
            kind = str(sh.get("kind") or "circle").lower()
            rgb = hex_to_rgb01(str(sh.get("color") or ""), acc) if sh.get("color") else acc
            label = str(sh.get("label") or sh.get("text") or "").strip()

            if kind == "circle":
                lx = float(sh["lx"]) if sh.get("lx") is not None else (width / 2.0)
                ly = float(sh["ly"]) if sh.get("ly") is not None else (height / 2.0)
                r = max(16.0, float(sh.get("r") or 28.0)) + 3.0 * pulse
                # Soft halo
                cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.22)
                cr.arc(lx, ly, r + 6.0, 0, math.tau)
                cr.fill()
                # Primary ring
                cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.96)
                cr.set_line_width(3.0)
                cr.arc(lx, ly, r, 0, math.tau)
                cr.stroke()
                # Rotating outer dashed ring
                cr.save()
                cr.translate(lx, ly)
                cr.rotate((now - self._t0) * 1.4)
                cr.set_dash([8.0, 6.0])
                cr.set_line_width(1.6)
                cr.set_source_rgba(1.0, 1.0, 1.0, 0.72)
                cr.arc(0, 0, r + 7.0, 0, math.tau)
                cr.stroke()
                cr.restore()
                if label:
                    self._draw_label_pill(cr, lx, ly - r - 6.0, label, rgb)

            elif kind == "box":
                lx = float(sh["lx"]) if sh.get("lx") is not None else 100.0
                ly = float(sh["ly"]) if sh.get("ly") is not None else 100.0
                bw = max(24.0, float(sh.get("lw") or 120.0))
                bh = max(20.0, float(sh.get("lh") or 48.0))
                x0 = lx - bw / 2.0
                y0 = ly - bh / 2.0
                _rounded_rect(cr, x0, y0, bw, bh, 10.0)
                cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.14 + 0.06 * pulse)
                cr.fill_preserve()
                cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.95)
                cr.set_line_width(2.6)
                cr.stroke()
                if label:
                    self._draw_label_pill(cr, lx, y0, label, rgb)

            elif kind == "arrow":
                x1 = float(sh["lx"]) if sh.get("lx") is not None else 100.0
                y1 = float(sh["ly"]) if sh.get("ly") is not None else 100.0
                x2 = float(sh["lx2"]) if sh.get("lx2") is not None else (x1 + 90.0)
                y2 = float(sh["ly2"]) if sh.get("ly2") is not None else (y1 + 40.0)
                cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.96)
                cr.set_line_width(3.4)
                cr.set_line_cap(cairo.LINE_CAP_ROUND)
                cr.move_to(x1, y1)
                cr.line_to(x2, y2)
                cr.stroke()
                ang = math.atan2(y2 - y1, x2 - x1)
                head = 14.0
                cr.move_to(x2, y2)
                cr.line_to(x2 - head * math.cos(ang - 0.45), y2 - head * math.sin(ang - 0.45))
                cr.line_to(x2 - head * math.cos(ang + 0.45), y2 - head * math.sin(ang + 0.45))
                cr.close_path()
                cr.fill()
                if label:
                    self._draw_label_pill(cr, (x1 + x2) / 2.0, min(y1, y2) - 6.0, label, rgb)

            elif kind == "text" and label:
                lx = float(sh["lx"]) if sh.get("lx") is not None else (width / 2.0)
                ly = float(sh["ly"]) if sh.get("ly") is not None else 140.0
                self._draw_label_pill(cr, lx, ly + 26.0, label[:90], rgb)


class MultiMonitorOverlay:
    """Drop-in multi-monitor overlay controller managing one click-through AnnotationOverlayWindow per Gdk.Monitor."""

    def __init__(
        self,
        theme: Dict[str, Any],
        *,
        display: Optional[Any] = None,
        window_factory: Optional[Callable[..., Any]] = None,
    ) -> None:
        self._theme = theme
        self._window_factory = window_factory or AnnotationOverlayWindow
        self._display = display if display is not None else Gdk.Display.get_default()
        self._monitors_model: Optional[Any] = None
        self._model_sig_id: Optional[int] = None

        self._windows: Dict[Any, Any] = {}
        self._monitors: Dict[Any, Any] = {}
        self._geometries: Dict[Any, Tuple[int, int, int, int]] = {}
        self._mon_sigs: Dict[Any, List[int]] = {}
        self._fallback_window: Optional[Any] = None

        # Cached state replayed onto newly hotplugged monitors
        self._active_border = False
        self._paused_border = False
        self._shapes: List[Dict[str, Any]] = []
        self._cursor_aura: Optional[Tuple[int, int]] = None

        if self._display is not None and hasattr(self._display, "get_monitors"):
            try:
                self._monitors_model = self._display.get_monitors()
            except Exception:
                self._monitors_model = None

        if self._monitors_model is not None and hasattr(self._monitors_model, "connect"):
            try:
                sig = self._monitors_model.connect("items-changed", self._on_monitors_changed)
                if isinstance(sig, int):
                    self._model_sig_id = sig
            except Exception:
                pass

        self.sync_monitors()

    @staticmethod
    def _monitor_key(mon: Any) -> Any:
        try:
            hash(mon)
            return mon
        except TypeError:
            return id(mon)

    @property
    def windows(self) -> List[Any]:
        if self._windows:
            return list(self._windows.values())
        return [self._fallback_window] if self._fallback_window is not None else []

    @property
    def monitor_geometries(self) -> Dict[Any, Tuple[int, int, int, int]]:
        return dict(self._geometries)

    def _iter_model_monitors(self) -> List[Any]:
        if self._monitors_model is None:
            return []
        out: List[Any] = []
        try:
            n = int(self._monitors_model.get_n_items())
            for i in range(n):
                mon = self._monitors_model.get_item(i)
                if mon is not None:
                    out.append(mon)
        except Exception:
            pass
        return out

    def _on_monitors_changed(self, *_args: Any) -> None:
        self.sync_monitors()

    def _on_monitor_geometry(self, mon: Any, *_args: Any) -> None:
        key = self._monitor_key(mon)
        if key not in self._windows:
            return
        geo = _extract_monitor_geometry(mon)
        self._geometries[key] = geo
        win = self._windows[key]
        if hasattr(win, "set_monitor_geometry"):
            try:
                win.set_monitor_geometry(*geo)
            except Exception:
                pass
        # Re-filter cached annotations/aura for the updated monitor layout
        self._apply_shapes_to_window(key, win)
        self._apply_aura_to_window(key, win)

    def _on_monitor_invalidate(self, mon: Any, *_args: Any) -> None:
        key = self._monitor_key(mon)
        if key in self._windows:
            self._remove_monitor_key(key)

    def _remove_monitor_key(self, key: Any) -> None:
        mon = self._monitors.pop(key, None)
        sigs = self._mon_sigs.pop(key, [])
        if mon is not None and hasattr(mon, "disconnect"):
            for sig_id in sigs:
                try:
                    mon.disconnect(sig_id)
                except Exception:
                    pass
        self._geometries.pop(key, None)
        win = self._windows.pop(key, None)
        if win is not None:
            try:
                win.hide()
            except Exception:
                pass
            if hasattr(win, "close"):
                try:
                    win.close()
                except Exception:
                    pass
            elif hasattr(win, "destroy"):
                try:
                    win.destroy()
                except Exception:
                    pass

    def _add_monitor(self, mon: Any) -> None:
        key = self._monitor_key(mon)
        if key in self._windows:
            return
        mx, my, mw, mh = _extract_monitor_geometry(mon)
        win = self._window_factory(
            self._theme,
            monitor=mon,
            monitor_origin=(mx, my),
            monitor_size=(mw, mh),
        )
        self._windows[key] = win
        self._monitors[key] = mon
        self._geometries[key] = (mx, my, mw, mh)
        sigs: List[int] = []
        if hasattr(mon, "connect"):
            for sig_name, handler in (
                ("notify::geometry", self._on_monitor_geometry),
                ("invalidate", self._on_monitor_invalidate),
            ):
                try:
                    sid = mon.connect(sig_name, handler)
                    if isinstance(sid, int):
                        sigs.append(sid)
                except Exception:
                    pass
        self._mon_sigs[key] = sigs

        # Replay active state onto newly attached display
        if self._active_border or self._paused_border:
            win.set_driving_state(self._active_border, self._paused_border)
        if self._shapes:
            self._apply_shapes_to_window(key, win)
        if self._cursor_aura is not None:
            self._apply_aura_to_window(key, win)

    def sync_monitors(self) -> None:
        """Reconcile per-monitor AnnotationOverlayWindow instances with connected Gdk.Monitors."""
        if self._monitors_model is None:
            if self._fallback_window is None:
                self._fallback_window = self._window_factory(self._theme)
            return

        current_mons = self._iter_model_monitors()
        current_keys = {self._monitor_key(m): m for m in current_mons}

        for stale_key in list(self._windows.keys()):
            if stale_key not in current_keys:
                self._remove_monitor_key(stale_key)

        for key, mon in current_keys.items():
            if key not in self._windows:
                self._add_monitor(mon)
            else:
                geo = _extract_monitor_geometry(mon)
                if self._geometries.get(key) != geo:
                    self._geometries[key] = geo
                    win = self._windows[key]
                    if hasattr(win, "set_monitor_geometry"):
                        try:
                            win.set_monitor_geometry(*geo)
                        except Exception:
                            pass

    def _apply_shapes_to_window(self, key: Any, win: Any) -> None:
        if not self._shapes:
            win.set_annotations([])
            return
        mx, my, mw, mh = self._geometries.get(key, (0, 0, 1920, 1080))
        mon_shapes = [s for s in self._shapes if shape_intersects_monitor(s, mx, my, mw, mh)]
        win.set_annotations(mon_shapes)

    def _apply_aura_to_window(self, key: Any, win: Any) -> None:
        if self._cursor_aura is None:
            win.set_cursor_aura(0, 0, False)
            return
        lx, ly = self._cursor_aura
        mx, my, mw, mh = self._geometries.get(key, (0, 0, 1920, 1080))
        vis = point_in_monitor(lx, ly, mx, my, mw, mh, margin=48.0)
        win.set_cursor_aura(lx, ly, vis)

    def set_theme(self, theme: Dict[str, Any]) -> None:
        self._theme = theme
        for win in self.windows:
            win.set_theme(theme)

    def set_driving_state(self, active: bool, paused: bool = False) -> None:
        self._active_border = bool(active)
        self._paused_border = bool(paused)
        for win in self.windows:
            win.set_driving_state(self._active_border, self._paused_border)

    def set_annotations(self, shapes: List[Dict[str, Any]]) -> None:
        self._shapes = list(shapes or [])
        if self._windows:
            for key, win in list(self._windows.items()):
                self._apply_shapes_to_window(key, win)
        elif self._fallback_window is not None:
            self._fallback_window.set_annotations(self._shapes)

    def add_ripple(self, lx: int, ly: int, label: str = "") -> None:
        if self._windows:
            matched = False
            for key, win in list(self._windows.items()):
                mx, my, mw, mh = self._geometries.get(key, (0, 0, 1920, 1080))
                if point_in_monitor(lx, ly, mx, my, mw, mh, margin=80.0):
                    win.add_ripple(lx, ly, label)
                    matched = True
            if not matched:
                first_win = next(iter(self._windows.values()), None)
                if first_win is not None:
                    first_win.add_ripple(lx, ly, label)
        elif self._fallback_window is not None:
            self._fallback_window.add_ripple(lx, ly, label)

    def set_cursor_aura(self, lx: int, ly: int, visible: bool) -> None:
        self._cursor_aura = (lx, ly) if visible else None
        if self._windows:
            for key, win in list(self._windows.items()):
                self._apply_aura_to_window(key, win)
        elif self._fallback_window is not None:
            self._fallback_window.set_cursor_aura(lx, ly, visible)

    def hide(self) -> None:
        for win in self.windows:
            win.hide()

    def get_visible(self) -> bool:
        return any(bool(getattr(w, "get_visible", lambda: False)()) for w in self.windows)

    def close(self) -> None:
        if self._monitors_model is not None and self._model_sig_id is not None:
            if hasattr(self._monitors_model, "disconnect"):
                try:
                    self._monitors_model.disconnect(self._model_sig_id)
                except Exception:
                    pass
            self._model_sig_id = None
        for key in list(self._windows.keys()):
            self._remove_monitor_key(key)
        if self._fallback_window is not None:
            try:
                self._fallback_window.hide()
                if hasattr(self._fallback_window, "close"):
                    self._fallback_window.close()
            except Exception:
                pass
            self._fallback_window = None

    destroy = close


class AwdiveHudWindow(Gtk.Window):
    """Top-center floating awdive Glass Pill HUD with voice, text, mode, settings & safety confirm."""

    def __init__(
        self,
        *,
        cfg: Dict[str, Any],
        theme: Dict[str, Any],
        on_submit: Callable[[str], None],
        on_mic_toggle: Callable[[], None],
        on_stop: Callable[[], None],
        on_resume: Callable[[], None],
        on_confirm: Callable[[bool], None],
        on_settings_change: Callable[[Dict[str, Any]], None],
        on_clear_annotations: Callable[[], None],
        on_scope_toggle: Optional[Callable[[bool], None]] = None,
        on_context_pin: Optional[Callable[[bool], None]] = None,
        on_context_reset: Optional[Callable[[], None]] = None,
        on_rollback: Optional[Callable[[], None]] = None,
        is_global_submap_active: Optional[Callable[[], bool]] = None,
    ) -> None:
        super().__init__()
        self._cfg = dict(cfg)
        self._cfg.setdefault("privacy_mask", True)
        self._cfg.setdefault("scope_window", "")
        self._theme = theme
        self._on_submit = on_submit
        self._on_mic_toggle = on_mic_toggle
        self._on_stop = on_stop
        self._on_resume = on_resume
        self._on_confirm = on_confirm
        self._on_settings_change = on_settings_change
        self._on_clear_annotations = on_clear_annotations
        self._on_scope_toggle = on_scope_toggle
        self._on_context_pin = on_context_pin
        self._on_context_reset = on_context_reset
        self._on_rollback = on_rollback
        self._is_global_submap_active = is_global_submap_active
        self._last_esc_ts = 0.0
        self._active = False
        self._listening = False
        self._syncing_ui = False
        self._context_pins: Dict[str, Any] = {}
        self._ledger_count: int = 0
        self._os_tier: str = str(theme.get("ui_shell") or "aitheros")

        self.set_decorated(False)
        self.set_resizable(False)
        self.set_title("AitherOS awdive")

        LayerShell.init_for_window(self)
        LayerShell.set_namespace(self, "awdive-hud")
        LayerShell.set_layer(self, LayerShell.Layer.OVERLAY)
        LayerShell.set_anchor(self, LayerShell.Edge.TOP, True)
        LayerShell.set_margin(self, LayerShell.Edge.TOP, 14)
        LayerShell.set_keyboard_mode(self, LayerShell.KeyboardMode.ON_DEMAND)

        self._css_provider = Gtk.CssProvider()
        self._css_provider.load_from_data(_build_hud_css(theme))
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            self._css_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        # Double-Escape instant abort controller
        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_ctrl)

        self._shell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self._shell.add_css_class("awdive-shell")
        self.set_child(self._shell)

        # Row 1: Brand + Entry + Mic + Mode + Tier + Settings + Resume + Stop
        row1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
        self._shell.append(row1)

        self._brand_lbl = Gtk.Label()
        self._brand_lbl.add_css_class("awdive-brand")
        row1.append(self._brand_lbl)

        self._entry = Gtk.Entry()
        self._entry.add_css_class("awdive-entry")
        self._entry.set_placeholder_text("Tell awdive what to do or show… (Enter to run · Esc×2 abort)")
        self._entry.set_hexpand(True)
        self._entry.connect("activate", self._handle_entry_activate)
        row1.append(self._entry)

        self._mic_btn = Gtk.Button(label="🎙 Voice")
        self._mic_btn.add_css_class("awdive-btn")
        self._mic_btn.set_tooltip_text("Speak to awdive (local Whisper STT) — can interrupt mid-task")
        self._mic_btn.connect("clicked", lambda *_: self._on_mic_toggle())
        row1.append(self._mic_btn)

        self._mode_btn = Gtk.Button()
        self._mode_btn.add_css_class("awdive-btn")
        self._mode_btn.set_tooltip_text(
            "Cycle mode: Drive (autonomous) → Guide (visual annotations) → Background (pointer-free AT-SPI)"
        )
        self._mode_btn.connect("clicked", self._toggle_mode)
        row1.append(self._mode_btn)

        self._tier_btn = Gtk.Button()
        self._tier_btn.add_css_class("awdive-btn")
        self._tier_btn.set_tooltip_text("Toggle Fastest vs Balanced vision tier")
        self._tier_btn.connect("clicked", self._toggle_tier)
        row1.append(self._tier_btn)

        # Settings popover button
        self._settings_btn = Gtk.MenuButton(label="⚙")
        self._settings_btn.add_css_class("awdive-btn")
        self._settings_btn.set_tooltip_text("awdive settings: cursor speed, overlay colors, safety pause")
        self._settings_btn.set_popover(self._build_settings_popover())
        row1.append(self._settings_btn)

        self._resume_btn = Gtk.Button(label="▶ Resume")
        self._resume_btn.add_css_class("awdive-btn")
        self._resume_btn.add_css_class("resume")
        self._resume_btn.set_visible(False)
        self._resume_btn.connect("clicked", lambda *_: self._on_resume())
        row1.append(self._resume_btn)

        self._stop_btn = Gtk.Button(label="■ Stop")
        self._stop_btn.add_css_class("awdive-btn")
        self._stop_btn.add_css_class("stop")
        self._stop_btn.set_tooltip_text("Stop awdive (or press Esc twice / move physical mouse)")
        self._stop_btn.connect("clicked", self._handle_stop_click)
        row1.append(self._stop_btn)

        # Row 2: Live Status + Hints
        row2 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        row2.add_css_class("awdive-status-row")
        self._shell.append(row2)

        self._status_lbl = Gtk.Label(label="Ready · Press Ctrl+Space anytime")
        self._status_lbl.add_css_class("awdive-status-text")
        self._status_lbl.set_xalign(0.0)
        self._status_lbl.set_hexpand(True)
        self._status_lbl.set_ellipsize(3)  # PANGO_ELLIPSIZE_END
        row2.append(self._status_lbl)

        self._hint_lbl = Gtk.Label(label="Move mouse = takeover · Esc×2 = abort · Ctrl+Space = toggle")
        self._hint_lbl.add_css_class("awdive-hint")
        row2.append(self._hint_lbl)

        # Row 3: High-Impact Action Confirmation Bar (hidden unless awaiting confirm)
        self._confirm_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._confirm_bar.add_css_class("awdive-confirm-bar")
        self._confirm_bar.set_visible(False)
        self._shell.append(self._confirm_bar)

        self._confirm_lbl = Gtk.Label(label="High-impact action paused")
        self._confirm_lbl.add_css_class("awdive-confirm-label")
        self._confirm_lbl.set_xalign(0.0)
        self._confirm_lbl.set_hexpand(True)
        self._confirm_bar.append(self._confirm_lbl)

        allow_btn = Gtk.Button(label="✓ Allow Now")
        allow_btn.add_css_class("awdive-btn")
        allow_btn.add_css_class("accent")
        allow_btn.connect("clicked", lambda *_: self._on_confirm(True))
        self._confirm_bar.append(allow_btn)

        deny_btn = Gtk.Button(label="✕ Cancel")
        deny_btn.add_css_class("awdive-btn")
        deny_btn.add_css_class("stop")
        deny_btn.connect("clicked", lambda *_: self._on_confirm(False))
        self._confirm_bar.append(deny_btn)

        self._refresh_labels()

    def _build_settings_popover(self) -> Gtk.Popover:
        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        pop.set_child(box)

        title = Gtk.Label(label="awdive Settings")
        title.set_xalign(0.0)
        box.append(title)

        # Cursor speed row
        cs_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        cs_row.append(Gtk.Label(label="Cursor:"))
        self._cursor_btns: Dict[str, Gtk.Button] = {}
        for spd in ("smooth", "fast", "instant"):
            b = Gtk.Button(label=spd.capitalize())
            b.add_css_class("awdive-btn")
            b.connect("clicked", lambda _b, s=spd: self._set_opt("cursor_speed", s))
            self._cursor_btns[spd] = b
            cs_row.append(b)
        box.append(cs_row)

        # Overlay color row (4-tier OS presets + custom auras)
        oc_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        oc_row.append(Gtk.Label(label="Aura:"))
        self._aura_btns: Dict[str, Gtk.Button] = {}
        aura_labels = {
            "auto": "Auto",
            "hearth": "HomeOS",
            "aither": "AitherOS",
            "uprize": "UprizeOS",
            "fairies": "FAIRIES",
            "amber": "Amber",
            "rose": "Rose",
            "violet": "Violet",
        }
        for key in ("auto", "hearth", "aither", "uprize", "fairies", "amber", "rose", "violet"):
            b = Gtk.Button(label=aura_labels.get(key, key.capitalize()))
            b.add_css_class("awdive-btn")
            b.connect("clicked", lambda _b, k=key: self._set_opt("overlay_color", k))
            self._aura_btns[key] = b
            oc_row.append(b)
        box.append(oc_row)

        # Toggles
        self._vf_chk = Gtk.CheckButton(label="Voice feedback (local TTS)")
        self._vf_chk.set_active(bool(self._cfg.get("voice_feedback", True)))
        self._vf_chk.connect("toggled", self._handle_voice_feedback_toggled)
        box.append(self._vf_chk)

        self._hr_chk = Gtk.CheckButton(label="Pause before high-impact actions")
        self._hr_chk.set_active(bool(self._cfg.get("require_confirm_high_risk", True)))
        self._hr_chk.connect("toggled", self._handle_confirm_high_risk_toggled)
        box.append(self._hr_chk)

        self._privacy_chk = Gtk.CheckButton(label="Privacy Shield (mask secrets)")
        self._privacy_chk.set_active(bool(self._cfg.get("privacy_mask", True)))
        self._privacy_chk.connect("toggled", self._handle_privacy_toggled)
        box.append(self._privacy_chk)

        self._scope_btn = Gtk.ToggleButton(label="Scope to Active Window")
        self._scope_btn.add_css_class("awdive-btn")
        self._scope_btn.set_tooltip_text("Restrict vision capture to the currently active window (fail-closed)")
        self._scope_btn.set_active(bool(str(self._cfg.get("scope_window") or "").strip()))
        self._scope_btn.connect("toggled", self._handle_scope_toggled)
        box.append(self._scope_btn)

        # Context controls row: Pin, Reset, Undo (Rollback)
        ctx_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._pin_btn = Gtk.ToggleButton(label="📌 Pin Context")
        self._pin_btn.add_css_class("awdive-btn")
        self._pin_btn.set_tooltip_text("Pin & freeze context to active window")
        self._pin_btn.connect("toggled", self._handle_context_pin_toggled)
        ctx_row.append(self._pin_btn)

        reset_btn = Gtk.Button(label="↺ Reset Context")
        reset_btn.add_css_class("awdive-btn")
        reset_btn.set_tooltip_text("Clear rolling context window & pinned items")
        reset_btn.connect("clicked", lambda *_: (self._on_context_reset() if self._on_context_reset else None, pop.popdown()))
        ctx_row.append(reset_btn)

        undo_btn = Gtk.Button(label="↩ Undo Step")
        undo_btn.add_css_class("awdive-btn")
        undo_btn.set_tooltip_text("Safely roll back the latest undoable computer-use step")
        undo_btn.connect("clicked", lambda *_: (self._on_rollback() if self._on_rollback else None, pop.popdown()))
        ctx_row.append(undo_btn)
        box.append(ctx_row)

        clr_btn = Gtk.Button(label="Clear On-Screen Annotations")
        clr_btn.add_css_class("awdive-btn")
        clr_btn.connect("clicked", lambda *_: (self._on_clear_annotations(), pop.popdown()))
        box.append(clr_btn)

        return pop

    def _handle_voice_feedback_toggled(self, widget: Gtk.CheckButton) -> None:
        if self._syncing_ui:
            return
        self._set_opt("voice_feedback", bool(widget.get_active()))

    def _handle_confirm_high_risk_toggled(self, widget: Gtk.CheckButton) -> None:
        if self._syncing_ui:
            return
        self._set_opt("require_confirm_high_risk", bool(widget.get_active()))

    def _handle_context_pin_toggled(self, widget: Gtk.ToggleButton) -> None:
        if self._syncing_ui:
            return
        if self._on_context_pin:
            self._on_context_pin(bool(widget.get_active()))

    def _handle_privacy_toggled(self, widget: Gtk.CheckButton) -> None:
        if self._syncing_ui:
            return
        self._set_opt("privacy_mask", bool(widget.get_active()))

    def _handle_scope_toggled(self, widget: Gtk.ToggleButton) -> None:
        if self._syncing_ui:
            return
        enabled = bool(widget.get_active())
        if self._on_scope_toggle:
            self._on_scope_toggle(enabled)
        else:
            self._set_opt("scope_window", "active" if enabled else "")

    def _set_opt(self, key: str, value: Any) -> None:
        self._cfg[key] = value
        self._on_settings_change({key: value})
        self._refresh_labels()

    def _toggle_mode(self, *_args: Any) -> None:
        nxt = next_hud_mode(self._cfg.get("mode", "drive"))
        self._set_opt("mode", nxt)

    def _toggle_tier(self, *_args: Any) -> None:
        nxt = "balanced" if self._cfg.get("speed_tier", "fastest") == "fastest" else "fastest"
        self._set_opt("speed_tier", nxt)

    def _handle_entry_activate(self, _entry: Gtk.Entry) -> None:
        txt = self._entry.get_text().strip()
        if not txt:
            return
        self._entry.set_text("")
        self._on_submit(txt)

    @property
    def is_mic_active(self) -> bool:
        return bool(self._listening)

    def _handle_stop_click(self, *_args: Any) -> None:
        if self._active or self._listening:
            self._on_stop()
        else:
            self._on_clear_annotations()
            self.hide()

    def _on_key_pressed(self, _ctrl: Gtk.EventControllerKey, keyval: int, _kc: int, _state: Gdk.ModifierType) -> bool:
        if keyval == Gdk.KEY_Escape:
            # When the global awdive_active Hyprland submap is active, Escape is routed via esc-tap
            if self._is_global_submap_active and self._is_global_submap_active():
                return True
            if self._listening and not self._active:
                self._last_esc_ts = 0.0
                self._on_stop()
                return True
            now = time.monotonic()
            if (now - self._last_esc_ts) <= 0.55:
                # Double-Escape: hard abort immediately!
                self._last_esc_ts = 0.0
                self._on_stop()
                self._on_clear_annotations()
                self.hide()
                return True
            self._last_esc_ts = now
            if not self._active:
                self.hide()
                return True
            self._status_lbl.set_text("Press Esc again to abort")
            return True
        return False

    def show_notice(self, text: str) -> None:
        self._status_lbl.set_text(str(text))
        if not self.get_visible():
            self.present()

    def _refresh_labels(self) -> None:
        glyph = str(self._theme.get("kicker_glyph") or "◆")
        brand = str(self._theme.get("kicker_brand") or "AITHEROS")
        self._brand_lbl.set_text(f"{glyph} {brand} · AWDIVE")

        mode = str(self._cfg.get("mode") or "drive").strip().lower()
        self._mode_btn.remove_css_class("accent")
        self._mode_btn.remove_css_class("guide")
        self._mode_btn.remove_css_class("background")
        lbl, css_cls = HUD_MODE_META.get(mode, HUD_MODE_META["drive"])
        self._mode_btn.set_label(lbl)
        self._mode_btn.add_css_class(css_cls)

        tier = str(self._cfg.get("speed_tier") or "fastest")
        self._tier_btn.set_label("Fastest" if tier == "fastest" else "Balanced")

        privacy_on = bool(self._cfg.get("privacy_mask", True))
        scope = str(self._cfg.get("scope_window") or "").strip()
        pins = self._context_pins if isinstance(getattr(self, "_context_pins", None), dict) else {}
        pin_win = str(pins.get("window") or self._cfg.get("context_pin_window") or "").strip()
        pin_frozen = bool(pins.get("frozen", False))
        pinned_active = bool(pin_frozen or pin_win or pins.get("notes") or pins.get("files"))
        cur_spd = str(self._cfg.get("cursor_speed") or "fast").strip().lower()
        cur_aura = str(self._cfg.get("overlay_color") or "auto").strip().lower()
        self._syncing_ui = True
        try:
            for spd, btn in getattr(self, "_cursor_btns", {}).items():
                btn.remove_css_class("accent")
                if spd == cur_spd:
                    btn.add_css_class("accent")
            for akey, btn in getattr(self, "_aura_btns", {}).items():
                btn.remove_css_class("accent")
                if akey == cur_aura:
                    btn.add_css_class("accent")
            if hasattr(self, "_vf_chk"):
                self._vf_chk.set_active(bool(self._cfg.get("voice_feedback", True)))
            if hasattr(self, "_hr_chk"):
                self._hr_chk.set_active(bool(self._cfg.get("require_confirm_high_risk", True)))
            if hasattr(self, "_privacy_chk"):
                self._privacy_chk.set_active(privacy_on)
            if hasattr(self, "_scope_btn"):
                self._scope_btn.set_active(bool(scope))
                self._scope_btn.remove_css_class("accent")
                if scope:
                    self._scope_btn.set_label(f"Scoped: {scope[:22]} (Clear)")
                    self._scope_btn.add_css_class("accent")
                else:
                    self._scope_btn.set_label("Scope to Active Window")
            if hasattr(self, "_pin_btn"):
                self._pin_btn.set_active(pinned_active)
                self._pin_btn.remove_css_class("accent")
                if pinned_active:
                    lbl_win = pin_win[:18] if pin_win else "Active"
                    self._pin_btn.set_label(f"📌 Pinned: {lbl_win}")
                    self._pin_btn.add_css_class("accent")
                else:
                    self._pin_btn.set_label("📌 Pin Context")
        finally:
            self._syncing_ui = False

        if hasattr(self, "_stop_btn"):
            running = bool(self._active or self._listening)
            self._stop_btn.set_label("■ Stop" if running else "✕ Close")
            if hasattr(self._stop_btn, "set_tooltip_text"):
                self._stop_btn.set_tooltip_text(
                    "Stop awdive (or press Esc twice / move physical mouse)"
                    if running
                    else "Close HUD & clear on-screen annotations (Esc)"
                )

        os_tier_disp = str(getattr(self, "_os_tier", "") or self._theme.get("ui_shell") or "aitheros").strip().lower()
        if os_tier_disp in ("hearth", "homeos"):
            os_tier_disp = "HomeOS"
        elif os_tier_disp == "uprizeos":
            os_tier_disp = "UprizeOS"
        elif os_tier_disp == "fairies":
            os_tier_disp = "FAIRIES"
        else:
            os_tier_disp = "AitherOS"

        hint_parts: List[str] = [f"OS: {os_tier_disp}"]
        if mode == "background":
            hint_parts.append("Background (pointer-free AT-SPI)")
        if pinned_active:
            hint_parts.append(f"📌 Pinned: {pin_win[:16] or 'frozen'}")
        if scope:
            hint_parts.append(f"Scope: {scope[:18]}")
        ledger_cnt = int(getattr(self, "_ledger_count", 0) or 0)
        if ledger_cnt > 0:
            hint_parts.append(f"↩ {ledger_cnt} step{'s' if ledger_cnt != 1 else ''}")
        if not privacy_on:
            hint_parts.append("Privacy Shield OFF")
        hint_parts.append("Move mouse = takeover · Esc×2 = abort · Ctrl+Space = toggle")
        self._hint_lbl.set_text(" · ".join(hint_parts))

    def apply_theme(self, theme: Dict[str, Any], cfg: Dict[str, Any]) -> None:
        self._theme = theme
        self._os_tier = str(theme.get("ui_shell") or self._os_tier or "aitheros")
        self._cfg = dict(cfg)
        self._cfg.setdefault("privacy_mask", True)
        self._cfg.setdefault("scope_window", "")
        self._css_provider.load_from_data(_build_hud_css(theme))
        self._refresh_labels()

    def set_mic_state(self, listening: bool, level: float = 0.0) -> None:
        self._listening = bool(listening)
        if self._listening:
            bars = "▁▂▃▄▅▆▇█"
            idx = min(len(bars) - 1, max(0, int(round(level * (len(bars) - 1)))))
            self._mic_btn.set_label(f"⏹ {bars[idx]}")
            self._mic_btn.add_css_class("mic-live")
            self._mic_btn.set_tooltip_text("Recording… click to stop (or press Esc)")
        else:
            self._mic_btn.set_label("🎙 Voice")
            self._mic_btn.remove_css_class("mic-live")
            self._mic_btn.set_tooltip_text("Speak to awdive (local Whisper STT) — click again to stop")
        if hasattr(self, "_stop_btn"):
            self._stop_btn.set_label("■ Stop" if (self._active or self._listening) else "✕ Close")

    def update_engine_state(self, st: Dict[str, Any]) -> None:
        self._active = bool(st.get("active"))
        paused = bool(st.get("paused_takeover"))
        self._shell.remove_css_class("active")
        self._shell.remove_css_class("paused")
        if self._active:
            self._shell.add_css_class("active")
        elif paused:
            self._shell.add_css_class("paused")

        self._resume_btn.set_visible(paused)
        self._stop_btn.set_label("■ Stop" if (self._active or self._listening) else "✕ Close")
        refresh_needed = False
        if isinstance(st.get("context_pins"), dict) and st["context_pins"] != getattr(self, "_context_pins", None):
            self._context_pins = dict(st["context_pins"])
            refresh_needed = True
        if "ledger_count" in st:
            new_lc = int(st.get("ledger_count") or 0)
            if new_lc != getattr(self, "_ledger_count", 0):
                self._ledger_count = new_lc
                refresh_needed = True
        if st.get("os_tier"):
            new_tier = str(st["os_tier"])
            if new_tier != getattr(self, "_os_tier", ""):
                self._os_tier = new_tier
                refresh_needed = True
        if refresh_needed and hasattr(self, "_hint_lbl"):
            self._refresh_labels()
        lat = st.get("last_latency_ms") or 0
        model = st.get("vision_model") or ""
        suffix = f"  [{model} · {int(lat)}ms]" if lat and model else (f"  [{model}]" if model else "")
        self._status_lbl.set_text(f"{st.get('status_text') or 'Ready'}{suffix}")

    def set_confirmation(self, info: Optional[Dict[str, Any]]) -> None:
        if info:
            self._confirm_lbl.set_text(f"⚠ {info.get('reason', 'Confirm high-impact action')}")
            self._confirm_bar.set_visible(True)
            if not self.get_visible():
                self.present()
        else:
            self._confirm_bar.set_visible(False)

    def show_and_focus(self) -> None:
        self.present()
        GLib.idle_add(lambda: (self._entry.grab_focus(), False)[1])
