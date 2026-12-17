"""UsbAsyncStream closes cleanly: the IN transfers are cancelled and taken back by the event thread before the handle and
the context go (closing with transfers out hung the process at exit or aborted libusb), and close is hooked to exit."""

import atexit
import sys
import threading
import time
import types

import pytest


class FakeUsb1(types.ModuleType):
    TRANSFER_COMPLETED, TRANSFER_TIMED_OUT, TRANSFER_CANCELLED = 0, 2, 3

    class USBError(Exception):
        pass

    class USBErrorInterrupted(USBError):
        pass


usb1 = FakeUsb1("usb1")


class Transfer:
    def __init__(self, ctx):
        self.ctx, self.status, self.out = ctx, None, False

    def setBulk(self, ep, size, callback, timeout):
        self.callback = callback

    def submit(self):
        self.out = True

    def cancel(self):
        self.ctx.pending.append(self)                  # comes back as cancelled on a later event pass, like libusb

    def getStatus(self):
        return self.status


class Context:
    def __init__(self):
        self.pending, self.lock, self.closed = [], threading.Lock(), False

    def handleEventsTimeout(self, t):
        import time
        time.sleep(0.005)
        while self.pending:
            tr = self.pending.pop(0)
            tr.out, tr.status = False, usb1.TRANSFER_CANCELLED
            tr.callback(tr)

    def close(self):
        self.closed = True


class Handle:
    def __init__(self, ctx):
        self.ctx, self.transfers, self.closed_with_out = ctx, [], None

    def getTransfer(self):
        t = Transfer(self.ctx)
        self.transfers.append(t)
        return t

    def releaseInterface(self, n):
        pass

    def close(self):
        self.closed_with_out = sum(t.out for t in self.transfers)


@pytest.fixture
def stream(monkeypatch):
    monkeypatch.setitem(sys.modules, "usb1", usb1)
    from oep_client import usb_stream
    ctx = Context()
    h = Handle(ctx)
    s = usb_stream.UsbAsyncStream(ctx, h, 0x81, 0x01, 0)
    return s, ctx, h


def test_close_takes_every_transfer_back_before_the_handle_goes(stream):
    s, ctx, h = stream
    s.close()
    assert h.closed_with_out == 0 and ctx.closed and not s._events.is_alive()
    s.close()                                          # twice (atexit after an explicit close): nothing more


def test_close_is_hooked_to_exit(stream, monkeypatch):
    s, ctx, h = stream
    calls = []
    monkeypatch.setattr(atexit, "unregister", lambda f: calls.append(f))
    s.close()
    assert calls == [s.close]                          # it was registered, and an explicit close takes it off


def test_a_completed_transfer_goes_out_again_and_is_counted(stream):
    """A transfer back with data: copied out and submitted again; stats() counts it, the fewest out at a callback and
    the bytes waiting."""
    s, ctx, h = stream
    t = h.transfers[0]
    t.status, t.out = usb1.TRANSFER_COMPLETED, False
    t.getActualLength = lambda: 3
    t.getBuffer = lambda: bytearray(b"abcdef")
    t.callback(t)
    st = s.stats()
    assert t.out and st["callbacks"] == 1 and st["inflight_min"] == s.depth - 1 and st["bytes"] == 3
    assert st["buffered_max"] == 3 and s.read(10) == b"abc"
    s.close()
    assert h.closed_with_out == 0


def test_the_transfers_size_and_depth_are_the_callers(monkeypatch):
    monkeypatch.setitem(sys.modules, "usb1", usb1)
    from oep_client import usb_stream
    ctx = Context()
    h = Handle(ctx)
    s = usb_stream.UsbAsyncStream(ctx, h, 0x81, 0x01, 0, urb_size=256 * 1024, depth=32)
    assert len(h.transfers) == 32 and s.stats()["urb_size"] == 256 * 1024
    s.close()


class FakeProcess:
    def __init__(self, thread):
        self.thread = thread

    def join(self, timeout=None):
        self.thread.join(timeout)

    def is_alive(self):
        return self.thread.is_alive()

    def kill(self):
        pass


def test_the_process_stream_reads_what_its_process_sends_and_writes_through_it():
    """UsbProcessStream: the data the process sends is read as one stream; a write is the process's (its answer is
    write's); stats are the process's; close ends it."""
    import multiprocessing as mp
    import os
    from oep_client import usb_stream
    data_parent, data_child = os.pipe()
    cmd_parent, cmd_child = mp.Pipe()
    written = []

    def child():
        os.write(data_child, b"abc")
        os.write(data_child, b"def")
        while True:
            kind, arg = cmd_child.recv()
            if kind == "close":
                os.close(data_child)
                return
            if kind == "write":
                written.append(arg)
                cmd_child.send(("ok", len(arg)))
            elif kind == "stats":
                cmd_child.send(("ok", {"callbacks": 7}))

    t = threading.Thread(target=child, daemon=True)
    t.start()
    s = usb_stream.UsbProcessStream(FakeProcess(t), data_parent, cmd_parent, 512)
    s.timeout = 1.0
    got = b""
    while len(got) < 6:
        got += s.read(10)
    assert got == b"abcdef" and s.write(b"xy") == 2 and written == [b"xy"] and s.stats() == {"callbacks": 7}
    s.close()
    assert not t.is_alive()
    with pytest.raises(OSError):
        s.write(b"z")
    s.close()


def test_the_process_side_sends_what_came_in_and_answers_requests(monkeypatch):
    """_child (the process's body) on a fake UsbAsyncStream: ready with the OUT packet size, the IN bytes sent in
    order however they came, a write answered with its count, an error as ("err", ...), close closes the device."""
    import multiprocessing as mp
    from oep_client import usb_stream

    class Fake:
        out_packet = 64
        backlog_max = 1 << 20

        def __init__(self):
            self._cond, self._buffer, self.closed = threading.Condition(), bytearray(), False

        def write(self, data):
            if data == b"bad":
                raise ValueError("no")
            return len(data)

        def stats(self):
            return {"callbacks": 1}

        def take_locked(self, n):
            out = bytes(self._buffer[:n])
            del self._buffer[:n]
            return out

        def take_all_locked(self):
            return self.take_locked(len(self._buffer)), []

        def release_held(self):
            pass

        def close(self):
            self.closed = True

    import os
    fake = Fake()
    monkeypatch.setattr(usb_stream.UsbAsyncStream, "open", classmethod(lambda cls, *a, **k: fake))
    data_parent, data_child = os.pipe()
    cmd_parent, cmd_child = mp.Pipe()
    t = threading.Thread(target=usb_stream._child, args=(1, 2, None, None, None, None, data_child, cmd_child), daemon=True)
    t.start()
    assert cmd_parent.recv() == ("ready", 64)
    for part in (b"ab", b"cd", b"e"):
        with fake._cond:
            fake._buffer += part
            fake._cond.notify_all()
    got = b""
    while len(got) < 5:
        got += os.read(data_parent, 100)
    assert got == b"abcde"
    cmd_parent.send(("write", b"xyz"))
    assert cmd_parent.recv() == ("ok", 3)
    cmd_parent.send(("write", b"bad"))
    assert cmd_parent.recv()[0] == "err"
    cmd_parent.send(("stats", None))
    kind, st = cmd_parent.recv()
    assert kind == "ok" and st["callbacks"] == 1 and st["split_dropped_frames"] == st["split_dropped_bytes"] == 0
    assert "split_waiting_max" in st
    cmd_parent.send(("close", None))
    t.join(2.0)
    assert not t.is_alive() and fake.closed
    assert os.read(data_parent, 100) == b""             # its end of the pipe closed
    os.close(data_parent)


def test_a_submit_usbfs_refuses_leaves_the_depth_at_what_it_took(monkeypatch):
    """usbfs' memory (usbfs_memory_mb) refusing the 11th transfer: the stream runs on 10; refusing the first: raised."""
    monkeypatch.setitem(sys.modules, "usb1", usb1)
    from oep_client import usb_stream

    for room, ok in ((10, True), (0, False)):
        ctx = Context()
        h = Handle(ctx)
        taken = []

        def submit(self, taken=taken, room=room):
            if len(taken) >= room:
                raise usb1.USBError("no memory")
            taken.append(self)
            self.out = True

        monkeypatch.setattr(Transfer, "submit", submit)
        if ok:
            s = usb_stream.UsbAsyncStream(ctx, h, 0x81, 0x01, 0)
            assert s.depth == 10 and s.stats()["depth"] == 10
            s.close()
        else:
            with pytest.raises(usb1.USBError):
                usb_stream.UsbAsyncStream(ctx, h, 0x81, 0x01, 0)


def test_the_usb_stream_is_a_process_by_default_and_a_thread_when_asked(monkeypatch):
    """_open_usb_stream (POSIX): UsbProcessStream by default; OEP_USB_STREAM=thread, or a process that does not run
    (ChildProcessError), UsbAsyncStream. A device that is not there is not retried on the thread."""
    import os
    from oep_client import link, usb_stream
    monkeypatch.setitem(sys.modules, "usb1", usb1)
    monkeypatch.setattr(os, "name", "posix")
    opened = []
    monkeypatch.setattr(usb_stream.UsbAsyncStream, "open", classmethod(lambda cls, *a, **k: opened.append("thread") or "t"))
    process = {"raise": None}

    def proc_open(cls, *a, **k):
        opened.append("process")
        if process["raise"]:
            raise process["raise"]
        return "p"

    monkeypatch.setattr(usb_stream.UsbProcessStream, "open", classmethod(proc_open))
    monkeypatch.delenv("OEP_USB_STREAM", raising=False)
    assert link._open_usb_stream("vendor", 1, 2, None) == "p" and opened == ["process"]
    monkeypatch.setenv("OEP_USB_STREAM", "thread")
    opened.clear()
    assert link._open_usb_stream("vendor", 1, 2, None) == "t" and opened == ["thread"]
    monkeypatch.delenv("OEP_USB_STREAM")
    opened.clear()
    process["raise"] = ChildProcessError("no")
    with pytest.warns(RuntimeWarning):
        assert link._open_usb_stream("vendor", 1, 2, None) == "t"
    assert opened == ["process", "thread"]
    opened.clear()
    process["raise"] = FileNotFoundError("no USB device")
    with pytest.raises(FileNotFoundError):
        link._open_usb_stream("vendor", 1, 2, None)
    assert opened == ["process"]



def test_a_full_backlog_holds_the_transfers_until_read_takes_it_under_half(monkeypatch):
    """Past backlog_max a transfer back with data is held, not sent out again (the kernel then takes no more and the
    probe drops whole frames, core §10.4); read() taking the backlog under half sends the held ones out again. Close
    with some held still ends with nothing out."""
    monkeypatch.setitem(sys.modules, "usb1", usb1)
    from oep_client import usb_stream
    ctx = Context()
    h = Handle(ctx)
    s = usb_stream.UsbAsyncStream(ctx, h, 0x81, 0x01, 0, depth=4, backlog_max=8)

    def back(t, data):
        t.status, t.out = usb1.TRANSFER_COMPLETED, False
        t.getActualLength = lambda: len(data)
        t.getBuffer = lambda: bytearray(data)
        t.callback(t)
    a, b, c, d = h.transfers
    back(a, b"12345")                                  # 5 waiting: out again
    back(b, b"6789")                                   # 9 > 8: held
    back(c, b"x")                                      # still full: held
    assert a.out and not b.out and not c.out and s.stats()["holds"] == 2 and s.stats()["held_max"] == 2
    s.timeout = 0.1
    assert s.read(4) == b"1234"                         # 6 waiting: not under half yet
    assert not b.out and not c.out
    assert s.read(4) == b"5678"                         # 2 waiting: out again
    assert b.out and c.out and s._held == []
    back(b, b"y")
    back(c, b"z")                                       # 4 waiting
    back(d, b"123456")                                  # 10: held
    assert not d.out
    s.close()
    assert h.closed_with_out == 0 and not s._events.is_alive()


def test_the_process_stream_stops_taking_the_pipe_while_its_buffer_is_full(monkeypatch):
    """UsbProcessStream holds BUFFER_MAX at most: past it the pipe waits (the process then holds the bytes, then its
    transfers), and read() taking some lets it go on."""
    import multiprocessing as mp
    import os
    from oep_client import usb_stream
    data_parent, data_child = os.pipe()
    cmd_parent, cmd_child = mp.Pipe()

    def child():
        while True:
            kind, _ = cmd_child.recv()
            if kind == "close":
                os.close(data_child)
                return
    monkeypatch.setattr(usb_stream.UsbProcessStream, "BUFFER_MAX", 15)
    monkeypatch.setattr(usb_stream.UsbProcessStream, "READ_MOST", 10)   # a read of the pipe takes 10 at most
    t = threading.Thread(target=child, daemon=True)
    t.start()
    s = usb_stream.UsbProcessStream(FakeProcess(t), data_parent, cmd_parent, 512)
    os.write(data_child, b"x" * 40)
    s.timeout = 1.0
    assert s.read(1) == b"x"                            # 10, then 20 (past 15): the rest waits in the pipe
    assert s.in_waiting == 19
    assert s.read(15) == b"x" * 15
    assert s.in_waiting == 14                           # 4 left, under 15: 10 more taken
    assert s.read_available() == b"x" * 14 + b"x" * 10  # under 15 again: 10 more, then handed over whole
    s.close()


def test_the_backlog_is_chosen_by_oep_usb_backlog_mb(monkeypatch):
    """OEP_USB_BACKLOG_MB (MiB) sets the backlog when the caller gives none; unset, BACKLOG_MAX; not a whole number
    from 1, ValueError. The process stream passes it to its process, which reads no environment of its own."""
    from oep_client import usb_stream
    monkeypatch.delenv("OEP_USB_BACKLOG_MB", raising=False)
    assert usb_stream.backlog_bytes(7) == 7
    monkeypatch.setenv("OEP_USB_BACKLOG_MB", "512")
    assert usb_stream.backlog_bytes(7) == 512 * 1024 * 1024
    for bad in ("0", "-1", "1.5", "big"):
        monkeypatch.setenv("OEP_USB_BACKLOG_MB", bad)
        with pytest.raises(ValueError):
            usb_stream.backlog_bytes(7)
    monkeypatch.setenv("OEP_USB_BACKLOG_MB", "256")
    monkeypatch.setitem(sys.modules, "usb1", usb1)
    ctx = Context()
    s = usb_stream.UsbAsyncStream(ctx, Handle(ctx), 0x81, 0x01, 0, depth=4)
    try:
        assert s.backlog_max == 256 * 1024 * 1024
    finally:
        s.close()
    ctx = Context()
    s = usb_stream.UsbAsyncStream(ctx, Handle(ctx), 0x81, 0x01, 0, depth=4, backlog_max=8)
    try:
        assert s.backlog_max == 8
    finally:
        s.close()


def test_the_process_stream_hands_its_backlog_to_its_process(monkeypatch):
    """UsbProcessStream.open gives its process the backlog chosen here (backlog_max=, else OEP_USB_BACKLOG_MB)."""
    import subprocess
    from oep_client import usb_stream
    seen = []

    def popen(args, **kw):
        seen.append(args)
        raise OSError("not run")

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setenv("OEP_USB_BACKLOG_MB", "128")
    with pytest.raises(ChildProcessError):
        usb_stream.UsbProcessStream.open(1, 2)
    with pytest.raises(ChildProcessError):
        usb_stream.UsbProcessStream.open(1, 2, backlog_max=9)
    assert [a[8] for a in seen] == [str(128 * 1024 * 1024), "9"]


def _frame(role: int, body: bytes = b"") -> bytes:
    import struct
    return struct.pack("<H", 1 + len(body)) + bytes([role]) + body


def test_the_split_puts_answers_ahead_of_data_and_drops_data_past_its_limit():
    """_Split: a result or an event goes out before data frames still waiting; data frames past the limit are dropped
    whole (counted); a frame split across chunks is put together; every frame keeps its length prefix."""
    from oep_client import registry as reg
    from oep_client import usb_stream
    data, result, event = reg.ROLES["data"], reg.ROLES["result"], reg.ROLES["event"]
    d1, d2, d3 = _frame(data, b"a" * 10), _frame(data, b"b" * 10), _frame(data, b"c" * 10)
    r1, e1 = _frame(result, b"ok"), _frame(event, b"ev")
    sp = usb_stream._Split(limit=len(d1) + len(d2))
    stream = d1 + d2 + r1 + d3 + e1
    sp.feed(stream[:5], [0])
    sp.feed(stream[5:])
    assert sp.next_chunk(1 << 20, 0) == r1 + e1
    assert sp.next_chunk(len(d1), 0) == d1          # data by whole frames, up to `most` (one at least)
    assert sp.next_chunk(1 << 20, 0) == d2
    assert sp.next_chunk(1 << 20, 0) == b""
    assert sp.stats() == {"split_dropped_frames": 1, "split_dropped_bytes": len(d3),
                          "split_waiting_max": len(d1) + len(d2)}     # what the host fell behind by at most


def test_the_split_passes_bytes_that_are_not_frames_on_in_order_until_the_input_is_quiet():
    """Bytes whose role is unknown (a start inside a frame) go on unsplit, in order, ahead of data; where a quiet spell
    ended (quiet_at, timed as the transfers came back) the next byte starts a frame again. A frame half read waits for
    its rest, however late it is taken and whatever quiet spell the host saw inside it."""
    from oep_client import registry as reg
    from oep_client import usb_stream
    data, result = reg.ROLES["data"], reg.ROLES["result"]
    sp = usb_stream._Split(limit=1 << 20)
    junk = b"\x05\x00\x7f" + b"xyz" + _frame(data, b"d")
    sp.feed(junk)
    assert sp.next_chunk(1 << 20, 0) == junk
    sp.feed(_frame(result, b"r"))                    # no quiet spell: still unsplit
    assert sp.next_chunk(1 << 20, 0) == _frame(result, b"r")
    d, r = _frame(data, b"x"), _frame(result, b"y")
    sp.feed(b"\x01" + d + r, [1])                   # a quiet spell before d: split again from there
    assert sp.next_chunk(1 << 20, 0) == b"\x01" + r and sp.next_chunk(1 << 20, 0) == d
    whole = _frame(data, b"zzzz")
    sp.feed(whole[:4])
    sp.feed(whole[4:] + r)                           # taken late, but no quiet spell on the wire: one frame
    assert sp.next_chunk(1 << 20, 0) == r and sp.next_chunk(1 << 20, 0) == whole
    sp.feed(whole[:4])
    sp.feed(whole[4:] + r, [0])                      # a quiet spell inside a frame (the host's, not the wire's):
    assert sp.next_chunk(1 << 20, 0) == r and sp.next_chunk(1 << 20, 0) == whole   # not cut


def test_the_split_gives_every_frame_whole_wherever_the_chunks_end():
    """Frames of every role and length (0 too), cut into chunks at random places - a frame across two, three or more
    chunks, a cut inside the length or right after it: the answers in order, then the data frames in order, each
    byte for byte; and the pieces handed out for one writev stay within its count."""
    import random
    from oep_client import registry as reg
    from oep_client import usb_stream
    rng = random.Random(3)
    roles = [reg.ROLES["data"], reg.ROLES["result"], reg.ROLES["event"]]
    for _ in range(200):
        frames = [_frame(rng.choice(roles), bytes(rng.randrange(256) for _ in range(rng.choice([0, 1, 2, 5, 300]))))
                  for _ in range(rng.randrange(1, 12))]
        stream = b"".join(frames)
        sp = usb_stream._Split(limit=1 << 20)
        at = 0
        while at < len(stream):
            k = rng.choice([1, 2, 3, 7, 64, 1000])
            sp.feed(bytearray(stream[at:at + k]))       # a bytearray, as take_all_locked hands it over
            at += k
        first = [f for f in frames if not (len(f) > 2 and f[2] == reg.ROLES["data"])]
        data = [f for f in frames if len(f) > 2 and f[2] == reg.ROLES["data"]]
        if first:
            assert sp.next_chunk(1 << 20, 0) == b"".join(first)
        out = []
        while parts := sp.next_parts(1 << 20, 0):
            assert len(parts) <= sp.PARTS_MOST
            out += [bytes(p) for p in parts]
        assert out == data


def test_the_quiet_spells_are_timed_as_the_transfers_come_back(monkeypatch):
    """UsbAsyncStream marks where data came after probe_frame_gap_ms without any, timed in the transfers' callbacks;
    take_locked moves the marks with the bytes it takes, take_all_locked hands them over."""
    monkeypatch.setitem(sys.modules, "usb1", usb1)
    from oep_client import usb_stream
    ctx = Context()
    s = usb_stream.UsbAsyncStream(ctx, Handle(ctx), 0x81, 0x01, 0, depth=1)
    q = usb_stream._Split.QUIET_S
    clock = [100.0]
    monkeypatch.setattr(usb_stream.time, "monotonic", lambda: clock[0])
    (t,) = s.handle.transfers

    def back(data, at):
        clock[0] = at
        t.status, t.out = usb1.TRANSFER_COMPLETED, False
        t.getActualLength = lambda: len(data)
        t.getBuffer = lambda: bytearray(data)
        t.callback(t)
    try:
        back(b"ab", 100.0)
        back(b"cd", 100.01)
        back(b"ef", 100.02 + q)
        assert s._quiet_at == [0, 4]
        with s._cond:
            assert s.take_locked(1) == b"a" and s._quiet_at == [3]
            assert s.take_all_locked() == (b"bcdef", [3]) and s._quiet_at == []
    finally:
        monkeypatch.undo()
        s.close()


def test_a_superspeed_probe_gets_larger_transfers_unless_the_caller_chose(monkeypatch):
    """UsbAsyncStream.open: SUPER_URB_SIZE x SUPER_DEPTH on a SuperSpeed device (its runs fill transfers), URB_SIZE x
    DEPTH on a high-speed one (a transfer a frame); the caller's sizes win on either."""
    from oep_client import registry as reg
    from oep_client import usb_stream
    fake = FakeUsb1("usb1")
    fake.SPEED_HIGH, fake.SPEED_SUPER, fake.SPEED_SUPER_PLUS = 3, 4, 5
    monkeypatch.setitem(sys.modules, "usb1", fake)

    class Endpoint:
        def __init__(self, address):
            self.address = address

        def getAddress(self):
            return self.address

        def getAttributes(self):
            return 2                                  # bulk

        def getMaxPacketSize(self):
            return 1024

    class Setting:
        def getClass(self):
            return reg.USB["vendor_bulk_class"]

        def getSubClass(self):
            return reg.USB["vendor_bulk_subclass"]

        def getProtocol(self):
            return reg.USB["vendor_bulk_protocol"]

        def getNumber(self):
            return 0

        def __iter__(self):
            return iter([Endpoint(0x81), Endpoint(0x01)])

    class OpenHandle(Handle):
        def claimInterface(self, n):
            pass

        def getSerialNumber(self):
            return "x"

    class Device:
        def __init__(self, ctx, speed):
            self.ctx, self.speed = ctx, speed

        def getVendorID(self):
            return 1

        def getProductID(self):
            return 2

        def open(self):
            return OpenHandle(self.ctx)

        def iterSettings(self):
            return [Setting()]

        def getDeviceSpeed(self):
            return self.speed

    def opened(speed, **sizes):
        class Ctx(Context):
            def open(self):
                pass

            def getDeviceIterator(self, skip_on_error):
                return [Device(self, speed)]
        fake.USBContext = Ctx
        s = usb_stream.UsbAsyncStream.open(1, 2, **sizes)
        try:
            return s.stats()["urb_size"], s.stats()["depth"]
        finally:
            s.close()

    A = usb_stream.UsbAsyncStream
    assert opened(fake.SPEED_SUPER) == opened(fake.SPEED_SUPER_PLUS) == (A.SUPER_URB_SIZE, A.SUPER_DEPTH)
    assert opened(fake.SPEED_HIGH) == (A.URB_SIZE, A.DEPTH)
    assert opened(fake.SPEED_SUPER, urb_size=4096, depth=4) == (4096, 4)
