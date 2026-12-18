"""Unit tests for isolated GitHubAppMergeExecutor and OwnerAuthorizationService.execute_merge."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from software_factory.git.github_pr import PRSnapshot
from software_factory.git.merge_executor import (
    GitHubAppInstallationToken,
    GitHubAppJWTTokenProvider,
    GitHubAppMergeExecutor,
    MergeExecutorConfigError,
    MergeOutcome,
)
from software_factory.orchestration.owner_authorization import (
    OwnerAuthorizationService,
    OwnerAuthorizationServiceError,
)
from software_factory.persistence import database as db_mod
from software_factory.security.owner_authorization import (
    OWNER_AUTH_NAMESPACE,
    OWNER_EXECUTE_NAMESPACE,
    SignedOwnerAuthorization,
    SignedOwnerExecution,
)

HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40
MERGE_SHA = "c" * 40
DRIFT_SHA = "d" * 40
REPO = "SADOCKDOG/LIVESTOCK-MANAGER"


class _FakeVerifier:
    def __init__(self, valid: bool = True):
        self.valid = valid
        self.namespaces: list[str] = []

    def has_trusted_signer(self, signer_identity: str, key_id: str) -> bool:
        return True

    def verify(self, signer_identity: str, key_id: str, message: bytes, signature: str, namespace: str) -> bool:
        self.namespaces.append(namespace)
        return self.valid


class _FakeGitHub:
    def __init__(self, head_sha: str = HEAD_SHA):
        self.head_sha = head_sha

    def verify_app_installation_admin(self, repository: str, github_login: str) -> bool:
        return True

    def inspect(self, repository: str, pr_number: int) -> PRSnapshot:
        return PRSnapshot(
            repository=repository,
            pr_number=pr_number,
            html_url=f"https://github.com/{repository}/pull/{pr_number}",
            state="open",
            merged=False,
            merge_commit_sha=None,
            draft=False,
            head_sha=self.head_sha,
            head_ref="feat/test",
            base_ref="master",
            base_sha=BASE_SHA,
            mergeable=True,
            files=("js/app.js",),
            file_details=({
                "filename": "js/app.js",
                "status": "modified",
                "additions": 1,
                "deletions": 0,
                "changes": 1,
                "patch": "@@ -1 +1 @@\n-old\n+new",
            },),
            diff_sha256="f" * 64,
            required_checks=(
                {"context": "test-product", "app_id": 1001},
                {"context": "analysis", "app_id": 1002},
                {"context": "codeql", "app_id": 1003},
                {"context": "Owner authorization", "app_id": 1004},
            ),
            check_results={
                "test-product": {"conclusion": "success", "app_id": 1001},
                "analysis": {"conclusion": "success", "app_id": 1002},
                "codeql": {"conclusion": "success", "app_id": 1003},
                "Owner authorization": {"conclusion": "success", "app_id": 1004},
            },
            branch_protection_valid=True,
            has_bypass=False,
            has_unverified_ruleset=False,
            owner_authorization_check="Owner authorization",
        )


def _valid_token(now: datetime, **overrides) -> GitHubAppInstallationToken:
    base = dict(
        token="ghs_valid_installation_token_123",
        app_id=99901,
        installation_id=42,
        repositories=frozenset({REPO.lower()}),
        permissions={"contents": "write", "pull_requests": "write"},
        expires_at=now + timedelta(minutes=10),
    )
    base.update(overrides)
    return GitHubAppInstallationToken(**base)


def _make_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    merge_executor=None,
    github=None,
    verifier=None,
    now: datetime | None = None,
) -> tuple[OwnerAuthorizationService, datetime]:
    clock_now = now or datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
    db_file = tmp_path / "owner_auth_exec.db"
    monkeypatch.setattr(db_mod.settings, "database_url", f"sqlite:///{db_file}")
    db_mod.init_db(db_file)
    db_mod.migrate_owner_auth_db(db_file)

    svc = OwnerAuthorizationService(
        github=github or _FakeGitHub(),
        verifier=verifier or _FakeVerifier(),
        allowed_repositories={REPO.lower()},
        enabled=True,
        max_ttl_seconds=900,
        owner_signer_identity="owner@sdogfarm.test",
        owner_signer_key_id="SHA256:owner-key-1",
        owner_github_login="SADOCKDOG",
        required_check_contexts={"test-product", "analysis", "codeql"},
        required_check_app_ids={"test-product": 1001, "analysis": 1002, "codeql": 1003, "Owner authorization": 1004},
        required_check_groups={"product_tests": ["test-product"], "analysis": ["analysis"], "codeql": ["codeql"]},
        clock=lambda: clock_now,
        merge_executor=merge_executor,
    )
    return svc, clock_now


SIG_AUTH = "SIG-AUTH-" + ("x" * 70)
SIG_EXEC = "SIG-EXEC-" + ("y" * 70)


def _authorize_pr(svc: OwnerAuthorizationService) -> dict:
    payload = svc.prepare(REPO, 221, allowed_files=["js/app.js"], allow_agent_execution=False, task_id="T-1")
    return svc.authorize(SignedOwnerAuthorization(payload=payload, signature_format="openssh-sk", signature=SIG_AUTH))


# --- GitHubAppMergeExecutor credential & HTTP classification tests ---


def test_executor_rejects_personal_access_token():
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    executor = GitHubAppMergeExecutor(
        expected_app_id=99901,
        allowed_repositories={REPO},
        token_provider=lambda _repo: _valid_token(now, token="ghp_personal_token_forbidden"),
        clock=lambda: now,
    )
    with pytest.raises(MergeExecutorConfigError, match="Only GitHub App installation tokens"):
        executor.merge_pull_request(REPO, 221, HEAD_SHA)


def test_executor_rejects_mismatched_app_id_and_excessive_admin_permission():
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    bad_app = GitHubAppMergeExecutor(
        expected_app_id=99901,
        allowed_repositories={REPO},
        token_provider=lambda _repo: _valid_token(now, app_id=12345),
        clock=lambda: now,
    )
    with pytest.raises(MergeExecutorConfigError, match="App ID mismatch"):
        bad_app.merge_pull_request(REPO, 221, HEAD_SHA)

    too_broad = GitHubAppMergeExecutor(
        expected_app_id=99901,
        allowed_repositories={REPO},
        token_provider=lambda _repo: _valid_token(
            now, permissions={"contents": "write", "pull_requests": "write", "administration": "write"}
        ),
        clock=lambda: now,
    )
    with pytest.raises(MergeExecutorConfigError, match="administration"):
        too_broad.merge_pull_request(REPO, 221, HEAD_SHA)


def test_executor_sends_sha_precondition_and_classifies_responses():
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    captured = {}

    def transport_ok(method, url, headers, body, timeout):
        captured["method"] = method
        captured["url"] = url
        captured["body"] = json.loads(body.decode("utf-8"))
        return 200, json.dumps({"merged": True, "sha": MERGE_SHA, "message": "Merged"}).encode("utf-8")

    ex_ok = GitHubAppMergeExecutor(
        expected_app_id=99901,
        allowed_repositories={REPO},
        token_provider=lambda _r: _valid_token(now),
        http_transport=transport_ok,
        clock=lambda: now,
    )
    res = ex_ok.merge_pull_request(REPO, 221, HEAD_SHA, merge_method="squash")
    assert res.status == "MERGED"
    assert res.merge_sha == MERGE_SHA
    assert captured["method"] == "PUT"
    assert captured["body"] == {"sha": HEAD_SHA, "merge_method": "squash"}

    ex_409 = GitHubAppMergeExecutor(
        expected_app_id=99901,
        allowed_repositories={REPO},
        token_provider=lambda _r: _valid_token(now),
        http_transport=lambda *a: (409, b'{"message":"Head branch was modified"}'),
        clock=lambda: now,
    )
    assert ex_409.merge_pull_request(REPO, 221, HEAD_SHA).status == "FAILED"

    ex_timeout = GitHubAppMergeExecutor(
        expected_app_id=99901,
        allowed_repositories={REPO},
        token_provider=lambda _r: _valid_token(now),
        http_transport=lambda *a: (_ for _ in ()).throw(TimeoutError("read timed out")),
        clock=lambda: now,
    )
    assert ex_timeout.merge_pull_request(REPO, 221, HEAD_SHA).status == "MERGE_UNKNOWN"


# --- OwnerAuthorizationService.execute_merge & reconciliation tests ---


def test_execute_merge_fails_closed_without_executor_and_does_not_consume(tmp_path, monkeypatch):
    svc, _ = _make_service(tmp_path, monkeypatch, merge_executor=None)
    auth = _authorize_pr(svc)
    exec_payload = svc.prepare_execution(auth["authorization_id"])

    with pytest.raises(OwnerAuthorizationServiceError, match="MergeExecutor no configurado"):
        svc.execute_merge(SignedOwnerExecution(payload=exec_payload, signature_format="openssh-sk", signature=SIG_EXEC))

    assert svc.get_status(auth["authorization_id"])["state"] == "ACTIVE"


def test_execute_merge_happy_path_consumes_and_blocks_replay(tmp_path, monkeypatch):
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    executor = GitHubAppMergeExecutor(
        expected_app_id=99901,
        allowed_repositories={REPO},
        token_provider=lambda _r: _valid_token(now),
        http_transport=lambda *a: (200, json.dumps({"merged": True, "sha": MERGE_SHA}).encode("utf-8")),
        clock=lambda: now,
    )
    verifier = _FakeVerifier()
    svc, _ = _make_service(tmp_path, monkeypatch, merge_executor=executor, verifier=verifier, now=now)
    auth = _authorize_pr(svc)
    exec_payload = svc.prepare_execution(auth["authorization_id"])
    signed_exec = SignedOwnerExecution(payload=exec_payload, signature_format="openssh-sk", signature=SIG_EXEC)

    final = svc.execute_merge(signed_exec)
    assert final["state"] == "CONSUMED"
    assert final["merge_sha"] == MERGE_SHA
    assert OWNER_AUTH_NAMESPACE in verifier.namespaces
    assert OWNER_EXECUTE_NAMESPACE in verifier.namespaces
    event_types = [e["event_type"] for e in final["events"]]
    assert "EXECUTION_STARTED" in event_types
    assert "MERGED" in event_types

    with pytest.raises(OwnerAuthorizationServiceError, match="no está activa"):
        svc.execute_merge(signed_exec)


def test_execute_merge_invalidates_on_head_sha_drift_before_calling_executor(tmp_path, monkeypatch):
    called = {"merge": False}

    class _SpyExecutor:
        def merge_pull_request(self, *args, **kwargs):
            called["merge"] = True
            return MergeOutcome(status="MERGED", merge_sha=MERGE_SHA, http_status=200)

        def inspect_merge_state(self, repository, pr_number):
            return {"merged": False, "merge_commit_sha": None, "head_sha": DRIFT_SHA, "state": "open"}

    gh = _FakeGitHub(head_sha=HEAD_SHA)
    svc, _ = _make_service(tmp_path, monkeypatch, merge_executor=_SpyExecutor(), github=gh)
    auth = _authorize_pr(svc)
    exec_payload = svc.prepare_execution(auth["authorization_id"])

    # Simulate commit pushed after authorization
    gh.head_sha = DRIFT_SHA
    with pytest.raises(OwnerAuthorizationServiceError):
        svc.execute_merge(SignedOwnerExecution(payload=exec_payload, signature_format="openssh-sk", signature=SIG_EXEC))

    assert called["merge"] is False
    assert svc.get_status(auth["authorization_id"])["state"] == "INVALIDATED"


def test_merge_unknown_is_terminal_and_reconciles_via_readonly_inspection(tmp_path, monkeypatch):
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)

    def transport(method, url, headers, body, timeout):
        if method == "PUT":
            return 502, b"Bad Gateway"
        return 200, json.dumps({"merged": True, "merge_commit_sha": MERGE_SHA, "state": "closed", "head": {"sha": HEAD_SHA}}).encode("utf-8")

    executor = GitHubAppMergeExecutor(
        expected_app_id=99901,
        allowed_repositories={REPO},
        token_provider=lambda _r: _valid_token(now),
        http_transport=transport,
        clock=lambda: now,
    )
    svc, _ = _make_service(tmp_path, monkeypatch, merge_executor=executor, now=now)
    auth = _authorize_pr(svc)
    exec_payload = svc.prepare_execution(auth["authorization_id"])

    unknown = svc.execute_merge(SignedOwnerExecution(payload=exec_payload, signature_format="openssh-sk", signature=SIG_EXEC))
    assert unknown["state"] == "MERGE_UNKNOWN"
    assert unknown["merge_sha"] is None

    # Retrying with same authorization is forbidden
    with pytest.raises(OwnerAuthorizationServiceError, match="MERGE_UNKNOWN"):
        svc.execute_merge(SignedOwnerExecution(payload=exec_payload, signature_format="openssh-sk", signature=SIG_EXEC))

    # Human reconciliation inspects live GitHub state and closes MERGE_UNKNOWN -> CONSUMED
    reconciled = svc.reconcile_merge_unknown(auth["authorization_id"], actor="owner@sdogfarm.test")
    assert reconciled["state"] == "CONSUMED"
    assert reconciled["merge_sha"] == MERGE_SHA
    assert any(e["event_type"] == "RECONCILED_CONSUMED" for e in reconciled["events"])


def _generate_test_rsa_pem(path: Path) -> Path:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    path.write_bytes(pem)
    return path


def test_jwt_token_provider_mints_scoped_installation_token(tmp_path):
    now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    pem_path = _generate_test_rsa_pem(tmp_path / "app.pem")
    captured = {}

    def transport(method, url, headers, body, timeout):
        captured["method"] = method
        captured["url"] = url
        captured["auth"] = headers["Authorization"]
        captured["body"] = json.loads(body.decode("utf-8"))
        return 201, json.dumps({
            "token": "ghs_minted_scoped_token",
            "expires_at": (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "permissions": {"contents": "write", "pull_requests": "write", "checks": "read", "metadata": "read"},
            "repositories": [{"full_name": REPO}],
        }).encode("utf-8")

    provider = GitHubAppJWTTokenProvider(
        app_id=6285631,
        installation_id=194538030,
        private_key_path=pem_path,
        http_transport=transport,
        clock=lambda: now,
    )
    token_info = provider(REPO)
    assert captured["method"] == "POST"
    assert captured["url"] == "https://api.github.com/app/installations/194538030/access_tokens"
    assert captured["auth"].startswith("Bearer ")
    assert len(captured["auth"].split(" ", 1)[1].split(".")) == 3
    assert captured["body"] == {"repositories": ["LIVESTOCK-MANAGER"]}
    assert token_info.token == "ghs_minted_scoped_token"
    assert token_info.app_id == 6285631
    assert token_info.installation_id == 194538030
    assert REPO.lower() in token_info.repositories


def test_jwt_token_provider_fails_closed_on_missing_key_or_http_error(tmp_path):
    with pytest.raises(MergeExecutorConfigError, match="does not exist"):
        GitHubAppJWTTokenProvider(app_id=6285631, installation_id=194538030, private_key_path=tmp_path / "missing.pem")

    pem_path = _generate_test_rsa_pem(tmp_path / "app.pem")
    provider = GitHubAppJWTTokenProvider(
        app_id=6285631,
        installation_id=194538030,
        private_key_path=pem_path,
        http_transport=lambda *args: (401, b'{"message":"Bad credentials"}'),
    )
    with pytest.raises(MergeExecutorConfigError, match="HTTP 401"):
        provider(REPO)


def test_api_build_merge_executor_wiring_and_fail_closed_guards(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from software_factory.api import owner_authorization as api_mod

    # 1. Completely unconfigured -> returns None (keeps /execute fail-closed 503)
    monkeypatch.setattr(api_mod.settings, "owner_auth_github_app_id", None)
    monkeypatch.setattr(api_mod.settings, "owner_auth_github_installation_id", None)
    monkeypatch.setattr(api_mod.settings, "owner_auth_github_private_key_path", None)
    assert api_mod._build_merge_executor({REPO.lower()}) is None

    # 2. Partially configured -> raises 503 fail-closed
    monkeypatch.setattr(api_mod.settings, "owner_auth_github_app_id", 6285631)
    with pytest.raises(HTTPException) as exc_partial:
        api_mod._build_merge_executor({REPO.lower()})
    assert exc_partial.value.status_code == 503

    # 3. Private key inside repository base_dir -> raises 503 fail-closed
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    inside_key = _generate_test_rsa_pem(repo_root / "leaked.pem")
    monkeypatch.setattr(api_mod.settings, "base_dir", repo_root)
    monkeypatch.setattr(api_mod.settings, "owner_auth_github_installation_id", 194538030)
    monkeypatch.setattr(api_mod.settings, "owner_auth_github_private_key_path", inside_key)
    with pytest.raises(HTTPException) as exc_inside:
        api_mod._build_merge_executor({REPO.lower()})
    assert exc_inside.value.status_code == 503
    assert "outside the Factory repository" in exc_inside.value.detail

    # 4. Valid external key -> returns configured GitHubAppMergeExecutor
    external_key = _generate_test_rsa_pem(tmp_path / "external.pem")
    monkeypatch.setattr(api_mod.settings, "owner_auth_github_private_key_path", external_key)
    executor = api_mod._build_merge_executor({REPO.lower()})
    assert isinstance(executor, GitHubAppMergeExecutor)
    assert executor.expected_app_id == 6285631
    assert isinstance(executor.token_provider, GitHubAppJWTTokenProvider)
