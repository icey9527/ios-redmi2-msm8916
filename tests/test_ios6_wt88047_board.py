#!/usr/bin/env python3
"""Host tests for tools/ios6_wt88047_board.py (synthetic blobs only).

Run: python3 -m unittest tests.test_ios6_wt88047_board
     python3 tests/test_ios6_wt88047_board.py
Set WT88047_DTB=/path/to/dtb_0_msm8916.dtb to also check the real
stock DTB from the port-workspace branch (board-id subtype 12).
"""
import os
import struct
import sys
import unittest
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))
import ios6_wt88047_board as board  # noqa: E402


def make_fdt(subtype=12, msm=((206, 0), (248, 0)), variants=(0x1000B, 0x1010B, 0x3010B)):
    """Minimal FDT shaped like the wt86047 stock tree."""
    strings = b""
    offsets = {}

    def string(name):
        nonlocal strings
        if name not in offsets:
            offsets[name] = len(strings)
            strings += name.encode() + b"\0"
        return offsets[name]

    def prop(name, value):
        return (struct.pack(">III", 3, len(value), string(name)) + value
                + b"\0" * (-len(value) % 4))

    def node(name, props=b"", children=b""):
        return (struct.pack(">I", 1) + name.encode() + b"\0"
                + b"\0" * (-(len(name) + 1) % 4) + props + children
                + struct.pack(">I", 2))

    def cells(*vals):
        return struct.pack(">%dI" % len(vals), *vals)

    memory = node("memory", prop("device_type", b"memory\0")
                  + prop("reg", cells(0, 0, 0, 0))
                  + prop("#address-cells", cells(2))
                  + prop("#size-cells", cells(2)),
                  node("splash_region@83000000",
                       prop("reg", cells(0, 0x83000000, 0, 0x1400000))
                       + prop("label", b"cont_splash_mem\0"))
                  + node("secure_region@0",
                         prop("reg", cells(0, 0, 0, 0x6D00000))
                         + prop("label", b"secure_mem\0")))
    root = node("", prop("model", b"Qualcomm Technologies, Inc. MSM 8916 QRD SKUI\0")
                + prop("compatible", b"qcom,msm8916-qrd-wt88047\0qcom,msm8916\0")
                + prop("qcom,msm-id", cells(*[c for pair in msm for c in pair]))
                + prop("qcom,board-id",
                       cells(*[c for v in variants for c in (v, subtype)])),
                memory + node("chosen", prop("bootargs", b"sched_enable_hmp=1\0")))
    struct_block = root + struct.pack(">I", 9)
    off_struct = 40 + 16  # header + empty memreserve map
    off_strings = off_struct + len(struct_block)
    total = off_strings + len(strings)
    header = struct.pack(">10I", 0xD00DFEED, total, off_struct, off_strings,
                         40, 17, 16, 0, len(strings), len(struct_block))
    return header + struct.pack(">QQ", 0, 0) + struct_block + strings


def make_gpt(parts):
    """parts: [(name, first_lba, sectors)] -> first 34 sectors of a disk."""
    entries = bytearray(128 * 128)
    for i, (name, first, sectors) in enumerate(parts):
        e = bytearray(128)
        e[:16] = bytes(range(16))
        e[16:32] = bytes([i + 1] * 16)
        struct.pack_into("<QQ", e, 32, first, first + sectors - 1)
        encoded = name.encode("utf-16-le")
        e[56:56 + len(encoded)] = encoded
        entries[i * 128:(i + 1) * 128] = e
    hdr = bytearray(512)
    hdr[:8] = b"EFI PART"
    struct.pack_into("<I", hdr, 12, 92)
    struct.pack_into("<Q", hdr, 72, 2)
    struct.pack_into("<III", hdr, 80, 128, 128, zlib.crc32(bytes(entries)) & 0xFFFFFFFF)
    struct.pack_into("<I", hdr, 16, zlib.crc32(bytes(hdr[:92])) & 0xFFFFFFFF)
    return bytes(512) + bytes(hdr) + bytes(entries)


class FdtTest(unittest.TestCase):
    def test_board_id_pairs_not_truncated(self):
        info = board.parse_fdt(make_fdt())
        self.assertEqual(info["board_id"],
                         [(0x1000B, 12), (0x1010B, 12), (0x3010B, 12)])
        self.assertEqual(info["msm_id"], [(206, 0), (248, 0)])
        self.assertIn("qcom,msm8916-qrd-wt88047", info["compatible"])

    def test_carveouts_fixed_vs_dynamic(self):
        info = board.parse_fdt(make_fdt())
        self.assertEqual(info["carveouts"],
                         [(0x83000000, 0x1400000, "cont_splash_mem")])
        self.assertEqual(info["dynamic"], [(0x6D00000, "secure_mem")])
        self.assertEqual(info["ram"], [])  # stock DTB: LK fills it

    def test_real_stock_dtb_if_given(self):
        path = os.environ.get("WT88047_DTB")
        if not path:
            self.skipTest("WT88047_DTB not set")
        info = board.parse_fdt(open(path, "rb").read())
        self.assertEqual(info["board_id"],
                         [(0x1000B, 12), (0x1010B, 12), (0x3010B, 12)])
        self.assertEqual([m for m, _ in info["msm_id"]], [206, 248, 249, 250])
        fixed = {(b, s) for b, s, _ in info["carveouts"]}
        self.assertEqual(fixed, {(b, s) for b, s, _ in board.WT88047_CARVEOUTS})


class FdtStrictTest(unittest.TestCase):
    def test_odd_pair_cells_rejected(self):
        with self.assertRaises(board.FdtError):
            board._pairs(struct.pack(">3I", 206, 0, 248))
        with self.assertRaises(board.FdtError):
            board._cells(b"\x00\x00\x01")

    def test_truncated_prop_rejected(self):
        blob = bytearray(make_fdt())
        # Corrupt the first PROP length (root model) to overrun struct.
        idx = bytes(blob).find(struct.pack(">I", 3))
        struct.pack_into(">I", blob, idx + 4, 0x00FFFFFF)
        with self.assertRaises(board.FdtError):
            board.parse_fdt(bytes(blob))

    def test_bad_string_offset_rejected(self):
        blob = bytearray(make_fdt())
        idx = bytes(blob).find(struct.pack(">I", 3))
        struct.pack_into(">I", blob, idx + 8, 0x00FFFFFF)
        with self.assertRaises(board.FdtError):
            board.parse_fdt(bytes(blob))


class QcdtTest(unittest.TestCase):
    def test_build_and_select(self):
        blob = board.build_qcdt([make_fdt(12), make_fdt(13)])
        version, entries = board.parse_qcdt(blob)
        self.assertEqual(version, 2)
        self.assertEqual(len(entries), 2 * 3 * 2)  # msm x board x subtype
        hits = board.select_qcdt(blob, 206, 0x3010B, subtype=13)
        self.assertEqual(len(hits), 1)
        self.assertEqual(board.parse_fdt(board.qcdt_dtb(blob, hits[0]))
                         ["board_id"][0], (0x1000B, 13))
        self.assertEqual(board.select_qcdt(blob, 206, 0x9999B), [])

    def test_duplicate_key_rejected(self):
        with self.assertRaises(ValueError):
            board.build_qcdt([make_fdt(12), make_fdt(12)])

    def test_known_stock_keys(self):
        # The three stock DTBs must not collide with each other.
        keys = set()
        for dtb in board.KNOWN_DTB_IDENTITIES:
            for msm in dtb["msm_id"]:
                for variant in dtb["board_id"]:
                    key = (msm, variant, dtb["subtype"])
                    self.assertNotIn(key, keys)
                    keys.add(key)


class RamPlanTest(unittest.TestCase):
    def test_1gib_matches_surnia_window(self):
        plan = board.ram_plan(1024)
        self.assertTrue(plan["ok"], plan["problems"])
        self.assertEqual(plan["phys_base"], 0xA0000000)
        self.assertEqual(plan["mem_size"], 510 << 20)
        self.assertEqual(plan["pram"], (0xBFE00000, 0x100000))
        self.assertEqual(plan["plog"], (0xBFF00000, 0x100000))
        self.assertIsNone(plan["hole"])  # no tzlog hole in the Redmi DTB

    def test_2gib_same_window_extra_reported(self):
        plan = board.ram_plan(2048)
        self.assertTrue(plan["ok"], plan["problems"])
        self.assertEqual(plan["mem_size"], 510 << 20)
        self.assertTrue(any("1024 MiB above" in n for n in plan["notes"]))

    def test_intruder_and_hole(self):
        bad = board.ram_plan(1024, extra_busy=[(0xB0000000, 0x100000, "x")])
        self.assertFalse(bad["ok"])
        hole = board.ram_plan(1024, extra_busy=[
            (board.SURNIA_HOLE[0], board.SURNIA_HOLE[1] - board.SURNIA_HOLE[0],
             "tzlog")])
        self.assertTrue(hole["ok"], hole["problems"])
        self.assertEqual(hole["hole"], board.SURNIA_HOLE)


class GptTest(unittest.TestCase):
    def test_parse_and_root_fit(self):
        blob = make_gpt([("system", 100000, 204800),
                         ("userdata", 1585312, 14254 * 2048)])
        parts = board.parse_gpt(blob)
        report = board.root_partition_report(parts, root_bytes=700 << 20)
        self.assertEqual(report["problems"], [])
        self.assertEqual(report["userdata"]["first_lba"], 1585312)
        self.assertEqual(report["userdata"]["bytes"] >> 20, 14254)
        self.assertTrue(any("Apple_HFS" in n for n in report["notes"]))

    def test_oversize_and_crc(self):
        blob = make_gpt([("userdata", 100, 2048)])
        report = board.root_partition_report(board.parse_gpt(blob),
                                             root_bytes=10 << 30)
        self.assertTrue(report["problems"])
        broken = bytearray(blob)
        broken[600] ^= 0xFF
        with self.assertRaises(ValueError):
            board.parse_gpt(bytes(broken))

    def test_duplicate_name_and_overlap_rejected(self):
        blob = make_gpt([("userdata", 100, 2048), ("userdata", 100000, 2048)])
        report = board.root_partition_report(board.parse_gpt(blob))
        self.assertTrue(any("duplicate" in p for p in report["problems"]))
        self.assertNotIn("userdata", report)
        blob = make_gpt([("system", 100, 4096), ("userdata", 200, 2048)])
        report = board.root_partition_report(board.parse_gpt(blob))
        self.assertTrue(any("overlap" in p for p in report["problems"]))

    def test_mbr_sd_root(self):
        img = bytearray(512)
        img[446 + 4] = 0xAF
        struct.pack_into("<II", img, 446 + 8, 2048, 100000)
        img[510:512] = b"\x55\xaa"
        self.assertTrue(board.check_mbr_sd_root(bytes(img))["ok"])


if __name__ == "__main__":
    unittest.main()
