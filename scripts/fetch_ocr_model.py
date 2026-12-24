#!/usr/bin/env python3
"""Fetch the OCR model used by the captcha-solver service.

The model ships inside the ``ddddocr`` wheel on PyPI (MIT). It is not committed to the
repository: this script downloads the wheel and extracts ``ddddocr/common_old.onnx``,
so a fresh clone can build the service without any account, key or paid service.

Usage::

    python scripts/fetch_ocr_model.py [target_dir]

The default target is ``captcha-solver/models``.
"""

from __future__ import annotations

import io
import json
import sys
import urllib.request
import zipfile
from pathlib import Path

PACKAGE = "ddddocr"
VERSION = "1.6.1"
MEMBER = "ddddocr/common_old.onnx"
MIN_BYTES = 1_000_000
USER_AGENT = "aigopushtg-fetch-ocr-model"


def wheel_url() -> str:
    request = urllib.request.Request(
        f"https://pypi.org/pypi/{PACKAGE}/{VERSION}/json",
        headers={"User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        payload = json.load(response)
    for entry in payload["urls"]:
        if entry["filename"].endswith(".whl"):
            return str(entry["url"])
    raise SystemExit(f"no wheel published for {PACKAGE} {VERSION}")


def main() -> int:
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "captcha-solver/models")
    target.mkdir(parents=True, exist_ok=True)
    destination = target / "common_old.onnx"
    if destination.exists() and destination.stat().st_size >= MIN_BYTES:
        print(f"already present: {destination} ({destination.stat().st_size} bytes)")
        return 0

    url = wheel_url()
    print(f"downloading {url}")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=600) as response:
        payload = response.read()

    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        data = archive.read(MEMBER)
    if len(data) < MIN_BYTES:
        raise SystemExit(f"unexpectedly small model: {len(data)} bytes")
    destination.write_bytes(data)
    print(f"wrote {destination} ({len(data)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
