"""Page order and PDF-page mapping from a document's .content file."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class PageRef:
    page_id: str | None  # stroke file is "<doc>/<page_id>.rm" when present
    pdf_index: int | None  # source PDF page, or None for an inserted / notebook page


def _num(v):
    if isinstance(v, dict):
        v = v.get("value")
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def layout(content: dict, pdf_pages: int = 0) -> list[PageRef]:
    refs = _layout(content, pdf_pages)
    # Never drop source pages: append any PDF page the page list doesn't reference.
    seen = {r.pdf_index for r in refs}
    refs += [PageRef(None, i) for i in range(pdf_pages) if i not in seen]
    return refs


def _layout(content: dict, pdf_pages: int) -> list[PageRef]:
    if content.get("cPages", {}).get("pages") is not None:  # formatVersion 2
        refs = []
        entries = [p for p in content["cPages"]["pages"] if not p.get("deleted")]
        entries.sort(key=lambda p: str((p.get("idx") or {}).get("value", "")))
        for p in entries:
            redir = _num(p.get("redir"))
            refs.append(PageRef(p.get("id"), redir if redir is not None and redir >= 0 else None))
        return refs or [PageRef(None, i) for i in range(pdf_pages)]
    ids = content.get("pages") or []
    if ids:  # formatVersion 1
        redir = content.get("redirectionPageMap")
        if not redir or len(redir) != len(ids):
            redir = list(range(len(ids))) if pdf_pages else [-1] * len(ids)
        return [PageRef(pid, r if pdf_pages and r is not None and 0 <= r < pdf_pages else None)
                for pid, r in zip(ids, redir)]
    return [PageRef(None, i) for i in range(pdf_pages)]


# ---- editing -------------------------------------------------------------------------------

def _key_between(a: str | None, b: str | None) -> str | None:
    """A lowercase string strictly between a and b (None = open end), never ending in 'a'."""
    a, b = a or "", b
    prefix, i = "", 0
    while i < 64:
        lo = ord(a[i]) - 96 if i < len(a) else 0
        hi = (ord(b[i]) - 96) if b is not None and i < len(b) else 27
        if hi - lo > 1:
            return prefix + chr(96 + max(2, (lo + hi) // 2)) if (lo + hi) // 2 >= 2 or lo >= 1 else None
        if lo == 0 and hi <= 1:
            return None
        prefix += chr(96 + lo) if lo else "a"
        i += 1
        if b is not None and not b.startswith(prefix):
            b = None
    return None


def _ts_max(content) -> int:
    best = 0
    for p in content.get("cPages", {}).get("pages", []):
        for v in p.values():
            if isinstance(v, dict) and isinstance(v.get("timestamp"), str) and ":" in v["timestamp"]:
                try:
                    best = max(best, int(v["timestamp"].split(":")[1]))
                except ValueError:
                    pass
    return best


def insert_page(content: dict, after: int, page_id: str, template: str = "Blank") -> dict:
    """Return a copy of .content with a new blank page after display position ``after``."""
    import copy
    c = copy.deepcopy(content)
    if c.get("cPages", {}).get("pages") is not None:
        pages = [p for p in c["cPages"]["pages"] if not p.get("deleted")]
        pages.sort(key=lambda p: str((p.get("idx") or {}).get("value", "")))
        a = (pages[after].get("idx") or {}).get("value") if 0 <= after < len(pages) else None
        b = (pages[after + 1].get("idx") or {}).get("value") if after + 1 < len(pages) else None
        ts = f"1:{_ts_max(c) + 1}"
        key = _key_between(a, b)
        if key is None:  # no room between neighbours: renumber every page
            for k, p in enumerate(pages):
                p["idx"] = {"timestamp": ts, "value": "b" + "".join(
                    chr(98 + (k >> (4 * d)) % 16) for d in range(3, -1, -1))}
            key = _key_between(pages[after]["idx"]["value"] if after >= 0 else None,
                               pages[after + 1]["idx"]["value"] if after + 1 < len(pages) else None)
        c["cPages"]["pages"].append({"id": page_id, "idx": {"timestamp": ts, "value": key},
                                     "template": {"timestamp": ts, "value": template}})
    else:
        ids = list(c.get("pages") or [])
        ids.insert(after + 1, page_id)
        c["pages"] = ids
        if c.get("redirectionPageMap") is not None:
            c["redirectionPageMap"].insert(after + 1, -1)
    if isinstance(c.get("pageCount"), int):
        c["pageCount"] += 1
    return c
