#!/usr/bin/env just --justfile
set shell := ["zsh", "-cu"]
set fallback

default:
  just -u --list

test:
  npx @wong2/mcp-cli uv run python -m crystaldba.postgres_mcp

dev:
  uv run mcp dev -e . crystaldba/postgres_mcp/server.py

nix-claude-desktop:
  NIXPKGS_ALLOW_UNFREE=1 nix run "github:k3d3/claude-desktop-linux-flake#claude-desktop-with-fhs" --impure

release-help:
  @echo "1. Update version in pyproject.toml, run 'uv lock', and merge to main"
  @echo "2. Check that a full CI run (Run workflow on the CI workflow) passed on that commit"
  @echo "3. On an up-to-date main:"
  @echo "     just release 0.0.0 notes.md         (version 0.0.0 in pyproject.toml)"
  @echo "     just prerelease 0.0.0 1 notes.md    (version 0.0.0rc1 in pyproject.toml)"
  @echo "   The last argument is a notes file, or the text itself."
  @echo "   The tag push publishes the Docker image; only a final version moves 'latest'."
  @echo "   It also runs full CI, then publishes to PyPI and attaches the files to the release."
  @echo "4. Approve the 'pypi' deployment on the CI run, if GitHub asks for a review"

# Tag and create the GitHub release; CI builds and publishes the package. Stops at the first failure; safe to run again.
release version $note:
  #!/usr/bin/env bash
  set -euo pipefail
  version="{{version}}"
  fail() { echo "Error: $*" >&2; exit 1; }

  [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+(rc[0-9]+)?$ ]] || fail "version must look like 0.0.0 or 0.0.0rc1, without a 'v' prefix"
  [[ "$(uv version --short)" == "$version" ]] || fail "pyproject.toml has version $(uv version --short), not $version"
  uv lock --check
  [[ -z "$(git status --porcelain)" ]] || fail "the working tree has uncommitted changes"
  git fetch origin main
  tag="v$version"
  head="$(git rev-parse HEAD)"
  [[ "$head" == "$(git rev-parse FETCH_HEAD)" ]] || fail "HEAD is not the tip of origin/main"
  if git rev-parse -q --verify "refs/tags/$tag" >/dev/null; then
    [[ "$(git rev-parse "$tag^{commit}")" == "$head" ]] || fail "tag $tag already exists on another commit"
  fi

  git rev-parse -q --verify "refs/tags/$tag" >/dev/null || git tag -a "$tag" -m "Release $tag"
  git push origin "refs/tags/$tag"

  args=(--verify-tag --title "PostgreSQL MCP $tag")
  if [[ -f "$note" ]]; then args+=(--notes-file "$note"); else args+=(--notes "$note"); fi
  if [[ "$version" == *rc* ]]; then args+=(--prerelease); fi
  gh release create "$tag" "${args[@]}"
  echo "CI publishes to PyPI once the full run on $tag passes: https://github.com/crystaldba/postgres-mcp/actions/workflows/build.yml"

prerelease version rc $note:
  @just release "{{version}}rc{{rc}}" "$note"
