"""Regression tests for the 2026-12 security audit hardening."""
from __future__ import annotations

import asyncio
import io
import os
import socket
import stat
import zipfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

from atri_qq_bot.helldivers.clients.companion_screenshot import (
    sanitize_wiki_html_for_render,
)
from atri_qq_bot.llm_tools.web_safety import wrap_untrusted_web_content
from atri_qq_bot.net_guard import (
    ResponseTooLargeError,
    UnsafeURLError,
    _normalize_redirect_target,
    read_response_limited,
    resolve_public_host,
    validate_public_http_url,
)
from atri_qq_bot.onebot.server_parts.server_connection import (
    _onebot_connection_authorized,
)
from atri_qq_bot.toolbox_parts.local_files import allowed_local_file
from atri_qq_bot.toolbox_parts.office_docs import (
    MAX_OFFICE_ARCHIVE_MEMBERS,
    read_office_part,
    validate_office_archive,
)
from atri_qq_bot.toolbox_parts.request_collection import _collect_request
from atri_shared.voice_endpoint import voice_service_token
from atri_webui.server_parts.handler_core import HandlerCoreMixin
from deploy.sticker_gallery import GalleryHandler


def test_public_url_validation_blocks_private_and_malformed_targets() -> None:
    assert validate_public_http_url("HTTPS://Example.com:443/a?b=1#frag") == (
        "https://example.com:443/a?b=1"
    )
    for url in [
        "http://127.0.0.1/",
        "http://localhost/",
        "http://10.0.0.1/",
        "http://169.254.169.254/latest/meta-data",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://user:pass@example.com/",
        "http://example.com:99999/",
        "ftp://example.com/file",
    ]:
        assert validate_public_http_url(url) == "", url
    assert _normalize_redirect_target("https://example.com/a", "http://127.0.0.1/") == ""


def test_dns_resolution_rejects_private_mix(monkeypatch) -> None:
    monkeypatch.delenv("ATRI_NET_GUARD_ALLOW_PRIVATE", raising=False)

    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(UnsafeURLError):
        asyncio.run(resolve_public_host("example.com", 443))


def test_limited_response_reader_rejects_overflow_and_truncates() -> None:
    class FakeResponse:
        def __init__(self, chunks):
            self._chunks = chunks

        async def aiter_bytes(self):
            for chunk in self._chunks:
                yield chunk

    with pytest.raises(ResponseTooLargeError):
        asyncio.run(read_response_limited(FakeResponse([b"abcd", b"ef"]), 5))
    assert asyncio.run(
        read_response_limited(FakeResponse([b"abcd", b"ef"]), 5, truncate=True)
    ) == b"abcde"


def test_local_file_access_is_opt_in_and_confined_to_roots(tmp_path) -> None:
    root = tmp_path / "allowed"
    root.mkdir()
    inside = root / "note.txt"
    inside.write_text("ok", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    link = root / "link.txt"
    try:
        link.symlink_to(outside)
    except OSError:
        link = None
    config = SimpleNamespace(
        toolbox_local_file_access=True,
        toolbox_local_file_roots=(str(root),),
    )
    assert allowed_local_file(inside, config=config) == inside.resolve()
    assert allowed_local_file(outside, config=config) is None
    if link is not None:
        assert allowed_local_file(link, config=config) is None
    assert allowed_local_file(
        inside, config=SimpleNamespace(toolbox_local_file_access=False)
    ) is None


def test_local_paths_typed_in_chat_require_explicit_opt_in(tmp_path) -> None:
    target = tmp_path / "a.txt"
    target.write_text("x", encoding="utf-8")
    text = f"看看这个文档 {target}"
    blocked = _collect_request({"message": ""}, text)
    assert blocked.paths == []
    allowed = _collect_request({"message": ""}, text, allow_local_paths=True)
    assert any(str(path) == str(target) for path in allowed.paths)


def test_office_zip_member_and_size_limits() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for index in range(MAX_OFFICE_ARCHIVE_MEMBERS + 1):
            archive.writestr(f"f{index}.xml", "x")
    with zipfile.ZipFile(io.BytesIO(buffer.getvalue())) as archive:
        with pytest.raises(ValueError):
            validate_office_archive(archive)

    bomb = io.BytesIO()
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", b"0" * (8 * 1024 * 1024 + 1))
    with zipfile.ZipFile(io.BytesIO(bomb.getvalue())) as archive:
        with pytest.raises(ValueError):
            validate_office_archive(archive)
        with pytest.raises(ValueError):
            read_office_part(archive, "word/document.xml")


class _AuthHandler(HandlerCoreMixin):
    def __init__(self, headers=None, token="secret-token") -> None:
        self.headers = headers or {}
        self.webui_state = SimpleNamespace(webui_token=token)
        self.errors: list[int] = []

    def _send_error(self, status, message="") -> None:
        self.errors.append(int(status))


def _authorize(handler: _AuthHandler, path: str) -> bool:
    return handler._authorize_webui_request(urlparse(path))


def test_webui_requires_token_host_and_same_origin() -> None:
    good_host = {"Host": "127.0.0.1:8787"}
    missing_token = _AuthHandler(good_host)
    assert not _authorize(missing_token, "/api/status")
    assert missing_token.errors == [401]

    ok_cookie = _AuthHandler({**good_host, "Cookie": "atri_webui_token=secret-token"})
    assert _authorize(ok_cookie, "/api/status")

    ok_header = _AuthHandler({**good_host, "X-Atri-Token": "secret-token"})
    assert _authorize(ok_header, "/api/status")

    root_query = _AuthHandler(good_host)
    assert _authorize(root_query, "/?token=secret-token")
    assert getattr(root_query, "_pending_webui_cookie", False) is True

    # Query tokens are only allowed on the bootstrap root path.
    api_query = _AuthHandler(good_host)
    assert not _authorize(api_query, "/api/status?token=secret-token")

    bad_host = _AuthHandler({"Host": "evil.example"})
    assert not _authorize(bad_host, "/api/status")
    assert bad_host.errors == [403]

    bad_origin = _AuthHandler(
        {
            **good_host,
            "Origin": "http://evil.example",
            "X-Atri-Token": "secret-token",
        }
    )
    assert not _authorize(bad_origin, "/api/status")

    same_origin = _AuthHandler(
        {
            **good_host,
            "Origin": "http://127.0.0.1:8787",
            "X-Atri-Token": "secret-token",
        }
    )
    assert _authorize(same_origin, "/api/status")


def test_voice_call_path_still_requires_loopback_host() -> None:
    h = _AuthHandler({"Host": "127.0.0.1:8787"}, token="admin-secret")
    assert _authorize(h, "/voice-call?token=call-session")
    bad = _AuthHandler({"Host": "evil.example"}, token="admin-secret")
    assert not _authorize(bad, "/voice-call?token=call-session")


def _ws(path="/onebot", headers=None):
    return SimpleNamespace(
        request=SimpleNamespace(path=path, headers=headers or {})
    )


def test_onebot_rejects_wrong_path_browser_origin_and_bad_token() -> None:
    empty = SimpleNamespace(onebot_access_token="")
    assert _onebot_connection_authorized(_ws(), None, empty) == (True, "")
    assert _onebot_connection_authorized(_ws("/evil"), None, empty)[0] is False
    assert _onebot_connection_authorized(
        _ws(headers={"Origin": "http://localhost:3000"}), None, empty
    )[0] is False

    protected = SimpleNamespace(onebot_access_token="s3cret")
    assert _onebot_connection_authorized(_ws(), None, protected)[0] is False
    assert _onebot_connection_authorized(
        _ws(headers={"Authorization": "Bearer wrong"}), None, protected
    )[0] is False
    assert _onebot_connection_authorized(
        _ws(headers={"Authorization": "Bearer s3cret"}), None, protected
    )[0] is True
    assert _onebot_connection_authorized(
        _ws("/onebot?access_token=s3cret"), None, protected
    )[0] is True


def test_sticker_gallery_escapes_filename_attributes() -> None:
    evil = 'x" onclick="alert(1).png'
    html = GalleryHandler._review_actions(None, evil)
    assert 'onclick="approve(this,\'x"' not in html
    assert 'data-rel="x&quot; onclick=&quot;alert(1).png"' in html

    handler = object.__new__(GalleryHandler)
    handler.headers = {"Host": "127.0.0.1:8788", "Origin": "http://127.0.0.1:8788"}
    assert handler._origin_allowed()
    handler.headers = {"Host": "127.0.0.1:8788", "Origin": "http://evil.example"}
    assert not handler._origin_allowed()


def test_voice_service_token_persists_with_0600(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ATRI_VOICE_SERVICE_TOKEN", "explicit-voice-token")
    assert voice_service_token() == "explicit-voice-token"

    token_file = tmp_path / "voice" / "service.token"
    monkeypatch.delenv("ATRI_VOICE_SERVICE_TOKEN", raising=False)
    monkeypatch.setenv("ATRI_VOICE_TOKEN_FILE", str(token_file))
    # Ignore any token present in a developer's project .env.
    monkeypatch.setattr(
        "atri_shared.voice_endpoint.dotenv_values", lambda *args, **kwargs: {}
    )
    first = voice_service_token()
    assert len(first) >= 24
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    assert voice_service_token() == first


def test_wiki_render_html_sanitizer_removes_active_content() -> None:
    source = (
        "<html><head><meta http-equiv='refresh' content='0;url=http://evil'>"
        "<script>alert(1)</script></head>"
        "<body onload='alert(2)'><img src=x onerror='alert(3)'>"
        "<iframe src='http://127.0.0.1/'></iframe><p>正文</p></body></html>"
    )
    cleaned = sanitize_wiki_html_for_render(source)
    assert "<script" not in cleaned.lower()
    assert "<iframe" not in cleaned.lower()
    assert "http-equiv='refresh'" not in cleaned.lower()
    assert "onload" not in cleaned.lower()
    assert "onerror" not in cleaned.lower()
    assert "Content-Security-Policy" in cleaned
    assert "script-src 'none'" in cleaned
    assert "正文" in cleaned
    wrapped = wrap_untrusted_web_content("正文")
    assert "正文" in wrapped and "不可信" in wrapped
