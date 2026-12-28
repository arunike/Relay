"""Drive the real agent CLIs inside an isolated HOME against stubmodel.

Used by test_native.py and the benchmark script. Never touches the real HOME:
every subprocess gets HOME, the per-agent config roots and XDG roots under the
sandbox, and model traffic goes to the offline stub.
"""

import json, os, pty, re, select, shutil, signal, struct, subprocess, termios, fcntl, time
from pathlib import Path

CODEX_APP = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin"
ANSI = re.compile(rb"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-Za-z]|\x1b[=>78]")


def reap(pid, fd):
    # Close the terminal before waiting. A killed process that still has output
    # queued for an unread pty can hang in exit indefinitely.
    try:
        os.close(fd)
    except OSError:
        pass
    try:
        os.waitpid(pid, 0)
    except OSError:
        pass


def binary(agent):
    name = {"opencode": "opencode"}.get(agent, agent)
    found = shutil.which(name)
    if not found and agent == "codex" and Path(CODEX_APP, "codex").is_file():
        found = str(Path(CODEX_APP, "codex"))
    return found


class Sandbox:
    def __init__(self, root, port=None, project="Proj 中文 & co"):
        self.root = Path(root).resolve()
        self.home = self.root / "home"
        self.project = self.home / project
        self.stub_log = self.root / "stub.log"
        self.root.mkdir(parents=True, exist_ok=True)
        if port is None:
            import stubmodel
            self.server = stubmodel.serve(0, self.stub_log)
            port = self.server.server_address[1]
        self.port = port
        self.project.mkdir(parents=True, exist_ok=True)
        (self.home / ".codex").mkdir(parents=True, exist_ok=True)
        (self.home / ".codex/config.toml").write_text(
            f'model = "gpt-5"\nmodel_provider = "stub"\nopenai_base_url = "http://127.0.0.1:{port}/v1"\n'
            "[model_providers.stub]\n"
            f'name = "stub"\nbase_url = "http://127.0.0.1:{port}/v1"\n'
            'env_key = "STUB_KEY"\nwire_api = "responses"\n'
            "[analytics]\nenabled = false\n"
            f'[projects."{self.project}"]\ntrust_level = "trusted"\n'
        )
        # Skip first-run screens so pickers render straight away.
        claude_cfg = self.home / ".claude"
        claude_cfg.mkdir(parents=True, exist_ok=True)
        cfg = claude_cfg / ".claude.json"
        if not cfg.exists():
            cfg.write_text(json.dumps({
                "hasCompletedOnboarding": True, "lastOnboardingVersion": "9.9.9", "theme": "dark",
                "customApiKeyResponses": {"approved": ["stub-key"], "rejected": []},
                "projects": {str(self.project): {"hasTrustDialogAccepted": True}}}))
        cop = self.home / ".copilot"
        cop.mkdir(parents=True, exist_ok=True)
        (cop / "config.json").write_text(json.dumps({
            "firstLaunchAt": "2026-01-01T00:00:00.000Z", "appTipShown": True,
            "trustedFolders": [str(self.project)]}))
        oc = self.home / ".config/opencode"
        oc.mkdir(parents=True, exist_ok=True)
        (oc / "opencode.json").write_text(json.dumps({
            "model": "stub/stub-model", "autoupdate": False, "share": "disabled",
            "provider": {"stub": {
                "npm": "@ai-sdk/openai-compatible", "name": "stub",
                "options": {"baseURL": f"http://127.0.0.1:{port}/v1", "apiKey": "stub-key"},
                "models": {"stub-model": {"name": "stub-model"}}}}}))

    def env(self):
        h = str(self.home)
        url = f"http://127.0.0.1:{self.port}"
        e = {k: v for k, v in os.environ.items()
             if not k.startswith(("ANTHROPIC_", "OPENAI_", "COPILOT_", "CLAUDE_", "CODEX_", "OPENCODE", "GH_", "GITHUB_"))}
        e.update(
            HOME=h, CLAUDE_CONFIG_DIR=h + "/.claude", CODEX_HOME=h + "/.codex", COPILOT_HOME=h + "/.copilot",
            XDG_DATA_HOME=h + "/.local/share", XDG_CONFIG_HOME=h + "/.config",
            XDG_CACHE_HOME=h + "/.cache", XDG_STATE_HOME=h + "/.local/state",
            ANTHROPIC_BASE_URL=url, ANTHROPIC_API_KEY="stub-key", ANTHROPIC_MODEL="claude-sonnet-4-5",
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", DISABLE_TELEMETRY="1", DISABLE_AUTOUPDATER="1",
            COPILOT_OFFLINE="true", COPILOT_PROVIDER_BASE_URL=url + "/v1",
            COPILOT_PROVIDER_API_KEY="stub-key", COPILOT_MODEL="gpt-4.1",
            OPENCODE_DISABLE_AUTOUPDATE="1", OPENCODE_DISABLE_MODELS_FETCH="1",
            STUB_KEY="stub-key", TERM="xterm-256color", PWD=str(self.project),
            # Any request that escapes the stub hits a dead proxy instead of the internet.
            HTTPS_PROXY="http://127.0.0.1:9", HTTP_PROXY="http://127.0.0.1:9",
            https_proxy="http://127.0.0.1:9", http_proxy="http://127.0.0.1:9",
            ALL_PROXY="http://127.0.0.1:9", NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost",
            OPENAI_BASE_URL=url + "/v1", OPENAI_API_KEY="stub-key",
            PATH=CODEX_APP + ":" + os.environ.get("PATH", ""),
        )
        return e

    def run(self, args, timeout=180):
        return subprocess.run(args, cwd=self.project, env=self.env(), stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=timeout)

    # One non-interactive turn. Returns the native session ID.
    def ask(self, agent, prompt, sid=None):
        b = binary(agent)
        if agent == "claude":
            args = [b, "-p", prompt, "--output-format", "json"] + (["--resume", sid] if sid else [])
            r = self.run(args)
            return json.loads(r.stdout)["session_id"]
        if agent == "codex":
            args = [b, "exec", "--skip-git-repo-check", "--json"]
            args += (["resume", sid, prompt] if sid else [prompt])
            r = self.run(args)
            for line in r.stdout.splitlines():
                ev = json.loads(line)
                if ev.get("type") == "thread.started":
                    return ev["thread_id"]
            if sid and r.returncode == 0:
                return sid
            raise RuntimeError(r.stderr.decode()[-800:])
        if agent == "copilot":
            args = [b, "-p", prompt, "--allow-all-tools"] + (["--resume=" + sid] if sid else [])
            r = self.run(args)
            m = re.search(rb"--resume=([0-9a-f-]{36})", r.stdout + r.stderr)
            if not m:
                raise RuntimeError((r.stdout + r.stderr).decode()[-800:])
            return m.group(1).decode()
        args = [b, "run", "--standalone", prompt] + (["--session", sid] if sid else [])
        before = set(self.opencode_ids())
        r = self.run(args)
        if r.returncode:
            raise RuntimeError(r.stderr.decode()[-800:])
        if sid:
            return sid
        new = set(self.opencode_ids()) - before
        if len(new) != 1:
            raise RuntimeError("could not identify the new OpenCode session")
        return new.pop()

    def opencode_ids(self):
        r = self.run([binary("opencode"), "session", "list", "--standalone"], timeout=60)
        return [l.split("\t")[0] for l in r.stdout.decode().splitlines() if l.startswith("ses_")]

    def requests(self):
        if not self.stub_log.exists():
            return []
        return [json.loads(l) for l in self.stub_log.read_text().splitlines()]

    def request_for(self, tag):
        """The main model request whose last user message carries ``tag``."""
        hits = [r for r in self.requests() if tag in r["last_user"]]
        if not hits:
            return None
        return max(hits, key=lambda r: len(r["text"]))

    def screen(self, args, seconds=12, keys=b""):
        """Run a TUI in a pseudo-terminal and return its visible text."""
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(self.project)
            os.execve(args[0], args, self.env())
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 160, 0, 0))
        out, end, sent = b"", time.time() + seconds, False
        try:
            while time.time() < end:
                r, _, _ = select.select([fd], [], [], 0.2)
                if r:
                    try:
                        chunk = os.read(fd, 65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    out += chunk
                    # Answer cursor-position and device-attribute queries so TUIs keep drawing.
                    if b"\x1b[6n" in chunk:
                        os.write(fd, b"\x1b[1;1R")
                    if b"\x1b[c" in chunk or b"\x1b[0c" in chunk:
                        os.write(fd, b"\x1b[?62;22c")
                if keys and not sent and time.time() > end - seconds / 2:
                    os.write(fd, keys)
                    sent = True
        finally:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            reap(pid, fd)
        return ANSI.sub(b"", out).decode("utf-8", "replace")

    def picker(self, agent, seconds=12):
        b = binary(agent)
        if agent == "opencode":
            return self.run([b, "session", "list", "--standalone"], timeout=60).stdout.decode()
        cmd = {"claude": [b, "--resume"], "codex": [b, "resume"], "copilot": [b, "--resume"]}[agent]
        return self.screen(cmd, seconds)

    def sessions(self, agent):
        """Native session IDs in this project, read straight from each store."""
        h = self.home
        if agent == "claude":
            from session_migrate.formats import claude as c
            d = h / ".claude/projects" / c.project_directory_name(self.project)
            return {p.stem for p in d.glob("*.jsonl")}
        if agent == "codex":
            out = set()
            for p in (h / ".codex/sessions").glob("*/*/*/rollout-*.jsonl"):
                with p.open() as f:
                    meta = json.loads(f.readline())["payload"]
                if meta.get("cwd") == str(self.project):
                    out.add(meta["id"])
            return out
        if agent == "copilot":
            out = set()
            for p in (h / ".copilot/session-state").glob("*/events.jsonl"):
                with p.open() as f:
                    try:
                        ctx = json.loads(f.readline())["data"]["context"]
                    except (ValueError, KeyError):
                        continue
                if ctx.get("cwd") == str(self.project):
                    out.add(p.parent.name)
            return out
        import sqlite3
        db = h / ".local/share/opencode/opencode.db"
        if not db.exists():
            return set()
        con = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)
        try:
            return {r[0] for r in con.execute(
                "select id from session_v2 where directory=? and parent_id is null", (str(self.project),))}
        finally:
            con.close()

    def tui(self, agent, sid=None):
        b = binary(agent)
        if agent == "claude":
            return [b] + (["--resume", sid] if sid else [])
        if agent == "codex":
            return [b] + (["resume", sid] if sid else [])
        if agent == "copilot":
            return [b, "--allow-all-tools"] + (["--resume=" + sid] if sid else [])
        return [b, "--standalone"] + (["--session", sid] if sid else [])

    def chat(self, agent, prompt, sid=None, timeout=90):
        """Type one prompt into the real interactive UI, wait for the stub reply, quit.

        Returns the session ID. The tag in ``prompt`` (RLY-...) is how the
        reply is recognised, because the stub echoes it back.
        """
        tag = next(w for w in prompt.split() if w.startswith("RLY-"))
        before = self.sessions(agent)
        seen = len([r for r in self.requests() if tag in r["last_user"]])
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(self.project)
            args = self.tui(agent, sid)
            os.execve(args[0], args, self.env())
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 160, 0, 0))
        out = b""
        last = time.time()
        start = time.time()

        def pump(wait):
            nonlocal out, last
            end = time.time() + wait
            while time.time() < end:
                r, _, _ = select.select([fd], [], [], 0.1)
                if not r:
                    continue
                try:
                    chunk = os.read(fd, 65536)
                except OSError:
                    return False
                if not chunk:
                    return False
                out += chunk
                last = time.time()
                if b"\x1b[6n" in chunk:
                    os.write(fd, b"\x1b[1;1R")
                if b"\x1b[c" in chunk or b"\x1b[0c" in chunk:
                    os.write(fd, b"\x1b[?62;22c")
            return True

        try:
            # Wait for the UI to settle: some output, then 2.5 s of quiet.
            while time.time() - start < 40:
                pump(0.5)
                if out and time.time() - last > 2.5:
                    break
            os.write(fd, prompt.encode())
            pump(1.0)
            os.write(fd, b"\r")
            replied = False
            while time.time() - start < timeout:
                pump(0.5)
                hits = [r for r in self.requests() if tag in r["last_user"]]
                if len(hits) > seen and ANSI.sub(b"", out).count(tag.encode()) >= 2:
                    replied = True
                    pump(3.0)
                    break
            exit_keys = {"claude": b"\x03\x03", "codex": b"\x03\x03", "copilot": b"\x03\x03",
                         "opencode": b"\x03\x03"}[agent]
            for k in exit_keys:
                try:
                    os.write(fd, bytes([k]))
                except OSError:
                    break
                if not pump(0.7):
                    break
            for _ in range(20):
                done, _ = os.waitpid(pid, os.WNOHANG)
                if done:
                    break
                pump(0.5)
        finally:
            try:
                os.kill(pid, signal.SIGTERM)
                time.sleep(0.5)
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            reap(pid, fd)
            self.last_screen = ANSI.sub(b"", out).decode("utf-8", "replace")
        if not replied:
            raise RuntimeError(f"{agent} gave no reply for {tag}. Screen: " + " ".join(self.last_screen.split())[-800:])
        if sid:
            return sid
        new = self.sessions(agent) - before
        if len(new) != 1:
            raise RuntimeError(f"{agent}: expected one new session, found {sorted(new)}")
        return new.pop()

    def cleanup(self):
        """Stop helper processes the agents left running inside this sandbox."""
        r = subprocess.run(["/bin/ps", "-axo", "pid=,command="], capture_output=True, text=True)
        for line in r.stdout.splitlines():
            pid, _, cmd = line.strip().partition(" ")
            if str(self.home) in cmd:
                try:
                    os.kill(int(pid), signal.SIGTERM)
                except OSError:
                    pass
        if getattr(self, "server", None):
            self.server.shutdown()

    def drive(self, args, steps, timeout=60):
        """Run a TUI and, for each (text, keys) step, wait until text is on screen, then type keys."""
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(self.project)
            os.execve(args[0], args, self.env())
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 160, 0, 0))
        out, mark, end, done = b"", 0, time.time() + timeout, 0
        try:
            while time.time() < end and done < len(steps):
                r, _, _ = select.select([fd], [], [], 0.2)
                if r:
                    try:
                        chunk = os.read(fd, 65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    out += chunk
                    if b"\x1b[6n" in chunk:
                        os.write(fd, b"\x1b[1;1R")
                want, keys = steps[done]
                screen = ANSI.sub(b"", out[mark:]).decode("utf-8", "replace")
                if re.search(want, " ".join(screen.split())):
                    time.sleep(0.8)
                    mark = len(out)
                    os.write(fd, keys)
                    done += 1
            tail = time.time() + 3
            while time.time() < tail:
                r, _, _ = select.select([fd], [], [], 0.2)
                if r:
                    try:
                        out += os.read(fd, 65536)
                    except OSError:
                        break
        finally:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            reap(pid, fd)
        return done, ANSI.sub(b"", out).decode("utf-8", "replace")
