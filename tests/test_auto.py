import os, unittest, tempfile, time
from pathlib import Path

os.environ.setdefault("RELAY_CODEX_BIN", "")
import srcpath  # noqa: F401
from auto import Supervisor
from native import Stores, join, new_id, utc

AGENTS = ["claude", "codex"]


class Auto(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name).resolve()

    def tearDown(self):
        if hasattr(self, "s"):
            self.s.close()
        self.tmp.cleanup()

    def chat(self, folder, age=0):
        project = self.home / folder
        project.mkdir(parents=True, exist_ok=True)
        st = Stores(self.home, project, AGENTS)
        sid = new_id("claude")
        rows = [["user", "Hello", utc()], ["assistant", "Reply", utc()]]
        path = st.target("claude", sid, rows)
        st.put("claude", path, st.encode("claude", sid, rows))
        then = time.time() - age
        os.utime(path, (then, then))
        return project, sid

    def start(self, since):
        self.s = Supervisor(self.home, AGENTS, since=since, quiet=0, grace=0)

    def synced(self):
        return {
            project: sorted(x["members"]["claude"]["id"] for x in e.state["groups"].values())
            for project, e in self.s.engines.items()
        }

    def test_new_folders_and_subfolders_are_found_without_setup(self):
        self.start(since=time.time() - 60)
        self.s.tick()
        self.assertEqual(self.synced(), {})
        top, a = self.chat("Downloads")
        sub, b = self.chat("Downloads/inner/deeper")
        self.s.tick()
        self.assertEqual(self.synced(), {top: [a], sub: [b]})

    def test_home_folder_is_covered(self):
        self.start(since=time.time() - 60)
        home, a = self.chat(".")
        self.s.tick()
        self.assertEqual(self.synced(), {home: [a]})

    def test_old_chats_stay_put(self):
        _, old = self.chat("quiet", age=3600)
        mixed, stale = self.chat("mixed", age=3600)
        _, new = self.chat("mixed")
        self.start(since=time.time() - 60)
        self.s.tick()
        self.assertEqual(self.synced(), {mixed: [new]})

    def test_registered_folders_resume_and_missing_ones_are_skipped(self):
        self.start(since=time.time() - 60)
        kept, a = self.chat("kept")
        gone, _ = self.chat("gone")
        self.s.tick()
        self.s.close()
        gone.rename(self.home / "moved")
        self.start(since=time.time() + 60)
        self.s.tick()
        self.assertEqual(self.synced(), {kept: [a]})

    def copies(self, project):
        st = Stores(self.home, project, AGENTS)
        return {a: len(st.scan(a)) for a in AGENTS}

    def test_deleting_one_copy_deletes_the_other_once_enabled(self):
        self.start(since=time.time() - 60)
        project, sid = self.chat("work")
        self.s.tick()
        (self.home / ".claude/projects").glob("*/*.jsonl").__next__().unlink()
        self.s.tick()
        self.s.tick()
        self.assertEqual(self.copies(project), {"claude": 0, "codex": 1})
        # Turning it on also applies to folders that are already being watched.
        self.s.set_deletes(True)
        self.s.tick()
        self.s.tick()
        self.assertEqual(self.copies(project), {"claude": 0, "codex": 0})

    def send(self, agent, folder, reply=True, age=0):
        project = self.home / folder
        project.mkdir(parents=True, exist_ok=True)
        st = Stores(self.home, project, ["claude", "codex", "copilot"])
        sid = new_id(agent)
        rows = [["user", "Hello", utc()]] + ([["assistant", "Reply", utc()]] if reply else [])
        path = st.target(agent, sid, rows)
        st.put(agent, path, st.encode(agent, sid, rows))
        then = time.time() - age
        os.utime(path, (then, then))
        return project, sid

    def test_codex_and_copilot_chats_are_discovered(self):
        self.s = Supervisor(self.home, ["claude", "codex", "copilot"], since=time.time() - 60, quiet=0)
        a, _ = self.send("codex", "from-codex")
        b, _ = self.send("copilot", "from-copilot")
        self.s.tick()
        self.assertEqual(sorted(self.s.engines), [a, b])
        for e in self.s.engines.values():
            self.assertEqual([x["status"] for x in e.state["groups"].values()], ["synced"])

    def test_adding_agents_copies_synced_chats_but_not_old_sessions(self):
        self.start(since=time.time() - 60)
        project, sid = self.chat("work")
        self.s.tick()
        self.s.close()
        _, old = self.send("copilot", "work", age=30)
        self.s = Supervisor(self.home, ["claude", "codex", "copilot"], since=time.time() - 60, quiet=0)
        self.s.tick()
        self.s.tick()
        e = self.s.engines[project]
        self.assertEqual(e.state["agents"], ["claude", "codex", "copilot"])
        groups = list(e.state["groups"].values())
        self.assertEqual([x["status"] for x in groups], ["synced"])
        self.assertNotEqual(groups[0]["members"]["copilot"]["id"], old)
        self.assertEqual(len(e.st.scan("copilot")), 2)

    def test_skipped_chats_are_listed_with_a_reason_and_notified_once(self):
        sent = []
        self.s = Supervisor(self.home, AGENTS, since=time.time() - 60, quiet=0, notify=sent.append)
        project, broken = self.chat("work")
        path = next((self.home / ".claude/projects").glob("*/*.jsonl"))
        path.write_bytes(path.read_bytes() + b"not json\n")
        _, asked = self.send("claude", "work", reply=False)
        self.send("claude", "work")
        self.s.tick()
        self.s.tick()
        skipped = self.s.engines[project].state["skipped"]
        self.assertEqual(sorted(skipped), sorted(["claude:" + broken, "claude:" + asked]))
        self.assertEqual(skipped["claude:" + asked], "no reply at the end yet")
        self.assertTrue(skipped["claude:" + broken].startswith("error: "))
        self.assertEqual(len(sent), 1)
        self.assertIn("work", sent[0])

    def test_blocked_chat_is_notified_once_even_after_restart(self):
        sent = []
        self.s = Supervisor(self.home, AGENTS, since=time.time() - 60, quiet=0, notify=sent.append)
        project, sid = self.chat("work")
        self.s.tick()
        e = self.s.engines[project]
        x = next(iter(e.state["groups"].values()))
        x.update(status="divergent history", blocked=True)
        e.save()
        self.s.tick()
        self.s.tick()
        self.s.close()
        self.s = Supervisor(self.home, AGENTS, since=time.time() - 60, quiet=0, notify=sent.append)
        self.s.tick()
        self.assertEqual(len(sent), 1)
        self.assertIn("divergent history", sent[0])

    def three(self):
        self.s = Supervisor(self.home, ["claude", "codex", "copilot"], since=time.time() - 60, quiet=0, grace=0)
        project, sid = self.chat("work")
        self.s.tick()
        e = self.s.engines[project]
        return project, e, next(iter(e.state["groups"].values()))

    def turn(self, e, x, agent):
        m = x["members"][agent]
        old = e.st.raw(agent, m["path"])
        rows = [["user", "More", utc()], ["assistant", "Sure", utc()]]
        e.st.put(agent, m["path"], join(agent, old, e.st.encode(agent, m["id"], rows)), old)

    def count(self, e, x, agent):
        m = x["members"].get(agent) or x["parked"][agent]
        return len(e.st.parse(agent, m["id"], e.st.safe(agent, m["path"]).read_bytes()))

    def test_excluded_app_is_left_alone_and_rejoins_without_duplicates(self):
        project, e, x = self.three()
        self.s.set_deletes(True)
        self.s.choose(["claude", "copilot"])
        self.s.tick()
        self.assertEqual(e.state["agents"], ["claude", "copilot"])
        self.turn(e, x, "claude")
        self.s.tick()
        self.assertEqual((self.count(e, x, "copilot"), self.count(e, x, "codex")), (4, 2))
        self.s.choose(None)
        self.s.tick()
        self.s.tick()
        x = next(iter(e.state["groups"].values()))
        self.assertEqual((len(e.state["groups"]), x["status"]), (1, "synced"))
        self.assertEqual(self.count(e, x, "codex"), 4)
        self.assertEqual(len(e.st.scan("codex")), 1)

    def test_deleting_in_an_excluded_app_deletes_nothing_else(self):
        project, e, x = self.three()
        self.s.set_deletes(True)
        self.s.choose(["claude", "copilot"])
        self.s.tick()
        Path(x["parked"]["codex"]["path"]).unlink()
        self.s.tick()
        self.s.tick()
        self.assertEqual(self.copies_of(project), {"claude": 1, "codex": 0, "copilot": 1})
        self.s.choose(None)
        self.s.tick()
        self.s.tick()
        self.assertEqual(self.copies_of(project), {"claude": 1, "codex": 1, "copilot": 1})

    def copies_of(self, project):
        st = Stores(self.home, project, ["claude", "codex", "copilot"])
        return {a: len(st.scan(a)) for a in ["claude", "codex", "copilot"]}

    def test_excluded_app_does_not_add_folders(self):
        self.s = Supervisor(self.home, ["claude", "codex", "copilot"], since=time.time() - 60, quiet=0)
        self.s.choose(["claude", "copilot"])
        self.send("codex", "from-codex")
        self.s.tick()
        self.assertEqual(self.s.engines, {})

    def test_choice_needs_two_installed_apps(self):
        self.start(since=time.time())
        for bad in (["claude"], ["claude", "copilot"]):
            with self.assertRaises(ValueError):
                self.s.choose(bad)

    def test_ignored_folders_and_their_subfolders_are_not_synced(self):
        self.start(since=time.time() - 60)
        self.s.ignore(self.home / ".tool")
        self.chat(".tool/bots/one")
        work, sid = self.chat("work")
        self.s.tick()
        self.assertEqual(self.synced(), {work: [sid]})
        self.s.ignore(self.home / ".tool", False)
        self.s.tick()
        self.assertEqual(len(self.s.engines), 2)


if __name__ == "__main__":
    unittest.main()
