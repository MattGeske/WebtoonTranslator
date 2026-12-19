from __future__ import annotations

import asyncio
import base64
import gc
import logging
import os
import threading
from pathlib import Path
from typing import Any, Optional

import httpx
import numpy as np
from PIL import Image

from app.config import Settings
from app.db import Database
from app.services.image_pipeline import OCRLine

logger = logging.getLogger(__name__)


class RapidOCRBackend:
    """
    Lightweight local Korean OCR via RapidOCR + ONNX Runtime CPU.

    Tuned for CPU-only hosts:
    - Global.use_cls=False prevents Chinese direction classifier from mis-flipping Hangul.
    - Rec uses PP-OCRv5 Korean mobile (with PP-OCRv4 fallback) + PP-OCRv4 mobile Det.
    - Supports unload() to free ~250-350 MB RAM before spawning Chromium for Naver login.
    """

    def __init__(self, models_dir: Path) -> None:
        self.models_dir = Path(models_dir)
        self.models_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._engine: Any = None

    def _build_engine(self) -> Any:
        from rapidocr import RapidOCR

        try:
            from rapidocr import EngineType, LangRec, ModelType, OCRVersion
        except ImportError:
            from rapidocr.utils.typings import EngineType, LangRec, ModelType, OCRVersion

        base_params = {
            "Global.use_cls": False,
            "Global.log_level": "warning",
            "Global.model_root_dir": str(self.models_dir),
            "Global.max_side_len": 1800,
            "Det.engine_type": EngineType.ONNXRUNTIME,
            "Det.ocr_version": OCRVersion.PPOCRV4,
            "Det.model_type": ModelType.MOBILE,
            "Det.limit_type": "max",
            "Det.limit_side_len": 960,
            "Rec.engine_type": EngineType.ONNXRUNTIME,
            "Rec.lang_type": LangRec.KOREAN,
            "Rec.model_type": ModelType.MOBILE,
            "EngineConfig.onnxruntime.intra_op_num_threads": 2,
            "EngineConfig.onnxruntime.inter_op_num_threads": 1,
            "EngineConfig.onnxruntime.enable_cpu_mem_arena": False,
        }

        try:
            params = {**base_params, "Rec.ocr_version": OCRVersion.PPOCRV5}
            return RapidOCR(params=params)
        except Exception as exc:
            logger.warning("PP-OCRv5 Korean init failed (%s); falling back to PP-OCRv4.", exc)
            params = {**base_params, "Rec.ocr_version": OCRVersion.PPOCRV4}
            return RapidOCR(params=params)

    def _get_engine(self) -> Any:
        with self._lock:
            if self._engine is None:
                self._engine = self._build_engine()
            return self._engine

    def unload(self) -> None:
        with self._lock:
            if self._engine is not None:
                self._engine = None
                gc.collect()

    def recognize_image(self, image_path: Path) -> list[OCRLine]:
        with Image.open(image_path) as im:
            rgb = np.asarray(im.convert("RGB"))
        # Skip solid-color transition spacer panels instantly
        if float(np.std(rgb[::4, ::4])) < 3.5:
            return []

        engine = self._get_engine()
        # RapidOCR/OpenCV expects BGR ndarray
        bgr = rgb[:, :, ::-1].copy()

        with self._lock:
            result = engine(bgr)

        if result is None or result.boxes is None or len(result.boxes) == 0:
            return []

        boxes = result.boxes
        txts = result.txts or ()
        scores = result.scores or ()

        lines: list[OCRLine] = []
        for idx, poly in enumerate(boxes):
            text = str(txts[idx]).strip() if idx < len(txts) else ""
            if not text:
                continue
            score = float(scores[idx]) if idx < len(scores) else 0.9
            xs = [float(pt[0]) for pt in poly]
            ys = [float(pt[1]) for pt in poly]
            bbox = (int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys)))
            lines.append(OCRLine(bbox=bbox, text=text, score=score))
        return lines


class GoogleVisionOCRBackend:
    """Google Cloud Vision DOCUMENT_TEXT_DETECTION backend (REST API key or Service Account)."""

    REST_ENDPOINT = "https://vision.googleapis.com/v1/images:annotate"

    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db

    def _api_key(self) -> str:
        return (
            self.db.get_setting("google_vision_api_key") or self.settings.google_vision_api_key or ""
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

    @staticmethod
    def _extract_paragraphs(full_text_annotation: dict[str, Any]) -> list[OCRLine]:
        lines: list[OCRLine] = []
        for page in full_text_annotation.get("pages") or []:
            for block in page.get("blocks") or []:
                for para in block.get("paragraphs") or []:
                    words_text: list[str] = []
                    for word in para.get("words") or []:
                        buf: list[str] = []
                        trailing_space = False
                        for sym in word.get("symbols") or []:
                            buf.append(sym.get("text") or "")
                            brk = (sym.get("property") or {}).get("detectedBreak") or {}
                            btype = brk.get("type") or ""
                            if btype in ("SPACE", "SURE_SPACE", "EOL_SURE_SPACE", "LINE_BREAK"):
                                trailing_space = True
                        w_str = "".join(buf)
                        if w_str:
                            words_text.append(w_str + (" " if trailing_space else ""))
                    text = "".join(words_text).strip()
                    if not text:
                        continue
                    verts = (para.get("boundingBox") or {}).get("vertices") or []
                    if not verts:
                        continue
                    xs = [int(v.get("x", 0)) for v in verts]
                    ys = [int(v.get("y", 0)) for v in verts]
                    bbox = (max(0, min(xs)), max(0, min(ys)), max(0, max(xs)), max(0, max(ys)))
                    conf = float(para.get("confidence", 0.95) or 0.95)
                    lines.append(OCRLine(bbox=bbox, text=text, score=conf))
        return lines

    async def recognize_image(self, image_path: Path) -> list[OCRLine]:
        with Image.open(image_path) as im:
            arr = np.asarray(im.convert("RGB"))
        if float(np.std(arr[::4, ::4])) < 3.5:
            return []

        img_bytes = Path(image_path).read_bytes()
        api_key = self._api_key()

        if api_key:
            payload = {
                "requests": [
                    {
                        "image": {"content": base64.b64encode(img_bytes).decode("ascii")},
                        "features": [{"type": "DOCUMENT_TEXT_DETECTION"}],
                        "imageContext": {"languageHints": ["ko", "en"]},
                    }
                ]
            }
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(
                    self.REST_ENDPOINT,
                    params={"key": api_key},
                    json=payload,
                )
            resp.raise_for_status()
            body = resp.json()
            responses = body.get("responses") or []
            if not responses:
                return []
            first = responses[0]
            if first.get("error"):
                raise RuntimeError(first["error"].get("message") or "Google Vision API error")
            self.db.increment_usage("google_vision", units=1)
            annotation = first.get("fullTextAnnotation") or {}
            return self._extract_paragraphs(annotation)

        if self._has_service_account():
            def _call_sdk() -> dict[str, Any]:
                from google.cloud import vision
                from google.protobuf.json_format import MessageToDict

                cred_path = (
                    self.db.get_setting("google_application_credentials")
                    or self.settings.google_application_credentials
                    or os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "")
                ).strip()
                client = (
                    vision.ImageAnnotatorClient.from_service_account_json(cred_path)
                    if cred_path
                    else vision.ImageAnnotatorClient()
                )
                image = vision.Image(content=img_bytes)
                ctx = vision.ImageContext(language_hints=["ko", "en"])
                res = client.document_text_detection(image=image, image_context=ctx)
                if res.error and res.error.message:
                    raise RuntimeError(res.error.message)
                return MessageToDict(res.full_text_annotation._pb) if res.full_text_annotation else {}

            annotation = await asyncio.to_thread(_call_sdk)
            self.db.increment_usage("google_vision", units=1)
            return self._extract_paragraphs(annotation)

        raise RuntimeError("Google Cloud Vision credentials are not configured.")


class OCRRouter:
    """Routes OCR calls across RapidOCR, Google Vision, or monthly-capped Hybrid mode."""

    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db
        self.rapidocr = RapidOCRBackend(settings.models_dir)
        self.vision = GoogleVisionOCRBackend(settings, db)

    def configured_provider(self) -> str:
        val = (self.db.get_setting("ocr_provider") or self.settings.ocr_provider or "rapidocr").strip().lower()
        return val if val in {"rapidocr", "google_vision", "hybrid"} else "rapidocr"

    def vision_monthly_cap(self) -> int:
        raw = self.db.get_setting("vision_monthly_cap")
        if raw is not None:
            try:
                return max(0, int(raw))
            except ValueError:
                pass
        return self.settings.vision_monthly_cap

    def resolve_provider(self, force_provider: Optional[str] = None) -> str:
        if force_provider:
            fp = force_provider.strip().lower()
            if fp == "google_vision":
                if not self.vision.is_configured():
                    raise RuntimeError("Google Cloud Vision API key or service account is not configured.")
                return "google_vision"
            if fp == "rapidocr":
                return "rapidocr"

        mode = self.configured_provider()
        if mode == "rapidocr":
            return "rapidocr"

        if not self.vision.is_configured():
            return "rapidocr"

        if mode == "hybrid":
            usage = self.db.get_monthly_usage()
            used_units = usage.get("google_vision", {}).get("units", 0)
            if used_units >= self.vision_monthly_cap():
                return "rapidocr"
            return "google_vision"

        return "google_vision"

    @staticmethod
    def target_slice_height(provider: str) -> int:
        return 3800 if provider == "google_vision" else 1800

    async def recognize_panel(self, image_path: Path, provider: str) -> list[OCRLine]:
        if provider == "google_vision":
            return await self.vision.recognize_image(image_path)
        return await asyncio.to_thread(self.rapidocr.recognize_image, image_path)

    def unload_local(self) -> None:
        self.rapidocr.unload()
