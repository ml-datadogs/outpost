import shutil
import subprocess
import sys

import pytest
from outpost import watchdog_core as core
from outpost.billing import providers
from outpost.cli import app
from outpost.config import PACKAGE_ROOT, Settings
from outpost.watchdog import cli as watchdog
from typer.testing import CliRunner


def test_standalone_watchdog_imports_without_site_packages(tmp_path):
    for name in ("watchdog_core.py", "watchdog_daemon.py"):
        shutil.copyfile(PACKAGE_ROOT / name, tmp_path / name)
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-c",
            "import runpy; daemon = runpy.run_path('watchdog_daemon.py'); "
            "assert daemon['core'].default_state()['billing']['accounts'] == {}",
        ],
        cwd=tmp_path,
        check=True,
    )


@pytest.mark.parametrize("choice", ["checkout", "env", "flag"])
def test_gitops_location_precedence(tmp_path, monkeypatch, choice):
    checkout = tmp_path / "outpost"
    default = tmp_path / "k8s/cluster/infrastructure/outpost"
    env_dir = tmp_path / "from-env"
    flag_dir = tmp_path / "from-flag"
    monkeypatch.setattr(watchdog, "_main_checkout", lambda: checkout)
    env = {} if choice == "checkout" else {"OUTPOST_K8S_DIR": str(env_dir)}
    monkeypatch.setattr(watchdog, "_load_env_map", lambda: env)
    expected = {"checkout": default, "env": env_dir, "flag": flag_dir}[choice]

    # Only the expected checkout has a policy. Keep every input local to this test.
    expected.mkdir(parents=True)
    (expected / ".sops.yaml").touch()
    env.update(TELEGRAM_BOT_TOKEN="fixture", TELEGRAM_CHAT_ID="1", OUTPOST_SUB_TOKEN="test")
    monkeypatch.setattr(watchdog, "settings", Settings(state_dir=tmp_path / "state"))
    monkeypatch.setattr(watchdog, "REPO_ROOT", checkout)
    monkeypatch.setattr(watchdog, "DEFAULT_SURGE_LIVE_CONF", tmp_path / "empty.conf")
    monkeypatch.setattr(watchdog.menubar, "DEFAULT_CLIENT_CONFIG", tmp_path / "client.json")
    monkeypatch.setattr(watchdog.menubar, "DEFAULT_LOCAL_CONFIG", tmp_path / "local.json")
    monkeypatch.setattr(watchdog, "_lookup_telegram_url", lambda token: None)
    args = ["sync-k8s", "--dry-run"]
    if choice == "flag":
        args += ["--k8s-dir", str(flag_dir)]
    result = CliRunner().invoke(app, ["watchdog", *args])
    assert result.exit_code == 0, result.output
    assert "Dry run OK" in result.output
    assert not (expected / "watchdog").exists()
    assert not list(tmp_path.glob("*.json"))


def test_timeweb_calculations_agree(node, monkeypatch):
    def lookup(url, **kwargs):
        if url.endswith("/account/finances"):
            return {"finances": {"balance": "41.20", "currency": "rub", "hourly_fee": "0.25"}}
        assert url.endswith("/servers")
        return {"servers": [{"networks": [{"ips": [{"ip": node.ip}]}]}], "meta": {"total": 1}}

    monkeypatch.setattr(core, "_http_json", lookup)
    monkeypatch.setattr(providers, "get_json", lambda url, headers, **params: lookup(url, **params))
    monkeypatch.setenv("TIMEWEB_API_TOKEN", "test")
    archived = providers.timeweb([node])
    live = core.poll_timeweb("test", [{"name": node.name, "ip": node.ip}])
    assert live["ownership"] == archived["ownership"] == [{"resource": node.name, "status": "matched"}]
    assert live["wallet"] == archived["wallet"] == {"balance": "41.20", "currency": "RUB"}
    assert live["renewal"].pop("hourly_burn") == "0.25"
    assert live["renewal"] == archived["renewal"] == {"basis": "seven_days", "due": None, "required": "42.00"}


@pytest.mark.parametrize("cost,unit", [("-2", "USD"), ("NaN", "USD"), ("1", "EUR")])
def test_renewal_rejects_bad_charges_in_both_runtimes(cost, unit):
    for calculate in (providers.next_renewal, core._next_renewal):
        with pytest.raises(ValueError):
            calculate([("2027-01-10", cost, unit)], "USD")
