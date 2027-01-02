"""Sync every folder that has chats, without setting each one up."""

import json, os, shutil, sqlite3, time
from pathlib import Path

from native import CODEX_BUNDLED, OC, Stores
from relay import Engine, digest, load, connect, log

SYSTEM_TEMP = ("/tmp", "/private/tmp", "/private/var/folders", "/var/folders")


# A paused group usually clears by itself, so only report one that stays paused.
PAUSE_PATIENCE = 600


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
            missing = [a for a in only if a not in self.agents]
            if missing:
                raise ValueError("Not installed or unknown: " + ", ".join(missing))
            if len(only) < 2:
                raise ValueError("Choose at least two agents.")
        self.remember(only=only)

    def ignore(self, folder, ignored=True):
        folders = set(self.settings().get("ignore", []))
        folders.add(str(folder)) if ignored else folders.discard(str(folder))
        self.remember(ignore=sorted(folders))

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
        for project in sorted(found):
            if not self.wanted(project):
                if project in self.engines:
                    self.engines.pop(project).close()
                continue
            # One broken folder must not stop the others.
            try:
                if project not in self.engines:
                    self.engines[project] = self.open(project)
                self.apply_agents(project, self.engines[project])
                self.apply_deletes(self.engines[project])
                self.engines[project].tick()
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
