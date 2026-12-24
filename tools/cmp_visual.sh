#!/usr/bin/env bash
# cmp_visual.sh — config-driven panel gate runner.
#
# Reads a JSON panel config (default: config/panels.example.json), produces the
# "new" frame for the panel, then calls tools/cmp_visual.py and relays its
# output and exit code. Panel names, reference paths, regions and thresholds
# are all data in the config; this script contains no calibrated numbers.
#
# Usage:
#   bash tools/cmp_visual.sh <panel>              # run the gate for one panel
#   bash tools/cmp_visual.sh --list               # list configured panels
#   bash tools/cmp_visual.sh --print-ref <panel>  # print a panel's ref path
#   bash tools/cmp_visual.sh --selftest           # run cmp_visual.py --selftest
#   bash tools/cmp_visual.sh -h | --help
#
# Environment (all optional):
#   PIXEL_GATE_CONFIG       panel config JSON (default config/panels.example.json)
#   PIXEL_GATE_THRESHOLDS   thresholds JSON override
#   PIXEL_GATE_WORKDIR      where the "new" frames are written (default runs/gate)
#   PIXEL_GATE_RENDER_CMD   shell command that renders a frame; it receives
#                           env PANEL and OUT. When unset, the offline default
#                           is `fixtures/gen_synthetic.py --emit-new <panel>`.
#
# Exit codes: 0 gate pass; 1 gate fail; 2 usage/input error.
set -uo pipefail

SELF="$(readlink -f "${BASH_SOURCE[0]}")"
REPO="$(cd -- "$(dirname -- "$SELF")/.." && pwd)"
CMP="$REPO/tools/cmp_visual.py"
GEN="$REPO/fixtures/gen_synthetic.py"
CONFIG="${PIXEL_GATE_CONFIG:-$REPO/config/panels.example.json}"
THRESHOLDS="${PIXEL_GATE_THRESHOLDS:-}"
WORKDIR="${PIXEL_GATE_WORKDIR:-$REPO/runs/gate}"

usage() { sed -n '2,29p' "$SELF" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

die() { echo "[gate] $*" >&2; exit 2; }

[ -f "$CONFIG" ] || die "panel config not found: $CONFIG"

cfg_panels() {
  python3 -c '
import json,sys
cfg=json.load(open(sys.argv[1]))
for name in cfg.get("panels",{}):
    print(name)
' "$CONFIG"
}

cfg_get() {  # $1 panel, $2 field  -> prints value, rc 1 if absent/null
  python3 -c '
import json,sys
cfg=json.load(open(sys.argv[1]))
val=cfg.get("panels",{}).get(sys.argv[2],{}).get(sys.argv[3])
if val is None:
    sys.exit(1)
if isinstance(val,bool):
    print("1" if val else "0")
elif isinstance(val,(list,dict)):
    print(json.dumps(val))
else:
    print(val)
' "$CONFIG" "$1" "$2"
}

cfg_top() {  # $1 top-level field
  python3 -c '
import json,sys
cfg=json.load(open(sys.argv[1]))
val=cfg.get(sys.argv[2])
if val is None:
    sys.exit(1)
print(json.dumps(val) if isinstance(val,(list,dict)) else val)
' "$CONFIG" "$1"
}

resolve_path() {  # $1 path (absolute or repo-relative)
  case "$1" in
    /*) printf '%s' "$1" ;;
    *) printf '%s/%s' "$REPO" "$1" ;;
  esac
}

render_new() {  # $1 panel, $2 out path
  local panel="$1" out="$2"
  mkdir -p "$(dirname -- "$out")"
  if [ -n "${PIXEL_GATE_RENDER_CMD:-}" ]; then
    PANEL="$panel" OUT="$out" bash -c "$PIXEL_GATE_RENDER_CMD" || return $?
  else
    python3 "$GEN" --emit-new "$panel" --out "$out" >/dev/null || return $?
  fi
  [ -f "$out" ] || { echo "[gate] renderer produced no frame: $out" >&2; return 1; }
}

run_panel() {
  local panel="$1"
  local ref regions full thr new rcf=0
  ref="$(cfg_get "$panel" ref)" || die "panel '$panel' has no 'ref' in $CONFIG"
  ref="$(resolve_path "$ref")"
  [ -f "$ref" ] || die "reference frame not found for panel '$panel': $ref"

  regions="$(cfg_get "$panel" regions 2>/dev/null || true)"
  full="$(cfg_get "$panel" ref_full_frame 2>/dev/null || true)"
  thr="$(cfg_get "$panel" thresholds 2>/dev/null || true)"
  if [ -z "$thr" ]; then
    thr="${THRESHOLDS:-$(cfg_top thresholds 2>/dev/null || true)}"
  fi
  [ -n "$thr" ] && thr="$(resolve_path "$thr")"

  new="$WORKDIR/new_${panel}.png"
  render_new "$panel" "$new" || { echo "[gate] $panel: render failed" >&2; exit 2; }

  local args=("$new" "$ref")
  [ -n "$thr" ] && args+=(--thresholds "$thr")
  if [ -n "$regions" ]; then
    [ "$full" = "1" ] || die "panel '$panel' has regions but ref_full_frame is not true"
    args+=(--regions "$regions" --ref-full-frame)
  fi

  echo "[gate] panel=$panel ref=$ref"
  python3 "$CMP" "${args[@]}"
  rcf=$?
  if [ "$rcf" -eq 0 ]; then
    echo "[gate] $panel: PASS"
  elif [ "$rcf" -eq 1 ]; then
    echo "[gate] $panel: FAIL"
  else
    echo "[gate] $panel: ERROR (exit $rcf)" >&2
  fi
  return "$rcf"
}

MODE=""
TARGET=""
while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage 0 ;;
    --list) MODE=list; shift ;;
    --print-ref) MODE=print_ref; TARGET="${2:-}"; shift 2 ;;
    --selftest) MODE=selftest; shift ;;
    --) shift; while [ $# -gt 0 ]; do TARGET="${TARGET:-$1}"; shift; done ;;
    -*) die "unknown option: $1" ;;
    *) TARGET="$1"; MODE="${MODE:-run}"; shift ;;
  esac
done

case "$MODE" in
  list) cfg_panels; exit 0 ;;
  print_ref)
    [ -n "$TARGET" ] || die "--print-ref needs a panel name"
    ref="$(cfg_get "$TARGET" ref)" || die "panel '$TARGET' has no ref"
    resolve_path "$ref"; echo
    exit 0 ;;
  selftest) exec python3 "$CMP" --selftest ;;
  run)
    [ -n "$TARGET" ] || { usage 2; }
    run_panel "$TARGET"; exit $? ;;
  "") usage 0 ;;
  *) usage 2 ;;
esac
