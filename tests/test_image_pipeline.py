from __future__ import annotations

import io
import numpy as np
from PIL import Image, ImageDraw

from app.services.image_pipeline import OCRLine, cluster_ocr_lines, stitch_and_smart_slice


def _encode_jpeg(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def test_stitch_and_smart_slice_prefers_gutters(tmp_path):
    # Create 3 strips (each 400x800, total height 2400) with busy colored bands
    # and clean white horizontal gutters around y=900..980 (global)
    strips: list[bytes] = []
    rng = np.random.default_rng(42)

    for idx in range(3):
        arr = np.full((800, 400, 3), 255, dtype=np.uint8)
        if idx == 0:
            # Busy artwork across 50..780
            arr[50:780, 20:380] = rng.integers(30, 220, size=(730, 360, 3), dtype=np.uint8)
        elif idx == 1:
            # Top 0..180 is pure white gutter (global y=800..980), then busy artwork 220..780
            arr[220:780, 20:380] = rng.integers(20, 200, size=(560, 360, 3), dtype=np.uint8)
        else:
            # Busy artwork 20..750
            arr[20:750, 20:380] = rng.integers(40, 230, size=(730, 360, 3), dtype=np.uint8)
        strips.append(_encode_jpeg(Image.fromarray(arr, mode="RGB")))

    panels = stitch_and_smart_slice(strips, target_height=1000, out_dir=tmp_path)
    assert len(panels) >= 2
    total_h = sum(p["height"] for p in panels)
    assert total_h == 2400
    assert all(p["width"] == 400 for p in panels)
    # First cut should fall inside the clean gutter [800..980] instead of slicing artwork
    assert 790 <= panels[0]["height"] <= 985
    for p in panels:
        assert (tmp_path / p["filename"]).is_file()


def test_cluster_ocr_lines_groups_bubbles_and_samples_color():
    img = Image.new("RGB", (600, 600), (30, 35, 45))
    draw = ImageDraw.Draw(img)
    # Bubble 1: bright white oval/box on top-left
    draw.rectangle([40, 40, 260, 150], fill=(252, 252, 250))
    # Bubble 2: dark speech box on bottom-right
    draw.rectangle([320, 320, 560, 420], fill=(20, 20, 24))

    lines = [
        OCRLine(bbox=(60, 55, 220, 82), text="안녕", score=0.98),
        OCRLine(bbox=(65, 92, 235, 120), text="반가워요!", score=0.96),
        OCRLine(bbox=(345, 350, 520, 385), text="조심해!", score=0.95),
        OCRLine(bbox=(10, 10, 30, 25), text="noise", score=0.2),  # filtered by min_score
    ]

    bubbles = cluster_ocr_lines(lines, 600, 600, img)
    assert len(bubbles) == 2

    b0, b1 = bubbles[0], bubbles[1]
    assert b0["text_ko"] == "안녕 반가워요!"
    assert b0["text_color"] == "#141416"
    assert b0["is_solid"] is True

    assert b1["text_ko"] == "조심해!"
    assert b1["text_color"] == "#faf8f5"
    assert 0 < b0["x_pct"] < b1["x_pct"] < 100
