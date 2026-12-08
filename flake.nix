{
  description = "t3code-a2a: T3 Code as an A2A (Agent2Agent 1.0) agent";

  inputs.nixpkgs.url = "github:nixos/nixpkgs/nixos-unstable";

  outputs =
    { self, nixpkgs }:
    let
      inherit (nixpkgs) lib;
      forAllSystems = lib.genAttrs [
        "aarch64-darwin"
        "x86_64-darwin"
        "aarch64-linux"
        "x86_64-linux"
      ];
      pyproject = builtins.fromTOML (builtins.readFile ./pyproject.toml);

      mkPackage =
        pkgs:
        let
          py = pkgs.python3Packages;
        in
        py.buildPythonApplication {
          pname = "t3code-a2a";
          inherit (pyproject.project) version;
          pyproject = true;
          src = lib.fileset.toSource {
            root = ./.;
            fileset = lib.fileset.unions [
              ./pyproject.toml
              ./README.md
              ./src
              ./tests
            ];
          };
          build-system = [ py.hatchling ];
          dependencies =
            [
              py.a2a-sdk
              py.httpx
              # a2a-sdk imports it; nixpkgs' a2a-sdk does not declare it.
              py.packaging
              py.uvicorn
            ]
            ++ py.a2a-sdk.optional-dependencies.http-server
            ++ py.a2a-sdk.optional-dependencies.sqlite;
          nativeCheckInputs = [
            py.pytestCheckHook
            py.pytest-asyncio
          ];
          # The end-to-end smoke test needs a running T3 Code; it skips itself.
          env.OTEL_INSTRUMENTATION_A2A_SDK_ENABLED = "false";
          # The server module imports all of a2a-sdk's server side; pytest
          # would hide a missing runtime dependency it brings along itself.
          pythonImportsCheck = [
            "t3code_a2a"
            "t3code_a2a.app"
          ];
          # The program that listens: a host firewall that allows programs by
          # path (macOS's application firewall) has to allow this interpreter.
          passthru.interpreter = py.python.interpreter;
          meta = {
            description = pyproject.project.description;
            mainProgram = "t3code-a2a";
          };
        };
    in
    {
      packages = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
        in
        {
          default = mkPackage pkgs;
          t3code-a2a = self.packages.${system}.default;
        }
      );

      overlays.default = final: _prev: { t3code-a2a = mkPackage final; };

      devShells = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
        in
        {
          default = pkgs.mkShell {
            packages = [
              pkgs.uv
              pkgs.python3
              pkgs.ruff
            ];
            env.UV_PYTHON_DOWNLOADS = "never";
            shellHook = ''
              export UV_PYTHON=${pkgs.python3}/bin/python3
            '';
          };
        }
      );

      checks = forAllSystems (system: {
        package = self.packages.${system}.default;
      });
    };
}
