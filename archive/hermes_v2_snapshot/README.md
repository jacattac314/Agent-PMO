# hermes_v2 snapshot (reference only)

This is the partial copy of the private `hermes_v2` app that used to sit at the repository root. It is not a package and cannot run: `app_main.py` imports modules such as `chat_engine`, `events` and `protocol` that were never committed. CI does not collect its tests.

It is kept only so the Mission Control endpoints can be ported into `hermes/`. Delete this folder once that is done. See [One Hermes](../../docs/one-hermes.md).
