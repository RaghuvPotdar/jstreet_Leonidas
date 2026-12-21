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
    // CH op commit (non-timed, in the do_one clock)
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
    output logic [39:0] st_din,
    input  wire [39:0] st_dout
);

  localparam int CW = 3;              // channel field width (NCH <= 8)
  localparam int QW = 8 - CW;         // 32 entries per channel at NBANK = 1, NCH = 8

  localparam logic [2:0] F_CFGA = 3'd0;
  localparam logic [2:0] F_CFGB = 3'd1;
  localparam logic [2:0] F_PUSH = 3'd2;
  localparam logic [2:0] F_CTL  = 3'd3;
  localparam logic [2:0] F_RCV  = 3'd5;
  localparam logic [2:0] F_HLNK = 3'd6;

  localparam logic [2:0] H_IDLE  = 3'd0;
  localparam logic [2:0] H_CMD   = 3'd1;
  localparam logic [2:0] H_RD    = 3'd2;
  localparam logic [2:0] H_STB   = 3'd3;
  localparam logic [2:0] H_REPLY = 3'd4;
  localparam logic [2:0] H_WAITQ = 3'd5;
  localparam logic [2:0] H_WDATA = 3'd6;

`ifdef SIM
  // shortcut: one bank and a 3-bit channel field only, add a bank select to raise NBANK.
  initial if (NBANK != 1 || NCH < 1 || NCH > 8 || (NCH & (NCH - 1)) != 0)
    $fatal(1, "chans: NBANK must be 1 and NCH a power of two <= 8 (NBANK=%0d NCH=%0d)", NBANK, NCH);
`endif

  wire [15:0] s1 = {uio_s1, byte_s2};

  // Per-channel wires.
  logic [NCH-1:0] c_pv, c_dir, c_lflag, c_ur, c_own, c_pval, c_poe, c_push, c_qwr;
  logic [NCH-1:0] c_qne, c_qfull, c_rdclr, c_lp, c_nb, c_ackf, c_cut, c_rdy, c_ml;
  logic [32*NCH-1:0] c_slot0;
  logic [6*NCH-1:0] c_mu, c_au, c_f;
  wire  [NCH-1:0] c_lpclr;
  logic [5*NCH-1:0] c_nm1;
  logic [6*NCH-1:0] c_fc;
  // TX queue (2.1): refill requests, txstore routing, read grant.
  logic [NCH-1:0] c_rreq, c_tsw, c_twr, c_stl;
  logic [5*NCH-1:0] c_ta;
  logic [32*NCH-1:0] c_pd;
  logic        tg_v, tw_v, hl_hold, core_pl;
  logic [2:0]  tg, tw;
  wire  [31:0] tx_dout;
  // stall_c (2.1): one bit per channel, from flops only. Unused until U8 (datapath do_wait).
  wire  [NCH-1:0] stall_c = c_stl;
  logic [6*NCH-1:0] c_ty;
  logic [30*NCH-1:0] c_jst;
  logic [4*NCH-1:0] c_dpin;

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
  logic [1:0]  mf_b;

  // PUSH staging.
  logic [31:0] pstg, pstg_n, push_d;

  // Host link state.
  logic [15:0] hl_m;
  logic [3:0]  hl_stb;
  logic [2:0]  hl_tog;
  logic [1:0]  hl_lg;           // n = 1 << hl_lg
  logic        hl_on, hl_ref, hl_ev, hl_stbq, hl_rdv, hl_push;
  logic [2:0]  hl_blank, hl_st, hl_pch;
  logic [7:0]  hl_cmd, hl_dout;
  logic [31:0] hl_word;
  logic [4:0]  hl_ci, hl_last;
  logic [1:0]  hl_wi, hl_wn;

  logic [15:0] hl_m_n;
  logic [3:0]  hl_stb_n;
  logic [2:0]  hl_tog_n;
  logic [1:0]  hl_lg_n;
  logic        hl_on_n, hl_ref_n, hl_ev_n, hl_stbq_n, hl_rdv_n, hl_push_n;
  logic [2:0]  hl_blank_n, hl_st_n, hl_pch_n;
  logic [7:0]  hl_cmd_n, hl_dout_n;
  logic [31:0] hl_word_n, hl_rword;
  logic [4:0]  hl_ci_n, hl_last_n;
  logic [1:0]  hl_wi_n, hl_wn_n;

  logic        hl_det, hl_rd, hl_pop, hl_cmt;
  logic [2:0]  hl_c;
  logic [4:0]  pc16;
  logic [7:0]  status;
  logic        gnt_v;
  logic [2:0]  gnt;

  function automatic logic [7:0] chunk(input logic [31:0] w, input logic [4:0] ci,
                                       input logic [1:0] lg);
    logic [31:0] x;
    x = w >> ({3'd0, ci} << lg);
    case (lg)
      2'd0:    chunk = {7'd0, x[0]};
      2'd1:    chunk = {6'd0, x[1:0]};
      2'd2:    chunk = {4'd0, x[3:0]};
      default: chunk = x[7:0];
    endcase
  endfunction

  function automatic logic [4:0] popcount16(input logic [15:0] m);
    popcount16 = 5'd0;
    for (int i = 0; i < 16; i++)
      popcount16 = popcount16 + {4'd0, m[i]};
  endfunction

  // ---------------------------------------------------------------- channels
  for (genvar i = 0; i < NCH; i++) begin : g_ch
    wire core_push = ch_cmt && ch_fn == F_PUSH && ch_a == i && ch_l;
    // Same clock as a core PUSH to the same channel: core first, host one clock later.
    assign c_push[i]  = core_push || (hl_push && !hl_hold && hl_pch == i);
    assign c_pd[32*i +: 32] = core_push ? push_d : hl_word;
    assign c_qne[i]   = qc[(QW+1)*(i) +: (QW+1)] != '0;
    assign c_qfull[i] = qc[(QW+1)*i + QW];        // count == QD
    assign c_qwr[i]   = gnt_v && gnt == i;

    chan ch (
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
        .push_d (c_pd[32*i +: 32]),
        .rcv    (ch_cmt && ch_fn == F_RCV && ch_b == i),
        .rd_clr (c_rdclr[i]),
        .qwr    (c_qwr[i]),
        .qne    (c_qne[i]),
        .qfull  (c_qfull[i] && !c_ackf[i]),  // an ACK at this edge frees entries: keep pv (3, Store full)
        .qcut   (c_cut[i]),
        .lp_clr (c_lpclr[i]),
        .rgnt   (tg_v && tg == i),
        .pbusy  (tg_v),
        .rdat   (tx_dout),
        .rreq   (c_rreq[i]),
        .tsw    (c_tsw[i]),
        .twr    (c_twr[i]),
        .stl    (c_stl[i]),
        .ta     (c_ta[5*i +: 5]),
        .pv     (c_pv[i]),
        .slot0  (c_slot0[32*(i) +: 32]),
        .dir    (c_dir[i]),
        .nb     (c_nb[i]),
        .nm1    (c_nm1[5*(i) +: 5]),
        .lflag  (c_lflag[i]),
        .lp     (c_lp[i]),
        .ur     (c_ur[i]),
        .fc     (c_fc[6*(i) +: 6]),
        .ty     (c_ty[6*(i) +: 6]),
        .jst    (c_jst[30*(i) +: 30]),
        .own    (c_own[i]),
        .dpin   (c_dpin[4*(i) +: 4]),
        .pval   (c_pval[i]),
        .poe    (c_poe[i])
    );
  end

  // Status to the core. jc_bit and rcv_byte are separate assigns: in one block with
  // the status loop, lint sees a false loop through the datapath (UNOPTFLAT).
  assign jc_bit   = 32'(jc_sel[7:5]) < NCH && jc_sel[4:0] < 5'd30 && c_jst[30 * jc_sel[7:5] + jc_sel[4:0]];
  assign rcv_byte = 32'(ch_b) < NCH ? c_slot0[32 * ch_b + 8 * ch_byte +: 8] : 8'h00;
  always_comb begin
    ty = '0;
    for (int i = 0; i < NCH; i++)
      for (int t = 0; t < 6; t++)
        ty[8 * t + i] = c_ty[6 * i + t];
    status   = '0;
    for (int i = 0; i < NCH; i++)
      status[i] = c_dir[i] ? (c_fc[6*(i) +: 6] != 6'd34) : c_qne[i];
  end

  // PUSH staging. Rs forwarding is done by datapath (vs).
  always_comb begin
    pstg_n = pstg;
    push_d = pstg;
    if (ch_cmt && ch_fn == F_PUSH) begin
      pstg_n[8 * ch_byte +: 8] = vs;
      push_d = pstg_n;
      if (ch_l)
        pstg_n = 32'h0;
    end
  end

  // ------------------------------------------------------- txstore (2.1)
  // Refill reads: ch0 > ... > ch7 > PUSH write. A write never shares the port with a read:
  // chan drops a core PUSH then (U8: stall), the host push waits (hl_hold).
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
  RM_IHPSG13_1P_256x32_c2_bm_bist txstore (
      .A_CLK(clk), .A_MEN(tg_v || tw_v), .A_WEN(!tg_v && tw_v), .A_REN(tg_v),
      .A_ADDR(tg_v ? {tg, c_ta[5*tg +: 5]} : {tw, c_ta[5*tw +: 5]}),
      .A_DIN(c_pd[32*tw +: 32]), .A_DLY(1'b1), .A_DOUT(tx_dout), .A_BM(32'hFFFF_FFFF),
      .A_BIST_CLK(1'b0), .A_BIST_EN(1'b0), .A_BIST_MEN(1'b0), .A_BIST_WEN(1'b0),
      .A_BIST_REN(1'b0), .A_BIST_ADDR(8'h00), .A_BIST_DIN(32'h0), .A_BIST_BM(32'h0)
  );

  // ------------------------------------------------- store port and queues
  // Link read > ch0 write > ch1 > ... A full queue does not request.
  always_comb begin
    gnt_v = 1'b0;
    gnt   = 3'd0;
    for (int i = NCH - 1; i >= 0; i--)
      if (c_pv[i] && !c_qfull[i]) begin
        gnt_v = 1'b1;
        gnt   = i[2:0];
      end
    if (lk_rd || hl_rd)
      gnt_v = 1'b0;
    st_men  = lk_rd || hl_rd || gnt_v;
    st_wen  = !lk_rd && !hl_rd && gnt_v;
    st_ren  = lk_rd || hl_rd;
    st_addr = lk_rd ? {mf_c, qr[QW*(mf_c) +: QW] + lk_ri}
            : hl_rd ? {hl_c, qr[QW*(hl_c) +: QW]} : {gnt, qw[QW*(gnt) +: QW]};
    st_din  = {8'h00, c_slot0[32*(gnt) +: 32]};  // [39:32] unused: chstore.meta is removed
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
      lim = 6'(32'd32 / (32'(c_nm1[5*i + 3 +: 2]) + 1));       // 32, 16, 10, 8
      c_mu[6*i +: 6] = q > lim ? lim : q;
      c_ml[i]  = c_lp[i] && !c_pv[i] && q <= lim;
      // shortcut: the old READ pop is an ACK of 1 unit with loss 0 at the READ edge; U9 deletes it.
      c_au[6*i +: 6] = (lk_ack && mf_v && 32'(mf_c) == i) ? mf_u : {5'd0, hl_pop && 32'(hl_c) == i};
      c_ackf[i]  = c_au[6*i +: 6] != 6'd0;
      c_f[6*i +: 6] = (mf_v && !lk_ack && 32'(mf_c) == i) ? mf_u
                    : (lk_st && 32'(lk_stc) == i) ? c_mu[6*i +: 6] : 6'd0;
      c_cut[i] = q - c_au[6*i +: 6] != c_f[6*i +: 6];
    end
  end

  // ------------------------------------------------------------ push host link
  hlink hlink (
      .clk    (clk),
      .rst_n  (rst_n && running),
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
      .st_dout(st_dout[31:0]),
      .lk_st  (lk_st),
      .lk_stc (lk_stc),
      .lk_ack (lk_ack),
      .lk_rd  (lk_rd),
      .lk_ri  (lk_ri),
      .en     (lk_en),
      .nib    (lk_nib),
      .tg     (lk_tg)
  );

  // ------------------------------------------------------- old host link (HLNK)
  always_comb begin
    hl_m_n = hl_m; hl_stb_n = hl_stb; hl_tog_n = hl_tog; hl_lg_n = hl_lg;
    hl_on_n = hl_on; hl_ref_n = hl_ref; hl_stbq_n = hl_stbq; hl_rdv_n = hl_rdv;
    hl_blank_n = hl_blank; hl_st_n = hl_st; hl_cmd_n = hl_cmd; hl_dout_n = hl_dout;
    hl_word_n = hl_word; hl_ci_n = hl_ci; hl_last_n = hl_last; hl_wi_n = hl_wi;
    hl_wn_n = hl_wn; hl_push_n = hl_push; hl_pch_n = hl_pch;
    hl_rd = 1'b0; hl_pop = 1'b0; hl_c = hl_cmd[2:0]; c_rdclr = '0;
    hl_rword = hl_word;
    hl_ev_n = 1'b0;

    // Old link shim (U9 removes): a host push waits for a core PUSH to the same channel, and
    // while its entry must go to txstore and the port is taken (a refill read or a core write).
    core_pl = ch_cmt && ch_fn == F_PUSH && ch_l;
    hl_hold = (core_pl && ch_a == hl_pch)
              || (c_tsw[hl_pch] && c_fc[6*hl_pch +: 6] != 6'd34 && (tg_v || (core_pl && c_tsw[ch_a])));
    if (hl_push && !hl_hold)
      hl_push_n = 1'b0;

    // Toggle seen: 2-flop sync, compare, then the event flop hl_ev.
    hl_det = hl_on && hl_blank == 3'd0 && uio_s1[hl_tog] != hl_ref
             && (hl_st == H_IDLE || hl_st == H_WAITQ || hl_st == H_REPLY || hl_st == H_WDATA);
    if (hl_blank != 3'd0) begin
      hl_blank_n = hl_blank - 3'd1;
      hl_ref_n   = uio_s1[hl_tog];
    end else if (hl_det) begin
      hl_ref_n = uio_s1[hl_tog];
      hl_ev_n  = 1'b1;
    end

    case (hl_st)
      H_IDLE, H_WAITQ: begin
        if (hl_ev) begin
          hl_cmd_n = byte_s2;
          hl_st_n  = H_CMD;
        end else if (hl_st == H_WAITQ && c_qne[hl_c] && !hl_det)
          hl_st_n = H_CMD;              // entry written at W: read at W+1
      end
      H_CMD: begin
        hl_rdv_n  = 1'b0;
        hl_ci_n   = 5'd0;
        hl_last_n = (5'd8 >> hl_lg) - 5'd1;                         // one byte
        hl_st_n   = H_RD;
        if (hl_cmd[5:3] != 3'd0 || 32'(hl_c) >= NCH)
          hl_st_n = H_IDLE;                                         // no such channel
        else case (hl_cmd[7:6])
          2'b00: begin                                              // READ
            if (c_qne[hl_c]) begin
              hl_rd     = 1'b1;
              hl_pop    = 1'b1;
              hl_rdv_n  = 1'b1;
              hl_last_n = ({3'd0, c_nm1[5 * hl_c + 3 +: 2]} + 5'd1) * (5'd8 >> hl_lg) - 5'd1;
            end else
              hl_st_n = H_WAITQ;
          end
          2'b01: begin                                              // WRITE
            hl_word_n = 32'h0;
            hl_wi_n   = 2'd0;
            hl_wn_n   = c_nm1[5 * hl_c + 3 +: 2];
            hl_st_n   = H_WDATA;
          end
          2'b10: hl_word_n = {24'd0, status};                       // STATUS
          default: begin                                            // CHSTAT
            c_rdclr[hl_c] = c_dir[hl_c];                            // TX: clear L and UR
            if (c_dir[hl_c])
              // [4:0] count, 31 for 31..34 (U7; U9 removes CHSTAT).
              hl_word_n = {24'd0, c_lflag[hl_c], c_ur[hl_c], c_fc[6*(hl_c) +: 6] != 6'd34,
                           c_fc[6*(hl_c) + 5] ? 5'd31 : c_fc[6*(hl_c) +: 5]};
            else begin
              // RX: [4:0] bits-1 = the channel's current N (every stored unit has it, section 3).
              // Queue empty: [7] = lp with pv = 0 (the loss is after the stored units, 3.3). U9 removes CHSTAT.
              hl_word_n = {24'd0, c_lp[hl_c] && !c_pv[hl_c], 1'b0, c_qne[hl_c], 5'd0};
              hl_rd     = c_qne[hl_c];
              hl_rdv_n  = c_qne[hl_c];
            end
          end
        endcase
      end
      H_RD: begin
        if (hl_rdv)
          hl_rword = (hl_cmd[7:6] == 2'b00) ? st_dout[31:0]
                   : {hl_word[31:8], 2'b00, hl_word[5], c_nm1[5*(hl_c) +: 5]};  // N of the channel (no meta)
        hl_word_n = hl_rword;
        hl_dout_n = chunk(hl_rword, 5'd0, hl_lg);
        hl_st_n   = H_STB;
      end
      H_STB: begin
        hl_stbq_n = !hl_stbq;
        hl_st_n   = (hl_ci == hl_last) ? H_IDLE : H_REPLY;
      end
      H_REPLY: begin
        if (hl_ev) begin
          hl_ci_n   = hl_ci + 5'd1;
          hl_dout_n = chunk(hl_word, hl_ci + 5'd1, hl_lg);
          hl_st_n   = H_STB;
        end
      end
      H_WDATA: begin
        if (hl_ev) begin
          hl_word_n[8 * hl_wi +: 8] = byte_s2;
          hl_wi_n = hl_wi + 2'd1;
          if (hl_wi == hl_wn) begin
            hl_push_n = 1'b1;
            hl_pch_n  = hl_c;
            hl_st_n   = H_IDLE;
          end
        end
      end
      default: hl_st_n = H_IDLE;
    endcase

    // HLNK: Mask = {Rs uio, Rp uo}. Rd[7:4] strobe, Rd[3] enable, Rd[2:0] toggle.
    hl_cmt = ch_cmt && ch_fn == F_HLNK;
    pc16   = popcount16({vs, vp});
    if (hl_cmt) begin
      hl_m_n     = {vs, vp};
      hl_stb_n   = vd[7:4];
      hl_tog_n   = vd[2:0];
      hl_lg_n    = pc16 == 5'd8 ? 2'd3 : pc16 == 5'd4 ? 2'd2 : pc16 == 5'd2 ? 2'd1 : 2'd0;
      hl_on_n    = vd[3] && (pc16 == 5'd1 || pc16 == 5'd2 || pc16 == 5'd4 || pc16 == 5'd8)
                   && !hl_m_n[vd[7:4]] && !hl_m_n[{1'b1, vd[2:0]}] && vd[7:4] != {1'b1, vd[2:0]};
      hl_st_n    = H_IDLE;
      hl_dout_n  = 8'h00;
      hl_ci_n    = 5'd0;
      hl_ev_n    = 1'b0;
      hl_blank_n = 3'd4;                // pads move at C+1, then 2 sync flops
      hl_ref_n   = uio_s1[vd[2:0]];
      // Strobe baseline = the pad value after this edge, so no strobe edge.
      hl_stbq_n  = vd[7] ? pad_uio[vd[6:4]] : pad_uo[vd[6:4]];
    end
  end

  // Queue pointers.
  always_ff @(posedge clk) begin
    for (int i = 0; i < NCH; i++) begin
      if (!rst_n || !running) begin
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
  always_ff @(posedge clk) begin
    if (!rst_n || !running) begin
      mf_v <= 1'b0; mf_c <= 3'd0; mf_u <= 6'd0; mf_l <= 1'b0; mf_b <= 2'd0;
    end else if (lk_st) begin
      mf_v <= 1'b1;
      mf_c <= lk_stc;
      mf_u <= c_mu[6*lk_stc +: 6];
      mf_l <= c_ml[lk_stc];
      mf_b <= c_nm1[5*lk_stc + 3 +: 2];
    end else if (lk_ack)
      mf_v <= 1'b0;
    // 3.3, 6.4: the ACK clears lp only if lp has stayed 1 since M. Any other clear of lp (a CFG) ends it.
    mf_lk <= rst_n && running && (lk_st ? c_ml[lk_stc] : mf_lk && c_lp[mf_c]);
  end
  // A net, so that a test Force on it is fully released.
  assign c_lpclr = {NCH{lk_ack && mf_v && mf_lk}} & (NCH'(1) << mf_c);

  // -------------------------------------------------------------- pad overlay
  // old HLNK > push link > ch0 > ... > ch7 > core. Flops only. Old HLNK and the push link
  // are not on together (program rule, 6.1); old HLNK wins so that its tests do not change.
  always_comb begin
    logic [3:0] j;
    pad_uo  = core_uo;
    pad_uio = core_uio;
    pad_oe  = core_oe;
    for (int i = NCH - 1; i >= 0; i--)
      if (c_own[i]) begin
        if (c_dpin[4 * i + 3]) begin
          pad_uio[c_dpin[4 * i +: 3]] = c_pval[i];
          pad_oe[c_dpin[4 * i +: 3]]  = c_poe[i];
        end else
          pad_uo[c_dpin[4 * i +: 3]] = c_pval[i];
      end
    if (lk_en) begin                    // 6.1: uo[3:0] data, uio[7] toggle out, uio[6] in
      pad_uo[3:0] = lk_nib;
      pad_uio[7]  = lk_tg;
      pad_oe[7:6] = 2'b10;
    end
    j = 4'd0;
    for (int p = 0; p < 16; p++) begin
      if (hl_on && (hl_m[p] || 32'(hl_stb) == p)) begin
        if (p < 8)
          pad_uo[p] = hl_m[p] ? hl_dout[j[2:0]] : hl_stbq;
        else begin
          pad_uio[p - 8] = hl_m[p] ? hl_dout[j[2:0]] : hl_stbq;
          pad_oe[p - 8]  = 1'b1;
        end
      end
      if (hl_m[p])
        j = j + 4'd1;
    end
    if (hl_on)
      pad_oe[hl_tog] = 1'b0;
  end

  always_ff @(posedge clk) begin
    if (!rst_n || !running) begin
      pstg <= 32'h0;
      hl_m <= 16'h0; hl_stb <= 4'd0; hl_tog <= 3'd0; hl_lg <= 2'd0; hl_on <= 1'b0;
      hl_ref <= 1'b0; hl_ev <= 1'b0; hl_stbq <= 1'b0; hl_rdv <= 1'b0; hl_push <= 1'b0;
      hl_blank <= 3'd0; hl_st <= H_IDLE; hl_pch <= 3'd0; hl_cmd <= 8'h00;
      hl_dout <= 8'h00; hl_word <= 32'h0; hl_ci <= 5'd0; hl_last <= 5'd0;
      hl_wi <= 2'd0; hl_wn <= 2'd0;
    end else begin
      pstg <= pstg_n;
      hl_m <= hl_m_n; hl_stb <= hl_stb_n; hl_tog <= hl_tog_n; hl_lg <= hl_lg_n;
      hl_on <= hl_on_n; hl_ref <= hl_ref_n; hl_ev <= hl_ev_n; hl_stbq <= hl_stbq_n;
      hl_rdv <= hl_rdv_n; hl_push <= hl_push_n; hl_blank <= hl_blank_n; hl_st <= hl_st_n;
      hl_pch <= hl_pch_n; hl_cmd <= hl_cmd_n; hl_dout <= hl_dout_n; hl_word <= hl_word_n;
      hl_ci <= hl_ci_n; hl_last <= hl_last_n; hl_wi <= hl_wi_n; hl_wn <= hl_wn_n;
    end
  end

  wire _unused = &{1'b0, st_dout[39:32], stall_c, 1'b0};

endmodule
