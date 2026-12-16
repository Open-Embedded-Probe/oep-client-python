"""Acquire: one capture from a probe, put together - the request in, the parts with their losses, times and the
probe's facts out.

    from oep_client import acquire
    res = acquire.capture_at("oep://30eda0ea068b", acquire.Request([("SDA", "GPIO47"), ("SCL", "x035.scl")], 20_000_000,
                                                                   200_000))
    res = acquire.capture(hst, req)          # on a session the caller holds (with ProbeLog, the target's control)
    for part in res.parts:                   # a timeline cut by its gaps, or one part per triggered segment
        part.tick0, part.meta["start_ns"], [c.name for c in part.channels]
    res.lost                                 # what was lost while capturing: any makes the capture a failure

Logic channels go to oep.fixture.logic, analog ones to oep.fixture.analog; with both, oep.fixture.capture-group
starts them together, a trigger on either track as the group's trigger source (capture §4.4). A line is named as a
script keeps it - the probe's channel name (fn 0's channel_name, core §7.5) or a port's line label (host guide §5.3:
S.N by its role, S@P by the target pin) - and looked up on the session (a channel number holds for one boot only); a track's channels are its plan roles
0..C-1 in the order given. The plans are released afterwards.

Modes: "oneshot" (the probe's memory), "repeat" (`segments` acquisitions read and released as they come: with a
trigger one part each, layout "segments"; without, a timeline), "stream" (for `duration_s`, sent as taken,
put together on disk while it runs: a timeline, cut where data was lost).

A stream can run while the script does its steps on the same session (marking sections, sending console commands):
`during=steps` in place of `duration_s` streams until steps(wait) returns, `wait(seconds)` collecting while it waits.
Steps should call wait often (the probe holds only its stream buffer meanwhile); a loss with on_loss "stop" raises
StreamStopped out of wait, and the stream ends there. Something long that does not use the session - another process
such as a ch32rv flash - goes through `wait.beside(fn)`: fn runs in another thread while the stream is collected, and
its value comes back (a blocking call made from steps itself collects nothing until it returns).

    def steps(wait):
        for duty in (64, 128):
            with rec.section(2, f"duty={duty}"):
                console.write(f"PWM {duty}\n".encode()); wait(0.5)
    res = acquire.capture(hst, acquire.Request(chans, 1_000_000, 0, mode="stream", during=steps))

Times: tick 0 of a part is its first logic sample, `start_ns` on the probe's clock; an analog channel starts at
t0_ticks = (its segment's start_ns - that) plus its skew_ns, in ticks. These are the probe's estimates; each track's
uncertainty is kept. ADC values are kept raw with the probe's linear conversion; the input range, reference, Vrefint
reading and factory calibration go along in `probe`, never applied.

Channels come as the probe gave them: a logic line as its samples (`Bits`, one bit each, sample i at bit i % 8 of
byte i // 8; a line taken by capture format 1's sample at D, its intervals' first samples at step D), or reduced over
intervals (`Reduced`, format 1's any_high / any_low / change_latch: a fixed number of bits an interval), an analog one
as its raw values (`Analog`). numpy is used to put streams and format 1 blocks together.
"""

from __future__ import annotations

import array
import functools
import math
import struct
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

from . import registry as _reg

__all__ = ["Analog", "Bits", "OnDisk", "Part", "Reduced", "Request", "Result", "StreamStopped", "capture", "capture_at"]

REDUCTIONS = ("sample", "any_high", "any_low", "change_latch")   # format 1's carriages but raw (capture §1.3)

TRIGGERS = ("high", "low", "rise", "fall", "both")
ANALOG_TRIGGERS = ("high", "low", "rise", "fall")


@dataclass
class Request:
    channels: list[tuple[str, str]]          # logic: (name to record, the line): the probe's channel name (fn 0's
                                             # channel_name, GPIO47) or a port's line label (S.N, x035.swdio; S@P,
                                             # x035@pb9), in order
    rate_hz: int                             # logic samples per second asked for (the probe may answer another)
    samples: int
    trigger: tuple | None = None             # (logic channel, one of TRIGGERS) or (analog channel, rise / fall / high /
                                             # low, volts); None: start at once
    pretrigger: int | None = None            # samples kept before the trigger
    arm: str = "pretrigger"                  # when the trigger is looked for: "pretrigger" (once it is there) or "now"
    timeout_s: float = 10.0                  # seconds to wait for the capture to finish
    analog: list[tuple[str, str, int | None]] = field(default_factory=list)   # (name, the line as above, frontend)
    analog_rate_hz: int | None = None        # analog samples per second (default: `rate_hz`)
    analog_samples: int | None = None        # default: as long as the logic capture
    resolution: dict[str, tuple[str, int]] = field(default_factory=dict)   # logic lines reduced (capture format 1):
                                             # name -> (one of REDUCTIONS, D: 2 or more samples an interval)
    mode: str = "oneshot"                    # "oneshot", "stream" (for `duration_s`) or "repeat"
    duration_s: float | None = None          # stream: how long (as LogicCapture.stream(seconds=...))
    segments: int | None = None              # repeat: how many acquisitions
    on_loss: str = "stop"                    # stream: "stop" at the first loss, or "continue" to the end
    spool_dir: str | None = None             # stream: where its channels are put together on disk while it runs
    glitch_filter_ns: int | None = None      # logic: pulses shorter than this dropped on every logic line (the probe's
                                             # glitch filter, capture §3.8; a probe without one refuses the capture)
    input_hysteresis: bool | None = None     # logic: the probe's input hysteresis on every logic line (capture §3.8)
                                             # on / off; None leaves the probe's default (off where off is a state)
    during: Callable[[Callable[[float], None]], None] | None = None   # stream: instead of `duration_s`, runs until this
                                             # returns - called with wait(seconds), which collects while it waits;
                                             # wait.beside(fn) collects while fn runs in another thread

    def __post_init__(self):
        names = [n for n, _ in self.channels] + [n for n, *_ in self.analog]
        if not names or len(set(names)) != len(names):
            raise ValueError(f"channel names must be given and differ: {names}")
        if self.trigger is not None:
            name, kind, *volts = self.trigger
            if name in [n for n, *_ in self.analog]:
                if kind not in ANALOG_TRIGGERS or len(volts) != 1:
                    raise ValueError(f"trigger {name}:{kind}: an analog channel takes {'/'.join(ANALOG_TRIGGERS)} and "
                                     f"the volts it crosses or stays beyond ({name}:fall:2.9)")
            elif name not in [n for n, _ in self.channels] or kind not in TRIGGERS or volts:
                raise ValueError(f"trigger {name}:{kind}: the channel must be one captured, the kind one of "
                                 f"{', '.join(TRIGGERS)} (volts only for an analog channel)")
        if self.mode not in ("oneshot", "stream", "repeat") or self.on_loss not in ("stop", "continue"):
            raise ValueError(f"mode {self.mode!r} / on_loss {self.on_loss!r}: oneshot, stream or repeat / stop or continue")
        if self.mode == "repeat":
            if not (self.segments and self.segments >= 1) or not self.samples:
                raise ValueError("repeat needs samples and segments (how many acquisitions, 1 or more)")
            if self.analog:
                raise ValueError("repeat: logic channels only")
        elif self.segments is not None:
            raise ValueError("segments is for repeat only")
        if self.during is not None and (self.mode != "stream" or self.duration_s is not None):
            raise ValueError("during is for a stream, in place of duration_s")
        if self.mode == "stream" and self.during is None and not (self.duration_s and self.duration_s > 0):
            raise ValueError("a stream needs duration_s (how long) or during")
        if self.glitch_filter_ns is not None and self.glitch_filter_ns < 1:
            raise ValueError(f"glitch_filter_ns {self.glitch_filter_ns}: 1 or more (None: no filter)")
        if self.arm not in ("pretrigger", "now"):
            raise ValueError(f"arm {self.arm!r}: pretrigger or now")
        logic = {n for n, _ in self.channels}
        for name, how in self.resolution.items():
            mode, d = how if isinstance(how, tuple) and len(how) == 2 else (None, 0)
            if name not in logic or mode not in REDUCTIONS or not isinstance(d, int) or d < 2:
                raise ValueError(f"{name}={how!r}: a resolution is for a logic channel captured, (one of "
                                 f"{', '.join(REDUCTIONS)}, 2 or more samples)")


class OnDisk:
    """Channel data kept in a file instead of memory (a long stream's bits). len() is its size; slicing reads that
    range; copy_to() writes it out a chunk at a time."""

    CHUNK = 1 << 22

    def __init__(self, path: str | Path, owner=None):
        self.path = Path(path)
        self._owner = owner             # the spool's directory (_TempDir): removed once nothing holds it

    def __len__(self) -> int:
        return self.path.stat().st_size

    def __getitem__(self, key):
        if not isinstance(key, slice) or key.step not in (None, 1):
            raise TypeError("OnDisk takes a plain slice")
        start, stop, _ = key.indices(len(self))
        with open(self.path, "rb") as f:
            f.seek(start)
            return f.read(max(0, stop - start))

    def copy_to(self, out, chunk_bytes: int | None = None) -> None:
        with open(self.path, "rb") as f:
            while chunk := f.read(chunk_bytes or self.CHUNK):
                out.write(chunk)


class _TempDir:
    """A stream's spool directory, removed once neither the result nor any of its OnDisk channels holds it, or when
    the program ends - a caller that never removed `Result.temp_dir` left every stream's files behind (77 GB of
    them after one evening's runs)."""

    def __init__(self, parent: str | None):
        import shutil
        import tempfile
        import weakref
        self.path = tempfile.mkdtemp(prefix=".oep-acquire-stream-", dir=parent)
        self._remove = weakref.finalize(self, shutil.rmtree, self.path, True)

    def remove(self) -> None:
        self._remove()


@dataclass
class Bits:
    """A logic line as its samples: n samples at ticks phase + k * step, one bit each."""
    name: str
    bits: bytes | OnDisk
    n: int
    step: int = 1
    phase: int = 0
    acquisition: dict = field(default_factory=dict)      # how it was taken: {"pin": channel number}

    def __post_init__(self):
        if self.step < 1 or not 0 <= self.phase:
            raise ValueError(f"{self.name}: step must be >= 1 and phase >= 0")
        if len(self.bits) != (self.n + 7) // 8:
            raise ValueError(f"{self.name}: {len(self.bits)} bytes for {self.n} samples, want {(self.n + 7) // 8}")

    @property
    def end(self) -> int:
        return self.phase + self.n * self.step


@dataclass
class Reduced:
    """A logic line reduced over intervals of `step` ticks (capture format 1): interval k is ticks
    [phase + k * step, phase + (k + 1) * step), n intervals (the last one may be cut by the segment's end). `kind`:
    "any_high" (1 bit: 1 when the interval had a 1), "any_low" (1 bit: 0 when it had a 0) or "change_latch" (2 bits:
    bit 0 the interval's last level, bit 1 whether it changed from the tick before). `data`: the values packed `bits`
    each, interval k at bit k * bits (bit j at bit j % 8 of byte j // 8); start_level: the level before interval 0
    (change_latch)."""
    name: str
    kind: str
    data: bytes
    n: int
    step: int = 1
    phase: int = 0
    start_level: int = 0
    acquisition: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.kind not in REDUCTIONS[1:] or self.step < 1 or not 0 <= self.phase or self.start_level not in (0, 1) \
                or self.n < 0:
            raise ValueError(f"{self.name}: kind one of {REDUCTIONS[1:]}, step >= 1, phase >= 0, start_level 0 or 1")
        if len(self.data) != (self.n * self.bits + 7) // 8:
            raise ValueError(f"{self.name}: {len(self.data)} bytes for {self.n} intervals of {self.bits} bits")

    @property
    def bits(self) -> int:
        return 2 if self.kind == "change_latch" else 1

    @property
    def end(self) -> int:
        return self.phase + self.n * self.step

    def values(self) -> list[int]:
        """The n interval values."""
        v, b = int.from_bytes(self.data, "little"), self.bits
        return [(v >> (k * b)) & ((1 << b) - 1) for k in range(self.n)]


_TYPECODE = {8: "B", 16: "H", 32: "I"}


@dataclass
class Analog:
    """An analog line's raw values (`width` bits, little endian), volts = (raw - zero) * scale_nv * 1e-9 when zero /
    scale_nv are known. Sample k is at tick t0_ticks + k * tick_hz / rate_hz."""
    name: str
    data: bytes
    n: int
    rate_hz: Fraction
    t0_ticks: Fraction = Fraction(0)
    width: int = 16
    value_bits: int | None = None
    zero: float | None = None
    scale_nv: float | None = None
    unit: str = "V"
    acquisition: dict = field(default_factory=dict)      # pin, frontend, reference, vrefint, ...

    def __post_init__(self):
        self.rate_hz, self.t0_ticks = Fraction(self.rate_hz), Fraction(self.t0_ticks)
        if self.width not in _TYPECODE or len(self.data) != self.n * self.width // 8:
            raise ValueError(f"{self.name}: {len(self.data)} bytes for {self.n} values of {self.width} bits")

    def end(self, tick: Fraction) -> int:
        return math.ceil(self.t0_ticks + self.n * tick / self.rate_hz)

    def values(self) -> list[int]:
        a = array.array(_TYPECODE[self.width])
        a.frombytes(self.data)
        if sys.byteorder == "big":
            a.byteswap()
        return a.tolist()


def analog_raw(name: str, values, rate_hz, width: int = 16, t0_ticks=0, value_bits: int | None = None,
               zero: float | None = None, scale_nv: float | None = None, unit: str = "V", **acquisition) -> Analog:
    a = array.array(_TYPECODE[width], values)
    if sys.byteorder == "big":
        a.byteswap()
    data = a.tobytes()
    return Analog(name, data, len(data) // (width // 8), rate_hz, t0_ticks, width, value_bits, zero, scale_nv, unit,
                  acquisition)


@dataclass
class Part:
    """A block of ticks with no gap inside: its channels from its tick 0, its own facts (start_ns,
    start_uncertainty_ns, trigger_tick, time_base_slipped, ...), and `tick0`, where it starts after the first part's
    tick 0 (a timeline; None in segments when not known)."""
    channels: list
    meta: dict = field(default_factory=dict)
    tick0: int | None = None
    samples: int | None = None                   # its ticks (the base samples), when known: a part of reduced lines
                                                 # only ends inside its last interval


@dataclass
class Result:
    tick_hz: Fraction
    channels: list                               # one part: its channels (parts is None)
    meta: dict = field(default_factory=dict)     # the first part's facts, "probe": the probe's (model, firmware,
                                                 # address, boot_id, clock, calibration, link, ...)
    parts: list[Part] | None = None             # a capture in parts
    lost: list[dict] = field(default_factory=list)   # {"after_part", "reason", "stopped", "ticks"?}: any is a failure
    layout: str = "timeline"
    temp_dir: str | None = None                  # where OnDisk data lives: removed once nothing holds the OnDisk
                                                 # channels (or at exit); the caller may remove it sooner once copied
    samples: int | None = None                   # one part: its ticks, when known (Part.samples)

    @property
    def complete(self) -> bool:
        return not self.lost

    @property
    def all_parts(self) -> list[Part]:
        """The parts, one part made of `channels` and `meta` when the capture came in one."""
        if self.parts is not None:
            return self.parts
        return [Part(self.channels, {k: v for k, v in self.meta.items() if k != "probe"}, 0, self.samples)]


# ---------------- packing ----------------

_TO_ASCII01 = bytes(0x31 if b & 1 else 0x30 for b in range(256))


def pack(samples: bytes | bytearray | memoryview) -> bytes:
    """One sample per byte (its bit 0 is the level) -> one bit per sample."""
    n = len(samples)
    if n == 0:
        return b""
    text = bytes(samples).translate(_TO_ASCII01)[::-1]
    return int(text, 2).to_bytes((n + 7) // 8, "little")


def _bit(data: bytes, b: int) -> bytes:
    return data.translate(bytes((x >> b) & 1 for x in range(256)))


def from_interleaved(data: bytes | bytearray | memoryview, names: list[str], width: int = 8,
                     positions: list[int] | None = None, n: int | None = None, step: int = 1,
                     phase: int = 0) -> list[Bits]:
    """Lines from a probe's sample stream (capture §1.1): each sample is `width` bits, sample i starts at stream bit
    i*width, line k is bit positions[k] of it (default k); stream bit j is bit j % 8 of byte j // 8."""
    data = bytes(data)
    if not 1 <= width <= 128:
        raise ValueError(f"width {width}: must be 1-128")
    positions = list(range(len(names))) if positions is None else list(positions)
    if len(positions) != len(names) or any(not 0 <= q < width for q in positions):
        raise ValueError(f"positions {positions} do not fit {len(names)} channels of a {width}-bit sample")
    total = len(data) * 8 // width
    n = total if n is None else n
    if n > total:
        raise ValueError(f"{n} samples of {width} bits need {(n * width + 7) // 8} bytes, got {len(data)}")
    out = []
    for name, q in zip(names, positions):
        col = bytearray(n)
        for j in range(min(8, n)):
            b = j * width + q
            col[j::8] = _bit(data[b // 8::width], b % 8)[:(n - j + 7) // 8]
        out.append(Bits(name, pack(col), n, step, phase))
    return out


_LEVEL, _EDGE = (_reg.FIXTURE_LOGIC.enum["trigger"][k] for k in ("level", "edge"))
TRIGGER = {"high": (_LEVEL, 1), "low": (_LEVEL, 0), "rise": (_EDGE, 0), "fall": (_EDGE, 1), "both": (_EDGE, 2)}   # (type, value), capture §3.3
TAG_CHIP, TAG_MODEL, TAG_FIRMWARE, TAG_UNIT_ID = (_reg.CORE.tlv["describe"][k] for k in ("chip", "model", "firmware", "unit_id"))
# UART link rates tried by default (port_speed): fastest first. oep-client refuses a rate that breaks and drops back
# to the boot speed on repeated broken frames, so trying never ends slower than the boot speed; capture_at's
# fast=[] keeps the boot speed, fast=[RATE, ...] tries those.
FAST = [1_500_000, 921_600, 500_000]
PER_SESSION = 2          # candidates tried per open: each costs up to ~1 s, plus a wait when it fails (oep-if-link §3)
FLOWS = [("in", 0)]      # a capture reads back: verify probe -> host only, at the link's largest in-flight n


def _raise_default(link, hst, port: str | None) -> tuple[list[int], bool]:
    """The default raise, left to the client: it orders and skips the candidates by its record of this port and
    probe, tries at most PER_SESSION, retries the slowest when all failed, and steps down to a slower one in use.
    -> (rates asked, whether the record shaped them)."""
    if not port:
        return [], False
    link.raise_speed(hst, list(FAST), record=True, flows=FLOWS, max_tries=PER_SESSION)
    rep = hst.link.speed
    return list(FAST), bool(rep is not None and (rep.skipped or rep.retried))


def capture_at(address: str, req: Request, fast: list[int] | None = None, owner: str = "oep_client.acquire") -> Result:
    """Open the probe at `address` (an OEP address or a short form, as link.open_host takes it), take its lease, run
    one capture and let it all go. fast: the UART link rates to try (None: the client's record of this port and
    probe; []: keep the boot speed)."""
    from . import link
    return _run(address, req, fast, None, owner, link)


def capture(hst, req: Request) -> Result:
    """One capture on a session the caller holds (opened, with its lease; ProbeLog and the target's control can share
    it): the link is left as it is, and the plans this capture applied are released after."""
    from . import link
    return _run(getattr(getattr(hst, "address", None), "place", None) or "the probe", req, [], hst, None, link)


def _run(target: str, req: Request, fast, hst, owner, link) -> Result:
    from . import capture as oc
    from . import core, message
    from . import host as oh
    if req.mode == "stream" and req.trigger:
        raise ValueError("a stream is started at once: no trigger")
    try:
        res = _capture(link, core, oc, oh, message, target, req, None, None, fast, hst,
                       owner or "oep_client.acquire")
        if isinstance(res, (_Streamed, _GroupStreamed, _FailedStream)):   # put together after the session closed
            res = _put_together(res, hst)
        return res
    except oh.OepError as e:        # the probe refused or failed: say what, not where
        hint = ""
        if "(storage)" in str(e):     # capture §2.2: data lost inside a segment stops the track with error 2
            hint = " - the probe lost data inside a segment: try a lower rate or fewer channels"
        raise RuntimeError(f"probe {target}: {e}{hint}") from e


def _quietly_if(failed: list, fn) -> None:
    """fn(), its error dropped when the stream already failed (`failed`): the session is most likely gone with the link,
    and what the stream kept is the result, its failure among its losses."""
    if not failed:
        fn()
        return
    try:
        fn()
    except Exception:                            # noqa: BLE001
        pass


def _put_together(res, hst):
    """A stream's result put together. On the caller's session (capture(hst, ...)) the session is still open: its lease
    is kept (keepalive at a third of it) while the parts are put together - a long stream's took a minute, past the
    lease, and the caller's next request found no session. Putting together reads nothing from the probe."""
    if hst is None or not getattr(hst, "session", None):
        return res.result()
    import threading
    out, err = [], []

    def work():
        try:
            out.append(res.result())
        except BaseException as e:               # noqa: BLE001 - raised in the caller's thread
            err.append(e)
    t = threading.Thread(target=work, name="oep-acquire-put-together", daemon=True)
    t.start()
    every = max(0.5, (getattr(hst, "lease_ms", None) or 30000) / 3000)
    while t.is_alive():
        t.join(every)
        if t.is_alive():
            try:
                hst.keepalive()
            except Exception:                    # noqa: BLE001 - the lease is the caller's; the result still comes
                pass
    if err:
        raise err[0]
    return out[0]


def _trigger_source(oc, req: Request, cap, an, names: list[str], acfg):
    """--trigger as the group's trigger source (capture §4.4): one stage of one condition - a logic channel's edge or
    level, or an analog channel crossing / staying beyond a voltage (in its ADC values by the answer's scale)."""
    name, kind, *volts = req.trigger
    if name in names:
        role = names.index(name)
        cond = (oc.Cond.edge(cap, role, {"rise": 0, "fall": 1, "both": 2}[kind]) if kind in ("rise", "fall", "both")
                else oc.Cond.level(cap, role, 1 if kind == "high" else 0))
    else:
        role = [n for n, *_ in req.analog].index(name)
        zero, scale = acfg.zero.get(role), acfg.scale_nv.get(role)
        if zero is None or not scale:
            raise ValueError(f"trigger {name}: the probe gives no volt conversion for it")
        value = round(volts[0] * 1e9 / scale + zero)
        top = (1 << acfg.bits) - 1 if acfg.bits else None
        if value < 0 or top is not None and value > top:
            raise ValueError(f"trigger {name}:{kind}:{volts[0]}: outside the input's range")
        make = {"rise": oc.Cond.cross_up, "fall": oc.Cond.cross_down, "high": oc.Cond.above, "low": oc.Cond.below}
        if scale < 0:                            # an inverting frontend: up in volts is down in values
            make = {"rise": oc.Cond.cross_down, "fall": oc.Cond.cross_up, "high": oc.Cond.below, "low": oc.Cond.above}
        cond = make[kind](an, role, value)
    return oc.TriggerSource([oc.Stage([[cond]])], arm=0 if req.arm == "now" else 1)


def _check_caps(group, source, req: Request, target: str, probe: dict) -> None:
    """The group's trigger_caps (capture §4.4, a declaration: bind has the last word) kept in meta.probe, and a
    condition type it does not declare refused before bind, saying which it takes."""
    try:
        caps = group.trigger_caps() if hasattr(group, "trigger_caps") else None
    except Exception:              # noqa: BLE001 - a declaration is a bonus: bind still answers
        caps = None
    if caps is None:
        return
    probe["trigger_caps"] = {"stages": caps.max_stages, "terms": caps.max_terms, "conds": caps.max_conds,
                             "cross_track": caps.cross_track, "kinds": caps.kinds()}
    kinds = {c.kind for st in source.stages for term in st.terms for c in term}
    if not all(caps.takes(k) for k in kinds):
        what = ":".join(str(x) for x in req.trigger[:2]) + (f":{req.trigger[2]}V" if len(req.trigger) > 2 else "")
        raise RuntimeError(f"probe {target} cannot start its tracks on {what} together: its capture group triggers on "
                           f"{', '.join(caps.kinds()) or 'nothing'} (trigger_caps, capture §4.4)")


MODE_TAG = 0x01        # capture configure's mode TLV (capture §3.3)
RATE_TAG = 0x02        # ... its rate
FORMAT_TAG = 0x08      # ... and its format (format 1: NAME=ID/D)


def _what(tag, oc) -> str:
    """A configure item for people. The probe names the TLV it refused with its
    tag as sent (bit 7 is the critical mark)."""
    base = tag & 0x7F if isinstance(tag, int) else tag
    return {oc.TRIGGER: "a trigger", oc.PRETRIGGER: "a pretrigger",
            RATE_TAG: "this rate (outside the probe's rate range for this track: ask a lower --rate)",
            MODE_TAG: "this mode (--mode: the probe does not take it on this track)",
            FORMAT_TAG: "this data format (NAME=ID/D: the probe keeps a line as its changes only in some modes)",
            getattr(oc, "TRIGGER_OPTS", None): "these trigger options (--arm now)"}.get(
        base, f"configure item 0x{base:02x}" if isinstance(base, int) else f"configure item {tag}")


def _waiting(wait, cap, req):
    """wait(), with a timeout that names a trigger which never came (the probe still waiting, state 2)."""
    try:
        return wait()
    except TimeoutError:
        if req.trigger and cap is not None:
            try:
                st = cap.status()
                waiting = getattr(st, "state", None) == oc_state("waiting") if hasattr(st, "state") else \
                    st[0] == oc_state("waiting")
            except Exception:           # the timeout is the news; a failed status read must not hide it
                waiting = False
            if waiting:
                raise TimeoutError(f"no trigger ({req.trigger[0]}:{req.trigger[1]}) within {req.timeout_s:g} s "
                                   f"(--timeout)") from None
        raise


def oc_state(name: str) -> int:
    from oep_client.capture import STATE
    return STATE[name]


def _glitch(req: Request) -> dict:
    """configure's options for the request's glitch filter (capture §3.8: group 0) and input hysteresis on the logic
    lines, or nothing."""
    options = {}
    if req.glitch_filter_ns:
        options["glitch_filter"] = {0: req.glitch_filter_ns}
    if req.input_hysteresis is not None:
        options["input_hysteresis"] = req.input_hysteresis
    return {"options": options} if options else {}


def _note_glitch(probe: dict, cfg) -> None:
    """The glitch filter the probe used on the logic lines (configure's answer glitch_used, group 0, ns) into the
    probe's facts, for an analysis that must not judge pulses shorter than it (they never reached the capture), and
    the input hysteresis (hysteresis_used: on slow lines fewer ripples, a short real pulse unseen, edges a little later)."""
    used = (getattr(cfg, "used", None) or {}) if cfg is not None else {}
    if 0 in used.get("glitch_used", {}):
        probe["glitch_filter_ns"] = used["glitch_used"][0]
    if "hysteresis_used" in used:                          # the input hysteresis the probe used (capture §3.8)
        probe["input_hysteresis"] = used["hysteresis_used"]


def _configure(track, oc, oh, target: str, what: str, mode=None, **kw):
    """configure; a refusal (unsupported, naming the TLV) in one line. Every probe knows the configure TLVs of OEP
    v1 (capture §3.3), so one it cannot honour is refused, not ignored."""
    try:
        return track.configure(mode=oc.ONE_SHOT if mode is None else mode, **kw)
    except oh.Unsupported as e:
        raise RuntimeError(f"probe {target} cannot capture {what} with {_what(e.tag, oc)}"
                           f"{_most_said(track, oc, oh, e, kw) if mode is None else ''}") from e
    except oh.Rejected as e:
        if "data_format" not in kw:
            raise
        raise RuntimeError(f"probe {target} cannot capture {what} with lines kept as their changes (NAME=ID/D, "
                           f"capture format 1) this way: {e} - the probe has not the room for it here; without "
                           f"/D the lines go as samples") from e


def _most_said(track, oc, oh, e, kw: dict) -> str:
    """For a refused pretrigger: the most this setting takes, found by query (nothing set), as words; else ""."""
    if e.tag is None or e.tag & 0x7F != oc.PRETRIGGER or not kw.get("pretrigger"):
        return ""
    most = _most_pretrigger(track, oc, oh, kw)
    return f" (at most {most} samples before the trigger here, of {kw.get('samples')})" if most is not None else ""


def _most_pretrigger(track, oc, oh, kw: dict) -> int | None:
    """The largest pretrigger the probe takes with these settings, by query and bisection (about log2 of it queries;
    capture §3.3: the same rules as configure, nothing set). None: no query, or not even a small one."""
    from oep_client import message
    lo, hi = 0, int(kw["pretrigger"]) - 1
    if hi < 1 or not isinstance(_query(track, oc, oh, message, {**kw, "pretrigger": 1}), oc.Config):
        return None
    lo = 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        r = _query(track, oc, oh, message, {**kw, "pretrigger": mid})
        if r is None:
            return None
        if isinstance(r, Exception):
            hi = mid - 1
        else:
            lo = mid
    return lo


def _query(track, oc, oh, message, kw: dict):
    """configure's query (capture §3.3: the same rules, nothing set) -> the answer, the refusal (the exception), or None
    when the probe has no query (OEP v1: optional)."""
    try:
        return track.configure(mode=oc.ONE_SHOT, query=True, **kw)
    except oh.Rejected as e:
        if not isinstance(e, oh.Unsupported) and e.result.detail == message.UNKNOWN_OPERATION:
            return None
        return e


def _clock(hst):
    """The probe's clock against this host's (core §7.7): the reading with the shortest round trip of a few, or None
    when it could not be read (the capture goes on without it)."""
    try:
        return hst.clock_best(4)
    except Exception:                  # noqa: BLE001 - the clock is a bonus to the capture
        return None


def _clock_info(before, after) -> dict:
    """meta.probe.clock: each reading as (host monotonic ns at the midpoint, the probe's uptime_ns, +- ns), and the
    probe clock's rate against the host's when both readings are of one boot (ppm: positive = the probe runs fast)."""
    out = {}
    for name, r in (("before", before), ("after", after)):
        if r is not None:
            out[name] = {"host_ns": int(r.host_ns), "uptime_ns": int(r.uptime_ns), "boot_id": int(r.boot_id),
                         "uncertainty_ns": int(r.uncertainty_ns)}
    if before is not None and after is not None and before.boot_id == after.boot_id:
        host_d, probe_d = after.host_ns - before.host_ns, after.uptime_ns - before.uptime_ns
        if host_d > 0:
            out["rate_ppm"] = (probe_d / host_d - 1) * 1e6
            out["rate_ppm_uncertainty"] = (before.uncertainty_ns + after.uncertainty_ns) / host_d * 1e6
    return out


def _describe(core, hst, fn: int) -> list[tuple[int, bytes]]:
    try:
        return core.describe(hst, fn)
    except Exception:       # noqa: BLE001 - what the probe tells about itself is a bonus
        return []


def _logic(core, oc, hst, req: Request, ids: list[int]):
    """The probe's oep.fixture.logic for this request: of several (a CH32H417's GPIO one and its UHSIF), the first whose
    describe declares the mode, the rate (rate_range), as many channels and each line among its role's candidates
    (role_channels); none that does: the first, whose configure says what it refuses (capture §3.5: the declarations a
    guide, the answer the truth)."""
    name = oc.LogicCapture.NAME
    fns = core.find_all(hst, name)
    if len(fns) > 1:
        from . import catalog
        tags = oc._CAP.tlv["describe"]
        mode = {"oneshot": oc.ONE_SHOT, "stream": oc.STREAMING, "repeat": oc.REPEAT}[req.mode]
        for fn in fns:
            decl = _describe(core, hst, fn)
            modes = {v[0] for t, v in decl if t == tags["mode"] and v}
            rates = [struct.unpack_from("<II", v) for t, v in decl if t == tags["rate_range"] and len(v) >= 8]
            most = [v[0] for t, v in decl if t == tags["channels"] and v]
            roles = {}
            for t, v in decl:
                if t == catalog.ROLE_CHANNELS and len(v) >= 3:
                    roles.setdefault(v[0], set()).update(
                        catalog.bitmap_to_channels(struct.unpack_from("<H", v, 1)[0], v[3:]))
            if (mode in modes and any(lo <= req.rate_hz <= hi for lo, hi in rates)
                    and all(len(ids) <= m for m in most)
                    and all(ch in roles.get(k, {ch}) for k, ch in enumerate(ids))):
                return oc.LogicCapture(hst, fn=fn)
    return oc.LogicCapture(hst)


def _channels(core, hst, lines: list[str]) -> list[int]:
    """The probe's channel numbers (valid for this boot) of lines named as kept in scripts: a channel name (fn 0's
    channel_name, core §7.5; GPIO47) or a port's line label (host guide §5.3: S.N by its role, x035.swdio; S@P by the target pin, x035@pb9). ASCII
    case aside."""
    if not lines:
        return []
    from . import registry, settings
    tag = registry.CORE.tlv["describe"]["channel_name"]
    names, shown = {}, []
    for t, v in _describe(core, hst, 0):
        if t == tag and len(v) >= 2:
            name = v[2:].decode("utf-8", "replace")
            names.setdefault(settings.fold_name(name), []).append(struct.unpack_from("<H", v)[0])
            shown.append(name)
    labels = None
    out = []
    for line in lines:
        label = settings.parse_label(line)
        if label is not None:
            if labels is None:
                labels = settings.labels(hst)
            port, role, pin = label
            ch = (settings.line_from_labels(labels, role, port) if role
                  else settings.pin_from_labels(labels, pin, port))
            if ch is None:
                raise ValueError(f"{line}: no channel carries that label (host guide §5.3)")
        else:
            found = names.get(settings.fold_name(line), [])
            if len(found) != 1:
                known = ", ".join(shown[:8]) + (", ..." if len(shown) > 8 else "")
                raise ValueError(f"{line}: {'no channel' if not found else 'several channels'} of that name "
                                 f"(the probe's channel names: {known or 'none'}; or a line label S.N)")
            ch = found[0]
        out.append(ch)
    return out


def _probe_info(core, hst, boot_id) -> dict:
    info = {}
    for tag, value in _describe(core, hst, 0):
        key = {TAG_CHIP: "chip", TAG_MODEL: "model", TAG_FIRMWARE: "firmware", TAG_UNIT_ID: "unit_id"}.get(tag)
        if key:
            info[key] = value.decode("utf-8", "replace").rstrip("\0")
    if boot_id is not None:
        info["boot_id"] = boot_id       # start_ns of captures with the same boot_id share one clock
    address = getattr(hst, "address", None)
    if address is not None:             # the probe itself, without the route (host guide §5.3)
        info["address"] = address.place
    elif info.get("unit_id"):
        info["address"] = f"oep://{info['unit_id']}"
    return info


def _frontends(core, hst, fn: int) -> dict[int, dict]:
    """The analog describe's frontends (capture §3.5): number -> its measurable range. The value is 9 bytes; one of
    another length is broken and not used (core §2.3). The volts are the input pin's, any attenuation before the ADC
    already in the scale (capture §1.2), so none is read here."""
    from oep_client import registry
    want = registry.FIXTURE_ANALOG.tlv["describe"]["frontend"]
    out = {}
    for tag, v in _describe(core, hst, fn):
        if tag == want and len(v) == 9:
            fe, lo, hi = struct.unpack("<Bii", v)
            out[fe] = {"frontend": fe, "range_min_mv": lo, "range_max_mv": hi}
    return out


def _raise(link, hst, rates: list[int]) -> list[int]:
    """Raise the link of an open host to the first of `rates` that holds, verifying the read-back direction (FLOWS);
    the client keeps the boot speed, or goes back to it, whenever the probe, the adapter or the line cannot.
    -> the rates asked of the client."""
    if rates:
        link.raise_speed(hst, rates, flows=FLOWS)
    return rates


def _link_info(hst, rates: list[int], open_s: float, read_bytes: int, read_s: float) -> dict:
    """How the link went, for meta.probe.link: what was asked, the rate in force, each trial with its flows, what
    the record skipped, steps down while in use, and the read."""
    out = {"open_s": round(open_s, 3), "read_bytes": read_bytes, "read_s": round(read_s, 3)}
    lk = getattr(hst, "link", None)
    reader = getattr(lk, "reader", None)
    if isinstance(reader, str):
        out["reader"] = reader                            # usb-async / usb-sync (a one-read host's pauses drop data)
    stats = getattr(getattr(lk, "stream", None), "stats", None)
    if callable(stats):                                   # the USB stream's own counts (usb_stream: split_dropped_*)
        try:
            got = stats()
            if isinstance(got, dict):
                out["stream"] = got
        except Exception:                                 # noqa: BLE001 - a bonus to the record
            pass
    rep = getattr(lk, "speed", None)
    if rates:
        out["asked"] = rates
    if rep is not None:
        out["rate"] = rep.rate
        out["raised"] = bool(rep.chosen)
        if not rep.supported:
            out["why"] = rep.why
        out["trials"] = [{"rate": t.rate, "result": "committed" if t.committed else t.why,
                          "flows": [{"flow": f.flow, "n": f.n, "frames": f.frames, "broken": f.broken, "lost": f.lost,
                                     "kb_s": round(f.kb_s, 1), "passed": f.passed} for f in t.flows]}
                         for t in rep.trials]
        if rep.skipped:
            out["skipped"] = list(rep.skipped)            # the record says these failed on this port and probe
        if rep.retried:
            out["retried"] = rep.retried                  # every rate recorded failed: the slowest tried once anyway
        if rep.capped:
            out["capped"] = list(rep.capped)              # left out by the limit of tries per capture
        if rep.step_downs:                                # in use (or in probation): from a rate to a slower one
            out["step_downs"] = [{"from": d.rate, "to": d.to, "why": d.why, "probation": d.probation}
                                 for d in rep.step_downs]
        if rep.stepped_down or rep.lost:
            out["stepped_down"] = rep.down_why or "lost"  # went down while in use
    return out


def _capture(link, core, oc, oh, message, target: str, req: Request, ids: list[int], aids: list[int],
             fast: list[int] | None = None, hst=None, owner: str = "oep_client.acquire") -> Result:
    """One capture. hst None: open `target`, take the lease, raise a UART link's speed, and close it all after;
    else on that open session as it is (the caller holds it, its link left as it is)."""
    import time
    names = [n for n, _ in req.channels]
    t_open = time.monotonic()
    remembered, own = False, hst is None
    failed = []                                    # a stream whose link failed half way: its cleanup may fail too
    if own:
        hst = link.open_host(target)
    try:
        boot_id = None
        record = False
        if own:
            boot_id = core.take(hst, 30_000, owner=owner).boot_id
            # the link's memory is per port and probe (host guide): the adapter belongs to the port, the rest of the
            # link to the probe, so either changing starts over
            record = fast is None                      # the default: the client's record of this port and probe
            if fast is None:
                port = getattr(getattr(hst, "link", None), "port_path", None)
                fast, remembered = _raise_default(link, hst, port)
            else:
                fast = _raise(link, hst, fast)
        else:
            fast = []
        open_s = time.monotonic() - t_open
        clock_before = _clock(hst)
        if boot_id is None and clock_before is not None:
            boot_id = clock_before.boot_id
        probe = _probe_info(core, hst, boot_id)
        ids, aids = _channels(core, hst, [c for _, c in req.channels]), _channels(core, hst, [c for _, c, _ in req.analog])
        cap = _logic(core, oc, hst, req, ids) if ids else None
        an = oc.AnalogCapture(hst) if aids else None
        plan = [(cap.fn, k, ch) for k, ch in enumerate(ids)] if cap else []
        plan += [(an.fn, k, ch) for k, ch in enumerate(aids)] if an else []
        core.plan_apply(hst, plan)
        fns = sorted({fn for fn, _, _ in plan})
        try:
            cfg = acfg = None
            grouped = bool(req.trigger and an)        # a trigger with analog: the group's trigger source (§4.4)
            if cap:
                trigger = None
                if req.trigger and grouped:                # the group's event starts it (capture §4.4)
                    trigger = (oc.LINKED, 0, 0)
                elif req.trigger:
                    kind, value = TRIGGER[req.trigger[1]]
                    trigger = (kind, names.index(req.trigger[0]), value)
                blocks = {}
                if req.resolution:          # format 1: these lines reduced, the others raw (§1.3)
                    carriage = oc._CAP.enum["logic_carriage"]
                    blocks = dict(data_format=oc.DATA_FORMAT["logic_blocks"], roles=list(range(len(ids))),
                                  carriage={names.index(n): (carriage[mode], d)
                                            for n, (mode, d) in req.resolution.items()})
                if req.arm == "now" and trigger and not grouped:   # arm 0 (§3.3): optional, so critical; 1 the default
                    if not hasattr(oc, "TriggerOpts"):
                        raise ValueError("--arm now needs an oep-client-python with trigger_opts")
                    blocks["trigger_opts"] = oc.TriggerOpts(arm=0)
                if req.mode == "stream":
                    cfg = _configure(cap, oc, oh, target, "logic", oc.STREAMING, rate=req.rate_hz, **blocks, **_glitch(req))
                    _note_glitch(probe, cfg)
                    if an:                     # logic and analog: both streamed in one group (capture §4.1)
                        arate = req.analog_rate_hz or req.rate_hz
                        fes = {k: fe for k, (_, _, fe) in enumerate(req.analog) if fe is not None}
                        acfg = _configure(an, oc, oh, target, "analog", oc.STREAMING, rate=arate,
                                          **({"frontends": fes} if fes else {}))
                        return _group_stream_result(cap, an, hst, cfg, acfg, req, names, ids, aids, probe, fast,
                                                    open_s, clock_before, oc, an.calibration(),
                                                    _frontends(core, hst, an.fn))
                    return _stream_result(cap, hst, cfg, req, names, ids, probe, fast, open_s, clock_before, oc,
                                          failed)
                if req.mode == "repeat":       # with a trigger, one per segment (rearm 1, capture §2.1 / §3.3)
                    if trigger:
                        blocks["trigger_opts"] = oc.TriggerOpts(arm=0 if req.arm == "now" else 1, rearm=1)
                    cfg = _configure(cap, oc, oh, target, "logic in repeat", oc.REPEAT, **_glitch(req), rate=req.rate_hz, samples=req.samples,
                                     segments=req.segments, trigger=trigger, pretrigger=req.pretrigger, **blocks)
                    _note_glitch(probe, cfg)
                    return _repeat_result(cap, hst, cfg, req, names, ids, probe, fast, open_s, clock_before, oc, oh)
                lkw = dict(rate=req.rate_hz, samples=req.samples, trigger=trigger, pretrigger=req.pretrigger, **blocks)
                if grouped:          # both tracks asked first (query), set only when neither refuses (below)
                    lq = _query(cap, oc, oh, message, lkw)
                    lrate = Fraction(lq.rate) if getattr(lq, "rate", None) else Fraction(req.rate_hz)
                    lsamples = getattr(lq, "samples", None) or req.samples
                else:
                    cfg = _configure(cap, oc, oh, target, "logic", **lkw, **_glitch(req))
                    _note_glitch(probe, cfg)
                    lrate, lsamples = Fraction(cfg.rate), getattr(cfg, "samples", None) or req.samples
            if an and req.mode == "stream":           # analog alone (Request refuses it beside logic, for now)
                arate = req.analog_rate_hz or req.rate_hz
                fes = {k: fe for k, (_, _, fe) in enumerate(req.analog) if fe is not None}
                acfg = _configure(an, oc, oh, target, "analog", oc.STREAMING, rate=arate,
                                  **({"frontends": fes} if fes else {}))
                return _analog_stream_result(an, hst, acfg, req, aids, probe, fast, open_s, clock_before, oc,
                                             an.calibration(), _frontends(core, hst, an.fn))
            if an:
                arate = req.analog_rate_hz or req.rate_hz
                asamples = req.analog_samples
                fes = {k: fe for k, (_, _, fe) in enumerate(req.analog) if fe is not None}
                if asamples is None and cap:
                    # as long as the logic capture the probe answered (it may hold fewer samples than asked), at
                    # the rate it will really use (channels share the ADC, so it may answer less than asked)
                    real = Fraction(arate)
                    try:
                        q = an.configure(mode=oc.ONE_SHOT, rate=arate, samples=1, query=True,
                                         **({"frontends": fes} if fes else {}))
                        real = Fraction(q.rate) if q.rate else real
                    except oh.Rejected as e:       # query is optional (OEP v1): absent = unknown_operation
                        if e.result.detail != message.UNKNOWN_OPERATION:
                            raise
                    asamples = max(1, round(Fraction(lsamples) / lrate * real))
                elif asamples is None:
                    asamples = req.samples
                linked = {}
                if grouped:                             # its own pretrigger, in its own samples (§4.4)
                    pre = req.pretrigger or 0
                    if cap and pre:
                        real = Fraction(an.configure(mode=oc.ONE_SHOT, rate=arate, samples=1, query=True,
                                                     **({"frontends": fes} if fes else {})).rate)
                        pre = round(Fraction(pre) * real / lrate)
                    linked = {"trigger": (oc.LINKED, 0, 0), **({"pretrigger": pre} if pre else {})}
                what = "analog"
                if linked.get("pretrigger") and cap:    # say where the number came from when it is refused
                    what = (f"analog (its pretrigger {linked['pretrigger']} of {asamples} samples is the logic's "
                            f"{req.pretrigger} at {float(lrate):g} Hz, counted at the analog rate; a longer capture "
                            f"or a lower logic rate gives it more)")
                akw = dict(rate=arate, samples=asamples, **({"frontends": fes} if fes else {}), **linked)
                if grouped:          # every refusal at once, before either track is set (capture §3.3 query)
                    asked = ([("logic", lq)] if cap else []) + [(what, _query(an, oc, oh, message, akw))]
                    refused = [(w, r) for w, r in asked if isinstance(r, Exception)]
                    if refused:
                        kws = {"logic": (cap, lkw), what: (an, akw)}
                        raise RuntimeError(f"probe {target} cannot capture these together (each track asked before "
                                           f"either was set): " + "; ".join(
                                               f"{w} with {_what(r.tag, oc)}{_most_said(*kws[w][:1], oc, oh, r, kws[w][1])}"
                                               if isinstance(r, oh.Unsupported) else f"{w}: {r}"
                                               for w, r in refused)) from refused[0][1]
                    if cap:
                        cfg = _configure(cap, oc, oh, target, "logic", **lkw, **_glitch(req))
                        _note_glitch(probe, cfg)
                acfg = _configure(an, oc, oh, target, what, **akw)
            group = None
            if an and (cap or grouped):
                group = oc.CaptureGroup(hst)
                tracks = [t for t in (cap, an) if t]
                source = _trigger_source(oc, req, cap, an, names, acfg) if grouped else None
                judge = (cap if req.trigger[0] in names else an) if grouped else None
                latency = getattr(judge.config, "judge_latency_ns", None) if judge is not None else None
                if latency is not None:                 # how long the judging track takes to know the event (§3.3)
                    probe["judge_latency_ns"] = latency
                if source is not None:
                    _check_caps(group, source, req, target, probe)
                try:
                    group.bind(tracks, source)
                except (oh.Unsupported, oh.Rejected) as e:
                    if source is None:
                        raise
                    why = ""
                    if latency is not None:
                        others = ", ".join(f"{'logic' if t is cap else 'analog'} {float(t.config.rate):g} Hz"
                                           for t in tracks if t is not judge)
                        why = (f"; the {'logic' if judge is cap else 'analog'} track takes up to {latency / 1e6:.3g} ms "
                               f"to know the event, and the others ({others}) must hold that long besides their "
                               f"pretrigger - a lower rate or fewer channels on them, or the trigger on the other track")
                    raise RuntimeError(f"probe {target} cannot start its tracks on a trigger together (capture-group "
                                       f"trigger source, capture §4.4: {e}){why}") from e
                try:
                    group_start = group.start(tracks)
                    st = _waiting(lambda: group.wait(req.timeout_s), group, req)
                    seg = _segment(cap) if cap else None
                    aseg = _segment(an)
                finally:
                    group.bind([])
                probe["group_start_ns"] = group_start
                if st.trigger is not None:              # (fn judging, ns, +-ns) once the event happened
                    probe["trigger_ns"], probe["trigger_uncertainty_ns"] = st.trigger[1], st.trigger[2]
            else:
                track = cap or an
                track.start()
                segments = _waiting(lambda: track.wait(req.timeout_s), cap, req)
                if not segments:
                    raise RuntimeError("the probe finished without a segment")
                seg = segments[0] if cap else None
                aseg = segments[0] if an else None
            t_read = time.monotonic()
            data = cap.read_segment(seg) if cap else None
            adata = an.read_segment(aseg) if an else None
            read_s = time.monotonic() - t_read
            probe["link"] = _link_info(hst, fast, open_s, len(data or b"") + len(adata or b""), read_s)
            if remembered:
                probe["link"]["remembered"] = True
            if "rate" not in probe["link"] and getattr(getattr(hst, "link", None), "base_baud", None):
                probe["link"].update(rate=hst.link.base_baud, raised=False)   # nothing tried: the boot speed
            if "rate" not in probe["link"] and record and not getattr(getattr(hst, "link", None), "port_path", None):
                probe["link"].update(rate=0, why="the link is not a serial port this host opened")
            calib = an.calibration() if an else None
            clock_after = _clock(hst)
            clock = _clock_info(clock_before, clock_after)
            if clock:
                probe["clock"] = clock
            frontends = _frontends(core, hst, an.fn) if an else {}
        finally:
            _quietly_if(failed, lambda: core.plan_release(hst, fns))
    finally:
        if own:
            try:
                _quietly_if(failed, hst.end)
            finally:
                close = getattr(getattr(hst, "link", None), "close", None)
                if close is not None:
                    close()      # let the port go (a serial port is opened exclusively: the next open must succeed)

    meta = {}
    if cap:
        meta["probe_channels"] = dict(zip(names, ids))
        _times(meta, seg)
        if seg.slipped:
            meta["time_base_slipped"] = True
        if seg.trigger_index is not None:              # tick 0 is the segment's (base) sample 0
            meta["trigger_tick"] = seg.trigger_index
        tick = Fraction(cfg.rate)
        if _is_blocks(oc, cfg):
            chans = _from_blocks(cap, data, names, seg.samples, cfg)
            probe["data"] = _budget(oc, cfg, len(data), seg.samples, len(names))
        else:
            chans = from_interleaved(data, names, cfg.width, cfg.positions, seg.samples)
        for c, ch in zip(chans, ids):
            c.acquisition = {"pin": ch}
        t_ref = seg.start_ns
    else:
        tick = Fraction(acfg.rate)
        chans = []
        _times(meta, aseg)
        t_ref = aseg.start_ns
    gens = {k: t.generation for k, t in (("logic", cap), ("analog", an)) if t is not None and t.generation is not None}
    if gens:
        probe["generation"] = gens
    if an:
        if calib is not None and (calib.factory or calib.vrefint):
            probe["calibration"] = [{"frontend": fe, "scheme": scheme, "raw": bytes(raw).hex()}
                                    for fe, scheme, raw in calib.factory]
        t0 = Fraction(aseg.start_ns - t_ref) * tick / 10**9 if t_ref is not None else Fraction(0)
        chans += _analog_chans(an, acfg, req, aids, adata, aseg.samples, t0, tick, frontends, calib,
                               aseg.start_uncertainty_ns, aseg.trigger_index)
    if probe:
        meta["probe"] = probe
    return Result(tick, chans, meta, samples=seg.samples if cap else None)


def _analog_values(an, acfg, data: bytes, k: int, samples: int):
    """Channel k's raw values (capture §1.2): at once with numpy for whole-byte slots (a stream's millions), else the
    client's reader."""
    if acfg.slot not in (8, 16, 32):
        return an.values(data, k, samples)
    import numpy as np
    width = acfg.slot // 8
    frames = np.frombuffer(data, f"<u{width}", count=samples * len(acfg.order)).reshape(samples, len(acfg.order))
    v = (frames[:, acfg.order.index(k)] >> acfg.offset) & ((1 << acfg.bits) - 1)
    return v.astype(f"<u{width}").tobytes()


def _analog_chans(an, acfg, req: Request, aids, data: bytes, samples: int, t0: Fraction, tick: Fraction, frontends,
                  calib, uncertainty_ns, trigger_index) -> list:
    """An analog track's data -> its channels: raw values at its own rate, the first sample at tick t0 (plus each
    channel's skew), with what was used to take them (pin, frontend, reference, Vrefint, the start's uncertainty)."""
    out = []
    for k, ((name, _, _), ch) in enumerate(zip(req.analog, aids)):
        values = _analog_values(an, acfg, data, k, samples)
        acq = {"pin": ch}
        fe = acfg.frontend.get(k)
        if fe is not None:
            acq["frontend"] = frontends.get(fe, {"frontend": fe})
        if acfg.reference:
            source, mv, measured = acfg.reference
            acq["reference"] = {"source": source, "mv": mv, "measured": bool(measured)}
        if calib is not None and calib.vrefint:
            acq["vrefint_raw"], acq["vrefint_ns"] = calib.vrefint
        if calib is not None and calib.vrefint_nominal_mv is not None:
            acq["vrefint_nominal_mv"] = calib.vrefint_nominal_mv
        acq["start_uncertainty_ns"] = uncertainty_ns
        if trigger_index is not None:
            acq["trigger_index"] = trigger_index
        width = {8: 8, 16: 16, 32: 32}[acfg.slot]
        out.append(analog_raw(name, values, Fraction(acfg.rate), width=width,
                                         t0_ticks=t0 + Fraction(acfg.skew_ns.get(k, 0)) * tick / 10**9,
                                         value_bits=acfg.bits or None, zero=acfg.zero.get(k),
                                         scale_nv=acfg.scale_nv.get(k), **acq))
    return out


def _is_blocks(oc, cfg) -> bool:
    """Whether the capture is in format 1 (the logic blocks)."""
    return getattr(cfg, "format", 0) == oc.DATA_FORMAT["logic_blocks"]


def _reduction_name(kind: int) -> str:
    from oep_client import capture_blocks
    return next(name for name, v in capture_blocks.LOGIC_CARRIAGE.items() if v == kind)


def _from_blocks(cap, data: bytes, names: list[str], samples: int, cfg) -> list:
    """A format 1 segment's bytes -> the file's channels, in the order asked: a raw channel as bits, a sampled one as
    bits at its D, any other reduction as Reduced."""
    out = []
    for name, col in zip(names, _segment_columns(cap, data, samples, len(names), cfg)):
        if isinstance(col, bytes):
            out.append(Bits(name, col[:(samples + 7) // 8], samples))
        elif _reduction_name(col.kind) == "sample":
            out.append(Bits(name, col.data, col.n, col.d))
        else:
            out.append(Reduced(name, _reduction_name(col.kind), col.data, col.n, col.d, 0, col.start_level))
    return out


def _segment_columns(cap, data: bytes, samples: int, roles: int, cfg) -> list:
    """A format 1 segment's columns in role order (raw bits, or capture_blocks.ReducedColumn)."""
    got = cap.columns(data, samples)
    return [got[r] for r in range(roles)]


REPEAT_POLL_S = 0.002   # how often repeat looks for finished segments


def _repeat_result(cap, hst, cfg, req: Request, names, ids, probe, fast, open_s, clock_before, oc, oh) -> Result:
    """Repeat (capture §2.1 mode 2): req.segments acquisitions of req.samples, each read and released as soon as it
    is finished (the probe takes the next only into a free segment: none is lost, a pause is a gap in time). With a
    trigger each starts on its own (rearm 1): parts of layout "segments", each its trigger_tick and start_ns, tick0
    from the first one's time. Without, they run on: a timeline, the next part right after unless the probe paused
    (flags gap). A wait past req.timeout_s for the next one ends it: a trigger that does not come is named."""
    import time
    gap, slipped = oc._CAP.enum["segment_flag"]["gap"], oc._CAP.enum["segment_flag"]["slipped"]
    rate = Fraction(cfg.rate)
    if cfg.segments:
        probe["repeat"] = {"ring": cfg.segments}        # the probe's segments: it takes into a free one only
    parts, nxt, first_ns, prev, received = [], 0, None, None, 0
    t0 = time.monotonic()
    cap.start()
    try:
        last = kept = time.monotonic()
        while len(parts) < req.segments:
            now = time.monotonic()
            if now - kept >= 1.0 and hst.session is not None:
                hst.keepalive()
                kept = now
            st = cap.status()
            if st.state == oc.STATE["error"]:
                raise oh.Failed(None, f"the capture stopped with an error ({st.error_name or 'unknown'})")
            ready = [x for x in cap.segments(nxt) if x.serial < st.serial_done] if st.serial_done > nxt else []
            if not ready:
                if now - last > req.timeout_s:
                    what = f"no trigger ({req.trigger[0]}:{req.trigger[1]})" if req.trigger else "no segment"
                    raise TimeoutError(f"{what} within {req.timeout_s:g} s (--timeout) after {len(parts)} of "
                                       f"{req.segments} segments")
                time.sleep(REPEAT_POLL_S)
                continue
            for seg in sorted(ready, key=lambda x: x.serial):
                if len(parts) == req.segments:
                    break
                data = cap.read_segment(seg)
                received += len(data)
                cap.release(seg.serial, seg.generation or None)
                nxt = seg.serial + 1
                if _is_blocks(oc, cfg):
                    chans = _from_blocks(cap, data, names, seg.samples, cfg)
                else:
                    chans = from_interleaved(data, names, cfg.width, cfg.positions, seg.samples)
                for c, ch in zip(chans, ids):
                    c.acquisition = {"pin": ch}
                meta = {"start_ns": seg.start_ns, "start_uncertainty_ns": seg.start_uncertainty_ns}
                if seg.trigger_index is not None:
                    meta["trigger_tick"] = seg.trigger_index
                if seg.flags & slipped:
                    meta["time_base_slipped"] = True
                if first_ns is None:
                    first_ns = seg.start_ns
                if prev is not None and not req.trigger and not seg.flags & gap:
                    tick0 = prev.tick0 + prev_samples                # right after the one before
                else:
                    tick0 = round(Fraction(seg.start_ns - first_ns, 10**9) * rate)
                prev, prev_samples = Part(chans, meta, tick0, seg.samples), seg.samples
                parts.append(prev)
            last = time.monotonic()
    finally:
        try:
            cap.stop()
        except Exception:                 # noqa: BLE001 - stopping is tidying up; the capture's own error is the news
            pass
    read_s = time.monotonic() - t0
    probe["link"] = _link_info(hst, fast, open_s, received, read_s)
    clock = _clock_info(clock_before, _clock(hst))
    if clock:
        probe["clock"] = clock
    if cap.generation is not None:
        probe["generation"] = {"logic": cap.generation}
    meta = {"probe_channels": dict(zip(names, ids)), "probe": probe,
            "repeat": {"segments": len(parts), "triggered": bool(req.trigger)}}
    if req.trigger:               # each should start on its own trigger (rearm 1): one that did not is named
        untriggered = [k for k, p in enumerate(parts) if "trigger_tick" not in p.meta]
        if untriggered:
            meta["repeat"]["without_trigger"] = untriggered
    return Result(rate, parts[0].channels, meta, parts, [], "segments" if req.trigger else "timeline")


STREAM_POLL_S = 0.02      # how often a stream hands what came to its spool and looks for a loss: at 200 MB/s every
                          # 0.2 s grew the stream's buffer to 40 MB a time, copied as it grew
STREAM_MIN_BYTES = 16384  # a stream's notifications (core §10.3): at least this much a frame ...
STREAM_MAX_DELAY_MS = 20  # ... or after this long. With (0, 0) the P4X sent each format 1 block (tens of bytes on
                          # quiet lines) as a transfer of its own, 2000 a second, and dropped 35 % it could not send


class StreamStopped(Exception):
    """Raised by a stream's `wait` (Request.during) when data was lost and on_loss is "stop": the stream stops there."""


class _Wait:
    """The `wait` a stream's `during` gets: wait(seconds) collects for that long; wait.beside(fn, *args, **kwargs) runs
    fn in another thread - something that does not use this session's Host, such as another process (a ch32rv flash) -
    and collects until it returns, -> its value (its exception raised here). A loss with on_loss "stop" raises
    StreamStopped once fn has returned (the stream cannot stop what fn does)."""

    def __init__(self, req: Request, poll, lost):
        self.req, self.poll, self.lost = req, poll, lost

    def _check(self) -> None:
        if self.req.on_loss == "stop" and self.lost():
            raise StreamStopped("data was lost while streaming")

    def __call__(self, seconds: float) -> None:
        import time
        deadline = time.monotonic() + seconds
        while True:
            now = time.monotonic()
            if now >= deadline:
                return
            self.poll(min(STREAM_POLL_S, deadline - now))
            self._check()

    def beside(self, fn, *args, **kwargs):
        import threading
        out: dict = {}

        def run():
            try:
                out["value"] = fn(*args, **kwargs)
            except BaseException as e:          # handed to the caller below
                out["error"] = e
        t = threading.Thread(target=run, name="acquire-beside", daemon=True)
        t.start()
        while t.is_alive():
            self.poll(STREAM_POLL_S)
        t.join()
        if "error" in out:
            raise out["error"]
        self._check()
        return out.get("value")


def _drive(req: Request, poll, lost) -> None:
    """Collect a started stream: for req.duration_s, or while req.during(wait) runs - its `wait(seconds)` collecting
    meanwhile (and `wait.beside(fn)` while fn runs in another thread). poll(seconds) takes what comes, lost() says
    whether anything was lost; with on_loss "stop" a loss ends it (a StreamStopped out of wait, caught here)."""
    wait = _Wait(req, poll, lost)
    try:
        if req.during is None:
            wait(req.duration_s)
        else:
            req.during(wait)
    except StreamStopped:
        pass


def _collect_group(group, tracks, link, req: Request, oc, spool=None):
    """_collect for a group's streaming tracks (capture §4.1: each subscribed, started at once): -> ({fn: Received},
    seconds). The first track's Received goes to the spool as it comes; a loss in any track stops it with "stop"."""
    import time
    for t in tracks:
        t.subscribe(STREAM_MIN_BYTES, STREAM_MAX_DELAY_MS)
    group.start(tracks)
    t_read = time.monotonic()
    got = {t.fn: oc.Received() for t in tracks}
    lead = tracks[0].fn

    def poll(seconds):
        group.stream(link, tracks, seconds=seconds, into=got)
        if spool is not None:
            spool.take(got[lead])

    def lost():
        return (spool is not None and spool.lost) or any(
            g.gaps or (g.start or 0) > 0 for fn, g in got.items() if spool is None or fn != lead)

    try:
        _drive(req, poll, lost)
    finally:
        group.stop()                             # also when the caller's `during` raised: the probe is left stopped
    got = group.finish(link, tracks, got)
    return got, time.monotonic() - t_read


def _analog_runs(an, acfg, got) -> tuple[list, list]:
    """An analog track's stream -> its gapless runs (start_ns, start_uncertainty_ns, bytes, samples) and the stream
    positions it skipped (each a loss: where, as the next run's start_ns or None)."""
    frame = acfg.slot // 8 * len(acfg.order)
    segs = sorted(got.segments.values(), key=lambda x: x.position)
    runs, skips, pos, at = [], [], got.start or 0, 0
    if got.start:
        skips.append(None)
    for index, skipped in sorted(got.gaps) + [(len(got.data), 0)]:
        n = index - at
        inside = [x for x in segs if pos <= x.position < pos + n]
        samples = n // frame
        if samples and inside:
            runs.append((inside[0].start_ns, inside[0].start_uncertainty_ns, bytes(got.data[at:at + samples * frame]),
                         samples))
        if skipped:
            skips.append(len(runs))
        pos += n + skipped
        at = index
    return runs, skips


def _collect(track, link, req: Request, oc, spool=None):
    """Subscribe, start, collect for req.duration_s (or while req.during runs), stop and collect the rest -> (Received,
    seconds). A loss stops it at once with on_loss "stop"."""
    import time
    track.subscribe(STREAM_MIN_BYTES, STREAM_MAX_DELAY_MS)   # batched: a capture wants bandwidth, not a frame per block
    track.start()
    t_read = time.monotonic()
    got = oc.Received()

    def poll(seconds):                           # stream() renews the lease across calls on the same Received
        track.stream(link, seconds=seconds, into=got)
        if spool is not None:                    # put together as it comes: memory holds a poll's worth, not the stream
            spool.take(got)

    def lost():
        return spool.lost if spool is not None else bool(got.gaps or (got.start or 0) > 0)

    try:
        _drive(req, poll, lost)
    finally:
        track.stop()
    got = track.finish(link, got)
    return got, time.monotonic() - t_read


def _group_stream_result(cap, an, hst, cfg, acfg, req: Request, names, ids, aids, probe, fast, open_s, clock_before,
                         oc, calib, frontends):
    """Logic and analog streamed in one group (capture §4.1, §4.2: each track's pushes to its own fn): the logic put
    together as a stream alone is (its parts and losses), each part then given the analog samples of its time
    (placed by the segments' start_ns); an analog loss is a loss of the capture too."""
    group = oc.CaptureGroup(hst)
    group.bind([cap, an])
    try:
        if getattr(cfg, "stream_buffer", None) is not None:
            probe["stream_buffer"] = {"bytes": cfg.stream_buffer, "tolerable_delay_s": cfg.tolerable_delay_s(None)}
        spool = _Spool(cap, cfg, names, ids, req) if _spools(cfg) else None
        try:
            got, read_s = _collect_group(group, [cap, an], hst.link, req, oc, spool)
        except BaseException:
            if spool is not None:                # nothing kept: logic without its analog is not this capture
                spool.discard()
            raise
    finally:
        group.bind([])
    lg, ag = got[cap.fn], got[an.fn]
    st, ast = cap.status(), an.status()
    if spool is not None:
        spool.give(lg, write_pos=st.write_pos if st.state == oc.STATE["error"] else None)
    drops = oc.CaptureDrops.of(st) if hasattr(oc, "CaptureDrops") else None
    if drops is not None:
        import dataclasses
        probe["drops"] = dataclasses.asdict(drops)
    _note_spill(probe, oc, st)
    received = (spool.received if spool is not None else len(lg.data)) + len(ag.data)
    tail = None
    if st.state != oc.STATE["error"]:
        end = spool.end if spool is not None else (lg.start or 0) + len(lg.data) + sum(n for _, n in lg.gaps)
        if st.write_pos > end:
            tail = st.write_pos - end
    probe["link"] = _link_info(hst, fast, open_s, received, read_s)
    clock = _clock_info(clock_before, _clock(hst))
    if clock:
        probe["clock"] = clock
    probe["generation"] = {k: t.generation for k, t in (("logic", cap), ("analog", an)) if t.generation is not None}
    if calib is not None and calib.factory:
        probe["calibration"] = [{"frontend": fe, "scheme": scheme, "raw": bytes(raw).hex()}
                                for fe, scheme, raw in calib.factory]
    meta = {"probe_channels": {**dict(zip(names, ids)), **dict(zip([n for n, *_ in req.analog], aids))},
            "probe": probe,
            "stream": {"duration_s": req.duration_s, "on_loss": req.on_loss, "frames": lg.frames + ag.frames,
                       "bytes": received, "read_s": round(read_s, 3)}}
    logic = _Streamed(cap, cfg, lg, st, names, ids, req, meta, oc, spool, tail)
    aend = (ag.start or 0) + len(ag.data) + sum(n for _, n in ag.gaps)
    atail = ast.write_pos - aend if ast.state != oc.STATE["error"] and ast.write_pos > aend else None
    return _GroupStreamed(logic, an, acfg, ag, ast, req, aids, calib, frontends, atail, oc)


class _GroupStreamed:
    """A group stream collected: the logic put together (after the session), then each part given its analog."""
    def __init__(self, logic, an, acfg, ag, ast, req, aids, calib, frontends, atail, oc):
        self.logic, self.an, self.acfg, self.ag, self.ast, self.req, self.aids = logic, an, acfg, ag, ast, req, aids
        self.calib, self.frontends, self.atail, self.oc = calib, frontends, atail, oc

    def result(self) -> Result:
        res = self.logic.result()
        tick = Fraction(res.tick_hz)
        arate = Fraction(self.acfg.rate)
        runs, skips = _analog_runs(self.an, self.acfg, self.ag)
        frame = self.acfg.slot // 8 * len(self.acfg.order)
        first_ns = min((p.meta.get("start_ns") for p in res.parts if p.meta.get("start_ns") is not None), default=None)
        for part in res.parts:
            s_ns = part.meta.get("start_ns")
            span = Fraction(max(c.end if hasattr(c, "end") else c.n for c in part.channels), 1) / tick
            best = None                          # the analog run that covers most of this part's time
            if s_ns is not None:
                for r0, unc, data, n in runs:
                    a = max(Fraction(s_ns, 10**9), Fraction(r0, 10**9))
                    b = min(Fraction(s_ns, 10**9) + span, Fraction(r0, 10**9) + n / arate)
                    if b > a and (best is None or b - a > best[0]):
                        best = (b - a, r0, unc, data, n, a, b)
            if best is None:
                part.channels += _analog_chans(self.an, self.acfg, self.req, self.aids, b"", 0, Fraction(0), tick,
                                               self.frontends, self.calib, None, None)
                continue
            _, r0, unc, data, n, a, b = best
            k0 = max(0, -(-((a - Fraction(r0, 10**9)) * arate) // 1))
            k1 = min(n, int((b - Fraction(r0, 10**9)) * arate))
            t0 = (Fraction(r0, 10**9) + k0 / arate - Fraction(s_ns, 10**9)) * tick
            part.channels += _analog_chans(self.an, self.acfg, self.req, self.aids,
                                           data[k0 * frame:k1 * frame], max(0, k1 - k0), t0, tick,
                                           self.frontends, self.calib, unc, None)
        lost = list(res.lost)
        for k in skips:                          # analog losses: after the logic part its run starts in, roughly
            at = len(res.parts) - 1
            if k is not None and k < len(runs) and first_ns is not None:
                r0 = runs[k][0]
                at = max([i for i, p in enumerate(res.parts) if (p.meta.get("start_ns") or 0) <= r0] or [0])
            lost.append({"after_part": -1 if k is None else at, "reason": "analog: the probe dropped a segment (no "
                         "room to send)"})
        _host_split(res.meta, lost)
        if self.ast.state == self.oc.STATE["error"]:
            lost.append({"after_part": len(res.parts) - 1, "stopped": True,
                         "reason": f"analog: the probe stopped in error ({self.ast.error_name})"})
        if self.atail:
            lost.append({"after_part": len(res.parts) - 1, "stopped": True,
                         "reason": f"analog: the stream's last {self.atail} bytes did not arrive after the stop"})
        return Result(res.tick_hz, res.parts[0].channels, res.meta, res.parts, lost, res.layout, res.temp_dir)


def _analog_stream_result(an, hst, acfg, req: Request, aids, probe, fast, open_s, clock_before, oc, calib,
                          frontends) -> Result:
    """An analog track alone, streamed (capture §2.1 mode 3): its frames of values joined per gapless stretch, a part
    each on one timeline (tick: the analog rate), placed by the segments' start_ns; a skipped position is a loss."""
    if getattr(acfg, "stream_buffer", None) is not None:
        probe["stream_buffer"] = {"bytes": acfg.stream_buffer, "tolerable_delay_s": acfg.tolerable_delay_s(None)}
    got, read_s = _collect(an, hst.link, req, oc)
    st = an.status()
    drops = oc.CaptureDrops.of(st) if hasattr(oc, "CaptureDrops") else None
    if drops is not None:
        import dataclasses
        probe["drops"] = dataclasses.asdict(drops)
    _note_spill(probe, oc, st)
    tail = None
    end = (got.start or 0) + len(got.data) + sum(n for _, n in got.gaps)
    if st.state != oc.STATE["error"] and st.write_pos > end:
        tail = st.write_pos - end
    probe["link"] = _link_info(hst, fast, open_s, len(got.data), read_s)
    clock = _clock_info(clock_before, _clock(hst))
    if clock:
        probe["clock"] = clock
    if an.generation is not None:
        probe["generation"] = {"analog": an.generation}
    if calib is not None and calib.factory:
        probe["calibration"] = [{"frontend": fe, "scheme": scheme, "raw": bytes(raw).hex()}
                                for fe, scheme, raw in calib.factory]
    names = [n for n, *_ in req.analog]
    meta = {"probe_channels": dict(zip(names, aids)), "probe": probe,
            "stream": {"duration_s": req.duration_s, "on_loss": req.on_loss, "frames": got.frames,
                       "bytes": len(got.data), "read_s": round(read_s, 3)}}

    def build():
        if not got.data or not got.segments:
            raise RuntimeError("the stream brought no data" + (" (the probe dropped it all)" if got.gaps else ""))
        frame = acfg.slot // 8 * len(acfg.order)
        rate = Fraction(acfg.rate)
        segs = sorted(got.segments.values(), key=lambda x: x.position)
        first_ns = segs[0].start_ns
        parts, lost, pos, at = [], [], got.start, 0
        if got.start != 0:
            if req.on_loss == "stop":
                raise RuntimeError(f"the probe dropped the stream's first {got.start} bytes before any arrived")
            lost.append({"after_part": -1, "reason": f"the probe dropped the first {got.start} bytes (no room to send)"})
        for r, (index, skipped) in enumerate(sorted(got.gaps) + [(len(got.data), 0)]):
            n = index - at
            if r and req.on_loss == "stop":
                lost[-1]["stopped"] = True
                break
            inside = [x for x in segs if pos <= x.position < pos + n] or [None]
            samples = n // frame
            if samples:
                x = inside[0]
                chans = _analog_chans(an, acfg, req, aids, bytes(got.data[at:at + samples * frame]), samples,
                                      Fraction(0), rate, frontends, calib,
                                      x.start_uncertainty_ns if x else None, None)
                tick0 = round(Fraction(x.start_ns - first_ns, 10**9) * rate) if x else \
                    (parts[-1].tick0 + parts[-1].channels[0].n if parts else 0)
                parts.append(Part(chans, _seg_meta(x) if x else {}, tick0, samples))
            if skipped:
                lost.append({"after_part": len(parts) - 1, "reason": "the probe dropped a segment (no room to send)"})
            pos += n + skipped
            at = index
        if not parts:
            raise RuntimeError("the stream brought no whole sample")
        return parts, lost

    return _Streamed(an, acfg, got, st, names, aids, req, meta, oc, None, tail, build)


def _stream_result(cap, hst, cfg, req: Request, names, ids, probe, fast, open_s, clock_before, oc,
                   failed: list | None = None) -> Result:
    """A stream (capture §2.1 mode 3): subscribe, start, collect for req.duration_s, stop and collect the rest. A loss
    (a skipped position: the probe dropped a segment it had no room to send) stops it at once with on_loss "stop"
    (the default), else it goes on; either way the capture is incomplete, a failure (parts and losses)."""
    import time
    link = hst.link
    if getattr(cfg, "stream_buffer", None) is not None:   # how long this host may pause (§3.3), before it starts
        probe["stream_buffer"] = {"bytes": cfg.stream_buffer, "tolerable_delay_s": cfg.tolerable_delay_s()}
    if getattr(cfg, "data_rate", None):                   # what the setting sends (§3.3): the host's margin to judge
        probe["data_rate"] = cfg.data_rate
    from . import host as oh
    spool = _Spool(cap, cfg, names, ids, req) if _spools(cfg) else None
    t_read = time.monotonic()
    try:
        got, read_s = _collect(cap, link, req, oc, spool)
    except (ConnectionError, TimeoutError, oh.OepError) as e:
        if spool is None:                        # put together at the end, in memory: nothing kept to give
            raise
        if failed is not None:                   # the session's cleanup may fail too: the stream's failure is the news
            failed.append(e)
        spool.end_input()
        probe["link"] = _link_info(hst, fast, open_s, spool.received, time.monotonic() - t_read)
        meta = {"probe_channels": dict(zip(names, ids)), "probe": probe,
                "stream": {"duration_s": req.duration_s, "on_loss": req.on_loss, "bytes": spool.received,
                           "failed": f"{type(e).__name__}: {e}"}}
        return _FailedStream(cfg, spool, meta, e)
    except BaseException:
        if spool is not None:
            spool.discard()
        raise
    st = cap.status()
    if spool is not None:                        # handed over now; waited for once the session is closed (the worker
        spool.give(got, write_pos=st.write_pos if st.state == oc.STATE["error"] else None)   # may be behind)
    drops = oc.CaptureDrops.of(st) if hasattr(oc, "CaptureDrops") else None   # the reference firmware's own
    if drops is not None:
        import dataclasses
        probe["drops"] = dataclasses.asdict(drops)
    _note_spill(probe, oc, st)
    received = spool.received if spool is not None else len(got.data)
    tail = None
    if st.state != oc.STATE["error"]:            # stopped: every byte up to write_pos should have come (§2.1 rule 2)
        end = spool.end if spool is not None else (got.start or 0) + len(got.data) + sum(n for _, n in got.gaps)
        if st.write_pos > end:
            tail = st.write_pos - end
    probe["link"] = _link_info(hst, fast, open_s, received, read_s)
    clock = _clock_info(clock_before, _clock(hst))
    if clock:
        probe["clock"] = clock
    if cap.generation is not None:
        probe["generation"] = {"logic": cap.generation}
    meta = {"probe_channels": dict(zip(names, ids)), "probe": probe,
            "stream": {"duration_s": req.duration_s, "on_loss": req.on_loss, "frames": got.frames,
                       "bytes": received, "read_s": round(read_s, 3)}}
    return _Streamed(cap, cfg, got, st, names, ids, req, meta, oc, spool, tail)


class _FailedStream:
    """A stream whose link failed half way (a request unanswered, the session gone): what was put together up to there,
    with the failure as its last loss (stopped) - the parts are kept, not left half written in the spool. Nothing kept:
    the spool removed and the failure raised as it was."""
    def __init__(self, cfg, spool, meta, error):
        self.cfg, self.spool, self.meta, self.error = cfg, spool, meta, error

    def result(self) -> Result:
        try:
            self.spool.finish()
        except Exception:                        # noqa: BLE001 - the link's failure is the news
            self.spool.discard()
            raise self.error
        parts, lost = self.spool.parts, self.spool.done_lost
        if not parts:
            self.spool.discard()
            raise self.error
        lost.append({"after_part": len(parts) - 1, "stopped": True,
                     "reason": f"the link failed: {type(self.error).__name__}: {self.error}"})
        return Result(Fraction(self.cfg.rate), parts[0].channels, self.meta, parts, lost, "timeline", self.spool.dir)


class _Streamed:
    """A stream collected, to be put together once the session is closed (decoding takes time; the lease does not
    wait for it). cap.blocks only reads the configure answer kept in the client."""
    def __init__(self, cap, cfg, got, st, names, ids, req, meta, oc, spool=None, tail=None, build=None):
        self.cap, self.cfg, self.got, self.st, self.names, self.ids, self.req, self.meta, self.oc = (
            cap, cfg, got, st, names, ids, req, meta, oc)
        self.spool, self.tail, self.build = spool, tail, build

    def result(self) -> Result:
        if self.spool is not None:
            self.spool.finish()                  # after the session closed: the lease does not wait for it
            parts, lost = self.spool.parts, self.spool.done_lost
            if not parts:
                raise RuntimeError("the stream brought no data" + (" (the probe dropped it all)" if lost else ""))
        elif self.build is not None:             # an analog stream: its own parts
            parts, lost = self.build()
        else:
            parts, lost = _stream_parts(self.cap, self.cfg, self.got, self.names, self.ids, self.req)
        _host_split(self.meta, lost)
        st = self.st
        why = _drops_line(self.meta["probe"].get("drops"))
        if st.state == self.oc.STATE["error"]:
            lost.append({"after_part": len(parts) - 1, "reason": f"the probe stopped in error ({st.error_name})",
                         "stopped": True})
        elif st.dropped and not lost:
            lost.append({"after_part": len(parts) - 1, "reason": "the probe dropped data (status flags bit 0)"})
        if self.tail:                            # the end did not come before finish() gave up: a loss too
            lost.append({"after_part": len(parts) - 1, "stopped": True,
                         "reason": f"the stream's last {self.tail} bytes did not arrive after the stop"})
        if why and lost:                         # where the probe says the data went (its own diagnostics; the
            lost[-1]["reason"] += f" - the probe's counts since start: {why}"    # counters are totals: said once)
        return Result(Fraction(self.cfg.rate), parts[0].channels, self.meta, parts, lost, "timeline",
                      self.spool.dir if self.spool is not None else None)


def _spools(cfg) -> bool:
    """Whether a stream is put together on disk as it comes (_Spool): format 0 with whole bytes a sample, and format
    1 (segment by segment). Format 0 with a sample across bytes is put together at the end, in memory."""
    return bool(getattr(cfg, "reduced", None) or getattr(cfg, "raw_roles", None)) or cfg.width % 8 == 0


class _Spool:
    """A stream put together while it comes (parts and losses parts on a timeline): after each poll the bytes
    that arrived are taken out of the client's Received (its start moved on, so it goes on counting positions), the
    channels' bits appended to files by the output and the events kept; a skipped position ends the part (a loss)
    and the next part starts where the bytes do again. The worker's queue holds QUEUE_MAX bytes at most: past it what
    arrives is dropped here, a loss at its positions ("this host fell behind") - a stream faster than this host fills no
    memory (a P4X at 40 MB/s queued gigabytes until the process was killed, 2026-11-17), and the caller's thread never
    waits for the worker: it goes on reading the link, so the answers (the lease, the stop) are not held behind the
    stream (the caller waiting here let them queue behind 0.6 - 1.3 GB and the session ended, wireskein 2026-11-25)."""

    QUEUE_MAX = 256 * 1024 * 1024

    def __init__(self, cap, cfg, names, ids, req: Request):
        self.cap, self.cfg, self.names, self.ids, self.req = cap, cfg, names, ids, req
        self.temp = _TempDir(req.spool_dir)
        self.dir = self.temp.path
        self.blocks = bool(getattr(cfg, "reduced", None) or getattr(cfg, "raw_roles", None))
        self.ds = [d for _, d in getattr(cfg, "reduced", {}).values()]
        self.rate_hz = Fraction(cfg.rate)
        self.parts, self.lost = [], []
        self.pending = bytearray()      # bytes from position `at` not put together yet (a gapless stretch)
        self.at = None                  # stream position of pending[0]
        self.bytes = 0
        self.received = 0               # bytes handed over (the caller's count; `bytes` is the worker's)
        self.end = 0                    # the stream position just past what arrived
        self.segs = {}                  # segment position -> SegmentInfo (the latest)
        self.first_ns = None
        self.cur = None                 # the part being put together: dict (tick0, meta, samples, files, events, ...)
        self.stopped = False
        import queue
        import threading
        self._queue, self._error = queue.Queue(), None
        self._queued, self._room = 0, threading.Condition()   # bytes in the queue (the worker takes them off)
        self._host_gaps = set()         # stream positions where take() dropped what arrived (the queue was full)
        self._deferred = []             # format 0: (samples file, the channels' files, samples) to make at the end
        self._worker = threading.Thread(target=self._drain, name="oep-acquire-spool", daemon=True)
        self._worker.start()

    # -- taking what arrived (the caller's thread: no copy; it waits only while the worker's queue is full) --
    def give(self, got, write_pos: int | None = None) -> None:
        """The last of the stream: handed over with the end mark, not waited for (finish() waits)."""
        self.take(got)
        self._queue.put(("final", write_pos))
        self._given = True

    def finish(self) -> None:
        """Wait for the worker to put everything together (its error raised here)."""
        self._worker.join()
        if self._error is not None:
            raise self._error

    def end_input(self) -> None:
        """No more comes (the link failed): the worker puts together what it has and ends."""
        if not self._given:
            self._queue.put(("final", None))
            self._given = True

    def discard(self) -> None:
        """Nothing is kept: the worker ended and the spool's directory removed."""
        self.end_input()
        self._worker.join()
        self.temp.remove()

    _given = False

    def take(self, got, final: bool = False, write_pos: int | None = None) -> None:
        """Hand what arrived to the worker: the client's buffers are swapped for empty ones (no copy) and its start
        moved on, so it goes on counting positions. final: wait for the worker to finish (its error raised here)."""
        segs, got.segments = got.segments, {}
        data, gaps, start = got.data, sorted(got.gaps), got.start
        if start is not None:
            got.data, got.gaps = bytearray(), []
            got.start = start + len(data) + sum(n for _, n in gaps)
            self.received += len(data)
            self.end = got.start                 # the position just past what arrived
        with self._room:
            full = self._queued > self.QUEUE_MAX
            if not full:
                self._queued += len(data)
        if full and start is not None and data:  # dropped: the next bytes' position shows the loss
            self._host_gaps.add(start)
            data, gaps, start = b"", [], None
        self._queue.put((segs, start, data, gaps))
        if final:
            self._queue.put(("final", write_pos))
            self._worker.join()
            if self._error is not None:
                raise self._error

    def _drain(self) -> None:
        try:
            while True:
                item = self._queue.get()
                if item[0] == "final":
                    self._work(True, item[1])
                    self._close()
                    self._convert()
                    return
                segs, start, data, gaps = item
                self.segs.update(segs)
                if start is not None and data:
                    pos, i = start, 0
                    for index, skipped in gaps + [(len(data), 0)]:
                        self._run(pos, memoryview(data)[i:index])
                        pos += index - i + skipped
                        i = index
                self._work(False, None)
                with self._room:
                    self._queued -= len(data)
                    self._room.notify_all()
        except BaseException as e:               # noqa: BLE001 - raised in the caller's thread at the end
            self._error = e

    def _run(self, p0: int, data: bytes) -> None:
        if self.stopped or not data:
            return
        self.bytes += len(data)
        if self.at is None and not self.parts and self.cur is None:
            if p0 != 0:                          # positions count from the generation's start: the first is gone
                if self.req.on_loss == "stop":
                    raise RuntimeError(f"the probe dropped the stream's first {p0} bytes before any arrived: nothing "
                                       f"to keep (a lower --rate or fewer channels, or --on-loss continue)")
                self.lost.append({"after_part": -1, "reason": f"the probe dropped the first {p0} bytes (no room to send)"})
            self.at = p0
        elif p0 != self.at + len(self.pending):  # a skipped position: the probe dropped a segment, or take() did
            behind = self.at + len(self.pending) in self._host_gaps
            self._work(True, None)
            self._close()
            stop = self.req.on_loss == "stop"
            self.lost.append({"after_part": len(self.parts) - 1,
                              "reason": "this host fell behind (its queue to put the stream together was full)"
                              if behind else "the probe dropped a segment (no room to send)", "_next": p0,
                              **({"stopped": True} if stop else {})})
            if stop:
                self.stopped = True
                return
            self.at, self.pending = p0, bytearray()
        self.pending += data

    # -- putting together --
    def _work(self, final: bool, write_pos: int | None) -> None:
        if self.at is None or not self.pending:
            return
        if self.blocks:
            self._segments(final, write_pos)
        else:
            self._samples(final, write_pos)

    def _samples(self, final: bool, write_pos: int | None) -> None:
        b = self.cfg.width // 8
        n = len(self.pending) // b
        if write_pos is not None:                # an error stop: nothing at or past write_pos is data (§2.2)
            n = min(n, max(0, (write_pos - self.at) // b))
        if not final:
            n = n // 8 * 8                       # whole bytes of bits; the rest waits for the next poll
        if not n:
            return
        self._open(self.at)
        self.cur["raw"].write(memoryview(self.pending)[:n * b])   # as they came: the channels once the stream is in
        self.cur["samples"] += n
        del self.pending[:n * b]
        self.at += n * b
        for q in [q for q in self.segs if q < self.at and q != self.cur.get("first", self.at)]:
            del self.segs[q]                     # put together: only a part's start needs its record
        if final:
            self.pending = bytearray()

    def _segments(self, final: bool, write_pos: int | None) -> None:
        end = self.at + len(self.pending)
        starts = sorted(p for p in self.segs if self.at <= p < end)
        ready = []
        for k, p in enumerate(starts):
            nxt = starts[k + 1] if k + 1 < len(starts) else (end if final else None)
            if nxt is None or (write_pos is not None and p >= write_pos):
                break
            ready.append((p, nxt))
        L = self.cfg.block
        k = 0
        while k < len(ready):                    # segments of whole blocks run on: their blocks read in one go
            j = k
            while j + 1 < len(ready) and self.segs[ready[j][0]].samples % L == 0:
                j += 1
            p, nxt = ready[k][0], ready[j][1]
            x = self.segs[p]
            samples = sum(self.segs.pop(q).samples for q, _ in ready[k:j + 1])
            if self.cur is not None and any(self.cur["samples"] % d for d in self.ds):
                self._close(follows=True)      # a grid restart (format 1) is not a loss: the next part follows on
            self._open(p, x)
            data = bytes(self.pending[p - self.at:nxt - self.at])
            cols = _segment_columns(self.cap, data, samples, len(self.names), self.cfg)
            for c, (col, f, red) in enumerate(zip(cols, self.cur["files"], self.cur["events"])):
                if isinstance(col, bytes):           # joined bit by bit: a segment need not end on a whole byte
                    self.cur["carry"][c] = _write_bits(f, self.cur["carry"][c], col, samples)
                else:                                # a reduced channel's values, joined bit by bit the same way
                    b = 2 if _reduction_name(col.kind) == "change_latch" else 1
                    self.cur["carry"][c] = _write_bits(f, self.cur["carry"][c], col.data, col.n * b)
                    if red[0] is None:
                        red[0] = col.start_level     # the part's start: its first segment's (§1.3)
                    red[1] += col.n
                    red[2] = (col.kind, col.d)
            self.cur["samples"] += samples
            del self.pending[:nxt - self.at]
            self.at = nxt
            k = j + 1
        if final:
            self.pending = bytearray()

    def _open(self, position: int, seg=None) -> None:
        if self.cur is not None:
            return
        import os
        seg = seg or self.segs.get(position)
        if self.first_ns is None and seg is not None:
            self.first_ns = seg.start_ns
        if self.parts and self.parts[-1] is not None and getattr(self, "_follows", False):
            tick0 = self.parts[-1].tick0 + self._last_samples
        elif seg is not None and self.first_ns is not None:
            tick0 = round(Fraction(seg.start_ns - self.first_ns, 10**9) * self.rate_hz)
        else:                                    # format 0 without the segment's record: from the bytes
            tick0 = (self.parts[-1].tick0 + self._last_samples if self.parts else 0) + \
                (position - (self._last_end or 0)) * 8 // self.cfg.width
        k = len(self.parts)
        bits = [os.path.join(self.dir, f"p{k}-{j}.bits") for j in range(len(self.names))]
        # format 0: one file of the samples as they came (the channels' files made once the stream is in, _convert);
        # format 1: each channel's file as its blocks come
        raw = None if self.blocks else open(os.path.join(self.dir, f"p{k}.raw"), "wb")
        self.cur = {"tick0": tick0, "meta": _seg_meta(seg) if seg is not None else {}, "samples": 0,
                    "files": [open(f, "wb") for f in bits] if self.blocks else None, "bits": bits, "raw": raw,
                    "events": [[None, 0, None] for _ in self.names], "carry": [None] * len(self.names)}
        self._follows = False

    _last_samples, _last_end, _follows = 0, None, False

    def _close(self, follows: bool = False) -> None:
        if self.cur is None:
            return
        import os
        cur, n = self.cur, self.cur["samples"]
        chans = []
        if cur["raw"] is not None:                   # format 0: the channels' files are made by _convert
            cur["raw"].close()
            if n:
                self._deferred.append((cur["raw"].name, cur["bits"], n))
            else:
                os.unlink(cur["raw"].name)
            for f in cur["bits"]:                    # their size now (the bits written over it by _convert)
                with open(f, "wb") as out:
                    out.truncate((n + 7) // 8)
            chans = [Bits(name, OnDisk(f, self.temp), n, 1, 0, {"pin": ch})
                     for name, ch, f in zip(self.names, self.ids, cur["bits"])]
        for role, (name, ch, f, red) in enumerate(zip(self.names, self.ids, cur["files"] or (), cur["events"])):
            _flush_bits(f, cur["carry"][role])
            f.close()
            if red[2] is not None:                   # reduced: sample as bits at D, the others as Reduced
                kind, d = red[2]
                mode = _reduction_name(kind)
                b = 2 if mode == "change_latch" else 1
                os.truncate(f.name, (red[1] * b + 7) // 8)
                if mode == "sample":
                    chans.append(Bits(name, OnDisk(f.name, self.temp), red[1], d, 0, {"pin": ch}))
                else:
                    data = Path(f.name).read_bytes()
                    os.unlink(f.name)
                    chans.append(Reduced(name, mode, data, red[1], d, 0, red[0] or 0, {"pin": ch}))
            else:
                os.truncate(f.name, (n + 7) // 8)
                chans.append(Bits(name, OnDisk(f.name, self.temp), n, 1, 0, {"pin": ch}))
        if n:
            self.parts.append(Part(chans, dict(cur["meta"]), int(cur["tick0"]), n))
        self._last_samples, self._last_end = n, self.at
        self.cur = None
        self._follows = follows
        for x in self.lost:                      # how long the loss before this part was, when the times say
            if x.get("_next") is not None and x["after_part"] == len(self.parts) - 2 and len(self.parts) >= 2:
                gap = self.parts[-1].tick0 - self.parts[-2].tick0 - self.parts[-2].channels[0].end
                if gap > 0:
                    x["ticks"] = int(gap)
                x.pop("_next")

    CONVERT_AT_ONCE = 1 << 23   # bytes of samples read at a time when the channels are made

    def _convert(self) -> None:
        """The stream is in: each part's samples, kept as they came, become its channels' files. Done after the
        stream, not while it runs: beside the link's reading, even the fast bit planes fell behind at 200 MB/s."""
        import os
        if not self._deferred:                   # format 1: its files made as it came
            return
        b = self.cfg.width // 8
        step = self.CONVERT_AT_ONCE // (8 * b) * (8 * b)
        for raw, bits, n in self._deferred:
            outs = [open(f, "r+b") for f in bits]
            with open(raw, "rb") as src:
                while chunk := src.read(step):
                    for c, f in zip(_samples_at_once(chunk, self.names, self.ids, self.cfg, len(chunk) // b), outs):
                        f.write(c.bits)
            for f in outs:
                f.close()
            os.unlink(raw)
        self._deferred = []

    @property
    def done_lost(self):
        return [{k: v for k, v in x.items() if k != "_next"} for x in self.lost]


DROP_COUNTS = ("no_stage_bytes", "unqueued_bytes", "dma_overruns", "queue_overflows")


def _note_spill(probe: dict, oc, st) -> None:
    """The reference firmware's spill diagnostics (capture.CaptureSpill) into meta["probe"]["spill"], with the harvest's
    longest pass in microseconds: what to look at when a stream reports dma_overruns."""
    spill = oc.CaptureSpill.of(st) if hasattr(oc, "CaptureSpill") else None
    if spill is not None:
        import dataclasses
        probe["spill"] = dataclasses.asdict(spill) | {"harvest_gap_max_us": spill.harvest_gap_max_us}


def _host_split(meta: dict, lost: list) -> None:
    """Losses read as the probe's (a skipped position) while this host's USB reader dropped data frames too
    (usb_stream._Split: past its backlog, so the answers never wait behind data): a skipped position is either's, so
    those losses say both."""
    s = ((meta.get("probe") or {}).get("link") or {}).get("stream") or {}
    n = s.get("split_dropped_frames")
    if not n:
        return
    note = (f" - or this host's: its USB reader dropped {n} data frames ({s.get('split_dropped_bytes', 0)} bytes) it "
            f"could not pass on in time")
    for x in lost:
        if "no room to send" in x.get("reason", "") and note not in x["reason"]:
            x["reason"] += note


def _drops_line(drops: dict | None) -> str:
    """The reference firmware's capture-drops counters that are not 0, in one line."""
    if not drops:
        return ""
    return ", ".join(f"{k} {drops[k]}" for k in DROP_COUNTS if drops.get(k))


def _stream_parts(cap, cfg, got, names, ids, req: Request) -> tuple[list, list]:
    """What a stream collected -> parts on one timeline and the losses (parts and losses). Segments run in
    order; a skipped position is a loss, and a part ends there (with on_loss "stop", the capture too). Each segment
    is read as a one-shot one is and joined to the part; tick0 within a part is exact (samples), across a loss from
    the segments' start_ns. A format 1 segment whose samples are not a multiple of every D starts a new part
    without a loss (the next segment's ticks restart, capture §1.3)."""
    import numpy as np
    if not got.data or not got.segments:
        raise RuntimeError("the stream brought no data" + (" (the probe dropped it all)" if got.gaps else ""))
    runs, pos, at = [], got.start, 0            # (stream position, data index, length) of each gapless stretch
    marks = sorted(got.gaps) + [(len(got.data), 0)]
    for index, skipped in marks:
        runs.append((pos, at, index - at))
        pos += index - at + skipped
        at = index
    segs = sorted(got.segments.values(), key=lambda x: x.position)
    rate = Fraction(cfg.rate)
    first_ns = segs[0].start_ns
    ds = [d for _, d in getattr(cfg, "reduced", {}).values()]
    blocks = bool(getattr(cfg, "reduced", None) or getattr(cfg, "raw_roles", None))
    parts, lost = [], []
    if got.start != 0:                           # positions count from the generation's start: the first is gone
        if req.on_loss == "stop":
            raise RuntimeError(f"the probe dropped the stream's first {got.start} bytes before any arrived: nothing "
                               f"to keep (a lower --rate or fewer channels, or --on-loss continue)")
        lost.append({"after_part": -1, "reason": f"the probe dropped the first {got.start} bytes (no room to send)"})
    for r, (p0, i0, n) in enumerate(runs):
        if r and req.on_loss == "stop":
            lost.append({"after_part": len(parts) - 1, "reason": "the probe dropped a segment (no room to send)",
                         "stopped": True})
            break
        if r:
            lost.append({"after_part": len(parts) - 1, "reason": "the probe dropped a segment (no room to send)"})
        inside = [x for x in segs if p0 <= x.position < p0 + n]
        run = memoryview(got.data)[i0:i0 + n]   # no copy: a 30 s stream at 40 MB/s is 1.2 GB
        if not blocks and cfg.width % 8 == 0:    # format 0, whole bytes a sample: the stretch at once (no padding)
            samples = min(sum(x.samples for x in inside), len(run) * 8 // cfg.width)
            parts.append(_part(_samples_at_once(run, names, ids, cfg, samples), _seg_meta(inside[0]), samples,
                               round(Fraction(inside[0].start_ns - first_ns, 10**9) * rate)))
            continue
        acc, acc_samples, acc_meta, tick0 = None, 0, None, None
        for k, x in enumerate(inside):
            end_ = inside[k + 1].position if k + 1 < len(inside) else p0 + n
            data = bytes(run[x.position - p0:end_ - p0])
            samples = x.samples
            if not blocks:
                samples = min(samples, len(data) * 8 // cfg.width)
                chans = from_interleaved(data, names, cfg.width, cfg.positions, samples)
            else:
                chans = _from_blocks(cap, data, names, samples, cfg)
            restart = acc is not None and any(acc_samples % d for d in ds)
            if acc is None or restart:           # a grid restart (format 1) is not a loss: the next part follows on
                if acc is not None:
                    parts.append(_part(_built(acc, acc_samples, ids), acc_meta, acc_samples, tick0))
                    tick0 += acc_samples
                else:
                    tick0 = round(Fraction(x.start_ns - first_ns, 10**9) * rate)
                acc, acc_samples, acc_meta = [_Acc(c) for c in chans], 0, _seg_meta(x)
            for a_, c in zip(acc, chans):
                a_.add(c, acc_samples)
            acc_samples += samples
        if acc is not None:
            parts.append(_part(_built(acc, acc_samples, ids), acc_meta, acc_samples, tick0))
    for x in lost:                               # how long, when the segments' times say
        k = x["after_part"]
        if 0 <= k < len(parts) - 1:
            gap = parts[k + 1].tick0 - parts[k].tick0 - parts[k].channels[0].end
            if gap > 0:
                x["ticks"] = int(gap)
    return parts, lost


def _part(chans, meta, samples, tick0):
    return Part(chans, dict(meta), int(tick0), samples)


def _seg_meta(x) -> dict:
    return {"start_ns": x.start_ns, "start_uncertainty_ns": x.start_uncertainty_ns}


WORDS_AT_ONCE = 1 << 15   # 64-bit words of samples worked on at a time (256 KiB: stays in the cache)


def _bit_planes(run, b: int, positions, samples: int) -> list:
    """Format 0 with `b` whole bytes a sample (little-endian), `samples` a multiple of 8: for each bit position, that
    bit of every sample packed 8 a byte (sample i at bit i % 8 of byte i // 8) - numpy arrays. Each byte column is
    taken 8 samples a 64-bit word and the word's 8 x 8 bits transposed in place (three delta swaps), so a byte of the
    result is one bit position of 8 samples; a cache-sized run of words at a time."""
    import numpy as np
    n = samples // 8
    a = np.frombuffer(run, np.uint8, samples * b).reshape(samples, b)
    out = {p: np.empty(n, np.uint8) for p in positions}
    x, t = np.empty(WORDS_AT_ONCE, np.uint64), np.empty(WORDS_AT_ONCE, np.uint64)
    for col in sorted({p // 8 for p in positions}):
        want = [p for p in positions if p // 8 == col]
        for at in range(0, n, WORDS_AT_ONCE):
            k = min(WORDS_AT_ONCE, n - at)
            xs, ts = x[:k], t[:k]
            xs.view(np.uint8)[:] = a[at * 8:(at + k) * 8, col]
            for m, s in _transpose_steps():
                np.right_shift(xs, s, out=ts)
                np.bitwise_xor(ts, xs, out=ts)
                np.bitwise_and(ts, m, out=ts)
                np.bitwise_xor(xs, ts, out=xs)
                np.left_shift(ts, s, out=ts)
                np.bitwise_xor(xs, ts, out=xs)
            rows = xs.view(np.uint8).reshape(k, 8).T     # row j: bit j of each word's 8 samples
            for p in want:
                out[p][at:at + k] = rows[p % 8]
    return [out[p] for p in positions]


@functools.cache
def _transpose_steps():
    """The 8 x 8 bit transpose's three delta swaps: (mask, shift)."""
    import numpy as np
    return tuple((np.uint64(m), np.uint64(s)) for m, s in ((0x00AA00AA00AA00AA, 7), (0x0000CCCC0000CCCC, 14),
                                                             (0x00000000F0F0F0F0, 28)))


def _samples_at_once(run, names, ids, cfg, samples: int) -> list:
    """Format 0 with whole bytes a sample: channel k is bit pos[k] of each little-endian sample (_bit_planes; the last
    few samples, past a multiple of 8, packed on their own)."""
    import numpy as np
    b = cfg.width // 8
    whole = samples // 8 * 8
    planes = _bit_planes(run, b, list(cfg.positions), whole) if whole else [np.empty(0, np.uint8)] * len(names)
    out = []
    for name, ch, pos, plane in zip(names, ids, cfg.positions, planes):
        bits = plane.tobytes()
        if whole < samples:                      # the last few samples
            tail = np.frombuffer(run, np.uint8, (samples - whole) * b, whole * b).reshape(-1, b)[:, pos // 8]
            bits += np.packbits((tail >> (pos % 8)) & 1, bitorder="little").tobytes()
        out.append(Bits(name, bits, samples, 1, 0, {"pin": ch}))
    return out


def _write_bits(f, carry, col: bytes, samples: int):
    """Append `samples` bits of `col` (sample i at bit i % 8 of byte i // 8) to file `f` after the `carry` bits not
    yet written (None: none): whole bytes go to the file, the bits left over (fewer than 8) come back as the carry."""
    if carry is None and samples % 8 == 0:
        f.write(col[:samples // 8])
        return None
    import numpy as np
    bits = np.unpackbits(np.frombuffer(col, np.uint8, (samples + 7) // 8), bitorder="little")[:samples]
    if carry is not None:
        bits = np.concatenate([carry, bits])
    whole = len(bits) // 8 * 8
    f.write(np.packbits(bits[:whole], bitorder="little").tobytes())
    return bits[whole:] if whole < len(bits) else None


def _flush_bits(f, carry) -> None:
    """The last carry of _write_bits: its bits in one byte, the rest 0."""
    if carry is not None and len(carry):
        import numpy as np
        f.write(np.packbits(carry, bitorder="little").tobytes())


def _join_bits(pieces) -> bytes:
    """Pieces (bits, n) joined bit by bit: n need not be a multiple of 8."""
    if all(n % 8 == 0 for _, n in pieces[:-1]):
        return b"".join(b[:(n + 7) // 8] for b, n in pieces)
    import numpy as np
    return np.packbits(np.concatenate([np.unpackbits(np.frombuffer(b, np.uint8, (n + 7) // 8), bitorder="little")[:n]
                                       for b, n in pieces]), bitorder="little").tobytes()


class _Acc:
    """One channel of a part being joined from its segments, bit by bit (a segment need not end on a whole byte): bits
    (at their step) or a reduced channel's values. A reduced part keeps its first segment's start level (§1.3)."""
    def __init__(self, c):
        self.first, self.pieces, self.n = c, [], 0

    def add(self, c, offset: int) -> None:
        b = c.bits if isinstance(c, Reduced) else 1
        self.pieces.append((c.data if isinstance(c, Reduced) else c.bits, c.n * b))
        self.n += c.n


def _built(acc: list, samples: int, ids) -> list:
    out = []
    for a, ch in zip(acc, ids):
        c = a.first
        if isinstance(c, Reduced):
            out.append(Reduced(c.name, c.kind, _join_bits(a.pieces)[:(a.n * c.bits + 7) // 8], a.n, c.step, 0,
                               c.start_level, {"pin": ch}))
        else:
            out.append(Bits(c.name, _join_bits(a.pieces)[:(a.n + 7) // 8], a.n, c.step, 0, {"pin": ch}))
    return out


def _budget(oc, cfg, got: int, samples: int, channels: int) -> dict:
    """meta.probe.data: the bytes the probe sent for the segment, what §1.3 makes of it (fixed by the setting), and
    what format 0 would have taken (1 bit a channel a sample, at least)."""
    from oep_client import capture_blocks
    return {"format": int(cfg.format), "block": cfg.block, "bytes": got,
            "expected_bytes": capture_blocks.segment_bytes(samples, len(cfg.raw_roles), cfg.reduced, cfg.block, cfg.width),
            "format0_bytes": -(-samples * channels // 8)}


def _segment(track):
    segments = track.segments()
    if not segments:
        raise RuntimeError("the probe finished without a segment")
    return segments[0]


def _times(meta: dict, seg) -> None:
    meta["start_ns"] = seg.start_ns
    meta["start_uncertainty_ns"] = seg.start_uncertainty_ns
