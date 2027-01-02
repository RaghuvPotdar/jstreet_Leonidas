/*
 * Copyright (c) 2026 Raghuv Potdar
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

// One generic I/O channel (docs/channels.md section 2). RX or TX.
// The channel moves bits between one pin and a queue. Every output is a
// flop or logic of flops. The RX queue pointers and the SRAM ports are in
// chans.sv. TX queue (2.1): 2 flop entries + 32 txstore entries. Units are 1..16 bits. An RX channel
// uses flop entry 0 as slot 0.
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
    input  wire        push,      // core PUSH with l = 1 to this channel
    input  wire [15:0] push_d,
    input  wire        rcv,       // RCV of this channel: uv <- 0
    input  wire        qwr,       // the queue write of slot 0 is in this clock
    input  wire        qne,       // RX queue not empty
    input  wire        qfull,     // RX queue full and no ACK frees entries at this edge
    input  wire        qcut,      // a CFG at this edge drops stored units (3.5: qc after the ACK > f)
    input  wire        lp_clr,    // ACK of a message with loss = 1: lp <- 0 (section 3.3)
    input  wire        rgnt,      // txstore read of this channel granted at this edge (2.1)
    input  wire        pbusy,     // a refill read takes the txstore port in this clock
    input  wire [15:0] rdat,      // txstore dout: the read granted at the last edge
    output logic       rreq,      // refill read request, from flops
    output logic       twr,       // the push of this clock is written to txstore
    output logic       stl,       // stall_c: from flops only (2.1, used by U8)
    output logic [4:0] ta,        // txstore entry: read pointer (rreq) or write pointer
    output logic       pv,
    output logic [15:0] slot0,
    output logic       dir,
    output logic       nb,        // RX: core only, never stored or sent (6.3 ready)
    output logic [3:0] nm1,       // N - 1 (CFGB Rp[3:0])
    output logic       lp,        // RX: a loss not yet reported (section 3)
    output logic [5:0] ty,        // WAIT types: [0] D [1] E [2] A [3] I [4] F [5] RB
    output logic [29:0] jst,      // JC indices 0..29
    output logic       own,
    output logic [3:0] dpin,
    output logic [3:0] cpin,
    output logic       hold,      // clock hold: this channel pulls the CPIN pad low
    output logic       pval,
    output logic       poe
);

  // Config.
  logic [1:0]  mode;
  logic [3:0]  gpin;
  logic [7:0]  b;
  logic [2:0]  e;          // B exponent: B = (b = 0 ? 256 : b) << e
  logic        se, il, ge, gpol, msb, od, pd, wl, ld, fb, ck;
  // State.
  logic        run;
  logic [4:0]  k;          // RX: bits in the unit. TX: bits launched.
  logic [14:0] t;          // period counter. TX clock mode, LD: launch delay counter. Clock hold: set-up time
  logic [1:0]  ph;         // period SE: RX 0 start, 1 data, 2 stop. TX 0 start, 1 data, 2 stop.
  logic [15:0] sh;
  logic        q, cprev, dprev;
  logic        st;         // RX period: locked. TX: a unit is loaded.
  logic        txd;        // TX: a data unit (not an idle unit) is shifting
  logic        pk, pki;    // TX clock mode: a unit is peeked (not popped); the peek saw an empty head
  logic        uv;
  logic        tsw;        // a push in this clock must go to txstore
  logic        lflag, ur;  // L and UR (JC, CTL clear)
  logic [5:0]  fc;         // TX queue count 0..34 (2.1)
  logic        ls, rq;     // stopped by a loss; CTL start seen during ls (section 3.4)
  logic        gi;         // the last gate sample was inactive and lp was 0 in its clock (3.4)
  logic [1:0][15:0] f;     // TX flop entries
  logic        fr, rif;    // head index; a txstore read is in flight (lands at the next edge)
  logic [1:0]  ff;         // flop entries 0..2
  logic [5:0]  sc;         // txstore entries 0..32
  logic [4:0]  tr;         // txstore read pointer; write pointer = tr + sc

  logic [1:0]  mode_n;
  logic [3:0]  dpin_n, cpin_n, gpin_n;
  logic [7:0]  b_n;
  logic [2:0]  e_n;
  logic        dir_n, se_n, il_n, ge_n, gpol_n, msb_n, od_n, nb_n, pd_n, wl_n, ld_n, fb_n, ck_n;
  logic [3:0]  nm1_n;
  logic        run_n;
  logic [4:0]  k_n;
  logic [14:0] t_n;
  logic [1:0]  ph_n;
  logic [15:0] sh_n;
  logic        pk_n, pki_n, hold_n;
  logic        q_n, st_n, txd_n, uv_n, pv_n, lp_n, ls_n, rq_n, lflag_n, ur_n;
  logic [1:0][15:0] f_n;
  logic        fr_n, rif_n, fl;
  logic [1:0]  ff_n;
  logic [5:0]  sc_n;
  logic [4:0]  tr_n;

  logic        din, cin, gin, act, rise, fall, cedge, medge, oedge, dedge, dly;
  logic [15:0] bt;         // B, 1..32768
  logic [14:0] half, bm1, su;
  logic [4:0]  n;
  logic        take, relock, done, load, peek, fne, qdrop, bad_stop, cut;
  logic        ctl_ss, rsp, lpa, loss;
  logic        wi;
  logic [15:0] unit, head, idle_u;
  logic        hb, sb;     // the one flop-entry bit and the one sh bit q_n can take in this clock
  logic        cm1;        // clock modes: the MODE edge that commits a peeked unit
  logic        hsel;       // fr_n where hb is used

  // Bit j of the unit that is sent j-th (MSB first sends bit N-1 first).
  function automatic logic txbit(input logic [15:0] w, input logic [4:0] j,
                                 input logic m, input logic [3:0] nm);
    logic [3:0] i;
    i = m ? nm - j[3:0] : j[3:0];
    txbit = w[i];
  endfunction

  assign din   = s1[dpin];
  assign cin   = s1[cpin];
  assign gin   = s1[gpin];
  assign act   = run && (!ge || gin == gpol);
  assign rise  = cin && !cprev;
  assign fall  = !cin && cprev;
  assign cedge = (mode[0] && rise) || (mode[1] && fall);
  assign dly   = ld && dir && !fb;           // launch delay: the MODE edge acts B - 1 clocks later (t)
  assign medge = !hold && (dly ? t == 15'd1 : cedge);
  assign oedge = (mode[1] && rise) || (mode[0] && fall);
  assign dedge = din != dprev;
  assign bt    = {7'd0, b == 8'h00, b} << e;
  assign half  = bt[15:1];
  assign bm1   = bt[14:0] - 15'd1;  // B = 32768: 0 - 1 = 32767
  assign su    = bt[14:0] << {se, wl};  // clock hold: set-up time B x 1, 2, 4, 8 (SE and WL have no other use here)
  assign n     = {1'b0, nm1} + 5'd1;
  assign fne   = ff != 2'd0;           // the peek, the period load and PD use the flop head only
  assign head  = f[fr];
  assign idle_u = {16{il}};
  // Each TX branch below reads bit 0 of f[fr_n] (inactive, peek, load) or bit 1 of head (commit, N > 1),
  // and sh bit k or bit 0 (SE start phase): one mux each. A bit of idle_u is il.
  assign cm1   = act && mode != 2'b00 && st && pk && medge;
  assign hsel  = fr ^ (cm1 && n == 5'd1 && !pki && fne);
  assign hb    = txbit(f[hsel], {4'd0, cm1 && n != 5'd1}, msb, nm1);
  assign sb    = txbit(sh, (mode == 2'b00 && se && ph == 2'd0) ? 5'd0 : k, msb, nm1);

  assign slot0 = f[0];
  assign fc    = {4'd0, ff} + {5'd0, rif} + sc;
  assign rreq  = sc != 6'd0 && {1'b0, ff} + {2'b0, rif} < 3'd2;
  assign ta    = rreq ? tr : tr + sc[4:0];
  // A TX queue flush or CFG at this edge (2.1): count = 0, reads granted at edges <= C are discarded.
  assign fl    = (ctl && ctl_v[3]) || cfga || cfgb;
  assign tsw   = !fl && (sc != 6'd0 || rif || ff == 2'd2);
  assign stl   = fc == 6'd34 || ((sc != 6'd0 || rif || ff == 2'd2) && pbusy);
  // A PUSH in a stall_c case never comes here: chans holds it (U8).
  assign twr   = push && dir && tsw;
  assign ctl_ss = ctl && (ctl_v[0] || ctl_v[1]);
  assign lpa    = lp && !lp_clr;  // the ACK applies first (3.5 Same edge)
  // Restart point (3.4). lp = 1 implies ls = 1, so !lp && !ls listening is !ls || rsp.
  // A CTL stop or CFG at the same edge wins. A CTL start wins for GE = 0 only (its st reset drops a UART
  // start edge); for GE = 1 it resets k, t, st itself and the activation starts the frame.
  assign rsp = ls && !lp && run && !(ctl && (ctl_v[1] || (ctl_v[0] && !ge))) && !(cfga || cfgb) &&
               (ge ? (gin == gpol && gi)
                   : (mode == 2'b00 && se) ? (din != il && k == n + 5'd2)
                   : rq);
  // TX owns DPIN while active, or while PD drives the head (clock modes).
  assign own   = dir && run && (act || (pd && mode != 2'b00));
  assign pval  = (od && dpin[3]) ? 1'b0 : q;
  assign poe   = (od && dpin[3]) ? !q : 1'b1;

  assign ty  = {1'b0,                                   // RB
                dir ? (fc != 6'd0) : qne,                // F
                !act,                                    // I
                act,                                     // A
                dir ? (fc == 6'd0 && !txd) : ((ls || k == 5'd0) && !pv), // E: k is the idle count during ls
                dir ? (fc != 6'd34) : uv};               // D
  assign jst = {ur, lflag, ty[5], ty[4], ty[2], ty[1], ty[0], 7'd0, f[0]};  // JC 16..22 read 0

  always_comb begin
    mode_n = mode; dpin_n = dpin; cpin_n = cpin; gpin_n = gpin; b_n = b; e_n = e;
    dir_n = dir; se_n = se; il_n = il; ge_n = ge; gpol_n = gpol; msb_n = msb;
    od_n = od; nb_n = nb; pd_n = pd; wl_n = wl; ld_n = ld; fb_n = fb; ck_n = ck; nm1_n = nm1;
    run_n = run; k_n = k; t_n = t; ph_n = ph; sh_n = sh; q_n = q; st_n = st;
    txd_n = txd; pk_n = pk; pki_n = pki; hold_n = hold; uv_n = uv; pv_n = pv; lflag_n = lflag; ur_n = ur;
    lp_n = lpa; ls_n = ls; rq_n = rq;
    for (int i = 0; i < 2; i++) f_n[i] = f[i];
    fr_n = fr; ff_n = ff; sc_n = sc; tr_n = tr; rif_n = 1'b0;
    take = 1'b0; relock = 1'b0; done = 1'b0; load = 1'b0; peek = 1'b0;
    bad_stop = 1'b0; cut = 1'b0;
    wi = 1'b0;
    unit = sh;

    // Flag clears first; event sets below win in the same clock.
    if (rcv)
      uv_n = 1'b0;
    if (ctl && ctl_v[2]) begin
      uv_n = 1'b0; lflag_n = 1'b0; ur_n = 1'b0;
    end

    // RX queue write, or store full: the unit in pv is dropped (cause 1).
    qdrop = pv && qfull && !qwr;
    if (qwr || qdrop)
      pv_n = 1'b0;

    if (!dir && ls && !rsp) begin
      // ------------------------------------------------------------ RX stopped by a loss
      // UART restart (3.4): {k, t} counts consecutive IL samples, saturates at (N+2) x B.
      if (run && !ge && mode == 2'b00 && se) begin
        if (din != il) begin
          k_n = 5'd0; t_n = 15'd0;
        end else if (k != n + 5'd2) begin
          if (t == bm1) begin
            t_n = 15'd0; k_n = k + 5'd1;
          end else
            t_n = t + 15'd1;
        end
      end
    end else if (!dir) begin
      // ------------------------------------------------------------ RX
      if (rsp) begin                     // restart point: listen from this clock
        ls_n = 1'b0; rq_n = 1'b0; k_n = 5'd0; t_n = 15'd0;
      end
      if (mode != 2'b00) begin
        take = act && medge;
      end else if (act) begin
        // Period: relock on each data edge. SE: lock on a change to ~IL.
        relock = st ? dedge : (se ? (dedge && din != il) : 1'b1);
        // An edge to ~IL in the clock of the start sample is a new start edge: relock, no take.
        take   = (st && t == 15'd0 && !(se && ph == 2'd0 && dedge && din != il)) || (relock && half == 15'd1);
        if (st)     t_n = t - 15'd1;
        if (take)   t_n = bm1;
        if (relock && !take) t_n = half - 15'd2;  // edge on a due sample: a late bit start, the sample reload wins
        if (relock) st_n = 1'b1;
      end
      if (!act) begin
        st_n = 1'b0;
        ph_n = 2'd0;
        if (ph == 2'd2 || k != 5'd0) begin  // gate inactive mid-unit or before the stop sample (cause 2)
          cut  = 1'b1;
          k_n  = 5'd0;
          sh_n = 16'h0;
        end
      end else if (take) begin
        if (mode == 2'b00 && se && ph == 2'd0) begin
          ph_n = 2'd1;                   // start bit: not stored
          if (din == il) begin           // false start: no loss, wait for the next change to ~IL
            st_n = 1'b0;
            ph_n = 2'd0;
          end
        end else if (mode == 2'b00 && se && ph == 2'd2) begin
          st_n = 1'b0;                   // stop sample, then wait for the next change to ~IL
          ph_n = 2'd0;
          k_n  = 5'd0;
          sh_n = 16'h0;
          bad_stop = din != il;
          done  = !bad_stop;
        end else begin
          unit = msb ? {sh[14:0], din} : ((sh >> 1) | ({15'd0, din} << nm1));
          sh_n = unit;
          k_n  = k + 5'd1;
          if (k + 5'd1 == n) begin
            if (mode == 2'b00 && se)
              ph_n = 2'd2;               // the unit waits in sh for the stop sample
            else
              done  = 1'b1;
          end
        end
      end
      // NB = 1, causes 2 and 3: the unit is thrown away, L, no stop. CTL start/stop wins.
      if (nb && (bad_stop || cut) && !ctl_ss)
        lflag_n = 1'b1;
      if (done) begin
        sh_n = 16'h0;
        k_n  = 5'd0;
        if (nb) begin
          if (uv && !rcv) lflag_n = 1'b1;  // an RCV in this clock reads the old unit: no loss
          f_n[0] = unit;
          uv_n   = 1'b1;
        end else if (!(pv && !qwr)) begin  // pv cleared at this edge: the set wins
          f_n[0]  = unit;
          uv_n    = 1'b1;
          pv_n    = 1'b1;
        end
      end
    end else begin
      // ------------------------------------------------------------ TX
      if (!act) begin
        // Gate inactive inside a data unit: the rest is dropped, L tells the program (section 2).
        // FB with k = N + 1: the last bit is already sampled. CTL start/stop wins.
        if (run && txd && !(mode != 2'b00 && fb && k == n + 5'd1) && !ctl_ss)
          lflag_n = 1'b1;
        st_n  = 1'b0;
        t_n   = 15'd0;                   // a delayed edge is dropped
        txd_n = 1'b0;
        pk_n  = 1'b0;                    // a peeked unit stays in the TX queue
        k_n   = 5'd0;
        ph_n  = 2'd0;
        hold_n = 1'b0;
        q_n   = (pd && mode != 2'b00 && fne) ? hb : il;
      end else if (mode != 2'b00) begin
        // Clock modes. A load point (activation, the N-th MODE edge, the FB opposite
        // edge) only peeks: q = bit 0 of the head, or IL if the FIFO is empty.
        // The first MODE edge after it commits the unit: pop, or an idle unit and UR.
        peek = !st;
        if (dly && st && cedge)
          t_n = bm1;
        else if (dly && t != 15'd0)
          t_n = t - 15'd1;
        if (st && pk) begin
          if (medge) begin
            pk_n = 1'b0;
            if (!pki && fne) begin
              sh_n  = head;
              txd_n = 1'b1;
              fr_n  = !fr;
              ff_n  = ff - 2'd1;
            end else begin
              sh_n  = idle_u;
              txd_n = 1'b0;
              ur_n  = 1'b1;
            end
            if (n != 5'd1) begin
              q_n = (!pki && fne) ? hb : il;  // sh_n: head or idle_u
              k_n = 5'd2;
            end else if (fb)
              k_n = 5'd2;                // FB: this was the N-th MODE edge
            else
              peek = 1'b1;               // N = 1: this is also the next load point
          end
        end else if (st) begin
          if (k < n) begin
            if (medge) begin
              q_n = sb;
              k_n = k + 5'd1;
            end
          end else if (!fb) begin
            if (medge) peek = 1'b1;
          end else if (k == n) begin
            if (medge) k_n = n + 5'd1;   // FB: the N-th MODE edge samples the last bit
          end else if (oedge)
            peek = 1'b1;                 // FB: bit 0 on the opposite edge after it
        end
        if (peek) begin
          st_n  = 1'b1;
          pk_n  = 1'b1;
          pki_n = ff_n == 2'd0;          // a later PUSH or a refill landing here does not fill this unit
          txd_n = 1'b0;
          k_n   = 5'd1;
          q_n   = (ff_n != 2'd0) ? hb : il;   // hb = bit 0 of f[fr_n]
          // Clock hold: nothing to send and the clock is low. It is never pulled down from high.
          hold_n = ck && !fb && cpin[3] && !cin && ff_n == 2'd0;
        end
        if (hold) begin                  // pk = 1. pki = 1: wait for a unit, pki = 0: set-up time
          t_n = t - 15'd1;
          if (pki) begin
            t_n = su;
            if (fne) begin
              pki_n = 1'b0;
              q_n   = hb;
            end
          end else if (t[14:1] == 14'd0) begin
            t_n    = 15'd0;
            hold_n = 1'b0;
          end
        end
      end else if (!st) begin
        load = !se || fne;               // period activation is a load point
      end else if (wl && od && dpin[3] && q && !din) begin
        // WL: the line is released but still low. t holds, the bit does not end (section 2, Wait for line).
      end else if (t != 15'd0) begin
        t_n = t - 15'd1;
      end else begin
        t_n = bm1;
        if (!se) begin
          if (k != n) begin
            q_n = sb;
            k_n = k + 5'd1;
          end else
            load = 1'b1;
        end else if (ph == 2'd0) begin
          q_n  = sb;
          k_n  = 5'd1;
          ph_n = 2'd1;
        end else if (ph == 2'd1) begin
          if (k != n) begin
            q_n = sb;
            k_n = k + 5'd1;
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
        t_n  = bm1;
        if (fne) begin
          sh_n  = head;
          txd_n = 1'b1;
          fr_n  = !fr;
          ff_n  = ff - 2'd1;
        end else begin
          sh_n  = idle_u;
          txd_n = 1'b0;
          if (!se) ur_n = 1'b1;
        end
        if (se) begin
          q_n  = !il;                    // start bit
          ph_n = 2'd0;
          k_n  = 5'd0;
        end else begin
          q_n = fne ? hb : il;           // sh_n: head or idle_u
          k_n = 5'd1;
        end
      end
      // TX queue (2.1): refill landing, grant, flush, PUSH.
      // Refill (2.1): a read granted at r lands at r + 1, after the peek and the load (head only).
      if (rif) begin
        wi = fr_n ^ ff_n[0];
        f_n[wi] = rdat;
        ff_n = ff_n + 2'd1;
      end
      if (rgnt) begin
        rif_n = 1'b1;
        sc_n  = sc - 6'd1;
        tr_n  = tr + 5'd1;
      end
      if (ctl && ctl_v[3]) begin
        ff_n = 2'd0; sc_n = 6'd0; tr_n = 5'd0; rif_n = 1'b0;  // flush wins over the grant at C
        if (pk_n) begin                  // a peeked unit lost its entry: send an idle unit
          pki_n  = 1'b1;
          q_n    = il;
          if (hold && act)
            hold_n = 1'b1;               // clock hold: wait again
        end
      end
      if (push) begin
        if (tsw)
          sc_n = sc_n + 6'd1;            // written to txstore at this edge
        else begin
          wi = fr_n ^ ff_n[0];
          f_n[wi] = push_d;
          ff_n = ff_n + 2'd1;
        end
      end
    end

    // Loss (3.1, 3.2), NB = 0. Causes 2 and 3 drop bits a CTL start/stop at the same edge
    // drops anyway: no loss. Causes 1 and 4 drop a done unit the CTL keeps: still a loss.
    loss = !nb && !dir && (qdrop || (done && pv && !qwr) || ((bad_stop || cut) && !ctl_ss));
    if (loss) begin
      lp_n = 1'b1; ls_n = 1'b1; lflag_n = 1'b1; rq_n = 1'b0;
      k_n = 5'd0; t_n = 15'd0; ph_n = 2'd0; st_n = 1'b0; sh_n = 16'h0;
    end

    // CTL start/stop: drop a partial unit, do not write it. Stop wins.
    if (ctl_ss) begin
      run_n = ctl_v[0] && !ctl_v[1];
      if (ctl_v[0] && !ctl_v[1] && ls && !rsp) rq_n = 1'b1;  // CTL start never clears lp or ls
      k_n = 5'd0; t_n = 15'd0; ph_n = 2'd0; sh_n = 16'h0; st_n = 1'b0;
      txd_n = 1'b0; pk_n = 1'b0; q_n = il; hold_n = 1'b0;
    end

    if (cfga) begin
      dpin_n = vp[3:0]; cpin_n = vp[7:4]; gpin_n = vs[3:0]; ge_n = vs[4]; b_n = vd;
    end
    if (cfgb) begin
      nm1_n = vp[3:0]; ck_n = vp[4]; msb_n = vp[5]; mode_n = vp[7:6];
      dir_n = vs[0]; gpol_n = vs[1]; se_n = vs[2]; il_n = vs[3]; od_n = vs[4];
      nb_n = vd[0]; pd_n = vd[1]; wl_n = vd[2]; ld_n = vd[3]; fb_n = vd[4]; e_n = vd[7:5];
    end
    if (cfga || cfgb) begin
      // Channel stops. TX queue, pv, uv, k and flags clear.
      run_n = 1'b0; hold_n = 1'b0; k_n = 5'd0; t_n = 15'd0; ph_n = 2'd0; sh_n = 16'h0;
      st_n = 1'b0; txd_n = 1'b0; pk_n = 1'b0; uv_n = 1'b0; pv_n = 1'b0;
      lflag_n = 1'b0; ur_n = 1'b0; fr_n = 1'b0; ff_n = 2'd0; sc_n = 6'd0; tr_n = 5'd0; rif_n = 1'b0;
      q_n = cfgb ? vs[3] : il;
      // 3.5: RX NB = 0 reports dropped units. TX or NB = 1: no report.
      rq_n = 1'b0;
      lp_n = !dir_n && !nb_n && (lpa || qcut || pv);
      ls_n = lp_n;
    end
  end

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      // Channels are cleared while the core is not running.
      dir <= 1'b0; dpin <= 4'd0; mode <= 2'b00; cpin <= 4'd0; b <= 8'h00; e <= 3'd0;
      se <= 1'b0; il <= 1'b0; ge <= 1'b0; gpol <= 1'b0; gpin <= 4'd0;
      nm1 <= 4'd0; msb <= 1'b0; od <= 1'b0; nb <= 1'b0; pd <= 1'b0;
      wl <= 1'b0; ld <= 1'b0; fb <= 1'b0; ck <= 1'b0; hold <= 1'b0;
      run <= 1'b0; k <= 5'd0; t <= 15'd0; ph <= 2'd0; sh <= 16'h0; q <= 1'b0;
      cprev <= 1'b0; dprev <= 1'b0; st <= 1'b0; txd <= 1'b0; uv <= 1'b0;
      pk <= 1'b0; pki <= 1'b0;
      pv <= 1'b0; lp <= 1'b0; ls <= 1'b0; rq <= 1'b0; gi <= 1'b0; lflag <= 1'b0; ur <= 1'b0;
      for (int i = 0; i < 2; i++) f[i] <= 16'h0;
      fr <= 1'b0; ff <= 2'd0; sc <= 6'd0; tr <= 5'd0; rif <= 1'b0;
    end else if (!running) begin
      // Channels are cleared while the core is not running.
      dir <= 1'b0; dpin <= 4'd0; mode <= 2'b00; cpin <= 4'd0; b <= 8'h00; e <= 3'd0;
      se <= 1'b0; il <= 1'b0; ge <= 1'b0; gpol <= 1'b0; gpin <= 4'd0;
      nm1 <= 4'd0; msb <= 1'b0; od <= 1'b0; nb <= 1'b0; pd <= 1'b0;
      wl <= 1'b0; ld <= 1'b0; fb <= 1'b0; ck <= 1'b0; hold <= 1'b0;
      run <= 1'b0; k <= 5'd0; t <= 15'd0; ph <= 2'd0; sh <= 16'h0; q <= 1'b0;
      cprev <= 1'b0; dprev <= 1'b0; st <= 1'b0; txd <= 1'b0; uv <= 1'b0;
      pk <= 1'b0; pki <= 1'b0;
      pv <= 1'b0; lp <= 1'b0; ls <= 1'b0; rq <= 1'b0; gi <= 1'b0; lflag <= 1'b0; ur <= 1'b0;
      for (int i = 0; i < 2; i++) f[i] <= 16'h0;
      fr <= 1'b0; ff <= 2'd0; sc <= 6'd0; tr <= 5'd0; rif <= 1'b0;
    end else begin
      dir <= dir_n; dpin <= dpin_n; mode <= mode_n; cpin <= cpin_n; b <= b_n; e <= e_n;
      se <= se_n; il <= il_n; ge <= ge_n; gpol <= gpol_n; gpin <= gpin_n;
      nm1 <= nm1_n; msb <= msb_n; od <= od_n; nb <= nb_n; pd <= pd_n;
      wl <= wl_n; ld <= ld_n; fb <= fb_n; ck <= ck_n; hold <= hold_n;
      run <= run_n; k <= k_n; t <= t_n; ph <= ph_n; sh <= sh_n; q <= q_n;
      cprev <= cin; dprev <= din; st <= st_n; txd <= txd_n; uv <= uv_n;
      pk <= pk_n; pki <= pki_n;
      pv <= pv_n; lp <= lp_n; ls <= ls_n; rq <= rq_n; gi <= gin != gpol && !lp; lflag <= lflag_n; ur <= ur_n;
      for (int i = 0; i < 2; i++) f[i] <= f_n[i];
      fr <= fr_n; ff <= ff_n; sc <= sc_n; tr <= tr_n; rif <= rif_n;
    end
  end

  wire _unused = &{1'b0, vs[7:5], ctl_v[7:4], 1'b0};  // c and reserved bits: decoded in chans

endmodule
