"""oep_client.linktest: traffic patterns over a link, counted; the matrix switches rates with port_speed."""
import re
import subprocess
import sys

import pytest

from oep_client import core, link, linktest


@pytest.fixture
def pty():
    proc = subprocess.Popen([sys.executable, "-m", "oep_client.virtual_bench_serve", "--pty", "--profile", "esp32-v003",
                             "--broken-rate", "230400:1:in"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    yield re.search(r"/dev/pts/\d+", proc.stdout.readline()).group(0)
    proc.stdin.close()
    proc.wait(5)


@pytest.fixture
def pty_probe(pty):
    hst = link.open_host(pty, timeout=1.0)
    core.take(hst, 30000, owner="linktest")
    yield hst
    try:
        hst.end()
    finally:
        hst.link.close()


def test_run_counts_whole_frames(pty_probe):
    cell = linktest.run(pty_probe, "duplex", 2, 38, frames=40)          # 64 - 26: what one source answer carries
    assert cell.frames == 40 and cell.ok == 40 and cell.broken == 0 and cell.lost == 0 and cell.kb_s > 0
    assert "duplex x2" in cell.text() and "0.00 %" in cell.text()


def test_matrix_runs_at_the_speed_in_force_and_at_a_rate(pty_probe):
    results = list(linktest.matrix(pty_probe, rates=[None, 500000, 230400], patterns=["in", "out"], inflight=[1, 8],
                                   sizes=[16, 38, 4096], frames=20))
    now, fast, bad = results
    assert now.rate == 115200 and not now.switched and len(now.cells) == 2 * 1 * 3   # in-flight 8 skipped (max 1)
    assert any(c.error.startswith("over what one source answer carries") for c in now.cells)   # oep-if-link §2
    assert fast.rate == 500000 and fast.switched and fast.actual == 500000 and all(c.ok == 20 for c in fast.cells if not c.error)
    assert bad.rate == 230400 and bad.why == "no confirm at the new rate" and not bad.cells
    assert pty_probe.link.baud == 115200
    pty_probe.confirm()


def short_answers(source_most):
    """A host on a virtual probe whose source answers carry `source_most` bytes, less than its max_frame - 7."""
    from test_port_speed import in_process
    ep, hst, lk = in_process()
    ep.probe.source_most = source_most
    return hst


def test_a_probe_whose_answers_are_shorter_than_max_frame_is_counted_by_what_they_carry():
    """oep-if-link §2: len may be less than asked where the probe's answers are shorter (the P4's); the frames are good, the
    data counted is what came, and a sink frame is as long as max_frame allows."""
    hst = short_answers(200)
    cell, = [c for r in linktest.matrix(hst, patterns=["in"], frames=20) for c in r.cells]
    assert cell.size == core.link_size(hst.limits["max_frame"]) > 200 == cell.source_size
    assert (cell.ok, cell.broken, cell.lost) == (20, 0, 0)
    assert cell.kb_s * 1000 * cell.seconds == pytest.approx(20 * 200) and "answers carry 200 B" in cell.text()
    cell = linktest.run(hst, "duplex", 1, cell.size, frames=20)
    assert cell.ok == 20 and cell.source_size == 200
    assert cell.kb_s * 1000 * cell.seconds == pytest.approx(10 * 200 + 10 * core.link_sink_size(hst.limits["max_frame"]))
    cell = linktest.run(hst, "in", 1, 100, frames=4)
    assert cell.ok == 4 and cell.source_size == 100 and "answers carry" not in cell.text()


def test_source_answers_shorter_than_every_probe_gives_are_broken():
    hst = short_answers(link.SOURCE_LEAST - 1)
    cell = linktest.run(hst, "in", 1, 200, frames=4)
    assert (cell.ok, cell.broken) == (0, 4)


def test_link_speed_sends_whole_sink_frames_to_a_probe_with_short_answers():
    hst = short_answers(200)
    sent = []
    calls = hst.pipeline_calls
    hst.pipeline_calls = lambda items, **kw: (sent.extend(items), calls(items, **kw))[1]
    got = core.link_speed(hst, seconds=0.01)
    assert got["size"] == 200 and got["in_mb_s"] > 0 and got["out_mb_s"] > 0
    assert {len(body) - 2 for _, op, body in sent if op == core.LINK_SINK} == {core.link_sink_size(hst.limits["max_frame"])}


def test_cli_linktest_prints_cells(pty):
    from oep_client.__main__ import main
    import io, contextlib
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert main(["linktest", pty, "--patterns", "in", "--frames", "10", "--sizes", "16"]) == 0
    assert "rate 115200" in out.getvalue() and "in     x1" in out.getvalue()
