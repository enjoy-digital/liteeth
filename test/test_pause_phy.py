import zlib
from migen.sim import run_simulation, passive
from liteeth.mac.pause import LiteEthMACPausePHY


def test_wire_pause_crc_and_priority_while_remote_paused():
    dut = LiteEthMACPausePHY(0x10e2d5000000)
    data = []
    def stimulus():
        yield dut.remote_active.eq(1)
        yield dut.sink.valid.eq(1)
        yield dut.sink.first.eq(1)
        yield dut.sink.last.eq(1)
        yield dut.sink.data.eq(0xaa)
        for _ in range(10):
            yield
            assert not (yield dut.sink.ready)
        yield dut.control_sink.quanta.eq(0x1234)
        yield dut.control_sink.destination.eq(0x0180c2000001)
        yield dut.control_sink.valid.eq(1)
        yield
        while not (yield dut.control_sink.ready):yield
        yield dut.control_sink.valid.eq(0)
        for _ in range(140):yield
        assert (yield dut.tx_frames) == 1
        assert len(data) == 72
        frame = bytes(data)
        assert frame[:8] == b'\x55'*7 + b'\xd5'
        expected = bytes.fromhex('0180c200000110e2d5000000880800011234') + bytes(42)
        assert frame[8:68] == expected
        assert frame[68:] == zlib.crc32(expected).to_bytes(4, 'little')
        yield dut.remote_active.eq(0)
        for _ in range(10):yield
        assert data[72:] and set(data[72:]) == {0xaa}
    @passive
    def monitor():
        tick = 0
        while True:
            yield dut.source.ready.eq(tick % 5 != 0)
            if (yield dut.source.valid) and (yield dut.source.ready):
                data.append((yield dut.source.data))
            yield
            tick += 1
    run_simulation(dut, [stimulus(), monitor()])
