"""Pre-warmed awdive daemon: GTK4 HUD + Click-Through Overlay + Unix Socket + HTTP API (:9452)."""
from __future__ import annotations

import atexit
import base64
import importlib
import inspect
import json
import os
import re
import signal
import socket
import stat
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import __version__
from . import overlay_hud as _overlay_hud
from .overlay_hud import AnnotationOverlayWindow, AwdiveHudWindow, GLib, Gtk

from .agent_engine import AwdiveEngine, is_high_risk_action
from .config import (
    AWDIVE_CFG_PATH,
    DARKGLASS_LIVE_PATH,
    DESKTOP_CFG_PATH,
    HTTP_HOST,
    HTTP_PORT,
    PID_PATH,
    SOCK_PATH,
    STATE_DIR,
    load_config,
    load_os_theme,
    save_config,
)
from . import model_router, os_control
from .context_manager import (
    ContextManager,
    TIER_CONTEXT_POLICIES,
    detect_secret_text,
    is_sensitive_window_meta,
    normalize_tier,
    scrub_inline_secrets,
)
from .omnivision_neurons import OmniVisionNeuronBridge
from .sandbox_dive import SandboxManager
from .screen_stream import ScreenFrame
from .voice_io import VoiceIO
from .wayland_input import (
    enter_takeover_submap,
    get_active_window_info,
    hyprctl,
    monitor_logical_bounds,
    reset_takeover_submap,
)

ESC_DOUBLE_TAP_WINDOW_S = 0.55
VALID_MODES = ("drive", "guide", "background")
VOICE_CHAT_PROMPT_PREFIX = "[Voice mode on HomeOS — reply in 1-3 concise spoken sentences.]"
VOICE_CHAT_TIMEOUT_S = 75.0

_WAKE_PREFIX_RE = re.compile(
    r"^(?:(?:hey|hi|ok|okay|yo|hello)\s*,?\s*)?aither\b[\s,.:;!?-]*",
    re.IGNORECASE,
)
_EXPLICIT_GUI_DIRECTIVE_RE = re.compile(
    r"^(?:(?:please|can\s+you|could\s+you|would\s+you|will\s+you)\s+)?"
    r"(?:use\s+awdive\b|awdive\b|drive(?:\s+my\s+screen|\s+this|\s+to)?\b|"
    r"guide\s+(?:me|us|this|through|to)\b|highlight\b|annotate\b|"
    r"point\s+(?:at|to)\b|show\s+me\s+where\b)",
    re.IGNORECASE,
)
_CONVERSATIONAL_OPENER_RE = re.compile(
    r"^(?:"
    r"what(?:'s|s|\s+is|\s+are|\s+was|\s+were|\s+do|\s+does|\s+did|\s+window|\s+app|\s+time|\s+weather|\s+about)?\b|"
    r"who(?:'s|s|\s+is|\s+are)?\b|"
    r"where(?:'s|s|\s+is|\s+are)?\b|"
    r"when(?:'s|s|\s+is|\s+are|\s+did)?\b|"
    r"why(?:'s|s|\s+is|\s+are|\s+did|\s+do)?\b|"
    r"how(?:'s|s|\s+is|\s+are|\s+do|\s+does|\s+did|\s+much|\s+many|\s+long|\s+far|\s+old|\s+to)?\b|"
    r"is\s+(?:there|my|the|it|this|that)\b|"
    r"are\s+(?:there|my|the|we|you)\b|"
    r"do\s+(?:you|we|i)\b|does\s+|did\s+|have\s+i\b|has\s+|should\s+i\b|"
    r"ask\s+|tell\s+me\b|explain\b|summarize\b|summarise\b|"
    r"check\s+(?:my|the|if|whether|on|status|gpu|cpu|temp|temperature|mail|email|calendar|weather|fleet|build|ci|pr|prs|nodes|messages|inbox|notifications|disk|memory|ram|battery)\b|"
    r"describe\b|list\s+my\b|read\s+my\b|"
    r"give\s+me\s+(?:a\s+)?(?:summary|update|status|report|overview|idea|list|recipe|joke|fact)\b|"
    r"status\s+of\b|report\s+on\b|"
    r"hello\b|hi\b|hey\b|good\s+(?:morning|afternoon|evening|night)\b|thanks\b|thank\s+you\b"
    r")",
    re.IGNORECASE,
)
_POLITE_PREFIX_RE = re.compile(
    r"^(?:please|can\s+you|could\s+you|would\s+you|will\s+you|go\s+ahead\s+and|help\s+me|just)\s+",
    re.IGNORECASE,
)
_GUI_ACTION_VERB_RE = re.compile(
    r"^(?:"
    r"(?:(?:left|right|middle|double|triple)[\s-]*)?click\b|"
    r"tap\b|press\b|hit\s+(?:enter|return|escape|esc|tab|space|backspace|delete|ctrl|alt|super|key)\b|"
    r"type\b|write\s+(?:in|into)\b|enter\s+(?:text|my|the|in|into)\b|"
    r"paste\b|copy\b|cut\b|scroll\b|swipe\b|drag\b|drop\b|hover\b|"
    r"move\s+(?:the\s+)?(?:mouse|cursor|pointer|window)\b|"
    r"focus\b|maximize\b|maximise\b|minimize\b|minimise\b|restore\s+(?:the\s+)?window\b|"
    r"snap\s+(?:left|right|window)\b|resize\b|"
    r"close\s+(?:this|the|that|current|active)?\s*(?:window|tab|app|application|dialog|popup|modal|menu)\b|"
    r"(?:reopen|new|next|prev(?:ious)?)\s+tab\b|"
    r"switch\s+(?:to\s+)?(?:tab|window|workspace|app|firefox|chrome|chromium|brave|terminal|vscode|code|slack|discord|browser)\b|"
    r"navigate\s+(?:to|back|forward)\b|"
    r"go\s+(?:back|forward|to\s+(?:https?://|[a-z0-9.-]+\.(?:com|org|net|io|ai|dev|app|gov|edu)\b|the\s+(?:next|previous|back|home|settings|menu|tab|page|url|address|bar|top|bottom)))\b|"
    r"open\s+(?:the\s+)?(?:app|application|menu|launcher|settings|browser|terminal|console|shell|files?|folder|directory|tab|window|url|link|website|page|firefox|chrome|chromium|brave|edge|safari|vscode|code|editor|slack|discord|spotify|calculator|notes|calendar|mail|email|blender|obs|steam|gimp|libreoffice|homeos|aitheros|uprizeos|https?://|[a-z0-9.-]+\.(?:com|org|net|io|ai|dev)\b)|"
    r"launch\s+|fill\s+(?:in|out)\b|submit\s+(?:the\s+)?(?:form|button|page)\b|"
    r"select\s+(?:all\b|the\s+.+?\b(?:button|tab|menu|item|option|dropdown|field|box|checkbox|radio|link|file|folder)\b)|"
    r"check\s+the\s+(?:box|checkbox)\b|uncheck\b|toggle\s+the\s+(?:switch|checkbox|button|menu)\b|"
    r"take\s+a\s+screenshot\b|screenshot\b|find\s+and\s+click\b"
    r")",
    re.IGNORECASE,
)


def is_gui_computer_use_request(text: str) -> bool:
    """Return True when spoken text is an explicit GUI screen-action request, False for conversational agent chat."""
    clean = " ".join(str(text or "").split()).strip()
    if not clean:
        return False
    stripped = _WAKE_PREFIX_RE.sub("", clean).strip()
    if not stripped:
        return False
    if _EXPLICIT_GUI_DIRECTIVE_RE.match(stripped):
        return True
    if _CONVERSATIONAL_OPENER_RE.match(stripped):
        return False

    core = stripped
    for _ in range(2):
        nxt = _POLITE_PREFIX_RE.sub("", core).strip()
        if nxt == core or not nxt:
            break
        core = nxt

    if _EXPLICIT_GUI_DIRECTIVE_RE.match(core):
        return True
    if _CONVERSATIONAL_OPENER_RE.match(core):
        return False

    ig = _load_optional_awdive_module("instant_grammar")
    match_fn = getattr(ig, "match_instant_command", None) if ig is not None else None
    if callable(match_fn):
        try:
            m = match_fn(core)
            if m is not None:
                acts = getattr(m, "actions", None) or []
                if any(isinstance(a, dict) and str(a.get("type") or "").lower() != "os_control" for a in acts):
                    return True
        except Exception:
            pass

    return bool(_GUI_ACTION_VERB_RE.match(core))


def _read_aither_daemon_token(home: Optional[Path] = None) -> str:
    env_tok = str(os.environ.get("AITHER_DAEMON_TOKEN") or "").strip()
    if env_tok:
        return env_tok
    candidates: List[Path] = []
    env_path = str(os.environ.get("AITHER_DAEMON_TOKEN_PATH") or "").strip()
    if env_path:
        candidates.append(Path(env_path).expanduser())
    h = home if home is not None else Path.home()
    candidates.append(h / ".aither" / "daemon-token")
    candidates.append(Path(f"/run/user/{os.getuid()}/aither/daemon-token"))
    for tp in candidates:
        try:
            if tp.is_file():
                tok = tp.read_text(encoding="utf-8", errors="ignore").strip()
                if tok:
                    return tok
        except OSError:
            continue
    return ""

# Minimal fallback hard-deny patterns used ONLY when safety_gate.py is not yet present.
_FALLBACK_HARD_DENY_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    (
        "remote_pipe_shell",
        re.compile(
            r"\b(?:curl|wget)\b[^\r\n]*?(?:\|\s*(?:[\w/.-]*/)?(?:(?:ba|z|da|k|a|c|tc)?sh|fish|eval|source)\b"
            r"|>\s*>\(\s*(?:[\w/.-]*/)?(?:(?:ba|z|da|k)?sh|fish)\b)"
            r"|\b(?:(?:ba|z|da|k)?sh|fish|eval|source)\b[^\r\n]*?(?:\$\(|<\(|`)\s*[^\r\n]*\b(?:curl|wget)\b",
            re.IGNORECASE,
        ),
    ),
    ("destructive_rm_rf", re.compile(r"\brm\s+-[^\s]*r[^\s]*f|\brm\s+-[^\s]*f[^\s]*r", re.IGNORECASE)),
    ("privileged_sudo", re.compile(r"(?:^|[;&|(\s])sudo\b", re.IGNORECASE)),
    ("raw_disk_format", re.compile(r"\b(?:mkfs(?:\.[a-z0-9]+)?|dd\s+if=)\b", re.IGNORECASE)),
    ("fork_bomb", re.compile(r":\(\)\s*\{")),
    ("world_chmod_root", re.compile(r"\bchmod\s+-R\s+777\s+/")),
)


def _ensure_wayland_env() -> Optional[str]:
    """Ensure WAYLAND_DISPLAY and XDG_RUNTIME_DIR point to a live Wayland socket before GTK init."""
    rt_dir = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    if not os.environ.get("XDG_RUNTIME_DIR") and rt_dir.is_dir():
        os.environ["XDG_RUNTIME_DIR"] = str(rt_dir)

    def _is_socket(p: Path) -> bool:
        try:
            return stat.S_ISSOCK(p.stat().st_mode)
        except OSError:
            return False

    cur = os.environ.get("WAYLAND_DISPLAY", "").strip()
    if cur:
        p = Path(cur) if cur.startswith("/") else (rt_dir / cur)
        if _is_socket(p):
            return cur

    if rt_dir.is_dir():
        try:
            candidates = sorted(
                p for p in rt_dir.iterdir()
                if p.name.startswith("wayland-") and not p.name.endswith(".lock") and _is_socket(p)
            )
        except OSError:
            candidates = []
        if candidates:
            os.environ["WAYLAND_DISPLAY"] = candidates[0].name
            return candidates[0].name
    return cur or None


def _load_optional_awdive_module(mod_name: str) -> Any:
    """Duck-type optional sibling awdive v2.1 modules without merge-order races."""
    pkg = __package__ or "awdive"
    try:
        return importlib.import_module(f"{pkg}.{mod_name}")
    except Exception:
        return None


def _evaluate_action_safety(
    act: Dict[str, Any],
    *,
    target_element: Optional[Dict[str, Any]] = None,
    confirmations_enabled: bool = True,
    os_tier: Optional[str] = None,
) -> Dict[str, str]:
    """Route an action through awdive.safety_gate (falling back cleanly if unavailable)."""
    sg = _load_optional_awdive_module("safety_gate")
    eval_fn = getattr(sg, "evaluate_action", None) if sg is not None else None
    if callable(eval_fn):
        try:
            verdict = eval_fn(
                act,
                target_element=target_element,
                confirmations_enabled=confirmations_enabled,
                os_tier=os_tier,
            )
            return {
                "decision": str(getattr(verdict, "decision", "allow") or "allow").lower(),
                "reason": str(getattr(verdict, "reason", "") or ""),
                "rule": str(getattr(verdict, "rule", "") or ""),
            }
        except TypeError:
            try:
                verdict = eval_fn(
                    act,
                    target_element=target_element,
                    confirmations_enabled=confirmations_enabled,
                )
                return {
                    "decision": str(getattr(verdict, "decision", "allow") or "allow").lower(),
                    "reason": str(getattr(verdict, "reason", "") or ""),
                    "rule": str(getattr(verdict, "rule", "") or ""),
                }
            except Exception:
                pass
        except Exception:
            pass

    # Fallback when safety_gate module is not yet present on disk
    act_type = str(act.get("type") or "").strip().lower()
    if act_type in ("type", "open_app", "open"):
        payload_txt = str(act.get("text") or act.get("app") or act.get("name") or "")
        for rule_name, rx in _FALLBACK_HARD_DENY_PATTERNS:
            if rx.search(payload_txt):
                return {
                    "decision": "deny",
                    "reason": f"Blocked dangerous shell pattern ({rule_name})",
                    "rule": rule_name,
                }
        if act_type == "type" and ("\n" in payload_txt or "\r" in payload_txt):
            return {
                "decision": "confirm",
                "reason": "Typed text contains embedded newline",
                "rule": "embedded_newline",
            }
    hr = is_high_risk_action(act)
    if hr is not None:
        return {
            "decision": "confirm" if confirmations_enabled else "allow",
            "reason": str(hr),
            "rule": "high_risk_action",
        }
    return {"decision": "allow", "reason": "", "rule": "safe"}


def _fallback_format_replay_table(records: List[Dict[str, Any]]) -> str:
    """Render a clean Six Clocks Markdown table if awdive.telemetry is unavailable."""
    if not records:
        return "No Six Clocks telemetry records found."
    header = "| # | Turn | Command | Obs | Net | Inf | Line | Disp | App | Fb | Total (ms) |"
    sep = "|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|"
    rows = [header, sep]
    for idx, rec in enumerate(records, start=1):
        clocks = rec.get("clocks") if isinstance(rec.get("clocks"), dict) else rec

        def _fmt(k: str, _c: Dict[str, Any] = clocks) -> str:
            v = _c.get(k)
            if v is None:
                return "-"
            try:
                return f"{float(v):.1f}"
            except (TypeError, ValueError):
                return str(v)
        cmd_str = str(rec.get("command") or rec.get("action") or "-").replace("|", "\\|")[:42]
        turn = rec.get("turn", "-")
        rows.append(
            f"| {idx} | {turn} | {cmd_str} | {_fmt('observation')} | {_fmt('transport')} | "
            f"{_fmt('inference')} | {_fmt('line')} | {_fmt('dispatch')} | "
            f"{_fmt('app_response')} | {_fmt('feedback')} | {_fmt('total')} |"
        )
    return "\n".join(rows)


def _read_jsonl_records(path: Path) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    records.append(obj)
            except ValueError:
                continue
    except OSError:
        return []
    return records


def _parse_bool(val: Any, default: bool = True) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("true", "1", "yes", "on", "enable", "enabled"):
            return True
        if s in ("false", "0", "no", "off", "disable", "disabled"):
            return False
    return default


class AwdiveDaemon:
    """Owns the GTK4 main loop, HUD/Overlay windows, multimodal engine, voice I/O, and IPC."""

    def __init__(self) -> None:
        self.cfg = self._load_full_config()
        self.theme = load_os_theme(self.cfg)
        self._theme_mtime = self._current_theme_mtime()
        self._started_at = time.time()

        self._submap_lock = threading.Lock()
        self._submap_active = False
        self._last_esc_ts = 0.0
        self._esc_window_s = ESC_DOUBLE_TAP_WINDOW_S
        self._ui_ready = False
        self._mic_session_gen = 0
        self._mic_error_msg = ""

        self.voice = VoiceIO(
            stt_url=str(self.cfg.get("stt_url")),
            tts_url=str(self.cfg.get("tts_url")),
        )
        self.bridge = OmniVisionNeuronBridge()
        self.context_mgr = ContextManager(bridge=self.bridge, cfg=self.cfg)
        self._last_bridge_sig: Optional[Tuple[str, bool, Any, str]] = None
        self._last_instant_scroll: Optional[Tuple[float, float]] = None
        self.engine = AwdiveEngine(
            cfg=self.cfg,
            on_state=lambda st: GLib.idle_add(self._on_engine_state, st),
            on_annotations=lambda sh: GLib.idle_add(self._on_annotations, sh),
            on_ripple=lambda x, y, lbl: GLib.idle_add(self._on_ripple, x, y, lbl),
            on_cursor=lambda x, y, vis: GLib.idle_add(self._on_cursor, x, y, vis),
            on_confirm=lambda info: GLib.idle_add(self._on_confirm, info),
            on_speak=lambda txt: self.voice.speak(txt, enabled=bool(self.cfg.get("voice_feedback", True))),
            omnivision_reader=self._read_omnivision_notes,
        )
        setattr(self.engine, "context_mgr", self.context_mgr)
        self._apply_stream_controls()
        self.sandbox = SandboxManager()
        self._sandbox_auto_owned = False
        self.overlay: Optional[Any] = None
        self.hud: Optional[AwdiveHudWindow] = None
        self._http_server: Optional[ThreadingHTTPServer] = None
        self._sock_server: Optional[socket.socket] = None
        self._pending_os_confirm: Optional[Dict[str, Any]] = None
        self._stop = threading.Event()

    def _get_bridge(self) -> OmniVisionNeuronBridge:
        br = getattr(self, "bridge", None)
        if br is None:
            br = OmniVisionNeuronBridge()
            self.bridge = br
        return br

    def _maybe_bridge(self) -> Optional[OmniVisionNeuronBridge]:
        return getattr(self, "bridge", None)

    def _read_omnivision_notes(self) -> List[str]:
        bridge = self._maybe_bridge()
        if bridge is None:
            return []
        try:
            ctx = bridge.read_omnivision_context(limit=3)
            obs = ctx.get("observations") if isinstance(ctx, dict) else None
            if not isinstance(obs, list):
                return []
            out: List[str] = []
            for item in obs:
                if not isinstance(item, dict):
                    continue
                if str(item.get("source") or "").strip().lower() == "awdive":
                    continue
                txt = str(item.get("observation") or item.get("summary") or "").strip()
                if txt:
                    out.append(txt[:120])
            return out[-2:]
        except Exception:
            return []

    def _emit_state_telemetry(self, st: Dict[str, Any]) -> None:
        bridge = self._maybe_bridge()
        if bridge is None or not isinstance(st, dict):
            return
        phase = str(st.get("phase") or "idle").strip().lower()
        mode = str(st.get("mode") or self.cfg.get("mode") or "drive").strip().lower()
        paused = bool(st.get("paused_takeover"))
        goal = str(st.get("goal") or "").strip()
        last_action = str(st.get("last_action") or "").strip()
        step = st.get("step")
        sig = (phase, paused, step, last_action)
        if getattr(self, "_last_bridge_sig", None) == sig:
            return
        self._last_bridge_sig = sig

        if paused or phase == "paused_takeover":
            detail = f"Takeover pause ({mode}): {goal[:90]}" if goal else f"Takeover pause ({mode})"
            bridge.emit_neuron_pulse_async("safety", "decision_gate", 0.95, detail)
            bridge.emit_omnivision_observation_async(
                "takeover",
                detail,
                {"mode": mode, "step": step},
            )
            return

        if phase in ("seeing", "capturing", "observing", "perceiving"):
            detail = f"Seeing ({mode}, step {step}): {goal[:90]}" if goal else f"Seeing ({mode})"
            bridge.emit_neuron_pulse_async("vision", "window_context", 0.75, detail)
        elif phase in ("thinking", "planning", "grounding"):
            detail = f"Planning ({mode}, step {step}): {goal[:90]}" if goal else f"Planning ({mode})"
            bridge.emit_neuron_pulse_async("executive", "intent_effort", 0.8, detail)
        elif phase in ("acting", "driving", "executing", "clicking", "typing"):
            act_txt = last_action or goal[:90]
            detail = f"Acting ({mode}): {act_txt}" if act_txt else f"Acting ({mode})"
            bridge.emit_neuron_pulse_async("motor", "skill_adapter", 0.9, detail)
        elif phase in ("listening", "voice", "hearing"):
            detail = f"Listening: {goal[:90]}" if goal else "Voice listening"
            bridge.emit_neuron_pulse_async("voice", "fairy_voice", 0.85, detail)
        elif phase in ("confirming", "awaiting_confirm", "guardrail"):
            detail = f"Guardrail confirmation: {(last_action or goal)[:90]}"
            bridge.emit_neuron_pulse_async("safety", "decision_gate", 1.0, detail)
        elif phase == "done":
            detail = f"Completed ({mode}): {goal[:90]}" if goal else f"Task completed ({mode})"
            bridge.emit_neuron_pulse_async("executive", "aither", 0.85, detail)
            bridge.emit_omnivision_observation_async(
                "task_done",
                detail,
                {"mode": mode, "step": step},
            )
        elif phase == "error":
            err_txt = str(st.get("error") or goal or "engine error")[:100]
            detail = f"Error ({mode}): {err_txt}"
            bridge.emit_neuron_pulse_async("safety", "decision_gate", 0.7, detail)
            bridge.emit_omnivision_observation_async(
                "error",
                detail,
                {"mode": mode, "step": step},
            )

    def _get_sandbox(self) -> SandboxManager:
        sb = getattr(self, "sandbox", None)
        if sb is None:
            sb = SandboxManager()
            self.sandbox = sb
        return sb

    def _is_sandbox_active(self) -> bool:
        sb = getattr(self, "sandbox", None)
        if sb is None:
            return False
        sess = getattr(sb, "_session", None)
        return bool(sess is not None and getattr(sess, "active", False))

    def _load_full_config(self) -> Dict[str, Any]:
        cfg = load_config()
        cfg.setdefault("privacy_mask", True)
        cfg.setdefault("scope_window", "")
        try:
            if AWDIVE_CFG_PATH.is_file():
                raw = json.loads(AWDIVE_CFG_PATH.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(raw, dict):
                    if "privacy_mask" in raw:
                        cfg["privacy_mask"] = _parse_bool(raw["privacy_mask"], True)
                    if "scope_window" in raw and raw["scope_window"] is not None:
                        cfg["scope_window"] = str(raw["scope_window"]).strip()
        except Exception:
            pass
        return cfg

    def _ui_call(self, fn: Callable[[], Any]) -> None:
        if self._ui_ready:
            GLib.idle_add(lambda: (fn(), False)[1])
        else:
            fn()

    @property
    def submap_active(self) -> bool:
        lock = getattr(self, "_submap_lock", None)
        if lock is not None:
            with lock:
                return bool(getattr(self, "_submap_active", False))
        return bool(getattr(self, "_submap_active", False))

    def _enter_drive_submap(self) -> bool:
        with self._submap_lock:
            if self._submap_active:
                return True
            ok = False
            try:
                ok = bool(enter_takeover_submap())
            except Exception:
                ok = False
            if ok:
                self._submap_active = True
            return ok

    def _reset_drive_submap(self, *, force: bool = False) -> bool:
        with self._submap_lock:
            was_active = self._submap_active
            self._submap_active = False
            self._last_esc_ts = 0.0
        if was_active or force:
            try:
                return bool(reset_takeover_submap())
            except Exception:
                return False
        return True

    def _sync_drive_submap(self, st: Dict[str, Any]) -> None:
        is_active = bool(st.get("active"))
        mode = str(st.get("mode") or self.cfg.get("mode") or "drive").strip().lower()
        phase = str(st.get("phase") or "").strip().lower()
        if is_active and mode == "drive" and phase not in ("done", "idle", "paused_takeover", "error"):
            self._enter_drive_submap()
        else:
            self._reset_drive_submap()

    def _apply_stream_controls(self) -> None:
        stream = getattr(self.engine, "stream", None)
        if stream is None:
            return
        privacy_on = bool(self.cfg.get("privacy_mask", True))
        scope = str(self.cfg.get("scope_window") or "").strip()
        scope_arg: Optional[str] = scope or None

        set_pm = getattr(stream, "set_privacy_mask", None)
        if callable(set_pm):
            try:
                set_pm(privacy_on)
            except Exception:
                pass
        elif hasattr(stream, "privacy_mask"):
            try:
                setattr(stream, "privacy_mask", privacy_on)
            except Exception:
                pass

        set_sc = getattr(stream, "set_scope", None)
        if callable(set_sc):
            try:
                set_sc(scope_arg)
            except Exception:
                pass
        elif hasattr(stream, "scope_window"):
            try:
                setattr(stream, "scope_window", scope_arg)
            except Exception:
                pass

    def _stop_barge_in_watch(self) -> None:
        stop_watch = getattr(self.voice, "stop_barge_in_watch", None)
        if callable(stop_watch):
            try:
                stop_watch()
            except Exception:
                pass

    def _detect_active_window_scope(self) -> str:
        info = get_active_window_info()
        cls = str(info.get("class") or info.get("initialClass") or "").strip()
        if cls and not cls.lower().startswith("awdive"):
            return cls
        title = str(info.get("title") or "").strip()
        if title and "awdive" not in title.lower():
            return title[:64]
        return ""

    def _current_theme_mtime(self) -> tuple[float, float]:
        try:
            dg_mt = DARKGLASS_LIVE_PATH.stat().st_mtime
        except OSError:
            dg_mt = 0.0
        try:
            dc_mt = DESKTOP_CFG_PATH.stat().st_mtime
        except OSError:
            dc_mt = 0.0
        return (dg_mt, dc_mt)

    def _reload_os_theme(self, overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self._theme_mtime = self._current_theme_mtime()
        theme = load_os_theme(self.cfg)
        if isinstance(overrides, dict):
            from .config import hex_to_rgb01 as _hex_to_rgb01
            for k in (
                "preset", "ui_shell", "layout_mode", "brand_name",
                "kicker_brand", "kicker_glyph", "bg_deep", "bg_base",
                "bg_surface", "bg_elevated", "fg", "fg_dim", "muted",
                "accent", "accent_alt", "good", "warn", "urgent", "border",
            ):
                val = overrides.get(k)
                if isinstance(val, str) and val.strip():
                    theme[k] = val.strip()
            theme["accent_rgb"] = _hex_to_rgb01(str(theme.get("accent") or "#00e5ff"))
            theme["accent_alt_rgb"] = _hex_to_rgb01(
                str(theme.get("accent_alt") or theme.get("accent") or "#38bdf8"),
                theme["accent_rgb"],
            )
            theme["warn_rgb"] = _hex_to_rgb01(str(theme.get("warn") or "#f59e0b"), (0.96, 0.62, 0.04))
            theme["urgent_rgb"] = _hex_to_rgb01(str(theme.get("urgent") or "#fb7185"), (0.98, 0.44, 0.52))
        self.theme = theme
        theme_snap = dict(self.theme)
        cfg_snap = dict(self.cfg)

        def _apply() -> None:
            if self.overlay:
                self.overlay.set_theme(theme_snap)
            if self.hud:
                self.hud.apply_theme(theme_snap, cfg_snap)

        self._ui_call(_apply)
        return theme_snap

    def _build_ui(self) -> None:
        overlay_cls = getattr(_overlay_hud, "MultiMonitorOverlay", AnnotationOverlayWindow)
        self.overlay = overlay_cls(self.theme)
        self.hud = AwdiveHudWindow(
            cfg=self.cfg,
            theme=self.theme,
            on_submit=self._handle_submit,
            on_mic_toggle=self._handle_mic_toggle,
            on_stop=self._handle_stop,
            on_pause=self._handle_pause,
            on_resume=self._handle_resume,
            on_confirm=self._handle_confirm,
            on_settings_change=self._handle_settings_change,
            on_clear_annotations=self._handle_clear_annotations,
            on_scope_toggle=self._handle_scope_toggle_ui,
            on_context_pin=self._handle_context_pin_ui,
            on_context_reset=self._handle_context_reset_ui,
            on_rollback=self._handle_rollback_ui,
            is_global_submap_active=lambda: self.submap_active,
        )
        self._ui_ready = True
        # Poll DarkGlass/UprizeOS/AitherOS theme changes every 2.5s
        GLib.timeout_add(2500, self._poll_theme_sync)

    def _poll_theme_sync(self) -> bool:
        mt = self._current_theme_mtime()
        if mt != self._theme_mtime:
            self._reload_os_theme()
        return True

    def _on_engine_state(self, st: Dict[str, Any]) -> bool:
        self._sync_drive_submap(st)
        self._emit_state_telemetry(st)
        phase = str(st.get("phase") or "idle").strip().lower()
        if not bool(st.get("active")):
            self._stop_barge_in_watch()
        if self.hud:
            self.hud.update_engine_state(st)
            if (
                phase in ("idle", "done", "error")
                and getattr(self, "_pending_os_confirm", None) is None
                and bool(getattr(self.hud, "_confirming", False))
                and callable(getattr(self.hud, "set_confirmation", None))
            ):
                self.hud.set_confirmation(None)
        if self.overlay:
            self.overlay.set_driving_state(bool(st.get("active")), bool(st.get("paused_takeover")))
            set_vp = getattr(self.overlay, "set_visual_phase", None)
            if callable(set_vp):
                try:
                    vstate = _overlay_hud.resolve_hud_visual_state(
                        st,
                        listening=self._is_voice_listening(),
                        confirming=bool(getattr(self, "_pending_os_confirm", None) or phase == "awaiting_confirm"),
                    )
                    set_vp(vstate)
                except Exception:
                    pass
        return False

    def _on_annotations(self, shapes: List[Dict[str, Any]]) -> bool:
        if self.overlay:
            self.overlay.set_annotations(shapes)
        bridge = self._maybe_bridge()
        if bridge is not None and shapes:
            labels = [
                str(s.get("label") or s.get("text") or s.get("type") or "").strip()
                for s in shapes
                if isinstance(s, dict)
            ]
            labels = [lb for lb in labels if lb][:4]
            summary = (
                f"Annotated {len(shapes)} overlay target(s): {', '.join(labels)}"
                if labels
                else f"Annotated {len(shapes)} overlay target(s)"
            )
            bridge.emit_neuron_pulse_async("vision", "iris", 0.8, summary)
            bridge.emit_omnivision_observation_async(
                "annotation",
                summary,
                {"count": len(shapes), "labels": labels},
            )
        return False

    def _on_ripple(self, lx: int, ly: int, label: str) -> bool:
        if self.overlay:
            self.overlay.add_ripple(lx, ly, label)
        return False

    def _on_cursor(self, lx: int, ly: int, vis: bool) -> bool:
        if self.overlay:
            self.overlay.set_cursor_aura(lx, ly, vis)
        return False

    def _on_confirm(self, info: Optional[Dict[str, Any]]) -> bool:
        if self.hud:
            self.hud.set_confirmation(info)
        bridge = self._maybe_bridge()
        if bridge is not None and isinstance(info, dict):
            reason = str(
                info.get("reason") or info.get("label") or info.get("action") or "high-risk action"
            ).strip()
            detail = f"High-risk confirmation: {reason[:120]}"
            bridge.emit_neuron_pulse_async("safety", "decision_gate", 1.0, detail)
            bridge.emit_omnivision_observation_async(
                "guardrail",
                detail,
                {"high_risk": True, "reason": reason[:160]},
            )
        return False

    def _handle_submit(self, text: str) -> None:
        clean = str(text or "").strip()
        if not clean:
            return
        pending_os = getattr(self, "_pending_os_confirm", None)
        pending_eng = getattr(getattr(self, "engine", None), "_pending_confirm", None)
        if pending_os is not None or pending_eng is not None:
            norm = re.sub(r"[^a-z0-9\s]", "", clean.lower()).strip()
            if norm in ("confirm", "approve", "allow", "allow now", "yes", "yes confirm", "yes please", "do it", "proceed", "go ahead", "ok", "okay"):
                self._handle_confirm(True)
                return
            if norm in ("cancel", "deny", "no", "no thanks", "nope", "abort", "stop", "never mind", "dont", "dismiss", "back"):
                self._handle_confirm(False)
                return
            # Starting a new command clears any stale pending confirmation card cleanly
            if pending_os is not None:
                self._pending_os_confirm = None
                if self.hud and callable(getattr(self.hud, "set_confirmation", None)):
                    self._ui_call(lambda: self.hud.set_confirmation(None))
        # Direct agent pause/resume/stop typed in HUD entry
        os_act = os_control.parse_os_control(clean)
        if isinstance(os_act, dict) and str(os_act.get("control_id") or "") in ("agent.pause", "agent.resume", "agent.stop"):
            res = os_control.execute_os_control(
                os_act,
                engine=getattr(self, "engine", None),
                daemon=self,
                os_tier=self._resolve_os_tier(),
            )
            spoken = str(res.get("spoken_reply") or "").strip()
            if spoken and self.hud and hasattr(self.hud, "_status_lbl"):
                self._ui_call(lambda s=spoken: self.hud._status_lbl.set_text(s[:76]))
            return
        self.engine.start_task(clean)

    def _is_voice_listening(self) -> bool:
        return bool(getattr(self.voice, "is_listening", False))

    def _on_voice_partial(self, txt: str, *, gen: Optional[int] = None) -> None:
        if gen is not None and gen != getattr(self, "_mic_session_gen", gen):
            return
        if not self._is_voice_listening():
            return
        clean = " ".join(str(txt or "").split()).strip()
        if not clean:
            return
        self._ui_call(
            lambda: self.hud._status_lbl.set_text(f"Hearing: {clean[:66]}…")
            if self.hud
            and hasattr(self.hud, "_status_lbl")
            and (gen is None or gen == getattr(self, "_mic_session_gen", gen))
            and self._is_voice_listening()
            else None
        )
        accept_partial = getattr(self.engine, "accept_partial_transcript", None)
        if callable(accept_partial):
            try:
                accept_partial(clean)
            except Exception:
                pass

    def _on_voice_barge_in(self) -> None:
        self.voice.stop_speaking()
        self._ui_call(
            lambda: self.hud._status_lbl.set_text("Listening (barge-in)…")
            if self.hud and hasattr(self.hud, "_status_lbl") and self._is_voice_listening()
            else None
        )

    def _reset_listening_status_if_stale(self, *, force: bool = False) -> None:
        if not self.hud or not hasattr(self.hud, "_status_lbl"):
            return
        if not force and getattr(self, "_mic_error_msg", ""):
            return
        lbl = self.hud._status_lbl
        cur = ""
        get_text = getattr(lbl, "get_text", None)
        if callable(get_text):
            try:
                cur = str(get_text() or "")
            except Exception:
                cur = ""
        if force or cur.startswith("Listening") or cur.startswith("Hearing:"):
            lbl.set_text("Ready · Press Ctrl+Space anytime")

    def _on_voice_error(self, message: str, *, gen: Optional[int] = None) -> bool:
        if gen is not None and gen != getattr(self, "_mic_session_gen", gen):
            return False
        clean = " ".join(str(message or "").split()).strip()
        if not clean:
            return False
        self._mic_error_msg = clean
        if self.hud:
            self.hud.set_mic_state(False, 0.0)
            if hasattr(self.hud, "_status_lbl"):
                self.hud._status_lbl.set_text(clean[:88])
        return False

    def _stop_mic_and_reset_ui(self, *, reset_status: bool = True) -> None:
        self._mic_session_gen = getattr(self, "_mic_session_gen", 0) + 1
        self._mic_error_msg = ""
        try:
            self.voice.stop_listening()
        except Exception:
            pass

        def _clear() -> None:
            if self.hud:
                self.hud.set_mic_state(False, 0.0)
                if reset_status:
                    self._reset_listening_status_if_stale(force=True)

        self._ui_call(_clear)

    def _handle_mic_toggle(self, *, force: Optional[bool] = None) -> bool:
        currently_on = bool(
            self._is_voice_listening()
            or (self.hud is not None and bool(getattr(self.hud, "is_mic_active", False)))
        )
        if force is False or (force is None and currently_on):
            self._stop_mic_and_reset_ui(reset_status=True)
            return False
        if force is True and currently_on:
            return True

        self._stop_barge_in_watch()
        self._mic_session_gen = getattr(self, "_mic_session_gen", 0) + 1
        self._mic_error_msg = ""
        my_gen = self._mic_session_gen

        if self.hud:
            self.hud.set_mic_state(True, 0.1)
            if hasattr(self.hud, "_status_lbl"):
                self.hud._status_lbl.set_text("Listening… speak naturally (click ⏹ or Esc to stop)")

        listen_kwargs: Dict[str, Any] = {
            "on_level": lambda lv, g=my_gen: self._ui_call(lambda: self._set_mic_ui(True, lv, gen=g)),
            "on_transcript": lambda txt, g=my_gen: self._ui_call(lambda: self._on_voice_transcript(txt, gen=g)),
            "on_done": lambda g=my_gen: self._ui_call(lambda: self._set_mic_ui(False, 0.0, gen=g)),
        }
        try:
            sig = inspect.signature(self.voice.start_listening)
            params = sig.parameters
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if has_varkw or "on_partial_transcript" in params:
                listen_kwargs["on_partial_transcript"] = lambda txt, g=my_gen: self._on_voice_partial(txt, gen=g)
            if has_varkw or "on_barge_in" in params:
                listen_kwargs["on_barge_in"] = self._on_voice_barge_in
            if has_varkw or "on_error" in params:
                listen_kwargs["on_error"] = lambda err, g=my_gen: self._ui_call(lambda: self._on_voice_error(err, gen=g))
        except (TypeError, ValueError):
            pass

        started = bool(self.voice.start_listening(**listen_kwargs))
        if not started:
            self._mic_session_gen += 1
            err_hint = (
                str(getattr(self.voice, "last_error", "") or "").strip()
                or "Microphone unavailable — check audio input or type your command below"
            )
            self._mic_error_msg = err_hint
            if self.hud:
                self.hud.set_mic_state(False, 0.0)
                if hasattr(self.hud, "_status_lbl"):
                    self.hud._status_lbl.set_text(err_hint[:88])
            return False

        bridge = self._maybe_bridge()
        if bridge is not None:
            bridge.emit_neuron_pulse_async("voice", "fairy_voice", 0.85, "Voice listening started")
        return True

    def _set_mic_ui(self, listening: bool, lv: float, *, gen: Optional[int] = None) -> bool:
        if gen is not None and gen != getattr(self, "_mic_session_gen", gen):
            return False
        if listening and not self._is_voice_listening():
            return False
        if self.hud:
            self.hud.set_mic_state(bool(listening), lv if listening else 0.0)
            if not listening:
                self._reset_listening_status_if_stale(force=False)
        return False

    def _resolve_os_tier(self) -> str:
        theme = getattr(self, "theme", None)
        if isinstance(theme, dict) and theme.get("ui_shell"):
            return model_router.normalize_os_tier(theme.get("ui_shell"))
        return model_router.read_os_tier()

    def _on_voice_transcript(self, txt: str, *, gen: Optional[int] = None) -> bool:
        if gen is not None and gen != getattr(self, "_mic_session_gen", gen):
            return False
        if self.hud:
            self.hud.set_mic_state(False, 0.0)
            if hasattr(self.hud, "_status_lbl"):
                self.hud._status_lbl.set_text(f"Heard: {txt[:70]}")
        bridge = self._maybe_bridge()
        if bridge is not None and txt:
            bridge.emit_neuron_pulse_async("voice", "fairy_voice", 0.9, f"Voice command: {txt[:90]}")

        # Voice confirmation response when an OS control or engine action is awaiting confirm
        pending_os = getattr(self, "_pending_os_confirm", None)
        pending_eng = getattr(getattr(self, "engine", None), "_pending_confirm", None)
        if pending_os is not None or pending_eng is not None:
            norm = re.sub(r"[^a-z0-9\s]", "", str(txt or "").strip().lower()).strip()
            if norm in (
                "confirm", "approve", "allow", "allow now", "yes", "yes confirm",
                "yes please", "do it", "proceed", "go ahead", "ok", "okay",
            ):
                self._handle_confirm(True)
                return False
            if norm in (
                "cancel", "deny", "no", "no thanks", "nope", "abort",
                "stop", "never mind", "dont", "dismiss", "back",
            ):
                self._handle_confirm(False)
                return False

        # Deterministic Voice-First OS Control split BEFORE VLM task execution
        os_act = os_control.parse_os_control(txt)
        if os_act is not None:
            tier = self._resolve_os_tier()
            res = os_control.execute_os_control(
                os_act,
                engine=getattr(self, "engine", None),
                daemon=self,
                os_tier=tier,
            )
            # Graceful "undo that" fallback: if no recent OS setting exists, fall back to ledger rollback or app Ctrl+Z
            if (
                str(os_act.get("control_id") or "") == "os.undo"
                and not res.get("applied")
                and str(res.get("error") or "") == "nothing to undo"
                and "setting" not in str(txt or "").lower()
                and "revert" not in str(txt or "").lower()
            ):
                rb = self._handle_rollback({})
                if rb.get("ok"):
                    spoken_rb = f"Undid {rb.get('type', 'last action')}."
                    if self.hud and hasattr(self.hud, "_status_lbl"):
                        self.hud._status_lbl.set_text(spoken_rb[:76])
                    return False
                eng = getattr(self, "engine", None)
                exec_fn = getattr(eng, "_exec_action", None) if eng is not None else None
                if callable(exec_fn):
                    try:
                        exec_fn({"type": "key", "keys": "Ctrl+z"}, self._build_lightweight_frame())
                        if self.hud and hasattr(self.hud, "_status_lbl"):
                            self.hud._status_lbl.set_text("Undid last action (Ctrl+Z)")
                        return False
                    except Exception:
                        pass
            if res.get("needs_confirmation"):
                cid_s = str(res.get("control_id") or "")
                summary = str(
                    res.get("action_summary")
                    or os_control.describe_os_control(cid_s, os_act.get("params"))
                )
                pending = {
                    "action": dict(os_act),
                    "os_tier": tier,
                    "summary": summary,
                    "reason": str(res.get("reason") or res.get("spoken_reply") or "Confirmation required"),
                    "control_id": cid_s,
                }
                self._pending_os_confirm = pending
                if self.hud and callable(getattr(self.hud, "set_confirmation", None)):
                    self._ui_call(
                        lambda p=pending: self.hud.set_confirmation(
                            {
                                "reason": p["reason"],
                                "summary": p["summary"],
                                "action": p["action"],
                                "control_id": p["control_id"],
                                "os_tier": p["os_tier"],
                                "os_control": True,
                            }
                        )
                    )
            spoken = str(res.get("spoken_reply") or "").strip()
            status_disp = spoken or str(res.get("action_summary") or txt)
            if self.hud and hasattr(self.hud, "_status_lbl"):
                self.hud._status_lbl.set_text(status_disp[:76])
            if bridge is not None:
                pillar = "executive" if res.get("ok") else "safety"
                neuron = "aither" if res.get("ok") else "decision_gate"
                bridge.emit_neuron_pulse_async(pillar, neuron, 0.85, f"OS control: {status_disp[:90]}")
            speak_fn = getattr(getattr(self, "voice", None), "speak", None)
            if callable(speak_fn) and spoken:
                try:
                    speak_fn(spoken, enabled=bool(getattr(self, "cfg", {}).get("voice_feedback", True)))
                except TypeError:
                    try:
                        speak_fn(spoken)
                    except Exception:
                        pass
                except Exception:
                    pass
            return False

        clean_txt = " ".join(str(txt or "").split()).strip()
        if not clean_txt:
            return False
        if is_gui_computer_use_request(clean_txt):
            self.engine.start_task(clean_txt)
            return False
        self._dispatch_conversational_voice(clean_txt)
        return False

    def _voice_chat_url(self) -> str:
        cfg_url = str(getattr(self, "cfg", {}).get("agent_chat_url") or "").strip()
        if cfg_url:
            return cfg_url
        env_url = str(os.environ.get("AWDIVE_AGENT_CHAT_URL") or "").strip()
        if env_url:
            return env_url
        raw_port = str(os.environ.get("AWNIX_AGENT_PORT") or "10001").strip()
        port = int(raw_port) if raw_port.isdigit() else 10001
        return f"http://127.0.0.1:{port}/chat"

    def _query_conversational_agent(
        self,
        txt: str,
        *,
        session_id: str = "awdive-voice",
        timeout_s: Optional[float] = None,
    ) -> Dict[str, Any]:
        tok = _read_aither_daemon_token()
        if not tok:
            return {"ok": False, "error": "daemon_token_missing", "reply": ""}
        url = self._voice_chat_url()
        eff_timeout = float(timeout_s) if timeout_s is not None else max(60.0, float(VOICE_CHAT_TIMEOUT_S))
        payload = json.dumps(
            {
                "message": f"{VOICE_CHAT_PROMPT_PREFIX}\n{txt}",
                "session_id": str(session_id or "awdive-voice").strip()[:64] or "awdive-voice",
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "X-Aither-Local-Token": tok,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace") or "{}"
            doc = json.loads(raw) if raw.strip() else {}
            if not isinstance(doc, dict):
                doc = {}
            reply = " ".join(
                str(doc.get("response") or doc.get("reply") or doc.get("text") or "").split()
            ).strip()
            return {
                "ok": True,
                "reply": reply,
                "model": str(doc.get("model") or ""),
                "tool_calls": list(doc.get("tool_calls") or []),
                "session_id": str(session_id or "awdive-voice"),
            }
        except Exception as exc:
            return {
                "ok": False,
                "error": "agent_unreachable",
                "detail": str(exc)[:180],
                "reply": "",
            }

    def _dispatch_conversational_voice(
        self,
        txt: str,
        *,
        sync: bool = False,
        speak: bool = True,
        session_id: str = "awdive-voice",
    ) -> Optional[Dict[str, Any]]:
        clean = " ".join(str(txt or "").split()).strip()
        if not clean:
            return {"ok": False, "error": "empty_transcript", "reply": ""}

        def _set_hud(msg: str) -> None:
            if self.hud and hasattr(self.hud, "_status_lbl"):
                self._ui_call(lambda s=msg: self.hud._status_lbl.set_text(s[:88]))

        _set_hud(f"Thinking… {clean[:66]}")
        bridge = self._maybe_bridge()
        if bridge is not None:
            bridge.emit_neuron_pulse_async("executive", "aither", 0.85, f"Voice chat: {clean[:90]}")

        def _run() -> Dict[str, Any]:
            res = self._query_conversational_agent(clean, session_id=session_id)
            reply = str(res.get("reply") or "").strip()
            if res.get("ok") and reply:
                _set_hud(reply)
                if bridge is not None:
                    bridge.emit_neuron_pulse_async("voice", "aither", 0.85, f"Voice reply: {reply[:90]}")
                speak_fn = getattr(getattr(self, "voice", None), "speak", None)
                if speak and callable(speak_fn):
                    try:
                        speak_fn(reply, enabled=bool(getattr(self, "cfg", {}).get("voice_feedback", True)))
                    except TypeError:
                        try:
                            speak_fn(reply)
                        except Exception:
                            pass
                    except Exception:
                        pass
            else:
                err_s = str(res.get("detail") or res.get("error") or "Aither chat unavailable")
                _set_hud(f"Chat unavailable: {err_s[:64]}")
            return res

        if sync:
            return _run()
        t = threading.Thread(target=_run, name="awdive-voice-chat", daemon=True)
        self._voice_chat_thread = t
        t.start()
        return None

    def _handle_stop(self, reason: str = "Stopped by user") -> None:
        try:
            self._pending_os_confirm = None
            if self.hud and callable(getattr(self.hud, "set_confirmation", None)):
                self._ui_call(lambda: self.hud.set_confirmation(None))
            self._stop_barge_in_watch()
            self._stop_mic_and_reset_ui(reset_status=True)
            self.voice.stop_speaking()
            self.engine.stop(reason=reason)
            if getattr(self, "_sandbox_auto_owned", False):
                self._sandbox_auto_owned = False
                try:
                    self._get_sandbox().stop()
                except Exception:
                    pass
        finally:
            self._reset_drive_submap(force=True)

    def _handle_pause(self, reason: str = "Paused by user") -> None:
        eng = getattr(self, "engine", None)
        pause_fn = getattr(eng, "pause_for_takeover", None) if eng is not None else None
        if callable(pause_fn):
            pause_fn(reason)
        else:
            self._handle_stop(reason=reason)
        self._reset_drive_submap()

    def _handle_resume(self) -> None:
        self.engine.resume_after_takeover()

    def _handle_confirm(self, approved: bool) -> None:
        pending = getattr(self, "_pending_os_confirm", None)
        if isinstance(pending, dict):
            self._pending_os_confirm = None
            if self.hud and callable(getattr(self.hud, "set_confirmation", None)):
                self._ui_call(lambda: self.hud.set_confirmation(None))
            if not approved:
                human = str(
                    pending.get("summary")
                    or os_control.describe_os_control(
                        str(pending.get("control_id") or ""),
                        (pending.get("action") or {}).get("params") if isinstance(pending.get("action"), dict) else None,
                    )
                )
                spoken = f"Cancelled: {human}."
            else:
                res = os_control.execute_os_control(
                    pending["action"],
                    engine=getattr(self, "engine", None),
                    daemon=self,
                    os_tier=pending.get("os_tier"),
                    confirmations_enabled=False,
                )
                spoken = str(res.get("spoken_reply") or res.get("action_summary") or "OS setting applied.")
            if self.hud and hasattr(self.hud, "_status_lbl"):
                self._ui_call(lambda s=spoken: self.hud._status_lbl.set_text(s[:76]))
            speak_fn = getattr(getattr(self, "voice", None), "speak", None)
            if callable(speak_fn) and spoken:
                try:
                    speak_fn(spoken, enabled=bool(getattr(self, "cfg", {}).get("voice_feedback", True)))
                except TypeError:
                    try:
                        speak_fn(spoken)
                    except Exception:
                        pass
                except Exception:
                    pass
            return
        eng = getattr(self, "engine", None)
        if eng is not None and callable(getattr(eng, "resolve_confirmation", None)):
            eng.resolve_confirmation(approved)

    def _get_context_mgr(self) -> ContextManager:
        cm = getattr(self, "context_mgr", None)
        if cm is None:
            cm = ContextManager(bridge=self._maybe_bridge(), cfg=getattr(self, "cfg", {}))
            self.context_mgr = cm
        return cm

    def _handle_scope_toggle_ui(self, enabled: bool) -> None:
        target = self._detect_active_window_scope() if enabled else ""
        self._handle_settings_change({"scope_window": target})
        if enabled and not target and self.hud and hasattr(self.hud, "show_notice"):
            self._ui_call(lambda: self.hud.show_notice("No active target window detected to scope"))

    def _handle_context_pin_ui(self, enabled: bool) -> None:
        if enabled:
            target = self._detect_active_window_scope()
            if not target:
                self._handle_settings_change({"context_pin_window": ""})
                if self.hud and hasattr(self.hud, "show_notice"):
                    self._ui_call(lambda: self.hud.show_notice("No active target window detected to pin"))
                return
            self._handle_context_pin({"window": target, "frozen": True})
            if self.hud and hasattr(self.hud, "show_notice"):
                self._ui_call(lambda: self.hud.show_notice(f"Pinned context: {target}"))
            return
        self._handle_context_pin({"clear": True})
        if self.hud and hasattr(self.hud, "show_notice"):
            self._ui_call(lambda: self.hud.show_notice("Context pin cleared"))

    def _handle_context_reset_ui(self) -> None:
        self._handle_context_reset({"clear_pins": True})
        if self.hud and hasattr(self.hud, "show_notice"):
            self._ui_call(lambda: self.hud.show_notice("Context & session memory reset"))

    def _handle_rollback_ui(self) -> None:
        res = self._handle_rollback({})
        msg = (
            f"Undid {res.get('type', 'action')} ({res.get('method', '')})"
            if res.get("ok")
            else f"Undo: {res.get('error', 'nothing to undo')}"
        )
        if self.hud and hasattr(self.hud, "show_notice"):
            self._ui_call(lambda: self.hud.show_notice(msg))

    def _handle_context_get(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        cm = self._get_context_mgr()
        cm.update_cfg(getattr(self, "cfg", {}))
        fresh = _parse_bool(cmd.get("fresh"), False)
        include_elements = _parse_bool(cmd.get("include_elements"), True)
        include_clipboard = _parse_bool(cmd.get("include_clipboard"), True)
        goal = str(cmd.get("goal") or "").strip()
        source_surface = str(cmd.get("source_surface") or "awdive").strip() or "awdive"
        max_tokens: Optional[int] = None
        if cmd.get("max_tokens") is not None:
            try:
                max_tokens = int(cmd["max_tokens"])
            except (TypeError, ValueError):
                max_tokens = None

        eng = getattr(self, "engine", None)
        stream = getattr(eng, "stream", None) if eng is not None else None
        frame = None
        if stream is not None:
            if not fresh and callable(getattr(stream, "get_latest", None)):
                try:
                    frame = getattr(stream, "_latest", None)
                except Exception:
                    frame = None
            elif fresh and callable(getattr(stream, "capture_once", None)):
                try:
                    frame = stream.capture_once()
                except Exception:
                    frame = None

        active_window: Optional[Dict[str, Any]] = None
        if frame is None:
            try:
                active_window = get_active_window_info() or {}
            except Exception:
                active_window = {}

        st = eng.get_status() if (eng is not None and callable(getattr(eng, "get_status", None))) else {}
        env = cm.capture_envelope(
            frame=frame,
            active_window=active_window,
            goal=goal,
            speed_tier=str(getattr(self, "cfg", {}).get("speed_tier") or "fastest"),
            source_surface=source_surface,
            include_elements=include_elements,
            include_clipboard=include_clipboard,
            max_tokens=max_tokens,
            fresh=fresh,
            run_id=int(getattr(eng, "_run_id", 0) or 0) if eng is not None else 0,
            step=int(st.get("step") or 0),
        )
        return {"ok": True, "action": "context", **env}

    def _handle_context_pin(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        cm = self._get_context_mgr()
        updates: Dict[str, Any] = {}
        if cmd.get("clear"):
            updates["clear"] = True
        else:
            for k in ("window", "note", "notes", "file", "files", "frozen"):
                if k in cmd:
                    updates[k] = cmd[k]
            if cmd.get("active"):
                updates["window"] = self._detect_active_window_scope()
        pins = cm.pin(updates)
        if "window" in updates or updates.get("clear"):
            new_win = str(pins.get("window") or "")
            self._handle_settings_change({"scope_window": new_win, "context_pin_window": new_win})
        return {"ok": True, "action": "context_pin", "pins": pins}

    def _handle_context_reset(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        cm = self._get_context_mgr()
        clear_pins = _parse_bool(cmd.get("clear_pins"), False)
        clear_ledger = _parse_bool(cmd.get("clear_ledger"), False)
        eng = getattr(self, "engine", None)
        if eng is not None and callable(getattr(eng, "reset_session", None)):
            try:
                eng.reset_session()
            except Exception:
                pass
        res = cm.reset(clear_pins=clear_pins, clear_ledger=clear_ledger)
        if clear_pins:
            self._handle_settings_change({"scope_window": "", "context_pin_window": ""})
        return {"action": "context_reset", **res}

    def _handle_ledger(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        cm = self._get_context_mgr()
        try:
            limit = int(cmd.get("limit") or 20)
        except (TypeError, ValueError):
            limit = 20
        entries = cm.ledger.recent(limit=limit)
        return {"ok": True, "action": "ledger", "count": len(entries), "entries": entries}

    def _handle_rollback(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        cm = self._get_context_mgr()
        eng = getattr(self, "engine", None)
        inp = getattr(eng, "input", None) if eng is not None else None

        def _key_fn(combo: str) -> None:
            if inp is not None and callable(getattr(inp, "press_key_combo", None)):
                inp.press_key_combo(combo)

        def _ws_fn(ws: str) -> None:
            hyprctl("dispatch", "workspace", ws)

        def _clip_fn(txt: str) -> None:
            import shutil as _sh
            import subprocess as _sp
            if _sh.which("wl-copy"):
                _sp.run(["wl-copy", "--type", "text/plain", "--"], input=txt.encode("utf-8"), timeout=1.0, check=False)

        def _scroll_fn(dy: float) -> None:
            if inp is not None and callable(getattr(inp, "scroll", None)):
                lx, ly = inp.norm_to_logical(500.0, 500.0)
                inp.scroll(lx, ly, dy=dy, dx=0.0, speed="fast")

        res = cm.ledger.rollback_latest(
            key_fn=_key_fn if inp is not None else None,
            workspace_fn=_ws_fn,
            clipboard_restore_fn=_clip_fn,
            scroll_fn=_scroll_fn if inp is not None else None,
        )
        bridge = self._maybe_bridge()
        if bridge is not None and res.get("ok"):
            bridge.emit_neuron_pulse_async("safety", "decision_gate", 0.7, f"Rollback: {res.get('type')} ({res.get('method')})")
        return {"action": "rollback", **res}

    def _handle_settings_change(self, updates: Dict[str, Any]) -> None:
        clean_updates = dict(updates or {})
        if "privacy_mask" in clean_updates:
            clean_updates["privacy_mask"] = _parse_bool(clean_updates["privacy_mask"], True)
        if "scope_window" in clean_updates:
            raw_sc = clean_updates["scope_window"]
            clean_updates["scope_window"] = "" if raw_sc is None else str(raw_sc).strip()
        if "mode" in clean_updates and str(clean_updates["mode"] or "").strip().lower() != "drive":
            self._reset_drive_submap()

        self.cfg = save_config({**self.cfg, **clean_updates})
        self.cfg.setdefault("privacy_mask", True)
        self.cfg.setdefault("scope_window", "")
        self.engine.update_config(clean_updates)
        self._apply_stream_controls()
        self.theme = load_os_theme(self.cfg)
        theme_snap = dict(self.theme)
        cfg_snap = dict(self.cfg)

        def _sync_ui() -> None:
            if self.overlay:
                self.overlay.set_theme(theme_snap)
            if self.hud:
                self.hud.apply_theme(theme_snap, cfg_snap)

        self._ui_call(_sync_ui)

    def _handle_clear_annotations(self) -> None:
        if self.overlay:
            self.overlay.set_annotations([])

    def handle_esc_tap(self, *, now: Optional[float] = None) -> Dict[str, Any]:
        """Handle global Esc tap from Hyprland awdive_active submap (550ms double-tap abort)."""
        ts = time.monotonic() if now is None else float(now)
        st = self.engine.get_status()
        is_active = bool(st.get("active"))

        if not is_active:
            # Fail-safe: never leave Hyprland stuck in awdive_active if engine is not active
            self._reset_drive_submap(force=True)
            return {
                "ok": True,
                "action": "esc-tap",
                "aborted": False,
                "active": False,
                "submap_reset": True,
            }

        with self._submap_lock:
            prev = self._last_esc_ts
            is_double = prev > 0.0 and 0.0 <= (ts - prev) <= self._esc_window_s
            if is_double:
                self._last_esc_ts = 0.0
            else:
                self._last_esc_ts = ts

        if is_double:
            bridge = self._maybe_bridge()
            if bridge is not None:
                bridge.emit_neuron_pulse_async("safety", "decision_gate", 0.95, "Aborted by Esc×2")
            try:
                self._handle_stop(reason="Aborted by Esc×2")
            finally:
                self._reset_drive_submap(force=True)

            def _cleanup_ui() -> None:
                self._handle_clear_annotations()
                if self.hud:
                    self.hud.hide()

            self._ui_call(_cleanup_ui)
            return {
                "ok": True,
                "action": "esc-tap",
                "aborted": True,
                "submap_reset": True,
            }

        def _show_notice() -> None:
            if self.hud:
                if hasattr(self.hud, "show_notice"):
                    self.hud.show_notice("Press Esc again to abort")
                elif hasattr(self.hud, "_status_lbl"):
                    self.hud._status_lbl.set_text("Press Esc again to abort")

        self._ui_call(_show_notice)
        return {
            "ok": True,
            "action": "esc-tap",
            "aborted": False,
            "armed": True,
            "notice": "Press Esc again to abort",
        }

    def _handle_privacy(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        current = bool(self.cfg.get("privacy_mask", True))
        if "enabled" in cmd:
            target = _parse_bool(cmd["enabled"], current)
        elif "privacy_mask" in cmd:
            target = _parse_bool(cmd["privacy_mask"], current)
        elif "value" in cmd:
            target = _parse_bool(cmd["value"], current)
        elif cmd.get("toggle"):
            target = not current
        else:
            return {"ok": True, "action": "privacy", "privacy_mask": current}

        self._handle_settings_change({"privacy_mask": target})
        return {"ok": True, "action": "privacy", "privacy_mask": bool(self.cfg.get("privacy_mask", True))}

    def _handle_scope(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        current = str(self.cfg.get("scope_window") or "").strip()
        if cmd.get("clear"):
            target = ""
        elif cmd.get("toggle"):
            target = "" if current else self._detect_active_window_scope()
        elif cmd.get("active"):
            target = self._detect_active_window_scope()
        elif any(k in cmd for k in ("window", "scope_window", "class", "target")):
            raw = next(cmd[k] for k in ("window", "scope_window", "class", "target") if k in cmd)
            if raw is None:
                target = ""
            else:
                s = str(raw).strip()
                if s.lower() in ("", "none", "null", "all", "clear", "off", "reset"):
                    target = ""
                elif s.lower() == "active":
                    target = self._detect_active_window_scope()
                else:
                    target = s
        else:
            return {"ok": True, "action": "scope", "scope_window": current}

        self._handle_settings_change({"scope_window": target})
        return {"ok": True, "action": "scope", "scope_window": str(self.cfg.get("scope_window") or "")}

    def _handle_omnivision(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        bridge = self._get_bridge()
        is_push = bool(
            cmd.get("push")
            or cmd.get("op") == "push"
            or "summary" in cmd
            or "observation" in cmd
        )
        if is_push:
            kind = str(cmd.get("kind") or "observation")
            summary = str(cmd.get("summary") or cmd.get("observation") or "").strip()
            meta = cmd.get("meta") if isinstance(cmd.get("meta"), dict) else None
            res = bridge.emit_omnivision_observation(kind, summary, meta)
            return {"action": "omnivision", "op": "push", **res}
        try:
            limit = int(cmd.get("limit") or 5)
        except (TypeError, ValueError):
            limit = 5
        res = bridge.read_omnivision_context(limit=limit)
        return {"action": "omnivision", "op": "read", **res}

    def _handle_swarm(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        goal = str(cmd.get("goal") or cmd.get("prompt") or cmd.get("message") or "").strip()
        if not goal:
            return {"ok": False, "action": "swarm", "error": "goal required"}
        route = str(cmd.get("route") or "auto").strip().lower() or "auto"
        bridge = self._get_bridge()
        ctx = dict(cmd.get("context")) if isinstance(cmd.get("context"), dict) else {}
        if _parse_bool(cmd.get("include_omnivision"), True) and "omnivision_latest" not in ctx:
            try:
                ov = bridge.read_omnivision_context(limit=1)
                latest = ov.get("latest") if isinstance(ov, dict) else None
                if isinstance(latest, dict) and latest.get("observation"):
                    ctx["omnivision_latest"] = str(latest.get("observation"))[:220]
            except Exception:
                pass

        def _hud_notice(msg: str) -> None:
            def _apply() -> None:
                if self.hud is not None:
                    if hasattr(self.hud, "show_notice"):
                        self.hud.show_notice(msg)
                    elif hasattr(self.hud, "_status_lbl"):
                        self.hud._status_lbl.set_text(msg)
            self._ui_call(_apply)

        _hud_notice(f"Swarm ({route}): {goal[:64]}")
        res = bridge.dispatch_neuron_swarm(
            goal,
            context=ctx or None,
            route=route,
            spirit=cmd.get("spirit"),
            mode=cmd.get("mode"),
            session_id=cmd.get("session_id"),
            timeout_s=cmd.get("timeout_s"),
            triage=_parse_bool(cmd.get("triage"), False),
        )
        if res.get("ok"):
            backend = str(res.get("backend") or route)
            lat = res.get("latency_ms", 0)
            _hud_notice(f"Swarm ready · {backend} ({lat}ms)")
        else:
            err_s = str(res.get("error") or "swarm failed")[:72]
            _hud_notice(f"Swarm error: {err_s}")
        return {"action": "swarm", **res}

    def _handle_sandbox(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        sb = self._get_sandbox()
        op = str(
            cmd.get("op")
            or cmd.get("subaction")
            or cmd.get("command")
            or "status"
        ).strip().lower()

        if op == "probe":
            res = sb.probe_backends(preferred=cmd.get("backend"))
            return {"action": "sandbox", "op": "probe", **res}
        if op == "start":
            self._sandbox_auto_owned = False
            res = sb.start(
                goal=str(cmd.get("goal") or "").strip(),
                backend=cmd.get("backend"),
                resolution=str(cmd.get("resolution") or "1280x800"),
                dry_run=_parse_bool(cmd.get("dry_run"), False),
                output_name=cmd.get("output_name"),
            )
            return {"action": "sandbox", "op": "start", **res}
        if op == "stop":
            self._sandbox_auto_owned = False
            res = sb.stop()
            return {"action": "sandbox", "op": "stop", **res}
        if op == "status":
            res = sb.status()
            return {"action": "sandbox", "op": "status", **res}
        return {"ok": False, "action": "sandbox", "error": f"unknown sandbox op: {op}"}

    def _handle_telemetry(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        """Return latest Six Clocks telemetry records + formatted Markdown table."""
        tel_mod = _load_optional_awdive_module("telemetry")
        explicit_file = str(cmd.get("file") or cmd.get("path") or "").strip()
        runs_dir_raw = cmd.get("runs_dir")
        runs_dir: Optional[Path] = Path(str(runs_dir_raw)).expanduser() if runs_dir_raw else None

        run_path: Optional[Path] = None
        records: List[Dict[str, Any]] = []

        if explicit_file:
            run_path = Path(explicit_file).expanduser()
            load_file_fn = getattr(tel_mod, "load_run_file", None) if tel_mod is not None else None
            if callable(load_file_fn):
                try:
                    records = list(load_file_fn(run_path))
                except Exception:
                    records = _read_jsonl_records(run_path)
            else:
                records = _read_jsonl_records(run_path)
        else:
            if tel_mod is not None:
                latest_path_fn = getattr(tel_mod, "latest_run_path", None)
                load_latest_fn = getattr(tel_mod, "load_latest_run", None)
                if callable(latest_path_fn):
                    try:
                        run_path = latest_path_fn(runs_dir)
                    except TypeError:
                        run_path = latest_path_fn()
                    except Exception:
                        run_path = None
                if callable(load_latest_fn):
                    try:
                        records = list(load_latest_fn(runs_dir) if runs_dir is not None else load_latest_fn())
                    except Exception:
                        records = []
            else:
                target_dir = runs_dir if runs_dir is not None else (STATE_DIR / "runs")
                try:
                    files = sorted(
                        (p for p in target_dir.glob("run-*.jsonl") if p.is_file()),
                        key=lambda p: p.stat().st_mtime,
                        reverse=True,
                    )
                    if files:
                        run_path = files[0]
                        records = _read_jsonl_records(run_path)
                except OSError:
                    records = []

            if not records:
                get_last = getattr(getattr(self, "engine", None), "get_last_telemetry", None)
                if callable(get_last):
                    try:
                        live_recs = get_last()
                        if isinstance(live_recs, list):
                            records = [r for r in live_recs if isinstance(r, dict)]
                    except Exception:
                        pass

        raw_limit = cmd.get("limit")
        if raw_limit is not None:
            try:
                lim = max(1, int(raw_limit))
                records = records[-lim:]
            except (TypeError, ValueError):
                pass

        fmt_fn = getattr(tel_mod, "format_replay_table", None) if tel_mod is not None else None
        if callable(fmt_fn):
            try:
                table = str(fmt_fn(records))
            except Exception:
                table = _fallback_format_replay_table(records)
        else:
            table = _fallback_format_replay_table(records)

        totals_ms: List[float] = []
        models_used: List[str] = []
        for r in records:
            c = r.get("clocks") if isinstance(r.get("clocks"), dict) else {}
            tv = c.get("total")
            if isinstance(tv, (int, float)) and not isinstance(tv, bool):
                totals_ms.append(float(tv))
            ex = r.get("extra") if isinstance(r.get("extra"), dict) else {}
            mr = ex.get("model_route") if isinstance(ex.get("model_route"), dict) else {}
            mname = str(mr.get("selected_model") or ex.get("model") or "").strip()
            if mname and mname not in models_used:
                models_used.append(mname)
        totals_sorted = sorted(totals_ms)
        median_total_ms = (
            round(totals_sorted[len(totals_sorted) // 2], 1) if totals_sorted else None
        )
        avg_total_ms = round(sum(totals_sorted) / len(totals_sorted), 1) if totals_sorted else None
        eng = getattr(self, "engine", None)
        get_usage = getattr(eng, "get_usage_summary", None) if eng is not None else None
        usage_summary = get_usage() if callable(get_usage) else {}

        return {
            "ok": True,
            "action": "telemetry",
            "run_file": str(run_path) if run_path is not None else None,
            "count": len(records),
            "records": records,
            "table": table,
            "summary": {
                "action_count": len(records),
                "median_total_ms": median_total_ms,
                "avg_total_ms": avg_total_ms,
                "models_used": models_used,
            },
            "usage": usage_summary,
        }

    def _build_lightweight_frame(self) -> ScreenFrame:
        stream = getattr(getattr(self, "engine", None), "stream", None)
        if stream is not None and callable(getattr(stream, "get_latest", None)):
            try:
                latest = stream.get_latest()
                if latest is not None:
                    return latest
            except Exception:
                pass
        try:
            ox, oy, lw, lh, _sc = monitor_logical_bounds()
        except Exception:
            ox, oy, lw, lh = 0, 0, 1920, 1080
        return ScreenFrame(
            ts=time.time(),
            jpeg_bytes=b"",
            b64_jpeg="",
            width=max(1, int(lw)),
            height=max(1, int(lh)),
            logical_w=max(1, int(lw)),
            logical_h=max(1, int(lh)),
            monitor_x=int(ox),
            monitor_y=int(oy),
            monitor_name="",
            delta_score=0.0,
            active_window=get_active_window_info() or {},
            open_windows=[],
            cursor_norm=(500, 500),
            atspi_elements=[],
            capture_backend="instant",
        )

    def _handle_instant(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        """Run a 0-ms deterministic instant command through the safety gate without an LLM."""
        t0 = time.monotonic()
        command = str(cmd.get("command") or cmd.get("text") or cmd.get("goal") or "").strip()
        if not command:
            return {"ok": False, "action": "instant", "error": "command required"}

        dry_run = _parse_bool(cmd.get("dry_run"), False)
        cm = self._get_context_mgr()
        if isinstance(cmd.get("context"), dict):
            cm.merge_external_context(cmd["context"])
        try:
            cm.set_active_verb("instant")
        except Exception:
            pass
        os_tier = self._resolve_os_tier()
        confirmations_enabled = bool(getattr(self, "cfg", {}).get("require_confirm_high_risk", True))
        active_app = str(cmd.get("active_app") or "").strip()
        if not active_app:
            try:
                win = get_active_window_info() or {}
                active_app = str(win.get("class") or win.get("initialClass") or win.get("title") or "").strip()
            except Exception:
                active_app = ""

        ig = _load_optional_awdive_module("instant_grammar")
        match_fn = getattr(ig, "match_instant_command", None) if ig is not None else None
        match = None
        if callable(match_fn):
            try:
                match = match_fn(
                    command,
                    active_app=active_app,
                    last_scroll=getattr(self, "_last_instant_scroll", None),
                    now=t0,
                )
            except Exception:
                match = None

        if match is None:
            # Always evaluate raw text against hard-deny safety rules even if grammar didn't match
            raw_v = _evaluate_action_safety(
                {"type": "type", "text": command},
                confirmations_enabled=confirmations_enabled,
            )
            if raw_v["decision"] == "deny":
                bridge = self._maybe_bridge()
                if bridge is not None:
                    bridge.emit_neuron_pulse_async("safety", "decision_gate", 1.0, f"Denied instant: {raw_v['reason'][:90]}")
                return {
                    "ok": False,
                    "action": "instant",
                    "command": command,
                    "matched": False,
                    "executed": False,
                    "decision": "deny",
                    "verdict": "deny",
                    "reason": raw_v["reason"],
                    "rule": raw_v["rule"],
                    "latency_ms": round((time.monotonic() - t0) * 1000.0, 2),
                }
            if not dry_run:
                try:
                    from .agent_engine import _try_awxr_spatial_command as _try_awxr_cmd

                    xr_res = _try_awxr_cmd(command)
                except Exception:
                    xr_res = None
                if xr_res is not None:
                    reply_txt = str(xr_res.get("reply") or xr_res.get("action") or command).strip()
                    eng = getattr(self, "engine", None)
                    if eng is not None:
                        try:
                            with eng._lock:
                                eng._status_text = reply_txt[:90]
                            eng._emit_state()
                        except Exception:
                            pass
                    return {
                        "ok": True,
                        "action": "instant",
                        "source": "awxr",
                        "command": command,
                        "matched": True,
                        "executed": True,
                        "decision": "allow",
                        "verdict": "allow",
                        "summary": reply_txt,
                        "reply": reply_txt,
                        "results": [reply_txt],
                        "awxr": xr_res,
                        "latency_ms": round((time.monotonic() - t0) * 1000.0, 2),
                    }
            return {
                "ok": False,
                "action": "instant",
                "command": command,
                "matched": False,
                "executed": False,
                "decision": "unmatched",
                "verdict": "unmatched",
                "error": (
                    "instant_grammar module not installed"
                    if not callable(match_fn)
                    else "not an instant command; use run/guide for LLM tasks"
                ),
                "latency_ms": round((time.monotonic() - t0) * 1000.0, 2),
            }

        actions = list(getattr(match, "actions", None) or [])
        summary = str(getattr(match, "summary", "") or command)

        # Gate every matched action before executing anything
        for act in actions:
            if not isinstance(act, dict):
                continue
            verdict = _evaluate_action_safety(
                act,
                confirmations_enabled=confirmations_enabled,
                os_tier=os_tier,
            )
            dec = verdict["decision"]
            if dec == "deny":
                bridge = self._maybe_bridge()
                if bridge is not None:
                    bridge.emit_neuron_pulse_async("safety", "decision_gate", 1.0, f"Denied instant: {verdict['reason'][:90]}")
                return {
                    "ok": False,
                    "action": "instant",
                    "command": command,
                    "matched": True,
                    "executed": False,
                    "decision": "deny",
                    "verdict": "deny",
                    "reason": verdict["reason"],
                    "rule": verdict["rule"],
                    "summary": summary,
                    "actions": actions,
                    "latency_ms": round((time.monotonic() - t0) * 1000.0, 2),
                }
            if dec == "confirm":
                return {
                    "ok": False,
                    "action": "instant",
                    "command": command,
                    "matched": True,
                    "executed": False,
                    "decision": "confirm",
                    "verdict": "confirm",
                    "needs_confirmation": True,
                    "reason": verdict["reason"],
                    "rule": verdict["rule"],
                    "summary": summary,
                    "actions": actions,
                    "latency_ms": round((time.monotonic() - t0) * 1000.0, 2),
                }

        if dry_run:
            return {
                "ok": True,
                "action": "instant",
                "command": command,
                "matched": True,
                "executed": False,
                "dry_run": True,
                "decision": "allow",
                "verdict": "allow",
                "summary": summary,
                "actions": actions,
                "latency_ms": round((time.monotonic() - t0) * 1000.0, 2),
            }

        results: List[str] = []
        os_receipts: List[Dict[str, Any]] = []
        eng = getattr(self, "engine", None)
        exec_fn = getattr(eng, "_exec_action", None) if eng is not None else None
        pre_ledger_count = len(cm.ledger.recent(64))
        has_os_control = any(
            isinstance(a, dict) and str(a.get("type") or "").strip().lower() == "os_control"
            for a in actions
        )
        if has_os_control:
            for act in actions:
                if not isinstance(act, dict):
                    continue
                if str(act.get("type") or "").strip().lower() == "os_control":
                    l_idx = cm.ledger.record_pre(act, run_id=0, step=0)
                    os_res = os_control.execute_os_control(
                        act,
                        engine=eng,
                        daemon=self,
                        os_tier=os_tier,
                        confirmations_enabled=False,
                    )
                    cm.ledger.finalize_post(
                        l_idx,
                        status="ok" if os_res.get("ok") else "error",
                        summary=str(os_res.get("spoken_reply") or os_res.get("control_id") or "")[:120],
                    )
                    os_receipts.append(os_res)
                    results.append(str(os_res.get("spoken_reply") or os_res.get("control_id") or ""))
                elif callable(exec_fn):
                    frame = self._build_lightweight_frame()
                    res_tuple = exec_fn(act, frame)
                    desc = res_tuple[0] if isinstance(res_tuple, tuple) else str(res_tuple)
                    results.append(str(desc))
                else:
                    results.append(summary)
        elif callable(exec_fn):
            frame = self._build_lightweight_frame()
            for act in actions:
                if not isinstance(act, dict):
                    continue
                try:
                    res_tuple = exec_fn(act, frame)
                    desc = res_tuple[0] if isinstance(res_tuple, tuple) else str(res_tuple)
                    results.append(str(desc))
                except Exception as exc:
                    return {
                        "ok": False,
                        "action": "instant",
                        "command": command,
                        "matched": True,
                        "executed": False,
                        "decision": "allow",
                        "verdict": "allow",
                        "summary": summary,
                        "actions": actions,
                        "error": str(exc),
                        "latency_ms": round((time.monotonic() - t0) * 1000.0, 2),
                    }
        else:
            results = [summary]

        # Ensure instant commands executed via stub/external engine still appear in ContextManager ledger
        if not has_os_control and len(cm.ledger.recent(64)) == pre_ledger_count:
            for act in actions:
                if isinstance(act, dict):
                    l_idx = cm.ledger.record_pre(act, run_id=0, step=0)
                    cm.ledger.finalize_post(l_idx, status="ok", summary=summary[:120])

        if bool(getattr(match, "is_scroll", False)):
            try:
                self._last_instant_scroll = (time.monotonic(), float(getattr(match, "scroll_dy", 0.0)))
            except (TypeError, ValueError):
                pass

        bridge = self._maybe_bridge()
        if bridge is not None:
            bridge.emit_neuron_pulse_async("motor", "skill_adapter", 0.75, f"Instant: {summary[:90]}")

        resp_doc: Dict[str, Any] = {
            "ok": True if not os_receipts else all(bool(r.get("ok")) for r in os_receipts),
            "action": "instant",
            "command": command,
            "matched": True,
            "executed": True,
            "decision": "allow",
            "verdict": "allow",
            "summary": summary,
            "actions": actions,
            "results": results,
            "latency_ms": round((time.monotonic() - t0) * 1000.0, 2),
        }
        if os_receipts:
            last_os = os_receipts[-1]
            resp_doc["os_control"] = last_os
            resp_doc["schema"] = last_os.get("schema")
            resp_doc["applied"] = last_os.get("applied")
            resp_doc["verified_state"] = last_os.get("verified_state")
            resp_doc["read_back_match"] = last_os.get("read_back_match")
            resp_doc["receipt_id"] = last_os.get("receipt_id")
            resp_doc["spoken_reply"] = last_os.get("spoken_reply")
        return resp_doc

    def _handle_observe(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        """Return latest screen frame JPEG b64 + AT-SPI #N elements + active window + status."""
        include_image = _parse_bool(cmd.get("include_image"), True)
        fresh = _parse_bool(cmd.get("fresh"), False)
        try:
            max_elements = max(0, min(200, int(cmd.get("max_elements", 50))))
        except (TypeError, ValueError):
            max_elements = 50

        eng = getattr(self, "engine", None)
        stream = getattr(eng, "stream", None) if eng is not None else None
        frame = None
        if stream is not None:
            if not fresh and callable(getattr(stream, "get_latest", None)):
                try:
                    frame = stream.get_latest()
                except Exception:
                    frame = None
            if frame is None and callable(getattr(stream, "capture_once", None)):
                try:
                    frame = stream.capture_once()
                except Exception:
                    frame = None

        b64_jpeg = ""
        frame_meta: Dict[str, Any] = {}
        active_window: Dict[str, Any] = {}
        raw_elements: List[Any] = []

        if frame is not None:
            if include_image:
                b64_jpeg = str(getattr(frame, "b64_jpeg", "") or "")
                if not b64_jpeg:
                    raw_jpg = getattr(frame, "jpeg_bytes", b"")
                    if raw_jpg:
                        b64_jpeg = base64.b64encode(raw_jpg).decode("ascii")
            aw = getattr(frame, "active_window", None)
            if isinstance(aw, dict):
                active_window = dict(aw)
            el_list = getattr(frame, "atspi_elements", None)
            if isinstance(el_list, list):
                raw_elements = el_list
            frame_meta = {
                "ts": getattr(frame, "ts", None),
                "width": getattr(frame, "width", 0),
                "height": getattr(frame, "height", 0),
                "logical_w": getattr(frame, "logical_w", 0),
                "logical_h": getattr(frame, "logical_h", 0),
                "monitor_x": getattr(frame, "monitor_x", 0),
                "monitor_y": getattr(frame, "monitor_y", 0),
                "monitor_name": getattr(frame, "monitor_name", ""),
                "delta_score": getattr(frame, "delta_score", 0.0),
                "capture_backend": getattr(frame, "capture_backend", ""),
                "privacy_masked_count": getattr(frame, "privacy_masked_count", 0),
                "scoped_window": getattr(frame, "scoped_window", ""),
                "cursor_norm": getattr(frame, "cursor_norm", None),
                "dirty_pct": getattr(frame, "dirty_pct", 0.0),
            }

        if not active_window:
            try:
                active_window = get_active_window_info() or {}
            except Exception:
                active_window = {}

        tier_raw = ""
        resolve_tier = getattr(self, "_resolve_os_tier", None)
        if callable(resolve_tier):
            try:
                tier_raw = str(resolve_tier() or "")
            except Exception:
                tier_raw = ""
        if not tier_raw:
            theme = getattr(self, "theme", None)
            if isinstance(theme, dict) and theme.get("ui_shell"):
                tier_raw = str(theme.get("ui_shell") or "")
        tier_key = normalize_tier(tier_raw) if tier_raw else "aitheros"
        policies = TIER_CONTEXT_POLICIES if isinstance(TIER_CONTEXT_POLICIES, dict) else {"hearth": {"privacy_locked": True}}
        tier_locked = bool(policies.get(tier_key, {}).get("privacy_locked"))
        cfg = getattr(self, "cfg", None)
        cfg_mask = bool(cfg.get("privacy_mask", True)) if isinstance(cfg, dict) else True
        privacy_on = True if tier_locked else cfg_mask
        aw_cls = str(active_window.get("class") or active_window.get("initialClass") or "")
        aw_title = str(active_window.get("title") or "")
        aw_sensitive = privacy_on and (is_sensitive_window_meta(aw_cls, aw_title) or bool(detect_secret_text(aw_title)))
        if aw_sensitive:
            active_window = dict(active_window)
            active_window["title"] = "[REDACTED]"
            active_window["sensitive"] = True

        elements: List[Dict[str, Any]] = []
        for idx, el in enumerate(raw_elements[:max_elements], start=1):
            if isinstance(el, dict):
                item = dict(el)
                item.setdefault("id", idx)
                item.setdefault("ref", f"#{idx}")
                if privacy_on:
                    for _k in ("name", "value", "description", "label", "title", "text", "placeholder", "tooltip"):
                        if item.get(_k):
                            _cleaned, _had_sec = scrub_inline_secrets(str(item[_k]))
                            item[_k] = "[REDACTED]" if _had_sec else _cleaned
                elements.append(item)

        status_info: Dict[str, Any] = {}
        if eng is not None and callable(getattr(eng, "get_status", None)):
            try:
                st = eng.get_status()
                if isinstance(st, dict):
                    status_info = dict(st)
            except Exception:
                pass
        status_info.setdefault("mode", str(getattr(self, "cfg", {}).get("mode") or "drive"))
        status_info["submap_active"] = self.submap_active
        status_info["sandbox_active"] = self._is_sandbox_active()
        status_info["version"] = __version__

        out_doc: Dict[str, Any] = {
            "ok": True,
            "action": "observe",
            "b64_jpeg": b64_jpeg if include_image else "",
            "frame": frame_meta,
            "active_window": active_window,
            "atspi_elements": elements,
            "element_count": len(elements),
            "status": status_info,
        }
        if _parse_bool(cmd.get("include_context"), True):
            try:
                cm = self._get_context_mgr()
                cm.set_active_verb("observe")
                env = cm.capture_envelope(
                    frame=frame,
                    active_window=active_window,
                    include_elements=False,
                    include_clipboard=False,
                    max_tokens=500,
                    fresh=fresh,
                )
                out_doc["context"] = {
                    "schema": env.get("schema"),
                    "session_id": env.get("session_id"),
                    "os_tier": env.get("os_tier"),
                    "workspace_id": env.get("workspace_id"),
                    "active_window": env.get("active_window"),
                    "active_verb": env.get("active_verb"),
                    "recent_steps": env.get("recent_steps"),
                    "token_budget": env.get("token_budget"),
                    "privacy_tier": env.get("privacy_tier"),
                    "scrubbed": env.get("scrubbed", True),
                    "summary": env.get("summary", ""),
                    "updated_at": env.get("updated_at"),
                }
            except Exception:
                pass
        return out_doc

    def dispatch_command(self, cmd: Dict[str, Any]) -> Dict[str, Any]:
        action = str(cmd.get("action") or "status").strip().lower()

        if action == "health":
            st = self.engine.get_status()
            return {
                "ok": True,
                "service": "awdive",
                "version": __version__,
                "port": HTTP_PORT,
                "uptime_s": round(time.time() - self._started_at, 1),
                "phase": st.get("phase", "idle"),
                "mode": st.get("mode", self.cfg.get("mode", "drive")),
                "step": int(st.get("step") or 0),
                "goal": str(st.get("goal") or ""),
                "status_text": str(st.get("status_text") or ""),
                "active": bool(st.get("active")),
                "paused_takeover": bool(st.get("paused_takeover")),
                "hud_visible": bool(self.hud and self.hud.get_visible()),
                "os_preset": self.theme.get("preset"),
                "os_brand": self.theme.get("brand_name"),
                "ui_shell": self.theme.get("ui_shell", "aitheros"),
                "layout_mode": self.theme.get("layout_mode", "command"),
                "kicker_brand": self.theme.get("kicker_brand", "AITHEROS"),
                "kicker_glyph": self.theme.get("kicker_glyph", "◆"),
                "bg_deep": self.theme.get("bg_deep", "#080a0c"),
                "accent": self.theme.get("accent"),
                "accent_alt": self.theme.get("accent_alt"),
                "vision_url": st.get("vision_url"),
                "vision_model": st.get("vision_model"),
                "privacy_mask": bool(self.cfg.get("privacy_mask", True)),
                "scope_window": str(self.cfg.get("scope_window") or ""),
                "submap_active": self.submap_active,
                "sandbox_active": self._is_sandbox_active(),
                "listening": bool(getattr(self.voice, "is_listening", False)),
            }

        if action == "status":
            st = dict(self.engine.get_status() or {})
            bridge = self._maybe_bridge()
            integ_summary = (
                bridge.status_summary()
                if bridge is not None
                else self._get_bridge().status_summary(refresh_if_stale_s=0.0)
            )
            os_tier = self._resolve_os_tier()
            cm = getattr(self, "context_mgr", None)
            ctx_summary: Dict[str, Any] = {}
            if cm is not None:
                try:
                    cached_env = getattr(cm, "_last_envelope", None) or {}
                    pins = cm.get_pins()
                    recent_cnt = len(cm.ledger.recent(6))
                    ctx_summary = {
                        "schema": "aither.context.v1",
                        "session_id": str(cached_env.get("session_id") or getattr(cm, "_session_id", "")),
                        "os_tier": os_tier,
                        "active_verb": str(cached_env.get("active_verb") or getattr(cm, "_active_verb", "idle")),
                        "workspace_id": str(cached_env.get("workspace_id") or ""),
                        "recent_steps_count": recent_cnt,
                        "token_budget": int(
                            cached_env.get("token_budget")
                            or (cached_env.get("budget") or {}).get("max_tokens")
                            or 900
                        ),
                        "privacy_tier": str(cached_env.get("privacy_tier") or "operator_scoped"),
                        "pins": pins,
                        "ledger_count": len(cm.ledger.recent(32)),
                    }
                except Exception:
                    ctx_summary = {}

            get_route = getattr(self.engine, "get_model_route", None)
            model_route = st.get("model_route") or (get_route() if callable(get_route) else {})
            get_usage = getattr(self.engine, "get_usage_summary", None)
            usage_summary = st.get("usage_summary") or (get_usage() if callable(get_usage) else {})

            tel_summary: Dict[str, Any] = {"action_count": 0, "last_run_file": None}
            eng_tel = getattr(self.engine, "_telemetry", None)
            if eng_tel is not None:
                try:
                    recs = eng_tel.get_records()
                    tel_summary = {
                        "action_count": len(recs),
                        "last_run_file": str(getattr(eng_tel, "path", "") or ""),
                    }
                except Exception:
                    pass

            st.update({
                "ok": True,
                "version": __version__,
                "hud_visible": bool(self.hud and self.hud.get_visible()),
                "listening": bool(getattr(self.voice, "is_listening", False)),
                "os_preset": self.theme.get("preset"),
                "os_brand": self.theme.get("brand_name"),
                "ui_shell": self.theme.get("ui_shell", "aitheros"),
                "os_tier": os_tier,
                "layout_mode": self.theme.get("layout_mode", "command"),
                "kicker_brand": self.theme.get("kicker_brand", "AITHEROS"),
                "kicker_glyph": self.theme.get("kicker_glyph", "◆"),
                "accent": self.theme.get("accent"),
                "privacy_mask": bool(self.cfg.get("privacy_mask", True)),
                "scope_window": str(self.cfg.get("scope_window") or ""),
                "submap_active": self.submap_active,
                "sandbox_active": self._is_sandbox_active(),
                "integrations": integ_summary,
                "context": ctx_summary,
                "model_route": model_route,
                "usage_summary": usage_summary,
                "telemetry_summary": tel_summary,
                "config": dict(self.cfg),
            })
            return st

        if action == "integrations":
            return {"action": "integrations", **self._get_bridge().probe_integrations()}

        if action == "omnivision":
            return self._handle_omnivision(cmd)

        if action == "swarm":
            return self._handle_swarm(cmd)

        if action in ("swarm_status", "swarm-status"):
            include_edge = _parse_bool(cmd.get("include_edge"), False)
            return {
                "ok": True,
                "action": "swarm_status",
                "planes": self._get_bridge().probe_swarm_planes(include_edge=include_edge),
            }

        if action in ("swarm_triage", "swarm-triage"):
            payload_txt = str(cmd.get("payload") or cmd.get("command") or cmd.get("goal") or "").strip()
            if not payload_txt:
                return {"ok": False, "action": "swarm_triage", "error": "payload required"}
            use_edge = _parse_bool(cmd.get("use_edge"), False)
            res = self._get_bridge().triage_microsec(payload_txt, use_edge=use_edge, timeout_s=cmd.get("timeout_s"))
            return {"action": "swarm_triage", **res}

        if action in ("os_control", "os-control"):
            cid = str(cmd.get("control_id") or "").strip()
            if not cid and cmd.get("command"):
                parsed = os_control.parse_os_control(str(cmd["command"]))
                if parsed is None:
                    return {"ok": False, "action": "os_control", "error": "unmatched os_control command"}
                act_doc = parsed
            elif cid:
                act_doc = {
                    "type": "os_control",
                    "control_id": cid,
                    "params": dict(cmd.get("params") or {}) if isinstance(cmd.get("params"), dict) else {},
                }
            else:
                return {"ok": False, "action": "os_control", "error": "control_id or command required"}
            tier_eff = str(cmd.get("os_tier") or self._resolve_os_tier())
            res = os_control.execute_os_control(
                act_doc,
                engine=getattr(self, "engine", None),
                daemon=self,
                os_tier=tier_eff,
            )
            if res.get("needs_confirmation"):
                cid_s = str(res.get("control_id") or "")
                summary = str(
                    res.get("action_summary")
                    or os_control.describe_os_control(cid_s, act_doc.get("params"))
                )
                pending = {
                    "action": dict(act_doc),
                    "os_tier": tier_eff,
                    "summary": summary,
                    "reason": str(res.get("reason") or res.get("spoken_reply") or "Confirmation required"),
                    "control_id": cid_s,
                }
                self._pending_os_confirm = pending
                if self.hud and callable(getattr(self.hud, "set_confirmation", None)):
                    self._ui_call(
                        lambda p=pending: self.hud.set_confirmation(
                            {
                                "reason": p["reason"],
                                "summary": p["summary"],
                                "action": p["action"],
                                "control_id": p["control_id"],
                                "os_tier": p["os_tier"],
                                "os_control": True,
                            }
                        )
                    )
            return {"action": "os_control", **res}

        if action in ("os_control_state", "os-control-state", "os_state"):
            return {
                "action": "os_control_state",
                **os_control.get_os_control_state(engine=getattr(self, "engine", None), daemon=self),
            }

        if action in ("os_control_confirm", "os-control-confirm", "os_confirm"):
            approved = _parse_bool(cmd.get("approved"), True)
            had_pending = bool(getattr(self, "_pending_os_confirm", None) or getattr(getattr(self, "engine", None), "_pending_confirm", None))
            self._handle_confirm(approved)
            return {
                "ok": True,
                "action": "os_control_confirm",
                "approved": approved,
                "had_pending": had_pending,
            }

        if action == "usage":
            eng = getattr(self, "engine", None)
            get_usage = getattr(eng, "get_usage_summary", None) if eng is not None else None
            usage = get_usage() if callable(get_usage) else {"ok": True, "total_requests": 0, "total_tokens": 0, "by_key": {}}
            return {"action": "usage", "os_tier": self._resolve_os_tier(), **usage}

        if action == "quotas":
            tel_mod = _load_optional_awdive_module("telemetry")
            probe_fn = getattr(tel_mod, "probe_quotas", None) if tel_mod is not None else None
            tenant = str(cmd.get("tenant_id") or "default")
            allow_tests = _parse_bool(cmd.get("allow_in_tests"), False)
            q_doc = (
                probe_fn(tenant_id=tenant, allow_in_tests=allow_tests)
                if callable(probe_fn)
                else {"ok": True, "tenant_id": tenant}
            )
            eng = getattr(self, "engine", None)
            get_usage = getattr(eng, "get_usage_summary", None) if eng is not None else None
            return {
                "action": "quotas",
                **q_doc,
                "local_usage": get_usage() if callable(get_usage) else {},
            }

        if action == "pulse":
            try:
                intensity = float(cmd.get("intensity")) if cmd.get("intensity") is not None else 0.8
            except (TypeError, ValueError):
                intensity = 0.8
            res = self._get_bridge().emit_neuron_pulse(
                str(cmd.get("pillar") or "executive"),
                str(cmd.get("neuron") or "aither"),
                intensity,
                str(cmd.get("detail") or ""),
            )
            return {"action": "pulse", **res}

        if action in ("sync-theme", "sync_theme", "reload-theme", "reload_theme"):
            t = self._reload_os_theme(overrides=cmd)
            return {
                "ok": True,
                "action": "sync-theme",
                "os_preset": t.get("preset"),
                "os_brand": t.get("brand_name"),
                "ui_shell": t.get("ui_shell", "aitheros"),
                "layout_mode": t.get("layout_mode", "command"),
                "kicker_brand": t.get("kicker_brand", "AITHEROS"),
                "kicker_glyph": t.get("kicker_glyph", "◆"),
                "bg_deep": t.get("bg_deep", "#080a0c"),
                "accent": t.get("accent"),
                "accent_alt": t.get("accent_alt"),
            }

        if action in ("esc-tap", "esc_tap"):
            return self.handle_esc_tap()

        if action == "privacy":
            return self._handle_privacy(cmd)

        if action == "scope":
            return self._handle_scope(cmd)

        if action == "sandbox":
            return self._handle_sandbox(cmd)

        if action in ("telemetry", "replay"):
            return self._handle_telemetry(cmd)

        if action == "instant":
            return self._handle_instant(cmd)

        if action == "observe":
            return self._handle_observe(cmd)

        if action == "context":
            return self._handle_context_get(cmd)

        if action in ("context_pin", "context-pin"):
            return self._handle_context_pin(cmd)

        if action in ("context_reset", "context-reset"):
            return self._handle_context_reset(cmd)

        if action == "ledger":
            return self._handle_ledger(cmd)

        if action == "rollback":
            return self._handle_rollback(cmd)

        if action == "toggle":
            def _do() -> bool:
                if not self.hud:
                    return False
                if self.engine.get_status().get("active"):
                    # awdive Ctrl+Space while active = instant stop!
                    self._handle_stop()
                    return False
                if self.hud.get_visible():
                    if self._is_voice_listening() or getattr(self.hud, "is_mic_active", False):
                        self._stop_mic_and_reset_ui(reset_status=True)
                    self.hud.hide()
                else:
                    self.theme = load_os_theme(self.cfg)
                    self.hud.apply_theme(self.theme, self.cfg)
                    self.hud.show_and_focus()
                    if self.cfg.get("auto_listen"):
                        self._handle_mic_toggle()
                return False
            GLib.idle_add(_do)
            return {"ok": True, "action": "toggle"}

        if action == "show":
            mode = cmd.get("mode")
            def _do_show() -> bool:
                if mode in VALID_MODES:
                    self._handle_settings_change({"mode": mode})
                if self.hud:
                    self.hud.show_and_focus()
                return False
            GLib.idle_add(_do_show)
            return {"ok": True, "action": "show", "mode": mode}

        if action == "hide":
            self._stop_mic_and_reset_ui(reset_status=True)
            GLib.idle_add(lambda: (self.hud.hide() if self.hud else None, False)[1])
            return {"ok": True, "action": "hide", "listening": False}

        if action in ("run", "drive", "guide", "background"):
            goal = str(cmd.get("goal") or cmd.get("prompt") or "").strip()
            req_mode = str(cmd.get("mode") or "").strip().lower()
            if action == "guide":
                mode = "guide"
            elif action == "background":
                mode = "background"
            elif action == "drive":
                # Respect explicit safe mode overrides (e.g. mode="guide") so callers never escalate silently!
                mode = req_mode if req_mode in ("drive", "guide", "background", "dry-run") else "drive"
            else:
                mode = req_mode or "drive"
            if mode not in ("drive", "guide", "background", "dry-run"):
                return {"ok": False, "action": action, "error": f"invalid mode: {mode}"}
            use_sandbox = _parse_bool(cmd.get("sandbox"), False)
            if mode != "drive":
                # Guarantee pointer-free modes (background, guide, dry-run) never hold takeover submap
                self._reset_drive_submap()
            if not goal:
                persisted_mode = mode if mode in VALID_MODES else str(self.cfg.get("mode") or "drive")
                GLib.idle_add(lambda: (self._handle_settings_change({"mode": persisted_mode}), self.hud.show_and_focus() if self.hud else None, False)[2])
                return {"ok": True, "action": action, "mode": persisted_mode, "hud": "opened"}
            if mode == "dry-run" and not use_sandbox:
                return {
                    "ok": True,
                    "action": action,
                    "mode": "dry-run",
                    "goal": goal,
                    "dry_run": True,
                    "executed": False,
                    "submap_active": self.submap_active,
                }
            if use_sandbox:
                dry_run = _parse_bool(cmd.get("dry_run"), False) or (mode == "dry-run")
                sb_res = self._get_sandbox().start(
                    goal=goal,
                    backend=cmd.get("sandbox_backend") or cmd.get("backend"),
                    resolution=str(cmd.get("sandbox_resolution") or cmd.get("resolution") or "1280x800"),
                    dry_run=dry_run,
                    output_name=cmd.get("output_name"),
                )
                if not sb_res.get("ok"):
                    return {"ok": False, "action": action, "sandbox": sb_res, "error": sb_res.get("error", "sandbox start failed")}
                self._sandbox_auto_owned = True
                if dry_run:
                    return {
                        "ok": True,
                        "action": action,
                        "mode": mode,
                        "goal": goal,
                        "dry_run": True,
                        "sandbox": sb_res,
                    }
                if isinstance(cmd.get("context"), dict):
                    self._get_context_mgr().merge_external_context(cmd["context"], preserve_on_next_start=True)
                self._ui_call(lambda: (self._handle_settings_change({"mode": mode}), self.hud.present() if self.hud else None))
                eng_res = self.engine.start_task(goal, mode=mode)
                return {**eng_res, "sandbox": sb_res}
            if isinstance(cmd.get("context"), dict):
                self._get_context_mgr().merge_external_context(cmd["context"], preserve_on_next_start=True)
            GLib.idle_add(lambda: (self._handle_settings_change({"mode": mode}), self.hud.present() if self.hud else None, False)[2])
            return self.engine.start_task(goal, mode=mode)

        if action == "annotate":
            shapes = cmd.get("shapes") if isinstance(cmd.get("shapes"), list) else []
            # Convert normalized coordinates to logical if lx/ly not already provided
            conv = []
            from .wayland_input import monitor_logical_bounds
            _ox, _oy, lw, lh, _sc = monitor_logical_bounds()
            inp = getattr(getattr(self, "engine", None), "input", None)
            def _norm_to_log(nx: float, ny: float) -> Tuple[int, int]:
                if inp is not None and callable(getattr(inp, "norm_to_logical", None)):
                    return inp.norm_to_logical(float(nx), float(ny))
                cx = max(0.0, min(1000.0, float(nx)))
                cy = max(0.0, min(1000.0, float(ny)))
                return (_ox + int(round(cx / 1000.0 * lw)), _oy + int(round(cy / 1000.0 * lh)))
            for sh in shapes:
                if not isinstance(sh, dict):
                    continue
                item = dict(sh)
                if "lx" not in item and "x" in item and "y" in item:
                    item["lx"], item["ly"] = _norm_to_log(float(item["x"]), float(item["y"]))
                if "lx2" not in item and "x2" in item and "y2" in item:
                    item["lx2"], item["ly2"] = _norm_to_log(float(item["x2"]), float(item["y2"]))
                if "lw" not in item and "w" in item and "h" in item:
                    item["lw"] = max(12, int(round(float(item["w"]) * lw / 1000.0)))
                    item["lh"] = max(12, int(round(float(item["h"]) * lh / 1000.0)))
                conv.append(item)
            GLib.idle_add(self._on_annotations, conv)
            return {"ok": True, "action": "annotate", "count": len(conv)}

        if action == "clear":
            GLib.idle_add(lambda: (self._handle_clear_annotations(), False)[1])
            return {"ok": True, "action": "clear"}

        if action == "stop":
            self._handle_stop()
            cleared = False
            if _parse_bool(cmd.get("clear_annotations"), False):
                self._ui_call(self._handle_clear_annotations)
                cleared = True
            return {
                "ok": True,
                "action": "stop",
                "listening": False,
                "submap_reset": True,
                "annotations_cleared": cleared,
            }

        if action == "resume":
            self._handle_resume()
            return {"ok": True, "action": "resume"}

        if action == "pause":
            self._handle_pause(str(cmd.get("reason") or "Paused by user"))
            return {"ok": True, "action": "pause", "submap_reset": True}

        if action == "confirm":
            approved = _parse_bool(cmd.get("approved"), False)
            self._handle_confirm(approved)
            return {"ok": True, "action": "confirm", "approved": approved}

        if action in ("voice_stop", "voice-stop"):
            self._stop_mic_and_reset_ui(reset_status=True)
            return {"ok": True, "action": "voice_stop", "listening": False}

        if action in ("voice_transcript", "voice-transcript", "voice_chat", "voice-chat"):
            txt = " ".join(str(cmd.get("text") or cmd.get("transcript") or cmd.get("command") or "").split()).strip()
            if not txt:
                return {"ok": False, "action": "voice_transcript", "error": "text is required"}
            sync = _parse_bool(cmd.get("sync"), True)
            speak = _parse_bool(cmd.get("speak"), False)
            sid = str(cmd.get("session_id") or "awdive-voice").strip()[:64] or "awdive-voice"
            if not _parse_bool(cmd.get("skip_os_control"), False):
                os_act = os_control.parse_os_control(txt)
                if os_act is not None:
                    res_os = os_control.execute_os_control(
                        os_act,
                        engine=getattr(self, "engine", None),
                        daemon=self,
                        os_tier=self._resolve_os_tier(),
                    )
                    spoken = str(res_os.get("spoken_reply") or res_os.get("action_summary") or "").strip()
                    if speak and spoken:
                        speak_fn = getattr(getattr(self, "voice", None), "speak", None)
                        if callable(speak_fn):
                            try:
                                speak_fn(spoken, enabled=bool(getattr(self, "cfg", {}).get("voice_feedback", True)))
                            except Exception:
                                pass
                    return {
                        "ok": bool(res_os.get("ok", True)),
                        "action": "voice_transcript",
                        "route": "os_control",
                        "text": txt,
                        "reply": spoken,
                        "result": res_os,
                    }
            if is_gui_computer_use_request(txt):
                dry_run = _parse_bool(cmd.get("dry_run"), False)
                if dry_run:
                    return {
                        "ok": True,
                        "action": "voice_transcript",
                        "route": "gui_drive",
                        "text": txt,
                        "dispatched": False,
                        "dry_run": True,
                    }
                eng_res = self.engine.start_task(txt)
                return {
                    "ok": bool(eng_res.get("ok", True)) if isinstance(eng_res, dict) else True,
                    "action": "voice_transcript",
                    "route": "gui_drive",
                    "text": txt,
                    "dispatched": True,
                    "result": eng_res if isinstance(eng_res, dict) else {},
                }
            chat_res = self._dispatch_conversational_voice(txt, sync=sync, speak=speak, session_id=sid)
            if not sync:
                return {"ok": True, "action": "voice_transcript", "route": "conversational", "text": txt, "pending": True}
            chat_doc = chat_res if isinstance(chat_res, dict) else {"ok": False, "error": "empty_response"}
            return {
                **chat_doc,
                "action": "voice_transcript",
                "route": "conversational",
                "text": txt,
            }

        if action == "voice":
            raw_state = cmd.get("state")
            force: Optional[bool] = None
            if _parse_bool(cmd.get("stop"), False):
                force = False
            elif raw_state is not None:
                s_val = str(raw_state).strip().lower()
                if s_val in ("off", "stop", "false", "0"):
                    force = False
                elif s_val in ("on", "start", "true", "1"):
                    force = True
            currently_on = bool(
                self._is_voice_listening()
                or (self.hud is not None and bool(getattr(self.hud, "is_mic_active", False)))
            )
            want_stop = (force is False) or (force is None and currently_on)
            if want_stop:
                self._stop_mic_and_reset_ui(reset_status=True)
                return {"ok": True, "action": "voice", "listening": False}
            self._ui_call(lambda: (self.hud.present() if self.hud else None, self._handle_mic_toggle(force=True)))
            return {"ok": True, "action": "voice", "listening": True}

        if action == "settings":
            updates = cmd.get("updates") if isinstance(cmd.get("updates"), dict) else {}
            if updates:
                self._handle_settings_change(updates)
            return {"ok": True, "config": dict(self.cfg)}

        return {"ok": False, "error": f"unknown action: {action}"}

    def _start_unix_socket(self) -> None:
        SOCK_PATH.unlink(missing_ok=True)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(SOCK_PATH))
        os.chmod(SOCK_PATH, 0o600)
        srv.listen(16)
        srv.settimeout(1.0)
        self._sock_server = srv

        def _accept_loop() -> None:
            while not self._stop.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    conn.settimeout(2.0)
                    chunks: List[bytes] = []
                    total = 0
                    while total < 1048576:
                        buf = conn.recv(65536)
                        if not buf:
                            break
                        chunks.append(buf)
                        total += len(buf)
                        if b"\n" in buf:
                            break
                    raw = b"".join(chunks).decode("utf-8", errors="ignore").strip()
                    if not raw:
                        resp = {"ok": False, "error": "empty"}
                    elif raw.startswith("{"):
                        resp = self.dispatch_command(json.loads(raw))
                    else:
                        resp = self.dispatch_command({"action": raw})
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                except Exception as exc:
                    try:
                        conn.sendall((json.dumps({"ok": False, "error": str(exc)}) + "\n").encode("utf-8"))
                    except OSError:
                        pass
                finally:
                    conn.close()

        threading.Thread(target=_accept_loop, name="awdive-sock", daemon=True).start()

    def _start_http_server(self) -> None:
        daemon = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

            def _send(self, code: int, obj: Dict[str, Any]) -> None:
                body = (json.dumps(obj) + "\n").encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Private-Network", "true")
                self.end_headers()
                self.wfile.write(body)

            def do_OPTIONS(self) -> None:
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Private-Network", "true")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.end_headers()

            def do_GET(self) -> None:
                raw_path, _, query = self.path.partition("?")
                p = raw_path.rstrip("/") or "/health"
                if p == "/health":
                    self._send(200, daemon.dispatch_command({"action": "health"}))
                elif p == "/status":
                    self._send(200, daemon.dispatch_command({"action": "status"}))
                elif p == "/settings":
                    self._send(200, daemon.dispatch_command({"action": "settings"}))
                elif p == "/privacy":
                    self._send(200, daemon.dispatch_command({"action": "privacy"}))
                elif p == "/scope":
                    self._send(200, daemon.dispatch_command({"action": "scope"}))
                elif p == "/integrations":
                    self._send(200, daemon.dispatch_command({"action": "integrations"}))
                elif p == "/usage":
                    self._send(200, daemon.dispatch_command({"action": "usage"}))
                elif p == "/quotas":
                    qs = urllib.parse.parse_qs(query)
                    q_cmd: Dict[str, Any] = {"action": "quotas"}
                    if qs.get("tenant_id"):
                        q_cmd["tenant_id"] = qs["tenant_id"][0]
                    self._send(200, daemon.dispatch_command(q_cmd))
                elif p == "/swarm/status":
                    qs = urllib.parse.parse_qs(query)
                    inc_edge = _parse_bool((qs.get("include_edge") or ["0"])[0], False)
                    self._send(200, daemon.dispatch_command({"action": "swarm_status", "include_edge": inc_edge}))
                elif p in ("/os-control/state", "/os/state"):
                    self._send(200, daemon.dispatch_command({"action": "os_control_state"}))
                elif p == "/telemetry":
                    qs = urllib.parse.parse_qs(query)
                    tel_cmd: Dict[str, Any] = {"action": "telemetry"}
                    if qs.get("file"):
                        tel_cmd["file"] = qs["file"][0]
                    if qs.get("limit"):
                        try:
                            tel_cmd["limit"] = int(qs["limit"][0])
                        except ValueError:
                            pass
                    self._send(200, daemon.dispatch_command(tel_cmd))
                elif p == "/observe":
                    qs = urllib.parse.parse_qs(query)
                    obs_cmd: Dict[str, Any] = {"action": "observe"}
                    if qs.get("include_image"):
                        obs_cmd["include_image"] = _parse_bool(qs["include_image"][0], True)
                    if qs.get("include_context"):
                        obs_cmd["include_context"] = _parse_bool(qs["include_context"][0], True)
                    if qs.get("fresh"):
                        obs_cmd["fresh"] = _parse_bool(qs["fresh"][0], False)
                    if qs.get("max_elements"):
                        try:
                            obs_cmd["max_elements"] = int(qs["max_elements"][0])
                        except ValueError:
                            pass
                    self._send(200, daemon.dispatch_command(obs_cmd))
                elif p == "/context":
                    qs = urllib.parse.parse_qs(query)
                    ctx_cmd: Dict[str, Any] = {"action": "context"}
                    if qs.get("fresh"):
                        ctx_cmd["fresh"] = _parse_bool(qs["fresh"][0], False)
                    if qs.get("include_elements"):
                        ctx_cmd["include_elements"] = _parse_bool(qs["include_elements"][0], True)
                    if qs.get("include_clipboard"):
                        ctx_cmd["include_clipboard"] = _parse_bool(qs["include_clipboard"][0], True)
                    if qs.get("max_tokens"):
                        try:
                            ctx_cmd["max_tokens"] = int(qs["max_tokens"][0])
                        except ValueError:
                            pass
                    if qs.get("goal"):
                        ctx_cmd["goal"] = qs["goal"][0]
                    self._send(200, daemon.dispatch_command(ctx_cmd))
                elif p == "/ledger":
                    qs = urllib.parse.parse_qs(query)
                    led_cmd: Dict[str, Any] = {"action": "ledger"}
                    if qs.get("limit"):
                        try:
                            led_cmd["limit"] = int(qs["limit"][0])
                        except ValueError:
                            pass
                    self._send(200, daemon.dispatch_command(led_cmd))
                elif p == "/omnivision":
                    qs = urllib.parse.parse_qs(query)
                    raw_lim = (qs.get("limit") or ["5"])[0]
                    try:
                        lim = int(raw_lim)
                    except ValueError:
                        lim = 5
                    self._send(200, daemon.dispatch_command({"action": "omnivision", "limit": lim}))
                elif p == "/sandbox" or p.startswith("/sandbox/"):
                    sub_op = p.split("/", 2)[2] if p.startswith("/sandbox/") else ""
                    if not sub_op and "op=probe" in query:
                        sub_op = "probe"
                    op = sub_op if sub_op in ("probe", "status") else "status"
                    res = daemon.dispatch_command({"action": "sandbox", "op": op})
                    self._send(200 if res.get("ok") else 400, res)
                else:
                    self._send(404, {"ok": False, "error": f"not found: {p}"})

            def do_POST(self) -> None:
                p = self.path.split("?", 1)[0].strip("/")
                n = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(min(n, 262144)) if n > 0 else b"{}"
                try:
                    data = json.loads(raw.decode("utf-8", errors="ignore") or "{}")
                    if not isinstance(data, dict):
                        data = {}
                except Exception:
                    data = {}
                if p.startswith("sandbox/"):
                    sub_op = p.split("/", 1)[1].strip("/")
                    data["action"] = "sandbox"
                    data.setdefault("op", sub_op)
                elif p == "omnivision":
                    data["action"] = "omnivision"
                    data["push"] = True
                elif p == "swarm":
                    data["action"] = "swarm"
                elif p in ("swarm/status", "swarm-status"):
                    data["action"] = "swarm_status"
                elif p == "swarm/triage":
                    data["action"] = "swarm_triage"
                elif p in ("os-control", "os/control"):
                    data["action"] = "os_control"
                elif p in ("os-control/state", "os/state", "os-control-state"):
                    data["action"] = "os_control_state"
                elif p in ("os/confirm", "os-control/confirm"):
                    data["action"] = "os_control_confirm"
                elif p == "instant":
                    data["action"] = "instant"
                elif p in ("context/pin", "context-pin"):
                    data["action"] = "context_pin"
                elif p in ("context/reset", "context-reset"):
                    data["action"] = "context_reset"
                elif p == "rollback":
                    data["action"] = "rollback"
                elif p == "voice/stop":
                    data["action"] = "voice_stop"
                elif p in ("voice/transcript", "voice/chat"):
                    data["action"] = "voice_transcript"
                elif p == "background":
                    data["action"] = "background"
                else:
                    action = p or str(data.get("action") or "status")
                    if action == "settings" and "updates" not in data:
                        data = {"action": "settings", "updates": data}
                    else:
                        data["action"] = action
                res = daemon.dispatch_command(data)
                self._send(200 if res.get("ok") else 400, res)

        srv = ThreadingHTTPServer((HTTP_HOST, HTTP_PORT), Handler)
        self._http_server = srv
        threading.Thread(target=srv.serve_forever, name="awdive-http", daemon=True).start()

    def run(self) -> int:
        _ensure_wayland_env()
        if not Gtk.init_check():
            print(
                f"awdive daemon: Gtk.init_check() failed (WAYLAND_DISPLAY={os.environ.get('WAYLAND_DISPLAY')!r}, "
                f"XDG_RUNTIME_DIR={os.environ.get('XDG_RUNTIME_DIR')!r}); exiting so systemd can retry.",
                file=sys.stderr,
                flush=True,
            )
            return 1
        PID_PATH.write_text(f"{os.getpid()}\n", encoding="utf-8")
        atexit.register(self._reset_drive_submap, force=True)
        atexit.register(self._get_sandbox().cleanup_all)
        app = Gtk.Application(application_id="com.aitherium.awnix.awdive")
        init_failed: List[BaseException] = []

        def _on_activate(_app: Gtk.Application) -> None:
            try:
                # Guarantee clean submap state on startup (recovers from any prior crash)
                self._reset_drive_submap(force=True)
                self._build_ui()
                self._start_unix_socket()
                self._start_http_server()
            except BaseException as exc:
                init_failed.append(exc)
                traceback.print_exc(file=sys.stderr)
                sys.stderr.flush()
                app.quit()
                return
            app.hold()  # Stay pre-warmed even when HUD is hidden (only AFTER UI+IPC bind!)
            bridge = self._maybe_bridge()
            if bridge is not None:
                bridge.probe_integrations_async()
                bridge.emit_neuron_pulse_async("executive", "aither", 0.5, "awdive daemon ready")

        app.connect("activate", _on_activate)

        def _shutdown(*_a: Any) -> bool:
            try:
                self._stop.set()
                self._stop_barge_in_watch()
                self.voice.stop_listening()
                self.voice.stop_speaking()
                self.engine.stop(reason="Daemon shutdown")
                self._get_sandbox().cleanup_all()
                bridge = self._maybe_bridge()
                if bridge is not None:
                    bridge.close()
            finally:
                self._reset_drive_submap(force=True)
            if self._http_server:
                threading.Thread(target=self._http_server.shutdown, daemon=True).start()
            if self._sock_server:
                try:
                    self._sock_server.close()
                except OSError:
                    pass
            SOCK_PATH.unlink(missing_ok=True)
            PID_PATH.unlink(missing_ok=True)
            app.quit()
            return False

        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, _shutdown)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, _shutdown)
        try:
            rc = app.run(None)
            return 1 if init_failed else rc
        finally:
            self._reset_drive_submap(force=True)
