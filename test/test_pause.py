from migen.sim import run_simulation, passive
from liteeth.mac.pause import LiteEthMACPause


def control(dut, quanta, destination=0x0180c2000001, opcode=1, bad=False, words=12, ethertype=0x8808):
    for i in range(words):
        yield dut.control_sink.valid.eq(1)
        yield dut.control_sink.target_mac.eq(destination)
        yield dut.control_sink.ethernet_type.eq(ethertype)
        yield dut.control_sink.data.eq(((opcode & 255) << 8) | ((quanta >> 8) << 16) |
                                       ((quanta & 255) << 24) if i == 0 else 0)
        yield dut.control_sink.last.eq(i == words-1)
        yield dut.control_sink.error.eq(bad and i == words-1)
        yield
    yield dut.control_sink.valid.eq(0)
    yield dut.control_sink.error.eq(0)
    yield


def test_tx_pause_resume_stable_under_stall():
    dut = LiteEthMACPause(0x10e2d5000000, 50e6)
    def stimulus():
        yield dut.command_source.ready.eq(0)
        yield dut.request.eq(1)
        for _ in range(8):yield
        assert (yield dut.command_source.valid)
        assert (yield dut.command_source.quanta) == 4096
        assert (yield dut.command_source.destination) == 0x0180c2000001
        yield dut.request.eq(0)
        for _ in range(8):
            yield
            assert (yield dut.command_source.valid)
            assert (yield dut.command_source.quanta) == 4096
        yield dut.command_source.ready.eq(1)
        for _ in range(10):yield
        assert (yield dut.tx_frames) == 2
        assert (yield dut.tx_resumes) == 1
    run_simulation(dut, stimulus())


def test_rx_pause_blocks_new_frames_but_not_control():
    dut = LiteEthMACPause(0x10e2d5000000, 50e6)
    def stimulus():
        yield dut.source.ready.eq(1)
        yield dut.command_source.ready.eq(1)
        yield from control(dut, 100)
        for _ in range(2):yield
        assert (yield dut.remote_active)
        yield dut.sink.valid.eq(1)
        yield dut.sink.first.eq(1)
        yield dut.sink.last.eq(1)
        yield dut.sink.data.eq(0x12345678)
        for _ in range(20):
            yield
            assert not (yield dut.sink.ready)
        yield dut.request.eq(1)
        for _ in range(10):yield
        assert (yield dut.tx_frames) == 1
        assert (yield dut.remote_active)
        yield dut.request.eq(0)
        yield from control(dut, 0, destination=0x10e2d5000000)
        for _ in range(10):yield
        assert not (yield dut.remote_active)
        assert (yield dut.rx_frames) == 2
        assert (yield dut.rx_resumes) == 1
        assert (yield dut.tx_resumes) == 1
    run_simulation(dut, stimulus())


def test_bad_control_is_ignored_and_timer_expires():
    dut = LiteEthMACPause(0x10e2d5000000, 50e6)
    def stimulus():
        yield from control(dut, 100, bad=True)
        yield from control(dut, 100, opcode=2)
        yield from control(dut, 100, destination=0x123456789abc)
        assert not (yield dut.remote_active)
        assert (yield dut.rx_frames) == 0
        yield from control(dut, 2)
        assert (yield dut.remote_active)
        for _ in range(48):yield
        assert (yield dut.remote_active)
        for _ in range(8):yield
        assert not (yield dut.remote_active)
    run_simulation(dut, stimulus())


def test_long_pressure_is_refreshed():
    dut = LiteEthMACPause(0x10e2d5000000, 2e6)
    def stimulus():
        yield dut.source.ready.eq(1)
        yield dut.command_source.ready.eq(1)
        yield dut.request.eq(1)
        for _ in range(2020):yield
        assert (yield dut.tx_frames) == 2
        assert (yield dut.tx_resumes) == 0
    run_simulation(dut, stimulus())


def test_truncated_or_wrong_ethertype_control_is_ignored():
    dut = LiteEthMACPause(0x10e2d5000000, 50e6)
    def stimulus():
        yield from control(dut, 100, words=1)
        yield from control(dut, 100, words=11)
        yield from control(dut, 100, ethertype=0x0800)
        assert not (yield dut.remote_active)
        assert (yield dut.rx_frames) == 0
        yield from control(dut, 100)
        assert (yield dut.remote_active)
        assert (yield dut.rx_frames) == 1
    run_simulation(dut, stimulus())
