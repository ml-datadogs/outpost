"""Loopback-only verification against the real Xray binary, without private feeds."""

import hashlib
import json
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from outpost.happ_json import render_happ_json
from outpost.models import Protocol
from outpost.pools import PoolConfig, Profile
from outpost.render import happ_profiles, profile_key
from outpost.server.pilot import pilot_inbounds

HOST = "127.0.0.1"


@pytest.fixture
def core():
    path = os.getenv("OUTPOST_XRAY") or shutil.which("xray")
    if not path:
        pytest.skip("set OUTPOST_XRAY to verify grouped configurations on Xray")
    return path


def test_every_generated_happ_config_parses(core, node, inventory, tmp_path):
    node.tls_cert_sha256 = "11" * 32
    node.tags.append("happ-pilot")
    node.happ_approved = [profile_key(v, node.ip, node.country) for v in happ_profiles(node).values()]
    cfg = tmp_path / "test.json"
    for profile in Profile:
        body = render_happ_json(
            inventory,
            profile=profile,
            config=PoolConfig(country_limit=6),
            socks_url="socks5://example:test@isp.invalid:1080",
        )
        for entry in json.loads(body):
            cfg.write_text(json.dumps(entry))
            result = subprocess.run([core, "run", "-test", "-c", str(cfg)], capture_output=True, timeout=10)
            assert result.returncode == 0, f"invalid Xray config for {profile}"


class EchoServer(ThreadingHTTPServer):
    probed: bool
    mark: bytes
    delay: float


class Echo(BaseHTTPRequestHandler):
    server: EchoServer

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        if self.path == "/ping":
            time.sleep(self.server.delay)
            self.send_response(204)
            self.end_headers()
            self.server.probed = True
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.server.mark)))
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(self.server.mark)

    do_HEAD = do_GET


def test_group_failover_and_recovery(core, node, inventory, tmp_path, request):
    def echo(mark, delay=0):
        server = EchoServer((HOST, 0), Echo)
        server.mark, server.delay, server.probed = mark, delay, False
        request.addfinalizer(server.server_close)
        request.addfinalizer(server.shutdown)
        Thread(target=server.serve_forever, daemon=True).start()
        return server

    def launch(label, config):
        path = tmp_path / f"{label}.json"
        path.write_text(json.dumps(config))
        proc = subprocess.Popen(
            [core, "run", "-c", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

        def stop():
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=5)

        request.addfinalizer(stop)
        return stop

    def wait_for(ready):
        deadline = time.monotonic() + 22
        while not ready():
            if time.monotonic() >= deadline:
                pytest.fail("Loopback Xray route did not converge")
            time.sleep(0.15)

    def serve(label, inbound, web):
        inbound.update(listen=HOST)
        inbound["streamSettings"]["tlsSettings"]["certificates"] = [
            {"certificateFile": str(cert), "keyFile": str(key)}
        ]
        return launch(
            label,
            {
                "log": {"loglevel": "none"},
                "inbounds": [inbound],
                "outbounds": [
                    {
                        "protocol": "freedom",
                        "settings": {
                            "redirect": f"{HOST}:{web.server_port}",
                            "finalRules": [
                                {"action": "allow", "ip": [HOST], "network": "tcp", "port": web.server_port}
                            ],
                        },
                    }
                ],
            },
        )

    cert, key = tmp_path / "test.crt", tmp_path / "test.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=test.invalid",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        capture_output=True,
        check=True,
    )
    node.sni = "test.invalid"
    node.ip = HOST
    node.tls_cert_sha256 = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).hexdigest()
    a, b, direct = echo(b"primary", 0.01), echo(b"secondary", 0.16), echo(b"direct")
    # Reserve separate loopback ports even on platforms that quickly reuse ephemeral ports.
    with socket.socket() as x, socket.socket() as y, socket.socket() as z:
        for sock in (x, y, z):
            sock.bind((HOST, 0))
        port, node.ports.trojan, node.ports.xhttp = [s.getsockname()[1] for s in (x, y, z)]
    node.protocols = [Protocol.TROJAN]
    other = node.model_copy(deep=True)
    other.id, other.provider = "alternate", "other"
    other.tags.append("happ-pilot")
    other.happ_approved = [profile_key(happ_profiles(other)["xhttp"], HOST, "NL")]
    inventory.upsert(other)
    primary = {
        "protocol": "trojan",
        "port": node.ports.trojan,
        "settings": {"clients": [{"password": node.secrets.trojan_password}]},
        "streamSettings": {"network": "tcp", "security": "tls", "tlsSettings": {}},
    }
    secondary = pilot_inbounds(other)[0]
    stop_a = serve("primary", primary, a)
    stop_b = serve("secondary", secondary, b)
    config = json.loads(render_happ_json(inventory, config=PoolConfig(direct_cidrs=())))[1]
    incoming = config["inbounds"][0]
    incoming["port"] = port
    password = secrets.token_hex(16)
    incoming["settings"].update(auth="password", accounts=[{"user": "test", "pass": password}])
    config["observatory"].update(probeUrl=f"http://{HOST}:{direct.server_port}/ping", probeInterval="1s")
    launch("client", config)

    def get(host, *, http_host=None):
        result = subprocess.run(
            [
                "curl",
                "-q",
                "--noproxy",
                "",
                "--proxy",
                f"socks5h://test:{password}@{HOST}:{port}",
                "-fs",
                "--max-time",
                "1",
                *(["--header", f"Host: {http_host}"] if http_host else []),
                f"http://{host}:{direct.server_port}/test",
            ],
            capture_output=True,
            timeout=4,
        )
        return result.stdout if result.returncode == 0 else None

    def selected():
        return get(HOST)

    # The same HTTP server is reachable directly as localhost. A direct fallback
    # for the IP literal would return b"direct", so a leak cannot look like an outage.
    wait_for(lambda: a.probed and b.probed)
    wait_for(lambda: selected() == b"primary")
    # Keep the actual destination on loopback. Only the sniffed domain changes.
    assert get(HOST, http_host="test.ru") == b"direct"
    assert get(HOST, http_host="test.xn--p1ai") == b"direct"
    assert get(HOST, http_host="test.ru.example") == b"primary"
    stop_a()
    wait_for(lambda: selected() == b"secondary")
    stop_b()
    # Both servers really are gone. The independent direct route must keep working.
    time.sleep(2)
    assert selected() is None
    assert get("localhost") == b"direct"
    assert get(HOST, http_host="test.ru") == b"direct"
    assert get(HOST, http_host="test.xn--p1ai") == b"direct"
    serve("primary", primary, a)
    wait_for(lambda: selected() == b"primary")
