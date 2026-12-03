"""Phase 2 text-only verification, independent of the chat routing layer."""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

import httpx

from .._logging import logger
from .war_state import normalize_faction


class TurnIntent(StrEnum):
    CHAT = "chat"
    DEFINITION = "definition"
    FACT = "fact"
    RECOMMENDATION = "recommendation"
    IMAGE = "image"


class RecognitionState(StrEnum):
    UNKNOWN = "unknown"
    AMBIGUOUS = "ambiguous"
    CONFIRMED = "confirmed"


class FactKind(StrEnum):
    ARSENAL = "arsenal"
    WARFRONT = "warfront"


class FactStatus(StrEnum):
    OK = "ok"
    DISABLED = "disabled"
    DENIED = "denied"
    NOT_REQUESTED = "not_requested"
    UNRESOLVED = "unresolved"
    UNAVAILABLE = "unavailable"
    STALE = "stale"
    TIMEOUT = "timeout"


@dataclass(frozen=True, slots=True)
class FactRequest:
    intent: TurnIntent
    recognition: RecognitionState
    kind: FactKind
    # Trusted resolution output: canonical equipment ID or faction.
    target: str


@dataclass(frozen=True, slots=True)
class FactSourceSnapshot:
    """Provenance of a catalog snapshot used for the result."""

    source: str
    catalog_version: str | None = None
    cache_saved_at: float | None = None


@dataclass(frozen=True, slots=True)
class FactResult:
    status: FactStatus
    text: str = ""
    source: str | None = None
    game_version: str | None = None
    data_at: float | None = None
    fetched_at: float | None = None
    source_snapshots: tuple[FactSourceSnapshot, ...] = ()


class FactService(Protocol):
    async def get_arsenal_fact(self, entity_id: str) -> FactResult: ...

    async def get_cached_warfront_fact(self, faction: str) -> FactResult: ...


class FactConfig(Protocol):
    hd2_text_fact_enabled: bool
    hd2_natural_language_enabled: bool
    llm_tools_enabled: bool


async def verify_text_fact(
    config: FactConfig,
    service: FactService | None,
    request: FactRequest,
    *,
    hd2_nl_allowed: bool,
    deadline: float,
) -> FactResult:
    """Verify an already resolved fact request under the current turn's permissions."""

    if not config.hd2_text_fact_enabled:
        return FactResult(FactStatus.DISABLED)
    if not (
        hd2_nl_allowed
        and config.hd2_natural_language_enabled
        and config.llm_tools_enabled
    ):
        return FactResult(FactStatus.DENIED)
    if request.intent is not TurnIntent.FACT:
        return FactResult(FactStatus.NOT_REQUESTED)
    target = request.target.strip()
    if request.recognition is not RecognitionState.CONFIRMED or not target:
        return FactResult(FactStatus.UNRESOLVED, "尚未确认具体的游戏对象。")

    if request.kind is FactKind.WARFRONT:
        target = normalize_faction(target)
        if target not in {"Terminids", "Automaton", "Illuminate"}:
            return FactResult(FactStatus.UNRESOLVED, "尚未确认具体的战线。")
    if service is None:
        return FactResult(FactStatus.UNAVAILABLE, "暂时没有可用的资料。")
    if not math.isfinite(deadline) or deadline <= asyncio.get_running_loop().time():
        return FactResult(FactStatus.TIMEOUT, "本轮查证时间已用完。")

    try:
        async with asyncio.timeout_at(deadline):
            if request.kind is FactKind.ARSENAL:
                # Same text backend used by the existing hd2data internal=true path.
                return await service.get_arsenal_fact(target)
            elif request.kind is FactKind.WARFRONT:
                return await service.get_cached_warfront_fact(target)
    except (TimeoutError, httpx.TimeoutException):
        return FactResult(FactStatus.TIMEOUT, "本轮查证超时。")
    except (httpx.TransportError, TypeError, ValueError, OSError, AttributeError):
        logger.warning("[HD2] text fact verification failed", exc_info=True)

    return FactResult(FactStatus.UNAVAILABLE, "暂时没有可核验的资料。")
