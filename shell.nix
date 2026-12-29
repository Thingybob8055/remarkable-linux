# Development shell for rmcloud: `nix-shell`, then `python3 -m rmcloud.gui` or `python3 -m unittest`.
{ pkgs ? import <nixpkgs> { } }:

pkgs.mkShell {
  packages = with pkgs; [
    (python3.withPackages (ps: [ ps.pygobject3 ps.pycairo ]))
    gtk4
    libadwaita
    poppler_gi
    pango
    gobject-introspection
    adwaita-icon-theme
  ];
}
