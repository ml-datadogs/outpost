import json
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from agent import probe
from outpost import files, reachability
from outpost.config import Settings
from outpost.models import Registry


def test_atomic_replace_preserves_previous_file_on_failure(tmp_path, monkeypatch):
    target = tmp_path / "private" / "report.json"
    files.write_atomic(target, "previous")
    assert stat.S_IMODE(target.stat().st_mode) == 0o600

    def fail(source, destination):
        assert Path(source).read_text() == "new"
        raise OSError("replace failed")

    monkeypatch.setattr(files.os, "replace", fail)
    with pytest.raises(OSError, match="replace failed"):
        files.write_atomic(target, "new")
    assert target.read_text() == "previous"
    assert list(target.parent.iterdir()) == [target]


def test_probe_skips_pilot_and_records_private_report(tmp_path, monkeypatch, inventory, node, ru_node):
    ru_node.tags.append("happ-pilot")
    inventory.upsert(ru_node)
    assert reachability.probe_targets(inventory, ru_node.id) == []
    assert reachability.probe_targets(inventory, node.id) == [node]
    monkeypatch.setattr(probe, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(probe, "settings", Settings(state_dir=tmp_path / "state"))
    monkeypatch.setattr(probe.store, "load_inventory", lambda _: inventory)
    monkeypatch.setattr(probe.store, "load_registry", lambda _: Registry())
    monkeypatch.setattr(sys, "argv", ["probe.py", "--gateway", "192.0.2.1"])

    def fake_probe(target, port, *, gateway, dns):
        assert target == node.ip and port == node.ports.trojan
        return reachability.ProbeResult(target, port, False, error="timeout")

    monkeypatch.setattr(reachability, "isp_probe", fake_probe)
    assert probe.main() == 0
    assert node.health.source == "probe" and node.health.reachable is False
    assert node.health.note == "timeout" and node.health.checked_at is not None
    report = tmp_path / "state/probe-report.json"
    assert stat.S_IMODE(report.stat().st_mode) == 0o600
    assert [row["id"] for row in json.loads(report.read_text())["nodes"]] == [node.id]


@pytest.mark.parametrize("encrypted", [True, False])
def test_probe_push_is_limited_to_allowed_files(tmp_path, monkeypatch, encrypted):
    # Exercise a real index and a local-only upstream, even under a pre-commit hook.
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "--bare", "remote.git")
    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    git("remote", "add", "origin", str(tmp_path / "remote.git"))
    shutil.copyfile(probe.REPO_ROOT / ".gitignore", tmp_path / ".gitignore")
    git("add", ".gitignore")
    git("commit", "-m", "test: initialize")
    git("push", "-u", "origin", "main")

    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(probe, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(probe, "settings", Settings(state_dir=state))
    (state / "registry.yaml").write_text("providers: []")
    (state / "inventory.yaml").write_text("private")
    (state / "probe-report.json").write_text("private")
    (state / "other.json").write_text("local")
    (tmp_path / "outpost.happ-tv.txt").write_text("private")
    (tmp_path / "unrelated").write_text("pending")
    git("add", "unrelated")
    expected = {"state/registry.yaml"}
    if encrypted:
        (state / "inventory.enc.yaml").write_text("encrypted fixture")
        expected.add("state/inventory.enc.yaml")
    assert probe._git_push() == 0
    assert set(git("diff", "--name-only", "HEAD^", "origin/main").splitlines()) == expected
    assert git("diff", "--cached", "--name-only") == "unrelated"
    assert git("ls-files", "--others", "--exclude-standard", "--", "state", "*.txt") == "state/other.json"
    first = git("rev-parse", "HEAD")
    assert probe._git_push() == 0
    assert git("rev-parse", "HEAD") == first
