"""Read-only account, resource and renewal lookups for the current fleet."""

from __future__ import annotations

import os
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Callable

import requests
import yaml

from .. import crypto
from ..config import settings
from ..models import HttpProxy, Node
from ..providers import ProviderError, get_provider
from ..providers.hostkey import HostkeyProvider


def amount(value, *, cost=False) -> Decimal:
    number = Decimal(str(value))
    if not number.is_finite() or (cost and number < 0):
        raise ValueError("Invalid monetary amount")
    return number


def currency(value) -> str:
    if not isinstance(value, str) or len(value) != 3 or not value.isascii() or not value.isalpha():
        raise ValueError("Invalid currency")
    return value.upper()


def get_json(url: str, headers: dict, **params):
    response = requests.get(url, headers=headers, params=params, timeout=15, allow_redirects=False)
    response.raise_for_status()
    if response.status_code != 200:
        raise ValueError("Unexpected response")
    return response.json(parse_float=Decimal)


def read(call: Callable):
    """Return a value or a printable status. Provider errors can contain credentials."""
    try:
        return call(), "ok"
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else 0
        return None, {401: "unauthorized", 403: "forbidden", 429: "rate_limited"}.get(status, "api_error")
    except (requests.RequestException, ProviderError):
        return None, "api_error"
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
        return None, "invalid_response"


def empty_poll(resources: list[str], status: str) -> dict:
    return {
        "access": status,
        "ownership": [{"resource": r, "status": status} for r in resources],
        "wallet_status": status,
        "renewal_status": status,
    }


def wallet(poll: dict, lookup: Callable):
    value, status = read(lookup)
    poll["wallet_status"] = status
    if value is not None:
        balance, unit = value
        poll["wallet"] = {"balance": str(balance), "currency": unit}
        poll["access"] = "ok"
    elif poll["access"] != "ok":
        poll["access"] = status


def next_renewal(charges: list, unit: str) -> dict:
    totals: dict = defaultdict(Decimal)
    for due, charge, charge_currency in charges:
        if charge_currency != unit:
            raise ValueError("Incompatible currencies")
        totals[date.fromisoformat(due)] += amount(charge, cost=True)
    earliest = min(totals)
    return {"due": earliest.isoformat(), "required": str(totals[earliest]), "basis": "next_renewal"}


def hostkey(nodes: list[Node]) -> dict:
    client = get_provider("hostkey")
    assert isinstance(client, HostkeyProvider)
    if not client.api_key and not (client.whmcs_user and client.whmcs_password):
        return empty_poll([n.name for n in nodes], "missing_credentials")
    poll = empty_poll([n.name for n in nodes], "unverified")

    def get_wallet():
        account = client._post("whmcs", "get_client")["client"]
        return amount(account["credit"]), currency(account["currency_code"])

    wallet(poll, get_wallet)
    charges = []
    for node, resource in zip(nodes, poll["ownership"]):
        sid = node.provider_ref.get("server_id")
        if not sid:
            resource["status"] = "missing_id"
            continue
        ip, status = read(lambda sid=sid: client._extract_ip_from_show(client._post("eq", "show", id=sid)))
        if status != "ok":
            resource["status"] = status
            continue
        poll["access"] = "ok"
        if not ip or ip != node.ip:
            resource["status"] = "unmatched"
            continue
        resource["status"] = "matched"

        def renewal(sid=sid):
            bill = client._post("whmcs", "get_billing_data", id=sid)
            return bill["next_due_date"], bill["billing_reccuring"], currency(bill["currencysuffix"].strip())

        charge, status = read(renewal)
        if charge is not None:
            charges.append(charge)
    poll["renewal_status"] = "incomplete"
    if len(charges) == len(nodes) and poll.get("wallet"):
        quote, poll["renewal_status"] = read(lambda: next_renewal(charges, poll["wallet"]["currency"]))
        if quote is not None:
            poll["renewal"] = quote
    return poll


def billing_token(name: str):
    """Use a configured environment override, then the repo's encrypted billing tokens."""
    token = os.getenv(name)
    if token:
        return token, "unverified"
    path = settings.state_dir / "billing-tokens.enc.yaml"
    if path.exists():
        try:
            values = yaml.safe_load(crypto.decrypt(path))
            token = values.get(name) if isinstance(values, dict) else None
            if not isinstance(values, dict) or (token is not None and not isinstance(token, str)):
                return None, "credential_file_error"
            if token and token.strip():
                return token.strip(), "unverified"
        except (OSError, crypto.SopsError, yaml.YAMLError):
            return None, "credential_file_error"
    return None, "missing_credentials"


def timeweb(nodes: list[Node]) -> dict:
    token, status = billing_token("TIMEWEB_API_TOKEN")
    poll = empty_poll([n.name for n in nodes], status)
    if not token:
        return poll
    headers = {"Authorization": f"Bearer {token}"}
    base = "https://api.timeweb.cloud/api/v1"
    finances, status = read(lambda: get_json(base + "/account/finances", headers)["finances"])
    if finances is None:
        poll.update(access=status, wallet_status=status, renewal_status=status)
    else:
        poll["access"] = "ok"
        wallet(poll, lambda: (amount(finances["balance"]), currency(finances["currency"])))
        required, poll["renewal_status"] = read(lambda: amount(finances["hourly_fee"], cost=True) * 168)
        if required is not None:
            poll["renewal"] = {"due": None, "required": str(required), "basis": "seven_days"}

    def instance_ips():
        ips = set()
        offset = 0
        while True:
            page = get_json(base + "/servers", headers, offset=offset, limit=100)
            rows = page["servers"]
            for row in rows:
                for network in row["networks"]:
                    ips.update(entry["ip"] for entry in network["ips"])
            offset += len(rows)
            if offset >= int(page["meta"]["total"]):
                return ips
            if not rows:
                raise ValueError("Incomplete pagination")

    ips, status = read(instance_ips)
    for node, resource in zip(nodes, poll["ownership"]):
        resource["status"] = status if ips is None else ("matched" if node.ip in ips else "unmatched")
    if ips is not None:
        poll["access"] = "ok"
    return poll


def iproyal_orders(base: str, headers: dict, targets: set[str]) -> list:
    orders = []
    for product in get_json(base + "/products", headers)["data"]:
        if product["name"] not in {"ISP Dedicated", "Datacenter Dedicated", "Static Residential"}:
            continue
        page = 1
        while True:
            result = get_json(
                base + "/orders",
                headers,
                product_id=product["id"],
                status="confirmed",
                page=page,
                per_page=100,
            )
            if int(result["meta"]["current_page"]) != page:
                raise ValueError("Unexpected page")
            for order in result["data"]:
                if not (order.get("proxy_data") or {}).get("proxies"):
                    order = get_json(base + f"/orders/{int(order['id'])}", headers)
                hosts = set()
                for endpoint in order["proxy_data"]["proxies"]:
                    raw = endpoint if isinstance(endpoint, str) else endpoint.get("ip") or endpoint["host"]
                    hosts.add(raw.split(":")[0])
                if targets.intersection(hosts):
                    orders.append((product, order, hosts))
            if page >= int(result["meta"]["last_page"]):
                break
            page += 1
    return orders


def iproyal_renewal(base: str, headers: dict, orders: list) -> dict:
    wallet_charges = []
    card_charges = []
    for product, order, _ in orders:
        auto = order.get("auto_extend_settings") or {}
        enabled = auto.get("is_enabled") is True
        plan = (auto.get("product_plan") or {}) if enabled else {}
        params = {"order_id": int(order["id"]), "quantity": order["quantity"], "product_id": product["id"]}
        for field, catalog, name in (
            ("product_plan_id", "plans", "plan_name"),
            ("product_location_id", "locations", "location"),
        ):
            identifier = plan.get("id") if field == "product_plan_id" else None
            if identifier is None:
                identifier = order.get(field)
            if identifier is None:
                matches = [row["id"] for row in product[catalog] if row["name"] == order[name]]
                if len(matches) != 1:
                    raise ValueError("Unable to match order to product catalog")
                identifier = matches[0]
            params[field] = identifier
        price = get_json(base + "/orders/calculate-pricing", headers, **params)
        charges = card_charges if enabled and auto.get("payment_type") == "card" else wallet_charges
        charges.append((order["expire_date"][:10], price["price_with_vat"], "USD"))

    renewal: dict = (
        next_renewal(wallet_charges, "USD")
        if wallet_charges
        else {"required": "0", "due": None, "basis": "card_renewal"}
    )
    if card_charges:
        next_card = next_renewal(card_charges, "USD")
        renewal["next_card_charge"] = {"amount": next_card["required"], "due": next_card["due"]}
    return renewal


def iproyal(proxies: list[HttpProxy]) -> dict:
    token, status = billing_token("IPROYAL_API_TOKEN")
    poll = empty_poll([p.host for p in proxies], status)
    if not token:
        return poll
    base = "https://apid.iproyal.com/v1/reseller"
    headers = {"X-Access-Token": token}
    wallet(poll, lambda: (amount(get_json(base + "/balance", headers)), "USD"))

    orders, status = read(lambda: iproyal_orders(base, headers, {proxy.host for proxy in proxies}))
    if orders is not None:
        poll["access"] = "ok"
    for proxy, resource in zip(proxies, poll["ownership"]):
        resource["status"] = (
            status
            if orders is None
            else ("matched" if any(proxy.host in hosts for _, _, hosts in orders) else "unmatched")
        )
    poll["renewal_status"] = "incomplete"
    if orders and all(r["status"] == "matched" for r in poll["ownership"]):
        quote, poll["renewal_status"] = read(lambda: iproyal_renewal(base, headers, orders))
        if quote is not None:
            poll["renewal"] = quote

    traffic, poll["traffic_status"] = read(
        lambda: amount(
            get_json("https://resi-api.iproyal.com/v1/me", {"Authorization": f"Bearer {token}"})[
                "available_traffic"
            ],
            cost=True,
        )
    )
    if traffic is not None:
        poll["remaining_gb"] = str(traffic)
    return poll
