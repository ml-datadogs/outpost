"""Build a mobile or interface-bound Xray outbound from an Outpost share link."""

from __future__ import annotations

from ipaddress import ip_address
from typing import Optional
from urllib.parse import parse_qsl, unquote, urlsplit

from .server.pilot import GECKO_PACKET_SIZE, hy2_mask


def client_outbound(link: str, ip: str, interface: Optional[str] = None) -> dict:
    """Interpret the share-link subset used by Outpost, preserving auth and certificate checks."""
    url = urlsplit(link)
    q = dict(parse_qsl(url.query))
    allowed = {
        "security",
        "encryption",
        "type",
        "sni",
        "fp",
        "pbk",
        "sid",
        "spx",
        "flow",
        "pcs",
        "path",
        "mode",
        "alpn",
        "obfs",
        "obfs-password",
        "obfs-packet-size",
    }
    if q.keys() - allowed or q.get("encryption", "none") != "none":
        raise ValueError("Unsupported share-link parameters")
    port = url.port
    if not port or not url.username:
        raise ValueError("Profile needs an endpoint and credentials")
    auth = unquote(url.username)
    endpoint = {"address": str(ip_address(ip)), "port": port}
    stream: dict = {}
    if interface is not None:
        stream["sockopt"] = {"interface": interface}
    security = q.get("security", "tls")
    if security == "reality":
        stream["realitySettings"] = {
            "publicKey": q["pbk"],
            "shortId": q["sid"],
            "serverName": q["sni"],
            "fingerprint": q.get("fp", "firefox"),
            "spiderX": q.get("spx", "/"),
        }
    elif security == "tls":
        tls: dict = {"serverName": q.get("sni", url.hostname)}
        if q.get("pcs"):
            tls["pinnedPeerCertSha256"] = q["pcs"]
        if q.get("alpn"):
            tls["alpn"] = q["alpn"].split(",")
        stream["tlsSettings"] = tls
    else:
        raise ValueError("Profile requires TLS or REALITY")
    stream["security"] = security
    stream["network"] = q.get("type", "tcp")
    if stream["network"] == "xhttp":
        stream["xhttpSettings"] = {"path": q["path"], "mode": q.get("mode", "auto")}
    elif stream["network"] not in ("tcp", "raw"):
        raise ValueError("Unsupported transport")
    if url.scheme == "vless":
        user = {"id": auth, "encryption": "none", "flow": q.get("flow", "")}
        settings = {"vnext": [dict(endpoint, users=[user])]}
        protocol = "vless"
    elif url.scheme == "trojan":
        settings = {"servers": [dict(endpoint, password=auth)]}
        protocol = "trojan"
    elif url.scheme in {"hy2", "hysteria2"}:
        protocol = "hysteria"
        settings = dict(endpoint, version=2)
        stream.update(network="hysteria", hysteriaSettings={"version": 2, "auth": auth})
        if q.get("obfs"):
            if q["obfs"] not in {"salamander", "gecko"}:
                raise ValueError("Unsupported Hysteria obfuscation")
            size = q.get("obfs-packet-size", GECKO_PACKET_SIZE) if q["obfs"] == "gecko" else ""
            stream["finalmask"] = hy2_mask(q["obfs-password"], size)
    else:
        raise ValueError("Unsupported protocol")
    return {"protocol": protocol, "settings": settings, "streamSettings": stream}
