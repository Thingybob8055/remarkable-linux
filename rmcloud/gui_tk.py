"""rmcloud desktop GUI (Tk). Original design; drives rmcloud.client.Cloud.

Run:  rmcloud-gui            (your account)
      rmcloud-gui --demo     (built-in mock cloud, nothing leaves your machine)
"""

from __future__ import annotations

import argparse
import os
import queue
import tempfile
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from .cli import CONNECT_URL

# ---- palette (original) --------------------------------------------------------
SIDEBAR = "#23272e"
SIDEBAR_HI = "#343a44"
SIDEBAR_FG = "#c9ced6"
PAPER = "#f6f3ec"
CARD = "#ffffff"
CARD_BORDER = "#e2ddd2"
INK = "#1f2328"
MUTED = "#7a7f87"
ACCENT = "#d9643a"
SELECT = "#fbe3d6"
TYPE_COLORS = {"pdf": "#c2412d", "epub": "#3b7d5a", "notebook": "#3d5a99", "": "#6b7280"}

TILE_W, TILE_H, GAP = 150, 196, 22

VIEWS = [("library", "My files"), ("pinned", "Pinned"), ("recent", "Recent"), ("trash", "Trash")]


def _ago(ms: str | int | None) -> str:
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


class Worker:
    """Runs blocking cloud calls off the Tk thread; results come back via after()."""

    def __init__(self, root: tk.Tk):
        self.root, self.q = root, queue.Queue()
        root.after(50, self._pump)

    def run(self, fn, done=None, fail=None):
        def job():
            try:
                r = fn()
                self.q.put((done, r, None))
            except Exception as e:  # noqa: BLE001 - surfaced to the user
                self.q.put((fail, None, e))
        threading.Thread(target=job, daemon=True).start()

    def _pump(self):
        try:
            while True:
                cb, r, err = self.q.get_nowait()
                if cb:
                    cb(err if err else r)
        except queue.Empty:
            pass
        self.root.after(50, self._pump)


# ---- tile drawing --------------------------------------------------------------

def draw_folder(cv: tk.Canvas, x, y, w, h):
    tab_w = w * 0.42
    cv.create_polygon(x, y + 14, x + tab_w - 10, y + 14, x + tab_w, y + 2, x + tab_w + 2, y + 2,
                      x + tab_w + 2, y + 24, x, y + 24, fill="#e8b04a", outline="")
    cv.create_rectangle(x, y + 22, x + w, y + h, fill="#f2c462", outline="#d9a13e")


def draw_page(cv: tk.Canvas, x, y, w, h, ftype):
    fold = 22
    cv.create_polygon(x, y, x + w - fold, y, x + w, y + fold, x + w, y + h, x, y + h,
                      fill="#fbfaf7", outline=CARD_BORDER)
    cv.create_polygon(x + w - fold, y, x + w - fold, y + fold, x + w, y + fold,
                      fill="#ebe6db", outline=CARD_BORDER)
    if ftype == "notebook":
        for i in range(6):  # ruled lines + a scribble
            ly = y + 34 + i * 16
            cv.create_line(x + 12, ly, x + w - 12, ly, fill="#dfe4ee")
        cv.create_line(x + 18, y + 60, x + 40, y + 48, x + 62, y + 70, x + 90, y + 52,
                       smooth=True, width=2, fill="#3d5a99")
    else:
        for i in range(7):
            lw = (w - 30) * (0.55 if i % 3 == 2 else 1)
            cv.create_line(x + 14, y + 30 + i * 12, x + 14 + lw, y + 30 + i * 12,
                           fill="#d6d1c6", width=3)
    label = {"notebook": "NOTE"}.get(ftype, (ftype or "doc").upper())
    col = TYPE_COLORS.get(ftype, TYPE_COLORS[""])
    cv.create_rectangle(x + 10, y + h - 26, x + 16 + 9 * len(label), y + h - 10, fill=col, outline="")
    cv.create_text(x + 13, y + h - 18, text=label, anchor="w", fill="white",
                   font=("TkDefaultFont", 8, "bold"))


class App:
    def __init__(self, root: tk.Tk, cloud_factory):
        self.root = root
        self.cloud_factory = cloud_factory
        self.cloud = cloud_factory()
        self.worker = Worker(root)
        self.nodes: dict = {}
        self.view = "library"
        self.folder = ""  # current folder id in library view
        self.selected: str | None = None
        self.busy = 0

        root.title("rmcloud")
        root.geometry("1080x700")
        root.minsize(720, 480)
        root.configure(bg=PAPER)
        self.f_title = tkfont.Font(size=17, weight="bold")
        self.f_name = tkfont.Font(size=10, weight="bold")
        self.f_small = tkfont.Font(size=9)
        self._style()

        if self.cloud.cfg["device_token"]:
            self.show_main()
        else:
            self.show_login()

    def _style(self):
        s = ttk.Style()
        s.theme_use("clam")
        s.configure("Accent.TButton", background=ACCENT, foreground="white", borderwidth=0,
                    focusthickness=0, padding=(14, 7), font=("TkDefaultFont", 10, "bold"))
        s.map("Accent.TButton", background=[("active", "#c4552d"), ("disabled", "#e6b8a5")])
        s.configure("Ghost.TButton", background=PAPER, foreground=INK, borderwidth=1,
                    bordercolor=CARD_BORDER, padding=(12, 6))
        s.map("Ghost.TButton", background=[("active", "#ece7dc")])
        s.configure("TEntry", fieldbackground="white", bordercolor=CARD_BORDER, padding=6)

    def clear(self):
        for w in self.root.winfo_children():
            w.destroy()

    # ---- login ------------------------------------------------------------------
    def show_login(self):
        self.clear()
        outer = tk.Frame(self.root, bg=SIDEBAR)
        outer.pack(fill="both", expand=True)
        card = tk.Frame(outer, bg=CARD, padx=40, pady=36)
        card.place(relx=0.5, rely=0.5, anchor="center")
        logo = tk.Canvas(card, width=56, height=56, bg=CARD, highlightthickness=0)
        logo.create_oval(4, 4, 52, 52, fill=ACCENT, outline="")
        logo.create_line(18, 38, 28, 18, 38, 38, width=4, fill="white", capstyle="round",
                         joinstyle="round")
        logo.pack()
        tk.Label(card, text="Connect rmcloud", font=self.f_title, bg=CARD, fg=INK).pack(pady=(12, 4))
        tk.Label(card, bg=CARD, fg=MUTED, text="Get a one-time code at").pack()
        link = tk.Label(card, bg=CARD, fg=ACCENT, cursor="hand2",
                        text="my.remarkable.com/device/desktop/connect",
                        font=tkfont.Font(underline=True))
        link.pack()
        link.bind("<Button-1>", lambda e: webbrowser.open(CONNECT_URL))
        link.bind("<Enter>", lambda e: link.config(fg="#a8441f"))
        link.bind("<Leave>", lambda e: link.config(fg=ACCENT))
        tk.Label(card, bg=CARD, fg=MUTED, text="and enter it below.").pack(pady=(0, 16))
        code = tk.StringVar()
        ent = ttk.Entry(card, textvariable=code, width=22, justify="center",
                        font=("TkFixedFont", 16))
        ent.pack(pady=(0, 12))
        ent.focus_set()
        status = tk.Label(card, text="", bg=CARD, fg=ACCENT)
        btn = ttk.Button(card, text="Connect", style="Accent.TButton")
        btn.pack(fill="x")
        status.pack(pady=(10, 0))

        def go(*_):
            c = code.get().strip()
            if len(c) < 4:
                status.config(text="Enter the code shown on the website.")
                return
            btn.state(["disabled"])
            status.config(text="Connecting…", fg=MUTED)

            def work():
                self.cloud.auth.register(c)
                self.cloud.auth.user_token(force=True)
            self.worker.run(work, lambda _: self.show_main(),
                            lambda e: (btn.state(["!disabled"]), status.config(text=str(e), fg=ACCENT)))
        btn.config(command=go)
        ent.bind("<Return>", go)

    # ---- main window ------------------------------------------------------------
    def show_main(self):
        self.clear()
        side = tk.Frame(self.root, bg=SIDEBAR, width=210)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        brand = tk.Frame(side, bg=SIDEBAR)
        brand.pack(fill="x", padx=18, pady=(20, 22))
        lg = tk.Canvas(brand, width=26, height=26, bg=SIDEBAR, highlightthickness=0)
        lg.create_oval(1, 1, 25, 25, fill=ACCENT, outline="")
        lg.create_line(8, 18, 13, 8, 18, 18, width=2.5, fill="white", capstyle="round")
        lg.pack(side="left")
        tk.Label(brand, text="rmcloud", bg=SIDEBAR, fg="white",
                 font=("TkDefaultFont", 13, "bold")).pack(side="left", padx=8)
        self.nav = {}
        for key, label in VIEWS:
            b = tk.Label(side, text="   " + label, anchor="w", bg=SIDEBAR, fg=SIDEBAR_FG,
                         font=("TkDefaultFont", 11), padx=10, pady=9, cursor="hand2")
            b.pack(fill="x", padx=10, pady=1)
            b.bind("<Button-1>", lambda e, k=key: self.set_view(k))
            self.nav[key] = b
        tk.Frame(side, bg=SIDEBAR).pack(fill="both", expand=True)
        self.sync_lbl = tk.Label(side, text="", bg=SIDEBAR, fg=MUTED, anchor="w",
                                 justify="left", wraplength=180, font=self.f_small)
        self.sync_lbl.pack(fill="x", padx=20, pady=(0, 6))
        out = tk.Label(side, text="Sign out", bg=SIDEBAR, fg=MUTED, anchor="w", cursor="hand2",
                       font=self.f_small)
        out.pack(fill="x", padx=20, pady=(0, 18))
        out.bind("<Button-1>", lambda e: self.sign_out())

        main = tk.Frame(self.root, bg=PAPER)
        main.pack(side="left", fill="both", expand=True)
        top = tk.Frame(main, bg=PAPER)
        top.pack(fill="x", padx=28, pady=(22, 6))
        self.crumbs = tk.Frame(top, bg=PAPER)
        self.crumbs.pack(side="left")
        self.search = tk.StringVar()
        self.search.trace_add("write", lambda *_: self.render())
        se = ttk.Entry(top, textvariable=self.search, width=24)
        se.pack(side="right")
        tk.Label(top, text="Search", bg=PAPER, fg=MUTED).pack(side="right", padx=6)

        bar = tk.Frame(main, bg=PAPER)
        bar.pack(fill="x", padx=28, pady=(4, 10))
        self.btn_import = ttk.Button(bar, text="＋  Import", style="Accent.TButton",
                                     command=self.do_import)
        self.btn_import.pack(side="left")
        self.btn_folder = ttk.Button(bar, text="New folder", style="Ghost.TButton",
                                     command=self.do_mkdir)
        self.btn_folder.pack(side="left", padx=8)
        ttk.Button(bar, text="⟳ Sync", style="Ghost.TButton", command=self.refresh).pack(side="left")
        self.sort = tk.StringVar(value="Name")
        sortm = ttk.OptionMenu(bar, self.sort, "Name", "Name", "Last modified",
                               command=lambda *_: self.render())
        sortm.pack(side="right")
        tk.Label(bar, text="Sort", bg=PAPER, fg=MUTED).pack(side="right", padx=6)

        wrap = tk.Frame(main, bg=PAPER)
        wrap.pack(fill="both", expand=True, padx=(18, 0))
        self.cv = tk.Canvas(wrap, bg=PAPER, highlightthickness=0)
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.cv.yview)
        self.cv.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.cv.pack(side="left", fill="both", expand=True)
        self.cv.bind("<Configure>", lambda e: self.render())
        self.cv.bind("<Button-4>", lambda e: self.cv.yview_scroll(-2, "units"))
        self.cv.bind("<Button-5>", lambda e: self.cv.yview_scroll(2, "units"))
        self.cv.bind("<MouseWheel>", lambda e: self.cv.yview_scroll(-e.delta // 60, "units"))
        self.cv.bind("<Button-1>", self.on_click)
        self.cv.bind("<Double-Button-1>", self.on_double)
        self.cv.bind("<Button-3>", self.on_menu)
        self.root.bind("<F5>", lambda e: self.refresh())
        self.root.bind("<Delete>", lambda e: self.selected and self.do_trash(self.selected))
        self.root.bind("<F2>", lambda e: self.selected and self.do_rename(self.selected))
        self.root.bind("<BackSpace>", lambda e: self.go_up() if self.root.focus_get() is not se else None)

        self.status = tk.Label(main, text="", bg=PAPER, fg=MUTED, anchor="w", font=self.f_small)
        self.status.pack(fill="x", padx=28, pady=(2, 10))
        self.set_view("library")
        self.refresh()

    # ---- data ---------------------------------------------------------------------
    def set_busy(self, msg: str | None):
        self.busy += 1 if msg else -1
        self.status.config(text=msg or "")
        self.root.config(cursor="watch" if self.busy > 0 else "")

    def refresh(self):
        self.set_busy("Syncing…")

        def done(res):
            self.set_busy(None)
            self.nodes = res[2]
            root = res[0] or {}
            mode = self.cloud.hash_mode or "unverified — writes disabled"
            self.sync_lbl.config(text=f"Synced {time.strftime('%H:%M')}\n"
                                      f"generation {root.get('generation', 0)}\n{mode}")
            if self.folder and self.folder not in self.nodes:
                self.folder = ""
            self.render()

        def fail(e):
            self.set_busy(None)
            self.status.config(text=f"Sync failed: {e}", fg=ACCENT)
        self.worker.run(self.cloud.load, done, fail)

    def mutate(self, label: str, fn):
        self.set_busy(label + "…")

        def done(_):
            self.set_busy(None)
            self.refresh()

        def fail(e):
            self.set_busy(None)
            messagebox.showerror("rmcloud", f"{label} failed:\n{e}")
        self.worker.run(fn, done, fail)

    # ---- navigation -----------------------------------------------------------------
    def set_view(self, key):
        self.view, self.selected = key, None
        if key != "library":
            self.folder = ""
        for k, b in self.nav.items():
            b.config(bg=SIDEBAR_HI if k == key else SIDEBAR, fg="white" if k == key else SIDEBAR_FG)
        writable = key == "library"
        for b in (self.btn_import, self.btn_folder):
            b.state(["!disabled"] if writable else ["disabled"])
        self.render()

    def open_folder(self, fid):
        self.view, self.folder, self.selected = "library", fid, None
        self.set_view("library")
        self.folder = fid
        self.render()

    def go_up(self):
        if self.view == "library" and self.folder:
            self.open_folder(self.nodes[self.folder].parent if self.folder in self.nodes else "")

    def render_crumbs(self):
        for w in self.crumbs.winfo_children():
            w.destroy()
        if self.view != "library":
            tk.Label(self.crumbs, text=dict(VIEWS)[self.view], font=self.f_title,
                     bg=PAPER, fg=INK).pack(side="left")
            return
        chain, cur = [], self.nodes.get(self.folder)
        while cur:
            chain.append(cur)
            cur = self.nodes.get(cur.parent)
        parts = [("", "My files")] + [(n.id, n.name) for n in reversed(chain)]
        for i, (fid, name) in enumerate(parts):
            last = i == len(parts) - 1
            lb = tk.Label(self.crumbs, text=name, font=self.f_title, bg=PAPER,
                          fg=INK if last else MUTED, cursor="" if last else "hand2")
            lb.pack(side="left")
            if not last:
                lb.bind("<Button-1>", lambda e, f=fid: self.open_folder(f))
                tk.Label(self.crumbs, text="  ›  ", font=self.f_title, bg=PAPER, fg=MUTED).pack(side="left")

    def visible(self):
        q = self.search.get().strip().lower()
        ns = list(self.nodes.values())
        if q:
            ns = [n for n in ns if q in n.name.lower() and n.parent != "trash"]
        elif self.view == "library":
            ns = [n for n in ns if n.parent == self.folder]
        elif self.view == "trash":
            ns = [n for n in ns if n.parent == "trash"]
        elif self.view == "pinned":
            ns = [n for n in ns if n.metadata.get("pinned") and n.parent != "trash"]
        elif self.view == "recent":
            ns = sorted((n for n in ns if not n.is_folder and n.parent != "trash"),
                        key=lambda n: -int(n.metadata.get("lastModified") or 0))[:30]
            return ns
        if self.sort.get() == "Last modified":
            ns.sort(key=lambda n: (not n.is_folder, -int(n.metadata.get("lastModified") or 0)))
        else:
            ns.sort(key=lambda n: (not n.is_folder, n.name.lower()))
        return ns

    def render(self):
        if not hasattr(self, "cv"):
            return
        self.render_crumbs()
        cv = self.cv
        cv.delete("all")
        self.hit = []
        items = self.visible()
        width = max(cv.winfo_width(), TILE_W + 2 * GAP)
        cols = max(1, (width - GAP) // (TILE_W + GAP))
        if not items:
            msg = {"trash": "Trash is empty", "pinned": "Nothing pinned yet",
                   "recent": "No recent documents"}.get(self.view, "This folder is empty.\n"
                                                         "Use Import to add PDF or EPUB files.")
            cv.create_text(width // 2, 140, text=msg, fill=MUTED, justify="center",
                           font=("TkDefaultFont", 12))
        for i, n in enumerate(items):
            r, c = divmod(i, cols)
            x, y = GAP + c * (TILE_W + GAP), 12 + r * (TILE_H + GAP)
            sel = n.id == self.selected
            cv.create_rectangle(x - 6, y - 6, x + TILE_W + 6, y + TILE_H + 4,
                                fill=SELECT if sel else PAPER, outline=ACCENT if sel else PAPER)
            th = 136
            if n.is_folder:
                draw_folder(cv, x + 10, y + 20, TILE_W - 20, th - 30)
                count = sum(1 for m in self.nodes.values() if m.parent == n.id)
                sub = f"{count} item{'s' if count != 1 else ''}"
            else:
                cv.create_rectangle(x + 14, y + 4, x + TILE_W - 10, y + th + 4, fill="#e9e4d8",
                                    outline="")  # shadow
                draw_page(cv, x + 10, y, TILE_W - 24, th, n.file_type)
                sub = _ago(n.metadata.get("lastModified"))
            if n.metadata.get("pinned"):
                cv.create_text(x + TILE_W - 8, y + 6, text="★", fill=ACCENT, anchor="ne",
                               font=("TkDefaultFont", 12))
            name = n.name if len(n.name) <= 20 else n.name[:19] + "…"
            cv.create_text(x + 10, y + th + 14, text=name, anchor="w", fill=INK, font=self.f_name)
            cv.create_text(x + 10, y + th + 32, text=sub, anchor="w", fill=MUTED, font=self.f_small)
            self.hit.append((x - 6, y - 6, x + TILE_W + 6, y + TILE_H + 4, n.id))
        rows = (len(items) + cols - 1) // cols
        cv.configure(scrollregion=(0, 0, width, rows * (TILE_H + GAP) + 40))
        if not self.busy:
            self.status.config(text=f"{len(items)} item{'s' if len(items) != 1 else ''}", fg=MUTED)

    def _hit(self, e):
        x, y = self.cv.canvasx(e.x), self.cv.canvasy(e.y)
        for x0, y0, x1, y1, nid in self.hit:
            if x0 <= x <= x1 and y0 <= y <= y1:
                return nid
        return None

    def on_click(self, e):
        self.selected = self._hit(e)
        self.render()

    def on_double(self, e):
        nid = self._hit(e)
        if not nid:
            return
        n = self.nodes[nid]
        if n.is_folder and n.parent != "trash":
            self.open_folder(nid)
        else:
            self.do_open(nid)

    def on_menu(self, e):
        nid = self._hit(e)
        m = tk.Menu(self.root, tearoff=0, bg=CARD, fg=INK, activebackground=SELECT,
                    activeforeground=INK, bd=0)
        if not nid:
            if self.view == "library":
                m.add_command(label="Import…", command=self.do_import)
                m.add_command(label="New folder", command=self.do_mkdir)
            m.add_command(label="Sync now", command=self.refresh)
        else:
            self.selected = nid
            self.render()
            n = self.nodes[nid]
            if n.parent == "trash":
                m.add_command(label="Restore to My files", command=lambda: self.mutate(
                    "Restoring", lambda: self.cloud._update_meta(nid, parent="")))
            else:
                if n.is_folder:
                    m.add_command(label="Open", command=lambda: self.open_folder(nid))
                else:
                    m.add_command(label="Open", command=lambda: self.do_open(nid))
                m.add_command(label="Export…", command=lambda: self.do_export(nid))
                m.add_separator()
                m.add_command(label="Rename…", command=lambda: self.do_rename(nid))
                m.add_command(label="Move to…", command=lambda: self.do_move(nid))
                pinned = bool(n.metadata.get("pinned"))
                m.add_command(label="Unpin" if pinned else "Pin", command=lambda: self.mutate(
                    "Updating", lambda: self.cloud._update_meta(nid, pinned=not pinned)))
                m.add_separator()
                m.add_command(label="Move to trash", command=lambda: self.do_trash(nid))
        m.tk_popup(e.x_root, e.y_root)

    # ---- actions --------------------------------------------------------------------
    def do_import(self):
        files = filedialog.askopenfilenames(title="Import documents", filetypes=[
            ("Documents", "*.pdf *.epub"), ("PDF", "*.pdf"), ("EPUB", "*.epub")])
        if not files:
            return
        parent = self.folder

        def work():
            for f in files:
                self.cloud._commit(lambda r, nodes, f=f: self.cloud._new_item(
                    r, Path(f).stem, parent, "DocumentType",
                    {Path(f).suffix.lower().lstrip("."): Path(f).read_bytes()},
                    Path(f).suffix.lower().lstrip(".")))
        self.mutate(f"Importing {len(files)} file{'s' if len(files) > 1 else ''}", work)

    def do_mkdir(self):
        name = simpledialog.askstring("New folder", "Folder name:", parent=self.root)
        if not name:
            return
        parent = self.folder
        self.mutate("Creating folder", lambda: self.cloud._commit(
            lambda r, nodes: self.cloud._new_item(r, name, parent, "CollectionType", {})))

    def do_rename(self, nid):
        n = self.nodes[nid]
        name = simpledialog.askstring("Rename", "New name:", initialvalue=n.name, parent=self.root)
        if name and name != n.name:
            self.mutate("Renaming", lambda: self.cloud.rename(nid, name))

    def do_trash(self, nid):
        if self.nodes[nid].parent == "trash":
            return
        self.mutate("Moving to trash", lambda: self.cloud.trash(nid))

    def do_move(self, nid):
        dlg = tk.Toplevel(self.root, bg=CARD, padx=18, pady=14)
        dlg.title("Move to")
        dlg.transient(self.root)
        tk.Label(dlg, text=f"Move “{self.nodes[nid].name}” to:", bg=CARD, fg=INK,
                 font=self.f_name).pack(anchor="w", pady=(0, 8))
        tree = ttk.Treeview(dlg, show="tree", height=12, selectmode="browse")
        tree.pack(fill="both", expand=True)
        tree.insert("", "end", iid="__root__", text="My files", open=True)

        def add(pid, parent_iid):
            for f in sorted((m for m in self.nodes.values()
                             if m.is_folder and m.parent == pid and m.id != nid),
                            key=lambda m: m.name.lower()):
                tree.insert(parent_iid, "end", iid=f.id, text=f.name, open=True)
                add(f.id, f.id)
        add("", "__root__")
        tree.selection_set("__root__")

        def ok():
            sel = tree.selection()
            dest = "" if not sel or sel[0] == "__root__" else sel[0]
            dlg.destroy()
            self.mutate("Moving", lambda: self.cloud._update_meta(nid, parent=dest))
        row = tk.Frame(dlg, bg=CARD)
        row.pack(fill="x", pady=(10, 0))
        ttk.Button(row, text="Move here", style="Accent.TButton", command=ok).pack(side="right")
        ttk.Button(row, text="Cancel", style="Ghost.TButton", command=dlg.destroy).pack(side="right", padx=8)
        dlg.grab_set()

    def _fetch_to(self, nid, dest: Path) -> Path:
        from .cli import _download, _safe
        n = self.nodes[nid]
        _download(self.cloud, n, self.nodes, dest, raw=False)
        cand = dest / f"{_safe(n.name)}.{n.file_type}"
        return cand if cand.exists() else dest / _safe(n.name)

    def do_export(self, nid):
        d = filedialog.askdirectory(title="Export to folder")
        if d:
            self.mutate("Exporting", lambda: self._fetch_to(nid, Path(d)))

    def do_open(self, nid):
        tmp = Path(tempfile.mkdtemp(prefix="rmcloud-"))
        self.set_busy("Opening…")

        def done(p):
            self.set_busy(None)
            os.spawnlp(os.P_NOWAIT, "xdg-open", "xdg-open", str(p))

        def fail(e):
            self.set_busy(None)
            messagebox.showerror("rmcloud", f"Open failed:\n{e}")
        self.worker.run(lambda: self._fetch_to(nid, tmp), done, fail)

    def sign_out(self):
        if not messagebox.askyesno("Sign out", "Forget this computer's tokens?"):
            return
        for k in ("device_token", "user_token", "hash_mode"):
            self.cloud.cfg[k] = None
        self.cloud.cfg.save()
        self.cloud = self.cloud_factory()
        self.show_login()


def main(argv=None):
    p = argparse.ArgumentParser(prog="rmcloud-gui")
    p.add_argument("--demo", action="store_true",
                   help="run against a built-in mock cloud (no network, no account)")
    a = p.parse_args(argv)
    if a.demo:
        from . import mock
        _, url, _ = mock.serve(demo=True)
        tmp = tempfile.mkdtemp(prefix="rmcloud-demo-")
        os.environ.update({"RMCLOUD_AUTH_URL": url, "RMCLOUD_SYNC_URL": url,
                           "RMCLOUD_CONFIG_DIR": tmp + "/cfg", "RMCLOUD_CACHE_DIR": tmp + "/cache"})
        import importlib
        from . import client
        importlib.reload(client)
        from .client import Cloud, Config
        c = Cloud(Config())
        c.auth.register("abcdefgh")
    from .client import Cloud, Config
    root = tk.Tk()
    App(root, lambda: Cloud(Config()))
    if a.demo:
        root.title("rmcloud — demo (mock cloud; login code: abcdefgh)")
    root.mainloop()


if __name__ == "__main__":
    main()
