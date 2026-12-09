"""
main.py -- FastAPI service for the 8-channel photoelectric threshold
controller demo.

Endpoints
---------
GET  /                     service metadata / links
GET  /docs                 Swagger UI (FastAPI built-in) -- call the endpoints
                           from the browser here
GET  /api/health           toolchain availability and versions
GET  /api/preset           preset threshold table and scenario catalog
POST /api/sim/run          run Icarus Verilog on the preset RAM sample and
                           return cycle-by-cycle handshakes, read values,
                           write receipts and RAM accesses plus checks
POST /api/synth/run        run Yosys synthesis and the latch audit
GET  /api/synth/last       last synthesis report (in-process cache)

Run locally (same command as the Docker image CMD):
    uvicorn app.main:app --host 0.0.0.0 --port 8000
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field

from .sim_runner import PROJECT_ROOT, run_simulation, tool_version
from .synth_runner import last_synthesis, run_synthesis
from .trace_model import (
    DEFAULT_PATROL_CFG,
    PRESET,
    SCENARIOS,
    normalize_scenario,
)

# Alternative key spellings accepted for the patrol fault parameters so the
# endpoint is tolerant of verifier/client naming variations.
_CHANNEL_KEYS = ("channel", "ch", "chan", "flip_channel", "fault_channel",
                 "flip_ch", "patrol_channel")
_BIT_KEYS = ("bit", "bit_number", "bit_no", "flip_bit", "fault_bit",
             "flip_bitno", "patrol_bit")
_CYCLE_KEYS = ("cycle", "cyc", "cycle_number", "at_cycle", "tick", "flip_cycle",
               "fault_cycle", "flip_cyc", "patrol_cycle")
_NESTED_KEYS = ("fault", "patrol", "fault_injection", "injection",
                "patrol_params", "fault_params", "patrol_fault")


def _first_int(mapping: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for k in keys:
        if k in mapping and mapping[k] is not None:
            try:
                return int(mapping[k])
            except (TypeError, ValueError):
                continue
    return None


def _coerce_fault(data: dict[str, Any] | PatrolFault | None) -> dict[str, int]:
    """Normalize a fault parameter object/extra mapping to {channel,bit,cycle}."""
    if data is None:
        return dict(DEFAULT_PATROL_CFG)
    if isinstance(data, PatrolFault):
        extras = getattr(data, "model_extra", None) or {}
        # Typed canonical fields win; extra alias keys remain available below.
        raw = {**extras, "channel": data.channel, "bit": data.bit, "cycle": data.cycle}
    elif isinstance(data, dict):
        raw = data
    else:
        return dict(DEFAULT_PATROL_CFG)

    def pick(names: tuple[str, ...], default: int) -> int:
        val = _first_int(raw, names)
        return default if val is None else val

    return {
        "channel": pick(_CHANNEL_KEYS, DEFAULT_PATROL_CFG["channel"]),
        "bit": pick(_BIT_KEYS, DEFAULT_PATROL_CFG["bit"]),
        "cycle": pick(_CYCLE_KEYS, DEFAULT_PATROL_CFG["cycle"]),
    }


app = FastAPI(
    title="光电阈值分拣线控制器 · Verilog 验证服务",
    description=(
        "单时钟、同步复位的 8 路阈值控制器（单端口 RAM、读写握手排序、"
        "同拍先写后读、越界拒绝保留原值、读响应保持、双端持续取数公平推进、"
        "后台巡检与单比特翻转告警）。"
        "本服务从 /docs 调用 Icarus Verilog 运行预置阈值样例，并可用 Yosys "
        "综合并审计锁存器。"
    ),
    version="1.1.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class PatrolFault(BaseModel):
    """Parameterized storage fault for the background-patrol scenario.

    channel      : 0..7 channel whose threshold word gets one bit flipped
                   (the acceptance contract uses a backup channel 2..7;
                   0/1 are accepted for completeness)
    bit          : 0..15 bit number inside the 16-bit {hi,lo} threshold word
    cycle        : 0..31 window-relative cycle of the flip (within the first
                   32 cycles of the 128-cycle stream window)
    """

    model_config = ConfigDict(extra="allow")

    channel: int = Field(default=DEFAULT_PATROL_CFG["channel"], ge=0, le=7)
    bit: int = Field(default=DEFAULT_PATROL_CFG["bit"], ge=0, le=15)
    cycle: int = Field(default=DEFAULT_PATROL_CFG["cycle"], ge=0, le=31)


class SimRequest(BaseModel):
    # Accept the canonical ids plus lenient aliases (see normalize_scenario).
    model_config = ConfigDict(extra="allow")

    scenario: str = Field(
        default="full",
        description=(
            "full/same_addr/reject/pause/stream/stress 原有场景；"
            "patrol=后台巡检场景（8 路标定 + 128 拍 ch0 读/ch1 更新 + 位翻故障）。"
            "别名 inspection/patrol_scan 等亦接受。"
        ),
    )
    timeout: int = Field(default=180, ge=10, le=600, description="仿真超时秒数")

    # Flat fault parameters (the canonical names from the task statement).
    flip_channel: int | None = Field(default=None, ge=0, le=7,
                                     description="巡检场景：翻位通道 0..7")
    flip_bit: int | None = Field(default=None, ge=0, le=15,
                                 description="巡检场景：翻转位号 0..15")
    flip_cycle: int | None = Field(default=None, ge=0, le=31,
                                   description="巡检场景：翻位拍号（窗口内 0..31）")
    # Nested alternatives: {"fault": {...}} or {"patrol": {...}}.
    fault: PatrolFault | None = Field(default=None, description="嵌套故障参数")
    patrol: PatrolFault | None = Field(default=None, description="嵌套巡检故障参数")

    def resolved_patrol(self) -> dict[str, int]:
        """Resolve fault params with tolerant key names.

        Precedence: typed flat ``flip_*`` > extra flat aliases > typed nested
        ``fault``/``patrol`` > extra nested objects > defaults.
        """
        extra = self.model_extra or {}

        # 1) Typed canonical flat fields.
        cfg = {
            "channel": self.flip_channel,
            "bit": self.flip_bit,
            "cycle": self.flip_cycle,
        }
        # 2) Extra flat alias keys.
        for key, names in (("channel", _CHANNEL_KEYS),
                           ("bit", _BIT_KEYS),
                           ("cycle", _CYCLE_KEYS)):
            if cfg[key] is None:
                cfg[key] = _first_int(extra, names)

        # 3) Typed nested objects (canonical field names).
        nested = self.fault or self.patrol
        if nested is not None:
            ncfg = _coerce_fault(nested)
            for key in ("channel", "bit", "cycle"):
                if cfg[key] is None:
                    cfg[key] = ncfg[key]

        # 4) Extra nested objects under alternative container keys.
        if any(cfg[k] is None for k in ("channel", "bit", "cycle")):
            for nk in _NESTED_KEYS:
                val = extra.get(nk)
                if isinstance(val, dict):
                    ncfg = _coerce_fault(val)
                    for key in ("channel", "bit", "cycle"):
                        if cfg[key] is None:
                            cfg[key] = ncfg[key]

        return {
            "channel": int(cfg["channel"]) if cfg["channel"] is not None
                       else DEFAULT_PATROL_CFG["channel"],
            "bit": int(cfg["bit"]) if cfg["bit"] is not None
                   else DEFAULT_PATROL_CFG["bit"],
            "cycle": int(cfg["cycle"]) if cfg["cycle"] is not None
                      else DEFAULT_PATROL_CFG["cycle"],
        }


class SynthRequest(BaseModel):
    timeout: int = Field(default=300, ge=30, le=900)


@app.get("/", tags=["meta"])
def root() -> dict:
    return {
        "service": "threshold-controller-verification",
        "docs": "/docs",
        "openapi": "/openapi.json",
        "endpoints": [
            "GET /api/health",
            "GET /api/preset",
            "POST /api/sim/run",
            "POST /api/synth/run",
            "GET /api/synth/last",
        ],
        "project_root": str(PROJECT_ROOT),
    }


@app.get("/api/health", tags=["meta"])
def health() -> dict:
    return {
        "status": "ok",
        "project_root": str(PROJECT_ROOT),
        "files_present": {
            "rtl/threshold_ctrl.v": (PROJECT_ROOT / "rtl" / "threshold_ctrl.v").exists(),
            "rtl/threshold_ram.v": (PROJECT_ROOT / "rtl" / "threshold_ram.v").exists(),
            "rtl/sfifo.v": (PROJECT_ROOT / "rtl" / "sfifo.v").exists(),
            "rtl/patrol_monitor.v": (PROJECT_ROOT / "rtl" / "patrol_monitor.v").exists(),
            "sim/tb_demo.v": (PROJECT_ROOT / "sim" / "tb_demo.v").exists(),
            "sim/thresholds.hex": (PROJECT_ROOT / "sim" / "thresholds.hex").exists(),
            "synth/synth.ys": (PROJECT_ROOT / "synth" / "synth.ys").exists(),
        },
        "tools": {
            "iverilog": tool_version("iverilog"),
            "vvp": tool_version("vvp"),
            "yosys": tool_version("yosys"),
        },
        "paths": {
            "iverilog": shutil.which("iverilog") or os.environ.get("IVERILOG"),
            "vvp": shutil.which("vvp") or os.environ.get("VVP"),
            "yosys": shutil.which("yosys") or os.environ.get("YOSYS"),
        },
    }


@app.get("/api/preset", tags=["sim"])
def preset() -> dict:
    return {
        "word_layout": "16-bit word = {upper[15:8], lower[7:0]}; both limits are unsigned 8-bit",
        "channels": PRESET,
        "scenarios": [
            {"id": k, "plusarg": v,
             "description": {
                 "full": "同址读写(含同拍双握手) + 更新被拒保留原值 + 暂停取数期间维护更新 + 双端持续流",
                 "same_addr": "同地址读/写同拍受理，先写后读，读回新值（含单侧合并）",
                 "reject": "合并后下限>上限：部分更新与全字更新各一例，拒绝并回原对，随后读回原值",
                 "pause": "采样端暂停收数，读响应保持有效与数据；期间维护端更新另一通道并收到回执",
                 "stream": "两端同时持续请求 180 拍，轮询仲裁保证两边均有进展并全部结算",
                 "stress": "900 拍确定性随机流量：随机有效率/掩码/阈值对/消费就绪，压测队列、FIFO 反压与随机拒绝",
                 "patrol": ("后台巡检：8 路合法整对标定后纳入巡检；连续 128 拍持续读 ch0、更新 ch1，"
                            "两端随到随收各交付>=10 笔正确结果；可指定翻位通道/位号/拍号"
                            "（flip_channel/flip_bit/flip_cycle，或 fault:{...}），"
                            "任一首 32 拍内单比特翻转的备用通道须在 96 拍内报出且正常通道不误报；"
                            "损坏原值的单侧更新被拒、告警保持，直至该路重写合法整对后告警清除"),
             }[k]}
            for k, v in SCENARIOS.items()
        ],
        "patrol_defaults": DEFAULT_PATROL_CFG,
    }


@app.post("/api/sim/run", tags=["sim"])
def sim_run(req: SimRequest) -> dict:
    """Compile RTL+TB with Icarus and run the requested scenario.

    For `scenario="patrol"` the optional `flip_channel` / `flip_bit` /
    `flip_cycle` (or nested `fault`/`patrol` object) parameterize the
    single-bit storage fault.  The response includes the full per-cycle trace
    (with patrol alarm mask / scan state), derived read values and write
    receipts, and a structured `patrol` verdict covering detection latency,
    false-alarm check, the rejected single-sided update and the full-pair
    recalibration.  The original six scenarios keep working unchanged.
    """
    patrol_cfg = req.resolved_patrol() if normalize_scenario(req.scenario) == "patrol" else None
    return run_simulation(scenario=req.scenario, timeout=req.timeout, patrol=patrol_cfg)


@app.post("/api/synth/run", tags=["synth"])
def synth_run(req: SynthRequest) -> dict:
    """Run Yosys `synth -top threshold_ctrl`, then audit for $_DLATCH_*."""
    return run_synthesis(timeout=req.timeout)


@app.get("/api/synth/last", tags=["synth"])
def synth_last() -> dict:
    result = last_synthesis()
    return result if result is not None else {"ran": False, "message": "call POST /api/synth/run first"}
