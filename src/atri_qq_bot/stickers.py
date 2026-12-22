from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .runtime.media_observability import log_hydration
from .sticker_parts import core as _sticker_core
from .sticker_parts.hydration import (
    ActionCaller,
    HYDRATION_TIMEOUT_SECONDS,
    StickerHydrationQueue,
    build_capture,
    fetch_captured_image,
    onebot_id,
)
from .toolbox_parts.visual_origin import (
    MESSAGE_ID_META_KEY,
    SEGMENT_INDEX_META_KEY,
    VISUAL_SEGMENT_TYPES,
)


IMAGE_EXTENSIONS = _sticker_core.IMAGE_EXTENSIONS
CONTENT_TYPE_EXTENSIONS = _sticker_core.CONTENT_TYPE_EXTENSIONS
KNOWN_EMOTIONS = _sticker_core.KNOWN_EMOTIONS
EMOTION_PRIORITY = _sticker_core.EMOTION_PRIORITY
DEFAULT_EMOTION_KEYWORDS = _sticker_core.DEFAULT_EMOTION_KEYWORDS
DEFAULT_EMOJIS = _sticker_core.DEFAULT_EMOJIS
DEFAULT_QQ_FACE_IDS = _sticker_core.DEFAULT_QQ_FACE_IDS

# 这些情绪会显著改变表情的观感（开心、生气、难过、亲密、得意等）。
# 模型自报标签只有在回复正文里找到对应情绪词时才采信；否则一律降回
# neutral，宁可不发表情，也不让中性文本配上强烈情绪图。
# pout 不在此列：她的傲娇短句（「哼」「喂！」）本来就没有固定词表，
# 硬要求自证只会让所有 pout 标签被拒，按弱标签处理即可。
STRONG_SELF_EVIDENCE_TAGS = frozenset(
    {
        "happy",
        "proud",
        "celebrate",
        "angry",
        "sad",
        "affection",
        "shy",
        "miss",
        "surprised",
    }
)

_FILENAME_EMOTION_HINTS = {
    "happy": ("哈哈", "开心", "满意", "热情", "可爱"),
    "comfort": ("理解",),
    "sad": ("呜呜", "疼"),
    "angry": ("生气", "攻击", "火箭拳", "警告", "拒绝"),
    "tired": ("好累", "好热", "懒"),
    "proud": ("高性能", "自信", "认可", "赞美", "满意"),
    "confused": ("疑惑", "啊", "诶"),
    "speechless": ("无语", "不屑"),
    "surprised": ("惊喜", "啊", "诶"),
    "awkward": ("心虚", "掩饰", "装傻"),
    "teasing": ("调皮", "搞怪", "抽象", "轻浮", "捡回一条小命", "装傻", "嘴硬"),
    "shy": ("害羞",),
    "affection": ("撒娇", "请求"),
    "encourage": ("加油",),
    "thinking": ("若有所思", "让我想想", "果然如此"),
    "pout": ("傲娇", "不服", "委屈", "不快", "嘴硬"),
}
_FILENAME_CONTEXT_ALIASES = {
    "生气": ("气死", "火大", "恼火", "红温", "过分"),
    "攻击": ("攻击", "打他", "揍", "火箭拳", "欺负"),
    "警告": ("警告", "不许", "不准", "注意点"),
    "拒绝": ("拒绝", "不要", "不可以", "不行"),
    "哈哈": ("好笑", "笑死", "绷不住"),
    "理解": ("理解", "明白", "懂你", "我懂"),
    "呜呜": ("想哭", "哭了", "难过", "伤心"),
    "疼": ("疼", "痛", "受伤"),
    "好累": ("累", "疲惫", "撑不住"),
    "懒": ("懒", "不想动"),
    "高性能": ("高性能", "完成", "搞定", "成功"),
    "疑惑": ("疑惑", "不懂", "为什么", "怎么回事"),
    "无语": ("无语", "麻了", "没眼看"),
    "不屑": ("不屑", "嫌弃", "就这"),
    "惊喜": ("惊喜", "惊了", "不会吧", "真的假的"),
    "心虚": ("心虚", "被发现", "露馅"),
    "装傻": ("装傻", "不知道", "别问我"),
    "调皮": ("调皮", "逗你", "开玩笑"),
    "搞怪": ("搞怪", "抽象", "整活"),
    "轻浮": ("轻浮", "阴阳怪气", "逗你"),
    "害羞": ("害羞", "喜欢你", "爱你", "亲亲"),
    "撒娇": ("撒娇", "求求", "拜托", "陪我"),
    "加油": ("加油", "努力", "坚持", "开始做"),
    "若有所思": ("考虑", "想想", "纠结", "怎么选"),
    "傲娇": ("傲娇", "嘴硬", "才不是"),
    "委屈": ("委屈", "欺负我", "不开心"),
}
_FILENAME_SPLIT_RE = re.compile(r"[\s,，、;；。.!！?？_\-—()（）【】\[\]{}]+")
_STICKER_REQUEST_RE = re.compile(
    r"(?:发|来|整|甩|给我).{0,10}(?:表情包|表情|贴图)"
    r"|(?:表情包|表情|贴图).{0,10}(?:发|来|整|甩|给)"
)
_STICKER_NEGATION_RE = re.compile(
    r"(?:别|不要|不用|不许|禁止).{0,10}(?:表情包|表情|贴图)"
)


def _default_capture_dir() -> Path:
    configured = os.getenv("STICKER_CAPTURE_DIR", "").strip()
    if configured:
        return Path(configured).expanduser()
    records_root = os.getenv("QQ_RECORDS_ROOT", "").strip()
    root = (
        Path(records_root).expanduser()
        if records_root
        else Path.home() / "Documents" / "Tencent Files"
    )
    bot_qq = os.getenv("BOT_QQ", "0").strip() or "0"
    return root / bot_qq / "ATRI" / "chat_history"


def is_explicit_sticker_request(text: str) -> bool:
    """识别用户明确要求发送表情的自然语言，并排除否定表达。"""

    compact = re.sub(r"\s+", "", str(text or ""))
    if not compact or _STICKER_NEGATION_RE.search(compact):
        return False
    return bool(_STICKER_REQUEST_RE.search(compact))


@dataclass(frozen=True)
class StickerChoice:
    emotion: str
    file_url: str | None = None
    face_id: str | None = None
    emoji_text: str | None = None
    triggered: bool = False
    local: bool = False


class StickerManager:
    def __init__(
        self,
        sticker_dir: Path,
        trigger_file: Path | None = None,
        capture_dir: Path | None = None,
        emotion_classifier: Any = None,
        review_enabled: bool = False,
        *,
        defer_capture: bool = False,
        capture_account_id: int | None = None,
    ) -> None:
        self.sticker_dir = sticker_dir
        self.trigger_file = trigger_file or sticker_dir / "triggers.json"
        # The production server passes this explicitly. The fallback is still
        # account-scoped so direct construction can never write into the model
        # source directory.
        self.capture_dir = capture_dir or _default_capture_dir()
        # When True, new stickers wait in the review area instead of being
        # classified immediately.
        self.review_enabled = bool(review_enabled)
        # New stickers wait here for review. The underscore prefix is ignored by
        # every sending/selection path, so pending images are never auto-sent.
        self.review_dir = self.sticker_dir / "_review"
        self.capture_account_id = onebot_id(capture_account_id)
        self.hydration_queue = (
            StickerHydrationQueue(self.review_dir)
            if self.review_enabled and defer_capture and self.capture_account_id
            else None
        )
        # Optional async callable (image_bytes, mime_type, hint_text) -> emotion
        # label. Injected by the server layer so this manager stays decoupled
        # from the vision client. None means text-only classification.
        self.emotion_classifier = emotion_classifier
        # Most recent StickerChoice produced by choose() (None when the chance
        # gate/cooldown suppressed it). The delivery layer uses it to tell an
        # emoji-only fallback (which still needs cooldown bookkeeping) apart
        # from a plain text turn.
        self.last_choice: StickerChoice | None = None
        self._custom = self._load_custom_config()

    def _keyword_table(self) -> dict[str, tuple[str, ...]]:
        emotion_keywords = dict(DEFAULT_EMOTION_KEYWORDS)
        custom_keywords = self._custom.get("emotion_keywords")
        if isinstance(custom_keywords, dict):
            for emotion, keywords in custom_keywords.items():
                emotion = _normalize_emotion(str(emotion))
                emotion_keywords[emotion] = tuple(map(str, _as_list(keywords)))
        return emotion_keywords

    def _weighted_evidence(
        self,
        user_text: str,
        reply_text: str,
    ) -> dict[str, dict[str, float]]:
        """Merge keyword evidence; user text keeps weight 3, reply text weight 1."""
        keywords = self._keyword_table()
        user_evidence = _sticker_core.collect_emotion_evidence(user_text, keywords)
        reply_evidence = _sticker_core.collect_emotion_evidence(reply_text, keywords)
        merged: dict[str, dict[str, float]] = {}
        for source, multiplier in (
            (user_evidence, 3),
            (reply_evidence, 1),
        ):
            for emotion, hits in source.items():
                bucket = merged.setdefault(
                    emotion, {"strong": 0.0, "weak": 0.0}
                )
                bucket["strong"] += hits["strong"] * multiplier
                bucket["weak"] += hits["weak"] * multiplier
        return merged

    def _reply_evidence(self, reply_text: str) -> dict[str, dict[str, int]]:
        """只统计亚托莉自己回复里的情绪证据。

        用户文本只代表对方的状态，不能拿来证明“亚托莉这轮在生气/开心”。
        表情选择必须以她自己的话为准，避免用户一生气就跟着配愤怒表情。
        """
        return _sticker_core.collect_emotion_evidence(
            reply_text,
            self._keyword_table(),
        )

    def validate_emotion_tag(
        self,
        tag: str,
        user_text: str,
        reply_text: str,
    ) -> str:
        """Check a model-reported tag against the reply actually spoken.

        ``user_text`` is kept in the signature for compatibility and context,
        but it must not decide the speaker's emotion.  A strong-expression tag
        (angry/happy/sad/affection/...) needs positive evidence in the reply
        itself; without it the tag is downgraded to ``neutral``.  Low-key
        conversational tags (thinking/confused/speechless/awkward/teasing) may
        still be trusted when the reply contains no contradicting evidence.
        """
        evidence = self._reply_evidence(reply_text)
        own = evidence.get(tag)
        own_strong = int((own or {}).get("strong", 0))
        if tag in STRONG_SELF_EVIDENCE_TAGS and own_strong <= 0:
            return "neutral"
        if own_strong > 0:
            return tag
        contradicting = {
            emotion: hits["strong"]
            for emotion, hits in evidence.items()
            if emotion != tag and hits["strong"] > 0
        }
        return "neutral" if contradicting else tag

    def _dominant_emotion(
        self, evidence: dict[str, dict[str, float]]
    ) -> str:
        # Weak, single-char/punctuation hits can never decide an emotion.
        strong = {
            emotion: hits["strong"]
            for emotion, hits in evidence.items()
            if hits["strong"] > 0
        }
        if not strong:
            return "neutral"

        best = max(strong.values())
        winners = [emotion for emotion, score in strong.items() if score == best]
        if len(winners) == 1:
            return winners[0]
        return max(
            winners,
            key=lambda emotion: EMOTION_PRIORITY.get(emotion, 0),
        )

    def detect_emotion(self, user_text: str, reply_text: str = "") -> str:
        matched = self._match_custom_trigger(user_text)
        if matched:
            return _normalize_emotion(matched[0])

        return self._dominant_emotion(
            self._weighted_evidence(user_text, reply_text)
        )

    def detect_reply_emotion(self, reply_text: str) -> str:
        """Detect only the speaker's own emotion for the no-tag fallback.

        ``detect_emotion`` is also used to classify user-sent stickers, so it
        keeps the user-text weighting.  For choosing Atri's expression we must
        not mirror the user's mood; only her reply is evidence.
        """
        return self._dominant_emotion(self._reply_evidence(reply_text))

    def choose(
        self,
        user_text: str,
        reply_text: str,
        chance: float,
        profile: dict[str, Any] | None = None,
        cooldown_seconds: int = 0,
        emotion_override: str = "",
    ) -> StickerChoice | None:
        self.last_choice = None
        triggered = False
        emotion = "neutral"
        forced_image: Path | str | None = None
        explicit_request = is_explicit_sticker_request(user_text)

        custom_match = self._match_custom_trigger(user_text)
        if explicit_request:
            # 明确的发送请求属于动作，不应再受随机概率或冷却限制。
            emotion = self.detect_emotion(user_text, reply_text)
            triggered = True
        elif custom_match:
            emotion, forced_image = custom_match
            emotion = _normalize_emotion(emotion)
            triggered = True
        else:
            # 模型在同一轮自报的情绪标签优先，避免关键词以用户情绪为主导；
            # 标签缺失或无效时才回退到关键词检测。
            override = (
                _normalize_emotion(emotion_override) if emotion_override else ""
            )
            if override and override not in {"neutral", "unsorted"}:
                # The tag must agree with the words: an unsupported tag
                # contradicted by other evidence suppresses the expression.
                validated = self.validate_emotion_tag(
                    override, user_text, reply_text
                )
                if validated == "neutral":
                    print(
                        f"[stickers] emotion tag rejected tag={override!r} "
                        f"reply={reply_text[:60]!r}"
                    )
                    return None
                emotion = validated
            else:
                emotion = self.detect_reply_emotion(reply_text)

        if not triggered and _in_cooldown(profile, cooldown_seconds):
            return None

        if not triggered:
            adjusted_chance = self._adjusted_chance(chance, profile)
            if random.random() > adjusted_chance:
                return None

        semantic_image = self._pick_semantic_image(user_text, reply_text, emotion)
        if isinstance(forced_image, str) or (
            isinstance(forced_image, Path) and self._is_primary_file(forced_image)
        ):
            image_path = forced_image
        else:
            image_path = semantic_image or forced_image or self._pick_image(emotion)
        if image_path is None and explicit_request:
            image_path = self._pick_any_primary_image()
        if isinstance(image_path, Path):
            choice = StickerChoice(
                emotion=emotion,
                file_url=str(image_path.resolve()),
                triggered=triggered,
                # _online_default is a downloaded fallback image, not part of
                # the user's QQ sticker library and must stay a normal image.
                local=not self._is_online_default_file(image_path),
            )
            self.last_choice = choice
            return choice
        if isinstance(image_path, str):
            choice = StickerChoice(emotion=emotion, file_url=image_path, triggered=triggered)
            self.last_choice = choice
            return choice

        face_id = self._pick_face_id(emotion)
        if face_id:
            choice = StickerChoice(
                emotion=emotion,
                face_id=face_id,
                emoji_text=self._pick_emoji(emotion),
                triggered=triggered,
            )
            self.last_choice = choice
            return choice

        emoji = self._pick_emoji(emotion)
        if emoji:
            choice = StickerChoice(emotion=emotion, emoji_text=emoji, triggered=triggered)
            self.last_choice = choice
            return choice
        return None

    def _adjusted_chance(self, chance: float, profile: dict[str, Any] | None) -> float:
        chance = max(0.0, min(1.0, chance))
        if not profile:
            return chance
        if float(profile.get("emoji_rate") or 0.0) >= 0.35:
            return min(0.8, chance + 0.16)
        if int(profile.get("message_count") or 0) <= 2:
            return min(chance, 0.18)
        return chance

    def _match_custom_trigger(self, text: str) -> tuple[str, Path | str | None] | None:
        trigger_words = self._custom.get("trigger_words")
        if not isinstance(trigger_words, dict):
            return None

        for trigger, target in trigger_words.items():
            if str(trigger) not in text:
                continue

            if isinstance(target, dict):
                emotion = _normalize_emotion(str(target.get("emotion") or "happy"))
                file_value = target.get("file")
            else:
                raw_target = str(target)
                if _looks_like_url(raw_target):
                    return "web", raw_target
                if _looks_like_image(raw_target):
                    file_path = self._resolve_file(raw_target)
                    return _normalize_emotion(file_path.stem if file_path else "happy"), file_path
                emotion = _normalize_emotion(raw_target)
                file_value = None

            file_path = self._resolve_file(file_value) if file_value else None
            if file_path is None and _looks_like_url(file_value):
                return emotion, str(file_value)
            return emotion, file_path

        return None

    def _pick_image(self, emotion: str) -> Path | str | None:
        emotion = _normalize_emotion(emotion)
        if emotion in {"neutral", "unsorted"}:
            return None

        candidates = self._images_for_emotion(emotion)
        if candidates:
            return random.choice(candidates)
        return self._pick_web_image(emotion)

    def _images_for_emotion(self, emotion: str) -> list[Path]:
        roots = self._library_roots()
        for root in roots:
            if not root.exists():
                continue
            manual_candidates = _image_files_in_dir(root / emotion)
            manual_candidates.extend(
                path
                for path in root.iterdir()
                if path.is_file()
                and path.suffix.lower() in IMAGE_EXTENSIONS
                and path.stem.lower().startswith(emotion.lower())
            )
            if manual_candidates:
                return sorted(set(manual_candidates))

        return []

    def _pick_semantic_image(
        self,
        user_text: str,
        reply_text: str,
        emotion: str,
    ) -> Path | None:
        if not self.sticker_dir.exists():
            return None

        scored: list[tuple[int, Path]] = []
        for path in self.sticker_dir.rglob("*"):
            if (
                not path.is_file()
                or path.suffix.lower() not in IMAGE_EXTENSIONS
                or any(part.startswith("_") for part in path.relative_to(self.sticker_dir).parts[:-1])
            ):
                continue
            score = _semantic_filename_score(path.stem, user_text, reply_text, emotion)
            if score > 0:
                scored.append((score, path))

        if not scored:
            return None
        best_score = max(score for score, _ in scored)
        return random.choice([path for score, path in scored if score == best_score])

    def _pick_any_primary_image(self) -> Path | None:
        """为“发个表情”这类泛化请求从用户表情库选一张。"""

        if not self.sticker_dir.exists():
            return None
        candidates = [
            path
            for path in self.sticker_dir.rglob("*")
            if path.is_file()
            and path.suffix.lower() in IMAGE_EXTENSIONS
            and not any(
                part.startswith("_")
                for part in path.relative_to(self.sticker_dir).parts[:-1]
            )
        ]
        return random.choice(candidates) if candidates else None

    def _library_roots(self) -> list[Path]:
        # The configured sticker directory is the only automatic sending
        # source. The trigger file remains configuration; explicit trigger
        # paths are resolved separately and are not mixed into discovery.
        return [self.sticker_dir]

    def _is_primary_file(self, path: Path) -> bool:
        try:
            path.resolve().relative_to(self.sticker_dir.resolve())
            return True
        except (OSError, ValueError):
            return False

    def _is_online_default_file(self, path: Path) -> bool:
        try:
            relative_parts = path.resolve().relative_to(self.sticker_dir.resolve()).parts
        except (OSError, ValueError):
            return False
        return "_online_default" in relative_parts

    def _resolve_file(self, value: Any) -> Path | None:
        if not value:
            return None
        path = Path(str(value))
        candidates = [path] if path.is_absolute() else [self.sticker_dir / path]
        for candidate in candidates:
            if (
                candidate.exists()
                and candidate.is_file()
                and candidate.suffix.lower() in IMAGE_EXTENSIONS
            ):
                return candidate
        return None

    def _pick_web_image(self, emotion: str) -> str | None:
        web_images = self._custom.get("web_images")
        if not isinstance(web_images, dict):
            return None

        urls = _as_list(web_images.get(emotion))
        urls = [str(url) for url in urls if _looks_like_url(url)]
        if not urls:
            return None
        return random.choice(urls)

    def _pick_emoji(self, emotion: str) -> str | None:
        custom_emojis = self._custom.get("emotion_emojis")
        if isinstance(custom_emojis, dict) and emotion in custom_emojis:
            values = _as_list(custom_emojis[emotion])
            if values:
                return str(random.choice(values))

        values = DEFAULT_EMOJIS.get(emotion) or DEFAULT_EMOJIS.get("neutral", ())
        return random.choice(values) if values else None

    def _pick_face_id(self, emotion: str) -> str | None:
        custom_faces = self._custom.get("emotion_faces")
        if isinstance(custom_faces, dict) and emotion in custom_faces:
            values = [str(value) for value in _as_list(custom_faces[emotion]) if str(value).strip()]
            if values:
                return random.choice(values)

        values = DEFAULT_QQ_FACE_IDS.get(emotion)
        if not values:
            return None
        return random.choice(values)

    async def capture_from_event(
        self,
        event: dict[str, Any],
        context_text: str,
        enabled: bool = True,
        max_bytes: int = 3_000_000,
    ) -> list[Path]:
        if not enabled:
            return []

        message = event.get("message")
        if not isinstance(message, list):
            return []

        review_enabled = bool(getattr(self, "review_enabled", False))
        deferred: set[int] = set()
        hydration_queue = getattr(self, "hydration_queue", None)
        if review_enabled and hydration_queue is not None:
            account_id = self.capture_account_id
            receiver = onebot_id(event.get("self_id"))
            if (receiver and receiver != account_id) or onebot_id(event.get("user_id")) == account_id:
                return []
            records = {}
            for index, segment in enumerate(message):
                if not isinstance(segment, dict) or segment.get("type") not in VISUAL_SEGMENT_TYPES:
                    continue
                data = segment.get("data")
                if not isinstance(data, dict):
                    continue
                message_id = onebot_id(data.get(MESSAGE_ID_META_KEY, event.get("message_id")))
                original_index = data.get(SEGMENT_INDEX_META_KEY, index)
                if type(original_index) is not int or original_index < 0:
                    continue
                record = build_capture(event, account_id, message_id, original_index, segment["type"], data)
                if record is not None:
                    records[index] = record
            if records:
                try:
                    await asyncio.to_thread(hydration_queue.register, list(records.values()))
                except (OSError, sqlite3.Error) as exc:
                    print(f"[stickers] deferred capture storage failed: {type(exc).__name__}")
                else:
                    deferred = set(records)
                    for record in records.values():
                        log_hydration(
                            record.capture_id, record.message_id, record.account_id, status="registered",
                        )
            if len(deferred) == len(message):
                return []

        # Text-based emotion is both the vision hint and the safe fallback.
        text_emotion = self.detect_emotion(context_text)
        if text_emotion == "neutral":
            text_emotion = "unsorted"
        saved: list[Path] = []
        for index, segment in enumerate(message):
            if index in deferred or not isinstance(segment, dict):
                continue
            if segment.get("type") not in VISUAL_SEGMENT_TYPES:
                continue

            data = segment.get("data")
            if not isinstance(data, dict):
                continue
            url = _first_url(data)
            if not url:
                continue

            fetched = await self._fetch_sticker_bytes(url, max_bytes)
            if fetched is None:
                continue
            content, content_type, suffix = fetched

            if review_enabled:
                # Pending review: store as-is in the review area, no classification.
                path = self._write_review_bytes(
                    content, suffix, index, url, content_type
                )
            else:
                emotion = await self._classify_sticker_emotion(
                    content, content_type, context_text, text_emotion
                )
                path = self._write_sticker_bytes(
                    content, suffix, emotion, index, url, content_type
                )
            if path:
                saved.append(path)

        return saved

    async def hydrate_pending(
        self,
        action_caller: ActionCaller,
        *,
        max_bytes: int = 3_000_000,
        max_attempts: int = 3,
        stale_seconds: float = 60,
        pending_ttl_seconds: float = 172800,
    ) -> bool:
        """Process one owner-requested capture using a verified account connection."""
        queue = self.hydration_queue
        if queue is None:
            return False
        record = await asyncio.to_thread(
            queue.claim,
            self.capture_account_id,
            max_attempts=max_attempts,
            stale_seconds=stale_seconds,
            max_age_seconds=pending_ttl_seconds,
        )
        if record is None:
            return False
        started_at = asyncio.get_running_loop().time()
        try:
            async with asyncio.timeout(HYDRATION_TIMEOUT_SECONDS):
                image, reason = await fetch_captured_image(record, action_caller, max_bytes)
        except asyncio.CancelledError:
            await asyncio.to_thread(queue.release, record)
            raise
        except TimeoutError:
            image, reason = None, "download_timeout"
        except Exception:
            image, reason = None, "adapter_error"

        status = None
        if image is not None:
            try:
                if await asyncio.to_thread(queue.finish, record, *image):
                    status = "hydrated"
            except (OSError, sqlite3.Error):
                reason = "storage_error"
                status = await asyncio.to_thread(queue.fail, record, reason, max_attempts)
        else:
            status = await asyncio.to_thread(queue.fail, record, reason, max_attempts)
        if status:
            log_hydration(
                record.capture_id, record.message_id, record.account_id,
                status=status, attempts=record.attempts, reason=reason,
                elapsed_ms=round((asyncio.get_running_loop().time() - started_at) * 1000),
            )
        return True

    def _write_review_bytes(
        self,
        content: bytes,
        suffix: str,
        index: int,
        url: str,
        content_type: str,
    ) -> Path | None:
        """Persist a new sticker in the review area pending approval."""
        digest = hashlib.sha1(content).hexdigest()[:12]
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.review_dir.mkdir(parents=True, exist_ok=True)
        target = self.review_dir / f"chat_{timestamp}_{index}_{digest}{suffix}"
        if not target.exists():
            target.write_bytes(content)
            _write_capture_metadata(target, url, "review", content_type)
            print(f"[stickers] captured sticker for review: {target}")
        return target

    async def _classify_sticker_emotion(
        self,
        content: bytes,
        content_type: str,
        context_text: str,
        fallback_emotion: str,
    ) -> str:
        """Return the vision label when available, else the text fallback."""
        if self.emotion_classifier is None:
            return fallback_emotion
        try:
            raw_label = await self.emotion_classifier(
                content, content_type, context_text
            )
        except Exception as exc:
            print(f"[stickers] vision emotion classify failed: {exc}")
            return fallback_emotion
        emotion = _normalize_emotion(str(raw_label or ""))
        if emotion in {"neutral", "unsorted"}:
            return "unsorted"
        return emotion

    async def _fetch_sticker_bytes(
        self,
        url: str,
        max_bytes: int,
    ) -> tuple[bytes, str, str] | None:
        """Download and validate a sticker, returning bytes and mime info."""
        from .net_guard import open_public_stream, read_response_limited

        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"}:
            return None

        try:
            async with open_public_stream(url, timeout=20.0) as (response, final_url):
                response.raise_for_status()
                content_type = (
                    response.headers.get("content-type", "").split(";")[0].lower()
                )
                suffix = CONTENT_TYPE_EXTENSIONS.get(content_type)
                if not suffix:
                    suffix = _suffix_from_url(final_url) or _suffix_from_url(url)
                if suffix not in IMAGE_EXTENSIONS:
                    return None
                content = await read_response_limited(response, max_bytes)
        except Exception as exc:
            print(f"[stickers] capture download failed: {exc}")
            return None

        if not content:
            return None
        return content, content_type, suffix

    def _write_sticker_bytes(
        self,
        content: bytes,
        suffix: str,
        emotion: str,
        index: int,
        url: str,
        content_type: str,
    ) -> Path | None:
        """Persist a validated sticker under its emotion subdirectory."""
        digest = hashlib.sha1(content).hexdigest()[:12]
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        target_dir = self.capture_dir / emotion
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f"chat_{timestamp}_{index}_{digest}{suffix}"

        if not target.exists():
            target.write_bytes(content)
            _write_capture_metadata(target, url, emotion, content_type)
            print(f"[stickers] captured chat sticker: {target}")
        return target

    def _load_custom_config(self) -> dict[str, Any]:
        if not self.trigger_file.exists():
            return {}
        try:
            data = json.loads(self.trigger_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}


def _semantic_filename_score(
    stem: str,
    user_text: str,
    reply_text: str,
    emotion: str,
) -> int:
    terms = [term.strip().lower() for term in _FILENAME_SPLIT_RE.split(stem) if term.strip()]
    if not terms:
        return 0

    user_normalized = _normalize_semantic_text(user_text)
    reply_normalized = _normalize_semantic_text(reply_text)
    score = 0
    for term in terms:
        normalized_term = _normalize_semantic_text(term)
        if not normalized_term:
            continue
        if normalized_term in user_normalized:
            score += 28 + min(12, len(normalized_term) * 2)
        if normalized_term in reply_normalized:
            score += 34 + min(12, len(normalized_term) * 2)
        for label, aliases in _FILENAME_CONTEXT_ALIASES.items():
            if _normalize_semantic_text(label) not in normalized_term:
                continue
            if any(_normalize_semantic_text(alias) in user_normalized for alias in aliases):
                score += 18
            if any(_normalize_semantic_text(alias) in reply_normalized for alias in aliases):
                score += 22

    normalized_emotion = _normalize_emotion(emotion)
    for hint in _FILENAME_EMOTION_HINTS.get(normalized_emotion, ()):
        if _normalize_semantic_text(hint) in _normalize_semantic_text(stem):
            score += 12
    return score


def _normalize_semantic_text(value: str) -> str:
    return re.sub(r"[\W_]+", "", str(value or "").lower(), flags=re.UNICODE)


_as_list = _sticker_core._as_list
_image_files_in_dir = _sticker_core._image_files_in_dir
_normalize_emotion = _sticker_core._normalize_emotion
_score_emotion = _sticker_core._score_emotion
_looks_like_image = _sticker_core._looks_like_image
_looks_like_url = _sticker_core._looks_like_url
_in_cooldown = _sticker_core._in_cooldown
_first_url = _sticker_core._first_url
_suffix_from_url = _sticker_core._suffix_from_url
_write_capture_metadata = _sticker_core._write_capture_metadata

