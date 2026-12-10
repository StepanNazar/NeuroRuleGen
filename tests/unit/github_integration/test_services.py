import asyncio

import httpx
import pytest

from neurorulegen.github_integration.services import (
    GitHubAccessDeniedError,
    GitHubClient,
    GitHubRepoNotFoundError,
    GitHubServiceError,
)
from neurorulegen.authentication_authorization.services import (
    AuthError,
    GitHubTokenNotConfiguredError,
)


@pytest.mark.parametrize(
    ("repo_string", "expected"),
    [
        ("owner/repo", ("owner", "repo")),
        ("https://github.com/owner/repo", ("owner", "repo")),
        ("https://github.com/owner/repo.git", ("owner", "repo")),
        ("http://github.com/owner/repo/", ("owner", "repo")),
        ("  owner/repo  ", ("owner", "repo")),
    ],
)
def test_parse_github_repository_string(repo_string, expected):
    assert GitHubClient.parse_repo_string(repo_string) == expected


@pytest.mark.parametrize("repo_string", ["", "owner", "owner/repo/extra"])
def test_parse_github_repository_string_rejects_invalid_input(repo_string):
    with pytest.raises(ValueError, match="Invalid GitHub repository format"):
        GitHubClient.parse_repo_string(repo_string)


def test_parse_github_repository_string_rejects_non_github_hosts():
    with pytest.raises(ValueError, match="Invalid GitHub repository format"):
        GitHubClient.parse_repo_string("https://gitlab.com/owner/repo")


class StubAsyncClient:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        return False

    async def get(self, url, **kwargs):
        return self.response


def install_http_response(monkeypatch, response):
    instance = StubAsyncClient(response)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: instance)


def make_response(status_code, payload=None):
    return httpx.Response(
        status_code,
        json=payload if payload is not None else {},
        request=httpx.Request("GET", "https://api.github.com"),
    )


def test_repository_details_returns_github_metadata(monkeypatch):
    install_http_response(
        monkeypatch,
        make_response(200, {"id": 52, "html_url": "https://github.com/acme/widget"}),
    )

    result = asyncio.run(GitHubClient().get_repository_details("acme/widget"))

    assert result == {"id": 52, "html_url": "https://github.com/acme/widget"}


def test_repository_details_maps_missing_repository(monkeypatch):
    install_http_response(monkeypatch, make_response(404))

    with pytest.raises(GitHubRepoNotFoundError):
        asyncio.run(GitHubClient().get_repository_details("acme/widget"))


def test_repository_details_maps_access_denied(monkeypatch):
    install_http_response(monkeypatch, make_response(403))

    with pytest.raises(GitHubAccessDeniedError):
        asyncio.run(GitHubClient().get_repository_details("acme/widget"))


def test_repository_details_wraps_server_errors(monkeypatch):
    install_http_response(monkeypatch, make_response(500))

    with pytest.raises(GitHubServiceError, match="Failed to communicate with GitHub"):
        asyncio.run(GitHubClient().get_repository_details("acme/widget"))


def test_pull_request_resources_use_user_oauth_and_request_options():
    calls = []

    class OAuthService:
        async def _request_with_token_refresh(self, **kwargs):
            calls.append(kwargs)
            url = kwargs["url"]
            if url.endswith("/pulls/12/files"):
                return httpx.Response(200, json=[{"filename": "src/app.py"}])
            if "/contents/" in url:
                return httpx.Response(200, text="print('private')")
            if (
                kwargs.get("headers", {}).get("Accept")
                == "application/vnd.github.v3.diff"
            ):
                return httpx.Response(200, text="private diff")
            return httpx.Response(
                200, json={"base": {"sha": "base"}, "head": {"sha": "head"}}
            )

    async def fetch_resources():
        client = GitHubClient(OAuthService())
        details = await client.get_pull_request("acme/widget", 12, user_id=19)
        diff = await client.get_pull_request_diff("acme/widget", 12, user_id=19)
        files = await client.get_pull_request_files("acme/widget", 12, user_id=19)
        content = await client.get_file_content(
            "acme/widget", "src/app.py", ref="head", user_id=19
        )
        return details, diff, files, content

    details, diff, files, content = asyncio.run(fetch_resources())

    assert details["head"]["sha"] == "head"
    assert diff == "private diff"
    assert files == [{"filename": "src/app.py"}]
    assert content == "print('private')"
    assert len(calls) == 4
    assert all(call["user_id"] == 19 for call in calls)
    assert calls[1]["headers"]["Accept"] == "application/vnd.github.v3.diff"
    assert calls[3]["headers"]["Accept"] == "application/vnd.github.raw+json"
    assert calls[3]["params"] == {"ref": "head"}


def test_commit_archive_falls_back_to_public_access_only_without_user_token(monkeypatch):
    response = httpx.Response(
        200,
        content=b"archive",
        request=httpx.Request("GET", "https://api.github.com"),
    )
    install_http_response(monkeypatch, response)

    class NoToken:
        async def _request_with_token_refresh(self, **kwargs):
            raise GitHubTokenNotConfiguredError("No GitHub token.")

    archive = asyncio.run(
        GitHubClient(NoToken()).get_commit_archive(
            "acme", "widget", "abc123", user_id=4
        )
    )
    assert archive == b"archive"


def test_commit_archive_does_not_hide_invalid_user_token(monkeypatch):
    class InvalidToken:
        async def _request_with_token_refresh(self, **kwargs):
            raise AuthError("GitHub token refresh failed.")

    with pytest.raises(AuthError, match="token refresh failed"):
        asyncio.run(
            GitHubClient(InvalidToken()).get_commit_archive(
                "acme", "widget", "abc123", user_id=4
            )
        )
