"""The pre-release hardware test (oep-spec docs/release-testing.ja.md §3), per board in OEP_HW_BOARDS, in this order:

  flash        the firmware (OEP_PROBE_DIR build or OEP_PROBE_VERSION release) onto the board, wait for its boot
  identity     confirm / list / describe: a new boot_id, the expected firmware string, the expected model; no list entry
               is fn 0 (the core has no name); clock (core §7.7): its boot_id, the shortest of 4 round trips recorded
  required     what every probe must give and a lock-free look can check (core §1.2, §7.1, §7.5): dump's MISSING
  config       the settings (core §13) set / get / save / state / unset with a label and a disable, a reboot in between
               (oep.probe.restart when the probe lists it - on a USB probe only with OEP_HW_RESTART=1 -, else a bridge
               board's EN line), and the export / import of the settings file across it
  network      fn 0's network (when the probe lists a netif): its state; with OEP_WIFI_SSID_<n> /
               OEP_WIFI_PASS_<n> the Wi-Fi entries set and saved (bench settings, left on the probe) and the link waited
               for (OEP_HW_WIFI_WAIT_S, 30 s) - the ssid, passphrase and address never recorded
  wire         scan, attach (with the reset TLV when OEP_HW_RESET names the line), halt -> read_block -> resume 50x
               with s0 / s1 / a0 / a1 read before and after each block op       (only with OEP_HW_TARGET)
  rp2_swd      an RP2040 / RP2350 over SWD: attach, halt, registers and SRAM read twice the same, resume; with
               OEP_HW_RP2_IMAGE its flash written, verified, rebooted, the core running        (only with OEP_HW_RP2)
  gpio         fixture gpio set / read on two free channels (outputs read back, pull-up / pull-down levels)
  uart         fixture uart configure / status (a loopback write / read with OEP_HW_UART_LOOP=rx,tx)
  capture      fixture logic: a one-shot at the lowest declared rate over a 10 ms window on the two free channels,
               pulled up then down through fixture gpio on the same pins -> all ones, then all zeros
  capture_analog  fixture analog (when listed): a one-shot on a free ADC channel at the lowest rate, the widest frontend
  capture_group   fixture capture-group (when listed): logic + analog bound and started together, both read back
  capture_external_clock  logic on an external clock (when declared): a PWM on a free channel the clock, the other one
               driven high / low the data; a qualifier; format 3's deltas when declared
  capture_glitch_filter   logic's glitch filter (when declared): short PWM pulses seen without it, none through it
  capture_analog_format_2 analog format 2 (when declared): minmax and sum over D 16 consistent
  i2c_target   fixture i2c-target (when listed): configure 0x42 / status / preload a queue / configure again / release
  spi_target   fixture spi-target (when listed): configure / status / arm one transaction / configure again / release
  console      target console on the wire connection, mechanism dmseq: open, read for 1 s, close   (only with OEP_HW_TARGET)
  port_speed   linktest.matrix at the speed in force and the board's candidate rates (OEP_HW_RATES), in / out /
               duplex, in flight 1 and the probe's max, one frame size; verdict: one at a time <= 1 % broken + lost
               (a UART bridge whose oep.probe.link sets port_speed in its ops)
  session      lease expiry -> no_session (released, no resume), a force takeover locks the old id out, its end
               leaves both ids no_session

Every test skips when the flash step failed, and a fixture test when the board table gives it no free channel (a jig
whose pins all go to its target). Measurements go to the run's record (tests/hw/results/)."""
from __future__ import annotations

import dataclasses
import os
import struct
import time

import pytest

import json

from oep_client import (capture, capture_blocks, catalog, stimulus, console as console_mod, core, dump, fixture, host as h, link, linktest,
                        message as m, registry as reg, riscv, rp2040_swd, settings)

from . import boards, firmware as fwmod, flash, record

pytestmark = pytest.mark.hw

GPIO_ROLE_LINE = reg.FIXTURE_GPIO.enum["role"]["line"]
UART_RX, UART_TX = reg.FIXTURE_UART.enum["role"]["rx"], reg.FIXTURE_UART.enum["role"]["tx"]
CAPTURE_WINDOW_S = 0.01          # the capture tests' window: samples = rate x this (at least CAPTURE_MIN_SAMPLES)
CAPTURE_MIN_SAMPLES = 16
CAPTURE_BYTES_MAX = 16384        # a segment longer than this is cut (a 115200 bps link reads 11 KB/s)
I2C_ADDRESS = 0x42
# port_speed verdict (the port_speed procedure (README)): a one-at-a-time cell at a raised rate fails when broken + lost >= 3 and its ratio is
# over max(2 x the same cell's ratio at the boot speed, this floor). The floor is a measured 5 %.
ERROR_RATE_FLOOR = float(os.environ.get("OEP_HW_ERROR_MAX", "") or 0.05)
MIN_BAD_FRAMES = 3


def _env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, "") or default)


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "") not in ("", "0")


# ---- 1. flash ----------------------------------------------------------------------------------------------------------

def test_flash(run: record.Run):
    board = run.board
    rec = run.record("flash", port=run.port)
    if board.kind != "virtual":
        run.firmware["before"] = run.peek()
    try:
        if board.kind == "virtual":
            fw = fwmod.Firmware({"kind": "on-board", "why": "virtual bench"}, None)
        elif board.tcp:
            fw = fwmod.Firmware({"kind": "on-board", "why": "a TCP board: flashed through its serial / USB entry"}, None)
        else:
            fw = fwmod.obtain(board.profile)
    except fwmod.FirmwareError as e:
        run.flash_failed = f"firmware: {e}"
        rec["error"] = str(e)
        pytest.fail(str(e))
    run.firmware["source"] = fw.source
    run.firmware["expected"] = fw.version
    run.firmware["flashed"] = False
    if fw.source["kind"] == "on-board":
        rec["skipped"] = "nothing flashed: " + fw.source["why"]
    else:
        try:
            if board.kind == "esp32":
                rec.update(flash.flash_esp32(board.flash_port or run.port, fw.image_for("esp32")))
            elif board.kind == "esp32-usb":                         # esptool through the bridge, the chip by its profile
                rec.update(flash.flash_esp32(board.flash_port, fw.image_for("esp32"), chip=board.profile))
            elif board.kind == "esp32p4-usj":                       # the P4's own USB-Serial/JTAG: esptool, as a bridge
                rec.update(flash.flash_esp32_app(board.flash_port or run.port, fw.image_for("esp32p4")))
            elif board.kind == "esp32p4":
                rec.update(flash.flash_p4(board.unit_id, fw.image_for("esp32p4"), board.usbip_busid))
            elif board.kind == "rp2":
                try:                                                      # the CDC port of the USB serial = unit_id
                    cdc = boards.cdc_port(board.unit_id)
                except FileNotFoundError:
                    cdc = None                                            # none: the board is in BOOTSEL already
                rec.update(flash.flash_rp2(cdc, fw.image_for("rp2"), board.unit_id))
            else:
                pytest.fail(f"no flasher for board kind {board.kind!r}")
            run.firmware["flashed"] = True
        except flash.FlashSkipped as e:
            rec["skipped"] = str(e)
            run.firmware["expected"] = None          # whatever is on the board: recorded, not compared
            run.firmware["source"] = {"kind": "on-board", "why": str(e), "wanted": fw.source}
        except (flash.FlashError, fwmod.FirmwareError) as e:
            run.flash_failed = str(e)
            rec["error"] = str(e)
            pytest.fail(str(e))
    t0 = time.monotonic()
    hst = run.connect(timeout_s=45.0)
    info = record.probe_info(hst)
    run.firmware["after"] = info
    rec["boot_seconds"] = round(time.monotonic() - t0, 1)
    rec["firmware_after"] = info.get("firmware")


# ---- 2. confirm / list / describe ------------------------------------------------------------------------------------------

def test_identity(run: record.Run):
    hst = run.require()
    limits = hst.confirm()
    entries = core.list_entries(hst)
    info = record.probe_info(hst)
    rec = run.record("identity", boot_id=info["boot_id"], firmware=info.get("firmware"), model=info.get("model"),
                     unit_id=info.get("unit_id"), chip=info.get("chip"), revision=limits["revision"],
                     max_frame=limits["max_frame"], max_inflight=limits["max_inflight"],
                     interfaces=[f"{e.fn}:{e.name}@{e.revision}" for e in entries])
    assert limits["revision"] >= 1, "not a v1 probe"
    total, raw = catalog.unpack_list_result(hst.request(m.CORE_FN, m.OP_LIST, catalog.pack_list_request(),
                                                        locked=False).payload)
    assert all(e.fn != m.CORE_FN for e in raw), "list returned fn 0 (the core has no name, core §7.2)"
    clock = hst.clock_best(4)
    rec.update(clock_uptime_ns=clock.uptime_ns, clock_round_trip_us=round(clock.round_trip_ns / 1000, 1))
    assert clock.boot_id == info["boot_id"], "clock's boot_id is not confirm's"
    if run.board.model:                                             # "": a TCP probe named by address only
        assert info.get("model") == run.board.model, f"model {info.get('model')!r}, expected {run.board.model!r}"
    before = run.firmware.get("before") or {}
    if run.firmware.get("flashed") and before.get("boot_id") is not None:
        rec["boot_id_before"] = before["boot_id"]
        assert info["boot_id"] != before["boot_id"], "boot_id did not change over the flash"
    expected = run.firmware.get("expected")
    rec["firmware_expected"] = expected
    if expected:
        assert info.get("firmware") == expected, f"firmware {info.get('firmware')!r}, expected {expected!r}"
    if run.board.unit_id:
        assert info.get("unit_id") == run.board.unit_id


def test_required(run: record.Run):
    """What every probe must give and this client can check without the lock (core §1.2, §7.1, §7.5; oep-spec
    docs/conformance.md section 1) - the list `oep dump` prints as MISSING (dump.required_of): fails naming each."""
    hst = run.require()
    call = lambda fn, op, payload: hst.request(fn, op, payload, locked=False).payload   # noqa: E731
    missing = dump.required_of(call, hst.confirm_range())
    run.record("required", missing=missing)
    assert not missing, f"{dump.MISSING_HEADING}: " + ", ".join(missing)


# ---- 3. the settings (core §13) ------------------------------------------------------------------------------------------

def test_config(run: record.Run):
    board = run.board
    hst = run.take()
    if not core.offers(hst, 0, settings.OP["get"]):
        pytest.skip("the probe offers no settings (fn 0 get)")
    st = settings.Settings(hst)
    cat = st.catalog()
    run.settings_before(st)                           # what restore_settings puts back, whatever happens below
    h0, values0 = st.get()
    rec = run.record("config", items=sum(len(v) for v in cat.items.values()), values_before=len(values0), generation_before=h0)
    assert any(it.name == "channel.{}.disable" for it in cat.items[0]), "the probe declares no channel.{}.disable"
    assert st.offers("save"), "the probe offers no save: nothing to keep over a reboot"
    label_ch, disable_ch = board.label or board.gpio[0], board.disable
    if not label_ch or not disable_ch:
        pytest.skip("the table gives this board no free channel to label and to disable (OEP_HW_DISABLE, OEP_HW_GPIO)")
    try:
        _config_steps(run, hst, st, rec, h0, label_ch, disable_ch)
    finally:
        # a failure, or a probe that did not come back: the label / disable and the storage go back as they were (the
        # probe opened again when it went away); what cannot be put back is recorded and printed with its commands
        if not run.restore_settings("config"):
            print(f"\n  config: settings left on the probe: {run.settings_left}")


def _config_steps(run: record.Run, hst: h.Host, st: settings.Settings, rec: dict, h0: int, label_ch: int,
                  disable_ch: int) -> None:
    board = run.board
    cat = st.catalog()
    label = f"channel.{cat.channel[label_ch]}.label"
    disable = f"channel.{cat.channel[disable_ch]}.disable"
    run.settings_changing("config", settings.CORE_CATEGORY, label)
    run.settings_changing("config", settings.CORE_CATEGORY, disable)
    h1 = st.set_named(settings.CORE_CATEGORY, {label: "HW-A", disable: True})
    h_items, _ = st.get()
    assert h_items == h1, "set's generation is not get's (core §13.5)"
    assert h1 != h0, "the generation did not move with the settings (core §13.5)"
    shown = {(c, n): v for c, n, v in st.show()}
    assert shown.get((settings.CORE_CATEGORY, label)) == "HW-A"
    assert shown.get((settings.CORE_CATEGORY, disable)) is True
    rec.update(generation_set=h1)
    # a plan naming the disabled channel is refused (unavailable, held by settings)
    gpio = fixture.Gpio(hst)
    with pytest.raises(h.Rejected) as e:
        core.plan_apply(hst, [(gpio.fn, GPIO_ROLE_LINE, disable_ch)])
    rec["disabled_refused_as"] = type(e.value).__name__
    assert isinstance(e.value, (core.PinsTaken, h.Unavailable))
    # export: the user's values by name (the settings file)
    doc = st.export()
    assert doc["settings"][settings.CORE_CATEGORY][label] == "HW-A" and doc["settings"][settings.CORE_CATEGORY][disable] is True
    # save, state
    run.settings_saving()
    assert st.needs_save(), "saved_generation already equals the new settings' generation before a save"
    h_saved = st.save()
    state = st.state()
    rec.update(generation_saved=h_saved, storage=state.storage, saved_generation=state.saved_generation)
    assert h_saved == h1 and state.storage == "applied" and state.saved_generation == h_saved, f"state after save: {state}"
    assert not st.needs_save(), "a save right after a save would write again (host guide §15)"
    # reboot: oep.probe.restart when the probe lists it (oep-if-restart: answers, then restarts; restart_probe waits up to
    # its restart_max_ms and confirms the new boot_id), else a bridge board's EN line through DTR / RTS (esptool's hard
    # reset); neither: skipped. On a USB probe oep.probe.restart only with OEP_HW_RESTART=1: an RP2350 and an ESP32-P4
    # restarted that way came back failing their device descriptor request until a replug (oep-probe-arduino
    # 0.0.29-dev+3c0cd99) - a firmware that takes its device off the bus first is what the opt-in tries.
    restart = core.find_all(hst, core.RESTART_NAME)
    usb_restart_skipped = bool(restart) and board.usb and not _env_flag("OEP_HW_RESTART")
    if usb_restart_skipped:
        restart = []
    if restart or board.resettable:
        if restart:
            before = hst.limits["boot_id"] if hst.limits else None
            max_ms, more_s = core.restart_max_ms(hst), record.reopen_s()
            t0 = time.monotonic()
            try:
                # restart_max_ms is all a host may retry for (oep-if-restart §2); OEP_HW_REOPEN_S opens a probe given up
                # that way again for that much more (a WSL host: usbipd attaches the re-enumerated device later)
                after = hst.restart_probe(reopen_s=more_s or None)
            except Exception as e:
                rec["reboot"] = {"how": "oep.probe.restart", "boot_id_before": before, "restart_max_ms": max_ms,
                                 "reopen_s": more_s, "error": f"{type(e).__name__}: {e}",
                                 "seconds": round(time.monotonic() - t0, 2)}
                run.lost = (f"not back {time.monotonic() - t0:.1f} s after oep.probe.restart (restart_max_ms {max_ms}, "
                            f"OEP_HW_REOPEN_S {more_s:g}): {e}")
                raise
            rec["reboot"] = {"how": "oep.probe.restart", "boot_id_before": before, "boot_id_after": after,
                             "restart_max_ms": max_ms, "reopen_s": more_s, "reopened": hst.restart_reopened,
                             "seconds": round(time.monotonic() - t0, 2)}
        else:
            flash.hard_reset(hst.link.stream)
            try:
                rec["reboot"] = dict(run.wait_reboot(), how="EN line")
            except Exception as e:
                rec["reboot"] = {"how": "EN line", "error": f"{type(e).__name__}: {e}"}
                run.lost = f"no confirm after the EN line reset: {e}"
                raise
        st = settings.Settings(hst)                  # numbers found again on the new boot
        state2 = st.state()
        h2, _ = st.get()
        rec.update(storage_after_reboot=state2.storage, saved_generation_after_reboot=state2.saved_generation,
                   generation_after_reboot=h2)
        # applied whole at boot: saved_generation 1, the generation 1 (core §13.5, §13.7)
        assert state2.storage == "applied" and state2.saved_generation == h2 == 1, f"saved settings not applied at boot: {state2}"
        assert st.export() == doc, "the settings after the reboot are not the ones saved"
        hst = run.take()
    elif usb_restart_skipped:
        rec["reboot"] = ("skipped: oep.probe.restart on a USB probe needs OEP_HW_RESTART=1 (a restart left the device "
                         "failing enumeration until a replug); the saved settings were not checked across a reboot")
        print(f"\n  config: reboot {rec['reboot']}")
    else:
        rec["reboot"] = "skipped: no oep.probe.restart and " + ("the virtual bench" if board.kind == "virtual"
                                                                else "no reset line from the host (a USB probe)")
    # unset both: the settings file's import puts them back, then unset again and save: back to what was there
    h3 = st.unset_named(settings.CORE_CATEGORY, [label, disable])
    shown = {(c, n) for c, n, v in st.show()}
    assert (settings.CORE_CATEGORY, label) not in shown and (settings.CORE_CATEGORY, disable) not in shown
    plan = st.plan_import(doc)
    assert not plan.unresolved and len(plan.sets) >= 2, f"the import of the export: {plan}"
    st.apply_import(plan)
    assert st.export() == doc, "the import did not put the exported values back"
    h3 = st.unset_named(settings.CORE_CATEGORY, [label, disable])
    run.settings_saving()
    h_saved2 = st.save()
    state3 = st.state()
    rec.update(generation_after_unset=h3, saved_generation_final=state3.saved_generation)
    assert h_saved2 == h3 and state3.saved_generation == h3
    core.plan_apply(hst, [(gpio.fn, GPIO_ROLE_LINE, disable_ch)])      # enabled again
    core.plan_release(hst, [gpio.fn])


# ---- 4. the wire -----------------------------------------------------------------------------------------------------------

def _scan_settled(wire, pairs, rec: dict, settle_s: float = 2.0):
    """scan, again every 0.1 s for up to settle_s while it finds nothing: a target the probe powers from an output idle
    (the third P4's CH32V003) is switched on at the probe's boot and answered nothing for about 0.1 s after a flash
    (2026-10-02). The tries are recorded."""
    t0 = time.monotonic()
    tries = 0
    while True:
        tries += 1
        found = wire.scan(pairs)
        if found or time.monotonic() - t0 >= settle_s:
            rec["scan_tries"] = tries
            return found
        time.sleep(0.1)


def _wire_for(hst, pins_text: str):
    """The wires the probe offers (the one to use first) and the pair OEP_HW_TARGET names: one pin (swdio alone) is a
    one-wire link, so oep.wire.swio goes first when the probe offers it (OEP_HW_WIRE=<name> picks one by name)."""
    wires = [e.name for e in core.list_entries(hst, "oep.wire")]
    assert wires, "the probe offers no oep.wire.* interface"
    pairs = None
    if pins_text:
        nums = [int(v, 0) for v in pins_text.split(",")]
        pairs = [(nums[0], nums[1] if len(nums) > 1 else 0xFFFF)]
    want = os.environ.get("OEP_HW_WIRE") or ("oep.wire.swio" if pairs and pairs[0][1] == 0xFFFF else "")
    if want:
        assert want in wires, f"the probe does not offer {want} ({wires})"
        wires = [want] + [w for w in wires if w != want]
    return wires, pairs


def _dm_state(dm: riscv.RiscvDm) -> dict:
    """DMSTATUS (twice, raw dmi) and dpc (read_register, when DMSTATUS says halted) as found, each read's error kept."""
    out: dict = {}
    try:
        _, values = dm.dmi([dm.step_read(riscv.DMSTATUS), dm.step_read(riscv.DMCONTROL), dm.step_read(riscv.DMSTATUS)])
        out["dmstatus"] = [f"{values[0]:#010x}", f"{values[2]:#010x}"]
        out["dmcontrol"] = f"{values[1]:#010x}"
        halted = values[0] == values[2] and values[0] & (1 << 9)
    except Exception as e:                                       # noqa: BLE001 - recorded, the test fails anyway
        out["dmstatus_error"] = f"{type(e).__name__}: {e}"
        halted = False
    try:
        out["dpc"] = f"{dm.read_register(dm.DPC):#010x}" if halted else "not read: the hart is not halted"
    except Exception as e:                                       # noqa: BLE001
        out["dpc_error"] = f"{type(e).__name__}: {e}"
    return out


def _idle_clock(wire_name: str, rec: dict) -> str | None:
    """OEP_HW_IDLE_CLOCK=low|high: how the rvswd clock rests between frames (debug §3, the idle_clock TLV), the host's
    explicit choice. Unset: no TLV - the probe rests the line as the target's family needs (debug §3.1, from target_id;
    a CH32L103 low), and the test records the rest the attach answered."""
    value = os.environ.get("OEP_HW_IDLE_CLOCK") or None
    if value is None or "rvswd" not in wire_name:              # only rvswd's attach takes it
        return None
    rec["idle_clock"] = value
    return value


def _block_exception(dm: riscv.RiscvDm, regs, rec: dict) -> None:
    """A read_block that meets an exception (OEP_HW_TARGET_FAULT: the addresses tried, default 0x00100000,0xf0000000 -
    nothing there on a CH32's bus: the first on most, the second on a CH32H417) leaves s0 / s1 / a0 / a1, mcause and
    mtval as they were (debug §4). mcause / mtval are set to marks first and given their own values back. Recorded: the
    addresses the target answered (no exception there) and a CSR its module does not read."""
    addresses = [int(a, 0) for a in os.environ.get("OEP_HW_TARGET_FAULT", "0x00100000,0xf0000000").split(",")]
    out = rec["block_exception"] = {"answered": [], "faulted": {}}
    dm.halt()
    found = {}
    for name, regno, mark in (("mcause", 0x342, 0x8000000C), ("mtval", 0x343, 0x1234)):
        try:
            found[regno] = dm.read_register(regno)
        except RuntimeError as e:
            out[name] = str(e)
            continue
        dm.write_register(regno, mark)
    try:
        watched = (*regs, *found)
        before = [dm.read_register(r) for r in watched]
        for address in addresses:
            try:
                dm.read_block(address, 1)
                out["answered"].append(f"{address:#010x}")
            except riscv.TargetError as e:
                out["faulted"][f"{address:#010x}"] = str(e)
        after = [dm.read_register(r) for r in watched]
        out["before"], out["after"] = [f"{v:#010x}" for v in before], [f"{v:#010x}" for v in after]
    finally:
        for regno, value in found.items():
            dm.write_register(regno, value)
        dm.resume()
    assert before == after, f"registers {[hex(r) for r in watched]} changed over a read_block that met an exception: {out}"


def test_wire(run: record.Run):
    spec = os.environ.get("OEP_HW_TARGET", "")
    if not spec:
        pytest.skip("no target wired (OEP_HW_TARGET=<name>[@swdio[,swclk]] says one is)")
    hst = run.take()
    name, _, pins_text = spec.partition("@")
    wires, pairs = _wire_for(hst, pins_text)
    wire = riscv.Wire(hst, wires[0])
    rec = run.record("wire", target=name, wire=wires[0], pairs_asked=pairs)
    t0 = time.monotonic()
    found = _scan_settled(wire, pairs, rec)
    rec["scan"] = [{"kind": f.kind, "pins": list(f.pins), "dmstatus": f"{f.dmstatus:#010x}"} for f in found]
    rec["scan_seconds"] = round(time.monotonic() - t0, 2)
    assert found, "scan found no target"
    reset = os.environ.get("OEP_HW_RESET")
    reset_tlv = None
    if reset:
        ch = int(reset, 0)
        assert ch in wire.reset_channels(), f"channel {ch} is not one the wire allows for reset ({wire.reset_channels()})"
        reset_tlv = (ch, 20)
    conn, status = wire.attach(halt=True, pins=found[0].pins, reset=reset_tlv, idle_clock=_idle_clock(wires[0], rec))
    rec["rest"] = getattr(wire, "idle_clock", None)               # rvswd: the rest in use (debug §3.1)
    rec.update(connection=conn, dmstatus=f"{status:#010x}", attach_flags=wire.flags, speed_hz=wire.speed_hz,
               halted=wire.halted, dpc=None if wire.dpc is None else f"{wire.dpc:#010x}",
               target_id=None if wire.target_id is None else wire.target_id[1].hex(), reset=reset_tlv)
    dm = riscv.RiscvDm(hst, conn)
    address = int(os.environ.get("OEP_HW_TARGET_ADDR", "0x20000000"), 0)
    loops = _env_int("OEP_HW_LOOPS", 50)
    regs = (0x1008, 0x1009, riscv.REG_A0, riscv.REG_A1)          # s0, s1, a0, a1
    changed = []
    t0 = time.monotonic()
    i = -1
    try:
        for i in range(loops):
            dm.halt()
            # read_register is a held DMI group (riscv.RiscvDm.held) that reads the register twice over two sentinels:
            # a read that met a dropped link (the CH32L103's after the halt) or one missed access is tried again or
            # raises LinkNotHeld, never compared as a stale DATA0
            before = [dm.read_register(r) for r in regs]
            data = dm.read_block(address, 8)
            after = [dm.read_register(r) for r in regs]
            if before != after:
                # read once more, and the words past the block (what the probe's reader loads last): a value that
                # stays says the register changed in the target; one back as before, that a read was wrong
                again = [dm.read_register(r) for r in regs]
                past = dm.read_block(address + 32, 2)
                changed.append({"loop": i, "before": [f"{v:#010x}" for v in before],
                                "after": [f"{v:#010x}" for v in after], "again": [f"{v:#010x}" for v in again],
                                "words_past_block": past.hex(), "dpc": f"{dm.read_register(dm.DPC):#010x}"})
            dm.resume()
            assert len(data) == 32
        i = loops
        _block_exception(dm, regs, rec)
    except Exception as e:
        # the state the failure left: DMSTATUS (read twice, raw) and dpc (when the hart is halted), with the loop and the
        # error - which op met what (a cmderr, a link that did not hold, a hart that ran on)
        rec["failure"] = dict(loop=i, error=f"{type(e).__name__}: {e}", **_dm_state(dm))
        print(f"\n  wire: failed in loop {i}: {json.dumps(rec['failure'])}")
        raise
    finally:
        rec.update(loops=loops, loop_seconds=round(time.monotonic() - t0, 2), registers_changed=changed,
                   block_address=f"{address:#010x}")
        try:
            wire.detach(conn)
        except h.OepError as e:
            rec["detach_error"] = str(e)
    if changed:
        # the whole record, every field of every change (pytest's repr of a long assert cuts it)
        detail = "\n".join(json.dumps(c) for c in changed)
        print(f"registers changed over a read_block (s0 s1 a0 a1):\n{detail}")
        pytest.fail(f"s0 / s1 / a0 / a1 changed over a read_block in {len(changed)} of {loops} loops "
                    f"(before, after, again, the words past the block, dpc):\n{detail}", pytrace=False)


def test_rp2_swd(run: record.Run):
    """An RP2040 / RP2350 on the SWD pair labelled <port>.swdio / <port>.swclk (OEP_HW_RP2=<port>): attach (the chip
    from its DPIDR), halt, the core's registers and SRAM read twice the same, resume. With OEP_HW_RP2_IMAGE (an ELF or
    .bin: the target's flash is replaced): erase, program, verify through the ROM from a reset core, reboot, and the
    core running again (its PC moves)."""
    port = os.environ.get("OEP_HW_RP2", "")
    if not port:
        pytest.skip("no RP2 target wired (OEP_HW_RP2=<port> names the labels <port>.swdio / <port>.swclk)")
    hst = run.take()
    rec = run.record("rp2_swd", port=port)
    t = rp2040_swd.Target(hst, port)
    try:
        rec.update(chip=t.chip.name, dpidr=f"{t.dpidr:#010x}")
        c = t.core
        c.halt()
        regs = [c.reg(n) for n in range(16)]
        sram = c.mem.read_block(0x20000000, 64)
        assert [c.reg(n) for n in range(16)] == regs, "a register changed while the core was halted"
        assert c.mem.read_block(0x20000000, 64) == sram, "SRAM changed while the core was halted"
        rec["halted_pc"] = f"{regs[c.PC]:#010x}"
        c.release()
        image_path = os.environ.get("OEP_HW_RP2_IMAGE", "")
        if not image_path:
            return
        image = rp2040_swd.image_of(image_path)
        t0 = time.monotonic()
        c.halt()
        c.reset_halt()
        log = []
        assert t.chip.program_and_verify(c, image, 0, log=log.append), "the flash did not read back as written"
        rec.update(image=os.path.basename(image_path), image_bytes=len(image), flash_log=log,
                   flash_seconds=round(time.monotonic() - t0, 2))
        t.chip.rom(c).reboot()
    finally:
        t.close()
    time.sleep(1.0)
    t = rp2040_swd.Target(hst, port)                  # the chip rebooted: a new connection
    try:
        pcs = set()
        for _ in range(4):
            t.core.halt()
            pcs.add(t.core.reg(t.core.PC))
            t.core.release()
            time.sleep(0.05)
        rec["pcs_after_reboot"] = sorted(f"{p:#010x}" for p in pcs)
        assert len(pcs) > 1, f"the core did not run after the reboot (PC stayed {pcs})"
    finally:
        t.close()


# ---- 5. fixture gpio -------------------------------------------------------------------------------------------------------

def test_gpio(run: record.Run):
    hst = run.take()
    a, b = run.board.gpio
    if not (a and b):
        pytest.skip("the table gives this board no two free channels that can drive and pull (OEP_HW_GPIO=a,b names them)")
    g = fixture.Gpio(hst)
    rec = run.record("gpio", channels=[a, b])
    core.plan_apply(hst, [(g.fn, GPIO_ROLE_LINE, a), (g.fn, GPIO_ROLE_LINE, b)])
    wrong = []
    levels = {}
    try:
        for ch in (a, b):
            for mode_name, mode, want in (("output_high", g.OUTPUT_HIGH, 1), ("output_low", g.OUTPUT_LOW, 0),
                                          ("input_pullup", g.INPUT_PULLUP, 1), ("input_pulldown", g.INPUT_PULLDOWN, 0)):
                g.set([(ch, mode)])
                time.sleep(0.005)
                level = g.read([ch])[0]
                levels[f"{ch}:{mode_name}"] = level
                if level != want:
                    wrong.append(f"channel {ch} {mode_name}: read {level}, expected {want}")
            g.set([(ch, g.INPUT)])
        both = g.read([a, b])
        levels["both:input"] = both
    finally:
        core.plan_release(hst, [g.fn])
        rec["levels"] = levels
    assert not wrong, "; ".join(wrong)


# ---- 6. fixture uart -------------------------------------------------------------------------------------------------------

def test_uart(run: record.Run):
    hst = run.take()
    loop = os.environ.get("OEP_HW_UART_LOOP", "")
    rx, tx = (int(v) for v in loop.split(",")) if loop else run.board.uart
    u = fixture.FixtureUart(hst)
    rec = run.record("uart", rx=rx, tx=tx, loopback=bool(loop))
    planned_here = bool(rx and tx)
    refused = None
    if planned_here:
        try:
            core.plan_apply(hst, [(u.fn, UART_RX, rx), (u.fn, UART_TX, tx)])
        except h.Unavailable as e:
            refused, planned_here = e, False
    if not planned_here:
        # a board the table gives no free pair (every channel that can drive TX goes to its target): skipped
        if refused is not None:
            raise refused
        pytest.skip("the table gives this board no free UART pair for the fixture UART (OEP_HW_UART=rx,tx names one)")
    try:
        actual = u.configure(115200, fixture.FixtureUart.EIGHT_N_1)
        st = u.status()
        rec.update(actual_115200=actual, status_baud=st.baud, status_format=st.format)
        assert abs(actual - 115200) <= 115200 * 0.05, f"configure(115200) ran at {actual}"
        assert st.baud == actual and st.format == 0, f"status {st}"          # baud and format in force (fixture §2)
        rec["actual_9600"] = u.configure(9600, fixture.FixtureUart.format_byte(8, "N", 1))
        if loop:
            io = fixture.FixtureUartIO(hst)
            io.configure(115200, fixture.FixtureUart.EIGHT_N_1)
            payload = b"oep-hw-loop " + str(int(time.time())).encode()
            io.write(payload)
            got, deadline = b"", time.monotonic() + 2.0
            while len(got) < len(payload) and time.monotonic() < deadline:
                got += io.read(len(payload) - len(got))
                if len(got) < len(payload):
                    time.sleep(0.02)
            rec.update(loop_sent=len(payload), loop_received=len(got))
            assert got == payload, f"loopback: sent {payload!r}, got {got!r}"
    finally:
        if planned_here:
            core.plan_release(hst, [u.fn])


# ---- 7. fixture capture: logic, analog, the group --------------------------------------------------------------------------

_LOGIC_D, _ANALOG_D, _GROUP_D = (reg.FIXTURE_LOGIC.tlv["describe"], reg.FIXTURE_ANALOG.tlv["describe"],
                                 reg.FIXTURE_CAPTURE_GROUP.tlv["describe"])


def _listed(hst: h.Host, name: str) -> bool:
    return bool(core.list_entries(hst, name, True))


def _free_channels(board) -> list[int]:
    """The table's channels wired to nothing, most preferred first: the gpio pair, the disable channel, the label
    channel, the UART pair."""
    out: list[int] = []
    for ch in (*board.gpio, board.disable, board.label, *board.uart):
        if ch and ch not in out:
            out.append(ch)
    return out


def _capture_declared(decl: dict) -> dict:
    """The capture declarations (oep-if-capture §3.5) a test plans by: rate_range, each mode's max_samples, channels
    (max), the frontends (analog)."""
    out: dict = {"features": decl.get("features")}
    for v in decl["own"].get(_LOGIC_D["mode"], ()):
        mode, max_samples, max_segments = struct.unpack_from("<BII", v)
        out.setdefault("modes", {})[mode] = {"max_samples": max_samples, "max_segments": max_segments}
    rr = decl["own"].get(_LOGIC_D["rate_range"])
    if rr:
        lo, hi = struct.unpack_from("<II", rr[0])                    # min_hz max_hz (capture §3.5)
        out["rate_range"] = {"min_hz": lo, "max_hz": hi, "exact": False}
    elif decl.get("min_clock_hz") and decl.get("max_clock_hz"):      # the common tags instead (the virtual bench's esp32 profile)
        out["rate_range"] = {"min_hz": decl["min_clock_hz"], "max_hz": decl["max_clock_hz"], "exact": False}
    ch = decl["own"].get(_LOGIC_D["channels"])
    if ch:
        out["channels"] = {"max": ch[0][0]}
    for v in decl["own"].get(_ANALOG_D["frontend"], ()):
        fe, lo, hi = struct.unpack_from("<Bii", v)                    # frontend min_mv max_mv (capture §3.5)
        out.setdefault("frontends", {})[fe] = {"min_mv": lo, "max_mv": hi}
    for tag in (_LOGIC_D["formats"], _LOGIC_D["external_clock"], _LOGIC_D["glitch_filter"], _ANALOG_D["carriage"]):
        if decl["own"].get(tag):
            out.setdefault("optional", {})[tag] = decl["own"][tag][0].hex()
    return out


def _capture_rate_samples(declared: dict) -> tuple[int, int]:
    """The lowest declared rate (at least 1 kHz) and the samples of a CAPTURE_WINDOW_S window at it, within the
    one-shot's max_samples."""
    rr = declared.get("rate_range")
    rate = min(max(rr["min_hz"], 1000), rr["max_hz"]) if rr else 1000
    samples = max(CAPTURE_MIN_SAMPLES, round(rate * CAPTURE_WINDOW_S))
    max_samples = (declared.get("modes", {}).get(capture.ONE_SHOT) or {}).get("max_samples")
    if max_samples:
        samples = min(samples, max_samples)
    return rate, samples


def _configure(cap: capture.LogicCapture, rate: int, samples: int, **kw) -> capture.Config:
    """configure a one-shot, cut to CAPTURE_BYTES_MAX when the probe's layout makes the segment longer."""
    cfg = cap.configure(rate=rate, samples=samples, **kw)
    if cfg.bytes > CAPTURE_BYTES_MAX:
        cfg = cap.configure(rate=rate, samples=max(CAPTURE_MIN_SAMPLES, CAPTURE_BYTES_MAX * samples // cfg.bytes), **kw)
    return cfg


def _one_shot(cap: capture.LogicCapture, cfg: capture.Config, virtual: bool = False) -> tuple[capture.Segment, bytes, dict]:
    """start -> done -> the one segment read back, with the host's timing: the capture may not finish before its window
    (samples / actual_rate, less the declared rate uncertainty; not asked of the virtual bench, whose one-shot is done as start
    answers), and finishes within a second after it."""
    window_s = float(cfg.samples / cfg.rate)
    t0 = time.monotonic()
    cap.start()
    segs = cap.wait(timeout=max(5.0, window_s + 5.0))
    done_s = time.monotonic() - t0
    assert len(segs) == 1, f"a one-shot gave {len(segs)} segments"
    seg = segs[0]
    assert seg.generation == cap.generation and seg.serial == 0 and seg.position == 0, f"segment {seg}"
    assert seg.samples == cfg.samples, f"segment has {seg.samples} samples, configure said {cfg.samples}"
    t1 = time.monotonic()
    data = cap.read_segment(seg)
    read_s = time.monotonic() - t1
    assert len(data) == cfg.bytes, f"read {len(data)} bytes of a {cfg.bytes}-byte segment"
    tolerance = 0.01                                              # the rate's uncertainty is not declared any more
    assert virtual or done_s >= window_s * (1 - tolerance), f"done {done_s * 1e3:.1f} ms after start, the window is {window_s * 1e3:.1f} ms"
    assert done_s <= window_s + 1.0, f"done {done_s:.2f} s after start, the window is {window_s * 1e3:.1f} ms"
    st = cap.status()
    assert st.state == capture.STATE["done"] and st.serial_done == 1 and st.write_pos == cfg.bytes and not st.flags, f"status {st}"
    timing = {"done_s": round(done_s, 4), "read_s": round(read_s, 3), "window_s": round(window_s, 5),
              "start_ns": seg.start_ns, "start_uncertainty_ns": seg.start_uncertainty_ns, "flags": seg.flags,
              "generation": seg.generation}
    return seg, data, timing


def _config_record(cfg: capture.Config) -> dict:
    out = {"actual_rate": float(cfg.rate), "samples": cfg.samples, "segments": cfg.segments, "bytes": cfg.bytes}
    if cfg.width:
        out["layout"] = {"w": cfg.width, "pos": cfg.positions}
    else:
        out["layout"] = {"s": cfg.slot, "o": cfg.offset, "b": cfg.bits, "order": cfg.order}
        out.update(zero=cfg.zero, scale_nv=cfg.scale_nv, frontend_used=cfg.frontend, skew_ns=cfg.skew_ns,
                   reference=list(cfg.reference) if cfg.reference else None)
    return out


class _Pull:
    """How a capture test sets the level of a channel wired to nothing: fixture gpio's pull-up / pull-down on the same
    channel when the probe lets the capture share its pins (a logic capture listens only, oep-if-capture §1.2), else
    (logic only) the settings' idle item on the released channel, set before the capture's plan - or nothing: then the
    levels are recorded, not checked. The analog gets no idle fallback: an analog pad drops the pulls when it is planned
    (the ESP32's: 137 mV mean, 0 to 2575 of 4095, under an idle pull-up, 2026-10-02)."""

    def __init__(self, run: record.Run, hst: h.Host, cap: capture.LogicCapture, assignments: list[tuple[int, int, int]],
                 channels: list[int], rec: dict, idle_fallback: bool = True):
        self.run, self.hst, self.cap, self.assignments, self.channels = run, hst, cap, assignments, channels
        self.gpio = fixture.Gpio(hst)
        self.cfg: settings.Settings | None = None
        self.idle_set = False
        try:
            core.plan_apply(hst, assignments + [(self.gpio.fn, GPIO_ROLE_LINE, ch) for ch in channels])
            self.how = "gpio on the same channel"
        except h.Rejected as e:
            rec["shared_with_gpio"] = f"refused: {type(e).__name__}: {e}"
            if idle_fallback and core.offers(hst, 0, settings.OP["set"]):
                self.cfg = settings.Settings(hst)
                self.how = "idle item on the released channel"
            else:
                self.how = None
                core.plan_apply(hst, assignments)
        rec["pull"] = self.how

    @property
    def checks(self) -> bool:
        return self.how is not None

    def set(self, up: bool) -> None:
        if self.cfg is not None:
            core.plan_release(self.hst, [self.cap.fn])
            self.run.settings_before(self.cfg)
            names = {ch: f"channel.{self.cfg.catalog().channel[ch]}.idle" for ch in self.channels}
            for ch in self.channels:
                self.run.settings_changing("capture", settings.CORE_CATEGORY, names[ch])
            self.cfg.set_named(settings.CORE_CATEGORY, {names[ch]: "pull-up" if up else "pull-down" for ch in self.channels})
            self.idle_set = True
            core.plan_apply(self.hst, self.assignments)
        elif self.how:
            self.gpio.set([(ch, self.gpio.INPUT_PULLUP if up else self.gpio.INPUT_PULLDOWN) for ch in self.channels])
        time.sleep(0.005)

    def release(self) -> None:
        """The plans released, the idle items removed - restore_settings puts the items back even when a step fails
        (or the probe went away: opened again, or what is left recorded with its commands)."""
        try:
            core.plan_release(self.hst, [self.cap.fn] + ([self.gpio.fn] if self.how and self.cfg is None else []))
            if self.idle_set:
                self.cfg.unset_named(settings.CORE_CATEGORY,
                                     [f"channel.{self.cfg.catalog().channel[ch]}.idle" for ch in self.channels])
        finally:
            self.run.restore_settings("capture")


def test_capture(run: record.Run):
    hst = run.take()
    if not _listed(hst, capture.LogicCapture.NAME):
        pytest.skip("the probe does not list oep.fixture.logic")
    chans = list(run.board.gpio)
    if not all(chans):
        pytest.skip("the table gives this board no two free channels that can pull (OEP_HW_GPIO=a,b names them)")
    cap = capture.LogicCapture(hst)
    decl = record.declared(hst, cap.fn)
    declared = _capture_declared(decl)
    allowed = decl["role_channels"]
    for role, ch in enumerate(chans):
        if role in allowed and ch not in allowed[role]:
            pytest.skip(f"channel {ch} is not one the logic capture's role {role} allows ({allowed[role]})")
    rate, samples = _capture_rate_samples(declared)
    rec = run.record("capture", channels=chans, rate=rate, samples_asked=samples, declared=declared)
    pull = _Pull(run, hst, cap, [(cap.fn, role, ch) for role, ch in enumerate(chans)], chans, rec)
    wrong, levels, generations, captures = [], {}, [], []
    judged = pull.checks and run.board.kind != "virtual"            # the virtual bench captures a counter, not its pins
    if not judged:
        rec["levels_judged"] = False
    try:
        for name, up in (("pull-up", True), ("pull-down", False)):
            pull.set(up)
            cfg = _configure(cap, rate, samples)
            rec["configured"] = _config_record(cfg)
            assert cfg.width and len(cfg.positions) == len(chans), f"layout w {cfg.width} pos {cfg.positions} for {len(chans)} channels"
            assert len(set(cfg.positions)) == len(cfg.positions) and all(p < cfg.width for p in cfg.positions), f"layout {cfg.positions}"
            seg, data, timing = _one_shot(cap, cfg, run.board.kind == "virtual")
            captures.append(timing)
            generations.append(seg.generation)
            for k, ch in enumerate(chans):
                ones = sum(cap.channel(data, k, seg.samples))
                levels[f"{ch}:{name}"] = {"ones": ones, "samples": seg.samples}
                want = seg.samples if up else 0
                if judged and ones != want:
                    wrong.append(f"channel {ch} {name}: {ones} of {seg.samples} samples read 1, expected {want}")
    finally:
        pull.release()
        rec.update(levels=levels, captures=captures, generations=generations,
                   actual_rate=rec.get("configured", {}).get("actual_rate"), layout=rec.get("configured", {}).get("layout"),
                   samples=rec.get("configured", {}).get("samples"), seconds=captures[-1]["window_s"] if captures else None)
    assert len(generations) == 2 and generations[1] == generations[0] + 1, \
        f"generations {generations}: not +1 per start (never re-used within a boot, oep-if-capture §0)"
    assert not wrong, "; ".join(wrong)


def _analog_channel(hst: h.Host, board, decl: dict, exclude=()) -> int:
    """The free channel the analog capture's role 0 allows (OEP_HW_ANALOG=<channel> names one), none of `exclude`
    (the channels another track of the same run plans: one channel cannot be two tracks' at once)."""
    env = os.environ.get("OEP_HW_ANALOG")
    if env:
        return int(env)
    allowed = decl["role_channels"].get(0)
    for ch in (*_free_channels(board), board.analog):
        if ch not in exclude and (allowed is None or ch in allowed):
            return ch
    pytest.skip(f"no free channel of the table is one the analog capture allows ({allowed}); OEP_HW_ANALOG=<channel> names one")


def test_capture_analog_trigger(run: record.Run):
    """A crossing on the pair the probe's labels allow (oep_client.stimulus: a drive `<port>.stimulus` and an ADC input
    `<port>.stimulus_in`, checked on the wiring of the day - nothing written down here, and nothing another bench's
    target owns is moved): up as the line goes high, down as it goes low, each at the pretrigger's index with the values
    before it on the other side of the level. Without such a pair the trigger path is checked with force: waiting, then
    the segment cut at the sample forced, the pretrigger before it."""
    hst = run.take()
    if not _listed(hst, capture.AnalogCapture.NAME):
        pytest.skip("the probe does not list oep.fixture.analog")
    ana = capture.AnalogCapture(hst)
    gpio = fixture.Gpio(hst)
    pre, samples = 100, 400
    found = stimulus.find(hst)
    rec = run.record("capture_analog_trigger", stimulus=dataclasses.asdict(found) if found else None)
    try:
        if found:
            core.plan_apply(hst, [(gpio.fn, stimulus.LINE, found.drive), (ana.fn, 0, found.analog)])
            level = found.level()
            for kind, start_high in ((capture.CROSS_UP, False), (capture.CROSS_DOWN, True)):
                found.drive_to(gpio, start_high)
                time.sleep(stimulus.SETTLE_S)
                ana.configure(rate=stimulus.RATE, samples=samples, trigger=(kind, 0, level), pretrigger=pre)
                ana.start()
                time.sleep(0.05)                                    # the pretrigger's samples in (5 ms at 20 kHz)
                assert ana.status().state == capture.STATE["waiting"], "triggered before the line moved"
                found.drive_to(gpio, not start_high)
                seg = ana.wait(timeout=5)[0]
                vals = ana.values(ana.read_segment(seg), 0, seg.samples)
                name = "up" if kind == capture.CROSS_UP else "down"
                rec[name] = {"trigger_index": seg.trigger_index, "before": [min(vals[:pre]), max(vals[:pre])],
                             "at": vals[pre]}
                assert seg.trigger_index == pre, f"{name}: trigger at {seg.trigger_index}, not {pre}"
                if kind == capture.CROSS_UP:
                    assert max(vals[:pre]) < level <= vals[pre], f"up through {level}: {rec[name]}"
                else:
                    assert min(vals[:pre]) > level >= vals[pre], f"down through {level}: {rec[name]}"
        else:
            ch = _analog_channel(hst, run.board, record.declared(hst, ana.fn))
            core.plan_apply(hst, [(ana.fn, 0, ch)])
            top = (1 << 12) - 1                                     # a level the line never reaches: only force ends it
            ana.configure(rate=stimulus.RATE, samples=samples, trigger=(capture.CROSS_UP, 0, top), pretrigger=pre)
            ana.start()
            time.sleep(0.05)
            assert ana.status().state == capture.STATE["waiting"], "triggered without force"
            ana.force()
            seg = ana.wait(timeout=5)[0]
            rec["forced"] = {"channel": ch, "trigger_index": seg.trigger_index, "samples": seg.samples}
            assert seg.trigger_index == pre and seg.samples == samples, f"forced: {rec['forced']}"
    finally:
        core.plan_release(hst, [gpio.fn, ana.fn])                   # the driven line back to its idle


def test_capture_repeat_rearm(run: record.Run):
    """oep-if-capture §2.1 repeat with rearm 1 on a probe that declares it: the gpio fixture drives a free channel the
    logic watches (it only listens), a rising edge per segment - each segment starts at its own trigger (index = the
    pretrigger, the line low before it and high at it; flags bit3, bit0 after the first), a record each (§3.9), the
    slots full -> state 5, release -> the next segment armed again."""
    hst = run.take()
    if not _listed(hst, capture.LogicCapture.NAME):
        pytest.skip("the probe does not list oep.fixture.logic")
    cap_ = capture.LogicCapture(hst)
    decl = record.declared(hst, cap_.fn)
    ch = run.board.gpio[0]
    if not ch:
        pytest.skip("no free channel in the board table")
    gpio = fixture.Gpio(hst)
    core.plan_apply(hst, [(gpio.fn, GPIO_ROLE_LINE, ch), (cap_.fn, 0, ch)])
    pre, samples, segs = 20, 200, 3
    rr = _capture_declared(decl).get("rate_range")
    rate = min(max(rr["min_hz"], 100000), rr["max_hz"]) if rr else 100000   # a rate the probe declares
    rec = run.record("capture_repeat_rearm", channel=ch, rate=rate)
    try:
        gpio.set([(ch, gpio.OUTPUT_LOW)])
        try:
            cfg = cap_.configure(rate=rate, mode=capture.REPEAT, samples=samples, segments=segs,
                                 trigger=(capture.EDGE, 0, 0), pretrigger=pre, trigger_opts=capture.TriggerOpts(rearm=1))
        except h.Unsupported as e:
            if e.tag != capture.TRIGGER_OPTS:
                raise                                                # refused for something else: not a skip
            pytest.skip(f"the probe does not take repeat with rearm 1: {e}")
        rec["segments"] = cfg.segments
        gen = cap_.start()
        for _ in range(cfg.segments):                               # a rising edge a segment
            time.sleep(0.02)
            gpio.set([(ch, gpio.OUTPUT_HIGH)])
            time.sleep(0.02)
            gpio.set([(ch, gpio.OUTPUT_LOW)])
        time.sleep(0.05)
        st = cap_.status()
        rec["status_full"] = dataclasses.asdict(st)
        assert st.state == capture.STATE["paused"] and st.serial_done == cfg.segments, f"status {st}"
        segs_ = cap_.segments()
        assert len(segs_) == cfg.segments
        for k, seg in enumerate(segs_):
            data = cap_.read_segment(seg)
            line = [b & 1 for b in data]
            assert seg.trigger_index == pre and seg.flags & reg.FIXTURE_LOGIC.enum["segment_flag"]["rearm"], f"segment {seg}"
            assert bool(seg.flags & reg.FIXTURE_LOGIC.enum["segment_flag"]["gap"]) == (k > 0), f"segment {seg}"
            # the edge at the trigger's sample, or one later: a probe may look at the line a cycle after it took a sample
            # (the RP2's state machine: an edge between the two puts it one sample later)
            assert not any(line[:pre]) and line[pre + 1] == 1, f"segment {k}: {line[pre - 3:pre + 3]}"
        recs = cap_.triggers()
        rec["records"] = len(recs)
        assert [r.serial for r in recs] == list(range(cfg.segments))
        cap_.release(0, gen)                                        # a slot free: the next segment armed
        time.sleep(0.02)
        assert cap_.status().state == capture.STATE["capturing"]
        gpio.set([(ch, gpio.OUTPUT_HIGH)])
        time.sleep(0.05)
        assert cap_.status().serial_done == cfg.segments + 1
        cap_.stop()
    finally:
        core.plan_release(hst, [gpio.fn, cap_.fn])


def test_pwm_counter(run: record.Run):
    """oep-if-fixture §7 / §8 with nothing wired: a PWM on a free channel, counted on the same channel (the counter only
    listens) - the edges in the window match the frequency made, within an edge and the window's own clock; then stopped,
    nothing more is counted."""
    hst = run.take()
    if not (_listed(hst, fixture.Pwm.NAME) and _listed(hst, fixture.Counter.NAME)):
        pytest.skip("the probe does not list oep.fixture.pwm and oep.fixture.counter")
    pwm, cnt = fixture.Pwm(hst), fixture.Counter(hst)
    ch = run.board.gpio[0]
    if not ch:
        pytest.skip("no free channel in the board table")
    rec = run.record("pwm_counter", channel=ch, declared={"pwm_max_hz": pwm.max_clock_hz, "counter_max_hz": cnt.max_clock_hz,
                                                          "duty_bits": pwm.duty_bits, "max_gate_us": cnt.max_gate_us})
    core.plan_apply(hst, pwm.assignments(ch) + cnt.assignments(ch))
    runs = []
    try:
        for hz in (1000, min(20000, cnt.max_clock_hz or 20000)):
            made = pwm.start(0, hz, 32768)
            time.sleep(0.005)   # a new frequency may start at the end of the period under way (1 ms at 1 kHz)
            got = cnt.measure(200000, fixture.Counter.RISING)
            expected = made.hz * got.window_ns / 1e9
            runs.append({"hz": made.hz, "duty": made.duty, "window_ns": got.window_ns, "count": got.counts[0],
                         "expected": round(expected, 1)})
            assert abs(got.counts[0] - expected) <= 2 + expected * 0.001, f"{runs[-1]}"
        pwm.stop(0)
        got = cnt.measure(50000, fixture.Counter.BOTH)
        runs.append({"stopped": got.counts[0]})
        assert got.counts[0] == 0, f"edges after the stop: {got.counts[0]}"
    finally:
        rec["runs"] = runs
        core.plan_release(hst, [pwm.fn, cnt.fn])


CLOCK_HZ = 10_000             # the external clock the clock tests make (a PWM on a free channel): every probe's ceiling


def test_capture_external_clock(run: record.Run):
    """oep-if-capture §3.8 with nothing wired: a PWM on a free channel is the clock (the logic only listens to it), the
    second free channel driven high then low by fixture gpio is the data - a one-shot of N samples is all ones, then all
    zeros, done after N clock periods, actual_rate 0 / 1, the clock's role no channel of the layout. With a qualifier on
    the data channel at level 1, driven low no sample comes (stop: nothing kept), driven high they do. Format 3 when the
    probe declares it: every delta but the first one clock period in the timebase."""
    hst = run.take()
    if not (_listed(hst, capture.LogicCapture.NAME) and _listed(hst, fixture.Pwm.NAME)):
        pytest.skip("the probe does not list oep.fixture.logic and oep.fixture.pwm")
    lc = capture.LogicCapture(hst)
    decl = record.declared(hst, lc.fn)
    clock_decl = decl["own"].get(_LOGIC_D["external_clock"])
    if not clock_decl:
        pytest.skip("the logic capture declares no external_clock")
    max_hz, edges, qualifier = struct.unpack_from("<IBB", clock_decl[0])
    clk, data = run.board.gpio
    if not (clk and data):
        pytest.skip("no two free channels in the board table")
    pwm, gpio = fixture.Pwm(hst), fixture.Gpio(hst)
    formats = set(decl["own"].get(_LOGIC_D["formats"], [b""])[0])
    samples = 200
    rec = run.record("capture_external_clock", channels={"clock": clk, "data": data}, clock_hz=CLOCK_HZ,
                     declared={"max_hz": max_hz, "edges": edges, "qualifier": qualifier, "formats": sorted(formats)})
    core.plan_apply(hst, [(lc.fn, 0, clk), (lc.fn, 1, data)] + pwm.assignments(clk) + [(gpio.fn, GPIO_ROLE_LINE, data)])
    runs = []
    try:
        made = pwm.start(0, CLOCK_HZ, 32768)
        for level, mode in ((1, gpio.OUTPUT_HIGH), (0, gpio.OUTPUT_LOW)):
            gpio.set([(data, mode)])
            cfg = lc.configure(rate=CLOCK_HZ, samples=samples, options={"clock": (0, 0, None, 0)})
            assert cfg.external_clock and cfg.positions == [0], f"actual_rate {cfg.rate}, layout {cfg.positions}"
            t0 = time.monotonic()
            lc.start()
            (seg,) = lc.wait(timeout=5.0)
            done_s = time.monotonic() - t0
            bits = lc.channel(lc.read_segment(seg), 0, seg.samples)
            runs.append({"level": level, "samples": seg.samples, "ones": sum(bits), "done_s": round(done_s, 4),
                         "start_uncertainty_ns": seg.start_uncertainty_ns})
            n = cfg.samples                                        # as the probe answered (its own rounding)
            assert seg.samples == n and bits == [level] * n, f"{runs[-1]}"
            assert done_s >= n / made.hz * 0.9, f"done after {done_s:.4f} s: {n} edges of {made.hz:.0f} Hz"
        if qualifier:
            gpio.set([(data, gpio.OUTPUT_LOW)])
            cfg = lc.configure(rate=CLOCK_HZ, samples=samples, options={"clock": (0, 0, 1, 1)})
            lc.start()
            time.sleep(cfg.samples / made.hz * 3)
            st = lc.status()
            runs.append({"qualifier": "low", "state": st.state, "write_pos": st.write_pos})
            assert st.state == capture.STATE["capturing"] and st.write_pos == 0, f"{runs[-1]}"
            lc.stop()
            gpio.set([(data, gpio.OUTPUT_HIGH)])
            lc.start()
            (seg,) = lc.wait(timeout=5.0)
            runs.append({"qualifier": "high", "samples": seg.samples})
            assert seg.samples == cfg.samples, f"{runs[-1]}"
        if capture.DATA_FORMAT["state_timed"] in formats:
            cfg = lc.configure(rate=CLOCK_HZ, samples=samples, data_format=capture.DATA_FORMAT["state_timed"],
                               options={"clock": (0, 0, None, 0)})
            lc.start()
            (seg,) = lc.wait(timeout=5.0)
            rows = lc.state_timed(lc.read_segment(seg), seg.samples)
            deltas = [b[0] - a[0] for a, b in zip(rows, rows[1:])]
            period = float(cfg.timebase) / made.hz
            runs.append({"format": 3, "timebase": float(cfg.timebase), "period_ticks": round(period, 1),
                         "delta_min": min(deltas), "delta_max": max(deltas)})
            assert all(abs(d - period) <= period * 0.02 + 64 for d in deltas), f"{runs[-1]}"
    finally:
        try:
            pwm.stop(0)
        finally:
            core.plan_release(hst, [lc.fn, pwm.fn, gpio.fn])
            rec["runs"] = runs


def test_capture_glitch_filter(run: record.Run):
    """oep-if-capture §3.8's glitch filter with nothing wired: a PWM of short high pulses on a free channel, captured on
    it (the logic only listens) - seen without the filter, not one sample high with a filter longer than the pulse (when the
    longest declared filter is shorter than the pulse: still seen through it)."""
    hst = run.take()
    if not (_listed(hst, capture.LogicCapture.NAME) and _listed(hst, fixture.Pwm.NAME)):
        pytest.skip("the probe does not list oep.fixture.logic and oep.fixture.pwm")
    lc = capture.LogicCapture(hst)
    decl = record.declared(hst, lc.fn)
    glitch_decl = decl["own"].get(_LOGIC_D["glitch_filter"])
    if not glitch_decl:
        pytest.skip("the logic capture declares no glitch_filter")
    group, lo, hi, step = struct.unpack_from("<BIII", glitch_decl[0])
    ch = run.board.gpio[0]
    if not ch:
        pytest.skip("no free channel in the board table")
    pwm = fixture.Pwm(hst)
    hz, duty = 100_000, 1311                                       # 2 % of 10 us: 200 ns pulses
    rate = 20_000_000
    rec = run.record("capture_glitch_filter", channel=ch, declared={"group": group, "min_ns": lo, "max_ns": hi, "step_ns": step})
    core.plan_apply(hst, [(lc.fn, 0, ch)] + pwm.assignments(ch))
    runs = []
    try:
        made = pwm.start(0, hz, duty)
        pulse_ns = made.duty / 65536 * 1e9 / made.hz                # the high pulse as made
        # a filter longer than the pulse removes it; a probe whose longest filter is shorter than the pulse (an ESP32-P4's
        # pin filter) is checked the other way: its longest filter keeps the pulse
        longer = hi >= pulse_ns * 2
        for ns in (0, max(lo, int(pulse_ns * 2) // step * step) if longer else hi):
            cfg = lc.configure(rate=rate, samples=8192, options={"glitch_filter": {group: ns}})
            lc.start()
            (seg,) = lc.wait(timeout=5.0)
            bits = lc.channel(lc.read_segment(seg), 0, seg.samples)
            runs.append({"filter_ns": cfg.used.get("glitch_used", {}).get(group), "pulse_ns": round(pulse_ns),
                         "rate": float(cfg.rate), "ones": sum(bits), "samples": seg.samples})
        assert runs[0]["ones"] > 0, f"no pulse seen without the filter: {runs}"
        if longer:
            assert runs[1]["ones"] == 0, f"pulses seen through a {runs[1]['filter_ns']} ns filter: {runs}"
        else:
            assert runs[1]["ones"] > 0, f"{runs[0]['pulse_ns']} ns pulses lost through a {runs[1]['filter_ns']} ns filter: {runs}"
    finally:
        try:
            pwm.stop(0)
        finally:
            core.plan_release(hst, [lc.fn, pwm.fn])
            rec["runs"] = runs


def test_capture_analog_format_2(run: record.Run):
    """oep-if-capture §1.4 on the probe: a one-shot in format 2 on a free ADC channel, minmax and sum over D 16 - the
    segment's length the blocks' fixed size, every interval min <= max, its sum between points x min and points x max,
    the values within b bits."""
    hst = run.take()
    if not _listed(hst, capture.AnalogCapture.NAME):
        pytest.skip("the probe does not list oep.fixture.analog")
    ana = capture.AnalogCapture(hst)
    decl = record.declared(hst, ana.fn)
    if capture.DATA_FORMAT["analog_blocks"] not in set(decl["own"].get(_ANALOG_D["formats"], [b""])[0]):
        pytest.skip("the analog capture declares no format 2")
    declared = _capture_declared(decl)
    ch = _analog_channel(hst, run.board, decl)
    rate, samples = _capture_rate_samples(declared)
    samples = max(samples, 256)
    rec = run.record("capture_analog_format_2", channel=ch, rate=rate)
    core.plan_apply(hst, [(ana.fn, 0, ch)])
    try:
        both = capture_blocks.MINMAX | capture_blocks.SUM
        cfg = ana.configure(rate=rate, samples=samples, data_format=capture.DATA_FORMAT["analog_blocks"],
                            carriage={0: (both, 16)}, block_max=64)
        ana.start()
        (seg,) = ana.wait(timeout=10.0)
        data = ana.read_segment(seg)
        blocks = ana.analog_blocks(data, seg.samples)
        full = (1 << cfg.bits) - 1
        bad = []
        for b in blocks:
            part = b.channels[0]
            for mn, mx, total, n in zip(part.mins, part.maxs, part.sums, part.points(b.samples)):
                if not (0 <= mn <= mx <= full and n * mn <= total <= n * mx):
                    bad.append((b.first, mn, mx, total, n))
        rec.update(block=cfg.block, bytes=len(data), samples=seg.samples, intervals=sum(len(b.channels[0].mins) for b in blocks),
                   bad=bad[:8])
        assert cfg.format == capture.DATA_FORMAT["analog_blocks"] and cfg.block and not bad, f"{rec}"
    finally:
        core.plan_release(hst, [ana.fn])


def _widest_frontend(declared: dict) -> int | None:
    fes = declared.get("frontends")
    if not fes:
        return None
    return max(fes, key=lambda fe: fes[fe]["max_mv"] - fes[fe]["min_mv"])


def _analog_stats(ana: capture.AnalogCapture, data: bytes, samples: int) -> dict:
    vals = ana.values(data, 0, samples)
    mean = sum(vals) / len(vals)
    mv = ana.millivolts(0, mean)                                    # None: every value clipped at one end
    return {"min": min(vals), "max": max(vals), "mean": round(mean, 1), "mean_mv": None if mv is None else round(mv, 1),
            "full_scale": (1 << ana.config.bits) - 1, "clipped": ana.clip_counts(0, vals)}


def test_capture_analog(run: record.Run):
    hst = run.take()
    if not _listed(hst, capture.AnalogCapture.NAME):
        pytest.skip("the probe does not list oep.fixture.analog")
    ana = capture.AnalogCapture(hst)
    decl = record.declared(hst, ana.fn)
    declared = _capture_declared(decl)
    ch = _analog_channel(hst, run.board, decl)
    rate, samples = _capture_rate_samples(declared)
    fe = _widest_frontend(declared)
    rec = run.record("capture_analog", channel=ch, rate=rate, samples_asked=samples, frontend=fe, declared=declared)
    pull = _Pull(run, hst, ana, [(ana.fn, 0, ch)], [ch], rec, idle_fallback=False)
    kw = {"frontends": {0: fe}} if fe is not None else {}
    wrong, values, captures = [], {}, []
    try:
        rounds = (("pull-up", True), ("pull-down", False)) if pull.checks else (("idle", None),)
        for name, up in rounds:
            if up is not None:
                pull.set(up)
            cfg = _configure(ana, rate, samples, **kw)
            rec["configured"] = _config_record(cfg)
            assert cfg.slot in (8, 16, 32) and 1 <= cfg.bits <= 31 and cfg.offset + cfg.bits <= cfg.slot, f"layout {rec['configured']['layout']}"
            assert cfg.order == [0], f"order {cfg.order} for one channel"
            if fe is not None:
                assert cfg.frontend.get(0) == fe, f"frontend_used {cfg.frontend}, asked {fe}"
            seg, data, timing = _one_shot(ana, cfg, run.board.kind == "virtual")
            captures.append(timing)
            stats = _analog_stats(ana, data, seg.samples)
            values[name] = stats
            assert 0 <= stats["min"] and stats["max"] <= stats["full_scale"]
            if up is not None:
                # the bands: pulled up the pin sits at the supply, over every frontend's range (full scale); pulled down at 0
                band_ok = stats["mean"] >= 0.8 * stats["full_scale"] if up else stats["mean"] <= 0.2 * stats["full_scale"]
                if not band_ok:
                    wrong.append(f"{name}: mean {stats['mean']} of {stats['full_scale']} ({stats['mean_mv']} mV)")
        cal = ana.calibration()
        rec["calibration"] = {"factory": [(fe_, scheme, len(raw)) for fe_, scheme, raw in cal.factory], "vrefint": cal.vrefint,
                              "vrefint_nominal_mv": cal.vrefint_nominal_mv}
    finally:
        pull.release()
        rec.update(values=values, captures=captures, actual_rate=rec.get("configured", {}).get("actual_rate"),
                   layout=rec.get("configured", {}).get("layout"), samples=rec.get("configured", {}).get("samples"),
                   seconds=captures[-1]["window_s"] if captures else None)
    if not pull.checks:
        rec["bands"] = "not checked: the probe shares an analog channel with nothing (oep-if-capture §1.2), so no pull reaches it"
    assert not wrong, "; ".join(wrong)


def test_capture_group(run: record.Run):
    hst = run.take()
    for name in (capture.CaptureGroup.NAME, capture.LogicCapture.NAME, capture.AnalogCapture.NAME):
        if not _listed(hst, name):
            pytest.skip(f"the probe does not list {name}")
    grp, cap, ana = capture.CaptureGroup(hst), capture.LogicCapture(hst), capture.AnalogCapture(hst)
    decl = record.declared(hst, grp.fn)
    tracks_v = decl["own"].get(_GROUP_D["tracks"])
    tracks = list(struct.unpack_from(f"<{tracks_v[0][0]}H", tracks_v[0], 1)) if tracks_v else []
    declared = {"tracks": tracks, "features": decl.get("features")}     # capture §4.3: tracks only
    if cap.fn not in tracks or ana.fn not in tracks:
        pytest.skip(f"the group binds tracks {tracks}, not logic {cap.fn} + analog {ana.fn}")
    chans = list(run.board.gpio)
    if not all(chans):
        pytest.skip("the table gives this board no two free channels for the logic track (OEP_HW_GPIO=a,b names them)")
    a_ch = _analog_channel(hst, run.board, record.declared(hst, ana.fn), exclude=chans)
    l_rate, l_samples = _capture_rate_samples(_capture_declared(record.declared(hst, cap.fn)))
    a_decl = _capture_declared(record.declared(hst, ana.fn))
    a_rate, a_samples = _capture_rate_samples(a_decl)
    fe = _widest_frontend(a_decl)
    rec = run.record("capture_group", logic_channels=chans, analog_channel=a_ch, declared=declared)
    core.plan_apply(hst, [(cap.fn, k, ch) for k, ch in enumerate(chans)] + [(ana.fn, 0, a_ch)])
    bound = False
    try:
        l_cfg = _configure(cap, l_rate, l_samples)
        a_cfg = _configure(ana, a_rate, a_samples, **({"frontends": {0: fe}} if fe is not None else {}))
        rec.update(logic=_config_record(l_cfg), analog=_config_record(a_cfg))
        grp.bind([cap, ana])
        bound = True
        t0 = time.monotonic()
        start_ns = grp.start([cap, ana])
        st = grp.wait(timeout=10.0)
        done_s = time.monotonic() - t0
        rec.update(start_ns=start_ns, group_generation=grp.generation, generations=grp.generations, done_s=round(done_s, 4),
                   state=st.state)
        assert set(grp.generations) == {cap.fn, ana.fn}, f"the start answer names generations for {list(grp.generations)}"
        offsets = {}
        for track, cfg in ((cap, l_cfg), (ana, a_cfg)):
            segs = track.segments()
            assert len(segs) == 1 and segs[0].samples == cfg.samples, f"{track.name}: segments {segs}"
            assert segs[0].generation == grp.generations[track.fn], f"{track.name}: segment generation {segs[0].generation}, start said {grp.generations[track.fn]}"
            data = track.read_segment(segs[0])
            assert len(data) == cfg.bytes
            offsets[track.name] = segs[0].start_ns - start_ns
            assert 0 <= offsets[track.name] <= 1_000_000_000, f"{track.name} started {offsets[track.name]} ns from the group's start"
        rec["track_offset_ns"] = offsets
        window_s = max(float(l_cfg.samples / l_cfg.rate), float(a_cfg.samples / a_cfg.rate))
        rec["window_s"] = round(window_s, 5)
        assert done_s <= window_s + 1.0
    finally:
        if bound:
            try:
                grp.bind([])
            except h.OepError as e:
                rec["unbind_error"] = str(e)
        core.plan_release(hst, [cap.fn, ana.fn])


# ---- 8. fixture i2c-target / spi-target ------------------------------------------------------------------------------------

_I2C_QUEUE_DEPTH = reg.FIXTURE_I2C_TARGET.tlv["describe"]["queue_depth"]
_SPI_QUEUE_DEPTH = reg.FIXTURE_SPI_TARGET.tlv["describe"]["queue_depth"]


def _target_declared(decl: dict, queue_tag: int) -> dict:
    return {"queue_depth": record.own_u(decl, queue_tag, "<B"), "max_clock_hz": decl.get("max_clock_hz"),
            "max_length": decl.get("max_length"), "features": decl.get("features")}


def _plan_roles(board, decl: dict, roles: list[int], env: str) -> dict[int, int]:
    """A free channel for each role (role_channels says which it may take; distinct channels; env `name=ch,ch,...`
    overrides), or the first channel_group when the interface comes as fixed pin sets. Skips when the table has too few."""
    text = os.environ.get(env, "")
    if text:
        chans = [int(v) for v in text.split(",")]
        assert len(chans) == len(roles), f"{env} needs {len(roles)} channels"
        return dict(zip(roles, chans))
    allowed = decl["role_channels"]
    if not allowed and decl["channel_groups"]:
        _, pins = decl["channel_groups"][0]
        return {role: ch for role, ch in pins if role in roles}
    out: dict[int, int] = {}
    for role in roles:
        for ch in _free_channels(board):
            if ch not in out.values() and (role not in allowed or ch in allowed[role]):
                out[role] = ch
                break
        else:
            pytest.skip(f"no free channel of the table for role {role} (allowed {allowed.get(role)}); {env}=<channels> names them")
    return out


def test_i2c_target(run: record.Run):
    """oep-if-fixture §3's one form: configure an address (the target made anew), preload_tx slots (tx_slots counts the
    unread ones, at most queue_depth), read_rx (the lines float: a glitch may make a frame or an error - recorded, not
    judged), configure again (the queue, the slots and the counts emptied), stretch when the ops offer it."""
    hst = run.take()
    if not _listed(hst, fixture.I2cTarget.NAME):
        pytest.skip("the probe does not list oep.fixture.i2c-target")
    t = fixture.I2cTarget(hst)
    decl = record.declared(hst, t.fn)
    roles = _plan_roles(run.board, decl, [t.ROLE_SDA, t.ROLE_SCL], "OEP_HW_I2C")
    rec = run.record("i2c_target", sda=roles[t.ROLE_SDA], scl=roles[t.ROLE_SCL], address=I2C_ADDRESS,
                     declared=_target_declared(decl, _I2C_QUEUE_DEPTH) | {"max_stretch_us": t.max_stretch_us,
                                                                         "internal_pullups": t.internal_pullups})
    core.plan_apply(hst, t.assignments(roles[t.ROLE_SDA], roles[t.ROLE_SCL]))
    try:
        st0 = t.status()
        rec["status_unconfigured"] = dataclasses.asdict(st0)
        assert st0.state == 0, f"state {st0.state} before configure"
        t.configure(I2C_ADDRESS)
        st1 = t.status()
        rec["status_configured"] = dataclasses.asdict(st1)
        assert st1.state == 1 and st1.tx_slots == 0, f"status {st1}"
        depth = rec["declared"]["queue_depth"] or 2
        n = min(depth, 3)
        for i in range(n):
            t.preload_tx(bytes([0xA0 + i, i]))
        st2 = t.status()
        rec["status_preloaded"] = dataclasses.asdict(st2)
        assert st2.tx_slots == n, f"status after {n} preloads: {st2}"
        pending, data = t.read_rx()
        rec["read_rx"] = [pending, data.hex()]
        if t.offers(t.STRETCH):
            t.stretch(0)                                            # off; any state (fixture §3)
            rec["stretch"] = "0 accepted"
        t.configure(I2C_ADDRESS)                                    # made anew (fixture §3)
        st3 = t.status()
        rec["status_configured_again"] = dataclasses.asdict(st3)
        assert st3.state == 1 and st3.tx_slots == 0 and st3.queued == 0 and st3.errors == 0 and st3.rx_frames == 0, \
            f"status after configure again: {st3}"
    finally:
        core.plan_release(hst, [t.fn])


def test_spi_target(run: record.Run):
    hst = run.take()
    if not _listed(hst, fixture.SpiTarget.NAME):
        pytest.skip("the probe does not list oep.fixture.spi-target")
    t = fixture.SpiTarget(hst)
    decl = record.declared(hst, t.fn)
    roles = _plan_roles(run.board, decl, [t.ROLE_SCK, t.ROLE_MOSI, t.ROLE_MISO, t.ROLE_CS], "OEP_HW_SPI")
    rec = run.record("spi_target", sck=roles[t.ROLE_SCK], mosi=roles[t.ROLE_MOSI], miso=roles[t.ROLE_MISO], cs=roles[t.ROLE_CS],
                     declared=_target_declared(decl, _SPI_QUEUE_DEPTH))
    core.plan_apply(hst, t.assignments(roles[t.ROLE_SCK], roles[t.ROLE_MOSI], roles[t.ROLE_MISO], roles[t.ROLE_CS]))
    try:
        st0 = t.status()
        rec["status_unconfigured"] = dataclasses.asdict(st0)
        assert st0.state == 0, f"state {st0.state} before configure"
        t.configure(0, t.MSB_FIRST)
        st1 = t.status()
        rec["status_configured"] = dataclasses.asdict(st1)
        assert st1.state == 1 and st1.mode == 0 and st1.bit_order == 0 and not st1.armed, f"status {st1}"
        t.arm(4, b"\xa5\x5a")
        st2 = t.status()
        rec["status_armed"] = dataclasses.asdict(st2)
        # No controller is wired: no transfer happens, so the arm stays armed (a CS edge without SCK is no transfer, fixture
        # §4; the probe counted such edges as transactions before oep-probe-arduino a3dcabd), and a second arm is refused
        assert st2.armed and st2.queued == 0 and st2.transactions == 0 and st2.errors == 0, f"arm did not arm: {st2}"
        try:
            t.arm(4, b"\x01")
        except h.Unavailable as e:
            rec["second_arm"] = f"refused: {e}"
        else:
            raise AssertionError("a second arm while armed was accepted (fixture §4: one at a time, unavailable)")
        pending, bits, data = t.read_rx()
        rec["read_rx"] = [pending, bits, data.hex()]
        t.configure(0, t.MSB_FIRST)                                 # configure again: made anew (no reset op, fixture §4)
        st3 = t.status()
        rec["status_configured_again"] = dataclasses.asdict(st3)
        assert st3.state == 1 and st3.mode == 0 and st3.bit_order == 0 and not st3.armed and st3.queued == 0 \
            and st3.transactions == 0 and st3.errors == 0, f"status after configure again: {st3}"
    finally:
        core.plan_release(hst, [t.fn])


def test_i2c_controller(run: record.Run):
    """oep-if-fixture §5 with nothing wired (the pads' pull-ups hold the bus high): the clock used at or below the one
    asked, an address NACKed (result 1, a STOP), the bus held without a STOP and let go by a STOP alone, the counters."""
    hst = run.take()
    if not _listed(hst, fixture.I2cController.NAME):
        pytest.skip("the probe does not list oep.fixture.i2c-controller")
    c = fixture.I2cController(hst)
    decl = record.declared(hst, c.fn)
    roles = _plan_roles(run.board, decl, [c.ROLE_SDA, c.ROLE_SCL], "OEP_HW_I2C_CONTROLLER")
    rec = run.record("i2c_controller", sda=roles[c.ROLE_SDA], scl=roles[c.ROLE_SCL],
                     declared={"max_clock_hz": c.max_clock_hz, "min_clock_hz": c.min_clock_hz, "max_length": c.max_length,
                               "max_stretch_timeout_us": c.max_stretch_timeout_us, "internal_pullups": c.internal_pullups})
    core.plan_apply(hst, c.assignments(roles[c.ROLE_SDA], roles[c.ROLE_SCL]))
    try:
        assert c.status().state == 0
        asked = 100000
        used = c.configure(asked, 1000)
        rec["clock_used"] = used
        assert c.min_clock_hz <= used <= asked, f"SCL {used} for {asked} asked"
        t = c.write_read(I2C_ADDRESS, b"\x00", 1)
        rec["write_read"] = dataclasses.asdict(t)
        if not c.internal_pullups:
            return   # the bus floats without its own pull-ups: nothing to judge
        assert t.result == c.ADDRESS_NACK and t.at == 0 and t.data == b"", f"nobody wired, yet {t}"
        t = c.write(I2C_ADDRESS, b"", stop=False)
        assert t.result == c.ADDRESS_NACK and not c.status().held   # a NACK sends its STOP whatever the flag
        c.stop()                                                    # n 0: nothing held, nothing sent
        st = c.status()
        rec["status"] = dataclasses.asdict(st)
        assert st.state == 1 and not st.held and st.transfers == 2 and st.errors == 2, f"status {st}"
    finally:
        core.plan_release(hst, [c.fn])


def test_spi_controller(run: record.Run):
    """oep-if-fixture §6 with nothing wired: the clock used at or below the one asked, two transfers back to back whose
    gap / setup / hold are at least the times asked (MISO floats: its bytes recorded, not judged), the counter."""
    hst = run.take()
    if not _listed(hst, fixture.SpiController.NAME):
        pytest.skip("the probe does not list oep.fixture.spi-controller")
    c = fixture.SpiController(hst)
    decl = record.declared(hst, c.fn)
    roles = _plan_roles(run.board, decl, [c.ROLE_SCK, c.ROLE_MOSI, c.ROLE_MISO, c.ROLE_CS], "OEP_HW_SPI_CONTROLLER")
    rec = run.record("spi_controller", sck=roles[c.ROLE_SCK], mosi=roles[c.ROLE_MOSI], miso=roles[c.ROLE_MISO],
                     cs=roles[c.ROLE_CS], declared={"max_clock_hz": c.max_clock_hz, "min_clock_hz": c.min_clock_hz,
                                                    "max_length": c.max_length, "time_step_ns": c.time_step_ns,
                                                    "modes": c.modes, "max_delay_ns": c.max_delay_ns})
    core.plan_apply(hst, c.assignments(roles[c.ROLE_SCK], roles[c.ROLE_MOSI], roles[c.ROLE_MISO], roles[c.ROLE_CS]))
    try:
        assert c.status().state == 0
        asked = min(1000000, c.max_clock_hz or 1000000)
        used = c.configure(0, c.MSB_FIRST, asked)
        rec["clock_used"] = used
        assert c.min_clock_hz <= used <= asked, f"SCK {used} for {asked} asked"
        items = [fixture.SpiItem(b"\x9f\x00", 0, 1000, 500), fixture.SpiItem(b"\x01", 5000, 2003, 0)]
        done = c.transfer(items)
        rec["transfer"] = [dataclasses.asdict(d) | {"rx": d.rx.hex()} for d in done]
        assert [len(d.rx) for d in done] == [2, 1]
        assert done[0].gap_ns == 0
        for it, d in zip(items[1:], done[1:]):
            assert d.gap_ns >= it.gap_ns, f"gap {d.gap_ns} for {it.gap_ns} asked"
        for it, d in zip(items, done):
            assert d.setup_ns >= it.setup_ns and d.hold_ns >= it.hold_ns, f"times {d} for {it} asked"
        st = c.status()
        rec["status"] = dataclasses.asdict(st)
        assert st.state == 1 and st.transfers == 2, f"status {st}"
        if run.board.kind != "virtual" and _listed(hst, capture.LogicCapture.NAME):
            _spi_controller_clock(hst, c, roles, asked, rec)
    finally:
        core.plan_release(hst, [c.fn])


def _spi_controller_clock(hst, c, roles: dict, asked: int, rec: dict) -> None:
    """The SCK on the line, by the probe's own logic capture of SCK and CS: configure's answer is the frequency really
    used (fixture §6). The median period is judged: an interrupt may stretch one."""
    cap = capture.LogicCapture(hst)
    lines = [roles[c.ROLE_SCK], roles[c.ROLE_CS]]
    allowed = record.declared(hst, cap.fn)["role_channels"]
    if any(role in allowed and ch not in allowed[role] for role, ch in enumerate(lines)):
        rec["clock_measured"] = "the logic capture does not take these channels"
        return
    core.plan_apply(hst, [(cap.fn, role, ch) for role, ch in enumerate(lines)])
    try:
        measured = rec["clock_measured"] = {}
        for hz in sorted({asked, asked // 4}):
            used = c.configure(0, c.MSB_FIRST, hz)
            falling = 1                                               # the edge trigger's value (capture §4.2)
            try:
                cfg = cap.configure(rate=used * 32, samples=32 * 80, trigger=(capture.EDGE, 1, falling))
            except h.Unsupported as e:
                measured[hz] = f"the logic capture refused (tag {e.tag})"
                continue
            cap.start()
            time.sleep(0.02)
            c.transfer([fixture.SpiItem(bytes(8), 0, 1000, 1000)])
            seg = cap.wait(timeout=5)[0]
            sck = cap.channel(cap.read_segment(seg), 0, seg.samples)
            rises = [i for i in range(1, len(sck)) if sck[i] and not sck[i - 1]]
            assert len(rises) == 64, f"{len(rises)} SCK pulses for 8 bytes"
            periods = sorted(b - a for a, b in zip(rises, rises[1:]))
            median = periods[len(periods) // 2]
            measured[hz] = {"used": used, "median_hz": round(float(cfg.rate) / median)}
            whole = float(cfg.rate) / used                            # a period in samples: the median is within one
            assert abs(median - whole) <= 1 + whole * 0.02, f"SCK {measured[hz]} for {hz} asked"
    finally:
        core.plan_release(hst, [cap.fn])


# ---- 9. the target's console -------------------------------------------------------------------------------------------------

_MECHANISMS = reg.TARGET_CONSOLE.tlv["describe"]["mechanism"]


def test_console(run: record.Run):
    spec = os.environ.get("OEP_HW_TARGET", "")
    if not spec:
        pytest.skip("no target wired (OEP_HW_TARGET=<name>[@swdio[,swclk]] says one is): the console needs a wire connection")
    hst = run.take()
    if not _listed(hst, console_mod.Console.NAME):
        pytest.skip("the probe does not list oep.target.console")
    name, _, pins_text = spec.partition("@")
    wires, pairs = _wire_for(hst, pins_text)
    wire = riscv.Wire(hst, wires[0])
    con = console_mod.Console(hst)
    rec = run.record("console", target=name, wire=wires[0])
    found = _scan_settled(wire, pairs, rec)
    assert found, "scan found no target"
    conn, status = wire.attach(halt=False, pins=found[0].pins,         # running: whatever it prints is what arrives
                               idle_clock=_idle_clock(wires[0], rec))
    rec.update(connection=conn, dmstatus=f"{status:#010x}")
    seen = bytearray()
    try:
        # A probe with several wires may have a console per wire (instances): the one that serves this connection is
        # the one whose open does not answer no_connection, nor unavailable wrong_state (another interface's
        # connection, core §9).
        for fn in core.find_all(hst, console_mod.Console.NAME):
            con.fn = fn
            decl = record.declared(hst, con.fn)
            mechanisms = [v.decode() for v in decl["own"].get(_MECHANISMS, [])]   # a named list (core §7.7)
            mechanism = con.DMSEQ if con.DMSEQ in mechanisms or not mechanisms else mechanisms[0]
            rec.update(console_fn=fn, mechanisms=mechanisms, mechanism=mechanism)
            try:
                stream = con.open(conn, mechanism)
                break
            except h.NoResource:
                rec.setdefault("no_connection_on", []).append(fn)
            except h.Unavailable as e:
                if e.cause != "wrong_state":
                    raise
                rec.setdefault("wrong_state_on", []).append(fn)
        else:
            pytest.fail(f"no oep.target.console serves connection {conn} of {wires[0]}")
        rec.update(stream=stream)
        backlog = con.read(con.FROM_OLDEST, 0, 1000)
        rec["backlog_bytes"] = len(backlog.data)
        io = console_mod.ConsoleIO(con)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            seen += io.read(512)
            time.sleep(0.02)
        rec.update(bytes_seen=len(seen), lost=io.lost, marks=len(con.marks()),
                   streams=[dataclasses.asdict(s) for s in con.streams()], sample=bytes(seen[:64]).decode("ascii", "replace"))
        assert any(s.stream == stream and s.connection == conn and s.mechanism == mechanism for s in con.streams()), \
            "the streams list does not show the stream just opened"
        con.close()
    finally:
        try:
            wire.detach(conn)
        except h.OepError as e:
            rec["detach_error"] = str(e)


# ---- network (transports §7) ------------------------------------------------------------------------------------

def test_network(run: record.Run):
    """fn 0's network (lock-free) and, with OEP_WIFI_SSID_<n> / OEP_WIFI_PASS_<n> (n the entry), the Wi-Fi values: set
    and saved - the bench's own settings, left on the probe - then the link waited for. An entry whose ssid is the
    probe's already keeps its passphrase unless one is given (a secret: it cannot be compared)."""
    hst = run.take()
    if not core.offers(hst, 0, settings.OP["network"]):
        pytest.skip("the probe offers no network (transports §7.3)")
    st = settings.Settings(hst)
    netifs = list(st.catalog().netif.values())
    net = st.network()
    rec = run.record("network", netifs=netifs, tcp_port=net.tcp_port,
                     before=[{"netif": n.netif, "state": n.state, "reason": n.reason} for n in net.netifs])
    wanted = {int(k.rsplit("_", 1)[1]): v for k, v in os.environ.items() if k.startswith("OEP_WIFI_SSID_")}
    if not wanted or "wifi" not in netifs:
        return
    have = {n: v for c, n, v in st.show() if c == settings.CORE_CATEGORY}
    values, unchanged = {}, []
    for n, ssid in sorted(wanted.items()):
        passphrase = os.environ.get(f"OEP_WIFI_PASS_{n}")
        if passphrase is None and have.get(f"wifi.{n}.ssid") == ssid:
            unchanged.append(n)   # the probe's already, its passphrase kept (a secret: it cannot be compared)
        elif passphrase is not None:
            values[f"wifi.{n}.ssid"] = ssid
            if passphrase:
                values[f"wifi.{n}.passphrase"] = passphrase
        else:
            pytest.fail(f"OEP_WIFI_SSID_{n} is not the probe's entry {n}: give OEP_WIFI_PASS_{n} ('' for an open one)")
    if values:
        st.set_named(settings.CORE_CATEGORY, values)
        st.save()
    rec.update(entries=sorted(wanted), set=len(values), unchanged=unchanged)
    deadline = time.monotonic() + _env_int("OEP_HW_WIFI_WAIT_S", 30)
    began = time.monotonic()
    while True:
        (row,) = [n for n in st.network().netifs if n.netif == "wifi"]
        if row.state == "up" or time.monotonic() > deadline:
            break
        time.sleep(0.5)
    rec.update(state=row.state, reason=row.reason, entry=row.entry, rssi=row.rssi, address_given=row.address is not None,
               seconds=round(time.monotonic() - began, 1), tcp_port=st.network().tcp_port)
    assert row.state == "up" and row.address, f"the wifi netif is {row.state} ({row.reason})"


# ---- 10. port_speed (UART bridge) --------------------------------------------------------------------------------------------

def test_port_speed(run: record.Run):
    board = run.board
    hst = run.take()
    limits = hst.confirmed()
    info = run.firmware.get("after") or {}
    if not any(t["kind"] == core.TRANSPORT_KIND["uart_bridge"] for t in info.get("transports", ())) \
            or getattr(hst.link, "framing", "") != "cobs":
        pytest.skip("port_speed is for a UART bridge probe only")
    if not info.get("port_speed"):
        pytest.skip("the probe offers no oep.probe.link, or its oep.probe.link's ops do not set port_speed")
    inflight = sorted({1, limits["max_inflight"]})
    frames = _env_int("OEP_HW_FRAMES", 100)
    timeout = float(os.environ.get("OEP_HW_LT_TIMEOUT", "") or linktest.default_timeout(hst))   # 0.3, TCP 3
    rates = [None] + list(board.rates)
    rec = run.record("port_speed", rates=[r or "now" for r in rates], inflight=inflight, frames=frames,
                     size=core.link_size(limits["max_frame"]), timeout=timeout)
    rows, failing = [], []
    baseline: dict[tuple[str, int], float] = {}
    passed_rates: list[int] = []
    failed_rates: list[int] = []
    t0 = time.monotonic()
    for asked, result in zip(rates, linktest.matrix(hst, rates=rates, patterns=list(linktest.PATTERNS), inflight=inflight,
                                                    frames=frames, timeout=timeout)):
        row = {"asked": asked or "now", "rate": result.rate, "actual": result.actual, "switched": result.switched,
               "why": result.why, "cells": []}
        row_failing: list[str] = []
        for c in result.cells:
            cell = dataclasses.asdict(c)
            if not c.error:
                cell["error_rate"] = round(c.error_rate, 4)
                key = (c.pattern, c.inflight)
                if asked is None:
                    baseline[key] = c.error_rate          # the boot speed: the baseline for the same flow
                elif c.inflight == 1:
                    threshold = max(2 * baseline.get(key, 0.0), ERROR_RATE_FLOOR)
                    cell["threshold"] = round(threshold, 4)
                    if c.broken + c.lost >= MIN_BAD_FRAMES and c.error_rate > threshold:
                        row_failing.append(f"{c.pattern} x1: {c.error_rate * 100:.1f} % > {threshold * 100:.1f} % "
                                           f"(broken {c.broken}, lost {c.lost}, baseline {baseline.get(key, 0.0) * 100:.1f} %)")
            row["cells"].append(cell)
        if result.why and asked is None:
            failing.append(f"the speed in force: {result.why}")
        if asked is not None and result.switched:
            # the guide keeps the first candidate whose flows pass: a candidate that fails is recorded, the run fails only when
            # no candidate passes (a bridge's marginal rate is a fact about the bridge, not about the probe or the client)
            row["passed"] = not row_failing
            row["failing"] = row_failing
            (passed_rates if not row_failing else failed_rates).append(result.rate)
        rows.append(row)
        print("  " + result.text().replace("\n", "\n  "), flush=True)
    if failed_rates and not passed_rates:
        failing.append("no candidate passed: " + "; ".join(f"{r['rate']}: {', '.join(r['failing'])}" for r in rows if r.get("failing")))
    rec.update(results=rows, seconds=round(time.monotonic() - t0, 1), failing=failing, passed_rates=passed_rates,
               failed_rates=failed_rates,
               link_counters={"corrupt": hst.link.corrupt, "stale": hst.link.stale, "noise": hst.link.noise,
                              "retries": hst.link.retries, "resyncs": hst.link.resyncs})
    assert not failing, "; ".join(failing)


# ---- 11. the session --------------------------------------------------------------------------------------------------------

def test_session(run: record.Run):
    hst = run.require()
    try:
        if hst.session is not None:
            hst.end()
    except h.OepError:
        pass
    hst.session = None
    rec = run.record("session")
    opened = hst.open(lease_ms=1000, owner="oep tests/hw lease")
    rec.update(lease_ms=opened.lease_ms, boot_id=opened.boot_id)
    assert opened.lease_ms == 1000
    lapsed = hst.session
    hst.keepalive()
    time.sleep(1.6)
    with pytest.raises(h.NoSession) as e:                          # released at the lapse, no resume (core §6.2, §9)
        hst.keepalive()
    rec["after_lapse"] = str(e.value)
    assert hst.session is None
    hst.open(lease_ms=3000)
    old = hst.session
    assert old != lapsed
    forced = hst.open(lease_ms=3000, force=True, owner="oep tests/hw force")
    new = hst.session
    rec.update(forced_new_id=new != old, forced_lease_ms=forced.lease_ms)
    assert new != old
    hst.session = old
    with pytest.raises(h.Locked) as locked:
        hst.keepalive()
    rec["old_id_after_force"] = str(locked.value)
    hst.session = new
    hst.end()
    hst.session = old
    with pytest.raises(h.NoSession) as gone:                       # the lock free: every id is no_session
        hst.keepalive()
    rec["old_id_after_end"] = str(gone.value)
    hst.session = None
