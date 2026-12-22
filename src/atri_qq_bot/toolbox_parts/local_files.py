"""Allow-list for local files the toolbox may read.

Local path analysis is opt-in (TOOLBOX_LOCAL_FILE_ACCESS=true) and restricted to
explicitly configured roots (TOOLBOX_LOCAL_FILE_ROOTS, path-separator list) plus
the bot media/cache directories. Chat messages and OneBot events are untrusted
input and must not be able to read .env, memory databases, SSH keys, etc.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..runtime.paths import DATA_DIR


_DEFAULT_SUBDIRS = ("media", "cache", "tmp", "temp", "downloads", "stickers", "voice")


def _truthy(value: object) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def local_file_access_enabled(config: Any = None) -> bool:
    if config is not None and bool(getattr(config, "toolbox_local_file_access", False)):
        return True
    return _truthy(os.getenv("TOOLBOX_LOCAL_FILE_ACCESS", ""))


def _allowed_roots(config: Any = None) -> list[Path]:
    roots: list[Path] = []
    config_roots = getattr(config, "toolbox_local_file_roots", ()) if config is not None else ()
    for item in config_roots or ():
        if str(item).strip():
            roots.append(Path(str(item)).expanduser())
    override = str(os.getenv("TOOLBOX_LOCAL_FILE_ROOTS", "") or "").strip()
    if override:
        for raw in override.split(os.pathsep):
            item = raw.strip()
            if item:
                roots.append(Path(item).expanduser())
    for name in _DEFAULT_SUBDIRS:
        roots.append(DATA_DIR / name)
    return roots


def allowed_local_file(value: str | Path, *, config: Any = None) -> Path | None:
    if not local_file_access_enabled(config):
        return None
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        candidate = Path(raw).expanduser().resolve()
    except (OSError, ValueError):
        return None
    if not candidate.is_file():
        return None
    for root in _allowed_roots(config):
        try:
            resolved_root = root.expanduser().resolve()
            candidate.relative_to(resolved_root)
        except (OSError, ValueError):
            continue
        return candidate
    return None
