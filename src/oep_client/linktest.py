"""Link measurement: run traffic patterns over a probe's link and count what breaks, at the speed in force or at rates
the host asks for with port_speed - both through the probe's optional oep.probe.link (oep-if-link). Every parameter is the caller's - rates (or none: the speed in
force), patterns, in-flight counts, frame sizes, how long - so the limits of a bridge, a cable or a probe can be found
case by case instead of with fixed numbers.

  from oep_client import link, linktest
  hst = link.open_host("/dev/ttyUSB0")
  core.take(hst, 30000, owner="linktest")
  for row in linktest.matrix(hst, rates=[None, 921600, 500000], patterns=["in", "out", "duplex"],
                             inflight=[1, 2], sizes=[128, 496], frames=300):
      print(row.text())

Patterns: "in" oep.probe.link source (probe -> host), "out" oep.probe.link sink (host -> probe), "duplex" the two alternating (both ways at
once when more than one is in flight). A frame is "ok" when its answer came whole and right, "broken" when an answer
came but its content was wrong, "lost" when no good answer came (a broken frame on a held serial port counts here:
the link drops it as noise). After a lost frame the link is resynchronised with a confirm before going on.
"""

from __future__ import annotations

import struct
import time
from dataclasses import dataclass, field

from . import cobs, core, message as m
from .link import FramingLost, _link_answer_size, _link_request

LINK_SOURCE, LINK_SINK, PORT_SPEED = core.LINK_SOURCE, core.LINK_SINK, core.LINK_PORT_SPEED
PATTERNS = ("in", "out", "duplex")


@dataclass
class Cell:
    """One (rate, pattern, in-flight, size) run."""
    rate: int
    pattern: str
    inflight: int
    size: int                    # the data bytes asked for in a frame
    source_size: int = 0         # the data bytes a source answer carried ("in", "duplex"): less than `size` where the
    #                              probe's answers are shorter (oep-if-link §2)
    frames: int = 0
    ok: int = 0
    broken: int = 0
    lost: int = 0
    seconds: float = 0.0
    kb_s: float = 0.0            # of the data the good frames carried
    error: str = ""

    @property
    def error_rate(self) -> float:
        return (self.broken + self.lost) / self.frames if self.frames else 0.0

    def text(self) -> str:
        if self.error:
            return f"{self.rate:>8} {self.pattern:<6} x{self.inflight} {self.size:>4} B  {self.error}"
        short = f"  (the probe's answers carry {self.source_size} B)" if 0 < self.source_size < self.size else ""
        return (f"{self.rate:>8} {self.pattern:<6} x{self.inflight} {self.size:>4} B  {self.kb_s:7.1f} KB/s  "
                f"ok {self.ok:>5}  broken {self.broken:>4}  lost {self.lost:>4}  ({self.error_rate * 100:5.2f} %){short}")


@dataclass
class RateResult:
    rate: int                    # the rate asked (the speed in force when None was asked)
    actual: int | None = None    # what the probe said it runs at (port_speed's answer)
    switched: bool = False
    why: str = ""
    cells: list[Cell] = field(default_factory=list)

    def text(self) -> str:
        head = f"rate {self.rate}" + (f" (actual {self.actual})" if self.actual else "") + (f": {self.why}" if self.why else "")
        return "\n".join([head] + ["  " + c.text() for c in self.cells])


SERIAL_TIMEOUT = 0.3    # the wait for one answer on a serial port / USB
TCP_TIMEOUT = 3.0       # over TCP: Wi-Fi retransmissions stall answers for 1-4 s now and then, and they still come


def default_timeout(hst) -> float:
    """The wait for one answer a measurement uses unless told: TCP_TIMEOUT on a TCP link, else SERIAL_TIMEOUT."""
    return TCP_TIMEOUT if getattr(hst.link, "transport", "") == "tcp" else SERIAL_TIMEOUT


def run(hst, pattern: str, inflight: int, size: int, *, frames: int = 300, seconds: float | None = None,
        timeout: float | None = None, rate: int = 0) -> Cell:
    """One pattern at the speed in force: `frames` requests (or for `seconds`), `inflight` at a time, `size` bytes each
    (LookupError: the probe offers no oep.probe.link). timeout None: `default_timeout`."""
    timeout = default_timeout(hst) if timeout is None else timeout
    if pattern not in PATTERNS:
        raise ValueError(f"pattern {pattern!r}: one of {PATTERNS}")
    fn = core.link_fn(hst)
    lk = hst.link
    cell = Cell(rate or getattr(lk, "baud", 0) or 0, pattern, inflight, size)
    data = bytes(k & 0xFF for k in range(size))
    saved = lk.timeout, lk.resend, getattr(lk, "fallback", None)
    lk.timeout, lk.resend = timeout, False
    if saved[2] is not None:
        lk.fallback = False
    limits = hst.limits or hst.confirm()
    window = limits["window"]
    moved, t0 = 0, time.perf_counter()
    try:
        while (cell.frames < frames) if seconds is None else (time.perf_counter() - t0 < seconds):
            batch = inflight * 2 if seconds is not None else min(inflight * 2, frames - cell.frames)
            kinds = [pattern if pattern != "duplex" else ("in" if (cell.frames + k) % 2 == 0 else "out")
                     for k in range(batch)]
            msgs = [m.Request(hst.next_corr(), fn, LINK_SOURCE if k == "in" else LINK_SINK,
                              _link_request(k, size, data, limits["max_frame"])).pack() for k in kinds]
            replies: list[bytes] = []
            try:
                lk._exchange_once(msgs, inflight, window, replies)
            except (cobs.CorruptFrame, TimeoutError, FramingLost):
                pass
            for kind, raw in zip(kinds, replies):
                carried = _link_answer_size(kind, raw, data, limits["max_frame"])
                if carried is None:
                    cell.broken += 1
                    continue
                cell.ok += 1
                moved += carried
                if kind == "in":
                    cell.source_size = carried
            cell.lost += len(msgs) - len(replies)
            cell.frames += len(msgs)
            if len(replies) < len(msgs):
                any(lk.confirm_raw(timeout) for _ in range(5))   # in step again before the next batch
            if hst.session is not None and cell.frames % 64 < batch:
                hst.keepalive()
    finally:
        lk.timeout, lk.resend = saved[0], saved[1]
        if saved[2] is not None:
            lk.fallback = saved[2]
    cell.seconds = time.perf_counter() - t0
    cell.kb_s = moved / cell.seconds / 1000 if cell.seconds else 0.0
    return cell


VERIFY_MS = 2000   # the probe's try state lasts this long without a commit: a broken rate costs this much, then it is back


def _speed(hst, rate: int, step: int, verify_ms: int = VERIFY_MS) -> int:
    """port_speed baud(u32) step(u8) verify_ms(u16) on the UART bridge this request comes in on (oep-if-link §3)."""
    r = hst.call(core.link_fn(hst), PORT_SPEED, struct.pack("<IBH", rate, step, verify_ms))
    return m.Reader(r.payload).u32()


def matrix(hst, *, rates: list[int | None] = (None,), patterns: list[str] = PATTERNS, inflight: list[int] = (1,),
           sizes: list[int] | None = None, frames: int = 300, seconds: float | None = None,
           timeout: float | None = None):
    """For each rate (None: the speed in force, no port_speed), switch with port_speed try + commit (by hand, no verify
    of its own: this is the verify), run every (pattern, in-flight, size), then go back to the boot speed. Yields a
    RateResult per rate. Needs the lock; the rate changes on the UART bridge this host's requests come in on.
    In-flight counts above the probe's max_inflight are skipped."""
    timeout = default_timeout(hst) if timeout is None else timeout
    lk = hst.link
    limits = hst.limits or hst.confirm()
    most = core.link_size(limits["max_frame"])                      # max_frame - 7, the most (oep-if-link §2)
    sizes = list(sizes or [most])
    base = getattr(lk, "base_baud", None) or getattr(lk, "baud", None)
    if any(r for r in rates) and not any(kind == 1 for _, kind, _ in core.transports(hst)):
        raise ValueError("the probe has no UART bridge to change the speed of")
    for rate in rates:
        result = RateResult(rate or getattr(lk, "baud", 0) or 0)
        switched = False
        try:
            if rate and rate != getattr(lk, "baud", None):
                result.actual = _speed(hst, rate, 0)
                lk.set_baud(rate)
                switched = True
                if not lk.confirm_tries(3, timeout):       # the last one waits its core §4.4 floor
                    result.why = "no confirm at the new rate"
                    yield result
                    continue
                _speed(hst, rate, 1)
                result.switched = True
            for pattern in patterns:
                for n in inflight:
                    if n > limits["max_inflight"]:
                        continue
                    for size in sizes:
                        if size > most:                         # more than a source answer can carry
                            result.cells.append(Cell(result.rate, pattern, n, size,
                                                     error=f"over what one source answer carries ({limits['max_frame']} - 7)"))
                            continue
                        result.cells.append(run(hst, pattern, n, size, frames=frames, seconds=seconds,
                                                timeout=timeout, rate=result.rate))
        except Exception as e:                      # a refusal (unsupported rate, no port_speed): say so, go on
            result.why = result.why or f"{type(e).__name__}: {e}"
        finally:
            if switched:
                lost = False
                try:
                    lk.timeout, saved = timeout, lk.timeout
                    _speed(hst, rate, 2)
                except Exception:
                    lost = True
                finally:
                    lk.timeout = saved
                lk.set_baud(base)
                # the probe's try state may have to run out; the last confirm waits its core §4.4 floor
                if not lk._confirm_within(VERIFY_MS / 1000 + 1.5, timeout):
                    raise ConnectionError(f"after {rate}: no answer at the boot speed {base}")
                if lost:
                    # oep-if-link §3: a revert whose answer was lost is recovered with a confirm and a new corr's
                    # port_state (the port's phase now, never an old answer's)
                    from .link import port_state
                    state = port_state(hst, core.link_fn(hst))
                    if state is not None and state != (base, 0):
                        raise ConnectionError(f"after {rate}: the port reports {state[0]} in phase {state[1]}, "
                                              "not the boot speed")
        yield result
