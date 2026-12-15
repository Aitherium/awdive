"""Off-screen isolated Wayland sandbox sessions for awdive v1.2 (Sandbox Dive).

Allows long GUI workflows (`awdive run --sandbox "<goal>"`) to execute in an
isolated headless Wayland output or nested headless compositor without touching
the user's live mouse/keyboard or primary display.

Supported backends (auto-detected in priority order):
  1. ``hyprland-headless`` — Hyprland headless output via
     ``hyprctl output create headless <name>`` (removed via ``hyprctl output remove``)
  2. ``nested-cage`` — Nested single-app kiosk compositor with ``WLR_BACKENDS=headless``
  3. ``nested-weston`` — Nested ``weston --backend=headless-backend.so``
  4. ``nested-sway`` — Nested ``sway`` compositor with ``WLR_BACKENDS=headless``
  5. ``awrun`` — Isolated ``awrun`` execution lane when installed on ``PATH``

Probing (`probe_backends()` / `dry_run=True`) is strictly read-only and never
mutates live displays or spawns compositor processes.
"""
from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
import weakref
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .wayland_input import hypr_env

DEFAULT_OUTPUT_PREFIX = "awdive-sandbox"
DEFAULT_RESOLUTION = "1280x800"
_RESOLUTION_RE = re.compile(r"^(\d{3,4})x(\d{3,4})$")
_OUTPUT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,47}$")

_BACKEND_PRIORITY: Tuple[str, ...] = (
    "hyprland-headless",
    "nested-cage",
    "nested-weston",
    "nested-sway",
    "awrun",
)

_ACTIVE_SESSIONS: "weakref.WeakSet[SandboxSession]" = weakref.WeakSet()
_ATEXIT_REGISTERED = False
_ATEXIT_LOCK = threading.Lock()


def _register_atexit_cleanup() -> None:
    global _ATEXIT_REGISTERED
    with _ATEXIT_LOCK:
        if _ATEXIT_REGISTERED:
            return
        _ATEXIT_REGISTERED = True

        def _cleanup_all_at_exit() -> None:
            for sess in list(_ACTIVE_SESSIONS):
                try:
                    if sess.active or sess._needs_cleanup():
                        sess.cleanup()
                except Exception:
                    pass

        atexit.register(_cleanup_all_at_exit)


def _runtime_dir() -> Path:
    return Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")


def _parse_resolution(resolution: str) -> Tuple[int, int]:
    m = _RESOLUTION_RE.match(str(resolution or "").strip())
    if not m:
        return (1280, 800)
    w = max(640, min(3840, int(m.group(1))))
    h = max(480, min(2160, int(m.group(2))))
    return (w, h)


def _sanitize_output_name(name: Optional[str]) -> str:
    raw = str(name or "").strip()
    if raw and _OUTPUT_NAME_RE.match(raw):
        return raw
    return DEFAULT_OUTPUT_PREFIX


def _run_subprocess(
    cmd: Sequence[str],
    *,
    env: Optional[Dict[str, str]] = None,
    timeout: float = 3.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        check=False,
    )


def _list_hypr_monitor_names(
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = _run_subprocess,
    env: Optional[Dict[str, str]] = None,
) -> Tuple[bool, List[str]]:
    """Read-only probe of live Hyprland monitors via ``hyprctl monitors -j``."""
    try:
        res = runner(["hyprctl", "monitors", "-j"], env=env or hypr_env(), timeout=1.5)
        if res.returncode != 0 or not res.stdout.strip():
            return (False, [])
        data = json.loads(res.stdout)
        if not isinstance(data, list):
            return (False, [])
        names = [str(m.get("name")) for m in data if isinstance(m, dict) and m.get("name")]
        return (True, names)
    except Exception:
        return (False, [])


def probe_backends(
    *,
    preferred: Optional[str] = None,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    runner: Callable[..., subprocess.CompletedProcess[str]] = _run_subprocess,
    env: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Safely detect available headless Wayland sandbox backends without mutating live displays."""
    probe_env = dict(env) if env is not None else hypr_env()
    backends: List[Dict[str, Any]] = []

    # 1. Hyprland headless output
    hyprctl_bin = which_fn("hyprctl")
    hypr_ok = False
    hypr_monitors: List[str] = []
    hypr_reason = "hyprctl not found"
    if hyprctl_bin:
        hypr_ok, hypr_monitors = _list_hypr_monitor_names(runner=runner, env=probe_env)
        hypr_reason = (
            f"live Hyprland IPC ready ({len(hypr_monitors)} monitor(s))"
            if hypr_ok
            else "hyprctl present but no active Hyprland IPC session"
        )
    backends.append(
        {
            "name": "hyprland-headless",
            "available": hypr_ok,
            "kind": "headless-output",
            "binary": hyprctl_bin or "",
            "priority": 10,
            "supports_isolated_input": False,
            "supports_headless_output": True,
            "reason": hypr_reason,
        }
    )

    # 2. Nested cage (WLR_BACKENDS=headless)
    cage_bin = which_fn("cage")
    backends.append(
        {
            "name": "nested-cage",
            "available": bool(cage_bin),
            "kind": "nested-compositor",
            "binary": cage_bin or "",
            "priority": 20,
            "supports_isolated_input": True,
            "supports_headless_output": True,
            "reason": "cage wlroots kiosk compositor available (WLR_BACKENDS=headless)"
            if cage_bin
            else "cage not installed",
        }
    )

    # 3. Nested weston (--backend=headless-backend.so)
    weston_bin = which_fn("weston")
    backends.append(
        {
            "name": "nested-weston",
            "available": bool(weston_bin),
            "kind": "nested-compositor",
            "binary": weston_bin or "",
            "priority": 30,
            "supports_isolated_input": True,
            "supports_headless_output": True,
            "reason": "weston headless backend available"
            if weston_bin
            else "weston not installed",
        }
    )

    # 4. Nested sway (WLR_BACKENDS=headless)
    sway_bin = which_fn("sway")
    backends.append(
        {
            "name": "nested-sway",
            "available": bool(sway_bin),
            "kind": "nested-compositor",
            "binary": sway_bin or "",
            "priority": 40,
            "supports_isolated_input": True,
            "supports_headless_output": True,
            "reason": "sway wlroots compositor available (WLR_BACKENDS=headless)"
            if sway_bin
            else "sway not installed",
        }
    )

    # 5. awrun isolated execution lane
    awrun_bin = which_fn("awrun")
    backends.append(
        {
            "name": "awrun",
            "available": bool(awrun_bin),
            "kind": "container-lane",
            "binary": awrun_bin or "",
            "priority": 50,
            "supports_isolated_input": True,
            "supports_headless_output": True,
            "reason": "awrun isolated runner lane available"
            if awrun_bin
            else "awrun not installed",
        }
    )

    available = [b["name"] for b in backends if b["available"]]
    pref = str(preferred or os.environ.get("AWDIVE_SANDBOX_BACKEND") or "").strip().lower()
    recommended: Optional[str] = None
    if pref and pref in available:
        recommended = pref
    elif available:
        recommended = available[0]

    return {
        "ok": True,
        "dry_run": True,
        "mutated_displays": False,
        "backends": backends,
        "available": available,
        "recommended": recommended,
        "preferred": pref or None,
    }


@dataclass(eq=False)
class SandboxSession:
    """Represents one isolated off-screen Wayland sandbox session."""

    backend: str = ""
    goal: str = ""
    resolution: str = DEFAULT_RESOLUTION
    output_name: str = DEFAULT_OUTPUT_PREFIX
    dry_run: bool = False
    session_id: str = field(default_factory=lambda: f"awdive-sb-{uuid.uuid4().hex[:8]}")

    active: bool = False
    started_at: float = 0.0
    stopped_at: float = 0.0
    wayland_display: str = ""
    pid: Optional[int] = None
    workspace_dir: Optional[str] = None
    env_overrides: Dict[str, str] = field(default_factory=dict)
    last_error: str = ""

    _created_output: Optional[str] = field(default=None, repr=False)
    _proc: Optional[subprocess.Popen[Any]] = field(default=None, repr=False)
    _cleaned_up: bool = field(default=False, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _runner: Callable[..., subprocess.CompletedProcess[str]] = field(
        default=_run_subprocess, repr=False
    )
    _popen: Callable[..., subprocess.Popen[Any]] = field(
        default=subprocess.Popen, repr=False
    )
    _which: Callable[[str], Optional[str]] = field(default=shutil.which, repr=False)

    def _needs_cleanup(self) -> bool:
        return bool(
            self._created_output
            or (self._proc is not None)
            or (self.workspace_dir and Path(self.workspace_dir).exists())
        )

    def __enter__(self) -> "SandboxSession":
        res = self.start(dry_run=self.dry_run)
        if not res.get("ok"):
            raise RuntimeError(str(res.get("error") or "failed to start sandbox session"))
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.cleanup()

    def _wait_for_new_wayland_socket(
        self,
        rt_dir: Path,
        before: set[str],
        proc: subprocess.Popen[Any],
        timeout_s: float = 3.0,
    ) -> Optional[str]:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return None
            try:
                current = {p.name for p in rt_dir.glob("wayland-*") if not p.name.endswith(".lock")}
            except OSError:
                current = set()
            diff = sorted(current - before)
            if diff:
                return diff[0]
            time.sleep(0.05)
        return None

    def start(self, *, dry_run: Optional[bool] = None) -> Dict[str, Any]:
        """Start the off-screen sandbox session (or simulate when dry_run=True)."""
        with self._lock:
            if self.active:
                return {"ok": True, "already_active": True, **self.status()}

            if dry_run is not None:
                self.dry_run = bool(dry_run)
            self._cleaned_up = False
            self.last_error = ""
            self.output_name = _sanitize_output_name(self.output_name)
            w, h = _parse_resolution(self.resolution)
            self.resolution = f"{w}x{h}"

            probe = probe_backends(
                preferred=self.backend or None,
                which_fn=self._which,
                runner=self._runner,
            )
            chosen = self.backend.strip().lower() if self.backend else ""
            if chosen and chosen not in _BACKEND_PRIORITY:
                self.last_error = f"unsupported sandbox backend: {chosen}"
                return {"ok": False, "error": self.last_error}
            if not chosen:
                chosen = str(probe.get("recommended") or "")
            if not chosen:
                self.last_error = "no headless Wayland backend available on host"
                return {
                    "ok": False,
                    "error": self.last_error,
                    "probe": probe,
                }
            if chosen not in probe.get("available", []):
                self.last_error = f"requested backend '{chosen}' is not available on host"
                return {"ok": False, "error": self.last_error, "probe": probe}

            self.backend = chosen
            self.started_at = time.time()
            self.stopped_at = 0.0

            if self.dry_run:
                self.active = True
                self.wayland_display = (
                    f"{self.session_id}.wayland"
                    if chosen.startswith("nested-")
                    else str(hypr_env().get("WAYLAND_DISPLAY") or "")
                )
                self.env_overrides = {
                    "AWDIVE_SANDBOX_ID": self.session_id,
                    "AWDIVE_SANDBOX_BACKEND": chosen,
                    "AWDIVE_SANDBOX_DRY_RUN": "1",
                    "AWDIVE_SANDBOX_OUTPUT": self.output_name,
                    "AWDIVE_SANDBOX_RESOLUTION": self.resolution,
                }
                if self.wayland_display:
                    self.env_overrides["WAYLAND_DISPLAY"] = self.wayland_display
                return {"ok": True, "started": True, **self.status()}

            _register_atexit_cleanup()
            _ACTIVE_SESSIONS.add(self)

            try:
                if chosen == "hyprland-headless":
                    self._start_hyprland_headless(w, h)
                elif chosen == "nested-weston":
                    self._start_nested_weston(w, h)
                elif chosen == "nested-sway":
                    self._start_nested_sway(w, h)
                elif chosen == "nested-cage":
                    self._start_nested_cage(w, h)
                elif chosen == "awrun":
                    self._start_awrun_lane(w, h)
                else:
                    raise RuntimeError(f"unsupported backend: {chosen}")
            except Exception as exc:
                self.last_error = str(exc)
                self.cleanup()
                return {"ok": False, "error": self.last_error, **self.status()}

            self.active = True
            return {"ok": True, "started": True, **self.status()}

    def _start_hyprland_headless(self, width: int, height: int) -> None:
        env = hypr_env()
        ok_before, before_names = _list_hypr_monitor_names(runner=self._runner, env=env)
        if not ok_before:
            raise RuntimeError("Hyprland IPC unavailable for headless output creation")

        res = self._runner(
            ["hyprctl", "output", "create", "headless", self.output_name],
            env=env,
            timeout=3.0,
        )
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            raise RuntimeError(f"hyprctl output create headless failed: {detail or res.returncode}")

        # Discover exact monitor name assigned by Hyprland (explicit name or HEADLESS-N)
        actual_name = self.output_name
        ok_after, after_names = _list_hypr_monitor_names(runner=self._runner, env=env)
        if ok_after:
            if self.output_name in after_names:
                actual_name = self.output_name
            else:
                added = [n for n in after_names if n not in before_names]
                if added:
                    actual_name = added[-1]
        self._created_output = actual_name
        self.output_name = actual_name

        # Best-effort resolution setup; keep non-fatal if compositor applies default mode
        try:
            self._runner(
                ["hyprctl", "keyword", "monitor", f"{actual_name},{width}x{height}@60,auto,1"],
                env=env,
                timeout=2.0,
            )
        except Exception:
            pass

        self.wayland_display = str(env.get("WAYLAND_DISPLAY") or "")
        self.env_overrides = {
            "AWDIVE_SANDBOX_ID": self.session_id,
            "AWDIVE_SANDBOX_BACKEND": "hyprland-headless",
            "AWDIVE_SANDBOX_OUTPUT": actual_name,
            "AWDIVE_SANDBOX_RESOLUTION": f"{width}x{height}",
        }
        if self.wayland_display:
            self.env_overrides["WAYLAND_DISPLAY"] = self.wayland_display

    def _start_nested_weston(self, width: int, height: int) -> None:
        weston_bin = self._which("weston")
        if not weston_bin:
            raise RuntimeError("weston binary not found")
        ws_dir = tempfile.mkdtemp(prefix=f"{self.session_id}-")
        self.workspace_dir = ws_dir
        sock_name = f"{self.session_id}-wl"
        env = dict(os.environ)
        env["XDG_RUNTIME_DIR"] = ws_dir
        cmd = [
            weston_bin,
            "--backend=headless-backend.so",
            f"--width={width}",
            f"--height={height}",
            f"--socket={sock_name}",
            "--no-config",
        ]
        proc = self._popen(
            cmd,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self._proc = proc
        self.pid = proc.pid

        sock_path = Path(ws_dir) / sock_name
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"weston exited prematurely with rc={proc.returncode}")
            if sock_path.exists():
                break
            time.sleep(0.05)

        self.wayland_display = sock_name
        self.env_overrides = {
            "XDG_RUNTIME_DIR": ws_dir,
            "WAYLAND_DISPLAY": sock_name,
            "AWDIVE_SANDBOX_ID": self.session_id,
            "AWDIVE_SANDBOX_BACKEND": "nested-weston",
            "AWDIVE_SANDBOX_RESOLUTION": f"{width}x{height}",
        }

    def _start_nested_sway(self, width: int, height: int) -> None:
        sway_bin = self._which("sway")
        if not sway_bin:
            raise RuntimeError("sway binary not found")
        ws_dir = tempfile.mkdtemp(prefix=f"{self.session_id}-")
        self.workspace_dir = ws_dir
        cfg_path = Path(ws_dir) / "sway.conf"
        cfg_path.write_text(
            f"output HEADLESS-1 resolution {width}x{height}\n"
            "default_border none\n",
            encoding="utf-8",
        )
        rt_dir = Path(ws_dir)
        before: set[str] = set()
        env = dict(os.environ)
        env.update(
            {
                "XDG_RUNTIME_DIR": ws_dir,
                "WLR_BACKENDS": "headless",
                "WLR_LIBINPUT_NO_DEVICES": "1",
                "WLR_HEADLESS_OUTPUTS": "1",
                "SWAYSOCK": str(Path(ws_dir) / "sway.sock"),
            }
        )
        env.pop("WAYLAND_DISPLAY", None)
        env.pop("DISPLAY", None)
        proc = self._popen(
            [sway_bin, "--unsupported-gpu", "-c", str(cfg_path)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self._proc = proc
        self.pid = proc.pid
        sock = self._wait_for_new_wayland_socket(rt_dir, before, proc, timeout_s=3.5)
        if not sock:
            raise RuntimeError("nested sway failed to expose headless Wayland socket")
        self.wayland_display = sock
        self.env_overrides = {
            "XDG_RUNTIME_DIR": ws_dir,
            "WAYLAND_DISPLAY": sock,
            "SWAYSOCK": env["SWAYSOCK"],
            "WLR_BACKENDS": "headless",
            "AWDIVE_SANDBOX_ID": self.session_id,
            "AWDIVE_SANDBOX_BACKEND": "nested-sway",
            "AWDIVE_SANDBOX_RESOLUTION": f"{width}x{height}",
        }

    def _start_nested_cage(self, width: int, height: int) -> None:
        cage_bin = self._which("cage")
        if not cage_bin:
            raise RuntimeError("cage binary not found")
        ws_dir = tempfile.mkdtemp(prefix=f"{self.session_id}-")
        self.workspace_dir = ws_dir
        rt_dir = Path(ws_dir)
        before: set[str] = set()
        env = dict(os.environ)
        env.update(
            {
                "XDG_RUNTIME_DIR": ws_dir,
                "WLR_BACKENDS": "headless",
                "WLR_LIBINPUT_NO_DEVICES": "1",
                "WLR_HEADLESS_OUTPUTS": "1",
            }
        )
        env.pop("WAYLAND_DISPLAY", None)
        env.pop("DISPLAY", None)
        # Keep cage alive with a lightweight standby child until tasks attach
        proc = self._popen(
            [cage_bin, "--", "sh", "-c", "while true; do sleep 60; done"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self._proc = proc
        self.pid = proc.pid
        sock = self._wait_for_new_wayland_socket(rt_dir, before, proc, timeout_s=3.0)
        if not sock:
            raise RuntimeError("nested cage failed to expose headless Wayland socket")
        self.wayland_display = sock
        self.env_overrides = {
            "XDG_RUNTIME_DIR": ws_dir,
            "WAYLAND_DISPLAY": sock,
            "WLR_BACKENDS": "headless",
            "AWDIVE_SANDBOX_ID": self.session_id,
            "AWDIVE_SANDBOX_BACKEND": "nested-cage",
            "AWDIVE_SANDBOX_RESOLUTION": f"{width}x{height}",
        }

    def _start_awrun_lane(self, width: int, height: int) -> None:
        awrun_bin = self._which("awrun")
        if not awrun_bin:
            raise RuntimeError("awrun binary not found")
        ws_dir = tempfile.mkdtemp(prefix=f"{self.session_id}-")
        self.workspace_dir = ws_dir
        self.wayland_display = f"{self.session_id}-awrun"
        self.env_overrides = {
            "AWDIVE_SANDBOX_ID": self.session_id,
            "AWDIVE_SANDBOX_BACKEND": "awrun",
            "AWDIVE_SANDBOX_WORKSPACE": ws_dir,
            "AWDIVE_SANDBOX_RESOLUTION": f"{width}x{height}",
            "AWRUN_LANE": self.session_id,
        }

    def status(self) -> Dict[str, Any]:
        """Return structured status of this sandbox session."""
        with self._lock:
            proc_alive = False
            if self._proc is not None:
                try:
                    proc_alive = self._proc.poll() is None
                except Exception:
                    proc_alive = False
                if self.active and not self.dry_run and not proc_alive:
                    self.active = False
            uptime_s = (
                round(max(0.0, time.time() - self.started_at), 2)
                if self.active and self.started_at > 0
                else 0.0
            )
            return {
                "session_id": self.session_id,
                "active": self.active,
                "dry_run": self.dry_run,
                "backend": self.backend,
                "output_name": self.output_name,
                "wayland_display": self.wayland_display,
                "resolution": self.resolution,
                "goal": self.goal,
                "pid": self.pid if proc_alive else None,
                "uptime_s": uptime_s,
                "cleaned_up": self._cleaned_up,
                "env_overrides": dict(self.env_overrides),
                "last_error": self.last_error,
            }

    def stop(self) -> Dict[str, Any]:
        """Stop the sandbox session and guarantee full cleanup."""
        return self.cleanup()

    def cleanup(self) -> Dict[str, Any]:
        """Idempotently remove any headless output, terminate child compositor, and purge temp files."""
        with self._lock:
            actions: List[str] = []
            errors: List[str] = []

            if self._created_output:
                out_name = self._created_output
                self._created_output = None
                try:
                    res = self._runner(
                        ["hyprctl", "output", "remove", out_name],
                        env=hypr_env(),
                        timeout=3.0,
                    )
                    if res.returncode == 0:
                        actions.append(f"removed_hyprland_output:{out_name}")
                    else:
                        detail = (res.stderr or res.stdout or "").strip()
                        errors.append(f"hyprctl output remove {out_name}: {detail or res.returncode}")
                except Exception as exc:
                    errors.append(f"hyprctl output remove {out_name}: {exc}")

            if self._proc is not None:
                proc = self._proc
                self._proc = None
                try:
                    if proc.poll() is None:
                        try:
                            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                        except Exception:
                            proc.terminate()
                        try:
                            proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            try:
                                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                            except Exception:
                                proc.kill()
                            try:
                                proc.wait(timeout=1.0)
                            except Exception:
                                pass
                        actions.append(f"terminated_pid:{proc.pid}")
                except Exception as exc:
                    errors.append(f"terminate compositor: {exc}")
                self.pid = None

            if self.workspace_dir:
                ws_path = Path(self.workspace_dir)
                self.workspace_dir = None
                try:
                    if ws_path.exists():
                        shutil.rmtree(ws_path, ignore_errors=True)
                        actions.append("removed_workspace_dir")
                except Exception as exc:
                    errors.append(f"remove workspace_dir: {exc}")

            self.active = False
            self.stopped_at = time.time()
            self._cleaned_up = True
            return {
                "ok": len(errors) == 0,
                "session_id": self.session_id,
                "cleaned_up": True,
                "actions": actions,
                "errors": errors,
            }


class SandboxManager:
    """Thread-safe coordinator for off-screen Sandbox Dive sessions."""

    def __init__(
        self,
        *,
        which_fn: Callable[[str], Optional[str]] = shutil.which,
        runner: Callable[..., subprocess.CompletedProcess[str]] = _run_subprocess,
        popen_fn: Callable[..., subprocess.Popen[Any]] = subprocess.Popen,
    ) -> None:
        self._lock = threading.RLock()
        self._which = which_fn
        self._runner = runner
        self._popen = popen_fn
        self._session: Optional[SandboxSession] = None
        self._last_cleanup: Optional[Dict[str, Any]] = None

    def probe_backends(self, *, preferred: Optional[str] = None) -> Dict[str, Any]:
        return probe_backends(
            preferred=preferred,
            which_fn=self._which,
            runner=self._runner,
        )

    def start(
        self,
        goal: str = "",
        *,
        backend: Optional[str] = None,
        resolution: str = DEFAULT_RESOLUTION,
        dry_run: bool = False,
        output_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            if self._session is not None and self._session.active:
                self._session.cleanup()
                self._session = None

            sess = SandboxSession(
                backend=str(backend or "").strip(),
                goal=str(goal or "").strip(),
                resolution=resolution or DEFAULT_RESOLUTION,
                output_name=_sanitize_output_name(output_name),
                dry_run=bool(dry_run),
                _runner=self._runner,
                _popen=self._popen,
                _which=self._which,
            )
            res = sess.start(dry_run=bool(dry_run))
            if res.get("ok"):
                self._session = sess
            return res

    def status(self) -> Dict[str, Any]:
        with self._lock:
            probe = self.probe_backends()
            if self._session is None:
                return {
                    "ok": True,
                    "active": False,
                    "session": None,
                    "available_backends": probe["available"],
                    "recommended_backend": probe["recommended"],
                    "last_cleanup": self._last_cleanup,
                }
            st = self._session.status()
            return {
                "ok": True,
                "active": bool(st.get("active")),
                "session": st,
                "available_backends": probe["available"],
                "recommended_backend": probe["recommended"],
                "last_cleanup": self._last_cleanup,
            }

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            if self._session is None:
                return {
                    "ok": True,
                    "active": False,
                    "stopped": False,
                    "note": "no active sandbox session",
                }
            sess = self._session
            self._session = None
            clean = sess.cleanup()
            self._last_cleanup = clean
            return {
                "ok": bool(clean.get("ok")),
                "active": False,
                "stopped": True,
                "cleanup": clean,
            }

    def cleanup_all(self) -> Dict[str, Any]:
        return self.stop()

    def build_run_env(self) -> Dict[str, str]:
        with self._lock:
            env = dict(os.environ)
            if self._session is not None and self._session.active:
                env.update(self._session.env_overrides)
            return env


_DEFAULT_MANAGER: Optional[SandboxManager] = None
_DEFAULT_MANAGER_LOCK = threading.Lock()


def get_default_manager() -> SandboxManager:
    global _DEFAULT_MANAGER
    with _DEFAULT_MANAGER_LOCK:
        if _DEFAULT_MANAGER is None:
            _DEFAULT_MANAGER = SandboxManager()
        return _DEFAULT_MANAGER
