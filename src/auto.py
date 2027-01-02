"""Sync every folder that has chats, without setting each one up."""

import json, os, shutil, sqlite3, time
from pathlib import Path

import orca
from native import CODEX_BUNDLED, OC, Stores
from relay import Engine, digest, load, connect, log

SYSTEM_TEMP = ("/tmp", "/private/tmp", "/private/var/folders", "/var/folders")


# A paused group usually clears by itself, so only report one that stays paused.
PAUSE_PATIENCE = 600

# Orca keeps the messages a chat had when it was imported, so wait until quiet.
ORCA_IDLE = 600


def installed_agents(home):
    present = dict(
        claude=(home / ".claude").is_dir(),
        codex=(home / ".codex/sessions").is_dir()
        and bool(shutil.which("codex") or any(c.is_file() for c in CODEX_BUNDLED)),
        copilot=(home / ".copilot").is_dir() or bool(shutil.which("copilot")),
        opencode=bool(shutil.which("opencode"))
        and (home / ".local/share/opencode/opencode.db").is_file(),
    )
    return [a for a, ok in present.items() if ok]


class Supervisor:
    def __init__(self, home, agents, since=None, quiet=60, grace=120, notify=None):
        self.home = home.resolve()
        self.agents = agents
        self.quiet = quiet
        self.grace = grace
        self.notify = notify
        self.paused_since = {}
        self.aside = set()
        self.orca_failed = False
        self.orca_idle = self.orca_retry = ORCA_IDLE
        self.orca_tried = {}
        self.root = self.home / ".local/share/relay-sync"
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Chats last touched before this are left alone, so turning this on
        # does not copy years of old sessions into the other agents.
        self.marker = self.root / "auto.json"
        if since is None:
            if "since" not in self.settings():
                self.remember(since=time.time())
            since = self.settings()["since"]
        self.since = since
        self.engines = {}
        self.cwds = {}
        self.errors = {}

    def settings(self):
        try:
            return json.loads(self.marker.read_text())
        except FileNotFoundError:
            return {}

    def remember(self, **values):
        new = self.marker.with_suffix(".new")
        new.write_text(json.dumps(dict(self.settings(), **values)))
        new.replace(self.marker)

    def set_deletes(self, deletes):
        # The running watcher holds every folder's lock, so it applies this itself.
        self.remember(deletes=deletes)

    def apply_deletes(self, e):
        deletes = self.settings().get("deletes")
        if deletes is None or e.state["deletes"] == deletes:
            return
        e.state["deletes"] = deletes
        for x in e.state["groups"].values():
            x.pop("pending", None)
        e.save()

    def active(self):
        """The installed agents you chose to sync. Without a choice, all of them."""
        only = self.settings().get("only")
        return [a for a in self.agents if not only or a in only]

    def choose(self, only):
        if only is not None:
            only = list(dict.fromkeys(only))
            known = self.agents + ["orca"] * (self.home / orca.DATA).is_dir()
            missing = [a for a in only if a not in known]
            if missing:
                raise ValueError("Not installed or unknown: " + ", ".join(missing))
            if len([a for a in only if a != "orca"]) < 2:
                raise ValueError("Choose at least two agents besides orca.")
            if "orca" in only and "claude" not in only:
                raise ValueError("orca needs claude: Orca imports the Claude Code copy.")
        self.remember(only=only)

    def ignore(self, folder, ignored=True):
        folders = set(self.settings().get("ignore", []))
        folders.add(str(folder)) if ignored else folders.discard(str(folder))
        self.remember(ignore=sorted(folders))

    def syncs_orca(self):
        """Orca takes part only when you list it."""
        return "orca" in (self.settings().get("only") or [])

    def roots(self):
        """The folders to stay within, or None for every folder."""
        if not self.syncs_orca():
            self.orca_failed = False
            return None
        last = self.settings().get("orca_folders")
        try:
            scratch = self.root / "tmp"
            scratch.mkdir(exist_ok=True, mode=0o700)
            current = sorted(map(str, orca.folders(self.home, scratch)))
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as e:
            # Never fall back to every folder: keep to what was last read.
            self.orca_failed = True
            self.report("orca", e)
            return [Path(p) for p in last or []]
        self.orca_failed = False
        self.errors.pop("orca", None)
        if current != last:
            self.remember(orca_folders=current)
        return [Path(p) for p in current]

    def open_in_orca(self, project, e):
        """Give each synced chat one Orca chat, unless Orca already has it."""
        now = time.time()
        waiting = [
            (g, x)
            for g, x in e.state["groups"].items()
            if not x.get("orca")
            and not x.get("deleted")
            and not x.get("blocked")
            and x["status"] == "synced"
            and x["rows"]
            and "claude" in x["members"]
        ]
        if not waiting:
            return
        scratch = self.root / "tmp"
        scratch.mkdir(exist_ok=True, mode=0o700)
        held = orca.conversations(self.home, scratch)
        for g, x in waiting:
            copies = [*x["members"].values(), *x.get("parked", {}).values()]
            if any(m["id"] in held for m in copies):
                x["orca"] = "held"
                e.save(g)
                continue
            m = x["members"]["claude"]
            try:
                idle = now - Path(m["path"]).stat().st_mtime >= self.orca_idle
            except OSError:
                continue
            if not idle or now - self.orca_tried.get(g, 0) < self.orca_retry:
                continue
            self.orca_tried[g] = now
            try:
                reason = orca.open_chat(self.home, project, m["id"])
            except OSError:
                return  # Orca is not running.
            if reason in (None, "conversationHeldElsewhere"):
                x["orca"] = "held"
                e.save(g)
                log(g, "opened in Orca" if reason is None else "already in Orca")
                self.errors.pop(g, None)
            else:
                self.report(g, ValueError("Orca refused: " + reason))

    def set_aside(self, project):
        """Stop syncing a folder so that later changes in it spread nowhere."""
        if project in self.aside or not (self.folder(project) / "relay.sqlite").exists():
            return
        e = self.engines.pop(project, None) or self.open(project)
        try:
            if e.state["agents"]:
                e.drop_agents(Stores(self.home, project, []))
                log("stopped syncing", project)
            self.aside.add(project)
        finally:
            e.close()

    def apply_agents(self, project, e):
        active = self.active()
        current = e.state["agents"]
        # Only your own choice removes an agent. One that looks uninstalled for
        # a moment, such as during an upgrade, keeps syncing.
        only = self.settings().get("only")
        keep = [a for a in current if not only or a in only]
        if keep != current:
            e.drop_agents(Stores(self.home, project, keep))
            log("removed", ", ".join(a for a in current if a not in keep), "from", project)
        added = [a for a in active if a not in keep]
        if added:
            e.add_agents(Stores(self.home, project, keep + added), time.time())
            log("added", ", ".join(added), "to", project)

    def folder(self, project):
        return self.root / digest(str(project).encode())[:18]

    def registered(self):
        """Folders that already have state, from this or a per-folder install."""
        for db in self.root.glob("*/relay.sqlite"):
            try:
                con = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)
                try:
                    row = con.execute("select data from state where id=1").fetchone()
                finally:
                    con.close()
                if row:
                    yield Path(json.loads(row[0])["project"])
            except (sqlite3.Error, ValueError, KeyError) as e:
                self.report(db.parent, e)

    def recent(self):
        """Folders with a chat touched since this was turned on."""
        stores = dict(
            claude=(".claude/projects", "*/*.jsonl"),
            codex=(".codex/sessions", "*/*/*/rollout-*.jsonl"),
            copilot=(".copilot/session-state", "*/events.jsonl"),
        )
        for agent, (root, pattern) in stores.items():
            if agent not in self.active():
                continue
            for p in (self.home / root).glob(pattern):
                try:
                    if p.stat().st_mtime >= self.since:
                        cwd = self.cwd(agent, p)
                        if cwd:
                            yield Path(cwd)
                except OSError:
                    continue
        db = self.home / ".local/share/opencode/opencode.db"
        if OC in self.active() and db.is_file():
            con = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)
            try:
                tables = {r[0] for r in con.execute("select name from sqlite_master")}
                table = "session_v2" if "session_v2" in tables else "session"
                for (directory,) in con.execute(
                    "select distinct directory from " + table
                    + " where parent_id is null and time_archived is null"
                    + " and time_updated>=?",
                    (self.since * 1000,),
                ):
                    if directory:
                        yield Path(directory)
            finally:
                con.close()

    def cwd(self, agent, path):
        if path not in self.cwds:
            with path.open("rb") as f:
                for line in f:
                    if b'"cwd"' not in line:
                        continue
                    try:
                        record = json.loads(line)
                        if agent == "codex":
                            record = record["payload"]
                            # Subagent rollouts are not conversations you started.
                            if isinstance(record.get("source"), dict):
                                break
                        elif agent == "copilot":
                            record = record["data"]["context"]
                        cwd = record.get("cwd")
                    except (ValueError, KeyError, TypeError, AttributeError):
                        continue
                    if cwd:
                        self.cwds[path] = cwd
                        break
        return self.cwds.get(path)

    def wanted(self, project):
        # Agents run throwaway sessions in system temp folders.
        return (
            project.is_absolute()
            and project != Path("/")
            and project.is_dir()
            and not project.is_relative_to(self.root)
            and not any(project.is_relative_to(p) for p in self.settings().get("ignore", []))
            and not any(
                project.is_relative_to(t) and not self.home.is_relative_to(t)
                for t in SYSTEM_TEMP
            )
        )

    def open(self, project):
        e = Engine(Stores(self.home, project, self.agents_for(project)), self.folder(project))
        if e.state is None:
            e.init(quiet=self.quiet, grace=self.grace, since=self.since)
            log("watching", project)
        return e

    def agents_for(self, project):
        db = self.folder(project) / "relay.sqlite"
        if not db.exists():
            return self.active()
        con = connect(db)
        try:
            state = load(con)
        finally:
            con.close()
        return state["agents"] if state else self.active()

    def problems(self, project, e):
        """(key, text, needs your attention now) for everything that is not syncing."""
        now = time.time()
        for g, x in e.state["groups"].items():
            status = x["status"]
            title = x.get("title") or x["rows"][0][1][:40] if x["rows"] else g
            label = project.name + ": " + title + " (" + status + ")"
            if x.get("blocked"):
                yield g + status, label
            elif status.startswith("paused") and status != "paused: Busy":
                if now - self.paused_since.setdefault(g, now) >= PAUSE_PATIENCE:
                    yield g + "paused", label
                continue
            self.paused_since.pop(g, None)
        for key, reason in e.state.get("skipped", {}).items():
            if reason.startswith("error: "):
                yield key + "error", project.name + ": a chat could not be read"

    def alert(self):
        if not self.notify:
            return
        current = {}
        if self.orca_failed:
            current["orca"] = "Cannot read Orca's project list; using the last one"
        for project, e in self.engines.items():
            current.update(self.problems(project, e))
        told = set(self.settings().get("told", []))
        new = [text for key, text in current.items() if key not in told]
        if new:
            more = "" if len(new) == 1 else " and " + str(len(new) - 1) + " more"
            try:
                self.notify(new[0] + more + ". Run relay.py status-all for details.")
            except Exception as ex:
                self.report("notification", ex)
                return
        if set(current) != told:
            self.remember(told=sorted(current))

    def report(self, key, error):
        message = type(error).__name__ + ": " + str(error)[:200]
        if self.errors.get(key) != message:
            log("failed", key, message)
            self.errors[key] = message

    def tick(self):
        found = set()
        for source in (self.registered, self.recent):
            try:
                found.update(p.resolve() for p in source())
            except (OSError, sqlite3.Error) as e:
                self.report(source.__name__, e)
        roots = self.roots()
        for project in sorted(found):
            # One broken folder must not stop the others.
            try:
                listed = roots is None or any(project.is_relative_to(r) for r in roots)
                if not listed or not self.wanted(project):
                    if project.is_dir():
                        self.set_aside(project)
                    continue
                self.aside.discard(project)
                if project not in self.engines:
                    self.engines[project] = self.open(project)
                self.apply_agents(project, self.engines[project])
                self.apply_deletes(self.engines[project])
                self.engines[project].tick()
                # Orca opens a chat only in a project or worktree folder itself.
                if self.syncs_orca() and project in (roots or []):
                    try:
                        self.open_in_orca(project, self.engines[project])
                    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as e:
                        self.report("orca chats", e)
                self.errors.pop(project, None)
            except BlockingIOError:
                continue
            except Exception as e:
                self.report(project, e)
        for project in [p for p in self.engines if not p.is_dir()]:
            self.engines.pop(project).close()
        self.alert()

    def close(self):
        for e in self.engines.values():
            e.close()
        self.engines = {}

    def watch(self, interval=15):
        while True:
            self.tick()
            time.sleep(interval)
