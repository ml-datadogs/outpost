"""Pure-stdlib core engine for Outpost 24/7 proxy monitoring and billing runway."""

from __future__ import annotations

import base64
import concurrent.futures
import hmac
import html
import json
import os
import socket
import ssl
import statistics
import struct
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

MSK = timezone(timedelta(hours=3), "MSK")

DEFAULT_PLAYBOOKS: Dict[str, Dict[str, str]] = {
    "timeweb": {
        "title": "Timeweb Cloud",
        "method": "СБП / РФ-карта",
        "pay_url": "https://timeweb.cloud/my/finances",
        "recommended_topup": "1500 ₽ (~1 мес)",
    },
    "hostkey": {
        "title": "HOSTKEY",
        "method": "СБП / РФ-карта",
        "pay_url": "https://invapi.hostkey.ru/billing.php",
        "recommended_topup": "1500 ₽ (~3 мес)",
    },
    "iproyal": {
        "title": "IPRoyal",
        "method": "Зарубежная Visa (автосписание)",
        "pay_url": "https://dashboard.iproyal.com/deposit",
        "recommended_topup": "$20 на карте Visa",
    },
}

_MONTHS_RU = {
    1: "янв",
    2: "фев",
    3: "мар",
    4: "апр",
    5: "май",
    6: "июн",
    7: "июл",
    8: "авг",
    9: "сен",
    10: "окт",
    11: "ноя",
    12: "дек",
}

_ACTIVE_ALERT_STAGES = {
    "depleted",
    "critical_24h",
    "warn_3d",
    "warn_7d",
    "shortfall_early",
}


def default_state() -> Dict[str, Any]:
    return {
        "version": 1,
        "services": {},
        "service_alerts": {},
        "billing": {"accounts": {}},
        "billing_alerts": {},
        "telegram": {
            "pinned_message_id": None,
            "last_dashboard_html": None,
            "update_offset": 0,
        },
        "last_probe_at": 0.0,
        "last_billing_at": 0.0,
        "last_manual_refresh_at": 0.0,
    }


def load_state(path: Path) -> Dict[str, Any]:
    base = default_state()
    if not path.exists():
        return base
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return base
    if not isinstance(loaded, dict):
        return base
    for key, val in base.items():
        if key not in loaded or not isinstance(loaded[key], type(val)):
            loaded[key] = val
    if not isinstance(loaded["billing"].get("accounts"), dict):
        loaded["billing"]["accounts"] = {}
    return loaded


def save_state(path: Path, state: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, indent=2, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(prefix=".state-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


# --------------------------------------------------------------------------- helpers
def _safe_error(exc: Exception) -> str:
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, ssl.SSLError):
        return "tls_error"
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    return type(exc).__name__


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise ConnectionError("unexpected EOF")
        buf.extend(chunk)
    return bytes(buf)


def _recv_until(sock: socket.socket, marker: bytes, limit: int = 16384) -> bytes:
    buf = bytearray()
    while marker not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) >= limit:
            break
    return bytes(buf)


def _read_all(sock: socket.socket, limit: int = 65536) -> bytes:
    buf = bytearray()
    while len(buf) < limit:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def _parse_trace(text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _http_trace_over_socket(
    sock: socket.socket,
    expected_host: str,
    verify_exit_ip: bool = True,
) -> Tuple[bool, str]:
    ctx = ssl.create_default_context()
    with ctx.wrap_socket(sock, server_hostname="1.1.1.1") as tls_sock:
        tls_sock.sendall(b"GET /cdn-cgi/trace HTTP/1.1\r\nHost: 1.1.1.1\r\nConnection: close\r\n\r\n")
        raw = _read_all(tls_sock)
    header, _, body = raw.decode("utf-8", "replace").partition("\r\n\r\n")
    first_line = header.splitlines()[0] if header else ""
    parts = first_line.split()
    if len(parts) < 2 or parts[1] != "200":
        return False, f"trace HTTP {parts[1] if len(parts) > 1 else 'err'}"
    trace = _parse_trace(body)
    exit_ip = trace.get("ip", "")
    loc = trace.get("loc", "")
    if verify_exit_ip and expected_host and exit_ip != expected_host:
        return False, f"exit ip mismatch ({loc or '?'})"
    return True, loc or "OK"


# --------------------------------------------------------------------------- proxy probers
def probe_tcp(target: Dict[str, Any], timeout: float = 7.0) -> Dict[str, Any]:
    host = target["host"]
    port = int(target["port"])
    started = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            ms = round((time.perf_counter() - started) * 1000.0, 1)
            return {"ok": True, "latency_ms": ms, "detail": f"TCP:{port} OK"}
    except Exception as exc:
        return {"ok": False, "latency_ms": None, "detail": f"TCP:{port} {_safe_error(exc)}"}


def _try_tls_port(
    host: str, port: int, server_name: str, timeout: float
) -> Tuple[bool, Optional[float], str]:
    started = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            with ctx.wrap_socket(sock, server_hostname=server_name):
                ms = round((time.perf_counter() - started) * 1000.0, 1)
                return True, ms, "OK"
    except Exception as exc:
        return False, None, _safe_error(exc)


def probe_reality_tls(target: Dict[str, Any], timeout: float = 5.0) -> Dict[str, Any]:
    host = target["host"]
    ports = [int(p) for p in target.get("ports", [2053, 443, 8443])]
    reality_sni = str(target.get("sni") or "www.cloudflare.com")
    trojan_sni = str(target.get("trojan_sni") or "www.bing.com")
    errors: List[str] = []
    for port in ports:
        server_name = trojan_sni if port == 8443 else reality_sni
        ok, ms, err = _try_tls_port(host, port, server_name, timeout)
        if ok:
            suffix = f" ({ports[0]} fail)" if port != ports[0] else ""
            return {"ok": True, "latency_ms": ms, "detail": f"TLS:{port} OK{suffix}"}
        errors.append(f"{port}:{err}")

    if ports:
        primary = ports[0]
        server_name = trojan_sni if primary == 8443 else reality_sni
        ok, ms, err = _try_tls_port(host, primary, server_name, timeout)
        if ok:
            return {"ok": True, "latency_ms": ms, "detail": f"TLS:{primary} OK"}
        errors.append(f"{primary}:{err}")

    return {"ok": False, "latency_ms": None, "detail": f"TLS fail ({', '.join(errors[:2])})"}


def probe_http_proxy(endpoint: Dict[str, Any], timeout: float = 8.0) -> Dict[str, Any]:
    host = str(endpoint["host"])
    port = int(endpoint["port"])
    username = str(endpoint.get("username") or "")
    password = str(endpoint.get("password") or "")
    verify_exit_ip = bool(endpoint.get("verify_exit_ip", True))
    started = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            headers = ["CONNECT 1.1.1.1:443 HTTP/1.1", "Host: 1.1.1.1:443"]
            if username or password:
                token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
                headers.append(f"Proxy-Authorization: Basic {token}")
            sock.sendall(("\r\n".join(headers) + "\r\n\r\n").encode("ascii"))
            raw_head = _recv_until(sock, b"\r\n\r\n")
            first_line = raw_head.decode("ascii", "replace").splitlines()[0] if raw_head else ""
            if not (first_line.startswith("HTTP/1.1 200") or first_line.startswith("HTTP/1.0 200")):
                code = first_line.split()[1] if len(first_line.split()) > 1 else "err"
                return {"ok": False, "latency_ms": None, "detail": f"CONNECT {code}"}
            ok, detail = _http_trace_over_socket(sock, host, verify_exit_ip=verify_exit_ip)
            ms = round((time.perf_counter() - started) * 1000.0, 1) if ok else None
            return {"ok": ok, "latency_ms": ms, "detail": detail}
    except Exception as exc:
        return {"ok": False, "latency_ms": None, "detail": _safe_error(exc)}


def probe_http_proxy_pool(target: Dict[str, Any], timeout: float = 8.0) -> Dict[str, Any]:
    endpoints = list(target.get("endpoints") or [])
    if not endpoints:
        return {"ok": False, "partial": False, "latency_ms": None, "detail": "no endpoints"}
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(endpoints))) as pool:
        results = list(pool.map(lambda ep: probe_http_proxy(ep, timeout=timeout), endpoints))
    ok_results = [r for r in results if r["ok"]]
    ok_count = len(ok_results)
    total = len(endpoints)
    latencies = [float(r["latency_ms"]) for r in ok_results if r["latency_ms"] is not None]
    median_ms = round(statistics.median(latencies), 1) if latencies else None
    locs = sorted({str(r["detail"]) for r in ok_results if r.get("detail")})
    loc_label = "/".join(locs) if locs else "OK"
    if ok_count == total:
        return {
            "ok": True,
            "partial": False,
            "latency_ms": median_ms,
            "detail": f"{ok_count}/{total} {loc_label}",
        }
    fails = [str(r["detail"]) for r in results if not r["ok"]]
    return {
        "ok": False,
        "partial": 0 < ok_count < total,
        "latency_ms": median_ms,
        "detail": f"{ok_count}/{total} OK ({fails[0]})",
    }


def probe_socks5_proxy(target: Dict[str, Any], timeout: float = 8.0) -> Dict[str, Any]:
    host = str(target["host"])
    port = int(target["port"])
    username = str(target.get("username") or "")
    password = str(target.get("password") or "")
    verify_exit_ip = bool(target.get("verify_exit_ip", True))
    expected_country = str(target.get("country") or "").upper()
    started = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            # Some SOCKS5 providers (including IPRoyal) require offering [0x00, 0x02]
            # and hang if sent only [0x02].
            sock.sendall(b"\x05\x02\x00\x02" if (username or password) else b"\x05\x01\x00")
            ver_method = _recv_exact(sock, 2)
            if ver_method[0] != 5:
                return {"ok": False, "latency_ms": None, "detail": "invalid SOCKS5"}
            method = ver_method[1]
            if method == 0xFF:
                return {"ok": False, "latency_ms": None, "detail": "SOCKS5 auth rejected"}
            if method == 0x02:
                u_bytes = username.encode("utf-8")
                p_bytes = password.encode("utf-8")
                if len(u_bytes) > 255 or len(p_bytes) > 255:
                    return {"ok": False, "latency_ms": None, "detail": "SOCKS5 cred too long"}
                sock.sendall(b"\x01" + bytes([len(u_bytes)]) + u_bytes + bytes([len(p_bytes)]) + p_bytes)
                auth_resp = _recv_exact(sock, 2)
                if auth_resp != b"\x01\x00":
                    return {"ok": False, "latency_ms": None, "detail": "SOCKS5 auth failed"}
            elif method != 0x00:
                return {"ok": False, "latency_ms": None, "detail": f"SOCKS5 method {method}"}

            sock.sendall(b"\x05\x01\x00\x01" + socket.inet_aton("1.1.1.1") + struct.pack("!H", 443))
            rep = _recv_exact(sock, 4)
            if rep[1] != 0x00:
                return {"ok": False, "latency_ms": None, "detail": f"SOCKS5 connect {rep[1]}"}
            atyp = rep[3]
            if atyp == 1:
                _recv_exact(sock, 6)
            elif atyp == 3:
                alen = _recv_exact(sock, 1)[0]
                _recv_exact(sock, alen + 2)
            elif atyp == 4:
                _recv_exact(sock, 18)

            ok, detail = _http_trace_over_socket(sock, host, verify_exit_ip=verify_exit_ip)
            ms = round((time.perf_counter() - started) * 1000.0, 1) if ok else None
            if ok and expected_country and detail != expected_country:
                return {"ok": True, "latency_ms": ms, "detail": f"{detail} (exp {expected_country})"}
            return {"ok": ok, "latency_ms": ms, "detail": detail}
    except Exception as exc:
        return {"ok": False, "latency_ms": None, "detail": _safe_error(exc)}


def _check_internal_http(url: str, timeout: float = 4.0) -> bool:
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200 and bool(resp.read(16))
    except Exception:
        return False


def probe_https_edge(target: Dict[str, Any], timeout: float = 12.0) -> Dict[str, Any]:
    edge_ip = str(target["edge_ip"])
    port = int(target.get("port", 443))
    hostname = str(target["hostname"])
    path = str(target.get("path") or "/")
    internal_url = target.get("internal_url")
    last_detail = "edge err"
    for attempt in range(2):
        started = time.perf_counter()
        try:
            with socket.create_connection((edge_ip, port), timeout=timeout) as sock:
                ctx = ssl.create_default_context()
                with ctx.wrap_socket(sock, server_hostname=hostname) as tls_sock:
                    req = f"GET {path} HTTP/1.1\r\nHost: {hostname}\r\nConnection: close\r\n\r\n"
                    tls_sock.sendall(req.encode("ascii"))
                    raw = _read_all(tls_sock)
            head, _, body = raw.decode("utf-8", "replace").partition("\r\n\r\n")
            first_line = head.splitlines()[0] if head else ""
            parts = first_line.split()
            status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
            ms = round((time.perf_counter() - started) * 1000.0, 1)
            if status == 200 and body.strip():
                return {"ok": True, "latency_ms": ms, "detail": "200 OK"}
            last_detail = f"edge HTTP {status or 'err'}"
            break
        except Exception as exc:
            last_detail = f"edge {_safe_error(exc)}"
            if attempt == 0:
                continue

    if internal_url and _check_internal_http(str(internal_url)):
        last_detail += " (pod OK)"
    return {"ok": False, "latency_ms": None, "detail": last_detail}


def probe_target(target: Dict[str, Any], timeout: float = 8.0) -> Dict[str, Any]:
    kind = target.get("kind")
    if kind == "tcp":
        return probe_tcp(target, timeout=min(timeout, 7.0))
    if kind == "reality_tls":
        return probe_reality_tls(target, timeout=min(timeout, 5.0))
    if kind == "http_proxy":
        return probe_http_proxy(target, timeout=max(timeout, 8.0))
    if kind == "http_proxy_pool":
        return probe_http_proxy_pool(target, timeout=max(timeout, 8.0))
    if kind == "socks5_proxy":
        return probe_socks5_proxy(target, timeout=max(timeout, 8.0))
    if kind == "https_edge":
        return probe_https_edge(target, timeout=max(timeout, 12.0))
    return {"ok": False, "latency_ms": None, "detail": f"unknown kind {kind}"}


def probe_all(config: Dict[str, Any], state: Dict[str, Any], now_ts: float) -> None:
    targets = list(config.get("services") or [])
    if not targets:
        state["last_probe_at"] = now_ts
        return

    def _run_one(target: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        return str(target["id"]), probe_target(target)

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(targets))) as pool:
        results = list(pool.map(_run_one, targets))

    services_state = state.setdefault("services", {})
    for svc_id, obs in results:
        prev = services_state.get(svc_id, {})
        prev_fail = int(prev.get("consecutive_failures") or 0)
        ok = bool(obs["ok"])
        services_state[svc_id] = {
            **prev,
            "k8s_ok": ok,
            "k8s_latency_ms": obs.get("latency_ms"),
            "k8s_checked_at": now_ts,
            "k8s_detail": str(obs.get("detail") or ""),
            "consecutive_failures": 0 if ok else prev_fail + 1,
            "partial": bool(obs.get("partial")),
            "ever_ok": True if ok else bool(prev.get("ever_ok")),
        }
    state["last_probe_at"] = now_ts


_SURGE_POLICY_MAP = {
    "warsaw-snell": "warsaw-snell",
    "singapore-snell": "singapore-snell",
    "iproyal-nl-direct": "iproyal-nl-ai",
}


def apply_mac_report(state: Dict[str, Any], mac_payload: Dict[str, Any], now_ts: float) -> None:
    policies = mac_payload.get("policies")
    if not isinstance(policies, dict):
        return
    services_state = state.setdefault("services", {})
    for policy_name, obs in policies.items():
        if not isinstance(obs, dict):
            continue
        svc_id = _SURGE_POLICY_MAP.get(str(policy_name), str(policy_name))
        prev = services_state.get(svc_id, {})
        ok = bool(obs.get("ok"))
        prev_mac_fail = int(prev.get("mac_consecutive_failures") or 0)
        latency = obs.get("latency_ms")
        services_state[svc_id] = {
            **prev,
            "mac_ok": ok,
            "mac_latency_ms": float(latency) if isinstance(latency, (int, float)) else None,
            "mac_checked_at": now_ts,
            "mac_detail": str(obs.get("detail") or ""),
            "mac_consecutive_failures": 0 if ok else prev_mac_fail + 1,
        }


def effective_service_status(svc_state: Dict[str, Any], now_ts: float, mac_ttl: float = 900.0) -> str:
    k8s_ok = svc_state.get("k8s_ok")
    mac_checked = float(svc_state.get("mac_checked_at") or 0.0)
    mac_fresh = bool(mac_checked and (now_ts - mac_checked) <= mac_ttl)
    mac_ok = svc_state.get("mac_ok")

    if k8s_ok is False:
        if svc_state.get("partial") is True:
            return "degraded"
        if int(svc_state.get("consecutive_failures") or 0) < 2 and svc_state.get("ever_ok") is True:
            return "degraded"
        return "down"
    if mac_fresh and mac_ok is False:
        return "ru_blocked"
    if k8s_ok is True or (mac_fresh and mac_ok is True):
        return "up"
    return "unknown"


# --------------------------------------------------------------------------- billing pollers
def _amount(value: Any, *, cost: bool = False) -> Decimal:
    number = Decimal(str(value))
    if not number.is_finite() or (cost and number < 0):
        raise ValueError("Invalid monetary amount")
    return number


def _currency(value: Any) -> str:
    if not isinstance(value, str) or len(value) != 3 or not value.isascii() or not value.isalpha():
        raise ValueError("Invalid currency")
    return value.upper()


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, Any]] = None,
    form_data: Optional[Dict[str, Any]] = None,
    timeout: float = 15.0,
) -> Any:
    if params:
        sep = "&" if "?" in url else "?"
        url = url + sep + urllib.parse.urlencode(params)
    req_headers = dict(headers or {})
    body: Optional[bytes] = None
    if form_data is not None:
        body = urllib.parse.urlencode(form_data).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 200:
            raise ValueError(f"HTTP {resp.status}")
        raw = resp.read().decode("utf-8")
    return json.loads(raw, parse_float=Decimal)


def _read_call(fn: Callable[[], Any]) -> Tuple[Any, str]:
    try:
        return fn(), "ok"
    except urllib.error.HTTPError as exc:
        code = exc.code
        return None, {401: "unauthorized", 403: "forbidden", 429: "rate_limited"}.get(code, "api_error")
    except (urllib.error.URLError, TimeoutError, OSError):
        return None, "api_error"
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError, InvalidOperation):
        return None, "invalid_response"


def _empty_poll(resources: List[str], status: str) -> Dict[str, Any]:
    return {
        "access": status,
        "ownership": [{"resource": r, "status": status} for r in resources],
        "wallet_status": status,
        "renewal_status": status,
    }


def _next_renewal(charges: List[Tuple[str, Any, str]], unit: str) -> Dict[str, Any]:
    totals: Dict[date, Decimal] = {}
    for due, charge, charge_currency in charges:
        if charge_currency != unit:
            raise ValueError("Incompatible currencies")
        d = date.fromisoformat(due)
        totals[d] = totals.get(d, Decimal(0)) + _amount(charge, cost=True)
    earliest = min(totals)
    return {"due": earliest.isoformat(), "required": str(totals[earliest]), "basis": "next_renewal"}


def poll_timeweb(token: str, node_targets: List[Dict[str, str]]) -> Dict[str, Any]:
    names = [n["name"] for n in node_targets]
    if not token:
        return _empty_poll(names, "missing_credentials")
    poll = _empty_poll(names, "unverified")
    headers = {"Authorization": f"Bearer {token}"}
    base = "https://api.timeweb.cloud/api/v1"

    finances, status = _read_call(lambda: _http_json(base + "/account/finances", headers=headers)["finances"])
    if finances is None:
        poll.update(access=status, wallet_status=status, renewal_status=status)
    else:
        poll["access"] = "ok"
        wallet_val, w_status = _read_call(
            lambda: (_amount(finances["balance"]), _currency(finances["currency"]))
        )
        poll["wallet_status"] = w_status
        if wallet_val is not None:
            poll["wallet"] = {"balance": str(wallet_val[0]), "currency": wallet_val[1]}
        hourly, h_status = _read_call(lambda: _amount(finances["hourly_fee"], cost=True))
        poll["renewal_status"] = h_status
        if hourly is not None:
            poll["renewal"] = {
                "due": None,
                "required": str(hourly * 168),
                "hourly_burn": str(hourly),
                "basis": "seven_days",
            }

    def _fetch_ips() -> set:
        ips = set()
        offset = 0
        while True:
            page = _http_json(base + "/servers", headers=headers, params={"offset": offset, "limit": 100})
            rows = page["servers"]
            for row in rows:
                for net in row["networks"]:
                    ips.update(entry["ip"] for entry in net["ips"])
            offset += len(rows)
            if offset >= int(page["meta"]["total"]):
                return ips
            if not rows:
                raise ValueError("Incomplete pagination")

    ips, ip_status = _read_call(_fetch_ips)
    for target, resource in zip(node_targets, poll["ownership"]):
        resource["status"] = ip_status if ips is None else ("matched" if target["ip"] in ips else "unmatched")
    if ips is not None:
        poll["access"] = "ok"
    return poll


def _hostkey_post(base_url: str, module: str, action: str, **fields: Any) -> Dict[str, Any]:
    form = {"action": action}
    form.update({k: str(v) for k, v in fields.items() if v is not None})
    body = _http_json(f"{base_url.rstrip('/')}/{module}.php", method="POST", form_data=form)
    if not isinstance(body, dict):
        raise ValueError("Unexpected hostkey response")
    code = body.get("code")
    if isinstance(code, int) and code < 0:
        raise ValueError(str(body.get("message") or body.get("error") or "hostkey error"))
    if body.get("result") == "Fail" or body.get("state") == "fail":
        raise ValueError(str(body.get("message") or body.get("error") or "hostkey fail"))
    return body


def poll_hostkey(
    api_key: str,
    base_url: str,
    node_targets: List[Dict[str, str]],
) -> Dict[str, Any]:
    names = [n["name"] for n in node_targets]
    if not api_key:
        return _empty_poll(names, "missing_credentials")
    poll = _empty_poll(names, "unverified")
    base = (base_url or "https://invapi.hostkey.ru").rstrip("/")

    login_body, login_status = _read_call(lambda: _hostkey_post(base, "auth", "login", key=api_key))
    if login_body is None or not isinstance(login_body.get("result"), dict):
        return _empty_poll(names, login_status if login_status != "ok" else "unauthorized")
    token = str(login_body["result"].get("token") or "")
    if not token:
        return _empty_poll(names, "unauthorized")

    wallet_val, w_status = _read_call(
        lambda: (lambda acc: (_amount(acc["credit"]), _currency(acc["currency_code"])))(
            _hostkey_post(base, "whmcs", "get_client", token=token)["client"]
        )
    )
    poll["wallet_status"] = w_status
    if wallet_val is not None:
        poll["wallet"] = {"balance": str(wallet_val[0]), "currency": wallet_val[1]}
        poll["access"] = "ok"

    charges: List[Tuple[str, Any, str]] = []
    for target, resource in zip(node_targets, poll["ownership"]):
        sid = target.get("server_id")
        if not sid:
            resource["status"] = "missing_id"
            continue

        def _check_ip(server_id: str = sid) -> Optional[str]:
            show = _hostkey_post(base, "eq", "show", token=token, id=server_id)
            ips = show.get("IP")
            if not isinstance(ips, list):
                return None
            for item in ips:
                if isinstance(item, dict):
                    raw_ip = item.get("IP") or item.get("ip")
                    if isinstance(raw_ip, str) and raw_ip.strip():
                        return raw_ip.strip().split("/")[0]
                if isinstance(item, str) and item.strip():
                    return item.strip().split("/")[0]
            return None

        ip_found, ip_status = _read_call(_check_ip)
        if ip_status != "ok":
            resource["status"] = ip_status
            continue
        poll["access"] = "ok"
        if not ip_found or ip_found != target["ip"]:
            resource["status"] = "unmatched"
            continue
        resource["status"] = "matched"

        def _bill(server_id: str = sid) -> Tuple[str, Any, str]:
            b = _hostkey_post(base, "whmcs", "get_billing_data", token=token, id=server_id)
            return (
                str(b["next_due_date"]),
                b["billing_reccuring"],
                _currency(str(b["currencysuffix"]).strip()),
            )

        charge, _ = _read_call(_bill)
        if charge is not None:
            charges.append(charge)

    poll["renewal_status"] = "incomplete"
    if len(charges) == len(node_targets) and poll.get("wallet"):
        quote, poll["renewal_status"] = _read_call(lambda: _next_renewal(charges, poll["wallet"]["currency"]))
        if quote is not None:
            poll["renewal"] = quote
    return poll


def poll_iproyal(token: str, proxy_hosts: List[str]) -> Dict[str, Any]:
    if not token:
        return _empty_poll(proxy_hosts, "missing_credentials")
    poll = _empty_poll(proxy_hosts, "unverified")
    base = "https://apid.iproyal.com/v1/reseller"
    headers = {"X-Access-Token": token}

    bal_val, w_status = _read_call(lambda: (_amount(_http_json(base + "/balance", headers=headers)), "USD"))
    poll["wallet_status"] = w_status
    if bal_val is not None:
        poll["wallet"] = {"balance": str(bal_val[0]), "currency": bal_val[1]}
        poll["access"] = "ok"

    targets = set(proxy_hosts)

    def _orders() -> List[Tuple[Dict[str, Any], Dict[str, Any], set]]:
        found: List[Tuple[Dict[str, Any], Dict[str, Any], set]] = []
        products = _http_json(base + "/products", headers=headers)["data"]
        for product in products:
            if product["name"] not in {"ISP Dedicated", "Datacenter Dedicated", "Static Residential"}:
                continue
            page = 1
            while True:
                result = _http_json(
                    base + "/orders",
                    headers=headers,
                    params={
                        "product_id": product["id"],
                        "status": "confirmed",
                        "page": page,
                        "per_page": 100,
                    },
                )
                if int(result["meta"]["current_page"]) != page:
                    raise ValueError("Unexpected page")
                for order in result["data"]:
                    if not (order.get("proxy_data") or {}).get("proxies"):
                        order = _http_json(base + f"/orders/{int(order['id'])}", headers=headers)
                    hosts = set()
                    for endpoint in order["proxy_data"]["proxies"]:
                        raw = (
                            endpoint if isinstance(endpoint, str) else endpoint.get("ip") or endpoint["host"]
                        )
                        hosts.add(str(raw).split(":")[0])
                    if not targets or targets.intersection(hosts):
                        found.append((product, order, hosts))
                if page >= int(result["meta"]["last_page"]):
                    break
                page += 1
        return found

    orders, o_status = _read_call(_orders)
    if orders is not None:
        poll["access"] = "ok"
    for host, resource in zip(proxy_hosts, poll["ownership"]):
        resource["status"] = (
            o_status
            if orders is None
            else ("matched" if any(host in hosts for _, _, hosts in orders) else "unmatched")
        )

    def _iproyal_renewal() -> Dict[str, Any]:
        wallet_charges: List[Tuple[str, Any, str]] = []
        card_charges: List[Tuple[str, Any, str]] = []
        assert orders is not None
        for product, order, _ in orders:
            auto = order.get("auto_extend_settings") or {}
            enabled = auto.get("is_enabled") is True
            plan = (auto.get("product_plan") or {}) if enabled else {}
            params: Dict[str, Any] = {
                "order_id": int(order["id"]),
                "quantity": order["quantity"],
                "product_id": product["id"],
            }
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
            price = _http_json(base + "/orders/calculate-pricing", headers=headers, params=params)
            charges = card_charges if enabled and auto.get("payment_type") == "card" else wallet_charges
            charges.append((str(order["expire_date"])[:10], price["price_with_vat"], "USD"))

        renewal: Dict[str, Any] = (
            _next_renewal(wallet_charges, "USD")
            if wallet_charges
            else {"required": "0", "due": None, "basis": "card_renewal"}
        )
        if card_charges:
            next_card = _next_renewal(card_charges, "USD")
            renewal["next_card_charge"] = {"amount": next_card["required"], "due": next_card["due"]}
        return renewal

    poll["renewal_status"] = "incomplete"
    if orders:
        quote, poll["renewal_status"] = _read_call(_iproyal_renewal)
        if quote is not None:
            poll["renewal"] = quote
    return poll


def poll_billing(config: Dict[str, Any], state: Dict[str, Any], now_ts: float) -> None:
    billing_cfg = config.get("billing") or {}
    ownership = config.get("ownership") or {}
    stamp = datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat()

    tasks: Dict[str, Callable[[], Dict[str, Any]]] = {}
    if billing_cfg.get("timeweb_token") or ownership.get("timeweb_nodes"):
        tasks["timeweb"] = lambda: poll_timeweb(
            str(billing_cfg.get("timeweb_token") or ""),
            list(ownership.get("timeweb_nodes") or []),
        )
    if billing_cfg.get("hostkey_api_key") or ownership.get("hostkey_nodes"):
        tasks["hostkey"] = lambda: poll_hostkey(
            str(billing_cfg.get("hostkey_api_key") or ""),
            str(billing_cfg.get("hostkey_base_url") or "https://invapi.hostkey.ru"),
            list(ownership.get("hostkey_nodes") or []),
        )
    if billing_cfg.get("iproyal_token") or ownership.get("iproyal_hosts"):
        tasks["iproyal"] = lambda: poll_iproyal(
            str(billing_cfg.get("iproyal_token") or ""),
            list(ownership.get("iproyal_hosts") or []),
        )

    polls: Dict[str, Dict[str, Any]] = {}
    if tasks:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(tasks)) as pool:
            futs = {pool.submit(fn): prov for prov, fn in tasks.items()}
            for fut, prov in futs.items():
                try:
                    polls[prov] = fut.result()
                except Exception:
                    polls[prov] = _empty_poll([], "api_error")

    accounts_state = state.setdefault("billing", {}).setdefault("accounts", {})
    for prov, result in polls.items():
        prior = accounts_state.get(prov, {})
        record = {**result, "checked_at": stamp}
        for field in ("wallet", "renewal", "remaining_gb"):
            if field in result:
                record[field + "_at"] = stamp
            elif field in prior:
                record[field] = prior[field]
                if field + "_at" in prior:
                    record[field + "_at"] = prior[field + "_at"]
        accounts_state[prov] = record
    state["last_billing_at"] = now_ts


# --------------------------------------------------------------------------- runway + severity
def _fmt_money(amount_str: Optional[str], currency: str) -> str:
    if amount_str is None:
        return "?"
    try:
        dec = Decimal(str(amount_str)).normalize()
        # Keep clean formatting without scientific notation
        s = format(dec, "f")
        if "." in s:
            s = s.rstrip("0").rstrip(".")
    except (InvalidOperation, ValueError):
        s = str(amount_str)
    if currency == "RUB":
        return f"{s} ₽"
    if currency == "USD":
        return f"${s}"
    if currency == "EUR":
        return f"€{s}"
    return f"{s} {currency}"


def _fmt_date_ru(iso_date: str) -> str:
    try:
        d = date.fromisoformat(iso_date[:10])
        return f"{d.day} {_MONTHS_RU.get(d.month, str(d.month))}"
    except ValueError:
        return iso_date


def evaluate_account(
    provider: str,
    record: Dict[str, Any],
    playbook: Dict[str, str],
    now_ts: float,
    snooze_until: float = 0.0,
) -> Dict[str, Any]:
    merged_playbook = {**DEFAULT_PLAYBOOKS.get(provider, {}), **playbook}
    title = merged_playbook.get("title") or provider.upper()
    method = merged_playbook.get("method") or "Личный кабинет"
    pay_url = merged_playbook.get("pay_url") or ""
    recommended = merged_playbook.get("recommended_topup") or ""

    wallet = record.get("wallet")
    renewal = record.get("renewal")
    wallet_at = record.get("wallet_at")
    today_msk = datetime.fromtimestamp(now_ts, tz=MSK).date()

    stale = False
    if wallet_at:
        try:
            age = now_ts - datetime.fromisoformat(wallet_at).timestamp()
            stale = age > 6 * 3600 and record.get("wallet_status") != "ok"
        except ValueError:
            stale = False

    if not wallet:
        return {
            "provider": provider,
            "title": title,
            "severity": "stale",
            "headline": f"нет данных ({record.get('wallet_status', 'unknown')})",
            "balance": None,
            "currency": "",
            "due": None,
            "required": None,
            "shortfall": None,
            "runway_hours": None,
            "runway_days": None,
            "method": method,
            "pay_url": pay_url,
            "recommended_topup": recommended,
            "snoozed_until": snooze_until if snooze_until > now_ts else None,
            "stale": True,
        }

    balance = Decimal(str(wallet["balance"]))
    currency = str(wallet["currency"])
    basis = str((renewal or {}).get("basis") or "")
    due = (renewal or {}).get("due")
    required_raw = (renewal or {}).get("required")
    required = Decimal(str(required_raw)) if required_raw is not None else None
    hourly_burn_raw = (renewal or {}).get("hourly_burn")
    hourly_burn = Decimal(str(hourly_burn_raw)) if hourly_burn_raw is not None else None

    if basis == "card_renewal":
        next_card = (renewal or {}).get("next_card_charge")
        if isinstance(next_card, dict) and next_card.get("due"):
            card_due = str(next_card["due"])
            card_amt = str(next_card.get("amount") or "0")
            days_left = (date.fromisoformat(card_due) - today_msk).days
            severity = "card_heads_up" if 0 <= days_left <= 3 else "ok"
            headline = f"авто {_fmt_money(card_amt, currency)} · {_fmt_date_ru(card_due)} ({days_left} дн)"
            return {
                "provider": provider,
                "title": title,
                "severity": severity,
                "headline": headline,
                "balance": str(balance),
                "currency": currency,
                "due": card_due,
                "required": card_amt,
                "shortfall": None,
                "runway_hours": float(days_left * 24),
                "runway_days": float(days_left),
                "method": method,
                "pay_url": pay_url,
                "recommended_topup": recommended,
                "snoozed_until": snooze_until if snooze_until > now_ts else None,
                "stale": stale,
            }
        return {
            "provider": provider,
            "title": title,
            "severity": "ok",
            "headline": f"баланс {_fmt_money(str(balance), currency)} · карта",
            "balance": str(balance),
            "currency": currency,
            "due": None,
            "required": "0",
            "shortfall": None,
            "runway_hours": None,
            "runway_days": None,
            "method": method,
            "pay_url": pay_url,
            "recommended_topup": recommended,
            "snoozed_until": snooze_until if snooze_until > now_ts else None,
            "stale": stale,
        }

    runway_hours: Optional[float] = None
    runway_days: Optional[float] = None
    shortfall: Optional[str] = None
    days_to_due: Optional[int] = None

    if hourly_burn is not None and hourly_burn > 0:
        runway_hours = max(0.0, float(balance / hourly_burn))
        runway_days = round(runway_hours / 24.0, 2)
        if required is not None and balance < required:
            shortfall = str(required - balance)
    elif due is not None and required is not None:
        days_to_due = (date.fromisoformat(str(due)) - today_msk).days
        if balance < required:
            shortfall = str(required - balance)
            runway_days = float(days_to_due)
            runway_hours = float(days_to_due * 24)
        else:
            runway_days = float(max(0, days_to_due) + 30)
            runway_hours = runway_days * 24.0

    # Determine severity
    if balance <= 0:
        severity = "depleted"
    elif hourly_burn is not None and hourly_burn > 0 and runway_hours is not None and runway_hours < 24:
        severity = "critical_24h"
    elif days_to_due is not None and shortfall is not None:
        if days_to_due <= 0:
            severity = "critical_24h"
        elif days_to_due <= 3:
            severity = "warn_3d"
        elif days_to_due <= 7:
            severity = "warn_7d"
        else:
            severity = "shortfall_early"
    elif runway_days is not None:
        if runway_days <= 3:
            severity = "warn_3d"
        elif runway_days <= 7:
            severity = "warn_7d"
        else:
            severity = "ok"
    else:
        severity = "ok"

    # Compact Russian headline
    bal_s = _fmt_money(str(balance), currency)
    if hourly_burn is not None and hourly_burn > 0:
        daily_s = _fmt_money(str((hourly_burn * 24).quantize(Decimal("1"))), currency)
        if runway_hours is not None and runway_hours < 1:
            run_s = "< 1 ч!"
        elif runway_hours is not None and runway_hours < 48:
            run_s = f"~{int(round(runway_hours))} ч"
        else:
            run_s = f"~{int(round(runway_days or 0))} дн"
        headline = f"{bal_s} · {run_s} ({daily_s}/д)"
    elif due is not None and required is not None:
        req_s = _fmt_money(str(required), currency)
        due_s = _fmt_date_ru(str(due))
        if shortfall is not None:
            sf_s = _fmt_money(shortfall, currency)
            headline = f"{bal_s} / {req_s} · до {due_s} ({days_to_due} дн, −{sf_s})"
        else:
            headline = f"{bal_s} / {req_s} · до {due_s} (оплачено)"
    else:
        headline = bal_s

    if stale:
        headline += " [устар.]"

    return {
        "provider": provider,
        "title": title,
        "severity": severity,
        "headline": headline,
        "balance": str(balance),
        "currency": currency,
        "due": due,
        "required": str(required) if required is not None else None,
        "shortfall": shortfall,
        "runway_hours": round(runway_hours, 2) if runway_hours is not None else None,
        "runway_days": round(runway_days, 2) if runway_days is not None else None,
        "method": method,
        "pay_url": pay_url,
        "recommended_topup": recommended,
        "snoozed_until": snooze_until if snooze_until > now_ts else None,
        "stale": stale,
    }


def evaluate_all_accounts(
    config: Dict[str, Any], state: Dict[str, Any], now_ts: float
) -> List[Dict[str, Any]]:
    playbooks = config.get("playbooks") or {}
    accounts_state = (state.get("billing") or {}).get("accounts") or {}
    billing_alerts = state.get("billing_alerts") or {}
    order = ["timeweb", "hostkey", "iproyal"]
    providers: List[str] = [p for p in order if p in accounts_state]
    for p in sorted(accounts_state):
        if p not in providers:
            providers.append(p)
    views = []
    for prov in providers:
        snooze = float((billing_alerts.get(prov) or {}).get("snooze_until") or 0.0)
        views.append(
            evaluate_account(
                prov,
                accounts_state[prov],
                playbooks.get(prov) or {},
                now_ts,
                snooze_until=snooze,
            )
        )
    return views


# --------------------------------------------------------------------------- alert reconciler
def reconcile_alerts(
    config: Dict[str, Any],
    state: Dict[str, Any],
    accounts_view: List[Dict[str, Any]],
    now_ts: float,
) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    svc_alerts = state.setdefault("service_alerts", {})
    services_state = state.get("services") or {}

    for target in config.get("services") or []:
        svc_id = str(target["id"])
        svc = services_state.get(svc_id, {})
        eff = effective_service_status(svc, now_ts)
        rec = svc_alerts.setdefault(svc_id, {"alerted_status": None})
        prev_alerted = rec.get("alerted_status")

        if eff == "down" and int(svc.get("consecutive_failures") or 0) >= 2 and prev_alerted != "down":
            rec["alerted_status"] = "down"
            events.append(
                {
                    "kind": "service_down",
                    "service_id": svc_id,
                    "label": target.get("label", svc_id),
                    "status": "down",
                    "detail": svc.get("k8s_detail") or "unavailable",
                }
            )
        elif (
            eff == "ru_blocked"
            and int(svc.get("mac_consecutive_failures") or 0) >= 2
            and prev_alerted != "ru_blocked"
        ):
            rec["alerted_status"] = "ru_blocked"
            events.append(
                {
                    "kind": "service_down",
                    "service_id": svc_id,
                    "label": target.get("label", svc_id),
                    "status": "ru_blocked",
                    "detail": svc.get("mac_detail") or "RU Surge fail",
                }
            )
        elif eff == "up" and prev_alerted in ("down", "ru_blocked"):
            rec["alerted_status"] = None
            events.append(
                {
                    "kind": "service_recovered",
                    "service_id": svc_id,
                    "label": target.get("label", svc_id),
                    "prev_status": prev_alerted,
                    "latency_ms": svc.get("k8s_latency_ms") or svc.get("mac_latency_ms"),
                }
            )

    bill_alerts = state.setdefault("billing_alerts", {})
    for acc in accounts_view:
        prov = acc["provider"]
        sev = acc["severity"]
        rec = bill_alerts.setdefault(
            prov,
            {"stage": "ok", "last_sent_at": 0.0, "snooze_until": 0.0, "card_due_notified": None},
        )
        prev_stage = str(rec.get("stage") or "ok")
        last_sent = float(rec.get("last_sent_at") or 0.0)
        snooze_until = float(rec.get("snooze_until") or 0.0)

        if sev == "ok":
            if prev_stage in _ACTIVE_ALERT_STAGES:
                rec["stage"] = "ok"
                rec["last_sent_at"] = 0.0
                rec["snooze_until"] = 0.0
                events.append({"kind": "billing_recovered", "provider": prov, "account": acc})
            else:
                rec["stage"] = "ok"
            continue

        if sev == "stale":
            continue

        if sev == "card_heads_up":
            due_str = acc.get("due")
            if due_str and rec.get("card_due_notified") != due_str:
                rec["card_due_notified"] = due_str
                rec["stage"] = "card_heads_up"
                rec["last_sent_at"] = now_ts
                events.append({"kind": "billing_alert", "provider": prov, "severity": sev, "account": acc})
            continue

        # Active wallet alert stages
        if snooze_until > now_ts and not (sev == "depleted" and prev_stage != "depleted"):
            rec["stage"] = sev
            continue

        should_send = False
        if sev in ("depleted", "critical_24h"):
            should_send = (prev_stage != sev) or (now_ts - last_sent >= 6 * 3600)
        elif sev == "warn_3d":
            should_send = (prev_stage != sev) or (now_ts - last_sent >= 24 * 3600)
        elif sev in ("warn_7d", "shortfall_early"):
            should_send = prev_stage != sev

        rec["stage"] = sev
        if should_send:
            rec["last_sent_at"] = now_ts
            events.append({"kind": "billing_alert", "provider": prov, "severity": sev, "account": acc})

    return events


# --------------------------------------------------------------------------- sanitized status + UI renderers
def build_public_status(
    config: Dict[str, Any],
    state: Dict[str, Any],
    accounts_view: List[Dict[str, Any]],
    now_ts: float,
    *,
    source: str = "k8s-prod",
) -> Dict[str, Any]:
    services_state = state.get("services") or {}
    services_out: List[Dict[str, Any]] = []
    for target in config.get("services") or []:
        svc_id = str(target["id"])
        svc = services_state.get(svc_id, {})
        mac_checked = float(svc.get("mac_checked_at") or 0.0)
        mac_fresh = bool(mac_checked and (now_ts - mac_checked) <= 900.0)
        eff = effective_service_status(svc, now_ts)
        services_out.append(
            {
                "id": svc_id,
                "label": str(target.get("label") or svc_id),
                "role": str(target.get("role") or ""),
                "status": eff,
                "k8s_ok": svc.get("k8s_ok"),
                "k8s_latency_ms": svc.get("k8s_latency_ms"),
                "k8s_detail": svc.get("k8s_detail"),
                "mac_ok": svc.get("mac_ok"),
                "mac_latency_ms": svc.get("mac_latency_ms"),
                "mac_fresh": mac_fresh,
                "mac_detail": svc.get("mac_detail"),
            }
        )

    severities = [a["severity"] for a in accounts_view]
    svc_statuses = [s["status"] for s in services_out]
    if "down" in svc_statuses or "depleted" in severities or "critical_24h" in severities:
        overall = "critical"
    elif "ru_blocked" in svc_statuses or "degraded" in svc_statuses or "warn_3d" in severities:
        overall = "warning"
    elif any(s in ("warn_7d", "shortfall_early", "card_heads_up", "stale") for s in severities):
        overall = "attention"
    else:
        overall = "ok"

    return {
        "generated_at": datetime.fromtimestamp(now_ts, tz=MSK).strftime("%d.%m %H:%M MSK"),
        "generated_ts": round(now_ts, 3),
        "source": source,
        "overall": overall,
        "services": services_out,
        "accounts": accounts_view,
    }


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


def render_dashboard_html(public_status: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    overall = public_status["overall"]
    badge = {"ok": "🟢", "attention": "🟡", "warning": "🟠", "critical": "🔴"}.get(overall, "⚪")
    lines = [
        f"{badge} <b>Outpost Status</b> · {html.escape(public_status['generated_at'])}",
        "",
        "<b>📡 Прокси и выходы</b>",
    ]
    for svc in public_status["services"]:
        emoji = _svc_emoji(svc["status"])
        label = html.escape(svc["label"])
        role = html.escape(svc["role"])
        lat_parts = []
        if svc["k8s_latency_ms"] is not None:
            lat_parts.append(f"{int(round(svc['k8s_latency_ms']))} ms")
        if svc["mac_fresh"] and svc["mac_ok"] is True and svc["mac_latency_ms"] is not None:
            lat_parts.append(f"РФ {int(round(svc['mac_latency_ms']))} ms")
        elif svc["status"] == "ru_blocked":
            lat_parts.append(f"РФ: {html.escape(str(svc.get('mac_detail') or 'сбой'))}")
        elif svc["status"] == "down":
            lat_parts.append(html.escape(str(svc.get("k8s_detail") or "DOWN")))
        elif svc.get("k8s_detail") and "/" in str(svc["k8s_detail"]):
            lat_parts.append(html.escape(str(svc["k8s_detail"])))
        meta = f" · {', '.join(lat_parts)}" if lat_parts else ""
        role_s = f" <i>({role})</i>" if role else ""
        lines.append(f"{emoji} <b>{label}</b>{role_s}{meta}")

    lines.extend(["", "<b>💳 Оплаты и балансы</b>"])
    for acc in public_status["accounts"]:
        emoji = _acc_emoji(acc["severity"])
        title = html.escape(acc["title"])
        headline = html.escape(acc["headline"])
        method = html.escape(acc["method"])
        extra = ""
        if acc["severity"] in ("depleted", "critical_24h", "warn_3d", "warn_7d", "shortfall_early"):
            if acc.get("recommended_topup"):
                extra = f" · рек. {html.escape(acc['recommended_topup'])}"
        lines.append(f"{emoji} <b>{title}</b>: {headline} · <i>{method}</i>{extra}")

    keyboard = {
        "inline_keyboard": [
            [
                {"text": "🔄 Обновить сейчас", "callback_data": "refresh"},
                {"text": "💳 Ссылки на оплату", "callback_data": "pay_cards"},
            ]
        ]
    }
    return "\n".join(lines), keyboard


def render_pay_cards_html(public_status: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    lines = ["<b>💳 Памятка по оплатам</b>", ""]
    buttons: List[List[Dict[str, str]]] = []
    for acc in public_status["accounts"]:
        emoji = _acc_emoji(acc["severity"])
        title = html.escape(acc["title"])
        headline = html.escape(acc["headline"])
        method = html.escape(acc["method"])
        rec = html.escape(acc.get("recommended_topup") or "по счету")
        lines.append(
            f"{emoji} <b>{title}</b>\n   Статус: {headline}\n   Как платить: {method} · рек. <b>{rec}</b>"
        )
        if acc.get("pay_url"):
            buttons.append([{"text": f"💳 Оплатить {acc['title']}", "url": acc["pay_url"]}])
    buttons.append([{"text": "🔄 Проверить балансы", "callback_data": "refresh"}])
    return "\n".join(lines), {"inline_keyboard": buttons}


def render_alert_html(event: Dict[str, Any]) -> Tuple[str, Optional[Dict[str, Any]]]:
    kind = event["kind"]
    if kind == "service_down":
        label = html.escape(str(event["label"]))
        detail = html.escape(str(event.get("detail") or ""))
        if event.get("status") == "ru_blocked":
            text = (
                f"🟠 <b>Проблема со стороны РФ: {label}</b>\n"
                f"Сервис жив снаружи, но на Mac через Surge не проходит.\n"
                f"Детали: <code>{detail}</code>"
            )
        else:
            text = f"🔴 <b>Сервис недоступен: {label}</b>\nПричина: <code>{detail}</code>"
        kb = {"inline_keyboard": [[{"text": "🔄 Проверить сейчас", "callback_data": "refresh"}]]}
        return text, kb

    if kind == "service_recovered":
        label = html.escape(str(event["label"]))
        lat = event.get("latency_ms")
        lat_s = f" ({int(round(lat))} ms)" if isinstance(lat, (int, float)) else ""
        return f"🟢 <b>Восстановлен: {label}</b>{lat_s}", None

    acc = event["account"]
    prov = acc["provider"]
    title = html.escape(acc["title"])
    headline = html.escape(acc["headline"])
    method = html.escape(acc["method"])
    rec = html.escape(acc.get("recommended_topup") or "")

    if kind == "billing_recovered":
        return f"🟢 <b>Оплата поступила · {title}</b>\nТекущий статус: {headline}", None

    emoji = _acc_emoji(acc["severity"])
    if acc["severity"] == "card_heads_up":
        header = f"{emoji} <b>Скоро автосписание · {title}</b>"
    elif acc["severity"] in ("depleted", "critical_24h"):
        header = f"{emoji} <b>СРОЧНО пополнить · {title}</b>"
    else:
        header = f"{emoji} <b>Напоминание об оплате · {title}</b>"

    lines = [header, f"Баланс/срок: <b>{headline}</b>", f"Способ оплаты: {method}"]
    if rec:
        lines.append(f"Рекомендуемое пополнение: <b>{rec}</b>")

    rows: List[List[Dict[str, str]]] = []
    if acc.get("pay_url"):
        rows.append([{"text": f"💳 Оплатить {acc['title']} ({acc['method']})", "url": acc["pay_url"]}])
    rows.append(
        [
            {"text": "🔄 Я оплатил — проверить", "callback_data": f"check:{prov}"},
            {"text": "🔕 Пауза 24ч", "callback_data": f"snooze:{prov}:24"},
        ]
    )
    return "\n".join(lines), {"inline_keyboard": rows}


def constant_time_equal(a: str, b: str) -> bool:
    return bool(a and b) and hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
