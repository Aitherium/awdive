"""Real-time multimodal Vision-Action Engine for awdive (sovereign OpenAI Skydive counterpart).

Supports:
  - Auto-discovery of fastest live vision endpoint across awnix / AitherOS / AitherMesh
  - Continuous screen-stream vision loop with multi-action micro-batching (Fastest vs Balanced tier)
  - Drive Mode (autonomous click/type/scroll/drag/hotkey) & Guide Mode (on-screen visual annotations only)
  - Mid-stream asynchronous user interruption & live steering
  - Physical-mouse takeover pause & double-Escape instant abort
  - High-impact safety guardrails (auto-pause + countdown confirmation before destructive/send actions)
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import dom_bridge
from .config import load_config
from .screen_stream import LiveScreenStream, ScreenFrame
from .wayland_input import WaylandVirtualInput, hypr_env, hyprctl

HIGH_RISK_PATTERNS = re.compile(
    r"\b("
    r"delete|remove|erase|purge|wipe|format|uninstall|destroy|rm\s+-rf|"
    r"send\s+(?:email|mail|message|reply|dm|tweet|post)|submit\s+order|"
    r"purchase|checkout|pay\s+now|place\s+order|confirm\s+payment|transfer\s+funds|"
    r"publish|deploy\s+prod|force\s+push|reset\s+--hard|shutdown|reboot|poweroff"
    r")\b",
    re.I,
)

VISION_CANDIDATES: List[Tuple[str, str]] = [
    ("http://127.0.0.1:10000/v1/chat/completions", "aitherzeal-35b"),
    ("https://127.0.0.1:8150/v1/chat/completions", "aither-vision"),
    ("http://127.0.0.1:8080/v1/chat/completions", "default"),
]

AITHERBITS_GROUNDER_MODELS: Tuple[str, ...] = (
    "aitherbits-4b",
    "aither-bits-4b",
    "bonsai2-4b",
)

GROUNDER_PREFERRED_MODELS: Tuple[str, ...] = (
    "aitherbits-4b",
    "aither-bits-4b",
    "bonsai2-4b",
    "aither-grounder",
    "aitherzeal-35b",
    "aither-vision",
)

GROUNDER_CANDIDATES: List[Tuple[str, str]] = [
    ("http://127.0.0.1:10000/v1/chat/completions", "aitherbits-4b"),
    ("http://127.0.0.1:10000/v1/chat/completions", "aither-bits-4b"),
    ("http://127.0.0.1:10000/v1/chat/completions", "bonsai2-4b"),
    ("http://127.0.0.1:10000/v1/chat/completions", "aitherzeal-35b"),
    ("https://127.0.0.1:8150/v1/chat/completions", "aitherbits-4b"),
    ("https://127.0.0.1:8150/v1/chat/completions", "aither-grounder"),
    ("http://127.0.0.1:8080/v1/chat/completions", "default"),
]

STRUCTURED_FALLBACK_CANDIDATES: List[Tuple[str, str]] = [
    ("https://127.0.0.1:8150/v1/chat/completions", "inkling-2-mini"),
    ("http://127.0.0.1:10000/v1/chat/completions", "default"),
]

# Qwen/VL vision patch encoders require dims divisible by patch_size * spatial_merge_size (16 * 2 = 32).
VL_PATCH_ALIGN = 32
FASTEST_TARGET_DIMS: Tuple[int, int] = (640, 384)   # 20x12 = 240 visual tokens
BALANCED_TARGET_DIMS: Tuple[int, int] = (1024, 640)  # 32x20 = 640 visual tokens

# v2.0 prefix-KV session, EMA latency router, and dirty-tile fast-path constants
MAX_SESSION_TURNS = 4
LANE_COOLDOWN_S = 90.0
LANE_EMA_ALPHA = 0.35
DEFAULT_LOCAL_FIRST_MS = 1800.0
DIRTY_SKIP_THRESHOLD_PCT = 0.5
FASTEST_DIRTY_CROP_MAX_PCT = 25.0
BALANCED_DIRTY_CROP_MAX_PCT = 35.0


def _is_loopback_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(str(url or "")).hostname or "").strip().lower()
    except Exception:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


def _is_local_priority_lane(url: str, model: str = "") -> bool:
    """Return True for recovered local awzeal (:10000) or loopback AitherBits 4B / Bonsai2 4B lanes."""
    u = str(url or "").strip().lower()
    if "127.0.0.1:10000" in u or "localhost:10000" in u:
        return True
    if _is_loopback_url(u):
        ml = str(model or "").strip().lower()
        if ml in AITHERBITS_GROUNDER_MODELS or ml.startswith(("aitherbits", "aither-bits", "bonsai2")):
            return True
    return False


def _is_crop_32_aligned(crop: Dict[str, Any], *, align: int = VL_PATCH_ALIGN) -> bool:
    """Validate that a dirty crop declaring pixel dimensions is strictly `align`-aligned (default 32)."""
    step = max(1, int(align))
    raw_w = crop.get("width")
    raw_h = crop.get("height")
    if raw_w is None and raw_h is None:
        return True
    try:
        w = int(raw_w)
        h = int(raw_h)
    except (TypeError, ValueError):
        return False
    return w > 0 and h > 0 and (w % step == 0) and (h % step == 0)


def tier_target_dims(speed_tier: str) -> Tuple[int, int]:
    """Return 32-aligned (max_w, max_h) target dimensions for the configured speed tier."""
    if str(speed_tier or "fastest").strip().lower() == "fastest":
        return FASTEST_TARGET_DIMS
    return BALANCED_TARGET_DIMS


def align_vl_dims(
    width: int,
    height: int,
    *,
    max_w: int = FASTEST_TARGET_DIMS[0],
    max_h: int = FASTEST_TARGET_DIMS[1],
    align: int = VL_PATCH_ALIGN,
) -> Tuple[int, int]:
    """Compute aspect-preserving dimensions bounded by (max_w, max_h) and divisible by `align` (default 32)."""
    step = max(1, int(align))
    w_in = max(step, int(width or step))
    h_in = max(step, int(height or step))
    cap_w = max(step, (int(max_w) // step) * step)
    cap_h = max(step, (int(max_h) // step) * step)

    scale = min(1.0, cap_w / float(w_in), cap_h / float(h_in))
    sw = w_in * scale
    sh = h_in * scale

    out_w = int(round(sw / step)) * step
    out_h = int(round(sh / step)) * step
    out_w = max(step, min(cap_w, out_w))
    out_h = max(step, min(cap_h, out_h))
    return (out_w, out_h)


def _prepare_vlm_image_b64(
    frame: ScreenFrame,
    *,
    speed_tier: str = "fastest",
    align: int = VL_PATCH_ALIGN,
) -> Tuple[str, int, int]:
    """Ensure the VLM JPEG matches 32-aligned tier target bounds (<=640x384 in fastest tier)."""
    max_w, max_h = tier_target_dims(speed_tier)
    src_w = int(getattr(frame, "width", 0) or max_w)
    src_h = int(getattr(frame, "height", 0) or max_h)
    dst_w, dst_h = align_vl_dims(src_w, src_h, max_w=max_w, max_h=max_h, align=align)

    if src_w == dst_w and src_h == dst_h and getattr(frame, "b64_jpeg", ""):
        return (frame.b64_jpeg, dst_w, dst_h)

    raw_bytes = getattr(frame, "jpeg_bytes", b"")
    if not raw_bytes:
        return (str(getattr(frame, "b64_jpeg", "") or ""), src_w, src_h)

    try:
        from PIL import Image as _Image

        im = _Image.open(io.BytesIO(raw_bytes)).convert("RGB")
        im_w, im_h = im.size
        dst_w, dst_h = align_vl_dims(im_w, im_h, max_w=max_w, max_h=max_h, align=align)
        if (im_w, im_h) == (dst_w, dst_h) and getattr(frame, "b64_jpeg", ""):
            return (frame.b64_jpeg, dst_w, dst_h)
        resized = im.resize((dst_w, dst_h), _Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        quality = 70 if str(speed_tier or "fastest").strip().lower() == "fastest" else 78
        resized.save(buf, format="JPEG", quality=quality, optimize=False)
        return (base64.b64encode(buf.getvalue()).decode("ascii"), dst_w, dst_h)
    except Exception:
        return (str(getattr(frame, "b64_jpeg", "") or ""), src_w, src_h)


def format_atspi_elements(elements: Any, *, max_items: int = 40) -> List[str]:
    """Format AT-SPI interactive widgets into compact normalized 0..1000 `[role] "name"@(x,y,w,h)` entries."""
    if not elements or not isinstance(elements, (list, tuple)):
        return []
    out: List[str] = []
    seen = set()
    limit = max(0, int(max_items))
    for el in elements:
        if len(out) >= limit:
            break
        if not isinstance(el, dict):
            continue
        try:
            x = max(0, min(1000, int(round(float(el["x"])))))
            y = max(0, min(1000, int(round(float(el["y"])))))
            w = max(0, min(1000, int(round(float(el["w"])))))
            h = max(0, min(1000, int(round(float(el["h"])))))
        except (KeyError, TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        role = re.sub(r"\s+", "-", str(el.get("role") or "widget").strip().lower())[:24] or "widget"
        name = re.sub(r"\s+", " ", str(el.get("name") or "").strip()).replace('"', "'")[:36]
        entry = f'[{role}] "{name}"@({x},{y},{w},{h})'
        if entry in seen:
            continue
        seen.add(entry)
        out.append(entry)
    return out


def format_dom_elements(elements: Any, *, max_items: int = 45) -> List[str]:
    """Format browser CDP DOM elements into compact normalized 0..1000 `[role] "name"@(x,y,w,h)` entries."""
    if not elements or not isinstance(elements, (list, tuple)):
        return []
    out: List[str] = []
    seen = set()
    limit = max(0, int(max_items))
    for el in elements:
        if len(out) >= limit:
            break
        if not isinstance(el, dict):
            continue
        try:
            x = max(0, min(1000, int(round(float(el["x"])))))
            y = max(0, min(1000, int(round(float(el["y"])))))
            w = max(0, min(1000, int(round(float(el["w"])))))
            h = max(0, min(1000, int(round(float(el["h"])))))
        except (KeyError, TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        role = re.sub(r"\s+", "-", str(el.get("role") or el.get("tag") or "element").strip().lower())[:24] or "element"
        name = re.sub(r"\s+", " ", str(el.get("name") or "").strip()).replace('"', "'")[:36]
        entry = f'[{role}] "{name}"@({x},{y},{w},{h})'
        if entry in seen:
            continue
        seen.add(entry)
        out.append(entry)
    return out


def format_dirty_rects(dirty_rects: Any, *, max_items: int = 6) -> List[str]:
    """Format normalized 0..1000 dirty-tile rects into compact `(x,y,w,h)` hints."""
    if not dirty_rects or not isinstance(dirty_rects, (list, tuple)):
        return []
    out: List[str] = []
    limit = max(0, int(max_items))
    for r in dirty_rects:
        if len(out) >= limit:
            break
        if not isinstance(r, dict):
            continue
        try:
            x = max(0, min(1000, int(round(float(r["x"])))))
            y = max(0, min(1000, int(round(float(r["y"])))))
            w = max(0, min(1000, int(round(float(r["w"])))))
            h = max(0, min(1000, int(round(float(r["h"])))))
        except (KeyError, TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        out.append(f"({x},{y},{w},{h})")
    return out


def _select_dirty_crop(
    frame: ScreenFrame,
    *,
    cfg: Optional[Dict[str, Any]] = None,
    speed_tier: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Select the primary 32-aligned high-res dirty crop to attach alongside the overview frame, if enabled.

    In `fastest` tier, activates when `0.5 <= dirty_pct < 25.0` (unless `dirty_crop_max_pct` overrides it).
    """
    cfg_map = cfg if isinstance(cfg, dict) else {}
    if "send_dirty_crops" in cfg_map:
        enabled = bool(cfg_map.get("send_dirty_crops"))
    else:
        env_flag = str(os.environ.get("AWDIVE_SEND_DIRTY_CROPS") or "").strip().lower()
        enabled = env_flag not in ("0", "false", "no", "off")
    if not enabled:
        return None

    tier = str(speed_tier or cfg_map.get("speed_tier") or "fastest").strip().lower()
    default_max = FASTEST_DIRTY_CROP_MAX_PCT if tier == "fastest" else BALANCED_DIRTY_CROP_MAX_PCT
    raw_max = cfg_map.get("dirty_crop_max_pct")
    max_pct = float(raw_max) if raw_max not in (None, "") else default_max

    raw_pct = getattr(frame, "dirty_pct", None)
    if raw_pct is not None:
        try:
            pct_val = float(raw_pct)
            if pct_val < DIRTY_SKIP_THRESHOLD_PCT or pct_val >= max_pct:
                return None
        except (TypeError, ValueError):
            pass

    crops = getattr(frame, "dirty_crops", None)
    if not isinstance(crops, (list, tuple)) or not crops:
        return None
    for crop in crops:
        if (
            isinstance(crop, dict)
            and str(crop.get("b64_jpeg") or "").strip()
            and _is_crop_32_aligned(crop)
        ):
            return crop
    return None


def _parse_grounder_point(obj: Any) -> Optional[Tuple[float, float]]:
    """Parse normalized 0..1000 `(x, y)` coordinates from a fast grounder JSON response."""
    if not isinstance(obj, dict):
        return None
    x_val: Optional[float] = None
    y_val: Optional[float] = None
    if "x" in obj and "y" in obj:
        try:
            x_val = float(obj["x"])
            y_val = float(obj["y"])
        except (TypeError, ValueError):
            return None
    elif isinstance(obj.get("point"), (list, tuple)) and len(obj["point"]) >= 2:
        try:
            x_val = float(obj["point"][0])
            y_val = float(obj["point"][1])
        except (TypeError, ValueError):
            return None
    elif isinstance(obj.get("coords"), (list, tuple)) and len(obj["coords"]) >= 2:
        try:
            x_val = float(obj["coords"][0])
            y_val = float(obj["coords"][1])
        except (TypeError, ValueError):
            return None
    elif isinstance(obj.get("box"), (list, tuple)) and len(obj["box"]) >= 4:
        try:
            x1, y1, x2, y2 = (float(obj["box"][i]) for i in range(4))
            x_val = (x1 + x2) * 0.5
            y_val = (y1 + y2) * 0.5
        except (TypeError, ValueError):
            return None
    if x_val is None or y_val is None:
        return None
    if not (0.0 <= x_val <= 1000.0 and 0.0 <= y_val <= 1000.0):
        return None
    return (round(x_val, 1), round(y_val, 1))


def build_planner_context(
    frame: ScreenFrame,
    user_goal: str,
    *,
    step: int,
    max_steps: int,
    history: Sequence[str] = (),
    steer_notes: Sequence[str] = (),
    speed_tier: str = "fastest",
    ocr_items: Optional[Sequence[str]] = None,
    dom_elements: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[str]:
    """Build compact token-efficient planner context fusing window state, dirty tiles, AT-SPI, DOM, and OCR."""
    fastest = str(speed_tier or "fastest").strip().lower() == "fastest"
    cx, cy = getattr(frame, "cursor_norm", (500, 500))
    delta = float(getattr(frame, "delta_score", 0.0) or 0.0)
    lines = [
        f"Goal: {user_goal}",
        f"Step: {step}/{max_steps} | Cursor: ({cx},{cy}) | Delta: {delta:.1f}",
    ]

    aw = getattr(frame, "active_window", None)
    if isinstance(aw, dict) and aw:
        cls = str(aw.get("class") or "").strip()[:32]
        title = re.sub(r"\s+", " ", str(aw.get("title") or "").strip()).replace('"', "'")[:64]
        ws = aw.get("workspace")
        at = aw.get("at")
        sz = aw.get("size")
        aw_parts = [p for p in (cls, f'"{title}"' if title else "") if p]
        meta_bits = []
        if ws not in (None, ""):
            meta_bits.append(f"ws{ws}")
        if isinstance(at, (list, tuple)) and len(at) == 2 and isinstance(sz, (list, tuple)) and len(sz) == 2:
            meta_bits.append(f"@{at[0]},{at[1]} {sz[0]}x{sz[1]}")
        if aw_parts or meta_bits:
            lines.append("Active: " + " ".join(aw_parts) + (f" ({' '.join(meta_bits)})" if meta_bits else ""))

    open_wins = getattr(frame, "open_windows", None) or []
    if open_wins:
        win_cap = 6 if fastest else 8
        win_strs = []
        for w in open_wins[:win_cap]:
            if isinstance(w, dict):
                wcls = str(w.get("class") or "")[:20]
                wtitle = str(w.get("title") or "")[:28]
                wws = w.get("ws", "")
                win_strs.append(f"{wcls}:{wtitle}(ws{wws})")
        if win_strs:
            lines.append("Windows: " + ", ".join(win_strs))

    # Duck-typed dirty-tile delta hints from screen_stream / dirty_tiles
    dirty_rects_fmt = format_dirty_rects(getattr(frame, "dirty_rects", []), max_items=4 if fastest else 6)
    raw_dirty_pct = getattr(frame, "dirty_pct", None)
    dirty_pct_val: Optional[float] = None
    if raw_dirty_pct is not None:
        try:
            dirty_pct_val = max(0.0, min(100.0, float(raw_dirty_pct)))
        except (TypeError, ValueError):
            dirty_pct_val = None
    if dirty_rects_fmt:
        pct_note = f"; {dirty_pct_val:.1f}% changed" if dirty_pct_val is not None else ""
        lines.append(f"Dirty regions (0..1000 x,y,w,h{pct_note}): " + ", ".join(dirty_rects_fmt))
    elif dirty_pct_val is not None and dirty_pct_val < 100.0:
        if dirty_pct_val <= 0.01:
            lines.append("Dirty regions: 0.0% changed (unchanged screen)")
        else:
            lines.append(f"Dirty regions: {dirty_pct_val:.1f}% changed")

    atspi_cap = 35 if fastest else 50
    atspi_items = format_atspi_elements(getattr(frame, "atspi_elements", None), max_items=atspi_cap)
    if atspi_items:
        lines.append('AT-SPI widgets (0..1000 [role] "name"@(x,y,w,h)): ' + "; ".join(atspi_items))

    dom_src = dom_elements if dom_elements is not None else getattr(frame, "dom_elements", None)
    dom_cap = 35 if fastest else 45
    dom_items = format_dom_elements(dom_src, max_items=dom_cap)
    if dom_items:
        lines.append('DOM elements (0..1000 [role] "name"@(x,y,w,h)): ' + "; ".join(dom_items))

    if ocr_items:
        lines.append('OCR text (0..1000 "label"@(cx,cy)): ' + ", ".join(ocr_items))

    if history:
        h_cap = 4 if fastest else 5
        recent = [str(h) for h in list(history)[-h_cap:]]
        if fastest:
            lines.append("Recent: " + " | ".join(recent))
        else:
            lines.append("Recent steps:\n" + "\n".join(f"- {h}" for h in recent))

    if steer_notes:
        lines.append("REDIRECT NOW (prioritize immediately): " + " | ".join(str(s) for s in steer_notes))

    return lines


def _normalize_completions_url(url: str) -> str:
    u = str(url or "").strip().rstrip("/")
    if not u:
        return ""
    if not u.endswith("/chat/completions"):
        u = u + ("/chat/completions" if u.endswith("/v1") else "/v1/chat/completions")
    return u


def _extract_completion_text(data: Dict[str, Any]) -> Tuple[str, Optional[int]]:
    content = ""
    comp_tokens: Optional[int] = None
    try:
        msg = data["choices"][0]["message"]
        content = str(msg.get("content") or "")
    except Exception:
        pass
    try:
        usage = data.get("usage")
        if isinstance(usage, dict) and "completion_tokens" in usage:
            comp_tokens = int(usage["completion_tokens"])
    except Exception:
        pass
    return content, comp_tokens


def _extract_ocr_boxes(frame: ScreenFrame, max_items: int = 60) -> List[str]:
    """Extract normalized 0..1000 UI text bounding boxes from frame via local tesseract TSV.

    Automatically inverts dark-mode desktops (UprizeOS/AitherOS Obsidian themes) so
    Tesseract sees crisp black-on-white UI labels.
    """
    try:
        import io as _io
        from PIL import Image as _Image, ImageOps as _ImageOps
        im = _Image.open(_io.BytesIO(frame.jpeg_bytes)).convert("L")
        # Detect dark-mode desktop and invert for crisp OCR
        mean_luma = sum(im.resize((32, 20)).getdata()) / 640.0
        if mean_luma < 128.0:
            im = _ImageOps.invert(im)
        ocr_w, ocr_h = im.size
        buf = _io.BytesIO()
        im.save(buf, format="PNG")
        r = subprocess.run(
            ["tesseract", "stdin", "stdout", "--psm", "3", "tsv"],
            input=buf.getvalue(),
            capture_output=True,
            timeout=4.0,
        )
        if r.returncode != 0 or not r.stdout:
            return []
        lines = r.stdout.decode("utf-8", errors="ignore").splitlines()[1:]
        w = max(1, ocr_w)
        h = max(1, ocr_h)
        # Group adjacent words on same (block, par, line) into concise UI labels
        grouped: Dict[Tuple[str, str, str], List[Tuple[int, int, int, int, str]]] = {}
        for ln in lines:
            cols = ln.split("\t")
            if len(cols) < 12:
                continue
            txt = cols[11].strip()
            if not txt or len(txt) < 2:
                continue
            try:
                conf = float(cols[10])
                if conf < 45:
                    continue
                x, y, bw, bh = int(cols[6]), int(cols[7]), int(cols[8]), int(cols[9])
            except ValueError:
                continue
            key = (cols[2], cols[3], cols[4])
            grouped.setdefault(key, []).append((x, y, bw, bh, txt))

        items: List[str] = []
        for parts in grouped.values():
            label = " ".join(p[4] for p in parts)[:42]
            x0 = min(p[0] for p in parts)
            y0 = min(p[1] for p in parts)
            x1 = max(p[0] + p[2] for p in parts)
            y1 = max(p[1] + p[3] for p in parts)
            cx = int(round(((x0 + x1) / 2.0) * 1000.0 / w))
            cy = int(round(((y0 + y1) / 2.0) * 1000.0 / h))
            items.append(f'"{label}"@({cx},{cy})')
            if len(items) >= max_items:
                break
        return items
    except Exception:
        return []


def _ssl_noverify() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _pick_available_model(
    models: Sequence[Any],
    preferred_ids: Sequence[str],
    fallback_id: str,
) -> Optional[str]:
    """Select the highest-priority available model id from an OpenAI `/v1/models` list."""
    available: List[str] = []
    for m in models:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or "").strip()
        if not mid:
            continue
        avail = (m.get("aither") or {}).get("available") if isinstance(m.get("aither"), dict) else None
        if avail is False:
            continue
        available.append(mid)
    if not available:
        return None
    by_lower = {mid.lower(): mid for mid in available}
    for pref in preferred_ids:
        pl = str(pref or "").strip().lower()
        if pl and pl in by_lower:
            return by_lower[pl]
    return available[0] or fallback_id


def probe_vision_backend(cfg: Dict[str, Any]) -> Tuple[str, str]:
    """Return the fastest live (chat_completions_url, model_id) supporting multimodal vision."""
    custom_url = str(
        cfg.get("vision_url")
        or os.environ.get("AWDIVE_VISION_URL")
        or os.environ.get("AITHERDIVE_VISION_URL")
        or os.environ.get("AWVISION_URL")
        or ""
    ).strip()
    custom_model = str(
        cfg.get("vision_model")
        or os.environ.get("AWDIVE_VISION_MODEL")
        or os.environ.get("AITHERDIVE_VISION_MODEL")
        or os.environ.get("AWVISION_MODEL")
        or ""
    ).strip()
    if custom_url:
        u = custom_url.rstrip("/")
        if not u.endswith("/chat/completions"):
            u = u + ("/chat/completions" if u.endswith("/v1") else "/v1/chat/completions")
        return (u, custom_model or "aither-vision")

    ctx = _ssl_noverify()
    # 1. Probe local-first OpenAI-compatible vision endpoints (recovered local awzeal :10000, MicroScheduler :8150, llama.cpp :8080)
    probe_bases: List[Tuple[str, Tuple[str, ...]]] = []
    extra_eps = list(cfg.get("vision_endpoints") or [])
    env_eps = os.environ.get("AWDIVE_VISION_ENDPOINTS", "")
    if env_eps:
        extra_eps.extend(p.strip() for p in env_eps.split(",") if p.strip())
    for extra in extra_eps:
        if isinstance(extra, str) and extra.strip():
            probe_bases.append((extra.strip().rstrip("/"), ("aither-vision", "aitherzeal-35b", *AITHERBITS_GROUNDER_MODELS)))
    probe_bases.extend([
        ("http://127.0.0.1:10000", ("aitherzeal-35b", *AITHERBITS_GROUNDER_MODELS, "aither-vision")),
        ("https://127.0.0.1:8150", ("aither-vision", "aitherzeal-35b", *AITHERBITS_GROUNDER_MODELS)),
        ("http://127.0.0.1:8080", ("default", "aitherzeal-35b", *AITHERBITS_GROUNDER_MODELS)),
    ])
    for base, preferred_ids in probe_bases:
        try:
            with urllib.request.urlopen(
                f"{base}/v1/models",
                timeout=2.0,
                context=ctx if base.startswith("https://") else None,
            ) as r:
                d = json.loads(r.read().decode("utf-8", "ignore"))
            models = d.get("data") or []
            chosen = _pick_available_model(models, preferred_ids, preferred_ids[0])
            if chosen:
                return (f"{base}/v1/chat/completions", chosen)
        except Exception:
            pass

    return VISION_CANDIDATES[0]


def probe_grounder_backend(cfg: Dict[str, Any]) -> Tuple[str, str]:
    """Resolve or auto-discover a local-first fast UI grounder (AitherBits 4B / Bonsai2 4B / local awzeal :10000).

    Opt-in by default: returns `("", "")` when `grounder_url` is empty unless `auto_discover_grounder` is True.
    Set `grounder_url="auto"` (or `AWDIVE_GROUNDER_URL=auto`) to auto-discover live local grounder models.
    """
    raw_url = str(
        cfg.get("grounder_url")
        or os.environ.get("AWDIVE_GROUNDER_URL")
        or ""
    ).strip()
    custom_model = str(
        cfg.get("grounder_model")
        or os.environ.get("AWDIVE_GROUNDER_MODEL")
        or ""
    ).strip()
    auto_flag = raw_url.lower() == "auto" or bool(cfg.get("auto_discover_grounder"))
    if not raw_url and not auto_flag:
        return ("", "")
    if raw_url and not auto_flag:
        return (_normalize_completions_url(raw_url), custom_model or "aither-grounder")

    ctx = _ssl_noverify()
    preferred_ids: Tuple[str, ...] = (
        (custom_model, *GROUNDER_PREFERRED_MODELS) if custom_model else GROUNDER_PREFERRED_MODELS
    )
    probe_bases: List[str] = []
    extra_eps = list(cfg.get("grounder_endpoints") or [])
    env_eps = os.environ.get("AWDIVE_GROUNDER_ENDPOINTS", "")
    if env_eps:
        extra_eps.extend(p.strip() for p in env_eps.split(",") if p.strip())
    for extra in extra_eps:
        if isinstance(extra, str) and extra.strip():
            b = extra.strip().rstrip("/")
            if b.endswith("/v1/chat/completions"):
                b = b[: -len("/v1/chat/completions")]
            elif b.endswith("/v1"):
                b = b[: -len("/v1")]
            if b and b not in probe_bases:
                probe_bases.append(b)
    for default_base in ("http://127.0.0.1:10000", "https://127.0.0.1:8150", "http://127.0.0.1:8080"):
        if default_base not in probe_bases:
            probe_bases.append(default_base)

    for base in probe_bases:
        try:
            with urllib.request.urlopen(
                f"{base}/v1/models",
                timeout=1.5,
                context=ctx if base.startswith("https://") else None,
            ) as r:
                d = json.loads(r.read().decode("utf-8", "ignore"))
            models = d.get("data") or []
            chosen = _pick_available_model(models, preferred_ids, custom_model or "aitherbits-4b")
            if chosen:
                return (f"{base}/v1/chat/completions", chosen)
        except Exception:
            pass
    return ("", "")


def _extract_json_obj(raw: str) -> Optional[Dict[str, Any]]:
    text = str(raw or "").strip()
    # Strip <think>...</think> blocks if any
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    # Scan for first balanced {...}
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start : i + 1])
                        if isinstance(obj, dict):
                            return obj
                    except Exception:
                        return None
    return None


KNOWN_ACTION_TYPES = frozenset({
    "annotate",
    "clear_annotations",
    "click",
    "move",
    "drag",
    "scroll",
    "type",
    "key",
    "open_app",
    "workspace",
    "wait",
    "done",
    "confirm",
})


def _normalize_action(act: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize shorthand LLM action dicts into canonical `{"type": "<kind>", ...}` form.

    Handles:
      - Canonical: `{"type": "click", "x": 100, "y": 200}`
      - Shorthand dict: `{"annotate": {"shapes": [...]}}`, `{"done": {"summary": "ok"}}`, `{"type": {"text": "hi"}}`
      - Shorthand scalar/list: `{"done": "summary"}`, `{"key": "Return"}`, `{"annotate": [{...}]}`, `{"wait": 300}`
      - Alternate key: `{"action": "click", "x": 100, "y": 200}`
    """
    if not isinstance(act, dict):
        return {}
    raw_type = act.get("type")
    if isinstance(raw_type, str) and raw_type.strip():
        return act
    if isinstance(raw_type, dict):
        merged = {k: v for k, v in act.items() if k != "type"}
        merged.update(raw_type)
        merged["type"] = "type"
        return merged

    alt_action = act.get("action")
    if isinstance(alt_action, str) and alt_action.strip().lower() in KNOWN_ACTION_TYPES:
        merged = {k: v for k, v in act.items() if k != "action"}
        merged["type"] = alt_action.strip().lower()
        return merged

    matched = [k for k in act.keys() if isinstance(k, str) and k.strip().lower() in KNOWN_ACTION_TYPES]
    if len(matched) == 1:
        key = matched[0]
        kind = key.strip().lower()
        val = act[key]
        rest = {k: v for k, v in act.items() if k != key}
        if isinstance(val, dict):
            return {"type": kind, **rest, **val}
        if isinstance(val, list) and kind == "annotate":
            return {"type": "annotate", **rest, "shapes": val}
        if isinstance(val, str):
            field_map = {
                "done": "summary",
                "key": "keys",
                "open_app": "command",
                "confirm": "reason",
                "type": "text",
            }
            target_field = field_map.get(kind, "value")
            return {"type": kind, **rest, target_field: val}
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            if kind == "wait":
                return {"type": "wait", **rest, "ms": int(val)}
            if kind == "workspace":
                return {"type": "workspace", **rest, "num": int(val)}
        return {"type": kind, **rest}

    return act


def is_high_risk_action(action: Dict[str, Any], thought: str = "") -> Optional[str]:
    action = _normalize_action(action)
    kind = str(action.get("type") or "").lower()
    if kind == "confirm":
        return str(action.get("reason") or "High-impact action requires confirmation")
    hay = " ".join(
        str(action.get(k) or "")
        for k in ("label", "reason", "text", "command", "keys", "target")
    )
    if action.get("high_risk"):
        return str(action.get("reason") or f"Confirm: {hay or kind}")
    m = HIGH_RISK_PATTERNS.search(hay)
    if m and kind in ("click", "type", "key", "open_app"):
        return f"High-impact action detected ({m.group(0)}): {hay[:90]}"
    return None


@dataclass
class PendingConfirmation:
    action: Dict[str, Any]
    reason: str
    deadline: float
    event: threading.Event = field(default_factory=threading.Event)
    approved: Optional[bool] = None


class AwdiveEngine:
    """Real-time vision-action computer-use engine with live interruption, takeover, and annotations."""

    def __init__(
        self,
        *,
        cfg: Optional[Dict[str, Any]] = None,
        on_state: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_annotations: Optional[Callable[[List[Dict[str, Any]]], None]] = None,
        on_ripple: Optional[Callable[[int, int, str], None]] = None,
        on_cursor: Optional[Callable[[int, int, bool], None]] = None,
        on_confirm: Optional[Callable[[Optional[Dict[str, Any]]], None]] = None,
        on_speak: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.cfg = cfg or load_config()
        self.on_state = on_state
        self.on_annotations = on_annotations
        self.on_ripple = on_ripple
        self.on_cursor = on_cursor
        self.on_confirm = on_confirm
        self.on_speak = on_speak

        self.input = WaylandVirtualInput()
        self.input.set_cursor_callback(self._handle_cursor_step)
        max_dim = tier_target_dims(str(self.cfg.get("speed_tier") or "fastest"))[0]
        self.stream = LiveScreenStream(fps=float(self.cfg.get("stream_fps") or 3.5), max_dim=max_dim)

        self._lock = threading.RLock()
        self._phase = "idle"  # idle | seeing | acting | paused_takeover | awaiting_confirm | guide | done | error
        self._status_text = "Ready · Ctrl+Space"
        self._goal = ""
        self._mode = str(self.cfg.get("mode") or "drive")
        self._step = 0
        self._history: List[str] = []
        self._steering_queue: List[str] = []
        self._last_partial_transcript = ""
        self._partial_preview = ""
        self._partial_steer_pending = False
        self._speculative_thread: Optional[threading.Thread] = None
        self._run_id = 0
        self._stop_ev = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._pending_confirm: Optional[PendingConfirmation] = None
        self._vision_url, self._vision_model = probe_vision_backend(self.cfg)
        self._grounder_url, self._grounder_model = self._resolve_grounder()
        self._single_image_urls: set[str] = set()
        self._vlm_cooldown_until = 0.0
        self._last_latency_ms = 0.0
        # v2.0 persistent prefix-KV session, EMA latency router, and dirty-tile fast-path state
        self._session_turns: List[Dict[str, str]] = []
        self._session_sys_prompt: str = ""
        self._lane_ema_ms: Dict[Tuple[str, str], float] = {}
        self._lane_cooldown_until: Dict[Tuple[str, str], float] = {}
        self._unchanged_skips: int = 0

    def _handle_cursor_step(self, x: int, y: int) -> None:
        if self.on_cursor:
            try:
                self.on_cursor(x, y, self._phase in ("seeing", "acting"))
            except Exception:
                pass

    def reset_session(self) -> None:
        """Reset the rolling prefix-KV conversation turn cache and anchored system prompt."""
        with self._lock:
            self._session_turns.clear()
            self._session_sys_prompt = ""

    def _use_prefix_cache(self) -> bool:
        return bool(self.cfg.get("use_prefix_cache", True))

    def _get_session_system_prompt(self) -> str:
        if not self._use_prefix_cache():
            return self._build_system_prompt()
        with self._lock:
            if not self._session_sys_prompt:
                self._session_sys_prompt = self._build_system_prompt()
            return self._session_sys_prompt

    def _build_session_messages(self, sys_prompt: str, current_user_content: Any) -> List[Dict[str, Any]]:
        messages: List[Dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
        if self._use_prefix_cache():
            with self._lock:
                turns = list(self._session_turns[-MAX_SESSION_TURNS:])
            for turn in turns:
                messages.append({"role": "user", "content": turn["user"]})
                messages.append({"role": "assistant", "content": turn["assistant"]})
        messages.append({"role": "user", "content": current_user_content})
        return messages

    def _record_session_turn(
        self,
        user_text: str,
        assistant_text: str,
        *,
        run_id: Optional[int] = None,
        stop_ev: Optional[threading.Event] = None,
    ) -> None:
        if not self._use_prefix_cache():
            return
        if stop_ev is not None and stop_ev.is_set():
            return
        with self._lock:
            if run_id is not None and run_id != self._run_id:
                return
            self._session_turns.append({
                "user": str(user_text),
                "assistant": str(assistant_text),
            })
            if len(self._session_turns) > MAX_SESSION_TURNS:
                self._session_turns = self._session_turns[-MAX_SESSION_TURNS:]

    def _local_first_threshold_ms(self) -> float:
        try:
            return max(100.0, float(self.cfg.get("local_first_ms") or DEFAULT_LOCAL_FIRST_MS))
        except (TypeError, ValueError):
            return DEFAULT_LOCAL_FIRST_MS

    def _record_lane_success(self, url: str, model: str, latency_ms: float) -> float:
        key = (_normalize_completions_url(url), str(model))
        lat = max(0.0, float(latency_ms))
        with self._lock:
            prev = self._lane_ema_ms.get(key)
            ema = lat if prev is None else (LANE_EMA_ALPHA * lat + (1.0 - LANE_EMA_ALPHA) * prev)
            self._lane_ema_ms[key] = round(ema, 1)
            self._lane_cooldown_until.pop(key, None)
            return self._lane_ema_ms[key]

    def _demote_lane(self, url: str, model: str, *, cooldown_s: float = LANE_COOLDOWN_S) -> float:
        key = (_normalize_completions_url(url), str(model))
        until = time.monotonic() + max(0.0, float(cooldown_s))
        with self._lock:
            self._lane_cooldown_until[key] = until
        return until

    def _is_lane_cooled_down(self, url: str, model: str, *, now: Optional[float] = None) -> bool:
        ts = time.monotonic() if now is None else float(now)
        key = (_normalize_completions_url(url), str(model))
        with self._lock:
            until = self._lane_cooldown_until.get(key, 0.0)
            if until <= ts:
                self._lane_cooldown_until.pop(key, None)
                return False
            return True

    def _rank_candidates(
        self,
        candidates: Sequence[Tuple[str, str]],
        *,
        has_explicit_override: bool = False,
        include_cooled: bool = False,
        now: Optional[float] = None,
    ) -> List[Tuple[str, str]]:
        """Order `(url, model)` lanes with adaptive local-first EMA promotion and 90s demotion filtering."""
        ts = time.monotonic() if now is None else float(now)
        local_thresh = self._local_first_threshold_ms()
        deduped: List[Tuple[str, str]] = []
        for u, m in candidates:
            nu = _normalize_completions_url(u)
            if not nu:
                continue
            pair = (nu, str(m))
            if pair not in deduped:
                deduped.append(pair)

        with self._lock:
            ema_snap = dict(self._lane_ema_ms)
            # Prune expired cooldowns while snapshotting
            expired = [k for k, until in self._lane_cooldown_until.items() if until <= ts]
            for k in expired:
                self._lane_cooldown_until.pop(k, None)
            cd_snap = dict(self._lane_cooldown_until)

        scored: List[Tuple[Tuple[int, float, int], Tuple[str, str]]] = []
        for idx, pair in enumerate(deduped):
            u, m = pair
            until = cd_snap.get(pair, 0.0)
            cooled = until > ts
            if cooled and not include_cooled:
                continue
            is_local = _is_local_priority_lane(u, m)
            ema = ema_snap.get(pair)
            if cooled:
                sort_key = (2, until, idx)
            elif is_local and ema is not None and ema < local_thresh:
                sort_key = (0, ema, idx)
            elif is_local and ema is None and not has_explicit_override:
                sort_key = (0, local_thresh, idx)
            elif ema is not None:
                sort_key = (1, ema, idx)
            else:
                sort_key = (1, local_thresh + 10000.0 + float(idx), idx)
            scored.append((sort_key, pair))

        scored.sort(key=lambda item: item[0])
        return [pair for _, pair in scored]

    def update_config(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            prev_mode = self._mode
            prev_tier = str(self.cfg.get("speed_tier") or "fastest")
            prev_prefix = bool(self.cfg.get("use_prefix_cache", True))
            prev_vurl = str(self.cfg.get("vision_url") or "")
            prev_vmod = str(self.cfg.get("vision_model") or "")
            self.cfg.update(updates)
            self._mode = str(self.cfg.get("mode") or "drive")
            max_dim = tier_target_dims(str(self.cfg.get("speed_tier") or "fastest"))[0]
            self.stream.configure(fps=float(self.cfg.get("stream_fps") or 3.5), max_dim=max_dim)
            self._vision_url, self._vision_model = probe_vision_backend(self.cfg)
            self._grounder_url, self._grounder_model = self._resolve_grounder()
            if (
                self._mode != prev_mode
                or str(self.cfg.get("speed_tier") or "fastest") != prev_tier
                or bool(self.cfg.get("use_prefix_cache", True)) != prev_prefix
                or str(self.cfg.get("vision_url") or "") != prev_vurl
                or str(self.cfg.get("vision_model") or "") != prev_vmod
            ):
                self._session_turns.clear()
                self._session_sys_prompt = ""
        self._emit_state()
        return dict(self.cfg)

    def _emit_state(self) -> None:
        if not self.on_state:
            return
        try:
            self.on_state(self.get_status())
        except Exception:
            pass

    def get_status(self) -> Dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            cooled_lanes = [
                f"{m}@{u}"
                for (u, m), until in self._lane_cooldown_until.items()
                if until > now
            ]
            lane_ema = {
                f"{m}@{u}": ms
                for (u, m), ms in self._lane_ema_ms.items()
            }
            return {
                "phase": self._phase,
                "status_text": self._status_text,
                "goal": self._goal,
                "mode": self._mode,
                "speed_tier": self.cfg.get("speed_tier", "fastest"),
                "cursor_speed": self.cfg.get("cursor_speed", "fast"),
                "step": self._step,
                "active": self._phase in ("seeing", "acting", "awaiting_confirm"),
                "paused_takeover": self._phase == "paused_takeover",
                "vision_url": self._vision_url,
                "vision_model": self._vision_model,
                "grounder_url": self._grounder_url,
                "grounder_model": self._grounder_model,
                "last_latency_ms": self._last_latency_ms,
                "local_first_ms": self._local_first_threshold_ms(),
                "lane_ema_ms": lane_ema,
                "cooled_lanes": cooled_lanes,
                "use_prefix_cache": self._use_prefix_cache(),
                "session_turns": len(self._session_turns),
                "unchanged_skips": self._unchanged_skips,
                "partial_transcript": self._partial_preview,
                "stream": self.stream.stats(),
                "history": list(self._history[-6:]),
            }

    def _trigger_speculative_capture(self) -> None:
        """Warm up the screen stream asynchronously so a fresh frame + AT-SPI snapshot is ready before speech ends."""
        with self._lock:
            if self._speculative_thread and self._speculative_thread.is_alive():
                return

            def _warm() -> None:
                try:
                    self.stream.start()
                    self.stream.get_latest(max_age_s=0.35)
                except Exception:
                    pass

            t = threading.Thread(target=_warm, name="awdive-speculative-cap", daemon=True)
            self._speculative_thread = t
            t.start()

    def accept_partial_transcript(self, text: str) -> Dict[str, Any]:
        """Handle incremental streaming voice transcript without spawning duplicate worker threads.

        - While active (seeing/acting/awaiting_confirm): updates live status preview and coalesces a
          mid-sentence redirection onto the steering queue so the active batch yields cleanly.
        - While idle: updates status preview and triggers early speculative screen capture so a fresh
          frame is already warm by the time the final transcript arrives.
        """
        clean = re.sub(r"\s+", " ", str(text or "").strip())
        if not clean:
            return {"ok": True, "ignored": True, "reason": "empty"}

        with self._lock:
            if clean == self._last_partial_transcript:
                return {"ok": True, "ignored": True, "reason": "duplicate"}
            self._last_partial_transcript = clean
            self._partial_preview = clean

            is_active = bool(
                self._worker
                and self._worker.is_alive()
                and self._phase in ("seeing", "acting", "awaiting_confirm")
            )
            if is_active:
                if self._partial_steer_pending and self._steering_queue:
                    self._steering_queue[-1] = clean
                else:
                    self._steering_queue.append(clean)
                    self._partial_steer_pending = True
                self._status_text = f"Hearing: {clean[:62]}…"
                self._emit_state()
                return {
                    "ok": True,
                    "active": True,
                    "queued_redirect": True,
                    "text": clean,
                }

            self._status_text = f"Hearing: {clean[:62]}…"

        self._trigger_speculative_capture()
        self._emit_state()
        return {
            "ok": True,
            "active": False,
            "speculative_capture": True,
            "text": clean,
        }

    def start_task(self, goal: str, *, mode: Optional[str] = None) -> Dict[str, Any]:
        clean = str(goal or "").strip()
        if not clean:
            return {"ok": False, "error": "empty goal"}

        with self._lock:
            prev_mode = self._mode
            if mode in ("drive", "guide"):
                self._mode = mode
            mode_changed = self._mode != prev_mode
            self._last_partial_transcript = ""
            self._partial_preview = ""
            # If already running, treat as live mid-stream steering/redirection!
            if self._worker and self._worker.is_alive() and self._phase in ("seeing", "acting", "awaiting_confirm"):
                if mode_changed:
                    self._session_turns.clear()
                    self._session_sys_prompt = ""
                if self._partial_steer_pending and self._steering_queue:
                    self._steering_queue[-1] = clean
                else:
                    self._steering_queue.append(clean)
                self._partial_steer_pending = False
                self._status_text = f"Redirecting: {clean[:60]}"
                if self._pending_confirm:
                    self._pending_confirm.approved = False
                    self._pending_confirm.event.set()
                self._emit_state()
                return {"ok": True, "redirected": True, "goal": clean}

            self._stop_ev.set()
            stop_ev = threading.Event()
            self._stop_ev = stop_ev
            self._run_id += 1
            run_id = self._run_id
            self.input.reset_takeover()
            self._goal = clean
            self._step = 0
            self._history = []
            self._steering_queue = []
            self._partial_steer_pending = False
            self._session_turns.clear()
            self._session_sys_prompt = ""
            self._unchanged_skips = 0
            self._phase = "seeing"
            self._status_text = f"Seeing screen for: {clean[:58]}"
            self.stream.start()
            self._worker = threading.Thread(
                target=self._run_loop,
                args=(run_id, stop_ev),
                name=f"awdive-agent-{run_id}",
                daemon=True,
            )
            self._worker.start()

        self._emit_state()
        return {"ok": True, "started": True, "goal": clean, "mode": self._mode}

    def _is_run_current(self, run_id: int, stop_ev: threading.Event) -> bool:
        if stop_ev.is_set():
            return False
        with self._lock:
            return run_id == self._run_id

    def resume_after_takeover(self) -> bool:
        with self._lock:
            if self._phase != "paused_takeover" or not self._goal:
                return False
            goal = self._goal
            mode = self._mode
        self.start_task(goal, mode=mode)
        return True

    def resolve_confirmation(self, approved: bool) -> bool:
        with self._lock:
            pc = self._pending_confirm
            if pc is None:
                return False
            pc.approved = bool(approved)
            pc.event.set()
            return True

    def stop(self, *, reason: str = "Stopped", paused_takeover: bool = False) -> None:
        with self._lock:
            self._run_id += 1
            self._stop_ev.set()
            if self._pending_confirm:
                self._pending_confirm.approved = False
                self._pending_confirm.event.set()
                self._pending_confirm = None
            self._last_partial_transcript = ""
            self._partial_preview = ""
            self._partial_steer_pending = False
            self._session_turns.clear()
            self._session_sys_prompt = ""
            self._phase = "paused_takeover" if paused_takeover else "idle"
            self._status_text = reason
        self.stream.stop()
        if self.on_confirm:
            self.on_confirm(None)
        if self.on_cursor:
            self.on_cursor(0, 0, False)
        if not paused_takeover and self.on_annotations:
            self.on_annotations([])
        self._emit_state()

    def _build_system_prompt(self, *, mode_override: Optional[str] = None) -> str:
        mode = mode_override or self._mode
        fastest = str(self.cfg.get("speed_tier") or "fastest").strip().lower() == "fastest"
        if fastest:
            mode_line = (
                'MODE=GUIDE: NEVER emit click/drag/type/key/scroll/open_app; ONLY emit {"type":"annotate",...} + {"type":"done","summary":"..."}.'
                if mode == "guide"
                else "MODE=DRIVE: Batch 2-4 deterministic actions (e.g. annotate->click->type->key). Always annotate click targets."
            )
            return (
                "awdive real-time Wayland/Hyprland computer-use agent. Coords are 0..1000 (0,0 top-left; 1000,1000 bottom-right).\n"
                f"{mode_line}\n"
                'AT-SPI widgets & browser DOM elements are `[role] "name"@(x,y,w,h)` in 0..1000; prefer deterministic center `(x+w/2,y+h/2)` alongside pixels/OCR.\n'
                'Reply ONLY with one JSON object (no markdown): {"thought":"1-line","speak":"<=12 words or empty","actions":[...]}\n'
                'Each action object MUST include "type": '
                '{"type":"annotate","shapes":[{"kind":"circle|box|arrow|text","x":0,"y":0,"w":0,"h":0,"x2":0,"y2":0,"r":26,"label":"","color":"#10b981"}]} | '
                '{"type":"click","x":0,"y":0,"button":"left","clicks":1,"label":"","high_risk":false} | '
                '{"type":"move","x":0,"y":0} | {"type":"drag","x1":0,"y1":0,"x2":0,"y2":0} | '
                '{"type":"scroll","x":0,"y":0,"dy":3} | {"type":"type","text":"","submit":false} | '
                '{"type":"key","keys":"Return|Escape|Ctrl+l"} | {"type":"open_app","command":""} | '
                '{"type":"workspace","num":1} | {"type":"wait","ms":400} | {"type":"done","summary":""}\n'
                'Rules: high_risk=true for delete/send/pay/destructive; ignore top-center awdive HUD pill; end with {"type":"done","summary":"..."}.'
            )

        guide_clause = (
            "MODE = GUIDE (TUTOR ONLY): NEVER emit click/drag/type/key/scroll/open_app actions. "
            "ONLY emit 'annotate' shapes (circle, box, arrow, text) to visually highlight UI elements on screen "
            "and 'done' with a helpful spoken/written guide explaining where the user should click."
            if mode == "guide"
            else (
                "MODE = DRIVE (LIVE COMPUTER USE): Execute the user's goal directly and rapidly using actions. "
                "You may batch 2-4 deterministic sequential actions in one turn (for example: annotate -> click -> type -> key Return) "
                "for awdive-level speed. Always include a helpful brief 'annotate' circle/box on the element you are about to click "
                "so the user can follow along visually."
            )
        )
        return (
            "You are awdive, the real-time multimodal computer-use agent built into awnix / AitherOS / UprizeOS (Hyprland Wayland Linux).\n"
            "All screen coordinates use a normalized 0..1000 scale where (0,0) is top-left and (1000,1000) is bottom-right of the visible monitor.\n"
            'When AT-SPI widgets or browser DOM elements are provided as `[role] "name"@(x,y,w,h)` (0..1000 coords), use their deterministic center `(x+w/2, y+h/2)` alongside visual pixels and OCR.\n'
            f"{guide_clause}\n\n"
            "Return ONLY a single valid JSON object (no markdown fences, no commentary) with this schema:\n"
            "{\n"
            '  "thought": "very brief 1-line observation",\n'
            '  "speak": "optional short <=14 word voice update or empty string",\n'
            '  "actions": [\n'
            '    {"type": "annotate", "shapes": [{"kind": "circle|box|arrow|text", "x": 0..1000, "y": 0..1000, "w": 0..1000, "h": 0..1000, "x2": 0..1000, "y2": 0..1000, "r": 26, "label": "short label", "color": "#10b981"}]},\n'
            '    {"type": "click", "x": 0..1000, "y": 0..1000, "button": "left|right|middle", "clicks": 1, "label": "what you click", "high_risk": false},\n'
            '    {"type": "move", "x": 0..1000, "y": 0..1000},\n'
            '    {"type": "drag", "x1": 0..1000, "y1": 0..1000, "x2": 0..1000, "y2": 0..1000},\n'
            '    {"type": "scroll", "x": 0..1000, "y": 0..1000, "dy": 3},\n'
            '    {"type": "type", "text": "text to enter", "submit": false},\n'
            '    {"type": "key", "keys": "Return|Escape|Ctrl+l|Ctrl+t|Alt+Tab|Super+Return"},\n'
            '    {"type": "open_app", "command": "foot|chromium|thunar|awnix-browser"},\n'
            '    {"type": "workspace", "num": 1},\n'
            '    {"type": "wait", "ms": 400},\n'
            '    {"type": "done", "summary": "concise completion summary"}\n'
            "  ]\n"
            "}\n"
            "Rules:\n"
            "- Set high_risk=true on any action that sends an email/message, deletes files, submits payment, or runs destructive commands.\n"
            "- Prefer exact coordinates centered on visible buttons/inputs. Ignore the top-center awdive HUD pill itself.\n"
            "- When the task is complete (or in Guide mode once annotations are drawn), finish with {\"type\": \"done\", \"summary\": \"...\"}."
        )

    def _resolve_vision_candidates(self, *, include_cooled: bool = False) -> List[Tuple[str, str]]:
        candidates: List[Tuple[str, str]] = []
        if self._vision_url and not str(self._vision_model or "").endswith("+ocr"):
            candidates.append((_normalize_completions_url(self._vision_url), self._vision_model))
        cfg_url = str(
            self.cfg.get("vision_url")
            or os.environ.get("AWDIVE_VISION_URL")
            or os.environ.get("AITHERDIVE_VISION_URL")
            or os.environ.get("AWVISION_URL")
            or ""
        ).strip()
        cfg_model = str(
            self.cfg.get("vision_model")
            or os.environ.get("AWDIVE_VISION_MODEL")
            or os.environ.get("AITHERDIVE_VISION_MODEL")
            or os.environ.get("AWVISION_MODEL")
            or "aither-vision"
        ).strip()
        if cfg_url:
            pair = (_normalize_completions_url(cfg_url), cfg_model or "aither-vision")
            if pair not in candidates:
                candidates.append(pair)
        extra_eps = list(self.cfg.get("vision_endpoints") or [])
        env_eps = os.environ.get("AWDIVE_VISION_ENDPOINTS") or os.environ.get("AITHERDIVE_VISION_ENDPOINTS", "")
        if env_eps:
            extra_eps.extend(p.strip() for p in env_eps.split(",") if p.strip())
        for ep in extra_eps:
            if isinstance(ep, str) and ep.strip():
                pair = (_normalize_completions_url(ep), cfg_model or "aither-vision")
                if pair not in candidates:
                    candidates.append(pair)
        for cu, cm in VISION_CANDIDATES:
            if (cu, cm) not in candidates:
                candidates.append((cu, cm))
        return self._rank_candidates(
            candidates,
            has_explicit_override=bool(cfg_url),
            include_cooled=include_cooled,
        )

    def _resolve_fallback_candidates(self) -> List[Tuple[str, str]]:
        fallback_cands: List[Tuple[str, str]] = []
        fb_url = str(
            self.cfg.get("fallback_url")
            or os.environ.get("AWDIVE_FALLBACK_URL")
            or os.environ.get("AITHERDIVE_FALLBACK_URL")
            or ""
        ).strip()
        fb_model = str(
            self.cfg.get("fallback_model")
            or os.environ.get("AWDIVE_FALLBACK_MODEL")
            or os.environ.get("AITHERDIVE_FALLBACK_MODEL")
            or "inkling-2-mini"
        ).strip()
        if fb_url:
            fallback_cands.append((_normalize_completions_url(fb_url), fb_model))
        elif self._vision_url:
            fallback_cands.append((_normalize_completions_url(self._vision_url), fb_model))
        for fu, fm in STRUCTURED_FALLBACK_CANDIDATES:
            if (fu, fm) not in fallback_cands:
                fallback_cands.append((fu, fm))
        return fallback_cands

    def _resolve_grounder(self) -> Tuple[str, str]:
        """Resolve optional fast local grounder endpoint (2-Tier Planner + Grounder)."""
        return probe_grounder_backend(self.cfg)

    def _resolve_grounder_candidates(self, *, include_cooled: bool = False) -> List[Tuple[str, str]]:
        """Return EMA-ranked grounder `(url, model)` lanes, prioritizing healthy local AitherBits 4B / :10000."""
        raw_url = str(
            self.cfg.get("grounder_url")
            or os.environ.get("AWDIVE_GROUNDER_URL")
            or ""
        ).strip()
        auto_mode = raw_url.lower() == "auto" or bool(self.cfg.get("auto_discover_grounder"))
        g_url, g_model = self._resolve_grounder()
        candidates: List[Tuple[str, str]] = []
        if g_url:
            candidates.append((_normalize_completions_url(g_url), g_model))
        elif getattr(self, "_grounder_url", ""):
            candidates.append((_normalize_completions_url(self._grounder_url), self._grounder_model or "aither-grounder"))

        extra_eps = list(self.cfg.get("grounder_endpoints") or [])
        env_eps = os.environ.get("AWDIVE_GROUNDER_ENDPOINTS", "")
        if env_eps:
            extra_eps.extend(p.strip() for p in env_eps.split(",") if p.strip())
        extra_model = str(
            self.cfg.get("grounder_model")
            or os.environ.get("AWDIVE_GROUNDER_MODEL")
            or "aitherbits-4b"
        ).strip() or "aitherbits-4b"
        for ep in extra_eps:
            if isinstance(ep, str) and ep.strip():
                pair = (_normalize_completions_url(ep), extra_model)
                if pair not in candidates:
                    candidates.append(pair)

        if auto_mode:
            for cu, cm in GROUNDER_CANDIDATES:
                if (cu, cm) not in candidates:
                    candidates.append((cu, cm))

        if not candidates:
            return []
        return self._rank_candidates(
            candidates,
            has_explicit_override=bool(raw_url and not auto_mode),
            include_cooled=include_cooled,
        )

    def _should_refine_click(self, act: Dict[str, Any]) -> bool:
        """Return True when a click action should be refined via the fast local grounder."""
        if not self._resolve_grounder_candidates():
            return False
        label = str(act.get("label") or act.get("target") or "").strip()
        if not label:
            return False
        if bool(act.get("refine_grounding")) or bool(self.cfg.get("refine_grounding")):
            return True
        if bool(act.get("high_confidence")):
            return False
        if "confidence" in act and act.get("confidence") is not None:
            try:
                if float(act["confidence"]) >= 0.85:
                    return False
                return True
            except (TypeError, ValueError):
                return True
        # No high-confidence marker provided (or missing coords) -> refine via configured grounder
        return True

    def _refine_click_with_grounder(
        self,
        act: Dict[str, Any],
        frame: ScreenFrame,
    ) -> Optional[Tuple[float, float]]:
        """Call the configured fast local grounder to refine click `(x, y)` in 0..1000 coords.

        Passes 32-aligned `dirty_crops[0]` alongside the overview frame when `0.5 <= dirty_pct < 25.0`
        in `fastest` tier, tracks per-lane EMA latency & 90s demotions, and fails soft to None.
        """
        candidates = self._resolve_grounder_candidates()
        if not candidates:
            return None
        label = str(act.get("label") or act.get("target") or "").strip()
        if not label:
            return None

        hint_bits = [f'Locate exact clickable center of UI element: "{label}".']
        if act.get("x") is not None and act.get("y") is not None:
            try:
                hint_bits.append(f"Coarse planner hint: ({int(round(float(act['x'])))},{int(round(float(act['y'])))}).")
            except (TypeError, ValueError):
                pass
        hint_bits.append('Return ONLY JSON: {"x": 0..1000, "y": 0..1000}.')

        speed_tier = str(self.cfg.get("speed_tier") or "fastest").strip().lower()
        img_b64, _, _ = _prepare_vlm_image_b64(frame, speed_tier="fastest")
        base_content: List[Dict[str, Any]] = [
            {"type": "text", "text": " ".join(hint_bits)},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}},
        ]
        multi_content: Optional[List[Dict[str, Any]]] = None
        if speed_tier == "fastest":
            dirty_crop = _select_dirty_crop(frame, cfg=self.cfg, speed_tier="fastest")
            if dirty_crop is not None:
                crop_b64 = str(dirty_crop.get("b64_jpeg") or "").strip()
                if crop_b64:
                    cx = dirty_crop.get("x", 0)
                    cy = dirty_crop.get("y", 0)
                    cw = dirty_crop.get("w", 0)
                    ch = dirty_crop.get("h", 0)
                    multi_content = list(base_content) + [
                        {
                            "type": "text",
                            "text": f"High-res zoom of changed region ({cx},{cy},{cw},{ch}) in 0..1000 screen coords:",
                        },
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{crop_b64}"}},
                    ]

        timeout_s = max(0.3, min(10.0, float(self.cfg.get("grounder_timeout_s") or 2.5)))
        use_prefix_cache = self._use_prefix_cache()

        for g_url, g_model in candidates:
            use_multi = multi_content is not None and g_url not in self._single_image_urls
            attempts = [multi_content, base_content] if use_multi else [base_content]
            for attempt_idx, user_content in enumerate(attempts):
                payload: Dict[str, Any] = {
                    "model": g_model,
                    "temperature": 0.0,
                    "max_tokens": 48,
                    "messages": [
                        {
                            "role": "system",
                            "content": 'Precise UI grounder. Coords are 0..1000. Reply ONLY with JSON {"x":0..1000,"y":0..1000}.',
                        },
                        {
                            "role": "user",
                            "content": user_content,
                        },
                    ],
                }
                if use_prefix_cache:
                    payload["cache_prompt"] = True
                req = urllib.request.Request(
                    g_url,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                ctx = _ssl_noverify() if g_url.startswith("https://") else None
                t0 = time.monotonic()
                try:
                    with urllib.request.urlopen(req, timeout=timeout_s, context=ctx) as resp:
                        data = json.loads(resp.read().decode("utf-8", errors="replace"))
                    lat_ms = round((time.monotonic() - t0) * 1000.0, 1)
                    content, comp_tok = _extract_completion_text(data)
                    if not content.strip() or comp_tok == 0:
                        if use_multi and attempt_idx == 0:
                            self._single_image_urls.add(g_url)
                            continue
                        self._demote_lane(g_url, g_model, cooldown_s=LANE_COOLDOWN_S)
                        break
                    obj = _extract_json_obj(content)
                    pt = _parse_grounder_point(obj)
                    if pt is not None:
                        self._record_lane_success(g_url, g_model, lat_ms)
                        with self._lock:
                            self._grounder_url, self._grounder_model = g_url, g_model
                        return pt
                    break
                except urllib.error.HTTPError as exc:
                    if use_multi and attempt_idx == 0 and exc.code < 500:
                        self._single_image_urls.add(g_url)
                        continue
                    if exc.code >= 500:
                        self._demote_lane(g_url, g_model, cooldown_s=LANE_COOLDOWN_S)
                    break
                except Exception:
                    self._demote_lane(g_url, g_model, cooldown_s=LANE_COOLDOWN_S)
                    break
        return None

    def _collect_frame_dom_elements(self, frame: ScreenFrame) -> List[Dict[str, Any]]:
        """Collect interactive browser DOM elements via CDP when the active window is a browser/Electron app."""
        existing = getattr(frame, "dom_elements", None)
        if isinstance(existing, list) and existing:
            return existing
        if self.cfg.get("enable_dom_bridge", True) is False:
            return []
        aw = getattr(frame, "active_window", None)
        if not dom_bridge.is_browser_window(aw):
            return []
        try:
            cdp_url = self.cfg.get("cdp_url")
            return dom_bridge.collect_dom_elements(
                aw,
                int(getattr(frame, "logical_w", 0) or 0),
                int(getattr(frame, "logical_h", 0) or 0),
                monitor_x=int(getattr(frame, "monitor_x", 0) or 0),
                monitor_y=int(getattr(frame, "monitor_y", 0) or 0),
                cdp_url=str(cdp_url) if cdp_url else None,
            )
        except Exception:
            return []

    def _call_vision_model(
        self,
        frame: ScreenFrame,
        user_goal: str,
        steer_notes: List[str],
        *,
        run_id: Optional[int] = None,
        stop_ev: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        def _is_stale() -> bool:
            if stop_ev is not None and stop_ev.is_set():
                return True
            if run_id is not None:
                with self._lock:
                    if run_id != self._run_id:
                        return True
            return False

        speed_tier = str(self.cfg.get("speed_tier") or "fastest").strip().lower()
        max_steps = int(self.cfg.get("max_steps") or 18)
        use_prefix_cache = self._use_prefix_cache()
        sys_prompt = self._get_session_system_prompt()
        dom_elements = self._collect_frame_dom_elements(frame)
        ctx_lines = build_planner_context(
            frame,
            user_goal,
            step=self._step + 1,
            max_steps=max_steps,
            history=self._history,
            steer_notes=steer_notes,
            speed_tier=speed_tier,
            dom_elements=dom_elements,
        )
        user_text = "\n".join(ctx_lines)
        img_b64, _, _ = _prepare_vlm_image_b64(frame, speed_tier=speed_tier)
        dirty_crop = _select_dirty_crop(frame, cfg=self.cfg, speed_tier=speed_tier)

        base_user_content: List[Dict[str, Any]] = [
            {"type": "text", "text": user_text},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}},
        ]
        multi_user_content: Optional[List[Dict[str, Any]]] = None
        if dirty_crop is not None:
            crop_b64 = str(dirty_crop.get("b64_jpeg") or "").strip()
            if crop_b64:
                cx = dirty_crop.get("x", 0)
                cy = dirty_crop.get("y", 0)
                cw = dirty_crop.get("w", 0)
                ch = dirty_crop.get("h", 0)
                multi_user_content = list(base_user_content) + [
                    {
                        "type": "text",
                        "text": f"High-res zoom of changed region ({cx},{cy},{cw},{ch}) in 0..1000 screen coords:",
                    },
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{crop_b64}"}},
                ]

        candidates = self._resolve_vision_candidates(include_cooled=False)

        errs: List[str] = []
        parsed: Optional[Dict[str, Any]] = None
        raw_fallback_text = ""

        if time.monotonic() >= self._vlm_cooldown_until and candidates:
            for url, model in candidates:
                if _is_stale():
                    return {"thought": "", "actions": []}
                use_multi = multi_user_content is not None and url not in self._single_image_urls
                attempts = [multi_user_content, base_user_content] if use_multi else [base_user_content]
                for attempt_idx, user_content in enumerate(attempts):
                    if _is_stale():
                        return {"thought": "", "actions": []}
                    payload: Dict[str, Any] = {
                        "model": model,
                        "temperature": 0.1,
                        "max_tokens": 320 if speed_tier == "fastest" else 560,
                        "messages": self._build_session_messages(sys_prompt, user_content),
                    }
                    if use_prefix_cache:
                        payload["cache_prompt"] = True
                    t0 = time.monotonic()
                    req = urllib.request.Request(
                        url,
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    ctx = _ssl_noverify() if url.startswith("https://") else None
                    t_lim = 2.5 if _is_local_priority_lane(url, model) else 7.5
                    try:
                        with urllib.request.urlopen(req, timeout=t_lim, context=ctx) as resp:
                            data = json.loads(resp.read().decode("utf-8", errors="replace"))
                        if _is_stale():
                            return {"thought": "", "actions": []}
                        lat_ms = round((time.monotonic() - t0) * 1000.0, 1)
                        content, comp_tok = _extract_completion_text(data)
                        if not content.strip() or comp_tok == 0:
                            if use_multi and attempt_idx == 0:
                                self._single_image_urls.add(url)
                                continue
                            self._demote_lane(url, model, cooldown_s=LANE_COOLDOWN_S)
                            errs.append(f"{model}: empty completion (tokens={comp_tok})")
                            break
                        obj = _extract_json_obj(content)
                        if obj is not None:
                            parsed = obj
                            self._record_lane_success(url, model, lat_ms)
                            self._record_session_turn(
                                user_text,
                                json.dumps(obj, separators=(",", ":")),
                                run_id=run_id,
                                stop_ev=stop_ev,
                            )
                            with self._lock:
                                if not _is_stale():
                                    self._vision_url, self._vision_model = url, model
                                    self._last_latency_ms = lat_ms
                                    self._vlm_cooldown_until = 0.0
                            break
                        if not raw_fallback_text:
                            raw_fallback_text = content.strip()
                        errs.append(f"{model}: non-JSON response")
                        break
                    except urllib.error.HTTPError as exc:
                        if use_multi and attempt_idx == 0 and exc.code < 500:
                            self._single_image_urls.add(url)
                            continue
                        if exc.code >= 500:
                            self._demote_lane(url, model, cooldown_s=LANE_COOLDOWN_S)
                        errs.append(f"{model}: {exc}")
                        break
                    except Exception as exc:
                        self._demote_lane(url, model, cooldown_s=LANE_COOLDOWN_S)
                        errs.append(f"{model}: {exc}")
                        break
                if parsed is not None:
                    break
            if parsed is None and not _is_stale():
                self._vlm_cooldown_until = time.monotonic() + LANE_COOLDOWN_S

        # Hybrid Structured AT-SPI + DOM + Dark-Mode OCR + Window-Geometry Fallback if VLM lane is busy/unavailable
        if parsed is None:
            if _is_stale():
                return {"thought": "", "actions": []}
            ocr_items = _extract_ocr_boxes(frame, max_items=45)
            ocr_ctx_lines = build_planner_context(
                frame,
                user_goal,
                step=self._step + 1,
                max_steps=max_steps,
                history=self._history,
                steer_notes=steer_notes,
                speed_tier=speed_tier,
                ocr_items=ocr_items,
                dom_elements=dom_elements,
            )
            ocr_user_text = "\n".join(ocr_ctx_lines)
            text_payload: Dict[str, Any] = {
                "temperature": 0.1,
                "max_tokens": 300 if speed_tier == "fastest" else 420,
                "messages": self._build_session_messages(sys_prompt, ocr_user_text),
            }
            if use_prefix_cache:
                text_payload["cache_prompt"] = True
            for url, model in self._resolve_fallback_candidates():
                if _is_stale():
                    return {"thought": "", "actions": []}
                text_payload["model"] = model
                t0 = time.monotonic()
                req = urllib.request.Request(
                    url,
                    data=json.dumps(text_payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                ctx = _ssl_noverify() if url.startswith("https://") else None
                try:
                    with urllib.request.urlopen(req, timeout=28.0, context=ctx) as resp:
                        data = json.loads(resp.read().decode("utf-8", errors="replace"))
                    if _is_stale():
                        return {"thought": "", "actions": []}
                    lat_ms = round((time.monotonic() - t0) * 1000.0, 1)
                    content, comp_tok = _extract_completion_text(data)
                    if not content.strip() or comp_tok == 0:
                        errs.append(f"{model}+ocr: empty completion (tokens={comp_tok})")
                        continue
                    obj = _extract_json_obj(content)
                    if obj is not None:
                        parsed = obj
                        self._record_lane_success(url, f"{model}+ocr", lat_ms)
                        self._record_session_turn(
                            ocr_user_text,
                            json.dumps(obj, separators=(",", ":")),
                            run_id=run_id,
                            stop_ev=stop_ev,
                        )
                        with self._lock:
                            if not _is_stale():
                                self._vision_url, self._vision_model = url, f"{model}+ocr"
                                self._last_latency_ms = lat_ms
                        break
                    if not raw_fallback_text:
                        raw_fallback_text = content.strip()
                    errs.append(f"{model}+ocr: non-JSON response")
                except Exception as exc:
                    errs.append(f"{model}+ocr: {exc}")
                    continue

        if parsed is not None:
            return parsed
        if _is_stale():
            return {"thought": "", "actions": []}
        if raw_fallback_text:
            return {
                "thought": raw_fallback_text[:140],
                "actions": [{"type": "done", "summary": raw_fallback_text[:180]}],
            }
        raise RuntimeError("Vision failed: " + " | ".join(errs[:3]))

    def benchmark_grounding(
        self,
        *,
        frame: Optional[ScreenFrame] = None,
        goal: str = "Circle one prominent UI element on my screen and name it.",
        lanes: Optional[Sequence[Tuple[str, str, str]]] = None,
        timeout_s: float = 8.0,
    ) -> Dict[str, Any]:
        """Measure end-to-end grounding latency and JSON validity across available live VLM and OCR lanes.

        Does not execute desktop input actions or mutate running task state.
        `lanes` optionally overrides auto-discovered lanes as a sequence of `(kind, url, model)` where
        `kind` is `"vlm"` or `"structured_ocr"`.
        """
        speed_tier = str(self.cfg.get("speed_tier") or "fastest").strip().lower()
        target_w, target_h = tier_target_dims(speed_tier)

        if frame is None:
            try:
                frame = self.stream.capture_once()
            except Exception:
                frame = None
        if frame is None:
            # Synthesize a deterministic 32-aligned test frame so benchmark works in headless/CI environments
            from PIL import Image as _Image

            im = _Image.new("RGB", (target_w, target_h), (24, 28, 36))
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=72)
            raw = buf.getvalue()
            frame = ScreenFrame(
                ts=time.time(),
                jpeg_bytes=raw,
                b64_jpeg=base64.b64encode(raw).decode("ascii"),
                width=target_w,
                height=target_h,
                logical_w=1920,
                logical_h=1200,
                monitor_x=0,
                monitor_y=0,
                monitor_name="synthetic",
                active_window={"class": "demo", "title": "Benchmark Window", "workspace": "1"},
            )
            setattr(
                frame,
                "atspi_elements",
                [{"role": "push-button", "name": "Continue", "x": 440, "y": 480, "w": 120, "h": 48}],
            )

        t_prep0 = time.monotonic()
        img_b64, img_w, img_h = _prepare_vlm_image_b64(frame, speed_tier=speed_tier)
        prep_ms = round((time.monotonic() - t_prep0) * 1000.0, 2)

        atspi_items = format_atspi_elements(getattr(frame, "atspi_elements", None))
        dom_elements = self._collect_frame_dom_elements(frame)
        dom_items = format_dom_elements(dom_elements)
        t_ocr0 = time.monotonic()
        ocr_items = _extract_ocr_boxes(frame, max_items=45)
        ocr_ms = round((time.monotonic() - t_ocr0) * 1000.0, 2)

        sys_prompt = self._build_system_prompt(mode_override="guide")
        vlm_ctx = build_planner_context(
            frame,
            goal,
            step=1,
            max_steps=1,
            speed_tier=speed_tier,
            dom_elements=dom_elements,
        )
        ocr_ctx = build_planner_context(
            frame,
            goal,
            step=1,
            max_steps=1,
            speed_tier=speed_tier,
            ocr_items=ocr_items,
            dom_elements=dom_elements,
        )

        test_lanes: List[Tuple[str, str, str]] = []
        if lanes is not None:
            test_lanes = [(str(k), _normalize_completions_url(u), str(m)) for k, u, m in lanes]
        else:
            for u, m in self._resolve_vision_candidates():
                entry = ("vlm", u, m)
                if entry not in test_lanes:
                    test_lanes.append(entry)
            for u, m in self._resolve_fallback_candidates():
                entry = ("structured_ocr", u, m)
                if entry not in test_lanes:
                    test_lanes.append(entry)

        results: List[Dict[str, Any]] = []
        best_lane: Optional[str] = None
        best_ms: Optional[float] = None

        for kind, url, model in test_lanes:
            if kind == "vlm":
                payload: Dict[str, Any] = {
                    "model": model,
                    "temperature": 0.1,
                    "max_tokens": 220,
                    "messages": [
                        {"role": "system", "content": sys_prompt},
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "\n".join(vlm_ctx)},
                                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}},
                            ],
                        },
                    ],
                }
            else:
                payload = {
                    "model": model,
                    "temperature": 0.1,
                    "max_tokens": 220,
                    "messages": [
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": "\n".join(ocr_ctx)},
                    ],
                }

            rec: Dict[str, Any] = {
                "kind": kind,
                "url": url,
                "model": model,
                "ok": False,
                "json_valid": False,
                "has_actions": False,
                "completion_tokens": 0,
                "latency_ms": 0.0,
                "action_types": [],
                "error": "",
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            ctx = _ssl_noverify() if url.startswith("https://") else None
            t0 = time.monotonic()
            try:
                with urllib.request.urlopen(req, timeout=float(timeout_s), context=ctx) as resp:
                    body = json.loads(resp.read().decode("utf-8", errors="replace"))
                rec["latency_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
                content, comp_tok = _extract_completion_text(body)
                rec["completion_tokens"] = int(comp_tok or 0)
                obj = _extract_json_obj(content)
                if obj is not None:
                    acts = obj.get("actions") if isinstance(obj.get("actions"), list) else []
                    rec["json_valid"] = True
                    rec["has_actions"] = bool(acts)
                    rec["action_types"] = [
                        str(_normalize_action(a).get("type") or "") for a in acts if isinstance(a, dict)
                    ]
                    rec["ok"] = True
                    if best_ms is None or rec["latency_ms"] < best_ms:
                        best_ms = rec["latency_ms"]
                        best_lane = f"{kind}:{model}@{url}"
                else:
                    rec["error"] = (
                        f"empty completion (tokens={comp_tok})"
                        if not content.strip()
                        else f"invalid JSON: {content[:80]}"
                    )
            except urllib.error.HTTPError as exc:
                rec["latency_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", errors="ignore")[:160]
                except Exception:
                    pass
                rec["error"] = f"HTTP {exc.code}: {err_body or exc.reason}"
            except Exception as exc:
                rec["latency_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
                rec["error"] = str(exc)
            results.append(rec)

        return {
            "ok": any(r["json_valid"] for r in results),
            "speed_tier": speed_tier,
            "image_dims": [img_w, img_h],
            "aligned_32": (img_w % VL_PATCH_ALIGN == 0 and img_h % VL_PATCH_ALIGN == 0),
            "prep_ms": prep_ms,
            "atspi_count": len(atspi_items),
            "dom_count": len(dom_items),
            "ocr_ms": ocr_ms,
            "ocr_count": len(ocr_items),
            "best_lane": best_lane,
            "best_latency_ms": best_ms,
            "lanes": results,
        }

    def _wait_high_risk_confirm(self, action: Dict[str, Any], reason: str) -> bool:
        pause_s = max(2.0, float(self.cfg.get("safety_pause_s") or 4.0))
        pc = PendingConfirmation(action=action, reason=reason, deadline=time.monotonic() + pause_s)
        with self._lock:
            self._pending_confirm = pc
            self._phase = "awaiting_confirm"
            self._status_text = f"Paused · {reason[:64]}"
        self._emit_state()
        if self.on_confirm:
            self.on_confirm({"reason": reason, "action": action, "pause_s": pause_s})
        if self.on_speak and self.cfg.get("voice_feedback", True):
            self.on_speak(f"Paused for confirmation. {reason[:90]}")

        # Wait up to 30s for explicit user Approve/Cancel (never auto-executes high-risk!)
        pc.event.wait(timeout=30.0)
        with self._lock:
            self._pending_confirm = None
        if self.on_confirm:
            self.on_confirm(None)
        return bool(pc.approved)

    def _exec_action(
        self,
        act: Dict[str, Any],
        frame: ScreenFrame,
        *,
        run_id: Optional[int] = None,
        stop_ev: Optional[threading.Event] = None,
    ) -> Tuple[str, bool]:
        """Execute a single action. Returns (summary_str, should_finish)."""
        ev = stop_ev or self._stop_ev
        if ev.is_set() or (run_id is not None and not self._is_run_current(run_id, ev)):
            return ("stale", True)
        act = _normalize_action(act)
        kind = str(act.get("type") or "").strip().lower()
        speed = str(self.cfg.get("cursor_speed") or "fast")
        thresh = int(self.cfg.get("takeover_threshold_px") or 22)

        # In Guide mode, silently block mutating actions
        if self._mode == "guide" and kind not in ("annotate", "clear_annotations", "wait", "done"):
            return (f"guide-skipped {kind}", False)

        # Check physical mouse takeover before acting
        if kind in ("click", "move", "drag", "scroll") and self.input.check_physical_takeover(thresh):
            if run_id is None or self._is_run_current(run_id, ev):
                self.stop(reason="Paused — You moved the mouse (Takeover)", paused_takeover=True)
            return ("takeover", True)

        # Safety guardrail for high-risk actions
        if self.cfg.get("require_confirm_high_risk", True):
            risk_reason = is_high_risk_action(act)
            if risk_reason:
                ok = self._wait_high_risk_confirm(act, risk_reason)
                if not ok or ev.is_set() or (run_id is not None and not self._is_run_current(run_id, ev)):
                    if run_id is None or self._is_run_current(run_id, ev):
                        self.stop(reason="Cancelled high-impact action")
                    return (f"cancelled: {risk_reason}", True)
                with self._lock:
                    if run_id is not None and run_id != self._run_id:
                        return ("stale", True)
                    self._phase = "acting"
                    self._status_text = f"Approved · Executing {kind}"
                self._emit_state()

        if kind == "annotate":
            shapes = act.get("shapes") if isinstance(act.get("shapes"), list) else []
            norm_shapes = []
            for sh in shapes:
                if not isinstance(sh, dict):
                    continue
                item = dict(sh)
                if "x" in sh and "y" in sh:
                    lx, ly = self.input.norm_to_logical(float(sh["x"]), float(sh["y"]))
                    item["lx"], item["ly"] = lx, ly
                if "x2" in sh and "y2" in sh:
                    lx2, ly2 = self.input.norm_to_logical(float(sh["x2"]), float(sh["y2"]))
                    item["lx2"], item["ly2"] = lx2, ly2
                if "w" in sh and "h" in sh:
                    item["lw"] = max(12, int(round(float(sh["w"]) * frame.logical_w / 1000.0)))
                    item["lh"] = max(12, int(round(float(sh["h"]) * frame.logical_h / 1000.0)))
                norm_shapes.append(item)
            if self.on_annotations:
                self.on_annotations(norm_shapes)
            return (f"annotate({len(norm_shapes)} shapes)", False)

        if kind == "clear_annotations":
            if self.on_annotations:
                self.on_annotations([])
            return ("clear_annotations", False)

        if kind == "click":
            raw_x = act.get("x")
            raw_y = act.get("y")
            nx = float(500 if raw_x is None else raw_x)
            ny = float(500 if raw_y is None else raw_y)
            refined_tag = ""
            if self._should_refine_click(act):
                refined = self._refine_click_with_grounder(act, frame)
                if refined is not None:
                    nx, ny = refined
                    refined_tag = " [grounded]"
            lx, ly = self.input.norm_to_logical(nx, ny)
            btn = str(act.get("button") or "left").lower()
            clicks = int(act.get("clicks") or 1)
            label = str(act.get("label") or "")
            if self.on_ripple:
                self.on_ripple(lx, ly, label)
            ok = self.input.click(lx, ly, button=btn, clicks=clicks, speed=speed, takeover_threshold_px=thresh)
            if not ok:
                self.stop(reason="Paused — You moved the mouse (Takeover)", paused_takeover=True)
                return ("takeover", True)
            return (f"click({btn}x{clicks} @{lx},{ly} {label}{refined_tag})", False)

        if kind == "move":
            lx, ly = self.input.norm_to_logical(float(act.get("x", 500)), float(act.get("y", 500)))
            ok, _ = self.input.move_smooth(lx, ly, speed=speed, takeover_threshold_px=thresh)
            if not ok:
                self.stop(reason="Paused — You moved the mouse (Takeover)", paused_takeover=True)
                return ("takeover", True)
            return (f"move(@{lx},{ly})", False)

        if kind == "drag":
            x1, y1 = self.input.norm_to_logical(float(act.get("x1", 500)), float(act.get("y1", 500)))
            x2, y2 = self.input.norm_to_logical(float(act.get("x2", 500)), float(act.get("y2", 500)))
            ok = self.input.drag(x1, y1, x2, y2, speed="smooth", takeover_threshold_px=thresh)
            if not ok:
                self.stop(reason="Paused — You moved the mouse (Takeover)", paused_takeover=True)
                return ("takeover", True)
            return (f"drag({x1},{y1}->{x2},{y2})", False)

        if kind == "scroll":
            lx, ly = self.input.norm_to_logical(float(act.get("x", 500)), float(act.get("y", 500)))
            dy = float(act.get("dy", 3))
            dx = float(act.get("dx", 0))
            ok = self.input.scroll(lx, ly, dy=dy, dx=dx, speed=speed)
            if not ok:
                self.stop(reason="Paused — You moved the mouse (Takeover)", paused_takeover=True)
                return ("takeover", True)
            return (f"scroll(dy={dy},dx={dx})", False)

        if kind == "type":
            txt = str(act.get("text") or "")
            submit = bool(act.get("submit", False))
            self.input.type_text(txt, submit=submit)
            return (f"type({txt[:32]!r}, submit={submit})", False)

        if kind == "key":
            combo = str(act.get("keys") or act.get("key") or "")
            self.input.press_key_combo(combo)
            return (f"key({combo})", False)

        if kind == "open_app":
            cmd = str(act.get("command") or "").strip()
            if cmd:
                subprocess.Popen(
                    ["sh", "-c", cmd],
                    env=hypr_env(),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                time.sleep(0.35)
                return (f"open_app({cmd})", False)
            return ("open_app(empty)", False)

        if kind == "workspace":
            num = str(act.get("num") or "1")
            if num.isdigit():
                hyprctl("dispatch", "workspace", num)
                time.sleep(0.18)
                return (f"workspace({num})", False)
            return ("workspace(invalid)", False)

        if kind == "wait":
            ms = max(50, min(4000, int(act.get("ms") or 350)))
            ev.wait(ms / 1000.0)
            return (f"wait({ms}ms)", False)

        if kind == "done":
            summary = str(act.get("summary") or "Done")
            with self._lock:
                if ev.is_set() or (run_id is not None and run_id != self._run_id):
                    return ("stale", True)
                self._phase = "done"
                self._status_text = summary[:90]
            if self.on_speak and self.cfg.get("voice_feedback", True):
                self.on_speak(summary)
            self._emit_state()
            return (f"done: {summary}", True)

        return (f"unknown({kind})", False)

    def _should_skip_unchanged_frame(
        self,
        frame: ScreenFrame,
        *,
        step: int,
        steer_notes: Sequence[str],
        consecutive_skips: int = 0,
    ) -> bool:
        """Return True when `step > 0`, `dirty_pct < 0.5`, and no user steering arrived so we avoid redundant VLM calls."""
        if step <= 0 or steer_notes:
            return False
        try:
            max_skips = max(0, int(self.cfg.get("max_unchanged_skips", 2)))
        except (TypeError, ValueError):
            max_skips = 2
        if consecutive_skips >= max_skips:
            return False
        raw_pct = getattr(frame, "dirty_pct", None)
        if raw_pct is None:
            return False
        try:
            dirty_pct = float(raw_pct)
        except (TypeError, ValueError):
            return False
        return 0.0 <= dirty_pct < DIRTY_SKIP_THRESHOLD_PCT

    def _run_loop(
        self,
        run_id: Optional[int] = None,
        stop_ev: Optional[threading.Event] = None,
    ) -> None:
        if run_id is None:
            with self._lock:
                run_id = self._run_id
        if stop_ev is None:
            stop_ev = self._stop_ev
        max_steps = max(1, min(40, int(self.cfg.get("max_steps") or 18)))
        consecutive_unchanged_skips = 0
        try:
            self.input.connect()
            self.input.reset_takeover()
            while self._is_run_current(run_id, stop_ev) and self._step < max_steps:
                if self._mode == "drive" and self.input.check_physical_takeover(
                    int(self.cfg.get("takeover_threshold_px") or 22)
                ):
                    if self._is_run_current(run_id, stop_ev):
                        self.stop(reason="Paused — You moved the mouse (Takeover)", paused_takeover=True)
                    return

                with self._lock:
                    if stop_ev.is_set() or run_id != self._run_id:
                        return
                    self._phase = "seeing"
                    steer = list(self._steering_queue)
                    self._steering_queue.clear()
                    self._partial_steer_pending = False
                    if steer:
                        self._goal = f"{self._goal} -> {steer[-1]}"
                    goal_snapshot = self._goal
                    self._status_text = f"Seeing · Step {self._step + 1}"
                self._emit_state()

                frame = self.stream.get_latest(max_age_s=0.45)
                if not self._is_run_current(run_id, stop_ev):
                    return
                if frame is None:
                    if self._is_run_current(run_id, stop_ev):
                        self.stop(reason="Screen capture unavailable")
                    return

                if self._should_skip_unchanged_frame(
                    frame,
                    step=self._step,
                    steer_notes=steer,
                    consecutive_skips=consecutive_unchanged_skips,
                ):
                    consecutive_unchanged_skips += 1
                    with self._lock:
                        if stop_ev.is_set() or run_id != self._run_id:
                            return
                        self._unchanged_skips += 1
                        dp = float(getattr(frame, "dirty_pct", 0.0) or 0.0)
                        self._status_text = f"Settling · screen unchanged ({dp:.1f}%)"
                    self._emit_state()
                    settle_s = float(
                        self.cfg.get("unchanged_settle_s")
                        or (0.18 if self.cfg.get("speed_tier") == "fastest" else 0.30)
                    )
                    stop_ev.wait(max(0.01, settle_s))
                    continue
                consecutive_unchanged_skips = 0

                plan = self._call_vision_model(frame, goal_snapshot, steer, run_id=run_id, stop_ev=stop_ev)
                if not self._is_run_current(run_id, stop_ev):
                    return

                thought = str(plan.get("thought") or "").strip()
                speak_txt = str(plan.get("speak") or "").strip()
                actions = plan.get("actions") if isinstance(plan.get("actions"), list) else []

                if speak_txt and self.on_speak and self.cfg.get("voice_feedback", True):
                    self.on_speak(speak_txt)

                with self._lock:
                    if stop_ev.is_set() or run_id != self._run_id:
                        return
                    self._phase = "acting"
                    self._status_text = (thought or f"Acting · {len(actions)} step(s)")[:82]
                self._emit_state()

                finished = False
                for act in actions:
                    if not self._is_run_current(run_id, stop_ev):
                        return
                    # Interrupt current batch immediately if user spoke/typed new redirection!
                    with self._lock:
                        if self._steering_queue:
                            break
                    if not isinstance(act, dict):
                        continue
                    summary, done = self._exec_action(act, frame, run_id=run_id, stop_ev=stop_ev)
                    if not self._is_run_current(run_id, stop_ev) and summary == "stale":
                        return
                    with self._lock:
                        if run_id == self._run_id:
                            self._history.append(summary)
                    if done:
                        finished = True
                        break
                    stop_ev.wait(0.06)

                with self._lock:
                    if run_id != self._run_id:
                        return
                    self._step += 1
                if finished:
                    return

                # Brief settle so screen stream captures resulting UI change
                stop_ev.wait(0.22 if self.cfg.get("speed_tier") == "fastest" else 0.45)

            if self._is_run_current(run_id, stop_ev):
                with self._lock:
                    if not stop_ev.is_set() and run_id == self._run_id:
                        self._phase = "done"
                        self._status_text = f"Reached step cap ({max_steps})"
                self._emit_state()
        except Exception as exc:
            if self._is_run_current(run_id, stop_ev):
                with self._lock:
                    if not stop_ev.is_set() and run_id == self._run_id:
                        self._phase = "error"
                        self._status_text = f"Error: {str(exc)[:75]}"
                self._emit_state()
        finally:
            with self._lock:
                is_current = (run_id == self._run_id)
            if is_current:
                self.stream.stop()
                if self.on_cursor:
                    self.on_cursor(0, 0, False)


def benchmark_grounding(
    cfg: Optional[Dict[str, Any]] = None,
    *,
    frame: Optional[ScreenFrame] = None,
    goal: str = "Circle one prominent UI element on my screen and name it.",
    lanes: Optional[Sequence[Tuple[str, str, str]]] = None,
    timeout_s: float = 8.0,
) -> Dict[str, Any]:
    """Standalone helper to benchmark grounding latency and JSON validity across live lanes."""
    eng = AwdiveEngine(cfg=cfg or load_config())
    return eng.benchmark_grounding(frame=frame, goal=goal, lanes=lanes, timeout_s=timeout_s)
