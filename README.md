<p align="center"><img src="rmcloud/icons/io.github.rmcloud.svg" width="128" alt="rmcloud icon"></p>

# rmcloud: reMarkable cloud on Linux

rmcloud is an **unofficial, native Linux desktop app** for the reMarkable cloud. It's
written in Python with GTK 4 and libadwaita. You can browse your library, read PDFs
with your tablet annotations, open handwritten notebooks, and make edits that sync
back to your tablet.

It talks to the same cloud service as the official apps. The protocol and the file
formats were documented independently; see [docs/PROTOCOL.md](docs/PROTOCOL.md).

> rmcloud is not affiliated with or endorsed by reMarkable AS. It contains no
> reMarkable code or artwork. It's free software under the GPL-3.0-or-later license.

![Library](docs/screenshots/library.png)

## Features

- **Library:** folders, pinned, recent and trash, with breadcrumbs, search,
  thumbnails, import (PDF/EPUB), new folder, rename, move, pin, trash and restore.
  You can also revert a document to its version before your last save.
- **Viewer:** PDFs with your tablet annotations (highlighter, pens, pencil) and
  handwritten notebooks, including page templates. Pinch-to-zoom and kinetic
  scrolling work on Wayland touchpads and touchscreens.
- **Editing:** typed text; selecting strokes to move, copy, cut, paste or delete;
  layers (add, rename, show/hide); a page overview; and adding pages.
- **Handwriting:** convert handwriting to text, and search your handwriting. Both
  use reMarkable's own handwriting service, like the official app.
- **Export:** any document as a vector PDF with the annotations included, or the
  original file.
- **Desktop integration:** file dialogs go through xdg-desktop-portal (GNOME and
  KDE choosers), and documents can open in your default PDF viewer.
- **CLI:** `rmcloud ls / get / mirror / put / mkdir / mv / rename / rm` for
  scripting.

| Annotated PDF | Notebook editing |
|---|---|
| ![PDF with annotations](docs/screenshots/pdf.png) | ![Selection tools](docs/screenshots/select.png) |
| **Layers** | **Page overview** |
| ![Layers](docs/screenshots/layers.png) | ![Pages](docs/screenshots/pages.png) |

![Preferences](docs/screenshots/preferences.png)

*Screenshots are from demo mode (`--demo`), which uses generated sample documents.*

## Install and run

rmcloud has no Python dependencies beyond PyGObject and pycairo. The GUI needs
**GTK ≥ 4.12**, **libadwaita ≥ 1.6** and **Poppler** with GObject introspection.
It's developed and tested on NixOS with GTK 4.24 and libadwaita 1.10. The
command-line client needs only Python ≥ 3.9.

### Flatpak (any distribution, x86_64 and aarch64)

Download `rmcloud-x86_64.flatpak` or `rmcloud-aarch64.flatpak` from the
[latest release](https://github.com/Thingybob8055/remarkable-linux/releases), then:

```sh
# the GNOME runtime comes from Flathub; add it once if you haven't already
flatpak remote-add --user --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo

flatpak install --user rmcloud-x86_64.flatpak     # or rmcloud-aarch64.flatpak
flatpak run io.github.rmcloud
```

rmcloud then appears in your app launcher. The sandbox only has network access; files
are opened and saved through your desktop's file chooser portal. Settings and caches live
in `~/.var/app/io.github.rmcloud/`. To update, install a newer bundle the same way;
`flatpak uninstall io.github.rmcloud` removes it.

To build the Flatpak yourself:

```sh
flatpak install --user flathub org.gnome.Sdk//51 org.gnome.Platform//51
flatpak-builder --user --install --force-clean build io.github.rmcloud.yml
flatpak run io.github.rmcloud
# or make a single-file bundle:
flatpak-builder --repo=repo --force-clean build io.github.rmcloud.yml
flatpak build-bundle repo rmcloud.flatpak io.github.rmcloud \
  --runtime-repo=https://dl.flathub.org/repo/flathub.flatpakrepo
```

Release bundles for both architectures are built by GitHub Actions
([.github/workflows/flatpak.yml](.github/workflows/flatpak.yml)) and attached to each
tagged release.

### Nix (flake)

```sh
# run without installing
nix run github:Thingybob8055/remarkable-linux            # GUI
nix run github:Thingybob8055/remarkable-linux#cli -- ls  # CLI

# install into your profile
nix profile install github:Thingybob8055/remarkable-linux

# build from a checkout (runs the test suite)
nix build
./result/bin/rmcloud-gui --demo
```

On NixOS you can also add the flake as an input and put
`inputs.rmcloud.packages.${pkgs.system}.default` in `environment.systemPackages`.

### Nix (development shell)

```sh
git clone https://github.com/Thingybob8055/remarkable-linux.git
cd remarkable-linux
nix-shell            # or: nix develop
python3 -m rmcloud.gui --demo
```

`./rmcloud-gui` does this for you: it uses `shell.nix` automatically when your
system Python lacks the GTK bindings.

### Debian / Ubuntu (Debian 13+, Ubuntu 25.04+)

```sh
sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-poppler-0.18
git clone https://github.com/Thingybob8055/remarkable-linux.git && cd remarkable-linux
./rmcloud-gui
```

### Fedora (41+)

```sh
sudo dnf install python3-gobject python3-cairo gtk4 libadwaita poppler-glib
git clone https://github.com/Thingybob8055/remarkable-linux.git && cd remarkable-linux
./rmcloud-gui
```

### Arch Linux

```sh
sudo pacman -S python-gobject python-cairo gtk4 libadwaita poppler-glib
git clone https://github.com/Thingybob8055/remarkable-linux.git && cd remarkable-linux
./rmcloud-gui
```

### pip

With the system libraries above installed:

```sh
pip install --user .          # installs the `rmcloud` and `rmcloud-gui` commands
rmcloud-gui
```

To add rmcloud to your desktop's app launcher after a pip install:

```sh
install -Dm644 rmcloud/icons/io.github.rmcloud.svg ~/.local/share/icons/hicolor/scalable/apps/io.github.rmcloud.svg
install -Dm644 data/io.github.rmcloud.desktop ~/.local/share/applications/io.github.rmcloud.desktop
```

(The Nix package installs both automatically.)

## First run

1. Get a one-time code at <https://my.remarkable.com/device/desktop/connect>.
2. Enter it in rmcloud's sign-in screen, or run `rmcloud register <code>`.

Tokens are stored in `~/.config/rmcloud/config.json` (mode 0600). Downloaded files
are cached by content hash in `~/.cache/rmcloud`. Both follow `XDG_CONFIG_HOME` and
`XDG_CACHE_HOME`; in the Flatpak they are under `~/.var/app/io.github.rmcloud/`.

To try everything without an account, use `rmcloud-gui --demo`. It runs against a
built-in mock cloud, and nothing leaves your machine.

## Command line

```sh
rmcloud info                       # sync server, schema, item count
rmcloud ls -r                      # list the library
rmcloud get "/Papers/Some paper"   # download a PDF/EPUB (or --raw for all files)
rmcloud mirror ~/remarkable        # download everything as a folder tree
rmcloud put book.epub -f /Reading  # upload
rmcloud mkdir /Inbox; rmcloud mv /Inbox/x /Archive; rmcloud rename /x y; rmcloud rm /x
rmcloud templates fetch            # official page templates (see below)
```

## Official page templates

By default, notebook pages use rmcloud's own approximations of the common templates
(lined, US College/Legal, grid, dots, checklist). To get pages that look exactly like the
official app, open **Preferences → Official templates** and click **Download**, or run:

```sh
rmcloud templates fetch      # download the official installer from reMarkable, read its templates
rmcloud templates status
```

This downloads reMarkable's own Windows installer (about 100 MB) from
`downloads.remarkable.com`, reads the template definitions out of the app inside it
(using a small built-in 7-Zip reader), caches them in `~/.cache/rmcloud`, and deletes
the download. You can instead point rmcloud at a `reMarkable.exe` you already have, or a
folder of `.template` files: **Choose app… / Folder…**, or
`rmcloud templates import <path>`. No reMarkable files are distributed with rmcloud.

## Safety

- **Writes are checked first.** They stay disabled until rmcloud has verified its
  hashing scheme against hashes from your own account (`rmcloud info` shows
  `hash mode`).
- **No lost changes.** Every update is conditional on the server's generation
  counter and retried on conflict, so it can't overwrite a change made on the
  tablet at the same moment.
- **Minimal edits.** Edits keep every untouched part of a page byte-for-byte. Text
  edits are only written when they read the same under every ordering rule the
  format allows.
- **Undo after saving.** Each save records the previous version, so the library's
  "Revert to previous version" can undo it.

## Development

```sh
nix-shell                                # or install the packages listed above
python3 -m unittest -v                   # full flow against an in-process mock cloud
python3 -m rmcloud.gui --demo
```

| Path | What it is |
|---|---|
| `rmcloud/client.py` | auth, sync protocol, library model, saving and revert |
| `rmcloud/schema.py`, `crc32c.py` | index files and upload checksums |
| `rmcloud/lines.py`, `scene.py` | `.rm` page files: v5/v6 parsing, rendering, v6 editing |
| `rmcloud/pages.py` | page order and page insertion (`.content`) |
| `rmcloud/hwr.py` | handwriting recognition and search index |
| `rmcloud/templates.py`, `template_engine.py`, `official_templates.py` | page templates |
| `rmcloud/sevenzip.py` | minimal 7-Zip reader used to fetch the official templates |
| `rmcloud/gui.py`, `viewer.py`, `settings.py` | GTK 4 app, viewer and editor, preferences |
| `rmcloud/mock.py` | mock cloud used by the tests and `--demo` |
| `docs/PROTOCOL.md` | protocol and file-format notes |
| `io.github.rmcloud.yml`, `data/` | Flatpak manifest, desktop entry, AppStream metadata |
| `.github/workflows/flatpak.yml` | CI: Flatpak bundles for x86_64/aarch64, release uploads |

## License

rmcloud is free software: you can redistribute it and/or modify it under the terms of the
GNU General Public License as published by the Free Software Foundation, either version 3
of the License, or (at your option) any later version. See [LICENSE](LICENSE).

reMarkable is a trademark of reMarkable AS. rmcloud is an independent project and is not
affiliated with or endorsed by reMarkable AS.
