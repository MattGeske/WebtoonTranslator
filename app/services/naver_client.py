from __future__ import annotations

import re
from typing import Any, Optional
from urllib.parse import parse_qs, quote, urlparse

import httpx
from bs4 import BeautifulSoup

from app.db import Database

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

ALLOWED_IMAGE_HOSTS = frozenset(
    {
        "image-comic.pstatic.net",
        "shared-comic.pstatic.net",
        "ssl.pstatic.net",
    }
)


class NaverClientError(Exception):
    """Base error for Naver Webtoon client operations."""


class NaverAuthRequiredError(NaverClientError):
    """Raised when Naver requires login cookies (adult/restricted content)."""


class NaverEpisodeLockedError(NaverClientError):
    """Raised when an episode is paywalled / Daily Pass / app-only."""


class NaverNotFoundError(NaverClientError):
    """Raised when a series or episode does not exist on Naver."""


def parse_naver_url(input_str: str) -> tuple[int, Optional[int]]:
    """Parse a Naver Webtoon series/episode URL or bare numeric titleId."""
    raw = (input_str or "").strip()
    if not raw:
        raise ValueError("Enter a Naver Webtoon URL or titleId.")

    if raw.isdigit():
        return int(raw), None

    if "://" not in raw and raw.startswith(("comic.naver.com", "m.comic.naver.com")):
        raw = f"https://{raw}"

    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if host not in {"comic.naver.com", "m.comic.naver.com"}:
        raise ValueError("URL must be from comic.naver.com or m.comic.naver.com (or a numeric titleId).")

    qs = parse_qs(parsed.query)
    title_vals = qs.get("titleId") or qs.get("titleid")
    if not title_vals or not title_vals[0].isdigit():
        raise ValueError("Could not find a numeric titleId in the URL.")

    title_id = int(title_vals[0])
    no_vals = qs.get("no")
    no = int(no_vals[0]) if no_vals and no_vals[0].isdigit() else None
    return title_id, no


def is_allowed_image_url(url: str) -> bool:
    """Strict allowlist to prevent SSRF in image fetching/proxying."""
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return False
    if parsed.scheme != "https":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    host = (parsed.hostname or "").lower()
    return host in ALLOWED_IMAGE_HOSTS


class NaverClient:
    """HTTP client for Naver Webtoon JSON APIs, episode viewer HTML, and CDN images."""

    BASE_URL = "https://comic.naver.com"

    def __init__(self, db: Database, timeout: float = 20.0) -> None:
        self.db = db
        self.timeout = timeout

    def _headers_and_cookies(self, referer: str = "https://comic.naver.com/") -> tuple[dict[str, str], httpx.Cookies]:
        session = self.db.get_naver_session()
        ua = session.get("user_agent") or DEFAULT_USER_AGENT
        headers = {
            "User-Agent": ua,
            "Referer": referer,
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
        }
        jar = httpx.Cookies()
        for cookie in session.get("cookies") or []:
            name = cookie.get("name")
            value = cookie.get("value")
            if not name or value is None:
                continue
            domain = cookie.get("domain") or ".naver.com"
            path = cookie.get("path") or "/"
            jar.set(name, str(value), domain=domain, path=path)
        return headers, jar

    def _client(self, referer: str = "https://comic.naver.com/") -> httpx.AsyncClient:
        headers, jar = self._headers_and_cookies(referer=referer)
        return httpx.AsyncClient(
            headers=headers,
            cookies=jar,
            timeout=self.timeout,
            follow_redirects=True,
        )

    async def get_series_info(self, title_id: int) -> dict[str, Any]:
        url = f"{self.BASE_URL}/api/article/list/info?titleId={title_id}"
        async with self._client() as client:
            resp = await client.get(url)
        if resp.status_code in (401, 403):
            raise NaverAuthRequiredError("Naver login required to access this series.")
        if resp.status_code == 404:
            raise NaverNotFoundError(f"Series {title_id} was not found on Naver Webtoon.")
        resp.raise_for_status()
        data = resp.json()
        if not data or not data.get("titleName"):
            raise NaverNotFoundError(f"Series {title_id} returned empty metadata.")

        artists: list[str] = []
        for artist in data.get("communityArtists") or []:
            name = (artist.get("name") or "").strip()
            if name and name not in artists:
                artists.append(name)

        age_info = data.get("age") or {}
        return {
            "title_id": int(data.get("titleId") or title_id),
            "title_ko": str(data.get("titleName") or "").strip(),
            "author": " / ".join(artists) if artists else str(data.get("author") or "").strip(),
            "synopsis_ko": str(data.get("synopsis") or "").strip(),
            "thumbnail_url": str(data.get("thumbnailUrl") or "").strip(),
            "finished": bool(data.get("finished", False)),
            "daily_pass": bool(data.get("dailyPass", False)),
            "rest": bool(data.get("rest", False)),
            "publish_days": list(data.get("publishDayOfWeekList") or []),
            "age_rating": str(age_info.get("type") or ""),
        }

    async def get_episode_list(
        self,
        title_id: int,
        page: int = 1,
        sort: str = "DESC",
    ) -> dict[str, Any]:
        sort_val = "ASC" if sort.upper() == "ASC" else "DESC"
        url = f"{self.BASE_URL}/api/article/list?titleId={title_id}&page={max(1, page)}&sort={sort_val}"
        async with self._client(referer=f"{self.BASE_URL}/webtoon/list?titleId={title_id}") as client:
            resp = await client.get(url)
        if resp.status_code in (401, 403):
            raise NaverAuthRequiredError("Naver login required to view episode list.")
        if resp.status_code == 404:
            raise NaverNotFoundError(f"Series {title_id} episode list not found.")
        resp.raise_for_status()
        data = resp.json()

        episodes: list[dict[str, Any]] = []
        for item in (data.get("chargeFolderArticleList") or []) + (data.get("articleList") or []):
            no = item.get("no")
            if no is None:
                continue
            episodes.append(
                {
                    "no": int(no),
                    "subtitle": str(item.get("subtitle") or f"Ep. {no}").strip(),
                    "thumbnail_url": str(item.get("thumbnailUrl") or "").strip(),
                    "star_score": float(item.get("starScore") or 0.0),
                    "service_date": str(item.get("serviceDateDescription") or "").strip(),
                    "charge": bool(item.get("charge", False)),
                    "thumbnail_lock": bool(item.get("thumbnailLock", False)),
                    "bgm": bool(item.get("bgm", False)),
                    "up": bool(item.get("up", False)),
                }
            )

        pinfo = data.get("pageInfo") or {}
        return {
            "title_id": int(data.get("titleId") or title_id),
            "total_count": int(data.get("totalCount") or len(episodes)),
            "finished": bool(data.get("finished", False)),
            "daily_pass": bool(data.get("dailyPass", False)),
            "episodes": episodes,
            "page_info": {
                "page": int(pinfo.get("page") or page),
                "total_pages": int(pinfo.get("totalPages") or 1),
                "total_rows": int(pinfo.get("totalRows") or len(episodes)),
                "prev_page": int(pinfo.get("prevPage") or 0),
                "next_page": int(pinfo.get("nextPage") or 0),
            },
        }

    async def search_webtoons(self, keyword: str) -> list[dict[str, Any]]:
        q = (keyword or "").strip()
        if not q:
            return []
        url = f"{self.BASE_URL}/api/search/all?keyword={quote(q)}"
        async with self._client() as client:
            resp = await client.get(url)
        resp.raise_for_status()
        data = resp.json()
        sw = data.get("searchWebtoonResult") or {}
        results: list[dict[str, Any]] = []
        for item in sw.get("searchViewList") or []:
            tid = item.get("titleId")
            if not tid:
                continue
            results.append(
                {
                    "title_id": int(tid),
                    "title_name": str(item.get("titleName") or "").strip(),
                    "author": str(item.get("displayAuthor") or "").strip(),
                    "thumbnail_url": str(item.get("thumbnailUrl") or "").strip(),
                    "adult": bool(item.get("adult", False)),
                    "finished": bool(item.get("finished", False)),
                    "star_score": float(item.get("starScore") or 0.0),
                    "synopsis": str(item.get("synopsis") or "").strip(),
                }
            )
        return results

    async def get_weekday_webtoons(self, day: Optional[str] = None) -> dict[str, list[dict[str, Any]]]:
        url = f"{self.BASE_URL}/api/webtoon/titlelist/weekday?order=user"
        async with self._client() as client:
            resp = await client.get(url)
        resp.raise_for_status()
        data = resp.json()
        raw_map = data.get("titleListMap") or {}
        ordered_days = [
            "MONDAY",
            "TUESDAY",
            "WEDNESDAY",
            "THURSDAY",
            "FRIDAY",
            "SATURDAY",
            "SUNDAY",
        ]
        target_day = day.upper().strip() if day else None
        out: dict[str, list[dict[str, Any]]] = {}
        for d in ordered_days:
            if target_day and d != target_day:
                continue
            entries = []
            for item in raw_map.get(d) or []:
                tid = item.get("titleId")
                if not tid:
                    continue
                entries.append(
                    {
                        "title_id": int(tid),
                        "title_name": str(item.get("titleName") or "").strip(),
                        "author": str(item.get("author") or "").strip(),
                        "thumbnail_url": str(item.get("thumbnailUrl") or "").strip(),
                        "adult": bool(item.get("adult", False)),
                        "up": bool(item.get("up", False)),
                        "rest": bool(item.get("rest", False)),
                        "bm": bool(item.get("bm", False)),
                        "star_score": float(item.get("starScore") or 0.0),
                    }
                )
            out[d] = entries
        return out

    async def get_episode_detail(self, title_id: int, no: int) -> dict[str, Any]:
        url = f"{self.BASE_URL}/webtoon/detail?titleId={title_id}&no={no}"
        referer = f"{self.BASE_URL}/webtoon/list?titleId={title_id}"
        async with self._client(referer=referer) as client:
            resp = await client.get(url)

        final_host = (urlparse(str(resp.url)).hostname or "").lower()
        if "nid.naver.com" in final_host:
            raise NaverAuthRequiredError(
                "Naver redirected to login. Connect your Naver account in Settings to read this episode."
            )

        if resp.status_code == 404:
            raise NaverNotFoundError(f"Episode {no} of series {title_id} was not found.")
        resp.raise_for_status()

        html = resp.text
        if "nidlogin.login" in html[:4000] and "wt_viewer" not in html:
            raise NaverAuthRequiredError(
                "Naver login required to access this episode (age-rated or account-gated)."
            )

        soup = BeautifulSoup(html, "html.parser")

        # Extract comic strip URLs
        indexed_imgs: list[tuple[int, str]] = []
        for img in soup.select('img[id^="content_image_"]'):
            src = (img.get("src") or img.get("data-src") or "").strip()
            img_id = str(img.get("id") or "")
            if not src or not is_allowed_image_url(src):
                continue
            m_idx = re.search(r"(\d+)$", img_id)
            idx = int(m_idx.group(1)) if m_idx else len(indexed_imgs)
            indexed_imgs.append((idx, src))

        if indexed_imgs:
            indexed_imgs.sort(key=lambda pair: pair[0])
            image_urls = [src for _, src in indexed_imgs]
        else:
            image_urls = []
            for img in soup.select(".wt_viewer img"):
                src = (img.get("src") or img.get("data-src") or "").strip()
                if not src or not is_allowed_image_url(src):
                    continue
                if "/static/agerate/" in src:
                    continue
                image_urls.append(src)

        if not image_urls:
            if any(marker in html for marker in ("유료 회차", "쿠키가 필요", "대여권", "구매 후")):
                raise NaverEpisodeLockedError(
                    "This episode is locked/paywalled on Naver Webtoon (requires Cookies/pass unlock in Naver)."
                )
            if any(marker in html for marker in ("성인 인증", "로그인", "nid.naver.com")):
                raise NaverAuthRequiredError(
                    "Naver login required to view this episode."
                )
            raise NaverEpisodeLockedError(
                "No comic strip images found in episode page (it may be paywalled or app-exclusive)."
            )

        # Extract subtitle from <title> ("신의 탑 - 1화 : 네이버웹툰")
        subtitle_ko = f"Episode {no}"
        title_tag = soup.find("title")
        if title_tag and title_tag.text:
            raw_title = title_tag.text.strip()
            raw_title = re.sub(r"\s*:\s*네이버\s*웹툰\s*$", "", raw_title)
            if " - " in raw_title:
                subtitle_ko = raw_title.split(" - ", 1)[1].strip() or subtitle_ko
            elif raw_title:
                subtitle_ko = raw_title

        prev_match = re.search(r"prevArticle\s*:\s*\{[^}]*?no\s*:\s*['\"](\d+)['\"]", html)
        next_match = re.search(r"nextArticle\s*:\s*\{[^}]*?no\s*:\s*['\"](\d+)['\"]", html)
        prev_no = int(prev_match.group(1)) if prev_match else None
        next_no = int(next_match.group(1)) if next_match else None

        return {
            "title_id": title_id,
            "no": no,
            "subtitle_ko": subtitle_ko,
            "prev_no": prev_no,
            "next_no": next_no,
            "image_urls": image_urls,
            "referer": url,
        }

    async def fetch_image_bytes(
        self,
        url: str,
        referer: str = "https://comic.naver.com/",
    ) -> tuple[bytes, str]:
        if not is_allowed_image_url(url):
            raise ValueError("Image URL host is not in the Naver CDN allowlist.")
        async with self._client(referer=referer) as client:
            resp = await client.get(url)
        resp.raise_for_status()
        content_type = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
        return resp.content, content_type
