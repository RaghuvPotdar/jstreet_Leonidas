/*
 * Copyright (c) 2026 Raghuv Potdar
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

// Executes the program in the instruction SRAM.
//
// Fetch and decode are separate. The word is on `instr` two clocks after
// an address is issued. Decode writes the register file, pins, and hold.
//
// `rf` is 3R1W. A timed op issues in one cycle and reads:
//   P = pin descriptor, S = shifter (OUT), D = duration.
// Descriptor: [7:4] and [3:0] are pin numbers. Same value twice is one
// pin. Different values are two pins (OUT: pin1=bit, pin2=~bit).
//
// Timed pin ops (PSET, OUT, REL): the start clock is one of the duration
// clocks. Prefetch while holding keeps OUT/DJNZ/OUT gapless when the hold
// is long enough. Pins stick after the hold until rewritten.
// JL samples a 2-flop-synced copy of uio_in, using pin1 of Rp.
// LD is two cycles (1W): issue reads dmem[Rm] and writes Rm+1; next
// clock writes Rn. Do not prefetch past an LD the way DJNZ is handled.
// ST is one cycle: dmem[Rm] <= Rs, Rm <= Rm+1. Not prefetched, like LD.
// OUT[2]: after Rd>>1 clocks, XOR the driven pins (mid-hold invert).
// A LD into Rs arms an OUTM dmem stream: after 8 OUTMs of that Rs,
// leftover hold refills Rs from dmem[dptr] and write-backs Rm. OUT
// does not. LDI into Rs disarms. Rs==0 is not byte-done.
// IN (1000) listens on pin1 of Rp, never drives. Rs <= {bit, Rs[7:1]}.
// [1:0]=00: hold Rd, sample at Rd>>1. [1:0]=01 (INW): stall until pin1
// changes, shift in the new level, then hold Rd from that clock.
// SEQ / SNEQ skip one word. After word 511 the core halts: addresses inside have a 10th bit, 1 = past the end.
// Opcodes 1011..1101 are reserved and run as no-ops. Receive and the host
// link are in chans (docs/channels.md). The pad flops pad_* hold the core
// value with the channel and link overlay.
module datapath (
    input  wire        clk,
    input  wire        rst_n,
    input  wire        running,
    input  wire [15:0] instr,
    input  wire [7:0]  uio_in,
    input  wire [7:0]  byte_s2,
    output logic [8:0] pc,
    output wire [7:0]  uo_out,
    output wire [7:0]  uio_out,
    output wire [7:0]  uio_oe,
    output logic [7:0] dmem_addr,
    output logic       dmem_ren,
    output logic       dmem_wen,
    output wire [7:0]  dmem_wdata,
    input  wire [7:0]  dmem_rdata,
    output wire        st_men,
    output wire        st_wen,
    output wire        st_ren,
    output wire [7:0]  st_addr,
    output wire [15:0] st_din,
    input  wire [15:0] st_dout
);

  localparam logic [3:0] OP_LDI  = 4'h0;
  localparam logic [3:0] OP_PSET = 4'h1;
  localparam logic [3:0] OP_OUT  = 4'h2;
  localparam logic [3:0] OP_DJNZ = 4'h3;
  localparam logic [3:0] OP_HALT = 4'h4;
  localparam logic [3:0] OP_REL  = 4'h5;
  localparam logic [3:0] OP_JL   = 4'h6;
  localparam logic [3:0] OP_LD   = 4'h7;
  localparam logic [3:0] OP_IN   = 4'h8;
  localparam logic [3:0] OP_JC   = 4'h9;
  localparam logic [3:0] OP_SEQ  = 4'hA;   // SEQ, SNEQ
  localparam logic [3:0] OP_ST   = 4'hE;
  localparam logic [3:0] OP_CH   = 4'hF;   // channels (docs/channels.md)

  logic [7:0]  pad_uo, pad_uio, pad_oe;

  logic [8:0]  shown;
  logic        issue_q;
  logic        asked;
  logic [9:0]  asked_addr;
  logic [9:0]  next_addr;

  logic        buf_v;
  logic [15:0] buf_word;
  logic [9:0]  buf_addr;
  logic [7:0]  hold;
  logic        defer_v;
  logic [15:0] defer_word;
  logic [9:0]  defer_addr;
  logic        halted;
  logic        ld_pend;
  logic [2:0]  ld_dest;
  logic [9:0]  ld_ret;
  logic        stream_v;
  logic [2:0]  stream_rs;
  logic [2:0]  ptr_r;
  logic [7:0]  dptr;
  logic [2:0]  bitcnt;
  logic        refill_ren;
  logic        refill_pend;
  logic        refill_wb;
  logic        man_v;
  logic [7:0]  man_at;
  logic [7:0]  man_uo;
  logic [7:0]  man_uio;
  logic [7:0]  uo_q;
  logic [7:0]  uio_q;
  logic [7:0]  oe_q;
  logic [7:0]  uio_s0;
  logic [7:0]  uio_s1;
  logic        in_wait;
  logic        in_ref;
  logic [3:0]  in_pin;
  logic [2:0]  in_rs;
  logic [7:0]  in_val;
  logic [7:0]  in_dur;
  logic        in_samp_v;
  logic [7:0]  in_samp_at;
  logic        in_wr_v;
  logic [7:0]  in_wr_val;
  // Channels: WAIT stall and JC (Plan B: the tested bit is a flop).
  logic        wt_on, wt_on_n;
  logic [7:0]  wt_mp, wt_mp_n, wt_ms, wt_ms_n;
  logic [2:0]  wt_tp, wt_tp_n, wt_ts, wt_ts_n;
  logic        wt_tov, wt_tov_n;
  logic [16:0] wt_cnt, wt_cnt_n;
  logic        wto, wto_n;
  logic        jc_pend, jc_pend_n;
  logic        jc_bitq, jc_bitq_n;
  logic [9:0]  jc_tgt, jc_tgt_n;
  logic        skip;
  logic        ch_cmt;
  logic [7:0]  ch_vs;
  // CH stage (docs/channels.md section 4): the CH op of commit edge C, seen by chans in clock Q = C + 1.
  logic        stg_cmt, stg_l;
  wire         ch_stall;     // chans: the PUSH in the stage cannot enter its queue in this clock
  logic [2:0]  stg_fn, stg_a, stg_b;
  logic [1:0]  stg_byte;
  logic [7:0]  stg_vp, stg_vs, stg_vd;
  logic        jc_bit;
  logic [7:0]  rcv_byte;
  logic        rcv_wr;       // RCV writes rcv_byte: a mux after the execute block (no comb loop)
  logic [47:0] ty;
  logic [7:0]  ch_uo, ch_uio, ch_oe;

  logic        issue;
  logic [9:0]  issue_addr;
  logic [9:0]  asked_addr_n;

  logic        buf_v_n;
  logic [15:0] buf_n;
  logic [9:0]  buf_addr_n;
  logic [7:0]  hold_n;
  logic        defer_v_n;
  logic [15:0] defer_n;
  logic [9:0]  defer_addr_n;
  logic        halted_n;
  logic        ld_pend_n;
  logic [2:0]  ld_dest_n;
  logic [9:0]  ld_ret_n;
  logic        stream_v_n;
  logic [2:0]  stream_rs_n;
  logic [2:0]  ptr_r_n;
  logic [7:0]  dptr_n;
  logic [2:0]  bitcnt_n;
  logic        refill_ren_n;
  logic        refill_pend_n;
  logic        refill_wb_n;
  logic        man_v_n;
  logic [7:0]  man_at_n;
  logic [7:0]  man_uo_n;
  logic [7:0]  man_uio_n;
  logic [9:0]  next_addr_n;
  logic [7:0]  uo_n;
  logic [7:0]  uio_n;
  logic [7:0]  oe_n;
  logic        in_wait_n;
  logic        in_ref_n;
  logic [3:0]  in_pin_n;
  logic [2:0]  in_rs_n;
  logic [7:0]  in_val_n;
  logic [7:0]  in_dur_n;
  logic        in_samp_v_n;
  logic [7:0]  in_samp_at_n;
  logic        in_wr_v_n;
  logic [7:0]  in_wr_val_n;
  logic        in_fire;
  logic [2:0]  in_fire_rs;
  logic [7:0]  in_fire_val;

  logic        rf_clear;
  logic        rf_we;
  logic [2:0]  rf_waddr;
  logic [7:0]  rf_wdata;
  logic [2:0]  rf_raddr_p;
  logic [2:0]  rf_raddr_s;
  logic [2:0]  rf_raddr_d;
  wire  [7:0]  rf_rdata_p;
  wire  [7:0]  rf_rdata_s;
  wire  [7:0]  rf_rdata_d;
  wire  [7:0]  rf_one;

  logic        do_start;
  logic        do_one;
  logic        do_wait;             // interlock: the op waits one clock
  logic        refetch, refetch_n;  // hold==2 prefetch used a register in flight
  logic        do_defer;
  logic        fetched;
  logic [15:0] op_word;
  logic [9:0]  op_addr;
  logic [2:0]  rn;
  logic [7:0]  rn_dec;
  logic [7:0]  dur;
  logic        level;
  logic        level2;
  logic [3:0]  pin_i;
  logic [3:0]  pin2_i;
  logic        two;

  assign dmem_wdata = rf_rdata_p;
  assign uo_out  = pad_uo;
  assign uio_out = pad_uio;
  assign uio_oe  = pad_oe;

  rf regs (
      .clk     (clk),
      .rst_n   (rst_n),
      .clear   (rf_clear),
      .we      (rf_we),
      .waddr   (rf_waddr),
      .wdata   (rcv_wr ? rcv_byte : rf_wdata),
      .raddr_p (rf_raddr_p),
      .raddr_s (rf_raddr_s),
      .raddr_d (rf_raddr_d),
      .rdata_p (rf_rdata_p),
      .rdata_s (rf_rdata_s),
      .rdata_d (rf_rdata_d),
      .one     (rf_one)
  );

  function automatic logic is_pin(input logic [15:0] word);
    logic [3:0] op;
    op = word[15:12];
    // Timed ops: issue through do_start/do_defer, own the hold.
    is_pin = (op == OP_PSET) || (op == OP_OUT) || (op == OP_REL)
              || (op == OP_IN && !word[1]);
  endfunction

  function automatic logic [2:0] field_rp(input logic [15:0] w);
    field_rp = w[11:9];
  endfunction

  function automatic logic [2:0] field_rs(input logic [15:0] w);
    field_rs = (w[15:12] == OP_OUT || w[15:12] == OP_LD || w[15:12] == OP_IN
                || w[15:12] == OP_ST || w[15:12] == OP_CH) ? w[8:6] : w[10:8];
  endfunction

  function automatic logic [2:0] field_rd(input logic [15:0] w);
    case (w[15:12])
      OP_OUT:  field_rd = w[5:3];
      OP_IN:   field_rd = w[5:3];
      OP_PSET, OP_SEQ: field_rd = w[7:5];
      OP_REL:  field_rd = w[8:6];
      OP_CH:   field_rd = w[5:3];
      default: field_rd = 3'd0;
    endcase
  endfunction

  // Synced level of a pin. uo pins read 1.
  function automatic logic pin_lvl(input logic [3:0] pin);
    pin_lvl = pin[3] ? uio_s1[pin[2:0]] : 1'b1;
  endfunction

  function automatic logic pin_low(input logic [3:0] pin);
    pin_low = !pin_lvl(pin);
  endfunction

  // Ops that never issue their successor at hold==2: LD, ST, HALT, JC, SEQ and RCV
  // (JC and RCV read the channels in their second clock, after the CH stage; SEQ uses the flops of JC).
  function automatic logic no_prefetch(input logic [15:0] w);
    no_prefetch = (w[15:12] == OP_HALT && !w[11]) || w[15:12] == OP_LD || w[15:12] == OP_ST || w[15:12] == OP_JC || w[15:12] == OP_SEQ
               || (w[15:12] == OP_CH && w[2:0] == 3'b101);
  endfunction

  // WAIT condition: |(mask & ty8[8 * type +: 8]). Types 6 and 7 are never true.
  // Not a function: Icarus puts function arguments in the sensitivity list of each
  // always_comb that calls it, so two callers wake each other in a zero-time loop.
  wire [63:0] ty8 = {16'h0000, ty};

  // Register fields that an op really reads: {fwd, P, S, D}. fwd: its Rs is forwarded.
  function automatic logic [3:0] reads(input logic [15:0] w);
    case (w[15:12])
      OP_PSET, OP_REL: reads = 4'b0101;
      OP_OUT:          reads = 4'b0111;
      OP_IN:           reads = w[1] ? 4'b0000 : 4'b0111;
      OP_DJNZ, OP_LD:  reads = 4'b0010;
      OP_JL, OP_JC:    reads = 4'b0100;
      OP_SEQ:          reads = {3'b001, w[11]};
      OP_ST:           reads = 4'b0110;
      OP_CH: case (w[2:0])
        3'b000, 3'b001, 3'b011, 3'b100: reads = 4'b1111;   // CFGA CFGB CTL WAIT
        3'b010:  reads = 4'b1010;                          // PUSH
        default: reads = 4'b0000;                          // RCV, reserved
      endcase
      default: reads = 4'b0000;                            // LDI HALT, reserved
    endcase
  endfunction

  // The word that execute uses in this clock (0 = none). Separate from execute so
  // rdata_* see this address before the decode body uses them.
  wire [15:0] rd_word = (!running || halted || in_wait || wt_on) ? 16'h0000
                      : defer_v                                  ? defer_word
                      : (asked && hold == 8'h00 && !buf_v)       ? instr
                      : (hold == 8'd1 && asked)                  ? instr
                      : (hold == 8'd1 && buf_v)                  ? buf_word
                      : (hold == 8'd2 && buf_v && !is_pin(buf_word) && !no_prefetch(buf_word)) ? buf_word
                      : 16'h0000;
  assign rf_raddr_p = field_rp(rd_word);
  assign rf_raddr_s = field_rs(rd_word);
  assign rf_raddr_d = field_rd(rd_word);
  // DJNZ: the count is 1, so this is the last pass. Same as rn_dec == 0, but it only picks
  // one ready bit: this is the slowest path (imem word to imem address).
  wire djnz_last = rf_one[rd_word[10:8]];

  // Interlock (docs/isa.md, Register file): hz = the op reads a register whose write has
  // not landed. IN: not sampled yet, or sampled and waiting for the write port. OUTM
  // refill: the stream register, then its pointer. Forwarded Rs reads wait only for what
  // the forwarding (ch_vs) does not cover.
  wire [3:0] rd_use = reads(rd_word);
  wire in_fl = in_samp_v || in_wr_v;
  wire rs_fl = refill_ren || refill_pend;
  wire pt_fl = rs_fl || refill_wb;
  // ch_stall: the CH stage holds a stalled PUSH, no op commits (docs/channels.md 2.1).
  wire hz = ch_stall || (rd_use[2] && ((in_fl && rf_raddr_p == in_rs) || (rs_fl && rf_raddr_p == stream_rs) || (pt_fl && rf_raddr_p == ptr_r)))
         || (rd_use[0] && ((in_fl && rf_raddr_d == in_rs) || (rs_fl && rf_raddr_d == stream_rs) || (pt_fl && rf_raddr_d == ptr_r)))
         || (rd_use[1] && ((in_fl && !rd_use[3] && rf_raddr_s == in_rs)
                           || ((rd_use[3] ? refill_ren : rs_fl) && rf_raddr_s == stream_rs)
                           || (pt_fl && rf_raddr_s == ptr_r)));

  always_comb begin
    asked_addr_n = asked_addr;
    buf_v_n      = buf_v;
    buf_n        = buf_word;
    buf_addr_n   = buf_addr;
    hold_n       = hold;
    defer_v_n    = defer_v;
    defer_n      = defer_word;
    defer_addr_n = defer_addr;
    halted_n     = halted;
    ld_pend_n    = ld_pend;
    ld_dest_n    = ld_dest;
    ld_ret_n     = ld_ret;
    stream_v_n   = stream_v;
    stream_rs_n  = stream_rs;
    ptr_r_n      = ptr_r;
    dptr_n       = dptr;
    bitcnt_n     = bitcnt;
    refill_ren_n = refill_ren;
    refill_pend_n = refill_pend;
    refill_wb_n  = refill_wb;
    man_v_n      = man_v;
    man_at_n     = man_at;
    man_uo_n     = man_uo;
    man_uio_n    = man_uio;
    next_addr_n  = next_addr;
    dmem_ren     = 1'b0;
    dmem_wen     = 1'b0;
    dmem_addr    = 8'h00;
    uo_n         = uo_q;
    uio_n        = uio_q;
    oe_n         = oe_q;
    in_wait_n    = in_wait;
    in_ref_n     = in_ref;
    in_pin_n     = in_pin;
    in_rs_n      = in_rs;
    in_val_n     = in_val;
    in_dur_n     = in_dur;
    in_samp_v_n  = in_samp_v;
    in_samp_at_n = in_samp_at;
    in_wr_v_n    = in_wr_v;
    in_wr_val_n  = in_wr_val;
    wt_on_n      = wt_on;
    wt_mp_n      = wt_mp;
    wt_ms_n      = wt_ms;
    wt_tp_n      = wt_tp;
    wt_ts_n      = wt_ts;
    wt_tov_n     = wt_tov;
    wt_cnt_n     = wt_cnt;
    wto_n        = wto;
    rcv_wr       = 1'b0;
    jc_pend_n    = jc_pend;
    jc_bitq_n    = jc_bitq;
    jc_tgt_n     = jc_tgt;
    in_fire      = 1'b0;
    in_fire_rs   = in_rs;
    in_fire_val  = 8'h00;
    rf_clear     = 1'b0;
    rf_we        = 1'b0;
    rf_waddr     = 3'd0;
    rf_wdata     = 8'h00;
    issue        = 1'b0;
    issue_addr   = next_addr;
    do_start     = 1'b0;
    do_one       = 1'b0;
    do_defer     = 1'b0;
    do_wait      = 1'b0;
    refetch_n    = 1'b0;
    fetched      = 1'b0;
    op_word      = instr;
    op_addr      = asked_addr;
    rn           = instr[10:8];
    rn_dec       = rf_rdata_s - 8'd1;
    dur          = 8'h00;
    level        = 1'b0;
    level2       = 1'b0;
    pin_i        = 4'd0;
    pin2_i       = 4'd0;
    two          = 1'b0;
    skip         = 1'b0;

    if (!running) begin
      asked_addr_n = 10'h000;
      buf_v_n      = 1'b0;
      buf_n        = 16'h0000;
      buf_addr_n   = 10'h000;
      hold_n       = 8'h00;
      defer_v_n    = 1'b0;
      defer_n      = 16'h0000;
      defer_addr_n = 10'h000;
      halted_n     = 1'b0;
      ld_pend_n    = 1'b0;
      ld_dest_n    = 3'd0;
      ld_ret_n     = 10'h000;
      stream_v_n   = 1'b0;
      stream_rs_n  = 3'd0;
      ptr_r_n      = 3'd0;
      dptr_n       = 8'h00;
      bitcnt_n     = 3'd0;
      refill_ren_n = 1'b0;
      refill_pend_n = 1'b0;
      refill_wb_n  = 1'b0;
      man_v_n      = 1'b0;
      man_at_n     = 8'h00;
      man_uo_n     = 8'h00;
      man_uio_n    = 8'h00;
      next_addr_n  = 10'h000;
      rf_clear     = 1'b1;
      uo_n         = 8'hFF;
      uio_n        = 8'h00;
      oe_n         = 8'h00;
      in_wait_n    = 1'b0;
      in_ref_n     = 1'b0;
      in_pin_n     = 4'd0;
      in_rs_n      = 3'd0;
      in_val_n     = 8'h00;
      in_dur_n     = 8'h00;
      in_samp_v_n  = 1'b0;
      in_samp_at_n = 8'h00;
      in_wr_v_n    = 1'b0;
      in_wr_val_n  = 8'h00;
      wt_on_n      = 1'b0;
      wt_tov_n     = 1'b0;
      wt_cnt_n     = 17'd0;
      wto_n        = 1'b0;
      jc_pend_n    = 1'b0;
      jc_bitq_n    = 1'b0;
      jc_tgt_n     = 10'h000;
    end else if (ld_pend) begin
      rf_we       = 1'b1;
      rf_waddr    = ld_dest;
      rf_wdata    = dmem_rdata;
      ld_pend_n   = 1'b0;
      next_addr_n = ld_ret + 10'd1;
      issue       = 1'b1;
      issue_addr  = next_addr_n;
    end else if (jc_pend) begin
      // JC or RCV second clock, the CH stage holds its op. JC: the channel bit or WTO
      // picks the target, jump if 0. RCV: jc_bitq = 1, Rn <- the byte from the stage.
      jc_pend_n   = 1'b0;
      next_addr_n = (jc_bitq || jc_bit) ? ld_ret + 10'd1 : jc_tgt;
      issue       = 1'b1;
      issue_addr  = next_addr_n;
      if (stg_cmt && stg_fn == 3'b101) begin
        rf_we    = 1'b1;
        rf_waddr = stg_a;
        rcv_wr   = 1'b1;                           // data: rcv_byte at the RF port
      end
    end else if (halted) begin
    end else if (wt_on) begin
      // WAIT stall. Keep the prefetched word like INW.
      if (asked && !buf_v) begin
        buf_v_n    = 1'b1;
        buf_n      = instr;
        buf_addr_n = asked_addr;
      end
      if (|(wt_mp & ty8[8 * wt_tp +: 8]) || |(wt_ms & ty8[8 * wt_ts +: 8])) begin
        wt_on_n = 1'b0;
        hold_n  = 8'd1;
        wto_n   = 1'b0;
      end else if (wt_tov && wt_cnt == 17'd0) begin
        wt_on_n = 1'b0;
        hold_n  = 8'd1;
        wto_n   = 1'b1;
      end else
        wt_cnt_n = wt_cnt - 17'd1;
    end else if (in_wait) begin
      // INW stall. Keep the prefetched word like a hold would.
      if (asked && !buf_v) begin
        buf_v_n    = 1'b1;
        buf_n      = instr;
        buf_addr_n = asked_addr;
      end
      if (pin_lvl(in_pin) != in_ref) begin
        in_wait_n   = 1'b0;
        // Rd=1 acts as 2 so a buffered word is consumed at hold==1.
        hold_n      = (in_dur == 8'd1) ? 8'd1 : in_dur - 8'd1;
        in_fire     = 1'b1;
        in_fire_rs  = in_rs;
        in_fire_val = {pin_lvl(in_pin), in_val[7:1]};
      end
    end else if (defer_v) begin
      op_word      = defer_word;
      op_addr      = defer_addr;
      defer_v_n    = 1'b0;
      // Past word 511: as if a HALT stood here. From the stored address, not from the word:
      // the word to address path is the slowest.
      // The same test stands in all three places that pick an op: here, the word just read, hold == 1.
      if (defer_addr[9])
        halted_n = 1'b1;
      else if (hz)
        do_wait = 1'b1;
      else if (is_pin(defer_word))
        do_start = 1'b1;
      else
        do_one = 1'b1;
    end else if (asked && hold == 8'h00 && !buf_v) begin
      op_word = instr;
      op_addr = asked_addr;
      if (asked_addr[9])
        halted_n = 1'b1;
      else if (hz)
        do_wait = 1'b1;
      else if (is_pin(instr))
        do_start = 1'b1;
      else
        do_one = 1'b1;
    end else if (hold != 8'h00) begin
      if (hold == 8'd1 && (asked || buf_v)) begin
        if (asked) begin
          op_word = instr;
          op_addr = asked_addr;
        end else begin
          op_word = buf_word;
          op_addr = buf_addr;
        end
        buf_v_n = 1'b0;
        hold_n  = 8'h00;
        if (!asked)
          fetched = !refetch;
        if (asked ? asked_addr[9] : buf_addr[9])
          halted_n = 1'b1;
        else if (is_pin(op_word))
          do_defer = 1'b1;
        else if (hz)
          do_wait = 1'b1;
        else
          do_one = 1'b1;
      end else if (asked) begin
        buf_v_n    = 1'b1;
        buf_n      = instr;
        buf_addr_n = asked_addr;
        hold_n     = hold - 8'd1;
      end else if (hold == 8'd2 && buf_v && !is_pin(buf_word) && !no_prefetch(buf_word)) begin
        hold_n = hold - 8'd1;
        rn     = buf_word[10:8];
        rn_dec = rf_rdata_s - 8'd1;
        if (buf_word[15:12] == OP_DJNZ && !djnz_last)
          next_addr_n = {1'b0, buf_word[11], buf_word[7:0]};
        else if (buf_word[15:12] == OP_JL && pin_low(rf_rdata_p[3:0]))
          next_addr_n = {1'b0, buf_word[8:0]};
        else if (buf_word[15:12] == OP_HALT)      // JMP: a HALT is never prefetched
          next_addr_n = {1'b0, buf_word[8:0]};
        else
          next_addr_n = buf_addr + 10'd1;
        // DJNZ or JL on a register in flight: this target is a guess, commit issues again.
        refetch_n  = hz && (buf_word[15:12] == OP_DJNZ || buf_word[15:12] == OP_JL);
        issue      = 1'b1;
        issue_addr = next_addr_n;
      end else begin
        hold_n = hold - 8'd1;
        if (!buf_v) begin
          issue      = 1'b1;
          issue_addr = next_addr;
        end
      end
    end else if (!(issue_q && !asked)) begin
      issue      = 1'b1;
      issue_addr = next_addr;
    end

    if (do_wait) begin
      // Keep the op in the defer slot and look again in the next clock. In a stream keep
      // two issues in flight: the op that runs next is the word of the latest address.
      defer_v_n    = 1'b1;
      defer_n      = op_word;
      defer_addr_n = op_addr;
      next_addr_n  = op_addr + 10'd1;
      issue        = issue_q;
      issue_addr   = next_addr_n;
    end else if (do_defer) begin
      defer_v_n    = 1'b1;
      defer_n      = op_word;
      defer_addr_n = op_addr;
      next_addr_n  = op_addr + 10'd1;
    end else if (do_one) begin
      rn     = op_word[10:8];
      rn_dec = rf_rdata_s - 8'd1;
      case (op_word[15:12])
        OP_LDI: begin
          rf_we       = 1'b1;
          rf_waddr    = rn;
          rf_wdata    = op_word[7:0];
          next_addr_n = op_addr + 10'd1;
          issue       = !fetched;
          if (stream_v && rn == stream_rs) begin
            stream_v_n = 1'b0;
            bitcnt_n   = 3'd0;
          end
        end
        OP_DJNZ: begin
          rf_we    = 1'b1;
          rf_waddr = rn;
          rf_wdata = rn_dec;
          if (!djnz_last)
            next_addr_n = {1'b0, op_word[11], op_word[7:0]};
          else
            next_addr_n = op_addr + 10'd1;
          issue = !fetched;
        end
        OP_JC: begin
          // JC (Plan B): issue its target next clock. Rp[7:5] channel, Rp[4:0] index.
          // 30 WTO is registered now; the channel bit (31 and >= NCH read 0) comes from
          // the CH stage (stg_vp) in the pend clock.
          jc_pend_n = 1'b1;
          ld_ret_n  = op_addr;
          jc_tgt_n  = {1'b0, op_word[8:0]};
          jc_bitq_n = (rf_rdata_p[4:0] == 5'd30) && wto;
          // In a stream, keep two issues in flight: the pend clock replaces this one.
          next_addr_n = op_addr + 10'd1;
          issue       = issue_q;
        end
        OP_SEQ: begin
          // SEQ / SNEQ: both addresses the pend clock can pick are the same one here.
          skip        = (rf_rdata_s == (op_word[11] ? rf_rdata_d : op_word[7:0])) ^ (!op_word[11] || op_word[4]);
          jc_pend_n   = 1'b1;
          ld_ret_n    = skip ? op_addr + 10'd1 : op_addr;
          jc_tgt_n    = skip ? op_addr + 10'd2 : op_addr + 10'd1;
          next_addr_n = op_addr + 10'd1;
          issue       = issue_q;
        end
        OP_JL: begin
          // Keep the decision made at hold==2 if its fetch is in flight.
          if (!(fetched && issue_q)) begin
            next_addr_n = pin_low(rf_rdata_p[3:0]) ? {1'b0, op_word[8:0]} : op_addr + 10'd1;
            issue = !fetched;
          end
        end
        OP_LD: begin
          dmem_ren    = 1'b1;
          dmem_addr   = rf_rdata_s;
          rf_we       = 1'b1;
          rf_waddr    = op_word[8:6];
          rf_wdata    = rf_rdata_s + 8'd1;
          ld_pend_n   = 1'b1;
          ld_dest_n   = op_word[11:9];
          ld_ret_n    = op_addr;
          stream_v_n  = 1'b1;
          stream_rs_n = op_word[11:9];
          ptr_r_n     = op_word[8:6];
          dptr_n      = rf_rdata_s + 8'd1;
          bitcnt_n    = 3'd0;
        end
        OP_ST: begin
          dmem_wen    = 1'b1;                     // data: rf_rdata_p
          dmem_addr   = rf_rdata_s;
          rf_we       = 1'b1;
          rf_waddr    = op_word[8:6];
          rf_wdata    = rf_rdata_s + 8'd1;
          next_addr_n = op_addr + 10'd1;
          issue       = !fetched;
        end
        OP_HALT: if (op_word[11]) begin           // JMP: all 9 address bits
          next_addr_n = {1'b0, op_word[8:0]};
          issue       = !fetched;
        end else
          halted_n = 1'b1;
        OP_CH: begin
          next_addr_n = op_addr + 10'd1;
          issue       = !fetched;
          if (op_word[2:0] == 3'b101) begin       // RCV Rn, c, b: Rn written in the pend clock, like JC
            jc_pend_n = 1'b1;
            ld_ret_n  = op_addr;
            jc_bitq_n = 1'b1;
            issue     = issue_q;
          end
          if (op_word[2:0] == 3'b100) begin       // WAIT Rp, Rs, Rd (Rs mask: wt_ms below)
            wt_on_n  = 1'b1;
            wt_mp_n  = rf_rdata_p;
            wt_tp_n  = rf_rdata_d[2:0];
            wt_ts_n  = rf_rdata_d[5:3];
            wt_tov_n = rf_rdata_d[7:6] != 2'b00;
            wt_cnt_n = rf_rdata_d[7:6] == 2'b01 ? 17'd256
                     : rf_rdata_d[7:6] == 2'b10 ? 17'd4096 : 17'd65536;
          end
        end
        // Reserved opcodes and IN modes: no-op, next word.
        default: begin
          next_addr_n = op_addr + 10'd1;
          issue       = !fetched;
        end
      endcase
      if (issue)
        issue_addr = next_addr_n;
    end else if (do_start) begin
      pin_i  = rf_rdata_p[3:0];
      pin2_i = rf_rdata_p[7:4];
      two    = (pin_i != pin2_i);
      dur    = rf_rdata_d;

      if (op_word[15:12] == OP_OUT) begin
        // OUTM (bit 2): IEEE 802.3 Manchester. 1 = low then high, 0 = high then low.
        if (op_word[2]) begin
          level  = ~rf_rdata_s[0];
          level2 = rf_rdata_s[0];
        end else begin
          level  = rf_rdata_s[0];
          level2 = ~rf_rdata_s[0];
        end
        rf_we    = 1'b1;
        rf_waddr = op_word[8:6];
        rf_wdata = {1'b0, rf_rdata_s[7:1]};
        if (op_word[2] && stream_v && op_word[8:6] == stream_rs) begin
          if (bitcnt == 3'd7) begin
            refill_ren_n = 1'b1;
            bitcnt_n     = 3'd0;
          end else
            bitcnt_n = bitcnt + 3'd1;
        end
      end else if (op_word[15:12] == OP_PSET) begin
        // [8]=L1 → pin1; [4]=L2 → pin2. Same pin twice: L1 only.
        level  = op_word[8];
        level2 = two ? op_word[4] : op_word[8];
      end else begin
        level  = 1'b0;
        level2 = 1'b0;
      end

      if (op_word[15:12] == OP_IN) begin
        // Listen only. No uo/uio/oe change.
      end else if (op_word[15:12] == OP_REL) begin
        if (pin_i[3] == 1'b1) begin
          uio_n[pin_i[2:0]] = 1'b0;
          oe_n[pin_i[2:0]]  = 1'b0;
        end else
          uo_n[pin_i[2:0]] = 1'b0;
        if (two) begin
          if (pin2_i[3] == 1'b1) begin
            uio_n[pin2_i[2:0]] = 1'b0;
            oe_n[pin2_i[2:0]]  = 1'b0;
          end else
            uo_n[pin2_i[2:0]] = 1'b0;
        end
      end else begin
        if (pin_i[3] == 1'b0)
          uo_n[pin_i[2:0]] = level;
        else begin
          uio_n[pin_i[2:0]] = level;
          oe_n[pin_i[2:0]]  = 1'b1;
        end
        if (two) begin
          if (pin2_i[3] == 1'b0)
            uo_n[pin2_i[2:0]] = level2;
          else begin
            uio_n[pin2_i[2:0]] = level2;
            oe_n[pin2_i[2:0]]  = 1'b1;
          end
        end
      end

      hold_n      = dur - 8'd1;
      next_addr_n = op_addr + 10'd1;
      issue       = 1'b1;
      issue_addr  = next_addr_n;

      in_samp_v_n = 1'b0;
      if (op_word[15:12] == OP_IN) begin
        in_pin_n = pin_i;
        in_rs_n  = op_word[8:6];
        in_val_n = rf_rdata_s;
        if (op_word[1:0] == 2'b01) begin
          // INW: wait for pin1 to differ from its level now.
          in_wait_n = 1'b1;
          in_ref_n  = pin_lvl(pin_i);
          in_dur_n  = dur;
          hold_n    = 8'h00;
        end else if (dur == 8'd1) begin
          in_fire     = 1'b1;
          in_fire_rs  = op_word[8:6];
          in_fire_val = {pin_lvl(pin_i), rf_rdata_s[7:1]};
        end else begin
          in_samp_v_n  = 1'b1;
          in_samp_at_n = (dur == 8'h00) ? 8'd128 : {1'b0, dur[7:1]};
        end
      end

      man_v_n = 1'b0;
      if (op_word[15:12] == OP_OUT && op_word[2]) begin
        man_at_n = (dur == 8'h00) ? 8'd128 : {1'b0, dur[7:1]};
        if (man_at_n != 8'h00) begin
          man_v_n   = 1'b1;
          man_uo_n  = 8'h00;
          man_uio_n = 8'h00;
          if (pin_i[3] == 1'b0)
            man_uo_n[pin_i[2:0]] = 1'b1;
          else
            man_uio_n[pin_i[2:0]] = 1'b1;
          if (two) begin
            if (pin2_i[3] == 1'b0)
              man_uo_n[pin2_i[2:0]] = 1'b1;
            else
              man_uio_n[pin2_i[2:0]] = 1'b1;
          end
        end
      end
    end

    if (running && man_v && hold == man_at && !do_start) begin
      uo_n    = uo_q ^ man_uo;
      uio_n   = uio_q ^ man_uio;
      man_v_n = 1'b0;
    end

    // IN mid-hold sample. Same clock as the OUTM flip point.
    if (running && in_samp_v && hold == in_samp_at && !do_start) begin
      in_samp_v_n = 1'b0;
      in_fire     = 1'b1;
      in_fire_rs  = in_rs;
      in_fire_val = {pin_lvl(in_pin), in_val[7:1]};
    end
    // 1W: if execute already writes this clock, write the sample next clock.
    if (running && in_wr_v && !rf_we) begin
      rf_we     = 1'b1;
      rf_waddr  = in_rs;
      rf_wdata  = in_wr_val;
      in_wr_v_n = 1'b0;
    end
    if (running && in_fire) begin
      if (!rf_we) begin
        rf_we    = 1'b1;
        rf_waddr = in_fire_rs;
        rf_wdata = in_fire_val;
      end else begin
        in_wr_v_n   = 1'b1;
        in_wr_val_n = in_fire_val;
      end
    end

    // OUTM stream refill lives in leftover hold. 1W: shift already wrote
    // Rs on the start clock; REN, then Rs from dout, then Rm write-back.
    if (running && refill_ren && !ld_pend) begin
      dmem_ren     = 1'b1;
      dmem_addr    = dptr;
      refill_pend_n = 1'b1;
      refill_ren_n = 1'b0;
    end
    if (running && refill_pend && !ld_pend) begin
      rf_we         = 1'b1;
      rf_waddr      = stream_rs;
      rf_wdata      = dmem_rdata;
      rcv_wr        = 1'b0;
      refill_pend_n = 1'b0;
      dptr_n        = dptr + 8'd1;
      refill_wb_n   = 1'b1;
    end
    if (running && refill_wb && !ld_pend && !refill_pend) begin
      if (!rf_we) begin
        rf_we       = 1'b1;
        rf_waddr    = ptr_r;
        rf_wdata    = dptr;
        refill_wb_n = 1'b0;
      end
    end

    if (issue)
      asked_addr_n = issue_addr;
  end

  // ---------------------------------------------------------------- channels
  assign ch_cmt = do_one && op_word[15:12] == OP_CH;

  chans #(.NCH(8), .NBANK(1)) chans (
      .clk     (clk),
      .rst_n   (rst_n),
      .running (running),
      .uio_s1  (uio_s1),
      .byte_s2 (byte_s2),
      .ch_cmt  (stg_cmt),
      .ch_fn   (stg_fn),
      .ch_a    (stg_a),
      .ch_b    (stg_b),
      .ch_byte (stg_byte),
      .ch_l    (stg_l),
      .ch_stall(ch_stall),
      .vp      (stg_vp),
      .vs      (stg_vs),
      .vd      (stg_vd),
      .jc_sel  (stg_vp),
      .jc_bit  (jc_bit),
      .rcv_byte(rcv_byte),
      .ty      (ty),
      .core_uo (uo_n),
      .core_uio(uio_n),
      .core_oe (oe_n),
      .pad_uo  (ch_uo),
      .pad_uio (ch_uio),
      .pad_oe  (ch_oe),
      .st_men  (st_men),
      .st_wen  (st_wen),
      .st_ren  (st_ren),
      .st_addr (st_addr),
      .st_din  (st_din),
      .st_dout (st_dout)
  );

  // CH ops read Rs at [8:6] and forward a same-clock or pending write of Rs (IN
  // sample, deferred IN write, OUTM refill). WAIT latches the forwarded Rs here, outside the execute block, because ch_vs depends on in_fire.
  logic wt_cmt;
  always_comb begin
    if (in_fire && in_fire_rs == op_word[8:6])
      ch_vs = in_fire_val;
    else if (in_wr_v && in_rs == op_word[8:6])
      ch_vs = in_wr_val;
    else if (refill_pend && stream_rs == op_word[8:6])
      ch_vs = dmem_rdata;
    else
      ch_vs = rf_rdata_s;
    wt_cmt = ch_cmt && op_word[2:0] == 3'b100;
  end

  // CH stage: data loads every clock, but holds while a PUSH waits (ch_stall); only stg_cmt makes chans act. do_one is 0 when !running.
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      stg_cmt  <= 1'b0;
      stg_fn   <= 3'd0;
      stg_a    <= 3'd0;
      stg_b    <= 3'd0;
      stg_byte <= 2'd0;
      stg_l    <= 1'b0;
      stg_vp   <= 8'h00;
      stg_vs   <= 8'h00;
      stg_vd   <= 8'h00;
    end else if (!ch_stall || !running) begin  // a stalled PUSH stays in the stage
      stg_cmt  <= ch_cmt;
      stg_fn   <= op_word[2:0];
      stg_a    <= op_word[11:9];
      stg_b    <= op_word[8:6];
      stg_byte <= op_word[5:4];
      stg_l    <= op_word[3];
      stg_vp   <= rf_rdata_p;
      stg_vs   <= ch_vs;
      stg_vd   <= rf_rdata_d;
    end
  end

  // Pad flops: core + channels + link (ch_*), one clock later on the pins.
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      pad_uo  <= 8'hFF;
      pad_uio <= 8'h00;
      pad_oe  <= 8'h00;
    end else begin
      pad_uo  <= ch_uo;
      pad_uio <= ch_uio;
      pad_oe  <= ch_oe;
    end
  end

  always_comb begin
    if (!running)
      pc = 9'h000;
    else if (issue)
      pc = issue_addr[8:0];
    else
      pc = shown;
  end

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      shown      <= 9'h000;
      issue_q    <= 1'b0;
      asked      <= 1'b0;
      asked_addr <= 10'h000;
      uio_s0     <= 8'h00;
      uio_s1     <= 8'h00;
    end else begin
      shown      <= pc;
      issue_q    <= issue;
      asked      <= issue_q;
      asked_addr <= asked_addr_n;
      uio_s0     <= uio_in;
      uio_s1     <= uio_s0;
    end
  end

  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      buf_v      <= 1'b0;
      buf_word   <= 16'h0000;
      buf_addr   <= 10'h000;
      hold       <= 8'h00;
      defer_v    <= 1'b0;
      refetch    <= 1'b0;
      defer_word <= 16'h0000;
      defer_addr <= 10'h000;
      halted     <= 1'b0;
      ld_pend    <= 1'b0;
      ld_dest    <= 3'd0;
      ld_ret     <= 10'h000;
      stream_v   <= 1'b0;
      stream_rs  <= 3'd0;
      ptr_r      <= 3'd0;
      dptr       <= 8'h00;
      bitcnt     <= 3'd0;
      refill_ren <= 1'b0;
      refill_pend <= 1'b0;
      refill_wb  <= 1'b0;
      man_v      <= 1'b0;
      man_at     <= 8'h00;
      man_uo     <= 8'h00;
      man_uio    <= 8'h00;
      next_addr  <= 10'h000;
      uo_q       <= 8'hFF;
      uio_q      <= 8'h00;
      oe_q       <= 8'h00;
      in_wait    <= 1'b0;
      in_ref     <= 1'b0;
      in_pin     <= 4'd0;
      in_rs      <= 3'd0;
      in_val     <= 8'h00;
      in_dur     <= 8'h00;
      in_samp_v  <= 1'b0;
      in_samp_at <= 8'h00;
      in_wr_v    <= 1'b0;
      in_wr_val  <= 8'h00;
      wt_on      <= 1'b0;
      wt_mp      <= 8'h00;
      wt_ms      <= 8'h00;
      wt_tp      <= 3'd0;
      wt_ts      <= 3'd0;
      wt_tov     <= 1'b0;
      wt_cnt     <= 17'd0;
      wto        <= 1'b0;
      jc_pend    <= 1'b0;
      jc_bitq    <= 1'b0;
      jc_tgt     <= 10'h000;
    end else begin
      buf_v      <= buf_v_n;
      buf_word   <= buf_n;
      buf_addr   <= buf_addr_n;
      hold       <= hold_n;
      defer_v    <= defer_v_n;
      refetch    <= refetch_n;
      defer_word <= defer_n;
      defer_addr <= defer_addr_n;
      halted     <= halted_n;
      ld_pend    <= ld_pend_n;
      ld_dest    <= ld_dest_n;
      ld_ret     <= ld_ret_n;
      stream_v   <= stream_v_n;
      stream_rs  <= stream_rs_n;
      ptr_r      <= ptr_r_n;
      dptr       <= dptr_n;
      bitcnt     <= bitcnt_n;
      refill_ren <= refill_ren_n;
      refill_pend <= refill_pend_n;
      refill_wb  <= refill_wb_n;
      man_v      <= man_v_n;
      man_at     <= man_at_n;
      man_uo     <= man_uo_n;
      man_uio    <= man_uio_n;
      next_addr  <= next_addr_n;
      uo_q       <= uo_n;
      uio_q      <= uio_n;
      oe_q       <= oe_n;
      in_wait    <= in_wait_n;
      in_ref     <= in_ref_n;
      in_pin     <= in_pin_n;
      in_rs      <= in_rs_n;
      in_val     <= in_val_n;
      in_dur     <= in_dur_n;
      in_samp_v  <= in_samp_v_n;
      in_samp_at <= in_samp_at_n;
      in_wr_v    <= in_wr_v_n;
      in_wr_val  <= in_wr_val_n;
      wt_on      <= wt_on_n;
      wt_mp      <= wt_mp_n;
      wt_ms      <= wt_cmt ? ch_vs : wt_ms_n;
      wt_tp      <= wt_tp_n;
      wt_ts      <= wt_ts_n;
      wt_tov     <= wt_tov_n;
      wt_cnt     <= wt_cnt_n;
      wto        <= wto_n;
      jc_pend    <= jc_pend_n;
      jc_bitq    <= jc_bitq_n;
      jc_tgt     <= jc_tgt_n;
    end
  end

endmodule
