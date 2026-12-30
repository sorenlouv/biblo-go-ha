#!/bin/sh
# Offline tests. Use only the bundled fake settings.
set -eu
cd "$(dirname "$0")"
export BIBLO_CONFIG="$(cat options.json)"
for file in ../biblo_player/*.js; do node --check "$file"; done
node --test *.test.js
python -B run.py
