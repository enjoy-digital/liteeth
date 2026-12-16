#
# This file is part of LiteEth.
#
# Copyright (c) 2024-2026 Florent Kermarrec <florent@enjoy-digital.fr>
# SPDX-License-Identifier: BSD-2-Clause


from migen import *

from litex.gen import LiteXModule

from litex.soc.interconnect.csr import CSR, CSRStatus, CSRStorage


class LiteEthTSU(LiteXModule):
    """
    Time Stamping Unit (48-bit seconds, 32-bit nanoseconds).

    Addend-based tick accumulation with pipelined multiply and registered
    tick_inc to meet timing. Supports offset correction (±1s) and coarse
    step for initial lock.

    Parameters:
    - clk_freq : System clock frequency for default addend calculation.
    """
    def __init__(self, clk_freq):
        # Time Registers.
        # ---------------
        self.seconds     = Signal(48)
        self.nanoseconds = Signal(32)
        addend_frac_bits = 20
        default_addend   = int(((1 << (32 + addend_frac_bits)) + (clk_freq // 2)) // clk_freq)
        self.addend      = Signal(32, reset=default_addend >> addend_frac_bits)
        self.addend_frac = Signal(addend_frac_bits, reset=default_addend & ((1 << addend_frac_bits) - 1))
        self.offset      = Signal((81, True))
        self.step        = Signal()
        self.step_target = Signal(80)

        # Timestamp Latches.
        # ------------------
        self.rx_ts     = Signal(80)
        self.tx_ts     = Signal(80)
        self.rx_latch  = Signal()
        self.tx_latch  = Signal()

        # # #

        # Tick Accumulation.
        # ------------------
        # Pipelined: addend → multiply | reg | frac add | reg | ns add.
        addend_frac_bits = len(self.addend_frac)
        full_addend_bits = len(self.addend) + addend_frac_bits
        full_addend      = Signal(full_addend_bits)
        inc_nsec_q       = Signal(full_addend_bits + 32)
        inc_nsec_q_r     = Signal(full_addend_bits + 32)
        frac             = Signal(32 + addend_frac_bits)
        frac_sum         = Signal(len(inc_nsec_q) + 1)
        tick_inc         = Signal(34)
        tick_inc_r       = Signal(34)
        tick_nsec        = Signal(34)
        self.comb += [
            full_addend.eq(Cat(self.addend_frac, self.addend)),
            inc_nsec_q.eq(full_addend * int(1_000_000_000)),
            frac_sum.eq(frac + inc_nsec_q_r),
            tick_inc.eq(frac_sum[32 + addend_frac_bits:32 + addend_frac_bits + len(tick_inc)]),
            tick_nsec.eq(self.nanoseconds + tick_inc_r),
        ]
        self.sync += [
            inc_nsec_q_r.eq(inc_nsec_q),
            tick_inc_r.eq(tick_inc),
        ]

        # Offset Correction.
        # ------------------
        offset_nsec = Signal((34, True))
        self.comb += offset_nsec.eq(self.nanoseconds + self.offset)

        # Time Update.
        # ------------
        self.sync += [
            # Coarse Step (initial lock).
            If(self.step,
                self.nanoseconds.eq(self.step_target[0:32]),
                self.seconds.eq(self.step_target[32:80]),
                frac.eq(0),
                self.offset.eq(0),
            # Offset Correction (phase/seconds adjust).
            ).Elif(self.offset != 0,
                If(offset_nsec < 0,
                    self.nanoseconds.eq(offset_nsec + 1_000_000_000),
                    self.seconds.eq(self.seconds - 1),
                ).Elif(offset_nsec >= 1_000_000_000,
                    self.nanoseconds.eq(offset_nsec - 1_000_000_000),
                    self.seconds.eq(self.seconds + 1),
                ).Else(
                    self.nanoseconds.eq(offset_nsec),
                ),
                self.offset.eq(0),
            # Normal Tick.
            ).Else(
                frac.eq(frac_sum[0:32 + addend_frac_bits]),
                If(tick_nsec >= 1_000_000_000,
                    self.nanoseconds.eq(tick_nsec - 1_000_000_000),
                    self.seconds.eq(self.seconds + 1),
                ).Else(
                    self.nanoseconds.eq(tick_nsec),
                ),
            ),
        ]

        # Timestamp Latch.
        # ----------------
        def pack80(sec, nsec):
            return Cat(nsec, sec)
        self.sync += [
            If(self.rx_latch, self.rx_ts.eq(pack80(self.seconds, self.nanoseconds))),
            If(self.tx_latch, self.tx_ts.eq(pack80(self.seconds, self.nanoseconds))),
        ]



class LiteEthPTPClock(LiteXModule):
    """
    Software-disciplined PTP Hardware Clock (48-bit seconds, 32-bit nanoseconds).

    Counterpart of LiteEthTSU for a PTP stack running on a CPU (ex Zephyr/Linux): the clock is
    read, set, stepped and rate-adjusted through CSRs and its time is used by the MAC to timestamp
    frames. Each clock cycle adds ``tick_inc`` nanoseconds, a fixed-point value with ``frac_bits``
    fractional bits, so the rate has a resolution of 2^-frac_bits ns per cycle (ex 0.023 ppb at
    100MHz). ``tick_inc`` has 8 integer bits (more below 8MHz), which leaves room for more than
    twice the nominal rate.

    The rate is set as PTP stacks give it (Zephyr ptp_clock_adjust_rate(), Linux adjfine()): as an
    offset from the nominal rate in ``scaled_ppm``, parts per million with 16 fractional bits,
    within +-100%. ``tick_inc`` follows within ``rate_latency`` cycles, computed by a sequential
    multiplier (no DSP), with a relative error on the offset below 1e-9.

    Parameters:
    - clk_freq  : Clock frequency, for the nominal tick increment.
    - frac_bits : Fractional (sub-nanosecond) bits of the tick increment.
    - with_csr  : Add the CSR interface.

    Time is packed as in LiteEthTSU: nanoseconds in bits 0-31, seconds in bits 32-79.
    """
    def __init__(self, clk_freq, frac_bits=32, with_csr=True):
        clk_freq = int(clk_freq)
        nominal  = ((int(1e9) << frac_bits) + clk_freq//2)//clk_freq
        # Integer bits for twice the nominal tick (+100% rate adjustment), 8 at least.
        int_bits = max(8, bits_for((2*nominal) >> frac_bits))
        inc_bits = int_bits + frac_bits
        assert int_bits <= 16, "clk_freq too low."
        assert nominal > 0,    "clk_freq too high."
        self.frac_bits        = frac_bits
        self.tick_inc_nominal = nominal

        # Time.
        # -----
        self.seconds     = Signal(48)
        self.nanoseconds = Signal(32)
        self.time        = Signal(80)
        self.pps         = Signal() # Pulses for one cycle when seconds increment.

        # Control.
        # --------
        self.tick_inc   = Signal(inc_bits, reset=nominal)
        self.rate       = Signal((64, True)) # Offset from the nominal rate, in scaled_ppm.
        self.rate_set   = Signal()           # Apply rate.
        self.set        = Signal()          # Load set_time.
        self.set_time   = Signal(80)
        self.adjust     = Signal()          # Add adjust_nsec, once.
        self.adjust_nsec = Signal((32, True)) # Within -1e9..1e9 (exclusive).

        # # #

        # Rate.
        # -----
        # tick_inc = nominal + rate*k, with k = nominal/(1e6*2^16), a constant with k_frac_bits
        # fractional bits. The product is summed one bit of k per cycle.
        scaled_ppm_max = int(1e6) << 16
        k_frac_bits    = 32
        k              = ((nominal << k_frac_bits) + scaled_ppm_max//2)//scaled_ppm_max
        k_bits         = bits_for(k)
        m_bits         = bits_for(scaled_ppm_max)
        self.rate_latency = k_bits + 2

        rate_neg   = Signal()
        rate_k     = Signal(k_bits)
        rate_m     = Signal(m_bits + k_bits)
        rate_acc   = Signal(m_bits + k_bits)
        rate_count = Signal(max=k_bits + 2)
        rate_delta = Signal(inc_bits)
        self.comb += rate_delta.eq((rate_acc + (1 << (k_frac_bits - 1))) >> k_frac_bits)
        self.sync += [
            If(self.rate_set,
                rate_neg.eq(self.rate < 0),
                rate_m.eq(Mux(self.rate < 0, -self.rate, self.rate)[:m_bits]),
                rate_k.eq(k),
                rate_acc.eq(0),
                rate_count.eq(k_bits + 1),
            ).Elif(rate_count > 1,
                If(rate_k[0], rate_acc.eq(rate_acc + rate_m)),
                rate_k.eq(rate_k >> 1),
                rate_m.eq(rate_m << 1),
                rate_count.eq(rate_count - 1),
            ).Elif(rate_count == 1,
                If(rate_neg,
                    # -100% is a stopped clock, whatever the rounding of the product.
                    self.tick_inc.eq(Mux(rate_delta > nominal, 0, nominal - rate_delta))
                ).Else(
                    self.tick_inc.eq(nominal + rate_delta)
                ),
                rate_count.eq(0),
            )
        ]

        # Tick Accumulation.
        # ------------------
        # The step of an adjustment is added along with the tick, so no tick is lost. The sum is
        # within -1e9..2e9+65535: it is brought back into 0..1e9-1 by -2e9, -1e9 or +1e9.
        frac     = Signal(frac_bits)
        frac_sum = Signal(frac_bits + 1)
        step     = Signal((32, True))
        nsec_sum = Signal((34, True))
        nsec_sub = Signal((34, True))
        nsec_sub2 = Signal((34, True))
        self.comb += [
            frac_sum.eq(frac + self.tick_inc[:frac_bits]),
            If(self.adjust, step.eq(self.adjust_nsec)),
            nsec_sum.eq(self.nanoseconds + self.tick_inc[frac_bits:] + frac_sum[frac_bits] + step),
            nsec_sub.eq(nsec_sum - int(1e9)),
            nsec_sub2.eq(nsec_sum - int(2e9)),
        ]
        self.sync += [
            self.pps.eq(0),
            If(self.set,
                frac.eq(0),
                self.nanoseconds.eq(self.set_time[:32]),
                self.seconds.eq(self.set_time[32:]),
            ).Else(
                frac.eq(frac_sum[:frac_bits]),
                If(nsec_sum[-1],
                    self.nanoseconds.eq(nsec_sum + int(1e9)),
                    self.seconds.eq(self.seconds - 1),
                ).Elif(~nsec_sub2[-1],
                    self.nanoseconds.eq(nsec_sub2),
                    self.seconds.eq(self.seconds + 2),
                    self.pps.eq(1),
                ).Elif(~nsec_sub[-1],
                    self.nanoseconds.eq(nsec_sub),
                    self.seconds.eq(self.seconds + 1),
                    self.pps.eq(1),
                ).Else(
                    self.nanoseconds.eq(nsec_sum),
                )
            )
        ]
        self.comb += self.time.eq(Cat(self.nanoseconds, self.seconds))

        if with_csr:
            self.add_csr()

    def add_csr(self):
        inc_bits = len(self.tick_inc)
        self._adjust_rate      = CSRStorage(64, atomic_write=True,
            description="Write to set the rate: signed offset from the nominal rate in scaled ppm "
                "(ppm with 16 fractional bits), within +-100%.")
        self._tick_inc         = CSRStatus(inc_bits, reset=self.tick_inc_nominal,
            description=f"Nanoseconds added per clock cycle, with {self.frac_bits} fractional bits.")
        self._time_latch       = CSR()
        self._time_latch.description = "Write to latch the current time into the time register."
        self._time             = CSRStatus(80,
            description="Latched time: seconds in bits 79-32, nanoseconds in bits 31-0.")
        self._set_time         = CSRStorage(80, atomic_write=True,
            description="Time to set: seconds in bits 79-32, nanoseconds in bits 31-0.")
        self._set              = CSR()
        self._set.description  = "Write to load set_time into the clock."
        self._adjust           = CSRStorage(32,
            description="Write to step the clock by this signed number of nanoseconds (< 1s).")

        self.comb += [
            self.rate.eq(self._adjust_rate.storage),
            self.rate_set.eq(self._adjust_rate.re),
            self._tick_inc.status.eq(self.tick_inc),
            self.set.eq(self._set.re),
            self.set_time.eq(self._set_time.storage),
            self.adjust.eq(self._adjust.re),
            self.adjust_nsec.eq(self._adjust.storage),
        ]
        self.sync += If(self._time_latch.re, self._time.status.eq(self.time))


class LiteEthPTPRxTimestamp(LiteXModule):
    """RX Timestamp Latch Helper. Detects first beat of Event/General packets for TSU RX latch."""
    def __init__(self, event_port, general_port):
        self.event_first    = Signal()
        self.general_first  = Signal()
        self.event_msg_type = Signal(4)

        # # #

        event_in_pkt   = Signal()
        general_in_pkt = Signal()

        # Event Port.
        # -----------
        self.sync += [
            self.event_first.eq(0),
            If(event_port.source.valid & event_port.source.ready,
                If(~event_in_pkt,
                    self.event_first.eq(1),
                    self.event_msg_type.eq(event_port.source.data[0:4]),
                    event_in_pkt.eq(1)
                ),
                If(event_port.source.last,
                    event_in_pkt.eq(0)
                )
            )
        ]

        # General Port.
        # -------------
        self.sync += [
            self.general_first.eq(0),
            If(general_port.source.valid & general_port.source.ready,
                If(~general_in_pkt,
                    self.general_first.eq(1),
                    general_in_pkt.eq(1)
                ),
                If(general_port.source.last,
                    general_in_pkt.eq(0)
                )
            )
        ]
