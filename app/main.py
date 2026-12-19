from __future__ import annotations

import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Query, Request, Response, WebSocket
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app import __version__
from app.config import Settings
from app.crypto import SecretBox
from app.db import Database
from app.services.naver_client import (
    DEFAULT_USER_AGENT,
    NaverAuthRequiredError,
    NaverClient,
    NaverEpisodeLockedError,
    NaverNotFoundError,
    is_allowed_image_url,
    parse_naver_url,
)
from app.services.naver_login import NaverLoginManager
from app.services.ocr import OCRRouter
from app.services.translator import TranslatorRouter, contains_korean
from app.services.worker import TranslationWorker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
PANEL_FILENAME_RE = re.compile(r"^panel_\d{3}\.jpg$")


class AddLibraryRequest(BaseModel):
    input: str


class ManualCookiesRequest(BaseModel):
    nid_aut: str
    nid_ses: str
    user_agent: Optional[str] = None


class GlossaryRequest(BaseModel):
    glossary: dict[str, str]


class ReprocessRequest(BaseModel):
    ocr_provider: Optional[str] = None
    translate_only: bool = False


class PrefetchRequest(BaseModel):
    from_no: Optional[int] = None
    count: int = 3


class TranslateBatchRequest(BaseModel):
    texts: list[str]


class SettingsUpdateRequest(BaseModel):
    ocr_provider: Optional[str] = None
    translator_provider: Optional[str] = None
    gemini_model: Optional[str] = None
    vision_monthly_cap: Optional[int] = None
    prefetch_count: Optional[int] = None
    max_cache_mb: Optional[int] = None
    gemini_api_key: Optional[str] = None
    google_vision_api_key: Optional[str] = None
    google_translate_api_key: Optional[str] = None
    clear_gemini_api_key: bool = False
    clear_google_vision_api_key: bool = False
    clear_google_translate_api_key: bool = False


def _gemini_rates(model: str) -> tuple[float, float]:
    m = (model or "").strip().lower()
    if "gemini-4-carbon" in m:
        return (4.0, 20.0)
    if "gemini-4-neon" in m:
        return (3.0, 15.0)
    if "gemini-4-hydrogen" in m:
        return (1.5, 7.5)
    if "2.5-flash-lite" in m:
        return (0.10, 0.40)
    return (0.30, 2.50)


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    cfg = settings or Settings()
    secret_box = SecretBox(cfg.secret_key_path, env_secret=cfg.app_secret_key)
    db = Database(cfg.db_path, secret_box)
    naver = NaverClient(db)
    ocr_router = OCRRouter(cfg, db)
    translator_router = TranslatorRouter(cfg, db)
    worker = TranslationWorker(cfg, db, naver, ocr_router, translator_router)
    login_manager = NaverLoginManager(cfg, db, ocr_router)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        worker.start()
        try:
            yield
        finally:
            await worker.stop()
            await login_manager.shutdown()

    app = FastAPI(title="Naver Webtoon Translator", version=__version__, lifespan=lifespan)
    app.state.settings = cfg
    app.state.db = db
    app.state.naver = naver
    app.state.ocr_router = ocr_router
    app.state.translator_router = translator_router
    app.state.worker = worker
    app.state.login_manager = login_manager

    @app.middleware("http")
    async def add_no_cache_headers(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        if (
            path.startswith("/static/")
            or path in {"/", "/browse", "/settings"}
            or path.startswith(("/series/", "/read/"))
        ):
            if "cache-control" not in response.headers:
                response.headers["Cache-Control"] = "no-cache"
        return response

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    if cfg.novnc_dir.is_dir():
        app.mount("/novnc", StaticFiles(directory=str(cfg.novnc_dir)), name="novnc")

    def _index_response() -> FileResponse:
        index_path = STATIC_DIR / "index.html"
        if not index_path.is_file():
            raise HTTPException(status_code=404, detail="Web UI index.html not found.")
        return FileResponse(index_path)

    def _lookup_cached_en(texts: list[str]) -> dict[str, str]:
        out: dict[str, str] = {}
        korean: list[str] = []
        for raw in texts:
            s = (raw or "").strip()
            if not s:
                continue
            if not contains_korean(s):
                out[s] = s
            else:
                korean.append(s)
        if korean:
            out.update(db.get_text_translations(korean))
        return out

    # ---- Health & Auth ----

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        auth = db.get_naver_session()
        return {
            "status": "ok",
            "version": __version__,
            "ocr_provider": ocr_router.configured_provider(),
            "translator_provider": translator_router.configured_provider(),
            "translator_configured": translator_router.is_any_configured(),
            "auth_connected": auth["connected"],
        }

    @app.get("/api/auth/status")
    async def auth_status() -> dict[str, Any]:
        auth = db.get_naver_session()
        return {
            "connected": auth["connected"],
            "cookie_count": len(auth["cookies"]),
            "updated_at": auth["updated_at"],
            "user_agent": auth["user_agent"],
            "login_session": login_manager.get_status(),
        }

    @app.post("/api/auth/login-session/start")
    async def start_login_session() -> dict[str, Any]:
        try:
            return await login_manager.start_session()
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.get("/api/auth/login-session/status")
    async def login_session_status() -> dict[str, Any]:
        auth = db.get_naver_session()
        return {
            **login_manager.get_status(),
            "connected": auth["connected"],
        }

    @app.post("/api/auth/login-session/cancel")
    async def cancel_login_session() -> dict[str, Any]:
        return await login_manager.cancel_session()

    @app.post("/api/auth/cookies")
    async def save_manual_cookies(req: ManualCookiesRequest) -> dict[str, Any]:
        nid_aut = req.nid_aut.strip()
        nid_ses = req.nid_ses.strip()
        if not nid_aut or not nid_ses:
            raise HTTPException(status_code=400, detail="Both NID_AUT and NID_SES are required.")
        cookies = [
            {"name": "NID_AUT", "value": nid_aut, "domain": ".naver.com", "path": "/"},
            {"name": "NID_SES", "value": nid_ses, "domain": ".naver.com", "path": "/"},
        ]
        ua = (req.user_agent or "").strip() or DEFAULT_USER_AGENT
        db.save_naver_session(cookies, ua)
        return {"connected": True, "cookie_count": 2}

    @app.delete("/api/auth/cookies")
    async def clear_cookies() -> dict[str, Any]:
        db.clear_naver_session()
        return {"connected": False}

    @app.websocket("/ws/vnc/{token}")
    async def vnc_websocket(websocket: WebSocket, token: str) -> None:
        await login_manager.proxy_vnc_websocket(websocket, token)

    # ---- Library & Naver Browse ----

    @app.get("/api/library")
    async def list_library() -> dict[str, Any]:
        return {"series": db.list_series()}

    @app.post("/api/library")
    async def add_to_library(req: AddLibraryRequest) -> dict[str, Any]:
        try:
            title_id, ep_no = parse_naver_url(req.input)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            info = await naver.get_series_info(title_id)
        except NaverNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except NaverAuthRequiredError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

        title_en = info["title_ko"]
        synopsis_en = info["synopsis_ko"]
        if translator_router.is_any_configured():
            try:
                translated = await translator_router.translate_texts(
                    [info["title_ko"], info["synopsis_ko"]]
                )
                if len(translated) >= 2:
                    title_en = translated[0] or title_en
                    synopsis_en = translated[1] or synopsis_en
            except Exception as exc:
                logger.warning("Series metadata translation failed: %s", exc)

        to_cache: dict[str, str] = {}
        if info["title_ko"] and title_en and title_en != info["title_ko"]:
            to_cache[info["title_ko"]] = title_en
        if info["synopsis_ko"] and synopsis_en and synopsis_en != info["synopsis_ko"]:
            to_cache[info["synopsis_ko"]] = synopsis_en
        if to_cache:
            db.save_text_translations(to_cache, provider=translator_router.configured_provider())

        saved = db.upsert_series(
            title_id=info["title_id"],
            title_ko=info["title_ko"],
            title_en=title_en,
            author=info["author"],
            synopsis_ko=info["synopsis_ko"],
            synopsis_en=synopsis_en,
            thumbnail_url=info["thumbnail_url"],
        )
        return {"series": saved, "episode_no": ep_no}

    @app.delete("/api/library/{title_id}")
    async def remove_from_library(title_id: int) -> dict[str, Any]:
        removed = db.delete_series(title_id)
        if not removed:
            raise HTTPException(status_code=404, detail="Series not found in library.")
        return {"deleted": True, "title_id": title_id}

    @app.get("/api/naver/search")
    async def search_naver(
        q: str = Query("", min_length=1),
        translate_query: bool = Query(True),
    ) -> dict[str, Any]:
        raw_results = await naver.search_webtoons(q)
        translated_query_ko: Optional[str] = None
        merged = list(raw_results)

        if translate_query and not contains_korean(q) and translator_router.is_any_configured():
            try:
                translated_query_ko = await translator_router.translate_query_to_korean(q)
            except Exception as exc:
                logger.warning("Search query translation failed: %s", exc)
            if translated_query_ko:
                try:
                    ko_results = await naver.search_webtoons(translated_query_ko)
                except Exception as exc:
                    logger.warning("Translated Naver search failed: %s", exc)
                    ko_results = []
                if ko_results:
                    seen_ids = {int(r["title_id"]) for r in merged if r.get("title_id") is not None}
                    for item in ko_results:
                        tid = int(item["title_id"])
                        if tid not in seen_ids:
                            seen_ids.add(tid)
                            merged.append(item)

        lib_map = {int(s["title_id"]): s for s in db.list_series()}
        texts_to_lookup: list[str] = []
        for item in merged:
            if item.get("title_name"):
                texts_to_lookup.append(item["title_name"])
            if item.get("author"):
                texts_to_lookup.append(item["author"])
            if item.get("synopsis"):
                texts_to_lookup.append(item["synopsis"])
        cached = _lookup_cached_en(texts_to_lookup)

        enriched_results = []
        for item in merged:
            lib = lib_map.get(int(item["title_id"])) or {}
            t_ko = item.get("title_name") or ""
            a_ko = item.get("author") or ""
            s_ko = item.get("synopsis") or ""

            lib_t_en = lib.get("title_en")
            title_en = (
                lib_t_en
                if lib_t_en and (not contains_korean(t_ko) or lib_t_en != lib.get("title_ko"))
                else None
            ) or cached.get(t_ko)

            author_en = cached.get(a_ko) if a_ko else None

            lib_s_en = lib.get("synopsis_en")
            synopsis_en = (
                lib_s_en
                if lib_s_en and (not contains_korean(s_ko) or lib_s_en != lib.get("synopsis_ko"))
                else None
            ) or (cached.get(s_ko) if s_ko else None)

            enriched_results.append(
                {
                    **item,
                    "title_en": title_en,
                    "author_en": author_en,
                    "synopsis_en": synopsis_en,
                }
            )

        return {
            "results": enriched_results,
            "query": q,
            "translated_query_ko": translated_query_ko,
        }

    @app.get("/api/naver/weekday")
    async def browse_weekday(day: Optional[str] = Query(None)) -> dict[str, Any]:
        days = await naver.get_weekday_webtoons(day=day)
        lib_map = {int(s["title_id"]): s for s in db.list_series()}

        texts_to_lookup: list[str] = []
        for entries in days.values():
            for item in entries:
                if item.get("title_name"):
                    texts_to_lookup.append(item["title_name"])
                if item.get("author"):
                    texts_to_lookup.append(item["author"])
        cached = _lookup_cached_en(texts_to_lookup)

        enriched_days: dict[str, list[dict[str, Any]]] = {}
        for day_key, entries in days.items():
            out_entries = []
            for item in entries:
                lib = lib_map.get(int(item["title_id"])) or {}
                t_ko = item.get("title_name") or ""
                a_ko = item.get("author") or ""
                lib_t_en = lib.get("title_en")
                title_en = (
                    lib_t_en
                    if lib_t_en and (not contains_korean(t_ko) or lib_t_en != lib.get("title_ko"))
                    else None
                ) or cached.get(t_ko)
                author_en = cached.get(a_ko) if a_ko else None
                out_entries.append(
                    {
                        **item,
                        "title_en": title_en,
                        "author_en": author_en,
                    }
                )
            enriched_days[day_key] = out_entries

        return {"days": enriched_days}

    @app.get("/api/naver/series/{title_id}")
    async def get_series_detail(title_id: int) -> dict[str, Any]:
        saved = db.get_series(title_id)
        try:
            remote = await naver.get_series_info(title_id)
        except NaverNotFoundError as exc:
            if not saved:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            remote = {}
        except NaverAuthRequiredError as exc:
            if not saved:
                raise HTTPException(status_code=401, detail=str(exc)) from exc
            remote = {}

        title_ko = remote.get("title_ko") or (saved or {}).get("title_ko") or f"Series {title_id}"
        author = remote.get("author") or (saved or {}).get("author") or ""
        synopsis_ko = remote.get("synopsis_ko") or (saved or {}).get("synopsis_ko") or ""

        cached = _lookup_cached_en([title_ko, author, synopsis_ko])
        saved_title_en = (saved or {}).get("title_en")
        title_en = (
            saved_title_en
            if saved_title_en and (not contains_korean(title_ko) or saved_title_en != title_ko)
            else None
        ) or cached.get(title_ko)

        author_en = cached.get(author) if author else None

        saved_synopsis_en = (saved or {}).get("synopsis_en")
        synopsis_en = (
            saved_synopsis_en
            if saved_synopsis_en
            and (not contains_korean(synopsis_ko) or saved_synopsis_en != synopsis_ko)
            else None
        ) or (cached.get(synopsis_ko) if synopsis_ko else None)

        merged = {
            "title_id": title_id,
            "title_ko": title_ko,
            "title_en": title_en,
            "author": author,
            "author_en": author_en,
            "synopsis_ko": synopsis_ko,
            "synopsis_en": synopsis_en,
            "thumbnail_url": remote.get("thumbnail_url") or (saved or {}).get("thumbnail_url") or "",
            "finished": remote.get("finished", False),
            "daily_pass": remote.get("daily_pass", False),
            "publish_days": remote.get("publish_days", []),
            "last_read_no": (saved or {}).get("last_read_no"),
            "glossary": (saved or {}).get("glossary") or {},
            "in_library": saved is not None,
        }
        return {"series": merged}

    @app.get("/api/naver/series/{title_id}/episodes")
    async def get_series_episodes(
        title_id: int,
        page: int = Query(1, ge=1),
        sort: str = Query("DESC"),
    ) -> dict[str, Any]:
        try:
            remote = await naver.get_episode_list(title_id, page=page, sort=sort)
        except NaverNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except NaverAuthRequiredError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

        local_map = db.list_episodes_for_series(title_id)
        cached_subtitles = _lookup_cached_en([ep["subtitle"] for ep in remote["episodes"]])
        enriched = []
        for ep in remote["episodes"]:
            local = local_map.get(ep["no"]) or {}
            enriched.append(
                {
                    **ep,
                    "local_status": local.get("status"),
                    "subtitle_en": local.get("subtitle_en") or cached_subtitles.get(ep["subtitle"]),
                    "ocr_provider": local.get("ocr_provider"),
                    "translator_provider": local.get("translator_provider"),
                }
            )
        return {
            "title_id": title_id,
            "total_count": remote["total_count"],
            "episodes": enriched,
            "page_info": remote["page_info"],
        }

    @app.put("/api/library/{title_id}/glossary")
    async def update_glossary(title_id: int, req: GlossaryRequest) -> dict[str, Any]:
        if not db.get_series(title_id):
            info = await naver.get_series_info(title_id)
            db.upsert_series(
                title_id=info["title_id"],
                title_ko=info["title_ko"],
                author=info["author"],
                synopsis_ko=info["synopsis_ko"],
                thumbnail_url=info["thumbnail_url"],
            )
        cleaned = db.set_glossary(title_id, req.glossary)
        return {"title_id": title_id, "glossary": cleaned}

    @app.get("/api/naver/image-proxy")
    async def proxy_naver_image(url: str = Query(...)) -> Response:
        if not is_allowed_image_url(url):
            raise HTTPException(status_code=400, detail="Disallowed image host or scheme.")
        try:
            raw, media_type = await naver.fetch_image_bytes(url)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Failed to fetch thumbnail: {exc}") from exc
        return Response(
            content=raw,
            media_type=media_type or "image/jpeg",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    # ---- Reader & Translation Jobs ----

    @app.get("/api/episodes/{title_id}/{no}")
    async def get_episode_reader(
        title_id: int,
        no: int,
        retry: bool = Query(False),
    ) -> dict[str, Any]:
        existing_job = worker.get_job_status(title_id, no)
        if existing_job and existing_job.get("state") in {"queued", "processing"}:
            return {"status": existing_job["state"], "job": existing_job}

        if not retry:
            cached = worker.load_cached_episode(title_id, no)
            if cached is not None:
                if cached.get("needs_api_key") and translator_router.is_any_configured():
                    job = worker.enqueue(
                        title_id,
                        no,
                        priority=0,
                        translate_only=True,
                        force_reprocess=True,
                    )
                    return {"status": job["state"], "job": job}
                worker.schedule_prefetch_after(title_id, cached)
                return {"status": "ready", "episode": cached}

        if existing_job and existing_job.get("state") == "error" and not retry:
            return {"status": "error", "job": existing_job}

        job = worker.enqueue(title_id, no, priority=0, force_reprocess=retry)
        return {"status": job["state"], "job": job}

    @app.post("/api/episodes/{title_id}/{no}/reprocess")
    async def reprocess_episode(
        title_id: int,
        no: int,
        req: Optional[ReprocessRequest] = None,
    ) -> dict[str, Any]:
        body = req or ReprocessRequest()
        job = worker.enqueue(
            title_id,
            no,
            priority=0,
            force_ocr_provider=body.ocr_provider,
            translate_only=body.translate_only,
            force_reprocess=True,
        )
        return {"status": job["state"], "job": job}

    @app.post("/api/series/{title_id}/prefetch")
    async def prefetch_episodes(
        title_id: int,
        req: Optional[PrefetchRequest] = None,
    ) -> dict[str, Any]:
        body = req or PrefetchRequest()
        count = max(1, min(5, body.count))
        start_no = body.from_no
        if start_no is None:
            saved = db.get_series(title_id)
            start_no = (saved or {}).get("last_read_no") or 0

        try:
            ep_list = await naver.get_episode_list(title_id, page=1, sort="ASC")
            all_nos = [e["no"] for e in ep_list["episodes"] if not e.get("charge")]
        except Exception:
            all_nos = []

        targets: list[int] = []
        if all_nos and start_no > 0:
            # Find episodes > start_no from Naver list if on page 1, else simple +1..+count
            higher = [n for n in all_nos if n > start_no]
            if higher:
                targets = higher[:count]
        if not targets:
            base = max(1, start_no + 1) if start_no > 0 else 1
            targets = list(range(base, base + count))

        queued = []
        for n in targets:
            st = worker.enqueue(title_id, n, priority=1)
            queued.append({"no": n, "state": st["state"]})
        return {"queued": queued}

    @app.get("/api/episodes/{title_id}/{no}/panels/{filename}")
    async def get_episode_panel(title_id: int, no: int, filename: str) -> FileResponse:
        if not PANEL_FILENAME_RE.match(filename):
            raise HTTPException(status_code=400, detail="Invalid panel filename.")
        panel_path = (worker.episode_dir(title_id, no) / filename).resolve()
        ep_root = worker.episode_dir(title_id, no).resolve()
        if ep_root not in panel_path.parents or not panel_path.is_file():
            raise HTTPException(status_code=404, detail="Panel image not found.")
        return FileResponse(
            panel_path,
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    # ---- Settings & Usage ----

    @app.get("/api/settings")
    async def get_settings_info() -> dict[str, Any]:
        usage = db.get_monthly_usage()
        vision_units = usage.get("google_vision", {}).get("units", 0)
        billable_vision = max(0, vision_units - 1000)
        vision_cost = (billable_vision / 1000.0) * 1.50

        gtrans_chars = usage.get("google_translate", {}).get("chars", 0)
        billable_gtrans = max(0, gtrans_chars - 500_000)
        gtrans_cost = (billable_gtrans / 1_000_000.0) * 20.0

        active_gemini_model = db.get_setting("gemini_model") or cfg.gemini_model
        in_rate, out_rate = _gemini_rates(active_gemini_model)
        gem = usage.get("gemini", {})
        gem_cost = (gem.get("input_tokens", 0) / 1_000_000.0) * in_rate + (
            gem.get("output_tokens", 0) / 1_000_000.0
        ) * out_rate

        cache_mb = round(worker.get_cache_size_bytes() / (1024 * 1024), 2)

        return {
            "version": __version__,
            "ocr_provider": ocr_router.configured_provider(),
            "translator_provider": translator_router.configured_provider(),
            "gemini_model": active_gemini_model,
            "vision_monthly_cap": ocr_router.vision_monthly_cap(),
            "prefetch_count": worker._get_prefetch_count(),
            "max_cache_mb": worker._get_max_cache_mb(),
            "has_gemini_key": translator_router.gemini.is_configured(),
            "has_vision_key": bool(
                db.get_setting("google_vision_api_key") or cfg.google_vision_api_key
            ),
            "has_translate_key": bool(
                db.get_setting("google_translate_api_key") or cfg.google_translate_api_key
            ),
            "has_service_account": ocr_router.vision._has_service_account(),
            "usage": usage,
            "estimated_cost_usd": round(vision_cost + gtrans_cost + gem_cost, 4),
            "cache_size_mb": cache_mb,
        }

    @app.put("/api/settings")
    async def update_settings_info(req: SettingsUpdateRequest) -> dict[str, Any]:
        if req.ocr_provider is not None:
            val = req.ocr_provider.strip().lower()
            if val not in {"rapidocr", "google_vision", "hybrid"}:
                raise HTTPException(status_code=400, detail="Invalid ocr_provider.")
            db.set_setting("ocr_provider", val)

        if req.translator_provider is not None:
            val = req.translator_provider.strip().lower()
            if val not in {"gemini", "google_translate"}:
                raise HTTPException(status_code=400, detail="Invalid translator_provider.")
            db.set_setting("translator_provider", val)

        if req.gemini_model is not None and req.gemini_model.strip():
            db.set_setting("gemini_model", req.gemini_model.strip())

        if req.vision_monthly_cap is not None:
            db.set_setting("vision_monthly_cap", str(max(0, req.vision_monthly_cap)))

        if req.prefetch_count is not None:
            db.set_setting("prefetch_count", str(max(0, min(5, req.prefetch_count))))

        if req.max_cache_mb is not None:
            db.set_setting("max_cache_mb", str(max(100, req.max_cache_mb)))

        if req.clear_gemini_api_key:
            db.delete_setting("gemini_api_key")
        elif req.gemini_api_key and req.gemini_api_key.strip():
            db.set_setting("gemini_api_key", req.gemini_api_key.strip(), encrypted=True)

        if req.clear_google_vision_api_key:
            db.delete_setting("google_vision_api_key")
        elif req.google_vision_api_key and req.google_vision_api_key.strip():
            db.set_setting("google_vision_api_key", req.google_vision_api_key.strip(), encrypted=True)

        if req.clear_google_translate_api_key:
            db.delete_setting("google_translate_api_key")
        elif req.google_translate_api_key and req.google_translate_api_key.strip():
            db.set_setting(
                "google_translate_api_key", req.google_translate_api_key.strip(), encrypted=True
            )

        return await get_settings_info()

    @app.post("/api/settings/test-translator")
    async def test_translator_settings() -> dict[str, Any]:
        return await translator_router.test_connection()

    @app.post("/api/translate/batch")
    async def translate_batch(req: TranslateBatchRequest) -> dict[str, Any]:
        if len(req.texts) > 150:
            raise HTTPException(status_code=400, detail="Maximum 150 texts per batch request.")
        return await translator_router.translate_ui_texts(req.texts)

    @app.post("/api/cache/clear")
    async def clear_cache() -> dict[str, Any]:
        worker.clear_cache()
        return {"cleared": True, "cache_size_mb": 0.0}

    # ---- SPA Fallback Routes ----

    @app.get("/")
    @app.get("/browse")
    @app.get("/settings")
    @app.get("/series/{title_id}")
    @app.get("/read/{title_id}/{no}")
    async def spa_routes(request: Request) -> FileResponse:
        return _index_response()

    return app


app = create_app()
