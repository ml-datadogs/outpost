from decimal import Decimal

import pytest
import responses
from outpost import watchdog_core
from outpost.billing import providers
from outpost.billing.accounts import poll_accounts, reconcile, summary
from outpost.models import HttpProxy, Inventory
from outpost.proxies import import_csv


def test_import_updates_credentials_and_validates_before_changing(tmp_path):
    source = tmp_path / "export.csv"
    header = "Host,Port,User,Pass\n"
    row = '192.0.2.1,12323,user,"p,ass"\n'
    source.write_text(header + row)
    inv = Inventory()
    assert import_csv(inv, source) == 1
    assert import_csv(inv, source) == 0
    assert inv.http_proxies[0].password == "p,ass"
    source.write_text(header + row.replace("p,ass", "new"))
    assert import_csv(inv, source) == 1
    source.write_text(header + row + "bad,xx,user,do-not-print")
    with pytest.raises(ValueError, match="CSV line 3") as err:
        import_csv(inv, source)
    assert "do-not-print" not in str(err.value)
    assert [p.password for p in inv.http_proxies] == ["new"]


def test_threshold_transitions_survive_retries_and_stale_wallet():
    poll = {
        "wallet_status": "ok",
        "wallet": {"balance": "20", "currency": "USD"},
        "renewal_status": "ok",
        "renewal": {"required": "24", "due": "2027-01-21", "basis": "next_renewal"},
    }

    def apply(state, obs, stamp):
        return reconcile(state, {"example": obs}, stamp)

    a = apply({"accounts": {}, "notifications": []}, poll, "first")
    a = apply(a, poll, "second")
    a = apply(a, {"wallet_status": "api_error", "renewal_status": "incomplete"}, "third")
    assert a["accounts"]["example"]["wallet_at"] == "second"
    assert a["accounts"]["example"]["alert"] == "low"
    assert [e["shortfall"] for e in a["notifications"]] == ["4"]
    funded = dict(poll, wallet={"balance": "24", "currency": "USD"})
    a = apply(a, funded, "fourth")
    a = apply(a, funded, "fifth")
    assert [e["event"] for e in a["notifications"]] == ["low_balance", "recovered"]
    assert "example" not in summary(a) and "USD" not in summary(a)


def test_next_renewal_combines_only_charges_due_together():
    charges = [("2027-01-10", "20", "USD"), ("2027-01-11", "60", "USD"), ("2027-01-10", "2.5", "USD")]
    assert providers.next_renewal(charges, "USD")["required"] == "22.5"
    with pytest.raises(ValueError):
        providers.next_renewal(charges, "EUR")


@responses.activate
def test_timeweb_ownership_and_fee_independent_of_missing_iproyal(node, monkeypatch, tmp_path):
    monkeypatch.setattr(providers.settings, "state_dir", tmp_path)
    node.provider = "timeweb"
    proxy = HttpProxy(provider="iproyal", host="192.0.2.1", port=12323, username="u", password="p")
    inv = Inventory(nodes=[node], http_proxies=[proxy])
    monkeypatch.setenv("TIMEWEB_API_TOKEN", "test-token")
    monkeypatch.delenv("IPROYAL_API_TOKEN", raising=False)
    base = "https://api.timeweb.cloud/api/v1"
    responses.get(
        base + "/account/finances", json={"finances": {"balance": 0, "currency": "RUB", "hourly_fee": 2.5}}
    )
    responses.get(
        base + "/servers",
        json={"servers": [{"networks": [{"ips": [{"ip": node.ip}]}]}], "meta": {"total": 1}},
    )
    polls = poll_accounts(inv)
    assert polls["timeweb"]["ownership"][0]["status"] == "matched"
    assert Decimal(polls["timeweb"]["renewal"]["required"]) == 420
    assert polls["iproyal"]["access"] == "missing_credentials"
    assert "iphoster" not in polls


@pytest.mark.parametrize("auto_card", [True, False])
@responses.activate
def test_iproyal_one_quote_per_order_and_separate_wallet_and_quota(monkeypatch, auto_card):
    proxies = [
        HttpProxy(provider="iproyal", host=f"192.0.2.{i}", port=12323, username="u", password="p")
        for i in [1, 2]
    ]
    monkeypatch.setenv("IPROYAL_API_TOKEN", "example")
    base = "https://apid.iproyal.com/v1/reseller"
    responses.get(base + "/balance", json=10.5)
    responses.get(
        base + "/products",
        json={
            "data": [
                {
                    "id": 7,
                    "name": "ISP Dedicated",
                    "plans": [{"id": 8, "name": "Monthly"}],
                    "locations": [{"id": 10, "name": "Test"}],
                },
                {"id": 11, "name": "Residential"},
            ]
        },
    )
    responses.get(
        base + "/orders",
        match=[
            responses.matchers.query_param_matcher(
                {"product_id": "7", "status": "confirmed", "page": "1", "per_page": "100"}
            )
        ],
        json={
            "data": [{"id": 13, "proxy_data": {"proxies": []}}],
            "meta": {"current_page": 1, "last_page": 1},
        },
    )
    responses.get(
        base + "/orders/13",
        json={
            "id": 13,
            "quantity": 2,
            "plan_name": "Monthly",
            "location": "Test",
            "auto_extend_settings": {
                "is_enabled": auto_card,
                "payment_type": "card",
                "product_plan": {"id": 9},
            },
            "expire_date": "2027-01-15 12:00:00",
            "proxy_data": {"proxies": [p.host for p in proxies]},
        },
    )
    responses.get(
        base + "/orders/calculate-pricing",
        json={"price_with_vat": 12},
        match=[
            responses.matchers.query_param_matcher(
                {
                    "product_id": "7",
                    "order_id": "13",
                    "quantity": "2",
                    "product_plan_id": "9" if auto_card else "8",
                    "product_location_id": "10",
                }
            )
        ],
    )
    responses.get("https://resi-api.iproyal.com/v1/me", json={"available_traffic": 1.75})
    result = providers.iproyal(proxies)
    assert [r["status"] for r in result["ownership"]] == ["matched", "matched"]
    assert result["renewal"]["required"] == ("0" if auto_card else "12")
    if auto_card:
        assert result["renewal"]["next_card_charge"] == {"amount": "12", "due": "2027-01-15"}
    assert result["wallet"] == {"balance": "10.5", "currency": "USD"}
    assert result["remaining_gb"] == "1.75"

    # Replay the same mocked provider responses through the standalone poller.
    def fetch(url, *, headers, params=None):
        return providers.get_json(url, headers, **(params or {}))

    monkeypatch.setattr(watchdog_core, "_http_json", fetch)
    live = watchdog_core.poll_iproyal("example", [p.host for p in proxies])
    for key in ("ownership", "wallet", "renewal", "renewal_status"):
        assert live[key] == result[key]


@responses.activate
def test_partial_account_failure_preserves_successful_ownership(node, monkeypatch):
    monkeypatch.setenv("TIMEWEB_API_TOKEN", "test")
    base = "https://api.timeweb.cloud/api/v1"
    responses.get(base + "/account/finances", status=403)
    responses.get(base + "/servers", json={"servers": [], "meta": {"total": 0}})
    result = providers.timeweb([node])
    assert result["access"] == "ok" and result["wallet_status"] == "forbidden"
    assert result["ownership"][0]["status"] == "unmatched"
    assert "wallet" not in result


def test_billing_token_from_sops_with_environment_override(tmp_path, monkeypatch):
    monkeypatch.setattr(providers.settings, "state_dir", tmp_path)
    monkeypatch.delenv("TIMEWEB_API_TOKEN", raising=False)
    monkeypatch.delenv("IPROYAL_API_TOKEN", raising=False)
    path = tmp_path / "billing-tokens.enc.yaml"
    path.touch()

    def decrypt(source):
        assert source == path
        return 'TIMEWEB_API_TOKEN: file-token\nIPROYAL_API_TOKEN: ""\n'

    monkeypatch.setattr(providers.crypto, "decrypt", decrypt)
    assert providers.billing_token("TIMEWEB_API_TOKEN")[0] == "file-token"
    assert providers.billing_token("IPROYAL_API_TOKEN") == (None, "missing_credentials")

    def unavailable(source):
        raise providers.crypto.SopsError("decryption unavailable")

    monkeypatch.setattr(providers.crypto, "decrypt", unavailable)
    assert providers.billing_token("TIMEWEB_API_TOKEN") == (None, "credential_file_error")
    monkeypatch.setenv("TIMEWEB_API_TOKEN", "env-token")
    assert providers.billing_token("TIMEWEB_API_TOKEN")[0] == "env-token"
