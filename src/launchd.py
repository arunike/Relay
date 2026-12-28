"""The LaunchAgent that keeps Relay running in the background on macOS."""

import os, plistlib, subprocess, sys
from pathlib import Path


def notify(message):
    """Show a macOS notification. The text is passed as an argument, never as script."""
    if sys.platform != "darwin":
        return
    script = [
        "on run argv",
        'display notification (item 1 of argv) with title "Relay"',
        "end run",
    ]
    subprocess.run(
        ["/usr/bin/osascript", *[x for line in script for x in ("-e", line)], message],
        capture_output=True,
        timeout=10,
    )


def service(action, folder, project, script):
    if sys.platform != "darwin":
        raise SystemExit("Background service requires macOS. Use watch here.")
    label = "local.relay." + folder.name
    plist = Path.home() / "Library/LaunchAgents" / (label + ".plist")
    domain = "gui/" + str(os.getuid())
    if action == "stop":
        # bootout fails when the job is already unloaded; the plist must still go.
        subprocess.run(["launchctl", "bootout", domain + "/" + label], capture_output=True)
        plist.unlink(missing_ok=True)
        return
    plist.parent.mkdir(exist_ok=True, parents=True)
    folder.mkdir(exist_ok=True, parents=True, mode=0o700)
    if plist.exists():
        raise SystemExit("Already configured. Use stop first.")
    data = dict(
        Label=label,
        ProgramArguments=[sys.executable, str(script)]
        + (["watch-all"] if project is None else ["watch", str(project)]),
        RunAtLoad=True,
        KeepAlive=True,
        ThrottleInterval=30,
        ProcessType="Background",
        LowPriorityIO=True,
        Nice=10,
        StandardOutPath=str(folder / "log"),
        StandardErrorPath=str(folder / "log"),
        # launchd starts jobs with a minimal environment. HOME pins the job to the
        # histories it was set up for, and PATH lets it find opencode and codex.
        EnvironmentVariables={"PATH": os.environ["PATH"], "HOME": str(Path.home())},
    )
    with plist.open("xb") as f:
        plistlib.dump(data, f)
    try:
        subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True)
    except Exception:
        plist.unlink()
        raise
