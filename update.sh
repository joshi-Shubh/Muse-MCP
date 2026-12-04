#!/usr/bin/env bash
# muse-mcp updater (macOS / Linux). Run it from the muse-mcp folder:
#   bash update.sh
# It updates the program in this folder (git pull if the folder is a git clone, otherwise it downloads the
# newest version from GitHub and unpacks it over the folder), reinstalls the packages with install.sh and shows the
# old and new version. Your Muse login and accounts file live outside this folder and are not touched.
# Quit Claude Desktop (Cmd + Q) and open it again afterwards, so it starts the new version.
set -u

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="${MUSE_MCP_REPO:-joshi-Shubh/Muse-MCP}"
BRANCH="${MUSE_MCP_BRANCH:-main}"

fail() { echo "update failed: $1" >&2; exit 1; }

version() { sed -n 's/^__version__ = "\(.*\)"/\1/p' "$DIR/muse_mcp/__init__.py" 2>/dev/null | head -n 1; }

# Everything is inside a function and the script ends with "main; exit", so bash has read the whole script before
# the update can replace this file.
main() {
  [ -f "$DIR/pyproject.toml" ] || fail "run this script from inside the muse-mcp folder"

  local old new
  old="$(version)"
  echo "Installed version: ${old:-unknown}"

  if [ -d "$DIR/.git" ]; then
    command -v git >/dev/null || fail "this folder is a git clone but git is not installed"
    local origin
    origin="$(git -C "$DIR" remote get-url origin 2>/dev/null || true)"
    case "$origin" in
      *"$REPO"*) ;;
      *) echo "Note: this folder pulls from '${origin:-no remote}', not from https://github.com/$REPO" ;;
    esac
    echo "Updating with git pull ..."
    git -C "$DIR" pull --ff-only \
      || fail "git pull failed. If you changed files in this folder, put those changes aside and try again."
  else
    command -v curl >/dev/null || fail "curl not found (needed to download the new version)"
    command -v tar >/dev/null || fail "tar not found (needed to unpack the new version)"
    echo "Downloading the newest version from GitHub ..."
    local archive
    archive="$(mktemp "${TMPDIR:-/tmp}/muse-mcp-update.XXXXXX")" || fail "could not create a temporary file"
    curl -fsSL "https://github.com/$REPO/archive/refs/heads/$BRANCH.tar.gz" -o "$archive" \
      || { rm -f "$archive"; fail "download failed (no network, or the repository or branch is wrong)"; }
    tar -tzf "$archive" >/dev/null 2>&1 || { rm -f "$archive"; fail "the download is not a valid archive"; }
    tar -xzf "$archive" -C "$DIR" --strip-components=1 \
      || { rm -f "$archive"; fail "could not unpack the new version into $DIR"; }
    rm -f "$archive"
  fi

  [ -f "$DIR/install.sh" ] || fail "install.sh is missing after the update"
  echo "Reinstalling ..."
  bash "$DIR/install.sh" || fail "the reinstall failed (see the messages above)"

  new="$(version)"
  echo
  if [ "$old" = "$new" ]; then
    echo "Done. muse-mcp is at version ${new:-unknown}."
  else
    echo "Done. muse-mcp updated from ${old:-unknown} to ${new:-unknown}."
  fi
  echo "Next: quit Claude Desktop (Cmd + Q) and open it again."
  echo "Check: muse-mcp doctor     (with several Muse accounts add: --account NAME)"
}

main "$@"
exit $?
