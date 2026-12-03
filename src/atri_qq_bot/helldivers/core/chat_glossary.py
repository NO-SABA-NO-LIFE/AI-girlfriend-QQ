"""Build and query the offline, reviewed HD2 chat glossary."""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from enum import StrEnum
from threading import Lock
from types import MappingProxyType
from typing import Iterable, Iterator, Mapping

from .glossary_assets import (
    AssetCandidate,
    GlossaryAssets,
    load_glossary_assets,
    normalize_alias_key,
)

_MAX_INPUT = 4_096
_MAX_HINT_ITEMS = 3
_MAX_HINT_CHARS = 300
_LOAD_RETRY_SECONDS = 30
_LOGGER = logging.getLogger("atri.onebot.glossary")
_ASCII_TOKEN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_CLAUSE_SEPARATOR = re.compile(r"([,;.!?。\n\r]+)")
_AFTER_CLAUSE_START = r"(?:^|[,;.!?。\n\r])\s*"
_CONTINUATION = re.compile(
    _AFTER_CLAUSE_START + r"(?:那|刚才说的|前面说的|上面说的|刚说的|接着说|所以|它)"
)
_TOPIC_ONLY = re.compile(
    r"(?:那么?\s*)?(?:那把|那支|那件|那台|那个|那款|这把|这款|它)"
    r"\s*(?:呢|怎么样|好用吗|怎么用)[?。!. ]*"
)
_TOPIC_CHANGE = re.compile(
    r"(?:换(?:个)?游戏|换个话题|不是说这个|说的不是|我说的是|我指的是)"
)
_GAME_NAMES = {"hd2": ("hd2", "helldivers 2", "helldivers2", "绝地潜兵2", "绝地战兵2")}
_NEGATED_GAME_PREFIXES = (
    "不是", "不是在聊", "不是在玩", "不聊", "不玩", "没在玩", "先不说", "不讨论",
)
_NEGATED_ENTITY_PREFIX = re.compile(r"(?<!是)不是(?:在说|说的?)?\s*(?:[那这][把支个件]\s*)?$")
_CORRECTION_START = re.compile(r"\s*(?:而是|其实是|我是说|我说的是|我指的是|是(?!不是))")
_MANUAL_QUOTES = {"“": "”", "‘": "’", "「": "」", "『": "』", '"': '"', "'": "'"}


class GlossaryState(StrEnum):
    NONE = "none"
    UNCONFIRMED = "unconfirmed"
    AMBIGUOUS = "ambiguous"
    CONFIRMED = "confirmed"


@dataclass(frozen=True, slots=True)
class VerifiedQuote:
    """Plain text from a quote already verified by the message transport."""

    text: str


@dataclass(frozen=True, slots=True)
class GlossaryCandidate:
    game_id: str
    kind: str
    entity_id: str
    display_name: str
    alias: str
    strength: str
    usage_note: str

    @classmethod
    def from_asset(cls, row: AssetCandidate) -> GlossaryCandidate:
        return cls(
            row.game_id,
            row.kind,
            row.entity_id,
            row.display_name,
            row.alias,
            row.strength,
            row.usage_note,
        )


@dataclass(frozen=True, slots=True)
class GlossaryResult:
    state: GlossaryState
    candidates: tuple[GlossaryCandidate, ...] = ()
    confirmed: tuple[GlossaryCandidate, ...] = ()
    prompt_hint: str = ""
    reason: str = "no_match"
    injected: tuple[GlossaryCandidate, ...] = ()


def _ascii_alnum(char: str) -> bool:
    return char.isascii() and char.isalnum()


def continues_topic(text: str) -> bool:
    """Recognize explicit continuation without accepting a topic change."""

    if len(text) > _MAX_INPUT:
        return False
    normalized = normalize_alias_key(text)
    return bool(_CONTINUATION.search(normalized)) and not _blocks_previous_topic(normalized)


def is_topic_only_followup(text: str) -> bool:
    """Match a short, explicit reference suitable for a single saved topic."""

    return len(text) <= 48 and bool(_TOPIC_ONLY.fullmatch(normalize_alias_key(text)))


def _blocks_previous_topic(text: str) -> bool:
    return bool(_TOPIC_CHANGE.search(text)) or _Text(text).rejects_game("hd2")


def _negated_game(text: str, start: int) -> bool:
    return text[max(0, start - 8) : start].rstrip().endswith(_NEGATED_GAME_PREFIXES)


def _negated_entity(text: str, start: int) -> bool:
    return bool(_NEGATED_ENTITY_PREFIX.search(text[max(0, start - 24) : start]))


def _mask_manual_quotes(text: str) -> str:
    """Remove quoted-within-quoted evidence without joining words around it."""
    closers = []
    kept = []
    for index, char in enumerate(text):
        apostrophe = (
            char in {"'", "’"}
            and 0 < index < len(text) - 1
            and _ascii_alnum(text[index - 1])
            and _ascii_alnum(text[index + 1])
        )
        if not apostrophe and closers and char == closers[-1]:
            closers.pop()
            kept.append(" ")
        elif not apostrophe and char in _MANUAL_QUOTES:
            closers.append(_MANUAL_QUOTES[char])
            kept.append(" ")
        else:
            kept.append(" " if closers else char)
    return "".join(kept)


@dataclass(frozen=True, slots=True)
class _Text:
    value: str
    token_starts: frozenset[int]
    token_ends: frozenset[int]

    def __init__(self, value: str) -> None:
        tokens = tuple(_ASCII_TOKEN.finditer(value))
        object.__setattr__(self, "value", value)
        object.__setattr__(self, "token_starts", frozenset(token.start() for token in tokens))
        object.__setattr__(self, "token_ends", frozenset(token.end() for token in tokens))

    def spans(self, phrase: str) -> Iterator[tuple[int, int]]:
        if not phrase:
            return
        start = self.value.find(phrase)
        while start >= 0:
            end = start + len(phrase)
            if (
                (not _ascii_alnum(phrase[0]) or start in self.token_starts)
                and (not _ascii_alnum(phrase[-1]) or end in self.token_ends)
            ):
                yield start, end
            start = self.value.find(phrase, start + 1)

    def mentions_game(self, game_id: str) -> bool:
        return any(
            not _negated_game(self.value, start)
            for name in _GAME_NAMES.get(game_id, ())
            for start, _ in self.spans(name)
        )

    def rejects_game(self, game_id: str) -> bool:
        return any(
            _negated_game(self.value, start)
            for name in _GAME_NAMES.get(game_id, ())
            for start, _ in self.spans(name)
        )


def _clauses(text: str) -> Iterable[tuple[_Text, frozenset[str], bool]]:
    parts = _CLAUSE_SEPARATOR.split(text)
    for index in range(0, len(parts), 2):
        preceding_topic = frozenset()
        after_comma = index >= 2 and parts[index - 1] == ","
        if after_comma:
            label = parts[index - 2].strip()
            preceding_topic = frozenset(game for game, names in _GAME_NAMES.items() if label in names)
        yield _Text(parts[index]), preceding_topic, after_comma


@dataclass(frozen=True, slots=True)
class _Hit:
    start: int
    end: int
    rows: tuple[AssetCandidate, ...]


def _hits(
    text: _Text, aliases: Mapping[str, tuple[AssetCandidate, ...]],
) -> tuple[list[_Hit], list[tuple[int, int]], set[tuple[str, str]]]:
    hits = [_Hit(start, end, rows) for key, rows in aliases.items() for start, end in text.spans(key)]
    # Reserve the most specific span even when its candidate is excluded. A
    # shorter alias inside that span must not reinstate the rejected context.
    occupied = bytearray(len(text.value))
    accepted = []
    excluded_spans = []
    rejected_entities: set[tuple[str, str]] = set()
    for hit in sorted(hits, key=lambda item: (item.start - item.end, item.start)):
        if any(occupied[hit.start : hit.end]):
            continue
        occupied[hit.start : hit.end] = b"\1" * (hit.end - hit.start)
        if _negated_entity(text.value, hit.start):
            rejected_entities.update((row.game_id, row.entity_id) for row in hit.rows)
            excluded_spans.append((hit.start, hit.end))
            continue
        rows = tuple(
            row
            for row in hit.rows
            if not any(next(text.spans(clue), None) is not None for clue in row.exclusion_clues)
        )
        if rows:
            accepted.append(_Hit(hit.start, hit.end, rows))
        else:
            excluded_spans.append((hit.start, hit.end))
    if rejected_entities:
        kept = []
        for hit in accepted:
            rows = tuple(
                row for row in hit.rows if (row.game_id, row.entity_id) not in rejected_entities
            )
            if rows:
                kept.append(_Hit(hit.start, hit.end, rows))
            else:
                excluded_spans.append((hit.start, hit.end))
        accepted = kept
    return sorted(accepted, key=lambda hit: hit.start), excluded_spans, rejected_entities


def _local_clues(
    text: _Text,
    hits: list[_Hit],
    excluded_spans: list[tuple[int, int]],
    row: AssetCandidate,
) -> set[tuple[int, int]]:
    entity_spans = [
        (hit.start, hit.end)
        for hit in hits
        if any((option.game_id, option.entity_id) == (row.game_id, row.entity_id) for option in hit.rows)
    ]
    return {
        (start, end)
        for clue in row.context_clues
        for start, end in text.spans(clue)
        if all(
            end <= other_start or start >= other_end
            for other_start, other_end in (*entity_spans, *excluded_spans)
        )
    }


def _game_confirmed(
    text: _Text,
    hits: list[_Hit],
    excluded_spans: list[tuple[int, int]],
    rows: list[tuple[_Hit, AssetCandidate]],
    game_id: str,
    preceding_topic: frozenset[str],
    rejected_games: frozenset[str],
    quote_games: frozenset[str],
    topic_ids: frozenset[str],
) -> bool:
    if text.rejects_game(game_id):
        return False
    if text.mentions_game(game_id) or game_id in preceding_topic:
        return True
    if game_id in rejected_games:
        return False
    for hit, row in rows:
        if row.strength != "strong":
            continue
        if game_id in quote_games or row.entity_id in topic_ids or _local_clues(text, hits, excluded_spans, row):
            return True
        if any(
            other is not hit
            and not any(
                item.game_id == game_id and item.entity_id == row.entity_id for item in other.rows
            )
            for other, _ in rows
        ):
            return True
    return False


def _best_rows(
    text: _Text,
    hits: list[_Hit],
    excluded_spans: list[tuple[int, int]],
    rows: tuple[AssetCandidate, ...],
    topic_ids: frozenset[str],
    quoted: _Text | None,
    aliases: Mapping[str, tuple[AssetCandidate, ...]],
) -> tuple[AssetCandidate, ...]:
    if len(rows) <= 1:
        return rows
    spans = [_local_clues(text, hits, excluded_spans, row) for row in rows]
    shared = set.intersection(*spans)
    supported = tuple(row for row, clues in zip(rows, spans) if clues - shared)
    if len(supported) == 1:
        return supported
    eligible = supported or rows
    if quoted is not None:
        eligible_ids = {(row.game_id, row.entity_id) for row in eligible}
        quoted_ids = {
            (row.game_id, row.entity_id)
            for key, options in aliases.items()
            if len(options) == 1
            for row in options
            if (row.game_id, row.entity_id) in eligible_ids
            and any(not _negated_entity(quoted.value, start) for start, _ in quoted.spans(key))
        }
        contextual = tuple(row for row in eligible if (row.game_id, row.entity_id) in quoted_ids)
        if len(contextual) == 1:
            return contextual
    topic = tuple(row for row in eligible if row.entity_id in topic_ids)
    return topic if len(topic) == 1 else eligible


def format_glossary_hint(candidates: Iterable[GlossaryCandidate]) -> str:
    """Render a short hint entirely from reviewed local assets."""
    return _render_glossary_hint(candidates)[0]


def _render_glossary_hint(
    candidates: Iterable[GlossaryCandidate],
) -> tuple[str, tuple[GlossaryCandidate, ...]]:
    lines = ["本地术语提示："]
    injected = []
    count = len(lines[0])
    for candidate in candidates:
        line = f"- {candidate.display_name}"
        if candidate.alias != candidate.display_name:
            line += f"（{candidate.alias}）"
        if candidate.usage_note:
            line += f"：{candidate.usage_note}"
        if count + 1 + len(line) > _MAX_HINT_CHARS:
            continue
        lines.append(line)
        injected.append(candidate)
        count += 1 + len(line)
        if len(injected) == _MAX_HINT_ITEMS:
            break
    return ("\n".join(lines) if injected else ""), tuple(injected)


@dataclass(frozen=True, slots=True)
class GlossarySnapshot:
    data_version: str
    _aliases: Mapping[str, tuple[AssetCandidate, ...]]
    _by_id: Mapping[str, GlossaryCandidate]

    @classmethod
    def load(cls) -> GlossarySnapshot:
        return cls.from_assets(load_glossary_assets())

    @classmethod
    def from_assets(cls, assets: GlossaryAssets) -> GlossarySnapshot:
        aliases = {}
        by_id = {}
        for row in sorted(assets.candidates, key=lambda row: row.strength != "strong"):
            if (row.game_id, row.entity_id, row.alias_key) in assets.removed:
                continue
            aliases.setdefault(row.alias_key, []).append(row)
            by_id.setdefault(row.entity_id, GlossaryCandidate.from_asset(row))
        return cls(
            data_version=assets.data_version,
            _aliases=MappingProxyType({key: tuple(rows) for key, rows in aliases.items()}),
            _by_id=MappingProxyType(by_id),
        )

    def topic_candidate(self, entity_id: str) -> GlossaryCandidate | None:
        return self._by_id.get(entity_id)

    def resolve(
        self,
        text: str,
        *,
        quote: VerifiedQuote | None = None,
        topic_entity_ids: tuple[str, ...] = (),
    ) -> GlossaryResult:
        if len(text) > _MAX_INPUT:
            return GlossaryResult(GlossaryState.NONE, reason="input_too_long")
        normalized = normalize_alias_key(text)
        if len(normalized) > _MAX_INPUT:
            return GlossaryResult(GlossaryState.NONE, reason="input_too_long")
        candidates = {}
        confirmed = {}
        ambiguous: set[tuple[str, str]] = set()
        any_excluded = False
        any_rejected_entity = False
        correction_topic: frozenset[str] = frozenset()
        previous_topic_allowed = not _blocks_previous_topic(normalized)
        current = _Text(normalized)
        rejected_games = frozenset(game_id for game_id in _GAME_NAMES if current.rejects_game(game_id))
        quote_text = normalize_alias_key(quote.text) if quote and len(quote.text) <= _MAX_INPUT else ""
        quoted = (
            _Text(_mask_manual_quotes(quote_text))
            if 0 < len(quote_text) <= _MAX_INPUT and previous_topic_allowed
            else None
        )
        if quoted is not None and _blocks_previous_topic(quoted.value):
            quoted = None
        quote_games = frozenset(game_id for game_id in _GAME_NAMES if quoted and quoted.mentions_game(game_id))

        for matches, preceding_topic, after_comma in _clauses(normalized):
            if after_comma and _CORRECTION_START.match(matches.value):
                preceding_topic |= correction_topic
            hits, excluded_spans, rejected_entities = _hits(matches, self._aliases)
            any_excluded |= bool(excluded_spans)
            correction_topic = frozenset()
            if rejected_entities:
                any_rejected_entity = True
                # Keep the game of an item explicitly corrected in this turn, but
                # carry that game context only to the immediately adjacent correction.
                prior_games = {game for game, entity in rejected_entities if (game, entity) in confirmed}
                named_games = {game for game in _GAME_NAMES if matches.mentions_game(game)}
                correction_topic = (preceding_topic | named_games | prior_games) - rejected_games
                for key in rejected_entities:
                    candidates.pop(key, None)
                    confirmed.pop(key, None)
                ambiguous.difference_update(rejected_entities)
            by_game: dict[str, list[tuple[_Hit, AssetCandidate]]] = {}
            for hit in hits:
                for row in hit.rows:
                    by_game.setdefault(row.game_id, []).append((hit, row))
                    key = (row.game_id, row.entity_id)
                    if key not in candidates or row.strength == "strong":
                        candidates[key] = GlossaryCandidate.from_asset(row)
            carry = (
                previous_topic_allowed and not any_rejected_entity
                and bool(_CONTINUATION.match(matches.value))
            )
            valid_quote_games = quote_games if carry else frozenset()
            valid_topic_ids = frozenset(topic_entity_ids) if carry else frozenset()
            games = {
                game_id
                for game_id, rows in by_game.items()
                if _game_confirmed(
                    matches, hits, excluded_spans, rows, game_id, preceding_topic, rejected_games,
                    valid_quote_games, valid_topic_ids,
                )
            }
            for hit in hits:
                rows = tuple(row for row in hit.rows if row.game_id in games)
                best = _best_rows(
                    matches, hits, excluded_spans, rows, valid_topic_ids,
                    quoted if carry else None, self._aliases,
                )
                if len(best) > 1:
                    ambiguous.update((row.game_id, row.entity_id) for row in best)
                elif best:
                    row = best[0]
                    key = (row.game_id, row.entity_id)
                    if key not in confirmed or row.strength == "strong":
                        confirmed[key] = GlossaryCandidate.from_asset(row)

        if ambiguous:
            state, reason = GlossaryState.AMBIGUOUS, "unresolved_candidates"
        elif confirmed:
            state, reason = GlossaryState.CONFIRMED, "context_confirmed"
        elif not previous_topic_allowed or any_rejected_entity:
            state = GlossaryState.UNCONFIRMED if candidates else GlossaryState.NONE
            reason = "game_conflict"
        elif candidates:
            state, reason = GlossaryState.UNCONFIRMED, "insufficient_context"
        elif any_excluded:
            state, reason = GlossaryState.NONE, "excluded"
        else:
            state, reason = GlossaryState.NONE, "no_match"
        hint, injected = _render_glossary_hint(confirmed.values())
        return GlossaryResult(
            state, tuple(candidates.values()), tuple(confirmed.values()),
            hint, reason, injected,
        )


class GlossaryRuntime:
    """Refresh snapshots atomically and preserve the last valid local version."""

    def __init__(self) -> None:
        self.snapshot: GlossarySnapshot | None = None
        self._refresh_lock = Lock()
        self._retry_at = float("-inf")

    def get_snapshot(self) -> GlossarySnapshot | None:
        snapshot = self.snapshot
        if snapshot is not None:
            return snapshot
        with self._refresh_lock:
            if self.snapshot is None and time.monotonic() >= self._retry_at:
                self._refresh_locked()
            return self.snapshot

    def refresh(self) -> bool:
        with self._refresh_lock:
            return self._refresh_locked()

    def _refresh_locked(self) -> bool:
        try:
            snapshot = GlossarySnapshot.load()
        except (ValueError, OSError) as exc:
            self._retry_at = time.monotonic() + _LOAD_RETRY_SECONDS
            _LOGGER.warning("hd2_glossary_load_failed error_type=%s", type(exc).__name__)
            return False
        self.snapshot = snapshot
        return True
