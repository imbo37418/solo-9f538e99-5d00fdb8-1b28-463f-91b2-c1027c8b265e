//==============================================================================
// patrol_monitor.v -- background threshold-storage integrity patrol.
//
// Why
// ---
// The sorting line may run with only one line (channel 0) open while the
// other seven channels are backups.  The maintenance crew still has to know
// whether a backup channel's threshold storage has drifted/corrupted even when
// nobody is reading or writing that channel.  This module adds a background
// scanner that continuously checks every ENROLLED channel.
//
// Enrollment
// ----------
// A channel is enrolled (added to the patrol round-robin) exactly when the
// command sequencer completes its first accepted LEGAL FULL-PAIR write to
// that channel (`repair_evt` with both enables and merged lo <= hi).  The
// same event is used by the sequencer to repair a corrupted channel during
// recalibration and therefore also clears that channel's sticky alarm.
//
// Integrity encoding
// -------------------
// The single threshold RAM stores one extra parity bit per 16-bit word:
//   RAM word [DATA_W]      = even-parity bit  = ^threshold_word
//   RAM word [DATA_W-1:0]  = {upper[15:8], lower[7:0]}
// Any single-bit flip inside the 16-bit threshold word toggles the parity
// check and is detected on the next patrol read of that channel.  The patrol
// never modifies storage; it only reads.
//
// Alarm semantics
// ---------------
// `alarm[ch]` is a sticky mask: set when a patrol check finds a parity
// mismatch on channel `ch`; cleared ONLY by an accepted legal full-pair
// rewrite of that channel (`repair_evt`).  A corrupted channel additionally
// makes the top controller reject single-sided updates (read-modify-write
// would otherwise propagate the damaged untouched side).
//
// Shared-port arbitration
// -----------------------
// The patrol does NOT own the RAM port.  It presents `p_req/p_addr` and the
// top-level mux grants the port (`p_grant`) only in cycles where the command
// sequencer is not initiating a RAM access (`m_cs == 0`), with foreground
// traffic taking fixed priority.  The patrol FSM waits in P_RD until it is
// granted, so patrol and normal read/write traffic together initiate at most
// one threshold-storage access per clock cycle.  Patrol accesses only use
// cycles that the foreground sequencer would otherwise leave idle.
//
// Synthesizable Verilog-2001; every state/mask is a clocked register and all
// combinational outputs are fully assigned (no inferred latches).
//==============================================================================
`timescale 1ns / 1ps

module patrol_monitor #(
    parameter integer ADDR_W = 3,   // 8 channels
    parameter integer DATA_W = 16,  // threshold word width
    parameter integer CH_N   = 8
) (
    input  wire               clk,
    input  wire               rst,        // synchronous, active high

    // Repair / first-calibration event from threshold_ctrl's sequencer:
    // a legal full-pair write to `repair_ch` is performed at this clock edge.
    input  wire               repair_evt,
    input  wire [ADDR_W-1:0]  repair_ch,

    // Read data from the shared threshold RAM, width DATA_W+1:
    //   [DATA_W]        stored parity bit
    //   [DATA_W-1:0]    threshold word {hi, lo}
    input  wire [DATA_W:0]    ram_dout,

    // Patrol RAM read request to the top-level port mux.
    output wire               p_req,      // FSM wants a read this cycle
    output reg  [ADDR_W-1:0]  p_addr,     // channel to read
    input  wire               p_grant,    // mux granted the RAM port

    // Status masks / observability.
    output reg  [CH_N-1:0]    enrolled,  // channels admitted to patrol
    output wire [CH_N-1:0]    alarm,     // sticky integrity alarm per channel
    output wire [2:0]         dbg_state, // patrol FSM state
    output wire [ADDR_W-1:0]  dbg_ch,    // channel currently being scanned
    output wire               dbg_bad    // parity mismatch on current check
);

    //--------------------------------------------------------------------------
    // Patrol FSM
    //   P_IDLE : pick the next enrolled channel (skip unenrolled slots)
    //   P_RD   : present p_addr; wait until the shared mux grants the port;
    //            the RAM captures mem[p_addr] at the granted clock edge
    //   P_CHK  : ram_dout holds the patrol word; verify parity and latch the
    //            alarm; advance the scan pointer
    //--------------------------------------------------------------------------
    localparam [2:0] P_IDLE = 3'd0;
    localparam [2:0] P_RD   = 3'd1;
    localparam [2:0] P_CHK  = 3'd2;

    reg [2:0]        p_state;
    reg [ADDR_W-1:0] p_ch;          // round-robin scan pointer / check channel
    reg [CH_N-1:0]   alarm_r;

    assign p_req      = (p_state == P_RD);
    assign alarm      = alarm_r;
    assign dbg_state  = p_state;
    assign dbg_ch     = p_ch;

    // Parity check on the registered RAM read word.  A single data-bit flip
    // makes the stored parity differ from the recomputed XOR.
    wire chk_bad = (ram_dout[DATA_W] != (^ram_dout[DATA_W-1:0]));
    assign dbg_bad = (p_state == P_CHK) && chk_bad;

    //--------------------------------------------------------------------------
    // Next alarm mask built with one-hot set/clear masks (pure combinational
    // assigns, no combinational process -> no inferred-latch audit noise).
    // A patrol check sets the scanned channel; a repair event clears the
    // rewritten channel with priority:  (alarm | set) & ~clear, so a stale
    // check of the pre-repair word landing on the same edge cannot re-assert
    // the alarm.
    //--------------------------------------------------------------------------
    wire [CH_N-1:0] set_onehot   = ({{(CH_N-1){1'b0}}, 1'b1} << p_ch);
    wire [CH_N-1:0] clear_onehot = ({{(CH_N-1){1'b0}}, 1'b1} << repair_ch);
    wire [CH_N-1:0] alarm_set    = ((p_state == P_CHK) && chk_bad) ? set_onehot
                                                                   : {CH_N{1'b0}};
    wire [CH_N-1:0] alarm_clear  = repair_evt ? clear_onehot : {CH_N{1'b0}};
    wire [CH_N-1:0] alarm_next   = (alarm_r | alarm_set) & ~alarm_clear;

    //--------------------------------------------------------------------------
    // Sequential state / masks / scan pointer.
    //--------------------------------------------------------------------------
    always @(posedge clk) begin
        if (rst) begin
            p_state   <= P_IDLE;
            p_ch      <= {ADDR_W{1'b0}};
            p_addr    <= {ADDR_W{1'b0}};
            enrolled  <= {CH_N{1'b0}};
            alarm_r   <= {CH_N{1'b0}};
        end else begin
            alarm_r <= alarm_next;

            // Enrollment happens on the first accepted legal full pair; the
            // same event is a recalibration and keeps the channel enrolled.
            if (repair_evt)
                enrolled[repair_ch] <= 1'b1;

            case (p_state)
                P_IDLE: begin
                    if (enrolled[p_ch]) begin
                        p_addr  <= p_ch;
                        p_state <= P_RD;
                    end else begin
                        // Not calibrated yet: do not spend a RAM access.
                        p_ch <= p_ch + {{(ADDR_W-1){1'b0}}, 1'b1};
                    end
                end

                P_RD: begin
                    // Hold the address/request until the port mux grants us.
                    if (p_grant)
                        p_state <= P_CHK;
                end

                P_CHK: begin
                    // Alarm update is computed in alarm_next (repair priority
                    // handled there).  Move to the next channel.
                    p_ch    <= p_ch + {{(ADDR_W-1){1'b0}}, 1'b1};
                    p_state <= P_IDLE;
                end

                default: p_state <= P_IDLE;
            endcase
        end
    end

endmodule
