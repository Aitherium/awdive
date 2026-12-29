"""Task-complexity & OS-tier Sovereign Model Router (`aither.model_route.v1`) for awdive.

Routes desktop computer-use, voice turns, UI synthesis, and deep reasoning
requests across local and mesh OpenAI-compatible endpoints while respecting
OS-tier posture (`homeos` | `aitheros` | `uprizeos` | `fairies`), `awzeal` GPU
lease/drain state, EMA latency, and 90-second cooldown demotions.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import ssl
import sys
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .config import DESKTOP_CFG_PATH, LEGACY_DESKTOP_CFG_PATH

MODEL_ROUTE_SCHEMA = "aither.model_route.v1"

TASK_LATENCY_BUDGET_MS: Dict[str, int] = {
    "quick_control": 700,
    "voice_turn": 800,
    "vision_grounding": 1800,
    "ui_synthesis": 3000,
    "deep_reasoning": 4500,
}

CANONICAL_OS_TIER_ALIASES: Dict[str, str] = {
    "homeos": "homeos",
    "home": "homeos",
    "home os": "homeos",
    "hearth": "homeos",
    "family": "homeos",
    "seed": "homeos",
    "aither-hearth": "homeos",
    "hearth-family": "homeos",
    "aitheros": "aitheros",
    "aither": "aitheros",
    "aither os": "aitheros",
    "classic": "aitheros",
    "pro": "aitheros",
    "workstation": "aitheros",
    "uprizeos": "uprizeos",
    "uprize": "uprizeos",
    "uprize os": "uprizeos",
    "uprise": "uprizeos",
    "enterprise": "uprizeos",
    "activity": "uprizeos",
    "spatial": "uprizeos",
    "fairies": "fairies",
    "fairiesos": "fairies",
    "fairies os": "fairies",
    "fairies.space": "fairies",
    "hpc": "fairies",
    "cluster": "fairies",
    "server": "fairies",
}

_QUICK_CONTROL_RE = re.compile(
    r"^(?:click|tap|press|focus|scroll|zoom|open|close|switch|toggle|mute|unmute|"
    r"set|turn|back|forward|reload|refresh|pin|unpin|reset|undo|next|prev(?:ious)?|"
    r"show|hide|lock|dock|recall)\b",
    re.I,
)
_UI_SYNTHESIS_RE = re.compile(
    r"\b(?:ui|layout|dashboard|widget|card|form|panel|theme|design|compose|build|"
    r"create|generate|arrange|customize|configure\s+workspace)\b",
    re.I,
)
_DEEP_REASONING_RE = re.compile(
    r"\b(?:analy[sz]e|compare|debug|diagnose|explain|summarize|research|plan|"
    r"architect|refactor|audit|verify|investigate|why|how|multi[- ]step|workflow)\b",
    re.I,
)

LOW_LATENCY_LOCAL_MODELS: Tuple[str, ...] = (
    "aitherbits-4b",
    "aitherbits-4b-v3-omni",
    "aither-bits-4b",
    "bonsai2-4b",
    "aithercore-3b-omni",
    "aithercore-8b-omni",
    "aithercore-8b-mixed",
    "aithercore-14b-omni",
    "aithercore-14b-mixed",
    "bonsai-local",
)

REASONING_PREFERRED_MODELS: Tuple[str, ...] = (
    "aitherzeal-35b",
    "aitherzeal-35b-v2-128e",
    "aitherzeal-35b-5070",
    "aither-fusion-balanced",
    "aither-fusion-sovereign",
    "aither-vision",
    "aithercore-14b-omni",
    "bonsai2.5-27b",
)


def normalize_os_tier(raw: Any, default: str = "aitheros") -> str:
    key = re.sub(r"\s+", " ", str(raw or "").strip().lower())
    return CANONICAL_OS_TIER_ALIASES.get(key, default)


def read_os_tier(
    *,
    desktop_path: Optional[Path] = None,
    legacy_desktop_path: Optional[Path] = None,
    tier_file: Optional[Path] = None,
    home: Optional[Path] = None,
) -> str:
    """Resolve canonical OS tier (`homeos` | `aitheros` | `uprizeos` | `fairies`).

    Checks `AWSETTINGS_OS_TIER_FILE` / `~/.aither/os-tier.json` and `desktop.json`
    (`~/.config/aither/desktop.json` -> `~/.config/awnix/desktop.json`), newest wins.
    """
    h = Path(home) if home is not None else Path.home()
    env_tf = str(os.environ.get("AWSETTINGS_OS_TIER_FILE") or "").strip()
    tf = Path(tier_file).expanduser() if tier_file is not None else (
        Path(env_tf).expanduser() if env_tf else (h / ".aither" / "os-tier.json")
    )
    dp = Path(desktop_path) if desktop_path is not None else (
        (h / ".config" / "aither" / "desktop.json") if home is not None else DESKTOP_CFG_PATH
    )
    ldp = Path(legacy_desktop_path) if legacy_desktop_path is not None else (
        (h / ".config" / "awnix" / "desktop.json") if home is not None else LEGACY_DESKTOP_CFG_PATH
    )

    candidates: List[Tuple[float, str, Path]] = []
    for kind, path in (("tier", tf), ("desktop", dp), ("desktop", ldp)):
        try:
            if path.is_file():
                candidates.append((path.stat().st_mtime, kind, path))
        except OSError:
            continue

    # Explicit tier_file overrides when desktop paths were not explicitly passed
    candidates.sort(key=lambda item: item[0], reverse=True)
    for _mt, kind, path in candidates:
        try:
            doc = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
            if not isinstance(doc, dict):
                continue
            if kind == "tier":
                raw = doc.get("tier") or doc.get("os_tier") or doc.get("ui_shell")
            else:
                raw = doc.get("ui_shell") or doc.get("tier") or doc.get("ui_mode")
            if raw:
                return normalize_os_tier(raw)
        except (OSError, ValueError):
            continue
    return "aitheros"


def classify_task_complexity(
    goal: str,
    *,
    mode: str = "drive",
    has_frame: bool = True,
    is_voice: bool = False,
) -> Tuple[str, int]:
    """Classify goal complexity into `(task_class, latency_budget_ms)`."""
    clean = " ".join(str(goal or "").strip().split())
    words = clean.split()
    word_count = len(words)
    clean_mode = str(mode or "drive").strip().lower()

    if is_voice and word_count <= 10 and not _DEEP_REASONING_RE.search(clean):
        return ("voice_turn", TASK_LATENCY_BUDGET_MS["voice_turn"])

    if _DEEP_REASONING_RE.search(clean) or len(clean) > 130 or word_count > 22:
        return ("deep_reasoning", TASK_LATENCY_BUDGET_MS["deep_reasoning"])

    if _UI_SYNTHESIS_RE.search(clean):
        return ("ui_synthesis", TASK_LATENCY_BUDGET_MS["ui_synthesis"])

    if word_count <= 6 and (_QUICK_CONTROL_RE.search(clean) or not has_frame or clean_mode == "background"):
        return ("quick_control", TASK_LATENCY_BUDGET_MS["quick_control"])

    if not has_frame and word_count <= 8:
        return ("quick_control", TASK_LATENCY_BUDGET_MS["quick_control"])

    return ("vision_grounding", TASK_LATENCY_BUDGET_MS["vision_grounding"])


def _is_test_runner_unmocked() -> bool:
    if os.environ.get("AWDIVE_TEST_LIVE_AWZEAL"):
        return False
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("AWDIVE_TEST_OFFLINE") or os.environ.get("AITHER_TEST_OFFLINE"):
        return True
    if "unittest" in sys.modules:
        try:
            import unittest
            frame = sys._getframe(1)
            depth = 0
            while frame is not None and depth < 32:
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


def _base_from_url(url_or_base: str) -> str:
    raw = str(url_or_base or "").strip().rstrip("/")
    for suffix in ("/v1/chat/completions", "/chat/completions", "/v1"):
        if raw.endswith(suffix):
            raw = raw[: -len(suffix)]
            break
    return raw.rstrip("/")


def probe_awzeal_capacity(
    base_url: str = "http://127.0.0.1:10000",
    timeout_s: float = 0.35,
    *,
    allow_in_tests: bool = False,
) -> Dict[str, Any]:
    """Fail-soft probe of `awzeal` `/v1/gpu/lease` and `/health` capacity."""
    out: Dict[str, Any] = {
        "online": False,
        "leased": False,
        "draining": False,
        "vram_free_mib": None,
        "active_slots": 0,
        "n_slots": 0,
    }
    base = _base_from_url(base_url)
    if not base:
        return out
    if not allow_in_tests and _is_test_runner_unmocked():
        return out

    parsed = urllib.parse.urlparse(base)
    host = parsed.hostname
    if not host:
        return out
    is_https = parsed.scheme.lower() == "https"
    port = parsed.port or (443 if is_https else 80)
    base_path = parsed.path.rstrip("/")

    ctx = None
    if is_https:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

    for path in ("/v1/gpu/lease", "/health"):
        conn: Optional[http.client.HTTPConnection] = None
        try:
            if is_https:
                conn = http.client.HTTPSConnection(host, port, timeout=float(timeout_s), context=ctx)
            else:
                conn = http.client.HTTPConnection(host, port, timeout=float(timeout_s))
            conn.request("GET", f"{base_path}{path}", headers={"Accept": "application/json"})
            resp = conn.getresponse()
            raw = resp.read(65536).decode("utf-8", errors="replace") or "{}"
            if resp.status < 200 or resp.status >= 300:
                continue
            doc = json.loads(raw)
            if not isinstance(doc, dict):
                continue
            out["online"] = True
            if "leased" in doc:
                out["leased"] = bool(doc.get("leased"))
            if "draining" in doc:
                out["draining"] = bool(doc.get("draining"))
            if doc.get("vram_free_mib") is not None:
                try:
                    out["vram_free_mib"] = float(doc["vram_free_mib"])
                except (TypeError, ValueError):
                    pass
            elif isinstance(doc.get("gpu"), dict) and doc["gpu"].get("vram_free_mb") is not None:
                try:
                    out["vram_free_mib"] = float(doc["gpu"]["vram_free_mb"])
                except (TypeError, ValueError):
                    pass
            if doc.get("active_slots") is not None:
                out["active_slots"] = int(doc["active_slots"] or 0)
            if doc.get("n_slots") is not None:
                out["n_slots"] = int(doc["n_slots"] or 0)
        except Exception:
            continue
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return out


def _is_heavy_model(model: str) -> bool:
    ml = str(model or "").strip().lower()
    return any(tok in ml for tok in ("35b", "27b", "70b", "284b", "32b"))


def _is_fast_local_model(model: str) -> bool:
    ml = str(model or "").strip().lower()
    if ml in LOW_LATENCY_LOCAL_MODELS:
        return True
    return ml.startswith(("aitherbits", "aither-bits", "bonsai2-4b", "aithercore-3b", "aithercore-8b", "aithercore-14b"))


def _is_loopback(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(str(url or "")).hostname or "").strip().lower()
    except Exception:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


def order_candidates_by_policy(
    candidates: Sequence[Tuple[str, str]],
    *,
    task_class: str = "vision_grounding",
    os_tier: str = "aitheros",
    preference: str = "auto",
    awzeal_cap: Optional[Dict[str, Any]] = None,
) -> List[Tuple[str, str]]:
    """Reorder `(url, model)` candidates by task complexity, OS tier, user preference, and awzeal GPU capacity."""
    pref = str(preference or "auto").strip().lower()
    tier = normalize_os_tier(os_tier)
    cap = awzeal_cap if isinstance(awzeal_cap, dict) else {}
    awzeal_busy = bool(cap.get("draining") or cap.get("leased"))
    vram_free = cap.get("vram_free_mib")
    low_vram = isinstance(vram_free, (int, float)) and float(vram_free) < 12000.0

    scored: List[Tuple[Tuple[int, int, int], Tuple[str, str]]] = []
    for idx, (url, model) in enumerate(candidates):
        u_low = str(url or "").lower()
        m_low = str(model or "").lower()
        is_10000 = "127.0.0.1:10000" in u_low or "localhost:10000" in u_low
        is_8150 = ":8150" in u_low
        is_local = _is_loopback(u_low)
        heavy = _is_heavy_model(m_low)
        fast_local = _is_fast_local_model(m_low)

        prio = 50
        # 1. Explicit user/voice preference override
        if pref and pref not in ("auto", "default"):
            if pref in ("fast", "quick", "local"):
                if fast_local or is_10000:
                    prio -= 30
                if heavy:
                    prio += 20
            elif pref in ("reasoning", "deep", "heavy", "fusion"):
                if heavy or is_8150:
                    prio -= 30
            elif pref == "vision":
                if "vision" in m_low or "omni" in m_low or "aitherbits" in m_low:
                    prio -= 25
            elif pref == "balanced":
                if "14b" in m_low or "balanced" in m_low or is_8150:
                    prio -= 20
            elif pref in m_low:
                prio -= 40

        # 2. Task complexity adjustments
        if task_class in ("quick_control", "voice_turn"):
            if is_local and fast_local:
                prio -= 20
            elif is_10000:
                prio -= 12
            if heavy:
                prio += 15
        elif task_class in ("ui_synthesis", "deep_reasoning"):
            if is_8150 or heavy or "balanced" in m_low or "fusion" in m_low:
                prio -= 18
            elif is_10000 and "14b" in m_low:
                prio -= 10
        else:  # vision_grounding
            if is_10000 and ("omni" in m_low or "aitherbits" in m_low):
                prio -= 15
            elif is_10000:
                prio -= 12
            elif is_8150 and "vision" in m_low:
                prio -= 8

        # 3. OS-tier policy adjustments
        if tier == "homeos":
            if fast_local or is_10000:
                prio -= 12
            if heavy:
                prio += 18
        elif tier == "fairies" and task_class in ("deep_reasoning", "ui_synthesis"):
            if is_8150 or heavy:
                prio -= 10

        # 4. Live awzeal GPU lease / draining demotion
        busy_rank = 1 if (is_10000 and awzeal_busy) else 0
        if is_10000 and awzeal_busy:
            prio += 40
        if heavy and (awzeal_busy or low_vram):
            prio += 35

        scored.append(((busy_rank, prio, idx), (url, model)))

    scored.sort(key=lambda item: item[0])
    return [pair for _, pair in scored]


def build_model_route(
    *,
    task_class: str,
    os_tier: str,
    selected_model: str,
    selected_endpoint: str,
    fallback_chain: Sequence[Tuple[str, str]] = (),
    reason: str = "",
    fallback_used: bool = False,
    latency_budget_ms: Optional[int] = None,
    preference: str = "auto",
) -> Dict[str, Any]:
    """Build canonical `aither.model_route.v1` descriptor."""
    tc = str(task_class or "vision_grounding")
    tier = normalize_os_tier(os_tier)
    budget = int(latency_budget_ms if latency_budget_ms is not None else TASK_LATENCY_BUDGET_MS.get(tc, 1800))
    chain: List[Dict[str, str]] = []
    for u, m in fallback_chain:
        if u and m and (u != selected_endpoint or m != selected_model):
            chain.append({"url": str(u), "model": str(m)})
    return {
        "schema": MODEL_ROUTE_SCHEMA,
        "task_class": tc,
        "os_tier": tier,
        "latency_budget_ms": budget,
        "selected_model": str(selected_model or ""),
        "selected_endpoint": str(selected_endpoint or ""),
        "fallback_chain": chain,
        "reason": str(reason or f"{tc} on {tier}"),
        "fallback_used": bool(fallback_used),
        "preference": str(preference or "auto"),
    }


__all__ = [
    "CANONICAL_OS_TIER_ALIASES",
    "LOW_LATENCY_LOCAL_MODELS",
    "MODEL_ROUTE_SCHEMA",
    "REASONING_PREFERRED_MODELS",
    "TASK_LATENCY_BUDGET_MS",
    "build_model_route",
    "classify_task_complexity",
    "normalize_os_tier",
    "order_candidates_by_policy",
    "probe_awzeal_capacity",
    "read_os_tier",
]
