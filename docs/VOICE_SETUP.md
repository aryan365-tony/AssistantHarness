# Voice Assistant Setup (`harness/voice.py`)

Voice support is modular and disabled by default so idle Raspberry Pi deployments consume zero extra audio/ML RAM.

## Pipeline

`WakeWordDetector` / push-to-talk → `EnergyVAD` (pure-Python PCM16 RMS) → `STTProvider` → JARVIS LangGraph runtime → `TTSProvider` (with playback interruption).

## Options

- **Lightweight local TTS**: `espeak-ng` or `espeak` (`sudo apt install espeak-ng alsa-utils`).
- **Cloud STT/TTS**: Uses OpenAI-compatible `/audio/transcriptions` and `/audio/speech` endpoints via `base_url` and `api_key`.
- **Diagnostics**:

```bash
harness voice --devices
harness voice --wav sample.wav --push-to-talk
```
