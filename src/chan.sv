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
module chan #(
    parameter bit I2C_EN = 1'b0  // ch0 only: I2C target mode (2.2). 0: no I2C logic.
) (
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
    input  wire        len,       // push link enabled (R21: I2C write bytes skip the store when 0)
    output logic       rreq,      // refill read request, from flops (ch0: from one flop)
    output logic       twr,       // the push of this clock is written to txstore
    output logic       stl,       // stall_c: from flops only (2.1, used by U8)
    output logic [4:0] ta,        // txstore entry: read pointer (rreq) or write pointer
    output logic       pv,
    output logic [15:0] slot0,
    output logic       dir,
    output logic       nb,        // RX: core only, never stored or sent (6.3 ready)
    output logic [3:0] nm1,   // N - 1 (CFGB Rp[3:0]; Rp[4]: I2C mode on ch0, reserved on ch1..ch7)
    output logic       lp,        // RX: a loss not yet reported (section 3)
    output logic [5:0] ty,        // WAIT types: [0] D [1] E [2] A [3] I [4] F [5] RB
    output logic [29:0] jst,      // JC indices 0..29
    output logic       own,
    output logic [3:0] dpin,
    output logic       pval,
    output logic       poe,
    output logic [15:0] sd,       // store data: f[0], or {7'b0, F, byte} in I2C mode (R4)
    output logic [3:0] cpin,
    output logic       cown,      // I2C mode: this channel owns CPIN (R10, R11)
    output logic       hs,        // I2C: SCL held (2.2)
    output logic       pvx,       // I2C: pv is dropped in this clock, mask the store grant (R23c)
    output logic       bw,        // I2C: bank write waits for the txstore port (R20a, d), from a flop
    output logic       bb,        // I2C: P[0], the byte of the bank entry (R19)
    output logic       fw         // I2C: the PUSH copy in f[0] is written to entry tr - 1 in this clock (R26a)
);

  // Config.
  logic [1:0]  mode;
  logic [3:0]  gpin;
  logic [7:0]  b;
  logic [2:0]  e;          // B exponent: B = (b = 0 ? 256 : b) << e
  logic        se, il, ge, gpol, msb, od, pd, wl, ld, fb;
  // State.
  logic        run;
  logic [4:0]  k;          // RX: bits in the unit. TX: bits launched.
  logic [14:0] t;          // period counter. TX clock mode, LD: launch delay counter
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
  logic        i2c_q, i2c_n, i2c; // I2C target mode (2.2). Address = b[6:0] (CFGA Rd, B is not used in I2C mode).
  logic        i2s;        // this CFGB selects I2C mode
  logic        tq;         // the TX queue code runs (R3)
  // I2C register bank (R19, R20): P pointer, br bank read requested, rif bank read in flight. fill = tr.
  logic [5:0]  P, P_n;
  logic        bw_n, br, br_n, brs, bnr, fw_n;
  // I2C target engine (2.2). s: IDLE ADR WR RD. u: update pending. fF: F flag. d2, d3: SDA delayed 2, 3 clocks (R18a).
  localparam logic [1:0] S_IDLE = 2'd0, S_ADR = 2'd1, S_WR = 2'd2, S_RD = 2'd3;
  logic [1:0]  s, s_n;
  logic        u, u_n, fF, fF_n, d2, d3, c2, c3, hs_n;  // c2, c3: SCL delayed 2, 3 clocks (R23a)
  logic        sst, ssp, ev1, wr8w, upt, tmo, mt, wcm;  // wcm: write byte commit (R20a)
  logic [14:0] hm;         // 2^E - 1

  logic [1:0]  mode_n;
  logic [3:0]  dpin_n, cpin_n, gpin_n;
  logic [7:0]  b_n;
  logic [2:0]  e_n;
  logic        dir_n, se_n, il_n, ge_n, gpol_n, msb_n, od_n, nb_n, pd_n, wl_n, ld_n, fb_n;
  logic [3:0]  nm1_n;
  logic        run_n;
  logic [4:0]  k_n;
  logic [14:0] t_n;
  logic [1:0]  ph_n;
  logic [15:0] sh_n;
  logic        pk_n, pki_n;
  logic        q_n, st_n, txd_n, uv_n, pv_n, lp_n, ls_n, rq_n, lflag_n, ur_n;
  logic [1:0][15:0] f_n;
  logic        fr_n, rif_n, fl;
  logic [1:0]  ff_n;
  logic [5:0]  sc_n;
  logic [4:0]  tr_n;
  logic        rreq_q, rreq_n, rreq_c;  // ch0 (I2C_EN): rreq from a flop, setup timing into the refill select (chans)

  logic        din, cin, gin, act, rise, fall, cedge, medge, oedge, dedge, dly;
  logic [15:0] bt;         // B, 1..32768
  logic [14:0] half, bm1;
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
  assign medge = dly ? t == 15'd1 : cedge;
  assign oedge = (mode[1] && rise) || (mode[0] && fall);
  assign dedge = din != dprev;
  assign bt    = {7'd0, b == 8'h00, b} << e;
  assign half  = bt[15:1];
  assign bm1   = bt[14:0] - 15'd1;  // B = 32768: 0 - 1 = 32767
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
  // I2C_EN = 0: i2c and i2s are constant 0, so ch1..ch7 synthesize to the logic without I2C.
  assign i2c   = I2C_EN && i2c_q;
  assign i2s   = I2C_EN && vp[4];
  assign tq    = dir || i2c;
  assign bb    = P[0];
  assign sd    = i2c ? {7'd0, sh[8:0]} : f[0];
  assign cown  = i2c && cpin[3];
  assign sst   = cin && cprev && c2 && c3 && d3 && !d2;
  assign ssp   = cin && cprev && c2 && c3 && !d3 && d2;
  assign ev1   = !act || ls || ctl_ss || cfga || cfgb;     // event 1 (reset and !running: flops)
  // Flops only (timing): a CTL or CFG in the store write clock lets the write happen (R23d limits case).
  assign pvx   = i2c && pv && (!act || ls || sst || ssp);
  assign hm    = {7'd0, (8'd1 << e) - 8'd1};
  assign wr8w  = s == S_WR && k == 5'd8 && pv;              // WR,8 waits for the store write (R9: ADR,8 never waits)
  assign bnr   = bw || (s == S_RD && k == 5'd0 && (br || rif));  // bank write pending, RD,0 data not landed (R20b)
  assign upt   = u && !wr8w && !bnr && t >= hm;             // update point U (R5)
  assign tmo   = u && wr8w && t == hm + 15'd4096 && !qwr;   // R1 timeout; a store write in this clock wins
  assign wcm   = i2c && !(ev1 || sst || ssp) && s == S_WR && k == 5'd8 && rise && !pv && !fF;
  assign rreq_c = i2c ? br : sc != 6'd0 && {1'b0, ff} + {2'b0, rif} < 3'd2;
  assign rreq  = I2C_EN ? rreq_q : rreq_c;  // ch1..ch7 meet timing without the flop (+174 cells each)
  // I2C: the PUSH copy goes to entry tr - 1 (fill already counted), else bank read / write of register P (R26a).
  assign ta    = i2c ? (fw ? tr - 5'd1 : P[5:1]) : rreq ? tr : tr + sc[4:0];
  // A TX queue flush or CFG at this edge (2.1): count = 0, reads granted at edges <= C are discarded.
  assign fl    = (ctl && ctl_v[3]) || cfga || cfgb;
  assign tsw   = !fl && (sc != 6'd0 || rif || ff == 2'd2);
  assign stl   = !i2c && (fc == 6'd34 || ((sc != 6'd0 || rif || ff == 2'd2) && pbusy));
  // shortcut: a PUSH in a stall_c case is dropped and sets L (old behavior), U8 makes it stall.
  assign twr   = !i2c && push && tq && tsw && !stl;  // I2C: the PUSH goes to the f[0] copy (R26a)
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
  // I2C mode: DPIN always owned, open drain (R10, R11). od = 1 is forced by the CFGB.
  assign own   = i2c ? dpin[3] : dir && run && (act || (pd && mode != 2'b00));
  assign pval  = (od && dpin[3]) ? 1'b0 : q;
  assign poe   = (od && dpin[3]) ? !q : 1'b1;

  // I2C (R20c): D = 1, E = fill 0, F = fill not 0. RB is 0 (R20i).
  assign ty  = {1'b0,                                   // RB
                i2c ? (tr != 5'd0) : tq ? (fc != 6'd0) : qne,  // F
                !act,                                    // I
                act,                                     // A
                i2c ? (tr == 5'd0) : tq ? (fc == 6'd0 && !txd) : ((ls || k == 5'd0) && !pv), // E: k is the idle count during ls
                i2c || (tq ? (fc != 6'd34) : uv)};       // D
  assign jst = {ur, lflag, ty[5], ty[4], ty[2], ty[1], ty[0], 7'd0, f[0]};  // JC 16..22 read 0

  always_comb begin
    mode_n = mode; dpin_n = dpin; cpin_n = cpin; gpin_n = gpin; b_n = b; e_n = e;
    dir_n = dir; se_n = se; il_n = il; ge_n = ge; gpol_n = gpol; msb_n = msb;
    od_n = od; nb_n = nb; pd_n = pd; wl_n = wl; ld_n = ld; fb_n = fb; nm1_n = nm1;
    run_n = run; k_n = k; t_n = t; ph_n = ph; sh_n = sh; q_n = q; st_n = st;
    txd_n = txd; pk_n = pk; pki_n = pki; uv_n = uv; pv_n = pv; lflag_n = lflag; ur_n = ur;
    lp_n = lpa; ls_n = ls; rq_n = rq; i2c_n = i2c_q;
    s_n = s; u_n = u; fF_n = fF; hs_n = 1'b0; mt = 1'b0; P_n = P; brs = 1'b0;
    for (int i = 0; i < 2; i++) f_n[i] = f[i];
    bw_n = 1'b0; fw_n = 1'b0;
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
    qdrop = !i2c && pv && qfull && !qwr;  // R3: no cause 1 in I2C mode
    if (qwr || qdrop)
      pv_n = 1'b0;

    // I2C target (2.2): no RX branch, no TX launch (R3). Engine: U2, U3.
    if (!dir && !i2c && ls && !rsp) begin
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
    end else if (!dir && !i2c) begin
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
      if (i2c) begin                     // I2C target engine (2.2). No TX launch (R3).
        if (rsp) begin                   // restart point (3.4): GE = 1 gate rule, GE = 0 rq rule (SE = 0)
          ls_n = 1'b0; rq_n = 1'b0;
        end
        hs_n = hs || u;                  // R5: hold during every update
        if (u)
          t_n = t + 15'd1;
        else if (hs) begin               // R22 release: t[6:0] clocks since U (cap 128, R28), t[14:11] SDA matches in a row (15, R29)
          mt = !q || (s == S_RD && !k[3]);  // ch0 drives this SDA edge
          if (mt ? ((din == q && t[14:11] == 4'd14) || t[6:0] == 7'd127) : t[6:0] == 7'd3)
            hs_n = 1'b0;
          t_n = {din == q ? t[14:11] + 4'd1 : 4'd0, 4'd0, t[6:0] + 7'd1};
        end
        // Events 1, 2, 3. R18b: a pending byte is dropped, no loss. CTL start/stop, CFG: end blocks (R23e).
        if (!act || ls || sst || ssp) begin
          s_n = (!act || ls || ssp) ? S_IDLE : S_ADR;
          k_n = 5'd0; u_n = 1'b0; hs_n = 1'b0; t_n = 15'd0; q_n = 1'b1; pv_n = 1'b0;
        end else if (s != S_IDLE) begin
          if (upt) begin
            u_n = 1'b0; t_n = 15'd0;
            q_n = 1'b1;
            if (s == S_RD && !k[3]) begin    // RD bits, MSB first (R20b)
              q_n = sh[{1'b0, 3'd7 - k[2:0]}];
              if (k == 5'd0) P_n = P + 6'd1;
            end
            if (k == 5'd8 && s == S_ADR) begin
              if (sh[7:1] == b[6:0]) begin
                q_n = 1'b0; s_n = sh[0] ? S_RD : S_WR; fF_n = !sh[0];
              end else
                s_n = S_IDLE;            // NACK
            end else if (k == 5'd8 && s == S_WR)
              q_n = 1'b0;                // ACK
          end else if (tmo) begin        // R1: NACK, byte dropped (no loss, no L)
            q_n = 1'b1; pv_n = 1'b0; u_n = 1'b0; k_n = 5'd0; s_n = S_IDLE; t_n = 15'd0;
          end
          if (rise && !pv) begin         // R4: no shift while pv = 1
            if (k != 5'd8) begin
              k_n = k + 5'd1;
              if (s != S_RD)
                sh_n = {sh[14:0], din};
              if (s == S_WR && k == 5'd7) begin  // X: the unit is done
                sh_n = {7'd0, fF, sh[6:0], din};
                fF_n = 1'b0;
                pv_n = len;              // R21: link off, no store write
              end
            end else if (s != S_ADR) begin
              k_n = 5'd0;
              if (s == S_RD && din) begin  // NACK ends the read. R23b: also an update
                s_n = S_IDLE; u_n = 1'b0; t_n = 15'd0; q_n = 1'b1;  // pending from a spike: release at U + 4
              end else if (s == S_RD)
                brs = 1'b1;              // R20b: prefetch register P (also the address ACK rise)
            end
          end
          if (fall) begin
            u_n = 1'b1; t_n = 15'd0;
          end
        end
      end else if (!act) begin
        st_n  = 1'b0;
        t_n   = 15'd0;                   // a delayed edge is dropped
        txd_n = 1'b0;
        pk_n  = 1'b0;                    // a peeked unit stays in the TX queue
        k_n   = 5'd0;
        ph_n  = 2'd0;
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
      if (i2c) begin
        // Register bank (R19, R20). Bank read: granted at g, data in sh[7:0] at g + 1 (read only).
        if (rif && s == S_RD)
          sh_n[7:0] = P[0] ? rdat[15:8] : rdat[7:0];
        if (rgnt)
          rif_n = 1'b1;
        if (wcm) begin                   // R20a commit: pointer byte sets P, a data byte is written at P
          if (sh[8])
            P_n = sh[5:0];
          else
            bw_n = 1'b1;
        end
        if (ctl && ctl_v[3])
          tr_n = 5'd0;                   // fill <- 0
        if (push) begin                  // R26a: copy at the channel edge Q, txstore write in the next clock
          tr_n = tr + 5'd1;              // fill wraps
          f_n[0] = push_d;
          fw_n = 1'b1;
        end
      end else begin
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
            pki_n = 1'b1;
            q_n   = il;
          end
        end
        if (push) begin
          if (!fl && stl)
            lflag_n = 1'b1;                // full or port taken: dropped (U8: stall)
          else if (tsw)
            sc_n = sc_n + 6'd1;            // written to txstore at this edge
          else begin
            wi = fr_n ^ ff_n[0];
            f_n[wi] = push_d;
            ff_n = ff_n + 2'd1;
          end
        end
      end
    end

    // Bank write: a fill write in this clock takes the port, the write waits (the update waits, bnr).
    if (I2C_EN && bw && fw)           // I2C_EN: no bank flops on ch1..ch7
      bw_n = 1'b1;
    else if (I2C_EN && bw)
      P_n = P + 6'd1;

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
      txd_n = 1'b0; pk_n = 1'b0; q_n = il;
      s_n = S_IDLE; u_n = 1'b0; hs_n = 1'b0;  // I2C event 1 (R23e)
      if (i2c) pv_n = 1'b0;              // R18b: dropped, no loss
    end

    if (cfga) begin
      dpin_n = vp[3:0]; cpin_n = vp[7:4]; gpin_n = vs[3:0]; ge_n = vs[4]; b_n = vd;
    end
    if (cfgb) begin
      nm1_n = vp[3:0]; msb_n = vp[5]; mode_n = vp[7:6];
      dir_n = vs[0]; gpol_n = vs[1]; se_n = vs[2]; il_n = vs[3]; od_n = vs[4];
      nb_n = vd[0]; pd_n = vd[1]; wl_n = vd[2]; ld_n = vd[3]; fb_n = vd[4]; e_n = vd[7:5];
      i2c_n = vp[4];
      if (i2s) begin
        dir_n = 1'b0; nb_n = 1'b0; se_n = 1'b0; od_n = 1'b1; il_n = 1'b1;  // 2.2 Select
      end
    end
    if (cfga || cfgb) begin
      // Channel stops. TX queue, pv, uv, k and flags clear.
      run_n = 1'b0; k_n = 5'd0; t_n = 15'd0; ph_n = 2'd0; sh_n = 16'h0;
      st_n = 1'b0; txd_n = 1'b0; pk_n = 1'b0; uv_n = 1'b0; pv_n = 1'b0;
      lflag_n = 1'b0; ur_n = 1'b0; fr_n = 1'b0; ff_n = 2'd0; sc_n = 6'd0; tr_n = 5'd0; rif_n = 1'b0;
      s_n = S_IDLE; u_n = 1'b0; hs_n = 1'b0;
      q_n = cfgb ? vs[3] || i2s : il;  // I2C: q <- 1 (R10)
      // 3.5: RX NB = 0 reports dropped units. TX or NB = 1: no report.
      rq_n = 1'b0;
      lp_n = !dir_n && !nb_n && (lpa || qcut || (pv && !i2c));  // R18b: an I2C byte in pv is dropped, no loss
      ls_n = lp_n;
      P_n = 6'd0;                        // R20g
    end
    br_n = s_n == S_RD && (brs || (br && !rgnt));  // a request ends with its grant or when the read ends
    rreq_n = (I2C_EN && i2c_n) ? br_n : sc_n != 6'd0 && {1'b0, ff_n} + {2'b0, rif_n} < 3'd2;  // last: after every override
  end

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      // Channels are cleared while the core is not running.
      dir <= 1'b0; dpin <= 4'd0; mode <= 2'b00; cpin <= 4'd0; b <= 8'h00; e <= 3'd0;
      se <= 1'b0; il <= 1'b0; ge <= 1'b0; gpol <= 1'b0; gpin <= 4'd0;
      nm1 <= 4'd0; msb <= 1'b0; od <= 1'b0; nb <= 1'b0; pd <= 1'b0;
      wl <= 1'b0; ld <= 1'b0; fb <= 1'b0;
      run <= 1'b0; k <= 5'd0; t <= 15'd0; ph <= 2'd0; sh <= 16'h0; q <= 1'b0;
      cprev <= 1'b0; dprev <= 1'b0; st <= 1'b0; txd <= 1'b0; uv <= 1'b0;
      pk <= 1'b0; pki <= 1'b0;
      pv <= 1'b0; lp <= 1'b0; ls <= 1'b0; rq <= 1'b0; gi <= 1'b0; lflag <= 1'b0; ur <= 1'b0;
      for (int i = 0; i < 2; i++) f[i] <= 16'h0;
      fr <= 1'b0; ff <= 2'd0; sc <= 6'd0; tr <= 5'd0; rif <= 1'b0;
      i2c_q <= 1'b0; hs <= 1'b0; s <= S_IDLE; u <= 1'b0; fF <= 1'b0; d2 <= 1'b0; d3 <= 1'b0; c2 <= 1'b0; c3 <= 1'b0;
      P <= 6'd0; bw <= 1'b0; br <= 1'b0; fw <= 1'b0; rreq_q <= 1'b0;
    end else if (!running) begin
      // Channels are cleared while the core is not running.
      dir <= 1'b0; dpin <= 4'd0; mode <= 2'b00; cpin <= 4'd0; b <= 8'h00; e <= 3'd0;
      se <= 1'b0; il <= 1'b0; ge <= 1'b0; gpol <= 1'b0; gpin <= 4'd0;
      nm1 <= 4'd0; msb <= 1'b0; od <= 1'b0; nb <= 1'b0; pd <= 1'b0;
      wl <= 1'b0; ld <= 1'b0; fb <= 1'b0;
      run <= 1'b0; k <= 5'd0; t <= 15'd0; ph <= 2'd0; sh <= 16'h0; q <= 1'b0;
      cprev <= 1'b0; dprev <= 1'b0; st <= 1'b0; txd <= 1'b0; uv <= 1'b0;
      pk <= 1'b0; pki <= 1'b0;
      pv <= 1'b0; lp <= 1'b0; ls <= 1'b0; rq <= 1'b0; gi <= 1'b0; lflag <= 1'b0; ur <= 1'b0;
      for (int i = 0; i < 2; i++) f[i] <= 16'h0;
      fr <= 1'b0; ff <= 2'd0; sc <= 6'd0; tr <= 5'd0; rif <= 1'b0;
      i2c_q <= 1'b0; hs <= 1'b0; s <= S_IDLE; u <= 1'b0; fF <= 1'b0; d2 <= 1'b0; d3 <= 1'b0; c2 <= 1'b0; c3 <= 1'b0;
      P <= 6'd0; bw <= 1'b0; br <= 1'b0; fw <= 1'b0; rreq_q <= 1'b0;
    end else begin
      dir <= dir_n; dpin <= dpin_n; mode <= mode_n; cpin <= cpin_n; b <= b_n; e <= e_n;
      se <= se_n; il <= il_n; ge <= ge_n; gpol <= gpol_n; gpin <= gpin_n;
      nm1 <= nm1_n; msb <= msb_n; od <= od_n; nb <= nb_n; pd <= pd_n;
      wl <= wl_n; ld <= ld_n; fb <= fb_n;
      run <= run_n; k <= k_n; t <= t_n; ph <= ph_n; sh <= sh_n; q <= q_n;
      cprev <= cin; dprev <= din; st <= st_n; txd <= txd_n; uv <= uv_n;
      pk <= pk_n; pki <= pki_n;
      pv <= pv_n; lp <= lp_n; ls <= ls_n; rq <= rq_n; gi <= gin != gpol && !lp; lflag <= lflag_n; ur <= ur_n;
      for (int i = 0; i < 2; i++) f[i] <= f_n[i];
      fr <= fr_n; ff <= ff_n; sc <= sc_n; tr <= tr_n; rif <= rif_n;
      i2c_q <= i2c_n; hs <= hs_n; s <= s_n; u <= u_n; fF <= fF_n; d2 <= dprev; d3 <= d2; c2 <= cprev; c3 <= c2;
      P <= P_n; bw <= bw_n; br <= br_n; fw <= fw_n; rreq_q <= rreq_n;
    end
  end

`ifdef SIM
  // ch0: rreq_q must equal the comb equation of the current flops at every clock.
  always @(negedge clk) if (I2C_EN && rst_n && rreq_q !== rreq_c)
    $fatal(1, "chan: rreq_q=%b != rreq_c=%b at %0t", rreq_q, rreq_c, $time);
`endif

  wire _unused = &{1'b0, vs[7:5], ctl_v[7:4], vp[4], len, 1'b0};  // c and reserved bits: decoded in chans; vp[4], len: I2C_EN only

endmodule
