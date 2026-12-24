#
# This file is part of LiteEth.
#
# Copyright (c) 2026 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

import unittest
from types import SimpleNamespace
from unittest import mock

from migen import Signal, run_simulation

import liteeth.phy.a7_1000basex as a7_1000basex
from liteeth.phy.serial.gtp_7series import QPLLChannel
from liteeth.phy.pcs_1000basex import PCS
from liteeth.phy.serial.basex.wrappers.a7_gtp import LinkDownReset


class TestA72500BASEX(unittest.TestCase):
    @staticmethod
    def make_pads():
        return SimpleNamespace(
            rxn = Signal(),
            rxp = Signal(),
            txn = Signal(),
            txp = Signal(),
        )

    def test_pcs_kwargs_override_default_timer_clock(self):
        pcs_config = {}

        def make_pcs(**kwargs):
            pcs_config.update(kwargs)
            return PCS(**kwargs)

        with mock.patch.object(a7_1000basex, "PCS", side_effect=make_pcs):
            a7_1000basex.A7_2500BASEX(
                qpll_channel = QPLLChannel(0),
                data_pads    = self.make_pads(),
                sys_clk_freq = 100e6,
                with_csr     = False,
                pcs_kwargs   = {"eth_tx_clk_freq": 125e6},
            )

        self.assertEqual(pcs_config["eth_tx_clk_freq"], 125e6)
        self.assertTrue(pcs_config["lsb_first"])

    def test_optional_pcs_buffers_are_exposed_at_phy_boundary(self):
        dut = a7_1000basex.A7_2500BASEX(
            qpll_channel     = QPLLChannel(0),
            data_pads        = self.make_pads(),
            sys_clk_freq     = 100e6,
            with_csr         = False,
            with_pcs_buffers = True,
        )

        self.assertIs(dut.sink, dut.tx_pcs_buffer.sink)
        self.assertIs(dut.source, dut.rx_pcs_buffer.source)


class TestLinkDownReset(unittest.TestCase):
    def test_resets_only_while_the_link_stays_down(self):
        link_up = Signal()
        # 1 kHz "sys" clock: 10-cycle timeout, 2-cycle reset pulse.
        dut = LinkDownReset(link_up, sys_clk_freq=1e3, timeout=10e-3, pulse_time=2e-3)
        trace = []

        def stimulus():
            yield link_up.eq(1)
            for _ in range(40):                     # Link up: never reset.
                trace.append(("up", (yield dut.reset)))
                yield
            yield link_up.eq(0)
            for _ in range(60):                     # Link down: periodic resets.
                trace.append(("down", (yield dut.reset)))
                yield
            self.count = (yield dut.count)

        run_simulation(dut, stimulus())
        self.assertFalse(any(r for state, r in trace if state == "up"))
        down = [r for state, r in trace if state == "down"]
        # Pulses of 2 cycles, separated by the timeout.
        starts = [i for i in range(1, len(down)) if down[i] and not down[i - 1]]
        self.assertGreaterEqual(len(starts), 3)
        self.assertTrue(all(down[i] and down[i + 1] and not down[i + 2] for i in starts[:-1]))
        self.assertEqual(self.count, len(starts))


class TestA71000BASEXLinkDownReset(unittest.TestCase):
    @staticmethod
    def make_pads():
        return SimpleNamespace(rxn=Signal(), rxp=Signal(), txn=Signal(), txp=Signal())

    def test_off_by_default(self):
        dut = a7_1000basex.A7_1000BASEX(QPLLChannel(0), self.make_pads(), sys_clk_freq=100e6)
        self.assertIsNone(dut.link_down_reset)
        self.assertFalse(hasattr(dut, "_link_resets"))

    def test_enabled_adds_the_watchdog_and_its_counter(self):
        dut = a7_1000basex.A7_1000BASEX(QPLLChannel(0), self.make_pads(), sys_clk_freq=100e6,
            link_down_reset_time=2.0)
        self.assertIsNotNone(dut.link_down_reset)
        self.assertTrue(hasattr(dut, "_link_resets"))
        self.assertEqual(dut.link_down_reset.timer.wait.nbits, 1)


if __name__ == "__main__":
    unittest.main()
