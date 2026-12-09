//==============================================================================
// threshold_ram.v
//
// Single-port synchronous RAM holding the 8 photoelectric threshold entries.
//
//   * Depth   : 8 channels  (ADDR_W = 3)
//   * Word    : 16 bit = {upper[15:8], lower[7:0]}  (both sides are unsigned)
//   * Port    : ONE port only.  Every clock edge accepts at most one access:
//                 - write  : cs=1, we=1, addr/din sampled, word updated
//                 - read   : cs=1, we=0, addr sampled; registered dout appears
//                            one cycle later (read latency = 1 cycle)
//   * Reset   : the controller reset is synchronous and lives in the wrapper;
//               the RAM contents are intentionally NOT reset (threshold table
//               is data).  In simulation the table is preloaded from
//               INIT_FILE (hex) when compiled with -DSIM.
//
// The module is written in synthesizable Verilog-2001; the only initial block
// is simulation-only and is stripped from Yosys builds (SIM is not defined).
//==============================================================================
`timescale 1ns / 1ps

module threshold_ram #(
    parameter integer ADDR_W   = 3,
    parameter integer DATA_W   = 16,
    parameter integer DEPTH    = 8,
    parameter         INIT_FILE = "",
    // When 1 (and SIM preload is used), the MSB of each loaded word is
    // back-filled with the even parity of its lower DATA_W-1 bits.  The
    // threshold controller widens every entry by one integrity-parity bit
    // while the hex asset only carries the plain 16-bit {hi,lo} word.
    parameter integer INIT_PARITY = 0
) (
    input  wire               clk,
    input  wire               cs,     // chip/access enable
    input  wire               we,     // 1 = whole-word write, 0 = read
    input  wire [ADDR_W-1:0]  addr,
    input  wire [DATA_W-1:0]  din,
    output reg  [DATA_W-1:0]  dout    // registered read data (1-cycle latency)
);

    reg [DATA_W-1:0] mem [0:DEPTH-1];

    // Simulation-only preload of the preset threshold table.
`ifdef SIM
    initial begin : init_ram
        integer i;
        if (INIT_FILE != "") begin
            $readmemh(INIT_FILE, mem);
            if (INIT_PARITY && (DATA_W >= 17)) begin
                for (i = 0; i < DEPTH; i = i + 1)
                    mem[i][DATA_W-1] = ^mem[i][DATA_W-2:0];
            end
        end
    end
`endif

    // Single-port synchronous access.  On a read the addressed word is driven
    // onto the registered output at the edge (visible the following cycle).
    always @(posedge clk) begin
        if (cs) begin
            if (we) begin
                mem[addr] <= din;   // whole-word write
            end
            dout <= mem[addr];      // read: registered output; on a write this
                                    // also refreshes dout with the old word
        end
    end

endmodule
