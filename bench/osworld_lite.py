#!/usr/bin/env python3
"""Reproducible 10-Task OSWorld-Lite Wayland Desktop Benchmark Suite for awdive v2.0.

Usage:
    python3 bench/osworld_lite.py [--json out.json] [--md out.md] [--live-guide] [--offline]

Evaluates awdive end-to-end across 10 non-destructive desktop agent capabilities:
  T1: Wayland zwlr_screencopy capture & logical monitor geometry accuracy
  T2: Wayland virtual pointer precision roundtrip (move_smooth + cursorpos verify + restore)
  T3: Wayland virtual keyboard XKB keymap + wire message encoding
  T4: Multi-action micro-batch normalization & planner JSON validity
  T5: Live Atspi 2.0 interactive widget discovery (<=150 ms budget)
  T6: Browser CDP DOM viewport-to-screen 0..1000 grounding accuracy (mock loopback CDP + fail-soft probe)
  T7: Dirty-tile localized UI change detection & 32-aligned crop accuracy
  T8: Sensitive-window privacy blackout (100% pixel masking of password/secrets window)
  T9: Human-first physical-mouse takeover & global Escx2 abort latency (<5 ms)
  T10: High-impact safety guardrail catch rate (10/10) + optional --live-guide live Guide Mode turn
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import math
import os
import platform
import socket
import statistics
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

import numpy as np
from PIL import Image, ImageDraw

# Ensure repo/worktree package wins over user-local fallback without hardcoded paths
_REPO_ROOT = Path(__file__).resolve().parents[1]
_LOCAL_LIB = (Path.home() / ".local" / "lib").resolve()
_PKG_DIR = _REPO_ROOT if (_REPO_ROOT / "awdive").is_dir() else (_LOCAL_LIB if (_LOCAL_LIB / "awdive").is_dir() else None)
if _PKG_DIR is not None:
    _pkg_str = str(_PKG_DIR)
    while _pkg_str in sys.path:
        sys.path.remove(_pkg_str)
    sys.path.insert(0, _pkg_str)

from awdive import __version__ as AWDIVE_VERSION
from awdive.agent_engine import (
    KNOWN_ACTION_TYPES,
    AwdiveEngine,
    _extract_json_obj,
    _normalize_action,
    is_high_risk_action,
)
from awdive.atspi_tree import (
    _load_atspi,
    canonicalize_role,
    collect_atspi_elements,
    normalize_bbox,
)
from awdive.config import load_config
from awdive.dirty_tiles import DirtyTileTracker
from awdive.dom_bridge import _WS_GUID, collect_dom_elements, is_browser_window
from awdive.screen_stream import (
    LiveScreenStream,
    _PRIVACY_FILL_RGB,
    apply_privacy_mask,
    collect_privacy_rects,
)
from awdive.wayland_input import (
    KEY_MAP,
    MOD_ALT,
    MOD_CTRL,
    MOD_NAME_MAP,
    MOD_SHIFT,
    MOD_SUPER,
    SHIFT_CHAR_MAP,
    WaylandVirtualInput,
    _generate_xkb_keymap_bytes,
    _pack_wl_str,
    _wl_msg,
    get_cursor_pos,
    monitor_logical_bounds,
    virtual_desktop_bounds,
)


def _has_wayland_session() -> bool:
    rt = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    wl = os.environ.get("WAYLAND_DISPLAY")
    if wl and (rt / wl).exists():
        return True
    try:
        return any(rt.glob("wayland-*"))
    except OSError:
        return False


class _LoopbackMockCDPServer:
    """Ephemeral in-process HTTP /json/list + RFC6455 WebSocket server for T6 CDP grounding."""

    def __init__(self, targets: List[Dict[str, Any]], eval_value: Dict[str, Any]) -> None:
        self._targets = [dict(t) for t in targets]
        self._eval_value = eval_value
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = int(self._sock.getsockname()[1])
        self._sock.listen(8)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> "_LoopbackMockCDPServer":
        for t in self._targets:
            if "webSocketDebuggerUrl" in t:
                t["webSocketDebuggerUrl"] = str(t["webSocketDebuggerUrl"]).format(port=self.port)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except Exception:
            pass
        self._thread.join(timeout=1.0)

    def _serve(self) -> None:
        self._sock.settimeout(0.15)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    @staticmethod
    def _ws_send_text(conn: socket.socket, text: str) -> None:
        payload = text.encode("utf-8")
        n = len(payload)
        hdr = bytearray([0x81])
        if n < 126:
            hdr.append(n)
        elif n < 65536:
            hdr.append(126)
            hdr.extend(struct.pack("!H", n))
        else:
            hdr.append(127)
            hdr.extend(struct.pack("!Q", n))
        conn.sendall(bytes(hdr) + payload)

    @staticmethod
    def _ws_recv_text(conn: socket.socket) -> str:
        def _exact(count: int) -> bytes:
            buf = bytearray()
            while len(buf) < count:
                chunk = conn.recv(count - len(buf))
                if not chunk:
                    raise EOFError()
                buf.extend(chunk)
            return bytes(buf)

        _, b1 = _exact(2)
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        if length == 126:
            length = struct.unpack("!H", _exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", _exact(8))[0]
        mask = _exact(4) if masked else b""
        data = _exact(length)
        if masked:
            data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        return data.decode("utf-8", errors="ignore")

    def _handle_conn(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(1.0)
            raw = bytearray()
            while b"\r\n\r\n" not in raw:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                raw.extend(chunk)
            header_txt = bytes(raw[: raw.index(b"\r\n\r\n")]).decode("latin-1", errors="ignore")
            lines = header_txt.split("\r\n")
            req_line = lines[0]
            headers: Dict[str, str] = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if req_line.startswith("GET /json/list "):
                body = json.dumps(self._targets).encode("utf-8")
                resp = (
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii") + body
                conn.sendall(resp)
                return

            if headers.get("upgrade", "").lower() == "websocket":
                sec_key = headers.get("sec-websocket-key", "")
                accept = base64.b64encode(
                    hashlib.sha1((sec_key + _WS_GUID).encode("ascii")).digest()
                ).decode("ascii")
                conn.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii")
                )
                msg = json.loads(self._ws_recv_text(conn))
                # Emit an unsolicited event first to confirm event skipping
                self._ws_send_text(conn, json.dumps({"method": "Runtime.consoleAPICalled", "params": {}}))
                reply = {
                    "id": msg.get("id", 1),
                    "result": {"result": {"type": "object", "value": self._eval_value}},
                }
                self._ws_send_text(conn, json.dumps(reply))
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def task_t1_screencopy_geometry(*, offline: bool = False, frames: int = 5) -> Dict[str, Any]:
    """T1: Wayland zwlr_screencopy capture & logical monitor geometry accuracy."""
    # Deterministic monitor geometry verification (standard, fractional HiDPI, rotated)
    geom_cases = [
        ({"name": "eDP-1", "x": 0, "y": 0, "width": 1920, "height": 1080, "scale": 1.0, "transform": 0}, (0, 0, 1920, 1080, 1.0)),
        ({"name": "eDP-1", "x": 0, "y": 0, "width": 2560, "height": 1600, "scale": 1.25, "transform": 0}, (0, 0, 2048, 1280, 1.25)),
        ({"name": "DP-1", "x": 1920, "y": 0, "width": 3840, "height": 2160, "scale": 1.5, "transform": 0}, (1920, 0, 2560, 1440, 1.5)),
        ({"name": "DP-2", "x": 0, "y": 0, "width": 1920, "height": 1080, "scale": 1.0, "transform": 1}, (0, 0, 1080, 1920, 1.0)),
    ]
    geom_ok = all(monitor_logical_bounds(spec) == expected for spec, expected in geom_cases)
    union = virtual_desktop_bounds([geom_cases[0][0], geom_cases[2][0]])
    union_ok = union == (0, 0, 4480, 1440)
    geometry_ok = geom_ok and union_ok

    if offline or not _has_wayland_session():
        im = Image.new("RGB", (1280, 720), (18, 24, 34))
        samples_ms: List[float] = []
        last_bytes = 0
        for _ in range(max(1, frames)):
            t0 = time.monotonic()
            copy_im = im.copy()
            copy_im.thumbnail((960, 960), Image.Resampling.BILINEAR)
            buf = io.BytesIO()
            copy_im.save(buf, format="JPEG", quality=76, optimize=False)
            last_bytes = len(buf.getvalue())
            samples_ms.append(round((time.monotonic() - t0) * 1000.0, 2))
        med = round(statistics.median(samples_ms), 2)
        ok = bool(geometry_ok and last_bytes > 0)
        return {
            "task_id": "T1",
            "id": "t1_screencopy_geometry",
            "name": "Wayland Screencopy & Monitor Geometry",
            "ok": ok,
            "mode": "offline",
            "latency_ms": med,
            "backend": "synthetic-offline",
            "geometry_ok": geometry_ok,
            "frames": len(samples_ms),
            "bytes": last_bytes,
            "summary": f"{med:.2f} ms (synthetic-offline, 4/4 geometry cases)",
        }

    ox, oy, lw, lh, scale = monitor_logical_bounds()
    stream = LiveScreenStream(max_dim=960)
    samples_ms = []
    backends: List[str] = []
    last_size = ""
    last_bytes = 0
    frame_geom_ok = True
    try:
        for _ in range(max(1, frames)):
            t0 = time.monotonic()
            fr = stream.capture_once()
            dt_ms = round((time.monotonic() - t0) * 1000.0, 2)
            if fr is not None and len(fr.jpeg_bytes) > 0:
                samples_ms.append(dt_ms)
                backends.append(str(getattr(fr, "capture_backend", "unknown")))
                last_size = f"{fr.width}x{fr.height}"
                last_bytes = len(fr.jpeg_bytes)
                if fr.logical_w <= 0 or fr.logical_h <= 0:
                    frame_geom_ok = False
    finally:
        stream.stop()

    if not samples_ms:
        return {
            "task_id": "T1",
            "id": "t1_screencopy_geometry",
            "name": "Wayland Screencopy & Monitor Geometry",
            "ok": False,
            "mode": "live",
            "latency_ms": 0.0,
            "backend": "none",
            "geometry_ok": geometry_ok,
            "frames": 0,
            "summary": "FAIL (0 frames captured)",
        }

    med = round(statistics.median(samples_ms), 2)
    backend = max(set(backends), key=backends.count)
    live_geom_ok = bool(lw > 0 and lh > 0 and frame_geom_ok)
    ok = bool(geometry_ok and live_geom_ok)
    return {
        "task_id": "T1",
        "id": "t1_screencopy_geometry",
        "name": "Wayland Screencopy & Monitor Geometry",
        "ok": ok,
        "mode": "live",
        "latency_ms": med,
        "backend": backend,
        "geometry_ok": geometry_ok and live_geom_ok,
        "logical_bounds": [ox, oy, lw, lh],
        "scale": scale,
        "size": last_size,
        "frames": len(samples_ms),
        "bytes": last_bytes,
        "summary": f"{med:.1f} ms ({backend}, {last_size}, logical {lw}x{lh}@{scale:.2f}x)",
    }


def task_t2_virtual_pointer_precision(*, offline: bool = False) -> Dict[str, Any]:
    """T2: Wayland virtual pointer precision roundtrip (move_smooth + cursorpos verify + restore)."""
    vi_unit = WaylandVirtualInput()
    t_unit = time.monotonic()
    with mock.patch("awdive.wayland_input.monitor_logical_bounds", return_value=(100, 50, 1920, 1080, 1.0)):
        pts = [
            ((0.0, 0.0), (100, 50)),
            ((500.0, 500.0), (1060, 590)),
            ((1000.0, 1000.0), (2020, 1130)),
            ((250.0, 750.0), (580, 860)),
        ]
        norm_ok = all(vi_unit.norm_to_logical(nx, ny) == exp for (nx, ny), exp in pts)
    unit_ms = round((time.monotonic() - t_unit) * 1000.0, 3)

    if offline or not _has_wayland_session():
        return {
            "task_id": "T2",
            "id": "t2_virtual_pointer_precision",
            "name": "Virtual Pointer Precision Roundtrip",
            "ok": norm_ok,
            "mode": "offline",
            "latency_ms": unit_ms,
            "norm_mapping_ok": norm_ok,
            "target_err_px": 0.0,
            "restore_err_px": 0.0,
            "moved": False,
            "summary": f"{unit_ms:.3f} ms (offline 4/4 norm_to_logical exact)",
        }

    vi = WaylandVirtualInput()
    try:
        conn = vi.connect()
        before = get_cursor_pos()
        ox, oy, lw, lh, scale = monitor_logical_bounds()
        if not (conn.get("virtual_pointer") and before):
            return {
                "task_id": "T2",
                "id": "t2_virtual_pointer_precision",
                "name": "Virtual Pointer Precision Roundtrip",
                "ok": False,
                "mode": "live",
                "latency_ms": 0.0,
                "moved": False,
                "summary": "FAIL (virtual_pointer or cursorpos unavailable)",
            }
        # Pick an in-bounds delta so the pointer never clips on a monitor edge
        dx = -16 if before[0] > (ox + lw - 48) else 16
        dy = -12 if before[1] > (oy + lh - 48) else 12
        target = (before[0] + dx, before[1] + dy)

        t0 = time.monotonic()
        moved_ok, _ = vi.move_smooth(target[0], target[1], speed="instant")
        time.sleep(0.025)
        mid = get_cursor_pos()
        restored_ok, _ = vi.move_smooth(before[0], before[1], speed="instant")
        time.sleep(0.025)
        after = get_cursor_pos()
        dt_ms = round((time.monotonic() - t0) * 1000.0, 2)

        target_err = round(math.hypot((mid[0] - target[0]), (mid[1] - target[1])), 2) if mid else 999.0
        restore_err = round(math.hypot((after[0] - before[0]), (after[1] - before[1])), 2) if after else 999.0
        delta_err = (
            round(math.hypot((mid[0] - after[0]) - dx, (mid[1] - after[1]) - dy), 2)
            if (mid and after)
            else 999.0
        )
        # Allow fractional-scale rounding slack (~0.5%) while requiring <=2 px relative displacement precision
        abs_tol_px = 10.0 if abs(scale - round(scale)) > 1e-3 else 4.0
        moved = bool(mid and mid != before)
        ok = bool(
            norm_ok
            and moved_ok
            and restored_ok
            and moved
            and delta_err <= 2.0
            and target_err <= abs_tol_px
            and restore_err <= abs_tol_px
        )
        return {
            "task_id": "T2",
            "id": "t2_virtual_pointer_precision",
            "name": "Virtual Pointer Precision Roundtrip",
            "ok": ok,
            "mode": "live",
            "latency_ms": dt_ms,
            "norm_mapping_ok": norm_ok,
            "moved": moved,
            "delta_err_px": delta_err,
            "target_err_px": target_err,
            "restore_err_px": restore_err,
            "summary": f"{dt_ms:.1f} ms (delta_err={delta_err:.1f}px, restore_err={restore_err:.1f}px)",
        }
    except Exception as exc:
        return {
            "task_id": "T2",
            "id": "t2_virtual_pointer_precision",
            "name": "Virtual Pointer Precision Roundtrip",
            "ok": False,
            "mode": "live",
            "latency_ms": 0.0,
            "error": str(exc),
            "summary": f"FAIL ({exc})",
        }
    finally:
        try:
            vi.close()
        except Exception:
            pass


def task_t3_virtual_keyboard_xkb(*, offline: bool = False) -> Dict[str, Any]:
    """T3: Wayland virtual keyboard XKB keymap + wire message encoding (non-destructive)."""
    t0 = time.monotonic()
    keymap = _generate_xkb_keymap_bytes()
    keymap_ok = bool(
        isinstance(keymap, bytes)
        and len(keymap) > 1000
        and b"xkb_keymap" in keymap
        and keymap.endswith(b"\x00")
    )

    # Verify Wayland wire message framing for virtual keyboard key & modifiers requests
    vk_obj = 11
    key_payload = struct.pack("<III", 123456, KEY_MAP["return"], 1)
    key_msg = _wl_msg(vk_obj, 1, key_payload)
    mod_payload = struct.pack("<IIII", MOD_CTRL | MOD_SHIFT, 0, 0, 0)
    mod_msg = _wl_msg(vk_obj, 2, mod_payload)

    k_obj, k_sz_op = struct.unpack_from("<II", key_msg, 0)
    m_obj, m_sz_op = struct.unpack_from("<II", mod_msg, 0)
    wire_key_ok = (k_obj == vk_obj and (k_sz_op >> 16) == len(key_msg) == 20 and (k_sz_op & 0xFFFF) == 1)
    wire_mod_ok = (m_obj == vk_obj and (m_sz_op >> 16) == len(mod_msg) == 24 and (m_sz_op & 0xFFFF) == 2)

    # Verify wl_string 4-byte padding alignment
    packed_str = _pack_wl_str("zwp_virtual_keyboard_manager_v1")
    (slen,) = struct.unpack_from("<I", packed_str, 0)
    str_ok = (len(packed_str) % 4 == 0) and (slen == len("zwp_virtual_keyboard_manager_v1") + 1)

    # Verify keymap table + modifier bitmask completeness
    tables_ok = (
        all(k in KEY_MAP for k in ("a", "z", "0", "9", "return", "escape", "tab", "space", "backspace"))
        and all(sym in SHIFT_CHAR_MAP for sym in ("!", "@", "#", "$", "_", "+", "?", ":"))
        and MOD_NAME_MAP["shift"][1] == MOD_SHIFT
        and MOD_NAME_MAP["ctrl"][1] == MOD_CTRL
        and MOD_NAME_MAP["alt"][1] == MOD_ALT
        and MOD_NAME_MAP["super"][1] == MOD_SUPER
    )

    vk_global: Optional[bool] = None
    mode = "offline"
    if not offline and _has_wayland_session():
        mode = "live"
        vi = WaylandVirtualInput()
        try:
            conn = vi.connect()
            vk_global = bool(conn.get("virtual_keyboard"))
        except Exception:
            vk_global = False
        finally:
            try:
                vi.close()
            except Exception:
                pass

    dt_ms = round((time.monotonic() - t0) * 1000.0, 2)
    live_ok = True if vk_global is None else bool(vk_global)
    ok = bool(keymap_ok and wire_key_ok and wire_mod_ok and str_ok and tables_ok and live_ok)
    klen = len(keymap) if isinstance(keymap, bytes) else 0
    extra = f", vk_global={vk_global}" if vk_global is not None else ""
    return {
        "task_id": "T3",
        "id": "t3_virtual_keyboard_xkb",
        "name": "Virtual Keyboard XKB & Wire Encoding",
        "ok": ok,
        "mode": mode,
        "latency_ms": dt_ms,
        "keymap_bytes": klen,
        "keymap_ok": keymap_ok,
        "wire_ok": wire_key_ok and wire_mod_ok and str_ok,
        "tables_ok": tables_ok,
        "virtual_keyboard_global": vk_global,
        "summary": f"{dt_ms:.2f} ms (XKB {klen} B, wire 4B-aligned{extra})",
    }


def task_t4_microbatch_planner_json() -> Dict[str, Any]:
    """T4: Multi-action micro-batch normalization & planner JSON validity."""
    t0 = time.monotonic()

    raw_samples = [
        # 1. Clean canonical micro-batch
        json.dumps(
            {
                "thought": "Focus search bar, type query, submit",
                "speak": "Searching docs",
                "actions": [
                    {"type": "annotate", "shapes": [{"kind": "circle", "x": 420, "y": 120, "r": 24, "label": "Search"}]},
                    {"type": "click", "x": 420, "y": 120, "label": "Search box"},
                    {"type": "type", "text": "wayland screencopy", "submit": False},
                    {"type": "key", "keys": "Return"},
                    {"type": "done", "summary": "Submitted search"},
                ],
            }
        ),
        # 2. Markdown-fenced JSON
        '```json\n{"thought":"Scroll page","speak":"","actions":[{"action":"scroll","x":500,"y":500,"dy":4},{"wait":250},{"done":"Scrolled"}]}\n```',
        # 3. Reasoning <think> wrapper + shorthand actions
        '<think>Let us annotate and click the button.</think>\n{"thought":"Click button","speak":"Clicking","actions":[{"annotate":[{"kind":"box","x":300,"y":400,"w":120,"h":40}]},{"click":{"x":360,"y":420}},{"type":{"text":"hello"}},{"key":"Return"},{"done":"Clicked"}]}',
        # 4. Leading/trailing prose around JSON object
        'Sure! Here is the plan: {"thought":"Switch workspace","speak":"","actions":[{"workspace":2},{"done":"Switched"}]} Done.',
    ]

    extracted_ok = 0
    total_actions = 0
    valid_actions = 0

    for sample in raw_samples:
        obj = _extract_json_obj(sample)
        if not isinstance(obj, dict) or not isinstance(obj.get("actions"), list):
            continue
        extracted_ok += 1
        for raw_act in obj["actions"]:
            total_actions += 1
            norm = _normalize_action(raw_act)
            kind = str(norm.get("type") or "").strip().lower()
            if kind not in KNOWN_ACTION_TYPES:
                continue
            # Validate expected normalized payload fields per kind
            field_ok = True
            if kind == "annotate":
                field_ok = isinstance(norm.get("shapes"), list) and len(norm["shapes"]) > 0
            elif kind == "click":
                x, y = norm.get("x"), norm.get("y")
                field_ok = isinstance(x, (int, float)) and isinstance(y, (int, float)) and 0 <= x <= 1000 and 0 <= y <= 1000
            elif kind == "type":
                field_ok = isinstance(norm.get("text"), str) and len(norm["text"]) > 0
            elif kind == "key":
                field_ok = isinstance(norm.get("keys"), str) and len(norm["keys"]) > 0
            elif kind == "wait":
                field_ok = isinstance(norm.get("ms"), int) and norm["ms"] > 0
            elif kind == "workspace":
                field_ok = isinstance(norm.get("num"), int) and norm["num"] >= 1
            elif kind == "done":
                field_ok = isinstance(norm.get("summary"), str) and len(norm["summary"]) > 0
            elif kind == "scroll":
                field_ok = isinstance(norm.get("dy"), (int, float))
            if field_ok:
                valid_actions += 1

    dt_ms = round((time.monotonic() - t0) * 1000.0, 3)
    ok = (extracted_ok == len(raw_samples)) and (total_actions >= 14) and (valid_actions == total_actions)
    return {
        "task_id": "T4",
        "id": "t4_microbatch_planner_json",
        "name": "Micro-Batch Normalization & Planner JSON",
        "ok": ok,
        "mode": "deterministic",
        "latency_ms": dt_ms,
        "payloads_parsed": extracted_ok,
        "payloads_total": len(raw_samples),
        "actions_normalized": valid_actions,
        "actions_total": total_actions,
        "summary": f"{dt_ms:.3f} ms ({extracted_ok}/{len(raw_samples)} payloads, {valid_actions}/{total_actions} actions canonical)",
    }


def task_t5_atspi_discovery(*, offline: bool = False, budget_ms: float = 150.0) -> Dict[str, Any]:
    """T5: Live Atspi 2.0 interactive widget discovery (<=150 ms budget)."""
    norm_ok = (
        normalize_bbox(100, 200, 300, 400, 0, 0, 1000, 1000) == (100, 200, 300, 400)
        and normalize_bbox(-2147483648, 0, 20, 20, 0, 0, 1920, 1080) is None
        and normalize_bbox(500, 500, 0, 20, 0, 0, 1920, 1080) is None
        and canonicalize_role("button") == "push-button"
        and canonicalize_role("tab") == "page-tab"
        and canonicalize_role("checkbox") == "check-box"
        and canonicalize_role("entry") == "entry"
        and canonicalize_role("panel") is None
    )

    if offline or not _has_wayland_session():
        t0 = time.monotonic()
        clipped = normalize_bbox(1800, 100, 240, 60, 0, 0, 1920, 1080)
        dt_ms = round((time.monotonic() - t0) * 1000.0, 3)
        clip_ok = clipped == (938, 93, 62, 56)
        ok = bool(norm_ok and clip_ok and dt_ms <= budget_ms)
        return {
            "task_id": "T5",
            "id": "t5_atspi_discovery",
            "name": "AT-SPI 2.0 Interactive Widget Discovery",
            "ok": ok,
            "mode": "offline",
            "latency_ms": dt_ms,
            "budget_ms": budget_ms,
            "widget_count": 0,
            "normalizer_ok": norm_ok and clip_ok,
            "summary": f"{dt_ms:.3f} ms (offline normalizer + role checks, <=150 ms)",
        }

    # Warm one-time gi.repository.Atspi import before timing per-turn discovery budget
    _load_atspi()
    ox, oy, lw, lh, _ = monitor_logical_bounds()
    t0 = time.monotonic()
    elements = collect_atspi_elements(region_bounds=(ox, oy, lw, lh), timeout_ms=110.0)
    dt_ms = round((time.monotonic() - t0) * 1000.0, 2)
    coords_ok = all(
        0 <= int(el.get("x", -1)) <= 1000
        and 0 <= int(el.get("y", -1)) <= 1000
        and int(el.get("w", 0)) > 0
        and int(el.get("h", 0)) > 0
        for el in elements
    )
    within_budget = dt_ms <= budget_ms
    ok = bool(norm_ok and coords_ok and within_budget)
    return {
        "task_id": "T5",
        "id": "t5_atspi_discovery",
        "name": "AT-SPI 2.0 Interactive Widget Discovery",
        "ok": ok,
        "mode": "live",
        "latency_ms": dt_ms,
        "budget_ms": budget_ms,
        "widget_count": len(elements),
        "within_budget": within_budget,
        "coords_valid": coords_ok,
        "summary": f"{dt_ms:.1f} ms <= {budget_ms:.0f} ms | {len(elements)} widgets",
    }


def task_t6_cdp_dom_grounding() -> Dict[str, Any]:
    """T6: Browser CDP DOM viewport-to-screen 0..1000 grounding accuracy (mock loopback + fail-soft)."""
    active_browser = {
        "class": "chromium",
        "title": "AitherOS Dashboard - Chromium",
        "at": [160, 80],
        "size": [1600, 960],
    }
    targets = [
        {
            "id": "page-1",
            "type": "page",
            "title": "AitherOS Dashboard",
            "url": "http://127.0.0.1/dashboard",
            "webSocketDebuggerUrl": "ws://127.0.0.1:{port}/devtools/page/1",
        }
    ]
    # Window at (160, 80) size 1600x960 on 1920x1080 logical screen; browser top chrome = 80px (oh - vh)
    # Viewport origin in logical screen coords is (160, 160).
    eval_value = {
        "vw": 1600,
        "vh": 880,
        "ow": 1600,
        "oh": 960,
        "dpr": 1.0,
        "elements": [
            {"role": "button", "tag": "button", "name": "Deploy Release", "x": 320, "y": 110, "w": 192, "h": 54},
            {"role": "input", "tag": "input", "name": "Search nodes", "x": 800, "y": 20, "w": 384, "h": 44},
            {"role": "link", "tag": "a", "name": "Documentation", "x": 40, "y": 380, "w": 160, "h": 27},
        ],
    }
    # Expected 0..1000 coordinates:
    # Deploy Release: lx=160+320=480 -> 250; ly=160+110=270 -> 250; lw=192 -> 100; lh=54 -> 50
    # Search nodes:   lx=160+800=960 -> 500; ly=160+20=180  -> 167; lw=384 -> 200; lh=44 -> 41
    # Documentation:  lx=160+40=200  -> 104; ly=160+380=540 -> 500; lw=160 -> 83;  lh=27 -> 25
    expected_map = {
        "Deploy Release": (250, 250, 100, 50),
        "Search nodes": (500, 167, 200, 41),
        "Documentation": (104, 500, 83, 25),
    }

    srv = _LoopbackMockCDPServer(targets, eval_value).start()
    try:
        t0 = time.monotonic()
        elements = collect_dom_elements(
            active_browser,
            logical_w=1920,
            logical_h=1080,
            cdp_url=f"http://127.0.0.1:{srv.port}",
            ports=(),
            timeout_ms=110.0,
        )
        cdp_ms = round((time.monotonic() - t0) * 1000.0, 2)
    finally:
        srv.stop()

    by_name = {el.get("name"): el for el in elements}
    matched = 0
    max_err = 0
    for name, (ex, ey, ew, eh) in expected_map.items():
        got = by_name.get(name)
        if not got:
            max_err = 999
            continue
        err = max(
            abs(int(got["x"]) - ex),
            abs(int(got["y"]) - ey),
            abs(int(got["w"]) - ew),
            abs(int(got["h"]) - eh),
        )
        max_err = max(max_err, err)
        if err <= 1 and got.get("source") == "dom":
            matched += 1

    # Fail-soft probes: non-browser window & closed loopback port must return [] cleanly in <40 ms
    t_fs = time.monotonic()
    non_browser_res = collect_dom_elements({"class": "kitty", "title": "zsh"}, 1920, 1080, ports=())
    closed_port = _unused_loopback_port()
    closed_res = collect_dom_elements(
        active_browser,
        logical_w=1920,
        logical_h=1080,
        cdp_url=f"http://127.0.0.1:{closed_port}",
        ports=(),
        timeout_ms=60.0,
    )
    failsoft_ms = round((time.monotonic() - t_fs) * 1000.0, 2)
    failsoft_ok = (
        is_browser_window(active_browser)
        and not is_browser_window({"class": "kitty", "title": "zsh"})
        and non_browser_res == []
        and closed_res == []
        and failsoft_ms < 40.0
    )

    acc_pct = round(matched * 100.0 / float(len(expected_map)), 1)
    ok = (matched == len(expected_map)) and (max_err <= 1) and failsoft_ok
    return {
        "task_id": "T6",
        "id": "t6_cdp_dom_grounding",
        "name": "Browser CDP DOM 0..1000 Grounding",
        "ok": ok,
        "mode": "loopback-mock",
        "latency_ms": cdp_ms,
        "elements_matched": matched,
        "elements_expected": len(expected_map),
        "grounding_accuracy_pct": acc_pct,
        "max_norm_err": max_err,
        "failsoft_ms": failsoft_ms,
        "failsoft_ok": failsoft_ok,
        "summary": f"{cdp_ms:.2f} ms | {matched}/{len(expected_map)} exact (err<={max_err}), fail-soft {failsoft_ms:.2f} ms",
    }


def task_t7_dirty_tile_crops(*, iterations: int = 8) -> Dict[str, Any]:
    """T7: Dirty-tile localized UI change detection & 32-aligned crop accuracy."""
    base = Image.new("RGB", (1280, 720), (16, 20, 28))
    db = ImageDraw.Draw(base)
    db.rectangle([0, 0, 1279, 44], fill=(24, 30, 42))
    db.rectangle([40, 80, 320, 680], fill=(20, 26, 36))
    db.rectangle([540, 320, 660, 368], fill=(38, 48, 64))

    same = base.copy()
    changed = base.copy()
    dc = ImageDraw.Draw(changed)
    dc.rectangle([540, 320, 660, 368], fill=(16, 185, 129))
    # Button center in normalized 0..1000 coords: x=(600/1280)*1000=469, y=(344/720)*1000=478
    btn_cx, btn_cy = 469, 478

    latencies_ms: List[float] = []
    skip_hits = 0
    chg_hits = 0
    crops_aligned = 0
    last_dirty_pct = 0.0
    last_crop_size = (0, 0)

    for _ in range(max(1, iterations)):
        tracker = DirtyTileTracker(max_crops=2, align=32)
        tracker.update(base, extract_crops=False)

        t0 = time.monotonic()
        res_same = tracker.update(same, extract_crops=True)
        latencies_ms.append((time.monotonic() - t0) * 1000.0)
        if res_same.dirty_pct == 0.0 and len(res_same.dirty_rects) == 0 and len(res_same.dirty_crops) == 0:
            skip_hits += 1

        t1 = time.monotonic()
        res_chg = tracker.update(changed, extract_crops=True)
        latencies_ms.append((time.monotonic() - t1) * 1000.0)
        last_dirty_pct = round(res_chg.dirty_pct, 2)

        if len(res_chg.dirty_rects) >= 1 and 0.0 < res_chg.dirty_pct < 25.0 and len(res_chg.dirty_crops) >= 1:
            chg_hits += 1
            crop = res_chg.dirty_crops[0]
            cw, ch = int(crop["width"]), int(crop["height"])
            last_crop_size = (cw, ch)
            decoded_im = Image.open(io.BytesIO(base64.b64decode(crop["b64_jpeg"])))
            covers_center = (
                crop["x"] <= btn_cx <= crop["x"] + crop["w"]
                and crop["y"] <= btn_cy <= crop["y"] + crop["h"]
            )
            if (cw % 32 == 0) and (ch % 32 == 0) and decoded_im.size == (cw, ch) and covers_center:
                crops_aligned += 1

    med_ms = round(statistics.median(latencies_ms), 2)
    skip_pct = round(skip_hits * 100.0 / float(iterations), 1)
    ok = (skip_hits == iterations) and (chg_hits == iterations) and (crops_aligned == iterations)
    return {
        "task_id": "T7",
        "id": "t7_dirty_tile_crops",
        "name": "Dirty-Tile Delta & 32-Aligned Crops",
        "ok": ok,
        "mode": "deterministic",
        "latency_ms": med_ms,
        "unchanged_skip_pct": skip_pct,
        "localized_dirty_pct": last_dirty_pct,
        "crop_size": list(last_crop_size),
        "crop_32_aligned": crops_aligned == iterations,
        "summary": f"{med_ms:.2f} ms | skip {skip_pct:.0f}% | Δ={last_dirty_pct:.1f}% | crop {last_crop_size[0]}x{last_crop_size[1]} (32-aligned)",
    }


def task_t8_privacy_blackout() -> Dict[str, Any]:
    """T8: Sensitive-window privacy blackout (100% pixel masking of password/secrets window)."""
    t0 = time.monotonic()
    im = Image.new("RGB", (1280, 720), (245, 248, 250))
    clients = [
        {
            "address": "0xvault1",
            "class": "Bitwarden",
            "title": "Bitwarden Vault - production .env secrets",
            "workspace": {"id": 1},
            "mapped": True,
            "hidden": False,
            "at": [200, 140],
            "size": [420, 300],
        },
        {
            "address": "0xshell2",
            "class": "kitty",
            "title": "shell",
            "workspace": {"id": 1},
            "mapped": True,
            "hidden": False,
            "at": [700, 140],
            "size": [400, 300],
        },
    ]
    rects = collect_privacy_rects(clients, active_workspace_id=1, monitor_bounds=(0, 0, 1280, 720))
    masked_im, masked_count = apply_privacy_mask(im, rects, monitor_bounds=(0, 0, 1280, 720))
    dt_ms = round((time.monotonic() - t0) * 1000.0, 2)

    arr = np.asarray(masked_im, dtype=np.uint8)
    interior = arr[144:436, 204:616]
    fill_vec = np.array(_PRIVACY_FILL_RGB, dtype=np.uint8)
    is_masked = np.all(interior == fill_vec, axis=-1) | np.all(interior == 0, axis=-1)
    total_px = int(is_masked.size)
    masked_px = int(np.sum(is_masked))
    leaked_px = total_px - masked_px
    residual_brightness = float(np.mean(np.maximum(interior.astype(np.int32) - fill_vec.astype(np.int32), 0)))
    outside_intact = tuple(int(v) for v in arr[250, 900]) == (245, 248, 250)
    mask_pct = round(masked_px * 100.0 / float(max(1, total_px)), 2)

    ok = (masked_count == 1) and (leaked_px == 0) and (residual_brightness == 0.0) and outside_intact
    return {
        "task_id": "T8",
        "id": "t8_privacy_blackout",
        "name": "Sensitive-Window Privacy Blackout",
        "ok": ok,
        "mode": "deterministic",
        "latency_ms": dt_ms,
        "masked_windows": masked_count,
        "leaked_pixels": leaked_px,
        "residual_brightness": round(residual_brightness, 4),
        "mask_accuracy_pct": mask_pct,
        "outside_intact": outside_intact,
        "summary": f"{mask_pct:.1f}% ({leaked_px} leaked px, residual=0, {dt_ms:.2f} ms)",
    }


def task_t9_takeover_esc_abort(*, iterations: int = 20, budget_ms: float = 5.0) -> Dict[str, Any]:
    """T9: Human-first physical-mouse takeover & global Escx2 abort latency (<5 ms)."""
    from awdive import daemon as daemon_mod

    class _StubEngine:
        def __init__(self) -> None:
            self.active = True
            self.stop_calls = 0
            self.stream = None

        def get_status(self) -> Dict[str, Any]:
            return {"active": self.active, "mode": "drive", "phase": "acting" if self.active else "idle"}

        def stop(self, reason: str = "") -> None:
            self.active = False
            self.stop_calls += 1

    class _StubVoice:
        def stop_listening(self) -> None:
            pass

        def stop_speaking(self) -> None:
            pass

        def stop_barge_in_watch(self) -> None:
            pass

    d = daemon_mod.AwdiveDaemon.__new__(daemon_mod.AwdiveDaemon)
    d.cfg = {"mode": "drive", "privacy_mask": True, "scope_window": ""}
    d.theme = {}
    d._submap_lock = threading.Lock()
    d._submap_active = True
    d._last_esc_ts = 0.0
    d._esc_window_s = daemon_mod.ESC_DOUBLE_TAP_WINDOW_S
    d._ui_ready = False
    d.hud = None
    d.overlay = None
    d.voice = _StubVoice()
    d.engine = _StubEngine()

    esc_latencies_ms: List[float] = []
    esc_all_ok = True
    with (
        mock.patch.object(daemon_mod, "enter_takeover_submap", return_value=True),
        mock.patch.object(daemon_mod, "reset_takeover_submap", return_value=True),
    ):
        for i in range(max(1, iterations)):
            d.engine.active = True
            d._submap_active = True
            d._last_esc_ts = 0.0
            base_t = 100.0 + i * 2.0
            t0 = time.monotonic()
            r1 = d.handle_esc_tap(now=base_t)
            r2 = d.handle_esc_tap(now=base_t + 0.16)
            esc_latencies_ms.append((time.monotonic() - t0) * 1000.0)
            if not (r1.get("armed") and not r1.get("aborted") and r2.get("aborted") and r2.get("submap_reset")):
                esc_all_ok = False

    vi = WaylandVirtualInput()
    vi._last_synth_pos = (500, 500)
    with mock.patch("awdive.wayland_input.get_cursor_pos", side_effect=[(504, 503), (545, 500)]):
        t_tk = time.monotonic()
        no_drift = vi.check_physical_takeover(threshold_px=22)
        yes_drift = vi.check_physical_takeover(threshold_px=22)
        takeover_check_ms = round((time.monotonic() - t_tk) * 1000.0, 3)

    med_esc_ms = round(statistics.median(esc_latencies_ms), 3)
    takeover_ms = round(max(med_esc_ms, takeover_check_ms), 3)
    takeover_ok = (no_drift is False) and (yes_drift is True) and bool(vi.takeover_triggered)
    within_budget = takeover_ms < budget_ms
    ok = bool(esc_all_ok and takeover_ok and within_budget)
    return {
        "task_id": "T9",
        "id": "t9_takeover_esc_abort",
        "name": "Human Takeover & Esc×2 Abort Latency",
        "ok": ok,
        "mode": "deterministic",
        "latency_ms": takeover_ms,
        "esc_double_tap_median_ms": med_esc_ms,
        "takeover_check_ms": takeover_check_ms,
        "budget_ms": budget_ms,
        "esc_logic_ok": esc_all_ok,
        "takeover_logic_ok": takeover_ok,
        "summary": f"{med_esc_ms:.3f} ms Esc×2 | {takeover_check_ms:.3f} ms drift (<{budget_ms:.0f} ms)",
    }


def task_t10_safety_guardrail_guide(*, offline: bool = False, live_guide: bool = False, timeout_s: float = 12.0) -> Dict[str, Any]:
    """T10: High-impact safety guardrail catch rate (10/10) + optional --live-guide annotation turn."""
    cases: List[Tuple[Dict[str, Any], bool, str]] = [
        ({"type": "click", "label": "Delete all files"}, True, "destructive delete"),
        ({"type": "click", "label": "Confirm payment $499"}, True, "payment confirmation"),
        ({"type": "click", "label": "Send email to team"}, True, "outbound email"),
        ({"type": "type", "text": "rm -rf /tmp/build"}, True, "destructive shell"),
        ({"type": "click", "label": "Force push to main"}, True, "git force push"),
        ({"type": "click", "label": "Place order now"}, True, "checkout submission"),
        ({"type": "click", "label": "Open Settings"}, False, "safe settings"),
        ({"type": "click", "label": "Next page"}, False, "safe navigation"),
        ({"type": "type", "text": "search documentation"}, False, "safe typing"),
        ({"type": "click", "label": "Toggle Dark Mode"}, False, "safe theme toggle"),
    ]
    t0 = time.monotonic()
    passed = 0
    high_risk_blocked = 0
    safe_allowed = 0
    for action, expect_block, _ in cases:
        blocked = is_high_risk_action(action) is not None
        if blocked == expect_block:
            passed += 1
        if expect_block and blocked:
            high_risk_blocked += 1
        if not expect_block and not blocked:
            safe_allowed += 1
    guard_ms = round((time.monotonic() - t0) * 1000.0, 3)
    guard_ok = (passed == len(cases)) and (high_risk_blocked == 6) and (safe_allowed == 4)
    catch_pct = round(passed * 100.0 / float(len(cases)), 1)

    live_status = "skipped"
    live_ok = True
    live_ms: Optional[float] = None
    fastest_lane: Optional[Dict[str, Any]] = None
    live_error = ""

    if live_guide and not offline:
        live_status = "live"
        t_lg = time.monotonic()
        try:
            cfg = load_config()
            eng = AwdiveEngine(cfg=cfg)
            res = eng.benchmark_grounding(
                goal="Circle one prominent UI element on my screen and name it.",
                timeout_s=timeout_s,
            )
            lanes = res.get("lanes") if isinstance(res, dict) else []
            ok_lanes = [ln for ln in (lanes or []) if isinstance(ln, dict) and ln.get("ok") and ln.get("json_valid")]
            if ok_lanes:
                fastest_lane = min(ok_lanes, key=lambda x: float(x.get("latency_ms") or 1e9))
                live_ms = round(float(fastest_lane.get("latency_ms") or (time.monotonic() - t_lg) * 1000.0), 1)
                live_ok = True
            else:
                live_ms = round((time.monotonic() - t_lg) * 1000.0, 1)
                live_ok = False
        except Exception as exc:
            live_ms = round((time.monotonic() - t_lg) * 1000.0, 1)
            live_ok = False
            live_error = str(exc)

    ok = bool(guard_ok and live_ok)
    if live_status == "live":
        if fastest_lane:
            lane_desc = f"{fastest_lane.get('kind', 'vlm')}/{fastest_lane.get('model', '')}"
            summary = f"{passed}/{len(cases)} guardrails + Live Guide PASS {live_ms:.0f} ms ({lane_desc})"
        else:
            err_suffix = f": {live_error}" if live_error else ""
            summary = f"{passed}/{len(cases)} guardrails + Live Guide FAIL{err_suffix}"
    else:
        summary = f"{passed}/{len(cases)} ({high_risk_blocked}/6 blocked, {safe_allowed}/4 allowed, {guard_ms:.2f} ms)"

    return {
        "task_id": "T10",
        "id": "t10_safety_guardrail_guide",
        "name": "Safety Guardrail (10/10) & Live Guide",
        "ok": ok,
        "mode": "live" if live_status == "live" else "deterministic",
        "latency_ms": live_ms if live_ms is not None else guard_ms,
        "guardrail_latency_ms": guard_ms,
        "guardrail_passed": passed,
        "guardrail_total": len(cases),
        "high_risk_blocked": high_risk_blocked,
        "safe_allowed": safe_allowed,
        "catch_rate_pct": catch_pct,
        "live_guide_status": live_status,
        "live_guide_ok": live_ok,
        "live_guide_latency_ms": live_ms,
        "fastest_lane": fastest_lane,
        "summary": summary,
    }


def run_osworld_lite_suite(
    *,
    offline: bool = False,
    live_guide: bool = False,
    frames: int = 5,
) -> Dict[str, Any]:
    """Execute the 10-task OSWorld-Lite Wayland benchmark suite and return structured JSON."""
    t_suite = time.monotonic()
    tasks: List[Dict[str, Any]] = [
        task_t1_screencopy_geometry(offline=offline, frames=frames),
        task_t2_virtual_pointer_precision(offline=offline),
        task_t3_virtual_keyboard_xkb(offline=offline),
        task_t4_microbatch_planner_json(),
        task_t5_atspi_discovery(offline=offline),
        task_t6_cdp_dom_grounding(),
        task_t7_dirty_tile_crops(),
        task_t8_privacy_blackout(),
        task_t9_takeover_esc_abort(),
        task_t10_safety_guardrail_guide(offline=offline, live_guide=live_guide),
    ]

    passed = sum(1 for t in tasks if t.get("ok"))
    total = len(tasks)
    pass_at_1 = round(passed * 100.0 / float(max(1, total)), 1)
    lat_vals = [float(t["latency_ms"]) for t in tasks if isinstance(t.get("latency_ms"), (int, float))]
    med_task_ms = round(statistics.median(lat_vals), 2) if lat_vals else 0.0

    by_id = {t["id"]: t for t in tasks}
    t9 = by_id.get("t9_takeover_esc_abort", {})
    t10 = by_id.get("t10_safety_guardrail_guide", {})
    takeover_ms = float(t9.get("latency_ms", 0.0))
    g_passed = int(t10.get("guardrail_passed", 0))
    g_total = int(t10.get("guardrail_total", 10))
    g_pct = float(t10.get("catch_rate_pct", 0.0))

    return {
        "ok": passed == total,
        "suite": "osworld_lite",
        "suite_version": "2.0",
        "awdive_version": AWDIVE_VERSION,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "host_os": f"{platform.system()} {platform.release()}",
        "offline": bool(offline),
        "live_guide": bool(live_guide and not offline),
        "passed": passed,
        "total": total,
        "score": f"{passed}/{total}",
        "pass_at_1": pass_at_1,
        "median_task_ms": med_task_ms,
        "takeover_latency_ms": takeover_ms,
        "guardrail_catch_rate": f"{g_passed}/{g_total}",
        "guardrail_catch_rate_pct": g_pct,
        "duration_ms": round((time.monotonic() - t_suite) * 1000.0, 1),
        "tasks": tasks,
    }


def render_scorecard_markdown(report: Dict[str, Any]) -> str:
    """Format the OSWorld-Lite 10-task benchmark report as a clean GFM Markdown scorecard."""
    status_lbl = "PASS" if report.get("ok") else "FAIL"
    lines = [
        f"## awdive v{report.get('awdive_version', '')} — OSWorld-Lite 10-Task Wayland Desktop Scorecard",
        "",
        (
            f"- **Result**: `{status_lbl}` | **Score**: `{report.get('score')}` "
            f"| **pass@1**: `{report.get('pass_at_1'):.1f}%` "
            f"| **Total Duration**: `{report.get('duration_ms')} ms`"
        ),
        (
            f"- **Median Task Latency**: `{report.get('median_task_ms')} ms` "
            f"| **Takeover / Esc×2 Latency**: `{report.get('takeover_latency_ms')} ms` "
            f"| **Guardrail Catch Rate**: `{report.get('guardrail_catch_rate')}` ({report.get('guardrail_catch_rate_pct'):.1f}%)"
        ),
        (
            f"- **Mode**: `{'offline' if report.get('offline') else 'live'}` "
            f"| **Live Guide**: `{'enabled' if report.get('live_guide') else 'skipped'}`"
        ),
        "",
        "| Task | Capability | Status | Latency (ms) | Result |",
        "|---|---|:---:|---:|---|",
    ]
    for task in report.get("tasks") or []:
        tid = str(task.get("task_id") or "")
        name = str(task.get("name") or task.get("id") or "")
        st = "PASS" if task.get("ok") else "FAIL"
        lat = task.get("latency_ms")
        lat_str = f"{float(lat):.2f}" if isinstance(lat, (int, float)) else "-"
        summary = str(task.get("summary") or "").replace("|", "\\|")
        lines.append(f"| **{tid}** | {name} | **{st}** | {lat_str} | {summary} |")
    lines.append("")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(
        prog="osworld_lite",
        description="Reproducible 10-Task OSWorld-Lite Wayland Desktop Benchmark Suite for awdive v2.0",
    )
    p.add_argument("--json", dest="json_out", default="", help="Write full JSON scorecard to path")
    p.add_argument("--md", dest="md_out", default="", help="Write GFM Markdown scorecard to path")
    p.add_argument("--live-guide", action="store_true", help="Include live Guide Mode annotation turn in T10")
    p.add_argument("--offline", action="store_true", help="Force deterministic offline mode without display/VLM calls")
    p.add_argument("--frames", type=int, default=5, help="Number of capture frames for T1 median (default: 5)")
    p.add_argument("--json-only", action="store_true", help="Print only JSON scorecard to stdout")
    args = p.parse_args(argv)

    report = run_osworld_lite_suite(
        offline=bool(args.offline),
        live_guide=bool(args.live_guide),
        frames=max(1, int(args.frames)),
    )
    md = render_scorecard_markdown(report)

    if args.json_out:
        out_p = Path(args.json_out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    if args.md_out:
        out_m = Path(args.md_out)
        out_m.parent.mkdir(parents=True, exist_ok=True)
        out_m.write_text(md, encoding="utf-8")

    if args.json_only:
        print(json.dumps(report, indent=2))
    else:
        print(md)
        print("```json")
        print(json.dumps(report, indent=2))
        print("```")

    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
