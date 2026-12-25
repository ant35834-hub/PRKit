"""Build a reproducible PRKit wheel and SHA256SUMS.txt manifest."""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "_build"))
import backend  # noqa: E402


def main() -> int:
    dist_dir = ROOT / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    wheel_name = backend.build_wheel(str(dist_dir))
    wheel_path = dist_dir / wheel_name
    digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
    checksum_path = dist_dir / "SHA256SUMS.txt"
    checksum_path.write_text(f"{digest}  {wheel_name}\n", encoding="utf-8", newline="\n")
    print(f"Built: {wheel_path}")
    print(f"SHA-256: {digest}")
    print(f"Checksums: {checksum_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
