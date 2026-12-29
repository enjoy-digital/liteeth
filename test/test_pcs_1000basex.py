#
# This file is part of LiteEth.
#
# Copyright (c) 2026 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

import random
import unittest

from migen import *
from litex.gen import LiteXContext, LiteXModule
from litex.gen.sim import run_simulation, passive
from litex.soc.cores.code_8b10b import K, D, Encoder

from liteeth.mac.gap import LiteEthMACGap
from liteeth.phy.pcs_1000basex import (
    PCS,
    PCSGearbox,
    PCSSGMIITimer,
    PCSRX,
    PCSTX,
    SGMII_10MBPS_SPEED,
    SGMII_100MBPS_SPEED,
    SGMII_1000MBPS_SPEED,
)


# Helpers ------------------------------------------------------------------------------------------

class PCSLoopbackDUT(LiteXModule):
    def __init__(self, lsb_first=False, with_rx_restart=False, **pcs_kwargs):
        self.pcs_a = PCS(
            lsb_first=lsb_first,
            check_period=32/125e6,
            breaklink_time=1/125e6,
            more_ack_time=1/125e6,
            sgmii_ack_time=1/125e6,
            **pcs_kwargs
        )
        self.pcs_b = PCS(
            lsb_first=lsb_first,
            check_period=32/125e6,
            breaklink_time=1/125e6,
            more_ack_time=1/125e6,
            sgmii_ack_time=1/125e6,
            **pcs_kwargs
        )
        self.b_rx_ce = Signal(reset=1) # Clear to cut the A -> B direction.

        self.comb += [
            self.pcs_a.tbi_rx.eq(self.pcs_b.tbi_tx),
            self.pcs_b.tbi_rx.eq(self.pcs_a.tbi_tx),
            self.pcs_a.tbi_rx_ce.eq(1),
            # Model a receiver that cannot provide code groups while held in reset.
            self.pcs_b.tbi_rx_ce.eq(self.b_rx_ce & (~self.pcs_b.restart if with_rx_restart else 1)),
        ]


class PCSRXEncodedDUT(LiteXModule):
    def __init__(self, lsb_first=False):
        self.rx  = PCSRX(lsb_first=lsb_first)
        self.enc = Encoder(lsb_first=lsb_first)
        self.comb += self.rx.decoder.input.eq(self.enc.output[0])


class PCSGearboxDUT(LiteXModule):
    def __init__(self):
        self.clock_domains.cd_eth_tx      = ClockDomain("eth_tx")
        self.clock_domains.cd_eth_tx_half = ClockDomain("eth_tx_half")
        self.clock_domains.cd_eth_rx      = ClockDomain("eth_rx")
        self.clock_domains.cd_eth_rx_half = ClockDomain("eth_rx_half")
        self.gearbox = PCSGearbox()


# Test PCS Gearbox ---------------------------------------------------------------------------------

class TestPCSGearbox(unittest.TestCase):
    def test_tx_packs_two_10b_symbols_to_half_rate_word(self):
        dut = PCSGearboxDUT()
        observed = []

        def eth_tx_generator():
            for data in range(1, 9):
                yield dut.gearbox.tx_data.eq(data)
                yield

        def eth_tx_half_generator():
            for _ in range(6):
                yield
                observed.append((yield dut.gearbox.tx_data_half))

        run_simulation(dut, {
            "eth_tx":      [eth_tx_generator()],
            "eth_tx_half": [eth_tx_half_generator()],
        }, clocks={
            "eth_tx":      10,
            "eth_tx_half": 20,
            "eth_rx":      10,
            "eth_rx_half": 20,
        })
        self.assertEqual(observed[1:5], [
            (2 << 10) | 1,
            (4 << 10) | 3,
            (6 << 10) | 5,
            (8 << 10) | 7,
        ])

    def test_rx_unpacks_half_rate_word_to_two_10b_symbols(self):
        dut = PCSGearboxDUT()
        observed = []

        def eth_rx_half_generator():
            for lo, hi in [(1, 2), (3, 4), (5, 6)]:
                yield dut.gearbox.rx_data_half.eq((hi << 10) | lo)
                yield

        def eth_rx_generator():
            for _ in range(8):
                yield
                observed.append((yield dut.gearbox.rx_data))

        run_simulation(dut, {
            "eth_rx":      [eth_rx_generator()],
            "eth_rx_half": [eth_rx_half_generator()],
        }, clocks={
            "eth_tx":      10,
            "eth_tx_half": 20,
            "eth_rx":      10,
            "eth_rx_half": 20,
        })
        self.assertEqual(observed[1:7], [2, 1, 4, 3, 6, 5])


# Test PCS SGMII Timer -----------------------------------------------------------------------------

class TestPCSSGMIITimer(unittest.TestCase):
    def check_timer_period(self, speed, period):
        dut = PCSSGMIITimer(speed=Signal(2, reset=speed))
        done_cycles = []

        def generator():
            yield dut.enable.eq(1)
            for cycle in range(period * 3 + 2):
                if (yield dut.done):
                    done_cycles.append(cycle)
                yield

        run_simulation(dut, generator())
        self.assertGreaterEqual(len(done_cycles), 3)
        self.assertEqual(done_cycles[1] - done_cycles[0], period)
        self.assertEqual(done_cycles[2] - done_cycles[1], period)

    def test_10mbps_period(self):
        self.check_timer_period(SGMII_10MBPS_SPEED, 100)

    def test_100mbps_period(self):
        self.check_timer_period(SGMII_100MBPS_SPEED, 10)

    def test_1000mbps_period(self):
        self.check_timer_period(SGMII_1000MBPS_SPEED, 1)


# Test PCS Autoneg Config --------------------------------------------------------------------------

class TestPCSAutonegConfig(unittest.TestCase):
    def make_dut(self, **kwargs):
        return PCS(
            check_period=8/125e6,
            breaklink_time=1/125e6,
            more_ack_time=1/125e6,
            sgmii_ack_time=1/125e6,
            **kwargs
        )

    def test_1000basex_advertises_full_duplex(self):
        dut = self.make_dut()

        def generator():
            yield dut.config_empty.eq(0)
            yield dut.lp_abi.o.eq(0x0020)
            yield
            yield
            self.assertEqual((yield dut.tx.config_reg), 0x0020)
            self.assertEqual((yield dut.tx.sgmii_speed), SGMII_1000MBPS_SPEED)
            self.assertEqual((yield dut.rx.sgmii_speed), SGMII_1000MBPS_SPEED)

        run_simulation(dut, generator(), clocks={
            "sys":    10,
            "eth_tx": 10,
            "eth_rx": 10,
        })

    def test_forced_sgmii_advertises_sgmii_1000_full_duplex(self):
        dut = self.make_dut(sgmii=True)

        def generator():
            yield dut.config_empty.eq(0)
            yield dut.lp_abi.o.eq(0x0000) # Nothing received yet.
            yield
            yield
            self.assertEqual((yield dut.tx.config_reg), 0x1801)
            self.assertEqual((yield dut.tx.sgmii_speed), SGMII_1000MBPS_SPEED)
            self.assertEqual((yield dut.rx.sgmii_speed), SGMII_1000MBPS_SPEED)

        run_simulation(dut, generator(), clocks={
            "sys":    10,
            "eth_tx": 10,
            "eth_rx": 10,
        })

    def test_with_csr_keeps_autoneg_and_csr_fsms(self):
        class Top:
            sys_clk_freq = int(100e6)

        old_top = LiteXContext.top
        LiteXContext.top = Top()
        try:
            dut = PCS(with_csr=True)
        finally:
            LiteXContext.top = old_top

        self.assertIn("AUTONEG-BREAKLINK", dut.fsm.actions)
        self.assertIn("RUNNING", dut.fsm.actions)
        self.assertIn("DOWN", dut.csr_fsm.actions)
        self.assertIn("UP", dut.csr_fsm.actions)

    def test_sgmii_advertises_speed_and_duplex(self):
        dut = self.make_dut()

        def generator():
            yield dut.config_empty.eq(0)
            yield dut.link_up.eq(1)
            for speed in [SGMII_10MBPS_SPEED, SGMII_100MBPS_SPEED, SGMII_1000MBPS_SPEED]:
                yield dut.lp_abi.o.eq((1 << 15) | (speed << 10) | 1)
                for _ in range(2):
                    yield dut.lp_abi.o.eq((1 << 15) | (speed << 10) | 1)
                    yield
                self.assertEqual((yield dut.is_sgmii), 1)
                self.assertEqual((yield dut.linkdown), 0)
                self.assertEqual((yield dut.tx.sgmii_speed), speed)
                self.assertEqual((yield dut.tx.config_reg),
                    (1 << 12) | (speed << 10) | 1)

        run_simulation(dut, generator(), clocks={
            "sys":    10,
            "eth_tx": 10,
            "eth_rx": 10,
        })

    def test_sgmii_remote_link_down_is_not_advertised_up(self):
        dut = self.make_dut()

        def generator():
            yield dut.config_empty.eq(0)
            yield dut.link_up.eq(1)
            yield dut.lp_abi.o.eq((SGMII_1000MBPS_SPEED << 10) | 1)
            yield
            yield
            self.assertEqual((yield dut.linkdown), 1)
            self.assertEqual((yield dut.tx.config_reg[15]), 0)

        run_simulation(dut, generator(), clocks={
            "sys":    10,
            "eth_tx": 10,
            "eth_rx": 10,
        })

    def test_sgmii_reserved_speed_forces_link_down_and_clamps_timer_speed(self):
        dut = self.make_dut()

        def generator():
            yield dut.config_empty.eq(0)
            yield dut.lp_abi.o.eq((1 << 15) | (0b11 << 10) | 1)
            yield dut.lp_abi.i.eq((0b11 << 10) | 1)
            yield
            yield
            self.assertEqual((yield dut.is_sgmii), 1)
            self.assertEqual((yield dut.linkdown), 1)
            self.assertEqual((yield dut.tx.sgmii_speed), SGMII_1000MBPS_SPEED)
            self.assertEqual((yield dut.rx.sgmii_speed), SGMII_1000MBPS_SPEED)
            self.assertEqual((yield dut.tx.config_reg[10:12]), SGMII_1000MBPS_SPEED)

        run_simulation(dut, generator(), clocks={
            "sys":    10,
            "eth_tx": 10,
            "eth_rx": 10,
        })

    def test_two_1000basex_pcs_autonegotiate_to_link_up(self):
        for lsb_first in [False, True]:
            dut = PCSLoopbackDUT(lsb_first=lsb_first)

            def generator():
                for _ in range(160):
                    if (yield dut.pcs_a.link_up) and (yield dut.pcs_b.link_up):
                        self.assertEqual((yield dut.pcs_a.is_sgmii), 0)
                        self.assertEqual((yield dut.pcs_b.is_sgmii), 0)
                        return
                    yield
                self.fail("1000BASE-X PCS pair did not complete autonegotiation")

            run_simulation(dut, generator(), clocks={
                "sys":    10,
                "eth_tx": 10,
                "eth_rx": 10,
            })

    def test_two_1000basex_pcs_autonegotiate_with_asymmetric_clocks(self):
        dut = PCSLoopbackDUT()

        def generator():
            for _ in range(260):
                if (yield dut.pcs_a.link_up) and (yield dut.pcs_b.link_up):
                    self.assertEqual((yield dut.pcs_a.is_sgmii), 0)
                    self.assertEqual((yield dut.pcs_b.is_sgmii), 0)
                    return
                yield
            self.fail("1000BASE-X PCS pair did not complete autonegotiation")

        run_simulation(dut, generator(), clocks={
            "sys":     7,
            "eth_tx": 10,
            "eth_rx": 11,
        })

    def test_autoneg_timers_scale_with_eth_tx_clk_freq(self):
        state_cycles = {}

        for clk_freq in [125e6, 250e6]:
            dut = PCS(
                check_period=100/125e6,
                breaklink_time=4/125e6,
                more_ack_time=1/125e6,
                sgmii_ack_time=1/125e6,
                eth_tx_clk_freq=clk_freq,
            )

            def generator():
                for cycle in range(20):
                    if (yield dut.fsm.state) == 1:
                        state_cycles[clk_freq] = cycle
                        return
                    yield
                self.fail("PCS did not leave breaklink state")

            run_simulation(dut, generator(), clocks={
                "sys":    10,
                "eth_tx": 10,
                "eth_rx": 10,
            })

        self.assertEqual(state_cycles[250e6] - 1, 2 * (state_cycles[125e6] - 1))


# Test PCS SGMII Frames ----------------------------------------------------------------------------

class SGMIIDUT(LiteXModule):
    """PCS (with the MAC's gap) connected to the PCS datapaths of a SGMII PHY."""
    def __init__(self):
        self.pcs    = PCS(
            check_period   = 4000/125e6, # Longer than a frame at 10Mbps, as 6ms is for 1518 bytes.
            breaklink_time = 4/125e6,
            more_ack_time  = 16/125e6,
            sgmii_ack_time = 16/125e6,
        )
        self.gap    = ClockDomainsRenamer("eth_tx")(LiteEthMACGap(8, cycles=self.pcs.tx_gap_cycles))
        self.phy_tx = ClockDomainsRenamer("eth_tx")(PCSTX())
        self.phy_rx = ClockDomainsRenamer("eth_rx")(PCSRX())
        self.comb += [
            self.gap.source.connect(self.pcs.sink),
            self.pcs.tbi_rx.eq(self.phy_tx.encoder.output[0]),
            self.pcs.tbi_rx_ce.eq(1),
            self.phy_rx.decoder.input.eq(self.pcs.tbi_tx),
            self.phy_rx.decoder.ce.eq(1),
            self.pcs.source.ready.eq(1),
            self.phy_rx.source.ready.eq(1),
        ]


class TestPCSSGMIIFrames(unittest.TestCase):
    clocks   = {"sys": 10, "eth_tx": 10, "eth_rx": 10}
    speeds   = [(SGMII_10MBPS_SPEED, 100), (SGMII_100MBPS_SPEED, 10), (SGMII_1000MBPS_SPEED, 1)]
    preamble = [0x55]*7 + [0xd5]
    frames   = [[(17*n + i) & 0xff for i in range(length)] for n, length in enumerate((12, 13, 1, 8))]

    @staticmethod
    def send(sink, frame):
        for n, data in enumerate(frame):
            yield sink.valid.eq(1)
            yield sink.data.eq(data)
            yield sink.last.eq(n == len(frame) - 1)
            yield
            cycles = 0
            while not (yield sink.ready):
                cycles += 1
                assert cycles < 2000, "TX blocked"
                yield
        yield sink.valid.eq(0)

    @staticmethod
    @passive
    def receive(source, frames):
        frame = []
        while True:
            if (yield source.valid):
                assert not (yield source.error)
                frame.append((yield source.data))
                if (yield source.last):
                    frames.append(frame)
                    frame = []
            yield

    @staticmethod
    @passive
    def monitor(tx, cycles, gaps):
        """Cycles of each frame on the wire (/S/ to the last data), and between two frames (/T/ to /S/)."""
        count, last = 0, None
        while True:
            k, d = (yield tx.encoder.k[0]), (yield tx.encoder.d[0])
            count += 1
            if k and d == K(27, 7):
                if last is not None:
                    gaps.append(count)
                count, last = 0, "S"
            if k and d == K(29, 7):
                cycles.append(count)
                count, last = 0, "T"
            yield

    def check(self, speed, repeat):
        dut = SGMIIDUT()
        to_phy, to_mac, cycles, gaps = [], [], [], []
        frames = [self.preamble + frame for frame in self.frames]

        def phy():
            yield dut.phy_tx.sgmii_speed.eq(speed)
            yield dut.phy_rx.sgmii_speed.eq(speed)
            yield dut.phy_tx.config_reg.eq(1 << 15 | 1 << 14 | 1 << 12 | speed << 10 | 1)
            yield dut.phy_tx.config_valid.eq(1)
            for _ in range(200):
                yield
            yield dut.phy_tx.config_valid.eq(0)
            for _ in range(100):
                yield
            for frame in frames:
                yield from self.send(dut.phy_tx.sink, frame)
                for _ in range(12*repeat):
                    yield

        def mac():
            for _ in range(300):
                yield
            self.assertEqual((yield dut.pcs.link_up), 1)
            self.assertEqual((yield dut.pcs.is_sgmii), 1)
            self.assertEqual((yield dut.pcs.rx.sgmii_speed), speed)
            for frame in frames:
                yield from self.send(dut.gap.sink, frame)
            for _ in range(30*repeat + 100):
                yield
            self.assertEqual((yield dut.pcs.link_up), 1)

        run_simulation(dut, {
            "eth_tx": [phy(), mac(), self.monitor(dut.pcs.tx, cycles, gaps)],
            "eth_rx": [self.receive(dut.pcs.source, to_mac), self.receive(dut.phy_rx.source, to_phy)],
        }, clocks=self.clocks)
        self.assertEqual(to_phy, frames)
        self.assertEqual(to_mac, frames)
        # Each byte is repeated 100/10/1 times, and 96 bit times separate the frames.
        self.assertEqual(cycles, [len(frame)*repeat for frame in frames])
        self.assertGreaterEqual(min(gaps), 12*repeat)
        self.assertLessEqual(max(gaps), 12*repeat + 4)

    def test_10mbps(self):
        self.check(*self.speeds[0])

    def test_100mbps(self):
        self.check(*self.speeds[1])

    def test_1000mbps(self):
        self.check(*self.speeds[2])

    def test_gap_is_static_without_sgmii(self):
        self.assertIsNone(PCS(sgmii=False).tx_gap_cycles)


# Test PCS without Auto-Negotiation ----------------------------------------------------------------

class TestPCSNoAutoneg(unittest.TestCase):
    clocks = {
        "sys"    : 10,
        "eth_tx" : 10,
        "eth_rx" : 10,
    }

    def test_two_pcs_link_up_without_config_words_and_stay_up(self):
        dut = PCSLoopbackDUT(with_autoneg=False)

        def generator():
            up_since = None
            for cycle in range(400): # Several checker periods.
                up = (yield dut.pcs_a.link_up) and (yield dut.pcs_b.link_up)
                if up_since is None:
                    if up:
                        up_since = cycle
                else:
                    self.assertTrue(up, f"link_up dropped at cycle {cycle}, up since {up_since}")
                # No Auto-Negotiation: configuration words are never sent.
                self.assertEqual((yield dut.pcs_a.tx.config_valid), 0)
                self.assertEqual((yield dut.pcs_b.tx.config_valid), 0)
                yield
            self.assertIsNotNone(up_since, "PCS pair without autoneg did not link up")

        run_simulation(dut, generator(), clocks=self.clocks)

    def test_link_drops_and_restarts_without_valid_code_groups(self):
        dut = PCSLoopbackDUT(with_autoneg=False)

        def generator():
            for _ in range(100):
                yield
            self.assertEqual((yield dut.pcs_b.link_up), 1)

            # Cut A -> B: B sees no valid code groups, its link must drop and RX restart.
            yield dut.b_rx_ce.eq(0)
            restarts = 0
            for _ in range(100):
                restarts += (yield dut.pcs_b.restart)
                yield
            self.assertEqual((yield dut.pcs_b.link_up), 0)
            self.assertGreater(restarts, 0)
            self.assertEqual((yield dut.pcs_a.link_up), 1) # B -> A still fine.

            # Restore, the link comes back.
            yield dut.b_rx_ce.eq(1)
            for _ in range(100):
                yield
            self.assertEqual((yield dut.pcs_b.link_up), 1)

        run_simulation(dut, generator(), clocks=self.clocks)

    def test_sgmii_defaults_to_true_and_can_be_overridden(self):
        for sgmii, expected in [(None, 1), (True, 1), (False, 0)]:
            dut = PCS(with_autoneg=False, sgmii=sgmii)

            def generator():
                yield
                self.assertEqual((yield dut.is_sgmii), expected)

            run_simulation(dut, generator(), clocks=self.clocks)

    def test_restart_is_a_pulse_and_receiver_recovers(self):
        for sys_period in (6, 14, 22):
            with self.subTest(sys_period=sys_period):
                dut = PCSLoopbackDUT(with_autoneg=False, with_rx_restart=True,
                    with_csr=True, sys_clk_freq=16)

                def generator():
                    for _ in range(100):
                        yield
                    self.assertEqual((yield dut.pcs_b.status.fields.link_up), 1)

                    yield dut.b_rx_ce.eq(0)
                    restarts = []
                    for cycle in range(150):
                        if (yield dut.pcs_b.restart):
                            restarts.append(cycle)
                        yield
                    self.assertEqual((yield dut.pcs_b.link_up), 0)
                    self.assertEqual((yield dut.pcs_b.status.fields.link_up), 0)
                    self.assertGreaterEqual(len(restarts), 2)
                    self.assertTrue(all(b - a > 1 for a, b in zip(restarts, restarts[1:])),
                        "Restart must deassert between failed checks, even while the link is down")

                    yield dut.b_rx_ce.eq(1)
                    for _ in range(150):
                        yield
                    self.assertEqual((yield dut.pcs_b.link_up), 1)
                    self.assertEqual((yield dut.pcs_b.status.fields.link_up), 1)
                    for _ in range(100):
                        self.assertEqual((yield dut.pcs_b.restart), 0)
                        self.assertEqual((yield dut.pcs_b.link_up), 1)
                        yield

                run_simulation(dut, {"eth_tx": generator()}, clocks={
                    "sys"    : sys_period,
                    "eth_tx" : 10,
                    "eth_rx" : (10, 3), # Same line rate, independent receive clock phase.
                })

    def test_with_csr_has_csr_fsm_but_no_autoneg_fsm(self):
        dut = PCS(with_csr=True, with_autoneg=False, sys_clk_freq=100e6)

        self.assertFalse(hasattr(dut, "fsm"))
        self.assertIn("DOWN", dut.csr_fsm.actions)
        self.assertIn("UP", dut.csr_fsm.actions)


# Test PCS Link Partner Reboot ---------------------------------------------------------------------

class PCSBypassDUT(LiteXModule):
    """PCS (A) and a partner that A receives from: without Auto-Negotiation, with it, noise or nothing."""
    FIXED, AUTONEG, NOISE, SILENCE = range(4)
    def __init__(self, bypass=True, check_cycles=1024, partner_bypass=True):
        timings = dict(check_period=check_cycles/125e6, breaklink_time=16/125e6, more_ack_time=128/125e6,
            sgmii_ack_time=128/125e6)
        bypass_time = 4*check_cycles/125e6
        self.pcs_a   = PCS(lsb_first=True, autoneg_bypass_time=bypass_time if bypass else None, **timings)
        self.fixed   = PCS(lsb_first=True, with_autoneg=False, sgmii=False, **timings)
        self.autoneg = PCS(lsb_first=True, autoneg_bypass_time=bypass_time if partner_bypass else None, **timings)
        self.partner = Signal(2)
        self.noise   = Signal(10)
        self.comb += [
            Case(self.partner, {
                self.FIXED   : self.pcs_a.tbi_rx.eq(self.fixed.tbi_tx),
                self.AUTONEG : self.pcs_a.tbi_rx.eq(self.autoneg.tbi_tx),
                self.NOISE   : self.pcs_a.tbi_rx.eq(self.noise),
                self.SILENCE : self.pcs_a.tbi_rx.eq(0),
            }),
            self.fixed.tbi_rx.eq(self.pcs_a.tbi_tx),
            self.autoneg.tbi_rx.eq(self.pcs_a.tbi_tx),
            self.pcs_a.tbi_rx_ce.eq(1),
            self.fixed.tbi_rx_ce.eq(1),
            self.autoneg.tbi_rx_ce.eq(1),
        ]


class TestPCSAutonegBypass(unittest.TestCase):
    clocks = {"sys": 10, "eth_tx": 10, "eth_rx": 10}

    def run_dut(self, dut, generator):
        prng = random.Random(1)
        @passive
        def noise():
            while True:
                yield dut.noise.eq(prng.getrandbits(10))
                yield
        run_simulation(dut, [generator(), noise()], clocks=self.clocks)

    def wait(self, dut, up, cycles):
        for cycle in range(cycles):
            if (yield dut.pcs_a.link_up) == up:
                return cycle
            yield
        self.fail(f"link_up did not become {up}")

    def stay(self, dut, up, cycles):
        for _ in range(cycles):
            self.assertEqual((yield dut.pcs_a.link_up), up)
            yield

    def send(self, pcs, frame, gap=12):
        for i, data in enumerate(frame):
            yield pcs.sink.valid.eq(1)
            yield pcs.sink.data.eq(data)
            yield pcs.sink.last.eq(i == len(frame) - 1)
            yield
            while not (yield pcs.sink.ready):
                yield
        yield pcs.sink.valid.eq(0)
        for _ in range(gap):
            yield

    def test_fixed_partner(self):
        """Link after the bypass time, and frames both ways at line rate."""
        dut      = PCSBypassDUT(check_cycles=8192) # As in hardware, longer than a few frames.
        frame    = [0x55]*7 + [0xd5] + [n & 0xff for n in range(1514)]
        received = {"a": [], "fixed": []}
        @passive
        def receiver(name, pcs):
            current = []
            yield pcs.source.ready.eq(1)
            while True:
                if (yield pcs.source.valid):
                    self.assertEqual((yield pcs.source.error), 0)
                    current.append((yield pcs.source.data))
                    if (yield pcs.source.last):
                        received[name].append(current)
                        current = []
                yield
        def generator():
            self.assertGreater((yield from self.wait(dut, 1, 60000)), 4*8192)
            self.assertEqual((yield dut.pcs_a.autoneg_bypass), 1)
            self.assertEqual((yield dut.pcs_a.is_sgmii), 0)
            for _ in range(64):
                yield
            for _ in range(12): # Longer than two check periods.
                yield from self.send(dut.pcs_a, frame)
                self.assertEqual((yield dut.pcs_a.link_up), 1)
            for _ in range(12):
                yield from self.send(dut.fixed, frame)
                self.assertEqual((yield dut.pcs_a.link_up), 1)
            for _ in range(64):
                yield
        run_simulation(dut, [generator(), receiver("a", dut.pcs_a), receiver("fixed", dut.fixed)],
            clocks=self.clocks)
        self.assertEqual(received, {"a": [frame]*12, "fixed": [frame]*12})

    def test_fixed_partner_without_bypass(self):
        dut = PCSBypassDUT(bypass=False)
        self.run_dut(dut, lambda: self.stay(dut, 0, 12000))

    def test_link_loss(self):
        """The link goes down with noise or nothing on the line, stays down, and comes back."""
        dut = PCSBypassDUT()
        def generator():
            for partner in [dut.NOISE, dut.SILENCE]:
                yield dut.partner.eq(partner)
                yield
                yield from self.wait(dut, 0, 4000)
                yield from self.stay(dut, 0, 12000)
                yield dut.partner.eq(dut.FIXED)
                yield from self.wait(dut, 1, 12000)
                self.assertEqual((yield dut.pcs_a.autoneg_bypass), 1)
        self.run_dut(dut, generator)

    def test_partner_with_autoneg(self):
        """Two PCS with the bypass negotiate."""
        dut = PCSBypassDUT()
        def generator():
            yield dut.partner.eq(dut.AUTONEG)
            yield
            yield from self.wait(dut, 1, 4000)
            for _ in range(12000):
                self.assertEqual((yield dut.pcs_a.link_up),            1)
                self.assertEqual((yield dut.pcs_a.autoneg_bypass),   0)
                self.assertEqual((yield dut.autoneg.autoneg_bypass), 0)
                yield
        self.run_dut(dut, generator)

    def test_partner_starts_autoneg(self):
        """The Auto-Negotiation restarts when the partner sends configuration words."""
        dut = PCSBypassDUT(partner_bypass=False)
        def generator():
            yield from self.wait(dut, 1, 8000)
            self.assertEqual((yield dut.pcs_a.autoneg_bypass), 1)
            yield dut.partner.eq(dut.AUTONEG)
            yield
            yield from self.wait(dut, 0, 4000)
            yield from self.wait(dut, 1, 4000)
            self.assertEqual((yield dut.pcs_a.autoneg_bypass), 0)
            yield from self.stay(dut, 1, 8000)
            self.assertEqual((yield dut.pcs_a.autoneg_bypass), 0)
        self.run_dut(dut, generator)


class PCSRebootDUT(LiteXModule):
    """Two 1000BASE-X PCS with independent clock domains; A can be rebooted on its own."""
    def __init__(self):
        def make_pcs():
            # Keep the timers ordered as in hardware: more_ack_time must leave the link partner
            # time to see a consistent acknowledge (8+1 configuration words).
            return PCS(lsb_first=True, check_period=1024/125e6, breaklink_time=16/125e6,
                more_ack_time=128/125e6, sgmii_ack_time=128/125e6)
        self.cd_a_tx = ClockDomain()
        self.cd_a_rx = ClockDomain()
        self.cd_b_tx = ClockDomain()
        self.cd_b_rx = ClockDomain()
        self.pcs_a = ClockDomainsRenamer({"eth_tx": "a_tx", "eth_rx": "a_rx"})(make_pcs())
        self.pcs_b = ClockDomainsRenamer({"eth_tx": "b_tx", "eth_rx": "b_rx"})(make_pcs())
        self.a_reboot = Signal()

        # Model the PMA: a PCS restart resets the receiver for a few cycles.
        b_rx_reset = Signal(4)
        self.sync.b_tx += If(self.pcs_b.restart, b_rx_reset.eq(10)).Elif(b_rx_reset != 0, b_rx_reset.eq(b_rx_reset - 1))
        self.comb += [
            self.cd_a_tx.rst.eq(self.a_reboot),
            self.cd_a_rx.rst.eq(self.a_reboot),
            self.cd_b_rx.rst.eq(b_rx_reset != 0),
            # Nothing on the line from A while it reboots.
            self.pcs_b.tbi_rx.eq(Mux(self.a_reboot, 0, self.pcs_a.tbi_tx)),
            self.pcs_b.tbi_rx_ce.eq(~self.a_reboot & (b_rx_reset == 0)),
            self.pcs_a.tbi_rx.eq(self.pcs_b.tbi_tx),
            self.pcs_a.tbi_rx_ce.eq(1),
        ]


class TestPCSPartnerReboot(unittest.TestCase):
    def test_link_and_traffic_recover_after_partner_reboot(self):
        # Regression: B could accept A's empty breaklink configuration as an ability and wait for
        # an acknowledge while A, seeing B's acknowledge bit set, never matched B's ability.
        dut      = PCSRebootDUT()
        frame    = [0x55]*7 + [0xd5] + list(range(32))
        received = {"a": [], "b": []}

        def wait_link():
            for _ in range(1000):
                if (yield dut.pcs_a.link_up) and (yield dut.pcs_b.link_up):
                    return
                yield
            self.fail("1000BASE-X PCS pair did not (re)establish the link")

        def send(pcs):
            for i, data in enumerate(frame):
                yield pcs.sink.valid.eq(1)
                yield pcs.sink.data.eq(data)
                yield pcs.sink.last.eq(i == len(frame) - 1)
                yield
                while not (yield pcs.sink.ready):
                    yield
            yield pcs.sink.valid.eq(0)

        def receiver(pcs, name):
            yield "passive"
            yield pcs.source.ready.eq(1)
            current = []
            while True:
                if (yield pcs.source.valid):
                    self.assertEqual((yield pcs.source.error), 0)
                    current.append((yield pcs.source.data))
                    if (yield pcs.source.last):
                        received[name].append(current)
                        current = []
                yield

        def generator():
            for trial in range(2):
                if trial:
                    # Reboot A for much longer than the checker period.
                    yield dut.a_reboot.eq(1)
                    for _ in range(2000):
                        yield
                    yield dut.a_reboot.eq(0)
                yield from wait_link()
                for _ in range(64):
                    yield
                yield from send(dut.pcs_a)
                yield from send(dut.pcs_b)
                for _ in range(200):
                    yield
                self.assertEqual(received["a"], [frame]*(trial + 1))
                self.assertEqual(received["b"], [frame]*(trial + 1))

        run_simulation(dut, {
                "a_tx": [generator()],
                "a_rx": [receiver(dut.pcs_a, "a")],
                "b_rx": [receiver(dut.pcs_b, "b")],
            }, clocks={"a_tx": 8, "a_rx": 8, "b_tx": 8, "b_rx": 8})


# Test PCS TX --------------------------------------------------------------------------------------

class TestPCSTX(unittest.TestCase):
    def test_config_words_alternate_and_latch_config_register_bytes(self):
        dut = PCSTX()
        symbols = []

        def generator():
            yield dut.config_valid.eq(1)
            yield dut.config_reg.eq(0x1234)
            for _ in range(8):
                yield
                symbols.append(((yield dut.encoder.k[0]), (yield dut.encoder.d[0])))

        run_simulation(dut, generator())
        self.assertEqual(symbols[1:5], [
            (1, K(28, 5)),
            (0, D(21, 5)),
            (0, 0x34),
            (0, 0x12),
        ])
        self.assertEqual(symbols[5:8], [
            (1, K(28, 5)),
            (0, D(2, 2)),
            (0, 0x34),
        ])

    def check_data_ready_period(self, speed, expected_period):
        dut = PCSTX()
        ready_cycles = []

        def generator():
            yield dut.sgmii_speed.eq(speed)
            yield dut.sink.valid.eq(1)
            yield dut.sink.data.eq(0x5a)
            for cycle in range(expected_period * 3 + 8):
                if (yield dut.sink.ready):
                    ready_cycles.append(cycle)
                yield

        run_simulation(dut, generator())
        self.assertGreaterEqual(len(ready_cycles), 3)
        self.assertEqual(ready_cycles[1] - ready_cycles[0], expected_period)
        self.assertEqual(ready_cycles[2] - ready_cycles[1], expected_period)

    def test_data_ready_is_throttled_for_sgmii_speeds(self):
        self.check_data_ready_period(SGMII_1000MBPS_SPEED, 1)
        self.check_data_ready_period(SGMII_100MBPS_SPEED, 10)
        self.check_data_ready_period(SGMII_10MBPS_SPEED, 100)


# Test PCS RX --------------------------------------------------------------------------------------

class TestPCSRX(unittest.TestCase):
    def test_config_ordered_sets_decode_config_register(self):
        for lsb_first in [False, True]:
            dut = PCSRXEncodedDUT(lsb_first=lsb_first)
            symbols = [(1, K(28, 5)), (0, D(21, 5)), (0, 0x34), (0, 0x12)] * 4
            config_seen = []
            ci_seen = []

            def generator():
                for cycle, (k, data) in enumerate(symbols):
                    yield dut.enc.k[0].eq(k)
                    yield dut.enc.d[0].eq(data)
                    yield dut.rx.decoder.ce.eq(cycle > 1)
                    yield
                    if (yield dut.rx.seen_valid_ci):
                        ci_seen.append(cycle)
                    if (yield dut.rx.seen_config_reg):
                        config_seen.append(cycle)
                self.assertGreaterEqual(len(ci_seen), 3)
                self.assertGreaterEqual(len(config_seen), 3)
                self.assertEqual((yield dut.rx.config_reg), 0x1234)

            run_simulation(dut, generator())

    def test_idle_ordered_sets_are_seen_as_valid_ci(self):
        dut = PCSRXEncodedDUT()
        symbols = [(1, K(28, 5)), (0, D(5, 6)), (1, K(28, 5)), (0, D(16, 2))] * 2
        ci_seen = []

        def generator():
            for cycle, (k, data) in enumerate(symbols):
                yield dut.enc.k[0].eq(k)
                yield dut.enc.d[0].eq(data)
                yield dut.rx.decoder.ce.eq(cycle > 1)
                yield
                if (yield dut.rx.seen_valid_ci):
                    ci_seen.append(cycle)
            self.assertGreaterEqual(len(ci_seen), 2)
            self.assertEqual((yield dut.rx.seen_config_reg), 0)

        run_simulation(dut, generator())

    def test_data_packet_decodes_preamble_payload_and_last(self):
        for lsb_first in [False, True]:
            dut = PCSRXEncodedDUT(lsb_first=lsb_first)
            symbols = [
                (1, K(27, 7)),
                (0, 0x11),
                (0, 0x22),
                (0, 0x33),
                (1, K(29, 7)),
                (1, K(23, 7)),
                (1, K(28, 5)),
                (0, D(5, 6)),
            ]
            received = []

            def generator():
                yield dut.rx.source.ready.eq(1)
                yield dut.rx.sgmii_speed.eq(SGMII_1000MBPS_SPEED)
                for cycle, (k, data) in enumerate(symbols + [(1, K(28, 5)), (0, D(5, 6))]):
                    yield dut.enc.k[0].eq(k)
                    yield dut.enc.d[0].eq(data)
                    yield dut.rx.decoder.ce.eq(cycle > 1)
                    yield
                    if (yield dut.rx.source.valid):
                        received.append((
                            (yield dut.rx.source.data),
                            (yield dut.rx.source.last),
                            (yield dut.rx.source.error),
                        ))
                self.assertEqual(received, [
                    (0x55, 0, 0),
                    (0x11, 0, 0),
                    (0x22, 0, 0),
                    (0x33, 1, 0),
                ])

            run_simulation(dut, generator())

    def test_unexpected_k_symbol_in_data_reports_error(self):
        dut = PCSRXEncodedDUT()
        received_errors = []

        def generator():
            yield dut.rx.source.ready.eq(1)
            yield dut.rx.sgmii_speed.eq(SGMII_1000MBPS_SPEED)
            symbols = [
                (1, K(27, 7)),
                (0, 0x11),
                (1, K(28, 5)),
                (1, K(28, 5)),
                (1, K(28, 5)),
                (1, K(28, 5)),
            ]
            for cycle, (k, data) in enumerate(symbols):
                yield dut.enc.k[0].eq(k)
                yield dut.enc.d[0].eq(data)
                yield dut.rx.decoder.ce.eq(cycle > 1)
                yield
                if (yield dut.rx.source.valid) and (yield dut.rx.source.error):
                    received_errors.append((
                        (yield dut.rx.source.last),
                        (yield dut.rx.source.error),
                    ))
            self.assertEqual(received_errors, [(1, 1)])

        run_simulation(dut, generator())


if __name__ == "__main__":
    unittest.main()
