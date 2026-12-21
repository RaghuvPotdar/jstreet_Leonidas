# SPDX-License-Identifier: Apache-2.0
"""Shared bench for the channel tests (docs/channels.md). Not a test module.

Edge numbers: Mon row e is the state after rising edge e (pads, flops) and the
comb values of the clock (e, e+1). A test that drives an input after
`await tick()` drives it at e0 + 1 ns with e0 = mon.e (the spec convention).
Expected edges come from docs/channels.md section 5, not from the RTL.
"""

import cocotb
from cocotb.triggers import ReadOnly, RisingEdge

from test_rx import Pads, asm, clock_edge, load, reset, rtl  # noqa: F401


def cfg_src(c, dpin, cpin=0, gpin=0, ge=0, b=8, nm1=7, msb=0, mode=1, dir=0, gpol=0, se=0, il=0,
            od=0, nb=0, pd=0, rs=0, rv=0, fb=0):
    """CFGA + CFGB of channel c (section 4 field layout). Uses R1..R3."""
    return f"""
    LDI  R1, {(cpin << 4) | dpin}
    LDI  R2, {(c << 5) | (ge << 4) | gpin}
    LDI  R3, {b & 0xFF}
    CFGA R1, R2, R3
    LDI  R1, {(mode << 6) | (msb << 5) | nm1}
    LDI  R2, {(c << 5) | (od << 4) | (il << 3) | (se << 2) | (gpol << 1) | dir}
    LDI  R3, {(fb << 4) | (rv << 3) | (rs << 2) | (pd << 1) | nb}
    CFGB R1, R2, R3
"""


def ctl_src(mask, v):
    return f"""
    LDI  R1, {mask}
    LDI  R2, {v}
    CTL  R1, R2
"""


START = 0x01
STOP = 0x02
CLR = 0x04
FLUSH = 0x08


def chan(dut, i):
    return rtl(dut).chans.g_ch[i].ch


def sig(h, name):
    return int(getattr(h, name).value)


class Mon:
    """Row e: pads after edge e, plus RTL probes. `cmt` = op word that commits at edge e+1.
    pads_only: no internal handle at all (gate level)."""

    def __init__(self, dut, probes=None, pads_only=False):
        self.dut, self.dp, self.rows = dut, None if pads_only else rtl(dut), []
        self.probes = probes or {}
        self.task = cocotb.start_soon(self._run())

    async def _run(self):
        d = self.dut
        while True:
            await RisingEdge(d.clk)
            await ReadOnly()
            r = dict(uo=int(d.uo_out.value), uio=int(d.uio_out.value), oe=int(d.uio_oe.value),
                     uin=int(d.uio_in.value), ui=int(d.ui_in.value))
            dp = self.dp
            r["cmt"] = int(dp.op_word.value) if dp is not None and int(dp.do_one.value) else None
            for k, f in self.probes.items():
                r[k] = f()
            self.rows.append(r)

    @property
    def e(self):
        return len(self.rows) - 1

    def pad(self, e, p):
        r = self.rows[e]
        return (r["uo"] >> p) & 1 if p < 8 else (r["uio"] >> (p - 8)) & 1

    def oe(self, e, p):
        return 1 if p < 8 else (self.rows[e]["oe"] >> (p - 8)) & 1

    def commits(self, pred, after=0):
        """Commit edges (e+1) of the ops whose word satisfies pred."""
        return [e + 1 for e in range(after, len(self.rows)) if self.rows[e]["cmt"] is not None
                and pred(self.rows[e]["cmt"])]

    def rises(self, key, after=0):
        """Edges where probe `key` goes 0 -> nonzero."""
        r = self.rows
        return [e for e in range(max(after, 1), len(r)) if r[e][key] and not r[e - 1][key]]

    def changes(self, f, after=0):
        r = self.rows
        return [e for e in range(max(after, 1), len(r)) if f(e) != f(e - 1)]

    def stop(self):
        self.task.cancel()


def is_ch(fn):
    return lambda w: w >> 12 == 0xF and w & 7 == fn


async def tick(dut, n=1):
    for _ in range(n):
        await clock_edge(dut)


async def boot(dut, src, probes=None, host_oe=0, host_val=0, od=0, target=0xFF):
    """Reset, load, start the monitor. Returns (pads, mon)."""
    await reset(dut)
    pads = Pads(dut, od=od)
    pads.drive(host_oe=host_oe, host_val=host_val, target=target)
    await load(dut, pads, asm(src))
    mon = Mon(dut, probes)
    return pads, mon


def set_uio(pads, p, level):
    """Drive uio pin number p (8..15) from the host side."""
    b = p - 8
    pads.drive(host_oe=pads.host_oe | (1 << b), host_val=(pads.host_val & ~(1 << b)) | (level << b))


def set_ui(dut, p, level):
    v = int(dut.ui_in.value)
    dut.ui_in.value = (v & ~(1 << p)) | (level << p)


def store_entry(dut, c, ptr):
    """(data, meta) of queue entry {c, ptr} from the SRAM models (RTL only)."""
    st = dut.DUT.chstore
    a = (c << 5) | ptr
    lo, hi, me = (int(m.mem[a].value) for m in (st.lo, st.hi, st.meta))
    return (hi << 16) | lo, me


def hlnk_src(mask, stb, tog, en=1):
    """HLNK: mask = {Rs uio, Rp uo}; Rd = {strobe, enable, toggle index}. Uses R1..R3."""
    return f"""
    LDI  R1, {mask & 0xFF}
    LDI  R2, {mask >> 8}
    LDI  R3, {(stb << 4) | (en << 3) | tog}
    HLNK R1, R2, R3
"""


READ, WRITE, STATUS, CHSTAT = 0, 1, 2, 3


class Link:
    """Host side of the link (sections 5, 6). The toggle event is seen at S = e0 + 3
    (2-flop sync plus one flop) for a toggle driven at e0 + 1 ns."""

    def __init__(self, dut, pads, mon, mask, stb, tog):
        self.dut, self.pads, self.mon = dut, pads, mon
        self.pins = [p for p in range(16) if (mask >> p) & 1]
        self.n = len(self.pins)
        self.stb, self.tog = stb, tog
        pads.drive(host_oe=pads.host_oe | (1 << tog))

    def toggle(self, byte=None):
        """Toggle (and put byte on ui_in in the same clock). Returns e0."""
        if byte is not None:
            self.dut.ui_in.value = byte
        self.pads.drive(host_val=self.pads.host_val ^ (1 << self.tog))
        return self.mon.e

    def data(self, e):
        return sum(self.mon.pad(e, p) << i for i, p in enumerate(self.pins))

    def strobe(self, e):
        return self.mon.pad(e, self.stb)

    async def reply(self, nbytes, cmd=None, skew=0, first=None):
        """Collect nbytes (chunk 0 = low bits). Checks the strobe edge of every chunk exactly:
        first chunk strobe at S + 5 (or first + 5 for a waiting READ, first = W), later chunks at
        S + 3, S = toggle e0 + 3. Data is read at the data edge S + 4 / S + 2 (W + 4).
        Returns (value, [(data edge, strobe edge)])."""
        dut, mon = self.dut, self.mon
        chunks = nbytes * 8 // self.n
        got, at = 0, []
        for i in range(chunks):
            e0 = self.toggle(None if skew else (cmd if i == 0 else None))
            if skew and i == 0 and cmd is not None:
                await tick(dut, skew)
                dut.ui_in.value = cmd
            s = e0 + 3
            if i == 0:
                base = s if first is None else None
                if base is None:
                    base = await first()
                d_at, s_at = base + 4, base + 5
            else:
                d_at, s_at = s + 2, s + 3
            while mon.e < s_at + 2:
                await clock_edge(dut)
            st = [self.strobe(e) for e in range(e0, s_at + 2)]
            assert st[: s_at - e0] == [st[0]] * (s_at - e0) and st[s_at - e0] != st[0], \
                f"chunk {i}: strobe edge not at {s_at} (e0 {e0}): {st}"
            d = self.data(d_at)
            assert self.data(s_at) == d and self.data(s_at + 1) == d, f"chunk {i}: data did not hold"
            got |= d << (i * self.n)
            at.append((d_at, s_at))
        return got, at

    async def write(self, cmd, data_bytes):
        e = self.toggle(cmd)
        await tick(self.dut, 6)
        last = None
        for b in data_bytes:
            last = self.toggle(b)
            await tick(self.dut, 6)
        return last


async def until_commit(dut, mon, pred, n=1, timeout=2000, settle=4):
    """Run until n ops matching pred have committed, then `settle` more clocks. Returns the edges."""
    for _ in range(timeout):
        got = mon.commits(pred)
        if len(got) >= n:
            await tick(dut, settle)
            return got
        await clock_edge(dut)
    raise AssertionError(f"fixture: op not committed within {timeout} clocks")


class HostLink:
    """Host side of the push link (docs/channels.md sections 5, 6). Pure Python core: `step`.

    Row e = pins after edge e. A uio[7] change seen in row e is the toggle edge; uo[3:0]
    is sampled in row e + k. `step` returns the uio[6] level the host drives at e + 1 ns,
    so an ACK rise returned at row e0 gives K = e0 + 3 at the chip (section 5).
    Busy (section 5): s1 after edge e is the level driven at row e - 2, so the chip does not
    take a message if the host drove high on a row in [M - 2, T - 1]. A rise at row T or later
    is an ACK. M = first toggle - 1 - R/2, so the model needs the rate R.
    Records: xfers (toggle edge, sample edge, nibble), nib_changes (edges where uo[3:0]
    changes), msgs (one dict per framed or dropped message, status taken/dup/busy/silence).
    """

    def __init__(self, r, k=0, s_h=64, ack_delay=0, ack_high=4, ack_low=4):
        assert r >= 2 and r % 2 == 0, f"HostLink: R must be even and >= 2, got {r}"
        assert k <= r // 2 - 1, f"HostLink: k={k} is past the hold time R/2 - 1 = {r // 2 - 1}"
        assert 0 <= k <= ack_delay, f"HostLink: need 0 <= k <= ack_delay, got k={k} ack_delay={ack_delay}"
        assert ack_high >= 4 and ack_low >= 4, "HostLink: ACK pulse high >= 4, low >= 4 (6.4)"
        self.r, self.k, self.s_h, self.ack_delay, self.ack_high, self.ack_low = r, k, s_h, ack_delay, ack_high, ack_low
        self.e = self.tog = self.nib = None
        self.last_tog = 0
        self.pend = []  # (toggle edge, sample edge)
        self.cur = []  # xfers of the message in progress
        self.last_seq = None
        self.hold = "off"  # off, on, release
        self.rise = None  # pending ACK rise edge
        self.low_ok = 0  # first edge the next ACK may rise
        self.xfers, self.nib_changes, self.msgs, self.acks = [], [], [], []
        self.pin = {}  # row -> level driven after that row (rows start where step starts)

    def busy(self):
        self.hold = "on"

    def release(self, rule=True):
        """rule: the 6.4 host rule (stay high until S_h with no toggle, reset position, lower).
        rule=False lowers at once (a bench that forces the pin)."""
        self.hold = "release" if rule else "off"

    def _drop(self, e, status):
        self.msgs.append(dict(status=status, at=e, xfers=self.cur))
        self.cur = []

    def step(self, e, tog, nib):
        assert self.e is None or e == self.e + 1, f"HostLink: row {e} after {self.e}"
        if self.e is not None:
            if tog != self.tog:
                self.last_tog = e
                self.pend.append((e, e + self.k))
            if nib != self.nib:
                self.nib_changes.append(e)
        self.e, self.tog, self.nib = e, tog, nib
        while self.pend and self.pend[0][1] == e:
            self.cur.append((self.pend.pop(0)[0], e, nib))
            self.xfers.append(self.cur[-1])
            self._frame(e)
        if self.cur and e - self.last_tog >= self.s_h:
            self._drop(e, "busy" if self.hold != "off" else "silence")
        if self.hold == "release" and e - self.last_tog >= self.s_h:
            self.cur and self._drop(e, "busy")
            self.hold = "off"
        ack = self.rise is not None and self.rise <= e < self.rise + self.ack_high
        if self.rise is not None and e == self.rise + self.ack_high - 1:
            self.low_ok, self.rise = e + 1 + self.ack_low, None
        self.pin[e] = int(ack or self.hold != "off")
        return self.pin[e]

    def _frame(self, e):
        n = [x[2] for x in self.cur]
        if len(n) < 3:
            return
        assert n[1] & 4 == 0, f"HostLink: transfer 2 bit 2 must be 0, got {n[1]:04b}"
        count = (n[1] & 3) << 4 | n[2]
        assert count <= 32, f"HostLink: count {count} > 32"
        if len(n) < 3 + 2 * count:
            return
        m = dict(ch=n[0] & 7, loss=n[0] >> 3, seq=n[1] >> 3, count=count, at=e, xfers=self.cur,
                 bytes=bytes(n[3 + 2 * j] | n[4 + 2 * j] << 4 for j in range(count)))
        self.cur = []
        self.msgs.append(m)
        t = m["xfers"][-1][0]
        mm = m["xfers"][0][0] - 1 - self.r // 2
        if any(self.pin.get(x, 0) for x in range(mm - 2, t)):
            m["status"] = "busy"  # the chip does not take it either (section 5, Busy)
            return
        m["status"] = "dup" if m["seq"] == self.last_seq else "taken"
        self.last_seq = m["seq"]
        self.rise = max(t + self.ack_delay, self.low_ok)
        # a busy level already high on a row in [T, e] is the ACK rise (row e: the hold level)
        self.pin[e] = int(self.hold != "off")
        m["ack"] = next((x for x in range(t, e + 1) if self.pin[x]), self.rise)
        self.acks.append(m["ack"])

    def taken(self):
        return [m for m in self.msgs if m["status"] == "taken"]

    @staticmethod
    def units(m, n):
        """Units of N bits from message m (6.2: whole units, low byte first, upper bits 0)."""
        bpu = (n + 7) // 8
        b = m["bytes"]
        assert len(b) % bpu == 0, f"HostLink: count {len(b)} is not whole {bpu}-byte units"
        u = [int.from_bytes(b[i:i + bpu], "little") for i in range(0, len(b), bpu)]
        assert all(x >> n == 0 for x in u), f"HostLink: unit above {n} bits in {u}"
        return u

    async def run(self, dut, pads, mon, pre=0):
        """Thin cocotb adapter: feed row e, drive uio[6] at e + 1 ns. pre = uio[6] level before
        the first row (6.1: the host drives it from reset). Start with cocotb.start_soon."""
        set_uio(pads, 14, pre)
        while True:
            await clock_edge(dut)
            e = mon.e
            set_uio(pads, 14, self.step(e, mon.pad(e, 15), mon.rows[e]["uo"] & 0xF))
