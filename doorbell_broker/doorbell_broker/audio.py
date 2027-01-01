"""One ISAPI two-way audio session with the door station.

Audio is measured and passed on, never stored.
"""

import asyncio
import time
from array import array
from collections import deque

from . import sound
from .isapi import DoorbellError, xml_value

BASE = "/ISAPI/System/TwoWayAudio"

# What is sent to the door:
#   none     no upload connection at all (listen only)
#   silence  a connection carrying silence
#   voice    the microphone, only while a voice is heard (hands-free)
#   open     the microphone all the time
UPLINK_MODES = ("none", "silence", "voice", "open")


async def _read_headers(reader):
    lines = []
    while True:
        line = await reader.readline()
        if not line:
            raise DoorbellError("the doorbell closed the audio connection")
        line = line.decode("latin-1").rstrip("\r\n")
        if not line:
            break
        lines.append(line)
    headers = {k.strip().lower(): v.strip() for k, _, v in (x.partition(":") for x in lines[1:])}
    return lines[0], headers


class AudioSession:
    def __init__(self, doorbell, log, uplink="voice", beeps=True, on_door_audio=None):
        if uplink not in UPLINK_MODES:
            raise ValueError(f"unknown uplink mode {uplink}")
        self.doorbell, self.log = doorbell, log
        self.uplink, self.beeps = uplink, beeps
        self.on_door_audio = on_door_audio
        self._mic = deque(maxlen=10)  # 200 ms at most, so a backlog can't build up delay
        self._mic_pending = array("h")
        self._writers, self._tasks = [], []
        self._channel = None
        self._door_loud_at = 0.0
        self._counters = self._empty_counters()

    @staticmethod
    def _empty_counters():
        return {"door_peak": 0, "door_samples": 0, "mic_peak": 0, "sent_peak": 0}

    def take_levels(self):
        """Loudness and amount of audio since the last call."""
        levels, self._counters = self._counters, self._empty_counters()
        return levels

    def add_microphone(self, data):
        """16-bit 8 kHz samples from the person testing."""
        self._mic_pending.frombytes(data[: len(data) // 2 * 2])
        while len(self._mic_pending) >= sound.BLOCK:
            self._mic.append(self._mic_pending[: sound.BLOCK])
            del self._mic_pending[: sound.BLOCK]

    async def open(self, close_first=True):
        channels = await self.doorbell.request("GET", f"{BASE}/channels")
        channel = xml_value(channels, "id") or "1"
        codec = xml_value(channels, "audioCompressionType") or "G.711ulaw"
        self.codec = sound.Codec(codec)
        self.log(f"audio channel {channel}, {codec}, enabled={xml_value(channels, 'enabled')}")
        if close_first:
            try:
                await self.doorbell.request("PUT", f"{BASE}/channels/{channel}/close")
            except DoorbellError as error:
                self.log(f"close before open: {error}")
        opened = await self.doorbell.request("PUT", f"{BASE}/channels/{channel}/open")
        self._channel = channel
        session_id = xml_value(opened, "sessionId")
        path = f"{BASE}/channels/{channel}/audioData" + (f"?sessionId={session_id}" if session_id else "")
        self.log("audio channel opened")
        # Each direction runs on its own, so that a fault in one leaves the other working.
        self._tasks.append(asyncio.create_task(self._guard("door to us", self._listen(path))))
        if self.uplink != "none":
            self._tasks.append(asyncio.create_task(self._guard("us to door", self._talk(path))))

    async def _guard(self, direction, work):
        try:
            await work
        except asyncio.CancelledError:
            raise
        except Exception as error:  # reported in the run log
            self.log(f"{direction} stopped: {type(error).__name__}: {error}")

    async def _connect(self, method, path):
        host, _, port = self.doorbell.host.partition(":")
        challenge = None
        for _attempt in range(2):
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, int(port or 80)), 4)
            self._writers.append(writer)
            lines = [f"{method} {path} HTTP/1.1", f"Host: {self.doorbell.host}"]
            if challenge:
                lines.append(f"Authorization: {self.doorbell.authorization(challenge, method, path)}")
            if method == "PUT":
                # Hikvision expects a zero length, followed by raw audio on the same connection.
                lines += ["Content-Type: application/octet-stream", "Content-Length: 0"]
            lines.append("Connection: keep-alive")
            writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
            await writer.drain()
            status, headers = await asyncio.wait_for(_read_headers(reader), 6)
            parts = status.split()
            code = parts[1] if len(parts) > 1 else ""
            if code == "200":
                self.log(f"{method} audio connection accepted")
                return reader, writer
            writer.close()
            if code != "401":
                raise DoorbellError(status)
            if challenge:
                raise self.doorbell.block_login()
            challenge = headers.get("www-authenticate")
        raise self.doorbell.block_login()

    async def _listen(self, path):
        reader, _ = await self._connect("GET", path)
        last = time.monotonic()
        while True:
            data = await reader.read(sound.BLOCK)
            if not data:
                raise DoorbellError("the doorbell stopped sending sound")
            now = time.monotonic()
            if now - last > 2:
                self.log(f"door sound resumed after a {now - last:.1f} s pause")
            last = now
            pcm = self.codec.decode(data)
            top = sound.peak(pcm)
            if top > 3000:
                self._door_loud_at = now
            self._counters["door_peak"] = max(self._counters["door_peak"], top)
            self._counters["door_samples"] += len(pcm)
            if self.on_door_audio:
                self.on_door_audio(pcm.tobytes())

    async def _talk(self, path):
        _, writer = await self._connect("PUT", path)
        gate, boost = sound.VoiceGate(), sound.MicBoost()
        silence = array("h", bytes(sound.BLOCK * 2))
        started = time.monotonic()
        sent = 0
        while True:
            mic = self._mic.popleft() if self._mic else silence
            self._counters["mic_peak"] = max(self._counters["mic_peak"], sound.peak(mic))
            if self.beeps and sent < sound.RATE * 3:
                block = sound.beep(sent)
            elif self.uplink == "open":
                block = boost.apply(mic)
            elif self.uplink == "voice" and gate.is_voice(mic, time.monotonic() - self._door_loud_at < 0.3):
                block = boost.apply(mic)
            else:
                block = silence
            writer.write(self.codec.encode(block))
            await writer.drain()
            self._counters["sent_peak"] = max(self._counters["sent_peak"], sound.peak(block))
            sent += sound.BLOCK
            # Sent in real time: one block every 20 ms.
            await asyncio.sleep(max(0, started + sent / sound.RATE - time.monotonic()))

    async def close(self):
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        for writer in self._writers:
            writer.close()
        self._writers.clear()
        if self._channel:
            channel, self._channel = self._channel, None
            try:
                await self.doorbell.request("PUT", f"{BASE}/channels/{channel}/close")
                self.log("audio channel closed")
            except DoorbellError as error:
                self.log(f"closing the audio channel failed: {error}")
