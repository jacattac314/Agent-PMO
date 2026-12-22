# Local-First Voice

[Back to the overview](../README.md)

- **Status:** Prototype implemented & verified in automated tests (`hermes/voice.py`, `POST /chat/voice`); live Apple Silicon `mlx-whisper` vs. `whisper.cpp` hardware benchmark pending on Mac Studio / MacBook.
- **Goal:** talk to Hermes from the phone or the desk with zero audio leaving the tailnet.

## The Loop

1. **Capture.** The PWA (`hermes/static/index.html`) records push-to-talk audio with `MediaRecorder` and posts base64-encoded audio to `POST /chat/voice`.
2. **Transcribe locally & discard audio.** `VoicePipeline.transcribe_and_discard()` (`hermes/voice.py`) validates MIME type and size (15 MB cap), runs a local STT backend (`MLXWhisperBackend` or `WhisperCppBackend`), and deletes the temporary audio file immediately in a `finally` block.
3. **Dispatch.** The redacted transcript flows through the exact same `forward_chat_turn()` / `dispatch_turn()` + policy/approval path as typed messages. Voice is an input, never a new authority.
4. **Reply.** Text first; optional local TTS playback later.

## Constraints

- No cloud speech service and no new paid API.
- Raw audio is discarded immediately on the hub (`audio_discarded: true`); only the redacted transcript is persisted.
- Speech-to-text adds no calling, phone numbers, or telephony.

## Hardware Benchmark Harness

`VoicePipeline.benchmark()` computes Word Error Rate (`word_error_rate()`) and end-to-end transcription latency (ms) across candidate backends (`MLXWhisperBackend`, `WhisperCppBackend`).

| Question | How it gets answered |
| --- | --- |
| `mlx-whisper` or [`whisper.cpp`](https://github.com/ggml-org/whisper.cpp)? | Run `VoicePipeline.benchmark()` with real voice clips on Mac Studio and MacBook; keep the winning engine. |
| Latency budget | Record end-of-speech to first reply token via `GET /traces` on both machines before setting a target. |
| Push-to-talk or wake word on desktop? | Push-to-talk is implemented first; evaluate a wake word only if false-trigger rate proves negligible. |
