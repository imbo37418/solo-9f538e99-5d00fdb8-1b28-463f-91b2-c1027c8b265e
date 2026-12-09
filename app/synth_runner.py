"""
synth_runner.py -- run Yosys on the controller and audit the netlist for
unexpected latches.

The canonical script synth/synth.ys writes results/synth_netlist.v and the
runner captures the full log.  Latch audit is structural: after `synth`, any
inferred latch is emitted as a $_DLATCH_P_/$_DLATCH_N_ cell in the netlist
(and appears in `stat`).  We also scan the log for latch warnings.
"""
from __future__ import annotations

import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .sim_runner import PROJECT_ROOT, find_tool, tool_version

SYNTH_SCRIPT = PROJECT_ROOT / "synth" / "synth.ys"
NETLIST = PROJECT_ROOT / "results" / "synth_netlist.v"
LOG = PROJECT_ROOT / "results" / "synth_log.txt"

_synth_lock = threading.Lock()
_last_result: dict[str, Any] | None = None

_CELL_RE = re.compile(r"^\s+(\$_[A-Za-z0-9_]+)\s+(\d+)\s*$")
_TOTAL_CELLS_RE = re.compile(r"Number of cells:\s+(\d+)")
_DLATCH_RE = re.compile(r"\$_DLATCH_[PN]\w*")
# Yosys PROC_DLATCH prints informational "No latch inferred for signal ..."
# notes for combinational processes; those are GOOD news and must not be
# counted as latch warnings.  Real problems surface as Warning/ERROR lines
# and/or $_DLATCH_* cells in the netlist (the structural audit below).
_BENIGN_LATCH_NOTE_RE = re.compile(
    r"no latch inferred|proc_dlatch|executing proc_dlatch|latch audit", re.IGNORECASE
)
_LATCH_WARNING_RE = re.compile(r"warning|error|inferred", re.IGNORECASE)


def parse_stat_cells(log_text: str) -> dict[str, Any]:
    """Extract cell counts from the FINAL threshold_ctrl statistics block."""
    # Final statistics section starts at the last 'Printing statistics.'
    idx = log_text.rfind("Printing statistics.")
    section = log_text[idx:] if idx >= 0 else log_text
    # Within it, isolate the top threshold_ctrl module block (last module header).
    headers = list(re.finditer(r"===\s*(?:\\)?([^\s=]+)\s*===", section))
    top_start = None
    for m in headers:
        if m.group(1).endswith("threshold_ctrl") or m.group(1) == "threshold_ctrl":
            top_start = m.end()
    block = section[top_start:] if top_start is not None else section
    # Cut at the next module header if any.
    nxt = re.search(r"\n===\s", block)
    if nxt:
        block = block[:nxt.start()]

    cells: dict[str, int] = {}
    total = None
    for line in block.splitlines():
        m = _TOTAL_CELLS_RE.search(line)
        if m:
            total = int(m.group(1))
        m = _CELL_RE.match(line)
        if m:
            cells[m.group(1)] = int(m.group(2))
    return {"total_cells": total, "cells": cells}


def run_synthesis(timeout: int = 300) -> dict[str, Any]:
    global _last_result
    yosys = find_tool("yosys", "YOSYS")
    if not yosys:
        return {"ok": False, "error": "Yosys not found on PATH; set YOSYS or EDA_BIN_DIR."}

    with _synth_lock:
        (PROJECT_ROOT / "results").mkdir(parents=True, exist_ok=True)
        t0 = time.monotonic()
        proc = subprocess.run(
            [yosys, "-s", str(SYNTH_SCRIPT)],
            cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=timeout,
        )
        log_text = proc.stdout + proc.stderr
        LOG.write_text(log_text, encoding="utf-8")
        elapsed = round(time.monotonic() - t0, 3)

        netlist_text = NETLIST.read_text(encoding="utf-8", errors="replace") if NETLIST.exists() else ""
        latch_cells = sorted(set(_DLATCH_RE.findall(netlist_text)))
        latch_instances = len(_DLATCH_RE.findall(netlist_text))
        latch_warnings = [
            ln.strip() for ln in log_text.splitlines()
            if re.search(r"latch", ln, re.IGNORECASE)
            and not _BENIGN_LATCH_NOTE_RE.search(ln)
            and _LATCH_WARNING_RE.search(ln)
        ]
        warnings = [ln.strip() for ln in log_text.splitlines()
                    if re.search(r"Warning|ERROR", ln) and "Suppressed" not in ln]
        stats = parse_stat_cells(log_text)

        ok = (proc.returncode == 0 and latch_instances == 0 and not latch_warnings)
        result = {
            "ok": ok,
            "returncode": proc.returncode,
            "elapsed_seconds": elapsed,
            "tool": tool_version("yosys"),
            "script": str(SYNTH_SCRIPT),
            "netlist": str(NETLIST),
            "log": str(LOG),
            "latch_audit": {
                "latch_cell_types": latch_cells,
                "latch_cell_instances": latch_instances,
                "latch_warnings": latch_warnings,
                "unexpected_latches_found": latch_instances > 0 or bool(latch_warnings),
                "conclusion": (
                    "No $_DLATCH_* cells in synthesized netlist and no latch warnings; "
                    "all inferred state is clocked flip-flops."
                    if ok else
                    "Latch audit flagged items; inspect latch_audit and synth_log.txt."
                ),
            },
            "statistics": stats,
            "warnings_or_errors": warnings[-30:],
            "log_tail": log_text.splitlines()[-25:],
        }
        _last_result = result
        return result


def last_synthesis() -> dict[str, Any] | None:
    return _last_result
