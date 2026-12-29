"""End-to-end test of rmcloud against an in-process mock of the sync API."""

import base64
import hashlib
import json
import os
import struct
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rmcloud import schema  # noqa: E402
from rmcloud.mock import MockCloud, make_handler  # noqa: E402


class FlowTest(unittest.TestCase):
    def run_flow(self, mode, version, seed=True):
        cloud = MockCloud(mode, version)
        if seed:
            cloud.seed()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cloud))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        tmp = tempfile.mkdtemp()
        env = {"RMCLOUD_AUTH_URL": url, "RMCLOUD_SYNC_URL": url,
               "RMCLOUD_CONFIG_DIR": tmp + "/cfg", "RMCLOUD_CACHE_DIR": tmp + "/cache"}
        if not seed:
            env["RMCLOUD_HASH_MODE"] = mode
            env["RMCLOUD_NEW_SCHEMA"] = str(version)
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        try:
            import importlib
            import rmcloud.client as client
            importlib.reload(client)
            c = client.Cloud(client.Config())
            c.auth.register("abcdefgh")
            if seed:
                _, _, nodes = c.load()
                self.assertEqual(c.hash_mode, mode)  # detected from server data
                self.assertEqual(c.path_of(c.resolve("/Papers/Seed", nodes), nodes), "/Papers/Seed")
            pdf = Path(tmp) / "Hello.pdf"
            pdf.write_bytes(b"%PDF-1.4 hello world")
            c.mkdir("/Inbox")
            c.upload(pdf, "/Inbox")
            c.rename("/Inbox/Hello", "Hello2")
            c.mkdir("/Archive")
            c.move("/Inbox/Hello2", "/Archive")
            _, root_idx, nodes = c.load()
            n = c.resolve("/Archive/Hello2", nodes)
            self.assertIsNotNone(n)
            self.assertEqual(n.file_type, "pdf")
            self.assertEqual(c.get_blob(n.index.get(f"{n.id}.pdf").hash, f"{n.id}.pdf"), pdf.read_bytes())
            c.trash("/Archive/Hello2")
            _, _, nodes = c.load()
            self.assertEqual(c.path_of(nodes[n.id], nodes), "/.trash/Hello2")
            self.assertEqual(cloud.bad_checksums, 0)
            # every index the client wrote must hash correctly under the server's scheme
            for h, data in cloud.blobs.items():
                try:
                    idx = schema.parse(data)
                except (schema.SchemaError, UnicodeDecodeError):
                    continue
                self.assertEqual(schema.index_hash(idx, mode, data), h)
                self.assertEqual(idx.version, version)
            # edit a document (new .rm page + content) and revert it
            from rmcloud import scene as sc_mod
            _, _, nodes = c.load()
            doc = c.resolve("/Archive", nodes) or next(iter(nodes.values()))
            orig_hash = doc.entry.hash
            page = sc_mod.Scene.blank(b"\x01" * 16)
            page.set_text(page.author(b"\x01" * 16), "edited")
            c.save_document(doc, {f"{doc.id}/p1.rm": page.to_bytes(),
                                  f"{doc.id}.content": b'{"pages": ["p1"]}'})
            _, _, nodes = c.load()
            edited = nodes[doc.id]
            self.assertIsNotNone(edited.index.get(f"{doc.id}/p1.rm"))
            self.assertTrue(c.can_revert(doc.id))
            c.revert_document(doc.id)
            _, _, nodes = c.load()
            self.assertEqual(nodes[doc.id].entry.hash, orig_hash)
            self.assertIsNone(nodes[doc.id].index.get(f"{doc.id}/p1.rm"))
            self.assertFalse(c.can_revert(doc.id))
            # conflict handling: bump the generation behind the client's back
            real_get = c.get_root
            def racy():
                r = real_get()
                cloud.root["generation"] += 1 if not getattr(racy, "done", False) else 0
                racy.done = True
                return r
            c.get_root = racy
            c.mkdir("/Raced")
            c.get_root = real_get
            _, _, nodes = c.load()
            self.assertIsNotNone(c.resolve("/Raced", nodes))
        finally:
            srv.shutdown()
            srv.server_close()
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_v3_hash_of_hashes(self):
        self.run_flow("hash-of-hashes", 3)

    def test_v4_content_sha(self):
        self.run_flow("content-sha256", 4)

    def test_new_account(self):
        self.run_flow("content-sha256", 4, seed=False)

    def test_unverified_mode_refuses_writes(self):
        from rmcloud import client
        c = client.Cloud.__new__(client.Cloud)
        c.hash_mode = None
        os.environ.pop("RMCLOUD_HASH_MODE", None)
        with self.assertRaises(client.CloudError):
            c._require_hash_mode()


class SchemaTest(unittest.TestCase):
    def test_roundtrip_v4(self):
        raw = (b"4\n0:.:2:30\n" + b"a" * 64 + b":0:x.content:0:10\n" + b"b" * 64
               + b":0:x.metadata:0:20\n")
        idx = schema.parse(raw)
        self.assertEqual(idx.serialize(), raw)

    def test_v4_doc_preamble_uuid(self):
        raw = (b"4\n0:d0000000-0000-0000-0000-000000000002:1:5\n" + b"c" * 64
               + b":0:d0000000-0000-0000-0000-000000000002.pdf:0:5\n")
        idx = schema.parse(raw)
        self.assertEqual(idx.own_path, "d0000000-0000-0000-0000-000000000002")
        self.assertEqual(idx.serialize(), raw)

    def test_put_keeps_stored_order(self):
        idx = schema.Index(3, [schema.Entry("a" * 64, "0", "z", 0, 1),
                               schema.Entry("b" * 64, "0", "a", 0, 1)])
        idx.put(schema.Entry("c" * 64, "0", "z", 0, 2))
        self.assertEqual([e.path for e in idx.entries], ["z", "a"])

    def test_rejects_bad_line(self):
        with self.assertRaises(schema.SchemaError):
            schema.parse(b"3\nabc:0:x\n")


if __name__ == "__main__":
    unittest.main()
