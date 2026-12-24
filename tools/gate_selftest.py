#!/usr/bin/env python3
"""gate_selftest.py — system-level positive + negative self-verification.

Runs the real gate (`tools/cmp_visual.sh` -> `tools/cmp_visual.py`) over the
synthetic fixtures and asserts both polarities:

  positive  the correct synthetic frame for each panel MUST PASS
  negative  an injected bad frame MUST FAIL, one case per failure mode:
            wrong_panel, blank, blur, shift, state_inversion

It also checks: determinism (two runs -> identical RESULT line), threshold
margin (positive inside thresholds with room to spare; each negative outside at
least one threshold), and runs the engine and drift-auditor self-checks.

Usage:
    python3 tools/gate_selftest.py              # run everything
    python3 tools/gate_selftest.py --panel panel_a
    python3 tools/gate_selftest.py --skip-engine-self

Exit codes: 0 every expectation held; 1 at least one expectation failed;
2 environment/input error.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageFilter, ImageOps

REPO = Path(__file__).resolve().parent.parent
SH = REPO / "tools" / "cmp_visual.sh"
CMP = REPO / "tools" / "cmp_visual.py"
AUDIT = REPO / "tools" / "gate_drift_audit.py"
GEN = REPO / "fixtures" / "gen_synthetic.py"
CONFIG = REPO / "config" / "panels.example.json"
THRESHOLDS = REPO / "config" / "thresholds.example.json"

NEG_CASES = ("wrong_panel", "blank", "blur", "shift", "state_inversion")
SHIFT_PX = 24
BLUR_RADIUS = 2.5


def load_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def resolve(p: str) -> Path:
    pp = Path(p)
    return pp if pp.is_absolute() else (REPO / pp)


def run_gate(panel: str, workdir: Path, render_cmd: str | None = None) -> tuple[int, str, str]:
    """Run `bash cmp_visual.sh <panel>`; returns (exit code, stdout, last RESULT line)."""
    env = dict(os.environ)
    env["PIXEL_GATE_WORKDIR"] = str(workdir)
    if render_cmd is not None:
        env["PIXEL_GATE_RENDER_CMD"] = render_cmd
    else:
        env.pop("PIXEL_GATE_RENDER_CMD", None)
    proc = subprocess.run(["bash", str(SH), panel], capture_output=True,
                          text=True, env=env, timeout=300)
    out = proc.stdout
    result_lines = [ln for ln in out.splitlines() if ln.startswith("RESULT ")]
    return proc.returncode, out, (result_lines[-1] if result_lines else "")


def parse_metrics(result_line: str) -> dict:
    """Extract the worst-region ssim / diff_ratio from a RESULT line."""
    ssims: list[float] = []
    drs: list[float] = []
    for tok in result_line.replace("|", " ").replace(";", " ").split():
        if tok.startswith("SSIM="):
            try:
                ssims.append(float(tok[5:]))
            except ValueError:
                pass
        elif tok.startswith("diff_ratio="):
            try:
                drs.append(float(tok[11:]))
            except ValueError:
                pass
    return {"ssim_min": min(ssims) if ssims else None,
            "diff_ratio_max": max(drs) if drs else None}


def bad_frame(panel: str, case: str, panels: list[str], td: Path,
              cfg: dict) -> Path:
    """Derive one bad frame from a panel's correct synthetic frame."""
    base = Image.open(resolve(cfg["panels"][panel]["ref"])).convert("RGB")
    # design-size frame: take the panel's correct frame at design resolution
    gen_out = td / f"gen_{panel}.png"
    subprocess.run([sys.executable, str(GEN), "--emit-new", panel,
                    "--out", str(gen_out)], check=True, capture_output=True)
    correct = Image.open(gen_out).convert("RGB")
    out = td / f"bad_{panel}_{case}.png"
    if case == "wrong_panel":
        other = panels[(panels.index(panel) + 1) % len(panels)]
        subprocess.run([sys.executable, str(GEN), "--emit-new", other,
                        "--out", str(out)], check=True, capture_output=True)
        return out
    if case == "blank":
        Image.new("RGB", correct.size, (0, 0, 0)).save(out)
    elif case == "blur":
        correct.filter(ImageFilter.GaussianBlur(BLUR_RADIUS)).save(out)
    elif case == "shift":
        shifted = correct.copy()
        shifted.paste(correct.crop((0, 0, correct.width - SHIFT_PX, correct.height)),
                      (SHIFT_PX, 0))
        shifted.save(out)
    elif case == "state_inversion":
        ImageOps.invert(correct).save(out)
    else:
        raise SystemExit(f"unknown negative case: {case}")
    return out


def run_engine_selftest() -> bool:
    proc = subprocess.run([sys.executable, str(CMP), "--selftest"],
                          capture_output=True, text=True, timeout=300)
    print(proc.stdout.strip())
    return proc.returncode == 0


def run_drift_selftest() -> bool:
    proc = subprocess.run([sys.executable, str(AUDIT), "--self-test"],
                          capture_output=True, text=True, timeout=120)
    print(proc.stdout.strip())
    return proc.returncode == 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="gate_selftest.py")
    ap.add_argument("--panel", default=None, help="run only one panel")
    ap.add_argument("--config", default=str(CONFIG))
    ap.add_argument("--thresholds", default=str(THRESHOLDS))
    ap.add_argument("--skip-engine-self", action="store_true")
    args = ap.parse_args(argv)

    cfg = load_config(Path(args.config))
    panels = list(cfg.get("panels", {}).keys())
    if args.panel:
        if args.panel not in panels:
            print(f"gate_selftest: unknown panel '{args.panel}'", file=sys.stderr)
            return 2
        panels = [args.panel]
    if not panels:
        print("gate_selftest: no panels configured", file=sys.stderr)
        return 2

    th = json.loads(Path(args.thresholds).read_text(encoding="utf-8"))
    ssim_min = th.get("ssim_min")
    max_diff_ratio = th.get("max_diff_ratio")

    ok = 0
    total = 0

    with tempfile.TemporaryDirectory(prefix="pg_selftest_") as tdstr:
        td = Path(tdstr)
        workdir = td / "work"
        workdir.mkdir()

        print("== positive: correct synthetic frame must PASS ==")
        pos_metrics: dict[str, dict] = {}
        for panel in panels:
            rc, _, line = run_gate(panel, workdir)
            m = parse_metrics(line)
            pos_metrics[panel] = m
            passed = (rc == 0 and "| PASS" in line and "| FAIL" not in line)
            total += 1
            ok += passed
            print(f"[{'PASS' if passed else 'FAIL'}] positive {panel}: exit={rc} "
                  f"ssim_min={m['ssim_min']} diff_ratio_max={m['diff_ratio_max']}")

        print("== negative: injected bad frames must FAIL ==")
        neg_metrics: dict[str, dict[str, dict]] = {}
        for panel in panels:
            neg_metrics[panel] = {}
            for case in NEG_CASES:
                bad = bad_frame(panel, case, panels, td, cfg)
                render_cmd = f'cp "{bad}" "$OUT"'
                rc, _, line = run_gate(panel, workdir, render_cmd)
                m = parse_metrics(line)
                neg_metrics[panel][case] = m
                failed = (rc == 1 and "| FAIL" in line)
                total += 1
                ok += failed
                print(f"[{'PASS' if failed else 'FAIL'}] negative {panel}/{case}: "
                      f"exit={rc} expect_fail={'yes' if failed else 'NO'} "
                      f"ssim_min={m['ssim_min']} diff_ratio_max={m['diff_ratio_max']}")

        print("== determinism: two runs of one panel produce identical RESULT ==")
        p0 = panels[0]
        rc1, _, line1 = run_gate(p0, workdir)
        rc2, _, line2 = run_gate(p0, workdir)
        det = (rc1 == rc2 and line1 == line2 and line1 != "")
        total += 1
        ok += det
        print(f"[{'PASS' if det else 'FAIL'}] determinism {p0}: identical={det}")

        print("== margin: positives inside thresholds, negatives outside ==")
        if ssim_min is not None:
            pos_margin = min((pos_metrics[p]["ssim_min"] or 0.0) - ssim_min
                             for p in panels)
            inside = pos_margin > 0.0
            total += 1
            ok += inside
            print(f"[{'PASS' if inside else 'FAIL'}] positive SSIM margin over "
                  f"ssim_min({ssim_min}) = {pos_margin:.6f} (expect > 0)")
        if max_diff_ratio is not None:
            pos_margin = min(max_diff_ratio - (pos_metrics[p]["diff_ratio_max"] or 1.0)
                             for p in panels)
            inside = pos_margin > 0.0
            total += 1
            ok += inside
            print(f"[{'PASS' if inside else 'FAIL'}] positive diff_ratio margin under "
                  f"max_diff_ratio({max_diff_ratio}) = {pos_margin:.6f} (expect > 0)")
        # every negative must be outside at least one threshold
        weak = []
        for panel in panels:
            for case in NEG_CASES:
                m = neg_metrics[panel][case]
                out_ssim = (ssim_min is not None and m["ssim_min"] is not None
                            and m["ssim_min"] < ssim_min)
                out_dr = (max_diff_ratio is not None
                          and m["diff_ratio_max"] is not None
                          and m["diff_ratio_max"] > max_diff_ratio)
                if not (out_ssim or out_dr):
                    weak.append(f"{panel}/{case}")
        separated = not weak
        total += 1
        ok += separated
        print(f"[{'PASS' if separated else 'FAIL'}] every negative outside a "
              f"threshold: weak={weak if weak else 'none'}")

    if not args.skip_engine_self:
        print("== engine self-test (cmp_visual.py --selftest) ==")
        eng = run_engine_selftest()
        total += 1
        ok += eng
        print("== drift auditor self-test (gate_drift_audit.py --self-test) ==")
        aud = run_drift_selftest()
        total += 1
        ok += aud

    print(f"GATE SELFTEST {'PASS' if ok == total else 'FAIL'} ({ok}/{total})")
    return 0 if ok == total else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
