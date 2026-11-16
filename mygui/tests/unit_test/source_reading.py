"""Helpers for reading Python source in source-inspection unit tests."""

from pathlib import Path


def read_python_source(path):
    """Read Python source while transparently removing an optional UTF-8 BOM."""
    return Path(path).read_text(encoding="utf-8-sig")
