#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Image post-processing for dsh-textbook-mineru (Task 3).

Pipeline per image:
  1. strip a top scan grey line (mean grey in [200, 235]) that spans nearly
     the whole width;
  2. drop bottom caption / broken glyph fragments using a deterministic
     heuristic on row occupancy;
  3. crop non-white bounding box (threshold default 215, 238 for faint line
     art) with a white margin of `pad` px on all four sides;
  4. write the target physical width DPI into the PNG so that the image is
     `width_cm` wide in Word without resampling;
  5. optionally build montage.png (thumbnail grid + file labels).

CLI (adjudicated): --src <images dir or middle.json> --out-dir DIR
  [--width-cm 11.5] [--thr 215] [--pad 24] [--montage] [--overrides JSON]
  [--no-strip-top] [--no-strip-bottom]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

try:
    from PIL import Image, ImageDraw, ImageFont
except Exception as exc:  # pragma: no cover
    raise SystemExit(f"Pillow is required: {exc}")

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None

Image.MAX_IMAGE_PIXELS = None
SUPPORTED_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}


def load_overrides(path: str | None) -> dict:
    if not path:
        return {}
    p = Path(path)
    if not p.is_file():
        return {}
    data = json.loads(p.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def gray_array(img: Image.Image):
    g = img.convert("L")
    if np is not None:
        return np.asarray(g, dtype=np.uint8)
    # minimal fallback without numpy
    w, h = g.size
    px = g.load()
    data = bytearray(w * h)
    for y in range(h):
        for x in range(w):
            data[y * w + x] = px[x, y]
    return bytes(data), w, h


def image_to_rows(img: Image.Image) -> list[list[int]]:
    g = img.convert("L")
    w, h = g.size
    px = g.load()
    return [[px[x, y] for x in range(w)] for y in range(h)]


def strip_top_grey_line(img: Image.Image) -> tuple[Image.Image, int]:
    """Remove a scan grey line at the top.

    Deterministic rule (adjudicated): scan from row 0 downward and cut every
    consecutive leading row whose mean grey is in [200, 235] and std < 25.
    """
    gray = img.convert("L")
    w, h = gray.size
    if h < 8 or w < 8:
        return img, 0
    if np is not None:
        arr = np.asarray(gray, dtype=np.float32)
        rows_mean = arr.mean(axis=1)
        rows_std = arr.std(axis=1)
        cut = 0
        for y in range(h):
            if 200.0 <= rows_mean[y] <= 235.0 and rows_std[y] < 25.0:
                cut = y + 1
            else:
                break
        if cut <= 0:
            return img, 0
        return img.crop((0, cut, w, h)), cut
    # fallback without numpy
    px = gray.load()
    cut = 0
    for y in range(h):
        vals = [px[x, y] for x in range(w)]
        mean = sum(vals) / len(vals)
        var = sum((v - mean) ** 2 for v in vals) / len(vals)
        if 200.0 <= mean <= 235.0 and var ** 0.5 < 25.0:
            cut = y + 1
        else:
            break
    if cut <= 0:
        return img, 0
    return img.crop((0, cut, w, h)), cut


def drop_bottom_fragments(img: Image.Image, thr: int) -> tuple[Image.Image, int]:
    """Drop bottom caption / broken glyph fragments (deterministic, adjudicated).

    row_ink = count of pixels with grey < thr per row.  In the bottom 22% of
    the image, find (bottom-up) an all-white separator band of >= 10 rows
    (row_ink == 0).  If a content band exists below the separator and its
    total height is <= 48 px, cut the separator and everything below it.
    Main figure axis labels glued (< 10 px from content) are preserved because
    the separator itself must be >= 10 px of pure white.
    """
    gray = img.convert("L")
    w, h = gray.size
    if h < 16 or w < 16:
        return img, 0
    if np is not None:
        arr = np.asarray(gray, dtype=np.uint8)
        row_ink = (arr < thr).sum(axis=1)
    else:
        px = gray.load()
        row_ink = [sum(1 for x in range(w) if px[x, y] < thr) for y in range(h)]
    zone_start = int(h * 0.78)
    cut = None
    # scan bottom-up for a white band of >= 10 rows inside the bottom zone
    y = h - 1
    while y >= zone_start:
        if row_ink[y] != 0:
            y -= 1
            continue
        band_bottom = y
        while y >= zone_start and row_ink[y] == 0:
            y -= 1
        band_top = y + 1
        band_len = band_bottom - band_top + 1
        if band_len < 10:
            continue
        # ink below the separator?
        below = [row_ink[k] for k in range(band_bottom + 1, h)]
        ink_rows = [k for k, v in enumerate(below) if v > 0]
        if not ink_rows:
            continue
        content_h = ink_rows[-1] - ink_rows[0] + 1
        if content_h <= 48:
            cut = band_top
            break
    if cut is None or cut >= h:
        return img, 0
    return img.crop((0, 0, w, cut)), h - cut


def nonwhite_bbox(img: Image.Image, thr: int):
    if np is not None:
        arr = np.asarray(img.convert("L"), dtype=np.uint8)
        mask = arr <= thr
        ys, xs = np.where(mask)
        if ys.size == 0 or xs.size == 0:
            return None
        return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1
    g = img.convert("L")
    w, h = g.size
    px = g.load()
    minx, miny, maxx, maxy = w, h, -1, -1
    for y in range(h):
        for x in range(w):
            if px[x, y] <= thr:
                if x < minx: minx = x
                if y < miny: miny = y
                if x > maxx: maxx = x
                if y > maxy: maxy = y
    if maxx < 0:
        return None
    return minx, miny, maxx + 1, maxy + 1


def crop_and_pad(img: Image.Image, thr: int, pad: int) -> Image.Image:
    bbox = nonwhite_bbox(img, thr)
    if bbox is None:
        return img
    x0, y0, x1, y1 = bbox
    w, h = img.size
    white = Image.new(img.mode, (x1 - x0 + 2 * pad, y1 - y0 + 2 * pad), (255, 255, 255))
    white.paste(img.crop((x0, y0, x1, y1)), (pad, pad))
    return white


def dpi_for_width(width_px: int, width_cm: float) -> int:
    if width_px <= 0 or width_cm <= 0:
        return 300
    return max(1, round(width_px / (width_cm / 2.54)))


def process_image(src: Path, dst: Path, width_cm: float, thr: int, pad: int,
                  strip_top: bool = True, strip_bottom: bool = True) -> dict:
    img = Image.open(src)
    img.load()
    if img.mode in ("RGBA", "LA", "P"):
        rgba = img.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        bg.alpha_composite(rgba)
        img = bg.convert("RGB")
    elif img.mode != "RGB":
        img = img.convert("RGB")
    orig_size = img.size

    if strip_top:
        img2, cut_top = strip_top_grey_line(img)
    else:
        img2, cut_top = img, 0
    if strip_bottom:
        img3, cut_bottom = drop_bottom_fragments(img2, thr)
    else:
        img3, cut_bottom = img2, 0
    img4 = crop_and_pad(img3, thr, pad)

    dpi = dpi_for_width(img4.size[0], width_cm)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.suffix.lower() in (".jpg", ".jpeg"):
        img4.save(dst, "JPEG", quality=95, dpi=(dpi, dpi))
    else:
        img4.save(dst, "PNG", dpi=(dpi, dpi))
    return {
        "src": str(src),
        "dst": str(dst),
        "origSize": list(orig_size),
        "size": list(img4.size),
        "cutTop": cut_top,
        "cutBottom": cut_bottom,
        "dpi": dpi,
        "widthCm": width_cm,
        "thr": thr,
        "pad": pad,
    }


def build_montage(items: list[dict], out_path: Path, cols: int = 4, thumb_w: int = 360,
                  label_h: int = 40) -> None:
    if not items:
        return
    try:
        font = ImageFont.truetype("arial.ttf", 12)
    except Exception:
        font = ImageFont.load_default()
    thumbs = []
    for it in items:
        try:
            im = Image.open(it["dst"]).convert("RGB")
        except Exception:
            continue
        ratio = thumb_w / max(1, im.width)
        im = im.resize((thumb_w, max(1, int(im.height * ratio))), Image.LANCZOS)
        thumbs.append((it, im))
    if not thumbs:
        return
    cell_w = thumb_w + 16
    max_h = max(im.height for _, im in thumbs)
    cell_h = max_h + label_h + 32
    rows = (len(thumbs) + cols - 1) // cols
    canvas = Image.new("RGB", (cols * cell_w + 8, rows * cell_h + 8), (245, 245, 245))
    draw = ImageDraw.Draw(canvas)
    for i, (it, im) in enumerate(thumbs):
        r, c = divmod(i, cols)
        x = 8 + c * cell_w
        y = 8 + r * cell_h
        canvas.paste(im, (x + 8, y + 8))
        draw.rectangle([x, y, x + cell_w - 8, y + cell_h - 8], outline=(200, 200, 200))
        name = Path(it["dst"]).name
        nm = name if len(name) <= 38 else name[:35] + "..."
        sz = it.get("size", ["?", "?"])
        meta = f"{sz[0]}x{sz[1]}, {it.get('dpi', '?')} dpi"
        draw.text((x + 8, y + max_h + 12), nm, fill=(30, 30, 30), font=font)
        draw.text((x + 8, y + max_h + 27), meta, fill=(90, 90, 90), font=font)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, "PNG")


def collect_sources(src: Path) -> list[Path]:
    if src.is_dir():
        return sorted(p for p in src.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES)
    if src.is_file() and src.suffix.lower() == ".json":
        data = json.loads(src.read_text(encoding="utf-8"))
        base = src.parent
        found: list[Path] = []
        def walk(node):
            if isinstance(node, dict):
                ip = node.get("image_path")
                if isinstance(ip, str):
                    p = base / ip
                    if p.is_file() and p not in found:
                        found.append(p)
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)
        walk(data)
        return found
    return []


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--src", required=True, help="MinerU images dir or middle.json")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--width-cm", type=float, default=11.5)
    ap.add_argument("--thr", type=int, default=215)
    ap.add_argument("--pad", type=int, default=24)
    ap.add_argument("--montage", action="store_true")
    ap.add_argument("--overrides", default=None)
    ap.add_argument("--no-strip-top", action="store_true",
                    help="disable top grey-line stripping")
    ap.add_argument("--no-strip-bottom", action="store_true",
                    help="disable bottom caption/fragment stripping (fallback)")
    args = ap.parse_args(argv)

    src = Path(args.src)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    overrides = load_overrides(args.overrides)

    sources = collect_sources(src)
    if not sources:
        print(json.dumps({"ok": False, "error": "NO_IMAGES", "src": str(src)}, ensure_ascii=False))
        return 2

    results = []
    for p in sources:
        ov = overrides.get(p.name, {}) if isinstance(overrides, dict) else {}
        width_cm = float(ov.get("width_cm", args.width_cm))
        thr = int(ov.get("thr", args.thr))
        pad = int(ov.get("pad", args.pad))
        dst = out_dir / p.name
        if dst.suffix.lower() not in (".png", ".jpg", ".jpeg"):
            dst = dst.with_suffix(".png")
        try:
            res = process_image(p, dst, width_cm, thr, pad,
                                strip_top=not args.no_strip_top,
                                strip_bottom=not args.no_strip_bottom)
            results.append(res)
        except Exception as exc:
            results.append({"src": str(p), "error": str(exc)})

    if args.montage:
        build_montage([r for r in results if "dst" in r], out_dir / "montage.png")

    print(json.dumps({"ok": True, "count": len(results), "items": results}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
