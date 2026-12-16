"""Unit tests for AT-SPI pointer-free Background Mode (#N IDs + invoke_element) and fail-closed FrameGuard."""
from __future__ import annotations

import io
import json
import re
import sys
import threading
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from PIL import Image, ImageDraw

# Ensure live ~/.local/lib package wins even when unittest discover imports repo copy first.
_LOCAL_LIB = (Path.home() / ".local" / "lib").resolve()
_ROOT = Path(__file__).resolve().parents[1]
if (_LOCAL_LIB / "awdive" / "atspi_tree.py").exists():
    _local_str = str(_LOCAL_LIB)
    if _local_str in sys.path:
        sys.path.remove(_local_str)
    sys.path.insert(0, _local_str)
    for _mod_name in list(sys.modules):
        if _mod_name == "awdive" or _mod_name.startswith("awdive."):
            _mod = sys.modules.get(_mod_name)
            _mod_file = getattr(_mod, "__file__", None) or ""
            try:
                _is_live = bool(_mod_file) and Path(_mod_file).resolve().is_relative_to(_LOCAL_LIB)
            except Exception:
                _is_live = False
            if not _is_live:
                sys.modules.pop(_mod_name, None)
if str(_ROOT) not in sys.path:
    sys.path.append(str(_ROOT))

from awdive import atspi_tree, screen_stream
from awdive.atspi_tree import (
    MAX_ELEMENTS,
    _ELEMENT_CACHE,
    clear_element_cache,
    collect_atspi_elements,
    collect_from_accessible_root,
    evict_element_ids,
    get_element_by_id,
    invoke_element,
)
from awdive.screen_stream import (
    FRAME_GUARD_DEFAULT_LIMIT,
    FRAME_GUARD_DEFAULT_PAD,
    FRAME_GUARD_LIT_THRESHOLD,
    FrameGuard,
    LiveScreenStream,
    _filter_atspi_against_privacy,
    lit_outside_rects,
)


class _MockRect:
    def __init__(self, x: int, y: int, width: int, height: int) -> None:
        self.x = x
        self.y = y
        self.width = width
        self.height = height


class _MockActionIface:
    def __init__(
        self,
        actions: Optional[List[str]] = None,
        *,
        result: bool = True,
        raise_on_do: Optional[Exception] = None,
    ) -> None:
        self._actions = list(actions) if actions is not None else ["click"]
        self._result = result
        self._raise_on_do = raise_on_do
        self.called_indices: List[int] = []

    def get_n_actions(self) -> int:
        return len(self._actions)

    def get_action_name(self, idx: int) -> str:
        return self._actions[idx]

    def do_action(self, idx: int) -> bool:
        self.called_indices.append(idx)
        if self._raise_on_do is not None:
            raise self._raise_on_do
        return self._result


class _MockComponentIface:
    def __init__(self, *, result: bool = True, raise_on_focus: Optional[Exception] = None) -> None:
        self._result = result
        self._raise_on_focus = raise_on_focus
        self.focus_calls: int = 0

    def grab_focus(self) -> bool:
        self.focus_calls += 1
        if self._raise_on_focus is not None:
            raise self._raise_on_focus
        return self._result


class _MockTextIface:
    def __init__(self, caret: int = 0, char_count: int = 0) -> None:
        self._caret = caret
        self._char_count = char_count

    def get_caret_offset(self) -> int:
        return self._caret

    def get_character_count(self) -> int:
        return self._char_count


class _MockEditableTextIface:
    def __init__(
        self,
        *,
        insert_ok: bool = True,
        set_ok: bool = True,
        has_insert: bool = True,
        raise_on_insert: Optional[Exception] = None,
    ) -> None:
        self._insert_ok = insert_ok
        self._set_ok = set_ok
        self._raise_on_insert = raise_on_insert
        self.inserts: List[Tuple[int, str, int]] = []
        self.sets: List[str] = []
        if not has_insert:
            self.insert_text = None  # type: ignore[assignment]

    def insert_text(self, position: int, text: str, length: int) -> bool:
        self.inserts.append((position, text, length))
        if self._raise_on_insert is not None:
            raise self._raise_on_insert
        return self._insert_ok

    def set_text_contents(self, new_contents: str) -> bool:
        self.sets.append(new_contents)
        return self._set_ok


class _MockAccessible:
    def __init__(
        self,
        role_name: str,
        name: str = "",
        rect: Optional[Tuple[int, int, int, int]] = None,
        *,
        pid: int = 0,
        visible: bool = True,
        children: Optional[List["_MockAccessible"]] = None,
        action_iface: Optional[_MockActionIface] = None,
        component_iface: Optional[_MockComponentIface] = None,
        editable_iface: Optional[_MockEditableTextIface] = None,
        text_iface: Optional[_MockTextIface] = None,
    ) -> None:
        self._role_name = role_name
        self._name = name
        self._rect = rect
        self._pid = pid
        self._visible = visible
        self._children = children or []
        self._action_iface = action_iface
        self._component_iface = component_iface
        self._editable_iface = editable_iface
        self._text_iface = text_iface

    def get_role_name(self) -> str:
        return self._role_name

    def get_name(self) -> str:
        return self._name

    def get_process_id(self) -> int:
        return self._pid

    def get_state_set(self) -> set[str]:
        return {"showing", "visible"} if self._visible else set()

    def get_extents(self, _coord_type: Any) -> Optional[_MockRect]:
        return _MockRect(*self._rect) if self._rect is not None else None

    def get_child_count(self) -> int:
        return len(self._children)

    def get_child_at_index(self, idx: int) -> "_MockAccessible":
        return self._children[idx]

    def get_action_iface(self) -> Optional[_MockActionIface]:
        return self._action_iface

    def get_component_iface(self) -> Optional[_MockComponentIface]:
        return self._component_iface

    def get_editable_text_iface(self) -> Optional[_MockEditableTextIface]:
        return self._editable_iface

    def get_text_iface(self) -> Optional[_MockTextIface]:
        return self._text_iface


class _FakeAtspiModule:
    class CoordType:
        SCREEN = 0

    def __init__(self, desktop: _MockAccessible) -> None:
        self._desktop = desktop

    def get_desktop(self, _idx: int) -> _MockAccessible:
        return self._desktop


def _encode_jpeg(im: Image.Image, quality: int = 85) -> bytes:
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


class TestAtspiBackgroundMode(unittest.TestCase):
    def setUp(self) -> None:
        clear_element_cache()

    def tearDown(self) -> None:
        clear_element_cache()

    def test_deterministic_1_based_ids_and_get_element_by_id(self) -> None:
        btn_save = _MockAccessible(
            "push-button",
            "Save File",
            (20, 40, 120, 40),
            action_iface=_MockActionIface(["click"]),
            component_iface=_MockComponentIface(),
        )
        entry_query = _MockAccessible(
            "entry",
            "Search Box",
            (200, 40, 300, 40),
            component_iface=_MockComponentIface(),
            editable_iface=_MockEditableTextIface(),
            text_iface=_MockTextIface(caret=4),
        )
        btn_delete = _MockAccessible(
            "push-button",
            "Delete Account",
            (600, 40, 140, 40),
            action_iface=_MockActionIface(["activate"]),
        )
        app = _MockAccessible(
            "application",
            "firefox",
            pid=4242,
            children=[_MockAccessible("frame", "Main", (0, 0, 1000, 1000), children=[btn_save, entry_query, btn_delete])],
        )
        desktop = _MockAccessible("desktop", "main", children=[app])
        fake_mod = _FakeAtspiModule(desktop)

        with mock.patch.object(atspi_tree, "_load_atspi", return_value=fake_mod):
            elems = collect_atspi_elements(
                region_bounds=(0, 0, 1000, 1000),
                active_window={"pid": 4242, "class": "firefox", "title": "Main"},
                timeout_ms=100,
            )

        self.assertEqual([e["id"] for e in elems], [1, 2, 3])
        self.assertEqual([e["name"] for e in elems], ["Save File", "Search Box", "Delete Account"])
        for el in elems:
            self.assertEqual(set(el.keys()), {"id", "role", "name", "x", "y", "w", "h"})

        # get_element_by_id returns defensive copies for safety gate element-name risk floor
        meta3 = get_element_by_id(3)
        self.assertIsNotNone(meta3)
        assert meta3 is not None
        self.assertEqual(meta3["name"], "Delete Account")
        self.assertEqual(meta3["role"], "push-button")
        meta3["name"] = "MUTATED"
        self.assertEqual(get_element_by_id(3)["name"], "Delete Account")  # type: ignore[index]

        # Invalid/out-of-range/bool IDs return None cleanly
        self.assertIsNone(get_element_by_id(0))
        self.assertIsNone(get_element_by_id(-5))
        self.assertIsNone(get_element_by_id(99))
        self.assertIsNone(get_element_by_id(True))  # type: ignore[arg-type]
        self.assertIsNone(get_element_by_id("nope"))  # type: ignore[arg-type]

        # Cache is bounded to MAX_ELEMENTS
        many = [
            _MockAccessible("push-button", f"B{i}", (10 + (i % 10) * 90, 10 + (i // 10) * 40, 60, 30))
            for i in range(70)
        ]
        big_root = _MockAccessible("frame", "Big", (0, 0, 1000, 1000), children=many)
        capped = collect_from_accessible_root(
            big_root,
            region_bounds=(0, 0, 1000, 1000),
            max_elements=80,
            update_cache=True,
        )
        self.assertEqual(len(capped), MAX_ELEMENTS)
        self.assertEqual(len(_ELEMENT_CACHE), MAX_ELEMENTS)
        self.assertEqual([e["id"] for e in capped], list(range(1, MAX_ELEMENTS + 1)))

    def test_invoke_element_press_focus_type_pointer_free(self) -> None:
        # Action index 0 is "show-menu", index 1 is "press" -> should pick preferred index 1
        act_prefer = _MockActionIface(["show-menu", "press", "long-press"])
        act_fallback = _MockActionIface(["custom-trigger"])
        comp_focus = _MockComponentIface()
        comp_type = _MockComponentIface()
        edit_insert = _MockEditableTextIface(insert_ok=True)
        txt_caret = _MockTextIface(caret=5, char_count=10)

        edit_fallback = _MockEditableTextIface(insert_ok=False, set_ok=True)
        comp_type2 = _MockComponentIface()

        nodes = [
            _MockAccessible("push-button", "Submit", (10, 10, 100, 40), action_iface=act_prefer),
            _MockAccessible("push-button", "Custom", (120, 10, 100, 40), action_iface=act_fallback),
            _MockAccessible("text", "Notes", (240, 10, 200, 40), component_iface=comp_focus),
            _MockAccessible(
                "entry",
                "Message",
                (10, 80, 300, 40),
                component_iface=comp_type,
                editable_iface=edit_insert,
                text_iface=txt_caret,
            ),
            _MockAccessible(
                "entry",
                "FallbackField",
                (10, 140, 300, 40),
                component_iface=comp_type2,
                editable_iface=edit_fallback,
            ),
        ]
        root = _MockAccessible("frame", "App", (0, 0, 1000, 1000), children=nodes)
        elems = collect_from_accessible_root(root, region_bounds=(0, 0, 1000, 1000), update_cache=True)
        self.assertEqual(len(elems), 5)

        # 1. press picks matching "press" action (index 1)
        r_press = invoke_element(1, op="press")
        self.assertTrue(r_press["ok"])
        self.assertEqual(r_press["action_index"], 1)
        self.assertEqual(r_press["action_name"], "press")
        self.assertEqual(act_prefer.called_indices, [1])

        # 2. press falls back to action index 0 when no standard name matches
        r_press0 = invoke_element(2, op="press")
        self.assertTrue(r_press0["ok"])
        self.assertEqual(r_press0["action_index"], 0)
        self.assertEqual(act_fallback.called_indices, [0])

        # 3. focus invokes Component.grab_focus() directly
        r_focus = invoke_element(3, op="focus")
        self.assertTrue(r_focus["ok"])
        self.assertEqual(comp_focus.focus_calls, 1)

        # 4. type focuses element and inserts UTF-8 text at caret offset via EditableText.insert_text
        r_type = invoke_element(4, op="type", text="café")
        self.assertTrue(r_type["ok"])
        self.assertEqual(r_type["method"], "insert_text")
        self.assertEqual(r_type["position"], 5)
        self.assertTrue(r_type["focused"])
        self.assertEqual(comp_type.focus_calls, 1)
        self.assertEqual(edit_insert.inserts, [(5, "café", len("café".encode("utf-8")))])

        # 5. type falls back to set_text_contents when insert_text returns False
        r_type2 = invoke_element(5, op="type", text="hello world")
        self.assertTrue(r_type2["ok"])
        self.assertEqual(r_type2["method"], "set_text_contents")
        self.assertEqual(comp_type2.focus_calls, 1)
        self.assertEqual(edit_fallback.sets, ["hello world"])

    def test_invoke_element_stale_id_and_fail_soft_errors(self) -> None:
        # Stale / missing ID on empty cache never crashes
        r_empty = invoke_element(1, op="press")
        self.assertFalse(r_empty["ok"])
        self.assertIn("stale", r_empty["error"].lower())

        # Populate snapshot with unsupported interfaces & raising methods
        no_ifaces = _MockAccessible("push-button", "Inert", (10, 10, 80, 30))
        empty_actions = _MockAccessible("push-button", "NoActs", (100, 10, 80, 30), action_iface=_MockActionIface([]))
        raising_act = _MockAccessible(
            "push-button",
            "Boom",
            (200, 10, 80, 30),
            action_iface=_MockActionIface(["click"], raise_on_do=RuntimeError("DBus peer vanished")),
        )
        false_focus = _MockAccessible(
            "text",
            "Unfocusable",
            (300, 10, 80, 30),
            component_iface=_MockComponentIface(result=False),
        )
        root = _MockAccessible(
            "frame",
            "App",
            (0, 0, 1000, 1000),
            children=[no_ifaces, empty_actions, raising_act, false_focus],
        )
        collect_from_accessible_root(root, region_bounds=(0, 0, 1000, 1000), update_cache=True)

        # Unsupported interfaces fail soft cleanly
        self.assertFalse(invoke_element(1, op="press")["ok"])
        self.assertFalse(invoke_element(1, op="focus")["ok"])
        self.assertFalse(invoke_element(1, op="type", text="abc")["ok"])

        # Zero actions fail soft
        r_zero = invoke_element(2, op="press")
        self.assertFalse(r_zero["ok"])
        self.assertIn("no at-spi actions", r_zero["error"].lower())

        # DBus error during do_action caught cleanly
        r_boom = invoke_element(3, op="press")
        self.assertFalse(r_boom["ok"])
        self.assertIn("DBus peer vanished", r_boom["error"])

        # grab_focus returning False
        self.assertFalse(invoke_element(4, op="focus")["ok"])

        # Bad op / invalid IDs
        self.assertFalse(invoke_element(1, op="drag")["ok"])
        self.assertFalse(invoke_element(0, op="press")["ok"])
        self.assertFalse(invoke_element(True, op="press")["ok"])  # type: ignore[arg-type]

        # Snapshot refresh invalidates previous higher IDs
        root2 = _MockAccessible(
            "frame",
            "App2",
            (0, 0, 1000, 1000),
            children=[_MockAccessible("push-button", "OnlyOne", (10, 10, 80, 30), action_iface=_MockActionIface())],
        )
        collect_from_accessible_root(root2, region_bounds=(0, 0, 1000, 1000), update_cache=True)
        self.assertTrue(invoke_element(1, op="press")["ok"])
        self.assertFalse(invoke_element(2, op="press")["ok"])

        # Privacy filter evicts sensitive IDs from cache so Background Mode cannot invoke them
        evict_element_ids([1])
        self.assertIsNone(get_element_by_id(1))
        self.assertFalse(invoke_element(1, op="press")["ok"])

    def test_privacy_filter_evicts_cached_ids_and_cache_thread_safety(self) -> None:
        secret_btn = _MockAccessible("push-button", "Reveal Vault", (200, 200, 80, 30), action_iface=_MockActionIface())
        public_btn = _MockAccessible("push-button", "Public OK", (700, 700, 80, 30), action_iface=_MockActionIface())
        root = _MockAccessible("frame", "Mix", (0, 0, 1000, 1000), children=[secret_btn, public_btn])
        elems = collect_from_accessible_root(root, region_bounds=(0, 0, 1000, 1000), update_cache=True)
        self.assertEqual([e["id"] for e in elems], [1, 2])

        kept = _filter_atspi_against_privacy(elems, [(100, 100, 300, 300)], (0, 0, 1000, 1000))
        self.assertEqual([e["name"] for e in kept], ["Public OK"])
        self.assertIsNone(get_element_by_id(1))
        self.assertFalse(invoke_element(1, op="press")["ok"])
        self.assertTrue(invoke_element(2, op="press")["ok"])

        # Concurrent snapshot refresh + lookup/invoke must never raise
        errors: List[Exception] = []

        def _writer() -> None:
            try:
                for _ in range(30):
                    collect_from_accessible_root(root, region_bounds=(0, 0, 1000, 1000), update_cache=True)
            except Exception as exc:
                errors.append(exc)

        def _reader() -> None:
            try:
                for _ in range(60):
                    get_element_by_id(1)
                    invoke_element(2, op="press")
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_writer), threading.Thread(target=_reader), threading.Thread(target=_reader)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        self.assertEqual(errors, [])


class TestFrameGuard(unittest.TestCase):
    def test_clean_scoped_frame_passes_including_pad_bleed(self) -> None:
        # 400x300 black canvas with bright target window at (100, 60, 180, 140)
        im = Image.new("RGB", (400, 300), (0, 0, 0))
        draw = ImageDraw.Draw(im)
        draw.rectangle([100, 60, 279, 199], fill=(245, 245, 245))
        # Dark background noise <= 24 luminance outside must NOT count as lit
        draw.rectangle([0, 0, 80, 80], fill=(20, 20, 20))
        jpg = _encode_jpeg(im, quality=80)

        guard = FrameGuard()
        self.assertEqual(guard.limit, FRAME_GUARD_DEFAULT_LIMIT)
        self.assertEqual(guard.lit_threshold, FRAME_GUARD_LIT_THRESHOLD)
        self.assertEqual(guard.pad, FRAME_GUARD_DEFAULT_PAD)

        ok, leak = guard.verify(jpg, [(100, 60, 180, 140)])
        self.assertTrue(ok)
        self.assertLessEqual(leak, 0.005)
        st = guard.stats()
        self.assertEqual(st["passed"], 1)
        self.assertEqual(st["blocked"], 0)
        self.assertFalse(st["tripped"])
        self.assertLessEqual(st["worst_leak_frac"], 0.005)

        # Full-frame rect has 0 outside pixels -> 0.0 leak -> passes
        full_bright = Image.new("RGB", (200, 150), (255, 255, 255))
        self.assertEqual(lit_outside_rects(full_bright, [(0, 0, 200, 150)]), 0.0)
        self.assertTrue(guard.check(full_bright, [(0, 0, 200, 150)]))
        self.assertEqual(guard.passed, 2)

        # Multi-window union passes when both windows are listed
        dual = Image.new("RGB", (400, 300), (8, 8, 8))
        d2 = ImageDraw.Draw(dual)
        d2.rectangle([20, 20, 120, 120], fill=(220, 220, 220))
        d2.rectangle([240, 140, 360, 260], fill=(190, 210, 240))
        self.assertTrue(guard.check(dual, [(20, 20, 100, 100), (240, 140, 120, 120)]))
        self.assertEqual(guard.passed, 3)

    def test_leaked_pixels_trip_frame_guard_fail_closed(self) -> None:
        # Bright content leaks well outside target rect (100, 60, 120, 100)
        im = Image.new("RGB", (400, 300), (0, 0, 0))
        draw = ImageDraw.Draw(im)
        draw.rectangle([100, 60, 220, 160], fill=(240, 240, 240))  # allowed window
        draw.rectangle([0, 0, 90, 299], fill=(200, 200, 200))  # leaked sidebar outside!
        jpg = _encode_jpeg(im, quality=85)

        guard = FrameGuard(limit=0.005)
        ok, leak = guard.verify(jpg, [(100, 60, 120, 100)])
        self.assertFalse(ok)
        self.assertGreater(leak, 0.05)
        self.assertEqual(guard.passed, 0)
        self.assertEqual(guard.blocked, 1)
        self.assertTrue(guard.tripped)
        self.assertIsNotNone(guard.trip_reason)
        self.assertAlmostEqual(guard.worst_leak_frac, leak, places=6)

        # Once tripped, even a clean frame is refused fail-closed until reset()
        clean = Image.new("RGB", (400, 300), (0, 0, 0))
        ImageDraw.Draw(clean).rectangle([100, 60, 220, 160], fill=(240, 240, 240))
        self.assertFalse(guard.check(clean, [(100, 60, 120, 100)]))
        self.assertEqual(guard.blocked, 2)

        # Reset clears latch while retaining telemetry unless clear_stats=True
        guard.reset()
        self.assertFalse(guard.tripped)
        self.assertTrue(guard.check(clean, [(100, 60, 120, 100)]))
        self.assertEqual(guard.passed, 1)
        self.assertEqual(guard.blocked, 2)

    def test_empty_rects_and_corrupt_bytes_fail_closed(self) -> None:
        im = Image.new("RGB", (100, 100), (0, 0, 0))
        guard_empty = FrameGuard()
        ok, leak = guard_empty.verify(im, [])
        self.assertFalse(ok)
        self.assertEqual(leak, 1.0)
        self.assertTrue(guard_empty.tripped)

        guard_bad = FrameGuard()
        ok2, leak2 = guard_bad.verify(b"not-a-valid-jpeg", [(0, 0, 100, 100)])
        self.assertFalse(ok2)
        self.assertEqual(leak2, 1.0)
        self.assertTrue(guard_bad.tripped)

    def test_live_screen_stream_frame_guard_integration_and_stats(self) -> None:
        mon = {"name": "eDP-1", "x": 0, "y": 0, "width": 1000, "height": 800, "scale": 1.0, "activeWorkspace": {"id": 1}}
        aw = {
            "address": "0x1",
            "class": "kitty",
            "title": "shell",
            "pid": 111,
            "at": [100, 100],
            "size": [400, 300],
            "workspace": {"id": 1, "name": "1"},
            "mapped": True,
            "hidden": False,
        }
        clients = [aw]

        def _mock_hyprctl(*args: str, **_kwargs: Any) -> str:
            if args and args[0] == "activewindow":
                return json.dumps(aw)
            if args and args[0] == "clients":
                return json.dumps(clients)
            return ""

        # Bright full-monitor desktop image (pixels outside kitty are bright white!)
        bright_desktop = Image.new("RGB", (1000, 800), (240, 240, 240))
        stream = LiveScreenStream(fps=4.0, max_dim=960, quality=80, scope_window="kitty")

        # 1. Normal cropped capture: cropped frame covers kitty exactly -> FrameGuard PASSES
        with (
            mock.patch.object(screen_stream, "get_focused_monitor", return_value=mon),
            mock.patch.object(screen_stream, "hyprctl", side_effect=_mock_hyprctl),
            mock.patch.object(screen_stream, "get_cursor_pos", return_value=(200, 200)),
            mock.patch.object(screen_stream, "collect_atspi_elements", return_value=[]),
            mock.patch.object(stream._screencopy, "capture_output", return_value=bright_desktop.copy()),
        ):
            frame_ok = stream.capture_once()

        self.assertIsNotNone(frame_ok)
        st_ok = stream.stats()
        self.assertIn("frame_guard", st_ok)
        self.assertEqual(st_ok["frame_guard"]["passed"], 1)
        self.assertEqual(st_ok["frame_guard"]["blocked"], 0)
        self.assertFalse(st_ok["frame_guard"]["tripped"])

        # 2. Simulated crop failure (uncropped bright pixels outside kitty rect) -> FrameGuard BLOCKS fail-closed!
        with (
            mock.patch.object(screen_stream, "get_focused_monitor", return_value=mon),
            mock.patch.object(screen_stream, "hyprctl", side_effect=_mock_hyprctl),
            mock.patch.object(screen_stream, "get_cursor_pos", return_value=(200, 200)),
            mock.patch.object(screen_stream, "collect_atspi_elements", return_value=[]),
            mock.patch.object(stream._screencopy, "capture_output", return_value=bright_desktop.copy()),
            mock.patch.object(
                screen_stream,
                "crop_image_to_window",
                side_effect=lambda im, _win, *, monitor_bounds: (im, monitor_bounds),
            ),
        ):
            frame_blocked = stream.capture_once()

        self.assertIsNone(frame_blocked)
        st_blk = stream.stats()
        self.assertEqual(st_blk["frame_guard"]["passed"], 1)
        self.assertEqual(st_blk["frame_guard"]["blocked"], 1)
        self.assertTrue(st_blk["frame_guard"]["tripped"])
        self.assertGreater(st_blk["frame_guard"]["worst_leak_frac"], 0.5)

        # 3. Changing scope resets the FrameGuard trip latch
        stream.set_scope("active")
        self.assertFalse(stream.stats()["frame_guard"]["tripped"])
        stream.stop()


class TestMoatGuardClean(unittest.TestCase):
    def test_no_private_ips_or_hardcoded_home_paths(self) -> None:
        private_ip_re = re.compile(r"\b100\.64\.\d+\.\d+\b")
        hardcoded_user_re = re.compile(r"/home/[a-zA-Z0-9_-]+/")
        for mod in (atspi_tree, screen_stream):
            src = Path(mod.__file__ or "").read_text(encoding="utf-8")
            self.assertIsNone(private_ip_re.search(src), f"Private tailnet IP leaked in {mod.__file__}")
            self.assertIsNone(hardcoded_user_re.search(src), f"Hardcoded home path leaked in {mod.__file__}")


if __name__ == "__main__":
    unittest.main()
