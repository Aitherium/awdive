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

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Gdk, GLib, Gtk, Gtk4LayerShell as LayerShell  # noqa: E402

from .config import OVERLAY_COLOR_PRESETS, hex_to_rgb01, load_os_theme


def _build_hud_css(theme: Dict[str, Any]) -> bytes:
    accent = str(theme.get("accent") or "#10b981")
    accent_alt = str(theme.get("accent_alt") or "#f97316")
    fg = str(theme.get("fg") or "#f3f6f9")
    fg_dim = str(theme.get("fg_dim") or "#cbd5e1")
    urgent = str(theme.get("urgent") or "#fb7185")
    warn = str(theme.get("warn") or "#f59e0b")
    ar, ag, ab = hex_to_rgb01(accent)
    a2r, a2g, a2b = hex_to_rgb01(accent_alt)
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
    background: rgba(9, 12, 16, 0.92);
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
    background: rgba(12, 16, 22, 0.96);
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


class AnnotationOverlayWindow(Gtk.Window):
    """Full-screen 100% click-through LayerShell overlay for awdive visuals & screen aura."""

    def __init__(self, theme: Dict[str, Any]) -> None:
        super().__init__()
        self._theme = theme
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
        try:
            from .wayland_input import monitor_logical_bounds
            _ox, _oy, lw, lh, _sc = monitor_logical_bounds()
            self.set_default_size(lw, lh)
        except Exception:
            pass

        LayerShell.init_for_window(self)
        LayerShell.set_namespace(self, "awdive-overlay")
        LayerShell.set_layer(self, LayerShell.Layer.OVERLAY)
        LayerShell.set_keyboard_mode(self, LayerShell.KeyboardMode.NONE)
        LayerShell.set_exclusive_zone(self, -1)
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
                GLib.idle_add(self._apply_click_through)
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
            cx, cy = self._cursor_aura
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
            rx, ry = rip["x"], rip["y"]
            rad = 10.0 + age * 46.0
            a = (1.0 - age) * 0.85
            cr.set_source_rgba(acc[0], acc[1], acc[2], a)
            cr.set_line_width(2.6 * (1.0 - 0.5 * age))
            cr.arc(rx, ry, rad, 0, math.tau)
            cr.stroke()
            if rip.get("label") and age < 0.7:
                self._draw_label_pill(cr, rx, ry - 18, str(rip["label"])[:36], acc)

        # 4. On-Screen awdive Visual Annotations (circle, box, arrow, text)
        for sh in self._shapes:
            kind = str(sh.get("kind") or "circle").lower()
            rgb = hex_to_rgb01(str(sh.get("color") or ""), acc) if sh.get("color") else acc
            label = str(sh.get("label") or sh.get("text") or "").strip()

            if kind == "circle":
                lx = float(sh.get("lx", width / 2))
                ly = float(sh.get("ly", height / 2))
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
                lx = float(sh.get("lx", 100))
                ly = float(sh.get("ly", 100))
                bw = max(24.0, float(sh.get("lw") or 120.0))
                bh = max(20.0, float(sh.get("lh") or 48.0))
                # Treat lx, ly as center if small or top-left? Center if w/h small else top-left:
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
                x1 = float(sh.get("lx", 100))
                y1 = float(sh.get("ly", 100))
                x2 = float(sh.get("lx2", x1 + 90))
                y2 = float(sh.get("ly2", y1 + 40))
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
                lx = float(sh.get("lx", width / 2))
                ly = float(sh.get("ly", 140))
                self._draw_label_pill(cr, lx, ly + 26.0, label[:90], rgb)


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
        self._is_global_submap_active = is_global_submap_active
        self._last_esc_ts = 0.0
        self._active = False
        self._syncing_ui = False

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
        self._mode_btn.set_tooltip_text("Switch between Drive (autonomous control) and Guide (on-screen annotations only)")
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
        for spd in ("smooth", "fast", "instant"):
            b = Gtk.Button(label=spd.capitalize())
            b.add_css_class("awdive-btn")
            b.connect("clicked", lambda _b, s=spd: self._set_opt("cursor_speed", s))
            cs_row.append(b)
        box.append(cs_row)

        # Overlay color row
        oc_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        oc_row.append(Gtk.Label(label="Aura:"))
        for key in ("auto", "uprize", "aither", "amber", "rose", "violet"):
            b = Gtk.Button(label=key.capitalize())
            b.add_css_class("awdive-btn")
            b.connect("clicked", lambda _b, k=key: self._set_opt("overlay_color", k))
            oc_row.append(b)
        box.append(oc_row)

        # Toggles
        vf_chk = Gtk.CheckButton(label="Voice feedback (local TTS)")
        vf_chk.set_active(bool(self._cfg.get("voice_feedback", True)))
        vf_chk.connect("toggled", lambda w: self._set_opt("voice_feedback", w.get_active()))
        box.append(vf_chk)

        hr_chk = Gtk.CheckButton(label="Pause before high-impact actions")
        hr_chk.set_active(bool(self._cfg.get("require_confirm_high_risk", True)))
        hr_chk.connect("toggled", lambda w: self._set_opt("require_confirm_high_risk", w.get_active()))
        box.append(hr_chk)

        self._privacy_chk = Gtk.CheckButton(label="Privacy Shield (mask secrets)")
        self._privacy_chk.set_active(bool(self._cfg.get("privacy_mask", True)))
        self._privacy_chk.connect("toggled", self._handle_privacy_toggled)
        box.append(self._privacy_chk)

        self._scope_btn = Gtk.ToggleButton(label="Scope to Active Window")
        self._scope_btn.add_css_class("awdive-btn")
        self._scope_btn.set_tooltip_text("Restrict vision capture to the currently active window")
        self._scope_btn.set_active(bool(str(self._cfg.get("scope_window") or "").strip()))
        self._scope_btn.connect("toggled", self._handle_scope_toggled)
        box.append(self._scope_btn)

        clr_btn = Gtk.Button(label="Clear On-Screen Annotations")
        clr_btn.add_css_class("awdive-btn")
        clr_btn.connect("clicked", lambda *_: (self._on_clear_annotations(), pop.popdown()))
        box.append(clr_btn)

        return pop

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
        nxt = "guide" if self._cfg.get("mode", "drive") == "drive" else "drive"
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

    def _handle_stop_click(self, *_args: Any) -> None:
        if self._active:
            self._on_stop()
        else:
            self._on_clear_annotations()
            self.hide()

    def _on_key_pressed(self, _ctrl: Gtk.EventControllerKey, keyval: int, _kc: int, _state: Gdk.ModifierType) -> bool:
        if keyval == Gdk.KEY_Escape:
            # When the global awdive_active Hyprland submap is active, Escape is routed via esc-tap
            if self._is_global_submap_active and self._is_global_submap_active():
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

        mode = str(self._cfg.get("mode") or "drive")
        self._mode_btn.remove_css_class("accent")
        self._mode_btn.remove_css_class("guide")
        if mode == "guide":
            self._mode_btn.set_label("◎ Guide")
            self._mode_btn.add_css_class("guide")
        else:
            self._mode_btn.set_label("⚡ Drive")
            self._mode_btn.add_css_class("accent")

        tier = str(self._cfg.get("speed_tier") or "fastest")
        self._tier_btn.set_label("Fastest" if tier == "fastest" else "Balanced")

        privacy_on = bool(self._cfg.get("privacy_mask", True))
        scope = str(self._cfg.get("scope_window") or "").strip()
        self._syncing_ui = True
        try:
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
        finally:
            self._syncing_ui = False

        hint_parts: List[str] = []
        if scope:
            hint_parts.append(f"Scope: {scope[:18]}")
        if not privacy_on:
            hint_parts.append("Privacy Shield OFF")
        hint_parts.append("Move mouse = takeover · Esc×2 = abort · Ctrl+Space = toggle")
        self._hint_lbl.set_text(" · ".join(hint_parts))

    def apply_theme(self, theme: Dict[str, Any], cfg: Dict[str, Any]) -> None:
        self._theme = theme
        self._cfg = dict(cfg)
        self._cfg.setdefault("privacy_mask", True)
        self._cfg.setdefault("scope_window", "")
        self._css_provider.load_from_data(_build_hud_css(theme))
        self._refresh_labels()

    def set_mic_state(self, listening: bool, level: float = 0.0) -> None:
        if listening:
            bars = "▁▂▃▄▅▆▇█"
            idx = min(len(bars) - 1, int(round(level * (len(bars) - 1))))
            self._mic_btn.set_label(f"🎙 {bars[idx]}")
            self._mic_btn.add_css_class("mic-live")
        else:
            self._mic_btn.set_label("🎙 Voice")
            self._mic_btn.remove_css_class("mic-live")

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
        self._stop_btn.set_label("■ Stop" if self._active else "✕ Close")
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
        GLib.idle_add(self._entry.grab_focus)
