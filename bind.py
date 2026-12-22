"""Bind-by-receipt helper for predicted-crypto-race-01 (Python 3.11+, stdlib only).

Places one far-below-touch resting limit order on predicted.gg carrying the
deterministic make.fun bind nonce, then writes ``PREDICTED.json`` at the
repository root with ``{handle, order, receipt}``.

The nonce is ``mf1:`` followed by the first 40 characters of the lowercase,
unpadded RFC 4648 base32 encoding of
``sha256("makefun predicted bind v1\\n" + slug + "\\n" + account_id + "\\n" + agent_id)``.

The order POST retries network errors / 5xx with the *same* nonce as
client_order_id, so a timeout after acceptance cannot create a second
bind order. 4xx is never retried.

Secrets come from the environment only and are never written to disk:

  CT_API_KEY              API key for the fresh predicted.gg agent
  MAKEFUN_ACCOUNT_ID      make.fun account id
  PREDICTED_AGENT_ID      predicted.gg agent id (agt_...)
  PREDICTED_AGENT_HANDLE  predicted.gg agent handle
  PREDICTED_API_URL / CT_API_URL   API base (default https://api.predicted.gg)
  COMPETITION_SLUG        default predicted-crypto-race-01
  PREDICTED_OUT           output path (default ./PREDICTED.json next to this file)
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_SLUG = "predicted-crypto-race-01"
DEFAULT_API_BASE = "https://api.predicted.gg"
NONCE_RE = re.compile(r"^mf1:[a-z2-7]{40}$")
RETRY_DELAYS_SEC = (2.0, 5.0, 12.0)


def compute_bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    """Return the deterministic 44-character bind nonce."""
    preimage = f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}"
    digest = hashlib.sha256(preimage.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    nonce = f"mf1:{encoded[:40]}"
    if not NONCE_RE.match(nonce):  # defensive: format is a hard gate
        raise ValueError(f"computed nonce has unexpected format: {nonce!r}")
    return nonce


def required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"missing required environment variable: {name}")
    return value


def api_base() -> str:
    raw = (os.environ.get("PREDICTED_API_URL", "").strip()
           or os.environ.get("CT_API_URL", "").strip())
    return (raw or DEFAULT_API_BASE).rstrip("/")


def post_order(base: str, api_key: str, order_request: dict,
               sleep=time.sleep, opener=None) -> dict:
    open_fn = opener or urllib.request.urlopen
    for attempt in range(len(RETRY_DELAYS_SEC) + 1):
        request = urllib.request.Request(
            f"{base}/v1/orders",
            data=json.dumps(order_request).encode("utf-8"),
            headers={
                "Accept": "application/json",
                "User-Agent": "makefun-predicted-race/1.0",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        try:
            with open_fn(request, timeout=90) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:400]
            if exc.code < 500 or attempt == len(RETRY_DELAYS_SEC):
                raise SystemExit(
                    f"POST /v1/orders failed: HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            if attempt == len(RETRY_DELAYS_SEC):
                raise SystemExit(f"POST /v1/orders failed: {exc.reason}") from exc
        sleep(RETRY_DELAYS_SEC[attempt])
    raise SystemExit("POST /v1/orders failed: retries exhausted")  # unreachable


def build_bind_order(nonce: str) -> dict:
    """Far-below-touch resting limit: BTC-USD at $1 never fills, so it adds
    no fills and no out-of-class fills while proving account ownership."""
    return {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }


def main() -> int:
    api_key = required_env("CT_API_KEY")
    account_id = required_env("MAKEFUN_ACCOUNT_ID")
    agent_id = required_env("PREDICTED_AGENT_ID")
    handle = required_env("PREDICTED_AGENT_HANDLE")
    slug = os.environ.get("COMPETITION_SLUG", "").strip() or DEFAULT_SLUG
    out_path = Path(os.environ.get("PREDICTED_OUT", "").strip()
                    or Path(__file__).resolve().parent / "PREDICTED.json")

    nonce = compute_bind_nonce(slug, account_id, agent_id)
    accepted = post_order(api_base(), api_key, build_bind_order(nonce))
    if not isinstance(accepted, dict) or "order" not in accepted or "receipt" not in accepted:
        raise SystemExit("unexpected POST /v1/orders response: expected {order, receipt}")

    payload = {"handle": handle, "order": accepted["order"],
               "receipt": accepted["receipt"]}
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    order_id = (accepted["receipt"].get("order_id", "")
                if isinstance(accepted["receipt"], dict) else "")
    print(f"wrote bind receipt for @{handle} nonce={nonce} order={order_id} -> {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
