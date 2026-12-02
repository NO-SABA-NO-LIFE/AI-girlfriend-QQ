"""Immutable, local reference material for the explicitly authorized HD2 pilot."""

from __future__ import annotations

import json
import logging
import re
import shlex
import unicodedata
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from urllib.parse import urlsplit

from ..config import HelldiversConfig

LOGGER = logging.getLogger("atri.hd2.public_guides")
CORPUS_FILENAME = "corpus.json"
_MAX_CORPUS_BYTES = 512 * 1024
_MAX_SECTIONS = 256
_MAX_QUERY_CHARS = 160
_MAX_COMMAND_QUERY_CHARS = 1024
_GUIDE_USAGE = (
    '用法：/hd2guide [主题] [--version 版本] [--section "章节"] [--source URL]'
    '（主题最多 160 字）'
)
_OPTION = re.compile(r"(?:^|\s)--")
_DOTTED_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)+")
_PILOT = re.compile(r"[1-9][0-9]{0,19}:(?:group|private):[1-9][0-9]{0,19}")
_IDENTIFIER = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_CHINESE = re.compile(r"[\u3400-\u9fff]+")
_TERM = re.compile(r"[a-z0-9]+(?:[.-][a-z0-9]+)*|[\u3400-\u9fff]+")


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _terms(text: str) -> frozenset[str]:
    terms: set[str] = set()
    for match in _TERM.finditer(_normalize(text)):
        token = match.group()
        if _CHINESE.fullmatch(token) and len(token) > 1:
            terms.update(token[index:index + 2] for index in range(len(token) - 1))
        else:
            terms.add(token)
    return frozenset(terms)


@dataclass(frozen=True, slots=True)
class GuideSection:
    document_id: str
    version: str
    section: str
    title: str
    source: str
    text: str


_FIELDS = {
    "document_id": 64,
    "version": 40,
    "section": 100,
    "title": 120,
    "source": 500,
    "text": 2000,
}


def _guide_query(argument: str) -> tuple[str, dict[str, str]]:
    """Parse explicit filters while preserving the existing plain keyword input."""
    if not _OPTION.search(argument):
        return argument, {}

    keywords = []
    filters = {}
    tokens = iter(shlex.split(argument))
    for token in tokens:
        if not token.startswith("--"):
            keywords.append(token)
            continue
        field = token[2:]
        if field not in {"version", "section", "source"} or field in filters:
            raise ValueError("unknown or repeated public guide filter")
        value = next(tokens, "").strip()
        if not value or value.startswith("--") or len(value) > _FIELDS[field]:
            raise ValueError("missing or invalid public guide filter value")
        filters[field] = value
    return " ".join(keywords), filters


def _section(row: object) -> GuideSection:
    if not isinstance(row, dict) or row.keys() != _FIELDS.keys():
        raise ValueError("unexpected guide section fields")
    cleaned = {}
    for field, max_length in _FIELDS.items():
        value = row[field]
        if not isinstance(value, str) or not (value := value.strip()) or len(value) > max_length:
            raise ValueError(f"invalid section field: {field}")
        if any(ord(char) < 32 for char in value if char != "\n" or field != "text"):
            raise ValueError(f"control character in section field: {field}")
        cleaned[field] = value
    if not _IDENTIFIER.fullmatch(cleaned["document_id"]):
        raise ValueError("invalid document ID")
    source = urlsplit(cleaned["source"])
    if source.scheme != "https" or not source.hostname or source.username is not None:
        raise ValueError("guide sources must be public HTTPS URLs without credentials")
    return GuideSection(**cleaned)


@dataclass(frozen=True, slots=True)
class _IndexedSection:
    section: GuideSection
    headings: frozenset[str]
    contents: frozenset[str]


@dataclass(frozen=True, slots=True)
class PublicGuideCorpus:
    """Fixed HD2 corpus assembled from bounded, validated, published data."""

    _sections: tuple[_IndexedSection, ...]

    @classmethod
    def from_bytes(cls, payload: bytes) -> PublicGuideCorpus:
        if len(payload) > _MAX_CORPUS_BYTES:
            raise ValueError("public guide corpus exceeds the size limit")
        data = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_object)
        if (
            not isinstance(data, dict)
            or data.keys() != {"schema_version", "game", "sections"}
            or type(data["schema_version"]) is not int
            or data["schema_version"] != 1
            or data["game"] != "hd2"
        ):
            raise ValueError("unsupported public guide corpus format or game")
        rows = data["sections"]
        if not isinstance(rows, list) or not 1 <= len(rows) <= _MAX_SECTIONS:
            raise ValueError("invalid guide section count")
        sections = []
        identities = set()
        for row in rows:
            section = _section(row)
            key = (section.document_id, section.version, section.section)
            if key in identities:
                raise ValueError("duplicate guide section")
            identities.add(key)
            headings = _terms(" ".join((section.version, section.section, section.title, section.source)))
            sections.append(_IndexedSection(section, headings, _terms(section.text)))
        return cls(tuple(sections))

    @classmethod
    def from_path(cls, path: Path) -> PublicGuideCorpus:
        with path.open("rb") as fp:
            return cls.from_bytes(fp.read(_MAX_CORPUS_BYTES + 1))

    def search(
        self, query: str, *, version: str = "", section: str = "", source: str = ""
    ) -> tuple[GuideSection, ...]:
        """Rank matching local sections with optional exact metadata filters."""
        if len(query) > _MAX_QUERY_CHARS:
            return ()
        terms = _terms(query)
        if not terms and not any((version, section, source)):
            return ()
        ranks: list[tuple[int, GuideSection]] = []
        for row in self._sections:
            record = row.section
            if (
                (version and _normalize(version) != _normalize(record.version))
                or (section and _normalize(section) != _normalize(record.section))
                or (source and source != record.source)
            ):
                continue
            weight = 3 * len(terms & row.headings) + len(terms & row.contents)
            if weight or not terms:
                ranks.append((weight, record))
        ranks.sort(key=lambda match: match[0], reverse=True)
        return tuple(record for _, record in ranks[:3])


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj: dict[str, object] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate corpus field")
        obj[key] = value
    return obj


def _pilot_sessions(raw: str) -> frozenset[str]:
    sessions = {value.strip() for value in raw.split(",") if value.strip()}
    if any(not _PILOT.fullmatch(session) for session in sessions):
        LOGGER.warning("Invalid HD2_PUBLIC_GUIDE_SESSIONS; public guides remain disabled")
        return frozenset()
    return frozenset(sessions)


@dataclass(frozen=True, slots=True)
class PublicGuideService:
    """An account-bound pilot entry point, with no general knowledge-store access."""

    _pilot: frozenset[str] = frozenset()
    _corpus: PublicGuideCorpus | None = None

    @property
    def enabled(self) -> bool:
        return bool(self._pilot)

    @classmethod
    def from_config(cls, config: HelldiversConfig) -> PublicGuideService:
        if not config.enabled or not config.get("public_guide_enabled", False):
            return cls()
        pilot = _pilot_sessions(config.get("public_guide_sessions", ""))
        if not pilot:
            return cls()
        directory = config.get("public_guide_directory", "")
        try:
            if directory:
                corpus = PublicGuideCorpus.from_path(Path(directory) / CORPUS_FILENAME)
            else:
                seed = files("atri_qq_bot.helldivers").joinpath("assets", "public_guides", CORPUS_FILENAME)
                with seed.open("rb") as fp:
                    corpus = PublicGuideCorpus.from_bytes(fp.read(_MAX_CORPUS_BYTES + 1))
        except (OSError, ValueError, RecursionError):
            LOGGER.warning("HD2 public guide corpus is unavailable")
            corpus = None
        return cls(pilot, corpus)

    def command_reply(
        self, text: str, *, account_id: int | None, session_key: str
    ) -> str | None:
        if not self._pilot:
            return None
        parts = text.split(maxsplit=1)
        if not parts or parts[0].casefold() != "/hd2guide":
            return None
        # Empty means the command was handled without sending a response.
        if f"{account_id}:{session_key}" not in self._pilot:
            return ""
        argument = parts[1].strip() if len(parts) == 2 else ""
        if not argument or len(argument) > _MAX_COMMAND_QUERY_CHARS:
            return _GUIDE_USAGE
        try:
            query, filters = _guide_query(argument)
        except ValueError:
            return _GUIDE_USAGE
        if len(query) > _MAX_QUERY_CHARS or not (query or filters):
            return _GUIDE_USAGE
        if self._corpus is None:
            return "公开攻略暂不可用。"
        if not filters:
            words = query.rsplit(maxsplit=1)
            version = _normalize(words[-1])
            if _DOTTED_VERSION.fullmatch(version) and self._corpus.search("", version=version):
                filters["version"] = version
                query = words[0] if len(words) == 2 else ""
        matches = self._corpus.search(query, **filters)
        if not matches:
            return "公开攻略中没有匹配的章节。"
        return "\n\n".join(
            f"《{record.title}》 · {record.section}（文档版本 {record.version}）\n"
            f"{record.text[:350]}{'…' if len(record.text) > 350 else ''}\n来源：{record.source}"
            for record in matches
        )
