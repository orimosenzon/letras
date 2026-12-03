#!/bin/bash
# Cron entry for the chords/tabs helper (see tools/listen_worker.py). Every 10 minutes:
#   */10 * * * * /home/ori/fun/vibe_coding/letras/tools/listen_cron.sh
export PATH="/home/ori/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
cd "$(dirname "$0")/.." || exit 1
python3 tools/listen_worker.py >> tools/listen_worker.log 2>&1
