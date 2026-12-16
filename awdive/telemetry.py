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

import json
import os
import threading
import time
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
