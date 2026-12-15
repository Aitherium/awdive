"""Fast budgeted Chromium / Electron / AitherBrowser CDP interactive DOM collector.

Probes configured CDP endpoints (`AWDIVE_CDP_URL` or localhost ports 9222, 9223, 9229)
within a strict time budget (<=120 ms total), connects via a lightweight zero-dependency
RFC6455 WebSocket client, and evaluates a compact JS query to extract visible interactive
DOM elements mapped into normalized 0..1000 monitor coordinates:

    [{"role": str, "name": str, "x": int, "y": int, "w": int, "h": int, ...}, ...]

Always fails soft (returns [] in <40 ms) when the active window is not a browser/Electron
app, when no CDP port is listening, or on any timeout/protocol error.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import socket
import ssl
import struct
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Sequence, Tuple

DEFAULT_CDP_PORTS: Tuple[int, ...] = (9222, 9223, 9229)
DEFAULT_TIMEOUT_MS: float = 110.0
MAX_TIMEOUT_MS: float = 120.0
MAX_DOM_ELEMENTS: int = 45
_MAX_CHROME_TOP_PX: float = 240.0
_WS_GUID: str = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

# Browser & Electron app classes/titles eligible for CDP DOM inspection
_BROWSER_WINDOW_RE = re.compile(
    r"(?:"
    r"chrom(?:e|ium)|google-chrome|brave(?:-browser)?|vivaldi|microsoft-edge|msedge|"
    r"opera|thorium|ungoogled-chromium|aither[-_\s]?browser|awnix[-_\s]?browser|"
    r"browser|electron|code(?:-oss)?|vscodium|cursor|windsurf|obsidian|"
    r"discord|slack|spotify|notion|figma|element|signal|teams|telegram-web|"
    r"firefox|librewolf|zen(?:-browser)?|waterfox|epiphany|qutebrowser|webapp"
    r")",
    re.IGNORECASE,
)

# Common browser window title suffixes stripped when matching CDP page targets
_TITLE_SUFFIX_RE = re.compile(
    r"\s*(?:[-–—|]\s*(?:Chromium|Google Chrome|Brave|Vivaldi|Microsoft Edge|Opera|"
    r"AitherBrowser|Awnix Browser|Mozilla Firefox|Electron|Visual Studio Code))+\s*$",
    re.IGNORECASE,
)

# Interactive CSS selector executed via CDP Runtime.evaluate
INTERACTIVE_SELECTOR = (
    'a, button, input, textarea, select, '
    '[role="button"], [role="link"], [role="tab"], [contenteditable="true"]'
)


def _build_dom_extract_js(max_elements: int = MAX_DOM_ELEMENTS) -> str:
    cap = max(1, min(100, int(max_elements)))
    sel = json.dumps(INTERACTIVE_SELECTOR)
    return (
        "(() => {"
        "const vw = window.innerWidth || document.documentElement.clientWidth || 0;"
        "const vh = window.innerHeight || document.documentElement.clientHeight || 0;"
        "const ow = window.outerWidth || 0;"
        "const oh = window.outerHeight || 0;"
        "const dpr = window.devicePixelRatio || 1;"
        "const out = [];"
        "const seen = new Set();"
        f"const nodes = document.querySelectorAll({sel});"
        "for (let i = 0; i < nodes.length; i++) {"
        f"  if (out.length >= {cap}) break;"
        "  const el = nodes[i];"
        "  if (!el || el.disabled) continue;"
        "  const tag = (el.tagName || '').toLowerCase();"
        "  if (tag === 'input' && (el.type || '').toLowerCase() === 'hidden') continue;"
        "  const st = window.getComputedStyle(el);"
        "  if (!st || st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) continue;"
        "  const r = el.getBoundingClientRect();"
        "  if (!r || r.width < 4 || r.height < 4) continue;"
        "  if (r.right <= 0 || r.bottom <= 0 || (vw > 0 && r.left >= vw) || (vh > 0 && r.top >= vh)) continue;"
        "  let role = (el.getAttribute('role') || '').trim().toLowerCase();"
        "  if (!role) {"
        "    if (tag === 'a') role = 'link';"
        "    else if (tag === 'input') role = ((el.type || 'input').toLowerCase() === 'submit' ? 'button' : 'input');"
        "    else if (el.getAttribute('contenteditable') === 'true') role = 'textbox';"
        "    else role = tag || 'element';"
        "  }"
        "  let name = (el.getAttribute('aria-label') || el.innerText || el.textContent || "
        "    el.value || el.getAttribute('placeholder') || el.getAttribute('title') || el.getAttribute('name') || '');"
        "  name = String(name).replace(/\\s+/g, ' ').trim().slice(0, 48);"
        "  const x = Math.round(r.left), y = Math.round(r.top), w = Math.round(r.width), h = Math.round(r.height);"
        "  const key = role + '|' + name + '|' + x + ',' + y + ',' + w + ',' + h;"
        "  if (seen.has(key)) continue;"
        "  seen.add(key);"
        "  out.push({role, tag, name, x, y, w, h});"
        "}"
        "return {vw, vh, ow, oh, dpr, elements: out};"
        "})()"
    )


def is_browser_window(active_window: Optional[Dict[str, Any]]) -> bool:
    """Return True if the active Hyprland window appears to be a browser or Electron app."""
    if not isinstance(active_window, dict) or not active_window:
        return False
    hay = " ".join(
        str(active_window.get(k) or "")
        for k in ("class", "initialClass", "title", "initialTitle")
    ).strip()
    if not hay:
        return False
    return bool(_BROWSER_WINDOW_RE.search(hay))


def _normalize_cdp_base(url: str) -> str:
    raw = str(url or "").strip().rstrip("/")
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"http://{raw}"
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme in ("ws", "wss"):
        scheme = "https" if parsed.scheme == "wss" else "http"
        return f"{scheme}://{parsed.netloc}"
    return f"{parsed.scheme}://{parsed.netloc}"


def _resolve_cdp_bases(
    cdp_url: Optional[str] = None,
    ports: Sequence[int] = DEFAULT_CDP_PORTS,
) -> List[str]:
    bases: List[str] = []
    explicit = str(cdp_url or os.environ.get("AWDIVE_CDP_URL") or "").strip()
    if explicit:
        for part in explicit.split(","):
            norm = _normalize_cdp_base(part)
            if norm and norm not in bases:
                bases.append(norm)
    for p in ports:
        try:
            port = int(p)
        except (TypeError, ValueError):
            continue
        if 1 <= port <= 65535:
            cand = f"http://127.0.0.1:{port}"
            if cand not in bases:
                bases.append(cand)
    return bases


def _http_get_json(base_url: str, path: str, *, timeout_s: float) -> Any:
    """Fast raw-socket HTTP/1.1 GET returning decoded JSON within strict timeout_s."""
    parsed = urllib.parse.urlparse(base_url)
    host = parsed.hostname or "127.0.0.1"
    use_ssl = parsed.scheme == "https"
    port = parsed.port or (443 if use_ssl else 80)
    host_hdr = f"{host}:{port}" if parsed.port else host

    sock: Optional[socket.socket] = None
    try:
        sock = socket.create_connection((host, port), timeout=max(0.005, timeout_s))
        sock.settimeout(max(0.005, timeout_s))
        if use_ssl:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            sock = ctx.wrap_socket(sock, server_hostname=host)
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_hdr}\r\n"
            f"Accept: application/json\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")
        sock.sendall(req)

        raw_buf = bytearray()
        header_end = -1
        content_length: Optional[int] = None
        deadline = time.monotonic() + max(0.005, timeout_s)
        while len(raw_buf) < 512 * 1024:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            sock.settimeout(max(0.002, rem))
            data = sock.recv(8192)
            if not data:
                break
            raw_buf.extend(data)
            if header_end < 0:
                idx = raw_buf.find(b"\r\n\r\n")
                if idx >= 0:
                    header_end = idx
                    hdr_txt = bytes(raw_buf[:header_end]).decode("latin-1", errors="ignore")
                    for ln in hdr_txt.split("\r\n")[1:]:
                        if ln.lower().startswith("content-length:"):
                            try:
                                content_length = int(ln.split(":", 1)[1].strip())
                            except ValueError:
                                content_length = None
                            break
            if header_end >= 0 and content_length is not None:
                if len(raw_buf) - (header_end + 4) >= content_length:
                    break
        raw = bytes(raw_buf)
        sep = header_end if header_end >= 0 else raw.find(b"\r\n\r\n")
        if sep < 0:
            return None
        header_part = raw[:sep].decode("latin-1", errors="ignore")
        status_line = header_part.split("\r\n", 1)[0]
        if " 200 " not in status_line and not status_line.endswith(" 200"):
            return None
        body = raw[sep + 4 :]
        if content_length is not None:
            body = body[:content_length]
        elif "transfer-encoding: chunked" in header_part.lower():
            body = _decode_chunked(body)
        return json.loads(body.decode("utf-8", errors="ignore"))
    except Exception:
        return None
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


def _decode_chunked(data: bytes) -> bytes:
    out = bytearray()
    pos = 0
    n = len(data)
    while pos < n:
        crlf = data.find(b"\r\n", pos)
        if crlf < 0:
            break
        size_hex = data[pos:crlf].split(b";", 1)[0].strip()
        try:
            chunk_len = int(size_hex, 16)
        except ValueError:
            break
        if chunk_len <= 0:
            break
        start = crlf + 2
        end = start + chunk_len
        if end > n:
            out.extend(data[start:n])
            break
        out.extend(data[start:end])
        pos = end + 2
    return bytes(out)


def _select_page_target(
    targets: Any,
    active_window: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Choose the best active CDP page target matching the focused browser window."""
    if not isinstance(targets, list):
        return None
    pages: List[Dict[str, Any]] = []
    for t in targets:
        if not isinstance(t, dict):
            continue
        if str(t.get("type") or "").lower() != "page":
            continue
        ws_url = str(t.get("webSocketDebuggerUrl") or "").strip()
        if not ws_url:
            continue
        pages.append(t)
    if not pages:
        return None

    win_title = ""
    if isinstance(active_window, dict):
        win_title = _TITLE_SUFFIX_RE.sub("", str(active_window.get("title") or "").strip()).strip().lower()

    if win_title:
        for p in pages:
            pt = str(p.get("title") or "").strip().lower()
            if pt and (pt == win_title or pt in win_title or win_title in pt):
                return p

    # Prefer non-devtools / non-extension pages first
    for p in pages:
        url = str(p.get("url") or "").strip().lower()
        if url and not url.startswith(("devtools://", "chrome-extension://", "chrome-untrusted://")):
            return p
    return pages[0]


class _MiniRFC6455Client:
    """Zero-dependency stdlib RFC6455 WebSocket client for fast local CDP RPC."""

    def __init__(self, ws_url: str, *, deadline: float) -> None:
        self._url = ws_url
        self._deadline = deadline
        self._sock: Optional[socket.socket] = None
        self._rx = bytearray()

    def _remaining(self) -> float:
        rem = self._deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("CDP budget exhausted")
        return rem

    def connect(self) -> None:
        parsed = urllib.parse.urlparse(self._url)
        scheme = (parsed.scheme or "ws").lower()
        host = parsed.hostname or "127.0.0.1"
        use_ssl = scheme == "wss"
        port = parsed.port or (443 if use_ssl else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        host_hdr = f"{host}:{port}" if parsed.port else host

        sock = socket.create_connection((host, port), timeout=max(0.005, self._remaining()))
        sock.settimeout(max(0.005, self._remaining()))
        if use_ssl:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            sock = ctx.wrap_socket(sock, server_hostname=host)
        self._sock = sock

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
        ).decode("ascii")

        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_hdr}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        sock.sendall(req)

        # Read HTTP 101 upgrade headers
        while b"\r\n\r\n" not in self._rx:
            sock.settimeout(max(0.002, self._remaining()))
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket handshake closed early")
            self._rx.extend(chunk)
            if len(self._rx) > 32768:
                raise ValueError("WebSocket handshake header too large")

        sep = self._rx.index(b"\r\n\r\n")
        header_raw = bytes(self._rx[:sep]).decode("latin-1", errors="ignore")
        del self._rx[: sep + 4]

        lines = header_raw.split("\r\n")
        if not lines or " 101 " not in lines[0]:
            raise ConnectionError(f"WebSocket upgrade rejected: {lines[0] if lines else ''}")

        headers: Dict[str, str] = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        accept = headers.get("sec-websocket-accept", "")
        if accept and accept != expected_accept:
            raise ConnectionError("Invalid Sec-WebSocket-Accept header")

    def _read_exact(self, n: int) -> bytes:
        assert self._sock is not None
        while len(self._rx) < n:
            self._sock.settimeout(max(0.002, self._remaining()))
            chunk = self._sock.recv(max(4096, n - len(self._rx)))
            if not chunk:
                raise ConnectionError("WebSocket closed")
            self._rx.extend(chunk)
        out = bytes(self._rx[:n])
        del self._rx[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        assert self._sock is not None
        self._sock.settimeout(max(0.002, self._remaining()))
        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray()
        header.append(0x80 | (opcode & 0x0F))
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self) -> Optional[str]:
        fragments: List[bytes] = []
        while True:
            hdr = self._read_exact(2)
            fin = bool(hdr[0] & 0x80)
            opcode = hdr[0] & 0x0F
            masked = bool(hdr[1] & 0x80)
            length = hdr[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            if length > 2 * 1024 * 1024:
                raise ValueError("WebSocket frame too large")
            mask_key = self._read_exact(4) if masked else b""
            payload = self._read_exact(length) if length else b""
            if masked and payload:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x8:  # close
                return None
            if opcode == 0x9:  # ping -> pong
                try:
                    self._send_frame(0xA, payload)
                except Exception:
                    pass
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode in (0x1, 0x2, 0x0):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="ignore")

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None


def _cdp_runtime_evaluate(ws_url: str, expression: str, *, deadline: float) -> Any:
    """Execute CDP Runtime.evaluate over a short-lived RFC6455 WebSocket connection."""
    client = _MiniRFC6455Client(ws_url, deadline=deadline)
    try:
        client.connect()
        req = json.dumps(
            {
                "id": 1,
                "method": "Runtime.evaluate",
                "params": {
                    "expression": expression,
                    "returnByValue": True,
                    "awaitPromise": False,
                },
            },
            separators=(",", ":"),
        )
        client.send_text(req)
        while time.monotonic() < deadline:
            raw = client.recv_text()
            if raw is None:
                return None
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if isinstance(msg, dict) and msg.get("id") == 1:
                result = msg.get("result")
                if isinstance(result, dict):
                    inner = result.get("result")
                    if isinstance(inner, dict) and "value" in inner:
                        return inner["value"]
                return None
        return None
    except Exception:
        return None
    finally:
        client.close()


def map_dom_elements_to_norm(
    payload: Any,
    *,
    active_window: Optional[Dict[str, Any]],
    logical_w: int,
    logical_h: int,
    monitor_x: int = 0,
    monitor_y: int = 0,
    max_elements: int = MAX_DOM_ELEMENTS,
) -> List[Dict[str, Any]]:
    """Map browser viewport DOM bounding rects into normalized 0..1000 monitor coordinates."""
    if not isinstance(payload, dict):
        return []
    raw_elements = payload.get("elements")
    if not isinstance(raw_elements, list) or not raw_elements:
        return []
    lw = int(logical_w or 0)
    lh = int(logical_h or 0)
    if lw <= 0 or lh <= 0:
        return []

    ox = int(monitor_x or 0)
    oy = int(monitor_y or 0)

    # Determine browser window logical geometry (defaults to full monitor if absent)
    wx, wy, ww, wh = float(ox), float(oy), float(lw), float(lh)
    if isinstance(active_window, dict):
        at = active_window.get("at")
        sz = active_window.get("size")
        if (
            isinstance(at, (list, tuple))
            and len(at) >= 2
            and isinstance(sz, (list, tuple))
            and len(sz) >= 2
        ):
            try:
                cand_w = float(sz[0])
                cand_h = float(sz[1])
                if cand_w > 8 and cand_h > 8:
                    wx = float(at[0])
                    wy = float(at[1])
                    ww = cand_w
                    wh = cand_h
            except (TypeError, ValueError):
                pass

    vw = float(payload.get("vw") or 0.0)
    vh = float(payload.get("vh") or 0.0)
    ow = float(payload.get("ow") or 0.0)
    oh = float(payload.get("oh") or 0.0)

    # Compute CSS-viewport -> window-logical scale and top browser chrome offset
    sx = 1.0
    sy = 1.0
    chrome_x = 0.0
    chrome_top = 0.0

    if ow > 0 and oh > 0 and vw > 0 and vh > 0:
        sx = (ww / ow) if abs(ww - ow) > 2.0 else 1.0
        sy = (wh / oh) if abs(wh - oh) > 2.0 else 1.0
        dx = max(0.0, ow - vw)
        dy = max(0.0, oh - vh)
        # Small horizontal difference is window border; large diff is typically right-docked DevTools
        chrome_x = (dx * 0.5 * sx) if dx <= 24.0 else 0.0
        chrome_top = (dy * sy) if dy <= _MAX_CHROME_TOP_PX else 0.0
    elif vw > 0 and vh > 0:
        if ww >= vw and wh >= vh and (wh - vh) <= _MAX_CHROME_TOP_PX:
            sx = 1.0
            sy = 1.0
            dx = max(0.0, ww - vw)
            chrome_x = (dx * 0.5) if dx <= 24.0 else 0.0
            chrome_top = max(0.0, wh - vh)
        else:
            sx = ww / vw
            sy = wh / vh

    vp_x = wx + chrome_x
    vp_y = wy + chrome_top
    limit = max(0, int(max_elements))
    out: List[Dict[str, Any]] = []
    seen = set()

    for el in raw_elements:
        if len(out) >= limit:
            break
        if not isinstance(el, dict):
            continue
        try:
            ex = float(el["x"])
            ey = float(el["y"])
            ew = float(el["w"])
            eh = float(el["h"])
        except (KeyError, TypeError, ValueError):
            continue
        if ew <= 0 or eh <= 0:
            continue

        # Screen logical coordinates
        lx1 = vp_x + ex * sx
        ly1 = vp_y + ey * sy
        lx2 = lx1 + ew * sx
        ly2 = ly1 + eh * sy

        # Clip to visible monitor bounds
        cx1 = max(float(ox), min(float(ox + lw), lx1))
        cy1 = max(float(oy), min(float(oy + lh), ly1))
        cx2 = max(float(ox), min(float(ox + lw), lx2))
        cy2 = max(float(oy), min(float(oy + lh), ly2))
        if cx2 - cx1 < 2.0 or cy2 - cy1 < 2.0:
            continue

        nx = max(0, min(1000, int(round((cx1 - ox) * 1000.0 / lw))))
        ny = max(0, min(1000, int(round((cy1 - oy) * 1000.0 / lh))))
        nw = max(0, min(1000 - nx, int(round((cx2 - cx1) * 1000.0 / lw))))
        nh = max(0, min(1000 - ny, int(round((cy2 - cy1) * 1000.0 / lh))))
        if nw <= 0 or nh <= 0:
            continue

        role = re.sub(r"\s+", "-", str(el.get("role") or "element").strip().lower())[:24] or "element"
        name = re.sub(r"\s+", " ", str(el.get("name") or "").strip()).replace('"', "'")[:48]
        dedup_key = (role, name, nx, ny, nw, nh)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        item: Dict[str, Any] = {
            "role": role,
            "name": name,
            "x": nx,
            "y": ny,
            "w": nw,
            "h": nh,
            "source": "dom",
        }
        tag = str(el.get("tag") or "").strip().lower()[:16]
        if tag:
            item["tag"] = tag
        out.append(item)

    return out


def collect_dom_elements(
    active_window: Optional[Dict[str, Any]],
    logical_w: int,
    logical_h: int,
    *,
    monitor_x: int = 0,
    monitor_y: int = 0,
    cdp_url: Optional[str] = None,
    ports: Sequence[int] = DEFAULT_CDP_PORTS,
    timeout_ms: float = DEFAULT_TIMEOUT_MS,
    max_elements: int = MAX_DOM_ELEMENTS,
) -> List[Dict[str, Any]]:
    """Collect visible interactive DOM elements from a live browser/Electron CDP target.

    Strictly fail-soft and time-budgeted (<=120 ms total; <40 ms when no CDP port is open
    or active_window is not a browser/Electron app).
    """
    if not is_browser_window(active_window):
        return []
    if int(logical_w or 0) <= 0 or int(logical_h or 0) <= 0:
        return []

    budget_ms = max(10.0, min(MAX_TIMEOUT_MS, float(timeout_ms or DEFAULT_TIMEOUT_MS)))
    deadline = time.monotonic() + (budget_ms / 1000.0)
    cap = max(1, min(MAX_DOM_ELEMENTS, int(max_elements or MAX_DOM_ELEMENTS)))

    bases = _resolve_cdp_bases(cdp_url=cdp_url, ports=ports)
    if not bases:
        return []

    ws_url = ""
    # Fast probe: cap each /json/list probe so unreachable ports fail well under 40 ms total
    per_probe_s = min(0.025, max(0.008, (budget_ms / 1000.0) / max(1, len(bases) + 1)))
    for base in bases:
        rem = deadline - time.monotonic()
        if rem <= 0.005:
            return []
        targets = _http_get_json(base, "/json/list", timeout_s=min(per_probe_s, rem))
        if not targets:
            continue
        chosen = _select_page_target(targets, active_window)
        if chosen and chosen.get("webSocketDebuggerUrl"):
            ws_url = str(chosen["webSocketDebuggerUrl"]).strip()
            break

    if not ws_url or time.monotonic() >= deadline:
        return []

    payload = _cdp_runtime_evaluate(ws_url, _build_dom_extract_js(cap), deadline=deadline)
    if not payload:
        return []

    return map_dom_elements_to_norm(
        payload,
        active_window=active_window,
        logical_w=logical_w,
        logical_h=logical_h,
        monitor_x=monitor_x,
        monitor_y=monitor_y,
        max_elements=cap,
    )
