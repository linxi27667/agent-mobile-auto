"""Set-of-Mark (SoM) visual grounding overlay and image compression for multimodal agents."""

from __future__ import annotations

import io
from typing import Literal

from PIL import Image, ImageDraw, ImageFont

from agent_mobile_auto.snapshot import UIElement, UISnapshot

ImageFormat = Literal["PNG", "JPEG", "WEBP"]

# High-contrast accessible palette for bounding boxes & ref pills
_PALETTE: tuple[tuple[int, int, int], ...] = (
    (220, 38, 38),    # red
    (37, 99, 235),    # blue
    (5, 150, 105),    # emerald
    (217, 119, 6),    # amber
    (124, 58, 237),   # violet
    (13, 148, 136),   # teal
    (219, 39, 119),   # pink
    (79, 70, 229),    # indigo
)


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for candidate in ("DejaVuSans-Bold.ttf", "arialbd.ttf", "Arial.ttf", "LiberationSans-Bold.ttf"):
        try:
            return ImageFont.truetype(candidate, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def render_som_overlay(
    screenshot_bytes: bytes,
    snapshot: UISnapshot,
    *,
    interactive_only: bool = True,
    max_width: int | None = None,
    image_format: ImageFormat = "PNG",
    quality: int = 85,
) -> tuple[bytes, list[dict[str, object]]]:
    """Overlay numbered Set-of-Mark (SoM) boxes onto a device screenshot.

    Automatically handles logical-to-pixel scale ratios (e.g., iOS Retina 2x/3x where
    WDA bounds are in logical points while screenshots are in physical pixels).
    """
    with Image.open(io.BytesIO(screenshot_bytes)) as src_img:
        img = src_img.convert("RGBA")

    img_w, img_h = img.size
    snap_w, snap_h = snapshot.screen_size
    scale_x = (img_w / snap_w) if snap_w > 0 else 1.0
    scale_y = (img_h / snap_h) if snap_h > 0 else 1.0

    # Downscale first if requested so label text stays crisp after resize
    if max_width is not None and max_width > 0 and img_w > max_width:
        resize_ratio = max_width / img_w
        new_w = max(1, int(round(img_w * resize_ratio)))
        new_h = max(1, int(round(img_h * resize_ratio)))
        img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        scale_x *= resize_ratio
        scale_y *= resize_ratio
        img_w, img_h = img.size

    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font_size = max(12, min(20, int(round(img_w / 48))))
    font = _load_font(font_size)
    stroke_w = max(2, int(round(img_w / 360)))

    targets: list[UIElement] = [
        el for el in snapshot.elements if (not interactive_only or el.is_interactive)
    ]
    marks: list[dict[str, object]] = []

    for idx, el in enumerate(targets):
        x1, y1, x2, y2 = el.bounds
        px1 = max(0, min(img_w - 1, int(round(x1 * scale_x))))
        py1 = max(0, min(img_h - 1, int(round(y1 * scale_y))))
        px2 = max(px1 + 1, min(img_w, int(round(x2 * scale_x))))
        py2 = max(py1 + 1, min(img_h, int(round(y2 * scale_y))))

        r, g, b = _PALETTE[idx % len(_PALETTE)]
        # Semi-transparent fill + solid border
        draw.rectangle([px1, py1, px2, py2], fill=(r, g, b, 28), outline=(r, g, b, 235), width=stroke_w)

        tag = el.ref
        bbox = draw.textbbox((0, 0), tag, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        pad_x, pad_y = 4, 2
        pill_w = tw + pad_x * 2
        pill_h = th + pad_y * 2

        lx = min(max(0, px1), max(0, img_w - pill_w))
        ly = py1 - pill_h if py1 >= pill_h else min(py1, max(0, img_h - pill_h))
        draw.rectangle([lx, ly, lx + pill_w, ly + pill_h], fill=(r, g, b, 245))
        draw.text((lx + pad_x, ly + pad_y - bbox[1]), tag, fill=(255, 255, 255, 255), font=font)

        marks.append(
            {
                "ref": el.ref,
                "role": el.role,
                "label": el.label,
                "pixel_bounds": [px1, py1, px2, py2],
            }
        )

    composed = Image.alpha_composite(img, overlay)
    out = io.BytesIO()
    fmt = image_format.upper()
    if fmt == "JPEG":
        composed.convert("RGB").save(out, format="JPEG", quality=quality, optimize=True)
    elif fmt == "WEBP":
        composed.convert("RGB").save(out, format="WEBP", quality=quality)
    else:
        composed.convert("RGB").save(out, format="PNG", optimize=True)
    return out.getvalue(), marks


def compress_screenshot(
    screenshot_bytes: bytes,
    *,
    max_width: int | None = None,
    image_format: ImageFormat = "PNG",
    quality: int = 85,
) -> bytes:
    """Optionally resize and re-encode a raw screenshot to reduce VLM token/bandwidth cost."""
    with Image.open(io.BytesIO(screenshot_bytes)) as src_img:
        img = src_img.convert("RGB")
        if max_width is not None and max_width > 0 and img.width > max_width:
            ratio = max_width / img.width
            img = img.resize(
                (max(1, int(round(img.width * ratio))), max(1, int(round(img.height * ratio)))),
                Image.Resampling.LANCZOS,
            )
        out = io.BytesIO()
        fmt = image_format.upper()
        if fmt == "JPEG":
            img.save(out, format="JPEG", quality=quality, optimize=True)
        elif fmt == "WEBP":
            img.save(out, format="WEBP", quality=quality)
        else:
            img.save(out, format="PNG", optimize=True)
        return out.getvalue()


def frame_dhash(screenshot_bytes: bytes, *, hash_size: int = 8) -> int:
    """Compute a fast 64-bit perceptual difference hash (dHash) for post-action screen diffing."""
    with Image.open(io.BytesIO(screenshot_bytes)) as src_img:
        gray = src_img.convert("L").resize(
            (hash_size + 1, hash_size),
            Image.Resampling.BILINEAR,
        )
        pixels = gray.tobytes()
    bits = 0
    for row in range(hash_size):
        row_start = row * (hash_size + 1)
        for col in range(hash_size):
            bits = (bits << 1) | int(pixels[row_start + col] > pixels[row_start + col + 1])
    return bits


def frame_hamming_distance(hash_a: int, hash_b: int) -> int:
    """Return Hamming bit distance between two perceptual dHash integers."""
    return (hash_a ^ hash_b).bit_count()


def compare_frames(
    before_bytes: bytes,
    after_bytes: bytes,
    *,
    threshold: int = 3,
) -> dict[str, object]:
    """Compare before/after screenshots to verify whether an action visibly changed the UI."""
    h1 = frame_dhash(before_bytes)
    h2 = frame_dhash(after_bytes)
    dist = frame_hamming_distance(h1, h2)
    return {
        "changed": dist >= threshold,
        "hamming_distance": dist,
        "threshold": threshold,
        "before_dhash": f"{h1:016x}",
        "after_dhash": f"{h2:016x}",
    }
