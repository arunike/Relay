#!/bin/sh
# Stops every Relay project and removes the installed code.
#   sh scripts/uninstall.sh           keep each project's state (mappings and recovery copies)
#   sh scripts/uninstall.sh --purge   also delete that state; recovery is then impossible
# Mirrored conversations already written into each agent's history stay where they are.
set -eu
[ "$(uname -s)" = Darwin ] || { echo 'This script is for macOS.'; exit 1; }
for plist in "$HOME"/Library/LaunchAgents/local.relay.*.plist; do
  [ -f "$plist" ] || continue
  label=$(basename "$plist" .plist)
  launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
  rm -f "$plist"
  echo "Stopped $label"
done
rm -rf "$HOME/.local/opt/relay-preview"
echo "Removed $HOME/.local/opt/relay-preview"
if [ "${1:-}" = --purge ]; then
  rm -rf "$HOME/.local/share/relay-sync"
  echo "Deleted $HOME/.local/share/relay-sync"
else
  echo "Kept state in $HOME/.local/share/relay-sync. Rerun with --purge to delete it."
fi
