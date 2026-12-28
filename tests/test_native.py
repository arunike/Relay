"""Live tests against the real agent CLIs, offline, in isolated homes.

Opt in with RELAY_NATIVE=1. A full run takes about an hour, because every
check drives the interactive UI the way a person would. Nothing reads or writes
the real home folder, and model traffic goes to stubmodel.py.
"""

import os, shutil, tempfile, time, unittest
from pathlib import Path

import srcpath  # noqa: F401
from nativeharness import Sandbox, binary
from native import Stores
from relay import Engine, text

AGENTS = ["claude", "codex", "copilot", "opencode"]
LIVE = os.environ.get("RELAY_NATIVE") == "1" and all(binary(a) for a in AGENTS)


@unittest.skipUnless(LIVE, "set RELAY_NATIVE=1 with all four agents installed")
class Native(unittest.TestCase):
    def setUp(self):
        base = os.environ.get("RELAY_NATIVE_DIR") or None
        self.tmp = tempfile.mkdtemp(prefix="relay-native-", dir=base)
        self.s = Sandbox(self.tmp)
        self.s.run([binary("opencode"), "session", "list", "--standalone"])
        self.st = Stores(self.s.home, self.s.project, AGENTS)
        self.e = Engine(self.st, Path(self.tmp) / "state")
        self.e.init(True, quiet=0, grace=0)
        self.k = str(int(time.time() * 1000) % 100000)

    def tearDown(self):
        self.e.close()
        self.s.cleanup()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def settle(self, x, rows, limit=420):
        # Codex's background service can hold a rollout open for a while after exit.
        t0 = time.time()
        while time.time() - t0 < limit:
            self.e.tick()
            if x.get("blocked") or (x["status"] == "synced" and len(x["rows"]) == rows):
                break
            time.sleep(3)
        self.assertEqual((x["status"], len(x["rows"])), ("synced", rows))

    def visible(self, a, m, tag):
        txt = self.s.picker(a, seconds=25)
        return m["id"] in txt if a == "opencode" else tag in txt

    def test_routes_from_each_agent(self):
        """All 12 directed routes: picker, history loaded on resume, continuation."""
        for src in AGENTS:
            with self.subTest(source=src):
                tag = f"RLY-r{src}{self.k}"
                sid = self.s.chat(src, f"Route {tag} 中文 `x` **md**")
                self.e.tick()
                g, x = next((g, x) for g, x in self.e.state["groups"].items()
                            if x["members"][src]["id"] == sid)
                self.assertEqual(x["rows"][0][1], f"Route {tag} 中文 `x` **md**")
                for dst in AGENTS:
                    if dst == src:
                        continue
                    m = x["members"][dst]
                    self.assertTrue(self.visible(dst, m, tag), f"{src}->{dst} not in picker")
                    probe = f"{tag}c{dst}"
                    self.s.chat(dst, f"Next {probe}", sid=m["id"])
                    req = self.s.request_for(probe)
                    self.assertIn(tag, req["text"], f"{src}->{dst} history not loaded")
                    self.assertEqual(len(self.s.sessions(dst)), len({y["members"][dst]["id"] for y in self.e.state["groups"].values()}))

    def test_continuation_chain(self):
        order = ["claude", "codex", "opencode", "copilot", "claude"]
        tags = [f"RLY-h0x{self.k}"]
        self.s.chat(order[0], f"Start {tags[0]}")
        self.e.tick()
        (g, x), = self.e.state["groups"].items()
        for n, a in enumerate(order[1:], 1):
            tag = f"RLY-h{n}x{self.k}"
            self.s.chat(a, f"Hop {tag}", sid=x["members"][a]["id"])
            req = self.s.request_for(tag)
            for t in tags:
                self.assertIn(t, req["text"], f"hop {n} in {a} lost {t}")
            tags.append(tag)
            self.settle(x, 2 * (n + 1))
        for a, m in x["members"].items():
            rows = self.st.parse(a, m["id"], self.st.raw(a, m["path"]))
            self.assertEqual(text(rows), text(x["rows"]), a)
            self.assertEqual([r[1].split()[1] for r in rows if r[0] == "user"], tags, a)
            self.assertEqual(len(self.s.sessions(a)), 1, a)

    def test_deletion_from_each_agent(self):
        for victim in os.environ.get("RELAY_NATIVE_VICTIMS", ",".join(AGENTS)).split(","):
            with self.subTest(victim=victim):
                keep, gone = f"RLY-k{victim}{self.k}", f"RLY-d{victim}{self.k}"
                self.s.chat("claude", f"Unrelated {keep} stays")
                self.e.tick()
                time.sleep(1.5)
                self.s.chat(victim, f"Disposable {gone} goes")
                self.e.tick()
                groups = self.e.state["groups"]
                gd = next(g for g, x in groups.items() if gone in x["rows"][0][1])
                gk = next(g for g, x in groups.items() if keep in x["rows"][0][1])
                x = groups[gd]
                for a, m in x["members"].items():
                    if a != "opencode":
                        for _ in range(80):
                            try:
                                self.st.check_idle(a, m["path"])
                                break
                            except RuntimeError:
                                time.sleep(5)
                vid = x["members"][victim]["id"]
                if victim == "claude":
                    Path(x["members"]["claude"]["path"]).unlink()
                elif victim == "codex":
                    self.s.run([binary("codex"), "delete", "--force", vid], timeout=60)
                elif victim == "opencode":
                    self.s.run([binary("opencode"), "session", "delete", vid, "--standalone"])
                else:
                    done, screen = self.s.drive([binary("copilot"), "--resume"], [
                        (rf"Resume Session.*❯ 1\. Disposable {gone}", b"x"),
                        (rf'Permanently delete session "Disposable {gone}', b"\r")], timeout=60)
                    self.assertEqual(done, 2, screen[-1500:])
                    self.deleted_screen = screen
                for _ in range(60):
                    self.e.tick()
                    if x["status"] == "trash" or x.get("blocked"):
                        break
                    time.sleep(2)
                self.assertEqual(x["status"], "trash", (x["status"], " ".join(getattr(self, "deleted_screen", "").split())[-1500:]))
                for a, m in x["members"].items():
                    self.assertTrue(self.st.absent(a, m["path"]), a)
                    self.assertFalse(self.visible(a, m, gone), a)
                for a, m in groups[gk]["members"].items():
                    self.assertFalse(self.st.absent(a, m["path"]), a)
                self.e.close()
                self.e = Engine(self.st, Path(self.tmp) / "state")
                self.e.tick()
                x = self.e.state["groups"][gd]
                self.assertTrue(all(self.st.absent(a, m["path"]) for a, m in x["members"].items()))
                self.e.restore(gd)
                self.e.tick()
                x = self.e.state["groups"][gd]
                for a, m in x["members"].items():
                    self.assertEqual(text(self.st.parse(a, m["id"], self.st.raw(a, m["path"]))), text(x["rows"]))
                    self.assertTrue(self.visible(a, m, gone), f"restored {a} copy not in picker")
                # The daily cap counts these test deletions too.
                self.e.state["deletions"] = []


if __name__ == "__main__":
    unittest.main()
