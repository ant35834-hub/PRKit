"""OS-protected secret storage and secret reference resolution.

Secrets are never written to git repositories, manifests, logs, or prompts.
Supported secret references:
    env:VAR_NAME         Read from process environment variable
    store:SECRET_NAME    Read from PRKit's OS-protected per-user secret store
    file:/abs/path       Read from a user-managed private key file (checked for existence)
"""
from __future__ import annotations

import base64
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

from prkit.errors import ConfigError

SECRET_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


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


class SecretStore:
    """Per-user secret store backed by DPAPI on Windows and mode-0600 files on POSIX."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.root = (data_dir or default_data_dir()) / "secrets"

    def _validate_name(self, name: str) -> str:
        if not SECRET_NAME_RE.fullmatch(name):
            raise ConfigError(f"Invalid secret name: {name!r}")
        return name

    def _path(self, name: str) -> Path:
        self._validate_name(name)
        suffix = ".dpapi" if sys.platform == "win32" else ".secret"
        return self.root / f"{name}{suffix}"

    def exists(self, name: str) -> bool:
        return self._path(name).exists()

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
            path.write_text(encoded, encoding="utf-8")
        else:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, value.strip().encode("utf-8"))
            finally:
                os.close(fd)
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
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
        b64 = base64.b64encode(plaintext.encode("utf-8")).decode("ascii")
        script = (
            "$ErrorActionPreference='Stop';"
            f"$plain=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{b64}'));"
            "$sec=ConvertTo-SecureString $plain -AsPlainText -Force;"
            "ConvertFrom-SecureString $sec"
        )
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            raise ConfigError("DPAPI encryption failed")
        return proc.stdout.strip()

    @staticmethod
    def _dpapi_decrypt(ciphertext: str) -> str:
        script = (
            "$ErrorActionPreference='Stop';"
            "$raw=[Console]::In.ReadToEnd().Trim();"
            "$sec=ConvertTo-SecureString $raw;"
            "[Net.NetworkCredential]::new('', $sec).Password"
        )
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            input=ciphertext,
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            raise ConfigError("DPAPI decryption failed")
        return proc.stdout.strip()
