import math
import zlib

import pytest
from migen import Module
from migen.sim import passive, run_simulation

from liteeth.mac.pause import LiteEthMACPause, LiteEthMACPausePHY
from liteeth.phy.parallel.xgmii import LiteEthPHYXGMIIPads, LiteEthPHYXGMIITX
from test.test_pause import control
from test.test_xgmii_phy import XGMIICollector


MAC = 0x10e2d5000000


@pytest.mark.parametrize('line_rate', [1e9, 10e9])
@pytest.mark.parametrize('dw', [32, 64])
@pytest.mark.parametrize('clk_freq', [50e6, 125e6, 156.25e6])
def test_quanta_duration_at_both_rates(line_rate, dw, clk_freq):
    dut = LiteEthMACPause(MAC, clk_freq, line_rate=line_rate, dw=dw)
    active_cycles = []
    cycles = math.ceil(9 * 512 * clk_freq / line_rate)

    def stimulus():
        yield from control(dut, 9, words=math.ceil(46 / (dw // 8)))
        for _ in range(cycles + 10):
            yield
        assert (yield dut.rx_frames) == 1
        assert not (yield dut.remote_active)

    @passive
    def monitor():
        while True:
            if (yield dut.remote_active):
                active_cycles.append(1)
            yield

    run_simulation(dut, [stimulus(), monitor()])
    assert len(active_cycles) == cycles


@pytest.mark.parametrize('line_rate,clk_freq', [(1e9, 2e6), (10e9, 20e6)])
def test_refresh_precedes_default_lease_expiry(line_rate, clk_freq):
    dut = LiteEthMACPause(MAC, clk_freq, line_rate=line_rate)
    commands = []
    interval = int(clk_freq * 1e6 / line_rate)

    def stimulus():
        yield dut.command_source.ready.eq(1)
        yield dut.request.eq(1)
        for _ in range(2 * interval + 20):
            yield
        yield dut.request.eq(0)
        for _ in range(10):
            yield

    @passive
    def monitor():
        cycle = 0
        while True:
            if (yield dut.command_source.valid) and (yield dut.command_source.ready):
                commands.append((cycle, (yield dut.command_source.quanta)))
            cycle += 1
            yield

    run_simulation(dut, [stimulus(), monitor()])
    assert [quanta for _, quanta in commands] == [4096, 4096, 4096, 0]
    assert commands[1][0] - commands[0][0] == interval
    assert commands[2][0] - commands[1][0] == interval
    assert interval / clk_freq < 4096 * 512 / line_rate


@pytest.mark.parametrize('dw', [8, 64])
@pytest.mark.parametrize('quanta', [0, 0x1234, 0xffff])
@pytest.mark.parametrize('stalls', [False, True])
def test_wire_framing_crc_and_priority_at_both_widths(dw, quanta, stalls):
    dut = LiteEthMACPausePHY(MAC, dw=dw)
    received = []
    beats = []

    def stimulus():
        yield dut.remote_active.eq(1)
        yield dut.sink.valid.eq(1)
        yield dut.sink.data.eq(0xaa)
        yield dut.sink.last.eq(1)
        yield dut.control_sink.valid.eq(1)
        yield dut.control_sink.destination.eq(0x0180c2000001)
        yield dut.control_sink.quanta.eq(quanta)
        yield
        while not (yield dut.control_sink.ready):
            yield
        yield dut.control_sink.valid.eq(0)
        for _ in range(170):
            yield
            assert not (yield dut.sink.ready)
        assert (yield dut.tx_frames) == 1
        assert (yield dut.tx_resumes) == (quanta == 0)

    @passive
    def monitor():
        cycle = 0
        held = None
        while True:
            valid = (yield dut.source.valid)
            ready = (yield dut.source.ready)
            payload = ((yield dut.source.data), (yield dut.source.be),
                       (yield dut.source.first), (yield dut.source.last))
            if held is not None:
                assert valid and payload == held
            held = payload if valid and not ready else None
            if valid and ready:
                data, be, first, last = payload
                beats.append((cycle, first, last))
                assert be == (1 << (dw // 8)) - 1
                received.extend(data.to_bytes(dw // 8, 'little'))
            yield dut.source.ready.eq(not stalls or cycle % 5 != 0)
            cycle += 1
            yield

    run_simulation(dut, [stimulus(), monitor()])
    body = bytes.fromhex('0180c200000110e2d500000088080001') + quanta.to_bytes(2, 'big') + bytes(42)
    expected = b'\x55' * 7 + b'\xd5' + body + zlib.crc32(body).to_bytes(4, 'little')
    assert bytes(received) == expected
    assert len(beats) == 72 // (dw // 8)
    assert [first for _, first, _ in beats] == [1] + [0] * (len(beats) - 1)
    assert [last for _, _, last in beats] == [0] * (len(beats) - 1) + [1]
    if not stalls:
        assert beats[-1][0] - beats[0][0] == len(beats) - 1


@pytest.mark.parametrize('dic', [False, True])
def test_10g_xgmii_control_and_data_interframe_gaps(dic):
    dut = Module()
    pads = LiteEthPHYXGMIIPads()
    dut.submodules.pause = pause = LiteEthMACPausePHY(MAC, dw=64)
    dut.submodules.phy = phy = LiteEthPHYXGMIITX(pads, dw=64, dic=dic)
    dut.comb += pause.source.connect(phy.sink)
    collector = XGMIICollector(min_interframegap=12, tolerate_dic=dic)
    body = bytes.fromhex('0180c200000110e2d500000088080001') + bytes(44)
    ordinary = b'\x55' * 7 + b'\xd5' + body + zlib.crc32(body).to_bytes(4, 'little')

    def stimulus():
        yield pause.remote_active.eq(1)
        for quanta in [0x1234, 0]:
            yield pause.control_sink.valid.eq(1)
            yield pause.control_sink.destination.eq(0x0180c2000001)
            yield pause.control_sink.quanta.eq(quanta)
            yield
            while not (yield pause.control_sink.ready):
                yield
            yield pause.control_sink.valid.eq(0)
            yield
        for _ in range(20):
            yield
        yield pause.remote_active.eq(0)
        for i in range(9):
            yield pause.sink.valid.eq(1)
            yield pause.sink.data.eq(int.from_bytes(ordinary[i*8:(i+1)*8], 'little'))
            yield pause.sink.be.eq(0xff)
            yield pause.sink.first.eq(i == 0)
            yield pause.sink.last.eq(i == 8)
            yield
            while not (yield pause.sink.ready):
                yield
        yield pause.sink.valid.eq(0)
        for _ in range(30):
            yield

    @passive
    def monitor():
        yield from collector.collect(pads)

    run_simulation(dut, [stimulus(), monitor()])
    assert len(collector.packets) == 3
    for frame, quanta in zip(collector.packets, [0x1234, 0, 0]):
        frame = bytes(frame)
        assert frame[:8] == b'\x55' * 7 + b'\xd5'
        assert frame[24:26] == quanta.to_bytes(2, 'big')
        assert frame[68:] == zlib.crc32(frame[8:68]).to_bytes(4, 'little')
    assert len(collector.interframegaps) == 3


@pytest.mark.parametrize('line_rate,clk_freq', [(100e6, 50e6), (10e9, 10e6)])
def test_invalid_rate_or_insufficient_timer_clock(line_rate, clk_freq):
    with pytest.raises(ValueError):
        LiteEthMACPause(MAC, clk_freq, line_rate=line_rate)


@pytest.mark.parametrize('line_rate', [1e9, 10e9])
@pytest.mark.parametrize('dw', [32, 64])
def test_receive_errors_truncation_and_zero_quanta_resume(line_rate, dw):
    dut = LiteEthMACPause(MAC, 125e6, line_rate=line_rate, dw=dw)
    words = math.ceil(46 / (dw // 8))

    def stimulus():
        yield dut.source.ready.eq(1)
        yield from control(dut, 0xffff, words=words - 1)
        yield from control(dut, 0xffff, words=words, bad=True)
        yield from control(dut, 0xffff, words=words, opcode=2)
        yield from control(dut, 0xffff, words=words, destination=0x123456789abc)
        assert (yield dut.rx_frames) == 0
        assert not (yield dut.remote_active)
        yield from control(dut, 0xffff, words=words)
        assert (yield dut.remote_active)
        yield dut.sink.valid.eq(1)
        yield dut.sink.first.eq(1)
        yield dut.sink.last.eq(1)
        for _ in range(20):
            yield
            assert not (yield dut.sink.ready)
        yield from control(dut, 0, words=words, destination=MAC)
        resumed = False
        for _ in range(5):
            yield
            resumed |= bool((yield dut.sink.ready))
        assert not (yield dut.remote_active)
        assert resumed
        assert (yield dut.rx_frames) == 2
        assert (yield dut.rx_resumes) == 1

    run_simulation(dut, stimulus())
