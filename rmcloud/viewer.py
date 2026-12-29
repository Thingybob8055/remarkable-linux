"""Built-in document viewer and editor (GTK 4 + Poppler).

View: PDFs with tablet annotations, notebooks, typed text. Gestures: pinch-to-zoom (native on
Wayland), kinetic scrolling, Ctrl+scroll. Edit: typed text, selection (move / copy / cut / paste /
delete), handwriting conversion, layers, page overview + add page, search incl. handwriting.
Keys: Ctrl+= / Ctrl+- / Ctrl+0 / Ctrl+9 / Ctrl+1 zoom, Ctrl+F search, Ctrl+Z undo, Ctrl+S save,
Ctrl+C / Ctrl+X / Ctrl+V / Delete on a selection, Esc clears the tool.
"""

from __future__ import annotations

import copy
import threading
import uuid as uuidlib

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Poppler", "0.18")
gi.require_version("PangoCairo", "1.0")
import cairo  # noqa: E402
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango, PangoCairo, Poppler  # noqa: E402

from . import lines, scene, templates  # noqa: E402
from .lines import Point, Stroke  # noqa: E402
from .pages import PageRef, insert_page  # noqa: E402

MARGIN, SPACING = 20, 16
MIN_ZOOM, MAX_ZOOM = 0.1, 6.0
CACHE_PAGES = 14
NOTEBOOK_W_PT = lines.SCREEN_W * lines.PT_PER_PX
NOTEBOOK_H_PT = lines.SCREEN_H * lines.PT_PER_PX
TEXT_PX = 30  # typed text size in tablet px
STYLE_SCALE = {2: 1.5}  # heading
ACCENT = (0.85, 0.39, 0.23)
_CLIPBOARD: list[Stroke] = []  # strokes copied in any viewer (tablet px)


def _bg(fn, done=None, fail=None):
    def job():
        try:
            r = fn()
            if done:
                GLib.idle_add(lambda: (done(r), False)[1])
        except Exception as e:  # noqa: BLE001 - surfaced to the user
            if fail:
                GLib.idle_add(lambda e=e: (fail(e), False)[1])
    threading.Thread(target=job, daemon=True).start()


def _bbox(strokes):
    pts = [p for s in strokes for p in s.points]
    if not pts:
        return None
    return (min(p.x for p in pts), min(p.y for p in pts), max(p.x for p in pts), max(p.y for p in pts))


def _moved(s: Stroke, dx, dy) -> Stroke:
    return Stroke(s.tool, s.color, s.thickness,
                  [Point(p.x + dx, p.y + dy, p.width, p.pressure) for p in s.points], s.argb)


# ======================================================================================
class DocSource:
    """One document: optional source PDF, page order, per-page scenes; tracks local edits."""

    def __init__(self, pdf: bytes | None, refs: list[PageRef], rm: dict[str, bytes],
                 content: dict | None = None, author_uuid: bytes | None = None):
        self.pdf = pdf
        self.doc = Poppler.Document.new_from_bytes(GLib.Bytes.new(pdf), None) if pdf else None
        self.refs = refs or ([PageRef(None, i) for i in range(self.doc.get_n_pages())] if self.doc else [])
        self.rm = dict(rm)
        self.content = copy.deepcopy(content or {})
        pagedata = self.content.pop("_pagedata", None)
        self.templates = templates.for_pages(self.content, [r.page_id for r in self.refs],
                                             pagedata.encode() if pagedata else None)
        self.show_templates = True
        self.author_uuid = author_uuid or uuidlib.uuid4().bytes
        self.scenes: dict[str, scene.Scene] = {}  # page_id -> parsed v6 scene
        self.v5: dict[str, list[Stroke]] = {}
        self.dirty: set[str] = set()
        self.content_dirty = False
        self.sizes = [self._size(i) for i in range(len(self.refs))]
        self.has_ink = any(r.page_id in self.rm for r in self.refs)

    # ---- page model ---------------------------------------------------------------------
    @property
    def n(self):
        return len(self.refs)

    def is_pdf_page(self, i):
        return self.refs[i].pdf_index is not None and self.doc is not None

    def page_version(self, i) -> int:
        pid = self.refs[i].page_id
        if pid in self.scenes:
            return 6
        data = self.rm.get(pid)
        return 5 if data and not data.startswith(b"reMarkable .lines file, version=6") else 6

    def scene(self, i) -> scene.Scene | None:
        pid = self.refs[i].page_id
        if pid is None:
            return None
        if pid not in self.scenes and pid in self.rm and self.page_version(i) == 6:
            try:
                self.scenes[pid] = scene.Scene.parse(self.rm[pid])
            except lines.LinesError:
                return None
        return self.scenes.get(pid)

    def placement(self, i):
        """(tablet px per point, x offset px): tablet = pt * s + (x0, 0)."""
        if self.is_pdf_page(i):
            w, h = self.sizes[i]
            return lines.pdf_placement(self.page_version(i), w, h)
        return 1 / lines.PT_PER_PX, 0.0

    def _size(self, i):
        r = self.refs[i]
        if r.pdf_index is not None and self.doc:
            return self.doc.get_page(r.pdf_index).get_size()
        bb = _bbox([s for _, _, s in self.strokes(i)]) if r.page_id else None
        h_px = max(lines.SCREEN_H, (bb[3] + 60) if bb else 0)
        return NOTEBOOK_W_PT, h_px * lines.PT_PER_PX

    def editable(self, i) -> bool:
        return self.refs[i].page_id is not None

    # ---- strokes / text -----------------------------------------------------------------
    def strokes(self, i, visible_only=True):
        """[(item id or None, layer node or None, Stroke in page tablet px)]."""
        pid = self.refs[i].page_id
        sc = self.scene(i)
        if sc is not None:
            vis = {lay.node: lay.visible for lay in sc.layers()}
            offsets = self._anchor_offsets(sc)
            out = []
            for lr in sc.lines:
                layer = sc.layer_of(lr.parent)
                if visible_only and not vis.get(layer, True):
                    continue
                s = lr.stroke
                if lr.parent in offsets:
                    s = _moved(s, *offsets[lr.parent])
                out.append((lr.item, layer, s))
            return out
        if pid in self.rm:
            if pid not in self.v5:
                self.v5[pid] = lines.load_safe(self.rm[pid])[1]
            return [(None, None, s) for s in self.v5[pid]]
        return []

    def _text_layout(self, sc):
        surf = cairo.ImageSurface(cairo.FORMAT_A8, 1, 1)
        layout = PangoCairo.create_layout(cairo.Context(surf))
        self._fill_layout(layout, sc)
        return layout

    def _fill_layout(self, layout, sc):
        chars = sc.text_chars()
        text = "".join(ch for _, ch in chars)
        fd = Pango.FontDescription.from_string("Sans")
        fd.set_absolute_size(TEXT_PX * Pango.SCALE)
        layout.set_font_description(fd)
        layout.set_width(int(sc.text.width * Pango.SCALE))
        layout.set_wrap(Pango.WrapMode.WORD_CHAR)
        layout.set_spacing(int(TEXT_PX * 0.55 * Pango.SCALE))
        layout.set_text(text, -1)
        styles = {cid: st for cid, _ts, st in sc.text.styles}
        attrs = Pango.AttrList()
        start, para_id = 0, (0, 0)
        for k, (cid, ch) in enumerate(chars + [((0, 0), "\n")]):
            if ch == "\n":
                st = styles.get(para_id, 1)
                b0 = len(text[:start].encode())
                b1 = len(text[:k].encode())
                if st in STYLE_SCALE or st == 3:
                    if st in STYLE_SCALE:
                        a = Pango.attr_size_new_absolute(int(TEXT_PX * STYLE_SCALE[st] * Pango.SCALE))
                        a.start_index, a.end_index = b0, b1
                        attrs.insert(a)
                    w = Pango.attr_weight_new(Pango.Weight.BOLD)
                    w.start_index, w.end_index = b0, b1
                    attrs.insert(w)
                start, para_id = k + 1, cid
        layout.set_attributes(attrs)
        return chars, text

    def _anchor_offsets(self, sc) -> dict:
        """Text-anchored stroke groups: offset to (text origin x, line of the anchor char)."""
        anchored = {k: v for k, v in sc.nodes.items() if v.anchored}
        if not anchored:
            return {}
        out, layout, chars, text = {}, None, None, ""
        if sc.text:
            layout = self._text_layout(sc)
            chars = sc.text_chars()
            text = "".join(ch for _, ch in chars)
        pos = {cid: k for k, (cid, _) in enumerate(chars or [])}
        for node, lay in anchored.items():
            dx = lay.anchor.get("origin_x", 0.0)  # strokes are stored relative to the text's left edge
            dy = sc.text.y if sc.text else 0.0
            k = pos.get(lay.anchor.get("id"))
            if layout is not None:
                if k is None:  # special ids: anchored at the end of the text
                    k = max(0, len(text) - 1)
                idx = len(text[:k].encode())
                rect = layout.index_to_pos(idx)
                dy = sc.text.y + rect.y / Pango.SCALE
            out[node] = (dx, dy)
        return out

    def template(self, i) -> str:
        return self.templates.get(self.refs[i].page_id, "")

    def plain_text(self, i) -> str:
        sc = self.scene(i)
        return sc.plain_text() if sc else ""

    # ---- rendering ------------------------------------------------------------------------
    def render(self, i, cr, ink=True, printing=False):
        """Draw page i on cr in PDF points (caller painted the white background)."""
        r = self.refs[i]
        w, h = self.sizes[i]
        if self.is_pdf_page(i):
            page = self.doc.get_page(r.pdf_index)
            (page.render_for_printing if printing else page.render)(cr)
        s, x0 = self.placement(i)
        if self.show_templates and not self.is_pdf_page(i) and self.template(i):
            cr.save()
            cr.scale(1 / s, 1 / s)
            templates.draw(cr, self.template(i), h * s)
            cr.restore()
        if not ink:
            return
        cr.save()
        cr.rectangle(0, 0, w, h)
        cr.clip()
        cr.scale(1 / s, 1 / s)
        cr.translate(-x0, 0)
        lines.render(cr, [st for _, _, st in self.strokes(i)])
        sc = self.scene(i)
        if sc is not None and sc.text and sc.plain_text():
            cr.save()
            cr.translate(sc.text.x + lines.SCREEN_W / 2, sc.text.y)
            cr.set_source_rgb(0.1, 0.1, 0.1)
            layout = PangoCairo.create_layout(cr)
            self._fill_layout(layout, sc)
            PangoCairo.show_layout(cr, layout)
            cr.restore()
        cr.restore()

    def export_pdf(self, path: str, ink=True):
        surf = cairo.PDFSurface(path, *self.sizes[0])
        cr = cairo.Context(surf)
        for i in range(self.n):
            surf.set_size(*self.sizes[i])
            self.render(i, cr, ink=ink, printing=True)
            cr.show_page()
        surf.finish()

    def thumbnail(self, width_px: int, i=0):
        w, h = self.sizes[i]
        z = width_px / w
        surf = cairo.ImageSurface(cairo.FORMAT_RGB24, int(w * z), int(min(h, w * 1.42) * z))
        cr = cairo.Context(surf)
        cr.set_source_rgb(1, 1, 1)
        cr.paint()
        cr.scale(z, z)
        self.render(i, cr)
        return surf

    # ---- editing ----------------------------------------------------------------------------
    def edit_scene(self, i) -> scene.Scene:
        """A v6 scene for page i, upgrading v5 (with coordinate change on PDF pages)."""
        pid = self.refs[i].page_id
        if pid is None:
            raise ValueError("this page has no page entry and can't be edited")
        sc = self.scene(i)
        if sc is None:
            old = self.strokes(i, visible_only=False) if pid in self.rm else []
            strokes = [s for _, _, s in old]
            if strokes and self.is_pdf_page(i) and self.page_version(i) == 5:
                w, h = self.sizes[i]
                s5, x5 = lines.pdf_placement(5, w, h)
                s6, x6 = lines.pdf_placement(6, w, h)
                f = s6 / s5
                strokes = [Stroke(s.tool, s.color, s.thickness,
                                  [Point((p.x - x5) * f + x6, p.y * f, p.width * f, p.pressure)
                                   for p in s.points], s.argb) for s in strokes]
            sc = scene.Scene.from_strokes(self.author_uuid, strokes) if strokes else \
                scene.Scene.blank(self.author_uuid)
            self.scenes[pid] = sc
            self.v5.pop(pid, None)
        self.dirty.add(pid)
        return sc

    def author(self, sc) -> int:
        return sc.author(self.author_uuid)

    def snapshot(self, i=None):
        pid = self.refs[i].page_id if i is not None else None
        sc = self.scenes.get(pid) if pid else None
        return {"pid": pid, "scene": sc.to_bytes() if sc else None, "had_scene": sc is not None,
                "dirty": set(self.dirty), "content": copy.deepcopy(self.content),
                "content_dirty": self.content_dirty, "refs": list(self.refs), "sizes": list(self.sizes)}

    def restore(self, snap):
        pid = snap["pid"]
        if pid:
            if snap["had_scene"]:
                self.scenes[pid] = scene.Scene.parse(snap["scene"])
            else:
                self.scenes.pop(pid, None)
        self.dirty, self.content = snap["dirty"], snap["content"]
        self.content_dirty, self.refs, self.sizes = snap["content_dirty"], snap["refs"], snap["sizes"]

    def add_page(self, after: int) -> int:
        pid = str(uuidlib.uuid4())
        tmpl = self.template(after) if 0 <= after < self.n else ""
        self.content = insert_page(self.content, after, pid, template=tmpl or "Blank")
        self.templates[pid] = tmpl or "Blank"
        self.content_dirty = True
        self.refs.insert(after + 1, PageRef(pid, None))
        self.scenes[pid] = scene.Scene.blank(self.author_uuid)
        self.dirty.add(pid)
        self.sizes.insert(after + 1, (NOTEBOOK_W_PT, NOTEBOOK_H_PT))
        return after + 1

    @property
    def modified(self) -> bool:
        return bool(self.dirty) or self.content_dirty

    def to_files(self, doc_id: str) -> dict[str, bytes]:
        import json
        files = {f"{doc_id}/{pid}.rm": self.scenes[pid].to_bytes() for pid in self.dirty
                 if pid in self.scenes}
        if self.content_dirty or self.dirty:
            c = dict(self.content)
            if self.content_dirty:
                c["pageCount"] = self.n
            files[f"{doc_id}.content"] = json.dumps(c).encode()
        return files

    def mark_saved(self):
        for pid in self.dirty:
            if pid in self.scenes:
                self.rm[pid] = self.scenes[pid].to_bytes()
        self.dirty.clear()
        self.content_dirty = False


# ======================================================================================
class DocViewer(Adw.ApplicationWindow):
    def __init__(self, app, source: DocSource, title: str, default_zoom: str = "fit-width",
                 on_open_external=None, on_export=None, services=None):
        super().__init__(application=app, title=title, default_width=980, default_height=1000)
        self.src = source
        self.services = services  # .can_write, .save(src, done), .recognize(strokes), .lang
        self.mode = default_zoom if default_zoom in ("fit-width", "fit-page") else "custom"
        self.zoom = 1.0
        self.show_ink = True
        self.cache: dict[int, tuple[float, cairo.ImageSurface]] = {}
        self.pinching = False
        self.pending_scroll = None
        self.last_width = 0
        self.pointer = None
        self.tool = None  # None | "select" | "text"
        self.sel_page, self.sel_items, self.rubber, self.drag_off = None, [], None, None
        self.active_layer: dict[int, tuple] = {}
        self.undo_stack: list = []
        self.matches: list[tuple[int, tuple]] = []  # (page, rect in pt)
        self.match_pos = -1

        # ---- header
        self.wtitle = Adw.WindowTitle(title=title, subtitle=f"{source.n} pages")
        header = Adw.HeaderBar(title_widget=self.wtitle)
        zbox = Gtk.Box(css_classes=["linked"])
        b_out = Gtk.Button(icon_name="zoom-out-symbolic", tooltip_text="Zoom out (Ctrl+-)")
        b_out.connect("clicked", lambda *_: self.zoom_by(1 / 1.2))
        zmenu = Gio.Menu()
        zmenu.append("Fit width", "win.fit-width")
        zmenu.append("Fit page", "win.fit-page")
        zmenu.append("Actual size", "win.actual")
        self.zlabel = Gtk.MenuButton(label="100%", tooltip_text="Zoom", menu_model=zmenu)
        b_in = Gtk.Button(icon_name="zoom-in-symbolic", tooltip_text="Zoom in (Ctrl+=)")
        b_in.connect("clicked", lambda *_: self.zoom_by(1.2))
        for b in (b_out, self.zlabel, b_in):
            zbox.append(b)
        header.pack_start(zbox)
        self.undo_btn = Gtk.Button(icon_name="edit-undo-symbolic", tooltip_text="Undo (Ctrl+Z)",
                                   sensitive=False)
        self.undo_btn.connect("clicked", lambda *_: self.undo())
        header.pack_start(self.undo_btn)
        self.save_btn = Gtk.Button(label="Save", css_classes=["suggested-action"], visible=False,
                                   tooltip_text="Save changes to the cloud (Ctrl+S)")
        self.save_btn.connect("clicked", lambda *_: self.save())
        header.pack_start(self.save_btn)

        more = Gio.Menu()
        if on_export:
            more.append("Export as PDF…", "win.export")
        if on_open_external:
            more.append("Open in default app", "win.external")
        if source.has_ink and source.doc:
            more.append("Show annotations", "win.ink")
        header.pack_end(Gtk.MenuButton(icon_name="view-more-symbolic", menu_model=more,
                                       tooltip_text="More"))
        self.search_btn = Gtk.ToggleButton(icon_name="system-search-symbolic", tooltip_text="Search (Ctrl+F)")
        header.pack_end(self.search_btn)
        addp = Gtk.Button(icon_name="list-add-symbolic", tooltip_text="Add page after this one")
        addp.connect("clicked", lambda *_: self.add_page())
        header.pack_end(addp)
        pagesb = Gtk.Button(icon_name="view-grid-symbolic", tooltip_text="Page overview")
        pagesb.connect("clicked", lambda *_: self.page_overview())
        header.pack_end(pagesb)
        self.layers_btn = Gtk.MenuButton(icon_name="view-paged-symbolic", tooltip_text="Layers",
                                         popover=Gtk.Popover())
        self.layers_btn.get_popover().connect("show", lambda p: self.fill_layers(p))
        header.pack_end(self.layers_btn)
        conv = Gtk.Button(label="aA", tooltip_text="Convert handwriting to text")
        conv.add_css_class("convert-btn")
        conv.connect("clicked", lambda *_: self.convert())
        header.pack_end(conv)
        self.select_btn = Gtk.ToggleButton(icon_name="edit-select-symbolic",
                                           tooltip_text="Select strokes (drag a box)")
        self.select_btn.connect("toggled", lambda b: self.set_tool("select" if b.get_active() else None))
        header.pack_end(self.select_btn)
        self.text_btn = Gtk.ToggleButton(icon_name="insert-text-symbolic",
                                         tooltip_text="Typed text (click a page)")
        self.text_btn.connect("toggled", lambda b: self.set_tool("text" if b.get_active() else None))
        header.pack_end(self.text_btn)

        # ---- search bar
        self.search_bar = Gtk.SearchBar()
        sbox = Gtk.Box(spacing=6)
        self.search_entry = Gtk.SearchEntry(placeholder_text="Search text and handwriting", hexpand=True)
        self.search_entry.connect("search-changed", lambda *_: self.run_search())
        self.search_entry.connect("activate", lambda *_: self.next_match(1))
        self.search_info = Gtk.Label(css_classes=["dim-label"])
        prev = Gtk.Button(icon_name="go-up-symbolic", tooltip_text="Previous")
        prev.connect("clicked", lambda *_: self.next_match(-1))
        nxt = Gtk.Button(icon_name="go-down-symbolic", tooltip_text="Next")
        nxt.connect("clicked", lambda *_: self.next_match(1))
        self.hwr_btn = Gtk.Button(label="Search handwriting", tooltip_text=(
            "Recognize handwriting on every page (sent to the reMarkable cloud, like the official "
            "app) so it can be searched"))
        self.hwr_btn.connect("clicked", lambda *_: self.index_handwriting())
        for w in (self.search_entry, self.search_info, prev, nxt, self.hwr_btn):
            sbox.append(w)
        self.search_bar.set_child(Adw.Clamp(child=sbox, maximum_size=760))
        self.search_bar.connect_entry(self.search_entry)
        self.search_btn.bind_property("active", self.search_bar, "search-mode-enabled",
                                      GObject.BindingFlags.BIDIRECTIONAL)

        # ---- pages
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=SPACING,
                           halign=Gtk.Align.CENTER, margin_top=MARGIN, margin_bottom=MARGIN,
                           margin_start=MARGIN, margin_end=MARGIN)
        self.areas = []
        self.sw = Gtk.ScrolledWindow(child=self.box, kinetic_scrolling=True, css_classes=["pdf-canvas"],
                                     vexpand=True)
        self.vadj, self.hadj = self.sw.get_vadjustment(), self.sw.get_hadjustment()
        self.vadj.connect("value-changed", lambda *_: self._on_scroll())
        for adj in (self.vadj, self.hadj):
            adj.connect("changed", lambda *_: self._apply_pending_scroll())
        self.build_pages()

        pinch = Gtk.GestureZoom(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        pinch.connect("begin", self._pinch_begin)
        pinch.connect("scale-changed", self._pinch_changed)
        pinch.connect("end", self._pinch_end)
        pinch.connect("cancel", self._pinch_end)
        self.sw.add_controller(pinch)
        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL,
                                           propagation_phase=Gtk.PropagationPhase.CAPTURE)
        scroll.connect("scroll", self._ctrl_scroll)
        self.sw.add_controller(scroll)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", lambda c, x, y: setattr(self, "pointer", (x, y)))
        self.sw.add_controller(motion)

        # ---- selection action bar
        self.selbar = Gtk.Box(spacing=6, css_classes=["toolbar", "osd", "selbar"],
                              halign=Gtk.Align.CENTER, valign=Gtk.Align.END, margin_bottom=18)
        for label, icon, fn in [("Copy", "edit-copy-symbolic", self.copy_sel),
                                ("Cut", "edit-cut-symbolic", self.cut_sel),
                                ("Delete", "user-trash-symbolic", self.delete_sel),
                                ("Convert", None, self.convert),
                                ("Done", "object-select-symbolic", self.clear_sel)]:
            b = Gtk.Button(tooltip_text=label)
            b.set_child(Adw.ButtonContent(icon_name=icon, label=label) if icon else Gtk.Label(label="aA " + label))
            b.connect("clicked", lambda *_a, f=fn: f())
            self.selbar.append(b)
        self.selbar.set_visible(False)
        self.toasts = Adw.ToastOverlay()
        ov = Gtk.Overlay(child=self.sw)
        ov.add_overlay(self.selbar)
        self.toasts.set_child(ov)

        # ---- actions / keys
        for name, fn in [("fit-width", lambda: self.set_mode("fit-width")),
                         ("fit-page", lambda: self.set_mode("fit-page")),
                         ("actual", lambda: self.set_zoom(1.0)),
                         ("export", lambda: on_export and on_export(self, self.show_ink)),
                         ("external", lambda: on_open_external and on_open_external(self))]:
            act = Gio.SimpleAction(name=name)
            act.connect("activate", lambda *_a, f=fn: f())
            self.add_action(act)
        ink = Gio.SimpleAction.new_stateful("ink", None, GLib.Variant("b", True))
        ink.connect("activate", lambda a, _p: (a.set_state(GLib.Variant("b", not a.get_state())),
                                               self._set_ink(a.get_state().get_boolean())))
        self.add_action(ink)
        sc = Gtk.ShortcutController(scope=Gtk.ShortcutScope.GLOBAL)
        for accel, fn in [("<Control>equal", lambda: self.zoom_by(1.2)),
                          ("<Control>plus", lambda: self.zoom_by(1.2)),
                          ("<Control>minus", lambda: self.zoom_by(1 / 1.2)),
                          ("<Control>0", lambda: self.set_mode("fit-width")),
                          ("<Control>9", lambda: self.set_mode("fit-page")),
                          ("<Control>1", lambda: self.set_zoom(1.0)),
                          ("<Control>f", lambda: self.search_btn.set_active(True)),
                          ("<Control>z", self.undo), ("<Control>s", self.save),
                          ("<Control>c", self.copy_sel), ("<Control>x", self.cut_sel),
                          ("<Control>v", self.paste), ("Delete", self.delete_sel),
                          ("Escape", lambda: (self.clear_sel(), self.set_tool(None))),
                          ("<Control>w", self.close)]:
            sc.add_shortcut(Gtk.Shortcut(trigger=Gtk.ShortcutTrigger.parse_string(accel),
                                         action=Gtk.CallbackAction.new(lambda *_a, f=fn: (f(), True)[1])))
        self.add_controller(sc)
        self.connect("close-request", self._on_close)

        tv = Adw.ToolbarView(content=self.toasts)
        tv.add_top_bar(header)
        tv.add_top_bar(self.search_bar)
        self.set_content(tv)
        self._layout()
        self.add_tick_callback(self._tick)

    # ---- page widgets ----------------------------------------------------------------
    def build_pages(self):
        while (c := self.box.get_first_child()):
            self.box.remove(c)
        self.areas = []
        for i in range(self.src.n):
            a = Gtk.DrawingArea(css_classes=["pdf-page"], halign=Gtk.Align.CENTER)
            a.set_draw_func(self._draw, i)
            drag = Gtk.GestureDrag()
            drag.connect("drag-begin", self._drag_begin, i)
            drag.connect("drag-update", self._drag_update, i)
            drag.connect("drag-end", self._drag_end, i)
            a.add_controller(drag)
            self.box.append(a)
            self.areas.append(a)
        self.cache.clear()
        self.max_w = max(w for w, _ in self.src.sizes)
        self.max_h = max(h for _, h in self.src.sizes)
        self.wtitle.set_subtitle(f"{self.src.n} pages")

    def toast(self, msg, timeout=3):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(msg), timeout=timeout))

    # ---- zoom --------------------------------------------------------------------------
    def _fit(self, mode):
        w, h = self.sw.get_width(), self.sw.get_height()
        if w <= 1:
            return None
        zw = (w - 2 * MARGIN - 14) / self.max_w
        return zw if mode == "fit-width" else min(zw, (h - 2 * MARGIN) / min(self.max_h, self.max_w * 1.6))

    def _tick(self, *_):
        w = self.sw.get_width()
        if w != self.last_width:
            self.last_width = w
            if self.mode != "custom":
                z = self._fit(self.mode)
                if z:
                    self._apply_zoom(z, None)
        return GLib.SOURCE_CONTINUE

    def set_mode(self, mode):
        self.mode = mode
        z = self._fit(mode)
        if z:
            self._apply_zoom(z, None)

    def set_zoom(self, z, anchor=None):
        self.mode = "custom"
        self._apply_zoom(z, anchor)

    def zoom_by(self, f, anchor=None):
        self.set_zoom(self.zoom * f, anchor or self.pointer)

    def _apply_zoom(self, z, anchor):
        z = max(MIN_ZOOM, min(MAX_ZOOM, z))
        if abs(z - self.zoom) < 1e-4:
            return
        ax, ay = anchor if anchor else (self.sw.get_width() / 2,
                                        self.sw.get_height() / 2 if self.vadj.get_value() else 0)
        f = z / self.zoom
        cx, cy = self.hadj.get_value() + ax, self.vadj.get_value() + ay
        self.pending_scroll = (max(0, cx * f - ax), max(0, cy * f - ay))
        self.zoom = z
        self._layout()

    def _layout(self):
        for a, (w, h) in zip(self.areas, self.src.sizes):
            a.set_content_width(max(1, int(w * self.zoom)))
            a.set_content_height(max(1, int(h * self.zoom)))
        self.zlabel.set_label(f"{round(self.zoom * 100)}%")
        if not self.pinching:
            for a in self.areas:
                a.queue_draw()

    def _apply_pending_scroll(self):
        if self.pending_scroll:
            x, y = self.pending_scroll
            if self.vadj.get_upper() - self.vadj.get_page_size() >= y - 1:
                self.pending_scroll = None
            self.hadj.set_value(x)
            self.vadj.set_value(y)

    def _pinch_begin(self, g, _seq):
        self.pinching, self.zoom0 = True, self.zoom
        ok, x, y = g.get_bounding_box_center()
        self.pinch_anchor = (x, y) if ok else None

    def _pinch_changed(self, g, scale):
        self.mode = "custom"
        ok, x, y = g.get_bounding_box_center()
        self._apply_zoom(self.zoom0 * scale, (x, y) if ok else self.pinch_anchor)

    def _pinch_end(self, *_):
        self.pinching = False
        for i in self._visible_pages():
            self.areas[i].queue_draw()

    def _ctrl_scroll(self, ctrl, _dx, dy):
        if not ctrl.get_current_event_state() & Gdk.ModifierType.CONTROL_MASK:
            return False
        self.zoom_by(1.1 if dy < 0 else 1 / 1.1)
        return True

    def _set_ink(self, on):
        self.show_ink = on
        self.invalidate()

    def invalidate(self, i=None):
        if i is None:
            self.cache.clear()
            for a in self.areas:
                a.queue_draw()
        else:
            self.cache.pop(i, None)
            if i < len(self.areas):
                self.areas[i].queue_draw()

    # ---- paging / rendering --------------------------------------------------------------
    def _page_tops(self):
        y, tops = MARGIN, []
        for _, h in self.src.sizes:
            tops.append(y)
            y += h * self.zoom + SPACING
        return tops

    def _visible_pages(self, slack=None):
        v, ph = self.vadj.get_value(), self.vadj.get_page_size() or self.sw.get_height()
        slack = ph * 0.5 if slack is None else slack
        return [i for i, top in enumerate(self._page_tops())
                if top + self.src.sizes[i][1] * self.zoom >= v - slack and top <= v + ph + slack]

    def current_page(self) -> int:
        vis = self._visible_pages(slack=0)
        if not vis:
            return 0
        mid = self.vadj.get_value() + self.vadj.get_page_size() / 2
        tops = self._page_tops()
        return max((i for i in vis if tops[i] <= mid), default=vis[0])

    def scroll_to_page(self, i, y_pt=0.0):
        self.vadj.set_value(max(0, self._page_tops()[i] + y_pt * self.zoom - 40))

    def _on_scroll(self):
        if self.areas:
            self.wtitle.set_subtitle(f"Page {self.current_page() + 1} of {self.src.n}")
        for i in self._visible_pages():
            c = self.cache.get(i)
            if not c or abs(c[0] - self.zoom) > 1e-3:
                self.areas[i].queue_draw()

    def _render(self, i, scale):
        w, h = self.src.sizes[i]
        z = self.zoom * scale
        surf = cairo.ImageSurface(cairo.FORMAT_RGB24, max(1, int(w * z)), max(1, int(h * z)))
        cr = cairo.Context(surf)
        cr.set_source_rgb(1, 1, 1)
        cr.paint()
        cr.scale(z, z)
        self.src.render(i, cr, ink=self.show_ink)
        self.cache[i] = (self.zoom, surf)
        if len(self.cache) > CACHE_PAGES:
            vis = set(self._visible_pages())
            for k in sorted(self.cache, key=lambda k: -abs(k - i)):
                if len(self.cache) <= CACHE_PAGES:
                    break
                if k not in vis:
                    del self.cache[k]
        return surf

    def _draw(self, area, cr, width, height, i):
        cr.set_source_rgb(1, 1, 1)
        cr.paint()
        c = self.cache.get(i)
        fresh = c and abs(c[0] - self.zoom) < 1e-3
        if not fresh and not self.pinching and i in self._visible_pages():
            c = (self.zoom, self._render(i, area.get_scale_factor()))
        if c:
            surf = c[1]
            cr.save()
            cr.scale(width / surf.get_width(), height / surf.get_height())
            cr.set_source_surface(surf, 0, 0)
            cr.get_source().set_filter(cairo.FILTER_GOOD)
            cr.paint()
            cr.restore()
        self._draw_overlay(cr, i)

    def _to_widget(self, i):
        """cairo transform: tablet px -> widget coords for page i."""
        s, x0 = self.src.placement(i)
        m = cairo.Matrix()
        m.scale(self.zoom / s, self.zoom / s)
        m.translate(-x0, 0)
        return m

    def _px(self, i, x, y):
        s, x0 = self.src.placement(i)
        return x / self.zoom * s + x0, y / self.zoom * s

    def _draw_overlay(self, cr, i):
        # search hits
        for k, (pg, (x, y, w, h)) in enumerate(self.matches):
            if pg == i:
                cr.set_source_rgba(1, 0.8, 0.1, 0.55 if k == self.match_pos else 0.3)
                cr.rectangle(x * self.zoom, y * self.zoom, w * self.zoom, h * self.zoom)
                cr.fill()
        if self.sel_page != i:
            return
        cr.save()
        cr.transform(self._to_widget(i))
        s, _ = self.src.placement(i)
        lw = s / self.zoom
        if self.rubber:
            x0, y0, x1, y1 = self.rubber
            cr.set_source_rgba(*ACCENT, 0.12)
            cr.rectangle(min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))
            cr.fill_preserve()
            cr.set_source_rgba(*ACCENT, 0.9)
            cr.set_line_width(1.5 * lw)
            cr.set_dash([6 * lw, 4 * lw])
            cr.stroke()
        sel = self.selected_strokes()
        bb = _bbox(sel)
        if bb:
            dx, dy = self.drag_off or (0, 0)
            if self.drag_off:
                cr.save()
                cr.push_group()
                lines.render(cr, [_moved(st, dx, dy) for st in sel])
                cr.pop_group_to_source()
                cr.paint_with_alpha(0.6)
                cr.restore()
            pad = 12
            cr.set_source_rgba(*ACCENT, 0.95)
            cr.set_line_width(1.5 * lw)
            cr.set_dash([8 * lw, 5 * lw])
            cr.rectangle(bb[0] - pad + dx, bb[1] - pad + dy, bb[2] - bb[0] + 2 * pad, bb[3] - bb[1] + 2 * pad)
            cr.stroke()
        cr.restore()

    # ---- tools & selection -------------------------------------------------------------------
    def set_tool(self, tool):
        self.tool = tool
        for b, t in ((self.select_btn, "select"), (self.text_btn, "text")):
            if b.get_active() != (tool == t):
                b.set_active(tool == t)
        if tool != "select":
            self.clear_sel()

    def require_write(self, i=None) -> bool:
        if not (self.services and self.services.can_write()):
            self.toast("Changes are disabled until the sync check passes")
            return False
        if i is not None and not self.src.editable(i):
            self.toast("This page can't be edited (it has no page entry yet)")
            return False
        return True

    def selected_strokes(self):
        if self.sel_page is None:
            return []
        ids = set(self.sel_items)
        return [s for item, _, s in self.src.strokes(self.sel_page) if item in ids]

    def _drag_begin(self, g, x, y, i):
        if self.tool == "text":
            g.set_state(Gtk.EventSequenceState.CLAIMED)
            self.edit_text(i)
            return
        if self.tool != "select":
            g.set_state(Gtk.EventSequenceState.DENIED)
            return
        g.set_state(Gtk.EventSequenceState.CLAIMED)
        px, py = self._px(i, x, y)
        bb = _bbox(self.selected_strokes()) if self.sel_page == i else None
        if bb and bb[0] - 14 <= px <= bb[2] + 14 and bb[1] - 14 <= py <= bb[3] + 14:
            self.drag_off = (0, 0)
        else:
            if self.sel_page is not None and self.sel_page != i:
                old = self.sel_page
                self.sel_page = None
                self.areas[old].queue_draw()
            self.sel_page, self.sel_items, self.rubber = i, [], (px, py, px, py)
        self.drag_start = (px, py)

    def _drag_update(self, g, ox, oy, i):
        if self.tool != "select" or self.sel_page != i:
            return
        ok, sx, sy = g.get_start_point()
        px, py = self._px(i, sx + ox, sy + oy)
        if self.drag_off is not None:
            self.drag_off = (px - self.drag_start[0], py - self.drag_start[1])
        elif self.rubber:
            self.rubber = (self.rubber[0], self.rubber[1], px, py)
        self.areas[i].queue_draw()

    def _drag_end(self, g, ox, oy, i):
        if self.tool != "select" or self.sel_page != i:
            return
        if self.drag_off is not None:
            dx, dy = self.drag_off
            self.drag_off = None
            if abs(dx) + abs(dy) > 1:
                self.move_sel(dx, dy)
            self.areas[i].queue_draw()
            return
        if self.rubber:
            x0, y0, x1, y1 = self.rubber
            lo_x, hi_x, lo_y, hi_y = min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1)
            self.sel_items = [item for item, _, s in self.src.strokes(i)
                              if any(lo_x <= p.x <= hi_x and lo_y <= p.y <= hi_y for p in s.points)]
            self.rubber = None
            if self.sel_items and self.src.scene(i) is None and self.src.editable(i):
                # v5 page: upgrade so strokes get ids we can address
                if not self.require_write(i):
                    self.sel_items = []
                else:
                    self.push_undo(i)
                    self.src.edit_scene(i)
                    self.mark_modified()
                    self.sel_items = [item for item, _, s in self.src.strokes(i)
                                      if any(lo_x <= p.x <= hi_x and lo_y <= p.y <= hi_y for p in s.points)]
            self.selbar.set_visible(bool(self.sel_items))
            self.areas[i].queue_draw()

    def clear_sel(self):
        old = self.sel_page
        self.sel_page, self.sel_items, self.rubber, self.drag_off = None, [], None, None
        self.selbar.set_visible(False)
        if old is not None and old < len(self.areas):
            self.areas[old].queue_draw()

    # ---- edit operations ----------------------------------------------------------------------
    def push_undo(self, i=None):
        self.undo_stack.append(self.src.snapshot(i))
        self.undo_btn.set_sensitive(True)

    def mark_modified(self):
        self.save_btn.set_visible(self.src.modified)

    def undo(self):
        if not self.undo_stack:
            return
        snap = self.undo_stack.pop()
        n_before = self.src.n
        self.src.restore(snap)
        self.clear_sel()
        if self.src.n != n_before:
            self.build_pages()
            self._layout()
        self.invalidate()
        self.undo_btn.set_sensitive(bool(self.undo_stack))
        self.mark_modified()

    def move_sel(self, dx, dy):
        i = self.sel_page
        if not self.require_write(i):
            return
        self.push_undo(i)
        sc = self.src.edit_scene(i)
        a = self.src.author(sc)
        ids = set(self.sel_items)
        new_ids = []
        for lr in list(sc.lines):
            if lr.item in ids:
                sc.replace_stroke(a, lr.item, _moved(lr.stroke, dx, dy))
                new_ids.append(lr.item)
        self.sel_items = new_ids
        self.invalidate(i)
        self.mark_modified()

    def copy_sel(self):
        sel = self.selected_strokes()
        if not sel:
            return
        bb = _bbox(sel)
        _CLIPBOARD[:] = [_moved(s, 0, 0) for s in sel]
        # also offer an image to other apps
        pad = 20
        w, h = int(bb[2] - bb[0] + 2 * pad), int(bb[3] - bb[1] + 2 * pad)
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, max(1, w), max(1, h))
        cr = cairo.Context(surf)
        cr.translate(pad - bb[0], pad - bb[1])
        lines.render(cr, sel)
        import io
        buf = io.BytesIO()
        surf.write_to_png(buf)
        tex = Gdk.Texture.new_from_bytes(GLib.Bytes.new(buf.getvalue()))
        self.get_clipboard().set_content(Gdk.ContentProvider.new_for_value(tex))
        self.toast(f"Copied {len(sel)} stroke{'s' if len(sel) != 1 else ''}")

    def cut_sel(self):
        if self.selected_strokes():
            self.copy_sel()
            self.delete_sel()

    def delete_sel(self):
        i = self.sel_page
        if i is None or not self.sel_items or not self.require_write(i):
            return
        self.push_undo(i)
        sc = self.src.edit_scene(i)
        for item in self.sel_items:
            if any(lr.item == item for lr in sc.lines):
                sc.delete_stroke(item)
        self.clear_sel()
        self.invalidate(i)
        self.mark_modified()

    def paste(self):
        if not _CLIPBOARD:
            return
        i = self.sel_page if self.sel_page is not None else self.current_page()
        if not self.require_write(i):
            return
        self.push_undo(i)
        sc = self.src.edit_scene(i)
        a = self.src.author(sc)
        layer = self.active_layer.get(i) or sc.layers()[-1].node
        shift = 30 if self.sel_page == i else 0
        new = [sc.add_stroke(a, layer, _moved(s, shift, shift)) for s in _CLIPBOARD]
        self.set_tool("select")
        self.sel_page, self.sel_items = i, new
        self.selbar.set_visible(True)
        self.invalidate(i)
        self.mark_modified()

    def add_page(self):
        if not self.require_write():
            return
        cur = self.current_page()
        self.push_undo()
        k = self.src.add_page(cur)
        self.build_pages()
        self._layout()
        self.mark_modified()
        GLib.idle_add(lambda: (self.scroll_to_page(k), False)[1])
        self.toast(f"Added page {k + 1}")

    # ---- typed text ---------------------------------------------------------------------------
    def edit_text(self, i):
        if not self.require_write(i):
            return
        d = Adw.Dialog(title=f"Typed text — page {i + 1}", content_width=560, content_height=460)
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda *_: d.close())
        ok = Gtk.Button(label="Apply", css_classes=["suggested-action"])
        hb.pack_start(cancel)
        hb.pack_end(ok)
        tv.add_top_bar(hb)
        view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=12, bottom_margin=12,
                            left_margin=12, right_margin=12, css_classes=["typed-text"])
        view.get_buffer().set_text(self.src.plain_text(i))
        tv.set_content(Gtk.ScrolledWindow(child=view, vexpand=True))
        d.set_child(tv)

        def apply(*_):
            buf = view.get_buffer()
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            d.close()
            if text == self.src.plain_text(i):
                return
            self.set_text(i, text)
        ok.connect("clicked", apply)
        d.present(self)
        view.grab_focus()

    def set_text(self, i, text):
        self.push_undo(i)
        sc = self.src.edit_scene(i)
        sc.set_text(self.src.author(sc), text)
        self.invalidate(i)
        self.mark_modified()

    # ---- handwriting conversion ------------------------------------------------------------------
    def convert(self):
        if not self.services:
            return
        if self.sel_items:
            i, strokes = self.sel_page, self.selected_strokes()
        else:
            i = self.current_page()
            strokes = [s for _, _, s in self.src.strokes(i)]
        if not strokes:
            self.toast("No handwriting on this page")
            return
        self.toast("Converting handwriting…", timeout=2)
        sel_ids = list(self.sel_items)
        _bg(lambda: self.services.recognize(strokes),
            lambda jiix: self._convert_dialog(i, jiix, sel_ids),
            lambda e: self.toast(f"Conversion failed: {e}", timeout=6))

    def _convert_dialog(self, i, jiix, sel_ids):
        from .hwr import text_of
        text = text_of(jiix).strip()
        if not text:
            self.toast("No text recognized")
            return
        d = Adw.Dialog(title="Converted text", content_width=540, content_height=420)
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        tv.add_top_bar(hb)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_start=14,
                      margin_end=14, margin_bottom=14)
        view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=10, bottom_margin=10,
                            left_margin=10, right_margin=10, css_classes=["card"])
        view.get_buffer().set_text(text)
        box.append(Gtk.ScrolledWindow(child=view, vexpand=True))
        remove = Gtk.CheckButton(label="Remove the converted handwriting", active=False,
                                 visible=bool(sel_ids))
        box.append(remove)
        row = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        copyb = Gtk.Button(label="Copy")
        ins = Gtk.Button(label="Insert as typed text", css_classes=["suggested-action"])
        row.append(copyb)
        row.append(ins)
        box.append(row)
        tv.set_content(box)
        d.set_child(tv)

        def cur_text():
            b = view.get_buffer()
            return b.get_text(b.get_start_iter(), b.get_end_iter(), False)

        def do_copy(*_):
            self.get_clipboard().set(cur_text())
            self.toast("Text copied")

        def do_insert(*_):
            if not self.require_write(i):
                return
            old = self.src.plain_text(i)
            self.set_text(i, (old + "\n" if old and not old.endswith("\n") else old) + cur_text())
            if remove.get_active() and sel_ids:
                sc = self.src.edit_scene(i)
                for item in sel_ids:
                    if any(lr.item == item for lr in sc.lines):
                        sc.delete_stroke(item)
                self.clear_sel()
                self.invalidate(i)
            d.close()
        copyb.connect("clicked", do_copy)
        ins.connect("clicked", do_insert)
        d.present(self)

    # ---- layers -----------------------------------------------------------------------------------
    def fill_layers(self, pop):
        i = self.current_page()
        sc = self.src.scene(i)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_top=6,
                      margin_bottom=6, margin_start=6, margin_end=6, width_request=260)
        box.append(Gtk.Label(label=f"Layers — page {i + 1}", xalign=0, css_classes=["heading"],
                             margin_start=6, margin_bottom=4))
        layers = sc.layers() if sc else [scene.Layer(scene.LAYER1, "Layer 1", True)]
        active = self.active_layer.get(i) or layers[-1].node
        lb = Gtk.ListBox(css_classes=["boxed-list"], selection_mode=Gtk.SelectionMode.NONE)
        group = None
        for lay in reversed(layers):  # top layer first
            row = Adw.ActionRow(title=lay.label or "Layer", activatable=True)
            eye = Gtk.ToggleButton(icon_name="view-reveal-symbolic" if lay.visible else "view-conceal-symbolic",
                                   active=lay.visible, valign=Gtk.Align.CENTER, css_classes=["flat"],
                                   tooltip_text="Show / hide")
            eye.connect("toggled", lambda b, n=lay.node: self.layer_visible(i, n, b.get_active(), pop))
            row.add_prefix(eye)
            radio = Gtk.CheckButton(active=lay.node == active, valign=Gtk.Align.CENTER,
                                    tooltip_text="Paste into this layer")
            if group:
                radio.set_group(group)
            group = group or radio
            radio.connect("toggled", lambda b, n=lay.node: b.get_active() and self.active_layer.__setitem__(i, n))
            row.add_suffix(radio)
            ren = Gtk.Button(icon_name="document-edit-symbolic", valign=Gtk.Align.CENTER,
                             css_classes=["flat"], tooltip_text="Rename")
            ren.connect("clicked", lambda _b, n=lay.node, lbl=lay.label: (pop.popdown(),
                                                                         self.rename_layer(i, n, lbl)))
            row.add_suffix(ren)
            lb.append(row)
        box.append(lb)
        add = Gtk.Button(child=Adw.ButtonContent(icon_name="list-add-symbolic", label="New layer"),
                         css_classes=["flat"], margin_top=4)
        add.connect("clicked", lambda *_: (pop.popdown(), self.new_layer(i)))
        box.append(add)
        pop.set_child(box)

    def layer_visible(self, i, node, on, pop=None):
        if not self.require_write(i):
            return
        self.push_undo(i)
        sc = self.src.edit_scene(i)
        sc.update_layer(self.src.author(sc), node, visible=on)
        self.invalidate(i)
        self.mark_modified()

    def new_layer(self, i):
        if not self.require_write(i):
            return
        self.push_undo(i)
        sc = self.src.edit_scene(i)
        node = sc.add_layer(self.src.author(sc), f"Layer {len(sc.layers()) + 1}")
        self.active_layer[i] = node
        self.invalidate(i)
        self.mark_modified()
        self.toast(f"Added {sc.nodes[node].label} on page {i + 1}")

    def rename_layer(self, i, node, old):
        d = Adw.AlertDialog(heading="Rename layer")
        e = Gtk.Entry(text=old, activates_default=True)
        d.set_extra_child(e)
        d.add_response("cancel", "Cancel")
        d.add_response("ok", "Rename")
        d.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
        d.set_default_response("ok")

        def resp(_d, r):
            name = e.get_text().strip()
            if r == "ok" and name and name != old and self.require_write(i):
                self.push_undo(i)
                sc = self.src.edit_scene(i)
                sc.update_layer(self.src.author(sc), node, label=name)
                self.mark_modified()
        d.connect("response", resp)
        d.present(self)

    # ---- page overview ------------------------------------------------------------------------------
    def page_overview(self):
        d = Adw.Dialog(title="Pages", content_width=760, content_height=620)
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        addb = Gtk.Button(child=Adw.ButtonContent(icon_name="list-add-symbolic", label="Add page"))
        hb.pack_start(addb)
        tv.add_top_bar(hb)
        flow = Gtk.FlowBox(homogeneous=True, max_children_per_line=8, min_children_per_line=2,
                           selection_mode=Gtk.SelectionMode.NONE, row_spacing=14, column_spacing=14,
                           margin_top=14, margin_bottom=14, margin_start=14, margin_end=14,
                           valign=Gtk.Align.START)
        cur = self.current_page()
        thumbs = {}

        def make(i):
            b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            w, h = self.src.sizes[i]
            tw = 120
            th = int(tw * min(h / w, 1.6))
            area = Gtk.DrawingArea(content_width=tw, content_height=th, css_classes=["pdf-page"])

            def draw(_a, cr, aw, ah, *_x, i=i):
                cr.set_source_rgb(1, 1, 1)
                cr.paint()
                if i in thumbs:
                    cr.set_source_surface(thumbs[i], 0, 0)
                    cr.paint()
            area.set_draw_func(draw)
            b.append(area)
            b.append(Gtk.Label(label=str(i + 1), css_classes=["caption-heading" if i == cur else "caption"]))
            click = Gtk.GestureClick()
            click.connect("released", lambda *_a, i=i: (d.close(), self.scroll_to_page(i)))
            b.add_controller(click)
            flow.append(b)

            def render_thumb(i=i, area=area, tw=tw, th=th):
                surf = cairo.ImageSurface(cairo.FORMAT_RGB24, tw, th)
                cr = cairo.Context(surf)
                cr.set_source_rgb(1, 1, 1)
                cr.paint()
                cr.scale(tw / w, tw / w)
                self.src.render(i, cr, ink=self.show_ink)
                thumbs[i] = surf
                area.queue_draw()
                return False
            GLib.idle_add(render_thumb)
        for i in range(self.src.n):
            make(i)
        addb.connect("clicked", lambda *_: (d.close(), self.add_page()))
        tv.set_content(Gtk.ScrolledWindow(child=flow, vexpand=True))
        d.set_child(tv)
        d.present(self)

    # ---- search ---------------------------------------------------------------------------------------
    def run_search(self):
        q = self.search_entry.get_text().strip().lower()
        self.matches, self.match_pos = [], -1
        if not q:
            self.search_info.set_text("")
            self.invalidate_overlay()
            return
        from . import hwr
        lang = self.services.lang() if self.services else "en_US"
        missing = 0
        for i in range(self.src.n):
            if self.src.is_pdf_page(i):
                page = self.src.doc.get_page(self.src.refs[i].pdf_index)
                h = self.src.sizes[i][1]
                for r in page.find_text(q) or []:
                    self.matches.append((i, (r.x1, h - r.y2, r.x2 - r.x1, r.y2 - r.y1)))
            if q in self.src.plain_text(i).lower():
                sc = self.src.scene(i)
                s, x0 = self.src.placement(i)
                tx = (sc.text.x + lines.SCREEN_W / 2 - x0) / s
                self.matches.append((i, (tx, sc.text.y / s, sc.text.width / s, 40 / s)))
            strokes = [st for _, _, st in self.src.strokes(i)]
            if strokes:
                jiix = hwr.cached(strokes, lang)
                if jiix is None:
                    missing += 1
                    continue
                s, x0 = self.src.placement(i)
                for word, (x, y, w, h) in hwr.words(jiix):
                    if q in word.lower():
                        self.matches.append((i, ((x - x0) / s, y / s, w / s, h / s)))
        n = len(self.matches)
        self.search_info.set_text(f"{n} match{'es' if n != 1 else ''}"
                                  + (f" · {missing} page{'s' if missing != 1 else ''} not indexed" if missing else ""))
        self.hwr_btn.set_visible(missing > 0)
        if n:
            self.next_match(1)
        self.invalidate_overlay()

    def invalidate_overlay(self):
        for a in self.areas:
            a.queue_draw()

    def next_match(self, step):
        if not self.matches:
            return
        self.match_pos = (self.match_pos + step) % len(self.matches)
        i, (x, y, w, h) = self.matches[self.match_pos]
        self.scroll_to_page(i, y)
        self.invalidate_overlay()

    def index_handwriting(self):
        if not self.services:
            return
        todo = [i for i in range(self.src.n) if self.src.strokes(i)]
        self.hwr_btn.set_sensitive(False)
        prog = {"done": 0}

        def work():
            from . import hwr
            for i in todo:
                strokes = [st for _, _, st in self.src.strokes(i)]
                if hwr.cached(strokes, self.services.lang()) is None:
                    jiix = self.services.recognize(strokes)
                    if self.services.on_indexed:
                        self.services.on_indexed(self.src.refs[i].page_id, hwr.text_of(jiix))
                prog["done"] += 1
                GLib.idle_add(lambda: (self.search_info.set_text(
                    f"Recognizing handwriting… {prog['done']}/{len(todo)}"), False)[1])

        def done(_):
            self.hwr_btn.set_sensitive(True)
            self.run_search()

        def fail(e):
            self.hwr_btn.set_sensitive(True)
            self.toast(f"Handwriting search failed: {e}", timeout=6)
        _bg(work, done, fail)

    # ---- save / close ------------------------------------------------------------------------------
    def save(self, then=None):
        if not self.src.modified or not self.services:
            return
        self.save_btn.set_sensitive(False)
        self.save_btn.set_label("Saving…")

        def done(err):
            self.save_btn.set_sensitive(True)
            self.save_btn.set_label("Save")
            if err:
                self.toast(f"Save failed: {err}", timeout=8)
                return
            self.src.mark_saved()
            self.undo_stack.clear()
            self.undo_btn.set_sensitive(False)
            self.mark_modified()
            self.toast("Saved to the cloud")
            if then:
                then()
        self.services.save(self.src, done)

    def _on_close(self, *_):
        if not self.src.modified:
            return False
        d = Adw.AlertDialog(heading="Save changes?",
                            body="This document has unsaved edits.")
        d.add_response("cancel", "Cancel")
        d.add_response("discard", "Discard")
        d.add_response("save", "Save")
        d.set_response_appearance("discard", Adw.ResponseAppearance.DESTRUCTIVE)
        d.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
        d.set_default_response("save")

        def resp(_d, r):
            if r == "discard":
                self.src.dirty.clear()
                self.src.content_dirty = False
                self.close()
            elif r == "save":
                self.save(then=self.close)
        d.connect("response", resp)
        d.present(self)
        return True


CSS = """
.pdf-canvas { background-color: alpha(@window_fg_color, 0.08); }
.pdf-page { background: white; box-shadow: 0 1px 3px alpha(black, 0.25), 0 4px 14px alpha(black, 0.10); }
.convert-btn { font-family: serif; font-style: italic; font-weight: 600; }
.selbar { padding: 6px; border-radius: 14px; }
"""
