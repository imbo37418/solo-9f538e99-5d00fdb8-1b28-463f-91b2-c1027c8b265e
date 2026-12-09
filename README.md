# 光电传感器阈值分拣线 — 单时钟 Verilog 控制器 + FastAPI/Icarus/Yosys 验证工程

分拣线运行时，采样端持续读取 8 路光电传感器的判定阈值，维护端可随时修改。
本工程交付：

- **可综合 Verilog-2001 单时钟控制器**（同步复位）：8 通道 × 16 位阈值表
  （每字 `{上限[15:8], 下限[7:0]}`，两侧均为 8 位无符号数），整张表只存于
  **一块单端口 RAM**（每拍最多一笔读或整字写，读延迟 1 拍）。
- 维护端可只改下限 / 只改上限 / 两侧同改；控制器做**读-改-写合并**，
  合并后 `下限 > 上限` 则**拒绝并保留原值**，回执带回原对。
- 读/写按握手受理顺序结算；**同拍双受理时先写后读**（队列中写命令排在读命令前）。
- 读响应（valid+data）在采样端握手前**保持不变**；保持期间引擎继续服务队列，
  维护端请求仍可受理并完成。
- 统一命令队列 + 轮询边际仲裁，采样端与维护端**持续请求都有进展、无饥饿**。
- **FastAPI**（`/docs` Swagger）通过子进程调用 **Icarus Verilog** 跑预置阈值
  RAM 样例，返回逐拍 JSON 轨迹、握手、读值、写回执、RAM 访问与独立检查结论；
  另有 **Yosys** 综合端点做锁存器审计。
- **后台巡检（patrol，SCEN=6）**：每路写入**首对合法上下限（整对使能且
  lo≤hi）**后即纳入 8 路轮询巡检；阈值字在单端口 RAM 中扩 1 位偶校验
  `{parity,{hi,lo}}`，巡检只读校验，任意阈值字单比特翻转都会在轮询到该路时
  置起**通道级粘滞告警**（`pat_alarm[7:0]`），告警仅由该路**合法整对重写**
  清除。巡检与常规读写共用同一 RAM 端口、固定优先级仲裁，**合计每拍最多一笔
  阈值存储访问**；损坏原值期间的**单侧更新被拒绝**（防止 RMW 传播损坏侧），
  整对重写同时修复数据与校验并清警。巡检场景脚本化“8 路标定 → 128 拍连续
  读 ch0 / 更新 ch1（两端随到随收，各 ≥10 笔正确）→ 指定通道/位号/拍号的
  单 bit 翻转（前 32 拍内，96 拍内报通道、正常通道不误报）→ 故障路单侧更新
  被拒 → 整对重标定恢复”，API 可参数化并返回逐拍告警/读值/回执与结构化结论。
- 提供 **Dockerfile + docker-compose.yml**（镜像内安装 bookworm 的
  `iverilog` / `yosys`，与本机实测版本一致）。

> 实测环境说明（如实记录）：本工作沙箱为非特权 Debian 12 容器（uid 1000，
> 无 sudo，**没有 docker CLI 也没有 docker 守护进程/socket**），因此
> `docker compose up` 无法在沙箱内字面执行。我用 `scripts/setup_local_eda.sh`
> 把与镜像相同版本的 iverilog 11.0 / yosys 0.23 解包到 `~/eda`（免 root），
> 并以 **Dockerfile 中完全相同的启动命令** `python -m uvicorn app.main:app`
> 原生启动服务，完成了 `/docs`、HTTP 接口与 TestClient 全链路验证。
> 在装有 Docker 的机器上执行 `docker compose up --build` 即可复现容器路径。

---

## 1. 快速开始

### 方式 A：Docker Compose（推荐，交付目标路径）

```bash
cd /workspace
docker compose up --build
# 打开 http://localhost:8000/docs
#   GET  /api/health        工具链与文件自检
#   GET  /api/preset         预置 8 通道阈值与场景目录
#   POST /api/sim/run       body: {"scenario":"full"}  -> Icarus 跑样例
#   POST /api/synth/run     -> Yosys 综合 + 锁存器审计
#   GET  /api/synth/last
```

在 `/docs` 页面点 `POST /api/sim/run` → **Try it out** → 选 `full` → Execute，
即返回逐拍轨迹与全部事件。命令行等价调用：

```bash
curl -s -X POST http://localhost:8000/api/sim/run \
  -H 'Content-Type: application/json' -d '{"scenario":"full"}' | python3 -m json.tool
```

巡检场景（可指定翻位通道 `flip_channel`、位号 `flip_bit`、窗口内拍号
`flip_cycle`；也接受嵌套 `fault`/`patrol` 对象与 `inspection` 等别名）：

```bash
#  canonical 验收用例：备用通道 2、第 0 位翻转、窗口第 10 拍
curl -s -X POST http://localhost:8000/api/sim/run \
  -H 'Content-Type: application/json' \
  -d '{"scenario":"patrol","flip_channel":2,"flip_bit":0,"flip_cycle":10}' \
  | python3 -c 'import sys,json; d=json.load(sys.stdin); p=d["patrol"]; \
print("ok=",d["ok"],"latency=",p["first_alarm"]); \
print("stream=",p["stream"]); print("flow=",p["faulty_flow"])'
```

返回的 `cycle_trace[]` 每拍新增巡检字段 `pst/pch/palm/penr/pbad/pmx/pinj`
（逐拍告警掩码 `palm` 即“逐拍告警”），`events.read_values` /
`events.write_receipts` 含全部读值与回执；顶层 `patrol` 给出检测时延、
误报核查、故障路单侧拒绝回执与整对重标定回执的结构化结论。不带参数时
默认 `ch=2,bit=0,cycle=10`（实测翻位后 **6 拍**报出 ch2，远小于 96 拍）。

Compose 把 `./results` 挂载到 `/app/results`，每次运行的 `trace.jsonl`、
`run.log`、`compile.log`、`report.json` 保存在 `results/runs/<scenario>-<时间戳>-<pid>-<uuid>/`。

### 方式 B：本机原生（本沙箱实际使用的路径）

```bash
# 1) EDA 工具（无 root 时用解包 deb 的脚本；有 root 可直接 apt install iverilog yosys）
bash scripts/setup_local_eda.sh
export PATH="$HOME/eda/bin:$PATH"

# 2) Python 依赖（系统 Python 受 PEP668 限制时加 --user --break-system-packages）
python3 -m pip install --user --break-system-packages -r requirements.txt

# 3a) 直接跑全部 Verilog 场景 + 独立 Python 检查（产物在 results/demo/<场景>/）
bash scripts/run_all_demo.sh

# 3b) 只跑综合与锁存审计
bash scripts/run_synth.sh

# 4) 启动 FastAPI（与 Dockerfile CMD 相同）
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
# 浏览器打开 http://127.0.0.1:8000/docs

# 5) 进程内端到端自测（真实调用 iverilog/yosys，74 项断言，含巡检参数化）
PATH="$HOME/eda/bin:$PATH" python3 tests/test_api.py
```

单个场景也可直接用检查器：

```bash
python3 -I tests/check_trace.py results/demo/full/trace.jsonl full
```

---

## 2. 目录结构

```
rtl/
  threshold_ram.v      # 单端口 8x(16+1) 同步 RAM（1 位校验位），读延迟 1 拍；SIM 下 $readmemh 预载并回填校验
  sfifo.v              # 通用同步 FIFO（读响应 / 写回执解耦，head 保持到 pop）
  patrol_monitor.v     # 后台巡检 FSM： enrolled 掩码、8 路轮询、偶校验比对、粘滞告警
  threshold_ctrl.v     # 顶层控制器：仲裁、命令队列、RMW 合并/拒绝、FSM、FIFO、RAM 端口 mux、巡检集成
sim/
  tb_demo.v            #  cycle-accurate 自检 TB，+SCEN=0..6，输出 trace.jsonl（含逐拍巡检字段）
  thresholds.hex       # 预置 8 通道阈值（16 进制，每行一个 16 位字 {hi,lo}）
synth/synth.ys         # Yosys 脚本：read_verilog -> synth -top -> check/stat -> 网表
app/
  main.py              # FastAPI 路由 / OpenAPI /docs（SimRequest 含 flip_* 巡检参数）
  sim_runner.py        # 编译并运行 Icarus（透传 +PATROL_* plusarg），解析轨迹，落盘产物
  synth_runner.py      # 运行 Yosys，解析 stat/网表，做 $_DLATCH 审计
  trace_model.py       # 独立黄金模型 + 协议/巡检性质检查（API 与 CLI 共用）
tests/
  check_trace.py       # 命令行轨迹检查器（含 patrol，14 项巡检/协议检查）
  test_api.py          # FastAPI TestClient 端到端自测（74 项断言，含两个巡检参数化用例）
scripts/
  setup_local_eda.sh   # 免 root 解包 bookworm 的 iverilog/yosys/berkeley-abc
  run_sim.sh           # 编译+运行单个场景+Python 检查（patrol 支持 PAT_CH/PAT_BIT/PAT_CYC 环境变量）
  run_all_demo.sh      # 七个场景全跑
  run_synth.sh         # Yosys 综合 + 锁存器扫描
Dockerfile  docker-compose.yml  requirements.txt  requirements-dev.txt
results/
  demo/<scenario>/     # 每次脚本运行的 trace/日志/check 结论（已随工程生成，含 patrol/）
  synth_log.txt        # 最终 Yosys 完整日志（0 Warning/ERROR、0 锁存）
  synth_netlist.v      # 最终综合网表（0 个 $_DLATCH_*）
  runs/                # API 每次调用的产物（.gitignore）
```

---

## 3. 硬件实现说明

### 3.1 阈值表与 RAM 字格式

预置表 `sim/thresholds.hex`（与 `/api/preset` 返回一致）：

| ch | 下限 lo | 上限 hi | 字 `{hi,lo}` | 含义 |
|----|--------:|--------:|-------------:|------|
| 0 | 10  (0x0A) | 50  (0x32) | `320A` | |
| 1 | 20  (0x14) | 80  (0x50) | `5014` | 拒绝演示：改 lo=200 |
| 2 | 0   (0x00) | 100 (0x64) | `6400` | 拒绝演示：改 `{lo=FF,hi=01}` |
| 3 | 15  (0x0F) | 15  (0x0F) | `0F0F` | 同址读写演示 |
| 4 | 30  (0x1E) | 90  (0x5A) | `5A1E` | |
| 5 | 5   (0x05) | 25  (0x19) | `1905` | 暂停取数演示（保持该读值） |
| 6 | 40  (0x28) | 60  (0x3C) | `3C28` | 暂停期间更新 hi→80 => `5028` |
| 7 | 70  (0x46) | 200 (0xC8) | `C846` | |

`threshold_ram` 只有一组 `clk/cs/we/addr/din/dout` 端口：`cs=1,we=1` 在时钟沿
整字写；`cs=1,we=0` 在时钟沿把 `mem[addr]` 打入 `dout`，**下一拍有效**。
RAM 阵列不做复位（阈值是数据）；仿真用 `` `ifdef SIM `` 保护的 `$readmemh`
预载，综合时不定义 `SIM`，该 initial 不进入网表。

### 3.2 对外握手

- 采样读请求：`rd_valid/rd_ready/rd_addr[2:0]`（VALID/READY）。
- 采样读响应：`rd_rvalid/rd_rready/rd_rdata[15:0]`。`rd_rvalid = ~rsp_empty`，
  `rd_rdata` 是响应 FIFO 队头；只有 `rd_rvalid & rd_rready` 才弹队头，
  因此 **valid 与 data 在握手前一直保持**。
- 维护请求：`mt_valid/mt_ready/mt_addr`、`mt_lo/mt_hi`、`mt_we_lo/mt_we_hi`
  （两个使能独立，可改一侧或两侧）。
- 写回执：`mt_ack/mt_ack_ready` + `mt_ack_ok`（1 接受 / 0 拒绝）+
  `mt_ack_addr/mt_ack_lo/mt_ack_hi`。回执同样经 FIFO 队头保持到握手。

所有状态机/FIFO/队列均为 `posedge clk` 同步复位 `rst`（高有效）；
组合逻辑全部完整赋值，无锁存器。

### 3.3 内部数据通路与排序

1. **统一命令队列**（深 8，表项 22 bit：`{type, addr, lo, hi, we_lo, we_hi}`，
   type=0 读 / 1 维护）。两个请求口的握手把命令按受理顺序入同一队列，
   单个 sequencer FIFO 执行，天然满足“按握手顺序结算”。
2. **同拍双受理 = 先写后读**：当队列有 ≥2 空位时两口可同拍握手；
   双推在同一时钟沿把维护项写到 `q_wp`、读项写到 `q_wp+1`，
   队列 FIFO 顺序即“写在前、读在后”。演示中 ch3/ch0 的同址用例因此
   读回的是写后的新值（`2211`、`3205`），轨迹里该地址的 RAM 访问序列为
   `读旧(RMW) → 写新(W) → 采样读(R)`。
3. **边际单槽轮询公平**：队列只剩 1 槽且两端同时请求时，用 1 bit
   `rr_tie` 轮换授予（默认首次偏向写，落实“同拍先写后读”的初始优先级）；
   单端请求永远得槽；队列满则两口都 `ready=0` 反压。
   这保证持续双端流量下两边都推进——180 拍流场景实测受理
   读 26 / 维护 27，900 拍随机压力场景实测 **122 / 122 完全平衡**。
4. **Sequencer FSM**：
   - 读命令：`S_RD1` 向 RAM 给地址 → `S_RD2` 取 `dout` 压响应 FIFO
     （FIFO 满则停在 `S_RD2` 反压）。
   - 维护命令：`S_MT1` 读旧字 → `S_MT2` 用使能位合并
     `m_lo = we_lo ? mt_lo : old_lo`、`m_hi = we_hi ? mt_hi : old_hi`，
     无符号比较 `m_lo <= m_hi` → 合法进 `S_MTWR` 整字写，再 `S_DONE`
     压接受回执；非法直接进 `S_DONE`，**不发 RAM 写**，回执载荷取
     `orig_lo/orig_hi`（读到的原值），`ok=0`。
5. **响应/回执 FIFO 解耦**：RAM 服务节奏与采样端/维护端的握手节奏解耦。
   暂停取数（`rd_rready=0`）时读响应停在 FIFO 队头，引擎继续排空队列，
   暂停窗口内维护 ch6 的 RMW+写+回执照常完成（实测保持 16 拍、数据恒为
   `1905`，恢复后于 cycle 67 握手）。FIFO 深 4，满时 FSM 停顿并经
   队列满反压到请求口，不丢事务。

### 3.4 轨迹与独立检查

`tb_demo.v` 每个时钟周期在 negedge+1 写一行 JSONL（`trace.jsonl`），
含全部接口信号、握手标志、RAM 端口、FSM/队列/FIFO 状态；另在仿真结束
打印 `MON` 边沿计数器。`app/trace_model.py` 不看 TB 的自判结论，而是：

- 从轨迹派生请求/响应/回执/RAM 访问事件；
- 用日志中的 RAM 写事件重建软件 RAM 模型，逐条校验“读访问后下一拍的
  `rdout` == 模型值”；
- 校验请求数==响应数、维护请求数==回执数、握手载荷无 X；
- 校验暂停窗口的保持稳定性与窗口内维护进展；
- 校验同拍双握手后的同址 `W` 在后续 `R` 之前、读值序列正确；
- 校验拒绝回执内容与 RAM 保留值；
- 校验流/压力场景的双边进展与平衡。

### 3.5 后台巡检与故障处置（patrol）

**动机**：分拣线只开一路（场景中持续读 ch0、更新 ch1 作为活动两端）时，
其余 6 路是备用通道；维修员仍需知道备用通道的阈值存储是否发生位翻转。
巡检逻辑全部在可综合 RTL 中，无锁存器（见第 5 节审计）。

1. **存储与校验编码**：`threshold_ram` 仍只有一块单端口 RAM，字宽由 16
   扩为 17：`mem[ch] = {parity[16], hi[15:8], lo[7:0]}`，
   `parity = ^word`（偶校验位）。所有经控制器的整字写（RMW 合并结果、
   整对标定/重标定）都由 `fg_din = {^res_word, res_word}` 重算校验位；
   SIM 预载的 `thresholds.hex` 只有 16 位，`threshold_ram` 在
   `` `ifdef SIM `` 下用 `INIT_PARITY=1` 回填每行校验位，使预置表与“已标定
   且校验有效”等价（综合时不定义 SIM，该 initial 不进入网表）。
2. **纳入巡检（enrollment）**：`patrol_monitor` 维护 `enrolled[7:0]`。
   命令 sequencer 在 `S_MTWR` 周期产生 `repair_evt`
   （`res_ok && cur_wlo && cur_whi`，即**合法整对**写入真正落 RAM 的那拍），
   巡检模块据此置 `enrolled[addr]=1`。单侧更新（只改 lo 或只改 hi）不触发
   纳入；未纳入通道在扫描指针处直接跳过，**不产生 RAM 访问**。
3. **轮询 FSM 与端口仲裁**：巡检 FSM 为 `P_IDLE → P_RD → P_CHK`：
   `P_IDLE` 选下一个已纳入通道（未纳入则空转推进指针）；`P_RD` 给出
   `p_addr/p_req` 并等待 `p_grant`；`P_CHK` 用本拍 `ram_dout` 做
   `stored_par != ^word` 比对，置位粘滞告警并推进指针。顶层用一个 mux
   把唯一 RAM 端口分给两个主：前景 sequencer 的访问态
   `fg_cs = (fsm==S_RD1||S_MT1||S_MTWR)` 固定优先，
   `pat_grant = p_req && !fg_cs`；`ram_cs = fg_cs || pat_grant`，
   `ram_addr/din` 随 `fg_cs` 选择。`fg_cs` 与 `pat_grant` 互斥，且前景
   访问态互不相邻，因此**巡检与常规读写合计每拍最多发起一次阈值存储访问**；
   巡检只占用前景 FSM 非访问周期，不反压、不延长常规事务（旧 6 场景周期数/
   MON 计数与加巡检前逐拍一致：full 283、stream 220(26/27)、stress 935
   (122/122)）。
4. **告警语义与损坏防护**：`alarm[ch]` 为粘滞掩码，`P_CHK` 发现校验错则
   置位；唯一清除途径是该通道的合法整对写 `repair_evt`（次态用
   `(alarm|set_onehot) & ~clear_onehot`，清除优先，避免“修复写同拍巡检
   读到旧坏字”的竞争把告警重新置上）。此外维护 RMW 在 `S_MT2` 对刚读回的
   字做即时校验：若 `pat_alarm[addr]` 已置位**或**本次读校验失败，且请求是
   **单侧**（`cur_wlo ^ cur_whi`），则 `m_ok=0`，走原有拒绝路径、不发写，
   回执带回读到的（损坏）原对；整对请求两侧都被新值覆盖，不受损坏影响，
   `lo<=hi` 合法即整字写回 `{新校验, 新对}` 并清警。
5. **巡检场景脚本（`+SCEN=6`）**：先经维护口对 ch0..7 依次写回预置合法
   整对（320A/5014/6400/0F0F/5A1E/1905/3C28/C846），每笔收接受回执并
   核对 `pat_enrolled`；随后连续 128 拍驱动 `rd_valid=1,rd_addr=0` 与
   `mt_valid=1,mt_addr=1`（ch1 每拍换一组恒合法整对），`rd_rready=
   mt_ack_ready=1`（随到随收），按握手快照统计窗内交付的正确 ch0 读
   （恒为 `320A`）与 ch1 接受回执。在窗口第 `PATROL_CYC`（0..31）拍，
   TB 用层次化后门赋值翻转 `dut.u_ram.mem[PATROL_CH][PATROL_BIT]`
   （位号 0..15 对应 16 位阈值字；校验位不动），并在轨迹该行置 `pinj=1`。
   之后 TB 轮询 `pat_alarm`，自检“翻位行→首个告警行”的时延 ≤96、
   `seen_palm` 历史掩码恰为 `1<<fch`；再 `drain` 清空双流残余事务，对故障
   路发**单侧**更新（仅 lo=0x55）并用按通道/状态匹配的 `wait_ack_match`
   核对拒绝回执载荷=翻位后的原词、RAM 仍为坏词、告警保持；最后发通道相关
   合法整对 `{lo=20+ch, hi=200-ch}` 核对接受回执、RAM 新词与新校验，
   再空跑 48 拍确认告警不复发、无其他通道告警。
6. **API 参数与返回**：`POST /api/sim/run` 的 `SimRequest` 在原 6 场景外
   增加 `scenario="patrol"` 与 `flip_channel(0..7)/flip_bit(0..15)/
   flip_cycle(0..31)`（或嵌套 `fault:{channel,bit,cycle}` /
   `patrol:{...}`；`scenario` 另接受 `inspection` 等别名）。runner 把参数
   转成 `+PATROL_CH/+PATROL_BIT/+PATROL_CYC` plusarg；响应除原有
   `cycle_trace/events/python_checks` 外，新增顶层 `patrol` 结构化结论
   （窗口行范围、注入前后词、每通道首次告警/清除周期与时延、
   `ever_alarm_mask`、双流计数、故障路单侧拒绝回执与整对重标定回执、
   巡检活动计数）与 `patrol_tb_markers`（`PAT_*` 日志行解析）。
   `trace_model.check_patrol` 独立于 TB 自判，从轨迹重建告警跳变、窗口
   计数、回执序列与 RAM 模型（把后门翻位作为非写事件注入软件模型），
   共 14 项检查。

---

## 4. 实测结果（最终 RTL，Icarus 11.0，确定性种子）

`bash scripts/run_all_demo.sh` 全绿（TB 自检 + Python 独立检查双保险）：

| 场景 (`+SCEN`) | 周期 | TB_CHECK | Python 检查 | 关键实测 |
|---|---:|---:|---:|---|
| `same_addr` (1) | 25 | 13 PASS / 0 FAIL | 7/7 | 两次同拍双握手；ch3 读回 `2211`、ch0 单侧合并读回 `3205`；RAM 同址序列 R→W→R |
| `reject` (2) | 27 | 17 / 0 | 8/8 | ch1 仅改 lo=200(0xC8)，保留 hi=80 → 拒，回执 `(1,0x14,0x50)`；ch2 全改 `FF/01` → 拒，回执 `(2,0x00,0x64)`；随后读回 `5014`、`6400`，RAM 未被改写 |
| `pause` (3) | 26 | 12 / 0 | 6/6 | ch5 读响应 `1905` 保持 **16 拍**（cycle 9..24 窗口）期间 `rd_rready=0`；ch6 改 hi=0x50 完成 RMW 写 `5028` 并收到接受回执；恢复后读回仍 `1905` |
| `stream` (4) | 220 | 3 / 0 | 7/7 | 180 拍双端持续请求：受理读 **26** / 维护 **27**，响应 26、回执 27，MON 计数全部相等，FIFO 终态 0 |
| `stress` (5) | 935 | 4 / 0 | 6/6 | 900 拍确定性随机（随机 valid/掩码/阈值对/消费 ready）：受理读 **122** / 维护 **122**，244 个事务全部结算；RAM 读模型逐条一致；无丢失/无 X 载荷 |
| `patrol` (6，默认参数 ch2/bit0/cyc10) | 284 | 53 / 0 | **14/14** | 8 路标定后 `enrolled=FF`；128 拍窗口 ch0 正确读交付 **15**、ch1 接受回执 **16**（均 ≥10）；ch2 字 `6400` bit0 翻为 `6401`，注入行 71 → 告警行 77（**时延 6 拍** ≤96），`ever_mask=04` 无其他通道告警；单侧 lo 更新被拒、回执载荷 `6401`、RAM 不变、告警保持；整对重标定 `C616` 接受、校验重算、行 234 清警且不复发；全程 161 次 RAM 访问（其中巡检读 82 行），mux 违例 0 |
| `full` (0，API 默认) | 283 | **42 / 0** | **14/14** | 31 读请求=31 读响应；32 维护请求=32 回执；93 次 RAM 访问；前 5 个读值序列 `2211 3205 5014 6400 1905`；全程仅 2 次刻意拒绝；暂停窗口 cycle 51..66 保持 `1905`，cycle 67 恢复握手 |

巡检参数矩阵（`+PATROL_CH/BIT/CYC` 或 API `flip_*`）在 ch∈{2..7}、
bit∈{0,1,4,5,7,8,9,15}、cyc∈{0,1,5,10,12,20,22,25,31} 共 10+ 组
确定性组合下全部 TB_RESULT PASS、Python 14/14：实测告警时延 **4..27 拍**
（上限 96），`ever_alarm_mask` 恒为 `1<<fch`，故障路单侧拒绝回执携带翻位
原词、整对重标定（`{lo=20+ch,hi=200-ch}`）后告警清除。HTTP 实测
`ch5/bit9/cyc22`（`1905→1B05`）时延 4 拍、`ch7/bit15/cyc31`
（`C846→4846`，重标定 `C11B`）时延 27 拍，均正确。

每个场景 `run.log` 末尾的 `MON counters` 与 Python 事件计数完全对账，例如
full：`rd_req=31 mt_req=32 rd_rsp=31 ak_rsp=32 rsp_push=31 ak_push=32
disp_rd=31 disp_mt=32 rsp_cnt=0 ak_cnt=0`；patrol：
`read_requests=20 read_values=20 mt_requests=30 receipts=30`。

API 端到端自测 `tests/test_api.py`（TestClient 真实拉起 runner 子进程）：
**74 项断言全部 PASS**，覆盖 health/版本/文件（含 `patrol_monitor.v`）、
preset 与 7 个场景目录、7 个场景的 `POST /api/sim/run`、头条读值/拒绝/保持
窗口、两个巡检参数化 HTTP/TestClient 用例（扁平 `flip_*` 与嵌套
`fault`+别名）、`POST /api/synth/run` 锁存审计与 `/api/synth/last`。

### 自测中发现并修复的一个真实工具/ RTL 写法问题

随机压力场景首次跑出 1 个类型错位（117 读请求只产生 116 个读响应、
127 维护请求产生 128 个回执）。逐级插桩（DISP/QWR/QMEM/MON）定位到：
**Icarus Verilog 11.0 对“内存写索引为内联回绕表达式 `qmem[q_wp + 3'd1]`
且 `q_wp=7`（结果回绕到 0）”的 NBA 写会静默丢弃**（最小复现
`/tmp/wraptest/wrap2.v`：表达式显示值为 0，但 `mem[0]` 未被写）。
RTL 语义本身正确（Yosys 综合网表无误），但为保证规定工具链下仿真可靠，
改为具名 3 位索引线 `wire [2:0] q_dual_rd_slot = q_wp + 3'd1;`
后，压力场景立即变为 122/122 全平衡，所有场景复跑全绿。该修复只改变
仿真代码生成路径，综合网表结构不变。

---

## 5. Yosys 综合与锁存器审计

`scripts/run_synth.sh`（或 `POST /api/synth/run`）执行 `synth/synth.ys`：

```
read_verilog rtl/threshold_ram.v
read_verilog rtl/sfifo.v
read_verilog rtl/patrol_monitor.v
read_verilog rtl/threshold_ctrl.v
synth -top threshold_ctrl
check ; stat
write_verilog -noattr results/synth_netlist.v
```

实测（Yosys 0.23，git 7ce5011c24b，含 berkeley-abc）：

- 退出码 0，日志中 **Warning/ERROR 行数为 0**（重构后的纯 assign 告警次态
  不产生 “No latch inferred” 过程提示）；
- 网表 `results/synth_netlist.v` 中 `$_DLATCH_*` 出现次数 **0**
  （`grep -c '\$_DLATCH'` = 0）；`check`/`PROC_DLATCH` 流程正常执行但无锁存单元；
- 顶层 `threshold_ctrl`：**789 个单元**（含 `patrol_monitor`、两个 `sfifo`、
  一个 `threshold_ram` 子模块实例），顶层自身时序状态全部为触发器
  （`$_DFFE_PP_` 24、`$_SDFFE_PP0P_` 195、`$_SDFFE_PP0N_` 24、
  `$_SDFF_PP0_` 7 等），其余为 MUX/门；新增巡检 FSM/扫描指针/
  `enrolled[7:0]`/`alarm[7:0]` 均为 `patrol_monitor` 内的时钟触发器；
- `threshold_ram` 子模块宽度随校验位变为 17（136 位存储 + 17 位输出寄存器）；
  两个 `sfifo` 分别 64 / 80 个存储 DFFE 加指针/计数同步复位触发器；
- 结论：**无意外锁存器**；单端口 RAM 行为与“同步读、延迟一拍”一致，
  巡检与常规访问经 mux 共享同一端口。

> 说明：通用综合把 8×16 RAM 映射成触发器阵列（未指定工艺/BRAM 库）。
> 上 FPGA 时该“单端口同步写 + 同步读”模板可被推断为 Block RAM
> （必要时加 `(* ram_style="block" *)` 或改用厂商原语/初始化文件）。

---

## 6. FastAPI 接口与 `/docs` 调用

服务启动后 `/docs` 为 Swagger UI（已实测 HTTP 200，OpenAPI 标题为
“光电阈值分拣线控制器 · Verilog 验证服务”；`GET /api/preset` 的场景目录为
`full/same_addr/reject/pause/stream/stress/patrol`，`SimRequest.scenario`
为宽松字符串并接受 `inspection` 等别名，非法 `flip_*` 范围返回 422）。

| 方法/路径 | 作用 |
|---|---|
| `GET /` | 服务元信息与端点列表 |
| `GET /api/health` | 三个工具版本/路径、RTL/TB/hex/ys 文件是否就位（含 `rtl/patrol_monitor.v`） |
| `GET /api/preset` | 预置阈值表、7 个场景说明与巡检默认参数 |
| `POST /api/sim/run` | 编译+运行 Icarus；返回 `ok`、`tb`（TB_RESULT/计数/日志尾）、`python_checks[]`、`events{read_requests,maintenance_requests,read_values,write_receipts,ram_accesses,final_ram,hold_window}`、`patrol`（巡检结构化结论，仅 patrol）、`patrol_tb_markers`、`cycle_trace[]`（逐拍 45 字段）、`artifacts`。巡检请求体支持 `scenario:"patrol"` 加 `flip_channel/flip_bit/flip_cycle` 或 `fault`/`patrol` 嵌套对象 |
| `POST /api/synth/run` | 运行 Yosys；返回 `latch_audit`（`latch_cell_instances=0`）、`statistics`、日志/网表路径 |
| `GET /api/synth/last` | 最近一次综合报告（进程内缓存） |

`cycle_trace` 每行字段即逐拍快照：`c,t,rst,rv,rr,ra`（读请求）、
`rrv,rrr,rdd,rlo,rhi`（读响应）、`mv,mr,ma,ml,mh,mwl,mwh`（维护请求）、
`akv,akr,akok,aka,akl,akh`（回执）、`rcs,rwe,rad,rdin,rdout`（RAM 端口；
`rdin/rdout` 为含校验位的 17 位原始值，低 16 位为阈值字）、
`fsm,qc,rspf,akf`（内部状态）、`rd_hs,mt_hs,rd_pop,ak_pop`（握手标志），
以及巡检字段 `pst`（巡检 FSM 状态 0/1/2）、`pch`（当前扫描通道）、
`palm`（8 位粘滞告警掩码，**逐拍告警**）、`penr`（已纳入巡检掩码）、
`pbad`（本拍校验失败组合标志）、`pmx`（本拍 RAM 端口由巡检持有）、
`pinj`（后门翻位注入所在拍）。
Verilog 仿真中未初始化的 X 在 JSON 里被兼容地转为 `null`（仅出现在空 FIFO
的无效数据行，握手载荷检查要求非空）。

---

## 7. 待补项 / 已知限制

1. **容器路径未在本沙箱实跑**：环境无 Docker 守护进程且无 root；
   `Dockerfile`/`compose` 已通过 YAML 校验，应用以相同 CMD、相同 Debian
   工具版本原生验证。建议在带 Docker 的 CI 中执行
   `docker compose up --build` 并对 `/api/health`、`/api/sim/run` 做冒烟。
2. **RAM 上电初始化**：仿真靠 `thresholds.hex` 的 `$readmemh`；综合网表中
   RAM 为触发器且无初值约束。真实部署可改用 BRAM + 初始化文件、上电由维护端
   载入预置表，或在 FPGA 流程加 `ram_style`/INIT 参数。
3. **接口形态**：当前是裸 VALID/READY 与独立回执通道，未封装 AXI/APB、
   无事务 ID/序号、无超时与错误中断；单时钟域，未处理跨时钟域（如需可在
   入口加异步 FIFO）。队列深 8、响应/回执 FIFO 深 4，过载时以 ready 反压，
   未做更大缓冲或带宽/延迟建模。
4. **验证深度**：功能仿真 + 自研黄金模型 + 固定种子随机压力 + 综合锁存审计；
   未做形式验证、覆盖率收敛、门级仿真与 STA/时序收敛（无工艺库/SDC）。
   后续可接入 cocotb/UVM、覆盖率与断言（SVA）、多随机种子回归。
5. **API 安全/运维**：本地演示服务无鉴权、无速率限制；每次运行在
   `results/runs` 保留产物（已 gitignore），长期运行需加清理策略。
6. **工具链版本**：本机用免 root 解包的 bookworm `iverilog 11.0`/
   `yosys 0.23`；Docker 镜像同样基于 `python:3.11-slim-bookworm` 从官方源
   安装这两个包。若升级 Icarus 到 12/13，建议回归 `scripts/run_all_demo.sh`
   （本次发现的内联回绕索引问题在新版本可能已修，但具名索引写法对所有版本安全）。
7. **巡检校验强度**：当前为每字 1 位偶校验，完整覆盖任务规定的“阈值字
   单比特翻转”故障模型（任意 0..15 位翻转均在一轮扫描内检出，实测时延
   4..27 拍）；偶校验对偶数位同时翻转不可检出，也不纠正错误（只告警并
   要求整对重写）。若现场需要更强保护，可把 `patrol_monitor` 的比对换成
   CRC/Hamming 并相应加宽 RAM（仲裁 mux 与粘滞告警/修复语义不变）。
   巡检周期为 8 路轮询、无独立定时器；最坏检出时延随前台流量占用少量
   非访问周期而变化，但本设计中前景访问态每事务仅 1~2 拍且不连续，
   128 拍窗口实测余量充足（上限 96 拍）。

---

## 8. 复现实验一键命令

```bash
export PATH="$HOME/eda/bin:$PATH"          # 仅免 root 本地安装时需要
bash scripts/setup_local_eda.sh             # 免 root 安装 iverilog/yosys 到 ~/eda
bash scripts/run_all_demo.sh               # 7 场景（含 patrol）× (Icarus + Python 检查)
bash scripts/run_sim.sh patrol             # 只跑巡检（可用 PAT_CH/PAT_BIT/PAT_CYC 覆盖）
PAT_CH=7 PAT_BIT=15 PAT_CYC=31 bash scripts/run_sim.sh patrol
bash scripts/run_synth.sh                   # Yosys + 0 锁存审计
python3 tests/test_api.py                   # FastAPI 全端点自测（74 断言，需 fastapi/httpx）
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000   # 然后访问 /docs
curl -s -X POST localhost:8000/api/sim/run -H 'Content-Type: application/json' \
  -d '{"scenario":"patrol","flip_channel":2,"flip_bit":0,"flip_cycle":10}'
# 或：docker compose up --build
```

工程为单个 git 仓库（分支 `main`，初始归档提交 `d3412f8`）；本次巡检功能的
全部改动均在工作区，未自动提交。
