"""Fast perceptual dirty-tile change detection and 32-aligned high-res crop extraction."""
from __future__ import annotations

import base64
import io
import math
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple, Union

import numpy as np
from PIL import Image

DEFAULT_GRID_COLS = 16
DEFAULT_GRID_ROWS = 10
DEFAULT_BLOCK_SIZE = 8
DEFAULT_DIFF_THRESHOLD = 4.0
DEFAULT_MERGE_GAP = 1
DEFAULT_MAX_RECTS = 8
DEFAULT_MAX_CROPS = 2
DEFAULT_CROP_ALIGN = 32
DEFAULT_MIN_CROP_DIM = 64
DEFAULT_MAX_CROP_DIM = 640
DEFAULT_CROP_QUALITY = 84
DEFAULT_CROP_MAX_DIRTY_PCT = 90.0

FrameInput = Union[Image.Image, np.ndarray]


@dataclass
class DirtyTileResult:
    """Result of comparing two consecutive frames on a perceptual tile grid."""

    dirty_rects: List[Dict[str, Any]] = field(default_factory=list)
    dirty_crops: List[Dict[str, Any]] = field(default_factory=list)
    dirty_pct: float = 100.0
    delta_score: float = 100.0
    dirty_tiles: int = 0
    total_tiles: int = DEFAULT_GRID_COLS * DEFAULT_GRID_ROWS
    elapsed_ms: float = 0.0


def _ensure_pil_rgb(frame: FrameInput) -> Image.Image:
    if isinstance(frame, Image.Image):
        return frame if frame.mode == "RGB" else frame.convert("RGB")
    arr = np.asarray(frame)
    if arr.dtype != np.uint8:
        arr = np.clip(arr, 0, 255).astype(np.uint8)
    return Image.fromarray(arr).convert("RGB")


def to_gray_thumbnail(
    frame: FrameInput,
    *,
    grid_cols: int = DEFAULT_GRID_COLS,
    grid_rows: int = DEFAULT_GRID_ROWS,
    block_size: int = DEFAULT_BLOCK_SIZE,
) -> np.ndarray:
    """Convert a PIL Image or numpy array into a float32 grayscale thumbnail `(H, W)`."""
    cols = max(1, int(grid_cols))
    rows = max(1, int(grid_rows))
    blk = max(1, int(block_size))
    tw = cols * blk
    th = rows * blk

    if isinstance(frame, np.ndarray):
        if frame.ndim == 2 and frame.shape == (th, tw):
            return np.asarray(frame, dtype=np.float32)
        if frame.ndim == 2:
            src = frame if frame.dtype == np.uint8 else np.clip(frame, 0, 255).astype(np.uint8)
            im = Image.fromarray(src, mode="L")
            resample = Image.Resampling.BOX if (im.width > tw or im.height > th) else Image.Resampling.BILINEAR
            return np.asarray(im.resize((tw, th), resample), dtype=np.float32)
        if frame.ndim == 3:
            src = frame if frame.dtype == np.uint8 else np.clip(frame, 0, 255).astype(np.uint8)
            im = Image.fromarray(src)
            if im.size != (tw, th):
                resample = Image.Resampling.BOX if (im.width > tw or im.height > th) else Image.Resampling.BILINEAR
                im = im.resize((tw, th), resample)
            if im.mode != "L":
                im = im.convert("L")
            return np.asarray(im, dtype=np.float32)
        raise ValueError(f"Unsupported frame ndarray shape: {frame.shape!r}")

    if isinstance(frame, Image.Image):
        im = frame
        if im.size != (tw, th):
            resample = Image.Resampling.BOX if (im.width > tw or im.height > th) else Image.Resampling.BILINEAR
            im = im.resize((tw, th), resample)
        if im.mode != "L":
            im = im.convert("L")
        return np.asarray(im, dtype=np.float32)

    raise TypeError(f"Expected PIL.Image.Image or numpy.ndarray, got {type(frame).__name__}")


def _merge_dirty_grid(
    dirty_mask: np.ndarray,
    tile_scores: np.ndarray,
    *,
    merge_gap: int = DEFAULT_MERGE_GAP,
    max_rects: int = DEFAULT_MAX_RECTS,
) -> List[Dict[str, Any]]:
    """Group dirty grid cells into merged, non-overlapping normalized 0..1000 bounding boxes."""
    grid_rows, grid_cols = dirty_mask.shape
    gap = max(0, int(merge_gap))

    # 1) 8-connected components on the coarse tile grid
    visited = np.zeros_like(dirty_mask, dtype=bool)
    boxes: List[List[int]] = []  # [r0, c0, r1, c1] inclusive

    for r in range(grid_rows):
        for c in range(grid_cols):
            if not dirty_mask[r, c] or visited[r, c]:
                continue
            q: deque[Tuple[int, int]] = deque([(r, c)])
            visited[r, c] = True
            r0 = r1 = r
            c0 = c1 = c
            while q:
                cr, cc = q.popleft()
                if cr < r0:
                    r0 = cr
                if cr > r1:
                    r1 = cr
                if cc < c0:
                    c0 = cc
                if cc > c1:
                    c1 = cc
                for dr in (-1, 0, 1):
                    nr = cr + dr
                    if nr < 0 or nr >= grid_rows:
                        continue
                    for dc in (-1, 0, 1):
                        if dr == 0 and dc == 0:
                            continue
                        nc = cc + dc
                        if 0 <= nc < grid_cols and dirty_mask[nr, nc] and not visited[nr, nc]:
                            visited[nr, nc] = True
                            q.append((nr, nc))
            boxes.append([r0, c0, r1, c1])

    if not boxes:
        return []

    # 2) Iteratively merge boxes that overlap or fall within `merge_gap` grid cells
    merged = True
    while merged and len(boxes) > 1:
        merged = False
        i = 0
        while i < len(boxes):
            a = boxes[i]
            j = i + 1
            while j < len(boxes):
                b = boxes[j]
                if (
                    a[1] <= b[3] + 1 + gap
                    and b[1] <= a[3] + 1 + gap
                    and a[0] <= b[2] + 1 + gap
                    and b[0] <= a[2] + 1 + gap
                ):
                    a[0] = min(a[0], b[0])
                    a[1] = min(a[1], b[1])
                    a[2] = max(a[2], b[2])
                    a[3] = max(a[3], b[3])
                    boxes.pop(j)
                    merged = True
                else:
                    j += 1
            i += 1

    # 3) Convert merged tile boxes into normalized 0..1000 dicts ranked by perceptual weight
    ranked: List[Tuple[float, float, int, Dict[str, Any]]] = []
    for r0, c0, r1, c1 in boxes:
        sub_mask = dirty_mask[r0 : r1 + 1, c0 : c1 + 1]
        sub_scores = tile_scores[r0 : r1 + 1, c0 : c1 + 1]
        active_scores = sub_scores[sub_mask]
        dirty_count = int(active_scores.size)
        score = float(np.mean(active_scores)) if dirty_count > 0 else 0.0

        x0 = max(0, min(999, int(round(c0 * 1000.0 / grid_cols))))
        y0 = max(0, min(999, int(round(r0 * 1000.0 / grid_rows))))
        x1 = max(x0 + 1, min(1000, int(round((c1 + 1) * 1000.0 / grid_cols))))
        y1 = max(y0 + 1, min(1000, int(round((r1 + 1) * 1000.0 / grid_rows))))
        rect = {
            "x": x0,
            "y": y0,
            "w": x1 - x0,
            "h": y1 - y0,
            "score": round(score, 2),
        }
        weight = score * float(dirty_count)
        area = (x1 - x0) * (y1 - y0)
        ranked.append((weight, score, area, rect))

    ranked.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    cap = max(1, int(max_rects))
    return [item[3] for item in ranked[:cap]]


def _compute_from_thumbs(
    prev_thumb: np.ndarray,
    curr_thumb: np.ndarray,
    *,
    grid_cols: int = DEFAULT_GRID_COLS,
    grid_rows: int = DEFAULT_GRID_ROWS,
    block_size: int = DEFAULT_BLOCK_SIZE,
    diff_threshold: float = DEFAULT_DIFF_THRESHOLD,
    merge_gap: int = DEFAULT_MERGE_GAP,
    max_rects: int = DEFAULT_MAX_RECTS,
) -> Tuple[List[Dict[str, Any]], float, float, int]:
    """Compute dirty rects, dirty_pct, global delta_score, and dirty tile count from thumbnails."""
    abs_diff = np.abs(curr_thumb - prev_thumb)
    delta_score = float(np.mean(abs_diff))
    tile_scores = abs_diff.reshape(grid_rows, block_size, grid_cols, block_size).mean(axis=(1, 3))
    dirty_mask = tile_scores >= float(diff_threshold)
    dirty_tiles = int(np.count_nonzero(dirty_mask))
    total_tiles = grid_rows * grid_cols
    if dirty_tiles == 0:
        return ([], 0.0, round(delta_score, 2), 0)
    dirty_pct = round(100.0 * dirty_tiles / float(total_tiles), 2)
    rects = _merge_dirty_grid(dirty_mask, tile_scores, merge_gap=merge_gap, max_rects=max_rects)
    return (rects, dirty_pct, round(delta_score, 2), dirty_tiles)


def compute_dirty_rects(
    prev_frame: FrameInput,
    curr_frame: FrameInput,
    *,
    grid_cols: int = DEFAULT_GRID_COLS,
    grid_rows: int = DEFAULT_GRID_ROWS,
    block_size: int = DEFAULT_BLOCK_SIZE,
    diff_threshold: float = DEFAULT_DIFF_THRESHOLD,
    merge_gap: int = DEFAULT_MERGE_GAP,
    max_rects: int = DEFAULT_MAX_RECTS,
) -> Tuple[List[Dict[str, Any]], float]:
    """Compute merged normalized 0..1000 dirty rects and dirty_pct (0..100) between two frames."""
    prev_thumb = to_gray_thumbnail(prev_frame, grid_cols=grid_cols, grid_rows=grid_rows, block_size=block_size)
    curr_thumb = to_gray_thumbnail(curr_frame, grid_cols=grid_cols, grid_rows=grid_rows, block_size=block_size)
    rects, dirty_pct, _, _ = _compute_from_thumbs(
        prev_thumb,
        curr_thumb,
        grid_cols=grid_cols,
        grid_rows=grid_rows,
        block_size=block_size,
        diff_threshold=diff_threshold,
        merge_gap=merge_gap,
        max_rects=max_rects,
    )
    return (rects, dirty_pct)


def _align_span(start: int, end: int, limit: int, *, min_dim: int, align: int) -> Tuple[int, int]:
    """Expand/center pixel span `[start, end)` within `[0, limit]` to an `align`-multiple length."""
    span = max(1, end - start)
    target = max(span, min(min_dim, limit))
    if align > 1:
        aligned_up = ((target + align - 1) // align) * align
        if aligned_up <= limit:
            target = aligned_up
        else:
            aligned_down = (limit // align) * align
            target = aligned_down if aligned_down >= align else limit
    target = max(1, min(limit, target))

    center = (start + end) // 2
    c0 = center - target // 2
    if c0 < 0:
        c0 = 0
    if c0 + target > limit:
        c0 = max(0, limit - target)
    return (c0, c0 + target)


def extract_dirty_crops(
    image: FrameInput,
    dirty_rects: List[Dict[str, Any]],
    *,
    max_crops: int = DEFAULT_MAX_CROPS,
    pad_norm: int = 16,
    align: int = DEFAULT_CROP_ALIGN,
    min_crop_dim: int = DEFAULT_MIN_CROP_DIM,
    max_crop_dim: int = DEFAULT_MAX_CROP_DIM,
    quality: int = DEFAULT_CROP_QUALITY,
) -> List[Dict[str, Any]]:
    """Extract up to `max_crops` high-resolution 32-aligned JPEG crops for changed regions."""
    if not dirty_rects or max_crops <= 0:
        return []
    im = _ensure_pil_rgb(image)
    img_w, img_h = im.size
    if img_w <= 0 or img_h <= 0:
        return []

    align_step = max(1, int(align))
    min_dim = max(align_step, int(min_crop_dim))
    max_dim = max(align_step, int(max_crop_dim))
    pad = max(0, int(pad_norm))
    jpeg_q = max(45, min(95, int(quality)))

    crops: List[Dict[str, Any]] = []
    for rect in dirty_rects[: int(max_crops)]:
        try:
            rx = int(rect.get("x", 0))
            ry = int(rect.get("y", 0))
            rw = int(rect.get("w", 0))
            rh = int(rect.get("h", 0))
        except (TypeError, ValueError):
            continue
        if rw <= 0 or rh <= 0:
            continue

        nx1 = max(0, rx - pad)
        ny1 = max(0, ry - pad)
        nx2 = min(1000, rx + rw + pad)
        ny2 = min(1000, ry + rh + pad)

        px1 = max(0, min(img_w - 1, int(math.floor(nx1 * img_w / 1000.0))))
        py1 = max(0, min(img_h - 1, int(math.floor(ny1 * img_h / 1000.0))))
        px2 = max(px1 + 1, min(img_w, int(math.ceil(nx2 * img_w / 1000.0))))
        py2 = max(py1 + 1, min(img_h, int(math.ceil(ny2 * img_h / 1000.0))))

        cx1, cx2 = _align_span(px1, px2, img_w, min_dim=min_dim, align=align_step)
        cy1, cy2 = _align_span(py1, py2, img_h, min_dim=min_dim, align=align_step)
        crop_im = im.crop((cx1, cy1, cx2, cy2))

        cw, ch = crop_im.size
        if max(cw, ch) > max_dim:
            scale = max_dim / float(max(cw, ch))
            rw_px = max(align_step, int(round((cw * scale) / align_step)) * align_step)
            rh_px = max(align_step, int(round((ch * scale) / align_step)) * align_step)
            max_aligned = max(align_step, (max_dim // align_step) * align_step)
            rw_px = min(rw_px, max_aligned)
            rh_px = min(rh_px, max_aligned)
            crop_im = crop_im.resize((rw_px, rh_px), Image.Resampling.BILINEAR)
        elif align_step > 1 and (cw % align_step != 0 or ch % align_step != 0):
            # Only happens when the entire source image is smaller than `align_step`
            rw_px = max(align_step, ((cw + align_step - 1) // align_step) * align_step)
            rh_px = max(align_step, ((ch + align_step - 1) // align_step) * align_step)
            crop_im = crop_im.resize((rw_px, rh_px), Image.Resampling.BILINEAR)

        out = io.BytesIO()
        crop_im.save(out, format="JPEG", quality=jpeg_q, optimize=False)
        b64_jpeg = base64.b64encode(out.getvalue()).decode("ascii")

        out_x = max(0, min(999, int(round(cx1 * 1000.0 / img_w))))
        out_y = max(0, min(999, int(round(cy1 * 1000.0 / img_h))))
        out_x2 = max(out_x + 1, min(1000, int(round(cx2 * 1000.0 / img_w))))
        out_y2 = max(out_y + 1, min(1000, int(round(cy2 * 1000.0 / img_h))))

        crops.append(
            {
                "x": out_x,
                "y": out_y,
                "w": out_x2 - out_x,
                "h": out_y2 - out_y,
                "width": crop_im.width,
                "height": crop_im.height,
                "b64_jpeg": b64_jpeg,
            }
        )
    return crops


def analyze_frame_diff(
    prev_frame: Optional[FrameInput],
    curr_frame: FrameInput,
    *,
    full_image: Optional[FrameInput] = None,
    grid_cols: int = DEFAULT_GRID_COLS,
    grid_rows: int = DEFAULT_GRID_ROWS,
    block_size: int = DEFAULT_BLOCK_SIZE,
    diff_threshold: float = DEFAULT_DIFF_THRESHOLD,
    merge_gap: int = DEFAULT_MERGE_GAP,
    max_rects: int = DEFAULT_MAX_RECTS,
    max_crops: int = DEFAULT_MAX_CROPS,
    align: int = DEFAULT_CROP_ALIGN,
    quality: int = DEFAULT_CROP_QUALITY,
    crop_max_dirty_pct: float = DEFAULT_CROP_MAX_DIRTY_PCT,
) -> DirtyTileResult:
    """Compute dirty rects, dirty_pct, delta_score, and optional 32-aligned JPEG crops."""
    t0 = time.monotonic()
    total_tiles = max(1, int(grid_cols)) * max(1, int(grid_rows))
    if prev_frame is None:
        return DirtyTileResult(
            dirty_rects=[],
            dirty_crops=[],
            dirty_pct=100.0,
            delta_score=100.0,
            dirty_tiles=total_tiles,
            total_tiles=total_tiles,
            elapsed_ms=round((time.monotonic() - t0) * 1000.0, 3),
        )

    prev_thumb = to_gray_thumbnail(prev_frame, grid_cols=grid_cols, grid_rows=grid_rows, block_size=block_size)
    curr_thumb = to_gray_thumbnail(curr_frame, grid_cols=grid_cols, grid_rows=grid_rows, block_size=block_size)
    rects, dirty_pct, delta_score, dirty_tiles = _compute_from_thumbs(
        prev_thumb,
        curr_thumb,
        grid_cols=grid_cols,
        grid_rows=grid_rows,
        block_size=block_size,
        diff_threshold=diff_threshold,
        merge_gap=merge_gap,
        max_rects=max_rects,
    )

    crops: List[Dict[str, Any]] = []
    if rects and max_crops > 0 and dirty_pct < float(crop_max_dirty_pct):
        crop_src = full_image if full_image is not None else curr_frame
        crops = extract_dirty_crops(
            crop_src,
            rects,
            max_crops=max_crops,
            align=align,
            quality=quality,
        )

    return DirtyTileResult(
        dirty_rects=rects,
        dirty_crops=crops,
        dirty_pct=dirty_pct,
        delta_score=delta_score,
        dirty_tiles=dirty_tiles,
        total_tiles=total_tiles,
        elapsed_ms=round((time.monotonic() - t0) * 1000.0, 3),
    )


class DirtyTileTracker:
    """Stateful consecutive-frame dirty-tile tracker used by LiveScreenStream."""

    def __init__(
        self,
        *,
        grid_cols: int = DEFAULT_GRID_COLS,
        grid_rows: int = DEFAULT_GRID_ROWS,
        block_size: int = DEFAULT_BLOCK_SIZE,
        diff_threshold: float = DEFAULT_DIFF_THRESHOLD,
        merge_gap: int = DEFAULT_MERGE_GAP,
        max_rects: int = DEFAULT_MAX_RECTS,
        max_crops: int = DEFAULT_MAX_CROPS,
        align: int = DEFAULT_CROP_ALIGN,
        quality: int = DEFAULT_CROP_QUALITY,
        crop_max_dirty_pct: float = DEFAULT_CROP_MAX_DIRTY_PCT,
    ) -> None:
        self.grid_cols = max(1, int(grid_cols))
        self.grid_rows = max(1, int(grid_rows))
        self.block_size = max(1, int(block_size))
        self.diff_threshold = float(diff_threshold)
        self.merge_gap = max(0, int(merge_gap))
        self.max_rects = max(1, int(max_rects))
        self.max_crops = max(0, int(max_crops))
        self.align = max(1, int(align))
        self.quality = max(45, min(95, int(quality)))
        self.crop_max_dirty_pct = float(crop_max_dirty_pct)
        self._prev_thumb: Optional[np.ndarray] = None

    @property
    def prev_thumb(self) -> Optional[np.ndarray]:
        return self._prev_thumb

    def reset(self) -> None:
        """Clear previous frame state so the next frame is treated as 100% dirty."""
        self._prev_thumb = None

    def update(
        self,
        frame: FrameInput,
        *,
        full_image: Optional[FrameInput] = None,
        extract_crops: bool = True,
    ) -> DirtyTileResult:
        """Compare `frame` against the previous frame, advance state, and return dirty-tile info."""
        t0 = time.monotonic()
        curr_thumb = to_gray_thumbnail(
            frame,
            grid_cols=self.grid_cols,
            grid_rows=self.grid_rows,
            block_size=self.block_size,
        )
        total_tiles = self.grid_cols * self.grid_rows

        if self._prev_thumb is None or self._prev_thumb.shape != curr_thumb.shape:
            self._prev_thumb = curr_thumb
            return DirtyTileResult(
                dirty_rects=[],
                dirty_crops=[],
                dirty_pct=100.0,
                delta_score=100.0,
                dirty_tiles=total_tiles,
                total_tiles=total_tiles,
                elapsed_ms=round((time.monotonic() - t0) * 1000.0, 3),
            )

        rects, dirty_pct, delta_score, dirty_tiles = _compute_from_thumbs(
            self._prev_thumb,
            curr_thumb,
            grid_cols=self.grid_cols,
            grid_rows=self.grid_rows,
            block_size=self.block_size,
            diff_threshold=self.diff_threshold,
            merge_gap=self.merge_gap,
            max_rects=self.max_rects,
        )
        self._prev_thumb = curr_thumb

        crops: List[Dict[str, Any]] = []
        if extract_crops and rects and self.max_crops > 0 and dirty_pct < self.crop_max_dirty_pct:
            crop_src = full_image if full_image is not None else frame
            crops = extract_dirty_crops(
                crop_src,
                rects,
                max_crops=self.max_crops,
                align=self.align,
                quality=self.quality,
            )

        return DirtyTileResult(
            dirty_rects=rects,
            dirty_crops=crops,
            dirty_pct=dirty_pct,
            delta_score=delta_score,
            dirty_tiles=dirty_tiles,
            total_tiles=total_tiles,
            elapsed_ms=round((time.monotonic() - t0) * 1000.0, 3),
        )
