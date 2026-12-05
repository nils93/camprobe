"""Allow ``python -m camprobe``."""

from camprobe.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
