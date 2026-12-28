#!/usr/bin/env python3
"""Relay: project-bound transcript replication for terminal coding agents."""

import argparse, fcntl, hashlib, json, os, plistlib, sqlite3, subprocess, sys, time, uuid, zlib
from pathlib import Path
from native import FORMATS, OC, Busy, Stores, join, new_id, utc

DAY = 86400
CLEANUP_AGE = 25 * DAY
DELETES_PER_DAY = 3


def digest(b):
    return hashlib.sha256(b).hexdigest()


def text(rows):
    return [r[:2] for r in rows]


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

    def init(self, deletes=False, existing=False, quiet=60, grace=120):
        if self.state is not None:
            raise ValueError("already configured")
        ignored = (
            []
            if existing
            else [name(a, i) for a in self.st.agents for i in self.st.scan(a)]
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

    def discover(self, index, now):
        groups = self.state["groups"]
        known = set(self.state["ignored"])
        for x in groups.values():
            known.update(name(a, m["id"]) for a, m in x["members"].items())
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
                    if not rows or rows[0][0] != "user" or rows[-1][0] != "assistant":
                        continue
                    g = uuid.uuid4().hex[:16]
                    members = {}
                    for b in self.st.agents:
                        i = sid if a == b else new_id(b)
                        members[b] = dict(
                            id=i,
                            path=p if a == b else self.st.target(b, i, rows),
                            sha=digest(data) if a == b else None,
                        )
                    self.rejected.pop(name(a, sid), None)
                    groups[g] = dict(members=members, rows=rows, status="new")
                    self.snapshot(g, a, data)
                    self.save(g)
                    log(g, "detected", a)
                except Exception as e:
                    log("skip", a, sid, type(e).__name__)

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
        stamp = m.get("stamp") or []
        if len(stamp) == 2 and now - stamp[1] > CLEANUP_AGE:
            # Clients prune old transcripts on their own, for example Claude Code
            # after cleanupPeriodDays (30 by default). Do not spread that.
            x.update(status="old copy missing, possibly automatic cleanup", blocked=True)
            return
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
        if x["status"] == "synced" and all(
            m.get("stamp") == list(index[a].get(m["id"], ("missing",)))
            for a, m in members.items()
        ):
            return
        source = x["rows"]
        copies = {}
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
            rows = self.st.parse(a, m["id"], raw)
            if not rows or rows[-1][0] != "assistant":
                x["status"] = "waiting for reply"
                return
            if text(rows[: len(source)]) == text(source):
                source = rows
            elif text(source[: len(rows)]) != text(rows):
                x.update(status="divergent history", blocked=True)
                log(g, "conflict, no writes")
                return
            elif len(rows) < m.get("rows", 0):
                # Compare with what this copy held after its last write, not with the
                # group: a failed write elsewhere must not look like a lost message.
                x.update(status="shortened history", blocked=True)
                return
            copies[a] = (raw, rows)
        x["rows"] = source
        self.save(g)
        waiting = []
        for a, m in members.items():
            old, rows = copies.get(a, (None, []))
            if len(rows) < len(source):
                data = self.st.encode(a, m["id"], source[len(rows) :])
                if old is not None:
                    data = join(a, old, data)
                if text(self.st.parse(a, m["id"], data)) != text(source):
                    raise RuntimeError("lossy conversion")
                try:
                    self.st.put(a, m["path"], data, old)
                except Busy as e:
                    # One open window must not hold back the other copies.
                    waiting.append(a + ": " + str(e))
                    continue
                old = self.st.raw(a, m["path"])
                if text(self.st.parse(a, m["id"], old)) != text(source):
                    raise RuntimeError("readback mismatch")
                log(g, "updated", a)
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


def service(action, folder, project):
    if sys.platform != "darwin":
        raise SystemExit("Background service requires macOS. Use watch here.")
    label = "local.relay." + folder.name
    plist = Path.home() / "Library/LaunchAgents" / (label + ".plist")
    domain = "gui/" + str(os.getuid())
    if action == "stop":
        # bootout fails when the job is already unloaded; the plist must still go.
        subprocess.run(["launchctl", "bootout", domain + "/" + label], capture_output=True)
        plist.unlink(missing_ok=True)
        return
    plist.parent.mkdir(exist_ok=True, parents=True)
    if plist.exists():
        raise SystemExit("Already configured. Use stop first.")
    data = dict(
        Label=label,
        ProgramArguments=[
            sys.executable,
            str(Path(__file__).resolve()),
            "watch",
            str(project),
        ],
        RunAtLoad=True,
        KeepAlive=True,
        ThrottleInterval=30,
        ProcessType="Background",
        LowPriorityIO=True,
        Nice=10,
        StandardOutPath=str(folder / "log"),
        StandardErrorPath=str(folder / "log"),
        # launchd starts jobs with a minimal environment. HOME pins the job to the
        # histories it was set up for, and PATH lets it find opencode and codex.
        EnvironmentVariables={"PATH": os.environ["PATH"], "HOME": str(Path.home())},
    )
    with plist.open("xb") as f:
        plistlib.dump(data, f)
    try:
        subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True)
    except Exception:
        plist.unlink()
        raise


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
        ],
    )
    p.add_argument("project", type=Path)
    p.add_argument("--agents", default="claude,codex,copilot,opencode")
    p.add_argument("--id")
    p.add_argument(
        "--existing",
        action="store_true",
        help="include old sessions as independent threads",
    )
    args = p.parse_args()
    project = args.project.expanduser().resolve()
    home = Path.home().resolve()
    folder = home / ".local/share/relay-sync" / digest(str(project).encode())[:18]
    db = folder / "relay.sqlite"
    if args.action == "stop":
        return service("stop", folder, project)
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
                    " ".join(a + "=" + m["id"] for a, m in x["members"].items()),
                )
            return
        if args.action == "start":
            return service("start", folder, project)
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
