"""24/7 Outpost watchdog daemon: HTTP status API, scheduled probes, and Telegram bot."""

from __future__ import annotations

import copy
import html
import importlib
import json
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from . import watchdog_core as core
else:
    try:
        from . import watchdog_core as core
    except ImportError:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        core = importlib.import_module("watchdog_core")

PROBE_INTERVAL_SECONDS = 300.0
BILLING_INTERVAL_SECONDS = 900.0
REFRESH_COOLDOWN_SECONDS = 15.0
MAX_BODY_BYTES = 16384


def log(level: str, message: str, **fields: Any) -> None:
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "message": message,
        **fields,
    }
    sys.stdout.write(json.dumps(record, ensure_ascii=False) + "\n")
    sys.stdout.flush()


class BotApiError(RuntimeError):
    """Telegram Bot API error sanitized so the bot token never leaks."""

    def __init__(self, status_code: int, description: str):
        super().__init__(f"Telegram HTTP {status_code}: {description}")
        self.status_code = status_code
        self.description = description


class TelegramBotClient:
    """Minimal stdlib Telegram Bot API client."""

    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = str(chat_id)

    def _call(
        self,
        method: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        timeout: float = 15.0,
    ) -> Any:
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        data = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            desc = "http error"
            try:
                err_body = json.loads(exc.read().decode("utf-8"))
                if isinstance(err_body, dict) and err_body.get("description"):
                    desc = str(err_body["description"])
            except Exception:
                pass
            raise BotApiError(exc.code, desc) from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            raise BotApiError(0, "network or decode failure") from None

        if not isinstance(body, dict) or body.get("ok") is not True:
            raise BotApiError(0, str(body.get("description") if isinstance(body, dict) else "not ok"))
        return body.get("result")

    def send_message(
        self,
        text: str,
        *,
        reply_markup: Optional[Dict[str, Any]] = None,
        disable_notification: bool = False,
    ) -> int:
        payload: Dict[str, Any] = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "disable_notification": disable_notification,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        res = self._call("sendMessage", payload)
        return int(res["message_id"])

    def edit_message(
        self,
        message_id: int,
        text: str,
        *,
        reply_markup: Optional[Dict[str, Any]] = None,
    ) -> str:
        payload: Dict[str, Any] = {
            "chat_id": self.chat_id,
            "message_id": int(message_id),
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            self._call("editMessageText", payload)
            return "edited"
        except BotApiError as exc:
            desc = exc.description.lower()
            if exc.status_code == 400 and "message is not modified" in desc:
                return "unchanged"
            if exc.status_code == 400 and (
                "message to edit not found" in desc
                or "message_id_invalid" in desc
                or "message can't be edited" in desc
            ):
                return "missing"
            raise

    def pin_message(self, message_id: int, *, disable_notification: bool = True) -> None:
        try:
            self._call(
                "pinChatMessage",
                {
                    "chat_id": self.chat_id,
                    "message_id": int(message_id),
                    "disable_notification": disable_notification,
                },
            )
        except BotApiError as exc:
            log("warn", "Unable to pin dashboard message", code=exc.status_code, detail=exc.description)

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        try:
            payload: Dict[str, Any] = {"callback_query_id": callback_id}
            if text:
                payload["text"] = text[:180]
            self._call("answerCallbackQuery", payload, timeout=8.0)
        except BotApiError as exc:
            log("warn", "Failed to answer callback query", code=exc.status_code, detail=exc.description)

    def get_updates(self, offset: int = 0, timeout: int = 25) -> List[Dict[str, Any]]:
        res = self._call(
            "getUpdates",
            {
                "offset": int(offset),
                "timeout": int(timeout),
                "allowed_updates": ["message", "callback_query"],
            },
            timeout=float(timeout + 10),
        )
        return [item for item in res if isinstance(item, dict)] if isinstance(res, list) else []

    def sync_pinned_dashboard(
        self,
        state: Dict[str, Any],
        html_text: str,
        reply_markup: Dict[str, Any],
        *,
        force_new: bool = False,
    ) -> bool:
        tg = state.setdefault("telegram", {})
        pinned_id = tg.get("pinned_message_id")
        if not force_new and pinned_id is not None:
            if tg.get("last_dashboard_html") == html_text:
                return False
            outcome = self.edit_message(int(pinned_id), html_text, reply_markup=reply_markup)
            if outcome in ("edited", "unchanged"):
                tg["last_dashboard_html"] = html_text
                return outcome == "edited"
            tg["pinned_message_id"] = None

        msg_id = self.send_message(html_text, reply_markup=reply_markup, disable_notification=True)
        self.pin_message(msg_id, disable_notification=True)
        tg["pinned_message_id"] = msg_id
        tg["last_dashboard_html"] = html_text
        return True


class WatchdogController:
    """Thread-safe controller coordinating probes, billing, state, HTTP, and Telegram."""

    def __init__(
        self,
        config: Dict[str, Any],
        state_path: Path,
        bot: Optional[TelegramBotClient] = None,
    ):
        self.config = config
        self.state_path = state_path
        self.watchdog_token = str(config.get("watchdog_token") or "")
        self.bot = bot
        self.state = core.load_state(state_path)
        self.lock = threading.RLock()
        self._tick_lock = threading.Lock()
        self._tg_lock = threading.Lock()

    def get_status(self, now_ts: Optional[float] = None) -> Dict[str, Any]:
        ts = time.time() if now_ts is None else now_ts
        with self.lock:
            accounts = core.evaluate_all_accounts(self.config, self.state, ts)
            return core.build_public_status(self.config, self.state, accounts, ts)

    def _deliver_alerts_and_sync(
        self,
        events: List[Dict[str, Any]],
        public_status: Dict[str, Any],
        *,
        sync_dashboard: bool = True,
        force_new_pin: bool = False,
    ) -> None:
        if self.bot is None:
            return
        with self._tg_lock:
            for event in events:
                try:
                    text, kb = core.render_alert_html(event)
                    self.bot.send_message(text, reply_markup=kb, disable_notification=False)
                except BotApiError as exc:
                    log("error", "Failed to send Telegram alert", detail=exc.description)
            if sync_dashboard:
                dash_html, dash_kb = core.render_dashboard_html(public_status)
                try:
                    with self.lock:
                        changed = self.bot.sync_pinned_dashboard(
                            self.state, dash_html, dash_kb, force_new=force_new_pin
                        )
                        if changed or force_new_pin:
                            core.save_state(self.state_path, self.state)
                except BotApiError as exc:
                    log("error", "Failed to sync pinned dashboard", detail=exc.description)

    def tick(
        self,
        *,
        force_probes: bool = False,
        force_billing: bool = False,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        with self._tick_lock:
            ts = time.time() if now_ts is None else now_ts
            with self.lock:
                run_probes = force_probes or (
                    ts - float(self.state.get("last_probe_at") or 0.0) >= PROBE_INTERVAL_SECONDS
                )
                run_billing = force_billing or (
                    ts - float(self.state.get("last_billing_at") or 0.0) >= BILLING_INTERVAL_SECONDS
                )
                probe_snapshot = copy.deepcopy(self.state)
                bill_snapshot = copy.deepcopy(self.state)

            if run_probes:
                core.probe_all(self.config, probe_snapshot, ts)
            if run_billing:
                core.poll_billing(self.config, bill_snapshot, ts)

            with self.lock:
                if run_probes:
                    services_state = self.state.setdefault("services", {})
                    for svc_id, p_svc in (probe_snapshot.get("services") or {}).items():
                        cur = services_state.get(svc_id, {})
                        services_state[svc_id] = {
                            **cur,
                            "k8s_ok": p_svc.get("k8s_ok"),
                            "k8s_latency_ms": p_svc.get("k8s_latency_ms"),
                            "k8s_checked_at": p_svc.get("k8s_checked_at"),
                            "k8s_detail": p_svc.get("k8s_detail"),
                            "consecutive_failures": p_svc.get("consecutive_failures", 0),
                        }
                    self.state["last_probe_at"] = probe_snapshot["last_probe_at"]

                if run_billing:
                    self.state.setdefault("billing", {})["accounts"] = bill_snapshot["billing"]["accounts"]
                    self.state["last_billing_at"] = bill_snapshot["last_billing_at"]

                accounts = core.evaluate_all_accounts(self.config, self.state, ts)
                events = core.reconcile_alerts(self.config, self.state, accounts, ts)
                public_status = core.build_public_status(self.config, self.state, accounts, ts)
                core.save_state(self.state_path, self.state)

            if run_probes or run_billing or events:
                self._deliver_alerts_and_sync(events, public_status, sync_dashboard=True)
            return public_status

    def refresh(
        self,
        *,
        force_probes: bool = True,
        force_billing: bool = True,
        now_ts: Optional[float] = None,
    ) -> Tuple[Dict[str, Any], bool]:
        ts = time.time() if now_ts is None else now_ts
        with self.lock:
            last_manual = float(self.state.get("last_manual_refresh_at") or 0.0)
            if ts - last_manual < REFRESH_COOLDOWN_SECONDS:
                accounts = core.evaluate_all_accounts(self.config, self.state, ts)
                return core.build_public_status(self.config, self.state, accounts, ts), False
            self.state["last_manual_refresh_at"] = ts
            core.save_state(self.state_path, self.state)
        status = self.tick(force_probes=force_probes, force_billing=force_billing, now_ts=ts)
        return status, True

    def ingest_mac_report(
        self,
        payload: Dict[str, Any],
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = time.time() if now_ts is None else now_ts
        with self.lock:
            prev_eff = {
                str(t["id"]): core.effective_service_status(
                    (self.state.get("services") or {}).get(str(t["id"]), {}), ts
                )
                for t in (self.config.get("services") or [])
            }
            core.apply_mac_report(self.state, payload, ts)
            accounts = core.evaluate_all_accounts(self.config, self.state, ts)
            events = core.reconcile_alerts(self.config, self.state, accounts, ts)
            public_status = core.build_public_status(self.config, self.state, accounts, ts)
            new_eff = {s["id"]: s["status"] for s in public_status["services"]}
            core.save_state(self.state_path, self.state)

        changed = bool(events) or (prev_eff != new_eff)
        if changed:
            self._deliver_alerts_and_sync(events, public_status, sync_dashboard=True)
        return public_status

    def snooze_provider(self, provider: str, hours: int = 24, now_ts: Optional[float] = None) -> bool:
        ts = time.time() if now_ts is None else now_ts
        with self.lock:
            if provider not in (self.state.get("billing") or {}).get("accounts", {}):
                return False
            rec = self.state.setdefault("billing_alerts", {}).setdefault(
                provider,
                {"stage": "ok", "last_sent_at": 0.0, "snooze_until": 0.0, "card_due_notified": None},
            )
            rec["snooze_until"] = ts + hours * 3600
            core.save_state(self.state_path, self.state)
        return True

    def handle_telegram_update(self, update: Dict[str, Any]) -> None:
        if self.bot is None:
            return
        if "callback_query" in update and isinstance(update["callback_query"], dict):
            cb = update["callback_query"]
            cb_id = str(cb.get("id") or "")
            msg = cb.get("message") or {}
            chat_id = str((msg.get("chat") or {}).get("id") or "")
            if chat_id != self.bot.chat_id:
                log("warn", "Ignored Telegram callback from unauthorized chat")
                return
            data = str(cb.get("data") or "")
            if data == "refresh":
                self.bot.answer_callback(cb_id, "🔄 Запускаю проверку…")
                status, ran = self.refresh(force_probes=True, force_billing=True)
                if not ran:
                    self._deliver_alerts_and_sync([], status, sync_dashboard=True)
            elif data == "pay_cards":
                self.bot.answer_callback(cb_id, "")
                pay_html, pay_kb = core.render_pay_cards_html(self.get_status())
                self.bot.send_message(pay_html, reply_markup=pay_kb)
            elif data.startswith("check:"):
                prov = data.split(":", 1)[1]
                self.bot.answer_callback(cb_id, "🔄 Проверяю баланс…")
                status = self.tick(force_probes=False, force_billing=True)
                acc = next((a for a in status["accounts"] if a["provider"] == prov), None)
                if acc:
                    self.bot.send_message(
                        f"💳 <b>{html.escape(acc['title'])}</b>: {html.escape(acc['headline'])}"
                    )
            elif data.startswith("snooze:"):
                parts = data.split(":")
                prov = parts[1] if len(parts) > 1 else ""
                hours = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 24
                self.snooze_provider(prov, hours=hours)
                self.bot.answer_callback(cb_id, f"🔕 Напоминания для {prov} на паузе {hours}ч")
            else:
                self.bot.answer_callback(cb_id, "Неизвестная команда")
            return

        if "message" in update and isinstance(update["message"], dict):
            msg = update["message"]
            chat_id = str((msg.get("chat") or {}).get("id") or "")
            if chat_id != self.bot.chat_id:
                log("warn", "Ignored Telegram message from unauthorized chat")
                return
            text = str(msg.get("text") or "").strip()
            cmd = text.split()[0].split("@")[0].lower() if text else ""
            if cmd in ("/start", "/pin"):
                status = self.get_status()
                self._deliver_alerts_and_sync([], status, sync_dashboard=True, force_new_pin=True)
            elif cmd == "/status":
                status = self.get_status()
                dash_html, dash_kb = core.render_dashboard_html(status)
                self.bot.send_message(dash_html, reply_markup=dash_kb)
            elif cmd == "/check":
                status, _ = self.refresh(force_probes=True, force_billing=True)
                dash_html, dash_kb = core.render_dashboard_html(status)
                self.bot.send_message(dash_html, reply_markup=dash_kb)
            elif cmd == "/pay":
                pay_html, pay_kb = core.render_pay_cards_html(self.get_status())
                self.bot.send_message(pay_html, reply_markup=pay_kb)


def create_http_server(
    controller: WatchdogController,
    host: str = "0.0.0.0",
    port: int = 8080,
) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status_code: int, payload: Dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _authorize(self) -> Optional[str]:
            path = urlsplit(self.path).path
            parts = [p for p in path.split("/") if p]
            if len(parts) != 3 or parts[0] != "watchdog":
                self._send_json(404, {"error": "not found"})
                return None
            _, token, action = parts
            if not core.constant_time_equal(token, controller.watchdog_token):
                self._send_json(403, {"error": "forbidden"})
                return None
            return action

        def do_GET(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            if path == "/healthz":
                self._send_json(200, {"ok": True})
                return
            action = self._authorize()
            if action is None:
                return
            if action == "status":
                self._send_json(200, controller.get_status())
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            action = self._authorize()
            if action is None:
                return
            if action == "refresh":
                status, ran = controller.refresh()
                self._send_json(200, {**status, "refreshed": ran})
                return
            if action == "mac-report":
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    self._send_json(400, {"error": "invalid content-length"})
                    return
                if length <= 0 or length > MAX_BODY_BYTES:
                    self._send_json(413 if length > MAX_BODY_BYTES else 400, {"error": "invalid body size"})
                    return
                try:
                    raw = self.rfile.read(length)
                    payload = json.loads(raw.decode("utf-8"))
                    if not isinstance(payload, dict):
                        raise ValueError("object required")
                except (UnicodeDecodeError, ValueError):
                    self._send_json(400, {"error": "invalid json"})
                    return
                status = controller.ingest_mac_report(payload)
                self._send_json(200, status)
                return
            self._send_json(404, {"error": "not found"})

    return ThreadingHTTPServer((host, port), Handler)


def _scheduler_loop(controller: WatchdogController, stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        try:
            controller.tick()
        except Exception as exc:
            log("error", "Scheduler tick error", error=type(exc).__name__)
        stop_event.wait(30.0)


def _telegram_poll_loop(controller: WatchdogController, stop_event: threading.Event) -> None:
    if controller.bot is None:
        return
    backoff = 2.0
    while not stop_event.is_set():
        with controller.lock:
            offset = int((controller.state.get("telegram") or {}).get("update_offset") or 0)
        try:
            updates = controller.bot.get_updates(offset=offset, timeout=25)
            backoff = 2.0
            for update in updates:
                uid = int(update.get("update_id") or 0)
                if uid >= offset:
                    with controller.lock:
                        controller.state.setdefault("telegram", {})["update_offset"] = uid + 1
                        core.save_state(controller.state_path, controller.state)
                    offset = uid + 1
                try:
                    controller.handle_telegram_update(update)
                except Exception as exc:
                    log("error", "Error handling Telegram update", error=type(exc).__name__)
        except BotApiError as exc:
            log("warn", "Telegram getUpdates error", code=exc.status_code, detail=exc.description)
            stop_event.wait(backoff)
            backoff = min(30.0, backoff * 2.0)
        except Exception as exc:
            log("error", "Unexpected Telegram polling error", error=type(exc).__name__)
            stop_event.wait(backoff)
            backoff = min(30.0, backoff * 2.0)


def load_config(path: Path) -> Dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data.get("watchdog_token"):
        raise ValueError("Invalid watchdog config.json")
    return data


def main() -> int:
    config_path = Path(os.getenv("OUTPOST_WATCHDOG_CONFIG", "/run/outpost-watchdog/config.json"))
    state_path = Path(os.getenv("OUTPOST_WATCHDOG_STATE", "/var/lib/outpost/state.json"))
    port = int(os.getenv("PORT", "8080"))

    config = load_config(config_path)
    tg_cfg = config.get("telegram") or {}
    bot = (
        TelegramBotClient(str(tg_cfg["bot_token"]), str(tg_cfg["chat_id"]))
        if tg_cfg.get("bot_token") and tg_cfg.get("chat_id")
        else None
    )
    controller = WatchdogController(config, state_path, bot=bot)
    httpd = create_http_server(controller, host="0.0.0.0", port=port)
    stop_event = threading.Event()

    def _handle_sig(_signum: int, _frame: Any) -> None:
        stop_event.set()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    sched = threading.Thread(
        target=_scheduler_loop, args=(controller, stop_event), name="scheduler", daemon=True
    )
    poller = threading.Thread(
        target=_telegram_poll_loop, args=(controller, stop_event), name="tg-poll", daemon=True
    )
    sched.start()
    poller.start()

    log("info", "Outpost watchdog listening", port=port, services=len(config.get("services") or []))
    try:
        httpd.serve_forever()
    finally:
        stop_event.set()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
