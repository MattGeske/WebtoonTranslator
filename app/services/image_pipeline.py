from __future__ import annotations

import io
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image


@dataclass
class OCRLine:
    bbox: tuple[int, int, int, int]  # (x1, y1, x2, y2)
    text: str
    score: float


def _find_best_gutter_cut(
    arr: np.ndarray,
    target_height: int,
    gutter_std_threshold: float = 6.0,
) -> int:
    """Find a clean horizontal gutter cut near target_height inside arr."""
    h = arr.shape[0]
    min_cut = max(1, int(target_height * 0.70))
    max_cut = min(h - 1, int(target_height * 1.15))
    if min_cut >= max_cut:
        return min(target_height, h)

    window = arr[min_cut:max_cut]
    # Per-row horizontal std averaged across RGB channels
    row_std = np.std(window.astype(np.float32), axis=1).mean(axis=1)

    is_gutter = row_std < gutter_std_threshold
    best_start = -1
    best_len = 0
    cur_start = -1
    cur_len = 0

    for idx, flag in enumerate(is_gutter):
        if flag:
            if cur_start == -1:
                cur_start = idx
                cur_len = 1
            else:
                cur_len += 1
            if cur_len > best_len:
                best_len = cur_len
                best_start = cur_start
        else:
            cur_start = -1
            cur_len = 0

    if best_len >= 4:
        return min_cut + best_start + (best_len // 2)

    # Fallback: cut at the quietest row closest to target_height
    min_row = int(np.argmin(row_std))
    return min_cut + min_row


def stitch_and_smart_slice(
    strip_images: list[bytes],
    target_height: int,
    out_dir: Path,
    jpeg_quality: int = 90,
) -> list[dict[str, Any]]:
    """
    Stream-stitch Naver vertical strips using bounded memory and slice along clean gutters.

    Keeping only a rolling buffer of ~1.3x target_height avoids decoding a full
    100+ strip episode into ~400 MB of raw RGB RAM on low-memory hosts.
    """
    if not strip_images:
        raise ValueError("No strip images provided to stitch.")

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for old_panel in out_dir.glob("panel_*.jpg"):
        old_panel.unlink(missing_ok=True)

    # Determine modal width first by reading only image headers (lazy decode)
    widths: list[int] = []
    for raw in strip_images:
        with Image.open(io.BytesIO(raw)) as im:
            widths.append(im.width)
    target_width = Counter(widths).most_common(1)[0][0]
    if target_width <= 0:
        raise ValueError("Invalid strip image dimensions.")

    max_buf_trigger = int(target_height * 1.15)
    panels: list[dict[str, Any]] = []
    rolling: np.ndarray | None = None
    panel_idx = 0

    def _emit_panel(arr: np.ndarray) -> None:
        nonlocal panel_idx
        if arr.shape[0] <= 0:
            return
        filename = f"panel_{panel_idx:03d}.jpg"
        dest = out_dir / filename
        Image.fromarray(arr, mode="RGB").save(dest, format="JPEG", quality=jpeg_quality, optimize=True)
        panels.append(
            {
                "index": panel_idx,
                "filename": filename,
                "width": int(arr.shape[1]),
                "height": int(arr.shape[0]),
            }
        )
        panel_idx += 1

    for raw in strip_images:
        with Image.open(io.BytesIO(raw)) as im:
            rgb = im.convert("RGB")
            if rgb.width != target_width:
                new_h = max(1, round(rgb.height * (target_width / rgb.width)))
                rgb = rgb.resize((target_width, new_h), Image.Resampling.LANCZOS)
            strip_arr = np.asarray(rgb, dtype=np.uint8)

        rolling = strip_arr if rolling is None else np.vstack((rolling, strip_arr))

        while rolling is not None and rolling.shape[0] >= max_buf_trigger:
            cut_y = _find_best_gutter_cut(rolling, target_height)
            _emit_panel(rolling[:cut_y])
            remainder = rolling[cut_y:]
            rolling = remainder if remainder.shape[0] > 0 else None

    if rolling is not None and rolling.shape[0] > 0:
        while rolling.shape[0] > int(target_height * 1.35):
            cut_y = _find_best_gutter_cut(rolling, target_height)
            _emit_panel(rolling[:cut_y])
            rolling = rolling[cut_y:]
        if rolling.shape[0] > 0:
            _emit_panel(rolling)

    return panels


def sample_bubble_style(
    pil_image: Image.Image,
    bbox: tuple[int, int, int, int],
) -> dict[str, Any]:
    """Sample a 3px perimeter ring around a text box to match speech-bubble color."""
    w, h = pil_image.size
    x1, y1, x2, y2 = bbox
    ox1 = max(0, x1 - 4)
    oy1 = max(0, y1 - 4)
    ox2 = min(w, x2 + 4)
    oy2 = min(h, y2 + 4)

    ix1 = max(0, min(w, x1))
    iy1 = max(0, min(h, y1))
    ix2 = max(0, min(w, x2))
    iy2 = max(0, min(h, y2))

    crop = np.asarray(pil_image.crop((ox1, oy1, ox2, oy2)).convert("RGB"), dtype=np.uint8)
    if crop.size == 0:
        return {
            "bg_color": "#ffffff",
            "text_color": "#141416",
            "bg_alpha": 0.95,
            "is_solid": True,
        }

    mask = np.ones((crop.shape[0], crop.shape[1]), dtype=bool)
    ry1 = max(0, iy1 - oy1)
    ry2 = min(crop.shape[0], iy2 - oy1)
    rx1 = max(0, ix1 - ox1)
    rx2 = min(crop.shape[1], ix2 - ox1)
    if ry2 > ry1 and rx2 > rx1:
        mask[ry1:ry2, rx1:rx2] = False

    ring_pixels = crop[mask]
    if ring_pixels.size == 0:
        ring_pixels = crop.reshape(-1, 3)

    med = np.median(ring_pixels, axis=0)
    r, g, b = int(med[0]), int(med[1]), int(med[2])
    std = float(np.mean(np.std(ring_pixels.astype(np.float32), axis=0)))
    is_solid = std < 28.0

    luminance = 0.299 * r + 0.587 * g + 0.114 * b
    text_color = "#141416" if luminance >= 140 else "#faf8f5"
    bg_alpha = 0.96 if is_solid else 0.86

    return {
        "bg_color": f"#{r:02x}{g:02x}{b:02x}",
        "text_color": text_color,
        "bg_alpha": bg_alpha,
        "is_solid": is_solid,
    }


def _should_merge_boxes(
    a: tuple[int, int, int, int],
    b: tuple[int, int, int, int],
) -> bool:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ah = max(1, ay2 - ay1)
    bh = max(1, by2 - by1)
    if max(ah, bh) > 2.4 * min(ah, bh):
        return False

    avg_h = 0.5 * (ah + bh)
    v_gap = max(0, max(ay1, by1) - min(ay2, by2))
    h_gap = max(0, max(ax1, bx1) - min(ax2, bx2))
    h_overlap = min(ax2, bx2) - max(ax1, bx1)

    if v_gap > 0.85 * avg_h:
        return False
    if h_overlap > 0:
        return True
    return h_gap <= 0.65 * avg_h


def cluster_ocr_lines(
    lines: list[OCRLine],
    img_width: int,
    img_height: int,
    pil_image: Image.Image,
    min_score: float = 0.45,
    id_prefix: str = "p0",
) -> list[dict[str, Any]]:
    """Group nearby OCR lines into unified speech bubbles and sample visual style."""
    valid = [ln for ln in lines if ln.text.strip() and ln.score >= min_score]
    if not valid or img_width <= 0 or img_height <= 0:
        return []

    n = len(valid)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(n):
        for j in range(i + 1, n):
            if _should_merge_boxes(valid[i].bbox, valid[j].bbox):
                union(i, j)

    groups: dict[int, list[OCRLine]] = {}
    for idx, ln in enumerate(valid):
        groups.setdefault(find(idx), []).append(ln)

    bubbles: list[dict[str, Any]] = []
    for cluster in groups.values():
        avg_line_h = sum(max(1, c.bbox[3] - c.bbox[1]) for c in cluster) / len(cluster)
        # Sort lines top-to-bottom in rough baseline bands, then left-to-right
        cluster.sort(key=lambda c: (int(((c.bbox[1] + c.bbox[3]) * 0.5) / max(1.0, avg_line_h * 0.6)), c.bbox[0]))

        x1 = min(c.bbox[0] for c in cluster)
        y1 = min(c.bbox[1] for c in cluster)
        x2 = max(c.bbox[2] for c in cluster)
        y2 = max(c.bbox[3] for c in cluster)

        # Pad slightly so overlay cleanly covers Korean glyphs
        pad = 2
        px1 = max(0, x1 - pad)
        py1 = max(0, y1 - pad)
        px2 = min(img_width, x2 + pad)
        py2 = min(img_height, y2 + pad)

        style = sample_bubble_style(pil_image, (px1, py1, px2, py2))
        text_ko = " ".join(c.text.strip() for c in cluster if c.text.strip())

        bubbles.append(
            {
                "_y1": py1,
                "_x1": px1,
                "x_pct": round((px1 / img_width) * 100.0, 3),
                "y_pct": round((py1 / img_height) * 100.0, 3),
                "w_pct": round(((px2 - px1) / img_width) * 100.0, 3),
                "h_pct": round(((py2 - py1) / img_height) * 100.0, 3),
                "text_ko": text_ko,
                "text_en": "",
                "bg_color": style["bg_color"],
                "text_color": style["text_color"],
                "bg_alpha": style["bg_alpha"],
                "is_solid": style["is_solid"],
            }
        )

    # Reading order for Korean webtoons: top-to-bottom bands (~40px), left-to-right
    band_px = max(24, int(img_height * 0.03))
    bubbles.sort(key=lambda b: (b["_y1"] // band_px, b["_x1"]))
    for idx, b in enumerate(bubbles):
        b.pop("_y1", None)
        b.pop("_x1", None)
        b["id"] = f"{id_prefix}_b{idx}"

    return bubbles
