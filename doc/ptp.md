# PTP core organization

`liteeth.core.ptp.LiteEthPTP` integrates the UDP/IPv4 PTP slave. Existing imports
of the top level, component classes, constants and packet description continue
to work from `liteeth.core.ptp`.

| Module | Responsibility |
| --- | --- |
| `common.py` | Wire header, message constants and stream description |
| `clock.py` | Time stamping unit and receive timestamp latching |
| `packet.py` | UDP packet construction and receive parsing |
| `servo.py` | Pipelined offset and frequency correction |
| `control.py` | Master tracking and E2E/P2P protocol state machines |
| `__init__.py` | Integration, public exports and top-level CSRs |

The packet helpers exchange decoded fields with protocol control. Control
selects timestamp pairs and initiates servo updates; the servo applies phase
and frequency corrections to the TSU. Timestamp capture stays separate from
packet parsing so receive timing is tied to the incoming stream.

All components run in the enclosing system clock domain. This organization
does not change timestamp capture latency, servo arithmetic, pipeline stages,
CSR names or the supported transport and delay mechanisms. The core supports
slave mode over UDP/IPv4, with E2E or P2P delay measurement; it does not implement
PTP master or boundary clock operation or Layer 2 transport.

# PTP hardware clock for a software stack

The core above is a complete PTP slave in gateware. When the PTP stack runs on a
CPU instead (Zephyr, Linux), it needs a clock it can steer and hardware
timestamps for the frames it sends and receives. `LiteEthPTPClock` and the
frame timestamps of `LiteEthMAC` provide both. In a LiteX SoC:

```python
soc.add_ethernet(phy=soc.ethphy, with_ptp=True)
```

adds the clock as the `ethptp` CSR module and makes the MAC timestamp frames with
it (see below). `litex_json2dts_zephyr` then
describes the clock (`litex,liteeth-ptp-clock`) and links the Ethernet node to it
(`ptp-clock`).

## Clock

`LiteEthPTPClock(clk_freq)` (`core/ptp/clock.py`) counts 48-bit seconds and 32-bit
nanoseconds in sys. Each cycle adds `tick_inc` nanoseconds, a fixed-point value
with 32 fractional bits, so the rate has a resolution of 2^-32 ns per cycle
(0.023 ppb at 100 MHz). Times are 80-bit: seconds in bits 79-32, nanoseconds in
bits 31-0.

The rate is set the way PTP stacks give it (`ptp_clock_adjust_rate()` in Zephyr,
`adjfine()` in Linux): as a signed offset from the nominal rate in scaled ppm,
parts per million with 16 fractional bits, within +-100%. The clock computes
`tick_inc` from it with a sequential multiplier (no DSP), in about 40 cycles.

| CSR | Access | Use |
|---|---|---|
| `adjust_rate` | RW | Write the 64-bit rate offset, in scaled ppm. |
| `tick_inc` | RO | Nanoseconds per cycle, 32 fractional bits. |
| `time_latch` | W | Write to latch the time into `time`. |
| `time` | RO | Latched time. |
| `set_time` | RW | Time to load. |
| `set` | W | Write to load `set_time`. |
| `adjust` | RW | Write a signed number of nanoseconds (less than 1 s) to step the clock once. |

`adjust_rate` and `set_time` are written atomically, with their last word.

## Frame timestamps

With `LiteEthMAC(..., timestamp=clock.time)`, the `sram_writer_timestamp` and
`sram_reader_timestamp` CSRs hold the time the frame entered (receive) or left
(transmit) its slot, in sys. This is not the time the frame was on the wire: the
delay through the MAC and the PHY is not compensated, and on receive it varies
with the queueing between the PHY and the slot.
