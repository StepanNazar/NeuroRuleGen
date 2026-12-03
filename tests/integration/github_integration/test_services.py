import asyncio

import httpx
import pytest

from neurorulegen.github_integration.services import (
    GitHubClient,
    GitHubRepoNotFoundError,
    GitHubServiceError,
)

REAL_ASYNC_CLIENT = httpx.AsyncClient


def use_mock_http_transport(monkeypatch, response, requests):
    def handle_request(request):
        requests.append(request)
        return response(request)

    transport = httpx.MockTransport(handle_request)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: REAL_ASYNC_CLIENT(transport=transport, **kwargs),
    )


def response_with_status(status_code, content=b"", headers=None):
    def build_response(request):
        return httpx.Response(
            status_code,
            content=content,
            headers=headers,
            request=request,
        )

    return build_response


def test_repository_details_uses_github_api_and_headers(monkeypatch):
    requests = []
    use_mock_http_transport(
        monkeypatch,
        response_with_status(
            200,
            b'{"id": 55, "html_url": "https://github.com/acme/widget"}',
            {"content-type": "application/json"},
        ),
        requests,
    )

    result = asyncio.run(GitHubClient().get_repository_details("acme/widget"))

    assert result["id"] == 55
    assert len(requests) == 1
    assert str(requests[0].url) == "https://api.github.com/repos/acme/widget"
    assert requests[0].headers["accept"] == "application/vnd.github+json"


def test_pull_request_diff_requests_raw_diff(monkeypatch):
    requests = []
    use_mock_http_transport(
        monkeypatch,
        response_with_status(200, b"diff --git a/app.py b/app.py\n"),
        requests,
    )

    diff = asyncio.run(GitHubClient().get_pull_request_diff("acme/widget", 12))

    assert diff.startswith("diff --git")
    assert requests[0].url.path.endswith("/repos/acme/widget/pulls/12")
    assert requests[0].headers["accept"] == "application/vnd.github.v3.diff"


def test_file_content_requests_the_selected_ref(monkeypatch):
    requests = []
    use_mock_http_transport(
        monkeypatch,
        response_with_status(200, b"print('hello')\n"),
        requests,
    )

    content = asyncio.run(
        GitHubClient().get_file_content(
            "acme/widget",
            "/src/app.py",
            ref="main",
        )
    )

    assert content == "print('hello')\n"
    assert requests[0].url.path.endswith("/repos/acme/widget/contents/src/app.py")
    assert requests[0].url.params["ref"] == "main"


def test_missing_pull_request_maps_to_domain_error(monkeypatch):
    requests = []
    use_mock_http_transport(monkeypatch, response_with_status(404), requests)

    with pytest.raises(GitHubRepoNotFoundError):
        asyncio.run(GitHubClient().get_pull_request("acme/widget", 404))


def test_github_server_error_maps_to_service_error(monkeypatch):
    requests = []
    use_mock_http_transport(monkeypatch, response_with_status(500), requests)

    with pytest.raises(GitHubServiceError):
        asyncio.run(GitHubClient().get_repository_details("acme/widget"))
