"""Entrypoint for `python3 -m hermes.execution`."""
from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
