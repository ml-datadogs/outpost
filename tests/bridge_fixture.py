"""Generate a synthetic OutpostBar payload without network access or local state."""

import json

from outpost.menubar import build_menubar_payload

if __name__ == "__main__":
    sample = {
        "source": "k8s-prod",
        "services": [{"id": "test", "status": "up", "k8s_ok": True, "k8s_latency_ms": 42}],
        "accounts": [{"provider": "example", "balance": "12.34", "runway_days": 3.5}],
    }
    print(json.dumps(build_menubar_payload(sample, {"telegram_url": "https://example.invalid/"})))
