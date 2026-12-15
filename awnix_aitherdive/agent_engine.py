"""Real-time multimodal Vision-Action Engine for awnix-aitherdive (OpenAI AitherDive clone).

Supports:
  - Auto-discovery of fastest live vision endpoint across awnix / AitherOS / AitherMesh
  - Continuous screen-stream vision loop with multi-action micro-batching (Fastest vs Balanced tier)
  - Drive Mode (autonomous click/type/scroll/drag/hotkey) & Guide Mode (on-screen visual annotations only)
  - Mid-stream asynchronous user interruption & live steering
  - Physical-mouse takeover pause & double-Escape instant abort
  - High-impact safety guardrails (auto-pause + countdown confirmation before destructive/send actions)
"""
from __future__ import annotations

import json
import os
import re
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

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

STRUCTURED_FALLBACK_CANDIDATES: List[Tuple[str, str]] = [
    ("https://127.0.0.1:8150/v1/chat/completions", "inkling-2-mini"),
    ("http://127.0.0.1:10000/v1/chat/completions", "default"),
]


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


def probe_vision_backend(cfg: Dict[str, Any]) -> Tuple[str, str]:
    """Return the fastest live (chat_completions_url, model_id) supporting multimodal vision."""
    custom_url = str(
        cfg.get("vision_url")
        or os.environ.get("AITHERDIVE_VISION_URL")
        or os.environ.get("AWVISION_URL")
        or ""
    ).strip()
    custom_model = str(
        cfg.get("vision_model")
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
    # 1. Probe configured/local OpenAI-compatible vision endpoints (e.g. MicroScheduler :8150, awzeal :10000, llama.cpp :8080)
    probe_bases: List[Tuple[str, str]] = []
    for extra in (cfg.get("vision_endpoints") or []):
        if isinstance(extra, str) and extra.strip():
            probe_bases.append((extra.strip().rstrip("/"), "aither-vision"))
    probe_bases.extend([
        ("https://127.0.0.1:8150", "aither-vision"),
        ("http://127.0.0.1:10000", "aitherzeal-35b"),
        ("http://127.0.0.1:8080", "default"),
    ])
    for base, preferred in probe_bases:
        try:
            with urllib.request.urlopen(
                f"{base}/v1/models",
                timeout=2.5,
                context=ctx if base.startswith("https://") else None,
            ) as r:
                d = json.loads(r.read().decode("utf-8", "ignore"))
            models = d.get("data") or []
            for m in models:
                mid = str(m.get("id") or "")
                avail = (m.get("aither") or {}).get("available")
                if mid == preferred and (avail is None or avail is True):
                    return (f"{base}/v1/chat/completions", preferred)
            if models:
                return (f"{base}/v1/chat/completions", str(models[0].get("id") or preferred))
        except Exception:
            pass

    return VISION_CANDIDATES[0]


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


def is_high_risk_action(action: Dict[str, Any], thought: str = "") -> Optional[str]:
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


class AitherDiveEngine:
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
        max_dim = 800 if self.cfg.get("speed_tier") == "fastest" else 1120
        self.stream = LiveScreenStream(fps=float(self.cfg.get("stream_fps") or 3.5), max_dim=max_dim)

        self._lock = threading.RLock()
        self._phase = "idle"  # idle | seeing | acting | paused_takeover | awaiting_confirm | guide | done | error
        self._status_text = "Ready · Ctrl+Space"
        self._goal = ""
        self._mode = str(self.cfg.get("mode") or "drive")
        self._step = 0
        self._history: List[str] = []
        self._steering_queue: List[str] = []
        self._stop_ev = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._pending_confirm: Optional[PendingConfirmation] = None
        self._vision_url, self._vision_model = probe_vision_backend(self.cfg)
        self._vlm_cooldown_until = 0.0
        self._last_latency_ms = 0.0

    def _handle_cursor_step(self, x: int, y: int) -> None:
        if self.on_cursor:
            try:
                self.on_cursor(x, y, self._phase in ("seeing", "acting"))
            except Exception:
                pass

    def update_config(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            self.cfg.update(updates)
            self._mode = str(self.cfg.get("mode") or "drive")
            max_dim = 960 if self.cfg.get("speed_tier") == "fastest" else 1280
            self.stream.configure(fps=float(self.cfg.get("stream_fps") or 3.5), max_dim=max_dim)
            self._vision_url, self._vision_model = probe_vision_backend(self.cfg)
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
        with self._lock:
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
                "last_latency_ms": self._last_latency_ms,
                "stream": self.stream.stats(),
                "history": list(self._history[-6:]),
            }

    def start_task(self, goal: str, *, mode: Optional[str] = None) -> Dict[str, Any]:
        clean = str(goal or "").strip()
        if not clean:
            return {"ok": False, "error": "empty goal"}

        with self._lock:
            if mode in ("drive", "guide"):
                self._mode = mode
            # If already running, treat as live mid-stream steering/redirection!
            if self._worker and self._worker.is_alive() and self._phase in ("seeing", "acting", "awaiting_confirm"):
                self._steering_queue.append(clean)
                self._status_text = f"Redirecting: {clean[:60]}"
                if self._pending_confirm:
                    self._pending_confirm.approved = False
                    self._pending_confirm.event.set()
                self._emit_state()
                return {"ok": True, "redirected": True, "goal": clean}

            self._stop_ev.clear()
            self.input.reset_takeover()
            self._goal = clean
            self._step = 0
            self._history = []
            self._steering_queue = []
            self._phase = "seeing"
            self._status_text = f"Seeing screen for: {clean[:58]}"
            self.stream.start()
            self._worker = threading.Thread(target=self._run_loop, name="aitherdive-agent", daemon=True)
            self._worker.start()

        self._emit_state()
        return {"ok": True, "started": True, "goal": clean, "mode": self._mode}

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
        self._stop_ev.set()
        self.stream.stop()
        with self._lock:
            if self._pending_confirm:
                self._pending_confirm.approved = False
                self._pending_confirm.event.set()
                self._pending_confirm = None
            self._phase = "paused_takeover" if paused_takeover else "idle"
            self._status_text = reason
        if self.on_confirm:
            self.on_confirm(None)
        if self.on_cursor:
            self.on_cursor(0, 0, False)
        if not paused_takeover and self.on_annotations:
            self.on_annotations([])
        self._emit_state()

    def _build_system_prompt(self) -> str:
        guide_clause = (
            "MODE = GUIDE (TUTOR ONLY): NEVER emit click/drag/type/key/scroll/open_app actions. "
            "ONLY emit 'annotate' shapes (circle, box, arrow, text) to visually highlight UI elements on screen "
            "and 'done' with a helpful spoken/written guide explaining where the user should click."
            if self._mode == "guide"
            else (
                "MODE = DRIVE (LIVE COMPUTER USE): Execute the user's goal directly and rapidly using actions. "
                "You may batch 2-4 deterministic sequential actions in one turn (for example: annotate -> click -> type -> key Return) "
                "for AitherDive-level speed. Always include a helpful brief 'annotate' circle/box on the element you are about to click "
                "so the user can follow along visually."
            )
        )
        return (
            "You are AitherDive, the real-time multimodal computer-use agent built into awnix / AitherOS / UprizeOS (Hyprland Wayland Linux).\n"
            "All screen coordinates use a normalized 0..1000 scale where (0,0) is top-left and (1000,1000) is bottom-right of the visible monitor.\n"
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
            "- Prefer exact coordinates centered on visible buttons/inputs. Ignore the top-center AitherDive HUD pill itself.\n"
            "- When the task is complete (or in Guide mode once annotations are drawn), finish with {\"type\": \"done\", \"summary\": \"...\"}."
        )

    def _call_vision_model(self, frame: ScreenFrame, user_goal: str, steer_notes: List[str]) -> Dict[str, Any]:
        ctx_lines = [
            f"Goal: {user_goal}",
            f"Step: {self._step + 1} / {int(self.cfg.get('max_steps') or 18)}",
            f"Active window: {json.dumps(frame.active_window)}",
            f"Cursor norm: ({frame.cursor_norm[0]}, {frame.cursor_norm[1]}) | Screen delta: {frame.delta_score}",
        ]
        if frame.open_windows:
            ctx_lines.append("Open windows: " + ", ".join(f"{w['class']}:{w['title'][:32]}(ws{w['ws']})" for w in frame.open_windows[:8]))
        if self._history:
            ctx_lines.append("Recent steps:\n" + "\n".join(f"- {h}" for h in self._history[-5:]))
        if steer_notes:
            ctx_lines.append("NEW LIVE USER REDIRECTION (prioritize immediately!): " + " | ".join(steer_notes))

        payload = {
            "model": self._vision_model,
            "temperature": 0.1,
            "max_tokens": 420 if self.cfg.get("speed_tier") == "fastest" else 650,
            "messages": [
                {"role": "system", "content": self._build_system_prompt()},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "\n".join(ctx_lines)},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{frame.b64_jpeg}"}},
                    ],
                },
            ],
        }
        candidates: List[Tuple[str, str]] = [(self._vision_url, self._vision_model)]
        for cu, cm in VISION_CANDIDATES:
            if (cu, cm) not in candidates:
                candidates.append((cu, cm))

        errs: List[str] = []
        data: Optional[Dict[str, Any]] = None
        if time.monotonic() >= self._vlm_cooldown_until:
            for url, model in candidates:
                payload["model"] = model
                t0 = time.monotonic()
                req = urllib.request.Request(
                    url,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                ctx = _ssl_noverify() if url.startswith("https://") else None
                t_lim = 2.5 if "127.0.0.1:10000" in url else 7.5
                try:
                    with urllib.request.urlopen(req, timeout=t_lim, context=ctx) as resp:
                        data = json.loads(resp.read().decode("utf-8", errors="replace"))
                    self._vision_url, self._vision_model = url, model
                    self._last_latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
                    break
                except Exception as exc:
                    errs.append(f"{model}: {exc}")
                    continue
            if data is None:
                self._vlm_cooldown_until = time.monotonic() + 90.0

        # Hybrid Structured OCR + Window-Geometry Fallback if VLM lane is busy/unavailable
        if data is None:
            ocr_items = _extract_ocr_boxes(frame, max_items=45)
            if ocr_items:
                ctx_lines.append("Visible on-screen text/UI elements (normalized 0..1000 coords):\n" + ", ".join(ocr_items))
            text_payload = {
                "temperature": 0.1,
                "max_tokens": 340,
                "messages": [
                    {"role": "system", "content": self._build_system_prompt()},
                    {"role": "user", "content": "\n".join(ctx_lines)},
                ],
            }
            fallback_cands: List[Tuple[str, str]] = []
            fb_url = str(self.cfg.get("fallback_url") or os.environ.get("AITHERDIVE_FALLBACK_URL") or "").strip()
            fb_model = str(self.cfg.get("fallback_model") or os.environ.get("AITHERDIVE_FALLBACK_MODEL") or "inkling-2-mini").strip()
            if fb_url:
                fallback_cands.append((fb_url, fb_model))
            elif self._vision_url:
                fallback_cands.append((self._vision_url, fb_model))
            for fu, fm in STRUCTURED_FALLBACK_CANDIDATES:
                if (fu, fm) not in fallback_cands:
                    fallback_cands.append((fu, fm))
            for url, model in fallback_cands:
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
                    self._vision_url, self._vision_model = url, f"{model}+ocr"
                    self._last_latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
                    break
                except Exception as exc:
                    errs.append(f"{model}+ocr: {exc}")
                    continue

        if data is None:
            raise RuntimeError("Vision failed: " + " | ".join(errs[:2]))
        content = ""
        try:
            content = str(data["choices"][0]["message"].get("content") or "")
        except Exception:
            pass
        parsed = _extract_json_obj(content)
        if parsed is None:
            return {"thought": content[:140], "actions": [{"type": "done", "summary": content[:180] or "Vision model returned no structured action."}]}
        return parsed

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

    def _exec_action(self, act: Dict[str, Any], frame: ScreenFrame) -> Tuple[str, bool]:
        """Execute a single action. Returns (summary_str, should_finish)."""
        kind = str(act.get("type") or "").strip().lower()
        speed = str(self.cfg.get("cursor_speed") or "fast")
        thresh = int(self.cfg.get("takeover_threshold_px") or 22)

        # In Guide mode, silently block mutating actions
        if self._mode == "guide" and kind not in ("annotate", "clear_annotations", "wait", "done"):
            return (f"guide-skipped {kind}", False)

        # Check physical mouse takeover before acting
        if kind in ("click", "move", "drag", "scroll") and self.input.check_physical_takeover(thresh):
            self.stop(reason="Paused — You moved the mouse (Takeover)", paused_takeover=True)
            return ("takeover", True)

        # Safety guardrail for high-risk actions
        if self.cfg.get("require_confirm_high_risk", True):
            risk_reason = is_high_risk_action(act)
            if risk_reason:
                ok = self._wait_high_risk_confirm(act, risk_reason)
                if not ok or self._stop_ev.is_set():
                    self.stop(reason="Cancelled high-impact action")
                    return (f"cancelled: {risk_reason}", True)
                with self._lock:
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
            lx, ly = self.input.norm_to_logical(float(act.get("x", 500)), float(act.get("y", 500)))
            btn = str(act.get("button") or "left").lower()
            clicks = int(act.get("clicks") or 1)
            label = str(act.get("label") or "")
            if self.on_ripple:
                self.on_ripple(lx, ly, label)
            ok = self.input.click(lx, ly, button=btn, clicks=clicks, speed=speed, takeover_threshold_px=thresh)
            if not ok:
                self.stop(reason="Paused — You moved the mouse (Takeover)", paused_takeover=True)
                return ("takeover", True)
            return (f"click({btn}x{clicks} @{lx},{ly} {label})", False)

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
            self._stop_ev.wait(ms / 1000.0)
            return (f"wait({ms}ms)", False)

        if kind == "done":
            summary = str(act.get("summary") or "Done")
            with self._lock:
                self._phase = "done"
                self._status_text = summary[:90]
            if self.on_speak and self.cfg.get("voice_feedback", True):
                self.on_speak(summary)
            self._emit_state()
            return (f"done: {summary}", True)

        return (f"unknown({kind})", False)

    def _run_loop(self) -> None:
        max_steps = max(1, min(40, int(self.cfg.get("max_steps") or 18)))
        try:
            self.input.connect()
            self.input.reset_takeover()
            while not self._stop_ev.is_set() and self._step < max_steps:
                if self.input.check_physical_takeover(int(self.cfg.get("takeover_threshold_px") or 22)):
                    self.stop(reason="Paused — You moved the mouse (Takeover)", paused_takeover=True)
                    return

                with self._lock:
                    self._phase = "seeing"
                    steer = list(self._steering_queue)
                    self._steering_queue.clear()
                    if steer:
                        self._goal = f"{self._goal} -> {steer[-1]}"
                    self._status_text = f"Seeing · Step {self._step + 1}"
                self._emit_state()

                frame = self.stream.get_latest(max_age_s=0.45)
                if frame is None:
                    self.stop(reason="Screen capture unavailable")
                    return

                plan = self._call_vision_model(frame, self._goal, steer)
                if self._stop_ev.is_set():
                    return

                thought = str(plan.get("thought") or "").strip()
                speak_txt = str(plan.get("speak") or "").strip()
                actions = plan.get("actions") if isinstance(plan.get("actions"), list) else []

                if speak_txt and self.on_speak and self.cfg.get("voice_feedback", True):
                    self.on_speak(speak_txt)

                with self._lock:
                    self._phase = "acting"
                    self._status_text = (thought or f"Acting · {len(actions)} step(s)")[:82]
                self._emit_state()

                finished = False
                for act in actions:
                    if self._stop_ev.is_set():
                        return
                    # Interrupt current batch immediately if user spoke/typed new redirection!
                    with self._lock:
                        if self._steering_queue:
                            break
                    if not isinstance(act, dict):
                        continue
                    summary, done = self._exec_action(act, frame)
                    self._history.append(summary)
                    if done:
                        finished = True
                        break
                    time.sleep(0.06)

                self._step += 1
                if finished:
                    self.stream.stop()
                    if self.on_cursor:
                        self.on_cursor(0, 0, False)
                    return

                # Brief settle so screen stream captures resulting UI change
                self._stop_ev.wait(0.22 if self.cfg.get("speed_tier") == "fastest" else 0.45)

            if not self._stop_ev.is_set():
                with self._lock:
                    self._phase = "done"
                    self._status_text = f"Reached step cap ({max_steps})"
                self._emit_state()
        except Exception as exc:
            with self._lock:
                self._phase = "error"
                self._status_text = f"Error: {str(exc)[:75]}"
            self._emit_state()
        finally:
            self.stream.stop()
            if self.on_cursor:
                self.on_cursor(0, 0, False)
