"""Pure-Python native Wayland Virtual Pointer + Virtual Keyboard driver for Hyprland/wlroots.

Speaks the Wayland wire protocol directly over $XDG_RUNTIME_DIR/$WAYLAND_DISPLAY using:
  - zwlr_virtual_pointer_manager_v1 (motion, smooth glide, left/right/middle/double click, drag, scroll)
  - zwp_virtual_keyboard_manager_v1 (XKB keymap via memfd + SCM_RIGHTS, real key presses & combos)
  - Clipboard-preserving Unicode typing fallback via wl-copy/wl-paste + Hyprland sendshortcut
  - Physical-mouse takeover detector (instantly pauses awdive if human moves the mouse!)

Zero root, zero uinput, zero ydotool/wtype required.
"""
from __future__ import annotations

import array
import ctypes
import json
import math
import os
import shutil
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

RT_DIR = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")

# Linux evdev button codes
BTN_LEFT = 0x110    # 272
BTN_RIGHT = 0x111   # 273
BTN_MIDDLE = 0x112  # 274

# Minimal US evdev keycode table (Linux input-event-codes.h)
KEY_MAP: Dict[str, int] = {
    "escape": 1, "esc": 1,
    "1": 2, "2": 3, "3": 4, "4": 5, "5": 6, "6": 7, "7": 8, "8": 9, "9": 10, "0": 11,
    "minus": 12, "-": 12, "equal": 13, "=": 13, "backspace": 14, "tab": 15,
    "q": 16, "w": 17, "e": 18, "r": 19, "t": 20, "y": 21, "u": 22, "i": 23, "o": 24, "p": 25,
    "bracketleft": 26, "[": 26, "bracketright": 27, "]": 27, "return": 28, "enter": 28,
    "ctrl": 29, "control": 29, "ctrl_l": 29,
    "a": 30, "s": 31, "d": 32, "f": 33, "g": 34, "h": 35, "j": 36, "k": 37, "l": 38,
    "semicolon": 39, ";": 39, "apostrophe": 40, "'": 40, "grave": 41, "`": 41,
    "shift": 42, "shift_l": 42, "backslash": 43, "\\": 43,
    "z": 44, "x": 45, "c": 46, "v": 47, "b": 48, "n": 49, "m": 50,
    "comma": 51, ",": 51, "period": 52, ".": 52, "slash": 53, "/": 53,
    "shift_r": 54, "alt": 56, "alt_l": 56, "space": 57, " ": 57, "capslock": 58,
    "f1": 59, "f2": 60, "f3": 61, "f4": 62, "f5": 63, "f6": 64,
    "f7": 65, "f8": 66, "f9": 67, "f10": 68, "f11": 87, "f12": 88,
    "home": 102, "up": 103, "page_up": 104, "pageup": 104,
    "left": 105, "right": 106, "end": 107, "down": 108,
    "page_down": 109, "pagedown": 109, "insert": 110, "delete": 111, "del": 111,
    "super": 125, "meta": 125, "win": 125, "super_l": 125,
}

SHIFT_CHAR_MAP: Dict[str, str] = {
    "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7", "*": "8", "(": "9", ")": "0",
    "_": "-", "+": "=", "{": "[", "}": "]", "|": "\\", ":": ";", '"': "'", "~": "`", "<": ",", ">": ".", "?": "/",
}

# XKB modifier bitmasks (standard US pc105 layout)
MOD_SHIFT = 1 << 0
MOD_LOCK = 1 << 1
MOD_CTRL = 1 << 2
MOD_ALT = 1 << 3
MOD_SUPER = 1 << 6

MOD_NAME_MAP: Dict[str, Tuple[int, int]] = {
    "shift": (KEY_MAP["shift"], MOD_SHIFT),
    "ctrl": (KEY_MAP["ctrl"], MOD_CTRL),
    "control": (KEY_MAP["ctrl"], MOD_CTRL),
    "alt": (KEY_MAP["alt"], MOD_ALT),
    "super": (KEY_MAP["super"], MOD_SUPER),
    "meta": (KEY_MAP["super"], MOD_SUPER),
    "win": (KEY_MAP["super"], MOD_SUPER),
}


def hypr_env() -> Dict[str, str]:
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", str(RT_DIR))
    if not env.get("WAYLAND_DISPLAY"):
        for cand in sorted(RT_DIR.glob("wayland-*")):
            if cand.is_socket():
                env["WAYLAND_DISPLAY"] = cand.name
                break
    if not env.get("HYPRLAND_INSTANCE_SIGNATURE"):
        hypr_dir = RT_DIR / "hypr"
        if hypr_dir.is_dir():
            sigs = sorted(
                (p.name for p in hypr_dir.iterdir() if p.is_dir()),
                key=lambda n: (hypr_dir / n).stat().st_mtime,
                reverse=True,
            )
            if sigs:
                env["HYPRLAND_INSTANCE_SIGNATURE"] = sigs[0]
    return env


def hypr_socket_path(env: Optional[Dict[str, str]] = None) -> Optional[Path]:
    """Locate Hyprland command Unix socket ($XDG_RUNTIME_DIR/hypr/<sig>/.socket.sock)."""
    e = env if env is not None else hypr_env()
    sig = str(e.get("HYPRLAND_INSTANCE_SIGNATURE") or "").strip()
    if not sig:
        return None
    rt = Path(e.get("XDG_RUNTIME_DIR") or str(RT_DIR))
    sock_p = rt / "hypr" / sig / ".socket.sock"
    try:
        return sock_p if sock_p.is_socket() else None
    except OSError:
        return None


def hypr_ipc_raw(command: str, *, timeout: float = 0.35, env: Optional[Dict[str, str]] = None) -> Optional[str]:
    """Send a single raw Hyprland IPC command over .socket.sock (0 subprocesses)."""
    sock_p = hypr_socket_path(env)
    if sock_p is None:
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(sock_p))
            s.sendall(command.encode("utf-8"))
            chunks: List[bytes] = []
            total = 0
            while total < 2 * 1024 * 1024:
                buf = s.recv(65536)
                if not buf:
                    break
                chunks.append(buf)
                total += len(buf)
        return b"".join(chunks).decode("utf-8", errors="replace").strip()
    except OSError:
        return None


def hypr_batch_snapshot(*, timeout: float = 0.35) -> Optional[Dict[str, Any]]:
    """Fetch monitors, activewindow, clients, and cursorpos in ONE Hyprland .socket.sock round-trip (<2ms)."""
    raw = hypr_ipc_raw("[[BATCH]]j/monitors;j/activewindow;j/clients;cursorpos", timeout=timeout)
    if not raw:
        return None
    parts = raw.split("\n\n\n")
    if len(parts) < 4:
        return None
    try:
        monitors = json.loads(parts[0])
        active_window = json.loads(parts[1])
        clients = json.loads(parts[2])
    except ValueError:
        return None
    cpos: Optional[Tuple[int, int]] = None
    c_raw = parts[3].strip()
    if "," in c_raw:
        try:
            xs, ys = c_raw.split(",", 1)
            cpos = (int(xs.strip()), int(ys.strip()))
        except ValueError:
            cpos = None
    return {
        "monitors": monitors if isinstance(monitors, list) else [],
        "active_window": active_window if isinstance(active_window, dict) else {},
        "clients": clients if isinstance(clients, list) else [],
        "cursor_pos": cpos,
    }


def hyprctl(*args: str, timeout: float = 1.2) -> str:
    try:
        r = subprocess.run(
            ["hyprctl", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=hypr_env(),
        )
        return (r.stdout or "").strip()
    except Exception:
        return ""


AWDIVE_SUBMAP = "awdive_active"


def set_hyprland_submap(name: Optional[str] = None) -> bool:
    """Switch Hyprland keybind submap ('awdive_active' or 'reset'). Fail-soft."""
    target = (name or "reset").strip() or "reset"
    out = hyprctl("dispatch", "submap", target)
    return out.lower() == "ok"


def enter_takeover_submap() -> bool:
    """Enter the global awdive active-drive submap for Esc×2 abort."""
    return set_hyprland_submap(AWDIVE_SUBMAP)


def reset_takeover_submap() -> bool:
    """Fail-safe reset of the Hyprland submap back to default."""
    return set_hyprland_submap("reset")


def get_active_window_info() -> Dict[str, Any]:
    """Return active Hyprland window metadata dict ({class, title, ...}) or {}."""
    try:
        raw = json.loads(hyprctl("activewindow", "-j") or "{}")
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def get_cursor_pos() -> Optional[Tuple[int, int]]:
    raw = hyprctl("cursorpos")
    if "," not in raw:
        return None
    try:
        xs, ys = raw.split(",", 1)
        return (int(xs.strip()), int(ys.strip()))
    except Exception:
        return None


def get_all_monitors() -> List[Dict[str, Any]]:
    """Return all enabled Hyprland monitor metadata dicts (falls back to single default monitor)."""
    try:
        mons = json.loads(hyprctl("monitors", "-j") or "[]")
        if isinstance(mons, list):
            active = [m for m in mons if isinstance(m, dict) and not m.get("disabled")]
            if active:
                return active
    except Exception:
        pass
    return [{"name": "eDP-1", "x": 0, "y": 0, "width": 1920, "height": 1080, "scale": 1.0, "focused": True}]


def get_monitor_by_name(
    name: str, monitors: Optional[List[Dict[str, Any]]] = None
) -> Optional[Dict[str, Any]]:
    """Find a connected monitor dict by exact (or case-insensitive) connector name."""
    target = str(name or "").strip()
    if not target:
        return None
    mons = monitors if monitors is not None else get_all_monitors()
    for m in mons:
        if str(m.get("name") or "") == target:
            return m
    low = target.lower()
    for m in mons:
        if str(m.get("name") or "").lower() == low:
            return m
    return None


def get_focused_monitor() -> Dict[str, Any]:
    try:
        mons = json.loads(hyprctl("monitors", "-j") or "[]")
        if isinstance(mons, list) and mons:
            for m in mons:
                if isinstance(m, dict) and m.get("focused"):
                    return m
            for m in mons:
                if isinstance(m, dict):
                    return m
    except Exception:
        pass
    return {"name": "eDP-1", "x": 0, "y": 0, "width": 1920, "height": 1080, "scale": 1.0}


def monitor_logical_bounds(
    mon: Optional[Dict[str, Any]] = None,
    *,
    monitor_name: Optional[str] = None,
) -> Tuple[int, int, int, int, float]:
    if mon is not None:
        m = mon
    elif monitor_name:
        m = get_monitor_by_name(monitor_name) or get_focused_monitor()
    else:
        m = get_focused_monitor()
    scale = max(0.5, float(m.get("scale") or 1.0))
    pw = int(m.get("width") or 1920)
    ph = int(m.get("height") or 1080)
    # Hyprland transform 1 or 3 swaps width/height
    if int(m.get("transform") or 0) in (1, 3, 5, 7):
        pw, ph = ph, pw
    lw = max(1, int(round(pw / scale)))
    lh = max(1, int(round(ph / scale)))
    ox = int(m.get("x") or 0)
    oy = int(m.get("y") or 0)
    return (ox, oy, lw, lh, scale)


def virtual_desktop_bounds(
    monitors: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[int, int, int, int]:
    """Compute union logical bounding box (min_x, min_y, total_w, total_h) across all monitors."""
    mons = monitors if monitors is not None else get_all_monitors()
    if not mons:
        ox, oy, lw, lh, _ = monitor_logical_bounds()
        return (ox, oy, lw, lh)
    rects = [monitor_logical_bounds(m) for m in mons]
    min_x = min(r[0] for r in rects)
    min_y = min(r[1] for r in rects)
    max_x = max(r[0] + r[2] for r in rects)
    max_y = max(r[1] + r[3] for r in rects)
    total_w = max(1, max_x - min_x)
    total_h = max(1, max_y - min_y)
    return (min_x, min_y, total_w, total_h)


def _generate_xkb_keymap_bytes() -> Optional[bytes]:
    """Generate a valid US XKB keymap string using libxkbcommon.so.0 (zero external CLI deps)."""
    try:
        lib = ctypes.CDLL("libxkbcommon.so.0")
        lib.xkb_context_new.argtypes = [ctypes.c_int]
        lib.xkb_context_new.restype = ctypes.c_void_p
        lib.xkb_context_unref.argtypes = [ctypes.c_void_p]
        lib.xkb_keymap_new_from_names.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
        lib.xkb_keymap_new_from_names.restype = ctypes.c_void_p
        lib.xkb_keymap_get_as_string.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.xkb_keymap_get_as_string.restype = ctypes.c_void_p
        lib.xkb_keymap_unref.argtypes = [ctypes.c_void_p]
        libc = ctypes.CDLL("libc.so.6")
        libc.free.argtypes = [ctypes.c_void_p]

        ctx = lib.xkb_context_new(0)
        if not ctx:
            return None
        try:
            kmap = lib.xkb_keymap_new_from_names(ctx, None, 0)
            if not kmap:
                return None
            try:
                ptr = lib.xkb_keymap_get_as_string(kmap, 1)  # XKB_KEYMAP_FORMAT_TEXT_V1 = 1
                if not ptr:
                    return None
                try:
                    raw = ctypes.string_at(ptr)
                    return raw + b"\x00"
                finally:
                    libc.free(ptr)
            finally:
                lib.xkb_keymap_unref(kmap)
        finally:
            lib.xkb_context_unref(ctx)
    except Exception:
        return None


def _pack_wl_str(s: str) -> bytes:
    b = s.encode("utf-8") + b"\x00"
    pad = (4 - (len(b) % 4)) % 4
    return struct.pack("<I", len(b)) + b + (b"\x00" * pad)


def _wl_msg(obj_id: int, opcode: int, payload: bytes = b"") -> bytes:
    size = 8 + len(payload)
    return struct.pack("<II", obj_id, (size << 16) | opcode) + payload


class WaylandVirtualInput:
    """Native Wayland virtual pointer + virtual keyboard session on Hyprland/wlroots."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sock: Optional[socket.socket] = None
        self._next_id = 4
        self._globals: Dict[str, Tuple[int, int]] = {}
        self._seat_id: Optional[int] = None
        self._vp_mgr_id: Optional[int] = None
        self._vp_id: Optional[int] = None
        self._vk_mgr_id: Optional[int] = None
        self._vk_id: Optional[int] = None
        self._connected = False
        self._keymap_sent = False

        # Takeover tracking: last synthetic cursor target & timestamp
        self._last_synth_pos: Optional[Tuple[int, int]] = None
        self._last_synth_ts: float = 0.0
        self._in_synthetic_motion: bool = False
        self._takeover_flag = threading.Event()
        self._on_cursor_step: Optional[Callable[[int, int], None]] = None

    def set_cursor_callback(self, cb: Optional[Callable[[int, int], None]]) -> None:
        self._on_cursor_step = cb

    def reset_takeover(self) -> None:
        self._takeover_flag.clear()
        pos = get_cursor_pos()
        if pos is not None:
            self._last_synth_pos = pos
            self._last_synth_ts = time.monotonic()

    @property
    def takeover_triggered(self) -> bool:
        return self._takeover_flag.is_set()

    def check_physical_takeover(self, threshold_px: int = 22) -> bool:
        """Return True if the physical mouse moved away from our last synthetic cursor location."""
        if self._takeover_flag.is_set():
            return True
        if self._last_synth_pos is None:
            return False
        cur = get_cursor_pos()
        if cur is None:
            return False
        dx = cur[0] - self._last_synth_pos[0]
        dy = cur[1] - self._last_synth_pos[1]
        if math.hypot(dx, dy) > max(10, int(threshold_px)):
            self._takeover_flag.set()
            return True
        return False

    def _alloc_id(self) -> int:
        oid = self._next_id
        self._next_id += 1
        return oid

    def _now_ms(self) -> int:
        return int(time.monotonic() * 1000) & 0xFFFFFFFF

    def _drain_nonblocking(self) -> None:
        if not self._sock:
            return
        self._sock.setblocking(False)
        try:
            while True:
                data = self._sock.recv(16384)
                if not data:
                    break
        except (BlockingIOError, OSError):
            pass
        finally:
            try:
                self._sock.settimeout(0.5)
            except OSError:
                pass

    def connect(self) -> Dict[str, Any]:
        with self._lock:
            self.close()
            env = hypr_env()
            wd = env.get("WAYLAND_DISPLAY", "wayland-1")
            sock_path = Path(env.get("XDG_RUNTIME_DIR", str(RT_DIR))) / wd
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.connect(str(sock_path))
            s.settimeout(0.45)
            self._sock = s
            self._next_id = 4
            self._globals.clear()

            # wl_display(1).get_registry(2) + sync(3)
            s.sendall(_wl_msg(1, 1, struct.pack("<I", 2)) + _wl_msg(1, 0, struct.pack("<I", 3)))
            buf = b""
            done = False
            deadline = time.monotonic() + 0.6
            while not done and time.monotonic() < deadline:
                try:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                    # Check if callback(3).done(0) arrived
                    off = 0
                    while off + 8 <= len(buf):
                        obj, sz_op = struct.unpack_from("<II", buf, off)
                        sz, op = sz_op >> 16, sz_op & 0xFFFF
                        if sz < 8 or off + sz > len(buf):
                            break
                        if obj == 3 and op == 0:
                            done = True
                        off += sz
                except socket.timeout:
                    break

            off = 0
            while off + 8 <= len(buf):
                obj, sz_op = struct.unpack_from("<II", buf, off)
                sz, op = sz_op >> 16, sz_op & 0xFFFF
                if sz < 8 or off + sz > len(buf):
                    break
                if obj == 2 and op == 0:
                    name, slen = struct.unpack_from("<II", buf, off + 8)
                    iface = buf[off + 16 : off + 16 + slen - 1].decode("utf-8", "ignore")
                    padded = (slen + 3) & ~3
                    (ver,) = struct.unpack_from("<I", buf, off + 16 + padded)
                    self._globals[iface] = (name, ver)
                off += sz

            # Bind wl_seat
            if "wl_seat" in self._globals:
                name, ver = self._globals["wl_seat"]
                self._seat_id = self._alloc_id()
                s.sendall(
                    _wl_msg(
                        2,
                        0,
                        struct.pack("<I", name)
                        + _pack_wl_str("wl_seat")
                        + struct.pack("<II", min(ver, 7), self._seat_id),
                    )
                )

            # Bind zwlr_virtual_pointer_manager_v1
            if "zwlr_virtual_pointer_manager_v1" in self._globals:
                name, ver = self._globals["zwlr_virtual_pointer_manager_v1"]
                self._vp_mgr_id = self._alloc_id()
                self._vp_id = self._alloc_id()
                s.sendall(
                    _wl_msg(
                        2,
                        0,
                        struct.pack("<I", name)
                        + _pack_wl_str("zwlr_virtual_pointer_manager_v1")
                        + struct.pack("<II", min(ver, 2), self._vp_mgr_id),
                    )
                    + _wl_msg(self._vp_mgr_id, 0, struct.pack("<II", self._seat_id or 0, self._vp_id))
                )

            # Bind zwp_virtual_keyboard_manager_v1
            if "zwp_virtual_keyboard_manager_v1" in self._globals and self._seat_id:
                name, ver = self._globals["zwp_virtual_keyboard_manager_v1"]
                self._vk_mgr_id = self._alloc_id()
                self._vk_id = self._alloc_id()
                s.sendall(
                    _wl_msg(
                        2,
                        0,
                        struct.pack("<I", name)
                        + _pack_wl_str("zwp_virtual_keyboard_manager_v1")
                        + struct.pack("<II", min(ver, 1), self._vk_mgr_id),
                    )
                    + _wl_msg(self._vk_mgr_id, 0, struct.pack("<II", self._seat_id, self._vk_id))
                )
                self._send_keymap()

            self._sync()
            self._connected = True
            return {
                "ok": True,
                "virtual_pointer": self._vp_id is not None,
                "virtual_keyboard": self._vk_id is not None and self._keymap_sent,
                "seat": self._seat_id is not None,
            }

    def _send_keymap(self) -> None:
        if not self._sock or not self._vk_id:
            return
        kbytes = _generate_xkb_keymap_bytes()
        if not kbytes:
            return
        fd = os.memfd_create("awdive-keymap", 0)
        try:
            os.write(fd, kbytes)
            os.lseek(fd, 0, os.SEEK_SET)
            # zwp_virtual_keyboard_v1.keymap(format=1, size=len) with fd in SCM_RIGHTS
            msg = _wl_msg(self._vk_id, 0, struct.pack("<II", 1, len(kbytes)))
            self._sock.sendmsg([msg], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [fd]))])
            self._keymap_sent = True
        finally:
            os.close(fd)

    def _sync(self) -> None:
        if not self._sock:
            return
        cb = self._alloc_id()
        try:
            self._sock.sendall(_wl_msg(1, 0, struct.pack("<I", cb)))
            self._drain_nonblocking()
        except OSError:
            self._connected = False

    def ensure_connected(self) -> None:
        if not self._connected or self._sock is None:
            self.connect()

    def close(self) -> None:
        with self._lock:
            if self._sock:
                try:
                    self._sock.close()
                except OSError:
                    pass
            self._sock = None
            self._connected = False
            self._vp_id = None
            self._vk_id = None
            self._keymap_sent = False

    def _move_raw(
        self,
        lx: int,
        ly: int,
        *,
        monitor_name: Optional[str] = None,
        span_all_monitors: bool = False,
    ) -> Tuple[int, int]:
        """Move pointer to logical coordinates (lx, ly) using virtual pointer or hyprctl fallback.

        When ``span_all_monitors=True``, clamps against the full multi-monitor virtual desktop union.
        When ``monitor_name`` is specified, clamps against that monitor's logical bounds.
        Virtual pointer absolute extents map against the multi-monitor union whenever multiple
        monitors are active (identical to single-monitor bounds on 1-monitor setups).
        """
        if span_all_monitors:
            vx, vy, vw, vh = virtual_desktop_bounds()
            ox, oy, lw, lh = vx, vy, vw, vh
        elif monitor_name:
            mons = get_all_monitors()
            target = get_monitor_by_name(monitor_name, mons)
            ox, oy, lw, lh, _ = (
                monitor_logical_bounds(target) if target is not None else monitor_logical_bounds()
            )
            vx, vy, vw, vh = virtual_desktop_bounds(mons) if len(mons) > 1 else (ox, oy, lw, lh)
        else:
            ox, oy, lw, lh, _ = monitor_logical_bounds()
            mons = get_all_monitors()
            if len(mons) > 1:
                vx, vy, vw, vh = virtual_desktop_bounds(mons)
            else:
                vx, vy, vw, vh = ox, oy, lw, lh

        cx = max(ox, min(ox + lw - 1, int(round(lx))))
        cy = max(oy, min(oy + lh - 1, int(round(ly))))
        rel_x = max(0, min(vw - 1, cx - vx))
        rel_y = max(0, min(vh - 1, cy - vy))
        with self._lock:
            self.ensure_connected()
            if self._sock and self._vp_id:
                t_ms = self._now_ms()
                self._sock.sendall(
                    _wl_msg(self._vp_id, 1, struct.pack("<IIIII", t_ms, rel_x, rel_y, vw, vh))
                    + _wl_msg(self._vp_id, 4)
                )
                self._drain_nonblocking()
            else:
                hyprctl("dispatch", "movecursor", str(cx), str(cy))
            self._last_synth_pos = (cx, cy)
            self._last_synth_ts = time.monotonic()
        if self._on_cursor_step:
            try:
                self._on_cursor_step(cx, cy)
            except Exception:
                pass
        return (cx, cy)

    def move_smooth(
        self,
        tx: int,
        ty: int,
        *,
        speed: str = "fast",
        takeover_threshold_px: int = 22,
        monitor_name: Optional[str] = None,
        span_all_monitors: bool = False,
    ) -> Tuple[bool, Tuple[int, int]]:
        """Smoothly glide cursor to (tx, ty) while watching for physical user mouse takeover."""
        cur = get_cursor_pos() or (tx, ty)
        if speed == "instant":
            pos = self._move_raw(tx, ty, monitor_name=monitor_name, span_all_monitors=span_all_monitors)
            return (True, pos)

        dist = math.hypot(tx - cur[0], ty - cur[1])
        if dist < 4:
            pos = self._move_raw(tx, ty, monitor_name=monitor_name, span_all_monitors=span_all_monitors)
            return (True, pos)

        if speed == "smooth":
            duration = min(0.38, max(0.10, dist / 2400.0))
            steps = max(8, min(28, int(duration * 75)))
        else:  # "fast"
            duration = min(0.16, max(0.04, dist / 5200.0))
            steps = max(4, min(14, int(duration * 80)))

        sx, sy = cur
        step_dt = duration / steps
        self._last_synth_pos = cur
        last_pos = (tx, ty)
        for i in range(1, steps + 1):
            if self._takeover_flag.is_set():
                return (False, self._last_synth_pos or cur)
            # Check physical divergence mid-glide every 3rd step
            if i > 1 and (i % 3 == 0):
                live = get_cursor_pos()
                if live and self._last_synth_pos:
                    if math.hypot(live[0] - self._last_synth_pos[0], live[1] - self._last_synth_pos[1]) > max(26, takeover_threshold_px + 12):
                        self._takeover_flag.set()
                        return (False, live)
            t = i / steps
            # Cubic ease-out
            e = 1.0 - (1.0 - t) ** 3
            nx = int(round(sx + (tx - sx) * e))
            ny = int(round(sy + (ty - sy) * e))
            last_pos = self._move_raw(
                nx, ny, monitor_name=monitor_name, span_all_monitors=span_all_monitors
            )
            time.sleep(step_dt)
        return (True, last_pos)

    def norm_to_logical(
        self,
        x_norm: float,
        y_norm: float,
        *,
        monitor_name: Optional[str] = None,
        span_all_monitors: bool = False,
    ) -> Tuple[int, int]:
        """Convert normalized 0..1000 coordinates to logical Hyprland screen coordinates.

        Defaults to the focused monitor (backwards-compatible single-monitor behavior).
        Pass ``monitor_name`` for a specific connected monitor, or ``span_all_monitors=True``
        to map across the union virtual desktop bounding box.
        """
        if span_all_monitors:
            ox, oy, lw, lh = virtual_desktop_bounds()
        elif monitor_name:
            ox, oy, lw, lh, _ = monitor_logical_bounds(monitor_name=monitor_name)
        else:
            ox, oy, lw, lh, _ = monitor_logical_bounds()
        nx = max(0.0, min(1000.0, float(x_norm))) / 1000.0
        ny = max(0.0, min(1000.0, float(y_norm))) / 1000.0
        return (ox + int(round(nx * lw)), oy + int(round(ny * lh)))

    def button(self, btn_code: int, pressed: bool) -> None:
        with self._lock:
            self.ensure_connected()
            if not self._sock or not self._vp_id:
                return
            t_ms = self._now_ms()
            self._sock.sendall(
                _wl_msg(self._vp_id, 2, struct.pack("<III", t_ms, btn_code, 1 if pressed else 0))
                + _wl_msg(self._vp_id, 4)
            )
            self._drain_nonblocking()

    def click(
        self,
        lx: int,
        ly: int,
        *,
        button: str = "left",
        clicks: int = 1,
        speed: str = "fast",
        takeover_threshold_px: int = 22,
        monitor_name: Optional[str] = None,
        span_all_monitors: bool = False,
    ) -> bool:
        ok, _ = self.move_smooth(
            lx,
            ly,
            speed=speed,
            takeover_threshold_px=takeover_threshold_px,
            monitor_name=monitor_name,
            span_all_monitors=span_all_monitors,
        )
        if not ok:
            return False
        time.sleep(0.025)
        code = BTN_RIGHT if button == "right" else (BTN_MIDDLE if button == "middle" else BTN_LEFT)
        for i in range(max(1, int(clicks))):
            if self._takeover_flag.is_set():
                return False
            self.button(code, True)
            time.sleep(0.025)
            self.button(code, False)
            if i + 1 < clicks:
                time.sleep(0.055)
        return True

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        button: str = "left",
        speed: str = "smooth",
        takeover_threshold_px: int = 22,
        monitor_name: Optional[str] = None,
        span_all_monitors: bool = False,
    ) -> bool:
        ok, _ = self.move_smooth(
            x1,
            y1,
            speed=speed,
            takeover_threshold_px=takeover_threshold_px,
            monitor_name=monitor_name,
            span_all_monitors=span_all_monitors,
        )
        if not ok:
            return False
        code = BTN_RIGHT if button == "right" else BTN_LEFT
        self.button(code, True)
        time.sleep(0.04)
        ok2, _ = self.move_smooth(
            x2,
            y2,
            speed="smooth",
            takeover_threshold_px=takeover_threshold_px,
            monitor_name=monitor_name,
            span_all_monitors=span_all_monitors,
        )
        time.sleep(0.03)
        self.button(code, False)
        return ok2

    def scroll(
        self,
        lx: int,
        ly: int,
        dy: float = 0.0,
        dx: float = 0.0,
        *,
        speed: str = "fast",
        monitor_name: Optional[str] = None,
        span_all_monitors: bool = False,
    ) -> bool:
        ok, _ = self.move_smooth(
            lx,
            ly,
            speed=speed,
            monitor_name=monitor_name,
            span_all_monitors=span_all_monitors,
        )
        if not ok:
            return False
        with self._lock:
            self.ensure_connected()
            if not self._sock or not self._vp_id:
                return False
            # Positive dy = scroll down (Wayland axis 0 positive value)
            steps = max(1, min(12, int(round(abs(dy) / 1.0)) or 3))
            sign_y = 1 if dy > 0 else (-1 if dy < 0 else 0)
            sign_x = 1 if dx > 0 else (-1 if dx < 0 else 0)
            for _ in range(steps):
                if self._takeover_flag.is_set():
                    return False
                t_ms = self._now_ms()
                msgs = _wl_msg(self._vp_id, 5, struct.pack("<I", 0))  # axis_source = wheel
                if sign_y:
                    val_fixed = int(sign_y * 15.0 * 256)
                    msgs += _wl_msg(self._vp_id, 7, struct.pack("<IIii", t_ms, 0, val_fixed, sign_y))
                if sign_x:
                    val_fixed_x = int(sign_x * 15.0 * 256)
                    msgs += _wl_msg(self._vp_id, 7, struct.pack("<IIii", t_ms, 1, val_fixed_x, sign_x))
                msgs += _wl_msg(self._vp_id, 4)
                self._sock.sendall(msgs)
                self._drain_nonblocking()
                time.sleep(0.02)
        return True

    def _vk_key(self, keycode: int, pressed: bool) -> None:
        if not self._sock or not self._vk_id:
            return
        t_ms = self._now_ms()
        self._sock.sendall(_wl_msg(self._vk_id, 1, struct.pack("<III", t_ms, keycode, 1 if pressed else 0)))

    def _vk_mods(self, depressed: int) -> None:
        if not self._sock or not self._vk_id:
            return
        self._sock.sendall(_wl_msg(self._vk_id, 2, struct.pack("<IIII", depressed, 0, 0, 0)))

    def press_key_combo(self, combo: str) -> bool:
        """Send a key or modifier combo like 'Return', 'Ctrl+l', 'Ctrl+Shift+T', 'Alt+Tab'."""
        raw = str(combo or "").strip()
        if not raw:
            return False
        parts = [p.strip().lower() for p in raw.replace("-", "+").split("+") if p.strip()]
        mods_bits = 0
        mod_codes: List[int] = []
        main_key: Optional[str] = None
        for p in parts:
            if p in MOD_NAME_MAP and len(parts) > 1:
                kc, bit = MOD_NAME_MAP[p]
                mods_bits |= bit
                mod_codes.append(kc)
            else:
                main_key = p

        if main_key is None and parts:
            main_key = parts[-1]

        kc = KEY_MAP.get(main_key or "")
        with self._lock:
            self.ensure_connected()
            if self._sock and self._vk_id and self._keymap_sent and kc is not None:
                for mc in mod_codes:
                    self._vk_key(mc, True)
                if mods_bits:
                    self._vk_mods(mods_bits)
                time.sleep(0.012)
                self._vk_key(kc, True)
                time.sleep(0.022)
                self._vk_key(kc, False)
                time.sleep(0.012)
                if mods_bits:
                    self._vk_mods(0)
                for mc in reversed(mod_codes):
                    self._vk_key(mc, False)
                self._drain_nonblocking()
                return True

        # Fallback: Hyprland sendshortcut
        hypr_mods = " ".join(p.upper() for p in parts[:-1]) if len(parts) > 1 else ""
        key_sym = parts[-1] if parts else raw
        hypr_sym_map = {
            "enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape",
            "tab": "Tab", "backspace": "BackSpace", "space": "space", "del": "Delete",
            "up": "Up", "down": "Down", "left": "Left", "right": "Right",
        }
        hyprctl("dispatch", "sendshortcut", f"{hypr_mods},{hypr_sym_map.get(key_sym, key_sym)},activewindow")
        return True

    def type_text(self, text: str, *, submit: bool = False) -> bool:
        """Type text natively via virtual keyboard (fast ASCII) or clipboard-preserving paste (Unicode/long)."""
        s = str(text or "")
        if not s:
            if submit:
                self.press_key_combo("Return")
            return True

        # Use direct virtual keyboard typing for short printable ASCII (zero clipboard side-effects!)
        is_simple_ascii = len(s) <= 120 and all(32 <= ord(ch) <= 126 or ch == "\n" for ch in s)
        with self._lock:
            self.ensure_connected()
            if is_simple_ascii and self._sock and self._vk_id and self._keymap_sent:
                for ch in s:
                    if self._takeover_flag.is_set():
                        return False
                    if ch == "\n":
                        self._vk_key(KEY_MAP["return"], True)
                        time.sleep(0.01)
                        self._vk_key(KEY_MAP["return"], False)
                        continue
                    need_shift = False
                    low = ch
                    if "A" <= ch <= "Z":
                        need_shift = True
                        low = ch.lower()
                    elif ch in SHIFT_CHAR_MAP:
                        need_shift = True
                        low = SHIFT_CHAR_MAP[ch]
                    kc = KEY_MAP.get(low)
                    if kc is None:
                        continue
                    if need_shift:
                        self._vk_key(KEY_MAP["shift"], True)
                        self._vk_mods(MOD_SHIFT)
                    self._vk_key(kc, True)
                    time.sleep(0.006)
                    self._vk_key(kc, False)
                    if need_shift:
                        self._vk_mods(0)
                        self._vk_key(KEY_MAP["shift"], False)
                    time.sleep(0.005)
                self._drain_nonblocking()
                if submit:
                    time.sleep(0.025)
                    self.press_key_combo("Return")
                return True

        # Clipboard-preserving paste fallback for long or Unicode strings.
        # Only snapshot/restore text/plain so binary image clipboards are never corrupted,
        # and write a short-lived suppress marker so clipboard history watchers skip synthetic echoes.
        env = hypr_env()
        prev_clip: Optional[bytes] = None
        has_binary_clip = False
        if shutil.which("wl-paste"):
            try:
                lt = subprocess.run(["wl-paste", "--list-types"], capture_output=True, timeout=0.35, env=env)
                types_txt = (lt.stdout or b"").decode("utf-8", errors="ignore").lower() if lt.returncode == 0 else ""
                if any(t in types_txt for t in ("image/png", "image/jpeg", "image/webp")) and "text/plain" not in types_txt:
                    has_binary_clip = True
                if not has_binary_clip:
                    r = subprocess.run(
                        ["wl-paste", "--no-newline", "--type", "text/plain"],
                        capture_output=True,
                        timeout=0.45,
                        env=env,
                    )
                    if r.returncode == 0:
                        prev_clip = r.stdout
            except Exception:
                pass
        if shutil.which("wl-copy"):
            suppress_marker = Path(env.get("XDG_RUNTIME_DIR") or str(RT_DIR)) / "awdive-paste-suppress.ts"
            try:
                suppress_marker.write_text(f"{time.time():.3f}\n", encoding="utf-8")
            except OSError:
                pass
            subprocess.run(
                ["wl-copy", "--type", "text/plain", "--"],
                input=s.encode("utf-8"),
                timeout=1.0,
                env=env,
                check=False,
            )
            time.sleep(0.04)
            # Terminal apps expect Ctrl+Shift+V; GUI apps expect Ctrl+V
            aw = {}
            try:
                aw = json.loads(hyprctl("activewindow", "-j") or "{}")
            except Exception:
                pass
            cls = str(aw.get("class") or "").lower()
            is_term = any(t in cls for t in ("foot", "kitty", "alacritty", "wezterm", "ghostty", "konsole", "gnome-terminal"))
            self.press_key_combo("Ctrl+Shift+v" if is_term else "Ctrl+v")
            if submit:
                time.sleep(0.06)
                self.press_key_combo("Return")
            if prev_clip is not None and not has_binary_clip:
                def _restore() -> None:
                    time.sleep(0.35)
                    try:
                        suppress_marker.write_text(f"{time.time():.3f}\n", encoding="utf-8")
                    except OSError:
                        pass
                    try:
                        subprocess.run(
                            ["wl-copy", "--type", "text/plain", "--"],
                            input=prev_clip,
                            timeout=1.0,
                            env=env,
                            check=False,
                        )
                    except Exception:
                        pass
                threading.Thread(target=_restore, daemon=True).start()
            return True
        return False
