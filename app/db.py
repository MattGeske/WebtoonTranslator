from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from app.crypto import SecretBox


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def current_month_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


class Database:
    """Thread-safe SQLite storage using WAL mode for library, episodes, settings, and usage."""

    def __init__(self, db_path: Path, secret_box: SecretBox) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.secret_box = secret_box
        self._lock = threading.RLock()
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT,
                    encrypted INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS series (
                    title_id INTEGER PRIMARY KEY,
                    title_ko TEXT NOT NULL,
                    title_en TEXT,
                    author TEXT,
                    synopsis_ko TEXT,
                    synopsis_en TEXT,
                    thumbnail_url TEXT,
                    last_read_no INTEGER,
                    glossary_json TEXT NOT NULL DEFAULT '{}',
                    added_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS episodes (
                    title_id INTEGER NOT NULL,
                    no INTEGER NOT NULL,
                    subtitle_ko TEXT,
                    subtitle_en TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    ocr_provider TEXT,
                    translator_provider TEXT,
                    panel_count INTEGER NOT NULL DEFAULT 0,
                    prev_no INTEGER,
                    next_no INTEGER,
                    error_message TEXT,
                    last_accessed_at TEXT,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (title_id, no)
                );

                CREATE INDEX IF NOT EXISTS idx_episodes_status_access
                    ON episodes (status, last_accessed_at);

                CREATE TABLE IF NOT EXISTS api_usage (
                    month TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    units INTEGER NOT NULL DEFAULT 0,
                    chars INTEGER NOT NULL DEFAULT 0,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (month, provider)
                );

                CREATE TABLE IF NOT EXISTS text_translations (
                    source_text TEXT PRIMARY KEY,
                    translated_text TEXT NOT NULL,
                    provider TEXT,
                    updated_at TEXT NOT NULL
                );
                """
            )

    # ---- Settings & Secrets ----

    def set_setting(self, key: str, value: Optional[str], encrypted: bool = False) -> None:
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            if value is None or value == "":
                conn.execute("DELETE FROM settings WHERE key = ?", (key,))
                return
            stored = self.secret_box.encrypt(value) if encrypted else value
            conn.execute(
                """
                INSERT INTO settings (key, value, encrypted, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    encrypted = excluded.encrypted,
                    updated_at = excluded.updated_at
                """,
                (key, stored, 1 if encrypted else 0, now),
            )

    def get_setting(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT value, encrypted FROM settings WHERE key = ?",
                (key,),
            ).fetchone()
        if row is None or row["value"] is None:
            return default
        if row["encrypted"]:
            decrypted = self.secret_box.decrypt(row["value"])
            return decrypted if decrypted is not None else default
        return str(row["value"])

    def get_setting_with_meta(self, key: str) -> Optional[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT value, encrypted, updated_at FROM settings WHERE key = ?",
                (key,),
            ).fetchone()
        if row is None or row["value"] is None:
            return None
        val = self.secret_box.decrypt(row["value"]) if row["encrypted"] else row["value"]
        if val is None:
            return None
        return {"value": val, "updated_at": row["updated_at"]}

    def delete_setting(self, key: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))

    # ---- Naver Auth Session ----

    def save_naver_session(
        self,
        cookies: list[dict[str, Any]],
        user_agent: str,
    ) -> None:
        self.set_setting("naver_cookies", json.dumps(cookies), encrypted=True)
        self.set_setting("naver_user_agent", user_agent, encrypted=False)

    def get_naver_session(self) -> dict[str, Any]:
        meta = self.get_setting_with_meta("naver_cookies")
        ua = self.get_setting("naver_user_agent") or ""
        if not meta:
            return {"connected": False, "cookies": [], "user_agent": ua, "updated_at": None}
        try:
            cookies = json.loads(meta["value"])
            if not isinstance(cookies, list):
                cookies = []
        except json.JSONDecodeError:
            cookies = []
        has_auth = any(
            c.get("name") in ("NID_AUT", "NID_SES") and c.get("value") for c in cookies
        )
        return {
            "connected": bool(has_auth and cookies),
            "cookies": cookies,
            "user_agent": ua,
            "updated_at": meta["updated_at"],
        }

    def clear_naver_session(self) -> None:
        self.delete_setting("naver_cookies")
        self.delete_setting("naver_user_agent")

    # ---- Series Library ----

    def upsert_series(
        self,
        title_id: int,
        title_ko: str,
        title_en: Optional[str] = None,
        author: Optional[str] = None,
        synopsis_ko: Optional[str] = None,
        synopsis_en: Optional[str] = None,
        thumbnail_url: Optional[str] = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO series (
                    title_id, title_ko, title_en, author,
                    synopsis_ko, synopsis_en, thumbnail_url,
                    glossary_json, added_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, '{}', ?, ?)
                ON CONFLICT(title_id) DO UPDATE SET
                    title_ko = excluded.title_ko,
                    title_en = COALESCE(excluded.title_en, series.title_en),
                    author = COALESCE(excluded.author, series.author),
                    synopsis_ko = COALESCE(excluded.synopsis_ko, series.synopsis_ko),
                    synopsis_en = COALESCE(excluded.synopsis_en, series.synopsis_en),
                    thumbnail_url = COALESCE(excluded.thumbnail_url, series.thumbnail_url),
                    updated_at = excluded.updated_at
                """,
                (
                    title_id,
                    title_ko,
                    title_en,
                    author,
                    synopsis_ko,
                    synopsis_en,
                    thumbnail_url,
                    now,
                    now,
                ),
            )
        series_row = self.get_series(title_id)
        assert series_row is not None
        return series_row

    def _row_to_series(self, row: sqlite3.Row) -> dict[str, Any]:
        try:
            glossary = json.loads(row["glossary_json"] or "{}")
            if not isinstance(glossary, dict):
                glossary = {}
        except json.JSONDecodeError:
            glossary = {}
        return {
            "title_id": row["title_id"],
            "title_ko": row["title_ko"],
            "title_en": row["title_en"],
            "author": row["author"],
            "synopsis_ko": row["synopsis_ko"],
            "synopsis_en": row["synopsis_en"],
            "thumbnail_url": row["thumbnail_url"],
            "last_read_no": row["last_read_no"],
            "glossary": glossary,
            "added_at": row["added_at"],
            "updated_at": row["updated_at"],
        }

    def list_series(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM series ORDER BY updated_at DESC, added_at DESC"
            ).fetchall()
        return [self._row_to_series(r) for r in rows]

    def get_series(self, title_id: int) -> Optional[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM series WHERE title_id = ?",
                (title_id,),
            ).fetchone()
        return self._row_to_series(row) if row else None

    def delete_series(self, title_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM series WHERE title_id = ?", (title_id,))
        return cur.rowcount > 0

    def update_last_read(self, title_id: int, no: int) -> None:
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE series SET last_read_no = ?, updated_at = ? WHERE title_id = ?",
                (no, now, title_id),
            )

    def get_glossary(self, title_id: int) -> dict[str, str]:
        row = self.get_series(title_id)
        if not row:
            return {}
        return {str(k): str(v) for k, v in row["glossary"].items()}

    def set_glossary(self, title_id: int, glossary: dict[str, str]) -> dict[str, str]:
        cleaned = {
            str(k).strip(): str(v).strip()
            for k, v in glossary.items()
            if str(k).strip() and str(v).strip()
        }
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE series SET glossary_json = ?, updated_at = ? WHERE title_id = ?",
                (json.dumps(cleaned, ensure_ascii=False), now, title_id),
            )
        return cleaned

    # ---- Episodes ----

    def upsert_episode(
        self,
        title_id: int,
        no: int,
        *,
        subtitle_ko: Optional[str] = None,
        subtitle_en: Optional[str] = None,
        status: str = "pending",
        ocr_provider: Optional[str] = None,
        translator_provider: Optional[str] = None,
        panel_count: int = 0,
        prev_no: Optional[int] = None,
        next_no: Optional[int] = None,
        error_message: Optional[str] = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO episodes (
                    title_id, no, subtitle_ko, subtitle_en, status,
                    ocr_provider, translator_provider, panel_count,
                    prev_no, next_no, error_message, last_accessed_at, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(title_id, no) DO UPDATE SET
                    subtitle_ko = COALESCE(excluded.subtitle_ko, episodes.subtitle_ko),
                    subtitle_en = COALESCE(excluded.subtitle_en, episodes.subtitle_en),
                    status = excluded.status,
                    ocr_provider = COALESCE(excluded.ocr_provider, episodes.ocr_provider),
                    translator_provider = COALESCE(excluded.translator_provider, episodes.translator_provider),
                    panel_count = excluded.panel_count,
                    prev_no = COALESCE(excluded.prev_no, episodes.prev_no),
                    next_no = COALESCE(excluded.next_no, episodes.next_no),
                    error_message = excluded.error_message,
                    last_accessed_at = excluded.last_accessed_at
                """,
                (
                    title_id,
                    no,
                    subtitle_ko,
                    subtitle_en,
                    status,
                    ocr_provider,
                    translator_provider,
                    panel_count,
                    prev_no,
                    next_no,
                    error_message,
                    now,
                    now,
                ),
            )
        ep = self.get_episode(title_id, no)
        assert ep is not None
        return ep

    def get_episode(self, title_id: int, no: int) -> Optional[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM episodes WHERE title_id = ? AND no = ?",
                (title_id, no),
            ).fetchone()
        return dict(row) if row else None

    def list_episodes_for_series(self, title_id: int) -> dict[int, dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM episodes WHERE title_id = ?",
                (title_id,),
            ).fetchall()
        return {int(r["no"]): dict(r) for r in rows}

    def touch_episode(self, title_id: int, no: int) -> None:
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE episodes SET last_accessed_at = ? WHERE title_id = ? AND no = ?",
                (now, title_id, no),
            )

    def list_lru_cached_episodes(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT title_id, no, last_accessed_at, created_at
                FROM episodes
                WHERE status = 'ready'
                ORDER BY COALESCE(last_accessed_at, created_at) ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_episode(self, title_id: int, no: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM episodes WHERE title_id = ? AND no = ?",
                (title_id, no),
            )

    def clear_all_episodes(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM episodes")

    # ---- API Usage Metering ----

    def increment_usage(
        self,
        provider: str,
        *,
        units: int = 0,
        chars: int = 0,
        input_tokens: int = 0,
        output_tokens: int = 0,
        month: Optional[str] = None,
    ) -> None:
        month_key = month or current_month_key()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO api_usage (month, provider, units, chars, input_tokens, output_tokens)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(month, provider) DO UPDATE SET
                    units = api_usage.units + excluded.units,
                    chars = api_usage.chars + excluded.chars,
                    input_tokens = api_usage.input_tokens + excluded.input_tokens,
                    output_tokens = api_usage.output_tokens + excluded.output_tokens
                """,
                (month_key, provider, units, chars, input_tokens, output_tokens),
            )

    def get_monthly_usage(self, month: Optional[str] = None) -> dict[str, dict[str, int]]:
        month_key = month or current_month_key()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM api_usage WHERE month = ?",
                (month_key,),
            ).fetchall()
        return {
            str(r["provider"]): {
                "units": int(r["units"]),
                "chars": int(r["chars"]),
                "input_tokens": int(r["input_tokens"]),
                "output_tokens": int(r["output_tokens"]),
            }
            for r in rows
        }

    # ---- UI / Metadata Translation Cache ----

    def get_text_translations(self, texts: list[str]) -> dict[str, str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for t in texts:
            s = (t or "").strip()
            if s and s not in seen:
                seen.add(s)
                cleaned.append(s)
        if not cleaned:
            return {}

        out: dict[str, str] = {}
        chunk_size = 400
        with self._lock, self._connect() as conn:
            for start in range(0, len(cleaned), chunk_size):
                chunk = cleaned[start : start + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT source_text, translated_text FROM text_translations WHERE source_text IN ({placeholders})",
                    chunk,
                ).fetchall()
                for r in rows:
                    out[str(r["source_text"])] = str(r["translated_text"])
        return out

    def save_text_translations(
        self,
        mapping: dict[str, str],
        provider: Optional[str] = None,
    ) -> None:
        items = [
            (str(src).strip(), str(dst).strip())
            for src, dst in mapping.items()
            if str(src).strip() and str(dst).strip()
        ]
        if not items:
            return
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO text_translations (source_text, translated_text, provider, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(source_text) DO UPDATE SET
                    translated_text = excluded.translated_text,
                    provider = excluded.provider,
                    updated_at = excluded.updated_at
                """,
                [(src, dst, provider, now) for src, dst in items],
            )
