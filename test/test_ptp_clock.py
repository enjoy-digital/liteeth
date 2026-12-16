#
# This file is part of LiteEth.
#
# Copyright (c) 2026 Vogl Electronic GmbH
# SPDX-License-Identifier: BSD-2-Clause

import unittest

from migen import *

from liteeth.core.ptp.clock import LiteEthPTPClock

NS = int(1e9)


def get_time(dut):
    return (yield dut.seconds)*NS + (yield dut.nanoseconds)


def set_time(dut, seconds, nanoseconds):
    yield dut.set_time.eq((seconds << 32) | nanoseconds)
    yield dut.set.eq(1)
    yield
    yield dut.set.eq(0)
    yield


def set_rate(dut, scaled_ppm):
    yield dut.rate.eq(scaled_ppm)
    yield dut.rate_set.eq(1)
    yield
    yield dut.rate_set.eq(0)
    for _ in range(dut.rate_latency):
        yield


def adjust(dut, nsec):
    yield dut.adjust_nsec.eq(nsec)
    yield dut.adjust.eq(1)
    yield
    yield dut.adjust.eq(0)


class TestPTPClock(unittest.TestCase):
    def test_nominal_increment(self):
        self.assertEqual(LiteEthPTPClock(100e6).tick_inc_nominal, 10 << 32)
        self.assertEqual(LiteEthPTPClock(125e6).tick_inc_nominal,  8 << 32)
        self.assertEqual(LiteEthPTPClock(75e6).tick_inc_nominal, round(1e9*2**32/75e6))

    def test_tick_and_rate(self):
        # 75MHz: 13.33ns per cycle, the fraction must not be lost.
        dut = LiteEthPTPClock(75e6, with_csr=False)
        def bench():
            yield
            t0 = yield from get_time(dut)
            for _ in range(300):
                yield
            self.assertEqual((yield from get_time(dut)) - t0, 4000)
            # +1%: 300 cycles at 13.4666ns.
            yield from set_rate(dut, 10000 << 16)
            t0 = yield from get_time(dut)
            for _ in range(300):
                yield
            self.assertIn((yield from get_time(dut)) - t0, [4039, 4040, 4041])

    def test_rate(self):
        for clk_freq in [100e6, 125e6, 75e6, 1e6]:
            dut     = LiteEthPTPClock(clk_freq, with_csr=False)
            nominal = dut.tick_inc_nominal
            def bench():
                self.assertEqual((yield dut.tick_inc), nominal)
                for scaled_ppm in [1, -1, 65536, -65536, 12345678, -87654321, 100 << 16, -(500 << 16),
                    (10**6) << 16, -(10**6) << 16, 0]:
                    yield from set_rate(dut, scaled_ppm)
                    # tick_inc = nominal*(1 + scaled_ppm/(1e6*2^16)), within one LSB (2^-32 ns).
                    expected = nominal + nominal*scaled_ppm/(10**6 << 16)
                    self.assertLessEqual(abs((yield dut.tick_inc) - expected), 1 + abs(expected - nominal)*1e-9)
                self.assertEqual((yield dut.tick_inc), nominal)
            with self.subTest(clk_freq=clk_freq):
                run_simulation(dut, bench())

    def test_set_and_wrap(self):
        dut = LiteEthPTPClock(100e6, with_csr=False)
        pps = []
        def bench():
            yield from set_time(dut, 0x123456789a, NS - 25)
            # The clock ticks by 10ns from the set value.
            times = []
            for _ in range(4):
                times.append((yield from get_time(dut)))
                pps.append((yield dut.pps))
                yield
            base = 0x123456789a*NS + NS - 25
            self.assertEqual(times, [base, base + 10, base + 20, base + 30])
            self.assertEqual((yield dut.seconds), 0x123456789b)
            self.assertEqual(pps, [0, 0, 0, 1])
            self.assertEqual((yield dut.time), ((yield dut.seconds) << 32) | (yield dut.nanoseconds))
        run_simulation(dut, bench())

    def test_adjust(self):
        dut = LiteEthPTPClock(100e6, with_csr=False)
        def check(nsec):
            t0 = yield from get_time(dut)
            yield from adjust(dut, nsec)
            yield
            # Two cycles went by, and none of their ticks is lost.
            self.assertEqual((yield from get_time(dut)), t0 + 20 + nsec)
            self.assertLess((yield dut.nanoseconds), NS)
        def bench():
            for start in [500, NS - 15, NS//2]:
                for nsec in [1, -1, 499, -499, -500, -501, NS - 1, -(NS - 1), 123456789, -987654321]:
                    yield from set_time(dut, 100, start)
                    yield from check(nsec)
        run_simulation(dut, bench())

    def test_csr(self):
        dut = LiteEthPTPClock(100e6)
        def bench():
            self.assertEqual((yield dut._tick_inc.status), 10 << 32)
            # +100ppm.
            yield dut._adjust_rate.storage.eq(100 << 16)
            yield dut._adjust_rate.re.eq(1)
            yield
            yield dut._adjust_rate.re.eq(0)
            for _ in range(dut.rate_latency):
                yield
            self.assertEqual((yield dut._tick_inc.status), (10 << 32) + (10 << 32)//10000)
            yield dut._set_time.storage.eq((5 << 32) | 1000)
            yield dut._set.re.eq(1)
            yield
            yield dut._set.re.eq(0)
            yield
            yield dut._adjust.storage.eq(-300 & 0xffffffff)
            yield dut._adjust.re.eq(1)
            yield
            yield dut._adjust.re.eq(0)
            yield dut._time_latch.re.eq(1)
            yield
            yield dut._time_latch.re.eq(0)
            yield
            latched = yield dut._time.status
            for _ in range(8):
                yield
            # The latched value does not move.
            self.assertEqual((yield dut._time.status), latched)
            self.assertEqual(latched, (5 << 32) | (1000 + 10 + 10 - 300))
        run_simulation(dut, bench())


if __name__ == "__main__":
    unittest.main()
