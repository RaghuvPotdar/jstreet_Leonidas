# SPDX-License-Identifier: Apache-2.0
"""I2C bench parts shared by the I2C tests: controller, open-drain pads with a rise time, bus timing monitor."""
import cocotb

import test_rx as rx


class Ctl(rx.I2CController):
    """test_rx controller plus a bench fault: stuck = SDA held low by the bus."""
    stuck = False
    buf = 0  # extra bus free time after STOP (t_BUF; with a rise time SDA must be seen high first)

    async def stop(self):
        await super().stop()
        await self._wait(self.buf)

    def _set(self, sda=None, scl=None):
        if sda is not None:
            self.sda_rel = sda
        if scl is not None:
            self.scl_rel = scl
        s = 0 if self.stuck else self.sda_rel
        self.pads.drive(target=0xFF & ~(((1 - s) << rx.SDA) | ((1 - self.scl_rel) << rx.SCL)))


class RisePads(rx.Pads):
    """R16: open-drain lines with a rise time. A rising bus level is seen on uio_in only after it has
    been released for more than n clock edges (rise >= n clocks = ceil(t_r / T)). Falls are seen at once."""

    def __init__(self, dut, od, n):
        self.n, self.seen, self.cnt = n, od, {b: 0 for b in range(8) if od >> b & 1}
        super().__init__(dut, od)
        self.rtask = cocotb.start_soon(self._rise())

    def raw(self):
        """Bus level as the drivers set it (the start of a rise)."""
        return rx.Pads.bus(self)

    def bus(self):
        raw = self.raw()
        self.seen &= raw | ~self.od
        return raw & (self.seen | ~self.od)

    async def _rise(self):
        while True:
            await rx.clock_edge(self.dut)
            raw = self.raw()
            for b in self.cnt:
                self.cnt[b] = self.cnt[b] + 1 if raw >> b & 1 and not self.seen >> b & 1 else 0
                if self.cnt[b] > self.n:
                    self.seen |= 1 << b
            self.apply()

    def stop(self):
        self.task.cancel()
        self.rtask.cancel()


# I2C bus timing per speed (UM10204 table 10), in ns: rise time t_r (bench), t_SU;DAT, t_VD;DAT.
SPEED = {"Sm": dict(tr=1000, su=250, vd=3450, buf=4700), "Fm": dict(tr=300, su=100, vd=900, buf=1300)}
CLK_NS = 1000 / 60  # T at 60 MHz


class BusMon:
    """R16 bus monitor, one sample per clock (falling clk edge). SCL rise = the start of the rise
    (raw level); SDA level = the level seen after its rise time. Asserts at every SCL edge:
    - rise: SDA is not mid-rise, and SDA was stable >= t_SU;DAT before it.
    - chip SDA drive changes only while raw SCL is low (t_HD;DAT >= 0).
    - a chip SDA change in an SCL low: SDA at its new level <= t_VD;DAT after the fall. Not checked in an SCL low
      that the chip stretches (UM10204: then only t_SU;DAT before the release counts).
    Records the worst values in clocks: su (min, all rises), su_chip (min, rises after a chip SDA change),
    vd (max), hd (min fall to chip SDA change)."""

    def __init__(self, dut, pads, sp):
        self.dut, self.pads = dut, pads
        self.su_min, self.vd_max = -(-sp["su"] // CLK_NS), sp["vd"] // CLK_NS  # clocks
        self.su = self.su_chip = self.hd = 10 ** 9
        self.vd, self.bad, self.rises = 0, [], 0
        self.task = cocotb.start_soon(self._run())

    async def _run(self):
        from cocotb.triggers import FallingEdge, ReadOnly
        d, c, prev = self.dut, 0, None
        f = last_sd = oe_c = vd_c = held = -1
        while True:
            await FallingEdge(d.clk)
            await ReadOnly()
            raw = self.pads.raw()
            rc, rd = raw >> rx.SCL & 1, raw >> rx.SDA & 1
            sd, co = int(d.uio_in.value) >> rx.SDA & 1, int(d.uio_oe.value) >> rx.SDA & 1
            if int(d.uio_oe.value) >> rx.SCL & 1 and not int(d.uio_out.value) >> rx.SCL & 1:
                held = c
            if prev is not None:
                prc, psd, pco = prev
                if sd != psd:
                    last_sd = c
                if co != pco:
                    if rc:
                        self.bad.append((c, "chip SDA change while SCL high or rising"))
                    else:
                        if oe_c < f:
                            self.hd = min(self.hd, c - f)
                        oe_c = c
                # chip SDA valid: the bus first shows the chip's level (oe 1 -> 0, oe 0 -> released, 1)
                if oe_c > f and vd_c < oe_c and sd == 1 - co:
                    vd_c = c
                if rc and not prc:
                    self.rises += 1
                    su = c - last_sd
                    self.su = min(self.su, su)
                    if rd != sd or su < self.su_min:
                        self.bad.append((c, f"t_SU;DAT {su} clocks, SDA raw {rd} seen {sd}"))
                    if oe_c > f and held < f:  # released while another driver holds SDA low: the chip's part ends at oe_c
                        self.su_chip = min(self.su_chip, su)
                        vd = max(oe_c, vd_c) - f
                        self.vd = max(self.vd, vd)
                        if vd > self.vd_max:
                            self.bad.append((c, f"t_VD;DAT {vd} clocks"))
                if prc and not rc:
                    f = c
            prev = (rc, sd, co)
            c += 1

    def stop(self):
        self.task.cancel()

    def report(self):
        ns = lambda x: round(x * CLK_NS)  # noqa: E731
        return (f"SCL rises {self.rises}: min t_SU;DAT {self.su} clk ({ns(self.su)} ns, need {ns(self.su_min)}), "
                f"chip-driven bits {self.su_chip} clk ({ns(self.su_chip)} ns), "
                f"max t_VD;DAT {self.vd} clk ({ns(self.vd)} ns, limit {ns(self.vd_max)}), "
                f"min chip t_HD;DAT {self.hd} clk ({ns(self.hd)} ns)")
