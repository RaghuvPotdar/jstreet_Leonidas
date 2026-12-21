/*
 * Copyright (c) 2026 Raghuv Potdar
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

// Push host link sender (docs/channels.md sections 5, 6). Edge names are pad edges:
// a flop here that changes at edge E is on the pad flop at E + 1 (chans overlay, datapath pad).
// So: nib loads transfer i at M + (i-1)R (pad P_i), tg flips at P_i + R/2 - 1.
// The message content is in chans (mf_*): lk_st latches it at M, lk_ack frees it at K.
module hlink (
    input  wire        clk,
    input  wire        rst_n,       // asynchronous
    input  wire        running,     // 0: synchronous clear
    input  wire        s6,          // s1(uio6) after the last edge
    // CTL link load, the clock before the commit edge C (Rs[6] = 1), with Rd.
    input  wire        ld,
    input  wire [7:0]  ld_v,
    // Channels (flops after the last edge).
    input  wire [7:0]  c_rdy,
    input  wire [7:0]  c_ml,
    input  wire        mf_v,        // a message is latched and not ACKed
    input  wire [2:0]  mf_c,
    input  wire [5:0]  mf_u,
    input  wire        mf_l,
    input  wire [1:0]  mf_b,        // bpu - 1
    input  wire [31:0] st_dout,
    output logic       lk_st,
    output logic [2:0] lk_stc,
    output logic       lk_ack,
    output logic       lk_rd,
    output logic [4:0] lk_ri,
    output logic       en,
    output logic [3:0] nib,
    output logic       tg
);

  localparam logic [1:0] S_IDLE = 2'd0;
  localparam logic [1:0] S_SEND = 2'd1;
  localparam logic [1:0] S_WIN  = 2'd2;   // ACK window O + 1 .. O + W (qt counts it down)

  logic [1:0]  st, st_n;
  logic [1:0]  rl, wl;                    // rate log: R = 4 << rl; ACK wait: W = 256 << 2*wl
  logic [14:0] qt;                        // IDLE: quiet time left (section 5); WIN: ACK window left
  logic [1:0]  sn, sn_n;                  // sends of the message without an ACK (6.4)
  logic        gw, gw_n;                  // give-up: wait for s1(uio6) high (6.4)
  logic [6:0]  xi;                        // transfer 1..L
  logic [4:0]  ph;                        // clocks since the transfer load
  logic [3:0]  hb;                        // high nibble of the current byte
  logic [1:0]  bi;                        // byte in unit
  logic [2:0]  sc;                        // scan start
  logic [4:0]  ri;                        // unit of the message
  logic        p6;                        // s6 one clock earlier (ACK = rise)
  logic        seq, bz, en_n, tg_n, seq_n, bz_n;
  logic [3:0]  nib_n, hb_n;
  logic [6:0]  xi_n;
  logic [4:0]  ph_n, ri_n;
  logic [1:0]  bi_n;
  logic [2:0]  sc_n, stc;
  logic        start;

  wire [5:0] r     = 6'd4 << rl;
  wire [5:0] cnt   = 6'(mf_u * ({4'd0, mf_b} + 6'd1));
  wire [6:0] last  = 7'd3 + {cnt, 1'b0};
  wire       go    = en && qt == 15'd0 && !s6;  // start rule: s1(uio6) = 0 after M - 1
  // Resend of the unACKed message, first (busy, link load, give-up) or at the timeout O + W + 1.
  wire       re    = go && mf_v && !ld && !gw && (st == S_IDLE || (st == S_WIN && qt == 15'd0 && sn != 2'd3));
  wire [7:0] dbyte = st_dout[8 * bi +: 8];

  // Scan from sc (6.3).
  always_comb begin
    logic [2:0] c;
    logic       f;
    f = 1'b0;
    stc = 3'd0;
    for (int k = 0; k < 8; k++) begin
      c = sc + k[2:0];
      if (!f && c_rdy[c]) begin
        f = 1'b1;
        stc = c;
      end
    end
    start = st == S_IDLE && go && !mf_v && f && !ld;
  end

  // Outputs are copies: a test Force on the chans nets must not reach the state here.
  assign lk_st  = start;
  assign lk_stc = stc;

  wire ack = st == S_WIN && s6 && !p6;
  assign lk_ack = ack;
  wire rd = st == S_SEND && ph == r[4:0] - 5'd2 && xi[0] && xi >= 7'd3 && xi < last;
  assign lk_rd  = rd;
  assign lk_ri  = ri;

  always_comb begin
    st_n = st; en_n = en; tg_n = tg; seq_n = seq; bz_n = bz; nib_n = nib; hb_n = hb;
    xi_n = xi; ph_n = ph + 5'd1; ri_n = ri; bi_n = bi; sc_n = sc; sn_n = sn; gw_n = gw;
    case (st)
      S_IDLE: if (gw && s6) gw_n = 1'b0;
      S_SEND: begin
        bz_n = bz || s6;
        if (ph == r[5:1] - 5'd1)
          tg_n = !tg;
        if (xi == last) begin
          if (ph == r[5:1] + 5'd2)              // clock after edge T + 1: last busy sample
            st_n = (bz || s6) ? S_IDLE : S_WIN;  // busy: not taken, resend from IDLE (re)
        end else if (ph == r[4:0] - 5'd1) begin
          xi_n = xi + 7'd1;
          ph_n = 5'd0;
          case (xi_n)
            7'd2: nib_n = {seq, 1'b0, cnt[5:4]};
            7'd3: nib_n = cnt[3:0];
            default: if (!xi_n[0]) begin         // low nibble, store read done 2 clocks ago
              nib_n = dbyte[3:0];
              hb_n  = dbyte[7:4];
              bi_n  = bi == mf_b ? 2'd0 : bi + 2'd1;
              ri_n  = bi == mf_b ? ri + 5'd1 : ri;
            end else
              nib_n = hb;
          endcase
        end
      end
      S_WIN: if (ack) begin                      // S <= O + W: wins over the timeout
        st_n  = S_IDLE;
        seq_n = !seq;
        sc_n  = mf_c + 3'd1;
      end else if (qt == 15'd0) begin            // no ACK by O + W: resend (re), or give up after 3
        st_n  = S_IDLE;
        gw_n  = sn == 2'd3 && !s6;               // a high here (no rise) is the give-up high
      end
      default: st_n = S_IDLE;
    endcase
    if (start || re) begin
      st_n  = S_SEND;
      nib_n = start ? {c_ml[stc], stc} : {mf_l, mf_c};
      xi_n = 7'd1; ph_n = 5'd0; ri_n = 5'd0; bi_n = 2'd0; bz_n = 1'b0;
      sn_n = (start || sn == 2'd3) ? 2'd1 : sn + 2'd1;  // a busy 3rd send is a give-up too
    end
    // CTL link load at C: wins over a start; aborts a send (the message stays unACKed, re);
    // the send count restarts and the give-up wait ends. uio[7]: 0 at enable, kept while the link stays on.
    if (ld) begin
      st_n = S_IDLE; en_n = ld_v[3]; tg_n = tg && en && ld_v[3]; sc_n = 3'd0; sn_n = 2'd0; gw_n = 1'b0;
    end
  end

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      st <= S_IDLE; en <= 1'b0; tg <= 1'b0; seq <= 1'b0; bz <= 1'b0; nib <= 4'd0; hb <= 4'd0;
      xi <= 7'd0; ph <= 5'd0; ri <= 5'd0; bi <= 2'd0; sc <= 3'd0; rl <= 2'd0; wl <= 2'd0;
      qt <= 15'd0; p6 <= 1'b0; sn <= 2'd0; gw <= 1'b0;
    end else if (!running) begin
      st <= S_IDLE; en <= 1'b0; tg <= 1'b0; seq <= 1'b0; bz <= 1'b0; nib <= 4'd0; hb <= 4'd0;
      xi <= 7'd0; ph <= 5'd0; ri <= 5'd0; bi <= 2'd0; sc <= 3'd0; rl <= 2'd0; wl <= 2'd0;
      qt <= 15'd0; p6 <= 1'b0; sn <= 2'd0; gw <= 1'b0;
    end else begin
      st <= st_n; en <= en_n; tg <= tg_n; seq <= seq_n; bz <= bz_n; nib <= nib_n; hb <= hb_n;
      xi <= xi_n; ph <= ph_n; ri <= ri_n; bi <= bi_n; sc <= sc_n; p6 <= s6; sn <= sn_n; gw <= gw_n;
      if (ld) begin
        rl <= ld_v[1:0];
        wl <= ld_v[5:4];
        qt <= 15'd256 << {ld_v[5:4], 1'b0};
      end else if (st == S_SEND && st_n == S_WIN)
        qt <= (15'd256 << {wl, 1'b0}) - 15'd1;   // 0 in the clock after O + W
      else if (ack)
        qt <= 15'd0;
      else if (qt != 15'd0)
        qt <= qt - 15'd1;
    end
  end

  wire _unused = &{1'b0, ld_v[7:6], ld_v[2], 1'b0};

endmodule
