"""Isolated GitHub App MergeExecutor for Owner Authorization (fail-closed).

Never invokes `gh pr merge`, never uses `--admin`, never falls back to personal
tokens (`ghp_` / `github_pat_` / `gho_`). Every merge requires:
- Verified GitHub App installation token (`ghs_...`) bound to expected `app_id`,
  target repository, minimal write permissions (`contents:write`,
  `pull_requests:write`), and unexpired TTL.
- Mandatory `sha` precondition (`expected_head_sha`) on GitHub's merge API.
- Deterministic outcome classification: MERGED, FAILED, or MERGE_UNKNOWN.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Literal, Protocol

HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ALLOWED_MERGE_METHODS = frozenset({"merge", "squash", "rebase"})


class MergeExecutorConfigError(RuntimeError):
    """Raised when MergeExecutor credentials or policy fail closed."""


@dataclass(frozen=True)
class GitHubAppInstallationToken:
    """Short-lived GitHub App installation token with verified metadata."""

    token: str
    app_id: int
    installation_id: int
    repositories: frozenset[str]
    permissions: dict[str, str]
    expires_at: datetime


@dataclass(frozen=True)
class MergeOutcome:
    """Deterministic classification of a remote GitHub merge attempt."""

    status: Literal["MERGED", "FAILED", "MERGE_UNKNOWN"]
    merge_sha: str | None = None
    http_status: int | None = None
    detail: str = ""


class MergeExecutor(Protocol):
    """Separate merge execution boundary decoupled from authorization recording."""

    def merge_pull_request(
        self,
        repository: str,
        pr_number: int,
        expected_head_sha: str,
        *,
        merge_method: str = "squash",
        commit_title: str | None = None,
    ) -> MergeOutcome: ...

    def inspect_merge_state(self, repository: str, pr_number: int) -> dict[str, Any]: ...


HttpTransport = Callable[[str, str, dict[str, str], bytes | None, float], tuple[int, bytes]]


def _default_http_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float,
) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        payload = exc.read() if exc.fp is not None else b""
        return int(exc.code), payload


class GitHubAppMergeExecutor:
    """Fail-closed GitHub REST merge executor backed exclusively by a GitHub App."""

    def __init__(
        self,
        *,
        expected_app_id: int,
        allowed_repositories: set[str],
        token_provider: Callable[[str], GitHubAppInstallationToken],
        api_base_url: str = "https://api.github.com",
        timeout_seconds: float = 15.0,
        http_transport: HttpTransport | None = None,
        clock: Callable[[], datetime] | None = None,
    ):
        if not isinstance(expected_app_id, int) or expected_app_id <= 0:
            raise MergeExecutorConfigError("expected_app_id must be a positive integer")
        normalized_repos = {r.strip().lower() for r in allowed_repositories if r.strip()}
        if not normalized_repos:
            raise MergeExecutorConfigError("allowed_repositories must not be empty")
        self.expected_app_id = expected_app_id
        self.allowed_repositories = frozenset(normalized_repos)
        self.token_provider = token_provider
        self.api_base_url = api_base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.http_transport = http_transport or _default_http_transport
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def _validate_repository(self, repository: str) -> str:
        if not REPO_RE.fullmatch(repository or ""):
            raise MergeExecutorConfigError("repository must use owner/repo format")
        if repository.lower() not in self.allowed_repositories:
            raise MergeExecutorConfigError("repository is not in MergeExecutor allowlist")
        return repository

    def _acquire_verified_token(self, repository: str) -> GitHubAppInstallationToken:
        repo = self._validate_repository(repository)
        token_info = self.token_provider(repo)
        if not isinstance(token_info, GitHubAppInstallationToken):
            raise MergeExecutorConfigError("token_provider must return GitHubAppInstallationToken")
        if not token_info.token.startswith("ghs_"):
            raise MergeExecutorConfigError("Only GitHub App installation tokens (ghs_) are accepted; personal tokens are forbidden")
        if token_info.app_id != self.expected_app_id:
            raise MergeExecutorConfigError("GitHub App ID mismatch on installation token")
        if token_info.installation_id <= 0:
            raise MergeExecutorConfigError("Invalid GitHub App installation_id")
        token_repos = {r.strip().lower() for r in token_info.repositories}
        if repo.lower() not in token_repos:
            raise MergeExecutorConfigError("Installation token is not scoped to target repository")
        perms = token_info.permissions or {}
        if perms.get("contents") != "write" or perms.get("pull_requests") != "write":
            raise MergeExecutorConfigError("Installation token lacks minimal contents:write and pull_requests:write permissions")
        if perms.get("administration") in ("write", "admin"):
            raise MergeExecutorConfigError("Installation token must not hold repository administration write permissions")
        now = self.clock().astimezone(timezone.utc)
        expires = token_info.expires_at.astimezone(timezone.utc) if token_info.expires_at.tzinfo else token_info.expires_at.replace(tzinfo=timezone.utc)
        if expires <= now:
            raise MergeExecutorConfigError("GitHub App installation token is expired")
        return token_info

    def _headers(self, token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "sdogfarm-owner-auth-executor/1.0",
        }

    def merge_pull_request(
        self,
        repository: str,
        pr_number: int,
        expected_head_sha: str,
        *,
        merge_method: str = "squash",
        commit_title: str | None = None,
    ) -> MergeOutcome:
        if pr_number <= 0:
            raise MergeExecutorConfigError("pr_number must be positive")
        if not HEX40_RE.fullmatch(expected_head_sha or ""):
            raise MergeExecutorConfigError("expected_head_sha must be a 40-char hex SHA")
        if merge_method not in ALLOWED_MERGE_METHODS:
            raise MergeExecutorConfigError(f"Unsupported merge_method: {merge_method}")

        token_info = self._acquire_verified_token(repository)
        url = f"{self.api_base_url}/repos/{repository}/pulls/{pr_number}/merge"
        payload: dict[str, Any] = {
            "sha": expected_head_sha,
            "merge_method": merge_method,
        }
        if commit_title:
            payload["commit_title"] = commit_title[:256]
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")

        try:
            status_code, raw = self.http_transport("PUT", url, self._headers(token_info.token), body, self.timeout_seconds)
        except Exception as exc:
            return MergeOutcome(
                status="MERGE_UNKNOWN",
                merge_sha=None,
                http_status=None,
                detail=f"Transport error during remote merge; human reconciliation required: {type(exc).__name__}",
            )

        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            data = {}

        message = str(data.get("message", ""))[:300] if isinstance(data, dict) else ""

        if status_code == 200:
            merged = isinstance(data, dict) and data.get("merged") is True
            merge_sha = data.get("sha") if isinstance(data, dict) else None
            if merged and isinstance(merge_sha, str) and HEX40_RE.fullmatch(merge_sha):
                return MergeOutcome(status="MERGED", merge_sha=merge_sha, http_status=200, detail=message or "Pull Request merged")
            return MergeOutcome(
                status="MERGE_UNKNOWN",
                merge_sha=None,
                http_status=200,
                detail="GitHub returned 200 without valid merged=true and 40-char merge_sha; reconciliation required",
            )

        if status_code in (405, 409, 422):
            return MergeOutcome(
                status="FAILED",
                merge_sha=None,
                http_status=status_code,
                detail=message or f"GitHub deterministically rejected merge ({status_code})",
            )

        return MergeOutcome(
            status="MERGE_UNKNOWN",
            merge_sha=None,
            http_status=status_code,
            detail=message or f"Uncertain remote merge response ({status_code}); human reconciliation required",
        )

    def inspect_merge_state(self, repository: str, pr_number: int) -> dict[str, Any]:
        """Read-only PR state inspection used solely for MERGE_UNKNOWN reconciliation."""
        if pr_number <= 0:
            raise MergeExecutorConfigError("pr_number must be positive")
        token_info = self._acquire_verified_token(repository)
        url = f"{self.api_base_url}/repos/{repository}/pulls/{pr_number}"
        status_code, raw = self.http_transport("GET", url, self._headers(token_info.token), None, self.timeout_seconds)
        if status_code != 200:
            raise MergeExecutorConfigError(f"Failed to inspect PR state for reconciliation (HTTP {status_code})")
        data = json.loads(raw.decode("utf-8"))
        head = data.get("head") if isinstance(data.get("head"), dict) else {}
        return {
            "merged": bool(data.get("merged")),
            "merge_commit_sha": data.get("merge_commit_sha"),
            "head_sha": head.get("sha"),
            "state": data.get("state"),
        }
