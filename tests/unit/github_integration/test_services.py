import asyncio

import httpx
import pytest

from neurorulegen.github_integration.services import (
    GitHubAccessDeniedError,
    GitHubClient,
    GitHubRepoNotFoundError,
    GitHubServiceError,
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
