"""G.711, loudness measures, and the hands-free voice gate (ported from the Android app)."""

import math
from array import array

RATE = 8000
BLOCK = 160  # 20 ms


def _decode_ulaw(byte):
    value = ~byte & 0xFF
    magnitude = (((value & 0x0F) << 3) + 0x84 << ((value >> 4) & 0x07)) - 0x84
    return -magnitude if value & 0x80 else magnitude


def _decode_alaw(byte):
    value = (byte ^ 0x55) & 0xFF
    segment = (value >> 4) & 0x07
    magnitude = ((value & 0x0F) << 4) + 8
    if segment:
        magnitude = (magnitude + 0x100) << (segment - 1)
    return magnitude if value & 0x80 else -magnitude


def encode_ulaw_sample(sample):
    sign = 0x80 if sample < 0 else 0
    value = min(abs(sample), 32635) + 0x84
    exponent, mask = 7, 0x4000
    while exponent > 0 and not value & mask:
        exponent -= 1
        mask >>= 1
    return ~(sign | exponent << 4 | (value >> (exponent + 3)) & 0x0F) & 0xFF


def encode_alaw_sample(sample):
    value = sample >> 3
    mask = 0xD5 if value >= 0 else 0x55
    if value < 0:
        value = -value - 1
    segment, limit = 0, 0x1F
    while segment < 8 and value > limit:
        segment += 1
        limit = (limit << 1) | 1
    if segment >= 8:
        return 0x7F ^ mask
    shift = 1 if segment < 2 else segment
    return ((segment << 4) | ((value >> shift) & 0x0F)) ^ mask


_ULAW_DECODE = [_decode_ulaw(b) for b in range(256)]
_ALAW_DECODE = [_decode_alaw(b) for b in range(256)]


class Codec:
    def __init__(self, name):
        name = name.lower()
        if name == "g.711ulaw":
            self._decode, self._encode = _ULAW_DECODE, encode_ulaw_sample
        elif name == "g.711alaw":
            self._decode, self._encode = _ALAW_DECODE, encode_alaw_sample
        else:
            raise ValueError(f"the doorbell uses {name} audio; only G.711 is supported")

    def decode(self, data):
        return array("h", [self._decode[b] for b in data])

    def encode(self, pcm):
        return bytes(self._encode(s) for s in pcm)


def peak(pcm):
    return max(map(abs, pcm), default=0)


def beep(position, count=BLOCK):
    """A 1 kHz tone, half a second on and half a second off."""
    return array("h", [
        int(math.sin(2 * math.pi * 1000 * i / RATE) * 20000) if i % RATE < RATE // 2 else 0
        for i in range(position, position + count)])


class MicBoost:
    """Raises a quiet microphone without clipping."""

    def __init__(self):
        self.gain = 4.0

    def apply(self, pcm):
        top = peak(pcm)
        if top > 120:
            wanted = min(16.0, max(1.0, 20000 / top))
            self.gain = wanted if wanted < self.gain else self.gain + (wanted - self.gain) * 0.05
        gain = min(self.gain, max(1.0, 32767 / top)) if top else self.gain
        return array("h", [max(-32768, min(32767, round(s * gain))) for s in pcm])


class VoiceGate:
    """Says whether a 20 ms block holds a voice. Sending background noise silences the door mic."""

    def __init__(self):
        self.noise = 100.0
        self.hold = 0

    def is_voice(self, pcm, door_playing):
        if not pcm:
            return self.hold > 0
        level = math.sqrt(sum(s * s for s in pcm) / len(pcm))
        self.noise = self.noise * 0.9 + level * 0.1 if level < self.noise else self.noise * 1.002 + 0.1
        threshold = max(350.0, self.noise * 3)
        if door_playing and self.hold == 0:
            threshold *= 3
        if level > threshold:
            self.hold = 25
        elif self.hold:
            self.hold -= 1
        return self.hold > 0
