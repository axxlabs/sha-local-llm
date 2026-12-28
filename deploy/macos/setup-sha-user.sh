#!/bin/bash
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
#
# Set up a release install of sha on a Mac under its own hidden user. Run once, with sudo, from the unpacked and
# verified release folder:
#
#   sudo deploy/macos/setup-sha-user.sh [--share DIR]...
#
# It makes the hidden user `sha` (home /private/var/sha, no login shell), copies this release to
# /private/var/sha/releases/<n> with `current` pointing at it and prepares it (uv sync), installs the key helper
# (setup-key.sh --owner sha) and /usr/local/bin/sha, which runs the CLI as `sha`, and gives `sha` read-only access
# to each --share folder (model files kept elsewhere) and passage through the folders above it.
set -euo pipefail

SRC="$(cd "$(dirname "$0")/../.." && pwd -P)"
HOME_SHA=/private/var/sha
SHARES=()
while [ $# -gt 0 ]; do
  case "$1" in
    --share) SHARES+=("$(cd "$2" && pwd -P)"); shift 2 ;;
    *) echo "unknown argument: $1 (usage: sudo $0 [--share DIR]...)" >&2; exit 2 ;;
  esac
done

die() { echo "setup-sha-user: $*" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || die "run it with sudo"
[ -f "$SRC/RELEASE" ] || die "$SRC isn't a release (no RELEASE file); a checkout runs under your own login"
read -r RELEASE _ < "$SRC/RELEASE" || true
case "$RELEASE" in ''|*[!0-9]*) die "RELEASE doesn't start with a release number" ;; esac
UV="$(command -v uv || true)"
[ -n "$UV" ] || die "uv is needed: brew install uv"
UV_DIR="$(cd "$(dirname "$UV")" && pwd -P)"
PATH_SHA="/opt/podman/bin:/opt/homebrew/bin:$UV_DIR:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

echo "1. The sha user"
if ! id sha >/dev/null 2>&1; then
  USED="$(dscl . -list /Users UniqueID | awk '{print $2}'; dscl . -list /Groups PrimaryGroupID | awk '{print $2}')"
  id_free() { ! grep -qx "$1" <<< "$USED"; }
  SHA_ID=""
  for n in $(seq 499 -1 400); do if id_free "$n"; then SHA_ID="$n"; break; fi; done
  [ -n "$SHA_ID" ] || die "no free id from 400 to 499"
  dscl . -create /Groups/sha PrimaryGroupID "$SHA_ID"
  dscl . -create /Users/sha UniqueID "$SHA_ID"
  dscl . -create /Users/sha PrimaryGroupID "$SHA_ID"
  dscl . -create /Users/sha UserShell /usr/bin/false
  dscl . -create /Users/sha NFSHomeDirectory "$HOME_SHA"
  dscl . -create /Users/sha RealName "sha, a self-hosted assistant"
  dscl . -create /Users/sha IsHidden 1
  dscl . -create /Users/sha Password '*'
fi
install -d -o sha -g sha -m 0700 "$HOME_SHA"
as_sha() { sudo -u sha env HOME="$HOME_SHA" PATH="$PATH_SHA" "$@"; }
as_sha test -x "$UV" || die "$UV isn't usable by the sha user: install uv for all users"

echo "2. Release $RELEASE in $HOME_SHA/releases/$RELEASE"
install -d -o sha -g sha -m 0700 "$HOME_SHA/releases"
DEST="$HOME_SHA/releases/$RELEASE"
if [ "$SRC" != "$DEST" ]; then
  rm -rf "$DEST"
  cp -a "$SRC" "$DEST"
  rm -rf "$DEST/.venv"
fi
chown -R sha:sha "$DEST"
as_sha sh -c "cd '$DEST' && uv sync --frozen --no-dev -q"
ln -sfn "$RELEASE" "$HOME_SHA/releases/current"
chown -h sha:sha "$HOME_SHA/releases/current"

echo "3. The key helper"
"$SRC/deploy/macos/setup-key.sh" --owner sha

echo "4. /usr/local/bin/sha"
install -d -m 0755 /usr/local/bin
cat > /usr/local/bin/sha <<EOF
#!/bin/sh
# sha's CLI on a release install: it runs as the sha user. Made by setup-sha-user.sh.
set -- env HOME=$HOME_SHA PATH=$PATH_SHA \\
  sh -c 'cd $HOME_SHA && exec $HOME_SHA/releases/current/.venv/bin/sha "\$@"' sha "\$@"
if [ "\$(id -un)" = sha ]; then exec "\$@"; fi
exec sudo -u sha "\$@"
EOF
chmod 755 /usr/local/bin/sha

if [ ${#SHARES[@]} -gt 0 ]; then
  echo "5. Shared folders (read-only for sha)"
  for dir in "${SHARES[@]}"; do
    [ -d "$dir" ] || die "$dir isn't a folder"
    chmod -R +a "user:sha allow list,search,read,readattr,readextattr,readsecurity,file_inherit,directory_inherit" "$dir"
    parent="$(dirname "$dir")"
    while [ "$parent" != "/" ]; do
      [ "$(( $(stat -f '%Lp' "$parent") % 2 ))" -eq 1 ] || chmod +a "user:sha allow search" "$parent"
      parent="$(dirname "$parent")"
    done
    echo "   $dir"
  done
fi

echo
echo "Done. Release $RELEASE is installed for the sha user. Next, as yourself (it asks for your password):"
echo "  sha init --name <household> --timezone <tz>   (then sha models download, sha install, sha start)"
