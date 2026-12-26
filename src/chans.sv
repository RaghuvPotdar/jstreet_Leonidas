/*
 * Copyright (c) 2026 Raghuv Potdar
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

// NCH channels, their RX queues in the shared store, the PUSH staging
// register and the host link (docs/channels.md sections 2, 3, 5, 6, 7).
// The store port and the pad overlay use flops or logic of flops only.
module chans #(
    parameter int NCH   = 8,
    parameter int NBANK = 1
) (
    input  wire        clk,
    input  wire        rst_n,
    input  wire        running,
    input  wire [7:0]  uio_s1,
    input  wire [7:0]  byte_s2,
    // CH op from the datapath CH stage, in clock Q = commit edge C + 1
    input  wire        ch_cmt,
    input  wire [2:0]  ch_fn,
    input  wire [2:0]  ch_a,      // op[11:9]
    input  wire [2:0]  ch_b,      // op[8:6]
    input  wire [1:0]  ch_byte,   // op[5:4]
    input  wire        ch_l,      // op[3]
    input  wire [7:0]  vp,
    input  wire [7:0]  vs,
    input  wire [7:0]  vd,
    input  wire [7:0]  jc_sel,    // JC: Rp = {c, index}
    output logic       jc_bit,    // indices 0..29; 30 and 31 are in datapath
    output logic [7:0] rcv_byte,  // RCV: byte ch_byte of slot 0 of channel ch_b
    output logic [47:0] ty,       // WAIT types: [8*t + c]
    // Core pad next state in, channel and link overlay out.
    input  wire [7:0]  core_uo,
    input  wire [7:0]  core_uio,
    input  wire [7:0]  core_oe,
    output logic [7:0] pad_uo,
    output logic [7:0] pad_uio,
    output logic [7:0] pad_oe,
    // Shared RX store, one port.
    output logic       st_men,
    output logic       st_wen,
    output logic       st_ren,
    output logic [7:0] st_addr,
    output logic [15:0] st_din,
    input  wire [15:0] st_dout
);

  localparam int CW = 3;              // channel field width (NCH <= 8)
  localparam int QW = 8 - CW;         // 32 entries per channel at NBANK = 1, NCH = 8

  localparam logic [2:0] F_CFGA = 3'd0;
  localparam logic [2:0] F_CFGB = 3'd1;
  localparam logic [2:0] F_PUSH = 3'd2;
  localparam logic [2:0] F_CTL  = 3'd3;
  localparam logic [2:0] F_RCV  = 3'd5;

`ifdef SIM
  // shortcut: one bank and a 3-bit channel field only, add a bank select to raise NBANK.
  initial if (NBANK != 1 || NCH < 1 || NCH > 8 || (NCH & (NCH - 1)) != 0)
    $fatal(1, "chans: NBANK must be 1 and NCH a power of two <= 8 (NBANK=%0d NCH=%0d)", NBANK, NCH);
`endif

  wire [15:0] s1 = {uio_s1, byte_s2};

  // Per-channel wires.
  logic [NCH-1:0] c_pv, c_dir, c_own, c_pval, c_poe, c_push, c_qwr;
  logic [NCH-1:0] c_qne, c_qfull, c_lp, c_nb, c_ackf, c_cut, c_rdy, c_ml;
  logic [16*NCH-1:0] c_slot0;
  logic [6*NCH-1:0] c_mu, c_au, c_f;
  wire  [NCH-1:0] c_lpclr;
  logic [4*NCH-1:0] c_nm1;
  // TX queue (2.1): refill requests, txstore routing, read grant.
  logic [NCH-1:0] c_rreq, c_twr, c_stl;
  logic [5*NCH-1:0] c_ta;
  logic        tg_v, tw_v;
  logic [2:0]  tg, tw;
  wire  [15:0] tx_dout;
  // stall_c (2.1): one bit per channel, from flops only. Unused until U8 (datapath do_wait).
  wire  [NCH-1:0] stall_c = c_stl;
  logic [6*NCH-1:0] c_ty;
  logic [30*NCH-1:0] c_jst;
  logic [4*NCH-1:0] c_dpin, c_cpin;
  logic [16*NCH-1:0] c_sd;
  logic [NCH-1:0] c_cown, c_hs, c_pvx, c_bw, c_bb, c_fw;
  logic        tr_v, wb0;             // a read gets the txstore port; ch0 fill or bank write (flops)

  // Queue pointers.
  logic [QW*NCH-1:0] qw, qr;
  logic [(QW+1)*NCH-1:0] qc;

  // Push link side (section 6), driven by hlink. Nets, so that the U4 tests can still force them.
  // lk_st: the clock before M, start a message of channel lk_stc (latched at M from the flops
  // after M - 1). lk_ack: the clock before K, the in-flight message is ACKed at K.
  // lk_rd: read unit lk_ri of the in-flight message, entry {mf_c, qr + lk_ri}, data in the next clock.
  wire         lk_st, lk_ack, lk_rd, lk_en, lk_tg;
  wire  [2:0]  lk_stc;
  wire  [4:0]  lk_ri;
  wire  [3:0]  lk_nib;
  // In-flight message (sent, not ACKed): channel, units, loss, bpu - 1. Fixed until the ACK.
  logic        mf_v, mf_l, mf_lk;  // mf_lk: the loss of the message is still pending (lp = 1 since M)
  logic [2:0]  mf_c;
  logic [5:0]  mf_u;
  logic        mf_b;

  // PUSH staging.
  logic [15:0] pstg, pstg_n, push_d;

  // Store port grant (a channel write).
  logic        gnt_v;
  logic [2:0]  gnt;

  // ---------------------------------------------------------------- channels
  for (genvar i = 0; i < NCH; i++) begin : g_ch
    assign c_push[i]  = ch_cmt && ch_fn == F_PUSH && ch_a == i && ch_l;
    assign c_qne[i]   = qc[(QW+1)*(i) +: (QW+1)] != '0;
    assign c_qfull[i] = qc[(QW+1)*i + QW];        // count == QD
    assign c_qwr[i]   = gnt_v && gnt == i;

    chan #(.I2C_EN(i == 0)) ch (
        .clk    (clk),
        .rst_n  (rst_n),
        .running(running),
        .s1     (s1),
        .cfga   (ch_cmt && ch_fn == F_CFGA && vs[7:5] == i),
        .cfgb   (ch_cmt && ch_fn == F_CFGB && vs[7:5] == i),
        .vp     (vp),
        .vs     (vs),
        .vd     (vd),
        .ctl    (ch_cmt && ch_fn == F_CTL && vp[i]),
        .ctl_v  (vs),
        .push   (c_push[i]),
        .push_d (push_d),
        .rcv    (ch_cmt && ch_fn == F_RCV && ch_b == i),
        .qwr    (c_qwr[i]),
        .qne    (c_qne[i]),
        .qfull  (c_qfull[i] && !c_ackf[i]),  // an ACK at this edge frees entries: keep pv (3, Store full)
        .qcut   (c_cut[i]),
        .lp_clr (c_lpclr[i]),
        .rgnt   (tr_v && tg == i),
        .pbusy  (tg_v || wb0),             // R26a: ch0's fill / bank write takes the port before ch1..ch7 PUSH writes
        .rdat   (tx_dout),
        .len    (lk_en),
        .rreq   (c_rreq[i]),
        .twr    (c_twr[i]),
        .stl    (c_stl[i]),
        .ta     (c_ta[5*i +: 5]),
        .pv     (c_pv[i]),
        .slot0  (c_slot0[16*(i) +: 16]),
        .dir    (c_dir[i]),
        .nb     (c_nb[i]),
        .nm1    (c_nm1[4*(i) +: 4]),
        .lp     (c_lp[i]),
        .ty     (c_ty[6*(i) +: 6]),
        .jst    (c_jst[30*(i) +: 30]),
        .own    (c_own[i]),
        .dpin   (c_dpin[4*(i) +: 4]),
        .pval   (c_pval[i]),
        .poe    (c_poe[i]),
        .sd     (c_sd[16*(i) +: 16]),
        .cpin   (c_cpin[4*(i) +: 4]),
        .cown   (c_cown[i]),
        .hs     (c_hs[i]),
        .pvx    (c_pvx[i]),
        .bw     (c_bw[i]),
        .bb     (c_bb[i]),
        .fw     (c_fw[i])
    );
  end

  // Status to the core. jc_bit and rcv_byte are separate assigns: in one block with
  // the status loop, lint sees a false loop through the datapath (UNOPTFLAT).
  assign jc_bit   = 32'(jc_sel[7:5]) < NCH && jc_sel[4:0] < 5'd30 && c_jst[30 * jc_sel[7:5] + jc_sel[4:0]];
  assign rcv_byte = 32'(ch_b) < NCH && !ch_byte[1] ? c_slot0[16 * ch_b + 8 * ch_byte[0] +: 8] : 8'h00;  // b 2, 3: 0
  always_comb begin
    ty = '0;
    for (int i = 0; i < NCH; i++)
      for (int t = 0; t < 6; t++)
        ty[8 * t + i] = c_ty[6 * i + t];
  end

  // PUSH staging. Rs forwarding is done by datapath (vs).
  always_comb begin
    pstg_n = pstg;
    push_d = pstg;
    if (ch_cmt && ch_fn == F_PUSH) begin
      if (!ch_byte[1])                  // b 2, 3: no data
        pstg_n[8 * ch_byte[0] +: 8] = vs;
      push_d = pstg_n;
      if (ch_l)
        pstg_n = 16'h0;
    end
  end

  // ------------------------------------------------------- txstore (2.1)
  // Refill reads: ch0 > ... > ch7 > PUSH write. A write never shares the port with a read:
  // chan drops a core PUSH then (U8: stall). ch0 in I2C mode (R26a): fill-copy write > bank write >
  // bank read (rreq of ch0) > ch1..ch7 refills > ch1..ch7 PUSH writes. Every select is a flop
  // except the last stage (tw, push_d). A ch1..ch7 PUSH write sees pbusy, so WEN and REN never meet.
  always_comb begin
    tg_v = 1'b0; tg = 3'd0; tw_v = 1'b0; tw = 3'd0;
    for (int i = NCH - 1; i >= 0; i--) begin
      if (c_rreq[i]) begin
        tg_v = 1'b1; tg = i[2:0];
      end
      if (c_twr[i]) begin
        tw_v = 1'b1; tw = i[2:0];
      end
    end
  end
  assign wb0  = c_fw[0] || c_bw[0];
  assign tr_v = tg_v && !wb0;
  RM_IHPSG13_1P_256x16_c2_bm_bist txstore (
      .A_CLK(clk), .A_MEN(tg_v || tw_v || wb0), .A_WEN(tw_v || wb0), .A_REN(tr_v),
      .A_ADDR(wb0 ? {3'd0, c_ta[4:0]} : tg_v ? {tg, c_ta[5*tg +: 5]} : {tw, c_ta[5*tw +: 5]}),
      // fill copy (f[0] of ch0) or byte write {b, b} masked by register bit 0 (R20d), else push_d
      .A_DIN(wb0 ? (c_fw[0] ? c_slot0[15:0] : {2{c_sd[7:0]}}) : push_d),
      .A_DLY(1'b1), .A_DOUT(tx_dout), .A_BM((c_bw[0] && !c_fw[0]) ? (c_bb[0] ? 16'hFF00 : 16'h00FF) : 16'hFFFF),
      .A_BIST_CLK(1'b0), .A_BIST_EN(1'b0), .A_BIST_MEN(1'b0), .A_BIST_WEN(1'b0),
      .A_BIST_REN(1'b0), .A_BIST_ADDR(8'h00), .A_BIST_DIN(16'h0), .A_BIST_BM(16'h0)
  );

  // ------------------------------------------------- store port and queues
  // Link read > ch0 write > ch1 > ... A full queue does not request.
  always_comb begin
    gnt_v = 1'b0;
    gnt   = 3'd0;
    for (int i = NCH - 1; i >= 0; i--)
      if (c_pv[i] && !c_pvx[i] && !c_qfull[i]) begin  // R23c: an I2C byte dropped in this clock is not written
        gnt_v = 1'b1;
        gnt   = i[2:0];
      end
    if (lk_rd)
      gnt_v = 1'b0;
    st_men  = lk_rd || gnt_v;
    st_wen  = !lk_rd && gnt_v;
    st_ren  = lk_rd;
    st_addr = lk_rd ? {mf_c, qr[QW*(mf_c) +: QW] + lk_ri} : {gnt, qw[QW*(gnt) +: QW]};
    st_din  = c_sd[16*(gnt) +: 16];  // R4: ch0 in I2C mode stores {7'b0, F, byte}
  end

  // Ready (6.3). Its own assign: in the block below, lint sees a false loop (UNOPTFLAT).
  for (genvar i = 0; i < NCH; i++) begin : g_rdy
    assign c_rdy[i] = !c_dir[i] && !c_nb[i] && (qc[(QW+1)*i +: (QW+1)] != '0 || (c_lp[i] && !c_pv[i]));
  end

  // Per channel: message units and loss from the flops (6.2, 3.3), ACK units,
  // CFG keep count f (3.5). The ACK applies first: f = 0 if the message is ACKed at this edge.
  always_comb begin
    logic [5:0] q, lim;
    for (int i = 0; i < NCH; i++) begin
      q   = qc[(QW+1)*i +: (QW+1)];
      lim = c_nm1[4*i + 3] ? 6'd16 : 6'd32;  // 32 / bpu, bpu = 1 or 2
      c_mu[6*i +: 6] = q > lim ? lim : q;
      c_ml[i]  = c_lp[i] && !c_pv[i] && q <= lim;
      c_au[6*i +: 6] = (lk_ack && mf_v && 32'(mf_c) == i) ? mf_u : 6'd0;
      c_ackf[i]  = c_au[6*i +: 6] != 6'd0;
      c_f[6*i +: 6] = (mf_v && !lk_ack && 32'(mf_c) == i) ? mf_u
                    : (lk_st && 32'(lk_stc) == i) ? c_mu[6*i +: 6] : 6'd0;
      c_cut[i] = q - c_au[6*i +: 6] != c_f[6*i +: 6];
    end
  end

  // ------------------------------------------------------------ push host link
  hlink hlink (
      .clk    (clk),
      .rst_n  (rst_n),
      .running(running),
      .s6     (uio_s1[6]),
      .ld     (ch_cmt && ch_fn == F_CTL && vs[6]),
      .ld_v   (vd),
      .c_rdy  (8'(c_rdy)),
      .c_ml   (8'(c_ml)),
      .mf_v   (mf_v),
      .mf_c   (mf_c),
      .mf_u   (mf_u),
      .mf_l   (mf_l),
      .mf_b   (mf_b),
      .st_dout(st_dout),
      .lk_st  (lk_st),
      .lk_stc (lk_stc),
      .lk_ack (lk_ack),
      .lk_rd  (lk_rd),
      .lk_ri  (lk_ri),
      .en     (lk_en),
      .nib    (lk_nib),
      .tg     (lk_tg)
  );

  // Queue pointers.
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      qw <= '0;
      qr <= '0;
      qc <= '0;
    end else for (int i = 0; i < NCH; i++) begin
      if (!running) begin
        qw[QW*(i) +: QW] <= '0;
        qr[QW*(i) +: QW] <= '0;
        qc[(QW+1)*(i) +: (QW+1)] <= '0;
      end else begin
        // The store is freed only by an ACK (6.4).
        qr[QW*(i) +: QW] <= qr[QW*(i) +: QW] + c_au[6*i +: QW];
        if (ch_cmt && (ch_fn == F_CFGA || ch_fn == F_CFGB) && 32'(vs[7:5]) == i) begin
          // 3.5: unsent units are dropped, the in-flight message is kept.
          qw[QW*(i) +: QW] <= qr[QW*(i) +: QW] + c_au[6*i +: QW] + c_f[6*i +: QW];
          qc[(QW+1)*(i) +: (QW+1)] <= c_f[6*i +: 6];
        end else begin
          if (c_qwr[i])
            qw[QW*(i) +: QW] <= qw[QW*(i) +: QW] + 1'b1;
          qc[(QW+1)*(i) +: (QW+1)] <= qc[(QW+1)*(i) +: (QW+1)] + {{QW{1'b0}}, c_qwr[i]} - c_au[6*i +: 6];
        end
      end
    end
  end

  // In-flight message latch.
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      mf_v <= 1'b0; mf_c <= 3'd0; mf_u <= 6'd0; mf_l <= 1'b0; mf_b <= 1'b0; mf_lk <= 1'b0;
    end else begin
      if (!running) begin
        mf_v <= 1'b0; mf_c <= 3'd0; mf_u <= 6'd0; mf_l <= 1'b0; mf_b <= 1'b0;
      end else if (lk_st) begin
        mf_v <= 1'b1;
        mf_c <= lk_stc;
        mf_u <= c_mu[6*lk_stc +: 6];
        mf_l <= c_ml[lk_stc];
        mf_b <= c_nm1[4*lk_stc + 3];
      end else if (lk_ack)
        mf_v <= 1'b0;
      // 3.3, 6.4: the ACK clears lp only if lp has stayed 1 since M. Any other clear of lp (a CFG) ends it.
      mf_lk <= running && (lk_st ? c_ml[lk_stc] : mf_lk && c_lp[mf_c]);
    end
  end
  // A net, so that a test Force on it is fully released.
  assign c_lpclr = {NCH{lk_ack && mf_v && mf_lk}} & (NCH'(1) << mf_c);

  // -------------------------------------------------------------- pad overlay
  // push link > ch0 SCL hold > ch0 > ... > ch7 > core (2.2). Flops only.
  always_comb begin
    pad_uo  = core_uo;
    pad_uio = core_uio;
    pad_oe  = core_oe;
    for (int p = 0; p < 8; p++)       // per pad bit: one compare per channel, ch0 still wins
      for (int i = NCH - 1; i >= 0; i--) begin
        if (c_own[i] && c_dpin[4 * i +: 4] == {1'b1, 3'(p)}) begin
          pad_uio[p] = c_pval[i];
          pad_oe[p]  = c_poe[i];
        end
        if (c_own[i] && c_dpin[4 * i +: 4] == {1'b0, 3'(p)})
          pad_uo[p] = c_pval[i];
      end
    if (c_cown[0]) begin                // ch0 I2C mode owns CPIN: pad 0, oe = hs (R10)
      pad_uio[c_cpin[2:0]] = 1'b0;
      pad_oe[c_cpin[2:0]]  = c_hs[0];
    end
    if (lk_en) begin                    // 6.1: uo[3:0] data, uio[7] toggle out, uio[6] in
      pad_uo[3:0] = lk_nib;
      pad_uio[7]  = lk_tg;
      pad_oe[7:6] = 2'b10;
    end
  end

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n)
      pstg <= 16'h0;
    else if (!running)
      pstg <= 16'h0;
    else
      pstg <= pstg_n;
  end

  wire _unused = &{1'b0, stall_c, c_cown, c_hs, c_cpin, c_bw, c_bb, c_fw, 1'b0};  // ch1..ch7 have no I2C mode

endmodule
