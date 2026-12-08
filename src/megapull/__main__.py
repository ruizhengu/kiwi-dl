"""Allow running as `python -m megapull`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
