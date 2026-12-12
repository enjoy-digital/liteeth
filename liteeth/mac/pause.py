# This file is part of LiteEth.
# SPDX-License-Identifier: BSD-2-Clause

from migen import *
from litex.gen import *
from litex.soc.interconnect import stream
from liteeth.common import eth_mac_description, eth_phy_description
from liteeth.mac.crc import LiteEthMACCRCEngine


def pause_command_description():
    return stream.EndpointDescription([("quanta", 16), ("destination", 48)])


class LiteEthMACPause(LiteXModule):
    """MAC-side PAUSE reception, quanta timer and pressure command generation.

    Commands cross independently to the PHY-side frame gate, so locally
    generated PAUSE/resume can bypass an ordinary TX queue stopped by PAUSE.
    """
    def __init__(self, mac_address, clk_freq, line_rate=1e9, dw=32):
        if line_rate not in (1e9, 10e9):
            raise ValueError("PAUSE supports fixed 1 Gb/s or 10 Gb/s links")
        if dw not in (32, 64):
            raise ValueError("PAUSE requires a 32-bit or 64-bit MAC")
        quantum_rate = int(line_rate)//512
        if clk_freq < quantum_rate:
            raise ValueError("PAUSE timer requires at least one clock per quantum")
        payload_words = (46 + dw//8 - 1)//(dw//8)
        self.sink = sink = stream.Endpoint(eth_mac_description(dw))
        self.source = source = stream.Endpoint(eth_mac_description(dw))
        self.control_sink = rx = stream.Endpoint(eth_mac_description(dw))
        self.command_source = command = stream.Endpoint(pause_command_description())
        self.request = Signal()
        self.destination = Signal(48, reset=0x0180c2000001)
        self.quanta = Signal(16, reset=4096)
        self.remote_active = Signal()
        self.tx_frames = Signal(32) # Commands accepted by the CDC, not wire completions.
        self.rx_frames = Signal(32)
        self.tx_resumes = Signal(32)
        self.rx_resumes = Signal(32)
        receiving = Signal()
        received_words = Signal(max=payload_words + 1)
        saved_valid = Signal()
        saved_quanta = Signal(16)
        error = Signal()
        prefix_valid = Signal()
        received_quanta = Signal(16)
        received = Signal()
        timer = Signal(16)
        phase = Signal(max=int(clk_freq))
        advance = Signal(max=int(clk_freq) + quantum_rate + 1)
        opcode_valid = (rx.data[:16] == 0x0100) & (rx.ethernet_type == 0x8808)
        self.comb += [
            rx.ready.eq(1),
            prefix_valid.eq(Mux(receiving, saved_valid, opcode_valid)),
            received_quanta.eq(Mux(receiving, saved_quanta, Cat(rx.data[24:32], rx.data[16:24]))),
            received.eq(rx.valid & rx.last & receiving & (received_words >= payload_words - 1) & prefix_valid & ~error & (rx.error == 0) &
                ((rx.target_mac == 0x0180c2000001) | (rx.target_mac == mac_address))),
            self.remote_active.eq(timer != 0), advance.eq(phase + quantum_rate),
        ]
        self.sync += [
            If(rx.valid,
                If(~receiving,
                    saved_valid.eq(opcode_valid),
                    received_words.eq(1),
                    saved_quanta.eq(Cat(rx.data[24:32], rx.data[16:24])),
                ),
                If(receiving & (received_words < payload_words), received_words.eq(received_words + 1)),
                receiving.eq(~rx.last), error.eq(error | (rx.error != 0)),
                If(rx.last, error.eq(0), received_words.eq(0)),
            ),
            If(timer != 0,
                If(advance >= int(clk_freq),
                    phase.eq(advance - int(clk_freq)), timer.eq(timer - 1),
                ).Else(phase.eq(advance)),
            ).Else(phase.eq(0)),
            If(received,
                timer.eq(received_quanta), phase.eq(0),
                self.rx_frames.eq(self.rx_frames + 1),
                If(received_quanta == 0, self.rx_resumes.eq(self.rx_resumes + 1)),
            ),
        ]
        # Suppress new ordinary MAC packets early as well as at the wire gate.
        self.fsm = fsm = FSM(reset_state="IDLE")
        fsm.act("IDLE", If(~self.remote_active & sink.valid, NextState("FRAME")))
        fsm.act("FRAME",
            sink.connect(source),
            If(source.valid & source.ready & source.last, NextState("IDLE")),
        )
        # Refresh at 1 ms for 1 Gb/s, 100 us for 10 Gb/s. The default
        # 4096-quanta lease lasts over twice this interval at either rate.
        refresh_cycles = max(1, int(clk_freq*1e6/line_rate))
        refresh = Signal(max=refresh_cycles)
        previous = Signal()
        pending = Signal()
        generation = Signal()
        tx_generation = Signal()
        tx_quanta = Signal(16)
        tx_destination = Signal(48)
        event = Signal()
        self.comb += event.eq((self.request != previous) | (self.request & (refresh == 0)))
        self.sync += [
            previous.eq(self.request),
            If(~self.request, refresh.eq(0)).Elif(refresh == 0,
                refresh.eq(refresh_cycles - 1),
            ).Else(refresh.eq(refresh - 1)),
        ]
        self.command_fsm = commands = FSM(reset_state="IDLE")
        commands.act("IDLE",
            If(pending,
                NextValue(tx_quanta, Mux(self.request, self.quanta, 0)),
                NextValue(tx_destination, self.destination),
                NextValue(tx_generation, generation), NextState("SEND"),
            ),
        )
        commands.act("SEND",
            command.valid.eq(1), command.first.eq(1), command.last.eq(1),
            command.quanta.eq(tx_quanta), command.destination.eq(tx_destination),
            If(command.ready,
                NextValue(self.tx_frames, self.tx_frames + 1),
                If(tx_quanta == 0, NextValue(self.tx_resumes, self.tx_resumes + 1)),
                NextState("IDLE"),
            ),
        )
        self.sync += [
            If(command.valid & command.ready & (generation == tx_generation), pending.eq(0)),
            If(event, pending.eq(1), generation.eq(~generation)),
        ]


class LiteEthMACPausePHY(LiteXModule):
    """Frame gate and priority control source after the ordinary TX packet FIFO.

    Place before IFG insertion. A received PAUSE stops queued ordinary frames
    at the actual wire boundary. Control frames carry their own preamble/FCS
    and bypass that queue, including while the ordinary transmitter is paused.
    """
    def __init__(self, mac_address, dw=8):
        if dw not in (8, 64):
            raise ValueError("PAUSE wire datapath must be 8 or 64 bits")
        self.sink = sink = stream.Endpoint(eth_phy_description(dw))
        self.source = source = stream.Endpoint(eth_phy_description(dw))
        self.control_sink = control = stream.Endpoint(pause_command_description())
        self.remote_active = Signal()
        self.tx_frames = Signal(32)
        self.tx_resumes = Signal(32)
        lanes = dw//8
        beats = 72//lanes
        index = Signal(max=beats)
        quanta = Signal(16)
        destination = Signal(48)
        crc = Signal(32, reset=0xffffffff)

        # Generate one full PHY word per cycle. CRC covers the 60-byte body,
        # excluding preamble and FCS. At 64 bits the final word contains four
        # padding bytes and four FCS bytes, using the CRC after those padding
        # bytes in the same cycle. Control frames need no serial staging FIFO.
        body = []
        for lane in range(lanes):
            byte = Signal(8)
            body.append(byte)
            octets = {i: 0x55 for i in range(7)}
            octets[7] = 0xd5
            for i in range(6):
                octets[8+i] = destination[(5-i)*8:(6-i)*8]
                octets[14+i] = (mac_address >> ((5-i)*8)) & 255
            octets.update({20: 0x88, 21: 0x08, 22: 0, 23: 1,
                           24: quanta[8:], 25: quanta[:8]})
            cases = {offset//lanes: byte.eq(value) for offset, value in octets.items()
                     if offset % lanes == lane}
            self.comb += [byte.eq(0), Case(index, cases)]

        # Use the existing parallel CRC engine at the PHY width instead of
        # cascading byte-wide engines on the 10 GbE critical path.
        self.crc_engine = engine = LiteEthMACCRCEngine(dw, 32, 0x04c11db7)
        self.comb += [engine.data.eq(Cat(*body)), engine.crc_prev.eq(crc[::-1])]
        crc_next = engine.crc_next[::-1]
        fcs = crc
        if dw == 64:
            self.tail_crc_engine = tail = LiteEthMACCRCEngine(32, 32, 0x04c11db7)
            self.comb += [tail.data.eq(Cat(*body[:4])), tail.crc_prev.eq(crc[::-1])]
            crc_next = Mux(index == beats - 1, tail.crc_next[::-1], crc_next)
            fcs = crc_next
        for lane, byte in enumerate(body):
            # On the byte-wide path the FCS uses the saved CRC. On the wide
            # path crc_next also includes the four padding bytes of this beat.
            cases = {offset//lanes: source.data[lane*8:(lane+1)*8].eq(
                        fcs[(offset-68)*8:(offset-67)*8] ^ 255)
                     for offset in range(68, 72) if offset % lanes == lane}
            self.comb += [source.data[lane*8:(lane+1)*8].eq(byte), Case(index, cases)]
        self.fsm = fsm = FSM(reset_state="IDLE")
        fsm.act("IDLE",
            If(control.valid,
                control.ready.eq(1), NextValue(quanta, control.quanta),
                NextValue(destination, control.destination), NextValue(index, 0),
                NextValue(crc, 0xffffffff), NextState("PAUSE"),
            ).Elif(~self.remote_active & sink.valid, NextState("FRAME")),
        )
        fsm.act("FRAME",
            sink.connect(source),
            If(source.valid & source.ready & source.last, NextState("IDLE")),
        )
        fsm.act("PAUSE",
            source.valid.eq(1), source.first.eq(index == 0), source.last.eq(index == beats - 1),
            source.be.eq((1 << lanes) - 1),
            If(source.ready,
                If((index >= 8//lanes) & (index <= 67//lanes), NextValue(crc, crc_next)),
                NextValue(index, index + 1),
                If(source.last,
                    NextValue(self.tx_frames, self.tx_frames + 1),
                    If(quanta == 0, NextValue(self.tx_resumes, self.tx_resumes + 1)),
                    NextState("IDLE"),
                ),
            ),
        )
