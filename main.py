"""Sandbox entrypoint for predicted-crypto-race-01 (Python 3.11+, stdlib only).

The make.fun grading sandbox runs offline with no environment secrets. Its
only job is to copy the bind receipt ``PREDICTED.json`` from the bot
directory to the output directory, byte for byte. Live trading happens
outside the sandbox in ``bot.py`` on the entrant's own machine.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

# The bind receipt filename is fixed by the race rules; keep it in one
# place so the source lookup and the copy target can never drift apart.
RECEIPT_NAME = "PREDICTED.json"


def resolve_source(bot_dir: Path) -> Path:
    """Return the PREDICTED.json to copy, preferring the bot directory.

    Falls back to the directory containing this script, which is where the
    receipt lives in the repository layout.
    """
    candidate = bot_dir / RECEIPT_NAME
    if candidate.is_file():
        return candidate
    return Path(__file__).resolve().parent / RECEIPT_NAME


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    source = resolve_source(bot_dir)
    if not source.is_file():
        print(f"PREDICTED.json not found in {bot_dir} or script directory",
              file=sys.stderr)
        return 1
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, output_dir / RECEIPT_NAME)
    except OSError as exc:
        print(f"could not copy PREDICTED.json: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
