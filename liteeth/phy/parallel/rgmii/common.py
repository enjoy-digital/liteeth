#
# This file is part of LiteEth.
#
# Copyright (c) 2019-2026 Florent Kermarrec <florent@enjoy-digital.fr>
# Copyright (c) 2020 Shawn Hoffman <godisgovernment@gmail.com>
# SPDX-License-Identifier: BSD-2-Clause

# RGMII link state and 10/100/1000Mbps datapaths, shared by the RGMII PHYs of several FPGAs.

from migen import *
from migen.genlib.cdc import MultiReg

from litex.gen import *

from liteeth.common import *
from liteeth.phy.common import *

# LiteEth PHY RGMII Link State ---------------------------------------------------------------------

class LiteEthRGMIILinkState:
    def __init__(self):
        self.link_up   = Signal(reset_less=True)
        self.link_10M  = Signal(reset_less=True)
        self.link_100M = Signal(reset_less=True)
        self.link_1G   = Signal(reset=1)

    def synchronize(self, to, cd):
        return [
            MultiReg(self.link_up,   to.link_up,   cd),
            MultiReg(self.link_10M,  to.link_10M,  cd),
            MultiReg(self.link_100M, to.link_100M, cd),
            MultiReg(self.link_1G,   to.link_1G,   cd),
        ]

# LiteEth PHY RGMII TX Clock -----------------------------------------------------------------------

class LiteEthRGMIITXClock(LiteXModule):
    def __init__(self, link_state=None, external_tx_clk=False):
        self.rising     = Signal(reset=1)
        self.falling    = Signal()
        self.tx_enable  = Signal(reset=1)
        self.gap_cycles = Signal(max=eth_interpacket_gap*100 + 1, reset=eth_interpacket_gap)

        # # #

        if link_state is None:
            self.comb += [
                self.rising.eq(1),
                self.falling.eq(0),
                self.tx_enable.eq(1),
                self.gap_cycles.eq(eth_interpacket_gap),
            ]
        elif external_tx_clk:
            counter        = Signal(max=50)
            counter_switch = Signal(max=25)

            self.comb += [
                If(link_state.link_1G,
                    self.rising.eq(1),
                    self.falling.eq(0),
                    self.gap_cycles.eq(eth_interpacket_gap),
                ).Else(
                    self.rising.eq(counter >= counter_switch),
                    self.falling.eq(counter > counter_switch),
                    If(link_state.link_100M,
                        self.gap_cycles.eq(eth_interpacket_gap*10),
                    ).Else(
                        self.gap_cycles.eq(eth_interpacket_gap*100),
                    )
                )
            ]
            self.sync.eth_tx += [
                self.tx_enable.eq(counter == 0),
                If(counter == 0,
                    If(link_state.link_10M,
                        counter.eq(49),
                        counter_switch.eq(24),
                    ).Elif(link_state.link_100M,
                        counter.eq(4),
                        counter_switch.eq(2),
                    ).Else(
                        counter.eq(0),
                        counter_switch.eq(0),
                    )
                ).Else(
                    counter.eq(counter - 1),
                )
            ]
        else:
            self.comb += [
                self.rising.eq(1),
                self.falling.eq(0),
                self.tx_enable.eq(1),
                If(link_state.link_1G,
                    self.gap_cycles.eq(eth_interpacket_gap),
                ).Else(
                    self.gap_cycles.eq(eth_interpacket_gap*2),
                )
            ]

# LiteEth PHY RGMII TX Datapath --------------------------------------------------------------------

class LiteEthRGMIITXDatapath(LiteXModule):
    def __init__(self, link_state=None, tx_enable=1):
        self.sink    = sink = stream.Endpoint(eth_phy_description(8))
        self.tx_ctl  = Signal(2)
        self.tx_data = Signal(8)

        # # #

        if link_state is None:
            self.comb += [
                sink.ready.eq(1),
                self.tx_ctl.eq(Cat(sink.valid, sink.valid)),
                self.tx_data.eq(sink.data),
            ]
        else:
            sdr_phase = Signal()
            sdr_data  = Signal(8)
            sdr_valid = Signal()

            self.comb += sink.ready.eq(link_state.link_1G | (tx_enable & ~sdr_phase))
            self.sync += [
                If(link_state.link_1G,
                    sdr_phase.eq(0),
                    sdr_valid.eq(0),
                    self.tx_ctl.eq(Cat(sink.valid, sink.valid)),
                    self.tx_data.eq(sink.data),
                ).Elif(tx_enable,
                    If(sdr_phase,
                        self.tx_ctl.eq(Cat(sdr_valid, sdr_valid)),
                        self.tx_data.eq(Cat(sdr_data[4:8], sdr_data[4:8])),
                        sdr_phase.eq(0),
                        sdr_valid.eq(0),
                    ).Else(
                        self.tx_ctl.eq(Cat(sink.valid, sink.valid)),
                        self.tx_data.eq(Cat(sink.data[0:4], sink.data[0:4])),
                        If(sink.valid,
                            sdr_data.eq(sink.data),
                            sdr_valid.eq(1),
                            sdr_phase.eq(1),
                        )
                    )
                )
            ]

# LiteEth PHY RGMII RX Datapath --------------------------------------------------------------------

class LiteEthRGMIIRXDatapath(LiteXModule):
    def __init__(self, link_state=None):
        self.rx_ctl  = rx_ctl  = Signal(2)
        self.rx_data = rx_data = Signal(8)
        self.source  = source  = stream.Endpoint(eth_phy_description(8))
        self.comb += self.source.be.eq(1)

        # # #

        if link_state is None:
            rx_ctl_reg   = Signal(2)
            rx_ctl_reg_d = Signal(2)
            rx_data_reg  = Signal(8)

            self.sync += [
                rx_ctl_reg.eq(rx_ctl),
                rx_ctl_reg_d.eq(rx_ctl_reg),
                rx_data_reg.eq(rx_data),
                source.valid.eq(rx_ctl_reg[0]),
                source.data.eq(rx_data_reg),
                If(~rx_ctl_reg[0],
                    source.error.eq(0),
                ).Elif(~rx_ctl_reg[1],
                    source.error.eq(1),
                ),
            ]
            self.comb += source.last.eq(~rx_ctl_reg[0] & rx_ctl_reg_d[0])
        else:
            sdr_phase     = Signal()
            sdr_low       = Signal(4)
            rx_ctl_rising = Signal()
            rx_error      = Signal()
            rx_ctl_d      = Signal()

            self.comb += [
                rx_ctl_rising.eq(rx_ctl[0]),
                rx_error.eq(rx_ctl[0] ^ rx_ctl[1]),
            ]
            self.sync += [
                rx_ctl_d.eq(rx_ctl_rising),
                source.valid.eq(0),
                # Retain errors through the whole frame, including gaps between SDR bytes.
                If(~rx_ctl_rising,
                    source.error.eq(0),
                ).Elif(rx_error,
                    source.error.eq(1),
                ),
                If(link_state.link_1G,
                    sdr_phase.eq(0),
                    source.valid.eq(rx_ctl_rising),
                    source.data.eq(rx_data),
                ).Else(
                    If(rx_ctl_rising,
                        If(sdr_phase,
                            source.valid.eq(1),
                            source.data.eq(Cat(sdr_low, rx_data[0:4])),
                            sdr_phase.eq(0),
                        ).Else(
                            sdr_low.eq(rx_data[0:4]),
                            sdr_phase.eq(1),
                        )
                    ).Else(
                        sdr_phase.eq(0),
                    )
                )
            ]
            self.comb += source.last.eq(~rx_ctl_rising & rx_ctl_d)

# LiteEth PHY RGMII In-Band Status -----------------------------------------------------------------

def rgmii_inband_status():
    return CSRStatus(name="inband_status", fields=[
        CSRField("link_status", size=1, description="Link status.", values=[
            ("``0b0``", "Link down."),
            ("``0b1``", "Link up."),
        ]),
        CSRField("clock_speed", size=2, description="Clock speed.", values=[
            ("``0b00``", "2.5MHz   (10Mbps)."),
            ("``0b01``", "25MHz   (100MBps)."),
            ("``0b10``", "125MHz (1000MBps)."),
        ]),
        CSRField("duplex_status", size=1, description="Duplex status.", values=[
            ("``0b0``", "Half-duplex."),
            ("``0b1``", "Full-duplex."),
        ]),
    ], description="RGMII in-band status.")
