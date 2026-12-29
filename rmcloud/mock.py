"""In-process mock of the reMarkable sync API, for tests and ``rmcloud-gui --demo``."""

from __future__ import annotations

import base64
import hashlib
import json
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import schema
from .crc32c import crc32c



def tiny_pdf(title: str, pages: int = 3) -> bytes:
    """A small, valid multi-page PDF (Helvetica text + ruled lines) for the demo library."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None,
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for i in range(pages):
        lines = [f"BT /F1 28 Tf 72 740 Td ({title}) Tj ET",
                 f"BT /F1 12 Tf 72 712 Td (Page {i + 1} of {pages} - rmcloud demo document) Tj ET",
                 "0.85 0.39 0.23 RG 3 w 72 700 m 300 700 l S", "0.8 0.8 0.8 RG 1 w"]
        for k in range(28):
            y = 670 - k * 22
            lines.append(f"72 {y} m {540 - (k % 4) * 60} {y} l S")
        stream = "\n".join(lines)
        objs.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                    f"/Resources << /Font << /F1 3 0 R >> >> /Contents {len(objs)} 0 R >>")
        kids.append(f"{len(objs)} 0 R")
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {pages} >>"
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for n, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{o:010d} 00000 n \n" for o in offsets).encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def rm_v5(strokes) -> bytes:
    """Encode strokes as a version-5 .lines file. strokes: [(tool, color, width, [(x, y), ...])]."""
    out = bytearray(b"reMarkable .lines file, version=5          ")
    out += struct.pack("<II", 1, len(strokes))
    for tool, color, width, pts in strokes:
        out += struct.pack("<IIIfII", tool, color, 0, 2.0, 0, len(pts))
        for x, y in pts:
            out += struct.pack("<6f", x, y, 0.0, 0.0, width, 0.8)
    return bytes(out)


def _wave(x0, y0, length, amp, step=12, period=90):
    import math
    return [(x0 + t, y0 + amp * math.sin(t / period * 2 * math.pi)) for t in range(0, length, step)]


def _demo_ink():
    import math
    spiral = [(702 + r * math.cos(r / 18), 900 + r * math.sin(r / 18)) for r in range(4, 330, 3)]
    sketch = [(17, 0, 3.0, spiral), (15, 6, 2.5, _wave(160, 300, 1080, 60)),
              (15, 7, 2.5, _wave(160, 1500, 1080, 40, period=140))]
    notes = [(15, 0, 2.2, _wave(150, 220 + k * 70, 900 - k * 60, 6, period=40)) for k in range(9)]
    # A letter page (612x792 pt) annotated on the tablet (v5 maps page height to 1872 px):
    # highlight the title, underline the subtitle, and a margin note.
    s = 1872 / 792
    x0 = (1404 - 612 * s) / 2
    px = lambda x, y: (x0 + x * s, (792 - y) * s)  # PDF user space -> tablet px
    hl = [px(72, 750), px(300, 750)]
    ul = [px(72, 707), px(380, 707)]
    margin = [(x, y) for x, y in _wave(px(470, 0)[0], px(0, 600)[1], 140, 10, period=35)]
    annot = [(18, 3, 30.0, hl), (15, 7, 3.0, ul), (15, 6, 2.0, margin)]
    return rm_v5(sketch), rm_v5(notes), rm_v5(annot)


SKETCH_RM, NOTES_RM, ANNOT_RM = _demo_ink()


def _id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


_DAY = 86_400_000
_NOW = int(time.time() * 1000)
DEMO_ITEMS = [
    (_id(1), {"visibleName": "Work", "type": "CollectionType", "parent": ""}, {}),
    (_id(2), {"visibleName": "Reading", "type": "CollectionType", "parent": ""}, {}),
    (_id(3), {"visibleName": "Quarterly plan", "type": "DocumentType", "parent": _id(1),
              "lastModified": str(_NOW - 2 * _DAY)}, {"pdf": tiny_pdf("Quarterly plan", 6)}),
    (_id(4), {"visibleName": "Meeting notes", "type": "DocumentType", "parent": _id(1),
              "lastModified": str(_NOW - 3600_000)}, {"notebook": None, "pages": [("p-notes-1", NOTES_RM)], "pagedata": b"P US College\n"}),
    (_id(5), {"visibleName": "Field guide", "type": "DocumentType", "parent": _id(2),
              "lastModified": str(_NOW - 9 * _DAY)}, {"epub": b"PK demo epub"}),
    (_id(6), {"visibleName": "Sketchbook", "type": "DocumentType", "parent": "",
              "lastModified": str(_NOW - 600_000), "pinned": True},
     {"notebook": None, "pages": [("p-sketch-1", SKETCH_RM), ("p-sketch-2", NOTES_RM)],
      "pagedata": b"P Dots S\nP Grid small\n"}),
    (_id(7), {"visibleName": "Paper draft", "type": "DocumentType", "parent": "",
              "lastModified": str(_NOW - 30 * _DAY)}, {"pdf": tiny_pdf("Paper draft", 12), "pages": [("p-draft-1", ANNOT_RM)]}),
    (_id(8), {"visibleName": "Old scan", "type": "DocumentType", "parent": "trash",
              "lastModified": str(_NOW - 60 * _DAY)}, {"pdf": tiny_pdf("Old scan", 2)}),
]


class MockCloud:
    def __init__(self, mode: str, version: int):
        self.blobs: dict[str, bytes] = {}
        self.root: dict | None = None
        self.mode, self.version = mode, version
        self.lock = threading.Lock()
        self.bad_checksums = 0

    def seed(self, demo: bool = False):
        """A library with one folder and one PDF inside it, as a tablet would write it."""
        def put(data):
            h = hashlib.sha256(data).hexdigest()
            self.blobs[h] = data
            return h
        root = schema.Index(self.version)
        items = DEMO_ITEMS if demo else [
            ("f0000000-0000-0000-0000-000000000001",
             {"visibleName": "Papers", "type": "CollectionType", "parent": ""}, {}),
            ("d0000000-0000-0000-0000-000000000002",
             {"visibleName": "Seed", "type": "DocumentType",
              "parent": "f0000000-0000-0000-0000-000000000001"}, {"pdf": b"%PDF-1.4 seed"}),
        ]
        for doc_id, meta, extra in items:
            meta = dict(meta, lastModified=meta.get("lastModified", str(int(time.time() * 1000))))
            idx = schema.Index(self.version, own_path=doc_id)
            extra = dict(extra)
            pages = extra.pop("pages", [])
            pagedata = extra.pop("pagedata", None)
            content = {"fileType": next(iter(extra))} if extra else {}
            if pages:
                content["pages"] = [pid for pid, _ in pages]
                if content["fileType"] == "pdf":  # like the tablet: list every PDF page
                    n_pdf = extra["pdf"].count(b"/Type /Page ")
                    ids = [pid for pid, _ in pages] + [f"{doc_id[-4:]}-p{i}" for i in range(len(pages), n_pdf)]
                    content["pages"] = ids
                    content["redirectionPageMap"] = list(range(n_pdf))
            files = {f"{doc_id}.metadata": json.dumps(meta).encode(),
                     f"{doc_id}.content": json.dumps(content).encode()}
            files.update({f"{doc_id}.{k}": v for k, v in extra.items() if v is not None})
            files.update({f"{doc_id}/{pid}.rm": data for pid, data in pages})
            if pagedata:
                files[f"{doc_id}.pagedata"] = pagedata
            for name, data in files.items():
                idx.put(schema.Entry(put(data), "0", name, 0, len(data)))
            raw = idx.serialize()
            h = schema.index_hash(idx, self.mode, raw)
            self.blobs[h] = raw
            root.put(schema.Entry(h, "80000000", doc_id, len(idx.entries), idx.total_size))
        raw = root.serialize()
        h = schema.index_hash(root, self.mode, raw)
        self.blobs[h] = raw
        self.root = {"hash": h, "generation": 1, "schemaVersion": self.version}


def _fake_jiix(req: dict) -> dict:
    """Stand-in for the recognizer: one 'word' per stroke cluster, with real bounding boxes."""
    strokes = req["strokeGroups"][0]["strokes"]
    rows: dict[int, list] = {}
    for st in strokes:
        y = sum(st["y"]) / len(st["y"])
        rows.setdefault(int(y // 700), []).append(st)
    vocab = ["meeting", "notes", "agenda", "review", "ideas", "draft", "plan", "sketch"]
    words, k = [], 0
    for _, sts in sorted(rows.items()):
        xs = [x for st in sts for x in st["x"]]
        ys = [y for st in sts for y in st["y"]]
        mm = 25.4 / 2280
        words.append({"label": vocab[k % len(vocab)], "bounding-box": {
            "x": min(xs) * mm, "y": min(ys) * mm,
            "width": (max(xs) - min(xs)) * mm, "height": (max(ys) - min(ys)) * mm}})
        words.append({"label": "\n"})
        k += 1
    label = " ".join(w["label"] for w in words if w["label"].strip())
    return {"type": "Raw Content", "elements": [{"type": "Text", "label": label, "words": words}]}


def make_handler(cloud: MockCloud):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body=b"", ctype="application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def _authed(self):
            if self.headers.get("Authorization") != "Bearer USER":
                self._send(401)
                return False
            return True

        def do_POST(self):
            body = self._body()
            if self.path == "/convert/v1/handwriting":
                if not self._authed():
                    return
                return self._send(200, json.dumps(_fake_jiix(json.loads(body))).encode())
            if self.path == "/token/json/2/device/new":
                req = json.loads(body)
                ok = req.get("code") == "abcdefgh" and req.get("deviceID") and req.get("deviceDesc")
                return self._send(200 if ok else 400, b"DEVICE" if ok else b"bad", "text/plain")
            if self.path == "/token/json/2/user/new":
                ok = self.headers.get("Authorization") == "Bearer DEVICE"
                return self._send(200 if ok else 401, b"USER" if ok else b"", "text/plain")
            self._send(404)

        def do_GET(self):
            if not self._authed():
                return
            if self.path == "/sync/v4/root":
                if cloud.root is None:
                    return self._send(404)
                return self._send(200, json.dumps(cloud.root).encode())
            if self.path.startswith("/sync/v3/files/"):
                if not self.headers.get("rm-filename"):  # mirrors the real server
                    return self._send(400, b'{"message":"unexpected \'rm-filename\' http header"}')
                h = self.path.rsplit("/", 1)[1]
                if h in cloud.blobs:
                    return self._send(200, cloud.blobs[h], "application/octet-stream")
            self._send(404)

        def do_PUT(self):
            if not self._authed():
                return
            body = self._body()
            if self.path.startswith("/sync/v3/files/"):
                h = self.path.rsplit("/", 1)[1]
                expected = "crc32c=" + base64.b64encode(struct.pack(">I", crc32c(body))).decode()
                if self.headers.get("x-goog-hash") != expected or not self.headers.get("rm-filename"):
                    cloud.bad_checksums += 1
                    return self._send(400, b'{"message":"invalid checksum"}')
                cloud.blobs[h] = body
                return self._send(200)
            if self.path == "/sync/v3/root":
                req = json.loads(body)
                with cloud.lock:
                    cur = cloud.root["generation"] if cloud.root else 0
                    if req["generation"] != cur:
                        return self._send(412, b'{"message":"generation mismatch"}')
                    if req["hash"] not in cloud.blobs:
                        return self._send(400, b'{"message":"missing root blob"}')
                    cloud.root = {"hash": req["hash"], "generation": cur + 1,
                                  "schemaVersion": cloud.version}
                return self._send(200, json.dumps(cloud.root).encode())
            self._send(404)
    return H


def serve(mode: str = "content-sha256", version: int = 4, seed: bool = True, demo: bool = False):
    """Start the mock on 127.0.0.1; returns (server, base_url, cloud)."""
    cloud = MockCloud(mode, version)
    if seed:
        cloud.seed(demo=demo)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cloud))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}", cloud
