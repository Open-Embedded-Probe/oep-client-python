"""What the host knows about target families, in one table: which wire, the reset vector, how to read whether the reset
line (NRST) exists, the line settings to attach with. The probe knows none of it (oep-if-debug: the host knows the
target). `oep pins` and anything else that meets a target by its target_id read it from here; each family's notes
say what was measured.

A family is matched by the target_id an attach reports (scheme 1 = dmi_7f: the u32 at DMI address 0x7F, which on these
parts equals the chip's ESIG ID):
`ids` are (mask, value) pairs on that u32. A family without ids is known by name only (its target_id is not recorded
yet). Reading the option bytes is read-only here: nothing in this module writes them.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Callable

from . import registry as reg

SCHEME_DMI_7F = reg.COMMON.enum["target_id_scheme"]["dmi_7f"]   # the u32 at DMI 0x7F (oep-if-debug §3)


@dataclass(frozen=True)
class NrstState:
    """The reset line as the option bytes set it. enabled False: the pin is a GPIO and there is no reset line to find."""
    enabled: bool
    detail: str
    raw: int                        # the option word read


@dataclass(frozen=True)
class Family:
    name: str
    wire: str                       # swio, rvswd, swd
    ids: tuple[tuple[int, int], ...] = ()          # (mask, value) on the scheme-1 target_id; () = not recorded
    reset_vector: int = 0           # where an attach under reset stops (dpc)
    max_speed: int | None = None    # Hz to attach / scan with (None: the wire's own)
    nrst: Callable | None = field(default=None, compare=False)   # nrst(dm) -> NrstState, the hart halted; None: unknown
    gpio_ports: str = ""            # the GPIO ports the map step reads (letters, at GPIO_BASE + GPIO_STEP x index); "": none
    gpio_pads: int = 0              # pads per port: 8 (CFGLR), 16 (+ CFGHR) or 24 (+ CFGXR)
    debug_pads: tuple[str, ...] = ()   # the target's own debug pads: the map step never touches their configuration
    reset_line: bool = True         # False: no NRST to look for (the reset step is skipped)
    nrst_pad: str = ""              # the pad that is NRST (when the target's settings make it so): its label's @P
    bonded: tuple[tuple[str, str], ...] = ()   # pads bonded to one lead inside the package: the map names them as one
    notes: str = ""
    no_map: str = ""                # why the map step must not drive this family's pads (it then maps nothing)

    def matches(self, target_id: tuple[int, bytes] | None) -> bool:
        if not target_id or target_id[0] != SCHEME_DMI_7F or len(target_id[1]) != 4:
            return False
        value = struct.unpack("<I", target_id[1])[0]
        return any(value & mask == want for mask, want in self.ids)


V00X_OPTION = 0x1FFFF800            # word0 = RDPR, nRDPR, USER, nUSER (bytes, little-endian)
V00X_RST_MODE = {0: "128 us", 1: "1 ms", 2: "12 ms"}   # USER bits[4:3]: the NRST ignore window; 3 = the pin is a GPIO


def v00x_nrst_from_word(word: int, pin: str = "PD7") -> NrstState:
    """CH32V00x (and the CH32X035, its NRST on PA21): USER (byte 2 of the option word) bits[4:3] = RST_MODE: 11 = the
    pin is a GPIO, no NRST (as shipped); 00 / 01 / 10 = NRST on, ignored for 128 us / 1 ms / 12 ms. USER and nUSER
    must be complements."""
    user, nuser = (word >> 16) & 0xFF, (word >> 24) & 0xFF
    if user ^ nuser != 0xFF:
        return NrstState(False, f"option bytes unreadable as such (USER {user:#04x}, nUSER {nuser:#04x})", word)
    mode = (user >> 3) & 3
    if mode == 3:
        return NrstState(False, f"RST_MODE 11 (USER {user:#04x}): {pin} is a GPIO, no NRST", word)
    return NrstState(True, f"RST_MODE {mode:02b} (USER {user:#04x}): NRST on {pin}, {V00X_RST_MODE[mode]} ignore window",
                     word)


def v00x_nrst(dm) -> NrstState:
    """Read (never write) the CH32V00x option word through a halted hart's riscv-dm."""
    return v00x_nrst_from_word(dm.read32(V00X_OPTION))


def v00x_nrst_package(dm) -> NrstState:
    """The CH32V002 / V004-V007's option word: the V003's layout, the reset pin the package's (not told by the ID)."""
    return v00x_nrst_from_word(dm.read32(V00X_OPTION), "the package's reset pin")


def x035_nrst(dm) -> NrstState:
    """The CH32X035's option word: the V00x's layout, NRST on PA21 (lead 7 of the LQFP48; 4-2, 2026-10-30: RST_MODE 01
    reset it through PA21, 11 left PA21 a GPIO)."""
    return v00x_nrst_from_word(dm.read32(V00X_OPTION), "PA21")


def x315_nrst(dm) -> NrstState:
    """The CH32X315's option word (CH32X315RM, user option bytes): USER bit 3 = CFGRSTEN, 0 = NRST on PD2, 1 = off
    (as shipped). USER and nUSER must be complements."""
    word = dm.read32(V00X_OPTION)
    user, nuser = (word >> 16) & 0xFF, (word >> 24) & 0xFF
    if user ^ nuser != 0xFF:
        return NrstState(False, f"option bytes unreadable as such (USER {user:#04x}, nUSER {nuser:#04x})", word)
    if user & 0x08:
        return NrstState(False, f"CFGRSTEN 1 (USER {user:#04x}): PD2 is a GPIO, no NRST", word)
    return NrstState(True, f"CFGRSTEN 0 (USER {user:#04x}): NRST on PD2", word)


# The CH32 GPIO block every family here shares: port k at GPIO_BASE + GPIO_STEP * k, its pads' 4-bit configuration in
# CFGLR (0-7), CFGHR (8-15) and CFGXR (16-23, the CH32X035), its input levels in INDR; the port's clock enable is bit
# 2 + k of RCC APB2PCENR. A pad's configuration 0x4 is a floating input.
GPIO_BASE, GPIO_STEP = 0x40010800, 0x400
GPIO_CFG = (0x00, 0x04, 0x1C)
GPIO_INDR = 0x08
GPIO_BSHR = 0x10                       # write 1 << b to set pad b, 1 << (b + 16) to clear it
GPIO_BCR = 0x14                        # write 1 << b to clear pad b (the CH32X035: all 24)
GPIO_BSXR = 0x20                       # the CH32X035's pads 16-23: write 1 << (b - 16) to set pad b
GPIO_PUSH_PULL = 0x2                   # a pad's configuration: push-pull output, 2 MHz
GPIO_FLOATING = 0x4
RCC_APB2PCENR = 0x40021018


def gpio_base(port: str) -> int:
    return GPIO_BASE + GPIO_STEP * (ord(port) - ord("A"))


def gpio_drive(bit: int, high: bool) -> tuple[int, int]:
    """The register (offset from the port's base) and value that set (high) or clear pad `bit`: BSHR for pads 0-15;
    pads 16-23 (the CH32X035) are set through BSXR and cleared through BCR, BSHR's halves having no room for them."""
    if bit < 16:
        return GPIO_BSHR, 1 << (bit if high else bit + 16)
    return (GPIO_BSXR, 1 << (bit - 16)) if high else (GPIO_BCR, 1 << bit)


def gpio_clock_bit(port: str) -> int:
    return 1 << (2 + ord(port) - ord("A"))


# The families met on the OEP benches. ids: the top 12 bits of the ESIG ID
# name the series (CH32V003 0x003..., CH32X035 0x035...), so a family is known from them alone, whatever the part
# (ch32-device-data, index/device_ids.csv: no two families share them).
FAMILIES: tuple[Family, ...] = (
    Family("ch32v00x", "swio", ids=((0xFFF00000, 0x00300000),),
           nrst=v00x_nrst, gpio_ports="ACD", gpio_pads=8, debug_pads=("PD1",), nrst_pad="PD7",
           notes="the CH32V003: NRST is PD7 and off as shipped (RST_MODE 11); the DM freezes DMSTATUS halt / running "
                 "until havereset is acknowledged; a power cycle then attach(halt) stops at dpc 0 ~15 ms after power-on"),
    Family("ch32v006", "swio", ids=tuple((0xFFF00000, s << 20) for s in (0x002, 0x004, 0x005, 0x006, 0x007)),
           nrst=v00x_nrst_package, gpio_ports="ABCD", gpio_pads=8, debug_pads=("PD1",),
           notes="the CH32V002 / V004 / V005 / V006 / V007 (one reference manual, CH32V00XRM): ports A-D; the reset pin "
                 "is the package's (CH32V006DS0 note 5: PA7 on the K8U7, PC5 on the E8R and V005E6R6, PD7 on the rest) "
                 "and the ID does not tell the package, so the reset line is found but its pad not named; RST_MODE as "
                 "the V003's (11: off)"),
    Family("ch32x035", "rvswd", ids=((0xFFF00000, 0x03500000),), gpio_ports="ABC", gpio_pads=24,
           debug_pads=("PC18", "PC19"), nrst=x035_nrst, nrst_pad="PA21",
           bonded=(("PC16", "PC11"), ("PC17", "PC10")),   # datasheet note 4: one lead each except on F8U6 / D8U6
           notes="SWCLK resting low does not connect; NRST on PA21 only while the option bytes' RST_MODE turns it on "
                 "(11, no NRST, as shipped)"),
    Family("ch32x315", "swio", ids=((0xFFF00000, 0x31500000),), nrst=x315_nrst, gpio_ports="ABCD", gpio_pads=16,
           debug_pads=("PA13", "PA14"), nrst_pad="PD2",
           notes="the CH32X315 (target_id 0x31500000, CH32X315MCU6): answers on one wire (SWIO on PA13) after a "
                 "power-on; NRST on PD2 only while the option bytes' CFGRSTEN turns it on (USER bit 3 = 0); its "
                 "GPIO+0x1C is a speed register, not CFGXR"),
    Family("ch32l103", "rvswd", ids=((0xFFF00000, 0x10300000),), max_speed=1_000_000,
           gpio_ports="ABCD", gpio_pads=16, debug_pads=("PA13", "PA14"),
           notes="the CH32L103 (target_id 0x10310710): SWCLK resting high resets the debug link; over 1 MHz fails right "
                 "after a reset"),
    Family("ch32v20x", "rvswd", ids=((0xFFF00000, 0x20800000), (0xFFF00000, 0x20300000), (0xFFF00000, 0x20500000)),
           gpio_ports="ABCD", gpio_pads=16, debug_pads=("PA13", "PA14"),
           notes="the CH32V208 (target_id 0x2080051c, CH32V208WBU6), the CH32V203 (0x20310500, CH32V203C8T6) and the CH32V205 "
                 "(0x20510510, CH32V205RCT6; SDI on PA13 as well)"),
    Family("ch32v40x", "swio", ids=((0xFFF00000, 0x46700000),), gpio_ports="ABCDE", gpio_pads=16,
           debug_pads=("PA13", "PA14"),
           notes="the CH32V407 (target_id 0x46710011 at DMI 0x7F, CH32V407WEU6; ch32rv's families.csv): answers on one "
                 "wire (SWIO on PA13) after a power-on; NRST is a pin of its own"),
    Family("ch32h41x", "swio", ids=tuple((0xFFF00000, s << 20) for s in (0x415, 0x416, 0x417)),
           debug_pads=("PB9", "PB8"),
           notes="the CH32H417 (target_id 0x4170053d, CH32H417QEU6): answers on one wire (SWIO on PB9) after a reset",
           no_map="its VIO18 pads rest at 1.2 V after a reset (absolute maximum VIO18 + 0.3 V): a channel driven high "
                  "at 3.3 V would overstress them (6-2, 2026-11-13)"),
)


def identify(target_id: tuple[int, bytes] | None) -> Family | None:
    """The family whose ids match this target_id (scheme, value), or None."""
    return next((f for f in FAMILIES if f.matches(target_id)), None)


def by_name(name: str) -> Family | None:
    return next((f for f in FAMILIES if f.name == name), None)


def describe_id(target_id: tuple[int, bytes] | None) -> str:
    if not target_id:
        return "no target_id"
    scheme, value = target_id
    if scheme == SCHEME_DMI_7F and len(value) == 4:
        return f"{struct.unpack('<I', value)[0]:08x} (WCH DMI 0x7F)"
    return f"scheme {scheme} {value.hex()}"
