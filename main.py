#!/usr/bin/env python3
"""Sandbox entrypoint for predicted-perps-week-01 (Solstice Perp Momentum).

Offline and deterministic: copies the bound PREDICTED.json receipt into the
output directory byte for byte. The live trading bot is bot.py and runs
outside the sandbox; nothing here touches the network or any secret.
"""

import os
import shutil
import sys
from pathlib import Path


def find_receipt() -> Path:
    candidates = [Path("/bot/PREDICTED.json"), Path(__file__).resolve().parent / "PREDICTED.json"]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("PREDICTED.json not found beside main.py or at /bot/PREDICTED.json")


def main() -> int:
    os.umask(0o022)
    source = find_receipt()
    out_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output")
    # Only ever create the directory; never remove it (it may be a mount point
    # owned by the grader, and deleting it fails the run).
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "PREDICTED.json"
    data = source.read_bytes()
    target.write_bytes(data)
    os.chmod(target, 0o644)
    if target.read_bytes() != data:
        raise IOError("PREDICTED.json copy is not byte-identical to the source receipt")
    return 0


if __name__ == "__main__":
    sys.exit(main())
