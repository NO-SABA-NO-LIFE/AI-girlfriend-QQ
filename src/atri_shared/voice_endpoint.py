"""Read the local speech endpoint without loading a model or changing settings."""

from __future__ import annotations

import os
import secrets
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

from atri_qq_bot.runtime.paths import ENV_PATH, PROJECT_ROOT


def validate_port(value: object) -> int:
    if isinstance(value, bool) or not str(value).isascii() or not str(value).isdigit():
        raise ValueError("端口必须是 1–65535 的整数")
    port = int(str(value))
    if not 1 <= port <= 65535:
        raise ValueError("端口必须是 1–65535 的整数")
    return port


def local_voice_port(default: int = 8790) -> int:
    # Prefer the saved file over a desktop process's stale environment.
    values = dotenv_values(ENV_PATH, encoding="utf-8-sig")
    url = str(values.get("VOICE_SERVICE_URL") or os.getenv("VOICE_SERVICE_URL", ""))
    try:
        parsed = urlsplit(url)
        if parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}:
            return validate_port(parsed.port if parsed.port is not None else 80)
    except ValueError:
        pass
    # A remote bot endpoint does not change which local service we manage.
    return default


def local_voice_url() -> str:
    return f"http://127.0.0.1:{local_voice_port()}"


def qq_voice_profile() -> str:
    """Follow QQ's saved voice without starting QQ or caching stale UI settings."""
    values = dotenv_values(ENV_PATH, encoding="utf-8-sig")
    return str(values.get("VOICE_PROFILE") or os.getenv("VOICE_PROFILE") or "atri").strip()


def voice_service_token() -> str:
    """Return a shared token for the local voice HTTP service.

    Uses ATRI_VOICE_SERVICE_TOKEN when configured, otherwise a persistent
    0600 token file under data/voice so bot and service processes agree.
    """
    configured = str(os.getenv("ATRI_VOICE_SERVICE_TOKEN", "") or "").strip()
    if not configured:
        try:
            configured = str(
                dotenv_values(ENV_PATH, encoding="utf-8-sig").get(
                    "ATRI_VOICE_SERVICE_TOKEN"
                )
                or ""
            ).strip()
        except Exception:
            configured = ""
    if configured:
        return configured
    token_path = Path(
        os.getenv("ATRI_VOICE_TOKEN_FILE")
        or (PROJECT_ROOT / "data" / "voice" / "service.token")
    ).expanduser()
    try:
        existing = token_path.read_text(encoding="utf-8").strip()
        if len(existing) >= 24:
            return existing
    except OSError:
        pass
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    try:
        fd = os.open(str(token_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return token_path.read_text(encoding="utf-8").strip() or token
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(token)
        os.chmod(token_path, 0o600)
    except OSError:
        pass
    return token
