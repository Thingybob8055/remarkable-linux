"""Use the official page templates from the user's own reMarkable installation.

rmcloud ships no template artwork. On request, it reads the template definitions from a
source the user points it at (and is licensed to use):
  * the reMarkable desktop app (reMarkable.exe), whose resources embed "templates.json"
    and the ".template" JSON definitions, some zlib-compressed; or
  * a folder holding templates.json and *.template files (e.g. copied from the tablet).
The extracted definitions are cached locally (~/.cache/rmcloud/official-templates.json) and
drawn with template_engine.
"""

from __future__ import annotations

import json
import os
import re
import time
import zlib
from pathlib import Path

from .client import CACHE_DIR

CACHE_FILE = CACHE_DIR / "official-templates.json"
_loaded: dict | None = None
_loaded_mtime = None


def _json_objects(buf: bytes, marker: bytes, window: int):
    """Balanced {...} objects starting near ``marker`` in a binary buffer."""
    for m in re.finditer(rb'\{\s*"', buf):
        if marker not in buf[m.start():m.start() + 600]:
            continue
        depth, instr, esc = 0, False, False
        end = min(len(buf), m.start() + window)
        for k in range(m.start(), end):
            c = buf[k]
            if instr:
                if esc:
                    esc = False
                elif c == 0x5C:
                    esc = True
                elif c == 0x22:
                    instr = False
                continue
            if c == 0x22:
                instr = True
            elif c == 0x7B:
                depth += 1
            elif c == 0x7D:
                depth -= 1
                if depth == 0:
                    try:
                        yield json.loads(buf[m.start():k + 1])
                    except ValueError:
                        pass
                    break


def _scan_binary(data: bytes):
    bufs = [data]
    for m in re.finditer(rb"\x78[\x01\x5e\x9c\xda]", data):
        try:
            out = zlib.decompressobj().decompress(data[m.start():m.start() + 800000])
        except zlib.error:
            continue
        if b'"templateVersion"' in out or b'"templates"' in out:
            bufs.append(out)
    defs, indexes = [], []
    for b in bufs:
        defs += list(_json_objects(b, b'"templateVersion"', 400000))
        indexes += [o for o in _json_objects(b, b'"templates"', 4000000)
                    if isinstance(o.get("templates"), list)]
    return defs, indexes


def _scan_folder(folder: Path):
    defs, indexes = [], []
    for p in folder.rglob("*.template"):
        try:
            d = json.loads(p.read_text())
            d.setdefault("_filename", p.stem)
            defs.append(d)
        except (OSError, ValueError):
            pass
    for p in folder.rglob("templates.json"):
        try:
            indexes.append(json.loads(p.read_text()))
        except (OSError, ValueError):
            pass
    return defs, indexes


def _norm(name: str) -> str:
    """Loose key for matching index names to definition names ("Lined small" ~ "Lines small")."""
    n = re.sub(r"[^a-z0-9]", "", str(name).lower())
    n = n.replace("lined", "lines").replace("tabs", "tab")
    return n


def _pick(cands: list[dict]) -> dict:
    """Prefer a definition meant for the reMarkable 2 (or for all devices)."""
    def score(d):
        dev = d.get("supportedDevices")
        if not dev:
            return 1
        return 2 if any("2" in str(x) or "rm2" in str(x).lower() for x in dev) else 0
    return max(cands, key=score)


def import_from(path: str | os.PathLike, data: bytes | None = None, label: str | None = None) -> dict:
    """Extract definitions from ``path`` (or from ``data``) and cache them."""
    p = Path(path)
    if data is not None:
        defs, indexes = _scan_binary(data)
    else:
        defs, indexes = _scan_folder(p) if p.is_dir() else _scan_binary(p.read_bytes())
    defs = [d for d in defs if isinstance(d.get("items"), list)]
    if not defs:
        raise ValueError("no reMarkable template definitions found there")
    by_key: dict[tuple, list] = {}
    for d in defs:
        by_key.setdefault((_norm(d.get("name", "")), d.get("orientation", "portrait")), []).append(d)
    table: dict[str, dict] = {}
    for ix in indexes:
        for e in ix.get("templates", []):
            fn, name = e.get("filename"), e.get("name")
            if not fn or not name:
                continue
            m = re.match(r"^(e?ls|e?p)\s+(.*)$", fn, re.I)
            orient = ("landscape" if m.group(1).lower().endswith("ls") else "portrait") if m else \
                ("landscape" if e.get("landscape") else "portrait")
            stem = m.group(2) if m else fn
            cands = None
            for key in (_norm(name), _norm(stem)):
                cands = by_key.get((key, orient))
                if not cands:  # abbreviated file names, e.g. "Grid margin med"
                    cands = next((v for (k, o), v in by_key.items() if o == orient and key and
                                  (k.startswith(key) or key.startswith(k))), None)
                if cands:
                    break
            if cands:
                table[fn] = _pick(cands)
    for d in defs:  # folder imports: files named after the filename users see
        if d.get("_filename") and d["_filename"] not in table:
            table[d["_filename"]] = d
    doc = {"source": label or str(p), "imported": int(time.time()), "templates": table}
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CACHE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc))
    os.replace(tmp, CACHE_FILE)
    global _loaded
    _loaded = None
    return doc


def load() -> dict | None:
    global _loaded, _loaded_mtime
    try:
        mt = CACHE_FILE.stat().st_mtime
    except OSError:
        return None
    if _loaded is None or mt != _loaded_mtime:
        try:
            _loaded = json.loads(CACHE_FILE.read_text())
            _loaded_mtime = mt
        except (OSError, ValueError):
            return None
    return _loaded


def definition(name: str) -> dict | None:
    doc = load()
    if not doc or not name:
        return None
    t = doc["templates"]
    if name in t:
        return t[name]
    low = name.strip().lower()
    for k, v in t.items():
        if k.lower() == low:
            return v
    return None


def status() -> str:
    doc = load()
    if not doc:
        return "Not set up: built-in approximations are used"
    when = time.strftime("%Y-%m-%d", time.localtime(doc.get("imported", 0)))
    return f"{len(doc['templates'])} official templates from {Path(doc['source']).name} ({when})"


def clear():
    try:
        CACHE_FILE.unlink()
    except OSError:
        pass
    global _loaded
    _loaded = None


def candidates() -> list[Path]:
    """Places a reMarkable desktop app might already be installed (e.g. under Wine)."""
    home = Path.home()
    pats = [".wine*/drive_c/Program Files*/reMarkable/reMarkable.exe",
            ".local/share/wineprefixes/*/drive_c/Program Files*/reMarkable/reMarkable.exe",
            ".local/share/rmcloud/reMarkable.exe"]
    out = []
    for pat in pats:
        out += [p for p in home.glob(pat) if p.is_file()]
    return out


# ---- fetch from reMarkable ------------------------------------------------------------------

INSTALLER_URL = "https://downloads.remarkable.com/latest/windows"


def fetch_from_remarkable(progress=None, url: str = INSTALLER_URL) -> dict:
    """Download the official Windows installer from reMarkable, read the templates out of
    reMarkable.exe inside it, cache them, and discard the download.

    ``progress(done_bytes, total_bytes, phase)`` is called while downloading/extracting.
    """
    import tempfile
    import urllib.request

    from . import sevenzip
    from .client import USER_AGENT
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=CACHE_DIR) as tmp:
        with urllib.request.urlopen(req, timeout=60) as r:
            final_url = r.geturl()
            if not final_url.startswith("https://downloads.remarkable.com/"):
                raise ValueError(f"unexpected download location: {final_url}")
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                tmp.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total, "download")
        if progress:
            progress(done, total, "extract")
        tmp.seek(0)
        data = tmp.read()
    exe = None
    for archive in sevenzip.archives_in(data):
        entry = archive.find("reMarkable.exe")
        if entry:
            exe = archive.read(entry)  # CRC-checked
            break
    del data
    if exe is None:
        raise ValueError("reMarkable.exe not found in the downloaded installer")
    name = final_url.rsplit("/", 1)[-1]
    return import_from(name, data=exe, label=f"{name} (downloaded from reMarkable)")
