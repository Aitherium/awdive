"""Six Clocks monotonic session telemetry, JSONL run logger, and replay formatter for awdive.

MIT License Attribution:
    Six Clocks timing model (`SessionClock`, `ActionTiming`) adapted from ideas in
    walidboulanouar/freefall (MIT License, `src/freefall/clock.py`), implemented
    cleanly on awdive's zero-dependency Python stack.

The six per-action clocks (all reported in milliseconds):
    observation   frame captured -> planner request sent
    transport     planner request sent -> HTTP response headers received
    inference     response headers -> first token of this command's line
    dispatch      command line complete -> OS / AT-SPI event dispatched (incl. safety gate)
    app_response  event dispatched -> first changed screen frame after it
    feedback      changed screen frame -> next planner request including it

Also records `line` (first token -> newline) and `total` (frame captured -> dispatched).
"""
from __future__ import annotations

import http.client
import json
import os
import ssl
import sys
import threading
import time
import urllib.parse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

CLOCKS: tuple[str, ...] = (
    "observation",
    "transport",
    "inference",
    "dispatch",
    "app_response",
    "feedback",
)

ALL_CLOCK_KEYS: tuple[str, ...] = (
    "observation",
    "transport",
    "inference",
    "line",
    "dispatch",
    "app_response",
    "feedback",
    "total",
)


def default_runs_dir() -> Path:
    """Return `${XDG_STATE_HOME:-~/.local/state}/awnix/awdive/runs`."""
    xdg_state = str(os.environ.get("XDG_STATE_HOME") or "").strip()
    base = Path(xdg_state).expanduser() if xdg_state else (Path.home() / ".local" / "state")
    return base / "awnix" / "awdive" / "runs"


class SessionClock:
    """Monotonic seconds elapsed since session start."""

    def __init__(self) -> None:
        self.t0_mono: float = time.monotonic()
        self.t0_wall: float = time.time()

    def now(self) -> float:
        return time.monotonic() - self.t0_mono

    def from_mono(self, mono: float) -> float:
        return float(mono) - self.t0_mono

    def from_wall(self, wall_ts: float) -> float:
        return float(wall_ts) - self.t0_wall

    def wall(self, t: float) -> float:
        return self.t0_wall + float(t)


def ms(a: Optional[float], b: Optional[float]) -> Optional[float]:
    """Return rounded milliseconds between two session-clock marks, or None."""
    if a is None or b is None:
        return None
    return round((float(b) - float(a)) * 1000.0, 1)


@dataclass
class ActionTiming:
    """Session-clock marks (in seconds) for a single executed action."""

    turn: int
    index: int
    command: str
    frame_t: Optional[float] = None
    request_t: Optional[float] = None
    headers_t: Optional[float] = None
    line_start_t: Optional[float] = None
    line_done_t: Optional[float] = None
    dispatched_t: Optional[float] = None
    app_response_t: Optional[float] = None
    feedback_t: Optional[float] = None
    extra: Dict[str, Any] = field(default_factory=dict)

    def clocks(self) -> Dict[str, Optional[float]]:
        headers = self.headers_t if self.headers_t is not None else self.request_t
        total_start = self.frame_t
        if total_start is None:
            total_start = self.request_t if self.request_t is not None else self.line_done_t
        return {
            "observation": ms(self.frame_t, self.request_t),
            "transport": ms(self.request_t, self.headers_t),
            "inference": ms(headers, self.line_start_t),
            "line": ms(self.line_start_t, self.line_done_t),
            "dispatch": ms(self.line_done_t, self.dispatched_t),
            "app_response": ms(self.dispatched_t, self.app_response_t),
            "feedback": ms(self.app_response_t, self.feedback_t),
            "total": ms(total_start, self.dispatched_t),
        }

    def format(self) -> str:
        c = self.clocks()

        def _fmt(name: str, short: str) -> str:
            v = c[name]
            return f"{short}={'-' if v is None else f'{v:.1f}'}"

        return (
            " ".join(
                (
                    _fmt("observation", "obs"),
                    _fmt("transport", "net"),
                    _fmt("inference", "inf"),
                    _fmt("line", "line"),
                    _fmt("dispatch", "disp"),
                    _fmt("app_response", "app"),
                    _fmt("feedback", "fb"),
                    _fmt("total", "total"),
                )
            )
            + " ms"
        )

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["clocks"] = self.clocks()
        return d


def _atomic_append_jsonl(path: Path, record: Dict[str, Any]) -> bool:
    """Atomically append one JSONL line to `path` (POSIX O_APPEND, fail-soft)."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            view = memoryview(payload)
            written = 0
            while written < len(payload):
                n = os.write(fd, view[written:])
                if n <= 0:
                    break
                written += n
        finally:
            os.close(fd)
        return True
    except Exception:
        return False


def _make_run_filename(now_wall: Optional[float] = None, suffix: str = "") -> str:
    ts = time.time() if now_wall is None else float(now_wall)
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    ms_part = int(round((ts - int(ts)) * 1000.0)) % 1000
    stamp = dt.strftime("%Y%m%dT%H%M%SZ")
    tail = f"-{suffix}" if suffix else ""
    return f"run-{stamp}-{ms_part:03d}{tail}.jsonl"


class TelemetryLogger:
    """Per-run Six Clocks JSONL telemetry recorder with atomic append and fail-soft I/O."""

    def __init__(
        self,
        runs_dir: Optional[Union[Path, str]] = None,
        *,
        goal: str = "",
        mode: str = "drive",
        max_memory_records: int = 500,
    ) -> None:
        self.runs_dir: Path = Path(runs_dir).expanduser() if runs_dir is not None else default_runs_dir()
        self._max_memory_records = max(10, int(max_memory_records))
        self._lock = threading.RLock()
        self.clock = SessionClock()
        self.goal: str = str(goal or "")
        self.mode: str = str(mode or "drive")
        self.path: Path = self.runs_dir / _make_run_filename(self.clock.t0_wall)
        self._records: List[Dict[str, Any]] = []
        self._seq: int = 0

    def start_run(
        self,
        *,
        goal: str = "",
        mode: str = "drive",
        run_id: Optional[int] = None,
    ) -> Path:
        """Reset monotonic session clock and start a fresh JSONL run file."""
        with self._lock:
            self.clock = SessionClock()
            self.goal = str(goal or "")
            self.mode = str(mode or "drive")
            suffix = f"r{run_id}" if run_id is not None else ""
            self.path = self.runs_dir / _make_run_filename(self.clock.t0_wall, suffix=suffix)
            self._records = []
            self._seq = 0
            return self.path

    def log_action(
        self,
        timing: Union[ActionTiming, Dict[str, Any]],
        *,
        mode: Optional[str] = None,
        goal: Optional[str] = None,
        summary: str = "",
        status: str = "ok",
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Record one executed action's Six Clocks to memory and JSONL (fail-soft)."""
        with self._lock:
            self._seq += 1
            seq = self._seq
            wall_ts = time.time()
            iso_ts = datetime.fromtimestamp(wall_ts, tz=timezone.utc).isoformat(timespec="milliseconds")

            if isinstance(timing, ActionTiming):
                base = timing.to_dict()
            elif isinstance(timing, dict):
                base = dict(timing)
                if "clocks" not in base or not isinstance(base.get("clocks"), dict):
                    base["clocks"] = {k: base.get(k) for k in ALL_CLOCK_KEYS}
            else:
                base = {
                    "turn": 0,
                    "index": seq - 1,
                    "command": str(timing),
                    "clocks": {k: None for k in ALL_CLOCK_KEYS},
                    "extra": {},
                }

            merged_extra = dict(base.get("extra") or {})
            if isinstance(extra, dict) and extra:
                merged_extra.update(extra)

            record: Dict[str, Any] = {
                "event": "action",
                "seq": seq,
                "ts": round(wall_ts, 4),
                "iso_ts": iso_ts,
                "mode": str(mode if mode is not None else self.mode),
                "goal": str(goal if goal is not None else self.goal),
                "turn": int(base.get("turn", 0) or 0),
                "index": int(base.get("index", seq - 1) or 0),
                "command": str(base.get("command") or ""),
                "summary": str(summary or ""),
                "status": str(status or "ok"),
                "clocks": dict(base.get("clocks") or {}),
                "extra": merged_extra,
            }
            for k in (
                "frame_t",
                "request_t",
                "headers_t",
                "line_start_t",
                "line_done_t",
                "dispatched_t",
                "app_response_t",
                "feedback_t",
            ):
                if k in base and base[k] is not None:
                    record[k] = round(float(base[k]), 6)

            self._records.append(record)
            if len(self._records) > self._max_memory_records:
                self._records = self._records[-self._max_memory_records :]
            target_path = self.path

        _atomic_append_jsonl(target_path, record)
        return record

    def get_records(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._records]

    def summary(self) -> Dict[str, Any]:
        with self._lock:
            recs = [dict(r) for r in self._records]
            path_str = str(self.path)
            mode = self.mode
            goal = self.goal
        return {
            "path": path_str,
            "mode": mode,
            "goal": goal,
            "count": len(recs),
            "records": recs,
            "table": format_replay_table(recs),
        }


def load_run_file(path: Union[Path, str]) -> List[Dict[str, Any]]:
    """Read structured JSONL records from a single run file (fail-soft on bad lines)."""
    p = Path(path).expanduser()
    if not p.is_file():
        return []
    out: List[Dict[str, Any]] = []
    try:
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        out.append(obj)
                except Exception:
                    continue
    except Exception:
        return []
    return out


def latest_run_path(runs_dir: Optional[Union[Path, str]] = None) -> Optional[Path]:
    """Return the path of the most recent run JSONL file in `runs_dir`, or None."""
    d = Path(runs_dir).expanduser() if runs_dir is not None else default_runs_dir()
    if not d.is_dir():
        return None
    try:
        files = sorted(
            (p for p in d.glob("*.jsonl") if p.is_file()),
            key=lambda p: (p.stat().st_mtime_ns, p.name),
            reverse=True,
        )
    except Exception:
        return None
    if not files:
        return None
    # Prefer newest non-empty file if present
    for p in files:
        try:
            if p.stat().st_size > 0:
                return p
        except OSError:
            continue
    return files[0]


def load_latest_run(runs_dir: Optional[Union[Path, str]] = None) -> List[Dict[str, Any]]:
    """Load records from the newest JSONL telemetry run in `runs_dir`."""
    latest = latest_run_path(runs_dir)
    if latest is None:
        return []
    return load_run_file(latest)


def _fmt_ms_cell(val: Any) -> str:
    if val is None or isinstance(val, bool):
        return "-"
    try:
        return f"{float(val):.1f}"
    except (TypeError, ValueError):
        return "-"


def format_replay_table(records: Sequence[Dict[str, Any]]) -> str:
    """Format Six Clocks telemetry records into a clean Markdown/CLI timing table."""
    action_recs = [
        r for r in (records or ()) if isinstance(r, dict) and r.get("event", "action") == "action"
    ]
    if not action_recs:
        return "No telemetry actions recorded."

    header = "| # | Turn | Command | obs | net | inf | line | disp | app | fb | total | Status |"
    sep = "|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---|"
    lines: List[str] = [header, sep]

    totals_ms: List[float] = []
    inf_ms: List[float] = []
    disp_ms: List[float] = []

    for idx, rec in enumerate(action_recs, start=1):
        clocks = rec.get("clocks") if isinstance(rec.get("clocks"), dict) else {}
        turn = rec.get("turn", 0)
        cmd = str(rec.get("command") or rec.get("summary") or "-").replace("|", "\\|").replace("\n", " ")
        if len(cmd) > 44:
            cmd = cmd[:41] + "..."
        status = str(rec.get("status") or "ok").replace("|", "\\|")[:16]

        obs_v = clocks.get("observation")
        net_v = clocks.get("transport")
        inf_v = clocks.get("inference")
        line_v = clocks.get("line")
        disp_v = clocks.get("dispatch")
        app_v = clocks.get("app_response")
        fb_v = clocks.get("feedback")
        tot_v = clocks.get("total")

        for val, bucket in ((tot_v, totals_ms), (inf_v, inf_ms), (disp_v, disp_ms)):
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                bucket.append(float(val))

        lines.append(
            f"| {idx} | {turn} | {cmd} | "
            f"{_fmt_ms_cell(obs_v)} | {_fmt_ms_cell(net_v)} | {_fmt_ms_cell(inf_v)} | "
            f"{_fmt_ms_cell(line_v)} | {_fmt_ms_cell(disp_v)} | {_fmt_ms_cell(app_v)} | "
            f"{_fmt_ms_cell(fb_v)} | {_fmt_ms_cell(tot_v)} | {status} |"
        )

    summary_bits = [f"Actions: {len(action_recs)}"]
    if inf_ms:
        summary_bits.append(f"avg inf={sum(inf_ms) / len(inf_ms):.1f} ms")
    if disp_ms:
        summary_bits.append(f"avg disp={sum(disp_ms) / len(disp_ms):.1f} ms")
    if totals_ms:
        summary_bits.append(f"avg total={sum(totals_ms) / len(totals_ms):.1f} ms")
        summary_bits.append(f"sum total={sum(totals_ms):.1f} ms")
    lines.append("")
    lines.append("Summary (ms): " + " | ".join(summary_bits))
    return "\n".join(lines)


def _is_loopback_endpoint(endpoint: str) -> bool:
    u = str(endpoint or "").strip().lower()
    if not u:
        return True
    if u.startswith("unix://"):
        return True
    try:
        host = (urllib.parse.urlparse(u).hostname or "").strip().lower()
    except Exception:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


def _is_test_runner_unmocked() -> bool:
    if os.environ.get("AWDIVE_TEST_LIVE_QUOTAS"):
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


class UsageQuotaTracker:
    """Thread-safe per-(model, os_tier, lane_kind) token, request, error, and cost telemetry."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._buckets: Dict[tuple[str, str, str], Dict[str, Any]] = {}
        self._started_at = time.time()

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._started_at = time.time()

    def record(
        self,
        model: str,
        endpoint: str = "",
        os_tier: str = "aitheros",
        *,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        ok: bool = True,
        latency_ms: float = 0.0,
        estimated_usd: Optional[float] = None,
    ) -> Dict[str, Any]:
        mod_clean = str(model or "unknown").strip() or "unknown"
        tier_clean = str(os_tier or "aitheros").strip().lower() or "aitheros"
        is_local = _is_loopback_endpoint(endpoint)
        lane_kind = "local" if is_local else "cloud"

        p_tok = max(0, int(prompt_tokens or 0))
        c_tok = max(0, int(completion_tokens or 0))
        t_tok = max(0, int(total_tokens or (p_tok + c_tok)))
        lat = max(0.0, float(latency_ms or 0.0))

        if estimated_usd is not None:
            cost = max(0.0, float(estimated_usd))
        elif is_local:
            cost = 0.0
        else:
            # Conservative nominal estimate for cloud requests when provider omits cost
            cost = round((p_tok * 0.0000005) + (c_tok * 0.0000015), 6)

        key = (mod_clean, tier_clean, lane_kind)
        with self._lock:
            b = self._buckets.get(key)
            if b is None:
                b = {
                    "key": f"{mod_clean}|{tier_clean}|{lane_kind}",
                    "model": mod_clean,
                    "os_tier": tier_clean,
                    "lane_kind": lane_kind,
                    "is_local": is_local,
                    "requests": 0,
                    "errors": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "estimated_usd": 0.0,
                    "_latency_sum_ms": 0.0,
                    "avg_latency_ms": 0.0,
                }
                self._buckets[key] = b
            b["requests"] += 1
            if not ok:
                b["errors"] += 1
            b["prompt_tokens"] += p_tok
            b["completion_tokens"] += c_tok
            b["total_tokens"] += t_tok
            b["estimated_usd"] = round(float(b["estimated_usd"]) + cost, 6)
            b["_latency_sum_ms"] += lat
            b["avg_latency_ms"] = round(b["_latency_sum_ms"] / b["requests"], 1)
            return {k: v for k, v in b.items() if not k.startswith("_")}

    def summary(self) -> Dict[str, Any]:
        with self._lock:
            rows = [
                {k: v for k, v in b.items() if not k.startswith("_")}
                for b in self._buckets.values()
            ]
            total_req = sum(r["requests"] for r in rows)
            total_err = sum(r["errors"] for r in rows)
            total_p = sum(r["prompt_tokens"] for r in rows)
            total_c = sum(r["completion_tokens"] for r in rows)
            total_t = sum(r["total_tokens"] for r in rows)
            local_req = sum(r["requests"] for r in rows if r["is_local"])
            cloud_req = sum(r["requests"] for r in rows if not r["is_local"])
            usd = round(sum(float(r["estimated_usd"]) for r in rows), 6)
            by_key = {r["key"]: r for r in rows}
            return {
                "ok": True,
                "started_at": round(self._started_at, 3),
                "total_requests": total_req,
                "total_errors": total_err,
                "total_prompt_tokens": total_p,
                "total_completion_tokens": total_c,
                "total_tokens": total_t,
                "local_requests": local_req,
                "cloud_requests": cloud_req,
                "estimated_usd": usd,
                "sovereign_pct": round((local_req / total_req) * 100.0, 1) if total_req else 100.0,
                "by_key": by_key,
            }


def _http_get_json_failsoft(url: str, timeout_s: float = 0.35) -> tuple[bool, int, Any, str]:
    parsed = urllib.parse.urlparse(str(url or ""))
    host = parsed.hostname
    if not host:
        return (False, 0, None, "invalid URL")
    is_https = parsed.scheme.lower() == "https"
    port = parsed.port or (443 if is_https else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    ctx = None
    if is_https:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    conn: Optional[http.client.HTTPConnection] = None
    try:
        if is_https:
            conn = http.client.HTTPSConnection(host, port, timeout=float(timeout_s), context=ctx)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=float(timeout_s))
        conn.request("GET", path, headers={"Accept": "application/json"})
        resp = conn.getresponse()
        code = int(getattr(resp, "status", 200) or 200)
        raw = resp.read(131072).decode("utf-8", errors="replace") or "{}"
        if not (200 <= code < 300):
            return (False, code, None, f"HTTP {code}")
        return (True, code, json.loads(raw), "")
    except Exception as exc:
        return (False, 0, None, str(exc))
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def probe_quotas(
    *,
    quota_url: Optional[str] = None,
    fusion_url: Optional[str] = None,
    tenant_id: str = "default",
    timeout_s: float = 0.35,
    allow_in_tests: bool = False,
) -> Dict[str, Any]:
    """Fail-soft probe of AitherQuota (:8139), Fusion usage (:8150/v1/fusion/usage), and cloud spend."""
    q_base = str(quota_url or os.environ.get("AITHER_QUOTA_URL") or "http://127.0.0.1:8139").strip().rstrip("/")
    f_base = str(fusion_url or os.environ.get("AITHER_FUSION_URL") or "http://127.0.0.1:8150").strip().rstrip("/")
    tenant = str(tenant_id or "default").strip() or "default"

    if not allow_in_tests and _is_test_runner_unmocked():
        return {
            "ok": True,
            "tenant_id": tenant,
            "aither_quota": {"online": False, "url": q_base, "skipped_in_test": True},
            "fusion_usage": {"online": False, "url": f_base, "skipped_in_test": True},
            "cloud_spend": {"online": False, "url": f_base, "skipped_in_test": True},
        }

    q_ok, q_code, q_body, q_err = _http_get_json_failsoft(
        f"{q_base}/quota/usage/{urllib.parse.quote(tenant)}", timeout_s=timeout_s
    )
    f_ok, f_code, f_body, f_err = _http_get_json_failsoft(
        f"{f_base}/v1/fusion/usage", timeout_s=timeout_s
    )
    c_ok, c_code, c_body, c_err = _http_get_json_failsoft(
        f"{f_base}/cloud/spend?hours=24", timeout_s=timeout_s
    )

    return {
        "ok": True,
        "tenant_id": tenant,
        "aither_quota": {
            "online": bool(q_ok and isinstance(q_body, dict)),
            "url": q_base,
            "status": q_code,
            "data": q_body if isinstance(q_body, dict) else None,
            **({"error": q_err} if q_err and not q_ok else {}),
        },
        "fusion_usage": {
            "online": bool(f_ok and isinstance(f_body, dict)),
            "url": f_base,
            "status": f_code,
            "data": f_body if isinstance(f_body, dict) else None,
            **({"error": f_err} if f_err and not f_ok else {}),
        },
        "cloud_spend": {
            "online": bool(c_ok and isinstance(c_body, dict)),
            "url": f_base,
            "status": c_code,
            "data": c_body if isinstance(c_body, dict) else None,
            **({"error": c_err} if c_err and not c_ok else {}),
        },
    }
