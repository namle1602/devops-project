#!/bin/sh
set -eu
umask 077
[ "$(id -u)" -eq 0 ]
[ -d /etc/uc02-watcher ]
tmp=$(mktemp /etc/uc02-watcher/.smtp-password.XXXXXX)
trap 'rm -f -- "$tmp"' EXIT
IFS= read -r credential
[ "${#credential}" -eq 16 ]
case "$credential" in *[!a-zA-Z0-9]*) exit 2 ;; esac
printf '%s' "$credential" >"$tmp"
unset credential
chown root:uc02-watcher "$tmp"
chmod 0440 "$tmp"
mv -f -- "$tmp" /etc/uc02-watcher/smtp-password
printf '%s\n' 'Watcher credential installed.'
