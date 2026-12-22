/*
 * Copyright (c) 2026 Raghuv Potdar
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

// Shared RX store of the channels (docs/channels.md section 3), one bank:
// data [15:0] in one 256x16 macro.
// Pass-through only, so the macro instance is chstore.lo. One port. Read: address+REN this edge, dout the next edge.
module chstore (
    input  wire        clk,
    input  wire        men,
    input  wire        wen,
    input  wire        ren,
    input  wire [7:0]  addr,
    input  wire [15:0] din,
    output wire [15:0] dout
);

  RM_IHPSG13_1P_256x16_c2_bm_bist lo (
      .A_CLK(clk), .A_MEN(men), .A_WEN(wen), .A_REN(ren), .A_ADDR(addr),
      .A_DIN(din), .A_DLY(1'b1), .A_DOUT(dout), .A_BM(16'hFFFF),
      .A_BIST_CLK(1'b0), .A_BIST_EN(1'b0), .A_BIST_MEN(1'b0), .A_BIST_WEN(1'b0),
      .A_BIST_REN(1'b0), .A_BIST_ADDR(8'h00), .A_BIST_DIN(16'h0000), .A_BIST_BM(16'h0000)
  );

endmodule
