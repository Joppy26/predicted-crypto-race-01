"""Offline sandbox shim for the predicted crypto race entry.

The live trading logic runs elsewhere. Inside the make.fun sandbox there
is no network and nothing to trade with, so this entrypoint has exactly
one job: hand the checker an untouched copy of the bind receipt file.
"""

import os
import sys
from pathlib import Path

RECEIPT_NAME = "PREDICTED.json"


def candidate_sources():
    """Yield receipt paths in the order they should be tried."""
    configured = os.environ.get("MAKEFUN_BOT_DIR")
    if configured:
        yield Path(configured) / RECEIPT_NAME
        return
    yield Path("/bot") / RECEIPT_NAME
    yield Path(__file__).resolve().parent / RECEIPT_NAME


def locate_receipt():
    """Return the first existing receipt path, or None if there is none."""
    for path in candidate_sources():
        if path.is_file():
            return path
    return None


def deliver(receipt_path):
    """Copy the receipt bytes verbatim into the output directory."""
    payload = receipt_path.read_bytes()
    destination_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    destination_dir.mkdir(parents=True, exist_ok=True)
    (destination_dir / RECEIPT_NAME).write_bytes(payload)


def run():
    receipt_path = locate_receipt()
    if receipt_path is None:
        looked = ", ".join(str(path) for path in candidate_sources())
        print(f"error: {RECEIPT_NAME} not found (looked in: {looked})", file=sys.stderr)
        return 1
    deliver(receipt_path)
    return 0


if __name__ == "__main__":
    sys.exit(run())
