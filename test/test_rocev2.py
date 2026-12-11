#
# This file is part of LiteEth.
#
# Copyright (c) 2026 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

import random
import struct
import unittest
import zlib

from migen import *

from litex.gen import LiteXModule

from liteeth.common import *
from liteeth.core.ip import LiteEthIPTX
from liteeth.frontend.rocev2 import (
    LiteEthRoCEv2PacketTX,
    LiteEthStream2RoCEv2TX,
    LiteEthRoCEv2StreamRX,
)

try:
    from scapy.layers.inet   import IP, UDP
    from scapy.contrib.roce  import BTH, AETH
    from scapy.packet        import Raw
    from scapy.compat        import raw
    _have_scapy = True
except ImportError:
    _have_scapy = False

# Reference ----------------------------------------------------------------------------------------

LOCAL_IP = convert_ip("192.168.1.50")
HOST_IP  = convert_ip("192.168.1.100")
SRC_PORT = 4791

UC, RC = 0x20, 0x00
FIRST, MIDDLE, LAST, ONLY, ACK = 0x00, 0x01, 0x02, 0x04, 0x11

def bth(opcode, dest_qp, psn, pad=0, ack_req=0):
    return struct.pack("!BBHII", opcode, 0x40 | (pad << 4), 0xffff, dest_qp, (ack_req << 31) | psn)

def icrc(src_ip, dst_ip, src_port, body):
    """ICRC of a RoCEv2 packet from its BTH + payload (Annex A17, IPv4)."""
    udp_length = 8 + len(body) + 4
    ip   = struct.pack("!BBHHHBBHII", 0x45, 0xff, 20 + udp_length, 0, 0x4000, 0xff, 17, 0xffff, src_ip, dst_ip)
    udp  = struct.pack("!HHHH", src_port, 4791, udp_length, 0xffff)
    body = body[:4] + b"\xff" + body[5:]
    return struct.pack("<I", zlib.crc32(b"\xff"*8 + ip + udp + body))

def rocev2_packet(src_ip, dst_ip, opcode, dest_qp, psn, payload=b"", pad=0, ack_req=0, src_port=SRC_PORT):
    """UDP payload of a RoCEv2 packet."""
    body = bth(opcode, dest_qp, psn, pad, ack_req) + payload
    return body + icrc(src_ip, dst_ip, src_port, body)

def expected_packets(messages, dest_qp, psn, pmtu):
    """UDP payloads for a list of messages (bytes) sent as UC SENDs."""
    packets = []
    for message in messages:
        pad      = (-len(message)) % 4
        message  = message + bytes(pad)
        chunks   = [message[i:i + pmtu] for i in range(0, len(message), pmtu)]
        for i, chunk in enumerate(chunks):
            first, last = (i == 0), (i == len(chunks) - 1)
            op = {(1, 1): ONLY, (1, 0): FIRST, (0, 1): LAST, (0, 0): MIDDLE}[(first, last)]
            packets.append(rocev2_packet(LOCAL_IP, HOST_IP, UC | op, dest_qp, psn,
                payload = chunk,
                pad     = pad if last else 0,
            ))
            psn = (psn + 1) & 0xffffff
    return packets

# Stream helpers -----------------------------------------------------------------------------------

def words_of(data, bytes_per_word):
    """(data, be, last) words of a packet of bytes."""
    words = []
    for i in range(0, len(data), bytes_per_word):
        chunk = data[i:i + bytes_per_word]
        words.append((int.from_bytes(chunk, "little"), (1 << len(chunk)) - 1, i + bytes_per_word >= len(data)))
    return words

@passive
def stream_ready(endpoint, rate, prng):
    while True:
        yield endpoint.ready.eq(prng.random() < rate)
        yield

def stream_send(endpoint, packets, bytes_per_word, params=None, rate=1.0, prng=None, with_be=True):
    prng = prng or random.Random(0)
    for n, packet in enumerate(packets):
        for data, be, last in words_of(packet, bytes_per_word):
            while prng.random() >= rate:
                yield endpoint.valid.eq(0)
                yield
            yield endpoint.valid.eq(1)
            yield endpoint.data.eq(data)
            yield endpoint.last.eq(last)
            if with_be:
                yield endpoint.be.eq(be)
            if params is not None:
                for name, value in params[n].items():
                    yield getattr(endpoint, name).eq(value)
            yield
            while not (yield endpoint.ready):
                yield
        yield endpoint.valid.eq(0)

@passive
def stream_collect(endpoint, packets, bytes_per_word, param_names=(), with_be=True, with_first=False):
    """Collects the packets of an endpoint as dicts: data (bytes), params, first."""
    data, first = b"", None
    while True:
        if (yield endpoint.valid) and (yield endpoint.ready):
            be = (yield endpoint.be) if with_be else (1 << bytes_per_word) - 1
            word = (yield endpoint.data).to_bytes(bytes_per_word, "little")
            assert be in [(1 << n) - 1 for n in range(1, bytes_per_word + 1)], hex(be)
            if first is None:
                first  = (yield endpoint.first)
                params = {}
                for name in param_names:
                    params[name] = (yield getattr(endpoint, name))
            data += word[:bin(be).count("1")]
            if (yield endpoint.last):
                packets.append({"data": data, "params": params, "first": first})
                data, first = b"", None
        yield

def udp_params(packets):
    return [{"src_port": 49152, "dst_port": 4791, "ip_address": HOST_IP, "length": len(p)} for p in packets]

# TX -----------------------------------------------------------------------------------------------

class TXDUT(LiteXModule):
    def __init__(self, data_width, pmtu, with_be=True, max_message_length=None):
        self.tx = LiteEthStream2RoCEv2TX(
            data_width         = data_width,
            pmtu               = pmtu,
            with_be            = with_be,
            max_message_length = max_message_length,
        )
        self.packet_tx = LiteEthRoCEv2PacketTX(LOCAL_IP, udp_src_port=SRC_PORT, data_width=data_width)
        self.comb += self.tx.source.connect(self.packet_tx.sink)
        self.sink, self.source = self.tx.sink, self.packet_tx.source


class TestRoCEv2TX(unittest.TestCase):
    def tx_test(self, data_width, pmtu, lengths, sink_rate=1.0, source_rate=1.0, psn=0xfffffe, seed=0):
        prng     = random.Random(seed)
        dut      = TXDUT(data_width, pmtu)
        messages = [bytes(prng.getrandbits(8) for _ in range(n)) for n in lengths]
        dest_qp  = 0x123456
        received = []

        def control():
            yield dut.tx.ip_address.eq(HOST_IP)
            yield dut.tx.dest_qp.eq(dest_qp)
            yield dut.tx.psn.eq(psn)
            for _ in range(4):
                yield
            yield dut.tx.enable.eq(1)
            expected = expected_packets(messages, dest_qp, psn, pmtu)
            for _ in range(200 + int(40*sum(lengths)/(data_width//8)/min(sink_rate, source_rate))):
                if len(received) == len(expected):
                    break
                yield
            self.assertEqual(len(received), len(expected))
            for packet, reference in zip(received, expected):
                self.assertEqual(packet["data"], reference)
                self.assertEqual(packet["params"], {
                    "src_port"   : SRC_PORT,
                    "dst_port"   : 4791,
                    "ip_address" : HOST_IP,
                    "length"     : len(reference),
                })
            self.assertEqual((yield dut.tx.packets), len(expected))

        def delayed_send():
            # The stream is dropped while the core is disabled.
            for _ in range(8):
                yield
            yield from stream_send(dut.sink, messages, data_width//8, rate=sink_rate,
                prng=random.Random(seed + 1))

        run_simulation(dut, [
            control(),
            delayed_send(),
            stream_ready(dut.source, source_rate, random.Random(seed + 2)),
            stream_collect(dut.source, received, data_width//8,
                param_names=["src_port", "dst_port", "ip_address", "length"]),
        ])

    def test_tx_only_64(self):
        self.tx_test(64, 256, [8, 16, 64, 256])

    def test_tx_only_32(self):
        self.tx_test(32, 256, [4, 8, 64, 256])

    def test_tx_multi_packet_64(self):
        self.tx_test(64, 256, [264, 512, 8, 1024 + 16])

    def test_tx_multi_packet_32(self):
        self.tx_test(32, 256, [260, 512, 4, 1024 + 12])

    def test_tx_padding_64(self):
        self.tx_test(64, 256, list(range(1, 20)) + [253, 255, 257, 259, 515])

    def test_tx_padding_32(self):
        self.tx_test(32, 256, list(range(1, 12)) + [253, 255, 257, 259, 515])

    def test_tx_backpressure_64(self):
        for seed in range(2):
            self.tx_test(64, 256, [8, 300, 4, 256, 1, 515], sink_rate=0.6, source_rate=0.5, seed=seed)

    def test_tx_backpressure_32(self):
        for seed in range(2):
            self.tx_test(32, 256, [8, 300, 4, 256, 1, 515], sink_rate=0.6, source_rate=0.5, seed=seed)

    def test_tx_pmtu_1024(self):
        self.tx_test(64, 1024, [2048 + 8, 1024])

    def test_tx_max_message_length(self):
        # A stream without last: messages of max_message_length.
        data_width, pmtu = 64, 256
        dut      = TXDUT(data_width, pmtu, with_be=False, max_message_length=512)
        prng     = random.Random(3)
        data     = bytes(prng.getrandbits(8) for _ in range(4*512))
        received = []

        def feed():
            for _ in range(4):
                yield
            for word, _, _ in words_of(data, 8):
                yield dut.sink.valid.eq(1)
                yield dut.sink.data.eq(word)
                yield
                while not (yield dut.sink.ready):
                    yield
            yield dut.sink.valid.eq(0)

        def control():
            yield dut.tx.ip_address.eq(HOST_IP)
            yield dut.tx.dest_qp.eq(7)
            yield dut.tx.enable.eq(1)
            for _ in range(1024):
                yield
            expected = expected_packets([data[i:i + 512] for i in range(0, len(data), 512)], 7, 0, pmtu)
            self.assertEqual([p["data"] for p in received], expected)

        run_simulation(dut, [control(), feed(),
            stream_ready(dut.source, 1.0, random.Random(0)),
            stream_collect(dut.source, received, 8)])

    def test_tx_restart(self):
        # Disabled in the middle of a message, with a free-running stream (a counter, no last):
        # what was in the core is dropped, and the stream restarts on a whole message, on the
        # first sequence number, with the words given after the enable.
        data_width, pmtu, message = 64, 256, 512
        dut      = TXDUT(data_width, pmtu, with_be=False, max_message_length=message)
        received = []
        state    = {"word": 0, "packets": None, "word_at_enable": None}

        @passive
        def feed():
            yield dut.sink.valid.eq(1)
            while True:
                yield dut.sink.data.eq(state["word"])
                yield
                if (yield dut.sink.ready):
                    state["word"] += 1

        def control():
            yield dut.tx.ip_address.eq(HOST_IP)
            yield dut.tx.dest_qp.eq(7)
            yield dut.tx.psn.eq(0x10)
            yield dut.tx.enable.eq(1)
            for _ in range(200): # Stops in a message: 200 words are not a whole number of them.
                yield
            yield dut.tx.enable.eq(0)
            for _ in range(200):
                yield
            state["packets"]        = len(received)
            state["word_at_enable"] = state["word"]
            yield dut.tx.enable.eq(1)
            for _ in range(400):
                yield

        run_simulation(dut, [control(), feed(),
            stream_ready(dut.source, 1.0, random.Random(0)),
            stream_collect(dut.source, received, 8)])

        words = lambda p: [int.from_bytes(p["data"][i:i + 8], "little") for i in range(12, len(p["data"]) - 4, 8)]
        psn   = lambda p: int.from_bytes(p["data"][9:12], "big")
        after = received[state["packets"]:]
        self.assertGreaterEqual(len(after), 4)
        # First packet after the enable: start of a message, first sequence number, fresh words.
        self.assertEqual(after[0]["data"][0], UC | FIRST)
        self.assertEqual(psn(after[0]), 0x10)
        first_word = words(after[0])[0]
        self.assertTrue(state["word_at_enable"] <= first_word <= state["word_at_enable"] + 2)
        # Then whole messages of two packets, without a hole in the counter.
        expected = first_word
        for n, packet in enumerate(after):
            self.assertEqual(packet["data"][0], UC | [FIRST, LAST][n % 2])
            self.assertEqual(psn(packet), 0x10 + n)
            self.assertEqual(words(packet), list(range(expected, expected + pmtu//8)))
            expected += pmtu//8

    @unittest.skipUnless(_have_scapy, "scapy not available")
    def test_reference_against_scapy(self):
        prng = random.Random(5)
        for opcode, kwargs, payload_length in [
            (UC | ONLY,  dict(pad=0), 64),
            (UC | FIRST, dict(pad=0), 256),
            (UC | LAST,  dict(pad=3), 12),
            (RC | ONLY,  dict(pad=1, ack_req=1), 8),
        ]:
            payload = bytes(prng.getrandbits(8) for _ in range(payload_length))
            packet  = (
                IP(src="192.168.1.50", dst="192.168.1.100", id=0, flags="DF", ttl=128) /
                UDP(sport=SRC_PORT, dport=4791, chksum=0) /
                BTH(migreq=1, opcode=opcode, padcount=kwargs["pad"], dqpn=0xabcdef, psn=0x112233,
                    ackreq=kwargs.get("ack_req", 0)) /
                Raw(payload)
            )
            self.assertEqual(raw(packet)[28:],
                rocev2_packet(LOCAL_IP, HOST_IP, opcode, 0xabcdef, 0x112233, payload, **kwargs))
        # ACK.
        packet = (
            IP(src="192.168.1.50", dst="192.168.1.100", id=0, flags="DF", ttl=128) /
            UDP(sport=SRC_PORT, dport=4791, chksum=0) /
            BTH(migreq=1, opcode=RC | ACK, dqpn=0x42, psn=0x10) / AETH(syndrome=0x1f, msn=3)
        )
        self.assertEqual(raw(packet)[28:],
            rocev2_packet(LOCAL_IP, HOST_IP, RC | ACK, 0x42, 0x10, bytes([0x1f, 0, 0, 3])))

    def test_ip_header_fields(self):
        # The ICRC covers the IP header: the fields of the IP transmitter that the packet builder
        # assumes (identification 0, Don't Fragment alone) must stay the ones it sends.
        class ARP:
            request  = stream.Endpoint(arp_table_request_layout)
            response = stream.Endpoint(arp_table_response_layout)
        arp   = ARP()
        dut   = LiteEthIPTX(0x112233445566, LOCAL_IP, arp, dw=8)
        frame = bytearray()
        def bench():
            yield arp.request.ready.eq(1)
            yield arp.response.mac_address.eq(0x010203040506)
            yield dut.source.ready.eq(1)
            yield dut.sink.valid.eq(1)
            yield dut.sink.last.eq(1)
            yield dut.sink.data.eq(0x5a)
            yield dut.sink.length.eq(1)
            yield dut.sink.protocol.eq(udp_protocol)
            yield dut.sink.ip_address.eq(HOST_IP)
            while len(frame) < ipv4_header_length:
                yield arp.response.valid.eq((yield arp.request.valid))
                yield
                if (yield dut.source.valid) and (yield dut.source.ready):
                    frame.append((yield dut.source.data))
        run_simulation(dut, bench())
        self.assertEqual(frame[4:6], bytes([0x00, 0x00])) # Identification.
        self.assertEqual(frame[6:8], bytes([0x40, 0x00])) # Flags (DF) and fragment offset.

# RX -----------------------------------------------------------------------------------------------

class RXDUT(LiteXModule):
    def __init__(self, data_width, mode):
        self.rx = LiteEthRoCEv2StreamRX(data_width=data_width, mode=mode, with_be=True)
        self.packet_tx = LiteEthRoCEv2PacketTX(LOCAL_IP, udp_src_port=SRC_PORT, data_width=data_width)
        self.comb += self.rx.ack_source.connect(self.packet_tx.sink)
        self.sink, self.source, self.ack_source = self.rx.sink, self.rx.source, self.packet_tx.source


def host_packets(messages, qp, psn, pmtu, transport, ack_req_last=True):
    """Packets of a host sending messages (list of bytes) to the core."""
    packets = []
    for message in messages:
        pad     = (-len(message)) % 4
        message = message + bytes(pad)
        chunks  = [message[i:i + pmtu] for i in range(0, len(message), pmtu)] or [b""]
        for i, chunk in enumerate(chunks):
            first, last = (i == 0), (i == len(chunks) - 1)
            op = {(1, 1): ONLY, (1, 0): FIRST, (0, 1): LAST, (0, 0): MIDDLE}[(first, last)]
            packets.append(rocev2_packet(HOST_IP, LOCAL_IP, transport | op, qp, psn,
                payload = chunk,
                pad     = pad if last else 0,
                ack_req = int(last and ack_req_last and transport == RC),
                src_port = 49152,
            ))
            psn = (psn + 1) & 0xffffff
    return packets


class TestRoCEv2RX(unittest.TestCase):
    QP      = 0x000101
    HOST_QP = 0x00beef

    def rx_run(self, data_width, mode, packets, sink_rate=1.0, source_rate=1.0, psn=0, room=None, seed=0):
        # room: generator (of the DUT) that drives rx.room.
        dut      = RXDUT(data_width, mode)
        messages = []
        acks     = []
        status   = {}

        def control():
            yield dut.rx.qp.eq(self.QP)
            yield dut.rx.dest_qp.eq(self.HOST_QP)
            yield dut.rx.ip_address.eq(HOST_IP)
            yield dut.rx.psn.eq(psn)
            for _ in range(4):
                yield
            yield dut.rx.enable.eq(1)
            # Until everything is sent and the core is idle.
            idle = 0
            while idle < 64:
                yield
                busy  = (not sent) or (yield dut.sink.valid) or (yield dut.source.valid) or (yield dut.ack_source.valid)
                idle  = 0 if busy else idle + 1
            for name in ["packets", "psn_errors", "no_room"]:
                status[name] = (yield getattr(dut.rx, name))

        sent = []
        def delayed_send():
            for _ in range(8):
                yield
            yield from stream_send(dut.sink, packets, data_width//8, params=udp_params(packets),
                rate=sink_rate, prng=random.Random(seed + 1))
            sent.append(True)

        run_simulation(dut, ([room(dut)] if room is not None else []) + [
            control(),
            delayed_send(),
            stream_ready(dut.source, source_rate, random.Random(seed + 2)),
            stream_collect(dut.source, messages, data_width//8, with_first=True),
            stream_ready(dut.ack_source, 1.0, random.Random(0)),
            stream_collect(dut.ack_source, acks, data_width//8),
        ])
        return messages, acks, status

    def random_messages(self, lengths, seed=0):
        prng = random.Random(seed)
        return [bytes(prng.getrandbits(8) for _ in range(n)) for n in lengths]

    def ack(self, psn, msn, syndrome=0x1f):
        return rocev2_packet(LOCAL_IP, HOST_IP, RC | ACK, self.HOST_QP, psn,
            bytes([syndrome]) + msn.to_bytes(3, "big"))

    def uc_test(self, data_width, lengths, **kwargs):
        sent     = self.random_messages(lengths)
        packets  = host_packets(sent, self.QP, 0x1000, 256, UC)
        messages, acks, status = self.rx_run(data_width, "uc", packets, **kwargs)
        self.assertEqual([m["data"] for m in messages], sent)
        self.assertTrue(all(m["first"] for m in messages))
        self.assertEqual(acks, [])
        self.assertEqual(status["packets"], len(packets))
        self.assertEqual(status["psn_errors"], 0)

    def test_uc_64(self):
        self.uc_test(64, [8, 16, 256, 264, 512, 1024 + 8, 4, 12, 260])

    def test_uc_32(self):
        self.uc_test(32, [4, 8, 16, 256, 260, 512, 1024 + 12])

    def test_uc_padding(self):
        self.uc_test(64, list(range(1, 20)) + [253, 255, 257, 259, 515])
        self.uc_test(32, list(range(1, 12)) + [253, 255, 257, 259, 515])

    def test_uc_backpressure(self):
        for data_width in [32, 64]:
            for seed in range(2):
                self.uc_test(data_width, [8, 300, 4, 256, 1, 515],
                    sink_rate=0.6, source_rate=0.5, seed=seed)

    def test_uc_filter(self):
        sent    = self.random_messages([64, 64, 64])
        packets = [
            host_packets(sent[0:1], self.QP,     0, 256, UC)[0],
            host_packets(sent[1:2], self.QP + 1, 1, 256, UC)[0], # Other queue pair.
            host_packets(sent[1:2], self.QP,     1, 256, RC)[0], # Other transport.
            host_packets(sent[2:3], self.QP,     1, 256, UC)[0],
        ]
        messages, _, status = self.rx_run(64, "uc", packets)
        self.assertEqual([m["data"] for m in messages], [sent[0], sent[2]])
        self.assertEqual(status["packets"], 2)

    def test_uc_lost_packet(self):
        sent    = self.random_messages([1024, 768, 512, 64])
        packets = host_packets(sent, self.QP, 0, 256, UC)
        del packets[5] # Second packet of the second message.
        messages, _, status = self.rx_run(64, "uc", packets)
        # The first packet of the damaged message was already given; it merges, without last,
        # with the next message, which is marked by first.
        self.assertEqual(messages[0]["data"], sent[0])
        self.assertEqual(messages[1]["data"], sent[1][:256] + sent[2])
        self.assertEqual(messages[2]["data"], sent[3])
        self.assertEqual(status["psn_errors"], 1) # The last packet of the message.

    def test_rc(self):
        for data_width in [32, 64]:
            sent    = self.random_messages([8, 256, 264, 1024, 4, 3, 515])
            packets = host_packets(sent, self.QP, 0xfffffa, 256, RC)
            messages, acks, status = self.rx_run(data_width, "rc", packets, psn=0xfffffa)
            self.assertEqual([m["data"] for m in messages], sent)
            self.assertEqual(status["packets"], len(packets))
            # The last ACK covers everything.
            self.assertEqual(acks[-1]["data"], self.ack((0xfffffa + len(packets) - 1) & 0xffffff, len(sent)))
            self.assertEqual(acks[-1]["params"] if acks[-1]["params"] else {}, {})

    def test_rc_backpressure(self):
        for seed in range(2):
            sent    = self.random_messages([8, 300, 4, 256, 1, 515], seed=seed)
            packets = host_packets(sent, self.QP, 5, 256, RC)
            messages, acks, _ = self.rx_run(64, "rc", packets, psn=5,
                sink_rate=0.6, source_rate=0.5, seed=seed)
            self.assertEqual([m["data"] for m in messages], sent)
            self.assertEqual(acks[-1]["data"], self.ack(5 + len(packets) - 1, len(sent)))

    def test_rc_lost_packet(self):
        sent    = self.random_messages([1024, 512])
        packets = host_packets(sent, self.QP, 0, 256, RC)
        # Packet 2 lost, then the host sends again from 2 after the NAK.
        sequence = packets[:2] + packets[3:] + packets[2:]
        messages, acks, status = self.rx_run(64, "rc", sequence)
        self.assertEqual([m["data"] for m in messages], sent)
        self.assertEqual(status["psn_errors"], 3) # The packets that follow the lost one.
        self.assertIn(self.ack(2, 0, syndrome=0x60), [a["data"] for a in acks])
        self.assertEqual([a["data"] for a in acks].count(self.ack(2, 0, syndrome=0x60)), 1)
        self.assertEqual(acks[-1]["data"], self.ack(len(packets) - 1, 2))

    def test_rc_duplicate(self):
        sent    = self.random_messages([256, 256])
        packets = host_packets(sent, self.QP, 0, 256, RC)
        messages, acks, status = self.rx_run(64, "rc", [packets[0], packets[0], packets[1]])
        self.assertEqual([m["data"] for m in messages], sent)
        self.assertEqual([a["data"] for a in acks], [self.ack(0, 1), self.ack(0, 1), self.ack(1, 2)])

    def test_rc_ack_stable(self):
        # Short messages back to back: the ACK requests come faster than the ACKs leave. A newer
        # request replaces the one that waits, not the one being sent: each ACK keeps the
        # sequence number and the message count of one packet.
        sent    = self.random_messages([8]*24)
        packets = host_packets(sent, self.QP, 0, 256, RC)
        messages, acks, _ = self.rx_run(64, "rc", packets)
        self.assertEqual([m["data"] for m in messages], sent)
        valid = [self.ack(k, k + 1) for k in range(len(packets))]
        for ack in acks:
            self.assertIn(ack["data"], valid)
        self.assertEqual(acks[-1]["data"], valid[-1])

    def test_rc_rnr(self):
        sent    = self.random_messages([256, 256, 256])
        packets = host_packets(sent, self.QP, 0, 256, RC)
        # No room for the second packet: RNR NAK, the packet that follows is dropped silently,
        # then the host sends again from the second packet.
        sequence = [packets[0], packets[1], packets[2], packets[1], packets[2]]
        @passive
        def room(dut):
            while (yield dut.rx.packets) < 1:
                yield
            yield dut.rx.room.eq(0)
            while (yield dut.rx.psn_errors) < 1:
                yield
            yield dut.rx.room.eq(1)
            while True:
                yield
        messages, acks, status = self.rx_run(64, "rc", sequence, room=room)
        self.assertEqual([m["data"] for m in messages], sent)
        self.assertEqual(status["no_room"], 1)
        self.assertEqual(status["psn_errors"], 1)
        self.assertEqual([a["data"] for a in acks],
            [self.ack(0, 1), self.ack(1, 1, syndrome=0x21), self.ack(1, 2), self.ack(2, 3)])

# Loopback -----------------------------------------------------------------------------------------

class LoopbackDUT(LiteXModule):
    def __init__(self, data_width, pmtu):
        self.tx        = LiteEthStream2RoCEv2TX(data_width=data_width, pmtu=pmtu, with_be=True)
        self.packet_tx = LiteEthRoCEv2PacketTX(LOCAL_IP, data_width=data_width)
        self.rx        = LiteEthRoCEv2StreamRX(data_width=data_width, mode="uc", with_be=True)
        self.comb += [
            self.tx.source.connect(self.packet_tx.sink),
            self.packet_tx.source.connect(self.rx.sink),
            self.tx.enable.eq(1),
            self.rx.enable.eq(1),
            self.tx.dest_qp.eq(0x55),
            self.rx.qp.eq(0x55),
        ]
        self.sink, self.source = self.tx.sink, self.rx.source


class TestRoCEv2Loopback(unittest.TestCase):
    def test_loopback(self):
        for data_width in [32, 64]:
            prng     = random.Random(data_width)
            sent     = [bytes(prng.getrandbits(8) for _ in range(prng.randint(1, 600))) for _ in range(10)]
            dut      = LoopbackDUT(data_width, 256)
            received = []

            def control():
                for _ in range(20000):
                    if len(received) == len(sent):
                        break
                    yield
                self.assertEqual([m["data"] for m in received], sent)

            run_simulation(dut, [
                control(),
                stream_send(dut.sink, sent, data_width//8, rate=0.8, prng=random.Random(1)),
                stream_ready(dut.source, 0.7, random.Random(2)),
                stream_collect(dut.source, received, data_width//8),
            ])


if __name__ == "__main__":
    unittest.main()
