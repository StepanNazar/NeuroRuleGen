import asyncio

import pytest

from neurorulegen.github_integration.services import GitHubServiceError
from neurorulegen.project_management.services import (
    ProjectManagementService,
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
