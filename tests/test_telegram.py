import json

import pytest
import responses
from outpost.billing import telegram

TOKEN = "123:test"
URL = f"https://api.telegram.org/bot{TOKEN}/sendMessage"


def event(kind):
    return {
        "event": kind,
        "provider": "timeweb",
        "balance": "10",
        "currency": "USD",
        "required": "12",
        "basis": "seven_days",
        "shortfall": "2",
        "due": None,
    }


@responses.activate
def test_pending_events_resume_after_partial_delivery():
    events = [event("low_balance"), event("recovered")]
    events[1].update(balance="14", shortfall="0")
    saved = []

    def checkpoint():
        saved.append([e.get("telegram_message_id") for e in events])

    responses.post(URL, json={"ok": True, "result": {"message_id": 41}})
    responses.post(URL, status=429, json={"ok": False, "description": "private error detail"})
    with pytest.raises(telegram.TelegramError, match="HTTP 429") as error:
        telegram.deliver(events, TOKEN, "-123", checkpoint)
    assert TOKEN not in str(error.value)
    assert "private" not in str(error.value)
    assert saved == [[41, None]]

    responses.post(URL, json={"ok": True, "result": {"message_id": 42}})
    assert telegram.deliver(events, TOKEN, "-123", checkpoint) == 1
    assert telegram.deliver(events, TOKEN, "-123", checkpoint) == 0
    assert saved == [[41, None], [41, 42]]
    assert len(responses.calls) == 3
    low = responses.calls[0].request.body
    recovered = responses.calls[2].request.body
    assert isinstance(low, bytes) and isinstance(recovered, bytes)
    assert json.loads(low) == {
        "chat_id": "-123",
        "parse_mode": "MarkdownV2",
        "text": "*Outpost · Timeweb · Low balance*\n\nShortfall: *2 USD*\nAvailable: 10 USD\n"
        "Seven days of service: 12 USD",
    }
    assert json.loads(recovered)["text"].startswith("*Outpost · Timeweb · Balance recovered*\n\nAvailable:")


def test_telegram_escapes_provider_money_and_date():
    item = event("low_balance")
    item.update(provider=r"A_[x]*\ops", balance="-1.50", basis="next_renewal", due="2026-12-21")
    text = telegram.message(item)
    assert text.startswith(r"*Outpost · A\_\[x\]\*\\ops · Low balance*")
    assert r"Available: \-1\.50 USD" in text
    assert r"Renewal due 2026\-12\-21: 12 USD" in text
    item.update(event="recovered", basis="card_renewal")
    assert telegram.message(item).endswith(r"billed to a card\.")


@responses.activate
def test_rejected_ack_keeps_event_pending():
    item = event("low_balance")
    responses.post(URL, json={"ok": False})
    with pytest.raises(telegram.TelegramError):
        telegram.deliver([item], TOKEN, "17", lambda: pytest.fail("unexpected checkpoint"))
    assert "telegram_message_id" not in item


def test_sops_telegram_configuration(monkeypatch):
    monkeypatch.setattr(telegram.crypto, "decrypt", lambda path: "TELEGRAM_CHAT_ID: ''\n")
    assert telegram.destination() is None
    monkeypatch.setattr(telegram.crypto, "decrypt", lambda path: f"TELEGRAM_BOT_TOKEN: {TOKEN}\n")
    with pytest.raises(telegram.TelegramError, match="CHAT_ID"):
        telegram.destination()
    monkeypatch.setattr(
        telegram.crypto, "decrypt", lambda path: f"TELEGRAM_BOT_TOKEN: {TOKEN}\nTELEGRAM_CHAT_ID: -123"
    )
    assert telegram.destination() == (TOKEN, "-123")
