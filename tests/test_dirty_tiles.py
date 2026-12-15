"""Unit tests for perceptual dirty-tile detection, 32-aligned crops, and LiveScreenStream stats."""
from __future__ import annotations

import base64
import io
import json
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import numpy as np
from PIL import Image, ImageDraw

# Ensure live ~/.local/lib package wins even when unittest discover imports repo copy first.
_LOCAL_LIB = (Path.home() / ".local" / "lib").resolve()
_ROOT = Path(__file__).resolve().parents[1]
if (_LOCAL_LIB / "awdive" / "dirty_tiles.py").exists():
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

from awdive import dirty_tiles, screen_stream
from awdive.dirty_tiles import (
    DirtyTileTracker,
    analyze_frame_diff,
    compute_dirty_rects,
    extract_dirty_crops,
)
from awdive.screen_stream import LiveScreenStream, ScreenFrame


def _make_desktop(width: int = 1920, height: int = 1200, bg: tuple[int, int, int] = (24, 28, 36)) -> Image.Image:
    im = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(im)
    # Subtle static header bar + sidebar to mimic a real desktop
    draw.rectangle([0, 0, width - 1, 48], fill=(16, 20, 28))
    draw.rectangle([0, 48, 220, height - 1], fill=(20, 24, 32))
    return im


def _decode_b64_jpeg(b64_jpeg: str) -> Image.Image:
    raw = base64.b64decode(b64_jpeg.encode("ascii"))
    return Image.open(io.BytesIO(raw)).convert("RGB")


class TestDirtyTilesCore(unittest.TestCase):
    def test_identical_frames_zero_dirty(self) -> None:
        base = _make_desktop(1920, 1200)
        rects, dirty_pct = compute_dirty_rects(base, base.copy())
        self.assertEqual(dirty_pct, 0.0)
        self.assertEqual(rects, [])

        # Also works on numpy RGB and grayscale arrays
        arr = np.asarray(base, dtype=np.uint8)
        res = analyze_frame_diff(arr, arr.copy())
        self.assertEqual(res.dirty_pct, 0.0)
        self.assertEqual(res.delta_score, 0.0)
        self.assertEqual(res.dirty_rects, [])
        self.assertEqual(res.dirty_crops, [])

    def test_sub_threshold_noise_ignored(self) -> None:
        arr1 = np.full((80, 128), 60, dtype=np.uint8)
        arr2 = np.full((80, 128), 62, dtype=np.uint8)  # diff = 2.0 < default 4.0
        rects, dirty_pct = compute_dirty_rects(arr1, arr2, diff_threshold=4.0)
        self.assertEqual(dirty_pct, 0.0)
        self.assertEqual(rects, [])

        # Lowering threshold detects full frame change
        rects_low, dirty_pct_low = compute_dirty_rects(arr1, arr2, diff_threshold=1.5)
        self.assertEqual(dirty_pct_low, 100.0)
        self.assertEqual(len(rects_low), 1)

    def test_localized_button_change_single_tight_rect_and_32_aligned_crop(self) -> None:
        prev_im = _make_desktop(1920, 1200)
        curr_im = prev_im.copy()
        draw = ImageDraw.Draw(curr_im)
        # Draw bright cyan button strictly inside grid col 3 (x=360..480) & row 2 (y=240..360)
        draw.rectangle([380, 265, 468, 325], fill=(0, 235, 255))

        res = analyze_frame_diff(prev_im, curr_im, max_crops=2)
        self.assertGreater(res.dirty_pct, 0.0)
        self.assertLessEqual(res.dirty_pct, 3.0)
        self.assertEqual(len(res.dirty_rects), 1)

        rect = res.dirty_rects[0]
        self.assertEqual(set(rect.keys()), {"x", "y", "w", "h", "score"})
        self.assertGreater(rect["score"], 4.0)
        # Button center normalized: x ~ 424/1920*1000 = 221, y ~ 295/1200*1000 = 246
        self.assertLessEqual(rect["x"], 221)
        self.assertGreaterEqual(rect["x"] + rect["w"], 221)
        self.assertLessEqual(rect["y"], 246)
        self.assertGreaterEqual(rect["y"] + rect["h"], 246)
        self.assertLessEqual(rect["w"], 140)
        self.assertLessEqual(rect["h"], 200)

        # Verify 32-aligned high-res crop
        self.assertEqual(len(res.dirty_crops), 1)
        crop = res.dirty_crops[0]
        self.assertEqual(set(crop.keys()), {"x", "y", "w", "h", "width", "height", "b64_jpeg"})
        self.assertEqual(crop["width"] % 32, 0)
        self.assertEqual(crop["height"] % 32, 0)
        self.assertGreaterEqual(crop["width"], 64)
        self.assertGreaterEqual(crop["height"], 64)
        # Crop normalized box encloses the dirty rect
        self.assertLessEqual(crop["x"], rect["x"])
        self.assertLessEqual(crop["y"], rect["y"])
        self.assertGreaterEqual(crop["x"] + crop["w"], rect["x"] + rect["w"])
        self.assertGreaterEqual(crop["y"] + crop["h"], rect["y"] + rect["h"])

        decoded = _decode_b64_jpeg(crop["b64_jpeg"])
        self.assertEqual(decoded.size, (crop["width"], crop["height"]))
        # Cyan button pixels must be bright inside the decoded crop
        crop_arr = np.asarray(decoded, dtype=np.float32)
        self.assertGreater(float(crop_arr[:, :, 2].max()), 200.0)

    def test_multi_region_merge_and_distant_separation(self) -> None:
        prev_im = _make_desktop(1600, 1000)
        curr_im = prev_im.copy()
        draw = ImageDraw.Draw(curr_im)
        # Grid cell size on 1600x1000 with 16x10 grid = 100x100 px
        # Two nearby changes in top-left: col 1 row 1 and col 3 row 1 (separated by 1 clean col -> merges with merge_gap=1)
        draw.rectangle([110, 110, 190, 190], fill=(245, 245, 245))
        draw.rectangle([310, 110, 390, 190], fill=(245, 245, 245))
        # One distant change in bottom-right: col 14 row 8 (1410..1490, 810..890)
        draw.rectangle([1410, 810, 1490, 890], fill=(255, 220, 40))

        rects, dirty_pct = compute_dirty_rects(prev_im, curr_im, merge_gap=1)
        self.assertEqual(len(rects), 2)
        self.assertGreater(dirty_pct, 0.0)
        self.assertLess(dirty_pct, 10.0)

        # Verify the merged top-left rect spans ~cols 1..3 (x ~ 62..250) and distant rect is near x ~ 875
        xs = sorted(r["x"] for r in rects)
        self.assertLess(xs[0], 100)
        self.assertGreater(xs[1], 800)

        # Verify non-overlapping rects
        a, b = rects[0], rects[1]
        disjoint = (
            a["x"] + a["w"] <= b["x"]
            or b["x"] + b["w"] <= a["x"]
            or a["y"] + a["h"] <= b["y"]
            or b["y"] + b["h"] <= a["y"]
        )
        self.assertTrue(disjoint)

        # With merge_gap=0, the 1-cell-separated top-left regions stay separate -> 3 rects
        rects_strict, _ = compute_dirty_rects(prev_im, curr_im, merge_gap=0)
        self.assertEqual(len(rects_strict), 3)

        # max_crops=2 caps extracted crops at 2 even when 3 dirty rects exist
        crops = extract_dirty_crops(curr_im, rects_strict, max_crops=2)
        self.assertEqual(len(crops), 2)
        for crop in crops:
            self.assertEqual(crop["width"] % 32, 0)
            self.assertEqual(crop["height"] % 32, 0)

    def test_first_frame_and_edge_crop_alignment(self) -> None:
        tracker = DirtyTileTracker(max_crops=2)
        frame1 = _make_desktop(1280, 800)
        res1 = tracker.update(frame1)
        self.assertEqual(res1.dirty_pct, 100.0)
        self.assertEqual(res1.delta_score, 100.0)
        self.assertEqual(res1.dirty_rects, [])
        self.assertEqual(res1.dirty_crops, [])

        # Identical second frame -> 0% dirty
        res2 = tracker.update(frame1.copy())
        self.assertEqual(res2.dirty_pct, 0.0)
        self.assertEqual(res2.dirty_rects, [])
        self.assertEqual(res2.dirty_crops, [])

        # Tiny source image (< 32px) still yields 32-aligned crop
        tiny = Image.new("RGB", (20, 18), (120, 180, 240))
        tiny_crops = extract_dirty_crops(tiny, [{"x": 0, "y": 0, "w": 1000, "h": 1000, "score": 50.0}])
        self.assertEqual(len(tiny_crops), 1)
        self.assertEqual(tiny_crops[0]["width"] % 32, 0)
        self.assertEqual(tiny_crops[0]["height"] % 32, 0)

        # Large rect exceeding max_crop_dim stays 32-aligned and bounded
        large_crops = extract_dirty_crops(
            frame1,
            [{"x": 0, "y": 0, "w": 1000, "h": 1000, "score": 90.0}],
            max_crop_dim=640,
        )
        self.assertEqual(len(large_crops), 1)
        self.assertLessEqual(large_crops[0]["width"], 640)
        self.assertLessEqual(large_crops[0]["height"], 640)
        self.assertEqual(large_crops[0]["width"] % 32, 0)
        self.assertEqual(large_crops[0]["height"] % 32, 0)


class TestScreenStreamDirtyTilesIntegration(unittest.TestCase):
    def _mock_hyprctl(self, aw: dict[str, Any], clients: list[dict[str, Any]]):
        def _fn(*args: str, **_kwargs: Any) -> str:
            if args and args[0] == "activewindow":
                return json.dumps(aw)
            if args and args[0] == "clients":
                return json.dumps(clients)
            return ""
        return _fn

    def test_screen_frame_defaults_and_live_stream_dirty_stats(self) -> None:
        default_frame = ScreenFrame(
            ts=0.0,
            jpeg_bytes=b"",
            b64_jpeg="",
            width=100,
            height=100,
            logical_w=100,
            logical_h=100,
            monitor_x=0,
            monitor_y=0,
            monitor_name="eDP-1",
        )
        self.assertEqual(default_frame.dirty_rects, [])
        self.assertEqual(default_frame.dirty_crops, [])
        self.assertEqual(default_frame.dirty_pct, 100.0)

        stream = LiveScreenStream(fps=4.0, max_dim=960, quality=75)
        mon = {"name": "eDP-1", "x": 0, "y": 0, "width": 1920, "height": 1200, "scale": 1.0, "activeWorkspace": {"id": 1}}
        aw = {"address": "0x1", "class": "kitty", "title": "terminal", "pid": 101, "at": [0, 0], "size": [1920, 1200], "workspace": {"id": 1, "name": "1"}}
        clients = [aw]

        base_im = _make_desktop(1920, 1200)
        changed_im = base_im.copy()
        ImageDraw.Draw(changed_im).rectangle([1340, 260, 1460, 340], fill=(255, 240, 80))

        # Capture sequence: frame 1 (first), frame 2 (identical), frame 3 (localized button change), frame 4 (after set_scope reset)
        capture_seq = [base_im.copy(), base_im.copy(), changed_im.copy(), changed_im.copy()]
        with (
            mock.patch.object(screen_stream, "get_focused_monitor", return_value=mon),
            mock.patch.object(screen_stream, "hyprctl", side_effect=self._mock_hyprctl(aw, clients)),
            mock.patch.object(screen_stream, "get_cursor_pos", return_value=(960, 600)),
            mock.patch.object(screen_stream, "collect_atspi_elements", return_value=[]),
            mock.patch.object(stream._screencopy, "capture_output", side_effect=capture_seq),
        ):
            f1 = stream.capture_once()
            st1 = stream.stats()

            f2 = stream.capture_once()
            st2 = stream.stats()

            f3 = stream.capture_once()
            st3 = stream.stats()

            stream.set_scope("kitty")
            f4 = stream.capture_once()
            st4 = stream.stats()

        assert f1 is not None and f2 is not None and f3 is not None and f4 is not None

        # Frame 1: first frame -> 100% dirty, empty crops
        self.assertEqual(f1.dirty_pct, 100.0)
        self.assertEqual(f1.dirty_rects, [])
        self.assertEqual(f1.dirty_crops, [])
        self.assertEqual(st1["dirty_pct"], 100.0)
        self.assertEqual(st1["dirty_rect_count"], 0)

        # Frame 2: identical -> 0% dirty, 0 rects, 0 crops
        self.assertEqual(f2.dirty_pct, 0.0)
        self.assertEqual(f2.dirty_rects, [])
        self.assertEqual(f2.dirty_crops, [])
        self.assertEqual(st2["dirty_pct"], 0.0)
        self.assertEqual(st2["dirty_rect_count"], 0)

        # Frame 3: localized change -> 1 tight dirty rect + 1 32-aligned full-res crop
        self.assertGreater(f3.dirty_pct, 0.0)
        self.assertLess(f3.dirty_pct, 10.0)
        self.assertEqual(len(f3.dirty_rects), 1)
        self.assertEqual(len(f3.dirty_crops), 1)
        self.assertEqual(f3.dirty_crops[0]["width"] % 32, 0)
        self.assertEqual(f3.dirty_crops[0]["height"] % 32, 0)
        # Main frame was downscaled to max_dim=960, while crop was extracted from full 1920x1200 resolution
        self.assertEqual((f3.width, f3.height), (960, 600))
        self.assertGreaterEqual(f3.dirty_crops[0]["width"], 160)
        self.assertEqual(st3["dirty_pct"], f3.dirty_pct)
        self.assertEqual(st3["dirty_rect_count"], 1)
        self.assertIn("dirty_ms", st3)

        # Frame 4: after set_scope() reset -> treated as fresh 100% dirty frame with empty crops
        self.assertEqual(f4.dirty_pct, 100.0)
        self.assertEqual(f4.dirty_rects, [])
        self.assertEqual(f4.dirty_crops, [])
        self.assertEqual(st4["dirty_pct"], 100.0)
        self.assertEqual(st4["dirty_rect_count"], 0)
        stream.stop()


if __name__ == "__main__":
    unittest.main()
