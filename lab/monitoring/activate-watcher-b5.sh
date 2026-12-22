#!/bin/sh
# Run as root on vm-jenkins after ending the current UC02 session.
set -eu
umask 077
[ "$(id -u)" -eq 0 ]
stage=/tmp/uc02-b5-stage
live=/opt/uc02-watcher/tools/final
drop=/etc/systemd/system/uc02-watcher.service.d/20-b5-smtp.conf
credential=/etc/uc02-watcher/smtp-password
[ "$(stat -c '%U:%G:%a' "$credential")" = root:uc02-watcher:440 ]
curl -fsS --max-time 6 http://127.0.0.1:18994/state |
    python3 -c 'import json,sys; assert not json.load(sys.stdin).get("active"), "End the current monitoring session"'
files='monitoring_delivery.py monitoring_http.py watcher_email.py'
python3 -m compileall -q "$stage"
backup=$(mktemp -d /var/backups/uc02/b5-watcher.XXXXXX)
for name in $files; do
    [ -f "$stage/$name" ]
    if [ -e "$live/$name" ]; then cp -- "$live/$name" "$backup/$name"; fi
done
if [ -e "$drop" ]; then cp -- "$drop" "$backup/drop-in"; fi
rollback() {
    for name in $files; do
        if [ -f "$backup/$name" ]; then
            install -o root -g root -m 0644 "$backup/$name" "$live/$name"
        else
            rm -f -- "$live/$name"
        fi
    done
    if [ -f "$backup/drop-in" ]; then
        install -o root -g root -m 0644 "$backup/drop-in" "$drop"
    else
        rm -f -- "$drop"
    fi
    systemctl daemon-reload
    systemctl restart uc02-watcher
}
trap 'rollback' EXIT
for name in $files; do
    install -o root -g root -m 0644 "$stage/$name" "$live/$name"
done
sh "$stage/configure-watcher-email.sh"
systemctl restart uc02-watcher
curl -fsS --retry 8 --retry-delay 1 --retry-connrefused --max-time 3 http://127.0.0.1:18994/health
curl -fsS --max-time 6 'http://127.0.0.1:18994/mail-audit?session=lab-b5-preflight'
trap - EXIT
printf '\nWatcher email runtime installed. Backup: %s\n' "$backup"
