# Local-first voice

[Back to the overview](../README.md)

- **Status:** Designed, not built
- **Goal:** talk to Hermes from the phone or the desk with no audio leaving the tailnet

## The loop

1. **Capture.** The PWA records with `MediaRecorder` (push-to-talk); a terminal client adds push-to-talk or a wake word on the Mac.
2. **Transcribe locally.** `POST /chat/voice` on the hub receives the audio and runs `mlx-whisper` on Apple Silicon.
3. **Dispatch.** The transcript goes through the same `dispatch_turn()` path as typed messages, so routing, policy and approval are unchanged. Voice is an input, not a new authority.
4. **Reply.** Text first; local text-to-speech playback is optional.

## Constraints

- No cloud speech service and no new paid API.
- Audio is processed and discarded on the hub; the transcript is what gets stored.
- Speech-to-text adds no calling, phone numbers or telephony.

## To decide before building

| Question | How it gets answered |
| --- | --- |
| `mlx-whisper` or [`whisper.cpp`](https://github.com/ggml-org/whisper.cpp)? | Benchmark push-to-talk accuracy and latency on the Mac Studio and the MacBook; keep one engine. |
| Latency budget | Measure end of speech to first reply token on both machines before setting a target. |
| Push-to-talk or wake word on desktop? | Push-to-talk first; a wake word only if it proves reliable without false triggers. |
