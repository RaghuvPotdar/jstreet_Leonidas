/*
 * Copyright (c) 2026 Raghuv Potdar
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

// One generic I/O channel (docs/channels.md section 2). RX or TX.
// The channel moves bits between one pin and a queue. Every output is a
// flop or logic of flops. The RX queue pointers and the SRAM port are in
// chans.sv. An RX channel uses TX FIFO entry 0 as slot 0.
module chan (
    input  wire        clk,
    input  wire        rst_n,
    input  wire        running,
    input  wire [15:0] s1,        // input space: [7:0] ui_in (byte_s2), [15:8] uio_s1
    input  wire        cfga,
    input  wire        cfgb,
    input  wire [7:0]  vp,
    input  wire [7:0]  vs,
    input  wire [7:0]  vd,
    input  wire        ctl,       // this channel is in the CTL mask
    input  wire [7:0]  ctl_v,     // CTL Rs
    input  wire        push,      // one push per clock (core first, host later)
    input  wire [31:0] push_d,
    input  wire        rcv,       // RCV of this channel: uv <- 0
    input  wire        rd_clr,    // host CHSTAT: clear L (and UR)
    input  wire        qwr,       // the queue write of slot 0 is in this clock
    input  wire        qne,       // RX queue not empty
    input  wire        qfull,     // RX queue full
    output logic       pv,
    output logic [31:0] slot0,
    output logic [7:0] meta,
    output logic       dir,
    output logic [4:0] nm1,
    output logic       lflag,
    output logic       lnext,     // RX: a unit was lost after the last accepted one
    output logic       ur,
    output logic [2:0] fc,
    output logic [5:0] ty,        // WAIT types: [0] D [1] E [2] A [3] I [4] F [5] RB
    output logic [29:0] jst,      // JC indices 0..29
    output logic       own,
    output logic [3:0] dpin,
    output logic       pval,
    output logic       poe
);

  // Config.
  logic [1:0]  mode;
  logic [3:0]  cpin, gpin;
  logic [7:0]  b;
  logic        se, il, ge, gpol, msb, od, nb, pd, rs, rv, fb;
  // State.
  logic        run;
  logic [5:0]  k;          // RX: bits in the unit. TX: bits launched.
  logic [7:0]  t;          // period counter
  logic [1:0]  ph;         // period SE: RX 0 start, 1 data. TX 0 start, 1 data, 2 stop.
  logic [31:0] sh;
  logic        q, cprev, dprev;
  logic        st;         // RX period: locked. TX: a unit is loaded.
  logic        txd;        // TX: a data unit (not an idle unit) is shifting
  logic        pk, pki;    // TX clock mode: a unit is peeked (not popped); the peek saw an empty FIFO
  logic        uv;
  logic [4:0]  mbits;
  logic        mp, ml;
  logic [3:0][31:0] f;
  logic [1:0]  fr;

  logic [1:0]  mode_n;
  logic [3:0]  dpin_n, cpin_n, gpin_n;
  logic [7:0]  b_n;
  logic        dir_n, se_n, il_n, ge_n, gpol_n, msb_n, od_n, nb_n, pd_n, rs_n, rv_n, fb_n;
  logic [4:0]  nm1_n;
  logic        run_n;
  logic [5:0]  k_n;
  logic [7:0]  t_n;
  logic [1:0]  ph_n;
  logic [31:0] sh_n;
  logic        pk_n, pki_n;
  logic        q_n, st_n, txd_n, uv_n, pv_n, lnext_n, lflag_n, ur_n;
  logic [4:0]  mbits_n;
  logic        mp_n, ml_n;
  logic [3:0][31:0] f_n;
  logic [1:0]  fr_n;
  logic [2:0]  fc_n;

  logic        din, cin, gin, act, rise, fall, medge, oedge, dedge;
  logic [7:0]  half;
  logic [5:0]  n;
  logic        take, relock, done, part, load, peek, fne, qdrop;
  logic [1:0]  wi;
  logic [31:0] unit, head, idle_u;
  logic [4:0]  kbits;

  // Bit j of the unit that is sent j-th (MSB first sends bit N-1 first).
  function automatic logic txbit(input logic [31:0] w, input logic [5:0] j,
                                 input logic m, input logic [4:0] nm);
    logic [4:0] i;
    i = m ? nm - j[4:0] : j[4:0];
    txbit = w[i];
  endfunction

  assign din   = s1[dpin];
  assign cin   = s1[cpin];
  assign gin   = s1[gpin];
  assign act   = run && (!ge || gin == gpol);
  assign rise  = cin && !cprev;
  assign fall  = !cin && cprev;
  assign medge = (mode[0] && rise) || (mode[1] && fall);
  assign oedge = (mode[1] && rise) || (mode[0] && fall);
  assign dedge = din != dprev;
  assign half  = (b == 8'h00) ? 8'd128 : {1'b0, b[7:1]};
  assign n     = {1'b0, nm1} + 6'd1;
  assign fne   = fc != 3'd0;
  assign head  = f[fr];
  assign idle_u = il ? 32'hFFFF_FFFF : 32'h0000_0000;

  assign slot0 = f[0];
  assign meta  = {1'b0, ml, mp, mbits};
  // TX owns DPIN while active, or while PD drives the head (clock modes).
  assign own   = dir && run && (act || (pd && mode != 2'b00));
  assign pval  = (od && dpin[3]) ? 1'b0 : q;
  assign poe   = (od && dpin[3]) ? !q : 1'b1;

  assign ty  = {1'b0,                                   // RB: response slot not built (phase 3)
                dir ? fne : qne,                         // F
                !act,                                    // I
                act,                                     // A
                dir ? (!fne && !txd) : (k == 6'd0 && !pv), // E
                dir ? (fc != 3'd4) : uv};                // D
  assign jst = {ur, lflag, ty[5], ty[4], ty[2], ty[1], ty[0], f[0][22:0]};

  always_comb begin
    mode_n = mode; dpin_n = dpin; cpin_n = cpin; gpin_n = gpin; b_n = b;
    dir_n = dir; se_n = se; il_n = il; ge_n = ge; gpol_n = gpol; msb_n = msb;
    od_n = od; nb_n = nb; pd_n = pd; rs_n = rs; rv_n = rv; fb_n = fb; nm1_n = nm1;
    run_n = run; k_n = k; t_n = t; ph_n = ph; sh_n = sh; q_n = q; st_n = st;
    txd_n = txd; pk_n = pk; pki_n = pki; uv_n = uv; pv_n = pv; lnext_n = lnext; lflag_n = lflag; ur_n = ur;
    mbits_n = mbits; mp_n = mp; ml_n = ml;
    for (int i = 0; i < 4; i++) f_n[i] = f[i];
    fr_n = fr; fc_n = fc;
    take = 1'b0; relock = 1'b0; done = 1'b0; part = 1'b0; load = 1'b0; peek = 1'b0;
    wi = 2'd0;
    unit = sh; kbits = 5'd0;

    // Flag clears first; event sets below win in the same clock.
    if (rcv)
      uv_n = 1'b0;
    if (ctl && ctl_v[2]) begin
      uv_n = 1'b0; lflag_n = 1'b0; ur_n = 1'b0;
    end
    if (rd_clr) begin
      lflag_n = 1'b0;
      if (dir) ur_n = 1'b0;
    end

    // RX queue write or full drop of the unit in slot 0.
    qdrop = pv && qfull && !qwr;
    if (qwr || qdrop)
      pv_n = 1'b0;
    if (qdrop) begin
      lflag_n = 1'b1;
      lnext_n = 1'b1;
    end

    if (!dir) begin
      // ------------------------------------------------------------ RX
      if (mode != 2'b00) begin
        take = act && medge;
      end else if (act) begin
        // Period: relock on each data edge. SE: lock on a change to ~IL.
        relock = st ? dedge : (se ? (dedge && din != il) : 1'b1);
        take   = (st && t == 8'h00) || (relock && half == 8'd1);
        if (st)     t_n = t - 8'd1;
        if (take)   t_n = b - 8'd1;
        if (relock && half != 8'd1) t_n = half - 8'd2;
        if (relock) st_n = 1'b1;
      end
      if (!act) begin
        st_n = 1'b0;
        ph_n = 2'd0;
        if (k != 6'd0) begin            // gate inactive: partial unit
          done  = 1'b1;
          part  = 1'b1;
          unit  = sh;
          kbits = k[4:0] - 5'd1;
        end
      end else if (take) begin
        if (mode == 2'b00 && se && ph == 2'd0)
          ph_n = 2'd1;                   // start bit: not stored
        else begin
          unit = msb ? {sh[30:0], din} : ((sh >> 1) | ({31'd0, din} << nm1));
          sh_n = unit;
          k_n  = k + 6'd1;
          if (k + 6'd1 == n) begin
            done  = 1'b1;
            kbits = nm1;
            if (mode == 2'b00 && se) begin
              st_n = 1'b0;
              ph_n = 2'd0;
            end
          end
        end
      end
      if (done) begin
        sh_n = 32'h0;
        k_n  = 6'd0;
        if (nb) begin
          if (uv && !rcv) lflag_n = 1'b1;  // an RCV in this clock reads the old unit: no loss
          f_n[0] = unit;
          uv_n   = 1'b1;
        end else if (pv_n) begin       // previous unit still waits: drop
          lflag_n = 1'b1;
          lnext_n = 1'b1;
        end else begin
          f_n[0]  = unit;
          uv_n    = 1'b1;
          pv_n    = 1'b1;
          mbits_n = kbits;
          mp_n    = part;
          ml_n    = lnext_n;
          lnext_n = 1'b0;
        end
      end
    end else begin
      // ------------------------------------------------------------ TX
      if (!act) begin
        st_n  = 1'b0;
        txd_n = 1'b0;
        pk_n  = 1'b0;                    // a peeked unit stays in the FIFO
        k_n   = 6'd0;
        ph_n  = 2'd0;
        q_n   = (pd && mode != 2'b00 && fne) ? txbit(head, 6'd0, msb, nm1) : il;
      end else if (mode != 2'b00) begin
        // Clock modes. A load point (activation, the N-th MODE edge, the FB opposite
        // edge) only peeks: q = bit 0 of the head, or IL if the FIFO is empty.
        // The first MODE edge after it commits the unit: pop, or an idle unit and UR.
        peek = !st;
        if (st && pk) begin
          if (medge) begin
            pk_n = 1'b0;
            if (!pki && fne) begin
              sh_n  = head;
              txd_n = 1'b1;
              fr_n  = fr + 2'd1;
              fc_n  = fc - 3'd1;
            end else begin
              sh_n  = idle_u;
              txd_n = 1'b0;
              ur_n  = 1'b1;
            end
            if (n != 6'd1) begin
              q_n = txbit(sh_n, 6'd1, msb, nm1);
              k_n = 6'd2;
            end else if (fb)
              k_n = 6'd2;                // FB: this was the N-th MODE edge
            else
              peek = 1'b1;               // N = 1: this is also the next load point
          end
        end else if (st) begin
          if (k < n) begin
            if (medge) begin
              q_n = txbit(sh, k, msb, nm1);
              k_n = k + 6'd1;
            end
          end else if (!fb) begin
            if (medge) peek = 1'b1;
          end else if (k == n) begin
            if (medge) k_n = n + 6'd1;   // FB: the N-th MODE edge samples the last bit
          end else if (oedge)
            peek = 1'b1;                 // FB: bit 0 on the opposite edge after it
        end
        if (peek) begin
          st_n  = 1'b1;
          pk_n  = 1'b1;
          pki_n = fc_n == 3'd0;          // a later PUSH does not fill this unit
          txd_n = 1'b0;
          k_n   = 6'd1;
          q_n   = (fc_n != 3'd0) ? txbit(f[fr_n], 6'd0, msb, nm1) : il;
        end
      end else if (!st) begin
        load = !se || fne;               // period activation is a load point
      end else if (t != 8'h00) begin
        t_n = t - 8'd1;
      end else begin
        t_n = b - 8'd1;
        if (!se) begin
          if (k != n) begin
            q_n = txbit(sh, k, msb, nm1);
            k_n = k + 6'd1;
          end else
            load = 1'b1;
        end else if (ph == 2'd0) begin
          q_n  = txbit(sh, 6'd0, msb, nm1);
          k_n  = 6'd1;
          ph_n = 2'd1;
        end else if (ph == 2'd1) begin
          if (k != n) begin
            q_n = txbit(sh, k, msb, nm1);
            k_n = k + 6'd1;
          end else begin
            q_n  = il;                   // stop bit
            ph_n = 2'd2;
          end
        end else if (fne)
          load = 1'b1;
        else begin
          st_n  = 1'b0;                  // idle until the next push
          txd_n = 1'b0;
          q_n   = il;
        end
      end
      if (load) begin
        st_n = 1'b1;
        t_n  = b - 8'd1;
        if (fne) begin
          sh_n  = head;
          txd_n = 1'b1;
          fr_n  = fr + 2'd1;
          fc_n  = fc - 3'd1;
        end else begin
          sh_n  = idle_u;
          txd_n = 1'b0;
          if (!se) ur_n = 1'b1;
        end
        if (se) begin
          q_n  = !il;                    // start bit
          ph_n = 2'd0;
          k_n  = 6'd0;
        end else begin
          q_n = txbit(sh_n, 6'd0, msb, nm1);
          k_n = 6'd1;
        end
      end
      if (ctl && ctl_v[3]) begin
        fc_n = 3'd0;                     // flush
        if (pk_n) begin                  // a peeked unit lost its entry: send an idle unit
          pki_n = 1'b1;
          q_n   = il;
        end
      end
      if (push) begin
        if (fc_n == 3'd4)
          lflag_n = 1'b1;                // full: dropped
        else begin
          wi = fr_n + fc_n[1:0];
          f_n[wi] = push_d;
          fc_n = fc_n + 3'd1;
        end
      end
    end

    // CTL start/stop: drop a partial unit, do not write it. Stop wins.
    if (ctl && (ctl_v[0] || ctl_v[1])) begin
      run_n = ctl_v[0] && !ctl_v[1];
      k_n = 6'd0; t_n = 8'h00; ph_n = 2'd0; sh_n = 32'h0; st_n = 1'b0;
      txd_n = 1'b0; pk_n = 1'b0; q_n = il;
    end
    if (ctl && ctl_v[4])
      rv_n = ctl_v[5];

    if (cfga) begin
      dpin_n = vp[3:0]; cpin_n = vp[7:4]; gpin_n = vs[3:0]; ge_n = vs[4]; b_n = vd;
    end
    if (cfgb) begin
      nm1_n = vp[4:0]; msb_n = vp[5]; mode_n = vp[7:6];
      dir_n = vs[0]; gpol_n = vs[1]; se_n = vs[2]; il_n = vs[3]; od_n = vs[4];
      nb_n = vd[0]; pd_n = vd[1]; rs_n = vd[2]; rv_n = vd[3]; fb_n = vd[4];
    end
    if (cfga || cfgb) begin
      // Channel stops. FIFO, pv, uv, k and flags clear.
      run_n = 1'b0; k_n = 6'd0; t_n = 8'h00; ph_n = 2'd0; sh_n = 32'h0;
      st_n = 1'b0; txd_n = 1'b0; pk_n = 1'b0; uv_n = 1'b0; pv_n = 1'b0; lnext_n = 1'b0;
      lflag_n = 1'b0; ur_n = 1'b0; fr_n = 2'd0; fc_n = 3'd0;
      q_n = cfgb ? vs[3] : il;
    end
  end

  always_ff @(posedge clk) begin
    if (!rst_n || !running) begin
      // Channels are cleared while the core is not running.
      dir <= 1'b0; dpin <= 4'd0; mode <= 2'b00; cpin <= 4'd0; b <= 8'h00;
      se <= 1'b0; il <= 1'b0; ge <= 1'b0; gpol <= 1'b0; gpin <= 4'd0;
      nm1 <= 5'd0; msb <= 1'b0; od <= 1'b0; nb <= 1'b0; pd <= 1'b0;
      rs <= 1'b0; rv <= 1'b0; fb <= 1'b0;
      run <= 1'b0; k <= 6'd0; t <= 8'h00; ph <= 2'd0; sh <= 32'h0; q <= 1'b0;
      cprev <= 1'b0; dprev <= 1'b0; st <= 1'b0; txd <= 1'b0; uv <= 1'b0;
      pk <= 1'b0; pki <= 1'b0;
      pv <= 1'b0; lnext <= 1'b0; lflag <= 1'b0; ur <= 1'b0;
      mbits <= 5'd0; mp <= 1'b0; ml <= 1'b0;
      for (int i = 0; i < 4; i++) f[i] <= 32'h0;
      fr <= 2'd0; fc <= 3'd0;
    end else begin
      dir <= dir_n; dpin <= dpin_n; mode <= mode_n; cpin <= cpin_n; b <= b_n;
      se <= se_n; il <= il_n; ge <= ge_n; gpol <= gpol_n; gpin <= gpin_n;
      nm1 <= nm1_n; msb <= msb_n; od <= od_n; nb <= nb_n; pd <= pd_n;
      rs <= rs_n; rv <= rv_n; fb <= fb_n;
      run <= run_n; k <= k_n; t <= t_n; ph <= ph_n; sh <= sh_n; q <= q_n;
      cprev <= cin; dprev <= din; st <= st_n; txd <= txd_n; uv <= uv_n;
      pk <= pk_n; pki <= pki_n;
      pv <= pv_n; lnext <= lnext_n; lflag <= lflag_n; ur <= ur_n;
      mbits <= mbits_n; mp <= mp_n; ml <= ml_n;
      for (int i = 0; i < 4; i++) f[i] <= f_n[i];
      fr <= fr_n; fc <= fc_n;
    end
  end

  wire _unused = &{1'b0, rs, rv, vs[7:5], ctl_v[7:6], 1'b0};  // c and reserved bits: decoded in chans

endmodule
