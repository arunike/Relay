# Relay | Mac preview 0.2

Relay copies finished text conversations among four local terminal agents in one project: Claude Code, Codex, GitHub Copilot CLI and OpenCode. A conversation you start in one agent shows up in the others’ history pickers. You can continue it anywhere, and Relay carries the new turns back to every other copy.

Relay runs on your Mac only. It has no cloud service, needs no API key and downloads nothing. It uses Python’s standard library and the bundled format adapters.

**Start with a disposable project.** Relay writes directly into each agent’s local history. Back up your histories before using it for important work.

## What 0.2 was tested with

| Item | Version |
| --- | --- |
| macOS | 26.6.2, Apple silicon |
| Python | 3.13.15 (3.11 or newer is required) |
| Claude Code | 2.1.332 |
| Codex CLI | 0.180.0-alpha.5, the copy bundled inside ChatGPT.app |
| GitHub Copilot CLI | 1.0.93 |
| OpenCode | 2.0.24 (1.x code paths are kept but were not retested) |

All agent testing ran offline in isolated home folders, against a local stub model. See “Testing” below. Treat any agent update as a reason to retest.

## Install

1. Install Python 3.11 or newer if `python3 --version` shows something older. The macOS default is 3.9.

   ```bash
   brew install python@3.13
   ```

2. Put the folder somewhere, for example `~/Relay`.
3. If you use OpenCode, open it once in the project folder and exit. This creates its database.
4. Run the installer from the project folder.

   ```bash
   cd ~/RelayTrial
   sh ~/Relay/install.sh
   ```

The installer:

- finds a suitable Python, even when `python3` on your PATH is too old;
- detects which agents you have, including the Codex CLI that ships inside ChatGPT.app;
- copies the code to `~/.local/opt/relay-preview`;
- records existing sessions so Relay ignores them;
- registers a per-project LaunchAgent that starts at login.

Run it again from another folder to add that project. The exact folder matters, including inside a monorepo.

**Run the background job from the installed copy.** A LaunchAgent started from code inside `~/Downloads` stalled before Relay ran, most likely at macOS’s privacy check. The installer avoids this by copying the code to `~/.local/opt`. Projects inside `~/Downloads` worked fine.

### Upgrade

```bash
cd ~/RelayTrial
sh ~/Relay/install.sh --upgrade
```

This replaces the installed code and restarts every registered project. State from 0.1 is converted on first start.

### Uninstall

```bash
sh ~/Relay/uninstall.sh          # stop every project, remove the code, keep state
sh ~/Relay/uninstall.sh --purge  # also delete state and every recovery copy
```

Mirrored conversations already written into the agents’ histories stay there.

## Everyday use

Start a conversation in any agent in the project folder and get one reply. Exit or leave it idle. After about 60 seconds of quiet, Relay creates a copy in each other agent. Open that agent’s history picker in the same folder and pick the conversation.

- **Claude Code:** `claude --resume`
- **Codex:** `codex resume`
- **Copilot:** `copilot --resume`
- **OpenCode:** `opencode session list`, then `opencode --session <id>`

Continue wherever you like. When you stop, Relay carries the new turns to the other copies. Switch agents only after the previous one has synced. Continuing two copies before they sync creates a conflict that Relay won’t merge.

A running agent can hold an old copy in memory. Relay won’t write to a file that another process has open. Codex keeps a thread open in its background service for up to a few minutes after you quit, so a Codex sync can lag by that long.

## Controls

```bash
R="$HOME/.local/opt/relay-preview/relay.py"
PY=python3.13                  # the Python the installer chose
$PY "$R" status .              # groups, states and native IDs
$PY "$R" stop .                # unload this project's LaunchAgent
$PY "$R" start .               # load it again
launchctl list | grep local.relay
```

The log is the file `log` in the storage folder that `status` prints.

## Deletion propagation (optional, off by default)

Turn this on only after you have tested Relay. When it is on, deleting a conversation in one agent removes every linked copy.

```bash
$PY "$R" stop .
$PY "$R" enable-delete .
$PY "$R" start .
```

Use `disable-delete` the same way to turn it off.

Relay cannot see why a transcript disappeared. It treats an absence as a deletion only when all of these hold:

- Exactly one copy of exactly one conversation is missing in a pass. Two or more missing at once blocks everything for review.
- The copy stays missing for at least two minutes.
- Every other copy is unchanged since the last sync and no process has it open.
- The missing copy changed within the last 25 days. Older copies may have been removed by the agent’s own cleanup, such as Claude Code’s `cleanupPeriodDays`.
- Fewer than three deletions have spread in the last 24 hours.

A blocked group stays paused until you restore it or remove the copies yourself.

These are **not** treated as deletions:

- a Codex archive;
- an OpenCode archive;
- an unreadable store, such as a permission error or a locked database;
- a moved, renamed or unmounted project folder.

Renaming a conversation and clearing context also leave the transcript in place.

Codex copies are deleted with `codex delete --force` when the Codex CLI is available, so Codex’s own index stays consistent. OpenCode copies are deleted with `opencode session delete`. Claude Code and Copilot copies are removed as files.

### Restore

```bash
$PY "$R" stop .
$PY "$R" restore . --id GROUP_ID   # the 16-character ID from status
$PY "$R" start .
```

Restore recreates missing copies from the last synchronized versions and re-indexes the Codex copy. It never overwrites a surviving copy. Deleted groups keep their recovery data for 30 days.

## How each agent is handled

| Agent | Reads | Writes | Picker visibility |
| --- | --- | --- | --- |
| Claude Code | `~/.claude/projects/<folder>/*.jsonl` | Appends records and a new `last-prompt` pointer | File scan by Claude Code |
| Codex | `~/.codex/sessions/**/rollout-*.jsonl` | Appends records, with your configured `model_provider` | Relay asks `codex app-server` to read the thread, which indexes it |
| Copilot | `~/.copilot/session-state/<id>/events.jsonl` | Appends events, adds `workspace.yaml` | File scan by Copilot |
| OpenCode 2.x | `opencode.db` (read only) | `opencode session export/import/delete --standalone` | Database |

OpenCode 2.x import refuses an existing ID. To add turns, Relay deletes the OpenCode copy and imports the longer version, and re-imports the old one if that fails. `--standalone` keeps Relay away from your OpenCode background service.

## Privacy and limitations

- Only user and assistant text is copied. Tool calls, reasoning, attachments and layout are not. Neighbouring messages from the same role may merge.
- Codex’s injected context messages, such as `<environment_context>`, are never copied.
- Relay never runs commands that appear in a transcript.
- State lives in `~/.local/share/relay-sync`, readable only by you. Its SQLite database is **not encrypted**. It holds message text, IDs and compressed copies of transcripts for recovery, which can include tool output or secrets. Scratch files stay in the same private folder, not in the shared temp folder.
- Relay itself makes no network connections. Destination agents may send resumed content to their providers under their own settings. `codex app-server` may contact OpenAI with your Codex login while it indexes a thread.
- Only sessions in the exact project folder, with a finished reply and 60 seconds of quiet, are eligible. Unsupported formats, edited or compacted histories, and divergent edits pause a group.
- Custom history locations (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `COPILOT_HOME`, `XDG_DATA_HOME`) are not supported.
- Writes are not one atomic transaction across agents. A crash mid-sync can leave some copies behind. The next pass catches them up.

## Testing

```bash
python3.13 -m unittest -v test_relay
```

These tests use temporary folders and synthetic transcripts. The OpenCode test runs the real `opencode` binary in a temporary home when it is installed.

The live agent tests drive the real interactive CLIs through a pseudo-terminal. They run in an isolated home, against `stubmodel.py`, a local model stub, and route any other traffic to a dead proxy. They never read your real histories.

```bash
RELAY_NATIVE=1 python3.13 -m unittest -v test_native
```

`bench.py` measures sync cost on synthetic histories.

The bundled format readers and writers are a subset of [Session Migrate 0.13.0](https://github.com/xhluca/session-migrate) by xhluca. See [its MIT license](session_migrate/LICENSE).

## License

Relay is released under the [MIT License](LICENSE). The bundled Session Migrate code keeps its own MIT license.
