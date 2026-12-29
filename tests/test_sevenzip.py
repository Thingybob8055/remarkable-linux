"""Tests for the minimal 7z reader, using an archive built here (LZMA, solid, two files)."""

import lzma
import struct
import sys
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rmcloud import sevenzip  # noqa: E402


def num(v: int) -> bytes:
    return bytes([v]) if v < 0x80 else b"\xff" + struct.pack("<Q", v)


def make_7z(files: dict) -> bytes:
    names, blobs = list(files), list(files.values())
    solid = b"".join(blobs)
    lc, lp, pb, dict_size = 3, 0, 2, 1 << 16
    packed = lzma.compress(solid, format=lzma.FORMAT_RAW, filters=[
        {"id": lzma.FILTER_LZMA1, "lc": lc, "lp": lp, "pb": pb, "dict_size": dict_size}])
    props = bytes([(pb * 5 + lp) * 9 + lc]) + struct.pack("<I", dict_size)
    crc = lambda b: struct.pack("<I", zlib.crc32(b))  # noqa: E731
    hdr = (b"\x01\x04"
           + b"\x06" + num(0) + num(1) + b"\x09" + num(len(packed)) + b"\x00"
           + b"\x07\x0b" + num(1) + b"\x00" + num(1) + b"\x23" + b"\x03\x01\x01" + num(5) + props
           + b"\x0c" + num(len(solid)) + b"\x0a\x01" + crc(solid) + b"\x00"
           + b"\x08\x0d" + num(len(blobs)) + b"\x09" + b"".join(num(len(b)) for b in blobs[:-1])
           + b"\x0a\x01" + b"".join(crc(b) for b in blobs) + b"\x00"
           + b"\x00")
    name_data = b"\x00" + b"".join(n.encode("utf-16-le") + b"\x00\x00" for n in names)
    hdr += b"\x05" + num(len(names)) + b"\x11" + num(len(name_data)) + name_data + b"\x00" + b"\x00"
    start = struct.pack("<QQ", len(packed), len(hdr)) + crc(hdr)
    return sevenzip.SIGNATURE + b"\x00\x04" + crc(start) + start + packed + hdr


class SevenZipTest(unittest.TestCase):
    def test_extract_from_embedded_archive(self):
        files = {"readme.txt": b"hello " * 50, "app/reMarkable.exe": bytes(range(256)) * 300}
        blob = b"MZ installer stub" * 100 + make_7z(files) + b"trailing data"
        archives = list(sevenzip.archives_in(blob))
        self.assertEqual(len(archives), 1)
        a = archives[0]
        self.assertEqual([e.name for e in a.entries], list(files))
        e = a.find("reMarkable.exe")
        self.assertEqual(a.read(e), files["app/reMarkable.exe"])
        self.assertEqual(a.read(a.find("readme.txt")), files["readme.txt"])

    def test_corrupt_data_is_rejected(self):
        data = bytearray(make_7z({"a.bin": b"x" * 1000}))
        data[-5] ^= 0xFF  # damage the header
        self.assertEqual(list(sevenzip.archives_in(bytes(data))), [])


if __name__ == "__main__":
    unittest.main()
