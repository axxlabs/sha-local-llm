#!/bin/sh
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
# The start of one person's browser container. Root here only long enough to step down: the person's encrypted
# profile is mounted by gocryptfs running as the person (the container's user is theirs, keep-id) with one
# capability, the mount; then the supervisor and the browser run as the person with no capabilities at all and
# Chromium's own sandbox on. Every file on disk stays the person's (backups).
set -eu
PASS=/run/sha/profile-key
U="$(stat -c %u /profile.enc)"
G="$(stat -c %g /profile.enc)"
as_person() { setpriv --reuid="$U" --regid="$G" --clear-groups "$@"; }
mkdir -p /profile /tmp/home
chown "$U:$G" /profile /tmp/home
if [ ! -f /profile.enc/gocryptfs.conf ]; then  # the first start: an empty, encrypted folder
  as_person --inh-caps=+sys_admin --ambient-caps=+sys_admin gocryptfs -init -q -passfile "$PASS" /profile.enc
fi
as_person --inh-caps=+sys_admin --ambient-caps=+sys_admin \
  gocryptfs -q -noprealloc -nosyslog -passfile "$PASS" /profile.enc /profile 3<&- </dev/null >/dev/null 2>&1
# Chromium's own settings: a page gets no capture of the display (it blanked the display and stopped the page),
# and Chromium makes no offer of its own: to save a password, an address or a card, to translate, to sign in to
# Chromium, to be the default browser (an offer covered the page after a sign-in).
mkdir -p /etc/opt/chrome_for_testing/policies/managed
echo '{"ScreenCaptureAllowed": false, "PasswordManagerEnabled": false, "AutofillAddressEnabled": false, "AutofillCreditCardEnabled": false, "PasswordLeakDetectionEnabled": false, "TranslateEnabled": false, "BrowserSignin": 0, "SyncDisabled": true, "DefaultBrowserSettingEnabled": false, "PromotionalTabsEnabled": false, "PrivacySandboxPromptEnabled": false}' >/etc/opt/chrome_for_testing/policies/managed/sha.json
export HOME=/tmp/home
bare="setpriv --reuid=$U --regid=$G --clear-groups --inh-caps=-all --bounding-set=-all --no-new-privs"
exec $bare node /etc/sha-browser/supervisor.mjs
