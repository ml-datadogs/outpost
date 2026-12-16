"""Evaluate home and cellular samples without accessing the inventory."""

from __future__ import annotations

from datetime import date, datetime
from typing import Optional
from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo("Europe/Moscow")


def home_slots(rows, now: int) -> dict[int, bool]:
    # Use the last 288 completed quarter hours. Keep the first attempt per slot.
    end = now // 900
    slots = {}
    for r in rows:
        slot = r["stamp"] // 900
        if r["network"] == "home" and end - 288 <= slot < end:
            slots.setdefault(slot, bool(r["ok"]))
    return slots


def qualification(rows, now: int) -> Optional[str]:
    home = [r for r in rows if r["network"] == "home"]
    if not home or now - home[0]["stamp"] < 72 * 3600:
        return "Pilot duration below 72 hours"
    slots = home_slots(home, now)
    if len(slots) < 260 or sum(slots.values()) * 100 < 99 * len(slots):
        return f"Home gate: {sum(slots.values())}/{len(slots)} successful, {len(slots)}/288 observed"
    if not home[-1]["ok"] or now - home[-1]["stamp"] > 1800:
        return "Fresh successful home sample required"
    mobile = [r for r in rows if r["network"] == "mobile" and 0 <= now - r["stamp"] <= 72 * 3600]
    if not mobile or not mobile[-1]["ok"] or now - mobile[-1]["stamp"] > 86400:
        return "Fresh successful cellular test required"
    periods: dict = {}
    for r in mobile:
        local = datetime.fromtimestamp(r["stamp"], MOSCOW)
        periods.setdefault(local.date(), {})[local.hour >= 12] = r["ok"]
    if sum(len(halves) == 2 and all(halves.values()) for halves in periods.values()) < 3:
        return "Morning and evening cellular tests required on three days"
    return None


def date_at(ts: int) -> date:
    return datetime.fromtimestamp(ts, MOSCOW).date()
