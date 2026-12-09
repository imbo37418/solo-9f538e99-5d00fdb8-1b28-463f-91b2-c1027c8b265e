"""
sim_runner.py -- compile the Verilog sample with Icarus Verilog and run the
cycle-accurate demo testbench, then parse + check the JSONL trace.

Works both locally (unpacked .deb toolchain via PATH / EDA_BIN_DIR) and in the
Docker image (iverilog/vvp on PATH).  Each run gets its own artifact directory
under results/runs/<scenario>-<UTC>/ containing trace.jsonl and logs.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .trace_model import (
    DEFAULT_PATROL_CFG,
    SCENARIOS,
    analyze,
    all_passed,
    load_trace,
    normalize_scenario,
)

PROJECT_ROOT = Path(os.environ.get("THRESH_PROJECT_ROOT", Path(__file__).resolve().parents[1]))
RTL_FILES = [
    PROJECT_ROOT / "rtl" / "threshold_ram.v",
    PROJECT_ROOT / "rtl" / "sfifo.v",
    PROJECT_ROOT / "rtl" / "patrol_monitor.v",
    PROJECT_ROOT / "rtl" / "threshold_ctrl.v",
]
TB_FILE = PROJECT_ROOT / "sim" / "tb_demo.v"
HEX_FILE = PROJECT_ROOT / "sim" / "thresholds.hex"


def find_tool(name: str, env_var: str | None = None) -> str | None:
    if env_var:
        candidate = os.environ.get(env_var)
        if candidate and Path(candidate).exists():
            return candidate
    bin_dir = os.environ.get("EDA_BIN_DIR")
    if bin_dir:
        candidate = Path(bin_dir) / name
        if candidate.exists():
            return str(candidate)
    return shutil.which(name)


def tool_version(tool: str, args: list[str] | None = None) -> str:
    exe = find_tool(tool)
    if not exe:
        return f"{tool}: not found"
    try:
        proc = subprocess.run([exe, *(args or ["-V"])], capture_output=True,
                              text=True, timeout=20)
        out = (proc.stdout or proc.stderr).strip().splitlines()
        return out[0] if out else exe
    except Exception as exc:  # pragma: no cover - environment issue
        return f"{tool}: version query failed ({exc})"


def _tail(text: str, n: int = 40) -> list[str]:
    return text.strip().splitlines()[-n:] if text.strip() else []


def parse_patrol_markers(run_log: str) -> list[dict[str, Any]]:
    """Extract the machine-readable PAT_* marker lines the patrol TB prints."""
    markers: list[dict[str, Any]] = []
    for ln in run_log.splitlines():
        if not ln.startswith("PAT_"):
            continue
        parts = ln.split()
        tag = parts[0]
        fields: dict[str, Any] = {"tag": tag}
        for tok in parts[1:]:
            if "=" in tok:
                k, v = tok.split("=", 1)
                try:
                    fields[k] = int(v)
                except ValueError:
                    fields[k] = v
        markers.append(fields)
    return markers


def run_simulation(scenario: str = "full", timeout: int = 180,
                   persist: bool = True,
                   patrol: dict[str, int] | None = None) -> dict[str, Any]:
    scenario = normalize_scenario(scenario)
    scen_id = SCENARIOS[scenario]
    patrol_cfg = {**DEFAULT_PATROL_CFG, **(patrol or {})}
    if scenario != "patrol":
        patrol_cfg = None

    iverilog = find_tool("iverilog", "IVERILOG")
    vvp = find_tool("vvp", "VVP")
    if not iverilog or not vvp:
        return {
            "ok": False,
            "scenario": scenario,
            "error": "Icarus Verilog (iverilog/vvp) not found on PATH; "
                     "install it or set IVERILOG/VVP/EDA_BIN_DIR.",
            "toolchain": {"iverilog": tool_version("iverilog"), "vvp": tool_version("vvp")},
        }

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_dir = PROJECT_ROOT / "results" / "runs" / f"{scenario}-{stamp}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    run_dir.mkdir(parents=True, exist_ok=True)
    work = run_dir if persist else Path("/tmp") / f"thresh-sim-{stamp}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    work.mkdir(parents=True, exist_ok=True)

    # The RAM preload path is relative to vvp's cwd.
    shutil.copyfile(HEX_FILE, work / "thresholds.hex")
    vvp_out = work / "tb_demo.vvp"
    compile_cmd = [
        iverilog, "-g2012", "-DSIM", "-Wall",
        "-o", str(vvp_out),
        *[str(p) for p in RTL_FILES],
        str(TB_FILE),
    ]
    t0 = time.monotonic()
    comp = subprocess.run(compile_cmd, cwd=work, capture_output=True, text=True, timeout=timeout)
    (run_dir / "compile.log").write_text(comp.stdout + comp.stderr, encoding="utf-8")
    if comp.returncode != 0 or not vvp_out.exists():
        return {
            "ok": False,
            "scenario": scenario,
            "run_dir": str(run_dir),
            "error": "iverilog compilation failed",
            "compile_returncode": comp.returncode,
            "compile_log_tail": _tail(comp.stdout + comp.stderr, 60),
            "toolchain": {"iverilog": tool_version("iverilog"), "vvp": tool_version("vvp")},
        }

    sim_cmd = [vvp, str(vvp_out), f"+SCEN={scen_id}"]
    if scenario == "patrol":
        sim_cmd += [
            f"+PATROL_CH={int(patrol_cfg['channel'])}",
            f"+PATROL_BIT={int(patrol_cfg['bit'])}",
            f"+PATROL_CYC={int(patrol_cfg['cycle'])}",
        ]
    sim = subprocess.run(sim_cmd, cwd=work, capture_output=True, text=True, timeout=timeout)
    elapsed = time.monotonic() - t0
    run_log = sim.stdout + sim.stderr
    (run_dir / "run.log").write_text(run_log, encoding="utf-8")

    trace_path = work / "trace.jsonl"
    trace_rows = load_trace(trace_path) if trace_path.exists() else []
    # When persisting, vvp already wrote trace.jsonl inside run_dir; only copy
    # when the working directory was a separate temporary directory.
    if persist and trace_path.exists() and work.resolve() != run_dir.resolve():
        shutil.copyfile(trace_path, run_dir / "trace.jsonl")

    tb_pass = "TB_RESULT PASS" in run_log
    tb_fail_line = next((ln for ln in run_log.splitlines() if "TB_RESULT" in ln), "")
    tb_passes = sum(1 for ln in run_log.splitlines() if "TB_CHECK PASS" in ln)
    tb_fails = sum(1 for ln in run_log.splitlines() if "TB_CHECK FAIL" in ln)

    patrol_markers = parse_patrol_markers(run_log) if scenario == "patrol" else []
    analysis = analyze(trace_rows, scenario, patrol_cfg=patrol_cfg) if trace_rows else None
    py_ok = all_passed(analysis) if analysis else False

    report = {
        "ok": sim.returncode == 0 and tb_pass and py_ok,
        "scenario": scenario,
        "scenario_id": scen_id,
        "elapsed_seconds": round(elapsed, 3),
        "tb": {
            "result": "PASS" if tb_pass else "FAIL",
            "summary": tb_fail_line.strip(),
            "checks_pass": tb_passes,
            "checks_fail": tb_fails,
            "stdout_tail": _tail(run_log, 80),
        },
        "python_checks": [c.to_dict() for c in analysis.checks] if analysis else [],
        "events": {
            "read_requests": analysis.read_requests if analysis else [],
            "maintenance_requests": analysis.maintenance_requests if analysis else [],
            "read_values": analysis.read_values if analysis else [],
            "write_receipts": analysis.write_receipts if analysis else [],
            "ram_accesses": analysis.ram_accesses if analysis else [],
            "final_ram": [
                {"ch": ch, "word": f"{word:04X}",
                 "hi": (word >> 8) & 0xFF, "lo": word & 0xFF}
                for ch, word in sorted((analysis.final_mem if analysis else preset_mem()).items())
            ],
            "hold_window": analysis.hold_window if analysis else None,
        },
        # Structured patrol verdict; the per-cycle alarm mask / scan state is
        # in every cycle_trace row (palm/penr/pst/pch/pbad/pmx/pinj), and the
        # actual read values / receipts are in events above.
        "patrol": (analysis.patrol if analysis and analysis.patrol else None),
        "patrol_request": patrol_cfg,
        "patrol_tb_markers": patrol_markers,
        "cycle_trace": trace_rows,
        "cycle_count": len(trace_rows),
        "artifacts": {
            "run_dir": str(run_dir),
            "trace": str(run_dir / "trace.jsonl"),
            "compile_log": str(run_dir / "compile.log"),
            "run_log": str(run_dir / "run.log"),
        },
        "toolchain": {
            "iverilog": tool_version("iverilog"),
            "vvp": tool_version("vvp"),
        },
    }
    (run_dir / "report.json").write_text(
        json_dumps(report), encoding="utf-8")
    return report


def preset_mem() -> dict[int, int]:
    from .trace_model import preset_mem as _pm
    return _pm()


def json_dumps(obj: Any) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False, indent=2, default=str)
