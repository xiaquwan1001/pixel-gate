#!/usr/bin/env python3
"""gpu_watchdog.py — GPU VRAM watchdog and process-tree guard.

Two capabilities:

  --check-gpu-memory   Query VRAM usage via nvidia-smi and judge it against a
                       threshold (no processes are started or signalled).
                       exit 0 below threshold; 3 over; 4 unavailable
                       (fail-closed); 1 usage/config error.

  --pid-file FILE      Watch GPU VRAM while a renderer runs. On an over-threshold
                       hit, either report it or gracefully shut down only the
                       processes recorded in the pid file (SIGTERM -> grace ->
                       SIGKILL), re-verifying each PID's cmdline before signalling
                       so PID reuse can never kill an unrelated process.

Rules (hard): never pkill/killall/by-name; never signal a PID outside the pid
file; before signalling, re-check /proc/<pid>/cmdline against the configured
target marker. A missing/empty/malformed pid file is fail-closed (exit 4),
never silently treated as an empty target set.

Usage:
  python3 tools/gpu_watchdog.py --check-gpu-memory [--vram-threshold-pct 90]
  python3 tools/gpu_watchdog.py --pid-file runs/watchdog_pids.json \\
      [--interval 10] [--on-hit report|graceful] [--max-runtime 1800] [--once] \\
      [--target-marker PATHSUBSTR] [--json OUT]
  python3 tools/gpu_watchdog.py --self-test

Environment (optional):
  GPU_VRAM_THRESHOLD_PCT    default threshold percent (90.0)
  GPU_VRAM_SMI_TIMEOUT_S    nvidia-smi timeout seconds (5.0)
  PIXEL_GATE_TARGET_MARKER  cmdline substring identifying our renderer process
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

GPU_MEM_CMD = ["nvidia-smi", "--query-gpu=memory.used,memory.total",
               "--format=csv,noheader,nounits"]
DEFAULT_VRAM_THRESHOLD_PCT = 90.0
DEFAULT_NVIDIA_SMI_TIMEOUT_S = 5.0
ENV_VRAM_THRESHOLD_PCT = "GPU_VRAM_THRESHOLD_PCT"
ENV_NVIDIA_SMI_TIMEOUT_S = "GPU_VRAM_SMI_TIMEOUT_S"
ENV_TARGET_MARKER = "PIXEL_GATE_TARGET_MARKER"


def resolve_vram_threshold_pct(arg=None, env=None):
    env = os.environ if env is None else env
    raw = arg if arg is not None else env.get(ENV_VRAM_THRESHOLD_PCT)
    if raw is None or str(raw).strip() == "":
        return DEFAULT_VRAM_THRESHOLD_PCT
    try:
        val = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"VRAM threshold is not a number: {raw!r}")
    if not (0 < val <= 100):
        raise ValueError(f"VRAM threshold must be in (0, 100]: {val}")
    return val


def resolve_nvidia_smi_timeout_s(arg=None, env=None):
    env = os.environ if env is None else env
    raw = arg if arg is not None else env.get(ENV_NVIDIA_SMI_TIMEOUT_S)
    if raw is None or str(raw).strip() == "":
        return DEFAULT_NVIDIA_SMI_TIMEOUT_S
    try:
        val = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"nvidia-smi timeout is not a number: {raw!r}")
    if not (val > 0):
        raise ValueError(f"nvidia-smi timeout must be > 0: {val}")
    return val


def parse_nvidia_memory(text):
    """Parse first csv line `used, total` (MiB); bad format/non-positive total -> None."""
    if not isinstance(text, str):
        return None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [x.strip() for x in line.split(",")]
        if len(parts) != 2:
            return None
        try:
            used = float(parts[0])
            total = float(parts[1])
        except ValueError:
            return None
        if used < 0 or total <= 0 or used > total * 10:
            return None
        return used, total
    return None


def query_gpu_memory(timeout=None, command=None, env=None):
    """Query VRAM usage. status: ok | missing | timeout | error | parse_error."""
    env = os.environ if env is None else env
    cmd = list(command or GPU_MEM_CMD)
    try:
        timeout_s = resolve_nvidia_smi_timeout_s(timeout, env)
    except ValueError:
        timeout_s = DEFAULT_NVIDIA_SMI_TIMEOUT_S
    res = {"status": "error", "used_mib": None, "total_mib": None, "pct": None,
           "raw": "", "error": None, "command": cmd, "timeout_s": timeout_s}
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
    except FileNotFoundError:
        res["status"] = "missing"
        res["error"] = f"nvidia-smi not found: {cmd[0]}"
        return res
    except subprocess.TimeoutExpired:
        res["status"] = "timeout"
        res["error"] = f"nvidia-smi timeout (> {timeout_s}s)"
        return res
    except Exception as e:
        res["status"] = "error"
        res["error"] = f"nvidia-smi call failed: {e}"
        return res
    res["raw"] = (cp.stdout or "").strip()[:200]
    if cp.returncode != 0:
        res["status"] = "error"
        res["error"] = (f"nvidia-smi rc={cp.returncode}: "
                        f"{(cp.stderr or cp.stdout or '').strip()[:160]}")
        return res
    parsed = parse_nvidia_memory(cp.stdout or "")
    if parsed is None:
        res["status"] = "parse_error"
        res["error"] = f"unparseable nvidia-smi output: {res['raw']!r}"
        return res
    used, total = parsed
    res.update(status="ok", used_mib=round(used, 2), total_mib=round(total, 2),
               pct=round(used / total * 100.0, 2))
    return res


def judge_gpu_memory(res, threshold_pct):
    """ok | over | unavailable; an indeterminate query is never ok."""
    if res.get("status") != "ok":
        return "unavailable"
    return "over" if res.get("pct", 0) > threshold_pct else "ok"


def gpu_memory_report_line(res, threshold_pct, verdict=None):
    verdict = verdict or judge_gpu_memory(res, threshold_pct)
    line = (f"GPU_MEMORY status={res.get('status')} verdict={verdict} "
            f"used_mib={res.get('used_mib')} total_mib={res.get('total_mib')} "
            f"pct={res.get('pct')} threshold_pct={threshold_pct} "
            f"timeout_s={res.get('timeout_s')}")
    if res.get("error"):
        line += f" error={res['error']!r}"
    return line


def log(msg):
    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def read_cmdline(pid: int) -> str:
    try:
        raw = open(f"/proc/{pid}/cmdline", "rb").read()
        return raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()
    except Exception:
        return ""


def pid_state(pid: int) -> str:
    try:
        st = open(f"/proc/{pid}/stat", "rb").read().decode("utf-8", "replace")
        return st[st.rindex(")") + 2:].split()[0]
    except Exception:
        return ""


def pid_alive(pid: int) -> bool:
    return pid_state(pid) not in ("", "Z")


def children_of(pid: int) -> set:
    out = set()
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            st = open(f"/proc/{entry}/stat", "rb").read().decode("utf-8", "replace")
            ppid = int(st[st.rindex(")") + 2:].split()[1])
            if ppid == pid:
                out.add(int(entry))
        except Exception:
            continue
    return out


def tree_of(pids) -> set:
    """pids and all descendants (BFS)."""
    seen = set()
    frontier = [int(p) for p in pids if int(p) > 0]
    while frontier:
        cur = frontier.pop()
        if cur in seen:
            continue
        seen.add(cur)
        frontier.extend(children_of(cur))
    return seen


def _valid_pid(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def load_pid_file(path: Path) -> dict:
    """Load pid-file (JSON object/list, or plain text one PID per line).

    Missing/empty/malformed/empty-pids returns an `error` field (fail-closed).
    """
    def err(kind, msg):
        return {"root": None, "pids": [], "error": kind, "error_msg": msg}

    try:
        text = path.read_text()
    except FileNotFoundError:
        return err("missing", f"pid-file not found: {path}")
    except Exception as e:
        return err("unreadable", f"pid-file unreadable: {path}: {e}")
    if not text.strip():
        return err("empty", f"pid-file is empty: {path}")
    try:
        obj = json.loads(text)
    except Exception:
        obj = None
        json_bad = True
    else:
        json_bad = False
    if not json_bad:
        if isinstance(obj, dict):
            raw_pids = obj.get("pids")
            if not isinstance(raw_pids, list) or not raw_pids:
                return err("bad_pids", f"pids must be a non-empty list: {raw_pids!r}")
            if not all(_valid_pid(p) for p in raw_pids):
                return err("bad_pids", f"pids contain non-positive integers: {raw_pids!r}")
            root = obj.get("root")
            if root is not None and not _valid_pid(root):
                return err("bad_root", f"root must be a positive integer or null: {root!r}")
            pids = list(raw_pids)
            if root is not None and root not in pids:
                pids.insert(0, root)
            return {"root": root, "pids": pids, "error": None, "error_msg": None}
        if isinstance(obj, list):
            if not obj or not all(_valid_pid(p) for p in obj):
                return err("bad_pids", f"PID list empty or has non-positive: {obj!r}")
            return {"root": None, "pids": list(obj), "error": None, "error_msg": None}
        return err("bad_format", f"pid-file top level must be object or list: "
                                 f"{type(obj).__name__}")
    toks = text.split()
    if toks and all(t.isdigit() and int(t) > 0 for t in toks):
        pids = [int(t) for t in toks]
        return {"root": None, "pids": pids, "error": None, "error_msg": None}
    return err("bad_json", f"pid-file is neither valid JSON nor plain PID list: {path}")


def is_our_target(pid: int, marker: str):
    """PID-reuse guard: cmdline must contain the target marker to allow a signal."""
    c = read_cmdline(pid)
    if not c:
        return False, "cmdline unreadable (process gone or permission denied)"
    if marker and marker.lower() in c.lower():
        return True, c[:120]
    return False, f"cmdline lacks target marker {marker!r} (possible PID reuse): {c[:120]}"


def shutdown_ours(pids, term_grace: float, marker: str):
    """SIGTERM -> term_grace -> SIGKILL, re-checking cmdline before each signal."""
    signaled, refused = [], []
    for pid in sorted(set(pids)):
        ok, why = is_our_target(pid, marker)
        if not ok:
            refused.append({"pid": pid, "why": why})
            log(f"refuse to signal pid={pid}: {why}")
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            signaled.append({"pid": pid, "signal": "SIGTERM", "cmdline": why})
            log(f"SIGTERM -> pid={pid} ({why})")
        except ProcessLookupError:
            signaled.append({"pid": pid, "signal": "SIGTERM", "note": "already gone"})
        except PermissionError as e:
            refused.append({"pid": pid, "why": f"EPERM: {e}"})
    real = [s for s in signaled if not s.get("note")]
    deadline = time.time() + term_grace
    while real and time.time() < deadline and any(pid_alive(s["pid"]) for s in real):
        time.sleep(0.2)
    for s in real:
        pid = s["pid"]
        if not pid_alive(pid):
            continue
        ok2, why2 = is_our_target(pid, marker)
        if not ok2:
            s["kill_refused"] = why2
            refused.append({"pid": pid,
                            "why": f"SIGKILL recheck failed: {why2}"})
            log(f"!! refuse SIGKILL pid={pid}: {why2}")
            continue
        try:
            os.kill(pid, signal.SIGKILL)
            s["signal"] = "SIGTERM->SIGKILL"
            log(f"SIGKILL -> pid={pid} (still alive after grace {term_grace}s)")
        except ProcessLookupError:
            pass
    time.sleep(0.3)
    leftover = [s["pid"] for s in real if pid_alive(s["pid"])]
    return signaled, refused, leftover


def write_report(path: Path, obj: dict) -> None:
    try:
        path.write_text(json.dumps(obj, ensure_ascii=False, indent=2))
        log(f"watchdog report -> {path}")
    except Exception as e:
        log(f"!! watchdog report write failed {path}: {e}")


def self_test() -> int:
    cases: list[tuple[str, bool]] = []
    cases.append(("parse used,total", parse_nvidia_memory("512, 8192") == (512.0, 8192.0)))
    cases.append(("parse rejects non-positive total", parse_nvidia_memory("5, 0") is None))
    cases.append(("parse rejects empty", parse_nvidia_memory("") is None))
    res_ok = {"status": "ok", "pct": 50.0}
    res_over = {"status": "ok", "pct": 95.0}
    cases.append(("judge ok", judge_gpu_memory(res_ok, 90.0) == "ok"))
    cases.append(("judge over", judge_gpu_memory(res_over, 90.0) == "over"))
    cases.append(("judge unavailable never ok",
                  judge_gpu_memory({"status": "missing", "pct": None}, 90.0) == "unavailable"))
    cases.append(("threshold default", resolve_vram_threshold_pct(None, {}) == 90.0))
    cases.append(("threshold env override",
                  resolve_vram_threshold_pct(None, {ENV_VRAM_THRESHOLD_PCT: "75"}) == 75.0))
    try:
        resolve_vram_threshold_pct(0)
        cases.append(("threshold rejects 0", False))
    except ValueError:
        cases.append(("threshold rejects 0", True))
    with __import__("tempfile").TemporaryDirectory(prefix="pg_wd_") as td:
        p = Path(td) / "pids.json"
        p.write_text('{"root": 123, "pids": [123, 456]}')
        lp = load_pid_file(p)
        cases.append(("load object pid-file", lp["error"] is None and lp["pids"] == [123, 456]))
        p.write_text("")
        cases.append(("empty pid-file is fail-closed", load_pid_file(p)["error"] == "empty"))
        p.write_text("not json and not pids")
        cases.append(("garbage pid-file is fail-closed",
                      load_pid_file(p)["error"] == "bad_json"))
        p.write_text('{"pids": []}')
        cases.append(("empty pids list is fail-closed",
                      load_pid_file(p)["error"] == "bad_pids"))
    cases.append(("is_our_target false without marker",
                  is_our_target(os.getpid(), "no-such-marker-xyz")[0] is False))
    ok = 0
    for label, passed in cases:
        print(f"[{'PASS' if passed else 'FAIL'}] {label}")
        ok += bool(passed)
    print(f"SELFTEST {'PASS' if ok == len(cases) else 'FAIL'} ({ok}/{len(cases)})")
    return 0 if ok == len(cases) else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="GPU VRAM watchdog and process-tree guard")
    ap.add_argument("--pid-file", default=None,
                    help="renderer process pid file; not needed with --check-gpu-memory")
    ap.add_argument("--interval", type=int, default=10, help="poll interval seconds (default 10)")
    ap.add_argument("--on-hit", choices=["report", "graceful"], default="report",
                    help="report = log only; graceful = SIGTERM->grace->SIGKILL own pids")
    ap.add_argument("--max-runtime", type=int, default=1800,
                    help="max watchdog seconds (default 1800; 0 = unlimited)")
    ap.add_argument("--term-grace", type=float, default=8.0,
                    help="seconds between SIGTERM and SIGKILL (default 8)")
    ap.add_argument("--once", action="store_true", help="one round then exit")
    ap.add_argument("--json", dest="json_path", default=None,
                    help="hit report path (default <pid-file dir>/watchdog.json)")
    ap.add_argument("--target-marker", default=None, dest="target_marker",
                    help="cmdline substring identifying our renderer process")
    ap.add_argument("--check-gpu-memory", action="store_true", dest="check_gpu_memory",
                    help="VRAM check only: exit 0 ok / 3 over / 4 unavailable / 1 config error")
    ap.add_argument("--vram-threshold-pct", type=float, default=None, dest="vram_threshold_pct",
                    help="VRAM threshold percent (default env or 90.0)")
    ap.add_argument("--nvidia-smi-timeout", type=float, default=None, dest="nvidia_smi_timeout",
                    help="nvidia-smi subprocess timeout seconds (default env or 5.0)")
    ap.add_argument("--self-test", action="store_true", help="run pure-logic self-test")
    args = ap.parse_args(argv)

    if args.self_test:
        return self_test()

    if args.check_gpu_memory:
        try:
            threshold = resolve_vram_threshold_pct(args.vram_threshold_pct)
            timeout_s = resolve_nvidia_smi_timeout_s(args.nvidia_smi_timeout)
        except ValueError as e:
            print(f"GPU_MEMORY status=config_error error={e!r}", file=sys.stderr)
            return 1
        res = query_gpu_memory(timeout=timeout_s)
        verdict = judge_gpu_memory(res, threshold)
        print(gpu_memory_report_line(res, threshold, verdict), flush=True)
        if verdict == "ok":
            return 0
        if verdict == "over":
            return 3
        return 4

    if not args.pid_file:
        print("gpu_watchdog.py: --pid-file is required unless --check-gpu-memory/--self-test",
              file=sys.stderr)
        return 1
    try:
        threshold = resolve_vram_threshold_pct(args.vram_threshold_pct)
    except ValueError as e:
        print(f"gpu_watchdog.py: config error: {e}", file=sys.stderr)
        return 1
    marker = args.target_marker or os.environ.get(ENV_TARGET_MARKER, "")
    pf = Path(args.pid_file)
    report_path = Path(args.json_path) if args.json_path else pf.parent / "watchdog.json"
    log(f"watchdog start: on_hit={args.on_hit} interval={args.interval}s "
        f"max_runtime={args.max_runtime}s pid_file={pf}")
    start = time.time()
    while True:
        pfobj = load_pid_file(pf)
        if pfobj.get("error"):
            msg = f"!! pid-file error ({pfobj['error']}): {pfobj.get('error_msg')} -> fail-closed"
            log(msg)
            write_report(report_path, {
                "time": datetime.datetime.now().isoformat(timespec="seconds"),
                "on_hit": args.on_hit, "pid_file": str(pf), "error": pfobj["error"],
                "error_msg": pfobj.get("error_msg"), "signaled": [], "refused": [],
                "leftover": [], "result": "fail_closed_pid_file"})
            return 4
        our_pids = pfobj["pids"]
        res = query_gpu_memory(timeout=args.nvidia_smi_timeout)
        verdict = judge_gpu_memory(res, threshold)
        log(gpu_memory_report_line(res, threshold, verdict))
        if verdict == "over":
            log(f"HIT VRAM over threshold: pct={res.get('pct')} > {threshold}")
            rec = {"time": datetime.datetime.now().isoformat(timespec="seconds"),
                   "on_hit": args.on_hit, "pid_file": str(pf), "our_pids": our_pids,
                   "gpu_memory": res, "signaled": [], "refused": [], "leftover": []}
            if args.on_hit == "graceful":
                signaled, refused, leftover = shutdown_ours(our_pids, args.term_grace, marker)
                rec.update(signaled=signaled, refused=refused, leftover=leftover,
                           result=("no_targets" if not our_pids else
                                   ("terminated" if not leftover else "leftover")))
                log(f"graceful shutdown: signaled={len(signaled)} refused={len(refused)} "
                    f"leftover={leftover} (only pid-file PIDs)")
            else:
                rec["result"] = "reported_only"
                log("report mode: recorded only, no signals sent")
            write_report(report_path, rec)
            return 3
        if args.once:
            return 0
        if args.max_runtime and time.time() - start > args.max_runtime:
            log("--max-runtime reached, no hit, exiting cleanly")
            return 0
        time.sleep(max(1, args.interval))


if __name__ == "__main__":
    sys.exit(main())
