#
# This file is part of LiteEth.
#
# Copyright (c) 2015-2020 Florent Kermarrec <florent@enjoy-digital.fr>
# Copyright (c) 2023 LumiGuide Fietsdetectie B.V. <goemansrowan@gmail.com>
# SPDX-License-Identifier: BSD-2-Clause

from litex.gen import *

from litex.soc.interconnect.packet import PacketFIFO

from liteeth.common import *
from liteeth.mac.common import *
from liteeth.mac.core import LiteEthMACCore
from liteeth.mac.wishbone import LiteEthMACWishboneInterface

# MAC Packet FIFOs ---------------------------------------------------------------------------------

class LiteEthMACPacketFIFOs(LiteXModule):
    def __init__(self, interface, dw, depth, rx_fifo_depth=0, tx_fifo_depth=0):
        self.sink   = stream.Endpoint(eth_phy_description(dw))
        self.source = stream.Endpoint(eth_phy_description(dw))

        # # #

        assert rx_fifo_depth >= 0
        assert tx_fifo_depth >= 0

        if rx_fifo_depth:
            self.rx_fifo = rx_fifo = PacketFIFO(
                eth_phy_description(dw),
                payload_depth = rx_fifo_depth * depth,
                param_depth   = rx_fifo_depth,
            )
            self.comb += [
                self.sink.connect(rx_fifo.sink),
                rx_fifo.source.connect(interface.sink),
            ]
        else:
            self.comb += self.sink.connect(interface.sink)

        if tx_fifo_depth:
            self.tx_fifo = tx_fifo = PacketFIFO(
                eth_phy_description(dw),
                payload_depth = tx_fifo_depth * depth,
                param_depth   = tx_fifo_depth,
            )
            self.comb += [
                interface.source.connect(tx_fifo.sink),
                tx_fifo.source.connect(self.source),
            ]
        else:
            self.comb += interface.source.connect(self.source)

# MAC ----------------------------------------------------------------------------------------------

class LiteEthMAC(LiteXModule):
    def __init__(self, phy, dw,
        interface              = "crossbar",
        endianness             = "big",
        with_preamble_crc      = True,
        nrxslots               = 2,
        rxslots_read_only      = True,
        ntxslots               = 2,
        txslots_write_only     = False,
        hw_mac                 = None,
        timestamp              = None,
        full_memory_we         = False,
        with_sys_datapath      = False,
        tx_cdc_depth           = 32,
        tx_cdc_buffered        = False,
        rx_cdc_depth           = 32,
        rx_cdc_buffered        = False,
        eth_mtu                = eth_mtu_default,
        rx_fifo_depth          = 0,
        tx_fifo_depth          = 0,
        with_store_and_forward = "auto",
        sys_clk_freq           = None,
    ):
        assert dw%8 == 0
        assert interface  in ["crossbar", "wishbone", "hybrid"]
        assert endianness in ["big", "little"]

        # Core.
        # -----
        self.core = LiteEthMACCore(
            phy                    = phy,
            dw                     = dw,
            with_sys_datapath      = with_sys_datapath,
            with_preamble_crc      = with_preamble_crc,
            tx_cdc_depth           = tx_cdc_depth,
            tx_cdc_buffered        = tx_cdc_buffered,
            rx_cdc_depth           = rx_cdc_depth,
            rx_cdc_buffered        = rx_cdc_buffered,
            eth_mtu                = eth_mtu,
            with_store_and_forward = with_store_and_forward,
            sys_clk_freq           = sys_clk_freq,
        )
        self.csrs = []
        self._pause_tx_link = None
        self._pause_control = None

        # Crossbar Mode.
        # --------------
        if interface in ["crossbar"]:
            pipelined = eth_needs_pipelining(phy)
            self.crossbar     = LiteEthMACCrossbar(dw, with_pipelining=pipelined)
            self.packetizer   = LiteEthMACPacketizer(dw)
            self.depacketizer = LiteEthMACDepacketizer(dw)
            self._pause_tx_link = (self.crossbar.master.source, self.packetizer.sink)
            self.comb += [
                self.packetizer.source.connect(self.core.sink),
                self.core.source.connect(self.depacketizer.sink),
            ]
            # Bounds the depacketizer's header fan-out, which is combinational into every
            # param field and onward into the crossbar dispatch and downstream depacketizers.
            if pipelined:
                self.rx_buffer = stream.Buffer(eth_mac_description(dw),
                    pipe_valid=True, pipe_ready=True)
                self.comb += [
                    self.depacketizer.source.connect(self.rx_buffer.sink),
                    self.rx_buffer.source.connect(self.crossbar.master.sink),
                ]
            else:
                self.comb += self.depacketizer.source.connect(self.crossbar.master.sink)
        # Wishbone/Hybrid Mode.
        # ---------------------
        if interface in ["wishbone", "hybrid"]:
            # Wishbone MAC (Common to Wishbone and Hybrid Modes).
            # ---------------------------------------------------
            self.rx_slots  = CSRConstant(nrxslots)
            self.tx_slots  = CSRConstant(ntxslots)
            self.slot_size = CSRConstant(2**bits_for(eth_mtu))
            wishbone_interface = LiteEthMACWishboneInterface(
                dw         = dw,
                nrxslots   = nrxslots, rxslots_read_only  = rxslots_read_only,
                ntxslots   = ntxslots, txslots_write_only = txslots_write_only,
                endianness = endianness,
                timestamp  = timestamp,
                eth_mtu    = eth_mtu,
                rx_drop_when_disabled = rx_fifo_depth == 0,
            )
            if full_memory_we:
                wishbone_interface = self.apply_full_memory_we(wishbone_interface)
            self.interface = wishbone_interface
            mac_interface  = wishbone_interface
            if rx_fifo_depth or tx_fifo_depth:
                sram_depth = (eth_mtu + (dw//8) - 1)//(dw//8)
                self.packet_fifos = LiteEthMACPacketFIFOs(
                    interface     = wishbone_interface,
                    dw            = dw,
                    depth         = sram_depth,
                    rx_fifo_depth = rx_fifo_depth,
                    tx_fifo_depth = tx_fifo_depth,
                )
                mac_interface = self.packet_fifos
            self.ev        = self.interface.sram.ev
            self.bus_rx    = self.interface.bus_rx
            self.bus_tx    = self.interface.bus_tx
            self.csrs      = self.interface.get_csrs() + self.core.get_csrs()

            # Wishbone Mode.
            # --------------
            if interface in ["wishbone"]:
                self.comb += mac_interface.source.connect(self.core.sink)
                self.comb += self.core.source.connect(mac_interface.sink)
            # Hybrid Mode.
            # ------------
            if interface in ["hybrid"]:
                self.crossbar     = LiteEthMACCrossbar(dw)
                self.mac_crossbar = LiteEthMACCoreCrossbar(self.core, self.crossbar, mac_interface, dw, hw_mac)

    def apply_full_memory_we(self, interface):
        # FullMemoryWE splits memory into 8-bit blocks to ensure proper block RAM inference on most FPGAs.
        # On some (e.g., ECP5/Yosys), this isn't needed and can increase memory usage.
        return FullMemoryWE()(interface)

    def add_pause(self, mac_address, clk_freq, line_rate=1e9):
        """Enable optional 1/10 Gb/s PAUSE on a hardware crossbar MAC.

        Drive ``pause.request`` in sys from application/FIFO pressure.
        Watermarks and PHY advertisement remain the integrator's policy.
        """
        if self._pause_tx_link is None:
            raise ValueError("PAUSE requires a hardware crossbar MAC")
        dw = len(self._pause_tx_link[0].data)
        if dw not in (32, 64):
            raise ValueError("PAUSE requires a 32-bit or 64-bit MAC")
        if self._pause_control is not None:
            raise ValueError("PAUSE already enabled")
        if line_rate not in (1e9, 10e9):
            raise ValueError("PAUSE supports fixed 1 Gb/s or 10 Gb/s links")
        if not self.core.with_store_and_forward:
            raise ValueError("PAUSE requires complete-frame buffering before the PHY")
        tx = self.core.tx_datapath
        phy_dw = len(tx.pipeline[-1].sink.data)
        if phy_dw != {1e9: 8, 10e9: 64}[line_rate]:
            raise ValueError("PAUSE requires an 8-bit PHY at 1 Gb/s or a 64-bit PHY at 10 Gb/s")
        if not hasattr(self.core, "preamble_crc"):
            raise ValueError("PAUSE requires MAC-owned preamble and CRC insertion")

        from migen.genlib.cdc import MultiReg
        from liteeth.mac.gap import LiteEthMACGap
        from liteeth.mac.pause import LiteEthMACPause, LiteEthMACPausePHY, pause_command_description

        self.pause = pause = LiteEthMACPause(mac_address, clk_freq, line_rate=line_rate, dw=dw)
        control_port = self.crossbar.get_port(0x8808, dw=dw)
        self.comb += control_port.source.connect(pause.control_sink)
        self._pause_control = True
        index = next((i for i, stage in enumerate(tx.pipeline) if isinstance(stage, LiteEthMACGap)),
                     len(tx.pipeline) - 1)
        tx.pause = tx.to_cd(LiteEthMACPausePHY(mac_address, dw=phy_dw), "eth_tx")
        tx.pipeline.insert(index, tx.pause)
        self.pause_cdc = stream.ClockDomainCrossing(pause_command_description(),
            cd_from="sys", cd_to="eth_tx", depth=4)
        self.comb += [
            pause.command_source.connect(self.pause_cdc.sink),
            self.pause_cdc.source.connect(tx.pause.control_sink),
        ]
        self.specials += MultiReg(pause.remote_active, tx.pause.remote_active, odomain="eth_tx")
        return pause

    def do_finalize(self):
        if self._pause_tx_link is not None:
            source, sink = self._pause_tx_link
            if self._pause_control is None:
                self.comb += source.connect(sink)
            else:
                self.comb += [source.connect(self.pause.sink), self.pause.source.connect(sink)]

    def get_csrs(self):
        return self.csrs

# MAC Core Crossbar --------------------------------------------------------------------------------

class LiteEthMACCoreCrossbar(LiteXModule):
    def __init__(self, core, crossbar, interface, dw, hw_mac=None):
        rx_ready = Signal()

        # IP core packet processing.
        self.packetizer   = LiteEthMACPacketizer(dw)
        self.depacketizer = LiteEthMACDepacketizer(dw)

        # HW Input Path.
        self.comb += [
            # Depacketizer -> Crossbar.
            self.depacketizer.source.connect(crossbar.master.sink),
        ]

        # HW Output Path.
        self.comb += [
            # Crossbar -> Packetizer.
            crossbar.master.source.connect(self.packetizer.sink),
        ]

        # MAC filtering.
        if hw_mac is not None:
            filter_depacketizer = LiteEthMACDepacketizer(dw)
            hw_packetizer       = LiteEthMACPacketizer(dw)
            cpu_packetizer      = LiteEthMACPacketizer(dw)

            hw_fifo  = stream.SyncFIFO(eth_mac_description(dw), depth=4, buffered=True)
            cpu_fifo = stream.SyncFIFO(eth_mac_description(dw), depth=4, buffered=True)

            self.submodules += filter_depacketizer, cpu_packetizer, hw_packetizer, hw_fifo, cpu_fifo

            # Core -> Depacketizer.
            self.comb += core.source.connect(filter_depacketizer.sink)


            # HW FIFO -> HW Packetizer -> Depacketizer.
            self.comb += [
                hw_fifo.source.connect(hw_packetizer.sink),
                hw_packetizer.source.connect(self.depacketizer.sink),
            ]

            # CPU FIFO -> CPU Packetizer -> Interface.
            self.comb += [
                cpu_fifo.source.connect(cpu_packetizer.sink),
                cpu_packetizer.source.connect(interface.sink),
            ]

            # RX Packetizer Broadcast Filtering.
            mac_local  = Signal() # Matches the Hardware MAC address (local).
            mac_bcast  = Signal() # Matches the Broadcast MAC address (FF:FF:FF:FF:FF:FF).
            mac_mcast4 = Signal() # Matches IPv4 Multicast MAC addresses (01:00:5E:XX:XX:XX).
            mac_mcast6 = Signal() # Matches IPv6 Multicast MAC addresses (33:33:XX:XX:XX:XX).
            mac_valid  = Signal() # Matches any of the above MAC types.
            hw_valid   = Signal() # Packet is expected on the hardware path.
            cpu_valid  = Signal() # Packet is expected on the CPU path.
            self.comb += [
                # Hardware MAC address check.
                mac_local.eq(hw_mac == filter_depacketizer.source.payload.target_mac),
                # Broadcast MAC address check.
                mac_bcast.eq( 0xffffffffffff == filter_depacketizer.source.payload.target_mac),
                # IPv4 Multicast MAC address check.
                mac_mcast4.eq(0x01005e000000 == (filter_depacketizer.source.payload.target_mac & 0xffffff000000)),
                # IPV6 Multicat MAC address check.
                mac_mcast6.eq(0x333300000000 == (filter_depacketizer.source.payload.target_mac & 0xffff00000000)),
                # Combine all conditions to determine if the packet should be processed.
                mac_valid.eq(mac_local | mac_bcast | mac_mcast4 | mac_mcast6),

                # Select paths:
                # - Local unicast: HW only.
                # - Broadcast/Multicast: HW + CPU.
                # - Other unicast: CPU only.
                hw_valid.eq(mac_valid),
                cpu_valid.eq(~mac_local),

                # Accept when all selected sinks are ready.
                rx_ready.eq((~hw_valid  | hw_fifo.sink.ready) &
                            (~cpu_valid | cpu_fifo.sink.ready)),

                # Depacketizer -> HW FIFO/CPU FIFO.
                filter_depacketizer.source.connect(hw_fifo.sink,  omit={"ready", "valid"}),
                filter_depacketizer.source.connect(cpu_fifo.sink, omit={"ready", "valid"}),
                filter_depacketizer.source.ready.eq(rx_ready),
                hw_fifo.sink.valid.eq(
                    filter_depacketizer.source.valid & hw_valid &
                    (~cpu_valid | cpu_fifo.sink.ready)),
                cpu_fifo.sink.valid.eq(
                    filter_depacketizer.source.valid & cpu_valid &
                    (~hw_valid | hw_fifo.sink.ready)),
            ]
        else:
            # RX Broadcast.
            self.comb += [
                # Accept when both Interface/Depacketizer are ready.
                rx_ready.eq(interface.sink.ready & self.depacketizer.sink.ready),

                # Core -> Interface/Depacketizer.
                core.source.connect(interface.sink,         omit={"ready", "valid"}),
                core.source.connect(self.depacketizer.sink, omit={"ready", "valid"}),
                core.source.ready.eq(rx_ready),
                interface.sink.valid.eq(core.source.valid & self.depacketizer.sink.ready),
                self.depacketizer.sink.valid.eq(core.source.valid & interface.sink.ready),
            ]

        # TX arbiter FSM.
        self.tx_arb_fsm = tx_arb_fsm = FSM(reset_state="IDLE")
        tx_arb_fsm.act("IDLE",
            If(interface.source.valid,
                NextState("WISHBONE")
            ).Else(
                If(self.packetizer.source.valid,
                    NextState("CROSSBAR")
                )
            ),
        )
        tx_arb_fsm.act("WISHBONE",
            interface.source.connect(core.sink),
            If(core.sink.valid & core.sink.ready & core.sink.last,
                NextState("IDLE")
            ),
        )
        tx_arb_fsm.act("CROSSBAR",
            self.packetizer.source.connect(core.sink),
            If(core.sink.valid & core.sink.ready & core.sink.last,
                NextState("IDLE")
            ),
        )
