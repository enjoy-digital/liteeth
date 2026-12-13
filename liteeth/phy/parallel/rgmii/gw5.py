#
# This file is part of LiteEth.
#
# Copyright (c) 2023 Icenowy Zheng <uwu@icenowy.me>
# Based on ecp5rgmii.py, which is:
#   Copyright (c) 2019-2023 Florent Kermarrec <florent@enjoy-digital.fr>
#   Copyright (c) 2020 Shawn Hoffman <godisgovernment@gmail.com>
#
# SPDX-License-Identifier: BSD-2-Clause

# RGMII PHY for Gowin GW5A FPGA

from migen import *
from migen.genlib.cdc import MultiReg
from migen.genlib.resetsync import AsyncResetSynchronizer

from litex.gen import *

from litex.build.io import DDROutput, DDRInput

from liteeth.common import *
from liteeth.phy.common import *
from liteeth.phy.parallel.rgmii.ecp5 import (
    LiteEthRGMIILinkState,
    LiteEthRGMIITXDatapath,
    LiteEthRGMIIRXDatapath,
)

# LiteEth PHY RGMII TX -----------------------------------------------------------------------------

class LiteEthPHYRGMIITX(LiteXModule):
    def __init__(self, pads, link_state=None):
        self.sink = sink = stream.Endpoint(eth_phy_description(8))

        # # #

        tx_ctl_oddrx1f  = Signal()
        tx_data_oddrx1f = Signal(4)
        tx_ctl          = Signal(2)
        tx_data         = Signal(8)

        if link_state is None:
            self.comb += [
                sink.ready.eq(1),
                tx_ctl.eq(Cat(sink.valid, sink.valid)),
                tx_data.eq(sink.data),
            ]
        else:
            # 10/100/1000: SDR nibbles at 10/100Mbps (see LiteEthRGMIITXDatapath).
            self.datapath = datapath = LiteEthRGMIITXDatapath(link_state, tx_enable=1)
            self.comb += [
                sink.connect(datapath.sink),
                tx_ctl.eq(datapath.tx_ctl),
                tx_data.eq(datapath.tx_data),
            ]

        self.specials += [
            DDROutput(
                clk = ClockSignal("eth_tx"),
                i1  = tx_ctl[0],
                i2  = tx_ctl[1],
                o   = tx_ctl_oddrx1f,
            ),
            Instance("IODELAY",
                p_DYN_DLY_EN   = "FALSE",
                p_ADAPT_EN     = "FALSE",
                p_C_STATIC_DLY = 0,
                i_SDTAP        = 0,
                i_DLYSTEP      = Constant(0, 8),
                i_VALUE        = 0,
                i_DI           = tx_ctl_oddrx1f,
                o_DF           = Open(),
                o_DO           = pads.tx_ctl,
            )
        ]
        for i in range(4):
            self.specials += [
                DDROutput(
                    clk = ClockSignal("eth_tx"),
                    i1  = tx_data[i],
                    i2  = tx_data[4+i],
                    o   = tx_data_oddrx1f[i],
                ),
                Instance("IODELAY",
                    p_DYN_DLY_EN   = "FALSE",
                    p_ADAPT_EN     = "FALSE",
                    p_C_STATIC_DLY = 0,
                    i_SDTAP        = 0,
                    i_DLYSTEP      = Constant(0, 8),
                    i_VALUE        = 0,
                    i_DI           = tx_data_oddrx1f[i],
                    o_DF           = Open(),
                    o_DO           = pads.tx_data[i],
                )
            ]

# LiteEth PHY RGMII RX -----------------------------------------------------------------------------

class LiteEthPHYRGMIIRX(LiteXModule):
    def __init__(self, pads, rx_delay=2e-9, link_state=None):
        self.source = source = stream.Endpoint(eth_phy_description(8))
        self.comb += self.source.be.eq(1)

        # # #

        rx_delay_taps = int(rx_delay/12.5e-12) # 12.5ps per tap
        assert rx_delay_taps < 256

        rx_ctl_delayf  = Signal()
        rx_ctl         = Signal(2)
        rx_data_delayf = Signal(4)
        rx_data        = Signal(8)

        self.specials += [
            Instance("IODELAY",
                p_DYN_DLY_EN   = "FALSE",
                p_ADAPT_EN     = "FALSE",
                p_C_STATIC_DLY = rx_delay_taps,
                i_SDTAP        = 0,
                i_DLYSTEP      = Constant(0, 8),
                i_VALUE        = 0,
                i_DI           = pads.rx_ctl,
                o_DF           = Open(),
                o_DO           = rx_ctl_delayf,
            ),
            DDRInput(
                clk = ClockSignal("eth_rx"),
                i   = rx_ctl_delayf,
                o1  = rx_ctl[0],
                o2  = rx_ctl[1],
            )
        ]
        for i in range(4):
            self.specials += [
                Instance("IODELAY",
                    p_DYN_DLY_EN   = "FALSE",
                    p_ADAPT_EN     = "FALSE",
                    p_C_STATIC_DLY = rx_delay_taps,
                    i_SDTAP        = 0,
                    i_DLYSTEP      = Constant(0, 8),
                    i_VALUE        = 0,
                    i_DI           = pads.rx_data[i],
                    o_DF           = Open(),
                    o_DO           = rx_data_delayf[i]),
                DDRInput(
                    clk = ClockSignal("eth_rx"),
                    i   = rx_data_delayf[i],
                    o1  = rx_data[i],
                    o2  = rx_data[i+4],
                )
            ]

        if link_state is not None:
            # 10/100/1000: SDR nibbles at 10/100Mbps (see LiteEthRGMIIRXDatapath). The IDDR outputs
            # are registered first: the datapath logic doesn't fit in the same cycle at 125MHz.
            rx_ctl_r  = Signal(2)
            rx_data_r = Signal(8)
            self.sync += [
                rx_ctl_r.eq(rx_ctl),
                rx_data_r.eq(rx_data),
            ]
            self.datapath = datapath = LiteEthRGMIIRXDatapath(link_state)
            self.comb += [
                datapath.rx_ctl.eq(rx_ctl_r),
                datapath.rx_data.eq(rx_data_r),
                datapath.source.connect(source),
            ]
            return

        rx_ctl_d = Signal()
        self.sync += rx_ctl_d.eq(rx_ctl[0])

        last = Signal()
        self.comb += last.eq(~rx_ctl[0] & rx_ctl_d)
        self.sync += [
            source.valid.eq(rx_ctl[0]),
            source.data.eq(rx_data),
            If(~rx_ctl[0],
                source.error.eq(0),
            ).Elif(~rx_ctl[1],
                source.error.eq(1),
            ),
        ]
        self.comb += source.last.eq(last)

# LiteEth PHY RGMII Speed Detection ----------------------------------------------------------------

class LiteEthRGMIISpeedDetect(LiteXModule):
    """Link speed from the RGMII RX clock frequency (125MHz: 1G, 25MHz: 100M, 2.5MHz: 10M), measured
    against sys: doesn't need the PHY's in-band status (disabled by default on some PHYs, ex
    RTL8211F)."""
    def __init__(self, sys_clk_freq, window=20e-6):
        self.link_state = link_state = LiteEthRGMIILinkState()
        self._status = CSRStatus(fields=[
            CSRField("speed", size=2, description="Detected link speed.", values=[
                ("``0b00``", "10Mbps (or no RX clock)."),
                ("``0b01``", "100Mbps."),
                ("``0b10``", "1000Mbps."),
            ]),
        ])

        # # #

        # RX clock / 16 toggle, resynchronized to sys.
        rx_div   = Signal(4)
        toggle   = Signal()
        toggle_d = Signal()
        self.sync.eth_rx += rx_div.eq(rx_div + 1)
        self.specials += MultiReg(rx_div[3], toggle)

        # Count toggle transitions over the window (8 RX clock cycles per transition).
        window_cycles = int(window*sys_clk_freq)
        timer = Signal(max=window_cycles + 1)
        count = Signal(max=int(125e6*window/8*2) + 1)
        speed = Signal(2)
        self.sync += [
            toggle_d.eq(toggle),
            If(timer == 0,
                timer.eq(window_cycles),
                count.eq(0),
                If(count > int(125e6*window/8*0.6),
                    speed.eq(0b10),
                ).Elif(count > int(25e6*window/8*0.6),
                    speed.eq(0b01),
                ).Else(
                    speed.eq(0b00),
                ),
            ).Else(
                timer.eq(timer - 1),
                If(toggle != toggle_d, count.eq(count + 1)),
            ),
        ]
        self.comb += [
            self._status.fields.speed.eq(speed),
            link_state.link_up.eq(1),
            link_state.link_10M.eq( speed == 0b00),
            link_state.link_100M.eq(speed == 0b01),
            link_state.link_1G.eq(  speed == 0b10),
        ]

# LiteEth PHY RGMII CRG ----------------------------------------------------------------------------

class LiteEthPHYRGMIICRG(LiteXModule):
    def __init__(self, clock_pads, pads, with_hw_init_reset, tx_delay=2e-9, tx_clk=None):
        self._reset = CSRStorage(description="PHY reset.")

        # # #

        # RX Clock
        self.cd_eth_rx = ClockDomain()
        self.cd_eth_rx.clk = clock_pads.rx

        # TX Clock
        self.cd_eth_tx = ClockDomain()
        if isinstance(tx_clk, Signal):
            self.comb += self.cd_eth_tx.clk.eq(tx_clk)
        else:
            self.cd_eth_tx.clk = self.cd_eth_rx.clk

        tx_delay_taps = int(tx_delay/12.5e-12) # 12.5ps per tap
        assert tx_delay_taps < 256

        self._txdelay_taps = CSRStorage(8, reset=tx_delay_taps, description="TX delay taps.")
        eth_tx_clk_o = Signal()
        self.specials += [
            DDROutput(
                clk = ClockSignal("eth_tx"),
                i1  = 1,
                i2  = 0,
                o   = eth_tx_clk_o,
            ),
            Instance("IODELAY",
                p_DYN_DLY_EN   = "TRUE",
                p_ADAPT_EN     = "FALSE",
                p_C_STATIC_DLY = tx_delay_taps,
                i_DI           = eth_tx_clk_o,
                i_DLYSTEP      = self._txdelay_taps.storage,
                i_SDTAP        = 1,
                i_VALUE        = 0, # FIXME
                o_DF           = Open(),
                o_DO           = clock_pads.tx,
            )
        ]

        # Reset
        self.reset = reset = Signal()
        if with_hw_init_reset:
            self.hw_reset = LiteEthPHYHWReset()
            self.comb += reset.eq(self._reset.storage | self.hw_reset.reset)
        else:
            self.comb += reset.eq(self._reset.storage)
        if hasattr(pads, "rst_n"):
            self.comb += pads.rst_n.eq(~reset)
        self.specials += [
            AsyncResetSynchronizer(self.cd_eth_tx, reset),
            AsyncResetSynchronizer(self.cd_eth_rx, reset),
        ]


class LiteEthPHYRGMII(LiteXModule):
    dw          = 8
    tx_clk_freq = 125e6
    rx_clk_freq = 125e6
    def __init__(self, clock_pads, pads, with_hw_init_reset=True,
        tx_delay           = 2e-9,
        rx_delay           = 2e-9,
        tx_clk             = None,
        with_dynamic_link  = False,
        sys_clk_freq       = None,
        ):
        """with_dynamic_link: 10/100/1000Mbps support, the link speed being detected from the RX
        clock frequency (requires sys_clk_freq, TX clock derived from the RX clock)."""
        assert not (with_dynamic_link and (sys_clk_freq is None or tx_clk is not None))
        self.crg = LiteEthPHYRGMIICRG(clock_pads, pads, with_hw_init_reset, tx_delay, tx_clk)

        link_state_rx = None
        link_state_tx = None
        if with_dynamic_link:
            self.speed = LiteEthRGMIISpeedDetect(sys_clk_freq)
            link_state_rx = LiteEthRGMIILinkState()
            link_state_tx = LiteEthRGMIILinkState()
            self.specials += self.speed.link_state.synchronize(link_state_rx, "eth_rx")
            self.specials += self.speed.link_state.synchronize(link_state_tx, "eth_tx")

        self.tx  = ClockDomainsRenamer("eth_tx")(LiteEthPHYRGMIITX(pads, link_state_tx))
        self.rx  = ClockDomainsRenamer("eth_rx")(LiteEthPHYRGMIIRX(pads, rx_delay, link_state_rx))
        self.sink, self.source = self.tx.sink, self.rx.source

        if with_dynamic_link:
            # Inter-packet gap in eth_tx cycles: 1 byte/cycle at 1G, 1 byte/2 cycles at 10/100.
            self.tx_gap_cycles = Signal(max=eth_interpacket_gap*2 + 1)
            self.comb += If(link_state_tx.link_1G,
                self.tx_gap_cycles.eq(eth_interpacket_gap),
            ).Else(
                self.tx_gap_cycles.eq(eth_interpacket_gap*2),
            )

        if hasattr(pads, "mdc"):
            self.mdio = LiteEthPHYMDIO(pads)
