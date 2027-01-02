# Relay | Mac preview 0.2

Relay copies finished text conversations among four local terminal agents in one project: Claude Code, Codex, GitHub Copilot CLI and OpenCode. A conversation you start in one agent shows up in the others’ history pickers. You can continue it anywhere, and Relay carries the new turns back to every other copy.

Relay runs on your Mac only. It has no cloud service, needs no API key and downloads nothing. It uses only Python’s standard library and a bundled copy of Session Migrate, which reads and writes each agent’s history format.

**Start with a disposable project.** Relay writes directly into each agent’s local history. Back up your histories before using it for important work.

## Terms used here

| Term | Meaning |
| --- | --- |
| Project folder | The folder you start your agents in. Relay syncs only conversations started in this exact folder. |
| Relay folder | The folder holding Relay’s code, such as `~/Relay`. It is not a project folder. |
| Conversation | One chat with an agent, as it appears in that agent’s history picker. |
| Copy | One agent’s version of a conversation. A conversation synced to all four agents has four copies. |
| Group | All copies of one conversation. `status` lists each group with a 16-character group ID. |
| Pass | One check of every agent’s history. Relay runs a pass every 15 seconds. |
| State folder | Relay’s private data for one project, in `~/.local/share/relay-sync/`. `status` prints its path. |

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

2. Put the Relay folder somewhere, for example `~/Relay`.
3. If you use OpenCode, open it once in the project folder and exit. OpenCode creates its database on first launch, and Relay needs that database to exist.
4. Go to your project folder and run the installer from there. The installer treats the folder you run it from as the project folder.

   ```bash
   cd /path/to/your/project
   sh ~/Relay/scripts/install.sh
   ```

The installer:

- finds a suitable Python, even when `python3` on your PATH is too old;
- detects which agents you have, including the Codex CLI that ships inside ChatGPT.app;
- copies the code to `~/.local/opt/relay-preview`;
- records the conversations that already exist, so Relay leaves them alone;
- registers a per-project LaunchAgent that starts at login.

To sync another project, run the installer again from that project folder. Relay matches the folder exactly, so in a monorepo run it from the folder where you start your agents, not from the repo root.

**Why the code is copied to `~/.local/opt`.** In testing, a LaunchAgent that ran Relay’s code from inside `~/Downloads` stalled before Relay started, most likely at macOS’s privacy check. Running the installed copy avoids that. Project folders inside `~/Downloads` worked fine.

### Upgrade

```bash
cd /path/to/your/project
sh ~/Relay/scripts/install.sh --upgrade
```

An upgrade replaces the installed code and restarts Relay for every project you installed it in. A state folder from 0.1 is converted the first time 0.2 starts.

### Uninstall

```bash
sh ~/Relay/scripts/uninstall.sh          # stop Relay in every project, remove the code, keep state folders
sh ~/Relay/scripts/uninstall.sh --purge  # also delete every state folder, including recovery data
```

Uninstalling does not remove copies Relay already wrote into the agents’ histories.

## Sync every folder

```sh
sh ~/Relay/scripts/install.sh --all
```

This replaces the per-folder jobs with one job. It finds every folder, including subfolders and your home folder, where you use Claude Code, Codex, Copilot CLI or OpenCode. You don’t set up new folders. Folders in the system temp directory are ignored.

- Every installed agent is included. When an agent is added to a folder that is already synced, the synced chats are copied to it, and its own older sessions are left alone.
- To sync only some agents, run `relay.py agents-all claude,opencode`. Run `agents-all all` to include every agent again, or `agents-all` alone to see the current choice. It takes effect without a restart, and needs at least two agents.
- An agent you leave out keeps its copies. Relay doesn’t read or write them, so deleting one there deletes nothing elsewhere. When you add the agent back, its copies catch up. A copy you deleted in the meantime is written again.
- To leave a folder and its subfolders out, run `relay.py ignore-all <folder>`. `unignore-all <folder>` brings it back, and `ignore-all` alone lists the ignored folders.
- Add `orca` to the app list to include the [Orca](https://orca.dev) app, for example `relay.py agents-all claude,opencode,orca`. It needs `claude`. Without `orca` in the list, Relay never reads or contacts Orca. With it:
  - Only the projects you added to Orca sync, including their subfolders and worktrees. Relay follows when you add or remove a project. Other folders are no longer synced; their copies stay, and deleting there affects nothing elsewhere. When a folder that was synced before returns, chats created while it was left out are not copied. If the project list can’t be read, Relay keeps the last one and sends a notification.
  - Each chat is imported into Orca once, from its Claude Code copy, after it has been quiet for ten minutes. Chats Orca already has are skipped. Orca must be running.
  - Orca keeps the messages a chat had when it was imported; later messages don’t appear there. Deleting a chat elsewhere doesn’t remove it from Orca, and deleting it in Orca doesn’t bring it back.
  - Chats in a subfolder of a project sync between the other apps but aren’t imported. Orca’s multi-repository task folders are not included.
- A macOS notification appears when a chat stops syncing or cannot be read. `status-all` lists those chats with the reason, along with chats that are waiting for a reply.
- In a folder Relay has not synced before, only chats created or continued after you turned this on are copied.
- To see every folder, run `python3 ~/.local/opt/relay-preview/relay.py status-all`. Use Python 3.11 or newer.
- Before `restore`, `enable-delete` or `disable-delete`, run `relay.py stop-all`, then `relay.py start-all` afterwards.
- To upgrade, run the `--all` command again.
- To delete a chat everywhere when you delete it in one agent, run `relay.py enable-delete-all`. It takes effect without a restart, and also deletes copies of chats you removed earlier. `disable-delete-all` turns it off. The safeguards under “Deletion propagation” still apply. There is no age limit, so an agent’s own automatic cleanup also counts as a deletion. Claude Code removes chats after 30 days by default; set `cleanupPeriodDays` in `~/.claude/settings.json` to a large number first.

## Everyday use

1. Start a conversation in any agent from the project folder, and wait for at least one reply.
2. Exit the agent, or leave the conversation idle.
3. Once the conversation has had no new messages for 60 seconds, Relay writes a copy into each of the other agents.
4. Open another agent from the same project folder, open its history picker, and choose the conversation.

- **Claude Code:** `claude --resume`
- **Codex:** `codex resume`
- **Copilot:** `copilot --resume`
- **OpenCode:** `opencode session list`, then `opencode --session <id>`

Continue the conversation in any agent. When it goes quiet again, Relay copies the new turns to the other copies.

**Renaming a conversation renames every copy.** Rename it in any agent, for example with `/rename` in Claude Code or Codex, and Relay gives the other copies the same title on its next pass. If two copies are renamed before Relay syncs, the copy changed most recently wins. Conversations Relay synced before title sync existed keep their current titles until you rename one.

**Switch agents only after the last one has synced.** If you add turns to two copies before Relay syncs them, the copies disagree. Relay pauses that group and does not merge it.

**Quit an agent before continuing its conversation elsewhere.** An agent that is still open keeps its own copy in memory, and it won’t see turns Relay adds. Relay also skips any copy whose file another program has open. Codex’s background service keeps a conversation’s file open for up to a few minutes after you quit, so a Codex copy can take that long to update.

## Controls

```bash
R="$HOME/.local/opt/relay-preview/relay.py"
PY=python3.13                  # the Python the installer chose
$PY "$R" status .              # each group, its status, and each agent's ID for its copy
$PY "$R" stop .                # stop Relay for this project
$PY "$R" start .               # start it again
launchctl list | grep local.relay
```

Run these from the project folder, since `.` names the project. Relay writes its log to the file `log` in the project’s state folder.

## Deletion propagation (optional, off by default)

With deletion propagation on, deleting a conversation in one agent deletes its copies in the other agents. Turn it on only after you have tested Relay on a disposable project.

```bash
$PY "$R" stop .
$PY "$R" enable-delete .
$PY "$R" start .
```

To turn it off, run the same three commands with `disable-delete` in place of `enable-delete`.

Relay can see that a copy is gone, but not why. It treats a missing copy as a deletion only when all five conditions hold:

- In one pass, exactly one copy of exactly one conversation is missing. If more copies are missing at once, Relay blocks each group with a missing copy and deletes nothing.
- The copy stays missing for at least two minutes.
- No other copy in the group has changed since the last sync, and no program has one open.
- Fewer than three deletions have been carried to other agents in the last 24 hours.

A blocked group stops syncing until you restore it (see below) or delete its remaining copies yourself.

Relay does **not** treat these as deletions:

- a Codex archive;
- an OpenCode archive;
- an unreadable store, such as a permission error or a locked database;
- a moved, renamed or unmounted project folder.

Renaming a conversation or clearing its context keeps the copy’s file, so neither counts as a deletion.

Relay deletes each agent’s copy the way that agent expects:

- **Codex:** `codex delete --force` when the Codex CLI is available, so Codex’s own index stays in step.
- **OpenCode:** `opencode session delete`.
- **Claude Code and Copilot:** Relay deletes the copy’s file.

### Restore

```bash
$PY "$R" stop .
$PY "$R" restore . --id GROUP_ID   # the group ID from status
$PY "$R" start .
```

Restoring a group rebuilds each missing copy from the version Relay last synced, then asks Codex to re-index its copy. It never overwrites a copy that still exists. Relay keeps the recovery data for a deleted group for 30 days.

## How each agent is handled

| Agent | Reads | Writes | Picker visibility |
| --- | --- | --- | --- |
| Claude Code | `~/.claude/projects/<folder>/*.jsonl` | Appends records and a new `last-prompt` pointer | File scan by Claude Code |
| Codex | `~/.codex/sessions/**/rollout-*.jsonl` | Appends records, with your configured `model_provider`. Sets titles through `codex app-server`, since Codex keeps them in `session_index.jsonl` | Relay asks `codex app-server` to read the copy, which adds it to Codex’s index |
| Copilot | `~/.copilot/session-state/<id>/events.jsonl` | Appends events, adds `workspace.yaml` | File scan by Copilot |
| OpenCode 2.x | `opencode.db` (read only) | `opencode session export/import/delete --standalone` | Database |

OpenCode 2.x won’t import a conversation whose ID already exists. So to add turns or change the title, Relay deletes the OpenCode copy and imports the longer version. If that import fails, Relay re-imports the old copy. The `--standalone` flag makes these commands run without your OpenCode background service.

## Privacy and limitations

- Relay copies only the text you and the agent wrote, plus the conversation’s title. It skips tool calls, reasoning, attachments and formatting. Two messages in a row from the same side may be merged into one.
- Codex’s injected context messages, such as `<environment_context>`, are never copied.
- Relay never runs commands that appear in a transcript.
- Each state folder is readable only by you. Its SQLite database is **not encrypted**. It holds message text, IDs, and compressed copies of each agent’s history files for recovery, and those files can include tool output or secrets. Relay keeps its scratch files in the state folder too, not in the system temp folder.
- Relay itself makes no network connections. When you continue a copy, that agent may send the conversation to its model provider under its own settings. `codex app-server` may contact OpenAI with your Codex login while it indexes a copy.
- Relay syncs a conversation only when it was started in the exact project folder, has at least one finished reply, and has been quiet for 60 seconds. It pauses a group when a copy uses an unsupported format, was edited or compacted in its agent, or disagrees with another copy. A reply that is still running tools is not copied yet. If one was copied early and you continued from that copy, Relay adds the new turns to the finished copy; the early copy keeps the shorter reply.
- Title sync was tested live with Claude Code and Codex. For Copilot and OpenCode it follows the formats in the bundled Session Migrate code and has not been tested against the real agents. OpenCode 1.x copies keep the title they were created with.
- Custom history locations (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `COPILOT_HOME`, `XDG_DATA_HOME`) are not supported.
- Relay updates each agent separately, not all at once. If it crashes partway through a sync, some copies fall behind until the next pass catches them up.

## Testing

```bash
cd ~/Relay
python3.13 -m unittest discover -v -s tests
```

The live agent tests are skipped unless you opt in (see below). The other tests use temporary folders and made-up conversations. When `opencode` is installed, the OpenCode test runs it in a temporary home folder.

The live agent tests run the real agents through a pseudo-terminal. Each agent runs in its own temporary home folder and talks to `tests/stubmodel.py`, a fake local model. Any other network traffic goes to a proxy that answers nothing. The tests never read your real histories.

```bash
RELAY_NATIVE=1 python3.13 -m unittest discover -v -s tests -p test_native.py
```

`tests/bench.py` measures how long a sync takes on made-up histories.

The bundled code in `src/session_migrate/` is a subset of [Session Migrate 0.13.0](https://github.com/xhluca/session-migrate) by xhluca. See [its MIT license](src/session_migrate/LICENSE).

## Repository layout

| Folder | Holds |
| --- | --- |
| `src/` | The code Relay runs: `relay.py` (sync), `native.py` (agent formats), `titles.py` (chat titles), `launchd.py` (background job) and the bundled `session_migrate/` |
| `scripts/` | `install.sh` and `uninstall.sh` |
| `tests/` | The tests, the live agent harness, the stub model and the benchmark |

## License

Relay is released under the [MIT License](LICENSE). The bundled Session Migrate code keeps its own MIT license.
