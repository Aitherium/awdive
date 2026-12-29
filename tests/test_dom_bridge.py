"""Unit tests for awdive v1.2 CDP DOM bridge, dirty-tile prompt fusion, and 2-tier grounder routing."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import os
import socket
import struct
import sys
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from PIL import Image

_LIVE_LIB = Path.home() / ".local" / "lib"
_LIVE_DOM = _LIVE_LIB / "awdive" / "dom_bridge.py"


def _load_modules() -> Tuple[Any, Any, Any]:
    """Load (dom_bridge, agent_engine, ScreenFrame), preferring repo/worktree when present."""
    root = Path(__file__).resolve().parents[1]
    if (root / "awdive" / "dom_bridge.py").is_file():
        tests_dir = str(Path(__file__).resolve().parent)
        if tests_dir not in sys.path:
            sys.path.insert(0, tests_dir)
        from _pkg_isolation import ensure_worktree_pkg

        ensure_worktree_pkg("awdive/dom_bridge.py")
        import awdive.agent_engine as ae
        import awdive.dom_bridge as db
        return db, ae, ae.ScreenFrame
    if _LIVE_DOM.is_file():
        pkg_dir = _LIVE_LIB / "awdive"
        existing_dom = sys.modules.get("awdive.dom_bridge")
        existing_ae = sys.modules.get("awdive.agent_engine")
        if (
            existing_dom is not None
            and existing_ae is not None
            and Path(getattr(existing_dom, "__file__", "")).resolve() == _LIVE_DOM.resolve()
        ):
            return existing_dom, existing_ae, existing_ae.ScreenFrame

        pkg = sys.modules.get("awdive")
        if pkg is None or Path(getattr(pkg, "__file__", "")).resolve().parent != pkg_dir.resolve():
            ns = "_live_awdive"
            if ns not in sys.modules:
                init_spec = importlib.util.spec_from_file_location(
                    ns,
                    str(pkg_dir / "__init__.py"),
                    submodule_search_locations=[str(pkg_dir)],
                )
                assert init_spec is not None and init_spec.loader is not None
                init_mod = importlib.util.module_from_spec(init_spec)
                sys.modules[ns] = init_mod
                init_spec.loader.exec_module(init_mod)
            for mod_name in ("config", "wayland_input", "screen_stream", "dom_bridge", "agent_engine"):
                fq = f"{ns}.{mod_name}"
                if fq not in sys.modules:
                    spec = importlib.util.spec_from_file_location(fq, str(pkg_dir / f"{mod_name}.py"))
                    assert spec is not None and spec.loader is not None
                    mod = importlib.util.module_from_spec(spec)
                    sys.modules[fq] = mod
                    spec.loader.exec_module(mod)
            db = sys.modules[f"{ns}.dom_bridge"]
            ae = sys.modules[f"{ns}.agent_engine"]
            return db, ae, ae.ScreenFrame

        import awdive.agent_engine as ae
        import awdive.dom_bridge as db

        return db, ae, ae.ScreenFrame

    root = Path(__file__).resolve().parents[1]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    import awdive.agent_engine as ae
    import awdive.dom_bridge as db

    return db, ae, ae.ScreenFrame


dom_bridge, agent_engine, ScreenFrame = _load_modules()


def _make_jpeg_bytes(w: int = 640, h: int = 384, color: Tuple[int, int, int] = (24, 32, 46)) -> bytes:
    im = Image.new("RGB", (w, h), color)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def _make_frame(
    *,
    active_window: Optional[Dict[str, Any]] = None,
    atspi_elements: Optional[List[Dict[str, Any]]] = None,
    dom_elements: Optional[List[Dict[str, Any]]] = None,
    dirty_rects: Optional[List[Dict[str, Any]]] = None,
    dirty_crops: Optional[List[Dict[str, Any]]] = None,
    dirty_pct: Optional[float] = None,
) -> ScreenFrame:
    raw = _make_jpeg_bytes(640, 384)
    fr = ScreenFrame(
        ts=time.time(),
        jpeg_bytes=raw,
        b64_jpeg=base64.b64encode(raw).decode("ascii"),
        width=640,
        height=384,
        logical_w=1920,
        logical_h=1200,
        monitor_x=0,
        monitor_y=0,
        monitor_name="eDP-1",
        delta_score=6.5,
        active_window=active_window
        if active_window is not None
        else {
            "class": "chromium",
            "title": "AitherOS Portal - Chromium",
            "workspace": "1",
            "at": [0, 0],
            "size": [1920, 1200],
        },
        open_windows=[{"class": "chromium", "title": "AitherOS Portal", "ws": "1"}],
        cursor_norm=(500, 500),
        atspi_elements=list(atspi_elements or []),
    )
    if dom_elements is not None:
        setattr(fr, "dom_elements", dom_elements)
    if dirty_rects is not None:
        setattr(fr, "dirty_rects", dirty_rects)
    if dirty_crops is not None:
        setattr(fr, "dirty_crops", dirty_crops)
    if dirty_pct is not None:
        setattr(fr, "dirty_pct", dirty_pct)
    return fr


class _FakeHTTPResponse:
    def __init__(self, payload: Dict[str, Any]) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *args: Any) -> bool:
        return False


def _make_engine(cfg: Optional[Dict[str, Any]] = None) -> agent_engine.AwdiveEngine:
    base_cfg: Dict[str, Any] = {
        "mode": "drive",
        "speed_tier": "fastest",
        "cursor_speed": "instant",
        "voice_feedback": False,
        "require_confirm_high_risk": True,
        "max_steps": 4,
        "stream_fps": 2.0,
        "vision_url": "http://127.0.0.1:19991/v1/chat/completions",
        "vision_model": "mock-vlm",
        "fallback_url": "http://127.0.0.1:19992/v1/chat/completions",
        "fallback_model": "mock-fallback",
    }
    if cfg:
        base_cfg.update(cfg)
    with mock.patch.object(
        agent_engine,
        "probe_vision_backend",
        return_value=(base_cfg["vision_url"], base_cfg["vision_model"]),
    ):
        eng = agent_engine.AwdiveEngine(cfg=base_cfg)
    eng.input = mock.MagicMock()
    eng.input.check_physical_takeover.return_value = False
    eng.input.norm_to_logical.side_effect = lambda nx, ny: (
        int(round(nx * 1920 / 1000.0)),
        int(round(ny * 1200 / 1000.0)),
    )
    eng.input.click.return_value = True
    return eng


class _MockCDPServer:
    """In-process HTTP /json/list + RFC6455 WebSocket server for end-to-end DOM bridge testing."""

    def __init__(self, targets: List[Dict[str, Any]], eval_value: Dict[str, Any]) -> None:
        self._targets = targets
        self._eval_value = eval_value
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = int(self._sock.getsockname()[1])
        self._sock.listen(8)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self.ws_requests: List[Dict[str, Any]] = []

    def start(self) -> "_MockCDPServer":
        for t in self._targets:
            if "webSocketDebuggerUrl" in t:
                t["webSocketDebuggerUrl"] = t["webSocketDebuggerUrl"].format(port=self.port)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except Exception:
            pass
        self._thread.join(timeout=1.0)

    def _serve(self) -> None:
        self._sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    @staticmethod
    def _ws_send_text(conn: socket.socket, text: str) -> None:
        payload = text.encode("utf-8")
        n = len(payload)
        hdr = bytearray([0x81])
        if n < 126:
            hdr.append(n)
        elif n < 65536:
            hdr.append(126)
            hdr.extend(struct.pack("!H", n))
        else:
            hdr.append(127)
            hdr.extend(struct.pack("!Q", n))
        conn.sendall(bytes(hdr) + payload)

    @staticmethod
    def _ws_recv_text(conn: socket.socket) -> str:
        def _exact(count: int) -> bytes:
            buf = bytearray()
            while len(buf) < count:
                chunk = conn.recv(count - len(buf))
                if not chunk:
                    raise EOFError()
                buf.extend(chunk)
            return bytes(buf)

        b0, b1 = _exact(2)
        _ = b0
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        if length == 126:
            length = struct.unpack("!H", _exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", _exact(8))[0]
        mask = _exact(4) if masked else b""
        data = _exact(length)
        if masked:
            data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        return data.decode("utf-8", errors="ignore")

    def _handle_conn(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(1.5)
            raw = bytearray()
            while b"\r\n\r\n" not in raw:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                raw.extend(chunk)
            header_txt = bytes(raw[: raw.index(b"\r\n\r\n")]).decode("latin-1", errors="ignore")
            lines = header_txt.split("\r\n")
            req_line = lines[0]
            headers: Dict[str, str] = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if req_line.startswith("GET /json/list "):
                body = json.dumps(self._targets).encode("utf-8")
                resp = (
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii") + body
                conn.sendall(resp)
                return

            if headers.get("upgrade", "").lower() == "websocket":
                sec_key = headers.get("sec-websocket-key", "")
                accept = base64.b64encode(
                    hashlib.sha1((sec_key + dom_bridge._WS_GUID).encode("ascii")).digest()
                ).decode("ascii")
                conn.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii")
                )
                msg_raw = self._ws_recv_text(conn)
                msg = json.loads(msg_raw)
                self.ws_requests.append(msg)
                # Send an unsolicited CDP event first to verify event skipping
                self._ws_send_text(conn, json.dumps({"method": "Runtime.consoleAPICalled", "params": {}}))
                reply = {
                    "id": msg.get("id", 1),
                    "result": {"result": {"type": "object", "value": self._eval_value}},
                }
                self._ws_send_text(conn, json.dumps(reply))
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass


class TestDomBridge(unittest.TestCase):
    def test_browser_window_detection(self) -> None:
        for win in (
            {"class": "chromium", "title": "Docs"},
            {"class": "AitherBrowser", "title": "Dashboard"},
            {"class": "awnix-browser", "title": "Home"},
            {"class": "Google-chrome", "title": "Mail"},
            {"class": "electron", "title": "App"},
            {"class": "code-oss", "title": "editor.py"},
            {"class": "obsidian", "title": "Notes"},
        ):
            self.assertTrue(dom_bridge.is_browser_window(win), f"expected browser: {win}")

        for win in (
            None,
            {},
            {"class": "foot", "title": "bash"},
            {"class": "kitty", "title": "zsh"},
            {"class": "thunar", "title": "Downloads"},
            {"class": "gimp", "title": "Image"},
        ):
            self.assertFalse(dom_bridge.is_browser_window(win), f"expected non-browser: {win}")

    def test_non_browser_skips_fast_without_network(self) -> None:
        t0 = time.monotonic()
        with mock.patch.object(dom_bridge, "_http_get_json") as mock_get:
            res = dom_bridge.collect_dom_elements(
                {"class": "foot", "title": "terminal", "at": [0, 0], "size": [1920, 1200]},
                1920,
                1200,
            )
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.assertEqual(res, [])
        mock_get.assert_not_called()
        self.assertLess(elapsed_ms, 40.0)

    def test_fail_soft_when_no_cdp_port_listening(self) -> None:
        # Allocate ephemeral ports then close them so they are guaranteed refused on localhost
        closed_ports: List[int] = []
        for _ in range(3):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", 0))
            closed_ports.append(int(s.getsockname()[1]))
            s.close()

        t0 = time.monotonic()
        with mock.patch.dict(os.environ, {"AWDIVE_CDP_URL": ""}, clear=False):
            res = dom_bridge.collect_dom_elements(
                {"class": "chromium", "title": "Blank", "at": [0, 0], "size": [1920, 1200]},
                1920,
                1200,
                ports=closed_ports,
            )
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.assertEqual(res, [])
        self.assertLess(elapsed_ms, 40.0)

    def test_viewport_to_norm_mapping_with_chrome_and_offset_monitor(self) -> None:
        # Browser tiled on right half of secondary monitor (1920, 0, 1920x1080):
        # window at [2880, 80], size [960, 1000], top chrome = outerH(1000) - innerH(900) = 100px
        payload = {
            "vw": 960,
            "vh": 900,
            "ow": 960,
            "oh": 1000,
            "dpr": 1.0,
            "elements": [
                {"role": "button", "tag": "button", "name": "Deploy", "x": 96, "y": 100, "w": 192, "h": 54},
                {"role": "link", "tag": "a", "name": "Offscreen", "x": 1200, "y": 100, "w": 50, "h": 20},
                {"role": "input", "tag": "input", "name": "Zero", "x": 10, "y": 10, "w": 0, "h": 20},
            ],
        }
        aw = {"class": "chromium", "title": "Portal", "at": [2880, 80], "size": [960, 1000]}
        mapped = dom_bridge.map_dom_elements_to_norm(
            payload,
            active_window=aw,
            logical_w=1920,
            logical_h=1080,
            monitor_x=1920,
            monitor_y=0,
        )
        self.assertEqual(len(mapped), 1)
        el = mapped[0]
        # lx1 = 2880 + 96 = 2976 -> rel_x = 1056 -> 1056/1920*1000 = 550
        # ly1 = 80 + 100(chrome) + 100 = 280 -> 280/1080*1000 = 259
        # lw = 192 -> 192/1920*1000 = 100; lh = 54 -> 54/1080*1000 = 50
        self.assertEqual(el["role"], "button")
        self.assertEqual(el["name"], "Deploy")
        self.assertEqual((el["x"], el["y"], el["w"], el["h"]), (550, 259, 100, 50))
        self.assertEqual(el["source"], "dom")

    def test_viewport_scaling_and_45_element_cap(self) -> None:
        # HiDPI scaling: outer 1280x800 inside logical window 1920x1200 (1.5x scale), 60 elements -> capped at 45
        elems = [
            {"role": "button", "tag": "button", "name": f"Btn {i}", "x": (i % 10) * 100, "y": (i // 10) * 80, "w": 80, "h": 40}
            for i in range(60)
        ]
        payload = {"vw": 1280, "vh": 720, "ow": 1280, "oh": 800, "dpr": 1.5, "elements": elems}
        aw = {"class": "AitherBrowser", "title": "Scaled", "at": [0, 0], "size": [1920, 1200]}
        mapped = dom_bridge.map_dom_elements_to_norm(payload, active_window=aw, logical_w=1920, logical_h=1200)
        self.assertEqual(len(mapped), 45)
        # First button at (0, 0, 80, 40) with chrome_top=(800-720)*1.5=120 -> ly=120 -> ny=100; nw=120/1920*1000=62; nh=60/1200*1000=50
        first = mapped[0]
        self.assertEqual((first["x"], first["y"], first["w"], first["h"]), (0, 100, 62, 50))

    def test_end_to_end_mock_cdp_websocket_collection(self) -> None:
        targets = [
            {
                "id": "bg",
                "type": "background_page",
                "title": "Extension",
                "url": "chrome-extension://abc/bg.html",
                "webSocketDebuggerUrl": "ws://127.0.0.1:{port}/devtools/page/bg",
            },
            {
                "id": "t1",
                "type": "page",
                "title": "Settings",
                "url": "https://example.org/settings",
                "webSocketDebuggerUrl": "ws://127.0.0.1:{port}/devtools/page/t1",
            },
            {
                "id": "t2",
                "type": "page",
                "title": "AitherOS Portal",
                "url": "https://example.org/portal",
                "webSocketDebuggerUrl": "ws://127.0.0.1:{port}/devtools/page/t2",
            },
        ]
        eval_payload = {
            "vw": 1920,
            "vh": 1100,
            "ow": 1920,
            "oh": 1200,
            "dpr": 1.0,
            "elements": [
                {"role": "button", "tag": "button", "name": "Launch Workflow", "x": 480, "y": 200, "w": 192, "h": 60},
                {"role": "input", "tag": "input", "name": "Search docs", "x": 192, "y": 50, "w": 384, "h": 48},
            ],
        }
        srv = _MockCDPServer(targets, eval_payload).start()
        try:
            t0 = time.monotonic()
            res = dom_bridge.collect_dom_elements(
                {"class": "chromium", "title": "AitherOS Portal - Chromium", "at": [0, 0], "size": [1920, 1200]},
                1920,
                1200,
                cdp_url=f"http://127.0.0.1:{srv.port}",
                ports=(),
            )
            elapsed_ms = (time.monotonic() - t0) * 1000.0
        finally:
            srv.stop()

        self.assertLess(elapsed_ms, 120.0)
        self.assertEqual(len(srv.ws_requests), 1)
        self.assertEqual(srv.ws_requests[0]["method"], "Runtime.evaluate")
        self.assertEqual(len(res), 2)
        # First element: x=480/1920=250, y=(100+200)/1200=250, w=192/1920=100, h=60/1200=50
        self.assertEqual(res[0]["name"], "Launch Workflow")
        self.assertEqual((res[0]["x"], res[0]["y"], res[0]["w"], res[0]["h"]), (250, 250, 100, 50))
        self.assertEqual(res[1]["role"], "input")
        self.assertEqual((res[1]["x"], res[1]["y"], res[1]["w"], res[1]["h"]), (100, 125, 200, 40))


class TestPlannerFusionAndDirtyCrops(unittest.TestCase):
    def test_build_planner_context_fuses_dom_dirty_rects_atspi_and_ocr(self) -> None:
        fr = _make_frame(
            atspi_elements=[{"role": "push-button", "name": "Reload", "x": 40, "y": 40, "w": 24, "h": 24}],
            dirty_rects=[{"x": 200, "y": 300, "w": 180, "h": 60, "score": 28.5}],
            dirty_pct=8.4,
        )
        dom_elems = [{"role": "button", "name": "Sign In", "x": 220, "y": 310, "w": 120, "h": 40}]
        lines = agent_engine.build_planner_context(
            fr,
            "Sign into portal",
            step=1,
            max_steps=8,
            ocr_items=['"Sign In"@(280,330)'],
            dom_elements=dom_elems,
        )
        joined = "\n".join(lines)
        self.assertIn("Dirty regions (0..1000 x,y,w,h; 8.4% changed): (200,300,180,60)", joined)
        self.assertIn('AT-SPI widgets (0..1000 [role] "name"@(x,y,w,h)): [push-button] "Reload"@(40,40,24,24)', joined)
        self.assertIn('DOM elements (0..1000 [role] "name"@(x,y,w,h)): [button] "Sign In"@(220,310,120,40)', joined)
        self.assertIn('OCR text (0..1000 "label"@(cx,cy)): "Sign In"@(280,330)', joined)

    def test_call_vision_model_attaches_dirty_crop_and_dom_and_falls_back_single_image(self) -> None:
        crop_b64 = base64.b64encode(_make_jpeg_bytes(128, 64, (90, 20, 20))).decode("ascii")
        fr = _make_frame(
            dirty_rects=[{"x": 200, "y": 300, "w": 180, "h": 60}],
            dirty_crops=[{"x": 200, "y": 300, "w": 180, "h": 60, "width": 128, "height": 64, "b64_jpeg": crop_b64}],
            dirty_pct=12.0,
        )
        eng = _make_engine({"send_dirty_crops": True})
        seen_payloads: List[Dict[str, Any]] = []

        def _fake_urlopen(req, timeout=5.0, context=None):
            body = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(body)
            content = body["messages"][1]["content"]
            images = [p for p in content if p.get("type") == "image_url"]
            # Simulate a single-image VLM rejecting multi-image on the first attempt with HTTP 400
            if len(images) > 1:
                raise urllib.error.HTTPError(req.full_url, 400, "multi-image unsupported", {}, None)
            return _FakeHTTPResponse(
                {
                    "choices": [{"message": {"content": json.dumps({"thought": "ok", "actions": [{"type": "done", "summary": "ok"}]})}}],
                    "usage": {"completion_tokens": 12},
                }
            )

        mock_dom = [{"role": "button", "name": "Submit", "x": 250, "y": 320, "w": 100, "h": 40}]
        with mock.patch.object(dom_bridge, "collect_dom_elements", return_value=mock_dom), mock.patch.object(
            agent_engine.urllib.request, "urlopen", side_effect=_fake_urlopen
        ):
            plan = eng._call_vision_model(fr, "Click Submit", [])

        self.assertEqual(plan["thought"], "ok")
        self.assertEqual(len(seen_payloads), 2)
        first_imgs = [p for p in seen_payloads[0]["messages"][1]["content"] if p.get("type") == "image_url"]
        second_imgs = [p for p in seen_payloads[1]["messages"][1]["content"] if p.get("type") == "image_url"]
        self.assertEqual(len(first_imgs), 2)
        self.assertEqual(len(second_imgs), 1)
        prompt_text = seen_payloads[0]["messages"][1]["content"][0]["text"]
        self.assertIn('[button] "Submit"@(250,320,100,40)', prompt_text)
        self.assertIn("Dirty regions (0..1000 x,y,w,h; 12.0% changed): (200,300,180,60)", prompt_text)

    def test_dirty_crop_skipped_when_dirty_pct_high_or_disabled(self) -> None:
        crop_b64 = base64.b64encode(_make_jpeg_bytes(128, 64)).decode("ascii")
        fr_high = _make_frame(
            dirty_crops=[{"x": 10, "y": 10, "w": 500, "h": 500, "b64_jpeg": crop_b64}],
            dirty_pct=42.0,
        )
        self.assertIsNone(agent_engine._select_dirty_crop(fr_high, cfg={"send_dirty_crops": True}))

        fr_low = _make_frame(
            dirty_crops=[{"x": 10, "y": 10, "w": 100, "h": 50, "b64_jpeg": crop_b64}],
            dirty_pct=9.5,
        )
        self.assertIsNotNone(agent_engine._select_dirty_crop(fr_low, cfg={"send_dirty_crops": True}))
        self.assertIsNone(agent_engine._select_dirty_crop(fr_low, cfg={"send_dirty_crops": False}))


class TestTwoTierGrounderRouting(unittest.TestCase):
    def test_grounder_refines_click_coords_when_configured(self) -> None:
        fr = _make_frame()
        eng = _make_engine(
            {
                "grounder_url": "http://127.0.0.1:19995/v1/chat/completions",
                "grounder_model": "fast-grounder-4b",
            }
        )
        captured_urls: List[str] = []

        def _fake_grounder(req, timeout=2.5, context=None):
            captured_urls.append(req.full_url)
            body = json.loads(req.data.decode("utf-8"))
            self.assertEqual(body["model"], "fast-grounder-4b")
            return _FakeHTTPResponse(
                {
                    "choices": [{"message": {"content": '{"x": 750, "y": 250}'}}],
                    "usage": {"completion_tokens": 8},
                }
            )

        with mock.patch.object(agent_engine.urllib.request, "urlopen", side_effect=_fake_grounder):
            summary, done = eng._exec_action(
                {"type": "click", "x": 500, "y": 500, "label": "Confirm Settings"},
                fr,
            )

        self.assertFalse(done)
        self.assertEqual(len(captured_urls), 1)
        self.assertIn("[grounded]", summary)
        # 750/1000 * 1920 = 1440, 250/1000 * 1200 = 300
        eng.input.click.assert_called_once()
        args, _ = eng.input.click.call_args
        self.assertEqual((args[0], args[1]), (1440, 300))

    def test_grounder_skips_high_confidence_unless_refine_grounding_true(self) -> None:
        fr = _make_frame()
        with mock.patch.dict(
            os.environ,
            {
                "AWDIVE_GROUNDER_URL": "http://127.0.0.1:19996",
                "AWDIVE_GROUNDER_MODEL": "env-grounder",
            },
            clear=False,
        ):
            eng = _make_engine()
            with mock.patch.object(agent_engine.urllib.request, "urlopen") as mock_open:
                eng._exec_action(
                    {"type": "click", "x": 250, "y": 500, "label": "Save", "high_confidence": True},
                    fr,
                )
                eng._exec_action(
                    {"type": "click", "x": 250, "y": 500, "label": "Save", "confidence": 0.94},
                    fr,
                )
                mock_open.assert_not_called()

            # Explicit refine_grounding=True overrides high_confidence
            with mock.patch.object(
                agent_engine.urllib.request,
                "urlopen",
                return_value=_FakeHTTPResponse({"choices": [{"message": {"content": '{"point": [500, 100]}'}}]}),
            ) as mock_open2:
                summary, _ = eng._exec_action(
                    {
                        "type": "click",
                        "x": 250,
                        "y": 500,
                        "label": "Save",
                        "high_confidence": True,
                        "refine_grounding": True,
                    },
                    fr,
                )
                mock_open2.assert_called_once()
                self.assertIn("[grounded]", summary)
                args, _ = eng.input.click.call_args
                self.assertEqual((args[0], args[1]), (960, 120))

    def test_grounder_unreachable_falls_back_cleanly_to_planner_coords(self) -> None:
        fr = _make_frame()
        eng = _make_engine(
            {
                "grounder_url": "http://127.0.0.1:19997/v1/chat/completions",
                "grounder_model": "offline-grounder",
            }
        )
        with mock.patch.object(
            agent_engine.urllib.request,
            "urlopen",
            side_effect=urllib.error.URLError("Connection refused"),
        ):
            summary, done = eng._exec_action(
                {"type": "click", "x": 500, "y": 500, "label": "Retry Button", "refine_grounding": True},
                fr,
            )

        self.assertFalse(done)
        self.assertNotIn("[grounded]", summary)
        args, _ = eng.input.click.call_args
        # Fell back cleanly to original (500, 500) -> (960, 600)
        self.assertEqual((args[0], args[1]), (960, 600))


if __name__ == "__main__":
    unittest.main()
