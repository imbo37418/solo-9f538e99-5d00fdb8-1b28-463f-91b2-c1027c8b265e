#!/usr/bin/env python3
"""
check_trace.py -- run the independent property checks against a trace.jsonl
produced by sim/tb_demo.v.

Usage:
    python3 -I tests/check_trace.py <trace.jsonl> [scenario]

scenario: full (default) | same_addr | reject | pause | stream
Exits 0 iff every check passes.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.trace_model import SCENARIOS, analyze, all_passed, load_trace  # noqa: E402


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    trace = Path(sys.argv[1])
    scenario = sys.argv[2] if len(sys.argv) > 2 else "full"
    if scenario not in SCENARIOS:
        print(f"unknown scenario {scenario!r}; choose from {sorted(SCENARIOS)}")
        return 2
    if not trace.exists():
        print(f"trace not found: {trace}")
        return 2

    rows = load_trace(trace)
    analysis = analyze(rows, scenario)
    width = max(len(c.name) for c in analysis.checks)
    failed = 0
    for c in analysis.checks:
        mark = "PASS" if c.passed else "FAIL"
        print(f"[{mark}] {c.name:<{width}}  {c.detail}")
        if not c.passed:
            failed += 1

    print()
    print(f"cycles={len(rows)} "
          f"read_requests={len(analysis.read_requests)} "
          f"read_values={len(analysis.read_values)} "
          f"mt_requests={len(analysis.maintenance_requests)} "
          f"receipts={len(analysis.write_receipts)} "
          f"ram_accesses={len(analysis.ram_accesses)}")
    print(f"final RAM: " + " ".join(f"{ch}:{w:04X}" for ch, w in sorted(analysis.final_mem.items())))
    if failed == 0 and all_passed(analysis):
        print(f"TRACE_CHECK RESULT PASS ({len(analysis.checks)} checks)")
        return 0
    print(f"TRACE_CHECK RESULT FAIL ({failed}/{len(analysis.checks)} checks failed)")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
