"""Entry point: ``python -m novafetch ...`` (CLI in Stage 1)."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
