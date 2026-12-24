#!/usr/bin/env python3
"""gen_synthetic.py — deterministic synthetic fixture generator.

Produces procedural PNGs (solid fills, gradients, grids, stripes, circles,
rectangles) — no external assets, no screenshots, no randomness. The same
version always writes byte-identical files, so the pixel gate thresholds and
baseline readings derived from them are reproducible.

Usage:
  python3 fixtures/gen_synthetic.py --out fixtures/out
      Write every panel's reference frames and "correct" design-size frame.

  python3 fixtures/gen_synthetic.py --emit-new <panel> --out <file.png>
      Write only the design-size frame for one panel (used by cmp_visual.sh as
      the default offline "renderer").

  python3 fixtures/gen_synthetic.py --list
      Print the panel names.

Layouts
-------
* design size   1280x720, drawn procedurally by `draw_panel(name)`.
* full-frame ref is the design image scaled 2x to 2560x1440 (LANCZOS after
  RGB conversion), so `--regions ... --ref-full-frame` exercises the
  scale-to-design-then-crop path with scale factor 0.5.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from PIL import Image, ImageDraw

DESIGN = (1280, 720)
FULL = (2560, 1440)
PANELS = ("main_menu", "panel_a", "panel_b", "settings", "dialog")


def _lerp(a: int, b: int, t: float) -> int:
    return int(round(a + (b - a) * t))


def _vertical_gradient(draw: ImageDraw.ImageDraw, box, top, bottom) -> None:
    x0, y0, x1, y1 = box
    h = max(1, y1 - y0)
    for y in range(y0, y1):
        t = (y - y0) / h
        draw.line([(x0, y), (x1 - 1, y)],
                  fill=(_lerp(top[0], bottom[0], t),
                        _lerp(top[1], bottom[1], t),
                        _lerp(top[2], bottom[2], t)))


def _panel_main_menu() -> Image.Image:
    img = Image.new("RGB", DESIGN, (18, 24, 38))
    d = ImageDraw.Draw(img)
    _vertical_gradient(d, (0, 0, 1280, 90), (40, 56, 92), (18, 24, 38))
    d.rectangle([0, 88, 1279, 91], fill=(230, 190, 70))
    for i in range(5):
        y = 130 + i * 92
        d.rectangle([60, y, 470, y + 66], fill=(30, 42, 66),
                    outline=(120, 150, 200), width=2)
        d.rectangle([84, y + 20, 300 - i * 18, y + 40], fill=(210, 220, 240))
    d.ellipse([840, 220, 1180, 560], fill=(48, 72, 118), outline=(230, 190, 70),
              width=6)
    d.ellipse([920, 300, 1100, 480], fill=(230, 190, 70))
    for k in range(8):
        ang = k * 45
        cx, cy = 1010, 390
        import math
        rx = int(cx + 150 * math.cos(math.radians(ang)))
        ry = int(cy + 150 * math.sin(math.radians(ang)))
        d.ellipse([rx - 8, ry - 8, rx + 8, ry + 8], fill=(240, 240, 250))
    return img


def _panel_panel_a() -> Image.Image:
    img = Image.new("RGB", DESIGN, (26, 28, 32))
    d = ImageDraw.Draw(img)
    for gx in range(0, 1280, 64):
        d.line([(gx, 0), (gx, 720)], fill=(40, 44, 50))
    for gy in range(0, 720, 64):
        d.line([(0, gy), (1280, gy)], fill=(40, 44, 50))
    _vertical_gradient(d, (80, 120, 560, 600), (70, 110, 170), (24, 40, 70))
    d.rectangle([80, 120, 560, 600], outline=(150, 190, 240), width=3)
    for i in range(6):
        d.rectangle([110, 160 + i * 70, 110 + 40 + i * 35, 190 + i * 70],
                    fill=(250, 200, 90))
    d.rectangle([640, 120, 1200, 300], fill=(30, 36, 46),
                outline=(160, 170, 180), width=3)
    d.rectangle([640, 340, 1200, 600], fill=(34, 40, 52),
                outline=(160, 170, 180), width=3)
    for i in range(4):
        d.rectangle([670 + i * 130, 370, 780 + i * 130, 570],
                    fill=(60, 80, 110))
    return img


def _panel_panel_b() -> Image.Image:
    img = Image.new("RGB", DESIGN, (16, 44, 46))
    d = ImageDraw.Draw(img)
    for y in range(0, 720, 48):
        d.rectangle([0, y, 1280, y + 20], fill=(20, 60, 62))
    for x in range(-720, 1280, 96):
        d.line([(x, 720), (x + 720, 0)], fill=(24, 92, 92), width=5)
    for i in range(3):
        x0 = 70 + i * 390
        d.rectangle([x0, 200, x0 + 330, 560], fill=(14, 32, 34),
                    outline=(90, 210, 190), width=4)
        d.ellipse([x0 + 90, 250, x0 + 240, 400], fill=(90, 210, 190))
        d.rectangle([x0 + 40, 450, x0 + 290, 490], fill=(220, 240, 235))
    return img


def _panel_settings() -> Image.Image:
    img = Image.new("RGB", DESIGN, (224, 226, 230))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 1279, 80], fill=(50, 56, 68))
    d.rectangle([40, 24, 300, 56], fill=(230, 232, 238))
    for i in range(7):
        y = 120 + i * 78
        d.rectangle([80, y, 1200, y + 56], fill=(244, 245, 248),
                    outline=(150, 156, 166), width=2)
        d.rectangle([110, y + 16, 400 - i * 12, y + 40], fill=(70, 78, 92))
        # toggle
        on = i % 2 == 0
        d.rounded_rectangle([1040, y + 8, 1160, y + 48], radius=20,
                            fill=(60, 150, 220) if on else (150, 156, 166))
        d.ellipse([1108 if on else 1044, y + 12, 1152 if on else 1088, y + 44],
                  fill=(250, 250, 252))
    d.rectangle([80, 660, 320, 700], fill=(60, 150, 220))
    d.rectangle([360, 660, 600, 700], fill=(150, 156, 166))
    return img


def _panel_dialog() -> Image.Image:
    img = Image.new("RGB", DESIGN, (10, 12, 18))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 1279, 719], fill=(10, 12, 18))
    d.rectangle([340, 180, 940, 560], fill=(32, 36, 48),
                outline=(200, 170, 80), width=5)
    d.rectangle([380, 220, 900, 280], fill=(200, 170, 80))
    d.rectangle([380, 320, 900, 360], fill=(120, 130, 150))
    d.rectangle([380, 380, 760, 420], fill=(120, 130, 150))
    d.rectangle([380, 470, 600, 530], fill=(70, 130, 200))
    d.rectangle([640, 470, 860, 530], fill=(90, 96, 108))
    return img


_DRAWERS = {
    "main_menu": _panel_main_menu,
    "panel_a": _panel_panel_a,
    "panel_b": _panel_panel_b,
    "settings": _panel_settings,
    "dialog": _panel_dialog,
}


def draw_panel(name: str) -> Image.Image:
    if name not in _DRAWERS:
        raise SystemExit(f"unknown panel '{name}' (known: {', '.join(PANELS)})")
    return _DRAWERS[name]()


def design_frame(name: str) -> Image.Image:
    return draw_panel(name).convert("RGB")


def full_frame(name: str) -> Image.Image:
    """Design image scaled 2x to 2560x1440 (LANCZOS after RGB conversion)."""
    return draw_panel(name).convert("RGB").resize(FULL, Image.Resampling.LANCZOS)


def emit_all(outdir: Path) -> list[Path]:
    outdir.mkdir(parents=True, exist_ok=True)
    written = []
    for name in PANELS:
        p_design = outdir / f"{name}_ref_1280x720.png"
        design_frame(name).save(p_design)
        written.append(p_design)
        p_full = outdir / f"{name}_ref_2560x1440.png"
        full_frame(name).save(p_full)
        written.append(p_full)
        p_new = outdir / f"{name}_new_1280x720.png"
        design_frame(name).save(p_new)
        written.append(p_new)
    return written


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="gen_synthetic.py")
    ap.add_argument("--out", default=None,
                    help="output dir (emit all) or output file (with --emit-new)")
    ap.add_argument("--emit-new", default=None, metavar="PANEL",
                    help="write only the design-size frame for one panel")
    ap.add_argument("--list", action="store_true", help="list panel names")
    ap.add_argument("--panels", default=None,
                    help="comma-separated panel subset for --out")
    args = ap.parse_args(argv)

    if args.list:
        for name in PANELS:
            print(name)
        return 0
    if args.emit_new:
        if not args.out:
            print("--emit-new requires --out <file.png>", file=sys.stderr)
            return 2
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        design_frame(args.emit_new).save(out)
        print(f"wrote {out}")
        return 0
    if not args.out:
        print("need --out DIR or --emit-new PANEL --out FILE", file=sys.stderr)
        return 2
    outdir = Path(args.out)
    if args.panels:
        names = [p.strip() for p in args.panels.split(",") if p.strip()]
        outdir.mkdir(parents=True, exist_ok=True)
        for name in names:
            design_frame(name).save(outdir / f"{name}_ref_1280x720.png")
            full_frame(name).save(outdir / f"{name}_ref_2560x1440.png")
            design_frame(name).save(outdir / f"{name}_new_1280x720.png")
        print(f"wrote panels {names} to {outdir}")
        return 0
    written = emit_all(outdir)
    print(f"wrote {len(written)} files to {outdir}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
