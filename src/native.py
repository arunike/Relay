"""Local transcript adapters. Only user and assistant text crosses a client boundary."""

from pathlib import Path
import contextlib, datetime, json, os, re, shutil, sqlite3, subprocess, tempfile, time, uuid
from session_migrate.formats import claude, codex, copilot, opencode
from session_migrate.model import (
    Session,
    Event,
    Role,
    EventKind,
    AgentFormat,
    Provenance,
)

FORMATS = dict(claude=claude, codex=codex, copilot=copilot, opencode=opencode)
READ = dict(
    claude=claude.parse,
    codex=codex.parse,
    copilot=copilot.parse_session,
    opencode=opencode.parse_session,
)
OC = "opencode"
# The ChatGPT desktop app ships the Codex CLI without putting it on PATH.
CODEX_BUNDLED = (
    Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"),
    Path.home() / "Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
)


def utc():
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


# Context Codex inserts as user-role messages, for example on every resume.
# None of it is something the person typed.
CODEX_CONTEXT = re.compile(
    r"\A\s*(?:<(environment_context|user_instructions|turn_aborted|user_shell_command"
    r"|skills_instructions|permissions instructions|collaboration_mode|apps_instructions"
    r"|INSTRUCTIONS)>.*</\1>|# AGENTS\.md instructions for .*)\s*\Z",
    re.S,
)


def visible(s, agent=None):
    rows = []
    for e in s.events:
        if (
            e.kind != EventKind.MESSAGE
            or e.role not in (Role.USER, Role.ASSISTANT)
            or not e.text
        ):
            continue
        if agent == "codex" and e.role == Role.USER and CODEX_CONTEXT.match(e.text):
            continue
        role = e.role.value
        if rows and rows[-1][0] == role:
            rows[-1][1] += "\n" + e.text
        else:
            rows.append([role, e.text, e.timestamp or s.started_at or utc()])
    return rows


def encode(agent, sid, project, rows, title=None, **opts):
    events = tuple(
        Event(EventKind.MESSAGE, Provenance(n), Role(r), t, x)
        for n, (r, x, t) in enumerate(rows)
    )
    s = Session(
        AgentFormat(agent),
        project,
        "",
        sid,
        project,
        rows[0][2],
        None,
        None,
        title,
        events,
        len(events),
    )
    if agent == OC:
        opts.setdefault("title", title or rows[0][1][:70].replace("\n", " "))
    return FORMATS[agent].serialize(s, session_id=sid, cwd=project, **opts)[0]


def new_id(a):
    u = str(uuid.uuid4())
    return opencode.session_id_from_uuid(u) if a == OC else u


def join(a, old, extra):
    if a == OC:
        base = json.loads(old)
        delta = json.loads(extra)
        base["messages"] += delta["messages"]
        base["info"]["time"]["updated"] = delta["info"]["time"]["updated"]
        return json.dumps(base).encode()
    records = list(map(json.loads, extra.splitlines()))
    if a == "claude":
        previous = list(map(json.loads, old.splitlines()))
        records[0]["parentUuid"] = next(
            v["uuid"]
            for v in reversed(previous)
            if v.get("uuid") and v.get("type") in ("assistant", "user", "system")
        )
        # Current Claude Code resumes from the leaf named by the newest
        # last-prompt record, so appended turns are invisible without a new one.
        prompt = next((v for v in reversed(previous) if v.get("type") == "last-prompt"), None)
        if prompt is not None:
            user = [r for r in records if r.get("type") == "user"]
            records.append(dict(
                prompt,
                lastPrompt=_claude_text(user[-1]) if user else prompt.get("lastPrompt", ""),
                leafUuid=records[-1]["uuid"],
            ))
    else:
        records = records[1:]
        if a == "copilot":
            records[0]["parentId"] = json.loads(old.splitlines()[-1])["id"]
        elif (
            json.loads(old.splitlines()[0])["payload"].get("history_mode")
            == "paginated"
        ):
            last = json.loads(old.splitlines()[-1])["ordinal"]
            for n, rec in enumerate(records, 1):
                rec["ordinal"] = last + n
                if rec["type"] != "event_msg":
                    continue
                payload = rec["payload"]
                uid = str(uuid.uuid4())
                if payload["type"] == "user_message":
                    item = dict(
                        type="UserMessage",
                        id=uid,
                        content=[
                            dict(type="text", text=payload["message"], text_elements=[])
                        ],
                    )
                else:
                    item = dict(
                        type="AgentMessage",
                        id="msg_" + uid,
                        phase="final_answer",
                        content=[dict(type="Text", text=payload["message"])],
                    )
                rec["payload"] = dict(type="item_completed", item=item)
    return (
        old
        + (b"" if old.endswith(b"\n") else b"\n")
        + b"".join(json.dumps(x).encode() + b"\n" for x in records)
    )


def _claude_text(record):
    content = record.get("message", {}).get("content")
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict))


class Busy(RuntimeError):
    """Another process has this copy open. Retry later; other copies may proceed."""


def _codex_id(path):
    return Path(path).stem[-36:]


def exclusive(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            os.link(f.name, path)
        finally:
            os.unlink(f.name)


class Stores:
    def __init__(self, home, project, agents):
        self.home = home.resolve()
        self.project = project.resolve(strict=True)
        self.agents = agents
        self.roots = dict(
            claude=self.home / ".claude/projects",
            codex=self.home / ".codex/sessions",
            copilot=self.home / ".copilot/session-state",
            opencode=self.home / ".local/share/opencode",
        )
        self.db = self.roots[OC] / "opencode.db"
        # Transcripts pass through scratch files. Keep them in Relay's private
        # folder instead of the shared system temp directory.
        self.scratch = self.home / ".local/share/relay-sync/tmp"
        self.scratch.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.bin = shutil.which("opencode")
        # RELAY_CODEX_BIN names the Codex CLI explicitly. An empty value turns
        # Codex indexing off, which the unit tests use.
        override = os.environ.get("RELAY_CODEX_BIN")
        self.codex_bin = (override or None) if override is not None else (
            shutil.which("codex") or next((str(c) for c in CODEX_BUNDLED if c.is_file()), None)
        )
        self.cldir = self.roots["claude"] / claude.project_directory_name(self.project)
        self.headers = {}
        self.oc_version = None
        if OC in agents:
            if not self.bin or not self.db.is_file() or self.db.resolve() != self.db:
                raise RuntimeError(
                    "Initialize OpenCode in the project first or omit opencode"
                )
            v = self.cli("--version").decode().strip().split()[-1].lstrip("v")
            if not re.fullmatch(r"[12]\.\d+\.\d+", v):
                raise RuntimeError("Only OpenCode 1.x and 2.x are supported")
            self.oc_version = v

    @property
    def oc2(self):
        return bool(self.oc_version and self.oc_version.startswith("2."))

    @property
    def oc_table(self):
        return "session_v2" if self.oc2 else "session"

    def oc(self, verb, *args):
        # 2.x moved these under "session" and talks to a background service by
        # default. --standalone keeps Relay from starting or reusing that service.
        if self.oc2:
            return self.cli("session", verb, *args, "--standalone")
        return self.cli(*(("session", "delete") if verb == "delete" else (verb,)), *args, "--pure")

    def agent_env(self):
        return dict(
            os.environ,
            HOME=str(self.home),
            PWD=str(self.project),
            CODEX_HOME=str(self.home / ".codex"),
        )

    def codex_index(self, sid):
        # Codex builds its thread index from rollout files once. Files added later
        # stay out of the picker until something reads them through app-server.
        return self.codex_request("thread/read", dict(threadId=sid, includeTurns=False))

    def codex_rename(self, sid, title):
        # A Codex rename lives in its index and database, never in the rollout.
        return self.codex_request("thread/name/set", dict(threadId=sid, name=title))

    def codex_request(self, method, params):
        """Send one app-server request. False when Codex is unavailable or refuses."""
        if not self.codex_bin:
            return False
        lines = [
            dict(id=0, method="initialize", params=dict(clientInfo=dict(name="relay", version="0.2"))),
            dict(method="initialized"),
            dict(id=1, method=method, params=params),
        ]
        try:
            p = subprocess.Popen(
                [self.codex_bin, "app-server"],
                cwd=self.project,
                env=self.agent_env(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            return False
        try:
            p.stdin.write(b"".join(json.dumps(x).encode() + b"\n" for x in lines))
            p.stdin.flush()
            deadline = time.time() + 30
            while time.time() < deadline:
                line = p.stdout.readline()
                if not line:
                    return False
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("id") == 1:
                    return "result" in msg
            return False
        finally:
            p.kill()
            p.wait()
            p.stdin.close()
            p.stdout.close()

    def codex_delete(self, sid):
        r = subprocess.run(
            [self.codex_bin, "delete", "--force", sid],
            cwd=self.project,
            env=self.agent_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60,
        )
        return r.returncode == 0

    def cli(self, *args):
        env = dict(
            os.environ,
            HOME=str(self.home),
            PWD=str(self.project),
            XDG_DATA_HOME=str(self.home / ".local/share"),
            XDG_CONFIG_HOME=str(self.home / ".config"),
            XDG_CACHE_HOME=str(self.home / ".cache"),
            XDG_STATE_HOME=str(self.home / ".local/state"),
            OPENCODE_DISABLE_AUTOUPDATE="1",
            OPENCODE_DISABLE_MODELS_FETCH="1",
        )
        with tempfile.TemporaryFile(dir=self.scratch) as f:
            subprocess.run(
                [self.bin, *args],
                env=env,
                cwd=self.project,
                stdin=subprocess.DEVNULL,
                stdout=f,
                stderr=subprocess.PIPE,
                timeout=45,
                check=True,
            )
            f.seek(0)
            return f.read()

    def encode(self, a, sid, rows, title=None):
        if a == "copilot" and rows and rows[0][0] == "assistant":
            # The rest of a reply that grew after a sync. Copilot's writer needs a
            # user message first, so encode behind a placeholder and drop it.
            data = encode(a, sid, self.project, [["user", ".", rows[0][2]]] + rows, title)
            lines = data.splitlines(keepends=True)
            first = next(i for i, l in enumerate(lines) if json.loads(l).get("type") == "user.message")
            return b"".join(lines[:first] + lines[first + 1 :])
        return encode(a, sid, self.project, rows, title, **self.writer_options(a))

    def writer_options(self, a):
        if a == OC:
            return {"cli_version": self.oc_version} if self.oc2 else {}
        # A resumed Codex thread talks to the provider recorded in its rollout,
        # so mirrors must carry the user's configured provider, not "openai".
        if a != "codex":
            return {}
        import tomllib
        cfg = self.home / ".codex/config.toml"
        try:
            provider = tomllib.loads(cfg.read_text()).get("model_provider")
        except (OSError, ValueError):
            provider = None
        return {"model_provider": provider} if isinstance(provider, str) and provider else {}

    def query(self, sql, *args):
        with contextlib.closing(
            sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)
        ) as db:
            return db.execute(sql, args).fetchall()

    def scan(self, a):
        if a == OC:
            return {
                i: (i, t / 1000)
                for i, t in self.query(
                    "select id,time_updated from "
                    + self.oc_table
                    + " where directory=? and parent_id is null and time_archived is null",
                    str(self.project),
                )
                if re.fullmatch("ses_[a-zA-Z0-9]+", i)
            }
        root = self.roots[a]
        pats = {
            "claude": "*.jsonl",
            "codex": "*/*/*/rollout-*.jsonl",
            "copilot": "*/events.jsonl",
        }
        result = {}
        for p in (self.cldir if a == "claude" else root).glob(pats[a]):
            try:
                if p.is_symlink() or p.resolve() != p or not p.is_file():
                    continue
                stat = p.stat()
            except OSError:
                continue
            sid = p.parent.name if a == "copilot" else p.stem[-36:]
            if not re.fullmatch("[0-9a-fA-F-]{36}", sid):
                continue
            if a != "claude" and not self.ours(a, p, stat):
                continue
            if sid in result:
                raise RuntimeError("ambiguous ID")
            result[sid] = (str(p), stat.st_mtime)
        return result

    def ours(self, a, p, stat):
        # Codex and Copilot keep every project's sessions in one tree, so each pass
        # would reopen every file in it. The header (cwd, source) never changes,
        # so read it once per file.
        key = (str(p), stat.st_ino)
        if key not in self.headers:
            try:
                with p.open("rb") as f:
                    h = json.loads(f.readline(2097152))
                d = h["payload"] if a == "codex" else h["data"]["context"]
                self.headers[key] = d.get("cwd") == str(self.project) and not (
                    a == "codex" and isinstance(d.get("source"), dict)
                )
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                # An empty or half-written first line is retried next pass.
                return False
        return self.headers[key]

    def stamp(self, a, path):
        """The scan entry this copy will have, or [] when it cannot be known cheaply."""
        if a == OC:
            r = self.query("select time_updated from " + self.oc_table + " where id=?", path)
            return [path, r[0][0] / 1000] if r else []
        try:
            return [path, Path(path).stat().st_mtime]
        except OSError:
            return []

    def target(self, a, sid, rows):
        if a == OC:
            return sid
        if a == "claude":
            return str(self.cldir / (sid + ".jsonl"))
        if a == "codex":
            return str(
                self.roots[a].parent / codex.rollout_relative_path(sid, rows[0][2])
            )
        return str(self.roots[a].parent / copilot.session_relative_path(sid))

    def safe(self, a, path):
        p = Path(path)
        if (
            not p.is_absolute()
            or p.resolve() != p
            or not p.is_relative_to(self.roots[a])
        ):
            raise ValueError("unsafe path")
        return p

    def raw(self, a, path):
        if a == OC:
            return self.oc("export", path)
        return self.safe(a, path).read_bytes()

    def parse(self, a, sid, data):
        return self.read(a, sid, data)[0]

    def read(self, a, sid, data):
        """The visible rows and the title stored in this copy."""
        with tempfile.NamedTemporaryFile(
            suffix=".json" if a == OC else ".jsonl", dir=self.scratch
        ) as f:
            f.write(data)
            f.flush()
            s = READ[a](Path(f.name))
        if s.cwd != self.project or s.session_id != sid:
            raise ValueError("identity mismatch")
        return visible(s, a), s.title

    def unfinished(self, a, data):
        """True while the last reply is still waiting on a tool, so more text is coming."""
        if a == "claude":
            for line in reversed(data.splitlines()):
                if b'"assistant"' not in line:
                    continue
                r = json.loads(line)
                if r.get("type") == "assistant" and not r.get("isSidechain"):
                    return r.get("message", {}).get("stop_reason") == "tool_use"
        elif a == OC:
            for m in reversed(json.loads(data, strict=False)["messages"]):
                info = m.get("info", m)
                if "assistant" in (info.get("role"), m.get("type")):
                    return info.get("finish") == "tool-calls"
        return False

    def absent(self, a, path):
        if a == OC:
            return not self.query("select 1 from " + self.oc_table + " where id=?", path)
        try:
            self.safe(a, path).lstat()
        except FileNotFoundError:
            return True
        return False

    def put(self, a, path, data, old=None):
        if old is None and not self.absent(a, path):
            raise FileExistsError(path)
        if a == OC:
            bundle = json.loads(data)
            if old is None:
                projects = self.query("select id,worktree from project")
                matches = [
                    (len(tree), proj)
                    for proj, tree in projects
                    if proj != "global" and tree and self.project.is_relative_to(tree)
                ]
                if matches:
                    bundle["info"]["projectID"] = max(matches)[1]
            else:
                if self.raw(a, path) != old:
                    raise RuntimeError("concurrent change")
                if self.oc2:
                    return self.oc_replace(path, bundle, old)
                # Import new message IDs only. Never replace old messages.
                bundle["messages"] = bundle["messages"][
                    len(json.loads(old)["messages"]) :
                ]
            self.oc_import(bundle)
            return
        p = self.safe(a, path)
        if old is None:
            exclusive(p, data)
            if a == "copilot":
                side = p.with_name("workspace.yaml")
                if not side.exists() and not side.is_symlink():
                    exclusive(
                        side,
                        copilot.workspace_bytes(
                            session_id=p.parent.name,
                            cwd=self.project,
                            timestamp=json.loads(data.splitlines()[0])["timestamp"],
                        ),
                    )
        else:
            self.check_idle(a, path)
            if not data.startswith(old):
                raise RuntimeError("non-append change")
            fd = os.open(p, os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW)
            with os.fdopen(fd, "a+b") as f:
                f.seek(0)
                if f.read() != old or os.fstat(fd).st_nlink != 1:
                    raise RuntimeError("concurrent change")
                f.write(data[len(old) :])
                f.flush()
                os.fsync(fd)
        if a == "codex":
            self.codex_index(_codex_id(p))

    def oc_import(self, bundle):
        with tempfile.NamedTemporaryFile(suffix=".json", dir=self.scratch) as f:
            f.write(json.dumps(bundle, ensure_ascii=False).encode())
            f.flush()
            # 2.x prints "Session already exists" and still exits 0, so check the text.
            if b"Imported session:" not in self.oc("import", f.name):
                raise RuntimeError("OpenCode rejected import")

    def oc_replace(self, sid, bundle, old):
        # 2.x import refuses an existing ID, so appending means delete then import.
        # The previous export is re-imported if the new one fails.
        if self.query("select 1 from session_v2 where parent_id=?", sid):
            raise RuntimeError("OpenCode session has children")
        self.oc("delete", sid)
        try:
            self.oc_import(bundle)
        except Exception:
            if self.absent(OC, sid):
                self.oc_import(json.loads(old))
            raise

    def claude_open(self, sid):
        # Claude Code closes the transcript between writes, so lsof misses an open
        # window. It does record each running session in sessions/<pid>.json, and
        # writing under a live window makes its next reply fork the history.
        for f in (self.home / ".claude/sessions").glob("*.json"):
            try:
                info = json.loads(f.read_text())
                if info.get("sessionId") == sid:
                    os.kill(int(info["pid"]), 0)
                    return True
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return False

    def check_idle(self, a, path):
        # Best effort only. A terminal can keep a session in memory after closing the file.
        if a == "claude" and self.claude_open(Path(path).stem):
            raise Busy("Claude Code has this session open")
        if a != OC and Path("/usr/sbin/lsof").is_file():
            r = subprocess.run(
                ["/usr/sbin/lsof", "-nP", "-t", "--", str(self.safe(a, path))],
                capture_output=True,
                timeout=8,
            )
            if r.stdout or r.returncode != 1 or r.stderr:
                raise Busy("file possibly busy")

    def remove(self, a, path, old):
        self.check_idle(a, path)
        if self.raw(a, path) != old:
            raise RuntimeError("changed during deletion")
        if a == OC:
            if self.query("select 1 from " + self.oc_table + " where parent_id=?", path):
                raise RuntimeError("OpenCode session has children")
            self.oc("delete", path)
        else:
            p = self.safe(a, path)
            if p.stat().st_nlink != 1:
                raise RuntimeError("linked file")
            # Codex's own delete also drops its index row, so the picker stays consistent.
            if not (a == "codex" and self.codex_bin and self.codex_delete(_codex_id(p))):
                p.unlink()
        if not self.absent(a, path):
            raise RuntimeError("delete not verified")
