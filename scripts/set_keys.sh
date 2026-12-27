#!/usr/bin/env bash
# Prompt for Scout deploy secrets one at a time (input hidden) and save them in .env. Enter skips a key.
# Usage: scripts/set_keys.sh [KEY_NAME ...]   (no arguments: every key not yet saved)
set -euo pipefail
cd "$(dirname "$0")/.."
touch .env && chmod 600 .env
keys=(
  "UT511_KEY|Utah: udottraffic.utah.gov/developers/doc"
  "NC511_KEY|North Carolina: drivenc.gov/developers/doc"
  "CT511_KEY|Connecticut: ctroads.org/developers/doc"
  "AK511_KEY|Alaska: 511.alaska.gov/developers/doc"
  "WI511_KEY|Wisconsin: 511wi.gov/developers/doc"
  "ID511_KEY|Idaho: 511.idaho.gov/developers/doc"
  "GA511_KEY|Georgia (pending): 511ga.org/developers/doc"
  "NV511_KEY|Nevada (pending): nvroads.com/developers/doc"
  "AZ511_KEY|Arizona: az511.com/developers/doc"
  "LA511_KEY|Louisiana: 511la.org/developers/doc"
  "OHGO_KEY|Ohio: publicapi.ohgo.com"
  "RW_SLACK_WEBHOOK|Slack ops-alert webhook URL"
)
for entry in "${keys[@]}"; do
  name=${entry%%|*}; where=${entry#*|}
  if [ $# -gt 0 ] && [[ " $* " != *" $name "* ]]; then continue; fi  # optional: only the keys named as arguments
  if grep -q "^$name=." .env; then echo "✓ $name already saved ($where)"; continue; fi
  printf '\n%s\n  Paste %s (Enter to skip): ' "$where" "$name"
  IFS= read -rs val; echo
  val=$(printf '%s' "$val" | tr -d '[:space:]')
  [ -n "$val" ] || { echo "  skipped"; continue; }
  tmp=$(mktemp); grep -v "^$name=" .env > "$tmp" || true
  printf '%s=%s\n' "$name" "$val" >> "$tmp"; mv "$tmp" .env; chmod 600 .env
  echo "  ✓ saved $name (${#val} characters)"
done
echo; echo "Done. Close this pane."
