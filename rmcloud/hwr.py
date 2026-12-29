"""Handwriting recognition through the reMarkable cloud (the service the official app uses).

Request shape recovered from the desktop app (RecognitionTask): POST /convert/v1/handwriting,
Accept: application/vnd.myscript.jiix, body
  {xDPI, yDPI: 2280, width: 14040, height: 18720, contentType: "Raw Content",
   configuration: {lang, export.jiix.{strokes: false, text.chars: false, text.words: true},
                   raw-content.recognition.{text: true, shape: false}},
   strokeGroups: [{strokes: [{x: [...], y: [...]}]}]}     (tablet px * 10, integers)
The reply is MyScript JIIX; bounding boxes are in millimetres at that 2280 dpi scale.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from .client import CACHE_DIR, CloudError
from .lines import ERASERS, HIGHLIGHTERS, SHADERS, Stroke

MM_TO_PX = 228 / 25.4  # JIIX mm -> tablet px (2280 dpi on a x10 grid)
LANGUAGES = [("en_US", "English (US)"), ("en_GB", "English (UK)"), ("de_DE", "Deutsch"),
             ("fr_FR", "Français"), ("es_ES", "Español"), ("it_IT", "Italiano"),
             ("nl_NL", "Nederlands"), ("pt_PT", "Português"), ("sv_SE", "Svenska"),
             ("da_DK", "Dansk"), ("nb_NO", "Norsk"), ("fi_FI", "Suomi"), ("pl_PL", "Polski"),
             ("ja_JP", "日本語"), ("zh_CN", "中文 (简体)"), ("ko_KR", "한국어")]
HWR_DIR = CACHE_DIR / "hwr"


def _ink(strokes: list[Stroke]) -> list[Stroke]:
    return [s for s in strokes if s.tool not in ERASERS | HIGHLIGHTERS | SHADERS and len(s.points) > 0]


def request_body(strokes: list[Stroke], lang: str) -> dict:
    return {
        "xDPI": 2280.0, "yDPI": 2280.0, "width": 14040.0, "height": 18720.0,
        "contentType": "Raw Content",
        "configuration": {
            "lang": lang,
            "export": {"jiix": {"strokes": False, "text": {"chars": False, "words": True}}},
            "raw-content": {"recognition": {"text": True, "shape": False}},
        },
        "strokeGroups": [{"strokes": [{"x": [int(p.x * 10) for p in s.points],
                                       "y": [int(p.y * 10) for p in s.points]}
                                      for s in _ink(strokes)]}],
    }


def _key(strokes, lang) -> str:
    h = hashlib.sha256(lang.encode())
    for s in _ink(strokes):
        for p in s.points:
            h.update(b"%d,%d;" % (int(p.x * 10), int(p.y * 10)))
        h.update(b"|")
    return h.hexdigest()


def recognize(cloud, strokes: list[Stroke], lang: str = "en_US", use_cache=True) -> dict:
    """JIIX for these strokes (cached on disk by stroke content + language)."""
    if not _ink(strokes):
        return {"label": "", "elements": []}
    key = _key(strokes, lang)
    path = HWR_DIR / key[:2] / f"{key}.json"
    if use_cache and path.exists():
        return json.loads(path.read_text())
    status, _, body = cloud._authed("POST", "/convert/v1/handwriting",
                                    json.dumps(request_body(strokes, lang)).encode(),
                                    {"Content-Type": "application/json",
                                     "Accept": "application/vnd.myscript.jiix"})
    if status != 200:
        msg = body[:300].decode("utf-8", "replace")
        raise CloudError(f"handwriting conversion failed: HTTP {status} {msg}", status, body)
    jiix = json.loads(body)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(jiix))
    os.replace(tmp, path)
    return jiix


def cached(strokes: list[Stroke], lang: str) -> dict | None:
    if not _ink(strokes):
        return {"label": "", "elements": []}
    key = _key(strokes, lang)
    path = HWR_DIR / key[:2] / f"{key}.json"
    return json.loads(path.read_text()) if path.exists() else None


def text_of(jiix: dict) -> str:
    if jiix.get("type") == "Text" and "label" in jiix:
        return jiix["label"]
    parts = []
    for el in jiix.get("elements", []):
        if el.get("label"):
            parts.append(el["label"])
        elif el.get("words"):
            parts.append("".join(w.get("label", "") for w in el["words"]))
    return "\n".join(parts) if parts else jiix.get("label", "")


def words(jiix: dict) -> list[tuple[str, tuple[float, float, float, float]]]:
    """[(word, (x, y, w, h) in tablet px)] for words that carry a bounding box."""
    out = []
    els = jiix.get("elements") or ([jiix] if "words" in jiix else [])
    for el in els:
        for w in el.get("words", []):
            bb = w.get("bounding-box")
            if bb and w.get("label", "").strip():
                out.append((w["label"], (bb["x"] * MM_TO_PX, bb["y"] * MM_TO_PX,
                                         bb["width"] * MM_TO_PX, bb["height"] * MM_TO_PX)))
    return out


# ---- per-document text index for library search ---------------------------------------------

INDEX = HWR_DIR / "index.json"


def index_load() -> dict:
    try:
        return json.loads(INDEX.read_text())
    except (OSError, ValueError):
        return {}


def index_put(doc_id: str, page_id: str, text: str) -> None:
    idx = index_load()
    idx.setdefault(doc_id, {})[page_id] = text
    INDEX.parent.mkdir(parents=True, exist_ok=True)
    tmp = INDEX.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(idx))
    os.replace(tmp, INDEX)


__all__ = ["recognize", "cached", "text_of", "words", "index_load", "index_put", "LANGUAGES",
           "request_body", "Path"]
