"""One standalone Xray configuration per visible Happ choice."""

from __future__ import annotations

import json
from typing import Optional

from .client import client_outbound
from .models import Inventory
from .pools import Pool, PoolConfig, Profile, Route, inventory_routes, make_pools
from .render import socks_credentials

PROBE_URL = "https://cp.cloudflare.com/generate_204"


def _rules(config: PoolConfig, profile: Profile, has_socks: bool, balanced: bool) -> list[dict]:
    def target(action: str) -> dict:
        if action == "proxy" and balanced:
            return {"balancerTag": "pool"}
        return {"outboundTag": action}

    rules = [
        {"type": "field", "domain": [f"domain:{name}" for name in domains], **target(action)}
        for action, domains in config.domain_rules(profile, has_socks)
        if domains
    ]
    if config.direct_cidrs:
        rules.append({"type": "field", "ip": list(config.direct_cidrs), "outboundTag": "direct"})
    rules.append({"type": "field", "network": "tcp,udp", **target(config.final)})
    return rules


def _configuration(pool: Pool, config: PoolConfig, profile: Profile, socks_url: Optional[str]) -> dict:
    balanced = len(pool.routes) > 1
    # Default outbound and balancer fallback both fail closed. Only explicit rules use freedom.
    outbounds: list[dict] = [
        {"tag": "block", "protocol": "blackhole"},
        {"tag": "direct", "protocol": "freedom"},
    ]
    for route in pool.routes:
        tag = f"exit-{route.name}" if balanced else "proxy"
        outbounds.append({"tag": tag, **client_outbound(route.link, route.address)})
    if socks_url:
        host, port, user, password = socks_credentials(socks_url)
        server = {"address": host, "port": port, "users": [{"user": user, "pass": password}]}
        outbounds.append({"tag": "ai", "protocol": "socks", "settings": {"servers": [server]}})

    data: dict = {
        "remarks": pool.name,
        "log": {"loglevel": "none"},
        "inbounds": [
            {
                "tag": "socks",
                "listen": "127.0.0.1",
                "port": 10808,
                "protocol": "socks",
                "settings": {"udp": True},
                "sniffing": {"enabled": True, "destOverride": ["http", "tls", "quic"], "routeOnly": True},
            }
        ],
        "outbounds": outbounds,
        "routing": {"domainStrategy": "AsIs", "rules": _rules(config, profile, bool(socks_url), balanced)},
    }
    if balanced:
        data["observatory"] = {
            "subjectSelector": ["exit-"],
            "probeUrl": PROBE_URL,
            "probeInterval": "60s",
            "enableConcurrency": True,
        }
        data["routing"]["balancers"] = [
            {
                "tag": "pool",
                "selector": ["exit-"],
                "strategy": {"type": "leastPing"},
                "fallbackTag": "block",
            }
        ]
    return data


def render_happ_json(
    inv: Inventory,
    *,
    profile: Profile = Profile.FAMILY,
    config: Optional[PoolConfig] = None,
    socks_url: Optional[str] = None,
) -> str:
    return render_happ_routes(inventory_routes(inv), profile, config or PoolConfig(), socks_url)


def render_happ_routes(
    routes: list[Route], profile: Profile, config: PoolConfig, socks_url: Optional[str] = None
) -> str:
    pools = make_pools(routes, profile, config)
    personal = socks_url if profile == Profile.PERSONAL else None
    configs = [_configuration(pool, config, profile, personal) for pool in pools]
    return json.dumps(configs, ensure_ascii=False, separators=(",", ":")) + "\n"


def render_happ_trial(verified: list[Route]) -> str:
    """A local snapshot for the operator's phone, independent of published feeds."""
    config = PoolConfig()
    pools = make_pools(verified, Profile.FAMILY, config)
    configs = [_configuration(pool, config, Profile.FAMILY, None) for pool in pools]
    for item in configs:
        item["remarks"] = "Тест · " + item["remarks"]
    return json.dumps(configs, ensure_ascii=False, separators=(",", ":")) + "\n"
