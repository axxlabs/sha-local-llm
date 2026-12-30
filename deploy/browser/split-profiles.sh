#!/bin/sh
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
# Once, after a release that kept every person's profile in one encrypted folder under one key: each profile is
# copied into an encrypted folder of its own, under the person's own key (/keys/<id>). Run by `sha install` in a
# container with no network and no browser. The old folder is mounted read-only; `sha install` deletes it after.
set -eu
mkdir /shared /own
gocryptfs -q -ro -nosyslog -passfile /run/sha/profiles-key /shared.enc /shared
for key in /keys/*; do
  person="$(basename "$key")"
  [ -d "/shared/$person" ] || continue
  mkdir "/moving/$person"
  gocryptfs -init -q -passfile "$key" "/moving/$person"
  gocryptfs -q -noprealloc -nosyslog -passfile "$key" "/moving/$person" /own
  cp -a "/shared/$person/." /own/
  umount /own
done
umount /shared
sync
