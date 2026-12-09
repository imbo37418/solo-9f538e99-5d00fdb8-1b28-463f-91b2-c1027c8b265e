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
          == {"full", "same_addr", "reject", "pause", "stream", "stress", "patrol"})
    patrol_cat = next(s for s in p["scenarios"] if s["id"] == "patrol")
    check("patrol catalog documents fault params",
          "flip_channel" in patrol_cat["description"] and "96" in patrol_cat["description"])

    for scen in ["same_addr", "reject", "pause", "stream", "stress", "patrol", "full"]:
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

    # ---- Patrol scenario with explicit flat fault parameters --------------
    r = client.post("/api/sim/run", json={
        "scenario": "patrol",
        "flip_channel": 7, "flip_bit": 15, "flip_cycle": 31, "timeout": 180,
    })
    check("patrol param http 200", r.status_code == 200, str(r.status_code))
    pat = r.json()
    check("patrol param ok", pat.get("ok") is True,
          f"tb={pat.get('tb', {}).get('result')} "
          f"fails={[c['name'] for c in pat.get('python_checks', []) if not c['passed']]}")
    prow = pat.get("patrol") or {}
    check("patrol request echoed", pat.get("patrol_request") ==
          {"channel": 7, "bit": 15, "cycle": 31}, str(pat.get("patrol_request")))
    fa = prow.get("first_alarm") or {}
    check("patrol reports correct channel in time",
          fa.get("channel") == 7 and fa.get("within_limit") is True
          and (fa.get("latency_cycles") is not None and fa["latency_cycles"] <= 96),
          str(fa))
    check("patrol no false alarms", prow.get("no_false_alarms") is True
          and prow.get("ever_alarm_mask") == 0x80, str(prow.get("ever_alarm_mask")))
    st = prow.get("stream") or {}
    check("patrol stream >=10 correct each side",
          st.get("ch0_reads_correct", 0) >= 10 and st.get("ch1_updates_accepted", 0) >= 10,
          str(st))
    flow = prow.get("faulty_flow") or {}
    ss = flow.get("single_side_update") or {}
    rc = flow.get("recalibration") or {}
    # ch7 calibrated C846; flipping bit 15 (hi MSB) yields 4846 and the reject
    # receipt carries that corrupted original pair; ch7 recal = lo=27(1B) hi=193(C1).
    check("patrol single-side update rejected with corrupted word",
          flow.get("single_side_rejected") is True and ss.get("ok") is False
          and ss.get("addr") == 7 and ss.get("value_hex") == "4846",
          f"single={ss} injected={prow.get('injected_word')}")
    check("patrol full-pair recal accepted and clears alarm",
          flow.get("recalibration_pair_hex") == "C11B"
          and rc.get("ok") is True and rc.get("addr") == 7
          and flow.get("alarm_cleared") is True,
          f"recal={rc} flow={flow}")
    # Every cycle row carries the per-cycle alarm mask / patrol state.
    rows = pat.get("cycle_trace") or []
    check("patrol cycle trace has palm fields",
          bool(rows) and all("palm" in row and "pst" in row and "pinj" in row for row in rows[-50:]),
          f"cycles={len(rows)}")
    alarm_rows = [row["c"] for row in rows if int(row.get("palm") or 0) & 0x80]
    check("patrol per-cycle alarm rows exist for ch7", bool(alarm_rows),
          f"alarm cycle rows={alarm_rows[:5]}...{alarm_rows[-3:] if alarm_rows else []}")
    # The returned read values / receipts sections contain the faulty flow.
    rcv_addrs = {(x["addr"], x["ok"], x["value_hex"]) for x in pat["events"]["write_receipts"]}
    check("patrol events include reject + recal receipts",
          (7, False, "4846") in rcv_addrs and (7, True, "C11B") in rcv_addrs,
          str(sorted(rcv_addrs)))

    # Nested fault object + alias scenario name must also work.
    r = client.post("/api/sim/run", json={
        "scenario": "inspection",
        "fault": {"channel": 3, "bit": 4, "cycle": 12},
    })
    pat2 = r.json()
    check("patrol nested fault + alias ok", r.status_code == 200 and pat2.get("ok") is True,
          f"status={r.status_code} ok={pat2.get('ok')} "
          f"fails={[c['name'] for c in pat2.get('python_checks', []) if not c['passed']]}")
    prow2 = pat2.get("patrol") or {}
    check("patrol nested params applied",
          (prow2.get("first_alarm") or {}).get("channel") == 3
          and (prow2.get("first_alarm") or {}).get("within_limit") is True
          and prow2.get("ever_alarm_mask") == 0x08,
          str(prow2.get("first_alarm")))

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
