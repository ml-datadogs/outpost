"""Prepare and export device-scoped subscriptions in the existing private GitOps checkout."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import re
import secrets
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Optional
from urllib.parse import quote, unquote, urlsplit

import typer
import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import store
from .files import write_atomic
from .happ_json import render_happ_routes
from .models import Inventory
from .pools import PoolConfig, Profile, inventory_routes, pilot_candidates
from .render import profile_key
from .stash import render_stash_routes
from .watchdog.cli import _find_k8s_repo_root, _k8s_sops_env

app = typer.Typer(help="Manage the private GitOps subscription files without pushing or deploying.")
NAME = "outpost-pools"
FILE = "pools.sops.yaml"
REVISION = r'(outpost\.dirtyinfra\.xyz/pool-revision: ")[a-z0-9-]+(")'
KEY = re.compile(r"[a-f0-9]{64}")


class Plan(BaseModel):
    """The encrypted plan has device aliases, policy and references to existing exits."""

    model_config = ConfigDict(extra="forbid")
    devices: dict[str, Profile] = Field(min_length=1)
    policy: PoolConfig = Field(default_factory=PoolConfig)
    published_keys: list[str] = Field(default_factory=list)
    personal_exit: Optional[str] = None

    @model_validator(mode="after")
    def check_fields(self) -> Plan:
        if not all(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,40}", name) for name in self.devices):
            raise ValueError("Invalid device alias")
        if not all(KEY.fullmatch(k) for k in self.published_keys):
            raise ValueError("Invalid published reference")
        if self.personal_exit is not None and not KEY.fullmatch(self.personal_exit):
            raise ValueError("Invalid personal reference")
        return self

    def roster(self) -> dict[str, list[str]]:
        names = defaultdict(list)
        for device, role in sorted(self.devices.items()):
            names[role.value].append(device)
        return dict(names)


def device_keys(data: dict[str, str]) -> dict[str, str]:
    plan = Plan.model_validate_json(data["pool-plan.json"])
    tokens = json.loads(data["pool-tokens.json"])
    roster = plan.roster()
    if not isinstance(tokens, dict) or set(tokens) != set(roster):
        raise ValueError("Roster mismatch")
    result: dict[str, str] = {}
    for role, names in roster.items():
        keys = tokens[role]
        if not isinstance(keys, list) or len(keys) != len(names):
            raise ValueError("Invalid device keys")
        for alias, key in zip(names, keys):
            if not isinstance(key, str) or not KEY.fullmatch(key):
                raise ValueError("Invalid device key")
            result[alias] = key
    if len(set(result.values())) != len(result):
        raise ValueError("Duplicate device key")
    return result


def _links(body: str) -> list[str]:
    return base64.b64decode("".join(body.split()), validate=True).decode("utf-8").splitlines()


def _fixed_exit(plan: Plan, legacy: dict[str, str]) -> Optional[str]:
    if not plan.personal_exit or Profile.PERSONAL not in plan.devices.values():
        return None
    for link in _links(legacy["happ"]):
        raw = link.partition("#")[0]
        if not raw.startswith("socks://") or hashlib.sha256(raw.encode()).hexdigest() != plan.personal_exit:
            continue
        endpoint = urlsplit(raw)
        if not endpoint.hostname or not endpoint.port or not endpoint.username:
            break
        auth = unquote(endpoint.username)
        user, password = base64.urlsafe_b64decode(auth + "=" * (-len(auth) % 4)).decode().split(":", 1)
        host = f"[{endpoint.hostname}]" if ":" in endpoint.hostname else endpoint.hostname
        return f"socks5://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{endpoint.port}"
    raise ValueError("Selected personal exit is no longer published")


def release_routes(inv: Inventory, legacy: dict[str, str], plan: Plan):
    """Keep approved routes and optionally migrate exact, already published connections."""
    routes = inventory_routes(inv)
    if not plan.published_keys:
        return routes
    live = {
        link.partition("#")[0]
        for kind in ("happ", "happ-tv")
        for link in _links(legacy.get(kind, ""))
        if link.startswith(("vless://", "hysteria2://", "trojan://"))
    }
    names = {route.name for route in routes}
    for r in pilot_candidates(inv):
        if r.name in names or r.link.partition("#")[0] not in live:
            continue
        if profile_key(r.link, r.address, r.country) in plan.published_keys:
            routes.append(r)
    return routes


def prepare_data(
    inv: Inventory, legacy: dict[str, str], plan: Plan, previous: Optional[dict[str, str]] = None
) -> dict[str, str]:
    prior = device_keys(previous) if previous is not None else {}
    old_plan = Plan.model_validate_json(previous["pool-plan.json"]) if previous is not None else None
    groups = {}
    for role, names in plan.roster().items():
        groups[role] = [
            prior[name] if old_plan and old_plan.devices.get(name) == role else secrets.token_hex(32)
            for name in names
        ]
    result = {
        "pool-plan.json": plan.model_dump_json(),
        "pool-tokens.json": json.dumps(groups, separators=(",", ":")),
    }
    if legacy["token"].strip() in device_keys(result).values():
        raise ValueError("Conflicting device and legacy key")
    routes = release_routes(inv, legacy, plan)
    fixed = _fixed_exit(plan, legacy)
    for name in groups:
        profile = Profile(name)
        socks = fixed if profile == Profile.PERSONAL else None
        result[f"happ-json-{name}"] = render_happ_routes(routes, profile, plan.policy, socks)
        result[f"stash-{name}"] = render_stash_routes(routes, profile, plan.policy, socks)
    if previous and result == {k: v for k, v in previous.items() if k != "pool-revision"}:
        return previous
    result["pool-revision"] = secrets.token_hex(8)
    return result


def _sops(path: Path, plaintext: Optional[bytes] = None) -> bytes:
    root = _find_k8s_repo_root(path.parent)
    relative = str(path.resolve().relative_to(root))
    args = (
        ["decrypt", relative]
        if plaintext is None
        else ["encrypt", "--filename-override", relative, "--input-type", "yaml", "--output-type", "yaml"]
    )
    proc = subprocess.run(
        ["sops", *args], input=plaintext, capture_output=True, timeout=30, cwd=root, env=_k8s_sops_env()
    )
    if proc.returncode:
        raise ValueError("Cannot process encrypted subscriptions")
    return proc.stdout


def _secret(path: Path, name: str) -> dict[str, str]:
    doc = yaml.safe_load(_sops(path))
    (template,) = doc["spec"]["secretTemplates"]
    if doc["kind"] != "SopsSecret" or doc["metadata"]["namespace"] != "outpost" or template["name"] != name:
        raise ValueError("Unexpected secret")
    return template["stringData"]


def _encrypt(target: Path, data: dict[str, str]) -> str:
    doc = {
        "apiVersion": "isindir.github.com/v1alpha3",
        "kind": "SopsSecret",
        "metadata": {
            "name": NAME,
            "namespace": "outpost",
            "annotations": {"argocd.argoproj.io/sync-wave": "0"},
        },
        "spec": {"secretTemplates": [{"name": NAME, "stringData": data}]},
    }
    encrypted = _sops(target, yaml.safe_dump(doc, sort_keys=False, allow_unicode=True).encode()).decode()
    check = yaml.safe_load(encrypted)
    values = check["spec"]["secretTemplates"][0]["stringData"]
    if (
        not check.get("sops")
        or set(values) != set(data)
        or not all(v.startswith("ENC[") for v in values.values())
    ):
        raise ValueError("Expected encrypted secret fields")
    return encrypted


@app.command()
def prepare(
    k8s_dir: Path = typer.Option(..., "--k8s-dir", exists=True, file_okay=False),
    plan: Optional[Path] = typer.Option(None, "--plan", help="Private replacement plan YAML"),
    devices: Optional[Path] = typer.Option(
        None, "--devices", help="Replace device aliases and roles from YAML"
    ),
    pools: Optional[Path] = typer.Option(None, "--pools", help="Update the shared routing policy from YAML"),
    initialize: bool = typer.Option(False, "--initialize", help="Only when first enrolling devices"),
):
    """Prepare encrypted feeds and their rollout revision. Existing device keys persist."""
    target = k8s_dir / FILE
    if initialize != (not target.exists()) or (initialize and not plan):
        raise typer.BadParameter("First setup needs --initialize and --plan. Updates must omit --initialize.")
    try:
        previous = None if initialize else _secret(target, NAME)
        if plan:
            desired = Plan.model_validate(yaml.safe_load(plan.read_text(encoding="utf-8")))
        else:
            assert previous is not None
            desired = Plan.model_validate_json(previous["pool-plan.json"])
        if devices:
            updates = yaml.safe_load(devices.read_text(encoding="utf-8"))
            desired = Plan.model_validate({**desired.model_dump(), "devices": updates})
        if pools:
            desired.policy = PoolConfig.load(pools)
        legacy = _secret(k8s_dir / "secret.sops.yaml", "outpost-happ")
        data = prepare_data(store.load_inventory(), legacy, desired, previous)
        deployment = k8s_dir / "deployment.yaml"
        source = deployment.read_text(encoding="utf-8")
        updated, count = re.subn(REVISION, lambda m: m[1] + data["pool-revision"] + m[2], source)
        if count != 1:
            raise ValueError("Missing or duplicate rollout annotation")
        if data != previous:
            write_atomic(target, _encrypt(target, data), mode=0o644)
        if source != updated:
            write_atomic(deployment, updated, mode=0o644)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        yaml.YAMLError,
        subprocess.SubprocessError,
    ):
        raise typer.BadParameter("Check SOPS, device plan, published exits and eligible inventory.") from None
    typer.echo(f"Prepared {len(desired.devices)} devices. No changes were pushed.")


def _origin(k8s_dir: Path) -> str:
    deployment = yaml.safe_load((k8s_dir / "deployment.yaml").read_text())
    containers = deployment["spec"]["template"]["spec"]["containers"]
    env = next(c["env"] for c in containers if c["name"] == "happ")
    origin = next(e["value"] for e in env if e["name"] == "OUTPOST_SUB_ORIGIN")
    url = urlsplit(origin)
    if url.scheme != "https" or not url.hostname or origin != "https://" + url.hostname:
        raise ValueError("Invalid origin")
    return origin


@app.command()
def links(
    k8s_dir: Path = typer.Option(..., "--k8s-dir", exists=True, file_okay=False),
    out: Path = typer.Option(..., "--out", file_okay=False),
):
    """Export private URLs to owner-only files, using the configured deployment origin."""
    try:
        data = _secret(k8s_dir / FILE, NAME)
        keys = device_keys(data)
        origin = _origin(k8s_dir)
        out.mkdir(mode=0o700, parents=True, exist_ok=True)
        if out.stat().st_mode & 0o077:
            raise ValueError("Private output directory required")
        for name, key in keys.items():
            for kind in ("happ-json", "stash"):
                write_atomic(out / f"{name}.{kind}.url", f"{origin}/{key}/{kind}")
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        yaml.YAMLError,
        subprocess.SubprocessError,
        StopIteration,
    ):
        raise typer.BadParameter(
            "Check the encrypted device plan, server origin and private output directory."
        ) from None
    typer.echo(f"Exported private Happ and Stash URLs for {len(keys)} devices.")


def _fetch(host: str, token: str, kind: str) -> tuple[int, dict[str, str], bytes]:
    # Never follow redirects, forward a bearer path to a proxy or log response contents.
    conn = http.client.HTTPSConnection(host, timeout=10)
    try:
        conn.request("GET", f"/{token}/{kind}", headers={"User-Agent": "Outpost-Release-Check"})
        response = conn.getresponse()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read(1024 * 1024)
    finally:
        conn.close()


def _verify_release(origin: str, data: dict[str, str], legacy: dict[str, str]) -> int:
    host = urlsplit(origin).hostname
    old = legacy["token"].strip()
    keys = device_keys(data)
    plan = Plan.model_validate_json(data["pool-plan.json"])
    if not host or not KEY.fullmatch(old) or old in keys.values():
        raise ValueError("Invalid release")
    grouped = ("happ-json", "stash")
    flat = ("happ", "happ-tv")
    for alias, token in [*keys.items(), (None, old)]:
        role = plan.devices[alias].value if alias is not None else None
        for kind in (*grouped, *flat):
            status, headers, body = _fetch(host, token, kind)
            if (kind in grouped) != (role is not None):
                if status != 403 or body != b"forbidden\n":
                    raise ValueError("Unexpected authorization")
                continue
            if role is None and not legacy.get(kind):
                if status != 404:
                    raise ValueError("Unexpected legacy feed")
                continue
            expected = data[f"{kind}-{role}"].strip() if role else legacy[kind].strip()
            if kind == "stash":
                expected = f"#SUBSCRIBED {origin}/{token}/stash\n" + expected
            if (
                status != 200
                or body != expected.encode()
                or "no-store" not in headers.get("cache-control", "")
            ):
                raise ValueError("Mismatched publication")
            if kind == "happ-json" and (
                "routing" in headers or headers.get("profile-update-interval") != "1"
            ):
                raise ValueError("Unexpected routing or refresh headers")
    return len(keys)


@app.command()
def verify(
    k8s_dir: Path = typer.Option(..., "--k8s-dir", exists=True, file_okay=False),
    origin: str = typer.Option(..., "--origin", help="Expected HTTPS origin, without a path or token"),
):
    """Compare live device and legacy feeds against the encrypted release without printing private URLs."""
    try:
        if origin != _origin(k8s_dir):
            raise ValueError("Unexpected server origin")
        data = _secret(k8s_dir / FILE, NAME)
        legacy = _secret(k8s_dir / "secret.sops.yaml", "outpost-happ")
        count = _verify_release(origin, data, legacy)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        yaml.YAMLError,
        subprocess.SubprocessError,
        StopIteration,
        http.client.HTTPException,
    ):
        raise typer.BadParameter(
            "Cannot verify the release. Check the HTTPS origin, SOPS files, rollout and access rules."
        ) from None
    typer.echo(f"Verified both formats for {count} devices, legacy feeds and access separation.")
