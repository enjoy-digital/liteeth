#
# This file is part of LiteEth.
#
# Copyright (c) 2026 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

import unittest

from litex.gen.sim import *

from migen import Record

from liteeth.phy.ecp5rgmii import (
    LiteEthPHYRGMII,
    LiteEthRGMIILinkState,
    LiteEthRGMIIRXClockSpeedDetect,
    LiteEthRGMIIRXDatapath,
    LiteEthRGMIITXClock,
    LiteEthRGMIITXDatapath,
)


class TestECP5RGMIIRXClockSpeedDetect(unittest.TestCase):
    sys_clk_period = 20 # 50MHz.

    def measure(self, rx_clk_period, window_bits=10, windows=4):
        dut  = LiteEthRGMIIRXClockSpeedDetect(sys_clk_freq=1e9/self.sys_clk_period, window_bits=window_bits)
        seen = []

        def generator():
            for _ in range(windows*2**window_bits):
                yield
            seen.append(((yield dut.link_up), (yield dut.speed),
                (yield dut.status.fields.link_status), (yield dut.status.fields.clock_speed)))

        run_simulation(dut, {"sys": [generator()]},
            clocks={"sys": self.sys_clk_period, "eth_rx": rx_clk_period})
        return seen[0]

    def test_rx_clock_speeds(self):
        for rx_clk_period, speed in [(8, 0b10), (40, 0b01), (400, 0b00)]:
            with self.subTest(rx_clk_period=rx_clk_period):
                self.assertEqual(self.measure(rx_clk_period), (1, speed, 1, speed))

    def test_rx_clock_tolerance(self):
        # +-20% around the nominal clocks still decodes the same speed.
        for rx_clk_period, speed in [(7, 0b10), (10, 0b10), (34, 0b01), (48, 0b01), (340, 0b00), (480, 0b00)]:
            with self.subTest(rx_clk_period=rx_clk_period):
                self.assertEqual(self.measure(rx_clk_period)[:2], (1, speed))

    def test_slow_or_stopped_rx_clock_is_link_down(self):
        # 250kHz, and a clock that never ticks during the run.
        for rx_clk_period in (4000, 10**9):
            with self.subTest(rx_clk_period=rx_clk_period):
                self.assertEqual(self.measure(rx_clk_period)[0], 0)


class TestECP5RGMIIPHY(unittest.TestCase):
    def pads(self):
        clock_pads = Record([("tx", 1), ("rx", 1)])
        pads       = Record([("rst_n", 1), ("tx_ctl", 1), ("tx_data", 4), ("rx_ctl", 1), ("rx_data", 4)])
        return clock_pads, pads

    def test_rx_clk_speed_detect_elaborates(self):
        phy = LiteEthPHYRGMII(*self.pads(), with_rx_clk_speed_detect=True, sys_clk_freq=50e6)
        phy.get_fragment()
        self.assertTrue(hasattr(phy, "rx_speed"))
        self.assertTrue(hasattr(phy, "tx_gap_cycles"))
        self.assertFalse(hasattr(phy.rx, "inband_status"))

    def test_rx_clk_speed_detect_needs_sys_clk_freq(self):
        with self.assertRaises(AssertionError):
            LiteEthPHYRGMII(*self.pads(), with_rx_clk_speed_detect=True)

    def test_dynamic_link_still_needs_inband_status(self):
        with self.assertRaises(AssertionError):
            LiteEthPHYRGMII(*self.pads(), with_inband_status=False, with_dynamic_link=True)


class TestECP5RGMIIDynamicSpeed(unittest.TestCase):
    def test_tx_clock_adapts_enable_and_gap_cycles(self):
        link_state = LiteEthRGMIILinkState()
        dut        = LiteEthRGMIITXClock(link_state=link_state, external_tx_clk=True)

        enable_100m = []
        enable_10m  = []

        def eth_tx_generator():
            yield link_state.link_1G.eq(0)
            yield link_state.link_100M.eq(1)
            yield
            self.assertEqual((yield dut.gap_cycles), 120)
            for _ in range(25):
                enable_100m.append((yield dut.tx_enable))
                yield

            yield link_state.link_100M.eq(0)
            yield link_state.link_10M.eq(1)
            yield
            self.assertEqual((yield dut.gap_cycles), 1200)
            for _ in range(60):
                enable_10m.append((yield dut.tx_enable))
                yield

        run_simulation(dut, {"eth_tx": [eth_tx_generator()]}, clocks={"eth_tx": 10})

        pulses_100m = [i for i, enable in enumerate(enable_100m) if enable]
        pulses_10m  = [i for i, enable in enumerate(enable_10m)  if enable]
        self.assertEqual([b - a for a, b in zip(pulses_100m[-4:], pulses_100m[-3:])], [5, 5, 5])
        self.assertEqual([b - a for a, b in zip(pulses_10m[-2:],  pulses_10m[-1:])],  [50])

    def test_loop_clock_keeps_enable_and_uses_wide_gap(self):
        link_state = LiteEthRGMIILinkState()
        dut        = LiteEthRGMIITXClock(link_state=link_state, external_tx_clk=False)

        def generator():
            yield link_state.link_1G.eq(1)
            yield
            self.assertEqual((yield dut.tx_enable), 1)
            self.assertEqual((yield dut.rising), 1)
            self.assertEqual((yield dut.falling), 0)
            self.assertEqual((yield dut.gap_cycles), 12)

            yield link_state.link_1G.eq(0)
            yield link_state.link_100M.eq(1)
            yield
            self.assertEqual((yield dut.tx_enable), 1)
            self.assertEqual((yield dut.rising), 1)
            self.assertEqual((yield dut.falling), 0)
            self.assertEqual((yield dut.gap_cycles), 24)

        run_simulation(dut, generator())

    def test_tx_1g_uses_ddr_byte_each_cycle(self):
        link_state = LiteEthRGMIILinkState()
        dut        = LiteEthRGMIITXDatapath(link_state=link_state)

        def generator():
            yield link_state.link_1G.eq(1)
            yield dut.sink.valid.eq(1)
            yield dut.sink.data.eq(0x5a)
            self.assertEqual((yield dut.sink.ready), 1)
            yield
            yield
            self.assertEqual((yield dut.tx_ctl), 0b11)
            self.assertEqual((yield dut.tx_data), 0x5a)

        run_simulation(dut, generator())

    def test_tx_100m_serializes_byte_over_two_clocks(self):
        link_state = LiteEthRGMIILinkState()
        dut        = LiteEthRGMIITXDatapath(link_state=link_state)

        def generator():
            yield link_state.link_1G.eq(0)
            yield link_state.link_100M.eq(1)
            yield

            yield dut.sink.valid.eq(1)
            yield dut.sink.data.eq(0xab)
            self.assertEqual((yield dut.sink.ready), 1)
            yield
            yield dut.sink.valid.eq(0)
            yield
            self.assertEqual((yield dut.tx_ctl), 0b11)
            self.assertEqual((yield dut.tx_data), 0xbb)
            self.assertEqual((yield dut.sink.ready), 0)

            yield
            self.assertEqual((yield dut.tx_ctl), 0b11)
            self.assertEqual((yield dut.tx_data), 0xaa)
            self.assertEqual((yield dut.sink.ready), 1)

        run_simulation(dut, generator())

    def test_rx_1g_uses_ddr_byte_each_cycle(self):
        link_state = LiteEthRGMIILinkState()
        dut        = LiteEthRGMIIRXDatapath(link_state=link_state)

        def generator():
            yield link_state.link_1G.eq(1)
            yield dut.rx_ctl.eq(0b11)
            yield dut.rx_data.eq(0x5a)
            yield
            yield
            self.assertEqual((yield dut.source.valid), 1)
            self.assertEqual((yield dut.source.data), 0x5a)
            self.assertEqual((yield dut.source.error), 0)

            yield dut.rx_ctl.eq(0b01)
            yield dut.rx_data.eq(0xa5)
            yield
            yield
            self.assertEqual((yield dut.source.valid), 1)
            self.assertEqual((yield dut.source.data), 0xa5)
            self.assertEqual((yield dut.source.error), 1)

            yield dut.rx_ctl.eq(0b11)
            yield
            yield
            self.assertEqual((yield dut.source.error), 1)

            yield dut.rx_ctl.eq(0b00)
            yield
            self.assertEqual((yield dut.source.last), 1)
            yield
            self.assertEqual((yield dut.source.error), 0)

        run_simulation(dut, generator())

    def test_rx_100m_reassembles_two_sdr_nibbles(self):
        link_state = LiteEthRGMIILinkState()
        dut        = LiteEthRGMIIRXDatapath(link_state=link_state)

        def generator():
            yield link_state.link_1G.eq(0)
            yield link_state.link_100M.eq(1)
            yield

            yield dut.rx_ctl.eq(0b11)
            yield dut.rx_data.eq(0x0b)
            yield
            self.assertEqual((yield dut.source.valid), 0)

            yield dut.rx_data.eq(0x0a)
            yield
            self.assertEqual((yield dut.source.valid), 0)

            yield dut.rx_ctl.eq(0b00)
            yield
            self.assertEqual((yield dut.source.valid), 1)
            self.assertEqual((yield dut.source.data), 0xab)
            self.assertEqual((yield dut.source.error), 0)
            self.assertEqual((yield dut.source.last), 1)

        run_simulation(dut, generator())

    def test_rx_100m_combines_nibble_errors(self):
        for error_nibble in [0, 1]:
            with self.subTest(error_nibble=error_nibble):
                link_state = LiteEthRGMIILinkState()
                dut        = LiteEthRGMIIRXDatapath(link_state=link_state)

                def generator():
                    yield link_state.link_1G.eq(0)
                    yield link_state.link_100M.eq(1)
                    yield

                    yield dut.rx_ctl.eq(0b01 if error_nibble == 0 else 0b11)
                    yield dut.rx_data.eq(0x0b)
                    yield

                    yield dut.rx_ctl.eq(0b01 if error_nibble == 1 else 0b11)
                    yield dut.rx_data.eq(0x0a)
                    yield

                    yield dut.rx_ctl.eq(0b00)
                    yield
                    self.assertEqual((yield dut.source.valid), 1)
                    self.assertEqual((yield dut.source.data), 0xab)
                    self.assertEqual((yield dut.source.error), 1)

                run_simulation(dut, generator())

    def test_rx_fixed_speed_propagates_error(self):
        dut = LiteEthRGMIIRXDatapath()

        def generator():
            yield dut.rx_ctl.eq(0b01)
            yield dut.rx_data.eq(0x5a)
            yield
            yield dut.rx_ctl.eq(0b11)
            yield dut.rx_data.eq(0xa5)
            yield
            yield
            self.assertEqual((yield dut.source.valid), 1)
            self.assertEqual((yield dut.source.data), 0x5a)
            self.assertEqual((yield dut.source.error), 1)
            yield
            self.assertEqual((yield dut.source.valid), 1)
            self.assertEqual((yield dut.source.data), 0xa5)
            self.assertEqual((yield dut.source.error), 1)

        run_simulation(dut, generator())

    def test_rx_sdr_error_lasts_until_frame_end(self):
        for speed in (10, 100):
            for error_nibble in (0, 1):
                with self.subTest(speed=speed, error_nibble=error_nibble):
                    link_state = LiteEthRGMIILinkState()
                    dut = LiteEthRGMIIRXDatapath(link_state=link_state)
                    observed = []

                    def driver():
                        yield link_state.link_1G.eq(0)
                        yield link_state.link_100M.eq(speed == 100)
                        yield link_state.link_10M.eq(speed == 10)
                        yield
                        # Two bytes: an error in either nibble of the first must reach the last.
                        for i, nibble in enumerate((0xb, 0xa, 0xd, 0xc)):
                            yield dut.rx_ctl.eq(0b01 if i == error_nibble else 0b11)
                            yield dut.rx_data.eq(nibble)
                            yield
                        yield dut.rx_ctl.eq(0)
                        for _ in range(3):
                            yield
                        # Discard an incomplete errored byte, then start a clean frame.
                        yield dut.rx_ctl.eq(0b01)
                        yield dut.rx_data.eq(0xf)
                        yield
                        yield dut.rx_ctl.eq(0)
                        for _ in range(3):
                            yield
                        for nibble in (2, 1):
                            yield dut.rx_ctl.eq(0b11)
                            yield dut.rx_data.eq(nibble)
                            yield
                        yield dut.rx_ctl.eq(0)
                        for _ in range(3):
                            yield

                    @passive
                    def monitor():
                        while True:
                            if (yield dut.source.valid):
                                observed.append(((yield dut.source.data),
                                    (yield dut.source.error), (yield dut.source.last)))
                            yield

                    run_simulation(dut, [driver(), monitor()])
                    self.assertEqual(observed, [(0xab, 1, 0), (0xcd, 1, 1), (0x12, 0, 1)])


if __name__ == "__main__":
    unittest.main()
