"""Client-independent selection for the opt-in country subscriptions."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from enum import Enum
from ipaddress import ip_address, ip_network
from pathlib import Path
from typing import Iterable, Literal, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .models import Inventory, Node, NodeStatus
from .render import eligible_profiles
from .server.singbox import AI_CLEAN_DOMAIN_SUFFIXES

AUTO = "⚡ Автоматически"
SELECT = "🌍 Страна"
COUNTRIES = {
    "AM": "Армения",
    "AT": "Австрия",
    "BG": "Болгария",
    "BY": "Беларусь",
    "CA": "Канада",
    "CH": "Швейцария",
    "CZ": "Чехия",
    "DE": "Германия",
    "EE": "Эстония",
    "ES": "Испания",
    "FI": "Финляндия",
    "FR": "Франция",
    "GB": "Великобритания",
    "GE": "Грузия",
    "HK": "Гонконг",
    "HU": "Венгрия",
    "IL": "Израиль",
    "IT": "Италия",
    "JP": "Япония",
    "KZ": "Казахстан",
    "LT": "Литва",
    "LV": "Латвия",
    "MD": "Молдова",
    "NL": "Нидерланды",
    "NO": "Норвегия",
    "PL": "Польша",
    "RO": "Румыния",
    "SE": "Швеция",
    "SG": "Сингапур",
    "TR": "Турция",
    "UA": "Украина",
    "US": "США",
}
LAN = (
    "127.0.0.0/8",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "169.254.0.0/16",
    "::1/128",
    "fc00::/7",
    "fe80::/10",
)


class Profile(str, Enum):
    FAMILY = "family"
    TV = "tv"
    PERSONAL = "personal"
    DEBUG = "debug"


class PoolConfig(BaseModel):
    """Portable policy. Omitted allowlists include everything, empty ones include nothing."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    countries: Optional[list[str]] = None
    node_ids: Optional[list[str]] = None
    country_limit: int = Field(default=4, ge=1, le=32)
    auto_limit: int = Field(default=8, ge=1, le=64)
    direct_domains: tuple[str, ...] = ("localhost", "local", "lan", "home.arpa", "ru", "xn--p1ai")
    direct_cidrs: tuple[str, ...] = LAN
    proxy_domains: tuple[str, ...] = ()
    block_domains: tuple[str, ...] = ()
    final: Literal["proxy", "direct"] = "proxy"

    @field_validator("countries")
    @classmethod
    def validate_countries(cls, values):
        if values is None:
            return None
        if any(not re.fullmatch("[a-zA-Z]{2}", value) or value.upper() == "RU" for value in values):
            raise ValueError("Invalid exit country")
        return [v.upper() for v in values]

    @field_validator("direct_domains", "proxy_domains", "block_domains")
    @classmethod
    def domains(cls, values):
        for value in values:
            if not re.fullmatch(r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*", value):
                raise ValueError("Expected DNS suffix in ASCII")
        return tuple(v.lower() for v in values)

    @field_validator("direct_cidrs")
    @classmethod
    def networks(cls, values):
        return tuple(str(ip_network(v)) for v in values)

    @model_validator(mode="after")
    def check_routes(self) -> PoolConfig:
        if self.final == "direct" and not self.proxy_domains:
            raise ValueError("A direct default requires proxy_domains.")
        return self

    def domain_rules(self, profile: Profile, has_socks: bool):
        yield "block", self.block_domains
        if profile == Profile.PERSONAL:
            # A missing fixed exit must never silently change the AI account's country.
            yield "ai" if has_socks else "block", AI_CLEAN_DOMAIN_SUFFIXES
        yield "proxy", self.proxy_domains
        yield "direct", self.direct_domains

    @classmethod
    def load(cls, path: Optional[Path]) -> PoolConfig:
        if path is None:
            return cls()
        try:
            return cls.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
        except (OSError, UnicodeError, yaml.YAMLError, ValidationError):
            raise ValueError("Invalid pool configuration. Check limits, filters and rules.") from None


@dataclass(frozen=True)
class Route:
    country: str
    provider: str
    address: str
    node_id: str
    kind: str
    link: str = field(repr=False)
    degraded: bool = False
    latency: float = float("inf")

    @property
    def name(self) -> str:
        return f"{self.node_id}-{self.kind}"

    @property
    def transport(self) -> str:
        return self.kind.split("-")[0]


@dataclass(frozen=True)
class Pool:
    name: str
    routes: list[Route]


def inventory_routes(inv: Inventory) -> list[Route]:
    return _validated_routes(eligible_profiles(inv))


def pilot_candidates(inv: Inventory) -> list[Route]:
    """Unapproved candidates for local trials or exact matches in a pinned legacy publication."""
    return _validated_routes(
        (node, kind, link)
        for node, kind, link in eligible_profiles(inv, include_pilot=True)
        if "happ-pilot" in node.tags
    )


def _validated_routes(profiles: Iterable[tuple[Node, str, str]]) -> list[Route]:
    routes = []
    for node, kind, link in profiles:
        if not re.fullmatch("[A-Za-z]{2}", node.country) or not node.ip:
            continue
        if node.health.reachable is False or node.health.alive is False:
            continue
        if not kind.startswith("reality-") and node.insecure:
            if not re.fullmatch("[a-fA-F0-9]{64}", node.tls_cert_sha256 or ""):
                continue
        if kind == "gecko" and not (node.secrets and node.secrets.hysteria2_obfs_password):
            continue
        try:
            address = str(ip_address(node.ip))
        except ValueError:
            continue
        routes.append(
            Route(
                country=node.country.upper(),
                provider=node.provider.lower(),
                address=address,
                node_id=node.id,
                kind=kind,
                link=link,
                degraded=node.status == NodeStatus.DEGRADED,
                latency=node.health.latency_ms if node.health.latency_ms is not None else float("inf"),
            )
        )
    return routes


def _pick(routes: list[Route], limit: int) -> list[Route]:
    """Prefer healthy routes on different countries, hosts and transports before alternate ports."""
    remaining = list(routes)
    countries: Counter = Counter()
    providers: Counter = Counter()
    addresses: Counter = Counter()
    transports: Counter = Counter()
    priority = {"snell": 0, "xhttp": 1, "reality": 2, "trusttunnel": 3, "trojan": 4, "hy2": 5, "gecko": 6}

    def rank(r: Route) -> tuple:
        return (
            r.degraded,
            countries[r.country],
            providers[r.provider],
            addresses[r.address],
            transports[r.transport],
            priority.get(r.transport, 6),
            r.latency,
            r.name,
        )

    selected = []
    while remaining and len(selected) < limit:
        best = min(remaining, key=rank)
        remaining.remove(best)
        selected.append(best)
        countries[best.country] += 1
        providers[best.provider] += 1
        addresses[best.address] += 1
        transports[best.transport] += 1
    return selected


def make_pools(routes: list[Route], profile: Profile, config: PoolConfig) -> list[Pool]:
    by_country = defaultdict(list)
    names = set()
    for route in sorted(routes, key=lambda route: route.name):
        if config.node_ids is not None and route.node_id not in config.node_ids:
            continue
        if config.countries is not None and route.country not in config.countries:
            continue
        if route.name in names or not re.fullmatch(r"[a-zA-Z0-9._-]+", route.name):
            raise ValueError("Invalid or duplicate route name. Check node identifiers.")
        names.add(route.name)
        by_country[route.country].append(route)

    if not by_country:
        raise ValueError("No eligible routes. Previous grouped files were left unchanged.")
    if profile == Profile.DEBUG:
        return [Pool(f"{cc} · {r.name}", [r]) for cc in sorted(by_country) for r in by_country[cc]]

    countries = []
    for code in sorted(by_country):
        flag = "".join(chr(0x1F1E6 + ord(ch) - ord("A")) for ch in code)
        name = f"{flag} {COUNTRIES.get(code, code)}"
        countries.append(Pool(name, _pick(by_country[code], config.country_limit)))
    auto = Pool(AUTO, _pick([r for pool in countries for r in pool.routes], config.auto_limit))
    return [auto] if profile == Profile.TV else [auto, *countries]
