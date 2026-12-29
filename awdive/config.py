"""Configuration, settings persistence, schema migrations, and live 4-tier OS theme sync."""
from __future__ import annotations

import copy
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Tuple

HOME = Path.home()
RT_DIR = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
CFG_DIR = HOME / ".config" / "awnix"
AITHER_CFG_DIR = HOME / ".config" / "aither"
AWDIVE_CFG_PATH = CFG_DIR / "awdive.json"
# Canonical live desktop config path (~/.config/aither/desktop.json per shell-contract),
# with legacy fallback to ~/.config/awnix/desktop.json when absent.
DESKTOP_CFG_PATH = AITHER_CFG_DIR / "desktop.json"
LEGACY_DESKTOP_CFG_PATH = CFG_DIR / "desktop.json"
DARKGLASS_LIVE_PATH = CFG_DIR / "theme" / "darkglass-live.json"
STATE_DIR = HOME / ".local" / "state" / "awnix" / "awdive"
SOCK_PATH = RT_DIR / "awdive.sock"
PID_PATH = RT_DIR / "awdive.pid"
HTTP_PORT = int(
    os.environ.get("AWDIVE_PORT")
    or os.environ.get("AWNIX_AWDIVE_PORT")
    or os.environ.get("AWNIX_AITHERDIVE_PORT")
    or "9452"
)
HTTP_HOST = "127.0.0.1"

CONFIG_SCHEMA_VERSION = 2

_STALE_V1_PINNED_MODELS = frozenset({"aitherbits-4b-v3-omni", "aither-bits-4b", "bonsai-selfhost"})

DEFAULT_CONFIG: Dict[str, Any] = {
    "schema": CONFIG_SCHEMA_VERSION,
    "mode": "drive",              # "drive" (autonomous) | "guide" (annotations only)
    "speed_tier": "fastest",      # "balanced" (1280px) | "fastest" (960px + batching)
    "cursor_speed": "fast",       # "smooth" | "fast" | "instant"
    "overlay_color": "auto",      # "auto" (syncs to HomeOS/AitherOS/UprizeOS/FAIRIES) | hex "#10b981"
    "voice_feedback": True,       # speak concise replies / narration via local TTS
    "auto_listen": False,         # auto-start mic when HUD opens via Ctrl+Space
    "takeover_threshold_px": 22,  # physical mouse drift px that yields control to user
    "safety_pause_s": 4.0,        # countdown pause before high-impact actions
    "require_confirm_high_risk": True,
    "max_steps": 18,
    "stream_fps": 4.0,
    "vision_url": "",             # empty = auto-discover fastest live vision lane
    "vision_model": "",           # empty = auto-select (active local omni / mmproj)
    "vision_endpoints": [],       # optional failover vision endpoints (e.g. AitherMesh peers)
    "privacy_mask": True,         # redact sensitive windows (password managers, banking, .env)
    "scope_window": "",           # empty = full monitor; class/title restricts capture scope
    "send_dirty_crops": True,     # attach 32-aligned high-res dirty crop on localized UI changes
    "use_prefix_cache": True,     # keep rolling prefix-KV session + cache_prompt=True
    "grounder_url": "",           # empty = disabled; "auto" or URL enables 2-tier fast grounder
    "grounder_model": "",         # empty = auto-select (verified against live /v1/models)
    "stt_ws_url": "",             # optional streaming WebSocket STT endpoint
    "local_first_ms": 1800,       # EMA latency threshold (ms) to prioritize healthy local lanes
    "stt_url": f"http://127.0.0.1:{os.environ.get('AWNIX_STT_PORT', '10004')}/v1/audio/transcriptions",
    "tts_url": f"http://127.0.0.1:{os.environ.get('AWNIX_STT_PORT', '10004')}/v1/audio/speech",
    "agent_url": f"http://127.0.0.1:{os.environ.get('AWNIX_AGENT_PORT', '10001')}/chat",
    # Computer-Use Context Management defaults (shared with context_manager / Action Bar)
    "context_token_budget_fastest": 900,
    "context_token_budget_balanced": 1800,
    "context_pin_window": "",
    "context_redact_clipboard": True,
    "context_max_history_turns": 6,
}

OVERLAY_COLOR_PRESETS: Dict[str, Tuple[str, str]] = {
    "auto": ("Auto (OS Theme)", ""),
    "hearth": ("Hearth Amber", "#f4a261"),
    "uprize": ("UprizeOS Emerald", "#10b981"),
    "aither": ("AitherOS Cyan", "#00e5ff"),
    "fairies": ("FAIRIES Gold", "#e8b04a"),
    "amber": ("Solar Amber", "#f59e0b"),
    "rose": ("Crimson Pulse", "#fb7185"),
    "violet": ("Amethyst", "#a855f7"),
}


def hex_to_rgb01(hex_color: str, fallback: Tuple[float, float, float] = (0.063, 0.725, 0.506)) -> Tuple[float, float, float]:
    raw = str(hex_color or "").strip().lstrip("#")
    if len(raw) == 3:
        raw = "".join(c * 2 for c in raw)
    if len(raw) != 6:
        return fallback
    try:
        return (int(raw[0:2], 16) / 255.0, int(raw[2:4], 16) / 255.0, int(raw[4:6], 16) / 255.0)
    except ValueError:
        return fallback


def _is_local_10000_url(url: Any) -> bool:
    u = str(url or "").strip().lower()
    return "127.0.0.1:10000" in u or "localhost:10000" in u


def _migrate_v1_to_v2(cfg: Dict[str, Any]) -> bool:
    """One-time schema 1 -> 2 migration repairing stale local model pins & 8000ms threshold.

    Preserves all later explicit user opt-ins once `schema >= 2`.
    """
    try:
        ver = int(cfg.get("schema") or 1)
    except (TypeError, ValueError):
        ver = 1
    if ver >= CONFIG_SCHEMA_VERSION:
        return False

    v_url = str(cfg.get("vision_url") or "").strip()
    v_model = str(cfg.get("vision_model") or "").strip().lower()
    if (not v_url or _is_local_10000_url(v_url)) and v_model in _STALE_V1_PINNED_MODELS:
        cfg["vision_model"] = ""

    g_url = str(cfg.get("grounder_url") or "").strip()
    g_model = str(cfg.get("grounder_model") or "").strip().lower()
    if _is_local_10000_url(g_url) and g_model in _STALE_V1_PINNED_MODELS:
        cfg["grounder_url"] = "auto"
        cfg["grounder_model"] = ""

    try:
        lfm = float(cfg.get("local_first_ms") or DEFAULT_CONFIG["local_first_ms"])
        if lfm >= 5000.0:
            cfg["local_first_ms"] = DEFAULT_CONFIG["local_first_ms"]
    except (TypeError, ValueError):
        cfg["local_first_ms"] = DEFAULT_CONFIG["local_first_ms"]

    cfg["schema"] = CONFIG_SCHEMA_VERSION
    return True


def load_config(path: Path = AWDIVE_CFG_PATH) -> Dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    migrated = False
    target_write_path: Path | None = None
    try:
        read_path = path
        if not read_path.is_file() and path == AWDIVE_CFG_PATH:
            legacy = CFG_DIR / "aitherdive.json"
            if legacy.is_file():
                read_path = legacy
        if read_path.is_file():
            raw = json.loads(read_path.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(raw, dict):
                if "schema" not in raw:
                    cfg["schema"] = 1
                for k, v in raw.items():
                    if k in cfg or k == "schema":
                        cfg[k] = v
                migrated = _migrate_v1_to_v2(cfg)
                if migrated and read_path == path:
                    target_write_path = path
    except Exception:
        pass

    if migrated and target_write_path is not None:
        try:
            save_config(cfg, path=target_write_path)
        except Exception:
            pass
    return cfg


def save_config(cfg: Dict[str, Any], path: Path = AWDIVE_CFG_PATH) -> Dict[str, Any]:
    merged = copy.deepcopy(DEFAULT_CONFIG)
    merged.update(cfg)
    try:
        merged["schema"] = max(CONFIG_SCHEMA_VERSION, int(merged.get("schema") or CONFIG_SCHEMA_VERSION))
    except (TypeError, ValueError):
        merged["schema"] = CONFIG_SCHEMA_VERSION
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return merged


def normalize_ui_shell(raw: Any) -> str:
    shell = str(raw or "aitheros").strip().lower()
    if shell in ("hearth", "homeos", "home", "hearth-family", "aither-hearth", "family", "seed"):
        return "hearth"
    if shell in ("fairies", "fairy", "hpc", "cluster"):
        return "fairies"
    if shell in ("uprizeos", "uprize", "enterprise", "activity"):
        return "uprizeos"
    return "aitheros"


def load_os_theme(
    cfg: Dict[str, Any] | None = None,
    *,
    darkglass_path: Path = DARKGLASS_LIVE_PATH,
    desktop_path: Path = DESKTOP_CFG_PATH,
) -> Dict[str, Any]:
    """Load live theme and brand identity from HomeOS / AitherOS / UprizeOS / FAIRIES."""
    theme: Dict[str, Any] = {
        "preset": "aitheros",
        "ui_shell": "aitheros",
        "layout_mode": "command",
        "brand_name": "AitherOS",
        "kicker_brand": "AITHEROS",
        "kicker_glyph": "◆",
        "bg_deep": "#080a0c",
        "bg_base": "#0e1115",
        "bg_surface": "#141920",
        "bg_elevated": "#1d2530",
        "fg": "#f3f6f9",
        "fg_dim": "#cbd5e1",
        "muted": "#7b8794",
        "accent": "#00e5ff",
        "accent_alt": "#38bdf8",
        "good": "#34d399",
        "warn": "#f59e0b",
        "urgent": "#fb7185",
        "border": "#1f2937",
        "opacity": 0.94,
        "radius": 12,
    }
    try:
        if darkglass_path.is_file():
            dg = json.loads(darkglass_path.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(dg, dict):
                for k in (
                    "preset", "bg_deep", "bg_base", "bg_surface", "bg_elevated",
                    "fg", "fg_dim", "muted", "accent", "accent_alt", "good",
                    "warn", "urgent", "border", "opacity", "radius",
                    "kicker_brand", "kicker_glyph",
                ):
                    if k in dg and dg[k] is not None:
                        theme[k] = dg[k]
                if dg.get("name"):
                    theme["brand_name"] = str(dg["name"])
    except Exception:
        pass

    eff_desktop = desktop_path
    if not eff_desktop.is_file() and desktop_path == DESKTOP_CFG_PATH and LEGACY_DESKTOP_CFG_PATH.is_file():
        eff_desktop = LEGACY_DESKTOP_CFG_PATH

    try:
        if eff_desktop.is_file():
            dc = json.loads(eff_desktop.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(dc, dict):
                shell = normalize_ui_shell(dc.get("ui_shell") or dc.get("ui_mode") or "aitheros")
                theme["ui_shell"] = shell

                lm = str(dc.get("layout_mode") or "").strip().lower()
                mods = dc.get("modules") if isinstance(dc.get("modules"), dict) else {}
                if shell in ("hearth", "fairies"):
                    is_zen = lm in ("minimal", "zen")
                else:
                    is_zen = lm in ("minimal", "zen") or (
                        not lm
                        and isinstance(mods, dict)
                        and not mods.get("left_rail", True)
                        and not mods.get("mmo_hotbar", True)
                    )
                theme["layout_mode"] = "zen" if is_zen else "command"

                if shell == "hearth":
                    cur_preset = str(theme.get("preset") or "").lower()
                    if cur_preset != "hearth":
                        theme["preset"] = "hearth"
                        theme["bg_deep"] = "#050404"
                        theme["bg_base"] = "#0a0807"
                        theme["bg_surface"] = "#120e0c"
                        theme["bg_elevated"] = "#1b1512"
                        theme["accent"] = "#f4a261"
                        theme["accent_alt"] = "#e07a5f"
                        theme["warn"] = "#ffcf5c"
                        theme["border"] = "#2a1f1a"
                    theme["brand_name"] = "Zen · Hearth" if is_zen else "Hearth"
                    theme["kicker_brand"] = "ZEN · HEARTH" if is_zen else "HEARTH"
                    theme["kicker_glyph"] = "✦" if is_zen else "✿"
                elif shell == "uprizeos":
                    if str(theme.get("preset") or "").lower() in ("aitheros", "hearth", "fairies", ""):
                        theme["preset"] = "uprizeos"
                        theme["bg_deep"] = "#080a0c"
                        theme["bg_base"] = "#0e1115"
                        theme["accent"] = "#10b981"
                        theme["accent_alt"] = "#f97316"
                    theme["brand_name"] = "Zen · UprizeOS" if is_zen else "UprizeOS"
                    theme["kicker_brand"] = "ZEN · UPRIZEOS" if is_zen else "UPRIZEOS"
                    theme["kicker_glyph"] = "✦" if is_zen else "▲"
                elif shell == "fairies":
                    if str(theme.get("preset") or "").lower() != "fairies":
                        theme["preset"] = "fairies"
                        theme["bg_deep"] = "#040610"
                        theme["bg_base"] = "#080c1c"
                        theme["bg_surface"] = "#0e142a"
                        theme["bg_elevated"] = "#161f3d"
                        theme["accent"] = "#e8b04a"
                        theme["accent_alt"] = "#38bdf8"
                        theme["border"] = "#1e293b"
                    theme["brand_name"] = "Zen · FAIRIES" if is_zen else "✦ FAIRIES"
                    theme["kicker_brand"] = "ZEN · FAIRIES" if is_zen else "FAIRIES"
                    theme["kicker_glyph"] = "✦"
                else:
                    # Guard against stale uprizeos/hearth/fairies darkglass-live.json after switching back to AitherOS/Zen
                    if str(theme.get("preset") or "").lower() in ("uprizeos", "hearth", "fairies"):
                        theme["preset"] = "aitheros"
                        theme["bg_deep"] = "#080a0c"
                        theme["bg_base"] = "#0e1115"
                        theme["accent"] = "#00e5ff"
                        theme["accent_alt"] = "#38bdf8"
                    if is_zen:
                        theme["brand_name"] = "Zen Mode"
                        theme["kicker_brand"] = "ZEN"
                        theme["kicker_glyph"] = "✦"
                    else:
                        if str(theme.get("kicker_brand") or "").upper() in (
                            "", "UPRIZEOS", "HEARTH", "FAIRIES", "ZEN", "ZEN · UPRIZEOS", "ZEN · HEARTH", "ZEN · FAIRIES"
                        ):
                            theme["brand_name"] = "AitherOS"
                            theme["kicker_brand"] = "AITHEROS"
                            theme["kicker_glyph"] = "◆"
    except Exception:
        pass

    # Apply explicit user overlay accent override if configured
    if cfg:
        ov = str(cfg.get("overlay_color") or "auto").strip().lower()
        if ov != "auto":
            if ov in OVERLAY_COLOR_PRESETS and OVERLAY_COLOR_PRESETS[ov][1]:
                theme["accent"] = OVERLAY_COLOR_PRESETS[ov][1]
            elif ov.startswith("#") and len(ov) in (4, 7):
                theme["accent"] = ov

    theme["accent_rgb"] = hex_to_rgb01(str(theme["accent"]))
    theme["accent_alt_rgb"] = hex_to_rgb01(str(theme["accent_alt"]), theme["accent_rgb"])
    theme["warn_rgb"] = hex_to_rgb01(str(theme["warn"]), (0.96, 0.62, 0.04))
    theme["urgent_rgb"] = hex_to_rgb01(str(theme["urgent"]), (0.98, 0.44, 0.52))
    theme["loaded_at"] = time.time()
    return theme
