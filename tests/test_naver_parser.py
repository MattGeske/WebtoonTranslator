from __future__ import annotations

import pytest
import httpx

from app.config import Settings
from app.crypto import SecretBox
from app.db import Database
from app.services.naver_client import (
    NaverAuthRequiredError,
    NaverClient,
    NaverEpisodeLockedError,
    is_allowed_image_url,
    parse_naver_url,
)


def test_parse_naver_url_variants():
    assert parse_naver_url("183559") == (183559, None)
    assert parse_naver_url("https://comic.naver.com/webtoon/list?titleId=183559") == (183559, None)
    assert parse_naver_url("https://m.comic.naver.com/webtoon/detail?titleId=183559&no=650") == (183559, 650)
    assert parse_naver_url("comic.naver.com/webtoon/detail?titleId=769209&no=12") == (769209, 12)


@pytest.mark.parametrize(
    "bad_input",
    [
        "",
        "https://example.com/webtoon/list?titleId=183559",
        "https://comic.naver.com/webtoon/list",
        "https://comic.naver.com/webtoon/list?titleId=abc",
    ],
)
def test_parse_naver_url_invalid(bad_input: str):
    with pytest.raises(ValueError):
        parse_naver_url(bad_input)


def test_is_allowed_image_url_ssrf_allowlist():
    assert is_allowed_image_url("https://image-comic.pstatic.net/webtoon/183559/1/foo.jpg")
    assert is_allowed_image_url("https://shared-comic.pstatic.net/thumb/webtoon/183559/a.jpg")
    assert is_allowed_image_url("https://ssl.pstatic.net/static/comic/images/og_tag_v3.png")

    assert not is_allowed_image_url("http://image-comic.pstatic.net/webtoon/183559/1/foo.jpg")
    assert not is_allowed_image_url("https://127.0.0.1:8080/secret")
    assert not is_allowed_image_url("https://169.254.169.254/latest/meta-data/")
    assert not is_allowed_image_url("https://image-comic.pstatic.net.evil.com/a.jpg")
    assert not is_allowed_image_url("https://user:pass@image-comic.pstatic.net/a.jpg")


@pytest.mark.anyio
async def test_get_episode_detail_parses_html(tmp_path, monkeypatch):
    cfg = Settings(data_dir=tmp_path)
    db = Database(cfg.db_path, SecretBox(cfg.secret_key_path))
    client = NaverClient(db)

    sample_html = """
    <html>
      <head><title>신의 탑 - 1화 : 네이버웹툰</title></head>
      <body>
        <div class="wt_viewer">
          <img src="https://image-comic.pstatic.net/static/agerate/age_12_white.jpg">
          <img src="https://image-comic.pstatic.net/webtoon/183559/2/img_2.jpg" id="content_image_1">
          <img src="https://image-comic.pstatic.net/webtoon/183559/2/img_1.jpg" id="content_image_0">
        </div>
        <script>
          prevArticle: { no: '1', blindInspection: false },
          nextArticle: { no: '3', charge: false, blindInspection: false }
        </script>
      </body>
    </html>
    """

    class FakeResp:
        status_code = 200
        url = "https://comic.naver.com/webtoon/detail?titleId=183559&no=2"
        text = sample_html
        def raise_for_status(self): pass

    class FakeAsyncClient:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def get(self, url): return FakeResp()

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    detail = await client.get_episode_detail(183559, 2)
    assert detail["subtitle_ko"] == "1화"
    assert detail["prev_no"] == 1
    assert detail["next_no"] == 3
    assert detail["image_urls"] == [
        "https://image-comic.pstatic.net/webtoon/183559/2/img_1.jpg",
        "https://image-comic.pstatic.net/webtoon/183559/2/img_2.jpg",
    ]


@pytest.mark.anyio
async def test_get_episode_detail_auth_and_locked_errors(tmp_path, monkeypatch):
    cfg = Settings(data_dir=tmp_path)
    db = Database(cfg.db_path, SecretBox(cfg.secret_key_path))
    client = NaverClient(db)

    class AuthRedirectResp:
        status_code = 200
        url = "https://nid.naver.com/nidlogin.login?url=..."
        text = "<html></html>"
        def raise_for_status(self): pass

    class FakeClient1:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def get(self, url): return AuthRedirectResp()

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient1)
    with pytest.raises(NaverAuthRequiredError):
        await client.get_episode_detail(183559, 999)

    class LockedResp:
        status_code = 200
        url = "https://comic.naver.com/webtoon/detail?titleId=183559&no=999"
        text = "<html><body><div>유료 회차 입니다. 쿠키가 필요합니다.</div></body></html>"
        def raise_for_status(self): pass

    class FakeClient2:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def get(self, url): return LockedResp()

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient2)
    with pytest.raises(NaverEpisodeLockedError):
        await client.get_episode_detail(183559, 999)
