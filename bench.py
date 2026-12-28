"""Synthetic load benchmark. Writes only inside a scratch folder you name.

    python3 bench.py <scratch-dir> [sizes...]

For each size N it creates N two-message conversations in Claude Code format in
an isolated HOME, then measures the first sync, an idle pass, one appended
reply and one deletion, plus CPU, peak memory, bytes written and database size.
Codex indexing is turned off because it needs the real CLI for every file.
"""

import json, os, resource, shutil, sys, time
from pathlib import Path

os.environ["RELAY_CODEX_BIN"] = ""
sys.path.insert(0, str(Path(__file__).resolve().parent))
from native import Stores, join, new_id, utc
from relay import Engine


def cpu():
    r = resource.getrusage(resource.RUSAGE_SELF)
    return r.ru_utime + r.ru_stime


def disk(root):
    return sum(f.stat().st_size for f in root.rglob("*") if f.is_file())


def timed(fn):
    c, t = cpu(), time.perf_counter()
    fn()
    return time.perf_counter() - t, cpu() - c


def run(root, n, agents=("claude", "codex", "copilot"), turns=1):
    home = root / f"n{n}"
    shutil.rmtree(home, ignore_errors=True)
    project = home / "project"
    project.mkdir(parents=True)
    st = Stores(home, project, list(agents))
    e = Engine(st, home / "state")
    e.init(True, quiet=0, grace=0)
    for i in range(n):
        sid = new_id("claude")
        rows = []
        for k in range(turns):
            rows += [["user", f"Question {i}.{k} 中文 ```py\nx={i}\n```", utc()],
                     ["assistant", f"Answer {i}.{k} " + "lorem ipsum " * 40, utc()]]
        st.put("claude", st.target("claude", sid, rows), st.encode("claude", sid, rows))
    before = disk(home)
    first, first_cpu = timed(e.tick)
    wrote = disk(home) - before
    settle, _ = timed(e.tick)
    idle, idle_cpu = timed(e.tick)
    g, x = next(iter(e.state["groups"].items()))
    m = x["members"]["claude"]
    old = st.raw("claude", m["path"])
    more = [["user", "follow up", utc()], ["assistant", "reply", utc()]]
    st.put("claude", m["path"], join("claude", old, st.encode("claude", m["id"], more)), old)
    inc, _ = timed(e.tick)
    Path(x["members"]["codex"]["path"]).unlink()
    timed(e.tick)
    dele, _ = timed(e.tick)
    db = (home / "state/relay.sqlite").stat().st_size
    ok = x["status"] == "trash"
    e.close()
    return dict(n=n, turns=turns, first_sync_s=round(first, 3), first_cpu_s=round(first_cpu, 3),
                second_pass_s=round(settle, 3), idle_pass_s=round(idle, 4), idle_cpu_s=round(idle_cpu, 4),
                incremental_s=round(inc, 4), deletion_pass_s=round(dele, 4), deletion_ok=ok,
                db_mb=round(db / 1e6, 2), first_sync_written_mb=round(wrote / 1e6, 2),
                peak_rss_mb=round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6, 1))


if __name__ == "__main__":
    root = Path(sys.argv[1]).resolve()
    sizes = [int(a) for a in sys.argv[2:]] or [10, 100, 1000]
    for n in sizes:
        print(json.dumps(run(root, n)), flush=True)
    print(json.dumps(run(root, 10, turns=500)), flush=True)
