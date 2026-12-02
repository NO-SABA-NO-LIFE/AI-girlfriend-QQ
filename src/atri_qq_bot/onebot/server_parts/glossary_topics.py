"""Bounded turn-local topic continuity for the opt-in HD2 glossary."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass

_TTL_SECONDS = 300
_CONVERSATION_LIMIT = 64
_GLOBAL_LIMIT = 2048

TopicKey = tuple[int, str, int]


@dataclass(frozen=True)
class _TopicEntry:
    expires_at: float
    entity_ids: tuple[str, ...]


class GlossaryTopics:
    def __init__(self) -> None:
        self._topics: OrderedDict[TopicKey, _TopicEntry] = OrderedDict()

    def get(self, key: TopicKey, now: float) -> tuple[str, ...]:
        entry = self._topics.get(key)
        if entry is None:
            return ()
        if entry.expires_at <= now:
            self.discard(key)
            return ()
        self._topics.move_to_end(key)
        return entry.entity_ids

    def discard(self, key: TopicKey) -> None:
        self._topics.pop(key, None)

    def remember(self, key: TopicKey, entity_ids: tuple[str, ...], now: float) -> None:
        expired = [other for other, entry in self._topics.items() if entry.expires_at <= now]
        for other in expired:
            self.discard(other)
        self._topics[key] = _TopicEntry(now + _TTL_SECONDS, entity_ids)
        self._topics.move_to_end(key)
        matching = [other for other in self._topics if other[:2] == key[:2]]
        if len(matching) > _CONVERSATION_LIMIT:
            self.discard(matching[0])
        if len(self._topics) > _GLOBAL_LIMIT:
            self._topics.popitem(last=False)
