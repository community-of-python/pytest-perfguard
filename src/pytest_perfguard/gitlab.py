"""GitLab job-artifact integration without GitLab-specific dependencies."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import Request, urlopen

from pytest_perfguard.compare import validate_results

if TYPE_CHECKING:
    from collections.abc import Mapping

_HTTP_NOT_FOUND = 404


@dataclass(frozen=True)
class GitLabContext:
    api_url: str
    project_id: str
    job_token: str
    target_ref: str
    mode: str


class GitLabArtifactError(RuntimeError):
    """Raised when GitLab artifact access fails unexpectedly."""


def context_from_environment(environment: Mapping[str, str] | None = None) -> GitLabContext:
    values = os.environ if environment is None else environment
    api_url = _required(values, "CI_API_V4_URL").rstrip("/")
    project_id = _required(values, "CI_PROJECT_ID")
    job_token = _required(values, "CI_JOB_TOKEN")
    default_branch = _required(values, "CI_DEFAULT_BRANCH")
    merge_request_target = values.get("CI_MERGE_REQUEST_TARGET_BRANCH_NAME")
    commit_branch = values.get("CI_COMMIT_BRANCH")

    target_ref = merge_request_target or default_branch
    mode = "record" if commit_branch == default_branch and not merge_request_target else "compare"
    return GitLabContext(
        api_url=api_url,
        project_id=project_id,
        job_token=job_token,
        target_ref=target_ref,
        mode=mode,
    )


def artifact_url(
    context: GitLabContext,
    *,
    baseline_job: str,
    artifact_path: str,
) -> str:
    parsed = urlparse(context.api_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise GitLabArtifactError("CI_API_V4_URL must be an HTTP(S) URL")
    encoded_project = quote(context.project_id, safe="")
    encoded_ref = quote(context.target_ref, safe="")
    encoded_path = "/".join(quote(part, safe="") for part in artifact_path.split("/"))
    query = urlencode({"job": baseline_job})
    return f"{context.api_url}/projects/{encoded_project}/jobs/artifacts/{encoded_ref}/raw/{encoded_path}?{query}"


def fetch_previous_results(
    context: GitLabContext,
    *,
    baseline_job: str,
    artifact_path: str,
    timeout_seconds: float,
) -> dict[str, Any] | None:
    request = Request(  # noqa: S310
        artifact_url(
            context,
            baseline_job=baseline_job,
            artifact_path=artifact_path,
        ),
        headers={"JOB-TOKEN": context.job_token},
    )
    try:
        with urlopen(request, timeout=timeout_seconds) as response:  # noqa: S310
            payload = json.load(response)
    except HTTPError as error:
        if error.code == _HTTP_NOT_FOUND:
            return None
        raise GitLabArtifactError(
            f"GitLab artifact download returned HTTP {error.code}",
        ) from error
    except (OSError, URLError, json.JSONDecodeError) as error:
        raise GitLabArtifactError(f"GitLab artifact download failed: {error}") from error

    try:
        return validate_results(payload, source="GitLab artifact")
    except ValueError as error:
        raise GitLabArtifactError(str(error)) from error


def _required(environment: Mapping[str, str], name: str) -> str:
    value = environment.get(name)
    if not value:
        raise GitLabArtifactError(f"{name} is required")
    return value
