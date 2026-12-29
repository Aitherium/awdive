"""Continuous live screen frame stream, fast Wayland screencopy, privacy shield, FrameGuard, and AT-SPI fusion.

Attribution (MIT License): Fail-closed FrameGuard (`lit_outside_rects`) is a
clean-room Python adaptation inspired by walidboulanouar/freefall (MIT License).
"""
from __future__ import annotations

import array
import base64
import io
import json
import mmap
import os
import re
import socket
import struct
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import numpy as np
from PIL import Image, ImageDraw

from .atspi_tree import collect_atspi_elements, evict_element_ids
from .dirty_tiles import DEFAULT_DIFF_THRESHOLD, DEFAULT_MAX_CROPS, DirtyTileTracker
from .wayland_input import (
    get_cursor_pos,
    get_focused_monitor,
    hypr_batch_snapshot,
    hypr_env,
    hyprctl,
    monitor_logical_bounds,
)

_DEFAULT_HYPRCTL = hyprctl
_DEFAULT_GET_FOCUSED_MONITOR = get_focused_monitor
_DEFAULT_GET_CURSOR_POS = get_cursor_pos

_RT_DIR = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")

# Wayland wl_shm / DRM fourcc formats supported for direct Pillow decoding
_WL_SHM_FORMAT_DECODERS: Dict[int, str] = {
    0: "BGRX",           # WL_SHM_FORMAT_ARGB8888
    1: "BGRX",           # WL_SHM_FORMAT_XRGB8888
    0x34324241: "RGBX",  # DRM_FORMAT_ABGR8888 ('AB24')
    0x34324258: "RGBX",  # DRM_FORMAT_XBGR8888 ('XB24')
    0x34324152: "XBGR",  # DRM_FORMAT_RGBA8888 ('RA24')
    0x34325852: "XBGR",  # DRM_FORMAT_RGBX8888 ('RX24')
    0x34324142: "XRGB",  # DRM_FORMAT_BGRA8888 ('BA24')
    0x34325842: "XRGB",  # DRM_FORMAT_BGRX8888 ('BX24')
}

# Privacy shield patterns: password managers, secrets/.env, private banking/auth/incognito
_SENSITIVE_WINDOW_RE = re.compile(
    r"(?:"
    r"bitwarden|keepass(?:xc)?|1password|onepassword|lastpass|dashlane|"
    r"proton\s*pass|enpass|nordpass|roboform|vaultwarden|passbolt|"
    r"gnome-keyring|seahorse|kwallet|polkit-|"
    r"aither[-_\s]?secrets?|secret\s*vault|ssh-askpass|"
    r"(?<![a-z0-9_])\.env(?:\.[a-z0-9_-]+)?(?![a-z0-9_])|"
    r"\bid_(?:rsa|ed25519|ecdsa)\b|private[\s_-]*key|"
    r"\bbank(?:ing)?\b|\bchase\b|wells\s*fargo|bank\s*of\s*america|"
    r"citibank|capital\s*one|american\s*express|\bamex\b|"
    r"\bpaypal\b|\bvenmo\b|\bcoinbase\b|\bkraken\b|"
    r"\bfidelity\b|\bschwab\b|\bvanguard\b|\brobinhood\b|"
    r"incognito|inprivate|private\s+browsing|private\s+window|"
    r"authenticator|\b2fa\b|two-factor"
    r")",
    re.IGNORECASE,
)

_PRIVACY_FILL_RGB = (10, 12, 16)
_PRIVACY_BORDER_RGB = (34, 42, 54)
_ATSPI_SKIP_CAPTURE_MS = 220.0
_ATSPI_BUDGET_MS = 110.0


def _pack_wl_str(s: str) -> bytes:
    b = s.encode("utf-8") + b"\x00"
    pad = (4 - (len(b) % 4)) % 4
    return struct.pack("<I", len(b)) + b + (b"\x00" * pad)


def _wl_msg(obj_id: int, opcode: int, payload: bytes = b"") -> bytes:
    size = 8 + len(payload)
    return struct.pack("<II", obj_id, (size << 16) | opcode) + payload


def is_sensitive_window(win: Optional[Dict[str, Any]]) -> bool:
    """Return True if a Hyprland window matches privacy-shield sensitive patterns."""
    if not isinstance(win, dict):
        return False
    haystack = " ".join(
        str(win.get(k) or "")
        for k in ("class", "initialClass", "title", "initialTitle")
    ).strip()
    if not haystack:
        return False
    return bool(_SENSITIVE_WINDOW_RE.search(haystack))


def collect_privacy_rects(
    clients: List[Dict[str, Any]],
    *,
    active_workspace_id: Optional[int],
    monitor_bounds: Tuple[int, int, int, int],
    active_window: Optional[Dict[str, Any]] = None,
) -> List[Tuple[int, int, int, int]]:
    """Return clipped logical-pixel (x, y, w, h) rects of sensitive visible windows."""
    ox, oy, lw, lh = monitor_bounds
    if lw <= 0 or lh <= 0:
        return []

    candidates: List[Dict[str, Any]] = []
    seen_addrs: set[str] = set()
    for c in clients:
        if not isinstance(c, dict):
            continue
        if c.get("mapped") is False or c.get("hidden") is True:
            continue
        ws_obj = c.get("workspace")
        ws_id = ws_obj.get("id") if isinstance(ws_obj, dict) else c.get("ws")
        pinned = bool(c.get("pinned"))
        if active_workspace_id is not None and not pinned and ws_id is not None and ws_id != active_workspace_id:
            continue
        if is_sensitive_window(c):
            addr = str(c.get("address") or "")
            if addr:
                seen_addrs.add(addr)
            candidates.append(c)

    if isinstance(active_window, dict) and is_sensitive_window(active_window):
        addr = str(active_window.get("address") or "")
        if not addr or addr not in seen_addrs:
            candidates.append(active_window)

    rects: List[Tuple[int, int, int, int]] = []
    seen_rects: set[Tuple[int, int, int, int]] = set()
    for c in candidates:
        at = c.get("at")
        sz = c.get("size")
        if not isinstance(at, (list, tuple)) or not isinstance(sz, (list, tuple)):
            continue
        if len(at) < 2 or len(sz) < 2:
            continue
        wx, wy = int(at[0]), int(at[1])
        ww, wh = int(sz[0]), int(sz[1])
        if ww <= 1 or wh <= 1:
            continue
        x1 = max(ox, wx)
        y1 = max(oy, wy)
        x2 = min(ox + lw, wx + ww)
        y2 = min(oy + lh, wy + wh)
        if x2 - x1 > 1 and y2 - y1 > 1:
            rect = (x1, y1, x2 - x1, y2 - y1)
            if rect not in seen_rects:
                seen_rects.add(rect)
                rects.append(rect)
    return rects


def apply_privacy_mask(
    im: Image.Image,
    logical_rects: List[Tuple[int, int, int, int]],
    *,
    monitor_bounds: Tuple[int, int, int, int],
) -> Tuple[Image.Image, int]:
    """Black out sensitive window bounding boxes in PIL image BEFORE JPEG encoding."""
    if not logical_rects:
        return (im, 0)
    ox, oy, lw, lh = monitor_bounds
    if lw <= 0 or lh <= 0 or im.width <= 0 or im.height <= 0:
        return (im, 0)

    sx = im.width / float(lw)
    sy = im.height / float(lh)
    draw = ImageDraw.Draw(im)
    masked = 0
    for rx, ry, rw, rh in logical_rects:
        px1 = max(0, min(im.width - 1, int(round((rx - ox) * sx))))
        py1 = max(0, min(im.height - 1, int(round((ry - oy) * sy))))
        px2 = max(0, min(im.width - 1, int(round((rx + rw - ox) * sx))))
        py2 = max(0, min(im.height - 1, int(round((ry + rh - oy) * sy))))
        if px2 > px1 and py2 > py1:
            draw.rectangle([px1, py1, px2, py2], fill=_PRIVACY_FILL_RGB, outline=_PRIVACY_BORDER_RGB, width=2)
            masked += 1
    return (im, masked)


def resolve_scope_window(
    scope_window: Optional[str],
    *,
    active_window: Optional[Dict[str, Any]],
    clients: List[Dict[str, Any]],
    active_workspace_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Find the Hyprland window matching scope_window ('active' or class/title substring)."""
    target = str(scope_window or "").strip()
    if not target:
        return None
    low = target.lower()

    def _has_geom(w: Optional[Dict[str, Any]]) -> bool:
        if not isinstance(w, dict):
            return False
        at, sz = w.get("at"), w.get("size")
        return (
            isinstance(at, (list, tuple))
            and isinstance(sz, (list, tuple))
            and len(at) >= 2
            and len(sz) >= 2
            and int(sz[0]) > 4
            and int(sz[1]) > 4
        )

    if low in ("active", "@active", "focused"):
        return active_window if _has_geom(active_window) else None

    def _matches(w: Dict[str, Any]) -> bool:
        for key in ("class", "initialClass", "title", "initialTitle"):
            val = str(w.get(key) or "").lower()
            if val and low in val:
                return True
        return False

    if _has_geom(active_window) and _matches(active_window):  # type: ignore[arg-type]
        return active_window

    fallback: Optional[Dict[str, Any]] = None
    for c in clients:
        if not _has_geom(c):
            continue
        if c.get("mapped") is False or c.get("hidden") is True:
            continue
        if not _matches(c):
            continue
        ws_obj = c.get("workspace")
        ws_id = ws_obj.get("id") if isinstance(ws_obj, dict) else c.get("ws")
        if active_workspace_id is None or ws_id == active_workspace_id or bool(c.get("pinned")):
            return c
        if fallback is None:
            fallback = c
    return fallback


def crop_image_to_window(
    im: Image.Image,
    window: Dict[str, Any],
    *,
    monitor_bounds: Tuple[int, int, int, int],
) -> Tuple[Image.Image, Tuple[int, int, int, int]]:
    """Crop PIL image to a Hyprland window's geometry and return updated logical bounds."""
    ox, oy, lw, lh = monitor_bounds
    if lw <= 0 or lh <= 0 or im.width <= 0 or im.height <= 0:
        return (im, monitor_bounds)
    at = window.get("at")
    sz = window.get("size")
    if not isinstance(at, (list, tuple)) or not isinstance(sz, (list, tuple)) or len(at) < 2 or len(sz) < 2:
        return (im, monitor_bounds)

    wx, wy = int(at[0]), int(at[1])
    ww, wh = int(sz[0]), int(sz[1])
    cx1 = max(ox, wx)
    cy1 = max(oy, wy)
    cx2 = min(ox + lw, wx + ww)
    cy2 = min(oy + lh, wy + wh)
    cw, ch = cx2 - cx1, cy2 - cy1
    if cw < 8 or ch < 8:
        return (im, monitor_bounds)

    sx = im.width / float(lw)
    sy = im.height / float(lh)
    px1 = max(0, min(im.width - 1, int(round((cx1 - ox) * sx))))
    py1 = max(0, min(im.height - 1, int(round((cy1 - oy) * sy))))
    px2 = max(px1 + 1, min(im.width, int(round((cx2 - ox) * sx))))
    py2 = max(py1 + 1, min(im.height, int(round((cy2 - oy) * sy))))
    if px2 - px1 < 8 or py2 - py1 < 8:
        return (im, monitor_bounds)

    return (im.crop((px1, py1, px2, py2)), (cx1, cy1, cw, ch))


FRAME_GUARD_LIT_THRESHOLD: int = 24
FRAME_GUARD_DEFAULT_LIMIT: float = 0.005
FRAME_GUARD_DEFAULT_PAD: int = 6


def _normalize_allowed_rects(rects: Sequence[Sequence[Any]]) -> List[Tuple[int, int, int, int]]:
    """Validate and coerce window rects to positive-area (x, y, w, h) tuples."""
    clean: List[Tuple[int, int, int, int]] = []
    for r in rects:
        if not isinstance(r, (list, tuple)) or len(r) < 4:
            continue
        try:
            x, y, w, h = int(r[0]), int(r[1]), int(r[2]), int(r[3])
        except (TypeError, ValueError):
            continue
        if w > 0 and h > 0:
            clean.append((x, y, w, h))
    return clean


def lit_outside_rects(
    image_or_jpeg: Union[Image.Image, bytes, bytearray],
    rects: Sequence[Sequence[Any]],
    *,
    pad: int = FRAME_GUARD_DEFAULT_PAD,
    lit_threshold: int = FRAME_GUARD_LIT_THRESHOLD,
) -> float:
    """Return fraction of lit pixels (luminance > lit_threshold) outside allowed window rects.

    Clean-room adaptation inspired by walidboulanouar/freefall (MIT License).
    Each rect is ``(x, y, w, h)`` in frame pixel coordinates and grown by ``pad``
    pixels on every edge to tolerate JPEG block bleed. Fails closed (returns 1.0)
    if no valid rects are provided. Returns 0.0 when allowed rects cover the
    entire frame.
    """
    valid_rects = _normalize_allowed_rects(rects)
    if not valid_rects:
        return 1.0

    if isinstance(image_or_jpeg, Image.Image):
        gray = image_or_jpeg.convert("L")
    elif isinstance(image_or_jpeg, (bytes, bytearray)):
        if not image_or_jpeg:
            return 1.0
        with Image.open(io.BytesIO(image_or_jpeg)) as im:
            gray = im.convert("L")
    else:
        return 1.0

    if gray.width <= 0 or gray.height <= 0:
        return 1.0

    pad_px = max(0, int(pad))
    keep = Image.new("L", gray.size, 255)
    draw = ImageDraw.Draw(keep)
    for x, y, w, h in valid_rects:
        draw.rectangle((x - pad_px, y - pad_px, x + w + pad_px, y + h + pad_px), fill=0)

    outside_mask = np.asarray(keep, dtype=np.uint8) == 255
    outside_count = int(outside_mask.sum())
    if outside_count == 0:
        return 0.0

    lit_mask = np.asarray(gray, dtype=np.uint8) > int(lit_threshold)
    lit_outside = int((lit_mask & outside_mask).sum())
    return float(lit_outside) / float(outside_count)


class FrameGuard:
    """Fail-closed pixel leak verifier for window-scoped frames.

    Verifies that at most ``limit`` (default 0.5% = 0.005) of pixels outside
    known allowed window rects have grayscale luminance > ``lit_threshold`` (24)
    after growing each allowed rect by ``pad`` px (6). Once tripped, refuses
    subsequent frames until ``reset()`` is called (e.g. on scope change).
    """

    def __init__(
        self,
        *,
        limit: float = FRAME_GUARD_DEFAULT_LIMIT,
        lit_threshold: int = FRAME_GUARD_LIT_THRESHOLD,
        pad: int = FRAME_GUARD_DEFAULT_PAD,
        fail_closed_on_trip: bool = True,
    ) -> None:
        self._lock = threading.Lock()
        self.limit: float = max(0.0, float(limit))
        self.lit_threshold: int = int(lit_threshold)
        self.pad: int = max(0, int(pad))
        self.fail_closed_on_trip: bool = bool(fail_closed_on_trip)
        self.passed: int = 0
        self.blocked: int = 0
        self.worst_leak_frac: float = 0.0
        self.tripped: bool = False
        self.trip_reason: Optional[str] = None

    def verify(
        self,
        image_or_jpeg: Union[Image.Image, bytes, bytearray],
        allowed_rects: Sequence[Sequence[Any]],
    ) -> Tuple[bool, float]:
        """Verify frame against allowed window rects; returns (passed, leak_frac)."""
        with self._lock:
            if self.tripped and self.fail_closed_on_trip:
                self.blocked += 1
                return (False, self.worst_leak_frac)

        valid_rects = _normalize_allowed_rects(allowed_rects)
        if not valid_rects:
            with self._lock:
                self.blocked += 1
                self.worst_leak_frac = max(self.worst_leak_frac, 1.0)
                self.tripped = True
                self.trip_reason = "no allowed window rects (fail-closed)"
            return (False, 1.0)

        try:
            frac = lit_outside_rects(
                image_or_jpeg,
                valid_rects,
                pad=self.pad,
                lit_threshold=self.lit_threshold,
            )
        except Exception as exc:
            with self._lock:
                self.blocked += 1
                self.worst_leak_frac = max(self.worst_leak_frac, 1.0)
                self.tripped = True
                self.trip_reason = f"frame decode error (fail-closed): {exc}"
            return (False, 1.0)

        with self._lock:
            self.worst_leak_frac = max(self.worst_leak_frac, frac)
            if frac <= self.limit:
                self.passed += 1
                return (True, frac)
            self.blocked += 1
            self.tripped = True
            self.trip_reason = (
                f"frame leaked {frac:.2%} lit pixels outside allowed window rects "
                f"(limit {self.limit:.2%})"
            )
            return (False, frac)

    def check(
        self,
        image_or_jpeg: Union[Image.Image, bytes, bytearray],
        allowed_rects: Sequence[Sequence[Any]],
    ) -> bool:
        """Return True iff frame passes the fail-closed leak check."""
        ok, _ = self.verify(image_or_jpeg, allowed_rects)
        return ok

    __call__ = check

    def reset(self, *, clear_stats: bool = False) -> None:
        """Clear trip latch (e.g. when scope changes); optionally clear counters."""
        with self._lock:
            self.tripped = False
            self.trip_reason = None
            if clear_stats:
                self.passed = 0
                self.blocked = 0
                self.worst_leak_frac = 0.0

    def stats(self) -> Dict[str, Any]:
        """Return JSON-serializable FrameGuard telemetry dict."""
        with self._lock:
            return {
                "passed": self.passed,
                "blocked": self.blocked,
                "worst_leak_frac": round(self.worst_leak_frac, 6),
                "tripped": self.tripped,
                "trip_reason": self.trip_reason,
                "limit": self.limit,
                "lit_threshold": self.lit_threshold,
                "pad": self.pad,
            }


def _compute_scoped_allowed_rects(
    scoped_win: Dict[str, Any],
    *,
    monitor_bounds: Tuple[int, int, int, int],
    frame_bounds: Tuple[int, int, int, int],
    frame_size: Tuple[int, int],
) -> List[Tuple[int, int, int, int]]:
    """Map a scoped Hyprland window rect into encoded frame pixel coordinates."""
    ox, oy, lw, lh = monitor_bounds
    fx, fy, fw, fh = frame_bounds
    pw, ph = frame_size
    if lw <= 0 or lh <= 0 or fw <= 0 or fh <= 0 or pw <= 0 or ph <= 0:
        return []
    at = scoped_win.get("at")
    sz = scoped_win.get("size")
    if not isinstance(at, (list, tuple)) or not isinstance(sz, (list, tuple)) or len(at) < 2 or len(sz) < 2:
        return []
    wx, wy = int(at[0]), int(at[1])
    ww, wh = int(sz[0]), int(sz[1])
    cx1 = max(ox, wx)
    cy1 = max(oy, wy)
    cx2 = min(ox + lw, wx + ww)
    cy2 = min(oy + lh, wy + wh)
    if cx2 <= cx1 or cy2 <= cy1:
        return []
    sx = pw / float(fw)
    sy = ph / float(fh)
    ax1 = max(0, min(pw, int(round((cx1 - fx) * sx))))
    ay1 = max(0, min(ph, int(round((cy1 - fy) * sy))))
    ax2 = max(0, min(pw, int(round((cx2 - fx) * sx))))
    ay2 = max(0, min(ph, int(round((cy2 - fy) * sy))))
    if ax2 <= ax1 or ay2 <= ay1:
        return []
    return [(ax1, ay1, ax2 - ax1, ay2 - ay1)]


def _filter_atspi_against_privacy(
    elements: List[Dict[str, Any]],
    privacy_rects: List[Tuple[int, int, int, int]],
    region_bounds: Tuple[int, int, int, int],
) -> List[Dict[str, Any]]:
    """Drop AT-SPI elements whose center lies inside any privacy-masked window rect."""
    if not elements or not privacy_rects:
        return elements
    rx, ry, rw, rh = region_bounds
    if rw <= 0 or rh <= 0:
        return elements
    filtered: List[Dict[str, Any]] = []
    evicted_ids: List[int] = []
    for el in elements:
        cx = rx + (float(el.get("x", 0)) + float(el.get("w", 0)) * 0.5) * rw / 1000.0
        cy = ry + (float(el.get("y", 0)) + float(el.get("h", 0)) * 0.5) * rh / 1000.0
        blocked = any(px <= cx <= px + pw and py <= cy <= py + ph for px, py, pw, ph in privacy_rects)
        if blocked:
            el_id = el.get("id")
            if isinstance(el_id, int) and not isinstance(el_id, bool):
                evicted_ids.append(el_id)
        else:
            filtered.append(el)
    if evicted_ids:
        evict_element_ids(evicted_ids)
    return filtered


class WaylandScreencopyClient:
    """Pure-Python zwlr_screencopy_manager_v1 capture backend using memfd + wl_shm."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sock: Optional[socket.socket] = None
        self._rx_buf: bytearray = bytearray()
        self._next_id: int = 4
        self._shm_id: Optional[int] = None
        self._sc_id: Optional[int] = None
        self._sc_ver: int = 0
        self._outputs: Dict[str, Tuple[int, int]] = {}  # name -> (wl_output_id, transform)
        self._default_output: Optional[Tuple[int, int]] = None
        # Persistent SHM buffer cache
        self._shm_fd: Optional[int] = None
        self._shm_mm: Optional[mmap.mmap] = None
        self._pool_id: Optional[int] = None
        self._buf_id: Optional[int] = None
        self._buf_spec: Optional[Tuple[int, int, int, int]] = None  # (fmt, w, h, stride)

    def _alloc_id(self) -> int:
        oid = self._next_id
        self._next_id += 1
        return oid

    def _release_shm(self) -> None:
        if self._sock is not None:
            cleanup = b""
            if self._buf_id is not None:
                cleanup += _wl_msg(self._buf_id, 0)  # wl_buffer.destroy
            if self._pool_id is not None:
                cleanup += _wl_msg(self._pool_id, 1)  # wl_shm_pool.destroy
            if cleanup:
                try:
                    self._sock.sendall(cleanup)
                except OSError:
                    pass
        self._buf_id = None
        self._pool_id = None
        self._buf_spec = None
        if self._shm_mm is not None:
            try:
                self._shm_mm.close()
            except Exception:
                pass
            self._shm_mm = None
        if self._shm_fd is not None:
            try:
                os.close(self._shm_fd)
            except OSError:
                pass
            self._shm_fd = None

    def close(self) -> None:
        with self._lock:
            self._close_unlocked()

    def _close_unlocked(self) -> None:
        self._release_shm()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._rx_buf.clear()
        self._shm_id = None
        self._sc_id = None
        self._sc_ver = 0
        self._outputs.clear()
        self._default_output = None

    def _recv_events(self, deadline: float) -> List[Tuple[int, int, bytes]]:
        if self._sock is None:
            return []
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("Wayland screencopy timeout")
        self._sock.settimeout(min(0.35, rem))
        chunk = self._sock.recv(65536)
        if not chunk:
            raise ConnectionError("Wayland display closed")
        self._rx_buf.extend(chunk)
        events: List[Tuple[int, int, bytes]] = []
        off = 0
        buf = self._rx_buf
        while off + 8 <= len(buf):
            obj_id, sz_op = struct.unpack_from("<II", buf, off)
            sz, op = sz_op >> 16, sz_op & 0xFFFF
            if sz < 8 or off + sz > len(buf):
                break
            payload = bytes(buf[off + 8 : off + sz])
            if obj_id == 1 and op == 0:
                raise RuntimeError("Wayland display protocol error")
            events.append((obj_id, op, payload))
            off += sz
        if off:
            del self._rx_buf[:off]
        return events

    def _connect_unlocked(self, timeout_s: float = 0.6) -> bool:
        self._close_unlocked()
        env = hypr_env()
        wd = env.get("WAYLAND_DISPLAY") or "wayland-1"
        rt = Path(env.get("XDG_RUNTIME_DIR") or str(_RT_DIR))
        sock_path = rt / wd
        if not sock_path.exists():
            return False

        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(min(0.4, timeout_s))
        s.connect(str(sock_path))
        self._sock = s
        self._next_id = 4
        self._rx_buf.clear()

        deadline = time.monotonic() + timeout_s
        # wl_display(1).get_registry(2) + wl_display(1).sync(3)
        s.sendall(_wl_msg(1, 1, struct.pack("<I", 2)) + _wl_msg(1, 0, struct.pack("<I", 3)))

        globals_map: Dict[str, Tuple[int, int]] = {}
        raw_outputs: List[Tuple[int, int]] = []
        done = False
        while not done:
            for obj_id, op, payload in self._recv_events(deadline):
                if obj_id == 2 and op == 0 and len(payload) >= 12:
                    name, slen = struct.unpack_from("<II", payload, 0)
                    iface = payload[8 : 8 + max(0, slen - 1)].decode("utf-8", "ignore")
                    padded = (slen + 3) & ~3
                    if 8 + padded + 4 <= len(payload):
                        (ver,) = struct.unpack_from("<I", payload, 8 + padded)
                        if iface == "wl_output":
                            raw_outputs.append((name, ver))
                        else:
                            globals_map[iface] = (name, ver)
                elif obj_id == 3 and op == 0:
                    done = True

        if "wl_shm" not in globals_map or "zwlr_screencopy_manager_v1" not in globals_map or not raw_outputs:
            self._close_unlocked()
            return False

        shm_name, shm_ver = globals_map["wl_shm"]
        self._shm_id = self._alloc_id()
        sc_name, sc_ver = globals_map["zwlr_screencopy_manager_v1"]
        self._sc_id = self._alloc_id()
        self._sc_ver = min(sc_ver, 3)

        bind_msgs = bytearray()
        bind_msgs += _wl_msg(
            2, 0, struct.pack("<I", shm_name) + _pack_wl_str("wl_shm") + struct.pack("<II", min(shm_ver, 1), self._shm_id)
        )
        bind_msgs += _wl_msg(
            2,
            0,
            struct.pack("<I", sc_name)
            + _pack_wl_str("zwlr_screencopy_manager_v1")
            + struct.pack("<II", self._sc_ver, self._sc_id),
        )

        xdg_out_mgr_id: Optional[int] = None
        if "zxdg_output_manager_v1" in globals_map:
            xm_name, xm_ver = globals_map["zxdg_output_manager_v1"]
            xdg_out_mgr_id = self._alloc_id()
            bind_msgs += _wl_msg(
                2,
                0,
                struct.pack("<I", xm_name)
                + _pack_wl_str("zxdg_output_manager_v1")
                + struct.pack("<II", min(xm_ver, 3), xdg_out_mgr_id),
            )

        out_ids: List[int] = []
        xdg_to_out: Dict[int, int] = {}
        out_names: Dict[int, str] = {}
        out_transforms: Dict[int, int] = {}

        for o_name, o_ver in raw_outputs:
            oid = self._alloc_id()
            out_ids.append(oid)
            out_transforms[oid] = 0
            bind_msgs += _wl_msg(
                2, 0, struct.pack("<I", o_name) + _pack_wl_str("wl_output") + struct.pack("<II", min(o_ver, 4), oid)
            )
            if xdg_out_mgr_id is not None and o_ver < 4:
                xid = self._alloc_id()
                xdg_to_out[xid] = oid
                bind_msgs += _wl_msg(xdg_out_mgr_id, 1, struct.pack("<II", xid, oid))

        sync_cb = self._alloc_id()
        bind_msgs += _wl_msg(1, 0, struct.pack("<I", sync_cb))
        s.sendall(bytes(bind_msgs))

        done = False
        while not done:
            for obj_id, op, payload in self._recv_events(deadline):
                if obj_id in out_transforms:
                    if op == 0 and len(payload) >= 24:
                        # wl_output.geometry: 5 ints, make str, model str, transform int
                        off = 20
                        if off + 4 <= len(payload):
                            (mlen,) = struct.unpack_from("<I", payload, off)
                            off += 4 + ((mlen + 3) & ~3)
                        if off + 4 <= len(payload):
                            (mdlen,) = struct.unpack_from("<I", payload, off)
                            off += 4 + ((mdlen + 3) & ~3)
                        if off + 4 <= len(payload):
                            (transform,) = struct.unpack_from("<i", payload, off)
                            out_transforms[obj_id] = transform
                    elif op == 4 and len(payload) >= 4:
                        (slen,) = struct.unpack_from("<I", payload, 0)
                        out_names[obj_id] = payload[4 : 4 + max(0, slen - 1)].decode("utf-8", "ignore")
                elif obj_id in xdg_to_out and op == 3 and len(payload) >= 4:
                    (slen,) = struct.unpack_from("<I", payload, 0)
                    out_names[xdg_to_out[obj_id]] = payload[4 : 4 + max(0, slen - 1)].decode("utf-8", "ignore")
                elif obj_id == sync_cb and op == 0:
                    done = True

        self._outputs.clear()
        for oid in out_ids:
            pair = (oid, out_transforms.get(oid, 0))
            if self._default_output is None:
                self._default_output = pair
            nm = out_names.get(oid)
            if nm:
                self._outputs[nm] = pair
        return self._default_output is not None

    def _ensure_shm_buffer(self, fmt: int, w: int, h: int, stride: int) -> int:
        spec = (fmt, w, h, stride)
        if self._buf_spec == spec and self._buf_id is not None and self._shm_mm is not None:
            return self._buf_id
        self._release_shm()
        size = stride * h
        fd = os.memfd_create("awdive-sc", 0)
        try:
            os.ftruncate(fd, size)
            mm = mmap.mmap(fd, size, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
        except Exception:
            os.close(fd)
            raise
        pool_id = self._alloc_id()
        buf_id = self._alloc_id()
        assert self._sock is not None and self._shm_id is not None
        # wl_shm.create_pool(pool_id, fd, size)
        msg_pool = _wl_msg(self._shm_id, 0, struct.pack("<Ii", pool_id, size))
        self._sock.sendmsg([msg_pool], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [fd]))])
        # wl_shm_pool.create_buffer(buf_id, offset=0, width, height, stride, format)
        self._sock.sendall(_wl_msg(pool_id, 0, struct.pack("<IiiiiI", buf_id, 0, w, h, stride, fmt)))
        self._shm_fd = fd
        self._shm_mm = mm
        self._pool_id = pool_id
        self._buf_id = buf_id
        self._buf_spec = spec
        return buf_id

    def capture_output(self, output_name: str = "", *, timeout_s: float = 0.65) -> Optional[Image.Image]:
        """Capture an output into an RGB PIL Image via zwlr_screencopy_manager_v1."""
        with self._lock:
            for attempt in range(2):
                try:
                    if self._sock is None or self._sc_id is None or self._default_output is None:
                        if not self._connect_unlocked(timeout_s=timeout_s):
                            return None
                    target = self._outputs.get(output_name) if output_name else None
                    if target is None:
                        target = self._default_output
                    if target is None or self._sock is None or self._sc_id is None:
                        return None
                    out_id, transform = target
                    return self._capture_once_unlocked(out_id, transform, timeout_s=timeout_s)
                except Exception:
                    self._close_unlocked()
                    if attempt == 1:
                        return None
            return None

    def _capture_once_unlocked(self, out_id: int, transform: int, *, timeout_s: float) -> Optional[Image.Image]:
        assert self._sock is not None and self._sc_id is not None
        deadline = time.monotonic() + timeout_s
        frame_id = self._alloc_id()
        # capture_output(frame, overlay_cursor=0, output)
        self._sock.sendall(_wl_msg(self._sc_id, 0, struct.pack("<IiI", frame_id, 0, out_id)))

        fmt: Optional[int] = None
        w = h = stride = 0
        got_buffer_done = False
        try:
            while True:
                for obj_id, op, payload in self._recv_events(deadline):
                    if obj_id != frame_id:
                        continue
                    if op == 0 and len(payload) >= 16:
                        fmt, w, h, stride = struct.unpack_from("<IIII", payload, 0)
                    elif op == 6:
                        got_buffer_done = True
                    elif op == 3:
                        return None
                if fmt is not None and (self._sc_ver < 3 or got_buffer_done):
                    break

            raw_mode = _WL_SHM_FORMAT_DECODERS.get(fmt)  # type: ignore[arg-type]
            if raw_mode is None or w <= 0 or h <= 0 or stride < w * 4:
                return None

            buf_id = self._ensure_shm_buffer(fmt, w, h, stride)  # type: ignore[arg-type]
            self._sock.sendall(_wl_msg(frame_id, 0, struct.pack("<I", buf_id)))

            ready = False
            flags = 0
            while not ready:
                for obj_id, op, payload in self._recv_events(deadline):
                    if obj_id != frame_id:
                        continue
                    if op == 1 and len(payload) >= 4:
                        (flags,) = struct.unpack_from("<I", payload, 0)
                    elif op == 2:
                        ready = True
                    elif op == 3:
                        return None

            assert self._shm_mm is not None
            im = Image.frombuffer("RGB", (w, h), self._shm_mm, "raw", raw_mode, stride, 1)
            im = im.convert("RGB") if im.mode != "RGB" else im.copy()
            if flags & 1:
                im = im.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
            if transform == 1:
                im = im.transpose(Image.Transpose.ROTATE_90)
            elif transform == 2:
                im = im.transpose(Image.Transpose.ROTATE_180)
            elif transform == 3:
                im = im.transpose(Image.Transpose.ROTATE_270)
            return im
        finally:
            try:
                self._sock.sendall(_wl_msg(frame_id, 1))  # zwlr_screencopy_frame_v1.destroy
            except OSError:
                pass


@dataclass
class ScreenFrame:
    ts: float
    jpeg_bytes: bytes
    b64_jpeg: str
    width: int
    height: int
    logical_w: int
    logical_h: int
    monitor_x: int
    monitor_y: int
    monitor_name: str
    delta_score: float = 0.0
    active_window: Dict[str, Any] = field(default_factory=dict)
    open_windows: List[Dict[str, Any]] = field(default_factory=list)
    cursor_norm: Tuple[int, int] = (500, 500)
    atspi_elements: List[Dict[str, Any]] = field(default_factory=list)
    capture_backend: str = "grim"
    privacy_masked_count: int = 0
    scoped_window: Optional[str] = None
    dirty_rects: List[Dict[str, Any]] = field(default_factory=list)
    dirty_crops: List[Dict[str, Any]] = field(default_factory=list)
    dirty_pct: float = 100.0


class LiveScreenStream:
    """Background continuous screen frame capture with screencopy, privacy shield, and AT-SPI."""

    def __init__(
        self,
        fps: float = 3.5,
        max_dim: int = 960,
        quality: int = 72,
        *,
        target_dims: Optional[Tuple[int, int]] = None,
        privacy_mask: bool = True,
        scope_window: Optional[str] = None,
        dirty_threshold: float = DEFAULT_DIFF_THRESHOLD,
        max_dirty_crops: int = DEFAULT_MAX_CROPS,
    ) -> None:
        self._fps = max(1.0, min(10.0, float(fps)))
        self._max_dim = max(512, min(1600, int(max_dim)))
        if target_dims is not None and int(target_dims[0]) >= 64 and int(target_dims[1]) >= 64:
            self._target_dims: Optional[Tuple[int, int]] = (int(target_dims[0]), int(target_dims[1]))
        else:
            self._target_dims = None
        self._quality = max(45, min(92, int(quality)))
        self._privacy_mask = bool(privacy_mask)
        self._scope_window = self._normalize_scope(scope_window)
        self._last_scope_missing: Optional[str] = None
        self._lock = threading.Lock()
        self._dirty_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._latest: Optional[ScreenFrame] = None
        self._prev_thumb: Optional[np.ndarray] = None
        self._dirty_tracker = DirtyTileTracker(
            diff_threshold=dirty_threshold,
            max_crops=max_dirty_crops,
        )
        self._last_frame_key: Optional[Tuple[str, Optional[str]]] = None
        self._frames_captured = 0
        self._last_capture_ms = 0.0
        self._backend_capture_ms = 0.0
        self._capture_backend = "screencopy"
        self._last_atspi_ms = 0.0
        self._last_atspi_count = 0
        self._last_privacy_masked = 0
        self._last_dirty_pct = 100.0
        self._last_dirty_rect_count = 0
        self._last_dirty_ms = 0.0
        self._frame_guard = FrameGuard()
        self._screencopy = WaylandScreencopyClient()

    @property
    def frame_guard(self) -> FrameGuard:
        """Expose the fail-closed FrameGuard instance for inspection or tuning."""
        return self._frame_guard

    @staticmethod
    def _normalize_scope(window_class_or_none: Optional[str]) -> Optional[str]:
        if window_class_or_none is None:
            return None
        cleaned = str(window_class_or_none).strip()
        return cleaned if cleaned else None

    def set_scope(self, window_class_or_none: Optional[str]) -> Optional[str]:
        """Set optional window-scoped capture (window class/title substring, 'active', or None)."""
        val = self._normalize_scope(window_class_or_none)
        with self._lock:
            self._scope_window = val
            self._prev_thumb = None
        with self._dirty_lock:
            self._dirty_tracker.reset()
            self._last_frame_key = None
        self._frame_guard.reset()
        return val

    def set_privacy_mask(self, enabled: bool) -> bool:
        """Enable or disable live privacy redaction of sensitive windows before JPEG encoding."""
        flag = bool(enabled)
        with self._lock:
            self._privacy_mask = flag
        return flag

    def configure(
        self,
        *,
        fps: Optional[float] = None,
        max_dim: Optional[int] = None,
        target_dims: Optional[Tuple[int, int]] = None,
        quality: Optional[int] = None,
        privacy_mask: Optional[bool] = None,
        scope_window: Optional[str] = None,
    ) -> None:
        reset_dirty = False
        with self._lock:
            if fps is not None:
                self._fps = max(1.0, min(10.0, float(fps)))
            if max_dim is not None:
                self._max_dim = max(512, min(1600, int(max_dim)))
            if target_dims is not None:
                tw, th = int(target_dims[0]), int(target_dims[1])
                self._target_dims = (tw, th) if (tw >= 64 and th >= 64) else None
            if quality is not None:
                self._quality = max(45, min(92, int(quality)))
            if privacy_mask is not None:
                self._privacy_mask = bool(privacy_mask)
            if scope_window is not None:
                new_scope = self._normalize_scope(scope_window)
                if new_scope != self._scope_window:
                    self._scope_window = new_scope
                    self._last_scope_missing = None
                    self._prev_thumb = None
                    reset_dirty = True
        if reset_dirty:
            with self._dirty_lock:
                self._dirty_tracker.reset()
                self._last_frame_key = None
            self._frame_guard.reset()

    def _capture_raw_image(self, mon_name: str, quality: int) -> Tuple[Optional[Image.Image], str, float]:
        """Capture monitor pixels via zwlr_screencopy_manager_v1, falling back to grim."""
        t0 = time.monotonic()
        im = self._screencopy.capture_output(mon_name)
        if im is not None:
            return (im, "screencopy", round((time.monotonic() - t0) * 1000.0, 1))

        t1 = time.monotonic()
        cmd = ["grim", "-t", "jpeg", "-q", str(quality)]
        if mon_name:
            cmd.extend(["-o", mon_name])
        cmd.append("-")
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=2.5, env=hypr_env())
            if r.returncode != 0 or not r.stdout:
                return (None, "grim", round((time.monotonic() - t1) * 1000.0, 1))
            im = Image.open(io.BytesIO(r.stdout)).convert("RGB")
            return (im, "grim", round((time.monotonic() - t1) * 1000.0, 1))
        except Exception:
            return (None, "grim", round((time.monotonic() - t1) * 1000.0, 1))

    def capture_once(self) -> Optional[ScreenFrame]:
        t0 = time.monotonic()
        with self._lock:
            max_dim = self._max_dim
            target_dims = self._target_dims
            quality = self._quality
            privacy_enabled = self._privacy_mask
            scope_target = self._scope_window

        # Fast path: single batched Hyprland .socket.sock round-trip (<2ms vs 4 subprocess forks)
        # when hyprctl helpers have not been monkeypatched by tests.
        batch_snap: Optional[Dict[str, Any]] = None
        if (
            hyprctl is _DEFAULT_HYPRCTL
            and get_focused_monitor is _DEFAULT_GET_FOCUSED_MONITOR
            and get_cursor_pos is _DEFAULT_GET_CURSOR_POS
        ):
            batch_snap = hypr_batch_snapshot()

        if batch_snap is not None:
            mons = batch_snap.get("monitors") or []
            mon = next((m for m in mons if isinstance(m, dict) and m.get("focused")), None)
            if mon is None:
                mon = next((m for m in mons if isinstance(m, dict)), {"name": "eDP-1", "x": 0, "y": 0, "width": 1920, "height": 1080, "scale": 1.0})
        else:
            mon = get_focused_monitor()
        mon_name = str(mon.get("name") or "")
        ox, oy, lw, lh, _ = monitor_logical_bounds(mon)
        active_ws_id: Optional[int] = None
        if isinstance(mon.get("activeWorkspace"), dict):
            active_ws_id = mon["activeWorkspace"].get("id")

        im, backend, backend_ms = self._capture_raw_image(mon_name, quality)
        if im is None:
            return None

        # Gather lightweight Hyprland window context (needed for privacy mask, scope, and AT-SPI)
        aw_raw: Dict[str, Any] = {}
        cl_raw: List[Dict[str, Any]] = []
        aw: Dict[str, Any] = {}
        wins: List[Dict[str, Any]] = []
        visible_pids: set[int] = set()
        try:
            parsed_aw = batch_snap["active_window"] if batch_snap is not None else json.loads(hyprctl("activewindow", "-j") or "{}")
            if isinstance(parsed_aw, dict):
                aw_raw = parsed_aw
                aw_sensitive = privacy_enabled and is_sensitive_window(aw_raw)
                aw = {
                    "class": aw_raw.get("class") or "",
                    "title": "[REDACTED]" if aw_sensitive else str(aw_raw.get("title") or "")[:120],
                    "workspace": (aw_raw.get("workspace") or {}).get("name") or "",
                    "at": aw_raw.get("at") or [0, 0],
                    "size": aw_raw.get("size") or [0, 0],
                    "pid": aw_raw.get("pid") or 0,
                }
                if aw_raw.get("pid"):
                    visible_pids.add(int(aw_raw["pid"]))
        except Exception:
            pass
        try:
            parsed_cl = batch_snap["clients"] if batch_snap is not None else json.loads(hyprctl("clients", "-j") or "[]")
            if isinstance(parsed_cl, list):
                cl_raw = [c for c in parsed_cl if isinstance(c, dict)]
                for c in cl_raw:
                    ws_id = (c.get("workspace") or {}).get("id")
                    if c.get("pid") and c.get("mapped") is not False and c.get("hidden") is not True:
                        if active_ws_id is None or ws_id == active_ws_id or bool(c.get("pinned")):
                            visible_pids.add(int(c["pid"]))
                for c in cl_raw[:12]:
                    cls = str(c.get("class") or "")
                    title = str(c.get("title") or "")[:70]
                    if cls and title and not cls.startswith("awnix-"):
                        c_sensitive = privacy_enabled and is_sensitive_window(c)
                        wins.append(
                            {
                                "class": cls,
                                "title": "[REDACTED]" if c_sensitive else title,
                                "ws": (c.get("workspace") or {}).get("id"),
                                "at": c.get("at"),
                                "size": c.get("size"),
                            }
                        )
        except Exception:
            pass

        monitor_bounds = (ox, oy, lw, lh)
        privacy_rects: List[Tuple[int, int, int, int]] = []
        privacy_masked_count = 0
        eff_ox, eff_oy, eff_lw, eff_lh = ox, oy, lw, lh
        matched_scope_name: Optional[str] = None

        try:
            # 1) Privacy mask sensitive windows BEFORE cropping, resizing, and JPEG encoding!
            if privacy_enabled:
                privacy_rects = collect_privacy_rects(
                    cl_raw,
                    active_workspace_id=active_ws_id,
                    monitor_bounds=monitor_bounds,
                    active_window=aw_raw or None,
                )
                if privacy_rects:
                    im, privacy_masked_count = apply_privacy_mask(
                        im, privacy_rects, monitor_bounds=monitor_bounds
                    )

            # 2) Optional window-scoped crop — FAIL CLOSED if scoped window is missing!
            scoped_win: Optional[Dict[str, Any]] = None
            if scope_target:
                scoped_win = resolve_scope_window(
                    scope_target,
                    active_window=aw_raw or None,
                    clients=cl_raw,
                    active_workspace_id=active_ws_id,
                )
                if scoped_win is None:
                    with self._lock:
                        self._last_scope_missing = scope_target
                    return None
                with self._lock:
                    self._last_scope_missing = None
                im, (eff_ox, eff_oy, eff_lw, eff_lh) = crop_image_to_window(
                    im, scoped_win, monitor_bounds=monitor_bounds
                )
                matched_scope_name = str(scoped_win.get("class") or scoped_win.get("title") or scope_target)
            else:
                with self._lock:
                    self._last_scope_missing = None

            hi_res_im = im
            orig_w, orig_h = hi_res_im.size
            if target_dims is not None:
                cap_w = max(32, (int(target_dims[0]) // 32) * 32)
                cap_h = max(32, (int(target_dims[1]) // 32) * 32)
                scale = min(1.0, cap_w / float(max(1, orig_w)), cap_h / float(max(1, orig_h)))
                new_w = max(32, min(cap_w, int(round((orig_w * scale) / 32.0)) * 32))
                new_h = max(32, min(cap_h, int(round((orig_h * scale) / 32.0)) * 32))
                im_scaled = hi_res_im.resize((new_w, new_h), Image.Resampling.BILINEAR) if (orig_w, orig_h) != (new_w, new_h) else hi_res_im
            elif max(orig_w, orig_h) > max_dim:
                scale = max_dim / float(max(orig_w, orig_h))
                new_w = max(1, int(round(orig_w * scale)))
                new_h = max(1, int(round(orig_h * scale)))
                im_scaled = hi_res_im.resize((new_w, new_h), Image.Resampling.BILINEAR)
            else:
                im_scaled = hi_res_im
            w, h = im_scaled.size
            out = io.BytesIO()
            im_scaled.save(out, format="JPEG", quality=quality, optimize=False)
            scaled_jpg = out.getvalue()

            # 2b) Fail-closed FrameGuard verification when scope_window is active and allowed rects are known
            if scope_target and scoped_win is not None:
                allowed_rects = _compute_scoped_allowed_rects(
                    scoped_win,
                    monitor_bounds=monitor_bounds,
                    frame_bounds=(eff_ox, eff_oy, eff_lw, eff_lh),
                    frame_size=(w, h),
                )
                guard_ok, _leak_frac = self._frame_guard.verify(scaled_jpg, allowed_rects)
                if not guard_ok:
                    return None

            # Compute fast perceptual dirty tiles on 128x80 grayscale thumbnail + 32-aligned hi-res crops
            frame_key = (mon_name, matched_scope_name)
            with self._dirty_lock:
                if self._last_frame_key is not None and self._last_frame_key != frame_key:
                    self._dirty_tracker.reset()
                self._last_frame_key = frame_key
                dirty_res = self._dirty_tracker.update(im_scaled, full_image=hi_res_im, extract_crops=True)
                self._prev_thumb = self._dirty_tracker.prev_thumb
            delta = dirty_res.delta_score
            dirty_rects = dirty_res.dirty_rects
            dirty_crops = dirty_res.dirty_crops
            dirty_pct = dirty_res.dirty_pct
            dirty_ms = dirty_res.elapsed_ms
        except Exception:
            return None

        cpos = batch_snap["cursor_pos"] if (batch_snap is not None and batch_snap.get("cursor_pos") is not None) else get_cursor_pos()
        cnorm = (500, 500)
        if cpos and eff_lw > 0 and eff_lh > 0:
            cnorm = (
                max(0, min(1000, int(round((cpos[0] - eff_ox) * 1000.0 / eff_lw)))),
                max(0, min(1000, int(round((cpos[1] - eff_oy) * 1000.0 / eff_lh)))),
            )

        # 3) Budgeted AT-SPI 2.0 interactive element collection (skipped if capture ran slow or active window is sensitive)
        atspi_elements: List[Dict[str, Any]] = []
        atspi_ms = 0.0
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        active_is_sensitive = privacy_enabled and is_sensitive_window(aw_raw)
        if elapsed_ms < _ATSPI_SKIP_CAPTURE_MS and not active_is_sensitive:
            t_atspi = time.monotonic()
            remaining_budget = min(_ATSPI_BUDGET_MS, max(25.0, _ATSPI_SKIP_CAPTURE_MS - elapsed_ms))
            atspi_elements = collect_atspi_elements(
                region_bounds=(eff_ox, eff_oy, eff_lw, eff_lh),
                active_window=aw_raw or None,
                visible_pids=visible_pids,
                timeout_ms=remaining_budget,
            )
            if privacy_rects and atspi_elements:
                atspi_elements = _filter_atspi_against_privacy(
                    atspi_elements, privacy_rects, (eff_ox, eff_oy, eff_lw, eff_lh)
                )
            atspi_ms = round((time.monotonic() - t_atspi) * 1000.0, 1)

        frame = ScreenFrame(
            ts=time.time(),
            jpeg_bytes=scaled_jpg,
            b64_jpeg=base64.b64encode(scaled_jpg).decode("ascii"),
            width=w,
            height=h,
            logical_w=eff_lw,
            logical_h=eff_lh,
            monitor_x=eff_ox,
            monitor_y=eff_oy,
            monitor_name=mon_name,
            delta_score=round(delta, 2),
            active_window=aw,
            open_windows=wins,
            cursor_norm=cnorm,
            atspi_elements=atspi_elements,
            capture_backend=backend,
            privacy_masked_count=privacy_masked_count,
            scoped_window=matched_scope_name,
            dirty_rects=dirty_rects,
            dirty_crops=dirty_crops,
            dirty_pct=dirty_pct,
        )
        total_ms = round((time.monotonic() - t0) * 1000.0, 1)
        with self._lock:
            self._latest = frame
            self._frames_captured += 1
            self._last_capture_ms = total_ms
            self._backend_capture_ms = backend_ms
            self._capture_backend = backend
            self._last_atspi_ms = atspi_ms
            self._last_atspi_count = len(atspi_elements)
            self._last_privacy_masked = privacy_masked_count
            self._last_dirty_pct = dirty_pct
            self._last_dirty_rect_count = len(dirty_rects)
            self._last_dirty_ms = dirty_ms
        return frame

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="awdive-stream", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._screencopy.close()

    def _loop(self) -> None:
        while not self._stop.is_set():
            t0 = time.monotonic()
            self.capture_once()
            period = 1.0 / max(1.0, self._fps)
            rem = period - (time.monotonic() - t0)
            if rem > 0:
                self._stop.wait(rem)

    def get_latest(self, *, max_age_s: float = 0.8) -> Optional[ScreenFrame]:
        with self._lock:
            f = self._latest
        if f is None or (time.time() - f.ts) > max_age_s:
            return self.capture_once()
        return f

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "running": bool(self._thread and self._thread.is_alive() and not self._stop.is_set()),
                "fps_target": self._fps,
                "max_dim": self._max_dim,
                "frames_captured": self._frames_captured,
                "last_capture_ms": self._last_capture_ms,
                "backend_capture_ms": self._backend_capture_ms,
                "capture_backend": self._capture_backend,
                "latest_delta": self._latest.delta_score if self._latest else 0.0,
                "dirty_pct": self._latest.dirty_pct if self._latest else self._last_dirty_pct,
                "dirty_rect_count": len(self._latest.dirty_rects) if self._latest else self._last_dirty_rect_count,
                "dirty_ms": self._last_dirty_ms,
                "privacy_mask": self._privacy_mask,
                "privacy_masked_count": self._last_privacy_masked,
                "scope_window": self._scope_window,
                "scope_missing": self._last_scope_missing,
                "atspi_count": self._last_atspi_count,
                "atspi_ms": self._last_atspi_ms,
                "frame_guard": self._frame_guard.stats(),
            }
