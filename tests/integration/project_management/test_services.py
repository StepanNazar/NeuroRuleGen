import httpx
import pytest
from sqlalchemy import select

from neurorulegen.authentication_authorization.models import User
from neurorulegen.github_integration.services import GitHubClient
from neurorulegen.project_management.models import Project
from neurorulegen.project_management.repository import SQLAlchemyProjectRepository
from neurorulegen.project_management.services import (
    ProjectManagementService,
    ProjectValidationError,
)

REAL_ASYNC_CLIENT = httpx.AsyncClient


def mock_github_api(monkeypatch, status_code, payload, requests=None):
    def handle_request(request):
        if requests is not None:
            requests.append(request)
        return httpx.Response(status_code, json=payload, request=request)

    transport = httpx.MockTransport(handle_request)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: REAL_ASYNC_CLIENT(transport=transport, **kwargs),
    )


async def seed_creator(session_factory):
    async with session_factory() as session:
        session.add(
            User(
                id=51,
                email="project-owner@example.com",
                password_hash="test-password-hash",
            )
        )
        await session.commit()


def test_project_creation_persists_github_repository_metadata(client, db, database, monkeypatch):
    _, session_factory = database
    mock_github_api(
        monkeypatch,
        200,
        {
            "id": 8765,
            "html_url": "https://github.com/acme/widget",
        },
    )

    async def create_and_reload():
        await seed_creator(session_factory)
        async with session_factory() as session:
            service = ProjectManagementService(
                repository=SQLAlchemyProjectRepository(session),
                auth_repository=None,
                github_client=GitHubClient(),
                email_service=None,
            )
            created = await service.create_project(
                " Widget project ",
                "acme/widget",
                51,
            )
            project_id = created.id

        async with session_factory() as session:
            saved = await session.get(Project, project_id)

            assert saved.name == "Widget project"
            assert saved.github_repository_id == 8765
            assert saved.github_repo_url == "https://github.com/acme/widget"
            assert saved.created_by_user_id == 51

    client.portal.call(create_and_reload)


def test_missing_github_repository_does_not_create_project(client, db, database, monkeypatch):
    _, session_factory = database
    mock_github_api(monkeypatch, 404, {"message": "Not Found"})

    async def attempt_creation():
        await seed_creator(session_factory)
        async with session_factory() as session:
            service = ProjectManagementService(
                repository=SQLAlchemyProjectRepository(session),
                auth_repository=None,
                github_client=GitHubClient(),
                email_service=None,
            )
            with pytest.raises(ProjectValidationError, match="not found"):
                await service.create_project("Widget", "acme/missing", 51)

        async with session_factory() as session:
            assert await session.scalar(select(Project.id)) is None

    client.portal.call(attempt_creation)


def test_invalid_repository_input_is_rejected_without_github_request(
    client, db, database, monkeypatch
):
    _, session_factory = database
    requests = []
    mock_github_api(monkeypatch, 200, {}, requests)

    async def attempt_creation():
        await seed_creator(session_factory)
        async with session_factory() as session:
            service = ProjectManagementService(
                repository=SQLAlchemyProjectRepository(session),
                auth_repository=None,
                github_client=GitHubClient(),
                email_service=None,
            )
            with pytest.raises(ProjectValidationError, match="Invalid GitHub"):
                await service.create_project("Widget", "not a repository", 51)

        assert requests == []

    client.portal.call(attempt_creation)


def test_incomplete_github_metadata_does_not_create_project(
    client, db, database, monkeypatch
):
    _, session_factory = database
    mock_github_api(monkeypatch, 200, {"id": 8765})

    async def attempt_creation():
        await seed_creator(session_factory)
        async with session_factory() as session:
            service = ProjectManagementService(
                repository=SQLAlchemyProjectRepository(session),
                auth_repository=None,
                github_client=GitHubClient(),
                email_service=None,
            )
            with pytest.raises(ProjectValidationError, match="incomplete"):
                await service.create_project("Widget", "acme/widget", 51)

        async with session_factory() as session:
            assert await session.scalar(select(Project.id)) is None

    client.portal.call(attempt_creation)
