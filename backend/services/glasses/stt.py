"""
services/glasses/stt.py

Even G2 microphone raw PCM -> OpenAI speech-to-text.
Input: PCM s16le / 16 kHz / mono (request body)
Output: {"text": "..."}
"""

import asyncio
import io
import json
import os
import uuid
import urllib.request
import urllib.error
import wave

from fastapi import APIRouter, HTTPException, Request

router = APIRouter()


def _analyze_pcm16le(pcm: bytes) -> dict:
    peak = 0
    sum_sq = 0
    samples = 0
    non_zero = 0

    usable = len(pcm) - (len(pcm) % 2)
    for i in range(0, usable, 2):
        sample = int.from_bytes(pcm[i:i+2], byteorder="little", signed=True)
        a = abs(sample)
        if a > peak:
            peak = a
        if sample != 0:
            non_zero += 1
        sum_sq += sample * sample
        samples += 1

    rms = (sum_sq / samples) ** 0.5 if samples else 0.0
    return {
        "bytes": len(pcm),
        "samples": samples,
        "peak": peak,
        "rms": round(rms, 1),
        "non_zero": non_zero,
    }


def _pcm_to_wav(pcm: bytes) -> bytes:
    """Wrap raw G2 PCM (s16le, 16 kHz, mono) in a WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(pcm)
    return buf.getvalue()


def _transcribe_sync(wav_bytes: bytes, language: str = "") -> str:
    if language not in ("", "ja"):
        raise ValueError("unsupported language")
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not set")

    boundary = f"----RukiRukiG2{uuid.uuid4().hex}"

    def field(name: str, value: str) -> bytes:
        return (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n"
        ).encode("utf-8")

    body = bytearray()
    body += field("model", "gpt-4o-mini-transcribe")
    if language:
        body += field("language", language)
    body += (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="g2.wav"\r\n'
        "Content-Type: audio/wav\r\n\r\n"
    ).encode("utf-8")
    body += wav_bytes
    body += b"\r\n"
    body += f"--{boundary}--\r\n".encode("utf-8")

    req = urllib.request.Request(
        "https://api.openai.com/v1/audio/transcriptions",
        data=bytes(body),
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=45) as res:
            payload = json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"OpenAI STT HTTP {e.code}: {detail[:500]}") from e
    except Exception as e:
        raise RuntimeError(f"OpenAI STT request failed: {e}") from e

    text = str(payload.get("text") or "").strip()
    return text


@router.post("/api/glasses/transcribe")
async def glasses_transcribe(request: Request, language: str = ""):
    if language not in ("", "ja"):
        raise HTTPException(status_code=400, detail="unsupported language")
    pcm = await request.body()

    # 16 kHz * 2 bytes = 32,000 bytes/sec.
    # 極端に短い入力は誤認識しやすいので弾く。
    if len(pcm) < 8000:
        raise HTTPException(status_code=400, detail="audio too short")

    # 30秒を安全上限にする。
    if len(pcm) > 960000:
        raise HTTPException(status_code=413, detail="audio too long")

    try:
        stats = _analyze_pcm16le(pcm)
        print(f"[G2 STT] PCM stats: {stats}")
        wav_bytes = _pcm_to_wav(pcm)
        if language:
            text = await asyncio.to_thread(_transcribe_sync, wav_bytes, language)
        else:
            text = await asyncio.to_thread(_transcribe_sync, wav_bytes)
        print(f"[G2 STT] transcript={text!r}")
        result = {"text": text, "pcm": stats}
        if language:
            result["language"] = language
        return result
    except Exception as e:
        print(f"[G2 STT] {e}")
        raise HTTPException(status_code=500, detail=str(e))
