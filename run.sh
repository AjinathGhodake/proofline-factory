#!/usr/bin/env bash
# Proofline supervisor: doctor, then watchdog + orchestrator with automatic restarts. stdin is closed:
# nothing typed here can reach the factory once it starts.
set -u
CFG="$(cd "$(dirname "${1:-factory.yaml}")" && pwd)/$(basename "${1:-factory.yaml}")"
shift || true
HERE="$(cd "$(dirname "$0")" && pwd)"
PY="$HERE/.venv/bin/python"
[ -x "$PY" ] || { echo "run 'uv sync' in $HERE first"; exit 1; }
export DOCKER_CONTEXT="${PROOFLINE_DOCKER_CONTEXT:-desktop-linux}"
exec </dev/null
# Everything this supervisor prints also goes to <run_dir>/logs/console.log, so it can be read later or in the UI.
RUNDIR="$("$PY" -c 'import sys; from proofline import config; print(config.load(sys.argv[1])["run"]["run_dir"])' "$CFG" 2>/dev/null)"
if [ -n "$RUNDIR" ] && mkdir -p "$RUNDIR/logs" 2>/dev/null; then
  exec > >(tee -a "$RUNDIR/logs/console.log") 2>&1
  echo "===== run.sh started $(date '+%Y-%m-%d %I:%M:%S %p')  config $CFG"
fi
if command -v caffeinate >/dev/null 2>&1; then caffeinate -dimsu -w $$ & fi

"$PY" -m proofline doctor "$CFG" || { echo "doctor says NOT READY; fix it or run with PROOFLINE_SKIP_DOCTOR=1"; [ "${PROOFLINE_SKIP_DOCTOR:-0}" = "1" ] || exit 1; }

FRESH=""
[ "${1:-}" = "--fresh" ] && FRESH="--fresh"

"$PY" -m proofline watchdog "$CFG" &
WD=$!
n=0
while :; do
  "$PY" -m proofline run "$CFG" $FRESH
  rc=$?
  FRESH=""
  "$PY" -m proofline is-done "$CFG" && break
  n=$((n + 1))
  if [ $n -gt 5 ]; then echo "supervisor: too many restarts"; break; fi
  echo "supervisor: orchestrator exited ($rc); automatic restart $n"
  "$PY" -m proofline note "$CFG" supervisor.restart "rc=$rc" "n=$n"
  sleep 3
done
wait $WD
"$PY" -m proofline status "$CFG"
