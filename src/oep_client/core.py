"""The probe's core (fn 0, which has no name and is never listed) as the other clients need it: finding interfaces by
name, confirm, describe and the ops it declares (core §7.4's form checked), the probe's own labels - the
pin plan (oep.probe.plan), restart_max_ms (oep.probe.restart) and the link test (oep.probe.link), each found by its
name - and `Interface`, the base every interface client shares (its fn, its revision checked against the list entry,
and calls that raise unless they worked)."""

from __future__ import annotations

import contextlib

import struct

from . import catalog, host as h, message as m, names as _names, registry as reg

# oep.probe.plan (oep-if-plan): which channel each role of an interface uses; listed when an interface has plan roles
PLAN_NAME = reg.PROBE_PLAN.name
OP_PLAN_APPLY, OP_PLAN_RELEASE = reg.PROBE_PLAN.op["plan_apply"], reg.PROBE_PLAN.op["plan_release"]
TAG_ROLE_ASSIGNMENT = reg.PROBE_PLAN.tlv["plan_apply"]["role_assignment"]   # 0x10, sent plain (oep-if-plan §2.1)
TAG_PLAN_ROLES = reg.PROBE_PLAN.tlv["describe"]["plan_roles"]
# oep.probe.restart (oep-if-restart): the probe restarts itself, optional
RESTART_NAME = reg.PROBE_RESTART.name
OP_RESTART = reg.PROBE_RESTART.op["restart"]
TAG_RESTART_MAX_MS = reg.PROBE_RESTART.tlv["describe"]["restart_max_ms"]
CORE_TRANSPORT = reg.CORE.tlv["describe"]["transport"]
CORE_MAX_OP_MS = reg.CORE.tlv["describe"]["max_op_ms"]
CORE_UNIT_ID = reg.CORE.tlv["describe"]["unit_id"]
TRANSPORT_KIND = reg.CORE.enum["transport_kind"]
SERIAL_KINDS = {TRANSPORT_KIND["uart_bridge"], TRANSPORT_KIND["usb_cdc"], TRANSPORT_KIND["usb_serial_jtag"]}
FALLBACK_MAX_OP_MS = 10000      # what this client takes for a probe whose describe declares no max_op_ms (not conforming)


class UnsupportedRevision(h.OepError):
    """The probe offers the interface in a revision whose payload shapes this client does not speak (oep-core §2.7:
    a host never uses an interface revision it does not know)."""


class UnusableFunction(h.OepError, LookupError):
    """An fn whose describe breaks a rule that makes it unusable (core §7.4: its ops tag outside the value's form): this
    host does not use it. fn 0's own raise NotUsable instead - the probe is not used."""


def list_entries(hst: h.Host, name: str = "", exact: bool = False) -> list[catalog.ListEntry]:
    """Every list entry under `name` (exact: that name only; "" every one): list pages by first (u16) through all the
    probe's interfaces (core §7.2) and this host keeps those whose name matches on label boundaries (`names.matches`).
    The fn -> revision of each is remembered on the host. The core (fn 0) has no name and is never an entry: an entry
    with fn 0 from a probe that lists one anyway is left out."""
    entries: list[catalog.ListEntry] = []
    while True:
        total, page = catalog.unpack_list_result(
            hst.request(m.CORE_FN, m.OP_LIST, catalog.pack_list_request(len(entries)), locked=False).payload)
        entries += page
        if not page or len(entries) >= total:    # an empty page ends it too: no endless loop on a short answer
            break
    entries = [e for e in entries if e.fn != m.CORE_FN]
    for e in entries:
        hst._revisions[e.fn] = e.revision
    return [e for e in entries if _names.matches(e.name, name, exact)] if name else entries


def find_all(hst: h.Host, name: str) -> list[int]:
    """fns of every interface with exactly this name (instances of the same kind, e.g. two UARTs)."""
    return [e.fn for e in list_entries(hst, name, True)]


def find(hst: h.Host, name: str, revision: int | None = None) -> int:
    """fn of the first interface with exactly this name - with `revision`, the first of that (name, revision) pair:
    a probe that offers several revisions is used through the pair the client speaks (core §7.2: "複数の revision を
    提供するときは各 revision の組を明示的に選び"). Cached on the host until the probe reboots (boot_id), so building a
    client per connection costs no list request."""
    key = name if revision is None else (name, revision)
    fn = hst._fns.get(key)
    if fn is None and revision is not None and name in hst._fns \
            and hst._revisions.get(hst._fns[name], revision) == revision:
        fn = hst._fns[name]                                # the name's fn, of that revision (or not listed yet)
    if fn is None:
        entries = list_entries(hst, name, True)
        fns = [e.fn for e in entries if revision is None or e.revision == revision]
        if not fns:
            if entries:                                    # the name, in no revision this client speaks
                fn = entries[0].fn
                raise UnsupportedRevision(f"{name} (fn {fn}) is revision {entries[0].revision} on this probe; this "
                                          f"client speaks revision {revision} only")
            raise LookupError(f"probe does not offer {name}")
        fn = hst._fns[key] = fns[0]
    return fn


def _find_spoken(hst: h.Host, name: str, rev: int) -> int:
    """`find` of an optional interface in the revision this client speaks: offered in another revision only, it is
    one this host does not use (core §2.8, §7.2) - LookupError like an interface not offered."""
    try:
        return find(hst, name, rev)
    except UnsupportedRevision as e:
        raise LookupError(str(e)) from None


def revision(hst: h.Host, name: str, fn: int) -> int:
    """The list entry's revision of interface `fn` (asked by name when not known yet)."""
    if fn not in hst._revisions:
        list_entries(hst, name, True)
    if fn not in hst._revisions:
        raise LookupError(f"probe lists no {name} at fn {fn}")
    return hst._revisions[fn]


def confirm(hst: h.Host) -> dict:
    """The probe's limits (asked once per host): revision, max_frame, window (u32), max_inflight, boot_id."""
    return hst.confirmed()


def describe(hst: h.Host, fn: int = 0) -> list[tuple[int, bytes]]:
    """Every describe TLV of `fn` (0: the probe itself), paged by first. Declarations only (core §7.3): cached on the
    host while the probe's boot_id stays the same. fn 0's is checked as it comes: a max_op_ms outside 1..600000
    (core §7.5, host guide §5) or an ops tag outside core §7.4's form makes the probe not used (NotUsable)."""
    cached = hst._describes.get(fn)
    if cached is not None:
        return list(cached)
    data, first = b"", 0
    while True:
        p = hst.request(m.CORE_FN, m.OP_DESCRIBE, catalog.pack_describe_request(fn, first), locked=False).payload
        more, chunk = m.Reader(p).u8(), p[1:]
        data += chunk
        first += len(catalog.split_tlv(chunk))
        if not more or not chunk:
            break
    out = catalog.split_tlv(data)
    if fn == m.CORE_FN:
        value = catalog.first_value(out, CORE_MAX_OP_MS)            # the first copy only (core §2.3)
        why = h.check_max_op_ms(struct.unpack_from("<I", value)[0]) if value is not None and len(value) == 4 else ""
        first_ops = catalog.first_value(out, m.TAG_OPS)
        bad_ops = catalog.check_ops(first_ops) if first_ops is not None else ""
        if bad_ops and not why:
            why = f"describe of fn 0: {bad_ops} - outside core §7.4, so the probe is not used"
        if why:
            hst.not_usable(why)                                    # not conforming: not used (host guide §5)
    hst._describes[fn] = out
    return list(out)


def ops(hst: h.Host, fn: int = 0) -> set[int] | None:
    """The ops fn's describe declares in its ops tag (core §1.2, §7.4: the one declaration of every op an fn offers,
    the optional ones included); None when the describe carries no ops tag (a probe that does not conform: the host
    sends and lets the probe answer). An ops tag outside core §7.4's form: the fn is not used -
    UnusableFunction (fn 0: NotUsable from `describe`, the probe is not used)."""
    value = catalog.first_value(describe(hst, fn), m.TAG_OPS)   # bit 7 set: an unknown tag in an answer (core §2.2);
    if value is None:                                              # ops twice: the first is used (core §2.3)
        return None
    why = catalog.check_ops(value)
    if why:
        raise UnusableFunction(f"fn {fn}: {why} - outside core §7.4, so the fn is not used")
    return catalog.unpack_ops(value)


def offers(hst: h.Host, fn: int, op: int) -> bool:
    """Whether fn offers op by its ops tag (True when the describe declares no ops: unknown, the probe decides)."""
    declared = ops(hst, fn)
    return declared is None or op in declared


def not_offered(fn: int, op: int) -> h.Rejected:
    """What a request for an op the fn's ops tag does not set gets from the probe (core §1.2, §4.3: the header): the same
    Rejected with detail unknown_operation as `Host.request` raises for that answer - a host that checks ops before
    sending raises this instead of sending."""
    return h.rejection(m.Result(0, m.REJECTED, m.UNKNOWN_OPERATION))


def require(hst: h.Host, fn: int, op: int) -> None:
    """Raise `not_offered` when fn's ops tag does not set op (nothing is sent then)."""
    if not offers(hst, fn, op):
        raise not_offered(fn, op)


def max_op_ms(hst: h.Host) -> int:
    """The longest one request may take on this probe (fn 0's describe max_op_ms, core §7.5): the ceiling of run's
    timeout_ms, a dmi list's waits, an attach's hold_ms, and the argument time of attach, scan and riscv-dm's reset
    (oep-if-debug §1, §4.3). A probe that declares none (not conforming) is taken as FALLBACK_MAX_OP_MS (10000 ms)."""
    value = catalog.first_value(describe(hst), CORE_MAX_OP_MS)   # the first copy only (core §2.3)
    if value is not None and len(value) == 4:
        return struct.unpack_from("<I", value)[0]
    return FALLBACK_MAX_OP_MS


def restart_fn(hst: h.Host) -> int:
    """The fn of the probe's oep.probe.restart (LookupError: the probe offers none - it is optional, oep-if-restart)."""
    return _find_spoken(hst, RESTART_NAME, reg.PROBE_RESTART.revision)


def restart_max_ms(hst: h.Host) -> int | None:
    """The longest the probe takes from restart's answer until it answers confirm again on the same transport
    (oep.probe.restart's describe restart_max_ms, oep-if-restart §1: required). None: the probe offers no
    oep.probe.restart, or its describe declares none (it does not conform)."""
    try:
        fn = restart_fn(hst)
    except LookupError:
        return None
    value = catalog.first_fixed(describe(hst, fn), TAG_RESTART_MAX_MS, 4)   # the first copy only (core §2.3)
    return struct.unpack("<I", value)[0] if value is not None else None


def unit_id_value(rows) -> bytes | None:
    """fn 0's describe unit_id (core §7.5: text of 1 to 32 bytes) from its TLVs: the first copy only, None when absent
    or that copy is not 1-32 bytes (broken: not used, and no later copy stands in for it, core §2.3)."""
    value = catalog.first_value(rows, CORE_UNIT_ID)
    return value if value is not None and 1 <= len(value) <= reg.LIMITS["unit_id_max_bytes"] else None


def unit_id(hst: h.Host) -> str | None:
    """The probe's unit_id (`unit_id_value` of fn 0's describe) as text, None when there is none usable."""
    value = unit_id_value(describe(hst, m.CORE_FN))
    return value.decode("ascii", "replace") if value is not None else None


def transports(hst: h.Host) -> list[tuple[int, int, int]]:
    """The probe's transports from fn 0's describe (core §7.5): [(index, kind, usb interface or 0xFF)]."""
    return [(v[0], v[1], v[2]) for tag, v in describe(hst) if tag == CORE_TRANSPORT and len(v) == 3]   # core §2.3


def take(hst: h.Host, lease_ms: int = 3000, *, owner: str | None = None, wait_s: float = 5.0,
         force: bool = False, extensions=()) -> h.Opened:
    """Take the lock as host guide §6 says: when the probe's only transport is a serial port and this host opened it
    exclusively, the previous holder cannot be there any more - force at once; otherwise wait out the holder's lease
    (up to wait_s), and name it (InUse) if it keeps it going. force: the user asked for it. extensions: named
    extensions for the open, sent critical (Host.open; a broker's sharing, host guide §7)."""
    link = getattr(hst, "link", None)
    ways = transports(hst)
    only = len(ways) == 1 and ways[0][1] in SERIAL_KINDS and getattr(link, "framing", None) == "cobs" \
        and getattr(link, "transport", None) == "serial"
    return hst.take(lease_ms, owner=owner, only_way_in=only, wait_s=wait_s, force=force, extensions=extensions)


def plan_fn(hst: h.Host) -> int:
    """The fn of the probe's oep.probe.plan (LookupError: the probe offers none - it lists one exactly when an
    interface has plan roles, oep-if-plan)."""
    return _find_spoken(hst, PLAN_NAME, reg.PROBE_PLAN.revision)


def plan_roles(hst: h.Host) -> int | None:
    """The most role assignments the probe's plan holds at once, every fn together (oep.probe.plan's describe
    plan_roles, oep-if-plan §1). None: no oep.probe.plan, or no limit declared."""
    try:
        fn = plan_fn(hst)
    except LookupError:
        return None
    value = catalog.first_fixed(describe(hst, fn), TAG_PLAN_ROLES, 4)   # the first copy only (core §2.3)
    return struct.unpack("<I", value)[0] if value is not None else None


def channels_of(hst: h.Host, lines: list[str]) -> list[int]:
    """The probe's channel numbers (valid for this boot) of lines named as kept in scripts: a channel name (fn 0's
    channel_name, core §7.5; GPIO47) or a port's line label (host guide §5.3: S.N by its role, x035.swdio; S@P by the
    target pin, x035@pb9). ASCII case aside. ValueError names a line the probe does not know."""
    import sys
    from . import acquire
    return acquire._channels(sys.modules[__name__], hst, list(lines))


def plan_apply(hst: h.Host, assignments: list[tuple[int, int, int]]) -> None:
    """assignments: (fn, role, channel), through oep.probe.plan (oep-if-plan §2.1; LookupError when the probe offers
    none). The fns named get these plans, every other fn keeps its own; all interfaces accept their roles or nothing
    changes. The plan is the session's resource: released when the session's lock ends, by end, lease expiry or force
    (core §9)."""
    tlv = b"".join(m.tlv(TAG_ROLE_ASSIGNMENT, struct.pack("<HBH", fn, role, ch))   # every plan probe implements it:
                   for fn, role, ch in assignments)                  # the same with or without bit 7 (core §2.3)
    try:
        hst.call(plan_fn(hst), OP_PLAN_APPLY, tlv)
    except h.Rejected as e:
        if e.result.detail != m.UNAVAILABLE:
            raise
        why = _pin_holders(hst, assignments)
        if why:
            raise PinsTaken(e.result, why) from None
        raise


class PinsTaken(h.Rejected):
    """plan_apply refused (unavailable) and the probe's settings say why: a channel the settings disable
    (channel.{}.disable, core §13.8). `holders`: (channel, what holds it)."""

    def __init__(self, result, holders: list[tuple[int, str]]):
        super().__init__(result)
        self.holders = holders

    def __str__(self) -> str:
        return "pins taken: " + "; ".join(f"channel {ch} by {who}" for ch, who in self.holders) + \
            " (oep settings show)"


def _pin_holders(hst: h.Host, assignments: list[tuple[int, int, int]]) -> list[tuple[int, str]]:
    """What the settings keep on the channels asked for (best effort: an empty list when the probe has no settings or
    they cannot be read)."""
    from . import settings
    try:
        if not offers(hst, 0, settings.OP["get"]):
            return []
        st = settings.Settings(hst)
        cat = st.catalog()
        disabled = {v.key for v in st.get()[1] if v.fn == 0 and v.data == b"\x01"
                    and (cat.item(0, v.number) or settings.Item(0, 0, "", "", "", 0, 0, 0)).name == "channel.{}.disable"}
    except (LookupError, h.OepError):
        return []
    out = []
    for fn, role, ch in assignments:
        if ch in disabled:
            name = cat.channel.get(ch, str(ch))
            out.append((ch, f"the settings (disabled; oep settings unset <probe> core channel.{name}.disable enables it)"))
    return out


def plan_release(hst: h.Host, fns: list[int] | tuple[int, ...] = ()) -> None:
    """Release the plan of these fns (none: every fn), through oep.probe.plan (oep-if-plan §2.2)."""
    hst.call(plan_fn(hst), OP_PLAN_RELEASE, bytes([len(fns)]) + b"".join(struct.pack("<H", f) for f in fns))


class Interface:
    """One interface client: its fn (found by name, cached), and calls that raise Rejected / Failed unless the probe
    says it worked. `prefix` goes in front of every payload (the connection byte of a target interface).
    REVISION: the interface revision whose shapes the class speaks; the list entry must say the same (None: any)."""

    NAME = ""
    REVISION: int | None = None

    def __init__(self, hst: h.Host, name: str | None = None, prefix: bytes = b"", fn: int | None = None):
        self.host = hst
        self.name = name or self.NAME
        self.fn = fn if fn is not None else find(hst, self.name, self.REVISION)   # the pair it speaks (core §7.2)
        self.prefix = prefix
        ops(hst, self.fn)                          # an ops tag outside core §7.4's encoding: not used (UnusableFunction)
        if self.REVISION is not None:
            rev = revision(hst, self.name, self.fn)
            if rev != self.REVISION:
                raise UnsupportedRevision(f"{self.name} (fn {self.fn}) is revision {rev} on this probe; this client "
                                          f"speaks revision {self.REVISION} only")

    def _expecting(self, ms: int):
        """Host.expecting(ms) when the host has it (a stand-in host may not)."""
        expecting = getattr(self.host, "expecting", None) if ms else None
        return expecting(ms) if expecting else contextlib.nullcontext()

    def _call(self, op: int, body: bytes = b"", *, locked: bool = True, expect_ms: int = 0) -> m.Result:
        with self._expecting(expect_ms):
            return self.host.call(self.fn, op, self.prefix + body, locked=locked)

    def _request(self, op: int, body: bytes = b"", *, locked: bool = True, expect_ms: int = 0) -> m.Result:
        """Rejections raise; completed results of any outcome come back for the caller to decode. expect_ms: how
        long it may take on the probe (Host.expecting)."""
        with self._expecting(expect_ms):
            return self.host.request(self.fn, op, self.prefix + body, locked=locked)

    def request(self, op: int, body: bytes = b"") -> tuple[int, int, bytes]:
        """The raw (fn, op, payload) of one operation, for Host.pipeline / pipeline_calls."""
        return self.fn, op, self.prefix + body

    def ops(self) -> set[int] | None:
        """The ops this fn's describe declares (core §1.2, §7.4; None: no ops tag)."""
        return ops(self.host, self.fn)

    def offers(self, op: int) -> bool:
        """Whether this fn offers op by its ops tag (an optional op is offered exactly when set)."""
        return offers(self.host, self.fn, op)


# ---- oep.probe.link (oep-if-link): the link test and port_speed, an optional interface ------------------------------
_LINK = reg.PROBE_LINK
LINK_NAME = _LINK.name
LINK_SOURCE, LINK_SINK, LINK_PORT_SPEED = (_LINK.op[k] for k in ("source", "sink", "port_speed"))
LINK_SOURCE_OVERHEAD = m.RESULT_HEADER + 2          # source's len <= max_frame - 7: the answer's header and len (§2)
LINK_SINK_OVERHEAD = m.REQUEST_HEADER + 2            # a sink request: its header and count


def link_size(max_frame: int) -> int:
    """The most one source answer can carry (oep-if-link §2): max_frame - 7, the answer's header and len. A probe whose
    answers are shorter than its max_frame returns less: count by the answer's len."""
    return max(1, max_frame - LINK_SOURCE_OVERHEAD)


def link_sink_size(max_frame: int) -> int:
    """The most one sink request carries within max_frame: max_frame - 12, the request's header and count."""
    return max(1, max_frame - LINK_SINK_OVERHEAD)


def link_fn(hst: h.Host) -> int:
    """The fn of the probe's oep.probe.link (LookupError: the probe offers none - the link test and port_speed are
    optional, oep-if-link)."""
    return _find_spoken(hst, LINK_NAME, reg.PROBE_LINK.revision)


def link_source_request(size: int) -> bytes:
    """source's request: length(u32) (oep-if-link §2)."""
    return struct.pack("<I", size)


def link_sink_request(data: bytes) -> bytes:
    """sink's request: count(u16) data (oep-if-link §2)."""
    return struct.pack("<H", len(data)) + bytes(data)


def link_source_data(payload: bytes) -> bytes:
    """source's answer: len(u16) data [TLV] -> data (byte k = k & 0xFF; ShortPayload when len passes the end)."""
    rd = m.Reader(payload)
    data = rd.counted("H")
    rd.tail()
    return data


def link_speed(hst: h.Host, *, size: int | None = None, inflight: int | None = None, seconds: float = 1.0) -> dict:
    """The link's request/response throughput both ways through oep.probe.link source / sink (oep-if-link §2), as a repeat
    read or a write sees it: `inflight` requests of `size` bytes kept going in batches for `seconds` (defaults: one
    full frame each way - source what one answer carries, at most max_frame - 7, sink max_frame - 12 - and the probe's
    in-flight limit). -> {"in_mb_s", "out_mb_s", "size", "inflight"} (in = probe to host; size: a source answer's bytes).
    LookupError when the probe offers no oep.probe.link."""
    import time
    fn = link_fn(hst)
    limits = confirm(hst)
    size = size or link_size(limits["max_frame"])
    inflight = min(inflight or limits["max_inflight"], limits["max_inflight"])
    first = link_source_data(hst.call(fn, LINK_SOURCE, link_source_request(size), locked=False).payload)
    if len(first) > size or any(b != (k & 0xFF) for k, b in enumerate(first[:256])):
        raise h.ProtocolError(f"source answered {len(first)} bytes for the {size} asked (or a wrong pattern)")
    sink = min(size, link_sink_size(limits["max_frame"]))
    size = len(first)                                     # what one answer carries (oep-if-link §2)
    out = {"size": size, "inflight": inflight}
    for key, op, body in (("in_mb_s", LINK_SOURCE, link_source_request(size)),
                          ("out_mb_s", LINK_SINK, link_sink_request(bytes(sink)))):
        moved, t0 = 0, time.perf_counter()
        while time.perf_counter() - t0 < seconds:
            for r in hst.pipeline_calls([(fn, op, body)] * inflight, locked=False):
                moved += len(link_source_data(r.payload)) if op == LINK_SOURCE else sink
        out[key] = moved / (time.perf_counter() - t0) / 1e6
    return out
