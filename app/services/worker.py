from __future__ import annotations

import asyncio
import json
import logging
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from PIL import Image

from app.config import Settings
from app.db import Database, utc_now_iso
from app.services.image_pipeline import cluster_ocr_lines, stitch_and_smart_slice
from app.services.naver_client import NaverClient
from app.services.ocr import OCRRouter
from app.services.translator import TranslatorRouter

logger = logging.getLogger(__name__)


@dataclass
class EpisodeJob:
    title_id: int
    no: int
    force_ocr_provider: Optional[str] = None
    translate_only: bool = False
    force_reprocess: bool = False
    prefetch_remaining: int = 0


class TranslationWorker:
    """
    Single-concurrency async worker queue with bounded resource usage.

    Priority 0 = user-requested episode.
    Priority 1 = background pre-fetched next episode.
    """

    def __init__(
        self,
        settings: Settings,
        db: Database,
        naver: NaverClient,
        ocr_router: OCRRouter,
        translator_router: TranslatorRouter,
    ) -> None:
        self.settings = settings
        self.db = db
        self.naver = naver
        self.ocr_router = ocr_router
        self.translator_router = translator_router

        self._queue: asyncio.PriorityQueue[tuple[int, int, EpisodeJob]] = asyncio.PriorityQueue()
        self._seq = 0
        self._task: Optional[asyncio.Task[None]] = None
        self._active_status: dict[tuple[int, int], dict[str, Any]] = {}
        self._stop_event = asyncio.Event()

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run_loop(), name="translation-worker")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def episode_dir(self, title_id: int, no: int) -> Path:
        return self.settings.cache_dir / str(title_id) / str(no)

    def translation_file(self, title_id: int, no: int) -> Path:
        return self.episode_dir(title_id, no) / "translation.json"

    def load_cached_episode(self, title_id: int, no: int) -> Optional[dict[str, Any]]:
        path = self.translation_file(title_id, no)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        self.db.touch_episode(title_id, no)
        if self.db.get_series(title_id):
            self.db.update_last_read(title_id, no)
        return data

    def get_job_status(self, title_id: int, no: int) -> Optional[dict[str, Any]]:
        return self._active_status.get((title_id, no))

    def enqueue(
        self,
        title_id: int,
        no: int,
        *,
        priority: int = 0,
        force_ocr_provider: Optional[str] = None,
        translate_only: bool = False,
        force_reprocess: bool = False,
        prefetch_remaining: int = 0,
    ) -> dict[str, Any]:
        key = (title_id, no)
        existing = self._active_status.get(key)
        if existing and existing.get("state") in {"queued", "processing"} and not force_reprocess:
            return existing
        if (
            priority > 0
            and existing
            and existing.get("state") == "error"
            and not force_reprocess
        ):
            return existing

        if not force_reprocess and not translate_only and self.translation_file(title_id, no).is_file():
            return {
                "title_id": title_id,
                "no": no,
                "state": "ready",
                "stage": "ready",
                "progress_pct": 100,
                "message": "Cached episode ready.",
            }

        status = {
            "title_id": title_id,
            "no": no,
            "state": "queued",
            "stage": "queued",
            "progress_pct": 0,
            "current_panel": 0,
            "total_panels": 0,
            "message": "Queued for translation...",
            "error": None,
        }
        self._active_status[key] = status
        self._seq += 1
        job = EpisodeJob(
            title_id=title_id,
            no=no,
            force_ocr_provider=force_ocr_provider,
            translate_only=translate_only,
            force_reprocess=force_reprocess,
            prefetch_remaining=prefetch_remaining,
        )
        self._queue.put_nowait((priority, self._seq, job))
        return status

    def schedule_prefetch_after(
        self,
        title_id: int,
        episode_data: dict[str, Any],
        remaining: Optional[int] = None,
    ) -> list[int]:
        budget = self._get_prefetch_count() if remaining is None else max(0, remaining)
        if budget <= 0:
            return []

        visited: set[int] = set()
        if episode_data.get("no") is not None:
            try:
                visited.add(int(episode_data["no"]))
            except (TypeError, ValueError):
                pass

        cur: dict[str, Any] = episode_data
        queued: list[int] = []
        while budget > 0:
            raw_next = cur.get("next_no")
            if not raw_next:
                break
            try:
                next_no = int(raw_next)
            except (TypeError, ValueError):
                break
            if next_no in visited:
                break
            visited.add(next_no)

            next_path = self.translation_file(title_id, next_no)
            if next_path.is_file():
                budget -= 1
                if budget <= 0:
                    break
                try:
                    cur = json.loads(next_path.read_text(encoding="utf-8"))
                except Exception:
                    break
                continue

            self.enqueue(
                title_id,
                next_no,
                priority=1,
                prefetch_remaining=budget - 1,
            )
            queued.append(next_no)
            break

        return queued

    def _update_status(self, key: tuple[int, int], **kwargs: Any) -> None:
        st = self._active_status.setdefault(
            key,
            {
                "title_id": key[0],
                "no": key[1],
                "state": "processing",
                "stage": "starting",
                "progress_pct": 0,
                "current_panel": 0,
                "total_panels": 0,
                "message": "",
                "error": None,
            },
        )
        st.update(kwargs)

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                priority, _seq, job = await self._queue.get()
            except asyncio.CancelledError:
                break
            try:
                await self._process_job(job, priority=priority)
            except Exception as exc:
                logger.exception("Unhandled worker error for %s/%s: %s", job.title_id, job.no, exc)
                self._update_status(
                    (job.title_id, job.no),
                    state="error",
                    stage="error",
                    error=str(exc),
                    message=str(exc),
                )
                self.db.upsert_episode(
                    job.title_id,
                    job.no,
                    status="error",
                    error_message=str(exc),
                )
            finally:
                self._queue.task_done()

    async def _retranslate_existing(self, job: EpisodeJob) -> bool:
        t_path = self.translation_file(job.title_id, job.no)
        if not t_path.is_file():
            return False

        key = (job.title_id, job.no)
        self._update_status(
            key,
            state="processing",
            stage="translating",
            progress_pct=70,
            message="Re-translating cached text bubbles with updated glossary...",
        )

        payload = json.loads(t_path.read_text(encoding="utf-8"))
        series_row = self.db.get_series(job.title_id) or {}
        glossary = self.db.get_glossary(job.title_id)

        bubble_items: list[dict[str, str]] = []
        sub_ko = str(payload.get("subtitle_ko") or "")
        if sub_ko:
            bubble_items.append({"id": "__subtitle__", "ko": sub_ko})

        for panel in payload.get("panels") or []:
            for b in panel.get("bubbles") or []:
                if b.get("text_ko"):
                    bubble_items.append({"id": str(b["id"]), "ko": str(b["text_ko"])})

        res = await self.translator_router.translate_bubbles(
            bubble_items,
            series_title_ko=str(series_row.get("title_ko") or ""),
            series_title_en=str(series_row.get("title_en") or ""),
            glossary=glossary,
        )

        if "__subtitle__" in res.translations and res.translations["__subtitle__"]:
            payload["subtitle_en"] = res.translations["__subtitle__"]

        for panel in payload.get("panels") or []:
            for b in panel.get("bubbles") or []:
                bid = str(b.get("id"))
                if bid in res.translations:
                    b["text_en"] = res.translations[bid]

        payload["translator_provider"] = res.provider
        payload["needs_api_key"] = res.needs_api_key
        payload["translation_error"] = res.error
        payload["updated_at"] = utc_now_iso()

        tmp_path = t_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp_path.replace(t_path)

        self.db.upsert_episode(
            job.title_id,
            job.no,
            subtitle_ko=payload.get("subtitle_ko"),
            subtitle_en=payload.get("subtitle_en"),
            status="ready",
            ocr_provider=payload.get("ocr_provider"),
            translator_provider=res.provider,
            panel_count=len(payload.get("panels") or []),
            prev_no=payload.get("prev_no"),
            next_no=payload.get("next_no"),
            error_message=None,
        )
        self._update_status(
            key,
            state="ready",
            stage="ready",
            progress_pct=100,
            message="Re-translation complete.",
            error=None,
        )
        return True

    async def _process_job(self, job: EpisodeJob, *, priority: int) -> None:
        key = (job.title_id, job.no)

        if job.translate_only:
            if await self._retranslate_existing(job):
                return

        if not job.force_reprocess and self.translation_file(job.title_id, job.no).is_file():
            self._update_status(
                key,
                state="ready",
                stage="ready",
                progress_pct=100,
                message="Episode ready from cache.",
            )
            return

        self._update_status(
            key,
            state="processing",
            stage="fetching_episode",
            progress_pct=5,
            message=f"Fetching episode {job.no} from Naver Webtoon...",
            error=None,
        )
        detail = await self.naver.get_episode_detail(job.title_id, job.no)
        image_urls: list[str] = detail["image_urls"]
        referer: str = detail["referer"]

        # Download strip images concurrently (bounded semaphore=4)
        total_strips = len(image_urls)
        self._update_status(
            key,
            stage="downloading_strips",
            progress_pct=12,
            message=f"Downloading {total_strips} comic strips...",
        )
        sem = asyncio.Semaphore(4)
        downloaded: list[Optional[bytes]] = [None] * total_strips

        async def _dl(idx: int, u: str) -> None:
            async with sem:
                raw, _ = await self.naver.fetch_image_bytes(u, referer=referer)
                downloaded[idx] = raw

        await asyncio.gather(*(_dl(i, u) for i, u in enumerate(image_urls)))
        strip_bytes = [b for b in downloaded if b is not None]

        ocr_provider = self.ocr_router.resolve_provider(job.force_ocr_provider)
        target_height = self.ocr_router.target_slice_height(ocr_provider)

        self._update_status(
            key,
            stage="stitching",
            progress_pct=32,
            message="Stitching strips & slicing along panel gutters...",
        )
        ep_dir = self.episode_dir(job.title_id, job.no)
        panels_meta = await asyncio.to_thread(
            stitch_and_smart_slice,
            strip_bytes,
            target_height,
            ep_dir,
        )
        del strip_bytes
        del downloaded

        total_panels = len(panels_meta)
        self._update_status(
            key,
            stage="ocr",
            progress_pct=40,
            current_panel=0,
            total_panels=total_panels,
            message=f"Running Korean OCR ({ocr_provider}) on {total_panels} panels...",
        )

        panels_out: list[Optional[dict[str, Any]]] = [None] * total_panels
        sub_ko = str(detail.get("subtitle_ko") or f"Episode {job.no}")
        completed_ocr = 0

        async def _ocr_one(idx: int, pmeta: dict[str, Any]) -> None:
            nonlocal completed_ocr
            panel_path = ep_dir / pmeta["filename"]
            lines = await self.ocr_router.recognize_panel(panel_path, ocr_provider)

            def _cluster() -> list[dict[str, Any]]:
                with Image.open(panel_path) as im:
                    return cluster_ocr_lines(
                        lines,
                        pmeta["width"],
                        pmeta["height"],
                        im,
                        id_prefix=f"p{idx}",
                    )

            bubbles = await asyncio.to_thread(_cluster)
            panels_out[idx] = {**pmeta, "bubbles": bubbles}
            completed_ocr += 1
            pct = 40 + int((completed_ocr / max(1, total_panels)) * 38)
            self._update_status(
                key,
                current_panel=completed_ocr,
                total_panels=total_panels,
                progress_pct=pct,
                message=f"OCR complete on panel {completed_ocr}/{total_panels}...",
            )

        if ocr_provider == "google_vision" and total_panels > 1:
            vision_sem = asyncio.Semaphore(4)

            async def _bounded_ocr(idx: int, pmeta: dict[str, Any]) -> None:
                async with vision_sem:
                    await _ocr_one(idx, pmeta)

            await asyncio.gather(*(_bounded_ocr(i, pm) for i, pm in enumerate(panels_meta)))
        else:
            for idx, pmeta in enumerate(panels_meta):
                await _ocr_one(idx, pmeta)

        ordered_panels: list[dict[str, Any]] = [p for p in panels_out if p is not None]
        all_bubble_items: list[dict[str, str]] = [{"id": "__subtitle__", "ko": sub_ko}]
        for p in ordered_panels:
            for b in p["bubbles"]:
                all_bubble_items.append({"id": b["id"], "ko": b["text_ko"]})

        self._update_status(
            key,
            stage="translating",
            progress_pct=82,
            message=f"Translating {max(0, len(all_bubble_items) - 1)} speech bubbles...",
        )
        series_row = self.db.get_series(job.title_id) or {}
        glossary = self.db.get_glossary(job.title_id)

        trans_res = await self.translator_router.translate_bubbles(
            all_bubble_items,
            series_title_ko=str(series_row.get("title_ko") or ""),
            series_title_en=str(series_row.get("title_en") or ""),
            glossary=glossary,
        )

        subtitle_en = trans_res.translations.get("__subtitle__") or sub_ko
        for panel in ordered_panels:
            for b in panel["bubbles"]:
                b["text_en"] = trans_res.translations.get(b["id"], "")

        payload = {
            "title_id": job.title_id,
            "no": job.no,
            "subtitle_ko": sub_ko,
            "subtitle_en": subtitle_en,
            "prev_no": detail.get("prev_no"),
            "next_no": detail.get("next_no"),
            "ocr_provider": ocr_provider,
            "translator_provider": trans_res.provider,
            "needs_api_key": trans_res.needs_api_key,
            "translation_error": trans_res.error,
            "panels": ordered_panels,
            "created_at": utc_now_iso(),
        }

        t_path = self.translation_file(job.title_id, job.no)
        tmp_path = t_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp_path.replace(t_path)

        panels_out = ordered_panels

        self.db.upsert_episode(
            job.title_id,
            job.no,
            subtitle_ko=sub_ko,
            subtitle_en=subtitle_en,
            status="ready",
            ocr_provider=ocr_provider,
            translator_provider=trans_res.provider,
            panel_count=len(panels_out),
            prev_no=detail.get("prev_no"),
            next_no=detail.get("next_no"),
            error_message=None,
        )
        if self.db.get_series(job.title_id) and priority == 0:
            self.db.update_last_read(job.title_id, job.no)

        await asyncio.to_thread(self._enforce_cache_budget, protect=(job.title_id, job.no))

        self._update_status(
            key,
            state="ready",
            stage="ready",
            progress_pct=100,
            message="Translation complete.",
            error=None,
        )

        # Pre-fetch following episode(s) on user-opened reads or chained prefetch jobs
        if priority == 0:
            self.schedule_prefetch_after(job.title_id, payload)
        elif job.prefetch_remaining > 0:
            self.schedule_prefetch_after(job.title_id, payload, remaining=job.prefetch_remaining)

    def _get_prefetch_count(self) -> int:
        raw = self.db.get_setting("prefetch_count")
        if raw is not None:
            try:
                return max(0, int(raw))
            except ValueError:
                pass
        return self.settings.prefetch_count

    def _get_max_cache_mb(self) -> int:
        raw = self.db.get_setting("max_cache_mb")
        if raw is not None:
            try:
                return max(100, int(raw))
            except ValueError:
                pass
        return self.settings.max_cache_mb

    def get_cache_size_bytes(self) -> int:
        total = 0
        if not self.settings.cache_dir.exists():
            return 0
        for p in self.settings.cache_dir.rglob("*"):
            if p.is_file():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
        return total

    def _enforce_cache_budget(self, protect: Optional[tuple[int, int]] = None) -> None:
        max_bytes = self._get_max_cache_mb() * 1024 * 1024
        current_bytes = self.get_cache_size_bytes()
        if current_bytes <= max_bytes:
            return

        for ep in self.db.list_lru_cached_episodes():
            if current_bytes <= max_bytes:
                break
            tid = int(ep["title_id"])
            no = int(ep["no"])
            if protect and (tid, no) == protect:
                continue
            ep_dir = self.episode_dir(tid, no)
            if ep_dir.exists():
                dir_size = sum(f.stat().st_size for f in ep_dir.rglob("*") if f.is_file())
                shutil.rmtree(ep_dir, ignore_errors=True)
                current_bytes = max(0, current_bytes - dir_size)
            self.db.delete_episode(tid, no)

    def clear_cache(self) -> None:
        if self.settings.cache_dir.exists():
            for child in self.settings.cache_dir.iterdir():
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
        self.db.clear_all_episodes()
        self._active_status.clear()
