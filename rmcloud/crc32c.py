"""CRC-32C (Castagnoli), used for the ``x-goog-hash: crc32c=<b64>`` upload header."""

import base64
import struct

_POLY = 0x82F63B78
_TABLE = []
for _i in range(256):
    _c = _i
    for _ in range(8):
        _c = (_c >> 1) ^ _POLY if _c & 1 else _c >> 1
    _TABLE.append(_c)


def crc32c(data: bytes, crc: int = 0) -> int:
    crc ^= 0xFFFFFFFF
    table = _TABLE
    for b in data:
        crc = table[(crc ^ b) & 0xFF] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFF


def goog_hash_header(data: bytes) -> str:
    """Value for the x-goog-hash header (big-endian CRC, base64)."""
    return "crc32c=" + base64.b64encode(struct.pack(">I", crc32c(data))).decode()
