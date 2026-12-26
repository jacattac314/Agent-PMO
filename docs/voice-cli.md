# Local-First Voice

[Back to the overview](../README.md)

- **Status:** Implemented & verified in automated tests (`hermes/voice.py`, `POST /chat/voice`) with Apple Silicon `MLXAudioParakeetBackend` (warm local `mlx-audio` HTTP server + `parakeet-mlx` CLI), `WhisperCppBackend`, and legacy `MLXWhisperBackend`; physical Mac Studio / MacBook benchmark pending.
- **Goal:** talk to Hermes from the phone or the desk with zero audio leaving the tailnet.

## The Loop

1. **Capture.** The PWA (`hermes/static/index.html`) records push-to-talk audio with `MediaRecorder` (feature-detecting `audio/mp4` on Safari <=18.3 and `audio/webm;codecs=opus` on newer Safari, without `start(timeslice)` to avoid corrupt iOS MP4 atoms) and posts base64-encoded audio to `POST /chat/voice`.
2. **Normalize, transcribe locally & discard audio.** `VoicePipeline.transcribe_and_discard()` (`hermes/voice.py`) validates MIME type and size (15 MB cap), optionally normalizes MP4/WebM clips to 16 kHz mono WAV via local `ffmpeg`, runs the selected local STT backend (`MLXAudioParakeetBackend`, `WhisperCppBackend`, or `MLXWhisperBackend`), and deletes every temporary audio file immediately in a `finally` block.
3. **Dispatch.** The redacted transcript flows through the exact same `forward_chat_turn()` / `dispatch_turn()` + policy/approval path as typed messages. Voice is an input, never a new authority.
4. **Reply.** Text first; optional local TTS playback later via `mlx-audio`.

## Constraints

- No cloud speech service and no new paid API.
- Raw audio (and any normalized temp WAV) is discarded immediately on the hub (`audio_discarded: true`); only the redacted transcript is persisted.
- Speech-to-text adds no calling, phone numbers, or telephony.

## Hardware Benchmark Harness

`VoicePipeline.benchmark()` computes Word Error Rate (`word_error_rate()`) and end-to-end transcription latency (ms) across candidate backends (`MLXAudioParakeetBackend`, `WhisperCppBackend`, `MLXWhisperBackend`).

| Question | How it gets answered |
| --- | --- |
| [`mlx-audio`](https://github.com/Neywa-Labs/mlx-audio) (`parakeet-mlx`) or [`whisper.cpp`](https://github.com/ggml-org/whisper.cpp)? | Run `VoicePipeline.benchmark()` with real iPhone voice clips on Mac Studio and MacBook; prefer a warm local `mlx-audio` server for English speed/WER and keep `whisper.cpp` as multilingual/non-MLX fallback. |
| Latency budget | Record end-of-speech to first reply token via `GET /traces` on both machines before setting a target. |
| Push-to-talk or wake word on desktop? | Push-to-talk is implemented first; evaluate a wake word only if false-trigger rate proves negligible. |
