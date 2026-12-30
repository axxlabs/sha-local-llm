#!/bin/sh
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
# The browser container's start. Root here only long enough to step down: the
# encrypted profiles are mounted by gocryptfs running as the person (the container's user is theirs, keep-id) with
# one capability, the mount; then the supervisor and every browser run as the person with no capabilities at all
# and Chromium's own sandbox on. Every file on disk stays the person's (backups, Clear browser).
set -eu
PASS=/run/sha/profiles-key
U="$(stat -c %u /profiles.enc)"
G="$(stat -c %g /profiles.enc)"
as_person() { setpriv --reuid="$U" --regid="$G" --clear-groups "$@"; }
mkdir -p /profiles /tmp/home
chown "$U:$G" /profiles /tmp/home
if [ ! -f /profiles.enc/gocryptfs.conf ]; then  # the first start: an empty, encrypted folder
  as_person --inh-caps=+sys_admin --ambient-caps=+sys_admin gocryptfs -init -q -passfile "$PASS" /profiles.enc
fi
as_person --inh-caps=+sys_admin --ambient-caps=+sys_admin \
  gocryptfs -q -noprealloc -nosyslog -passfile "$PASS" /profiles.enc /profiles </dev/null >/dev/null 2>&1
# Chromium's own settings: a page gets no capture of the display (it blanked the display and stopped the page),
# and Chromium makes no offer of its own: to save a password, an address or a card, to translate, to sign in to
# Chromium, to be the default browser (an offer covered the page after a sign-in).
mkdir -p /etc/opt/chrome_for_testing/policies/managed
echo '{"ScreenCaptureAllowed": false, "PasswordManagerEnabled": false, "AutofillAddressEnabled": false, "AutofillCreditCardEnabled": false, "PasswordLeakDetectionEnabled": false, "TranslateEnabled": false, "BrowserSignin": 0, "SyncDisabled": true, "DefaultBrowserSettingEnabled": false, "PromotionalTabsEnabled": false, "PrivacySandboxPromptEnabled": false}' >/etc/opt/chrome_for_testing/policies/managed/sha.json
export HOME=/tmp/home
bare="setpriv --reuid=$U --regid=$G --clear-groups --inh-caps=-all --bounding-set=-all --no-new-privs"
exec $bare node /etc/sha-browser/supervisor.mjs
