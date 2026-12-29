"""OmniVision + Neuron Swarms (Six Pillars) bidirectional integration bridge for awdive.

Connects awdive to the live local OS intelligence stack using real discovered routes:
  - OmniVision (`awnix-vision`):
      * Observations JSONL: `${XDG_STATE_HOME:-~/.local/state}/awnix/vision/observations.jsonl`
      * Live watch state:   `${XDG_RUNTIME_DIR:-/tmp}/awnix-vision/state.json`
  - Context Event Bus (`awnix-contextd`, default `http://127.0.0.1:9447`):
      * `GET  /health`
      * `GET  /context`
      * `POST /event`  (`{type, payload, source}`)
  - Mission Control / Six Pillars / Active Neurons (`awnix-mission-control`, default `http://127.0.0.1:9446`):
      * `GET  /health`
      * `GET  /api/cognitive/state`
      * `POST /api/cognitive/event`  (`{kind, pillar, neuron, intensity, detail, source}`)
      * `POST /a2a`  (JSON-RPC 2.0 `message/send` multi-spirit Neuron Swarm dispatch)
  - Local Persistent Agent Spine (`awsh-agent`, default `http://127.0.0.1:10001`):
      * `GET  /health`
      * `POST /chat`  (`{message, session_id}` with `X-Aither-Local-Token` when daemon-token exists)
  - Desktop Avatar / Fairy Bridge (`awdesk`, default `http://127.0.0.1:47931`):
      * `GET  /health`
      * `POST /events`  (`{type: "state", state: {phase, activity, ...}}`)

All endpoints and paths are 100% configurable via environment variables or constructor
arguments, fail soft with short timeouts, and never block the GTK4 main loop.
"""
from __future__ import annotations

import concurrent.futures
import datetime as _dt
import http.client
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

DEFAULT_CONTEXTD_URL = "http://127.0.0.1:9447"
DEFAULT_MISSION_CONTROL_URL = "http://127.0.0.1:9446"
DEFAULT_AGENT_URL = "http://127.0.0.1:10001"
DEFAULT_AWDESK_URL = "http://127.0.0.1:47931"
DEFAULT_HARNESS_URL = "http://127.0.0.1:8362"
DEFAULT_FUSION_URL = "http://127.0.0.1:8150"
DEFAULT_MICROSEC_URL = "http://127.0.0.1:8240"
DEFAULT_SWARM10K_URL = "https://swarm10k.agentvs.ai"
DEFAULT_SWARM100K_URL = "https://swarm100k.agentvs.ai"
DEFAULT_AWXR_URL = "http://127.0.0.1:9455"

_MICROSEC_BLOCK_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("remote_pipe_shell", re.compile(r"\b(?:curl|wget)\b[^\r\n]*\|\s*(?:env\s+|sudo\s+|xargs\s+)?(?:/[^\s]*/)?(?:ba|z|da|k|a)?sh\b", re.I)),
    ("encoded_pipe_shell", re.compile(r"\b(?:base64|xxd|openssl)\b[^\r\n]*\|\s*(?:env\s+|sudo\s+)?(?:/[^\s]*/)?(?:ba|z|da|k|a)?sh\b", re.I)),
    ("destructive_rm_rf", re.compile(r"\brm\s+-[^\s]*r[^\s]*f|\brm\s+-[^\s]*f[^\s]*r", re.I)),
    ("privileged_sudo", re.compile(r"(?:^|[;&|(\s])sudo\b", re.I)),
    ("raw_disk_format", re.compile(r"\bmkfs(?:\.[a-z0-9]+)?\b|\bdd\s+(?:[^\r\n]*\s+)?(?:if|of)=\S+", re.I)),
    ("data_exfiltration", re.compile(
        r"\bcurl\b[^\r\n]*(?:(?:-d|--data(?:-binary|-raw|-urlencode)?|-F|--form)\s*@|\s(?:-T|--upload-file)\b)"
        r"|\bwget\b[^\r\n]*--post-file\b"
        r"|\b(?:scp|rsync|nc|ncat|socat)\b[^\r\n]*(?:/etc/(?:passwd|shadow)|~/\.ssh/|\.ssh/id_|/\.aws/|\.env\b)",
        re.I,
    )),
    ("reverse_shell", re.compile(
        r"\b(?:nc|ncat|netcat)\b[^\r\n]*\s-(?:e|c)\s+\S+"
        r"|/dev/(?:tcp|udp)/\S+/\d+"
        r"|\bsocat\b[^\r\n]*EXEC:"
        r"|\bpython[23]?\b[^\r\n]*-c\b[^\r\n]*(?:\bimport\s+[^;\r\n]*\b(?:socket|pty)\b|\bfrom\s+(?:socket|pty)\s+import\b)"
        r"|\b(?:perl|ruby|php)\b[^\r\n]*-[er]\b[^\r\n]*\bsocket\b",
        re.I,
    )),
    ("fork_bomb", re.compile(r":\(\)\s*\{")),
)


def _is_test_runner_active() -> bool:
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

# Canonical mapping from awdive functional domains / pillars to Six Pillars + Active Neurons
# in awnix-mission-control's CognitiveSpine (`SYSTEM_NEURONS` + `SPIRIT_NEURONS`).
PILLAR_MAP: Dict[str, Tuple[str, str]] = {
    "vision": ("P1", "window_context"),
    "perception": ("P1", "window_context"),
    "p1": ("P1", "window_context"),
    "context": ("P2", "context_curator"),
    "memory": ("P2", "kv_prefix"),
    "p2": ("P2", "kv_prefix"),
    "swarm": ("P3", "mcts_router"),
    "routing": ("P3", "mcts_router"),
    "p3": ("P3", "mcts_router"),
    "voice": ("P4", "fairy_voice"),
    "executive": ("P4", "aither"),
    "orchestrator": ("P4", "aither"),
    "p4": ("P4", "aither"),
    "motor": ("P5", "skill_adapter"),
    "action": ("P5", "skill_adapter"),
    "annotation": ("P5", "iris"),
    "p5": ("P5", "skill_adapter"),
    "safety": ("P6", "decision_gate"),
    "guardrail": ("P6", "decision_gate"),
    "takeover": ("P6", "decision_gate"),
    "p6": ("P6", "decision_gate"),
}

KNOWN_SPINE_NEURONS: frozenset[str] = frozenset(
    {
        # System neurons
        "window_context",
        "intent_effort",
        "kv_prefix",
        "context_curator",
        "mcts_router",
        "skill_adapter",
        "fairy_voice",
        "mesh_health",
        "decision_gate",
        # Spirit neurons
        "aither",
        "atlas",
        "demiurge",
        "lyra",
        "iris",
        "vera",
        "saga",
        "hera",
    }
)

NEURON_ALIASES: Dict[str, str] = {
    "vision": "window_context",
    "screen": "window_context",
    "omnivision": "window_context",
    "annotate": "iris",
    "overlay": "iris",
    "motor": "skill_adapter",
    "pointer": "skill_adapter",
    "keyboard": "skill_adapter",
    "input": "skill_adapter",
    "voice": "fairy_voice",
    "mic": "fairy_voice",
    "stt": "fairy_voice",
    "tts": "fairy_voice",
    "safety": "decision_gate",
    "guardrail": "decision_gate",
    "takeover": "decision_gate",
    "executive": "aither",
    "planner": "intent_effort",
    "swarm": "mcts_router",
}

_KIND_RE = re.compile(r"[^a-zA-Z0-9_.-]+")


def _utc_iso(ts: Optional[float] = None) -> str:
    dt = _dt.datetime.fromtimestamp(time.time() if ts is None else float(ts), tz=_dt.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_url(raw: Optional[str], default: str) -> str:
    val = default if raw is None else str(raw).strip()
    if not val or val.lower() in ("off", "none", "disabled", "0", "false"):
        return ""
    return val.rstrip("/")


def _normalize_agent_base_url(raw: Optional[str], default: str) -> str:
    base = _normalize_url(raw, default)
    for suffix in ("/chat", "/health"):
        if base.lower().endswith(suffix):
            base = base[: -len(suffix)].rstrip("/")
    return base


def _default_observations_path() -> Path:
    env_p = os.environ.get("AWDIVE_OMNIVISION_LOG", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg_state).expanduser() if xdg_state else (Path.home() / ".local" / "state")
    return base / "awnix" / "vision" / "observations.jsonl"


def _default_state_path() -> Path:
    env_p = os.environ.get("AWDIVE_OMNIVISION_STATE", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    rt = os.environ.get("XDG_RUNTIME_DIR", "").strip() or "/tmp"
    return Path(rt) / "awnix-vision" / "state.json"


def _default_daemon_token_path() -> Path:
    env_p = os.environ.get("AWDIVE_DAEMON_TOKEN_PATH", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    return Path.home() / ".aither" / "daemon-token"


def _clean_kind(kind: str) -> str:
    cleaned = _KIND_RE.sub("_", str(kind or "observation").strip().lower()).strip("._-")
    return cleaned or "observation"


def _resolve_pillar_neuron(pillar: str, neuron: str) -> Tuple[str, str]:
    p_key = str(pillar or "executive").strip().lower()
    canonical_pillar, default_neuron = PILLAR_MAP.get(p_key, ("P4", "aither"))
    n_key = str(neuron or "").strip().lower()
    if n_key in KNOWN_SPINE_NEURONS:
        return canonical_pillar, n_key
    if n_key in NEURON_ALIASES:
        return canonical_pillar, NEURON_ALIASES[n_key]
    return canonical_pillar, default_neuron


def _map_awdesk_state(pillar: str, neuron: str, intensity: float) -> Tuple[str, str]:
    p_key = str(pillar or "").strip().lower()
    n_key = str(neuron or "").strip().lower()
    if p_key in ("voice", "stt", "tts") or n_key in ("fairy_voice", "voice", "mic"):
        return ("active", "listening") if intensity > 0.05 else ("inactive", "idle")
    if p_key in ("safety", "guardrail", "takeover") or n_key in ("decision_gate", "takeover"):
        return ("inactive", "idle")
    if intensity <= 0.05:
        return ("inactive", "idle")
    return ("active", "idle")


def _extract_a2a_reply(resp: Mapping[str, Any]) -> str:
    result = resp.get("result")
    if not isinstance(result, Mapping):
        return ""
    status = result.get("status")
    if isinstance(status, Mapping):
        msg = status.get("message")
        if isinstance(msg, Mapping):
            parts = msg.get("parts")
            if isinstance(parts, list):
                chunks = [
                    str(p.get("text") or "").strip()
                    for p in parts
                    if isinstance(p, Mapping) and str(p.get("text") or "").strip()
                ]
                if chunks:
                    return "\n".join(chunks)
    artifacts = result.get("artifacts")
    if isinstance(artifacts, list):
        for art in artifacts:
            if not isinstance(art, Mapping):
                continue
            parts = art.get("parts")
            if isinstance(parts, list):
                chunks = [
                    str(p.get("text") or "").strip()
                    for p in parts
                    if isinstance(p, Mapping) and str(p.get("text") or "").strip()
                ]
                if chunks:
                    return "\n".join(chunks)
    return ""


class _UnixHTTPConnection(http.client.HTTPConnection):
    """Minimal stdlib HTTP/1.1 client over an AF_UNIX stream socket."""

    def __init__(self, socket_path: str, timeout: float = 0.8) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


class OmniVisionNeuronBridge:
    """Bidirectional bridge between awdive, OmniVision, contextd, Six Pillars & Neuron Swarms."""

    def __init__(
        self,
        *,
        contextd_url: Optional[str] = None,
        contextd_sock: Optional[str] = None,
        mission_control_url: Optional[str] = None,
        agent_url: Optional[str] = None,
        awdesk_url: Optional[str] = None,
        harness_url: Optional[str] = None,
        fusion_url: Optional[str] = None,
        microsec_url: Optional[str] = None,
        swarm10k_url: Optional[str] = None,
        swarm100k_url: Optional[str] = None,
        awxr_url: Optional[str] = None,
        observations_path: Optional[Path] = None,
        state_path: Optional[Path] = None,
        daemon_token_path: Optional[Path] = None,
        http_timeout_s: float = 0.8,
        swarm_timeout_s: float = 35.0,
    ) -> None:
        self.contextd_url = _normalize_url(
            os.environ.get("AWDIVE_CONTEXTD_URL") if contextd_url is None else contextd_url,
            DEFAULT_CONTEXTD_URL,
        )
        self._explicit_contextd_sock = contextd_sock
        self.mission_control_url = _normalize_url(
            os.environ.get("AWDIVE_MISSION_CONTROL_URL") if mission_control_url is None else mission_control_url,
            DEFAULT_MISSION_CONTROL_URL,
        )
        self.agent_url = _normalize_agent_base_url(
            os.environ.get("AWDIVE_AGENT_URL") if agent_url is None else agent_url,
            DEFAULT_AGENT_URL,
        )
        env_desk = os.environ.get("AWDIVE_AWDESK_URL")
        if env_desk is None:
            env_desk = os.environ.get("AWDESK_URL")
        self.awdesk_url = _normalize_url(
            env_desk if awdesk_url is None else awdesk_url,
            DEFAULT_AWDESK_URL,
        )
        env_harness = os.environ.get("AWDIVE_HARNESS_URL") or os.environ.get("AITHER_AWSH_URL")
        self.harness_url = _normalize_url(
            env_harness if harness_url is None else harness_url,
            DEFAULT_HARNESS_URL,
        )
        env_fusion = os.environ.get("AWDIVE_FUSION_URL") or os.environ.get("AITHER_ROUTER_URL")
        self.fusion_url = _normalize_url(
            env_fusion if fusion_url is None else fusion_url,
            DEFAULT_FUSION_URL,
        )
        self.microsec_url = _normalize_url(
            os.environ.get("AWDIVE_MICROSEC_URL") if microsec_url is None else microsec_url,
            DEFAULT_MICROSEC_URL,
        )
        self.swarm10k_url = _normalize_url(
            os.environ.get("AWDIVE_SWARM10K_URL") if swarm10k_url is None else swarm10k_url,
            DEFAULT_SWARM10K_URL,
        )
        self.swarm100k_url = _normalize_url(
            os.environ.get("AWDIVE_SWARM100K_URL") if swarm100k_url is None else swarm100k_url,
            DEFAULT_SWARM100K_URL,
        )
        self._explicit_awxr_url = awxr_url is not None
        self.awxr_url = _normalize_url(
            os.environ.get("AWXR_URL") if awxr_url is None else awxr_url,
            DEFAULT_AWXR_URL,
        )
        self.observations_path = (
            Path(observations_path).expanduser() if observations_path is not None else _default_observations_path()
        )
        self.state_path = Path(state_path).expanduser() if state_path is not None else _default_state_path()
        self.daemon_token_path = (
            Path(daemon_token_path).expanduser() if daemon_token_path is not None else _default_daemon_token_path()
        )
        self.http_timeout_s = max(0.15, float(http_timeout_s))
        self.swarm_timeout_s = max(1.0, float(swarm_timeout_s))

        self._file_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._pulses_emitted = 0
        self._observations_emitted = 0
        self._swarm_dispatches = 0
        self._last_pulse: Optional[Dict[str, Any]] = None
        self._last_probe: Optional[Dict[str, Any]] = None
        self._last_probe_ts = 0.0
        self._inflight_async = 0
        self._max_async_backlog = 32
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix="awdive-bridge",
        )

    def close(self) -> None:
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass

    def _read_daemon_token(self) -> str:
        env_tok = os.environ.get("AWDIVE_DAEMON_TOKEN", "").strip()
        if env_tok:
            return env_tok
        try:
            if self.daemon_token_path.is_file():
                return self.daemon_token_path.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            pass
        return ""

    def _read_harness_token(self) -> str:
        for k in ("AWSH_TOKEN", "AITHER_HARNESS_TOKEN", "AITHER_AWSH_TOKEN"):
            v = os.environ.get(k, "").strip()
            if v:
                return v
        for fname in ("harness_token", "awdesk-awcopilot-harness-token", "daemon-token"):
            p = Path.home() / ".aither" / fname
            try:
                if p.is_file():
                    raw = p.read_text(encoding="utf-8", errors="ignore").strip()
                    if raw:
                        return raw
            except OSError:
                continue
        return ""

    @staticmethod
    def _ssl_context_for(url: str) -> Optional[ssl.SSLContext]:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https":
            return None
        host = (parsed.hostname or "").strip().lower().strip("[]")
        if host in ("127.0.0.1", "localhost", "::1"):
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            return ctx
        try:
            ip = ipaddress.ip_address(host)
            if not ip.is_global:
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                return ctx
        except ValueError:
            pass
        return ssl.create_default_context()

    def _http_json(
        self,
        method: str,
        url: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        headers: Optional[Dict[str, str]] = None,
        timeout_s: Optional[float] = None,
    ) -> Tuple[bool, int, Any, str]:
        """Fail-soft stdlib HTTP JSON request returning (ok, status_code, body, error)."""
        if not url:
            return False, 0, None, "disabled"
        req_headers: Dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": "awdive-bridge/2.0",
        }
        if headers:
            req_headers.update(headers)
        data: Optional[bytes] = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        timeout = self.http_timeout_s if timeout_s is None else float(timeout_s)
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method.upper())
        try:
            ctx = self._ssl_context_for(url)
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                code = int(getattr(resp, "status", 200) or 200)
                raw = resp.read().decode("utf-8", errors="replace").strip()
                if not raw:
                    return 200 <= code < 300, code, {}, ""
                try:
                    return 200 <= code < 300, code, json.loads(raw), ""
                except ValueError:
                    return 200 <= code < 300, code, {"raw": raw}, ""
        except urllib.error.HTTPError as exc:
            code = int(getattr(exc, "code", 0) or 0)
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:240]
            except Exception:
                pass
            return False, code, None, f"HTTP {code}: {detail or exc.reason}"
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            return False, 0, None, str(exc)

    def _resolve_contextd_sock(self) -> str:
        if not self.contextd_url:
            return ""
        if self.contextd_url.startswith("unix://"):
            return self.contextd_url[len("unix://"):].strip()
        if self._explicit_contextd_sock is not None:
            raw = str(self._explicit_contextd_sock).strip()
            if not raw or raw.lower() in ("off", "none", "disabled", "0", "false"):
                return ""
            return str(Path(raw).expanduser())
        if self.contextd_url != DEFAULT_CONTEXTD_URL:
            return ""
        for env_key in ("AWDIVE_CONTEXTD_SOCK", "AITHERD_USER_SOCK"):
            val = os.environ.get(env_key, "").strip()
            if val:
                if val.lower() in ("off", "none", "disabled", "0", "false"):
                    return ""
                return str(Path(val).expanduser())
        rt = os.environ.get("XDG_RUNTIME_DIR", "").strip() or f"/run/user/{os.getuid()}"
        return str(Path(rt) / "aither" / "user.sock")

    def _unix_http_json(
        self,
        method: str,
        socket_path: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        headers: Optional[Dict[str, str]] = None,
        timeout_s: Optional[float] = None,
    ) -> Tuple[bool, int, Any, str]:
        if not socket_path:
            return False, 0, None, "disabled"
        req_headers: Dict[str, str] = {
            "Host": "localhost",
            "Accept": "application/json",
            "User-Agent": "awdive-bridge/2.0",
        }
        if headers:
            req_headers.update(headers)
        body: Optional[bytes] = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        timeout = self.http_timeout_s if timeout_s is None else float(timeout_s)
        conn: Optional[_UnixHTTPConnection] = None
        try:
            conn = _UnixHTTPConnection(socket_path, timeout=timeout)
            conn.request(method.upper(), path, body=body, headers=req_headers)
            resp = conn.getresponse()
            code = int(resp.status or 0)
            raw = resp.read().decode("utf-8", errors="replace").strip()
            if not raw:
                return 200 <= code < 300, code, {}, ""
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = {"raw": raw}
            ok = 200 <= code < 300
            err = "" if ok else f"HTTP {code}"
            return ok, code, parsed, err
        except (OSError, http.client.HTTPException, TimeoutError, ValueError) as exc:
            return False, 0, None, str(exc)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _contextd_post_event(self, payload: Dict[str, Any]) -> Tuple[bool, int, Any, str]:
        if not self.contextd_url:
            return False, 0, None, "disabled"
        # Prefer aitherd-user Unix domain socket first whenever using default or unix:// transport
        # so live hosts never pay a ConnectionRefused retry against retired TCP :9447.
        sock_path = self._resolve_contextd_sock()
        if sock_path and Path(sock_path).exists():
            u_ok, u_code, u_body, u_err = self._unix_http_json(
                "POST", sock_path, "/context/event", payload
            )
            if u_ok or self.contextd_url.startswith("unix://"):
                return u_ok, u_code, u_body, u_err
        if not self.contextd_url.startswith("unix://"):
            return self._http_json("POST", f"{self.contextd_url}/event", payload)
        return False, 0, None, "user.sock unavailable"

    def read_user_context(self) -> Dict[str, Any]:
        """Read live /context/state from aitherd-user user.sock (<2ms) with retired TCP fallback."""
        sock_path = self._resolve_contextd_sock()
        if sock_path and Path(sock_path).exists():
            for ep in ("/context/state", "/context"):
                u_ok, _u_code, body, _u_err = self._unix_http_json("GET", sock_path, ep, timeout_s=0.25)
                if u_ok and isinstance(body, dict) and body.get("ok") is True:
                    return body
        if self.contextd_url and not self.contextd_url.startswith("unix://"):
            ok, _code, body, _err = self._http_json("GET", f"{self.contextd_url}/context", timeout_s=0.25)
            if ok and isinstance(body, dict):
                return {"ok": True, "state": body, "recent_events": []}
        return {"ok": False, "state": {}, "recent_events": []}

    def _submit_async(self, fn: Any, *args: Any, **kwargs: Any) -> bool:
        with self._stats_lock:
            if self._inflight_async >= self._max_async_backlog:
                return False
            self._inflight_async += 1

        def _wrapped() -> None:
            try:
                fn(*args, **kwargs)
            except Exception:
                pass
            finally:
                with self._stats_lock:
                    self._inflight_async = max(0, self._inflight_async - 1)

        try:
            self._executor.submit(_wrapped)
            return True
        except RuntimeError:
            with self._stats_lock:
                self._inflight_async = max(0, self._inflight_async - 1)
            return False

    # ------------------------------------------------------------------ OmniVision

    def read_omnivision_context(self, limit: int = 5) -> Dict[str, Any]:
        """Read recent observations from OmniVision JSONL + live watch state.json."""
        cap = max(1, min(int(limit or 5), 200))
        observations: List[Dict[str, Any]] = []
        total_lines = 0
        obs_exists = False
        obs_error = ""

        try:
            if self.observations_path.is_file():
                obs_exists = True
                # Bounded tail-read (64 KiB) so large JSONL logs never blow RAM/latency on every call.
                max_tail_bytes = max(65536, cap * 1024)
                st_size = self.observations_path.stat().st_size
                with self.observations_path.open("rb") as fh:
                    if st_size > max_tail_bytes:
                        fh.seek(st_size - max_tail_bytes)
                        fh.readline()  # discard partial leading line
                    raw_lines = fh.read().decode("utf-8", errors="replace").splitlines()
                valid_entries: List[Dict[str, Any]] = []
                for line in raw_lines:
                    s = line.strip()
                    if not s:
                        continue
                    total_lines += 1
                    try:
                        parsed = json.loads(s)
                        if isinstance(parsed, dict):
                            valid_entries.append(parsed)
                    except ValueError:
                        continue
                observations = valid_entries[-cap:]
        except OSError as exc:
            obs_error = str(exc)

        watch_state: Optional[Dict[str, Any]] = None
        state_exists = False
        watching = False
        state_error = ""
        try:
            if self.state_path.is_file():
                state_exists = True
                parsed_st = json.loads(self.state_path.read_text(encoding="utf-8", errors="replace"))
                if isinstance(parsed_st, dict):
                    watch_state = parsed_st
                    watching = bool(
                        parsed_st.get("watching")
                        or parsed_st.get("active")
                        or str(parsed_st.get("state") or "").lower() in ("watching", "running", "active")
                    )
        except (OSError, ValueError) as exc:
            state_error = str(exc)

        latest = observations[-1] if observations else None
        return {
            "ok": True,
            "observations": observations,
            "count": len(observations),
            "total_lines": total_lines,
            "latest": latest,
            "observations_exists": obs_exists,
            "observations_path": str(self.observations_path),
            "watch_state": watch_state,
            "state_exists": state_exists,
            "state_path": str(self.state_path),
            "watching": watching,
            **({"observations_error": obs_error} if obs_error else {}),
            **({"state_error": state_error} if state_error else {}),
        }

    def emit_omnivision_observation(
        self,
        kind: str,
        summary: str,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Append structured JSONL observation to OmniVision AND post event to awnix-contextd."""
        clean_k = _clean_kind(kind)
        clean_summary = " ".join(str(summary or "").split()).strip()
        if not clean_summary:
            return {"ok": False, "error": "summary required"}
        ts_iso = _utc_iso()
        meta_dict = dict(meta) if isinstance(meta, Mapping) else {}
        entry: Dict[str, Any] = {
            "ts": ts_iso,
            "source": "awdive",
            "kind": clean_k,
            "observation": clean_summary[:1000],
        }
        if meta_dict:
            entry["meta"] = meta_dict

        file_ok = False
        file_error = ""
        try:
            with self._file_lock:
                self.observations_path.parent.mkdir(parents=True, exist_ok=True)
                with self.observations_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            file_ok = True
        except OSError as exc:
            file_error = str(exc)

        event_type = f"awdive.{clean_k}"
        contextd_ok = False
        contextd_status = 0
        contextd_error = ""
        if self.contextd_url:
            contextd_ok, contextd_status, _body, contextd_error = self._contextd_post_event(
                {
                    "type": event_type,
                    "source": "awdive",
                    "payload": {
                        "kind": clean_k,
                        "summary": clean_summary[:500],
                        "meta": meta_dict,
                        "ts": ts_iso,
                    },
                },
            )

        with self._stats_lock:
            self._observations_emitted += 1

        return {
            "ok": bool(file_ok or contextd_ok),
            "event_type": event_type,
            "entry": entry,
            "file_ok": file_ok,
            "contextd_ok": contextd_ok,
            "contextd_status": contextd_status,
            **({"file_error": file_error} if file_error else {}),
            **({"contextd_error": contextd_error} if contextd_error else {}),
        }

    def emit_omnivision_observation_async(
        self,
        kind: str,
        summary: str,
        meta: Optional[Dict[str, Any]] = None,
    ) -> bool:
        return self._submit_async(self.emit_omnivision_observation, kind, summary, meta)

    # ------------------------------------------------------------------ Neuron Pulses

    def emit_neuron_pulse(
        self,
        pillar: str,
        neuron: str,
        intensity: float = 0.8,
        detail: str = "",
    ) -> Dict[str, Any]:
        """Emit live neuron pulse into contextd (:9447), Mission Control Six Pillars (:9446), and awdesk (:47931)."""
        clamped = max(0.0, min(1.0, float(intensity)))
        clean_pillar = str(pillar or "executive").strip().lower()
        clean_neuron = str(neuron or clean_pillar).strip().lower()
        canonical_pillar, spine_neuron = _resolve_pillar_neuron(clean_pillar, clean_neuron)
        clean_detail = " ".join(str(detail or "").split()).strip()[:220]
        ts_iso = _utc_iso()

        # 1. awnix-contextd / aitherd-user POST /event (or /context/event over UDS)
        ctx_ok, ctx_code, _ctx_body, ctx_err = self._contextd_post_event(
            {
                "type": "neuron.pulse",
                "source": "awdive",
                "payload": {
                    "pillar": clean_pillar,
                    "canonical_pillar": canonical_pillar,
                    "neuron": clean_neuron,
                    "spine_neuron": spine_neuron,
                    "intensity": round(clamped, 3),
                    "detail": clean_detail,
                    "ts": ts_iso,
                },
            },
        )

        # 2. Mission Control Six Pillars POST /api/cognitive/event
        mc_ok, mc_code, _mc_body, mc_err = self._http_json(
            "POST",
            f"{self.mission_control_url}/api/cognitive/event" if self.mission_control_url else "",
            {
                "kind": "neuron.pulse",
                "pillar": canonical_pillar,
                "neuron": spine_neuron,
                "raw_neuron": clean_neuron,
                "intensity": round(clamped, 3),
                "detail": clean_detail or f"awdive {clean_pillar}:{clean_neuron}",
                "source": "awdive",
            },
        )

        # 3. Optional awdesk (:47931) POST /events state sync (best-effort)
        desk_ok = False
        desk_code = 0
        desk_err = ""
        if self.awdesk_url:
            phase, activity = _map_awdesk_state(clean_pillar, clean_neuron, clamped)
            desk_ok, desk_code, _desk_body, desk_err = self._http_json(
                "POST",
                f"{self.awdesk_url}/events",
                {
                    "type": "state",
                    "state": {
                        "phase": phase,
                        "activity": activity,
                        "microphoneMuted": False,
                        "outputMuted": False,
                    },
                },
                timeout_s=min(self.http_timeout_s, 0.4),
            )

        pulse_rec = {
            "ts": ts_iso,
            "pillar": clean_pillar,
            "canonical_pillar": canonical_pillar,
            "neuron": clean_neuron,
            "spine_neuron": spine_neuron,
            "intensity": round(clamped, 3),
            "detail": clean_detail,
        }
        with self._stats_lock:
            self._pulses_emitted += 1
            self._last_pulse = pulse_rec

        return {
            "ok": bool(ctx_ok or mc_ok or desk_ok),
            "pulse": pulse_rec,
            "targets": {
                "contextd": {"ok": ctx_ok, "status": ctx_code, **({"error": ctx_err} if ctx_err else {})},
                "mission_control": {"ok": mc_ok, "status": mc_code, **({"error": mc_err} if mc_err else {})},
                "awdesk": {"ok": desk_ok, "status": desk_code, **({"error": desk_err} if desk_err else {})},
            },
        }

    def emit_neuron_pulse_async(
        self,
        pillar: str,
        neuron: str,
        intensity: float = 0.8,
        detail: str = "",
    ) -> bool:
        return self._submit_async(self.emit_neuron_pulse, pillar, neuron, intensity, detail)

    # ------------------------------------------------------------------ Neuron Swarm Dispatch & MicroSec Triage

    def triage_microsec(
        self,
        payload: str,
        *,
        use_edge: bool = False,
        timeout_s: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Run awzeal-microsec security/policy triage (`:8150/v1/fusion/microsec/triage`, optional edge Swarm10K, deterministic fallback)."""
        clean_payload = str(payload or "").strip()
        if not clean_payload:
            return {"ok": False, "verdict": "BLOCK", "findings": ["empty_payload"], "backend": "local_microsec"}
        t0 = time.monotonic()
        tout = min(self.http_timeout_s, 1.5) if timeout_s is None else max(0.2, float(timeout_s))

        if self.fusion_url:
            ok, code, body, _err = self._http_json(
                "POST",
                f"{self.fusion_url}/v1/fusion/microsec/triage",
                {"payload": clean_payload, "command": clean_payload},
                timeout_s=tout,
            )
            if ok and isinstance(body, dict) and str(body.get("verdict") or "").upper() in ("ALLOW", "BLOCK"):
                return {
                    "ok": True,
                    "verdict": str(body["verdict"]).upper(),
                    "findings": list(body.get("findings") or []),
                    "backend": "fusion_microsec",
                    "endpoint": f"{self.fusion_url}/v1/fusion/microsec/triage",
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                }

        if use_edge and self.swarm10k_url:
            ok_e, _code_e, body_e, _err_e = self._http_json(
                "POST",
                f"{self.swarm10k_url}/api/triage",
                {"items": [{"agent_id": "awdive-0", "prev_mem": "", "payload": clean_payload}]},
                timeout_s=tout,
            )
            if ok_e and isinstance(body_e, dict):
                results = body_e.get("results") if isinstance(body_e.get("results"), list) else []
                first = results[0] if results and isinstance(results[0], dict) else {}
                verdict = str(first.get("verdict") or body_e.get("verdict") or "ALLOW").upper()
                if verdict not in ("ALLOW", "BLOCK"):
                    verdict = "ALLOW"
                return {
                    "ok": True,
                    "verdict": verdict,
                    "findings": list(first.get("findings") or body_e.get("findings") or []),
                    "backend": "swarm10k_edge",
                    "endpoint": f"{self.swarm10k_url}/api/triage",
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                }

        findings = [name for name, rx in _MICROSEC_BLOCK_PATTERNS if rx.search(clean_payload)]
        verdict = "BLOCK" if findings else "ALLOW"
        return {
            "ok": True,
            "verdict": verdict,
            "findings": findings,
            "backend": "local_microsec_fallback",
            "latency_ms": int((time.monotonic() - t0) * 1000),
        }

    def dispatch_neuron_swarm(
        self,
        goal: str,
        context: Optional[Dict[str, Any]] = None,
        *,
        route: str = "auto",
        spirit: Optional[str] = None,
        mode: Optional[str] = None,
        session_id: Optional[str] = None,
        timeout_s: Optional[float] = None,
        triage: bool = False,
    ) -> Dict[str, Any]:
        """Dispatch a complex goal to Mission Control A2A, awsh-agent, adk-harness, Copilot Fusion, or Swarm10K/100K/MicroSec."""
        clean_goal = str(goal or "").strip()
        if not clean_goal:
            return {"ok": False, "error": "goal required"}

        t0 = time.monotonic()
        if triage:
            tr = self.triage_microsec(clean_goal)
            if str(tr.get("verdict") or "").upper() == "BLOCK":
                self.emit_neuron_pulse_async("safety", "decision_gate", 1.0, f"MicroSec blocked swarm goal: {clean_goal[:80]}")
                return {
                    "ok": False,
                    "blocked": True,
                    "verdict": "BLOCK",
                    "triage": tr,
                    "error": f"Blocked by microsec triage: {tr.get('findings')}",
                    "goal": clean_goal,
                    "route": str(route or "auto"),
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                }

        timeout = self.swarm_timeout_s if timeout_s is None else max(1.0, float(timeout_s))
        ctx_dict = dict(context) if isinstance(context, Mapping) else {}
        prompt = clean_goal
        if ctx_dict:
            ctx_parts: List[str] = []
            for k, v in ctx_dict.items():
                if v is None or v == "" or v == [] or v == {}:
                    continue
                val_s = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
                ctx_parts.append(f"{k}={val_s[:280]}")
            if ctx_parts:
                prompt = f"[awdive context: {'; '.join(ctx_parts[:8])}]\n{clean_goal}"

        # Fire a non-blocking routing pulse into Six Pillars / contextd
        self.emit_neuron_pulse_async("swarm", "mcts_router", 0.9, f"Swarm dispatch: {clean_goal[:110]}")
        if self.contextd_url:
            self._submit_async(
                self._contextd_post_event,
                {
                    "type": "awdive.swarm.dispatch",
                    "source": "awdive",
                    "payload": {"goal": clean_goal[:200], "route": str(route or "auto")},
                },
            )

        clean_route = str(route or "auto").strip().lower()
        if clean_route in ("microsec", "awzeal-microsec"):
            tr_res = self.triage_microsec(clean_goal, use_edge=False, timeout_s=min(timeout, 3.0))
            with self._stats_lock:
                self._swarm_dispatches += 1
            return {
                "ok": bool(tr_res.get("ok")),
                "backend": "awzeal_microsec",
                "goal": clean_goal,
                "verdict": tr_res.get("verdict"),
                "findings": tr_res.get("findings", []),
                "response": f"MicroSec verdict: {tr_res.get('verdict')} ({tr_res.get('backend')})",
                "triage": tr_res,
                "latency_ms": int((time.monotonic() - t0) * 1000),
            }

        order: List[str]
        if clean_route in ("a2a", "mission_control", "mc"):
            order = ["mission_control_a2a"]
        elif clean_route in ("agent", "awsh", "awsh-agent"):
            order = ["awsh_agent"]
        elif clean_route in ("harness", "adk", "adk-harness"):
            order = ["adk_harness", "awsh_agent"]
        elif clean_route in ("fusion", "copilot", "copilot-fusion"):
            order = ["copilot_fusion", "adk_harness", "awsh_agent"]
        elif clean_route in ("swarm10k", "10k"):
            order = ["swarm10k", "copilot_fusion"]
        elif clean_route in ("swarm100k", "100k"):
            order = ["swarm100k", "swarm10k", "copilot_fusion"]
        else:
            order = ["mission_control_a2a", "awsh_agent"]

        attempts: List[Dict[str, Any]] = []
        for target in order:
            if target == "mission_control_a2a" and self.mission_control_url:
                meta: Dict[str, Any] = {"source": "awdive"}
                if spirit:
                    meta["spirit"] = str(spirit).strip().lower()
                if mode:
                    meta["mode"] = str(mode).strip().lower()
                rpc_payload: Dict[str, Any] = {
                    "jsonrpc": "2.0",
                    "id": f"awdive-{uuid.uuid4().hex[:10]}",
                    "method": "message/send",
                    "params": {
                        "message": {
                            "role": "user",
                            "parts": [{"kind": "text", "text": prompt}],
                        },
                        "metadata": meta,
                    },
                }
                ok, code, body, err = self._http_json(
                    "POST",
                    f"{self.mission_control_url}/a2a",
                    rpc_payload,
                    timeout_s=timeout,
                )
                if ok and isinstance(body, dict) and not body.get("error"):
                    reply = _extract_a2a_reply(body)
                    res_meta = (
                        body.get("result", {}).get("metadata", {})
                        if isinstance(body.get("result"), dict)
                        else {}
                    )
                    if reply:
                        latency_ms = int((time.monotonic() - t0) * 1000)
                        with self._stats_lock:
                            self._swarm_dispatches += 1
                        self.emit_neuron_pulse_async(
                            "executive",
                            "aither",
                            0.85,
                            f"Swarm A2A replied ({latency_ms}ms)",
                        )
                        return {
                            "ok": True,
                            "backend": "mission_control_a2a",
                            "endpoint": f"{self.mission_control_url}/a2a",
                            "goal": clean_goal,
                            "response": reply,
                            "model": res_meta.get("model", ""),
                            "node": res_meta.get("node", ""),
                            "mode": res_meta.get("mode", ""),
                            "tag": res_meta.get("tag", ""),
                            "turns": res_meta.get("turns", []),
                            "latency_ms": latency_ms,
                        }
                    err = "empty A2A reply"
                elif isinstance(body, dict) and body.get("error"):
                    err = str(body["error"])
                attempts.append({"backend": "mission_control_a2a", "status": code, "error": err or "failed"})

            elif target == "awsh_agent" and self.agent_url:
                hdrs: Dict[str, str] = {}
                tok = self._read_daemon_token()
                if tok:
                    hdrs["X-Aither-Local-Token"] = tok
                chat_payload = {
                    "message": prompt,
                    "session_id": str(session_id or "awdive-swarm"),
                }
                ok, code, body, err = self._http_json(
                    "POST",
                    f"{self.agent_url}/chat",
                    chat_payload,
                    headers=hdrs,
                    timeout_s=timeout,
                )
                if ok and isinstance(body, dict):
                    reply = str(body.get("response") or body.get("reply") or body.get("text") or "").strip()
                    if reply:
                        latency_ms = int((time.monotonic() - t0) * 1000)
                        with self._stats_lock:
                            self._swarm_dispatches += 1
                        self.emit_neuron_pulse_async(
                            "executive",
                            "aither",
                            0.85,
                            f"Swarm agent replied ({latency_ms}ms)",
                        )
                        return {
                            "ok": True,
                            "backend": "awsh_agent",
                            "endpoint": f"{self.agent_url}/chat",
                            "goal": clean_goal,
                            "response": reply,
                            "model": str(body.get("model") or ""),
                            "tool_calls": list(body.get("tool_calls") or []),
                            "session_id": str(body.get("session_id") or chat_payload["session_id"]),
                            "latency_ms": latency_ms,
                        }
                    err = "empty agent response"
                attempts.append({"backend": "awsh_agent", "status": code, "error": err or "failed"})

            elif target == "adk_harness" and self.harness_url:
                hdrs = {}
                htok = self._read_harness_token()
                if htok:
                    hdrs["Authorization"] = f"Bearer {htok}"
                solve_payload: Dict[str, Any] = {
                    "prompt": prompt,
                    "cwd": str(ctx_dict.get("cwd") or os.getcwd()),
                    "harness": str(mode or "awdk"),
                    "timeout": max(10, int(timeout)),
                }
                ok, code, body, err = self._http_json(
                    "POST",
                    f"{self.harness_url}/solve",
                    solve_payload,
                    headers=hdrs or None,
                    timeout_s=timeout + 5.0,
                )
                if not ok and code in (404, 405, 501):
                    sp_ok, sp_code, sp_body, sp_err = self._http_json(
                        "POST",
                        f"{self.harness_url}/sessions",
                        {
                            "harness": str(mode or "awdk"),
                            "cwd": str(ctx_dict.get("cwd") or os.getcwd()),
                            "prompt": prompt,
                        },
                        headers=hdrs or None,
                        timeout_s=min(timeout, 20.0),
                    )
                    if sp_ok and isinstance(sp_body, dict):
                        sid = str(sp_body.get("session_id") or sp_body.get("id") or "").strip()
                        if sid:
                            latency_ms = int((time.monotonic() - t0) * 1000)
                            with self._stats_lock:
                                self._swarm_dispatches += 1
                            self.emit_neuron_pulse_async(
                                "executive",
                                "aither",
                                0.85,
                                f"Harness session spawned ({sid[:10]})",
                            )
                            return {
                                "ok": True,
                                "backend": "adk_harness",
                                "endpoint": f"{self.harness_url}/sessions/{sid}",
                                "goal": clean_goal,
                                "session_id": sid,
                                "response": f"Spawned adk-harness session {sid}",
                                "latency_ms": latency_ms,
                            }
                    code, err = sp_code, sp_err or err
                elif ok and isinstance(body, dict):
                    reply = str(
                        body.get("response")
                        or body.get("output")
                        or body.get("summary")
                        or body.get("text")
                        or ""
                    ).strip()
                    sid = str(body.get("session_id") or body.get("id") or "").strip()
                    if reply or sid:
                        latency_ms = int((time.monotonic() - t0) * 1000)
                        with self._stats_lock:
                            self._swarm_dispatches += 1
                        self.emit_neuron_pulse_async(
                            "executive",
                            "aither",
                            0.85,
                            f"Harness replied ({latency_ms}ms)",
                        )
                        return {
                            "ok": True,
                            "backend": "adk_harness",
                            "endpoint": f"{self.harness_url}/solve",
                            "goal": clean_goal,
                            "session_id": sid,
                            "response": reply or f"Completed harness session {sid}",
                            "latency_ms": latency_ms,
                        }
                    err = "empty harness response"
                attempts.append({"backend": "adk_harness", "status": code, "error": err or "failed"})

            elif target == "copilot_fusion" and self.fusion_url:
                fusion_payload: Dict[str, Any] = {
                    "task": prompt,
                    "preset": "sovereign",  # Always $0 sovereign local multi-tier
                    "mode": str(mode or "code_edit"),
                    "workspace_dir": str(ctx_dict.get("cwd") or os.getcwd()),
                    "budget_seconds": max(30.0, float(timeout)),
                }
                ok, code, body, err = self._http_json(
                    "POST",
                    f"{self.fusion_url}/v1/fusion/run",
                    fusion_payload,
                    headers={"X-Priority": "critical", "X-Caller-Priority": "0"},
                    timeout_s=timeout,
                )
                if ok and isinstance(body, dict):
                    reply = str(
                        body.get("summary")
                        or body.get("response")
                        or body.get("result")
                        or body.get("output")
                        or ""
                    ).strip()
                    if reply or body.get("ok"):
                        latency_ms = int((time.monotonic() - t0) * 1000)
                        with self._stats_lock:
                            self._swarm_dispatches += 1
                        self.emit_neuron_pulse_async(
                            "executive",
                            "aither",
                            0.9,
                            f"Copilot Fusion replied ({latency_ms}ms)",
                        )
                        return {
                            "ok": True,
                            "backend": "copilot_fusion",
                            "endpoint": f"{self.fusion_url}/v1/fusion/run",
                            "preset": "sovereign",
                            "goal": clean_goal,
                            "response": reply or json.dumps(body)[:400],
                            "latency_ms": latency_ms,
                        }
                    err = "empty fusion response"
                attempts.append({"backend": "copilot_fusion", "status": code, "error": err or "failed"})

            elif target == "swarm10k" and self.swarm10k_url:
                s10k_payload = {
                    "items": [{"agent_id": str(session_id or "awdive-0"), "prev_mem": "", "payload": prompt}]
                }
                ok, code, body, err = self._http_json(
                    "POST",
                    f"{self.swarm10k_url}/api/triage",
                    s10k_payload,
                    timeout_s=min(timeout, 8.0),
                )
                if ok and isinstance(body, dict):
                    latency_ms = int((time.monotonic() - t0) * 1000)
                    with self._stats_lock:
                        self._swarm_dispatches += 1
                    return {
                        "ok": True,
                        "backend": "swarm10k",
                        "endpoint": f"{self.swarm10k_url}/api/triage",
                        "goal": clean_goal,
                        "response": json.dumps(body, ensure_ascii=False)[:400],
                        "swarm": body,
                        "latency_ms": latency_ms,
                    }
                attempts.append({"backend": "swarm10k", "status": code, "error": err or "failed"})

            elif target == "swarm100k" and self.swarm100k_url:
                s100k_payload = {
                    "goal": clean_goal,
                    "prompt": prompt,
                    "items": [{"agent_id": str(session_id or "awdive-0"), "prev_mem": "", "payload": prompt}],
                }
                ok, code, body, err = self._http_json(
                    "POST",
                    f"{self.swarm100k_url}/api/swarm100k/triage",
                    s100k_payload,
                    timeout_s=min(timeout, 10.0),
                )
                if ok and isinstance(body, dict):
                    latency_ms = int((time.monotonic() - t0) * 1000)
                    with self._stats_lock:
                        self._swarm_dispatches += 1
                    return {
                        "ok": True,
                        "backend": "swarm100k",
                        "endpoint": f"{self.swarm100k_url}/api/swarm100k/triage",
                        "goal": clean_goal,
                        "response": json.dumps(body, ensure_ascii=False)[:400],
                        "swarm": body,
                        "latency_ms": latency_ms,
                    }
                attempts.append({"backend": "swarm100k", "status": code, "error": err or "failed"})

        return {
            "ok": False,
            "error": "neuron swarm backends offline or unavailable",
            "goal": clean_goal,
            "route": clean_route,
            "attempts": attempts,
            "latency_ms": int((time.monotonic() - t0) * 1000),
        }

    # ------------------------------------------------------------------ Live Probes

    def _probe_omnivision(self) -> Dict[str, Any]:
        ctx = self.read_omnivision_context(limit=3)
        cli_path = shutil.which("awnix-vision")
        online = bool(ctx.get("observations_exists") or ctx.get("state_exists") or cli_path)
        latest = ctx.get("latest") if isinstance(ctx.get("latest"), dict) else None
        return {
            "online": online,
            "cli_available": bool(cli_path),
            "observations_exists": bool(ctx.get("observations_exists")),
            "observations_count": int(ctx.get("total_lines") or 0),
            "latest_ts": latest.get("ts") if latest else None,
            "latest_source": latest.get("source") if latest else None,
            "watching": bool(ctx.get("watching")),
            "state_exists": bool(ctx.get("state_exists")),
            "observations_path": str(self.observations_path),
            "state_path": str(self.state_path),
        }

    def _probe_contextd(self) -> Dict[str, Any]:
        if not self.contextd_url:
            return {"online": False, "url": "", "error": "disabled"}

        # Prefer live aitherd-user Unix socket first when default or unix:// transport is active.
        sock_path = self._resolve_contextd_sock()
        if sock_path and Path(sock_path).exists():
            u_ok, u_code, u_health, u_err = self._unix_http_json("GET", sock_path, "/health")
            if (
                u_ok
                and isinstance(u_health, dict)
                and (u_health.get("status") == "healthy" or u_health.get("ok") is True)
            ):
                c_ok, c_code, ctx, c_err = self._unix_http_json("GET", sock_path, "/context")
                if c_ok and isinstance(ctx, dict) and ctx.get("ok") is True:
                    state = ctx.get("state") if isinstance(ctx.get("state"), dict) else {}
                    out = {
                        "online": True,
                        "url": f"unix://{sock_path}",
                        "transport": "unix",
                        "service": u_health.get("service", "aitherd-user"),
                        "retired_tcp_port": ctx.get("retired_tcp_port", 9447),
                        "uptime_s": u_health.get("uptime_s") if u_health.get("uptime_s") is not None else ctx.get("uptime_s"),
                        "subscribers": u_health.get("subscribers") if u_health.get("subscribers") is not None else ctx.get("subscribers"),
                        "active_app": ctx.get("active_app") or state.get("active_window"),
                        "workspace": ctx.get("workspace") if ctx.get("workspace") is not None else state.get("workspace"),
                        "mic_busy": bool(ctx.get("mic_busy") if "mic_busy" in ctx else state.get("mic_busy")),
                    }
                    return out
                return {
                    "online": False,
                    "url": f"unix://{sock_path}",
                    "status": c_code or u_code,
                    "error": c_err or "invalid /context response",
                }
            if self.contextd_url.startswith("unix://"):
                return {"online": False, "url": f"unix://{sock_path}", "status": u_code, "error": u_err}

        ok, code, health, err = (False, 0, None, "unix scheme")
        if not self.contextd_url.startswith("unix://"):
            ok, code, health, err = self._http_json("GET", f"{self.contextd_url}/health")

        if ok and isinstance(health, dict):
            c_ok, _c_code, ctx, _c_err = self._http_json("GET", f"{self.contextd_url}/context")
            out = {
                "online": True,
                "url": self.contextd_url,
                "transport": "http",
                "service": health.get("service", "awnix-contextd"),
                "uptime_s": health.get("uptime_s"),
                "subscribers": health.get("subscribers"),
            }
            if c_ok and isinstance(ctx, dict):
                out["active_app"] = ctx.get("active_app")
                out["workspace"] = ctx.get("workspace")
                out["mic_busy"] = bool(ctx.get("mic_busy"))
            return out

        return {"online": False, "url": self.contextd_url, "status": code, "error": err}

    def _probe_mission_control(self) -> Dict[str, Any]:
        if not self.mission_control_url:
            return {"online": False, "url": "", "error": "disabled"}
        ok, code, health, err = self._http_json("GET", f"{self.mission_control_url}/health")
        if not ok or not isinstance(health, dict):
            return {"online": False, "url": self.mission_control_url, "status": code, "error": err}
        out: Dict[str, Any] = {
            "online": True,
            "url": self.mission_control_url,
            "service": health.get("service", "awnix-mission-control"),
            "mode": health.get("mode"),
            "endpoints": {
                "cognitive_state": f"{self.mission_control_url}/api/cognitive/state",
                "cognitive_event": f"{self.mission_control_url}/api/cognitive/event",
                "swarm_state": f"{self.mission_control_url}/api/swarm/state",
                "a2a": f"{self.mission_control_url}/a2a",
            },
        }
        cog_ok, _cog_code, cog, _cog_err = self._http_json("GET", f"{self.mission_control_url}/api/cognitive/state")
        if cog_ok and isinstance(cog, dict):
            model_info = cog.get("model") if isinstance(cog.get("model"), dict) else {}
            pillars = cog.get("pillars") if isinstance(cog.get("pillars"), dict) else {}
            p1 = pillars.get("p1_intent") if isinstance(pillars.get("p1_intent"), dict) else {}
            neurons = cog.get("neurons") if isinstance(cog.get("neurons"), list) else []
            out["model"] = model_info.get("real_gguf") or model_info.get("engine")
            out["domain"] = p1.get("domain")
            out["neurons_total"] = len(neurons)
            out["neurons_hot"] = sum(1 for n in neurons if isinstance(n, dict) and n.get("hot"))
        return out

    def _probe_agent(self) -> Dict[str, Any]:
        if not self.agent_url:
            return {"online": False, "url": "", "error": "disabled"}
        tok = self._read_daemon_token()
        token_present = bool(tok)
        hdrs = {"X-Aither-Local-Token": tok} if tok else None
        probe_timeout = max(1.5, self.http_timeout_s * 2.0)
        ok, code, health, err = self._http_json(
            "GET", f"{self.agent_url}/health", headers=hdrs, timeout_s=probe_timeout
        )
        if not ok and code == 0:
            time.sleep(0.12)
            ok, code, health, err = self._http_json(
                "GET", f"{self.agent_url}/health", headers=hdrs, timeout_s=probe_timeout
            )
        if not ok and code in (401, 403):
            return {
                "online": True,
                "url": self.agent_url,
                "status": "auth_required",
                "http_status": code,
                "token_present": token_present,
            }
        if not ok or not isinstance(health, dict):
            return {
                "online": False,
                "url": self.agent_url,
                "status": code,
                "token_present": token_present,
                "error": err,
            }
        return {
            "online": True,
            "url": self.agent_url,
            "status": health.get("status", "healthy"),
            "agent": health.get("agent"),
            "version": health.get("version"),
            "llm_backend": health.get("llm_backend"),
            "token_present": token_present,
        }

    def _probe_awdesk(self) -> Dict[str, Any]:
        if not self.awdesk_url:
            return {"online": False, "url": "", "error": "disabled"}
        ok, code, health, err = self._http_json("GET", f"{self.awdesk_url}/health")
        if not ok or not isinstance(health, dict):
            return {"online": False, "url": self.awdesk_url, "status": code, "error": err}
        last_st = health.get("lastState") if isinstance(health.get("lastState"), dict) else {}
        return {
            "online": bool(health.get("ok", True)),
            "url": self.awdesk_url,
            "phase": last_st.get("phase"),
            "activity": last_st.get("activity"),
        }

    def _probe_awxr(self) -> Dict[str, Any]:
        if not self.awxr_url:
            return {"online": False, "url": "", "error": "disabled"}
        if not self._explicit_awxr_url and not os.environ.get("AWDIVE_TEST_LIVE_AWXR") and _is_test_runner_active():
            return {"online": False, "url": self.awxr_url, "skipped_in_test": True}
        ok, code, body, err = self._http_json("GET", f"{self.awxr_url}/api/xr/context", timeout_s=0.35)
        if not ok or not isinstance(body, dict):
            return {"online": False, "url": self.awxr_url, "status": code, "error": err}
        return {
            "online": True,
            "url": self.awxr_url,
            "service": "awxr",
            "context": body,
        }

    def probe_swarm_planes(self, *, include_edge: bool = False) -> Dict[str, Any]:
        """Probe adk_harness (:8362), fusion (:8150), microsec (:8240), and optional edge Swarm10K/100K planes."""
        planes: Dict[str, Dict[str, Any]] = {}
        short_t = min(self.http_timeout_s, 0.35)

        if self.harness_url:
            h_ok, h_code, h_body, h_err = self._http_json("GET", f"{self.harness_url}/health", timeout_s=short_t)
            plane: Dict[str, Any] = {"online": bool(h_ok), "url": self.harness_url, "status": h_code}
            if h_ok and isinstance(h_body, dict):
                s_ok, _, s_body, _ = self._http_json("GET", f"{self.harness_url}/swarms", timeout_s=short_t)
                c_ok, _, c_body, _ = self._http_json("GET", f"{self.harness_url}/swarms/capacity", timeout_s=short_t)
                if s_ok and isinstance(s_body, dict):
                    plane["swarms"] = s_body
                if c_ok and isinstance(c_body, dict):
                    plane["capacity"] = c_body
            elif h_err:
                plane["error"] = h_err
            planes["adk_harness"] = plane

        if self.fusion_url:
            f_ok, f_code, f_body, f_err = self._http_json("GET", f"{self.fusion_url}/health", timeout_s=short_t)
            f_plane: Dict[str, Any] = {"online": bool(f_ok), "url": self.fusion_url, "status": f_code}
            if f_ok and isinstance(f_body, dict):
                u_ok, _, u_body, _ = self._http_json("GET", f"{self.fusion_url}/v1/fusion/usage", timeout_s=short_t)
                if u_ok and isinstance(u_body, dict):
                    f_plane["usage"] = u_body
            elif f_err:
                f_plane["error"] = f_err
            planes["fusion"] = f_plane

        if self.microsec_url:
            m_ok, m_code, m_body, m_err = self._http_json("GET", f"{self.microsec_url}/health", timeout_s=short_t)
            m_plane: Dict[str, Any] = {
                "online": bool(m_ok or planes.get("fusion", {}).get("online")),
                "url": self.microsec_url,
                "status": m_code,
                "local_fallback": True,
            }
            if m_ok and isinstance(m_body, dict):
                m_plane["health"] = m_body
            elif m_err:
                m_plane["error"] = m_err
            planes["microsec"] = m_plane

        if include_edge:
            if self.swarm10k_url:
                k10_ok, k10_code, k10_body, k10_err = self._http_json("GET", f"{self.swarm10k_url}/health", timeout_s=short_t)
                planes["swarm10k"] = {
                    "online": bool(k10_ok),
                    "url": self.swarm10k_url,
                    "status": k10_code,
                    **({"health": k10_body} if isinstance(k10_body, dict) else {}),
                    **({"error": k10_err} if k10_err and not k10_ok else {}),
                }
            if self.swarm100k_url:
                k100_ok, k100_code, k100_body, k100_err = self._http_json("GET", f"{self.swarm100k_url}/health", timeout_s=short_t)
                k100_st_ok, _, k100_st, _ = (
                    self._http_json("GET", f"{self.swarm100k_url}/api/swarm100k/status", timeout_s=short_t)
                    if k100_ok
                    else (False, 0, None, "")
                )
                planes["swarm100k"] = {
                    "online": bool(k100_ok),
                    "url": self.swarm100k_url,
                    "status": k100_code,
                    **({"health": k100_body} if isinstance(k100_body, dict) else {}),
                    **({"swarm_status": k100_st} if k100_st_ok and isinstance(k100_st, dict) else {}),
                    **({"error": k100_err} if k100_err and not k100_ok else {}),
                }

        return planes

    def probe_integrations(self) -> Dict[str, Any]:
        """Run concurrent live health probes across OmniVision, contextd, Mission Control, awsh-agent, and awdesk."""
        probes = {
            "omnivision": self._probe_omnivision,
            "contextd": self._probe_contextd,
            "mission_control": self._probe_mission_control,
            "awsh_agent": self._probe_agent,
            "awdesk": self._probe_awdesk,
        }
        services: Dict[str, Dict[str, Any]] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(probes)) as pool:
            futs = {name: pool.submit(fn) for name, fn in probes.items()}
            for name, fut in futs.items():
                try:
                    services[name] = fut.result(timeout=max(3.5, self.http_timeout_s * 4.5))
                except Exception as exc:
                    services[name] = {"online": False, "error": str(exc)}

        online_count = sum(1 for svc in services.values() if bool(svc.get("online")))
        awxr_probe = self._probe_awxr()
        swarm_planes = self.probe_swarm_planes(include_edge=False)
        with self._stats_lock:
            stats = {
                "pulses_emitted": self._pulses_emitted,
                "observations_emitted": self._observations_emitted,
                "swarm_dispatches": self._swarm_dispatches,
                "last_pulse": dict(self._last_pulse) if isinstance(self._last_pulse, dict) else None,
            }
        result: Dict[str, Any] = {
            "ok": True,
            "ts": _utc_iso(),
            "any_online": online_count > 0,
            "online_count": online_count,
            "total_services": len(services),
            "services": services,
            "extended_services": {"awxr": awxr_probe},
            "swarm_planes": swarm_planes,
            "stats": stats,
        }
        with self._stats_lock:
            self._last_probe = result
            self._last_probe_ts = time.time()
        return result

    def probe_integrations_async(self) -> bool:
        return self._submit_async(self.probe_integrations)

    def status_summary(self, *, refresh_if_stale_s: float = 30.0) -> Dict[str, Any]:
        """Fast non-blocking integrations summary for `/status` (never blocks GTK/IPC)."""
        now = time.time()
        with self._stats_lock:
            cached = self._last_probe
            age = (now - self._last_probe_ts) if self._last_probe_ts > 0.0 else None
            stats = {
                "pulses_emitted": self._pulses_emitted,
                "observations_emitted": self._observations_emitted,
                "swarm_dispatches": self._swarm_dispatches,
                "last_pulse": dict(self._last_pulse) if isinstance(self._last_pulse, dict) else None,
            }

        effective_stale_s = refresh_if_stale_s
        if isinstance(cached, dict):
            oc = int(cached.get("online_count") or 0)
            ts_tot = int(cached.get("total_services") or 5)
            if oc < ts_tot and effective_stale_s > 0:
                effective_stale_s = min(effective_stale_s, 4.0)

        if effective_stale_s > 0 and (age is None or age > effective_stale_s):
            self.probe_integrations_async()

        if isinstance(cached, dict):
            svcs = cached.get("services") if isinstance(cached.get("services"), dict) else {}
            return {
                "probed": True,
                "probe_age_s": round(age, 1) if age is not None else 0.0,
                "online_count": int(cached.get("online_count") or 0),
                "total_services": int(cached.get("total_services") or 5),
                "services_online": {k: bool(v.get("online")) for k, v in svcs.items() if isinstance(v, dict)},
                "stats": stats,
            }

        return {
            "probed": False,
            "endpoints": {
                "contextd": self.contextd_url,
                "mission_control": self.mission_control_url,
                "awsh_agent": self.agent_url,
                "awdesk": self.awdesk_url,
            },
            "omnivision_log_exists": self.observations_path.is_file(),
            "stats": stats,
        }
