{
  description = "EntityDelta: Python 3.12, PostgreSQL 15 and ruff, all from nixpkgs (no Docker, no pip)";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs = { self, nixpkgs, flake-utils }:
    flake-utils.lib.eachDefaultSystem (system:
      let
        pkgs = import nixpkgs { inherit system; };
        python = pkgs.python312.withPackages (ps: [
          # runtime (mirrors [project.dependencies] in pyproject.toml)
          ps.httpx
          ps.pyquery
          ps.psycopg
          ps.psycopg.pool
          ps.fastapi
          ps.uvicorn
          ps.typer
          ps.pydantic
          ps.pyaxmlparser
          # dev
          ps.pytest
          ps.hypothesis
        ]);
      in {
        devShells.default = pkgs.mkShell {
          packages = [ python pkgs.postgresql_15 pkgs.ruff ];

          shellHook = ''
            export PGDATA="$PWD/.pgdata"
            export PGPORT=5434
            export DATABASE_URL="postgresql://entity:entity@localhost:5434/entitydelta"
            export PYTHONPATH="$PWD''${PYTHONPATH:+:$PYTHONPATH}"
            echo "EntityDelta shell. Start Postgres with: ./scripts/dev-db.sh start"
          '';
        };
      });
}
