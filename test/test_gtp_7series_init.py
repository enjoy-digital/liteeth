#
# This file is part of LiteEth.
#
# SPDX-License-Identifier: BSD-2-Clause

import unittest

from migen import *

from liteeth.phy.serial.gtp_7series import GTPRxInit

# DRP 0x011 with bit 11 (RX_DATA_WIDTH) set, as configured; the RX PMA reset workaround clears it
# during the reset and must restore it.
DRP_ORIGINAL = 0xf923
DRP_MASKED   = DRP_ORIGINAL & 0xf7ff


class DUT(Module):
    def __init__(self):
        self.submodules.init = ResetInserter()(GTPRxInit(sys_clk_freq=100e6))


@passive
def drp_model(dut, reg, writes):
    init = dut.init
    while True:
        if (yield init.drpen):
            we = (yield init.drpwe)
            di = (yield init.drpdi)
            yield
            if we:
                reg[0] = di
                writes.append(di)
            else:
                yield init.drpdo.eq(reg[0])
            yield init.drprdy.eq(1)
            yield
            yield init.drprdy.eq(0)
        else:
            yield


def pma_reset_done_fall(dut):
    yield dut.init.rx_pma_reset_done.eq(0)
    for _ in range(16):
        yield


def run(reset_mid_sequence):
    dut    = DUT()
    reg    = [DRP_ORIGINAL]
    writes = []
    result = {}

    def ctrl():
        init = dut.init
        yield init.rx_pma_reset_done.eq(1)
        yield init.enable.eq(1)
        # Wait for the masked write.
        for _ in range(256):
            yield
            if reg[0] == DRP_MASKED:
                break
        if reset_mid_sequence:
            # Reset (e.g. SoC reset) while the masked value is in the GTP: the sequence restarts
            # and reads the masked value back.
            for _ in range(16):
                yield
            yield init.reset.eq(1)
            yield
            yield init.reset.eq(0)
            for _ in range(64):
                yield
        yield from pma_reset_done_fall(dut)
        result["value"] = reg[0]
        result["done"]  = (yield init.done)

    run_simulation(dut, [drp_model(dut, reg, writes), ctrl()])
    return result, writes


class TestGTPRxInit(unittest.TestCase):
    def test_drp_restored(self):
        result, writes = run(reset_mid_sequence=False)
        self.assertEqual(writes, [DRP_MASKED, DRP_ORIGINAL])
        self.assertEqual(result["value"], DRP_ORIGINAL)
        self.assertEqual(result["done"], 1)

    def test_drp_restored_after_reset_mid_sequence(self):
        result, writes = run(reset_mid_sequence=True)
        self.assertEqual(writes[-1], DRP_ORIGINAL)
        self.assertEqual(result["value"], DRP_ORIGINAL)
        self.assertEqual(result["done"], 1)


if __name__ == "__main__":
    unittest.main()
