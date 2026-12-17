from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from outpost import watchdog_core as core
from outpost import watchdog_daemon as daemon


def _base_config() -> Dict[str, Any]:
    return {
        "watchdog_token": "super-secret-watchdog-token-1234567890",
        "telegram": {"bot_token": "12345:secret-bot-token", "chat_id": "999999"},
        "billing": {
            "timeweb_token": "secret-tw-token",
            "iproyal_token": "secret-ipr-token",
            "hostkey_api_key": "secret-hk-key",
            "hostkey_base_url": "https://invapi.hostkey.ru",
        },
        "ownership": {
            "timeweb_nodes": [{"name": "tw-1", "ip": "198.51.100.1"}],
            "hostkey_nodes": [{"name": "hk-1", "ip": "198.51.100.2", "server_id": "100337"}],
            "iproyal_hosts": ["192.0.2.10"],
        },
        "playbooks": core.DEFAULT_PLAYBOOKS,
        "services": [
            {
                "id": "iproyal-nl-ai",
                "label": "iproyal-nl-ai",
                "role": "AI / Stripe",
                "kind": "socks5_proxy",
                "host": "192.0.2.10",
                "port": 12324,
                "username": "secret-user",
                "password": "secret-password",
            },
            {
                "id": "warsaw-snell",
                "label": "warsaw-snell",
                "role": "Surge main",
                "kind": "tcp",
                "host": "198.51.100.3",
                "port": 5432,
            },
        ],
    }


def _now_ts(year: int = 2026, month: int = 12, day: int = 13, hour: int = 12) -> float:
    return datetime(year, month, day, hour, 0, tzinfo=core.MSK).timestamp()


def test_billing_runway_severities():
    now_ts = _now_ts(2026, 12, 13, 12)

    tw_low = core.evaluate_account(
        "timeweb",
        {
            "wallet": {"balance": "0.82", "currency": "RUB"},
            "wallet_status": "ok",
            "renewal": {"due": None, "required": "317.52", "hourly_burn": "1.89", "basis": "seven_days"},
        },
        {},
        now_ts,
    )
    assert tw_low["severity"] == "critical_24h"
    assert tw_low["runway_hours"] < 1.0
    assert "< 1 ч!" in tw_low["headline"]

    tw_zero = core.evaluate_account(
        "timeweb",
        {
            "wallet": {"balance": "0", "currency": "RUB"},
            "wallet_status": "ok",
            "renewal": {"due": None, "required": "317.52", "hourly_burn": "1.89", "basis": "seven_days"},
        },
        {},
        now_ts,
    )
    assert tw_zero["severity"] == "depleted"

    hk_early = core.evaluate_account(
        "hostkey",
        {
            "wallet": {"balance": "450.00", "currency": "RUB"},
            "wallet_status": "ok",
            "renewal": {"due": "2026-12-21", "required": "560.00", "basis": "next_renewal"},
        },
        {},
        now_ts,
    )
    assert hk_early["severity"] == "shortfall_early"
    assert hk_early["shortfall"] == "110.00"
    assert hk_early["runway_days"] == 8.0

    ipr_ok = core.evaluate_account(
        "iproyal",
        {
            "wallet": {"balance": "0", "currency": "USD"},
            "wallet_status": "ok",
            "renewal": {
                "due": None,
                "required": "0",
                "basis": "card_renewal",
                "next_card_charge": {"amount": "16", "due": "2026-12-31"},
            },
        },
        {},
        now_ts,
    )
    assert ipr_ok["severity"] == "ok"

    ipr_soon = core.evaluate_account(
        "iproyal",
        {
            "wallet": {"balance": "0", "currency": "USD"},
            "wallet_status": "ok",
            "renewal": {
                "due": None,
                "required": "0",
                "basis": "card_renewal",
                "next_card_charge": {"amount": "16", "due": "2026-12-15"},
            },
        },
        {},
        now_ts,
    )
    assert ipr_soon["severity"] == "card_heads_up"


def test_hostkey_partial_poll_preserves_renewal_and_triggers_recovery(monkeypatch):
    cfg = {
        "billing": {"hostkey_api_key": "k", "hostkey_base_url": "https://invapi.hostkey.ru"},
        "ownership": {"hostkey_nodes": [{"name": "hk-1", "ip": "1.2.3.4", "server_id": "100337"}]},
        "services": [],
    }
    state = core.default_state()
    ts0 = _now_ts(2026, 12, 13, 12)

    monkeypatch.setattr(
        core,
        "poll_hostkey",
        lambda *_args: {
            "access": "ok",
            "wallet_status": "ok",
            "wallet": {"balance": "450.00", "currency": "RUB"},
            "renewal_status": "ok",
            "renewal": {"due": "2026-12-21", "required": "560.00", "basis": "next_renewal"},
            "ownership": [{"resource": "hk-1", "status": "matched"}],
        },
    )
    core.poll_billing(cfg, state, ts0)
    views0 = core.evaluate_all_accounts(cfg, state, ts0)
    events0 = core.reconcile_alerts(cfg, state, views0, ts0)
    assert len(events0) == 1 and events0[0]["kind"] == "billing_alert"

    # Next poll: wallet increased to 1500, but renewal lookup returned incomplete (omitted renewal)
    monkeypatch.setattr(
        core,
        "poll_hostkey",
        lambda *_args: {
            "access": "ok",
            "wallet_status": "ok",
            "wallet": {"balance": "1500.00", "currency": "RUB"},
            "renewal_status": "incomplete",
            "ownership": [{"resource": "hk-1", "status": "matched"}],
        },
    )
    ts1 = ts0 + 900
    core.poll_billing(cfg, state, ts1)
    assert state["billing"]["accounts"]["hostkey"]["renewal"]["required"] == "560.00"
    views1 = core.evaluate_all_accounts(cfg, state, ts1)
    assert views1[0]["severity"] == "ok"
    events1 = core.reconcile_alerts(cfg, state, views1, ts1)
    assert len(events1) == 1 and events1[0]["kind"] == "billing_recovered"


def test_poll_hostkey_accepts_uppercase_ip_field(monkeypatch):
    def fake_post(_base: str, module: str, action: str, **_fields: Any) -> Dict[str, Any]:
        if (module, action) == ("auth", "login"):
            return {"result": {"token": "hk-tok"}}
        if (module, action) == ("whmcs", "get_client"):
            return {"client": {"credit": "450.00", "currency_code": "RUB"}}
        if (module, action) == ("eq", "show"):
            return {"IP": [{"IP": "198.51.100.2/32"}]}
        if (module, action) == ("whmcs", "get_billing_data"):
            return {"next_due_date": "2026-12-21", "billing_reccuring": "560.00", "currencysuffix": "RUB"}
        raise AssertionError(f"unexpected call {(module, action)}")

    monkeypatch.setattr(core, "_hostkey_post", fake_post)
    res = core.poll_hostkey(
        "api-key",
        "https://invapi.hostkey.ru",
        [{"name": "hk-1", "ip": "198.51.100.2", "server_id": "100337"}],
    )
    assert res["ownership"] == [{"resource": "hk-1", "status": "matched"}]
    assert res["renewal"] == {"due": "2026-12-21", "required": "560.00", "basis": "next_renewal"}


def test_escalation_cadence_and_snooze():
    cfg = {"services": [], "playbooks": core.DEFAULT_PLAYBOOKS}
    state = core.default_state()
    t0 = _now_ts(2026, 12, 10, 12)

    def step(provider: str, record: Dict[str, Any], ts: float) -> List[Dict[str, Any]]:
        state["billing"]["accounts"][provider] = record
        views = core.evaluate_all_accounts(cfg, state, ts)
        return core.reconcile_alerts(cfg, state, views, ts)

    # warn_7d fires once and does not repeat 1h later
    hk_7d = {
        "wallet": {"balance": "450", "currency": "RUB"},
        "wallet_status": "ok",
        "renewal": {"due": "2026-12-16", "required": "560", "basis": "next_renewal"},
    }
    assert len(step("hostkey", hk_7d, t0)) == 1
    assert step("hostkey", hk_7d, t0 + 3600) == []

    # warn_3d fires on entry, suppresses at +12h, repeats at +24h
    hk_3d = {
        "wallet": {"balance": "450", "currency": "RUB"},
        "wallet_status": "ok",
        "renewal": {"due": "2026-12-12", "required": "560", "basis": "next_renewal"},
    }
    assert len(step("hostkey", hk_3d, t0)) == 1
    assert step("hostkey", hk_3d, t0 + 12 * 3600) == []
    assert len(step("hostkey", hk_3d, t0 + 24 * 3600)) == 1

    # critical_24h fires on entry, suppresses at +2h, repeats at +6h
    tw_crit = {
        "wallet": {"balance": "10", "currency": "RUB"},
        "wallet_status": "ok",
        "renewal": {"due": None, "required": "317", "hourly_burn": "2", "basis": "seven_days"},
    }
    assert len(step("timeweb", tw_crit, t0)) == 1
    assert step("timeweb", tw_crit, t0 + 2 * 3600) == []
    assert len(step("timeweb", tw_crit, t0 + 6 * 3600)) == 1

    # Snooze for 24h suppresses +7h repeat, then funding resets snooze & sends recovery
    state["billing_alerts"]["timeweb"]["snooze_until"] = t0 + 24 * 3600
    assert step("timeweb", tw_crit, t0 + 13 * 3600) == []
    tw_ok = {
        "wallet": {"balance": "1000", "currency": "RUB"},
        "wallet_status": "ok",
        "renewal": {"due": None, "required": "317", "hourly_burn": "2", "basis": "seven_days"},
    }
    rec = step("timeweb", tw_ok, t0 + 14 * 3600)
    assert len(rec) == 1 and rec[0]["kind"] == "billing_recovered"
    assert state["billing_alerts"]["timeweb"]["snooze_until"] == 0.0

    # card_heads_up fires once per due date
    ipr_card = {
        "wallet": {"balance": "0", "currency": "USD"},
        "wallet_status": "ok",
        "renewal": {
            "due": None,
            "required": "0",
            "basis": "card_renewal",
            "next_card_charge": {"amount": "16", "due": "2026-12-12"},
        },
    }
    e_card = step("iproyal", ipr_card, t0)
    assert len(e_card) == 1 and e_card[0]["severity"] == "card_heads_up"
    assert step("iproyal", ipr_card, t0 + 12 * 3600) == []


def test_probe_tcp_socks5_and_http_proxy(monkeypatch):
    # Live local TCP listener
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]

    def _accept_loop():
        for _ in range(2):
            try:
                conn, _ = srv.accept()
                conn.close()
            except OSError:
                break

    t = threading.Thread(target=_accept_loop, daemon=True)
    t.start()
    try:
        res = core.probe_tcp({"host": "127.0.0.1", "port": port}, timeout=2.0)
        assert res["ok"] is True
        assert res["latency_ms"] is not None
    finally:
        srv.close()

    # Local mock SOCKS5 proxy validating \x05\x02\x00\x02 + RFC 1929 user/pass
    socks_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    socks_srv.bind(("127.0.0.1", 0))
    socks_srv.listen(1)
    socks_port = socks_srv.getsockname()[1]
    seen_greetings: List[bytes] = []

    def _socks_handler():
        conn, _ = socks_srv.accept()
        with conn:
            greeting = conn.recv(4)
            seen_greetings.append(greeting)
            conn.sendall(b"\x05\x02")
            auth = conn.recv(64)
            assert auth == b"\x01\x04user\x04pass"
            conn.sendall(b"\x01\x00")
            req = conn.recv(16)
            assert req[:4] == b"\x05\x01\x00\x01"
            conn.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")

    monkeypatch.setattr(core, "_http_trace_over_socket", lambda *_a, **_kw: (True, "NL"))
    ts = threading.Thread(target=_socks_handler, daemon=True)
    ts.start()
    try:
        res_s5 = core.probe_socks5_proxy(
            {
                "host": "127.0.0.1",
                "port": socks_port,
                "username": "user",
                "password": "pass",
                "country": "NL",
            },
            timeout=2.0,
        )
        assert res_s5["ok"] is True
        assert seen_greetings == [b"\x05\x02\x00\x02"]
    finally:
        socks_srv.close()

    # Local mock HTTP CONNECT proxy
    http_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    http_srv.bind(("127.0.0.1", 0))
    http_srv.listen(1)
    http_port = http_srv.getsockname()[1]

    def _http_handler():
        conn, _ = http_srv.accept()
        with conn:
            data = conn.recv(1024)
            assert b"CONNECT 1.1.1.1:443" in data
            assert b"Proxy-Authorization: Basic " in data
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")

    th = threading.Thread(target=_http_handler, daemon=True)
    th.start()
    try:
        res_hp = core.probe_http_proxy(
            {"host": "127.0.0.1", "port": http_port, "username": "u", "password": "p"},
            timeout=2.0,
        )
        assert res_hp["ok"] is True
    finally:
        http_srv.close()


def test_two_strike_debounce_and_ru_blocked():
    cfg = {
        "services": [
            {"id": "warsaw-snell", "label": "warsaw-snell", "role": "Surge main", "kind": "tcp"},
        ],
        "playbooks": core.DEFAULT_PLAYBOOKS,
    }
    state = core.default_state()
    ts = _now_ts()

    # 1st k8s failure -> no alert
    state["services"]["warsaw-snell"] = {"k8s_ok": False, "consecutive_failures": 1, "k8s_detail": "timeout"}
    assert core.reconcile_alerts(cfg, state, [], ts) == []

    # 2nd k8s failure -> service_down
    state["services"]["warsaw-snell"] = {"k8s_ok": False, "consecutive_failures": 2, "k8s_detail": "timeout"}
    ev = core.reconcile_alerts(cfg, state, [], ts)
    assert len(ev) == 1 and ev[0]["kind"] == "service_down" and ev[0]["status"] == "down"

    # Recovered -> service_recovered
    state["services"]["warsaw-snell"] = {"k8s_ok": True, "consecutive_failures": 0, "k8s_latency_ms": 40.0}
    ev_rec = core.reconcile_alerts(cfg, state, [], ts)
    assert len(ev_rec) == 1 and ev_rec[0]["kind"] == "service_recovered"

    # Mac Surge failure while k8s is UP -> ru_blocked after 2 reports
    core.apply_mac_report(state, {"policies": {"warsaw-snell": {"ok": False, "detail": "Timeout"}}}, ts)
    assert core.effective_service_status(state["services"]["warsaw-snell"], ts) == "ru_blocked"
    assert core.reconcile_alerts(cfg, state, [], ts) == []

    core.apply_mac_report(state, {"policies": {"warsaw-snell": {"ok": False, "detail": "Timeout"}}}, ts + 60)
    ev_ru = core.reconcile_alerts(cfg, state, [], ts + 60)
    assert len(ev_ru) == 1 and ev_ru[0]["status"] == "ru_blocked"


def test_partial_pool_and_first_blip_after_ever_ok_are_degraded():
    ts = _now_ts()
    partial_pool = {"k8s_ok": False, "partial": True, "consecutive_failures": 3, "ever_ok": True}
    assert core.effective_service_status(partial_pool, ts) == "degraded"

    first_blip = {"k8s_ok": False, "partial": False, "consecutive_failures": 1, "ever_ok": True}
    assert core.effective_service_status(first_blip, ts) == "degraded"

    second_blip = {"k8s_ok": False, "partial": False, "consecutive_failures": 2, "ever_ok": True}
    assert core.effective_service_status(second_blip, ts) == "down"


def test_daemon_http_endpoints_and_no_secret_leakage(tmp_path: Path, monkeypatch):
    cfg = _base_config()
    state_path = tmp_path / "state.json"
    controller = daemon.WatchdogController(cfg, state_path, bot=None)

    monkeypatch.setattr(
        core,
        "probe_target",
        lambda target, timeout=8.0: {"ok": True, "latency_ms": 42.0, "detail": "OK"},
    )
    monkeypatch.setattr(core, "poll_billing", lambda _c, s, ts: s.update({"last_billing_at": ts}))

    httpd = daemon.create_http_server(controller, host="127.0.0.1", port=0)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
            assert resp.status == 200
            assert json.loads(resp.read()) == {"ok": True}

        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/watchdog/wrong-token/status", timeout=3)
        assert err.value.code == 403

        tok = cfg["watchdog_token"]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/watchdog/{tok}/status", timeout=3) as resp:
            raw_text = resp.read().decode("utf-8")
            assert resp.status == 200
        for secret in (
            cfg["watchdog_token"],
            cfg["telegram"]["bot_token"],
            cfg["billing"]["timeweb_token"],
            cfg["billing"]["iproyal_token"],
            cfg["billing"]["hostkey_api_key"],
            "secret-user",
            "secret-password",
        ):
            assert secret not in raw_text

        mac_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/watchdog/{tok}/mac-report",
            data=json.dumps(
                {"policies": {"warsaw-snell": {"ok": True, "latency_ms": 55.0, "detail": "OK"}}}
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(mac_req, timeout=3) as resp:
            mac_body = json.loads(resp.read().decode("utf-8"))
        ws = next(s for s in mac_body["services"] if s["id"] == "warsaw-snell")
        assert ws["mac_ok"] is True and ws["mac_latency_ms"] == 55.0

        ref1 = urllib.request.Request(
            f"http://127.0.0.1:{port}/watchdog/{tok}/refresh", data=b"{}", method="POST"
        )
        with urllib.request.urlopen(ref1, timeout=3) as resp:
            assert json.loads(resp.read())["refreshed"] is True

        ref2 = urllib.request.Request(
            f"http://127.0.0.1:{port}/watchdog/{tok}/refresh", data=b"{}", method="POST"
        )
        with urllib.request.urlopen(ref2, timeout=3) as resp:
            assert json.loads(resp.read())["refreshed"] is False
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize("pinned_id", [None, 42])
def test_watchdog_background_checks_never_send_telegram_messages(tmp_path, monkeypatch, pinned_id):
    bot = daemon.TelegramBotClient("fixture", "1")
    calls = []

    def fake_call(method, payload, **kwargs):
        calls.append(method)
        assert method == "editMessageText"
        assert payload["message_id"] == pinned_id
        return True

    def fake_billing(config, state, ts):
        state["last_billing_at"] = ts
        state["billing"]["accounts"]["timeweb"] = {
            "wallet": {"balance": "500" if healthy else "0", "currency": "RUB"},
            "wallet_status": "ok",
            "renewal": {"required": "100", "hourly_burn": "0.5", "basis": "seven_days"},
        }

    monkeypatch.setattr(bot, "_call", fake_call)
    monkeypatch.setattr(core, "poll_billing", fake_billing)
    monkeypatch.setattr(core, "probe_target", lambda target: {"ok": healthy})
    controller = daemon.WatchdogController(_base_config(), tmp_path / "state.json", bot=bot)
    controller.state["telegram"]["pinned_message_id"] = pinned_id
    ts = _now_ts()

    for minute in range(0, 61, 5):
        healthy = minute >= 45
        status = controller.tick(now_ts=ts + minute * 60)
        assert status["services"][0]["status"] == ("up" if healthy else "down")
        assert status["accounts"][0]["severity"] == ("ok" if healthy else "depleted")

    for minute in range(65, 126, 5):
        healthy = minute >= 110
        status = controller.ingest_mac_report(
            {"policies": {"warsaw-snell": {"ok": healthy}}}, now_ts=ts + minute * 60
        )
        assert status["services"][1]["status"] == ("up" if healthy else "ru_blocked")

    assert bool(calls) == (pinned_id is not None)
    assert controller.state["service_alerts"] == {}
    assert controller.state["billing_alerts"] == {}


def test_telegram_bot_pin_sync_auth_and_snooze(tmp_path: Path, monkeypatch):
    calls: List[tuple] = []

    bot = daemon.TelegramBotClient("123:tok", "100500")

    def fake_call(method: str, payload: Optional[Dict[str, Any]] = None, *, timeout: float = 15.0):
        calls.append((method, payload))
        if method == "editMessageText" and payload is not None:
            if payload["message_id"] == 10:
                raise daemon.BotApiError(400, "Bad Request: message is not modified")
            if payload["message_id"] == 11:
                raise daemon.BotApiError(400, "Bad Request: message to edit not found")
        if method == "sendMessage":
            return {"message_id": 77}
        return True

    monkeypatch.setattr(bot, "_call", fake_call)

    state = core.default_state()
    state["telegram"]["pinned_message_id"] = 10
    changed = bot.sync_pinned_dashboard(state, "<b>dash</b>", {"inline_keyboard": []})
    assert changed is False
    assert state["telegram"]["pinned_message_id"] == 10
    assert not any(m == "pinChatMessage" for m, _ in calls)

    calls.clear()
    state["telegram"]["pinned_message_id"] = 11
    state["telegram"]["last_dashboard_html"] = "old"
    changed2 = bot.sync_pinned_dashboard(state, "<b>new</b>", {"inline_keyboard": []})
    assert changed2 is True
    assert state["telegram"]["pinned_message_id"] is None
    assert [m for m, _ in calls] == ["editMessageText"]

    # Controller update auth & snooze
    cfg = _base_config()
    controller = daemon.WatchdogController(cfg, tmp_path / "tg-state.json", bot=bot)
    controller.state["billing"]["accounts"]["timeweb"] = {
        "wallet": {"balance": "0.82", "currency": "RUB"},
        "wallet_status": "ok",
    }

    calls.clear()
    controller.handle_telegram_update({"message": {"chat": {"id": 999}, "text": "/status"}})
    assert calls == []

    controller.handle_telegram_update({"message": {"chat": {"id": 100500}, "text": "/pin"}})
    assert controller.state["telegram"]["pinned_message_id"] == 77
    assert [m for m, _ in calls] == ["sendMessage", "pinChatMessage"]
    calls.clear()
    controller.handle_telegram_update({"message": {"chat": {"id": 100500}, "text": "/status"}})
    assert [m for m, _ in calls] == ["sendMessage"]

    controller.handle_telegram_update(
        {
            "callback_query": {
                "id": "cb-1",
                "data": "snooze:timeweb:24",
                "message": {"chat": {"id": 100500}},
            }
        }
    )
    assert controller.state["billing_alerts"]["timeweb"]["snooze_until"] > time.time() + 23 * 3600
    assert any(m == "answerCallbackQuery" for m, _ in calls)
