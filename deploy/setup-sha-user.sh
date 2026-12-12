#!/usr/bin/env bash
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
#
# Set up a release install of sha under its own system user (SPEC §3.6). Run once, with sudo, from the unpacked
# and verified release folder:
#
#   sudo deploy/setup-sha-user.sh [--share DIR]...
#
# It makes the `sha` user (home /var/lib/sha, no login shell) with subordinate ids for rootless Podman and
# lingering (it runs at boot, with nobody logged in); copies this release to /var/lib/sha/releases/<n> with
# `current` pointing at it and prepares it (uv sync); installs the key helper (setup-key.sh --owner sha) and
# /usr/local/bin/sha, which runs the CLI as `sha`;
# and gives `sha` read-only access to each --share folder (model files kept elsewhere), plus traverse-only
# access to the folders above it that others can't enter. Run it again to share more folders.
set -euo pipefail

SRC="$(cd "$(dirname "$0")/.." && pwd)"
HOME_SHA=/var/lib/sha
SHARES=()
while [ $# -gt 0 ]; do
  case "$1" in
    --share) SHARES+=("$(realpath "$2")"); shift 2 ;;
    *) echo "unknown argument: $1 (usage: sudo $0 [--share DIR]...)" >&2; exit 2 ;;
  esac
done

die() { echo "setup-sha-user: $*" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || die "run it with sudo"
[ -f "$SRC/RELEASE" ] || die "$SRC isn't a release (no RELEASE file); a hot-staging checkout runs under your own login"
read -r RELEASE _ < "$SRC/RELEASE" || true  # (no newline at the end is fine)
case "$RELEASE" in ''|*[!0-9]*) die "RELEASE doesn't start with a release number" ;; esac
UV="$(command -v uv || true)"
[ -n "$UV" ] || die "uv is needed (https://docs.astral.sh/uv/, installed for all users, e.g. in /usr/local/bin)"
UV="$(realpath "$UV")"  # the real folder, not a symlinked one such as /usr/sbin

echo "1. The sha user"
if ! id sha >/dev/null 2>&1; then
  useradd --system --user-group --create-home --home-dir "$HOME_SHA" --shell /usr/sbin/nologin \
    --comment "sha, a self-hosted assistant" sha
fi
chmod 700 "$HOME_SHA"
SHA_UID="$(id -u sha)"
if ! grep -q '^sha:' /etc/subuid 2>/dev/null; then
  # The next free range of 65536 ids after every range already given out.
  start=$(cat /etc/subuid /etc/subgid 2>/dev/null | awk -F: 'BEGIN{m=100000} {e=$2+$3; if (e>m) m=e} END{print m}')
  usermod --add-subuids "$start-$((start + 65535))" --add-subgids "$start-$((start + 65535))" sha
fi
loginctl enable-linger sha
for _ in $(seq 30); do [ -d "/run/user/$SHA_UID" ] && break; sleep 1; done
[ -d "/run/user/$SHA_UID" ] || die "sha's user manager didn't start (loginctl enable-linger sha)"
sudo -u sha test -x "$UV" || die "$UV isn't usable by the sha user: install uv for all users"

as_sha() {
  sudo -u sha env HOME="$HOME_SHA" XDG_RUNTIME_DIR="/run/user/$SHA_UID" \
    DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$SHA_UID/bus" PATH="$(dirname "$UV"):/usr/local/bin:/usr/bin:/bin" "$@"
}

echo "2. Release $RELEASE in $HOME_SHA/releases/$RELEASE"
install -d -o sha -g sha -m 700 "$HOME_SHA/releases"
DEST="$HOME_SHA/releases/$RELEASE"
if [ "$(realpath "$SRC")" != "$(realpath -m "$DEST")" ]; then
  rm -rf "$DEST"
  cp -a "$SRC" "$DEST"
  rm -rf "$DEST/.venv"
fi
chown -R sha:sha "$DEST"
as_sha sh -c "cd '$DEST' && uv sync --frozen --no-dev -q"
ln -sfn "$RELEASE" "$HOME_SHA/releases/current"
chown -h sha:sha "$HOME_SHA/releases/current"

echo "3. The key helper (SPEC §3.8.17-31)"
"$SRC/deploy/setup-key.sh" --owner sha

echo "4. /usr/local/bin/sha"
cat > /usr/local/bin/sha <<EOF
#!/bin/sh
# sha's CLI on a release install (SPEC §3.6): it runs as the sha user. Made by setup-sha-user.sh.
uid=\$(id -u sha) || exit 1
# Logs are read as whoever asks, not as sha: a system user's services log to the system journal (systemd keeps
# a journal of its own only for UIDs from 1000), which sha can't read and an admin (wheel, adm) or root can.
if [ "\${1:-}" = logs ]; then
  case "\${2:-agent}" in agent|llm|browser) ;; *) echo "usage: sha logs [agent|llm|browser]" >&2; exit 2 ;; esac
  exec journalctl _UID=\$uid _SYSTEMD_USER_UNIT=sha-\${2:-agent}.service -n 100 -f
fi
set -- env HOME=$HOME_SHA XDG_RUNTIME_DIR=/run/user/\$uid DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/\$uid/bus \\
  PATH=$(dirname "$UV"):/usr/local/bin:/usr/bin:/bin \\
  sh -c 'cd $HOME_SHA && exec $HOME_SHA/releases/current/.venv/bin/sha "\$@"' sha "\$@"
if [ "\$(id -u)" = "\$uid" ]; then exec "\$@"; fi
exec sudo -u sha "\$@"
EOF
chmod 755 /usr/local/bin/sha

if [ ${#SHARES[@]} -gt 0 ]; then
  echo "5. Shared folders (read-only for sha)"
  command -v setfacl >/dev/null || die "setfacl is needed (the acl package)"
  for dir in "${SHARES[@]}"; do
    [ -d "$dir" ] || die "$dir isn't a folder"
    setfacl -R -m u:sha:rX "$dir"
    setfacl -R -d -m u:sha:rX "$dir"  # and what's added later
    parent="$(dirname "$dir")"
    while [ "$parent" != "/" ]; do
      # A folder others can't enter (a 0700 home): sha may pass through, not list it.
      [ "$(( $(stat -c '%a' "$parent") % 2 ))" -eq 1 ] || setfacl -m u:sha:x "$parent"
      parent="$(dirname "$parent")"
    done
    echo "   $dir"
  done
fi

echo
echo "Done. Release $RELEASE is installed for the sha user. Next, as yourself (it asks for your password):"
echo "  sha init --name <household> --timezone <tz>   (then sha models download, sha install, sha start)"
