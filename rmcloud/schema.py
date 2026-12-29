"""Index ("docSchema") files of the reMarkable hash-tree sync protocol.

Observed in the desktop binary (see docs/PROTOCOL.md): every line after the
header is ``hash:hints:path:count:size``; schema v3 has a one-line header
("3"), v4 a header "4" plus a 4-field preamble ``<hints:x>:<own path>:<count>:<size>``
(own path = the document UUID, or "." for the root index).
Confirmed by decompiling createSchemaV4/createSchemaLineV4 and parentNodeHash:
v3 index hash = SHA-256 over the children's raw 32-byte hashes in stored order;
v4 index hash = SHA-256 of the serialized index bytes.

As a runtime safety net the client still checks these algorithms against
hashes from the user's own account before it writes anything (see client.py).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

FILE_HINT = "0"
DOC_HINT = "80000000"


@dataclass
class Entry:
    hash: str
    hints: str
    path: str  # doc id (root index) or file name like "<id>.pdf" (doc index)
    count: int  # number of sub-files (0 for plain files)
    size: int

    def line(self) -> str:
        return f"{self.hash}:{self.hints}:{self.path}:{self.count}:{self.size}"


@dataclass
class Index:
    version: int
    entries: list[Entry] = field(default_factory=list)
    own_path: str = "."  # v4 preamble path
    own_hints: int = 0

    def get(self, path: str) -> Entry | None:
        for e in self.entries:
            if e.path == path:
                return e
        return None

    def put(self, entry: Entry) -> None:
        """Replace in place (keeping stored order) or insert in path order."""
        for i, e in enumerate(self.entries):
            if e.path == entry.path:
                self.entries[i] = entry
                return
        i = 0
        while i < len(self.entries) and self.entries[i].path < entry.path:
            i += 1
        self.entries.insert(i, entry)

    def remove(self, path: str) -> None:
        self.entries = [e for e in self.entries if e.path != path]

    @property
    def total_size(self) -> int:
        return sum(e.size for e in self.entries)

    def serialize(self) -> bytes:
        ents = self.entries
        lines = [str(self.version)]
        if self.version >= 4:
            lines.append(f"{self.own_hints:x}:{self.own_path}:{len(ents)}:{sum(e.size for e in ents)}")
        lines += [e.line() for e in ents]
        return ("\n".join(lines) + "\n").encode()


class SchemaError(ValueError):
    pass


def parse(data: bytes) -> Index:
    text = data.decode("utf-8")
    lines = [ln for ln in text.split("\n") if ln.strip()]
    if not lines:
        raise SchemaError("empty schema")
    try:
        version = int(lines[0].strip())
    except ValueError as exc:
        raise SchemaError(f"bad schema header {lines[0]!r}") from exc
    if version not in (3, 4):
        raise SchemaError(f"unsupported schema version {version}")
    body = lines[1:]
    idx = Index(version)
    if version >= 4:
        pre = body[0].split(":") if body else []
        if len(pre) != 4:
            raise SchemaError(f"missing v4 preamble: {body[:1]!r}")
        idx.own_hints, idx.own_path = int(pre[0], 16), pre[1]
        body = body[1:]  # count/size are recomputed on serialize
    for ln in body:
        parts = ln.split(":")
        if len(parts) != 5:
            raise SchemaError(f"format error in schema line {ln!r}")
        h, hints, path, count, size = parts
        if not path:
            raise SchemaError(f"empty path in schema line {ln!r}")
        try:
            idx.entries.append(Entry(h, hints, path, int(count), int(size)))
        except ValueError as exc:
            raise SchemaError(f"cannot parse count/size in {ln!r}") from exc
    return idx


# --- index hashing -----------------------------------------------------------

def _content_sha(idx: Index, raw: bytes | None) -> str:
    return hashlib.sha256(raw if raw is not None else idx.serialize()).hexdigest()


def _hash_of_hashes(idx: Index, raw: bytes | None) -> str:
    h = hashlib.sha256()
    for e in idx.entries:
        h.update(bytes.fromhex(e.hash))
    return h.hexdigest()


HASH_MODES = {"content-sha256": _content_sha, "hash-of-hashes": _hash_of_hashes}


def index_hash(idx: Index, mode: str, raw: bytes | None = None) -> str:
    return HASH_MODES[mode](idx, raw)


def detect_hash_mode(idx: Index, raw: bytes, expected: str) -> str | None:
    """Return the name of the hashing scheme that reproduces ``expected``."""
    for name, fn in HASH_MODES.items():
        if fn(idx, raw) == expected:
            return name
    return None
