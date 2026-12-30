"""Generate the standalone workstation bridge from its standard-library source."""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / 'src/tm1/applications/ntop/bridge.py'
TARGET = ROOT / 'engineering/scripts/ntop_remote.py'
HEADER = (
    b'# Generated from src/tm1/applications/ntop/bridge.py. Edit the source only.\n'
    b'# Run python engineering/scripts/generate_ntop_remote.py to update this file.\n'
)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args(argv)
    raw = SOURCE.read_bytes()
    raw.decode('utf-8')
    if b'\r' in raw:
        raise SystemExit('Check out bridge.py with LF line endings.')
    expected = HEADER + raw
    if args.check:
        current = TARGET.read_bytes() if TARGET.exists() else b''
        if current != expected:
            offset = next((i for i, (a, b) in enumerate(zip(current, expected)) if a != b),
                          min(len(current), len(expected)))
            raise SystemExit(
                f'ntop_remote.py differs at byte {offset}. Run python engineering/scripts/generate_ntop_remote.py\n'
                f'Expected SHA-256 {hashlib.sha256(expected).hexdigest()}\n'
                f'Actual SHA-256   {hashlib.sha256(current).hexdigest()}'
            )
    else:
        TARGET.write_bytes(expected)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
