{
  description = "rmcloud: an unofficial Linux client for the reMarkable cloud";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      forAll = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      packages = forAll (pkgs: rec {
        rmcloud = pkgs.python3Packages.buildPythonApplication {
          pname = "rmcloud";
          version = "0.1.0-beta";
          pyproject = true;
          src = ./.;
          build-system = [ pkgs.python3Packages.setuptools ];
          nativeBuildInputs = [ pkgs.wrapGAppsHook4 pkgs.gobject-introspection ];
          buildInputs = with pkgs; [ gtk4 libadwaita poppler_gi pango adwaita-icon-theme ];
          dependencies = [ pkgs.python3Packages.pygobject3 pkgs.python3Packages.pycairo ];
          nativeCheckInputs = [ pkgs.python3Packages.pycairo ];
          postInstall = ''
            install -Dm644 rmcloud/icons/io.github.rmcloud.svg \
              $out/share/icons/hicolor/scalable/apps/io.github.rmcloud.svg
            install -Dm644 data/io.github.rmcloud.desktop \
              $out/share/applications/io.github.rmcloud.desktop
          '';
          checkPhase = ''
            runHook preCheck
            python -m unittest discover -s tests -t .
            runHook postCheck
          '';
          meta = {
            description = "Unofficial Linux client for the reMarkable cloud (library, viewer, editor)";
            mainProgram = "rmcloud-gui";
            license = pkgs.lib.licenses.gpl3Plus;
            platforms = pkgs.lib.platforms.linux;
          };
        };
        default = rmcloud;
      });

      apps = forAll (pkgs: {
        default = { type = "app"; program = "${self.packages.${pkgs.system}.rmcloud}/bin/rmcloud-gui"; };
        cli = { type = "app"; program = "${self.packages.${pkgs.system}.rmcloud}/bin/rmcloud"; };
      });

      devShells = forAll (pkgs: { default = import ./shell.nix { inherit pkgs; }; });
    };
}
