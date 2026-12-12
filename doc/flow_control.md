# IEEE 802.3x PAUSE flow control

PAUSE is an optional MAC extension for fixed, full-duplex 1 Gb/s and 10 Gb/s links.
Enable it with `LiteEthMAC.add_pause(mac_address, clk_freq, line_rate=1e9)`; pass
`line_rate=10e9` for 10 GbE. Both rates use the same control logic and frame generator.

| Link rate | MAC stream | PHY stream | Quantum | Default 4096-quanta lease | Refresh |
| --- | --- | --- | --- | --- | --- |
| 1 Gb/s | 32 or 64 bits | 8 bits | 512 ns | 2.097152 ms | 1 ms |
| 10 Gb/s | 32 or 64 bits | 64 bits | 51.2 ns | 209.7152 us | 100 us |

Both configurations require a hardware crossbar MAC, store-and-forward buffering, and MAC-owned
preamble and CRC insertion. Unsupported configurations raise `ValueError`. PAUSE is disabled
by default.

## Integration

```python
mac = LiteEthMAC(
    phy,
    dw=32,
    interface="crossbar",
    with_store_and_forward=True,
    sys_clk_freq=sys_clk_freq,
)
pause = mac.add_pause(mac_address, sys_clk_freq)
self.comb += pause.request.eq(local_pressure)
```

For 10 GbE, use a 64-bit PHY (XGMII or BASE-R), select an appropriate MAC width, and call
`mac.add_pause(mac_address, sys_clk_freq, line_rate=10e9)` instead. A 32-bit MAC also works with
the PHY width converter, but its system clock and upstream path must sustain the desired throughput.
`clk_freq` must describe the actual `sys` clock and provide at least one cycle per PAUSE quantum
(at least 1.953125 MHz at 1 Gb/s or 19.53125 MHz at 10 Gb/s).

Drive `request` in the `sys` domain. Configure the external PHY and link partner to advertise and
honor symmetric PAUSE; this method does not program MDIO or negotiate link speed. Other link rates,
Wishbone/hybrid MACs, PHY widths outside the table, and priority-based flow control are not supported.

The application supplies the congestion policy. Use separate high and low watermarks, and reserve
space for frames already in flight while the partner reacts. PAUSE operates on one Ethernet link;
a switch can absorb it and continue forwarding traffic from its own buffers. It does not guarantee
end-to-end losslessness.

## Receive and transmit

The receiver consumes EtherType `0x8808`, opcode `0x0001`, addressed to `01:80:c2:00:00:01` or the
local MAC address. It rejects truncated or error-marked control packets. Quanta are 512 bit times;
a zero-quanta frame resumes transmission. A received PAUSE finishes the current ordinary frame and
holds subsequent frames at the wire boundary, including frames already queued in the TX FIFO.

Raising `request` sends a PAUSE command and refreshes it at the rate-specific interval in the table
while pressure remains. Clearing it sends a zero-quanta resume. The writable `quanta` signal defaults
to 4096; keep its duration above the refresh interval plus the expected control-frame delivery delay.
`destination` defaults to the reserved multicast address. The transmit gate supplies preamble,
padding and FCS, and sends control frames ahead of queued data. Control transmission continues while
the ordinary transmitter is paused. Both streams use the existing inter-frame-gap handling: the MAC
gap stage when present, or the PHY-owned gap/DIC logic on XGMII. No additional gap stage is
inserted for an integrated-IFG PHY.
The 64-bit generator emits a complete 72-byte framed control packet in nine contiguous beats;
the last beat combines four padding bytes with the FCS.

`pause.remote_active`, `rx_frames`, `rx_resumes`, `tx_frames`, and `tx_resumes` are in `sys`.
The TX counters count commands accepted into the clock crossing, not completed wire frames.
`mac.core.tx_datapath.pause.tx_frames` and `.tx_resumes` count wire completions in `eth_tx`.
Synchronize counters appropriately before exposing them in another domain. No CSRs are allocated
automatically.

## FIFO pressure hooks

The PHY can override `rx_packet_fifo_depth` (payload words, a power of two) and
`rx_packet_fifo_param_depth` (packet descriptors). Defaults retain the existing MAC sizing.
With store-and-forward enabled, `mac.core.rx_datapath.packet_fifo.level` reports occupied payload
words, including an incomplete packet and the prefetched output word; `.param_level` reports queued
packet descriptors. These signals are in `eth_rx`. Compute hysteresis there and synchronize the
resulting pressure flag into `sys`; do not sample a multi-bit level through independent synchronizers.
The generic `PacketDropFIFO` exposes the same occupancy signals.
