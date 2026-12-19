from __future__ import annotations

from pathlib import Path
import pytest
from PIL import Image, ImageDraw, ImageFont

from app.config import Settings
from app.crypto import SecretBox
from app.db import Database
from app.services.ocr import OCRRouter, RapidOCRBackend
from app.services.translator import GeminiTranslator, TranslatorRouter


def _find_korean_font() -> Path | None:
    candidates = [
        Path("/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf"),
        Path("/usr/share/fonts/truetype/nanum/NanumGothic.ttf"),
    ]
    for c in candidates:
        if c.is_file():
            return c
    for p in Path("/usr/share/fonts").rglob("*.ttf") if Path("/usr/share/fonts").exists() else []:
        if "nanum" in p.name.lower() or "noto" in p.name.lower():
            return p
    return None


def test_ocr_router_hybrid_monthly_cap(tmp_path):
    cfg = Settings(
        data_dir=tmp_path,
        ocr_provider="hybrid",
        google_vision_api_key="dummy-vision-key",
        vision_monthly_cap=5,
    )
    db = Database(cfg.db_path, SecretBox(cfg.secret_key_path))
    router = OCRRouter(cfg, db)

    assert router.resolve_provider() == "google_vision"
    assert router.target_slice_height("google_vision") == 3800

    db.increment_usage("google_vision", units=5)
    assert router.resolve_provider() == "rapidocr"
    assert router.target_slice_height("rapidocr") == 1800


def test_gemini_json_parsing_and_noop_fallback(tmp_path):
    assert GeminiTranslator._parse_json_payload(
        '```json\n{"translations": [{"id": "b0", "en": "Hello!"}]}\n```'
    ) == {"b0": "Hello!"}
    assert GeminiTranslator._parse_json_payload(
        '[{"id": "b0", "translation": "Hi!"}]'
    ) == {"b0": "Hi!"}
    assert GeminiTranslator._parse_json_payload(
        '{"translations": {"b0": "Hey!", "b1": "Wait!"}}'
    ) == {"b0": "Hey!", "b1": "Wait!"}
    assert GeminiTranslator._parse_json_payload(
        '{"b0": "Go!"}'
    ) == {"b0": "Go!"}

    cfg = Settings(data_dir=tmp_path)
    db = Database(cfg.db_path, SecretBox(cfg.secret_key_path))
    tr = TranslatorRouter(cfg, db)
    assert tr.is_any_configured() is False


@pytest.mark.anyio
async def test_translator_router_noop_when_unconfigured_and_test_connection(tmp_path):
    cfg = Settings(data_dir=tmp_path)
    db = Database(cfg.db_path, SecretBox(cfg.secret_key_path))
    tr = TranslatorRouter(cfg, db)
    res = await tr.translate_bubbles([{"id": "b0", "ko": "안녕하세요"}])
    assert res.needs_api_key is True
    assert res.provider == "none"

    test_res = await tr.test_connection()
    assert test_res["ok"] is False
    assert "No Gemini" in test_res["error"]


@pytest.mark.anyio
async def test_gemini_error_is_surfaced(tmp_path, monkeypatch):
    cfg = Settings(data_dir=tmp_path, gemini_api_key="bad-key")
    db = Database(cfg.db_path, SecretBox(cfg.secret_key_path))
    tr = TranslatorRouter(cfg, db)

    class BrokenModels:
        def generate_content(self, **kwargs):
            raise RuntimeError("API_KEY_INVALID")

    class BrokenClient:
        def __init__(self, api_key=None):
            self.models = BrokenModels()

    import google.genai as genai_mod

    monkeypatch.setattr(genai_mod, "Client", BrokenClient)
    res = await tr.translate_bubbles([{"id": "b0", "ko": "안녕"}])
    assert res.error is not None
    assert "API_KEY_INVALID" in res.error


@pytest.mark.anyio
async def test_gemini_default_model_and_thinking_config(tmp_path, monkeypatch):
    cfg = Settings(data_dir=tmp_path, gemini_api_key="test-key")
    db = Database(cfg.db_path, SecretBox(cfg.secret_key_path))
    translator = GeminiTranslator(cfg, db)

    assert cfg.gemini_model == "gemini-3.5-flash-lite"
    assert translator._model() == "gemini-3.5-flash-lite"

    captured_configs = []

    class DummyResp:
        text = '{"translations": [{"id": "b0", "en": "Hi"}]}'
        usage_metadata = None

    class FakeModels:
        def generate_content(self, **kwargs):
            captured_configs.append((kwargs["model"], kwargs["config"]))
            return DummyResp()

    class FakeClient:
        def __init__(self, api_key=None):
            self.models = FakeModels()

    import google.genai as genai_mod
    from google.genai import types

    monkeypatch.setattr(genai_mod, "Client", FakeClient)

    for model_name in (
        "gemini-3.5-flash-lite",
        "gemini-4-hydrogen",
        "models/gemini-4-neon",
        "gemini-3.8-flash",
        "gemini-2.5-flash-lite",
    ):
        db.set_setting("gemini_model", model_name)
        res = await translator.translate_bubbles([{"id": "b0", "ko": "안녕"}])
        assert res.error is None
        assert res.translations == {"b0": "Hi"}

    by_model = {m: c for m, c in captured_configs}

    tc_35_lite = by_model["gemini-3.5-flash-lite"].thinking_config
    assert tc_35_lite.thinking_level == types.ThinkingLevel.MINIMAL
    assert tc_35_lite.thinking_budget is None

    tc_4_h = by_model["gemini-4-hydrogen"].thinking_config
    assert tc_4_h.thinking_level == types.ThinkingLevel.LOW
    assert tc_4_h.thinking_budget is None

    tc_4_n = by_model["models/gemini-4-neon"].thinking_config
    assert tc_4_n.thinking_level == types.ThinkingLevel.LOW

    tc_38 = by_model["gemini-3.8-flash"].thinking_config
    assert tc_38.thinking_level == types.ThinkingLevel.LOW

    tc_25 = by_model["gemini-2.5-flash-lite"].thinking_config
    assert tc_25.thinking_budget == 0
    assert tc_25.thinking_level is None


def test_rapidocr_skips_blank_panel_without_loading_engine(tmp_path):
    blank = Image.new("RGB", (690, 1800), (255, 255, 255))
    blank_path = tmp_path / "blank.jpg"
    blank.save(blank_path, format="JPEG")

    backend = RapidOCRBackend(tmp_path / "models")
    lines = backend.recognize_image(blank_path)
    assert lines == []
    assert backend._engine is None


def test_rapidocr_korean_recognition_real(tmp_path):
    font_path = _find_korean_font()
    if font_path is None:
        pytest.skip("Korean font (fonts-nanum) not installed outside Docker container.")

    img = Image.new("RGB", (640, 260), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    font = ImageFont.truetype(str(font_path), 40)
    draw.text((48, 55), "안녕하세요", fill=(15, 15, 15), font=font)
    draw.text((48, 135), "반갑습니다", fill=(15, 15, 15), font=font)

    img_path = tmp_path / "korean_bubble.jpg"
    img.save(img_path, format="JPEG", quality=95)

    backend = RapidOCRBackend(tmp_path / "models")
    lines = backend.recognize_image(img_path)
    combined = " ".join(ln.text for ln in lines)

    assert len(lines) >= 2
    assert "안녕" in combined
    assert "반갑" in combined

    backend.unload()
    assert backend._engine is None


def test_database_text_translations_cache(tmp_path):
    cfg = Settings(data_dir=tmp_path)
    db = Database(cfg.db_path, SecretBox(cfg.secret_key_path))

    assert db.get_text_translations([]) == {}
    db.save_text_translations({"": "ignored", "신의 탑": ""})
    assert db.get_text_translations(["신의 탑"]) == {}

    db.save_text_translations(
        {"신의 탑": "Tower of God", "이현민": "Lee Hyun-min"},
        provider="gemini:gemini-3.5-flash-lite",
    )
    got = db.get_text_translations(["신의 탑", "이현민", "없는제목"])
    assert got == {"신의 탑": "Tower of God", "이현민": "Lee Hyun-min"}

    db.save_text_translations({"신의 탑": "Tower of God (Naver)"}, provider="cache-update")
    assert db.get_text_translations(["신의 탑"])["신의 탑"] == "Tower of God (Naver)"


@pytest.mark.anyio
async def test_translator_router_ui_texts_and_search_query_cache(tmp_path, monkeypatch):
    import json
    from app.services.translator import (
        SEARCH_TO_KO_SYSTEM_PROMPT,
        UI_TRANSLATION_SYSTEM_PROMPT,
    )

    cfg = Settings(data_dir=tmp_path, gemini_api_key="test-key")
    db = Database(cfg.db_path, SecretBox(cfg.secret_key_path))
    tr = TranslatorRouter(cfg, db)

    calls = []

    class FakeModels:
        def generate_content(self, **kwargs):
            payload = json.loads(kwargs["contents"])
            cfg_obj = kwargs["config"]
            calls.append((payload["bubbles"], cfg_obj.system_instruction))
            if cfg_obj.system_instruction == SEARCH_TO_KO_SYSTEM_PROMPT:
                out = [{"id": b["id"], "en": "신의 탑"} for b in payload["bubbles"]]
            else:
                mapping = {"신의 탑": "Tower of God", "이현민": "Lee Hyun-min"}
                out = [{"id": b["id"], "en": mapping.get(b["ko"], "Translated")} for b in payload["bubbles"]]

            class Resp:
                text = json.dumps({"translations": out}, ensure_ascii=False)
                usage_metadata = None

            return Resp()

    class FakeClient:
        def __init__(self, api_key=None):
            self.models = FakeModels()

    import google.genai as genai_mod

    monkeypatch.setattr(genai_mod, "Client", FakeClient)

    res1 = await tr.translate_ui_texts(["SIU", "신의 탑", "신의 탑", "이현민", ""])
    assert res1["translations"] == {
        "SIU": "SIU",
        "신의 탑": "Tower of God",
        "이현민": "Lee Hyun-min",
    }
    assert res1["translated_count"] == 2
    assert res1["cached_count"] == 0
    assert len(calls) == 1
    assert [b["ko"] for b in calls[0][0]] == ["신의 탑", "이현민"]
    assert calls[0][1] == UI_TRANSLATION_SYSTEM_PROMPT

    res2 = await tr.translate_ui_texts(["신의 탑", "이현민"])
    assert res2["provider"] == "cache"
    assert res2["cached_count"] == 2
    assert res2["translated_count"] == 0
    assert len(calls) == 1

    assert await tr.translate_query_to_korean("신의 탑") is None
    assert len(calls) == 1

    ko_q = await tr.translate_query_to_korean("Tower of God")
    assert ko_q == "신의 탑"
    assert len(calls) == 2
    assert calls[1][1] == SEARCH_TO_KO_SYSTEM_PROMPT

    ko_q_cached = await tr.translate_query_to_korean("tower of god")
    assert ko_q_cached == "신의 탑"
    assert len(calls) == 2
