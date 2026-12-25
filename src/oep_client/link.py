"""v1 transports (oep-spec oep-core §3): a serial port, a USB vendor bulk / HID pair, or a local TCP connection (a
host-side broker), all under one Host.

Framing follows the kind of transport, never the VID:PID. A serial port (USB CDC, USB-Serial/JTAG, a UART bridge) is
COBS + CRC-16 sent as 0x00 <COBS> 0x00, and the port carries OEP frames only (transports §4): every span between 0x00s
(and from the open to the first 0x00) is a candidate; one that does not decode or fails its CRC is a broken frame - most
likely the awaited answer, sent again at once - and an answer to another request is read past (transports §1). A missing answer is seen
by the timeout only, and the request goes once more with the same corr. Vendor bulk, HID and TCP are length(u16) message;
lost boundaries there are recovered by the §5.1 resync: on an impossible length or a frame that stops half way (a
result for another request is read past there too, core §10.1), read and discard until the input is quiet for 50 ms, prove the link with a confirm, and go
on. When pushes keep the input from going quiet, the transport is closed and opened again (transports §5).

A request is sent once more after a missing (or, on length frames, broken) reply, with the same corr: the probe keeps
the lock holder's recent results by corr and answers the repeat from them, so a state-changing request is not run
twice (oep-core §5.1). On a serial port a session holds, a broken frame while an answer is awaited is taken for that
answer and the request goes again at once with the same corr (host guide §8): a converter without flow control may drop
bytes of a busy line at any rate, so one broken frame is not a failure - up to BROKEN_RESENDS (3) times, as long as
something keeps arriving; the wait (core §4.4) is for when nothing does. When the resend after a wait gets no answer
either, the transport has failed (core §5.1; host guide §8): `TransportFailed` is raised (the outcome of that request,
and of every request outstanding with it, is unknown), and before anything else goes out the link recovers with the
transports §5 confirm - quiet input, then a confirm until the answer with its own corr - on a serial port too
(`recover_transport`; ConnectionError when none is answered: reopen). A changed boot_id in that confirm reaches the
host as a reboot; read the state before repeating a state-changing request.

Frames the probe sends by itself are routed: data pushes and events are kept (`pushes`, `events`) for the clients
of the interfaces that sent them (fn 0 sends none, core §10.2). A result shorter than 5
bytes, or an event or data frame shorter than its header, is a broken frame; a request role from the probe is dropped
(core §2.4). The transfer time of the wait counts min_max_frame (64) until a confirm answer came on the
transport, then the latest one's max_frame (core §4.4).

A serial port is opened exclusively (host guide §6): pyserial's `exclusive=True` (flock, advisory) and, on Linux and
macOS, TIOCEXCL, so a second open fails at once (EBUSY) instead of sharing the answers. The port opens with pyserial's
defaults - DTR and RTS asserted - which reset none of the measured probes (host guide §1). No sleep after open. The port
asks for the driver's low-latency mode (pyserial `set_low_latency_mode`; an FTDI's latency timer 16 -> 1 ms tripled the
throughput of a UART bridge, a measurement of the earlier oep-spec uart-speed-negotiation notes), where the driver has it.

port_speed (oep-if-link §3 is the handshake: baud, step and verify_ms on the UART bridge the request comes in on, and
leaves which rates to try and how to judge them to the host. The procedure here is this client's own, the README's
"UART bridge を速くする" - "the port_speed procedure (README)" below): `raise_speed` (or `open_host(..., port_speed=...)`) asks a probe
that declares it for a faster rate on the UART bridge this host opened. The default candidate is 500000 alone
(DEFAULT_CANDIDATES): this client's ceiling - it does not try faster by default (the port_speed procedure (README)). A rate above DEFAULT_CEILING
(500000) is the user's choice - pass it in the candidates only when the user named it - and whatever the form, it is
committed only after its 1 s verify (the port_speed procedure (README)): in the try state, full frames (source max_frame - 7 in, sink
max_frame - 12 out) and duplex too when the full form verifies it, each for at least FAST_VERIFY_S at its n, judged as
a flow is (below); its try asks verify_ms 4000 (6000 with duplex), so it needs a lease of 5000 (7000) ms or more
(`lease_for`; a shorter one skips the candidate). The minimal form (the port_speed procedure (README), the default): try a candidate, switch to the
requested baud, wait port_speed_switch_wait_ms (20 ms), confirm (100 ms, 3 tries), commit - about 50 ms, no
measurement. The full form (`verify=True`, the port_speed procedure (README)): a baseline at the boot speed (this session's frames, or 60 per flow),
then per candidate every flow the caller will use (`flows`: in = oep.probe.link source, out = oep.probe.link sink,
duplex = both, each with its in-flight n) for 16 full frames, failing a flow on broken + lost >= 3 and a ratio over
max(2 x baseline, 5 %), once more at n = 1 before giving up on it (then n = 1 is the cap), commit when every flow
passed. A failed candidate: revert (step 2, at the new rate), the boot speed, confirms up to port_speed_idle_ms +
host_wait_add_ms (4 s). The report (`link.speed`) records the baseline, every candidate's flows and the step downs. In
use: the first period at a committed rate is its probation (32 KiB both ways and 1 s), judged as the verify judges a
flow - 3 or more broken or lost over max(2 x baseline, 5 %), or a missed answer, is a verify failure and steps down at
once; after it the frames of the last 3 s (none judged under 50) over max(2 x baseline, 10 %) broken or lost step the
link down. A step down: revert at the raised rate, the boot speed, a confirm, then the next lower candidate of that
raise_speed call that has not failed in this session gets a fresh try -> confirm -> verify -> commit (none left: the
boot speed); a rate that broke is not used again in the session, nor any above it.

A request whose answer does not come at the raised rate is sent again at that rate first (the port_speed procedure (README)):
its first wait ends well inside port_speed_idle_ms (`RAISED_FIRST_WAIT_S`), never under core §4.4's floor, so the
resend reaches a probe that dropped the request or the answer and is still at the rate. Only when the resend gets no
answer either does the link go back to the boot speed, confirmed within port_speed_idle_ms + host_wait_add_ms (a probe
that went back by itself, or one still at the rate that stops hearing good frames, is there by then), step down the
same way and send the request once more (never again at the raised rate; no confirm = ConnectionError). A revert's, an
end's or a restart's answer puts the link back at the boot speed at once (oep-if-link §3 host 2). The probe goes back
after port_speed_idle_ms (3 s) with no good frame, so while raised the link sends a keepalive before a request when it
has been quiet for KEEPALIVE_S (1 s, under half of it), and `keep_alive()` does the same for a caller that sits idle for
long. A host opening a UART bridge repeats its first confirm at the boot speed for port_speed_idle_ms +
host_wait_add_ms (transports §4): a host that raised the speed and died leaves the probe at its rate until then.
`record=True` keeps passed / failed rates per (port, unit_id) in `speed_record` (a pass 30 days, a failure 1 day; a
failure within 2 s of a breakdown at another rate is unknown) and puts passed rates first, failed ones out (all failed:
the slowest is tried once); `max_tries` bounds the candidates one call tries.
"""

from __future__ import annotations

import atexit
import os
import collections
import select
import socket
import struct
import time
import weakref
from typing import Callable
from dataclasses import dataclass, field

import serial

from . import cobs, host as _host, message as m, registry as reg
from .frames import FramingLost, LengthFrames

# the link's own confirms (resync §5.1, confirm_raw) ask for the revisions this client handles before the first
# confirm, and for the revision in use after it (core §7.1) - never 0..0xFF
_OWN_CONFIRM = m.CONFIRM_REQUEST + bytes([_host.MIN_REVISION, _host.MAX_REVISION])

RESYNC_QUIET_S = 0.05                                    # transports §5: read and discard until the input is this quiet
GAP_S = reg.TIMING["probe_frame_gap_ms"] / 1000
RESYNC_WAIT_S = GAP_S + 0.05                             # since the host's last write, before a resync's confirm: longer
                                                         # than probe_frame_gap_ms (transports §5)
WAIT_ADD_S = reg.TIMING["host_wait_add_ms"] / 1000      # the wait's floor: argument time + this + the transfer time (§4.4)
NOTIFY_PENDING = reg.TIMING["notify_pending_max_frames"]   # max_frame x this of notifications may come first (§11.4)
# The project's own USB VID:PID, 1209:4F45 (registry usb, transports §3): the only automatic identification of an OEP probe,
# and what a bare `usb` target opens.
USB_VID, USB_PID = reg.USB["project_vid"], reg.USB["project_pid"]
PROJECT_VID_PIDS: tuple[tuple[int, int], ...] = ((USB_VID, USB_PID),)
# the probing rule's wait for confirm's answer before max_op_ms is known: core_quick_op_max_ms + host_wait_add_ms (2000 ms,
# transports §3, core §4.4), then the transfer time
PROBE_WAIT_S = (reg.TIMING["core_quick_op_max_ms"] + reg.TIMING["host_wait_add_ms"]) / 1000
QUICK_OP_S = reg.TIMING["core_quick_op_max_ms"] / 1000   # a request's processing bound while max_op_ms is unknown (§4.4)


RESULT_HEADER, DATA_HEADER, EVENT_HEADER = 5, 5, 6   # the shortest result, data and event frames (core §4.2, §10.2)


def _session_of(message: bytes) -> int:
    """A request's session_id (core §4.1: bytes 6-9 of the header; 0 = no session)."""
    return struct.unpack_from("<I", message, 6)[0] if len(message) >= m.REQUEST_HEADER else 0


class TransportFailed(TimeoutError):
    """core §5.1: a request's resend got no answer either. Its outcome is unknown and the requests outstanding
    on the transport failed with it; the link sends nothing else there until it has recovered with the §5.1 confirm
    (done before the next request; ConnectionError when no confirm is answered). After that, read the state before
    repeating a state-changing request."""


class CorrMismatch(FramingLost):
    """A result for a request other than the one waited for."""


class NotOepProbe(ConnectionError):
    """A device or port this host had not identified gave no valid confirm answer (transports §3 probing rule): it was
    closed and nothing else was sent to it."""


class UnitIdMismatch(ConnectionError):
    """The device found by the named unit_id (its USB serial) says another unit_id in describe (transports §3): closed."""


class PortBusy(OSError):
    """Another program holds the serial port (it was opened exclusively): only one host at a time on a serial port."""


BASE_BAUD = reg.TIMING["uart_bridge_boot_baud"]   # every UART bridge boots at 115200 8N1 (transports §4)
IDLE_MS = reg.TIMING["port_speed_idle_ms"]   # a committed rate goes back after this with no good frame (oep-if-link §3)
KEEPALIVE_S = 1.0    # raised: a keepalive once the link has been quiet this long (under half of port_speed_idle_ms, the port_speed procedure (README))
OPEN_RETRY_S = (IDLE_MS + reg.TIMING["host_wait_add_ms"]) / 1000   # the confirms at the boot speed (transports §4)
RAISED_FIRST_WAIT_S = IDLE_MS / 1000 / 3   # raised, in use: the first wait for an answer at most this (but never under
                                           # core §4.4's floor), so its resend goes at the rate well inside
                                           # port_speed_idle_ms (the port_speed procedure (README))
BROKEN_RESENDS = 3   # a held serial port: resends at once after a broken frame, each, while frames keep arriving (§8)
OPEN_TRY_S = 0.5     # each of those confirms waits this long (at most the link's timeout)
IN_USE_WINDOW_S = 3.0      # raised, in use: the frames of the last 3 s are judged (the port_speed procedure (README)) ...
IN_USE_MIN_FRAMES = 50     # ... none under this many in the window ...
IN_USE_FLOOR = 0.10        # ... broken + lost over max(2 x baseline, this) steps down for the rest of the session
STEP_DOWN_WAIT_S = 0.2   # the step down's revert (step 2) at the raised rate waits this long, never sent again
RAISED_WAIT_MIN_S = 0.3  # raised, in use: each wait for an answer is a quarter of the lease, at least this
LINK_ERRORS = (cobs.CorruptFrame, TimeoutError, FramingLost)
BAUD_ERRORS = (ValueError, OSError, serial.SerialException)
try:
    import termios as _termios
except ImportError:  # Windows
    pass
else:
    # pyserial can let tcsetattr's native exception escape; it is not an OSError.
    BAUD_ERRORS += (_termios.error,)


def open_serial(port: str, baud: int = BASE_BAUD):
    """The port opened exclusively (flock and TIOCEXCL): a second open by anyone fails with PortBusy. 8 data bits, no
    parity, 1 stop bit, no flow control, DTR and RTS asserted from the open on and while it stays open (transports §4: a UART bridge may wire them to the probe's reset; what a probe does with DTR deasserted is not defined). The
    driver's low-latency mode on where it has one (the FTDI latency timer 16 -> 1 ms; a pty or a driver without it:
    ignored)."""
    try:
        stream = _ExclusiveSerial(None, baud, timeout=0.05, exclusive=True, bytesize=serial.EIGHTBITS,
                                  parity=serial.PARITY_NONE, stopbits=serial.STOPBITS_ONE, xonxoff=False,
                                  rtscts=False, dsrdtr=False)
        stream.dtr = stream.rts = True                     # asserted when the port opens (pyserial applies them then)
        stream.port = port
        stream.open()
    except serial.SerialException as e:
        if "busy" in str(e).lower() or "lock" in str(e).lower() or getattr(e, "errno", None) == 16:
            raise PortBusy(f"{port} is open in another program: {e}") from e
        raise
    try:
        stream.set_low_latency_mode(True)
    except Exception:                               # not on this platform / driver (ValueError, OSError, ...)
        pass
    try:
        import fcntl
        import termios
        fcntl.ioctl(stream.fileno(), termios.TIOCEXCL)
    except (ImportError, AttributeError, OSError):
        pass                                        # Windows opens a COM port exclusively by itself
    _open_serials.add(stream)
    return stream


def _exclusive_off(stream) -> None:
    try:
        import fcntl
        import termios
        fcntl.ioctl(stream.fileno(), termios.TIOCNXCL)   # exclusive mode off: the next opener gets the port
    except Exception:
        pass


class _ExclusiveSerial(serial.Serial):
    """A port whose every close turns TIOCEXCL off first - SerialLink.close, a garbage-collected stream, the exit. A
    real port's tty clears TIOCEXCL at its last close by itself; a pty slave's tty lives on while its master is open,
    so a flag left set would refuse every later opener (EBUSY)."""

    def close(self) -> None:
        _open_serials.discard(self)
        if self.is_open:
            _exclusive_off(self)
        super().close()


_open_serials: "weakref.WeakSet" = weakref.WeakSet()   # every port open_serial opened, until it is closed


@atexit.register
def _close_serials_at_exit() -> None:
    """A program that ends without closing its link (Host.end() ends the session only) still lets the port go."""
    for stream in list(_open_serials):
        try:
            stream.close()
        except Exception:
            pass


class TcpStream:
    """A TCP connection shaped like the part of a pyserial port the link uses (read with a timeout, write,
    in_waiting): a local broker in the spec's TCP form, length(u16) message (transports §1)."""

    keeps_boundaries = True    # TCP: a pause inside a frame is normal, never a lost boundary (transports §2, §5)

    def __init__(self, host: str, port: int, connect_timeout: float = 3.0):
        self.sock = socket.create_connection((host, port), timeout=connect_timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.timeout = 0.05
        self._buf = bytearray()

    @property
    def in_waiting(self) -> int:
        self._pull(0)
        return len(self._buf)

    def _pull(self, wait: float) -> None:
        ready, _, _ = select.select([self.sock], [], [], wait)
        if ready:
            data = self.sock.recv(65536)
            if not data:
                raise ConnectionError("the TCP peer closed the connection")
            self._buf += data

    def read(self, n: int = 1) -> bytes:
        if not self._buf:
            self._pull(self.timeout or 0)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def write(self, data: bytes) -> int:
        self.sock.sendall(data)
        return len(data)

    def reset_input_buffer(self) -> None:
        self._buf.clear()
        while select.select([self.sock], [], [], 0)[0]:
            if not self.sock.recv(65536):
                break

    def close(self) -> None:
        self.sock.close()


class SerialLink:
    NOISY_S = 1.0          # a resync that is still not quiet after this closes the transport and opens it again
    # vendor bulk / HID: pushes that keep coming are a session's (core §10.3: a subscription ends with the lock), and a
    # transport opened again does not stop them - the probe does not see a USB interface closed. With no request from
    # this host they stop when that lease ends, lease_max_ms at the most: wait that long for quiet (transports §5)
    PUSHES_END_S = reg.LIMITS["lease_max_ms"] / 1000 + reg.TIMING["probe_frame_gap_ms"] / 1000

    def __init__(self, port: str, timeout: float = 3.0, baud: int = BASE_BAUD):
        self._setup(open_serial(port, baud), "cobs", timeout)
        self.port_path = port
        self.reopener = lambda: open_serial(port, baud)    # the same port again, at the boot speed (a restart)

    @classmethod
    def on_stream(cls, stream, framing: str = "length", timeout: float = 3.0) -> SerialLink:
        """A link on any pyserial-shaped stream: "cobs" for a serial port (a pty, a scripted stream), "length" for a
        USB bulk pair, HID or TCP."""
        lk = cls.__new__(cls)
        lk._setup(stream, framing, timeout)
        name = getattr(stream, "name", None)
        lk.port_path = name if isinstance(name, str) else None
        lk.reopener = None                         # how to open the stream again (open_host sets it); None: it stays
        return lk

    @property
    def reader(self) -> str:
        """How this link reads: "usb-async" (queued asynchronous IN transfers, python-libusb1),
        "usb-sync" (one synchronous read at a time: a pause of the host stalls a streaming probe), or the stream's type
        name for anything else (a serial port, HID, TCP) - for a record of a measurement."""
        return getattr(self.stream, "READER", type(self.stream).__name__)

    def _setup(self, stream, framing: str, timeout: float) -> None:
        self.stream = stream
        self.framing = framing
        self.timeout = timeout
        self.resend = True                         # a lost reply: the request once more with the same corr (core §5.1)
        self.retries = 0
        self.inflight_cap = 0                      # port_speed: the in-flight requests the raised rate verified with
        self.answer_burst = self.ANSWER_BURST_MAX  # serial ports: answer bytes in flight at most (0: no bound)
        self.corrupt = 0
        self.stale = 0                             # replies that answered another request
        self.noise = 0                             # serial ports: bytes that were not a frame (the probe's raw side)
        self.resyncs = 0
        self.dropped = 0                           # probe-initiated frames of a role this client does not handle
        self.pushes: collections.deque[bytes] = collections.deque()   # role 0x06 frames, oldest first
        self.events: collections.deque[bytes] = collections.deque()   # role 0x05 frames, oldest first
        self.base_baud = getattr(stream, "baudrate", None)   # serial ports: the boot speed every revert goes back to
        self.baud = self.base_baud                 # the rate the host side runs at now
        self.speed: SpeedReport | None = None      # port_speed: the last raise_speed's report (rate in force, KB/s)
        self.speed_lost = 0                        # times a raised rate was found gone (back to the boot speed)
        self.fallback = True                       # a raised rate in use (not raise_speed's own trial): fall back
        self.window: collections.deque[tuple[float, bool]] = collections.deque()   # raised, in use: (when, bad) per frame
        self.baseline_ratio = 0.0                  # raised, in use: the boot speed's ratio the threshold doubles
        self.base_counts = {"good": 0, "broken": 0, "lost": 0}   # this session's frames at the boot speed (the baseline)
        self.keepalive_s = KEEPALIVE_S             # raised: a keepalive once quiet this long
        self.step_due = ""                         # raised, in use: why the link steps down at the next safe point
        self.step_ratio: float | None = None       # ... the window's ratio that decided it
        self.record = None                         # a speed_record.SpeedRecord and its key, once raise_speed used one
        self.record_key: tuple[str, str] | None = None
        self.speed_port: int | None = None         # the transport index the raised rate is on (the revert names it)
        self.speed_fn: int | None = None           # the probe's oep.probe.link fn, once raise_speed found it (oep-if-link)
        self.restart_fn: int | None = None         # the probe's oep.probe.restart fn, once a restart went out (oep-if-restart)
        self.unusable: dict[int, str] = {}         # rates that broke in use in this session -> why (none at or above again)
        self.failed: dict[int, str] = {}           # every rate the line failed in this session (a step down goes below)
        self.probation: Probation | None = None    # raised, in use: the first period at a new rate (the port_speed procedure (README))
        self.speed_plan: SpeedPlan | None = None   # the candidates a step down in use may go to (the lower ones)
        self.broke_at: float | None = None         # when the link was last back after a breakdown (monotonic) ...
        self.broke_rate: int | None = None         # ... at this rate (settle_s: results soon after are unknown)
        self.unusable_session: int | None = None   # the session `unusable` belongs to
        self.session_frame = None                  # (op, payload, fn=0) -> a request in the session, once bound
        self.lease_s = lambda: None                # the session's lease, once bound (raised: bounds every wait)
        self.expected_s = lambda: 0.0              # how long the request going out may take on the probe (Host.expecting)
        self._own = 0                              # >0: the link's own short requests (confirms, keepalive, revert)
        self.corr_source = self._own_corr          # the host's correlation counter once bound (open_host)
        self.keepalive_frame = None                # raised: a keepalive request in the session, once bound (attach_host)
        self.last_tx = time.monotonic()            # when the link last wrote (raised: quiet for KEEPALIVE_S = keepalive)
        self.last_write: float | None = None       # when this host last wrote to the port (None: never; transports §5)
        self.max_frame = reg.MIN_MAX_FRAME         # min_max_frame until a confirm answer, then its max_frame (§4.4)
        self.on_boot_id = lambda boot_id: None     # the boot_id of the link's own confirms (resync, recovery)
        self.on_reopen = lambda: None              # the transport closed and opened again (`_reopen`)
        self.failed_transport = ""                 # why: a resend went unanswered (core §5.1); recover first
        self.recoveries = 0                        # failed-transport recoveries made (a confirm answered)
        self.wait_add_s = WAIT_ADD_S               # the floor's host_wait_add_ms (a test of an in-process virtual bench shortens it)
        self._req_bound_s: float | None = None     # the processing bound of the requests whose answers are awaited now
        self.tx_len = 0                            # the longest frame on the wire of the last write
        self.confirm_body = lambda: _OWN_CONFIRM   # the link's own confirm: the revision in use once bound
        self.held = lambda: False                  # a session holds the port (its raw transfer stopped): broken = resend
        self._corr_n = 0x8000
        if self.framing == "length":
            self.frames = LengthFrames(self.stream)
            self.frames.discard_input()
        else:
            self._buf = bytearray()
            self.stream.reset_input_buffer()

    def _own_corr(self) -> int:
        self._corr_n = self._corr_n % 0xFFFF + 1
        return self._corr_n

    # ---- one frame each way ----------------------------------------------------------------------
    def _write(self, messages: list[bytes]) -> None:
        for msg in messages:                       # max_frame binds the host too: 64 until a confirm answer (transports §3)
            if len(msg) > self.max_frame:
                raise ValueError(f"a {len(msg)}-byte message is over max_frame {self.max_frame}")
        try:
            if self.framing == "length":
                self.frames.send_many(messages)
                self.tx_len = max((len(msg) + 2 for msg in messages), default=0)
            else:
                frames = [cobs.frame(msg) for msg in messages]
                data = b"".join(frames)
                self.stream.write(data)
                self._moved(len(data))
                self.tx_len = max((len(f) for f in frames), default=0)
        finally:                                   # a write that failed part way left half a frame there too
            self.last_write = time.monotonic()
        self.last_tx = self.last_write

    def transfer_s(self) -> float:
        """core §4.4's transfer time of one answer on this port: (L + max_frame x (1 + notify_pending_max_frames)) x 10
        / baud on a port with a line speed (a serial port; 0 elsewhere), L the request's frame on the wire. The rule
        asks it of a UART bridge only; counting it on every serial port only waits longer, which it allows."""
        if self.framing != "cobs" or not self.baud:
            return 0.0
        return (self.tx_len + self.max_frame * (1 + NOTIFY_PENDING)) * 10 / self.baud

    def wait_floor_s(self, bound_s: float | None = None) -> float:
        """The least a request's answer is waited for (core §4.4): the request's processing bound (Host.expecting:
        Host.op_bound_ms - max_op_ms, fn 0's quick ops' shorter one - or longer when its arguments say so; `bound_s`:
        the bound of the requests on the wire, `_bound_s`) + host_wait_add_ms + the transfer time; counted
        from the write, or from the answer before it while several are outstanding (each reply's wait starts when it is
        read). "この下限はすべての要求に当てはまる" (core §4.4): the link's own requests too - its keepalive, port_speed's
        revert, a measurement's source / sink (oep-if-link §2: "ほかの要求と同じように待つ"), a resync's or a recovery's
        confirm. Only confirms repeated with new corrs on a port that may have used port_speed may go before the earlier
        one's floor (core §4.4, transports §4); the last of them still gets its whole floor before the host decides
        that none came (`confirm_raw(floor=True)`)."""
        return max(self.expected_s(), bound_s or 0.0) + self.wait_add_s + self.transfer_s()

    def _bound_s(self, messages: list[bytes]) -> float:
        """core §4.4: the processing bound of the slowest of `messages` - the bound host's op_bound_ms (max_op_ms; fn 0's
        quick ops min(max_op_ms, core_quick_op_max_ms)), core_quick_op_max_ms while max_op_ms is unknown or no host is
        bound."""
        hst = getattr(self, "bound_host", None)
        ms = 0.0
        for msg in messages:
            if len(msg) < m.REQUEST_HEADER:
                continue
            fn, op = msg[3] | msg[4] << 8, msg[5]
            ms = max(ms, hst.op_bound_ms(fn, op) / 1000 if hst is not None else QUICK_OP_S)
        return ms

    def _settle_before_confirm(self) -> None:
        """transports §5: before a resync's confirm, and the first confirm on a length-prefixed port, longer than
        probe_frame_gap_ms since this host last wrote there (RESYNC_WAIT_S, 250 ms) - a frame it left half written is
        then dropped by the probe's own gap, not completed by the confirm."""
        if self.last_write is not None:
            left = self.last_write + RESYNC_WAIT_S - time.monotonic()
            if left > 0:
                time.sleep(left)

    def _recv(self) -> bytes:
        if self.framing == "length":
            reply = self.frames.recv(self._wait())
            if reply is None:
                raise TimeoutError("no result from the probe")
            return reply
        deadline = time.monotonic() + self._wait()
        while True:
            end = self._buf.find(0)
            if end >= 0:
                raw = bytes(self._buf[:end])
                del self._buf[:end + 1]              # the 0x00 also starts the next candidate
                if not raw:
                    continue
                try:
                    frame = cobs.unframe(raw)
                except cobs.CorruptFrame:
                    self.noise += len(raw)
                    # a serial transport carries OEP frames only (transports §4): this was a broken frame - most
                    # likely the reply. Send again now instead of waiting out the timeout (a second waited 1 s each
                    # on an M5Stack ATOM's FTDI, 2026-10-01); a repeat is answered from the probe's record (§5.1)
                    self._count("broken")
                    raise
                self._moved(len(raw) + 2)
                self._count("good")                  # a result or a notification that decoded (the port_speed procedure (README))
                return frame
            if time.monotonic() > deadline:
                raise TimeoutError("no result from the probe")
            self._buf += self.stream.read(max(1, self.stream.in_waiting))

    # ---- requests --------------------------------------------------------------------------------
    @staticmethod
    def _corr(message: bytes) -> int:
        return message[1] | message[2] << 8          # request and result both carry it right after the role byte

    def _route(self, frame: bytes) -> bool:
        """Frames that are not results: data pushes and events are kept, other roles (a request echoed back among them)
        dropped (core §2.4). True if `frame` was one of them. Only a result (role 0x02) carries a correlation id;
        matching anything else by its bytes 1-2 would take a push for a reply whenever its fn happened to equal the id.
        A result shorter than 5 bytes, or an event / data frame shorter than its header,
        is a broken frame (core §2.4): `_broken`."""
        if frame and frame[0] == m.ROLE_RESULT:
            return len(frame) < RESULT_HEADER and self._broken(frame, "a result shorter than its header")
        if frame and frame[0] == m.ROLE_DATA:
            if len(frame) < DATA_HEADER:
                return self._broken(frame, "a data frame shorter than its header")
            self.pushes.append(frame)
        elif frame and frame[0] == m.ROLE_EVENT:
            if len(frame) < EVENT_HEADER:
                return self._broken(frame, "an event shorter than its header")
            self.events.append(frame)
        else:
            self.dropped += 1
        return True

    def _broken(self, frame: bytes, why: str) -> bool:
        """A frame that decoded but cannot be read: on a length-framed link the boundaries are in doubt (the
        §5.1 resync follows); on a serial port it is a broken frame like a bad CRC - most likely the awaited answer,
        resent at once (core §5.1; transports §4: the port carries OEP frames only)."""
        if self.framing == "length":
            raise FramingLost(why)
        self.noise += len(frame)
        self._count("broken")
        raise cobs.CorruptFrame(why)

    def _recv_for(self, corr: int) -> bytes:
        """The reply to request `corr` (pushes and events routed on the way). A result for a corr not waited for is
        read past on every framing (oep-core §10.1: "待っていない corr の応答は捨てる"; transports §5: no broken
        boundary) - it starts no resync."""
        deadline = time.monotonic() + self._wait()                 # pushes that keep coming never extend it (core §10.1)
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError("no result from the probe")
            reply = self._recv()
            if self._route(reply):
                continue
            if len(reply) >= 3 and self._corr(reply) == corr:
                return reply
            self.stale += 1

    def pump(self, timeout: float = 0.0, until_one: bool = False) -> int:
        """Read the frames that arrive within `timeout` in total (pushes are kept, stray results counted stale); a
        probe that keeps pushing cannot hold this past the deadline. `until_one`: return as soon as a frame was read
        and no other is whole in what was read already (a stream's caller takes them together, not one a call).
        -> frames read."""
        saved = self.timeout
        deadline = time.monotonic() + timeout
        n = 0
        self._own += 1                             # its reads wait what it says, whatever a caller expects
        try:
            while True:
                if self._raised():                 # a long pump at a raised rate keeps the line alive (oep-if-link §3)
                    self.timeout = saved
                    self._keep_raised()
                self.timeout = max(0.0, deadline - time.monotonic())
                if self._raised():
                    self.timeout = min(self.timeout, self.keepalive_s)
                try:
                    frame = self._recv()
                except TimeoutError:
                    if self._raised() and time.monotonic() < deadline:
                        continue
                    return n
                except FramingLost:
                    self.timeout = saved
                    self.resync()
                    return n
                except cobs.CorruptFrame as e:
                    self.corrupt += 1
                    self._strike(e)
                    continue
                n += 1
                if not self._route(frame):
                    self.stale += 1
                if (until_one and not (self.framing == "length" and self.frames.ready())) or \
                        time.monotonic() >= deadline:
                    return n
        finally:
            self.timeout = saved
            self._own -= 1
            self._step_down_if_due()

    def resync(self, tries: int = 3) -> None:
        """transports §5: read and discard until the input is quiet for 50 ms, then prove the link with a confirm (a read,
        safe to send), then go on. Pushes keep the input busy until their session's lease ends (no request goes out
        meanwhile), so on vendor bulk / HID it waits up to PUSHES_END_S; still not quiet, the transport is closed and
        opened again ("静かにできなければ経路を閉じて開き直す"), once - ConnectionError when it cannot be opened again or
        stays noisy. Nothing that changes state goes out before the confirm (core §5.1: "boot_id を確認し、状態を読んでから
        次の状態変更を判断する"). TCP: the connection is closed and opened again first (`_reopen`)."""
        self.resyncs += 1
        if self.framing != "length":
            return                                  # COBS frames carry their own boundaries: nothing to find again
        if self._keeps_boundaries():
            self._reopen()
        reopened = False
        for _ in range(tries):
            while not self._whole_frames() and not self.frames.discard_until_quiet(RESYNC_QUIET_S,
                                                                                   self._quiet_limit_s()):
                if reopened or self.reopener is None:
                    raise ConnectionError("resync: the input never went quiet - close the transport and open it "
                                          "again (transports §5)")
                self._reopen()                      # transports §5: no quiet - closed and opened again
                reopened = True
            self._settle_before_confirm()
            corr = self.corr_source()
            confirm = m.Request(corr, m.CORE_FN, m.OP_CONFIRM, self.confirm_body()).pack()
            self._write([confirm])
            saved_bound, self._req_bound_s = self._req_bound_s, self._bound_s([confirm])   # its own floor (§4.4)
            try:
                while True:
                    reply = self._recv()
                    if self._route(reply):
                        continue
                    if len(reply) >= 3 and self._corr(reply) == corr:
                        self._confirmed(reply)  # its boot_id: a reboot shows (core §5.1, §6.5)
                        return                  # any result with our correlation proves the boundaries again
            except (FramingLost, TimeoutError):
                continue
            finally:
                self._req_bound_s = saved_bound
        raise ConnectionError(f"resync: no confirm came back in {tries} tries")

    def _recover(self) -> None:
        """After a lost, broken or missing reply (`link_error`): leave the link in step for the next request. A serial
        port needs nothing (a late answer is read past by its corr), nor does TCP unless its framing broke (transports
        §5: a pause is no lost boundary). While probing (transports §3) there is no resync: its confirms would be more
        than the one resend the probing rule allows."""
        if self._keeps_boundaries() and not isinstance(getattr(self, "link_error", None), FramingLost):
            return
        if self.framing == "length" and not getattr(self, "_probing", False):
            self.resync()

    def _quiet_limit_s(self) -> float:
        """How long a length-framed resync reads and discards for quiet: TCP's new connection carries no pushes of the
        old one (NOISY_S); on vendor bulk / HID they stop with their session's lease (PUSHES_END_S)."""
        return self.NOISY_S if self._keeps_boundaries() else max(self.NOISY_S, self.PUSHES_END_S)

    def _whole_frames(self) -> bool:
        """A stream that hands whole frames only (HID: its reports' first, transports §1 / §5 - "静かになるのを待たない"):
        nothing to read past before a confirm."""
        return getattr(self.stream, "whole_frames", False)

    def _keeps_boundaries(self) -> bool:
        """A length-framed stream that never loses a boundary (TCP, transports §2)."""
        return self.framing == "length" and getattr(self.stream, "keeps_boundaries", False)

    def _reopen(self) -> None:
        """transports §5: a TCP connection whose framing broke is closed and opened again - quiet input and a confirm do
        not reset the probe's parser there. The session and the resend table stay on the probe (§3); the confirm that
        follows on the new connection shows its boot_id. ConnectionError when the link cannot open it again."""
        if self.reopener is None:
            raise ConnectionError("the TCP framing broke: close the connection and open it again (transports §5)")
        try:
            self.stream.close()
        except OSError:
            pass
        self.stream = self.reopener()
        self.frames = LengthFrames(self.stream, self.frames.max_frame)
        self.last_write = None
        self.on_reopen()                                   # the subscriptions stayed on the closed one (core §10.3)

    def _fail_transport(self, e: Exception) -> None:
        """core §5.1: the resend went unanswered too - the transport failed. Its outcome is unknown, so are the
        requests outstanding with it; nothing else goes out before `recover_transport` (the next request runs it)."""
        if getattr(self, "_probing", False):
            raise e                                        # probing: the probe() caller closes the link (transports §3)
        why = f"a request and its resend got no answer ({type(e).__name__}: {e})"
        # a length-framed link whose framing broke has just resynced with a confirm (`_recover`): recovered. A serial
        # port recovers next; so does TCP, whose boundaries hold (`_recover` did nothing): the connection is closed and
        # opened again, and confirmed, before anything else goes out (core §5.1: TCP closes and opens it again)
        if self.framing != "length" or (self._keeps_boundaries()
                                        and not isinstance(getattr(self, "link_error", None), FramingLost)):
            self.failed_transport = why
        raise TransportFailed(why) from e

    def _given_up(self, e: Exception) -> None:
        """A request not sent again (resend off): core §5.1 "再送を諦めたら、その経路の未解決の要求は結果不明となる。host は
        TCP では接続を閉じて開き直し、ほかの経路では [経路] §5 に従って立て直す。boot_id を確認し、状態を読んでから次の
        状態変更を判断する" - on TCP whose boundaries held (a broken framing has just reopened it, `_recover`), the
        connection is closed, opened again and confirmed before anything else goes out (`recover_transport`); on a
        serial port (COBS: the next delimiter is the next frame, transports §5) a confirm shows the boot_id before
        anything else goes out too. Vendor bulk / HID have just resynced with a confirm (`_recover`)."""
        if getattr(self, "_probing", False) or self._own:
            return
        if (self._keeps_boundaries() and not isinstance(e, FramingLost)) or self.framing == "cobs":
            self.failed_transport = f"a request got no answer and was not sent again ({type(e).__name__}: {e})"

    def recover_transport(self, tries: int = 3) -> None:
        """core §5.1 / §5.1, on every kind of frame, COBS included: read and discard until the input is quiet,
        wait host_resync_wait_ms since this host's last write, then a confirm until the answer with its own corr comes
        (other frames read past). A changed boot_id in it goes to the host (a reboot, core §6.5). ConnectionError when
        no confirm is answered in `tries`: the transport stays failed (close and open it again)."""
        if self.framing == "length":
            self.resync(tries)
        else:
            saved = self.timeout
            self._own += 1
            try:
                for _ in range(tries):
                    self._quiet_serial(RESYNC_QUIET_S, self.NOISY_S)
                    self._settle_before_confirm()
                    corr = self.corr_source()
                    confirm = m.Request(corr, m.CORE_FN, m.OP_CONFIRM, self.confirm_body()).pack()
                    self._write([confirm])
                    # core §4.4: the confirm's processing bound + host_wait_add_ms + the transfer time, at the least
                    deadline = time.monotonic() + max(saved, self.wait_floor_s(self._bound_s([confirm])))
                    try:
                        while True:
                            self.timeout = max(0.0, deadline - time.monotonic())
                            try:
                                self._confirmed(self._recv_for(corr))
                                break
                            except cobs.CorruptFrame:
                                if time.monotonic() >= deadline:
                                    raise TimeoutError("no confirm") from None
                        break
                    except TimeoutError:
                        continue
                else:
                    raise ConnectionError(f"the transport failed ({self.failed_transport}) and no confirm came back "
                                          f"in {tries} tries: close and open it again")
            finally:
                self.timeout = saved
                self._own -= 1
        self.failed_transport = ""
        self.recoveries += 1

    def _quiet_serial(self, quiet_s: float, most_s: float) -> None:
        """A serial port: drop what was read and read on until nothing arrives for `quiet_s` (at most `most_s`)."""
        self._buf.clear()
        end = time.monotonic() + most_s
        last = time.monotonic()
        while time.monotonic() < end and time.monotonic() - last < quiet_s:
            data = self.stream.read(max(1, self.stream.in_waiting))
            if data:
                last = time.monotonic()
            else:
                time.sleep(0.005)
        self._buf.clear()

    def _confirmed(self, reply: bytes) -> None:
        """A confirm answer the link read for itself (resync, recovery): its boot_id to the host (`on_boot_id`; a
        change means a reboot, core §6.5) and its max_frame for the transfer time (core §4.4)."""
        try:
            r = m.Result.unpack(reply)
        except m.ProtocolError:
            return
        p = r.payload
        if r.succeeded and len(p) >= 16 and p[:4] == m.CONFIRM_RESULT and p[4] >= 1:
            # magic revision max_frame(u16) window(u32) max_inflight(u8) boot_id(u32) (core §7.1)
            self.max_frame = max(reg.MIN_MAX_FRAME, struct.unpack_from("<H", p, 5)[0])
            self.on_boot_id(struct.unpack_from("<I", p, 12)[0])

    def send(self, message: bytes) -> bytes:
        if self.failed_transport:
            self.recover_transport()                       # nothing else goes out before (core §5.1)
        self._keep_raised()
        try:
            reply = self._send(message)
        except LINK_ERRORS as e:
            if not self._speed_fallback(e):
                raise
            self.failed_transport = ""             # the fallback confirmed the probe at the boot speed: recovered
            reply = self._send(message)            # once more at the boot speed (the probe answers a repeat from what it kept)
        if self.baud != self.base_baud and self._reverts(message, reply):
            self.set_baud(self.base_baud)          # the probe went back right after this answer (oep-if-link §3 host 2)
            if self.speed is not None:
                self.speed.rate, self.speed.chosen = self.base_baud, None
        if self._core_completed(message, reply) == m.OP_OPEN:
            self.base_counts = {"good": 0, "broken": 0, "lost": 0}   # a new session: its baseline starts here
            self.window.clear()
        self._step_down_if_due()
        return reply

    @staticmethod
    def _completed(message: bytes, reply: bytes, fn: int | None = m.CORE_FN) -> int | None:
        """The op of a request to `fn` whose answer is completed (any outcome); None for anything else."""
        if len(message) < m.REQUEST_HEADER or len(reply) < 4 or reply[3] != m.COMPLETED or fn is None \
                or message[3] | message[4] << 8 != fn:
            return None
        return message[5]

    @classmethod
    def _core_completed(cls, message: bytes, reply: bytes) -> int | None:
        """The op of a core request whose answer is completed (any outcome); None for anything else."""
        return cls._completed(message, reply)

    def _reverts(self, message: bytes, reply: bytes) -> bool:
        """A completed end, a successful open with force for another session id (the lock changes hands; the same
        id's open keeps the session and the speed), a completed restart (oep.probe.restart: the probe starts again at
        its boot speed), or port_speed's revert (oep.probe.link): the probe is back at its boot speed once this answer
        is out (oep-if-link §3 host 2)."""
        op = self._core_completed(message, reply)
        if op == m.OP_END:
            return True
        if (op == m.OP_OPEN and reply[4] == m.SUCCESS and len(message) >= m.REQUEST_HEADER + 5
                and message[m.REQUEST_HEADER + 4] and _session_of(message)
                != getattr(getattr(self, "bound_host", None), "session", None)):
            return True
        if self._completed(message, reply, self.restart_fn) == reg.PROBE_RESTART.op["restart"]:
            return True
        at = m.REQUEST_HEADER + 4                                   # baud(u32) step(u8)
        return (self._completed(message, reply, self.speed_fn) == OP_PORT_SPEED and len(message) > at
                and message[at] == SPEED_STEP["revert"])

    def _send(self, message: bytes) -> bytes:
        """`message` and its answer, sent again as core §5.1 allows; each wait at least core §4.4's floor for it."""
        saved = self._req_bound_s
        self._req_bound_s = self._bound_s([message])
        try:
            return self._send_loop(message)
        finally:
            self._req_bound_s = saved

    def _send_loop(self, message: bytes) -> bytes:
        corr = self._corr(message)
        waited = broken = 0                        # resends after a wait / after a broken frame
        while True:
            self._write([message])
            try:
                return self._recv_for(corr)
            except (cobs.CorruptFrame, TimeoutError, FramingLost) as e:
                corrupt = isinstance(e, cobs.CorruptFrame)
                if corrupt:
                    self.corrupt += 1
                self._strike(e)
                self.link_error = e
                self._recover()
                # a broken frame on a held serial port: something arrives, the line is not lost - the answer was
                # broken; resend at once, a few times (host guide §8). A wait with nothing: one resend (core §5.1)
                if corrupt and self.framing == "cobs" and broken < BROKEN_RESENDS:
                    broken += 1
                elif waited or broken >= BROKEN_RESENDS:
                    self._fail_transport(e)                # the resend got no answer either (core §5.1)
                else:
                    waited += 1
                if not self.resend:
                    self._given_up(e)
                    raise
                # sent once more with the same corr, state-changing ones too: the probe keeps the lock holder's recent
                # results and answers a repeat from them instead of running it twice (core §5.1). A result too large
                # to keep comes back rejected result_lost: the caller reads the state again.
                self.retries += 1

    def exchange(self, messages: list[bytes], max_inflight: int, window_bytes: int) -> list[bytes]:
        """Pipelined: keep up to max_inflight requests and window_bytes outstanding, results in order.

        The probe answers in the order it received; each reply is still matched by correlation id. Frames admitted
        together go out in one write. After a broken or missing reply the link resyncs and the requests not yet
        answered go again with the same corr (oep-core §5.1: the probe answers a repeat from what it kept) - after a
        broken frame on a held serial port up to BROKEN_RESENDS times, after a wait with nothing once (host guide §8);
        a failure past that is raised.
        """
        if self.failed_transport:
            self.recover_transport()                       # nothing else goes out before (core §5.1)
        self._keep_raised()
        replies: list[bytes] = []
        rest, waited, broken = list(messages), 0, 0
        while True:
            got: list[bytes] = []
            try:
                self._exchange_once(rest, max_inflight, window_bytes, got)
                replies += got
                break
            except LINK_ERRORS as e:
                replies += got
                rest = rest[len(got):]
                self._strike(e)
                if not self.resend:
                    self._given_up(e)
                    raise
                if isinstance(e, cobs.CorruptFrame) and self.framing == "cobs" and broken < BROKEN_RESENDS:
                    broken += 1
                elif waited or broken >= BROKEN_RESENDS:
                    if not self._speed_fallback(e):
                        self._fail_transport(e)            # the resends went unanswered: every one outstanding fails
                    self.failed_transport = ""
                    got = []
                    self._exchange_once(rest, max_inflight, window_bytes, got)
                    replies += got
                    break
                else:
                    waited += 1
                self.retries += 1
        self._step_down_if_due()
        return replies

    # ---- port_speed (oep-if-link §3) ------------------------------------------------------------------
    def set_baud(self, rate: int, fallback: int | None = None) -> int:
        """The host side of the serial port to `rate` (pyserial's baudrate), what was read so far dropped. The host
        switches to the baud it asked for; `fallback` (the probe's answer, the rate it really makes) is set only when
        the OS refuses `rate` (oep-if-link §3 host 1). -> the rate set."""
        if hasattr(self.stream, "baudrate"):
            try:
                self.stream.baudrate = rate
            except BAUD_ERRORS:
                if fallback is None or fallback == rate:
                    raise
                self.stream.baudrate = fallback
                rate = fallback
        self.baud = rate
        if self.framing == "cobs":
            time.sleep(SWITCH_SETTLE_S)               # the probe switches once its answer is out: let both ends settle
            self._buf.clear()
            self.stream.reset_input_buffer()
        return rate

    def confirm_raw(self, timeout: float, floor: bool = False) -> bool:
        """A confirm straight on the link (not through the host): True when its answer came within `timeout`. On a held
        serial port a broken frame is normally the awaited answer (§5.2), but a confirm sent to re-sync a measurement
        reads past the broken leftovers of the lost frames it follows: it keeps reading until its own answer or the
        deadline, not giving up on the first broken one. A shorter `timeout` than core §4.4's floor is a confirm
        repeated before the earlier one's floor (core §4.4, transports §4); `floor`: the last one before the host
        decides that no answer came - it waits at least its floor (`wait_floor_s`)."""
        corr = self.corr_source()
        confirm = m.Request(corr, m.CORE_FN, m.OP_CONFIRM, self.confirm_body()).pack()
        self._write([confirm])
        if floor:
            timeout = max(timeout, self.wait_floor_s(self._bound_s([confirm])))
        saved = self.timeout
        deadline = time.monotonic() + timeout
        self._own += 1
        try:
            while True:
                self.timeout = max(0.0, deadline - time.monotonic())
                try:
                    self._confirmed(self._recv_for(corr))
                    self.failed_transport = ""             # a confirm answered: the transport is in step (§5.1)
                    return True
                except cobs.CorruptFrame:
                    if time.monotonic() >= deadline:
                        return False                   # the leftovers never cleared within the window
                except (TimeoutError, FramingLost):
                    return False
        finally:
            self.timeout = saved
            self._own -= 1

    def _confirm_within(self, wait_s: float, each_s: float) -> bool:
        """Confirms, each waiting `each_s`, until one is answered (True) or `wait_s` has passed (False); the last one
        waits its whole core §4.4 floor before it counts as unanswered (transports §3: "最後の送り直しの待ち時間が過ぎても")."""
        deadline = time.monotonic() + wait_s
        while True:
            last = time.monotonic() + each_s >= deadline
            if self.confirm_raw(each_s, floor=last):
                return True
            if last:
                return False

    def confirm_tries(self, tries: int, each_s: float) -> bool:
        """Up to `tries` confirms, each waiting `each_s` (repeated before the earlier one's floor, core §4.4), the last
        its whole floor: True as soon as one is answered."""
        return any(self.confirm_raw(each_s, floor=i == tries - 1) for i in range(tries))

    def back_to_base(self, wait_s: float = OPEN_RETRY_S) -> bool:
        """The host at the boot speed again, and the probe confirmed there: confirms every 0.25 s up to `wait_s`
        (default port_speed_idle_ms + host_wait_add_ms, the port_speed procedure (README); a probe still trying waits out its verify_ms,
        one committed goes back once no good frame came for port_speed_idle_ms - the confirms at the boot speed are not
        good frames at its rate)."""
        self.inflight_cap = 0
        if self.base_baud is None:
            return False
        self.set_baud(self.base_baud)
        return self._confirm_within(wait_s, 0.25)

    def _raised(self) -> bool:
        return self.base_baud is not None and self.baud != self.base_baud

    def keep_alive(self) -> bool:
        """While a raised rate is in force and a session holds the port: a keepalive when the link has been quiet for
        `keepalive_s` (1 s, under half of port_speed_idle_ms: the port_speed procedure (README)). The probe goes back to the boot speed
        after port_speed_idle_ms (3 s) with no good frame (oep-if-link §3); every request already does this before it goes
        out, so only a caller that sits idle for long (waiting on a person, a sleep between requests) calls it - often
        is fine, it sends nothing otherwise. True when a keepalive went out."""
        if not self._raised() or self.keepalive_frame is None or not self.held():
            return False
        if time.monotonic() - self.last_tx < self.keepalive_s:
            return False
        self.last_tx = time.monotonic()            # before sending: send() asks again and must not recurse
        self._own += 1
        try:
            self.send(self.keepalive_frame())
        finally:
            self._own -= 1
        return True

    def _keep_raised(self) -> None:
        """keep_alive before a request; a keepalive that fails is left to the request itself to find out."""
        try:
            self.keep_alive()
        except (TimeoutError, cobs.CorruptFrame, FramingLost):
            pass

    def _in_use(self) -> bool:
        """A raised rate in force outside raise_speed's own trial (where every failure is handled there)."""
        return self.fallback and self._raised()

    def _wait(self) -> float:
        """How long one answer is waited for: the link's timeout; raised and in use, at most RAISED_FIRST_WAIT_S (a
        third of port_speed_idle_ms) and a quarter of the session's lease (at least RAISED_WAIT_MIN_S) - the resend at
        the raised rate must reach the probe before it has gone back after port_speed_idle_ms without a good frame, and
        the fallback (both waits, the confirm at the boot speed, the request again there) must end well inside the
        lease (the port_speed procedure (README)). A request that may take longer on the probe (Host.expecting: a run's
        timeout_ms, a dmi list's waits, ...; the probe counts neither the lease nor port_speed_idle_ms meanwhile, core
        §6.1, oep-if-link §3) waits at least that. Every wait but the link's own is at least core §4.4's floor
        (`wait_floor_s`: argument time + host_wait_add_ms + the transfer time), at a raised rate too."""
        wait = self.timeout
        if self._in_use():
            wait = min(self.timeout, RAISED_FIRST_WAIT_S)
            lease = self.lease_s()
            if lease is not None:
                wait = min(wait, max(RAISED_WAIT_MIN_S, lease / 4))
        if self._own and self._req_bound_s is None:
            return wait                                           # a read of the link's own (pump, a repeated confirm)
        return max(wait, self.wait_floor_s(self._req_bound_s))    # never under core §4.4's floor

    def _strike(self, e: Exception) -> None:
        """A request's answer did not come (`e`): a lost frame (the port_speed procedure (README): counted at the boot speed for the
        baseline, raised and in use for the window). Broken frames are counted where they are read (`_recv`)."""
        if isinstance(e, TimeoutError):
            self._count("lost")

    def _count(self, kind: str) -> None:
        """One frame the host side saw while a session holds the port: `kind` good / broken / lost. At the boot speed
        it goes into this session's baseline (`base_counts`); raised and in use into the 3 s window, judged on every
        bad one (the port_speed procedure (README)): IN_USE_MIN_FRAMES or more in the window and a ratio over
        max(2 x baseline, IN_USE_FLOOR) make the link step down at the next safe point. While the rate is in its
        probation (`probation`), its frames are also judged as the verify judges a flow: FLOW_FAIL_MIN or more broken
        or lost and a ratio over max(2 x baseline, VERIFY_FLOOR) step down at once (a verify failure, not an in-use
        one); a good frame once probation_bytes have moved and probation_s have passed ends the probation."""
        if self.base_baud is None or not self.held():
            return
        if self.baud == self.base_baud:
            self.base_counts[kind] += 1
            return
        if not self._in_use():
            return
        now = time.monotonic()
        p = self.probation
        if p is not None and p.rate == self.baud:
            p.frames += 1
            if kind != "good":
                p.bad += 1
                ratio = p.bad / p.frames
                if not self.step_due and p.bad >= FLOW_FAIL_MIN and ratio > p.threshold:
                    self.step_ratio = ratio
                    self.step_due = (f"in probation: {p.bad} of {p.frames} frames broken or lost at {self.baud} after "
                                     f"{p.moved} bytes ({ratio:.1%}, over {p.threshold:.0%})")
            elif p.moved >= p.bytes and now - p.started >= p.seconds:
                self._probation_passed(p)
        self.window.append((now, kind != "good"))
        while self.window and now - self.window[0][0] > IN_USE_WINDOW_S:
            self.window.popleft()
        if kind == "good" or self.step_due or len(self.window) < IN_USE_MIN_FRAMES:
            return
        bad = sum(1 for _, b in self.window if b)
        ratio, threshold = bad / len(self.window), max(2 * self.baseline_ratio, IN_USE_FLOOR)
        if ratio > threshold:
            self.step_ratio = ratio
            self.step_due = (f"{bad} of {len(self.window)} frames broken or lost within {IN_USE_WINDOW_S:g} s at "
                             f"{self.baud} ({ratio:.1%}, over {threshold:.0%})")

    def _moved(self, n: int) -> None:
        """Bytes on the line at a raised rate in use (both ways): the probation counts them."""
        p = self.probation
        if p is not None and self._in_use() and p.rate == self.baud:
            p.moved += n
            p.trial.probation_bytes = p.moved

    def _probation_passed(self, p: Probation) -> None:
        self.probation = None
        p.trial.probation = "passed"
        p.trial.probation_bytes = p.moved
        if self.record is not None and self.record_key is not None:
            self.record.note(*self.record_key, p.rate, passed=True, phase="probation")

    def _step_down_if_due(self) -> None:
        if self.step_due and self._in_use():
            self._step_down(self.step_due)

    def _step_down(self, why: str) -> None:
        """Leave the raised rate: port_speed step 2 at it (STEP_DOWN_WAIT_S, never sent again: a probe that already
        went back cannot hear it, and a committed one goes back after port_speed_idle_ms anyway), the host at
        the boot speed, a confirm there (ConnectionError when none is answered), then the next lower candidate
        (`_step_lower`)."""
        rate = self.baud
        self.step_due = ""
        self.window.clear()
        lost = False                               # the revert went out and its answer did not come
        if self.session_frame is not None and self.speed_port is not None and self.speed_fn is not None:
            saved = self.timeout, self.resend, self.fallback
            self.timeout, self.resend, self.fallback = STEP_DOWN_WAIT_S, False, False
            self._own += 1
            try:
                self._send(self.session_frame(OP_PORT_SPEED, struct.pack("<IBH", 0, SPEED_STEP["revert"], 0),
                                              self.speed_fn))
            except LINK_ERRORS:
                lost = True
            finally:
                self.timeout, self.resend, self.fallback = saved
                self._own -= 1
        if not self.back_to_base():
            raise ConnectionError(f"the probe answers neither at {rate} nor at the boot speed {self.base_baud}")
        hst = getattr(self, "bound_host", None)
        if lost and hst is not None:
            # oep-if-link §3: "try/commit/revertの応答を失った場合は、起動時/試した速さでconfirmと新しいcorrのport_stateを
            # 使って復旧する" - the confirm above, then the port's phase now (never an old answer's)
            state = port_state(hst, self.speed_fn)
            if state is not None and state != (self.base_baud, 0):
                raise ConnectionError(f"after the revert from {rate}: the port reports {state[0]} in phase {state[1]}, "
                                      "not the boot speed")
        self._stepped(rate, why)
        self._step_lower()

    def _stepped(self, rate: int, why: str) -> None:
        """`rate` broke (in its probation or later in use): not used again in this session, nor anything at or above it
        (raise_speed and the step down skip them); the report and the record say so. A probation's failure is a verify
        failure (phase "probation"), a later one an in-use failure (phase "in_use"); either measured within settle_s
        of a breakdown at another rate is written unknown."""
        p, self.probation = self.probation, None
        in_probation = p is not None and p.rate == rate
        if in_probation and not why.startswith("in probation"):
            why = f"in probation: {why}"
        self.unusable[rate] = self.failed[rate] = why
        if self.speed is not None:
            self.speed.rate, self.speed.chosen = self.base_baud, None
            self.speed.stepped_down, self.speed.down_why = True, why
            self.speed.step_downs.append(StepDown(time.time(), rate, why, self.step_ratio, self.base_baud,
                                                  in_probation))
        if in_probation:
            p.trial.probation = "failed"
        self.step_ratio = None
        if self.record is not None and self.record_key is not None:
            self.record.note(*self.record_key, rate, passed=None if in_probation and p.settling else False,
                             phase="probation" if in_probation else "in_use")
        self.broke_at, self.broke_rate = time.monotonic(), rate

    def _step_lower(self) -> None:
        """After a breakdown in use, back at the boot speed: the next lower candidate of the last raise_speed's plan
        that has not failed in this session (below every rate that has) gets a fresh try -> confirm -> verify ->
        commit, the next after it if that fails; none left (or none passes): the boot speed for the rest of the
        session. The report's last step down says where the link went (`to`)."""
        plan = self.speed_plan
        if plan is None or plan.session != self.unusable_session or not self.unusable:
            return
        ceiling = min(self.unusable.keys() | self.failed.keys())
        lower = sorted({r for r in plan.rates if r < ceiling}, reverse=True)
        if lower:
            saved = self.fallback
            self.fallback = False                  # every failure there is handled there
            self._own += 1
            try:
                plan.go(lower)
            finally:
                self.fallback = saved
                self._own -= 1
        if self.speed is not None and self.speed.step_downs:
            self.speed.step_downs[-1].to = self.baud

    def _speed_fallback(self, e: Exception | None = None) -> bool:
        """A request failed (its resend at the raised rate too) while a raised rate was in use. Broken frames (the probe
        still answers at that rate) or a step down already due: step down (`_step_down`). No answer at all: the probe
        went back (port_speed_idle_ms, a lapse) or the line lost both - back to the boot speed, confirmed, then the next
        lower candidate.
        Either way the rate (and anything above it) is not used again in this session. True = send again there."""
        if not self._in_use() or self.base_baud is None:
            return False
        rate = self.baud
        if self.step_due or not isinstance(e, TimeoutError):
            self._step_down(self.step_due or f"frames kept breaking at {rate} ({type(e).__name__})")
            return True
        if not self.back_to_base():
            raise ConnectionError(f"the probe answers neither at {rate} nor at the boot speed {self.base_baud}")
        self.speed_lost += 1
        self.step_due = ""
        self.window.clear()
        if self.speed is not None:
            self.speed.lost = True
        self._stepped(rate, f"no answer at {rate} (the probe went back by itself)")
        self._step_lower()
        return True

    def _exchange_once(self, messages: list[bytes], max_inflight: int, window_bytes: int,
                       replies: list[bytes]) -> list[bytes]:
        """`messages` pipelined once; each answer waited for at least core §4.4's floor of the slowest of them."""
        saved = self._req_bound_s
        self._req_bound_s = self._bound_s(messages)
        try:
            return self._exchange_pipelined(messages, max_inflight, window_bytes, replies)
        finally:
            self._req_bound_s = saved

    def _exchange_pipelined(self, messages: list[bytes], max_inflight: int, window_bytes: int,
                            replies: list[bytes]) -> list[bytes]:
        outstanding: list[tuple[int, int]] = []      # (correlation, size) of requests in flight
        batch: list[bytes] = []
        try:
            for msg in messages:
                size = len(msg) + 2
                while outstanding and (len(outstanding) >= max_inflight
                                       or sum(s for _, s in outstanding) + size > window_bytes):
                    if batch:
                        self._write(batch)
                        batch = []
                    replies.append(self._recv_for(outstanding.pop(0)[0]))
                batch.append(msg)
                outstanding.append((self._corr(msg), size))
            if batch:
                self._write(batch)
            while outstanding:
                replies.append(self._recv_for(outstanding.pop(0)[0]))
        except (cobs.CorruptFrame, TimeoutError, FramingLost) as e:
            if isinstance(e, cobs.CorruptFrame):
                self.corrupt += 1
            self.link_error = e
            self._recover()
            raise
        return replies

    # A serial port on an OS CDC driver loses data when the probe's answers burst past what the driver buffers (Linux
    # cdc_acm, HS: 16 x 512 B URBs; 8 x 1008 B frames in flight lost 20-30 % on an ESP32-P4, 7 lost none - oep-spec
    # docs/link-measurements.ja.md §1.1). The expected answer bytes in flight stay under this on COBS links; 0 = no cap.
    ANSWER_BURST_MAX = 6144

    def inflight_for(self, limits: dict) -> int:
        """How many requests this link keeps in flight: the probe's max_inflight, the port_speed verify's cap, and on a
        serial port the answer-burst bound (ANSWER_BURST_MAX over a whole COBS frame of max_frame bytes)."""
        n = min(limits["max_inflight"], self.inflight_cap or 255)
        if self.framing == "cobs" and self.answer_burst and limits.get("max_frame"):
            n = min(n, max(1, self.answer_burst // cobs.frame_max(limits["max_frame"])))
        return max(1, n)

    def bind(self, limits: dict):
        """This link's exchange with the probe's limits (core confirm), for Host(exchange=...)."""
        return lambda msgs: self.exchange(msgs, self.inflight_for(limits), limits["window"])

    def attach_host(self, hst) -> None:
        """Bind to a host: its correlation counter for the resync, and after a confirm, the probe's
        limits (in-flight, window, max_frame) for pipelining and the framing check."""
        self._bind_host(hst)
        limits = self.probe(hst)
        hst.exchange = self.bind(limits)

    def _bind_host(self, hst) -> None:
        self.bound_host = hst
        self.corr_source = hst.next_corr
        self.held = lambda: hst.session is not None
        self.session_frame = lambda op, payload, fn=None: m.Request(
            hst.next_corr(), m.CORE_FN if fn is None else fn, op, payload, hst.session).pack()
        self.keepalive_frame = lambda: self.session_frame(m.OP_KEEPALIVE, b"")
        self.lease_s = lambda: hst.lease_ms / 1000 if hst.session is not None and hst.lease_ms else None
        hst.before_request = self._keep_raised      # the keepalive before the request's corr is taken (core §4.1)
        self.expected_s = lambda: hst.expect_ms / 1000
        self.confirm_body = hst.confirm_body        # the revision in use after the first confirm (core §7.1)
        self.on_boot_id = hst.boot_id_seen          # the link's own confirms (resync, recovery): a reboot shows
        self.on_reopen = hst.transport_reopened     # a subscribe again moves the pushes to the new one (core §10.3)
        hst.on_limits = self._limits                # every confirm answer: max_frame for the transfer time
        hst.link = self

    def reopen_after_restart(self, hst, wait_s: float) -> dict:
        """After oep.probe.restart's restart (oep-if-restart §2, host guide §5.2; Host.restart_probe): the link closes, waits
        a moment (about 100 ms, host guide §5.2) and opens again as a new open - the probing rule's confirm first (a serial port at its
        boot speed, retried as wait_boot_speed does; a USB device found again by its serial once it has re-enumerated;
        a TCP connection made again) - retried until `wait_s` has passed, then closed (ConnectionError: the probe is
        gone; Host.restart_probe's reopen_s calls this again as the user's reopen). A link on a stream it cannot open again
        (`reopener` None: an in-process virtual bench) keeps the stream, drops what it had read and confirms. Everything the link
        held for the old boot (a raised rate, a failed transport, the read buffer) starts again. -> confirm's limits."""
        deadline = time.monotonic() + wait_s
        if self._raised():
            self.set_baud(self.base_baud)                  # the probe starts at its boot speed (oep-if-link §3 host 2)
        keep = {k: getattr(self, k) for k in ("transport", "port_path", "reopener", "resend", "wait_add_s")
                if hasattr(self, k)}
        if self.reopener is not None:
            try:
                self.close()
            except Exception:
                pass
        time.sleep(_host.RESTART_AFTER_ANSWER_S)
        while True:
            try:
                stream = self.reopener() if self.reopener is not None else self.stream
                self._setup(stream, self.framing, self.timeout)
                for k, v in keep.items():
                    setattr(self, k, v)
                self._bind_host(hst)
                if self.reopener is not None:
                    limits = self.probe(hst)               # closes the stream again when no valid confirm came
                else:
                    limits = hst.confirm()
                hst.exchange = self.bind(limits)
                return limits
            except Exception as e:                         # not there yet: no device, no port, no answer
                if time.monotonic() >= deadline:
                    if self.reopener is not None:
                        try:
                            self.close()                   # gone (oep-if-restart §2): nothing more goes to it
                        except Exception:
                            pass
                    raise ConnectionError(f"the probe did not come back within {wait_s:.1f} s of its restart "
                                          f"({type(e).__name__}: {e})") from e
                time.sleep(0.1)

    def _limits(self, limits: dict) -> None:
        """confirm's answer on this transport: until the first one the transfer time counts min_max_frame (64), then
        the max_frame of the latest (core §4.4); a length-framed reader bounds frames by it."""
        if limits.get("max_frame"):
            self.max_frame = limits["max_frame"]
            if self.framing == "length":
                self.frames.max_frame = limits["max_frame"]

    def probe(self, hst) -> dict:
        """The probing rule (transports §3): every device or port this client opens - one it has not identified, and a
        project VID:PID device too - gets a confirm first, and nothing else until a valid answer
        (completed, the same corr, a payload starting OEP!) came back. None: the link is closed and NotOepProbe raised.
        Vendor bulk / HID: one confirm and its one §5.2 resend, each waiting PROBE_WAIT_S (2000 ms, §4.4). A serial
        port first runs wait_boot_speed's confirms (transports §4, after a raised speed: repeated for port_speed_idle_ms +
        host_wait_add_ms at the boot speed, a previous host's raised rate running out), then the checked confirm. TCP (a host-side
        broker, which opens the probe itself) keeps the link's timeout. -> confirm's limits."""
        transport = getattr(self, "transport", None)
        saved = self.timeout, self.resend
        self._probing = True
        try:
            if self.framing == "cobs" and transport == "serial":
                self.wait_boot_speed()
            elif transport != "tcp":
                self.timeout, self.resend = PROBE_WAIT_S + self.transfer_s(), True
            if self.framing == "length":
                # transports §5: the first confirm on a length-prefixed port waits for quiet input and longer than
                # probe_frame_gap_ms since this host last wrote there
                if not self._whole_frames():
                    self.frames.discard_until_quiet(RESYNC_QUIET_S, self._quiet_limit_s())
                self._settle_before_confirm()
            return hst.confirm()
        except Exception as e:
            self.timeout, self.resend = saved
            try:
                self.close()
            except Exception:
                pass
            where = self.port_path or transport or "the link"
            raise NotOepProbe(f"{where}: no valid confirm answer ({type(e).__name__}: {e}); closed, nothing else "
                              "sent (transports §3)") from e
        finally:
            self.timeout, self.resend = saved
            self._probing = False

    def wait_boot_speed(self, wait_s: float | None = None) -> None:
        """A serial port just opened: confirm at the boot speed, retried for OPEN_RETRY_S (port_speed_idle_ms +
        host_wait_add_ms; at least the link's timeout) - a host that raised the speed and died leaves the probe at that
        rate until port_speed_idle_ms runs out (transports §4, oep-if-link §3). TimeoutError when none was answered."""
        wait_s = max(OPEN_RETRY_S, self.timeout) if wait_s is None else wait_s
        if not self._confirm_within(wait_s, min(self.timeout, OPEN_TRY_S)):
            raise TimeoutError(f"no answer to confirm at {self.baud} for {wait_s:.1f} s")

    def close(self) -> None:
        kept = getattr(getattr(self, "bound_host", None), "kept", None)
        if kept is not None:
            kept.release()                               # the kept session file goes back (its id stays for the next run)
        _exclusive_off(self.stream)                      # (a stream open_serial did not open: off here too)
        self.stream.close()


def open_usb_host(vid: int = USB_VID, pid: int = USB_PID, serial: str | None = None, timeout: float = 3.0,
                  transports: tuple[str, ...] = ("vendor", "hid"), *, urb_size: int | None = None,
                  depth: int | None = None, backlog_max: int | None = None):
    """A Host on the probe's USB device (the P4's HS OTG port), trying its ways in in the transports §3 order: vendor bulk,
    then vendor-defined HID (when raw USB is not permitted or the probe offers no vendor interface). A CDC port is
    opened by path (open_host). Length-prefixed frames on all of them. The device is one the caller chose (or named),
    not one identified: each way in is probed by the confirm-only rule (SerialLink.probe); one that gives no valid
    answer is closed and the next tried. NotOepProbe when every opened way in failed that way. `urb_size` / `depth`:
    the vendor way's IN transfers (UsbAsyncStream.URB_SIZE x DEPTH by default). `backlog_max`: the bytes it holds for
    the host at most (OEP_USB_BACKLOG_MB, else UsbAsyncStream.BACKLOG_MAX; usb_stream.backlog_bytes)."""
    from . import host
    errors, probed = [], []
    sizes = {k: v for k, v in (("urb_size", urb_size), ("depth", depth), ("backlog_max", backlog_max))
             if v}   # only when the caller chose them
    for kind in transports:
        try:
            stream = _open_usb_stream(kind, vid, pid, serial, **sizes)
        except (OSError, FileNotFoundError, ImportError) as e:
            errors.append(f"{kind}: {e}")
            continue
        except Exception as e:                           # usb1.USBError / usb.core.USBError (access, busy)
            errors.append(f"{kind}: {type(e).__name__}: {e}")
            continue
        lk = SerialLink.on_stream(stream, "length", timeout)
        lk.transport = kind
        lk.reopener = lambda kind=kind: _open_usb_stream(kind, vid, pid, serial, **sizes)   # re-enumerated after a restart
        hst = host.Host(lk.send)
        try:
            lk.attach_host(hst)
        except NotOepProbe as e:
            errors.append(f"{kind}: {e}")
            probed.append(kind)
            continue
        return hst
    message = f"no way in to {vid:04x}:{pid:04x}: " + "; ".join(errors)
    if probed:
        raise NotOepProbe(message)
    raise FileNotFoundError(message)


def is_project_device(vid: int, pid: int) -> bool:
    """transports §3: the only automatic identification of an OEP probe - the project's own USB VID:PID (PROJECT_VID_PIDS,
    from the registry's usb). Nothing else (iProduct, interface class values) identifies one."""
    return (vid, pid) in PROJECT_VID_PIDS


def project_serial_ports() -> list[tuple[str, str | None]]:
    """The serial ports (a probe's USB CDC) of devices with the project's VID:PID (transports §3: every CDC of an OEP probe
    is a serial port), as (port path, USB serial = unit id), from pyserial's list. A probe with no vendor bulk or HID
    (CDC only, as an RP2040 / RP2350 one) is found this way."""
    return [(path, serial) for path, serial, _ in _project_port_infos()]


def _project_port_infos() -> list[tuple[str, str | None, str | None]]:
    """project_serial_ports with each port's USB location (pyserial's, without the interface part: "1-2.3")."""
    from serial.tools import list_ports
    return [(p.device, p.serial_number, (getattr(p, "location", None) or "").split(":")[0] or None)
            for p in list_ports.comports() if p.vid is not None and is_project_device(p.vid, p.pid)]


WAYS_IN = ("vendor", "hid", "cdc")   # a device's ways in, in the order a bare usb tries them (transports §3)


@dataclass
class UsbProbe:
    """One USB device on the project's VID:PID, whatever ways in it has: its USB serial (the unit id, None when it could
    not be read), its ways in (WAYS_IN order), its CDC serial ports, and its USB location (bus-ports) when known."""
    unit_id: str | None
    ways: list[str] = field(default_factory=list)
    ports: list[str] = field(default_factory=list)
    location: str | None = None

    def __str__(self) -> str:
        who = self.unit_id or f"no USB serial (at {self.location or 'an unknown place'})"
        ways = [f"cdc {' '.join(self.ports)}" if w == "cdc" and self.ports else w for w in self.ways]
        return f"{who}: {', '.join(ways) or 'no way in'}"


class SeveralProbes(ValueError):
    """A bare usb target found more than one probe on the project's VID:PID and does not guess which: name one
    (as oep://<unit_id>, or its serial port). `probes` lists them (UsbProbe)."""

    def __init__(self, message: str, probes: list[UsbProbe]):
        super().__init__(message)
        self.probes = probes


def _libusb_devices(vid: int, pid: int) -> list[dict]:
    """The USB devices on vid:pid as libusb sees them: {serial, location, ways}. Empty without python-libusb1 and pyusb.
    A HID interface counts as the way in hid (its report descriptor is not read here); a CDC (class 2 or 0x0A) as cdc."""
    vendor = tuple(reg.USB[k] for k in ("vendor_bulk_class", "vendor_bulk_subclass", "vendor_bulk_protocol"))

    def way(cls, sub, proto):
        return "vendor" if (cls, sub, proto) == vendor else "hid" if cls == 3 else "cdc" if cls in (2, 0x0A) else None

    out = []
    try:
        import usb1
    except ImportError:
        try:
            import usb.core
            import usb.util
        except ImportError:
            return []
        try:
            devices = list(usb.core.find(find_all=True, idVendor=vid, idProduct=pid))
        except Exception:                                    # no libusb backend
            return []
        for dev in devices:
            try:
                serial = usb.util.get_string(dev, dev.iSerialNumber) or None
            except Exception:
                serial = None
            ways = set()
            try:
                for cfg in dev:
                    for intf in cfg:
                        ways.add(way(intf.bInterfaceClass, intf.bInterfaceSubClass, intf.bInterfaceProtocol))
            except Exception:
                pass
            ports = getattr(dev, "port_numbers", None)
            out.append({"serial": serial, "location": f"{dev.bus}-{'.'.join(map(str, ports))}" if ports else None,
                        "ways": ways - {None}})
        return out
    try:
        with usb1.USBContext() as ctx:
            for dev in ctx.getDeviceIterator(skip_on_error=True):
                if dev.getVendorID() != vid or dev.getProductID() != pid:
                    continue
                serial = None
                try:
                    h = dev.open()
                    try:
                        serial = h.getSerialNumber() or None
                    finally:
                        h.close()
                except Exception:                            # no access: the serial is left unknown
                    pass
                ways = set()
                try:
                    for s in dev.iterSettings():
                        ways.add(way(s.getClass(), s.getSubClass(), s.getProtocol()))
                except Exception:
                    pass
                try:
                    ports = dev.getPortNumberList()
                    location = f"{dev.getBusNumber()}-{'.'.join(map(str, ports))}" if ports else None
                except Exception:
                    location = None
                out.append({"serial": serial, "location": location, "ways": ways - {None}})
    except Exception:                                        # no libusb at all
        return out
    return out


def _hidapi_devices(vid: int, pid: int) -> list[dict]:
    """The vendor-defined HID interfaces on vid:pid as hidapi sees them (the OS's HID driver): {serial, location: None,
    ways: {hid}}. Empty without hidapi."""
    try:
        import hid
        infos = hid.enumerate(vid, pid)
    except Exception:
        return []
    return [{"serial": i.get("serial_number") or None, "location": None, "ways": {"hid"}} for i in infos
            if not (i.get("usage_page", 0) and i["usage_page"] != reg.USB["hid_usage_page"])]   # OEP's HID (transports §3)


def _merge_probes(usb: list[dict], hid: list[dict], ports: list[tuple[str, str | None, str | None]]) -> list[UsbProbe]:
    """One UsbProbe per device: entries of the three lists are the same device when their USB serials match (case
    aside), or, when one has no serial, when their locations match. A device's ways in are counted once, however many
    interfaces or lists show them. A HID entry with no serial is left out when libusb listed devices (it saw the HID
    interfaces itself). An `x-` serial is no unit_id to group by (core §7.5: "host は `x-` で始まる unit_id で経路を
    まとめず"): such entries are told apart by their location only."""
    probes: list[UsbProbe] = []

    def key(serial):
        return serial.lower() if serial and not serial.lower().startswith("x-") else None

    def add(serial, location, ways, port=None):
        for p in probes:
            same = (key(serial) and key(serial) == key(p.unit_id)) or \
                (location and p.location == location and not (key(serial) and key(p.unit_id)))
            if same:
                break
        else:
            p = UsbProbe(None)
            probes.append(p)
        p.unit_id = p.unit_id or serial
        p.location = p.location or location
        p.ways = [w for w in WAYS_IN if w in p.ways or w in ways]
        if port and port not in p.ports:
            p.ports.append(port)

    for d in usb:
        add(d["serial"], d["location"], d["ways"])
    for d in hid:
        if key(d["serial"]) or not usb:
            add(d["serial"], d["location"], d["ways"])
    for path, serial, location in ports:
        add(serial, location, {"cdc"}, path)
    return probes


def usb_probes(vid: int = USB_VID, pid: int = USB_PID) -> list[UsbProbe]:
    """Every USB device on vid:pid (by default the project's, transports §3), each once whatever ways in it has: vendor
    bulk and HID from libusb (and hidapi), CDC serial ports from pyserial's list."""
    ports = _project_port_infos() if (vid, pid) in PROJECT_VID_PIDS else []
    return _merge_probes(_libusb_devices(vid, pid), _hidapi_devices(vid, pid), ports)


def check_unit_id(hst, unit_id: str) -> None:
    """A device opened by its named unit_id (transports §3): after confirm, fn 0's describe must say that unit_id; otherwise
    the link is closed and UnitIdMismatch raised (nothing else is sent)."""
    from . import core
    said = None
    try:
        # the first copy only: one not of 1-32 bytes (broken) is not used and no later one stands in (core §2.3, §7.5)
        said = core.unit_id(hst)
    except Exception as e:
        hst.link.close()
        raise UnitIdMismatch(f"unit id {unit_id}: describe failed ({type(e).__name__}: {e}); closed") from e
    if said is None or said.lower() != unit_id.lower():
        hst.link.close()
        raise UnitIdMismatch(f"the probe named as unit_id {unit_id} (its USB serial or its _oep._tcp TXT) says unit_id "
                             f"{said!r} in describe; closed")


def find_usb(unit_id: str) -> tuple[int, int]:
    """The VID:PID of the USB device whose serial number is `unit_id` (transports §3, core §7.5) - how a host that kept a probe's
    unit_id (oep://<unit_id>) finds it again whatever VID:PID it enumerates with. The serial alone
    decides (no iProduct or class check): the device is a named one, opened without identification, probed by confirm
    and checked by describe's unit_id (open_host does both, check_unit_id)."""
    want = unit_id.lower()
    try:
        import usb1
        with usb1.USBContext() as ctx:
            for dev in ctx.getDeviceIterator(skip_on_error=True):
                try:
                    h = dev.open()
                except Exception:                            # no access to this one: not ours to judge
                    continue
                try:
                    if (h.getSerialNumber() or "").lower() == want:
                        return dev.getVendorID(), dev.getProductID()
                except Exception:
                    pass
                finally:
                    h.close()
    except ImportError:
        import usb.core
        import usb.util
        for dev in usb.core.find(find_all=True):
            try:
                serial = usb.util.get_string(dev, dev.iSerialNumber) or ""
            except Exception:
                continue
            if serial.lower() == want:
                return dev.idVendor, dev.idProduct
    raise FileNotFoundError(f"no USB device with serial number (unit id) {unit_id}")


def _open_usb_stream(kind: str, vid: int, pid: int, serial: str | None, urb_size: int | None = None,
                     depth: int | None = None, backlog_max: int | None = None):
    if kind == "hid":
        from .hid_stream import open_hid
        return open_hid(vid, pid, serial)
    from .usb_stream import UsbAsyncStream, UsbBulkStream, UsbProcessStream
    try:
        import usb1  # noqa: F401  python-libusb1: queued asynchronous IN transfers (streaming near the HS ceiling)
        # The transfers in a process of their own by default (POSIX: it takes its pipes by fd): a host thread holding the
        # GIL no longer stops them (P4X at 40 MB/s beside a host under load: 3 of 6 runs lost data on a thread, none of
        # 3 in a process - wireskein, 2026-10-20). OEP_USB_STREAM=thread: on this process's thread, as before.
        if os.name == "posix" and os.environ.get("OEP_USB_STREAM", "process") != "thread":
            try:
                return UsbProcessStream.open(vid, pid, serial, urb_size=urb_size, depth=depth, backlog_max=backlog_max)
            except (TimeoutError, ChildProcessError, PermissionError) as e:   # the process itself did not run
                import warnings
                warnings.warn(f"the USB stream's process did not start ({e}); its thread instead", RuntimeWarning)
        return UsbAsyncStream.open(vid, pid, serial, urb_size=urb_size, depth=depth, backlog_max=backlog_max)
    except ImportError:
        return UsbBulkStream.open(vid, pid, serial)


TCP_TIMEOUT = 15.0   # behind a broker: outlast its own 3 s retry towards the probe, and never send again ourselves


def open_host(target: str, timeout: float | None = None, resend: bool | None = None, *, baud: int = BASE_BAUD,
              port_speed=None, flows=None, verify: bool | None = None, record=False, max_tries: int | None = None,
              lease_ms: int = 3000, owner: str | None = None, keep_session: bool = True, broker: bool = True):
    """A Host on `target`, with the link's pipelining bound to the probe's limits (core confirm): Host.pipeline and
    everything built on it (flash, capture reads) then keep several requests in flight.

    target: an OEP address, oep://<unit_id>[/<port>[/<target>]][?via=<route>] (host guide §5.3; parse_address): without
    via the probe's USB device (found by its USB serial = unit_id, whatever VID:PID: vendor bulk, then HID, then its one
    CDC port), else the TCP probe DNS-SD finds by its `_oep._tcp` TXT unit_id; via=usb / bulk / hid / cdc / net keeps to
    that route, via=tcp:<host>:<port> and via=tty:<path> name it. On every route describe's unit_id must be the one named,
    or the link is closed (UnitIdMismatch); the address is kept as `hst.address`. Short forms for a probe whose unit_id is
    not known (a tool's convenience, not an address): a serial port path (COM3 on Windows); tcp://HOST[:PORT] (without a
    port, the one DNS-SD finds for that host); a bare `usb` - every device on the project's VID:PID (usb_probes; one
    device counts once whatever ways in it has): exactly one -> it is opened, vendor bulk then HID, else its CDC port;
    several -> SeveralProbes listing them, nothing opened; none -> FileNotFoundError. Every target is probed first by
    the confirm-only rule (transports §3): no valid confirm answer, the link is closed and NotOepProbe raised (a serial
    port retries its confirms for port_speed_idle_ms + host_wait_add_ms first).

    timeout: seconds to wait for a reply (default 3; TCP 15). resend: send a request once more with the same corr when
    its reply was lost (default on; off for TCP, where a broker retries towards the probe itself and a second copy from
    here would only race it - a lost reply is then raised to the caller).

    baud: a serial port's boot speed (the board's profile; every port_speed revert goes back to it). port_speed: the
    candidates to try in order (opt-in, oep-if-link §3; True = raise_speed's default, 500000): the session is taken
    (core.take, `lease_ms`, `owner`) and left open for the caller - who goes on in it, never opening another (a new
    session would end this one, and the rate with it) - and `raise_speed(hst, candidates, flows=, verify=, record=,
    max_tries=)`
    runs (the minimal form unless `verify` / `flows` ask for the full one; `record` off by default); its report is
    `hst.link.speed`. A probe without port_speed, or a link that is not a serial port this host opened, stays at its
    speed (the report says why). A candidate above 500000 is the user's choice only (the port_speed procedure (README)) and
    gets raise_speed's 1 s verify; the session is then taken with at least `lease_for(candidates)` ms.

    keep_session (default on): the host keeps the id of the session it opens in a file per probe (`kept_session`,
    keyed by unit_id), and its first open ends the session a previous run left there (host guide §5: a probe keeps a
    session across a closed transport, transports §3) - so a host run again after a crash or a kill does not meet its
    own old lock. Off: nothing is read or written.

    broker (default on): an oep:// address whose probe a broker serves (host guide §7.2: OEP_BROKER, else the user's
    oep/brokers/<unit_id>.json) is reached through the broker, and its opens carry the sharing extension it takes
    (oep.probe.share, §7.1); no session is kept then (the broker drops a client's session when it goes)."""
    hst = _open_host(target, timeout, resend, baud=baud, keep_session=keep_session, broker=broker)
    if port_speed:
        from . import core
        candidates = DEFAULT_CANDIDATES if port_speed is True else port_speed
        core.take(hst, max(lease_ms, lease_for(candidates, flows, verify)), owner=owner)
        raise_speed(hst, candidates, flows=flows, verify=verify, record=record, max_tries=max_tries)
    return hst


def tcp_address(target: str, timeout: float = 2.0) -> tuple[str, int]:
    """tcp://HOST:PORT -> (host, port); tcp://HOST without a port: the port of the probe DNS-SD finds on that host
    (its SRV record, transports §3 - no port is fixed); none found -> LookupError. [v6]:PORT for an IPv6 address."""
    rest = target[len("tcp://"):].rstrip("/")
    if rest.startswith("["):
        addr, _, tail = rest[1:].partition("]")
        port = tail[1:] if tail.startswith(":") else ""
    elif rest.count(":") == 1:
        addr, _, port = rest.partition(":")
    else:
        addr, port = rest, ""
    addr = addr or "127.0.0.1"
    if port:
        return addr, int(port)
    from . import discovery
    found = discovery.port_of(addr, timeout)
    if found is None:
        raise LookupError(f"{target}: no port given and no _oep._tcp probe found on {addr} by DNS-SD; name it as "
                          f"tcp://{addr}:PORT (the probe's port: a TCP probe need not advertise, transports §3; the reference probe "
                          f"listens on 7450)")
    return addr, found


def _kept(hst, keep_session: bool):
    if keep_session:
        from . import kept_session
        hst.kept = kept_session.KeptSession()
    return hst


ROUTES = ("usb", "bulk", "hid", "cdc", "net")   # the named routes; tcp:<host>:<port> and tty:<path> carry a value


@dataclass(frozen=True)
class Address:
    """An OEP address, oep://<probe>[/<port>[/<target>]][?via=<route>] (host guide §5.3): the place - the probe (its
    unit_id), the port (a label's S) and the target - and the route to it (None: the host's choice)."""
    probe: str
    port: str | None = None
    target: str | None = None
    via: str | None = None

    @property
    def place(self) -> str:
        """The address without its route, as two addresses are compared (case aside) and device locks are keyed."""
        return "oep://" + "/".join(s for s in (self.probe, self.port, self.target) if s)


def _segment_ok(s: str) -> bool:
    return bool(s) and all(c.isascii() and (c.isalnum() or c in "-.") for c in s)


def parse_address(text: str) -> Address:
    """oep://<probe>[/<port>[/<target>]][?via=<route>] -> Address (host guide §5.3). The query comes off first (a tty
    route's path has '/'), then the place splits on '/'. One query only, via; an unknown or repeated one is refused, as is
    an x- unit_id (it names no unit, core §7.5). ValueError for anything else."""
    from urllib.parse import unquote
    if not text.lower().startswith("oep://"):
        raise ValueError(f"{text}: not an oep:// address")
    rest, _, query = text[len("oep://"):].partition("?")
    via = None
    if query:
        for item in query.split("&"):
            name, eq, value = item.partition("=")
            if name != "via" or not eq or via is not None:
                raise ValueError(f"{text}: the only query is one via=<route> (host guide §5.3)")
            via = unquote(value)
        if not (via in ROUTES or via.startswith(("tcp:", "tty:")) and len(via) > 4):
            raise ValueError(f"{text}: via={via}: a route is one of {', '.join(ROUTES)}, tcp:<host>:<port> or tty:<path>")
    segs = rest.split("/")
    if len(segs) > 3 or not all(_segment_ok(s) for s in segs):
        raise ValueError(f"{text}: the place is <probe>[/<port>[/<target>]], each of letters, digits, '-' and '.'")
    if segs[0].lower().startswith("x-"):
        raise ValueError(f"{text}: an x- unit_id names no unit (core §7.5), so no probe is found by it")
    return Address(*segs, via=via)


def _open_address(addr: Address, timeout: float | None, baud: int = BASE_BAUD):
    """The link to addr's probe by its route (host guide §5.3); the caller checks describe's unit_id on every route."""
    from . import host
    via, unit = addr.via, addr.probe
    if via == "net" or (via or "").startswith("tcp:"):
        from . import discovery
        if via == "net":
            where = lambda: tcp_address(discovery.find_unit(unit).target)   # browsed again after a restart (§4.1)
        else:
            fixed = tcp_address("tcp://" + via[len("tcp:"):])
            where = lambda: fixed
        lk = SerialLink.on_stream(TcpStream(*where()), "length", TCP_TIMEOUT if timeout is None else timeout)
        lk.resend = False
        lk.transport = "tcp"
        lk.reopener = lambda: TcpStream(*where())
        hst = host.Host(lk.send)
        lk.attach_host(hst)
        return hst
    if (via or "").startswith("tty:"):
        lk = SerialLink(via[len("tty:"):], 3.0 if timeout is None else timeout, baud)
        lk.transport = "serial"
        hst = host.Host(lk.send)
        lk.attach_host(hst)
        return hst
    try:
        vid, pid = find_usb(unit)
    except FileNotFoundError:
        if via is None:                                  # not on USB: the host's next choice is DNS-SD
            return _open_address(Address(unit, addr.port, addr.target, "net"), timeout, baud)
        raise
    timeout = 3.0 if timeout is None else timeout
    if via in (None, "usb", "bulk", "hid"):
        kinds = {"bulk": ("vendor",), "hid": ("hid",)}.get(via, ("vendor", "hid"))
        try:
            return open_usb_host(vid, pid, unit, timeout, kinds)
        except FileNotFoundError:
            if via in ("bulk", "hid"):
                raise
    ports = next((p.ports for p in usb_probes(vid, pid) if (p.unit_id or "").lower() == unit.lower()), [])
    if len(ports) != 1:
        raise FileNotFoundError(f"{addr.place}: {'no' if not ports else len(ports)} CDC port(s) of this USB device "
                                f"to open{'' if not ports else ': name one with via=tty:<path>'}")
    lk = SerialLink(ports[0], timeout, baud)
    lk.transport = "serial"
    hst = host.Host(lk.send)
    lk.attach_host(hst)
    return hst


def _through_broker(addr: Address, timeout: float | None):
    """A Host on the broker that serves addr's probe (host guide §7.2: OEP_BROKER, else the user's file; describe's
    unit_id checked), its opens carrying the broker's sharing extension; None without one."""
    from . import brokers
    b = brokers.find(addr.probe)
    hst = brokers.connect(b, timeout=TCP_TIMEOUT if timeout is None else timeout) if b else None
    if hst is None:
        return None
    hst.address = addr
    hst.open_extensions = (brokers.SHARE,) if brokers.SHARE in b.share else ()
    return hst


def _open_host(target: str, timeout: float | None, resend: bool | None, *, baud: int, keep_session: bool,
               broker: bool = True):
    """open_host without its port_speed step."""
    from . import host
    if target.lower().startswith("oep://"):
        addr = parse_address(target)
        hst = _through_broker(addr, timeout) if broker else None
        if hst is not None:
            if resend is not None:
                hst.link.resend = resend
            return hst                                   # the broker keeps the session's life (host guide §7.1)
        hst = _open_address(addr, timeout, baud)
        if resend is not None:
            hst.link.resend = resend
        hst.address = addr
        check_unit_id(hst, addr.probe)                   # on every route: describe's unit_id is the one named
        return _kept(hst, keep_session)
    if target.startswith("tcp://"):                     # the tool's short forms (host guide §5.3): unit_id not known
        addr, port = tcp_address(target)
        lk = SerialLink.on_stream(TcpStream(addr, port), "length", TCP_TIMEOUT if timeout is None else timeout)
        lk.resend = False if resend is None else resend
        lk.transport = "tcp"
        lk.reopener = lambda: TcpStream(addr, port)
    elif target == "usb":
        timeout = 3.0 if timeout is None else timeout
        vid, pid = USB_VID, USB_PID
        probes = usb_probes(vid, pid)                        # every device on the project's VID:PID, each once
        if len(probes) > 1:
            raise SeveralProbes(f"{len(probes)} probes on {vid:04x}:{pid:04x} ({'; '.join(map(str, probes))}); not "
                                "choosing one: name one as oep://<unit_id>", probes)
        one = probes[0] if probes else None
        if one is None or "vendor" in one.ways or "hid" in one.ways:
            try:
                return _kept(open_usb_host(vid, pid, one.unit_id if one else None, timeout), keep_session)
            except FileNotFoundError as e:
                if one is None or not one.ports:
                    raise FileNotFoundError(f"{e}; cdc: no serial port on {vid:04x}:{pid:04x}") from None
                # a raw CDC may sit beside vendor bulk / HID: only the CDC their describe declares is OEP (transports §3)
                raise FileNotFoundError(f"{e}; its serial port ({', '.join(one.ports)}) is not opened unless named: "
                                        "a CDC beside vendor bulk / HID is OEP only when their describe declares it") from None
        if len(one.ports) > 1:
            raise ValueError(f"the probe on {vid:04x}:{pid:04x} ({one}) has {len(one.ports)} serial ports: name one")
        if not one.ports:
            raise FileNotFoundError(f"the probe on {vid:04x}:{pid:04x} ({one}) has no serial port this host can open")
        lk = SerialLink(one.ports[0], timeout, baud)
        lk.transport = "serial"
    elif target.startswith(("tcp:", "usb:")):
        raise ValueError(f"{target}: name the probe as oep://<unit_id>[?via=net|usb|tcp:<host>:<port>] (host guide §5.3)")
    else:
        lk = SerialLink(target, 3.0 if timeout is None else timeout, baud)
        lk.transport = "serial"
    if resend is not None:
        lk.resend = resend
    hst = host.Host(lk.send)
    lk.attach_host(hst)
    return _kept(hst, keep_session)


# ---- port_speed (oep-if-link §3) ----------------------------------------------------------------------------------------
OP_PORT_SPEED = reg.PROBE_LINK.op["port_speed"]
OP_PORT_STATE = reg.PROBE_LINK.op["port_state"]


def port_state(hst, fn: int) -> tuple[int, int] | None:
    """oep.probe.link port_state (oep-if-link §1, §3): (baud, phase) of the port this host's link came on - phase 0 the
    boot speed, 1 trying, 2 committed, 3 a return waiting for a frame boundary. None when the probe does not offer it.
    Always a new request: a resent port_speed answer is history, never the port's state now."""
    from . import core
    if not core.offers(hst, fn, OP_PORT_STATE):
        return None
    rd = m.Reader(hst.call(fn, OP_PORT_STATE, b"", locked=False).payload)
    baud, phase = rd.take("IB")
    rd.tail()
    return baud, phase
OP_SOURCE, OP_SINK = reg.PROBE_LINK.op["source"], reg.PROBE_LINK.op["sink"]
SOURCE_LEAST = reg.MIN_MAX_FRAME - m.RESULT_HEADER - 2   # a source answer carries this much, or all asked (oep-if-link §2)
SPEED_STEP = reg.PROBE_LINK.enum["port_speed_step"]
UNIT_ID_TAG = reg.CORE.tlv["describe"]["unit_id"]
UART_BRIDGE = reg.CORE.enum["transport_kind"]["uart_bridge"]
RELAYING_BROKER = 0xFF       # confirm's transport from a broker that answers the session ops itself (transports §1)


DEFAULT_CANDIDATES = (500000,)   # the port_speed procedure (README): the default is 500000 alone
DEFAULT_CEILING = 500000   # the port_speed procedure (README): never tried above this by default; a faster rate only on the user's choice ...
FAST_VERIFY_S = 1.0        # ... committed only after full frames ran this long each way in the try state (the port_speed procedure (README))
FLOWS = ("in", "out", "duplex")  # probe -> host (oep.probe.link source), host -> probe (sink), both interleaved
VERIFY_MS = 2000           # the probe waits this long for the commit (the port_speed procedure (README))
CONFIRM_TRIES, CONFIRM_WAIT_S = 3, 0.1   # after the switch: confirm, 100 ms each, up to 3 (the port_speed procedure (README))
FLOW_FRAMES = 16           # full form: at least this many frames per flow (the port_speed procedure (README))
FLOW_FAIL_MIN = 3          # ... a flow fails only on broken + lost of at least this ...
VERIFY_FLOOR = 0.05        # ... and a ratio over max(2 x baseline, this) (item 3-4)
BASELINE_FRAMES = 60       # the boot speed's ratio: this session's frames, or this many measured per flow (item 2)
BASELINE_MAX = 0.10        # a flow whose baseline is over this is measured again at n = 1; still over: not raised
SWITCH_SETTLE_S = reg.TIMING["port_speed_switch_wait_ms"] / 1000   # after try's answer, before the next request at
                                                                   # the new rate (oep-if-link §3 host 1: 20 ms or more)
PROBATION_BYTES = 32 * 1024   # in use, a new rate's first period (the port_speed procedure (README)): this many bytes both ways ...
PROBATION_S = 1.0             # ... and this long since the commit, judged as the verify judges a flow
SETTLE_S = 2.0             # results measured this soon after a breakdown at another rate are not failures (unknown)


@dataclass
class FlowResult:
    """One flow run at one rate (the port_speed procedure (README), the records): the flow, its in-flight n, frames, broken, lost, KB/s, pass."""
    flow: str
    n: int
    frames: int = 0
    broken: int = 0
    lost: int = 0
    kb_s: float = 0.0
    passed: bool = False
    gone: bool = False         # the probe stopped answering at this rate (it went back): the flow stopped there

    @property
    def ratio(self) -> float:
        return (self.broken + self.lost) / self.frames if self.frames else 0.0

    @property
    def name(self) -> str:
        return f"{self.flow}@{self.n}"


@dataclass
class SpeedTrial:
    """One candidate: what the probe said it runs at (`actual`), the rate the host switched to (`switched`), the flows
    verified (full form; a flow run again at n = 1 appears twice), whether it was committed and why not."""
    rate: int
    actual: int | None = None
    switched: int | None = None
    flows: list[FlowResult] = field(default_factory=list)
    committed: bool = False
    why: str = ""
    n_cap: int = 0             # the in-flight cap the rate passed with (1 when a flow needed n = 1; 0: none)
    probation: str = ""        # committed: "running", "passed" or "failed" (in use, its first period); "off": none
    probation_bytes: int = 0   # the bytes moved at the rate in its probation so far
    settling: bool = False     # measured within settle_s of a breakdown at another rate: a failure is noted unknown

    def flow(self, name: str) -> FlowResult | None:
        """The last result of flow `name` ("in" / "out" / "duplex")."""
        return next((f for f in reversed(self.flows) if f.flow == name), None)

    def _kb_s(self, name: str) -> float | None:
        f = self.flow(name)
        return f.kb_s if f is not None and f.frames else None

    @property
    def in_kb_s(self) -> float | None:
        return self._kb_s("in")

    @property
    def out_kb_s(self) -> float | None:
        return self._kb_s("out")

    @property
    def duplex_kb_s(self) -> float | None:
        return self._kb_s("duplex")


@dataclass
class StepDown:
    """A step down in use (the port_speed procedure (README)): when, from which rate, why, the ratio that decided it (the window's or
    the probation's; None: no answer), the rate the link went to (`to`: the next lower candidate that passed, or the
    boot speed), and whether the rate was still in its probation (then it counts as a verify failure)."""
    at: float
    rate: int
    why: str
    ratio: float | None = None
    to: int | None = None
    probation: bool = False


@dataclass
class Probation:
    """A committed rate's first period in use (the port_speed procedure (README)): ends (passed) at a good frame once `bytes` have
    moved both ways and `seconds` have passed since `started`; FLOW_FAIL_MIN or more of its frames broken or lost and a
    ratio over `threshold` (max(2 x baseline, VERIFY_FLOOR)) fail it."""
    rate: int
    trial: SpeedTrial
    bytes: int
    seconds: float
    threshold: float
    started: float
    settling: bool = False
    moved: int = 0
    frames: int = 0
    bad: int = 0


@dataclass
class SpeedPlan:
    """What a step down in use may go to: the candidates the last raise_speed would try (after the record and
    max_tries), for the session it ran in, and how to try some of them (`go`, raise_speed's own procedure)."""
    rates: list[int]
    session: int | None
    go: Callable[[list[int]], object]


@dataclass
class SpeedReport:
    """raise_speed's answer, kept as `link.speed`: the boot speed, the rate in force now (`rate`), the committed one
    (`chosen`, None: the boot speed), every candidate in order, and why nothing was tried (`supported` False).
    `verified`: the full form ran (flows measured); `baseline`: flow -> the boot speed's ratio (from this session's
    `baseline_frames` frames, or measured: `baseline_flows`). `lost`: a raised rate was later found gone (the link went
    back to the boot speed). `stepped_down`: in use, the link left a raised rate (`down_why`; every one in
    `step_downs`, each with the rate it went to - the next lower candidate, or the boot speed). `skipped`: candidates
    the record left out as failed; `retried`: the slowest candidate, tried although the record marks every one failed;
    `capped`: candidates max_tries left out. in_kb_s / out_kb_s / duplex_kb_s: the chosen rate's measured throughput
    (None without a measurement) - for budgeting a transfer."""
    base: int
    supported: bool
    rate: int
    chosen: int | None = None
    trials: list[SpeedTrial] = field(default_factory=list)
    why: str = ""
    lost: bool = False
    stepped_down: bool = False     # in use, the raised rate was left for the rest of the session (`down_why`)
    down_why: str = ""
    verified: bool = False
    baseline: dict[str, float] = field(default_factory=dict)
    baseline_frames: int = 0       # this session's frames at the boot speed the baseline came from (0: measured)
    baseline_flows: list[FlowResult] = field(default_factory=list)
    step_downs: list[StepDown] = field(default_factory=list)
    skipped: list[int] = field(default_factory=list)
    retried: int | None = None     # the record marks every candidate failed: this one (the slowest) tried once anyway
    capped: list[int] = field(default_factory=list)   # candidates max_tries left out

    def _chosen(self) -> SpeedTrial | None:
        return next((t for t in reversed(self.trials) if t.committed and t.rate == self.chosen), None)

    @property
    def in_kb_s(self) -> float | None:
        t = self._chosen()
        return t.in_kb_s if t else None

    @property
    def out_kb_s(self) -> float | None:
        t = self._chosen()
        return t.out_kb_s if t else None

    @property
    def duplex_kb_s(self) -> float | None:
        t = self._chosen()
        return t.duplex_kb_s if t else None

    def to_text(self) -> str:
        if not self.supported:
            return f"port_speed not supported: {self.why} (stays at {self.rate})\n"
        lines = []
        if self.verified:
            where = (f"from {self.baseline_frames} frames of this session" if self.baseline_frames
                     else f"measured, {BASELINE_FRAMES} frames per flow")
            lines.append(f"baseline at {self.base} ({where}): " + ", ".join(
                f"{k} {v:.1%}" for k, v in self.baseline.items()) if self.baseline else f"baseline at {self.base}: none")
        if self.skipped:
            lines.append("skipped (the record says failed): " + ", ".join(str(r) for r in self.skipped))
        if self.retried:
            lines.append(f"the record says every candidate failed: {self.retried} (the slowest) tried once")
        if self.capped:
            lines.append("left out (max_tries): " + ", ".join(str(r) for r in self.capped))
        lines.append(f"{'rate':>9} {'actual':>9}  {'flow':<9} {'frames':>6} {'broken':>6} {'lost':>5} {'ratio':>6} "
                     f"{'KB/s':>7}  result")
        for t in self.trials:
            head = f"{t.rate:>9} {t.actual if t.actual else '-':>9}  "
            result = (f"committed{f' (in flight {t.n_cap})' if t.n_cap else ''}"
                      f"{f', probation {t.probation} after {t.probation_bytes} bytes' if t.probation in ('passed', 'failed') else ''}"
                      f"{f'; then {t.why}' if t.why else ''}" if t.committed else t.why)
            if t.settling and not t.committed:
                result += " (soon after a breakdown: unknown)"
            if not t.flows:
                lines.append(head + f"{'-':<9} {'-':>6} {'-':>6} {'-':>5} {'-':>6} {'-':>7}  {result}")
                continue
            for i, f in enumerate(t.flows):
                lines.append((head if i == 0 else " " * len(head)) + f"{f.name:<9} {f.frames:>6} {f.broken:>6} "
                             f"{f.lost:>5} {f.ratio:>6.1%} {f.kb_s:>7.1f}  {'passed' if f.passed else 'failed'}")
            lines.append(" " * len(head) + f"-> {result}")
        for s in self.step_downs:
            lines.append(f"stepped down from {s.rate}{' (in probation)' if s.probation else ''}: {s.why}"
                         f"{f' -> {s.to}' if s.to else ''}")
        if self.stepped_down and not self.chosen:
            lines.append("the boot speed for the rest of the session")
        lines.append(f"in force: {self.rate}" + (" (raised)" if self.chosen else " (the boot speed)"))
        return "\n".join(lines) + "\n"


def _speed_port(hst) -> tuple[int | None, int | None, str]:
    """(the probe's oep.probe.link fn, the port this host's requests come in on - the transport TLV of confirm's answer, core
    §7.1) when the probe offers oep.probe.link with port_speed set in its ops (oep-if-link §1) and that transport is a
    UART bridge; else Nones and why not."""
    from . import core
    try:
        fn = core.link_fn(hst)
    except LookupError:
        return None, None, "the probe does not offer oep.probe.link"
    if not core.offers(hst, fn, OP_PORT_SPEED):
        return None, None, "the probe's oep.probe.link does not offer port_speed (its ops)"
    index = (hst.limits or hst.confirm()).get("transport")
    if index is None:
        return None, None, "the probe's confirm names no transport (core §7.1 requires it)"
    if index == RELAYING_BROKER:
        return None, None, "a relaying broker answers the confirm (transport 0xFF): no port of this probe to raise"
    kind = next((k for i, k, _ in core.transports(hst) if i == index), None)
    if kind != UART_BRIDGE:
        return None, None, f"this host's transport (index {index}) is not a UART bridge"
    return fn, index, ""


def _unit_id(hst) -> str:
    """The probe's unit_id (core §7.5, mandatory) - the record's key with the port."""
    from . import core
    return core.unit_id(hst) or "?"           # the first copy, 1-32 bytes; a broken one is not used (core §2.3, §7.5)


def _answer_wait(size: int, rate: int, n: int) -> float:
    """How long one answer of a flow is waited for: four frames' worth on the line per request in flight, at least 0.3 s."""
    return max(0.3, 4 * (size + 24) * 10 / rate * n + 0.1)


def _keep(hst, lk: SerialLink) -> None:
    """A keepalive at the rate in force (no resend) so the lease outlasts a flow; a failure is the flow's to find."""
    if hst.session is None or lk.keepalive_frame is None:
        return
    saved = lk.resend
    lk.resend = False
    lk._own += 1
    try:
        lk._send(lk.keepalive_frame())
    except LINK_ERRORS:
        pass
    finally:
        lk.resend = saved
        lk._own -= 1


def _link_request(kind: str, size: int, data: bytes, max_frame: int | None = None) -> bytes:
    """oep.probe.link source's request (length u32) for "in", sink's (count u16, data) for "out" (oep-if-link §2) - a
    sink's data cut to what one request carries within `max_frame` (max_frame - 12)."""
    if kind == "in":
        return struct.pack("<I", size)
    if max_frame is not None:
        data = data[:max(1, max_frame - m.REQUEST_HEADER - 2)]
    return struct.pack("<H", len(data)) + data


def _link_answer_size(kind: str, raw: bytes, data: bytes, max_frame: int) -> int | None:
    """The data bytes a good answer moved, None for an answer that is not good. Good is a source answer (len(u16) data
    [TLV]) that is completed success with `data`, or with its first len bytes where the probe's answers carry less than
    was asked (oep-if-link §2: SOURCE_LEAST or more), and a sink answer that is completed success."""
    try:
        r = m.Result.unpack(raw)
        if not r.succeeded:
            return None
        if kind != "in":
            return min(len(data), max(1, max_frame - m.REQUEST_HEADER - 2))    # what _link_request sent
        rd = m.Reader(r.payload)
        got = rd.counted("H")
        rd.tail()
    except m.ProtocolError:
        return None
    return len(got) if len(got) >= min(len(data), SOURCE_LEAST) and got == data[:len(got)] else None


def _flow_run(hst, lk: SerialLink, flow: str, n: int, size: int, frames: int, rate: int,
              min_s: float = 0.0) -> FlowResult:
    """`frames` of one flow (and on until `min_s` seconds have passed) at the rate in force, `n` in flight, `size`
    bytes each, counted as the guide counts
    (the port_speed procedure (README)): broken = an answer came but its content is wrong, lost = no answer (a broken COBS frame on the held port
    is read as one: the link drops it). After lost frames the link is put in step again with a confirm; when none is
    answered the probe is not at this rate any more (it went back) and the flow stops there, the frames not sent
    counted lost (`gone`). The same pattern as linktest.run, whose numbers this matches."""
    res = FlowResult(flow, n)
    limits = hst.limits or hst.confirm()
    data = bytes(k & 0xFF for k in range(size))
    saved = lk.timeout, lk.resend
    lk.timeout, lk.resend = _answer_wait(size, rate, n), False
    _keep(hst, lk)
    moved, t0 = 0, time.perf_counter()
    try:
        while res.frames < frames or time.perf_counter() - t0 < min_s:
            batch = min(2 * n, frames - res.frames) if res.frames < frames else 2 * n
            kinds = [flow if flow != "duplex" else ("in" if (res.frames + k) % 2 == 0 else "out") for k in range(batch)]
            msgs = [m.Request(hst.next_corr(), lk.speed_fn, OP_SOURCE if k == "in" else OP_SINK,
                              _link_request(k, size, data, limits["max_frame"])).pack() for k in kinds]
            replies: list[bytes] = []
            try:
                lk._exchange_once(msgs, n, limits["window"], replies)
            except LINK_ERRORS:
                pass
            for kind, raw in zip(kinds, replies):
                carried = _link_answer_size(kind, raw, data, limits["max_frame"])
                if carried is None:
                    res.broken += 1
                else:
                    moved += carried
            res.lost += len(msgs) - len(replies)
            res.frames += len(msgs)
            if len(replies) < len(msgs) and not lk.confirm_tries(CONFIRM_TRIES, CONFIRM_WAIT_S):
                res.lost += max(0, frames - res.frames)
                res.frames, res.gone = max(frames, res.frames), True
                break
    finally:
        lk.timeout, lk.resend = saved
    seconds = time.perf_counter() - t0
    res.kb_s = moved / seconds / 1000 if seconds else 0.0
    return res


def resolve_flows(flows, n_max: int) -> list[tuple[str, int]]:
    """The caller's flows as (flow, n): n 0 / None = the most this link keeps in flight (`n_max`), more is capped
    there; None = every flow at n_max (in, out, duplex)."""
    if flows is None:
        return [(f, n_max) for f in FLOWS]
    out = []
    for item in flows:
        flow, n = (item, 0) if isinstance(item, str) else (item[0], item[1] if len(item) > 1 else 0)
        if flow not in FLOWS:
            raise ValueError(f"flow {flow!r}: one of {FLOWS}")
        out.append((flow, max(1, min(int(n or 0) or n_max, n_max))))
    return out


def _baseline(hst, lk: SerialLink, report: SpeedReport, flows: list[tuple[str, int]], given: float | None,
              size: int) -> str:
    """The boot speed's ratio per flow (the port_speed procedure (README)): `given`, or this session's frames at the boot speed when
    BASELINE_FRAMES or more were exchanged and under BASELINE_MAX, else BASELINE_FRAMES measured per flow at its n (over
    BASELINE_MAX: again at n = 1, which then caps that flow). -> "" or why the port is not raised at all."""
    if given is not None:
        report.baseline = {flow: float(given) for flow, _ in flows}
        return ""
    c = lk.base_counts
    total = sum(c.values())
    if total >= BASELINE_FRAMES and (c["broken"] + c["lost"]) / total <= BASELINE_MAX:
        report.baseline_frames = total
        report.baseline = {flow: (c["broken"] + c["lost"]) / total for flow, _ in flows}
        return ""
    for i, (flow, n) in enumerate(flows):
        res = _flow_run(hst, lk, flow, n, size, BASELINE_FRAMES, lk.base_baud)
        report.baseline_flows.append(res)
        if res.ratio > BASELINE_MAX and n > 1:
            res = _flow_run(hst, lk, flow, 1, size, BASELINE_FRAMES, lk.base_baud)
            report.baseline_flows.append(res)
            if res.ratio <= BASELINE_MAX:
                flows[i] = (flow, 1)
        if res.ratio > BASELINE_MAX:
            return (f"the boot speed {lk.base_baud} itself loses {res.ratio:.0%} of {res.name} frames (over "
                    f"{BASELINE_MAX:.0%}): not raised")
        report.baseline[flow] = res.ratio
    return ""


def _verify_flows(hst, lk: SerialLink, rate: int, trial: SpeedTrial, flows: list[tuple[str, int]],
                  baseline: dict[str, float], frames: int, size: int) -> bool:
    """Every flow at the new rate (the port_speed procedure (README)): `frames` or more, failing on broken + lost of
    FLOW_FAIL_MIN or more and a ratio over max(2 x baseline, VERIFY_FLOOR); a failed flow at n > 1 runs again at n = 1
    (then the trial's n_cap is 1). One failed flow fails the candidate (trial.why says which)."""
    for flow, n in flows:
        threshold = max(2 * baseline.get(flow, 0.0), VERIFY_FLOOR)
        for k in ([n, 1] if n > 1 else [n]):
            res = _flow_run(hst, lk, flow, k, size, frames, rate)
            res.passed = not res.gone and not (res.broken + res.lost >= FLOW_FAIL_MIN and res.ratio > threshold)
            trial.flows.append(res)
            if res.passed or res.gone:
                break
        if res.gone:
            trial.why = f"{res.name}: no answer at {rate} any more (the probe went back)"
            return False
        if not res.passed:
            trial.why = (f"{res.name}: {res.broken + res.lost} of {res.frames} frames broken or lost "
                         f"({res.ratio:.0%}, over {threshold:.0%})")
            return False
        if k < n:
            trial.n_cap = 1
    return True


def _fast_flows(flows, verify: bool, n_max: int) -> list[tuple[str, int]]:
    """The flows of the 1 s verify of a rate above DEFAULT_CEILING (the port_speed procedure (README)): in
    (source) and out (sink) whatever the caller uses, each at the n the caller gave it (else the most this link keeps
    in flight), and duplex too when the full form verifies it."""
    given = dict(resolve_flows(flows, n_max)) if verify else {}
    out = [("in", given.get("in", n_max)), ("out", given.get("out", n_max))]
    if "duplex" in given:
        out.append(("duplex", given["duplex"]))
    return out


def fast_verify_ms(n_flows: int) -> int:
    """verify_ms for the 1 s verify of `n_flows` flows: twice the time they run (the port_speed procedure (README): 4000 for in and out,
    6000 with duplex)."""
    return int(2 * FAST_VERIFY_S * 1000 * n_flows)


def lease_for(candidates, flows=None, verify: bool | None = None) -> int:
    """The shortest lease (ms) a session needs for raise_speed(hst, candidates, flows=, verify=): 0 when no candidate is
    above DEFAULT_CEILING; else the 1 s verify's verify_ms + 1000 (the probe goes back by verify_ms well before the
    lease ends: 5000, or 7000 when the full form verifies duplex). open_host and `oep speed` open with at least this."""
    if not any(int(r) > DEFAULT_CEILING for r in candidates):
        return 0
    verify = flows is not None if verify is None else verify
    duplex = verify and (flows is None or any((f if isinstance(f, str) else f[0]) == "duplex" for f in flows))
    return fast_verify_ms(3 if duplex else 2) + 1000


def _verify_fast(hst, lk: SerialLink, rate: int, trial: SpeedTrial, flows: list[tuple[str, int]],
                 baseline: dict[str, float], size: int) -> bool:
    """A rate above DEFAULT_CEILING (the port_speed procedure (README)): every flow of `flows` (in, out, and
    duplex when verified) with full frames (`size`: source max_frame - 7, sink max_frame - 12) for at least FAST_VERIFY_S each, back to back at
    its n, judged as a flow is judged (broken + lost >= FLOW_FAIL_MIN and a ratio over max(2 x baseline,
    VERIFY_FLOOR)); no second run at n = 1. One failed flow fails the candidate."""
    for flow, n in flows:
        threshold = max(2 * baseline.get(flow, 0.0), VERIFY_FLOOR)
        res = _flow_run(hst, lk, flow, n, size, FLOW_FRAMES, rate, min_s=FAST_VERIFY_S)
        res.passed = not res.gone and not (res.broken + res.lost >= FLOW_FAIL_MIN and res.ratio > threshold)
        trial.flows.append(res)
        if res.gone:
            trial.why = f"{res.name}: no answer at {rate} any more (the probe went back)"
            return False
        if not res.passed:
            trial.why = (f"{res.name}: {res.broken + res.lost} of {res.frames} full frames in "
                         f"{FAST_VERIFY_S:g} s broken or lost ({res.ratio:.0%}, over {threshold:.0%})")
            return False
    return True


def raise_speed(hst, candidates=DEFAULT_CANDIDATES, *, flows=None, verify: bool | None = None,
                baseline: float | None = None, frames: int = FLOW_FRAMES, verify_ms: int | None = None,
                record=False, max_tries: int | None = None,
                probation_bytes: int = PROBATION_BYTES, probation_s: float = PROBATION_S,
                settle_s: float = SETTLE_S) -> SpeedReport:
    """port_speed (oep-if-link §3) on the UART bridge this host opened, by the host guide's the port_speed procedure (README) procedure: try
    `candidates` in order and commit the first that passes. The session must be open (the rate lasts as long as it does).

    The minimal form (the port_speed procedure (README), the default; about 50 ms, no measurement): try -> switch to the requested baud (the
    probe's answer only when the OS refuses it) -> 20 ms -> confirm (100 ms, up to 3) -> commit. The full form
    (`verify=True`, or `flows` given; the port_speed procedure (README)): first the boot speed's baseline per flow (`baseline` given, this session's
    frames at the boot speed when 60 or more, else 60 frames measured per flow at its n - over 10 % again at n = 1,
    still over: not raised), then per candidate every flow for `frames` (16) full frames - the quick
    gate; a flow fails on broken + lost >= 3 and a ratio over max(2 x baseline, 5 %), runs again at n = 1 first (then
    n = 1 is the link's cap), and one failed flow fails the candidate. `flows`: ("in" | "out" | "duplex", n) pairs (n 0
    = the most this link keeps in flight; default: all three at that n) - verify only what the session will use (the port_speed procedure (README)).

    A failed candidate: revert (step 2, at the new rate; its answer need not come), the boot speed, confirms up to
    port_speed_idle_ms + host_wait_add_ms (ConnectionError when none is answered). verify_ms: how long the probe waits
    for the commit (default VERIFY_MS 2000, kept a second under the lease). Once committed, the probe goes back after
    port_speed_idle_ms (3 s) with no good frame; the link's keepalive (KEEPALIVE_S, 1 s) stays under half of it.

    In use (the port_speed procedure (README)): the first period at a committed rate is its probation - until `probation_bytes` (32 KiB,
    both ways) have moved and `probation_s` (1 s) have passed; 0 and 0: none - judged as the verify judges a flow
    (3 or more broken or lost over max(2 x baseline, 5 %)) or a missed answer: either steps down at once and counts as
    a verify failure. After it the last 3 s are judged (none under 50 frames): over max(2 x baseline, 10 %) broken or
    lost, or a missed answer, steps down. A step down: revert, the boot speed, then the next lower candidate of this
    call that has not failed in this session gets a fresh try -> confirm -> verify -> commit (the boot speed when none
    is left). A rate that failed in this session (verify, probation or in use) is not tried again in it, nor any rate
    above it (`report.step_downs` says where each step went).

    `record`: True = the default `speed_record` file, or a path, or a SpeedRecord - passed rates go first, failed ones
    are skipped (`report.skipped`; when every candidate is marked failed, the slowest is tried once anyway:
    `report.retried`), and this run's outcomes are written; a failure measured within `settle_s` (2 s) of a breakdown
    at another rate is written unknown (off by default in the library; on in `oep speed`). max_tries: the most
    candidates tried in this call after the record ordered and filtered them (None = all; the rest:
    `report.capped`; a step down in use goes only to these). The port is the one this host's requests come in on (the
    transport TLV of confirm's answer, a UART bridge; oep-if-link §3). -> the report, also kept as `hst.link.speed`.

    A candidate above DEFAULT_CEILING (500000) is the user's explicit choice (the port_speed procedure (README): never one of the host's own
    defaults): in either form it gets the 1 s verify (the port_speed procedure (README)) in place of the 16 frames - in
    (source) and out (sink) with full frames for FAST_VERIFY_S each at the caller's n (the most the link keeps when
    not given), and duplex when the full form verifies it, no second run at n = 1 - with verify_ms raised to
    `fast_verify_ms` (4000 / 6000). A session whose lease is shorter than that verify_ms + 1 s skips the candidate
    (`lease_for` gives the lease to open with). Committed, it has the same probation and in-use judging as any rate."""
    lk = getattr(hst, "link", None)
    base = getattr(lk, "base_baud", None)
    report = SpeedReport(base or 0, False, getattr(lk, "baud", None) or 0)
    if lk is None or lk.framing != "cobs" or getattr(lk, "transport", None) != "serial" or base is None:
        report.why = "the link is not a serial port this host opened"
        if lk is not None:
            lk.speed = report
        return report
    lk.speed = report
    fn, where, why = _speed_port(hst)
    if where is None:
        report.why = why
        return report
    lk.speed_fn = fn
    if hst.session is None:
        raise _host.OepError("raise_speed needs an open session (the rate lasts as long as the session)")
    port = where
    report.supported = True
    verify = flows is not None if verify is None else verify
    report.verified = verify
    lease_ms = hst.lease_ms or 0
    wait = verify_ms if verify_ms is not None else min(VERIFY_MS, max(500, lease_ms - 1000) if lease_ms else VERIFY_MS)
    wait = min(65535, wait)
    if lk.unusable_session != hst.session:
        lk.unusable, lk.failed, lk.unusable_session = {}, {}, hst.session
        lk.broke_at = lk.broke_rate = None
    rec = None
    if record:
        from .speed_record import SpeedRecord
        rec = record if isinstance(record, SpeedRecord) else SpeedRecord(None if record is True else record)
        unit = _unit_id(hst)
        if rec.names_a_unit(unit):
            lk.record, lk.record_key = rec, (lk.port_path or "<stream>", unit)
        else:                                               # an x- unit_id names no unit: nothing kept
            rec = None
            report.why = f"unit_id {unit} names no unit (core §7.5): no speed record"
    run = _Run(flows, verify, frames, wait, port, rec, max(0, int(probation_bytes)), max(0.0, probation_s),
               settle_s)
    lk.fallback = False                                     # every failure here is handled here
    try:
        return _raise(hst, lk, report, list(candidates), run, baseline, max_tries)
    finally:
        lk.fallback = True


@dataclass
class _Run:
    """One raise_speed call's settings, kept for its step downs in use."""
    flows: object
    verify: bool
    frames: int
    wait: int
    port: int
    rec: object
    probation_bytes: int
    probation_s: float
    settle_s: float
    size: int = 0
    n_max: int = 1


def _barred(lk: SerialLink, rate: int) -> str:
    """Why `rate` is not tried in this session: it broke in use in it, or it is above a rate that did (no up and
    down)."""
    if rate in lk.unusable:
        return f"broke in use earlier in this session ({lk.unusable[rate]})"
    ceiling = min(lk.unusable, default=None)
    if ceiling is not None and rate > ceiling:
        return f"above {ceiling}, which broke in use in this session"
    return ""


def _raise(hst, lk: SerialLink, report: SpeedReport, candidates: list[int], run: _Run, baseline: float | None,
           max_tries: int | None) -> SpeedReport:
    limits = hst.limits or hst.confirm()
    from . import core
    run.size = core.link_size(limits["max_frame"])                 # the most one source answer carries (oep-if-link §2)
    n_max = run.n_max = lk.inflight_for(limits)
    if run.rec is not None:
        passed, failed = run.rec.lookup(*lk.record_key)
        if candidates and all(r in failed for r in candidates):
            report.retried = min(candidates)                # every one marked failed: the slowest once more
            report.skipped = [r for r in candidates if r != report.retried]
            candidates = [report.retried]
        else:
            report.skipped = [r for r in candidates if r in failed]
            candidates = ([r for r in candidates if r in passed] +
                          [r for r in candidates if r not in passed and r not in failed])
    rates = []
    for rate in candidates:
        why = _barred(lk, rate)
        if why:
            report.trials.append(SpeedTrial(rate, why=why))
        else:
            rates.append(rate)
    if max_tries is not None and len(rates) > max(0, max_tries):
        report.capped, rates = rates[max(0, max_tries):], rates[:max(0, max_tries)]
    if not rates:
        return report
    if run.verify:
        run.flows = resolve_flows(run.flows, n_max)
        report.why = _baseline(hst, lk, report, run.flows, baseline, run.size)
        if report.why:
            return report
    session = hst.session
    lk.speed_plan = SpeedPlan(list(rates), session,
                              lambda lower: _try(hst, lk, report, lower, run) if hst.session == session else None)
    return _try(hst, lk, report, rates, run)


def _try(hst, lk: SerialLink, report: SpeedReport, rates: list[int], run: _Run) -> SpeedReport:
    """Each of `rates` in order until one is committed (raise_speed's own loop, also a step down's in use)."""
    base = lk.base_baud
    rec, port = run.rec, run.port
    wait = run.wait                                         # this candidate's verify_ms (longer above the ceiling)

    def note(trial: SpeedTrial, passed: bool, phase: str) -> None:
        if rec is not None:
            rec.note(*lk.record_key, trial.rate, None if trial.settling and not passed else passed, phase)

    def failed(trial: SpeedTrial, phase: str) -> None:
        """A candidate the line failed: not again in this session (nor above it), the record says so (unknown when
        measured soon after a breakdown at another rate), and the next results settle from now."""
        lk.failed[trial.rate] = trial.why
        note(trial, False, phase)
        lk.broke_at, lk.broke_rate = time.monotonic(), trial.rate

    def back(rate: int, revert: bool) -> None:
        """A candidate that did not pass: revert at the rate now (its answer need not come), the boot speed, confirmed
        within port_speed_idle_ms + host_wait_add_ms (or verify_ms and a second when that is longer)."""
        if revert:
            saved = lk.timeout, lk.resend
            lk.timeout, lk.resend = 0.3, False
            lk._own += 1                                    # the link's own: a lost answer is recovered by the confirm
            try:                                            # and port_state below (oep-if-link §3), not waited out
                hst.call(lk.speed_fn, OP_PORT_SPEED, struct.pack("<IBH", rate, SPEED_STEP["revert"], 0))
            except (TimeoutError, _host.Rejected, cobs.CorruptFrame, FramingLost):
                pass                                        # lost at that rate, or the probe is back already
            finally:
                lk.timeout, lk.resend = saved
                lk._own -= 1
        if not lk.back_to_base(max(OPEN_RETRY_S, wait / 1000 + 1.0)):
            raise ConnectionError(f"after trying {rate}: no answer at the boot speed {base}")
        state = port_state(hst, lk.speed_fn)                # a new corr: the phase now, not an old answer (§3)
        if state is not None and state != (base, 0):
            raise ConnectionError(f"after trying {rate}: the port reports {state[0]} in phase {state[1]}, not the boot speed")
        report.rate = base

    for rate in rates:
        trial = SpeedTrial(rate)
        report.trials.append(trial)
        trial.why = _barred(lk, rate)
        if trial.why:
            continue
        trial.settling = (lk.broke_at is not None and lk.broke_rate != rate
                          and time.monotonic() - lk.broke_at < run.settle_s)
        fast = rate > DEFAULT_CEILING                       # the user's choice: the 1 s verify each way (the port_speed procedure (README))
        fast_flows = _fast_flows(run.flows, run.verify, run.n_max) if fast else []
        wait = min(65535, max(run.wait, fast_verify_ms(len(fast_flows)))) if fast else run.wait
        if fast and hst.lease_ms and hst.lease_ms - 1000 < wait:
            trial.why = (f"above {DEFAULT_CEILING}: its 1 s verify each way needs verify_ms {wait} and a lease of "
                         f"{wait + 1000} ms or more (this session's: {hst.lease_ms} ms)")
            continue
        try:
            r = hst.call(lk.speed_fn, OP_PORT_SPEED, struct.pack("<IBH", rate, SPEED_STEP["try"], wait))
        except TimeoutError:
            trial.why = "no answer to the try"              # it may have switched: wait it out at the boot speed
            back(rate, False)
            continue
        except _host.Rejected as e:
            if e.result.detail == m.UNKNOWN_OPERATION:
                report.supported, report.why = False, "the probe does not take port_speed (unknown_operation)"
                report.trials.pop()
                return report
            if e.result.detail != m.UNSUPPORTED:
                trial.why = str(e)
                break                                       # wrong port, locked, ...: nothing else will do better
            trial.why = "unsupported: the probe's UART cannot make it"
            note(trial, False, "try")
            continue
        trial.actual = m.Reader(r.payload).u32()
        try:
            trial.switched = lk.set_baud(rate, trial.actual)   # the requested baud; the probe's only if the OS refuses
        except BAUD_ERRORS as e:
            trial.why = f"the OS refuses {rate} and {trial.actual}: {e}"
            lk.baud = rate                                  # wait the probe out (verify_ms), then the boot speed
            time.sleep(wait / 1000)
            back(rate, False)
            note(trial, False, "try")
            continue
        if not lk.confirm_tries(CONFIRM_TRIES, CONFIRM_WAIT_S):
            trial.why = "no confirm at the new rate"
            back(rate, True)
            failed(trial, "confirm")
            continue
        if fast:
            verified = _verify_fast(hst, lk, rate, trial, fast_flows, report.baseline, run.size)
        else:
            verified = not run.verify or _verify_flows(hst, lk, rate, trial, run.flows, report.baseline, run.frames,
                                                       run.size)
        if not verified:
            back(rate, True)
            failed(trial, "verify")
            continue
        try:
            hst.call(lk.speed_fn, OP_PORT_SPEED, struct.pack("<IBH", rate, SPEED_STEP["commit"], 0))
        except (TimeoutError, _host.Rejected) as e:
            trial.why = f"the commit failed: {e}"
            back(rate, False)
            continue
        trial.committed = True
        report.rate, report.chosen = rate, rate
        lk.inflight_cap = trial.n_cap
        lk.speed_port = port
        lk.baseline_ratio = max(report.baseline.values(), default=0.0)
        lk.keepalive_s = KEEPALIVE_S                        # under half of port_speed_idle_ms (the port_speed procedure (README))
        lk.window.clear()
        lk.step_due = ""
        note(trial, True, "verify" if run.verify or fast else "confirm")
        if run.probation_bytes or run.probation_s:
            trial.probation = "running"
            lk.probation = Probation(rate, trial, run.probation_bytes, run.probation_s,
                                     max(2 * lk.baseline_ratio, VERIFY_FLOOR), time.monotonic(), trial.settling)
        else:
            trial.probation, lk.probation = "off", None
        return report
    return report
