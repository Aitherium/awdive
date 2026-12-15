"""Continuous live screen frame stream, perceptual delta detection, and desktop context."""
from __future__ import annotations

import base64
import io
import json
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image

from .wayland_input import get_cursor_pos, get_focused_monitor, hypr_env, hyprctl, monitor_logical_bounds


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


class LiveScreenStream:
    """Background continuous screen frame capture with fast numpy delta detection."""

    def __init__(self, fps: float = 3.5, max_dim: int = 960, quality: int = 72) -> None:
        self._fps = max(1.0, min(10.0, float(fps)))
        self._max_dim = max(512, min(1600, int(max_dim)))
        self._quality = max(45, min(92, int(quality)))
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._latest: Optional[ScreenFrame] = None
        self._prev_thumb: Optional[np.ndarray] = None
        self._frames_captured = 0
        self._last_capture_ms = 0.0

    def configure(self, *, fps: Optional[float] = None, max_dim: Optional[int] = None, quality: Optional[int] = None) -> None:
        with self._lock:
            if fps is not None:
                self._fps = max(1.0, min(10.0, float(fps)))
            if max_dim is not None:
                self._max_dim = max(512, min(1600, int(max_dim)))
            if quality is not None:
                self._quality = max(45, min(92, int(quality)))

    def capture_once(self) -> Optional[ScreenFrame]:
        t0 = time.monotonic()
        mon = get_focused_monitor()
        mon_name = str(mon.get("name") or "")
        ox, oy, lw, lh, _ = monitor_logical_bounds(mon)

        cmd = ["grim", "-t", "jpeg", "-q", str(self._quality)]
        if mon_name:
            cmd.extend(["-o", mon_name])
        cmd.append("-")

        try:
            r = subprocess.run(cmd, capture_output=True, timeout=2.5, env=hypr_env())
            if r.returncode != 0 or not r.stdout:
                return None
            raw_jpg = r.stdout
        except Exception:
            return None

        try:
            im = Image.open(io.BytesIO(raw_jpg)).convert("RGB")
            orig_w, orig_h = im.size
            max_dim = self._max_dim
            if max(orig_w, orig_h) > max_dim:
                im.thumbnail((max_dim, max_dim), Image.Resampling.BILINEAR)
            w, h = im.size
            out = io.BytesIO()
            im.save(out, format="JPEG", quality=self._quality, optimize=False)
            scaled_jpg = out.getvalue()

            # Compute fast perceptual delta on 128x80 grayscale thumbnail
            thumb = np.asarray(im.resize((128, 80), Image.Resampling.BILINEAR).convert("L"), dtype=np.float32)
            delta = 100.0
            if self._prev_thumb is not None and self._prev_thumb.shape == thumb.shape:
                delta = float(np.mean(np.abs(thumb - self._prev_thumb)))
            self._prev_thumb = thumb
        except Exception:
            return None

        # Gather lightweight Hyprland window context
        aw: Dict[str, Any] = {}
        wins: List[Dict[str, Any]] = []
        try:
            aw_raw = json.loads(hyprctl("activewindow", "-j") or "{}")
            if isinstance(aw_raw, dict):
                aw = {
                    "class": aw_raw.get("class") or "",
                    "title": str(aw_raw.get("title") or "")[:120],
                    "workspace": (aw_raw.get("workspace") or {}).get("name") or "",
                    "at": aw_raw.get("at") or [0, 0],
                    "size": aw_raw.get("size") or [0, 0],
                }
        except Exception:
            pass
        try:
            cl_raw = json.loads(hyprctl("clients", "-j") or "[]")
            if isinstance(cl_raw, list):
                for c in cl_raw[:12]:
                    cls = str(c.get("class") or "")
                    title = str(c.get("title") or "")[:70]
                    if cls and title and not cls.startswith("awnix-"):
                        wins.append({
                            "class": cls,
                            "title": title,
                            "ws": (c.get("workspace") or {}).get("id"),
                            "at": c.get("at"),
                            "size": c.get("size"),
                        })
        except Exception:
            pass

        cpos = get_cursor_pos()
        cnorm = (500, 500)
        if cpos and lw > 0 and lh > 0:
            cnorm = (
                max(0, min(1000, int(round((cpos[0] - ox) * 1000.0 / lw)))),
                max(0, min(1000, int(round((cpos[1] - oy) * 1000.0 / lh)))),
            )

        frame = ScreenFrame(
            ts=time.time(),
            jpeg_bytes=scaled_jpg,
            b64_jpeg=base64.b64encode(scaled_jpg).decode("ascii"),
            width=w,
            height=h,
            logical_w=lw,
            logical_h=lh,
            monitor_x=ox,
            monitor_y=oy,
            monitor_name=mon_name,
            delta_score=round(delta, 2),
            active_window=aw,
            open_windows=wins,
            cursor_norm=cnorm,
        )
        with self._lock:
            self._latest = frame
            self._frames_captured += 1
            self._last_capture_ms = round((time.monotonic() - t0) * 1000.0, 1)
        return frame

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="aitherdive-stream", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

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
                "latest_delta": self._latest.delta_score if self._latest else 0.0,
            }
