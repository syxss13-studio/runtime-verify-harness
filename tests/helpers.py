"""Shared helpers for the test suite."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def write_script(directory: Path, name: str, body: str) -> str:
    """Write a small Python script and return its path as a string."""
    path = directory / name
    path.write_text(body, encoding="utf-8")
    return str(path)


def write_config(directory: Path, data: dict, name: str = "pipeline.json") -> Path:
    path = directory / name
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path
