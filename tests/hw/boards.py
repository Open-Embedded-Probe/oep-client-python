"""The board table: every board the hardware test knows, keyed by its board-identify id (or, for a USB probe no bridge
gives an id, its unit id = its USB serial). OEP_HW_BOARDS is a comma list of these keys.

Each entry says what the board is (kind: how it is flashed), which sketch.yaml profile of oep-probe-arduino's
examples/Firmware/OepProbe builds its firmware, how to reach its OEP port after a flash, and the describe model the
firmware reports. The defaults a test needs on that board (two free GPIO channels, a UART RX / TX pair, the port_speed
candidates of a bridge) are here too; the environment overrides them (OEP_HW_GPIO, OEP_HW_UART, OEP_HW_RATES). A
channel is free when the board wires it to nothing; 0 = none, and the tests that need one skip.

Port forms (see oep_client.link.open_host):
  /run/board-identify/by-id/<id>   a serial port: a USB-UART bridge (classic ESP32) - also where esptool flashes
  oep://<unit_id>?via=usb          the probe whose USB serial is the unit id (ESP32-P4: vendor bulk, then HID)
  oep://<unit_id>?via=cdc          the CDC serial port of the USB device whose serial is the unit id (RP2040 / RP2350),
                                   found by open_host (the kernel names it /dev/ttyACMn as it pleases);
                                   also the port the 1200-baud touch goes to before a flash
  oep://<unit_id>?via=net          a probe on the network, found by DNS-SD (_oep._tcp, TXT unit_id; transports §3)
  tcp://<host>:<port>              a probe on the network at that address (where mDNS does not reach: WSL 2's NAT, a
                                   router between; tcp://<host> alone takes the port DNS-SD finds)

A TCP board (kind tcp) is never flashed: put the firmware on and give it its network through the board's serial / USB
entry first (its own run). OEP_HW_BOARDS
may also name a TCP probe directly - `oep://<unit_id>?via=net` or `tcp://<host>:<port>` - as a board of kind tcp with no table
entry (no expected model, no free channels unless OEP_HW_GPIO / OEP_HW_UART / OEP_HW_DISABLE give them).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, replace

BY_ID = "/run/board-identify/by-id"


@dataclass(frozen=True)
class Board:
    id: str                              # board-identify id, or the unit id
    kind: str                            # esp32 (esptool merged.bin) | esp32p4 (USB DFU app.bin) | esp32p4-usj (esptool
                                         # merged.bin over the P4's USB-Serial/JTAG) | rp2 (BOOTSEL uf2) | virtual |
                                         # esp32-usb (esptool merged.bin through its USB-UART bridge, the OEP port
                                         # on the chip's own USB: an ESP32-S3 ...) | tcp (on the network: never
                                         # flashed here)
    profile: str                         # sketch.yaml profile in examples/Firmware/OepProbe
    model: str                           # describe's model ("": not checked)
    port: str                            # the OEP port after flashing (forms above)
    unit_id: str | None = None           # the USB serial (p4 / rp2); the bridge boards learn theirs from describe
    flash_port: str | None = None        # esp32: the bridge (esptool); rp2: the CDC port for the 1200-baud touch (None: = port)
    usbip_busid: str | None = None       # WSL: usbipd busid to attach again after a DFU reboot (p4)
    rates: tuple[int, ...] = ()          # port_speed candidates (UART bridge only)
    gpio: tuple[int, int] = (0, 0)       # two free channels for the gpio set / read test and the logic capture (drive, pull)
    disable: int = 0                     # a third free channel the config test disables, then enables again
    label: int = 0                       # the channel the config test labels (0: gpio[0]); neither it nor disable is driven
    uart: tuple[int, int] = (0, 0)       # (rx, tx) channels for the uart configure test
    analog: int = 0                      # an ADC channel wired to nothing, for the analog tests when no other is free
    virtual_profile: str | None = None   # kind virtual: the oep_client.virtual_bench profile served on a pty
    notes: str = ""

    @property
    def resettable(self) -> bool:
        """A classic ESP32 behind a USB-UART bridge whose auto-reset circuit wires EN / IO0 to RTS / DTR: the host can
        reboot it (flash.hard_reset). A USB probe has no such line from the host; the virtual bench has nothing to reset."""
        return self.kind == "esp32"

    @property
    def usb(self) -> bool:
        """The probe is itself a USB device (its own restart takes it off the bus and back): the P4s and the RP2s."""
        return self.kind in ("esp32p4", "esp32p4-usj", "esp32-usb", "rp2")

    @property
    def tcp(self) -> bool:
        """Reached over TCP (Wi-Fi): flashed through its other entry, never here."""
        return self.kind == "tcp"

    @property
    def shared(self) -> bool:
        """A jig of the ArduinoCore-CH32RV bench: running on it needs the bench's permission first (README)."""
        return "jig" in self.notes


# The resident bench (oep-bench hosts/native-linux/README.ja.md, its inventory is the source of what each probe's pins go
# to): an entry's channels are ones its inventory wires to nothing. A probe off that inventory is not in this table: name
# it with oep://<unit_id> and give its free channels through the environment.
#
# The classic ESP32 firmware's channels: 4-5, 13-14, 16-19, 21-23, 25-27, 32-36, 39.
# The V003 jig (ESP32-D0WD-V3 + CH340): SWIO 16, NRST 23, and every other output-capable channel (4, 5, 13, 14, 17-19, 21,
# 22, 25-27, 32, 33) goes to a V003 pad. Left: 34-36 and 39, inputs with no pulls - no gpio pair, no UART TX (gpio /
# capture / capture_group skip; uart runs on the jig's settings plan, or skips). config labels 35 and disables 34 (neither
# driven); the analog capture reads 34.
_ESP32_V003_JIG = dict(label=35, disable=34, rates=(921600, 500000))
# ESP32-P4: GPIO 24 / 25 are the USB-Serial/JTAG. 34-38 are the P4 straps, read only at a chip reset, when the probe
# drives no pin: disable 34 is never driven, TX 37 only while planned. 7 / 8 / 35 high and 51 low on the WT9932 boards.
_P4 = dict(gpio=(32, 33), disable=34, uart=(36, 39), analog=17)


def _p4(unit: str, profile: str, notes: str, **channels) -> Board:
    """A resident OEP probe on a WT9932P4(X)-TINY: HS USB, written by DFU, keyed by its unit id."""
    return Board(unit, "esp32p4", profile, profile, f"oep://{unit}?via=usb", unit_id=unit, notes=notes,
                 **{**_P4, **channels})


TABLE: dict[str, Board] = {b.id: b for b in (
    Board("esp32-d0wd-v3-0070070d9394", "esp32", "esp32", "esp32", f"{BY_ID}/esp32-d0wd-v3-0070070d9394",
          flash_port=f"{BY_ID}/esp32-d0wd-v3-0070070d9394",
          notes="resident 8-1: V003 jig (classic ESP32 + CH340, a UIAPduino on every pin)", **_ESP32_V003_JIG),
    _p4("80f1b2d835d6", "esp32p4x", "resident 4-1: X035 boards and Picos", gpio=(30, 31), disable=29),
    _p4("e8f60ae84e28", "esp32p4x", "resident 5-1: a CH32V203C8T6 board", analog=50),
    _p4("30eda0e31108", "esp32p4", "resident 5-2: a CH32V205RCT6 board and a Pico", analog=53),
    _p4("e8f60ae84dc2", "esp32p4x", "resident 6-2: a CH32H417QEU6 board and a Pico", analog=18),
    _p4("80f1b2d80946", "esp32p4x", "resident 6-3: a CH32X315MCU6 board, a Pico and an H417's SWIO", analog=18),
    _p4("e8f60ae84dc6", "esp32p4x", "resident 7-3: a CH32L103C8T6 board and a Pico", analog=18),
    _p4("30eda0e343c6", "esp32p4", "resident 7-4: a CH32V006K8U6 board on nearly every pin", gpio=(33, 42)),
    _p4("30eda0e34a0e", "esp32p4", "resident 8-3: a CH32V003F4P6 board"),
    _p4("80f1b2d80a34", "esp32p4x", "resident 8-4: a CH32V103R8T6 board", gpio=(33, 46), analog=21),
    Board("esp32-series-30eda0ea068b", "esp32p4-usj", "esp32p4", "esp32p4", "oep://30eda0ea068b?via=usb",
          unit_id="30eda0ea068b", flash_port=f"{BY_ID}/esp32-series-30eda0ea068b",
          notes="resident 9-1 (ESP32-P4, FS USB-Serial/JTAG port only): a CH32V407WEU6 board; 4 / 5 / 19 / 21-23 / 31 are "
                "another bench's lines: the tests never drive them nor turn them into ADC inputs", **_P4),
    Board("152a3f44e820407f", "rp2", "rp2040", "rp2040", "oep://152a3f44e820407f?via=cdc", unit_id="152a3f44e820407f",
          gpio=(2, 3), disable=4, uart=(17, 16), analog=26,
          notes="resident 10-1 (Raspberry Pi Pico, RP2040): a Pico's SWD on GP0 / GP1 (rp2040-407f.swdio / .swclk), "
                "a Pico 2's (RP2350) on GP12 / GP13 (rp2350-407f.swdio / .swclk), a CH32V003's SWIO on GP5 "
                "(v003f4p6-407f.swio@pd1), a CH32X035F8U6's RVSWD on GP9 / GP8 (x035f8u6-407f.swdio@pc18 / .swclk@pc19), "
                "GP16 and GP17 joined by a jumper (UART0 TX / RX), GP26 (ADC0) free: OEP_HW_RP2=rp2040-407f or rp2350-407f for the rp2_swd "
                "test"),
    # No hardware: the virtual bench on a pty (oep_client.virtual_bench_serve). A dry run of the test logic, never a release test.
    Board("virtual-esp32-v003", "virtual", "esp32", "esp32", "", virtual_profile="esp32-v003", gpio=(25, 26), disable=33,
          uart=(21, 22), rates=(921600, 500000), notes="oep_client.virtual_bench esp32-v003 on a pty; flashing is a no-op"),
)}


def selected() -> list[Board]:
    """The boards OEP_HW_BOARDS names, in that order (an unknown id raises). Environment overrides apply to all."""
    ids = [s.strip() for s in os.environ.get("OEP_HW_BOARDS", "").split(",") if s.strip()]
    out = []
    for i in ids:
        if i not in TABLE and i.startswith(("oep://", "tcp://")):
            out.append(_override(tcp_board(i)))
            continue
        if i not in TABLE:
            raise KeyError(f"OEP_HW_BOARDS: {i!r} is not in tests/hw/boards.py ({', '.join(TABLE)}), nor "
                           "oep://<unit_id>?via=net / tcp://<host>:<port>")
        out.append(_override(TABLE[i]))
    return out


def tcp_board(target: str) -> Board:
    """A probe on the network named in OEP_HW_BOARDS (oep://<unit_id>?via=net or tcp://<host>[:<port>]): kind tcp,
    nothing expected of its model, no free channels but the environment's."""
    from oep_client import link
    unit = link.parse_address(target).probe if target.startswith("oep://") else None
    return Board(target, "tcp", "", "", target, unit_id=unit, notes="a TCP probe named in OEP_HW_BOARDS")


def _pair(text: str) -> tuple[int, int]:
    a, b = (int(v) for v in text.split(","))
    return a, b


def _override(b: Board) -> Board:
    env = os.environ
    kw: dict = {}
    if env.get("OEP_HW_GPIO"):
        kw["gpio"] = _pair(env["OEP_HW_GPIO"])
    if env.get("OEP_HW_DISABLE"):
        kw["disable"] = int(env["OEP_HW_DISABLE"])
    if env.get("OEP_HW_UART"):
        kw["uart"] = _pair(env["OEP_HW_UART"])
    if env.get("OEP_HW_RATES"):
        kw["rates"] = tuple(int(v) for v in env["OEP_HW_RATES"].split(",") if v.strip())
    if env.get("OEP_HW_USBIP_BUSID"):
        kw["usbip_busid"] = env["OEP_HW_USBIP_BUSID"]
    return replace(b, **kw) if kw else b


def resolve_port(b: Board) -> str:
    """The target string for oep_client.link.open_host (an oep:// address finds its route itself)."""
    return b.port


def cdc_port(unit_id: str) -> str:
    """The serial port of the USB device whose serial number is `unit_id` (pyserial list_ports)."""
    from serial.tools import list_ports
    want = unit_id.lower()
    for p in list_ports.comports():
        if (p.serial_number or "").lower() == want:
            return p.device
    raise FileNotFoundError(f"no serial port of a USB device with serial {unit_id}")
