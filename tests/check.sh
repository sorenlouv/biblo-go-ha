#!/bin/sh
# Offline tests. Use only the bundled fake settings.
set -eu
cd "$(dirname "$0")/.."
export BIBLO_CONFIG="$(cat tests/options.json)"
for file in biblo_player/*.js; do node --check "$file"; done
node --test tests/*.test.js
python -B -m unittest discover -s tests
for suite in ingress signin_ui signin_flow catalogue library_flow loans playback startup queue_flow stage_book timeline ha_link_test setup_ui profiles_ui recovery_guard recovery_flow recovery_freeze volume_ui seek_ui resume_ui queue_ui; do
    echo "$suite"
    python -B "tests/$suite.py"
done
