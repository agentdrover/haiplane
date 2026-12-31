#!/usr/bin/env bash
# Remote deploy step for Haiplane Hub, executed on the target server via `ssh ... 'bash -s'`.
#
# Mirrors docs/agent-deploy-runbook.md section 4. The CI runner first rsyncs the
# working tree into the user's staging directory; this script promotes it into the
# service source tree, reinstalls the package, restarts systemd and probes /healthz.
#
# Assumptions (see docs/agent-deploy-runbook.md):
#   - staging dir:     $HOME/haiplane-hub-src-staging (the rsync side of the
#                      CI job writes it)
#   - service source:  /opt/haiplane-hub/src
#   - service venv:    /opt/haiplane-hub/venv
#   - runtime user:    haiplane
#   - systemd unit:    haiplane-hub
#   - the deploy SSH user has passwordless sudo for the commands below, and for
#     `sudo -n -u <runtime user> env … bash -c "<drain script text>" review-drain <command>` (see "Drain" below).
#
# Drain (#1588): before the rsync this script asks deploy/review-drain.sh to wait
# for running LOCAL deep reviews (up to ONE budget, DRAIN_BUDGET_SECONDS, 1800 s)
# and to keep new local orders out meanwhile. The marker that does this is kept
# alive by a background renewer until the health check is over, and removed on
# success, failure and signals (only our own). Ordinary local review keeps its
# best-effort drain. An enabled project Cursor queue blocks deploy on timeout
# or degraded drain. The rsync, pip and restart times are NOT part of the
# guarantee. The drain script is read from staging (the CI rsync has already put
# it there) and run as the hub's unix user, because the spool belongs to it.
#
# Backup (#1590): after the drain acquire and before the rsync a verified snapshot
# of the hub database is taken (deploy/predeploy-backup.py, see "Verified database
# backup" below). If it fails the script exits non-zero and the restart is never
# called. DEPLOY_SKIP_BACKUP=1 (set on THIS side, by hand) is the explicit bypass.
#
# Dependencies (#1620): the venv gets EXACTLY the versions pinned in uv.lock. CI
# exports two hashed sets from the lock into the tree it rsyncs to staging:
# requirements.runtime.txt (runtime) and requirements.build.txt (what the
# editable install of the app needs: hatchling and its hook). This script checks
# BOTH files (and uv.lock, for the log line) in staging BEFORE it touches
# anything, then after the rsync installs them with
# `pip install --require-hashes --only-binary=:all: --no-deps -r build -r runtime`
# (wheels only, every hash checked, no resolution) and the app itself with
# `pip install --no-deps --no-build-isolation -e` (no resolution, no index).
# There is no bypass: no variable falls back to the old `pip install -e`.
# FAILURE CONTRACT: any refusal comes BEFORE the restart, so the old process keeps
# running. pip is not transactional: a failed install may leave the sources and
# the venv partly changed, and there is NO automatic rollback. The manual
# recovery (docs/agent-deploy-runbook.md) is to deploy the previous commit
# through THIS script, with ITS exports. Extra packages already in the venv are
# kept (nothing is uninstalled); pip, setuptools and wheel are not in the sets.
set -euo pipefail

STAGING="$HOME/haiplane-hub-src-staging"
DEST=/opt/haiplane-hub/src
# Overridable so the failure branch can be exercised against a dead port instead
# of staging an outage on the live service to prove the gate still bites (#547).
# CI never sets it; the default is the real endpoint.
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8080/healthz}"

if [ ! -d "$STAGING" ]; then
  echo "staging directory $STAGING is missing; rsync step did not run" >&2
  exit 1
fi

# --- Dependency sets from the lock (#1620): the check comes BEFORE any change --
# Nothing below this point (drain, backup, rsync, pip, restart) runs when the
# files CI exports are missing, empty or not hashed: a refusal here changes
# nothing, neither the sources nor the venv nor the process.
RUNTIME_EXPORT="$STAGING/requirements.runtime.txt"
BUILD_EXPORT="$STAGING/requirements.build.txt"
LOCK_FILE="$STAGING/uv.lock"

deps_refuse() {
  echo "deps: failed ($1); nothing was changed, restart not called" >&2
  exit 1
}

for f in "$BUILD_EXPORT" "$RUNTIME_EXPORT" "$LOCK_FILE"; do
  [ -r "$f" ] && [ -s "$f" ] || deps_refuse "${f##*/} missing, unreadable or empty in staging: the CI step that exports it from uv.lock did not run"
done
for f in "$BUILD_EXPORT" "$RUNTIME_EXPORT"; do
  grep -q -- '--hash=sha256:' "$f" || deps_refuse "${f##*/} carries no sha256 hashes: not an export of uv.lock"
done

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | cut -d' ' -f1
  else
    shasum -a 256 "$1" | cut -d' ' -f1
  fi
}

# Package count of an export: the lines that pin `name==version`.
count_pins() {
  grep -cE '^[A-Za-z0-9][A-Za-z0-9._-]*==' "$1" || true
}

# The runtime user's NAME is a server fact, not this script's business: it is
# read from the owner of the live service tree, so the script keeps working
# both before and after any unix-user rename on the host.
SERVICE_USER="$(sudo stat -c %U "$DEST" 2>/dev/null || true)"
if [ -z "$SERVICE_USER" ] || [ "$SERVICE_USER" = "root" ]; then
  echo "cannot resolve service user from $DEST (got '${SERVICE_USER:-none}')" >&2
  exit 1
fi

# --- Drain of local deep reviews (#1588) -------------------------------------
REVIEW_DRAIN_SCRIPT="${REVIEW_DRAIN_SCRIPT:-$STAGING/deploy/review-drain.sh}"
DRAIN_BUDGET_SECONDS="${DRAIN_BUDGET_SECONDS:-1800}"
DRAIN_OWNER="${DRAIN_OWNER:-deploy-$(date +%s)-$$}"
# ONE budget for every wait of the drain, the lock included.
DRAIN_DEADLINE="${DRAIN_DEADLINE:-$(($(date +%s) + DRAIN_BUDGET_SECONDS))}"
# Read once before starting any renewer. All steps, including cleanup,
# must run the same checked program even if staging is replaced later.
load_drain_program() {
  [ -f "$REVIEW_DRAIN_SCRIPT" ] && [ -r "$REVIEW_DRAIN_SCRIPT" ] || return 1
  DRAIN_PROGRAM="$(cat "$REVIEW_DRAIN_SCRIPT")" || return 1
  [[ "$DRAIN_PROGRAM" =~ [^[:space:]] ]] || return 1
  bash -n -c "$DRAIN_PROGRAM" 2>/dev/null || return 1
  readonly DRAIN_PROGRAM
}

DRAIN_ON=0
DRAIN_CHILD=""
DRAIN_SPOOLS=()
DRAIN_REQUIRED=()
RENEW_PIDS=()
RENEW_LOG=""
LIVE_DIR=""
BACKUP_LIVE=""

# The drain script as the hub's unix user. The script text goes in as the
# argument of `bash -c` (so stdin stays free for the liveness channel below) and
# the state in the environment. The text is read by the DEPLOY user on purpose:
# staging is in its home, which the hub's unix user may not be able to read.
#
# LIVENESS IS A CHANNEL, NOT A PID. This script runs as the deploy user and the
# drain as the hub's user; kill(2) across them is EPERM (and the sudo process
# itself is root's), which a `kill -0` check reads as "dead". So the long drain
# commands get a fifo as stdin and this script holds its write end open (fds
# 4–7 for the renewers, fd 8 for the current step). Closing it - or dying, under any
# uid - gives EOF, and the drain side stops and takes its own marker back.
drain_run() {
  local spool="$1" required="$2"
  shift 2
  local envs=("DRAIN_OWNER=$DRAIN_OWNER" "DRAIN_DEADLINE=$DRAIN_DEADLINE" "DRAIN_BUDGET_SECONDS=$DRAIN_BUDGET_SECONDS"
    "HAIPLANE_LOCAL_REVIEW_SPOOL_DIR=$spool" "DRAIN_REQUIRE_IDLE=$required")
  local name
  for name in DRAIN_TTL_SECONDS DRAIN_RENEW_SECONDS DRAIN_POLL_SECONDS \
    DRAIN_PROGRESS_SECONDS DRAIN_MAX_HOLD_SECONDS DRAIN_STDIN_LIVENESS; do
    if [ -n "${!name:-}" ]; then
      envs+=("$name=${!name}")
    fi
  done
  sudo -n -u "$SERVICE_USER" env "${envs[@]}" bash -c "$DRAIN_PROGRAM" review-drain "$@"
}

# One drain command in the BACKGROUND and a `wait`: a signal reaches the trap
# at once instead of after a foreground wait of up to the whole budget. The
# waiting commands carry the liveness channel; `release` is short and does not.
drain_step() {
  local cmd="$1" spool="$2" required="$3" rc=0
  case "$cmd" in
    acquire | recheck)
      mkfifo "$LIVE_DIR/step"
      DRAIN_STDIN_LIVENESS=1 drain_run "$spool" "$required" "$cmd" 4>&- 5>&- 6>&- 7>&- <"$LIVE_DIR/step" &
      DRAIN_CHILD=$!
      exec 8>"$LIVE_DIR/step"
      wait "$DRAIN_CHILD" || rc=$?
      exec 8>&-
      rm -f "$LIVE_DIR/step"
      ;;
    *)
      drain_run "$spool" "$required" "$cmd" </dev/null &
      DRAIN_CHILD=$!
      wait "$DRAIN_CHILD" || rc=$?
      ;;
  esac
  DRAIN_CHILD=""
  if [ "$rc" -ne 0 ]; then
    echo "drain degraded (команда '$cmd' для $spool не отработала, rc=$rc)"
    [ "$required" = 0 ] || return "$rc"
  fi
  return 0
}

drain_cleanup() {
  local code=$? index
  trap - EXIT
  if [ -n "$DRAIN_CHILD" ]; then
    # EOF, not a signal: the child is the hub user's (and sudo is root's).
    exec 8>&-
    wait "$DRAIN_CHILD" 2>/dev/null || true
  fi
  if [ -n "${RENEW_PIDS[0]:-}" ]; then
    exec 4>&- 5>&- 6>&- 7>&-
    for index in "${!RENEW_PIDS[@]}"; do
      # A child still opening the FIFO cannot receive EOF without a writer.
      if [ ! -e "$LIVE_DIR/renew-ready.$index" ]; then
        kill "${RENEW_PIDS[$index]}" 2>/dev/null || true
      fi
      wait "${RENEW_PIDS[$index]}" 2>/dev/null || true
    done
    if ! grep -q 'stopped by parent EOF\|drain degraded' "$RENEW_LOG" 2>/dev/null; then
      echo "drain degraded (продление маркера оборвалось до конца выкладки: окно запрета не гарантировано)"
    fi
  fi
  if [ -n "$RENEW_LOG" ] && [ -s "$RENEW_LOG" ]; then
    cat "$RENEW_LOG"
  fi
  if [ "$DRAIN_ON" = 1 ]; then
    for index in "${!DRAIN_SPOOLS[@]}"; do
      drain_step release "${DRAIN_SPOOLS[$index]}" "${DRAIN_REQUIRED[$index]}" || true
    done
  fi
  [ -z "$RENEW_LOG" ] || rm -f "$RENEW_LOG"
  [ -z "$LIVE_DIR" ] || rm -rf "$LIVE_DIR"
  [ -z "$BACKUP_LIVE" ] || rm -rf "$BACKUP_LIVE"
  exit "$code"
}

trap drain_cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT HUP

# Value of VAR from KEY=VALUE lines on stdin: the last one, outer quotes removed.
env_value() {
  sed -n "s/^$1=//p" | tail -n 1 | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'\$/\1/"
}

add_drain_spool() {
  local spool="$1" required="$2" i
  [ -n "$spool" ] || return 0
  if [ "$required" = 1 ] && [[ "$spool" != /* ]]; then
    echo "drain degraded (каталог проектной очереди Cursor должен быть абсолютным)" >&2
    return 1
  fi
  for i in "${!DRAIN_SPOOLS[@]}"; do
    if [ "$spool" = "${DRAIN_SPOOLS[$i]}" ] || [ "$spool" -ef "${DRAIN_SPOOLS[$i]}" ]; then
      [ "$required" = 0 ] || DRAIN_REQUIRED[i]=1
      return 0
    fi
  done
  DRAIN_SPOOLS+=("$spool")
  DRAIN_REQUIRED+=("$required")
}

project_source_failure() {
  echo "drain degraded (не удалось проверить источник проектной очереди Cursor: $1)" >&2
  return 1
}

# Never eval unit data. Keep assignment boundaries and reject uncertain
# encodings or a path split across unquoted words before touching any spool.
unit_project_spool() {
  "${BACKUP_PYTHON:-/opt/haiplane-hub/venv/bin/python}" -I -B -c '
import re, shlex, sys
key = sys.argv[1]
raw = sys.stdin.read()
if key not in raw:
    sys.exit(0)
if "\\" in raw or len(raw.splitlines()) != 1:
    sys.exit(1)
try:
    words = shlex.split(raw, comments=False, posix=True)
except ValueError:
    sys.exit(1)
values = []
for word in words:
    name, eq, value = word.partition("=")
    if not eq or not re.fullmatch("[a-zA-Z_][a-zA-Z0-9_]*", name):
        sys.exit(1)
    if name == key:
        values.append(value)
if len(values) != 1 or any(ord(c) < 32 for c in values[0]):
    sys.exit(1)
sys.stdout.write(values[0])
' "$1" 2>/dev/null
}

# Extract only the dedicated spool. Process records are NUL-delimited.
# An EnvironmentFile is not a shell script. Support plain assignments and
# whole quoted values. Stop before drain on continuations or ambiguous quotes.
project_assignment() {
  "${BACKUP_PYTHON:-/opt/haiplane-hub/venv/bin/python}" -I -B -c '
import os, re, sys
key, source = sys.argv[1:]
data = sys.stdin.buffer.read()
if key.encode() not in data:
    sys.exit(0)
values = []
if source == "process":
    if not data.endswith(b"\0"):
        sys.exit(1)
    values = [os.fsdecode(row.partition(b"=")[2]) for row in data.split(b"\0")
              if row.startswith(key.encode() + b"=")]
else:
    for raw in data.decode("utf-8").split("\n"):
        line = raw.strip(" \t\r")
        if not line or line.startswith(("#", ";")):
            continue
        name, eq, value = line.partition("=")
        if not eq or not re.fullmatch("[a-zA-Z_][a-zA-Z_0-9]*", name.strip()):
            sys.exit(1)
        value = value.strip(" \t")
        if "\\" in value or "\0" in value or "\r" in value:
            sys.exit(1)
        if value.startswith((chr(34), chr(39))):
            if len(value) < 2 or value[-1] != value[0] or value[0] in value[1:-1]:
                sys.exit(1)
            value = value[1:-1]
        if name.strip() == key:
            values.append(value)
if not values:
    sys.exit(0)
if len(values) != 1 or any(ord(c) < 32 for c in values[0]):
    sys.exit(1)
sys.stdout.write(key + "=" + values[0])
' "$1" "$2" 2>/dev/null
}

discover_project_drain_spools() {
  local key=HAIPLANE_EPIC_PLAN_CURSOR_PROJECT_REVIEW_SPOOL_DIR pid spool line file assignment files
  add_drain_spool "${!key:-}" 1
  if ! pid="$(systemctl show haiplane-hub -p MainPID --value 2>/dev/null)" ||
      ! [[ "$pid" =~ ^(0|[1-9][0-9]*)$ ]]; then
    project_source_failure MainPID
    return 1
  fi
  if [ "$pid" != 0 ]; then
    if ! assignment="$(sudo -n cat "/proc/$pid/environ" 2>/dev/null | project_assignment "$key" process)"; then
      project_source_failure environ
      return 1
    fi
    add_drain_spool "${assignment#*=}" 1
  fi
  if ! spool="$(systemctl show haiplane-hub -p Environment --value 2>/dev/null |
    unit_project_spool "$key")"; then
    project_source_failure Environment
    return 1
  fi
  # Process substitution loses the exit status of systemctl. An empty,
  # successfully read file list is distinct from an unavailable service.
  if ! files="$(systemctl show haiplane-hub -p EnvironmentFiles --value 2>/dev/null)"; then
    project_source_failure EnvironmentFiles
    return 1
  fi
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    file="${line%% (ignore_errors=*}"
    file="${file#-}"
    if ! assignment="$(sudo -n cat "$file" 2>/dev/null |
      project_assignment "$key" file)"; then
      project_source_failure EnvironmentFile
      return 1
    fi
    if [ -n "$assignment" ]; then
      spool="${assignment#*=}"
    fi
  done <<< "$files"
  add_drain_spool "$spool" 1
}

renew_reader_ready() {
  local index="$1" pid="${RENEW_PIDS[$1]}"
  while [ ! -e "$LIVE_DIR/renew-ready.$index" ]; do
    if ! kill -0 "$pid" 2>/dev/null || [ "$(date +%s)" -ge "$DRAIN_DEADLINE" ]; then
      return 1
    fi
    sleep 0.1 7>&-
  done
  kill -0 "$pid" 2>/dev/null
}

require_project_renewer() {
  local index="$1"
  if [ "${DRAIN_REQUIRED[$index]}" = 1 ] && ! renew_reader_ready "$index"; then
    echo "drain degraded (продлитель проектной очереди Cursor недоступен)" >&2
    return 1
  fi
}

# A different spool may have consumed the wait budget after this one's
# recheck. Verify every mandatory lease again without renewing any of them.
verify_project_leases() {
  local index
  [ "$DRAIN_ON" = 1 ] || return 0
  for index in "${!DRAIN_SPOOLS[@]}"; do
    if [ "${DRAIN_REQUIRED[$index]}" = 1 ]; then
      require_project_renewer "$index"
      drain_step verify "${DRAIN_SPOOLS[$index]}" 1
    fi
  done
}

start_drain_renewer() {
  local index="$1" fifo="$LIVE_DIR/renew.$1"
  mkfifo "$fifo"
  (
    : >"$LIVE_DIR/renew-ready.$index"
    DRAIN_STDIN_LIVENESS=1 drain_run "${DRAIN_SPOOLS[$index]}" "${DRAIN_REQUIRED[$index]}" renew-loop
  ) 4>&- 5>&- 6>&- 7>&- >>"$RENEW_LOG" 2>&1 <"$fifo" &
  RENEW_PIDS+=("$!")
  # There are at most three project paths (explicit, current, next) and one
  # ordinary path. Each subprocess gets its own EOF; Bash 3.2 uses literal fds.
  case "$index" in
    0) exec 7>"$fifo"; printf '\n' >&7 ;;
    1) exec 6>"$fifo"; printf '\n' >&6 ;;
    2) exec 5>"$fifo"; printf '\n' >&5 ;;
    3) exec 4>"$fifo"; printf '\n' >&4 ;;
  esac
}

discover_project_drain_spools

# The review spool is a server fact: it comes from the environment of this script
# or, failing that, from the hub unit's own Environment (the drop-in that turns
# the runner transport on). Only that ONE key is extracted; the rest of the
# unit environment (tokens included) is never stored or printed.
if [ -z "${HAIPLANE_LOCAL_REVIEW_SPOOL_DIR:-}" ]; then
  HAIPLANE_LOCAL_REVIEW_SPOOL_DIR="$(systemctl show haiplane-hub -p Environment --value 2>/dev/null |
    tr ' ' '\n' | sed -n 's/^HAIPLANE_LOCAL_REVIEW_SPOOL_DIR=//p' | head -n 1 || true)"
fi
export HAIPLANE_LOCAL_REVIEW_SPOOL_DIR
add_drain_spool "$HAIPLANE_LOCAL_REVIEW_SPOOL_DIR" 0

if [ -z "${DRAIN_SPOOLS[0]:-}" ]; then
  echo "drain degraded (каталог очереди не задан: нет HAIPLANE_LOCAL_REVIEW_SPOOL_DIR ни в окружении, ни в юните haiplane-hub; локальный путь, видимо, не включён)"
elif load_drain_program; then
  DRAIN_ON=1
  RENEW_LOG="$(mktemp)"
  LIVE_DIR="$(mktemp -d)"
  for index in "${!DRAIN_SPOOLS[@]}"; do
    start_drain_renewer "$index"
  done
  for index in "${!DRAIN_SPOOLS[@]}"; do
    require_project_renewer "$index"
    drain_step acquire "${DRAIN_SPOOLS[$index]}" "${DRAIN_REQUIRED[$index]}"
  done
else
  echo "drain degraded (скрипт $REVIEW_DRAIN_SCRIPT недоступен или повреждён)"
  for required in "${DRAIN_REQUIRED[@]}"; do
    [ "$required" = 0 ] || exit 1
  done
fi

# --- Verified database backup (#1590) -----------------------------------------
# After the drain acquire and BEFORE the rsync: when it fails nothing is touched -
# not the sources, not the environment, not the process. A failed backup means
# the script exits non-zero here, the restart is never called, and the traps
# above take our drain marker back. (The old version is NOT promised to stay as
# it was: the promise is only "no restart".) What the hub writes between this
# snapshot and the restart is not in it.
#
# The line `backup: ok <file> size=<bytes> integrity=ok seconds=<N>` /
# `backup: failed (<reason>)` / `backup: skipped (<reason>)` is the step's only
# verdict; CI forwards it to the hub with the deploy report.
BACKUP_SCRIPT="${BACKUP_SCRIPT:-$STAGING/deploy/predeploy-backup.py}"
BACKUP_PYTHON="${BACKUP_PYTHON:-/opt/haiplane-hub/venv/bin/python}"
BACKUP_KEEP="${BACKUP_KEEP:-10}"
BACKUP_TIMEOUT="${BACKUP_TIMEOUT:-300}"
BACKUP_DIR="${BACKUP_DIR:-}"
HUB_DB=""
HUB_DB_WHY=""

backup_fail() {
  local reason
  reason="$(printf '%s' "$1" | tr '\r\n' '  ')"
  echo "backup: failed ($reason)"
  exit 1
}

# The EFFECTIVE database path (HAIPLANE_HUB_DB), never a guess. First the
# environment of the running hub process; with no process (or no way to read
# it), the unit: Environment, then EnvironmentFiles (which override it).
# Sets HUB_DB, or HUB_DB_WHY when the path cannot be established.
resolve_hub_db() {
  local pid environ line file soft content
  pid="$(systemctl show haiplane-hub -p MainPID --value 2>/dev/null || true)"
  if [[ "$pid" =~ ^[1-9][0-9]*$ ]]; then
    if environ="$(sudo -n cat "/proc/$pid/environ" 2>/dev/null | tr '\0' '\n')"; then
      HUB_DB="$(printf '%s\n' "$environ" | env_value HAIPLANE_HUB_DB)"
      [ -n "$HUB_DB" ] || HUB_DB_WHY="HAIPLANE_HUB_DB не задан в окружении процесса хаба (pid $pid)"
      return 0
    fi
  fi
  HUB_DB="$(systemctl show haiplane-hub -p Environment --value 2>/dev/null |
    tr ' ' '\n' | env_value HAIPLANE_HUB_DB || true)"
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    soft=0
    case "$line" in *"(ignore_errors=yes)") soft=1 ;; esac
    file="${line%% (ignore_errors=*}"
    file="${file#-}"
    if content="$(sudo -n cat "$file" 2>/dev/null)"; then
      line="$(printf '%s\n' "$content" | env_value HAIPLANE_HUB_DB)"
      [ -z "$line" ] || HUB_DB="$line"
    elif [ "$soft" = 0 ]; then
      HUB_DB=""
      HUB_DB_WHY="EnvironmentFile $file юнита haiplane-hub не читается: путь базы не установлен"
      return 0
    fi
  done < <(systemctl show haiplane-hub -p EnvironmentFiles --value 2>/dev/null || true)
  [ -n "$HUB_DB" ] || HUB_DB_WHY="HAIPLANE_HUB_DB не найден ни в процессе хаба, ни в Environment/EnvironmentFiles юнита haiplane-hub"
}

backup_step() {
  local rc=0 out sha err
  if [ "${DEPLOY_SKIP_BACKUP:-}" = 1 ]; then
    echo "backup: skipped (обход DEPLOY_SKIP_BACKUP=1)"
    return 0
  fi
  resolve_hub_db
  [ -n "$HUB_DB" ] || backup_fail "$HUB_DB_WHY"
  [ -r "$BACKUP_SCRIPT" ] || backup_fail "скрипт снимка $BACKUP_SCRIPT недоступен"
  # The sha comes from CI: the file the CI rsync put into staging (a forced
  # command allows no arguments or environment); the variable wins when set.
  sha="${DEPLOY_SHA:-}"
  [ -n "$sha" ] || sha="$(head -c 64 "$STAGING/.deploy-sha" 2>/dev/null || true)"
  if [[ "$sha" =~ ^[0-9a-fA-F]{7,64}$ ]]; then
    sha="$(printf '%s' "${sha:0:7}" | tr 'A-F' 'a-f')"
  else
    sha="manual"
  fi
  BACKUP_LIVE="$(mktemp -d)"
  mkfifo "$BACKUP_LIVE/live"
  # Same shape as the drain: the hub user's process in the BACKGROUND with a
  # liveness fifo as stdin (this script holds the write end as fd 8), so a
  # signal reaches the trap at once and EOF makes the step clean up its files.
  # The drain renewer channels are closed for it.
  # The redirections are ours on purpose (the deploy user's files, not the hub user's).
  # shellcheck disable=SC2024
  sudo -n -u "$SERVICE_USER" env \
    "BACKUP_DB=$HUB_DB" "BACKUP_DIR=$BACKUP_DIR" "BACKUP_SHA=$sha" \
    "BACKUP_KEEP=$BACKUP_KEEP" "BACKUP_TIMEOUT=$BACKUP_TIMEOUT" BACKUP_LIVENESS=1 \
    bash -c 'exec "$0" -c "$1"' "$BACKUP_PYTHON" "$(cat "$BACKUP_SCRIPT")" \
    4>&- 5>&- 6>&- 7>&- <"$BACKUP_LIVE/live" >"$BACKUP_LIVE/out" 2>"$BACKUP_LIVE/err" &
  DRAIN_CHILD=$!
  exec 8>"$BACKUP_LIVE/live"
  wait "$DRAIN_CHILD" || rc=$?
  exec 8>&-
  DRAIN_CHILD=""
  out="$(head -n 1 "$BACKUP_LIVE/out" 2>/dev/null || true)"
  if [ "$rc" -eq 0 ]; then
    case "$out" in
      "ok "* | "skipped ("*)
        echo "backup: $out"
        return 0
        ;;
    esac
  fi
  case "$out" in
    "failed ("*)
      echo "backup: $out"
      exit 1
      ;;
  esac
  err="$(tail -c 300 "$BACKUP_LIVE/err" 2>/dev/null || true)"
  backup_fail "шаг снимка не отработал, rc=$rc: $err"
}

backup_step

if [ "$DRAIN_ON" = 1 ]; then
  for index in "${!DRAIN_SPOOLS[@]}"; do
    if [ "${DRAIN_REQUIRED[$index]}" = 1 ]; then
      require_project_renewer "$index"
      drain_step recheck "${DRAIN_SPOOLS[$index]}" 1
    fi
  done
fi
verify_project_leases
sudo rsync -a --delete "$STAGING/" "$DEST/" 4>&- 5>&- 6>&- 7>&- 8>&-
sudo chown -R "$SERVICE_USER:$SERVICE_USER" "$DEST" 4>&- 5>&- 6>&- 7>&- 8>&-
# #1620: sets from the lock (wheels only, hashes, no resolution), then the app
# alone. The liveness channels are closed for pip as for every long child: a pip that outlives
# this script must not hold the drain liveness channels open.
VENV_PIP=/opt/haiplane-hub/venv/bin/pip
if ! sudo -u "$SERVICE_USER" "$VENV_PIP" install --require-hashes --only-binary=:all: --no-deps \
  -r "$DEST/requirements.build.txt" -r "$DEST/requirements.runtime.txt" -q 4>&- 5>&- 6>&- 7>&- 8>&-; then
  echo "deps: failed (pip did not install the lock sets: a hash mismatch or no wheel for this Python/platform); restart not called; the sources and the venv may be partly changed, no automatic rollback" >&2
  exit 1
fi
if ! sudo -u "$SERVICE_USER" "$VENV_PIP" install --no-deps --no-build-isolation -e "$DEST" -q 4>&- 5>&- 6>&- 7>&- 8>&-; then
  echo "deps: failed (the app did not install after the lock sets did); restart not called; the venv may be partly changed, no automatic rollback" >&2
  exit 1
fi
runtime_pins="$(count_pins "$RUNTIME_EXPORT")"
build_pins="$(count_pins "$BUILD_EXPORT")"
echo "deps: $((runtime_pins + build_pins)) пакетов (runtime $runtime_pins, build $build_pins) по экспортам sha256 runtime=$(sha256_of "$RUNTIME_EXPORT") build=$(sha256_of "$BUILD_EXPORT") из uv.lock sha256 $(sha256_of "$LOCK_FILE")"
if [ "$DRAIN_ON" = 1 ]; then
  # Jobs that slipped in (an old hub ignores the marker) and the time pip took:
  # the same single budget, what is left of it.
  for index in "${!DRAIN_SPOOLS[@]}"; do
    require_project_renewer "$index"
    drain_step recheck "${DRAIN_SPOOLS[$index]}" "${DRAIN_REQUIRED[$index]}"
  done
fi
verify_project_leases
sudo systemctl restart haiplane-hub 4>&- 5>&- 6>&- 7>&- 8>&-

# Readiness is polled, not slept for. The unit is Type=simple, so systemd calls
# it active the moment the process spawns — uvicorn may still be minutes away
# from accepting a connection. The old `sleep 2` + single probe made every
# release a coin flip: on 28.07 the deploy succeeded in full and the job still
# went red (run 30399012885, service=active, healthz=000).
#
# The budget is generous on purpose, so a slow start is not reported as a
# failure. That trade has a cost — a genuinely degrading start would be
# swallowed — so the elapsed time is printed on success. A number creeping
# towards the budget is visible; a silent success is not.
HEALTH_BUDGET_SECONDS="${HEALTH_BUDGET_SECONDS:-60}"
started_at="$SECONDS"
code=""
state=""

# The budget is checked AFTER probing, never before. Testing it first ends the
# loop strictly inside the budget: with a 5s budget the last probe lands at 4s,
# so a service that starts serving at 4.3s — inside the budget it was given —
# is reported as a failure. That is the false red this task exists to remove.
# `SECONDS` is integer and an iteration costs more than its sleep, so the loop
# also drifts: a measured run probed at 0s, 1s, 2s, 4s and skipped 3s entirely.
while :; do
  state="$(systemctl is-active haiplane-hub 4>&- 5>&- 6>&- 7>&- || true)"
  # `failed` is terminal — waiting out the budget would only delay the report.
  if [ "$state" = "failed" ]; then
    break
  fi
  # Every probe is bounded. curl has no default overall timeout: against a socket
  # that accepts the connection and then never answers it blocks forever —
  # measured at over 12s and still waiting. The budget below would never be
  # consulted, so the gate would hang on exactly the pathology it exists to
  # catch, and the job would sit there until the runner's own timeout.
  code="$(curl -sf --max-time 5 --connect-timeout 3 -o /dev/null -w '%{http_code}' "$HEALTH_URL" 4>&- 5>&- 6>&- 7>&- || true)"
  if [ "$code" = "200" ]; then
    break
  fi
  # Deliberately after the 200 check, not before. The budget bounds how long we
  # WAIT; it is not a deadline the service must beat. A 200 we actually observed
  # means the service is serving — failing the deploy because it arrived a
  # fraction past an internal counter would be a false red, which is the whole
  # point of this task. Checking the budget first also puts the last probe
  # strictly inside the budget, the off-by-one already fixed in 23d8bc5.
  # Overshoot is bounded by one probe plus --max-time.
  if [ $(( SECONDS - started_at )) -ge "$HEALTH_BUDGET_SECONDS" ]; then
    break
  fi
  sleep 1
done

elapsed=$(( SECONDS - started_at ))

# Re-read the unit state before classifying. Inside the loop it is sampled
# before the probe, and a probe may take up to --max-time: a service that dies
# during the last one would be reported as "active but unhealthy" from a stale
# reading, sending the reader after a health bug that is really a crash.
state="$(systemctl is-active haiplane-hub || true)"

echo "service=$state healthz=${code:-000} elapsed=${elapsed}s budget=${HEALTH_BUDGET_SECONDS}s"

# Three outcomes, deliberately distinguishable in the job log: the service never
# came up, it came up but never answered, or it is serving. Previously the last
# two collapsed into the same silent `exit 1`.
if [ "$state" != "active" ]; then
  echo "FAIL: haiplane-hub is not active after restart (state=$state)" >&2
  sudo journalctl -u haiplane-hub -n 40 --no-pager || true
  exit 1
fi

if [ "$code" != "200" ]; then
  echo "FAIL: haiplane-hub is active but /healthz never returned 200 within ${HEALTH_BUDGET_SECONDS}s (last=${code:-000})" >&2
  # The unit log belongs on this branch too. It used to be printed only when the
  # service was down — that is, only when the cause was already obvious.
  sudo journalctl -u haiplane-hub -n 40 --no-pager || true
  exit 1
fi

verify_project_leases
echo "deploy ok"
