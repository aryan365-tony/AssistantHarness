"""Optional modular voice assistant pipeline: wake word, lightweight energy VAD, STT, TTS, interruption."""
from __future__ import annotations

import asyncio
import math
import shutil
import struct
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx


def list_audio_devices() -> dict[str, Any]:
    """List ALSA/PulseAudio capture and playback devices if tools are installed."""
    capture = ""
    playback = ""
    if shutil.which("arecord"):
        capture = subprocess.run(["arecord", "-l"], capture_output=True, text=True, timeout=3).stdout
    if shutil.which("aplay"):
        playback = subprocess.run(["aplay", "-l"], capture_output=True, text=True, timeout=3).stdout
    return {
        "arecord": bool(shutil.which("arecord")),
        "aplay": bool(shutil.which("aplay")),
        "piper": bool(shutil.which("piper")),
        "espeak_ng": bool(shutil.which("espeak-ng") or shutil.which("espeak")),
        "capture_devices": capture.strip(),
        "playback_devices": playback.strip(),
    }


class EnergyVAD:
    """Lightweight RMS energy VAD on PCM16 audio frames (suitable for Raspberry Pi without ML models)."""

    def __init__(self, threshold_rms: float = 450.0, silence_frames: int = 12):
        self.threshold_rms = threshold_rms
        self.silence_frames = silence_frames
        self._silent_count = 0
        self._speech_started = False

    @staticmethod
    def frame_rms(pcm16_bytes: bytes) -> float:
        count = len(pcm16_bytes) // 2
        if count == 0:
            return 0.0
        samples = struct.unpack(f"<{count}h", pcm16_bytes[:count * 2])
        return math.sqrt(sum(s * s for s in samples) / count)

    def process_frame(self, pcm16_bytes: bytes) -> str:
        """Returns 'speech', 'silence', or 'end_of_speech'."""
        rms = self.frame_rms(pcm16_bytes)
        if rms >= self.threshold_rms:
            self._speech_started = True
            self._silent_count = 0
            return "speech"
        if self._speech_started:
            self._silent_count += 1
            if self._silent_count >= self.silence_frames:
                self._speech_started = False
                self._silent_count = 0
                return "end_of_speech"
        return "silence"


class WakeWordDetector:
    """Lightweight wake-word detector supporting transcript keyword gating and optional openwakeword."""

    def __init__(self, wake_word: str = "jarvis"):
        self.wake_word = (wake_word or "jarvis").strip().lower()

    def matches_transcript(self, text: str) -> tuple[bool, str]:
        cleaned = (text or "").strip()
        low = cleaned.lower()
        if not self.wake_word:
            return True, cleaned
        if low.startswith(self.wake_word):
            rest = cleaned[len(self.wake_word):].lstrip(" ,:;-")
            return True, rest
        if f" {self.wake_word} " in f" {low} ":
            idx = low.find(self.wake_word)
            rest = (cleaned[:idx] + " " + cleaned[idx + len(self.wake_word):]).strip(" ,:;-")
            return True, rest
        return False, ""


class STTProvider:
    """Configurable Speech-to-Text via OpenAI-compatible audio endpoint or local whisper CLI."""

    def __init__(self, mode: str = "auto", *, base_url: str = "", api_key: str = "", model: str = "whisper-1"):
        self.mode = mode
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model

    async def transcribe_wav(self, wav_path: Path) -> str:
        mode = self.mode
        if mode == "auto":
            mode = "local_cli" if shutil.which("whisper") else ("cloud" if self.base_url else "unavailable")
        if mode == "cloud" and self.base_url:
            async with httpx.AsyncClient(timeout=30.0) as client:
                with open(wav_path, "rb") as f:
                    resp = await client.post(
                        f"{self.base_url}/audio/transcriptions",
                        headers={"Authorization": f"Bearer {self.api_key}"},
                        data={"model": self.model},
                        files={"file": (wav_path.name, f, "audio/wav")},
                    )
                resp.raise_for_status()
                return str(resp.json().get("text", "")).strip()
        if mode == "local_cli" and shutil.which("whisper"):
            proc = await asyncio.create_subprocess_exec(
                "whisper", str(wav_path), "--output_format", "txt", "--output_dir", str(wav_path.parent),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            await proc.wait()
            txt = wav_path.with_suffix(".txt")
            return txt.read_text(encoding="utf-8", errors="replace").strip() if txt.exists() else ""
        raise RuntimeError("No STT provider configured or installed (configure cloud endpoint or install whisper CLI).")


class TTSProvider:
    """Configurable Text-to-Speech with playback interruption support."""

    def __init__(self, mode: str = "auto", *, base_url: str = "", api_key: str = "",
                 model: str = "tts-1", voice: str = "alloy"):
        self.mode = mode
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.voice = voice
        self._active_proc: asyncio.subprocess.Process | None = None

    async def speak(self, text: str) -> dict[str, Any]:
        text = (text or "").strip()
        if not text:
            return {"spoken": False}
        mode = self.mode
        if mode == "auto":
            if shutil.which("espeak-ng"):
                mode = "espeak-ng"
            elif shutil.which("espeak"):
                mode = "espeak"
            elif self.base_url:
                mode = "cloud"
            else:
                mode = "text_only"

        if mode in {"espeak-ng", "espeak"} and shutil.which(mode):
            self._active_proc = await asyncio.create_subprocess_exec(mode, text[:1200])
            code = await self._active_proc.wait()
            self._active_proc = None
            return {"spoken": code == 0, "provider": mode}

        if mode == "cloud" and self.base_url and shutil.which("aplay"):
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(
                    f"{self.base_url}/audio/speech",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json={"model": self.model, "input": text[:2000], "voice": self.voice, "response_format": "wav"},
                )
                resp.raise_for_status()
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
                tf.write(resp.content)
                wav_path = Path(tf.name)
            try:
                self._active_proc = await asyncio.create_subprocess_exec("aplay", "-q", str(wav_path))
                code = await self._active_proc.wait()
                self._active_proc = None
                return {"spoken": code == 0, "provider": "cloud+aplay"}
            finally:
                wav_path.unlink(missing_ok=True)

        return {"spoken": False, "provider": "text_only", "text": text}

    async def interrupt(self) -> bool:
        proc = self._active_proc
        if proc is not None and proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.5)
            except Exception:
                proc.kill()
            self._active_proc = None
            return True
        return False


class VoicePipeline:
    """Orchestrates wake word / push-to-talk -> VAD -> STT -> handler -> TTS with interruption."""

    def __init__(self, handler: Callable[[str], Awaitable[str]], *,
                 wake_word: str = "jarvis", stt: STTProvider | None = None,
                 tts: TTSProvider | None = None, push_to_talk: bool = True):
        self.handler = handler
        self.wake = WakeWordDetector(wake_word)
        self.vad = EnergyVAD()
        self.stt = stt or STTProvider()
        self.tts = tts or TTSProvider()
        self.push_to_talk = push_to_talk

    async def handle_audio_wav(self, wav_path: Path, *, bypass_wake: bool | None = None) -> dict[str, Any]:
        await self.tts.interrupt()
        transcript = await self.stt.transcribe_wav(wav_path)
        if not transcript:
            return {"handled": False, "reason": "empty_transcript"}
        if not (self.push_to_talk if bypass_wake is None else bypass_wake):
            matched, command = self.wake.matches_transcript(transcript)
            if not matched:
                return {"handled": False, "reason": "wake_word_not_detected", "transcript": transcript}
        else:
            command = transcript
        reply = await self.handler(command)
        tts_res = await self.tts.speak(reply)
        return {"handled": True, "transcript": transcript, "command": command, "reply": reply, "tts": tts_res}

    @staticmethod
    def write_pcm16_wav(pcm_bytes: bytes, path: Path, sample_rate: int = 16000) -> Path:
        with wave.open(str(path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm_bytes)
        return path
