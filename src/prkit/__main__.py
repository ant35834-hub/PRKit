"""Module entrypoint for `python -m prkit`."""
from prkit.cli import entrypoint

if __name__ == "__main__":
    raise SystemExit(entrypoint())
