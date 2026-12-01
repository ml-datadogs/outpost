"""Encrypted fleet balance readings and alert history."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import tempfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Optional

import typer
import yaml

from . import account_providers as providers
from . import crypto, store, telegram
from .config import REPO_ROOT
from .models import Inventory

app = typer.Typer(help="Check fleet accounts and read private balance notifications.")
STATE_FILE = Path("state/accounts.enc.yaml")
STATE_BRANCH = "balance-state"


def poll_accounts(inventory: Inventory) -> dict:
    polls = {}
    for provider, lookup in (("hostkey", providers.hostkey), ("timeweb", providers.timeweb)):
        nodes = [n for n in inventory.nodes if n.provider == provider]
        if nodes:
            value, status = providers.read(lambda lookup=lookup, nodes=nodes: lookup(nodes))
            polls[provider] = value or providers.empty_poll([n.name for n in nodes], status)
    proxies = [p for p in inventory.http_proxies if p.provider == "iproyal"]
    if proxies:
        value, status = providers.read(lambda: providers.iproyal(proxies))
        polls["iproyal"] = value or providers.empty_poll([p.host for p in proxies], status)
    return polls


def reconcile(previous: dict, polls: dict, stamp: str) -> dict:
    accounts = {}
    notifications = list(previous["notifications"])
    for name, result in polls.items():
        prior = previous["accounts"].get(name, {})
        record = {**result, "checked_at": stamp, "alert": prior.get("alert", "unknown")}
        for field in ("wallet", "renewal", "remaining_gb"):
            if field in result:
                record[field + "_at"] = stamp
            elif field in prior:
                record[field] = prior[field]
                record[field + "_at"] = prior[field + "_at"]
        if "wallet" in result and "renewal" in result:
            balance = Decimal(result["wallet"]["balance"])
            required = Decimal(result["renewal"]["required"])
            alert = "low" if balance < required else "funded"
            if (alert == "low" and record["alert"] != "low") or (
                alert == "funded" and record["alert"] == "low"
            ):
                notifications.append(
                    {
                        "provider": name,
                        "event": "low_balance" if alert == "low" else "recovered",
                        "at": stamp,
                        **result["wallet"],
                        **result["renewal"],
                        "shortfall": str(max(Decimal(0), required - balance)),
                    }
                )
            record["alert"] = alert
        accounts[name] = record
    return {"version": 1, "checked_at": stamp, "accounts": accounts, "notifications": notifications}


def load_state(path: Path) -> dict:
    state = yaml.safe_load(crypto.decrypt(path))
    if (
        not isinstance(state, dict)
        or state.get("version") != 1
        or not isinstance(state.get("accounts"), dict)
        or not isinstance(state.get("notifications"), list)
    ):
        raise ValueError("Invalid encrypted balance history")
    return state


def save_state(path: Path, state: dict) -> None:
    with tempfile.TemporaryDirectory(dir=path.parent) as temp:
        encrypted = Path(temp) / path.name
        crypto.encrypt_to(encrypted, store._dump_yaml(state))
        os.replace(encrypted, path)


def summary(state: dict) -> str:
    accounts = state["accounts"].values()
    counters = Counter(a["wallet_status"] for a in accounts)
    low = sum(a["alert"] == "low" for a in accounts)
    return f"Accounts: {len(accounts)}. Fresh wallets: {counters['ok']}. Open low-balance alerts: {low}."


@app.command()
def check(
    state_file: Path = typer.Option(..., help="Encrypted history file on the balance-state checkout."),
    initialize: bool = typer.Option(False, help="Allow creation of the first encrypted history."),
):
    """Poll fleet providers and persist alert transitions. Output contains totals only."""
    if not crypto.is_encrypted_path(state_file):
        raise typer.BadParameter("Choose an .enc.yaml state file")
    state_file.parent.mkdir(parents=True, exist_ok=True)
    with state_file.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if state_file.exists():
            previous = load_state(state_file)
        elif initialize:
            previous = {"accounts": {}, "notifications": []}
        else:
            raise typer.BadParameter("Encrypted history is missing")
        polls = poll_accounts(store.load_inventory())
        if not polls:
            raise typer.BadParameter("No fleet accounts found")
        state = reconcile(previous, polls, datetime.now(timezone.utc).isoformat())
        save_state(state_file, state)
    typer.echo(summary(state))


@app.command()
def notify(state_file: Path = typer.Option(..., exists=True)):
    """Send pending balance alerts to the configured Telegram chat."""
    if not crypto.is_encrypted_path(state_file):
        raise typer.BadParameter("Choose an .enc.yaml state file")
    try:
        target = telegram.destination()
        if target is None:
            typer.echo("Telegram delivery awaits configuration.")
            return
        with state_file.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = load_state(state_file)
            sent = telegram.deliver(state["notifications"], *target, lambda: save_state(state_file, state))
    except telegram.TelegramError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    typer.echo(f"Telegram notifications delivered: {sent}.")


@app.command()
def report(state_file: Optional[Path] = typer.Option(None, help="Read a local encrypted history instead.")):
    """Show private readings and notification history. By default fetch the scheduled state."""
    if state_file is None:
        subprocess.run(
            [
                "git",
                "fetch",
                "--quiet",
                "origin",
                f"refs/heads/{STATE_BRANCH}:refs/remotes/origin/{STATE_BRANCH}",
            ],
            cwd=REPO_ROOT,
            check=True,
        )
        blob = subprocess.check_output(
            ["git", "show", f"refs/remotes/origin/{STATE_BRANCH}:{STATE_FILE.as_posix()}"], cwd=REPO_ROOT
        )
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / STATE_FILE.name
            path.write_bytes(blob)
            state = load_state(path)
    else:
        state = load_state(state_file)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=2)
    for account in state["accounts"].values():
        stamp = account.get("wallet_at")
        account["wallet_freshness"] = (
            "unavailable"
            if not stamp
            else "stale"
            if account["wallet_status"] != "ok" or datetime.fromisoformat(stamp) < cutoff
            else "fresh"
        )
    typer.echo(json.dumps(state, indent=2, ensure_ascii=False))
