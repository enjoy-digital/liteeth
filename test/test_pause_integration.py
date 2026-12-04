from types import SimpleNamespace

import pytest
from migen import *
from migen.fhdl import verilog
from migen.sim import run_simulation, passive
from litex.soc.interconnect import stream
from liteeth.common import eth_phy_description
from liteeth.mac import LiteEthMAC
from liteeth.mac.pause import LiteEthMACPausePHY


def mac(dw=32, phy_dw=8, buffered=True, preamble=True, interface="crossbar", integrated_ifg=False):
    phy = SimpleNamespace(dw=phy_dw, sink=stream.Endpoint(eth_phy_description(phy_dw)),
                          source=stream.Endpoint(eth_phy_description(phy_dw)), integrated_ifg_inserter=integrated_ifg)
    return LiteEthMAC(phy, dw=dw, interface=interface, with_preamble_crc=preamble,
                      with_store_and_forward=buffered, sys_clk_freq=50e6)


@pytest.mark.parametrize('options', [dict(dw=8), dict(phy_dw=64), dict(buffered=False),
                                     dict(preamble=False), dict(interface='wishbone')])
def test_unsupported_mac_is_rejected_without_enabling_pause(options):
    dut = mac(**options)
    with pytest.raises(ValueError):
        dut.add_pause(0x10e2d5000000, 50e6)
    assert dut._pause_control is None


def test_unsupported_line_rate_is_rejected():
    dut = mac()
    with pytest.raises(ValueError, match='1 Gb/s or 10 Gb/s'):
        dut.add_pause(0x10e2d5000000, 50e6, line_rate=100e6)
    assert dut._pause_control is None


@pytest.mark.parametrize('line_rate,phy_dw', [(1e9, 8), (10e9, 64)])
@pytest.mark.parametrize('dw', [32, 64])
@pytest.mark.parametrize('integrated_ifg', [False, True])
def test_pause_enabled_elaboration_and_duplicate_rejected(line_rate, phy_dw, dw, integrated_ifg):
    dut = mac(dw=dw, phy_dw=phy_dw, integrated_ifg=integrated_ifg)
    dut.add_pause(0x10e2d5000000, 50e6, line_rate=line_rate)
    # The gate must follow the ordinary FIFO, and precede the gap or PHY.
    from liteeth.mac.gap import LiteEthMACGap
    from litex.soc.interconnect.packet import PacketFIFO
    pipeline = dut.core.tx_datapath.pipeline
    gate = pipeline.index(dut.core.tx_datapath.pause)
    assert any(isinstance(stage, PacketFIFO) for stage in pipeline[:gate])
    assert isinstance(pipeline[gate + 1], LiteEthMACGap) if not integrated_ifg else gate == len(pipeline) - 2
    with pytest.raises(ValueError, match='already enabled'):
        dut.add_pause(0x10e2d5000000, 50e6)
    # Elaborate the complete crossbar, CDC, wire gate and reset connections.
    output = str(verilog.convert(dut))
    assert 'module top' in output


@pytest.mark.parametrize('dw', [8, 64])
def test_pause_does_not_cut_an_in_progress_frame(dw):
    dut = LiteEthMACPausePHY(0x10e2d5000000, dw=dw)
    data = []
    def stimulus():
        yield dut.sink.valid.eq(1)
        yield dut.sink.first.eq(1)
        yield dut.sink.last.eq(0)
        yield dut.sink.data.eq(0x11)
        yield
        while not (yield dut.sink.ready): yield
        yield dut.remote_active.eq(1)
        yield dut.sink.first.eq(0)
        yield dut.sink.last.eq(1)
        yield dut.sink.data.eq(0x22)
        yield
        yield dut.sink.first.eq(1)
        yield dut.sink.data.eq(0x33)
        for _ in range(8): yield
        assert data == [0x11, 0x22]
        yield dut.remote_active.eq(0)
        yield
        while not (yield dut.sink.ready): yield
        yield dut.sink.valid.eq(0)
        for _ in range(4): yield
        assert data == [0x11, 0x22, 0x33]
    @passive
    def output():
        while True:
            yield dut.source.ready.eq(1)
            yield
            if (yield dut.source.valid) and (yield dut.source.ready):
                data.append((yield dut.source.data))
    run_simulation(dut, [stimulus(), output()])


@pytest.mark.parametrize('dw', [8, 64])
def test_reset_aborts_a_control_frame_and_accepts_new_work(dw):
    dut = ResetInserter()(LiteEthMACPausePHY(0x10e2d5000000, dw=dw))
    data = []
    def stimulus():
        yield dut.control_sink.valid.eq(1)
        yield dut.control_sink.quanta.eq(4096)
        yield dut.control_sink.destination.eq(0x0180c2000001)
        yield
        while not (yield dut.control_sink.ready): yield
        yield dut.control_sink.valid.eq(0)
        for _ in range(5): yield
        assert data and len(data) < 72
        yield dut.reset.eq(1)
        yield
        yield dut.reset.eq(0)
        for _ in range(4): yield
        count = len(data)
        for _ in range(5): yield
        assert len(data) == count
        yield dut.sink.valid.eq(1)
        yield dut.sink.first.eq(1)
        yield dut.sink.last.eq(1)
        yield dut.sink.data.eq(0xab)
        yield
        while not (yield dut.sink.ready): yield
        yield dut.sink.valid.eq(0)
        for _ in range(4): yield
        assert data[count:] == [0xab]
    @passive
    def output():
        while True:
            yield dut.source.ready.eq(1)
            yield
            if (yield dut.source.valid) and (yield dut.source.ready):
                data.append((yield dut.source.data))
    run_simulation(dut, [stimulus(), output()])
