#!/usr/bin/env python3
"""Relay: project-bound transcript replication for terminal coding agents."""

import argparse, fcntl, hashlib, json, os, sqlite3, time, uuid, zlib
from pathlib import Path
from native import FORMATS, OC, Busy, Stores, join, new_id, utc
import titles
from launchd import service, notify

DAY = 86400
DELETES_PER_DAY = 3


def digest(b):
    return hashlib.sha256(b).hexdigest()


def text(rows):
    return [r[:2] for r in rows]


def extension(old, new):
    """Rows that turn a copy holding ``old`` into ``new``, or None if ``new`` doesn't continue it.

    Adjacent same-role messages merge into one row, so a reply that grows after a
    sync (more text after a long tool call) changes the last row instead of
    adding one. That counts as a continuation: the extra text goes in as its own
    message, which the destination merges back into the same row.
    """
    if text(new[: len(old)]) == text(old):
        return new[len(old) :]
    if not old or len(new) < len(old) or text(new[: len(old) - 1]) != text(old[:-1]):
        return None
    (role, before), (now_role, now, stamp) = old[-1][:2], new[len(old) - 1]
    if role != now_role or not now.startswith(before + "\n"):
        return None
    return [[role, now[len(before) + 1 :], stamp]] + new[len(old) :]


def merge(base, a, b):
    """Join a copy whose last reply grew with one that added turns after the old reply.

    This happens when a reply is copied before it finishes and the chat then
    continues from that copy. Returns the joined rows and the side that added
    turns, or None for a real conflict.
    """
    n = len(base)
    for grown, added in ((a, b), (b, a)):
        if (
            n
            and len(grown) == n
            and len(added) > n
            and text(added[:n]) == text(base)
            and extension(base, grown) is not None
        ):
            return grown + added[n:], added
    return None


def filled(rows, member, source):
    """Read a copy as if it held the full text of replies it only has the start of."""
    rows = list(rows)
    for key, short in member.get("gaps", {}).items():
        i = int(key)
        if (
            i < min(len(rows), len(source))
            and digest(rows[i][1].encode()) == short
            and source[i][1].startswith(rows[i][1])
        ):
            rows[i] = source[i]
    return rows


def log(*args):
    print(utc(), *args, flush=True)


def name(a, i):
    return a + ":" + i


def connect(path):
    db = sqlite3.connect(path)
    db.executescript("""
    pragma secure_delete=ON;
    create table if not exists state(id integer primary key, data text);
    create table if not exists groups(g text primary key, data text);
    create table if not exists copies(g text,agent text,data blob,primary key(g,agent));
    """)
    return db


def load(db):
    row = db.execute("select data from state where id=1").fetchone()
    if not row:
        return None
    state = json.loads(row[0])
    old = state.pop("groups", None)
    if old is not None:
        # 0.1 kept every group inside the state row. Move them to their own rows once.
        with db:
            db.executemany(
                "replace into groups values(?,?)",
                [(g, json.dumps(x, ensure_ascii=False)) for g, x in old.items()],
            )
            db.execute("replace into state values(1,?)", (json.dumps(state, ensure_ascii=False),))
    state["groups"] = {
        g: json.loads(d) for g, d in db.execute("select g, data from groups order by rowid")
    }
    return state


class Engine:
    def __init__(self, st, folder):
        self.st = st
        self.dir = folder
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = (folder / "lock").open("a")
        fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.db = connect(folder / "relay.sqlite")
        self.state = load(self.db)
        # Last persisted JSON per group, so a save writes only what changed.
        self.saved = {
            g: json.dumps(x, ensure_ascii=False)
            for g, x in (self.state or {}).get("groups", {}).items()
        }
        self.saved_meta = None
        self.rejected = {}
        self.codex_names = titles.CodexNames(st.home)
        if self.state and (
            self.state["project"] != str(st.project)
            or self.state["agents"] != st.agents
        ):
            raise ValueError("project or agents changed")

    def close(self):
        self.db.close()
        self.lock.close()

    def save(self, g=None):
        """Persist settings plus one group, or every changed group when g is None.

        Each group is its own row. Rewriting the whole state on every change made
        an idle pass quadratic in the number of conversations.
        """
        groups = self.state["groups"]
        meta = json.dumps(
            {k: v for k, v in self.state.items() if k != "groups"}, ensure_ascii=False
        )
        changed = {}
        for k in [g] if g is not None else list(groups):
            payload = json.dumps(groups[k], ensure_ascii=False)
            if self.saved.get(k) != payload:
                changed[k] = payload
        gone = [] if g is not None else [k for k in self.saved if k not in groups]
        if meta == self.saved_meta and not changed and not gone and not self.db.in_transaction:
            return
        with self.db:
            if meta != self.saved_meta:
                self.db.execute("replace into state values(1,?)", (meta,))
            self.db.executemany("replace into groups values(?,?)", changed.items())
            self.db.executemany("delete from groups where g=?", [(k,) for k in gone])
        self.saved_meta = meta
        self.saved.update(changed)
        for k in gone:
            self.saved.pop(k)

    def snapshot(self, g, a, data):
        self.db.execute(
            "replace into copies values(?,?,?)", (g, a, zlib.compress(data))
        )

    def backup(self, g, a):
        r = self.db.execute(
            "select data from copies where g=? and agent=?", (g, a)
        ).fetchone()
        return zlib.decompress(r[0]) if r else None

    def init(self, deletes=False, existing=False, quiet=60, grace=120, since=None):
        if self.state is not None:
            raise ValueError("already configured")
        ignored = (
            []
            if existing
            else [
                name(a, i)
                for a in self.st.agents
                for i, (_, t) in self.st.scan(a).items()
                if since is None or t < since
            ]
        )
        self.state = dict(
            project=str(self.st.project),
            agents=self.st.agents,
            ignored=ignored,
            deletes=deletes,
            quiet=quiet,
            grace=grace,
            groups={},
        )
        if OC in self.st.agents:
            self.state["oc_store"] = self.st.db.stat().st_ino
        self.save()

    def drop_agents(self, st):
        """Stop reading and writing an agent. Its copies stay, set aside for a return."""
        for x in self.state["groups"].values():
            for a in [a for a in x["members"] if a not in st.agents]:
                x.setdefault("parked", {})[a] = x["members"].pop(a)
            x.pop("pending", None)
        self.state["agents"] = st.agents
        self.st = st
        self.save()

    def add_agents(self, st, since):
        """Start syncing more agents. Their existing sessions older than since stay put."""
        added = [a for a in st.agents if a not in self.state["agents"]]
        ignored = [
            name(a, i)
            for a in added
            for i, (_, t) in st.scan(a).items()
            if t < since
        ]
        for x in self.state["groups"].values():
            if x.get("deleted") or not x["rows"]:
                continue
            for a in added:
                m = x.get("parked", {}).pop(a, None)
                # A copy removed while set aside is written afresh. Keeping its
                # old record would read as a deletion and spread to the others.
                if m is None or st.absent(a, m["path"]):
                    i = new_id(a)
                    m = dict(id=i, path=st.target(a, i, x["rows"]), sha=None, title=None)
                # Without a stamp the next pass rereads it and catches it up.
                m.pop("stamp", None)
                x["members"][a] = m
            if not x.get("blocked"):
                x["status"] = "new"
        self.state["ignored"] += ignored
        self.state["agents"] = st.agents
        if OC in added:
            self.state["oc_store"] = st.db.stat().st_ino
        self.st = st
        self.save()

    def discover(self, index, now):
        groups = self.state["groups"]
        known = set(self.state["ignored"])
        skipped = self.state.setdefault("skipped", {})
        for x in groups.values():
            for held in (x["members"], x.get("parked", {})):
                known.update(name(a, m["id"]) for a, m in held.items())
        for a, files in index.items():
            for sid, (p, t) in files.items():
                if name(a, sid) in known or now - t < self.state["quiet"]:
                    continue
                # Sessions that failed or were incomplete are retried only after
                # they change, instead of being reparsed and logged every pass.
                if self.rejected.get(name(a, sid)) == t:
                    continue
                self.rejected[name(a, sid)] = t
                try:
                    data = self.st.raw(a, p)
                    rows = self.st.parse(a, sid, data)
                    reason = self.not_ready(a, rows, data)
                    if reason is not None:
                        if reason:
                            skipped[name(a, sid)] = reason
                        else:
                            skipped.pop(name(a, sid), None)
                        continue
                    g = uuid.uuid4().hex[:16]
                    members = {}
                    for b in self.st.agents:
                        i = sid if a == b else new_id(b)
                        members[b] = dict(
                            id=i,
                            path=p if a == b else self.st.target(b, i, rows),
                            sha=digest(data) if a == b else None,
                            title=None,
                        )
                    self.rejected.pop(name(a, sid), None)
                    skipped.pop(name(a, sid), None)
                    groups[g] = dict(members=members, rows=rows, status="new")
                    self.snapshot(g, a, data)
                    self.save(g)
                    log(g, "detected", a)
                except Exception as e:
                    skipped[name(a, sid)] = "error: " + type(e).__name__ + ": " + str(e)[:160]
                    log("skip", a, sid, type(e).__name__)
        for key in list(skipped):
            a, sid = key.split(":", 1)
            if key in known or sid not in index.get(a, {}):
                del skipped[key]

    def not_ready(self, a, rows, data):
        """Why this chat cannot be synced yet, "" if it holds no chat, None if ready."""
        if not rows:
            return ""
        if rows[0][0] != "user":
            return "does not start with your message"
        if rows[-1][0] != "assistant":
            return "no reply at the end yet"
        if self.st.unfinished(a, data):
            return "reply still running tools"
        return None

    def tick(self):
        now = time.time()
        if (
            OC in self.st.agents
            and self.state.get("oc_store") != self.st.db.stat().st_ino
        ):
            raise RuntimeError("OpenCode database replaced")
        if not self.st.project.is_dir():
            raise RuntimeError("project offline")
        index = {a: self.st.scan(a) for a in self.st.agents}
        self.discover(index, now)
        groups = self.state["groups"]
        missing = {}
        for g, x in groups.items():
            if x.get("deleted"):
                if x["status"] == "trash" and now - x["deleted"] > 30 * DAY:
                    self.db.execute("delete from copies where g=?", (g,))
                    x["rows"] = []
                    x["status"] = "expired"
                continue
            for a, m in x["members"].items():
                try:
                    gone = m["sha"] and m["id"] not in index[a] and self.st.absent(a, m["path"])
                except Exception as e:
                    # A permission error or locked database is not a deletion.
                    x["status"] = "paused: cannot check " + a
                    log(g, x["status"], type(e).__name__)
                    missing.pop(g, None)
                    break
                if gone:
                    missing.setdefault(g, []).append(a)
        for g, x in list(groups.items()):
            if x.get("deleted") or x.get("blocked"):
                continue
            try:
                if g in missing:
                    self.deletion(g, x, missing, now)
                else:
                    x.pop("pending", None)
                    self.reconcile(g, x, index, now)
            except Exception as e:
                reason = str(e)[:200]
                if x.get("reason") != reason:
                    # A busy file can stay busy for minutes. Log it once, not every pass.
                    log(g, "paused:", type(e).__name__, reason)
                x.update(status="paused: " + type(e).__name__, reason=reason)
            else:
                x.pop("reason", None)
        self.save()

    def deletion(self, g, x, missing, now):
        if not self.state["deletes"]:
            x["status"] = "missing, deletion disabled"
            return
        if (
            len(missing) > 1
            or len(missing[g]) > 1
            or any(not m["sha"] for m in x["members"].values())
        ):
            x.update(status="mass or incomplete deletion blocked", blocked=True)
            return
        a = missing[g][0]
        m = x["members"][a]
        recent = [d for d in self.state.get("deletions", []) if now - d < DAY]
        if len(recent) >= DELETES_PER_DAY:
            # Separate cleanups can arrive one per pass and slip past the
            # simultaneous-missing check, so cap how many spread per day.
            x.update(status="deletion limit reached, review then restore or retry", blocked=True)
            return
        parent = self.st.roots[a] if a in ("copilot", OC) else Path(m["path"]).parent
        if not parent.is_dir() or (
            a == "codex"
            and any(
                (self.st.roots[a].parent / "archived_sessions").glob(
                    "*" + m["id"] + "*"
                )
            )
        ):
            x["status"] = "store unavailable or archived"
            return
        if a == OC and self.state.get("oc_store") != self.st.db.stat().st_ino:
            x["status"] = "database changed"
            return
        first = "pending" not in x
        pending = x.setdefault("pending", [a, now])
        x["status"] = "pending deletion from " + a
        if pending[0] != a:
            x.update(status="ambiguous deletion", blocked=True)
            return
        if first or now - pending[1] < self.state["grace"]:
            return
        # Check every survivor before retiring any. Commit a recovery point first.
        for b, v in x["members"].items():
            if self.backup(g, b) is None:
                raise RuntimeError("no recovery copy")
            if b == a:
                continue
            if b == OC and self.st.query(
                "select 1 from " + self.st.oc_table + " where parent_id=?", v["path"]
            ):
                x.update(status="child sessions present", blocked=True)
                return
            if b != OC:
                self.st.check_idle(b, v["path"])
            current = self.st.raw(b, v["path"])
            if b != OC and now - Path(v["path"]).stat().st_mtime < self.state["quiet"]:
                return
            if digest(current) != v["sha"]:
                x.update(status="edit vs deletion conflict", blocked=True)
                return
        if not self.st.absent(a, m["path"]):
            return
        if a == "codex" and any(
            (self.st.roots[a].parent / "archived_sessions").rglob("*" + m["id"] + "*")
        ):
            return
        x.update(deleted=now, status="partial retirement", blocked=True)
        self.state["deletions"] = recent + [now]
        self.save(g)
        for b, v in x["members"].items():
            if b != a:
                self.st.remove(b, v["path"], self.backup(g, b))
        x.update(status="trash", blocked=False)
        log(g, "trash")

    def reconcile(self, g, x, index, now):
        members = x["members"]
        # A group without a title key predates title tracking. It needs one full
        # pass even when no file changed, or a rename made before then never spreads.
        if "title" in x and x["status"] == "synced" and all(
            m.get("stamp") == list(index[a].get(m["id"], ("missing",)))
            for a, m in members.items()
        ) and not titles.renamed_outside_files(self.codex_names, members):
            return
        source = x["rows"]
        copies = {}
        seen = {}
        explicit = set()
        for a, m in members.items():
            p = m["path"]
            entry = index[a].get(m["id"])
            if entry:
                if entry[0] != p:
                    raise RuntimeError("session moved")
                if now - entry[1] < self.state["quiet"]:
                    x["status"] = "settling"
                    return
            elif m["sha"]:
                raise RuntimeError("unreadable or archived")
            elif self.st.absent(a, p):
                continue
            raw = self.st.raw(a, p)
            rows, stored = self.st.read(a, m["id"], raw)
            seen[a] = titles.current(self.codex_names, a, m["id"], stored)
            if titles.explicit(self.codex_names, a, m["id"], raw):
                explicit.add(a)
            rows = filled(rows, m, source)
            if not rows or rows[-1][0] != "assistant" or self.st.unfinished(a, raw):
                x["status"] = "waiting for reply"
                return
            if extension(source, rows) is not None:
                source = rows
            elif extension(rows, source) is None:
                base = x["rows"]
                joined = merge(base, source, rows)
                if joined is None:
                    x.update(status="divergent history", blocked=True)
                    log(g, "conflict, no writes")
                    return
                source, added = joined
                for b, (_, held) in [*copies.items(), (a, (raw, rows))]:
                    if text(held) == text(added):
                        short = digest(base[-1][1].encode())
                        members[b].setdefault("gaps", {})[str(len(base) - 1)] = short
                log(g, "joined a half-copied reply")
            elif len(rows) < m.get("rows", 0):
                # Compare with what this copy held after its last write, not with the
                # group: a failed write elsewhere must not look like a lost message.
                x.update(status="shortened history", blocked=True)
                return
            copies[a] = (raw, rows)
        x["rows"] = source
        title = x["title"] = titles.agreed(x, seen, index, explicit)
        self.save(g)
        waiting = []
        for a, m in members.items():
            old, rows = copies.get(a, (None, []))
            rows = filled(rows, m, source)
            delta = extension(rows, source)
            if delta:
                # Only a new copy carries its title in the encoding. An appended
                # delta must stay pure turns, so a rename is written separately.
                data = self.st.encode(a, m["id"], delta, title if old is None else None)
                if old is not None:
                    data = join(a, old, data)
                written = filled(self.st.parse(a, m["id"], data), m, source)
                if text(written) != text(source):
                    raise RuntimeError("lossy conversion")
                try:
                    self.st.put(a, m["path"], data, old)
                except Busy as e:
                    # One open window must not hold back the other copies.
                    waiting.append(a + ": " + str(e))
                    continue
                old = self.st.raw(a, m["path"])
                back, stored = self.st.read(a, m["id"], old)
                if text(filled(back, m, source)) != text(source):
                    raise RuntimeError("readback mismatch")
                seen[a] = titles.current(self.codex_names, a, m["id"], stored)
                log(g, "updated", a)
            if title and seen.get(a) != title:
                try:
                    renamed = titles.write(self.st, a, m, title, old)
                except Busy as e:
                    waiting.append(a + ": " + str(e))
                    continue
                if renamed is not None:
                    old = renamed
                    seen[a] = title
                    log(g, "renamed", a)
            m["title"] = seen.get(a)
            if m["sha"] != digest(old):
                self.snapshot(g, a, old)
                m["sha"] = digest(old)
            m["rows"] = len(source)
            if a in copies and old == copies[a][0]:
                m["stamp"] = list(index[a].get(m["id"], ()))
            else:
                # Stamp what was just written so the next pass need not reparse it.
                m["stamp"] = self.st.stamp(a, m["path"])
            self.save(g)
        if waiting:
            raise Busy("waiting for " + "; ".join(waiting))
        x["status"] = "synced"

    def restore(self, g):
        x = self.state["groups"][g]
        if not x["rows"]:
            raise ValueError("expired")
        if x.get("status") == "synced":
            raise ValueError("already synced")
        for a, m in x["members"].items():
            if not self.st.absent(a, m["path"]):
                continue
            data = self.backup(g, a)
            if data is None:
                continue
            self.st.put(a, m["path"], data)
            raw = self.st.raw(a, m["path"])
            self.snapshot(g, a, raw)
            m["sha"] = digest(raw)
        for k in ("deleted", "pending", "blocked"):
            x.pop(k, None)
        x["status"] = "restored"
        self.save()


def watch(e, interval=15):
    # Under launchd KeepAlive an exception would restart the job every 30 s
    # forever. Log it and back off instead; the cause is usually temporary,
    # such as an unmounted project or OpenCode mid-upgrade.
    last = None
    while True:
        try:
            e.tick()
            last = None
            time.sleep(interval)
        except Exception as ex:
            msg = type(ex).__name__ + ": " + str(ex)[:200]
            if msg != last:
                log("pass failed", msg)
            last = msg
            time.sleep(interval * 4)


def every_folder(action, value=None):
    from auto import Supervisor, installed_agents

    home = Path.home().resolve()
    root = home / ".local/share/relay-sync"
    script = Path(__file__).resolve()
    if action == "start-all":
        return service("start", root / "auto", None, script)
    if action == "stop-all":
        return service("stop", root / "auto", None, script)
    supervisor = Supervisor(home, installed_agents(home), notify=notify)
    if action == "watch-all":
        return supervisor.watch()
    if action.endswith("-delete-all"):
        deletes = action.startswith("enable")
        supervisor.set_deletes(deletes)
        print("Deletion propagation", deletes, "for every folder")
        return
    if action == "agents-all":
        if value:
            try:
                supervisor.choose(None if value == "all" else value.split(","))
            except ValueError as e:
                raise SystemExit(str(e))
        print("Syncing:", ", ".join(supervisor.active() + ["orca"] * supervisor.syncs_orca()))
        roots = supervisor.roots()
        if roots is not None:
            print("Only your Orca projects, their subfolders and worktrees:")
            for root in roots:
                print("   ", root)
        return
    if action.endswith("ignore-all"):
        if value:
            supervisor.ignore(Path(value).expanduser().resolve(), action == "ignore-all")
        print("Ignored folders:", ", ".join(supervisor.settings().get("ignore", [])) or "none")
        return
    for project in sorted(supervisor.registered()):
        state = load(connect(supervisor.folder(project) / "relay.sqlite"))
        print(project, "" if project.is_dir() else "(missing)")
        for x in state["groups"].values():
            print("   ", x["status"], len(x["rows"]), "messages", repr(x.get("title") or ""))
        for key, reason in state.get("skipped", {}).items():
            print("    not synced:", key.replace(":", " "), "-", reason)


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "action",
        choices=[
            "init",
            "watch",
            "once",
            "status",
            "restore",
            "start",
            "stop",
            "enable-delete",
            "disable-delete",
            "watch-all",
            "start-all",
            "stop-all",
            "status-all",
            "enable-delete-all",
            "disable-delete-all",
            "agents-all",
            "ignore-all",
            "unignore-all",
        ],
    )
    p.add_argument("project", type=Path, nargs="?", help="project folder; for agents-all, a comma-separated list or 'all'")
    p.add_argument("--agents", default="claude,codex,copilot,opencode")
    p.add_argument("--id")
    p.add_argument(
        "--existing",
        action="store_true",
        help="include old sessions as independent threads",
    )
    args = p.parse_args()
    if args.action.endswith("-all"):
        return every_folder(args.action, args.project and str(args.project))
    if args.project is None:
        p.error("project is required")
    project = args.project.expanduser().resolve()
    home = Path.home().resolve()
    folder = home / ".local/share/relay-sync" / digest(str(project).encode())[:18]
    db = folder / "relay.sqlite"
    if args.action == "stop":
        return service("stop", folder, project, Path(__file__).resolve())
    if args.action == "init":
        if project in (home, Path("/")) or not project.is_dir():
            raise SystemExit("Choose one specific project directory.")
        agents = args.agents.split(",")
        if (
            len(set(agents)) != len(agents)
            or len(agents) < 2
            or set(agents) - set(FORMATS)
        ):
            raise SystemExit("Choose two or more unique supported agents.")
    else:
        if not db.exists():
            raise SystemExit("Use init for this folder first.")
        con = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)
        try:
            row = con.execute("select data from state where id=1").fetchone()
            if not row:
                raise SystemExit("Incomplete setup. Retry init.")
            state = json.loads(row[0])
            if "groups" not in state:
                state["groups"] = {
                    g: json.loads(d)
                    for g, d in con.execute("select g, data from groups order by rowid")
                }
        finally:
            con.close()
        agents = state["agents"]
        if args.action == "status":
            for key, reason in state.get("skipped", {}).items():
                print("not synced:", key.replace(":", " "), "-", reason)
            print(
                "Project",
                project,
                "\nAgents",
                ", ".join(agents),
                "\nDeletion propagation",
                state["deletes"],
                "\nStorage",
                folder,
            )
            for g, x in state["groups"].items():
                print(
                    g,
                    x["status"],
                    len(x["rows"]),
                    "messages",
                    repr(x.get("title") or ""),
                    " ".join(a + "=" + m["id"] for a, m in x["members"].items()),
                )
            return
        if args.action == "start":
            return service("start", folder, project, Path(__file__).resolve())
    defaults = {
        "CLAUDE_CONFIG_DIR": home / ".claude",
        "CODEX_HOME": home / ".codex",
        "COPILOT_HOME": home / ".copilot",
        "OPENCODE_DB": home / ".local/share/opencode/opencode.db",
    }
    if any(
        os.getenv(k) and Path(os.getenv(k)).resolve() != v for k, v in defaults.items()
    ):
        raise SystemExit(
            "Custom history roots are unsupported. Use a default installation."
        )
    if (
        OC in agents
        and Path(os.getenv("XDG_DATA_HOME", home / ".local/share")).resolve()
        != home / ".local/share"
    ):
        raise SystemExit("Custom XDG data directory is unsupported.")
    try:
        e = Engine(Stores(home, project, agents), folder)
    except BlockingIOError:
        raise SystemExit("Stop the watcher first.")
    try:
        if args.action == "init":
            e.init(existing=args.existing)
            print("Ready. Run watch or start for", project)
        elif args.action == "restore":
            if args.id not in e.state["groups"]:
                raise SystemExit("Use --id with the group ID from status.")
            e.restore(args.id)
        elif args.action.endswith("-delete"):
            if args.action == "enable-delete":
                for x in e.state["groups"].values():
                    if not x.get("deleted") and any(
                        m["sha"] and e.st.absent(a, m["path"])
                        for a, m in x["members"].items()
                    ):
                        raise SystemExit(
                            "Resolve missing sessions before enabling deletion."
                        )
            e.state["deletes"] = args.action == "enable-delete"
            for x in e.state["groups"].values():
                x.pop("pending", None)
            e.save()
            print("Deletion propagation", e.state["deletes"])
        elif args.action == "once":
            e.tick()
        else:
            watch(e)
    finally:
        e.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
