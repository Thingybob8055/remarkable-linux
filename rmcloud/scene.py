"""Read/write model of a version-6 reMarkable page (".rm" scene file).

Structure learned from pages written by the tablet (see docs/PROTOCOL.md):

  block header   <u32 length><u8 0><u8 min_version><u8 cur_version><u8 type>
  tagged value   varuint (index << 4 | type); type 0xF CRDT id (u8 author, varuint counter),
                 0xC u32-length sub-block, 0x8 8 bytes, 0x4 4 bytes, 0x1 1 byte
  type 1  SceneTree      1 node, 2 (0,0), 3 bool, 4 {1 parent}
  type 2  TreeNode       1 node, 2 LWW label {1 ts, 2 string}, 3 LWW visible {1 ts, 2 bool},
                         7..10 text anchor (id, type, threshold, origin x)
  type 4  SceneGroupItem 1 parent, 2 item, 3 left, 4 right, 5 deleted len, 6 [0x02, id node]
  type 5  SceneLineItem  same header fields, 6 [0x03, tool, color, thickness, start len, points, ts]
  type 7  RootText       1 id, 2 {1 {1 text items}, 2 {1 paragraph styles}}, 3 (x, y), 4 width
  type 8  Tombstone      a deleted item (header fields, deleted len, no value)
  type 9  AuthorIds      varuint n, n * sub-block {varuint 16, uuid, u16 author}

Layers are tree nodes whose parent is the root (0,1); Layer 1 is node (0,11) linked
by group item (0,13). Edits keep every untouched block byte-for-byte; new items use
rmcloud's own author id so CRDT ids never collide with the tablet's.
"""

from __future__ import annotations

import struct
import uuid as uuidlib
from dataclasses import dataclass, field

from .lines import (HEADER_LEN, SCREEN_W, LinesError, Point, Stroke, _Reader)

HEADER6 = b"reMarkable .lines file, version=6          "
ROOT, LAYER1, LAYER1_ITEM, END = (0, 1), (0, 11), (0, 13), (0, 0)
T_TREE, T_NODE, T_GLYPH, T_GROUP, T_LINE, T_TEXT, T_TOMB, T_AUTHORS = 1, 2, 3, 4, 5, 7, 8, 9


# ---- encoding helpers -----------------------------------------------------------------

def varuint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def tag(idx, typ):
    return varuint(idx << 4 | typ)


def e_id(idx, cid):
    return tag(idx, 0xF) + bytes([cid[0]]) + varuint(cid[1])


def e_u32(idx, v):
    return tag(idx, 0x4) + struct.pack("<I", v)


def e_f32(idx, v):
    return tag(idx, 0x4) + struct.pack("<f", v)


def e_f64(idx, v):
    return tag(idx, 0x8) + struct.pack("<d", v)


def e_bool(idx, v):
    return tag(idx, 0x1) + bytes([1 if v else 0])


def e_sub(idx, payload):
    return tag(idx, 0xC) + struct.pack("<I", len(payload)) + payload


def e_str(s: str) -> bytes:
    b = s.encode("utf-8")
    return varuint(len(b)) + bytes([1 if s.isascii() else 0]) + b


def d_str(b: bytes) -> str:
    r = _Reader(b)
    n = r.varuint()
    r.u8()
    return r.take(n).decode("utf-8", "replace")


def _id_of(fields, k):
    return fields[k][0][1] if k in fields else None


def _u32(fields, k, default=0):
    return struct.unpack("<I", fields[k][0][1])[0] if k in fields else default


@dataclass
class Block:
    btype: int
    minv: int
    curv: int
    payload: bytes

    def encode(self) -> bytes:
        return struct.pack("<IBBBB", len(self.payload), 0, self.minv, self.curv, self.btype) + self.payload


@dataclass
class Layer:
    node: tuple
    label: str
    visible: bool
    item: tuple | None = None  # group item linking it under the root
    anchored: bool = False  # stroke group attached to typed text (not a user layer)
    anchor: dict = field(default_factory=dict)


@dataclass
class LineRef:
    block: int  # index in Scene.blocks
    item: tuple
    parent: tuple
    left: tuple
    right: tuple
    stroke: Stroke


@dataclass
class TextItem:
    item: tuple
    left: tuple
    right: tuple
    deleted: int
    value: str | None


@dataclass
class RootText:
    block: int
    items: list[TextItem]
    styles: list[tuple]  # (char id, ts id, style byte)
    x: float  # centred tablet px
    y: float
    width: float
    raw_styles: bytes = b""


class Scene:
    def __init__(self, blocks: list[Block]):
        self.blocks = blocks
        self.reindex()

    # ---- parsing ---------------------------------------------------------------------
    @classmethod
    def parse(cls, data: bytes) -> "Scene":
        if not data.startswith(b"reMarkable .lines file, version=6"):
            raise LinesError("not a v6 scene")
        blocks, off = [], HEADER_LEN
        while off < len(data):
            length, _u, minv, curv, btype = struct.unpack_from("<IBBBB", data, off)
            off += 8
            payload = data[off:off + length]
            if len(payload) != length:
                raise LinesError("truncated block")
            off += length
            blocks.append(Block(btype, minv, curv, payload))
        return cls(blocks)

    def to_bytes(self) -> bytes:
        return HEADER6 + b"".join(b.encode() for b in self.blocks)

    def reindex(self):
        self.authors: dict[int, bytes] = {}
        self.parents: dict[tuple, tuple] = {}
        self.nodes: dict[tuple, Layer] = {}
        self.groups: dict[tuple, tuple] = {}  # node -> group item id
        self.group_items: list[tuple] = []  # (parent, item, left, right, node)
        self.lines: list[LineRef] = []
        self.text: RootText | None = None
        self.max_counter: dict[int, int] = {}
        for i, b in enumerate(self.blocks):
            try:
                self._index_block(i, b)
            except (LinesError, struct.error, IndexError, KeyError):
                continue  # unknown variant: keep it verbatim, just don't model it
        for node, lay in self.nodes.items():
            lay.item = self.groups.get(node)

    def _seen(self, cid):
        if cid and cid != END:
            self.max_counter[cid[0]] = max(self.max_counter.get(cid[0], 0), cid[1])

    def _index_block(self, i, b):
        if b.btype == T_AUTHORS:
            r = _Reader(b.payload)
            for _ in range(r.varuint()):
                r.varuint()
                sub = _Reader(r.take(struct.unpack("<I", r.take(4))[0]))
                n = sub.varuint()
                u = sub.take(n)
                self.authors[struct.unpack("<H", sub.take(2))[0]] = u
            return
        if b.btype == T_TEXT:
            self.text = self._parse_text(i, b.payload)
            return
        f = _Reader(b.payload).tagged()
        if b.btype == T_TREE:
            node = _id_of(f, 1)
            self.parents[node] = _Reader(f[4][0][1]).tagged()[1][0][1] if 4 in f else None
            self._seen(node)
        elif b.btype == T_NODE:
            node = _id_of(f, 1)
            label, visible = "", True
            if 2 in f:
                lw = _Reader(f[2][0][1]).tagged()
                self._seen(_id_of(lw, 1))
                label = d_str(lw[2][0][1]) if 2 in lw else ""
            if 3 in f:
                lw = _Reader(f[3][0][1]).tagged()
                self._seen(_id_of(lw, 1))
                visible = bool(lw[2][0][1][0]) if 2 in lw else True
            anchor = {}
            if 7 in f:
                aid = _Reader(f[7][0][1]).tagged()
                anchor["id"] = _id_of(aid, 2)
            if 10 in f:
                ax = _Reader(f[10][0][1]).tagged()
                anchor["origin_x"] = struct.unpack("<f", ax[2][0][1])[0] if 2 in ax else 0.0
            self.nodes[node] = Layer(node, label, visible, anchored=bool(anchor), anchor=anchor)
            self._seen(node)
        elif b.btype in (T_GROUP, T_LINE, T_TOMB, T_GLYPH):
            parent, item, left, right = (_id_of(f, k) for k in (1, 2, 3, 4))
            for cid in (item, left, right):
                self._seen(cid)
            if b.btype == T_GROUP and 6 in f:
                v = _Reader(f[6][0][1])
                v.u8()
                node = _id_of(v.tagged(), 2)
                self.groups[node] = item
                self.group_items.append((parent, item, left, right, node))
            elif b.btype == T_LINE and 6 in f:
                self.lines.append(LineRef(i, item, parent, left, right, self._parse_line(f[6][0][1], b.curv)))

    @staticmethod
    def _parse_line(value: bytes, curv: int) -> Stroke:
        v = _Reader(value)
        v.u8()
        lf = v.tagged()
        s = Stroke(_u32(lf, 1), _u32(lf, 2),
                   struct.unpack("<d", lf[3][0][1])[0] if 3 in lf else 1.0,
                   argb=_u32(lf, 8, None) if 8 in lf else None)
        pts = lf[5][0][1] if 5 in lf else b""
        if curv >= 2 and len(pts) % 14 == 0:
            for x, y, _sp, w, _d, p in struct.iter_unpack("<ffHHBB", pts):
                s.points.append(Point(x + SCREEN_W / 2, y, w / 4, p / 255))
        elif len(pts) % 24 == 0:
            for x, y, _sp, _d, w, p in struct.iter_unpack("<6f", pts):
                s.points.append(Point(x + SCREEN_W / 2, y, w, p))
        else:
            raise LinesError("bad point data")
        return s

    def _parse_text(self, i, payload) -> RootText:
        f = _Reader(payload).tagged()
        inner = _Reader(f[2][0][1]).tagged()
        seq = _Reader(_Reader(inner[1][0][1]).tagged()[1][0][1])
        items = []
        for _ in range(seq.varuint()):
            seq.varuint()
            it = _Reader(seq.take(struct.unpack("<I", seq.take(4))[0])).tagged()
            ti = TextItem(_id_of(it, 2), _id_of(it, 3), _id_of(it, 4), _u32(it, 5),
                          d_str(it[6][0][1]) if 6 in it else None)
            for cid in (ti.item, ti.left, ti.right):
                self._seen(cid)
            items.append(ti)
        raw_styles = _Reader(inner[2][0][1]).tagged()[1][0][1] if 2 in inner else b"\x00"
        styles = []
        r = _Reader(raw_styles)
        for _ in range(r.varuint()):
            cid = (r.u8(), r.varuint())
            fv = {}
            for _k in range(2):
                t = r.varuint()
                if t & 0xF == 0xF:
                    fv[t >> 4] = (r.u8(), r.varuint())
                else:
                    fv[t >> 4] = r.take(struct.unpack("<I", r.take(4))[0])
            self._seen(fv.get(1))
            styles.append((cid, fv.get(1), fv.get(2, b"\x11\x01")[-1]))
        x, y = struct.unpack("<dd", f[3][0][1])
        width = struct.unpack("<f", f[4][0][1])[0]
        return RootText(i, items, styles, x, y, width, raw_styles)

    # ---- queries ------------------------------------------------------------------------
    def layers(self) -> list[Layer]:
        """User layers (children of the root), in display order."""
        kids = [g for g in self.group_items if g[0] == ROOT]
        order = _crdt_order([(g[1], g[2], g[3]) for g in kids])
        by_item = {g[1]: g[4] for g in kids}
        out = [self.nodes[by_item[it]] for it in order if by_item.get(it) in self.nodes]
        return out or ([self.nodes[LAYER1]] if LAYER1 in self.nodes else [])

    def layer_of(self, node) -> tuple:
        """The user layer a tree node belongs to (walking up through anchored groups)."""
        seen = set()
        while node in self.parents and self.parents[node] not in (ROOT, None) and node not in seen:
            seen.add(node)
            node = self.parents[node]
        return node

    def text_chars(self) -> list[tuple[tuple, str]]:
        """Live characters in order: [(char id, ch)]; multi-char items get ids (a, n), (a, n+1)…"""
        if not self.text:
            return []
        order = _crdt_order([(t.item, t.left, t.right) for t in self.text.items])
        by = {t.item: t for t in self.text.items}
        out = []
        for it in order:
            t = by[it]
            if t.value and not t.deleted:
                for k, ch in enumerate(t.value):
                    out.append(((it[0], it[1] + k), ch))
        return out

    def plain_text(self) -> str:
        return "".join(ch for _, ch in self.text_chars())

    # ---- id allocation ---------------------------------------------------------------------
    def author(self, author_uuid: bytes) -> int:
        for k, u in self.authors.items():
            if u == author_uuid:
                return k
        k = max(self.authors, default=0) + 1
        self.authors[k] = author_uuid
        payload = varuint(len(self.authors)) + b"".join(
            e_sub(0, varuint(16) + u + struct.pack("<H", a)) for a, u in sorted(self.authors.items()))
        blk = Block(T_AUTHORS, 1, 1, payload)
        idx = next((i for i, b in enumerate(self.blocks) if b.btype == T_AUTHORS), None)
        if idx is None:
            self.blocks.insert(0, blk)
            self.reindex()
        else:
            self.blocks[idx] = blk
        return k

    def new_id(self, author: int) -> tuple:
        n = self.max_counter.get(author, 0) + 1
        self.max_counter[author] = n
        return (author, n)

    # ---- edits ----------------------------------------------------------------------------
    def _last_child(self, parent) -> tuple:
        kids = [(lr.item, lr.left, lr.right) for lr in self.lines if lr.parent == parent]
        kids += [(g[1], g[2], g[3]) for g in self.group_items if g[0] == parent]
        order = _crdt_order(kids)
        return order[-1] if order else END

    def add_stroke(self, author: int, layer: tuple, s: Stroke) -> tuple:
        item = self.new_id(author)
        left = self._last_child(layer)
        payload = (e_id(1, layer) + e_id(2, item) + e_id(3, left) + e_id(4, END) + e_u32(5, 0)
                   + e_sub(6, self._line_value(author, s)))
        self.blocks.append(Block(T_LINE, 2, 2, payload))
        self.lines.append(LineRef(len(self.blocks) - 1, item, layer, left, END, s))
        return item

    def _line_value(self, author, s: Stroke) -> bytes:
        pts = b"".join(struct.pack("<ffHHBB", p.x - SCREEN_W / 2, p.y, 0,
                                   max(0, min(65535, int(round(p.width * 4)))), 0,
                                   max(0, min(255, int(round(p.pressure * 255))))) for p in s.points)
        v = (bytes([3]) + e_u32(1, s.tool) + e_u32(2, s.color) + e_f64(3, s.thickness or 1.0)
             + e_f32(4, 0.0) + e_sub(5, pts) + e_id(6, self.new_id(author)))
        if s.argb is not None:
            v += e_u32(8, s.argb)
        return v

    def replace_stroke(self, author: int, item: tuple, s: Stroke):
        lr = next(lr for lr in self.lines if lr.item == item)
        payload = (e_id(1, lr.parent) + e_id(2, lr.item) + e_id(3, lr.left) + e_id(4, lr.right)
                   + e_u32(5, 0) + e_sub(6, self._line_value(author, s)))
        self.blocks[lr.block] = Block(T_LINE, 2, 2, payload)
        lr.stroke = s

    def delete_stroke(self, item: tuple):
        """Replace the line block by a tombstone, as the tablet does."""
        lr = next(lr for lr in self.lines if lr.item == item)
        payload = (e_id(1, lr.parent) + e_id(2, lr.item) + e_id(3, lr.left) + e_id(4, lr.right)
                   + e_u32(5, 1))
        self.blocks[lr.block] = Block(T_TOMB, 1, 1, payload)
        self.lines.remove(lr)

    def add_layer(self, author: int, label: str) -> tuple:
        node = self.new_id(author)
        item = self.new_id(author)
        roots = [(g[1], g[2], g[3]) for g in self.group_items if g[0] == ROOT]
        order = _crdt_order(roots)
        left = order[-1] if order else END
        self.blocks.append(Block(T_TREE, 1, 1, e_id(1, node) + e_id(2, END) + e_bool(3, True)
                                 + e_sub(4, e_id(1, ROOT))))
        self.blocks.append(Block(T_NODE, 1, 1, self._node_payload(author, node, label, True)))
        self.blocks.append(Block(T_GROUP, 1, 1, e_id(1, ROOT) + e_id(2, item) + e_id(3, left)
                                 + e_id(4, END) + e_u32(5, 0) + e_sub(6, bytes([2]) + e_id(2, node))))
        self.reindex()
        return node

    def _node_payload(self, author, node, label, visible) -> bytes:
        return (e_id(1, node) + e_sub(2, e_id(1, self.new_id(author)) + e_sub(2, e_str(label)))
                + e_sub(3, e_id(1, self.new_id(author)) + e_bool(2, visible)))

    def update_layer(self, author: int, node: tuple, label=None, visible=None):
        lay = self.nodes[node]
        label = lay.label if label is None else label
        visible = lay.visible if visible is None else visible
        for i, b in enumerate(self.blocks):
            if b.btype == T_NODE and _id_of(_Reader(b.payload).tagged(), 1) == node:
                f = _Reader(b.payload).tagged()
                extra = b"".join(_reencode(k, f[k]) for k in sorted(f) if k > 3)  # keep anchors
                self.blocks[i] = Block(T_NODE, b.minv, b.curv,
                                       self._node_payload(author, node, label, visible) + extra)
        lay.label, lay.visible = label, visible

    def set_text(self, author: int, new: str, x=-468.0, y=234.0, width=936.0):
        """Edit the page's typed text: tombstone the changed span and insert the replacement.

        Items straddling the span are tombstoned and their surviving parts re-inserted, so the
        result is one chain [kept-before][inserted][kept-after] between the nearest live items.
        """
        chars = self.text_chars()
        old = "".join(ch for _, ch in chars)
        if old == new and self.text is not None:
            return
        items = list(self.text.items) if self.text else []
        styles_raw = self.text.raw_styles if self.text else b"\x00"
        if self.text:
            x, y, width = self.text.x, self.text.y, self.text.width
        p = 0
        while p < min(len(old), len(new)) and old[p] == new[p]:
            p += 1
        q = 0
        while q < min(len(old), len(new)) - p and old[len(old) - 1 - q] == new[len(new) - 1 - q]:
            q += 1
        lo, hi = p, len(chars) - q  # doomed char positions [lo, hi)
        owner = {}  # char id -> item
        for t in items:
            if t.value and not t.deleted:
                for k in range(len(t.value)):
                    owner[(t.item[0], t.item[1] + k)] = t
        pos = {cid: k for k, (cid, _) in enumerate(chars)}

        def span(t):  # positions of t's live characters
            return [pos[(t.item[0], t.item[1] + k)] for k in range(len(t.value))]
        touched = []  # items to split or remove, in text order
        if lo > 0 and span(owner[chars[lo - 1][0]])[-1] >= lo:  # item straddles the edit start
            touched.append(owner[chars[lo - 1][0]])
        for cid, _ in chars[lo:hi]:
            if owner[cid] not in touched:
                touched.append(owner[cid])
        if hi < len(chars) and span(owner[chars[hi][0]])[0] < hi and owner[chars[hi][0]] not in touched:
            touched.append(owner[chars[hi][0]])  # item straddles the edit end
        left_anchor = owner[chars[lo - 1][0]].item if lo > 0 else END
        right_anchor = owner[chars[hi][0]].item if hi < len(chars) else END
        if not chars and items:  # only tombstones left: append after the last of them
            full = _crdt_order([(t.item, t.left, t.right) for t in items])
            left_anchor = full[-1]
        before = after = ""
        if touched:
            first, last = touched[0], touched[-1]
            before = "".join(ch for k, ch in zip(span(first), first.value) if k < lo)
            after = "".join(ch for k, ch in zip(span(last), last.value) if k >= hi)
            # Anchor on the items adjacent to the replaced span in the full CRDT order
            # (tombstones included): the tablet links text mostly by right pointers, so an
            # item's own left pointer is often just the start marker.
            full = _crdt_order([(t.item, t.left, t.right) for t in items])
            at = {it: k for k, it in enumerate(full)}
            left_anchor = full[at[first.item] - 1] if at[first.item] > 0 else END
            right_anchor = full[at[last.item] + 1] if at[last.item] + 1 < len(full) else END
        def build(touched_items, l_anchor, r_anchor, pieces):
            gone = {t.item for t in touched_items}
            out = [TextItem(t.item, t.left, t.right, len(t.value), None) if t.item in gone else t
                   for t in items]
            saved = dict(self.max_counter)
            prev = l_anchor
            for piece in pieces:
                if not piece:
                    continue
                nid = self.new_id(author)
                self.max_counter[author] = nid[1] + len(piece) - 1  # one id per character
                out.append(TextItem(nid, prev, r_anchor, 0, piece))
                prev = nid
            ok = all(_visible(out, r) == new for r in RULES)
            if not ok:
                self.max_counter = saved
            return out if ok else None

        out = build(touched, left_anchor, right_anchor, (before, new[p:len(new) - q], after))
        if out is None:
            # The neighbourhood holds items whose order only a tie-break decides. Widen the
            # replaced run until it is bounded by items every rule agrees on, then re-insert
            # that whole run as one chain (pointers on both sides pin it in place).
            live = [owner[cid] for cid, _ in chars]
            uniq = []
            for t in live:
                if not uniq or uniq[-1] is not t:
                    uniq.append(t)
            full = _crdt_order([(t.item, t.left, t.right) for t in items])
            at = {it: k for k, it in enumerate(full)}
            first_k = next((k for k, t in enumerate(uniq) if t in touched or span(t)[-1] >= lo), len(uniq))
            last_k = max((k for k, t in enumerate(uniq) if t in touched or span(t)[0] < hi), default=first_k - 1)
            for widen in range(len(uniq) + 1):
                a_k, b_k = max(0, first_k - widen), min(len(uniq) - 1, last_k + widen)
                run = uniq[a_k:b_k + 1] if uniq else []
                lo2 = span(run[0])[0] if run else lo
                hi2 = span(run[-1])[-1] + 1 if run else hi
                hi2_new = hi2 - (len(old) - len(new))
                l_anc = full[at[run[0].item] - 1] if run and at[run[0].item] > 0 else END
                r_anc = full[at[run[-1].item] + 1] if run and at[run[-1].item] + 1 < len(full) else END
                out = build(run, l_anc, r_anc, (new[lo2:hi2_new],))
                if out is not None:
                    break
            if out is None:  # last resort: one item holding the whole text
                out = build(uniq, END, END, (new,))
        seq = varuint(len(out)) + b"".join(
            e_sub(0, e_id(2, t.item) + e_id(3, t.left) + e_id(4, t.right) + e_u32(5, t.deleted)
                  + (e_sub(6, e_str(t.value)) if t.value is not None and not t.deleted else b""))
            for t in out)
        payload = (e_id(1, END) + e_sub(2, e_sub(1, e_sub(1, seq)) + e_sub(2, e_sub(1, styles_raw)))
                   + e_sub(3, struct.pack("<dd", x, y)) + e_f32(4, width))
        blk = Block(T_TEXT, 1, 1, payload)
        if self.text is None:
            pos = next((i for i, b in enumerate(self.blocks) if b.btype in (T_TREE, T_NODE)),
                       len(self.blocks))
            self.blocks.insert(pos, blk)
        else:
            self.blocks[self.text.block] = blk
        self.reindex()

    # ---- construction -------------------------------------------------------------------------
    @classmethod
    def blank(cls, author_uuid: bytes) -> "Scene":
        """A new empty page with Layer 1, mirroring the block set the tablet writes."""
        sc = cls([
            Block(0, 1, 1, e_id(1, (1, 1)) + e_bool(2, True) + e_bool(3, False)),  # migration info
            Block(10, 0, 1, e_u32(1, 0) + e_u32(2, 0) + e_u32(3, 0) + e_u32(4, 0) + e_u32(5, 0)),
            Block(T_TREE, 1, 1, e_id(1, LAYER1) + e_id(2, END) + e_bool(3, True) + e_sub(4, e_id(1, ROOT))),
            Block(T_NODE, 1, 1, e_id(1, ROOT) + e_sub(2, e_id(1, END) + e_sub(2, e_str("")))
                  + e_sub(3, e_id(1, END) + e_bool(2, True))),
            Block(T_NODE, 1, 1, e_id(1, LAYER1) + e_sub(2, e_id(1, (0, 12)) + e_sub(2, e_str("Layer 1")))
                  + e_sub(3, e_id(1, END) + e_bool(2, True))),
            Block(T_GROUP, 1, 1, e_id(1, ROOT) + e_id(2, LAYER1_ITEM) + e_id(3, END) + e_id(4, END)
                  + e_u32(5, 0) + e_sub(6, bytes([2]) + e_id(2, LAYER1))),
        ])
        sc.author(author_uuid)
        return sc

    @classmethod
    def from_strokes(cls, author_uuid: bytes, strokes: list[Stroke]) -> "Scene":
        """Upgrade a v5 page: same strokes on Layer 1 of a fresh v6 scene."""
        sc = cls.blank(author_uuid)
        a = sc.author(author_uuid)
        for s in strokes:
            sc.add_stroke(a, LAYER1, s)
        return sc


def _reencode(k, vals) -> bytes:
    out = b""
    for typ, val in vals:
        if typ == 0xF:
            out += e_id(k, val)
        elif typ == 0xC:
            out += e_sub(k, val)
        else:
            out += tag(k, typ) + val
    return out


def _crdt_order(items: list[tuple], rule: str = "min") -> list[tuple]:
    """Linearise a CRDT sequence of (id, left, right): each item after left, before right.

    Pointers to absent ids are ignored. Where the pointers leave the order open, ``rule``
    breaks ties: "min"/"max" id first, or "layered" (all ready items per round, sorted).
    The tablet's exact rule is unknown, so edits are checked against every rule.
    """
    import heapq
    ids = {i for i, _, _ in items}
    after: dict[tuple, list] = {}
    indeg = {i: 0 for i in ids}
    for i, left, right in items:
        if left in ids:
            after.setdefault(left, []).append(i)
            indeg[i] += 1
        if right in ids:
            after.setdefault(i, []).append(right)
            indeg[right] += 1
    out = []
    if rule == "layered":
        ready = sorted(i for i in ids if indeg[i] == 0)
        while ready:
            out += ready
            nxt = []
            for i in ready:
                for j in after.get(i, []):
                    indeg[j] -= 1
                    if indeg[j] == 0:
                        nxt.append(j)
            ready = sorted(nxt)
    else:
        key = (lambda i: i) if rule == "min" else (lambda i: (-i[0], -i[1]))
        ready = [(key(i), i) for i in ids if indeg[i] == 0]
        heapq.heapify(ready)
        while ready:
            _, i = heapq.heappop(ready)
            out.append(i)
            for j in after.get(i, []):
                indeg[j] -= 1
                if indeg[j] == 0:
                    heapq.heappush(ready, (key(j), j))
    if len(out) < len(ids):  # cycle (shouldn't happen): append the rest in id order
        out += sorted(ids - set(out))
    return out


RULES = ("min", "max", "layered")


def _visible(items, rule) -> str:
    by = {t.item: t for t in items}
    return "".join(by[i].value for i in _crdt_order([(t.item, t.left, t.right) for t in items], rule)
                   if by[i].value and not by[i].deleted)


def author_uuid_from_config(cfg) -> bytes:
    u = cfg["author_uuid"]
    if not u:
        u = str(uuidlib.uuid4())
        cfg["author_uuid"] = u
        cfg.save()
    return uuidlib.UUID(u).bytes
