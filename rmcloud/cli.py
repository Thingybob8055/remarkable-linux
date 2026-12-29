"""rmcloud: a native Linux command-line client for the reMarkable cloud."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from .client import Cloud, CloudError, Node

CONNECT_URL = "https://my.remarkable.com/device/desktop/connect"


def _safe(name: str) -> str:
    return re.sub(r'[/\0]', "_", name).strip() or "untitled"


def _children(nodes, parent_id):
    return sorted((n for n in nodes.values() if n.parent == parent_id),
                  key=lambda n: (not n.is_folder, n.name.lower()))


def cmd_register(c: Cloud, a):
    c.auth.register(a.code, a.device_desc)
    c.auth.user_token(force=True)
    print("registered; tokens saved to", c.cfg.path)


def cmd_info(c: Cloud, a):
    root = c.get_root()
    print("sync host  :", c.base())
    print("root       :", root)
    if root:
        _, root_idx, nodes = c.load()
        print("schema     :", root_idx.version)
        print("hash mode  :", c.hash_mode or "UNVERIFIED (writes disabled)")
        print("items      :", len(nodes))


def cmd_ls(c: Cloud, a):
    _, _, nodes = c.load()
    start = "" if a.path in ("/", "") else None
    if start is None:
        n = c.resolve(a.path, nodes)
        if not n:
            raise CloudError(f"not found: {a.path}")
        start = n.id

    def walk(pid, depth):
        for n in _children(nodes, pid):
            kind = "d" if n.is_folder else (n.file_type or "?")[:8]
            print(f"{kind:8} {'  ' * depth}{n.name}{'/' if n.is_folder else ''}"
                  + (f"  [{n.id}]" if a.ids else ""))
            if n.is_folder and a.recursive:
                walk(n.id, depth + 1)
    walk(start, 0)
    if a.trash:
        print("-- trash --")
        walk("trash", 0)


def _download(c: Cloud, n: Node, nodes, dest: Path, raw: bool):
    if n.is_folder:
        d = dest / _safe(n.name)
        d.mkdir(parents=True, exist_ok=True)
        for ch in _children(nodes, n.id):
            _download(c, ch, nodes, d, raw)
        return
    src = n.index.get(f"{n.id}.{n.file_type}") if n.file_type in ("pdf", "epub") else None
    if src and not raw:
        out = dest / f"{_safe(n.name)}.{n.file_type}"
        out.write_bytes(c.get_blob(src.hash, src.path))
        print("wrote", out)
        return
    d = dest / _safe(n.name)
    for f in n.index.entries:
        p = d / f.path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(c.get_blob(f.hash, f.path))
    print("wrote", d, f"({len(n.index.entries)} raw files)")


def cmd_get(c: Cloud, a):
    _, _, nodes = c.load()
    n = c.resolve(a.path, nodes)
    if not n:
        raise CloudError(f"not found: {a.path}")
    dest = Path(a.dest)
    dest.mkdir(parents=True, exist_ok=True)
    _download(c, n, nodes, dest, a.raw)


def cmd_mirror(c: Cloud, a):
    _, _, nodes = c.load()
    dest = Path(a.dest)
    dest.mkdir(parents=True, exist_ok=True)
    for n in _children(nodes, ""):
        _download(c, n, nodes, dest, a.raw)


def cmd_put(c: Cloud, a):
    for f in a.files:
        r = c.upload(Path(f), a.folder)
        print(f"uploaded {f} -> {a.folder} (generation {r.get('generation')})")


def cmd_mkdir(c: Cloud, a):
    print("created; generation", c.mkdir(a.path).get("generation"))


def cmd_mv(c: Cloud, a):
    print("moved; generation", c.move(a.src, a.dest).get("generation"))


def cmd_rename(c: Cloud, a):
    print("renamed; generation", c.rename(a.src, a.name).get("generation"))


def cmd_rm(c: Cloud, a):
    print("moved to trash; generation", c.trash(a.path).get("generation"))


def cmd_templates(c, a):
    from . import official_templates as OT
    if a.action == "status":
        print(OT.status())
    elif a.action == "clear":
        OT.clear()
        print("official templates removed; built-in approximations will be used")
    elif a.action == "import":
        if not a.path:
            raise CloudError("usage: rmcloud templates import <reMarkable.exe | folder>")
        OT.import_from(a.path)
        print(OT.status())
    elif a.action == "fetch":
        def progress(done, total, phase):
            if phase == "extract":
                print("\rextracting templates…" + " " * 20, end="", flush=True)
            elif total:
                print(f"\rdownloading the reMarkable installer: {done * 100 // total}% "
                      f"({done >> 20}/{total >> 20} MB)", end="", flush=True)
        OT.fetch_from_remarkable(progress)
        print("\r" + OT.status() + " " * 20)


def main(argv=None):
    p = argparse.ArgumentParser(prog="rmcloud", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("register", help=f"pair this computer (get a code at {CONNECT_URL})")
    s.add_argument("code")
    s.add_argument("--device-desc", default="desktop-linux")
    s.set_defaults(fn=cmd_register)
    sub.add_parser("info", help="show sync state").set_defaults(fn=cmd_info)
    s = sub.add_parser("ls", help="list documents")
    s.add_argument("path", nargs="?", default="/")
    s.add_argument("-r", "--recursive", action="store_true")
    s.add_argument("--ids", action="store_true")
    s.add_argument("--trash", action="store_true")
    s.set_defaults(fn=cmd_ls)
    s = sub.add_parser("get", help="download a document or folder")
    s.add_argument("path")
    s.add_argument("dest", nargs="?", default=".")
    s.add_argument("--raw", action="store_true", help="dump all raw files (annotations, .rm pages)")
    s.set_defaults(fn=cmd_get)
    s = sub.add_parser("mirror", help="download the whole library")
    s.add_argument("dest")
    s.add_argument("--raw", action="store_true")
    s.set_defaults(fn=cmd_mirror)
    s = sub.add_parser("put", help="upload PDF/EPUB files")
    s.add_argument("files", nargs="+")
    s.add_argument("-f", "--folder", default="/")
    s.set_defaults(fn=cmd_put)
    s = sub.add_parser("mkdir")
    s.add_argument("path")
    s.set_defaults(fn=cmd_mkdir)
    s = sub.add_parser("mv", help="move into a folder")
    s.add_argument("src")
    s.add_argument("dest")
    s.set_defaults(fn=cmd_mv)
    s = sub.add_parser("rename")
    s.add_argument("src")
    s.add_argument("name")
    s.set_defaults(fn=cmd_rename)
    s = sub.add_parser("rm", help="move to trash")
    s.add_argument("path")
    s.set_defaults(fn=cmd_rm)
    s = sub.add_parser("templates", help="official page templates: fetch | import PATH | status | clear")
    s.add_argument("action", choices=["fetch", "import", "status", "clear"])
    s.add_argument("path", nargs="?")
    s.set_defaults(fn=cmd_templates)
    a = p.parse_args(argv)
    try:
        if a.fn is cmd_templates:
            a.fn(None, a)
            return 0
        a.fn(Cloud(), a)
    except CloudError as e:
        print("error:", e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
