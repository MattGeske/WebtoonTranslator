from __future__ import annotations

import asyncio
import contextlib
import gc
import json
import logging
import os
import secrets
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

import httpx
import websockets
from fastapi import WebSocket, WebSocketDisconnect

from app.config import Settings
from app.db import Database
from app.services.naver_client import DEFAULT_USER_AGENT
from app.services.ocr import OCRRouter

logger = logging.getLogger(__name__)

NAVER_LOGIN_URL = "https://nid.naver.com/nidlogin.login?url=https%3A%2F%2Fcomic.naver.com"
PROFILE_DIR = Path("/tmp/naver-login-profile")
X_DISPLAY = ":99"
VNC_PORT = 5900
CDP_PORT = 9222


class NaverLoginManager:
    """
    Spawns an ephemeral Xvfb + openbox + Chromium + x11vnc stack ONLY while the user
    is actively logging into Naver, captures HttpOnly NID_AUT/NID_SES cookies over CDP,
    stores them encrypted in SQLite, and kills all browser processes immediately.
    """

    def __init__(
        self,
        settings: Settings,
        db: Database,
        ocr_router: OCRRouter,
    ) -> None:
        self.settings = settings
        self.db = db
        self.ocr_router = ocr_router

        self._lock = asyncio.Lock()
        self._procs: list[subprocess.Popen[Any]] = []
        self._poller_task: Optional[asyncio.Task[None]] = None
        self._timeout_task: Optional[asyncio.Task[None]] = None

        self._token: Optional[str] = None
        self._status: str = "idle"  # idle | starting | ready | completed | error | cancelled
        self._error: Optional[str] = None
        self._expires_at: float = 0.0

    def get_status(self) -> dict[str, Any]:
        remaining = max(0, int(self._expires_at - time.monotonic())) if self._expires_at else 0
        return {
            "status": self._status,
            "error": self._error,
            "active": self._status in {"starting", "ready"},
            "expires_in": remaining if self._status in {"starting", "ready"} else 0,
        }

    @staticmethod
    def _find_binaries() -> dict[str, str]:
        xvfb = shutil.which("Xvfb")
        openbox = shutil.which("openbox")
        x11vnc = shutil.which("x11vnc")
        chromium = (
            shutil.which("chromium")
            or shutil.which("chromium-browser")
            or shutil.which("google-chrome")
        )
        missing = [
            name
            for name, path in (
                ("Xvfb", xvfb),
                ("openbox", openbox),
                ("x11vnc", x11vnc),
                ("chromium", chromium),
            )
            if not path
        ]
        if missing:
            raise RuntimeError(
                f"Interactive browser login binaries missing in environment: {', '.join(missing)}"
            )
        assert xvfb and openbox and x11vnc and chromium
        return {
            "xvfb": xvfb,
            "openbox": openbox,
            "x11vnc": x11vnc,
            "chromium": chromium,
        }

    @staticmethod
    async def _wait_for_path(path: Path, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists():
                return True
            await asyncio.sleep(0.1)
        return False

    @staticmethod
    async def _wait_for_tcp(host: str, port: int, timeout: float = 6.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                reader, writer = await asyncio.open_connection(host, port)
                writer.close()
                await writer.wait_closed()
                return True
            except OSError:
                await asyncio.sleep(0.15)
        return False

    def _spawn(self, cmd: list[str], env: dict[str, str]) -> subprocess.Popen[Any]:
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self._procs.append(proc)
        return proc

    @staticmethod
    def _collect_target_pids_and_pgids(root_pids: set[int]) -> tuple[set[int], set[int]]:
        """Collect all descendant PIDs, matching session PIDs, and their PGIDs before killing parents."""
        proc_root = Path("/proc")
        if not proc_root.is_dir():
            return set(root_pids), set(root_pids)

        self_pid = os.getpid()
        children_map: dict[int, list[int]] = {}
        pid_to_pgrp: dict[int, int] = {}
        matched_pids: set[int] = set(root_pids)

        profile_bytes = str(PROFILE_DIR).encode("utf-8")
        marker = b"WT_LOGIN_SESSION=1"

        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == self_pid:
                continue
            try:
                stat_raw = (entry / "stat").read_text(errors="replace")
                rparen = stat_raw.rfind(")")
                if rparen == -1:
                    continue
                fields = stat_raw[rparen + 2 :].split()
                ppid = int(fields[1])
                pgrp = int(fields[2])
                children_map.setdefault(ppid, []).append(pid)
                pid_to_pgrp[pid] = pgrp
            except (OSError, ValueError, IndexError):
                continue

            try:
                cmdline = (entry / "cmdline").read_bytes()
                if profile_bytes in cmdline:
                    matched_pids.add(pid)
                    continue
            except OSError:
                pass

            try:
                environ = (entry / "environ").read_bytes()
                if marker in environ.split(b"\x00"):
                    matched_pids.add(pid)
            except OSError:
                pass

        # BFS across process parent-child tree starting from all root/matched PIDs
        all_pids: set[int] = set()
        queue = list(matched_pids)
        while queue:
            cur = queue.pop()
            if cur in all_pids or cur == self_pid:
                continue
            all_pids.add(cur)
            for child in children_map.get(cur, ()):
                if child not in all_pids:
                    queue.append(child)

        all_pgids = {pid_to_pgrp[p] for p in all_pids if p in pid_to_pgrp and pid_to_pgrp[p] > 1}
        all_pgids.update(p for p in root_pids if p > 1)
        return all_pids, all_pgids

    def _kill_all_procs(self) -> None:
        root_pids = {proc.pid for proc in self._procs if proc.pid > 1}
        all_pids, all_pgids = self._collect_target_pids_and_pgids(root_pids)

        for pgid in all_pgids:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(pgid, signal.SIGTERM)
        for pid in all_pids:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.kill(pid, signal.SIGTERM)

        deadline = time.monotonic() + 1.0
        for proc in reversed(self._procs):
            if proc.poll() is not None:
                continue
            remaining = max(0.05, deadline - time.monotonic())
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=remaining)

        # Re-snapshot in case any helper forked before SIGTERM took effect, then SIGKILL all
        extra_pids, extra_pgids = self._collect_target_pids_and_pgids(root_pids | all_pids)
        all_pids |= extra_pids
        all_pgids |= extra_pgids

        for pgid in all_pgids:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(pgid, signal.SIGKILL)
        for pid in all_pids:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.kill(pid, signal.SIGKILL)

        for proc in self._procs:
            with contextlib.suppress(Exception):
                proc.wait(timeout=0.5)

        self._procs.clear()
        shutil.rmtree(PROFILE_DIR, ignore_errors=True)
        Path("/tmp/.X99-lock").unlink(missing_ok=True)
        Path("/tmp/.X11-unix/X99").unlink(missing_ok=True)

    async def start_session(self) -> dict[str, Any]:
        async with self._lock:
            if self._status in {"starting", "ready"} and self._token:
                return {
                    "token": self._token,
                    "ws_path": f"/ws/vnc/{self._token}",
                    **self.get_status(),
                }

            await self._cleanup_locked(new_status="starting", error=None)
            bins = self._find_binaries()

            # Free local RapidOCR memory before launching Chromium on low-memory hosts
            self.ocr_router.unload_local()
            gc.collect()

            Path("/tmp/.X99-lock").unlink(missing_ok=True)
            Path("/tmp/.X11-unix/X99").unlink(missing_ok=True)
            shutil.rmtree(PROFILE_DIR, ignore_errors=True)
            PROFILE_DIR.mkdir(parents=True, exist_ok=True)

            env = os.environ.copy()
            env["DISPLAY"] = X_DISPLAY
            env["WT_LOGIN_SESSION"] = "1"

            self._token = secrets.token_urlsafe(24)
            self._status = "starting"
            self._error = None
            timeout_sec = self.settings.login_timeout_seconds
            self._expires_at = time.monotonic() + timeout_sec

            try:
                self._spawn(
                    [bins["xvfb"], X_DISPLAY, "-screen", "0", "900x800x16", "-nolisten", "tcp"],
                    env=env,
                )
                if not await self._wait_for_path(Path("/tmp/.X11-unix/X99"), timeout=6.0):
                    raise RuntimeError("Xvfb failed to create X11 display socket.")

                self._spawn([bins["openbox"]], env=env)
                await asyncio.sleep(0.25)

                self._spawn(
                    [
                        bins["chromium"],
                        f"--app={NAVER_LOGIN_URL}",
                        "--window-size=900,800",
                        "--window-position=0,0",
                        f"--remote-debugging-port={CDP_PORT}",
                        "--remote-debugging-address=127.0.0.1",
                        f"--user-data-dir={PROFILE_DIR}",
                        "--no-sandbox",
                        "--disable-gpu",
                        "--disable-dev-shm-usage",
                        "--disable-extensions",
                        "--disable-sync",
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--noerrdialogs",
                        "--disable-background-networking",
                        "--renderer-process-limit=1",
                        "--lang=ko-KR",
                    ],
                    env=env,
                )

                self._spawn(
                    [
                        bins["x11vnc"],
                        "-display",
                        X_DISPLAY,
                        "-rfbport",
                        str(VNC_PORT),
                        "-localhost",
                        "-nopw",
                        "-forever",
                        "-shared",
                        "-noxdamage",
                        "-wait",
                        "30",
                        "-defer",
                        "30",
                    ],
                    env=env,
                )

                if not await self._wait_for_tcp("127.0.0.1", VNC_PORT, timeout=7.0):
                    raise RuntimeError("x11vnc failed to start on localhost:5900.")

                self._status = "ready"
                self._poller_task = asyncio.create_task(
                    self._poll_cdp_cookies(self._token), name="naver-cdp-poller"
                )
                self._timeout_task = asyncio.create_task(
                    self._timeout_watchdog(self._token, timeout_sec), name="naver-login-timeout"
                )

                return {
                    "token": self._token,
                    "ws_path": f"/ws/vnc/{self._token}",
                    **self.get_status(),
                }
            except Exception as exc:
                await self._cleanup_locked(new_status="error", error=str(exc))
                raise

    async def _cleanup_locked(self, *, new_status: str, error: Optional[str]) -> None:
        current = asyncio.current_task()
        if self._poller_task and self._poller_task is not current and not self._poller_task.done():
            self._poller_task.cancel()
        if self._timeout_task and self._timeout_task is not current and not self._timeout_task.done():
            self._timeout_task.cancel()
        self._poller_task = None
        self._timeout_task = None

        await asyncio.to_thread(self._kill_all_procs)
        self._token = None
        self._expires_at = 0.0
        self._status = new_status
        self._error = error

    async def cancel_session(self) -> dict[str, Any]:
        async with self._lock:
            if self._status in {"starting", "ready"}:
                await self._cleanup_locked(new_status="cancelled", error=None)
            return self.get_status()

    async def shutdown(self) -> None:
        async with self._lock:
            await self._cleanup_locked(new_status="idle", error=None)

    async def _timeout_watchdog(self, token: str, timeout_sec: int) -> None:
        try:
            await asyncio.sleep(timeout_sec)
            async with self._lock:
                if self._token == token and self._status in {"starting", "ready"}:
                    await self._cleanup_locked(
                        new_status="error",
                        error=f"Login session timed out after {timeout_sec} seconds.",
                    )
        except asyncio.CancelledError:
            return

    async def _fetch_cookies_via_cdp(self) -> tuple[list[dict[str, Any]], str]:
        async with httpx.AsyncClient(timeout=2.0) as client:
            ver_resp = await client.get(f"http://127.0.0.1:{CDP_PORT}/json/version")
            ver_resp.raise_for_status()
            ver = ver_resp.json()
            browser_ws = ver.get("webSocketDebuggerUrl")
            user_agent = str(ver.get("User-Agent") or DEFAULT_USER_AGENT)
            # Strip HeadlessChrome marker if ever present
            user_agent = user_agent.replace("HeadlessChrome/", "Chrome/")

            # Try browser-level Storage.getCookies first
            if browser_ws:
                try:
                    async with websockets.connect(browser_ws, open_timeout=2, close_timeout=1) as ws:
                        await ws.send(json.dumps({"id": 1, "method": "Storage.getCookies"}))
                        raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
                        msg = json.loads(raw)
                        cookies = (msg.get("result") or {}).get("cookies")
                        if isinstance(cookies, list):
                            return cookies, user_agent
                except Exception:
                    pass

            # Fallback: first page target Network.getAllCookies
            list_resp = await client.get(f"http://127.0.0.1:{CDP_PORT}/json/list")
            list_resp.raise_for_status()
            targets = list_resp.json()
            for t in targets:
                if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                    async with websockets.connect(
                        t["webSocketDebuggerUrl"], open_timeout=2, close_timeout=1
                    ) as ws:
                        await ws.send(json.dumps({"id": 2, "method": "Network.getAllCookies"}))
                        raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
                        msg = json.loads(raw)
                        cookies = (msg.get("result") or {}).get("cookies") or []
                        return cookies, user_agent

        return [], DEFAULT_USER_AGENT

    async def _poll_cdp_cookies(self, token: str) -> None:
        try:
            while True:
                await asyncio.sleep(1.5)
                if self._token != token or self._status not in {"starting", "ready"}:
                    return
                try:
                    cookies, user_agent = await self._fetch_cookies_via_cdp()
                except Exception:
                    continue

                naver_cookies = [
                    {
                        "name": c.get("name"),
                        "value": c.get("value"),
                        "domain": c.get("domain"),
                        "path": c.get("path", "/"),
                        "expires": c.get("expires"),
                        "httpOnly": bool(c.get("httpOnly", False)),
                        "secure": bool(c.get("secure", False)),
                    }
                    for c in cookies
                    if str(c.get("domain") or "").lower().endswith("naver.com")
                    and c.get("name")
                    and c.get("value") is not None
                ]

                cookie_names = {c["name"] for c in naver_cookies if c["value"]}
                if "NID_AUT" in cookie_names and "NID_SES" in cookie_names:
                    self.db.save_naver_session(naver_cookies, user_agent)
                    logger.info(
                        "Captured %d Naver session cookies via CDP; closing browser.",
                        len(naver_cookies),
                    )
                    async with self._lock:
                        if self._token == token:
                            await self._cleanup_locked(new_status="completed", error=None)
                    return
        except asyncio.CancelledError:
            return

    async def proxy_vnc_websocket(self, websocket: WebSocket, token: str) -> None:
        if not token or token != self._token or self._status not in {"starting", "ready"}:
            await websocket.close(code=4403)
            return

        requested_proto = websocket.headers.get("sec-websocket-protocol", "")
        subproto = "binary" if "binary" in [p.strip().lower() for p in requested_proto.split(",")] else None
        await websocket.accept(subprotocol=subproto)

        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", VNC_PORT)
        except OSError as exc:
            logger.warning("Failed to connect to local VNC server: %s", exc)
            await websocket.close(code=1011)
            return

        async def ws_to_tcp() -> None:
            try:
                while True:
                    data = await websocket.receive_bytes()
                    writer.write(data)
                    await writer.drain()
            except (WebSocketDisconnect, Exception):
                pass

        async def tcp_to_ws() -> None:
            try:
                while True:
                    chunk = await reader.read(65536)
                    if not chunk:
                        break
                    await websocket.send_bytes(chunk)
            except Exception:
                pass

        t1 = asyncio.create_task(ws_to_tcp())
        t2 = asyncio.create_task(tcp_to_ws())
        try:
            _done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            for p in pending:
                p.cancel()
        finally:
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()
            with contextlib.suppress(Exception):
                await websocket.close()
