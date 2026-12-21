#!/bin/sh
set -eu
set +x
umask 077
runtime=/opt/uc01-production
export PYTHONPATH="$runtime/current"
exec "$runtime/venv/bin/python" -B -m tools.final.production_gate verify "$@"
