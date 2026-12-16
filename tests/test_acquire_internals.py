"""acquire's own steps without a probe: the capture group's trigger caps checked before bind, a trigger that never
comes named in the timeout, a stream's parts cut at a loss (stopped there by default), and the spool fed poll by poll
giving what putting the stream together at the end gives."""
import struct
from types import SimpleNamespace

import pytest

from oep_client import capture as oc
from oep_client.acquire import Request, _check_caps, _host_split, _logic, _Spool, _stream_parts, _waiting, oc_state

LOST = "the probe dropped a segment (no room to send)"


class FakeCap:
    """Stands for LogicCapture in _stream_parts (format 0)."""


def fake_stream(segments, gaps):
    """A Received of format 0 (w 8, one channel at bit 0): segments as (position, samples, start_ns), each sample a
    byte; `gaps` (data index, bytes skipped) as the probe's drops."""
    got = oc.Received()
    got.start = segments[0][0]
    for pos, n, ns in segments:
        got.segments[pos] = oc.SegmentInfo(pos, n, ns, 100)
        got.data += bytes([(pos + k) & 1 for k in range(n)])
    got.gaps = gaps
    return got


def stream_cfg():
    return SimpleNamespace(rate=1_000_000, width=8, positions=[0], event_d={})


def test_a_condition_the_group_does_not_declare_is_refused_before_bind():
    class Group:
        def trigger_caps(self):
            return oc.TriggerCaps(1, 1, 1, False, sum(1 << oc.COND[k] for k in ("level", "edge")), 0, None)

    an = type("T", (), {"fn": 3})()
    source = oc.TriggerSource([oc.Stage([[oc.Cond.above(an, 0, 100)]])])
    req = Request([("A", "GPIO10")], 1_000_000, 100, trigger=("SQ", "high", 1.0), analog=[("SQ", "GPIO16", None)])
    probe = {}
    with pytest.raises(RuntimeError, match=r"cannot start its tracks on SQ:high:1.0V together: its capture group "
                                           r"triggers on level, edge \(trigger_caps"):
        _check_caps(Group(), source, req, "x", probe)
    assert probe["trigger_caps"]["kinds"] == ["level", "edge"]


def test_a_trigger_that_never_comes_is_named():
    class Waiting:
        def status(self):
            return (oc_state("waiting"), 0, 0, 0)

    def never():
        raise TimeoutError("capture did not finish")

    req = Request([("A", "GPIO10")], 1_000_000, 100, trigger=("A", "rise"), timeout_s=2)
    with pytest.raises(TimeoutError, match=r"no trigger \(A:rise\) within 2 s"):
        _waiting(never, Waiting(), req)
    with pytest.raises(TimeoutError, match="did not finish"):          # no trigger asked: the plain timeout
        _waiting(never, Waiting(), Request([("A", "GPIO10")], 1_000_000, 100, timeout_s=2))


def test_stream_parts_split_at_a_loss_and_stop_there_by_default():
    pytest.importorskip("numpy")                   # the acquire extra: streams are put together with numpy
    # segments of 100 samples at 1 MHz (100 us each); the one at position 200 was dropped (a gap of 100 bytes)
    got = fake_stream([(0, 100, 0), (100, 100, 100_000), (300, 100, 300_000)], [(200, 100)])
    req = Request([("A", "GPIO1")], 1_000_000, 0, mode="stream", duration_s=1)
    parts, lost = _stream_parts(FakeCap(), stream_cfg(), got, ["A"], [1], req)
    assert len(parts) == 1 and parts[0].channels[0].n == 200
    assert lost == [{"after_part": 0, "reason": LOST, "stopped": True}]
    req = Request([("A", "GPIO1")], 1_000_000, 0, mode="stream", duration_s=1, on_loss="continue")
    parts, lost = _stream_parts(FakeCap(), stream_cfg(), got, ["A"], [1], req)
    assert [p.tick0 for p in parts] == [0, 300] and [p.channels[0].n for p in parts] == [200, 100]
    assert lost == [{"after_part": 0, "reason": LOST, "ticks": 100}]
    assert parts[1].meta["start_ns"] == 300_000


def test_a_stream_that_lost_its_start_keeps_nothing_by_default():
    pytest.importorskip("numpy")                   # the acquire extra: streams are put together with numpy
    got = fake_stream([(100, 100, 100_000)], [])
    req = Request([("A", "GPIO1")], 1_000_000, 0, mode="stream", duration_s=1)
    with pytest.raises(RuntimeError, match="dropped the stream's first 100 bytes"):
        _stream_parts(FakeCap(), stream_cfg(), got, ["A"], [1], req)
    req = Request([("A", "GPIO1")], 1_000_000, 0, mode="stream", duration_s=1, on_loss="continue")
    parts, lost = _stream_parts(FakeCap(), stream_cfg(), got, ["A"], [1], req)
    assert parts[0].tick0 == 0 and lost[0]["after_part"] == -1


def test_a_spooled_stream_is_the_same_as_one_put_together_at_the_end(tmp_path):
    """_Spool, fed poll by poll (the bytes taken out of Received each time), gives the parts and losses that
    _stream_parts gives from everything at once - and keeps the bits on disk."""
    pytest.importorskip("numpy")                   # the acquire extra: streams are put together with numpy
    segs = [(0, 100, 0), (100, 100, 100_000), (300, 100, 300_000), (400, 60, 400_000)]
    req = Request([("A", "GPIO1")], 1_000_000, 0, mode="stream", duration_s=1, on_loss="continue",
                  spool_dir=str(tmp_path))
    want_parts, want_lost = _stream_parts(FakeCap(), stream_cfg(), fake_stream(segs, [(200, 100)]), ["A"], [1], req)
    full = fake_stream(segs, [(200, 100)])
    spool = _Spool(FakeCap(), stream_cfg(), ["A"], [1], req)
    got = oc.Received()
    for lo, hi in ((0, 37), (37, 150), (150, 260), (260, 360)):   # the bytes, a poll at a time
        if got.start is None:
            got.start = 0
        got.data += full.data[lo:hi]
        got.gaps += [(i - lo + len(got.data) - (hi - lo), n) for i, n in full.gaps if lo <= i < hi]
        got.segments.update(full.segments)
        spool.take(got)
        assert len(got.data) == 0                                  # taken out: memory holds a poll's worth
    spool.take(got, final=True)
    assert [(p.tick0, p.channels[0].n) for p in spool.parts] == [(p.tick0, p.channels[0].n) for p in want_parts]
    assert spool.done_lost == want_lost
    for a, b in zip(spool.parts, want_parts):
        assert a.channels[0].bits[:] == b.channels[0].bits        # the same bits, read back from disk


def test_the_logic_that_declares_the_rate_is_chosen():
    # a CH32H417: fn 1 the GPIO logic (one-shot, up to 250 kHz, channels 0-79), fn 2 its UHSIF (streaming, 6.25-200 MS/s,
    # channels 80-95): a request is taken by the first whose describe declares its mode, rate and lines; none: the first
    from oep_client import catalog
    tags = oc._CAP.tlv["describe"]

    def decl(modes, lo, hi, most, chans):
        out = [(tags["mode"], bytes([oc.ONE_SHOT if k == "oneshot" else oc.STREAMING]) + bytes(8)) for k in modes]
        out += [(tags["rate_range"], struct.pack("<II", lo, hi)), (tags["channels"], bytes([most]))]
        return out + [(catalog.ROLE_CHANNELS, catalog.role_channels(k, chans)[3:]) for k in range(most)]

    found = {1: decl(["oneshot", "stream"], 1, 250_000, 8, range(80)), 2: decl(["stream"], 6_250_000, 200_000_000, 16, range(80, 96))}
    core = SimpleNamespace(find_all=lambda hst, name: [1, 2], describe=lambda hst, fn: found[fn])
    fake = SimpleNamespace(LogicCapture=lambda hst, fn=None: fn, _CAP=oc._CAP, ONE_SHOT=oc.ONE_SHOT,
                           STREAMING=oc.STREAMING, REPEAT=oc.REPEAT)
    LogicCapture = fake.LogicCapture
    LogicCapture.NAME = oc.LogicCapture.NAME

    def pick(rate, ids, mode="stream"):
        return _logic(core, fake, None, Request([(f"D{k}", "x") for k in range(len(ids))], rate, 1, mode=mode,
                                duration_s=1 if mode == "stream" else None), ids)

    assert pick(100_000_000, [80, 81]) == 2
    assert pick(100_000, [3]) == 1
    assert pick(100_000_000, [3]) is None                   # no line of the UHSIF's: the first's configure refuses
    assert pick(10_000_000, [80], mode="oneshot") is None    # the UHSIF streams only


def test_a_loss_says_the_host_too_when_its_usb_reader_dropped_frames():
    lost = [{"after_part": 0, "reason": "the probe dropped a segment (no room to send)"},
            {"after_part": 1, "reason": "the probe stopped in error (x)", "stopped": True}]
    _host_split({"probe": {"link": {"stream": {"split_dropped_frames": 0}}}}, lost)
    assert lost[0]["reason"] == "the probe dropped a segment (no room to send)"
    meta = {"probe": {"link": {"stream": {"split_dropped_frames": 3, "split_dropped_bytes": 49152}}}}
    _host_split(meta, lost)
    _host_split(meta, lost)                                  # said once
    assert lost[0]["reason"].endswith("or this host's: its USB reader dropped 3 data frames (49152 bytes) it could "
                                      "not pass on in time")
    assert lost[1]["reason"] == "the probe stopped in error (x)"
    _host_split({}, lost)                                    # no USB stream's counts: as it is


def test_bit_planes_match_each_bit_taken_out_on_its_own():
    # _samples_at_once's 8 x 8 bit transpose against packing each line's bit plainly: 1-4 bytes a sample, every line or
    # a few out of order, sample counts on and off a multiple of 8, and past one cache-sized run of words
    np = pytest.importorskip("numpy")
    from oep_client import acquire
    rng = np.random.default_rng(1)
    for b in (1, 2, 3, 4):
        for n in (0, 5, 8, 13, 1000, 8 * acquire.WORDS_AT_ONCE + 19):
            raw = rng.integers(0, 256, n * b, dtype=np.uint8).tobytes()
            a = np.frombuffer(raw, np.uint8).reshape(n, b)
            for pos in (list(range(8 * b)), [3], [8 * b - 1, 0, 5]):
                cfg = SimpleNamespace(width=8 * b, positions=pos)
                got = acquire._samples_at_once(raw, [f"c{k}" for k in pos], list(pos), cfg, n)
                want = [np.packbits((a[:, p // 8] >> (p % 8)) & 1, bitorder="little").tobytes() for p in pos]
                assert [c.bits for c in got] == want, (b, n, pos)
