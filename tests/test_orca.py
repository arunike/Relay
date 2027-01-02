import json, os, sqlite3, time, unittest
from pathlib import Path

os.environ.setdefault("RELAY_CODEX_BIN", "")
import srcpath  # noqa: F401
from auto import Supervisor
from native import Stores, new_id, utc
import orca

AGENTS = ["claude", "codex"]


class FakeOrca:
    """Stands in for the running app: imports a conversation into its records once."""

    def __init__(self, test):
        self.test, self.created, self.refusal, self.running = test, [], None, True

    def __call__(self, home, method, params):
        if not self.running:
            raise OSError("Orca is not running")
        assert method == "agentSession.create", method
        if self.refusal:
            return dict(ok=False, refusal=dict(details=dict(reason=self.refusal)))
        sid = params["resumeFrom"]["providerSessionId"]
        self.created.append((params["worktree"], sid))
        self.test.holds(*self.test.held, sid)
        return dict(ok=True)


class FollowOrca(unittest.TestCase):
    def setUp(self):
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name).resolve()
        self.sent = []
        self.s = Supervisor(
            self.home, AGENTS, since=time.time() - 60, quiet=0, grace=0,
            notify=self.sent.append,
        )
        self.held = []
        self.app = FakeOrca(self)
        self.real_call, orca.call = orca.call, self.app

    def tearDown(self):
        orca.call = self.real_call
        self.s.close()
        self.tmp.cleanup()

    def projects(self, *folders, worktrees=()):
        db = self.home / orca.DATA / "profiles/local-default/profile-state.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(db)
        con.execute("pragma journal_mode=wal")
        with con:
            con.execute("create table if not exists profile_state_documents(domain text primary key, payload text)")
            con.execute("create table if not exists profile_state_document_parts(domain text, part_key text, payload text)")
            repos = [dict(id="r%d" % n, path=str(self.home / f)) for n, f in enumerate(folders)]
            con.execute("replace into profile_state_documents values('repos',?)", (json.dumps(repos),))
            con.execute("delete from profile_state_document_parts")
            for repo, folder in worktrees:
                key = json.dumps([repo + "::" + str(self.home / folder)])
                con.execute("insert into profile_state_document_parts values('worktreeMeta',?,'{}')", (key,))
        con.close()

    def holds(self, *ids):
        """The conversations Orca already has a chat for."""
        self.held = list(ids)
        db = self.home / orca.DATA / "agent-session-domain.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(db)
        with con:
            con.execute("create table if not exists agent_session_records(session_id text, record_json text)")
            con.execute("delete from agent_session_records")
            for i in ids:
                record = dict(providerHandleChain=[dict(handle=dict(kind="claude", sessionId=i))])
                con.execute("insert into agent_session_records values(?,?)", (i, json.dumps(record)))
        con.close()

    def choose(self, *only):
        self.s.choose(list(only) or ["claude", "codex", "orca"])

    def ids(self, project, agent):
        return sorted(Stores(self.home, project, AGENTS).scan(agent))

    def chat(self, folder):
        project = self.home / folder
        project.mkdir(parents=True, exist_ok=True)
        st = Stores(self.home, project, AGENTS)
        sid = new_id("claude")
        rows = [["user", "Hello", utc()], ["assistant", "Reply", utc()]]
        st.put("claude", st.target("claude", sid, rows), st.encode("claude", sid, rows))
        return project

    def copies(self, project):
        st = Stores(self.home, project, AGENTS)
        return [len(st.scan(a)) for a in AGENTS]

    def synced(self):
        return sorted(
            str(p.relative_to(self.home))
            for p, e in self.s.engines.items()
            if e.state["groups"]
        )

    def test_only_listed_projects_their_subfolders_and_worktrees_sync(self):
        self.projects("BC", worktrees=[("r0", "trees/bc-fix"), ("other", "trees/stranger")])
        self.choose()
        for folder in ("BC", "BC/mbc", "trees/bc-fix", "trees/stranger", "elsewhere"):
            self.chat(folder)
        self.s.tick()
        self.assertEqual(self.synced(), ["BC", "BC/mbc", "trees/bc-fix"])

    def test_removed_project_is_set_aside_and_rejoins_without_duplicates(self):
        self.s.set_deletes(True)
        self.projects("BC")
        self.choose()
        project = self.chat("BC")
        self.s.tick()
        self.assertEqual(self.copies(project), [1, 1])
        self.projects()
        self.s.tick()
        self.assertEqual(self.s.engines, {})
        next((self.home / ".claude/projects").glob("*/*.jsonl")).unlink()
        self.s.tick()
        self.s.tick()
        self.assertEqual(self.copies(project), [0, 1])
        self.projects("BC")
        self.s.tick()
        self.s.tick()
        self.assertEqual(self.copies(project), [1, 1])

    def test_chats_created_while_left_out_are_not_copied_on_return(self):
        self.projects("BC")
        self.choose()
        project = self.chat("BC")
        self.s.tick()
        self.projects()
        self.s.tick()
        self.chat("BC")
        self.projects("BC")
        self.s.tick()
        self.s.tick()
        self.assertEqual(self.copies(project), [2, 1])

    def test_unreadable_list_keeps_the_last_one_and_notifies_once(self):
        self.projects("BC")
        self.choose()
        self.s.tick()
        db = next((self.home / orca.DATA).glob("profiles/*/profile-state.db"))
        for extra in db.parent.glob("profile-state.db-*"):
            extra.unlink()
        db.write_bytes(b"not a database")
        self.chat("BC")
        self.chat("elsewhere")
        self.s.tick()
        self.s.tick()
        self.assertEqual(self.synced(), ["BC"])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Orca", self.sent[0])

    def test_never_read_list_syncs_nothing(self):
        self.s.remember(only=["claude", "codex", "orca"])
        self.chat("BC")
        self.s.tick()
        self.assertEqual(self.synced(), [])


    def test_each_chat_is_opened_in_orca_once_from_its_claude_copy(self):
        self.projects("BC")
        self.choose()
        project = self.chat("BC")
        self.s.orca_idle = 0
        for _ in range(3):
            self.s.tick()
        [sid] = self.ids(project, "claude")
        self.assertEqual(self.app.created, [("path:" + str(project), sid)])

    def test_a_chat_orca_already_holds_is_not_opened_again(self):
        self.projects("BC")
        self.choose()
        project = self.chat("BC")
        self.holds(*self.ids(project, "claude"))
        self.s.orca_idle = 0
        self.s.tick()
        self.assertEqual(self.app.created, [])
        self.holds()
        self.s.tick()
        self.assertEqual(self.app.created, [], "deleted in Orca stays deleted")

    def test_held_under_any_copy_counts(self):
        self.projects("BC")
        self.choose()
        project = self.chat("BC")
        self.s.tick()
        self.holds(*self.ids(project, "codex"))
        self.s.orca_idle = 0
        self.s.tick()
        self.assertEqual(self.app.created, [])

    def test_waits_for_a_chat_to_go_quiet(self):
        self.projects("BC")
        self.choose()
        self.chat("BC")
        self.s.tick()
        self.assertEqual(self.app.created, [])

    def test_retries_after_orca_was_closed_or_refused(self):
        self.projects("BC")
        self.choose()
        self.chat("BC")
        self.s.orca_idle = self.s.orca_retry = 0
        self.app.running = False
        self.s.tick()
        self.app.running, self.app.refusal = True, "cliWriterRunning"
        self.s.tick()
        self.app.refusal = None
        self.s.tick()
        self.assertEqual(len(self.app.created), 1)

    def test_chats_in_a_subfolder_sync_but_are_not_opened_in_orca(self):
        self.projects("BC")
        self.choose()
        self.chat("BC/mbc")
        self.s.orca_idle = 0
        self.s.tick()
        self.assertEqual(self.synced(), ["BC/mbc"])
        self.assertEqual(self.app.created, [])

    def test_unlisted_orca_is_neither_read_nor_contacted(self):
        self.projects("BC")
        self.choose("claude", "codex")
        self.chat("BC")
        self.chat("elsewhere")
        self.s.orca_idle = 0
        self.s.tick()
        self.assertEqual(self.synced(), ["BC", "elsewhere"])
        self.assertEqual(self.app.created, [])

    def test_orca_needs_claude_and_an_installed_app(self):
        self.assertRaises(ValueError, self.choose, "codex", "orca")
        self.assertRaises(ValueError, self.choose, "claude", "codex", "orca")
        self.projects("BC")
        self.assertRaises(ValueError, self.choose, "codex", "orca")
        self.choose("claude", "codex", "orca")
        self.assertEqual(self.s.active(), AGENTS)


if __name__ == "__main__":
    unittest.main()
