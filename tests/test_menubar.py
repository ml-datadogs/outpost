from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict

from outpost import menubar


def test_probe_surge_policies_parses_success_error_and_stopped(monkeypatch, tmp_path: Path):
    fake_cli = tmp_path / "surge-cli"
    fake_cli.write_text("#!/bin/sh\n")

    def fake_run(cmd, capture_output, text, timeout):
        policy = cmd[-1]
        if policy == "iproyal-nl-direct":
            out = json.dumps({policy: {"tfo": False, "tcp": 538, "available": 1975}})
        else:
            out = json.dumps({policy: {"error": "Timeout (Proxy Handshake)"}})
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    monkeypatch.setattr(menubar.subprocess, "run", fake_run)
    res = menubar.probe_surge_policies(surge_cli=fake_cli)
    assert res["iproyal-nl-direct"] == {"ok": True, "latency_ms": 1975.0, "detail": "OK"}
    assert res["warsaw-snell"] == {"ok": False, "latency_ms": None, "detail": "Timeout (Proxy Handshake)"}

    monkeypatch.setattr(
        menubar.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Surge is not running"),
    )
    assert menubar.probe_surge_policies(surge_cli=fake_cli) == {}


def test_render_swiftbar_titles_and_payment_links():
    base: Dict[str, Any] = {
        "generated_at": "13.12 13:30 MSK",
        "source": "k8s-prod",
        "overall": "ok",
        "services": [
            {
                "id": "iproyal-nl-ai",
                "label": "iproyal-nl-ai",
                "role": "AI / Stripe",
                "status": "up",
                "k8s_latency_ms": 48.0,
                "mac_fresh": True,
                "mac_ok": True,
                "mac_latency_ms": 1975.0,
            }
        ],
        "accounts": [
            {
                "provider": "timeweb",
                "title": "Timeweb Cloud",
                "severity": "ok",
                "headline": "1500 ₽ · ~33 дн (45 ₽/д)",
                "method": "СБП / РФ-карта",
                "pay_url": "https://timeweb.cloud/my/finances",
                "recommended_topup": "1500 ₽ (~1 мес)",
                "runway_days": 33.0,
            }
        ],
    }
    ok_out = menubar.render_swiftbar(base, "/tmp/outpost.3m.sh", telegram_url="https://t.me/testbot")
    assert ok_out.splitlines()[0] == "🟢 Outpost"
    assert "| href=https://timeweb.cloud/my/finances" in ok_out
    assert "✈️ Открыть бота в Telegram | href=https://t.me/testbot" in ok_out

    attn = {
        **base,
        "overall": "attention",
        "accounts": [
            {**base["accounts"][0], "severity": "shortfall_early", "runway_days": 8.0},
        ],
    }
    assert menubar.render_swiftbar(attn, "/tmp/outpost.3m.sh").splitlines()[0] == "🟡 Outpost · 💳 8д"

    warn = {
        **base,
        "overall": "warning",
        "services": [
            {
                **base["services"][0],
                "status": "ru_blocked",
                "mac_ok": False,
                "mac_detail": "Timeout",
            }
        ],
    }
    assert menubar.render_swiftbar(warn, "/tmp/outpost.3m.sh").splitlines()[0] == "🟠 Outpost · РФ⚠️"

    crit = {
        **base,
        "overall": "critical",
        "accounts": [{**base["accounts"][0], "severity": "critical_24h", "runway_days": 0.02}],
    }
    assert menubar.render_swiftbar(crit, "/tmp/outpost.3m.sh").splitlines()[0] == "🔴 Outpost · 💳"


def test_fetch_status_falls_back_locally_when_k8s_unavailable(tmp_path: Path, monkeypatch):
    local_cfg = tmp_path / "local.json"
    local_cfg.write_text(
        json.dumps(
            {
                "watchdog_token": "tok",
                "billing": {},
                "ownership": {},
                "playbooks": {},
                "services": [{"id": "s1", "label": "s1", "role": "test", "kind": "tcp", "host": "127.0.0.1"}],
            }
        )
    )
    client_cfg = tmp_path / "client.json"
    client_cfg.write_text(
        json.dumps(
            {
                "watchdog_url": "https://outpost.dirtyinfra.xyz",
                "watchdog_token": "tok",
                "local_config_path": str(local_cfg),
            }
        )
    )
    cache_path = tmp_path / "surge-cache.json"
    state_path = tmp_path / "local-state.json"

    monkeypatch.setattr(menubar, "probe_surge_policies", lambda **_kw: {})
    monkeypatch.setattr(menubar, "_remote_request", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        menubar.core,
        "probe_target",
        lambda _t, timeout=8.0: {"ok": True, "latency_ms": 12.0, "detail": "OK"},
    )
    monkeypatch.setattr(menubar.core, "poll_billing", lambda _c, s, ts: s.update({"last_billing_at": ts}))

    status, _ = menubar.fetch_status(
        client_cfg_path=client_cfg,
        surge_cache_path=cache_path,
        local_state_path=state_path,
    )
    assert status is not None
    assert status["source"] == "local"
    assert status["services"][0]["status"] == "up"


def test_build_menubar_payload_and_json_cli(monkeypatch, capsys):
    unconfigured = menubar.build_menubar_payload(None, {"telegram_url": "  "})
    assert unconfigured == {
        "ok": False,
        "status": None,
        "telegram_url": None,
        "error": "not_configured",
    }

    sample_status = {
        "generated_at": "13.12 14:05 MSK",
        "generated_ts": 1765623900,
        "source": "k8s-prod",
        "overall": "attention",
        "services": [
            {
                "id": "iproyal-nl-ai",
                "label": "iproyal-nl-ai",
                "role": "AI / Stripe",
                "status": "up",
                "k8s_ok": True,
                "k8s_latency_ms": 48,
                "k8s_detail": "NL",
                "mac_ok": True,
                "mac_latency_ms": 420,
                "mac_fresh": True,
                "mac_detail": "OK",
            }
        ],
        "accounts": [
            {
                "provider": "hostkey",
                "title": "HOSTKEY",
                "severity": "shortfall_early",
                "headline": "450 / 560 ₽ · до 21 дек (8 дн, −110 ₽)",
                "balance": "450.00",
                "currency": "RUB",
                "due": "2026-12-21",
                "required": "560.00",
                "shortfall": "110.00",
                "runway_hours": 192,
                "runway_days": 8,
                "method": "СБП / РФ-карта",
                "pay_url": "https://invapi.hostkey.ru/billing.php",
                "recommended_topup": "1500 ₽ (~3 мес)",
            }
        ],
    }
    monkeypatch.setattr(
        menubar,
        "fetch_status",
        lambda **_kw: (sample_status, {"telegram_url": "https://t.me/outpost_servant_bot"}),
    )
    assert menubar.main(["--json"]) == 0
    captured = json.loads(capsys.readouterr().out)
    assert captured["ok"] is True
    assert captured["telegram_url"] == "https://t.me/outpost_servant_bot"
    assert isinstance(captured["status"]["generated_ts"], float)
    assert isinstance(captured["status"]["services"][0]["k8s_latency_ms"], float)
    assert isinstance(captured["status"]["accounts"][0]["runway_days"], float)
    assert captured["status"]["accounts"][0]["stale"] is False
