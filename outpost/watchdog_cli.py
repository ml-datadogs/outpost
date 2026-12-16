"""CLI helpers for syncing 24/7 watchdog config to k8s-prod and installing SwiftBar menubar."""

from __future__ import annotations

import copy
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

import typer
import yaml
from dotenv import dotenv_values

from . import crypto, menubar, store
from .config import REPO_ROOT, settings
from .server.singbox import UpstreamProxy, parse_upstream_proxy
from .watchdog_core import DEFAULT_PLAYBOOKS

watchdog_app = typer.Typer(help="Configure and sync the 24/7 k8s-prod Outpost watchdog.")
menubar_app = typer.Typer(help="Install and test the macOS SwiftBar menubar plugin.")

DEFAULT_SURGE_LIVE_CONF = (
    Path.home() / "Library" / "Application Support" / "Surge" / "Profiles" / "Default.conf"
)


def _write_private_file(path: Path, content: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _main_checkout() -> Path:
    try:
        common = subprocess.check_output(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=REPO_ROOT,
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        common_path = Path(common)
        if not common_path.is_absolute():
            common_path = (REPO_ROOT / common_path).resolve()
        return common_path.parent
    except (subprocess.SubprocessError, OSError):
        return REPO_ROOT


def _load_env_map() -> Dict[str, str]:
    candidates = [REPO_ROOT / ".env", _main_checkout() / ".env"]
    merged: Dict[str, str] = {}
    for env_path in reversed(candidates):
        if env_path.exists():
            for k, v in dotenv_values(env_path).items():
                if v is not None and v.strip():
                    merged[k] = v.strip()
    for k, v in os.environ.items():
        if v and v.strip():
            merged[k] = v.strip()
    return merged


def _parse_surge_proxies(conf_path: Path) -> Dict[str, List[str]]:
    if not conf_path.exists():
        return {}
    out: Dict[str, List[str]] = {}
    in_proxy = False
    for raw in conf_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("["):
            in_proxy = line.lower() == "[proxy]"
            continue
        if in_proxy and "=" in line:
            name, rhs = line.split("=", 1)
            out[name.strip()] = [part.strip() for part in rhs.split(",")]
    return out


def _resolve_ai_proxy(
    env_map: Dict[str, str], surge_proxies: Dict[str, List[str]]
) -> Optional[UpstreamProxy]:
    row = surge_proxies.get("iproyal-nl-direct")
    if row and len(row) >= 5 and row[0].lower() == "socks5":
        host, port_s, user, pw = row[1], row[2], row[3], row[4]
        if host and port_s.isdigit() and "REDACTED" not in user and "REDACTED" not in pw:
            return UpstreamProxy(scheme="socks", host=host, port=int(port_s), username=user, password=pw)
    raw = env_map.get("OUTPOST_AI_PROXY_URL")
    return parse_upstream_proxy(raw) if raw else None


def _resolve_snell_targets(surge_proxies: Dict[str, List[str]]) -> List[Dict[str, Any]]:
    fallback = _parse_surge_proxies(REPO_ROOT / "surge" / "Default.conf")
    specs = [
        ("warsaw-snell", "Surge main"),
        ("singapore-snell", "Surge backup"),
    ]
    targets: List[Dict[str, Any]] = []
    for name, role in specs:
        row = surge_proxies.get(name) or fallback.get(name)
        if row and len(row) >= 3 and row[0].lower() == "snell" and row[2].isdigit():
            targets.append(
                {
                    "id": name,
                    "label": name,
                    "role": role,
                    "kind": "tcp",
                    "host": row[1],
                    "port": int(row[2]),
                }
            )
    return targets


def _k8s_sops_env() -> Dict[str, str]:
    env = dict(os.environ)
    for candidate in (
        Path.home() / ".config" / "sops" / "age" / "keys.txt",
        Path.home() / "Library" / "Application Support" / "sops" / "age" / "keys.txt",
    ):
        if candidate.exists():
            env["SOPS_AGE_KEY_FILE"] = str(candidate)
            break
    return env


def _read_happ_token(k8s_dir: Path, env_map: Dict[str, str]) -> str:
    secret_path = k8s_dir / "secret.sops.yaml"
    if secret_path.exists():
        proc = subprocess.run(
            ["sops", "--decrypt", str(secret_path)],
            capture_output=True,
            text=True,
            env=_k8s_sops_env(),
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Failed to decrypt {secret_path}: {proc.stderr.strip()}")
        doc = yaml.safe_load(proc.stdout)
        templates = ((doc or {}).get("spec") or {}).get("secretTemplates") or []
        if templates and isinstance(templates[0], dict):
            tok = (templates[0].get("stringData") or {}).get("token")
            if isinstance(tok, str) and tok.strip():
                return tok.strip()
    fallback = env_map.get("OUTPOST_SUB_TOKEN", "")
    if not fallback:
        raise RuntimeError("Unable to determine Happ subscription token from k8s secret or OUTPOST_SUB_TOKEN")
    return fallback


def _find_k8s_repo_root(k8s_dir: Path) -> Path:
    cur = k8s_dir.resolve()
    while cur != cur.parent:
        if (cur / ".sops.yaml").exists():
            return cur
        cur = cur.parent
    raise RuntimeError(f"Could not find .sops.yaml above {k8s_dir}")


def _encrypt_k8s_sops(k8s_dir: Path, target_file: Path, plaintext_yaml: str) -> None:
    repo_root = _find_k8s_repo_root(k8s_dir)
    rel = target_file.resolve().relative_to(repo_root)
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8") as tf:
        tf.write(plaintext_yaml)
        tmp_path = tf.name
    try:
        proc = subprocess.run(
            [
                "sops",
                "--encrypt",
                "--input-type",
                "yaml",
                "--output-type",
                "yaml",
                "--filename-override",
                rel.as_posix(),
                tmp_path,
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            env=_k8s_sops_env(),
        )
        if proc.returncode != 0:
            raise RuntimeError(f"sops encrypt failed for {rel}: {proc.stderr.strip()}")
        _write_private_file(target_file, proc.stdout, mode=0o644)
    finally:
        Path(tmp_path).unlink(missing_ok=True)


def _lookup_telegram_url(bot_token: str) -> Optional[str]:
    try:
        req = urllib.request.Request(f"https://api.telegram.org/bot{bot_token}/getMe", method="GET")
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        username = ((data or {}).get("result") or {}).get("username")
        if isinstance(username, str) and username:
            return f"https://t.me/{username}"
    except Exception:
        pass
    return None


@watchdog_app.command("sync-k8s")
def sync_k8s(
    k8s_dir: Optional[Path] = typer.Option(
        None,
        "--k8s-dir",
        help="Path to cluster/infrastructure/outpost in the k8s GitOps repository.",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Validate and summarize without writing files."),
) -> None:
    """Build watchdog config, encrypt k8s SopsSecret, and write local Mac client config."""
    env_map = _load_env_map()
    if k8s_dir is None:
        default = _main_checkout().parent / "k8s" / "cluster" / "infrastructure" / "outpost"
        k8s_dir = Path(env_map.get("OUTPOST_K8S_DIR", str(default)))
    k8s_dir = k8s_dir.expanduser().resolve()
    _find_k8s_repo_root(k8s_dir)
    inv = store.load_inventory(settings)
    tokens_path = settings.state_dir / "billing-tokens.enc.yaml"
    billing_tokens = yaml.safe_load(crypto.decrypt(tokens_path)) if tokens_path.exists() else {}
    if not isinstance(billing_tokens, dict):
        raise typer.BadParameter("Invalid billing-tokens.enc.yaml")

    def _tok(key: str) -> str:
        val = env_map.get(key) or billing_tokens.get(key)
        return str(val).strip() if val is not None else ""

    timeweb_token = _tok("TIMEWEB_API_TOKEN")
    iproyal_token = _tok("IPROYAL_API_TOKEN")
    tg_token = _tok("TELEGRAM_BOT_TOKEN")
    tg_chat = _tok("TELEGRAM_CHAT_ID")
    hostkey_api_key = env_map.get("HOSTKEY_API_KEY", "")
    hostkey_base_url = env_map.get("HOSTKEY_BASE_URL", "https://invapi.hostkey.ru")

    if not tg_token or not tg_chat:
        raise typer.BadParameter("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set in billing-tokens")

    surge_proxies = _parse_surge_proxies(DEFAULT_SURGE_LIVE_CONF)
    ai_proxy = _resolve_ai_proxy(env_map, surge_proxies)
    happ_token = _read_happ_token(k8s_dir, env_map)

    existing_client = menubar.load_json_file(menubar.DEFAULT_CLIENT_CONFIG) or {}
    existing_wt = str(existing_client.get("watchdog_token") or "")
    watchdog_token = existing_wt if len(existing_wt) >= 32 else secrets.token_hex(32)

    services: List[Dict[str, Any]] = []
    if ai_proxy is not None:
        services.append(
            {
                "id": "iproyal-nl-ai",
                "label": "iproyal-nl-ai",
                "role": "AI / Stripe / Claude",
                "kind": "socks5_proxy" if ai_proxy.scheme == "socks" else "http_proxy",
                "host": ai_proxy.host,
                "port": ai_proxy.port,
                "username": ai_proxy.username or "",
                "password": ai_proxy.password or "",
                "country": "NL",
            }
        )
    if inv.http_proxies:
        services.append(
            {
                "id": "iproyal-happ",
                "label": "iproyal-happ",
                "role": "Happ RU proxies",
                "kind": "http_proxy_pool",
                "endpoints": [
                    {
                        "host": p.host,
                        "port": p.port,
                        "username": p.username,
                        "password": p.password,
                        "verify_exit_ip": True,
                    }
                    for p in inv.http_proxies
                ],
            }
        )
    for node in inv.nodes:
        if not node.ip:
            continue
        role = "Happ Reality" if node.provider == "hostkey" else "Backup VPS"
        services.append(
            {
                "id": node.name,
                "label": node.name,
                "role": role,
                "kind": "reality_tls",
                "host": node.ip,
                "ports": [node.ports.vless_reality, 443, node.ports.trojan],
                "sni": "www.cloudflare.com",
                "trojan_sni": node.sni,
            }
        )
    services.extend(_resolve_snell_targets(surge_proxies))
    services.append(
        {
            "id": "happ-feed",
            "label": "happ-feed",
            "role": "Подписка outpost.dirtyinfra.xyz",
            "kind": "https_edge",
            "edge_ip": "93.77.184.3",
            "port": 443,
            "hostname": "outpost.dirtyinfra.xyz",
            "path": f"/{happ_token}/happ",
            "internal_url": f"http://outpost-happ.outpost.svc:8080/{happ_token}/happ",
        }
    )

    ownership = {
        "timeweb_nodes": [
            {"name": n.name, "ip": n.ip} for n in inv.nodes if n.provider == "timeweb" and n.ip
        ],
        "hostkey_nodes": [
            {"name": n.name, "ip": n.ip, "server_id": n.provider_ref.get("server_id", "")}
            for n in inv.nodes
            if n.provider == "hostkey" and n.ip
        ],
        "iproyal_hosts": [p.host for p in inv.http_proxies if p.provider == "iproyal"],
    }

    k8s_config: Dict[str, Any] = {
        "watchdog_token": watchdog_token,
        "telegram": {"bot_token": tg_token, "chat_id": tg_chat},
        "billing": {
            "timeweb_token": timeweb_token,
            "iproyal_token": iproyal_token,
            "hostkey_api_key": hostkey_api_key,
            "hostkey_base_url": hostkey_base_url,
        },
        "ownership": ownership,
        "playbooks": DEFAULT_PLAYBOOKS,
        "services": services,
    }

    local_config = copy.deepcopy(k8s_config)
    local_config["telegram"] = {}
    for svc in local_config["services"]:
        if isinstance(svc, dict):
            svc.pop("internal_url", None)

    telegram_url = existing_client.get("telegram_url") or _lookup_telegram_url(tg_token)
    client_config = {
        "watchdog_url": "https://outpost.dirtyinfra.xyz",
        "watchdog_token": watchdog_token,
        "local_config_path": str(menubar.DEFAULT_LOCAL_CONFIG),
        "telegram_url": telegram_url,
        "repo_root": str(REPO_ROOT),
    }

    if dry_run:
        typer.echo(
            f"Dry run OK: {len(services)} services, "
            f"{sum(bool(v) for v in (timeweb_token, hostkey_api_key, iproyal_token))} billing providers."
        )
        return

    _write_private_file(menubar.DEFAULT_LOCAL_CONFIG, json.dumps(local_config, indent=2, ensure_ascii=False))
    _write_private_file(
        menubar.DEFAULT_CLIENT_CONFIG, json.dumps(client_config, indent=2, ensure_ascii=False)
    )

    watchdog_dir = k8s_dir / "watchdog"
    watchdog_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(REPO_ROOT / "outpost" / "watchdog_core.py", watchdog_dir / "watchdog_core.py")
    shutil.copyfile(REPO_ROOT / "outpost" / "watchdog_daemon.py", watchdog_dir / "watchdog_daemon.py")

    sops_doc = {
        "apiVersion": "isindir.github.com/v1alpha3",
        "kind": "SopsSecret",
        "metadata": {
            "name": "outpost-watchdog",
            "namespace": "outpost",
            "annotations": {"argocd.argoproj.io/sync-wave": "0"},
        },
        "spec": {
            "secretTemplates": [
                {
                    "name": "outpost-watchdog",
                    "stringData": {
                        "config.json": json.dumps(k8s_config, indent=2, ensure_ascii=False),
                    },
                }
            ]
        },
    }
    plaintext_yaml = yaml.safe_dump(sops_doc, sort_keys=False, allow_unicode=True)
    _encrypt_k8s_sops(k8s_dir, k8s_dir / "watchdog-secret.sops.yaml", plaintext_yaml)

    typer.echo(
        f"Synced {len(services)} services and "
        f"{sum(bool(v) for v in (timeweb_token, hostkey_api_key, iproyal_token))} billing providers "
        f"to {k8s_dir} and {menubar.DEFAULT_CLIENT_CONFIG}."
    )


LAUNCH_AGENT_LABEL = "xyz.dirtyinfra.outpost-bar"
DEFAULT_APP_DEST = Path("/Applications/OutpostBar.app")


def _select_app_dest(app_dest: Path = DEFAULT_APP_DEST) -> Path:
    parent = app_dest.parent
    if os.access(parent, os.W_OK):
        return app_dest
    return Path.home() / "Applications" / app_dest.name


def build_outpost_bar_app(app_dest: Path = DEFAULT_APP_DEST) -> Path:
    """Compile the native SwiftUI OutpostBar.app bundle and ad-hoc sign it."""
    src_dir = REPO_ROOT / "macos" / "OutpostBar"
    swift_sources = sorted((src_dir / "Sources").glob("*.swift"))
    if not swift_sources:
        raise RuntimeError(f"No Swift sources found in {src_dir / 'Sources'}")
    plist_template = (src_dir / "Info.plist").read_text(encoding="utf-8")
    plist_xml = plist_template.replace("__OUTPOST_REPO_ROOT__", str(REPO_ROOT))

    dest = _select_app_dest(app_dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".OutpostBar-build-", dir=str(dest.parent)) as tmp_dir:
        staged = Path(tmp_dir) / dest.name
        macos_dir = staged / "Contents" / "MacOS"
        resources_dir = staged / "Contents" / "Resources"
        macos_dir.mkdir(parents=True, exist_ok=True)
        resources_dir.mkdir(parents=True, exist_ok=True)
        (staged / "Contents" / "Info.plist").write_text(plist_xml, encoding="utf-8")

        binary = macos_dir / "OutpostBar"
        subprocess.run(
            [
                "xcrun",
                "swiftc",
                "-O",
                "-parse-as-library",
                "-swift-version",
                "5",
                "-target",
                "arm64-apple-macosx14.0",
                *[str(p) for p in swift_sources],
                "-o",
                str(binary),
            ],
            check=True,
        )
        subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(staged)], check=True)
        if dest.exists():
            shutil.rmtree(dest)
        shutil.move(str(staged), str(dest))
    return dest


def _install_launch_agent(app_bundle: Path) -> Path:
    agent_path = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"
    exe = app_bundle / "Contents" / "MacOS" / "OutpostBar"
    agent_path.parent.mkdir(parents=True, exist_ok=True)
    plist = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n<dict>\n'
        f"  <key>Label</key>\n  <string>{LAUNCH_AGENT_LABEL}</string>\n"
        f"  <key>ProgramArguments</key>\n  <array>\n    <string>{exe}</string>\n  </array>\n"
        "  <key>RunAtLoad</key>\n  <true/>\n"
        "  <key>KeepAlive</key>\n  <false/>\n"
        "</dict>\n</plist>\n"
    )
    _write_private_file(agent_path, plist, mode=0o644)
    return agent_path


@menubar_app.command("install")
def install_menubar(
    launch: bool = typer.Option(True, "--launch/--no-launch", help="Launch OutpostBar after building."),
) -> None:
    """Compile and install the native macOS OutpostBar.app menu bar app."""
    client_cfg = menubar.load_json_file(menubar.DEFAULT_CLIENT_CONFIG)
    if isinstance(client_cfg, dict):
        client_cfg["repo_root"] = str(REPO_ROOT)
        _write_private_file(
            menubar.DEFAULT_CLIENT_CONFIG, json.dumps(client_cfg, indent=2, ensure_ascii=False)
        )

    app_bundle = build_outpost_bar_app()
    agent_path = _install_launch_agent(app_bundle)
    typer.echo(f"Installed OutpostBar: {app_bundle} (LaunchAgent: {agent_path})")

    if launch:
        subprocess.run(["pkill", "-x", "OutpostBar"], check=False)
        subprocess.run(["open", "-g", "-a", str(app_bundle)], check=True)


@menubar_app.command("render")
def render_menubar(
    force: bool = typer.Option(False, "--force", help="Force immediate refresh of probes and billing."),
    probe_surge: bool = typer.Option(False, "--probe-surge", help="Re-probe Surge policies now."),
    as_json: bool = typer.Option(False, "--json", help="Print normalized JSON payload for OutpostBar."),
) -> None:
    """Print the current menubar status to stdout."""
    status, cfg = menubar.fetch_status(force=force, probe_surge=probe_surge)
    if as_json:
        typer.echo(json.dumps(menubar.build_menubar_payload(status, cfg), ensure_ascii=False))
        return
    typer.echo(menubar.render_swiftbar(status, "outpost-menubar", telegram_url=cfg.get("telegram_url")))
