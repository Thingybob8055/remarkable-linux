"""On-disk cache of library thumbnails (~/.cache/rmcloud/thumbnails/<key>.png).

Keys combine the document's content hash (its index hash changes whenever any of its files
change, on any device) with what affects the picture: the renderer version, whether page
templates are drawn and which official templates are imported. Stale entries are simply
never looked up again; "Clear" in Preferences removes them all.
"""

from __future__ import annotations

import hashlib
import os
import shutil

from .client import CACHE_DIR

THUMB_DIR = CACHE_DIR / "thumbnails"
VERSION = "1"


def key(doc_hash: str, templates_on: bool) -> str:
    from . import official_templates
    doc = official_templates.load() or {}
    extra = f"{VERSION}|{int(bool(templates_on))}|{doc.get('imported', 0)}"
    return hashlib.sha256(f"{doc_hash}|{extra}".encode()).hexdigest()


def _path(k: str):
    return THUMB_DIR / k[:2] / f"{k}.png"


def load(k: str):
    """A cairo.ImageSurface, or None when not cached / unreadable."""
    import cairo
    p = _path(k)
    if not p.exists():
        return None
    try:
        return cairo.ImageSurface.create_from_png(str(p))
    except (cairo.Error, OSError, MemoryError):
        return None


def save(k: str, surf) -> None:
    p = _path(k)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(f".{os.getpid()}.tmp")
        surf.write_to_png(str(tmp))
        os.replace(tmp, p)
    except OSError:
        pass


def size() -> int:
    try:
        return sum(f.stat().st_size for f in THUMB_DIR.rglob("*.png"))
    except OSError:
        return 0


def clear() -> None:
    shutil.rmtree(THUMB_DIR, ignore_errors=True)
