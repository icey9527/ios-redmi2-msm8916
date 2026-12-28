#!/usr/bin/env python3
"""Redmi 2 (wt88047/wt86047, MSM8916) board parameters for the iOS 6.1.3 port.

Host-side only.  This tool never touches a phone: it parses files the user
already has (a stock DTB, a QCDT/dt.img, the first sectors of an eMMC GPT
dump, an SD-card image header) and checks them against the layout the
surnia iOS 6 shim (icey9527/iOS-Surnia) already proves on hardware.

What it encodes, and why:

* RAM: surnia gives the 32-bit kernel one contiguous window
  [0xA0000000, 0xA0000000+510MiB) with 1 MiB of pram and the 1 MiB
  persistent log above it, ending exactly at 0xC0000000.  510 MiB is not
  arbitrary: the entry code's identity section sits at physBase, and
  xnu_plan_hole() requires it to stay outside the linear window
  [0x80000000, 0x80000000+memSize), i.e. memSize < 0x20000000.
  A 2 GiB Redmi 2 therefore does *not* get a bigger kernel window by
  default; the RAM above 0xC0000000 is reported as unused until a layout
  that survives the identity-section rule is proven.  A 1 GiB wt88047
  gets exactly the surnia window, provided no fixed carve-out intrudes.
* QCDT: LK, not the shim, matches board-id.  The stock QCDT must be
  carried over verbatim (surnia_bootimg.py does this; extract-qcdt.py /
  inject-qcdt.py on the port-workspace branch do it for this phone).
  `qcdt-build` exists only to rebuild a table from loose DTBs the way
  dtbTool does (cross product of qcom,msm-id and qcom,board-id pairs),
  and to make the matching keys inspectable before a boot image is made.
* eMMC: partitions are found by GPT name, never by hardcoded LBA.  This
  phone's table has already been repartitioned once (system shrunk to
  100 MiB, userdata grown to 14,254 MiB, userdata start LBA 1585312;
  stock was start LBA 3670016 / 11,742 MiB), and a 1 GiB/8 GiB wt88047
  will differ again.  Writes, if ever enabled, stay fenced to userdata
  exactly as patch 0142 fences them for iOS 16.

Subcommands: dtb, qcdt-info, qcdt-build, qcdt-select, ram-plan, gpt-info.
See docs/ios6-wt88047-ram-emmc-qcdt.md for the parameter table and the
on-device reconnaissance checklist.
"""
import argparse
import os
import struct
import sys
import zlib

# ---- board profile (sources in docs/ios6-wt88047-ram-emmc-qcdt.md) ----
DRAM_BASE = 0x80000000
KERNEL_ADDR = 0x80008000          # both stock boot images
RAMDISK_ADDR = 0x82000000         # header value; CAF LK also forces this
TAGS_ADDR_HEADER = 0x80000100     # header value on both; LK force unknown here
PAGE_SIZE = 2048
SPLASH_BASE, SPLASH_SIZE = 0x83000000, 0x1400000   # cont_splash_mem, 20 MiB
PAYLOAD_END = SPLASH_BASE         # ramdisk payload must end below splash

# Surnia-proven iOS 6 kernel window (shim/include/xnu.h: XNU_BIG_BASE,
# XNU_PRAM_SIZE; shim/src/main.c: PLOG_BASE/PLOG_SIZE).
XNU_PHYS_BASE = 0xA0000000
XNU_MEM_SIZE = 0x1FE00000         # 510 MiB
XNU_PRAM_SIZE = 0x100000
PLOG_BASE, PLOG_SIZE = 0xBFF00000, 0x100000
# The one reserved hole surnia's kernel steps over (holeskip hook).
SURNIA_HOLE = (0xAEFF1000, 0xAF080000)

# Fixed carve-outs in the wt86047 stock DTB (board/dtb_0_msm8916.dtb on
# port-workspace; /memory children with a non-zero base).  Dynamic
# (base 0) pools -- mba_mem 2 MiB, secure_mem 109 MiB, venus_qseecom_mem
# 18 MiB (limit 0x90000000), audio_mem ~3 MiB -- are placed by Linux at
# boot; nothing owns them before Linux runs, so they are not busy here,
# matching surnia shim/src/fdt.c.
WT88047_CARVEOUTS = (
    (SPLASH_BASE, SPLASH_SIZE, "cont_splash_mem"),
    (0x86000000, 0x800000, "external_image_mem"),
    (0x86800000, 0x5600000, "modem_adsp_mem"),
    (0x8BE00000, 0x600000, "peripheral_mem"),
    (0x8C400000, 0x100000, "pstore_reserve_mem"),
)

# DTB *identities* in the wt86047 stock boot.img (3 DTBs, dt_size
# 0xC6000) -- NOT QCDT table entries.  Each identity is the pair-cell
# properties of one DTB: qcom,msm-id pairs (id, soc_rev) and
# qcom,board-id pairs (variant, subtype); soc_rev (second cell of each
# msm-id pair) is not recorded here.  A QCDT v2 table expands each
# identity into single-key entries (platform_id, variant_id, subtype,
# soc_rev, offset, size) by cross product, so 3 DTBs correspond to far
# more than 3 entries (12 + 12 + 2 = 26 keys at one soc_rev per id).
# Carry the stock QCDT verbatim; never rebuild it from this list.
KNOWN_DTB_IDENTITIES = (
    {"msm_id": (206, 248, 249, 250), "board_id": (0x1000B, 0x1010B, 0x3010B),
     "subtype": 12, "model": "MSM 8916 QRD SKUI"},
    {"msm_id": (206, 248, 249, 250), "board_id": (0x1000B, 0x1010B, 0x3010B),
     "subtype": 13, "model": "MSM 8916 QRD SKUI"},
    {"msm_id": (239,), "board_id": (0x1000B, 0x2000B),
     "subtype": 11, "model": "MSM8939v3.0 QRD SKUK"},
)
# Back-compat alias; the old name invited reading these as QCDT entries.
KNOWN_DTBS = KNOWN_DTB_IDENTITIES


def _align(n, a):
    return (n + a - 1) // a * a


# ---------------------------------------------------------------- FDT ----
FDT_MAGIC = 0xD00DFEED


class FdtError(ValueError):
    pass


def parse_fdt(blob):
    """Root identity, /memory banks + carve-outs, /chosen initrd/bootargs.

    qcom,msm-id and qcom,board-id are *pairs* of cells -- (id, soc_rev)
    and (variant, subtype).  surnia's dt_parse() flattens the first four
    cells, which truncates this phone's three board-id pairs; this
    parser keeps the pairs whole.
    """
    if len(blob) < 40 or struct.unpack_from(">I", blob, 0)[0] != FDT_MAGIC:
        raise FdtError("not an FDT blob")
    (magic, total, off_struct, off_strings, off_rsv, _ver, _compat,
     _bootcpu, size_strings, size_struct) = struct.unpack_from(">10I", blob, 0)
    if total > len(blob) or total < 40:
        raise FdtError("FDT totalsize out of bounds")
    if _compat > 17:
        raise FdtError(f"FDT last_comp_version {_compat} newer than supported 17")
    for what, off, size in (("struct", off_struct, size_struct),
                            ("strings", off_strings, size_strings)):
        if off < 40 or off > total or size > total - off:
            raise FdtError(f"FDT {what} block out of bounds")
    if off_struct % 4:
        raise FdtError("FDT struct block not 4-byte aligned")
    if _overlaps(off_struct, size_struct, off_strings, size_strings):
        raise FdtError("FDT struct and strings blocks overlap")
    if off_rsv < 40 or off_rsv > total or off_rsv % 8:
        raise FdtError("FDT memreserve offset out of bounds")
    strings = blob[off_strings:off_strings + size_strings]

    def string(off):
        if off >= len(strings):
            raise FdtError("string offset outside strings block")
        end = strings.find(b"\0", off)
        if end < 0:
            raise FdtError("unterminated string in strings block")
        return strings[off:end].decode("utf-8", "replace")

    info = {"model": "", "compatible": [], "msm_id": [], "board_id": [],
            "ram": [], "carveouts": [], "dynamic": [], "initrd": None,
            "bootargs": "", "totalsize": total}
    path, props, children = [], [], []
    roots = 0
    struct_end = off_struct + size_struct
    pos = off_struct
    ended = False
    while pos < struct_end:
        if pos + 4 > struct_end:
            raise FdtError("truncated FDT token")
        tok, = struct.unpack_from(">I", blob, pos)
        pos += 4
        if tok == 1:  # BEGIN_NODE
            end = blob.find(b"\0", pos, struct_end)
            if end < 0:
                raise FdtError("BEGIN_NODE name not NUL-terminated in struct block")
            try:
                name = blob[pos:end].decode("utf-8")
            except UnicodeDecodeError:
                raise FdtError("BEGIN_NODE name is not valid UTF-8")
            if not path:
                roots += 1
                if roots > 1 or name != "":
                    raise FdtError("FDT must have exactly one root node, named ''")
            else:
                if name in children[-1]:
                    raise FdtError(f"duplicate sibling node {name!r}")
                children[-1].add(name)
            path.append(name)
            props.append({})
            children.append(set())
            pos = (end + 4) & ~3
            if pos > struct_end:
                raise FdtError("BEGIN_NODE overruns struct block")
        elif tok == 2:  # END_NODE
            if not props:
                raise FdtError("END_NODE without BEGIN_NODE")
            node_props = props.pop()
            children.pop()
            name = path.pop()
            parent = "/" + "/".join(p for p in path if p)
            _fdt_node(info, parent, name, node_props,
                      props[-1] if props else {})
        elif tok == 3:  # PROP
            if not props:
                raise FdtError("PROP outside any node")
            if pos + 8 > struct_end:
                raise FdtError("truncated PROP header")
            ln, name_off = struct.unpack_from(">II", blob, pos)
            pos += 8
            if ln > struct_end - pos:
                raise FdtError("PROP value overruns struct block")
            prop_name = string(name_off)
            if prop_name in props[-1]:
                raise FdtError(f"duplicate property {prop_name!r} in one node")
            props[-1][prop_name] = blob[pos:pos + ln]
            pos = (pos + ln + 3) & ~3
            if pos > struct_end:
                raise FdtError("PROP padding overruns struct block")
        elif tok == 4:  # NOP
            pass
        elif tok == 9:  # END
            ended = True
            break
        else:
            raise FdtError(f"bad FDT token {tok} at {pos - 4:#x}")
    if not ended:
        raise FdtError("struct block ends without FDT_END")
    if props or roots != 1:
        raise FdtError("unclosed FDT node at FDT_END")
    while pos < struct_end:  # only NOPs may follow FDT_END
        if pos + 4 > struct_end or struct.unpack_from(">I", blob, pos)[0] != 4:
            raise FdtError("tokens after FDT_END")
        pos += 4
    # memreserve map: must end with a complete (0, 0) pair inside the
    # blob and before the struct/strings blocks it precedes.
    pos = off_rsv
    while True:
        if pos + 16 > total:
            raise FdtError("memreserve map has no terminator inside the blob")
        addr, size = struct.unpack_from(">QQ", blob, pos)
        pos += 16
        if addr == 0 and size == 0:
            break
        if size == 0 or addr + size > (1 << 64):
            raise FdtError("memreserve entry has an invalid extent")
        info["carveouts"].append((addr, size, "memreserve"))
    if _overlaps(off_rsv, pos - off_rsv, off_struct, size_struct) or \
            _overlaps(off_rsv, pos - off_rsv, off_strings, size_strings):
        raise FdtError("memreserve map overlaps struct/strings block")
    return info


def _cells(raw):
    if len(raw) % 4:
        raise FdtError(f"cell property length {len(raw)} is not a multiple of 4")
    return list(struct.unpack(">%dI" % (len(raw) // 4), raw))


def _pairs(raw):
    c = _cells(raw)
    if len(c) % 2:
        raise FdtError(f"pair-cell property has odd cell count {len(c)}; "
                       "refusing to silently drop the trailing cell")
    return [(c[i], c[i + 1]) for i in range(0, len(c), 2)]


def _regs(raw, ac=2, sc=2):
    c = _cells(raw)
    out = []
    step = ac + sc
    if len(c) % step:
        raise FdtError(f"reg property has {len(c)} cells, not a multiple "
                       f"of address+size cells ({step})")
    for i in range(0, len(c) - step + 1, step):
        base = 0
        for v in c[i:i + ac]:
            base = (base << 32) | v
        size = 0
        for v in c[i + ac:i + step]:
            size = (size << 32) | v
        if size:
            out.append((base, size))
    return out


def _text(raw):
    try:
        return raw.rstrip(b"\0").decode("utf-8")
    except UnicodeDecodeError:
        raise FdtError("string property is not valid UTF-8")


def _cell_widths(parent_props):
    """#address-cells/#size-cells of the parent, spec defaults 2/1."""
    def one(name, default):
        raw = parent_props.get(name)
        if raw is None:
            return default
        vals = _cells(raw)
        if len(vals) != 1 or vals[0] > 2:
            raise FdtError(f"{name} must be one cell in 0..2")
        return vals[0]
    ac, sc = one("#address-cells", 2), one("#size-cells", 1)
    if ac == 0:
        raise FdtError("#address-cells must not be 0 here")
    return ac, sc


def _unavailable(props):
    status = _text(props.get("status", b""))
    return status == "disabled" or status == "fail" or status.startswith("fail-")


def _stem(name):
    return name.split("@", 1)[0]


def _fdt_node(info, parent, name, props, parent_props):
    if parent == "/" and name == "":
        info["model"] = _text(props.get("model", b""))
        info["compatible"] = [s for s in _text(props.get("compatible", b""))
                              .split("\0") if s]
        info["msm_id"] = _pairs(props.get("qcom,msm-id", b""))
        info["board_id"] = _pairs(props.get("qcom,board-id", b""))
    elif parent == "/" and _stem(name) == "memory":
        if _unavailable(props):
            return
        # LK rewrites this from the SMEM RAM partition table; the stock
        # DTB carries <0 0 0 0>, so no banks means "ask the phone".
        # Accumulate: several memory nodes are several banks, and a
        # nonempty bank at base 0 is reported, not discarded.
        ac, sc = _cell_widths(parent_props)
        info["ram"].extend(_regs(props.get("reg", b""), ac, sc))
    elif _stem(parent.rsplit("/", 1)[-1]) in ("memory", "reserved-memory") \
            and parent.count("/") == 1:
        if _unavailable(props) or _unavailable(parent_props):
            return
        label = _text(props.get("label", b"")) or name
        ac, sc = _cell_widths(parent_props)
        regs = _regs(props.get("reg", b""), ac, sc)
        if not regs and "size" in props:
            # size-only dynamic reservation: report it, never drop it.
            vals = _cells(props["size"])
            size = 0
            for v in vals:
                size = (size << 32) | v
            if size:
                info["dynamic"].append((size, label))
            return
        for base, size in regs:
            if base == 0:
                info["dynamic"].append((size, label))
            else:
                info["carveouts"].append((base, size, label))
    elif parent == "/" and name == "chosen":
        info["bootargs"] = _text(props.get("bootargs", b""))
        start = _cells(props.get("linux,initrd-start", b""))
        end = _cells(props.get("linux,initrd-end", b""))
        if bool(start) != bool(end):
            raise FdtError("chosen has only one of initrd-start/initrd-end")
        if start:
            if len(start) != len(end) or len(start) not in (1, 2):
                raise FdtError("initrd start/end must both be 1 or 2 cells")
            s = e = 0
            for v in start:
                s = (s << 32) | v
            for v in end:
                e = (e << 32) | v
            if e <= s:
                raise FdtError("initrd end is not above initrd start")
            info["initrd"] = (s, e)


# --------------------------------------------------------------- QCDT ----
QCDT_WORDS = {1: 5, 2: 6, 3: 10}


def parse_qcdt(blob):
    """Entries of a Qualcomm dt.img (QCDT v1-v3), surnia_bootimg.py layout.

    Every entry must point at a complete FDT inside the blob, beyond the
    index, with no partial overlaps and no duplicate full key: a match
    that contains no DTB, or two DTBs for one key, is an error here, not
    a coin flip for LK.
    """
    if len(blob) < 12 or blob[:4] != b"QCDT":
        raise ValueError("not a QCDT table")
    version, count = struct.unpack_from("<II", blob, 4)
    words = QCDT_WORDS.get(version)
    if words is None:
        raise ValueError(f"unknown QCDT version {version}")
    if count == 0:
        raise ValueError("QCDT table has no entries")
    index_end = 12 + 4 * words * count
    if index_end > len(blob):
        raise ValueError("QCDT entry table out of bounds")
    out, keys, spans = [], {}, []
    for i in range(count):
        w = struct.unpack_from("<%dI" % words, blob, 12 + 4 * words * i)
        ent = {"platform_id": w[0], "variant_id": w[1],
               "offset": w[-2], "size": w[-1]}
        if version >= 2:
            ent["subtype"], ent["soc_rev"] = w[2], w[3]
        else:
            ent["subtype"], ent["soc_rev"] = 0, w[2]
        ent["pmic"] = tuple(w[4:8]) if version == 3 else ()
        if ent["size"] == 0 or ent["offset"] < index_end or \
                ent["offset"] + ent["size"] > len(blob):
            raise ValueError(f"QCDT entry {i} DTB out of bounds")
        dtb = blob[ent["offset"]:ent["offset"] + ent["size"]]
        if len(dtb) < 8 or struct.unpack_from(">I", dtb, 0)[0] != FDT_MAGIC:
            raise ValueError(f"QCDT entry {i} does not point at an FDT blob")
        totalsize, = struct.unpack_from(">I", dtb, 4)
        if totalsize < 40 or totalsize > ent["size"]:
            raise ValueError(f"QCDT entry {i} FDT totalsize {totalsize} "
                             f"outside its {ent['size']}-byte span")
        key = (ent["platform_id"], ent["variant_id"], ent["subtype"],
               ent["soc_rev"], ent["pmic"])
        if key in keys:
            raise ValueError(f"duplicate QCDT key {key} for entries "
                             f"{keys[key]} and {i}")
        keys[key] = i
        for off, size in spans:
            if (off, size) != (ent["offset"], ent["size"]) and \
                    _overlaps(off, size, ent["offset"], ent["size"]):
                raise ValueError(f"QCDT entry {i} partially overlaps another DTB")
        spans.append((ent["offset"], ent["size"]))
        out.append(ent)
    return version, out


def qcdt_dtb(blob, ent):
    dtb = blob[ent["offset"]:ent["offset"] + ent["size"]]
    if len(dtb) < 8 or struct.unpack_from(">I", dtb, 0)[0] != FDT_MAGIC:
        raise ValueError("QCDT entry does not point at an FDT blob")
    totalsize, = struct.unpack_from(">I", dtb, 4)
    if totalsize < 40 or totalsize > len(dtb):
        raise ValueError("QCDT entry FDT totalsize outside its span")
    return dtb[:totalsize]


def _dtb_logical(dtb, idx):
    """DTB trimmed to totalsize; only zero padding may follow it."""
    if len(dtb) < 8 or struct.unpack_from(">I", dtb, 0)[0] != FDT_MAGIC:
        raise ValueError(f"DTB {idx} is not an FDT blob")
    totalsize, = struct.unpack_from(">I", dtb, 4)
    if totalsize < 40 or totalsize > len(dtb):
        raise ValueError(f"DTB {idx} totalsize {totalsize} outside "
                         f"its {len(dtb)} bytes")
    if any(dtb[totalsize:]):
        raise ValueError(f"DTB {idx} has nonzero trailer past totalsize")
    return dtb[:totalsize]


def build_qcdt(dtbs, page=PAGE_SIZE):
    """QCDT v2 from loose DTBs, dtbTool-style cross product of the pairs.

    Prefer carrying the stock QCDT over verbatim; this is for rebuilding
    after a DTB edit (e.g. the lk2nd spin-table node) when the original
    table is unavailable.  Duplicate keys pointing at different DTBs are
    an error, not a coin flip for LK.  Entry size is the DTB totalsize,
    not whatever padding the input file happened to carry.
    """
    dtbs = [_dtb_logical(d, i) for i, d in enumerate(dtbs)]
    if not dtbs:
        raise ValueError("no DTBs to build a QCDT from")
    if page not in (512, 1024, 2048, 4096):
        raise ValueError(f"unsupported QCDT page size {page}")
    entries, seen = [], {}
    for idx, dtb in enumerate(dtbs):
        info = parse_fdt(dtb)
        if not info["msm_id"] or not info["board_id"]:
            raise ValueError(f"DTB {idx} lacks qcom,msm-id/qcom,board-id")
        for platform_id, soc_rev in info["msm_id"]:
            for variant_id, subtype in info["board_id"]:
                key = (platform_id, variant_id, subtype, soc_rev)
                if key in seen and seen[key] != idx:
                    raise ValueError(f"duplicate QCDT key {key} for DTBs "
                                     f"{seen[key]} and {idx}")
                if key not in seen:
                    seen[key] = idx
                    entries.append((key, idx))
    entries.sort()
    header = 12 + 24 * len(entries)
    offsets, pos = [], _align(header, page)
    for dtb in dtbs:
        offsets.append(pos)
        pos += _align(len(dtb), page)
    out = bytearray(struct.pack("<4sII", b"QCDT", 2, len(entries)))
    for (platform_id, variant_id, subtype, soc_rev), idx in entries:
        out += struct.pack("<6I", platform_id, variant_id, subtype,
                           soc_rev, offsets[idx], len(dtbs[idx]))
    for idx, dtb in enumerate(dtbs):
        out += b"\0" * (offsets[idx] - len(out)) + dtb
    out += b"\0" * (_align(len(out), page) - len(out))
    return bytes(out)


def select_qcdt(blob, platform_id, variant_id, subtype=None, soc_rev=None):
    """Exact-key candidates LK would have to choose from.

    LK reads platform/variant/subtype from SMEM board info; until those
    are read on the actual phone this only narrows the table, it does
    not guess.  Returns entries matching every key given, after checking
    each candidate's DTB really carries the IDs its row claims.
    """
    version, entries = parse_qcdt(blob)
    hits = [e for e in entries
            if e["platform_id"] == platform_id
            and e["variant_id"] == variant_id
            and (subtype is None or e["subtype"] == subtype)
            and (soc_rev is None or e["soc_rev"] == soc_rev)]
    for e in hits:
        info = parse_fdt(qcdt_dtb(blob, e))
        if (e["platform_id"], e["soc_rev"]) not in info["msm_id"]:
            raise ValueError("QCDT row platform/soc_rev not in its DTB msm-id")
        if version >= 2 and (e["variant_id"], e["subtype"]) not in info["board_id"]:
            raise ValueError("QCDT row variant/subtype not in its DTB board-id")
        if version == 1 and e["variant_id"] not in [v for v, _ in info["board_id"]]:
            raise ValueError("QCDT row variant not in its DTB board-id")
    return hits


# ------------------------------------------------------------ RAM plan ----
def _overlaps(a, a_size, b, b_size):
    return a < b + b_size and b < a + a_size


def ram_plan(ram_mib, carveouts=WT88047_CARVEOUTS, extra_busy=(),
             hole_hook=False):
    """The surnia kernel window checked against this phone's RAM size.

    ram_mib is the *installed* RAM (1024 or 2048), as LK reports it in
    /memory -- not a marketing number.  Returns a dict; "ok" is False
    with reasons rather than a silently shrunk window.  This checks the
    arithmetic of a profile: with the default carveouts it is NOT a
    measurement of the phone in hand (banks, memreserve and live ranges
    must be passed in via carveouts/extra_busy for a board verdict).
    hole_hook asserts the holeskip hook is actually active; without it
    the surnia hole is an unresolved intruder, not a permission.
    """
    if ram_mib not in (1024, 2048):
        raise ValueError(f"unsupported RAM size {ram_mib} MiB (1024 or 2048)")
    ram_end = DRAM_BASE + ram_mib * 0x100000
    win_end = XNU_PHYS_BASE + XNU_MEM_SIZE
    busy = []
    for b, sz, what in list(carveouts) + list(extra_busy):
        if sz < 0:
            raise ValueError(f"{what} has negative size {sz:#x}")
        if sz:
            busy.append((b, sz, what))
    problems, notes = [], []
    if ram_end < PLOG_BASE + PLOG_SIZE:
        problems.append(
            f"RAM ends {ram_end:#x}, below plog top {PLOG_BASE + PLOG_SIZE:#x}: "
            "the surnia window does not fit this RAM size")
    intruders = [(b, s, what) for b, s, what in busy
                 if _overlaps(b, s, XNU_PHYS_BASE, XNU_MEM_SIZE + XNU_PRAM_SIZE)]
    hole = None
    for b, s, what in intruders:
        if (b, b + s) == SURNIA_HOLE and \
                any(t in what for t in ("tzlog", "wdog", "memreserve")):
            hole = (b, b + s)
            if hole_hook:
                notes.append("surnia tzlog/wdog hole present, holeskip hook "
                             "asserted active")
            else:
                problems.append(
                    "surnia tzlog/wdog hole present but holeskip hook not "
                    "verified active: unresolved intruder")
        else:
            problems.append(
                f"{what} {b:#x}+{s:#x} intrudes into the kernel window "
                f"{XNU_PHYS_BASE:#x}-{win_end + XNU_PRAM_SIZE:#x}")
    for b, s, what in busy:
        if _overlaps(b, s, PLOG_BASE, PLOG_SIZE):
            problems.append(f"{what} {b:#x}+{s:#x} overlaps plog")
    if ram_end > 0xC0000000:
        notes.append(
            f"{(ram_end - 0xC0000000) >> 20} MiB above 0xC0000000 unused by the "
            "32-bit kernel window (identity-section rule caps memSize < "
            "0x20000000); not a confirmed GPU/RAM-disk pool: LK fastboot "
            "scratch, dynamic CMA placement and shim payload are unmeasured")
    low_top = min(XNU_PHYS_BASE, ram_end)
    low_free = []
    cur = DRAM_BASE
    for b, s, _what in sorted(busy):
        if b > cur and cur < low_top:
            low_free.append((cur, min(b, low_top) - cur))
        cur = max(cur, b + s)
    if cur < low_top:
        low_free.append((cur, low_top - cur))
    return {"ok": not problems, "problems": problems, "notes": notes,
            "ram": (DRAM_BASE, ram_mib * 0x100000), "phys_base": XNU_PHYS_BASE,
            "mem_size": XNU_MEM_SIZE, "pram": (win_end, XNU_PRAM_SIZE),
            "plog": (PLOG_BASE, PLOG_SIZE), "hole": hole,
            "low_free": [(b, s) for b, s in low_free if s > 0]}


# ---------------------------------------------------------------- GPT ----
GPT_SECTOR = 512


def parse_gpt(blob):
    """Partitions from the first sectors of an eMMC dump (read-only).

    Validates both CRCs, like the fence in patch 0142 / test_gpt_parser.c,
    plus the geometry those CRCs cover: header size before the CRC is
    computed, 128-byte entries (the only stride that driver accepts),
    the array clear of the usable area, and every live partition wholly
    inside [first_usable, last_usable] -- a CRC-correct table whose
    userdata covers the GPT itself, or runs past the disk, is rejected.
    A prefix dump cannot verify the backup GPT or the physical sector
    count; alternate_lba is checked for room, not against the device.
    """
    if len(blob) < 2 * GPT_SECTOR or blob[GPT_SECTOR:GPT_SECTOR + 8] != b"EFI PART":
        raise ValueError("no GPT header at LBA 1")
    hdr = blob[GPT_SECTOR:2 * GPT_SECTOR]
    revision, header_size, stored_crc = struct.unpack_from("<III", hdr, 8)
    if revision >> 16 != 1:
        raise ValueError(f"unsupported GPT revision {revision:#x}")
    if not 92 <= header_size <= GPT_SECTOR:
        raise ValueError(f"GPT header size {header_size} outside 92..512")
    zeroed = hdr[:16] + b"\0\0\0\0" + hdr[20:header_size]
    if zlib.crc32(zeroed) & 0xFFFFFFFF != stored_crc:
        raise ValueError("GPT header CRC mismatch")
    current_lba, alternate_lba, first_usable, last_usable = \
        struct.unpack_from("<QQQQ", hdr, 24)
    entry_lba, = struct.unpack_from("<Q", hdr, 72)
    n_entries, entry_size, array_crc = struct.unpack_from("<III", hdr, 80)
    if current_lba != 1:
        raise ValueError(f"primary GPT header claims LBA {current_lba}, not 1")
    if entry_size != 128:
        raise ValueError(f"GPT entry size {entry_size} != 128 "
                         "(the wt86047 driver accepts only 128)")
    if n_entries == 0 or n_entries > 1024:
        raise ValueError("implausible GPT entry count")
    array_sectors = (n_entries * entry_size + GPT_SECTOR - 1) // GPT_SECTOR
    if entry_lba < 2 or entry_lba + array_sectors > first_usable:
        raise ValueError("GPT entry array overlaps header or usable area")
    if last_usable < first_usable:
        raise ValueError("GPT usable bounds inverted")
    if alternate_lba < last_usable + 1 + array_sectors:
        raise ValueError("no room for backup GPT array/header after "
                         "last usable LBA")
    start = entry_lba * GPT_SECTOR
    array = blob[start:start + n_entries * entry_size]
    if len(array) < n_entries * entry_size:
        raise ValueError("GPT entry array truncated: dump more sectors")
    if zlib.crc32(array) & 0xFFFFFFFF != array_crc:
        raise ValueError("GPT entry array CRC mismatch")
    parts = []
    for i in range(n_entries):
        e = array[i * entry_size:(i + 1) * entry_size]
        units = struct.unpack_from("<36H", e, 56)
        # Name as the wt86047 driver sees it: ASCII up to the first zero
        # or non-ASCII unit.  Anything past a terminator, or a non-ASCII
        # tail on a target name, makes host and driver disagree.
        name_chars = []
        for u in units:
            if u == 0 or u > 0x7F:
                break
            name_chars.append(chr(u))
        name = "".join(name_chars)
        tail = units[len(name_chars):]
        if e[:16] == b"\0" * 16:
            if any(units):
                parts.append({"name": name, "unused": True,
                              "first_lba": 0, "last_lba": 0,
                              "sectors": 0, "bytes": 0,
                              "type_guid": _guid(e[:16])})
            continue
        if tail and tail[0] == 0 and any(tail[1:]):
            raise ValueError(f"GPT entry {i} name has data past its terminator")
        if tail and tail[0] > 0x7F and name in ("userdata", "system"):
            raise ValueError(f"GPT entry {i} name {name!r} has a non-ASCII "
                             "tail the driver would truncate into an alias")
        first, last = struct.unpack_from("<QQ", e, 32)
        if last < first:
            raise ValueError(f"GPT partition entry {i} has last_lba < first_lba")
        if first < first_usable or last > last_usable:
            raise ValueError(
                f"GPT partition {name!r} LBA {first}..{last} outside usable "
                f"{first_usable}..{last_usable}")
        parts.append({"name": name, "first_lba": first, "last_lba": last,
                      "sectors": last - first + 1,
                      "bytes": (last - first + 1) * GPT_SECTOR,
                      "type_guid": _guid(e[:16])})
    return parts


def _guid(raw):
    a, b, c = struct.unpack_from("<IHH", raw, 0)
    return "%08x-%04x-%04x-%02x%02x-%s" % (a, b, c, raw[8], raw[9], raw[10:16].hex())


APPLE_HFS_GUID = "48465300-0000-11aa-aa11-00306543ecac"


def root_partition_report(parts, root_bytes=None):
    """userdata/system facts + whether an iOS 6 root image fits userdata.

    An Android-type-GUID userdata will not be found by IOFindBSDRoot
    (which waits for Content "Apple_HFS", as the surnia SD card's MBR
    type 0xAF provides); that is reported, not papered over.
    """
    if root_bytes is not None and (not isinstance(root_bytes, int)
                                   or root_bytes <= 0):
        raise ValueError("root image size must be a positive byte count")
    out = {"partitions": parts, "problems": [], "notes": []}
    by_name = {}
    for part in parts:
        if part.get("unused"):
            if part["name"] in ("userdata", "system"):
                out["problems"].append(
                    f"stale {part['name']!r} name in an unused GPT slot: "
                    "the driver does not skip zero-type slots")
            continue
        if part["name"] in by_name:
            out["problems"].append(
                f"duplicate GPT partition name {part['name']!r}: refusing "
                "to guess which entry is meant")
        else:
            by_name[part["name"]] = part
    ordered = sorted((p for p in parts if not p.get("unused")),
                     key=lambda p: p["first_lba"])
    for prev, cur in zip(ordered, ordered[1:]):
        if cur["first_lba"] <= prev["last_lba"]:
            out["problems"].append(
                f"GPT partitions {prev['name']!r} and {cur['name']!r} "
                f"overlap (LBA {prev['first_lba']}..{prev['last_lba']} vs "
                f"{cur['first_lba']}..{cur['last_lba']})")
    if out["problems"]:
        return out
    ud = by_name.get("userdata")
    if ud is None:
        out["problems"].append("no GPT partition named userdata")
    else:
        out["userdata"] = ud
        if root_bytes is not None and root_bytes > ud["bytes"]:
            out["problems"].append(
                f"root image {root_bytes} B exceeds userdata {ud['bytes']} B")
        if ud["type_guid"] != APPLE_HFS_GUID:
            out["notes"].append(
                "userdata type GUID is not Apple_HFS: IOFindBSDRoot will not "
                "auto-root from it; phase 1 roots from microSD (msmsd=2, MBR "
                "type 0xAF) exactly as surnia does, userdata root needs an "
                "explicit rd=/kernel change first")
    sys_part = by_name.get("system")
    if sys_part is not None:
        out["system"] = sys_part
        out["notes"].append(
            "system reportedly holds the iOS 16 console-log ring at its "
            "start; patch 0253 defines it as 32769 sectors (1 header + "
            "32768 ring = 16MiB+512B) for that source revision, but which "
            "version is installed on the phone is UNVERIFIED -- confirm "
            "from a device dump before erasing or reusing any of system")
    return out


def check_mbr_sd_root(blob):
    """Surnia SD-root shape: one MBR partition, type 0xAF, at LBA 2048.

    All four slots are validated: an unused slot must be empty, boot
    indicators must be legal, and the root extent must fit the 32-bit
    LBA space.  A 512-byte header alone proves neither card capacity
    nor filesystem content; compare those separately.
    """
    if len(blob) < GPT_SECTOR or blob[510:512] != b"\x55\xaa":
        raise ValueError("no MBR signature")
    entries = []
    for i in range(4):
        e = blob[446 + 16 * i:446 + 16 * (i + 1)]
        boot, ptype = e[0], e[4]
        start, sectors = struct.unpack_from("<II", e, 8)
        if boot not in (0, 0x80):
            raise ValueError(f"MBR slot {i} boot indicator {boot:#x} illegal")
        if not ptype and not sectors and not start:
            continue
        if not ptype or not sectors or not start:
            raise ValueError(f"MBR slot {i} half-populated "
                             f"(type {ptype:#x} start {start} sectors {sectors})")
        if start + sectors - 1 > 0xFFFFFFFF:
            raise ValueError(f"MBR slot {i} extends past the 32-bit LBA space")
        entries.append({"type": ptype, "start_lba": start, "sectors": sectors})
    ok = (len(entries) == 1 and entries[0]["type"] == 0xAF
          and entries[0]["start_lba"] == 2048)
    return {"ok": ok, "entries": entries}


# ---------------------------------------------------------------- CLI ----
def _fmt_range(base, size):
    return f"{base:#010x}+{size:#x} ({size >> 20} MiB)"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("dtb"); p.add_argument("file")
    p = sub.add_parser("qcdt-info"); p.add_argument("file")
    p = sub.add_parser("qcdt-build"); p.add_argument("dtbs", nargs="+")
    p.add_argument("-o", "--out", required=True)
    p = sub.add_parser("qcdt-select"); p.add_argument("file")
    p.add_argument("--platform", type=lambda v: int(v, 0), required=True)
    p.add_argument("--variant", type=lambda v: int(v, 0), required=True)
    p.add_argument("--subtype", type=lambda v: int(v, 0))
    p.add_argument("--soc-rev", type=lambda v: int(v, 0))
    p = sub.add_parser("ram-plan")
    p.add_argument("--ram-mib", type=int, required=True, choices=(1024, 2048))
    p = sub.add_parser("gpt-info"); p.add_argument("file")
    p.add_argument("--root-size", type=int)
    args = ap.parse_args(argv)

    try:
        if args.cmd == "dtb":
            info = parse_fdt(open(args.file, "rb").read())
            print(f"model      {info['model']}")
            print(f"compatible {' | '.join(info['compatible'])}")
            print(f"msm-id     {info['msm_id']}")
            print(f"board-id   {[(hex(v), s) for v, s in info['board_id']]}")
            print(f"ram        {info['ram'] or 'no RAM banks in this DTB (unmeasured)'}")
            print(f"bootargs   {info['bootargs']}")
            print(f"initrd     {info['initrd']}")
            for b, s, what in sorted(info["carveouts"]):
                print(f"carveout   {_fmt_range(b, s)} {what}")
            for s, what in info["dynamic"]:
                print(f"dynamic    {s:#x} ({s >> 20} MiB) {what} (Linux-placed, not busy)")
        elif args.cmd == "qcdt-info":
            blob = open(args.file, "rb").read()
            version, entries = parse_qcdt(blob)
            lines = []
            for e in entries:  # validate every tree before printing any
                info = parse_fdt(qcdt_dtb(blob, e))
                pmic = f" pmic {e['pmic']}" if e["pmic"] else ""
                lines.append(
                    f"  platform {e['platform_id']} variant {e['variant_id']:#x} "
                    f"subtype {e['subtype']} soc_rev {e['soc_rev']}{pmic} "
                    f"@{e['offset']:#x}+{e['size']:#x} {info['model']}")
            print(f"QCDT v{version}: {len(entries)} entries, {len(blob)} bytes")
            print("\n".join(lines))
        elif args.cmd == "qcdt-build":
            if os.path.realpath(args.out) in \
                    [os.path.realpath(f) for f in args.dtbs]:
                print("error: output would overwrite an input DTB",
                      file=sys.stderr)
                return 2
            dtbs = []
            for f in args.dtbs:
                with open(f, "rb") as fh:
                    dtbs.append(fh.read())
            out = build_qcdt(dtbs)
            parse_qcdt(out)  # re-validate before touching the destination
            tmp = args.out + ".tmp"
            with open(tmp, "wb") as fh:
                fh.write(out)
            os.replace(tmp, args.out)
            print(f"wrote {args.out}: {len(out)} bytes, "
                  f"{len(parse_qcdt(out)[1])} entries from {len(dtbs)} DTB(s)")
        elif args.cmd == "qcdt-select":
            blob = open(args.file, "rb").read()
            hits = select_qcdt(blob, args.platform, args.variant,
                               args.subtype, args.soc_rev)
            for e in hits:
                print(f"match @{e['offset']:#x}+{e['size']:#x} "
                      f"subtype {e['subtype']} soc_rev {e['soc_rev']}")
            if not hits:
                print("no exact match: LK would fall back or fail; "
                      "read the phone's real board-id before booting")
                return 1
        elif args.cmd == "ram-plan":
            plan = ram_plan(args.ram_mib)
            print("profile arithmetic only: static wt86047 carve-outs, "
                  "not a measurement of the phone in hand")
            print(f"RAM        {_fmt_range(*plan['ram'])}")
            print(f"physBase   {plan['phys_base']:#010x}  memSize {plan['mem_size']:#x} "
                  f"({plan['mem_size'] >> 20} MiB)")
            print(f"pram       {_fmt_range(*plan['pram'])}")
            print(f"plog       {_fmt_range(*plan['plog'])}")
            for b, s in plan["low_free"]:
                print(f"low free   {_fmt_range(b, s)} "
                      "(fixed carve-outs only; dynamic CMA pools, LK "
                      "fastboot scratch and shim/DTB/payload not subtracted "
                      "-- not directly usable as a GPU pool)")
            for note in plan["notes"]:
                print(f"note: {note}")
            for problem in plan["problems"]:
                print(f"PROBLEM: {problem}")
            return 0 if plan["ok"] else 1
        elif args.cmd == "gpt-info":
            parts = parse_gpt(open(args.file, "rb").read())
            report = root_partition_report(parts, args.root_size)
            for part in parts:
                print(f"{part['name']:<16} LBA {part['first_lba']}..{part['last_lba']} "
                      f"{part['bytes'] >> 20} MiB  {part['type_guid']}")
            for note in report["notes"]:
                print(f"note: {note}")
            for problem in report["problems"]:
                print(f"PROBLEM: {problem}")
            return 0 if not report["problems"] else 1
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
