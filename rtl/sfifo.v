//==============================================================================
// sfifo.v -- small synthesizable synchronous FIFO with registered-ish head.
//
// Used by threshold_ctrl for:
//   * sampling read responses  (width 16: {upper, lower})
//   * maintenance write receipts (width 20: {ok, addr[2:0], lo[7:0], hi[7:0]})
//
// Protocol: push when `push` and !full (sampled at posedge); pop when `pop` and
// !empty.  `dout` is the head entry and stays stable while the head is not
// popped, which gives the required valid/hold-until-handshake behaviour on
// the response / receipt channels.
//
// Verilog-2001, synchronous reset.  No combinational latches: all state is
// in clocked registers and `dout` is a read from the register array.
//==============================================================================
`timescale 1ns / 1ps

module sfifo #(
    parameter integer WIDTH = 16,
    parameter integer DEPTH = 4,
    parameter integer AW    = 2     // address bits for DEPTH (DEPTH = 2**AW)
) (
    input  wire             clk,
    input  wire             rst,    // synchronous, active high
    input  wire             push,
    input  wire [WIDTH-1:0] din,
    input  wire             pop,
    output wire [WIDTH-1:0] dout,
    output wire             empty,
    output wire             full,
    output wire [AW:0]      count
);

    reg [WIDTH-1:0] mem [0:DEPTH-1];
    reg [AW-1:0]    wp;
    reg [AW-1:0]    rp;
    reg [AW:0]      cnt;

    assign empty = (cnt == {(AW+1){1'b0}});
    assign full  = (cnt == DEPTH[AW:0]);
    assign count = cnt;
    assign dout  = mem[rp];

    always @(posedge clk) begin
        if (rst) begin
            wp  <= {AW{1'b0}};
            rp  <= {AW{1'b0}};
            cnt <= {(AW+1){1'b0}};
        end else begin
            case ({push, pop})
                2'b10: begin
                    mem[wp] <= din;
                    wp      <= wp + {{(AW-1){1'b0}}, 1'b1};
                    cnt     <= cnt + {{AW{1'b0}}, 1'b1};
                end
                2'b01: begin
                    rp  <= rp + {{(AW-1){1'b0}}, 1'b1};
                    cnt <= cnt - {{AW{1'b0}}, 1'b1};
                end
                2'b11: begin
                    mem[wp] <= din;
                    wp      <= wp + {{(AW-1){1'b0}}, 1'b1};
                    rp      <= rp + {{(AW-1){1'b0}}, 1'b1};
                    // count unchanged
                end
                default: begin
                    // no access
                end
            endcase
        end
    end

endmodule
