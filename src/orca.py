"""The Orca app: its project folders, and opening chats in it.

Orca's files are only read. Chats are added by asking the running app to import
a conversation, the same call Orca makes when you resume one.
"""

import contextlib, hashlib, json, shutil, socket, sqlite3, tempfile, time, uuid
from pathlib import Path

DATA = "Library/Application Support/orca"


@contextlib.contextmanager
def snapshot(db, scratch):
    # Read a private copy. SQLite cannot open Orca's databases read-only in
    # every state they are left in, and Relay must never write to them.
    with tempfile.TemporaryDirectory(dir=scratch) as tmp:
        for suffix in ("", "-wal"):
            source = db.with_name(db.name + suffix)
            if source.is_file():
                shutil.copyfile(source, Path(tmp) / source.name)
        con = sqlite3.connect(Path(tmp) / db.name)
        try:
            yield con
        finally:
            con.close()


def folders(home, scratch):
    """Every project and worktree path. Raises when the list cannot be read."""
    found = set()
    databases = list((home / DATA).glob("profiles/*/profile-state.db"))
    if not databases:
        raise OSError("Orca has no project list on this Mac")
    for db in databases:
        with snapshot(db, scratch) as con:
            row = con.execute(
                "select payload from profile_state_documents where domain='repos'"
            ).fetchone()
            repos = {r["id"]: r["path"] for r in json.loads(row[0])} if row else None
            if repos is None:
                raise ValueError("unrecognized Orca project list")
            found.update(repos.values())
            # A worktree is recorded as "<project id>::<path>".
            for (key,) in con.execute(
                "select part_key from profile_state_document_parts"
                " where domain='worktreeMeta'"
            ):
                for name in json.loads(key):
                    repo, sep, path = name.partition("::")
                    if sep and repo in repos:
                        found.add(path)
    return {Path(p).resolve() for p in found if p and Path(p).is_absolute()}


def conversations(home, scratch):
    """The ids of the agent conversations Orca already has a chat for."""
    held = set()
    db = home / DATA / "agent-session-domain.db"
    if db.is_file():
        with snapshot(db, scratch) as con:
            for (record,) in con.execute("select record_json from agent_session_records"):
                for link in json.loads(record)["providerHandleChain"]:
                    held.update(v for v in link["handle"].values() if isinstance(v, str))
    return held


def call(home, method, params):
    """One request to the running app. Raises OSError when it is not running."""
    runtime = json.loads((home / DATA / "orca-runtime.json").read_text())
    endpoint = next(t["endpoint"] for t in runtime["transports"] if t["kind"] == "unix")
    request = dict(id=str(uuid.uuid4()), authToken=runtime["authToken"], method=method, params=params)
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(60)
        s.connect(endpoint)
        s.sendall((json.dumps(request) + "\n").encode())
        with s.makefile("rb") as replies:
            for line in replies:
                reply = json.loads(line)
                if "_keepalive" in reply:
                    continue
                if not reply.get("ok"):
                    raise ValueError(str(reply.get("error", {}).get("message"))[:200])
                return reply["result"]
    raise OSError("Orca closed the connection")


def open_chat(home, folder, session_id):
    """Import a Claude Code conversation into Orca. Returns None, or why not."""
    chat = str(uuid.uuid4())
    fields = dict(
        worktree="path:" + str(folder),
        agent="claude",
        resumeFrom=dict(providerSessionId=session_id),
    )
    signed = dict(method="agentSession.create", sessionId=chat, fields=fields)
    canonical = json.dumps(signed, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    envelope = dict(
        sessionId=chat,
        clientOperationId="%d-%s" % (time.time() * 1000, uuid.uuid4().hex),
        expectedRuntimeFence=None,
        payloadFingerprint=hashlib.sha256(canonical.encode()).hexdigest(),
    )
    result = call(home, "agentSession.create", dict(fields, envelope=envelope))
    if result.get("ok"):
        return None
    refusal = result.get("refusal", {})
    return refusal.get("details", {}).get("reason") or refusal.get("code") or "refused"
