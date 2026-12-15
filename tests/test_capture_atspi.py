"""Unit tests for AT-SPI 2.0 widget collection, Wayland screencopy fallback, privacy shield, and window scoping."""
from __future__ import annotations

import io
import json
import sys
import time
import unittest
from pathlib import Path
from typing import Any, List, Optional, Tuple
from unittest import mock

from PIL import Image, ImageDraw

# Ensure live ~/.local/lib package wins even when test_awdive.py runs first in unittest discover
# and caches the older repo copy of awdive in sys.modules.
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
    INTERACTIVE_ROLES,
    MAX_ELEMENTS,
    _NonQueuingBudgetRunner,
    canonicalize_role,
    collect_atspi_elements,
    collect_from_accessible_root,
    normalize_bbox,
)
from awdive.screen_stream import (
    LiveScreenStream,
    ScreenFrame,
    _PRIVACY_FILL_RGB,
    _filter_atspi_against_privacy,
    apply_privacy_mask,
    collect_privacy_rects,
    crop_image_to_window,
    is_sensitive_window,
    resolve_scope_window,
)


class _MockRect:
    def __init__(self, x: int, y: int, width: int, height: int) -> None:
        self.x = x
        self.y = y
        self.width = width
        self.height = height


class _MockNode:
    def __init__(
        self,
        role_name: str,
        name: str = "",
        rect: Optional[Tuple[int, int, int, int]] = None,
        *,
        visible: bool = True,
        children: Optional[List["_MockNode"]] = None,
        description: str = "",
    ) -> None:
        self._role_name = role_name
        self._name = name
        self._rect = rect
        self._visible = visible
        self._children = children or []
        self._description = description

    def get_role_name(self) -> str:
        return self._role_name

    def get_name(self) -> str:
        return self._name

    def get_description(self) -> str:
        return self._description

    def get_state_set(self) -> set[str]:
        return {"showing", "visible"} if self._visible else set()

    def get_extents(self, _coord_type: Any) -> Optional[_MockRect]:
        if self._rect is None:
            return None
        return _MockRect(*self._rect)

    def get_child_count(self) -> int:
        return len(self._children)

    def get_child_at_index(self, idx: int) -> "_MockNode":
        return self._children[idx]


def _make_jpeg_bytes(im: Image.Image) -> bytes:
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class TestAtspiTree(unittest.TestCase):
    def test_canonicalize_roles(self) -> None:
        for role in INTERACTIVE_ROLES:
            self.assertEqual(canonicalize_role(role), role)
        self.assertEqual(canonicalize_role("button"), "push-button")
        self.assertEqual(canonicalize_role("push button"), "push-button")
        self.assertEqual(canonicalize_role("Toggle Button"), "toggle-button")
        self.assertEqual(canonicalize_role("menu item"), "menu-item")
        self.assertEqual(canonicalize_role("combo_box"), "combo-box")
        self.assertIsNone(canonicalize_role("panel"))
        self.assertIsNone(canonicalize_role("filler"))
        self.assertIsNone(canonicalize_role("label"))
        self.assertIsNone(canonicalize_role(""))

    def test_normalize_bbox_valid_clipped_and_invalid(self) -> None:
        # Exact center box on 1000x1000 region
        self.assertEqual(normalize_bbox(100, 200, 300, 400, 0, 0, 1000, 1000), (100, 200, 300, 400))
        # Non-zero monitor origin and fractional scale
        self.assertEqual(normalize_bbox(100, 50, 960, 540, 100, 50, 1920, 1080), (0, 0, 500, 500))
        # Partially overhanging left/top edge gets clipped cleanly
        clipped = normalize_bbox(-50, 0, 150, 100, 0, 0, 1000, 1000)
        self.assertEqual(clipped, (0, 0, 100, 100))
        # Completely off-screen or bogus INT32_MIN coordinates rejected
        self.assertIsNone(normalize_bbox(-2147483648, -2147483648, 20, 20, 0, 0, 1920, 1080))
        self.assertIsNone(normalize_bbox(2500, 200, 100, 50, 0, 0, 1920, 1080))
        self.assertIsNone(normalize_bbox(100, 100, 0, 20, 0, 0, 1920, 1080))
        self.assertIsNone(normalize_bbox(100, 100, 50, 20, 0, 0, 0, 1080))

    def test_tree_traversal_cap_visibility_and_dedup(self) -> None:
        children: List[_MockNode] = [
            _MockNode("panel", "Container", (0, 0, 1000, 1000)),
            _MockNode("push-button", "Hidden Btn", (10, 10, 80, 30), visible=False),
            _MockNode("button", "Save", (20, 20, 80, 30)),
            _MockNode("push-button", "Save", (20, 20, 80, 30)),  # duplicate
            _MockNode("password-text", "Master Password", (20, 70, 200, 30)),
            _MockNode("link", "", (20, 120, 120, 24), description="Docs Link"),
        ]
        # Add 65 more distinct buttons to test the 50-element cap
        for i in range(65):
            children.append(_MockNode("push-button", f"Btn {i}", (10 + (i % 10) * 90, 200 + (i // 10) * 40, 70, 30)))

        root = _MockNode("frame", "App", (0, 0, 1000, 1000), children=children)
        elements = collect_from_accessible_root(root, region_bounds=(0, 0, 1000, 1000), max_elements=50)

        self.assertEqual(len(elements), MAX_ELEMENTS)
        names = [e["name"] for e in elements]
        self.assertNotIn("Hidden Btn", names)
        self.assertEqual(names.count("Save"), 1)
        self.assertIn("Master Password", names)
        self.assertIn("Docs Link", names)
        for el in elements:
            self.assertEqual(set(el.keys()), {"role", "name", "x", "y", "w", "h"})
            self.assertIn(el["role"], INTERACTIVE_ROLES)
            self.assertGreaterEqual(el["x"], 0)
            self.assertLessEqual(el["x"] + el["w"], 1000)
            self.assertGreaterEqual(el["y"], 0)
            self.assertLessEqual(el["y"] + el["h"], 1000)

    def test_fail_soft_timeout_and_missing_atspi(self) -> None:
        runner = _NonQueuingBudgetRunner()
        t0 = time.monotonic()

        def _slow() -> List[dict[str, Any]]:
            time.sleep(0.25)
            return [{"role": "push-button", "name": "Late", "x": 1, "y": 1, "w": 10, "h": 10}]

        res = runner.run(_slow, timeout_s=0.03)
        elapsed = time.monotonic() - t0
        self.assertEqual(res, [])
        self.assertLess(elapsed, 0.15)
        # While previous slow worker is still busy, concurrent call fails soft immediately
        self.assertEqual(runner.run(lambda: [{"role": "text", "name": "x", "x": 1, "y": 1, "w": 5, "h": 5}], 0.05), [])
        time.sleep(0.25)  # allow slow daemon worker to finish cleanly

        with mock.patch.object(atspi_tree, "_load_atspi", return_value=None):
            self.assertEqual(collect_atspi_elements(region_bounds=(0, 0, 1920, 1080), timeout_ms=50), [])


class TestPrivacyAndScope(unittest.TestCase):
    def test_sensitive_window_detection(self) -> None:
        sensitive_cases = [
            {"class": "Bitwarden", "title": "Bitwarden"},
            {"class": "org.keepassxc.KeePassXC", "title": "vault.kdbx - KeePassXC"},
            {"class": "1Password", "title": "1Password"},
            {"class": "aithersecrets", "title": "AitherSecrets Manager"},
            {"class": "code", "title": ".env.production - project"},
            {"class": "kitty", "title": "vim .env"},
            {"class": "firefox", "title": "Chase Online Banking - Accounts"},
            {"class": "chromium", "title": "New Incognito Tab - Chromium"},
            {"class": "firefox", "title": "Private Browsing — Mozilla Firefox"},
            {"class": "firefox", "title": "2FA Authenticator Setup"},
        ]
        for w in sensitive_cases:
            self.assertTrue(is_sensitive_window(w), f"Expected sensitive: {w}")

        benign_cases = [
            {"class": "antigravity", "title": "README.md - awdive"},
            {"class": "kitty", "title": "bash — ~/projects/app"},
            {"class": "firefox", "title": "GitHub - Python Documentation"},
            {"class": "waybar", "title": "waybar"},
            {"class": "chromium", "title": "Local sandbox preview"},
        ]
        for w in benign_cases:
            self.assertFalse(is_sensitive_window(w), f"Expected non-sensitive: {w}")

    def test_collect_privacy_rects_and_masking(self) -> None:
        clients = [
            {
                "address": "0x1",
                "class": "Bitwarden",
                "title": "Bitwarden",
                "workspace": {"id": 2},
                "mapped": True,
                "hidden": False,
                "at": [100, 100],
                "size": [400, 300],
            },
            {
                "address": "0x2",
                "class": "KeePassXC",
                "title": "Passwords",
                "workspace": {"id": 9},  # different workspace -> ignored
                "mapped": True,
                "hidden": False,
                "at": [600, 100],
                "size": [300, 300],
            },
            {
                "address": "0x3",
                "class": "kitty",
                "title": "bash",
                "workspace": {"id": 2},
                "mapped": True,
                "hidden": False,
                "at": [0, 0],
                "size": [500, 500],
            },
        ]
        rects = collect_privacy_rects(clients, active_workspace_id=2, monitor_bounds=(0, 0, 1000, 1000))
        self.assertEqual(rects, [(100, 100, 400, 300)])

        # Test HiDPI scaling (2000x2000 physical image for 1000x1000 logical monitor)
        im = Image.new("RGB", (2000, 2000), (240, 40, 40))
        masked_im, count = apply_privacy_mask(im, rects, monitor_bounds=(0, 0, 1000, 1000))
        self.assertEqual(count, 1)
        # Inside masked region (logical 300,250 -> physical 600,500) must be blacked out
        self.assertEqual(masked_im.getpixel((600, 500)), _PRIVACY_FILL_RGB)
        # Outside masked region (logical 800,800 -> physical 1600,1600) remains original bright red
        self.assertEqual(masked_im.getpixel((1600, 1600)), (240, 40, 40))

        # AT-SPI elements inside masked rect are filtered out
        elems = [
            {"role": "push-button", "name": "Copy Password", "x": 200, "y": 200, "w": 80, "h": 30},
            {"role": "push-button", "name": "Public Button", "x": 700, "y": 700, "w": 80, "h": 30},
        ]
        kept = _filter_atspi_against_privacy(elems, rects, (0, 0, 1000, 1000))
        self.assertEqual([e["name"] for e in kept], ["Public Button"])

    def test_window_scope_resolution_and_cropping(self) -> None:
        aw = {"class": "kitty", "title": "zsh", "at": [500, 0], "size": [500, 500], "workspace": {"id": 1}}
        clients = [
            aw,
            {"class": "firefox", "title": "Docs", "at": [0, 500], "size": [500, 500], "workspace": {"id": 1}},
        ]
        self.assertIsNone(resolve_scope_window(None, active_window=aw, clients=clients))
        self.assertIsNone(resolve_scope_window("   ", active_window=aw, clients=clients))
        self.assertEqual(resolve_scope_window("active", active_window=aw, clients=clients), aw)
        self.assertEqual(resolve_scope_window("firefox", active_window=aw, clients=clients)["class"], "firefox")
        self.assertIsNone(resolve_scope_window("nonexistent", active_window=aw, clients=clients))

        # Create 4-quadrant colored image (2000x2000 physical for 1000x1000 logical)
        im = Image.new("RGB", (2000, 2000), (0, 0, 0))
        draw = ImageDraw.Draw(im)
        draw.rectangle([1000, 0, 1999, 999], fill=(20, 220, 40))   # top-right = kitty (green)
        draw.rectangle([0, 1000, 999, 1999], fill=(30, 80, 240))   # bottom-left = firefox (blue)

        cropped, new_bounds = crop_image_to_window(im, aw, monitor_bounds=(0, 0, 1000, 1000))
        self.assertEqual(new_bounds, (500, 0, 500, 500))
        self.assertEqual(cropped.size, (1000, 1000))
        self.assertEqual(cropped.getpixel((500, 500)), (20, 220, 40))


class TestLiveScreenStreamIntegration(unittest.TestCase):
    def _mock_hyprctl(self, aw: dict[str, Any], clients: list[dict[str, Any]]):
        def _fn(*args: str, **_kwargs: Any) -> str:
            if args and args[0] == "activewindow":
                return json.dumps(aw)
            if args and args[0] == "clients":
                return json.dumps(clients)
            return ""
        return _fn

    def test_screen_frame_defaults_and_screencopy_vs_grim_stats(self) -> None:
        empty = ScreenFrame(
            ts=0.0, jpeg_bytes=b"", b64_jpeg="", width=10, height=10,
            logical_w=10, logical_h=10, monitor_x=0, monitor_y=0, monitor_name="eDP-1",
        )
        self.assertEqual(empty.atspi_elements, [])
        self.assertEqual(empty.capture_backend, "grim")

        stream = LiveScreenStream(fps=4.0, max_dim=800, quality=75)
        mon = {"name": "eDP-1", "x": 0, "y": 0, "width": 1600, "height": 1000, "scale": 1.0, "activeWorkspace": {"id": 1}}
        aw = {"address": "0xa", "class": "kitty", "title": "shell", "pid": 123, "at": [100, 100], "size": [700, 500], "workspace": {"id": 1, "name": "1"}}
        secret_win = {"address": "0xb", "class": "Bitwarden", "title": "Bitwarden Vault", "pid": 456, "at": [900, 100], "size": [600, 600], "workspace": {"id": 1, "name": "1"}, "mapped": True, "hidden": False}
        clients = [aw, secret_win]

        # Bright white screen so masked dark rectangle is unmistakable even after JPEG compression
        raw_im = Image.new("RGB", (1600, 1000), (250, 250, 250))
        fake_atspi = [
            {"role": "push-button", "name": "Run", "x": 150, "y": 150, "w": 40, "h": 20},
            {"role": "password-text", "name": "Secret", "x": 650, "y": 250, "w": 100, "h": 30},  # inside Bitwarden (900..1500 -> x=562..937)
        ]

        with (
            mock.patch.object(screen_stream, "get_focused_monitor", return_value=mon),
            mock.patch.object(screen_stream, "hyprctl", side_effect=self._mock_hyprctl(aw, clients)),
            mock.patch.object(screen_stream, "get_cursor_pos", return_value=(400, 250)),
            mock.patch.object(screen_stream, "collect_atspi_elements", return_value=fake_atspi),
            mock.patch.object(stream._screencopy, "capture_output", return_value=raw_im.copy()),
        ):
            frame = stream.capture_once()

        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.capture_backend, "screencopy")
        self.assertEqual(frame.privacy_masked_count, 1)
        # Sensitive window title redacted in open_windows
        bw_entry = next(w for w in frame.open_windows if w["class"] == "Bitwarden")
        self.assertEqual(bw_entry["title"], "[REDACTED]")
        # AT-SPI element inside Bitwarden was filtered out; safe button retained
        self.assertEqual([e["name"] for e in frame.atspi_elements], ["Run"])
        # Verify JPEG bytes actually contain the blacked-out rectangle
        decoded = Image.open(io.BytesIO(frame.jpeg_bytes)).convert("RGB")
        # Scaled 1600x1000 -> 800x500; Bitwarden at (900..1500, 100..700) -> (450..750, 50..350)
        masked_px = decoded.getpixel((600, 200))
        unmasked_px = decoded.getpixel((100, 200))
        self.assertLess(sum(masked_px), 90, f"Expected dark masked pixel in JPEG, got {masked_px}")
        self.assertGreater(sum(unmasked_px), 680, f"Expected bright unmasked pixel in JPEG, got {unmasked_px}")

        st = stream.stats()
        self.assertEqual(st["capture_backend"], "screencopy")
        self.assertEqual(st["frames_captured"], 1)
        self.assertTrue(st["privacy_mask"])
        self.assertEqual(st["privacy_masked_count"], 1)
        self.assertEqual(st["atspi_count"], 1)
        self.assertIsNone(st["scope_window"])

        # Now test automatic fallback to grim when screencopy fails + window scope + privacy toggle
        stream.set_privacy_mask(False)
        self.assertEqual(stream.set_scope("kitty"), "kitty")
        grim_proc = mock.Mock(returncode=0, stdout=_make_jpeg_bytes(raw_im))
        with (
            mock.patch.object(screen_stream, "get_focused_monitor", return_value=mon),
            mock.patch.object(screen_stream, "hyprctl", side_effect=self._mock_hyprctl(aw, clients)),
            mock.patch.object(screen_stream, "get_cursor_pos", return_value=(450, 350)),
            mock.patch.object(screen_stream, "collect_atspi_elements", return_value=[]),
            mock.patch.object(stream._screencopy, "capture_output", return_value=None),
            mock.patch.object(screen_stream.subprocess, "run", return_value=grim_proc),
        ):
            frame2 = stream.capture_once()

        self.assertIsNotNone(frame2)
        assert frame2 is not None
        self.assertEqual(frame2.capture_backend, "grim")
        self.assertEqual(frame2.privacy_masked_count, 0)
        self.assertEqual(frame2.scoped_window, "kitty")
        self.assertEqual((frame2.monitor_x, frame2.monitor_y, frame2.logical_w, frame2.logical_h), (100, 100, 700, 500))
        self.assertEqual(frame2.cursor_norm, (500, 500))
        st2 = stream.stats()
        self.assertEqual(st2["capture_backend"], "grim")
        self.assertFalse(st2["privacy_mask"])
        self.assertEqual(st2["scope_window"], "kitty")
        self.assertEqual(st2["frames_captured"], 2)
        # Clearing scope accepts empty string
        self.assertIsNone(stream.set_scope(""))
        self.assertIsNone(stream.stats()["scope_window"])
        stream.stop()


if __name__ == "__main__":
    unittest.main()
