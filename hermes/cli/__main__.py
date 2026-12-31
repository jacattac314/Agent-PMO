"""Allow `python3 -m hermes.cli` invocation."""

from hermes.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
