#
# This file is part of LiteEth.
#
# SPDX-License-Identifier: BSD-2-Clause

import unittest

from migen import *

from litex.gen import LiteXModule
from litex.gen.sim import passive, run_simulation
from litex.build.io import DDRInput

from liteeth.phy.parallel.rgmii import gw5
from liteeth.phy.parallel.rgmii.ecp5 import LiteEthRGMIILinkState


class _SpeedDUT(LiteXModule):
    def __init__(self):
        self.cd_sys    = ClockDomain()
        self.cd_eth_rx = ClockDomain()
        self.speed = gw5.LiteEthRGMIISpeedDetect(sys_clk_freq=50e6, window=2e-6)


class TestGW5RGMIISpeedDetect(unittest.TestCase):
    def detect(self, rx_period):
        dut = _SpeedDUT()
        result = {}

        def gen():
            for _ in range(400): # 4 windows of 2us at 50MHz.
                yield
            result["speed"] = (yield dut.speed._status.fields.speed)
            result["1G"]    = (yield dut.speed.link_state.link_1G)
            result["100M"]  = (yield dut.speed.link_state.link_100M)
            result["10M"]   = (yield dut.speed.link_state.link_10M)

        run_simulation(dut, {"sys": gen()}, clocks={"sys": 20, "eth_rx": rx_period})
        return result

    def test_1g(self):
        r = self.detect(rx_period=8)   # 125MHz.
        self.assertEqual(r["speed"], 0b10)
        self.assertEqual((r["1G"], r["100M"], r["10M"]), (1, 0, 0))

    def test_100m(self):
        r = self.detect(rx_period=40)  # 25MHz.
        self.assertEqual(r["speed"], 0b01)
        self.assertEqual((r["1G"], r["100M"], r["10M"]), (0, 1, 0))

    def test_10m(self):
        r = self.detect(rx_period=400) # 2.5MHz.
        self.assertEqual(r["speed"], 0b00)
        self.assertEqual((r["1G"], r["100M"], r["10M"]), (0, 0, 1))


class TestGW5RGMIIDynamicLink(unittest.TestCase):
    def test_phy_elaborates(self):
        clock_pads = Record([("tx", 1), ("rx", 1)])
        pads       = Record([("rst_n", 1), ("rx_ctl", 1), ("rx_data", 4), ("tx_ctl", 1), ("tx_data", 4)])
        phy = gw5.LiteEthPHYRGMII(clock_pads, pads, with_dynamic_link=True, sys_clk_freq=50e6)
        self.assertTrue(hasattr(phy, "tx_gap_cycles"))
        fragment = phy.get_fragment()
        self.assertTrue(any(isinstance(s, DDRInput) for s in fragment.specials))

    def test_dynamic_link_requires_sys_clk_freq(self):
        clock_pads = Record([("tx", 1), ("rx", 1)])
        pads       = Record([("rx_ctl", 1), ("rx_data", 4), ("tx_ctl", 1), ("tx_data", 4)])
        with self.assertRaises(AssertionError):
            gw5.LiteEthPHYRGMII(clock_pads, pads, with_dynamic_link=True)

    def test_rx_100m_assembles_nibbles(self):
        # At 100Mbps, each byte arrives as two SDR nibbles (low first), on both DDR edges.
        link_state = LiteEthRGMIILinkState()
        pads = Record([("rx_ctl", 1), ("rx_data", 4)])
        dut  = gw5.LiteEthPHYRGMIIRX(pads, link_state=link_state)
        fragment = dut.get_fragment()
        captures = [(s.o1, s.o2) for s in sorted(fragment.specials, key=lambda s: s.duid)
            if isinstance(s, DDRInput)]
        self.assertEqual(len(captures), 5) # Control, then data bits 0..3.
        fragment.specials.clear()
        data     = [0x5a, 0xc3, 0x1e]
        observed = []

        def driver():
            yield link_state.link_1G.eq(0)
            yield link_state.link_100M.eq(1)
            for _ in range(4):
                yield
            for byte in data:
                for nibble in (byte & 0xf, byte >> 4):
                    yield captures[0][0].eq(1)
                    yield captures[0][1].eq(1)
                    for bit, (rising, falling) in enumerate(captures[1:]):
                        yield rising.eq((nibble >> bit) & 1)
                        yield falling.eq((nibble >> bit) & 1)
                    yield
            yield captures[0][0].eq(0)
            yield captures[0][1].eq(0)
            for _ in range(8):
                yield

        @passive
        def monitor():
            while True:
                if (yield dut.source.valid):
                    observed.append((yield dut.source.data))
                yield

        run_simulation(fragment, [driver(), monitor()])
        self.assertEqual(observed, data)


if __name__ == "__main__":
    unittest.main()
