/*
 * Copyright (c) 2026 Raghuv Potdar
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

// RX FIFO SRAM, 256 bytes (contract v7 Phase 3, A3). Pass-through only, so
// the macro instance is rxmem.sram. datapath drives every input from flops.
// Read: address+REN this edge, dout the next edge. dout holds until a read.
module rxmem (
    input  wire       clk,
    input  wire       men,
    input  wire       wen,
    input  wire       ren,
    input  wire [7:0] addr,
    input  wire [7:0] din,
    output wire [7:0] dout
);

  RM_IHPSG13_1P_256x8_c3_bm_bist sram (
      .A_CLK      (clk),
      .A_MEN      (men),
      .A_WEN      (wen),
      .A_REN      (ren),
      .A_ADDR     (addr),
      .A_DIN      (din),
      .A_DLY      (1'b1),
      .A_DOUT     (dout),
      .A_BM       (8'hFF),
      .A_BIST_CLK (1'b0),
      .A_BIST_EN  (1'b0),
      .A_BIST_MEN (1'b0),
      .A_BIST_WEN (1'b0),
      .A_BIST_REN (1'b0),
      .A_BIST_ADDR(8'h00),
      .A_BIST_DIN (8'h00),
      .A_BIST_BM  (8'h00)
  );

endmodule
