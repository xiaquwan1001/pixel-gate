#!/usr/bin/env bash
# cargo_q.sh — serialized job queue (FIFO + lock + optional build-slot).
#
# Serializes heavy commands (builds, renders, comparisons) so only one runs at a
# time, with a waiting ledger. It adds mutex + FIFO queuing only: it never
# decides whether a job should run and never changes thresholds/references.
#
# Usage:
#   bash tools/cargo_q.sh <cargo args...>        # queue then run `cargo <args...>`
#   bash tools/cargo_q.sh lock-run -- <cmd...>   # hold the same lock for one raw command
#   bash tools/cargo_q.sh status [--json]        # who holds the lock / queue length
#   bash tools/cargo_q.sh wait [--timeout S]     # block until the lock is free
#   bash tools/cargo_q.sh --self-test            # mutex/FIFO/timeout/reentrancy self-check
#   bash tools/cargo_q.sh -h | --help
#
# Environment (all optional):
#   PIXEL_GATE_Q_TIMEOUT    max seconds to wait in queue (default 3600); timeout => exit 75
#   PIXEL_GATE_Q_NO_SLOT=1  skip the build-slot budget check
#   PIXEL_GATE_Q_SLOT_JOBS  requested slot jobs (default = `build-slot free`)
#   PIXEL_GATE_Q_SLOT_WAIT  seconds to wait for a slot (default 0 = no wait)
#   PIXEL_GATE_Q_OWNER      owner label in the ledger (default $USER)
#   PIXEL_GATE_Q_STATE      state dir (default <repo>/.queue/cargoq)
#   PIXEL_GATE_Q_HELD=1     internal: already inside the lock (pass through)
#
# Exit codes: the command's own exit code; 75 = queue timeout (command not run);
# 2 = usage error.
#
# Lock-order invariant: the job lock is always the innermost lock. `lock-run`
# refuses scripts that would take an outer gate lock (see cmd_lock_run) because
# that inverts the order and can deadlock.
set -uo pipefail

SELF="$(readlink -f "${BASH_SOURCE[0]}")"
REPO="$(cd -- "$(dirname -- "$SELF")/.." && pwd)"
CARGO="${CARGO:-$HOME/.cargo/bin/cargo}"
STATE="${PIXEL_GATE_Q_STATE:-$REPO/.queue/cargoq}"
LOCK="$STATE/lock"
QUEUE="$STATE/queue"
HOLDER="$STATE/holder"
SEQFILE="$STATE/seq"
LOG="$STATE/log.tsv"
TIMEOUT="${PIXEL_GATE_Q_TIMEOUT:-3600}"
case "$TIMEOUT" in ''|*[!0-9]*) echo "cargo_q: PIXEL_GATE_Q_TIMEOUT must be integer seconds (got '$TIMEOUT')" >&2; exit 2 ;; esac
OWNER="${PIXEL_GATE_Q_OWNER:-${USER:-anon}}"
SLOT_OWNER="pixel-gate:cargoq"
SLOT_TAKEN=0
WAITED=0
POLL=0.2

mkdir -p "$QUEUE" 2>/dev/null || { echo "cargo_q: cannot create state dir $STATE" >&2; exit 2; }
touch "$LOG" 2>/dev/null

now() { date +%s; }
now_ns() { date +%s%N; }
human_age() { local s=$1; if [ "$s" -lt 60 ]; then echo "${s}s"; elif [ "$s" -lt 3600 ]; then echo "$((s/60))m$((s%60))s"; else echo "$((s/3600))h$(( (s%3600)/60 ))m"; fi; }

log_line() { # <start> <end> <wait_s> <rc> <cmd>
  printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$(date -Iseconds)" "$1" "$2" "$3" "$4" "$5" >> "$LOG" 2>/dev/null
  if [ "$(stat -c%s "$LOG" 2>/dev/null || echo 0)" -gt 1048576 ]; then
    mv -f "$LOG" "$LOG.1" 2>/dev/null || true
  fi
}

# ---- queue: ticket uses a monotonic seq assigned under the lock; one file per ticket ----
next_seq() {
  local fd n
  exec {fd}>>"$SEQFILE" || return 1
  flock -x "$fd"
  n="$(cat "$SEQFILE" 2>/dev/null)"; n="${n//[^0-9]/}"; n="${n:-0}"; n=$((n+1))
  printf '%s' "$n" > "$SEQFILE"
  flock -u "$fd"; exec {fd}>&-
  printf '%s' "$n"
}

reap_stale() {
  local f base pid
  for f in "$QUEUE"/*; do
    [ -e "$f" ] || continue
    base="$(basename "$f")"; pid="${base##*.}"
    case "$pid" in ''|*[!0-9]*) rm -f "$f"; continue ;; esac
    kill -0 "$pid" 2>/dev/null || rm -f "$f"
  done
  if [ -e "$HOLDER" ]; then
    local hp; hp="$(cut -f1 "$HOLDER" 2>/dev/null)"
    case "${hp:-0}" in ''|*[!0-9]*) : ;; *) kill -0 "$hp" 2>/dev/null || rm -f "$HOLDER" ;; esac
  fi
}

queue_len() { local n=0 f; for f in "$QUEUE"/*; do [ -e "$f" ] && n=$((n+1)); done; printf '%s' "$n"; }
queue_head_seq() { # smallest seq (empty string if queue empty)
  local f base best=""
  for f in "$QUEUE"/*; do
    [ -e "$f" ] || continue
    base="$(basename "$f")"; base="${base%%.*}"
    if [ -z "$best" ] || [ "$base" -lt "$best" ]; then best="$base"; fi
  done
  printf '%s' "$best"
}

# ---- build-slot: optional cross-repo CPU budget; falls back to 8 threads ----
try_slot() {
  [ "${PIXEL_GATE_Q_NO_SLOT:-0}" = "1" ] && return 0
  command -v build-slot >/dev/null 2>&1 || return 0
  local want out
  want="${PIXEL_GATE_Q_SLOT_JOBS:-$(build-slot free 2>/dev/null || echo 0)}"
  case "$want" in ''|*[!0-9]*) want=0 ;; esac
  if [ "$want" -ge 1 ] && out="$(build-slot take "$SLOT_OWNER" --jobs "$want" --ttl "$(( TIMEOUT + 600 ))" \
        --pid $$ --wait "${PIXEL_GATE_Q_SLOT_WAIT:-0}" --quiet 2>/dev/null)"; then
    case "$out" in ''|*[!0-9]*) out="$want" ;; esac
    SLOT_TAKEN=1
    [ -n "${CARGO_BUILD_JOBS:-}" ] || export CARGO_BUILD_JOBS="$out"
    [ -n "${MAKEFLAGS:-}" ] || export MAKEFLAGS="-j$out"
    export SLOT_JOBS="$out" SLOT_ID="$SLOT_OWNER"
    printf '[cargo_q] build-slot: -j%s (free %s)\n' "$out" "$(build-slot free 2>/dev/null || echo '?')" >&2
  else
    SLOT_TAKEN=0
    [ -n "${CARGO_BUILD_JOBS:-}" ] || export CARGO_BUILD_JOBS="${PIXEL_GATE_Q_FALLBACK_JOBS:-8}"
    printf '[cargo_q] WARN budget full (build-slot free=%s): compiling with -j%s; set PIXEL_GATE_Q_SLOT_WAIT=<sec> to wait for a slot\n' \
      "$(build-slot free 2>/dev/null || echo '?')" "$CARGO_BUILD_JOBS" >&2
  fi
}

release_slot() {
  [ "$SLOT_TAKEN" = "1" ] || return 0
  build-slot drop --owner "$SLOT_OWNER" --force >/dev/null 2>&1 || true
  SLOT_TAKEN=0
}

# ---- acquire lock (FIFO: only the head tries to lock, others never jump ahead) ----
acquire() { # $1 = command description; sets LOCK_WAIT
  local desc="$1" seq myfile deadline start head n t0
  seq="$(next_seq)" || { echo "cargo_q: cannot allocate ticket" >&2; exit 2; }
  myfile="$QUEUE/$(printf '%010d' "$seq").$$"
  printf '%s\t%s\t%s\t%s\n' "$OWNER" "$$" "$(now)" "$desc" > "$myfile"
  exec 9>>"$LOCK" || { echo "cargo_q: cannot open lock $LOCK" >&2; exit 2; }
  start="$(now)"; deadline=$(( start + TIMEOUT )); t0="$start"
  while :; do
    reap_stale
    head="$(queue_head_seq)"
    if [ -n "$head" ] && [ "$(( 10#$head ))" -eq "$seq" ] && flock -n 9; then break; fi
    if [ "$(now)" -ge "$deadline" ]; then
      rm -f "$myfile"
      n="$(queue_len)"
      printf '[cargo_q] queue timeout (%ss): %s still queued, command not run. Raise PIXEL_GATE_Q_TIMEOUT or check status.\n' \
        "$TIMEOUT" "$n" >&2
      exit 75
    fi
    if [ $(( $(now) - t0 )) -ge 15 ]; then
      n="$(queue_len)"
      printf '[cargo_q] waiting for lock... %s, %s ahead\n' "$(human_age $(( $(now) - start )))" "$(( n - 1 ))" >&2
      t0="$(now)"
    fi
    sleep "$POLL"
  done
  WAITED=$(( $(now) - start ))
  rm -f "$myfile"
  printf '%s\t%s\t%s\t%s\t%s\n' "$$" "$seq" "$(now)" "$OWNER" "$desc" > "$HOLDER"
  if [ "$WAITED" -ge 1 ]; then
    printf '[cargo_q] lock acquired (waited %s, %s queued)\n' "$(human_age "$WAITED")" "$(queue_len)" >&2
  else
    printf '[cargo_q] lock free, starting immediately (%s queued)\n' "$(queue_len)" >&2
  fi
}

release() {
  rm -f "$HOLDER" 2>/dev/null || true
  release_slot
}

# ---- subcommands ----
cmd_status() {
  local json=0
  [ "${1:-}" = "--json" ] && json=1
  reap_stale
  local hp="" hseq="" hstart="" howner="" hcmd="" hage=""
  if [ -e "$HOLDER" ]; then
    IFS=$'\t' read -r hp hseq hstart howner hcmd < "$HOLDER"
    hage=$(( $(now) - ${hstart:-0} ))
  fi
  local n; n="$(queue_len)"
  if [ "$json" -eq 1 ]; then
    printf '{"ts":"%s","holder":' "$(date -Iseconds)"
    if [ -n "$hp" ] && [ "$hp" != "0" ] && kill -0 "$hp" 2>/dev/null; then
      printf '{"pid":"%s","seq":"%s","ageSec":%s,"owner":"%s","cmd":"%s"}' \
        "$hp" "$hseq" "${hage:-0}" "${howner//\"/}" "${hcmd//\"/}"
    else
      printf 'null'
    fi
    printf ',"queueLen":%s' "$n"
    printf ',"slotFree":"%s","waiters":[' "$(build-slot free 2>/dev/null || echo '')"
    local f sep=""
    for f in "$QUEUE"/*; do
      [ -e "$f" ] || continue
      local b o p s c
      b="$(basename "$f")"; IFS=$'\t' read -r o p s c < "$f"
      printf '%s{"seq":"%s","pid":"%s","owner":"%s","waitedSec":%s,"cmd":"%s"}' "$sep" "${b%%.*}" "$p" "${o//\"/}" "$(( $(now) - ${s:-0} ))" "${c//\"/}"
      sep=","
    done
    printf ']}\n'
    return 0
  fi
  if [ "$n" -gt 0 ] || [ -n "$hp" ]; then
    echo "== job lock ($STATE) =="
  fi
  if [ -n "$hp" ] && [ "$hp" != "0" ] && kill -0 "$hp" 2>/dev/null; then
    printf 'holder: pid=%s running %s owner=%s\n      cmd: %s\n' "$hp" "$(human_age "${hage:-0}")" "$howner" "$hcmd"
  else
    echo "holder: free"
  fi
  if [ "$n" -gt 0 ]; then
    echo "queue: $n"
    local f i=0 b o p s c
    for f in "$QUEUE"/*; do
      [ -e "$f" ] || continue
      i=$((i+1)); b="$(basename "$f")"; IFS=$'\t' read -r o p s c < "$f"
      printf '  %d) seq=%s pid=%s waited %s owner=%s  %s\n' "$i" "${b%%.*}" "$p" "$(human_age $(( $(now) - ${s:-0} )))" "$o" "$c"
    done
  else
    echo "queue: empty"
  fi
  if command -v build-slot >/dev/null 2>&1; then
    build-slot brief 2>/dev/null | sed 's/^/budget: /'
  fi
  return 0
}

cmd_wait() {
  local t="$TIMEOUT"
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --timeout) t="${2:-$TIMEOUT}"; shift 2 || shift ;;
      *) echo "wait: unknown option $1" >&2; exit 2 ;;
    esac
  done
  local deadline=$(( $(now) + t )) start; start="$(now)"
  exec 9>>"$LOCK" || exit 2
  while :; do
    if flock -n 9; then flock -u 9; printf '[cargo_q] lock free (waited %s)\n' "$(human_age $(( $(now) - start )))"; return 0; fi
    [ "$(now)" -ge "$deadline" ] && { echo "[cargo_q] wait timeout (${t}s): a job still holds the lock (see status)" >&2; return 75; }
    printf '[cargo_q] still running: %s\n' "$(cut -f5- "$HOLDER" 2>/dev/null || echo '?')" >&2
    sleep 5
  done
}

run_locked() { # $1=description $2...=argv
  local desc="$1"; shift
  [ "$#" -gt 0 ] || { echo "cargo_q: need a command" >&2; exit 2; }
  acquire "$desc"
  trap 'release' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  export PIXEL_GATE_Q_HELD=1
  try_slot
  local t0 rc t1
  t0="$(now)"
  "$@" 9>&-
  rc=$?
  t1="$(now)"
  log_line "$t0" "$t1" "$WAITED" "$rc" "$desc"
  if [ "$rc" -ne 0 ]; then
    printf '[cargo_q] exit %s (wall %ss): %s\n' "$rc" "$(( t1 - t0 ))" "$desc" >&2
  fi
  return "$rc"
}

cmd_lock_run() {
  local argv=()
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --) shift; argv=("$@"); break ;;
      *) echo "lock-run: need '--' followed by a command" >&2; exit 2 ;;
    esac
  done
  [ "${#argv[@]}" -gt 0 ] || { echo "lock-run: need '--' followed by a command" >&2; exit 2; }
  if [ "${PIXEL_GATE_Q_HELD:-0}" = "1" ]; then exec "${argv[@]}"; fi
  local joined=" ${argv[*]} "
  case "$joined" in
    *"cmp_visual"*|*"gate_drift_audit"*|*"gate_selftest"*)
      cat >&2 <<'EOF'
cargo_q lock-run: refusing to run a gate script that takes its own outer lock
(lock-order invariant: the job lock must be innermost).
  Run the gate script directly instead; its heavy steps queue through this tool.
EOF
      exit 2 ;;
  esac
  run_locked "$*" "${argv[@]}"
}

cmd_cargo() {
  [ "$#" -gt 0 ] || { echo "cargo_q: need cargo args (e.g. build / test --tests)" >&2; exit 2; }
  [ -x "$CARGO" ] || { echo "cargo_q: cargo not executable (CARGO=$CARGO); export PATH=\$HOME/.cargo/bin:\$PATH" >&2; exit 127; }
  run_locked "cargo $*" "$CARGO" "$@"
}

usage() { sed -n '2,/^set -uo/p' "$SELF" | sed '$d' | sed 's/^# \{0,1\}//'; }

# ================= --self-test: judging-power self-check (positive + negative) =================
ST_TMP=""
selftest() {
  local T; T="$(mktemp -d "${TMPDIR:-/tmp}/cargoq-selftest.XXXXXX")"
  ST_TMP="$T"
  trap 'rm -rf "$ST_TMP"' EXIT
  local pass=0 fail=0
  rq() { env "PIXEL_GATE_Q_STATE=$T/state" "PIXEL_GATE_Q_NO_SLOT=1" \
           "PIXEL_GATE_Q_TIMEOUT=${ST_TIMEOUT:-60}" bash "$SELF" "$@"; }
  ok()   { pass=$((pass+1)); printf 'PASS  %-46s %s\n' "$1" "${2:-}"; }
  bad()  { fail=$((fail+1)); printf 'FAIL  %-46s %s\n' "$1" "${2:-}"; }
  chk()  { if eval "$2"; then ok "$1" "${3:-}"; else bad "$1" "${3:-}"; fi; }

  ijob() { printf 'S %s %s\n' "$2" "$(now_ns)" >> "$1"; sleep "$3"; printf 'E %s %s\n' "$2" "$(now_ns)" >> "$1"; }

  echo "== cargo_q self-test (state=$T/state) =="

  # T1 mutex: two concurrent jobs must not overlap
  local f="$T/t1.tsv"
  rq lock-run -- bash -c "printf 'S A %s\n' \$(date +%s%N) >> '$f'; sleep 1; printf 'E A %s\n' \$(date +%s%N) >> '$f'" >/dev/null 2>&1 &
  rq lock-run -- bash -c "printf 'S B %s\n' \$(date +%s%N) >> '$f'; sleep 1; printf 'E B %s\n' \$(date +%s%N) >> '$f'" >/dev/null 2>&1 &
  wait
  local sa ea sb eb
  sa=$(awk '$1=="S"&&$2=="A"{print $3}' "$f"); ea=$(awk '$1=="E"&&$2=="A"{print $3}' "$f")
  sb=$(awk '$1=="S"&&$2=="B"{print $3}' "$f"); eb=$(awk '$1=="E"&&$2=="B"{print $3}' "$f")
  local overlap=0
  [ -n "$sa" ] && [ -n "$ea" ] && [ -n "$sb" ] && [ -n "$eb" ] && \
    { [ "$sa" -lt "$eb" ] && [ "$sb" -lt "$ea" ]; } && overlap=1
  chk "T1 mutex: two jobs do not overlap" "[ $overlap -eq 0 ]" "A=$(( (ea-sa)/1000000 ))ms B=$(( (eb-sb)/1000000 ))ms"

  # T1b negative control: without the queue the same two commands DO overlap
  local g="$T/t1b.tsv"
  ( ijob "$g" A 1 ) & ( ijob "$g" B 1 ) & wait
  sa=$(awk '$1=="S"&&$2=="A"{print $3}' "$g"); ea=$(awk '$1=="E"&&$2=="A"{print $3}' "$g")
  sb=$(awk '$1=="S"&&$2=="B"{print $3}' "$g"); eb=$(awk '$1=="E"&&$2=="B"{print $3}' "$g")
  overlap=0
  [ "$sa" -lt "$eb" ] && [ "$sb" -lt "$ea" ] && overlap=1
  chk "T1b negative control: without queue they overlap" "[ $overlap -eq 1 ]" "(proves T1 has power)"

  # T2 FIFO: execution order == submission order
  local o="$T/t2.order"
  local i
  for i in A B C; do
    rq lock-run -- bash -c "printf '%s\n' $i >> '$o'; sleep 0.3" >/dev/null 2>&1 &
    sleep 0.4
  done
  wait
  chk "T2 FIFO: order == submission order" "[ \"\$(tr '\n' ' ' < '$o')\" = 'A B C ' ]" "order=$(tr '\n' ' ' < "$o")"

  # T3 queue timeout => exit 75 and command not run
  rq lock-run -- sleep 3 >/dev/null 2>&1 &
  sleep 0.6
  local rc=0
  ST_TIMEOUT=1 rq lock-run -- bash -c "touch '$T/t3.ran'" >/dev/null 2>&1 || rc=$?
  wait
  chk "T3 timeout exit=75 and command not run" "[ $rc -eq 75 ] && [ ! -e '$T/t3.ran' ]" "rc=$rc"

  # T4 reentrancy: nested call passes through without queueing
  local rc4=0 d4
  local t4s; t4s="$(now_ns)"
  rq lock-run -- bash -c "bash '$SELF' lock-run -- bash -c 'touch $T/t4.nested'" >/dev/null 2>&1 || rc4=$?
  d4=$(( ($(now_ns) - t4s) / 1000000 ))
  chk "T4 reentrancy: nested call does not queue" "[ $rc4 -eq 0 ] && [ -e '$T/t4.nested' ] && [ $d4 -lt 3000 ]" "rc=$rc4 ${d4}ms"

  # T5 crash recovery: after SIGKILL of holder the next job runs immediately
  rq lock-run -- sleep 30 >/dev/null 2>&1 &
  local killer=$!
  local waited=0
  while [ ! -e "$T/state/holder" ] && [ $waited -lt 50 ]; do sleep 0.1; waited=$((waited+1)); done
  local hp; hp="$(cut -f1 "$T/state/holder" 2>/dev/null)"
  [ -n "$hp" ] && kill -9 "$hp" 2>/dev/null
  kill "$killer" 2>/dev/null
  local t5s; t5s="$(now_ns)"; local rc5=0
  rq lock-run -- true >/dev/null 2>&1 || rc5=$?
  local d5=$(( ($(now_ns) - t5s) / 1000000 ))
  wait 2>/dev/null
  chk "T5 crash recovery: next job runs after kill -9" "[ $rc5 -eq 0 ] && [ $d5 -lt 3000 ]" "holder=$hp ${d5}ms"

  # T6 status visibility
  rq lock-run -- sleep 3 >/dev/null 2>&1 &
  sleep 0.6
  rq lock-run -- true >/dev/null 2>&1 &
  sleep 0.6
  local st; st="$(rq status 2>/dev/null)"
  wait
  printf '%s\n' "$st" | grep -q 'holder: pid=' && printf '%s\n' "$st" | grep -q 'queue: 1'
  chk "T6 status: holder + queue length visible" "[ $? -eq 0 ]" "$(printf '%s' "$st" | tr '\n' ' ' | cut -c1-90)"

  # T7 no residue after all jobs finish
  chk "T7 clean finish (empty queue / no holder)" "[ -z \"\$(ls -A '$T/state/queue' 2>/dev/null)\" ] && [ ! -e '$T/state/holder' ]"

  echo "== total: PASS=$pass FAIL=$fail =="
  [ "$fail" -eq 0 ]
}

# ================= entry =================
MODE=""
if [ "$#" -gt 0 ]; then
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --self-test) selftest; exit $? ;;
    status) shift; cmd_status "$@"; exit $? ;;
    wait) shift; cmd_wait "$@"; exit $? ;;
    lock-run) shift; cmd_lock_run "$@"; exit $? ;;
    *) MODE="cargo" ;;
  esac
fi
[ -n "$MODE" ] || { usage; exit 2; }

if [ "${PIXEL_GATE_Q_HELD:-0}" = "1" ]; then
  exec "$CARGO" "$@"
fi
cmd_cargo "$@"
exit $?
