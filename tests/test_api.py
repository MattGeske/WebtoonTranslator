from __future__ import annotations

import io
import sqlite3
import time

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from app.config import Settings
from app.main import create_app
from app.services.image_pipeline import OCRLine


def _make_jpeg_bytes(text_color=(15, 15, 15)) -> bytes:
    img = Image.new("RGB", (500, 700), (250, 250, 250))
    draw = ImageDraw.Draw(img)
    draw.rectangle([60, 80, 320, 220], fill=(255, 255, 255), outline=(20, 20, 20), width=3)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def test_health_auth_encryption_and_security(tmp_path):
    cfg = Settings(data_dir=tmp_path)
    app = create_app(cfg)

    with TestClient(app) as client:
        r = client.get("/api/health")
        assert r.status_code == 200
        assert r.json()["status"] == "ok"
        assert r.json()["version"] == "1.0.0"

        index_resp = client.get("/")
        assert index_resp.status_code == 200
        assert index_resp.headers.get("cache-control") == "no-cache"
        assert "v1.0.0" in index_resp.text

        js_resp = client.get("/static/js/app.js")
        assert js_resp.status_code == 200
        assert js_resp.headers.get("cache-control") == "no-cache"

        # Save manual Naver cookies & verify encrypted in SQLite
        secret_aut = "super_secret_aut_token_123"
        secret_ses = "super_secret_ses_token_456"
        r = client.post(
            "/api/auth/cookies",
            json={"nid_aut": secret_aut, "nid_ses": secret_ses},
        )
        assert r.status_code == 200
        assert r.json()["connected"] is True

        conn = sqlite3.connect(str(cfg.db_path))
        row = conn.execute("SELECT value, encrypted FROM settings WHERE key='naver_cookies'").fetchone()
        conn.close()
        assert row is not None
        assert row[1] == 1
        assert secret_aut not in row[0]
        assert secret_ses not in row[0]

        # Settings API saves encrypted keys and never leaks plaintext back
        r = client.put(
            "/api/settings",
            json={"gemini_api_key": "AIzaSecretKey999", "ocr_provider": "hybrid"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["version"] == "1.0.0"
        assert body["has_gemini_key"] is True
        assert body["ocr_provider"] == "hybrid"
        assert "AIzaSecretKey999" not in r.text

        # SSRF block on image proxy
        r = client.get("/api/naver/image-proxy", params={"url": "http://127.0.0.1:8080/api/health"})
        assert r.status_code == 400

        # Path traversal block on panels endpoint
        r = client.get("/api/episodes/183559/1/panels/..%2Freader.db")
        assert r.status_code in (400, 404)
        r = client.get("/api/episodes/183559/1/panels/evil.txt")
        assert r.status_code == 400


def test_end_to_end_episode_pipeline_and_glossary_retranslate(tmp_path, monkeypatch):
    cfg = Settings(data_dir=tmp_path, prefetch_count=0)
    app = create_app(cfg)
    raw_strip = _make_jpeg_bytes()

    async def fake_series_info(title_id: int):
        return {
            "title_id": title_id,
            "title_ko": "신의 탑",
            "author": "SIU",
            "synopsis_ko": "탑을 오르는 소년의 이야기",
            "thumbnail_url": "https://image-comic.pstatic.net/webtoon/183559/thumb.jpg",
            "finished": False,
            "daily_pass": False,
            "rest": False,
            "publish_days": ["MONDAY"],
            "age_rating": "RATE_12",
        }

    async def fake_episode_detail(title_id: int, no: int):
        return {
            "title_id": title_id,
            "no": no,
            "subtitle_ko": "1화",
            "prev_no": None,
            "next_no": 2,
            "image_urls": ["https://image-comic.pstatic.net/webtoon/183559/1/01.jpg"],
            "referer": "https://comic.naver.com/webtoon/detail?titleId=183559&no=1",
        }

    async def fake_fetch_image(url: str, referer: str = ""):
        return raw_strip, "image/jpeg"

    async def fake_recognize_panel(panel_path, provider):
        return [OCRLine(bbox=(75, 110, 290, 165), text="밤, 여기야!", score=0.98)]

    async def fake_translate_bubbles(items, **kwargs):
        from app.services.translator import TranslationResult

        glossary = kwargs.get("glossary") or {}
        hero_name = glossary.get("밤", "Night")
        out = {}
        for item in items:
            if item["id"] == "__subtitle__":
                out["__subtitle__"] = "Episode 1"
            else:
                out[item["id"]] = f"{hero_name}, over here!"
        return TranslationResult(translations=out, provider="mock")

    app.state.naver.get_series_info = fake_series_info
    app.state.naver.get_episode_detail = fake_episode_detail
    app.state.naver.fetch_image_bytes = fake_fetch_image
    app.state.ocr_router.recognize_panel = fake_recognize_panel
    app.state.translator_router.translate_bubbles = fake_translate_bubbles

    with TestClient(app) as client:
        r = client.post("/api/library", json={"input": "https://comic.naver.com/webtoon/list?titleId=183559"})
        assert r.status_code == 200
        assert r.json()["series"]["title_id"] == 183559

        # Trigger episode processing
        r = client.get("/api/episodes/183559/1")
        assert r.status_code == 200

        episode_payload = None
        for _ in range(30):
            res = client.get("/api/episodes/183559/1").json()
            if res["status"] == "ready":
                episode_payload = res["episode"]
                break
            time.sleep(0.1)

        assert episode_payload is not None
        assert episode_payload["panels"][0]["bubbles"][0]["text_en"] == "Night, over here!"

        panel_file = episode_payload["panels"][0]["filename"]
        img_resp = client.get(f"/api/episodes/183559/1/panels/{panel_file}")
        assert img_resp.status_code == 200
        assert img_resp.headers["content-type"].startswith("image/jpeg")

        # Update glossary & re-translate without re-running OCR
        client.put("/api/library/183559/glossary", json={"glossary": {"밤": "Bam"}})
        r = client.post("/api/episodes/183559/1/reprocess", json={"translate_only": True})
        assert r.status_code == 200

        updated_ep = None
        for _ in range(30):
            res = client.get("/api/episodes/183559/1").json()
            if res["status"] == "ready":
                text_en = res["episode"]["panels"][0]["bubbles"][0]["text_en"]
                if "Bam" in text_en:
                    updated_ep = res["episode"]
                    break
            time.sleep(0.1)

        assert updated_ep is not None
        assert updated_ep["panels"][0]["bubbles"][0]["text_en"] == "Bam, over here!"


def test_auto_retranslate_after_key_configured_and_test_translator(tmp_path):
    cfg = Settings(data_dir=tmp_path, prefetch_count=0)
    app = create_app(cfg)
    raw_strip = _make_jpeg_bytes()

    async def fake_episode_detail(title_id: int, no: int):
        return {
            "title_id": title_id,
            "no": no,
            "subtitle_ko": "1화",
            "prev_no": None,
            "next_no": 2,
            "image_urls": ["https://image-comic.pstatic.net/webtoon/183559/1/01.jpg"],
            "referer": "https://comic.naver.com/webtoon/detail?titleId=183559&no=1",
        }

    async def fake_fetch_image(url: str, referer: str = ""):
        return raw_strip, "image/jpeg"

    async def fake_recognize_panel(panel_path, provider):
        return [OCRLine(bbox=(75, 110, 290, 165), text="안녕하세요!", score=0.98)]

    app.state.naver.get_episode_detail = fake_episode_detail
    app.state.naver.fetch_image_bytes = fake_fetch_image
    app.state.ocr_router.recognize_panel = fake_recognize_panel

    with TestClient(app) as client:
        # 1. Process episode before any API key is configured -> cached with needs_api_key=True
        client.get("/api/episodes/183559/1")
        ep_unconfigured = None
        for _ in range(30):
            res = client.get("/api/episodes/183559/1").json()
            if res["status"] == "ready":
                ep_unconfigured = res["episode"]
                break
            time.sleep(0.1)
        assert ep_unconfigured is not None
        assert ep_unconfigured["needs_api_key"] is True
        assert ep_unconfigured["panels"][0]["bubbles"][0]["text_en"] == ""

        # 2. Save a Gemini key and mock Gemini response, then test /api/settings/test-translator
        client.put("/api/settings", json={"gemini_api_key": "valid-test-key"})

        async def fake_gemini_translate(items, **kwargs):
            from app.services.translator import TranslationResult

            return TranslationResult(
                translations={str(x["id"]): "Hello!" for x in items},
                provider="gemini:gemini-3.5-flash-lite",
            )

        app.state.translator_router.gemini.translate_bubbles = fake_gemini_translate

        test_resp = client.post("/api/settings/test-translator")
        assert test_resp.status_code == 200
        assert test_resp.json()["ok"] is True
        assert test_resp.json()["sample_en"] == "Hello!"

        # 3. Reopening the episode automatically triggers translate_only re-translation
        ep_translated = None
        for _ in range(30):
            res = client.get("/api/episodes/183559/1").json()
            if res["status"] == "ready" and not res["episode"].get("needs_api_key"):
                ep_translated = res["episode"]
                break
            time.sleep(0.1)

        assert ep_translated is not None
        assert ep_translated["panels"][0]["bubbles"][0]["text_en"] == "Hello!"


def test_browse_series_batch_translation_and_search(tmp_path):
    cfg = Settings(data_dir=tmp_path, prefetch_count=0)
    app = create_app(cfg)

    with TestClient(app) as client:
        # 1. Unconfigured API key returns needs_api_key=True cleanly
        r0 = client.post("/api/translate/batch", json={"texts": ["123", "신의 탑"]})
        assert r0.status_code == 200
        d0 = r0.json()
        assert d0["needs_api_key"] is True
        assert d0["translations"]["123"] == "123"

        # 2. Batch size > 150 returns HTTP 400
        too_many = client.post("/api/translate/batch", json={"texts": [f"t{i}" for i in range(151)]})
        assert too_many.status_code == 400

        # 3. Configure key & mock Gemini metadata translations
        client.put("/api/settings", json={"gemini_api_key": "valid-test-key"})

        async def fake_ui_gemini(items, **kwargs):
            from app.services.translator import TranslationResult

            mapping = {
                "신의 탑": "Tower of God",
                "이현민": "Lee Hyun-min",
                "1화": "Episode 1",
                "탑의 이야기": "Story of the Tower",
            }
            return TranslationResult(
                translations={str(x["id"]): mapping.get(x["ko"], x["ko"]) for x in items},
                provider="gemini:gemini-3.5-flash-lite",
            )

        app.state.translator_router.gemini.translate_bubbles = fake_ui_gemini

        r1 = client.post(
            "/api/translate/batch",
            json={"texts": ["신의 탑", "이현민", "1화", "SIU"]},
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["translated_count"] == 3
        assert d1["cached_count"] == 0
        assert d1["translations"] == {
            "신의 탑": "Tower of God",
            "이현민": "Lee Hyun-min",
            "1화": "Episode 1",
            "SIU": "SIU",
        }

        # Repeat call hits SQLite cache
        r2 = client.post("/api/translate/batch", json={"texts": ["신의 탑", "이현민", "1화"]})
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["cached_count"] == 3
        assert d2["translated_count"] == 0
        assert d2["provider"] == "cache"

        # 4. Weekday / Series / Episodes endpoints return cached translations
        async def fake_weekday(day=None):
            return {
                "MONDAY": [
                    {
                        "title_id": 183559,
                        "title_name": "신의 탑",
                        "author": "이현민",
                        "thumbnail_url": "https://image-comic.pstatic.net/t.jpg",
                        "adult": False,
                        "up": True,
                        "rest": False,
                        "bm": False,
                        "star_score": 9.9,
                    }
                ]
            }

        async def fake_series_info(title_id):
            return {
                "title_id": title_id,
                "title_ko": "신의 탑",
                "author": "이현민",
                "synopsis_ko": "탑의 이야기",
                "thumbnail_url": "https://image-comic.pstatic.net/t.jpg",
                "finished": False,
                "daily_pass": False,
                "rest": False,
                "publish_days": ["MONDAY"],
                "age_rating": "RATE_12",
            }

        async def fake_episode_list(title_id, page=1, sort="DESC"):
            return {
                "title_id": title_id,
                "total_count": 1,
                "finished": False,
                "daily_pass": False,
                "episodes": [
                    {
                        "no": 1,
                        "subtitle": "1화",
                        "thumbnail_url": "https://image-comic.pstatic.net/e1.jpg",
                        "star_score": 9.9,
                        "service_date": "2010.07.05",
                        "charge": False,
                        "thumbnail_lock": False,
                        "bgm": False,
                        "up": False,
                    }
                ],
                "page_info": {"page": 1, "total_pages": 1, "total_rows": 1, "prev_page": 0, "next_page": 0},
            }

        async def fake_search_webtoons(keyword):
            if keyword == "신의 탑":
                return [
                    {
                        "title_id": 183559,
                        "title_name": "신의 탑",
                        "author": "이현민",
                        "thumbnail_url": "https://image-comic.pstatic.net/t.jpg",
                        "adult": False,
                        "finished": False,
                        "star_score": 9.9,
                        "synopsis": "탑의 이야기",
                    }
                ]
            return []

        async def fake_query_to_ko(query):
            return "신의 탑" if query == "Tower of God" else None

        app.state.naver.get_weekday_webtoons = fake_weekday
        app.state.naver.get_series_info = fake_series_info
        app.state.naver.get_episode_list = fake_episode_list
        app.state.naver.search_webtoons = fake_search_webtoons
        app.state.translator_router.translate_query_to_korean = fake_query_to_ko

        wk = client.get("/api/naver/weekday", params={"day": "MONDAY"}).json()
        entry = wk["days"]["MONDAY"][0]
        assert entry["title_en"] == "Tower of God"
        assert entry["author_en"] == "Lee Hyun-min"

        sr = client.get("/api/naver/series/183559").json()["series"]
        assert sr["title_en"] == "Tower of God"
        assert sr["author_en"] == "Lee Hyun-min"

        eps = client.get("/api/naver/series/183559/episodes").json()["episodes"]
        assert eps[0]["subtitle_en"] == "Episode 1"

        se = client.get("/api/naver/search", params={"q": "Tower of God"}).json()
        assert se["translated_query_ko"] == "신의 탑"
        assert len(se["results"]) == 1
        assert se["results"][0]["title_en"] == "Tower of God"


def test_chained_prefetch_on_cached_episode_reads(tmp_path):
    from app.services.naver_client import NaverEpisodeLockedError
    from app.services.translator import TranslationResult

    raw_strip = _make_jpeg_bytes()

    def _build_app(prefetch_count: int, data_subdir: str, fail_nos: set[int] | None = None):
        cfg = Settings(data_dir=tmp_path / data_subdir, prefetch_count=prefetch_count)
        app = create_app(cfg)
        calls: list[int] = []
        fail_set = fail_nos if fail_nos is not None else set()

        async def fake_episode_detail(title_id: int, no: int):
            calls.append(no)
            if no in fail_set:
                raise NaverEpisodeLockedError(f"Episode {no} is locked.")
            return {
                "title_id": title_id,
                "no": no,
                "subtitle_ko": f"{no}화",
                "prev_no": no - 1 if no > 1 else None,
                "next_no": no + 1,
                "image_urls": [f"https://image-comic.pstatic.net/webtoon/{title_id}/{no}/01.jpg"],
                "referer": f"https://comic.naver.com/webtoon/detail?titleId={title_id}&no={no}",
            }

        async def fake_fetch_image(url: str, referer: str = ""):
            return raw_strip, "image/jpeg"

        async def fake_recognize_panel(panel_path, provider):
            return [OCRLine(bbox=(75, 110, 290, 165), text="안녕!", score=0.98)]

        async def fake_translate_bubbles(items, **kwargs):
            return TranslationResult(
                translations={str(x["id"]): "Hi!" for x in items},
                provider="mock",
            )

        app.state.naver.get_episode_detail = fake_episode_detail
        app.state.naver.fetch_image_bytes = fake_fetch_image
        app.state.ocr_router.recognize_panel = fake_recognize_panel
        app.state.translator_router.translate_bubbles = fake_translate_bubbles
        return app, calls

    def _wait_cached(app, title_id: int, no: int, timeout: float = 5.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if app.state.worker.translation_file(title_id, no).is_file():
                return True
            time.sleep(0.05)
        return False

    # 1. prefetch_count=1: Ep 1 -> prefetches Ep 2; cached Ep 2 -> prefetches Ep 3; cached Ep 3 -> prefetches Ep 4
    app1, _ = _build_app(1, "pf1")
    with TestClient(app1) as client:
        client.get("/api/episodes/183559/1")
        assert _wait_cached(app1, 183559, 1)
        assert _wait_cached(app1, 183559, 2)
        time.sleep(0.25)
        assert not app1.state.worker.translation_file(183559, 3).is_file()

        res2 = client.get("/api/episodes/183559/2").json()
        assert res2["status"] == "ready"
        assert _wait_cached(app1, 183559, 3)
        time.sleep(0.25)
        assert not app1.state.worker.translation_file(183559, 4).is_file()

        res3 = client.get("/api/episodes/183559/3").json()
        assert res3["status"] == "ready"
        assert _wait_cached(app1, 183559, 4)

    # 2. prefetch_count=2: Ep 10 -> chains Ep 11 -> Ep 12 (not Ep 13); cached Ep 11 -> skips cached Ep 12 -> prefetches Ep 13
    app2, _ = _build_app(2, "pf2")
    with TestClient(app2) as client:
        client.get("/api/episodes/183559/10")
        assert _wait_cached(app2, 183559, 10)
        assert _wait_cached(app2, 183559, 11)
        assert _wait_cached(app2, 183559, 12)
        time.sleep(0.25)
        assert not app2.state.worker.translation_file(183559, 13).is_file()

        res11 = client.get("/api/episodes/183559/11").json()
        assert res11["status"] == "ready"
        assert _wait_cached(app2, 183559, 13)

    # 3. Background prefetch error guard: failed Ep 21 is not endlessly retried on cached Ep 20 reads, but retry=1 retries it
    fail_nos = {21}
    app3, calls3 = _build_app(1, "pf_err", fail_nos=fail_nos)
    with TestClient(app3) as client:
        client.get("/api/episodes/183559/20")
        assert _wait_cached(app3, 183559, 20)
        deadline = time.time() + 5.0
        while time.time() < deadline:
            st = app3.state.worker.get_job_status(183559, 21)
            if st and st.get("state") == "error":
                break
            time.sleep(0.05)
        assert calls3.count(21) == 1

        res20 = client.get("/api/episodes/183559/20").json()
        assert res20["status"] == "ready"
        time.sleep(0.25)
        assert calls3.count(21) == 1

        # Explicit user retry still works once unlocked
        fail_nos.clear()
        client.get("/api/episodes/183559/21?retry=1")
        assert _wait_cached(app3, 183559, 21)
        assert calls3.count(21) == 2


