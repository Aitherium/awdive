"""Voice-First Deterministic OS Control Bridge (`aither.os_control.v1`) for awdive.

Routes OS configuration, hardware, shell tier, Action Bar (`awnix-mmo-hotbar`),
Control Center (`awnix-control-center`), ContextEnvelope, and Model Router
commands deterministically with 4-tier safety gating, real transport apply,
immediate state read-back verification, and concise spoken confirmation.
"""
from __future__ import annotations

import collections
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional, Tuple

from . import instant_grammar, model_router, safety_gate
from .config import DESKTOP_CFG_PATH, STATE_DIR

OS_CONTROL_SCHEMA = "aither.os_control.v1"

_RECEIPT_LOCK = threading.Lock()
_RECEIPT_RING: Deque[Dict[str, Any]] = collections.deque(maxlen=32)


def _runtime_dir() -> Path:
    rt = str(os.environ.get("XDG_RUNTIME_DIR") or "").strip()
    return Path(rt) if rt else Path(f"/run/user/{os.getuid()}")


def _desktop_api_base() -> str:
    return str(os.environ.get("AWDIVE_DESKTOP_API_URL") or "http://127.0.0.1:47936").strip().rstrip("/")


def _state_fallback_path() -> Path:
    override = str(os.environ.get("AWDIVE_OS_STATE_FILE") or "").strip()
    if override:
        return Path(override).expanduser()
    return STATE_DIR / "os-control-state.json"


def _os_tier_file_path() -> Path:
    override = str(os.environ.get("AWSETTINGS_OS_TIER_FILE") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".aither" / "os-tier.json"


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(dict(data), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json_file(path: Path) -> Dict[str, Any]:
    try:
        if path.is_file():
            doc = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(doc, dict):
                return doc
    except Exception:
        pass
    return {}


def parse_os_control(text: str) -> Optional[Dict[str, Any]]:
    """Parse spoken/typed text into an `os_control` action dict if matched."""
    m = instant_grammar.match_os_control_command(text)
    if m is None:
        return None
    actions = getattr(m, "actions", None) or []
    for act in actions:
        if isinstance(act, dict) and str(act.get("type") or "").strip().lower() == "os_control":
            return dict(act)
    return None


def _http_json(method: str, url: str, payload: Optional[Dict[str, Any]] = None, timeout_s: float = 0.6) -> Tuple[bool, int, Any, str]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=float(timeout_s)) as resp:
            code = int(getattr(resp, "status", 200) or 200)
            raw = resp.read(131072).decode("utf-8", errors="replace") or "{}"
        return (200 <= code < 300, code, json.loads(raw), "")
    except urllib.error.HTTPError as exc:
        return (False, int(exc.code or 0), None, str(exc))
    except Exception as exc:
        return (False, 0, None, str(exc))


def _unix_sock_json(sock_path: Path, payload: Any, timeout_s: float = 0.6) -> Tuple[bool, Any, str]:
    if not sock_path.exists():
        return (False, None, f"socket missing: {sock_path}")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(float(timeout_s))
    try:
        sock.connect(str(sock_path))
        wire = payload if isinstance(payload, str) else json.dumps(payload)
        if not wire.endswith("\n"):
            wire += "\n"
        sock.sendall(wire.encode("utf-8"))
        chunks: List[bytes] = []
        while True:
            buf = sock.recv(65536)
            if not buf:
                break
            chunks.append(buf)
            if b"\n" in buf:
                break
        raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
        if not raw:
            return (True, {"ok": True}, "")
        try:
            return (True, json.loads(raw.splitlines()[0]), "")
        except ValueError:
            return (True, {"ok": True, "raw": raw}, "")
    except Exception as exc:
        return (False, None, str(exc))
    finally:
        sock.close()


def _run_cmd(argv: List[str], timeout_s: float = 1.5) -> Tuple[bool, str, str]:
    if not argv or not shutil.which(argv[0]):
        return (False, "", f"missing command: {argv[0] if argv else ''}")
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=float(timeout_s), check=False)
        return (proc.returncode == 0, (proc.stdout or "").strip(), (proc.stderr or "").strip())
    except Exception as exc:
        return (False, "", str(exc))


def _parse_wpctl_volume(out: str) -> Dict[str, Any]:
    # Format: "Volume: 0.45" or "Volume: 0.45 [MUTED]"
    m = re.search(r"Volume:\s*([0-9]+(?:\.[0-9]+)?)", out or "")
    pct = int(round(float(m.group(1)) * 100.0)) if m else None
    muted = "[MUTED]" in (out or "").upper()
    return {"percent": pct, "muted": muted, "raw": out}


def _parse_brightness_m(out: str) -> Dict[str, Any]:
    # Format: "intel_backlight,backlight,70%,..."
    parts = [p.strip() for p in (out or "").split(",")]
    pct: Optional[int] = None
    for p in parts:
        if p.endswith("%") and p[:-1].isdigit():
            pct = int(p[:-1])
            break
    return {"percent": pct, "raw": out}


def _normalize_shell_for_files(raw: str) -> Tuple[str, str]:
    """Return `(ui_shell, canonical_os_tier)`."""
    canon = model_router.normalize_os_tier(raw)
    shell = "hearth" if canon == "homeos" else canon
    return (shell, canon)


def format_os_tier_label(tier: Any) -> str:
    """Return the canonical human-readable OS tier name (strict Aither spelling)."""
    canon = model_router.normalize_os_tier(str(tier or "aitheros"))
    return {
        "homeos": "HomeOS",
        "aitheros": "AitherOS",
        "uprizeos": "UprizeOS",
        "fairies": "FAIRIES",
    }.get(canon, "AitherOS")


def describe_os_control(control_id: str, params: Optional[Mapping[str, Any]] = None) -> str:
    """Return a crisp plain-English action summary for HUD cards and spoken feedback."""
    cid = str(control_id or "").strip().lower()
    p = dict(params or {})

    if cid == "power.lock":
        return "Lock the screen"
    if cid == "power.sleep":
        return "Put this computer to sleep"
    if cid == "power.reboot":
        return "Restart this computer"
    if cid == "power.poweroff":
        return "Shut down this computer"
    if cid == "power.calm.set":
        if p.get("toggle") and "enabled" not in p:
            return "Toggle Calm Mode"
        return "Enable Calm Mode" if bool(p.get("enabled", True)) else "Disable Calm Mode"
    if cid == "power.dnd.set":
        if p.get("toggle") and "enabled" not in p:
            return "Toggle Do Not Disturb"
        return "Enable Do Not Disturb" if bool(p.get("enabled", True)) else "Disable Do Not Disturb"
    if cid == "power.gpu_posture.set":
        posture = str(p.get("posture") or "default").strip()
        return f"Switch GPU posture to {posture}"
    if cid == "privacy.local_only.set":
        if p.get("toggle") and "enabled" not in p:
            return "Toggle Local-Only privacy mode"
        return "Enable Local-Only privacy mode" if bool(p.get("enabled", True)) else "Disable Local-Only privacy mode"
    if cid == "net.wifi.set":
        return "Turn on Wi-Fi" if bool(p.get("enabled", True)) else "Turn off Wi-Fi"
    if cid == "net.bluetooth.set":
        return "Turn on Bluetooth" if bool(p.get("enabled", True)) else "Turn off Bluetooth"
    if cid == "net.firewall.set":
        return "Enable firewall" if bool(p.get("enabled", True)) else "Disable firewall"
    if cid == "net.mesh.set":
        return "Connect AitherMesh" if bool(p.get("enabled", True)) else "Disconnect AitherMesh"
    if cid in ("service.start", "service.stop", "service.restart"):
        verb = cid.split(".", 1)[1].capitalize()
        svc = str(p.get("service") or "service").strip()
        return f"{verb} the {svc} service"
    if cid == "account.tenant.switch":
        tenant = str(p.get("tenant") or "account").strip()
        return f"Switch workspace tenant to {tenant}"
    if cid == "audio.volume.set":
        return f"Set volume to {p.get('percent', 50)}%"
    if cid == "audio.volume.step":
        delta = int(p.get("delta", 10))
        return f"{'Raise' if delta >= 0 else 'Lower'} volume by {abs(delta)}%"
    if cid == "audio.volume.mute":
        if p.get("toggle") and "muted" not in p:
            return "Toggle audio mute"
        return "Mute audio" if bool(p.get("muted", True)) else "Unmute audio"
    if cid == "audio.mic.mute":
        if p.get("toggle") and "muted" not in p:
            return "Toggle microphone mute"
        return "Mute microphone" if bool(p.get("muted", True)) else "Unmute microphone"
    if cid == "audio.tts.stop":
        return "Silence voice playback"
    if cid == "display.brightness.set":
        return f"Set screen brightness to {p.get('percent', 70)}%"
    if cid == "display.brightness.step":
        delta = int(p.get("delta", 15))
        return f"{'Brighten' if delta >= 0 else 'Dim'} screen by {abs(delta)}%"
    if cid == "display.nightlight.set":
        if p.get("toggle") and "enabled" not in p:
            return "Toggle Night Light"
        return "Enable Night Light" if bool(p.get("enabled", True)) else "Disable Night Light"
    if cid == "shell.switch":
        return f"Switch to {format_os_tier_label(p.get('tier') or 'aitheros')}"
    if cid == "shell.layout.set":
        lm = str(p.get("layout_mode") or "command").strip().lower()
        return "Enter Zen layout" if lm in ("minimal", "zen") else "Enter Command layout"
    if cid == "shell.theme.set":
        th = str(p.get("theme") or "AitherOS").strip()
        return f"Switch theme to {th}"
    if cid == "workspace.switch":
        if p.get("workspace") is not None:
            return f"Switch to workspace {p['workspace']}"
        delta = int(p.get("delta", 1))
        return "Switch to next workspace" if delta >= 0 else "Switch to previous workspace"
    if cid == "agent.pause":
        return "Pause Aither awdive"
    if cid == "agent.resume":
        return "Resume Aither awdive"
    if cid == "agent.stop":
        return "Stop Aither awdive"
    if cid == "context.pin":
        return "Clear context pin" if p.get("clear") else "Pin context to active window"
    if cid == "context.reset":
        return "Reset session context"
    if cid == "context.show":
        return "Show active context"
    if cid == "control_center.show":
        tab = str(p.get("tab") or "").strip()
        return f"Open Control Center ({tab.replace('_', ' ').title()})" if tab else "Open Control Center"
    if cid == "control_center.hide":
        return "Close Control Center"
    if cid == "os.undo":
        return "Undo last OS setting"
    if cid.startswith("hotbar."):
        return "Update Action Bar"
    if cid.startswith("model."):
        tgt = str(p.get("target") or "").strip()
        return f"Switch model route to {tgt}" if tgt else "Show active model route"
    pretty = cid.replace(".", " ").replace("_", " ").strip()
    return pretty.capitalize() if pretty else "Run OS setting"


def _record_receipt(receipt: Dict[str, Any]) -> None:
    with _RECEIPT_LOCK:
        _RECEIPT_RING.append(dict(receipt))


def latest_receipt() -> Optional[Dict[str, Any]]:
    with _RECEIPT_LOCK:
        return dict(_RECEIPT_RING[-1]) if _RECEIPT_RING else None


def _lookup_nested_state(doc: Any, keys: Tuple[str, ...]) -> Tuple[bool, Any]:
    if not isinstance(doc, Mapping):
        return (False, None)
    containers: List[Mapping[str, Any]] = [doc]
    for sub in ("controls", "persisted_controls", "verified_state", "state"):
        nested = doc.get(sub)
        if isinstance(nested, Mapping):
            containers.append(nested)
    for container in containers:
        for k in keys:
            if k in container:
                return (True, container.get(k))
    return (False, None)


def _verify_http_os_readback(
    cid: str,
    params: Dict[str, Any],
    rb_state: Any,
    *,
    body_os: Optional[Dict[str, Any]] = None,
    pre_state: Optional[Dict[str, Any]] = None,
    has_http_rb: bool = False,
) -> bool:
    if isinstance(body_os, dict) and (body_os.get("ok") is False or body_os.get("applied") is False):
        return False
    if not isinstance(rb_state, Mapping):
        return False

    if cid == "shell.switch":
        found, got = _lookup_nested_state(rb_state, ("os_tier", "tier", "ui_shell"))
        if found:
            want = model_router.normalize_os_tier(str(params.get("tier") or "aitheros"))
            return model_router.normalize_os_tier(got, default="") == want
        if has_http_rb:
            return False
        return bool(isinstance(body_os, dict) and body_os.get("read_back_match") is True)

    if cid == "shell.layout.set":
        found, got = _lookup_nested_state(rb_state, ("layout_mode",))
        if found:
            want = str(params.get("layout_mode") or "command").strip().lower()
            return str(got or "").strip().lower() == want
        if has_http_rb:
            return False
        return bool(isinstance(body_os, dict) and body_os.get("read_back_match") is True)

    if cid == "shell.theme.set":
        found, got = _lookup_nested_state(rb_state, ("theme", "preset", "os_preset", "ui_shell"))
        if found:
            want = str(params.get("theme") or "aitheros").strip().lower()
            got_l = str(got or "").strip().lower()
            if got_l == want:
                return True
            want_t = model_router.normalize_os_tier(want, default="")
            got_t = model_router.normalize_os_tier(got_l, default="")
            return bool(want_t and got_t == want_t)
        if has_http_rb:
            return False
        return bool(isinstance(body_os, dict) and body_os.get("read_back_match") is True)

    if cid in ("power.calm.set", "power.dnd.set", "privacy.local_only.set", "display.nightlight.set"):
        short = cid.split(".", 1)[1].split(".", 1)[0]
        found, got = _lookup_nested_state(rb_state, (cid, short))
        if found:
            if "enabled" in params:
                return bool(got) is bool(params["enabled"])
            if params.get("toggle") and isinstance(pre_state, Mapping):
                p_found, p_val = _lookup_nested_state(pre_state, (cid, short))
                if p_found:
                    return bool(got) is (not bool(p_val))
            return got is not None
        if has_http_rb:
            return False
        return bool(isinstance(body_os, dict) and body_os.get("read_back_match") is True)

    return bool(rb_state.get("ok", True))


def _default_transport(
    control_id: str,
    params: Dict[str, Any],
    *,
    engine: Any = None,
    daemon: Any = None,
) -> Dict[str, Any]:
    cid = str(control_id or "").strip().lower()
    base = _desktop_api_base()
    rt = _runtime_dir()

    # 1. Context Management (`context.*`)
    if cid.startswith("context."):
        cm = getattr(daemon, "context_mgr", None) if daemon is not None else None
        if cm is None and engine is not None:
            cm = getattr(engine, "context_mgr", None)
        if cid == "context.pin":
            if daemon is not None and callable(getattr(daemon, "_handle_context_pin", None)):
                res = daemon._handle_context_pin(params)
                pins = res.get("pins") or {}
            elif cm is not None:
                pins = cm.pin(params)
            else:
                return {"applied": False, "verified_state": {}, "read_back_match": False, "error": "context_mgr unavailable"}
            read_pins = cm.get_pins() if cm is not None else pins
            want_clear = bool(params.get("clear"))
            match = (not read_pins.get("window") and not read_pins.get("frozen")) if want_clear else bool(
                read_pins.get("frozen") == bool(params.get("frozen", True))
            )
            return {
                "applied": True,
                "transport": "context_manager",
                "verified_state": {"pins": read_pins},
                "read_back_match": match,
                "spoken_reply": "Context pin cleared." if want_clear else "Context pinned to active window.",
            }
        if cid == "context.reset":
            clear_pins = bool(params.get("clear_pins", True))
            if daemon is not None and callable(getattr(daemon, "_handle_context_reset", None)):
                res = daemon._handle_context_reset(params)
            elif cm is not None:
                res = cm.reset(clear_pins=clear_pins)
            else:
                return {"applied": False, "verified_state": {}, "read_back_match": False, "error": "context_mgr unavailable"}
            pins_rb = cm.get_pins() if cm is not None else res.get("pins", {})
            applied = bool(res.get("ok", True))
            pins_empty = not (
                pins_rb.get("window")
                or pins_rb.get("frozen")
                or pins_rb.get("notes")
                or pins_rb.get("files")
            )
            match = bool(applied and (pins_empty if clear_pins else True))
            return {
                "applied": applied,
                "transport": "context_manager",
                "verified_state": {"reset": True, "session_id": res.get("session_id"), "pins": pins_rb},
                "read_back_match": match,
                "spoken_reply": "Context reset.",
            }
        if cid == "context.show":
            if daemon is not None and callable(getattr(daemon, "_handle_context_get", None)):
                env = daemon._handle_context_get({"fresh": True, "include_elements": False, "include_clipboard": False})
            elif cm is not None:
                env = cm.capture_envelope(include_elements=False, include_clipboard=False, fresh=True)
            else:
                return {"applied": False, "verified_state": {}, "read_back_match": False, "error": "context_mgr unavailable"}
            win_lbl = (env.get("active_window") or {}).get("app_id") or (env.get("focus") or {}).get("app_class") or "desktop"
            tier_lbl = env.get("os_tier") or "aitheros"
            return {
                "applied": True,
                "transport": "context_manager",
                "verified_state": {
                    "schema": env.get("schema"),
                    "session_id": env.get("session_id"),
                    "os_tier": tier_lbl,
                    "active_window": env.get("active_window"),
                    "active_verb": env.get("active_verb"),
                    "pins": env.get("pins"),
                },
                "read_back_match": True,
                "spoken_reply": f"Context active on {win_lbl} in {tier_lbl} tier.",
            }

    # 2. Model Routing (`model.*`)
    if cid.startswith("model."):
        if engine is None:
            return {"applied": False, "verified_state": {}, "read_back_match": False, "error": "engine unavailable"}
        if cid == "model.route.set":
            target = str(params.get("target") or "auto").strip()
            if callable(getattr(engine, "set_model_route_preference", None)):
                route = engine.set_model_route_preference(target)
                rb = engine.get_model_route() if callable(getattr(engine, "get_model_route", None)) else route
                match = str(rb.get("preference") or "").lower() == target.lower() or target.lower() in str(rb.get("selected_model") or "").lower()
                return {
                    "applied": True,
                    "transport": "model_router",
                    "verified_state": rb,
                    "read_back_match": bool(match),
                    "spoken_reply": f"Model route set to {rb.get('selected_model') or target}.",
                }
        if cid == "model.route.show":
            rb = (
                engine.get_model_route()
                if callable(getattr(engine, "get_model_route", None))
                else {"selected_model": engine.get_status().get("vision_model")}
            )
            return {
                "applied": True,
                "transport": "model_router",
                "verified_state": rb,
                "read_back_match": True,
                "spoken_reply": f"Active model is {rb.get('selected_model') or 'auto'}.",
            }

    # 3. Action Bar / MMO Hotbar (`hotbar.*`)
    if cid.startswith("hotbar."):
        sock_p = rt / "awnix-mmo-hotbar.sock"
        action_map = {
            "hotbar.layer.step": ({"action": "cycle-next"} if int(params.get("delta", 1)) >= 0 else {"action": "cycle-prev"}),
            "hotbar.layer.set": {"action": "layer", "value": params.get("layer")},
            "hotbar.slot.activate": {"action": "slot", "value": params.get("slot")},
            "hotbar.adaptive.set": {
                "action": "adaptive",
                "value": ("toggle" if (params.get("toggle") and "enabled" not in params) else params.get("enabled", True)),
            },
            "hotbar.dock": (
                {"action": "send-active"}
                if params.get("target") == "active_window"
                else {"action": "dock", "value": params.get("position", "auto")}
            ),
            "hotbar.recall": ({"action": "recall-all"} if params.get("all") else {"action": "recall"}),
        }
        hb_payload = action_map.get(cid, {"action": "status"})
        ok_sock, res_sock, err_sock = _unix_sock_json(sock_p, hb_payload)
        if isinstance(res_sock, dict) and res_sock.get("ok") is False:
            ok_sock = False
            err_sock = str(res_sock.get("error") or err_sock or "hotbar rejected command")
        if not ok_sock and shutil.which("awnix-mmo-hotbar"):
            cli_args = ["awnix-mmo-hotbar", str(hb_payload["action"])]
            if "value" in hb_payload and hb_payload["value"] is not None:
                cli_args.append(str(hb_payload["value"]))
            ok_cli, out_cli, err_cli = _run_cmd(cli_args)
            ok_sock, res_sock, err_sock = ok_cli, {"raw": out_cli}, err_cli
        if ok_sock:
            rb_ok, rb_doc, _ = _unix_sock_json(sock_p, {"action": "status"})
            if not rb_ok and shutil.which("awnix-mmo-hotbar"):
                cli_ok, cli_out, _ = _run_cmd(["awnix-mmo-hotbar", "status"])
                if cli_ok:
                    try:
                        rb_doc = json.loads(cli_out)
                        rb_ok = isinstance(rb_doc, dict)
                    except ValueError:
                        rb_ok = True
                        rb_doc = {"ok": True, "raw": cli_out}
            match = bool(rb_ok and isinstance(rb_doc, dict) and rb_doc.get("ok") is not False)
            if match and isinstance(rb_doc, dict):
                if cid == "hotbar.layer.set" and ("layer" in rb_doc or "active_layer" in rb_doc):
                    got_layer = rb_doc.get("layer") if "layer" in rb_doc else rb_doc.get("active_layer")
                    match = str(got_layer or "").strip().lower() == str(params.get("layer") or "").strip().lower()
                elif cid == "hotbar.adaptive.set" and "enabled" in params and any(
                    k in rb_doc for k in ("adaptive", "adaptive_enabled", "enabled")
                ):
                    got_ad = next(rb_doc[k] for k in ("adaptive", "adaptive_enabled", "enabled") if k in rb_doc)
                    match = bool(got_ad) is bool(params["enabled"])
                elif cid == "hotbar.dock" and "position" in params and str(params.get("position") or "auto") != "auto" and any(
                    k in rb_doc for k in ("position", "dock")
                ):
                    got_pos = rb_doc.get("position") if "position" in rb_doc else rb_doc.get("dock")
                    match = str(got_pos or "").strip().lower() == str(params.get("position") or "").strip().lower()
                elif cid == "hotbar.slot.activate" and ("slot" in rb_doc or "active_slot" in rb_doc):
                    got_slot = rb_doc.get("slot") if "slot" in rb_doc else rb_doc.get("active_slot")
                    match = str(got_slot or "").strip() == str(params.get("slot") or "").strip()
            verified = rb_doc if (rb_ok and isinstance(rb_doc, dict)) else (res_sock if isinstance(res_sock, dict) else {"ok": False})
            return {
                "applied": True,
                "transport": "awnix-mmo-hotbar",
                "verified_state": verified,
                "read_back_match": match,
                "spoken_reply": f"Action bar updated: {hb_payload['action']}." if match else f"Action bar read-back mismatch for {hb_payload['action']}.",
            }
        return {"applied": False, "transport": "awnix-mmo-hotbar", "verified_state": {}, "read_back_match": False, "error": err_sock}

    # 4. Control Center (`control_center.*`)
    if cid.startswith("control_center."):
        sock_p = rt / "awnix-control-center.sock"
        tab = str(params.get("tab") or "").strip()
        cmd_str = f"show {tab}".strip() if cid == "control_center.show" else "hide"
        ok_cc, res_cc, err_cc = _unix_sock_json(sock_p, cmd_str)
        if isinstance(res_cc, dict) and res_cc.get("ok") is False:
            ok_cc = False
            err_cc = str(res_cc.get("error") or err_cc or "control center rejected command")
        if ok_cc:
            rb_ok, rb_doc, _ = _unix_sock_json(sock_p, "ping")
            match = bool(rb_ok and isinstance(rb_doc, dict) and rb_doc.get("ok") is not False)
            if match and isinstance(rb_doc, dict):
                if cid == "control_center.show":
                    if "visible" in rb_doc and rb_doc.get("visible") is False:
                        match = False
                    want_tab = tab.lower()
                    got_tab = rb_doc.get("tab") if "tab" in rb_doc else rb_doc.get("active_tab")
                    if want_tab and got_tab is not None and str(got_tab).strip().lower() != want_tab:
                        match = False
                elif cid == "control_center.hide":
                    if "visible" in rb_doc and rb_doc.get("visible") is True:
                        match = False
            return {
                "applied": True,
                "transport": "awnix-control-center",
                "verified_state": rb_doc if (rb_ok and isinstance(rb_doc, dict)) else (res_cc or {"ok": False}),
                "read_back_match": match,
                "spoken_reply": f"Control center {'opened' if cid == 'control_center.show' else 'closed'}." if match else "Control center read-back mismatch.",
            }
        return {"applied": False, "transport": "awnix-control-center", "verified_state": {}, "read_back_match": False, "error": err_cc}

    # 5. Desktop Shell / Tier / Layout / Theme / Undo (`shell.*`, `os.undo`)
    if cid == "os.undo":
        ok_u, _c, body_u, _e = _http_json("POST", f"{base}/os/undo", {})
        if ok_u and isinstance(body_u, dict):
            if body_u.get("ok") is False or body_u.get("applied") is False:
                return {
                    "applied": False,
                    "transport": "aither-desktop:/os/undo",
                    "verified_state": body_u,
                    "read_back_match": False,
                    "error": str(body_u.get("error") or "os/undo rejected"),
                    "spoken_reply": "Unable to undo last OS setting.",
                }
            match_u = body_u.get("read_back_match") is not False
            return {
                "applied": True,
                "transport": "aither-desktop:/os/undo",
                "verified_state": body_u,
                "read_back_match": bool(match_u),
                "spoken_reply": "Reverted last OS setting." if match_u else "OS undo read-back mismatch.",
            }
        prev = latest_receipt()
        if prev and isinstance(prev.get("undo_action"), dict):
            ua = prev["undo_action"]
            res_u = _default_transport(str(ua.get("control_id") or ""), dict(ua.get("params") or {}), engine=engine, daemon=daemon)
            if res_u.get("applied"):
                res_u["spoken_reply"] = "Reverted last OS setting."
            return res_u
        return {"applied": False, "transport": "os.undo", "verified_state": {}, "read_back_match": False, "error": "nothing to undo"}

    if cid in ("shell.switch", "shell.layout.set", "shell.theme.set"):
        prev_tier = model_router.read_os_tier()
        ok_os, _code, body_os, _err = _http_json("POST", f"{base}/os/control", {"control_id": cid, "params": params})
        if ok_os and isinstance(body_os, dict):
            if body_os.get("ok") is False or body_os.get("applied") is False:
                return {
                    "applied": False,
                    "transport": "aither-desktop:/os/control",
                    "verified_state": body_os,
                    "read_back_match": False,
                    "error": str(body_os.get("error") or "os/control rejected"),
                    "spoken_reply": f"Could not {describe_os_control(cid, params).lower()}.",
                }
            _, st_code, st_body, _ = _http_json("GET", f"{base}/os/state")
            has_http_rb = bool(200 <= st_code < 300 and isinstance(st_body, dict))
            rb_state = st_body if has_http_rb else body_os
            match = _verify_http_os_readback(
                cid,
                params,
                rb_state,
                body_os=body_os,
                has_http_rb=has_http_rb,
            )
            if match and daemon is not None and callable(getattr(daemon, "_reload_os_theme", None)):
                daemon._reload_os_theme()
            human_desc = describe_os_control(cid, params)
            return {
                "applied": True,
                "transport": "aither-desktop:/os/control",
                "verified_state": rb_state,
                "read_back_match": match,
                "spoken_reply": (
                    f"{human_desc} applied."
                    if match
                    else f"{human_desc} could not be verified."
                ),
            }

        # Fallback: `:47936/{stage,config,theme}` + `~/.aither/os-tier.json` & `~/.config/aither/desktop.json`
        if cid == "shell.switch":
            shell_val, canon_tier = _normalize_shell_for_files(str(params.get("tier") or "aitheros"))
            _http_json("POST", f"{base}/stage", {"stage": shell_val})
            desk_doc = _read_json_file(DESKTOP_CFG_PATH)
            desk_doc["ui_shell"] = shell_val
            _atomic_write_json(DESKTOP_CFG_PATH, desk_doc)
            tier_doc = _read_json_file(_os_tier_file_path())
            tier_doc.update({"version": 1, "tier": canon_tier, "ui_shell": shell_val})
            _atomic_write_json(_os_tier_file_path(), tier_doc)
            rb_tier = model_router.read_os_tier()
            if daemon is not None and callable(getattr(daemon, "_reload_os_theme", None)):
                daemon._reload_os_theme()
            return {
                "applied": True,
                "transport": "os-tier-config",
                "verified_state": {"os_tier": rb_tier, "ui_shell": shell_val},
                "read_back_match": rb_tier == canon_tier,
                "undo_action": {"control_id": "shell.switch", "params": {"tier": prev_tier}},
                "spoken_reply": f"Switched to {format_os_tier_label(canon_tier)}.",
            }
        if cid == "shell.layout.set":
            lm = str(params.get("layout_mode") or "command")
            _http_json("POST", f"{base}/config", {"layout_mode": lm})
            desk_doc = _read_json_file(DESKTOP_CFG_PATH)
            prev_lm = str(desk_doc.get("layout_mode") or "command")
            desk_doc["layout_mode"] = lm
            _atomic_write_json(DESKTOP_CFG_PATH, desk_doc)
            rb_doc = _read_json_file(DESKTOP_CFG_PATH)
            if daemon is not None and callable(getattr(daemon, "_reload_os_theme", None)):
                daemon._reload_os_theme()
            return {
                "applied": True,
                "transport": "desktop-config",
                "verified_state": {"layout_mode": rb_doc.get("layout_mode")},
                "read_back_match": rb_doc.get("layout_mode") == lm,
                "undo_action": {"control_id": "shell.layout.set", "params": {"layout_mode": prev_lm}},
                "spoken_reply": f"Layout mode set to {lm}.",
            }
        if cid == "shell.theme.set":
            th = str(params.get("theme") or "aitheros")
            ok_th, code_th, body_th, err_th = _http_json("POST", f"{base}/theme", {"theme": th})
            http_ok = bool(ok_th and (not isinstance(body_th, dict) or body_th.get("ok") is not False))
            rb_state: Dict[str, Any] = {}
            http_match = False
            if http_ok:
                st_ok, _st_code, st_body, _ = _http_json("GET", f"{base}/os/state")
                if not (st_ok and isinstance(st_body, dict)):
                    st_ok, _st_code, st_body, _ = _http_json("GET", f"{base}/theme")
                has_http_rb = bool(st_ok and isinstance(st_body, dict))
                rb_state = st_body if has_http_rb else (body_th if isinstance(body_th, dict) else {"theme": th})
                http_match = _verify_http_os_readback(
                    "shell.theme.set",
                    {"theme": th},
                    rb_state,
                    body_os=(body_th if isinstance(body_th, dict) else None),
                    has_http_rb=has_http_rb,
                )
            daemon_applied = False
            daemon_match = False
            reloaded: Any = None
            if daemon is not None and callable(getattr(daemon, "_reload_os_theme", None)):
                reloaded = daemon._reload_os_theme({"preset": th})
                daemon_applied = isinstance(reloaded, dict)
                daemon_match = bool(
                    daemon_applied and str((reloaded or {}).get("preset") or "").strip().lower() == th.strip().lower()
                )
            if not http_ok and not daemon_applied:
                return {
                    "applied": False,
                    "transport": "desktop-theme",
                    "verified_state": {},
                    "read_back_match": False,
                    "error": err_th or f"HTTP {code_th}",
                    "spoken_reply": f"Unable to set theme to {th}.",
                }
            match = bool((http_match if http_ok else True) and (daemon_match if daemon_applied else True))
            return {
                "applied": True,
                "transport": "desktop-theme",
                "verified_state": rb_state or (reloaded if isinstance(reloaded, dict) else {"theme": th}),
                "read_back_match": match,
                "spoken_reply": f"Theme set to {th}." if match else f"Theme read-back mismatch for {th}.",
            }

    # 6. Audio (`audio.*`) via wpctl
    if cid.startswith("audio."):
        target = "@DEFAULT_AUDIO_SOURCE@" if cid == "audio.mic.mute" else "@DEFAULT_AUDIO_SINK@"
        ok_pre, out_pre, _ = _run_cmd(["wpctl", "get-volume", target])
        pre_state = _parse_wpctl_volume(out_pre) if ok_pre else {}

        if cid == "audio.volume.set":
            pct = max(0, min(150, int(params.get("percent", 50))))
            ok_set, _, err_set = _run_cmd(["wpctl", "set-volume", target, f"{pct / 100.0:.2f}"])
            ok_rb, out_rb, err_rb = _run_cmd(["wpctl", "get-volume", target])
            rb = _parse_wpctl_volume(out_rb) if ok_rb else {}
            match = bool(ok_set and ok_rb and rb.get("percent") is not None and abs(int(rb["percent"]) - pct) <= 2)
            return {
                "applied": bool(ok_set),
                "transport": "wpctl",
                "verified_state": rb,
                "read_back_match": match,
                "undo_action": (
                    {"control_id": "audio.volume.set", "params": {"percent": pre_state["percent"]}}
                    if pre_state.get("percent") is not None
                    else None
                ),
                "spoken_reply": f"Volume set to {rb.get('percent', pct)} percent.",
                **({"error": err_set or err_rb} if not ok_set else {}),
            }

        if cid == "audio.volume.step":
            delta = int(params.get("delta", 10))
            arg = f"{abs(delta)}%+" if delta >= 0 else f"{abs(delta)}%-"
            ok_set, _, err_set = _run_cmd(["wpctl", "set-volume", "-l", "1.5", target, arg])
            ok_rb, out_rb, err_rb = _run_cmd(["wpctl", "get-volume", target])
            rb = _parse_wpctl_volume(out_rb) if ok_rb else {}
            return {
                "applied": bool(ok_set),
                "transport": "wpctl",
                "verified_state": rb,
                "read_back_match": bool(ok_set and ok_rb and rb.get("percent") is not None),
                "spoken_reply": f"Volume now at {rb.get('percent', '')} percent." if rb.get("percent") is not None else "Volume adjusted.",
                **({"error": err_set or err_rb} if not ok_set else {}),
            }

        if cid in ("audio.volume.mute", "audio.mic.mute"):
            if params.get("toggle") and "muted" not in params:
                muted = not bool(pre_state.get("muted", False))
            else:
                muted = bool(params.get("muted", True))
            ok_set, _, err_set = _run_cmd(["wpctl", "set-mute", target, "1" if muted else "0"])
            ok_rb, out_rb, err_rb = _run_cmd(["wpctl", "get-volume", target])
            rb = _parse_wpctl_volume(out_rb) if ok_rb else {}
            label = "Microphone" if cid == "audio.mic.mute" else "Audio"
            return {
                "applied": bool(ok_set),
                "transport": "wpctl",
                "verified_state": rb,
                "read_back_match": bool(ok_set and ok_rb and rb.get("muted") == muted),
                "undo_action": {"control_id": cid, "params": {"muted": not muted}},
                "spoken_reply": f"{label} {'muted' if muted else 'unmuted'}.",
                **({"error": err_set or err_rb} if not ok_set else {}),
            }

        if cid == "audio.tts.stop":
            voice_obj = getattr(daemon, "voice", None) if daemon is not None else None
            stop_sp = getattr(voice_obj, "stop_speaking", None) if voice_obj is not None else None
            if callable(stop_sp):
                try:
                    stop_sp()
                except Exception:
                    pass
            return {
                "applied": True,
                "transport": "voice_io",
                "verified_state": {"speaking": False},
                "read_back_match": True,
                "spoken_reply": "",
            }

    # 7. Display (`display.*`)
    if cid in ("display.brightness.set", "display.brightness.step"):
        ok_pre, out_pre, _ = _run_cmd(["brightnessctl", "-m"])
        pre_br = _parse_brightness_m(out_pre) if ok_pre else {}
        if cid == "display.brightness.set":
            pct = max(5, min(100, int(params.get("percent", 70))))
            ok_set, _, err_set = _run_cmd(["brightnessctl", "set", f"{pct}%"])
            ok_rb, out_rb, err_rb = _run_cmd(["brightnessctl", "-m"])
            rb = _parse_brightness_m(out_rb) if ok_rb else {}
            match = bool(ok_set and ok_rb and rb.get("percent") is not None and abs(int(rb["percent"]) - pct) <= 3)
            return {
                "applied": bool(ok_set),
                "transport": "brightnessctl",
                "verified_state": rb,
                "read_back_match": match,
                "undo_action": (
                    {"control_id": "display.brightness.set", "params": {"percent": pre_br["percent"]}}
                    if pre_br.get("percent") is not None
                    else None
                ),
                "spoken_reply": f"Brightness set to {rb.get('percent', pct)} percent.",
                **({"error": err_set or err_rb} if not ok_set else {}),
            }
        delta = int(params.get("delta", 15))
        arg = f"+{abs(delta)}%" if delta >= 0 else f"{abs(delta)}%-"
        ok_set, _, err_set = _run_cmd(["brightnessctl", "set", arg])
        ok_rb, out_rb, err_rb = _run_cmd(["brightnessctl", "-m"])
        rb = _parse_brightness_m(out_rb) if ok_rb else {}
        return {
            "applied": bool(ok_set),
            "transport": "brightnessctl",
            "verified_state": rb,
            "read_back_match": bool(ok_set and ok_rb and rb.get("percent") is not None),
            "spoken_reply": f"Brightness adjusted to {rb.get('percent', '')} percent." if rb.get("percent") is not None else "Brightness adjusted.",
            **({"error": err_set or err_rb} if not ok_set else {}),
        }

    # 8. State-persisted / Desktop API controls (`power.calm.set`, `power.dnd.set`, `privacy.local_only.set`, `display.nightlight.set`)
    if cid in ("power.calm.set", "power.dnd.set", "privacy.local_only.set", "display.nightlight.set"):
        pre_state: Optional[Dict[str, Any]] = None
        if params.get("toggle"):
            _, pre_c, pre_b, _ = _http_json("GET", f"{base}/os/state")
            if 200 <= pre_c < 300 and isinstance(pre_b, dict):
                pre_state = pre_b
        ok_os, _, body_os, _ = _http_json("POST", f"{base}/os/control", {"control_id": cid, "params": params})
        if ok_os and isinstance(body_os, dict):
            if body_os.get("ok") is False or body_os.get("applied") is False:
                return {
                    "applied": False,
                    "transport": "aither-desktop:/os/control",
                    "verified_state": body_os,
                    "read_back_match": False,
                    "error": str(body_os.get("error") or "os/control rejected"),
                    "spoken_reply": f"Failed to update {cid.replace('.', ' ')}.",
                }
            _, st_c, st_b, _ = _http_json("GET", f"{base}/os/state")
            has_http_rb = bool(200 <= st_c < 300 and isinstance(st_b, dict))
            rb_state = st_b if has_http_rb else body_os
            match = _verify_http_os_readback(
                cid,
                params,
                rb_state,
                body_os=body_os,
                pre_state=pre_state,
                has_http_rb=has_http_rb,
            )
            friendly_lbl = {
                "power.calm.set": "Calm Mode",
                "power.dnd.set": "Do Not Disturb",
                "privacy.local_only.set": "Local-Only privacy mode",
                "display.nightlight.set": "Night Light",
            }.get(cid, describe_os_control(cid, params))
            return {
                "applied": True,
                "transport": "aither-desktop:/os/control",
                "verified_state": rb_state,
                "read_back_match": match,
                "spoken_reply": (
                    f"{friendly_lbl} updated."
                    if match
                    else f"{friendly_lbl} state could not be verified."
                ),
            }
        sf = _state_fallback_path()
        st = _read_json_file(sf)
        if params.get("toggle"):
            val = not bool(st.get(cid, False))
        else:
            val = bool(params.get("enabled", True))
        prev_val = bool(st.get(cid, False))
        st[cid] = val
        st["updated_at"] = round(time.time(), 3)
        _atomic_write_json(sf, st)
        rb = _read_json_file(sf)
        if cid == "privacy.local_only.set" and daemon is not None and callable(getattr(daemon, "_handle_settings_change", None)):
            daemon._handle_settings_change({"local_only": val})
        friendly_lbl = {
            "power.calm.set": "Calm Mode",
            "power.dnd.set": "Do Not Disturb",
            "privacy.local_only.set": "Local-Only privacy mode",
            "display.nightlight.set": "Night Light",
        }.get(cid, cid.split(".")[1].replace("_", " ").title())
        return {
            "applied": True,
            "transport": "os-control-state-store",
            "verified_state": {cid: rb.get(cid)},
            "read_back_match": rb.get(cid) is val,
            "undo_action": {"control_id": cid, "params": {"enabled": prev_val}},
            "spoken_reply": f"{friendly_lbl} {'enabled' if val else 'disabled'}.",
        }

    # 9. Connectivity (`net.wifi.set`, `net.bluetooth.set`)
    if cid == "net.wifi.set":
        en = bool(params.get("enabled", True))
        ok_set, _, err_set = _run_cmd(["nmcli", "radio", "wifi", "on" if en else "off"])
        ok_rb, out_rb, _ = _run_cmd(["nmcli", "radio", "wifi"])
        is_on = out_rb.strip().lower() == "enabled"
        return {
            "applied": bool(ok_set),
            "transport": "nmcli",
            "verified_state": {"wifi": out_rb.strip()},
            "read_back_match": bool(ok_set and ok_rb and is_on == en),
            "undo_action": {"control_id": "net.wifi.set", "params": {"enabled": not en}},
            "spoken_reply": f"Wi-Fi {'enabled' if en else 'disabled'}.",
            **({"error": err_set} if not ok_set else {}),
        }

    if cid == "net.bluetooth.set":
        en = bool(params.get("enabled", True))
        ok_set, _, err_set = _run_cmd(["bluetoothctl", "power", "on" if en else "off"])
        ok_rb, out_rb, _ = _run_cmd(["bluetoothctl", "show"])
        powered = "powered: yes" in out_rb.lower()
        return {
            "applied": bool(ok_set),
            "transport": "bluetoothctl",
            "verified_state": {"powered": powered},
            "read_back_match": bool(ok_set and ok_rb and powered == en),
            "undo_action": {"control_id": "net.bluetooth.set", "params": {"enabled": not en}},
            "spoken_reply": f"Bluetooth {'enabled' if en else 'disabled'}.",
            **({"error": err_set} if not ok_set else {}),
        }

    # 10. Workspace & Agent Lifecycle (`workspace.switch`, `agent.*`)
    if cid == "workspace.switch":
        prev_ws: Optional[int] = None
        ok_pre, out_pre, _ = _run_cmd(["hyprctl", "-j", "activeworkspace"])
        if ok_pre and out_pre:
            try:
                pre_doc = json.loads(out_pre)
                if isinstance(pre_doc, dict) and isinstance(pre_doc.get("id"), int):
                    prev_ws = int(pre_doc["id"])
            except ValueError:
                prev_ws = None

        target_ws = params.get("workspace")
        if target_ws is not None and str(target_ws).strip().isdigit():
            ws_arg = str(int(str(target_ws).strip()))
            ok_sw, _, err_sw = _run_cmd(["hyprctl", "dispatch", "workspace", ws_arg])
            ok_rb, out_rb, _ = _run_cmd(["hyprctl", "-j", "activeworkspace"])
            got_ws: Optional[int] = None
            if ok_rb and out_rb:
                try:
                    rb_doc = json.loads(out_rb)
                    if isinstance(rb_doc, dict) and isinstance(rb_doc.get("id"), int):
                        got_ws = int(rb_doc["id"])
                except ValueError:
                    got_ws = None
            match = bool(ok_sw and (got_ws == int(ws_arg) if got_ws is not None else True))
            return {
                "applied": bool(ok_sw),
                "transport": "hyprctl",
                "verified_state": {"workspace": got_ws if got_ws is not None else int(ws_arg)},
                "read_back_match": match,
                **(
                    {"undo_action": {"control_id": "workspace.switch", "params": {"workspace": prev_ws}}}
                    if prev_ws is not None and prev_ws != int(ws_arg)
                    else {}
                ),
                "spoken_reply": f"Switched to workspace {got_ws if got_ws is not None else ws_arg}." if ok_sw else "Unable to switch workspace.",
                **({"error": err_sw} if not ok_sw else {}),
            }

        delta = int(params.get("delta", 1))
        rel_arg = "e+1" if delta >= 0 else "e-1"
        ok_sw, _, err_sw = _run_cmd(["hyprctl", "dispatch", "workspace", rel_arg])
        if not ok_sw:
            fallback_arg = "+1" if delta >= 0 else "-1"
            ok_sw, _, err_sw = _run_cmd(["hyprctl", "dispatch", "workspace", fallback_arg])
        ok_rb, out_rb, _ = _run_cmd(["hyprctl", "-j", "activeworkspace"])
        got_ws = None
        if ok_rb and out_rb:
            try:
                rb_doc = json.loads(out_rb)
                if isinstance(rb_doc, dict) and isinstance(rb_doc.get("id"), int):
                    got_ws = int(rb_doc["id"])
            except ValueError:
                got_ws = None
        return {
            "applied": bool(ok_sw),
            "transport": "hyprctl",
            "verified_state": {"workspace": got_ws, "delta": delta},
            "read_back_match": bool(ok_sw),
            **(
                {"undo_action": {"control_id": "workspace.switch", "params": {"workspace": prev_ws}}}
                if prev_ws is not None and (got_ws is None or got_ws != prev_ws)
                else {}
            ),
            "spoken_reply": (
                f"Switched to workspace {got_ws}."
                if (ok_sw and got_ws is not None)
                else ("Switched to next workspace." if delta >= 0 else "Switched to previous workspace.")
            ),
            **({"error": err_sw} if not ok_sw else {}),
        }

    if cid == "agent.pause":
        if daemon is not None and callable(getattr(daemon, "_handle_pause", None)):
            daemon._handle_pause("Paused by user")
            return {
                "applied": True,
                "transport": "awdive-daemon",
                "verified_state": {"paused": True},
                "read_back_match": True,
                "undo_action": {"control_id": "agent.resume", "params": {}},
                "spoken_reply": "Paused.",
            }
        if engine is not None and callable(getattr(engine, "pause_for_takeover", None)):
            engine.pause_for_takeover("Paused by user")
            return {
                "applied": True,
                "transport": "awdive-engine",
                "verified_state": {"paused": True},
                "read_back_match": True,
                "undo_action": {"control_id": "agent.resume", "params": {}},
                "spoken_reply": "Paused.",
            }
        return {"applied": False, "transport": "awdive-agent", "verified_state": {}, "read_back_match": False, "error": "agent unavailable"}

    if cid == "agent.resume":
        if daemon is not None and callable(getattr(daemon, "_handle_resume", None)):
            daemon._handle_resume()
            return {
                "applied": True,
                "transport": "awdive-daemon",
                "verified_state": {"paused": False},
                "read_back_match": True,
                "spoken_reply": "Resuming.",
            }
        if engine is not None and callable(getattr(engine, "resume_after_takeover", None)):
            engine.resume_after_takeover()
            return {
                "applied": True,
                "transport": "awdive-engine",
                "verified_state": {"paused": False},
                "read_back_match": True,
                "spoken_reply": "Resuming.",
            }
        return {"applied": False, "transport": "awdive-agent", "verified_state": {}, "read_back_match": False, "error": "agent unavailable"}

    if cid == "agent.stop":
        if daemon is not None and callable(getattr(daemon, "_handle_stop", None)):
            daemon._handle_stop(reason="Stopped by user")
            return {
                "applied": True,
                "transport": "awdive-daemon",
                "verified_state": {"active": False},
                "read_back_match": True,
                "spoken_reply": "Stopped.",
            }
        if engine is not None and callable(getattr(engine, "stop", None)):
            engine.stop(reason="Stopped by user")
            return {
                "applied": True,
                "transport": "awdive-engine",
                "verified_state": {"active": False},
                "read_back_match": True,
                "spoken_reply": "Stopped.",
            }
        return {"applied": False, "transport": "awdive-agent", "verified_state": {}, "read_back_match": False, "error": "agent unavailable"}

    # 11. Power & Services (`power.*`, `service.*`)
    if cid == "power.lock":
        ok_l, _, err_l = _run_cmd(["loginctl", "lock-session"])
        return {
            "applied": bool(ok_l),
            "transport": "loginctl",
            "verified_state": {"locked": ok_l},
            "read_back_match": bool(ok_l),
            "spoken_reply": "Screen locked." if ok_l else "Unable to lock screen.",
            **({"error": err_l} if not ok_l else {}),
        }
    if cid in ("power.sleep", "power.reboot", "power.poweroff"):
        verb = {"power.sleep": "suspend", "power.reboot": "reboot", "power.poweroff": "poweroff"}[cid]
        ok_p, _, err_p = _run_cmd(["systemctl", verb])
        return {
            "applied": bool(ok_p),
            "transport": "systemctl",
            "verified_state": {"op": verb, "triggered": ok_p},
            "read_back_match": bool(ok_p),
            "spoken_reply": f"Initiating {verb}.",
            **({"error": err_p} if not ok_p else {}),
        }
    if cid in ("service.start", "service.stop", "service.restart"):
        verb = cid.split(".", 1)[1]
        svc = str(params.get("service") or "").strip().replace(" ", "-")
        if not svc:
            return {"applied": False, "verified_state": {}, "read_back_match": False, "error": "service name required"}
        unit = svc if svc.endswith(".service") else f"{svc}.service"
        ok_s, _, err_s = _run_cmd(["systemctl", "--user", verb, unit])
        ok_rb, out_rb, _ = _run_cmd(["systemctl", "--user", "is-active", unit])
        want_active = verb in ("start", "restart")
        is_active = out_rb.strip().lower() == "active"
        return {
            "applied": bool(ok_s),
            "transport": "systemctl-user",
            "verified_state": {"service": unit, "active_state": out_rb.strip()},
            "read_back_match": bool(ok_s and (is_active == want_active if verb in ("start", "stop", "restart") else ok_rb)),
            "spoken_reply": f"Service {svc} {verb}ed.",
            **({"error": err_s} if not ok_s else {}),
        }

    return {
        "applied": False,
        "transport": "unknown",
        "verified_state": {},
        "read_back_match": False,
        "error": f"unsupported os_control: {cid}",
    }


def execute_os_control(
    act_or_control_id: Any,
    params: Optional[Mapping[str, Any]] = None,
    *,
    engine: Any = None,
    daemon: Any = None,
    os_tier: Optional[str] = None,
    confirmations_enabled: Optional[bool] = None,
    executor: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Evaluate 4-tier safety policy, apply OS control, verify via read-back, and emit `aither.os_control.v1`."""
    t0 = time.monotonic()
    if isinstance(act_or_control_id, Mapping):
        act = dict(act_or_control_id)
        cid = str(act.get("control_id") or "").strip().lower()
        p = dict(act.get("params") or {})
        if params:
            p.update(dict(params))
    else:
        cid = str(act_or_control_id or "").strip().lower()
        p = dict(params or {})
        act = {"type": "os_control", "control_id": cid, "params": p}

    resolved_tier = str(
        os_tier
        or act.get("os_tier")
        or (getattr(daemon, "theme", {}) or {}).get("ui_shell")
        or model_router.read_os_tier()
    ).strip().lower()
    canon_tier = model_router.normalize_os_tier(resolved_tier)

    if confirmations_enabled is None:
        cfg_ref = getattr(daemon, "cfg", None) or getattr(engine, "cfg", None) or {}
        conf_on = bool(cfg_ref.get("require_confirm_high_risk", True))
    else:
        conf_on = bool(confirmations_enabled)

    verdict = safety_gate.evaluate_action(
        act,
        os_tier=resolved_tier,
        confirmations_enabled=conf_on,
    )
    receipt_id = f"rcpt-{secrets.token_hex(5)}"

    human_action = describe_os_control(cid, p)
    tier_label = format_os_tier_label(canon_tier)

    if verdict.decision != "allow":
        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
        spoken = (
            f"Not allowed in {tier_label}: {human_action} is restricted in this mode."
            if verdict.decision == "deny"
            else f"Confirm to {human_action[0].lower() + human_action[1:] if human_action else cid}?"
        )
        return {
            "ok": False,
            "schema": OS_CONTROL_SCHEMA,
            "control_id": cid,
            "params": p,
            "os_tier": canon_tier,
            "decision": verdict.decision,
            "rule": verdict.rule,
            "reason": verdict.reason,
            "action_summary": human_action,
            "needs_confirmation": verdict.decision == "confirm",
            "applied": False,
            "verified_state": {},
            "read_back_match": False,
            "receipt_id": receipt_id,
            "spoken_reply": spoken,
            "latency_ms": latency_ms,
        }

    try:
        if callable(executor):
            tx = dict(executor(cid, p) or {})
        else:
            tx = _default_transport(cid, p, engine=engine, daemon=daemon)
    except Exception as exc:
        tx = {"applied": False, "verified_state": {}, "read_back_match": False, "error": str(exc)}

    applied = bool(tx.get("applied", False))
    read_back_match = bool(tx.get("read_back_match", False))
    verified_state = dict(tx.get("verified_state") or {}) if isinstance(tx.get("verified_state"), Mapping) else {}
    if "spoken_reply" in tx and tx["spoken_reply"] is not None:
        spoken_reply = str(tx["spoken_reply"])
    else:
        spoken_reply = f"{human_action} completed." if applied else f"Could not {human_action[0].lower() + human_action[1:] if human_action else cid}."
    latency_ms = round((time.monotonic() - t0) * 1000.0, 2)

    out: Dict[str, Any] = {
        "ok": bool(applied and read_back_match),
        "schema": OS_CONTROL_SCHEMA,
        "control_id": cid,
        "params": p,
        "os_tier": canon_tier,
        "decision": "allow",
        "rule": verdict.rule,
        "action_summary": human_action,
        "applied": applied,
        "transport": str(tx.get("transport") or ("executor" if callable(executor) else "default")),
        "verified_state": verified_state,
        "read_back_match": read_back_match,
        "receipt_id": receipt_id,
        "spoken_reply": spoken_reply,
        "latency_ms": latency_ms,
    }
    if tx.get("error"):
        out["error"] = str(tx["error"])

    if applied and cid != "os.undo":
        rec = dict(out)
        if isinstance(tx.get("undo_action"), dict):
            rec["undo_action"] = tx["undo_action"]
        _record_receipt(rec)

    return out


def get_os_control_state(
    *,
    engine: Any = None,
    daemon: Any = None,
) -> Dict[str, Any]:
    """Read current live/fallback OS control state snapshot (`aither.os_control.v1`)."""
    os_tier = model_router.read_os_tier()
    desk_doc = _read_json_file(DESKTOP_CFG_PATH)
    state_doc = _read_json_file(_state_fallback_path())
    model_route = (
        engine.get_model_route()
        if (engine is not None and callable(getattr(engine, "get_model_route", None)))
        else {}
    )
    cm = getattr(daemon, "context_mgr", None) if daemon is not None else getattr(engine, "context_mgr", None)
    pins = cm.get_pins() if (cm is not None and callable(getattr(cm, "get_pins", None))) else {}
    return {
        "ok": True,
        "schema": OS_CONTROL_SCHEMA,
        "os_tier": os_tier,
        "layout_mode": str(desk_doc.get("layout_mode") or "command"),
        "ui_shell": str(desk_doc.get("ui_shell") or ("hearth" if os_tier == "homeos" else os_tier)),
        "persisted_controls": state_doc,
        "model_route": model_route,
        "context_pins": pins,
        "latest_receipt": latest_receipt(),
    }


__all__ = [
    "OS_CONTROL_SCHEMA",
    "describe_os_control",
    "execute_os_control",
    "format_os_tier_label",
    "get_os_control_state",
    "latest_receipt",
    "parse_os_control",
]
