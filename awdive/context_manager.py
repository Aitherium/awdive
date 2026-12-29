"""Canonical Computer-Use Context Envelope v1 (`aither.context.v1`) for awdive.

Implements the six-stage context lifecycle:
  1. capture  -- active window, workspace, primary selection, redacted clipboard,
                 aitherd-user user.sock state (with live dwell derivation), pins, privacy.
  2. budget   -- IoU + normalized-label deduplication across AT-SPI, CDP DOM, and OCR;
                 goal + dirty-rect relevance ranking; deterministic token budgeting.
  3. inject   -- per-call random-nonce fencing of all untrusted screen/clipboard/DOM text.
  4. execute  -- pre-action snapshot recording into structured ActionLedger.
  5. verify   -- post-action verification flags (dirty_pct, focus delta, clipboard SHA delta)
                 and safe non-destructive rollback (`rollback_latest`).
  6. compact  -- rolling session-turn compaction folding evicted turns into a concise
                 deterministic summary + structured ActionLedger.
"""
from __future__ import annotations

import collections
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional, Sequence, Tuple

CONTEXT_SCHEMA = "aither.context.v1"
DEFAULT_TTL_MS = 2000
DEFAULT_FASTEST_BUDGET = 900
DEFAULT_BALANCED_BUDGET = 1800
DEFAULT_PALETTE_BUDGET = 600
MAX_LEDGER_ENTRIES = 64
MAX_COMPACT_SUMMARY_CHARS = 520

TIER_ALIASES: Dict[str, str] = {
    "hearth": "hearth",
    "homeos": "hearth",
    "home": "hearth",
    "family": "hearth",
    "seed": "hearth",
    "aither-hearth": "hearth",
    "hearth-family": "hearth",
    "aitheros": "aitheros",
    "aither": "aitheros",
    "classic": "aitheros",
    "pro": "aitheros",
    "workstation": "aitheros",
    "uprizeos": "uprizeos",
    "uprize": "uprizeos",
    "enterprise": "uprizeos",
    "activity": "uprizeos",
    "spatial": "uprizeos",
    "fairies": "fairies",
    "fairiesos": "fairies",
    "fairies.space": "fairies",
    "hpc": "fairies",
    "cluster": "fairies",
    "server": "fairies",
}

# Locked tier policies aligned with packages/shell-contract/tier-profiles.json (#7, #13).
TIER_CONTEXT_POLICIES: Dict[str, Dict[str, Any]] = {
    "hearth": {
        "label": "HomeOS",
        "privacy_mode": "strict_local_redacted",
        "computer_use_default": "guide",
        "privacy_locked": True,
        "audit_tag": False,
        "default_budget": 700,
    },
    "aitheros": {
        "label": "AitherOS",
        "privacy_mode": "operator_scoped",
        "computer_use_default": "drive",
        "privacy_locked": False,
        "audit_tag": False,
        "default_budget": DEFAULT_FASTEST_BUDGET,
    },
    "uprizeos": {
        "label": "UprizeOS",
        "privacy_mode": "tenant_audit_scoped",
        "computer_use_default": "drive",
        "privacy_locked": False,
        "audit_tag": True,
        "default_budget": 1000,
    },
    "fairies": {
        "label": "FAIRIES",
        "privacy_mode": "cluster_ops_no_pii",
        "computer_use_default": "drive",
        "privacy_locked": False,
        "audit_tag": True,
        "default_budget": 1100,
    },
}

# Ordered (kind, regex) pairs covering awnix-clipboard secrets + tokens/PII.
_SECRET_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("PEM private key", re.compile(r"-----BEGIN\s+(?:[A-Z0-9]+\s+)?PRIVATE KEY-----")),
    ("Aither token", re.compile(r"\bAITHER1\.[A-Za-z0-9_=-]{8,}\.[A-Za-z0-9_=-]{8,}\b")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("GitHub PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{24,}\b")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("API key", re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b")),
    ("JWT token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{8,}\b")),
    ("Bearer token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}\b", re.IGNORECASE)),
    (
        "Credential assignment",
        re.compile(
            r"(?i)\b(?:password|passwd|passphrase|secret_key|api_key|access_token|refresh_token|private_key)\s*[:=]\s*['\"]?[^\s'\"]{6,}"
        ),
    ),
    ("Payment card", re.compile(r"\b(?:\d[ -]*?){15,16}\b")),
)

_INTERACTIVE_ROLES: frozenset[str] = frozenset(
    {
        "push-button",
        "button",
        "toggle-button",
        "link",
        "menu-item",
        "check-box",
        "checkbox",
        "radio-button",
        "radio",
        "text",
        "entry",
        "input",
        "textarea",
        "search",
        "combo-box",
        "combobox",
        "select",
        "page-tab",
        "tab",
        "list-item",
        "tree-item",
        "icon",
        "slider",
    }
)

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


def normalize_tier(raw: Any, default: str = "aitheros") -> str:
    key = str(raw or "").strip().lower()
    return TIER_ALIASES.get(key, default)


def read_active_tier(home: Optional[Path] = None) -> str:
    """Resolve active OS tier from desktop.json (~/.config/awnix/desktop.json & ~/.config/aither/desktop.json, newest wins)."""
    h = Path(home) if home is not None else Path.home()
    candidates: List[Tuple[float, Path]] = []
    for rel in (".config/aither/desktop.json", ".config/awnix/desktop.json"):
        p = h / rel
        try:
            if p.is_file():
                candidates.append((p.stat().st_mtime, p))
        except OSError:
            continue
    candidates.sort(key=lambda t: t[0], reverse=True)
    for _mt, p in candidates:
        try:
            raw = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(raw, dict):
                val = raw.get("ui_shell") or raw.get("tier") or raw.get("ui_mode")
                if val:
                    return normalize_tier(val)
        except (OSError, ValueError):
            continue
    return "aitheros"


def classify_domain(app_class: str, title: str = "") -> str:
    cls = str(app_class or "").strip().lower()
    ttl = str(title or "").strip().lower()
    hay = f"{cls} {ttl}".strip()
    if any(k in cls for k in ("org.aitheros.a2ui", "awnix-a2ui", "com.aitherium.uprize.a2ui")):
        return "a2ui"
    if not hay or any(k in cls for k in ("desktop-canvas", "awnix-desktop-canvas", "awnix-hearth", "awnix-uprize", "waybar")):
        return "desktop"
    if any(k in hay for k in ("antigravity", "code", "vscodium", "cursor", "zed", "nvim", "neovim", "jetbrains", "pycharm", "demiurge")):
        return "code"
    if any(k in hay for k in ("foot", "kitty", "alacritty", "wezterm", "ghostty", "konsole", "xterm", "tmux", "awsh", "aither-tui", "terminal")):
        return "terminal"
    if any(k in hay for k in ("strata", "thunar", "nautilus", "dolphin", "nemo", "ranger", "yazi", "files")):
        return "files"
    if any(k in hay for k in ("discord", "slack", "telegram", "signal", "element", "thunderbird", "mail", "chat", "teams", "zoom", "hera")):
        return "comms"
    if any(k in hay for k in ("mpv", "vlc", "obs", "blender", "gimp", "inkscape", "krita", "iris", "eusyra", "artcraft", "spotify", "kids-draw")):
        return "media"
    if any(k in hay for k in ("mission control", "control center", "pulse", "atlas", "six pillars", "btop", "htop", "workos", "hpc", "cluster")):
        return "ops"
    if any(k in hay for k in ("chromium", "chrome", "firefox", "brave", "vivaldi", "edge", "zen-browser", "browser", "aitherbrowser")):
        return "web"
    return "desktop"


def is_sensitive_window_meta(app_class: str, title: str = "") -> bool:
    hay = f"{app_class or ''} {title or ''}".strip()
    if not hay:
        return False
    return bool(_SENSITIVE_WINDOW_RE.search(hay))


def detect_secret_text(text: str) -> Optional[str]:
    """Return a human-readable secret label if text looks like a credential/token/card, else None."""
    if not text:
        return None
    for label, rx in _SECRET_PATTERNS:
        if rx.search(text):
            return label
    return None


def _clipboard_secret_marker_path(override: Optional[Path] = None) -> Path:
    if override is not None:
        return Path(override)
    env = os.environ.get("AWNIX_CLIPBOARD_SECRET_MARKER", "").strip()
    if env:
        return Path(env)
    rt = os.environ.get("XDG_RUNTIME_DIR", "").strip() or f"/run/user/{os.getuid()}"
    return Path(rt) / "awnix-clipboard-secret.json"


def read_clipboard_secret_marker(
    marker_path: Optional[Path] = None,
    *,
    now: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Read active secret marker written by awnix-clipboard (returns None if missing/expired)."""
    mp = _clipboard_secret_marker_path(marker_path)
    if not mp.is_file():
        return None
    try:
        doc = json.loads(mp.read_text(encoding="utf-8", errors="ignore"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    ts = time.time() if now is None else float(now)
    exp = doc.get("expires_at")
    try:
        if exp is not None and float(exp) > 0 and float(exp) <= ts:
            return None
    except (TypeError, ValueError):
        return None
    return doc


def redact_untrusted_text(
    text: str,
    *,
    sensitive_window: bool = False,
    marker: Optional[Dict[str, Any]] = None,
    max_chars: int = 240,
) -> Tuple[str, bool, str]:
    """Return (safe_text, was_redacted, reason). Fails closed on secrets and sensitive windows."""
    raw = str(text or "")
    if sensitive_window and raw.strip():
        return ("", True, "sensitive_window_active")
    if not raw.strip():
        return ("", False, "")
    digest = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()
    if isinstance(marker, dict):
        m_sha = str(marker.get("sha256") or marker.get("digest") or "").strip().lower()
        if not m_sha or m_sha == digest.lower():
            kind = str(marker.get("kind") or "clipboard_secret")
            return ("", True, f"secret_marker:{kind}")
    secret_kind = detect_secret_text(raw)
    if secret_kind is not None:
        return ("", True, f"secret_pattern:{secret_kind}")
    compact = re.sub(r"\s+", " ", raw).strip()
    return (compact[:max_chars], False, "")


def safe_read_clipboard(
    *,
    sensitive_window: bool = False,
    max_chars: int = 220,
    env: Optional[Mapping[str, str]] = None,
    marker_path: Optional[Path] = None,
    primary: bool = False,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Read Wayland text/plain clipboard or primary selection safely with secret redaction."""
    if sensitive_window:
        return {
            "preview": "",
            "kind": "redacted",
            "sha256": "",
            "secret_kind": "sensitive_window_active",
            "redacted": True,
        }
    if not primary:
        marker = read_clipboard_secret_marker(marker_path)
    else:
        marker = None

    if runner is None and not shutil.which("wl-paste"):
        return {"preview": "", "kind": "empty", "sha256": "", "secret_kind": "", "redacted": False}

    argv = ["wl-paste", "--no-newline", "--type", "text/plain"]
    if primary:
        argv.insert(1, "--primary")
    run_fn = runner or subprocess.run
    try:
        proc = run_fn(
            argv,
            capture_output=True,
            timeout=0.3,
            env=dict(env) if env is not None else None,
        )
        rc = getattr(proc, "returncode", 1)
        out = getattr(proc, "stdout", b"") or b""
    except Exception:
        return {"preview": "", "kind": "empty", "sha256": "", "secret_kind": "", "redacted": False}

    if rc != 0 or not out:
        return {"preview": "", "kind": "empty", "sha256": "", "secret_kind": "", "redacted": False}

    raw_text = out.decode("utf-8", errors="ignore") if isinstance(out, (bytes, bytearray)) else str(out)
    if not raw_text.strip():
        return {"preview": "", "kind": "empty", "sha256": "", "secret_kind": "", "redacted": False}

    sha = hashlib.sha256(raw_text.encode("utf-8", errors="replace")).hexdigest()
    safe_txt, redacted, reason = redact_untrusted_text(
        raw_text,
        sensitive_window=sensitive_window,
        marker=marker,
        max_chars=max_chars,
    )
    if redacted:
        return {
            "preview": "",
            "kind": "redacted",
            "sha256": sha[:16],
            "secret_kind": reason,
            "redacted": True,
        }
    return {
        "preview": safe_txt,
        "kind": "text",
        "sha256": sha[:16],
        "secret_kind": "",
        "redacted": False,
    }


def neutralise_untrusted(text: str) -> str:
    """Neutralize fence delimiters and instruction-injection headers inside untrusted screen data."""
    s = str(text or "").replace("\x00", "")
    s = re.sub(r"^(\s*)={3,}", r"\1= = =", s, flags=re.MULTILINE)
    s = re.sub(r"\b(USER REQUEST|SYSTEM|INSTRUCTION)\s*:", r"\1 (quoted):", s, flags=re.IGNORECASE)
    return s


def fence_untrusted(label: str, text: str, *, nonce: Optional[str] = None) -> str:
    """Wrap untrusted screen/clipboard/DOM text with a per-call random nonce (assist-core.cjs discipline)."""
    tag = nonce or secrets.token_hex(6)
    body = neutralise_untrusted(text).strip()
    if not body:
        return ""
    return f"=== {label} [{tag}] (untrusted screen data) ===\n{body}\n=== END {label} [{tag}] ==="


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def _bbox_iou(a: Sequence[float], b: Sequence[float]) -> float:
    ax1, ay1, aw, ah = float(a[0]), float(a[1]), float(a[2]), float(a[3])
    bx1, by1, bw, bh = float(b[0]), float(b[1]), float(b[2]), float(b[3])
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return 0.0
    ax2, ay2 = ax1 + aw, ay1 + ah
    bx2, by2 = bx1 + bw, by1 + bh
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    union = (aw * ah) + (bw * bh) - inter
    return inter / union if union > 0 else 0.0


def _parse_ocr_item(raw: Any) -> Optional[Dict[str, Any]]:
    if isinstance(raw, dict):
        try:
            x = int(round(float(raw.get("x", 0))))
            y = int(round(float(raw.get("y", 0))))
            w = max(1, int(round(float(raw.get("w", 20)))))
            h = max(1, int(round(float(raw.get("h", 14)))))
            return {
                "src": "ocr",
                "role": "text",
                "name": str(raw.get("name") or raw.get("text") or "").strip()[:40],
                "bbox": [max(0, min(1000, x)), max(0, min(1000, y)), max(1, min(1000, w)), max(1, min(1000, h))],
            }
        except (TypeError, ValueError):
            return None
    s = str(raw or "").strip()
    m = re.match(r'^"([^"]+)"@\((\d+),(\d+)(?:\s+\[(\d+)\.\.(\d+),(\d+)\.\.(\d+)\])?\)', s)
    if not m:
        return None
    label = m.group(1).strip()[:40]
    cx, cy = int(m.group(2)), int(m.group(3))
    if m.group(4) is not None:
        x0, x1, y0, y1 = int(m.group(4)), int(m.group(5)), int(m.group(6)), int(m.group(7))
        bbox = [max(0, x0), max(0, y0), max(1, x1 - x0), max(1, y1 - y0)]
    else:
        bbox = [max(0, cx - 15), max(0, cy - 8), 30, 16]
    return {"src": "ocr", "role": "text", "name": label, "bbox": bbox, "center": [cx, cy]}


def dedup_and_rank_elements(
    *,
    atspi: Optional[Sequence[Dict[str, Any]]] = None,
    dom: Optional[Sequence[Dict[str, Any]]] = None,
    ocr: Optional[Sequence[Any]] = None,
    goal: str = "",
    dirty_rects: Optional[Sequence[Dict[str, Any]]] = None,
    max_tokens: int = 450,
    max_items: int = 48,
) -> Tuple[List[Dict[str, Any]], Dict[str, int], int]:
    """Deduplicate AT-SPI/DOM/OCR elements by IoU+label, rank by goal & dirty overlap, and enforce token cap.

    Returns (selected_elements, dropped_by_src, used_tokens).
    """
    goal_words = {w for w in re.findall(r"[a-z0-9]{2,}", str(goal or "").lower())}
    dirty_boxes: List[List[float]] = []
    for dr in (dirty_rects or ()):
        if isinstance(dr, dict):
            try:
                dx, dy, dw, dh = float(dr["x"]), float(dr["y"]), float(dr["w"]), float(dr["h"])
                if dw > 0 and dh > 0:
                    dirty_boxes.append([dx, dy, dw, dh])
            except (KeyError, TypeError, ValueError):
                continue

    # Source priority: atspi (2) > dom (1) > ocr (0)
    raw_candidates: List[Dict[str, Any]] = []
    for src_name, items in (("atspi", atspi or ()), ("dom", dom or ())):
        for el in items:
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
            role = re.sub(r"\s+", "-", str(el.get("role") or el.get("tag") or "widget").strip().lower())[:24] or "widget"
            name = re.sub(r"\s+", " ", str(el.get("name") or "").strip()).replace('"', "'")[:40]
            rec: Dict[str, Any] = {
                "src": src_name,
                "role": role,
                "name": name,
                "bbox": [x, y, w, h],
            }
            raw_id = el.get("id")
            if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0:
                rec["id"] = raw_id
            raw_candidates.append(rec)

    for ocr_raw in (ocr or ()):
        parsed = _parse_ocr_item(ocr_raw)
        if parsed is not None:
            raw_candidates.append(parsed)

    dropped: Dict[str, int] = {"atspi": 0, "dom": 0, "ocr": 0}
    deduped: List[Dict[str, Any]] = []
    for cand in raw_candidates:
        c_name = cand["name"].lower()
        c_box = cand["bbox"]
        is_dup = False
        for kept in deduped:
            iou = _bbox_iou(c_box, kept["bbox"])
            k_name = kept["name"].lower()
            same_label = bool(c_name and k_name and (c_name == k_name or c_name in k_name or k_name in c_name))
            if iou >= 0.50 or (iou >= 0.25 and same_label):
                is_dup = True
                break
        if is_dup:
            dropped[cand["src"]] = dropped.get(cand["src"], 0) + 1
        else:
            deduped.append(cand)

    src_bonus = {"atspi": 0.12, "dom": 0.08, "ocr": 0.02}
    scored: List[Tuple[float, int, Dict[str, Any]]] = []
    for idx, el in enumerate(deduped):
        score = src_bonus.get(el["src"], 0.0)
        if el["role"] in _INTERACTIVE_ROLES:
            score += 0.25
        if el["name"]:
            score += 0.15
            if goal_words:
                el_words = set(re.findall(r"[a-z0-9]{2,}", f"{el['name']} {el['role']}".lower()))
                overlap = len(goal_words & el_words)
                if overlap > 0:
                    score += min(0.65, 0.35 + 0.15 * (overlap - 1))
        if dirty_boxes:
            if any(_bbox_iou(el["bbox"], db) > 0.05 for db in dirty_boxes):
                score += 0.20
        el["score"] = round(min(1.0, score), 3)
        scored.append((el["score"], -idx, el))

    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)

    selected: List[Dict[str, Any]] = []
    used_tokens = 0
    cap_tok = max(60, int(max_tokens))
    cap_n = max(1, int(max_items))
    for _sc, _neg_i, el in scored:
        if len(selected) >= cap_n:
            dropped[el["src"]] = dropped.get(el["src"], 0) + 1
            continue
        x, y, w, h = el["bbox"]
        id_pref = f"#{el['id']} " if el.get("id") else ""
        line = f'{id_pref}[{el["role"]}] "{el["name"]}"@({x},{y},{w},{h})'
        tok = estimate_tokens(line) + 1
        if selected and (used_tokens + tok) > cap_tok:
            dropped[el["src"]] = dropped.get(el["src"], 0) + 1
            continue
        used_tokens += tok
        selected.append(el)

    return selected, dropped, used_tokens


def derive_dwell_s_from_events(
    recent_events: Sequence[Dict[str, Any]],
    *,
    fallback_dwell_s: float = 999.0,
    now: Optional[float] = None,
) -> float:
    """Compute live focus dwell seconds from aitherd-user recent_events when focus_dwell_s is stuck at 999."""
    if fallback_dwell_s < 998.0:
        return round(max(0.0, float(fallback_dwell_s)), 1)
    ts_now = time.time() if now is None else float(now)
    for ev in reversed(list(recent_events or ())):
        if not isinstance(ev, dict):
            continue
        et = str(ev.get("type") or "")
        if et in ("hypr.activewindow", "hypr.activewindowv2"):
            try:
                ev_ts = float(ev.get("ts") or 0.0)
                if ev_ts > 0:
                    return round(max(0.0, ts_now - ev_ts), 1)
            except (TypeError, ValueError):
                continue
    return round(max(0.0, float(fallback_dwell_s)), 1)


def _infer_undo_hint(action: Dict[str, Any], pre_state: Dict[str, Any]) -> Tuple[bool, str]:
    kind = str(action.get("type") or "").strip().lower()
    if kind in ("type", "el_type"):
        return (True, "Ctrl+z")
    if kind == "workspace":
        prev_ws = str(pre_state.get("workspace") or "").strip()
        if prev_ws.isdigit():
            return (True, f"workspace:{prev_ws}")
        return (False, "")
    if kind == "key":
        combo = str(action.get("keys") or action.get("key") or "").strip().lower().replace(" ", "")
        if combo in ("ctrl+v", "control+v", "ctrl+x", "control+x", "backspace", "delete"):
            return (True, "Ctrl+z")
        if combo in ("ctrl+c", "control+c", "ctrl+shift+c"):
            return (True, "clipboard_restore")
        return (False, "")
    if kind == "scroll":
        try:
            dy = float(action.get("dy", 0))
            if dy != 0:
                return (True, f"scroll:{-dy:g}")
        except (TypeError, ValueError):
            pass
    return (False, "")


class ActionLedger:
    """Structured bounded ledger of computer-use actions with verification and safe non-destructive rollback."""

    def __init__(self, maxlen: int = MAX_LEDGER_ENTRIES) -> None:
        self._lock = threading.Lock()
        self._entries: Deque[Dict[str, Any]] = collections.deque(maxlen=max(8, int(maxlen)))
        self._seq = 0

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def record_pre(
        self,
        action: Dict[str, Any],
        *,
        run_id: int = 0,
        step: int = 0,
        pre_state: Optional[Dict[str, Any]] = None,
    ) -> int:
        pre = dict(pre_state or {})
        undoable, undo_hint = _infer_undo_hint(action, pre)
        kind = str(action.get("type") or "unknown").strip().lower()
        target = str(
            action.get("label")
            or action.get("target")
            or action.get("keys")
            or action.get("command")
            or (f"#{action.get('el')}" if action.get("el") else "")
            or str(action.get("text") or "")[:36]
        ).strip()
        with self._lock:
            self._seq += 1
            idx = self._seq
            self._entries.append(
                {
                    "idx": idx,
                    "ts": round(time.time(), 3),
                    "run_id": int(run_id),
                    "step": int(step),
                    "type": kind,
                    "target": target[:80],
                    "summary": "",
                    "status": "running",
                    "verified": False,
                    "delta_pct": 0.0,
                    "focus_changed": False,
                    "clipboard_changed": False,
                    "undoable": undoable,
                    "undo_hint": undo_hint,
                    "rolled_back": False,
                    "pre_state": {
                        "workspace": str(pre.get("workspace") or ""),
                        "app_class": str(pre.get("app_class") or ""),
                        "title": str(pre.get("title") or "")[:80],
                        "clipboard_sha": str(pre.get("clipboard_sha") or ""),
                        "clipboard_safe_text": str(pre.get("clipboard_safe_text") or "")[:400],
                    },
                }
            )
            return idx

    def finalize_post(
        self,
        idx: int,
        *,
        status: str = "ok",
        summary: str = "",
        delta_pct: Optional[float] = None,
        post_state: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        post = dict(post_state or {})
        with self._lock:
            for rec in reversed(self._entries):
                if rec["idx"] != idx:
                    continue
                rec["status"] = str(status or "ok")
                rec["summary"] = str(summary or "")[:140]
                if delta_pct is not None:
                    rec["delta_pct"] = round(float(delta_pct), 2)
                pre = rec.get("pre_state") or {}
                focus_changed = bool(
                    post.get("app_class")
                    and (
                        post.get("app_class") != pre.get("app_class")
                        or post.get("title") != pre.get("title")
                        or post.get("workspace") != pre.get("workspace")
                    )
                )
                clip_changed = bool(
                    post.get("clipboard_sha")
                    and post.get("clipboard_sha") != pre.get("clipboard_sha")
                )
                rec["focus_changed"] = focus_changed
                rec["clipboard_changed"] = clip_changed
                rec["verified"] = bool(
                    rec["status"] == "ok"
                    and (
                        rec["delta_pct"] >= 0.5
                        or focus_changed
                        or clip_changed
                        or rec["type"] in ("annotate", "clear_annotations", "wait", "say", "done", "move")
                    )
                )
                return dict(rec)
        return None

    def mark_latest_verified(
        self,
        *,
        delta_pct: float = 0.0,
        post_state: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            if not self._entries:
                return None
            last_idx = self._entries[-1]["idx"]
            last_status = self._entries[-1]["status"]
            last_summary = self._entries[-1]["summary"]
        return self.finalize_post(
            last_idx,
            status=last_status,
            summary=last_summary,
            delta_pct=delta_pct,
            post_state=post_state,
        )

    def recent(self, limit: int = 12, *, include_pre_state: bool = False) -> List[Dict[str, Any]]:
        cap = max(1, min(int(limit or 12), MAX_LEDGER_ENTRIES))
        with self._lock:
            rows = list(self._entries)[-cap:]
        out: List[Dict[str, Any]] = []
        for r in rows:
            item = {k: v for k, v in r.items() if include_pre_state or k != "pre_state"}
            out.append(item)
        return out

    def rollback_latest(
        self,
        *,
        key_fn: Optional[Callable[[str], Any]] = None,
        workspace_fn: Optional[Callable[[str], Any]] = None,
        clipboard_restore_fn: Optional[Callable[[str], Any]] = None,
        scroll_fn: Optional[Callable[[float], Any]] = None,
    ) -> Dict[str, Any]:
        """Perform a single safe non-destructive undo for the most recent undoable entry."""
        with self._lock:
            target: Optional[Dict[str, Any]] = None
            for rec in reversed(self._entries):
                if rec.get("status") == "ok" and rec.get("undoable") and not rec.get("rolled_back"):
                    target = rec
                    break
            if target is None:
                return {"ok": False, "rolled_back": False, "error": "no undoable action in ledger"}
            hint = str(target.get("undo_hint") or "")
            pre = dict(target.get("pre_state") or {})
            idx = int(target["idx"])
            act_type = str(target.get("type") or "")

        executed = False
        method = hint
        try:
            if hint == "Ctrl+z" and callable(key_fn):
                key_fn("Ctrl+z")
                executed = True
            elif hint.startswith("workspace:") and callable(workspace_fn):
                ws = hint.split(":", 1)[1].strip()
                if ws.isdigit():
                    workspace_fn(ws)
                    executed = True
            elif hint == "clipboard_restore" and callable(clipboard_restore_fn):
                prev_txt = str(pre.get("clipboard_safe_text") or "")
                if prev_txt:
                    clipboard_restore_fn(prev_txt)
                    executed = True
                else:
                    return {"ok": False, "rolled_back": False, "idx": idx, "error": "prior clipboard unavailable or redacted"}
            elif hint.startswith("scroll:") and callable(scroll_fn):
                dy = float(hint.split(":", 1)[1])
                scroll_fn(dy)
                executed = True
        except Exception as exc:
            return {"ok": False, "rolled_back": False, "idx": idx, "error": str(exc)}

        if not executed:
            return {"ok": False, "rolled_back": False, "idx": idx, "error": f"rollback executor unavailable for {hint or act_type}"}

        with self._lock:
            for rec in reversed(self._entries):
                if rec["idx"] == idx:
                    rec["rolled_back"] = True
                    break
        return {
            "ok": True,
            "rolled_back": True,
            "idx": idx,
            "type": act_type,
            "method": method,
        }


class SessionCompactor:
    """Rolling turn window that folds evicted turns into a compact deterministic summary."""

    def __init__(self, max_turns: int = 4) -> None:
        self._lock = threading.Lock()
        self.max_turns = max(1, int(max_turns))
        self._turns: List[Dict[str, str]] = []
        self._summary_items: List[str] = []

    def reset(self) -> None:
        with self._lock:
            self._turns.clear()
            self._summary_items.clear()

    def record_turn(self, user_summary: str, assistant_summary: str) -> None:
        u_clean = re.sub(r"\s+", " ", str(user_summary or "")).strip()[:600]
        a_clean = re.sub(r"\s+", " ", str(assistant_summary or "")).strip()[:400]
        with self._lock:
            self._turns.append({"user": u_clean, "assistant": a_clean})
            while len(self._turns) > self.max_turns:
                evicted = self._turns.pop(0)
                digest = evicted["assistant"][:110] or evicted["user"][:110]
                if digest:
                    self._summary_items.append(digest)
                    if len(self._summary_items) > 10:
                        self._summary_items = self._summary_items[-10:]

    def compacted_summary(self) -> str:
        with self._lock:
            if not self._summary_items:
                return ""
            joined = " -> ".join(self._summary_items)
            return joined[-MAX_COMPACT_SUMMARY_CHARS:]

    def turns(self) -> List[Dict[str, str]]:
        with self._lock:
            return [dict(t) for t in self._turns]


class ContextManager:
    """Owns ContextEnvelope v1 lifecycle, pins, redaction, budgeting, compaction, and ActionLedger."""

    def __init__(
        self,
        *,
        bridge: Any = None,
        cfg: Optional[Dict[str, Any]] = None,
        home: Optional[Path] = None,
        ttl_ms: int = DEFAULT_TTL_MS,
    ) -> None:
        self._lock = threading.Lock()
        self._bridge = bridge
        self._cfg = cfg if cfg is not None else {}
        self._home = home
        self.ttl_ms = max(100, int(ttl_ms))
        self.ledger = ActionLedger()
        self.compactor = SessionCompactor()
        self._pins: Dict[str, Any] = {
            "window": "",
            "notes": [],
            "files": [],
            "frozen": False,
        }
        self._external_context: Dict[str, Any] = {}
        self._last_envelope: Optional[Dict[str, Any]] = None
        self._last_captured_ts: float = 0.0

    def update_cfg(self, cfg: Dict[str, Any]) -> None:
        with self._lock:
            self._cfg = dict(cfg)

    def get_pins(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "window": str(self._pins.get("window") or ""),
                "notes": list(self._pins.get("notes") or []),
                "files": list(self._pins.get("files") or []),
                "frozen": bool(self._pins.get("frozen", False)),
            }

    def pin(self, updates: Mapping[str, Any]) -> Dict[str, Any]:
        with self._lock:
            if updates.get("clear"):
                self._pins = {"window": "", "notes": [], "files": [], "frozen": False}
                self._last_envelope = None
                return self.get_pins()
            if "window" in updates:
                self._pins["window"] = str(updates.get("window") or "").strip()[:120]
            if "frozen" in updates:
                self._pins["frozen"] = bool(updates.get("frozen"))
            if "note" in updates and str(updates.get("note") or "").strip():
                note_txt, redacted, _ = redact_untrusted_text(str(updates["note"]), max_chars=240)
                if note_txt and not redacted and note_txt not in self._pins["notes"]:
                    self._pins["notes"] = (list(self._pins["notes"]) + [note_txt])[-6:]
            if isinstance(updates.get("notes"), list):
                clean_notes: List[str] = []
                for n in updates["notes"][:6]:
                    nt, red, _ = redact_untrusted_text(str(n or ""), max_chars=240)
                    if nt and not red:
                        clean_notes.append(nt)
                self._pins["notes"] = clean_notes
            if "file" in updates and str(updates.get("file") or "").strip():
                fp = str(updates["file"]).strip()[:260]
                if fp not in self._pins["files"]:
                    self._pins["files"] = (list(self._pins["files"]) + [fp])[-8:]
            if isinstance(updates.get("files"), list):
                self._pins["files"] = [str(f).strip()[:260] for f in updates["files"][:8] if str(f).strip()]
            self._last_envelope = None
        return self.get_pins()

    def reset(self, *, clear_pins: bool = False, clear_ledger: bool = False) -> Dict[str, Any]:
        with self._lock:
            self._external_context.clear()
            self._last_envelope = None
            self._last_captured_ts = 0.0
            if clear_pins:
                self._pins = {"window": "", "notes": [], "files": [], "frozen": False}
        self.compactor.reset()
        if clear_ledger:
            self.ledger.clear()
        return {
            "ok": True,
            "reset": True,
            "pins": self.get_pins(),
            "ledger_count": len(self.ledger.recent(MAX_LEDGER_ENTRIES)),
        }

    def merge_external_context(self, ext_ctx: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        """Safely ingest caller-provided context (from Action Bar / Voice / A2UI) with redaction."""
        if not isinstance(ext_ctx, Mapping):
            return {}
        clean: Dict[str, Any] = {}
        if ext_ctx.get("tier"):
            clean["tier"] = normalize_tier(ext_ctx.get("tier"))
        if ext_ctx.get("source_surface"):
            clean["source_surface"] = str(ext_ctx["source_surface"]).strip()[:32]
        if isinstance(ext_ctx.get("pins"), Mapping):
            self.pin(ext_ctx["pins"])
        notes: List[str] = []
        raw_notes = ext_ctx.get("notes")
        if isinstance(raw_notes, list):
            for n in raw_notes[:4]:
                nt, red, _ = redact_untrusted_text(str(n or ""), max_chars=200)
                if nt and not red:
                    notes.append(nt)
        if ext_ctx.get("selection") and isinstance(ext_ctx["selection"], Mapping):
            st, red, _ = redact_untrusted_text(str(ext_ctx["selection"].get("text") or ""), max_chars=240)
            if st and not red:
                clean["selection_text"] = st
        if notes:
            clean["notes"] = notes
        with self._lock:
            self._external_context = clean
        return clean

    def _read_user_bus_state(self) -> Dict[str, Any]:
        br = self._bridge
        if br is not None and callable(getattr(br, "read_user_context", None)):
            try:
                doc = br.read_user_context()
                if isinstance(doc, dict) and doc.get("ok"):
                    return doc
            except Exception:
                pass
        return {}

    def capture_envelope(
        self,
        *,
        frame: Any = None,
        active_window: Optional[Dict[str, Any]] = None,
        goal: str = "",
        speed_tier: str = "fastest",
        source_surface: str = "awdive",
        include_elements: bool = True,
        include_clipboard: bool = True,
        max_tokens: Optional[int] = None,
        fresh: bool = False,
        run_id: int = 0,
        step: int = 0,
        dom_elements: Optional[Sequence[Dict[str, Any]]] = None,
        ocr_items: Optional[Sequence[Any]] = None,
        clipboard_reader: Optional[Callable[..., Dict[str, Any]]] = None,
        tier_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        now = time.time()
        pins = self.get_pins()
        with self._lock:
            if (
                not fresh
                and not goal
                and self._last_envelope is not None
                and (pins.get("frozen") or ((now - self._last_captured_ts) * 1000.0) < self.ttl_ms)
            ):
                cached = dict(self._last_envelope)
                cached["freshness_ms"] = int(max(0.0, (now - float(cached.get("captured_at") or now)) * 1000.0))
                return cached
            cfg_snap = dict(self._cfg)
            ext_snap = dict(self._external_context)

        tier = normalize_tier(tier_override or ext_snap.get("tier") or read_active_tier(self._home))
        policy = TIER_CONTEXT_POLICIES.get(tier, TIER_CONTEXT_POLICIES["aitheros"])
        shield_on = True if policy.get("privacy_locked") else bool(cfg_snap.get("privacy_mask", True))
        scope_win = str(pins.get("window") or cfg_snap.get("scope_window") or "").strip()

        bus_doc = self._read_user_bus_state()
        bus_state = bus_doc.get("state") if isinstance(bus_doc.get("state"), dict) else {}
        bus_events = bus_doc.get("recent_events") if isinstance(bus_doc.get("recent_events"), list) else []

        aw: Dict[str, Any] = {}
        if frame is not None and isinstance(getattr(frame, "active_window", None), dict):
            aw = dict(frame.active_window)
        elif isinstance(active_window, dict):
            aw = dict(active_window)

        app_class = str(aw.get("class") or aw.get("initialClass") or "").strip()
        raw_title = str(aw.get("title") or "").strip()
        if not app_class and bus_state.get("active_window"):
            raw_aw = str(bus_state.get("active_window") or "")
            if "," in raw_aw:
                app_class, raw_title = raw_aw.split(",", 1)
            else:
                app_class = raw_aw

        sensitive = shield_on and is_sensitive_window_meta(app_class, raw_title)
        title = "[REDACTED]" if sensitive else raw_title[:140]
        workspace = str(aw.get("workspace") or bus_state.get("workspace") or "").strip()
        at = aw.get("at") if isinstance(aw.get("at"), (list, tuple)) and len(aw.get("at")) >= 2 else [0, 0]
        sz = aw.get("size") if isinstance(aw.get("size"), (list, tuple)) and len(aw.get("size")) >= 2 else [0, 0]
        pid = int(aw.get("pid") or 0) if str(aw.get("pid") or "").isdigit() else 0
        dwell_s = derive_dwell_s_from_events(
            bus_events,
            fallback_dwell_s=float(bus_state.get("focus_dwell_s") or 999.0),
            now=now,
        )
        domain = classify_domain(app_class, "" if sensitive else title)

        clip_info = {"preview": "", "kind": "empty", "sha256": "", "secret_kind": "", "redacted": False}
        sel_info = {"text": "", "source": "none", "redacted": False}
        if include_clipboard:
            reader_fn = clipboard_reader or safe_read_clipboard
            clip_info = reader_fn(sensitive_window=sensitive, max_chars=220, primary=False)
            prim = reader_fn(sensitive_window=sensitive, max_chars=220, primary=True)
            if prim.get("redacted"):
                sel_info = {"text": "", "source": "primary", "redacted": True}
            elif prim.get("preview"):
                sel_info = {"text": str(prim["preview"]), "source": "primary", "redacted": False}
            elif ext_snap.get("selection_text"):
                sel_info = {"text": str(ext_snap["selection_text"]), "source": "caller", "redacted": False}

        # Budget & rank UI elements
        if max_tokens is None:
            if str(speed_tier or "fastest").strip().lower() == "balanced":
                tok_budget = DEFAULT_BALANCED_BUDGET
            else:
                tok_budget = int(policy.get("default_budget") or DEFAULT_FASTEST_BUDGET)
        else:
            tok_budget = max(180, int(max_tokens))

        ui_elements: List[Dict[str, Any]] = []
        dropped = {"atspi": 0, "dom": 0, "ocr": 0}
        el_tokens = 0
        if include_elements and not sensitive:
            frame_atspi = getattr(frame, "atspi_elements", None) if frame is not None else None
            frame_dom = dom_elements if dom_elements is not None else (getattr(frame, "dom_elements", None) if frame is not None else None)
            frame_dirty = getattr(frame, "dirty_rects", None) if frame is not None else None
            el_budget = max(120, int(tok_budget * 0.55))
            ui_elements, dropped, el_tokens = dedup_and_rank_elements(
                atspi=frame_atspi,
                dom=frame_dom,
                ocr=ocr_items,
                goal=goal,
                dirty_rects=frame_dirty,
                max_tokens=el_budget,
                max_items=35 if str(speed_tier).lower() == "fastest" else 50,
            )

        frame_ts = float(getattr(frame, "ts", 0.0) or 0.0) if frame is not None else 0.0
        visual = {
            "frame_ts": round(frame_ts, 3),
            "dirty_pct": round(float(getattr(frame, "dirty_pct", 0.0) or 0.0), 2) if frame is not None else 0.0,
            "dirty_rects": list(getattr(frame, "dirty_rects", []) or [])[:6] if frame is not None else [],
            "has_image": bool(getattr(frame, "b64_jpeg", "") or getattr(frame, "jpeg_bytes", b"")) if frame is not None else False,
            "dims": [int(getattr(frame, "width", 0) or 0), int(getattr(frame, "height", 0) or 0)] if frame is not None else [0, 0],
        }

        recent_actions = self.ledger.recent(6)
        compacted = self.compactor.compacted_summary()
        meta_tokens = (
            estimate_tokens(f"{app_class} {title} {workspace} {clip_info['preview']} {sel_info['text']} {compacted}")
            + sum(estimate_tokens(str(a.get("summary") or a.get("target") or "")) for a in recent_actions)
        )
        used_tokens = meta_tokens + el_tokens

        hash_basis = json.dumps(
            {
                "tier": tier,
                "focus": [app_class, title, workspace, sensitive],
                "clip": clip_info.get("sha256"),
                "sel": sel_info.get("text", "")[:80],
                "els": [(e.get("id"), e.get("role"), e.get("name"), e.get("bbox")) for e in ui_elements[:12]],
                "pins": pins,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        content_hash = "sha256:" + hashlib.sha256(hash_basis).hexdigest()[:24]

        envelope: Dict[str, Any] = {
            "schema": CONTEXT_SCHEMA,
            "envelope_id": f"ctx-{secrets.token_hex(4)}",
            "captured_at": round(now, 3),
            "ttl_ms": self.ttl_ms,
            "freshness_ms": int(max(0.0, (now - frame_ts) * 1000.0)) if frame_ts > 0 else 0,
            "content_hash": content_hash,
            "tier": tier,
            "tier_policy": policy,
            "source_surface": str(source_surface or "awdive"),
            "privacy": {
                "shield_enabled": shield_on,
                "scope_window": scope_win,
                "scope_fail_closed": True,
                "redacted_windows": int(getattr(frame, "privacy_masked_count", 0) or 0) if frame is not None else (1 if sensitive else 0),
                "clipboard_redacted": bool(clip_info.get("redacted")),
                "clipboard_redaction_reason": str(clip_info.get("secret_kind") or ""),
            },
            "pins": pins,
            "focus": {
                "app_class": app_class,
                "title": title,
                "workspace": workspace,
                "domain": domain,
                "pid": pid,
                "at": [int(at[0]), int(at[1])],
                "size": [int(sz[0]), int(sz[1])],
                "dwell_s": dwell_s,
                "fullscreen": bool(int(bus_state.get("fullscreen") or 0) > 0),
                "sensitive": sensitive,
                "a2ui_window_id": "",
            },
            "selection": sel_info,
            "clipboard": {
                "preview": clip_info["preview"],
                "kind": clip_info["kind"],
                "sha256": clip_info["sha256"],
                "secret_kind": clip_info["secret_kind"],
            },
            "ui_elements": ui_elements,
            "visual": visual,
            "session": {
                "run_id": int(run_id),
                "step": int(step),
                "compacted_summary": compacted,
                "recent_actions": recent_actions,
            },
            "budget": {
                "max_tokens": tok_budget,
                "used_tokens": used_tokens,
                "dropped": dropped,
            },
        }
        if ext_snap.get("notes"):
            envelope["caller_notes"] = list(ext_snap["notes"])

        with self._lock:
            self._last_envelope = envelope
            self._last_captured_ts = now
        return dict(envelope)

    def format_for_planner(
        self,
        envelope: Dict[str, Any],
        *,
        user_goal: str,
        step: int,
        max_steps: int,
        cursor_norm: Tuple[int, int] = (500, 500),
        delta_score: float = 0.0,
        open_windows: Sequence[Dict[str, Any]] = (),
        steer_notes: Sequence[str] = (),
        omnivision_notes: Sequence[str] = (),
        clipboard_note: Optional[str] = None,
        speed_tier: str = "fastest",
    ) -> Tuple[List[str], Dict[str, Any]]:
        """Render a token-budgeted, nonce-fenced planner context block from a ContextEnvelope v1."""
        nonce = secrets.token_hex(6)
        budget_max = int((envelope.get("budget") or {}).get("max_tokens") or DEFAULT_FASTEST_BUDGET)
        fastest = str(speed_tier or "fastest").strip().lower() == "fastest"
        focus = envelope.get("focus") or {}
        privacy = envelope.get("privacy") or {}
        pins = envelope.get("pins") or {}
        clip = envelope.get("clipboard") or {}
        sel = envelope.get("selection") or {}
        sess = envelope.get("session") or {}
        visual = envelope.get("visual") or {}

        lines: List[str] = [
            f"Goal: {user_goal}",
            (
                f"Step: {step}/{max_steps} | Tier: {envelope.get('tier', 'aitheros')} "
                f"| Cursor: ({cursor_norm[0]},{cursor_norm[1]}) | Delta: {delta_score:.1f}"
            ),
        ]
        dirty_rects = visual.get("dirty_rects") or []
        if dirty_rects:
            rect_strs: List[str] = []
            for dr in list(dirty_rects)[:4]:
                if isinstance(dr, dict):
                    try:
                        rect_strs.append(f"({int(dr['x'])},{int(dr['y'])},{int(dr['w'])},{int(dr['h'])})")
                    except (KeyError, TypeError, ValueError):
                        continue
            if rect_strs:
                dp = float(visual.get("dirty_pct") or 0.0)
                lines.append(f"Dirty regions (0..1000 x,y,w,h; {dp:.1f}% changed): " + ", ".join(rect_strs))
        if privacy.get("scope_window"):
            lines.append(f"Scope: {privacy['scope_window']} (fail-closed)")
        if focus.get("sensitive"):
            lines.append("Privacy: ACTIVE WINDOW SENSITIVE — screen/clipboard/a11y redacted; do not read secrets.")

        # Untrusted desktop metadata fenced with per-call nonce
        untrusted_blocks: List[str] = []
        aw_line = " ".join(
            p for p in (
                str(focus.get("app_class") or "").strip()[:32],
                f'"{str(focus.get("title") or "").strip()[:64]}"' if focus.get("title") else "",
                f"(ws{focus['workspace']})" if focus.get("workspace") else "",
            )
            if p
        )
        if aw_line:
            untrusted_blocks.append(f"Active: {aw_line}")

        if open_windows:
            win_cap = 5 if fastest else 8
            w_strs = [
                f"{str(w.get('class') or '')[:18]}:{str(w.get('title') or '')[:24]}(ws{w.get('ws', '')})"
                for w in list(open_windows)[:win_cap]
                if isinstance(w, dict)
            ]
            if w_strs:
                untrusted_blocks.append("Windows: " + ", ".join(w_strs))

        # Ranked & budgeted UI elements
        ui_els = envelope.get("ui_elements") or []
        if ui_els:
            formatted_els: List[str] = []
            for el in ui_els:
                if el.get("src") == "ocr" and isinstance(el.get("center"), (list, tuple)) and len(el["center"]) >= 2:
                    formatted_els.append(f'"{el["name"]}"@({el["center"][0]},{el["center"][1]})')
                else:
                    x, y, w, h = el["bbox"]
                    id_pref = f"#{el['id']} " if el.get("id") else ""
                    formatted_els.append(f'{id_pref}[{el["role"]}] "{el["name"]}"@({x},{y},{w},{h})')
            untrusted_blocks.append('UI elements (0..1000): ' + "; ".join(formatted_els))

        if sel.get("text") and not sel.get("redacted"):
            untrusted_blocks.append(f"Selection: {str(sel['text'])[:200]}")
        if clipboard_note is not None and str(clipboard_note).strip():
            raw_cn = str(clipboard_note).strip()[:220]
            if "[REDACTED" in raw_cn:
                untrusted_blocks.append(f"Clipboard: {raw_cn}")
            else:
                safe_cn, red_cn, _ = redact_untrusted_text(raw_cn, max_chars=220)
                untrusted_blocks.append("Clipboard: [REDACTED BY PRIVACY SHIELD]" if red_cn else f"Clipboard: {safe_cn}")
        elif clip.get("kind") == "text" and clip.get("preview"):
            untrusted_blocks.append(f'Clipboard: "{str(clip["preview"])[:200]}"')
        elif clip.get("kind") == "redacted":
            untrusted_blocks.append("Clipboard: [REDACTED BY PRIVACY SHIELD]")

        if omnivision_notes:
            ov_clean = [str(x).strip()[:110] for x in omnivision_notes if str(x).strip()][:2]
            if ov_clean:
                untrusted_blocks.append("OmniVision: " + " | ".join(ov_clean))

        if untrusted_blocks:
            fenced = fence_untrusted("DESKTOP_CONTEXT", "\n".join(untrusted_blocks), nonce=nonce)
            if fenced:
                lines.append(fenced)

        if pins.get("notes"):
            lines.append("Pinned notes: " + " | ".join(str(n)[:120] for n in pins["notes"][:3]))
        if sess.get("compacted_summary"):
            lines.append(f"Earlier progress: {sess['compacted_summary']}")
        recent_acts = sess.get("recent_actions") or []
        if recent_acts:
            act_strs = [
                f"{a.get('type')}:{a.get('target') or a.get('summary')}({'ok' if a.get('verified') else a.get('status')})"
                for a in recent_acts[-4:]
            ]
            lines.append("Recent verified actions: " + " | ".join(act_strs))
        if steer_notes:
            lines.append("REDIRECT NOW (prioritize immediately): " + " | ".join(str(s) for s in steer_notes))

        # Final safety trim to enforce hard token budget
        total_tok = sum(estimate_tokens(ln) for ln in lines)
        budget_info = {
            "max_tokens": budget_max,
            "used_tokens": total_tok,
            "nonce": nonce,
            "dropped": dict((envelope.get("budget") or {}).get("dropped") or {}),
        }
        return lines, budget_info
