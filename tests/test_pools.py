"""Grouped subscriptions. All nodes here are synthetic, including their credentials."""

import json
import stat

import pytest
import yaml
from outpost import cli
from outpost.happ_json import render_happ_json
from outpost.models import Inventory, NodeStatus
from outpost.pools import AUTO, SELECT, PoolConfig, Profile, inventory_routes, make_pools
from outpost.render import happ_profiles, profile_key
from outpost.secrets_gen import generate_node_secrets
from outpost.stash import render_stash
from typer.testing import CliRunner

NL = "🇳🇱 Нидерланды"
DE = "🇩🇪 Германия"
ISP = "socks5://example-user:fake%40pw@private.invalid:1080"


def copy_node(node, identifier, provider, country, ip):
    other = node.model_copy(deep=True)
    other.id, other.provider, other.country, other.ip = identifier, provider, country, ip
    other.secrets = generate_node_secrets()
    return other


@pytest.fixture
def fleet(node, ru_node):
    node.tls_cert_sha256 = "ab" * 32
    node.health.latency_ms = 80
    second = copy_node(node, "ams2", "hostkey", "nl", "192.0.2.2")
    second.health.latency_ms = 30
    third = copy_node(node, "fra", "hostkey", "DE", "192.0.2.3")
    fourth = copy_node(node, "ams3", "zomro", "NL", "192.0.2.4")
    return Inventory(nodes=[node, second, third, fourth, ru_node])


def test_country_selection_diversity_and_order(fleet):
    routes = inventory_routes(fleet)
    assert len(routes) == 16
    pools = make_pools(routes, Profile.FAMILY, PoolConfig())
    assert [group.name for group in pools] == [AUTO, DE, NL]
    auto, de, nl = pools
    assert len(auto.routes) == 8
    assert {route.country for route in auto.routes[:2]} == {"NL", "DE"}
    assert len(nl.routes) == 4
    assert {route.country for route in nl.routes} == {"NL"}
    assert {route.country for route in de.routes} == {"DE"}
    assert nl.routes[0].node_id == "ams2"
    assert len({r.provider for r in nl.routes[:2]}) == 2
    assert len({r.address for r in nl.routes[:3]}) == 3
    assert len({r.transport for r in nl.routes[:3]}) == 3
    assert len({r.name for r in auto.routes}) == 8
    assert make_pools(routes[::-1], Profile.FAMILY, PoolConfig()) == pools


def test_exact_pilot_gate_and_health(node, inventory):
    node.tags.append("happ-pilot")
    node.tls_cert_sha256 = "11" * 32
    node.happ_approved = [profile_key(happ_profiles(node)["xhttp"], node.ip, node.country)]
    for profile in Profile:
        data = json.loads(render_happ_json(inventory, profile=profile))
        for item in data:
            assert len(item["outbounds"]) == 3
            assert item["outbounds"][-1]["streamSettings"]["network"] == "xhttp"
            assert "observatory" not in item
            assert item["routing"]["rules"][-1]["outboundTag"] == "proxy"
        proxies = yaml.safe_load(render_stash(inventory, profile=profile))["proxies"]
        assert len(proxies) == 1
        assert proxies[0]["network"] == "xhttp"
    node.ports.xhttp += 1
    assert not inventory_routes(inventory)
    for renderer in (render_happ_json, render_stash):
        with pytest.raises(ValueError, match="No eligible"):
            renderer(inventory)


def test_wrong_country_missing_pin_and_blocked_nodes(node, inventory):
    assert {r.transport for r in inventory_routes(inventory)} == {"reality"}
    node.tls_cert_sha256 = "malformed"
    assert {r.transport for r in inventory_routes(inventory)} == {"reality"}
    node.insecure = False
    node.tls_domain = "valid.example"
    assert len(inventory_routes(inventory)) == 4
    node.health.alive = False
    assert not inventory_routes(inventory)
    node.health.alive = True
    node.health.reachable = False
    assert not inventory_routes(inventory)
    node.health.reachable = True
    for cc in ("", "Ru", "RU ", "null", "n1", "ß", "🌎"):
        node.country = cc
        assert not inventory_routes(inventory)
    node.country = "NL"
    node.status = NodeStatus.DEGRADED
    assert all(r.degraded for r in inventory_routes(inventory))
    for status in (NodeStatus.DOWN, NodeStatus.BLOCKED, NodeStatus.RETIRING, NodeStatus.PROVISIONING):
        node.status = status
        assert not inventory_routes(inventory)


def test_happ_json_balancer_is_scoped_and_closed(fleet):
    data = json.loads(render_happ_json(fleet))
    assert [i["remarks"] for i in data] == [AUTO, DE, NL]
    for item in data:
        assert item["inbounds"][0]["listen"] == "127.0.0.1"
        assert item["inbounds"][0]["protocol"] == "socks"
        assert item["outbounds"][0]["protocol"] == "blackhole"
        (balancer,) = item["routing"]["balancers"]
        assert balancer["fallbackTag"] == "block"
        assert balancer["selector"] == item["observatory"]["subjectSelector"] == ["exit-"]
        assert balancer["strategy"]["type"] == "leastPing"
        assert item["routing"]["rules"][-1]["balancerTag"] == balancer["tag"]
        exits = [o for o in item["outbounds"] if o["tag"].startswith("exit-")]
        assert len(exits) == (8 if item["remarks"] == AUTO else 4)
        assert all("sockopt" not in o["streamSettings"] for o in exits)
        if item["remarks"] == NL:
            assert not any("fra" in o["tag"] for o in exits)
    fleet.nodes.reverse()
    assert data == json.loads(render_happ_json(fleet))


def test_stash_selector_hidden_and_refs(fleet):
    result = yaml.safe_load(render_stash(fleet))
    select, auto, de, nl = result["proxy-groups"]
    assert select == {"name": SELECT, "type": "select", "proxies": [AUTO, DE, NL]}
    assert auto["type"] == "smart"
    assert nl["type"] == de["type"] == "fallback"
    assert nl["name"] == NL and de["name"] == DE
    assert result["rules"][-1] == f"MATCH,{SELECT}"
    keys = {p["name"] for p in result["proxies"]}
    assert len(keys) == len(result["proxies"]) == 8
    for group in [auto, de, nl]:
        assert group["hidden"] and group["proxies"]
        assert set(group["proxies"]) <= keys
        assert "DIRECT" not in group["proxies"]
    assert not set(nl["proxies"]).intersection(de["proxies"])
    assert not any(p["server"] == "192.0.2.3" for p in result["proxies"] if p["name"] in nl["proxies"])


def test_full_transport_matrix(node, inventory):
    node.tls_cert_sha256 = "01" * 32
    node.tags.append("happ-pilot")
    links = happ_profiles(node)
    node.happ_approved = [profile_key(link, node.ip, node.country) for link in links.values()]
    config = PoolConfig(country_limit=6)
    stash = yaml.safe_load(render_stash(inventory, config=config))
    proxies = {p["name"].removeprefix(node.id + "-"): p for p in stash["proxies"]}
    assert set(proxies) == set(links)
    for kind, proxy in proxies.items():
        assert not proxy.get("skip-cert-verify")
        if kind.startswith("reality"):
            assert proxy["reality-opts"]["public-key"] == node.secrets.reality_public_key
            assert proxy["reality-opts"]["short-id"] == node.secrets.reality_short_id
        else:
            assert proxy["server-cert-fingerprint"] == node.tls_cert_sha256
    assert proxies["xhttp"]["xhttp-opts"]["path"] == "/outpost"
    assert proxies["gecko"]["obfs"] == "gecko"
    assert proxies["hy2"]["obfs"] == "salamander"
    for renderer in (render_stash, render_happ_json):
        assert node.secrets.reality_private_key not in renderer(inventory, config=config)


@pytest.mark.parametrize("profile", list(Profile))
def test_isolated_audiences(fleet, profile):
    happ = render_happ_json(fleet, profile=profile, socks_url=ISP)
    stash = render_stash(fleet, profile=profile, socks_url=ISP)
    data = json.loads(happ)
    groups = yaml.safe_load(stash)["proxy-groups"]
    for body in (happ, stash):
        assert ("private.invalid" in body) == (profile == Profile.PERSONAL)
        assert ("fake@pw" in body) == (profile == Profile.PERSONAL)
    if profile == Profile.TV:
        assert [p["remarks"] for p in data] == [AUTO]
        assert len(groups) == 1 and groups[0]["type"] == "smart"
        assert yaml.safe_load(stash)["rules"][-1] == f"MATCH,{AUTO}"
    if profile == Profile.PERSONAL:
        assert "DOMAIN-SUFFIX,openai.com,ai-fixed" in stash
        assert all("ai-fixed" not in g["proxies"] for g in groups)
        assert all(i["routing"]["rules"][0]["outboundTag"] == "ai" for i in data)
    if profile == Profile.DEBUG:
        assert len(data) == len(groups[0]["proxies"]) == 16
        assert all("observatory" not in p for p in data)


def test_split_policy_and_limits(fleet):
    config = PoolConfig(
        countries=["nl"],
        node_ids=["ams2"],
        country_limit=2,
        auto_limit=1,
        block_domains=("bad.invalid",),
        proxy_domains=("video.example",),
        final="direct",
    )
    happ = json.loads(render_happ_json(fleet, config=config))
    assert [p["remarks"] for p in happ] == [AUTO, NL]
    assert [len(p["outbounds"]) for p in happ] == [3, 4]
    auto, nl = [p["routing"]["rules"] for p in happ]
    assert auto[0]["outboundTag"] == "block"
    assert auto[1]["outboundTag"] == "proxy"
    assert nl[1]["balancerTag"] == "pool"
    assert nl[-1]["outboundTag"] == "direct"
    stash = yaml.safe_load(render_stash(fleet, config=config))
    assert stash["rules"][0] == "DOMAIN-SUFFIX,bad.invalid,REJECT"
    assert stash["rules"][1] == f"DOMAIN-SUFFIX,video.example,{SELECT}"
    assert stash["rules"][-1] == "MATCH,DIRECT"
    assert {p["server"] for p in stash["proxies"]} == {"192.0.2.2"}
    with pytest.raises(ValueError, match="No eligible"):
        render_stash(fleet, config=PoolConfig(node_ids=[]))


def test_missing_fixed_exit_keeps_personal_ai_out_of_country_pools(fleet):
    for entry in json.loads(render_happ_json(fleet, profile=Profile.PERSONAL)):
        domains = entry["routing"]["rules"][0]
        assert "domain:openai.com" in domains["domain"]
        assert domains["outboundTag"] == "block"
    rules = yaml.safe_load(render_stash(fleet, profile=Profile.PERSONAL))["rules"]
    assert "DOMAIN-SUFFIX,openai.com,REJECT" in rules
    assert "openai.com" not in render_stash(fleet)


def test_ipv6_and_malformed_endpoint(inventory, node):
    node.ip = "bad-ip.example"
    assert not inventory_routes(inventory)
    node.ip = "2001:db8::1"
    node.tls_cert_sha256 = "11" * 32
    proxies = yaml.safe_load(render_stash(inventory))["proxies"]
    assert len(proxies) == 4 and all(p["server"] == node.ip for p in proxies)
    assert len(json.loads(render_happ_json(inventory))[0]["outbounds"]) == 6


def test_stash_extras_only_for_specified_roles(tmp_path):
    extras = tmp_path / "extra.yaml"
    entry = {
        "id": "extra1",
        "profiles": ["personal"],
        "country": "nl",
        "provider": "host",
        "server": "snell.invalid",
        "port": 443,
        "psk": "fake-long-test-value",
        "type": "snell",
        "version": 6,
    }
    second = {
        "id": "extra2",
        "profiles": ["personal"],
        "country": "NL",
        "provider": "other",
        "server": "tt.invalid",
        "port": 443,
        "username": "test",
        "password": "test",
        "type": "trusttunnel",
    }
    extras.write_text(yaml.safe_dump({"servers": [entry, second]}))
    inv = Inventory()
    with pytest.raises(ValueError, match="No eligible"):
        render_stash(inv, extras=extras)
    stash = yaml.safe_load(render_stash(inv, profile=Profile.PERSONAL, extras=extras))
    assert {p["type"] for p in stash["proxies"]} == {"snell", "trusttunnel"}
    assert all("profiles" not in p and "id" not in p for p in stash["proxies"])
    extras.write_text(yaml.safe_dump({"servers": [entry, {**entry, "country": "DE"}]}))
    with pytest.raises(ValueError, match="Duplicate"):
        render_stash(inv, profile=Profile.PERSONAL, config=PoolConfig(countries=["NL"]), extras=extras)
    for override in ({"country": "ru"}, {"psk": "short"}, {"skip-cert-verify": True}, {"version": 5}):
        extras.write_text(yaml.safe_dump({"servers": [{**entry, **override}]}))
        with pytest.raises(ValueError, match="Cannot load") as error:
            render_stash(inv, profile=Profile.PERSONAL, extras=extras)
        assert entry["psk"] not in str(error.value)


def test_cli_private_render_and_empty_preserves_files(tmp_path, monkeypatch, fleet):
    runner = CliRunner()
    monkeypatch.setattr(cli, "_load_inv", lambda: fleet)
    monkeypatch.setenv("OUTPOST_HAPP_CONTROL_FILE", str(tmp_path / "missing"))
    monkeypatch.setattr(cli.settings, "happ_socks_url", ISP)
    args = ["render", "--happ-json", "--stash"]
    assert runner.invoke(cli.app, args).exit_code != 0
    assert runner.invoke(cli.app, ["render", "--profile", "family"]).exit_code != 0
    args.extend(["--out", str(tmp_path)])
    assert runner.invoke(cli.app, [*args, "--include-pilot"]).exit_code != 0
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 0
    assert fleet.nodes[0].secrets.reality_uuid not in result.output
    assert "private.invalid" not in result.output
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "outpost.happ-family.json",
        "outpost.stash-family.yaml",
    ]
    files = {p: p.read_bytes() for p in tmp_path.iterdir()}
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in files)
    fleet.nodes.clear()
    result = runner.invoke(cli.app, args)
    assert result.exit_code != 0 and "No eligible routes" in result.output
    assert all(p.read_bytes() == body for p, body in files.items())


def test_bad_policy_is_rejected_without_echoing_yaml(tmp_path):
    path = tmp_path / "settings.yaml"
    for invalid in (
        "country_limit: 0",
        "unknown: example",
        "direct_cidrs: [oops]",
        "proxy_domains: ['bad,rule']",
        "final: direct",
        "countries: [ru]",
    ):
        path.write_text(invalid)
        with pytest.raises(ValueError, match="Invalid pool configuration") as error:
            PoolConfig.load(path)
        assert invalid not in str(error.value)


def test_local_grouped_trial_only_includes_measured_links(fleet, monkeypatch, tmp_path):
    from outpost.pilot import cli as pilot
    from outpost.pilot.probe import Observation

    a, b, _, down, _ = fleet.nodes
    for node in (a, b, down):
        node.tags.append("happ-pilot")
    down.health.alive = False
    monkeypatch.setattr(pilot.store, "load_inventory", lambda: fleet)
    monkeypatch.delenv("OUTPOST_PILOT_TARGETS", raising=False)
    monkeypatch.setenv("OUTPOST_HAPP_CONTROL_FILE", str(tmp_path / "not-read"))
    monkeypatch.setattr(cli.settings, "happ_socks_url", ISP)
    origins, probes = [], []
    monkeypatch.setattr(pilot, "check_origin", origins.append)
    allowed = {happ_profiles(a)[kind] for kind in ("xhttp", "reality-443")}

    def measure(link, ip, country, interface):
        probes.append((ip, country, interface))
        return Observation(link in allowed, "fixture", handshake_ms=100)

    monkeypatch.setattr(pilot, "measure", measure)
    out = tmp_path / "trial.json"
    args = ["pilot", "trial", "--happ-json", "--interface", "en5", "--out", str(out)]
    runner = CliRunner()
    before = fleet.model_dump()
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 0 and "2/12" in result.output
    assert origins == ["en5"]
    assert {ip for ip, _, _ in probes} == {a.ip, b.ip}
    assert {interface for _, _, interface in probes} == {"en5"}
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    payload = out.read_text()
    assert a.secrets.reality_uuid not in result.output
    assert "private.invalid" not in payload and b.secrets.reality_uuid not in payload
    auto, nl = json.loads(payload)
    assert auto["remarks"] == f"Тест · {AUTO}" and nl["remarks"] == f"Тест · {NL}"
    for entry in (auto, nl):
        assert len(entry["outbounds"]) == 4
        assert entry["routing"]["balancers"][0]["fallbackTag"] == "block"
        assert all("sockopt" not in o.get("streamSettings", {}) for o in entry["outbounds"])
    assert fleet.model_dump() == before
    assert not inventory_routes(Inventory(nodes=[a, b]))
    assert list(tmp_path.iterdir()) == [out]

    probes.clear()
    result = runner.invoke(cli.app, [*args, "--node", b.id])
    assert result.exit_code != 0 and "No pilot route passed" in result.output
    assert {ip for ip, _, _ in probes} == {b.ip}
    assert out.read_text() == payload


def test_local_trial_stops_before_probing_without_origin(node, inventory, monkeypatch, tmp_path):
    from outpost.pilot import cli as pilot

    node.tags.append("happ-pilot")
    node.tls_cert_sha256 = "11" * 32
    monkeypatch.delenv("OUTPOST_HAPP_CONTROL_FILE", raising=False)
    monkeypatch.delenv("OUTPOST_PILOT_TARGETS", raising=False)
    monkeypatch.setattr(pilot.store, "load_inventory", lambda: inventory)

    def offline(interface):
        raise RuntimeError("private message")

    monkeypatch.setattr(pilot, "check_origin", offline)
    monkeypatch.setattr(pilot, "measure", lambda *args: pytest.fail("unexpected probe"))
    runner = CliRunner()
    out = tmp_path / "trial"
    args = ["pilot", "trial", "--out", str(out)]
    result = runner.invoke(cli.app, [*args, "--happ-json"])
    assert result.exit_code != 0 and "private message" not in result.output
    assert not out.exists()
    assert runner.invoke(cli.app, args).exit_code == 0
    assert out.read_text().splitlines() == list(happ_profiles(node).values())
