"""Phase 3 corpus, publication, and actual OneBot ingress boundaries."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from atri_qq_bot.helldivers import public_guide_publish
from atri_qq_bot.helldivers.config import HelldiversConfig
from atri_qq_bot.helldivers.core.public_guides import PublicGuideCorpus, PublicGuideService
from atri_qq_bot.knowledge.store import KnowledgeStore
from atri_qq_bot.message_plan import OutgoingMessage
from atri_qq_bot.onebot.server import OneBotServer


def _snapshot() -> dict:
    return {"schema_version": 1, "game": "hd2", "sections": [
        {"document_id": "weapon-guide", "version": "1.2", "section": "主武器",
         "title": "电弧装备", "source": "https://example.com/guide-v12",
         "text": "用正确的武器型号核对版本。ARC-12 Blitzer 的名字见军械库。"},
        {"document_id": "weapon-guide", "version": "1.3", "section": "新版本主武器",
         "title": "电弧装备", "source": "https://example.com/guide-v13",
         "text": "新版本武器的 ARC-12 Blitzer 仍可从军械库核对。"},
    ]}


def _payload(data: dict | None = None) -> bytes:
    return json.dumps(_snapshot() if data is None else data).encode()


def _config(tmp_path: Path, **values) -> HelldiversConfig:
    return HelldiversConfig(tmp_path, values)


def _service(tmp_path: Path, **options) -> PublicGuideService:
    values = {
        "public_guide_enabled": True,
        "public_guide_sessions": "10001:group:20001,10001:private:10002",
        "public_guide_directory": str(tmp_path),
    }
    values.update(options)
    (tmp_path / "corpus.json").write_bytes(_payload())
    return PublicGuideService.from_config(_config(tmp_path, **values))


def test_default_off_does_not_read_even_with_an_allowlist(monkeypatch, tmp_path):
    monkeypatch.delenv("HD2_PUBLIC_GUIDE_ENABLED", raising=False)
    monkeypatch.setenv("HD2_PUBLIC_GUIDE_SESSIONS", "10001:group:20001")
    monkeypatch.setenv("HD2_PUBLIC_GUIDE_DIR", str(tmp_path))

    def fail_read(*args):
        pytest.fail("disabled lookup opened the corpus")

    monkeypatch.setattr(PublicGuideCorpus, "from_path", fail_read)
    service = PublicGuideService.from_config(HelldiversConfig.from_env(tmp_path))
    assert service.enabled is False
    assert service.command_reply("/hd2guide ARC-12", account_id=10001, session_key="group:20001") is None


def test_fixed_corpus_search_can_filter_public_metadata():
    corpus = PublicGuideCorpus.from_bytes(_payload())
    assert corpus.search("ＡＲＣ－１２", version="1.3")[0].section == "新版本主武器"
    assert not corpus.search("XARC-12")
    assert corpus.search("", source="https://example.com/guide-v12")[0].version == "1.2"
    assert corpus.search("武器", section="主武器")[0].version == "1.2"
    assert not corpus.search("武器", version="0.1")


@pytest.mark.parametrize("query,expected,excluded", [
    ("ARC-12 1.3", "1.3", "1.2"),
    ("ARC-12 --version 1.3", "1.3", "1.2"),
    ('ARC-12 --section "主武器"', "1.2", "1.3"),
    ("--source https://example.com/guide-v13", "1.3", "1.2"),
    ('--version 1.3 --section "新版本主武器" --source https://example.com/guide-v13', "1.3", "1.2"),
])
def test_guide_command_filters_multiple_matching_document_versions(tmp_path, query, expected, excluded):
    service = _service(tmp_path)
    reply = service.command_reply(f"/hd2guide {query}", account_id=10001, session_key="group:20001")
    assert f"文档版本 {expected}）" in reply
    assert f"文档版本 {excluded}）" not in reply


def test_guide_command_keeps_keyword_search_and_rejects_invalid_filters(tmp_path):
    service = _service(tmp_path)

    def reply(query):
        return service.command_reply(f"/hd2guide {query}", account_id=10001, session_key="group:20001")

    unfiltered = reply("ARC-12")
    assert "文档版本 1.2）" in unfiltered and "文档版本 1.3）" in unfiltered
    assert reply("ARC-12 --version 0.1") == "公开攻略中没有匹配的章节。"
    assert reply("--version 1.3 --section 主武器") == "公开攻略中没有匹配的章节。"
    assert reply("--source https://example.com/Guide-v13") == "公开攻略中没有匹配的章节。"
    for invalid in ('ARC-12 --section "主武器', "ARC-12 --version", "--scope private:10002",
                    "--version 1.2 --version 1.3"):
        assert reply(invalid).startswith("用法：/hd2guide")


@pytest.mark.parametrize("field,value", [
    ("game", "another_game"),
    ("schema_version", True),
    ("scope", "private:10002"),
])
def test_corpus_rejects_unexpected_game_or_scope(field, value):
    data = _snapshot()
    data[field] = value
    with pytest.raises(ValueError):
        PublicGuideCorpus.from_bytes(_payload(data))


def test_bundle_is_usable_and_master_switch_applies(tmp_path):
    options = dict(public_guide_enabled=True, public_guide_sessions="10001:private:10002")
    service = PublicGuideService.from_config(_config(tmp_path, **options))
    assert "PlayStation" in service.command_reply(
        "/hd2guide ARC-12", account_id=10001, session_key="private:10002"
    )
    assert not PublicGuideService.from_config(_config(tmp_path, enabled=False, **options)).enabled


def test_private_store_is_never_used_and_all_targets_are_account_bound(tmp_path, monkeypatch):
    def no_private_lookup(*args, **kwargs):
        pytest.fail("public retrieval consulted private knowledge")

    monkeypatch.setattr(KnowledgeStore, "search", no_private_lookup)
    service = _service(tmp_path)
    group = service.command_reply("/hd2guide ARC-12", account_id=10001, session_key="group:20001")
    assert group and "https://example.com/guide-v12" in group
    assert group == service.command_reply(
        "/hd2guide ARC-12", account_id=10001, session_key="private:10002"
    )
    for account, session in ((10002, "group:20001"), (10001, "group:999"), (None, "private:10002")):
        assert service.command_reply(
            "/hd2guide group:20001 ARC-12", account_id=account, session_key=session
        ) == ""
    assert service.command_reply("", account_id=10001, session_key="group:20001") is None
    assert not _service(tmp_path, public_guide_sessions="10001:group:20001,*").enabled


def test_invalid_override_never_uses_bundled_fallback(tmp_path):
    (tmp_path / "corpus.json").write_text('{"scope":"private:10002"}', encoding="utf-8")
    service = PublicGuideService.from_config(_config(
        tmp_path, public_guide_enabled=True, public_guide_sessions="10001:group:20001",
        public_guide_directory=str(tmp_path),
    ))
    assert service.command_reply(
        "/hd2guide ARC-12", account_id=10001, session_key="group:20001"
    ) == "公开攻略暂不可用。"
    assert service.command_reply(
        "/hd2guide ARC-12", account_id=10001, session_key="group:20002"
    ) == ""


class _Peer:
    def __init__(self, host):
        self.remote_address = (host, 1234)


@pytest.mark.parametrize("peer_host,verified,event_account,group,should_send", [
    ("127.0.0.1", 10001, 10001, 20001, True),
    ("::1", 10001, 10001, 20001, True),
    ("192.0.2.10", 10001, 10001, 20001, False),
    ("127.0.0.1", None, 10001, 20001, False),
    ("127.0.0.1", 10002, 10001, 20001, False),
    ("127.0.0.1", 10001, None, 20001, False),
    ("127.0.0.1", 10001, 10002, 20001, False),
    ("127.0.0.1", 10001, 10001, 20002, False),
])
def test_onebot_ingress_uses_only_verified_pilot_identity(
    tmp_path, peer_host, verified, event_account, group, should_send,
):
    server = object.__new__(OneBotServer)
    peer = _Peer(peer_host)
    server.config = SimpleNamespace(bot_qq=10001)
    server._hd2_public_guides = _service(tmp_path)
    server._verified_onebot_accounts = {peer: verified} if verified else {}
    server.helldivers = SimpleNamespace(handle=AsyncMock(side_effect=AssertionError("tool routing changed")))
    server.send_reply = AsyncMock()
    event = {
        "post_type": "message", "message_type": "group", "self_id": event_account,
        "group_id": group, "user_id": 10002, "message": "/hd2guide ARC-12 1.3",
    }
    asyncio.run(server._handle_event(peer, event))
    if should_send:
        server.send_reply.assert_awaited_once()
        messages = server.send_reply.await_args.args[2]
        assert len(messages) == 1
        assert isinstance(messages[0], OutgoingMessage) and messages[0].kind == "text"
        assert "ARC-12" in messages[0].content
        assert "文档版本 1.3）" in messages[0].content
        assert "文档版本 1.2）" not in messages[0].content
    else:
        server.send_reply.assert_not_awaited()


def test_phase_three_has_no_language_tool_schema(tmp_path):
    from atri_qq_bot.llm_tools.schema import available_tool_schemas
    from atri_qq_bot.helldivers.bridge import HelldiversBridge

    assert HelldiversBridge(_config(tmp_path)).parse("/hd2guide ARC-12") is None
    tools = available_tool_schemas(SimpleNamespace(hd2_natural_language_enabled=True), hd2_nl_allowed=True)
    assert "query_helldivers" in repr(tools)
    assert "hd2guide" not in repr(tools)


def test_publisher_checks_os_role_before_accessing_source(tmp_path, monkeypatch):
    grp = pytest.importorskip("grp")

    monkeypatch.setattr(grp, "getgrnam", lambda _: SimpleNamespace(gr_gid=4444))
    monkeypatch.setattr(os, "getegid", lambda: 5555)
    monkeypatch.setattr(os, "getgroups", lambda: [5555])
    with pytest.raises(PermissionError):
        public_guide_publish.publish(tmp_path / "missing-source.json", tmp_path)
    assert not (tmp_path / "corpus.json").exists()


def test_authorized_publish_validates_before_atomic_replacement(tmp_path, monkeypatch):
    grp = pytest.importorskip("grp")

    monkeypatch.setattr(grp, "getgrnam", lambda _: SimpleNamespace(gr_gid=4444))
    monkeypatch.setattr(os, "getegid", lambda: 5555)
    monkeypatch.setattr(os, "getgroups", lambda: [4444])
    source, target = tmp_path / "source.json", tmp_path / "corpus.json"
    source.write_bytes(_payload())
    assert public_guide_publish.publish(source, tmp_path) == target
    assert target.read_bytes() == _payload()

    source.write_text('{"schema_version":1,"game":"hd2","sections":[]}', encoding="utf-8")
    with pytest.raises(ValueError):
        public_guide_publish.publish(source, tmp_path)
    assert target.read_bytes() == _payload()
    assert not list(tmp_path.glob(".guide-*"))


@pytest.mark.skipif(not hasattr(os, "O_DIRECTORY"), reason="requires directory file descriptors")
@pytest.mark.parametrize("fail_directory_sync", [False, True])
def test_publisher_syncs_parent_after_replacement(tmp_path, monkeypatch, fail_directory_sync):
    monkeypatch.setattr(public_guide_publish, "_has_publish_role", lambda: True)
    source, target = tmp_path / "source.json", tmp_path / "corpus.json"
    payload = _payload()
    source.write_bytes(payload)
    target.write_bytes(b"previous snapshot")
    real_fsync = os.fsync
    syncs = []
    directories = []

    def fsync(fd):
        is_directory = stat.S_ISDIR(os.fstat(fd).st_mode)
        syncs.append(is_directory)
        if is_directory:
            directories.append(fd)
            assert target.read_bytes() == payload
            if fail_directory_sync:
                raise OSError(errno.EIO, "test directory sync failure")
        else:
            assert target.read_bytes() == b"previous snapshot"
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    if fail_directory_sync:
        with pytest.raises(OSError, match="directory durability unconfirmed"):
            public_guide_publish.publish(source, tmp_path)
    else:
        assert public_guide_publish.publish(source, tmp_path) == target

    assert syncs == [False, True]
    with pytest.raises(OSError) as error:
        os.fstat(directories[0])
    assert error.value.errno == errno.EBADF
    assert target.read_bytes() == payload
    assert not list(tmp_path.glob(".guide-*"))
