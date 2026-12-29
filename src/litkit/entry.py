"""Compatibility import for the original console script."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
