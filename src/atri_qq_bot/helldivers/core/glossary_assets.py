"""Load and validate the versioned, local chat glossary assets."""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from importlib.resources import files
from importlib.resources.abc import Traversable
from urllib.parse import urlsplit

_GAME_ID = "hd2"
_SCHEMA_VERSION = 1
_MAX_ASSET_BYTES = 2 * 1024 * 1024
_MAX_CANDIDATES = 4096
_MAX_ARRAY_ITEMS = 4096
_MAX_ALIAS_LENGTH = 100
_ID_PATTERN = re.compile(r"[a-z0-9]+:[a-z0-9][a-z0-9_ -]*|[a-z0-9][a-z0-9_ -]*")

LEGACY_ASSET = "community_aliases_zh.json"
CHAT_ASSET = "chat_glossary_zh.json"
NAMES_ASSET = "display_names_zh.json"


class GlossaryAssetError(ValueError):
    """A glossary bundle cannot be used as published."""


@dataclass(frozen=True, slots=True)
class AssetCandidate:
    game_id: str
    kind: str
    entity_id: str
    display_name: str
    alias: str
    alias_key: str
    strength: str
    context_clues: tuple[str, ...]
    exclusion_clues: tuple[str, ...]
    usage_note: str = ""
    review_source: str = ""
    positive_examples: tuple[str, ...] = ()
    negative_examples: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AssetDisplayName:
    entity_id: str
    display_name: str
    language: str
    source: str


@dataclass(frozen=True, slots=True)
class GlossaryAssets:
    candidates: tuple[AssetCandidate, ...]
    removed: frozenset[tuple[str, str, str]]
    data_version: str
    display_names: tuple[AssetDisplayName, ...]
    legacy_count: int
    legacy_alias_count: int
    legacy_missing_names: tuple[str, ...]
    deferred_legacy_ids: tuple[str, ...]


def normalize_alias_key(text: str) -> str:
    """Fold compatibility forms and case without joining words or clauses."""
    return unicodedata.normalize("NFKC", text).casefold().strip()


def _object(value: object, location: str) -> dict:
    if not isinstance(value, dict):
        raise GlossaryAssetError(f"{location}: expected an object")
    return value


def _array(value: object, location: str) -> list:
    if not isinstance(value, list) or len(value) > _MAX_ARRAY_ITEMS:
        raise GlossaryAssetError(f"{location}: expected a bounded array")
    return value


def _text(value: object, location: str, *, limit: int = 300) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise GlossaryAssetError(f"{location}: expected nonempty bounded text")
    return value.strip()


def _entity_id(value: object, location: str) -> str:
    entity_id = _text(value, location, limit=_MAX_ALIAS_LENGTH)
    if not _ID_PATTERN.fullmatch(entity_id):
        raise GlossaryAssetError(f"{location}: invalid entity ID {entity_id!r}")
    return entity_id


def _source(value: object, location: str) -> str:
    source = _text(value, location, limit=500)
    parsed = urlsplit(source)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise GlossaryAssetError(f"{location}: expected an HTTPS source citation")
    return source


def _game_id(value: object, location: str) -> str:
    if value != _GAME_ID:
        raise GlossaryAssetError(f"{location}: expected the game ID {_GAME_ID!r}")
    return _GAME_ID


def _text_list(value: object, location: str) -> tuple[str, ...]:
    return tuple(
        _text(item, f"{location}[{index}]", limit=_MAX_ALIAS_LENGTH)
        for index, item in enumerate(_array(value, location))
    )


def _keys(value: object, location: str) -> tuple[str, ...]:
    keys = tuple(normalize_alias_key(item) for item in _text_list(value, location))
    if "" in keys or len(keys) != len(set(keys)):
        raise GlossaryAssetError(f"{location}: empty or duplicate normalized text")
    return keys


def _read_asset(directory: Traversable, name: str) -> dict:
    def pairs_hook(pairs: list[tuple[str, object]]) -> dict:
        result: dict = {}
        for key, value in pairs:
            if key in result:
                raise GlossaryAssetError(f"{name}: duplicate JSON key {key!r}")
            result[key] = value
        return result

    with directory.joinpath(name).open("rb") as file:
        blob = file.read(_MAX_ASSET_BYTES + 1)
    if len(blob) > _MAX_ASSET_BYTES:
        raise GlossaryAssetError(f"{name}: asset exceeds {_MAX_ASSET_BYTES} bytes")
    try:
        return _object(json.loads(blob, object_pairs_hook=pairs_hook), name)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise GlossaryAssetError(f"{name}: invalid JSON") from exc


def _version(payload: dict, filename: str) -> str:
    version = payload.get("schema_version")
    if type(version) is not int or version != _SCHEMA_VERSION:
        raise GlossaryAssetError(f"{filename}: unsupported schema version")
    return _text(payload.get("data_version"), f"{filename}.data_version")


def _legacy_rows(payload: dict) -> dict[str, dict]:
    rows: dict[str, dict] = {}
    for number, value in enumerate(_array(payload.get("entries"), LEGACY_ASSET)):
        location = f"{LEGACY_ASSET}.entries[{number}]"
        row = _object(value, location)
        entity_id = _entity_id(row.get("equipmentId"), location)
        if entity_id in rows:
            raise GlossaryAssetError(f"{location}: duplicate legacy entity {entity_id!r}")
        rows[entity_id] = row
    return rows


def _supplemental_names(payload: dict, valid_ids: set[str]) -> dict[str, AssetDisplayName]:
    names: dict[str, AssetDisplayName] = {}
    for number, value in enumerate(_array(payload.get("entries"), NAMES_ASSET)):
        location = f"{NAMES_ASSET}.entries[{number}]"
        row = _object(value, location)
        _game_id(row.get("game_id"), location)
        entity_id = _entity_id(row.get("entity_id"), location)
        if entity_id not in valid_ids or entity_id in names:
            raise GlossaryAssetError(f"{location}: invalid or duplicate display entity {entity_id!r}")
        names[entity_id] = AssetDisplayName(
            entity_id,
            _text(row.get("display_name"), f"{location}.display_name", limit=100),
            _text(row.get("language"), f"{location}.language", limit=20),
            _source(row.get("source"), f"{location}.source"),
        )
    return names


def _chat_rows(payload: dict) -> dict[str, dict]:
    rows: dict[str, dict] = {}
    for number, value in enumerate(_array(payload.get("entries"), CHAT_ASSET)):
        location = f"{CHAT_ASSET}.entries[{number}]"
        row = _object(value, location)
        _game_id(row.get("game_id"), location)
        entity_id = _entity_id(row.get("entity_id"), location)
        if entity_id in rows:
            raise GlossaryAssetError(f"{location}: duplicate chat entity {entity_id!r}")
        status = row.get("review_state")
        if status not in ("approved", "deferred"):
            raise GlossaryAssetError(f"{location}: expected approved or deferred review_state")
        kind = row.get("kind")
        if kind not in ("equipment", "enemy", "vehicle", "front", "faction", "planet", "mechanic", "meme"):
            raise GlossaryAssetError(f"{location}: invalid kind {kind!r}")
        if entity_id.startswith("enemy:") != (kind == "enemy"):
            raise GlossaryAssetError(f"{location}: incompatible enemy namespace")
        _source(row.get("source"), f"{location}.source")
        display_name = _text(row.get("display_name"), f"{location}.display_name", limit=100)
        usage_note = _text(row["usage_note"], f"{location}.usage_note") if "usage_note" in row else ""
        rows[entity_id] = {**row, "display_name": display_name, "usage_note": usage_note}
    return rows


def _equivalents(chat: dict[str, dict], selected: tuple[str, ...]) -> dict[str, str]:
    equivalent_ids: dict[str, str] = {}
    for entity_id, row in chat.items():
        if row["review_state"] != "approved":
            continue
        location = f"{CHAT_ASSET}:{entity_id}.equivalent_ids"
        for value in _array(row.get("equivalent_ids", []), location):
            entry = _object(value, location)
            alternate = _text(entry.get("entity_id"), f"{location}.entity_id")
            _source(entry.get("source"), f"{location}.source")
            _text(entry.get("source_version"), f"{location}.source_version")
            if (
                row["kind"] not in ("equipment", "vehicle")
                or ":" in entity_id
                or alternate != f"dionatha:{entity_id}"
                or alternate in chat
                or alternate in selected
                or alternate in equivalent_ids
            ):
                raise GlossaryAssetError(f"{location}: unrecognized or conflicting equivalent ID {alternate!r}")
            equivalent_ids[alternate] = entity_id
    return equivalent_ids


def _overlays(row: dict, location: str) -> dict[str, tuple]:
    overlays: dict[str, tuple] = {}
    for number, value in enumerate(_array(row.get("aliases"), f"{location}.aliases")):
        alias_location = f"{location}.aliases[{number}]"
        alias = _object(value, alias_location)
        text = _text(alias.get("text"), f"{alias_location}.text", limit=_MAX_ALIAS_LENGTH)
        key = normalize_alias_key(text)
        strength = alias.get("strength")
        if strength not in ("strong", "weak"):
            raise GlossaryAssetError(f"{alias_location}: invalid evidence strength {strength!r}")
        if not key or key in overlays:
            raise GlossaryAssetError(f"{alias_location}: empty or duplicate normalized alias {key!r}")
        context = _keys(alias.get("context_clues"), f"{alias_location}.context_clues")
        exclusion = _keys(alias.get("exclusion_clues"), f"{alias_location}.exclusion_clues")
        if set(context).intersection(exclusion):
            raise GlossaryAssetError(f"{alias_location}: conflicting context and exclusion clues")
        positive: tuple[str, ...] = ()
        negative: tuple[str, ...] = ()
        if strength == "strong" or "examples" in alias:
            examples = _object(alias.get("examples"), f"{alias_location}.examples")
            positive = _text_list(examples.get("positive"), f"{alias_location}.examples.positive")
            negative = _text_list(examples.get("negative"), f"{alias_location}.examples.negative")
            if not positive or not negative:
                raise GlossaryAssetError(f"{alias_location}: expected positive and negative examples")
        overlays[key] = (text, strength, context, exclusion, positive, negative)
    return overlays


def load_glossary_assets(assets_dir: Traversable | None = None) -> GlossaryAssets:
    """Read a complete asset bundle without using the HTTP catalogue."""
    directory = assets_dir if assets_dir is not None else files("atri_qq_bot").joinpath("helldivers", "assets")
    legacy_payload = _read_asset(directory, LEGACY_ASSET)
    legacy = _legacy_rows(legacy_payload)
    glossary = _read_asset(directory, CHAT_ASSET)
    supplement = _read_asset(directory, NAMES_ASSET)
    data_version = _version(glossary, CHAT_ASSET)
    if data_version != _version(supplement, NAMES_ASSET):
        raise GlossaryAssetError("glossary and display name assets have different data versions")
    chat = _chat_rows(glossary)
    selected = _text_list(glossary.get("pilot_legacy_ids"), f"{CHAT_ASSET}.pilot_legacy_ids")
    if len(selected) != len(set(selected)) or set(selected).difference(legacy):
        raise GlossaryAssetError(f"{CHAT_ASSET}.pilot_legacy_ids: duplicate or unknown legacy entity")
    if any(entity_id in legacy and entity_id not in selected for entity_id in chat):
        raise GlossaryAssetError(f"{CHAT_ASSET}: legacy overlays must belong to the explicit pilot")
    if any(entity_id in chat and chat[entity_id]["review_state"] != "approved" for entity_id in selected):
        raise GlossaryAssetError(f"{CHAT_ASSET}: enabled legacy overlays must be approved")

    known_ids = set(legacy).union(chat)
    equivalents = _equivalents(chat, selected)
    overlays = {entity_id: _overlays(row, f"{CHAT_ASSET}:{entity_id}") for entity_id, row in chat.items()}
    supplemental_names = _supplemental_names(supplement, known_ids)
    raw_legacy_version = _text(legacy_payload.get("version"), f"{LEGACY_ASSET}.version")
    legacy_source = f"{LEGACY_ASSET}@{raw_legacy_version}"
    legacy_names: dict[str, AssetDisplayName] = {}
    legacy_aliases: dict[str, tuple[str, ...]] = {}
    removed: set[tuple[str, str, str]] = set()
    for entity_id, row in legacy.items():
        if "nameZh" in row:
            value = row["nameZh"]
            if isinstance(value, str) and not value.strip():
                value = None
            if value is not None:
                name = _text(value, f"{LEGACY_ASSET}:{entity_id}.nameZh", limit=100)
                legacy_names[entity_id] = AssetDisplayName(entity_id, name, "zh-Hans", legacy_source)
        legacy_aliases[entity_id] = _text_list(row.get("aliases"), f"{LEGACY_ASSET}:{entity_id}.aliases")
        for removed_alias in _keys(row.get("removedAliases", []), f"{LEGACY_ASSET}:{entity_id}.removedAliases"):
            removed.add((_GAME_ID, equivalents.get(entity_id, entity_id), removed_alias))

    approved = tuple(entity_id for entity_id, row in chat.items() if row["review_state"] == "approved")
    enabled = tuple(dict.fromkeys((*selected, *approved)))
    names = {**supplemental_names, **legacy_names}
    for alternate, canonical in equivalents.items():
        if alternate in legacy_aliases:
            legacy_aliases[canonical] = (*legacy_aliases.get(canonical, ()), *legacy_aliases[alternate])
        if alternate in names and canonical not in names:
            display = names[alternate]
            names[canonical] = AssetDisplayName(canonical, display.display_name, display.language, display.source)
    missing_names = tuple(entity_id for entity_id in selected if entity_id not in names)
    if missing_names:
        raise GlossaryAssetError("enabled entities missing local display names: " + ", ".join(missing_names))

    legacy_alias_count = sum(len(row["aliases"]) for row in legacy.values())
    candidates: list[AssetCandidate] = []
    enabled_names: list[AssetDisplayName] = []
    for entity_id in enabled:
        row = chat.get(entity_id)
        location = f"{CHAT_ASSET}:{entity_id}"
        if entity_id not in names:
            assert row is not None  # New entities have a validated chat display name.
            names[entity_id] = AssetDisplayName(entity_id, row["display_name"], "zh-Hans", row["source"])
        display = names[entity_id]
        if row is not None and row["display_name"] != display.display_name:
            raise GlossaryAssetError(f"{location}: display name disagrees with local canonical name")
        kind = row["kind"] if row else ("enemy" if entity_id.startswith("enemy:") else "equipment")
        aliases = {
            normalize_alias_key(value): (value, "weak", (), (), (), ())
            for value in legacy_aliases.get(entity_id, ())
        }
        if row is not None:
            aliases.update(overlays[entity_id])
        kept = 0
        for alias_key, (alias, strength, context, exclusion, positive, negative) in aliases.items():
            if (_GAME_ID, entity_id, alias_key) in removed:
                continue
            candidates.append(
                AssetCandidate(
                    _GAME_ID,
                    kind,
                    entity_id,
                    display.display_name,
                    alias,
                    alias_key,
                    strength,
                    context,
                    exclusion,
                    row["usage_note"] if row else "",
                    row["source"] if row and alias_key in overlays[entity_id] else legacy_source,
                    positive,
                    negative,
                )
            )
            kept += 1
        if not kept:
            raise GlossaryAssetError(f"{location}: enabled entity has no usable aliases")
        enabled_names.append(display)
    if not candidates or len(candidates) > _MAX_CANDIDATES:
        raise GlossaryAssetError(f"{CHAT_ASSET}: expected 1 to {_MAX_CANDIDATES} enabled candidates")

    return GlossaryAssets(
        candidates=tuple(candidates),
        removed=frozenset(removed),
        data_version=data_version,
        display_names=tuple(enabled_names),
        legacy_count=len(legacy),
        legacy_alias_count=legacy_alias_count,
        legacy_missing_names=tuple(sorted(set(legacy).difference(legacy_names))),
        deferred_legacy_ids=tuple(sorted(set(legacy).difference(selected))),
    )
