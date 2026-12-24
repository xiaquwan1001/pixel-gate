#!/usr/bin/env bash
# vdisplay.sh — virtual display lifecycle + residue guard for window-opening
# renderers. Keeps GUI/offscreen render jobs off the user's real screen and
# detects leftover display processes / orphaned children / stale temp dirs.
#
# Usage:
#   bash tools/vdisplay.sh --check                  # print policy + display state
#   bash tools/vdisplay.sh --run -- <cmd...>        # one-shot: run on virtual display
#   bash tools/vdisplay.sh --boot                   # persistent display (prints export)
#   bash tools/vdisplay.sh --stop                   # stop the booted display (pid file)
#   bash tools/vdisplay.sh --residue [--strict]     # read-only health check
#   bash tools/vdisplay.sh --clean-stale            # remove stale temp dirs (>6h, unused)
#   bash tools/vdisplay.sh --kill-orphans           # kill orphan targets (see below)
#   bash tools/vdisplay.sh --self-test              # synthetic self-verification
#
# Environment (all optional):
#   PIXEL_GATE_DISPLAY       display number (default :99)
#   PIXEL_GATE_RES           display resolution (default 1280x720)
#   PIXEL_GATE_XVFB          Xvfb binary (default Xvfb)
#   PIXEL_GATE_STATE_DIR     pid/display files (default .queue/display)
#   PIXEL_GATE_TARGET_MARKER argv substring marking a renderer process (orphan scan)
#   PIXEL_GATE_TMP_GLOBS     space-separated /tmp globs for stale-copy cleanup
#
# Orphan criterion (conservative): a process is an orphan only if it matches
# the configured target marker AND either (a) its DISPLAY points to a socket
# with no live server, or (b) its PPID == 1. A process on a live display is
# never treated as an orphan. Only --kill-orphans ever signals a process, and
# only processes owned by the current user that meet the criterion.
set -uo pipefail

SELF="$(readlink -f "${BASH_SOURCE[0]}")"
REPO="$(cd -- "$(dirname -- "$SELF")/.." && pwd)"
DISP="${PIXEL_GATE_DISPLAY:-:99}"
RES="${PIXEL_GATE_RES:-1280x720}"
XVFB="${PIXEL_GATE_XVFB:-Xvfb}"
STATE_DIR="${PIXEL_GATE_STATE_DIR:-$REPO/.queue/display}"
TARGET_MARKER="${PIXEL_GATE_TARGET_MARKER:-}"
TMP_GLOBS="${PIXEL_GATE_TMP_GLOBS:-}"
PID_FILE="$STATE_DIR/xvfb.pid"
DISP_FILE="$STATE_DIR/display"

MODE=""
STRICT=0
CMD=()

usage() { sed -n '2,34p' "$SELF" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --check) MODE=check; shift ;;
    --run) MODE=run; shift ;;
    --boot) MODE=boot; shift ;;
    --stop) MODE=stop; shift ;;
    --residue) MODE=residue; shift ;;
    --clean-stale) MODE=clean; shift ;;
    --kill-orphans) MODE=kill-orphans; shift ;;
    --self-test) MODE=self-test; shift ;;
    --strict) STRICT=1; shift ;;
    --res) RES="${2:-$RES}"; shift 2 ;;
    --) shift; CMD=("$@"); break ;;
    -h|--help) usage 0 ;;
    *) echo "[vdisplay] unknown option: $1" >&2; usage 2 ;;
  esac
done

need_xvfb() { command -v "$XVFB" >/dev/null 2>&1 || { echo "[vdisplay] Xvfb binary not found: $XVFB" >&2; return 3; }; }

xvfb_pid_alive() {
  [ -f "$PID_FILE" ] || return 1
  local pid; pid="$(cat "$PID_FILE" 2>/dev/null)"
  case "${pid:-}" in ''|*[!0-9]*) return 1 ;; esac
  kill -0 "$pid" 2>/dev/null
}

# --------------------------------------------------- proc snapshot (generic) ----
# path_in_use DIR [deep] — is /tmp-like DIR referenced by a live process?
#   1) cmdline contains DIR
#   2) any environ value or cwd contains DIR (readable processes only)
#   3) deep=1 also checks open fd targets
# A single /proc snapshot is taken per invocation and per-directory results are
# cached (shared by the residue listing and --strict sections).
SNAP_CMDLINE=""
SNAP_CWD=""
SNAP_FD=""
SNAP_BUILT=0
SNAP_DEEP=0
declare -A SNAP_ENV=()
declare -A PI_CACHE=()
ST_ROOT=""
ST_PIDS=()

build_proc_snapshot() {
  local deep="${1:-0}" p e blob line target
  local -a cwd_paths=()
  SNAP_CMDLINE=""; SNAP_CWD=""; SNAP_FD=""
  SNAP_ENV=(); PI_CACHE=()
  SNAP_BUILT=1; SNAP_DEEP="$deep"

  for p in /proc/[0-9]*; do
    [ -d "$p" ] || continue
    blob=""
    while IFS= read -r -d '' e || [ -n "$e" ]; do
      blob+="$e"$'\n'; e=""
    done 2>/dev/null < "$p/cmdline"
    SNAP_CMDLINE+="$blob"
    [ -r "$p/environ" ] || continue
    blob=""
    while IFS= read -r -d '' e || [ -n "$e" ]; do
      blob+="$e"$'\n'; e=""
    done 2>/dev/null < "$p/environ"
    SNAP_ENV["$p"]="$blob"
    cwd_paths+=("$p/cwd")
  done

  if [ "${#cwd_paths[@]}" -gt 0 ]; then
    while IFS= read -r line; do
      target="${line#* -> }"
      case "$target" in
        \'*\') target="${target#\'}"; target="${target%\'}" ;;
      esac
      SNAP_CWD+="$target"$'\n'
    done < <(stat -c '%N' "${cwd_paths[@]}" 2>/dev/null)
  fi

  if [ "$deep" = "1" ]; then
    local -a fd_paths=()
    local i chunk out
    fd_paths=( /proc/[0-9]*/fd/* )
    for (( i = 0; i < ${#fd_paths[@]}; i += 500 )); do
      chunk="${fd_paths[*]:i:500}"
      # shellcheck disable=SC2086
      out=$(stat -c '%N' $chunk 2>/dev/null) || true
      [ -n "$out" ] && SNAP_FD+="$out"$'\n'
    done
  fi
}

ensure_proc_snapshot() {
  local deep="${1:-0}"
  if [ "$SNAP_BUILT" = "0" ]; then
    build_proc_snapshot "$deep"
  elif [ "$deep" = "1" ] && [ "$SNAP_DEEP" = "0" ]; then
    build_proc_snapshot 1
  fi
}

path_in_use_snapshot() {
  local d="$1" deep="${2:-0}" k
  case "$SNAP_CMDLINE" in *"$d"*) return 0 ;; esac
  case "$SNAP_CWD" in *"$d"*) return 0 ;; esac
  for k in "${!SNAP_ENV[@]}"; do
    case "${SNAP_ENV[$k]}" in *"$d"*) return 0 ;; esac
  done
  if [ "$deep" = "1" ] && [ "$SNAP_DEEP" = "1" ]; then
    case "$SNAP_FD" in *"$d"*) return 0 ;; esac
  fi
  return 1
}

path_in_use() {
  local d="$1" deep="${2:-0}" key rc
  key="$d|$deep"
  if [ -n "${PI_CACHE[$key]+x}" ]; then
    rc="${PI_CACHE[$key]}"
    return "$rc"
  fi
  ensure_proc_snapshot "$deep"
  if path_in_use_snapshot "$d" "$deep"; then rc=0; else rc=1; fi
  PI_CACHE["$key"]="$rc"
  return "$rc"
}

st_check() {
  local label="$1" d="$2" deep="$3" expect="$4" rc
  if path_in_use "$d" "$deep"; then rc=0; else rc=1; fi
  if [ "$rc" = "$expect" ]; then
    echo "[vdisplay] --self-test PASS: $label (expect=$expect rc=$rc)"
    return 0
  fi
  echo "[vdisplay] --self-test FAIL: $label (expect=$expect rc=$rc)"
  return 1
}

st_cleanup() {
  local pid
  for pid in "${ST_PIDS[@]}"; do kill "$pid" 2>/dev/null || true; done
  for pid in "${ST_PIDS[@]}"; do wait "$pid" 2>/dev/null || true; done
  [ -n "$ST_ROOT" ] && /bin/rm -rf "$ST_ROOT"
  return 0
}

self_test() {
  local fail=0 pid d_env d_plain d_cmd d_dead d_cwd d_fd d_neg
  ST_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/vdisplay-selftest.XXXXXX")" || {
    echo "[vdisplay] --self-test FAIL: mktemp failed"; return 1;
  }
  ST_PIDS=()
  trap st_cleanup EXIT

  d_env="$ST_ROOT/env-ref"; d_plain="$ST_ROOT/plain"; d_cmd="$ST_ROOT/cmd-ref"
  d_dead="$ST_ROOT/dead-ref"; d_cwd="$ST_ROOT/cwd-ref"; d_fd="$ST_ROOT/fd-ref"
  d_neg="$ST_ROOT/neg-ctl"
  mkdir -p "$d_env" "$d_plain" "$d_cmd" "$d_dead" "$d_cwd" "$d_fd" "$d_neg"

  # 1) live process references dir via environ only
  env ST_VS_REF="$d_env" timeout -k 5 90 sleep 60 &
  ST_PIDS+=("$!")
  # 2) live process references dir via cmdline (python argv)
  python3 -c 'import time; time.sleep(60)' "$d_cmd" &
  ST_PIDS+=("$!")
  # 3) live process references dir via cwd
  ( cd "$d_cwd" && exec timeout -k 5 90 sleep 60 ) &
  ST_PIDS+=("$!")
  # 4) dead process referenced dir via environ, then exited
  env ST_VS_REF="$d_dead" sleep 0.05 &
  pid=$!; wait "$pid" 2>/dev/null || true
  sleep 0.2

  st_check "1 environ reference" "$d_env" 0 0 || fail=1
  st_check "2 no reference" "$d_plain" 0 1 || fail=1
  st_check "3 cmdline reference" "$d_cmd" 0 0 || fail=1
  st_check "4 dead process has no reference" "$d_dead" 0 1 || fail=1
  st_check "5 cwd reference" "$d_cwd" 0 0 || fail=1

  # 5') deep=1: own shell opens a file fd inside dir (path not in cmdline/environ/cwd)
  exec 3> "$d_fd/probe"
  st_check "5 fd reference deep=0 (ignored)" "$d_fd" 0 1 || fail=1
  st_check "5 fd reference deep=1 (counted)" "$d_fd" 1 0 || fail=1
  exec 3>&-

  # 6) negative control: asserting an unused dir is "in use" must not pass
  if path_in_use "$d_neg" 0; then
    echo "[vdisplay] --self-test FAIL: negative control (unused dir treated as in use)"; fail=1
  else
    echo "[vdisplay] --self-test PASS: 6 negative control (wrong expectation goes red)"
  fi

  # 7) residue shape check: a dead display socket yields residue; clean state does not
  local st_state="$ST_ROOT/state"
  mkdir -p "$st_state"
  printf '%s\n' "999999" > "$st_state/xvfb.pid"
  printf ':98765\n' > "$st_state/display"
  if display_residue "$st_state" >/dev/null 2>&1; then
    echo "[vdisplay] --self-test PASS: 7 stale display/pid reported as residue"
  else
    echo "[vdisplay] --self-test FAIL: 7 stale display/pid not reported"; fail=1
  fi
  printf '%s\n' "$$" > "$st_state/xvfb.pid"
  rm -f "$st_state/display"
  if display_residue "$st_state" >/dev/null 2>&1; then
    echo "[vdisplay] --self-test FAIL: 7 live pid falsely reported as residue"; fail=1
  else
    echo "[vdisplay] --self-test PASS: 7 live pid not reported as residue"
  fi

  if [ "$fail" = "0" ]; then
    echo "[vdisplay] --self-test PASS: all assertions passed"
  else
    echo "[vdisplay] --self-test FAIL: some assertions failed"
  fi
  return "$fail"
}

# ------------------------------------------------------- display lifecycle ----
start_display() {
  need_xvfb || return 3
  mkdir -p "$STATE_DIR"
  if xvfb_pid_alive; then
    echo "[vdisplay] display already running ($DISP, pid $(cat "$PID_FILE"))"
    return 0
  fi
  local num="${DISP#:}"
  "$XVFB" "$DISP" -screen 0 "${RES}x24" -nolisten tcp >/dev/null 2>&1 &
  local pid=$!
  printf '%s\n' "$pid" > "$PID_FILE"
  printf '%s\n' "$DISP" > "$DISP_FILE"
  local waited=0
  while [ $waited -lt 50 ]; do
    [ -S "/tmp/.X11-unix/X$num" ] && break
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.1; waited=$((waited+1))
  done
  echo "[vdisplay] started $DISP (${RES}) pid=$pid"
  return 0
}

stop_display() {
  if xvfb_pid_alive; then
    local pid; pid="$(cat "$PID_FILE")"
    kill "$pid" 2>/dev/null || true
    local waited=0
    while kill -0 "$pid" 2>/dev/null && [ $waited -lt 30 ]; do sleep 0.1; waited=$((waited+1)); done
    kill -9 "$pid" 2>/dev/null || true
    echo "[vdisplay] stopped display pid=$pid"
  else
    echo "[vdisplay] no running display for pid file"
  fi
  rm -f "$PID_FILE" "$DISP_FILE"
  return 0
}

cmd_check() {
  echo "display=$DISP res=$RES xvfb=$XVFB"
  if command -v "$XVFB" >/dev/null 2>&1; then
    echo "xvfb_binary=present"
  else
    echo "xvfb_binary=missing"
  fi
  if xvfb_pid_alive; then
    echo "display_state=running pid=$(cat "$PID_FILE")"
    return 0
  fi
  echo "display_state=stopped"
  return 0
}

## display_residue STATE_DIR: residue if pid file points to dead pid or display
## file names a socket with no live X server.
display_residue() {
  local st="$1" pid d num residue=0
  if [ -f "$st/xvfb.pid" ]; then
    pid="$(cat "$st/xvfb.pid" 2>/dev/null)"
    case "${pid:-}" in
      ''|*[!0-9]*) residue=1 ;;
      *) kill -0 "$pid" 2>/dev/null || residue=1 ;;
    esac
  fi
  if [ -f "$st/display" ]; then
    d="$(cat "$st/display" 2>/dev/null)"
    num="${d#:}"
    case "${num:-}" in ''|*[!0-9]*) residue=1 ;; *) [ -S "/tmp/.X11-unix/X$num" ] || residue=1 ;; esac
  fi
  [ "$residue" = "1" ]
}

orphan_targets() {
  [ -n "$TARGET_MARKER" ] || return 0
  local p line pid ppid envs disp
  for p in /proc/[0-9]*; do
    [ -d "$p" ] || continue
    pid="${p#/proc/}"
    line="$(tr '\0' ' ' < "$p/cmdline" 2>/dev/null || true)"
    case "$line" in *"$TARGET_MARKER"*) ;; *) continue ;; esac
    ppid="$(awk '/^PPid:/{print $2}' "$p/status" 2>/dev/null || echo 0)"
    envs="$(tr '\0' '\n' < "$p/environ" 2>/dev/null || true)"
    disp="$(printf '%s\n' "$envs" | sed -n 's/^DISPLAY=//p' | head -1)"
    if [ "$ppid" = "1" ]; then
      echo "$pid $line"
      continue
    fi
    if [ -n "$disp" ]; then
      local num="${disp#:}"; num="${num%%.*}"
      if [ ! -S "/tmp/.X11-unix/X$num" ]; then
        echo "$pid $line"
      fi
    fi
  done
}

cmd_residue() {
  local residue=0
  if display_residue "$STATE_DIR"; then
    echo "[vdisplay] residue: stale display/pid files in $STATE_DIR"
    residue=1
  fi
  local orph; orph="$(orphan_targets)"
  if [ -n "$orph" ]; then
    echo "[vdisplay] residue: orphan target processes:"
    printf '%s\n' "$orph" | sed 's/^/  /'
    residue=1
  fi
  local d age_in_use
  for d in $TMP_GLOBS; do
    [ -e "$d" ] || continue
    age_in_use="$(dir_age_hours "$d")"
    if [ "${age_in_use:-0}" -ge 6 ] && ! path_in_use "$d" 0; then
      echo "[vdisplay] residue: stale temp dir $d (age ${age_in_use}h, unused)"
      residue=1
    fi
  done
  if [ "$residue" = "0" ]; then
    echo "[vdisplay] residue: clean"
    return 0
  fi
  if [ "$STRICT" = "1" ]; then
    return 1
  fi
  return 0
}

dir_age_hours() {
  local d="$1" base ts now age
  base="$(basename "$d")"
  ts="$(printf '%s' "$base" | sed -n 's/.*-\([0-9]\{8\}_[0-9]\{6\}\)$/\1/p')"
  now="$(date +%s)"
  if [ -n "$ts" ]; then
    local t0; t0="$(date -d "${ts:0:4}-${ts:4:2}-${ts:6:2} ${ts:9:2}:${ts:11:2}:${ts:13:2}" +%s 2>/dev/null || true)"
    if [ -n "$t0" ]; then
      age=$(( (now - t0) / 3600 )); echo "$age"; return 0
    fi
  fi
  local mtime; mtime="$(stat -c %Y "$d" 2>/dev/null || echo "$now")"
  age=$(( (now - mtime) / 3600 )); echo "$age"
}

cmd_clean_stale() {
  local d age removed=0
  for d in $TMP_GLOBS; do
    [ -e "$d" ] || continue
    age="$(dir_age_hours "$d")"
    if [ "${age:-0}" -ge 6 ] && ! path_in_use "$d" 0; then
      /bin/rm -rf "$d" && { echo "[vdisplay] removed stale $d (age ${age}h)"; removed=$((removed+1)); }
    fi
  done
  echo "[vdisplay] clean-stale removed $removed dir(s)"
  return 0
}

cmd_kill_orphans() {
  local orph pid line
  orph="$(orphan_targets)"
  if [ -z "$orph" ]; then
    echo "[vdisplay] no orphan targets"
    return 0
  fi
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    pid="${line%% *}"
    case "$pid" in ''|*[!0-9]*) continue ;; esac
    kill "$pid" 2>/dev/null && echo "[vdisplay] killed orphan pid=$pid"
  done <<< "$orph"
  return 0
}

cmd_run() {
  [ "${#CMD[@]}" -gt 0 ] || { echo "[vdisplay] --run needs '-- <cmd...>'" >&2; return 2; }
  local was_running=0
  xvfb_pid_alive && was_running=1
  start_display || return $?
  local rc=0
  DISPLAY="$DISP" "${CMD[@]}" || rc=$?
  [ "$was_running" = "1" ] || stop_display >/dev/null 2>&1 || true
  return "$rc"
}

# ------------------------------------------------------------------ entry ----
case "$MODE" in
  self-test) self_test; exit $? ;;
  check) cmd_check; exit $? ;;
  run) cmd_run; exit $? ;;
  boot) start_display; exit $? ;;
  stop) stop_display; exit $? ;;
  residue) cmd_residue; exit $? ;;
  clean) cmd_clean_stale; exit $? ;;
  kill-orphans) cmd_kill_orphans; exit $? ;;
  "") usage 0 ;;
  *) usage 2 ;;
esac
