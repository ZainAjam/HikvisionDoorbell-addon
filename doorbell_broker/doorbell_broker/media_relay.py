"""Away media relay: go2rtc WebRTC video signaling proxy and WSS-to-ISAPI two-way audio bridge."""

import asyncio
import json
import os
import secrets
import shutil
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import quote

import aiohttp
from aiohttp import WSMsgType, web

from . import sound
from .audio import BASE as AUDIO_BASE, _read_headers
from .isapi import Doorbell, DoorbellError, xml_value

DEFAULT_GO2RTC_BINARY = "/usr/local/bin/go2rtc"
DEFAULT_GO2RTC_WEBRTC_URL = "http://127.0.0.1:1984/api/webrtc?src=doorbell"
DEFAULT_GO2RTC_TS_URL = "http://127.0.0.1:1984/api/stream.ts?src=doorbell"
DEFAULT_STUN_URLS = (
    "stun:stun.l.google.com:19302",
    "stun:stun1.l.google.com:19302",
)


class RelayError(Exception):
    """Raised when the WebRTC media relay cannot handle a request."""


def _detect_lan_ip():
    """Best-effort local LAN IP discovery without transmitting any network traffic."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        return ip if ip and not ip.startswith("127.") else ""
    except OSError:
        return ""
    finally:
        sock.close()


class Go2RtcRelay:
    """Manages an internal go2rtc process for on-demand H.264 RTSP-to-WebRTC passthrough."""

    def __init__(
        self,
        data_dir,
        doorbell_host="",
        doorbell_user="",
        doorbell_password="",
        video_channel="102",
        webrtc_public_host="",
        turn_url="",
        turn_username="",
        turn_password="",
        binary_path=None,
        webrtc_endpoint=None,
        stream_ts_endpoint=None,
        log_fn=None,
    ):
        self.data_dir = Path(data_dir)
        self.doorbell_host = (doorbell_host or "").strip()
        self.doorbell_user = (doorbell_user or "").strip()
        self.doorbell_password = doorbell_password or ""
        self.video_channel = (video_channel or "102").strip() or "102"
        self.webrtc_public_host = (webrtc_public_host or "").strip()
        self.turn_url = (turn_url or "").strip()
        self.turn_username = (turn_username or "").strip()
        self.turn_password = turn_password or ""
        self._binary_path = binary_path
        self._webrtc_endpoint = (webrtc_endpoint or "").strip()
        self._stream_ts_endpoint = (stream_ts_endpoint or "").strip()
        self._log = log_fn or (lambda msg: print(msg, flush=True))

        self._proc = None
        self.available = bool(self._webrtc_endpoint or self._stream_ts_endpoint)
        self._video_tokens = {}
        self.config_path = self.data_dir / "go2rtc.yaml"

    def client_ice_servers(self):
        servers = [{"urls": url} for url in DEFAULT_STUN_URLS]
        if self.turn_url:
            entry = {"urls": self.turn_url}
            if self.turn_username:
                entry["username"] = self.turn_username
            if self.turn_password:
                entry["credential"] = self.turn_password
            servers.append(entry)
        return servers

    def build_config(self):
        candidates = ["stun:8555"]
        if self.webrtc_public_host:
            host_only = self.webrtc_public_host.split(":")[0].strip()
            if host_only:
                candidates.append(f"{host_only}:8555")
        lan_ip = _detect_lan_ip()
        if lan_ip:
            candidate = f"{lan_ip}:8555"
            if candidate not in candidates:
                candidates.append(candidate)

        ice_servers = [{"urls": list(DEFAULT_STUN_URLS)}]
        if self.turn_url:
            turn_entry = {"urls": [self.turn_url]}
            if self.turn_username:
                turn_entry["username"] = self.turn_username
            if self.turn_password:
                turn_entry["credential"] = self.turn_password
            ice_servers.append(turn_entry)

        streams = {}
        if self.doorbell_host and self.doorbell_user and self.doorbell_password:
            host_only = self.doorbell_host.split(":")[0].strip()
            user_q = quote(self.doorbell_user, safe="")
            pass_q = quote(self.doorbell_password, safe="")
            rtsp = f"rtsp://{user_q}:{pass_q}@{host_only}:554/Streaming/Channels/{self.video_channel}#video=copy"
            streams["doorbell"] = [rtsp]

        return {
            "api": {"listen": "127.0.0.1:1984"},
            "rtsp": {"listen": ""},
            "webrtc": {
                "listen": ":8555",
                "candidates": candidates,
                "ice_servers": ice_servers,
            },
            "streams": streams,
        }

    def _find_binary(self):
        if self._binary_path:
            return self._binary_path if Path(self._binary_path).is_file() else None
        if Path(DEFAULT_GO2RTC_BINARY).is_file():
            return DEFAULT_GO2RTC_BINARY
        return shutil.which("go2rtc")

    def start(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        # JSON is valid YAML 1.2 and safely escapes arbitrary password characters.
        self.config_path.write_text(json.dumps(self.build_config(), indent=2), encoding="utf-8")
        try:
            os.chmod(self.config_path, 0o600)
        except OSError:
            pass

        if self._webrtc_endpoint or self._stream_ts_endpoint:
            self.available = True
            return

        if not (self.doorbell_host and self.doorbell_user and self.doorbell_password):
            self._log("go2rtc relay idle: doorbell credentials not configured.")
            self.available = False
            return

        binary = self._find_binary()
        if not binary:
            self._log("go2rtc binary not found; WebRTC video relay disabled.")
            self.available = False
            return

        try:
            self._proc = subprocess.Popen(
                [binary, "-config", str(self.config_path)],
                stdout=None,
                stderr=None,
            )
            self.available = True
            self._log(f"Started go2rtc relay (pid {self._proc.pid}, video channel {self.video_channel})")
        except OSError as exc:
            self._log(f"Failed to start go2rtc: {exc}")
            self.available = False

    def stop(self):
        proc, self._proc = self._proc, None
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        if not (self._webrtc_endpoint or self._stream_ts_endpoint):
            self.available = False

    def _prune_video_tokens(self):
        now = time.monotonic()
        expired = [tok for tok, (_dev, exp) in self._video_tokens.items() if exp <= now]
        for tok in expired:
            self._video_tokens.pop(tok, None)

    def issue_video_token(self, device_id, ttl_seconds=30):
        self._prune_video_tokens()
        token = secrets.token_urlsafe(24)
        self._video_tokens[token] = (device_id, time.monotonic() + ttl_seconds)
        return token

    def validate_video_token(self, token):
        if not token:
            return None
        self._prune_video_tokens()
        entry = self._video_tokens.get(token)
        return entry[0] if entry else None

    async def stream_ts(self, request):
        if not self.available:
            return web.json_response({"error": "Video relay is not running on this broker."}, status=503)
        if self._proc is not None and self._proc.poll() is not None:
            self.available = False
            return web.json_response({"error": "Video relay process exited unexpectedly."}, status=503)
        endpoint = self._stream_ts_endpoint or DEFAULT_GO2RTC_TS_URL
        timeout = aiohttp.ClientTimeout(connect=6, sock_read=30, total=None)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(endpoint) as resp:
                    if resp.status >= 300:
                        return web.json_response(
                            {"error": f"go2rtc returned HTTP {resp.status}"}, status=502
                        )
                    out = web.StreamResponse(
                        status=200,
                        headers={
                            "Content-Type": "video/mp2t",
                            "Cache-Control": "no-store, no-cache",
                            "X-Accel-Buffering": "no",
                        },
                    )
                    await out.prepare(request)
                    async for chunk in resp.content.iter_chunked(8192):
                        if chunk:
                            await out.write(chunk)
                    await out.write_eof()
                    return out
        except (ConnectionResetError, asyncio.CancelledError):
            return web.Response(status=499)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            return web.json_response({"error": f"Could not reach go2rtc stream: {exc}"}, status=502)

    async def exchange_sdp(self, offer_sdp):
        if not self.available:
            raise RelayError("WebRTC relay is not running on this broker.")
        if self._proc is not None and self._proc.poll() is not None:
            self.available = False
            raise RelayError("WebRTC relay process exited unexpectedly.")
        endpoint = self._webrtc_endpoint or DEFAULT_GO2RTC_WEBRTC_URL
        timeout = aiohttp.ClientTimeout(total=12)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    endpoint,
                    data=offer_sdp.encode("utf-8"),
                    headers={"Content-Type": "application/sdp"},
                ) as resp:
                    text = await resp.text(errors="replace")
                    if resp.status >= 300:
                        raise RelayError(text.strip() or f"go2rtc returned HTTP {resp.status}")
                    return text
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise RelayError(f"Could not reach go2rtc relay: {exc}") from exc


class AudioRelayBridge:
    """Bridges a Bearer-authenticated WebSocket to the doorbell's ISAPI TwoWayAudio channel."""

    def __init__(self, watcher, log_fn=None):
        self.watcher = watcher
        self._log = log_fn or (lambda msg: print(msg, flush=True))
        self._lock = asyncio.Lock()
        self._active_ws = None

    async def _connect_isapi_audio(self, doorbell, method, path):
        host, _, port = doorbell.host.partition(":")
        challenge = None
        for _attempt in range(2):
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, int(port or 80)), 4)
            lines = [f"{method} {path} HTTP/1.1", f"Host: {doorbell.host}"]
            if challenge:
                lines.append(f"Authorization: {doorbell.authorization(challenge, method, path)}")
            if method == "PUT":
                lines += ["Content-Type: application/octet-stream", "Content-Length: 0"]
            lines.append("Connection: keep-alive")
            writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
            await writer.drain()
            status, headers = await asyncio.wait_for(_read_headers(reader), 6)
            parts = status.split()
            code = parts[1] if len(parts) > 1 else ""
            if code == "200":
                return reader, writer
            writer.close()
            if code != "401":
                raise DoorbellError(status)
            if challenge:
                raise doorbell.block_login()
            challenge = headers.get("www-authenticate")
        raise doorbell.block_login()

    async def handle_websocket(self, request, device):
        ws = web.WebSocketResponse(heartbeat=20.0)
        await ws.prepare(request)

        if not self.watcher.is_configured:
            await ws.send_json({"type": "error", "message": "Doorbell is not configured on the broker."})
            await ws.close()
            return ws

        # Close any stale relay session so the new caller gets the doorbell's audio channel.
        prev = self._active_ws
        if prev is not None and not prev.closed:
            await prev.close(message=b"replaced")
        self._active_ws = ws

        async with self._lock:
            self.watcher.acquire_media_hold()
            writers = []
            tasks = []
            channel = None
            try:
                async with Doorbell(
                    self.watcher.doorbell_host,
                    self.watcher.doorbell_user,
                    self.watcher.doorbell_password,
                ) as doorbell:
                    channels_xml = await doorbell.request("GET", f"{AUDIO_BASE}/channels")
                    channel = xml_value(channels_xml, "id") or "1"
                    codec = xml_value(channels_xml, "audioCompressionType") or "G.711ulaw"
                    try:
                        await doorbell.close_two_way_audio(channel)
                    except DoorbellError:
                        pass
                    opened_xml = await doorbell.request("PUT", f"{AUDIO_BASE}/channels/{channel}/open")
                    session_id = xml_value(opened_xml, "sessionId")
                    query = f"?sessionId={session_id}" if session_id else ""
                    path = f"{AUDIO_BASE}/channels/{channel}/audioData{query}"

                    get_reader, get_writer = await self._connect_isapi_audio(doorbell, "GET", path)
                    writers.append(get_writer)
                    put_reader, put_writer = await self._connect_isapi_audio(doorbell, "PUT", path)
                    writers.append(put_writer)
                    # Keep reference so garbage collection doesn't complain.
                    _ = put_reader

                    await ws.send_json({"type": "ready", "codec": codec, "rate": sound.RATE, "block": sound.BLOCK})
                    self._log(f"Audio relay opened for {device['name']} (channel {channel}, {codec})")

                    async def door_to_ws():
                        while not ws.closed:
                            chunk = await get_reader.read(sound.BLOCK)
                            if not chunk:
                                break
                            await ws.send_bytes(chunk)

                    async def ws_to_door():
                        async for msg in ws:
                            if msg.type == WSMsgType.BINARY and msg.data:
                                put_writer.write(msg.data)
                                await put_writer.drain()
                            elif msg.type == WSMsgType.TEXT:
                                try:
                                    payload = json.loads(msg.data)
                                except ValueError:
                                    continue
                                if payload.get("type") == "ping":
                                    await ws.send_json({"type": "pong"})
                            elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                                break

                    tasks = [
                        asyncio.create_task(door_to_ws()),
                        asyncio.create_task(ws_to_door()),
                    ]
                    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, *done, return_exceptions=True)
            except (DoorbellError, OSError, asyncio.TimeoutError) as exc:
                self._log(f"Audio relay failed for {device['name']}: {exc}")
                if not ws.closed:
                    try:
                        await ws.send_json({"type": "error", "message": str(exc)})
                    except ConnectionError:
                        pass
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                for writer in writers:
                    writer.close()
                if channel:
                    try:
                        async with Doorbell(
                            self.watcher.doorbell_host,
                            self.watcher.doorbell_user,
                            self.watcher.doorbell_password,
                        ) as closer:
                            await closer.close_two_way_audio(channel)
                    except DoorbellError as exc:
                        self._log(f"Audio relay close failed: {exc}")
                self.watcher.release_media_hold()
                if self._active_ws is ws:
                    self._active_ws = None
                if not ws.closed:
                    await ws.close()
                self._log(f"Audio relay closed for {device['name']}")
        return ws
