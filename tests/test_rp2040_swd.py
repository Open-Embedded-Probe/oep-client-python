"""rp2040_swd without hardware: the ELF's flash image, the RTT rings on a model memory, addresses, the OpenOCD hook."""
import struct

import pytest

from oep_client import rp2040_swd as rp


def elf(segments):
    """A 32-bit little-endian ELF with PT_LOAD segments [(paddr, bytes)]."""
    ph, data, off = b"", b"", 52 + 32 * len(segments)
    for paddr, b in segments:
        ph += struct.pack("<8I", 1, off + len(data), paddr, paddr, len(b), len(b), 5, 4)
        data += b
    head = b"\x7fELF" + bytes([1, 1, 1]) + bytes(9) + struct.pack("<HHIIIIIHHHHHH", 2, 40, 1, 0, 52, 0, 0, 52, 32,
                                                                       len(segments), 40, 0, 0)
    return head + ph + data


def test_image_of_an_elf_lays_out_the_flash_segments(tmp_path):
    p = tmp_path / "a.elf"
    p.write_bytes(elf([(0x10000000, b"\x01\x02"), (0x10000010, b"\x03"), (0x20000000, b"ram")]))
    img = rp.image_of(str(p))
    assert img == b"\x01\x02" + b"\xff" * 14 + b"\x03"          # the gap erased, RAM's segment left out
    b = tmp_path / "a.bin"
    b.write_bytes(b"raw")
    assert rp.image_of(str(b)) == b"raw"


class Mem:
    def __init__(self):
        self.words = {}

    def read32(self, a):
        return self.words.get(a, 0)

    def write32(self, a, v):
        self.words[a] = v & 0xFFFFFFFF

    def read_block(self, a, n):
        return [self.read32(a + 4 * i) for i in range(n)]

    def write_block(self, a, values):
        for i, v in enumerate(values):
            self.write32(a + 4 * i, v)

    def put(self, a, data):
        data = data + b"\0" * (-len(data) % 4)
        for i in range(0, len(data), 4):
            self.write32(a + i, struct.unpack_from("<I", data, i)[0])

    def get(self, a, n):
        return struct.pack(f"<{(n + 3) // 4}I", *self.read_block(a, (n + 3) // 4))[:n]


def rtt_model(cb=0x20001000, up=0x20002000, down=0x20003000, size=16):
    m = Mem()
    m.put(cb, rp.RTT_ID)
    m.put(cb + 16, struct.pack("<II", 1, 1))
    m.put(cb + 24, struct.pack("<6I", 0, up, size, 0, 0, 0))
    m.put(cb + 48, struct.pack("<6I", 0, down, size, 0, 0, 0))
    return m, cb


def test_rtt_reads_the_up_ring_across_its_end_and_writes_the_down_ring():
    m, cb = rtt_model()
    r = rp.Rtt(m, wait=0)
    assert r.cb == cb and r.up_size == 16
    m.put(0x20002000, b"0123456789abcdef")
    m.write32(cb + 24 + 16, 12)                                # RdOff 12
    m.write32(cb + 24 + 12, 4)                                 # WrOff 4: wrapped
    assert r.read() == b"cdef0123"
    assert m.read32(cb + 24 + 16) == 4 and r.read() == b""
    assert r.write(b"hi") == 2
    assert m.get(0x20003000, 2) == b"hi" and m.read32(cb + 48 + 12) == 2
    m.write32(cb + 48 + 16, 2)                                 # the target has read both
    assert r.write(b"x" * 40) == 15                            # a full ring keeps one slot empty
    assert m.read32(cb + 48 + 12) == (2 + 15) % 16


def test_rtt_up_buffer_need_not_be_word_aligned():
    m, cb = rtt_model(up=0x20002001)
    r = rp.Rtt(m, wait=0)
    m.put(0x20002000, b"_0123456789abcdef")
    m.write32(cb + 24 + 12, 5)
    assert r.read() == b"01234"


@pytest.mark.parametrize("skew", range(4))
@pytest.mark.parametrize("size", (16, 21))
def test_rtt_write_puts_the_line_in_the_ring_and_leaves_every_other_byte(size, skew):
    """Every offset, free room and length, across the ring's end or not, in a buffer word aligned or not."""
    base = 0x20003000
    m, cb = rtt_model(down=base + 8 + skew, size=size)
    r = rp.Rtt(m, wait=0)
    before = bytes(range(0x80, 0x80 + 48))
    for wr in range(size):
        for rd in range(size):
            for n in (0, 1, 2, 3, 4, 5, 7, 8, 11, size - 1, size):
                m.put(base, before)
                m.write32(cb + 48 + 12, wr)
                m.write32(cb + 48 + 16, rd)
                line = bytes(range(1, n + 1))
                took = min(n, (rd - wr - 1) % size)
                want = bytearray(before)
                for i in range(took):
                    want[8 + skew + (wr + i) % size] = line[i]
                assert r.write(line) == took
                assert m.get(base, 48) == want
                assert m.read32(cb + 48 + 12) == (wr + took) % size and m.read32(cb + 48 + 16) == rd


def test_rtt_write_moves_a_line_in_blocks_and_its_offset_last():
    m, cb = rtt_model(size=1024)
    r = rp.Rtt(m, wait=0)
    m.write32(cb + 48 + 12, 1001)                              # not word aligned, and the line passes the ring's end
    m.write32(cb + 48 + 16, 1000)
    calls = []
    for name in ("read32", "read_block", "write32", "write_block"):
        def spy(a, x=None, name=name, do=getattr(Mem, name)):
            calls.append((name, a))
            return do(m, a) if x is None else do(m, a, x)
        setattr(m, name, spy)
    assert r.write(b"z" * 600) == 600
    whole = [c for c in calls if c[0].endswith("block")]
    assert whole == [("read_block", cb + 48 + 12), ("write_block", 0x20003000 + 1000), ("write_block", 0x20003000)]
    assert calls[-1] == ("write32", cb + 48 + 12)


def test_no_control_block_is_an_error():
    with pytest.raises(RuntimeError):
        rp.Rtt(Mem(), wait=0)


def test_address(tmp_path):
    assert rp.parse("oep://80f1b2d835d6/pico") == ("80f1b2d835d6", "pico")
    for bad in ("oep://80f1b2d835d6", "tcp://x/pico", "oep:///pico"):
        with pytest.raises(ValueError):
            rp.parse(bad)


def test_clear_rtt_ids_wipes_the_old_blocks():
    m, cb = rtt_model()
    m.put(0x20010000, rp.RTT_ID)
    assert rp.clear_rtt_ids(m) == 2
    with pytest.raises(RuntimeError):
        rp.Rtt(m, wait=0)


# ---- RP2040 or RP2350: told by the DPIDR, each chip's way in ----------------------------------------------------

class FakeWire:
    """SwdWire.attach: answers the way `chip` would (an RP2040 only to its TARGETSEL, an RP2350 only without)."""

    def __init__(self, chip, dpidr=None):
        self.chip, self.dpidr, self.calls, self.detached = chip, dpidr, [], []

    def attach(self, targetsel=None, pins=None):
        self.calls.append(targetsel)
        if self.chip is rp.RP2040 and targetsel == rp.RP2040.targetsel:
            return 1, self.dpidr or rp.RP2040.dpidr, False
        if self.chip is not rp.RP2040 and targetsel is None:
            return 2, self.dpidr or rp.RP2350.dpidr, True
        raise RuntimeError("failed")

    def detach(self, conn):
        self.detached.append(conn)


def attach_with(wire):
    t = rp.Target.__new__(rp.Target)
    t.wire = wire
    return t._attach((10, 8))


def test_an_rp2040_is_reached_by_its_targetsel_first():
    w = FakeWire(rp.RP2040)
    conn, dpidr, chip = attach_with(w)
    assert chip is rp.RP2040 and w.calls == [rp.RP2040.targetsel]          # never the bare attach: 3 DPs at once


def test_an_rp2350_answers_without_targetsel_and_is_adiv6_at_0x2000():
    w = FakeWire(rp.RP2350, dpidr=0x2C013477)                              # another REVISION: same chip
    conn, dpidr, chip = attach_with(w)
    assert chip is rp.RP2350 and w.calls == [rp.RP2040.targetsel, None]
    assert chip.adiv6 and chip.ap == 0x2000 and chip.ram_end == 0x20082000
    # its AHB-AP comes up non-secure (CSW bit 30) and SRAM / flash then fault: the MEM-AP clears it (Pico 2)
    assert chip.csw_clear == 1 << 30 and rp.RP2040.csw_clear == 0


def test_another_chip_is_named_and_let_go():
    w = FakeWire("other", dpidr=0x6BA02477)
    with pytest.raises(RuntimeError, match="neither an RP2040"):
        attach_with(w)
    assert w.detached == [2]


def test_rtt_searches_the_chips_ram():
    m = Mem()
    m.put(0x20070000, rp.RTT_ID)                                          # above the RP2040's SRAM
    m.put(0x20070000 + 16, struct.pack("<II", 1, 0))
    m.put(0x20070000 + 24, struct.pack("<6I", 0, 0x20071000, 16, 0, 0, 0))
    with pytest.raises(RuntimeError):
        rp.Rtt(m, wait=0)
    assert rp.Rtt(m, wait=0, ram_end=rp.RP2350.ram_end).cb == 0x20070000
    assert rp.clear_rtt_ids(m, rp.RP2350.ram_end) == 1 and m.read32(0x20070000) == 0
