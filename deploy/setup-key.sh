#!/usr/bin/env bash
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
#
# Install the key helper and its boot unit (SPEC §3.8.1). Run with sudo from the release (or checkout) folder:
#
#   sudo deploy/setup-key.sh [--owner ACCOUNT]
#
# ACCOUNT runs sha: `sha` on a release install (setup-sha-user.sh calls this), the developer's own login on hot
# staging (the default, the account that ran sudo). Both can be on one computer: run it once for each. It
# installs /usr/local/libexec/sha-key (root's copy: the account can't change it), registers ACCOUNT, adds the
# sudoers entry that lets ACCOUNT seal its own two keys without a password, and (re)writes sha-key.service,
# which publishes every registered account's unsealed keys as /run/sha/<account>/* at boot. Run it again to
# refresh the helper.
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
OWNER="${SUDO_USER:-}"
while [ $# -gt 0 ]; do
  case "$1" in
    --owner) OWNER="$2"; shift 2 ;;
    *) echo "unknown argument: $1 (usage: sudo $0 [--owner ACCOUNT])" >&2; exit 2 ;;
  esac
done
die() { echo "setup-key: $*" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || die "run it with sudo"
[ -n "$OWNER" ] && [ "$OWNER" != root ] || die "say which account runs sha: --owner ACCOUNT"
OWNER_ID="$(id -u "$OWNER")" || die "no account $OWNER"
command -v systemd-creds >/dev/null || die "systemd-creds is needed (it comes with systemd)"

echo "Key helper for $OWNER"
install -D -m 0755 -o root -g root "$SRC/sha-key" /usr/local/libexec/sha-key
install -d -m 0755 /etc/sha/owners
: > "/etc/sha/owners/$OWNER"

tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
cat > "$tmp" <<SUDO
# sha: $OWNER seals its own data key and browser profiles' key (SPEC §3.8.1). Made by setup-key.sh.
$OWNER ALL=(root) NOPASSWD: /usr/local/libexec/sha-key seal $OWNER data-key, /usr/local/libexec/sha-key seal $OWNER profiles-key
SUDO
if command -v visudo >/dev/null; then visudo -cf "$tmp" >/dev/null || die "the sudoers entry doesn't parse"; fi
install -m 0440 -o root -g root "$tmp" "/etc/sudoers.d/sha-key-$OWNER"

# The boot unit runs before the user manager of every account that runs sha.
before=""
for f in /etc/sha/owners/*; do
  uid="$(id -u "$(basename "$f")" 2>/dev/null)" || continue  # an account since removed
  before="$before user@$uid.service"
done
sed -e "s/^@BEFORE@$/Before=${before# }/" "$SRC/sha-key.service" > /etc/systemd/system/sha-key.service
systemctl daemon-reload
systemctl enable sha-key.service >/dev/null 2>&1
systemctl restart sha-key.service
echo "Done: sha-key.service is enabled; the keys are published as /run/sha/$OWNER/* at every boot."
