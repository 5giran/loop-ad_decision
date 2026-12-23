"""Download the database schemas this service is written against.

The schemas belong to the team's public Data Source Contract repository. This
repository must not hold a copy of them (tests/test_generation_contract.py
checks the working tree for one), so the demo stack downloads them at a pinned
commit into Docker volumes and verifies each file by SHA-256. The commit is
the one the Run Contract Gate pins as its fixed contract.

Usage: fetch_contract_schema.py OUTPUT_DIRECTORY
Writes OUTPUT_DIRECTORY/postgres/schema.sql and OUTPUT_DIRECTORY/clickhouse/schema.sql.
Uses only the standard library so it runs on a plain Python image.
"""
from __future__ import annotations

import hashlib
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

CONTRACT_SHA = "0ec2cef0290f4659ad21ccc1dd2a20df2801ff50"
BASE_URL = (
    "https://raw.githubusercontent.com/"
    f"krafton-jungle-project-4team/loop-ad_data-source_contract/{CONTRACT_SHA}"
)
SCHEMA_SHA256 = {
    "postgres/schema.sql": "bad4948fe47485e7508a3cd389e9db84fdda3edfed4a1f4883b03554bcb38691",
    "clickhouse/schema.sql": "c1035c2768f0384ddeca7ec4495f5f2a9c29181d2f46fac6946721b61e1d7e8d",
}
ATTEMPTS = 3


class SchemaMismatchError(Exception):
    pass


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def download(url: str) -> bytes:
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(url, timeout=30) as response:
                return response.read()
        except (urllib.error.URLError, TimeoutError):
            if attempt == ATTEMPTS:
                raise
            time.sleep(2 * attempt)
    raise AssertionError("unreachable")


def fetch(path: str, expected: str, output: Path, *, downloader=download) -> str:
    """Place one verified schema file under output and say how it got there."""
    target = output / path
    if target.is_file() and sha256(target.read_bytes()) == expected:
        return "cached"
    data = downloader(f"{BASE_URL}/{path}")
    actual = sha256(data)
    if actual != expected:
        raise SchemaMismatchError(f"sha256 mismatch for {path}: expected {expected}, got {actual}")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".tmp")
    temporary.write_bytes(data)
    temporary.replace(target)
    return "downloaded"


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__.split("Usage: ")[1].splitlines()[0], file=sys.stderr)
        return 2
    output = Path(argv[1])
    try:
        for path, expected in SCHEMA_SHA256.items():
            print(f"{fetch(path, expected, output)}: {path}")
    except SchemaMismatchError as error:
        print(error, file=sys.stderr)
        return 1
    print(f"contract schemas at {CONTRACT_SHA} are ready")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
