"""GitHub REST API client, snapshot extraction, webhook verification, and CI evidence checks."""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from prkit import __version__
from prkit.errors import GitHubError, PolicyError
from prkit.redact import clean_line, contains_pem_private_key, is_private_path


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


@dataclass
class HttpResponse:
    status: int
    body: bytes
    headers: dict[str, str]


TransportFn = Callable[[str, str, dict[str, str], bytes | None, int], HttpResponse]


def default_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: int,
) -> HttpResponse:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return HttpResponse(
                status=resp.status,
                body=resp.read(),
                headers={k.lower(): v for k, v in resp.headers.items()},
            )
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return HttpResponse(
                status=304,
                body=b"",
                headers={k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])},
            )
        if exc.code in (301, 302, 307, 308) and exc.headers and exc.headers.get("Location"):
            # Tarball downloads redirect to a signed codeload URL without Authorization.
            location = exc.headers["Location"]
            parsed = urllib.parse.urlparse(location)
            if parsed.scheme == "https" and (
                parsed.netloc.endswith(".githubusercontent.com") or parsed.netloc == "codeload.github.com"
            ):
                clean_headers = {k: v for k, v in headers.items() if k.lower() != "authorization"}
                req2 = urllib.request.Request(location, headers=clean_headers, method="GET")
                try:
                    with opener.open(req2, timeout=timeout) as resp2:
                        return HttpResponse(
                            status=resp2.status,
                            body=resp2.read(),
                            headers={k.lower(): v for k, v in resp2.headers.items()},
                        )
                except urllib.error.HTTPError as exc2:
                    raise GitHubError(f"GitHub redirect HTTP {exc2.code} for {parsed.netloc}") from exc2
        detail = ""
        try:
            err_body = exc.read(1024).decode("utf-8", "ignore")
            err_json = json.loads(err_body)
            if isinstance(err_json, dict) and isinstance(err_json.get("message"), str):
                detail = f" ({err_json['message'][:120]})"
        except (OSError, ValueError):
            pass
        raise GitHubError(f"GitHub API HTTP {exc.code} for {method} {url}{detail}") from exc
    except OSError as exc:
        raise GitHubError(f"GitHub API network error: {type(exc).__name__}") from exc


def verify_webhook_signature(secret: str, payload: bytes, signature_header: str) -> bool:
    """Validate GitHub X-Hub-Signature-256 header using constant-time comparison."""
    if not secret or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def _find_openssl() -> str:
    found = shutil.which("openssl")
    if found:
        return found
    if sys.platform == "win32":
        for candidate in (
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "usr" / "bin" / "openssl.exe",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Git" / "usr" / "bin" / "openssl.exe",
        ):
            if candidate.is_file():
                return str(candidate)
    raise GitHubError("openssl binary not found (required for GitHub App RS256 JWT signing)")


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def create_app_jwt(app_id: int, pem_private_key: str, *, now: int | None = None) -> str:
    """Sign a short-lived RS256 GitHub App JWT using local openssl (zero Python crypto deps)."""
    ts = int(now if now is not None else time.time())
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    payload = _b64url(
        json.dumps({"iat": ts - 60, "exp": ts + 540, "iss": str(app_id)}, separators=(",", ":")).encode("utf-8")
    )
    signing_input = f"{header}.{payload}".encode("ascii")
    openssl_bin = _find_openssl()
    fd, raw_pem_path = tempfile.mkstemp(suffix=".pem")
    pem_path = Path(raw_pem_path)
    try:
        if sys.platform != "win32":
            os.chmod(pem_path, 0o600)
        with os.fdopen(fd, "wb") as tf:
            tf.write(pem_private_key.encode("utf-8"))
        proc = subprocess.run(
            [openssl_bin, "dgst", "-sha256", "-sign", str(pem_path)],
            input=signing_input,
            capture_output=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            raise GitHubError("Failed to sign GitHub App JWT with openssl")
        sig = _b64url(proc.stdout)
        return f"{header}.{payload}.{sig}"
    finally:
        try:
            pem_path.unlink()
        except OSError:
            pass


def mint_installation_token(
    *,
    app_id: int,
    installation_id: int,
    pem_private_key: str,
    host: str = "github.com",
    transport: TransportFn | None = None,
) -> str:
    """Exchange a GitHub App JWT for a short-lived installation access token."""
    jwt_token = create_app_jwt(app_id, pem_private_key)
    client = GitHubClient(host=host, token=jwt_token, transport=transport)
    _, data, _ = client.request_json("POST", f"app/installations/{installation_id}/access_tokens")
    token = (data or {}).get("token", "") if isinstance(data, dict) else ""
    if not token or any(c.isspace() for c in token):
        raise GitHubError("GitHub did not return a valid installation access token")
    return token


IGNORED_SNAPSHOT_DIRS = frozenset({
    ".git", "node_modules", "target", "dist", "build", ".venv", "venv",
    "__pycache__", ".pytest_cache", ".mypy_cache", "playwright-report", "test-results",
})

BINARY_ASSET_EXTS = frozenset({
    ".icns", ".ico", ".png", ".jpg", ".jpeg", ".webp", ".gif",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".pdf", ".zip", ".tar", ".gz", ".xls", ".xlsx",
    ".exe", ".dll", ".so", ".dylib",
})


def extract_tarball_snapshot(
    tarball_bytes: bytes,
    *,
    max_file_bytes: int | None = None,
    max_total_bytes: int | None = None,
) -> dict[str, str]:
    """Safely extract text files from a GitHub tarball archive, skipping private/binary/generated files."""
    source: dict[str, str] = {}
    total = 0
    try:
        archive_ctx = tarfile.open(fileobj=io.BytesIO(tarball_bytes), mode="r:gz")
    except (tarfile.TarError, OSError) as exc:
        raise GitHubError(f"Invalid snapshot tarball: {type(exc).__name__}") from exc
    with archive_ctx as archive:
        for member in archive:
            if not member.isfile() or member.issym() or member.islnk():
                continue
            rel = member.name.partition("/")[2]
            if not rel:
                continue
            parts = rel.split("/")
            if any(part in IGNORED_SNAPSHOT_DIRS for part in parts[:-1]):
                continue
            if Path(rel).suffix.lower() in BINARY_ASSET_EXTS:
                continue
            if is_private_path(rel, exclude_lockfiles=True):
                continue
            if max_file_bytes is not None and member.size > max_file_bytes:
                continue
            extracted = archive.extractfile(member)
            if extracted is None:
                continue
            raw = extracted.read() if max_file_bytes is None else extracted.read(max_file_bytes + 1)
            if (max_file_bytes is not None and len(raw) > max_file_bytes) or b"\0" in raw:
                continue
            try:
                text = raw.decode("utf-8-sig").replace("\r\n", "\n")
            except UnicodeError:
                continue
            if contains_pem_private_key(text):
                continue
            total += len(raw)
            if max_total_bytes is not None and total > max_total_bytes:
                break
            source[rel] = text
    if not source:
        raise GitHubError("Snapshot archive contained no eligible text files")
    return source


class GitHubClient:
    """Minimal GitHub REST client for pull requests, snapshots, reviews, and CI checks."""

    def __init__(
        self,
        *,
        host: str = "github.com",
        token: str = "",
        transport: TransportFn | None = None,
        timeout: int = 60,
    ) -> None:
        self.host = host.lower()
        self.api_base = "https://api.github.com" if self.host == "github.com" else f"https://{self.host}/api/v3"
        self.token = token
        self.transport = transport or default_transport
        self.timeout = timeout

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        h = {
            "Accept": "application/vnd.github+json",
            "User-Agent": f"PRKit/{__version__}",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        if extra:
            h.update(extra)
        return h

    def request_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        etag: str = "",
        retries: int = 3,
    ) -> tuple[int, Any, dict[str, str]]:
        url = path if path.startswith("https://") else f"{self.api_base}/{path.lstrip('/')}"
        extra = {"If-None-Match": etag} if etag else None
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        headers = self._headers(extra)
        if payload is not None:
            headers["Content-Type"] = "application/json"

        attempts = 1 if method != "GET" else max(1, retries)
        for attempt in range(attempts):
            try:
                resp = self.transport(method, url, headers, payload, self.timeout)
                if resp.status == 304:
                    return 304, None, resp.headers
                parsed = json.loads(resp.body.decode("utf-8")) if resp.body else None
                return resp.status, parsed, resp.headers
            except GitHubError as exc:
                # Never retry permanent client/auth/not-found errors.
                if re.search(r"\bHTTP (?:400|401|403|404|422)\b", str(exc)):
                    raise
                if attempt + 1 >= attempts:
                    raise
                time.sleep(min(2 * (attempt + 1), 6))
        raise GitHubError(f"Exhausted retries for {method} {path}")

    def list_open_prs(self, repo: str, *, etag: str = "") -> tuple[int, list[dict[str, Any]], str]:
        """List open pull requests with pagination and ETag support."""
        status, first_page, headers = self.request_json(
            "GET", f"repos/{repo}/pulls?state=open&sort=updated&direction=desc&per_page=100", etag=etag
        )
        if status == 304:
            return 304, [], headers.get("etag", etag)
        items = list(first_page or [])
        next_url = self._next_link(headers.get("link", ""))
        while next_url:
            _, page_data, page_headers = self.request_json("GET", next_url)
            if isinstance(page_data, list):
                items.extend(page_data)
            next_url = self._next_link(page_headers.get("link", ""))
        return status, items, headers.get("etag", "")

    def get_repo(self, repo: str) -> dict[str, Any]:
        _, data, _ = self.request_json("GET", f"repos/{repo}")
        if not isinstance(data, dict):
            raise GitHubError(f"Unexpected repository payload for {repo}")
        return data

    def get_pr(self, repo: str, pr_number: int) -> dict[str, Any]:
        _, data, _ = self.request_json("GET", f"repos/{repo}/pulls/{pr_number}")
        if not isinstance(data, dict):
            raise GitHubError(f"Unexpected PR payload for {repo}#{pr_number}")
        return data

    def list_pr_files(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        _, data, headers = self.request_json("GET", f"repos/{repo}/pulls/{pr_number}/files?per_page=100")
        items = list(data or [])
        next_url = self._next_link(headers.get("link", ""))
        while next_url:
            _, page_data, page_headers = self.request_json("GET", next_url)
            if isinstance(page_data, list):
                items.extend(page_data)
            next_url = self._next_link(page_headers.get("link", ""))
        return items

    def get_snapshot(self, repo: str, sha: str) -> dict[str, str]:
        if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", sha):
            raise PolicyError(f"Invalid commit SHA: {sha!r}")
        url = f"{self.api_base}/repos/{repo}/tarball/{sha}"
        resp = self.transport("GET", url, self._headers(), None, max(self.timeout, 120))
        return extract_tarball_snapshot(resp.body)

    def post_review_comment(self, repo: str, pr_number: int, commit_id: str, body: str) -> dict[str, Any]:
        _, data, _ = self.request_json(
            "POST",
            f"repos/{repo}/pulls/{pr_number}/reviews",
            body={"event": "COMMENT", "commit_id": commit_id, "body": body},
        )
        return data if isinstance(data, dict) else {}

    def list_reviews(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        _, data, _ = self.request_json("GET", f"repos/{repo}/pulls/{pr_number}/reviews?per_page=100")
        return list(data or [])

    def get_check_runs(self, repo: str, sha: str) -> list[dict[str, Any]]:
        _, data, _ = self.request_json("GET", f"repos/{repo}/commits/{sha}/check-runs?per_page=100")
        if isinstance(data, dict):
            return list(data.get("check_runs", []))
        return []

    def get_workflow_runs(self, repo: str, workflow: str, head_sha: str) -> list[dict[str, Any]]:
        _, data, _ = self.request_json(
            "GET", f"repos/{repo}/actions/workflows/{workflow}/runs?event=pull_request&head_sha={head_sha}"
        )
        if isinstance(data, dict):
            return list(data.get("workflow_runs", []))
        return []

    def get_run_jobs(self, repo: str, run_id: int) -> list[dict[str, Any]]:
        _, data, _ = self.request_json("GET", f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100")
        if isinstance(data, dict):
            return list(data.get("jobs", []))
        return []

    @staticmethod
    def _next_link(link_header: str) -> str:
        match = re.search(r'<([^>]+)>;\s*rel="next"', link_header or "")
        return match.group(1) if match else ""


def extract_diagnostics(raw_log: str) -> str:
    """Extract compact, redacted failure diagnostics from CI job logs."""
    lines: list[str] = []
    for line in raw_log.splitlines():
        line = re.sub(r"\x1b\[[\d;]*m", "", line)
        line = re.sub(r"^\d{4}-\d\d-\d\dT\S+ ", "", line)
        if re.search(
            r"(?i)##\[error\]|assertion|expected|received|failed|panic[k]?ed|exception|timeout|error[:\[]|\.rs:\d+|\.tsx?:\d+|\.py:\d+|FAIL:",
            line,
        ):
            lines.append(clean_line(line))
    return "\n".join(lines[-28:])[-4500:]
