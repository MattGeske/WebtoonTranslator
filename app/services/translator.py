from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import httpx
from pydantic import BaseModel

from app.config import Settings
from app.db import Database

logger = logging.getLogger(__name__)

HANGUL_RE = re.compile(r"[\uAC00-\uD7A3\u1100-\u11FF\u3130-\u318F]")

UI_TRANSLATION_SYSTEM_PROMPT = (
    "You translate Korean Naver Webtoon metadata (series titles, author pen names, synopses, and episode titles) "
    "into concise, natural English. Use established English webtoon titles when well-known (e.g., 신의 탑 -> Tower of God), "
    "romanize Korean author names rather than translating them word-for-word, keep already-English text and numbers unchanged, "
    "and return valid JSON matching the schema with an English translation for every input id."
)

SEARCH_TO_KO_SYSTEM_PROMPT = (
    "You translate an English webtoon title, author name, genre, or search phrase into the concise Korean title or "
    "keyword used to search Naver Webtoon (for example, 'Tower of God' -> '신의 탑', 'action' -> '액션'). "
    "Return valid JSON matching the schema with the Korean search term in the output field for every input id."
)


def contains_korean(text: str) -> bool:
    return bool(HANGUL_RE.search(text or ""))


@dataclass
class TranslationResult:
    translations: dict[str, str]
    provider: str
    needs_api_key: bool = False
    error: Optional[str] = None


class BubbleTranslationItem(BaseModel):
    id: str
    en: str


class BubbleTranslationBatch(BaseModel):
    translations: list[BubbleTranslationItem]


class GeminiTranslator:
    """Batch dialogue translator powered by Google Gemini (default: gemini-3.5-flash-lite)."""

    CHUNK_SIZE = 80

    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db

    def _api_key(self) -> str:
        return (self.db.get_setting("gemini_api_key") or self.settings.gemini_api_key or "").strip()

    def _model(self) -> str:
        return (
            self.db.get_setting("gemini_model") or self.settings.gemini_model or "gemini-3.5-flash-lite"
        ).strip()

    def is_configured(self) -> bool:
        return bool(self._api_key())

    @staticmethod
    def _build_thinking_config(model: str, types_mod: Any) -> Any:
        if not hasattr(types_mod, "ThinkingConfig"):
            return None
        m = (model or "").strip().lower()
        if m.startswith("models/"):
            m = m[len("models/") :]
        fields = getattr(types_mod.ThinkingConfig, "model_fields", {}) or {}
        supports_level = "thinking_level" in fields
        if m.startswith("gemini-4"):
            return types_mod.ThinkingConfig(thinking_level="low") if supports_level else None
        if m.startswith("gemini-3"):
            if not supports_level:
                return None
            level = "minimal" if "flash-lite" in m else "low"
            return types_mod.ThinkingConfig(thinking_level=level)
        if "2.5" in m:
            return types_mod.ThinkingConfig(thinking_budget=0)
        return None

    @staticmethod
    def _parse_json_payload(raw_text: str) -> dict[str, str]:
        cleaned = (raw_text or "").strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
            cleaned = re.sub(r"\s*```$", "", cleaned)

        data = json.loads(cleaned)
        if isinstance(data, dict) and "translations" in data:
            inner = data["translations"]
            if isinstance(inner, dict):
                return {
                    str(k): str(v).strip()
                    for k, v in inner.items()
                    if isinstance(v, (str, int, float)) and str(v).strip()
                }
            items = inner
        elif isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            return {
                str(k): str(v).strip()
                for k, v in data.items()
                if isinstance(v, (str, int, float)) and str(v).strip()
            }
        else:
            return {}

        if not isinstance(items, list):
            return {}

        out: dict[str, str] = {}
        for item in items:
            if isinstance(item, dict) and "id" in item:
                val = (
                    item.get("en")
                    or item.get("english")
                    or item.get("translation")
                    or item.get("text")
                    or ""
                )
                out[str(item["id"])] = str(val).strip()
        return out

    async def translate_bubbles(
        self,
        items: list[dict[str, str]],
        *,
        series_title_ko: str = "",
        series_title_en: str = "",
        glossary: Optional[dict[str, str]] = None,
        system_instruction: Optional[str] = None,
    ) -> TranslationResult:
        api_key = self._api_key()
        if not api_key:
            return TranslationResult(translations={}, provider="none", needs_api_key=True)
        if not items:
            return TranslationResult(translations={}, provider=f"gemini:{self._model()}")

        model = self._model()
        sys_instruction = system_instruction or (
            "You translate Korean webtoon speech bubbles, narration boxes, and sound effects into "
            "natural, concise English comic dialogue. Keep translations tight so they fit speech bubbles. "
            "Maintain consistent character names, pronouns, and terminology across all lines in the episode. "
            "Always follow the provided glossary mappings exactly when those Korean terms appear. "
            "Return valid JSON matching the schema with an English translation for every input id."
        )

        merged: dict[str, str] = {}
        errors: list[str] = []

        for start in range(0, len(items), self.CHUNK_SIZE):
            chunk = items[start : start + self.CHUNK_SIZE]
            user_prompt = json.dumps(
                {
                    "series_ko": series_title_ko,
                    "series_en": series_title_en,
                    "glossary": glossary or {},
                    "bubbles": chunk,
                },
                ensure_ascii=False,
            )

            def _call() -> tuple[str, int, int]:
                from google import genai
                from google.genai import types

                client = genai.Client(api_key=api_key)
                cfg_kwargs: dict[str, Any] = {
                    "system_instruction": sys_instruction,
                    "response_mime_type": "application/json",
                    "response_schema": BubbleTranslationBatch,
                    "temperature": 0.2,
                }
                thinking_cfg = self._build_thinking_config(model, types)
                if thinking_cfg is not None:
                    cfg_kwargs["thinking_config"] = thinking_cfg

                resp = client.models.generate_content(
                    model=model,
                    contents=user_prompt,
                    config=types.GenerateContentConfig(**cfg_kwargs),
                )
                usage = getattr(resp, "usage_metadata", None)
                in_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
                out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
                return resp.text or "{}", in_tok, out_tok

            try:
                raw_text, in_tok, out_tok = await asyncio.to_thread(_call)
            except Exception as exc:
                logger.warning("Gemini API call failed: %s", exc)
                errors.append(str(exc))
                continue

            chars = sum(len(x.get("ko", "")) for x in chunk)
            self.db.increment_usage(
                "gemini",
                units=1,
                chars=chars,
                input_tokens=in_tok,
                output_tokens=out_tok,
            )

            try:
                parsed = self._parse_json_payload(raw_text)
                if not parsed and any((x.get("ko") or "").strip() for x in chunk):
                    errors.append("Gemini returned empty translation list.")
                merged.update(parsed)
            except Exception as exc:
                logger.warning("Failed parsing Gemini JSON output: %s | raw=%s", exc, raw_text[:200])
                errors.append(f"Invalid Gemini JSON response: {exc}")

        err_msg = "; ".join(errors) if errors else None
        return TranslationResult(
            translations=merged,
            provider=f"gemini:{model}",
            error=err_msg,
        )


class GoogleCloudTranslator:
    """Google Cloud Translation v2 backend (REST API key or Service Account)."""

    REST_ENDPOINT = "https://translation.googleapis.com/language/translate/v2"
    CHUNK_SIZE = 100

    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db

    def _api_key(self) -> str:
        return (
            self.db.get_setting("google_translate_api_key")
            or self.settings.google_translate_api_key
            or ""
        ).strip()

    def _has_service_account(self) -> bool:
        cred_path = (
            self.db.get_setting("google_application_credentials")
            or self.settings.google_application_credentials
            or os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "")
        ).strip()
        return bool(cred_path and Path(cred_path).is_file())

    def is_configured(self) -> bool:
        return bool(self._api_key() or self._has_service_account())

    async def translate_bubbles(
        self,
        items: list[dict[str, str]],
        *,
        series_title_ko: str = "",
        series_title_en: str = "",
        glossary: Optional[dict[str, str]] = None,
        source_lang: str = "ko",
        target_lang: str = "en",
    ) -> TranslationResult:
        if not self.is_configured():
            return TranslationResult(translations={}, provider="none", needs_api_key=True)
        if not items:
            return TranslationResult(translations={}, provider="google_translate")

        api_key = self._api_key()
        merged: dict[str, str] = {}
        errors: list[str] = []

        for start in range(0, len(items), self.CHUNK_SIZE):
            chunk = items[start : start + self.CHUNK_SIZE]
            texts = [x.get("ko", "") for x in chunk]
            total_chars = sum(len(t) for t in texts)

            try:
                if api_key:
                    async with httpx.AsyncClient(timeout=30.0) as client:
                        resp = await client.post(
                            self.REST_ENDPOINT,
                            params={"key": api_key},
                            json={
                                "q": texts,
                                "source": source_lang,
                                "target": target_lang,
                                "format": "text",
                            },
                        )
                    resp.raise_for_status()
                    body = resp.json()
                    translated_list = [
                        html.unescape(str(t.get("translatedText") or ""))
                        for t in (body.get("data") or {}).get("translations") or []
                    ]
                else:
                    def _call_sdk() -> list[str]:
                        from google.cloud import translate_v2 as translate

                        cred_path = (
                            self.db.get_setting("google_application_credentials")
                            or self.settings.google_application_credentials
                            or os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "")
                        ).strip()
                        client = (
                            translate.Client.from_service_account_json(cred_path)
                            if cred_path
                            else translate.Client()
                        )
                        res = client.translate(
                            texts,
                            source_language=source_lang,
                            target_language=target_lang,
                            format_="text",
                        )
                        return [html.unescape(str(r.get("translatedText") or "")) for r in res]

                    translated_list = await asyncio.to_thread(_call_sdk)

                self.db.increment_usage("google_translate", units=1, chars=total_chars)
                for item, en_text in zip(chunk, translated_list):
                    merged[str(item["id"])] = en_text.strip()
            except Exception as exc:
                logger.warning("Google Cloud Translate call failed: %s", exc)
                errors.append(str(exc))

        return TranslationResult(
            translations=merged,
            provider="google_translate",
            error="; ".join(errors) if errors else None,
        )


class TranslatorRouter:
    """Routes translation batches to Gemini or Google Cloud Translate with graceful fallback."""

    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db
        self.gemini = GeminiTranslator(settings, db)
        self.google_translate = GoogleCloudTranslator(settings, db)

    def configured_provider(self) -> str:
        val = (
            self.db.get_setting("translator_provider")
            or self.settings.translator_provider
            or "gemini"
        ).strip().lower()
        return val if val in {"gemini", "google_translate"} else "gemini"

    def is_any_configured(self) -> bool:
        return self.gemini.is_configured() or self.google_translate.is_configured()

    async def translate_bubbles(
        self,
        items: list[dict[str, str]],
        *,
        series_title_ko: str = "",
        series_title_en: str = "",
        glossary: Optional[dict[str, str]] = None,
    ) -> TranslationResult:
        pref = self.configured_provider()
        if pref == "gemini":
            if self.gemini.is_configured():
                return await self.gemini.translate_bubbles(
                    items,
                    series_title_ko=series_title_ko,
                    series_title_en=series_title_en,
                    glossary=glossary,
                )
            if self.google_translate.is_configured():
                return await self.google_translate.translate_bubbles(
                    items,
                    series_title_ko=series_title_ko,
                    series_title_en=series_title_en,
                    glossary=glossary,
                )
        else:
            if self.google_translate.is_configured():
                return await self.google_translate.translate_bubbles(
                    items,
                    series_title_ko=series_title_ko,
                    series_title_en=series_title_en,
                    glossary=glossary,
                )
            if self.gemini.is_configured():
                return await self.gemini.translate_bubbles(
                    items,
                    series_title_ko=series_title_ko,
                    series_title_en=series_title_en,
                    glossary=glossary,
                )

        return TranslationResult(
            translations={str(x["id"]): "" for x in items},
            provider="none",
            needs_api_key=True,
        )

    async def translate_texts(self, texts: list[str]) -> list[str]:
        if not texts:
            return []
        items = [{"id": f"t{i}", "ko": t} for i, t in enumerate(texts) if t and t.strip()]
        if not items:
            return texts
        res = await self.translate_bubbles(items)
        out = list(texts)
        for i, orig in enumerate(texts):
            if orig and orig.strip():
                translated = res.translations.get(f"t{i}", "")
                if translated:
                    out[i] = translated
        return out

    async def test_connection(self) -> dict[str, Any]:
        res = await self.translate_bubbles([{"id": "test", "ko": "안녕하세요"}])
        if res.needs_api_key:
            return {
                "ok": False,
                "provider": "none",
                "sample_en": "",
                "error": "No Gemini or Google Cloud Translate API key is configured.",
            }
        if res.error:
            return {
                "ok": False,
                "provider": res.provider,
                "sample_en": "",
                "error": res.error,
            }
        sample = (res.translations.get("test") or "").strip()
        return {
            "ok": bool(sample),
            "provider": res.provider,
            "sample_en": sample,
            "error": None if sample else "Translator returned an empty translation.",
        }

    async def translate_ui_texts(self, texts: list[str]) -> dict[str, Any]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in texts:
            s = (raw or "").strip()
            if s and s not in seen:
                seen.add(s)
                cleaned.append(s)

        non_korean = [t for t in cleaned if not contains_korean(t)]
        korean = [t for t in cleaned if contains_korean(t)]

        cached = self.db.get_text_translations(korean) if korean else {}
        missing = [t for t in korean if t not in cached]

        translations: dict[str, str] = {t: t for t in non_korean}
        translations.update(cached)

        if not missing:
            return {
                "translations": translations,
                "cached_count": len(cached),
                "translated_count": 0,
                "provider": "cache",
                "needs_api_key": False,
                "error": None,
            }

        if not self.is_any_configured():
            return {
                "translations": translations,
                "cached_count": len(cached),
                "translated_count": 0,
                "provider": "none",
                "needs_api_key": True,
                "error": None,
            }

        items = [{"id": f"u{i}", "ko": t} for i, t in enumerate(missing)]
        pref = self.configured_provider()
        if pref == "gemini":
            if self.gemini.is_configured():
                res = await self.gemini.translate_bubbles(
                    items,
                    system_instruction=UI_TRANSLATION_SYSTEM_PROMPT,
                )
            else:
                res = await self.google_translate.translate_bubbles(items)
        else:
            if self.google_translate.is_configured():
                res = await self.google_translate.translate_bubbles(items)
            else:
                res = await self.gemini.translate_bubbles(
                    items,
                    system_instruction=UI_TRANSLATION_SYSTEM_PROMPT,
                )

        new_map: dict[str, str] = {}
        for i, src in enumerate(missing):
            val = (res.translations.get(f"u{i}") or "").strip()
            if val:
                new_map[src] = val

        if new_map:
            self.db.save_text_translations(new_map, provider=res.provider)
            translations.update(new_map)

        return {
            "translations": translations,
            "cached_count": len(cached),
            "translated_count": len(new_map),
            "provider": res.provider,
            "needs_api_key": res.needs_api_key,
            "error": res.error,
        }

    async def translate_query_to_korean(self, query: str) -> Optional[str]:
        q = (query or "").strip()
        if not q or contains_korean(q):
            return None

        cache_key = f"__en2ko__:{q.lower()}"
        cached = self.db.get_text_translations([cache_key])
        if cached.get(cache_key):
            return cached[cache_key]

        if not self.is_any_configured():
            return None

        items = [{"id": "q", "ko": q}]
        pref = self.configured_provider()
        if pref == "gemini":
            if self.gemini.is_configured():
                res = await self.gemini.translate_bubbles(
                    items,
                    system_instruction=SEARCH_TO_KO_SYSTEM_PROMPT,
                )
            else:
                res = await self.google_translate.translate_bubbles(
                    items, source_lang="en", target_lang="ko"
                )
        else:
            if self.google_translate.is_configured():
                res = await self.google_translate.translate_bubbles(
                    items, source_lang="en", target_lang="ko"
                )
            else:
                res = await self.gemini.translate_bubbles(
                    items,
                    system_instruction=SEARCH_TO_KO_SYSTEM_PROMPT,
                )

        ko = (res.translations.get("q") or "").strip()
        if ko and ko.lower() != q.lower():
            self.db.save_text_translations({cache_key: ko}, provider=res.provider)
            return ko
        return None
