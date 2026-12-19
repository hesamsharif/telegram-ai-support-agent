"""Tunnel helpers: Cloudflare Worker WebSocket Relay (primary) and Quick Tunnel (fallback)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import shutil
from pathlib import Path
from typing import Any

import httpx
import websockets

logger = logging.getLogger(__name__)

_TRYCLOUDFLARE_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE)
_CHUNK_SIZE = 256 * 1024


def _force_abort_ws(ws: Any) -> None:
    """Force-abort a WebSocket transport immediately without raising."""
    if ws is None:
        return
    transport = getattr(ws, "transport", None)
    if transport is not None and hasattr(transport, "abort"):
        try:
            transport.abort()
            return
        except Exception:
            pass
    close_fn = getattr(ws, "close", None)
    if callable(close_fn):
        try:
            res = close_fn()
            if asyncio.iscoroutine(res):
                asyncio.create_task(res)
        except Exception:
            pass


class CloudflareWorkerRelay:
    """Connects local FastAPI server to a deployed Cloudflare Worker + Durable Object over WSS."""

    def __init__(
        self,
        public_url: str,
        relay_secret: str,
        local_base_url: str,
        *,
        health_check_interval: float = 60.0,
        health_retry_delay: float = 15.0,
    ) -> None:
        self.public_url = public_url.rstrip("/")
        self.relay_secret = relay_secret
        self.local_base_url = local_base_url.rstrip("/")
        self.health_check_interval = health_check_interval
        self.health_retry_delay = health_retry_delay
        ws_scheme = "wss://" if self.public_url.startswith("https://") else "ws://"
        host_part = self.public_url.replace("https://", "").replace("http://", "")
        self.ws_url = f"{ws_scheme}{host_part}/_tunnel"

        self._stop_event = asyncio.Event()
        self._connected_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._watchdog_task: asyncio.Task[None] | None = None
        self._conn_task: asyncio.Task[None] | None = None
        self._current_ws: Any | None = None
        self._http: httpx.AsyncClient | None = None

    async def start(self, timeout: float = 20.0) -> str:
        """Start background relay loop and wait for initial WebSocket connection."""
        self._http = httpx.AsyncClient(base_url=self.local_base_url, timeout=90.0)
        self._task = asyncio.create_task(self._run_loop())
        await asyncio.wait_for(self._connected_event.wait(), timeout=timeout)
        self._watchdog_task = asyncio.create_task(self._health_watchdog_loop())
        return self.public_url

    async def stop(self) -> None:
        """Stop relay loop, health watchdog, and close HTTP client."""
        self._stop_event.set()
        _force_abort_ws(self._current_ws)
        for task in (self._watchdog_task, self._conn_task, self._task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except Exception:
                    pass
        if self._http is not None:
            await self._http.aclose()
        self._watchdog_task = None
        self._conn_task = None
        self._task = None
        self._current_ws = None
        self._http = None

    async def _health_watchdog_loop(self) -> None:
        """Periodically verify public /health returns 200; force reconnect on repeated 503/offline."""
        health_url = f"{self.public_url}/health"
        async with httpx.AsyncClient(timeout=10.0) as probe_client:
            while not self._stop_event.is_set():
                await asyncio.sleep(self.health_check_interval)
                if self._stop_event.is_set():
                    break
                try:
                    resp = await probe_client.get(health_url)
                    status_code = resp.status_code
                except Exception as exc:
                    logger.debug("Cloudflare public /health probe error (%s)", exc)
                    continue

                if status_code == 200:
                    continue

                await asyncio.sleep(self.health_retry_delay)
                if self._stop_event.is_set():
                    break
                try:
                    retry_resp = await probe_client.get(health_url)
                    retry_status = retry_resp.status_code
                except Exception as exc:
                    logger.debug("Cloudflare public /health retry probe error (%s)", exc)
                    continue

                if retry_status != 200 and not self._stop_event.is_set():
                    logger.warning(
                        "Cloudflare relay public /health returned %s twice; forcing WebSocket reconnect",
                        retry_status,
                    )
                    _force_abort_ws(self._current_ws)
                    if self._conn_task is not None and not self._conn_task.done():
                        self._conn_task.cancel()

    async def _connect_once(self) -> None:
        async with websockets.connect(
            self.ws_url,
            additional_headers={"X-Relay-Secret": self.relay_secret},
            max_size=2 * 1024 * 1024,
            open_timeout=15,
            close_timeout=5,
            ping_interval=20,
            ping_timeout=20,
        ) as ws:
            self._current_ws = ws
            logger.info("Cloudflare Worker Relay connected to %s", self.ws_url)
            self._connected_event.set()
            send_lock = asyncio.Lock()
            inflight: dict[str, dict[str, Any]] = {}

            async def _safe_ws_send(payload: str, timeout: float = 15.0) -> None:
                await asyncio.wait_for(send_lock.acquire(), timeout=timeout)
                try:
                    await asyncio.wait_for(ws.send(payload), timeout=timeout)
                finally:
                    send_lock.release()

            async def _heartbeat_loop() -> None:
                try:
                    while not self._stop_event.is_set():
                        await asyncio.sleep(15)
                        await _safe_ws_send(json.dumps({"type": "ping"}), timeout=10.0)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Cloudflare Worker Relay heartbeat failed (%s); aborting socket...", exc)
                    _force_abort_ws(ws)

            heartbeat_task = asyncio.create_task(_heartbeat_loop())

            async def _handle_request(req_id: str, meta: dict[str, Any], body_bytes: bytes) -> None:
                assert self._http is not None
                try:
                    resp = await self._http.request(
                        method=meta["method"],
                        url=meta["path"],
                        headers=meta["headers"],
                        content=body_bytes,
                    )
                    await _safe_ws_send(
                        json.dumps(
                            {
                                "type": "res_start",
                                "id": req_id,
                                "status": resp.status_code,
                                "headers": list(resp.headers.multi_items()),
                            }
                        )
                    )
                    raw = resp.content
                    for off in range(0, len(raw), _CHUNK_SIZE):
                        b64 = base64.b64encode(raw[off : off + _CHUNK_SIZE]).decode("ascii")
                        await _safe_ws_send(json.dumps({"type": "res_chunk", "id": req_id, "data": b64}))
                    await _safe_ws_send(json.dumps({"type": "res_end", "id": req_id}))
                except Exception as exc:
                    try:
                        await _safe_ws_send(
                            json.dumps({"type": "res_error", "id": req_id, "message": str(exc)}),
                            timeout=5.0,
                        )
                    except Exception:
                        _force_abort_ws(ws)

            try:
                while not self._stop_event.is_set():
                    try:
                        raw_msg = await asyncio.wait_for(ws.recv(), timeout=45.0)
                    except asyncio.TimeoutError:
                        raise TimeoutError("No heartbeat pong or frame received from Cloudflare relay in 45s")
                    except websockets.exceptions.ConnectionClosed as exc:
                        raise ConnectionError(f"Relay WebSocket closed ({exc.code})") from exc
                    if isinstance(raw_msg, bytes):
                        continue
                    msg = json.loads(raw_msg)
                    mtype = msg.get("type")
                    req_id = str(msg.get("id") or "")
                    if mtype == "pong":
                        if msg.get("active") is False:
                            raise ConnectionError("Relay reported detached origin socket")
                    elif mtype == "req_start":
                        inflight[req_id] = {
                            "method": msg.get("method", "GET"),
                            "path": msg.get("path", "/"),
                            "headers": msg.get("headers") or [],
                            "chunks": [],
                        }
                    elif mtype == "req_chunk":
                        entry = inflight.get(req_id)
                        if entry and msg.get("data"):
                            entry["chunks"].append(base64.b64decode(msg["data"]))
                    elif mtype == "req_end":
                        entry = inflight.pop(req_id, None)
                        if entry:
                            body_bytes = b"".join(entry["chunks"])
                            asyncio.create_task(_handle_request(req_id, entry, body_bytes))
            finally:
                if self._current_ws is ws:
                    self._current_ws = None
                heartbeat_task.cancel()
                try:
                    await heartbeat_task
                except Exception:
                    pass

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._conn_task = asyncio.create_task(self._connect_once())
                await self._conn_task
            except asyncio.CancelledError:
                if self._stop_event.is_set():
                    raise
                logger.warning("Cloudflare Worker Relay reconnect forced by health watchdog; reconnecting in 2s...")
                await asyncio.sleep(2)
            except Exception as exc:
                logger.warning("Cloudflare Worker Relay disconnected (%s); reconnecting in 3s...", exc)
                await asyncio.sleep(3)
            finally:
                self._conn_task = None


def find_cloudflared_binary() -> str:
    """Locate cloudflared.exe in local project bin/ or system PATH."""
    candidates = [
        Path("bin/cloudflared.exe"),
        Path(__file__).resolve().parent.parent / "bin" / "cloudflared.exe",
        Path("bin/cloudflared"),
        Path(__file__).resolve().parent.parent / "bin" / "cloudflared",
    ]
    for c in candidates:
        if c.exists() and c.is_file():
            return str(c.resolve())
    found = shutil.which("cloudflared")
    if found:
        return found
    raise FileNotFoundError(
        "cloudflared binary not found in ./bin/cloudflared.exe or PATH."
    )


class CloudflareQuickTunnel:
    """Manages a `cloudflared tunnel --url ...` subprocess and extracts its HTTPS URL."""

    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._drain_task: asyncio.Task[None] | None = None
        self.public_url: str = ""

    async def start(self, local_url: str, timeout: float = 35.0) -> str:
        """Start cloudflared quick tunnel and wait for the public trycloudflare.com HTTPS URL."""
        exe = find_cloudflared_binary()
        logger.info("Starting Cloudflare Quick Tunnel for %s via %s", local_url, exe)
        self._proc = await asyncio.create_subprocess_exec(
            exe,
            "tunnel",
            "--url",
            local_url,
            "--no-autoupdate",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        url_future: asyncio.Future[str] = asyncio.get_running_loop().create_future()

        async def _drain_stream(stream: asyncio.StreamReader | None) -> None:
            if stream is None:
                return
            while True:
                line_bytes = await stream.readline()
                if not line_bytes:
                    break
                line = line_bytes.decode("utf-8", errors="replace").strip()
                if not url_future.done():
                    match = _TRYCLOUDFLARE_RE.search(line)
                    if match:
                        url_future.set_result(match.group(0))

        drain_err = asyncio.create_task(_drain_stream(self._proc.stderr))
        drain_out = asyncio.create_task(_drain_stream(self._proc.stdout))
        self._drain_task = asyncio.gather(drain_err, drain_out)  # type: ignore[assignment]

        try:
            self.public_url = await asyncio.wait_for(url_future, timeout=timeout)
            logger.info("Cloudflare Quick Tunnel ready: %s", self.public_url)
            return self.public_url
        except Exception:
            await self.stop()
            raise

    async def stop(self) -> None:
        """Terminate cloudflared subprocess and background drain tasks."""
        if self._proc is not None and self._proc.returncode is None:
            try:
                self._proc.terminate()
                await asyncio.wait_for(self._proc.wait(), timeout=5.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
        if self._drain_task is not None and not self._drain_task.done():
            self._drain_task.cancel()
        self._proc = None
        self._drain_task = None
