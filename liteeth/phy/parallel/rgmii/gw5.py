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
from liteeth.phy.parallel.rgmii.common import *

# LiteEth PHY RGMII Link Monitor -------------------------------------------------------------------

class LiteEthRGMIILinkMonitor(LiteXModule):
    """Link state from the in-band status, which the PHY sends between the frames.

    A status is taken once it is the same for ``filter_cycles`` cycles: the receive clock changes with the
    speed, and can glitch. The speed is only followed when the PHY reports a link: a PHY without in-band
    status (0 between the frames) so stays at 1Gbps, or at the ``measured`` speed until it reports a link.
    """
    def __init__(self, link_state, filter_cycles=4, measured=None):
        self.rx_ctl  = rx_ctl  = Signal(2)
        self.rx_data = rx_data = Signal(8)
        self.status  = status  = Signal(4) # Link, speed (2 bits), duplex.

        # # #

        status_d = Signal(4)
        count    = Signal(max=filter_cycles + 1)
        if measured is not None:
            self.inband = inband = Signal() # The PHY has reported a link in its in-band status.
            self.sync += If(~inband,
                link_state.link_10M.eq( measured.link_10M),
                link_state.link_100M.eq(measured.link_100M),
                link_state.link_1G.eq(  measured.link_1G),
            )
        self.sync += [
            If(rx_ctl != 0b00,
                count.eq(0),
            ).Else(
                status_d.eq(rx_data[:4]),
                If(rx_data[:4] != status_d,
                    count.eq(1),
                ).Elif(count != filter_cycles,
                    count.eq(count + 1),
                ).Else(
                    status.eq(status_d),
                    link_state.link_up.eq(status_d[0]),
                    If(status_d[0] & (status_d[1:3] != 0b11),
                        link_state.link_10M.eq( status_d[1:3] == 0b00),
                        link_state.link_100M.eq(status_d[1:3] == 0b01),
                        link_state.link_1G.eq(  status_d[1:3] == 0b10),
                        *([] if measured is None else [inband.eq(1)]),
                    )
                )
            )
        ]

# LiteEth PHY RGMII Speed Detection ----------------------------------------------------------------

class LiteEthRGMIISpeedDetect(LiteXModule):
    """Link speed from the RGMII RX clock frequency (125MHz: 1G, 25MHz: 100M, 2.5MHz: 10M), measured
    against sys: for the PHYs that don't send an in-band status."""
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

# LiteEth PHY RGMII TX Gap -------------------------------------------------------------------------

class LiteEthRGMIITXGap(LiteXModule):
    """Cycles between two frames, for 96 bit times on the wire.

    At 10/100Mbps, the MAC counts them from the first nibble of the last byte: add the second one.
    """
    def __init__(self, link_state, external_tx_clk=False):
        nibble_100m, nibble_10m = (5, 50) if external_tx_clk else (1, 1)
        self.cycles = Signal(max=(2*eth_interpacket_gap + 1)*nibble_10m + 1, reset=eth_interpacket_gap)

        # # #

        self.comb += [
            If(link_state.link_1G,
                self.cycles.eq(eth_interpacket_gap)
            ).Elif(link_state.link_100M,
                self.cycles.eq((2*eth_interpacket_gap + 1)*nibble_100m)
            ).Else(
                self.cycles.eq((2*eth_interpacket_gap + 1)*nibble_10m)
            )
        ]

# LiteEth PHY RGMII TX -----------------------------------------------------------------------------

class LiteEthPHYRGMIITX(LiteXModule):
    def __init__(self, pads, link_state=None, tx_enable=1):
        self.sink = sink = stream.Endpoint(eth_phy_description(8))

        # # #

        tx_ctl_oddrx1f  = Signal()
        tx_data_oddrx1f = Signal(4)

        self.datapath = datapath = LiteEthRGMIITXDatapath(link_state, tx_enable)
        self.comb += sink.connect(datapath.sink)

        self.specials += [
            DDROutput(
                clk = ClockSignal("eth_tx"),
                i1  = datapath.tx_ctl[0],
                i2  = datapath.tx_ctl[1],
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
                    i1  = datapath.tx_data[i],
                    i2  = datapath.tx_data[4+i],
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
    def __init__(self, pads, rx_delay=2e-9, with_inband_status=False, link_state=None, measured=None):
        self.source = source = stream.Endpoint(eth_phy_description(8))
        self.comb += self.source.be.eq(1)

        if with_inband_status:
            self.inband_status = rgmii_inband_status()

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

        # Registered next to the pads for the speed/link logic (timing).
        rx_ctl_r  = Signal(2)
        rx_data_r = Signal(8)
        if with_inband_status:
            self.sync += [
                rx_ctl_r.eq(rx_ctl),
                rx_data_r.eq(rx_data),
            ]

        if link_state is None:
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
        else:
            self.datapath = datapath = LiteEthRGMIIRXDatapath(link_state)
            self.comb += [
                datapath.rx_ctl.eq(rx_ctl_r),
                datapath.rx_data.eq(rx_data_r),
                datapath.source.connect(source, omit={"be"}),
            ]

        if with_inband_status:
            self.link_monitor = link_monitor = LiteEthRGMIILinkMonitor(
                link_state = LiteEthRGMIILinkState() if link_state is None else link_state,
                measured   = measured)
            self.comb += [
                link_monitor.rx_ctl.eq(rx_ctl_r),
                link_monitor.rx_data.eq(rx_data_r),
            ]

# LiteEth PHY RGMII CRG ----------------------------------------------------------------------------

class LiteEthPHYRGMIICRG(LiteXModule):
    def __init__(self, clock_pads, pads, with_hw_init_reset, tx_delay=2e-9, tx_clk=None,
        link_state = None,
    ):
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

        self.tx_clock = tx_clock = LiteEthRGMIITXClock(
            link_state      = link_state,
            external_tx_clk = isinstance(tx_clk, Signal),
        )
        eth_tx_clk_o = Signal()
        self.specials += [
            DDROutput(
                clk = ClockSignal("eth_tx"),
                i1  = tx_clock.rising,
                i2  = tx_clock.falling,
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

# LiteEth PHY RGMII --------------------------------------------------------------------------------

class LiteEthPHYRGMII(LiteXModule):
    """RGMII PHY.

    With ``with_dynamic_link``, the MAC follows the speed (10/100/1000Mbps, full duplex) that the PHY
    reports in its in-band status, else it only works at 1Gbps. With ``sys_clk_freq`` too, the speed is
    measured from the RX clock as long as the PHY reports no link: for the PHYs without in-band status.
    """
    dw          = 8
    tx_clk_freq = 125e6
    rx_clk_freq = 125e6
    def __init__(self, clock_pads, pads, with_hw_init_reset=True,
        tx_delay           = 2e-9,
        rx_delay           = 2e-9,
        tx_clk             = None,
        with_inband_status = False,
        with_dynamic_link  = False,
        sys_clk_freq       = None,
        ):
        with_inband_status = with_inband_status or with_dynamic_link

        link_state_rx = None
        link_state_tx = None
        if with_dynamic_link:
            self.link_state_rx = link_state_rx = LiteEthRGMIILinkState()
            self.link_state_tx = link_state_tx = LiteEthRGMIILinkState()
            self.specials += link_state_rx.synchronize(link_state_tx, "eth_tx")

        measured = None
        if with_dynamic_link and sys_clk_freq is not None:
            self.speed = LiteEthRGMIISpeedDetect(sys_clk_freq)
            measured   = LiteEthRGMIILinkState()
            self.specials += self.speed.link_state.synchronize(measured, "eth_rx")

        self.crg = LiteEthPHYRGMIICRG(clock_pads, pads, with_hw_init_reset, tx_delay, tx_clk,
            link_state = link_state_tx,
        )
        self.tx  = ClockDomainsRenamer("eth_tx")(LiteEthPHYRGMIITX(pads,
            link_state = link_state_tx,
            tx_enable  = self.crg.tx_clock.tx_enable,
        ))
        self.rx  = ClockDomainsRenamer("eth_rx")(LiteEthPHYRGMIIRX(pads, rx_delay,
            with_inband_status = with_inband_status,
            link_state         = link_state_rx,
            measured           = measured,
        ))
        self.sink, self.source = self.tx.sink, self.rx.source
        if with_inband_status:
            self.specials += MultiReg(self.rx.link_monitor.status, self.rx.inband_status.status)
        if with_dynamic_link:
            self.tx_gap = LiteEthRGMIITXGap(link_state_tx, external_tx_clk=isinstance(tx_clk, Signal))
            self.tx_gap_cycles = self.tx_gap.cycles

        if hasattr(pads, "mdc"):
            self.mdio = LiteEthPHYMDIO(pads)
