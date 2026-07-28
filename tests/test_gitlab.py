from __future__ import annotations

import io
import json
from typing import Any

import pytest

import pytest_perfguard.gitlab as gitlab_module
from pytest_perfguard.gitlab import (
    GitLabArtifactError,
    artifact_url,
    context_from_environment,
    fetch_previous_results,
)


def _environment(**overrides: str) -> dict[str, str]:
    environment = {
        "CI_API_V4_URL": "https://gitlab.example/api/v4",
        "CI_PROJECT_ID": "123",
        "CI_JOB_TOKEN": "not-logged",
        "CI_DEFAULT_BRANCH": "main",
        "CI_COMMIT_BRANCH": "feature/current",
        "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": "release/next",
    }
    environment.update(overrides)
    return environment


def test_merge_request_context_uses_target_branch() -> None:
    context = context_from_environment(_environment())

    assert context.mode == "compare"
    assert context.target_ref == "release/next"
    assert artifact_url(
        context,
        baseline_job="perfguard report",
        artifact_path=".perfguard/results.json",
    ) == (
        "https://gitlab.example/api/v4/projects/123/jobs/artifacts/"
        "release%2Fnext/raw/.perfguard/results.json?job=perfguard+report"
    )


def test_default_branch_context_records() -> None:
    environment = _environment(CI_COMMIT_BRANCH="main")
    environment.pop("CI_MERGE_REQUEST_TARGET_BRANCH_NAME")

    context = context_from_environment(environment)

    assert context.mode == "record"
    assert context.target_ref == "main"


def test_missing_job_token_is_reported_without_exposing_a_value() -> None:
    environment = _environment()
    environment.pop("CI_JOB_TOKEN")

    with pytest.raises(GitLabArtifactError, match="CI_JOB_TOKEN is required"):
        context_from_environment(environment)


def test_fetch_uses_job_token_header(monkeypatch: pytest.MonkeyPatch) -> None:
    context = context_from_environment(_environment())
    captured: dict[str, Any] = {}

    def fake_urlopen(request: Any, *, timeout: float) -> io.BytesIO:
        captured["url"] = request.full_url
        captured["headers"] = dict(request.header_items())
        captured["timeout"] = timeout
        return io.BytesIO(json.dumps({"schema_version": 2, "kind": "results", "jobs": {}}).encode())

    monkeypatch.setattr(gitlab_module, "urlopen", fake_urlopen)

    results = fetch_previous_results(
        context,
        baseline_job="perfguard",
        artifact_path=".perfguard/results.json",
        timeout_seconds=3,
    )

    assert results == {"schema_version": 2, "kind": "results", "jobs": {}}
    assert captured["headers"]["Job-token"] == "not-logged"
    assert "not-logged" not in captured["url"]
    assert captured["timeout"] == 3


@pytest.mark.parametrize(
    "payload",
    [
        {"kind": "results", "jobs": {}},
        {"schema_version": 999, "kind": "results", "jobs": {}},
    ],
)
def test_fetch_rejects_missing_or_future_result_schemas(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, Any],
) -> None:
    context = context_from_environment(_environment())

    def fake_urlopen(request: Any, *, timeout: float) -> io.BytesIO:
        assert request.full_url
        assert timeout == 3
        return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(gitlab_module, "urlopen", fake_urlopen)

    with pytest.raises(GitLabArtifactError, match="unsupported perfguard schema"):
        fetch_previous_results(
            context,
            baseline_job="perfguard",
            artifact_path=".perfguard/results.json",
            timeout_seconds=3,
        )
