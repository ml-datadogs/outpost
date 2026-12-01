"""Import authenticated HTTP proxies into the encrypted fleet inventory."""

import csv
from ipaddress import IPv4Address
from pathlib import Path

import typer

from . import crypto, store
from .config import settings
from .models import HttpProxy, Inventory

app = typer.Typer(help="Manage inventory-only HTTP proxies.")


def import_csv(inventory: Inventory, source: Path) -> int:
    incoming = {}
    with source.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        if reader.fieldnames != ["Host", "Port", "User", "Pass"]:
            raise ValueError("Expected the IPRoyal Host,Port,User,Pass header")
        for row in reader:
            try:
                host = str(IPv4Address(row["Host"]))
                if None in row or not row["User"] or not row["Pass"]:
                    raise ValueError
                proxy = HttpProxy(
                    provider="iproyal",
                    host=host,
                    port=int(row["Port"]),
                    username=row["User"],
                    password=row["Pass"],
                )
                key = (proxy.provider, host, proxy.port)
                if key in incoming and incoming[key] != proxy:
                    raise ValueError
                incoming[key] = proxy
            except (TypeError, ValueError):
                raise ValueError(f"Invalid or conflicting proxy on CSV line {reader.line_num}") from None
    if not incoming:
        raise ValueError("The CSV contains no proxies")
    existing = {(p.provider, p.host, p.port): p for p in inventory.http_proxies}
    count = sum(existing.get(k) != p for k, p in incoming.items())
    existing.update(incoming)
    inventory.http_proxies = list(existing.values())
    return count


@app.command("import-iproyal")
def import_iproyal(source: Path):
    """Add or update proxies by provider, host and port."""
    if not crypto.is_encrypted_path(settings.inventory_path):
        raise typer.BadParameter("Proxy credentials require a SOPS-encrypted inventory")
    inventory = store.load_inventory()
    try:
        changed = import_csv(inventory, source)
    except (ValueError, csv.Error) as exc:
        raise typer.BadParameter(str(exc)) from None
    if changed:
        store.save_inventory(inventory)
    typer.echo(f"Imported or updated {changed} HTTP proxies")
