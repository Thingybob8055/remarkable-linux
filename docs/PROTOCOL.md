# reMarkable cloud protocol — reverse-engineering notes

Target: official desktop app `reMarkable-3.29.0.1804-win64.exe`
(SHA-256 `8ea2b5ee68004f0c02ee52ca2ad2bed2786899b40c514425a003c7d9ab0358aa`),
downloaded from `https://downloads.remarkable.com/latest/windows`.

Labels: **[O]** observed in the binary or a live response, **[I]** inferred,
**[?]** unknown / not yet confirmed.

## Packaging

- [O] The installer is a Qt Installer Framework stub. Twelve LZMA 7z archives are
  appended to it. Unpacked, they give `reMarkable.exe` (20 MB, x86-64 PE, Qt 6,
  QML compiled in), Qt 6 DLLs, `datachannel.dll` and `juice.dll`
  (libdatachannel/libjuice: WebRTC for screen share), `WinSparkle.dll` (updates),
  `Qt6WebView.dll` and `rm_recover.exe`.
- [O] Embedded source paths (`C:\a\xochitl\xochitl\src\xofm\libs\sync\...`) show
  the desktop app is built from *xochitl*, the codebase of the tablet UI. Desktop
  and tablet therefore share one sync engine.

## Service discovery

- [O] `GET https://internal.cloud.remarkable.com/discovery/v1/endpoints` with no
  auth returns a service map:
  `{"notifications": "eu.tectonic.remarkable.com", "webapp": "webapp-prod.cloud.remarkable.engineering", "mqttbroker": "vernemq-prod.cloud.remarkable.engineering"}`.
- [O] The sync gateway is `{tectonic}.tectonic.remarkable.com` when the user
  info has a tectonic. Otherwise the app logs "No tectonic, falling back to
  internal domain" and uses `internal.cloud.remarkable.com`.
- [I] The tectonic value comes from the user token's claims (`UserInfo` has a
  `.tectonic` field).

## Authentication

- [O] The app fetches a hostname (`ServiceHostname::fetchHostname`) before calling
  the token endpoints.
- [O] `POST /token/json/2/device/new` takes JSON keys `code` (the one-time code
  from my.remarkable.com), `deviceDesc` and `deviceID`. The reply is the device
  token.
- [O] `POST /token/json/2/user/new` with `Authorization: Bearer <device token>`
  returns the user token. It's retried with backoff.
- [O] `/token/json/3/device/delete` is used to log out.
- [O] Response header `rm-token-ttl-hint` triggers an early token refresh.
  `rm-migrate-auth-v2` exists ("Detected migration to auth v2") [?] semantics.
- [I] The accepted `deviceDesc` values for desktops are `desktop-windows`,
  `desktop-macos` and `desktop-linux`. These aren't present as literals.

## Sync (hash tree)

- [O] `GET /sync/v4/root` returns `hash`, `generation`, `schemaVersion`, and the
  optional `hasMissingHashes`, `disableHTTP2`, `maxNetworkJobs` and
  `deletedImmutableAction`. A 404 / `sync/root-not-found` means a new account.
- [O] `PUT /sync/v3/root` uploads a new root hash, which yields a new generation
  ("uploaded new root hash {}, got generation {}").
- [I] The body is `{"hash","generation","broadcast"}`, and the write is
  conditional on the generation. The `broadcast` key and the
  `x-goog-if-generation-match` header are both present.
- [O] Blobs: `/sync/v3/files/<hash>`, with request headers `rm-filename`,
  `x-goog-hash: crc32c=<base64>`, `rm-batch-number` and `rm-sync-id`. The server
  rejects bad uploads with `"message":"invalid checksum"`.
- [O] Index files (`.docSchema`) have lines of the form `hash:hints:path:count:size`
  (parser error: "Cannot parse hints/count/size ({}/{}/{}) in schema line").
- [O] Schemas v3 and v4 both exist. Empty entity schemas aren't allowed in v3,
  and the v4 header is followed by a `.` summary line.
- [O] `SchemaVersion::hashOfHashesV3` exists. The client verifies downloaded
  schema hashes ("Downloaded invalid schema hash for {}: serverHash={}, calculated={}").
- [O, Ghidra] Index hashing (`hash-helper.cpp::parentNodeHash` →
  `FUN_140298d30(hashType, version, node)`):
  - schema < 4: SHA-256 over the children's raw 32-byte hashes, in stored
    child order ("hash of hashes").
  - schema ≥ 4: SHA-256 of the serialized index bytes.
  - hashType 1: a local 4×64-bit additive rolling checksum
    (`gentree/rolling-checksum.cpp`), never sent to the cloud.
- [O, Ghidra] Serializers: v3 writes `3\n`, then one `{hash}:{hints}:{path}:{count}:{size}`
  line per child. v4 (`createSchemaV4`) writes `4\n{hints:x}:{own path}:{count}:{size}\n`,
  then `createSchemaLineV4` lines `{hash}:{hints:x}:{path}:{count}:{size}\n`.
  The preamble path is the node's own id: a document UUID, or `.` for the root
  (the parser rejects an "Invalid preamble UUID").
- `rmcloud` still checks the hash scheme against real server hashes before
  writing, as a safety net in case the server behaves differently from this build.
- [O] A notifications websocket ("Connected to notifications server") pushes
  remote changes.

## Document files

- [O] Each item has `<id>.metadata` (`visibleName`, `type` =
  `DocumentType`/`CollectionType`, `parent`, `lastModified`, …), `<id>.content`
  (`fileType`, pages; a ".content v2" migration exists), and the source
  `<id>.pdf`/`<id>.epub` plus `<id>/<page>.rm` stroke files
  ("reMarkable .lines file, version=…").

## Page files (`.rm`) — learned from tablet-written pages

- [O] Two versions are in use. v5 has a fixed layout: layers → lines → 24-byte
  points, x from the left edge. v6 is a stream of typed blocks: `<u32 len><u8 0>
  <u8 min ver><u8 cur ver><u8 type>`. Each block's payload is made of tagged values:
  a varuint holding `index<<4 | type`, where type 0xF is a CRDT id
  `(u8 author, varuint counter)`, 0xC a u32-length sub-block, and 0x8/0x4/0x1 are
  8-, 4- and 1-byte values.
- [O] v6 block types: 0 migration, 1 SceneTree, 2 TreeNode (name and visibility as
  last-writer-wins values), 3 glyph highlight, 4 group item, 5 line (14-byte points,
  x measured from the page centre), 7 RootText, 8 tombstone, 9 AuthorIds (UUID ↔
  author number), 10 page info, 13 scene info.
- [O] Layers are tree nodes whose parent is the root `(0,1)`. Layer 1 is node `(0,11)`,
  linked in by group item `(0,13)`. Nodes with anchor fields 7–10 are stroke groups
  attached to typed text. Their strokes are stored relative to the text's left edge
  and to the anchor character's line.
- [O] RootText holds a CRDT list of text items (id, left, right, deleted length,
  string = varuint length + ASCII flag + UTF-8), paragraph styles keyed by
  character id, an (x, y) position and a width. Deleted characters stay as
  tombstones. In practice items are linked mostly by their right pointers.
- [O] The pointers don't fully order every sequence: 12 of 72 sampled pages leave
  some ties open. rmcloud checks each text edit against several tie-break rules and
  only writes edits whose visible result is the same under all of them.
- [O, measured] Placement of ink on PDF pages: in v6 the page is drawn at 226 dpi,
  horizontally centred; in v5 the page height fills 1872 px.
- [O] `.content` `cPages` entries look like `{id, idx: {timestamp, value}, template, …}`.
  `idx` values are fractional sort keys such as "ba" and "bb".

## Handwriting conversion

- [O, Ghidra] `POST /convert/v1/handwriting` on the sync host, with
  `Accept: application/vnd.myscript.jiix`. The body is `{xDPI, yDPI: 2280, width:
  14040, height: 18720, contentType: "Raw Content", configuration: {lang,
  export.jiix.{strokes: false, text.chars: false, text.words: true},
  raw-content.recognition.{text: true, shape: false}}, strokeGroups: [{strokes:
  [{x: […], y: […]}]}]}`, with coordinates in tablet px × 10. The reply is MyScript
  JIIX, with bounding boxes in mm. Verified with a live request (HTTP 200).
