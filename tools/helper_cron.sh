#!/bin/bash
# Keeps the helper machine's worker alive (see tools/helper.py). Once a minute from cron;
# when one is already running this does nothing:
#   * * * * * $HOME/.local/share/letras-helper/repo/tools/helper_cron.sh
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
cd "$(dirname "$0")/.." || exit 1
LOG="${LETRAS_HELPER_HOME:-$HOME/.local/share/letras-helper}/helper.log"
mkdir -p "$(dirname "$LOG")"
# keep the log from growing without end
[ -f "$LOG" ] && [ "$(stat -c %s "$LOG")" -gt 5000000 ] && mv "$LOG" "$LOG.old"
exec python3 tools/helper.py >> "$LOG" 2>&1
