//==============================================================================
// tb_demo.v -- cycle-accurate demo / self-check for threshold_ctrl.
//
// Runs a scripted preset-threshold sample under Icarus Verilog and writes a
// JSON Lines trace to ./trace.jsonl (one record per clock cycle) plus
// TB_CHECK / TB_RESULT lines to stdout.
//
// Scenario selected with plusarg  +SCEN=<id>
//   0 = full      : same_addr + reject + pause + stream  (API default)
//   1 = same_addr : same-cycle read/write to one address, write-first order
//   2 = reject    : merge yields lower > upper -> receipt rejected, old kept
//   3 = pause     : read response parked (rready=0) while maintenance updates
//   4 = stream    : continuous both-side request traffic, progress + drain
//   5 = stress    : deterministic randomized traffic + random back-pressure
//
// The preset table is loaded by threshold_ram from ./thresholds.hex (copied
// into the simulation working directory by the runner).
//==============================================================================
`timescale 1ns / 1ps

`define CHECK(cond, msg) \
    if (cond === 1'b1) \
        $display("TB_CHECK PASS: %s", msg); \
    else begin \
        $display("TB_CHECK FAIL: %s (t=%0d)", msg, $time); \
        error_count = error_count + 1; \
    end

module tb_demo;

    //--------------------------------------------------------------------------
    // Clock / reset / DUT interfaces
    //--------------------------------------------------------------------------
    reg clk = 1'b0;
    always #5 clk = ~clk;                 // 10 ns period

    reg         rst;

    reg         rd_valid;
    wire        rd_ready;
    reg  [2:0]  rd_addr;
    wire        rd_rvalid;
    wire [15:0] rd_rdata;
    reg         rd_rready;

    reg         mt_valid;
    wire        mt_ready;
    reg  [2:0]  mt_addr;
    reg  [7:0]  mt_lo;
    reg  [7:0]  mt_hi;
    reg         mt_we_lo;
    reg         mt_we_hi;
    wire        mt_ack;
    wire        mt_ack_ok;
    wire [2:0]  mt_ack_addr;
    wire [7:0]  mt_ack_lo;
    wire [7:0]  mt_ack_hi;
    reg         mt_ack_ready;

    threshold_ctrl #(
        .ADDR_W(3),
        .DATA_W(16),
        .INIT_FILE("thresholds.hex")
    ) dut (
        .clk           (clk),
        .rst           (rst),
        .rd_valid      (rd_valid),
        .rd_ready      (rd_ready),
        .rd_addr       (rd_addr),
        .rd_rvalid     (rd_rvalid),
        .rd_rdata      (rd_rdata),
        .rd_rready     (rd_rready),
        .mt_valid      (mt_valid),
        .mt_ready      (mt_ready),
        .mt_addr       (mt_addr),
        .mt_lo         (mt_lo),
        .mt_hi         (mt_hi),
        .mt_we_lo      (mt_we_lo),
        .mt_we_hi      (mt_we_hi),
        .mt_ack        (mt_ack),
        .mt_ack_ok     (mt_ack_ok),
        .mt_ack_addr   (mt_ack_addr),
        .mt_ack_lo     (mt_ack_lo),
        .mt_ack_hi     (mt_ack_hi),
        .mt_ack_ready  (mt_ack_ready),
        .dbg_state     (),
        .dbg_qcount    ()
    );

    //--------------------------------------------------------------------------
    // Trace / cycle bookkeeping and captured handshake snapshots
    //--------------------------------------------------------------------------
    integer trace_fd;
    integer cyc;
    integer error_count;
    integer scen_id;

    // Edge-accurate monitor counters printed in the final MON line.  These
    // are independent of the negedge JSON snapshot and cross-check the trace
    // event counts (handshakes / FIFO pushes / queue dispatch types).
    integer mon_rd_req;
    integer mon_mt_req;
    integer mon_rd_rsp;
    integer mon_ak_rsp;
    integer mon_rsp_push;
    integer mon_ak_push;
    integer mon_disp_rd;
    integer mon_disp_mt;
    always @(posedge clk) begin
        if (!rst) begin
            if (rd_valid && rd_ready)    mon_rd_req  = mon_rd_req + 1;
            if (mt_valid && mt_ready)    mon_mt_req  = mon_mt_req + 1;
            if (rd_rvalid && rd_rready)  mon_rd_rsp  = mon_rd_rsp + 1;
            if (mt_ack && mt_ack_ready)  mon_ak_rsp  = mon_ak_rsp + 1;
            if (dut.rsp_push)            mon_rsp_push = mon_rsp_push + 1;
            if (dut.ak_push)             mon_ak_push  = mon_ak_push + 1;
            if (dut.q_pop) begin
                if (dut.q_head[21] == 1'b0) mon_disp_rd = mon_disp_rd + 1;
                else                        mon_disp_mt = mon_disp_mt + 1;
            end
        end
    end

    reg        cap_rd_hs  = 1'b0;
    reg        cap_mt_hs  = 1'b0;
    reg        cap_rd_pop = 1'b0;
    reg        cap_ak_pop = 1'b0;
    reg        cap_rrv    = 1'b0;
    reg [15:0] cap_rdd    = 16'd0;
    reg        cap_akok   = 1'b0;
    reg [2:0]  cap_aka    = 3'd0;
    reg [7:0]  cap_akl    = 8'd0;
    reg [7:0]  cap_akh    = 8'd0;

    // Write one JSONL row for the cycle snapshot taken at negedge+1 (the levels
    // that the upcoming posedge uses for handshakes / RAM sampling).
    task automatic log_row;
        begin
            $fwrite(trace_fd,
                "{\"c\":%0d,\"t\":%0d,\"rst\":%b,\"rv\":%b,\"rr\":%b,\"ra\":%0d,\"rrv\":%b,\"rrr\":%b,\"rdd\":%0d,\"rlo\":%0d,\"rhi\":%0d,\"mv\":%b,\"mr\":%b,\"ma\":%0d,\"ml\":%0d,\"mh\":%0d,\"mwl\":%b,\"mwh\":%b,\"akv\":%b,\"akr\":%b,\"akok\":%b,\"aka\":%0d,\"akl\":%0d,\"akh\":%0d,\"rcs\":%b,\"rwe\":%b,\"rad\":%0d,\"rdin\":%0d,\"rdout\":%0d,\"fsm\":%0d,\"qc\":%0d,\"rspf\":%b,\"akf\":%b,\"rd_hs\":%b,\"mt_hs\":%b,\"rd_pop\":%b,\"ak_pop\":%b}\n",
                cyc, $time, rst,
                rd_valid, rd_ready, rd_addr,
                rd_rvalid, rd_rready, rd_rdata, rd_rdata[7:0], rd_rdata[15:8],
                mt_valid, mt_ready, mt_addr, mt_lo, mt_hi, mt_we_lo, mt_we_hi,
                mt_ack, mt_ack_ready, mt_ack_ok, mt_ack_addr, mt_ack_lo, mt_ack_hi,
                dut.ram_cs, dut.ram_we, dut.ram_addr, dut.ram_din, dut.ram_dout,
                dut.fsm, dut.q_cnt, dut.rsp_full, dut.ak_full,
                (rd_valid & rd_ready), (mt_valid & mt_ready),
                (rd_rvalid & rd_rready), (mt_ack & mt_ack_ready));
        end
    endtask

    // Advance exactly one clock cycle: sample/log at the negedge mid-cycle,
    // capture the handshake conditions for the next posedge, then let the
    // posedge execute and settle.
    task automatic tick;
        begin
            @(negedge clk);
            #1;
            cap_rd_hs  = rd_valid & rd_ready;
            cap_mt_hs  = mt_valid & mt_ready;
            cap_rd_pop = rd_rvalid & rd_rready;
            cap_ak_pop = mt_ack & mt_ack_ready;
            cap_rrv    = rd_rvalid;
            cap_rdd    = rd_rdata;
            cap_akok   = mt_ack_ok;
            cap_aka    = mt_ack_addr;
            cap_akl    = mt_ack_lo;
            cap_akh    = mt_ack_hi;
            log_row;
            cyc = cyc + 1;
            @(posedge clk);
            #1;
        end
    endtask

    //--------------------------------------------------------------------------
    // Transaction helpers
    //--------------------------------------------------------------------------
    task automatic send_read_req;
        input [2:0] addr;
        integer n;
        begin
            rd_valid = 1'b1;
            rd_addr  = addr;
            n = 0;
            while ((cap_rd_hs !== 1'b1) && (n < 256)) begin
                tick;
                n = n + 1;
            end
            `CHECK(cap_rd_hs === 1'b1, "read request accepted")
            rd_valid = 1'b0;
        end
    endtask

    task automatic send_mt_req;
        input [2:0] addr;
        input [7:0] lo;
        input [7:0] hi;
        input       wlo;
        input       whi;
        integer n;
        begin
            mt_valid  = 1'b1;
            mt_addr   = addr;
            mt_lo     = lo;
            mt_hi     = hi;
            mt_we_lo  = wlo;
            mt_we_hi  = whi;
            n = 0;
            while ((cap_mt_hs !== 1'b1) && (n < 256)) begin
                tick;
                n = n + 1;
            end
            `CHECK(cap_mt_hs === 1'b1, "maintenance request accepted")
            mt_valid = 1'b0;
            mt_we_lo = 1'b0;
            mt_we_hi = 1'b0;
        end
    endtask

    task automatic wait_ack;
        integer n;
        begin
            n = 0;
            while ((cap_ak_pop !== 1'b1) && (n < 256)) begin
                tick;
                n = n + 1;
            end
            `CHECK(cap_ak_pop === 1'b1, "write receipt handshake")
        end
    endtask

    task automatic wait_read_rsp;
        input [15:0] exp_word;
        integer n;
        begin
            n = 0;
            while ((cap_rd_pop !== 1'b1) && (n < 256)) begin
                tick;
                n = n + 1;
            end
            `CHECK(cap_rd_pop === 1'b1, "read response handshake")
            `CHECK(cap_rdd === exp_word, "read data matches expected word")
        end
    endtask

    task automatic wait_rvalid;
        integer n;
        begin
            n = 0;
            while ((cap_rrv !== 1'b1) && (n < 256)) begin
                tick;
                n = n + 1;
            end
            `CHECK(cap_rrv === 1'b1, "parked read response valid")
        end
    endtask

    task automatic drain;
        integer n;
        begin
            n = 0;
            while ((dut.fsm != 3'd0) || (dut.q_cnt != 4'd0) ||
                   (rd_rvalid !== 1'b0) || (mt_ack !== 1'b0)) begin
                tick;
                n = n + 1;
                if (n > 600) begin
                    `CHECK(1'b0, "drain completed within timeout")
                    disable drain;
                end
            end
            `CHECK(1'b1, "all queues/FSM drained")
        end
    endtask

    //--------------------------------------------------------------------------
    // Scenario 1: same-address read/write, same-cycle acceptance, write first
    //--------------------------------------------------------------------------
    task automatic scenario_same_addr;
        integer n;
        begin
            $display("PHASE same_addr begin");
            rd_rready    = 1'b1;
            mt_ack_ready = 1'b1;

            // 1a: both ports request ch3 in the same cycle; maintenance writes
            //     a brand-new valid pair (17 <= 34), then the queued read of
            //     the same address must observe the post-write word 0x2211.
            rd_valid  = 1'b1; rd_addr = 3'd3;
            mt_valid  = 1'b1; mt_addr = 3'd3;
            mt_lo     = 8'h11; mt_hi  = 8'h22;
            mt_we_lo  = 1'b1; mt_we_hi = 1'b1;
            n = 0;
            while (!((cap_rd_hs === 1'b1) && (cap_mt_hs === 1'b1)) && (n < 64)) begin
                tick; n = n + 1;
            end
            `CHECK((cap_rd_hs === 1'b1) && (cap_mt_hs === 1'b1),
                   "same_addr 1a: read+write accepted in same cycle")
            rd_valid = 1'b0; mt_valid = 1'b0;
            mt_we_lo = 1'b0; mt_we_hi = 1'b0;

            wait_ack;
            `CHECK((cap_akok === 1'b1) && (cap_aka === 3'd3) &&
                   (cap_akl === 8'h11) && (cap_akh === 8'h22),
                   "same_addr 1a: ack accepted ch3 {hi=0x22,lo=0x11}")
            wait_read_rsp(16'h2211);
            `CHECK(dut.u_ram.mem[3] === 16'h2211,
                   "same_addr 1a: RAM ch3 == 0x2211 (write-before-read)")

            // 1b: same-cycle read + PARTIAL lower update on ch0 (only lo=5;
            //     retained hi=50 -> merged 5 <= 50).
            rd_valid  = 1'b1; rd_addr = 3'd0;
            mt_valid  = 1'b1; mt_addr = 3'd0;
            mt_lo     = 8'h05; mt_hi  = 8'h00;
            mt_we_lo  = 1'b1; mt_we_hi = 1'b0;
            n = 0;
            while (!((cap_rd_hs === 1'b1) && (cap_mt_hs === 1'b1)) && (n < 64)) begin
                tick; n = n + 1;
            end
            `CHECK((cap_rd_hs === 1'b1) && (cap_mt_hs === 1'b1),
                   "same_addr 1b: read+partial-write accepted in same cycle")
            rd_valid = 1'b0; mt_valid = 1'b0; mt_we_lo = 1'b0;

            wait_ack;
            `CHECK((cap_akok === 1'b1) && (cap_aka === 3'd0) &&
                   (cap_akl === 8'h05) && (cap_akh === 8'h32),
                   "same_addr 1b: merged ch0 {hi=0x32,lo=0x05} accepted")
            wait_read_rsp(16'h3205);
            `CHECK(dut.u_ram.mem[0] === 16'h3205,
                   "same_addr 1b: RAM ch0 == 0x3205")

            $display("PHASE same_addr end");
        end
    endtask

    //--------------------------------------------------------------------------
    // Scenario 2: updates that merge to lower > upper are rejected; original
    // values are retained and later reads return them.
    //--------------------------------------------------------------------------
    task automatic scenario_reject;
        begin
            $display("PHASE reject begin");
            rd_rready    = 1'b1;
            mt_ack_ready = 1'b1;

            // 2a: partial update of ch1 lower to 200 (0xC8); retained upper is
            //     preset 80 (0x50) -> 200 > 80 -> reject, receipt = original.
            send_mt_req(3'd1, 8'hC8, 8'h00, 1'b1, 1'b0);
            wait_ack;
            `CHECK(cap_akok === 1'b0, "reject 2a: status rejected")
            `CHECK((cap_aka === 3'd1) && (cap_akl === 8'h14) && (cap_akh === 8'h50),
                   "reject 2a: receipt retains ch1 original {hi=0x50,lo=0x14}")
            `CHECK(dut.u_ram.mem[1] === 16'h5014,
                   "reject 2a: RAM ch1 still 0x5014")
            send_read_req(3'd1);
            wait_read_rsp(16'h5014);

            // 2b: full-side update ch2 to {lo=0xFF, hi=0x01} -> invalid pair.
            send_mt_req(3'd2, 8'hFF, 8'h01, 1'b1, 1'b1);
            wait_ack;
            `CHECK(cap_akok === 1'b0, "reject 2b: full invalid pair rejected")
            `CHECK((cap_aka === 3'd2) && (cap_akl === 8'h00) && (cap_akh === 8'h64),
                   "reject 2b: receipt retains ch2 original {hi=0x64,lo=0x00}")
            `CHECK(dut.u_ram.mem[2] === 16'h6400,
                   "reject 2b: RAM ch2 still 0x6400")
            send_read_req(3'd2);
            wait_read_rsp(16'h6400);

            $display("PHASE reject end");
        end
    endtask

    //--------------------------------------------------------------------------
    // Scenario 3: sampler pauses (rready=0) after a read; response stays valid
    // and data stable; maintenance still updates another channel to completion.
    //--------------------------------------------------------------------------
    task automatic scenario_pause;
        integer hold;
        begin
            $display("PHASE pause begin");
            rd_rready    = 1'b0;   // sampler stops accepting responses
            mt_ack_ready = 1'b1;

            // Read ch5 (preset word 0x1905 = lo 5, hi 25); response parks.
            send_read_req(3'd5);
            wait_rvalid;

            // While the read response is parked, maintain ch6 upper only:
            // preset ch6 = {hi=0x3C(60), lo=0x28(40)}; set hi=0x50(80).
            send_mt_req(3'd6, 8'h00, 8'h50, 1'b0, 1'b1);
            wait_ack;
            `CHECK(cap_ak_pop === 1'b1,
                   "pause: maintenance receipt completed during read hold")
            `CHECK((cap_akok === 1'b1) && (cap_aka === 3'd6) &&
                   (cap_akl === 8'h28) && (cap_akh === 8'h50),
                   "pause: ch6 merge {hi=0x50,lo=0x28} accepted while parked")
            `CHECK(dut.u_ram.mem[6] === 16'h5028,
                   "pause: RAM ch6 written 0x5028 while read held")

            // Keep the parked response for 8 more cycles and check stability.
            hold = 0;
            while (hold < 8) begin
                tick;
                hold = hold + 1;
            end
            `CHECK(rd_rvalid === 1'b1, "pause: read response still valid")
            `CHECK(rd_rdata === 16'h1905, "pause: held read data stable 0x1905")

            // Sampler resumes -> parked response handshakes with same data.
            rd_rready = 1'b1;
            begin : resume_wait
                integer n;
                n = 0;
                while ((cap_rd_pop !== 1'b1) && (n < 256)) begin
                    tick; n = n + 1;
                end
            end
            `CHECK(cap_rd_pop === 1'b1, "pause: parked read handshook after resume")
            `CHECK(cap_rdd === 16'h1905, "pause: resumed read still returns 0x1905")

            $display("PHASE pause end");
        end
    endtask

    //--------------------------------------------------------------------------
    // Scenario 4: sustained simultaneous request streams on both sides.
    //--------------------------------------------------------------------------
    task automatic scenario_stream;
        integer i;
        integer rn;
        integer mn;
        begin
            $display("PHASE stream begin");
            rd_rready    = 1'b1;
            mt_ack_ready = 1'b1;
            rn = 0; mn = 0;

            rd_valid = 1'b1; mt_valid = 1'b1;
            for (i = 0; i < 180; i = i + 1) begin
                rd_addr  = i[2:0];
                mt_addr  = i[2:0] + 3'd5;
                mt_we_lo = 1'b1; mt_we_hi = 1'b1;
                // Always-valid unsigned pairs with no 8-bit wrap:
                // lo in 10..39, hi in 120..199.
                mt_lo    = 8'd10 + (i % 30);
                mt_hi    = 8'd120 + (i % 80);
                tick;
                if (cap_rd_hs) rn = rn + 1;
                if (cap_mt_hs) mn = mn + 1;
            end
            rd_valid = 1'b0; mt_valid = 1'b0;
            mt_we_lo = 1'b0; mt_we_hi = 1'b0;
            $display("STREAM accepted: read=%0d maintenance=%0d over 180 cycles", rn, mn);
            `CHECK(rn >= 12, "stream: sampler stream made sustained progress")
            `CHECK(mn >= 12, "stream: maintenance stream made sustained progress")
            $display("PHASE stream end");
        end
    endtask

    //--------------------------------------------------------------------------
    // Scenario 5: deterministic randomized stress.  Both sides request at
    // random rates with random masks/pairs and random consumer readiness,
    // exercising queue dual-push, RR margin arbitration, FIFO backpressure
    // and random reject/accept merges.  The Python checker validates the
    // protocol invariants and the RAM model over the whole trace.
    //--------------------------------------------------------------------------
    task automatic scenario_stress;
        integer i;
        integer seed;
        integer rn;
        integer mn;
        begin
            $display("PHASE stress begin");
            seed = 32'h1234_5678;
            rn = 0; mn = 0;
            rd_rready    = 1'b1;
            mt_ack_ready = 1'b1;
            for (i = 0; i < 900; i = i + 1) begin
                // Random consumer back-pressure (read response / receipt).
                rd_rready    = ($random(seed) % 2) == 0;
                mt_ack_ready = ($random(seed) % 2) == 0;
                // ~75% request valid each cycle.
                rd_valid = ($random(seed) % 4) != 0;
                mt_valid = ($random(seed) % 4) != 0;
                rd_addr  = $random(seed) & 3'h7;
                mt_addr  = $random(seed) & 3'h7;
                mt_we_lo = ($random(seed) % 2) == 0;
                mt_we_hi = ($random(seed) % 2) == 0;
                if (!mt_we_lo && !mt_we_hi)
                    mt_we_lo = 1'b1;   // at least one side is updated
                mt_lo = $random(seed) & 8'hFF;
                mt_hi = $random(seed) & 8'hFF;
                tick;
                if (cap_rd_hs) rn = rn + 1;
                if (cap_mt_hs) mn = mn + 1;
            end
            rd_valid = 1'b0; mt_valid = 1'b0;
            mt_we_lo = 1'b0; mt_we_hi = 1'b0;
            rd_rready = 1'b1; mt_ack_ready = 1'b1;
            $display("STRESS accepted: read=%0d maintenance=%0d over 900 cycles", rn, mn);
            `CHECK(rn >= 80, "stress: read stream sustained progress")
            `CHECK(mn >= 80, "stress: maintenance stream sustained progress")
            drain;
            $display("PHASE stress end");
        end
    endtask

    //--------------------------------------------------------------------------
    // Main
    //--------------------------------------------------------------------------
    initial begin : main
        integer i;
        rst           = 1'b1;
        rd_valid      = 1'b0;
        rd_addr       = 3'd0;
        rd_rready     = 1'b1;
        mt_valid      = 1'b0;
        mt_addr       = 3'd0;
        mt_lo         = 8'd0;
        mt_hi         = 8'd0;
        mt_we_lo      = 1'b0;
        mt_we_hi      = 1'b0;
        mt_ack_ready  = 1'b1;
        cyc           = 0;
        error_count   = 0;
        scen_id       = 0;

        trace_fd = $fopen("trace.jsonl", "w");
        if (trace_fd == 0) begin
            $display("TB_FATAL: cannot open trace.jsonl");
            $finish;
        end

        mon_rd_req = 0; mon_mt_req = 0; mon_rd_rsp = 0; mon_ak_rsp = 0;
        mon_rsp_push = 0; mon_ak_push = 0;
        mon_disp_rd = 0; mon_disp_mt = 0;

        if (!$value$plusargs("SCEN=%d", scen_id))
            scen_id = 0;
        $display("TB start: SCEN=%0d (0=full,1=same_addr,2=reject,3=pause,4=stream,5=stress)",
                 scen_id);

        // Synchronous reset for 5 clock edges worth of cycles.
        for (i = 0; i < 4; i = i + 1) tick;
        rst = 1'b0;
        tick;

        case (scen_id)
            1: scenario_same_addr;
            2: scenario_reject;
            3: scenario_pause;
            4: scenario_stream;
            5: scenario_stress;
            default: begin
                scenario_same_addr;
                scenario_reject;
                scenario_pause;
                scenario_stream;
            end
        endcase

        drain;

        $display("MON counters: rd_req=%0d mt_req=%0d rd_rsp=%0d ak_rsp=%0d rsp_push=%0d ak_push=%0d disp_rd=%0d disp_mt=%0d rsp_cnt=%0d ak_cnt=%0d",
                 mon_rd_req, mon_mt_req, mon_rd_rsp, mon_ak_rsp,
                 mon_rsp_push, mon_ak_push, mon_disp_rd, mon_disp_mt,
                 dut.u_rsp.cnt, dut.u_ack.cnt);
        $fclose(trace_fd);
        if (error_count == 0)
            $display("TB_RESULT PASS errors=0 cycles=%0d", cyc);
        else
            $display("TB_RESULT FAIL errors=%0d cycles=%0d", error_count, cyc);
        #20 $finish;
    end

    // Safety timeout.
    initial begin
        #2_000_000;
        $display("TB_FATAL: global timeout");
        $finish;
    end

endmodule
