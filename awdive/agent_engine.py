"""Real-time multimodal Vision-Action Engine for awdive (sovereign OpenAI Skydive counterpart).

MIT License Attribution:
  StreamGuard deduplication/divergence guard, incremental LineActionParser, Six Clocks
  telemetry wiring, instant command fast-path, and 3-tier safety gate integration are
  adapted from ideas in walidboulanouar/freefall (MIT License: `stream_guard.py`,
  `commands.py`, `clock.py`, `instant.py`, `safety/gate.py`), implemented cleanly on
  awdive's zero-dependency Python stack.

Supports:
  - Auto-discovery of fastest live vision endpoint across awnix / AitherOS / AitherMesh
  - Continuous screen-stream vision loop with multi-action micro-batching & SSE line streaming
  - Drive Mode, Guide Mode (visual annotations only), and pointer-free AT-SPI Background Mode
  - 0-ms Instant Command Grammar fast-path & 3-tier Hard-Deny Safety Gate
  - Six Clocks per-action JSONL telemetry & replay
  - Mid-stream asynchronous user interruption & live steering
  - Physical-mouse takeover pause & double-Escape instant abort
"""
from __future__ import annotations

import base64
import http.client
import importlib
import io
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from . import dom_bridge
from . import model_router
from . import os_control
from . import telemetry
from .config import load_config
from .screen_stream import LiveScreenStream, ScreenFrame
from .wayland_input import WaylandVirtualInput, hypr_env, hyprctl


def _load_optional_module(name: str) -> Any:
    """Duck-typed optional sibling module loader (avoids merge/import races)."""
    pkg = __package__ or "awdive"
    try:
        return importlib.import_module(f".{name}", package=pkg)
    except Exception:
        try:
            return importlib.import_module(f"awdive.{name}")
        except Exception:
            return None


instant_grammar: Any = _load_optional_module("instant_grammar")
safety_gate: Any = _load_optional_module("safety_gate")
atspi_tree: Any = _load_optional_module("atspi_tree")
context_manager: Any = _load_optional_module("context_manager")


def _get_instant_grammar() -> Any:
    global instant_grammar
    if instant_grammar is None:
        instant_grammar = _load_optional_module("instant_grammar")
    return instant_grammar


def _get_safety_gate() -> Any:
    global safety_gate
    if safety_gate is None:
        safety_gate = _load_optional_module("safety_gate")
    return safety_gate


def _get_atspi_tree() -> Any:
    global atspi_tree
    if atspi_tree is None:
        atspi_tree = _load_optional_module("atspi_tree")
    return atspi_tree


def _get_context_manager_mod() -> Any:
    global context_manager
    if context_manager is None:
        context_manager = _load_optional_module("context_manager")
    return context_manager


_INLINE_HARD_DENY_RE = re.compile(
    r"(?:"
    r"\brm\s+-[a-z]*r[a-z]*f|\brm\s+-[a-z]*f[a-z]*r|"
    r"\bsudo\b|\bmkfs\b|\bdd\s+if=|:\(\)\s*\{|"
    r"\bchmod\s+-R\s+777\s+/|"
    r"\b(?:curl|wget)\b[^\r\n]*?\|\s*(?:env\s+|sudo\s+|xargs\s+)?(?:/[^\s]*/)?(?:ba|z|da|k)?sh\b|"
    r"\b(?:ba|z|da|k)?sh\b[^\r\n]*?(?:<\(|\$\()[^)]*?\b(?:curl|wget)\b|"
    r"\b(?:eval|source)\b[^\r\n]*?\$\([^)]*?\b(?:curl|wget)\b"
    r")",
    re.I,
)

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
    ("http://127.0.0.1:8150/v1/chat/completions", "aither-vision"),
    ("http://127.0.0.1:8080/v1/chat/completions", "default"),
]

_MUTATING_ACTION_TYPES = frozenset({
    "click",
    "drag",
    "type",
    "key",
    "scroll",
    "open_app",
    "workspace",
    "el_press",
    "el_type",
})

_CLIPBOARD_GOAL_RE = re.compile(r"\b(copy|copied|paste|clipboard|select|highlight|paragraph|text|cut)\b", re.I)

AWXR_BASE_URL = os.environ.get(
    "AWXR_URL",
    f"http://127.0.0.1:{os.environ.get('AWXR_PORT', '9455')}",
).rstrip("/")
AWXR_VOICE_CMD_URL = f"{AWXR_BASE_URL}/api/xr/voice/command"
AWXR_CONTEXT_URL = f"{AWXR_BASE_URL}/api/xr/context"


_TEST_WORKER_TIDS: set[int] = set()
_TEST_WORKER_TIDS_LOCK = threading.Lock()


def _is_test_runner_active() -> bool:
    """Return True when running inside pytest, unittest, or offline test harness."""
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("AWDIVE_TEST_OFFLINE") or os.environ.get("AITHER_TEST_OFFLINE"):
        return True
    with _TEST_WORKER_TIDS_LOCK:
        if threading.get_ident() in _TEST_WORKER_TIDS:
            return True
    if "unittest" in sys.modules:
        try:
            import unittest
            frame = sys._getframe(1)
            depth = 0
            while frame is not None and depth < 36:
                if isinstance(frame.f_locals.get("self"), unittest.TestCase):
                    return True
                mod_name = str(frame.f_globals.get("__name__") or "")
                if mod_name.startswith("tests.") or mod_name.startswith("test_"):
                    return True
                frame = frame.f_back
                depth += 1
        except Exception:
            pass
    return False


def _try_awxr_spatial_command(
    command: str,
    *,
    timeout: float = 0.35,
    url: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Fail-soft <5ms bridge into local `awxr` (:9455) instant spatial/a11y/Jutsu router.

    Uses `http.client` directly (isolated from LLM `urllib.request.urlopen` mocks) and
    returns the `awxr` JSON dict ONLY when `ok` and `matched` are explicitly True.
    """
    clean = str(command or "").strip()
    if not clean:
        return None
    endpoint = str(url or AWXR_VOICE_CMD_URL).strip()
    if not endpoint:
        return None
    # Guard against live-daemon side effects during unit tests unless explicitly opted-in via url/env
    if url is None and not os.environ.get("AWDIVE_TEST_LIVE_AWXR") and _is_test_runner_active():
        return None
    try:
        parsed = urllib.parse.urlsplit(endpoint)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        path = parsed.path or "/api/xr/voice/command"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        body = json.dumps(
            {
                "text": clean,
                "instant_only": True,
                "speak": False,
                "source": "awdive",
            }
        ).encode("utf-8")
        conn: http.client.HTTPConnection = (
            http.client.HTTPSConnection(host, port, timeout=float(timeout))
            if parsed.scheme == "https"
            else http.client.HTTPConnection(host, port, timeout=float(timeout))
        )
        try:
            conn.request(
                "POST",
                path,
                body=body,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
            resp = conn.getresponse()
            raw = resp.read()
        finally:
            conn.close()
        if resp.status < 200 or resp.status >= 300:
            return None
        data = json.loads(raw.decode("utf-8", errors="replace") or "{}")
        if isinstance(data, dict) and data.get("ok") is True and data.get("matched") is True:
            return data
    except Exception:
        pass
    return None


def _read_clipboard_text(max_chars: int = 180, *, sensitive_window: bool = False) -> str:
    """Read current Wayland text/plain clipboard safely with secret/privacy redaction."""
    cm_mod = _get_context_manager_mod()
    if cm_mod is not None and callable(getattr(cm_mod, "safe_read_clipboard", None)):
        try:
            info = cm_mod.safe_read_clipboard(sensitive_window=sensitive_window, max_chars=max_chars)
            if isinstance(info, dict):
                if info.get("redacted"):
                    return ""
                return str(info.get("preview") or "")[:max_chars]
        except Exception:
            pass
    try:
        r = subprocess.run(
            ["wl-paste", "--no-newline", "--type", "text/plain"],
            capture_output=True,
            timeout=0.35,
            env=hypr_env(),
        )
        if r.returncode != 0 or not r.stdout:
            return ""
        txt = r.stdout.decode("utf-8", errors="ignore").strip()
        txt = re.sub(r"\s+", " ", txt)
        return txt[:max_chars]
    except Exception:
        return ""

OMNI_VISION_MODELS: Tuple[str, ...] = (
    "aithercore-14b-omni",
    "aithercore-8b-omni",
    "aithercore-3b-omni",
    "aitherzeal-35b",
    "aitherzeal-35b-v2-128e",
    "aitherzeal-35b-5070",
)

AITHERBITS_GROUNDER_MODELS: Tuple[str, ...] = (
    "aitherbits-4b",
    "aitherbits-4b-v3-omni",
    "aither-bits-4b",
    "bonsai2-4b",
    "aithercore-3b-omni",
)

GROUNDER_PREFERRED_MODELS: Tuple[str, ...] = (
    "aitherbits-4b",
    "aitherbits-4b-v3-omni",
    "aither-bits-4b",
    "bonsai2-4b",
    "aithercore-3b-omni",
    "aithercore-8b-omni",
    "aithercore-14b-omni",
    "aither-grounder",
    "aitherzeal-35b",
    "aither-vision",
)

GROUNDER_CANDIDATES: List[Tuple[str, str]] = [
    ("http://127.0.0.1:10000/v1/chat/completions", "aitherbits-4b"),
    ("http://127.0.0.1:10000/v1/chat/completions", "aitherbits-4b-v3-omni"),
    ("http://127.0.0.1:10000/v1/chat/completions", "aither-bits-4b"),
    ("http://127.0.0.1:10000/v1/chat/completions", "bonsai2-4b"),
    ("http://127.0.0.1:10000/v1/chat/completions", "aithercore-14b-omni"),
    ("http://127.0.0.1:10000/v1/chat/completions", "aitherzeal-35b"),
    ("http://127.0.0.1:8150/v1/chat/completions", "aitherbits-4b"),
    ("http://127.0.0.1:8150/v1/chat/completions", "aitherzeal-35b"),
    ("https://127.0.0.1:8150/v1/chat/completions", "aitherbits-4b"),
    ("https://127.0.0.1:8150/v1/chat/completions", "aither-grounder"),
    ("http://127.0.0.1:8080/v1/chat/completions", "default"),
]

STRUCTURED_FALLBACK_CANDIDATES: List[Tuple[str, str]] = [
    ("http://127.0.0.1:10000/v1/chat/completions", "aithercore-14b-omni"),
    ("http://127.0.0.1:10000/v1/chat/completions", "default"),
    ("http://127.0.0.1:8150/v1/chat/completions", "aitherzeal-35b"),
    ("https://127.0.0.1:8150/v1/chat/completions", "inkling-2-mini"),
]

_ENDPOINT_HEALTH_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_ENDPOINT_HEALTH_TTL_S = 5.0
_MODEL_ROUTER_MOD: Any = False


def _load_model_router() -> Any:
    """Best-effort optional import of shared `awnix_model_router` (zero hard dependency)."""
    global _MODEL_ROUTER_MOD
    if _MODEL_ROUTER_MOD is not False:
        return _MODEL_ROUTER_MOD
    try:
        import importlib.util
        from pathlib import Path as _Path

        try:
            _MODEL_ROUTER_MOD = importlib.import_module("awnix_model_router")
            return _MODEL_ROUTER_MOD
        except Exception:
            pass
        home_bin = _Path.home() / ".local" / "bin" / "awnix_model_router.py"
        if home_bin.is_file():
            spec = importlib.util.spec_from_file_location("awnix_model_router", str(home_bin))
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                _MODEL_ROUTER_MOD = mod
                return mod
    except Exception:
        pass
    _MODEL_ROUTER_MOD = None
    return None


def _probe_endpoint_health(
    url_or_base: str,
    *,
    timeout_s: float = 0.5,
    force: bool = False,
) -> Dict[str, Any]:
    """Read `/health` for vision/mmproj/slot/VRAM metadata (cached 5s, fails soft to {})."""
    raw = str(url_or_base or "").strip().rstrip("/")
    if not raw:
        return {}
    for suffix in ("/v1/chat/completions", "/chat/completions", "/v1"):
        if raw.endswith(suffix):
            raw = raw[: -len(suffix)]
            break
    base = raw.rstrip("/")
    if not base:
        return {}
    now = time.monotonic()
    hit = _ENDPOINT_HEALTH_CACHE.get(base)
    if hit and not force and (now - hit[0]) < _ENDPOINT_HEALTH_TTL_S:
        return dict(hit[1])

    out: Dict[str, Any] = {}
    try:
        ctx = _ssl_noverify() if base.startswith("https://") else None
        with urllib.request.urlopen(f"{base}/health", timeout=timeout_s, context=ctx) as resp:
            doc = json.loads(resp.read(131072).decode("utf-8", errors="replace") or "{}")
        if isinstance(doc, dict) and (
            any(k in doc for k in ("engine", "gpu", "n_slots", "mmproj", "vision", "audio_ready", "model", "status"))
        ):
            gpu = doc.get("gpu") if isinstance(doc.get("gpu"), dict) else {}
            ef = ((doc.get("scheduler") or {}).get("engine_features") or {}) if isinstance(doc.get("scheduler"), dict) else {}
            out = {
                "model": str(doc.get("model") or "").strip(),
                "vision": bool(
                    doc.get("vision")
                    or doc.get("mmproj")
                    or doc.get("mmproj_ready")
                    or doc.get("mmproj_is_pixtral")
                    or ef.get("vision_ready")
                ),
                "has_vision_field": any(
                    k in doc for k in ("vision", "mmproj", "mmproj_ready", "mmproj_is_pixtral")
                ) or ("vision_ready" in ef),
                "audio_ready": bool(doc.get("audio_ready") or doc.get("audio") or ef.get("audio_ready")),
                "n_slots": int(doc.get("n_slots") or doc.get("vllm_slots_available") or 0),
                "active_slots": int(doc.get("active_slots") or doc.get("queue_depth") or 0),
                "vram_free_mb": float(gpu["vram_free_mb"]) if "vram_free_mb" in gpu else None,
                "vram_used_mb": float(gpu["vram_used_mb"]) if "vram_used_mb" in gpu else None,
                "vram_total_mb": float(gpu["vram_total_mb"]) if "vram_total_mb" in gpu else None,
            }
    except Exception:
        out = {}
    _ENDPOINT_HEALTH_CACHE[base] = (now, dict(out))
    return out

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
    """Return True for recovered local awzeal (:10000) or loopback Omni / AitherBits 4B / Bonsai2 4B lanes."""
    u = str(url or "").strip().lower()
    if "127.0.0.1:10000" in u or "localhost:10000" in u:
        return True
    if _is_loopback_url(u):
        ml = str(model or "").strip().lower()
        if ml in AITHERBITS_GROUNDER_MODELS or ml.startswith(("aitherbits", "aither-bits", "bonsai2", "aithercore")):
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
        raw_id = el.get("id")
        if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0:
            entry = f'#{raw_id} [{role}] "{name}"@({x},{y},{w},{h})'
        else:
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
    clipboard_note: Optional[str] = None,
    omnivision_notes: Optional[Sequence[str]] = None,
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

    if omnivision_notes:
        ov_clean = [str(x).strip()[:120] for x in omnivision_notes if str(x).strip()][:2]
        if ov_clean:
            lines.append("OmniVision: " + " | ".join(ov_clean))

    if clipboard_note:
        lines.append(f"Clipboard: {str(clipboard_note)[:220]}")

    if history:
        h_cap = 4 if fastest else 5
        recent = [str(h) for h in list(history)[-h_cap:]]
        if fastest:
            lines.append("Recent: " + " | ".join(recent))
        else:
            lines.append("Recent steps:\n" + "\n".join(f"- {h}" for h in recent))

    if steer_notes:
        cm_mod = _get_context_manager_mod()
        if cm_mod is not None and hasattr(cm_mod, "scrub_inline_secrets") and hasattr(cm_mod, "neutralise_untrusted"):
            clean_steer = [
                cm_mod.neutralise_untrusted(cm_mod.scrub_inline_secrets(str(s))[0])
                for s in steer_notes
            ]
        else:
            clean_steer = [str(s) for s in steer_notes]
        lines.append("REDIRECT NOW (prioritize immediately): " + " | ".join(clean_steer))

    return lines


def _normalize_completions_url(url: str) -> str:
    u = str(url or "").strip().rstrip("/")
    if not u:
        return ""
    if not u.endswith("/chat/completions"):
        u = u + ("/chat/completions" if u.endswith("/v1") else "/v1/chat/completions")
    return u


def _extract_usage_dict(data: Dict[str, Any]) -> Dict[str, int]:
    """Extract normalized `{prompt_tokens, completion_tokens, total_tokens}` from an OpenAI response."""
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    try:
        p = max(0, int(usage.get("prompt_tokens") or 0))
    except (TypeError, ValueError):
        p = 0
    try:
        c = max(0, int(usage.get("completion_tokens") or 0))
    except (TypeError, ValueError):
        c = 0
    try:
        t = max(0, int(usage.get("total_tokens") or (p + c)))
    except (TypeError, ValueError):
        t = p + c
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": t}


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
        mean_luma = sum(im.resize((32, 20)).tobytes()) / 640.0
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
            nx0 = int(round(x0 * 1000.0 / w))
            ny0 = int(round(y0 * 1000.0 / h))
            nx1 = int(round(x1 * 1000.0 / w))
            ny1 = int(round(y1 * 1000.0 / h))
            items.append(f'"{label}"@({cx},{cy} [{nx0}..{nx1},{ny0}..{ny1}])')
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
    def _normalize_base(raw_u: str) -> str:
        b = str(raw_u or "").strip().rstrip("/")
        if b.endswith("/v1/chat/completions"):
            return b[: -len("/v1/chat/completions")]
        if b.endswith("/chat/completions"):
            return b[: -len("/chat/completions")]
        if b.endswith("/v1"):
            return b[: -len("/v1")]
        return b

    def _probe_models_base(base_url: str, preferred: Tuple[str, ...], timeout_s: float = 2.0) -> Optional[Tuple[str, str]]:
        try:
            with urllib.request.urlopen(
                f"{base_url}/v1/models",
                timeout=timeout_s,
                context=ctx if base_url.startswith("https://") else None,
            ) as r:
                d = json.loads(r.read().decode("utf-8", "ignore"))
            models = d.get("data") or []
            chosen = _pick_available_model(models, preferred, preferred[0])
            if chosen:
                return (f"{base_url}/v1/chat/completions", chosen)
        except Exception:
            pass
        return None

    extra_eps = list(cfg.get("vision_endpoints") or [])
    env_eps = os.environ.get("AWDIVE_VISION_ENDPOINTS", "")
    if env_eps:
        extra_eps.extend(p.strip() for p in env_eps.split(",") if p.strip())

    ctx = _ssl_noverify()

    # 1. Build ordered candidate probe list: custom_url -> extra_eps -> env -> local defaults
    probe_bases: List[Tuple[str, Tuple[str, ...]]] = []
    seen_bases: set[str] = set()

    def _add_base(raw_base: str, preferred_ids: Tuple[str, ...]) -> None:
        nb = _normalize_base(raw_base)
        if nb and nb not in seen_bases:
            seen_bases.add(nb)
            probe_bases.append((nb, preferred_ids))

    default_vision_pref: Tuple[str, ...] = (*OMNI_VISION_MODELS, "aither-vision", *AITHERBITS_GROUNDER_MODELS)

    custom_fallback: Optional[Tuple[str, str]] = None
    if custom_url:
        u = custom_url.rstrip("/")
        if not u.endswith("/chat/completions"):
            u = u + ("/chat/completions" if u.endswith("/v1") else "/v1/chat/completions")
        custom_fallback = (u, custom_model or "aither-vision")
        pref_custom = (
            (custom_model, *default_vision_pref)
            if custom_model
            else default_vision_pref
        )
        _add_base(u, pref_custom)

    def _is_loopback_base(raw_base: str) -> bool:
        try:
            host = (urllib.parse.urlparse(raw_base).hostname or "").strip().lower()
            return host in ("127.0.0.1", "localhost", "::1")
        except Exception:
            return False

    local_extra_eps = [ep for ep in extra_eps if isinstance(ep, str) and ep.strip() and _is_loopback_base(ep)]
    remote_extra_eps = [ep for ep in extra_eps if isinstance(ep, str) and ep.strip() and not _is_loopback_base(ep)]

    for extra in local_extra_eps:
        _add_base(extra, default_vision_pref)
    for env_key in ("AITHER_AWZEAL_URL", "AITHER_ROUTER_URL", "AITHER_FUSION_URL"):
        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            _add_base(env_val, default_vision_pref)
    _add_base("http://127.0.0.1:10000", default_vision_pref)
    _add_base("http://127.0.0.1:8150", (*OMNI_VISION_MODELS, "aither-vision", *AITHERBITS_GROUNDER_MODELS))
    _add_base("https://127.0.0.1:8150", (*OMNI_VISION_MODELS, "aither-vision", *AITHERBITS_GROUNDER_MODELS))
    _add_base("http://127.0.0.1:8080", ("default", *OMNI_VISION_MODELS, *AITHERBITS_GROUNDER_MODELS))
    for extra in remote_extra_eps:
        _add_base(extra, default_vision_pref)

    for base, preferred_ids in probe_bases:
        t_out = 1.2 if _is_loopback_base(base) else 1.5
        hit = _probe_models_base(base, preferred_ids, timeout_s=t_out)
        if hit:
            return hit

    if custom_fallback is not None:
        return custom_fallback
    return VISION_CANDIDATES[0]


def probe_grounder_backend(cfg: Dict[str, Any]) -> Tuple[str, str]:
    """Resolve or auto-discover a local-first fast UI grounder (AitherBits 4B / AitherCore Omni / local awzeal :10000).

    Opt-in by default: returns `("", "")` when `grounder_url` is empty unless `auto_discover_grounder` is True.
    Set `grounder_url="auto"` (or `AWDIVE_GROUNDER_URL=auto`) to auto-discover live local grounder models.
    When an explicit `grounder_url` is pinned, verifies the configured `grounder_model` against `/v1/models`
    so stale model IDs never fail silently against a live endpoint.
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

    ctx = _ssl_noverify()
    preferred_ids: Tuple[str, ...] = (
        (custom_model, *GROUNDER_PREFERRED_MODELS) if custom_model else GROUNDER_PREFERRED_MODELS
    )

    def _norm_gbase(raw: str) -> str:
        b = str(raw or "").strip().rstrip("/")
        if b.endswith("/v1/chat/completions"):
            b = b[: -len("/v1/chat/completions")]
        elif b.endswith("/chat/completions"):
            b = b[: -len("/chat/completions")]
        elif b.endswith("/v1"):
            b = b[: -len("/v1")]
        return b

    if raw_url and not auto_flag:
        norm_chat = _normalize_completions_url(raw_url)
        gbase = _norm_gbase(raw_url)
        should_verify = (not custom_model) or bool(cfg.get("verify_grounder_models"))
        if gbase and should_verify:
            try:
                with urllib.request.urlopen(
                    f"{gbase}/v1/models",
                    timeout=0.8,
                    context=ctx if gbase.startswith("https://") else None,
                ) as r:
                    d = json.loads(r.read().decode("utf-8", "ignore"))
                models = d.get("data") if isinstance(d, dict) else None
                if isinstance(models, list) and models:
                    chosen = _pick_available_model(models, preferred_ids, custom_model or "aither-grounder")
                    if chosen:
                        return (norm_chat, chosen)
            except Exception:
                pass
        return (norm_chat, custom_model or "aither-grounder")

    probe_bases: List[str] = []
    extra_eps = list(cfg.get("grounder_endpoints") or [])
    env_eps = os.environ.get("AWDIVE_GROUNDER_ENDPOINTS", "")
    if env_eps:
        extra_eps.extend(p.strip() for p in env_eps.split(",") if p.strip())
    for extra in extra_eps:
        if isinstance(extra, str) and extra.strip():
            b = _norm_gbase(extra)
            if b and b not in probe_bases:
                probe_bases.append(b)
    for default_base in (
        "http://127.0.0.1:10000",
        "http://127.0.0.1:8150",
        "https://127.0.0.1:8150",
        "http://127.0.0.1:8080",
    ):
        if default_base not in probe_bases:
            probe_bases.append(default_base)

    for base in probe_bases:
        try:
            with urllib.request.urlopen(
                f"{base}/v1/models",
                timeout=1.2,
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
    "say",
    "done",
    "confirm",
    "os_control",
    "el_press",
    "el_type",
    "el_focus",
})

GUIDE_ALLOWED_ACTIONS = frozenset({"annotate", "clear_annotations", "wait", "say", "done"})
BACKGROUND_ALLOWED_ACTIONS = frozenset({
    "el_press",
    "el_type",
    "el_focus",
    "annotate",
    "clear_annotations",
    "wait",
    "say",
    "done",
})

STREAM_GUARD_MAX_PENDING = 256


class StreamDelta(str):
    """Streamed text delta carrying its character offset and retry attempt index."""

    offset: int
    attempt: int

    def __new__(cls, text: str, offset: int = 0, attempt: int = 0) -> "StreamDelta":
        obj = super().__new__(cls, str(text))
        obj.offset = int(offset)
        obj.attempt = int(attempt)
        return obj


class StreamGuard:
    """Guarantees every streamed command line is passed to the parser in order and once.

    Handles:
      - Exact chunk deduplication (same offset, same text -> dropped)
      - Out-of-order chunk buffering & contiguous draining once gaps fill
      - Retry attempt restarts (`attempt > current`): emits only suffix past `self.text`
      - Divergence halt: if a retried stream contradicts already-emitted text (or an
        overlapping chunk carries conflicting text), sets `self.diverged` and halts emission.
    Plain `str` deltas (without offset/attempt) pass through unchanged.
    """

    def __init__(self, *, max_pending: int = STREAM_GUARD_MAX_PENDING) -> None:
        self.text: str = ""
        self.attempt: int = 0
        self._got: str = ""
        self._pending: Dict[int, str] = {}
        self._max_pending: int = max(8, int(max_pending))
        self.repeats: int = 0
        self.reordered: int = 0
        self.restarts: int = 0
        self.diverged: Optional[str] = None

    @property
    def missing(self) -> int:
        """Number of out-of-order chunks still waiting for an earlier gap."""
        return len(self._pending)

    def feed(self, chunk: Any) -> str:
        """Feed a `StreamDelta` or plain `str` chunk; return only newly contiguous safe text."""
        if self.diverged is not None:
            return ""
        if not isinstance(chunk, StreamDelta):
            self._got += str(chunk)
            return self._emit()

        if chunk.attempt < self.attempt:
            self.repeats += 1
            return ""
        if chunk.attempt > self.attempt:
            self.attempt = chunk.attempt
            self.restarts += 1
            self._got = ""
            self._pending.clear()

        o = chunk.offset
        s = str(chunk)
        if o < 0:
            return self._stop("chunk with negative offset")
        if not s:
            return ""

        end = o + len(s)
        have = len(self._got)
        if end <= have:
            if self._got[o:end] != s:
                return self._stop("conflicting text for already-received offset")
            self.repeats += 1
            return ""
        if o > have:
            existing = self._pending.get(o)
            if existing is not None:
                if existing != s:
                    return self._stop("conflicting pending chunk at same offset")
                self.repeats += 1
                return ""
            if len(self._pending) >= self._max_pending:
                return self._stop("too many out-of-order chunks pending")
            self._pending[o] = s
            self.reordered += 1
            return ""
        if self._got[o:] != s[: have - o]:
            return self._stop("conflicting overlapping chunk text")
        self._got += s[have - o :]
        self._drain()
        return self._emit()

    def _drain(self) -> None:
        while self._pending:
            have = len(self._got)
            ready = [o for o in self._pending if o <= have]
            if not ready:
                return
            for o in sorted(ready):
                s = self._pending.pop(o)
                cur = len(self._got)
                if o + len(s) <= cur:
                    if self._got[o : o + len(s)] != s:
                        self._stop("conflicting pending chunk text during drain")
                        return
                    continue
                if self._got[o:] != s[: cur - o]:
                    self._stop("conflicting overlapping pending chunk during drain")
                    return
                self._got += s[cur - o :]

    def _emit(self) -> str:
        if self.diverged is not None:
            return ""
        n = len(self.text)
        if len(self._got) <= n:
            if self.text[: len(self._got)] != self._got:
                return self._stop("retried stream diverged from already-executed lines")
            return ""
        if self._got[:n] != self.text:
            return self._stop("retried stream diverged from already-executed lines")
        new_text = self._got[n:]
        self.text = self._got
        return new_text

    def _stop(self, reason: str) -> str:
        self.diverged = reason
        self._pending.clear()
        return ""


_LINE_PREFIX_RE = re.compile(r"^\s*(?:[-*•>]+\s*|\d+[.)]\s+|`+)?")
_LINE_NUM_PAT = r"-?\d+(?:\.\d+)?"
_LINE_SMART_QUOTES = str.maketrans({"“": '"', "”": '"', "„": '"', "‘": "'", "’": "'"})
_LINE_ELEMENT_RE = re.compile(r"^#(\d{1,6})\b(.*)$", re.S)
_LINE_MAX_ELEMENT_ID = 100_000
_LINE_MAX_TYPE_CHARS = 2_000
_LINE_MAX_WAIT_MS = 10_000
_LINE_VERB_ALIASES: Dict[str, str] = {
    "doubleclick": "double",
    "double_click": "double",
    "dblclick": "double",
    "tripleclick": "triple",
    "triple_click": "triple",
    "rightclick": "click",
    "right_click": "click",
    "mouse_move": "move",
    "hover": "move",
    "key": "press",
    "hotkey": "press",
    "keypress": "press",
    "sleep": "wait",
    "finish": "done",
    "write": "type",
}
_LINE_VERBS = frozenset({
    "click",
    "double",
    "triple",
    "press",
    "type",
    "focus",
    "scroll",
    "move",
    "drag",
    "open",
    "circle",
    "arrow",
    "box",
    "clear",
    "wait",
    "say",
    "done",
})


def _line_unquote(text: str) -> str:
    s = text.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1]
        out: List[str] = []
        i = 0
        while i < len(s):
            ch = s[i]
            if ch == "\\" and i + 1 < len(s):
                nxt = s[i + 1]
                out.append({"n": "\n", "t": "\t", '"': '"', "'": "'", "\\": "\\"}.get(nxt, "\\" + nxt))
                i += 2
                continue
            out.append(ch)
            i += 1
        return "".join(out)
    return s


def _line_unterminated_quote(text: str) -> bool:
    s = text.strip()
    if not s or s[0] not in "\"'":
        return False
    i = 1
    while i < len(s):
        if s[i] == "\\":
            i += 2
            continue
        if s[i] == s[0]:
            return False
        i += 1
    return True


def _line_clean(line: str) -> str:
    s = line.translate(_LINE_SMART_QUOTES).strip()
    s = _LINE_PREFIX_RE.sub("", s, count=1)
    s = s.rstrip("`").strip()
    s = re.sub(r"^([A-Za-z_]+)\((.*)\)\s*;?$", r"\1 \2", s)
    return s


def _line_parse_nums(tokens: Sequence[str], n: int) -> Optional[List[int]]:
    if len(tokens) < n:
        return None
    out: List[int] = []
    for t in tokens[:n]:
        if not re.fullmatch(_LINE_NUM_PAT, t):
            return None
        val = float(t)
        if not -(2**31) <= val <= 2**31 - 1:
            return None
        out.append(int(round(val)))
    return out


def _line_parse_optional_label(tail: str) -> Optional[str]:
    t = tail.strip()
    if t.startswith(":"):
        t = t[1:].strip()
    if not t:
        return ""
    if _line_unterminated_quote(t):
        return None
    if len(t) >= 2 and t[0] in "\"'" and t[-1] == t[0]:
        return _line_unquote(t)[:120]
    return t[:120]


def _build_element_map(elements: Any) -> Optional[Dict[int, Dict[str, Any]]]:
    if elements is None:
        return None
    if isinstance(elements, dict):
        out: Dict[int, Dict[str, Any]] = {}
        for k, v in elements.items():
            if isinstance(v, dict):
                try:
                    out[int(k)] = v
                except (TypeError, ValueError):
                    continue
        return out
    if isinstance(elements, (list, tuple)):
        out = {}
        for idx, item in enumerate(elements, start=1):
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            el_id = int(raw_id) if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0 else idx
            out[el_id] = item
        return out
    return None


def parse_action_line(
    line: str,
    *,
    width: Optional[int] = None,
    height: Optional[int] = None,
    normalize_to_1000: bool = False,
    elements: Any = None,
    strict_elements: bool = False,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Parse a single streaming line command into a normalized awdive action dict.

    Returns `(action_dict, error_reason)`:
      - `(dict, None)` for a valid command
      - `(None, None)` for blank lines, comments, or non-command prose
      - `(None, "reason")` for a malformed/out-of-bounds command
    """
    s = _line_clean(line)
    if not s or s.startswith("#") or s.startswith("//"):
        return (None, None)

    m = re.match(r"([A-Za-z_]+)\b(.*)$", s)
    if not m:
        return (None, None)
    verb_word = m.group(1)
    verb_raw = verb_word.lower()
    rest = m.group(2).strip()
    verb = _LINE_VERB_ALIASES.get(verb_raw, verb_raw)
    if verb not in _LINE_VERBS:
        return (None, None)

    elem_map = _build_element_map(elements)

    def _in_bounds(x: int, y: int) -> bool:
        if width is None or height is None:
            return x >= 0 and y >= 0
        return 0 <= x <= width and 0 <= y <= height

    def _scale_xy(x: int, y: int) -> Tuple[int, int]:
        if normalize_to_1000 and width and height and width > 0 and height > 0:
            nx = max(0, min(1000, int(round(x * 1000.0 / width))))
            ny = max(0, min(1000, int(round(y * 1000.0 / height))))
            return (nx, ny)
        return (x, y)

    # AT-SPI element commands: `press #N`, `click #N`, `type #N "text"`, `focus #N`
    if verb == "focus" or (verb in ("press", "click", "type") and rest.startswith("#")):
        em = _LINE_ELEMENT_RE.match(rest)
        if not em:
            if verb_word[0].isupper():
                return (None, None)
            return (None, f"{verb} needs #N element id")
        el_id = int(em.group(1))
        tail = em.group(2).strip()
        if not (1 <= el_id <= _LINE_MAX_ELEMENT_ID):
            return (None, f"invalid element id #{el_id}")
        el_meta: Optional[Dict[str, Any]] = None
        if elem_map is not None:
            el_meta = elem_map.get(el_id)
            if el_meta is None and strict_elements:
                return (None, f"element #{el_id} not in table")
        elif strict_elements:
            return (None, "no element table available")

        if verb == "focus":
            if tail:
                return (None, "focus #N takes no extra arguments")
            act: Dict[str, Any] = {"type": "el_focus", "el": el_id, "_raw": s}
        elif verb in ("press", "click"):
            if tail or verb_raw in ("rightclick", "right_click"):
                return (None, "press #N takes no options")
            act = {"type": "el_press", "el": el_id, "_raw": s}
        else:
            if tail.startswith(":"):
                tail = tail[1:].strip()
            if _line_unterminated_quote(tail):
                return (None, "unterminated quoted string")
            if not (len(tail) >= 2 and tail[0] in "\"'" and tail[-1] == tail[0]):
                return (None, 'type #N needs quoted text: type #N "text"')
            txt = _line_unquote(tail)
            if not txt:
                return (None, "type #N needs non-empty text")
            if len(txt) > _LINE_MAX_TYPE_CHARS:
                return (None, f"type text exceeds {_LINE_MAX_TYPE_CHARS} chars")
            act = {"type": "el_type", "el": el_id, "text": txt, "_raw": s}
        if el_meta is not None:
            act["element"] = el_meta
        return (act, None)

    if verb == "clear":
        return ({"type": "clear_annotations", "_raw": s}, None)

    # String-argument verbs: type, open, say, done
    if verb in ("type", "open", "say", "done"):
        quoted = len(rest) >= 2 and rest[0] in "\"'" and rest[-1] == rest[0]
        if not quoted and verb_word[0].isupper():
            return (None, None)
        if rest.startswith(":"):
            rest = rest[1:].strip()
        if _line_unterminated_quote(rest):
            return (None, "unterminated quoted string")
        text = _line_unquote(rest)
        if verb == "type":
            if not text:
                return (None, "type needs text")
            if len(text) > _LINE_MAX_TYPE_CHARS:
                return (None, f"type text exceeds {_LINE_MAX_TYPE_CHARS} chars")
            return ({"type": "type", "text": text, "submit": False, "_raw": s}, None)
        if verb == "open":
            if not text.strip():
                return (None, "open needs an application name")
            return ({"type": "open_app", "command": text.strip(), "_raw": s}, None)
        if verb == "say":
            return ({"type": "say", "text": text, "_raw": s}, None)
        return ({"type": "done", "summary": text or "Done", "_raw": s}, None)

    # Drawing verbs with optional trailing quoted label: circle, arrow, box
    if verb == "circle":
        cm = re.match(rf"^({_LINE_NUM_PAT})[\s,]+({_LINE_NUM_PAT})[\s,]+({_LINE_NUM_PAT})(.*)$", rest, re.S)
        if not cm:
            return (None, None) if verb_word[0].isupper() else (None, "circle needs X Y R [\"label\"]")
        vals = _line_parse_nums([cm.group(1), cm.group(2), cm.group(3)], 3)
        if vals is None or vals[2] <= 0:
            return (None, "circle needs valid X Y and positive R")
        if not _in_bounds(vals[0], vals[1]):
            return (None, "circle center outside bounds")
        lbl = _line_parse_optional_label(cm.group(4))
        if lbl is None:
            return (None, "invalid circle label")
        cx, cy = _scale_xy(vals[0], vals[1])
        return (
            {
                "type": "annotate",
                "shapes": [{"kind": "circle", "x": cx, "y": cy, "r": vals[2], "label": lbl, "color": "#10b981"}],
                "_raw": s,
            },
            None,
        )

    if verb == "arrow":
        am = re.match(
            rf"^({_LINE_NUM_PAT})[\s,]+({_LINE_NUM_PAT})[\s,]+({_LINE_NUM_PAT})[\s,]+({_LINE_NUM_PAT})(.*)$",
            rest,
            re.S,
        )
        if not am:
            return (None, None) if verb_word[0].isupper() else (None, "arrow needs X1 Y1 X2 Y2 [\"label\"]")
        vals = _line_parse_nums([am.group(1), am.group(2), am.group(3), am.group(4)], 4)
        if vals is None:
            return (None, "arrow needs numeric X1 Y1 X2 Y2")
        if not (_in_bounds(vals[0], vals[1]) and _in_bounds(vals[2], vals[3])):
            return (None, "arrow point outside bounds")
        lbl = _line_parse_optional_label(am.group(5))
        if lbl is None:
            return (None, "invalid arrow label")
        x1, y1 = _scale_xy(vals[0], vals[1])
        x2, y2 = _scale_xy(vals[2], vals[3])
        return (
            {
                "type": "annotate",
                "shapes": [{"kind": "arrow", "x": x1, "y": y1, "x2": x2, "y2": y2, "label": lbl, "color": "#10b981"}],
                "_raw": s,
            },
            None,
        )

    if verb == "box":
        bm = re.match(
            rf"^({_LINE_NUM_PAT})[\s,]+({_LINE_NUM_PAT})[\s,]+({_LINE_NUM_PAT})[\s,]+({_LINE_NUM_PAT})(.*)$",
            rest,
            re.S,
        )
        if not bm:
            return (None, None) if verb_word[0].isupper() else (None, "box needs X Y W H [\"label\"]")
        vals = _line_parse_nums([bm.group(1), bm.group(2), bm.group(3), bm.group(4)], 4)
        if vals is None or vals[2] <= 0 or vals[3] <= 0:
            return (None, "box needs positive W H")
        if not _in_bounds(vals[0], vals[1]):
            return (None, "box origin outside bounds")
        lbl = _line_parse_optional_label(bm.group(5))
        if lbl is None:
            return (None, "invalid box label")
        bx, by = _scale_xy(vals[0], vals[1])
        bw = max(1, int(round(vals[2] * 1000.0 / width))) if (normalize_to_1000 and width) else vals[2]
        bh = max(1, int(round(vals[3] * 1000.0 / height))) if (normalize_to_1000 and height) else vals[3]
        return (
            {
                "type": "annotate",
                "shapes": [{"kind": "box", "x": bx, "y": by, "w": bw, "h": bh, "label": lbl, "color": "#10b981"}],
                "_raw": s,
            },
            None,
        )

    tokens = [t for t in re.split(r"[\s,]+", rest) if t]

    if verb == "click":
        xy = _line_parse_nums(tokens, 2)
        if xy is None:
            return (None, "click needs X Y") if (tokens and re.match(_LINE_NUM_PAT, tokens[0])) else (None, None)
        if not _in_bounds(xy[0], xy[1]):
            return (None, f"click {xy[0]},{xy[1]} outside bounds")
        button = "right" if verb_raw in ("rightclick", "right_click") else "left"
        clicks = 1
        for tok in tokens[2:]:
            tl = tok.lower()
            if tl in ("left", "right", "middle"):
                button = tl
            elif re.fullmatch(r"x[1-3]", tl):
                clicks = int(tl[1:])
            else:
                return (None, f"unknown click option {tok!r}")
        cx, cy = _scale_xy(xy[0], xy[1])
        return ({"type": "click", "x": cx, "y": cy, "button": button, "clicks": clicks, "_raw": s}, None)

    if verb == "double":
        xy = _line_parse_nums(tokens, 2)
        if xy is None:
            return (None, "double needs X Y") if (tokens and re.match(_LINE_NUM_PAT, tokens[0])) else (None, None)
        if not _in_bounds(xy[0], xy[1]):
            return (None, f"double {xy[0]},{xy[1]} outside bounds")
        cx, cy = _scale_xy(xy[0], xy[1])
        return ({"type": "click", "x": cx, "y": cy, "button": "left", "clicks": 2, "_raw": s}, None)

    if verb == "triple":
        xy = _line_parse_nums(tokens, 2)
        if xy is None:
            return (None, "triple needs X Y") if (tokens and re.match(_LINE_NUM_PAT, tokens[0])) else (None, None)
        if not _in_bounds(xy[0], xy[1]):
            return (None, f"triple {xy[0]},{xy[1]} outside bounds")
        cx, cy = _scale_xy(xy[0], xy[1])
        return ({"type": "click", "x": cx, "y": cy, "button": "left", "clicks": 3, "_raw": s}, None)

    if verb == "move":
        xy = _line_parse_nums(tokens, 2)
        if xy is None:
            return (None, "move needs X Y") if (tokens and re.match(_LINE_NUM_PAT, tokens[0])) else (None, None)
        if not _in_bounds(xy[0], xy[1]):
            return (None, f"move {xy[0]},{xy[1]} outside bounds")
        cx, cy = _scale_xy(xy[0], xy[1])
        return ({"type": "move", "x": cx, "y": cy, "_raw": s}, None)

    if verb == "drag":
        vals = _line_parse_nums(tokens, 4)
        if vals is None:
            return (None, "drag needs X1 Y1 X2 Y2")
        if not (_in_bounds(vals[0], vals[1]) and _in_bounds(vals[2], vals[3])):
            return (None, "drag point outside bounds")
        x1, y1 = _scale_xy(vals[0], vals[1])
        x2, y2 = _scale_xy(vals[2], vals[3])
        return ({"type": "drag", "x1": x1, "y1": y1, "x2": x2, "y2": y2, "_raw": s}, None)

    if verb == "scroll":
        vals = _line_parse_nums(tokens, 4)
        if vals is None:
            return (None, "scroll needs X Y DX DY")
        if not _in_bounds(vals[0], vals[1]):
            return (None, "scroll point outside bounds")
        cx, cy = _scale_xy(vals[0], vals[1])
        return ({"type": "scroll", "x": cx, "y": cy, "dx": vals[2], "dy": vals[3], "_raw": s}, None)

    if verb == "press":
        if not tokens:
            return (None, "press needs KEY[+KEY]")
        combo = rest.replace(" ", "") if "+" in rest else tokens[0]
        if not re.fullmatch(r"[A-Za-z0-9_+=-]+", combo):
            return (None, f"invalid key combo {rest!r}")
        return ({"type": "key", "keys": combo, "_raw": s}, None)

    if verb == "wait":
        vals = _line_parse_nums(tokens, 1)
        if vals is None:
            return (None, "wait needs MS")
        if not (0 <= vals[0] <= _LINE_MAX_WAIT_MS):
            return (None, f"wait must be 0-{_LINE_MAX_WAIT_MS} ms")
        return ({"type": "wait", "ms": vals[0], "_raw": s}, None)

    return (None, None)


class LineActionParser:
    """Incremental streaming line-command parser: yields action dicts the moment `\\n` arrives."""

    def __init__(
        self,
        *,
        width: Optional[int] = None,
        height: Optional[int] = None,
        normalize_to_1000: bool = False,
        elements: Any = None,
        strict_elements: bool = False,
    ) -> None:
        self.width = width
        self.height = height
        self.normalize_to_1000 = bool(normalize_to_1000)
        self.elements = elements
        self.strict_elements = bool(strict_elements)
        self.buffer: str = ""
        self.count: int = 0
        self.in_fence: bool = False
        self.prose: List[str] = []
        self.rejected: List[Tuple[str, str]] = []

    def feed(self, chunk: str) -> List[Dict[str, Any]]:
        """Append streamed text and immediately return all actions completed by `\\n`."""
        if not chunk:
            return []
        self.buffer += str(chunk)
        out: List[Dict[str, Any]] = []
        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            act = self._process_line(line)
            if act is not None:
                out.append(act)
        return out

    def flush(self) -> List[Dict[str, Any]]:
        """Parse any trailing buffered text at end of stream."""
        line, self.buffer = self.buffer, ""
        if not line.strip():
            return []
        act = self._process_line(line)
        return [act] if act is not None else []

    def _process_line(self, line: str) -> Optional[Dict[str, Any]]:
        stripped = line.strip()
        if stripped.startswith("```"):
            self.in_fence = not self.in_fence
            rest = stripped.lstrip("`").strip()
            if not rest or (re.fullmatch(r"[A-Za-z0-9_-]+", rest) and rest.lower() not in _LINE_VERBS):
                return None
            line = rest
        act, err = parse_action_line(
            line,
            width=self.width,
            height=self.height,
            normalize_to_1000=self.normalize_to_1000,
            elements=self.elements,
            strict_elements=self.strict_elements,
        )
        if err is not None:
            self.rejected.append((stripped, err))
            return None
        if act is None:
            if stripped:
                self.prose.append(stripped)
            return None
        self.count += 1
        return act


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
        omnivision_reader: Optional[Callable[[], Sequence[str]]] = None,
        context_mgr: Any = None,
    ) -> None:
        self.cfg = cfg or load_config()
        self.on_state = on_state
        self.on_annotations = on_annotations
        self.on_ripple = on_ripple
        self.on_cursor = on_cursor
        self.on_confirm = on_confirm
        self.on_speak = on_speak
        self._omnivision_reader = omnivision_reader
        if context_mgr is not None:
            self.context_mgr = context_mgr
        else:
            cm_mod = _get_context_manager_mod()
            self.context_mgr = cm_mod.ContextManager(cfg=self.cfg) if (cm_mod is not None and hasattr(cm_mod, "ContextManager")) else None

        self.input = WaylandVirtualInput()
        self.input.set_cursor_callback(self._handle_cursor_step)
        t_dims = tier_target_dims(str(self.cfg.get("speed_tier") or "fastest"))
        max_dim = max(1280, t_dims[0])
        self.stream = LiveScreenStream(
            fps=float(self.cfg.get("stream_fps") or 3.5),
            max_dim=max_dim,
            target_dims=t_dims,
        )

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
        # v2.1 Six Clocks telemetry, instant scroll repeat memory, and streaming timing marks
        self._telemetry = telemetry.TelemetryLogger(
            runs_dir=self.cfg.get("telemetry_dir"),
            mode=self._mode,
        )
        self._last_scroll: Optional[Tuple[float, float]] = None
        self._last_call_marks: Dict[str, Optional[float]] = {}
        self._action_index: int = 0
        self._last_action_timing: Optional[telemetry.ActionTiming] = None
        self._pre_task_clipboard: str = ""
        self._last_copy_ran: bool = False
        # v2.2 task/OS-tier model routing & usage/quota telemetry
        self._os_tier: str = model_router.read_os_tier()
        self._preferred_model_route: str = str(self.cfg.get("model_route_preference") or "auto").strip() or "auto"
        self._last_model_route: Optional[Dict[str, Any]] = None
        self._last_os_spoken: str = ""
        self._test_runner_active: bool = _is_test_runner_active()
        self._usage_tracker = telemetry.UsageQuotaTracker()

    def get_last_telemetry(self) -> Dict[str, Any]:
        """Return Six Clocks telemetry records and formatted replay table for the current or latest run."""
        snap = self._telemetry.summary()
        if snap["count"] == 0:
            disk_records = telemetry.load_latest_run(self._telemetry.runs_dir)
            if disk_records:
                latest_path = telemetry.latest_run_path(self._telemetry.runs_dir)
                snap = {
                    "path": str(latest_path) if latest_path else snap["path"],
                    "mode": str(disk_records[-1].get("mode") or self._mode),
                    "goal": str(disk_records[-1].get("goal") or self._goal),
                    "count": len(disk_records),
                    "records": disk_records,
                    "table": telemetry.format_replay_table(disk_records),
                }
        return snap

    def _handle_cursor_step(self, x: int, y: int) -> None:
        if self.on_cursor:
            try:
                self.on_cursor(x, y, self._phase in ("seeing", "acting"))
            except Exception:
                pass

    def _get_context_mgr(self) -> Any:
        return getattr(self, "context_mgr", None)

    def rollback_last_action(self) -> Dict[str, Any]:
        """Safely undo the most recent reversible action recorded in the ActionLedger."""
        cm = self._get_context_mgr()
        if cm is None or not hasattr(cm, "ledger"):
            return {"ok": False, "rolled_back": False, "error": "context ledger unavailable"}
        return cm.ledger.rollback_latest(
            key_fn=lambda combo: self.input.press_key_combo(combo),
            workspace_fn=lambda ws: hyprctl("dispatch", "workspace", str(ws)),
            scroll_fn=lambda dy: self.input.scroll(
                *self.input.norm_to_logical(500.0, 500.0),
                dy=float(dy),
                dx=0.0,
                speed="fast",
            ),
        )

    def reset_session(self) -> None:
        """Reset the rolling prefix-KV conversation turn cache and anchored system prompt."""
        with self._lock:
            self._session_turns.clear()
            self._session_sys_prompt = ""
        cm = self._get_context_mgr()
        if cm is not None and hasattr(cm, "compactor"):
            try:
                cm.compactor.reset()
            except Exception:
                pass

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
        cm = self._get_context_mgr()
        if cm is not None and hasattr(cm, "compactor"):
            try:
                cm.compactor.record_turn(str(user_text), str(assistant_text))
            except Exception:
                pass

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
            out_ema = self._lane_ema_ms[key]
        router = _load_model_router()
        if router is not None:
            try:
                router.record_lane_result(key[0], key[1], lat, ok=True)
            except Exception:
                pass
        return out_ema

    def _demote_lane(self, url: str, model: str, *, cooldown_s: float = LANE_COOLDOWN_S) -> float:
        key = (_normalize_completions_url(url), str(model))
        until = time.monotonic() + max(0.0, float(cooldown_s))
        with self._lock:
            self._lane_cooldown_until[key] = until
        router = _load_model_router()
        if router is not None:
            try:
                router.record_lane_result(key[0], key[1], 0.0, ok=False, cooldown_s=cooldown_s)
            except Exception:
                pass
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
        respect_policy: bool = False,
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
            elif respect_policy:
                if ema is not None and ema >= local_thresh:
                    sort_key = (1, ema, idx)
                else:
                    sort_key = (0, float(idx), idx)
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
            t_dims = tier_target_dims(str(self.cfg.get("speed_tier") or "fastest"))
            max_dim = max(1280, t_dims[0])
            self.stream.configure(
                fps=float(self.cfg.get("stream_fps") or 3.5),
                max_dim=max_dim,
                target_dims=t_dims,
            )
            cm = self._get_context_mgr()
            if cm is not None and hasattr(cm, "update_cfg"):
                try:
                    cm.update_cfg(self.cfg)
                except Exception:
                    pass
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
                "grounder_dedup_single_slot": bool(
                    self._grounder_url
                    and self._vision_url
                    and _normalize_completions_url(self._grounder_url) == _normalize_completions_url(self._vision_url)
                    and (
                        str(self._grounder_model or "").strip().lower() == str(self._vision_model or "").strip().lower()
                    )
                ),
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
                "context_pins": self.context_mgr.get_pins() if getattr(self, "context_mgr", None) is not None else {},
                "ledger_count": len(self.context_mgr.ledger.recent(32)) if getattr(self, "context_mgr", None) is not None else 0,
                "os_tier": self._os_tier,
                "model_route": self.get_model_route(),
                "usage_summary": self._usage_tracker.summary(),
            }

    def get_usage_summary(self) -> Dict[str, Any]:
        """Return thread-safe per-model / per-OS-tier token and local-vs-cloud usage telemetry."""
        return self._usage_tracker.summary()

    def get_model_route(self) -> Dict[str, Any]:
        """Return the latest or current active `aither.model_route.v1` routing descriptor."""
        with self._lock:
            last_route = dict(self._last_model_route) if isinstance(self._last_model_route, dict) else None
            v_url = str(self._vision_url or "")
            v_mod = str(self._vision_model or "")
            pref = str(self._preferred_model_route or "auto")
            os_tier = model_router.read_os_tier()
            self._os_tier = os_tier
        if last_route is not None:
            last_u = str(last_route.get("selected_endpoint") or "")
            last_m = str(last_route.get("selected_model") or "")
            if not last_u or not last_m or last_m.endswith("+ocr") or not self._is_lane_cooled_down(last_u, last_m):
                return last_route
            eff_tc = str(last_route.get("task_class") or "vision_grounding")
            cands = self._resolve_vision_candidates(task_class=eff_tc, os_tier=os_tier)
            sel_u, sel_m = cands[0] if cands else (v_url, v_mod)
            return model_router.build_model_route(
                task_class=eff_tc,
                os_tier=os_tier,
                selected_model=sel_m,
                selected_endpoint=sel_u,
                fallback_chain=cands[1:4],
                reason=f"cooldown_failover:{last_m}->{sel_m}",
                fallback_used=True,
                preference=str(last_route.get("preference") or pref),
            )
        cands = self._resolve_vision_candidates(task_class="vision_grounding", os_tier=os_tier)
        sel_u, sel_m = cands[0] if cands else (v_url, v_mod)
        return model_router.build_model_route(
            task_class="vision_grounding",
            os_tier=os_tier,
            selected_model=sel_m,
            selected_endpoint=sel_u,
            fallback_chain=cands[1:4],
            reason=f"preference={pref}" if pref != "auto" else "active_default",
            fallback_used=False,
            preference=pref,
        )

    def set_model_route_preference(self, target: str) -> Dict[str, Any]:
        """Switch or pin active model route (`auto|fast|balanced|reasoning|vision|<model_id>`) and read back."""
        clean = str(target or "auto").strip() or "auto"
        os_tier = model_router.read_os_tier()
        with self._lock:
            self._preferred_model_route = clean
            self._os_tier = os_tier
            self.cfg["model_route_preference"] = clean
        tc = (
            "quick_control"
            if clean.lower() in ("fast", "quick", "local")
            else "deep_reasoning"
            if clean.lower() in ("reasoning", "deep", "heavy", "fusion")
            else "ui_synthesis"
            if clean.lower() == "balanced"
            else "vision_grounding"
        )
        cands = self._resolve_vision_candidates(task_class=tc, os_tier=os_tier)
        sel_u, sel_m = cands[0] if cands else (self._vision_url, self._vision_model)
        route = model_router.build_model_route(
            task_class=tc,
            os_tier=os_tier,
            selected_model=sel_m,
            selected_endpoint=sel_u,
            fallback_chain=cands[1:4],
            reason=f"explicit_preference:{clean}",
            fallback_used=False,
            preference=clean,
        )
        with self._lock:
            self._last_model_route = route
            if sel_u and sel_m:
                self._vision_url, self._vision_model = sel_u, sel_m
            self._status_text = f"Model route: {sel_m or clean}"
        self._emit_state()
        return dict(route)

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
            if mode in ("drive", "guide", "background", "dry-run"):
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
            cm = self._get_context_mgr()
            if cm is not None:
                try:
                    if hasattr(cm, "start_session"):
                        cm.start_session(active_verb=self._mode, clear_external=True, run_id=run_id)
                    elif hasattr(cm, "compactor"):
                        cm.compactor.reset()
                except Exception:
                    pass
            self._unchanged_skips = 0
            self._action_index = 0
            self._last_action_timing = None
            self._pre_task_clipboard = ""
            self._last_copy_ran = False
            self._telemetry.start_run(goal=clean, mode=self._mode, run_id=run_id)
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
            if mode == "guide":
                mode_line = 'MODE=GUIDE: ONLY {"type":"annotate",...} + {"type":"done","summary":"..."}.'
            elif mode == "background":
                mode_line = 'MODE=BACKGROUND: ONLY el_press/el_type/el_focus (#N), annotate, wait, done.'
            else:
                mode_line = "MODE=DRIVE: Select paragraph with clicks:3 or drag (NEVER single-click+Ctrl+c). Never batch done with click/drag/key; verify next frame/Clipboard first."
            return (
                "awdive Wayland agent. Coords 0..1000 (0,0 top-left). "
                f"{mode_line}\n"
                'AT-SPI/DOM/OCR give `(x,y,w,h)` or `(cx,cy [x0..x1,y0..y1])`.\n'
                'Reply ONLY JSON: {"thought":"","speak":"","actions":[...]}\n'
                'Actions: {"type":"annotate","shapes":[{"kind":"circle|box|arrow","x":0,"y":0,"w":0,"h":0,"r":26,"label":""}]} | '
                '{"type":"click","x":0,"y":0,"button":"left","clicks":1,"label":"","high_risk":false} | '
                '{"type":"drag","x1":0,"y1":0,"x2":0,"y2":0} | {"type":"scroll","x":0,"y":0,"dy":3} | '
                '{"type":"type","text":"","submit":false} | {"type":"key","keys":"Ctrl+c|Return|Ctrl+l"} | '
                '{"type":"el_press","el":1} | {"type":"el_type","el":1,"text":""} | {"type":"done","summary":""}\n'
                'Ignore top-center awdive HUD; high_risk=true for delete/send/pay.'
            )

        if mode == "guide":
            guide_clause = (
                "MODE = GUIDE (TUTOR ONLY): NEVER emit click/drag/type/key/scroll/open_app actions. "
                "ONLY emit 'annotate' shapes (circle, box, arrow, text) to visually highlight UI elements on screen "
                "and 'done' with a helpful spoken/written guide explaining where the user should click."
            )
        elif mode == "background":
            guide_clause = (
                "MODE = BACKGROUND (POINTER-FREE AT-SPI): NEVER emit raw mouse/keyboard actions (click, move, drag, scroll, type, key, open_app). "
                "ONLY act via AT-SPI element IDs (`el_press`, `el_type`, `el_focus` with `el: N`), `annotate`, `wait`, and `done` "
                "so the user's pointer and keyboard are never interrupted."
            )
        else:
            guide_clause = (
                "MODE = DRIVE (LIVE COMPUTER USE): Execute the user's goal directly and accurately using actions. "
                "You may batch 2-3 deterministic sequential actions in one turn (for example: annotate -> triple-click -> Ctrl+c, or annotate -> click -> type -> Return). "
                "Always include a helpful brief 'annotate' circle/box on the element you are about to click or select "
                "so the user can follow along visually. "
                "To select a paragraph or text block, ALWAYS use triple-click (`clicks: 3` on a word inside the paragraph) OR `drag` from the start of the first line (`x0,y0`) to the end of the last line (`x1,y1`) — NEVER use a single click (`clicks: 1`) followed by `Ctrl+c`. "
                "NEVER emit `done` in the same turn as `click`, `drag`, `type`, or `key` — always wait for the next screenshot (and Clipboard readout for copy tasks) to verify the action actually succeeded before emitting `done`."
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

    def _resolve_vision_candidates(
        self,
        *,
        include_cooled: bool = False,
        task_class: Optional[str] = None,
        os_tier: Optional[str] = None,
        awzeal_cap: Optional[Dict[str, Any]] = None,
    ) -> List[Tuple[str, str]]:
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
        # Optional integration with canonical awnix_model_router (skipped under isolated tests unless opted in)
        if (not _is_test_runner_active() and not getattr(self, "_test_runner_active", False)) or os.environ.get("AWDIVE_USE_MODEL_ROUTER"):
            router = _load_model_router()
            if router is not None:
                try:
                    route = router.select_route("computer_use_vision", needs_vision=True)
                    if isinstance(route, dict) and route.get("ok"):
                        for row in [route, *(route.get("fallback_chain") or [])]:
                            ru = _normalize_completions_url(str(row.get("chat_url") or row.get("base_url") or ""))
                            rm = str(row.get("model") or "").strip()
                            if ru and rm and (ru, rm) not in candidates:
                                candidates.append((ru, rm))
                except Exception:
                    pass
        seen_static_urls = {u for (u, _) in candidates}
        for cu, cm in VISION_CANDIDATES:
            # Avoid duplicating a live-discovered local :10000 lane under a second static model name
            if "127.0.0.1:10000" in cu and cu in seen_static_urls:
                continue
            if (cu, cm) not in candidates:
                candidates.append((cu, cm))
        # Filter out permanently blocked providers (Anthropic/Claude)
        router = _load_model_router()
        if router is not None and hasattr(router, "is_blocked_provider"):
            candidates = [
                (u, m) for (u, m) in candidates
                if not router.is_blocked_provider(u) and not router.is_blocked_provider(m)
            ]

        pref = str(getattr(self, "_preferred_model_route", "auto") or "auto").strip()
        if (
            task_class is not None
            or os_tier is not None
            or awzeal_cap is not None
            or (pref and pref.lower() != "auto")
        ):
            eff_tier = os_tier or getattr(self, "_os_tier", "aitheros")
            eff_tc = task_class or "vision_grounding"
            cap = awzeal_cap if isinstance(awzeal_cap, dict) else {}
            awzeal_busy = bool(cap.get("draining") or cap.get("leased"))

            # When quick_control/voice_turn/homeos or explicit preference is active, inject/order policy candidates
            if eff_tc in ("quick_control", "voice_turn") or model_router.normalize_os_tier(eff_tier) == "homeos":
                if not any("127.0.0.1:10000" in u for u, _ in candidates):
                    candidates.append(("http://127.0.0.1:10000/v1/chat/completions", "aithercore-14b-omni"))
            if pref and pref.lower() not in ("auto", "default", "fast", "quick", "local", "balanced", "reasoning", "deep", "heavy", "fusion", "vision"):
                base_u = _normalize_completions_url(self._vision_url or "http://127.0.0.1:10000/v1/chat/completions")
                if base_u and (base_u, pref) not in candidates:
                    candidates.insert(0, (base_u, pref))

            candidates = model_router.order_candidates_by_policy(
                candidates,
                task_class=eff_tc,
                os_tier=eff_tier,
                preference=pref,
                awzeal_cap=cap,
            )
            ranked = self._rank_candidates(
                candidates,
                has_explicit_override=bool(cfg_url or (pref and pref.lower() != "auto")),
                include_cooled=include_cooled,
                respect_policy=True,
            )
            if awzeal_busy:
                healthy_other = [pair for pair in ranked if "127.0.0.1:10000" not in pair[0] and "localhost:10000" not in pair[0]]
                busy_local = [pair for pair in ranked if pair not in healthy_other]
                return healthy_other + busy_local
            return ranked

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

    def _is_redundant_single_slot_grounder(self, candidates: Sequence[Tuple[str, str]]) -> bool:
        """Return True when the active grounder points at the exact same single-slot lane as the vision planner.

        Sending a second vision round-trip to an `--n-slots 1` local `:10000` model that just planned the click
        doubles latency without adding a distinct grounder model.
        """
        if not candidates or not self._vision_url:
            return False
        v_url = _normalize_completions_url(self._vision_url)
        v_mod = str(self._vision_model or "").strip().lower()
        g_url, g_mod = candidates[0]
        if _normalize_completions_url(g_url) != v_url:
            return False
        if str(g_mod or "").strip().lower() == v_mod:
            return True
        if _is_loopback_url(v_url):
            health = _probe_endpoint_health(v_url, timeout_s=0.35)
            n_slots = int(health.get("n_slots") or 0)
            if n_slots == 1:
                return True
        return False

    def _should_refine_click(self, act: Dict[str, Any]) -> bool:
        """Return True when a click action should be refined via the fast local grounder."""
        label = str(act.get("label") or act.get("target") or "").strip()
        if not label:
            return False
        explicit_refine = bool(act.get("refine_grounding")) or bool(self.cfg.get("refine_grounding"))
        if not explicit_refine:
            if bool(act.get("high_confidence")):
                return False
            if "confidence" in act and act.get("confidence") is not None:
                try:
                    if float(act["confidence"]) >= 0.85:
                        return False
                except (TypeError, ValueError):
                    pass
        candidates = self._resolve_grounder_candidates()
        if not candidates:
            return False
        if explicit_refine:
            return True
        if self._is_redundant_single_slot_grounder(candidates):
            return False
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
                    usage_d = _extract_usage_dict(data)
                    self._usage_tracker.record(
                        g_model,
                        g_url,
                        getattr(self, "_os_tier", "aitheros"),
                        prompt_tokens=usage_d["prompt_tokens"],
                        completion_tokens=usage_d["completion_tokens"],
                        total_tokens=usage_d["total_tokens"],
                        ok=bool(content.strip() and comp_tok != 0),
                        latency_ms=lat_ms,
                    )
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

    def _omnivision_fallback_enabled(self) -> bool:
        """Return True when optional fail-soft awscreen OmniVision fallback is enabled."""
        if self.cfg.get("omnivision_grounding_fallback") is False:
            return False
        env_flag = str(os.environ.get("AWDIVE_OMNIVISION_FALLBACK", "")).strip().lower()
        return env_flag not in ("0", "false", "no", "off")

    def _should_omnivision_fallback(
        self,
        act: Dict[str, Any],
        *,
        grounder_failed: bool = False,
    ) -> bool:
        """Decide whether a click target should fall back to awscreen.omnivision.find_element.

        Triggers when whole-frame grounding failed, coordinates are missing, confidence is
        explicitly low (< threshold), or refinement was explicitly requested on a named target.
        """
        if not self._omnivision_fallback_enabled():
            return False
        label = str(act.get("label") or act.get("target") or "").strip()
        if not label:
            return False
        explicit = (
            bool(act.get("omnivision_refine"))
            or bool(act.get("refine_grounding"))
            or bool(self.cfg.get("refine_grounding"))
        )
        if explicit:
            return True
        if bool(act.get("high_confidence")):
            return False
        if grounder_failed:
            return True
        if act.get("x") is None or act.get("y") is None:
            return True
        if "confidence" in act and act.get("confidence") is not None:
            try:
                thresh = float(self.cfg.get("omnivision_confidence_threshold") or 0.75)
                if float(act["confidence"]) < thresh:
                    return True
            except (TypeError, ValueError):
                pass
        return False

    def _refine_click_with_omnivision(
        self,
        act: Dict[str, Any],
        frame: ScreenFrame,
    ) -> Optional[Tuple[float, float, str]]:
        """Fail-soft precision grounding via awscreen.omnivision.find_element (3-tier).

        Runs Tier 0 (frame AT-SPI) -> Tier 1 (CPU blobs/OCR/neurons) -> Tier 2 (Set-of-Mark
        on resident mmproj). Returns ``(nx, ny, tier_used)`` in 0..1000 coords, or ``None``.
        """
        label = str(act.get("label") or act.get("target") or "").strip()
        if not label:
            return None
        try:
            from PIL import Image
            from awscreen.omnivision import find_element as _ov_find_element
        except Exception:
            return None

        try:
            raw = getattr(frame, "jpeg_bytes", b"")
            if not raw:
                b64 = str(getattr(frame, "b64_jpeg", "") or "").strip()
                if b64:
                    raw = base64.b64decode(b64)
            if not raw:
                return None
            with Image.open(io.BytesIO(raw)) as im_raw:
                img = im_raw.convert("RGB")
            iw, ih = img.size
            if iw <= 0 or ih <= 0:
                return None

            # Forward frame's already-collected AT-SPI elements as Tier-0 snapshot (0ms GPU).
            atspi_snap: Any = None
            raw_atspi = getattr(frame, "atspi_elements", None)
            if isinstance(raw_atspi, list) and raw_atspi:
                nodes = []
                for el in raw_atspi:
                    if not isinstance(el, dict):
                        continue
                    name = str(el.get("name") or "").strip()
                    role = str(el.get("role") or "").strip().replace("-", " ")
                    try:
                        ex = int(round(float(el.get("x", 0)) * iw / 1000.0))
                        ey = int(round(float(el.get("y", 0)) * ih / 1000.0))
                        ew = max(1, int(round(float(el.get("w", 0)) * iw / 1000.0)))
                        eh = max(1, int(round(float(el.get("h", 0)) * ih / 1000.0)))
                    except (TypeError, ValueError):
                        continue
                    if name or role:
                        nodes.append({
                            "name": name,
                            "role": role,
                            "rect": [ex, ey, ew, eh],
                            "is_enabled": True,
                        })
                if nodes:
                    atspi_snap = {"source": "awdive-frame", "nodes": nodes}

            allow_som = bool(self.cfg.get("omnivision_allow_som", True))
            threshold = max(0.1, min(0.95, float(self.cfg.get("omnivision_find_threshold") or 0.35)))
            timeout_s = max(1.0, min(20.0, float(self.cfg.get("omnivision_timeout_s") or 8.0)))

            res = _ov_find_element(
                img,
                label,
                threshold=threshold,
                atspi=atspi_snap,
                allow_som=allow_som,
                timeout=timeout_s,
            )
            if not getattr(res, "found", False):
                return None
            ct = getattr(res, "click_target", None)
            if not isinstance(ct, dict) or "x" not in ct or "y" not in ct:
                return None
            nx = max(0.0, min(1000.0, float(ct["x"]) * 1000.0 / float(iw)))
            ny = max(0.0, min(1000.0, float(ct["y"]) * 1000.0 / float(ih)))
            tier = str(getattr(res, "tier_used", "") or "omnivision")
            return (round(nx, 2), round(ny, 2), tier)
        except Exception:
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

    def _streaming_enabled(self, stream_override: Optional[bool] = None) -> bool:
        if stream_override is not None:
            return bool(stream_override)
        if self.cfg.get("stream_actions") is not None:
            return bool(self.cfg.get("stream_actions"))
        if str(self.cfg.get("stream_mode") or "").strip().lower() == "line":
            return True
        env_flag = str(os.environ.get("AWDIVE_STREAM_ACTIONS") or "").strip().lower()
        return env_flag in ("1", "true", "yes", "on")

    def _consume_sse_or_json_response(
        self,
        resp: Any,
        *,
        frame: ScreenFrame,
        clock: telemetry.SessionClock,
        frame_t: Optional[float],
        request_t: float,
        turn: int,
        is_stale: Callable[[], bool],
        on_action: Optional[Callable[[Dict[str, Any], telemetry.ActionTiming], bool]] = None,
    ) -> Tuple[Optional[Dict[str, Any]], str, Optional[int], Dict[str, Optional[float]]]:
        """Read an SSE `text/event-stream` or plain JSON completion response cleanly.

        When SSE chunks arrive, feeds them through `StreamGuard` and `LineActionParser` so each
        completed line executes immediately upon `\\n` (or falls back to JSON if streamed JSON).
        """
        headers_t = clock.now()
        headers = getattr(resp, "headers", None)
        content_type = ""
        if headers is not None:
            try:
                content_type = str(headers.get("Content-Type") or headers.get("content-type") or "").lower()
            except Exception:
                content_type = ""

        is_sse = "text/event-stream" in content_type
        if not is_sse and not hasattr(resp, "__iter__"):
            raw = resp.read().decode("utf-8", errors="replace")
            done_t = clock.now()
            marks = {
                "frame_t": frame_t,
                "request_t": request_t,
                "headers_t": headers_t,
                "line_start_t": done_t,
                "line_done_t": done_t,
            }
            data = json.loads(raw)
            content, comp_tok = _extract_completion_text(data)
            marks["_usage"] = _extract_usage_dict(data)  # type: ignore[assignment]
            return (self._parse_plan_content(content, frame=frame), content, comp_tok, marks)

        if not is_sse:
            # Peek body safely: if it starts with `data:` treat as SSE, otherwise parse as standard JSON
            raw = resp.read().decode("utf-8", errors="replace")
            stripped_raw = raw.lstrip()
            if not stripped_raw.startswith("data:"):
                done_t = clock.now()
                marks = {
                    "frame_t": frame_t,
                    "request_t": request_t,
                    "headers_t": headers_t,
                    "line_start_t": done_t,
                    "line_done_t": done_t,
                }
                data = json.loads(raw)
                content, comp_tok = _extract_completion_text(data)
                marks["_usage"] = _extract_usage_dict(data)  # type: ignore[assignment]
                return (self._parse_plan_content(content, frame=frame), content, comp_tok, marks)
            line_iter: Iterator[Any] = iter(raw.splitlines(keepends=True))
        else:
            line_iter = iter(resp)

        guard = StreamGuard()
        parser = LineActionParser(elements=getattr(frame, "atspi_elements", None))
        streamed_actions: List[Dict[str, Any]] = []
        first_token_t: Optional[float] = None
        last_line_done_t: Optional[float] = None
        cur_line_start_t: Optional[float] = None
        action_idx = 0
        halted_by_cb = False
        comp_tok: Optional[int] = None
        last_usage: Dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        for raw_line in line_iter:
            if is_stale():
                break
            line_str = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, (bytes, bytearray)) else str(raw_line)
            s = line_str.strip()
            if not s or not s.startswith("data:"):
                continue
            payload_str = s[5:].strip()
            if not payload_str or payload_str == "[DONE]":
                break
            try:
                ev = json.loads(payload_str)
            except Exception:
                continue
            if not isinstance(ev, dict):
                continue
            usage = ev.get("usage")
            if isinstance(usage, dict):
                last_usage = _extract_usage_dict(ev)
                if "completion_tokens" in usage:
                    try:
                        comp_tok = int(usage["completion_tokens"])
                    except Exception:
                        pass
            choices = ev.get("choices")
            if not isinstance(choices, list) or not choices:
                continue
            ch0 = choices[0] if isinstance(choices[0], dict) else {}
            delta = ch0.get("delta") if isinstance(ch0.get("delta"), dict) else {}
            piece = delta.get("content")
            if piece is None:
                continue
            piece_str = str(piece)
            if not piece_str:
                continue

            if "offset" in delta or "attempt" in delta:
                chunk: Any = StreamDelta(
                    piece_str,
                    offset=int(delta.get("offset") or 0),
                    attempt=int(delta.get("attempt") or 0),
                )
            else:
                chunk = piece_str

            safe_text = guard.feed(chunk)
            if guard.diverged is not None:
                break
            if not safe_text:
                continue

            now_t = clock.now()
            if first_token_t is None:
                first_token_t = now_t
            if cur_line_start_t is None and safe_text.strip():
                cur_line_start_t = now_t

            completed = parser.feed(safe_text)
            for act in completed:
                line_done_t = clock.now()
                last_line_done_t = line_done_t
                streamed_actions.append(act)
                if on_action is not None:
                    timing = telemetry.ActionTiming(
                        turn=turn,
                        index=action_idx,
                        command=str(act.get("_raw") or act.get("type") or ""),
                        frame_t=frame_t,
                        request_t=request_t,
                        headers_t=headers_t,
                        line_start_t=cur_line_start_t if cur_line_start_t is not None else now_t,
                        line_done_t=line_done_t,
                    )
                    action_idx += 1
                    if on_action(act, timing):
                        halted_by_cb = True
                        break
                cur_line_start_t = None
            if halted_by_cb:
                break
            if "\n" in safe_text and not completed:
                cur_line_start_t = None

        if not halted_by_cb and guard.diverged is None and not is_stale():
            tail_actions = parser.flush()
            for act in tail_actions:
                line_done_t = clock.now()
                last_line_done_t = line_done_t
                streamed_actions.append(act)
                if on_action is not None:
                    timing = telemetry.ActionTiming(
                        turn=turn,
                        index=action_idx,
                        command=str(act.get("_raw") or act.get("type") or ""),
                        frame_t=frame_t,
                        request_t=request_t,
                        headers_t=headers_t,
                        line_start_t=cur_line_start_t if cur_line_start_t is not None else line_done_t,
                        line_done_t=line_done_t,
                    )
                    action_idx += 1
                    if on_action(act, timing):
                        halted_by_cb = True
                        break

        full_text = guard.text
        done_t = last_line_done_t if last_line_done_t is not None else clock.now()
        marks = {
            "frame_t": frame_t,
            "request_t": request_t,
            "headers_t": headers_t,
            "line_start_t": first_token_t if first_token_t is not None else done_t,
            "line_done_t": done_t,
            "_usage": last_usage,
        }
        if streamed_actions:
            thought = " ".join(parser.prose[:2])[:140]
            plan: Dict[str, Any] = {
                "thought": thought,
                "actions": streamed_actions,
                "_streamed": True,
                "_executed_live": on_action is not None,
                "_halted": halted_by_cb,
            }
            if guard.diverged is not None:
                plan["_diverged"] = guard.diverged
            return (plan, full_text, comp_tok, marks)

        if guard.diverged is not None:
            return (
                {"thought": f"Stream diverged: {guard.diverged}", "actions": [], "_diverged": guard.diverged},
                full_text,
                comp_tok,
                marks,
            )

        # Fallback: model streamed a JSON object across SSE deltas!
        obj = _extract_json_obj(full_text)
        return (obj, full_text, comp_tok, marks)

    def _parse_plan_content(self, content: str, *, frame: ScreenFrame) -> Optional[Dict[str, Any]]:
        """Parse model completion text as JSON first, falling back to LineActionParser commands."""
        obj = _extract_json_obj(content)
        if obj is not None:
            if not isinstance(obj.get("actions"), list):
                norm = _normalize_action(obj)
                if str(norm.get("type") or "").strip().lower() in KNOWN_ACTION_TYPES:
                    return {"thought": str(obj.get("thought") or ""), "actions": [norm]}
            return obj
        parser = LineActionParser(elements=getattr(frame, "atspi_elements", None))
        acts = parser.feed(content) + parser.flush()
        if acts:
            return {
                "thought": " ".join(parser.prose[:2])[:140],
                "actions": acts,
            }
        return None

    def _call_vision_model(
        self,
        frame: ScreenFrame,
        user_goal: str,
        steer_notes: List[str],
        *,
        run_id: Optional[int] = None,
        stop_ev: Optional[threading.Event] = None,
        stream: Optional[bool] = None,
        on_action: Optional[Callable[[Dict[str, Any], telemetry.ActionTiming], bool]] = None,
        frame_t: Optional[float] = None,
        turn: Optional[int] = None,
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
        want_stream = self._streaming_enabled(stream)
        clock = self._telemetry.clock
        turn_num = self._step if turn is None else int(turn)
        sys_prompt = self._get_session_system_prompt()
        dom_elements = self._collect_frame_dom_elements(frame)
        atspi_els = getattr(frame, "atspi_elements", None) or []
        vlm_ocr_items: Optional[List[str]] = None
        if (
            self.cfg.get("attach_vlm_ocr", True)
            and getattr(frame, "jpeg_bytes", b"")
            and (len(atspi_els) + len(dom_elements)) < 12
        ):
            vlm_ocr_items = _extract_ocr_boxes(frame, max_items=10 if speed_tier == "fastest" else 24)
        ov_notes: Optional[List[str]] = None
        if callable(self._omnivision_reader):
            try:
                ov_raw = self._omnivision_reader()
                if ov_raw:
                    ov_notes = [str(x) for x in ov_raw][:2]
            except Exception:
                ov_notes = None
        cm = self._get_context_mgr()
        use_ctx_env = cm is not None and bool(self.cfg.get("use_context_envelope", True))
        clip_note: Optional[str] = None
        if self._last_copy_ran or _CLIPBOARD_GOAL_RE.search(user_goal or ""):
            aw_meta = getattr(frame, "active_window", None)
            sens_win = False
            if isinstance(aw_meta, dict) and context_manager is not None and callable(getattr(context_manager, "is_sensitive_window_meta", None)):
                try:
                    sens_win = bool(
                        self.cfg.get("privacy_mask", True)
                        and context_manager.is_sensitive_window_meta(
                            str(aw_meta.get("class") or ""),
                            str(aw_meta.get("title") or ""),
                        )
                    )
                except Exception:
                    sens_win = False
            try:
                cur_clip = _read_clipboard_text(sensitive_window=sens_win)
            except TypeError:
                cur_clip = _read_clipboard_text()
            if sens_win:
                clip_note = "[REDACTED BY PRIVACY SHIELD]"
            elif self._last_copy_ran:
                if cur_clip and cur_clip != self._pre_task_clipboard:
                    clip_note = f'"{cur_clip[:140]}" ({len(cur_clip)} chars) [UPDATED after copy]'
                else:
                    clip_note = (
                        f'"{cur_clip[:80]}" [UNCHANGED after copy — text was NOT selected! Retry with triple-click (clicks:3) or drag x1,y1->x2,y2, then Ctrl+c]'
                        if cur_clip
                        else "[EMPTY/UNCHANGED after copy — text was NOT selected! Retry with triple-click (clicks:3) or drag x1,y1->x2,y2, then Ctrl+c]"
                    )
            elif cur_clip:
                clip_note = f'"{cur_clip[:100]}" ({len(cur_clip)} chars)'

        if use_ctx_env:
            env = cm.capture_envelope(
                frame=frame,
                goal=user_goal,
                speed_tier=speed_tier,
                source_surface="awdive",
                include_elements=True,
                include_clipboard=False,
                run_id=int(run_id or self._run_id),
                step=self._step + 1,
                dom_elements=dom_elements,
                ocr_items=vlm_ocr_items,
                fresh=True,
            )
            ctx_lines, _budget_meta = cm.format_for_planner(
                env,
                user_goal=user_goal,
                step=self._step + 1,
                max_steps=max_steps,
                cursor_norm=getattr(frame, "cursor_norm", (500, 500)),
                delta_score=float(getattr(frame, "delta_score", 0.0) or 0.0),
                open_windows=getattr(frame, "open_windows", ()) or (),
                steer_notes=steer_notes,
                omnivision_notes=ov_notes or (),
                clipboard_note=clip_note,
                speed_tier=speed_tier,
            )
        else:
            ctx_lines = build_planner_context(
                frame,
                user_goal,
                step=self._step + 1,
                max_steps=max_steps,
                history=self._history,
                steer_notes=steer_notes,
                speed_tier=speed_tier,
                ocr_items=vlm_ocr_items,
                dom_elements=dom_elements,
                clipboard_note=clip_note,
                omnivision_notes=ov_notes,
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

        os_tier = model_router.read_os_tier()
        task_class, lat_budget_ms = model_router.classify_task_complexity(
            user_goal,
            mode=self._mode,
            has_frame=bool(getattr(frame, "jpeg_bytes", b"") or getattr(frame, "b64_jpeg", "")),
        )
        awzeal_cap: Optional[Dict[str, Any]] = None
        if "127.0.0.1:10000" in str(self._vision_url or "") or "localhost:10000" in str(self._vision_url or ""):
            awzeal_cap = model_router.probe_awzeal_capacity("http://127.0.0.1:10000")
        with self._lock:
            self._os_tier = os_tier
        candidates = self._resolve_vision_candidates(
            include_cooled=False,
            task_class=task_class,
            os_tier=os_tier,
            awzeal_cap=awzeal_cap,
        )
        pref_mode = str(getattr(self, "_preferred_model_route", "auto") or "auto")
        primary_candidate = candidates[0] if candidates else (self._vision_url, self._vision_model)

        errs: List[str] = []
        parsed: Optional[Dict[str, Any]] = None
        raw_fallback_text = ""

        if time.monotonic() >= self._vlm_cooldown_until and candidates:
            for cand_idx, (url, model) in enumerate(candidates):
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
                        "max_tokens": 180 if speed_tier == "fastest" else 420,
                        "chat_template_kwargs": {"enable_thinking": False},
                        "messages": self._build_session_messages(sys_prompt, user_content),
                    }
                    if use_prefix_cache:
                        payload["cache_prompt"] = True
                    if want_stream:
                        payload["stream"] = True
                    t0 = time.monotonic()
                    request_t = clock.now()
                    req = urllib.request.Request(
                        url,
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    ctx = _ssl_noverify() if url.startswith("https://") else None
                    t_lim = 14.0 if _is_local_priority_lane(url, model) else 16.0
                    try:
                        with urllib.request.urlopen(req, timeout=t_lim, context=ctx) as resp:
                            if want_stream:
                                obj, content, comp_tok, marks = self._consume_sse_or_json_response(
                                    resp,
                                    frame=frame,
                                    clock=clock,
                                    frame_t=frame_t,
                                    request_t=request_t,
                                    turn=turn_num,
                                    is_stale=_is_stale,
                                    on_action=on_action,
                                )
                                usage_d = dict(marks.pop("_usage", None) or {})
                                if not usage_d and comp_tok is not None:
                                    usage_d = {"prompt_tokens": 0, "completion_tokens": int(comp_tok), "total_tokens": int(comp_tok)}
                            else:
                                headers_t = clock.now()
                                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                                done_t = clock.now()
                                marks = {
                                    "frame_t": frame_t,
                                    "request_t": request_t,
                                    "headers_t": headers_t,
                                    "line_start_t": done_t,
                                    "line_done_t": done_t,
                                }
                                content, comp_tok = _extract_completion_text(data)
                                usage_d = _extract_usage_dict(data)
                                obj = self._parse_plan_content(content, frame=frame) if content.strip() else None
                        if _is_stale():
                            return {"thought": "", "actions": []}
                        lat_ms = round((time.monotonic() - t0) * 1000.0, 1)
                        self._usage_tracker.record(
                            model,
                            url,
                            os_tier,
                            prompt_tokens=int(usage_d.get("prompt_tokens") or 0),
                            completion_tokens=int(usage_d.get("completion_tokens") or 0),
                            total_tokens=int(usage_d.get("total_tokens") or 0),
                            ok=bool(content.strip() and comp_tok != 0 and obj is not None),
                            latency_ms=lat_ms,
                        )
                        if not content.strip() or comp_tok == 0:
                            if use_multi and attempt_idx == 0:
                                self._single_image_urls.add(url)
                                continue
                            self._demote_lane(url, model, cooldown_s=LANE_COOLDOWN_S)
                            errs.append(f"{model}: empty completion (tokens={comp_tok})")
                            break
                        if obj is not None:
                            parsed = obj
                            self._last_call_marks = marks
                            self._record_lane_success(url, model, lat_ms)
                            session_assistant_obj = {k: v for k, v in obj.items() if not str(k).startswith("_")}
                            self._record_session_turn(
                                user_text,
                                json.dumps(session_assistant_obj, separators=(",", ":")),
                                run_id=run_id,
                                stop_ev=stop_ev,
                            )
                            used_fb = bool(cand_idx > 0 or (url, model) != primary_candidate)
                            route_doc = model_router.build_model_route(
                                task_class=task_class,
                                os_tier=os_tier,
                                selected_model=model,
                                selected_endpoint=url,
                                fallback_chain=candidates,
                                reason=f"{task_class}:{os_tier}" + (":failover" if used_fb else ""),
                                fallback_used=used_fb,
                                latency_budget_ms=lat_budget_ms,
                                preference=pref_mode,
                            )
                            with self._lock:
                                if not _is_stale():
                                    self._vision_url, self._vision_model = url, model
                                    self._last_latency_ms = lat_ms
                                    self._vlm_cooldown_until = 0.0
                                    self._last_model_route = route_doc
                            break
                        if not raw_fallback_text:
                            raw_fallback_text = content.strip()
                        errs.append(f"{model}: non-JSON response")
                        break
                    except urllib.error.HTTPError as exc:
                        self._usage_tracker.record(model, url, os_tier, ok=False, latency_ms=round((time.monotonic() - t0) * 1000.0, 1))
                        if use_multi and attempt_idx == 0 and exc.code < 500:
                            self._single_image_urls.add(url)
                            continue
                        if exc.code >= 500:
                            self._demote_lane(url, model, cooldown_s=LANE_COOLDOWN_S)
                        errs.append(f"{model}: {exc}")
                        break
                    except Exception as exc:
                        self._usage_tracker.record(model, url, os_tier, ok=False, latency_ms=round((time.monotonic() - t0) * 1000.0, 1))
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
            ocr_items = vlm_ocr_items if vlm_ocr_items is not None else _extract_ocr_boxes(frame, max_items=45)
            if use_ctx_env:
                ocr_env = cm.capture_envelope(
                    frame=frame,
                    goal=user_goal,
                    speed_tier=speed_tier,
                    source_surface="awdive",
                    include_elements=True,
                    include_clipboard=False,
                    run_id=int(run_id or self._run_id),
                    step=self._step + 1,
                    dom_elements=dom_elements,
                    ocr_items=ocr_items,
                    fresh=True,
                )
                ocr_ctx_lines, _ = cm.format_for_planner(
                    ocr_env,
                    user_goal=user_goal,
                    step=self._step + 1,
                    max_steps=max_steps,
                    cursor_norm=getattr(frame, "cursor_norm", (500, 500)),
                    delta_score=float(getattr(frame, "delta_score", 0.0) or 0.0),
                    open_windows=getattr(frame, "open_windows", ()) or (),
                    steer_notes=steer_notes,
                    omnivision_notes=ov_notes or (),
                    clipboard_note=clip_note,
                    speed_tier=speed_tier,
                )
            else:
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
                    clipboard_note=clip_note,
                    omnivision_notes=ov_notes,
                )
            ocr_user_text = "\n".join(ocr_ctx_lines)
            text_payload: Dict[str, Any] = {
                "temperature": 0.1,
                "max_tokens": 300 if speed_tier == "fastest" else 420,
                "chat_template_kwargs": {"enable_thinking": False},
                "messages": self._build_session_messages(sys_prompt, ocr_user_text),
            }
            if use_prefix_cache:
                text_payload["cache_prompt"] = True
            for url, model in self._resolve_fallback_candidates():
                if _is_stale():
                    return {"thought": "", "actions": []}
                text_payload["model"] = model
                t0 = time.monotonic()
                request_t = clock.now()
                req = urllib.request.Request(
                    url,
                    data=json.dumps(text_payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                ctx = _ssl_noverify() if url.startswith("https://") else None
                try:
                    with urllib.request.urlopen(req, timeout=28.0, context=ctx) as resp:
                        headers_t = clock.now()
                        data = json.loads(resp.read().decode("utf-8", errors="replace"))
                        done_t = clock.now()
                    if _is_stale():
                        return {"thought": "", "actions": []}
                    lat_ms = round((time.monotonic() - t0) * 1000.0, 1)
                    content, comp_tok = _extract_completion_text(data)
                    usage_d = _extract_usage_dict(data)
                    self._usage_tracker.record(
                        f"{model}+ocr",
                        url,
                        os_tier,
                        prompt_tokens=usage_d["prompt_tokens"],
                        completion_tokens=usage_d["completion_tokens"],
                        total_tokens=usage_d["total_tokens"],
                        ok=bool(content.strip() and comp_tok != 0),
                        latency_ms=lat_ms,
                    )
                    if not content.strip() or comp_tok == 0:
                        errs.append(f"{model}+ocr: empty completion (tokens={comp_tok})")
                        continue
                    obj = self._parse_plan_content(content, frame=frame)
                    if obj is not None:
                        parsed = obj
                        self._last_call_marks = {
                            "frame_t": frame_t,
                            "request_t": request_t,
                            "headers_t": headers_t,
                            "line_start_t": done_t,
                            "line_done_t": done_t,
                        }
                        self._record_lane_success(url, f"{model}+ocr", lat_ms)
                        self._record_session_turn(
                            ocr_user_text,
                            json.dumps(obj, separators=(",", ":")),
                            run_id=run_id,
                            stop_ev=stop_ev,
                        )
                        fb_route = model_router.build_model_route(
                            task_class=task_class,
                            os_tier=os_tier,
                            selected_model=f"{model}+ocr",
                            selected_endpoint=url,
                            fallback_chain=candidates,
                            reason="structured_ocr_fallback",
                            fallback_used=True,
                            latency_budget_ms=lat_budget_ms,
                            preference=pref_mode,
                        )
                        with self._lock:
                            if not _is_stale():
                                self._vision_url, self._vision_model = url, f"{model}+ocr"
                                self._last_latency_ms = lat_ms
                                self._last_model_route = fb_route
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

    @staticmethod
    def _format_action_command(act: Dict[str, Any]) -> str:
        raw = str(act.get("_raw") or "").strip()
        if raw:
            return raw
        kind = str(act.get("type") or "unknown").strip().lower()
        if kind == "click":
            return f"click {act.get('x', '')} {act.get('y', '')} {act.get('button', 'left')}".strip()
        if kind in ("el_press", "el_focus"):
            verb = "focus" if kind == "el_focus" else "press"
            return f"{verb} #{act.get('el') or act.get('el_id') or act.get('id') or 0}"
        if kind == "el_type":
            return f'type #{act.get("el") or act.get("el_id") or act.get("id") or 0} {str(act.get("text") or "")[:32]!r}'
        if kind == "type":
            return f'type {str(act.get("text") or "")[:32]!r}'
        if kind == "key":
            return f"press {act.get('keys') or act.get('key') or ''}"
        if kind == "scroll":
            return f"scroll dy={act.get('dy', 0)} dx={act.get('dx', 0)}"
        if kind == "open_app":
            return f"open {act.get('command') or ''}"
        if kind == "done":
            return f'done "{str(act.get("summary") or "Done")[:40]}"'
        return kind

    @staticmethod
    def _resolve_target_element(act: Dict[str, Any], frame: Optional[ScreenFrame]) -> Optional[Dict[str, Any]]:
        """Resolve AT-SPI / element metadata dict for element-targeted actions (for safety gate risk floor)."""
        for key in ("target_element", "element"):
            val = act.get(key)
            if isinstance(val, dict):
                return val
        raw_id = act.get("el") if act.get("el") is not None else act.get("el_id")
        if raw_id is None and str(act.get("type") or "").startswith("el_"):
            raw_id = act.get("id")
        if raw_id is None:
            return None
        try:
            el_id = int(raw_id)
        except (TypeError, ValueError):
            return None
        if el_id <= 0:
            return None
        atspi_mod = _get_atspi_tree()
        if atspi_mod is not None and callable(getattr(atspi_mod, "get_element_by_id", None)):
            try:
                found = atspi_mod.get_element_by_id(el_id)
                if isinstance(found, dict):
                    return found
            except Exception:
                pass
        elems = getattr(frame, "atspi_elements", None) if frame is not None else None
        if isinstance(elems, (list, tuple)):
            for idx, item in enumerate(elems, start=1):
                if not isinstance(item, dict):
                    continue
                item_id = item.get("id")
                if item_id == el_id or (item_id is None and idx == el_id):
                    return item
        return None

    def _evaluate_safety(
        self,
        act: Dict[str, Any],
        frame: Optional[ScreenFrame],
    ) -> Tuple[str, str, str]:
        """Evaluate an action through safety_gate.evaluate_action (duck-typed) with fail-closed fallback.

        Returns `(decision, reason, rule)` where `decision` is `"allow"`, `"confirm"`, or `"deny"`.
        """
        confirmations_enabled = bool(self.cfg.get("require_confirm_high_risk", True))
        target_el = self._resolve_target_element(act, frame)
        resolved_tier = str(
            act.get("os_tier")
            or act.get("tier")
            or getattr(self, "_os_tier", None)
            or model_router.read_os_tier()
        ).strip().lower()
        sg = _get_safety_gate()
        eval_fn = getattr(sg, "evaluate_action", None) if sg is not None else None
        if callable(eval_fn):
            try:
                verdict = eval_fn(
                    act,
                    target_element=target_el,
                    confirmations_enabled=confirmations_enabled,
                    os_tier=resolved_tier,
                )
            except TypeError:
                try:
                    verdict = eval_fn(
                        act,
                        target_element=target_el,
                        confirmations_enabled=confirmations_enabled,
                    )
                except TypeError:
                    verdict = eval_fn(act, target_element=target_el)
            if isinstance(verdict, dict):
                decision = str(verdict.get("decision") or verdict.get("action") or "allow").strip().lower()
                reason = str(verdict.get("reason") or "")
                rule = str(verdict.get("rule") or "")
            else:
                decision = str(
                    getattr(verdict, "decision", None)
                    or getattr(verdict, "action", None)
                    or "allow"
                ).strip().lower()
                reason = str(getattr(verdict, "reason", "") or "")
                rule = str(getattr(verdict, "rule", "") or "")
            if decision in ("allow", "confirm", "deny"):
                return (decision, reason, rule)

        # Fallback if safety_gate module is not loaded: enforce Tier 1 hard-deny first (never bypassed!)
        kind = str(act.get("type") or "").strip().lower()
        if kind in ("type", "el_type", "open_app"):
            txt = str(act.get("text") or act.get("command") or "")
            if _INLINE_HARD_DENY_RE.search(txt):
                return ("deny", f"Dangerous shell command blocked: {txt[:64]}", "hard_deny_shell")
        if confirmations_enabled:
            risk_reason = is_high_risk_action(act)
            if risk_reason:
                return ("confirm", risk_reason, "high_risk_fallback")
        return ("allow", "", "")

    def execute_instant(
        self,
        command: str,
        *,
        active_app: str = "",
        frame: Optional[ScreenFrame] = None,
    ) -> Dict[str, Any]:
        """Execute a 0-ms Instant Grammar or `awxr` spatial command with 0 LLM calls."""
        ig = _get_instant_grammar()
        match_fn = getattr(ig, "match_instant_command", None) if ig is not None else None
        now_mono = time.monotonic()
        app_name = str(active_app or "").strip()
        if not app_name and frame is not None:
            aw = getattr(frame, "active_window", None)
            if isinstance(aw, dict):
                app_name = str(aw.get("class") or aw.get("title") or "").strip()

        match = None
        if callable(match_fn):
            try:
                match = match_fn(
                    command,
                    active_app=app_name,
                    last_scroll=self._last_scroll,
                    now=now_mono,
                )
            except TypeError:
                match = match_fn(command, active_app=app_name)

        if match is None:
            xr_res = _try_awxr_spatial_command(command)
            if xr_res is not None:
                reply_txt = str(xr_res.get("reply") or xr_res.get("action") or command).strip()
                with self._lock:
                    self._status_text = reply_txt[:90]
                self._emit_state()
                return {
                    "ok": True,
                    "matched": True,
                    "source": "awxr",
                    "action": str(xr_res.get("action") or ""),
                    "route": str(xr_res.get("route") or "awxr"),
                    "summary": reply_txt,
                    "reply": reply_txt,
                    "results": [reply_txt],
                    "denied": False,
                    "cancelled": False,
                    "reason": "",
                    "records": [],
                    "awxr": xr_res,
                }
            if not callable(match_fn):
                return {"ok": False, "matched": False, "error": "instant_grammar unavailable"}
            return {"ok": False, "matched": False}

        actions = getattr(match, "actions", None)
        if actions is None and isinstance(match, dict):
            actions = match.get("actions")
        actions_list = list(actions or [])
        summary_txt = str(
            getattr(match, "summary", None)
            if not isinstance(match, dict)
            else match.get("summary")
            or command
        )
        is_scroll = bool(
            getattr(match, "is_scroll", False)
            if not isinstance(match, dict)
            else match.get("is_scroll", False)
        )
        scroll_dy = float(
            getattr(match, "scroll_dy", 0.0)
            if not isinstance(match, dict)
            else match.get("scroll_dy", 0.0)
        )

        # Ensure stop event is clear for direct instant calls when idle
        direct_ev = threading.Event()
        clock = self._telemetry.clock
        results: List[str] = []
        denied = False
        cancelled = False
        reason = ""
        records: List[Dict[str, Any]] = []

        for idx, act in enumerate(actions_list):
            if not isinstance(act, dict):
                continue
            t0 = clock.now()
            timing = telemetry.ActionTiming(
                turn=self._step,
                index=idx,
                command=self._format_action_command(act),
                frame_t=t0,
                request_t=t0,
                headers_t=t0,
                line_start_t=t0,
                line_done_t=t0,
                extra={"instant": True, "source": "instant_grammar"},
            )
            res_summary, should_stop = self._exec_action(
                act,
                frame,
                stop_ev=direct_ev,
                timing=timing,
            )
            results.append(res_summary)
            recs = self._telemetry.get_records()
            if recs:
                records.append(recs[-1])
            if res_summary.startswith("denied:"):
                denied = True
                reason = res_summary
                break
            if res_summary.startswith("cancelled:") or should_stop:
                cancelled = True
                reason = res_summary
                break

        if is_scroll and not denied and not cancelled:
            self._last_scroll = (time.monotonic(), scroll_dy)

        return {
            "ok": not (denied or cancelled),
            "matched": True,
            "summary": summary_txt,
            "results": results,
            "denied": denied,
            "cancelled": cancelled,
            "reason": reason,
            "records": records,
        }

    def _exec_action(
        self,
        act: Dict[str, Any],
        frame: Optional[ScreenFrame],
        *,
        run_id: Optional[int] = None,
        stop_ev: Optional[threading.Event] = None,
        timing: Optional[telemetry.ActionTiming] = None,
    ) -> Tuple[str, bool]:
        """Execute a single action. Returns (summary_str, should_finish)."""
        ev = stop_ev or self._stop_ev
        if ev.is_set() or (run_id is not None and not self._is_run_current(run_id, ev)):
            return ("stale", True)
        act = _normalize_action(act)
        kind = str(act.get("type") or "").strip().lower()
        speed = str(self.cfg.get("cursor_speed") or "fast")
        thresh = int(self.cfg.get("takeover_threshold_px") or 22)

        clock = self._telemetry.clock
        t_exec_start = clock.now()
        if timing is None:
            idx = self._action_index
            self._action_index += 1
            timing = telemetry.ActionTiming(
                turn=self._step,
                index=idx,
                command=self._format_action_command(act),
                line_done_t=t_exec_start,
            )
        else:
            if not timing.command:
                timing.command = self._format_action_command(act)
            if timing.line_done_t is None:
                timing.line_done_t = t_exec_start

        cm = self._get_context_mgr()
        ledger_idx: Optional[int] = None
        if cm is not None and hasattr(cm, "ledger"):
            try:
                aw_pre = getattr(frame, "active_window", None) if frame is not None else None
                pre_state = {
                    "workspace": str((aw_pre or {}).get("workspace") or "") if isinstance(aw_pre, dict) else "",
                    "app_class": str((aw_pre or {}).get("class") or "") if isinstance(aw_pre, dict) else "",
                    "title": str((aw_pre or {}).get("title") or "")[:80] if isinstance(aw_pre, dict) else "",
                }
                ledger_idx = cm.ledger.record_pre(
                    act,
                    run_id=int(run_id or self._run_id),
                    step=self._step,
                    pre_state=pre_state,
                )
            except Exception:
                ledger_idx = None

        def _finish(
            summary: str,
            should_finish: bool,
            *,
            status: str = "ok",
            extra: Optional[Dict[str, Any]] = None,
        ) -> Tuple[str, bool]:
            timing.dispatched_t = clock.now()
            self._last_action_timing = timing
            self._telemetry.log_action(
                timing,
                mode=self._mode,
                goal=self._goal,
                summary=summary,
                status=status,
                extra=extra,
            )
            if ledger_idx is not None and cm is not None and hasattr(cm, "ledger"):
                try:
                    cm.ledger.finalize_post(ledger_idx, status=status, summary=summary)
                except Exception:
                    pass
            return (summary, should_finish)

        # In Guide mode, silently block mutating actions
        if self._mode == "guide" and kind not in GUIDE_ALLOWED_ACTIONS:
            return _finish(f"guide-skipped {kind}", False, status="skipped")

        # In Background mode (pointer-free AT-SPI), refuse raw pointer/keyboard injection!
        if self._mode == "background" and kind not in BACKGROUND_ALLOWED_ACTIONS:
            return _finish(
                f"background-refused {kind}: pointer/keyboard injection disabled in background mode",
                False,
                status="refused",
                extra={"background_refused": True},
            )

        # Check physical mouse takeover before acting (drive mode only)
        if (
            self._mode == "drive"
            and kind in ("click", "move", "drag", "scroll")
            and self.input.check_physical_takeover(thresh)
        ):
            if run_id is None or self._is_run_current(run_id, ev):
                self.stop(reason="Paused — You moved the mouse (Takeover)", paused_takeover=True)
            return _finish("takeover", True, status="takeover")

        # 3-Tier Safety Gate evaluation (Tier 1 Hard Deny, Tier 2 Always Confirm, Tier 3 Element-Name Floor)
        decision, risk_reason, rule_name = self._evaluate_safety(act, frame)
        if decision == "deny":
            deny_msg = risk_reason or f"Action blocked by safety gate ({rule_name or kind})"
            if run_id is None or self._is_run_current(run_id, ev):
                self.stop(reason=f"Blocked (safety): {deny_msg[:68]}")
            return _finish(
                f"denied: {deny_msg}",
                True,
                status="denied",
                extra={"safety_decision": "deny", "safety_rule": rule_name},
            )

        if decision == "confirm":
            confirm_reason = risk_reason or f"High-impact action requires confirmation ({kind})"
            ok = self._wait_high_risk_confirm(act, confirm_reason)
            if not ok or ev.is_set() or (run_id is not None and not self._is_run_current(run_id, ev)):
                if run_id is None or self._is_run_current(run_id, ev):
                    self.stop(reason="Cancelled high-impact action")
                return _finish(
                    f"cancelled: {confirm_reason}",
                    True,
                    status="cancelled",
                    extra={"safety_decision": "confirm", "safety_rule": rule_name},
                )
            with self._lock:
                if run_id is not None and run_id != self._run_id:
                    return ("stale", True)
                self._phase = "acting"
                self._status_text = f"Approved · Executing {kind}"
            self._emit_state()

        # In dry-run mode, log without injecting OS or AT-SPI actions
        if self._mode == "dry-run" and kind not in GUIDE_ALLOWED_ACTIONS:
            return _finish(f"dry-run {kind}", False, status="dry_run")

        if kind == "annotate":
            shapes = act.get("shapes") if isinstance(act.get("shapes"), list) else []
            norm_shapes = []
            logical_w = int(getattr(frame, "logical_w", 1920) or 1920) if frame is not None else 1920
            logical_h = int(getattr(frame, "logical_h", 1200) or 1200) if frame is not None else 1200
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
                    item["lw"] = max(12, int(round(float(sh["w"]) * logical_w / 1000.0)))
                    item["lh"] = max(12, int(round(float(sh["h"]) * logical_h / 1000.0)))
                norm_shapes.append(item)
            if self.on_annotations:
                self.on_annotations(norm_shapes)
            return _finish(f"annotate({len(norm_shapes)} shapes)", False)

        if kind == "clear_annotations":
            if self.on_annotations:
                self.on_annotations([])
            return _finish("clear_annotations", False)

        if kind == "os_control":
            # Safety gate already passed above (with confirmations resolved if any)
            res = os_control.execute_os_control(
                act,
                engine=self,
                os_tier=getattr(self, "_os_tier", None),
                confirmations_enabled=False,
            )
            spoken = str(res.get("spoken_reply") or res.get("control_id") or "OS control")
            if res.get("ok"):
                with self._lock:
                    self._status_text = spoken[:90]
                    self._last_os_spoken = spoken
                return _finish(f"os_control({res.get('control_id')}: {spoken[:48]})", False, status="ok", extra={"os_control": res})
            err_s = str(res.get("error") or res.get("reason") or "failed")
            with self._lock:
                self._last_os_spoken = spoken if spoken and spoken != "OS control" else err_s
            return _finish(f"os_control({res.get('control_id')} failed: {err_s[:48]})", False, status="error", extra={"os_control": res})

        if kind in ("el_press", "el_type", "el_focus"):
            raw_el = act.get("el") if act.get("el") is not None else (act.get("el_id") or act.get("id") or 0)
            try:
                el_id = int(raw_el)
            except (TypeError, ValueError):
                el_id = 0
            op = {"el_press": "press", "el_type": "type", "el_focus": "focus"}[kind]
            txt = str(act.get("text") or "")
            atspi_mod = _get_atspi_tree()
            invoke_fn = getattr(atspi_mod, "invoke_element", None) if atspi_mod is not None else None
            if not callable(invoke_fn) or el_id <= 0:
                return _finish(
                    f"{kind}(#{el_id} unavailable)",
                    False,
                    status="error",
                    extra={"el": el_id, "op": op},
                )
            try:
                res = invoke_fn(el_id, op=op, text=txt)
            except TypeError:
                res = invoke_fn(el_id, op, txt)
            except Exception as exc:
                res = {"ok": False, "error": str(exc)}
            ok_flag = bool(isinstance(res, dict) and res.get("ok"))
            if ok_flag:
                detail = f" {txt[:24]!r}" if op == "type" else ""
                return _finish(
                    f"{kind}(#{el_id}{detail} ok)",
                    False,
                    status="ok",
                    extra={"el": el_id, "op": op},
                )
            err_msg = str(res.get("error") if isinstance(res, dict) else "failed")
            return _finish(
                f"{kind}(#{el_id} failed: {err_msg})",
                False,
                status="error",
                extra={"el": el_id, "op": op, "error": err_msg},
            )

        if kind == "click":
            cursor_fallback = getattr(frame, "cursor_norm", (500, 500)) if frame is not None else (500, 500)
            raw_x = act.get("x")
            raw_y = act.get("y")
            nx = float(cursor_fallback[0] if raw_x is None else raw_x)
            ny = float(cursor_fallback[1] if raw_y is None else raw_y)
            refined_tag = ""
            grounder_attempted = False
            grounder_succeeded = False
            if frame is not None and self._should_refine_click(act):
                grounder_attempted = True
                refined = self._refine_click_with_grounder(act, frame)
                if refined is not None:
                    nx, ny = refined
                    refined_tag = " [grounded]"
                    grounder_succeeded = True
            if (
                frame is not None
                and not grounder_succeeded
                and self._should_omnivision_fallback(act, grounder_failed=grounder_attempted)
            ):
                ov_hit = self._refine_click_with_omnivision(act, frame)
                if ov_hit is not None:
                    nx, ny, ov_tier = ov_hit
                    refined_tag = f" [omnivision:{ov_tier}]"
            lx, ly = self.input.norm_to_logical(nx, ny)
            btn = str(act.get("button") or "left").lower()
            clicks = int(act.get("clicks") or 1)
            label = str(act.get("label") or "")
            if self.on_ripple:
                self.on_ripple(lx, ly, label)
            ok = self.input.click(lx, ly, button=btn, clicks=clicks, speed=speed, takeover_threshold_px=thresh)
            if not ok:
                self.stop(reason="Paused — You moved the mouse (Takeover)", paused_takeover=True)
                return _finish("takeover", True, status="takeover")
            return _finish(f"click({btn}x{clicks} @{lx},{ly} {label}{refined_tag})", False)

        if kind == "move":
            lx, ly = self.input.norm_to_logical(float(act.get("x", 500)), float(act.get("y", 500)))
            ok, _ = self.input.move_smooth(lx, ly, speed=speed, takeover_threshold_px=thresh)
            if not ok:
                self.stop(reason="Paused — You moved the mouse (Takeover)", paused_takeover=True)
                return _finish("takeover", True, status="takeover")
            return _finish(f"move(@{lx},{ly})", False)

        if kind == "drag":
            x1, y1 = self.input.norm_to_logical(float(act.get("x1", 500)), float(act.get("y1", 500)))
            x2, y2 = self.input.norm_to_logical(float(act.get("x2", 500)), float(act.get("y2", 500)))
            ok = self.input.drag(x1, y1, x2, y2, speed="smooth", takeover_threshold_px=thresh)
            if not ok:
                self.stop(reason="Paused — You moved the mouse (Takeover)", paused_takeover=True)
                return _finish("takeover", True, status="takeover")
            return _finish(f"drag({x1},{y1}->{x2},{y2})", False)

        if kind == "scroll":
            cursor_fallback = getattr(frame, "cursor_norm", (500, 500)) if frame is not None else (500, 500)
            sx = float(cursor_fallback[0] if act.get("x") is None else act.get("x"))
            sy = float(cursor_fallback[1] if act.get("y") is None else act.get("y"))
            lx, ly = self.input.norm_to_logical(sx, sy)
            dy = float(act.get("dy", 3))
            dx = float(act.get("dx", 0))
            ok = self.input.scroll(lx, ly, dy=dy, dx=dx, speed=speed)
            if not ok:
                self.stop(reason="Paused — You moved the mouse (Takeover)", paused_takeover=True)
                return _finish("takeover", True, status="takeover")
            self._last_scroll = (time.monotonic(), dy)
            return _finish(f"scroll(dy={dy},dx={dx})", False)

        if kind == "type":
            txt = str(act.get("text") or "")
            submit = bool(act.get("submit", False))
            self.input.type_text(txt, submit=submit)
            return _finish(f"type({txt[:32]!r}, submit={submit})", False)

        if kind == "key":
            combo = str(act.get("keys") or act.get("key") or "")
            self.input.press_key_combo(combo)
            norm_combo = combo.strip().lower().replace(" ", "")
            if norm_combo in ("ctrl+c", "control+c", "ctrl+shift+c", "control+shift+c"):
                self._last_copy_ran = True
                time.sleep(0.08)
            return _finish(f"key({combo})", False)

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
                return _finish(f"open_app({cmd})", False)
            return _finish("open_app(empty)", False)

        if kind == "workspace":
            num = str(act.get("num") or "1")
            if num.isdigit():
                hyprctl("dispatch", "workspace", num)
                time.sleep(0.18)
                return _finish(f"workspace({num})", False)
            return _finish("workspace(invalid)", False)

        if kind == "wait":
            ms_val = max(50, min(4000, int(act.get("ms") or 350)))
            ev.wait(ms_val / 1000.0)
            return _finish(f"wait({ms_val}ms)", False)

        if kind == "say":
            txt = str(act.get("text") or "").strip()
            if txt and self.on_speak and self.cfg.get("voice_feedback", True):
                self.on_speak(txt)
            return _finish(f"say({txt[:48]})", False)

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
            return _finish(f"done: {summary}", True)

        return _finish(f"unknown({kind})", False, status="unknown")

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

    def _try_awxr_spatial_fast_path(
        self,
        goal_snapshot: str,
        *,
        run_id: int,
        stop_ev: threading.Event,
    ) -> bool:
        """Attempt <5ms `awxr` spatial/a11y/Jutsu command match before screen-capture or LLM calls.

        Returns True when handled (0 LLM calls), surfacing `reply` in `status_text`.
        """
        if self._mode == "guide":
            return False
        xr_res = _try_awxr_spatial_command(goal_snapshot)
        if xr_res is None:
            return False
        reply_txt = str(xr_res.get("reply") or xr_res.get("action") or goal_snapshot).strip()
        silent = bool(xr_res.get("silent", False))
        with self._lock:
            if stop_ev.is_set() or run_id != self._run_id:
                return True
            self._history.append(f"awxr: {reply_txt[:120]}")
            self._step += 1
            self._phase = "done"
            self._status_text = reply_txt[:90]
        if not silent and self.on_speak and self.cfg.get("voice_feedback", True):
            self.on_speak(reply_txt)
        self._emit_state()
        return True

    def _try_instant_fast_path(
        self,
        goal_snapshot: str,
        frame: Optional[ScreenFrame],
        *,
        run_id: int,
        stop_ev: threading.Event,
    ) -> bool:
        """Attempt <1ms Instant Command Grammar match before any screen-capture or LLM call.

        Returns True if the command was matched and handled (0 LLM calls, 0 screenshot tax).
        """
        # Check instant grammar before rejecting guide mode: deterministic OS control works even in guide mode!
        ig = _get_instant_grammar()
        match_fn = getattr(ig, "match_instant_command", None) if ig is not None else None
        match = None
        if callable(match_fn):
            aw = getattr(frame, "active_window", None) if frame is not None else None
            if not isinstance(aw, dict):
                try:
                    from .wayland_input import hypr_batch_snapshot
                    snap = hypr_batch_snapshot(timeout_s=0.12)
                    if isinstance(snap, dict) and isinstance(snap.get("activewindow"), dict):
                        aw = snap["activewindow"]
                except Exception:
                    aw = None
            active_app = str(aw.get("class") or aw.get("title") or "").strip() if isinstance(aw, dict) else ""
            try:
                match = match_fn(
                    goal_snapshot,
                    active_app=active_app,
                    last_scroll=self._last_scroll,
                    now=time.monotonic(),
                )
            except TypeError:
                match = match_fn(goal_snapshot, active_app=active_app)
            except Exception:
                match = None
        if self._mode == "guide":
            acts_check = getattr(match, "actions", None) or []
            if not any(isinstance(a, dict) and str(a.get("type") or "").lower() == "os_control" for a in acts_check):
                return False
        if match is None:
            return self._try_awxr_spatial_fast_path(goal_snapshot, run_id=run_id, stop_ev=stop_ev)

        actions = getattr(match, "actions", None)
        if actions is None and isinstance(match, dict):
            actions = match.get("actions")
        actions_list = list(actions or [])
        summary_txt = str(
            getattr(match, "summary", None)
            if not isinstance(match, dict)
            else match.get("summary")
            or goal_snapshot
        )
        is_scroll = bool(
            getattr(match, "is_scroll", False)
            if not isinstance(match, dict)
            else match.get("is_scroll", False)
        )
        scroll_dy = float(
            getattr(match, "scroll_dy", 0.0)
            if not isinstance(match, dict)
            else match.get("scroll_dy", 0.0)
        )

        with self._lock:
            if stop_ev.is_set() or run_id != self._run_id:
                return True
            self._phase = "acting"
            self._last_os_spoken = ""
            self._status_text = f"Instant · {summary_txt[:72]}"
        self._emit_state()

        clock = self._telemetry.clock
        stopped_early = False
        for idx, act in enumerate(actions_list):
            if not self._is_run_current(run_id, stop_ev):
                return True
            if not isinstance(act, dict):
                continue
            t0 = clock.now()
            timing = telemetry.ActionTiming(
                turn=self._step,
                index=idx,
                command=self._format_action_command(act),
                frame_t=t0,
                request_t=t0,
                headers_t=t0,
                line_start_t=t0,
                line_done_t=t0,
                extra={"instant": True, "source": "instant_grammar"},
            )
            res_summary, should_stop = self._exec_action(
                act,
                frame,
                run_id=run_id,
                stop_ev=stop_ev,
                timing=timing,
            )
            if not self._is_run_current(run_id, stop_ev) and res_summary == "stale":
                return True
            with self._lock:
                if run_id == self._run_id:
                    self._history.append(res_summary)
            if should_stop:
                stopped_early = True
                break

        if is_scroll and not stopped_early:
            self._last_scroll = (time.monotonic(), scroll_dy)

        if not stopped_early and self._is_run_current(run_id, stop_ev):
            has_os_ctl = any(
                isinstance(a, dict) and str(a.get("type") or "").lower() == "os_control"
                for a in actions_list
            )
            os_spoken = str(getattr(self, "_last_os_spoken", "") or "")
            final_txt = os_spoken if (has_os_ctl and os_spoken) else summary_txt
            with self._lock:
                if not stop_ev.is_set() and run_id == self._run_id:
                    self._step += 1
                    self._phase = "done"
                    self._status_text = final_txt[:90]
            if self.on_speak and self.cfg.get("voice_feedback", True):
                self.on_speak(final_txt)
            self._emit_state()
        return True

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
        tid = threading.get_ident()
        added_tid = False
        if getattr(self, "_test_runner_active", False):
            with _TEST_WORKER_TIDS_LOCK:
                _TEST_WORKER_TIDS.add(tid)
                added_tid = True
        try:
            if self._mode != "background":
                self.input.connect()
                self.input.reset_takeover()
            if _CLIPBOARD_GOAL_RE.search(self._goal or ""):
                self._pre_task_clipboard = _read_clipboard_text()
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

                # 0-ms Instant Command Grammar + awxr spatial fast-path BEFORE screen capture (zero grim/VLM tax!)
                if self._step == 0 and not steer:
                    cached_fr = getattr(self.stream, "_latest", None)
                    if self._try_instant_fast_path(goal_snapshot, cached_fr, run_id=run_id, stop_ev=stop_ev):
                        return

                frame = self.stream.get_latest(max_age_s=0.45)
                if not self._is_run_current(run_id, stop_ev):
                    return
                if frame is None:
                    if self._is_run_current(run_id, stop_ev):
                        self.stop(reason="Screen capture unavailable")
                    return

                clock = self._telemetry.clock
                now_t = clock.now()
                frame_age_s = max(0.0, min(2.0, time.time() - float(getattr(frame, "ts", time.time()) or time.time())))
                frame_t = max(0.0, now_t - frame_age_s)

                # Post-action verification: update app_response_t and ActionLedger on next live frame
                dirty_pct = getattr(frame, "dirty_pct", None)
                delta_score = float(getattr(frame, "delta_score", 0.0) or 0.0)
                if self._last_action_timing is not None and self._last_action_timing.app_response_t is None:
                    changed = (dirty_pct is not None and float(dirty_pct) >= DIRTY_SKIP_THRESHOLD_PCT) or delta_score > 0.0
                    if changed:
                        self._last_action_timing.app_response_t = frame_t
                cm = self._get_context_mgr()
                if self._step > 0 and cm is not None and hasattr(cm, "ledger"):
                    try:
                        aw_post = getattr(frame, "active_window", None)
                        cm.ledger.mark_latest_verified(
                            delta_pct=float(dirty_pct or 0.0),
                            post_state={
                                "workspace": str((aw_post or {}).get("workspace") or "") if isinstance(aw_post, dict) else "",
                                "app_class": str((aw_post or {}).get("class") or "") if isinstance(aw_post, dict) else "",
                                "title": str((aw_post or {}).get("title") or "")[:80] if isinstance(aw_post, dict) else "",
                            },
                        )
                    except Exception:
                        pass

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

                want_stream = self._streaming_enabled()
                streamed_finished = False
                live_action_count = 0

                def _on_streamed_action(
                    act: Dict[str, Any],
                    act_timing: telemetry.ActionTiming,
                    _frame: Any = frame,
                ) -> bool:
                    nonlocal streamed_finished, live_action_count
                    if not self._is_run_current(run_id, stop_ev):
                        return True
                    with self._lock:
                        if self._steering_queue:
                            return True
                        self._phase = "acting"
                        self._status_text = f"Streaming · {self._format_action_command(act)[:68]}"
                    self._emit_state()
                    summary, done = self._exec_action(
                        act,
                        _frame,
                        run_id=run_id,
                        stop_ev=stop_ev,
                        timing=act_timing,
                    )
                    live_action_count += 1
                    with self._lock:
                        if run_id == self._run_id:
                            self._history.append(summary)
                    if done:
                        streamed_finished = True
                        return True
                    return False

                if self._last_action_timing is not None and self._last_action_timing.app_response_t is not None:
                    self._last_action_timing.feedback_t = clock.now()

                if want_stream:
                    plan = self._call_vision_model(
                        frame,
                        goal_snapshot,
                        steer,
                        run_id=run_id,
                        stop_ev=stop_ev,
                        stream=True,
                        on_action=_on_streamed_action,
                        frame_t=frame_t,
                        turn=self._step,
                    )
                else:
                    plan = self._call_vision_model(frame, goal_snapshot, steer, run_id=run_id, stop_ev=stop_ev)
                if not self._is_run_current(run_id, stop_ev):
                    return

                thought = str(plan.get("thought") or "").strip()
                speak_txt = str(plan.get("speak") or "").strip()
                actions = plan.get("actions") if isinstance(plan.get("actions"), list) else []

                if speak_txt and self.on_speak and self.cfg.get("voice_feedback", True):
                    self.on_speak(speak_txt)

                executed_live = bool(plan.get("_executed_live")) and live_action_count > 0
                finished = streamed_finished

                if not executed_live:
                    with self._lock:
                        if stop_ev.is_set() or run_id != self._run_id:
                            return
                        self._phase = "acting"
                        self._status_text = (thought or f"Acting · {len(actions)} step(s)")[:82]
                    self._emit_state()

                    # In drive mode, never accept a blind `done` bundled in the same turn as mutating UI actions;
                    # verify on the next screenshot / clipboard check first!
                    batch_has_mutating = False
                    if self._mode == "drive" and self.cfg.get("verify_mutating_done", True):
                        for raw_a in actions:
                            if isinstance(raw_a, dict):
                                ak = str(_normalize_action(raw_a).get("type") or "").strip().lower()
                                if ak in _MUTATING_ACTION_TYPES:
                                    batch_has_mutating = True
                                    break

                    marks = dict(self._last_call_marks)
                    for idx, act in enumerate(actions):
                        if not self._is_run_current(run_id, stop_ev):
                            return
                        # Interrupt current batch immediately if user spoke/typed new redirection!
                        with self._lock:
                            if self._steering_queue:
                                break
                        if not isinstance(act, dict):
                            continue
                        norm_kind = str(_normalize_action(act).get("type") or "").strip().lower()
                        if batch_has_mutating and norm_kind == "done" and (self._step + 1) < max_steps:
                            with self._lock:
                                if run_id == self._run_id:
                                    self._history.append("deferred done -> verifying result on next frame")
                            continue
                        act_timing = telemetry.ActionTiming(
                            turn=self._step,
                            index=idx,
                            command=self._format_action_command(act),
                            frame_t=marks.get("frame_t", frame_t),
                            request_t=marks.get("request_t"),
                            headers_t=marks.get("headers_t"),
                            line_start_t=marks.get("line_start_t"),
                            line_done_t=marks.get("line_done_t") or clock.now(),
                        )
                        summary, done = self._exec_action(
                            act,
                            frame,
                            run_id=run_id,
                            stop_ev=stop_ev,
                            timing=act_timing,
                        )
                        if not self._is_run_current(run_id, stop_ev) and summary == "stale":
                            return
                        with self._lock:
                            if run_id == self._run_id:
                                self._history.append(summary)
                        if done:
                            finished = True
                            break
                        stop_ev.wait(0.06)

                    # In guide mode, finishing immediately once annotations are drawn prevents redundant extra VLM turns
                    if (
                        not finished
                        and self._mode == "guide"
                        and any(
                            isinstance(a, dict)
                            and str(_normalize_action(a).get("type") or "").strip().lower() == "annotate"
                            for a in actions
                        )
                        and self._is_run_current(run_id, stop_ev)
                    ):
                        guide_summary = (thought or "Highlighted on screen")[:90]
                        with self._lock:
                            if not stop_ev.is_set() and run_id == self._run_id:
                                self._phase = "done"
                                self._status_text = guide_summary
                        self._emit_state()
                        finished = True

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
            if added_tid:
                with _TEST_WORKER_TIDS_LOCK:
                    _TEST_WORKER_TIDS.discard(tid)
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
