#
# This file is part of LiteEth.
#
# Copyright (c) 2026 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

import hashlib
import unittest
from types import SimpleNamespace

from migen import *
from migen.sim import passive

from liteeth.phy.gw5_1000basex import GW5_1000BASEX, GW5SerDes


class SerDesLoopback:
    def __init__(self, lane):
        self.lane = lane

    def lower(self, instance):
        lane = self.lane
        assert instance.of == "GTR12_QUAD"
        model = Module()
        model.comb += [
            instance.get_io(f"FABRIC_LN{lane}_RXDATA_O").eq(instance.get_io(f"FABRIC_LN{lane}_TXDATA_I")),
            instance.get_io(f"FABRIC_LN{lane}_RX_VLD_OUT").eq(1),
            instance.get_io(f"LANE{lane}_RX_IF_FIFO_EMPTY").eq(0),
            instance.get_io(f"FABRIC_LANE{lane}_CMU_OK_O").eq(1),
            instance.get_io(f"FABRIC_LN{lane}_PMA_RX_LOCK_O").eq(1),
            instance.get_io(f"LANE{lane}_ALIGN_LINK").eq(1),
        ]
        return model


class TestGW51000BASEX(unittest.TestCase):
    def test_registered_datapath_autonegotiates_and_transfers_packets_after_reset(self):
        for lane in (0, 1):
            with self.subTest(lane=lane):
                self._test_loopback(lane)

    def test_serdes_configuration_matches_vendor_register_writes(self):
        # SHA256 of Gowin 1.9.12's ordered register writes, excluding comments.
        expected = {
            0 : "850bf0dc8b02d146e5aadfb9184622e8aa9f973b8ae9efcb2b7684e9b235d184",
            1 : "3645f8fcfbe2ff2db12e1768aea871ef5d97b00b35b276ec1487cac48382ce05",
        }
        for lane, checksum in expected.items():
            with self.subTest(lane=lane):
                platform = SimpleNamespace(devicename="GW5AST-138B",
                    toolchain=SimpleNamespace(additional_tcl_commands=[]))
                GW5_1000BASEX(platform, lane=lane, with_csr=False)
                commands = "\n".join(platform.toolchain.additional_tcl_commands)
                writes = "\n".join(line.split("#")[0].strip()
                    for line in commands.splitlines() if line.startswith("upar_write_driver")) + "\n"
                self.assertEqual(hashlib.sha256(writes.encode()).hexdigest(), checksum)

    def test_serdes_configuration_without_word_aligner(self):
        # SHA256 of Gowin 1.9.12's ordered register writes with word_align_enable = false.
        expected = {
            0 : "58c07540815b9586e05935e333f7e1649727c7a71709198cd7191032a952a47a",
            1 : "f8059d239783a572c00f1f6ff699ca0acb2e53d7913c4af0ae13e43d7581f757",
        }
        for lane, checksum in expected.items():
            with self.subTest(lane=lane):
                writes = {}
                for word_align in (True, False):
                    platform = SimpleNamespace(devicename="GW5AST-138B",
                        toolchain=SimpleNamespace(additional_tcl_commands=[]))
                    GW5SerDes(platform, lane=lane, word_align=word_align)
                    commands = "\n".join(platform.toolchain.additional_tcl_commands)
                    writes[word_align] = [line.split("#")[0].strip()
                        for line in commands.splitlines() if line.startswith("upar_write_driver")]
                changed = [(a, b) for a, b in zip(writes[True], writes[False]) if a != b]
                self.assertEqual(len(writes[True]), len(writes[False]))
                self.assertEqual(len(changed), 1)
                self.assertIn("0x000001FF", changed[0][1])
                text = "\n".join(writes[False]) + "\n"
                self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), checksum)

    def _test_loopback(self, lane):
        platform = SimpleNamespace(devicename="GW5AST-138B",
            toolchain=SimpleNamespace(additional_tcl_commands=[]))
        dut = GW5_1000BASEX(platform, with_csr=False, lane=lane, pcs_kwargs={
            "check_period": 64/125e6,
            "breaklink_time": 16/125e6,
            "more_ack_time": 16/125e6,
        })
        dut.cd_sys = ClockDomain("sys")
        packets = []

        @passive
        def receiver():
            packet = []
            yield dut.source.ready.eq(1)
            while True:
                if (yield dut.source.valid):
                    self.assertEqual((yield dut.source.error), 0)
                    packet.append((yield dut.source.data))
                    if (yield dut.source.last):
                        packets.append(packet)
                        packet = []
                yield

        def sender():
            for trial in range(2):
                yield dut.reset.eq(1)
                for _ in range(8):
                    yield
                yield dut.reset.eq(0)
                for _ in range(1024):
                    if (yield dut.link_up):
                        break
                    yield
                else:
                    self.fail("PCS did not establish a link")

                packet = [0x55]*7 + [0xd5] + [(i + trial) % 256 for i in range(64)]
                for i, byte in enumerate(packet):
                    yield dut.sink.valid.eq(1)
                    yield dut.sink.data.eq(byte)
                    yield dut.sink.last.eq(i == len(packet) - 1)
                    yield
                    while not (yield dut.sink.ready):
                        yield
                yield dut.sink.valid.eq(0)
                for _ in range(32):
                    yield
                self.assertEqual(packets[trial], packet)

        run_simulation(dut, {"eth_tx": sender(), "eth_rx": receiver()},
            clocks={"sys": 20, "eth_tx": 8, "eth_rx": 8},
            special_overrides={Instance: SerDesLoopback(lane)})


if __name__ == "__main__":
    unittest.main()


class TestGW51000BASEXLinkDownReset(unittest.TestCase):
    def platform(self):
        return SimpleNamespace(devicename="GW5AST-138B",
            toolchain=SimpleNamespace(additional_tcl_commands=[]))

    def test_off_by_default(self):
        dut = GW5_1000BASEX(self.platform())
        self.assertIsNone(dut.link_down_reset)
        self.assertFalse(hasattr(dut, "_link_resets"))

    def test_enabled_adds_the_watchdog_and_its_counter(self):
        dut = GW5_1000BASEX(self.platform(), sys_clk_freq=50e6, link_down_reset_time=2.0)
        self.assertIsNotNone(dut.link_down_reset)
        self.assertTrue(hasattr(dut, "_link_resets"))

    def test_enabled_without_csr_drives_the_phy_reset(self):
        dut = GW5_1000BASEX(self.platform(), with_csr=False, sys_clk_freq=1e3,
            link_down_reset_time=10e-3)
        # Simulate without the SerDes primitive (its outputs stay low: link down).
        serdes = dut.serdes
        serdes._fragment.specials = {s for s in serdes._fragment.specials
            if getattr(s, "of", None) != "GTR12_QUAD"}
        resets = []

        def bench():
            for _ in range(40):
                resets.append((yield dut.reset))
                yield

        top = Module()
        top.submodules.dut = dut
        top.clock_domains.cd_sys = ClockDomain("sys")
        run_simulation(top, bench())
        # Link down from reset: a PHY reset pulse once the timeout expired.
        self.assertEqual(resets[:5], [0]*5)
        self.assertIn(1, resets)
