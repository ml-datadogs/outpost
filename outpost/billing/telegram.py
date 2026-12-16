"""Deliver balance transitions through the Telegram Bot API."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Optional

import requests
import yaml

from .. import crypto
from ..config import settings


class TelegramError(RuntimeError):
    """Safe to display in public logs."""


def destination() -> Optional[tuple[str, str]]:
    path = settings.state_dir / "billing-tokens.enc.yaml"
    try:
        values = yaml.safe_load(crypto.decrypt(path))
    except (OSError, crypto.SopsError, yaml.YAMLError):
        raise TelegramError("Unable to read encrypted Telegram configuration.") from None
    if not isinstance(values, dict):
        raise TelegramError("Invalid encrypted Telegram configuration.")
    token = values.get("TELEGRAM_BOT_TOKEN")
    chat = values.get("TELEGRAM_CHAT_ID")
    if not token and not chat:
        return None
    if not isinstance(token, str) or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise TelegramError("Check TELEGRAM_BOT_TOKEN in the encrypted file.")
    if not re.fullmatch(r"-?[1-9][0-9]*|@[A-Za-z0-9_]+", str(chat)):
        raise TelegramError("Check TELEGRAM_CHAT_ID in the encrypted file.")
    return token, str(chat)


def _markdown_text(text: str) -> str:
    """Escape literal text outside Telegram MarkdownV2 formatting entities."""
    reserved = "\\_*[]()~`>#+-=|{}.!"
    return "".join("\\" + character if character in reserved else character for character in text)


def message(event: dict) -> str:
    name = {"hostkey": "HOSTKEY", "timeweb": "Timeweb", "iproyal": "IPRoyal"}.get(
        event["provider"], event["provider"]
    )
    low = event["event"] == "low_balance"
    title = "Low balance" if low else "Balance recovered"
    unit = event["currency"]
    lines = [f"*{_markdown_text(f'Outpost · {name} · {title}')}*", ""]
    if low:
        shortfall = _markdown_text(f"{event['shortfall']} {unit}")
        lines.append(f"Shortfall: *{shortfall}*")
    lines.append(_markdown_text(f"Available: {event['balance']} {unit}"))
    if event["basis"] == "seven_days":
        lines.append(_markdown_text(f"Seven days of service: {event['required']} {unit}"))
    elif event["basis"] == "card_renewal":
        lines.append(_markdown_text("The next renewal is billed to a card."))
    else:
        lines.append(_markdown_text(f"Renewal due {event['due']}: {event['required']} {unit}"))
    return "\n".join(lines)


def send(token: str, chat: str, event: dict) -> int:
    # Exceptions and response bodies may contain the bot token or private chat details.
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": message(event), "parse_mode": "MarkdownV2"},
            timeout=15,
            allow_redirects=False,
        )
        if response.status_code != 200:
            raise TelegramError(f"Telegram returned HTTP {response.status_code}.")
        data = response.json()
        result = data.get("result") if isinstance(data, dict) and data.get("ok") is True else None
        message_id = result.get("message_id") if isinstance(result, dict) else None
        if type(message_id) is not int or message_id <= 0:
            raise TelegramError("Telegram did not acknowledge the message.")
        return message_id
    except (requests.RequestException, ValueError):
        raise TelegramError("Telegram delivery could not be confirmed.") from None


def deliver(events: list, token: str, chat: str, checkpoint: Callable[[], None]) -> int:
    sent = 0
    for event in events:
        if "telegram_message_id" in event:
            continue
        event["telegram_message_id"] = send(token, chat, event)
        checkpoint()
        sent += 1
    return sent
