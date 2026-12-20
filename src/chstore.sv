/*
 * Copyright (c) 2026 Raghuv Potdar
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

// Shared RX store of the channels (docs/channels.md section 3), one bank:
// data [31:0] in two 256x16 macros, meta [7:0] in one 256x8 macro.
// Pass-through only, so the macro instances are chstore.lo, chstore.hi and
// chstore.meta. One port. Read: address+REN this edge, dout the next edge.
module chstore (
    input  wire        clk,
    input  wire        men,
    input  wire        wen,
    input  wire        ren,
    input  wire [7:0]  addr,
    input  wire [39:0] din,
    output wire [39:0] dout
);

  RM_IHPSG13_1P_256x16_c2_bm_bist lo (
      .A_CLK(clk), .A_MEN(men), .A_WEN(wen), .A_REN(ren), .A_ADDR(addr),
      .A_DIN(din[15:0]), .A_DLY(1'b1), .A_DOUT(dout[15:0]), .A_BM(16'hFFFF),
      .A_BIST_CLK(1'b0), .A_BIST_EN(1'b0), .A_BIST_MEN(1'b0), .A_BIST_WEN(1'b0),
      .A_BIST_REN(1'b0), .A_BIST_ADDR(8'h00), .A_BIST_DIN(16'h0000), .A_BIST_BM(16'h0000)
  );

  RM_IHPSG13_1P_256x16_c2_bm_bist hi (
      .A_CLK(clk), .A_MEN(men), .A_WEN(wen), .A_REN(ren), .A_ADDR(addr),
      .A_DIN(din[31:16]), .A_DLY(1'b1), .A_DOUT(dout[31:16]), .A_BM(16'hFFFF),
      .A_BIST_CLK(1'b0), .A_BIST_EN(1'b0), .A_BIST_MEN(1'b0), .A_BIST_WEN(1'b0),
      .A_BIST_REN(1'b0), .A_BIST_ADDR(8'h00), .A_BIST_DIN(16'h0000), .A_BIST_BM(16'h0000)
  );

  RM_IHPSG13_1P_256x8_c3_bm_bist meta (
      .A_CLK(clk), .A_MEN(men), .A_WEN(wen), .A_REN(ren), .A_ADDR(addr),
      .A_DIN(din[39:32]), .A_DLY(1'b1), .A_DOUT(dout[39:32]), .A_BM(8'hFF),
      .A_BIST_CLK(1'b0), .A_BIST_EN(1'b0), .A_BIST_MEN(1'b0), .A_BIST_WEN(1'b0),
      .A_BIST_REN(1'b0), .A_BIST_ADDR(8'h00), .A_BIST_DIN(8'h00), .A_BIST_BM(8'h00)
  );

endmodule
