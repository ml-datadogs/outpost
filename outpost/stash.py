"""Generate one Stash selector, with bounded hidden country groups."""

from __future__ import annotations

from pathlib import Path
from typing import Literal, Optional, Union
from urllib.parse import parse_qsl, unquote, urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from . import crypto, store
from .models import Inventory
from .pools import AUTO, SELECT, PoolConfig, Profile, Route, inventory_routes, make_pools
from .render import socks_credentials


class _External(BaseModel):
    """Manually verified Stash-only servers. Never infer permission from a local Surge profile."""

    model_config = ConfigDict(extra="forbid", str_min_length=1)
    id: str
    provider: str
    country: str = Field(pattern=r"^[a-zA-Z]{2}$")
    profiles: list[Profile] = Field(min_length=1)
    server: str
    port: int = Field(ge=1, le=65535)

    @field_validator("country")
    @classmethod
    def exit_country(cls, value: str) -> str:
        if value.upper() == "RU":
            raise ValueError("Invalid exit country")
        return value.upper()


class _Snell(_External):
    type: Literal["snell"]
    version: Literal[6]
    psk: str = Field(repr=False)

    @field_validator("psk")
    @classmethod
    def check_key(cls, value: str) -> str:
        if not 12 <= len(value.encode()) <= 255:
            raise ValueError("Invalid Snell key length")
        return value


class _TrustTunnel(_External):
    type: Literal["trusttunnel"]
    username: str = Field(repr=False)
    password: str = Field(repr=False)
    sni: Optional[str] = None
    quic: bool = False


class _Extras(BaseModel):
    # SOPS stores its metadata alongside the document's top-level keys.
    model_config = ConfigDict(extra="forbid")
    servers: list[Union[_Snell, _TrustTunnel]]


def _extras(path: Path, profile: Profile) -> list[Union[_Snell, _TrustTunnel]]:
    try:
        text = crypto.decrypt(path) if crypto.is_encrypted_path(path) else path.read_text(encoding="utf-8")
        entries = _Extras.model_validate(yaml.safe_load(text))
        return [node for node in entries.servers if profile in node.profiles]
    except (OSError, UnicodeError, yaml.YAMLError, ValidationError, crypto.SopsError):
        raise ValueError("Cannot load Stash extras. Check server fields and profile permissions.") from None


def _proxy(route: Route) -> dict:
    url = urlsplit(route.link)
    q = dict(parse_qsl(url.query))
    auth = unquote(url.username or "")
    proxy: dict = {
        "name": route.name,
        "type": url.scheme,
        "server": route.address,
        "port": url.port,
        "sni": q["sni"],
        "udp": True,
    }
    if "pcs" in q:
        proxy["server-cert-fingerprint"] = q["pcs"]
    if url.scheme == "vless":
        proxy.update(uuid=auth, tls=True, network=q["type"])
        if q["security"] == "reality":
            proxy["client-fingerprint"] = q["fp"]
            proxy["reality-opts"] = {"public-key": q["pbk"], "short-id": q["sid"]}
        elif q["type"] == "xhttp":
            proxy["alpn"] = [q["alpn"]]
            proxy["xhttp-opts"] = {"path": q["path"], "mode": q["mode"]}
    elif url.scheme == "trojan":
        proxy["password"] = auth
    elif url.scheme == "hysteria2":
        proxy["auth"] = auth
        if "obfs" in q:
            proxy["obfs"] = q["obfs"]
            proxy["obfs-password"] = q["obfs-password"]
    else:
        raise ValueError("Unsupported Stash transport")
    return proxy


def _rules(config: PoolConfig, profile: Profile, has_socks: bool) -> list[str]:
    target = AUTO if profile == Profile.TV else SELECT
    targets = {"block": "REJECT", "direct": "DIRECT", "ai": "ai-fixed", "proxy": target}
    rules = [
        f"DOMAIN-SUFFIX,{domain},{targets[action]}"
        for action, domains in config.domain_rules(profile, has_socks)
        for domain in domains
    ]
    for cidr in config.direct_cidrs:
        kind = "IP-CIDR6" if ":" in cidr else "IP-CIDR"
        rules.append(f"{kind},{cidr},DIRECT,no-resolve")
    rules.append(f"MATCH,{targets[config.final]}")
    return rules


def render_stash(
    inv: Inventory,
    *,
    profile: Profile = Profile.FAMILY,
    config: Optional[PoolConfig] = None,
    socks_url: Optional[str] = None,
    extras: Optional[Path] = None,
) -> str:
    return render_stash_routes(inventory_routes(inv), profile, config or PoolConfig(), socks_url, extras)


def render_stash_routes(
    routes: list[Route],
    profile: Profile,
    config: PoolConfig,
    socks_url: Optional[str] = None,
    extras: Optional[Path] = None,
) -> str:
    routes = list(routes)
    external = {}
    if extras:
        for node in _extras(extras, profile):
            route = Route(node.country, node.provider.lower(), node.server, node.id, node.type, "")
            if route.name in external:
                raise ValueError("Duplicate Stash server. Check node identifiers.")
            routes.append(route)
            external[route.name] = node.model_dump(
                exclude={"id", "country", "provider", "profiles"}, exclude_none=True
            )
    pools = make_pools(routes, profile, config)
    proxies = {}
    groups = []
    options = []
    for pool in pools:
        members = []
        for route in pool.routes:
            if route.name not in proxies:
                if route.name in external:
                    proxies[route.name] = {"name": route.name, **external[route.name]}
                else:
                    proxies[route.name] = _proxy(route)
            members.append(route.name)
        if profile == Profile.DEBUG:
            options.extend(members)
            continue
        options.append(pool.name)
        group: dict = {
            "name": pool.name,
            "type": "smart",
            "hidden": profile != Profile.TV,
            "proxies": members,
        }
        if pool.name != AUTO:
            group.update(type="fallback", interval=300, lazy=True)
        groups.append(group)
    if profile != Profile.TV:
        groups.insert(0, {"name": SELECT, "type": "select", "proxies": options})

    if profile == Profile.PERSONAL and socks_url:
        host, port, user, password = socks_credentials(socks_url)
        proxies["ai-fixed"] = {
            "name": "ai-fixed",
            "type": "socks5",
            "server": host,
            "port": port,
            "username": user,
            "password": password,
            "udp": False,
        }
    return store._dump_yaml(
        {
            "mode": "rule",
            "log-level": "silent",
            "proxies": list(proxies.values()),
            "proxy-groups": groups,
            "rules": _rules(config, profile, "ai-fixed" in proxies),
        }
    )
