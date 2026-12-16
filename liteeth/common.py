#
# This file is part of LiteEth.
#
# Copyright (c) 2015-2018 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause

from math import ceil

from migen import *

from litex.gen import *

from litex.soc.interconnect import stream
from litex.soc.interconnect.stream import EndpointDescription
from litex.soc.interconnect.csr import *

from litex.soc.interconnect.packet import Header, HeaderField

# Ethernet Constants -------------------------------------------------------------------------------

# Datapaths faster than this are likely to need extra pipeline stages to close timing. For example,
# 10GBASE-R at 156.25MHz does not on most applicable devices, 25GBASE-R at 390.625MHz does. This is
# a rough guess.
eth_pipelining_clk_freq = 200e6

def eth_needs_pipelining(phy):
    """True if a PHY's receive clock is fast enough to need the extra pipeline stages.

    A PHY can decide itself with a with_mac_pipelining attribute (ex a 125MHz RGMII PHY on a slow
    FPGA that does not close timing without the stages).
    """
    if hasattr(phy, "with_mac_pipelining"):
        return phy.with_mac_pipelining
    return getattr(phy, "rx_clk_freq", 0) > eth_pipelining_clk_freq


def eth_needs_store_and_forward(phy, dw=None, sys_clk_freq=None):
    """True if a PHY's datapath is fast enough to need store-and-forward packet FIFOs behind it.

    PHYs can't be paused mid-frame in either direction, so at higher line rates with slower
    internals, the PHY can neither be fed fast enough on transmit nor keep up on receive. This
    heuristic is a rough guess based on typical data path throughputs.

    When the core data width (dw) and sys_clk_freq are given, they are also checked against the
    PHY: a sys datapath slower than a Gigabit (or faster) PHY can't feed it without gaps either.
    Slower PHYs are not checked: their width x clock overstates their rate (ex MII/RMII).
    """
    phy_rate = getattr(phy, "dw", 0)*getattr(phy, "tx_clk_freq", 0)
    if phy_rate >= 2.5e9:
        return True
    if (dw is not None) and (sys_clk_freq is not None) and (phy_rate >= 1e9):
        return dw*sys_clk_freq < phy_rate
    return False


eth_mtu_default      = 1530
eth_mtu_jumboframe   = 9022
eth_min_frame_length = 64
eth_fcs_length       = 4
eth_interpacket_gap  = 12
eth_preamble         = 0xd555555555555555
eth_preamble_length  = 8

def eth_packet_fifo_depth(eth_mtu, dw):
    """Depth in words of a packet FIFO able to hold one full frame, incl.  preamble and FCS."""
    nbytes = eth_mtu + eth_preamble_length + eth_fcs_length
    return 2**bits_for(ceil(nbytes/(dw//8)))

ethernet_type_ip     = 0x800
ethernet_type_arp    = 0x806

# MAC Constants/Header -----------------------------------------------------------------------------

mac_header_length = 14
mac_header_fields = {
    "target_mac":    HeaderField(0,  0, 48),
    "sender_mac":    HeaderField(6,  0, 48),
    "ethernet_type": HeaderField(12, 0, 16)
}
mac_header = Header(mac_header_fields, mac_header_length, swap_field_bytes=True)

# ARP Constants/Header -----------------------------------------------------------------------------

arp_hwtype_ethernet = 0x0001
arp_proto_ip        = 0x0800
arp_opcode_request  = 0x0001
arp_opcode_reply    = 0x0002
arp_min_length      = eth_min_frame_length - eth_fcs_length - mac_header_length

arp_header_length   = 28
arp_header_fields = {
    "hwtype":     HeaderField(0,  0, 16),
    "proto":      HeaderField(2,  0, 16),
    "hwsize":     HeaderField(4,  0,  8),
    "protosize":  HeaderField(5,  0,  8),
    "opcode":     HeaderField(6,  0, 16),
    "sender_mac": HeaderField(8,  0, 48),
    "sender_ip":  HeaderField(14, 0, 32),
    "target_mac": HeaderField(18, 0, 48),
    "target_ip":  HeaderField(24, 0, 32)
}
arp_header = Header(arp_header_fields, arp_header_length, swap_field_bytes=True)

# Broadcast Constants ------------------------------------------------------------------------------

bcast_ip_mask     = 0xff
bcast_mac_address = 0xffffffffffff

# Multicast Constants ------------------------------------------------------------------------------

mcast_oui     = C(0x01005e, 24)
mcast_ip_mask = 224 >> 4

# IPV4 Constants/Header ----------------------------------------------------------------------------

ipv4_header_length = 20
ipv4_header_fields = {
    "ihl":            HeaderField(0,  0,  4),
    "version":        HeaderField(0,  4,  4),
    "total_length":   HeaderField(2,  0, 16),
    "identification": HeaderField(4,  0, 16),
    "flags_offset":   HeaderField(6,  0, 16), # Flags (3 MSBs: -/DF/MF) + Fragment Offset.
    "ttl":            HeaderField(8,  0,  8),
    "protocol":       HeaderField(9,  0,  8),
    "checksum":       HeaderField(10, 0, 16),
    "sender_ip":      HeaderField(12, 0, 32),
    "target_ip":      HeaderField(16, 0, 32)
}
ipv4_header = Header(ipv4_header_fields, ipv4_header_length, swap_field_bytes=True)
ipv4_mf_offset_mask = 0x3fff # More Fragments flag + Fragment Offset.
ipv4_df_flag        = 0x4000 # Don't Fragment flag.

# ICMP Constants/Header ----------------------------------------------------------------------------

icmp_protocol          = 0x01
icmp_type_ping_reply   = 0
icmp_type_ping_request = 8
icmp_header_length     = 8
icmp_header_fields     = {
    "msgtype":  HeaderField(0, 0,  8),
    "code":     HeaderField(1, 0,  8),
    "checksum": HeaderField(2, 0, 16),
    "quench":   HeaderField(4, 0, 32)
}
icmp_header  = Header(icmp_header_fields, icmp_header_length, swap_field_bytes=True)

# UDP Constants/Header -----------------------------------------------------------------------------
udp_protocol      = 0x11
udp_header_length = 8
udp_header_fields = {
    "src_port": HeaderField(0, 0, 16),
    "dst_port": HeaderField(2, 0, 16),
    "length":   HeaderField(4, 0, 16),
    "checksum": HeaderField(6, 0, 16)
}
udp_header = Header(udp_header_fields, udp_header_length, swap_field_bytes=True)

# RoCEv2 Constants/Header --------------------------------------------------------------------------

rocev2_udp_port   = 4791
rocev2_icrc_length = 4

# Base Transport Header (InfiniBand Architecture Specification Volume 1, 9.2).
rocev2_bth_length = 12
rocev2_bth_fields = {
    "opcode":  HeaderField(0,  0,  8),
    "se":      HeaderField(1,  7,  1), # Solicited Event.
    "migreq":  HeaderField(1,  6,  1), # Migration state: 1 (migrated), as the adapters send it.
    "pad":     HeaderField(1,  4,  2), # Pad Count.
    "pkey":    HeaderField(2,  0, 16),
    "dest_qp": HeaderField(5,  0, 24),
    "ack_req": HeaderField(8,  7,  1),
    "psn":     HeaderField(9,  0, 24),
}
rocev2_bth_header = Header(rocev2_bth_fields, rocev2_bth_length, swap_field_bytes=True)

# Opcode: transport (3 MSBs) + operation (5 LSBs).
rocev2_transport_rc = 0b000
rocev2_transport_uc = 0b001
rocev2_op_send_first  = 0x00
rocev2_op_send_middle = 0x01
rocev2_op_send_last   = 0x02
rocev2_op_send_only   = 0x04
rocev2_op_acknowledge = 0x11

# ACK Extended Transport Header syndromes (9.7.5.1.1): the 4 bytes of the AETH are the syndrome
# and the 24-bit Message Sequence Number.
rocev2_aeth_length       = 4
rocev2_aeth_ack          = 0x1f # ACK, credits not used.
rocev2_aeth_rnr_nak      = 0x20 # RNR NAK, 5 LSBs: timer.
rocev2_aeth_nak_sequence = 0x60 # NAK, PSN Sequence Error.

# Etherbone Constants/Header -----------------------------------------------------------------------

etherbone_magic                = 0x4e6f
etherbone_version              = 1
etherbone_packet_header_length = 8
etherbone_packet_header_fields = {
    "magic":     HeaderField(0, 0, 16),
    "version":   HeaderField(2, 4,  4),
    "nr":        HeaderField(2, 2,  1),
    "pr":        HeaderField(2, 1,  1),
    "pf":        HeaderField(2, 0,  1),
    "addr_size": HeaderField(3, 4,  4),
    "port_size": HeaderField(3, 0,  4)
}
etherbone_packet_header = Header(etherbone_packet_header_fields, etherbone_packet_header_length, swap_field_bytes=True)

etherbone_record_header_length = 4
etherbone_record_header_fields = {
    "bca":         HeaderField(0, 0, 1),
    "rca":         HeaderField(0, 1, 1),
    "rff":         HeaderField(0, 2, 1),
    "cyc":         HeaderField(0, 4, 1),
    "wca":         HeaderField(0, 5, 1),
    "wff":         HeaderField(0, 6, 1),
    "byte_enable": HeaderField(1, 0, 8),
    "wcount":      HeaderField(2, 0, 8),
    "rcount":      HeaderField(3, 0, 8)
}
etherbone_record_header = Header(etherbone_record_header_fields, etherbone_record_header_length, swap_field_bytes=True)

# Helpers ------------------------------------------------------------------------------------------

def _remove_from_layout(layout, *args):
    r = []
    for f in layout:
        remove = False
        for arg in args:
            if f[0] == arg:
                remove = True
        if not remove:
            r.append(f)
    return r

def convert_ip(s):
    if isinstance(s, str):
        ip = 0
        for e in s.split("."):
            ip = ip << 8
            ip += int(e)
        return ip
    else:
        return s

def eth_packet_last_mask(dw, length):
    """Mask of the final word of a nonempty packet; a word-aligned length enables every byte."""
    bytes_per_word = dw//8
    assert dw >= 8 and dw % 8 == 0 and bytes_per_word & (bytes_per_word - 1) == 0
    remaining = length & (bytes_per_word - 1)
    return stream.byte_mask(Mux(remaining == 0, bytes_per_word, remaining), bytes_per_word)


# Stream Layouts -----------------------------------------------------------------------------------

def _eth_payload_layout(dw):
    return [
        ("data",       dw),
        ("be",      dw//8),
        ("error",   dw//8)
    ]

# PHY
def eth_phy_description(dw):
    payload_layout = _eth_payload_layout(dw)
    return EndpointDescription(payload_layout)

# Packet
def eth_packet_description(dw):
    payload_layout = [
        ("data", dw),
    ]
    return EndpointDescription(payload_layout)

# MAC
def eth_mac_description(dw):
    payload_layout = mac_header.get_layout() + _eth_payload_layout(dw)
    return EndpointDescription(payload_layout)

# ARP
def eth_arp_description(dw):
    param_layout = arp_header.get_layout()
    payload_layout = _eth_payload_layout(dw)
    return EndpointDescription(payload_layout, param_layout)

arp_table_request_layout = [
    ("ip_address", 32)
]

arp_table_response_layout = [
    ("failed",       1),
    ("mac_address", 48)
]

# IPV4
def eth_ipv4_description(dw):
    param_layout = ipv4_header.get_layout()
    payload_layout = _eth_payload_layout(dw)
    return EndpointDescription(payload_layout, param_layout)

def eth_ipv4_user_description(dw):
    param_layout = [
        ("length",     16),
        ("protocol",    8),
        ("ip_address", 32)
    ]
    payload_layout = _eth_payload_layout(dw)
    return EndpointDescription(payload_layout, param_layout)

# ICMP
def eth_icmp_description(dw):
    param_layout = icmp_header.get_layout()
    payload_layout = _eth_payload_layout(dw)
    return EndpointDescription(payload_layout, param_layout)

def eth_icmp_user_description(dw):
    param_layout = icmp_header.get_layout() + [
        ("ip_address", 32),
        ("length",     16)
    ]
    payload_layout = _eth_payload_layout(dw)
    return EndpointDescription(payload_layout, param_layout)

# UDP
def eth_udp_description(dw):
    param_layout = udp_header.get_layout()
    payload_layout = _eth_payload_layout(dw)
    return EndpointDescription(payload_layout, param_layout)

def eth_udp_user_description(dw):
    param_layout = [
        ("src_port",   16),
        ("dst_port",   16),
        ("ip_address", 32),
        ("length",     16)
    ]
    payload_layout = _eth_payload_layout(dw)
    return EndpointDescription(payload_layout, param_layout)

# Etherbone
def eth_etherbone_packet_description(dw):
    param_layout = etherbone_packet_header.get_layout()
    payload_layout = _eth_payload_layout(dw)
    return EndpointDescription(payload_layout, param_layout)

def eth_etherbone_packet_user_description(dw):
    param_layout = etherbone_packet_header.get_layout()
    param_layout = _remove_from_layout(param_layout, "magic", "portsize", "addrsize", "version")
    param_layout += eth_udp_user_description(dw).param_layout
    payload_layout = _eth_payload_layout(dw)
    return EndpointDescription(payload_layout, param_layout)

def eth_etherbone_record_description(dw):
    param_layout = etherbone_record_header.get_layout()
    payload_layout = _eth_payload_layout(dw)
    return EndpointDescription(payload_layout, param_layout)

def eth_etherbone_mmap_description(dw):
    param_layout = [
        ("we",              1),
        ("count",           8),
        ("base_addr",      32),
        ("byte_enable", dw//8)
    ]
    payload_layout = [
        ("addr",       32),
        ("be",      dw//8),
        ("data",       dw)
    ]
    return EndpointDescription(payload_layout, param_layout)

# RoCEv2
def eth_rocev2_bth_description(dw):
    param_layout = rocev2_bth_header.get_layout()
    payload_layout = [("data", dw), ("be", dw//8)]
    return EndpointDescription(payload_layout, param_layout)

def eth_rocev2_user_description(dw):
    param_layout = [
        ("opcode",      8),
        ("pad",         2),
        ("ack_req",     1),
        ("dest_qp",    24),
        ("psn",        24),
        ("ip_address", 32),
        ("length",     16), # Payload length in bytes (with padding, without BTH and ICRC).
    ]
    payload_layout = [("data", dw), ("be", dw//8)]
    return EndpointDescription(payload_layout, param_layout)

# TTY / Stream
def eth_tty_tx_description(dw, with_be=False):
    payload_layout = [("data", dw)]
    if with_be:
        payload_layout += [("be", dw//8)]
    return EndpointDescription(payload_layout)

def eth_tty_rx_description(dw, with_be=False):
    payload_layout = [("data", dw), ("error", 1)]
    if with_be:
        payload_layout += [("be", dw//8)]
    return EndpointDescription(payload_layout)
