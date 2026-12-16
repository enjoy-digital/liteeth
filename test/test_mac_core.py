#
# This file is part of LiteEth.
#
# Copyright (c) 2015-2019 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

import unittest

from migen import *

from litex.soc.interconnect import wishbone
from test.stream_helpers import *

from liteeth.common import *
from liteeth.mac.core import LiteEthMACCore
from liteeth.mac import LiteEthMAC

from test.model import phy, mac

from litex.gen.sim import *

# DUT ----------------------------------------------------------------------------------------------

class HalfRatePHY:
    """PHY model wrapper with a sink ready every second eth_tx cycle (as RGMII at 10/100Mbps)."""
    dw = 8
    def __init__(self, dut, phy_model):
        gate = Signal()
        dut.sync.eth_tx += gate.eq(~gate)
        self.sink   = stream.Endpoint(eth_phy_description(8))
        self.source = phy_model.source
        dut.comb += [
            self.sink.connect(phy_model.sink, omit={"valid", "ready"}),
            phy_model.sink.valid.eq(self.sink.valid & gate),
            self.sink.ready.eq(phy_model.sink.ready & gate),
        ]

class DUT(LiteXModule):
    def __init__(self, with_store_and_forward=False, rx_clk_freq=None, with_pipelining="auto",
        half_rate_phy=False):
        self.phy_model = phy.PHY(8, debug=False)
        if rx_clk_freq is not None:
            self.phy_model.rx_clk_freq = rx_clk_freq
        self.mac_model = mac.MAC(self.phy_model, debug=False, loopback=True)
        mac_phy = HalfRatePHY(self, self.phy_model) if half_rate_phy else self.phy_model
        self.core      = LiteEthMACCore(phy=mac_phy, dw=8, with_preamble_crc=True,
            with_store_and_forward=with_store_and_forward, with_pipelining=with_pipelining)

        self.streamer = PacketStreamer(eth_phy_description(8), be=1)
        self.streamer_randomizer = Randomizer(eth_phy_description(8), level=50)

        self.logger_randomizer = Randomizer(eth_phy_description(8), level=50)
        self.logger = PacketLogger(eth_phy_description(8))

        self.comb += [
            Record.connect(self.streamer.source, self.streamer_randomizer.sink),
            Record.connect(self.streamer_randomizer.source, self.core.sink),
            Record.connect(self.core.source, self.logger_randomizer.sink),
            Record.connect(self.logger_randomizer.source, self.logger.sink)
        ]

        self.pipeline = stream.Pipeline(
            self.streamer,
            self.streamer_randomizer,
            self.core,
            self.logger_randomizer,
            self.logger,
        )

# Generator ----------------------------------------------------------------------------------------

def main_generator(dut, results=None):
    for i in range(2):
        packet = mac.MACPacket([(i + j) & 0xff for j in range(64 + 29*i)])
        packet.target_mac    = 0x010203040506
        packet.sender_mac    = 0x090A0B0C0C0D
        packet.ethernet_type = 0x0800
        packet.encode_header()
        dut.streamer.send(packet)
        yield from dut.logger.receive()

        # check results
        s, l, e = check(packet, dut.logger.packet)
        print("shift " + str(s) + " / length " + str(l) + " / errors " + str(e))
        if results is not None:
            results.append((s, l, e))

# Test MAC Core ------------------------------------------------------------------------------------

class TestMACCore(unittest.TestCase):
    def loopback_test(self, with_store_and_forward, rx_clk_freq=None, **kwargs):
        dut = DUT(with_store_and_forward=with_store_and_forward, rx_clk_freq=rx_clk_freq, **kwargs)
        results = []
        generators = {
            "sys" :   [
                main_generator(dut, results),
                dut.streamer.generator(),
                dut.streamer_randomizer.generator(),
                dut.logger_randomizer.generator(),
                dut.logger.generator()
            ],
            "eth_tx": [
                dut.phy_model.phy_sink.generator(),
                dut.phy_model.generator()
            ],
            "eth_rx":  [
                dut.phy_model.phy_source.generator()
            ]
        }
        clocks = {
            "sys"    : 10,
            "eth_rx" : 10,
            "eth_tx" : 10,
        }
        run_simulation(dut, generators, clocks, vcd_name="sim.vcd")
        return dut, results

    def check_results(self, results):
        self.assertEqual(len(results), 2)
        for s, l, e in results:
            self.assertEqual((s, e), (0, 0))

    def test(self):
        self.loopback_test(with_store_and_forward=False)

    def test_store_and_forward(self):
        self.loopback_test(with_store_and_forward=True)

    def test_store_and_forward_pipelined(self):
        # A PHY clock above eth_pipelining_clk_freq adds the register stage ahead of the transmit
        # packet FIFO.
        self.loopback_test(with_store_and_forward=True, rx_clk_freq=390.625e6)

    def test_pipelined_stage_positions(self):
        names = lambda pipeline: [type(m).__name__ for m in pipeline]
        core  = DUT(with_pipelining=True).core
        tx    = names(core.tx_datapath.pipeline)
        rx    = names(core.rx_datapath.pipeline)
        # TX: behind the CDC and in front of the gap inserter (the gap stays next to the PHY).
        self.assertEqual(tx[tx.index("LiteEthMACCDC") + 1], "Buffer")
        self.assertEqual(tx[-3:-1], ["Buffer", "LiteEthMACGap"])
        # RX: behind the CRC checker (existing) and behind the padding checker.
        self.assertEqual(rx[rx.index("LiteEthMACCRC32Checker") + 1], "Buffer")
        self.assertEqual(rx[rx.index("LiteEthMACPaddingChecker") + 1], "Buffer")
        # Not pipelined: no registered stage.
        core = DUT(with_pipelining=False).core
        self.assertNotIn("Buffer", names(core.tx_datapath.pipeline) + names(core.rx_datapath.pipeline))

    def test_pipelined(self):
        # Registered stages behind the TX CDC, in front of the PHY and behind the RX padding checker.
        for with_store_and_forward in [False, True]:
            for half_rate_phy in [False, True]:
                with self.subTest(with_store_and_forward=with_store_and_forward, half_rate_phy=half_rate_phy):
                    dut, results = self.loopback_test(with_store_and_forward=with_store_and_forward,
                        with_pipelining=True, half_rate_phy=half_rate_phy)
                    self.check_results(results)
                    self.assertTrue(dut.core.with_pipelining)

    def test_half_rate_phy(self):
        dut, results = self.loopback_test(with_store_and_forward=False, half_rate_phy=True)
        self.check_results(results)

    def test_pipelining_selection(self):
        # "auto" follows the PHY clock, or the PHY's with_mac_pipelining when it has one.
        self.assertFalse(DUT().core.with_pipelining)
        self.assertTrue(DUT(rx_clk_freq=390.625e6).core.with_pipelining)
        self.assertFalse(DUT(rx_clk_freq=390.625e6, with_pipelining=False).core.with_pipelining)
        dut = LiteXModule()
        phy_model = phy.PHY(8, debug=False)
        phy_model.with_mac_pipelining = True
        dut.mac = LiteEthMAC(phy=phy_model, dw=8, interface="crossbar")
        self.assertTrue(dut.mac.core.with_pipelining)
        self.assertTrue(dut.mac.crossbar.with_pipelining)

    def test_pipelined_keeps_inter_frame_gap(self):
        # The gap is inserted behind the registered stage in front of the PHY: back-to-back frames
        # still reach the PHY at least eth_interpacket_gap cycles apart.
        dut = DUT(with_pipelining=True)
        valid = []

        def generator():
            for n in range(3):
                packet = mac.MACPacket([n]*64)
                packet.target_mac    = 0x010203040506
                packet.sender_mac    = 0x090A0B0C0C0D
                packet.ethernet_type = 0x0800
                packet.encode_header()
                dut.streamer.send(packet)
            for _ in range(2000):
                yield

        @passive
        def monitor():
            while True:
                valid.append((yield dut.phy_model.sink.valid) & (yield dut.phy_model.sink.ready))
                yield

        generators = {
            "sys"    : [generator(), dut.streamer.generator(), dut.logger.generator()],
            "eth_tx" : [dut.phy_model.phy_sink.generator(), dut.phy_model.generator(), monitor()],
            "eth_rx" : [dut.phy_model.phy_source.generator()],
        }
        dut.streamer_randomizer.level = 0
        dut.logger_randomizer.level   = 0
        run_simulation(dut, generators, {"sys": 10, "eth_rx": 10, "eth_tx": 10})
        trace = "".join(str(v) for v in valid).strip("0")
        gaps  = [len(low) for low in trace.split("1") if low]
        self.assertEqual(len(gaps), 2)
        self.assertGreaterEqual(min(gaps), eth_interpacket_gap)
