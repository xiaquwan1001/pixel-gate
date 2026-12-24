#!/usr/bin/env python3
"""cmp_visual.py — deterministic pixel comparison engine.

Pure PIL + standard library (no numpy/scipy). All thresholds are data supplied
by a caller-managed JSON file; the engine itself carries no calibrated numbers
for any particular application.

Usage:
  python3 tools/cmp_visual.py <new.png> <ref.png> [--thresholds FILE]
                              [--json OUT] [--size WxH]
  python3 tools/cmp_visual.py <new.png> <ref.png> --region x,y,w,h [--thresholds FILE]
  python3 tools/cmp_visual.py <new.png> <ref_full.png>
                              --regions a=0,0,640,360;b=640,0,320,360
                              --ref-full-frame [--thresholds FILE]
  python3 tools/cmp_visual.py --selftest [--ref REF.png]
  python3 tools/cmp_visual.py --batch <jobs.json> [--batch-report OUT.json]
                              [--jobs N] [--job-timeout SEC]

Metrics
-------
* SSIM: 8x8 non-overlapping windows, integral-image sums, C1=(0.01*255)^2,
  C2=(0.03*255)^2 (Wang et al. 2004); variance clamped >= 0 and covariance
  projected onto the Cauchy-Schwarz bound so identical images score exactly 1.0.
* phash: 32x32 DCT-II, 8x8 low-frequency block, median threshold, 64-bit
  Hamming distance.
* diff: per-pixel absolute difference (on luma) >= `diff_pixel_threshold`,
  row-RLE runs joined by union-find into connected components; each bbox has
  x/y/w/h/area/mean_diff. `diff_ratio` = masked pixels / working-area pixels.

Bright-pixel convention (consistent across every mode): luma >= 128 on
PIL convert("L") (ITU-R 601-2).

Verdicts
--------
* `pass` / `fail` when any gate key is configured; `fail` wins.
* `no_thresholds` when no gate key is configured: numbers only, no judgement.

Region modes
------------
* `--region x,y,w,h`: crop only `new` (design-space integer pixels); `ref` is
  treated as an already-cropped patch of the same region. Both are resized to
  the region size and run through the same metrics. If the region size is not
  a multiple of 8 the SSIM step covers only the top-left floor sub-rectangle and
  records ssim.coverage (never pads or synthesises pixels); diff/phash use the
  full region.
* `--regions name=x,y,w,h;... --ref-full-frame`: `ref` is a full frame; it is
  scaled (LANCZOS) to the design resolution and then cropped per region at the
  same coordinates. Each region is judged independently; `regions.<name>` in the
  thresholds file overrides top-level gate keys, falling back when absent.
  The `full_frame_trend` block is informational only and never affects `pass`.

Batch mode (`--batch`, job-level time box, worker cap)
  jobs.json = {"jobs": [{"id": "<name>", "argv": [<single-call argv…>]}, …]}
  (a bare array is also accepted). Each job's `argv` has the exact same shape
  as a single CLI call; the same `run_args()` executes it, so batch output and
  single-call output are byte-identical. `--jobs N` is the worker count (default
  4, hard cap 8; values above the cap are clamped and reported on stderr; N < 1
  or non-integer => exit 2). `--job-timeout SEC` (default 240) bounds each job:
  an overrunning job is reported as exit=124 / timed_out=true and the remaining
  jobs still write their results. Exit code is 2 if any job exits 2, else 1 if
  any job is non-zero, else 0.

Exit codes: 0 pass; 1 gate failed; 2 usage/input error.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import operator
import subprocess
import sys
from array import array
from itertools import accumulate
from pathlib import Path
from statistics import median

from PIL import Image, ImageChops

VERSION = "1.0.0"
DEFAULT_WORKING = (1280, 720)
SSIM_WIN = 8
DETAIL_CAP = 200  # bbox detail cap in JSON (regions_total is always full count)


# ---------------------------------------------------------------- basics ----
def to_gray(img: Image.Image) -> Image.Image:
    """Grayscale via PIL convert("L") = ITU-R 601-2 luma."""
    return img.convert("L")


def normalize(img: Image.Image, working: tuple[int, int]):
    """Grayscale + LANCZOS resize to working size; returns (gray, src_size, (fx, fy))."""
    g = to_gray(img)
    src = g.size
    g2 = g.resize(working, Image.Resampling.LANCZOS)
    fx = working[0] / src[0]
    fy = working[1] / src[1]
    return g2, src, (round(fx, 6), round(fy, 6))


def align_to_window(img: Image.Image, win: int = SSIM_WIN):
    """Top-left crop to an integer multiple of win; returns (cropped, coverage)."""
    w, h = img.size
    aw = (w // win) * win
    ah = (h // win) * win
    if aw == 0 or ah == 0:
        raise ValueError(f"working size {w}x{h} cannot hold a {win}x{win} SSIM window")
    return img.crop((0, 0, aw, ah)), {
        "x": 0, "y": 0, "w": aw, "h": ah,
        "source": [w, h],
        "ratio": round(aw * ah / float(w * h), 6),
    }


def parse_region(text: str) -> tuple[int, int, int, int]:
    """Parse x,y,w,h in design-space integer pixels (y grows downward)."""
    parts = [p.strip() for p in text.split(",")]
    if len(parts) != 4:
        raise ValueError(f"expected 4 fields x,y,w,h, got {len(parts)}")
    vals = []
    for p in parts:
        if not p or not p.lstrip("-").isdigit():
            raise ValueError(f"field '{p}' is not an integer (region accepts integers only)")
        vals.append(int(p))
    x, y, w, h = vals
    if w <= 0 or h <= 0:
        raise ValueError(f"width/height must be positive: w={w} h={h}")
    return x, y, w, h


def parse_regions(text: str) -> dict[str, tuple[int, int, int, int]]:
    """Parse name=x,y,w,h;name2=... in design-space integer pixels."""
    out: dict[str, tuple[int, int, int, int]] = {}
    allowed = set(
        "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")
    for item in text.split(";"):
        item = item.strip()
        if not item:
            continue
        if "=" not in item:
            raise ValueError(f"segment '{item}' missing name= prefix (name=x,y,w,h)")
        name, box = item.split("=", 1)
        name = name.strip()
        if not name or any(c not in allowed for c in name):
            raise ValueError(f"illegal region name '{name}' (letters/digits/._- only)")
        if name in out:
            raise ValueError(f"duplicate region name: '{name}'")
        out[name] = parse_region(box)
    if not out:
        raise ValueError("--regions is empty")
    return out


# ---------------------------------------------------------------- SSIM ----
def _integral(flat: list[int], w: int, h: int) -> list[array]:
    """Integral image S[r][c] = sum(flat[:r*w][:c]), (h+1)x(w+1)."""
    table = [array("q", bytes(8 * (w + 1)))]
    prev = table[0]
    for r in range(h):
        row_cum = list(accumulate(flat[r * w:(r + 1) * w], initial=0))
        cur = array("q", map(operator.add, prev, row_cum))
        table.append(cur)
        prev = cur
    return table


def windowed_ssim(x: Image.Image, y: Image.Image, win: int = SSIM_WIN):
    """8x8 non-overlapping-window SSIM.

    Per window: mx,my = means; vx,vy = E[x^2]-mx^2 (population variance);
    cov = E[xy]-mx*my. SSIM = ((2*mx*my+C1)(2*cov+C2)) /
    ((mx^2+my^2+C1)(vx+vy+C2)), C1=(0.01*255)^2, C2=(0.03*255)^2.
    Variance is clamped to >= 0 and covariance projected onto the Cauchy-Schwarz
    bound |cov| <= sqrt(vx*vy), so identical inputs score exactly 1.0.
    """
    if x.size != y.size:
        raise ValueError(f"SSIM input size mismatch: {x.size} vs {y.size}")
    w, h = x.size
    if w % win or h % win:
        raise ValueError(f"working size {x.size} must be divisible by window {win}")
    if x.mode != "L":
        x = x.convert("L")
    if y.mode != "L":
        y = y.convert("L")
    xd = list(x.tobytes())
    yd = list(y.tobytes())
    xx = [v * v for v in xd]
    yy = [v * v for v in yd]
    xy = list(map(operator.mul, xd, yd))
    Sx = _integral(xd, w, h)
    Sy = _integral(yd, w, h)
    Sxx = _integral(xx, w, h)
    Syy = _integral(yy, w, h)
    Sxy = _integral(xy, w, h)
    c1 = (0.01 * 255.0) ** 2
    c2 = (0.03 * 255.0) ** 2
    n = float(win * win)
    vals = []
    sqrt = math.sqrt
    for wr in range(h // win):
        r0 = wr * win
        r1 = r0 + win
        x0r, x1r = Sx[r0], Sx[r1]
        y0r, y1r = Sy[r0], Sy[r1]
        p0r, p1r = Sxx[r0], Sxx[r1]
        q0r, q1r = Syy[r0], Syy[r1]
        m0r, m1r = Sxy[r0], Sxy[r1]
        for wc in range(w // win):
            # column indices must not shadow the SSIM constants c1/c2 above
            col0 = wc * win
            col1 = col0 + win
            sx = x1r[col1] - x1r[col0] - x0r[col1] + x0r[col0]
            sy = y1r[col1] - y1r[col0] - y0r[col1] + y0r[col0]
            sxx = p1r[col1] - p1r[col0] - p0r[col1] + p0r[col0]
            syy = q1r[col1] - q1r[col0] - q0r[col1] + q0r[col0]
            sxy = m1r[col1] - m1r[col0] - m0r[col1] + m0r[col0]
            mx = sx / n
            my = sy / n
            vx = sxx / n - mx * mx
            vy = syy / n - my * my
            if vx < 0.0:
                vx = 0.0
            if vy < 0.0:
                vy = 0.0
            bound = sqrt(vx * vy)
            cov = sxy / n - mx * my
            if cov > bound:
                cov = bound
            elif cov < -bound:
                cov = -bound
            num = (2.0 * mx * my + c1) * (2.0 * cov + c2)
            den = (mx * mx + my * my + c1) * (vx + vy + c2)
            vals.append(num / den)
    return sum(vals) / len(vals), (w // win, h // win)


# ---------------------------------------------------------------- phash ---
def phash_bits(img: Image.Image, size: int = 32, low: int = 8) -> int:
    """DCT-II perceptual hash (unnormalised DCT, 8x8 low band, median threshold)."""
    g = to_gray(img).resize((size, size), Image.Resampling.LANCZOS)
    px = list(g.tobytes())
    cos = [
        [math.cos(math.pi * (2 * n + 1) * k / (2 * size)) for n in range(size)]
        for k in range(size)
    ]
    tmp = [
        [sum(px[r * size + n] * ck[n] for n in range(size)) for ck in cos]
        for r in range(size)
    ]
    out = [
        [sum(tmp[n][c] * ck[n] for n in range(size)) for c in range(size)]
        for ck in cos
    ]
    lowfreq = [out[r][c] for r in range(low) for c in range(low)]
    med = median(lowfreq)
    bits = 0
    for v in lowfreq:
        bits = (bits << 1) | (1 if v > med else 0)
    return bits


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


# ------------------------------------------------------- diff components ---
def diff_regions(diff: Image.Image, thr: int, min_area: int):
    """Absolute difference >= thr -> binary mask -> row RLE + union-find components.

    Returns (bboxes with area >= min_area sorted by area desc, total mask pixels).
    Each bbox: {"x","y","w","h","area","mean_diff"}; coordinates are working-res.
    """
    w, h = diff.size
    mask = diff.point(lambda v: 1 if v >= thr else 0)
    data = mask.tobytes()
    zero = 0
    one = 1
    empty_row = bytes(w)
    runs_by_row: list[list[tuple[int, int]]] = []
    mask_px = 0
    for y in range(h):
        row = data[y * w:(y + 1) * w]
        if row == empty_row:
            runs_by_row.append([])
            continue
        rr = []
        i = row.find(one)
        while i != -1:
            j = row.find(zero, i)
            if j == -1:
                j = w
            rr.append((i, j))
            mask_px += j - i
            i = row.find(one, j)
        runs_by_row.append(rr)

    index = []
    for rr in runs_by_row:
        index.extend(rr)
    n_runs = len(index)
    parent = list(range(n_runs))

    def find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    offset = 0
    for y in range(1, h):
        prev = runs_by_row[y - 1]
        cur = runs_by_row[y]
        if prev and cur:
            ia = ib = 0
            pa = offset - len(prev)
            while ia < len(prev) and ib < len(cur):
                s0, e0 = prev[ia]
                s1, e1 = cur[ib]
                if s0 < e1 and s1 < e0:
                    union(pa + ia, offset + ib)
                if e0 <= e1:
                    ia += 1
                else:
                    ib += 1
        offset += len(cur)

    comps: dict[int, list] = {}
    offset = 0
    for y in range(h):
        for k, (s, e) in enumerate(runs_by_row[y]):
            g = offset + k
            root = find(g)
            seg = diff.crop((s, y, e, y + 1))
            hist = seg.histogram()
            total = 0
            for v in range(256):
                c = hist[v]
                if c:
                    total += v * c
            st = comps.get(root)
            if st is None:
                comps[root] = [s, y, e, y + 1, e - s, total]
            else:
                if s < st[0]:
                    st[0] = s
                if e > st[2]:
                    st[2] = e
                if y + 1 > st[3]:
                    st[3] = y + 1
                st[4] += e - s
                st[5] += total
        offset += len(runs_by_row[y])

    out = []
    for st in comps.values():
        area = st[4]
        if area < min_area:
            continue
        out.append({
            "x": st[0],
            "y": st[1],
            "w": st[2] - st[0],
            "h": st[3] - st[1],
            "area": area,
            "mean_diff": round(st[5] / area, 2),
        })
    out.sort(key=lambda b: (-b["area"], b["y"], b["x"]))
    return out, mask_px


# ------------------------------------------------------------- gate flow ---
GATE_KEYS = ("ssim_min", "max_bboxes", "max_phash_distance", "max_diff_ratio")


def _gated(th: dict) -> bool:
    """True if any gate key is set (all null => numbers only, no pass/fail)."""
    return any(th.get(k) is not None for k in GATE_KEYS)


def load_thresholds(path: str | None) -> tuple[dict, str]:
    th = {
        "ssim_min": None,
        "max_bboxes": None,
        "diff_pixel_threshold": 12,
        "min_region_area": 16,
        "max_phash_distance": None,
        # single-scalar pixel-difference ratio cap: mask_px / (working_w * working_h)
        "max_diff_ratio": None,
        # per-region gate overrides (--regions mode): name -> {gate key: value}
        "regions": {},
    }
    src = "builtin-defaults"
    if path:
        p = Path(path)
        if not p.is_file():
            raise FileNotFoundError(f"thresholds file not found: {p}")
        loaded = json.loads(p.read_text(encoding="utf-8"))
        for k in th:
            if k in loaded and loaded[k] is not None:
                th[k] = loaded[k]
        th["regions"] = loaded.get("regions") or {}
        src = str(p)
    return th, src


def compare(new_path: str, ref_path: str, th: dict, th_src: str,
            working: tuple[int, int] = DEFAULT_WORKING,
            region: tuple[int, int, int, int] | None = None) -> dict:
    for p in (new_path, ref_path):
        if not Path(p).is_file():
            raise FileNotFoundError(f"input image not found: {p}")
    new = Image.open(new_path)
    ref = Image.open(ref_path)
    new.load()
    ref.load()

    src_new_orig = new.size
    region_meta = None
    if region is not None:
        if src_new_orig != DEFAULT_WORKING:
            raise ValueError(
                f"region is in design space {DEFAULT_WORKING[0]}x{DEFAULT_WORKING[1]}, "
                f"new source size {src_new_orig[0]}x{src_new_orig[1]} does not match")
        rx, ry, rw, rh = region
        if (rx < 0 or ry < 0 or rw <= 0 or rh <= 0
                or rx + rw > DEFAULT_WORKING[0] or ry + rh > DEFAULT_WORKING[1]):
            raise ValueError(
                f"region out of bounds: {region} (design space "
                f"{DEFAULT_WORKING[0]}x{DEFAULT_WORKING[1]})")
        new = new.crop((rx, ry, rx + rw, ry + rh))
        new.load()
        working = (rw, rh)
        region_meta = {
            "space": "design",
            "design_size": list(DEFAULT_WORKING),
            "x": rx, "y": ry, "w": rw, "h": rh,
            "crop_box_on_new": [rx, ry, rx + rw, ry + rh],
            "applied_to": "new",
            "ref_treatment": "precropped_same_region",
        }

    gn, src_n, fac_n = normalize(new, working)
    gr, src_r, fac_r = normalize(ref, working)

    # when working size is not divisible by 8 (region mode), SSIM covers only
    # the top-left floor sub-rectangle
    ssim_coverage = None
    gns, grs = gn, gr
    if working[0] % SSIM_WIN or working[1] % SSIM_WIN:
        gns, ssim_coverage = align_to_window(gn)
        grs, _ = align_to_window(gr)

    ssim_raw, wins = windowed_ssim(gns, grs)
    ssim_val = round(ssim_raw, 6)

    diff = ImageChops.difference(gn, gr)
    regions, mask_px = diff_regions(
        diff, int(th["diff_pixel_threshold"]), int(th["min_region_area"]))
    ph = hamming(phash_bits(gn), phash_bits(gr))
    diff_ratio = mask_px / float(working[0] * working[1])

    fail = []
    if th["ssim_min"] is not None and ssim_val < th["ssim_min"]:
        fail.append(f"SSIM {ssim_val} < ssim_min {th['ssim_min']}")
    if th["max_bboxes"] is not None and len(regions) > th["max_bboxes"]:
        fail.append(f"bbox count {len(regions)} > max_bboxes {th['max_bboxes']}")
    if th["max_phash_distance"] is not None and ph > th["max_phash_distance"]:
        fail.append(f"phash {ph} > max_phash_distance {th['max_phash_distance']}")
    if th.get("max_diff_ratio") is not None and diff_ratio > th["max_diff_ratio"]:
        fail.append(
            f"diff ratio {diff_ratio:.4f} > max_diff_ratio {th['max_diff_ratio']}")

    new_meta = {"path": new_path, "source_size": list(src_n),
                "scale_factors": list(fac_n)}
    ref_meta = {"path": ref_path, "source_size": list(src_r),
                "scale_factors": list(fac_r)}
    if region_meta is not None:
        new_meta["original_source_size"] = list(src_new_orig)
        new_meta["crop_size"] = list(src_n)
        ref_meta["crop_size"] = list(src_r)

    ssim_meta = {"method": f"windowed_{SSIM_WIN}x{SSIM_WIN}_no_overlap",
                 "windows": list(wins), "value": ssim_val}
    if ssim_coverage is not None:
        ssim_meta["coverage"] = ssim_coverage

    result = {
        "tool": "cmp_visual",
        "version": VERSION,
        "mode": "region" if region_meta is not None else "full",
        "region": region_meta,
        "working_size": list(working),
        "new": new_meta,
        "ref": ref_meta,
        "ssim": ssim_meta,
        "phash": {"bits": 64, "distance": ph},
        "diff": {
            "pixel_threshold": int(th["diff_pixel_threshold"]),
            "min_region_area": int(th["min_region_area"]),
            "mask_pixels": mask_px,
            "regions_total": len(regions),
            "detail_cap": DETAIL_CAP,
            "truncated": len(regions) > DETAIL_CAP,
            "bboxes": regions[:DETAIL_CAP],
        },
        "thresholds": {
            "source": th_src,
            "ssim_min": th["ssim_min"],
            "max_bboxes": th["max_bboxes"],
            "diff_pixel_threshold": th["diff_pixel_threshold"],
            "min_region_area": th["min_region_area"],
            "max_phash_distance": th["max_phash_distance"],
            "max_diff_ratio": th.get("max_diff_ratio"),
        },
        "pass": not fail,
        "fail_reasons": fail,
        "verdict": ("fail" if fail else
                    ("pass" if _gated(th) else "no_thresholds")),
    }
    return result


# ------------------------------------------- multi-region (full-frame ref) ---
def compare_regions(new_path: str, ref_path: str, th: dict, th_src: str,
                    regions: dict[str, tuple[int, int, int, int]]) -> dict:
    """--regions + --ref-full-frame: ref full frame scaled to design then cropped."""
    for p in (new_path, ref_path):
        if not Path(p).is_file():
            raise FileNotFoundError(f"input image not found: {p}")
    new = Image.open(new_path)
    ref = Image.open(ref_path)
    new.load()
    ref.load()

    design_w, design_h = DEFAULT_WORKING
    if new.size != DEFAULT_WORKING:
        raise ValueError(
            f"--regions is in design space {design_w}x{design_h}, "
            f"new source size {new.size[0]}x{new.size[1]} does not match")
    for name, (rx, ry, rw, rh) in regions.items():
        if (rx < 0 or ry < 0 or rw <= 0 or rh <= 0
                or rx + rw > design_w or ry + rh > design_h):
            raise ValueError(f"region '{name}' out of bounds: {rx},{ry},{rw},{rh}"
                             f" (design space {design_w}x{design_h})")

    ref_gray_full = to_gray(ref)
    ref_src = ref_gray_full.size
    ref_design = ref_gray_full.resize(DEFAULT_WORKING, Image.Resampling.LANCZOS)
    ref_fac = (round(design_w / ref_src[0], 6), round(design_h / ref_src[1], 6))
    new_gray_full = to_gray(new)

    th_regions = th.get("regions") or {}
    regions_out: dict[str, dict] = {}
    fail_all: list[str] = []
    any_gated = False

    for name, (rx, ry, rw, rh) in regions.items():
        rth = dict(th)
        for k in GATE_KEYS:
            v = (th_regions.get(name) or {}).get(k)
            if v is not None:
                rth[k] = v
        working = (rw, rh)
        gn, src_n, fac_n = normalize(
            new_gray_full.crop((rx, ry, rx + rw, ry + rh)), working)
        gr, src_r, fac_r = normalize(
            ref_design.crop((rx, ry, rx + rw, ry + rh)), working)

        ssim_coverage = None
        gns, grs = gn, gr
        if working[0] % SSIM_WIN or working[1] % SSIM_WIN:
            gns, ssim_coverage = align_to_window(gn)
            grs, _ = align_to_window(gr)
        ssim_raw, wins = windowed_ssim(gns, grs)
        ssim_val = round(ssim_raw, 6)
        diff = ImageChops.difference(gn, gr)
        bbox_list, mask_px = diff_regions(
            diff, int(rth["diff_pixel_threshold"]), int(rth["min_region_area"]))
        ph = hamming(phash_bits(gn), phash_bits(gr))
        diff_ratio = mask_px / float(rw * rh)

        fail = []
        if rth["ssim_min"] is not None and ssim_val < rth["ssim_min"]:
            fail.append(f"SSIM {ssim_val} < ssim_min {rth['ssim_min']}")
        if rth["max_bboxes"] is not None and len(bbox_list) > rth["max_bboxes"]:
            fail.append(f"bbox count {len(bbox_list)} > max_bboxes {rth['max_bboxes']}")
        if rth["max_phash_distance"] is not None and ph > rth["max_phash_distance"]:
            fail.append(f"phash {ph} > max_phash_distance {rth['max_phash_distance']}")
        if (rth.get("max_diff_ratio") is not None
                and diff_ratio > rth["max_diff_ratio"]):
            fail.append(
                f"diff ratio {diff_ratio:.4f} > max_diff_ratio {rth['max_diff_ratio']}")
        if fail:
            fail_all.extend(f"region {name}: {m}" for m in fail)
        if _gated(rth):
            any_gated = True
        verdict = "fail" if fail else ("pass" if _gated(rth) else "no_thresholds")

        ssim_meta = {"method": f"windowed_{SSIM_WIN}x{SSIM_WIN}_no_overlap",
                     "windows": list(wins), "value": ssim_val}
        if ssim_coverage is not None:
            ssim_meta["coverage"] = ssim_coverage
        regions_out[name] = {
            "x": rx, "y": ry, "w": rw, "h": rh,
            "working_size": [rw, rh],
            "ssim": ssim_meta,
            "phash": {"bits": 64, "distance": ph},
            "diff": {
                "pixel_threshold": int(rth["diff_pixel_threshold"]),
                "min_region_area": int(rth["min_region_area"]),
                "mask_pixels": mask_px,
                "diff_ratio": round(diff_ratio, 7),
                "regions_total": len(bbox_list),
                "detail_cap": DETAIL_CAP,
                "truncated": len(bbox_list) > DETAIL_CAP,
                "bboxes": bbox_list[:DETAIL_CAP],
            },
            "thresholds": {
                "source": th_src,
                "ssim_min": rth["ssim_min"],
                "max_bboxes": rth["max_bboxes"],
                "diff_pixel_threshold": rth["diff_pixel_threshold"],
                "min_region_area": rth["min_region_area"],
                "max_phash_distance": rth["max_phash_distance"],
                "max_diff_ratio": rth.get("max_diff_ratio"),
            },
            "fail_reasons": fail,
            "verdict": verdict,
        }

    # full-frame trend block: informational, never affects pass
    gn_f, _, _ = normalize(new_gray_full, DEFAULT_WORKING)
    gr_f = ref_design
    ssim_f, wins_f = windowed_ssim(gn_f, gr_f)
    diff_f = ImageChops.difference(gn_f, gr_f)
    bboxes_f, mask_f = diff_regions(
        diff_f, int(th["diff_pixel_threshold"]), int(th["min_region_area"]))
    ph_f = hamming(phash_bits(gn_f), phash_bits(gr_f))
    trend = {
        "verdict": "informational",
        "note": "full frame is reported for trend only and never judges pass/fail",
        "working_size": list(DEFAULT_WORKING),
        "ssim": {"method": f"windowed_{SSIM_WIN}x{SSIM_WIN}_no_overlap",
                 "windows": list(wins_f), "value": round(ssim_f, 6)},
        "phash": {"bits": 64, "distance": ph_f},
        "diff": {
            "pixel_threshold": int(th["diff_pixel_threshold"]),
            "min_region_area": int(th["min_region_area"]),
            "mask_pixels": mask_f,
            "diff_ratio": round(mask_f / float(design_w * design_h), 7),
            "regions_total": len(bboxes_f),
            "detail_cap": DETAIL_CAP,
            "truncated": len(bboxes_f) > DETAIL_CAP,
            "bboxes": bboxes_f[:DETAIL_CAP],
        },
    }

    overall = "fail" if fail_all else ("pass" if any_gated else "no_thresholds")
    return {
        "tool": "cmp_visual",
        "version": VERSION,
        "mode": "regions-from-full-frame",
        "ref_full_frame": True,
        "ref_caliber": "ref full frame is scaled to the design resolution then "
                       "cropped per region at the same coordinates",
        "regions_defs": {k: [v[0], v[1], v[2], v[3]] for k, v in regions.items()},
        "working_size": list(DEFAULT_WORKING),
        "new": {"path": new_path, "source_size": list(new.size),
                "scale_factors": [1.0, 1.0],
                "treatment": "design-space full frame, cropped per region"},
        "ref": {"path": ref_path, "source_size": list(ref_src),
                "scale_factors": list(ref_fac),
                "design_size": list(DEFAULT_WORKING),
                "treatment": "full_frame_scaled_to_design_then_cropped_per_region"},
        "regions": regions_out,
        "full_frame_trend": trend,
        "thresholds": {
            "source": th_src,
            "ssim_min": th["ssim_min"],
            "max_bboxes": th["max_bboxes"],
            "max_phash_distance": th["max_phash_distance"],
            "max_diff_ratio": th.get("max_diff_ratio"),
            "diff_pixel_threshold": th["diff_pixel_threshold"],
            "min_region_area": th["min_region_area"],
            "regions": th_regions,
        },
        "pass": not fail_all,
        "fail_reasons": fail_all,
        "verdict": overall,
    }


def render_json(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False, indent=2, sort_keys=False)


# ---------------------------------------------------------------- selftest ---
def _synthetic_ref(working: tuple[int, int]) -> Image.Image:
    """Deterministic procedural image used when --selftest has no --ref."""
    w, h = working
    img = Image.new("L", (w, h), 24)
    px = img.load()
    for y in range(h):
        for x in range(w):
            v = 24 + (x * 120) // w + (y * 60) // h
            if (x // 16 + y // 16) % 2 == 0:
                v += 48
            if (x - w // 3) ** 2 + (y - h // 3) ** 2 < (min(w, h) // 6) ** 2:
                v = 230
            if abs((x + y) - (w + h) // 2) < 6:
                v = 200
            px[x, y] = max(0, min(255, v))
    return img


def selftest(ref_path: str | None, working: tuple[int, int]) -> int:
    """Positive + negative self-verification. All checks are real runs."""
    import tempfile

    ok = 0
    total = 10
    tmpdir = tempfile.mkdtemp(prefix="cmp_visual_selftest_")
    tdp = Path(tmpdir)

    if ref_path and Path(ref_path).is_file():
        ref = Image.open(ref_path)
        ref.load()
        ref_p = str(Path(ref_path))
    else:
        ref = _synthetic_ref(working)
        ref_p = str(tdp / "ref.png")
        ref.save(ref_p)

    th, th_src = load_thresholds(None)
    base = compare(ref_p, ref_p, th, th_src, working)

    # [1] identical images: SSIM == 1.0, bbox == 0
    s1, b1 = base["ssim"]["value"], base["diff"]["regions_total"]
    p1 = (s1 == 1.0) and (b1 == 0)
    print(f"[1/{total}] identical: SSIM={s1} (expect 1.0), bbox={b1} (expect 0) -> "
          f"{'PASS' if p1 else 'FAIL'}")
    ok += p1

    # [2] content block shifted: bbox hits expected area, and gate FAILS
    rw, rh = ref.size
    bx0, by0 = rw // 2, rh // 2
    bw = max(32, rw // 8)
    shift = max(48, rw // 6)
    mod = ref.copy()
    patch = ref.crop((bx0, by0, bx0 + bw, by0 + bw))
    mod.paste(patch, (bx0 + shift, by0))
    mod_path = tdp / "shift.png"
    mod.save(mod_path)
    cmp2 = compare(str(mod_path), ref_p, th, th_src, working)
    ex = (round(bx0 * working[0] / rw), round(by0 * working[1] / rh),
          round((bw + shift) * working[0] / rw), round(bw * working[1] / rh))
    hit = [b for b in cmp2["diff"]["bboxes"]
           if b["x"] < ex[0] + ex[2] and b["x"] + b["w"] > ex[0]
           and b["y"] < ex[1] + ex[3] and b["y"] + b["h"] > ex[1]]
    n2 = cmp2["diff"]["regions_total"]
    gated_th, _ = load_thresholds(None)
    gated_th["ssim_min"] = 0.999
    cmp2g = compare(str(mod_path), ref_p, gated_th, "selftest", working)
    p2 = (n2 > 0 and len(hit) > 0 and cmp2g["verdict"] == "fail")
    print(f"[2/{total}] block shift {shift}px: bbox={n2} (expect >0), "
          f"hits expected area={len(hit)} (expect >=1), gated verdict="
          f"{cmp2g['verdict']} (expect fail) -> "
          f"{'PASS' if p2 else 'FAIL'}")
    ok += p2

    # [3] gaussian blur: SSIM decreases and bbox > 0
    from PIL import ImageFilter
    blur = ref.filter(ImageFilter.GaussianBlur(2.0))
    blur_path = tdp / "blur.png"
    blur.save(blur_path)
    cmp3 = compare(str(blur_path), ref_p, th, th_src, working)
    s3, n3 = cmp3["ssim"]["value"], cmp3["diff"]["regions_total"]
    p3 = (s3 < s1) and (n3 > 0)
    print(f"[3/{total}] blur r=2.0: SSIM {s1} -> {s3} (expect drop), "
          f"bbox={n3} (expect >0) -> {'PASS' if p3 else 'FAIL'}")
    ok += p3

    # [4] determinism: two runs produce byte-identical stdout
    h = []
    for _ in range(2):
        r = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), ref_p, ref_p],
            capture_output=True, text=True, check=True)
        h.append(hashlib.sha256(r.stdout.encode()).hexdigest())
    p4 = h[0] == h[1]
    print(f"[4/{total}] two runs sha256 equal: {h[0][:16]} = {h[1][:16]} -> "
          f"{'PASS' if p4 else 'FAIL'}")
    ok += p4

    # [5] region mode identity: only new cropped, ref treated as same-region patch
    rx, ry, rw2, rh2 = 0, 0, working[0] // 2, working[1] // 2
    design = ref.convert("RGB").resize(working, Image.Resampling.LANCZOS)
    rnew = tdp / "region_new.png"
    rref = tdp / "region_ref.png"
    design.save(rnew)
    design.crop((rx, ry, rx + rw2, ry + rh2)).save(rref)
    cmp5 = compare(str(rnew), str(rref), th, th_src, working,
                   region=(rx, ry, rw2, rh2))
    p5 = (cmp5["ssim"]["value"] == 1.0
          and cmp5["diff"]["regions_total"] == 0
          and cmp5["mode"] == "region"
          and cmp5["region"]["applied_to"] == "new"
          and cmp5["new"]["crop_size"] == [rw2, rh2])
    print(f"[5/{total}] region identity: SSIM={cmp5['ssim']['value']} (expect 1.0), "
          f"bbox={cmp5['diff']['regions_total']} (expect 0) -> "
          f"{'PASS' if p5 else 'FAIL'}")
    ok += p5

    # [6] regions-from-full-frame: 2x ref scaled down then copied per region
    design6 = ref.convert("RGB").resize(working, Image.Resampling.LANCZOS)
    reff6 = tdp / "regions_ref_full.png"
    new6 = tdp / "regions_new.png"
    design6.resize((working[0] * 2, working[1] * 2),
                   Image.Resampling.LANCZOS).save(reff6)
    Image.open(reff6).convert("L").resize(working,
                                          Image.Resampling.LANCZOS).save(new6)
    regs6 = {"left": (0, 0, working[0] // 2, working[1]),
             "right": (working[0] // 2, 0, working[0] // 2, working[1])}
    cmp6 = compare_regions(str(new6), str(reff6), th, th_src, regs6)
    p6 = (cmp6["mode"] == "regions-from-full-frame"
          and cmp6["ref"]["scale_factors"] == [0.5, 0.5]
          and cmp6["full_frame_trend"]["verdict"] == "informational"
          and cmp6["verdict"] == "no_thresholds"
          and all(r["ssim"]["value"] == 1.0
                  and r["diff"]["regions_total"] == 0
                  and r["phash"]["distance"] == 0
                  for r in cmp6["regions"].values()))
    print(f"[6/{total}] regions-from-full-frame: "
          f"{ {n: r['ssim']['value'] for n, r in cmp6['regions'].items()} } "
          f"(expect all 1.0), trend={cmp6['full_frame_trend']['verdict']} -> "
          f"{'PASS' if p6 else 'FAIL'}")
    ok += p6

    # [7] C1 analytic regression: flat(0) vs flat(25)
    c1_const = (0.01 * 255.0) ** 2
    flat_a = Image.new("L", (64, 64), 0)
    s7, _ = windowed_ssim(flat_a, Image.new("L", (64, 64), 25))
    expect7 = c1_const / (25.0 * 25.0 + c1_const)
    p7 = abs(s7 - expect7) <= 1e-9
    print(f"[7/{total}] flat(0) vs flat(25): SSIM={s7:.9f} "
          f"expect C1/(625+C1)={expect7:.9f} -> {'PASS' if p7 else 'FAIL'}")
    ok += p7

    # [8] C1 analytic more values
    p8 = True
    d8 = []
    for v in (5, 128):
        s8, _ = windowed_ssim(flat_a, Image.new("L", (64, 64), v))
        e8 = c1_const / (float(v) * float(v) + c1_const)
        d8.append(f"v={v}: {s8:.9f}/{e8:.9f}")
        p8 = p8 and abs(s8 - e8) <= 1e-9
    print(f"[8/{total}] flat(0) vs flat(v): {'; '.join(d8)} -> "
          f"{'PASS' if p8 else 'FAIL'}")
    ok += p8

    # [9] horizontal-wrap shift invariance of SSIM (<= 1e-12)
    def _block_pair(w0: int, pairs0):
        da = bytearray(w0 * 64)
        db = bytearray(w0 * 64)
        for yy in range(64):
            base = yy * w0
            for xx in range(w0):
                a, b = pairs0[(xx // 16) % len(pairs0)]
                da[base + xx] = a
                db[base + xx] = b
        return bytes(da), bytes(db)

    def _roll_x(data0: bytes, w0: int, h0: int, s0: int) -> bytes:
        out0 = bytearray(w0 * h0)
        for yy in range(h0):
            base = yy * w0
            out0[base:base + w0] = (data0[base + w0 - s0:base + w0]
                                    + data0[base:base + w0 - s0])
        return bytes(out0)

    _pairs = ((255, 0), (0, 255), (200, 55), (55, 200),
              (128, 10), (10, 128), (230, 25), (25, 230))
    dA9, dB9 = _block_pair(128, _pairs)
    imA9 = Image.frombytes("L", (128, 64), dA9)
    imB9 = Image.frombytes("L", (128, 64), dB9)
    s9b, _ = windowed_ssim(imA9, imB9)
    p9 = True
    d9 = []
    for s0 in (8, 16, 24):
        rA = Image.frombytes("L", (128, 64), _roll_x(dA9, 128, 64, s0))
        rB = Image.frombytes("L", (128, 64), _roll_x(dB9, 128, 64, s0))
        s9, _ = windowed_ssim(rA, rB)
        d9.append(f"{s0}px:d={abs(s9 - s9b):.1e}")
        p9 = p9 and abs(s9 - s9b) <= 1e-12
    print(f"[9/{total}] horizontal-wrap invariance: base={s9b:.9f}, "
          f"{', '.join(d9)} -> {'PASS' if p9 else 'FAIL'}")
    ok += p9

    # [10] negative control: a blank/wrong frame under thresholds must FAIL
    blank = Image.new("L", working, 0)
    blank_path = tdp / "blank.png"
    blank.save(blank_path)
    cmp10 = compare(str(blank_path), ref_p, gated_th, "selftest", working)
    p10 = (cmp10["verdict"] == "fail" and cmp10["pass"] is False)
    print(f"[10/{total}] negative control blank frame: verdict={cmp10['verdict']} "
          f"(expect fail), SSIM={cmp10['ssim']['value']} -> "
          f"{'PASS' if p10 else 'FAIL'}")
    ok += p10

    print(f"SELFTEST {'PASS' if ok == total else 'FAIL'} ({ok}/{total})")
    return 0 if ok == total else 1


# ------------------------------------------------------------------ CLI ---
BATCH_JOBS_DEFAULT = 4
BATCH_JOBS_CAP = 8
BATCH_JOB_TIMEOUT = 240.0
BATCH_ARG_KEYS = ("--batch", "--batch-report", "--jobs", "--job-timeout")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="cmp_visual.py", add_help=True)
    ap.add_argument("inputs", nargs="*", help="<new.png> <ref.png>")
    ap.add_argument("--thresholds", default=None, help="thresholds JSON file")
    ap.add_argument("--json", default=None, help="write result JSON to a file")
    ap.add_argument("--size", default=None,
                    help="working size WxH (default 1280x720; exclusive with --region)")
    ap.add_argument("--region", default=None,
                    help="crop only new to x,y,w,h (design-space integer px; "
                         "ref is treated as a same-region patch)")
    ap.add_argument("--regions", default=None,
                    help="multi-region name=x,y,w,h;name2=... (design-space px; "
                         "requires --ref-full-frame)")
    ap.add_argument("--ref-full-frame", action="store_true",
                    help="ref is a full frame: scaled to design resolution then "
                         "cropped per region (mode=regions-from-full-frame)")
    ap.add_argument("--selftest", action="store_true", help="run self-verification")
    ap.add_argument("--ref", default=None,
                    help="reference image for --selftest (default: built-in synthetic)")
    ap.add_argument("--batch", default=None,
                    help="job manifest JSON: run all jobs in this process")
    ap.add_argument("--batch-report", default=None,
                    help="--batch report output (per-job exit/stdout/stderr/elapsed)")
    ap.add_argument("--jobs", type=int, default=None,
                    help=f"--batch worker count (default {BATCH_JOBS_DEFAULT}; "
                         f"1 = serial; cap {BATCH_JOBS_CAP})")
    ap.add_argument("--job-timeout", type=float, default=None, metavar="SEC",
                    help=f"--batch per-job time box in seconds "
                         f"(default {BATCH_JOB_TIMEOUT:g})")
    return ap


def run_args(args: argparse.Namespace) -> int:
    """Single comparison implementation shared by main() and --batch workers."""
    region = None
    regions = None
    if args.regions is not None:
        if args.region is not None:
            print("--regions and --region are mutually exclusive", file=sys.stderr)
            return 2
        if args.size is not None:
            print("--regions and --size are mutually exclusive", file=sys.stderr)
            return 2
        if not args.ref_full_frame:
            print("--regions requires --ref-full-frame", file=sys.stderr)
            return 2
        try:
            regions = parse_regions(args.regions)
        except ValueError as e:
            print(f"illegal --regions: {args.regions} -> {e}", file=sys.stderr)
            return 2
        working = DEFAULT_WORKING
    elif args.region is not None:
        try:
            region = parse_region(args.region)
        except ValueError as e:
            print(f"illegal --region: {args.region} -> {e}", file=sys.stderr)
            return 2
        if args.size is not None:
            print("--region and --size are mutually exclusive", file=sys.stderr)
            return 2
        working = (region[2], region[3])
    else:
        size_str = args.size or "1280x720"
        try:
            working = tuple(int(v) for v in size_str.lower().split("x"))
            if len(working) != 2 or working[0] % SSIM_WIN or working[1] % SSIM_WIN:
                raise ValueError
        except ValueError:
            print(f"illegal --size: {size_str} (need WxH divisible by {SSIM_WIN})",
                  file=sys.stderr)
            return 2

    if args.selftest:
        return selftest(args.ref, working)

    if len(args.inputs) != 2:
        ap.print_usage(sys.stderr)
        print("need <new.png> <ref.png> (or --selftest)", file=sys.stderr)
        return 2

    try:
        th, th_src = load_thresholds(args.thresholds)
        if regions is not None:
            result = compare_regions(args.inputs[0], args.inputs[1], th, th_src,
                                     regions)
        else:
            result = compare(args.inputs[0], args.inputs[1], th, th_src, working,
                             region=region)
    except FileNotFoundError as e:
        print(f"input error: {e}", file=sys.stderr)
        return 2
    except ValueError as e:
        print(f"input error: {e}", file=sys.stderr)
        return 2

    out = render_json(result)
    print(out)
    t = result["thresholds"]
    verdict = result["verdict"]
    if verdict == "pass":
        label = "PASS"
    elif verdict == "no_thresholds":
        label = "NO-THRESHOLDS(numbers only, no judgement)"
    else:
        label = "FAIL: " + "; ".join(result["fail_reasons"])
    if result["mode"] == "regions-from-full-frame":
        parts = []
        for rname, r in result["regions"].items():
            parts.append(
                f"{rname}[{r['x']},{r['y']},{r['w']},{r['h']}] "
                f"SSIM={r['ssim']['value']} bbox={r['diff']['regions_total']} "
                f"phash={r['phash']['distance']} mask={r['diff']['mask_pixels']} "
                f"diff_ratio={r['diff']['diff_ratio']}")
        ft = result["full_frame_trend"]
        print(f"RESULT REGIONS {'; '.join(parts)} | FULL-FRAME(informational) "
              f"SSIM={ft['ssim']['value']} bbox={ft['diff']['regions_total']} "
              f"phash={ft['phash']['distance']} "
              f"diff_ratio={ft['diff']['diff_ratio']} | {label}")
    else:
        region_tag = ""
        if result["region"] is not None:
            rg = result["region"]
            region_tag = f"REGION={rg['x']},{rg['y']},{rg['w']},{rg['h']} "
        print(f"RESULT {region_tag}"
              f"SSIM={result['ssim']['value']} bbox={result['diff']['regions_total']} "
              f"phash={result['phash']['distance']} "
              f"thresholds(ssim_min={t['ssim_min']}, max_bboxes={t['max_bboxes']}, "
              f"max_phash_distance={t['max_phash_distance']}, "
              f"max_diff_ratio={t.get('max_diff_ratio')}) "
              f"{label}")
    if args.json:
        jp = Path(args.json)
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(out + "\n", encoding="utf-8")
    return 0 if result["pass"] else 1


def _batch_job_args(argv: list[str]) -> str | None:
    bad = [k for k in BATCH_ARG_KEYS if k in argv]
    return f"job argv must not contain batch flags {bad}" if bad else None


def _batch_job(argv: list[str]) -> dict:
    import contextlib
    import io
    import time
    import traceback

    out_buf, err_buf = io.StringIO(), io.StringIO()
    t0 = time.time()
    rc = 1
    try:
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = run_args(build_parser().parse_args(argv))
    except SystemExit as e:
        rc = e.code if isinstance(e.code, int) else 2
    except BaseException:  # noqa: BLE001 - job-level isolation
        err_buf.write(traceback.format_exc())
        rc = 1
    return {"exit": rc, "stdout": out_buf.getvalue(), "stderr": err_buf.getvalue(),
            "elapsed": round(time.time() - t0, 3)}


def _batch_job_entry(job: tuple[str, list[str]]) -> dict:
    jid, argv = job
    why = _batch_job_args(argv)
    if why:
        return {"id": jid, "exit": 2, "stdout": "", "stderr": why + "\n",
                "elapsed": 0.0}
    out = _batch_job(argv)
    out["id"] = jid
    return out


def _batch_worker(tasks, results, wid: int) -> None:
    while True:
        item = tasks.get()
        if item is None:
            return
        idx, jid, argv = item
        results.put(("start", wid, idx))
        results.put(("done", wid, idx, _batch_job_entry((jid, argv))))


def _batch_timeout_result(jid: str, elapsed: float, timeout: float,
                          pid: int | None) -> dict:
    return {"id": jid, "exit": 124, "stdout": "",
            "stderr": (f"job timed out > {timeout:g}s -> SIGKILL worker pid {pid}; "
                       "other jobs in this batch still write their results\n"),
            "elapsed": elapsed, "timed_out": True, "killed_pid": pid}


def _run_batch_jobs(prepared: list[tuple[str, list[str]]], workers: int,
                    job_timeout: float) -> tuple[list[dict], float]:
    """N worker processes with a per-job time box; returns (results in input order, timeout)."""
    import multiprocessing
    import queue as _queue
    import time

    if not (math.isfinite(job_timeout) and job_timeout > 0):
        raise ValueError(f"illegal job timeout: {job_timeout!r} (need > 0 finite seconds)")

    try:
        ctx = multiprocessing.get_context("fork")
    except ValueError:
        ctx = multiprocessing.get_context()
    tasks = ctx.Queue()
    results = ctx.Queue()
    procs: dict[int, object] = {}
    running: dict[int, tuple[int, float]] = {}
    out: list[dict | None] = [None] * len(prepared)
    remaining = set(range(len(prepared)))

    def spawn(wid: int) -> None:
        p = ctx.Process(target=_batch_worker, args=(tasks, results, wid), daemon=True)
        p.start()
        procs[wid] = p

    def handle(msg: tuple) -> None:
        kind, wid, idx = msg[0], msg[1], msg[2]
        if kind == "start":
            running[wid] = (idx, time.monotonic())
            return
        payload = msg[3]
        payload["timed_out"] = False
        payload["killed_pid"] = None
        out[idx] = payload
        running.pop(wid, None)
        remaining.discard(idx)

    def drain() -> None:
        while True:
            try:
                handle(results.get_nowait())
            except _queue.Empty:
                return

    for wid in range(workers):
        spawn(wid)
    for idx, (jid, argv) in enumerate(prepared):
        tasks.put((idx, jid, argv))
    try:
        while remaining:
            drain()
            now = time.monotonic()
            for wid, p in list(procs.items()):
                if p.is_alive():
                    continue
                procs.pop(wid)
                held = running.pop(wid, None)
                if held is not None:
                    idx, t0 = held
                    out[idx] = {"id": prepared[idx][0], "exit": 1, "stdout": "",
                                "stderr": (f"worker pid {p.pid} exited abnormally "
                                           f"(exitcode={p.exitcode}); job interrupted\n"),
                                "elapsed": round(now - t0, 3), "timed_out": False,
                                "killed_pid": None}
                    remaining.discard(idx)
                if remaining:
                    spawn(wid)
            for wid, (idx, t0) in list(running.items()):
                if now - t0 < job_timeout:
                    continue
                p = procs.pop(wid, None)
                pid = p.pid if p is not None else None
                if p is not None:
                    p.kill()
                    p.join(5.0)
                out[idx] = _batch_timeout_result(prepared[idx][0], round(now - t0, 3),
                                                 job_timeout, pid)
                remaining.discard(idx)
                running.pop(wid, None)
                if remaining:
                    spawn(wid)
            if not remaining:
                break
            wait = 0.1
            if running:
                wait = min(wait, max(0.0, min(t0 + job_timeout for _, t0 in running.values())
                                     - time.monotonic()))
            try:
                handle(results.get(timeout=wait))
            except _queue.Empty:
                pass
    finally:
        for _ in procs:
            tasks.put(None)
        for p in procs.values():
            p.join(5.0)
            if p.is_alive():
                p.kill()
                p.join(5.0)
        for q in (tasks, results):
            q.close()
    return [r if r is not None else
            {"id": prepared[i][0], "exit": 1, "stdout": "",
             "stderr": "internal error: job has no result\n", "elapsed": 0.0,
             "timed_out": False, "killed_pid": None}
            for i, r in enumerate(out)], job_timeout


def run_batch(args: argparse.Namespace) -> int:
    try:
        spec = json.loads(Path(args.batch).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print(f"--batch cannot read job manifest {args.batch}: {e}", file=sys.stderr)
        return 2
    jobs = spec.get("jobs") if isinstance(spec, dict) else spec
    if not isinstance(jobs, list) or not jobs:
        print(f"--batch job manifest empty or malformed: {args.batch}", file=sys.stderr)
        return 2
    requested = BATCH_JOBS_DEFAULT if args.jobs is None else args.jobs
    if requested < 1:
        print(f"illegal --jobs: {requested} (need >= 1)", file=sys.stderr)
        return 2
    workers = min(requested, BATCH_JOBS_CAP)
    if workers != requested:
        print(f"BATCH: --jobs {requested} exceeds cap {BATCH_JOBS_CAP} -> clamped to {workers}",
              file=sys.stderr)
    job_timeout = BATCH_JOB_TIMEOUT if args.job_timeout is None else float(args.job_timeout)
    if not (math.isfinite(job_timeout) and job_timeout > 0):
        print(f"illegal --job-timeout: {args.job_timeout} (need > 0 finite seconds)",
              file=sys.stderr)
        return 2
    prepared = [(str(j.get("id") or f"job{i}"), [str(a) for a in (j.get("argv") or [])])
                for i, j in enumerate(jobs)]
    results, job_timeout_effective = _run_batch_jobs(prepared, workers, job_timeout)
    fails = [r for r in results if r["exit"] != 0]
    for r in fails:
        tail = (r["stderr"] or "").strip().splitlines()
        print(f"BATCH FAIL {r['id']} exit={r['exit']}"
              + (f": {tail[-1]}" if tail else ""), file=sys.stderr)
    rc = 2 if any(r["exit"] == 2 for r in results) else (1 if fails else 0)
    timed_out = [r for r in results if r.get("timed_out")]
    if timed_out:
        print(f"BATCH TIMEOUT {len(timed_out)} job(s) > {job_timeout:g}s "
              f"({len(results) - len(timed_out)} others still wrote results)",
              file=sys.stderr)
    print(f"BATCH {len(results)} jobs / {workers} workers / {len(fails)} failed -> exit={rc}",
          file=sys.stderr)
    if args.batch_report:
        rp = Path(args.batch_report)
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(json.dumps({"tool": "cmp_visual", "version": VERSION,
                                  "jobs_workers": workers, "exit": rc, "jobs": results,
                                  "jobs_requested": requested,
                                  "jobs_cap": BATCH_JOBS_CAP,
                                  "job_timeout": job_timeout,
                                  "job_timeout_effective": job_timeout_effective},
                                 ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return rc


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    if args.batch is not None:
        return run_batch(args)
    if (args.jobs is not None or args.batch_report is not None
            or args.job_timeout is not None):
        print("--jobs / --batch-report / --job-timeout require --batch", file=sys.stderr)
        return 2
    return run_args(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
