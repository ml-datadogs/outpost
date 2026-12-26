"""Exercise the actual macOS job filter against a temporary Git history."""

import os
import subprocess
from pathlib import Path

import yaml


def test_outpostbar_change_filter(tmp_path):
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml"
    jobs = yaml.safe_load(workflow.read_text())["jobs"]
    steps = jobs["validate"]["steps"]
    script = next(step["run"] for step in steps if step.get("id") == "outpostbar")
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_GLOBAL": os.devnull}

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, env=env, text=True).strip()

    def commit(*files):
        for name in files:
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture")
            git("add", "--", name)
        git("commit", "-qm", "test: fixture")
        return git("rev-parse", "HEAD")

    def check(event, base, head, expected):
        output = tmp_path / "output"
        output.write_text("")
        inputs = {
            "GITHUB_EVENT_NAME": event,
            "BASE_SHA": base,
            "HEAD_SHA": head,
            "GITHUB_OUTPUT": str(output),
        }
        subprocess.run(
            ["bash", "-eo", "pipefail", "-c", script], cwd=tmp_path, env={**env, **inputs}, check=True
        )
        assert output.read_text().strip() == f"changed={str(expected).lower()}"

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    start = commit("README.md")
    swift = "macos/OutpostBar/Sources/Main.swift"
    app = commit(swift)
    docs = commit("docs/development.md")
    check("push", app, docs, False)
    check("push", start, docs, True)  # App change in an earlier commit of the same push.
    check("workflow_dispatch", "", docs, True)
    check("push", "0" * 40, docs, True)
    git("mv", swift, "outside.swift")
    check("push", docs, commit(), True)

    git("checkout", "-qb", "topic", start)
    subs = commit("outpost/subscriptions.py", "worker/src/index.js", "docs/operations/subscriptions.md")
    check("pull_request", docs, subs, False)  # Swift changed on the base branch only.
    bridge = commit("outpost/menubar.py")
    check("pull_request", docs, bridge, True)
    check("push", subs, bridge, True)
    for path in (
        "outpost/watchdog_core.py",
        "tests/BridgeCheck.swift",
        "tests/bridge_fixture.py",
        "Makefile",
    ):
        previous = git("rev-parse", "HEAD")
        check("push", previous, commit(path), True)
