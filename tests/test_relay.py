import json, os, unittest, tempfile, shutil, time
from pathlib import Path

os.environ.setdefault("RELAY_CODEX_BIN", "")
import srcpath  # noqa: F401
from relay import Engine, text
from native import Stores, FORMATS, OC, new_id, utc, join, encode


def turn(question="Hello"):
    return [["user", question, utc()], ["assistant", "Reply ✓", utc()]]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name).resolve()
        self.project = self.home / "Example Project"
        self.project.mkdir()
        self.agents = ["claude", "codex", "copilot"]
        self.s = Stores(self.home, self.project, self.agents)

    def start(self, deletes=True):
        self.e = Engine(self.s, self.home / "state")
        self.e.init(deletes, quiet=0, grace=0)

    def tearDown(self):
        if hasattr(self, "e"):
            self.e.close()
        self.tmp.cleanup()

    def send(self, a, question="Hello"):
        i = new_id(a)
        rows = turn(question)
        path = self.s.target(a, i, rows)
        self.s.put(a, path, self.s.encode(a, i, rows))
        return path

    def reply(self, a, x, question):
        m = x["members"][a]
        p = m["path"]
        old = self.s.raw(a, p)
        data = join(a, old, self.s.encode(a, m["id"], turn(question)))
        self.s.put(a, p, data, old)

    def group(self):
        self.e.tick()
        self.assertEqual(len(self.e.state["groups"]), 1)
        return next(iter(self.e.state["groups"].items()))

    def verify(self, x, n):
        self.assertEqual(x["status"], "synced")
        for a, m in x["members"].items():
            self.assertEqual(len(self.s.scan(a)), 1)
            rows = self.s.parse(a, m["id"], self.s.raw(a, m["path"]))
            self.assertEqual(len(rows), n)
            self.assertEqual(text(rows), text(x["rows"]))


class Replication(Base):
    def test_roundtrip(self):
        self.start()
        p = self.send("claude")
        g, x = self.group()
        self.verify(x, 2)
        for n, a in enumerate(["copilot", "codex", "claude"]):
            self.reply(a, x, "Another " + a)
            self.e.tick()
            self.verify(x, 4 + n * 2)
        self.e.close()
        self.e = Engine(self.s, self.home / "state")
        g, x = self.group()
        self.verify(x, 8)
        Path(p).unlink()
        self.e.tick()
        self.assertIn("pending", x["status"])
        self.e.tick()
        self.assertEqual(x["status"], "trash")
        self.e.tick()
        self.assertFalse(any(self.s.scan(a) for a in self.agents))
        self.e.restore(g)
        self.e.tick()
        self.verify(x, 8)

    def test_conflict(self):
        self.start()
        self.send("codex")
        g, x = self.group()
        self.reply("copilot", x, "Left")
        self.reply("claude", x, "Right")
        self.e.tick()
        self.assertTrue(x["blocked"])

    def test_default_no_deletes(self):
        self.start(False)
        PathToChat = self.send("copilot")
        g, x = self.group()
        Path(PathToChat).unlink()
        self.e.tick()
        self.e.tick()
        self.assertEqual(len(self.s.scan("codex")), 1)

    def test_mass_delete(self):
        self.start()
        paths = [self.send("claude") for _ in range(2)]
        self.e.tick()
        for p in paths:
            Path(p).unlink()
        self.e.tick()
        self.e.tick()
        self.assertEqual(len(self.s.scan("codex")), 2)
        self.assertTrue(all(x["blocked"] for x in self.e.state["groups"].values()))

    def test_existing(self):
        self.send("claude")
        self.start()
        self.e.tick()
        self.assertEqual(self.e.state["groups"], {})

    @unittest.skipUnless(shutil.which("opencode"), "requires OpenCode 1.x or 2.x")
    def test_real_opencode(self):
        # Creates the database. 2.x has no --pure and needs --standalone instead.
        v = self.s.cli("--version").decode().split()[-1].lstrip("v")
        if v.startswith("2."):
            self.s.cli("session", "list", "--standalone")
        else:
            self.s.cli("session", "list", "--format", "json", "--pure")
        self.agents.append(OC)
        self.s = Stores(self.home, self.project, self.agents)
        self.start()
        self.send(OC)
        g, x = self.group()
        self.verify(x, 2)
        self.reply("codex", x, "new reply")
        self.e.tick()
        self.verify(x, 4)
        self.reply(OC, x, "OC back")
        self.e.tick()
        self.verify(x, 6)
        path = x["members"][OC]["path"]
        self.s.oc("delete", path)
        self.e.tick()
        self.e.tick()
        self.assertEqual(x["status"], "trash")
        self.e.restore(g)
        self.e.tick()
        self.verify(x, 6)
        Path(x["members"]["claude"]["path"]).unlink()
        self.e.tick()
        self.e.tick()
        self.assertEqual(x["status"], "trash")
        self.assertFalse(self.s.scan(OC))

    def test_edit_vs_delete(self):
        self.start()
        p = self.send("claude")
        g, x = self.group()
        Path(p).unlink()
        self.e.tick()
        self.reply("copilot", x, "Keep this work")
        self.e.tick()
        self.assertEqual(x["status"], "edit vs deletion conflict")
        self.assertTrue(self.s.scan("codex"))

    def test_reappears(self):
        self.start()
        p = Path(self.send("codex"))
        g, x = self.group()
        old = p.read_bytes()
        p.unlink()
        self.e.tick()
        p.write_bytes(old)
        self.e.tick()
        self.verify(x, 2)

    def test_another_project(self):
        self.start()
        p = self.home / "other"
        p.mkdir()
        other = Stores(self.home, p, self.agents)
        for a in self.agents:
            sid = new_id(a)
            rows = turn()
            other.put(a, other.target(a, sid, rows), encode(a, sid, p, rows))
        self.e.tick()
        self.assertFalse(self.e.state["groups"])

    def test_expire(self):
        self.start()
        p = self.send("codex")
        g, x = self.group()
        Path(p).unlink()
        self.e.tick()
        self.e.tick()
        x["deleted"] -= 31 * 86400
        self.e.tick()
        self.assertEqual(x["status"], "expired")
        self.assertIsNone(self.e.backup(g, "codex"))
        self.assertEqual(x["rows"], [])

    def test_archive(self):
        self.start()
        p = Path(self.send("codex"))
        g, x = self.group()
        archive = self.home / ".codex/archived_sessions"
        archive.mkdir()
        p.rename(archive / p.name)
        self.e.tick()
        self.e.tick()
        self.assertTrue(self.s.scan("claude"))
        self.assertNotIn("deleted", x)

    def test_pagination(self):
        import json

        self.start()
        sid = new_id("codex")
        rows = turn()
        path = self.s.target("codex", sid, rows)
        head = json.loads(encode("codex", sid, self.project, rows).splitlines()[0])
        head["payload"]["history_mode"] = "paginated"
        head["ordinal"] = 0
        data = join(
            "codex", json.dumps(head).encode(), encode("codex", sid, self.project, rows)
        )
        self.s.put("codex", path, data)
        g, x = self.group()
        self.verify(x, 2)
        self.reply("claude", x, "next")
        self.e.tick()
        self.verify(x, 4)


if __name__ == "__main__":
    unittest.main()


class Regressions(Base):
    """One test per bug fixed in 0.2."""

    def test_codex_resume_context_not_copied(self):
        # Codex inserts <environment_context> as a user message on every resume.
        import json
        self.start()
        p = Path(self.send("codex", "Typed by me"))
        g, x = self.group()
        old = p.read_bytes()
        head = json.loads(old.splitlines()[0])
        ctx = dict(timestamp=utc(), type="response_item", payload=dict(
            type="message", role="user",
            content=[dict(type="input_text", text="<environment_context>\n  <cwd>/x</cwd>\n</environment_context>")]))
        extra = self.s.encode("codex", x["members"]["codex"]["id"], turn("Second question"))
        data = join("codex", old + json.dumps(ctx).encode() + b"\n", extra)
        p.write_bytes(data)
        self.e.tick()
        self.assertEqual([r[1] for r in x["rows"] if r[0] == "user"], ["Typed by me", "Second question"])
        self.verify(x, 4)

    def test_claude_append_moves_last_prompt_leaf(self):
        # Claude Code resumes from the newest last-prompt leaf. Appending without
        # a new one left the copied turns unreadable.
        import json
        self.start()
        p = Path(self.send("claude"))
        g, x = self.group()
        old = p.read_bytes()
        leaf = json.loads(old.splitlines()[-1])["uuid"]
        p.write_bytes(old + json.dumps(dict(type="last-prompt", lastPrompt="Hello",
                                            leafUuid=leaf, sessionId=x["members"]["claude"]["id"])).encode() + b"\n")
        self.e.tick()
        self.reply("copilot", x, "From Copilot")
        self.e.tick()
        self.verify(x, 4)
        last = [json.loads(l) for l in Path(p).read_bytes().splitlines() if b"last-prompt" in l][-1]
        self.assertEqual(last["lastPrompt"], "From Copilot")

    def test_failed_write_does_not_block_as_shortened(self):
        self.start()
        self.send("claude")
        g, x = self.group()
        self.reply("claude", x, "More")
        real = self.s.put
        def flaky(a, *args, **kw):
            if a == "copilot":
                raise RuntimeError("file possibly busy")
            return real(a, *args, **kw)
        self.s.put = flaky
        self.e.tick()
        self.assertTrue(x["status"].startswith("paused"))
        self.s.put = real
        self.e.tick()
        self.assertNotIn("blocked", x)
        self.verify(x, 4)

    def test_codex_mirror_uses_configured_provider(self):
        import json
        (self.home / ".codex").mkdir(exist_ok=True)
        (self.home / ".codex/config.toml").write_text('model_provider = "corp"\n')
        self.start()
        self.send("claude")
        g, x = self.group()
        head = json.loads(Path(x["members"]["codex"]["path"]).read_bytes().splitlines()[0])
        self.assertEqual(head["payload"]["model_provider"], "corp")

    def test_unreadable_store_is_not_a_deletion(self):
        self.start()
        self.send("claude")
        g, x = self.group()
        real = self.s.absent
        def denied(a, path):
            if a == "copilot":
                raise PermissionError(path)
            return real(a, path)
        self.s.absent = denied
        Path(x["members"]["copilot"]["path"]).rename(Path(x["members"]["copilot"]["path"] + ".moved"))
        self.e.tick()
        self.e.tick()
        self.assertNotIn("deleted", x)
        self.assertTrue(self.s.scan("codex"))

    def test_deleting_an_old_chat_still_spreads(self):
        self.start()
        p = self.send("claude")
        g, x = self.group()
        x["members"]["claude"]["stamp"][1] -= 400 * 86400
        Path(p).unlink()
        self.e.tick()
        self.e.tick()
        self.assertEqual(x["status"], "trash")
        self.assertFalse(self.s.scan("codex"))

    def test_daily_deletion_limit(self):
        self.start()
        paths = [self.send("claude", f"Q{i}") for i in range(4)]
        self.e.tick()
        for p in paths:
            Path(p).unlink()
            self.e.tick()
            self.e.tick()
        states = sorted(x["status"] for x in self.e.state["groups"].values())
        self.assertEqual(states.count("trash"), 3)
        self.assertEqual(sum("deletion limit" in s for s in states), 1)

    def test_v01_database_is_migrated(self):
        import json, sqlite3
        self.start()
        self.send("claude")
        self.group()
        groups = self.e.state["groups"]
        self.e.close()
        db = sqlite3.connect(self.home / "state/relay.sqlite")
        meta = json.loads(db.execute("select data from state").fetchone()[0])
        meta["groups"] = groups
        with db:
            db.execute("delete from groups")
            db.execute("replace into state values(1,?)", (json.dumps(meta),))
        db.close()
        self.e = Engine(self.s, self.home / "state")
        self.assertEqual(set(self.e.state["groups"]), set(groups))
        self.e.tick()
        self.verify(next(iter(self.e.state["groups"].values())), 2)

    def test_idle_pass_writes_nothing(self):
        self.start()
        for i in range(5):
            self.send("claude", f"Q{i}")
        self.e.tick()
        self.e.tick()
        before = self.e.db.total_changes
        parses = []
        real = self.s.parse
        self.s.parse = lambda *a: parses.append(a) or real(*a)
        self.e.tick()
        self.assertEqual(self.e.db.total_changes, before)
        self.assertEqual(parses, [])

    def test_scratch_files_stay_private(self):
        self.assertTrue(self.s.scratch.is_relative_to(self.home))
        self.assertEqual(self.s.scratch.stat().st_mode & 0o077, 0)

    def test_watch_survives_errors(self):
        import relay
        self.start()
        calls = []
        def boom():
            calls.append(1)
            raise RuntimeError("project offline")
        self.e.tick = boom
        real = relay.time.sleep
        def stop(_):
            if len(calls) >= 2:
                raise KeyboardInterrupt
        relay.time.sleep = stop
        try:
            with self.assertRaises(KeyboardInterrupt):
                relay.watch(self.e)
        finally:
            relay.time.sleep = real
        self.assertEqual(len(calls), 2)

    def test_reply_that_grows_after_a_sync_keeps_syncing(self):
        # A long tool call can leave a transcript quiet for over a minute mid-turn,
        # so Relay syncs a half-finished reply. When the agent then writes more of
        # that reply, the merged last row grows instead of new rows appearing.
        self.start()
        p = self.send("claude", "Long task")
        g, x = self.group()
        self.verify(x, 2)
        m = x["members"]["claude"]
        old = self.s.raw("claude", p)
        more = [["assistant", "Rest of the same reply", utc()]]
        self.s.put("claude", p, join("claude", old, self.s.encode("claude", m["id"], more)), old)
        self.e.tick()
        self.assertEqual(x["rows"][1][1], "Reply ✓\nRest of the same reply")
        self.verify(x, 2)
        self.reply("claude", x, "Next question")
        self.e.tick()
        self.verify(x, 4)


    def test_replies_after_a_stale_leaf_marker_are_read(self):
        # Claude Code can write the last-prompt leaf before the reply it belongs to.
        self.start()
        p = self.send("claude")
        first = [json.loads(l) for l in Path(p).read_bytes().splitlines()]
        sid = Path(p).stem
        asked, answered = self.s.encode("claude", sid, turn("Next")), None
        old = Path(p).read_bytes()
        lines = join("claude", old, asked)[len(old):].splitlines()
        records = [json.loads(l) for l in lines]
        records = [r for r in records if r.get("type") in ("user", "assistant")]
        question, answered = records[-2], records[-1]
        marker = dict(type="last-prompt", leafUuid=question["uuid"], sessionId=sid)
        with open(p, "ab") as f:
            for r in (question, marker, answered):
                f.write(json.dumps(r).encode() + b"\n")
        rows = self.s.parse("claude", sid, Path(p).read_bytes())
        self.assertEqual([r[0] for r in rows], ["user", "assistant"] * 2)


    def test_half_copied_reply_does_not_split_the_group(self):
        # A reply is copied early, finishes in its own agent, and the other side
        # has meanwhile continued from the shorter copy.
        self.start()
        self.send("claude")
        g, x = self.group()
        for first, other in (("claude", "codex"), ("codex", "claude")):
            with self.subTest(grown=first):
                n = len(x["rows"])
                self.grow(first, x, "the rest of the reply")
                self.reply(other, x, "Continued in " + other)
                self.e.tick()
                self.assertEqual(x["status"], "synced")
                self.assertEqual(len(x["rows"]), n + 2)
                self.assertIn("the rest of the reply", x["rows"][n - 1][1])
                # Later turns keep flowing both ways despite the shorter copy.
                for k, a in enumerate((other, first)):
                    self.reply(a, x, "Later " + a)
                    self.e.tick()
                    self.assertEqual(x["status"], "synced")
                    self.assertEqual(len(x["rows"]), n + 4 + 2 * k)
                    for b, m in x["members"].items():
                        rows = self.s.parse(b, m["id"], self.s.raw(b, m["path"]))
                        self.assertEqual(len(rows), len(x["rows"]))

    def test_reply_still_running_tools_is_not_copied(self):
        self.start()
        p = Path(self.send("claude"))
        records = [json.loads(l) for l in p.read_bytes().splitlines()]
        last = [r for r in records if r.get("type") == "assistant"][-1]
        last["message"]["stop_reason"] = "tool_use"
        p.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in records))
        self.e.tick()
        self.assertEqual(self.e.state["groups"], {})
        last["message"]["stop_reason"] = "end_turn"
        p.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in records))
        os.utime(p, (time.time() - 5, time.time() - 5))
        self.verify(self.group()[1], 2)

    def grow(self, a, x, more):
        m = x["members"][a]
        old = self.s.raw(a, m["path"])
        extra = self.s.encode(a, m["id"], turn("x") )
        data = join(a, old, extra)
        added = [json.loads(l) for l in data[len(old):].splitlines()]
        kept = []
        for r in added:
            blob = json.dumps(r)
            if a == "claude" and r.get("type") == "assistant":
                r["parentUuid"] = [
                    json.loads(l) for l in old.splitlines() if b'"uuid"' in l
                ][-1]["uuid"]
                kept.append(json.loads(json.dumps(r).replace("Reply \\u2713", more).replace("Reply \u2713", more)))
            elif a == "codex" and "Reply" in blob:
                kept.append(json.loads(blob.replace("Reply \\u2713", more)))
        if a == "claude":
            kept.append(dict(type="last-prompt", leafUuid=kept[-1]["uuid"], sessionId=m["id"]))
        self.s.put(a, m["path"], old + b"".join(json.dumps(r).encode() + b"\n" for r in kept), old)


    def test_copilot_record_types_added_later_do_not_block_reading(self):
        self.start()
        p = Path(self.send("copilot"))
        last = json.loads(p.read_bytes().splitlines()[-1])
        extra = dict(
            last,
            type="session.something_new_from_an_update",
            data=dict(urlsRevoked=[]),
            id="0f8e7d6c-5b4a-4c3d-9e2f-1a0b9c8d7e6f",
            parentId=last["id"],
        )
        p.write_bytes(p.read_bytes() + json.dumps(extra).encode() + b"\n")
        self.assertEqual(len(self.s.parse("copilot", p.parent.name, p.read_bytes())), 2)


    def test_copilot_side_branches_do_not_block_reading(self):
        # Current Copilot records model activity beside the conversation chain.
        self.start()
        p = Path(self.send("copilot"))
        records = [json.loads(l) for l in p.read_bytes().splitlines()]
        side = dict(
            records[1],
            type="model.turn_started",
            data=dict(kind="turn"),
            id="1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d",
            parentId=None,
        )
        records.insert(2, side)
        side["timestamp"] = records[1]["timestamp"]
        write = lambda: p.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in records))
        write()
        self.assertEqual(len(self.s.parse("copilot", p.parent.name, p.read_bytes())), 2)
        records[-1]["parentId"] = "9f9f9f9f-9f9f-4f9f-9f9f-9f9f9f9f9f9f"
        write()
        with self.assertRaises(Exception):
            self.s.parse("copilot", p.parent.name, p.read_bytes())


    def test_copilot_free_form_tool_input_does_not_block_reading(self):
        self.start()
        p = Path(self.send("copilot"))
        records = [json.loads(l) for l in p.read_bytes().splitlines()]
        reply = next(r for r in records if r["type"] == "assistant.message")
        reply["data"]["toolRequests"] = [
            dict(toolCallId="call-1", name="apply_patch", arguments="*** Begin Patch")
        ]
        p.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in records))
        self.assertEqual(len(self.s.parse("copilot", p.parent.name, p.read_bytes())), 2)


class Isolation(Base):
    def test_same_folder_name_in_two_parents(self):
        self.start()
        twin = self.home / "elsewhere" / self.project.name
        twin.mkdir(parents=True)
        other = Stores(self.home, twin, self.agents)
        sid = new_id("codex")
        other.put("codex", other.target("codex", sid, turn()), other.encode("codex", sid, turn()))
        self.e.tick()
        self.assertEqual(self.e.state["groups"], {})

    def test_claude_folder_collision_is_ignored_quietly(self):
        # Claude Code maps /p/a-b and /p/a/b to the same folder name.
        a = self.home / "p" / "a-b"
        b = self.home / "p" / "a" / "b"
        a.mkdir(parents=True)
        b.mkdir(parents=True)
        sa, sb = Stores(self.home, a, self.agents), Stores(self.home, b, self.agents)
        self.assertEqual(sa.cldir, sb.cldir)
        self.s = sa
        self.start()
        sid = new_id("claude")
        sb.put("claude", sb.target("claude", sid, turn()), sb.encode("claude", sid, turn()))
        parses = []
        real = sa.parse
        sa.parse = lambda *x: parses.append(x) or real(*x)
        self.e.tick()
        self.e.tick()
        self.assertEqual(self.e.state["groups"], {})
        self.assertEqual(len(parses), 1)

    def test_moved_project_is_not_a_deletion(self):
        self.start()
        self.send("claude")
        g, x = self.group()
        self.project.rename(self.home / "renamed")
        with self.assertRaises(RuntimeError):
            self.e.tick()
        self.assertNotIn("deleted", x)
        self.assertTrue(all(Path(m["path"]).exists() for a, m in x["members"].items()))

    def test_special_characters_in_path(self):
        weird = self.home / "Ünï cødé 中文 & 'quote' (1) #x"
        weird.mkdir()
        self.project = weird
        self.s = Stores(self.home, weird, self.agents)
        self.start()
        self.send("copilot", "Hello 中文 `code` ```py\nx=1\n```")
        g, x = self.group()
        self.verify(x, 2)
        self.assertEqual(x["rows"][0][1], "Hello 中文 `code` ```py\nx=1\n```")

    def test_malformed_transcript_is_skipped(self):
        self.start()
        p = Path(self.s.target("claude", new_id("claude"), turn()))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b'{"type":"user","message":{"role":"user","content":"x"}\n{broken')
        self.e.tick()
        self.assertEqual(self.e.state["groups"], {})

    def test_truncated_append_pauses_without_writes(self):
        self.start()
        p = Path(self.send("claude"))
        g, x = self.group()
        before = {a: Path(m["path"]).read_bytes() for a, m in x["members"].items() if a != "claude"}
        with p.open("ab") as f:
            f.write(b'{"type":"user","message":{"role":"us')
        self.e.tick()
        self.assertNotEqual(x["status"], "synced")
        after = {a: Path(m["path"]).read_bytes() for a, m in x["members"].items() if a != "claude"}
        self.assertEqual(before, after)

    def test_open_claude_window_defers_writes(self):
        import json, os
        self.start()
        self.send("codex")
        g, x = self.group()
        sessions = self.home / ".claude/sessions"
        sessions.mkdir(parents=True)
        live = sessions / f"{os.getpid()}.json"
        live.write_text(json.dumps(dict(pid=os.getpid(), sessionId=x["members"]["claude"]["id"])))
        (sessions / "999999.json").write_text(json.dumps(dict(pid=999999, sessionId="stale")))
        before = Path(x["members"]["claude"]["path"]).read_bytes()
        self.reply("codex", x, "While Claude is open")
        self.e.tick()
        self.assertIn("open", x["reason"])
        self.assertEqual(Path(x["members"]["claude"]["path"]).read_bytes(), before)
        rows = self.s.parse("copilot", x["members"]["copilot"]["id"], self.s.raw("copilot", x["members"]["copilot"]["path"]))
        self.assertEqual(len(rows), 4)
        live.unlink()
        self.e.tick()
        self.verify(x, 4)

