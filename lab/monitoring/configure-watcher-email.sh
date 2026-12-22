#!/bin/sh
# Run as root on vm-jenkins. Only alters the UC02 Watcher service drop-in.
set -eu
[ "$(id -u)" -eq 0 ]
host=smtp.gmail.com
addresses=$(getent ahostsv4 "$host" | awk '$2=="STREAM" {print $1 "/32"}' | sort -u)
[ -n "$addresses" ]
allow=$(printf '%s\n' "$addresses" | paste -sd' ' -)
dir=/etc/systemd/system/uc02-watcher.service.d
install -d -m 0755 "$dir"
tmp=$(mktemp "$dir/.b5-smtp.XXXXXX")
trap 'rm -f -- "$tmp"' EXIT
cat >"$tmp" <<EOF
[Service]
Environment=UC02_WATCH_SMTP_PASSWORD_FILE=/etc/uc02-watcher/smtp-password
IPAddressAllow=$allow
EOF
chmod 0644 "$tmp"
mv -f -- "$tmp" "$dir/20-b5-smtp.conf"
systemctl daemon-reload
printf '%s\n' 'Watcher SMTP drop-in prepared. Restart watcher after ending the current session.'
