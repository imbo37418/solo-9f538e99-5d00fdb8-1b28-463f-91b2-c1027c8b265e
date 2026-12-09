#!/usr/bin/env bash
# Run one Verilog demo scenario with Icarus and the Python trace checker.
# Usage: scripts/run_sim.sh [full|same_addr|reject|pause|stream|stress]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCEN="${1:-full}"
case "$SCEN" in
  full) ID=0 ;;
  same_addr) ID=1 ;;
  reject) ID=2 ;;
  pause) ID=3 ;;
  stream) ID=4 ;;
  stress) ID=5 ;;
  *) echo "unknown scenario: $SCEN"; exit 2 ;;
esac

# Unprivileged local EDA install (see scripts/setup_local_eda.sh), if present.
if [ -d "$HOME/eda/bin" ] && ! command -v iverilog >/dev/null 2>&1; then
  export PATH="$HOME/eda/bin:$PATH"
fi
command -v iverilog >/dev/null || { echo "iverilog not found (run scripts/setup_local_eda.sh or apt install iverilog)"; exit 3; }
command -v vvp >/dev/null || { echo "vvp not found"; exit 3; }

OUT="$ROOT/results/demo/$SCEN"
mkdir -p "$OUT"
cp "$ROOT/sim/thresholds.hex" "$OUT/thresholds.hex"

echo "[run_sim] compiling $SCEN (SCEN=$ID) ..."
iverilog -g2012 -DSIM -Wall \
  -o "$OUT/tb_demo.vvp" \
  "$ROOT/rtl/threshold_ram.v" \
  "$ROOT/rtl/sfifo.v" \
  "$ROOT/rtl/threshold_ctrl.v" \
  "$ROOT/sim/tb_demo.v"

echo "[run_sim] running vvp ..."
( cd "$OUT" && vvp tb_demo.vvp +SCEN="$ID" > run.log 2>&1 )

grep -E 'TB_RESULT|STREAM accepted' "$OUT/run.log" || true

echo "[run_sim] independent Python checks ..."
python3 -I "$ROOT/tests/check_trace.py" "$OUT/trace.jsonl" "$SCEN" | tee "$OUT/check.txt"

grep -q 'TB_RESULT PASS' "$OUT/run.log"
grep -q 'TRACE_CHECK RESULT PASS' "$OUT/check.txt"
echo "[run_sim] PASS: $SCEN artifacts in $OUT"
