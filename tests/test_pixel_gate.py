#!/usr/bin/env python3
"""test_pixel_gate.py — library-free test suite (runs with plain Python or pytest).

Runs every self-verification entry point plus a few end-to-end assertions:
  * algorithm self-test (positive + negative cases)
  * system gate self-test (positive + negative + margins)
  * drift auditor self-test and a zero-drift check against the baseline
  * job-queue, virtual-display and GPU-watchdog self-tests
  * synthetic fixture determinism
  * a negative end-to-end gate run that must exit non-zero

Run:  python3 tests/test_pixel_gate.py
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOOLS = REPO / "tools"
FIX_OUT = REPO / "fixtures" / "out"


def run(cmd, cwd=REPO, env=None, timeout=300):
    e = dict(os.environ)
    if env:
        e.update(env)
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True,
                          env=e, timeout=timeout)


class TestPixelGate(unittest.TestCase):
    def test_cmp_visual_selftest(self):
        r = run([sys.executable, str(TOOLS / "cmp_visual.py"), "--selftest"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("SELFTEST PASS (10/10)", r.stdout)

    def test_gate_selftest(self):
        r = run([sys.executable, str(TOOLS / "gate_selftest.py")])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("GATE SELFTEST PASS", r.stdout)

    def test_drift_auditor_selftest(self):
        r = run([sys.executable, str(TOOLS / "gate_drift_audit.py"), "--self-test"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("SELFTEST PASS", r.stdout)

    def test_drift_check_zero(self):
        r = run([sys.executable, str(TOOLS / "gate_drift_audit.py"), "--check"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("0 drift", r.stdout)

    def test_cargo_q_selftest(self):
        r = run(["bash", str(TOOLS / "cargo_q.sh"), "--self-test"], timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("FAIL=0", r.stdout)

    def test_vdisplay_selftest(self):
        r = run(["bash", str(TOOLS / "vdisplay.sh"), "--self-test"], timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("all assertions passed", r.stdout)

    def test_gpu_watchdog_selftest(self):
        r = run([sys.executable, str(TOOLS / "gpu_watchdog.py"), "--self-test"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("SELFTEST PASS", r.stdout)

    def test_synthetic_fixtures_deterministic(self):
        gen = [sys.executable, str(REPO / "fixtures" / "gen_synthetic.py")]
        with tempfile.TemporaryDirectory(prefix="pg_det_") as td:
            a, b = Path(td) / "a", Path(td) / "b"
            self.assertEqual(run(gen + ["--out", str(a)]).returncode, 0)
            self.assertEqual(run(gen + ["--out", str(b)]).returncode, 0)
            files_a = sorted(p.name for p in a.glob("*.png"))
            files_b = sorted(p.name for p in b.glob("*.png"))
            self.assertEqual(files_a, files_b)
            self.assertTrue(files_a)
            for name in files_a:
                self.assertEqual((a / name).read_bytes(), (b / name).read_bytes(),
                                 f"non-deterministic fixture: {name}")

    def test_negative_gate_exits_nonzero(self):
        with tempfile.TemporaryDirectory(prefix="pg_neg_") as td:
            blank = Path(td) / "blank.png"
            from PIL import Image
            Image.new("RGB", (1280, 720), (0, 0, 0)).save(blank)
            r = run(["bash", str(TOOLS / "cmp_visual.sh"), "panel_a"],
                    env={"PIXEL_GATE_WORKDIR": td,
                         "PIXEL_GATE_RENDER_CMD": f'cp "{blank}" "$OUT"'})
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("| FAIL", r.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
