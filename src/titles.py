"""Chat titles: the name each agent shows for a conversation in its history picker."""

import json, uuid
from native import OC, utc

CODEX_INDEX = ".codex/session_index.jsonl"


class CodexNames:
    """Thread names from Codex's index file, reread only when the file changes."""

    def __init__(self, home):
        self.path = home / CODEX_INDEX
        self.key = None
        self.names = {}

    def get(self, sid):
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            return None
        key = (stat.st_ino, stat.st_size, stat.st_mtime)
        if key != self.key:
            self.names = self.load()
            self.key = key
        return self.names.get(sid)

    def load(self):
        names = {}
        for line in self.path.read_text(errors="replace").splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and isinstance(record.get("thread_name"), str):
                names[record.get("id")] = record["thread_name"]
        return names


def current(codex_names, a, sid, stored):
    """The title this copy shows. stored is what the copy's own history file holds."""
    if a == "codex":
        return codex_names.get(sid) or stored
    return stored


def renamed_outside_files(codex_names, members):
    # A Codex rename leaves the rollout untouched, so its file stamp cannot reveal it.
    m = members.get("codex")
    return bool(m) and "title" in m and codex_names.get(m["id"]) not in (None, m["title"])


def agreed(group, seen, index):
    """The title every copy should carry, or None when the group has none yet.

    A copy whose title differs from what it held after the last sync was renamed.
    When several were renamed between passes, the most recently changed copy wins.
    A member with no title key was synced before Relay tracked titles, so its
    first title is a starting point, not a rename.
    """
    members = group["members"]
    renamed = [
        a for a, t in seen.items() if t and "title" in members[a] and t != members[a]["title"]
    ]
    if renamed:
        newest = max(renamed, key=lambda a: index[a].get(members[a]["id"], ("", 0))[1])
        return seen[newest]
    return group.get("title")


def write(st, a, m, title, old):
    """Give one copy a new title. Returns its new raw bytes, or None when the agent cannot take one."""
    if a == "codex":
        return old if st.codex_rename(m["id"], title) else None
    if a == OC:
        if not st.oc2:
            return None
        bundle = json.loads(old)
        bundle["info"]["title"] = title
        st.put(a, m["path"], json.dumps(bundle, ensure_ascii=False).encode(), old)
    else:
        records = _claude_records(m["id"], title) if a == "claude" else [_copilot_record(old, title)]
        data = old + (b"" if old.endswith(b"\n") else b"\n")
        st.put(a, m["path"], data + b"".join(json.dumps(r, ensure_ascii=False).encode() + b"\n" for r in records), old)
    new = st.raw(a, m["path"])
    if st.read(a, m["id"], new)[1] != title:
        raise RuntimeError("title readback mismatch")
    return new


def _claude_records(sid, title):
    # The same pair Claude Code's own /rename appends.
    return [
        dict(type="custom-title", customTitle=title, sessionId=sid),
        dict(type="agent-name", agentName=title, sessionId=sid),
    ]


def _copilot_record(old, title):
    last = json.loads(old.splitlines()[-1])
    return dict(
        type="session.title_changed",
        data=dict(title=title),
        id=str(uuid.uuid4()),
        timestamp=utc(),
        parentId=last["id"],
    )
