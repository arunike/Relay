#!/bin/sh
# Run from the project you want to monitor. No sudo, shell profile edits or downloads.
#   sh scripts/install.sh --all       one job that finds and syncs every folder with chats (Claude Code, OpenCode)
#   sh scripts/install.sh             install, or add this project to an existing install
#   sh scripts/install.sh --upgrade   replace the installed code and restart every registered project
set -eu
umask 077
repo=$(CDPATH= cd "$(dirname "$0")/.." && pwd -P)
src="$repo/src"
project=$(pwd -P)
dest="$HOME/.local/opt/relay-preview"
upgrade=0
all=0
[ "${1:-}" = --upgrade ] && upgrade=1
[ "${1:-}" = --all ] && { all=1; upgrade=1; }
auto="$HOME/Library/LaunchAgents/local.relay.auto.plist"
[ "$(uname -s)" = Darwin ] || { echo 'Use relay.py watch on Linux. This installer requires macOS.'; exit 1; }
[ "$all" = 1 ] || [ -f "$auto" ] || { [ "$project" != "$repo" ] && [ "$project" != "$HOME" ] && [ "$project" != / ]; } || { echo 'Run from a separate project directory.'; exit 1; }

# macOS ships Python 3.9 as python3. Relay needs 3.11 or newer.
py=
for c in "${RELAY_PYTHON:-}" python3.14 python3.13 python3.12 python3.11 \
         /opt/homebrew/bin/python3 /usr/local/bin/python3 python3; do
  [ -n "$c" ] || continue
  p=$(command -v "$c" 2>/dev/null) || continue
  if "$p" -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)' 2>/dev/null; then
    py=$(cd "$(dirname "$p")" && pwd -P)/$(basename "$p")
    break
  fi
done
[ -n "$py" ] || { echo 'Install Python 3.11 or newer first, for example: brew install python@3.13'; exit 1; }

# Relay reads the histories directly. It runs only the opencode CLI, and the codex
# CLI when present, so an agent counts as installed when its command or store exists.
agents=
[ -d "$HOME/.claude" ] || command -v claude >/dev/null && agents="$agents,claude"
{ command -v codex >/dev/null || [ -x /Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex ] || [ -d "$HOME/.codex/sessions" ]; } && agents="$agents,codex"
{ command -v copilot >/dev/null || [ -d "$HOME/.copilot" ]; } && agents="$agents,copilot"
if command -v opencode >/dev/null; then
  if [ -f "$HOME/.local/share/opencode/opencode.db" ]; then
    agents="$agents,opencode"
  else
    echo 'Skipping OpenCode: open it once in this project, exit, then run this installer again to add it.'
  fi
fi
agents=${agents#,}
case "$agents" in *,*) ;; *) echo "Found only: ${agents:-none}. Relay needs at least two agents."; exit 1;; esac

files="relay.py native.py titles.py launchd.py auto.py orca.py"
if [ -d "$dest" ]; then
  same=1
  for f in $files; do cmp -s "$src/$f" "$dest/$f" || same=0; done
  cmp -s "$repo/README.md" "$dest/README.md" || same=0
  diff -rq -x __pycache__ "$src/session_migrate" "$dest/session_migrate" >/dev/null 2>&1 || same=0
  if [ "$same" = 0 ]; then
    [ "$upgrade" = 1 ] || { echo "A different version is installed in $dest. Rerun with --upgrade."; exit 1; }
    new="$dest.new.$$"
    mkdir -p "$new"
    for f in $files; do cp "$src/$f" "$new/"; done
    cp "$repo/README.md" "$new/"
    rsync -a --exclude __pycache__ "$src/session_migrate" "$new/"
    rm -rf "$dest.old"
    mv "$dest" "$dest.old" && mv "$new" "$dest" && rm -rf "$dest.old"
    # Each job runs dest/relay.py, so a restart picks up the new code.
    for plist in "$HOME"/Library/LaunchAgents/local.relay.*.plist; do
      [ -f "$plist" ] || continue
      label=$(basename "$plist" .plist)
      launchctl kickstart -k "gui/$(id -u)/$label" >/dev/null 2>&1 && echo "Restarted $label"
    done
  fi
else
  mkdir -p "$dest"
  for f in $files; do cp "$src/$f" "$dest/"; done
  cp "$repo/README.md" "$dest/"
  rsync -a --exclude __pycache__ "$src/session_migrate" "$dest/"
fi

if [ "$all" = 1 ]; then
  # Stop the per-folder jobs first; they hold the locks the single job needs.
  for plist in "$HOME"/Library/LaunchAgents/local.relay.*.plist; do
    [ -f "$plist" ] && [ "$plist" != "$auto" ] || continue
    launchctl bootout "gui/$(id -u)/$(basename "$plist" .plist)" >/dev/null 2>&1 || true
    rm -f "$plist"
  done
  [ -f "$auto" ] || "$py" "$dest/relay.py" start-all
  echo 'Watching every folder with chats. Deletion propagation keeps its current setting, off by default.'
  exit 0
fi
if [ -f "$auto" ]; then
  echo 'The all-folders job is installed and already covers this folder.'
  exit 0
fi

state=$("$py" "$dest/relay.py" status "$project" 2>/dev/null) || state=
if [ -z "$state" ]; then
  "$py" "$dest/relay.py" init "$project" --agents "$agents"
fi
"$py" "$dest/relay.py" start "$project" 2>/dev/null || echo 'Already running for this project.'
"$py" "$dest/relay.py" status "$project"
echo 'Watching new chats. Deletion propagation is off. See README.md for controls.'
