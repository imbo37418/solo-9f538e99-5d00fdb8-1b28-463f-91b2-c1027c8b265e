#!/usr/bin/env bash
# Run every demo scenario and summarize.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
FAIL=0
for s in same_addr reject pause stream stress patrol full; do
  if "$ROOT/scripts/run_sim.sh" "$s" >/tmp/run_sim_$s.out 2>&1; then
    echo "=== $s: OK ==="
    grep -E 'TB_RESULT|TRACE_CHECK RESULT' "$ROOT/results/demo/$s/run.log" "$ROOT/results/demo/$s/check.txt" | sed 's/^/  /'
  else
    echo "=== $s: FAILED (see /tmp/run_sim_$s.out) ==="
    tail -30 /tmp/run_sim_$s.out
    FAIL=1
  fi
done
exit $FAIL
