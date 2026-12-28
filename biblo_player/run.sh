#!/bin/sh
# Entry point. The website and its helpers get no Supervisor credentials.
set -eu
umask 077
install -d -m 700 -o biblo -g biblo /data/home /tmp/biblo
exec python3 -u -B /app/runner.py
