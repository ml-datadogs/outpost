"""macOS SwiftBar menubar plugin for Outpost proxy status and billing runway."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import watchdog_core as core

DEFAULT_SURGE_CLI = Path("/Applications/Surge.app/Contents/Applications/surge-cli")
DEFAULT_CLIENT_CONFIG = Path.home() / ".config" / "outpost" / "watchdog-client.json"
DEFAULT_LOCAL_CONFIG = Path.home() / ".config" / "outpost" / "watchdog-local.json"
DEFAULT_LOCAL_STATE = Path.home() / ".config" / "outpost" / "local-watchdog-state.json"
DEFAULT_SURGE_CACHE = Path.home() / ".config" / "outpost" / "surge-probe-cache.json"

SURGE_POLICIES: Tuple[str, ...] = ("warsaw-snell", "singapore-snell", "iproyal-nl-direct")
SURGE_CACHE_TTL = 360.0
LOCAL_PROBE_TTL = 180.0
LOCAL_BILLING_TTL = 900.0


def client_config_path() -> Path:
    override = os.getenv("OUTPOST_WATCHDOG_CLIENT_CONFIG")
    return Path(os.path.expanduser(override)) if override else DEFAULT_CLIENT_CONFIG


def load_json_file(path: Path) -> Optional[Dict[str, Any]]:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _probe_one_surge_policy(surge_cli: Path, policy: str, timeout: float = 6.0) -> Tuple[str, Dict[str, Any]]:
    try:
        proc = subprocess.run(
            [str(surge_cli), "--raw", "test-policy", policy],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return policy, {"ok": False, "latency_ms": None, "detail": "Timeout"}
    except OSError as exc:
        return policy, {"ok": False, "latency_ms": None, "detail": str(exc)}

    combined = f"{proc.stdout}\n{proc.stderr}".strip()
    if "not running" in combined.lower():
        return policy, {"_surge_stopped": True}

    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return policy, {"ok": False, "latency_ms": None, "detail": "surge-cli err"}

    entry = data.get(policy) if isinstance(data, dict) else None
    if not isinstance(entry, dict):
        return policy, {"ok": False, "latency_ms": None, "detail": "unexpected output"}
    if "error" in entry:
        return policy, {"ok": False, "latency_ms": None, "detail": str(entry["error"])}
    lat = entry.get("available")
    if not isinstance(lat, (int, float)):
        lat = entry.get("tcp")
    return policy, {
        "ok": True,
        "latency_ms": float(lat) if isinstance(lat, (int, float)) else None,
        "detail": "OK",
    }


def probe_surge_policies(
    surge_cli: Path = DEFAULT_SURGE_CLI,
    policies: Tuple[str, ...] = SURGE_POLICIES,
) -> Dict[str, Dict[str, Any]]:
    if not surge_cli.exists():
        return {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(policies)) as pool:
        rows = list(pool.map(lambda p: _probe_one_surge_policy(surge_cli, p), policies))
    out: Dict[str, Dict[str, Any]] = {}
    for policy, obs in rows:
        if obs.get("_surge_stopped"):
            return {}
        out[policy] = obs
    return out


def get_surge_report(
    *,
    force_probe: bool = False,
    cache_path: Path = DEFAULT_SURGE_CACHE,
    surge_cli: Path = DEFAULT_SURGE_CLI,
    now_ts: Optional[float] = None,
) -> Tuple[Dict[str, Dict[str, Any]], bool]:
    ts = time.time() if now_ts is None else now_ts
    cached = load_json_file(cache_path) or {}
    checked_at = float(cached.get("checked_at") or 0.0)
    policies = cached.get("policies")
    if not force_probe and isinstance(policies, dict) and policies and (ts - checked_at) < SURGE_CACHE_TTL:
        return policies, False

    fresh = probe_surge_policies(surge_cli=surge_cli)
    if fresh:
        core.save_state(cache_path, {"checked_at": ts, "policies": fresh})
        return fresh, True
    return (policies if isinstance(policies, dict) else {}), False


def _remote_request(
    base_url: str,
    token: str,
    action: str,
    *,
    method: str = "GET",
    body: Optional[Dict[str, Any]] = None,
    timeout: float = 12.0,
) -> Optional[Dict[str, Any]]:
    url = f"{base_url.rstrip('/')}/watchdog/{token}/{action}"
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(url, data=raw, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8"))
            return data if isinstance(data, dict) else None
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError):
        return None


def _local_fallback_status(
    local_config_path: Path,
    local_state_path: Path,
    surge_policies: Dict[str, Dict[str, Any]],
    *,
    force: bool = False,
    now_ts: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    config = load_json_file(local_config_path)
    if not config:
        return None
    ts = time.time() if now_ts is None else now_ts
    state = core.load_state(local_state_path)
    if surge_policies:
        core.apply_mac_report(state, {"policies": surge_policies}, ts)
    if force or (ts - float(state.get("last_probe_at") or 0.0)) >= LOCAL_PROBE_TTL:
        core.probe_all(config, state, ts)
    if force or (ts - float(state.get("last_billing_at") or 0.0)) >= LOCAL_BILLING_TTL:
        core.poll_billing(config, state, ts)
    core.save_state(local_state_path, state)
    accounts = core.evaluate_all_accounts(config, state, ts)
    return core.build_public_status(config, state, accounts, ts, source="local")


def fetch_status(
    *,
    force: bool = False,
    probe_surge: bool = False,
    client_cfg_path: Optional[Path] = None,
    surge_cache_path: Path = DEFAULT_SURGE_CACHE,
    local_state_path: Path = DEFAULT_LOCAL_STATE,
    surge_cli: Path = DEFAULT_SURGE_CLI,
    now_ts: Optional[float] = None,
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    ts = time.time() if now_ts is None else now_ts
    cfg_path = client_cfg_path or client_config_path()
    client_cfg = load_json_file(cfg_path) or {}

    surge_policies, probed_now = get_surge_report(
        force_probe=(force or probe_surge),
        cache_path=surge_cache_path,
        surge_cli=surge_cli,
        now_ts=ts,
    )

    remote_url = str(client_cfg.get("watchdog_url") or "")
    remote_token = str(client_cfg.get("watchdog_token") or "")
    status: Optional[Dict[str, Any]] = None
    if remote_url and remote_token:
        if surge_policies and (probed_now or force):
            status = _remote_request(
                remote_url,
                remote_token,
                "mac-report",
                method="POST",
                body={"policies": surge_policies},
                timeout=8.0,
            )
        if force:
            refreshed = _remote_request(
                remote_url,
                remote_token,
                "refresh",
                method="POST",
                body={},
                timeout=18.0,
            )
            if refreshed is not None:
                status = refreshed
        if status is None:
            status = _remote_request(remote_url, remote_token, "status", method="GET", timeout=8.0)

    if status is None:
        local_cfg = Path(os.path.expanduser(str(client_cfg.get("local_config_path") or DEFAULT_LOCAL_CONFIG)))
        status = _local_fallback_status(
            local_cfg,
            local_state_path,
            surge_policies,
            force=force,
            now_ts=ts,
        )

    return status, client_cfg


def _bar_title(status: Dict[str, Any]) -> str:
    services = status.get("services") or []
    accounts = status.get("accounts") or []
    down_n = sum(1 for s in services if s.get("status") == "down")
    ru_n = sum(1 for s in services if s.get("status") == "ru_blocked")

    crit_bill = any(a.get("severity") in ("depleted", "critical_24h") for a in accounts)
    warn3_bill = any(a.get("severity") == "warn_3d" for a in accounts)
    attn_days = [
        float(a["runway_days"])
        for a in accounts
        if a.get("severity") in ("warn_7d", "shortfall_early", "card_heads_up")
        and isinstance(a.get("runway_days"), (int, float))
    ]
    attn_bill = any(a.get("severity") in ("warn_7d", "shortfall_early", "card_heads_up") for a in accounts)

    overall = status.get("overall")
    if overall == "critical":
        parts = []
        if down_n:
            parts.append(f"{down_n}⚠️")
        if crit_bill:
            parts.append("💳")
        suffix = f" · {' '.join(parts)}" if parts else ""
        return f"🔴 Outpost{suffix}"
    if overall == "warning":
        parts = []
        if ru_n:
            parts.append("РФ⚠️")
        if warn3_bill:
            parts.append("💳 3д")
        suffix = f" · {' '.join(parts)}" if parts else ""
        return f"🟠 Outpost{suffix}"
    if overall == "attention" or attn_bill:
        if attn_days:
            return f"🟡 Outpost · 💳 {max(0, int(round(min(attn_days))))}д"
        return "🟡 Outpost · 💳"
    return "🟢 Outpost"


def _svc_emoji(status: str) -> str:
    return {"up": "🟢", "ru_blocked": "🟠", "degraded": "🟠", "down": "🔴"}.get(status, "⚪")


def _acc_emoji(severity: str) -> str:
    return {
        "ok": "🟢",
        "card_heads_up": "🟡",
        "shortfall_early": "🟡",
        "warn_7d": "🟡",
        "warn_3d": "🟠",
        "critical_24h": "🔴",
        "depleted": "🔴",
        "stale": "⚪",
    }.get(severity, "⚪")


def render_swiftbar(
    status: Optional[Dict[str, Any]],
    plugin_script: str,
    *,
    telegram_url: Optional[str] = None,
) -> str:
    if not status:
        lines = [
            "⚪ Outpost",
            "---",
            "Не настроено: выполните outpost watchdog sync-k8s",
            f"🔄 Повторить | bash={plugin_script} param1=--force terminal=false refresh=true",
        ]
        return "\n".join(lines)

    lines: List[str] = [_bar_title(status), "---"]
    source = status.get("source")
    src_label = "k8s-prod 24/7" if source == "k8s-prod" else "локально (до деплоя k8s)"
    lines.append(f"Источник: {src_label} · {status.get('generated_at', '')}")
    lines.append("---")
    lines.append("📡 Прокси и выходы")

    for svc in status.get("services") or []:
        emoji = _svc_emoji(str(svc.get("status") or "unknown"))
        label = svc.get("label") or svc.get("id")
        role = f" ({svc['role']})" if svc.get("role") else ""
        details = []
        if svc.get("k8s_latency_ms") is not None:
            details.append(f"{int(round(svc['k8s_latency_ms']))} ms")
        if svc.get("mac_fresh"):
            if svc.get("mac_ok") is True and svc.get("mac_latency_ms") is not None:
                details.append(f"Surge {int(round(svc['mac_latency_ms']))} ms")
            elif svc.get("mac_ok") is False:
                details.append(f"РФ: {svc.get('mac_detail') or 'сбой'}")
        if svc.get("status") == "down" and svc.get("k8s_detail"):
            details.append(str(svc["k8s_detail"]))
        elif svc.get("k8s_detail") and "/" in str(svc["k8s_detail"]):
            details.append(str(svc["k8s_detail"]))
        meta = f" — {', '.join(details)}" if details else ""
        lines.append(f"{emoji} {label}{role}{meta}")

    lines.append("---")
    lines.append("💳 Балансы и оплата (клик → оплатить)")
    for acc in status.get("accounts") or []:
        emoji = _acc_emoji(str(acc.get("severity") or "stale"))
        line = f"{emoji} {acc['title']}: {acc['headline']} ({acc['method']})"
        pay_url = acc.get("pay_url")
        if pay_url:
            line += f" | href={pay_url}"
        lines.append(line)
        if acc.get("recommended_topup") and acc.get("severity") != "ok":
            sub = f"-- рек. {acc['recommended_topup']}"
            if pay_url:
                sub += f" | href={pay_url}"
            lines.append(sub)

    lines.append("---")
    lines.append(f"🔄 Проверить всё сейчас | bash={plugin_script} param1=--force terminal=false refresh=true")
    lines.append(
        f"🧪 Перепроверить Surge (РФ) | bash={plugin_script} param1=--probe-surge terminal=false refresh=true"
    )
    if telegram_url:
        lines.append(f"✈️ Открыть бота в Telegram | href={telegram_url}")
    return "\n".join(lines)


def build_menubar_payload(
    status: Optional[Dict[str, Any]],
    client_cfg: Dict[str, Any],
) -> Dict[str, Any]:
    """Normalize status and client metadata for native OutpostBar JSON decoding."""
    tg_url = client_cfg.get("telegram_url")
    telegram_url = str(tg_url) if isinstance(tg_url, str) and tg_url.strip() else None
    if not status:
        return {
            "ok": False,
            "status": None,
            "telegram_url": telegram_url,
            "error": "not_configured",
        }

    services: List[Dict[str, Any]] = []
    for svc in status.get("services") or []:
        k8s_lat = svc.get("k8s_latency_ms")
        mac_lat = svc.get("mac_latency_ms")
        services.append(
            {
                "id": str(svc.get("id") or ""),
                "label": str(svc.get("label") or svc.get("id") or ""),
                "role": str(svc.get("role") or ""),
                "status": str(svc.get("status") or "unknown"),
                "k8s_ok": svc.get("k8s_ok") if isinstance(svc.get("k8s_ok"), bool) else None,
                "k8s_latency_ms": float(k8s_lat) if isinstance(k8s_lat, (int, float)) else None,
                "k8s_detail": str(svc["k8s_detail"]) if svc.get("k8s_detail") is not None else None,
                "mac_ok": svc.get("mac_ok") if isinstance(svc.get("mac_ok"), bool) else None,
                "mac_latency_ms": float(mac_lat) if isinstance(mac_lat, (int, float)) else None,
                "mac_fresh": bool(svc.get("mac_fresh")),
                "mac_detail": str(svc["mac_detail"]) if svc.get("mac_detail") is not None else None,
            }
        )

    accounts: List[Dict[str, Any]] = []
    for acc in status.get("accounts") or []:
        r_hours = acc.get("runway_hours")
        r_days = acc.get("runway_days")
        accounts.append(
            {
                "provider": str(acc.get("provider") or ""),
                "title": str(acc.get("title") or acc.get("provider") or ""),
                "severity": str(acc.get("severity") or "stale"),
                "headline": str(acc.get("headline") or ""),
                "balance": str(acc["balance"]) if acc.get("balance") is not None else None,
                "currency": str(acc.get("currency") or ""),
                "due": str(acc["due"]) if acc.get("due") is not None else None,
                "required": str(acc["required"]) if acc.get("required") is not None else None,
                "shortfall": str(acc["shortfall"]) if acc.get("shortfall") is not None else None,
                "runway_hours": float(r_hours) if isinstance(r_hours, (int, float)) else None,
                "runway_days": float(r_days) if isinstance(r_days, (int, float)) else None,
                "method": str(acc.get("method") or ""),
                "pay_url": str(acc.get("pay_url") or ""),
                "recommended_topup": str(acc.get("recommended_topup") or ""),
                "stale": bool(acc.get("stale")),
            }
        )

    gen_ts = status.get("generated_ts")
    normalized_status = {
        "generated_at": str(status.get("generated_at") or ""),
        "generated_ts": float(gen_ts) if isinstance(gen_ts, (int, float)) else 0.0,
        "source": str(status.get("source") or "local"),
        "overall": str(status.get("overall") or "ok"),
        "services": services,
        "accounts": accounts,
    }
    return {
        "ok": True,
        "status": normalized_status,
        "telegram_url": telegram_url,
        "error": None,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Outpost status bridge for macOS menubar.")
    parser.add_argument("--force", action="store_true", help="Force refresh probes and billing")
    parser.add_argument("--probe-surge", action="store_true", help="Re-test Surge policies immediately")
    parser.add_argument("--json", action="store_true", help="Output normalized JSON for OutpostBar.app")
    parser.add_argument("--plugin-script", default="", help="Path to plugin script for text rendering")
    args = parser.parse_args(argv)

    status, client_cfg = fetch_status(force=args.force, probe_surge=args.probe_surge)
    if args.json:
        payload = build_menubar_payload(status, client_cfg)
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        return 0

    script_path = args.plugin_script or "outpost-menubar"
    sys.stdout.write(
        render_swiftbar(
            status,
            script_path,
            telegram_url=client_cfg.get("telegram_url"),
        )
        + "\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
