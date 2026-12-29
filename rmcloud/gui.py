"""rmcloud desktop app (GTK 4 + libadwaita). Original design; drives rmcloud.client.Cloud.

    rmcloud-gui            your account
    rmcloud-gui --demo     built-in mock cloud (nothing leaves your machine)
    rmcloud-gui --tk       legacy Tk interface
"""

from __future__ import annotations

import argparse
import math
import os
import shutil
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import settings as S
from .cli import CONNECT_URL, _download, _safe
from .client import Cloud, CloudError, Config

APP_ID = "io.github.rmcloud"
VIEWS = [("library", "My files", "folder-symbolic"),
         ("pinned", "Pinned", "starred-symbolic"),
         ("recent", "Recent", "document-open-recent-symbolic"),
         ("trash", "Trash", "user-trash-symbolic")]
TYPE_COLORS = {"pdf": (0.76, 0.25, 0.18), "epub": (0.23, 0.49, 0.35),
               "notebook": (0.24, 0.35, 0.60), "": (0.42, 0.45, 0.50)}
TILE_W, ART_H = 140, 168
THUMB_PDF_LIMIT = 25 * 1024 * 1024  # "auto" thumbnails download PDFs up to this size

CSS = """
@define-color accent_bg_color #d9643a;
@define-color accent_color #c4552d;
:root { --accent-bg-color: #d9643a; --accent-color: #c4552d; }
.tile-name { font-weight: 600; }
.crumb { padding: 2px 6px; min-height: 0; }
.crumb-current { font-weight: 700; }
flowboxchild { border-radius: 12px; padding: 8px; }
flowboxchild:selected { background-color: alpha(@accent_bg_color, 0.18); }
.sync-status { font-size: smaller; }
"""


def _ago(ms) -> str:
    try:
        secs = time.time() - int(ms) / 1000
    except (TypeError, ValueError):
        return ""
    for unit, n in (("year", 31536000), ("month", 2592000), ("day", 86400),
                    ("hour", 3600), ("minute", 60)):
        if secs >= n:
            k = int(secs // n)
            return f"{k} {unit}{'s' if k > 1 else ''} ago"
    return "just now"


def run_gtk(demo: bool):
    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    gi.require_version("Poppler", "0.18")
    import cairo
    from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango, Poppler

    from . import hwr, viewer
    from .pages import PageRef

    def bg(fn, done=None, fail=None):
        """Run fn on a thread; deliver the result on the GTK main loop."""
        def job():
            try:
                r = fn()
                if done:
                    GLib.idle_add(lambda: (done(r), False)[1])
            except Exception as e:  # noqa: BLE001 - shown to the user
                if fail:
                    GLib.idle_add(lambda e=e: (fail(e), False)[1])
        threading.Thread(target=job, daemon=True).start()

    # ---- tile artwork ----------------------------------------------------------------
    def rounded(cr, x, y, w, h, r):
        cr.new_sub_path()
        cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
        cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
        cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
        cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
        cr.close_path()

    def draw_folder(cr, w, h):
        x, y, fw, fh = 10, 34, w - 20, h - 56
        cr.set_source_rgb(0.91, 0.69, 0.29)
        rounded(cr, x, y - 12, fw * 0.45, 24, 5)
        cr.fill()
        cr.set_source_rgb(0.95, 0.77, 0.38)
        rounded(cr, x, y, fw, fh, 7)
        cr.fill()
        cr.set_source_rgba(1, 1, 1, 0.25)
        cr.rectangle(x + 1, y + 1, fw - 2, 6)
        cr.fill()

    def draw_page(cr, w, h, ftype, thumb):
        x, y, pw, ph, fold = 14, 6, w - 28, h - 12, 20
        cr.set_source_rgba(0, 0, 0, 0.12)
        rounded(cr, x + 2, y + 3, pw, ph, 3)
        cr.fill()
        cr.move_to(x, y)
        cr.line_to(x + pw - fold, y)
        cr.line_to(x + pw, y + fold)
        cr.line_to(x + pw, y + ph)
        cr.line_to(x, y + ph)
        cr.close_path()
        cr.set_source_rgb(0.99, 0.98, 0.97)
        cr.fill_preserve()
        if thumb is not None:
            cr.save()
            cr.clip()
            s = min(pw / thumb.get_width(), ph / thumb.get_height())
            cr.translate(x + (pw - thumb.get_width() * s) / 2, y)
            cr.scale(s, s)
            cr.set_source_surface(thumb, 0, 0)
            cr.paint()
            cr.restore()
        else:
            cr.new_path()
            if ftype == "notebook":
                cr.set_source_rgb(0.87, 0.89, 0.93)
                cr.set_line_width(1)
                for i in range(7):
                    cr.move_to(x + 10, y + 34 + i * 16)
                    cr.line_to(x + pw - 10, y + 34 + i * 16)
                cr.stroke()
                cr.set_source_rgb(0.24, 0.35, 0.60)
                cr.set_line_width(2)
                cr.move_to(x + 16, y + 66)
                cr.curve_to(x + 36, y + 40, x + 50, y + 86, x + pw - 22, y + 54)
                cr.stroke()
            else:
                cr.set_source_rgb(0.84, 0.82, 0.78)
                cr.set_line_width(3)
                for i in range(8):
                    lw = (pw - 28) * (0.55 if i % 3 == 2 else 1)
                    cr.move_to(x + 12, y + 30 + i * 12)
                    cr.line_to(x + 12 + lw, y + 30 + i * 12)
                cr.stroke()
        cr.move_to(x + pw - fold, y)
        cr.line_to(x + pw - fold, y + fold)
        cr.line_to(x + pw, y + fold)
        cr.close_path()
        cr.set_source_rgb(0.92, 0.90, 0.86)
        cr.fill()
        label = {"notebook": "NOTE"}.get(ftype, (ftype or "doc").upper())
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(9)
        tw = cr.text_extents(label).x_advance
        cr.set_source_rgb(*TYPE_COLORS.get(ftype, TYPE_COLORS[""]))
        rounded(cr, x + 8, y + ph - 24, tw + 10, 16, 3)
        cr.fill()
        cr.set_source_rgb(1, 1, 1)
        cr.move_to(x + 13, y + ph - 12.5)
        cr.show_text(label)

    # ---- main window ---------------------------------------------------------------------
    class Window(Adw.ApplicationWindow):
        def __init__(self, app):
            super().__init__(application=app, title="rmcloud", default_width=1120,
                             default_height=740)
            self.app = app
            self.cloud = Cloud(Config())
            self.settings = S.load(self.cloud.cfg)
            self.nodes: dict = {}
            self.view, self.folder = "library", ""
            self.busy = 0
            self.thumbs: dict[str, object] = {}
            self.thumb_pool = ThreadPoolExecutor(max_workers=3)
            self.sort_mode = "name"
            self.toasts = Adw.ToastOverlay()
            self.set_content(self.toasts)
            self._actions()
            self.apply_style()
            if self.cloud.cfg["device_token"]:
                self.show_main()
            else:
                self.show_login()

        # -- helpers
        def toast(self, msg, button=None, cb=None, timeout=4):
            t = Adw.Toast(title=GLib.markup_escape_text(msg), timeout=timeout)
            if button:
                t.set_button_label(button)
                t.connect("button-clicked", lambda *_: cb())
            self.toasts.add_toast(t)

        def apply_style(self):
            sm = Adw.StyleManager.get_default()
            sm.set_color_scheme({"light": Adw.ColorScheme.FORCE_LIGHT,
                                 "dark": Adw.ColorScheme.FORCE_DARK}.get(
                self.settings["color_scheme"], Adw.ColorScheme.DEFAULT))

        def set_busy(self, on: bool):
            self.busy += 1 if on else -1
            if hasattr(self, "sync_stack"):
                self.sync_stack.set_visible_child_name("spin" if self.busy > 0 else "btn")

        def _actions(self):
            def add(name, fn, param=True):
                a = Gio.SimpleAction(name=name, parameter_type=GLib.VariantType("s") if param else None)
                a.connect("activate", lambda _a, p: fn(p.get_string()) if param else fn())
                self.add_action(a)
            for name in ("open", "open-external", "export", "export-pdf", "revert", "rename", "move", "pin", "trash",
                         "restore"):
                add(name, getattr(self, "do_" + name.replace("-", "_")))
            add("import", self.do_import, False)
            add("new-folder", self.do_new_folder, False)
            add("sync", self.refresh, False)
            add("preferences", self.do_preferences, False)
            add("sign-out", self.do_sign_out, False)
            add("about", self.do_about, False)
            sort = Gio.SimpleAction.new_stateful("sort", GLib.VariantType("s"), GLib.Variant("s", "name"))
            sort.connect("activate", self._on_sort)
            self.add_action(sort)
            app = self.app
            for accel, action in [("<Control>o", "win.import"), ("<Control><Shift>n", "win.new-folder"),
                                  ("F5", "win.sync"), ("<Control>r", "win.sync"),
                                  ("<Control>comma", "win.preferences")]:
                app.set_accels_for_action(action, [accel])

        def _on_sort(self, action, value):
            action.set_state(value)
            self.sort_mode = value.get_string()
            self.render()

        # -- login
        def show_login(self):
            self.thumbs.clear()
            page = Adw.ToolbarView()
            page.add_top_bar(Adw.HeaderBar(show_title=False))
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14,
                          valign=Gtk.Align.CENTER, margin_start=24, margin_end=24)
            box.append(Gtk.Image(icon_name=APP_ID, pixel_size=96, halign=Gtk.Align.CENTER))
            box.append(Gtk.Label(label="Connect rmcloud", css_classes=["title-1"]))
            hint = Gtk.Label(use_markup=True, justify=Gtk.Justification.CENTER, wrap=True,
                             css_classes=["dim-label"])
            hint.set_markup(f'Get a one-time code at\n<a href="{CONNECT_URL}">'
                            'my.remarkable.com/device/desktop/connect</a>\nand enter it below.')
            box.append(hint)
            entry = Gtk.Entry(placeholder_text="one-time code", xalign=0.5, max_width_chars=14,
                              halign=Gtk.Align.CENTER, css_classes=["title-3"])
            box.append(entry)
            btn = Gtk.Button(label="Connect", css_classes=["suggested-action", "pill"],
                             halign=Gtk.Align.CENTER)
            box.append(btn)
            err = Gtk.Label(css_classes=["error"], wrap=True)
            box.append(err)

            def go(*_):
                code = entry.get_text().strip()
                if len(code) < 4:
                    err.set_text("Enter the code shown on the website.")
                    return
                btn.set_sensitive(False)
                err.set_text("")

                def work():
                    self.cloud.auth.register(code)
                    self.cloud.auth.user_token(force=True)

                def failed(e):
                    btn.set_sensitive(True)
                    err.set_text(str(e))
                bg(work, lambda _: self.show_main(), failed)
            btn.connect("clicked", go)
            entry.connect("activate", go)
            page.set_content(Adw.Clamp(child=box, maximum_size=420))
            self.toasts.set_child(page)
            entry.grab_focus()

        # -- main layout
        def show_main(self):
            split = Adw.OverlaySplitView(min_sidebar_width=200, max_sidebar_width=260)
            # sidebar
            sb = Adw.ToolbarView()
            brand = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER)
            brand.append(Gtk.Image(icon_name=APP_ID, pixel_size=22))
            brand.append(Gtk.Label(label="rmcloud", css_classes=["heading"]))
            sh = Adw.HeaderBar(title_widget=brand)
            sb.add_top_bar(sh)
            self.nav = Gtk.ListBox(css_classes=["navigation-sidebar"])
            for key, label, icon in VIEWS:
                row = Gtk.ListBoxRow()
                row.view_key = key
                hb = Gtk.Box(spacing=12, margin_start=6, margin_top=4, margin_bottom=4)
                hb.append(Gtk.Image(icon_name=icon))
                hb.append(Gtk.Label(label=label, xalign=0))
                row.set_child(hb)
                self.nav.append(row)
            self.nav.connect("row-selected", lambda lb, r: r and self.set_view(r.view_key))
            sb.set_content(self.nav)
            self.sync_label = Gtk.Label(xalign=0, wrap=True, margin_start=18, margin_bottom=12,
                                        margin_end=12, css_classes=["dim-label", "sync-status"])
            sb.add_bottom_bar(self.sync_label)
            split.set_sidebar(sb)

            # content
            tv = Adw.ToolbarView()
            hb = Adw.HeaderBar()
            self.up_btn = Gtk.Button(icon_name="go-up-symbolic", tooltip_text="Up one folder")
            self.up_btn.connect("clicked", lambda *_: self.go_up())
            hb.pack_start(self.up_btn)
            self.import_btn = Gtk.Button(child=Adw.ButtonContent(icon_name="list-add-symbolic",
                                                                 label="Import"),
                                         css_classes=["suggested-action"], action_name="win.import",
                                         tooltip_text="Import PDF or EPUB (Ctrl+O)")
            hb.pack_start(self.import_btn)
            self.folder_btn = Gtk.Button(icon_name="folder-new-symbolic", action_name="win.new-folder",
                                         tooltip_text="New folder (Ctrl+Shift+N)")
            hb.pack_start(self.folder_btn)
            self.crumbs = Gtk.Box(spacing=2)
            hb.set_title_widget(self.crumbs)
            menu = Gio.Menu()
            sortm = Gio.Menu()
            sortm.append("Name", "win.sort::name")
            sortm.append("Last modified", "win.sort::modified")
            menu.append_section("Sort by", sortm)
            m2 = Gio.Menu()
            m2.append("Preferences", "win.preferences")
            m2.append("About rmcloud", "win.about")
            m2.append("Sign out", "win.sign-out")
            menu.append_section(None, m2)
            hb.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu,
                                       tooltip_text="Menu"))
            self.sync_stack = Gtk.Stack()
            self.sync_stack.add_named(Gtk.Button(icon_name="view-refresh-symbolic",
                                                 action_name="win.sync", tooltip_text="Sync (F5)"), "btn")
            self.sync_stack.add_named(Adw.Spinner(), "spin")
            hb.pack_end(self.sync_stack)
            search_btn = Gtk.ToggleButton(icon_name="system-search-symbolic", tooltip_text="Search")
            hb.pack_end(search_btn)
            tv.add_top_bar(hb)
            self.search_bar = Gtk.SearchBar()
            self.search_entry = Gtk.SearchEntry(placeholder_text="Search all documents")
            self.search_entry.connect("search-changed", lambda *_: self.render())
            self.search_bar.set_child(Adw.Clamp(child=self.search_entry, maximum_size=480))
            self.search_bar.connect_entry(self.search_entry)
            self.search_bar.set_key_capture_widget(self)
            search_btn.bind_property("active", self.search_bar, "search-mode-enabled",
                                     GObject_BIDIR)
            tv.add_top_bar(self.search_bar)

            self.flow = Gtk.FlowBox(homogeneous=True, selection_mode=Gtk.SelectionMode.SINGLE,
                                    activate_on_single_click=False, valign=Gtk.Align.START,
                                    max_children_per_line=40, column_spacing=10, row_spacing=10,
                                    margin_top=18, margin_bottom=24, margin_start=18, margin_end=18)
            self.flow.connect("child-activated", lambda fb, ch: self.do_open(ch.node_id))
            click = Gtk.GestureClick(button=3)
            click.connect("pressed", lambda g, n, x, y: self.context_menu(x, y))
            self.flow.add_controller(click)
            press = Gtk.GestureLongPress(touch_only=True)
            press.connect("pressed", lambda g, x, y: self.context_menu(x, y))
            self.flow.add_controller(press)
            keys = Gtk.EventControllerKey()
            keys.connect("key-pressed", self._on_key)
            self.flow.add_controller(keys)
            self.empty = Adw.StatusPage()
            self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
            self.stack.add_named(Gtk.ScrolledWindow(child=self.flow, vexpand=True), "grid")
            self.stack.add_named(self.empty, "empty")
            bgclick = Gtk.GestureClick(button=3)
            bgclick.connect("pressed", lambda g, n, x, y: self.empty_menu(g.get_widget(), x, y))
            self.empty.add_controller(bgclick)
            tv.set_content(self.stack)
            split.set_content(tv)
            self.toasts.set_child(split)
            self.nav.select_row(self.nav.get_row_at_index(0))
            self.refresh()

        # -- data
        def refresh(self):
            self.set_busy(True)

            def done(res):
                self.set_busy(False)
                root, _, nodes = res
                self.nodes = nodes
                if self.folder and self.folder not in nodes:
                    self.folder = ""
                gen = (root or {}).get("generation", 0)
                mode = self.cloud.hash_mode or "unverified, changes disabled"
                self.sync_label.set_text(f"Synced {time.strftime('%H:%M')} · {len(nodes)} items\n"
                                         f"generation {gen}\n{mode}")
                self._update_actions()
                self.render()
                self.queue_thumbs()

            def fail(e):
                self.set_busy(False)
                self.toast(f"Sync failed: {e}", "Retry", self.refresh, timeout=0)
            bg(self.cloud.load, done, fail)

        def mutate(self, label, fn, undo=None):
            if not self.cloud.hash_mode and not os.environ.get("RMCLOUD_HASH_MODE"):
                self.toast("Changes are disabled until the sync check passes")
                return
            self.set_busy(True)

            def done(_):
                self.set_busy(False)
                self.toast(label, "Undo" if undo else None, undo)
                self.refresh()

            def fail(e):
                self.set_busy(False)
                self.toast(f"{label} failed: {e}", timeout=0)
            bg(fn, done, fail)

        def _update_actions(self):
            writable = self.view == "library" and bool(self.cloud.hash_mode)
            for name in ("import", "new-folder"):
                self.lookup_action(name).set_enabled(writable)
            self.up_btn.set_visible(self.view == "library" and bool(self.folder))

        # -- thumbnails
        def queue_thumbs(self):
            """First-page previews for PDFs and notebooks.

            Order: memory -> disk thumbnail cache (instant, survives restarts) -> render from
            downloaded files (or download them when the "PDF thumbnails" setting is on).
            """
            from . import thumbcache
            policy = self.settings["thumb_fetch"]
            tmpl_on = bool(self.settings["templates"])
            for n in self.nodes.values():
                if n.file_type not in ("pdf", "notebook") or n.id in self.thumbs or n.parent == "trash":
                    continue
                k = thumbcache.key(n.entry.hash, tmpl_on)
                needed = [e for e in n.index.entries
                          if e.path.endswith((".content", ".pdf")) or e.path.endswith(".rm")]
                pdf = n.index.get(f"{n.id}.pdf")
                if policy == "all":
                    can_render = bool(needed)
                elif policy == "auto":  # notebooks are tiny; PDFs only up to a size limit
                    can_render = bool(needed) and (n.file_type == "notebook" or
                                                   (pdf is not None and pdf.size <= THUMB_PDF_LIMIT))
                else:
                    can_render = False
                if not can_render:  # fall back to whatever is already downloaded
                    can_render = bool(needed) and all(self.cloud.is_cached(e) for e in needed
                                                      if not e.path.endswith(".rm"))
                    if n.file_type == "notebook" and not any(self.cloud.is_cached(e) for e in needed
                                                             if e.path.endswith(".rm")):
                        can_render = False
                self.thumbs[n.id] = None  # in progress

                def job(n=n, k=k, can_render=can_render):
                    surf = thumbcache.load(k)
                    if surf is None and can_render:
                        try:
                            surf = self.load_source(n, first_page_only=True).thumbnail(2 * (TILE_W - 28))
                            thumbcache.save(k, surf)
                        except Exception:  # noqa: BLE001 - keep the generic icon
                            surf = None
                    if surf is None:
                        self.thumbs.pop(n.id, None)
                        return
                    GLib.idle_add(lambda: (self._set_thumb(n.id, surf), False)[1])
                self.thumb_pool.submit(job)

        def _set_thumb(self, nid, surf):
            self.thumbs[nid] = surf
            child = getattr(self, "tile_by_id", {}).get(nid)
            if child:
                child.art.queue_draw()

        # -- navigation
        def set_view(self, key):
            self.view = key
            if key != "library":
                self.folder = ""
            self._update_actions()
            self.render()

        def open_folder(self, fid):
            self.view, self.folder = "library", fid
            row = self.nav.get_row_at_index(0)
            if self.nav.get_selected_row() is not row:
                self.nav.select_row(row)
            self._update_actions()
            self.render()

        def go_up(self):
            n = self.nodes.get(self.folder)
            self.open_folder(n.parent if n and n.parent != "trash" else "")

        def _on_key(self, _c, keyval, _code, state):
            child = (self.flow.get_selected_children() or [None])[0]
            if keyval == Gdk.KEY_BackSpace:
                self.go_up()
                return True
            if child and keyval == Gdk.KEY_Delete:
                self.do_trash(child.node_id)
                return True
            if child and keyval == Gdk.KEY_F2:
                self.do_rename(child.node_id)
                return True
            return False

        def render_crumbs(self):
            while (c := self.crumbs.get_first_child()):
                self.crumbs.remove(c)
            if self.search_entry.get_text().strip():
                self.crumbs.append(Gtk.Label(label="Search results", css_classes=["crumb-current"]))
                return
            if self.view != "library":
                title = next(lbl for k, lbl, _ in VIEWS if k == self.view)
                self.crumbs.append(Gtk.Label(label=title, css_classes=["crumb-current"]))
                return
            chain, cur, seen = [], self.nodes.get(self.folder), set()
            while cur and cur.id not in seen:
                seen.add(cur.id)
                chain.append(cur)
                cur = self.nodes.get(cur.parent)
            parts = [("", "My files")] + [(n.id, n.name) for n in reversed(chain)]
            if len(parts) > 4:
                parts = parts[:1] + [(parts[-3][0], "…")] + parts[-2:]
            for i, (fid, name) in enumerate(parts):
                if i:
                    self.crumbs.append(Gtk.Image(icon_name="go-next-symbolic", css_classes=["dim-label"]))
                if i == len(parts) - 1:
                    lbl = Gtk.Label(label=name, css_classes=["crumb-current"],
                                    ellipsize=Pango.EllipsizeMode.END, max_width_chars=28)
                    self.crumbs.append(lbl)
                else:
                    b = Gtk.Button(label=name, css_classes=["flat", "crumb"])
                    b.connect("clicked", lambda _b, f=fid: self.open_folder(f))
                    self.crumbs.append(b)

        def visible(self):
            q = self.search_entry.get_text().strip().lower()
            ns = list(self.nodes.values())
            key_mod = (lambda n: -int(n.metadata.get("lastModified") or 0))
            if q:
                hw = hwr.index_load()
                ns = [n for n in ns if n.parent != "trash" and (
                    q in n.name.lower() or any(q in t.lower() for t in hw.get(n.id, {}).values()))]
            elif self.view == "library":
                ns = [n for n in ns if n.parent == self.folder]
            elif self.view == "trash":
                ns = [n for n in ns if n.parent == "trash"]
            elif self.view == "pinned":
                ns = [n for n in ns if n.metadata.get("pinned") and n.parent != "trash"]
            elif self.view == "recent":
                return sorted((n for n in ns if not n.is_folder and n.parent != "trash"),
                              key=key_mod)[:40]
            if self.sort_mode == "modified":
                ns.sort(key=lambda n: (not n.is_folder, key_mod(n)))
            else:
                ns.sort(key=lambda n: (not n.is_folder, n.name.lower()))
            return ns

        def render(self):
            if not hasattr(self, "flow"):
                return
            self.render_crumbs()
            self.flow.remove_all()
            self.tile_by_id = {}
            items = self.visible()
            for n in items:
                ch = self.make_tile(n)
                self.flow.append(ch)
                self.tile_by_id[n.id] = ch
            if items:
                self.stack.set_visible_child_name("grid")
            else:
                q = self.search_entry.get_text().strip()
                icon, title, desc = {
                    "trash": ("user-trash-symbolic", "Trash is empty", None),
                    "pinned": ("starred-symbolic", "Nothing pinned", "Pin documents from their right-click menu."),
                    "recent": ("document-open-recent-symbolic", "No recent documents", None),
                }.get(self.view, ("folder-open-symbolic", "This folder is empty",
                                  "Import PDF or EPUB files, or create a folder."))
                if q:
                    icon, title, desc = "system-search-symbolic", "No results", f"Nothing matches “{q}”."
                self.empty.set_icon_name(icon)
                self.empty.set_title(title)
                self.empty.set_description(desc)
                self.stack.set_visible_child_name("empty")

        def make_tile(self, n):
            ch = Gtk.FlowBoxChild()
            ch.node_id = n.id
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, width_request=TILE_W)
            art = Gtk.DrawingArea(content_width=TILE_W, content_height=ART_H)

            def draw(_a, cr, w, h, *_):
                if n.is_folder:
                    draw_folder(cr, w, h)
                else:
                    draw_page(cr, w, h, n.file_type, self.thumbs.get(n.id))
                if n.metadata.get("pinned"):
                    cr.set_source_rgb(0.85, 0.39, 0.23)
                    cx, cy, r = w - 16, 14, 8
                    for k in range(10):
                        a = -math.pi / 2 + k * math.pi / 5
                        rr = r if k % 2 == 0 else r * 0.45
                        (cr.move_to if k == 0 else cr.line_to)(cx + rr * math.cos(a), cy + rr * math.sin(a))
                    cr.close_path()
                    cr.fill()
            art.set_draw_func(draw)
            ch.art = art
            box.append(art)
            box.append(Gtk.Label(label=n.name, xalign=0, ellipsize=Pango.EllipsizeMode.END,
                                 max_width_chars=16, css_classes=["tile-name"], tooltip_text=n.name,
                                 margin_start=8))
            if n.is_folder:
                k = sum(1 for m in self.nodes.values() if m.parent == n.id)
                sub = f"{k} item{'s' if k != 1 else ''}"
            else:
                sub = _ago(n.metadata.get("lastModified"))
            box.append(Gtk.Label(label=sub, xalign=0, css_classes=["dim-label", "caption"],
                                 margin_start=8))
            ch.set_child(box)
            return ch

        # -- menus
        def _popover(self, model, widget, x, y):
            pop = Gtk.PopoverMenu.new_from_model(model)
            pop.set_parent(widget)
            pop.set_has_arrow(False)
            rect = Gdk.Rectangle()
            rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
            pop.set_pointing_to(rect)
            pop.connect("closed", lambda p: GLib.idle_add(lambda: (p.unparent(), False)[1]))
            pop.popup()

        def empty_menu(self, widget, x, y):
            m = Gio.Menu()
            if self.view == "library":
                m.append("Import…", "win.import")
                m.append("New folder…", "win.new-folder")
            m.append("Sync now", "win.sync")
            self._popover(m, widget, x, y)

        def context_menu(self, x, y):
            ch = self.flow.get_child_at_pos(int(x), int(y))
            if not ch:
                return self.empty_menu(self.flow, x, y)
            self.flow.select_child(ch)
            nid = ch.node_id
            n = self.nodes[nid]

            def item(menu, label, action):
                it = Gio.MenuItem.new(label, None)
                it.set_action_and_target_value(f"win.{action}", GLib.Variant("s", nid))
                menu.append_item(it)
            m = Gio.Menu()
            if n.parent == "trash":
                s1 = Gio.Menu()
                item(s1, "Restore to My files", "restore")
                m.append_section(None, s1)
            else:
                s1 = Gio.Menu()
                item(s1, "Open", "open")
                if not n.is_folder:
                    other = "built-in viewer" if self.settings["open_pdf_with"] == "system" else "default app"
                    if n.file_type in ("pdf", "notebook"):
                        item(s1, f"Open in {'default app' if n.file_type == 'notebook' else other}",
                             "open-external")
                        item(s1, "Export as PDF…", "export-pdf")
                    item(s1, "Export original…" if n.file_type != "notebook" else "Export raw files…",
                         "export")
                m.append_section(None, s1)
                s2 = Gio.Menu()
                item(s2, "Rename…", "rename")
                item(s2, "Move to…", "move")
                item(s2, "Unpin" if n.metadata.get("pinned") else "Pin", "pin")
                m.append_section(None, s2)
                s3 = Gio.Menu()
                if self.cloud.can_revert(nid):
                    item(s3, "Revert to previous version", "revert")
                item(s3, "Move to trash", "trash")
                m.append_section(None, s3)
            self._popover(m, self.flow, x, y)

        # -- open / export
        def load_source(self, n, first_page_only=False):
            """Blocking: fetch a document and build a viewer.DocSource (PDF + ink, or notebook)."""
            from .pages import layout
            content, pdf, rm = self.cloud.document_parts(n, first_page_only)
            npdf = 0
            if pdf:
                npdf = Poppler.Document.new_from_bytes(GLib.Bytes.new(pdf), None).get_n_pages()
            refs = layout(content, npdf)
            if first_page_only:
                refs = refs[:1]
            if not refs and not pdf:
                refs = [PageRef(None, None)]
            from .scene import author_uuid_from_config
            src = viewer.DocSource(pdf, refs, rm, content, author_uuid_from_config(self.cloud.cfg))
            src.show_templates = bool(self.settings["templates"])
            return src

        def viewer_services(self, n):
            win = self

            class Services:
                on_indexed = staticmethod(lambda page_id, text: hwr.index_put(n.id, page_id or "", text))

                @staticmethod
                def can_write():
                    return bool(win.cloud.hash_mode or os.environ.get("RMCLOUD_HASH_MODE"))

                @staticmethod
                def lang():
                    return win.settings["hwr_lang"]

                @staticmethod
                def recognize(strokes):
                    return hwr.recognize(win.cloud, strokes, win.settings["hwr_lang"])

                @staticmethod
                def save(src, done):
                    node = win.nodes.get(n.id, n)
                    bg(lambda: win.cloud.save_document(node, src.to_files(n.id)),
                       lambda _: (done(None), win.refresh()), done)
            return Services()

        def do_open(self, nid, invert=False):
            n = self.nodes.get(nid)
            if not n:
                return
            if n.is_folder:
                if n.parent != "trash":
                    self.open_folder(nid)
                return
            builtin = self.settings["open_pdf_with"] == "builtin"
            if invert:
                builtin = not builtin
            if n.file_type == "notebook" or (n.file_type == "pdf" and builtin):
                self.set_busy(True)

                def done(src):
                    self.set_busy(False)
                    self.thumbs.pop(nid, None)
                    self.queue_thumbs()
                    viewer.DocViewer(
                        self.app, src, n.name, self.settings["default_zoom"],
                        on_open_external=lambda w: self.launch_source(n, src, w.show_ink, w),
                        on_export=lambda w, ink: self.export_pdf_dialog(n, src, ink, w),
                        services=self.viewer_services(n)).present()

                def fail(e):
                    self.set_busy(False)
                    self.toast(f"Can't open “{n.name}”: {e}")
                bg(lambda: self.load_source(n), done, fail)
                return
            # EPUB, or PDF set to open externally
            self.set_busy(True)

            def fetch():
                if n.file_type == "pdf":
                    return self.load_source(n)
                tmp = Path(tempfile.mkdtemp(prefix="rmcloud-"))
                _download(self.cloud, n, self.nodes, tmp, raw=False)
                return tmp / f"{_safe(n.name)}.{n.file_type}"

            def opened(r):
                self.set_busy(False)
                if isinstance(r, Path):
                    self.launch_path(r)
                else:
                    self.launch_source(n, r, True)

            def fail(e):
                self.set_busy(False)
                self.toast(f"Download failed: {e}")
            bg(fetch, opened, fail)

        def do_open_external(self, nid):
            self.do_open(nid, invert=True)

        def launch_path(self, path: Path, parent=None):
            launcher = Gtk.FileLauncher.new(Gio.File.new_for_path(str(path)))

            def done(l, res):
                try:
                    l.launch_finish(res)
                except GLib.Error as e:
                    if not e.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                        self.toast(f"Couldn't open: {e.message}")
            launcher.launch(parent or self, None, done)

        def launch_source(self, n, src, ink=True, parent=None):
            """Hand a PDF (with tablet ink burned in, if any) to the system's default app."""
            out = Path(tempfile.mkdtemp(prefix="rmcloud-")) / f"{_safe(n.name)}.pdf"
            if src.has_ink and ink or not src.pdf:
                src.export_pdf(str(out), ink=ink)
            else:
                out.write_bytes(src.pdf)
            self.launch_path(out, parent)

        def export_pdf_dialog(self, n, src, ink=True, parent=None):
            dlg = Gtk.FileDialog(title=f"Export “{n.name}” as PDF", modal=True,
                                 initial_name=f"{_safe(n.name)}.pdf")

            def chosen(d, res):
                try:
                    f = d.save_finish(res)
                except GLib.Error:
                    return
                path = f.get_path()
                self.set_busy(True)
                bg(lambda: src.export_pdf(path, ink=ink),
                   lambda _: (self.set_busy(False), self.toast(f"Saved {Path(path).name}")),
                   lambda e: (self.set_busy(False), self.toast(f"Export failed: {e}")))
            dlg.save(parent or self, None, chosen)

        def do_export_pdf(self, nid):
            n = self.nodes[nid]
            self.set_busy(True)
            bg(lambda: self.load_source(n),
               lambda src: (self.set_busy(False), self.export_pdf_dialog(n, src, True)),
               lambda e: (self.set_busy(False), self.toast(f"Export failed: {e}")))

        def do_export(self, nid):
            n = self.nodes[nid]
            dlg = Gtk.FileDialog(title=f"Export original of “{n.name}”", modal=True)

            def chosen(d, res):
                try:
                    folder = d.select_folder_finish(res)
                except GLib.Error:
                    return
                dest = Path(folder.get_path())
                self.set_busy(True)
                bg(lambda: _download(self.cloud, n, self.nodes, dest, raw=n.file_type == "notebook"),
                   lambda _: (self.set_busy(False), self.toast(f"Exported to {dest}")),
                   lambda e: (self.set_busy(False), self.toast(f"Export failed: {e}")))
            dlg.select_folder(self, None, chosen)

        # -- changes
        def do_import(self):
            dlg = Gtk.FileDialog(title="Import documents", modal=True)
            filters = Gio.ListStore.new(Gtk.FileFilter)
            for name, pats in [("PDF and EPUB", ["*.pdf", "*.epub"]), ("PDF", ["*.pdf"]),
                               ("EPUB", ["*.epub"])]:
                f = Gtk.FileFilter(name=name)
                for p in pats:
                    f.add_suffix(p[2:])
                filters.append(f)
            dlg.set_filters(filters)
            parent = self.folder

            def chosen(d, res):
                try:
                    files = d.open_multiple_finish(res)
                except GLib.Error:
                    return
                paths = [Path(files.get_item(i).get_path()) for i in range(files.get_n_items())]
                if not paths:
                    return

                def work():
                    for p in paths:
                        self.cloud.upload_into(p, parent)
                self.mutate(f"Imported {len(paths)} file{'s' if len(paths) > 1 else ''}", work)
            dlg.open_multiple(self, None, chosen)

        def ask_name(self, heading, initial, verb, cb):
            d = Adw.AlertDialog(heading=heading)
            e = Gtk.Entry(text=initial, activates_default=True)
            d.set_extra_child(e)
            d.add_response("cancel", "Cancel")
            d.add_response("ok", verb)
            d.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
            d.set_default_response("ok")
            d.set_close_response("cancel")
            d.connect("response", lambda _d, r: r == "ok" and e.get_text().strip()
                      and cb(e.get_text().strip()))
            d.present(self)
            e.grab_focus()

        def do_new_folder(self):
            parent = self.folder
            self.ask_name("New folder", "", "Create",
                          lambda name: self.mutate(f"Created “{name}”",
                                                   lambda: self.cloud.mkdir_in(parent, name)))

        def do_rename(self, nid):
            n = self.nodes[nid]
            old = n.name
            self.ask_name("Rename", old, "Rename", lambda name: name != old and self.mutate(
                f"Renamed to “{name}”", lambda: self.cloud.rename(nid, name),
                undo=lambda: self.mutate("Rename undone", lambda: self.cloud.rename(nid, old))))

        def do_pin(self, nid):
            n = self.nodes[nid]
            on = not n.metadata.get("pinned")
            self.mutate("Pinned" if on else "Unpinned", lambda: self.cloud.set_pinned(nid, on))

        def do_trash(self, nid):
            n = self.nodes[nid]
            if n.parent == "trash":
                return
            old = n.parent
            self.mutate(f"Moved “{n.name}” to trash", lambda: self.cloud.trash(nid),
                        undo=lambda: self.mutate("Restored", lambda: self.cloud.set_parent(nid, old)))

        def do_revert(self, nid):
            n = self.nodes[nid]
            d = Adw.AlertDialog(heading=f"Revert “{n.name}”?",
                                body="The document goes back to how it was before your last save from "
                                     "this computer.")
            d.add_response("cancel", "Cancel")
            d.add_response("revert", "Revert")
            d.set_response_appearance("revert", Adw.ResponseAppearance.DESTRUCTIVE)
            d.connect("response", lambda _d, r: r == "revert" and self.mutate(
                f"Reverted “{n.name}”", lambda: self.cloud.revert_document(nid)))
            d.present(self)

        def do_restore(self, nid):
            self.mutate("Restored to My files", lambda: self.cloud.set_parent(nid, ""))

        def do_move(self, nid):
            n = self.nodes[nid]
            d = Adw.Dialog(title=f"Move “{n.name}”", content_width=380, content_height=480)
            tv = Adw.ToolbarView()
            hb = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
            cancel = Gtk.Button(label="Cancel")
            cancel.connect("clicked", lambda *_: d.close())
            hb.pack_start(cancel)
            ok = Gtk.Button(label="Move here", css_classes=["suggested-action"])
            hb.pack_end(ok)
            tv.add_top_bar(hb)
            lb = Gtk.ListBox(css_classes=["navigation-sidebar"])

            def add(fid, name, depth):
                row = Gtk.ListBoxRow()
                row.fid = fid
                b = Gtk.Box(spacing=8, margin_start=8 + depth * 18, margin_top=3, margin_bottom=3)
                b.append(Gtk.Image(icon_name="folder-symbolic"))
                b.append(Gtk.Label(label=name, xalign=0, ellipsize=Pango.EllipsizeMode.END))
                row.set_child(b)
                lb.append(row)

            def walk(pid, depth):
                for f in sorted((m for m in self.nodes.values()
                                 if m.is_folder and m.parent == pid and m.id != nid),
                                key=lambda m: m.name.lower()):
                    add(f.id, f.name, depth)
                    walk(f.id, depth + 1)
            add("", "My files", 0)
            walk("", 1)
            lb.select_row(lb.get_row_at_index(0))
            tv.set_content(Gtk.ScrolledWindow(child=lb, vexpand=True))
            d.set_child(tv)
            old = n.parent

            def go(*_):
                row = lb.get_selected_row()
                d.close()
                if row and row.fid != old:
                    dest = row.fid
                    self.mutate(f"Moved “{n.name}”", lambda: self.cloud.set_parent(nid, dest),
                                undo=lambda: self.mutate("Move undone",
                                                         lambda: self.cloud.set_parent(nid, old)))
            ok.connect("clicked", go)
            lb.connect("row-activated", go)
            d.present(self)

        # -- app
        def do_preferences(self):
            def changed(key):
                if key == "color_scheme":
                    self.apply_style()
                elif key in ("templates", "thumbcache"):
                    self.thumbs.clear()
                    self.render()
                    self.queue_thumbs()
                elif key == "thumb_fetch":
                    self.queue_thumbs()
                elif key == "file_dialog":
                    self.toast("The new file chooser is used after restarting rmcloud")
            S.build_dialog(self, self.cloud, self.settings, changed, self.do_sign_out)

        def do_sign_out(self):
            d = Adw.AlertDialog(heading="Sign out?",
                                body="This computer's access tokens will be forgotten. "
                                     "Your documents stay in the cloud.")
            d.add_response("cancel", "Cancel")
            d.add_response("out", "Sign out")
            d.set_response_appearance("out", Adw.ResponseAppearance.DESTRUCTIVE)

            def resp(_d, r):
                if r != "out":
                    return
                for k in ("device_token", "user_token", "hash_mode"):
                    self.cloud.cfg[k] = None
                self.cloud.cfg.save()
                self.cloud = Cloud(Config())
                self.nodes = {}
                self.show_login()
            d.connect("response", resp)
            d.present(self)

        def do_about(self):
            Adw.AboutDialog(application_name="rmcloud", version="0.1.1 beta", developer_name="rmcloud",
                            comments="An independent Linux client for the reMarkable cloud.\n"
                                     "Not affiliated with reMarkable AS.",
                            license_type=Gtk.License.GPL_3_0, website="https://github.com/Thingybob8055/remarkable-linux").present(self)

    from gi.repository import GObject
    GObject_BIDIR = GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE

    class App(Adw.Application):
        def __init__(self):
            super().__init__(application_id=APP_ID + (".demo" if demo else ""),
                             flags=Gio.ApplicationFlags.NON_UNIQUE if demo else Gio.ApplicationFlags.DEFAULT_FLAGS)

        def do_startup(self):
            Adw.Application.do_startup(self)
            # app icon: bundled SVG (works from a checkout or a pip/Nix install)
            Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(
                str(Path(__file__).resolve().parent / "icons"))
            Gtk.Window.set_default_icon_name(APP_ID)
            prov = Gtk.CssProvider()
            prov.load_from_string(CSS + viewer.CSS)
            Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), prov,
                                                      Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        def do_activate(self):
            win = self.get_active_window() or Window(self)
            if demo:
                win.set_title("rmcloud — demo (mock cloud)")
            win.present()

    return App().run([sys.argv[0]])


def _configure_portal_env():
    """Must run before GTK is imported: choose portal vs built-in file chooser."""
    try:
        st = S.load(Config())
    except Exception:  # noqa: BLE001
        st = dict(S.DEFAULTS)
    flags = [f for f in os.environ.get("GDK_DEBUG", "").split(",") if f and f not in ("portals", "no-portals")]
    flags.append("portals" if st["file_dialog"] == "portal" else "no-portals")
    os.environ["GDK_DEBUG"] = ",".join(flags)


def main(argv=None):
    p = argparse.ArgumentParser(prog="rmcloud-gui")
    p.add_argument("--demo", action="store_true", help="use a built-in mock cloud")
    p.add_argument("--tk", action="store_true", help="legacy Tk interface")
    a = p.parse_args(argv)
    if a.tk:
        from . import gui_tk
        return gui_tk.main(["--demo"] if a.demo else [])
    if a.demo:
        from . import mock
        _, url, _ = mock.serve(demo=True)
        tmp = tempfile.mkdtemp(prefix="rmcloud-demo-")
        os.environ.update({"RMCLOUD_AUTH_URL": url, "RMCLOUD_SYNC_URL": url,
                           "RMCLOUD_CONFIG_DIR": tmp + "/cfg", "RMCLOUD_CACHE_DIR": tmp + "/cache"})
        import importlib
        from . import client
        importlib.reload(client)
        globals().update(Cloud=client.Cloud, Config=client.Config)
        c = client.Cloud(client.Config())
        c.auth.register("abcdefgh")
        shutil.rmtree(tmp + "/cache", ignore_errors=True)
        real = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "rmcloud" / "official-templates.json"
        if real.exists():  # reuse official templates the user already imported
            Path(tmp + "/cache").mkdir(parents=True, exist_ok=True)
            shutil.copy(real, tmp + "/cache/official-templates.json")
    _configure_portal_env()
    return run_gtk(a.demo)


if __name__ == "__main__":
    sys.exit(main())
