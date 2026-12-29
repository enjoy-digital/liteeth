#
# This file is part of MiSoC and has been adapted/modified for LiteEth.
#
# Copyright (c) 2018-2020 Sebastien Bourdeauducq <sb@m-labs.hk>
# Copyright (c) 2024 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

from migen import *
from migen.genlib.fsm import *
from migen.genlib.cdc import MultiReg, PulseSynchronizer

from litex.gen import *
from litex.gen.genlib.misc import WaitTimer
from litex.gen.genlib.cdc import BusSynchronizer

from litex.soc.interconnect import stream
from litex.soc.interconnect.csr_eventmanager import *
from litex.soc.cores.code_8b10b import K, D, Encoder, Decoder

from liteeth.common import *

# Retain the established PCSGearbox import while keeping raw symbol packing in the PMA layer.
from liteeth.phy.serial.basex.pma.gearbox import PCSGearbox

# PCS SGMII Timer ----------------------------------------------------------------------------------

SGMII_1000MBPS_SPEED = 0b10
SGMII_100MBPS_SPEED  = 0b01
SGMII_10MBPS_SPEED   = 0b00

class PCSSGMIITimer(LiteXModule):
    def __init__(self, speed):
        self.enable = Signal()
        self.done   = Signal()

        # # #

        count = Signal(max=100)
        self.comb += self.done.eq(count == 0)
        self.sync += [
            count.eq(count - 1),
            If(~self.enable | self.done,
                Case(speed, {
                    SGMII_10MBPS_SPEED   : count.eq(99),
                    SGMII_100MBPS_SPEED  : count.eq(9),
                    SGMII_1000MBPS_SPEED : count.eq(0),
                })
            )
        ]

# PCS TX -------------------------------------------------------------------------------------------

class PCSTX(LiteXModule):
    def __init__(self, lsb_first=False):
        self.config_valid = Signal()                               # Config valid.
        self.config_reg   = Signal(16)                             # Config register (16-bit).
        self.sgmii_speed  = Signal(2)                              # SGMII speed.
        self.sink         = sink = stream.Endpoint([("data", 8)])  # Data input.

        self.encoder = Encoder(lsb_first=lsb_first) # 8b/10b Encoder.

        # Signals.
        # --------
        count  = Signal() # Byte counter for config register.
        parity = Signal() # Parity for /R/ extension.
        ctype  = Signal() # Toggles config type.

        # SGMII Timer.
        # ------------
        self.timer = timer = PCSSGMIITimer(speed=self.sgmii_speed)

        # FSM.
        # ----
        self.fsm = fsm = FSM()
        fsm.act("START",
            self.encoder.k[0].eq(1),
            self.encoder.d[0].eq(K(28, 5)),
            # Wait for valid Config.
            If(self.config_valid,
                NextValue(count, 0),
                NextState("CONFIG-D")
            # Wait for valid Data.
            ).Else(
                If(sink.valid,
                    timer.enable.eq(1), # /S/ is the first cycle of the first byte.
                    sink.ready.eq(timer.done),
                    self.encoder.d[0].eq(K(27, 7)), # Start-of-packet /S/.
                    NextState("DATA")
                ).Else(
                    NextState("IDLE")
                )
            )
        )
        fsm.act("CONFIG-D",
            # Send Configuration Word.
            Case(ctype, {
                0b0 : self.encoder.d[0].eq(D(21, 5)), # /C1/.
                0b1 : self.encoder.d[0].eq(D( 2, 2)), # /C2/.
            }),
            NextValue(ctype, ~ctype),
            NextState("CONFIG-REG")
        ),
        fsm.act("CONFIG-REG",
            # Send Configuration Register.
            NextValue(count, count + 1),
            Case(count, {
                0 : self.encoder.d[0].eq(self.config_reg[:8]), # LSB.
                1 : self.encoder.d[0].eq(self.config_reg[8:]), # MSB.
            }),
            If(count == (2 - 1), NextState("START"))
        )
        fsm.act("IDLE",
            # Send Idle words and handle disparity.
            Case(self.encoder.disparity[0], {
                0b0 : self.encoder.d[0].eq(D(5, 6)),   # /I1/ (Preserves disparity).
                0b1 : self.encoder.d[0].eq(D(16, 2)),  # /I2/ (Flips disparity).
            }),
            NextState("START")
        )
        fsm.act("DATA",
            # Send Data.
            timer.enable.eq(1),
            sink.ready.eq(timer.done),
            If(sink.valid,
                self.encoder.d[0].eq(sink.data),
            ).Else(
                self.encoder.k[0].eq(1),
                self.encoder.d[0].eq(K(29, 7)), # End-of-frame /T/.
                NextState("CARRIER-EXTEND")
            )
        )
        fsm.act("CARRIER-EXTEND",
            # Extend carrier with /R/ symbols.
            self.encoder.k[0].eq(1),
            self.encoder.d[0].eq(K(23, 7)), # Carrier Extend /R/.
            If(parity,
                NextState("START")
            )
        )
        self.sync += parity.eq(~parity) # Toggle parity for /R/ extension.

# PCS RX -------------------------------------------------------------------------------------------

class PCSRX(LiteXModule):
    def __init__(self, lsb_first=False):
        self.seen_valid_ci   = Signal()   # CI seen.
        self.seen_idle       = Signal()   # Idle seen.
        self.seen_config_reg = Signal()   # Config seen.
        self.config_reg      = Signal(16) # Config register (16-bit).
        self.sgmii_speed     = Signal(2)  # SGMII speed.
        self.source          = source = stream.Endpoint([("data", 8), ("error", 1)]) # Data output.

        self.decoder = Decoder(lsb_first=lsb_first) # 8b/10b Decoder.

        # # #

        # Signals.
        # --------
        count = Signal() # Byte counter for config register.

        # SGMII Timer.
        # ------------
        self.timer = timer = CEInserter()(PCSSGMIITimer(speed=self.sgmii_speed))
        self.comb += timer.ce.eq(self.decoder.ce)

        # Buffer.
        # -------
        self.buffer = buffer = stream.Buffer([("data", 8)], pipe_valid=True, pipe_ready=False)
        # The last byte goes out at the end of the frame, when the timer is stopped.
        self.comb += If(timer.ce & (timer.done | ~timer.enable),
            buffer.source.connect(source, omit={"last", "error"}),
            source.last.eq(buffer.source.valid & ~buffer.sink.valid), # Last when next is not valid.
        )

        # FSM.
        # ----
        self.fsm = fsm = FSM()
        fsm.act("START",
            If(self.decoder.ce,
                # Wait for a K-character.
                If(self.decoder.k,
                    # K-character is Config or Idle K28.5.
                    If(self.decoder.d == K(28, 5),
                        NextValue(count, 0),
                        NextState("CONFIG-D-OR-IDLE")
                    ),
                    # K-character is Start-of-packet /S/.
                    If(self.decoder.d == K(27, 7),
                        timer.enable.eq(1),
                        buffer.sink.valid.eq(timer.done), # At 10/100Mbps, taken at its last cycle.
                        buffer.sink.data.eq(0x55), # First Preamble Byte.
                        NextState("DATA")
                    )
                )
            )
        )
        fsm.act("CONFIG-D-OR-IDLE",
            If(self.decoder.ce,
                If(~self.decoder.k & ~self.decoder.invalid,
                    # Check for Configuration Word.
                    If((self.decoder.d == D(21, 5)) | # /C1/.
                       (self.decoder.d == D( 2, 2)),  # /C2/.
                        self.seen_valid_ci.eq(1),
                        NextState("CONFIG-REG")
                    ),
                    # Check for Idle Word.
                    If((self.decoder.d == D( 5, 6)) | # /I1/.
                       (self.decoder.d == D(16, 2)),  # /I2/.
                        self.seen_valid_ci.eq(1),
                        self.seen_idle.eq(1),
                        NextState("START")
                    )
                ).Else(
                    NextState("ERROR"),
                )
            )
        )
        fsm.act("CONFIG-REG",
            If(self.decoder.ce,
                If(~self.decoder.k & ~self.decoder.invalid,
                    # Receive for Configuration Register.
                    NextValue(count, count + 1),
                    Case(count, {
                        0b0 : NextValue(self.config_reg[:8], self.decoder.d), # LSB.
                        0b1 : NextValue(self.config_reg[8:], self.decoder.d), # MSB.
                    }),
                    If(count == (2 - 1),
                        self.seen_config_reg.eq(1),
                        NextState("START")
                    )
                ).Else(
                    NextState("ERROR"),
                )
            )
        )
        fsm.act("DATA",
            If(self.decoder.ce,
                If(~self.decoder.k & ~self.decoder.invalid,
                    # Receive Data.
                    timer.enable.eq(1),
                    buffer.sink.valid.eq(timer.done),
                    buffer.sink.data.eq(self.decoder.d),
                ).Elif(self.decoder.k & (self.decoder.d == K(29, 7)) & ~self.decoder.invalid,
                    # K-character is End-of-packet /S/.
                    NextState("START"),
                ).Else(
                    source.error.eq(1),
                    source.last.eq(1),
                    source.valid.eq(1),
                    If(source.ready,
                       NextState("ERROR"),
                    )
                )
            )
        )
        fsm.act("ERROR",
            NextState("START")
        )

# PCS ----------------------------------------------------------------------------------------------

class PCS(LiteXModule):
    """1000BASE-X / SGMII PCS.

    sgmii selects the Auto-Negotiation flavour:
    - None  : detected from the link partner (bit 0 of its configuration word). The first
              configuration words sent are 1000BASE-X ones.
    - True  : SGMII MAC side from the start. Required by SGMII PHYs that only complete
              Auto-Negotiation with SGMII configuration words.
    - False : 1000BASE-X only.

    dw selects the datapath:
    - 8  : 8-bit datapath with fabric 8b/10b coding (TBI interface: tbi_tx/tbi_rx/tbi_rx_ce).
    - 32 : 32-bit datapath for transceivers with hard 8b/10b coding (4 code-groups per cycle,
           tx/rx data/char_is_k interface), 1000BASE-X only.

    autoneg_bypass_time (seconds, None: disabled) brings the link up at 1000 Mbps full duplex, without
    Auto-Negotiation, with a link partner that only sends Idles for that time: some switches do not
    negotiate on a port with a fixed speed. A partner that negotiates never only sends Idles for
    long: use a time longer than its restarts (200e-3 as many PHYs). When the partner sends
    configuration words, the Auto-Negotiation restarts.

    sys_clk_freq sets the one-second CSR link-event debounce. If omitted, add_csr()
    uses the frequency from LiteXContext.top for compatibility with existing targets.
    """
    autocsr_exclude = {"ev"}
    def __init__(self, lsb_first=False,
        dw              = 8,
        sgmii           = None,
        check_period    = 6e-3,
        breaklink_time  = 10e-3,
        more_ack_time   = 10e-3,
        sgmii_ack_time  = 1.6e-3,
        eth_tx_clk_freq = 125e6,
        with_csr        = False,
        with_autoneg    = True,
        sys_clk_freq    = None,
        autoneg_bypass_time = None,
    ):
        assert dw in [8, 32]
        with_autoneg_bypass = autoneg_bypass_time is not None
        if with_autoneg_bypass:
            assert dw == 8 and with_autoneg and sgmii is not True
        self.sys_clk_freq = sys_clk_freq
        if dw == 8:
            self.tx = ClockDomainsRenamer("eth_tx")(PCSTX(lsb_first=lsb_first))
            self.rx = ClockDomainsRenamer("eth_rx")(PCSRX(lsb_first=lsb_first))

            self.tbi_tx    = self.tx.encoder.output[0]
            self.tbi_rx    = self.rx.decoder.input
            self.tbi_rx_ce = self.rx.decoder.ce
        if dw == 32:
            # 32-bit datapath (hard 8b/10b coding), no SGMII rate adaptation: 1000BASE-X only.
            from liteeth.phy.serial.basex.pcs32 import PCSTX32, PCSRX32, Realiner32
            assert sgmii in [None, False]
            sgmii = False
            self.tx = ClockDomainsRenamer("eth_tx")(PCSTX32())
            self.rx = ClockDomainsRenamer("eth_rx")(PCSRX32())
            self.rx_realiner = ClockDomainsRenamer("eth_rx")(Realiner32())
        self.sink      = stream.Endpoint(eth_phy_description(dw))
        self.source    = stream.Endpoint(eth_phy_description(dw))
        if dw == 8:
            self.comb += self.source.be.eq(1)

        self.link_up = Signal()
        self.restart = Signal()
        self.align   = Signal()

        self.lp_abi = BusSynchronizer(16, "eth_rx", "eth_tx")

        # # #

        # Signals.
        # --------
        self.config_empty = config_empty = Signal()
        self.is_sgmii     = is_sgmii     = Signal()
        self.linkdown     = linkdown     = Signal()
        self.autoneg_ack  = autoneg_ack  = Signal()
        self.autoneg_bypass = autoneg_bypass = Signal() # Link without Auto-Negotiation.

        # Sink -> TX / RX -> Source.
        if dw == 8:
            self.comb += [
                self.sink.connect(self.tx.sink,     omit={"be", "error"}),
                self.rx.source.connect(self.source, omit={"be"}),
            ]
        if dw == 32:
            self.comb += [
                self.sink.connect(self.tx.sink, omit={"error"}),
                self.rx.source.connect(self.rx_realiner.sink),
                self.rx_realiner.source.connect(self.source),
            ]

        # Pulse Synchronizers.
        # --------------------
        self.seen_valid_ci      = seen_valid_ci      = PulseSynchronizer("eth_rx", "eth_tx")
        self.rx_config_reg_abi  = rx_config_reg_abi  = PulseSynchronizer("eth_rx", "eth_tx")
        self.rx_config_reg_ack  = rx_config_reg_ack  = PulseSynchronizer("eth_rx", "eth_tx")
        self.rx_config_reg_zero = rx_config_reg_zero = PulseSynchronizer("eth_rx", "eth_tx")
        self.comb += seen_valid_ci.i.eq(self.rx.seen_valid_ci)

        # Timers.
        # -------
        self.breaklink_timer = breaklink_timer = ClockDomainsRenamer("eth_tx")(WaitTimer(breaklink_time * eth_tx_clk_freq))
        self.more_ack_timer  = more_ack_timer  = ClockDomainsRenamer("eth_tx")(WaitTimer(more_ack_time  * eth_tx_clk_freq))
        self.sgmii_ack_timer = sgmii_ack_timer = ClockDomainsRenamer("eth_tx")(WaitTimer(sgmii_ack_time * eth_tx_clk_freq))

        # Checker.
        # --------
        checker_max   = int(check_period*eth_tx_clk_freq)
        checker_count = Signal(max=checker_max + 1)
        checker_tick  = Signal()
        checker_error = Signal()
        self.sync.eth_tx += [
            checker_tick.eq(0),
            If(checker_count == 0,
                checker_tick.eq(1),
                checker_count.eq(checker_max)
            ).Else(
                checker_count.eq(checker_count - 1)
            ),
            If(seen_valid_ci.o & ~autoneg_bypass, checker_error.eq(0)),
            If(checker_tick,    checker_error.eq(1))
        ]

        # Autoneg Bypass.
        # ---------------
        if with_autoneg_bypass:
            self.bypass_timer = bypass_timer = ClockDomainsRenamer("eth_tx")(WaitTimer(autoneg_bypass_time * eth_tx_clk_freq))
            self.idle_match   = idle_match   = PulseSynchronizer("eth_rx", "eth_tx")
            # 16 Idles without an invalid code-group: noise has valid ones from time to time. At line rate,
            # there are a few Idles between two frames.
            idle_count = Signal(max=16)
            self.sync.eth_rx += [
                idle_match.i.eq(0),
                If(self.rx.seen_config_reg | (self.rx.decoder.ce & self.rx.decoder.invalid),
                    idle_count.eq(0)
                ).Elif(self.rx.seen_idle,
                    idle_count.eq(idle_count + 1),
                    idle_match.i.eq(idle_count == (16 - 1))
                )
            ]
            # Only Idles during the last check period.
            idle_seen = Signal()
            idle_only = Signal()
            self.sync.eth_tx += [
                If(checker_tick,
                    idle_only.eq(idle_seen),
                    idle_seen.eq(0)
                ),
                If(idle_match.o,
                    idle_seen.eq(1),
                    If(autoneg_bypass, checker_error.eq(0))
                ),
                If(rx_config_reg_abi.o | rx_config_reg_zero.o,
                    idle_seen.eq(0),
                    idle_only.eq(0)
                )
            ]

        # Linkdown/Speed Detection.
        # -------------------------
        if sgmii is None and not with_autoneg:
            # If autoneg FSM is disabled, but sgmii mode is not specified, start in SGMII mode.
            sgmii = True
        sgmii_speed_valid = Signal()
        sgmii_tx_speed    = Signal(2)
        sgmii_rx_speed    = Signal(2)
        if sgmii is None:
            self.comb += is_sgmii.eq(self.lp_abi.o[0] & ~autoneg_bypass)
        else:
            self.comb += is_sgmii.eq(int(sgmii))
        self.comb += [
            # Speed 0b11 is reserved and an empty register means nothing received yet: 1000 Mbps.
            sgmii_speed_valid.eq((self.lp_abi.o[10:12] != 0b11) & (self.lp_abi.o != 0)),
            sgmii_tx_speed.eq(Mux(sgmii_speed_valid, self.lp_abi.o[10:12], SGMII_1000MBPS_SPEED)),
            sgmii_rx_speed.eq(Mux((self.lp_abi.i[10:12] != 0b11) & (self.lp_abi.i != 0),
                self.lp_abi.i[10:12], SGMII_1000MBPS_SPEED)),
            # Detect that link is down:
            # - 1000BASE-X : linkup can be inferred by non-empty reg.
            # - SGMII      : linkup is indicated with bit 15.
            If(~is_sgmii,
                linkdown.eq((self.lp_abi.o == 0) & ~autoneg_bypass),
                self.tx.sgmii_speed.eq(0b10),
                self.rx.sgmii_speed.eq(0b10),
            ).Else(
                linkdown.eq(~self.lp_abi.o[15] | ~sgmii_speed_valid),
                self.tx.sgmii_speed.eq(sgmii_tx_speed),
                self.rx.sgmii_speed.eq(sgmii_rx_speed),
            )
        ]

        # TX Gap.
        # -------
        # Cycles between two frames for the MAC: a byte lasts 10/100 cycles at 100/10Mbps.
        self.tx_gap_cycles = None
        if sgmii is not False:
            self.tx_gap_cycles = Signal(max=100*eth_interpacket_gap + 1, reset=eth_interpacket_gap)
            self.comb += Case(self.tx.sgmii_speed, {
                SGMII_10MBPS_SPEED  : self.tx_gap_cycles.eq(100*eth_interpacket_gap),
                SGMII_100MBPS_SPEED : self.tx_gap_cycles.eq( 10*eth_interpacket_gap),
                "default"           : self.tx_gap_cycles.eq(    eth_interpacket_gap),
            })

        # TX Config.
        # ----------
        self.comb += [
            If(~config_empty,
                self.tx.config_reg[0].eq(is_sgmii),                     # SGMII: SGMII in-use.
                self.tx.config_reg[5].eq(~is_sgmii),                    # 1000BASE-X: Full-duplex.
                If(is_sgmii,
                    self.tx.config_reg[10:12].eq(sgmii_tx_speed),       # SGMII: Speed.
                    self.tx.config_reg[12].eq(1),                       # SGMII: Full-duplex.
                    self.tx.config_reg[15].eq(self.link_up),            # SGMII: Link-up.
                ),
                self.tx.config_reg[14].eq(autoneg_ack),                 # SGMII/1000BASE-X: Acknowledge Bit.
            )
        ]

        if with_autoneg:
            # FSM.
            # ----
            self.fsm = fsm = ClockDomainsRenamer("eth_tx")(FSM())
            # AN_ENABLE.
            fsm.act("AUTONEG-BREAKLINK",
                self.tx.config_valid.eq(1),
                config_empty.eq(1),
                breaklink_timer.wait.eq(1),
                If(breaklink_timer.done,
                    NextState("AUTONEG-WAIT-ABI")
                )
            )
            # ABILITY_DETECT.
            fsm.act("AUTONEG-WAIT-ABI",
                self.align.eq(1),
                self.tx.config_valid.eq(1),
                If(rx_config_reg_abi.o,
                    NextState("AUTONEG-WAIT-ACK")
                ),
                If(checker_tick & checker_error,
                    self.restart.eq(1),
                    NextState("AUTONEG-BREAKLINK")
                )
            )
            if with_autoneg_bypass:
                fsm.act("AUTONEG-BREAKLINK",
                    NextValue(autoneg_bypass, 0)
                )
                fsm.act("AUTONEG-WAIT-ABI",
                    bypass_timer.wait.eq(idle_only),
                    If(bypass_timer.done & ~rx_config_reg_abi.o,
                        NextValue(autoneg_bypass, 1),
                        NextState("RUNNING")
                    )
                )
                fsm.act("RUNNING",
                    # Link partner starting Auto-Negotiation: restart too.
                    If(autoneg_bypass & (rx_config_reg_abi.o | rx_config_reg_zero.o),
                        self.restart.eq(1),
                        NextState("AUTONEG-BREAKLINK")
                    )
                )
            # ACKNOWLEDGE_DETECT.
            fsm.act("AUTONEG-WAIT-ACK",
                self.tx.config_valid.eq(1),
                autoneg_ack.eq(1),
                If(rx_config_reg_ack.o,
                    NextState("AUTONEG-SEND-MORE-ACK")
                ),
                # Link partner restarted Auto-Negotiation: restart too.
                If(rx_config_reg_zero.o,
                    NextState("AUTONEG-BREAKLINK")
                ),
                If(checker_tick & checker_error,
                    self.restart.eq(1),
                    NextState("AUTONEG-BREAKLINK")
                )
            )
            # COMPLETE_ACKNOWLEDGE.
            fsm.act("AUTONEG-SEND-MORE-ACK",
                self.tx.config_valid.eq(1),
                autoneg_ack.eq(1),
                more_ack_timer.wait.eq(~is_sgmii),
                sgmii_ack_timer.wait.eq(is_sgmii),
                If((is_sgmii & sgmii_ack_timer.done) |
                    (~is_sgmii & more_ack_timer.done),
                    NextState("RUNNING")
                ),
                # Link partner restarted Auto-Negotiation: restart too.
                If(rx_config_reg_zero.o,
                    NextState("AUTONEG-BREAKLINK")
                ),
                If(checker_tick & checker_error,
                    self.restart.eq(1),
                    NextState("AUTONEG-BREAKLINK")
                )
            )
            # LINK_OK.
            fsm.act("RUNNING",
                self.link_up.eq(~linkdown),
                If((checker_tick & checker_error) | linkdown,
                    self.restart.eq(1),
                    NextState("AUTONEG-BREAKLINK")
                )
            )

            # RX Config (and consistency check).
            # ----------------------------------
            rx_config_reg_count  = Signal(4)
            rx_config_reg_last   = Signal(16)
            self.sync.eth_rx += [
                # Single-cycle pulses (to the PulseSynchronizers).
                rx_config_reg_abi.i.eq(0),
                rx_config_reg_ack.i.eq(0),
                rx_config_reg_zero.i.eq(0),
                If(self.rx.seen_config_reg,
                    # Consistency Count/Check.
                    rx_config_reg_last.eq(self.rx.config_reg),
                    If(self.rx.config_reg != rx_config_reg_last,
                        rx_config_reg_count.eq(8 - 1)
                    ).Else(
                        If(rx_config_reg_count != 0,
                            rx_config_reg_count.eq(rx_config_reg_count - 1),
                        ).Else(
                            # When RX Config is consistent (Clause 37).
                            If(self.rx.config_reg == 0,
                                # Link partner restarting Auto-Negotiation (AN_ENABLE/breaklink).
                                rx_config_reg_zero.i.eq(1),
                            ).Else(
                                # Ability match, regardless of the Acknowledge bit: the link
                                # partner can already be acknowledging.
                                rx_config_reg_abi.i.eq(1),
                                # Acknowledge match.
                                rx_config_reg_ack.i.eq(self.rx.config_reg[14]),
                            )
                        )
                    ),
                    self.lp_abi.i.eq(self.rx.config_reg)
                )
            ]
        else:
            # Fixed-rate link, no Clause 37 autonegotiation.
            self.comb += self.align.eq(1)
            self.sync.eth_tx += [
                # Release RX reset between failed checks so valid code groups can return.
                self.restart.eq(checker_tick & checker_error),
                If(checker_tick,
                    self.link_up.eq(~checker_error),
                ),
            ]

        if with_csr:
            self.add_csr()

    def add_csr(self, sys_clk_freq=None):
        if sys_clk_freq is None:
            sys_clk_freq = self.sys_clk_freq
        if sys_clk_freq is None:
            sys_clk_freq = getattr(LiteXContext.top, "sys_clk_freq", None)
        if sys_clk_freq is None or int(sys_clk_freq) <= 0:
            raise ValueError("A positive sys_clk_freq is required for PCS CSRs.")

        self.status = CSRStatus(fields=[
            CSRField("link_up",    size=1,  offset=0,  description="Link is up."),
            CSRField("is_sgmii",   size=1,  offset=1,  description="SGMII in-use."),
            CSRField("config_reg", size=16, offset=16, description="Link partner ability register."),
        ])

        self.lp_abi_csr = BusSynchronizer(16, "eth_rx", "sys")

        self.ev      = EventManager()
        self.ev.link = EventSourceProcess(edge="any")
        self.ev.finalize()

        self.comb += [
            self.lp_abi_csr.i.eq(self.lp_abi.i),
            self.status.fields.config_reg.eq(self.lp_abi_csr.o)
        ]

        # The PCS status originates in eth_tx. Both software and the event FSM consume
        # synchronized system-domain copies; the link-partner word uses its bus handshake.
        link_up_tx  = Signal()
        is_sgmii_tx = Signal()
        self.sync.eth_tx += [
            link_up_tx.eq(self.link_up),
            is_sgmii_tx.eq(self.is_sgmii),
        ]
        self.specials += [
            MultiReg(link_up_tx,  self.status.fields.link_up),
            MultiReg(is_sgmii_tx, self.status.fields.is_sgmii),
        ]

        self.link_up_timer = link_up_timer = WaitTimer(int(sys_clk_freq))

        self.csr_fsm = fsm = FSM()
        fsm.act("DOWN",
            If(self.status.fields.link_up,
                NextState("UP")
            )
        )
        fsm.act("UP",
            link_up_timer.wait.eq(1),
            self.ev.link.trigger.eq(link_up_timer.done),
            If(~self.status.fields.link_up,
                NextState("DOWN"),
            )
        )
