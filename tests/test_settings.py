"""The settings (oep-spec core §13, transports §7) from the client (oep_client.settings) and the `oep settings` command,
against the virtual bench: fn 0's get / set / unset / save / state / network, the items by name, the origins, the
generation, the channel items' effects on plans, wires and pins, the network, the save by name and the settings file."""

import json
import pathlib
import re
import struct

import pytest

from oep_client import __main__ as cli, core, endpoint, fixture, memo, riscv, settings, virtual_bench, host as h, message as m, registry as reg

CORE = settings.CORE_CATEGORY
OVERHEAD = reg.LIMITS["setting_get_overhead_bytes"]   # one value's get answer beyond its data (core §13.5)
_UNA = h.Unavailable


class Clock:
    t = 0

    def __call__(self):
        return self.t


def open_bench(profile=virtual_bench.p4_bench):
    ep = endpoint.Endpoint(profile(), Clock())
    hst = h.Host(lambda b: ep.handle(b, 1))                         # over vendor bulk
    hst.open(3000)
    st = settings.Settings(hst)
    st.boot = {(c, n): v for c, n, v in st.show()}                  # the profile's initial values (core §13.4)
    return ep, hst, st


def _cause(e) -> tuple[str, list[int]]:
    v = e.value
    return v.cause, v.channels


def ch(n: int) -> str:
    return virtual_bench.channel_name(n)


def label(n: int) -> str:
    return f"channel.{ch(n)}.label"


def idle(n: int) -> str:
    return f"channel.{ch(n)}.idle"


def disable(n: int) -> str:
    return f"channel.{ch(n)}.disable"


def user(st) -> dict:
    """The values that differ from the boot's (the profile's initial values, core §13.4) by (category, flat name)."""
    boot = getattr(st, "boot", {})
    return {(c, n): v for c, n, v in st.show() if boot.get((c, n), object()) != v}


# ---- the ops and the generation (core §13.5) --------------------------------------------------------------------------

def test_values_round_trip_with_the_generation():
    """set / get / unset: values by (fn, number, key) in fn, number, key order; the generation counts the changes from
    1; the same contents change nothing; an unset of nothing changes nothing."""
    ep, hst, st = open_bench()
    assert user(st) == {} and st.get()[0] == 1
    assert st.set_named(CORE, {label(20): "DUT TX", idle(21): "pull-up", disable(30): True}) == 2
    assert user(st) == {(CORE, label(20)): "DUT TX", (CORE, idle(21)): "pull-up", (CORE, disable(30)): True}
    _, values = st.get()
    assert [(v.fn, v.number, v.key) for v in values] == sorted((v.fn, v.number, v.key) for v in values)
    assert st.set_named(CORE, {label(20): "DUT TX"}) == 2                      # the same contents: no change
    assert st.unset_named(CORE, [idle(21), idle(22)]) == 3                     # a value not there: nothing
    assert st.unset_named(CORE, [disable(30)]) == 4
    assert user(st) == {(CORE, label(20)): "DUT TX"}


def test_a_refused_set_changes_nothing():
    """A channel past `channels` or the probe's own, a choice not declared: unsupported with the value's item index; idle
    and disable on one channel cause 5; the values, the generation and the pins stay."""
    ep, hst, st = open_bench()
    st.set_named(CORE, {idle(21): "pull-up"})
    before = st.get()
    number = ep.setting_number("channel.{}.label")
    for key in (ep.channels, 24):                                             # past the channels; the probe's own
        with pytest.raises(h.Unsupported) as e:
            st.set([(0, ep.setting_number("channel.{}.idle"), 21, b"\x02"), (0, number, key, b"x")])
        assert e.value.item == 1
    with pytest.raises(h.Unsupported) as e:
        st.set([(0, ep.setting_number("channel.{}.idle"), 21, b"\x09")])     # a choice the item does not declare
    assert e.value.item == 0
    with pytest.raises(h.Unavailable) as e:
        st.set_named(CORE, {idle(40): "pull-up", disable(40): True})
    assert _cause(e) == ("held_by_settings", [40])
    assert st.get() == before


def test_forms_and_numbers_malformed_or_unsupported():
    """core §13.3, §13.5: a value's length outside its form, number 0, the same value twice: malformed; a number past
    the fn's items or a fn the probe does not have: unsupported / unknown_function."""
    ep, hst, st = open_bench()
    n_idle = ep.setting_number("channel.{}.idle")
    for values in ([(0, n_idle, 20, b"\x01\x00")], [(0, 0, 20, b"\x01")], [(0, n_idle, 20, b"\x01"), (0, n_idle, 20, b"\x02")],
                   [(0, ep.setting_number("channel.{}.disable"), 20, b"\x02")], [(0, ep.setting_number("channel.{}.label"), 20, b"")]):
        with pytest.raises(h.Rejected) as e:
            st.set(values)
        assert e.value.result.detail == m.MALFORMED, values
    with pytest.raises(h.Unsupported) as e:
        st.set([(0, 99, 20, b"\x01")])
    assert e.value.item == 0
    with pytest.raises(h.Rejected) as e:
        st.set([(77, 1, 0, b"\x01")])
    assert e.value.result.detail == m.UNKNOWN_FUNCTION
    assert st.get()[0] == 1


def test_count_0_is_a_no_op_and_a_critical_tail_is_refused_before_anything():
    ep, hst, st = open_bench()
    assert st.set([]) == 1
    with pytest.raises(h.Rejected) as e:
        hst.call(0, settings.OP["set"], bytes([1]) + struct.pack("<HBHH", 0, ep.setting_number("channel.{}.idle"), 20, 1)
                 + b"\x01" + m.tlv(0x3E | 0x80, b"x"))
    assert e.value.result.detail == m.UNSUPPORTED
    assert st.get()[0] == 1 and user(st) == {}


def test_the_lock_column():
    """get, state and network need no lock; set, unset and save do (core §11)."""
    ep, hst, st = open_bench(virtual_bench.p4_x035)
    free = h.Host(lambda b: ep.handle(b, 1))
    for op in ("get", "state", "network"):
        payload = struct.pack("<H", 0) if op == "get" else b""
        free.request(0, settings.OP[op], payload, locked=False)
    for op in ("set", "unset", "save"):
        with pytest.raises(h.Rejected) as e:
            free.request(0, settings.OP[op], b"\x00" if op != "save" else b"", locked=False)
        assert e.value.result.detail == m.SESSION_REQUIRED


def test_get_is_paged_at_a_small_frame():
    ep = endpoint.Endpoint(virtual_bench.esp32_v003_64(), Clock())
    hst = h.Host(lambda b: ep.handle(b, 0))
    hst.open(3000)
    st = settings.Settings(hst)
    values = {label(n): f"LINE{n}" for n in (4, 5, 13, 14, 17, 18, 19)}
    st.set_named(CORE, values)
    got = {n: v for c, n, v in st.show()}
    assert {n: got.get(n) for n in values} == values


def test_generation_exhausted_refuses_a_change():
    ep, hst, st = open_bench()
    ep.generation = 0xFFFFFFFF
    with pytest.raises(h.Unavailable) as e:
        st.set_named(CORE, {label(20): "x"})
    assert e.value.cause == "limit"
    assert st.set([]) == 0xFFFFFFFF


@pytest.mark.parametrize("name", sorted(virtual_bench.PROFILES))
def test_every_item_fits_the_smallest_frame_and_is_named_by_the_grammar(name):
    """core §13.1: an item's name is a-z 0-9 - labels joined by '.', `{}` where a key goes; §13.2: max_len keeps one
    value's get answer and set request inside the probe's max_frame (max_frame - 18); setting_choice names 1-16 bytes."""
    profile = virtual_bench.PROFILES[name]()
    ep = endpoint.Endpoint(profile, Clock())
    hst = h.Host(lambda b: ep.handle(b, 0))
    hst.open(3000)
    cat = settings.Settings(hst).catalog()
    label = r"[a-z0-9]([a-z0-9-]*[a-z0-9])?"
    for items in cat.items.values():
        for it in items:
            assert re.fullmatch(rf"({label}|\{{\}})(\.({label}|\{{\}}))*", it.name), it.name
            assert ("{}" in it.name) == (it.key_kind != "none"), it.name
            assert it.max_len <= profile.max_frame - OVERHEAD, (it.name, it.max_len)
            assert all(re.fullmatch(r"[a-z0-9-]{1,16}", c) for c in it.choices.values()), it.name
            if it.fn == 0 and it.name.split(".")[0] in ("wifi", "ipv4"):           # transports §7's items
                assert profile.max_frame >= reg.LIMITS["wifi_min_max_frame"], it.name


def test_a_get_of_one_value_is_18_bytes_and_its_length():
    """core §13.5: one value's get answer is 18 + len bytes (header 5, more 1, generation 4, count 1, the value's 7)."""
    ep, hst, st = open_bench()
    st.unset_all()
    st.set_named(CORE, {label(20): "DUT TX"})
    frames = []
    hst2 = h.Host(lambda b: frames.append(ep.handle(b, 1)) or frames[-1])
    hst2.request(0, settings.OP["get"], struct.pack("<H", 0), locked=False)
    assert len(frames[-1]) == OVERHEAD + len(b"DUT TX")


def test_a_text_value_is_checked_for_its_length_only():
    """core §13.3: text is checked for its length alone - bytes that are not UTF-8 or are controls are kept as sent."""
    ep, hst, st = open_bench()
    n = ep.setting_number("channel.{}.label")
    st.set([(0, n, 20, b"\xff\x01a")])
    (v,) = [v for v in st.get()[1] if (v.number, v.key) == (n, 20)]
    assert v.data == b"\xff\x01a"


def test_a_save_of_the_same_contents_is_not_written_again():
    """core §13.7: save writes the values now; the same contents saved already are not written again (state still 1)."""
    ep, hst, st = open_bench()
    st.set_named(CORE, {label(20): "A"})
    st.save()
    writes = ep.storage_writes
    st.save()
    assert ep.storage_writes == writes and st.state().storage == "applied"
    st.set_named(CORE, {label(20): "B"})
    st.save()
    assert ep.storage_writes == writes + 1


def test_a_probe_without_a_store_keeps_values_until_the_next_boot():
    """core §13.7: a probe without a store may still have get / set / unset in memory (no save / state); its values go
    at a restart, back to the initial values."""
    profile = lambda: virtual_bench.VirtualProbe("no-store", 1024, virtual_bench.with_settings(
        [o for o in virtual_bench.p4_bench().offered if o.fn != 0] + [virtual_bench._core(
            "3.0.0", "esp32p4", "30eda0e3b003", 55, virtual_bench._transports([(virtual_bench.TRANSPORT["vendor_bulk"], 0)]))],
        storage=False, labels={20: "dut.swdio"}), own_channels=[24, 25])
    ep, hst, st = open_bench(profile)
    assert st.changeable() and not st.offers("save") and not st.offers("state")
    st.set_named(CORE, {label(20): "moved", label(21): "new"})
    ep.reboot(0x4323)
    hst2 = h.Host(lambda b: ep.handle(b, 1))
    hst2.open(3000)
    assert {n: v for c, n, v in settings.Settings(hst2).show()} == {label(20): "dut.swdio"}


# ---- initial values (core §13.4) ---------------------------------------------------------------------------------

def test_initial_values_are_values_like_any_other():
    """The profile's initial labels are there on a boot without a save, change and go like any value, are exported,
    come back on the next boot without a save and stay out after one (an empty one too)."""
    ep, hst, st = open_bench(virtual_bench.p4_x035)
    assert st.boot[(CORE, label(2))] == "x035.swdio" and (CORE, label(51)) not in st.boot   # 51: the probe's own LED
    st.set_named(CORE, {label(2): "dut.swdio"})
    st.unset_named(CORE, [label(54)])
    shown = {n: v for c, n, v in st.show()}
    assert shown[label(2)] == "dut.swdio" and label(54) not in shown
    assert settings.export_file(st.catalog(), st.get()[1])["settings"][CORE] == {label(2): "dut.swdio"}
    ep.reboot(0x4321)                                                         # no save: the initial values again
    hst2 = h.Host(lambda b: ep.handle(b, 1))
    hst2.open(3000)
    st2 = settings.Settings(hst2)
    assert {n: v for c, n, v in st2.show()}[label(54)] == "x035.swclk"
    st2.unset_all()
    st2.save()                                                                # an empty save
    ep.reboot(0x4322)
    hst3 = h.Host(lambda b: ep.handle(b, 1))
    hst3.open(3000)
    assert settings.Settings(hst3).show() == []


def test_a_probe_of_initial_values_only_has_get_alone():
    """core §13.5: no set / unset in fn 0's ops - the values cannot change; the client says so before sending."""
    profile = lambda: virtual_bench.VirtualProbe("fixed", 1024, virtual_bench.with_settings(
        [o for o in virtual_bench.p4_bench().offered if o.fn != 0] + [virtual_bench._core(
            "3.0.0", "esp32p4", "30eda0e3b002", 55, virtual_bench._transports([(virtual_bench.TRANSPORT["vendor_bulk"], 0)]))],
        labels={20: "dut.swdio", 21: "dut.swclk"}, initial=((0, "channel.{}.idle", 30, bytes([2])),), changeable=False),
        own_channels=[24, 25])
    ep, hst, st = open_bench(profile)
    assert not st.changeable() and ep.parked[30] == 2
    assert st.boot == {(CORE, label(20)): "dut.swdio", (CORE, label(21)): "dut.swclk", (CORE, idle(30)): "pull-down"}
    with pytest.raises(h.Rejected) as e:
        st.set_named(CORE, {label(20): "x"})
    assert e.value.result.detail == m.UNKNOWN_OPERATION


def test_labels_are_unique_but_for_case_and_kept_as_written():
    """core §13.8: a label equal to another channel's but for ASCII case is refused cause 5 with the channel; one set
    may move a label; labels come back as written; a save with two such labels keeps the lower channel's."""
    ep, hst, st = open_bench()
    st.set_named(CORE, {label(20): "V003.nrst"})
    with pytest.raises(h.Unavailable) as e:
        st.set_named(CORE, {label(22): "v003.NRST"})
    assert _cause(e) == ("held_by_settings", [22])
    st.set_named(CORE, {label(20): "LED", label(22): "V003.nrst"})
    assert user(st)[(CORE, label(22))] == "V003.nrst"
    ep.load_settings([(0, "channel.{}.label", 27, b"PORT1"), (0, "channel.{}.label", 26, b"port1")])
    shown = {n: v for c, n, v in st.show()}
    assert shown[label(26)] == "port1" and label(27) not in shown
    assert st.state().storage == "partial"


# ---- the channel items (core §13.8) ------------------------------------------------------------------------------

def test_a_plan_naming_a_disabled_channel_is_held_by_settings():
    ep, hst, st = open_bench()
    st.set_named(CORE, {disable(20): True})
    with pytest.raises(h.Rejected) as e:
        hst.call(core.plan_fn(hst), core.OP_PLAN_APPLY,
                 m.tlv(endpoint.ROLE_ASSIGNMENT, struct.pack("<HBH", 4, 1, 20), critical=True))
    assert _cause(e) == ("held_by_settings", [20])
    with pytest.raises(core.PinsTaken) as e2:                                 # the client names the setting
        core.plan_apply(hst, [(4, 1, 20)])
    assert "disabled" in e2.value.holders[0][1]


def test_an_attach_or_a_scan_naming_a_disabled_channel():
    ep, hst, st = open_bench()
    st.set_named(CORE, {disable(5): True})
    wire = riscv.Wire(hst, "oep.wire.rvswd")
    with pytest.raises(h.Rejected) as e:
        wire.attach(pins=(4, 5))
    assert _cause(e) == ("held_by_settings", [5])
    with pytest.raises(h.Rejected) as e:
        wire.scan([(4, 5)])
    assert _cause(e) == ("held_by_settings", [5])
    conn, _ = wire.attach(pins=(2, 3))                                        # another pair: as before
    assert conn in ep.conns


def test_an_attach_reset_on_a_disabled_channel():
    """core §13.8, debug §3: the reset line an attach names is held by the settings when disabled (cause 5)."""
    ep = endpoint.Endpoint(virtual_bench.esp32_v003(), Clock())
    hst = h.Host(lambda b: ep.handle(b, 0))
    hst.open(3000)
    settings.Settings(hst).set_named(CORE, {disable(23): True})
    with pytest.raises(h.Rejected) as e:
        riscv.Wire(hst, "oep.wire.swio").attach_under_reset(23)
    assert _cause(e) == ("held_by_settings", [23])


def test_gpio_on_a_disabled_channel():
    ep, hst, st = open_bench()
    st.set_named(CORE, {disable(30): True})
    gpio = fixture.Gpio(hst, 4)
    with pytest.raises(h.Rejected) as e:
        gpio.read([30])
    assert _cause(e) == ("held_by_settings", [30])


def test_disabling_a_channel_in_use_is_pin_in_use():
    ep, hst, st = open_bench()
    core.plan_apply(hst, [(4, 1, 30)])
    with pytest.raises(h.Rejected) as e:
        st.set_named(CORE, {disable(30): True})
    assert _cause(e) == ("pin_in_use", [30])
    core.plan_release(hst, [4])
    st.set_named(CORE, {disable(30): True})
    assert ep.disabled == {30}
    st.set_named(CORE, {disable(30): False})                                  # false: enabled again
    assert ep.disabled == set()


def test_unset_enables_it_again_and_parks_it():
    ep, hst, st = open_bench()
    st.set_named(CORE, {disable(20): True})
    ep.parked.pop(20, None)
    st.unset_named(CORE, [disable(20)])
    assert ep.parked[20] == 0
    core.plan_apply(hst, [(4, 1, 20)])
    assert (4, 1, 20) in ep.plan


def test_output_idle_on_an_input_only_channel_or_a_missing_pull_is_unsupported():
    ep, hst, st = open_bench()
    ep.input_only.add(40)
    ep.no_pull[41] = {1}
    with pytest.raises(h.Unsupported):
        st.set_named(CORE, {idle(40): "high"})
    with pytest.raises(h.Unsupported):
        st.set_named(CORE, {idle(41): "pull-up"})
    st.set_named(CORE, {idle(40): "pull-down", idle(41): "pull-down"})


def test_an_idle_set_while_the_channel_is_in_use_applies_when_it_is_free():
    ep, hst, st = open_bench()
    core.plan_apply(hst, [(4, 1, 30)])
    ep.parked.pop(30, None)
    st.set_named(CORE, {idle(30): "pull-up"})
    assert 30 not in ep.parked
    core.plan_release(hst, [4])
    assert ep.parked[30] == 1
    st.unset_named(CORE, [idle(30)])
    assert ep.parked[30] == 0                                                 # free: Hi-Z at once


def test_describe_lists_the_items_and_their_choices():
    ep, hst, st = open_bench(virtual_bench.p4_x035)
    cat = st.catalog()
    assert [it.name for it in cat.items[0]][:3] == ["channel.{}.label", "channel.{}.idle", "channel.{}.disable"]
    assert sorted(cat.items[0][1].choices.values()) == sorted(k.replace("_", "-") for k in endpoint.IDLE_MODE)
    assert cat.netif == {1: "ethernet"} and cat.channel[14] == "GPIO14"
    assert {cat.category[fn] for fn in cat.items if cat.items[fn]} >= {"core", "oep.wire.rvswd/0", "oep.fixture.uart/0",
                                                                         "oep.fixture.uart/1", "oep.target.console/0"}
    before = core.describe(hst, 4)
    st.set_named(CORE, {disable(30): True})
    assert core.describe(hst, 4) == before                                    # declarations only (core §7.3)


# ---- the save and the boot (core §13.7) ---------------------------------------------------------------------------

def test_save_state_and_the_next_boot():
    ep, hst, st = open_bench()
    st.set_named(CORE, {disable(20): True, idle(21): "pull-down", label(22): "X"})
    assert st.state().storage == "none" and st.needs_save()
    assert st.save() == 2
    assert st.state() == settings.State("applied", 2, None) and not st.needs_save()
    ep.reboot(0x4321)
    assert ep.disabled == {20} and 20 not in ep.parked and ep.parked[21] == 2
    hst2 = h.Host(lambda b: ep.handle(b, 1))
    hst2.open(3000)
    st2 = settings.Settings(hst2)
    assert st2.state() == settings.State("applied", 1, None) and st2.get()[0] == 1
    assert st2.show() == st.show()                                            # every value, the initial ones too


def test_a_saved_value_this_firmware_cannot_take_is_left_out():
    ep, hst, st = open_bench()
    ep.load_settings([(0, "channel.{}.idle", 21, b"\x01"), (0, "channel.{}.idle", 24, b"\x01"),   # 24: the probe's own
                      (0, "channel.{}.disable", 21, b"\x01")])
    assert ep.storage_state == 3 and ep.storage_reason == 2
    assert ep.disabled == {21} and (CORE, idle(21)) not in user(st)          # disable wins over idle


def test_a_save_past_storage_is_cause_3_before_anything():
    ep, hst, st = open_bench()
    st.set_named(CORE, {label(n): f"{n:02d}" + "x" * 28 for n in range(26, 50)})   # labels are unique (§13.8)
    ep.storage_max = 100
    with pytest.raises(h.Unavailable) as e:
        st.save()
    assert e.value.cause == "storage_full" and st.state().storage == "none"


@pytest.mark.parametrize("fault, after", [("old", ("applied", 2)), ("none", ("none", 0)), ("unreadable", ("unreadable", 0))])
def test_a_failed_save(fault, after):
    ep, hst, st = open_bench()
    st.set_named(CORE, {label(20): "A"})
    st.save()
    st.set_named(CORE, {label(20): "B"})
    ep.storage_fault = fault
    with pytest.raises(h.Failed):
        st.save()
    state = st.state()
    assert (state.storage, state.saved_generation) == after and user(st)[(CORE, label(20))] == "B"


def test_a_save_by_name_survives_moved_fns():
    """The save names its category by the interface's name and instance (core §13.1): a firmware with its fns
    renumbered applies the same values (here an fn reference: the console pass-through's wire)."""
    ep, hst, st = open_bench(virtual_bench.p4_x035)
    port = next(k for k, v in ep.transports.items() if v in virtual_bench.SERIAL_KINDS)
    route = st.catalog().route[port]
    st.set_named("oep.target.console/0", {f"passthrough.{route}.wire": "oep.wire.rvswd/0",
                                          f"passthrough.{route}.swdio": "GPIO2", f"passthrough.{route}.swclk": "GPIO54",
                                          f"passthrough.{route}.mechanism": "dmseq"})
    st.save()
    saved = dict(ep.saved)
    assert (("oep.target.console", 0), "passthrough.{}.wire", port) in saved
    assert saved[(("oep.target.console", 0), "passthrough.{}.wire", port)] == ("oep.wire.rvswd", 0)


# ---- the sets of USB transports (transports §3.1) ----------------------------------------------------------------

def test_usb_transports_offers_named_sets_and_waits_for_the_restart(monkeypatch):
    """transports §3.1: usb.transports is the core's enum without a key, taking effect at a restart; only the sets offered
    can be chosen; a set is named by its transports' short names (a count after a kind there twice or more), holds
    vendor bulk or HID, and nothing but the USB device's OEP transports."""
    monkeypatch.setattr(virtual_bench, "CORE_ITEMS", virtual_bench.CORE_ITEMS + virtual_bench.USB_ITEMS)
    ep, hst, st = open_bench(virtual_bench.p4_x035)
    (item,) = [i for i in st.catalog().items[0] if i.name == "usb.transports"]
    assert (item.form, item.key_kind) == ("enum", "none")
    assert item.flags & reg.CORE.enum["setting_flag"]["restart"]
    names = set(item.choices.values())
    for name in names:
        parts = name.split("-")
        assert all(re.fullmatch(r"bulk|hid|cdc([2-9]|[1-9][0-9]+)?", part) for part in parts), name
        assert {"bulk", "hid"} & set(parts) and len({part.rstrip("0123456789") for part in parts}) == len(parts), name
    before = [v for t, v in core.describe(hst, 0) if t == reg.CORE.tlv["describe"]["transport"]]
    assert "usb.transports" not in {n for c, n, v in st.show()}              # no value: the probe's default set
    chosen = sorted(names)[0]
    st.set_named(CORE, {"usb.transports": chosen})
    assert (CORE, "usb.transports", chosen) in st.show()
    assert [v for t, v in core.describe(hst, 0) if t == reg.CORE.tlv["describe"]["transport"]] == before
    with pytest.raises(h.Unsupported):                                       # a set it does not offer
        st.set([(0, ep.setting_number("usb.transports"), 0, bytes([max(item.choices) + 1]))])


# ---- the network (transports §7) ------------------------------------------------------------------------------------

def test_wifi_off_without_entries_dhcp_without_ipv4():
    ep = endpoint.Endpoint(virtual_bench.esp32_v003(), Clock())
    hst = h.Host(lambda b: ep.handle(b, 0))
    hst.open(3000)
    st = settings.Settings(hst)
    net = st.network()
    assert [(n.netif, n.state) for n in net.netifs] == [("wifi", "off")]
    st.set_named(CORE, {"wifi.0.ssid": "lab", "wifi.0.passphrase": "password1"})
    row = st.network().netifs[0]
    assert row.state == "up" and row.entry == 0 and row.address == "192.168.1.23/24"


def test_the_passphrase_is_a_secret():
    ep = endpoint.Endpoint(virtual_bench.esp32_v003(), Clock())
    hst = h.Host(lambda b: ep.handle(b, 0))
    hst.open(3000)
    st = settings.Settings(hst)
    st.set_named(CORE, {"wifi.0.ssid": "lab", "wifi.0.passphrase": "password1"})
    shown = {n: v for c, n, v in st.show()}
    assert shown["wifi.0.passphrase"] == {"secret": True}
    (v,) = [v for v in st.get()[1] if v.number == ep.setting_number("wifi.{}.passphrase")]
    assert v.data == b""
    st.set([(0, v.number, 0, b"")])                                          # 0 bytes: kept
    assert st.network().netifs[0].state == "up"
    with pytest.raises(h.Rejected) as e:
        st.set([(0, v.number, 1, b"")])                                      # nothing there to keep: malformed
    assert e.value.result.detail == m.MALFORMED
    for bad in ("short", "x" * 64):
        with pytest.raises(h.Rejected) as e:
            st.set_named(CORE, {"wifi.1.passphrase": bad})
        assert e.value.result.detail == m.MALFORMED


@pytest.mark.parametrize("values", [{"ipv4.wifi.address": "127.0.0.1"}, {"ipv4.wifi.address": "0.0.0.0"},
                                    {"ipv4.wifi.prefix": 33}, {"ipv4.wifi.prefix": 0}])
def test_an_ipv4_value_a_host_cannot_have_is_malformed(values):
    ep = endpoint.Endpoint(virtual_bench.esp32_v003(), Clock())
    hst = h.Host(lambda b: ep.handle(b, 0))
    hst.open(3000)
    with pytest.raises(h.Rejected) as e:
        settings.Settings(hst).set_named(CORE, values)
    assert e.value.result.detail == m.MALFORMED


def test_static_ipv4_and_a_change_in_use_reconnects():
    ep = endpoint.Endpoint(virtual_bench.esp32_v003(), Clock())
    hst = h.Host(lambda b: ep.handle(b, 0))
    hst.open(3000)
    st = settings.Settings(hst)
    st.set_named(CORE, {"wifi.0.ssid": "lab", "wifi.0.passphrase": "password1"})
    st.set_named(CORE, {"ipv4.wifi.mode": "static", "ipv4.wifi.address": "192.168.1.50", "ipv4.wifi.prefix": 24})
    assert st.network().netifs[0].address == "192.168.1.50/24" and ep.reconnects[1] == 1
    st.unset_named(CORE, ["ipv4.wifi.address"])                             # static without an address: none
    row = st.network().netifs[0]
    assert row.state == "waiting" and row.reason == "no_address"


def test_a_netif_past_the_list_is_unsupported():
    """core §7.7: a netif key is its place in fn 0's netif list (from 1); 0 or one past the list is refused unsupported."""
    ep = endpoint.Endpoint(virtual_bench.esp32_v003(), Clock())
    hst = h.Host(lambda b: ep.handle(b, 0))
    hst.open(3000)
    st = settings.Settings(hst)
    number = ep.setting_number("ipv4.{}.mode")
    for key in (0, len(st.catalog().netif) + 1):
        with pytest.raises(h.Unsupported):
            st.set([(0, number, key, b"\x00")])
    st.set([(0, number, 1, b"\x00")])


def v003_settings():
    ep = endpoint.Endpoint(virtual_bench.esp32_v003(), Clock())
    hst = h.Host(lambda b: ep.handle(b, 0))
    hst.open(3000)
    return ep, settings.Settings(hst)


def test_an_ssid_is_1_to_32_bytes():
    """transports §7.1: wifi.{}.ssid is text of 1-32 bytes; another length is malformed (core §13.3)."""
    ep, st = v003_settings()
    for bad in ("", "x" * (reg.LIMITS["wifi_ssid_max_bytes"] + 1)):
        with pytest.raises(h.Rejected) as e:
            st.set_named(CORE, {"wifi.0.ssid": bad})
        assert e.value.result.detail == m.MALFORMED
    st.set_named(CORE, {"wifi.0.ssid": "x" * reg.LIMITS["wifi_ssid_max_bytes"]})


def test_a_passphrase_without_an_ssid_is_not_used():
    """transports §7.1: an entry's passphrase without its ssid is not used - with no ssid at all, Wi-Fi stays off."""
    ep, st = v003_settings()
    st.set_named(CORE, {"wifi.1.passphrase": "password1"})
    assert st.network().netifs[0].state == "off"


def test_the_entries_are_tried_in_key_order_and_the_first_that_connects_is_used():
    """transports §7.1: entries with an ssid are tried from the lowest key; the first to get an address is used."""
    ep, st = v003_settings()
    st.set_named(CORE, {"wifi.0.ssid": "elsewhere", "wifi.1.ssid": "lab", "wifi.1.passphrase": "password1",
                        "wifi.2.ssid": "lab", "wifi.2.passphrase": "password1"})
    assert (st.network().netifs[0].state, st.network().netifs[0].entry) == ("up", 1)


def test_dhcp_keeps_the_static_values_but_does_not_use_them():
    """transports §7.2: in dhcp the address, prefix, gateway and dns values stay but are not used."""
    ep, st = v003_settings()
    st.set_named(CORE, {"wifi.0.ssid": "lab", "wifi.0.passphrase": "password1", "ipv4.wifi.address": "10.9.8.7",
                        "ipv4.wifi.prefix": 8})
    assert st.network().netifs[0].address == "192.168.1.23/24"
    assert user(st)[(CORE, "ipv4.wifi.address")] == "10.9.8.7"


def test_a_gateway_outside_the_prefix_gets_no_address():
    """transports §7.2: static with a gateway outside the address's prefix: the netif gets no address (state 3, reason 3)."""
    ep, st = v003_settings()
    st.set_named(CORE, {"wifi.0.ssid": "lab", "wifi.0.passphrase": "password1", "ipv4.wifi.mode": "static",
                        "ipv4.wifi.address": "192.168.1.50", "ipv4.wifi.prefix": 24, "ipv4.wifi.gateway": "192.168.2.1"})
    row = st.network().netifs[0]
    assert (row.state, row.reason) == ("waiting", "no_address")
    st.set_named(CORE, {"ipv4.wifi.gateway": "192.168.1.1"})
    assert st.network().netifs[0].state == "up"


def test_the_network_op_only_with_netifs():
    ep, hst, st = open_bench()                                               # p4-bench: no netif
    assert not st.offers("network")
    with pytest.raises(h.Rejected) as e:
        hst.request(0, settings.OP["network"], b"", locked=False)
    assert e.value.result.detail == m.UNKNOWN_OPERATION


# ---- the settings file (settings file §3, §4) -----------------------------------------------------------------------

def test_export_and_import_through_another_probe():
    ep, hst, st = open_bench(virtual_bench.p4_x035)
    st.set_named(CORE, {label(14): "NRST", idle(14): "pull-up", disable(30): True})
    st.set_named("oep.wire.rvswd/0", {"channel.GPIO2.hold": False})
    doc = st.export()
    assert doc["settings"] == {CORE: {label(2): "x035.swdio", label(14): "NRST", label(54): "x035.swclk", idle(14): "pull-up",
                                      disable(30): True},                     # every value, the initial ones too
                               "oep.wire.rvswd/0": {"channel.GPIO2.hold": False}}
    assert doc["probe"]["unit_id"] == "fafe00000035"
    ep2, hst2, st2 = open_bench(virtual_bench.p4_x035)
    st2.set_named(CORE, {label(15): "OLD"})
    doc2 = json.loads(json.dumps(doc))
    doc2["settings"]["io.example.gone/0"] = {"x": 1}
    plan = st2.plan_import(doc2)
    assert plan.unresolved == [("io.example.gone/0", "x")] and len(plan.sets) == 4 and len(plan.unsets) == 1
    st2.apply_import(plan)
    assert user(st2) == user(st)


FILE_VECTORS = json.loads((pathlib.Path(__file__).parent / "vectors" / "settings_file.json").read_text())


def vector_catalog(probe) -> settings.Catalog:
    """A case's probe: fn 0's describe TLVs and each listed fn's."""
    tlvs = lambda s: m.split_tlvs(bytes.fromhex(s))
    return settings.Catalog(tlvs(probe["fn0_describe_tlvs_hex"]),
                            [(e["fn"], e["name"], e["instance"], tlvs(e["describe_tlvs_hex"])) for e in probe["list"]])


@pytest.mark.parametrize("case", FILE_VECTORS["export"], ids=lambda c: c["name"])
def test_settings_file_export_vectors(case):
    """settings file §2, §3: the values get gives, written with the probe's names."""
    values = settings.values_from([bytes.fromhex(case["get_values_hex"])])
    memo, left_out = settings.memo_file([(bytes.fromhex(o["name_hex"]), bytes.fromhex(o["data_hex"]), o["crc"])
                                         for o in case["memo_objects"]])
    assert settings.export_file(vector_catalog(case["probe"]), values, memo) == case["file"]
    assert [n.hex() for n in left_out] == case["memo_not_written_hex"]


@pytest.mark.parametrize("case", FILE_VECTORS["import"], ids=lambda c: c["name"])
def test_settings_file_import_vectors(case):
    """settings file §4: a file into a probe with other numbers - what to set and unset, the secrets it does not hold,
    what does not resolve."""
    held = (case["memo_max_object"], [(bytes.fromhex(o["name_hex"]), o["size"], o["crc"]) for o in case["current_memo"]])
    plan = settings.plan_import(vector_catalog(case["probe"]),
                                settings.values_from([bytes.fromhex(case["current_values_hex"])]), case["file"], held)
    assert [(fn, n, k, d.hex()) for fn, n, k, d in plan.sets] == [
        (r["fn"], r["number"], r["key"], r["data_hex"]) for r in case["expected_set"]]
    assert plan.unsets == [(r["fn"], r["number"], r["key"]) for r in case["expected_unset"]]
    assert plan.secret_without_value == [tuple(r) for r in case["secret_without_value"]]
    assert plan.unresolved == [tuple(r) for r in case["unresolved"]]
    assert [n.hex() for n in plan.memo_deletes] == case["expected_memo_delete_hex"]
    assert [(n.hex(), d.hex()) for n, d in plan.memo_writes] == [(r["name_hex"], r["data_hex"])
                                                                   for r in case["expected_memo_write"]]


def test_unset_all_then_save_empties_the_storage():
    ep, hst, st = open_bench()
    st.set_named(CORE, {disable(20): True})
    st.save()
    st.unset_all()
    st.save()
    assert ep.saved == {} and st.state().storage == "applied"


def test_a_label_given_at_boot_on_a_board_whose_wire_takes_any_pins():
    """rp2350-pins declares the core's items too: a label given as saved (virtual_bench_serve --label) names a port."""
    ep, hst, st = open_bench(virtual_bench.rp2350_pins)
    ep.load_settings([(0, "channel.{}.label", 2, b"bench-a.swdio")])
    assert user(st) == {(CORE, label(2)): "bench-a.swdio"}
    assert settings.find_line(hst, "swdio", "bench-a") == 2
    with pytest.raises(ValueError, match="declares no item"):
        ep.load_settings([(0, "channel.{}.colour", 2, b"x")])


# ---- the command ---------------------------------------------------------------------------------------------------

def _cli_bench(monkeypatch, profile=virtual_bench.p4_bench):
    ep, hst, st = open_bench(profile)

    class FakeLink:
        def close(self):
            pass
    hst.link = FakeLink()
    hst.end()
    monkeypatch.setattr(cli.link, "open_host", lambda target, **kw: hst)
    return ep, hst, st


def test_the_command(capsys, monkeypatch, tmp_path):
    ep, hst, st = _cli_bench(monkeypatch)
    assert cli.main(["settings", "set", "x", CORE, f"{disable(40)}=true", f"{label(41)}=DUT RX", "--save"]) == 0
    assert ep.disabled == {40} and ep.saved is not None
    out = capsys.readouterr().out
    assert "set: generation 2" in out and "saved: generation 2" in out
    assert cli.main(["settings", "show", "x"]) == 0
    out = capsys.readouterr().out
    assert f"core {label(41)} = \"DUT RX\"" in out and "storage: applied" in out
    path = tmp_path / "jig.oep-settings.json"
    assert cli.main(["settings", "export", "x", str(path)]) == 0
    assert json.loads(path.read_text())["settings"][CORE][disable(40)] is True
    assert cli.main(["settings", "unset", "x", CORE, disable(40)]) == 0 and ep.disabled == set()
    assert cli.main(["settings", "import", "x", str(path), "--yes"]) == 0 and ep.disabled == {40}
    assert cli.main(["settings", "unset", "x", "--all", "--save"]) == 0 and ep.saved == {}
    assert cli.main(["settings", "set", "x", CORE, "channel.GPIO99.label=x"]) == 2


def _memo_area(objects: dict, max_object=2048):
    """An oep.probe.memo of the in-memory probe of test_memo (its ops on a dict of name -> (data, crc))."""
    from test_memo import FakeProbe
    fake = FakeProbe()
    fake.objects = dict(objects)
    mm = memo.Memo.__new__(memo.Memo)
    mm.h, mm.fn, mm.max_object, mm.max_objects = fake, 7, max_object, 64
    return mm, fake


def test_the_file_carries_the_memo_area():
    """settings file §2.4, §3, §4: export writes every memo object (a torn one left out), import into another probe
    deletes what the file lacks and writes what differs, a file without memo leaves the memo area alone, and a probe
    without one lists the file's objects as unresolved."""
    rec = b'{"target":"ch32x035-1a2b3c4d"}'
    ep, hst, st = open_bench()
    mm, _ = _memo_area({b"oep.probe.memo/port/x035": (rec, memo.crc32(rec)),
                        b"io.github.example.bench/blob": (b"\0\xff", memo.crc32(b"\0\xff")),
                        b"io.github.example.bench/torn": (b"abc", memo.crc32(b"abd"))})
    st.memo = lambda: mm
    doc, left_out = st.export_all()
    assert doc[settings.MEMO] == {"oep.probe.memo/port/x035": rec.decode(), "io.github.example.bench/blob": {"bytes": "00ff"}}
    assert left_out == [b"io.github.example.bench/torn"]

    ep2, hst2, st2 = open_bench()
    mm2, fake2 = _memo_area({b"oep.probe.memo/port/x035": (rec, memo.crc32(rec)),
                             b"io.github.example.bench/old": (b"o", memo.crc32(b"o"))})
    st2.memo = lambda: mm2
    plan = st2.plan_import(json.loads(json.dumps(doc)))
    assert plan.memo_deletes == [b"io.github.example.bench/old"]
    assert plan.memo_writes == [(b"io.github.example.bench/blob", b"\0\xff")]    # the port record is there already
    st2.apply_import(plan)
    assert {n: d for n, (d, _) in fake2.objects.items()} == {b"oep.probe.memo/port/x035": rec,
                                                              b"io.github.example.bench/blob": b"\0\xff"}

    del doc[settings.MEMO]
    plan = st2.plan_import(doc)
    assert not plan.memo_deletes and not plan.memo_writes and not plan.unresolved

    st2.memo = lambda: None
    plan = st2.plan_import({**doc, settings.MEMO: {"a/b": "x"}})
    assert plan.unresolved == [(settings.MEMO, "a/b")] and not plan.memo_writes
    with pytest.raises(ValueError):
        settings.check_file({**doc, settings.MEMO: {"a/b": 1}})


# ---- the label convention (host guide §5.3) -------------------------------------------------------------------------

def test_find_line_by_labels():
    """host guide §5.3: port S's line N by the label S.N, ignoring ASCII case; without a port, the only one named."""
    labels = [(20, "a.nrst"), (21, "B.nrst"), (22, "power_hi"), (23, "My Port.swdio")]
    assert settings.ports_named(labels) == ["a", "B"]                      # as written; the others name no port
    assert settings.find_line(labels, "nrst", "A") == 20 and settings.find_line(labels, "NRST", "b") == 21
    assert settings.find_line(labels, "nrst") is None                       # two ports: say which
    assert settings.find_line([(5, "V003.NRST")], "nrst") == 5              # one port: the tool's shortcut
    assert settings.find_line([(5, "NRST")], "nrst") is None                # a bare name names no port's line


def test_find_line_reads_the_probe_labels():
    ep = endpoint.Endpoint(virtual_bench.esp32_v003(), Clock())
    hst = h.Host(lambda b: ep.handle(b, 0))
    hst.open(3000)
    assert settings.find_line(hst, "nrst", "v003") == 23 and settings.find_line(hst, "nrst") == 23
