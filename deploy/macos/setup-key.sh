#!/bin/bash
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
#
# Install the key helper and its boot job on a Mac. Run with sudo from the release (or checkout) folder:
#
#   sudo deploy/macos/setup-key.sh [--owner ACCOUNT]
#
# ACCOUNT runs sha: `sha` on a release install (setup-sha-user.sh calls this), the developer's own login otherwise.
# It compiles the Secure Enclave helper with the Xcode command line tools, installs it and sha-key root-owned in
# /usr/local/libexec, registers ACCOUNT, adds the sudoers entry that lets ACCOUNT seal its own two keys without a
# password, and installs the launch daemon that publishes every registered account's keys at boot and loads its jobs.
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
id -u "$OWNER" >/dev/null 2>&1 || die "no account $OWNER"
SWIFTC="$(xcrun --find swiftc 2>/dev/null)" || die "the Xcode command line tools are needed: xcode-select --install"

echo "Key helper for $OWNER"
install -d -m 0755 -o root -g wheel /usr/local/libexec
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
"$SWIFTC" -O -o "$tmp/sha-key-se" "$SRC/sha-key.swift"
install -m 0755 -o root -g wheel "$tmp/sha-key-se" /usr/local/libexec/sha-key-se
install -m 0755 -o root -g wheel "$SRC/sha-key" /usr/local/libexec/sha-key
install -d -m 0755 -o root -g wheel /etc/sha/owners
: > "/etc/sha/owners/$OWNER"

cat > "$tmp/sudoers" <<SUDO
# sha: $OWNER seals its own data key and browser profiles' key. Made by setup-key.sh.
$OWNER ALL=(root) NOPASSWD: /usr/local/libexec/sha-key seal $OWNER data-key, /usr/local/libexec/sha-key seal $OWNER profiles-key
SUDO
visudo -cf "$tmp/sudoers" >/dev/null || die "the sudoers entry doesn't parse"
install -d -m 0755 -o root -g wheel /etc/sudoers.d
install -m 0440 -o root -g wheel "$tmp/sudoers" "/etc/sudoers.d/sha-key-$OWNER"

PLIST=/Library/LaunchDaemons/ai.axxlabs.sha-key.plist
cat > "$tmp/plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>ai.axxlabs.sha-key</string>
  <key>ProgramArguments</key><array><string>/usr/local/libexec/sha-key</string><string>load</string></array>
  <key>RunAtLoad</key><true/>
</dict>
</plist>
PLIST
install -m 0644 -o root -g wheel "$tmp/plist" "$PLIST"
launchctl bootout system/ai.axxlabs.sha-key 2>/dev/null || true
launchctl bootstrap system "$PLIST"
echo "Done: the keys are published in /private/var/run/sha/$OWNER at every boot."
