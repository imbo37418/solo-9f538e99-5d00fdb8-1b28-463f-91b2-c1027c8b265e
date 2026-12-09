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
from typing import Literal

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from .sim_runner import PROJECT_ROOT, run_simulation, tool_version
from .synth_runner import last_synthesis, run_synthesis
from .trace_model import PRESET, SCENARIOS

app = FastAPI(
    title="光电阈值分拣线控制器 · Verilog 验证服务",
    description=(
        "单时钟、同步复位的 8 路阈值控制器（单端口 RAM、读写握手排序、"
        "同拍先写后读、越界拒绝保留原值、读响应保持、双端持续取数公平推进）。"
        "本服务从 /docs 调用 Icarus Verilog 运行预置阈值样例，并可用 Yosys "
        "综合并审计锁存器。"
    ),
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class SimRequest(BaseModel):
    scenario: Literal["full", "same_addr", "reject", "pause", "stream", "stress"] = Field(
        default="full",
        description="full=完整演示(同址读写+拒绝+暂停+持续流); stress=随机压力自测; 其余为单项场景",
    )
    timeout: int = Field(default=180, ge=10, le=600, description="仿真超时秒数")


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
             }[k]}
            for k, v in SCENARIOS.items()
        ],
    }


@app.post("/api/sim/run", tags=["sim"])
def sim_run(req: SimRequest) -> dict:
    """Compile RTL+TB with Icarus and run the preset-threshold sample.

    Returns the per-cycle trace (`cycle_trace`), derived handshake/read/
    receipt/RAM event lists (`events`), the Verilog TB self-check result and
    the independent Python property checks (`python_checks`).
    """
    return run_simulation(scenario=req.scenario, timeout=req.timeout)


@app.post("/api/synth/run", tags=["synth"])
def synth_run(req: SynthRequest) -> dict:
    """Run Yosys `synth -top threshold_ctrl`, then audit for $_DLATCH_*."""
    return run_synthesis(timeout=req.timeout)


@app.get("/api/synth/last", tags=["synth"])
def synth_last() -> dict:
    result = last_synthesis()
    return result if result is not None else {"ran": False, "message": "call POST /api/synth/run first"}
