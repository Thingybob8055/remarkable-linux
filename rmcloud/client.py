"""Native client for the reMarkable cloud hash-tree sync protocol.

Endpoints, headers and the auth sequence were recovered from the official
desktop app (reMarkable.exe 3.29.0.1804); see docs/PROTOCOL.md for evidence.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from . import schema
from .crc32c import goog_hash_header

DISCOVERY_HOST = os.environ.get("RMCLOUD_DISCOVERY", "https://internal.cloud.remarkable.com")
USER_AGENT = "rmcloud/0.1"
LOAD_WORKERS = int(os.environ.get("RMCLOUD_WORKERS", "16"))
_CFG_LOCK = threading.RLock()
# XDG base directories (inside a Flatpak these point into ~/.var/app/io.github.rmcloud/)
_XDG_CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
_XDG_CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
CONFIG_DIR = Path(os.environ.get("RMCLOUD_CONFIG_DIR", _XDG_CONFIG / "rmcloud"))
CACHE_DIR = Path(os.environ.get("RMCLOUD_CACHE_DIR", _XDG_CACHE / "rmcloud"))


class CloudError(RuntimeError):
    def __init__(self, msg: str, status: int | None = None, body: bytes = b""):
        super().__init__(msg)
        self.status = status
        self.body = body


class Conflict(CloudError):
    """Root upload rejected because the server generation moved on."""


# --- HTTP --------------------------------------------------------------------

RETRY_STATUS = {429, 500, 502, 503, 504}


def _request(method: str, url: str, data: bytes | None = None, headers: dict | None = None,
             timeout: int = 30, attempts: int = 4) -> tuple[int, dict, bytes]:
    """HTTP with retries for timeouts, connection errors, 429 and 5xx (exponential backoff)."""
    hdrs = {"User-Agent": USER_AGENT}
    hdrs.update(headers or {})
    for attempt in range(attempts):
        last = attempt == attempts - 1
        req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            if e.code not in RETRY_STATUS or last:
                return e.code, dict(e.headers), e.read()
            wait = float(e.headers.get("retry-after") or 2 ** attempt)
        except (TimeoutError, urllib.error.URLError, ConnectionError, OSError) as e:
            if last:
                raise CloudError(f"{method} {url.split('?')[0]}: {e}") from e
            wait = 2 ** attempt
        time.sleep(min(wait, 30))
    raise AssertionError("unreachable")


def _jwt_claims(token: str) -> dict:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


# --- configuration -------------------------------------------------------------

class Config:
    def __init__(self, path: Path | None = None):
        self.path = path or CONFIG_DIR / "config.json"
        self.data: dict = {}
        if self.path.exists():
            self.data = json.loads(self.path.read_text())

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.data, f, indent=2)
        os.replace(tmp, self.path)

    def __getitem__(self, k):
        return self.data.get(k)

    def __setitem__(self, k, v):
        self.data[k] = v


# --- auth ------------------------------------------------------------------------

class Auth:
    """Device/user token handling (``/token/json/2/{device,user}/new``)."""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def discover(self) -> dict:
        status, _, body = _request("GET", f"{DISCOVERY_HOST}/discovery/v1/endpoints")
        if status != 200:
            raise CloudError(f"discovery failed: HTTP {status}", status, body)
        return json.loads(body)

    def auth_base(self) -> str:
        if os.environ.get("RMCLOUD_AUTH_URL"):
            return os.environ["RMCLOUD_AUTH_URL"].rstrip("/")
        host = self.cfg["webapp_host"]
        if not host:
            host = self.discover()["webapp"]
            self.cfg["webapp_host"] = host
        return f"https://{host}"

    def register(self, one_time_code: str, device_desc: str = "desktop-linux") -> None:
        device_id = self.cfg["device_id"] or str(uuid.uuid4())
        body = json.dumps({"code": one_time_code.strip(), "deviceDesc": device_desc,
                           "deviceID": device_id}).encode()
        status, _, resp = _request("POST", f"{self.auth_base()}/token/json/2/device/new", body,
                                   {"Content-Type": "application/json"})
        if status != 200 or not resp.strip():
            raise CloudError(f"device registration failed: HTTP {status} {resp[:200]!r}", status, resp)
        self.cfg["device_id"] = device_id
        self.cfg["device_desc"] = device_desc
        self.cfg["device_token"] = resp.decode().strip()
        self.cfg["user_token"] = None
        self.cfg.save()

    def user_token(self, force: bool = False) -> str:
        with _CFG_LOCK:  # one refresh at a time when called from load() worker threads
            return self._user_token(force)

    def _user_token(self, force: bool) -> str:
        tok = self.cfg["user_token"]
        if tok and not force:
            exp = _jwt_claims(tok).get("exp")
            if not exp or exp - time.time() > 300:
                return tok
        dev = self.cfg["device_token"]
        if not dev:
            raise CloudError("not registered; run: rmcloud register <one-time-code>")
        status, _, resp = _request("POST", f"{self.auth_base()}/token/json/2/user/new", b"",
                                   {"Authorization": f"Bearer {dev}"})
        if status != 200 or not resp.strip():
            raise CloudError(f"user token request failed: HTTP {status} {resp[:200]!r}", status, resp)
        self.cfg["user_token"] = resp.decode().strip()
        self.cfg.save()
        return self.cfg["user_token"]

    def sync_base(self) -> str:
        if os.environ.get("RMCLOUD_SYNC_URL"):
            return os.environ["RMCLOUD_SYNC_URL"].rstrip("/")
        # Desktop app: "{tectonic}.tectonic.remarkable.com", else the internal domain.
        tectonic = _jwt_claims(self.user_token()).get("tectonic")
        if tectonic:
            return f"https://{tectonic}.tectonic.remarkable.com"
        return "https://internal.cloud.remarkable.com"


# --- library model -------------------------------------------------------------

@dataclass
class Node:
    id: str
    name: str
    type: str  # "DocumentType" | "CollectionType"
    parent: str  # "" = root, "trash" = trash
    file_type: str  # pdf / epub / notebook / ""
    entry: schema.Entry
    index: schema.Index
    metadata: dict

    @property
    def is_folder(self) -> bool:
        return self.type == "CollectionType"


class Cloud:
    def __init__(self, cfg: Config | None = None):
        self.cfg = cfg or Config()
        self.auth = Auth(self.cfg)
        self._base: str | None = None
        self.hash_mode: str | None = self.cfg["hash_mode"]
        self.blob_cache = CACHE_DIR / "blobs"

    # -- low level
    def base(self) -> str:
        if not self._base:
            self._base = self.auth.sync_base()
        return self._base

    def _authed(self, method, path, data=None, headers=None):
        for attempt in (0, 1):
            h = {"Authorization": f"Bearer {self.auth.user_token(force=attempt == 1)}"}
            h.update(headers or {})
            status, rh, body = _request(method, self.base() + path, data, h)
            if status != 401:
                return status, rh, body
        return status, rh, body

    def get_root(self) -> dict | None:
        status, _, body = self._authed("GET", "/sync/v4/root")
        if status == 404:
            return None
        if status != 200:
            raise CloudError(f"GET root: HTTP {status} {body[:200]!r}", status, body)
        return json.loads(body)

    def put_root(self, new_hash: str, generation: int) -> dict:
        body = json.dumps({"hash": new_hash, "generation": generation, "broadcast": True}).encode()
        status, _, resp = self._authed("PUT", "/sync/v3/root", body,
                                       {"Content-Type": "application/json"})
        if status in (409, 412):
            raise Conflict("root changed on server", status, resp)
        if status != 200:
            raise CloudError(f"PUT root: HTTP {status} {resp[:200]!r}", status, resp)
        return json.loads(resp)

    def get_blob(self, h: str, filename: str) -> bytes:
        """Download a blob. The server requires ``rm-filename`` on every GET (HTTP 400 otherwise)."""
        cached = self.blob_cache / h[:2] / h
        if cached.exists():
            return cached.read_bytes()
        status, _, body = self._authed("GET", f"/sync/v3/files/{h}",
                                       headers={"rm-filename": filename})
        if status != 200:
            raise CloudError(f"GET {filename} ({h[:12]}…): HTTP {status} {body[:200]!r}", status, body)
        cached.parent.mkdir(parents=True, exist_ok=True)
        tmp = cached.with_name(f"{h}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_bytes(body)
        os.replace(tmp, cached)  # atomic: safe with parallel downloads
        return body

    def put_blob(self, h: str, data: bytes, filename: str) -> None:
        status, _, resp = self._authed("PUT", f"/sync/v3/files/{h}", data, {
            "rm-filename": filename,
            "Content-Type": "application/octet-stream",
            "x-goog-hash": goog_hash_header(data),
        })
        if status not in (200, 201, 204):
            raise CloudError(f"PUT blob {filename}: HTTP {status} {resp[:200]!r}", status, resp)

    def get_index(self, h: str, filename: str) -> tuple[schema.Index, bytes]:
        raw = self.get_blob(h, filename)
        idx = schema.parse(raw)
        mode = schema.detect_hash_mode(idx, raw, h)
        if mode and mode != self.hash_mode:
            with _CFG_LOCK:  # get_index runs on many threads during load()
                if mode != self.hash_mode:
                    self.hash_mode = mode
                    self.cfg["hash_mode"] = mode
                    self.cfg.save()
        return idx, raw

    # -- tree
    def load(self) -> tuple[dict | None, schema.Index, dict[str, Node]]:
        root = self.get_root()
        if root is None:
            return None, schema.Index(int(os.environ.get("RMCLOUD_NEW_SCHEMA", "4"))), {}
        root_idx, _ = self.get_index(root["hash"], "root.docSchema")

        def one(e: schema.Entry) -> Node | None:
            idx, _ = self.get_index(e.hash, f"{e.path}.docSchema")
            meta, content = {}, {}
            for f in idx.entries:
                if f.path.endswith(".metadata"):
                    meta = json.loads(self.get_blob(f.hash, f.path))
                elif f.path.endswith(".content"):
                    try:
                        content = json.loads(self.get_blob(f.hash, f.path) or b"{}")
                    except ValueError:
                        content = {}
            if meta.get("deleted"):
                return None
            return Node(e.path, meta.get("visibleName", e.path), meta.get("type", ""),
                        meta.get("parent", ""), content.get("fileType", ""), e, idx, meta)

        # Each document needs ~3 small requests; fetch them concurrently (blobs are cached
        # by hash afterwards, so later syncs only download what changed).
        workers = int((self.cfg["settings"] or {}).get("workers") or LOAD_WORKERS)
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            results = list(pool.map(one, root_idx.entries))
        nodes = {n.id: n for n in results if n}
        return root, root_idx, nodes

    @staticmethod
    def path_of(node: Node, nodes: dict[str, Node]) -> str:
        parts, cur, seen = [], node, set()
        while cur and cur.id not in seen:
            seen.add(cur.id)
            parts.append(cur.name)
            if cur.parent == "trash":
                parts.append(".trash")
                break
            cur = nodes.get(cur.parent)
        return "/" + "/".join(reversed(parts))

    def resolve(self, path: str, nodes: dict[str, Node]) -> Node | None:
        if path in nodes:
            return nodes[path]
        want = "/" + path.strip("/")
        for n in nodes.values():
            if self.path_of(n, nodes) == want:
                return n
        return None

    # -- writes
    def _require_hash_mode(self) -> str:
        if self.hash_mode:
            return self.hash_mode
        if os.environ.get("RMCLOUD_HASH_MODE"):
            return os.environ["RMCLOUD_HASH_MODE"]
        raise CloudError("refusing to write: could not verify the index hashing scheme "
                         "against server data (set RMCLOUD_HASH_MODE to override)")

    def _commit(self, mutate) -> dict:
        """Apply ``mutate(root_idx, nodes) -> list[(Entry, Index)]`` and upload, retrying on conflict."""
        for _ in range(4):
            root, root_idx, nodes = self.load()
            mode = self._require_hash_mode()
            for entry, idx in mutate(root_idx, nodes):
                raw = idx.serialize()
                entry.hash = schema.index_hash(idx, mode, raw)
                entry.count = len(idx.entries)
                entry.size = idx.total_size
                self.put_blob(entry.hash, raw, f"{entry.path}.docSchema")
                root_idx.put(entry)
            raw = root_idx.serialize()
            new_hash = schema.index_hash(root_idx, mode, raw)
            self.put_blob(new_hash, raw, "root.docSchema")
            try:
                return self.put_root(new_hash, root["generation"] if root else 0)
            except Conflict:
                time.sleep(1)
        raise CloudError("gave up after repeated root conflicts")

    def _file_entry(self, name: str, data: bytes) -> schema.Entry:
        h = hashlib.sha256(data).hexdigest()
        self.put_blob(h, data, name)
        return schema.Entry(h, schema.FILE_HINT, name, 0, len(data))

    @staticmethod
    def _now_ms() -> str:
        return str(int(time.time() * 1000))

    def _new_item(self, root_idx, name, parent, typ, files: dict[str, bytes], file_type=""):
        doc_id = str(uuid.uuid4())
        now = self._now_ms()
        meta = {"createdTime": now, "lastModified": now, "lastOpened": "0",
                "lastOpenedPage": 0, "parent": parent, "pinned": False,
                "type": typ, "visibleName": name}
        content = {} if typ == "CollectionType" else {
            "coverPageNumber": 0, "extraMetadata": {}, "fileType": file_type,
            "fontName": "", "lineHeight": -1, "margins": 125, "orientation": "portrait",
            "pageCount": 0, "pages": [], "textScale": 1, "transform": {}}
        idx = schema.Index(root_idx.version, own_path=doc_id)
        payload = {f"{doc_id}.metadata": json.dumps(meta).encode(),
                   f"{doc_id}.content": json.dumps(content).encode()}
        payload.update({f"{doc_id}.{ext}": data for ext, data in files.items()})
        for fname, data in payload.items():
            idx.put(self._file_entry(fname, data))
        return [(schema.Entry("", schema.DOC_HINT, doc_id, 0, 0), idx)]

    def _parent_id(self, parent_path: str, nodes) -> str:
        if parent_path in ("", "/"):
            return ""
        n = self.resolve(parent_path, nodes)
        if not n or not n.is_folder:
            raise CloudError(f"no such folder: {parent_path}")
        return n.id

    def upload(self, local: Path, parent_path: str = "/", name: str | None = None) -> dict:
        ext = local.suffix.lower().lstrip(".")
        if ext not in ("pdf", "epub"):
            raise CloudError("only .pdf and .epub can be uploaded")
        data = local.read_bytes()
        return self._commit(lambda r, nodes: self._new_item(
            r, name or local.stem, self._parent_id(parent_path, nodes), "DocumentType",
            {ext: data}, ext))

    def mkdir(self, path: str) -> dict:
        parent, _, name = path.rstrip("/").rpartition("/")
        return self._commit(lambda r, nodes: self._new_item(
            r, name, self._parent_id(parent, nodes), "CollectionType", {}))

    def _update_meta(self, target: str, **changes) -> dict:
        def mutate(root_idx, nodes):
            n = self.resolve(target, nodes)
            if not n:
                raise CloudError(f"not found: {target}")
            if callable(changes.get("parent")):
                changes["parent"] = changes["parent"](nodes)
            meta = dict(n.metadata, **changes, lastModified=self._now_ms())
            meta["metadatamodified"] = True
            idx = schema.Index(n.index.version, list(n.index.entries),
                               n.index.own_path, n.index.own_hints)
            idx.put(self._file_entry(f"{n.id}.metadata", json.dumps(meta).encode()))
            return [(schema.Entry("", n.entry.hints, n.id, 0, 0), idx)]
        return self._commit(mutate)

    def move(self, src: str, dest_folder: str) -> dict:
        return self._update_meta(src, parent=lambda nodes: self._parent_id(dest_folder, nodes))

    def rename(self, src: str, new_name: str) -> dict:
        return self._update_meta(src, visibleName=new_name)

    def trash(self, src: str) -> dict:
        return self._update_meta(src, parent="trash")

    # -- id-based helpers (used by the GUI)
    def upload_into(self, local: Path, parent_id: str = "", name: str | None = None) -> dict:
        ext = local.suffix.lower().lstrip(".")
        if ext not in ("pdf", "epub"):
            raise CloudError("only .pdf and .epub can be uploaded")
        data = local.read_bytes()
        return self._commit(lambda r, nodes: self._new_item(
            r, name or local.stem, parent_id, "DocumentType", {ext: data}, ext))

    def mkdir_in(self, parent_id: str, name: str) -> dict:
        return self._commit(lambda r, nodes: self._new_item(r, name, parent_id, "CollectionType", {}))

    def set_parent(self, node_id: str, parent_id: str) -> dict:
        return self._update_meta(node_id, parent=parent_id)

    def set_pinned(self, node_id: str, pinned: bool) -> dict:
        return self._update_meta(node_id, pinned=pinned)

    def source_file(self, node: Node) -> tuple[str, bytes] | None:
        """(extension, bytes) of a document's original PDF/EPUB, if it has one."""
        if node.file_type in ("pdf", "epub"):
            e = node.index.get(f"{node.id}.{node.file_type}")
            if e:
                return node.file_type, self.get_blob(e.hash, e.path)
        return None

    def cached_source(self, node: Node) -> bytes | None:
        """The source PDF only if it is already in the local cache (no network)."""
        e = node.index.get(f"{node.id}.pdf") if node.file_type == "pdf" else None
        p = self.blob_cache / e.hash[:2] / e.hash if e else None
        return p.read_bytes() if p and p.exists() else None

    def is_cached(self, entry: schema.Entry) -> bool:
        return (self.blob_cache / entry.hash[:2] / entry.hash).exists()

    def document_parts(self, node: Node, first_page_only: bool = False):
        """(content dict, source PDF bytes or None, {page_id: .rm bytes}) for a document."""
        ce = node.index.get(f"{node.id}.content")
        content = json.loads(self.get_blob(ce.hash, ce.path) or b"{}") if ce else {}
        pe = node.index.get(f"{node.id}.pdf") if node.file_type == "pdf" else None
        rms = [e for e in node.index.entries if e.path.endswith(".rm")]
        if first_page_only:
            from .pages import layout
            first = next(iter(layout(content)), None)
            want = f"{node.id}/{first.page_id}.rm" if first and first.page_id else None
            rms = [e for e in rms if e.path == want]
        jobs = ([pe] if pe else []) + rms
        workers = int((self.cfg["settings"] or {}).get("workers") or LOAD_WORKERS)
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(jobs) or 1))) as pool:
            blobs = dict(zip([e.path for e in jobs], pool.map(lambda e: self.get_blob(e.hash, e.path), jobs)))
        pdf = blobs.pop(pe.path) if pe else None
        rm = {Path(p).stem: b for p, b in blobs.items()}
        pd = node.index.get(f"{node.id}.pagedata")
        if pd:  # older documents keep one template name per page here
            try:
                content = dict(content, _pagedata=self.get_blob(pd.hash, pd.path).decode("utf-8", "replace"))
            except CloudError:
                pass
        return content, pdf, rm

    # -- saving edited documents (with a revert journal)
    def save_document(self, node: Node, files: dict[str, bytes]) -> dict:
        """Replace/add files of one document (paths like "<id>.content", "<id>/<page>.rm").

        The previous document index is recorded in the config so it can be restored with
        revert_document(); its blobs stay content-addressed on the server and in the cache.
        """
        history = self.cfg["history"] or {}
        prev = {"hash": node.entry.hash, "count": node.entry.count, "size": node.entry.size,
                "time": int(time.time())}
        uploads = {}
        for path, data in files.items():
            uploads[path] = self._file_entry(path, data)

        def mutate(root_idx, nodes):
            n = nodes.get(node.id)
            if not n:
                raise CloudError("document disappeared from the cloud")
            idx = schema.Index(n.index.version, list(n.index.entries), n.index.own_path,
                               n.index.own_hints)
            for path, entry in uploads.items():
                idx.put(schema.Entry(entry.hash, entry.hints, path, entry.count, entry.size))
            return [(schema.Entry("", n.entry.hints, n.id, 0, 0), idx)]
        result = self._commit(mutate)
        history.setdefault(node.id, []).append(prev)
        history[node.id] = history[node.id][-20:]
        self.cfg["history"] = history
        self.cfg.save()
        return result

    def can_revert(self, node_id: str) -> bool:
        return bool((self.cfg["history"] or {}).get(node_id))

    def revert_document(self, node_id: str) -> dict:
        history = self.cfg["history"] or {}
        stack = history.get(node_id) or []
        if not stack:
            raise CloudError("no earlier version recorded on this computer")
        prev = stack[-1]
        # make sure the old index and its files exist on the server (re-upload from cache)
        try:
            raw = self.get_blob(prev["hash"], f"{node_id}.docSchema")
            old = schema.parse(raw)
            self.put_blob(prev["hash"], raw, f"{node_id}.docSchema")
            for e in old.entries:
                if self.is_cached(e):
                    self.put_blob(e.hash, self.get_blob(e.hash, e.path), e.path)
        except CloudError:
            pass

        def mutate_root(root_idx, nodes):
            n = nodes.get(node_id)
            hints = n.entry.hints if n else schema.DOC_HINT
            root_idx.put(schema.Entry(prev["hash"], hints, node_id, prev["count"], prev["size"]))
            return []
        result = self._commit(mutate_root)
        stack.pop()
        self.cfg["history"] = history
        self.cfg.save()
        return result
