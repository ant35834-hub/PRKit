"""Minimal, zero-dependency, reproducible PEP 517 build backend for PRKit."""
from __future__ import annotations

import base64
import hashlib
import os
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPRODUCIBLE_ZIP_TIME = (2026, 1, 1, 0, 0, 0)


def _load_project() -> dict:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return data["project"]


def _norm_name(name: str) -> str:
    return name.replace("-", "_")


def _record_line(rel_path: str, payload: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).rstrip(b"=").decode("ascii")
    return f"{rel_path},sha256={digest},{len(payload)}"


def _write_zip_entry(zf: zipfile.ZipFile, arcname: str, payload: bytes, records: list[str]) -> None:
    info = zipfile.ZipInfo(arcname, date_time=REPRODUCIBLE_ZIP_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = (0o644 & 0xFFFF) << 16
    zf.writestr(info, payload)
    records.append(_record_line(arcname, payload))


def _metadata_bytes(project: dict) -> bytes:
    readme = (ROOT / project["readme"]).read_text(encoding="utf-8") if project.get("readme") else ""
    lines = [
        "Metadata-Version: 2.1",
        f"Name: {project['name']}",
        f"Version: {project['version']}",
        f"Summary: {project['description']}",
        f"License: {project['license']['text']}",
        f"Requires-Python: {project['requires-python']}",
        "Provides-Extra: sandbox",
        "Provides-Extra: runners",
        "Provides-Extra: all",
        "Description-Content-Type: text/markdown",
        "",
        readme,
    ]
    return "\n".join(lines).encode("utf-8")


def _wheel_bytes() -> bytes:
    return (
        "Wheel-Version: 1.0\n"
        "Generator: prkit-stdlib-backend 1.0\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    ).encode("utf-8")


def _entry_points_bytes(project: dict) -> bytes:
    scripts = project.get("scripts", {})
    lines = ["[console_scripts]"]
    for name, target in sorted(scripts.items()):
        lines.append(f"{name} = {target}")
    lines.append("")
    return "\n".join(lines).encode("utf-8")


def build_wheel(wheel_directory: str, config_settings=None, metadata_directory=None) -> str:
    project = _load_project()
    name = _norm_name(project["name"])
    version = project["version"]
    wheel_name = f"{name}-{version}-py3-none-any.whl"
    dist_info = f"{name}-{version}.dist-info"
    out_path = Path(wheel_directory) / wheel_name
    out_path.parent.mkdir(parents=True, exist_ok=True)

    src_root = ROOT / "src"
    files: list[tuple[str, bytes]] = []
    for path in sorted(src_root.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts and not path.name.endswith(".pyc"):
            rel = path.relative_to(src_root).as_posix()
            files.append((rel, path.read_bytes()))

    records: list[str] = []
    with zipfile.ZipFile(out_path, "w") as zf:
        for arcname, payload in files:
            _write_zip_entry(zf, arcname, payload, records)
        _write_zip_entry(zf, f"{dist_info}/METADATA", _metadata_bytes(project), records)
        _write_zip_entry(zf, f"{dist_info}/WHEEL", _wheel_bytes(), records)
        _write_zip_entry(zf, f"{dist_info}/entry_points.txt", _entry_points_bytes(project), records)
        for license_file in ("LICENSE", "NOTICE"):
            lp = ROOT / license_file
            if lp.exists():
                _write_zip_entry(zf, f"{dist_info}/licenses/{license_file}", lp.read_bytes(), records)
        record_arc = f"{dist_info}/RECORD"
        records.append(f"{record_arc},,")
        info = zipfile.ZipInfo(record_arc, date_time=REPRODUCIBLE_ZIP_TIME)
        info.compress_type = zipfile.ZIP_DEFLATED
        info.external_attr = (0o644 & 0xFFFF) << 16
        zf.writestr(info, ("\n".join(records) + "\n").encode("utf-8"))

    return wheel_name


def build_editable(wheel_directory: str, config_settings=None, metadata_directory=None) -> str:
    return build_wheel(wheel_directory, config_settings, metadata_directory)


def get_requires_for_build_wheel(config_settings=None) -> list[str]:
    return []


def get_requires_for_build_editable(config_settings=None) -> list[str]:
    return []


def prepare_metadata_for_build_wheel(metadata_directory: str, config_settings=None) -> str:
    project = _load_project()
    name = _norm_name(project["name"])
    version = project["version"]
    dist_info = Path(metadata_directory) / f"{name}-{version}.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    (dist_info / "METADATA").write_bytes(_metadata_bytes(project))
    (dist_info / "WHEEL").write_bytes(_wheel_bytes())
    (dist_info / "entry_points.txt").write_bytes(_entry_points_bytes(project))
    return dist_info.name
