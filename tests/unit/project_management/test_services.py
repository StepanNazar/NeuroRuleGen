import asyncio
from types import SimpleNamespace

import pytest

from neurorulegen.github_integration.services import GitHubServiceError
from neurorulegen.project_management.services import (
    ProjectManagementService,
    ProjectNotFoundError,
    ProjectPermissionDeniedError,
    ProjectValidationError,
)


class FakeProjectRepository:
    def __init__(self):
        self.created_project = object()
        self.create_kwargs = None
        self.commits = 0

    async def create_project(self, **kwargs):
        self.create_kwargs = kwargs
        return self.created_project

    async def commit(self):
        self.commits += 1


class FakeGitHubClient:
    async def get_repository_details(self, repo_str, user_id):
        return {
            "id": 123,
            "html_url": f"https://github.com/{repo_str}",
        }


def create_project_service(repository, github_client=None):
    return ProjectManagementService(
        repository=repository,
        auth_repository=None,
        github_client=github_client or FakeGitHubClient(),
        email_service=None,
    )


def test_create_project_trims_name_and_commits():
    repository = FakeProjectRepository()
    service = create_project_service(repository)

    project = asyncio.run(
        service.create_project("  Example project  ", "owner/repo", 42)
    )

    assert project is repository.created_project
    assert repository.create_kwargs == {
        "name": "Example project",
        "github_repository_id": 123,
        "github_repo_url": "https://github.com/owner/repo",
        "created_by_user_id": 42,
        "additional_system_prompt": None,
    }
    assert repository.commits == 1


def test_create_project_rejects_blank_name_without_github_request():
    repository = FakeProjectRepository()
    service = create_project_service(repository)

    with pytest.raises(ProjectValidationError, match="Project name cannot be empty"):
        asyncio.run(service.create_project(" \t ", "owner/repo", 42))

    assert repository.create_kwargs is None
    assert repository.commits == 0


def test_create_project_maps_github_errors_to_validation_errors():
    class FailingGitHubClient:
        async def get_repository_details(self, repo_str, user_id):
            raise GitHubServiceError("GitHub is unavailable")

    repository = FakeProjectRepository()
    service = create_project_service(repository, FailingGitHubClient())

    with pytest.raises(ProjectValidationError, match="GitHub is unavailable"):
        asyncio.run(service.create_project("Example", "owner/repo", 42))

    assert repository.create_kwargs is None
    assert repository.commits == 0


def test_create_project_rejects_incomplete_github_metadata():
    class IncompleteGitHubClient:
        async def get_repository_details(self, repo_str, user_id):
            return {"id": 123}

    repository = FakeProjectRepository()
    service = create_project_service(repository, IncompleteGitHubClient())

    with pytest.raises(
        ProjectValidationError,
        match="GitHub returned incomplete repository information",
    ):
        asyncio.run(service.create_project("Example", "owner/repo", 42))

    assert repository.create_kwargs is None
    assert repository.commits == 0


class InMemoryProjectRepository:
    def __init__(self, project):
        self.project = project
        self.commits = 0

    async def get_project_by_id(self, project_id):
        if self.project and self.project.id == project_id:
            return self.project
        return None

    def update_project_name(self, project, new_name):
        project.name = new_name

    async def commit(self):
        self.commits += 1


def create_access_service(project):
    repository = InMemoryProjectRepository(project)
    service = ProjectManagementService(
        repository=repository,
        auth_repository=None,
        github_client=None,
        email_service=None,
    )
    return service, repository


def test_project_creator_can_get_project_details():
    project = SimpleNamespace(id=7, name="Project", created_by_user_id=42, developers=[])
    service, _ = create_access_service(project)

    assert asyncio.run(service.get_project_details(7, 42)) is project


def test_project_developer_can_get_project_details():
    project = SimpleNamespace(
        id=7,
        name="Project",
        created_by_user_id=42,
        developers=[SimpleNamespace(user_id=99)],
    )
    service, _ = create_access_service(project)

    assert asyncio.run(service.get_project_details(7, 99)) is project


def test_non_member_cannot_get_project_details():
    project = SimpleNamespace(id=7, name="Project", created_by_user_id=42, developers=[])
    service, _ = create_access_service(project)

    with pytest.raises(ProjectPermissionDeniedError):
        asyncio.run(service.get_project_details(7, 99))


def test_get_project_details_rejects_missing_project():
    service, _ = create_access_service(None)

    with pytest.raises(ProjectNotFoundError):
        asyncio.run(service.get_project_details(7, 42))


def test_creator_can_rename_project_with_trimmed_name():
    project = SimpleNamespace(id=7, name="Old name", created_by_user_id=42)
    service, repository = create_access_service(project)

    result = asyncio.run(service.rename_project(7, "  New name  ", 42))

    assert result.name == "New name"
    assert repository.commits == 1


def test_developer_cannot_rename_project():
    project = SimpleNamespace(id=7, name="Old name", created_by_user_id=42)
    service, repository = create_access_service(project)

    with pytest.raises(ProjectPermissionDeniedError):
        asyncio.run(service.rename_project(7, "New name", 99))

    assert project.name == "Old name"
    assert repository.commits == 0


def test_rename_rejects_blank_project_name():
    project = SimpleNamespace(id=7, name="Old name", created_by_user_id=42)
    service, repository = create_access_service(project)

    with pytest.raises(ProjectValidationError, match="cannot be empty"):
        asyncio.run(service.rename_project(7, " \t ", 42))

    assert project.name == "Old name"
    assert repository.commits == 0
