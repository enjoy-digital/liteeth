#
# This file is part of LiteEth.
#
# Copyright (c) 2026 Olivier Hault <5320161+ohault@users.noreply.github.com>
# SPDX-License-Identifier: BSD-2-Clause

import re
import unittest

from migen import *

from litex.gen import *
from litex.gen.sim import *

from litex.gen.fhdl import verilog

from liteeth.common import *
from liteeth.mac.gap import LiteEthMACGap
from liteeth.phy.parallel.rgmii.common import (
    LiteEthRGMIILinkState,
    LiteEthRGMIIRXDatapath,
    LiteEthRGMIITXClock,
    LiteEthRGMIITXDatapath,
)
from liteeth.phy.parallel.rgmii.gw5 import (
    LiteEthPHYRGMII,
    LiteEthRGMIILinkMonitor,
    LiteEthRGMIISpeedDetect,
    LiteEthRGMIITXGap,
)

# In-band status: link, speed, full duplex.
def inband(link, speed):
    return link | {10: 0b00, 100: 0b01, 1000: 0b10}[speed] << 1 | 1 << 3

class Link(LiteXModule):
    """The logic of the PHY between the DDR registers, connected to itself: the wire has the TX frames, and the
    in-band status of an external PHY between them."""
    def __init__(self, measured=None):
        self.state   = state = LiteEthRGMIILinkState()
        self.status  = Signal(4)
        self.rx_ctl  = Signal(2)
        self.rx_data = Signal(8)

        self.tx_clock = LiteEthRGMIITXClock(link_state=state)
        self.tx_gap   = LiteEthRGMIITXGap(state)
        self.gap      = LiteEthMACGap(8, cycles=self.tx_gap.cycles)
        self.tx       = LiteEthRGMIITXDatapath(state, self.tx_clock.tx_enable)
        self.rx       = LiteEthRGMIIRXDatapath(state)
        self.monitor  = LiteEthRGMIILinkMonitor(state, measured=measured)
        self.sync += [
            self.rx_ctl.eq(self.tx.tx_ctl),
            self.rx_data.eq(self.tx.tx_data),
            If(self.tx.tx_ctl == 0, self.rx_data.eq(Cat(self.status, self.status))),
        ]
        self.comb += [
            self.gap.source.connect(self.tx.sink),
            self.rx.rx_ctl.eq(self.rx_ctl),
            self.rx.rx_data.eq(self.rx_data),
            self.monitor.rx_ctl.eq(self.rx_ctl),
            self.monitor.rx_data.eq(self.rx_data),
        ]
        self.sink, self.source = self.gap.sink, self.rx.source

def send(link, frame):
    for n, byte in enumerate(frame):
        yield link.sink.valid.eq(1)
        yield link.sink.data.eq(byte)
        yield link.sink.last.eq(n == len(frame) - 1)
        yield
        while not (yield link.sink.ready):
            yield
    yield link.sink.valid.eq(0)

@passive
def receive(link, frames, idles):
    """Frames received, and idle cycles of the wire before each of them."""
    frame, idle, active = [], 0, 0
    while True:
        if (yield link.rx_ctl):
            if not active:
                idles.append(idle)
            active, idle = 1, 0
        else:
            active, idle = 0, idle + 1
        if (yield link.source.valid):
            assert not (yield link.source.error)
            frame.append((yield link.source.data))
            if (yield link.source.last):
                frames.append(frame)
                frame = []
        yield

class TestGW5RGMII(unittest.TestCase):
    frames = [[(17*n + i) & 0xff for i in range(length)] for n, length in enumerate((64, 65, 72, 1, 2, 100))]

    def test_frames_at_the_speed_of_the_in_band_status(self):
        for speed, cycles in ((10, 2), (100, 2), (1000, 1)):
            with self.subTest(speed=speed):
                link, received, idles = Link(), [], []
                def generator():
                    yield link.status.eq(inband(1, speed))
                    for _ in range(16):
                        yield
                    self.assertEqual((yield link.state.link_up), 1)
                    self.assertEqual([(yield link.state.link_10M), (yield link.state.link_100M),
                        (yield link.state.link_1G)], [speed == 10, speed == 100, speed == 1000])
                    for frame in self.frames:
                        yield from send(link, frame)
                    for _ in range(300):
                        yield
                run_simulation(link, [generator(), receive(link, received, idles)])
                self.assertEqual(received, self.frames)
                # 96 bit times between the frames.
                self.assertGreaterEqual(min(idles[1:]), 12*cycles)
                self.assertLessEqual(max(idles[1:]), 12*cycles + 2)

    def test_speed_changes(self):
        link, received, idles = Link(), [], []
        speeds = (1000, 100, 10, 1000, 10, 100)
        def generator():
            for speed in speeds:
                yield link.status.eq(inband(0, 10)) # No link during the change.
                for _ in range(20):
                    yield
                self.assertEqual((yield link.state.link_up), 0)
                yield link.status.eq(inband(1, speed))
                for _ in range(20):
                    yield
                self.assertEqual((yield link.state.link_up), 1)
                yield from send(link, self.frames[0])
                for _ in range(200):
                    yield
        run_simulation(link, [generator(), receive(link, received, idles)])
        self.assertEqual(received, [self.frames[0]]*len(speeds))

    def test_1g_without_in_band_status(self):
        for status in (0b0000, 0b0111, 0b1111): # Not driven (0), reserved speed.
            with self.subTest(status=status):
                link, received, idles = Link(), [], []
                def generator():
                    yield link.status.eq(status)
                    for _ in range(40):
                        yield
                    self.assertEqual((yield link.state.link_1G), 1)
                    yield from send(link, self.frames[0])
                    for _ in range(100):
                        yield
                run_simulation(link, [generator(), receive(link, received, idles)])
                self.assertEqual(received, [self.frames[0]])

    def test_measured_speed_until_the_phy_reports_a_link(self):
        measured = LiteEthRGMIILinkState()
        link, received, idles = Link(measured), [], []
        def speeds():
            return [(yield link.state.link_10M), (yield link.state.link_100M), (yield link.state.link_1G)]
        def generator():
            # No in-band status: speed of the clock.
            for speed in (100, 10, 1000, 100):
                yield measured.link_10M.eq( speed == 10)
                yield measured.link_100M.eq(speed == 100)
                yield measured.link_1G.eq(  speed == 1000)
                for _ in range(16):
                    yield
                self.assertEqual((yield from speeds()), [speed == 10, speed == 100, speed == 1000])
                yield from send(link, self.frames[0])
                for _ in range(200):
                    yield
            # Then the PHY reports its link: only its status counts, also once the link is down.
            for status, speed in ((inband(1, 1000), 1000), (inband(1, 10), 10), (inband(0, 10), 10)):
                yield link.status.eq(status)
                for _ in range(16):
                    yield
                self.assertEqual((yield from speeds()), [speed == 10, speed == 100, speed == 1000])
        run_simulation(link, [generator(), receive(link, received, idles)])
        self.assertEqual(received, [self.frames[0]]*4)

    def test_speed_measured_from_the_clock(self):
        class DUT(LiteXModule):
            def __init__(self):
                self.cd_sys    = ClockDomain()
                self.cd_eth_rx = ClockDomain()
                self.speed     = LiteEthRGMIISpeedDetect(sys_clk_freq=50e6, window=2e-6)
        for speed, period, code in ((1000, 8, 0b10), (100, 40, 0b01), (10, 400, 0b00)):
            with self.subTest(speed=speed):
                dut = DUT()
                def generator():
                    for _ in range(400): # 4 windows.
                        yield
                    state = dut.speed.link_state
                    self.assertEqual((yield dut.speed._status.fields.speed), code)
                    self.assertEqual([(yield state.link_10M), (yield state.link_100M), (yield state.link_1G)],
                        [speed == 10, speed == 100, speed == 1000])
                run_simulation(dut, {"sys": generator()}, clocks={"sys": 20, "eth_rx": period})

    def test_glitches_of_the_status_are_ignored(self):
        link = Link()
        def generator():
            yield link.status.eq(inband(1, 1000))
            for _ in range(16):
                yield
            for _ in range(10):
                yield link.status.eq(inband(1, 100))
                for _ in range(3):
                    yield
                yield link.status.eq(inband(1, 1000))
                for _ in range(3):
                    yield
                self.assertEqual((yield link.state.link_1G), 1)
        run_simulation(link, generator())

    def test_phy(self):
        def generate(**kwargs):
            clock_pads = Record([("tx", 1), ("rx", 1)])
            pads       = Record([("rst_n", 1), ("rx_ctl", 1), ("rx_data", 4), ("tx_ctl", 1), ("tx_data", 4)])
            phy        = LiteEthPHYRGMII(clock_pads, pads, **kwargs)
            csrs       = {csr.name for csr in phy.get_csrs()}
            phy.cd_sys = ClockDomain()
            from litex.build.gowin.common import gowin_special_overrides
            return phy, csrs, str(verilog.convert(phy, set(clock_pads.flatten()) | set(pads.flatten()),
                special_overrides=gowin_special_overrides))
        phy, csrs, v = generate()
        self.assertFalse(hasattr(phy, "tx_gap_cycles"))
        self.assertNotIn("rx_inband_status", csrs)
        self.assertNotIn("link_1G", v)
        phy, csrs, v = generate(with_inband_status=True)
        self.assertIn("rx_inband_status", csrs)
        self.assertFalse(hasattr(phy, "tx_gap_cycles"))
        phy, csrs, v = generate(with_dynamic_link=True)
        self.assertIn("rx_inband_status", csrs)
        self.assertTrue(hasattr(phy, "tx_gap_cycles"))
        self.assertNotIn("speed_status", csrs)
        _, csrs, _ = generate(with_dynamic_link=True, sys_clk_freq=50e6)
        self.assertIn("speed_status", csrs)
        self.assertIn("rx_inband_status", csrs)
        # The status goes to the sys domain.
        sys_logic = "".join(re.findall(r"always @\(posedge sys_clk\).*?\nend\n", v, re.S))
        self.assertIn("link_monitor_status", sys_logic)

if __name__ == "__main__":
    unittest.main()
