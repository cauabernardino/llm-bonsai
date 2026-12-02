"""Credentials as a .env file: what `credentials backup` writes and `credentials import` reads.

The platform itself keeps them in the cluster (clients/credentials.py); a file is only a copy.
"""

import os
from collections.abc import Mapping
from pathlib import Path

from dotenv import dotenv_values, set_key

from llm_bonsai.errors import LabError


def read(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise LabError(f"no {path}")
    return {name: value for name, value in dotenv_values(path, interpolate=False).items() if value}


def write(path: Path, values: Mapping[str, str]) -> None:
    """A new file, readable by its owner only: it holds every password and key of the platform."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))  # created private, never reused
    except FileExistsError:
        raise LabError(f"{path} already exists; pick a new file") from None
    for name, value in sorted(values.items()):
        set_key(path, name, value)
