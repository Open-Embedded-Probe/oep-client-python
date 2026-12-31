"""oep pins against the virtual bench endpoint: a probe whose pins the host chooses (an ESP32-P4 shape) with a CH32V003-like
target outside it (the endpoint's gpio_world hook): power from channel 5, SWIO 19, NRST 4 (a weak pull-up), an idle-high
UART on 22 / 23, an output the app toggles on 21, a board pull-up on 7 and a line held low on 3."""

import random

import pytest

from oep_client import catalog, endpoint, settings, virtual_bench, host, pins, targets
from oep_client.fixture import Gpio

PINS = [p for p in range(30) if p not in (24, 25)]
WIRE, DM, GPIO = 1, 2, 4
TARGET_PINS = {4, 6, 19, 21, 22, 23}          # the target's pins: an unpowered target sinks the probe's pull-up
V003_ID = 0x00310510
OPTION_ON = 0x08F75AA5                        # RDPR a5, nRDPR 5a, USER f7 (RST_MODE 10), nUSER 08
OPTION_OFF = 0x00FF5AA5                       # USER ff: RST_MODE 11, PD7 is a GPIO


def profile() -> virtual_bench.VirtualProbe:
    return virtual_bench.VirtualProbe("p4-pins", 1024, virtual_bench.with_settings([
        virtual_bench._core("3.0.0", "esp32p4", "30eda0ea068b", 30,
                   virtual_bench._transports([(virtual_bench.TRANSPORT["usb_serial_jtag"], 0xFF)])),
        virtual_bench.Offered(WIRE, 0, "oep.wire.swio", (catalog.u32(catalog.FEATURES, 1), catalog.role_channels(1, PINS), catalog.role_channels(3, PINS),
                                                catalog.u8(virtual_bench.MAX_CONNECTIONS, 1))),
        virtual_bench.Offered(DM, 0, "oep.target.riscv-dm", (catalog.u32(catalog.FEATURES, 0b1111),
                                                    catalog.u16(catalog.MAX_LENGTH, virtual_bench.block_max_length(1024)))),
        virtual_bench._console(3),
        virtual_bench._gpio(GPIO, PINS),
    ], storage=True), own_channels=(24, 25))


class World:
    """The lines outside the probe, as the virtual bench's gpio reads them (endpoint.gpio_world)."""

    def __init__(self, ep, powered_by=5, active=True):
        self.ep, self.powered_by, self.active, self.reads = ep, powered_by, active, 0

    def powered(self) -> bool:
        return self.powered_by is None or self.ep.gpio_modes.get(self.powered_by) == Gpio.OUTPUT_HIGH

    def in_reset(self) -> bool:
        return self.ep.gpio_modes.get(4) in (Gpio.OPEN_DRAIN_LOW, Gpio.INPUT_PULLDOWN)

    def __call__(self, ch: int, mode: int) -> int:
        pull = {Gpio.INPUT_PULLUP: 1, Gpio.INPUT_PULLDOWN: 0}.get(mode, 0)
        if ch == 7:
            return 1                                   # the probe board's own strong pull-up
        if ch == 3:
            return 0                                   # held low on the board
        if not self.powered():
            return 0 if ch in TARGET_PINS else pull
        if ch in (22, 23):
            return 1                                   # the idle-high UART: push-pull
        if ch == 4:
            return 0 if mode == Gpio.INPUT_PULLDOWN else 1   # the reset line's weak pull-up
        if ch == 21 and self.active and not self.in_reset():
            self.reads += 1
            return self.reads & 1                      # the app's output, toggling
        return pull


class Time:
    def __init__(self):
        self.s = 0.0

    def clock(self) -> float:
        return self.s

    def sleep(self, s: float) -> None:
        self.s += s


def bench(option=OPTION_ON, powered_by=5, active=True):
    t = Time()
    ep = endpoint.Endpoint(profile(), lambda: int(t.s * 1000))
    ep.gpio_world = World(ep, powered_by, active)
    ep.targets[(WIRE, (0, 0xFFFF))].present = False     # the virtual bench's default target pair: nothing there
    ep.targets[(WIRE, (19, 0xFFFF))] = endpoint.VirtualTarget(target_id=V003_ID, reset_line=4,
                                                         mem={targets.V00X_OPTION: option})
    hst = host.Host(ep.handle, rng=random.Random(1))
    hst.open(lease_ms=60000)
    return ep, hst, t


def finder(hst, t, lines, **kw) -> pins.PinFinder:
    return pins.PinFinder(hst, say=lines.append, sleep=t.sleep, clock=t.clock, probe="P", **kw)


def kinds(report) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for c in report.channels:
        out.setdefault(c.kind, []).append(c.channel)
    return out


def test_multiple_candidates_are_all_preserved_without_attach_or_save(monkeypatch):
    ep, hst, t = bench(powered_by=None)
    ep.targets[(WIRE, (18, 0xFFFF))] = endpoint.VirtualTarget(target_id=V003_ID)
    f = finder(hst, t, [], save=True)
    monkeypatch.setattr(f.wire, 'attach', lambda *a, **kw: pytest.fail('attached ambiguous candidate'))
    report = f.run(steps=('classify', 'scan', 'identify', 'reset', 'labels'))
    assert set(report.found) == {(18, 0xFFFF), (19, 0xFFFF)}
    assert report.resolution == 'ambiguous' and f.pins is None
    assert not report.saved and not report.profile and not ep.plan
    assert report.target_id is None


def test_a_scan_goes_the_nearest_first_and_says_when_the_time_ran_out(monkeypatch):
    ep, hst, t = bench(powered_by=None)
    f = finder(hst, t, [], budget_s=30)
    f.report.wire = 'rvswd'
    f.kinds = {c: pins.Channel(c, pins.FLOATING, '1', '0') for c in range(30)}
    monkeypatch.setattr(pins, 'role_channels', lambda *a: list(range(30)))
    tried = []

    def scan(pairs, *a):
        tried.extend(pairs)
        t.sleep(0.1 * len(pairs))                        # about 0.1 s a pair, as rvswd on a P4
        return []
    monkeypatch.setattr(f.wire, 'scan', scan)
    assert f.scan() == []
    gaps = [abs(d - c) for d, c in tried]
    assert gaps == sorted(gaps) and gaps[0] == 1         # side by side first, then further apart
    assert len(tried) < 30 * 29 and f.report.resolution == 'not-finished' and f.pins is None
    assert any("time ran out" in n for n in f.report.notes)


def test_a_scan_stops_at_the_first_answer_unless_every_pair_is_asked_for(monkeypatch):
    from oep_client import riscv
    for all_pairs, resolution in ((False, 'unique-in-partial'), (True, 'unique-candidate')):
        ep, hst, t = bench(powered_by=None)
        f = finder(hst, t, [], budget_s=600, all_pairs=all_pairs)
        f.report.wire = 'rvswd'
        f.kinds = {c: pins.Channel(c, pins.FLOATING, '1', '0') for c in range(30)}
        monkeypatch.setattr(pins, 'role_channels', lambda *a: list(range(30)))
        monkeypatch.setattr(f.wire, 'scan', lambda pairs, *a: [riscv.Found(1, p, 2) for p in pairs if p == (15, 14)])
        f.scan()
        assert f.pins == (15, 14) and f.report.resolution == resolution


def test_finds_the_swio_pin_and_the_reset_line_without_being_told():
    ep, hst, t = bench()
    lines = []
    r = finder(hst, t, lines, power=5, name="v003").run()
    k = kinds(r)
    assert k[pins.DRIVEN_HIGH] == [7, 22, 23] and k[pins.DRIVEN_LOW] == [3] and k[pins.ACTIVE] == [21]
    assert {4, 19} <= set(k[pins.FLOATING])                   # a weak pull-up reads as floating
    assert not hasattr(pins, "PULLED_UP") and pins.KINDS == (pins.FLOATING, pins.DRIVEN_HIGH, pins.DRIVEN_LOW,
                                                              pins.ACTIVE)
    assert set(r.follows_power) == TARGET_PINS
    assert r.stopped == [4]                                   # held low, the app stopped
    assert r.found == [(19, 0xFFFF)] and not {3, 5, 7, 21, 22, 23} & set(r.scanned)
    assert r.family == "ch32v00x" and r.target_id.startswith("00310510") and r.nrst_enabled is True
    assert r.reset_channel == 4 and r.reset_dpc == 0
    assert "wire swio, pins 19" in r.profile and not r.saved
    assert any("label" in line and "channel.GPIO4.label=v003.nrst@pd7" in line for line in lines)   # the reset line as a label (host guide §5.3)
    assert any(".label=v003.power_hi" in line for line in lines) and any(".idle=high" in line for line in lines)
    assert r.elapsed_s < 60


def test_safety_never_drives_a_driven_or_active_channel_and_releases_every_plan():
    ep, hst, t = bench()
    finder(hst, t, [], power=5).run()
    drives = {Gpio.OUTPUT_LOW, Gpio.OUTPUT_HIGH, Gpio.OPEN_DRAIN_LOW}
    assert not [(c, m) for c, m in ep.gpio_log if c in (3, 7, 21, 22, 23) and m in drives]
    driven = {c for c, m in ep.gpio_log if m in (Gpio.OUTPUT_LOW, Gpio.OUTPUT_HIGH)}
    assert 5 in driven and not driven & {3, 4, 7, 19, 21, 22, 23}   # the map drives floating channels only: never a
                                                                    # driven / active one, the reset line or the SWIO
    assert not ep.plan                                        # every plan released
    assert not ep.conns                                       # every connection closed
    assert not settings.labels(hst)                           # nothing written


def test_without_power_the_power_channel_is_never_touched():
    ep, hst, t = bench(powered_by=None)                       # powered from elsewhere
    r = finder(hst, t, [], exclude=[5]).run()
    assert not [c for c, _ in ep.gpio_log if c == 5]
    assert r.found == [(19, 0xFFFF)] and r.reset_channel == 4 and r.follows_power == []


def test_option_bytes_without_nrst_skip_the_confirm():
    ep, hst, t = bench(option=OPTION_OFF)
    lines = []
    r = finder(hst, t, lines, power=5).run()
    assert r.nrst_enabled is False and "RST_MODE 11" in r.nrst and r.reset_channel is None
    assert any("none to find" in line for line in lines)


def test_nothing_active_the_attach_under_reset_decides():
    ep, hst, t = bench(active=False)
    lines = []
    r = finder(hst, t, lines, power=5).run()
    assert pins.ACTIVE not in kinds(r) and r.stopped == []
    assert r.reset_channel == 4 and r.reset_how == "dpc"
    assert any("attach under reset alone decides" in line for line in lines)


def test_save_writes_the_lines_as_labels():
    """The probe keeps no wiring (core §13): --save writes the labels only; with a profile name
    `<name>.swio` on the debug pin, `<name>.nrst` / `<name>.power_hi` (host guide §5.3)."""
    ep, hst, t = bench()
    r = finder(hst, t, [], power=5, save=True, name="v003").run()
    assert r.saved and "wire swio" in r.profile
    labels = settings.labels(hst)
    assert set(labels) == {(19, "v003.swio@pd1"), (4, "v003.nrst@pd7"), (5, "v003.power_hi")}   # the pins from FAMILIES
    assert settings.find_line(labels, "nrst", "v003") == 4


def test_steps_are_optional():
    ep, hst, t = bench()
    r = finder(hst, t, [], power=5).run(steps=("classify",))
    assert r.channels and r.found == [] and r.reset_channel is None and not ep.plan
    with pytest.raises(SystemExit):
        finder(hst, t, [], power=5).run(steps=("bogus",))


@pytest.mark.parametrize("pu, pd, kind", [
    ([1] * 4, [0] * 4, pins.FLOATING), ([1] * 4, [1] * 4, pins.DRIVEN_HIGH), ([0] * 4, [0] * 4, pins.DRIVEN_LOW),
    ([1, 0, 1, 1], [0] * 4, pins.ACTIVE), ([1] * 4, [0, 1, 0, 0], pins.ACTIVE), ([0] * 4, [1] * 4, pins.ACTIVE),
])
def test_classify(pu, pd, kind):
    """Reads under pull-up, then pull-down - no both-pulls mode; a weak pull-up is floating."""
    assert pins.classify(pu, pd)[0] == kind


def test_classify_never_uses_a_both_pulls_mode():
    """gpio mode 7 is gone (oep-if-fixture gpio: modes 0-6): the classify reads never ask for it."""
    ep, hst, t = bench()
    finder(hst, t, [], power=5).run(steps=("classify",))
    assert ep.gpio_log and all(m <= 6 for _, m in ep.gpio_log)
    assert not hasattr(Gpio, "INPUT_PULLUP_PULLDOWN")


def test_ranges():
    assert pins.ranges([0, 1, 2, 5, 7, 8]) == "0-2,5,7-8" and pins.ranges([]) == "-"


def test_target_table():
    fam = targets.identify((1, V003_ID.to_bytes(4, "little")))
    assert fam.name == "ch32v00x" and fam.wire == "swio" and fam.reset_vector == 0
    v006 = targets.identify((1, (0x00600620).to_bytes(4, "little")))   # a CH32V006K8U6 (v006evt), revision 2
    assert v006.name == "ch32v006" and v006.gpio_ports == "ABCD" and not v006.nrst_pad   # the reset pin is the package's
    assert "the package's reset pin" in targets.v00x_nrst_from_word(OPTION_ON, "the package's reset pin").detail
    assert targets.identify((1, (0x035E0601).to_bytes(4, "little"))).name == "ch32x035"
    assert targets.identify((1, (0x2080051C).to_bytes(4, "little"))).name == "ch32v20x"   # a CH32V208WBU6
    assert targets.identify((1, (0x20310500).to_bytes(4, "little"))).name == "ch32v20x"   # a CH32V203C8T6
    assert targets.identify((1, (0x20510510).to_bytes(4, "little"))).name == "ch32v20x"   # a CH32V205RCT6
    h417 = targets.identify((1, (0x4170053D).to_bytes(4, "little")))
    assert h417.name == "ch32h41x" and h417.no_map and not h417.gpio_ports      # its VIO18 pads must not be driven
    v407 = targets.identify((1, (0x46710011).to_bytes(4, "little")))   # a CH32V407WEU6
    assert v407.name == "ch32v40x" and v407.wire == "swio" and v407.gpio_ports == "ABCDE" and v407.gpio_pads == 16
    x315 = targets.identify((1, (0x31500000).to_bytes(4, "little")))   # a CH32X315MCU6
    assert x315.name == "ch32x315" and x315.wire == "swio" and x315.gpio_pads == 16 and x315.nrst_pad == "PD2"
    # The family is known from the ID's top digits: every part of these families, one with no part number recorded too.
    for top in (0x4150050D, 0x4160050D, 0x4171050D, 0x4170060D, 0x4172050D, 0x417F0F0D):   # CH32H415 / H416 / H417
        assert targets.identify((1, top.to_bytes(4, "little"))) is h417, hex(top)
    for top in (0x46760003, 0x46720002, 0x46700000, 0x46750002, 0x46730000, 0x46740001):   # CH32V407 / V467
        assert targets.identify((1, top.to_bytes(4, "little"))) is v407, hex(top)
    assert targets.identify((1, (0x007F0800).to_bytes(4, "little"))) is v006               # a CH32M007 of another package

    class Word:                                                          # read32 of the option word only
        def __init__(self, w): self.w = w
        def read32(self, addr): assert addr == targets.V00X_OPTION; return self.w
    assert targets.x315_nrst(Word(0x08F75AA5)).enabled                  # USER 0xF7: CFGRSTEN 0, NRST on PD2
    assert not targets.x315_nrst(Word(0x00FF5AA5)).enabled              # USER 0xFF as shipped: off
    assert not targets.x315_nrst(Word(0x00F75AA5)).enabled              # USER / nUSER not complements
    assert targets.identify((1, b"\x00\x00\x00\x11")) is None and targets.identify(None) is None
    st = targets.v00x_nrst_from_word(OPTION_ON)
    assert st.enabled and "12 ms" in st.detail
    assert not targets.v00x_nrst_from_word(OPTION_OFF).enabled
    assert not targets.v00x_nrst_from_word(0x00F75AA5).enabled        # USER / nUSER not complements


def test_suggested_labels_are_checked_by_the_line_lookup():
    """The suggested nrst / power_hi are looked up by settings.find_line (host guide §5.3) in the settings as they would
    be: another channel already named so (any case) would make the line not found - said in a note."""
    ep, hst, t = bench()
    r = finder(hst, t, [], power=5, name="v003").run()
    assert not any("would find no" in n for n in r.notes)        # nothing else named so: found as suggested
    ep, hst, t = bench()
    settings.Settings(hst).set_named(settings.CORE_CATEGORY, {"channel.GPIO9.label": "V003.NRST", "channel.GPIO4.label": "v003.old"})
    r = finder(hst, t, [], power=5, name="v003").run()
    notes = [n for n in r.notes if "would find no" in n]
    assert len(notes) == 1 and "nrst" in notes[0] and "[9]" in notes[0]   # 4 itself is relabelled: no clash


class Pads(dict):
    """The target's memory with INDR worked out from the probe's lines: pad -> channel (a CH32V00x's GPIO block)."""

    def __init__(self, ep, wired: dict[str, int], coupled: dict[str, int] | None = None, **words):
        super().__init__(**words)
        self.ep, self.wired, self.coupled = ep, wired, coupled or {}

    def level(self, pad: str, ch: int) -> int:
        modes = self.ep.gpio_modes
        if modes.get(ch) in (Gpio.OUTPUT_HIGH, Gpio.OUTPUT_LOW):
            return int(modes[ch] == Gpio.OUTPUT_HIGH)
        # nothing drives the line: it keeps what a neighbour's edge coupled into it
        return int(pad in self.coupled and modes.get(self.coupled[pad]) == Gpio.OUTPUT_HIGH)

    def get(self, address, default=0):
        for port in "ACD":
            if address == targets.gpio_base(port) + targets.GPIO_INDR:
                return sum(self.level(pad, ch) << int(pad[2:]) for pad, ch in self.wired.items() if pad[1] == port)
        return super().get(address, default)


def test_map_names_the_pad_each_channel_reaches_and_puts_the_target_back():
    ep, hst, t = bench(powered_by=None)
    tg = ep.targets[(WIRE, (19, 0xFFFF))]
    tg.mem = Pads(ep, {"PC3": 6, "PD4": 9, "PA2": 11, "PC5": 11}, **{})
    tg.mem.update({targets.V00X_OPTION: OPTION_ON, targets.RCC_APB2PCENR: 0x21,
                   targets.gpio_base("C"): 0x88884444})
    r = finder(hst, t, []).run()
    assert r.wiring == {"PA2": [11], "PC3": [6], "PC5": [11], "PD4": [9]}
    assert tg.mem.get(targets.RCC_APB2PCENR) == 0x21                   # the clocks as they were
    assert tg.mem.get(targets.gpio_base("C")) == 0x88884444            # the pads' configuration as it was
    assert not tg.halted and not ep.plan and not ep.conns


class RestlessPads(Pads):
    """Pads with one that another device moves: it flips on every INDR read, whatever the probe's lines do."""

    def __init__(self, *a, restless: str, **k):
        super().__init__(*a, **k)
        self.restless, self.flip = restless, 0

    def get(self, address, default=0):
        v = super().get(address, default)
        port, bit = self.restless[1], int(self.restless[2:])
        if address == targets.gpio_base(port) + targets.GPIO_INDR:
            self.flip ^= 1
            v = (v & ~(1 << bit)) | (self.flip << bit)
        return v


def test_map_leaves_out_a_pad_another_device_moves():
    ep, hst, t = bench(powered_by=None)
    tg = ep.targets[(WIRE, (19, 0xFFFF))]
    tg.mem = RestlessPads(ep, {"PC3": 6}, restless="PC6")
    tg.mem.update({targets.V00X_OPTION: OPTION_ON})
    r = finder(hst, t, []).run()
    assert r.wiring == {"PC3": [6]}
    assert any("PC6 moved with nothing driven" in n for n in r.notes)


def test_explicit_pairs_are_tried_whatever_classify_read():
    ep, hst, t = bench(powered_by=None)
    r = finder(hst, t, [], pairs=[(19, 0xFFFF)]).run(("scan", "identify"))
    assert r.found == [(19, 0xFFFF)] and r.family == "ch32v00x"


def test_map_holds_the_others_low_when_a_pad_seems_to_follow_two_channels():
    ep, hst, t = bench(powered_by=None)
    tg = ep.targets[(WIRE, (19, 0xFFFF))]
    tg.mem = Pads(ep, {"PC3": 9, "PC4": 10}, coupled={"PC3": 10})   # 10's edges couple into the floating PC3 line
    tg.mem.update({targets.V00X_OPTION: OPTION_ON})
    lines = []
    r = finder(hst, t, lines).run()
    assert r.wiring == {"PC3": [9], "PC4": [10]}
    assert any("only 9 moves it" in line for line in lines)


class FloatingPads(Pads):
    """Pads with one not wired: it follows whichever of `follows` the probe drives high, the others held low or not."""

    def __init__(self, *a, floating: str, follows: tuple[int, ...], **k):
        super().__init__(*a, **k)
        self.floating, self.follows = floating, follows
        self.wired = {**self.wired, floating: follows[0]}

    def level(self, pad: str, ch: int) -> int:
        if pad == self.floating:
            return int(any(self.ep.gpio_modes.get(c) == Gpio.OUTPUT_HIGH for c in self.follows))
        return super().level(pad, ch)


def test_map_drops_a_pad_that_follows_only_channels_other_pads_have():
    """An unwired pad keeps following whichever neighbour moves, the others held low or not (L103 EVT: PB0 / PB1 with
    49, 50 and 52): the channels other pads have alone stay theirs, the pad is not wired, and no label is given twice."""
    ep, hst, t = bench(powered_by=None)
    tg = ep.targets[(WIRE, (19, 0xFFFF))]
    tg.mem = FloatingPads(ep, {"PC3": 6, "PD4": 9}, floating="PC7", follows=(6, 9))
    tg.mem.update({targets.V00X_OPTION: OPTION_ON})
    lines = []
    r = finder(hst, t, lines, name="v003").run()
    assert r.wiring == {"PC3": [6], "PD4": [9]}
    assert any("PC7 followed only channels other pads have alone" in line for line in lines)
    texts = [text for _, text in r.labels]
    assert len(texts) == len(set(texts))


class DrivenPads(Pads):
    """Pads that keep what the target drives: a pad set as a push-pull output follows BSHR."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.out: dict[str, int] = {}

    def __setitem__(self, address, value):
        for port in "ACD":
            base = targets.gpio_base(port)
            if address == base + targets.GPIO_BSHR:
                for b in range(16):
                    if value >> b & 1:
                        self.out[f"P{port}{b}"] = 1
                    if value >> (b + 16) & 1:
                        self.out[f"P{port}{b}"] = 0
                return
            if address == base + targets.GPIO_BSXR:
                for b in range(8):
                    if value >> b & 1:
                        self.out[f"P{port}{b + 16}"] = 1
                return
            if address == base + targets.GPIO_BCR:
                for b in range(24):
                    if value >> b & 1:
                        self.out[f"P{port}{b}"] = 0
                return
        super().__setitem__(address, value)

    def driving(self, pad: str) -> int:
        port, bit = pad[1], int(pad[2:])
        cfg = self.get(targets.gpio_base(port) + targets.GPIO_CFG[bit // 8], 0) >> (4 * (bit % 8)) & 0xF
        return self.out.get(pad, 0) if cfg == targets.GPIO_PUSH_PULL else 0


def test_map_reads_a_channel_held_low_while_the_target_drives_a_pad():
    """A channel something else holds low (a board's pull-down: an L103 EVT's CC1 on PB6) is never driven by the probe:
    the pads not found yet are driven from the target one at a time, the probe reading it."""
    ep, hst, t = bench(powered_by=None)
    tg = ep.targets[(WIRE, (19, 0xFFFF))]
    tg.mem = DrivenPads(ep, {"PC3": 6})
    tg.mem.update({targets.V00X_OPTION: OPTION_ON})
    world = ep.gpio_world
    held = world.__call__

    def lines_outside(ch, mode):
        return tg.mem.driving("PC6") if ch == 3 else held(ch, mode)
    ep.gpio_world = lines_outside
    lines = []
    r = finder(hst, t, lines).run()
    assert r.wiring == {"PC3": [6], "PC6": [3]}
    assert any("PC6 driven from the target moves 3" in line for line in lines)
    assert not {c for c, m in ep.gpio_log if c == 3 and m in (Gpio.OUTPUT_LOW, Gpio.OUTPUT_HIGH)}   # only read


def test_a_driven_low_channel_is_tried_as_swdio_after_the_floating_pairs_beside_it(monkeypatch):
    from oep_client import riscv
    ep, hst, t = bench(powered_by=None)
    f = finder(hst, t, [], budget_s=600)
    f.report.wire = 'rvswd'
    f.kinds = {c: pins.Channel(c, pins.FLOATING, '1', '0') for c in range(30)}
    f.kinds[15] = pins.Channel(15, pins.DRIVEN_LOW, '0', '0')
    f.kinds[7] = pins.Channel(7, pins.DRIVEN_HIGH, '1', '1')
    monkeypatch.setattr(pins, 'role_channels', lambda *a: list(range(30)))
    tried = []
    monkeypatch.setattr(f.wire, 'scan', lambda pairs, *a: tried.extend(pairs) or
                        [riscv.Found(1, p, 2) for p in pairs if p == (15, 14)])
    f.scan()
    assert f.pins == (15, 14) and any("held its debug line" in n for n in f.report.notes)
    assert not [pr for pr in tried if 7 in pr or pr[1] == 15]    # never driven-high; driven-low only as SWDIO
    assert tried.index((15, 14)) > tried.index((13, 14))         # after the floating pairs one apart


def test_a_channel_labelled_for_something_else_is_left_alone():
    """A label that is not the --name port's line (another port's, or a name only such as a board's LED) keeps the
    run off that channel: not read, scanned, held or driven."""
    ep, hst, t = bench(powered_by=None)
    settings.Settings(hst).set_named(settings.CORE_CATEGORY, {"channel.GPIO11.label": "rgb_led",
                                                              "channel.GPIO12.label": "other.swio"})
    tg = ep.targets[(WIRE, (19, 0xFFFF))]
    tg.mem = Pads(ep, {"PC3": 11})
    tg.mem.update({targets.V00X_OPTION: OPTION_ON})
    ep.gpio_log.clear()
    r = finder(hst, t, [], name="v003").run()
    assert not [c for c, _ in ep.gpio_log if c in (11, 12)]
    assert r.wiring == {} and any("11 (rgb_led)" in n for n in r.notes)


def test_labels_carry_the_target_pin_and_the_lookups_read_them():
    """S.N@P names the line N as S.N does; S@P is a line of S with only its pin (host guide §5.3)."""
    labels = [(15, "x035.swdio@pc18"), (32, "X035.NRST@PA21"), (2, "x035@pb6"), (51, "rgb_led"), (6, "x035.rx")]
    assert settings.ports_named(labels) == ["x035"]
    assert settings.find_line(labels, "nrst", "x035") == 32 and settings.find_line(labels, "rx", "x035") == 6
    assert settings.pin_from_labels(labels, "pb6", "x035") == 2 and settings.pin_from_labels(labels, "PA21", "x035") == 32
    assert settings.parse_label("x035@pb6") == ("x035", None, "pb6") and settings.port_line("x035@pb6") is None
    assert settings.parse_label("rgb_led") is None and settings.parse_label("x035.a@b@c") is None
    assert settings.label_text("x035", None, settings.pin_name("PC16/PC11")) == "x035@pc16-pc11"


@pytest.mark.parametrize("enabled, order", [(True, ["reset", "map"]), (None, ["reset", "map"]), (False, ["map", "reset"])])
def test_the_reset_line_comes_before_the_map_unless_there_is_none(enabled, order):
    """The map drives every channel low in turn: an NRST it does not know resets the target and cuts the debug link
    (a CH32V205 whose option bytes the client cannot read, 5-2, 2026-11-13). Only a target whose option bytes say
    there is no NRST is mapped first."""
    ep, hst, t = bench()
    f = finder(hst, t, [], name="v003")
    seen = []
    f.classify = f.hold_search = f.scan = f.suggest = lambda: None
    f.identify = lambda: setattr(f.report, "nrst_enabled", enabled)
    f.confirm_reset = lambda: seen.append("reset")
    f.map_pads = lambda: seen.append("map")
    f.run()
    assert seen == order


def test_a_family_that_must_not_be_driven_is_not_mapped():
    ep, hst, t = bench()
    lines = []
    f = finder(hst, t, lines, name="h417")
    f.family, f.pins, f.riscv = targets.identify((1, (0x4170053D).to_bytes(4, "little"))), (14, 0xFFFF), True
    f._plan = lambda *a, **k: pytest.fail("the map planned a channel to drive")
    assert f.map_pads() == {}
    assert any("ch32h41x is not mapped" in line and "VIO18" in line for line in lines)


def test_steady_dm_attaches_again_and_sets_up_again():
    """The map's riscv-dm: an access that fails attaches again (halted) and is tried once more; again(dm) runs on the
    new connection so the map can set up what a reset target lost (8-1's UIAPduino, 2026-11-20)."""
    from oep_client import host as h

    class Dm:
        fail = [True]

        def __init__(self, conn):
            self.conn = conn

        def read32(self, address):
            if Dm.fail and Dm.fail.pop():
                raise h.Failed(None)
            return self.conn

    class Wire:
        attaches = 0

        def attach(self, halt, pins):
            assert halt
            Wire.attaches += 1
            return 100 + Wire.attaches, 0

        def detach(self, conn):
            pass

    class Finder:
        hst, wire, pins, mine = None, Wire(), (16, 0xFFFF), []

        def _detach(self, conn):
            pass

        def sleep(self, s):
            pass

    real = pins.riscv.RiscvDm
    pins.riscv.RiscvDm = lambda hst, conn: Dm(conn)
    try:
        dm = pins._SteadyDm(Finder(), 100)
        seen = []
        dm.again = lambda raw: seen.append(raw.conn)
        assert dm.read32(0x40021018) == 101 and dm.dropped == 1 and seen == [101] and dm.conn == 101
    finally:
        pins.riscv.RiscvDm = real



def test_classify_reads_in_groups_that_fit_one_plan(monkeypatch):
    """A plan larger than one frame (a 64-channel CH32X035 probe's: 522 bytes over max_frame 512) is read in groups,
    each its own plan: the same kinds as one plan of every channel, no plan over the group size."""
    def classified(capacity):
        ep, hst, t = bench(powered_by=None)
        sizes = []
        real = pins.core.plan_apply
        monkeypatch.setattr(pins.core, "plan_apply", lambda h, a: (sizes.append(len(a)), real(h, a))[1])
        if capacity:
            monkeypatch.setattr(pins.PinFinder, "_plan_capacity", lambda self: capacity)
        f = finder(hst, t, [])
        f.classify()
        monkeypatch.undo()
        return kinds(f.report), sizes

    whole, whole_sizes = classified(None)
    grouped, sizes = classified(8)
    assert grouped == whole
    assert max(whole_sizes) > 8 and max(sizes) <= 8
