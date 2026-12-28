import json, os, time, unittest
from pathlib import Path

import srcpath  # noqa: F401
import titles
from test_relay import Base

NAME = "Quarterly planning notes"


class Titles(Base):
    def title(self, a, m):
        return self.s.read(a, m["id"], self.s.raw(a, m["path"]))[1]

    def rename_in_claude(self, m, name):
        # The records Claude Code's /rename appends.
        old = self.s.raw("claude", m["path"])
        extra = [
            dict(type="custom-title", customTitle=name, sessionId=m["id"]),
            dict(type="agent-name", agentName=name, sessionId=m["id"]),
        ]
        self.s.put("claude", m["path"], old + b"".join(json.dumps(r).encode() + b"\n" for r in extra), old)

    def rename_in_codex(self, m, name):
        index = self.home / titles.CODEX_INDEX
        with index.open("a") as f:
            f.write(json.dumps(dict(id=m["id"], thread_name=name, updated_at="2026-07-01T00:00:00Z")) + "\n")

    def test_claude_rename_reaches_other_copies(self):
        self.start()
        self.send("claude")
        g, x = self.group()
        self.rename_in_claude(x["members"]["claude"], NAME)
        self.e.tick()
        self.assertEqual(self.title("copilot", x["members"]["copilot"]), NAME)
        self.assertEqual(x["title"], NAME)
        self.assertEqual(x["status"], "synced")

    def test_codex_rename_reaches_other_copies(self):
        self.start()
        self.send("claude")
        g, x = self.group()
        self.rename_in_codex(x["members"]["codex"], NAME)
        self.e.tick()
        self.assertEqual(self.title("claude", x["members"]["claude"]), NAME)
        self.assertEqual(self.title("copilot", x["members"]["copilot"]), NAME)

    def test_new_copies_carry_the_source_title(self):
        self.start()
        path = self.send("claude")
        i = Path(path).stem
        self.rename_in_claude(dict(id=i, path=path), NAME)
        g, x = self.group()
        self.assertEqual(self.title("claude", x["members"]["claude"]), NAME)
        self.assertEqual(self.title("copilot", x["members"]["copilot"]), NAME)
        self.verify(x, 2)

    def test_newest_rename_wins(self):
        self.start()
        self.send("claude")
        g, x = self.group()
        m = x["members"]
        self.rename_in_claude(m["claude"], "Older name")
        titles.write(self.s, "copilot", m["copilot"], NAME, self.s.raw("copilot", m["copilot"]["path"]))
        now = time.time()
        os.utime(m["claude"]["path"], (now - 20, now - 20))
        os.utime(m["copilot"]["path"], (now - 10, now - 10))
        self.e.tick()
        self.assertEqual(self.title("claude", m["claude"]), NAME)
        self.assertEqual(x["title"], NAME)

    def test_groups_from_before_title_tracking_are_not_retitled(self):
        self.start()
        self.send("claude")
        g, x = self.group()
        self.rename_in_claude(x["members"]["claude"], NAME)
        for m in x["members"].values():
            m.pop("title", None)
        x.pop("title", None)
        x["status"] = "new"
        self.e.tick()
        self.assertIsNone(self.title("copilot", x["members"]["copilot"]))
        self.assertEqual(x["members"]["claude"]["title"], NAME)
        self.rename_in_claude(x["members"]["claude"], "Renamed after upgrade")
        self.e.tick()
        self.assertEqual(self.title("copilot", x["members"]["copilot"]), "Renamed after upgrade")


if __name__ == "__main__":
    unittest.main()
