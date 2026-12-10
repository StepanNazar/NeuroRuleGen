import asyncio
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from neurorulegen.authentication_authorization.services import (
    AuthError,
    AuthService,
    GitHubOAuthService,
    PasswordPolicyError,
    UserAlreadyExistsError,
    hash_password,
    validate_password_policy,
    verify_password,
)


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
        installations = (
            [{"app_slug": "other-app"}] * 100
            if page == "1"
            else [{"app_slug": "example-app"}]
        )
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


def test_github_request_preserves_custom_options_when_refreshing_token(monkeypatch):
    user = SimpleNamespace(
        github_access_token_encrypted=b"old-token",
        github_refresh_token_encrypted=b"refresh-token",
    )

    class AuthRepository:
        commits = 0

        async def get_user_by_id(self, user_id):
            assert user_id == 7
            return user

        async def commit(self):
            self.commits += 1

    repository = AuthRepository()
    service = GitHubOAuthService(
        client_id="client-id",
        client_secret="client-secret",
        redirect_uri="https://example.com/callback",
        auth_repository=repository,
    )
    refreshed_tokens = {
        "access_token": "new-token",
        "refresh_token": "new-refresh-token",
    }

    async def refresh_user_token(refresh_token):
        assert refresh_token == "refresh-token"
        return refreshed_tokens

    monkeypatch.setattr(service, "_refresh_user_token", refresh_user_token)
    requests = []
    responses = iter((httpx.Response(401), httpx.Response(200)))

    def handle_request(request):
        requests.append(request)
        return httpx.Response(
            next(responses).status_code,
            request=request,
        )

    async def make_request():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handle_request)
        ) as client:
            return await service._request_with_token_refresh(
                client=client,
                method="GET",
                url="https://api.github.com/repos/acme/widget/contents/app.py",
                user_id=7,
                headers={
                    "Accept": "application/vnd.github.raw+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                params={"ref": "abc123"},
            )

    response = asyncio.run(make_request())

    assert response.status_code == 200
    assert len(requests) == 2
    assert repository.commits == 1
    for request in requests:
        assert request.headers["accept"] == "application/vnd.github.raw+json"
        assert request.headers["x-github-api-version"] == "2022-11-28"
        assert request.url.params["ref"] == "abc123"
        assert request.headers["authorization"]


@pytest.mark.parametrize(
    ("password", "expected_valid", "expected_message"),
    [
        ("Abcdef1!", True, ""),
        ("Ab1!", False, "Password must be at least 8 characters long."),
        (
            "ABCDEFG1!",
            False,
            "Password must contain at least one lowercase letter.",
        ),
        (
            "abcdefg1!",
            False,
            "Password must contain at least one uppercase letter.",
        ),
        ("Abcdefg!", False, "Password must contain at least one digit."),
        (
            "Abcdefg1",
            False,
            "Password must contain at least one special character.",
        ),
    ],
)
def test_validate_password_policy(password, expected_valid, expected_message):
    assert validate_password_policy(password) == (expected_valid, expected_message)


def test_password_hash_verifies_only_matching_password():
    password_hash = hash_password("Abcdef1!")

    assert verify_password("Abcdef1!", password_hash)
    assert not verify_password("Incorrect1!", password_hash)


class InMemoryAuthRepository:
    def __init__(self, user=None):
        self.user = user
        self.create_kwargs = None
        self.commits = 0
        self.updated_password_hash = None

    async def get_user_by_email(self, email):
        if self.user and self.user.email == email:
            return self.user
        return None

    async def create_user(self, **kwargs):
        self.create_kwargs = kwargs
        self.user = SimpleNamespace(
            id=1,
            email=kwargs["email"],
            password_hash=kwargs["password_hash"],
            display_name=kwargs["display_name"],
        )
        return self.user

    async def commit(self):
        self.commits += 1

    def update_user_password(self, user, password_hash):
        self.updated_password_hash = password_hash
        user.password_hash = password_hash


class AllowingRateLimiter:
    async def is_allowed(self, email, ip_address):
        return True

    async def record_attempt(self, email, ip_address):
        return None


def test_register_user_normalizes_email_and_name():
    repository = InMemoryAuthRepository()
    service = AuthService(repository, AllowingRateLimiter())

    user = asyncio.run(
        service.register_user("  user@example.com ", "Abcdef1!", "  Taylor  ")
    )

    assert user.email == "user@example.com"
    assert user.display_name == "Taylor"
    assert verify_password("Abcdef1!", user.password_hash)
    assert repository.commits == 1


def test_register_user_rejects_existing_email():
    repository = InMemoryAuthRepository(
        SimpleNamespace(email="user@example.com", password_hash="existing")
    )
    service = AuthService(repository, AllowingRateLimiter())

    with pytest.raises(UserAlreadyExistsError, match="already registered"):
        asyncio.run(service.register_user(" user@example.com ", "Abcdef1!"))

    assert repository.create_kwargs is None
    assert repository.commits == 0


def test_register_user_rejects_password_outside_policy():
    repository = InMemoryAuthRepository()
    service = AuthService(repository, AllowingRateLimiter())

    with pytest.raises(PasswordPolicyError, match="at least 8 characters"):
        asyncio.run(service.register_user("user@example.com", "weak"))

    assert repository.create_kwargs is None
    assert repository.commits == 0


def test_update_password_rejects_incorrect_current_password():
    service_for_hash = AuthService(InMemoryAuthRepository(), AllowingRateLimiter())
    old_password_hash = service_for_hash.hash_password("Abcdef1!")
    user = SimpleNamespace(password_hash=old_password_hash)
    repository = InMemoryAuthRepository(user)
    service = AuthService(repository, AllowingRateLimiter())

    with pytest.raises(AuthError, match="Current password is incorrect"):
        asyncio.run(service.update_user_password(user, "Newpass2!", "Wrongpass1!"))

    assert repository.updated_password_hash is None
    assert repository.commits == 0
    assert verify_password("Abcdef1!", old_password_hash)


def test_update_password_persists_a_new_hash():
    service_for_hash = AuthService(InMemoryAuthRepository(), AllowingRateLimiter())
    user = SimpleNamespace(password_hash=service_for_hash.hash_password("Abcdef1!"))
    repository = InMemoryAuthRepository(user)
    service = AuthService(repository, AllowingRateLimiter())

    asyncio.run(service.update_user_password(user, "Newpass2!", "Abcdef1!"))

    assert verify_password("Newpass2!", user.password_hash)
    assert not verify_password("Abcdef1!", user.password_hash)
    assert repository.commits == 1
