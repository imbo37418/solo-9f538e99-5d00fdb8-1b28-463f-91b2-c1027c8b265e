//==============================================================================
// threshold_ctrl.v
//
// Single-clock controller for the 8-channel photoelectric threshold table.
//
// Table storage
// -------------
// The whole 8 x 16-bit table lives in ONE single-port threshold_ram:
//   word[15:8] = upper limit (unsigned 8-bit)
//   word[7:0]  = lower limit (unsigned 8-bit)
// The RAM accepts at most one read or whole-word write per clock and a read
// returns data one cycle after its address is presented.
//
// Two masters
// -----------
//  * Sampling side  : read requests on (rd_valid/rd_ready, rd_addr);
//                      read responses on (rd_rvalid/rd_rready, rd_rdata).
//                      The response FIFO head (and therefore valid+data) is
//                      held until the sampler handshakes; the engine keeps
//                      running and maintenance requests are still accepted and
//                      serviced while a response is parked.
//  * Maintenance side: update requests on (mt_valid/mt_ready, mt_addr,
//                      mt_lo/mt_hi, mt_we_lo/mt_we_hi).  Each request may
//                      change the lower side, the upper side, or both.  The
//                      controller performs a read-modify-write: read the old
//                      word, merge the enabled sides, and only write when
//                      merged lower <= merged upper.  Otherwise it returns a
//                      rejection receipt carrying the ORIGINAL retained pair
//                      and performs no write.
//                      Receipts come back on (mt_ack/mt_ack_ready) with
//                      mt_ack_ok = 1 accepted / 0 rejected plus the resulting
//                      (or retained) lo/hi pair.
//
// Ordering / arbitration
// ----------------------
// Accepted requests are pushed into one unified command queue in handshake
// order and executed strictly FIFO by a single sequencer that owns the RAM
// port.  If a read and a maintenance request handshake in the SAME cycle and
// there is room for both, the maintenance (write) command is enqueued first
// and the read second ("same-cycle acceptance, write first then read").  If
// only one queue slot is free, the maintenance port wins the slot.  Because
// the queue is unified and work-conserving, continuous request streams from
// both sides always make progress (no starvation).
//
// Reset: synchronous, active high (`rst`), applied to all FSM/FIFO/queue
// state.  The RAM array itself is data and is not reset.
//
// Synthesizable Verilog-2001.  Every register is clocked; all combinational
// logic is fully assigned (no inferred latches).
//==============================================================================
`timescale 1ns / 1ps

module threshold_ctrl #(
    parameter integer ADDR_W    = 3,    // 8 channels
    parameter integer DATA_W    = 16,    // {upper[15:8], lower[7:0]}
    parameter         INIT_FILE = ""     // simulation preload (passed to RAM)
) (
    input  wire               clk,
    input  wire               rst,        // synchronous, active high

    // ---- sampling side: read request (valid/ready) -----------------------
    input  wire               rd_valid,
    output wire               rd_ready,
    input  wire [ADDR_W-1:0]  rd_addr,

    // ---- sampling side: read response (valid/ready, held until handshake) -
    output wire               rd_rvalid,
    output wire [DATA_W-1:0]  rd_rdata,
    input  wire               rd_rready,

    // ---- maintenance side: threshold update request ----------------------
    input  wire               mt_valid,
    output wire               mt_ready,
    input  wire [ADDR_W-1:0]  mt_addr,
    input  wire [7:0]         mt_lo,      // new lower limit
    input  wire [7:0]         mt_hi,      // new upper limit
    input  wire               mt_we_lo,   // 1 = update lower side
    input  wire               mt_we_hi,    // 1 = update upper side

    // ---- maintenance side: write receipt (valid/ready, held) -------------
    output wire               mt_ack,
    output wire               mt_ack_ok,  // 1 = accepted & written, 0 = rejected
    output wire [ADDR_W-1:0]  mt_ack_addr,
    output wire [7:0]         mt_ack_lo, // resulting / retained lower
    output wire [7:0]         mt_ack_hi,  // resulting / retained upper
    input  wire               mt_ack_ready,

    // ---- debug / observability -------------------------------------------
    output wire [2:0]         dbg_state,
    output wire [3:0]         dbg_qcount,

    // ---- background patrol status ----------------------------------------
    // pat_alarm[ch]   : sticky integrity alarm for channel ch (parity check
    //                   failed; cleared only by a legal full-pair rewrite)
    // pat_enrolled[ch]: channel ch has completed its first legal full pair
    //                   write and is now covered by the background scan
    output wire [7:0]         pat_alarm,
    output wire [7:0]         pat_enrolled
);

    //--------------------------------------------------------------------------
    // Command queue entry packing (22 bits):
    //   [21]      type     : 0 = sampler read, 1 = maintenance update
    //   [20:18]   addr     : channel index
    //   [17:10]   lo       : lower byte payload
    //   [9:2]     hi       : upper byte payload
    //   [1]       we_lo
    //   [0]       we_hi
    //--------------------------------------------------------------------------
    localparam integer E_TYPE = 21;
    localparam integer E_ADDR_MSB = 20, E_ADDR_LSB = 18;
    localparam integer E_LO_MSB  = 17, E_LO_LSB  = 10;
    localparam integer E_HI_MSB  = 9,  E_HI_LSB  = 2;
    localparam integer E_WELO    = 1;
    localparam integer E_WEHI   = 0;
    localparam integer EW = 22;

    wire [EW-1:0] rd_entry = {1'b0, rd_addr, 8'h00, 8'h00, 1'b0, 1'b0};
    wire [EW-1:0] mt_entry = {1'b1, mt_addr, mt_lo, mt_hi, mt_we_lo, mt_we_hi};

    // Queue storage: depth 8 (power of two so pointer wrap is natural).
    reg [EW-1:0] qmem [0:7];
    reg [2:0]    q_wp;
    reg [2:0]    q_rp;
    reg [3:0]    q_cnt;       // 0..8

    //--------------------------------------------------------------------------
    // Acceptance / arbitration into the ordered command queue.
    //
    //   * >= 2 free slots (q_cnt <= 6): both ports may handshake in the same
    //     cycle.  The dual-push logic enqueues the maintenance (write) entry
    //     before the read entry, implementing "same-cycle acceptance: write
    //     first, then read".
    //   * exactly 1 free slot (q_cnt == 7): only one request can be admitted.
    //     When both ports are requesting, a round-robin tie bit rotates the
    //     grant between them so a sustained read stream cannot be starved by
    //     a sustained maintenance stream (and vice versa).  A lone requester
    //     always gets the slot.
    //   * queue full (q_cnt == 8): neither port is ready (back-pressure).
    //--------------------------------------------------------------------------
    reg        rr_tie;   // marginal tie: 0 -> maintenance wins, 1 -> read wins
    wire       marg_tie = (q_cnt == 4'd7) && mt_valid && rd_valid;

    assign mt_ready = (q_cnt <= 4'd6) ||
                      ((q_cnt == 4'd7) && mt_valid &&
                       (!rd_valid || (rr_tie == 1'b0)));
    assign rd_ready = (q_cnt <= 4'd6) ||
                      ((q_cnt == 4'd7) && rd_valid &&
                       (!mt_valid || (rr_tie == 1'b1)));

    wire mt_hs = mt_valid & mt_ready;         // maintenance request handshake
    wire rd_hs = rd_valid & rd_ready;         // read request handshake

    wire [3:0] q_push_n = {3'b000, mt_hs} + {3'b000, rd_hs};

    //--------------------------------------------------------------------------
    // Sequencer FSM states
    //--------------------------------------------------------------------------
    localparam [2:0] S_IDLE = 3'd0;
    localparam [2:0] S_RD1  = 3'd1;  // present read address to RAM
    localparam [2:0] S_RD2  = 3'd2;  // capture RAM dout into response FIFO
    localparam [2:0] S_MT1  = 3'd3;  // present old-word read address to RAM
    localparam [2:0] S_MT2  = 3'd4;  // merge + validate from RAM dout
    localparam [2:0] S_MTWR = 3'd5;  // whole-word write of merged result
    localparam [2:0] S_DONE = 3'd6;  // push maintenance receipt

    reg [2:0] fsm;

    // Latched current command (loaded from queue head when dispatched).
    reg               cur_type;
    reg [ADDR_W-1:0]  cur_addr;
    reg [7:0]         cur_lo;
    reg [7:0]         cur_hi;
    reg               cur_wlo;
    reg               cur_whi;

    // Merge / receipt working registers.
    reg [7:0]  res_lo;       // merged candidate lower (also written to RAM)
    reg [7:0]  res_hi;       // merged candidate upper
    reg [7:0]  orig_lo;       // original lower read from RAM (reject receipt)
    reg [7:0]  orig_hi;       // original upper read from RAM (reject receipt)
    reg [ADDR_W-1:0] res_addr;
    reg        res_ok;       // 1 = merged pair valid

    assign dbg_state  = fsm;
    assign dbg_qcount = q_cnt;

    // Pop the queue head exactly in the IDLE cycle in which a command is
    // dispatched (q_cnt is the occupancy before this edge).
    wire q_pop  = (fsm == S_IDLE) && (q_cnt != 4'd0);
    wire [EW-1:0] q_head = qmem[q_rp];

    // Slot used by the second (read) entry of a same-cycle dual push: the
    // maintenance entry occupies q_wp and the read entry q_wp+1 (mod 8).
    // A named 3-bit index net (rather than an inline wrapped expression in
    // the memory write) also avoids an Icarus Verilog 11 codegen quirk where
    // an out-of-range-wrapped inline index NBA write can be dropped.
    wire [2:0] q_dual_rd_slot = q_wp + 3'd1;

    //--------------------------------------------------------------------------
    // Command queue pointer / storage updates.  Two pushes in one cycle write
    // the maintenance entry at q_wp and the read entry at q_wp+1, so the
    // write-first ordering is preserved in FIFO execution order.
    //--------------------------------------------------------------------------
    always @(posedge clk) begin
        if (rst) begin
            q_wp   <= 3'd0;
            q_rp   <= 3'd0;
            q_cnt  <= 4'd0;
            rr_tie <= 1'b0;
        end else begin
            // Rotate the marginal one-slot tie winner on every such tie.
            if (marg_tie)
                rr_tie <= ~rr_tie;

            if (mt_hs) begin
                qmem[q_wp] <= mt_entry;
            end
            if (rd_hs) begin
                if (mt_hs)
                    qmem[q_dual_rd_slot] <= rd_entry;  // write-first: mt at wp
                else
                    qmem[q_wp]           <= rd_entry;
            end

            if (mt_hs && rd_hs)
                q_wp <= q_wp + 3'd2;
            else if (mt_hs || rd_hs)
                q_wp <= q_wp + 3'd1;

            if (q_pop)
                q_rp <= q_rp + 3'd1;

            q_cnt <= q_cnt + q_push_n - (q_pop ? 4'd1 : 4'd0);
        end
    end

    //--------------------------------------------------------------------------
    // Single-port threshold RAM, widened by one integrity-parity bit per word.
    //
    //   ram word [DATA_W]      = parity = ^threshold_word
    //   ram word [DATA_W-1:0]  = {upper[15:8], lower[7:0]}
    //
    // The foreground sequencer and the background patrol share this ONE port
    // through the mux below; at most one access is initiated per cycle.
    //--------------------------------------------------------------------------
    localparam integer RAM_W = DATA_W + 1;
    wire [DATA_W-1:0] res_word = {res_hi, res_lo};
    wire [RAM_W-1:0]  ram_dout;          // {stored parity, threshold word}
    wire [RAM_W-1:0]  fg_din    = {^res_word, res_word};

    // Foreground command-sequencer access request (access states are each one
    // cycle long and are never adjacent to another access state).
    wire              fg_cs   = (fsm == S_RD1) || (fsm == S_MT1) || (fsm == S_MTWR);
    wire              fg_we   = (fsm == S_MTWR);
    wire [ADDR_W-1:0] fg_addr = cur_addr;

    //--------------------------------------------------------------------------
    // Background patrol scanner (round-robin parity checks of enrolled ch).
    //--------------------------------------------------------------------------
    wire              pat_req;
    wire [ADDR_W-1:0] pat_addr;
    wire [2:0]        pat_state;
    wire [ADDR_W-1:0] pat_ch;
    wire              pat_bad;
    // A legal full-pair write lands in S_MTWR: res_ok is the validated merge
    // and both enables being set means both limits come from the request.
    wire              repair_evt = (fsm == S_MTWR) && res_ok && cur_wlo && cur_whi;
    // Foreground traffic has fixed priority for the shared RAM port; the
    // patrol is granted only in cycles the sequencer is not accessing it.
    wire              pat_grant = pat_req && !fg_cs;

    patrol_monitor #(
        .ADDR_W (ADDR_W),
        .DATA_W (DATA_W),
        .CH_N   (8)
    ) u_patrol (
        .clk        (clk),
        .rst        (rst),
        .repair_evt (repair_evt),
        .repair_ch  (cur_addr),
        .ram_dout   (ram_dout),
        .p_req      (pat_req),
        .p_addr     (pat_addr),
        .p_grant    (pat_grant),
        .enrolled   (pat_enrolled),
        .alarm      (pat_alarm),
        .dbg_state  (pat_state),
        .dbg_ch     (pat_ch),
        .dbg_bad    (pat_bad)
    );

    //--------------------------------------------------------------------------
    // Shared single-port mux.  fg_cs and pat_grant are mutually exclusive by
    // construction (pat_grant includes !fg_cs), so ram_cs is at most one
    // access and the single RAM never sees two requests in a cycle.
    //--------------------------------------------------------------------------
    wire [ADDR_W-1:0] ram_addr = fg_cs ? fg_addr : pat_addr;
    wire [RAM_W-1:0]  ram_din  = fg_cs ? fg_din : {RAM_W{1'b0}};
    wire              ram_cs   = fg_cs || pat_grant;
    wire              ram_we   = fg_we;        // patrol is read-only

    threshold_ram #(
        .ADDR_W     (ADDR_W),
        .DATA_W     (RAM_W),
        .DEPTH      (8),
        .INIT_FILE  (INIT_FILE),
        .INIT_PARITY(1)
    ) u_ram (
        .clk (clk),
        .cs  (ram_cs),
        .we  (ram_we),
        .addr(ram_addr),
        .din (ram_din),
        .dout(ram_dout)
    );

    //--------------------------------------------------------------------------
    // Merge / validation (combinational view of the RAM read data in S_MT2)
    //
    // The widened RAM read is {parity, word}.  Besides the usual lo <= hi
    // legality check, a maintenance RMW that changes only ONE side must not
    // merge against a corrupted original: if the channel is already in the
    // sticky patrol alarm mask OR the parity of the word just read is bad, a
    // single-sided request is rejected (no write) and the retained original
    // pair is returned.  A both-sides (full pair) request overrides the
    // damaged word completely and is the legal repair path.
    //--------------------------------------------------------------------------
    wire [7:0] old_lo = ram_dout[7:0];
    wire [7:0] old_hi = ram_dout[DATA_W-1:8];
    wire       rmw_parity_bad =
        (ram_dout[DATA_W] != (^ram_dout[DATA_W-1:0]));
    wire [7:0] m_lo   = cur_wlo ? cur_lo : old_lo;
    wire [7:0] m_hi   = cur_whi ? cur_hi : old_hi;
    wire       m_pair_legal = (m_lo <= m_hi);   // unsigned comparison
    wire       single_side_req = cur_wlo ^ cur_whi; // exactly one enable
    wire       corrupt_original = pat_alarm[cur_addr] || rmw_parity_bad;
    wire       patrol_guard_reject = single_side_req && corrupt_original;
    wire       m_ok   = m_pair_legal && !patrol_guard_reject;

    //--------------------------------------------------------------------------
    // Read-response FIFO: decouples RAM service from sampler handshake timing.
    // The FIFO head is the response channel: valid = !empty and data = head,
    // held until the sampler pops with rd_rready.
    //--------------------------------------------------------------------------
    wire        rsp_empty;
    wire        rsp_full;
    wire        rsp_push = (fsm == S_RD2) && !rsp_full;

    sfifo #(.WIDTH(DATA_W), .DEPTH(4), .AW(2)) u_rsp (
        .clk  (clk),
        .rst  (rst),
        .push (rsp_push),
        .din  (ram_dout[DATA_W-1:0]),   // strip the integrity parity bit
        .pop  (rd_rvalid & rd_rready),
        .dout (rd_rdata),
        .empty(rsp_empty),
        .full (rsp_full),
        .count()
    );
    assign rd_rvalid = ~rsp_empty;

    //--------------------------------------------------------------------------
    // Maintenance receipt FIFO.  On rejection report the ORIGINAL pair; on
    // acceptance report the merged pair that was written.
    //--------------------------------------------------------------------------
    wire        ak_empty;
    wire        ak_full;
    wire        ak_push = (fsm == S_DONE) && !ak_full;
    wire [7:0]  ack_rep_lo = res_ok ? res_lo : orig_lo;
    wire [7:0]  ack_rep_hi = res_ok ? res_hi : orig_hi;
    wire [19:0] ak_din = {res_ok, res_addr, ack_rep_lo, ack_rep_hi};
    wire [19:0] ak_dout;

    sfifo #(.WIDTH(20), .DEPTH(4), .AW(2)) u_ack (
        .clk  (clk),
        .rst  (rst),
        .push (ak_push),
        .din  (ak_din),
        .pop  (mt_ack & mt_ack_ready),
        .dout (ak_dout),
        .empty(ak_empty),
        .full (ak_full),
        .count()
    );
    assign mt_ack = ~ak_empty;

    assign mt_ack_ok     = ak_dout[19];
    assign mt_ack_addr   = ak_dout[18:16];
    assign mt_ack_lo    = ak_dout[15:8];
    assign mt_ack_hi    = ak_dout[7:0];

    //--------------------------------------------------------------------------
    // Sequencer
    //--------------------------------------------------------------------------
    always @(posedge clk) begin
        if (rst) begin
            fsm       <= S_IDLE;
            cur_type  <= 1'b0;
            cur_addr  <= {ADDR_W{1'b0}};
            cur_lo    <= 8'd0;
            cur_hi    <= 8'd0;
            cur_wlo   <= 1'b0;
            cur_whi   <= 1'b0;
            res_lo    <= 8'd0;
            res_hi    <= 8'd0;
            orig_lo   <= 8'd0;
            orig_hi   <= 8'd0;
            res_addr  <= {ADDR_W{1'b0}};
            res_ok    <= 1'b0;
        end else begin
            case (fsm)
                // Dispatch the head command.
                S_IDLE: begin
                    if (q_cnt != 4'd0) begin
                        cur_type <= q_head[E_TYPE];
                        cur_addr <= q_head[E_ADDR_MSB:E_ADDR_LSB];
                        cur_lo   <= q_head[E_LO_MSB:E_LO_LSB];
                        cur_hi   <= q_head[E_HI_MSB:E_HI_LSB];
                        cur_wlo  <= q_head[E_WELO];
                        cur_whi  <= q_head[E_WEHI];
                        if (q_head[E_TYPE] == 1'b0)
                            fsm <= S_RD1;
                        else
                            fsm <= S_MT1;
                    end
                end

                // Sampler read: one RAM read access; data is registered out.
                S_RD1: begin
                    fsm <= S_RD2;
                end
                // Push the returned word into the response FIFO (push is
                // combinational on this state; stall if the FIFO is full).
                S_RD2: begin
                    if (!rsp_full)
                        fsm <= S_IDLE;
                end

                // Maintenance RMW step 1: read the current word.
                S_MT1: begin
                    fsm <= S_MT2;
                end
                // Merge + validate using ram_dout; capture results.
                S_MT2: begin
                    res_lo   <= m_lo;
                    res_hi   <= m_hi;
                    res_ok   <= m_ok;
                    res_addr <= cur_addr;
                    orig_lo  <= old_lo;
                    orig_hi  <= old_hi;
                    fsm      <= m_ok ? S_MTWR : S_DONE;
                end
                // Accepted: whole-word write of the merged table entry.
                S_MTWR: begin
                    fsm <= S_DONE;
                end
                // Push receipt (stall if receipt FIFO is full).
                S_DONE: begin
                    if (!ak_full)
                        fsm <= S_IDLE;
                end

                default: fsm <= S_IDLE;
            endcase
        end
    end

endmodule
