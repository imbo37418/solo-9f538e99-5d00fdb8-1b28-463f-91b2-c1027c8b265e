#!/usr/bin/env bash
# Synthesize threshold_ctrl with Yosys and audit for unexpected latches.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ -d "$HOME/eda/bin" ] && ! command -v yosys >/dev/null 2>&1; then
  export PATH="$HOME/eda/bin:$PATH"
fi
command -v yosys >/dev/null || { echo "yosys not found (run scripts/setup_local_eda.sh or apt install yosys)"; exit 3; }

mkdir -p "$ROOT/results"
cd "$ROOT"
echo "[run_synth] yosys $(yosys -V 2>/dev/null | head -1)"
yosys -s synth/synth.ys > results/synth_log.txt 2>&1

LATCH_N=$(grep -c '\$_DLATCH' results/synth_netlist.v || true)
echo "[run_synth] \$_DLATCH_* cells in netlist: $LATCH_N"
if [ "$LATCH_N" -ne 0 ]; then
  echo "[run_synth] LATCHES FOUND:"; grep '\$_DLATCH' results/synth_netlist.v; exit 4
fi
if grep -iE 'latch warning|warning:.*latch' results/synth_log.txt; then
  echo "[run_synth] latch warning in log"; exit 4
fi
echo "[run_synth] OK: no unexpected latches; netlist=results/synth_netlist.v log=results/synth_log.txt"
grep -A12 '=== threshold_ctrl ===' results/synth_log.txt | head -16
