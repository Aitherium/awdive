"""Zero-dependency native MCP (Model Context Protocol) JSON-RPC 2.0 server for awdive.

Supports both:
  - stdio transport (`serve_stdio`) for aw-hub, Antigravity, Claude Code, Codex, and Cursor
  - Streamable HTTP transport (`serve_http`) on loopback with constant-time Bearer auth
    via `AWDIVE_MCP_TOKEN` (>=32 printable ASCII characters, no spaces).

All 7 exposed tools route through the live awdive daemon (Unix socket with HTTP :9452
fallback) so every action passes through the same safety gate and mode controls.

MIT License Attribution:
  MCP server architecture, tool surface inspiration, and constant-time Bearer token
  Streamable HTTP authentication pattern adapted from walidboulanouar/freefall (MIT License).
"""
from __future__ import annotations

import hmac
import json
import os
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, TextIO, Tuple

from . import __version__
from .config import HTTP_HOST, HTTP_PORT, SOCK_PATH

MCP_PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
DEFAULT_MCP_HTTP_HOST = "127.0.0.1"
DEFAULT_MCP_HTTP_PORT = 9453
TOKEN_ENV_VAR = "AWDIVE_MCP_TOKEN"
MIN_TOKEN_LEN = 32
MAX_IPC_BYTES = 16 << 20  # 16 MiB (accommodates full base64 JPEG frames)

VALID_RUN_MODES = ("drive", "background", "guide", "dry-run")

# JSON-RPC 2.0 standard error codes
ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603

TOOLS_SPEC: List[Dict[str, Any]] = [
    {
        "name": "awdive_observe",
        "description": (
            "Capture or return the latest screen frame summary, base64 JPEG image, "
            "active window metadata, AT-SPI #N interactive element list, and daemon status."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_image": {
                    "type": "boolean",
                    "description": "Include base64 JPEG image content block (default true).",
                    "default": True,
                },
                "fresh": {
                    "type": "boolean",
                    "description": "Force a fresh screen capture instead of cached stream frame.",
                    "default": False,
                },
                "max_elements": {
                    "type": "integer",
                    "description": "Maximum number of AT-SPI #N elements to return (default 50).",
                    "minimum": 0,
                    "maximum": 200,
                    "default": 50,
                },
                "include_context": {
                    "type": "boolean",
                    "description": "Include bounded aither.context.v1 summary (default true).",
                    "default": True,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "awdive_run",
        "description": (
            "Start a desktop task through the awdive daemon safety gate in drive, "
            "background (pointer-free AT-SPI), guide (visual-only), or dry-run mode."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "goal": {
                    "type": "string",
                    "description": "Natural-language task goal for awdive to perform.",
                    "minLength": 1,
                },
                "mode": {
                    "type": "string",
                    "enum": list(VALID_RUN_MODES),
                    "description": "Execution mode: drive, background, guide, or dry-run.",
                    "default": "drive",
                },
                "sandbox": {
                    "type": "boolean",
                    "description": "Run inside an isolated off-screen Wayland sandbox.",
                    "default": False,
                },
                "context": {
                    "type": "object",
                    "description": "Optional bounded aither.context.v1 context payload.",
                },
            },
            "required": ["goal"],
            "additionalProperties": False,
        },
    },
    {
        "name": "awdive_guide",
        "description": (
            "Run visual-only Guide/Tutor mode that highlights UI targets with "
            "click-through on-screen annotations without taking over mouse or keyboard."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "goal": {
                    "type": "string",
                    "description": "Question or UI target to highlight on screen.",
                    "minLength": 1,
                },
                "context": {
                    "type": "object",
                    "description": "Optional bounded aither.context.v1 context payload.",
                },
            },
            "required": ["goal"],
            "additionalProperties": False,
        },
    },
    {
        "name": "awdive_annotate",
        "description": (
            "Draw click-through on-screen overlay shapes (circle, box, arrow, text) "
            "using normalized 0..1000 or logical coordinates."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "shapes": {
                    "type": "array",
                    "description": "List of overlay shape objects (kind, x/y or lx/ly, label, color).",
                    "items": {
                        "type": "object",
                        "properties": {
                            "kind": {"type": "string", "enum": ["circle", "box", "arrow", "text"]},
                            "x": {"type": "number"},
                            "y": {"type": "number"},
                            "x2": {"type": "number"},
                            "y2": {"type": "number"},
                            "lx": {"type": "number"},
                            "ly": {"type": "number"},
                            "lx2": {"type": "number"},
                            "ly2": {"type": "number"},
                            "r": {"type": "number"},
                            "w": {"type": "number"},
                            "h": {"type": "number"},
                            "label": {"type": "string"},
                            "text": {"type": "string"},
                            "color": {"type": "string"},
                        },
                    },
                },
            },
            "required": ["shapes"],
            "additionalProperties": False,
        },
    },
    {
        "name": "awdive_instant",
        "description": (
            "Run a 0-ms deterministic instant desktop command (e.g. 'scroll down', "
            "'next tab', 'undo', 'press Ctrl+f') through the safety gate without invoking an LLM."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "Instant command phrase to match and execute.",
                    "minLength": 1,
                },
                "dry_run": {
                    "type": "boolean",
                    "description": "Evaluate grammar and safety gate without injecting input.",
                    "default": False,
                },
                "context": {
                    "type": "object",
                    "description": "Optional bounded aither.context.v1 context payload.",
                },
            },
            "required": ["command"],
            "additionalProperties": False,
        },
    },
    {
        "name": "awdive_stop",
        "description": (
            "Stop any active awdive run, reset the Hyprland takeover submap, and "
            "optionally clear on-screen overlay annotations."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "clear_annotations": {
                    "type": "boolean",
                    "description": "Also clear on-screen overlay shapes after stopping.",
                    "default": False,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "awdive_context",
        "description": (
            "Manage bounded computer-use ContextEnvelope v1 (`aither.context.v1`): "
            "get envelope, pin/freeze focus, reset session context, inspect ActionLedger, or rollback latest action."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {
                    "type": "string",
                    "enum": ["get", "pin", "reset", "ledger", "rollback"],
                    "description": "Context operation: get, pin, reset, ledger, or rollback.",
                    "default": "get",
                },
                "fresh": {"type": "boolean", "default": False},
                "goal": {"type": "string"},
                "max_tokens": {"type": "integer", "minimum": 180, "maximum": 4000},
                "window": {"type": "string"},
                "note": {"type": "string"},
                "notes": {"type": "array", "items": {"type": "string"}},
                "file": {"type": "string"},
                "files": {"type": "array", "items": {"type": "string"}},
                "frozen": {"type": "boolean"},
                "clear": {"type": "boolean"},
                "active": {"type": "boolean"},
                "clear_pins": {"type": "boolean"},
                "clear_ledger": {"type": "boolean"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 64},
            },
            "additionalProperties": False,
        },
    },
]


def validate_mcp_token(token: Optional[str] = None) -> str:
    """Validate Bearer token for Streamable HTTP transport.

    Enforces >=32 printable ASCII characters with no whitespace characters.
    Raises ValueError when missing or weak so HTTP transport fails closed.
    """
    raw = os.environ.get(TOKEN_ENV_VAR, "") if token is None else token
    if (
        not isinstance(raw, str)
        or len(raw) < MIN_TOKEN_LEN
        or not raw.isascii()
        or not raw.isprintable()
        or any(ch.isspace() for ch in raw)
    ):
        raise ValueError(
            f"Set {TOKEN_ENV_VAR} to a random token "
            f"({MIN_TOKEN_LEN}+ printable ASCII characters, no spaces)"
        )
    return raw


def check_bearer_authorization(auth_headers: Iterable[str], expected_token: str) -> bool:
    """Constant-time check that exactly one Authorization header matches 'Bearer <token>'."""
    values = [str(v) for v in auth_headers if v is not None]
    if len(values) != 1:
        return False
    expected = ("Bearer " + expected_token).encode("ascii")
    try:
        supplied = values[0].encode("ascii")
    except UnicodeEncodeError:
        return False
    return hmac.compare_digest(supplied, expected)


class DaemonBridge:
    """Routes MCP tool requests to the live awdive daemon via Unix socket or HTTP :9452."""

    def __init__(
        self,
        *,
        sock_path: Path = SOCK_PATH,
        http_host: str = HTTP_HOST,
        http_port: int = HTTP_PORT,
        timeout: float = 15.0,
    ) -> None:
        self.sock_path = Path(sock_path)
        self.http_host = str(http_host)
        self.http_port = int(http_port)
        self.timeout = float(timeout)

    def _call_unix(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(str(self.sock_path))
            sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            chunks: List[bytes] = []
            total = 0
            while total < MAX_IPC_BYTES:
                buf = sock.recv(65536)
                if not buf:
                    break
                chunks.append(buf)
                total += len(buf)
                if b"\n" in buf:
                    break
            raw = b"".join(chunks).decode("utf-8", errors="ignore").strip()
            if not raw:
                return {"ok": False, "error": "empty daemon reply"}
            line = raw.splitlines()[0]
            data = json.loads(line)
            return data if isinstance(data, dict) else {"ok": True, "result": data}
        finally:
            sock.close()

    def _call_http(self, action: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        base = f"http://{self.http_host}:{self.http_port}"
        http_get_routes = {
            "observe": "/observe",
            "status": "/status",
            "health": "/health",
            "telemetry": "/telemetry",
            "context": "/context",
            "ledger": "/ledger",
            "usage": "/usage",
            "quotas": "/quotas",
            "os_control_state": "/os-control/state",
            "swarm_status": "/swarm/status",
        }
        http_post_routes = {
            "context_pin": "/context/pin",
            "context_reset": "/context/reset",
            "os_control": "/os-control",
            "swarm_triage": "/swarm/triage",
        }
        if action in http_get_routes:
            qs_items = {
                k: ("1" if v is True else "0" if v is False else str(v))
                for k, v in payload.items()
                if k != "action" and v is not None
            }
            qs = urllib.parse.urlencode(qs_items)
            url = f"{base}{http_get_routes[action]}" + (f"?{qs}" if qs else "")
            req = urllib.request.Request(url, method="GET")
        else:
            path_part = http_post_routes.get(action, f"/{action}")
            url = f"{base}{path_part}"
            body = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read(MAX_IPC_BYTES).decode("utf-8", errors="ignore").strip()
        except urllib.error.HTTPError as exc:
            raw = exc.read(MAX_IPC_BYTES).decode("utf-8", errors="ignore").strip()
            if raw:
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        return parsed
                except ValueError:
                    pass
            return {"ok": False, "error": f"daemon HTTP {exc.code}: {exc.reason}"}
        if not raw:
            return {"ok": False, "error": "empty daemon HTTP reply"}
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"ok": True, "result": parsed}

    def call(self, action: str, **params: Any) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"action": action}
        for k, v in params.items():
            if v is not None:
                payload[k] = v

        unix_err: Optional[Exception] = None
        if self.sock_path.exists():
            try:
                return self._call_unix(payload)
            except (OSError, ValueError) as exc:
                unix_err = exc

        try:
            return self._call_http(action, payload)
        except Exception as http_err:
            detail = f"unix={unix_err}; http={http_err}" if unix_err else str(http_err)
            return {
                "ok": False,
                "error": f"awdive daemon unreachable ({detail}). Start with: awdive daemon",
            }


def _json_text_content(obj: Any) -> Dict[str, Any]:
    return {"type": "text", "text": json.dumps(obj, ensure_ascii=False)}


class AwdiveMCPServer:
    """Protocol handler for MCP JSON-RPC 2.0 requests backed by a DaemonBridge."""

    def __init__(self, bridge: Optional[Any] = None) -> None:
        self.bridge = bridge if bridge is not None else DaemonBridge()
        self.initialized = False

    def _call_bridge(self, action: str, **params: Any) -> Dict[str, Any]:
        res = self.bridge.call(action, **params)
        if not isinstance(res, dict):
            return {"ok": True, "result": res}
        return res

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        args = arguments if isinstance(arguments, dict) else {}

        if name == "awdive_observe":
            include_image = bool(args.get("include_image", True))
            fresh = bool(args.get("fresh", False))
            include_context = bool(args.get("include_context", True))
            max_elements = args.get("max_elements", 50)
            try:
                max_el = max(0, min(200, int(max_elements)))
            except (TypeError, ValueError):
                max_el = 50
            data = dict(
                self._call_bridge(
                    "observe",
                    include_image=include_image,
                    fresh=fresh,
                    max_elements=max_el,
                    include_context=include_context,
                )
            )
            if not data.get("ok", True):
                return {"content": [_json_text_content(data)], "isError": True}

            b64_jpeg = str(
                data.pop("b64_jpeg", "")
                or data.pop("jpeg", "")
                or data.pop("image_b64", "")
                or ""
            ).strip()
            content: List[Dict[str, Any]] = [_json_text_content(data)]
            if include_image and b64_jpeg:
                content.append(
                    {
                        "type": "image",
                        "data": b64_jpeg,
                        "mimeType": "image/jpeg",
                    }
                )
            return {"content": content, "isError": False}

        if name == "awdive_run":
            goal = str(args.get("goal") or "").strip()
            if not goal:
                return {
                    "content": [_json_text_content({"ok": False, "error": "goal is required"})],
                    "isError": True,
                }
            mode = str(args.get("mode") or "drive").strip().lower()
            if mode not in VALID_RUN_MODES:
                return {
                    "content": [
                        _json_text_content(
                            {
                                "ok": False,
                                "error": f"invalid mode '{mode}'; expected one of {list(VALID_RUN_MODES)}",
                            }
                        )
                    ],
                    "isError": True,
                }
            sandbox = bool(args.get("sandbox", False))
            dry_run = mode == "dry-run"
            ext_ctx = args.get("context") if isinstance(args.get("context"), dict) else None
            res = self._call_bridge(
                "run",
                goal=goal,
                mode=mode,
                sandbox=sandbox,
                dry_run=dry_run if dry_run else None,
                context=ext_ctx,
            )
            return {"content": [_json_text_content(res)], "isError": not bool(res.get("ok", False))}

        if name == "awdive_guide":
            goal = str(args.get("goal") or "").strip()
            if not goal:
                return {
                    "content": [_json_text_content({"ok": False, "error": "goal is required"})],
                    "isError": True,
                }
            ext_ctx = args.get("context") if isinstance(args.get("context"), dict) else None
            res = self._call_bridge("guide", goal=goal, context=ext_ctx)
            return {"content": [_json_text_content(res)], "isError": not bool(res.get("ok", False))}

        if name == "awdive_annotate":
            shapes = args.get("shapes")
            if not isinstance(shapes, list):
                return {
                    "content": [_json_text_content({"ok": False, "error": "shapes must be a list"})],
                    "isError": True,
                }
            res = self._call_bridge("annotate", shapes=shapes)
            return {"content": [_json_text_content(res)], "isError": not bool(res.get("ok", False))}

        if name == "awdive_instant":
            command = str(args.get("command") or "").strip()
            if not command:
                return {
                    "content": [_json_text_content({"ok": False, "error": "command is required"})],
                    "isError": True,
                }
            dry_run = bool(args.get("dry_run", False))
            ext_ctx = args.get("context") if isinstance(args.get("context"), dict) else None
            res = self._call_bridge(
                "instant",
                command=command,
                dry_run=dry_run if dry_run else None,
                context=ext_ctx,
            )
            is_err = not bool(res.get("ok", False)) or str(res.get("decision") or res.get("verdict") or "").lower() == "deny"
            return {"content": [_json_text_content(res)], "isError": is_err}

        if name == "awdive_stop":
            clear_annotations = bool(args.get("clear_annotations", False))
            res = self._call_bridge("stop", clear_annotations=clear_annotations)
            if clear_annotations and res.get("ok") and not res.get("annotations_cleared"):
                clr = self._call_bridge("clear")
                res = {**res, "annotations_cleared": bool(clr.get("ok", False))}
            return {"content": [_json_text_content(res)], "isError": not bool(res.get("ok", False))}

        if name == "awdive_context":
            op = str(args.get("op") or "get").strip().lower()
            op_map = {
                "get": "context",
                "pin": "context_pin",
                "reset": "context_reset",
                "ledger": "ledger",
                "rollback": "rollback",
            }
            if op not in op_map:
                return {
                    "content": [_json_text_content({"ok": False, "error": f"invalid context op '{op}'"})],
                    "isError": True,
                }
            call_params = {k: v for k, v in args.items() if k != "op" and v is not None}
            res = self._call_bridge(op_map[op], **call_params)
            return {"content": [_json_text_content(res)], "isError": not bool(res.get("ok", False))}

        raise KeyError(f"Unknown tool: {name}")

    @staticmethod
    def _error_response(req_id: Any, code: int, message: str, data: Any = None) -> Dict[str, Any]:
        err: Dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        return {"jsonrpc": "2.0", "id": req_id, "error": err}

    def handle_message(self, msg: Any) -> Optional[Dict[str, Any]]:
        """Process a single parsed JSON-RPC 2.0 message. Returns None for notifications."""
        if not isinstance(msg, dict):
            return self._error_response(None, ERR_INVALID_REQUEST, "Invalid Request: expected JSON object")

        if msg.get("jsonrpc") != "2.0":
            return self._error_response(
                msg.get("id"),
                ERR_INVALID_REQUEST,
                "Invalid Request: jsonrpc must be '2.0'",
            )

        method = msg.get("method")
        has_id = "id" in msg
        req_id = msg.get("id")

        if not isinstance(method, str) or not method:
            return self._error_response(req_id, ERR_INVALID_REQUEST, "Invalid Request: method required")

        params = msg.get("params")
        if params is None:
            params = {}
        elif not isinstance(params, dict):
            if not has_id:
                return None
            return self._error_response(req_id, ERR_INVALID_PARAMS, "Invalid params: expected object")

        # Notifications (no id) never return a JSON-RPC response
        if method == "notifications/initialized":
            self.initialized = True
            return None
        if method.startswith("notifications/") and not has_id:
            return None

        if method == "initialize":
            client_ver = str(params.get("protocolVersion") or "").strip()
            proto_ver = client_ver if client_ver in SUPPORTED_PROTOCOL_VERSIONS else MCP_PROTOCOL_VERSION
            result = {
                "protocolVersion": proto_ver,
                "capabilities": {
                    "tools": {"listChanged": False},
                },
                "serverInfo": {
                    "name": "awdive",
                    "version": __version__,
                },
            }
            return {"jsonrpc": "2.0", "id": req_id, "result": result} if has_id else None

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}} if has_id else None

        if method == "tools/list":
            result = {"tools": TOOLS_SPEC}
            return {"jsonrpc": "2.0", "id": req_id, "result": result} if has_id else None

        if method == "tools/call":
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                return (
                    self._error_response(req_id, ERR_INVALID_PARAMS, "tools/call requires string 'name'")
                    if has_id
                    else None
                )
            tool_args = params.get("arguments")
            if tool_args is not None and not isinstance(tool_args, dict):
                return (
                    self._error_response(req_id, ERR_INVALID_PARAMS, "tools/call 'arguments' must be an object")
                    if has_id
                    else None
                )
            try:
                result = self.call_tool(tool_name, tool_args)
            except KeyError as exc:
                return (
                    self._error_response(req_id, ERR_INVALID_PARAMS, str(exc))
                    if has_id
                    else None
                )
            except Exception as exc:
                return (
                    self._error_response(req_id, ERR_INTERNAL, f"tool execution failed: {exc}")
                    if has_id
                    else None
                )
            return {"jsonrpc": "2.0", "id": req_id, "result": result} if has_id else None

        if not has_id:
            return None
        return self._error_response(req_id, ERR_METHOD_NOT_FOUND, f"Method not found: {method}")

    def handle_payload(self, payload: Any) -> Optional[Any]:
        """Handle a single JSON-RPC object or a JSON-RPC batch array."""
        if isinstance(payload, list):
            if not payload:
                return self._error_response(None, ERR_INVALID_REQUEST, "Empty JSON-RPC batch")
            responses = []
            for item in payload:
                resp = self.handle_message(item)
                if resp is not None:
                    responses.append(resp)
            return responses if responses else None
        return self.handle_message(payload)


def serve_stdio(
    *,
    bridge: Optional[Any] = None,
    stdin: Optional[TextIO] = None,
    stdout: Optional[TextIO] = None,
) -> int:
    """Run newline-delimited JSON-RPC 2.0 MCP server over stdin/stdout."""
    server = AwdiveMCPServer(bridge=bridge)
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout

    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            resp: Any = server._error_response(None, ERR_PARSE, f"Parse error: {exc.msg}")
        else:
            resp = server.handle_payload(payload)
        if resp is not None:
            out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out_stream.flush()
    return 0


def create_http_server(
    host: str = DEFAULT_MCP_HTTP_HOST,
    port: int = DEFAULT_MCP_HTTP_PORT,
    *,
    bridge: Optional[Any] = None,
    token: Optional[str] = None,
) -> ThreadingHTTPServer:
    """Create an authenticated Streamable HTTP MCP server bound to loopback."""
    clean_host = str(host or DEFAULT_MCP_HTTP_HOST).strip()
    if clean_host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("awdive MCP HTTP server requires a loopback host (127.0.0.1, localhost, or ::1)")

    expected_token = validate_mcp_token(token)
    mcp_server = AwdiveMCPServer(bridge=bridge)

    class MCPHTTPHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

        def _send_json(self, code: int, obj: Any, extra_headers: Optional[Dict[str, str]] = None) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("MCP-Protocol-Version", MCP_PROTOCOL_VERSION)
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_empty(self, code: int, extra_headers: Optional[Dict[str, str]] = None) -> None:
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.send_header("MCP-Protocol-Version", MCP_PROTOCOL_VERSION)
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()

        def _require_auth(self) -> bool:
            auth_values = self.headers.get_all("Authorization") or []
            if not check_bearer_authorization(auth_values, expected_token):
                self._send_json(
                    401,
                    {"error": "unauthorized"},
                    extra_headers={"WWW-Authenticate": "Bearer"},
                )
                return False
            return True

        def do_GET(self) -> None:
            if not self._require_auth():
                return
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            if path == "/health":
                self._send_json(
                    200,
                    {"ok": True, "service": "awdive-mcp", "version": __version__},
                )
                return
            # Streamable HTTP spec allows 405 when server-initiated SSE streams are not offered
            self._send_empty(405, extra_headers={"Allow": "POST, DELETE"})

        def do_DELETE(self) -> None:
            if not self._require_auth():
                return
            self._send_empty(204)

        def do_POST(self) -> None:
            if not self._require_auth():
                return
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            if path not in ("/", "/mcp"):
                self._send_json(404, {"error": f"not found: {path}"})
                return
            try:
                content_len = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(400, mcp_server._error_response(None, ERR_PARSE, "Invalid Content-Length"))
                return
            if content_len < 0 or content_len > MAX_IPC_BYTES:
                self._send_json(413, {"error": "request body too large"})
                return
            raw = self.rfile.read(content_len) if content_len > 0 else b""
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send_json(
                    400,
                    mcp_server._error_response(None, ERR_PARSE, f"Parse error: {exc}"),
                )
                return
            resp = mcp_server.handle_payload(payload)
            if resp is None:
                self._send_empty(202)
                return
            self._send_json(200, resp)

    return ThreadingHTTPServer((clean_host, int(port)), MCPHTTPHandler)


def serve_http(
    host: str = DEFAULT_MCP_HTTP_HOST,
    port: int = DEFAULT_MCP_HTTP_PORT,
    *,
    bridge: Optional[Any] = None,
    token: Optional[str] = None,
) -> int:
    """Start and block on the authenticated Streamable HTTP MCP server."""
    srv = create_http_server(host=host, port=port, bridge=bridge, token=token)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


__all__ = [
    "AwdiveMCPServer",
    "DaemonBridge",
    "DEFAULT_MCP_HTTP_HOST",
    "DEFAULT_MCP_HTTP_PORT",
    "MCP_PROTOCOL_VERSION",
    "MIN_TOKEN_LEN",
    "TOKEN_ENV_VAR",
    "TOOLS_SPEC",
    "VALID_RUN_MODES",
    "check_bearer_authorization",
    "create_http_server",
    "serve_http",
    "serve_stdio",
    "validate_mcp_token",
]
