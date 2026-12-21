/*
 * Copyright (c) 2026 Raghuv Potdar
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

// txstore (docs/channels.md section 2.1): 32 entries per TX channel, 8 channels,
// one 32-bit word per entry. Simulation uses the model below.
// Synthesis sees an empty black box so the real macro can be dropped in
// later. A read is presented on one rising edge and A_DOUT updates on the
// next. A write lands on the edge where A_MEN and A_WEN are high.
`ifdef SIM
module RM_IHPSG13_1P_256x32_c2_bm_bist (
    input  wire        A_CLK,
    input  wire        A_MEN,
    input  wire        A_WEN,
    input  wire        A_REN,
    input  wire [7:0]  A_ADDR,
    input  wire [31:0] A_DIN,
    input  wire        A_DLY,
    output wire [31:0] A_DOUT,
    input  wire [31:0] A_BM,
    input  wire        A_BIST_CLK,
    input  wire        A_BIST_EN,
    input  wire        A_BIST_MEN,
    input  wire        A_BIST_WEN,
    input  wire        A_BIST_REN,
    input  wire [7:0]  A_BIST_ADDR,
    input  wire [31:0] A_BIST_DIN,
    input  wire [31:0] A_BIST_BM
);

  logic [31:0] mem [0:255];
  logic [31:0] dout_q;

  assign A_DOUT = dout_q;

  // One-clock read, same as the IHP behavioral model (dr_r) and sram_256x8.
  always_ff @(posedge A_CLK) begin
    if (A_MEN && A_WEN && A_BM == 32'hFFFF_FFFF)
      mem[A_ADDR] <= A_DIN;
    if (A_MEN && A_REN && !A_WEN)
      dout_q <= mem[A_ADDR];
  end

  wire _unused = &{1'b0, A_DLY, A_BIST_CLK, A_BIST_EN, A_BIST_MEN, A_BIST_WEN,
                   A_BIST_REN, A_BIST_ADDR, A_BIST_DIN, A_BIST_BM, 1'b0};

endmodule
`else
(* blackbox *)
module RM_IHPSG13_1P_256x32_c2_bm_bist (
    input  wire        A_CLK,
    input  wire        A_MEN,
    input  wire        A_WEN,
    input  wire        A_REN,
    input  wire [7:0]  A_ADDR,
    input  wire [31:0] A_DIN,
    input  wire        A_DLY,
    output wire [31:0] A_DOUT,
    input  wire [31:0] A_BM,
    input  wire        A_BIST_CLK,
    input  wire        A_BIST_EN,
    input  wire        A_BIST_MEN,
    input  wire        A_BIST_WEN,
    input  wire        A_BIST_REN,
    input  wire [7:0]  A_BIST_ADDR,
    input  wire [31:0] A_BIST_DIN,
    input  wire [31:0] A_BIST_BM
);
  // Body is ignored by synthesis (blackbox). Kept so Verilator lint of the
  // GDS elaboration (no `SIM`) does not see undriven / unused ports.
  assign A_DOUT = 32'h0000_0000;
  wire _unused = &{1'b0, A_CLK, A_MEN, A_WEN, A_REN, A_ADDR, A_DIN, A_DLY,
                   A_BM, A_BIST_CLK, A_BIST_EN, A_BIST_MEN, A_BIST_WEN,
                   A_BIST_REN, A_BIST_ADDR, A_BIST_DIN, A_BIST_BM, 1'b0};
endmodule
`endif
