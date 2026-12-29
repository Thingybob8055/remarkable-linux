"""User settings (stored under "settings" in ~/.config/rmcloud/config.json) and the Preferences dialog."""

from __future__ import annotations

import shutil

DEFAULTS = {
    "open_pdf_with": "builtin",   # builtin | system
    "file_dialog": "portal",      # portal | gtk
    "default_zoom": "fit-width",  # fit-width | fit-page | 100
    "color_scheme": "system",     # system | light | dark
    "templates": True,            # draw page templates (lines, grid, dots, …) under notebook ink
    "thumbnails": False,          # download PDFs in the background to show first-page thumbnails
    "workers": 16,                # parallel downloads during sync
    "hwr_lang": "en_US",          # handwriting conversion / search language
}

CHOICES = {
    "open_pdf_with": [("builtin", "Built-in viewer"), ("system", "System default app")],
    "file_dialog": [("portal", "Desktop portal"), ("gtk", "GTK built-in")],
    "default_zoom": [("fit-width", "Fit width"), ("fit-page", "Fit page"), ("100", "100 %")],
    "color_scheme": [("system", "Follow system"), ("light", "Light"), ("dark", "Dark")],
}


def load(cfg) -> dict:
    s = dict(DEFAULTS)
    s.update(cfg["settings"] or {})
    return s


def save(cfg, settings: dict) -> None:
    cfg["settings"] = {k: settings[k] for k in DEFAULTS}
    cfg.save()


def cache_size(path) -> int:
    try:
        return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())
    except OSError:
        return 0


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


def build_dialog(app_window, cloud, settings: dict, on_change, on_sign_out):
    """Adw.PreferencesDialog for ``settings``; calls on_change(key) after saving each edit."""
    from gi.repository import Adw, Gtk

    dlg = Adw.PreferencesDialog(title="Preferences")

    def combo(key, title, subtitle=None):
        opts = CHOICES[key]
        row = Adw.ComboRow(title=title, model=Gtk.StringList.new([label for _, label in opts]))
        if subtitle:
            row.set_subtitle(subtitle)
        keys = [k for k, _ in opts]
        row.set_selected(keys.index(settings[key]) if settings[key] in keys else 0)

        def changed(r, _pspec):
            settings[key] = keys[r.get_selected()]
            save(cloud.cfg, settings)
            on_change(key)
        row.connect("notify::selected", changed)
        return row

    # --- General
    page = Adw.PreferencesPage(title="General", icon_name="preferences-system-symbolic")
    docs = Adw.PreferencesGroup(title="Documents")
    docs.add(combo("open_pdf_with", "Open PDFs with"))
    docs.add(combo("default_zoom", "Default zoom", "Used by the built-in viewer"))
    tmpl = Adw.SwitchRow(title="Page templates",
                         subtitle="Draw lines, grids and dots under notebook pages")
    tmpl.set_active(bool(settings["templates"]))

    def tmpl_changed(r, _p):
        settings["templates"] = r.get_active()
        save(cloud.cfg, settings)
        on_change("templates")
    tmpl.connect("notify::active", tmpl_changed)
    docs.add(tmpl)
    thumbs = Adw.SwitchRow(title="PDF thumbnails",
                           subtitle="Downloads PDFs in the background to preview their first page")
    thumbs.set_active(bool(settings["thumbnails"]))

    def thumbs_changed(r, _p):
        settings["thumbnails"] = r.get_active()
        save(cloud.cfg, settings)
        on_change("thumbnails")
    thumbs.connect("notify::active", thumbs_changed)
    docs.add(thumbs)
    page.add(docs)

    hw = Adw.PreferencesGroup(title="Handwriting",
                              description="Conversion and handwriting search use the reMarkable cloud "
                                          "service, like the official app.")
    from .hwr import LANGUAGES
    CHOICES["hwr_lang"] = LANGUAGES
    hw.add(combo("hwr_lang", "Language"))
    page.add(hw)

    from . import official_templates as OT
    otg = Adw.PreferencesGroup(
        title="Official templates",
        description="Draw page templates exactly like the official app. Download fetches the "
                    "official installer from reMarkable and reads the templates from it; or choose "
                    "your own reMarkable.exe or a folder of .template files. Nothing is bundled "
                    "with rmcloud.")
    ot_row = Adw.ActionRow(title="Template source", subtitle=OT.status())
    ot_row.set_subtitle_lines(2)

    def ot_import(path):
        import threading
        from gi.repository import GLib
        ot_row.set_subtitle("Importing…")

        def job():
            try:
                OT.import_from(path)
                msg = OT.status()
            except Exception as e:  # noqa: BLE001
                msg = f"Import failed: {e}"
            GLib.idle_add(lambda: (ot_row.set_subtitle(msg), on_change("templates"), False)[2])
        threading.Thread(target=job, daemon=True).start()

    def ot_choose(_b, folder=False):
        from gi.repository import Gio, GLib
        d = Gtk.FileDialog(title="reMarkable templates source", modal=True)

        def done(dd, res):
            try:
                f = dd.select_folder_finish(res) if folder else dd.open_finish(res)
            except GLib.Error:
                return
            ot_import(f.get_path())
        if folder:
            d.select_folder(app_window, None, done)
        else:
            flt = Gio.ListStore.new(Gtk.FileFilter)
            ff = Gtk.FileFilter(name="reMarkable app (reMarkable.exe)")
            ff.add_suffix("exe")
            flt.append(ff)
            d.set_filters(flt)
            d.open(app_window, None, done)
    def ot_fetch(_b):
        import threading
        from gi.repository import GLib
        dl_btn.set_sensitive(False)

        def progress(done, total, phase):
            msg = ("Extracting templates…" if phase == "extract" else
                   f"Downloading from reMarkable… {done * 100 // total}% ({done >> 20}/{total >> 20} MB)"
                   if total else f"Downloading from reMarkable… {done >> 20} MB")
            GLib.idle_add(lambda: (ot_row.set_subtitle(msg), False)[1])

        def job():
            try:
                OT.fetch_from_remarkable(progress)
                msg = OT.status()
            except Exception as e:  # noqa: BLE001
                msg = f"Download failed: {e}"
            GLib.idle_add(lambda: (ot_row.set_subtitle(msg), dl_btn.set_sensitive(True),
                                   on_change("templates"), False)[3])
        threading.Thread(target=job, daemon=True).start()
    dl_btn = Gtk.Button(label="Download", valign=Gtk.Align.CENTER, css_classes=["suggested-action"],
                        tooltip_text="Download the official Windows installer (about 100 MB) from "
                                     "reMarkable and read the templates from it")
    dl_btn.connect("clicked", ot_fetch)
    ot_row.add_suffix(dl_btn)
    for label, folder in (("Choose app…", False), ("Folder…", True)):
        b = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
        b.connect("clicked", ot_choose, folder)
        ot_row.add_suffix(b)
    rm_btn = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER, css_classes=["flat"],
                        tooltip_text="Stop using official templates")
    rm_btn.connect("clicked", lambda *_: (OT.clear(), ot_row.set_subtitle(OT.status()),
                                           on_change("templates")))
    ot_row.add_suffix(rm_btn)
    otg.add(ot_row)
    for cand in OT.candidates()[:1]:
        if not OT.load():
            ot_row.set_subtitle(f"Found {cand} — click Choose app… to use it")
    page.add(otg)

    look = Adw.PreferencesGroup(title="Appearance")
    look.add(combo("color_scheme", "Style"))
    look.add(combo("file_dialog", "File chooser",
                   "Portal uses your desktop's native dialog. Takes effect after restart."))
    page.add(look)

    sync = Adw.PreferencesGroup(title="Sync")
    workers = Adw.SpinRow.new_with_range(1, 32, 1)
    workers.set_title("Parallel downloads")
    workers.set_subtitle("Requests made at once while syncing")
    workers.set_value(int(settings["workers"]))

    def workers_changed(r, _p):
        settings["workers"] = int(r.get_value())
        save(cloud.cfg, settings)
        on_change("workers")
    workers.connect("notify::value", workers_changed)
    sync.add(workers)
    cache_row = Adw.ActionRow(title="Download cache",
                              subtitle=f"{human(cache_size(cloud.blob_cache))} in {cloud.blob_cache}")
    clear = Gtk.Button(label="Clear", valign=Gtk.Align.CENTER)

    def do_clear(_b):
        shutil.rmtree(cloud.blob_cache, ignore_errors=True)
        cache_row.set_subtitle(f"0 B in {cloud.blob_cache}")
    clear.connect("clicked", do_clear)
    cache_row.add_suffix(clear)
    sync.add(cache_row)
    from . import thumbcache
    th_row = Adw.ActionRow(title="Thumbnail cache",
                           subtitle=f"{human(thumbcache.size())} in {thumbcache.THUMB_DIR}")
    th_clear = Gtk.Button(label="Clear", valign=Gtk.Align.CENTER)

    def do_clear_thumbs(_b):
        thumbcache.clear()
        th_row.set_subtitle(f"0 B in {thumbcache.THUMB_DIR}")
        on_change("thumbcache")
    th_clear.connect("clicked", do_clear_thumbs)
    th_row.add_suffix(th_clear)
    sync.add(th_row)
    page.add(sync)
    dlg.add(page)

    # --- Account
    acct = Adw.PreferencesPage(title="Account", icon_name="avatar-default-symbolic")
    info = Adw.PreferencesGroup(title="This computer")
    for title, value in [
        ("Sync server", cloud._base or "not connected yet"),
        ("Index schema / hash check", cloud.hash_mode or "unverified (changes disabled)"),
        ("Device ID", cloud.cfg["device_id"] or "—"),
    ]:
        row = Adw.ActionRow(title=title, subtitle=value)
        row.set_subtitle_selectable(True)
        info.add(row)
    acct.add(info)
    danger = Adw.PreferencesGroup()
    out = Adw.ButtonRow(title="Sign out")
    out.add_css_class("destructive-action")
    out.connect("activated", lambda *_: (dlg.close(), on_sign_out()))
    danger.add(out)
    acct.add(danger)
    dlg.add(acct)
    dlg.present(app_window)
    return dlg
