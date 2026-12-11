#
# This file is part of LiteEth.
#
# Copyright (c) 2026 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

"""RoCEv2 streamer: data streams as RDMA SEND messages over UDP (port 4791).

A lightweight alternative to a full RoCEv2 core: no connection manager and no memory regions. The
queue pairs are static: the host creates its queue pairs with the verbs, moves them to RTR/RTS by
hand with the queue pair number of this core as destination, and gives its own numbers through
the signals (or CSRs) of the core.

- TX: the stream is cut in SEND messages (one per ``last``) of Unreliable Connection packets. The
  host adapter writes each message in a posted receive buffer. A lost packet loses its message,
  the next message is received again: there is nothing to retransmit.
- RX: SEND messages from the host are given as a stream. In ``uc`` mode a lost packet drops the
  rest of its message. In ``rc`` mode (Reliable Connection) the core is a responder: it
  acknowledges, asks the retransmission of what is missing and, with ``room`` low, makes the
  host adapter wait (RNR NAK): the stream is lossless and paced by the hardware.

The ICRC is generated on the packets sent. It is not checked on the packets received: the frame
check sequence of the MAC covers them on the link.
"""

from math import ceil

from litex.gen import *

from litex.soc.interconnect        import stream
from litex.soc.interconnect.packet import Arbiter, Depacketizer, PacketFIFO, Packetizer

from liteeth.common  import *
from liteeth.mac.crc import LiteEthMACCRC32

# Helpers ------------------------------------------------------------------------------------------

def _be_bytes(value, n):
    """List of the n bytes of value, in network order."""
    return [value[8*(n - 1 - i):8*(n - i)] for i in range(n)]

# RoCEv2 Packet TX ---------------------------------------------------------------------------------

class LiteEthRoCEv2PacketTX(LiteXModule):
    """RoCEv2 Packet TX.

    Builds the UDP payload of a RoCEv2 packet: Base Transport Header, payload and ICRC.

    The ICRC is the CRC32 of the Ethernet FCS, on the packet from its IP header with the fields
    that routers change replaced by ones (Annex A17 of the InfiniBand specification) and 8 bytes
    of ones in front. The IP and UDP headers are the ones LiteEth generates: they are rebuilt here
    from ``local_ip_address``, ``udp_src_port`` and the parameters of the packet.

    The payload is a multiple of 4 bytes (padding is done by the user of the module).
    """
    def __init__(self, local_ip_address, udp_src_port=0xc000, data_width=64):
        assert data_width in [32, 64]
        self.sink   = sink   = stream.Endpoint(eth_rocev2_user_description(data_width))
        self.source = source = stream.Endpoint(eth_udp_user_description(data_width))

        # # #

        if isinstance(local_ip_address, str):
            local_ip_address = convert_ip(local_ip_address)
        bytes_per_word = data_width//8
        full_be        = (1 << bytes_per_word) - 1
        half_be        = 0xf

        # Parameters of the current packet, held until its last word has left.
        params = stream.Endpoint(eth_rocev2_user_description(data_width))
        param_names = [name for name, _ in sink.description.param_layout]

        # Payload + ICRC, with the BTH fields and the UDP parameters of the packet.
        icrc_description = stream.EndpointDescription(
            payload_layout = [("data", data_width), ("be", bytes_per_word)],
            param_layout   = rocev2_bth_header.get_layout() + [("ip_address", 32), ("length", 16)],
        )
        icrc = stream.Endpoint(icrc_description)
        bth  = Signal(8*rocev2_bth_length)
        self.comb += [
            icrc.opcode.eq(params.opcode),
            icrc.se.eq(0),
            icrc.migreq.eq(1), # 0 is dropped without a word by the adapters (seen on a ConnectX-4 Lx).
            icrc.pad.eq(params.pad),
            icrc.pkey.eq(0xffff),
            icrc.dest_qp.eq(params.dest_qp),
            icrc.ack_req.eq(params.ack_req),
            icrc.psn.eq(params.psn),
            icrc.ip_address.eq(params.ip_address),
            rocev2_bth_header.encode(icrc, bth),
        ]

        # ICRC Prefix.
        # ------------
        # 8 bytes of ones, IP header, UDP header and BTH: 48 bytes, a whole number of words.
        udp_payload_length = Signal(16)
        udp_length         = Signal(16)
        ip_length          = Signal(16)
        self.comb += [
            udp_payload_length.eq(rocev2_bth_length + params.length + rocev2_icrc_length),
            udp_length.eq(udp_header_length + udp_payload_length),
            ip_length.eq(ipv4_header_length + udp_length),
        ]
        ones = lambda n: [C(0xff, 8) for _ in range(n)]
        prefix_bytes  = ones(8)
        # IP: version/IHL, TOS (masked), total length, identification, flags/offset, TTL (masked),
        # protocol, checksum (masked), addresses.
        prefix_bytes += [C(0x45, 8)] + ones(1) + _be_bytes(ip_length, 2)
        prefix_bytes += [C(0x00, 8)]*2 + _be_bytes(C(ipv4_df_flag, 16), 2)
        prefix_bytes += ones(1) + [C(udp_protocol, 8)] + ones(2)
        prefix_bytes += _be_bytes(C(local_ip_address, 32), 4)
        prefix_bytes += _be_bytes(params.ip_address, 4)
        # UDP: ports, length, checksum (masked).
        prefix_bytes += _be_bytes(C(udp_src_port, 16), 2)
        prefix_bytes += _be_bytes(C(rocev2_udp_port, 16), 2)
        prefix_bytes += _be_bytes(udp_length, 2) + ones(2)
        # BTH, with its reserved byte (FECN/BECN in RoCEv2) masked.
        bth_bytes     = [bth[8*i:8*(i + 1)] for i in range(rocev2_bth_length)]
        bth_bytes[4]  = C(0xff, 8)
        prefix_bytes += bth_bytes
        prefix       = Signal(8*len(prefix_bytes))
        prefix_words = len(prefix_bytes)//bytes_per_word
        assert len(prefix_bytes) % bytes_per_word == 0
        self.comb += prefix.eq(Cat(*prefix_bytes))

        # ICRC Generator/Inserter.
        # ------------------------
        self.crc = crc = LiteEthMACCRC32(data_width)
        count      = Signal(max=prefix_words)
        crc_packet = Signal(32, reset_less=True)
        self.comb += [
            icrc.be.eq(full_be),
            icrc.length.eq(udp_payload_length),
        ]

        self.fsm = fsm = FSM(reset_state="IDLE")
        fsm.act("IDLE",
            crc.reset.eq(1),
            NextValue(count, 0),
            If(sink.valid,
                [NextValue(getattr(params, name), getattr(sink, name)) for name in param_names],
                NextState("PREFIX"),
            )
        )
        fsm.act("PREFIX",
            crc.ce.eq(1),
            Case(count, {
                i : crc.data.eq(prefix[i*data_width:(i + 1)*data_width])
                for i in range(prefix_words)
            }),
            NextValue(count, count + 1),
            If(count == (prefix_words - 1),
                NextState("COPY"),
            )
        )
        copy_last = Signal() # ICRC in the free half of the last word (64-bit).
        if data_width == 64:
            self.comb += copy_last.eq(sink.last & ~sink.be[4])
        fsm.act("COPY",
            crc.data.eq(sink.data),
            crc.be.eq(sink.be),
            crc.ce.eq(sink.valid & icrc.ready),
            icrc.valid.eq(sink.valid),
            sink.ready.eq(icrc.ready),
            icrc.data.eq(sink.data),
            If(copy_last,
                icrc.data.eq(Cat(sink.data[:32], crc.value)),
                icrc.last.eq(1),
            ),
            If(sink.valid & sink.last & icrc.ready,
                If(copy_last,
                    NextState("IDLE"),
                ).Else(
                    NextValue(crc_packet, crc.value),
                    NextState("ICRC"),
                )
            )
        )
        fsm.act("ICRC",
            icrc.valid.eq(1),
            icrc.last.eq(1),
            icrc.data.eq(crc_packet),
            icrc.be.eq(half_be),
            If(icrc.ready,
                NextState("IDLE"),
            )
        )

        # BTH Packetizer.
        # ---------------
        # Registered on both sides: the ICRC and the header insertion are not on the paths of the
        # UDP port.
        self.icrc_buffer = icrc_buffer = stream.Buffer(icrc_description)
        self.packetizer  = packetizer  = Packetizer(
            sink_description   = eth_rocev2_bth_description(data_width),
            source_description = eth_udp_user_description(data_width),
            header             = rocev2_bth_header,
        )
        self.buffer = buffer = stream.Buffer(eth_udp_user_description(data_width))
        self.comb += [
            icrc.connect(icrc_buffer.sink),
            icrc_buffer.source.connect(packetizer.sink, omit={"ip_address", "length"}),
        ]

        # UDP Parameters.
        # ---------------
        # The Packetizer can still be sending the last word of a packet when the next one is at
        # its input: hold the parameters from the first word presented to the last.
        udp        = buffer.sink
        active     = Signal()
        length     = Signal(16)
        ip_address = Signal(32)
        self.sync += If(udp.valid,
            If(~active,
                length.eq(icrc_buffer.source.length),
                ip_address.eq(icrc_buffer.source.ip_address),
                active.eq(1),
            ),
            If(udp.ready & udp.last, active.eq(0)),
        )
        self.comb += [
            packetizer.source.connect(udp, keep={"valid", "ready", "last", "data", "be"}),
            udp.src_port.eq(udp_src_port),
            udp.dst_port.eq(rocev2_udp_port),
            udp.length.eq(Mux(active, length, icrc_buffer.source.length)),
            udp.ip_address.eq(Mux(active, ip_address, icrc_buffer.source.ip_address)),
            buffer.source.connect(source),
        ]

# Stream to RoCEv2 TX ------------------------------------------------------------------------------

class LiteEthStream2RoCEv2TX(LiteXModule):
    """Stream to RoCEv2 TX.

    Cuts a data stream in SEND messages for an Unreliable Connection queue pair of the host:

    - A message ends on ``sink.last``, or after ``max_message_length`` bytes when set (a stream
      without ``last`` must set it: the host adapter needs the end of the messages).
    - A message is sent as packets of ``pmtu`` bytes of payload (the path MTU of the queue pair:
      256, 512, 1024, 2048 or 4096), the last one shorter.

    A packet is sent once it is complete in the FIFO: ``fifo_depth`` (in words) holds at least one
    packet. With ``with_be``, ``sink.be`` gives the valid bytes of the last word of a message.

    ``enable`` starts and stops the packets on a packet boundary. While it is low the stream is
    dropped, with what the FIFO holds, and the packet sequence number is loaded from ``psn``: the
    first message sent after ``enable`` starts with the first word given after it.
    """
    def __init__(self, data_width=64, pmtu=1024, fifo_depth=None, max_message_length=None,
        with_be = False,
    ):
        assert data_width in [32, 64]
        assert pmtu in [256, 512, 1024, 2048, 4096]
        self.sink   = sink   = stream.Endpoint(eth_tty_tx_description(data_width, with_be=with_be))
        self.source = source = stream.Endpoint(eth_rocev2_user_description(data_width))

        self.enable     = Signal()   # Enable.
        self.ip_address = Signal(32) # IP address of the host.
        self.dest_qp    = Signal(24) # Queue pair number of the host.
        self.psn        = Signal(24) # First packet sequence number.

        self.packets    = Signal(32) # Packets sent.

        # # #

        bytes_per_word = data_width//8
        full_be        = (1 << bytes_per_word) - 1
        packet_words   = pmtu//bytes_per_word
        if fifo_depth is None:
            fifo_depth = 2*packet_words
        assert fifo_depth >= packet_words
        message_words = None
        if max_message_length is not None:
            message_words = max_message_length//bytes_per_word
            assert message_words >= 1

        # Disabled, and no packet on its way out: nothing is kept for the next enable.
        active = Signal()
        flush  = Signal()
        self.comb += flush.eq(~self.enable & ~active)

        # Packet/Message Split.
        # ---------------------
        packet_count  = Signal(max=packet_words)
        packet_full   = Signal()
        packet_last   = Signal()
        message_full  = Signal()
        message_last  = Signal()
        self.comb += [
            packet_full.eq(packet_count == (packet_words - 1)),
            message_last.eq(sink.last | message_full),
            packet_last.eq(message_last | packet_full),
        ]
        if message_words is not None:
            message_count = Signal(max=max(message_words, 2))
            self.comb += message_full.eq(message_count == (message_words - 1))
            self.sync += If(flush,
                message_count.eq(0),
            ).Elif(sink.valid & sink.ready,
                message_count.eq(message_count + 1),
                If(message_last, message_count.eq(0)),
            )
        self.sync += If(flush,
            packet_count.eq(0),
        ).Elif(sink.valid & sink.ready,
            packet_count.eq(packet_count + 1),
            If(packet_last, packet_count.eq(0)),
        )

        # Padding of the last word of a message to a multiple of 4 bytes.
        sink_bytes = Signal(max=bytes_per_word + 1)
        sink_pad   = Signal(2)
        sink_data  = Signal(data_width)
        sink_be    = Signal(bytes_per_word)
        if with_be:
            cases = {}
            for n in range(1, bytes_per_word + 1):
                padded = 4*ceil(n/4)
                cases[(1 << n) - 1] = [
                    sink_bytes.eq(padded),
                    sink_pad.eq(padded - n),
                    sink_data.eq(sink.data & ((1 << 8*n) - 1)),
                    sink_be.eq((1 << padded) - 1),
                ]
            cases["default"] = cases[full_be]
            self.comb += If(sink.last,
                Case(sink.be, cases)
            ).Else(
                cases[full_be]
            )
        else:
            self.comb += [
                sink_bytes.eq(bytes_per_word),
                sink_data.eq(sink.data),
                sink_be.eq(full_be),
            ]

        # Packet FIFO.
        # ------------
        self.fifo = fifo = ResetInserter()(PacketFIFO(
            layout = stream.EndpointDescription(
                payload_layout = [("data", data_width), ("be", bytes_per_word)],
                param_layout   = [("length", 16), ("pad", 2), ("message_last", 1)],
            ),
            payload_depth = fifo_depth,
            param_depth   = max(fifo_depth//8, 2),
            buffered      = True,
        ))
        self.comb += [
            fifo.reset.eq(flush),
            fifo.sink.valid.eq(sink.valid & ~flush),
            sink.ready.eq(fifo.sink.ready | flush),
            fifo.sink.last.eq(packet_last),
            fifo.sink.data.eq(sink_data),
            fifo.sink.be.eq(sink_be),
            fifo.sink.length.eq(packet_count*bytes_per_word + sink_bytes),
            fifo.sink.pad.eq(sink_pad),
            fifo.sink.message_last.eq(message_last),
        ]

        # Packets.
        # --------
        message_first = Signal(reset=1)
        psn           = Signal(24)
        op            = Signal(5)
        self.comb += [
            Case(Cat(fifo.source.message_last, message_first), {
                0b00 : op.eq(rocev2_op_send_middle),
                0b01 : op.eq(rocev2_op_send_last),
                0b10 : op.eq(rocev2_op_send_first),
                0b11 : op.eq(rocev2_op_send_only),
            }),
            source.valid.eq(fifo.source.valid & (self.enable | active)),
            fifo.source.ready.eq(source.ready & (self.enable | active)),
            source.last.eq(fifo.source.last),
            source.data.eq(fifo.source.data),
            source.be.eq(fifo.source.be),
            source.opcode.eq(Cat(op, C(rocev2_transport_uc, 3))),
            source.pad.eq(fifo.source.pad),
            source.ack_req.eq(0),
            source.dest_qp.eq(self.dest_qp),
            source.psn.eq(psn),
            source.ip_address.eq(self.ip_address),
            source.length.eq(fifo.source.length),
        ]
        self.sync += [
            If(source.valid,
                active.eq(1),
            ),
            If(source.valid & source.ready & source.last,
                active.eq(0),
                message_first.eq(fifo.source.message_last),
                psn.eq(psn + 1),
                self.packets.eq(self.packets + 1),
            ),
            If(flush,
                message_first.eq(1),
                psn.eq(self.psn),
            ),
        ]

# RoCEv2 to Stream RX ------------------------------------------------------------------------------

class LiteEthRoCEv2StreamRX(LiteXModule):
    """RoCEv2 to Stream RX.

    Gives the SEND messages sent to the queue pair ``qp`` as a data stream: ``source.first`` on
    the first word of a message, ``source.last`` on the last one.

    ``mode``:

    - ``uc``: Unreliable Connection. A packet out of sequence, or that arrives with ``room`` low,
      is dropped with the rest of its message (the words already given stay given, without
      ``last``); the next message starts with ``first``.
    - ``rc``: Reliable Connection, responder side. Packets are taken in sequence only and
      acknowledged on ``ack_source`` (to arbitrate with the packets of the TX): ACK, NAK on a
      missing packet, and RNR NAK when a packet arrives with ``room`` low.

    ``room`` high means that a whole packet (the path MTU) can be taken by ``source``: it is
    sampled at the start of each packet, and keeps a slow ``source`` from stalling the UDP port.

    While ``enable`` is low the packets are dropped and, in ``rc`` mode, the expected packet
    sequence number is loaded from ``psn``.
    """
    def __init__(self, data_width=64, mode="uc", with_be=False):
        assert data_width in [32, 64]
        assert mode in ["uc", "rc"]
        source_layout = [("data", data_width)]
        if with_be:
            source_layout += [("be", data_width//8)]
        self.sink       = sink       = stream.Endpoint(eth_udp_user_description(data_width))
        self.source     = source     = stream.Endpoint(source_layout)
        self.ack_source = ack_source = stream.Endpoint(eth_rocev2_user_description(data_width))

        self.enable     = Signal()         # Enable.
        self.qp         = Signal(24)       # Queue pair number of the core.
        self.psn        = Signal(24)       # First packet sequence number expected (rc).
        self.room       = Signal(reset=1)  # Room for a packet.
        self.ip_address = Signal(32)       # IP address of the host (rc, for the ACKs).
        self.dest_qp    = Signal(24)       # Queue pair number of the host (rc, for the ACKs).
        self.rnr_timer  = Signal(5, reset=1) # RNR NAK timer code (rc), 1: 0.01ms.

        self.packets    = Signal(32)       # Packets taken.
        self.psn_errors = Signal(32)       # Packets dropped: out of sequence.
        self.no_room    = Signal(32)       # Packets dropped: no room (rc: RNR NAK).

        # # #

        bytes_per_word = data_width//8
        full_be        = (1 << bytes_per_word) - 1
        transport      = {"uc": rocev2_transport_uc, "rc": rocev2_transport_rc}[mode]

        # BTH Depacketizer.
        # -----------------
        self.depacketizer = depacketizer = Depacketizer(
            sink_description   = eth_udp_user_description(data_width),
            source_description = eth_rocev2_bth_description(data_width),
            header             = rocev2_bth_header,
        )
        # Registered: the fields of the header are not on the paths of the UDP port.
        self.bth_buffer = bth_buffer = stream.Buffer(eth_rocev2_bth_description(data_width))
        self.comb += [
            sink.connect(depacketizer.sink),
            depacketizer.source.connect(bth_buffer.sink),
        ]
        bth = bth_buffer.source

        # Packet Filter.
        # --------------
        # The decision is taken when the first word of a packet is presented, and kept until its
        # last word.
        op       = bth.opcode[:5]
        is_first = Signal()
        is_last  = Signal()
        is_only  = Signal()
        valid    = Signal() # Packet for this queue pair.
        self.comb += [
            is_first.eq(op == rocev2_op_send_first),
            is_last.eq( op == rocev2_op_send_last),
            is_only.eq( op == rocev2_op_send_only),
            valid.eq(
                self.enable &
                (bth.opcode[5:] == transport) &
                (is_first | (op == rocev2_op_send_middle) | is_last | is_only) &
                (bth.dest_qp == self.qp)
            ),
        ]

        epsn       = Signal(24) # Expected PSN.
        psn_delta  = Signal(24)
        in_seq     = Signal()
        in_message = Signal()
        accept_new = Signal()
        self.comb += [
            psn_delta.eq(bth.psn - epsn),
            in_seq.eq(psn_delta == 0),
        ]

        decided = Signal()
        decide  = Signal()
        accept  = Signal()
        started = Signal() # First word of the packet taken.
        params  = stream.Endpoint([("accept", 1), ("message_first", 1), ("message_last", 1), ("pad", 2)])
        self.comb += decide.eq(bth.valid & ~decided)
        self.sync += [
            If(decide,
                decided.eq(1),
                params.accept.eq(accept_new),
                params.message_first.eq(is_first | is_only),
                params.message_last.eq(is_last | is_only),
                params.pad.eq(bth.pad),
            ),
            If(bth.valid & bth.ready,
                started.eq(1),
                If(bth.last,
                    decided.eq(0),
                    started.eq(0),
                ),
            ),
        ]
        message_first = Signal()
        message_last  = Signal()
        pad           = Signal(2)
        self.comb += If(decided,
            accept.eq(params.accept),
            message_first.eq(params.message_first & ~started), # First word only.
            message_last.eq(params.message_last),
            pad.eq(params.pad),
        ).Else(
            accept.eq(accept_new),
            message_first.eq(is_first | is_only),
            message_last.eq(is_last | is_only),
            pad.eq(bth.pad),
        )

        # ACK/NAK request (rc).
        ack_set      = Signal()
        ack_syndrome = Signal(8)
        ack_psn      = Signal(24)
        ack_msn      = Signal(24)

        if mode == "uc":
            # A message starts on First/Only, whatever its PSN; it goes on with the expected PSN.
            in_order = Signal()
            self.comb += [
                in_order.eq(is_first | is_only | (in_message & in_seq)),
                accept_new.eq(valid & in_order & self.room),
            ]
            self.sync += If(decide & valid,
                If(accept_new,
                    epsn.eq(bth.psn + 1),
                    in_message.eq(~(is_last | is_only)),
                    self.packets.eq(self.packets + 1),
                ).Elif(in_order,
                    in_message.eq(0),
                    self.no_room.eq(self.no_room + 1),
                ).Else(
                    in_message.eq(0),
                    self.psn_errors.eq(self.psn_errors + 1),
                )
            )
        else:
            msn      = Signal(24) # Messages completed.
            msn_next = Signal(24)
            nak_sent = Signal()   # One NAK until the expected packet arrives.
            self.comb += [
                accept_new.eq(valid & in_seq & self.room),
                msn_next.eq(msn + (is_last | is_only)),
                ack_psn.eq(epsn),
                ack_msn.eq(msn),
                If(decide & valid,
                    If(accept_new,
                        # ACK of this packet.
                        ack_set.eq(bth.ack_req | is_last | is_only),
                        ack_syndrome.eq(rocev2_aeth_ack),
                        ack_psn.eq(bth.psn),
                        ack_msn.eq(msn_next),
                    ).Elif(in_seq,
                        # No room: the host waits and sends the packet again.
                        ack_set.eq(1),
                        ack_syndrome.eq(rocev2_aeth_rnr_nak | self.rnr_timer),
                    ).Elif(~psn_delta[-1],
                        # Packet(s) missing: the host sends again from the expected PSN.
                        ack_set.eq(~nak_sent),
                        ack_syndrome.eq(rocev2_aeth_nak_sequence),
                    ).Else(
                        # Duplicate: ACK of the last packet taken.
                        ack_set.eq(1),
                        ack_syndrome.eq(rocev2_aeth_ack),
                        ack_psn.eq(epsn - 1),
                    )
                ),
            ]
            self.sync += [
                If(decide & valid,
                    If(accept_new,
                        epsn.eq(epsn + 1),
                        msn.eq(msn_next),
                        nak_sent.eq(0),
                        self.packets.eq(self.packets + 1),
                    ).Elif(in_seq,
                        nak_sent.eq(1),
                        self.no_room.eq(self.no_room + 1),
                    ).Elif(~psn_delta[-1],
                        nak_sent.eq(1),
                        self.psn_errors.eq(self.psn_errors + 1),
                    )
                ),
                If(~self.enable,
                    epsn.eq(self.psn),
                    msn.eq(0),
                    nak_sent.eq(0),
                ),
            ]

        # ACK/NAK Packets (rc).
        # ---------------------
        # One request waits: a newer one replaces it (ACKs are cumulative). The one presented
        # does not change until it is taken: its fields are read over several cycles.
        request      = Signal()
        request_psn  = Signal(24)
        request_aeth = Signal(32)
        ack_valid    = Signal()
        aeth         = Signal(32)
        self.sync += [
            If(ack_source.ready, ack_valid.eq(0)),
            If(request & (~ack_valid | ack_source.ready),
                request.eq(0),
                ack_valid.eq(1),
                ack_source.psn.eq(request_psn),
                aeth.eq(request_aeth),
            ),
            If(ack_set,
                request.eq(1),
                request_psn.eq(ack_psn),
                request_aeth.eq(Cat(ack_syndrome, *_be_bytes(ack_msn, 3))),
            ),
        ]
        self.comb += [
            ack_source.valid.eq(ack_valid),
            ack_source.last.eq(1),
            ack_source.data.eq(aeth),
            ack_source.be.eq(0xf),
            ack_source.opcode.eq(Cat(C(rocev2_op_acknowledge, 5), C(rocev2_transport_rc, 3))),
            ack_source.dest_qp.eq(self.dest_qp),
            ack_source.ip_address.eq(self.ip_address),
            ack_source.length.eq(rocev2_aeth_length),
        ]

        # ICRC Remover.
        # -------------
        # The payload and the ICRC are multiples of 4 bytes: the ICRC is the last word (32-bit),
        # or the last half word (64-bit), of the packet. A word is given once the next one is
        # known, to give the last word of the payload as last.
        word_layout = [
            ("data",          data_width),
            ("be",            bytes_per_word),
            ("message_first", 1),
            ("message_last",  1),
            ("pad",           2),
        ]
        self.buffer = buffer = stream.Buffer(word_layout)
        nxt = buffer.sink
        cur = buffer.source
        self.comb += [
            nxt.valid.eq(bth.valid & accept),
            bth.ready.eq(nxt.ready | ~accept),
            nxt.last.eq(bth.last),
            nxt.data.eq(bth.data),
            nxt.be.eq(bth.be),
            nxt.message_first.eq(message_first),
            nxt.message_last.eq(message_last),
            nxt.pad.eq(pad),
        ]
        icrc_only = lambda word: ~word.be[4] if data_width == 64 else 1 # Last word: ICRC only.
        packet_last = Signal()
        nbytes      = Signal(max=bytes_per_word + 1)
        self.comb += [
            source.data.eq(cur.data),
            If(cur.last,
                # Last word of the packet: ICRC, after 4 bytes of payload or alone.
                source.valid.eq(cur.valid & ~icrc_only(cur)),
                cur.ready.eq(source.ready | icrc_only(cur)),
                packet_last.eq(1),
                nbytes.eq(4),
                source.data.eq(cur.data[:32]),
            ).Else(
                source.valid.eq(cur.valid & nxt.valid),
                cur.ready.eq(source.ready & nxt.valid),
                packet_last.eq(nxt.last & icrc_only(nxt)),
                nbytes.eq(bytes_per_word),
            ),
            source.first.eq(cur.message_first),
            source.last.eq(packet_last & cur.message_last),
        ]
        if with_be:
            self.comb += [
                source.be.eq(full_be),
                If(packet_last,
                    Case(nbytes - Mux(cur.message_last, cur.pad, 0), {
                        n : source.be.eq((1 << n) - 1) for n in range(1, bytes_per_word + 1)
                    })
                )
            ]

# RoCEv2 Streamer ----------------------------------------------------------------------------------

class LiteEthRoCEv2Streamer(LiteXModule):
    """RoCEv2 Streamer.

    TX and RX streams over RoCEv2, on the port 4791 of the UDP crossbar of a LiteEth core.

    ``sink`` is sent to a queue pair of the host as Unreliable Connection SEND messages (see
    ``LiteEthStream2RoCEv2TX``); ``source`` gives the SEND messages received from the host, on an
    Unreliable Connection (``rx_mode="uc"``) or a Reliable Connection (``rx_mode="rc"``) queue
    pair (see ``LiteEthRoCEv2StreamRX``).
    """
    def __init__(self, udp, local_ip_address, data_width=64, pmtu=1024,
        tx_fifo_depth         = None,
        tx_max_message_length = None,
        rx_mode               = "uc",
        with_be               = False,
        with_csr              = False,
    ):
        # TX.
        self.tx = tx = LiteEthStream2RoCEv2TX(
            data_width         = data_width,
            pmtu               = pmtu,
            fifo_depth         = tx_fifo_depth,
            max_message_length = tx_max_message_length,
            with_be            = with_be,
        )

        # RX.
        self.rx = rx = LiteEthRoCEv2StreamRX(
            data_width = data_width,
            mode       = rx_mode,
            with_be    = with_be,
        )

        # Packets: TX messages and RX ACKs.
        self.packet_tx = packet_tx = LiteEthRoCEv2PacketTX(
            local_ip_address = local_ip_address,
            data_width       = data_width,
        )
        self.arbiter = Arbiter([tx.source, rx.ack_source], packet_tx.sink)
        self.pmtu    = pmtu

        # UDP Port.
        udp_port = udp.crossbar.get_port(rocev2_udp_port, dw=data_width)
        self.comb += [
            packet_tx.source.connect(udp_port.sink),
            udp_port.source.connect(rx.sink),
        ]

        self.sink, self.source = tx.sink, rx.source

        if with_csr:
            self.add_csr()

    def add_csr(self):
        tx, rx = self.tx, self.rx
        self._control = CSRStorage(fields=[
            CSRField("tx_enable", size=1, offset=0, description="Enable the TX packets."),
            CSRField("rx_enable", size=1, offset=1, description="Enable the RX packets."),
        ])
        self._ip_address    = CSRStorage(32, description="IP address of the host.")
        self._tx_dest_qp    = CSRStorage(24, description="TX: queue pair number of the host.")
        self._tx_psn        = CSRStorage(24, description="TX: first packet sequence number (loaded while disabled).")
        self._rx_qp         = CSRStorage(24, description="RX: queue pair number of the core.")
        self._rx_dest_qp    = CSRStorage(24, description="RX: queue pair number of the host, for the ACKs (Reliable Connection).")
        self._rx_psn        = CSRStorage(24, description="RX: first packet sequence number expected (Reliable Connection, loaded while disabled).")
        self._rx_rnr_timer  = CSRStorage(5,  description="RX: RNR NAK timer code (Reliable Connection).", reset=1)
        self._tx_packets    = CSRStatus(32,  description="TX: packets sent.")
        self._rx_packets    = CSRStatus(32,  description="RX: packets taken.")
        self._rx_psn_errors = CSRStatus(32,  description="RX: packets dropped, out of sequence.")
        self._rx_no_room    = CSRStatus(32,  description="RX: packets dropped, no room (Reliable Connection: RNR NAK).")
        self._pmtu          = CSRStatus(16,  description="Path MTU: payload bytes of the packets (build parameter).")

        # # #

        self.comb += [
            tx.enable.eq(self._control.fields.tx_enable),
            tx.ip_address.eq(self._ip_address.storage),
            tx.dest_qp.eq(self._tx_dest_qp.storage),
            tx.psn.eq(self._tx_psn.storage),
            rx.enable.eq(self._control.fields.rx_enable),
            rx.qp.eq(self._rx_qp.storage),
            rx.psn.eq(self._rx_psn.storage),
            rx.ip_address.eq(self._ip_address.storage),
            rx.dest_qp.eq(self._rx_dest_qp.storage),
            rx.rnr_timer.eq(self._rx_rnr_timer.storage),
            self._tx_packets.status.eq(tx.packets),
            self._rx_packets.status.eq(rx.packets),
            self._rx_psn_errors.status.eq(rx.psn_errors),
            self._rx_no_room.status.eq(rx.no_room),
            self._pmtu.status.eq(self.pmtu),
        ]
