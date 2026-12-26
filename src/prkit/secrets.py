"""OS-protected secret storage and secret reference resolution.

Secrets are never written to git repositories, manifests, logs, or prompts.
- Windows: Direct Win32 DPAPI (`CryptProtectData` / `CryptUnprotectData`) via `ctypes`
  with zero subprocess spawning and zero command-line secret exposure.
- POSIX: Mode-0600 per-user files under `PRKIT_HOME/secrets`.

Supported secret references:
    env:VAR_NAME         Read from process environment variable
    store:SECRET_NAME    Read from PRKit's OS-protected per-user secret store
    file:/abs/path       Read from a user-managed private key file
"""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes
import os
import re
import stat
import sys
import uuid
from pathlib import Path

from prkit.errors import ConfigError

SECRET_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
DPAPI_PREFIX = "dpapi-b64:"


def default_data_dir() -> Path:
    """Return the per-user private data directory for PRKit."""
    override = os.environ.get("PRKIT_HOME")
    if override:
        return Path(override).expanduser().resolve()
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "PRKit"
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg).expanduser() / "prkit"
    return Path.home() / ".local" / "share" / "prkit"


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _win_dpapi_funcs():
    crypt32 = ctypes.windll.crypt32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = ctypes.wintypes.BOOL
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = ctypes.wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    return crypt32, kernel32


def _win_dpapi_protect(plaintext: bytes) -> bytes:
    crypt32, kernel32 = _win_dpapi_funcs()
    in_buf = ctypes.create_string_buffer(plaintext, len(plaintext))
    in_blob = _DATA_BLOB(len(plaintext), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DATA_BLOB()
    # CRYPTPROTECT_UI_FORBIDDEN = 0x01
    if not crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        0x01,
        ctypes.byref(out_blob),
    ):
        raise ConfigError("Win32 DPAPI CryptProtectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _win_dpapi_unprotect(ciphertext: bytes) -> bytes:
    crypt32, kernel32 = _win_dpapi_funcs()
    in_buf = ctypes.create_string_buffer(ciphertext, len(ciphertext))
    in_blob = _DATA_BLOB(len(ciphertext), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DATA_BLOB()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        0x01,
        ctypes.byref(out_blob),
    ):
        raise ConfigError("Win32 DPAPI CryptUnprotectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


class SecretStore:
    """Per-user secret store backed by native Win32 DPAPI on Windows and mode-0600 files on POSIX."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.root = (data_dir or default_data_dir()) / "secrets"

    def validate_name(self, name: str) -> str:
        """Public secret name validator (call before interactive prompts)."""
        if not SECRET_NAME_RE.fullmatch(name):
            raise ConfigError(f"Invalid secret name: {name!r}")
        return name

    def _validate_name(self, name: str) -> str:
        return self.validate_name(name)

    def _path(self, name: str) -> Path:
        self._validate_name(name)
        suffix = ".dpapi" if sys.platform == "win32" else ".secret"
        return self.root / f"{name}{suffix}"

    def exists(self, name: str) -> bool:
        return self._path(name).exists()

    def list_names(self) -> list[str]:
        """List stored secret names (never values)."""
        if not self.root.is_dir():
            return []
        suffix = ".dpapi" if sys.platform == "win32" else ".secret"
        names = [
            p.name[: -len(suffix)]
            for p in sorted(self.root.iterdir())
            if p.is_file() and p.name.endswith(suffix)
        ]
        return names

    def set(self, name: str, value: str) -> Path:
        if not value or not value.strip():
            raise ConfigError("Secret value cannot be empty")
        if any(ord(ch) < 32 and ch not in ("\n", "\r", "\t") for ch in value):
            raise ConfigError(
                "Secret contains non-printable control characters (e.g. Ctrl+V in Windows console). "
                "Use right-click paste, --from-file, or --from-env instead."
            )
        path = self._path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            encoded = self._dpapi_encrypt(value.strip())
            tmp_path = path.parent / f".{name}.{uuid.uuid4().hex[:8]}.tmp"
            tmp_path.write_text(encoded, encoding="utf-8")
            os.replace(tmp_path, path)
        else:
            tmp_path = path.parent / f".{name}.{uuid.uuid4().hex[:8]}.tmp"
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, value.strip().encode("utf-8"))
            finally:
                os.close(fd)
            os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
            os.replace(tmp_path, path)
        return path

    def get(self, name: str) -> str:
        path = self._path(name)
        if not path.exists():
            raise ConfigError(f"Secret {name!r} not found in store")
        raw = path.read_text(encoding="utf-8").strip()
        if sys.platform == "win32":
            return self._dpapi_decrypt(raw)
        return raw

    def delete(self, name: str) -> bool:
        path = self._path(name)
        if path.exists():
            path.unlink()
            return True
        return False

    def resolve(self, ref: str) -> str:
        """Resolve a secret reference string (env:, store:, or file:)."""
        if not ref or ":" not in ref:
            raise ConfigError("Secret reference must use env:<NAME>, store:<NAME>, or file:<PATH>")
        scheme, target = ref.split(":", 1)
        if scheme == "env":
            val = os.environ.get(target, "").strip()
            if not val:
                raise ConfigError(f"Environment variable {target!r} is not set")
            return val
        if scheme == "store":
            return self.get(target)
        if scheme == "file":
            p = Path(target).expanduser()
            if not p.is_file():
                raise ConfigError(f"Secret file not found: {p.name}")
            return p.read_text(encoding="utf-8-sig").strip()
        raise ConfigError(f"Unsupported secret reference scheme: {scheme!r}")

    @staticmethod
    def _dpapi_encrypt(plaintext: str) -> str:
        protected = _win_dpapi_protect(plaintext.encode("utf-8"))
        return DPAPI_PREFIX + base64.b64encode(protected).decode("ascii")

    @staticmethod
    def _dpapi_decrypt(ciphertext: str) -> str:
        if ciphertext.startswith(DPAPI_PREFIX):
            raw = base64.b64decode(ciphertext[len(DPAPI_PREFIX) :])
            return _win_dpapi_unprotect(raw).decode("utf-8")
        # Backwards-compatibility: legacy PowerShell ConvertFrom-SecureString hex-encoded DPAPI UTF-16LE blob
        try:
            raw = bytes.fromhex(ciphertext)
            return _win_dpapi_unprotect(raw).decode("utf-16-le")
        except Exception as exc:
            raise ConfigError("DPAPI decryption failed") from exc
