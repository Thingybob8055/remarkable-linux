"""Minimal read-only 7-Zip reader (standard library only).

Enough for the archives inside the reMarkable desktop installer: plain or LZMA-encoded
headers, folders made of an LZMA coder (optionally behind a BCJ x86 filter), solid blocks,
and extracting one named file with its CRC32 checked. Based on the published 7z format
description (7zFormat.txt).
"""

from __future__ import annotations

import lzma
import struct
import zlib
from dataclasses import dataclass, field

SIGNATURE = b"7z\xbc\xaf\x27\x1c"
K_END, K_HEADER, K_ARCHIVE_PROPS, K_ADD_STREAMS, K_MAIN_STREAMS, K_FILES = 0, 1, 2, 3, 4, 5
K_PACK_INFO, K_UNPACK_INFO, K_SUBSTREAMS, K_SIZE, K_CRC, K_FOLDER = 6, 7, 8, 9, 10, 11
K_CODERS_UNPACK_SIZE, K_NUM_UNPACK_STREAM, K_EMPTY_STREAM, K_EMPTY_FILE = 12, 13, 14, 15
K_NAME, K_ENCODED_HEADER, K_DUMMY = 17, 23, 25
LZMA_ID, BCJ_X86_ID = b"\x03\x01\x01", b"\x03\x03\x01\x03"


class SevenZipError(ValueError):
    pass


class _R:
    def __init__(self, data: bytes, pos: int = 0):
        self.d, self.p = data, pos

    def u8(self) -> int:
        if self.p >= len(self.d):
            raise SevenZipError("truncated header")
        v = self.d[self.p]
        self.p += 1
        return v

    def take(self, n: int) -> bytes:
        if self.p + n > len(self.d):
            raise SevenZipError("truncated header")
        v = self.d[self.p:self.p + n]
        self.p += n
        return v

    def u32(self) -> int:
        return struct.unpack("<I", self.take(4))[0]

    def num(self) -> int:
        first, mask, value = self.u8(), 0x80, 0
        for i in range(8):
            if not first & mask:
                return value | ((first & (mask - 1)) << (8 * i))
            value |= self.u8() << (8 * i)
            mask >>= 1
        return value

    def bits(self, n: int) -> list[bool]:
        out, byte, mask = [], 0, 0
        for _ in range(n):
            if mask == 0:
                byte, mask = self.u8(), 0x80
            out.append(bool(byte & mask))
            mask >>= 1
        return out

    def digests(self, n: int) -> list[int | None]:
        defined = [True] * n if self.u8() else self.bits(n)
        return [self.u32() if d else None for d in defined]


@dataclass
class Coder:
    method: bytes
    props: bytes
    n_in: int = 1
    n_out: int = 1


@dataclass
class Folder:
    coders: list[Coder]
    unpack_sizes: list[int] = field(default_factory=list)
    crc: int | None = None
    n_substreams: int = 1
    sub_sizes: list[int] = field(default_factory=list)
    sub_crcs: list[int | None] = field(default_factory=list)
    pack_index: int = 0

    @property
    def size(self) -> int:
        return self.unpack_sizes[-1] if self.unpack_sizes else 0


@dataclass
class Streams:
    pack_pos: int = 0
    pack_sizes: list[int] = field(default_factory=list)
    folders: list[Folder] = field(default_factory=list)


@dataclass
class Entry:
    name: str
    size: int
    crc: int | None
    folder: int | None
    offset: int  # within the folder's unpacked stream


def _skip_props(r: _R):
    while True:
        t = r.num()
        if t == K_END:
            return
        r.take(r.num())


def _streams(r: _R) -> Streams:
    s = Streams()
    while True:
        t = r.num()
        if t == K_END:
            break
        if t == K_PACK_INFO:
            s.pack_pos = r.num()
            n = r.num()
            while True:
                k = r.num()
                if k == K_END:
                    break
                if k == K_SIZE:
                    s.pack_sizes = [r.num() for _ in range(n)]
                elif k == K_CRC:
                    r.digests(n)
                else:
                    raise SevenZipError(f"unexpected pack property {k}")
        elif t == K_UNPACK_INFO:
            if r.num() != K_FOLDER:
                raise SevenZipError("expected folder list")
            nf = r.num()
            if r.u8():
                raise SevenZipError("external folders unsupported")
            pack_index = 0
            for _ in range(nf):
                coders = []
                for _c in range(r.num()):
                    flag = r.u8()
                    method = r.take(flag & 0x0F)
                    n_in = n_out = 1
                    if flag & 0x10:
                        n_in, n_out = r.num(), r.num()
                    props = r.take(r.num()) if flag & 0x20 else b""
                    coders.append(Coder(method, props, n_in, n_out))
                total_in = sum(c.n_in for c in coders)
                total_out = sum(c.n_out for c in coders)
                for _b in range(total_out - 1):
                    r.num(), r.num()  # bind pairs: coder chain order is implied below
                n_packed = total_in - (total_out - 1)
                if n_packed > 1:
                    for _p in range(n_packed):
                        r.num()
                f = Folder(coders, pack_index=pack_index)
                pack_index += n_packed
                s.folders.append(f)
            if r.num() != K_CODERS_UNPACK_SIZE:
                raise SevenZipError("expected unpack sizes")
            for f in s.folders:
                f.unpack_sizes = [r.num() for c in f.coders for _ in range(c.n_out)]
            while True:
                k = r.num()
                if k == K_END:
                    break
                if k == K_CRC:
                    for f, c in zip(s.folders, r.digests(len(s.folders))):
                        f.crc = c
                else:
                    raise SevenZipError(f"unexpected unpack property {k}")
        elif t == K_SUBSTREAMS:
            k = r.num()
            if k == K_NUM_UNPACK_STREAM:
                for f in s.folders:
                    f.n_substreams = r.num()
                k = r.num()
            if k == K_SIZE:
                for f in s.folders:
                    if f.n_substreams == 0:
                        continue
                    sizes = [r.num() for _ in range(f.n_substreams - 1)]
                    f.sub_sizes = sizes + [f.size - sum(sizes)]
                k = r.num()
            for f in s.folders:
                if not f.sub_sizes and f.n_substreams == 1:
                    f.sub_sizes = [f.size]
            unknown = [(f, i) for f in s.folders for i in range(f.n_substreams)
                       if not (f.n_substreams == 1 and f.crc is not None)]
            for f in s.folders:
                f.sub_crcs = [f.crc] if f.n_substreams == 1 and f.crc is not None else [None] * f.n_substreams
            while k != K_END:
                if k == K_CRC:
                    for (f, i), c in zip(unknown, r.digests(len(unknown))):
                        f.sub_crcs[i] = c
                else:
                    raise SevenZipError(f"unexpected substream property {k}")
                k = r.num()
        else:
            raise SevenZipError(f"unexpected streams property {t}")
    for f in s.folders:
        if not f.sub_sizes:
            f.sub_sizes = [f.size] if f.n_substreams else []
            f.sub_crcs = f.sub_crcs or [f.crc]
    return s


def _filters(f: Folder):
    """lzma raw filter chain (encode order) for a folder's coders."""
    chain = []
    for c in f.coders:
        if c.method == LZMA_ID:
            if len(c.props) < 5:
                raise SevenZipError("bad LZMA properties")
            d = c.props[0]
            lc, d = d % 9, d // 9
            lp, pb = d % 5, d // 5
            chain.append({"id": lzma.FILTER_LZMA1, "lc": lc, "lp": lp, "pb": pb,
                          "dict_size": struct.unpack("<I", c.props[1:5])[0]})
        elif c.method == BCJ_X86_ID:
            chain.append({"id": lzma.FILTER_X86})
        else:
            raise SevenZipError(f"unsupported coder {c.method.hex()}")
    # 7z lists coders output-first (filter, then compressor); lzma wants the same order
    return chain


def _decode(data: bytes, archive_start: int, s: Streams, fi: int, start: int, length: int) -> bytes:
    """Bytes [start, start+length) of folder ``fi``'s unpacked stream."""
    f = s.folders[fi]
    pos = archive_start + 32 + s.pack_pos + sum(s.pack_sizes[:f.pack_index])
    packed = memoryview(data)[pos:pos + s.pack_sizes[f.pack_index]]
    dec = lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=_filters(f))
    out, produced, k, chunk = bytearray(), 0, 0, 1 << 20
    end = start + length
    while produced < end and k < len(packed):
        piece = dec.decompress(bytes(packed[k:k + chunk]))
        k += chunk
        if produced + len(piece) > start:
            out += piece[max(0, start - produced):end - produced]
        produced += len(piece)
    if len(out) < length:
        raise SevenZipError("archive data ended early")
    return bytes(out)


class Archive:
    """A 7z archive located at ``start`` inside ``data``."""

    def __init__(self, data: bytes, start: int = 0):
        self.data, self.start = data, start
        if data[start:start + 6] != SIGNATURE:
            raise SevenZipError("not a 7z archive")
        if zlib.crc32(data[start + 12:start + 32]) != struct.unpack_from("<I", data, start + 8)[0]:
            raise SevenZipError("start header CRC mismatch")
        off, size, crc = struct.unpack_from("<QQI", data, start + 12)
        hdr = data[start + 32 + off:start + 32 + off + size]
        if len(hdr) != size or zlib.crc32(hdr) != crc:
            raise SevenZipError("header CRC mismatch")
        r = _R(hdr)
        t = r.num()
        while t == K_ENCODED_HEADER:
            es = _streams(r)
            hdr = _decode(data, start, es, 0, 0, es.folders[0].size)
            r = _R(hdr)
            t = r.num()
        if t != K_HEADER:
            raise SevenZipError("bad header")
        self.streams, names, empty = Streams(), [], []
        t = r.num()
        if t == K_ARCHIVE_PROPS:
            _skip_props(r)
            t = r.num()
        if t == K_ADD_STREAMS:
            _streams(r)
            t = r.num()
        if t == K_MAIN_STREAMS:
            self.streams = _streams(r)
            t = r.num()
        n_files = 0
        if t == K_FILES:
            n_files = r.num()
            while True:
                pt = r.num()
                if pt == K_END:
                    break
                sub = _R(r.take(r.num()))
                if pt == K_NAME:
                    if sub.u8():
                        raise SevenZipError("external names unsupported")
                    names = sub.d[sub.p:].decode("utf-16-le").split("\x00")[:n_files]
                elif pt == K_EMPTY_STREAM:
                    empty = sub.bits(n_files)
        empty = empty or [False] * n_files
        self.entries: list[Entry] = []
        folders = self.streams.folders
        fi, si, offset = 0, 0, 0
        for i in range(n_files):
            name = names[i] if i < len(names) else f"file{i}"
            if empty[i]:
                self.entries.append(Entry(name, 0, None, None, 0))
                continue
            while fi < len(folders) and si >= folders[fi].n_substreams:
                fi, si, offset = fi + 1, 0, 0
            if fi >= len(folders):
                raise SevenZipError("more files than streams")
            f = folders[fi]
            self.entries.append(Entry(name, f.sub_sizes[si], f.sub_crcs[si] if si < len(f.sub_crcs) else None,
                                      fi, offset))
            offset += f.sub_sizes[si]
            si += 1

    def find(self, basename: str) -> Entry | None:
        low = basename.lower()
        for e in self.entries:
            if e.name.replace("\\", "/").split("/")[-1].lower() == low:
                return e
        return None

    def read(self, entry: Entry) -> bytes:
        if entry.folder is None:
            return b""
        out = _decode(self.data, self.start, self.streams, entry.folder, entry.offset, entry.size)
        if entry.crc is not None and zlib.crc32(out) != entry.crc:
            raise SevenZipError(f"CRC mismatch for {entry.name}")
        return out


def archives_in(data: bytes):
    """Every valid 7z archive embedded in ``data`` (e.g. a self-extracting installer)."""
    i = 0
    while True:
        i = data.find(SIGNATURE, i)
        if i < 0:
            return
        try:
            a = Archive(data, i)
        except (SevenZipError, struct.error, lzma.LZMAError, UnicodeDecodeError):
            i += 1
            continue
        yield a
        i += 1
