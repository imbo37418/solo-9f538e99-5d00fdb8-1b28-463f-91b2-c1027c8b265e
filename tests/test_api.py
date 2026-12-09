#!/usr/bin/env python3
"""
test_api.py -- end-to-end self-test of the FastAPI service in-process.

It exercises /api/health, /api/preset, POST /api/sim/run for every scenario
(real Icarus runs) and POST /api/synth/run (real Yosys run + latch audit).

Run with the EDA tools on PATH, e.g.:
    PATH="$HOME/eda/bin:$PATH" python3 tests/test_api.py
(or with the project venv that has fastapi/httpx installed).
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

client = TestClient(app)
failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {detail}")
    if not cond:
        failures.append(name)


def main() -> int:
    r = client.get("/api/health")
    check("health 200", r.status_code == 200, str(r.status_code))
    h = r.json()
    print("  tools:", h["tools"])
    check("iverilog available", "not found" not in h["tools"]["iverilog"], h["tools"]["iverilog"])
    check("vvp available", "not found" not in h["tools"]["vvp"], h["tools"]["vvp"])
    check("yosys available", "not found" not in h["tools"]["yosys"], h["tools"]["yosys"])
    check("rtl files present", all(h["files_present"].values()), str(h["files_present"]))

    r = client.get("/api/preset")
    check("preset 200", r.status_code == 200)
    p = r.json()
    check("preset has 8 channels", len(p["channels"]) == 8)
    check("preset first word", p["channels"][0]["word"] == "320A")
    check("scenario catalog", {s["id"] for s in p["scenarios"]}
          == {"full", "same_addr", "reject", "pause", "stream", "stress"})

    for scen in ["same_addr", "reject", "pause", "stream", "stress", "full"]:
        r = client.post("/api/sim/run", json={"scenario": scen, "timeout": 180})
        check(f"sim {scen} http 200", r.status_code == 200, f"status={r.status_code}")
        rep = r.json()
        check(f"sim {scen} ok", rep.get("ok") is True,
              f"tb={rep.get('tb', {}).get('result')} "
              f"py={sum(1 for c in rep.get('python_checks', []) if c['passed'])}"
              f"/{len(rep.get('python_checks', []))} cycles={rep.get('cycle_count')}")
        failed_checks = [c["name"] for c in rep.get("python_checks", []) if not c["passed"]]
        check(f"sim {scen} python checks all pass", not failed_checks, str(failed_checks))
        ev = rep.get("events", {})
        check(f"sim {scen} has cycle trace", rep.get("cycle_count", 0) > 10,
              f"cycles={rep.get('cycle_count')}")
        check(f"sim {scen} event sections",
              all(k in ev for k in ("read_requests", "maintenance_requests",
                                    "read_values", "write_receipts", "ram_accesses")))
        check(f"sim {scen} artifacts persisted",
              Path(rep["artifacts"]["trace"]).exists(), rep["artifacts"]["trace"])

    # Spot-check the headline demonstration payloads from the full run.
    r = client.post("/api/sim/run", json={"scenario": "full"})
    full = r.json()
    rv = full["events"]["read_values"]
    check("full headline read sequence",
          [x["data_hex"] for x in rv[:5]] == ["2211", "3205", "5014", "6400", "1905"],
          str([x["data_hex"] for x in rv[:5]]))
    receipts = full["events"]["write_receipts"]
    rejects = [x for x in receipts if not x["ok"]]
    check("full exactly two deliberate rejects", len(rejects) == 2,
          str([(x["addr"], x["value_hex"]) for x in rejects]))
    hw = full["events"]["hold_window"]
    check("full hold window reported", hw is not None and hw["data_hex"] == "1905"
          and hw["hold_cycles"] >= 5, str(hw))

    r = client.post("/api/synth/run", json={"timeout": 300})
    check("synth http 200", r.status_code == 200, str(r.status_code))
    s = r.json()
    check("synth ok", s.get("ok") is True,
          f"rc={s.get('returncode')} latches={s.get('latch_audit', {}).get('latch_cell_instances')} "
          f"warn={s.get('latch_audit', {}).get('latch_warnings')}")
    check("synth zero dlatch cells",
          s.get("latch_audit", {}).get("latch_cell_instances") == 0)
    check("synth produced netlist", Path(s.get("netlist", "")).exists())
    check("synth stats has flops",
          sum(v for k, v in s.get("statistics", {}).get("cells", {}).items() if "DFF" in k) > 0)

    r = client.get("/api/synth/last")
    check("synth last cached", r.status_code == 200 and r.json().get("ok") is True)

    print()
    if failures:
        print(f"API TESTS RESULT FAIL ({len(failures)}): {failures}")
        return 1
    print("API TESTS RESULT PASS: all endpoint/key-path checks succeeded")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
