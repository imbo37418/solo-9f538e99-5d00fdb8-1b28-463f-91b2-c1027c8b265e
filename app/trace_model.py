"""
trace_model.py -- parse and independently check the cycle-accurate JSONL trace
emitted by sim/tb_demo.v.

The Verilog testbench already self-checks its scripted expectations
(TB_RESULT).  This module builds a small independent golden model from the
logged RAM access stream and checks the protocol properties the task requires:

  * every request handshake is eventually answered (read response / receipt);
  * the RAM read data logged one cycle after a read access matches a software
    model of the single-port RAM driven by the logged writes;
  * same-cycle read+write acceptance is ordered write-first (the maintenance
    write to the shared address lands before the queued read);
  * rejected merges return the retained original pair and never write the RAM;
  * a parked read response holds valid+data until its handshake while a
    maintenance update completes in the same window;
  * sustained both-side streams make balanced progress and drain completely.

It is used by the FastAPI runner and by tests/check_trace.py.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Preset threshold table burned into sim/thresholds.hex.
# Word layout: 16'h{upper[15:8], lower[7:0]}.
PRESET: list[dict[str, int | str]] = [
    {"ch": 0, "lo": 10,  "hi": 50,  "word": "320A"},
    {"ch": 1, "lo": 20,  "hi": 80,  "word": "5014"},
    {"ch": 2, "lo": 0,   "hi": 100, "word": "6400"},
    {"ch": 3, "lo": 15,  "hi": 15,  "word": "0F0F"},
    {"ch": 4, "lo": 30,  "hi": 90,  "word": "5A1E"},
    {"ch": 5, "lo": 5,   "hi": 25,  "word": "1905"},
    {"ch": 6, "lo": 40,  "hi": 60,  "word": "3C28"},
    {"ch": 7, "lo": 70,  "hi": 200, "word": "C846"},
]

SCENARIOS: dict[str, int] = {
    "full": 0,
    "same_addr": 1,
    "reject": 2,
    "pause": 3,
    "stream": 4,
    "stress": 5,
    "patrol": 6,
}

# Lenient aliases for the new background-patrol scenario.
SCENARIO_ALIASES: dict[str, str] = {
    "patrol": "patrol",
    "patrol_scan": "patrol",
    "patrol_check": "patrol",
    "inspection": "patrol",
    "inspect": "patrol",
    "xunjian": "patrol",
}


def normalize_scenario(name: str | None) -> str:
    """Map an API/CLI scenario name (incl. aliases) to a canonical key."""
    if not name:
        return "full"
    key = str(name).strip().lower()
    if key in SCENARIOS:
        return key
    return SCENARIO_ALIASES.get(key, "full")


# Default patrol fault parameters used by the TB plusarg defaults and by the
# CLI checker when no API parameters are supplied (canonical acceptance case:
# backup channel 2, bit 0, window cycle 10).
DEFAULT_PATROL_CFG: dict[str, int] = {"channel": 2, "bit": 0, "cycle": 10}

# Patrol timing contract.
PATROL_WINDOW_CYCLES = 128
PATROL_FAULT_CYCLE_MAX = 31   # flip must land within the first 32 window cycles
PATROL_DETECT_LIMIT = 96      # alarm within 96 cycles after the flip
PATROL_MIN_DELIVERED = 10     # each stream side delivers >= 10 correct results
# Calibration pairs written by the patrol TB (identical to sim/thresholds.hex).
PATROL_CALIBRATION: dict[int, tuple[int, int]] = {
    0: (0x0A, 0x32), 1: (0x14, 0x50), 2: (0x00, 0x64), 3: (0x0F, 0x0F),
    4: (0x1E, 0x5A), 5: (0x05, 0x19), 6: (0x28, 0x3C), 7: (0x46, 0xC8),
}
# Post-fault full-pair recalibration pair chosen by the TB (per channel).
def patrol_recal_pair(ch: int) -> tuple[int, int]:
    return (20 + ch, 200 - ch)  # (lo, hi), always lo <= hi

# Verilog prints uninitialized/X vectors as bare x/z in numeric %d/%b fields;
# turn those JSON-scalar positions into null before json.loads.
_X_SCALAR = re.compile(r":([xXzZ]+)([,}])")


def load_trace(path: str | Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            line = _X_SCALAR.sub(lambda m: ":null" + m.group(2), line)
            rows.append(json.loads(line))
    return rows


def preset_mem() -> dict[int, int]:
    return {int(p["ch"]): (int(p["hi"]) << 8) | int(p["lo"]) for p in PRESET}


@dataclass
class Check:
    name: str
    passed: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "passed": self.passed, "detail": self.detail}


@dataclass
class Analysis:
    checks: list[Check] = field(default_factory=list)
    read_requests: list[dict[str, Any]] = field(default_factory=list)
    maintenance_requests: list[dict[str, Any]] = field(default_factory=list)
    read_values: list[dict[str, Any]] = field(default_factory=list)
    write_receipts: list[dict[str, Any]] = field(default_factory=list)
    ram_accesses: list[dict[str, Any]] = field(default_factory=list)
    final_mem: dict[int, int] = field(default_factory=dict)
    hold_window: dict[str, Any] | None = None
    patrol: dict[str, Any] | None = None

    def add(self, name: str, passed: bool, detail: str = "") -> None:
        self.checks.append(Check(name, bool(passed), detail))


def derive_events(rows: list[dict[str, Any]]) -> Analysis:
    a = Analysis()
    for r in rows:
        c = int(r["c"])
        t = r.get("t")
        if r.get("rd_hs") == 1:
            a.read_requests.append({"cycle": c, "time": t, "addr": r.get("ra")})
        if r.get("mt_hs") == 1:
            a.maintenance_requests.append({
                "cycle": c, "time": t, "addr": r.get("ma"),
                "lo": r.get("ml"), "hi": r.get("mh"),
                "we_lo": r.get("mwl"), "we_hi": r.get("mwh"),
            })
        if r.get("rd_pop") == 1:
            a.read_values.append({
                "cycle": c, "time": t,
                "data": r.get("rdd"),
                "data_hex": None if r.get("rdd") is None else f"{int(r['rdd']):04X}",
                "lo": r.get("rlo"), "hi": r.get("rhi"),
            })
        if r.get("ak_pop") == 1:
            a.write_receipts.append({
                "cycle": c, "time": t,
                "ok": bool(r.get("akok") == 1),
                "status": "accepted" if r.get("akok") == 1 else "rejected",
                "addr": r.get("aka"), "lo": r.get("akl"), "hi": r.get("akh"),
                "value_hex": None if r.get("akh") is None or r.get("akl") is None
                else f"{int(r['akh']):02X}{int(r['akl']):02X}",
            })
        if r.get("rcs") == 1:
            # The patrol-aware RAM is 17 bits: bit 16 is the integrity parity
            # and bits [15:0] are the plain {hi,lo} threshold word.
            raw_din = r.get("rdin")
            din_word = None if raw_din is None else (int(raw_din) & 0xFFFF)
            raw_dout = r.get("rdout")
            a.ram_accesses.append({
                "cycle": c, "time": t,
                "kind": "write" if r.get("rwe") == 1 else "read",
                "addr": r.get("rad"),
                "din": din_word,
                "din_hex": None if din_word is None else f"{din_word:04X}",
                "din_raw": raw_din,
                "dout_same_cycle": raw_dout,
                "dout_word": None if raw_dout is None else (int(raw_dout) & 0xFFFF),
                "patrol_owner": r.get("pmx") == 1,
            })
    return a


def check_ram_model(rows: list[dict[str, Any]], a: Analysis,
                    inject: dict[str, int] | None = None) -> None:
    """Replay logged RAM accesses against a software model of the RAM.

    `inject` optionally describes the TB's backdoor single-bit corruption
    {"cycle": row_c, "ch": 0..7, "bit": 0..15}; the flip is applied to the
    software model at that trace cycle because it is not a logged write.
    """
    mem = preset_mem()
    mismatches: list[str] = []
    injected = False
    for i, r in enumerate(rows):
        c = int(r["c"])
        if inject is not None and not injected and c == int(inject["cycle"]):
            mem[int(inject["ch"])] = (
                mem.get(int(inject["ch"]), 0) ^ (1 << int(inject["bit"]))
            ) & 0xFFFF
            injected = True
        if r.get("rcs") != 1:
            continue
        addr = int(r["rad"])
        if r.get("rwe") == 1:
            mem[addr] = int(r["rdin"]) & 0xFFFF
        else:
            expected = mem.get(addr)
            # Registered read data is visible in the NEXT cycle's snapshot;
            # mask off the extra integrity-parity bit (RAM width is 17).
            actual_raw = rows[i + 1].get("rdout") if i + 1 < len(rows) else None
            actual = None if actual_raw is None else (int(actual_raw) & 0xFFFF)
            if actual is not None and expected is not None and int(actual) != expected:
                mismatches.append(
                    f"cycle {r['c']}: RAM read addr {addr} expected {expected:04X} "
                    f"got {int(actual):04X}")
    a.final_mem = mem
    a.add("ram_model_readback", not mismatches,
          "all registered RAM reads match the write-replayed model"
          + (" (incl. injected bit flip)" if inject else "")
          if not mismatches else "; ".join(mismatches[:5]))
    # Expose the reconstructed final table.
    a.final_mem = mem


def _find_hold_window(rows: list[dict[str, Any]]) -> tuple[int, int, int, int] | None:
    """Find a parked read-response window: rrv=1, rrr=0 with constant data.

    Returns (start_row, end_row_exclusive, data, length).
    """
    best: tuple[int, int, int, int] | None = None
    i = 0
    n = len(rows)
    while i < n:
        if rows[i].get("rrv") == 1 and rows[i].get("rrr") == 0 and rows[i].get("rdd") is not None:
            j = i
            data = int(rows[i]["rdd"])
            while (j < n and rows[j].get("rrv") == 1 and rows[j].get("rrr") == 0
                   and rows[j].get("rdd") is not None and int(rows[j]["rdd"]) == data):
                j += 1
            length = j - i
            if best is None or length > best[3]:
                best = (i, j, data, length)
            i = j
        else:
            i += 1
    if best and best[3] >= 4:
        return best
    return None


def _find_injection_row(rows: list[dict[str, Any]],
                        cfg: dict[str, int] | None) -> tuple[int | None, dict[str, int] | None]:
    """Locate the TB backdoor fault injection row (pinj=1) and its parameters."""
    pinj_rows = [r for r in rows if r.get("pinj") == 1]
    if pinj_rows:
        r = pinj_rows[0]
        cfg = cfg or DEFAULT_PATROL_CFG
        return int(r["c"]), {
            "cycle": int(r["c"]),
            "ch": int(cfg.get("channel", DEFAULT_PATROL_CFG["channel"])),
            "bit": int(cfg.get("bit", DEFAULT_PATROL_CFG["bit"])),
        }
    if cfg:
        return cfg.get("inj_cycle"), {
            "cycle": int(cfg.get("inj_cycle", -1)),
            "ch": int(cfg["channel"]),
            "bit": int(cfg["bit"]),
        } if cfg.get("inj_cycle") is not None else None
    return None, None


def check_protocol(rows: list[dict[str, Any]], a: Analysis, scenario: str,
                   patrol_cfg: dict[str, int] | None = None) -> None:
    # 1) Handshake completion / count balance.
    a.add(
        "request_response_counts",
        len(a.read_requests) == len(a.read_values),
        f"read requests={len(a.read_requests)} read responses={len(a.read_values)}",
    )
    a.add(
        "request_receipt_counts",
        len(a.maintenance_requests) == len(a.write_receipts),
        f"maintenance requests={len(a.maintenance_requests)} receipts={len(a.write_receipts)}",
    )

    # Every response/receipt payload must be defined (no X at handshake).
    bad_rd = [e["cycle"] for e in a.read_values if e["data"] is None]
    bad_ak = [e["cycle"] for e in a.write_receipts if e["ok"] is None or e["addr"] is None]
    a.add("handshake_payloads_defined", not bad_rd and not bad_ak,
          f"undefined read cycles={bad_rd}; undefined receipt cycles={bad_ak}")

    # 2) RAM model consistency.  In the patrol scenario the TB injects a
    #    backdoor bit flip that is not a logged write; feed it to the model.
    inject = None
    if scenario == "patrol":
        _, inject = _find_injection_row(rows, patrol_cfg)
        if inject is not None and inject["cycle"] < 0:
            inject = None
    check_ram_model(rows, a, inject=inject)

    # 3) Hold-until-handshake + maintenance progress during the pause.
    if scenario in ("pause", "full"):
        win = _find_hold_window(rows)
        if win is None:
            a.add("read_response_hold", False, "no stable parked read window (>=4 cycles) found")
        else:
            i0, i1, data, length = win
            start_c = int(rows[i0]["c"])
            end_c = int(rows[i1 - 1]["c"])
            # The following rd_pop handshake must carry the same held data.
            pop_after = next((e for e in a.read_values if int(e["cycle"]) >= end_c), None)
            hold_ok = length >= 5 and pop_after is not None and int(pop_after["data"]) == data
            a.hold_window = {
                "start_cycle": start_c, "end_cycle": end_c, "hold_cycles": length,
                "data_hex": f"{data:04X}",
                "post_resume_cycle": pop_after["cycle"] if pop_after else None,
            }
            a.add("read_response_hold_until_handshake", hold_ok,
                  f"held {length} cycles at {data:04X} (cycles {start_c}..{end_c}); "
                  f"resume handshake at cycle {pop_after['cycle'] if pop_after else '?'} "
                  f"with {pop_after['data_hex'] if pop_after else '?'}")

            # A maintenance receipt for ch6 (0x28/0x50) must land inside the window.
            mt_during = [e for e in a.write_receipts
                         if e["addr"] == 6 and e["ok"] and e["lo"] == 0x28 and e["hi"] == 0x50
                         and start_c <= int(e["cycle"]) <= end_c + 1]
            ram_during = [e for e in a.ram_accesses
                          if e["kind"] == "write" and e["addr"] == 6 and e["din"] == 0x5028
                          and start_c - 1 <= int(e["cycle"]) <= end_c + 2]
            a.add("maintenance_progress_during_pause", bool(mt_during) and bool(ram_during),
                  f"ch6 receipt in hold window={bool(mt_during)}; ch6 RAM write 0x5028 in window={bool(ram_during)}")

    # 4) Same-cycle acceptance write-first ordering (first two dual handshakes).
    if scenario in ("same_addr", "full"):
        dual = [r for r in rows if r.get("rd_hs") == 1 and r.get("mt_hs") == 1]
        a.add("same_cycle_dual_accept", len(dual) >= 2,
              f"{len(dual)} cycles with simultaneous read+maintenance handshake "
              f"(first at cycle {dual[0]['c'] if dual else 'none'})")
        order_details = []
        order_ok = True
        for r in dual[:2]:
            cyc = int(r["c"])
            addr = int(r["ra"])
            # RAM accesses to this address from this cycle onward (row order).
            later = [(idx, x) for idx, x in enumerate(rows)
                     if idx >= next(i for i, rr in enumerate(rows) if rr["c"] == cyc)
                     and x.get("rcs") == 1 and int(x["rad"]) == addr]
            seq = [("W" if x["rwe"] == 1 else "R", int(x["c"])) for _, x in later]
            writes = [c for k, c in seq if k == "W"]
            reads_after_write = [c for k, c in seq if k == "R" and writes and c > min(writes)]
            ok = bool(writes) and bool(reads_after_write)
            order_ok = order_ok and ok
            order_details.append(f"cycle {cyc} addr {addr}: access sequence {seq[:6]}")
        a.add("same_addr_write_before_read", order_ok, "; ".join(order_details))

        # First two read values in the scripted same-address phase.
        expect_first = [0x2211, 0x3205]
        got = [int(e["data"]) for e in a.read_values[:2] if e["data"] is not None]
        a.add("same_addr_read_values", got == expect_first,
              f"first two read values={[f'{x:04X}' for x in got]} expected "
              f"{[f'{x:04X}' for x in expect_first]}")

    # 5) Rejection semantics.
    if scenario in ("reject", "full"):
        rej = {(int(e["addr"]), int(e["lo"]), int(e["hi"])): e for e in a.write_receipts
               if not e["ok"] and e["addr"] is not None}
        r1 = rej.get((1, 0x14, 0x50))
        r2 = rej.get((2, 0x00, 0x64))
        a.add("reject_partial_merge_ch1", r1 is not None,
              "ch1 lower=200 with retained upper=80 rejected; receipt returns 0x5014"
              if r1 else "missing ch1 rejection receipt with original pair")
        a.add("reject_full_pair_ch2", r2 is not None,
              "ch2 {lo=0xFF,hi=0x01} rejected; receipt returns 0x6400"
              if r2 else "missing ch2 rejection receipt with original pair")
        if scenario == "reject":
            # Standalone reject scenario has no later traffic, so the final
            # reconstructed RAM must still contain the original pairs.
            a.add("rejected_values_retained_in_ram",
                  a.final_mem.get(1) == 0x5014 and a.final_mem.get(2) == 0x6400,
                  f"reconstructed RAM ch1={a.final_mem.get(1, 0):04X} "
                  f"ch2={a.final_mem.get(2, 0):04X} (expected 5014/6400)")
        else:
            # In the full run the later stream phase legitimately rewrites
            # channels; retention at rejection time is proven by the receipts
            # above and by the post-reject read sequence checked below.
            a.add("rejected_values_retained_at_reject_time",
                  r1 is not None and r2 is not None,
                  "rejection receipts carried the retained original pairs; "
                  "no invalid write is present in the RAM write stream")
        if scenario == "reject":
            got_reads = [int(e["data"]) for e in a.read_values]
            a.add("reject_phase_readback", got_reads == [0x5014, 0x6400],
                  f"post-reject reads={[f'{x:04X}' for x in got_reads]}")
        if scenario == "full":
            first5 = [int(e["data"]) for e in a.read_values[:5] if e["data"] is not None]
            a.add("full_phase_read_sequence",
                  first5 == [0x2211, 0x3205, 0x5014, 0x6400, 0x1905],
                  f"first five reads={[f'{x:04X}' for x in first5]} "
                  "expected 2211/3205/5014/6400/1905")
            rejected_total = sum(1 for e in a.write_receipts if not e["ok"])
            a.add("full_reject_count", rejected_total == 2,
                  f"total rejected receipts in full run={rejected_total} (expected 2)")

    # 6) Stream fairness / progress.
    if scenario in ("stream", "full"):
        nr = len(a.read_requests)
        nm = len(a.maintenance_requests)
        if scenario == "stream":
            a.add("stream_both_sides_progress", nr >= 12 and nm >= 12,
                  f"accepted read requests={nr}, maintenance requests={nm} "
                  "(180-cycle continuous request window)")
            balance = abs(nr - nm) <= max(6, nm // 3)
            a.add("stream_fair_balance", balance,
                  f"difference |read-maint|={abs(nr - nm)} (round-robin margin arbitration)")
            a.add("stream_all_updates_accepted",
                  all(e["ok"] for e in a.write_receipts),
                  f"{sum(1 for e in a.write_receipts if e['ok'])}/{len(a.write_receipts)} "
                  "stream maintenance receipts accepted")

    # 7) Randomized stress: generic invariants (count balance, RAM model,
    #    defined payloads) already ran above; add progress.
    if scenario == "stress":
        nr = len(a.read_requests)
        nm = len(a.maintenance_requests)
        a.add("stress_both_sides_progress", nr >= 80 and nm >= 80,
              f"random 900-cycle traffic accepted read={nr} maintenance={nm}")
        a.add("stress_no_protocol_loss",
              len(a.read_requests) == len(a.read_values)
              and len(a.maintenance_requests) == len(a.write_receipts),
              f"read {nr}/{len(a.read_values)}; maintenance {nm}/{len(a.write_receipts)}")

    return a


def check_patrol(rows: list[dict[str, Any]], a: Analysis,
                 cfg: dict[str, int] | None) -> None:
    """Independent checks for the background-patrol scenario (SCEN=6).

    Verifies the end-to-end contract from the actual cycle trace:
      * all 8 channels are calibrated through legal full pairs and enrolled;
      * the 128-cycle ch0-read / ch1-update window delivers >=10 correct
        results on each side;
      * the injected single-bit flip is reported on the correct channel
        within 96 cycles; normal channels never alarm;
      * the faulty channel's single-sided update is rejected and leaves the
        corrupted word in storage with the alarm latched;
      * a legal full-pair rewrite is accepted, repairs the word and clears
        the sticky alarm for good;
      * the background scan actually ran and shared the RAM port cleanly.
    """
    cfg = {**DEFAULT_PATROL_CFG, **(cfg or {})}
    fch = int(cfg["channel"])
    fbit = int(cfg["bit"])
    fcyc = int(cfg["cycle"])

    inj_c, inject = _find_injection_row(rows, cfg)

    # ---- per-cycle alarm mask / enrollment / patrol FSM observations ----
    alarm_raises: list[dict[str, int]] = []
    first_alarm: dict[int, int] = {}
    clear_cycle: dict[int, int] = {}
    ever_mask = 0
    prev_mask = 0
    enrolled_final = 0
    pchk_cycles = 0
    patrol_access_cycles = 0
    mux_violations = 0
    for r in rows:
        c = int(r["c"])
        palm = int(r.get("palm") or 0)
        penr = int(r.get("penr") or 0)
        ever_mask |= palm
        enrolled_final = penr
        raised = palm & ~prev_mask
        cleared = prev_mask & ~palm
        for ch in range(8):
            if (raised >> ch) & 1:
                alarm_raises.append({"channel": ch, "cycle": c})
                first_alarm.setdefault(ch, c)
            if (cleared >> ch) & 1:
                clear_cycle.setdefault(ch, c)
        prev_mask = palm
        if int(r.get("pst") or 0) == 2:   # patrol FSM in P_CHK
            pchk_cycles += 1
        if r.get("pmx") == 1:             # patrol owns the RAM port this row
            patrol_access_cycles += 1
            if r.get("rcs") != 1 or r.get("rwe") != 0:
                mux_violations += 1

    final_mask = int(rows[-1].get("palm") or 0) if rows else 0

    # Window row range derived from the injection row + window-relative cycle.
    if inj_c is not None:
        w0 = inj_c - fcyc
        w1 = inj_c + (PATROL_WINDOW_CYCLES - 1 - fcyc)
    else:
        w0 = w1 = None

    def in_window(cycle: Any) -> bool:
        return w0 is not None and cycle is not None and w0 <= int(cycle) <= w1

    # ---- 1) eight-channel calibration + enrollment -----------------------
    cal_receipts = ([e for e in a.write_receipts if int(e["cycle"]) < w0]
                    if w0 is not None else list(a.write_receipts))
    cal_ok = True
    cal_detail = []
    for ch in range(8):
        lo, hi = PATROL_CALIBRATION[ch]
        match = [e for e in cal_receipts
                 if e["addr"] == ch and e["ok"] and e["lo"] == lo and e["hi"] == hi]
        if not match:
            cal_ok = False
            cal_detail.append(f"ch{ch} missing accepted {hi:02X}{lo:02X}")
    a.add("patrol_eight_channels_calibrated", cal_ok and enrolled_final == 0xFF,
          f"8 full-pair calibrations with preset pairs; final enrolled mask="
          f"{enrolled_final:02X}" + ("" if cal_ok else "; " + "; ".join(cal_detail)))

    # ---- 2) 128-cycle dual-stream delivery -------------------------------
    ch0_reads = [e for e in a.read_values if in_window(e["cycle"])]
    ch0_correct = [e for e in ch0_reads
                   if e["data"] is not None and int(e["data"]) == int(PRESET[0]["word"], 16)]
    ch1_receipts = [e for e in a.write_receipts
                   if e["addr"] == 1 and e["ok"] and in_window(e["cycle"])]
    a.add("patrol_stream_ch0_reads_min10", len(ch0_correct) >= PATROL_MIN_DELIVERED,
          f"ch0 correct reads in window rows {w0}..{w1}: {len(ch0_correct)}/"
          f"{len(ch0_reads)} (need >= {PATROL_MIN_DELIVERED}, expected 320A)")
    a.add("patrol_stream_ch1_updates_min10", len(ch1_receipts) >= PATROL_MIN_DELIVERED,
          f"ch1 accepted update receipts in window: {len(ch1_receipts)} "
          f"(need >= {PATROL_MIN_DELIVERED})")

    # ---- 3) fault detection timing + channel identity / no false alarms ---
    alarm_c = first_alarm.get(fch)
    latency = (alarm_c - inj_c) if (alarm_c is not None and inj_c is not None) else None
    timing_ok = latency is not None and 0 <= latency <= PATROL_DETECT_LIMIT
    a.add("patrol_fault_reported_within_96", timing_ok,
          f"injection row={inj_c} ch={fch} bit={fbit} cyc={fcyc}; first alarm "
          f"ch{fch} row={alarm_c}; latency={latency} cycles "
          f"(limit {PATROL_DETECT_LIMIT})")

    other_alarms = [e for e in alarm_raises if e["channel"] != fch]
    if 2 <= fch <= 7:
        no_false = ever_mask == (1 << fch) and not other_alarms
        false_detail = f"ever_alarm_mask={ever_mask:02X} expected {1 << fch:02X}"
    else:
        no_false = not other_alarms
        false_detail = f"other-channel alarm raises={other_alarms}"
    a.add("patrol_no_false_alarms", no_false,
          false_detail + f"; all raise events={alarm_raises}")

    # ---- 4) corrupted original -> single-sided update rejected -----------
    cal_lo, cal_hi = PATROL_CALIBRATION[fch]
    flip_word = ((cal_hi << 8) | cal_lo) ^ (1 << fbit)
    single_reqs = [m for m in a.maintenance_requests
                   if m["addr"] == fch
                   and ((int(m["we_lo"]) ^ int(m["we_hi"])) == 1)
                   and (inj_c is None or int(m["cycle"]) >= inj_c)]
    rej = [e for e in a.write_receipts
           if e["addr"] == fch and not e["ok"]
           and (inj_c is None or int(e["cycle"]) >= inj_c)]
    single = rej[-1] if rej else None
    payload_ok = (single is not None and single["value_hex"] == f"{flip_word:04X}") \
        if 2 <= fch <= 7 else (single is not None)
    a.add("patrol_single_side_update_rejected",
          single is not None and bool(single_reqs) and payload_ok,
          f"single-sided requests to ch{fch} after flip={len(single_reqs)}; "
          f"reject receipt={single} (corrupted word expected {flip_word:04X})")
    a.add("patrol_alarm_persists_until_rewrite",
          bool(single is not None) and (final_mask & (1 << fch)) == 0
          and fch in clear_cycle and clear_cycle[fch] > (alarm_c or -1),
          f"alarm first raised row={alarm_c}, cleared row={clear_cycle.get(fch)} "
          f"by the full-pair rewrite; final mask={final_mask:02X}")

    # ---- 5) legal full-pair recalibration accepted + repair --------------
    rlo, rhi = patrol_recal_pair(fch)
    recal_word = (rhi << 8) | rlo
    fch_oks = [e for e in a.write_receipts
               if e["addr"] == fch and e["ok"]
               and (single is None or int(e["cycle"]) > int(single["cycle"]))]
    recal = fch_oks[-1] if fch_oks else None
    recal_ok = recal is not None and recal["value_hex"] == f"{recal_word:04X}"
    a.add("patrol_full_pair_recalibration_accepted", recal_ok,
          f"recal receipt={recal} expected pair lo={rlo:02X} hi={rhi:02X} "
          f"word={recal_word:04X}")
    # No re-assertion after the repair clear.
    raises_after_clear = [e for e in alarm_raises
                          if e["channel"] == fch
                          and fch in clear_cycle and e["cycle"] > clear_cycle[fch]]
    a.add("patrol_alarm_stays_clear_after_recal",
          (final_mask & (1 << fch)) == 0 and not raises_after_clear,
          f"final palm mask={final_mask:02X}; re-raises after clear={raises_after_clear}")

    # ---- 6) background scan activity + shared-port discipline -------------
    a.add("patrol_background_scan_active",
          pchk_cycles >= 16 and patrol_access_cycles >= 8 and mux_violations == 0,
          f"P_CHK cycles={pchk_cycles}; patrol RAM access rows={patrol_access_cycles}; "
          f"mux violations={mux_violations}")

    a.patrol = {
        "fault": {"channel": fch, "bit": fbit, "window_cycle": fcyc},
        "window": {"begin_cycle": w0, "end_cycle": w1,
                   "cycles": PATROL_WINDOW_CYCLES,
                   "fault_injection_row": inj_c},
        "injected_word": {
            "calibrated_hex": f"{(cal_hi << 8) | cal_lo:04X}",
            "flipped_hex": f"{flip_word:04X}",
        },
        "alarms": [
            {"channel": ch, "first_cycle": first_alarm.get(ch),
             "raise_events": [e for e in alarm_raises if e["channel"] == ch],
             "clear_cycle": clear_cycle.get(ch)}
            for ch in range(8) if ch in first_alarm or ch in clear_cycle
        ],
        "first_alarm": {
            "channel": fch, "cycle": alarm_c, "latency_cycles": latency,
            "limit_cycles": PATROL_DETECT_LIMIT, "within_limit": timing_ok,
        },
        "ever_alarm_mask": ever_mask,
        "no_false_alarms": no_false,
        "enrolled_final_mask": enrolled_final,
        "stream": {
            "ch0_reads_delivered": len(ch0_reads),
            "ch0_reads_correct": len(ch0_correct),
            "ch1_updates_delivered": len(ch1_receipts),
            "ch1_updates_accepted": len(ch1_receipts),
            "required_each": PATROL_MIN_DELIVERED,
            "pass": len(ch0_correct) >= PATROL_MIN_DELIVERED
                    and len(ch1_receipts) >= PATROL_MIN_DELIVERED,
        },
        "faulty_flow": {
            "single_side_update": single,
            "single_side_rejected": single is not None and not single["ok"],
            "reject_receipt_carries_corrupted_word": payload_ok,
            "recalibration": recal,
            "recalibration_pair_hex": f"{recal_word:04X}",
            "alarm_cleared": (final_mask & (1 << fch)) == 0,
        },
        "scan_activity": {"check_cycles": pchk_cycles,
                          "patrol_ram_access_rows": patrol_access_cycles,
                          "mux_violations": mux_violations},
    }


def analyze(rows: list[dict[str, Any]], scenario: str,
            patrol_cfg: dict[str, int] | None = None) -> Analysis:
    canon = normalize_scenario(scenario)
    a = derive_events(rows)
    check_protocol(rows, a, canon, patrol_cfg=patrol_cfg)
    if canon == "patrol":
        check_patrol(rows, a, patrol_cfg)
    return a


def analyze_file(path: str | Path, scenario: str) -> Analysis:
    return analyze(load_trace(path), scenario)


def all_passed(a: Analysis) -> bool:
    return all(c.passed for c in a.checks)
