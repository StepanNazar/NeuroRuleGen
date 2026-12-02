import asyncio
from urllib.parse import parse_qs, urlparse

import httpx

from neurorulegen.authentication_authorization.services import GitHubOAuthService


def create_oauth_service() -> GitHubOAuthService:
    return GitHubOAuthService(
        client_id="client-id",
        client_secret="client-secret",
        redirect_uri="https://example.com/auth/github/callback",
        auth_repository=None,
        app_slug="example-app",
    )


def test_github_app_install_url_includes_state():
    url = create_oauth_service().get_install_url("example-app", "random-state")

    assert urlparse(url).path == "/apps/example-app/installations/new"
    assert parse_qs(urlparse(url).query) == {"state": ["random-state"]}


def test_github_app_authorization_url_does_not_include_scope():
    url = create_oauth_service().get_authorization_url(
        state="random-state",
        code_challenge="challenge",
    )

    assert "scope" not in parse_qs(urlparse(url).query)


def test_has_app_installation_checks_all_pages(monkeypatch):
    service = create_oauth_service()
    requested_urls = []

    async def request_page(client, method, url, access_token=None):
        requested_urls.append(url)
        page = parse_qs(urlparse(url).query)["page"][0]
        if page == "1":
            installations = [{"app_slug": "other-app"}] * 100
        else:
            installations = [{"app_slug": "example-app"}]
        return httpx.Response(
            200,
            json={"installations": installations},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(service, "_request_with_token_refresh", request_page)

    result = asyncio.run(service.has_app_installation("ghu-token", "example-app"))

    assert result is True
    assert len(requested_urls) == 2
    assert requested_urls[1].endswith("page=2")
