"""Sandbox entrypoint for predicted-perps-week-01 (Meridian Perps Momentum).

This program does exactly one thing: copy PREDICTED.json from the bot
directory (MAKEFUN_BOT_DIR, default /bot) into the output directory
(MAKEFUN_OUTPUT_DIR, default /output), creating the output directory when it
does not exist. It performs no network access, uses no randomness, reads no
secrets and always produces the same bytes from the same input.

Exit code 0 when the copy succeeds, 1 with a message on stderr otherwise.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys

DEFAULT_BOT_DIR = "/bot"
DEFAULT_OUTPUT_DIR = "/output"
PAYLOAD_NAME = "PREDICTED.json"


def _env_path(name: str, default: str) -> Path:
    value = os.environ.get(name, "").strip()
    return Path(value if value else default)


def main() -> int:
    bot_dir = _env_path("MAKEFUN_BOT_DIR", DEFAULT_BOT_DIR)
    output_dir = _env_path("MAKEFUN_OUTPUT_DIR", DEFAULT_OUTPUT_DIR)
    source = bot_dir / PAYLOAD_NAME
    destination = output_dir / PAYLOAD_NAME

    try:
        payload = source.read_bytes()
        output_dir.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(payload)
    except OSError as exc:
        print(
            f"predicted-perps-week-01: could not copy {source} to {destination}: {exc}",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
