"""oep_client.pytest_plugin: the probe's lock name, the port's record, the RP2040 upload (no probe, no
pytest-embedded-arduino-cli: the hooks are called as functions)."""
import json
import warnings

import pytest

from oep_client import pytest_plugin as pp


class Config:
    """The parts of pytest.Config the plugin reads: the ini owner and the lock-name hook."""

    def __init__(self, owner="io.github.example.lib"):
        self.owner = owner
        outer = self

        class Hook:
            @staticmethod
            def pytest_arduino_cli_device_lock_key(config, port):
                return pp.pytest_arduino_cli_device_lock_key(outer, port)
        self.hook = Hook()

    def getini(self, name):
        assert name == pp.OWNER_INI
        return self.owner


@pytest.mark.parametrize("port, key", [
    ("oep://30EDA0E31108/x035c8t6-s3", "probe:30eda0e31108"),
    ("oep://30eda0e31108/rp2040-x035?via=tcp:127.0.0.1:7450", "probe:30eda0e31108"),
    ("oep://30eda0e31108", "probe:30eda0e31108"),
    ("oep://x-1234/a", None),                            # an x- unit_id names no probe (core §7.5)
    ("wchlink://BC5F4B9807F7", None),                    # not this plugin's
    ("/no/such/tty", None),
])
def test_one_lock_name_per_probe(port, key):
    assert pp.pytest_arduino_cli_device_lock_key(None, port) == key


def test_the_env_record_is_used_whole_and_named_by_probe_and_port(monkeypatch):
    monkeypatch.setattr(pp, "_memo_on_probe", lambda unit, port, owner: None)
    monkeypatch.setenv("OEP_PORT_MEMO_30EDA0E31108_X035C8T6_S3", json.dumps({"parts": {"eth": {"to": "lan"}}}))
    assert pp.port_memo_of(Config(), "oep://30eda0e31108/x035c8t6-s3") == {"parts": {"eth": {"to": "lan"}}}
    assert pp.port_memo_of(Config(), "oep://30eda0e31108/x035f8u6-s3") == {}


def test_the_probe_memo_when_no_env(monkeypatch):
    seen = []
    monkeypatch.setattr(pp, "_memo_on_probe", lambda unit, port, owner: seen.append((unit, port, owner)) or {"a": 1})
    assert pp.port_memo_of(Config(), "oep://30EDA0E31108/V208WBU6") == {"a": 1}
    assert seen == [("30eda0e31108", "V208WBU6", "io.github.example.lib")]


def test_no_owner_reads_no_memo(monkeypatch):
    monkeypatch.setattr(pp, "_memo_on_probe", lambda *a: pytest.fail("read without an owner"))
    assert pp.port_memo_of(Config(owner=""), "oep://30eda0e31108/v208wbu6") == {}


def test_env_over_memo_warns_when_they_differ(monkeypatch):
    monkeypatch.setattr(pp, "_memo_on_probe", lambda unit, port, owner: {"parts": {}})
    monkeypatch.setenv("OEP_PORT_MEMO_30EDA0E31108_V208WBU6", '{"parts": {"eth": {"to": "lan"}}}')
    with pytest.warns(UserWarning, match="differs"):
        assert pp.port_memo_of(Config(), "oep://30eda0e31108/v208wbu6") == {"parts": {"eth": {"to": "lan"}}}
    monkeypatch.setattr(pp, "_memo_on_probe", lambda unit, port, owner: {"parts": {"eth": {"to": "lan"}}})
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        pp.port_memo_of(Config(), "oep://30eda0e31108/v208wbu6")


@pytest.mark.parametrize("text, why", [("{", "not JSON"), ("[1]", "not a JSON object")])
def test_a_bad_env_record_stops(monkeypatch, text, why):
    monkeypatch.setenv("OEP_PORT_MEMO_30EDA0E31108_V208WBU6", text)
    with pytest.raises(pytest.UsageError, match=why):
        pp.port_memo_of(Config(), "oep://30eda0e31108/v208wbu6")


def test_a_probe_another_plugin_names_gets_its_env_record(monkeypatch):
    """A WCH-Link (its lock name from -ch32rv) has no memo: its record is the .env one, by its id alone."""
    cfg = Config()
    cfg.hook.pytest_arduino_cli_device_lock_key = lambda config, port: "probe:bc5f4b9807f7"
    monkeypatch.setenv("OEP_PORT_MEMO_BC5F4B9807F7", '{"parts": {"eth": {"to": "lan"}}}')
    assert pp.port_memo_of(cfg, "wchlink://BC5F4B9807F7") == {"parts": {"eth": {"to": "lan"}}}


def test_upload_takes_an_rp2040_on_an_oep_port(monkeypatch, tmp_path):
    written = []
    import oep_client.rp2040_swd as rs
    monkeypatch.setattr(rs, "flash", lambda address, path, log=None: written.append((address, path)))
    sketch = tmp_path / "peer_pico"
    build = tmp_path / "build"
    build.mkdir()
    (build / "peer_pico.ino.elf").write_bytes(b"\x7fELF")
    args = dict(config=None, role="peer:pico", profile="pico", sketch_dir=sketch, build_path=build)
    assert pp.pytest_arduino_cli_upload(port="oep://80f1b2d835d6/rp2040-x035", fqbn="rp2040:rp2040:generic", **args)
    assert written == [("oep://80f1b2d835d6/rp2040-x035", str(build / "peer_pico.ino.elf"))]
    assert pp.pytest_arduino_cli_upload(port="/dev/ttyACM0", fqbn="rp2040:rp2040:generic", **args) is None
    assert pp.pytest_arduino_cli_upload(port="oep://80f1b2d835d6/x035c8t6-pico", fqbn="ch32:ch32rv:x035", **args) is None


def test_a_channel_expects_like_the_dut():
    import pexpect
    incoming = [b"boot\r\n", b"", b"ready 42\r\n"]
    sent = []
    ch = pp.Channel(lambda: incoming.pop(0) if incoming else b"", sent.append, "uart test")
    ch.write("ping\n")
    assert sent == [b"ping\n"]
    assert ch.expect(r"ready (\d+)").group(1) == b"42"
    with pytest.raises(pexpect.TIMEOUT, match="uart test: not found"):
        ch.expect_exact("never", timeout=0.05)


def test_oep_host_waits_for_the_broker_only_behind_a_platform_monitor(monkeypatch):
    waited, opened = [], []
    monkeypatch.setattr(pp, "_wait_for_broker", lambda unit, seconds: waited.append((unit, seconds)))

    class Session:
        def __init__(self, unit, owner):
            opened.append(unit)

        def close(self):
            pass
    monkeypatch.setattr(pp, "OepHost", Session)

    class Request:
        def __init__(self, port):
            self.port = port
            self.config = self
            self.asked = []

        def getoption(self, name, default=None):
            return self.port if name == "port" else default

        def getini(self, name):
            return "7"

        def getfixturevalue(self, name):
            self.asked.append(name)
            if name == "arduino_combination":
                raise pytest.FixtureLookupError(name, self)

    run = pp.oep_host.__wrapped__ if hasattr(pp.oep_host, "__wrapped__") else pp.oep_host.__pytest_wrapped__.obj
    plain = Request("oep://30eda0e31108/x035c8t6-s3")
    next(run(plain))
    assert opened == ["30eda0e31108"] and waited == [] and "dut" not in plain.asked
    monkeypatch.setattr(pp, "_bare", lambda port: "oep://30eda0e31108/x035c8t6-s3")   # as if wrapped for the monitor
    wrapped = Request("arduinomonitor://wrapped")
    next(run(wrapped))
    assert waited == [("30eda0e31108", 7.0)] and "dut" in wrapped.asked


@pytest.mark.parametrize("peer_unit, held", [("same", True), ("30eda0e31451", False)])
def test_the_broker_is_held_for_the_module_when_a_peer_is_on_the_duts_probe(tmp_path, peer_unit, held):
    """A pytest run of its own: after the upload fixture the plugin connects to the broker (the virtual probe stands in,
    through OEP_BROKER), and lets it go when the module ends."""
    import os
    import subprocess
    import sys
    from oep_client import brokers, core, link
    proc = subprocess.Popen([sys.executable, "-m", "oep_client.virtual_bench_serve", "--tcp", "0", "--framing", "length",
                             "--profile", "esp32-v003"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    try:
        _, port = proc.stdout.readline().decode().split()
        h = link.open_host(f"tcp://127.0.0.1:{port}", keep_session=False)
        unit = core.unit_id(h)
        h.link.close()
        (tmp_path / "peer_pico").mkdir()
        (tmp_path / "pytest.ini").write_text("[pytest]\n")
        (tmp_path / "conftest.py").write_text("""
import pytest
from oep_client import brokers
events = []
connect = brokers.connect
def recording(b, **kw):
    h = connect(b, **kw)
    close = h.link.close
    h.link.close = lambda: (events.append("closed"), close())
    events.append("connected")
    return h
brokers.connect = recording

def pytest_addoption(parser):
    try:
        parser.addoption("--port")
    except ValueError:
        pass   # pytest-embedded is installed: its own

@pytest.fixture
def held():
    return list(events)

@pytest.fixture(scope="module", autouse=True)
def arduino_cli_upload():
    events.append("uploaded")
    yield

def pytest_sessionfinish():
    print("EVENTS", *events)
""")
        for name in ("a", "b"):
            (tmp_path / f"test_{name}.py").write_text("def test_1(held): pass\ndef test_2(held): print('IN', *held)\n")
        env = {**os.environ, brokers.ENV: f"127.0.0.1:{port}",
               "TEST_SERIAL_PORT_PEER_PICO_RP2040": f"oep://{unit if peer_unit == 'same' else peer_unit}/pico"}
        out = subprocess.run([sys.executable, "-m", "pytest", "-s", "-q", "-p", "no:xdist", "-p", "no:cacheprovider",
                              "--port", f"oep://{unit}/dut", str(tmp_path)], env=env, cwd=tmp_path, capture_output=True,
                             text=True, timeout=120)
        assert out.returncode == 0, out.stdout + out.stderr
        once = ["uploaded", "connected", "closed"] if held else ["uploaded"]
        lines = [line.lstrip(".").split() for line in out.stdout.splitlines()]
        assert ["EVENTS", *once, *once] in lines, out.stdout
        assert ["IN", *(once[:2])] in lines, out.stdout                # held while the first module's tests run
    finally:
        proc.stdin.close()
        proc.wait(5)
