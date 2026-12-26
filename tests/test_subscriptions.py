"""Private release tests using synthetic credentials and temporary GitOps files."""

import base64
import hashlib
import json
import stat

import pytest
import yaml
from outpost import subscriptions as sub
from outpost.cli import app
from outpost.pools import PoolConfig, inventory_routes
from outpost.render import _happ_socks_link, happ_profiles, profile_key
from typer.testing import CliRunner


def bundle(links):
    return base64.b64encode("\n".join(links).encode()).decode()


@pytest.fixture
def rollout(node):
    node.tls_cert_sha256 = "11" * 32
    node.tags.append("happ-pilot")
    links = happ_profiles(node)
    fixed = _happ_socks_link("socks5://example:test%40pw@fixed.invalid:1080")
    live = {
        "token": "b" * 64,
        "happ": bundle([fixed]),
        "happ-tv": bundle(links.values()),
    }
    plan = sub.Plan(
        devices={
            "alice": sub.Profile.FAMILY,
            "bob": sub.Profile.FAMILY,
            "owner": sub.Profile.PERSONAL,
            "lounge": sub.Profile.TV,
        },
        published_keys=[profile_key(links[tag], node.ip, node.country) for tag in ("reality-443", "hy2")],
        personal_exit=hashlib.sha256(fixed.partition("#")[0].encode()).hexdigest(),
    )
    return live, plan


def test_stable_devices_and_isolated_credentials(rollout, inventory):
    live, plan = rollout
    data = sub.prepare_data(inventory, live, plan)
    keys = sub.device_keys(data)
    assert len(set(keys.values())) == 4 and live["token"] not in keys.values()
    for role in ["personal", "family", "tv"]:
        for kind in ["happ-json", "stash"]:
            text = data[f"{kind}-{role}"]
            assert ("fixed.invalid" in text) == (role == "personal")
            assert ("test@pw" in text) == (role == "personal")
            assert all(k not in text for k in keys.values())
        configs = json.loads(data[f"happ-json-{role}"])
        assert len(configs) == (1 if role == "tv" else 2)
        assert len(configs[0]["outbounds"]) == (5 if role == "personal" else 4)
    assert sub.prepare_data(inventory, live, plan, data) == data
    plan.policy = PoolConfig(block_domains=("blocked.example",))
    policy_change = sub.prepare_data(inventory, live, plan, data)
    assert sub.device_keys(policy_change) == keys
    assert policy_change["pool-revision"] != data["pool-revision"]
    assert (
        "blocked.example" in policy_change["happ-json-family"]
        and "blocked.example" in policy_change["stash-tv"]
    )
    del plan.devices["alice"]
    after = sub.prepare_data(inventory, live, plan, policy_change)
    assert sub.device_keys(after) == {k: v for k, v in keys.items() if k != "alice"}
    assert keys["alice"] not in after["pool-tokens.json"]
    plan.devices["bob"] = sub.Profile.PERSONAL
    switched = sub.device_keys(sub.prepare_data(inventory, live, plan, after))
    assert switched["bob"] != keys["bob"]
    assert switched["owner"] == keys["owner"]


def test_migration_must_match_publication_inventory_and_explicit_pin(rollout, inventory, node):
    live, plan = rollout
    assert not inventory_routes(inventory)
    assert {r.kind for r in sub.release_routes(inventory, live, plan)} == {"reality-443", "hy2"}
    assert not sub.release_routes(inventory, {**live, "happ-tv": ""}, plan)
    assert not sub.release_routes(inventory, live, sub.Plan(devices={"one": sub.Profile.FAMILY}))
    assert not node.happ_approved
    with pytest.raises(ValueError, match="no longer published"):
        sub.prepare_data(inventory, {**live, "happ": ""}, plan)
    node.ip = "192.0.2.111"
    assert not sub.release_routes(inventory, live, plan)
    with pytest.raises(ValueError, match="No eligible"):
        sub.prepare_data(inventory, live, plan)
    assert not node.happ_approved


def test_invalid_roster_and_unencrypted_files_are_refused(rollout, inventory, monkeypatch, tmp_path):
    live, plan = rollout
    data = sub.prepare_data(inventory, live, plan)
    for tokens in [{}, {"family": []}, {"family": [None, None], "tv": ["b" * 64], "personal": ["b" * 64]}]:
        with pytest.raises(ValueError):
            sub.device_keys({**data, "pool-tokens.json": json.dumps(tokens)})
    with pytest.raises(ValueError):
        sub.Plan(devices={"../invalid": sub.Profile.PERSONAL})
    monkeypatch.setattr(sub, "_sops", lambda path, plaintext: plaintext)
    with pytest.raises(ValueError, match="encrypted"):
        sub._encrypt(tmp_path / sub.FILE, data)
    assert not (tmp_path / sub.FILE).exists()


def test_prepare_and_export_are_repeatable(rollout, inventory, monkeypatch, tmp_path):
    live, plan = rollout
    spec = tmp_path / "plan.yaml"
    spec.write_text(plan.model_dump_json())
    deploy = tmp_path / "deployment.yaml"
    deploy.write_text("""spec:
  template:
    metadata:
      annotations:
        outpost.dirtyinfra.xyz/pool-revision: "initial"
    spec:
      containers:
        - name: happ
          env:
            - name: OUTPOST_SUB_ORIGIN
              value: https://subs.invalid
""")
    sealed = {}

    def encrypt(path, data):
        sealed["data"] = data
        return "encrypted fixture"

    monkeypatch.setattr(sub, "_secret", lambda path, name: live if name == "outpost-happ" else sealed["data"])
    monkeypatch.setattr(sub, "_encrypt", encrypt)
    monkeypatch.setattr(sub.store, "load_inventory", lambda: inventory)
    root = ["subscriptions"]
    args = ["--k8s-dir", str(tmp_path)]
    runner = CliRunner()
    init = [*root, "prepare", *args, "--plan", str(spec), "--initialize"]
    assert runner.invoke(app, [*root, "prepare", *args]).exit_code != 0
    assert runner.invoke(app, init).exit_code == 0
    assert runner.invoke(app, init).exit_code != 0
    first = deploy.read_text()
    assert sealed["data"]["pool-revision"] in first
    assert runner.invoke(app, [*root, "prepare", *args]).exit_code == 0
    assert deploy.read_text() == first
    keys = sub.device_keys(sealed["data"])
    folder = tmp_path / "urls"
    cmd = [*root, "links", *args, "--out", str(folder)]
    result = runner.invoke(app, cmd)
    assert result.exit_code == 0
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert len(list(folder.iterdir())) == 8
    for alias, key in keys.items():
        assert key not in result.output
        for kind in ("happ-json", "stash"):
            path = folder / f"{alias}.{kind}.url"
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            assert path.read_text() == f"https://subs.invalid/{key}/{kind}"
    devices = tmp_path / "roster.yaml"
    devices.write_text("bob: family\nowner: personal\n")
    assert runner.invoke(app, [*root, "prepare", *args, "--devices", str(devices)]).exit_code == 0
    assert sub.device_keys(sealed["data"]) == {a: keys[a] for a in ("owner", "bob")}
    inventory.nodes.clear()
    saved = deploy.read_bytes()
    assert runner.invoke(app, [*root, "prepare", *args]).exit_code != 0
    assert deploy.read_bytes() == saved


def test_verify_matches_live_content_without_disclosing_urls(rollout, inventory, monkeypatch, tmp_path):
    legacy, plan = rollout
    data = sub.prepare_data(inventory, legacy, plan)
    keys = sub.device_keys(data)
    roles = {key: plan.devices[name].value for name, key in keys.items()}
    origin = "https://subs.invalid"
    monkeypatch.setattr(sub, "_origin", lambda path: origin)
    monkeypatch.setattr(sub, "_secret", lambda path, name: data if name == sub.NAME else legacy)
    calls = []
    headers = {"cache-control": "no-store", "profile-update-interval": "1"}
    error = None

    def fetch(host, token, kind):
        assert host == "subs.invalid"
        calls.append((token, kind))
        if token == keys["alice"] and error == "network":
            raise OSError("private: " + token)
        if token == legacy["token"]:
            if kind in ("happ", "happ-tv"):
                return 200, headers, legacy[kind].encode()
            return 403, {}, b"forbidden\n"
        if kind in ("happ", "happ-tv"):
            return (200, headers, legacy[kind].encode()) if error == "access" else (403, {}, b"forbidden\n")
        role = roles[token]
        if error == "role" and role == "family":
            role = "personal"
        content = data[f"{kind}-{role}"].strip()
        if kind == "stash":
            refresh = keys["owner"] if error == "refresh" else token
            content = f"#SUBSCRIBED {origin}/{refresh}/stash\n" + content
        if error == "redirect":
            return 302, {"location": "https://other.invalid/" + token}, b""
        return 200, headers, content.encode()

    monkeypatch.setattr(sub, "_fetch", fetch)
    runner = CliRunner()
    args = ["subscriptions", "verify", "--k8s-dir", str(tmp_path), "--origin"]
    assert runner.invoke(app, [*args, "https://other.invalid"]).exit_code != 0
    assert not calls
    for error in (None, "network", "access", "role", "refresh", "redirect"):
        calls.clear()
        result = runner.invoke(app, [*args, origin])
        assert (result.exit_code == 0) == (error is None)
        if error is None:
            assert len(set(calls)) == 20
        assert all(value not in result.output for value in [*roles, legacy["token"], "fixed.invalid"])
