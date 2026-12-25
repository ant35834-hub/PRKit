"""Structured error types and stable CLI exit codes for PRKit.

Exit codes (documented public contract):
    0: Ready / completed / verified
    1: Operational error (network, provider failure, I/O, unexpected failure)
    2: Pending (review or CI still in progress / incomplete)
    3: Action required (unresolved findings need accept/modify/reject/resolve)
    4: Policy or configuration error (invalid manifest, unapproved repo, budget, bad input)
"""
from __future__ import annotations

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_PENDING = 2
EXIT_ACTION_REQUIRED = 3
EXIT_POLICY_ERROR = 4


class PRKitError(Exception):
    """Base error with machine-readable code and stable exit code."""

    code: str = "operational_error"
    exit_code: int = EXIT_ERROR

    def __init__(self, message: str, *, code: str | None = None, exit_code: int | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        if exit_code is not None:
            self.exit_code = exit_code

    def to_dict(self) -> dict[str, object]:
        return {
            "error": self.code,
            "detail": str(self)[:240],
            "exit_code": self.exit_code,
        }


class ConfigError(PRKitError):
    code = "config_error"
    exit_code = EXIT_POLICY_ERROR


class PolicyError(PRKitError):
    code = "policy_error"
    exit_code = EXIT_POLICY_ERROR


class BudgetExceededError(PolicyError):
    code = "budget_exceeded"
    exit_code = EXIT_POLICY_ERROR


class PendingError(PRKitError):
    code = "pending"
    exit_code = EXIT_PENDING


class ActionRequiredError(PRKitError):
    code = "action_required"
    exit_code = EXIT_ACTION_REQUIRED


class PatchError(PRKitError):
    code = "patch_error"
    exit_code = EXIT_POLICY_ERROR


class ProviderError(PRKitError):
    code = "provider_error"
    exit_code = EXIT_ERROR


class ProviderAuthError(ProviderError):
    code = "provider_auth_error"
    exit_code = EXIT_POLICY_ERROR


class ProviderRateLimitError(ProviderError):
    code = "provider_rate_limit"
    exit_code = EXIT_ERROR

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class GitHubError(PRKitError):
    code = "github_error"
    exit_code = EXIT_ERROR
